# Financial Planning Playground — start here

**What this is:** the firm's only financial-plan build. It began on
2026-07-17 as a frozen copy of the CRM team's engine (their handoff package);
since 2026-08-11 it has been the live, evolving model — the CRM no longer runs
one. Nothing here is a "byte-identical copy" any more; the engine version
stamp is the source of truth for what ran.

**Engine version:** `ENGINE_SOURCE_SHA` in `code/app/planning/engine.py`,
shown in the app header with its last-updated date. Currently
`v2grid+goaltaxequity+fixedstart`.

## The model in five sentences

A goal is a series of dated payments. One lookup table — the **goal grid** —
says, for each payment, how much should already be sitting in debt and in
hybrid given how many years away it is and how negotiable the goal is
(non-negotiable goals are pre-funded from five years out, semi-negotiable
four, negotiable three; anything further stays in the core corpus). Each
grid change is a dated lump movement out of the core corpus, and each lump is
sized along the route it will actually travel, taxed at every hop, so the
payment is met after tax. Goals are funded in priority order; income nets
against due payments first; a plan fails only when every pot is empty.
`find_retirement_date` binary-searches the earliest month for which that
simulation succeeds.

Read `v3_docs/SIMULATION_MODEL.md` for the whole thing.

## Quickstart

```bash
python -m venv .venv
.venv/Scripts/activate            # Windows; source .venv/bin/activate elsewhere
pip install -r requirements.txt
streamlit run streamlit_app.py
pytest code/tests/test_planning_engine.py code/tests/test_goal_grid.py \
       code/tests/test_planning_oracle.py code/tests/test_crm_contract.py \
       code/tests/test_parking.py code/tests/test_advisor_workbook.py -q   # 187 passed expected
```

## What's in the box

| path | what |
|---|---|
| `streamlit_app.py` | the planner: form, run, results, downloads, version history by phone |
| `pages/Goal_parking.py` | upload the CRM purposes export → per-goal parking schedule |
| `code/app/planning/engine.py` | solver + simulator + settlement |
| `code/app/planning/grid_engine.py` | grid slice plans, path-consistent sizing, chain tables |
| `code/app/planning/goal_grid.py` | doc-literal reference calculator (golden tests vs the model owner's tables) |
| `code/app/planning/parking.py` | parking schedule from a CRM goal row |
| `code/app/planning/validation.py`, `schemas.py` | input rules, risk-profile → core return |
| `code/app/planning/advisor_export.py` | advisor workbook: formulas with cached results, blue values / black formulas (DECISIONS 2026-11-27) |
| `code/tests/` | executable spec (six files, 187 tests) |
| `code/tools/verify_workbook_in_excel.py` | recalculates a downloaded workbook in real Excel and checks every formula (Windows + Excel) |
| `crm_samples/` | CRM goals-contract samples + field notes |
| `v3_docs/SIMULATION_MODEL.md` | **canonical: how the model works** |
| `v3_docs/DECISIONS.md` | **canonical: why**, newest first, with measured impact |
| `docs/` | July 2026 handoff contracts, demo and audit — **v1, historical** |

App-coupled files kept as reference and not used by the playground:
`service.py`, `glide_paths_repo.py`, `plans_repo.py`, `routes.py`,
`glide_paths.py` (the retired v1 glide-path data; still exported for
compatibility).

## Ground rules for changing the model

1. **Bump the stamp.** Any change to numeric behaviour appends a tag to
   `ENGINE_SOURCE_SHA` and updates `ENGINE_UPDATED`.
2. **Write the decision.** A `v3_docs/DECISIONS.md` entry: what changed,
   why, trade-offs, when to revisit.
3. **Re-baseline with attribution.** The golden masters in
   `test_planning_engine.py` are re-pinned with a docstring attributing
   every delta; unexplained drift is a bug, not a re-baseline.
4. **Measure the impact.** Replay the logged corpus before and after (the
   version-history sheet holds every run) and record the verdict changes in
   the decision entry. Every model change to date has one.
5. **Keep the suite green.**

## Reading order

1. This file.
2. `v3_docs/SIMULATION_MODEL.md` — the model. Non-negotiable read.
3. `v3_docs/DECISIONS.md` — before changing anything. Several things that
   look wrong are deliberate and measured.
4. `code/tests/test_goal_grid.py` — the model owner's worked tables as tests.
5. `crm_samples/README_contract_notes.md` — what the CRM receives and why.

## Contact

Model owner (design, the goal-grid documents): Punit Patel. Build owner:
Shresth Gupta.
