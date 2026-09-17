# SIMULATION_MODEL — how the simulator actually works

Describes engine `v2grid+goaltaxequity+fixedstart` (2026-08-25). The earlier
version of this document described the July 2026 handoff engine — glide-path
chains and shared payout pools — which was retired on 2026-08-24
(DECISIONS.md, "v2: the GOAL GRID replaces glide-path chains and shared
pools"). Read `DECISIONS.md` for the why behind every section here.

## The big picture

`find_retirement_date(config)` is a solver: a binary search over months in
`[current_date, death_date]` for the earliest month at which
`run_simulation()` succeeds. It validates the config first
(`validate_plan_config`) and returns `{success, retirement_date, failure}`.

`run_simulation(config, retirement_date, instrument_params)` is a
deterministic, single-path simulation on a **month grid** (every date is the
first of a month). It returns
`(success, final_trans_df, failure_details, pool_movements_df, goal_dfs, comprehensive_df)`.

Pipeline:

1. **Resolve goals.** A goal with `start_date_mode='At retirement'` takes the
   candidate retirement month. Recurring goals' `end_mode`
   (Occurrences / Fixed date / Lifetime) collapses to a concrete occurrence
   count; Lifetime runs to the plan's lifetime end.
2. **Goal specs.** Every goal expands into its payments (one per occurrence,
   escalated — see *Escalation*). Goals get a display label (duplicate names
   become "Name #2" so nothing is silently merged) and a **funding priority**:
   non-negotiable first, then earliest first payment, then larger total.
3. **Income and net-off.** Investment streams become one monthly series.
   Each month's income pays that month's due goal payments first, in priority
   order — untaxed, never entering the corpus. Only the balance of each
   payment is provisioned, and only surplus income reaches the core corpus.
4. **Grid slice plans.** For every payment still to be provisioned, the grid
   yields its funding slices: which bucket, entering which month, converting
   when, delivering what share. Each slice is sized by back-solving along its
   route (see *Sizing*). The slices are also rendered in the chain-table shape
   (`goal_dfs`) the advisor workbook reads.
5. **Core inflows.** Opening corpus, surplus income, one-time investments.
6. **Monthly settlement.** Core and every slice are FIFO tax-lot pools. Each
   month: core inflows; hybrid→debt conversions due; provisioning entries
   (Core → sleeve) in priority order, with a short month **retried** every
   later month; then payments due, through a waterfall (own sleeves, then
   Core, then every other sleeve in reverse priority). Failure is recorded
   only when a due payment survives all of that — every pot empty.
7. **Comprehensive view.** Month-end values of Core, total debt, total hybrid
   and each goal's sleeves, priced from the settlement's unit balances, plus
   the monthly income / payout attributions.

## Goals

Each goal: `{name, description, type, structure, start_date_mode, start_date,
amount, frequency, occurrences | end_mode (+ end_date), inflation_percent}`,
plus two derived fields.

- **`type`** ∈ `Non-Negotiable | Semi-Negotiable | Negotiable` — the goal's
  negotiability. Picks the grid column. Also orders funding.
- **`structure`** ∈ `Lumpsum | Recurring`. Lumpsum: one payment. Recurring:
  `occurrences` payments at `frequency` (`Monthly | Quarterly | Half-Yearly |
  Annual`), or `end_mode` Fixed date / Lifetime resolved to a count.
- **`amount`** — today's rupees, **per payment** for a recurring goal.
- **`start_date_mode`** ∈ `Fixed | At retirement`.
- **`payments_fixed_at_start`** — *derived by policy, never asked*: every
  recurring goal is contract-fixed **except** income-like series — a goal
  that starts at retirement or runs for Lifetime. See *Escalation*.
- **`nature`** — *derived, informational only* (the model owner's §4.5):
  "Replenishing" means the goal still has payments beyond its carve window
  today, so a later plan carries it forward. Nothing in the engine branches
  on it. The CRM contract carries `lifetime` and `payments_fixed_at_start`
  instead.

### Escalation

Every payment is escalated from today at the goal's `inflation_percent`
(365.25-day years) **to its own date** — unless `payments_fixed_at_start`,
in which case the amount escalates only to the **first** payment and every
payment equals it (an EMI is signed; college fees lock at admission).
Income goals keep escalating, because income must track the cost of living.
Retired alternative: the July doc's per-occurrence escalation for every goal
nearly doubled a 20-year EMI (+89%); DECISIONS.md 2026-08-25 and 2026-08-27.

## The goal grid

Rows are whole years until the payment (`floor(days / 365.25)` — 365.25 is
load-bearing and decides the row); columns are negotiability; each cell is
the share of that payment that should be sitting in **debt / hybrid** at
that distance.

| years to payment | Non-negotiable | Semi-negotiable | Negotiable |
|---|---|---|---|
| 0–1 | 100% · 0% | 75% · 25% | 50% · 50% |
| 1–2 | 75% · 25% | 50% · 25% | 30% · 40% |
| 2–3 | 50% · 25% | 25% · 25% | 0% · 30% |
| 3–4 | 25% · 25% | 0% · 25% | — |
| 4–5 | 0% · 25% | — | — |

Each column has its own **reach** — 5, 4, 3 years. A payment further out
than its reach is the core corpus's job until it drifts into range. Only two
buckets exist.

### Slices and routes

Reading the grid downward turns share *changes* into dated **events** per
payment: a slice of new money enters a bucket the month the payment crosses
into a new row; where a hybrid share *drops* (non-negotiable, final year)
the hybrid slice **converts to debt** rather than fresh money entering. A
plan that starts with a payment already inside its window gets a catch-up:
the cumulative shares of the current row all enter at the plan start.

### Sizing — path-consistent, after tax

Each slice is sized by walking its route backwards from what it must
deliver: per leg, `principal = need / (growth × (1 − tax) + tax)`, growth
being the actual NAV ratio for that leg and tax the rate for that leg's
holding period. So a non-negotiable payment's hybrid slice is sized for
four years in hybrid, a taxed switch, then a year in debt, and delivers
exactly its share **net of every tax on the way**. This deliberately differs
from the model owner's document, which discounts each sleeve in place for the
full distance and comes out ~10% light once tax is counted (DECISIONS.md
2026-08-24). `goal_grid.py` keeps the doc-literal formula as the golden
reference so the owner's worked tables still reproduce.

## Taxation

Every bucket is **equity-taxed** — the debt sleeve holds arbitrage funds:
20% on gains held under a year, 12.5% beyond, with a **2-day year-boundary
grace**: a redemption within two days of completing a year counts as
long-term (the desk shifts the sale to cross the year). Applied at every
decision site — FIFO lot redemptions, slice sizing, and the settlement.
Tax is charged whenever money moves, not only when a goal is paid.
(DECISIONS.md 2026-08-24, `+goaltaxequity`.)

## Failure

A month where Core cannot fully fund a provisioning entry is **not** a
failure — the slice stays pending and re-sizes and retries every later
month. Failure means a **due payment** is still short after draining its own
sleeves, then Core, then every other goal's sleeves in reverse priority:
every pot empty. The simulation records the first such month and continues,
so diagnostics (workbook, CSV, comprehensive view) exist for infeasible
plans. Retired alternative: the July engine failed the moment Core missed a
chain entry, which declared 28 of 311 logged plans dead in their first month
for goals two or three years out (DECISIONS.md 2026-08-24).

## Investment streams

`investment_streams` is a single list — salary, business, rent, pension all
live here; streams differ only in when they stop. Each: `amount` (monthly,
as of the stream's `start_date`), `start_date`, `end_date_mode` ∈
`Fixed | At retirement` (`At retirement` stops at the solved month, exclusive;
`Fixed` runs through `end_date` inclusive, never truncated), and a step-up
(`step_up_percent`, `step_up_frequency`, `step_up_date` anchor) applied as
discrete events on anniversaries. All streams sum monthly. Income nets
against due goal payments first (step 3 above).

## One-time investments

`one_time_investments = [{name, date, amount}]` — value on the date, no PV
adjustment; each is a one-off inflow to Core on its date.

## Tax-lot accounting

`InvestmentPool` (Core and every slice) keeps FIFO `TaxLot`s. Redemptions
consume lots in order; per-lot tax = gain × rate by holding period (with the
grace above). `redeem_net_amount(target)` back-solves units to land on a
post-tax amount (used for provisioning and payments); `redeem_gross_amount`
sells a gross value (used for conversions).

## Retirement-date solver

`_solver_search()` binary-searches months in `[current_date, death_date]`,
recording the earliest success. If nothing depends on the retirement date —
no stream ending `At retirement` and no goal starting there — it is a single
feasibility check at `current_date`. Chosen-date mode (the UI's "At a chosen
date") runs one simulation at that month and, if infeasible, searches the
flat extra monthly SIP that makes it feasible, verified by a full run.

## Outputs

- `final_trans_df` — Core transactions (inflows, provisioning redemptions,
  payment redemptions) with tax.
- `pool_movements_df` — monthly debt/hybrid totals and flows.
- `goal_dfs` — per goal, the slices in chain-table shape (`inflow_from`,
  `inflow_date`, `outflow_date`, `place`, amounts, tax) for the workbook's
  action plan.
- `comprehensive_df` — month-end `Core Corpus Value`, `Debt Pool Value`,
  `Hybrid Pool Value` (totals across goals) and `<goal> Debt/Hybrid Value`
  (the per-goal breakdown of the same money — never add both), plus
  `Investment`, `Replenishing Payouts` (all goal payouts), and the netting
  attributions.

## Date discipline

`_NS_DTYPE = "datetime64[ns]"`; every `Date` column is cast with
`_ensure_date_ns` before any `merge_asof`. All input dates are snapped to
the first of the month (`_normalise_config_dates`) at the engine entry.

## Things that look weird but are intentional

- **There is no "retirement income" code path.** It is a recurring goal that
  starts at retirement and runs for Lifetime; the policy classifies it as
  income (keeps escalating) from its shape.
- **`Debt Pool Value` equals the sum of the per-goal debt columns.** Two
  views of one balance. A wealth total is Core + Debt + Hybrid only
  (DECISIONS.md 2026-08-25 — this was double-counted once).
- **A first movement can land a month after the calendar anniversary.**
  1,096 days is ≥ 3 × 365.25, so a 3-year reach on a June payment first
  moves in July. Tests pin this.
- **The doc-literal calculator disagrees with the engine on purpose.**
  `goal_grid.invest_today` reproduces the model owner's tables; the engine
  sizes path-consistently and after tax.
- **`glide_paths.py` still exists.** The v1 glide-path data is retired but
  the module and `GLIDEPATH_VERSION` are exported for compatibility;
  `run_simulation` accepts and ignores a `glide_paths` argument.
- **`generate_pseudo_nav` is a smooth compounding curve**, not real NAVs.
  Deterministic single-path simulation is the design.
