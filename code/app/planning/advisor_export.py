"""Build the multi-sheet advisor Excel workbook - with live formulas.

History
-------
Began as a faithful port of Punit Patel's v3 ``advisor_export.py`` (commit
``1515f1e``; ``infinite_id``/``family_name`` injected by the route). On
2026-11-27 the write layer was rebuilt so the workbook carries FORMULAS
wherever a number follows from other cells, instead of pasted values
(DECISIONS.md 2026-11-27). The movement logic (Action Plan chain walk,
pool actions) is unchanged.

What is a value and what is a formula
-------------------------------------
Values, in BLUE: what the client entered, and what only the simulation can
produce - the units each pot holds each month (FIFO lots, tax, grid timing,
retries and raids), the solved retirement date, each movement's gross and
tax, the inflows and outflows of the debt and hybrid pools.

Formulas, in BLACK: everything that follows from those - the NAV of every
pot from its return assumption, every rupee value (units x NAV), every
total, each goal's amount grown at its inflation, the full payment schedule,
the monthly investment from each stream's step-ups, the income-vs-payment
netting, pool balances rolled forward, the wealth snapshot at retirement,
and the Summary sheet.

Two guarantees
--------------
1. Every formula is written WITH its computed result (an XlsxWriter cached
   value), so the file shows numbers even where nothing recalculates -
   Excel's Protected View for downloaded files, mail and chat previews,
   pandas. Excel recalculates on open and gets the same numbers.
2. Every formula column is replicated in Python and checked against the
   engine before it is written. A column whose replica does not match the
   engine is written as values instead (``_close``), so an engine change
   can never put a wrong formula in front of an advisor. The tests assert
   that the standard scenarios get formulas, so a fallback cannot go
   unnoticed. ``code/tools/verify_workbook_in_excel.py`` recalculates a
   workbook in real Excel and compares every formula with its cached value.

Sheets
------
 Summary (written by the app through the ``summary`` callback), Personal &
 Corpus (with the model assumptions), Investment Streams, One-time
 Investments, Goals, Goal Payments, Picklists, Simulation Result, Action
 Plan, one G{nn} sheet per goal with movements, Income & Pools, Comprehensive
 Monthly, Investment Schedule, Units (engine), How to read.

Returns raw ``bytes``.
"""

import io
import math
import re

import numpy as np
import pandas as pd
import xlsxwriter
from dateutil.relativedelta import relativedelta
from xlsxwriter.utility import xl_col_to_name, xl_rowcol_to_cell

from app.planning.engine import (
    _DEFAULT_INSTRUMENT_PARAMS,
    _FREQ_TO_MONTHS,
    _nav_value,
    _normalise_config_dates,
    _resolve_goals,
    _resolve_recurring_occurrences,
    calculate_investment_cashflows,
    expand_recurring_goal_to_tranches,
)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_GOAL_TYPE_TO_ADVISOR = {
    "Non-Negotiable": "Non-negotiable",
    "Semi-Negotiable": "Semi-negotiable",
    "Negotiable": "Negotiable",
}
_FREQ_TO_ADVISOR = {
    "Monthly": "Monthly",
    "Quarterly": "Quarterly",
    "Half-Yearly": "Half-yearly",
    "Annual": "Annual",
}
_FREQ_MONTHS = {"Monthly": 1, "Quarterly": 3, "Half-Yearly": 6, "Annual": 12}
# The lookup table written to Picklists (named FreqTable). MATCH/VLOOKUP are
# case-insensitive, so it serves both "Half-Yearly" (streams) and
# "Half-yearly" (the Goals sheet's advisor casing).
_FREQ_TABLE = [("Monthly", 1), ("Quarterly", 3), ("Half-yearly", 6), ("Annual", 12)]

ADVISOR_GOAL_COLUMNS = [
    "Client Name", "M3_ID", "Goal_ID", "Goal_name", "Goal_desc", "Goal_type",
    "Goal_nature", "Goal_structure", "Goal_start_date", "Goal_end_date",
    "Goal_amt_total", "Goal_amt_per_occurrence", "Goal_frequency",
    "Goal_occurrences", "Requirement_escalation_pct",
    "Requirement_escalation_frequency", "Inflation_assumption_pct",
    "Goal_status", "Goal_phase", "Created_date", "Last_modified_date",
    "Validation_flag", "Remarks_advisory",
]
# Appended AFTER the contract columns (so header-based readers of the old
# layout are unaffected): the inputs the formulas need.
GOAL_INPUT_COLUMNS = [
    "Amount_today_Rs", "Start_mode", "Start_date_input", "End_mode",
    "End_date_input", "Occurrences_input", "Payments_fixed_at_start",
    "Months_between_payments",
]

_CAVEAT = (
    "Amounts assume the modelled returns — re-export before executing a future "
    "movement. Dates are firm; rupee amounts are projections."
)

_EXCEL_INVALID_RE = re.compile(r"[\[\]:*?/\\]")

# Presentation
BLUE = "1F4FD8"      # values: typed in, or produced by the simulation
INK = "1C2430"       # formulas
NAVY = "16294B"
GREY = "5A6472"
INR_FMT = r'[>=10000000]##\,##\,##\,##0;[>=100000]##\,##\,##0;##,##0'
_NUM_FORMATS = {
    "text": None, "inr": INR_FMT, "date": "mmm yyyy", "day": "dd mmm yyyy",
    "pct": "0.0%", "nav": "0.0000", "units": "#,##0.0000", "num1": "0.0",
    "num2": "0.00", "int": "0", "num": "General",
}

# Sheet names
S_PERSONAL = "Personal & Corpus"
S_STREAMS = "Investment Streams"
S_ONE_TIME = "One-time Investments"
S_GOALS = "Goals"
S_PAYMENTS = "Goal Payments"
S_PICK = "Picklists"
S_RESULT = "Simulation Result"
S_ACTION = "Action Plan"
S_POOLS = "Income & Pools"
S_MONTHLY = "Comprehensive Monthly"
S_SCHEDULE = "Investment Schedule"
S_UNITS = "Units (engine)"
S_README = "How to read"

# Comprehensive Monthly columns this module adds (CSV-compatible names first).
C_TOTAL = "Total Wealth (Rs)"
C_GOAL_TRANCHES = "Goal Tranches (Rs)"
C_GOAL_DEBT = "Goal Debt (Rs)"
C_GOAL_HYBRID = "Goal Hybrid (Rs)"
_POOL_VALUE_COLS = ("Core Corpus Value", "Debt Pool Value", "Hybrid Pool Value")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _fmt_mon_yyyy(val) -> str | None:
    """'Mon YYYY' text (kept for callers; the workbook now writes real dates)."""
    ts = _month(val)
    return None if ts is None else ts.strftime("%b %Y")


def _month(val):
    """A Timestamp (or None) - the workbook writes real dates, shown 'mmm yyyy'."""
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    try:
        return pd.Timestamp(val)
    except Exception:
        return None


def _num(v, default=0.0):
    try:
        if v is None or pd.isna(v):
            return default
    except (TypeError, ValueError):
        pass
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _mdiff(a, b) -> int:
    """Whole months from a to b (both on the month grid)."""
    a, b = pd.Timestamp(a), pd.Timestamp(b)
    return (b.year - a.year) * 12 + (b.month - a.month)


def _close(engine_vals, replica_vals, tol=0.01) -> bool:
    """True when the Python replica of a formula matches the engine everywhere."""
    a = np.asarray([_num(v) for v in engine_vals], dtype=float)
    b = np.asarray([_num(v) for v in replica_vals], dtype=float)
    if a.shape != b.shape:
        return False
    if a.size == 0:
        return True
    return bool(np.all(np.abs(a - b) <= tol + 1e-9 * np.abs(a)))


def q(sheet: str) -> str:
    """A sheet name quoted for use in a formula."""
    return "'" + sheet.replace("'", "''") + "'"


def cell(row: int, col: int, absolute=False) -> str:
    return xl_rowcol_to_cell(row, col, row_abs=absolute, col_abs=absolute)


def ref(sheet: str, row: int, col: int, absolute=True) -> str:
    return f"{q(sheet)}!{cell(row, col, absolute)}"


def rng(sheet: str, r0: int, c0: int, r1: int, c1: int) -> str:
    return f"{q(sheet)}!{cell(r0, c0, True)}:{cell(r1, c1, True)}"


def _serial(ts) -> float:
    """Excel date serial (the cached result of a date formula)."""
    t = pd.Timestamp(ts)
    return float((t.normalize() - pd.Timestamp("1899-12-30")).days)


# ---------------------------------------------------------------------------
# Book: formats + typed writes
# ---------------------------------------------------------------------------

class Book:
    """Thin layer over XlsxWriter: one format cache, value vs formula writes.

    ``value`` writes a blue cell (typed in, or a simulation output);
    ``formula`` writes a black cell with its cached result.
    """

    def __init__(self):
        self.buf = io.BytesIO()
        self.wb = xlsxwriter.Workbook(self.buf, {
            "in_memory": True, "nan_inf_to_errors": True,
            "strings_to_numbers": False, "strings_to_formulas": False,
            "strings_to_urls": False,
        })
        self._fmts = {}

    def fmt(self, kind="text", role="value", **extra):
        key = (kind, role, tuple(sorted(extra.items())))
        if key not in self._fmts:
            props = {"font_name": "Calibri", "font_size": 10, "valign": "vcenter"}
            nf = _NUM_FORMATS.get(kind)
            if nf:
                props["num_format"] = nf
            if role == "value":
                props["font_color"] = BLUE
            elif role == "formula":
                props["font_color"] = INK
            elif role == "header":
                props.update({"bold": True, "font_color": "FFFFFF",
                              "bg_color": NAVY, "text_wrap": True,
                              "border": 1, "border_color": "C9D1DC"})
            elif role == "label":
                props.update({"bold": True, "font_color": INK})
            elif role == "note":
                props.update({"italic": True, "font_color": GREY, "text_wrap": True})
            props.update(extra)
            self._fmts[key] = self.wb.add_format(props)
        return self._fmts[key]

    def value(self, ws, r, c, v, kind="text", **extra):
        f = self.fmt(kind, "value", **extra)
        if v is None or v is pd.NaT or v is pd.NA:
            ws.write_blank(r, c, None, f)
            return
        if isinstance(v, bool) or isinstance(v, np.bool_):
            ws.write_boolean(r, c, bool(v), f)
            return
        if isinstance(v, pd.Timestamp) or hasattr(v, "strftime"):
            d = pd.Timestamp(v)
            if pd.isna(d):
                ws.write_blank(r, c, None, f)
                return
            dk = kind if kind in ("date", "day") else "date"
            ws.write_datetime(r, c, d.to_pydatetime(), self.fmt(dk, "value", **extra))
            return
        if isinstance(v, (int, float, np.integer, np.floating)):
            if isinstance(v, float) and math.isnan(v):
                ws.write_blank(r, c, None, f)
            else:
                ws.write_number(r, c, float(v), f)
            return
        ws.write_string(r, c, str(v), f)

    def formula(self, ws, r, c, text, cached, kind="inr", **extra):
        f = self.fmt(kind, "formula", **extra)
        if cached is None or cached is pd.NaT:
            cv = ""
        elif isinstance(cached, pd.Timestamp) or (hasattr(cached, "strftime")
                                                   and not isinstance(cached, str)):
            cv = _serial(cached)
        elif isinstance(cached, (bool, np.bool_)):
            cv = int(bool(cached))
        elif isinstance(cached, (int, float, np.integer, np.floating)):
            cv = float(cached)
        else:
            cv = str(cached)
        ws.write_formula(r, c, text if text.startswith("=") else "=" + text, f, cv)

    def header(self, ws, r, headers, widths=None):
        for j, h in enumerate(headers):
            ws.write_string(r, j, str(h), self.fmt("text", "header"))
            if widths:
                ws.set_column(j, j, widths[j] if j < len(widths) else widths[-1])
        ws.set_row(r, 30)

    def label(self, ws, r, c, text):
        ws.write_string(r, c, text, self.fmt("text", "label"))

    def note(self, ws, r, c, text):
        ws.write_string(r, c, text, self.fmt("text", "note"))

    def name(self, name, sheet, row, col, row1=None, col1=None):
        if row1 is None:
            self.wb.define_name(name, "=" + ref(sheet, row, col))
        else:
            self.wb.define_name(name, "=" + rng(sheet, row, col, row1, col1))

    def close(self) -> bytes:
        self.wb.close()
        self.buf.seek(0)
        return self.buf.getvalue()


# ---------------------------------------------------------------------------
# Action Plan logic (unchanged chain walk; Date is now a real month)
# ---------------------------------------------------------------------------

def _sanitise_sheet_name(goal_id: str, goal_name: str) -> str:
    """``G{nn} {goal name}``: Excel-invalid chars removed, <= 31 chars.

    The ``G{nn}`` prefix keeps names unique when truncations collide. A
    trailing apostrophe is stripped (Excel rejects one at either end).
    """
    clean = _EXCEL_INVALID_RE.sub("", goal_name).strip()
    raw = f"{goal_id} {clean}"[:31]
    return raw.rstrip("'").rstrip()


def _is_pass_through(row) -> bool:
    """A zero-duration, zero-tax, exact pass-through chain row (D-P214-3)."""
    try:
        inflow_date = pd.Timestamp(row["inflow_date"])
        outflow_date = pd.Timestamp(row["outflow_date"])
        if pd.isna(outflow_date):
            return False
        if inflow_date != outflow_date:
            return False
        tax = float(row.get("tax_out_of_outflow") or 0)
        if tax != 0.0:
            return False
        inflow = float(row.get("inflow_amount") or 0)
        outflow = float(row.get("total_outflow_amount") or 0)
        return inflow == outflow
    except Exception:
        return False


def _resolve_effective_source(row, id_to_row: dict):
    """Walk back from row.inflow_from, skipping pass-throughs (None = Core)."""
    inflow_from = row.get("inflow_from")
    for _ in range(50):
        if str(inflow_from).lower() == "core corpus":
            return None
        src = id_to_row.get(inflow_from)
        if src is None:
            return None
        if not _is_pass_through(src):
            return src
        inflow_from = src.get("inflow_from")
    return id_to_row.get(inflow_from)


_ACTION_COLS = ["Date", "Goal", "Action", "From", "To",
                "Gross (Rs)", "Tax (Rs)", "Net (Rs)"]


def _tranche_goal_name(label: str) -> str:
    """Strip the '(i/n)' tranche suffix from a goal_dfs key."""
    m = re.match(r"^(.+?) \(\d+/\d+\)$", label)
    return m.group(1) if m else label


def _build_action_rows(goal_dfs: dict, goals_config: list) -> pd.DataFrame:
    """Invest / Switch / Pay out rows from every goal's chain table (D-P213-1).

    Same rules as the v3 port: Invest = chain head from core; Switch = a
    bucket row fed by another bucket; Pay out = the goal row. Pass-through
    rows collapse (D-P214-2/3). Rows are summed by (month, goal, action,
    from, to) and sorted chronologically (they used to sort as 'Mon YYYY'
    text, i.e. alphabetically).
    """
    if not goal_dfs:
        return pd.DataFrame(columns=_ACTION_COLS)

    goal_id_map: dict[str, str] = {}
    for idx, g in enumerate(goals_config or [], start=1):
        if str(g.get("nature", "")).lower() != "replenishing":
            goal_id_map[g.get("name", "")] = f"G{idx:02d}"

    raw_rows: list[dict] = []
    for label, gdf in (goal_dfs or {}).items():
        goal_name = _tranche_goal_name(label)
        goal_id = goal_id_map.get(goal_name, "")
        id_to_row: dict = {r["id"]: r for _, r in gdf.iterrows()}

        def emit(date, action, frm, to, gross, tax, net):
            raw_rows.append({"Date": _month(date), "Goal": goal_name,
                             "Goal_ID_order": goal_id, "Action": action,
                             "From": frm, "To": to, "Gross (Rs)": gross,
                             "Tax (Rs)": tax, "Net (Rs)": net})

        for _, r in gdf.iterrows():
            place = str(r.get("place", "")).lower()
            is_head = str(r.get("inflow_from")).lower() == "core corpus"
            if is_head:
                if _is_pass_through(r):
                    continue
                amt = float(r.get("inflow_amount") or 0)
                emit(r.get("inflow_date"), "Invest", "Core Corpus",
                     str(r.get("place", "")).title(), amt, 0.0, amt)
            elif place == "goal":
                src = _resolve_effective_source(r, id_to_row)
                net = float(r.get("inflow_amount") or 0)
                if src is None:
                    emit(r.get("inflow_date"), "Pay out", "Core Corpus",
                         "Goal payout", net, 0.0, net)
                else:
                    emit(r.get("inflow_date"), "Pay out",
                         str(src.get("place", "")).title(), "Goal payout",
                         float(src.get("total_outflow_amount") or 0),
                         float(src.get("tax_out_of_outflow") or 0), net)
            else:
                if _is_pass_through(r):
                    continue
                src = _resolve_effective_source(r, id_to_row)
                net = float(r.get("inflow_amount") or 0)
                if src is None:
                    emit(r.get("inflow_date"), "Invest", "Core Corpus",
                         str(r.get("place", "")).title(), net, 0.0, net)
                else:
                    if str(src.get("place", "")).lower() == "goal":
                        continue
                    emit(src.get("outflow_date"), "Switch",
                         str(src.get("place", "")).title(),
                         str(r.get("place", "")).title(),
                         float(src.get("total_outflow_amount") or 0),
                         float(src.get("tax_out_of_outflow") or 0), net)

    if not raw_rows:
        return pd.DataFrame(columns=_ACTION_COLS)
    df = pd.DataFrame(raw_rows)
    agg = (df.groupby(["Date", "Goal", "Goal_ID_order", "Action", "From", "To"],
                      dropna=False)
           .agg({"Gross (Rs)": "sum", "Tax (Rs)": "sum", "Net (Rs)": "sum"})
           .reset_index())
    agg = agg.sort_values(["Date", "Goal_ID_order", "Action"], kind="mergesort")
    return agg.drop(columns=["Goal_ID_order"]).reset_index(drop=True)[_ACTION_COLS]


def _build_pool_action_rows(pool_movements_df) -> pd.DataFrame:
    """Advisor action rows read off the aggregate pool movements (D-P213-5)."""
    if pool_movements_df is None or pool_movements_df.empty:
        return pd.DataFrame(columns=_ACTION_COLS)
    rows = []
    for _, r in pool_movements_df.iterrows():
        date = _month(r.get("Date"))
        debt_in = float(r.get("Inflow to Debt") or 0)
        debt_out = float(r.get("Outflow from Debt") or 0)
        hybrid_in = float(r.get("Inflow to Hybrid") or 0)
        hybrid_out = float(r.get("Outflow from Hybrid") or 0)
        base = {"Date": date, "Goal": "Replenishing (pool)", "Tax (Rs)": 0.0}
        if debt_in > 0 and hybrid_out > 0:
            rows.append({**base, "Action": "Switch", "From": "Hybrid", "To": "Debt",
                         "Gross (Rs)": hybrid_out, "Net (Rs)": debt_in})
        elif debt_in > 0:
            rows.append({**base, "Action": "Pool top-up", "From": "Core Corpus",
                         "To": "Debt", "Gross (Rs)": debt_in, "Net (Rs)": debt_in})
        if hybrid_in > 0:
            rows.append({**base, "Action": "Pool top-up", "From": "Core Corpus",
                         "To": "Hybrid", "Gross (Rs)": hybrid_in, "Net (Rs)": hybrid_in})
        if debt_out > 0:
            rows.append({**base, "Action": "Pay out", "From": "Debt",
                         "To": "Goal payout", "Gross (Rs)": debt_out,
                         "Net (Rs)": debt_out})
    if not rows:
        return pd.DataFrame(columns=_ACTION_COLS)
    return pd.DataFrame(rows, columns=_ACTION_COLS)


def _build_action_plan_sheet(goal_dfs, pool_movements_df, goals_config) -> pd.DataFrame:
    """All movements, chronological (goal chains first within a month)."""
    a = _build_action_rows(goal_dfs, goals_config)
    p = _build_pool_action_rows(pool_movements_df)
    if a.empty and p.empty:
        return pd.DataFrame(columns=_ACTION_COLS)
    combined = pd.concat([x for x in (a, p) if not x.empty], ignore_index=True)
    return combined.sort_values("Date", kind="mergesort").reset_index(drop=True)


def _pool_source_label(debt_in, debt_out, hybrid_in, hybrid_out) -> str:
    parts = []
    if debt_in > 0 and hybrid_out > 0:
        parts.append("Hybrid->Debt transfer")
    elif debt_in > 0:
        parts.append("Core->Debt top-up")
    if hybrid_in > 0:
        parts.append("Core->Hybrid top-up")
    if debt_out > 0:
        parts.append("Goal payout")
    return "; ".join(parts) if parts else "Idle"


# ---------------------------------------------------------------------------
# Python replicas of the formulas (each checked against the engine)
# ---------------------------------------------------------------------------

def _stream_month_amount(stream, d, current, retirement) -> float:
    """Replica of the Investment Schedule formula for one stream, one month."""
    start = pd.Timestamp(stream["start_date"])
    s_start = max(start, current)
    if stream.get("end_date_mode", "Fixed") == "At retirement":
        active = s_start <= d < retirement
    else:
        end = stream.get("end_date")
        active = end is not None and s_start <= d <= pd.Timestamp(end)
    if not active:
        return 0.0
    step = _FREQ_TO_MONTHS.get(stream.get("step_up_frequency", "Annual")) or 0
    pct = _num(stream.get("step_up_percent"))
    n = 0
    if step:
        anchor = pd.Timestamp(stream.get("step_up_date") or current)
        before = (_mdiff(anchor, start) // step) if anchor <= start else 0
        n = max(0, _mdiff(anchor, d) // step - before)
    return float(stream["amount"]) * (1.0 + pct / 100.0) ** n


def _payment_fv(goal, pay_date, current) -> float:
    """Replica of the Goal Payments amount formula."""
    pv = float(goal["amount"])
    infl = float(goal.get("inflation_percent", 0.0)) / 100.0
    start = pd.Timestamp(goal["start_date"])
    grows_to = start if (goal.get("structure") == "Lumpsum"
                         or goal.get("payments_fixed_at_start")) else pd.Timestamp(pay_date)
    years = max(0.0, (grows_to - current).days / 365.25)
    return pv * (1.0 + infl) ** years


# ---------------------------------------------------------------------------
# The writer
# ---------------------------------------------------------------------------

class _Writer:
    """Lays the workbook out and writes it. Rows are 0-based (XlsxWriter)."""

    def __init__(self, config, result, comprehensive_df, snapshot, goal_dfs,
                 pool_movements_df, instrument_params):
        self.raw_config = config
        self.config = _normalise_config_dates(config)
        self.result = result or {}
        self.comp = (comprehensive_df.reset_index(drop=True)
                     if comprehensive_df is not None and not comprehensive_df.empty
                     else None)
        self.snapshot = snapshot
        self.goal_dfs = goal_dfs or {}
        self.pools = (pool_movements_df.reset_index(drop=True)
                      if pool_movements_df is not None and not pool_movements_df.empty
                      else None)
        self.ip = instrument_params or _DEFAULT_INSTRUMENT_PARAMS
        self.rates = {"core": float(self.ip["core_corpus"]["return"]),
                      "debt": float(self.ip["debt"]["return"]),
                      "hybrid": float(self.ip["hybrid"]["return"])}

        self.current = pd.Timestamp(self.config["current_date"])
        self.death = self.current + pd.DateOffset(years=int(
            self.config.get("target_lifetime", 90) - self.config.get("current_age", 30)))
        rd = self.result.get("retirement_date")
        self.retirement = pd.Timestamp(rd) if rd is not None else None
        self.goals = self.config.get("goals", []) or []
        self.streams = self.config.get("investment_streams", []) or []
        self.one_time = self.config.get("one_time_investments", []) or []
        # Goals resolved exactly as the engine resolves them for this run.
        res_date = self.retirement if self.retirement is not None else self.death
        self.resolved = _resolve_goals(self.goals, res_date, self.death)
        self.tranches = [expand_recurring_goal_to_tranches(g, self.current)
                         for g in self.resolved]
        self.refs = {"goals": [], "monthly": None, "snapshot": None}
        self.formula_columns = {}   # (sheet, column header) -> True/False (formula or values)

    # -- layout constants ---------------------------------------------------
    def goal_row(self, i):          # Goals sheet row of goal i (0-based index)
        return 1 + i

    GC = {name: j for j, name in enumerate(ADVISOR_GOAL_COLUMNS + GOAL_INPUT_COLUMNS)}

    def gref(self, i, col_name, absolute=True):
        return ref(S_GOALS, self.goal_row(i), self.GC[col_name], absolute)

    # -- sheets -------------------------------------------------------------
    def personal(self, bk, ws):
        bk.header(ws, 0, ["Field", "Value"], [44, 18])
        cfg = self.config
        for r, label, v, kind in ((1, "Current Date", self.current, "date"),
                                  (2, "Current Age", _num(cfg.get("current_age")), "num"),
                                  (3, "Target Lifetime (yrs)", _num(cfg.get("target_lifetime")), "num"),
                                  (4, "Current Corpus (₹)", _num(cfg.get("current_corpus")), "inr")):
            bk.label(ws, r, 0, label)
            bk.value(ws, r, 1, v, kind)
        bk.label(ws, 6, 0, "Model assumptions")
        rows = [
            (7, "Risk profile", self.config.get("risk_profile", "Balanced"), "text"),
            (8, "Core corpus return (a year)", self.rates["core"], "pct"),
            (9, "Debt return (a year)", self.rates["debt"], "pct"),
            (10, "Hybrid return (a year)", self.rates["hybrid"], "pct"),
            (11, "Tax when goal money is sold - short term",
             float(self.ip["core_corpus"].get("stcg_tax", 0.20)), "pct"),
            (12, "Tax when goal money is sold - long term",
             float(self.ip["core_corpus"].get("ltcg_tax", 0.125)), "pct"),
        ]
        for r, label, v, kind in rows:
            ws.write_string(r, 0, label, bk.fmt("text", "label"))
            bk.value(ws, r, 1, v, kind)
        ws.write_string(13, 0, "Plan end (target lifetime)", bk.fmt("text", "label"))
        bk.formula(ws, 13, 1, "EDATE(CurrentDate,12*INT(TargetLifetime-CurrentAge))",
                   self.death, "date")
        bk.note(ws, 15, 0, "NAVs grow from the Current Date at these returns: "
                           "NAV = 100 x (1 + return) ^ (days / 365).")
        for nm, r in (("CurrentDate", 1), ("CurrentAge", 2), ("TargetLifetime", 3),
                      ("CurrentCorpus", 4), ("CoreReturn", 8), ("DebtReturn", 9),
                      ("HybridReturn", 10), ("PlanEnd", 13)):
            bk.name(nm, S_PERSONAL, r, 1)

    def streams_sheet(self, bk, ws):
        heads = ["Name", "Amount (₹/month at start)", "Start Date", "End Mode",
                 "End Date", "Step-up %", "Step-up Frequency", "Step-up Anchor",
                 "Series starts", "Step-up every (months)", "Step-up anchor used",
                 "Step-ups before start"]
        bk.header(ws, 0, heads, [24, 16, 12, 14, 12, 10, 14, 13, 12, 12, 13, 12])
        for i, s in enumerate(self.streams):
            r = 1 + i
            er = r + 1
            mode = s.get("end_date_mode", "At retirement")
            start = pd.Timestamp(s["start_date"])
            bk.value(ws, r, 0, s.get("name"))
            bk.value(ws, r, 1, _num(s.get("amount")), "inr")
            bk.value(ws, r, 2, start, "date")
            bk.value(ws, r, 3, mode)
            bk.value(ws, r, 4, _month(s.get("end_date")) if mode == "Fixed" else None, "date")
            bk.value(ws, r, 5, _num(s.get("step_up_percent")), "num1")
            bk.value(ws, r, 6, s.get("step_up_frequency"))
            bk.value(ws, r, 7, _month(s.get("step_up_date")), "date")
            step = _FREQ_TO_MONTHS.get(s.get("step_up_frequency", "Annual")) or 0
            anchor = pd.Timestamp(s.get("step_up_date") or self.current)
            before = (_mdiff(anchor, start) // step) if (step and anchor <= start) else 0
            bk.formula(ws, r, 8, f"MAX(C{er},CurrentDate)", max(start, self.current), "date")
            bk.formula(ws, r, 9, f"IFERROR(VLOOKUP(G{er},FreqTable,2,FALSE),0)", step, "int")
            bk.formula(ws, r, 10, f'IF(H{er}="",CurrentDate,H{er})', anchor, "date")
            bk.formula(ws, r, 11,
                       f"IF(J{er}=0,0,IF(K{er}<=C{er},INT(((YEAR(C{er})-YEAR(K{er}))*12"
                       f"+MONTH(C{er})-MONTH(K{er}))/J{er}),0))", before, "int")
        n = max(1, len(self.streams))
        bk.name("StreamAmount", S_STREAMS, 1, 1, n, 1)
        bk.name("StreamStart", S_STREAMS, 1, 2, n, 2)

    def one_time_sheet(self, bk, ws):
        bk.header(ws, 0, ["Name", "Date", "Amount (₹ FV at date)"], [28, 12, 18])
        for i, w in enumerate(self.one_time):
            bk.value(ws, 1 + i, 0, w.get("name"))
            bk.value(ws, 1 + i, 1, _month(w.get("date")), "date")
            bk.value(ws, 1 + i, 2, _num(w.get("amount")), "inr")
        bk.name("OneTimeAmount", S_ONE_TIME, 1, 2, max(1, len(self.one_time)), 2)

    def goals_sheet(self, bk, ws):
        heads = ADVISOR_GOAL_COLUMNS + GOAL_INPUT_COLUMNS
        widths = [16, 10, 8, 24, 22, 15, 15, 12, 12, 12, 15, 15, 12, 11, 11, 12, 11,
                  9, 10, 12, 12, 9, 14, 15, 13, 13, 13, 13, 12, 12, 12]
        bk.header(ws, 0, heads, widths)
        now = pd.Timestamp.now().normalize()
        C = self.GC
        ok = {"fv": True, "occ": True, "end": True}
        rows = []
        for i, (g, gr) in enumerate(zip(self.goals, self.resolved)):
            start = pd.Timestamp(gr["start_date"])
            lump = g.get("structure") == "Lumpsum"
            months = _FREQ_MONTHS.get(g.get("frequency")) if not lump else None
            engine_occ = None if lump else _resolve_recurring_occurrences(gr, self.death)
            # replica of the occurrences formula
            occ_rep = engine_occ
            if not lump:
                mode = g.get("end_mode") or "Occurrences"
                if months and mode in ("Lifetime", "Fixed date"):
                    end = self.death if mode == "Lifetime" else pd.Timestamp(g.get("end_date") or start)
                    occ_rep = 0 if end < start else _mdiff(start, end) // months + 1
                else:
                    occ_rep = int(g.get("occurrences", 1) or 0)
                ok["occ"] &= (occ_rep == engine_occ)
            fv = float(g["amount"]) * (1 + float(g["inflation_percent"]) / 100.0) ** max(
                0.0, (start - self.current).days / 365.25)
            first = self.tranches[i][0][1] if self.tranches[i] else None
            if first is not None:
                ok["fv"] &= _close([first], [fv])
            end_date = (start + relativedelta(months=months * (int(engine_occ) - 1))
                        if (not lump and months and engine_occ) else None)
            rows.append((g, gr, start, lump, months, engine_occ, fv, end_date))

        for i, (g, gr, start, lump, months, occ, fv, end_date) in enumerate(rows):
            r = self.goal_row(i)
            er = r + 1
            L = lambda name: f"{xl_col_to_name(C[name])}{er}"
            vals = {
                "Client Name": self.raw_config.get("client_name", ""),
                "M3_ID": self.raw_config.get("m3_id", ""),
                "Goal_ID": f"G{i + 1:02d}", "Goal_name": g.get("name", ""),
                "Goal_desc": g.get("description", ""),
                "Goal_type": _GOAL_TYPE_TO_ADVISOR.get(g.get("type"), g.get("type")),
                "Goal_nature": g.get("nature"), "Goal_structure": g.get("structure"),
                "Goal_frequency": None if lump else _FREQ_TO_ADVISOR.get(g.get("frequency")),
                "Requirement_escalation_frequency": "Annual",
                "Goal_status": "Active", "Goal_phase": "Glide path",
                "Validation_flag": "OK", "Remarks_advisory": "",
            }
            for name, v in vals.items():
                bk.value(ws, r, C[name], v)
            bk.value(ws, r, C["Requirement_escalation_pct"],
                     float(g["inflation_percent"]) / 100.0, "pct")
            bk.value(ws, r, C["Created_date"], now, "day")
            bk.value(ws, r, C["Last_modified_date"], now, "day")
            # inputs the formulas read
            at_ret = str(g.get("start_date_mode", "Fixed")).lower() == "at retirement"
            bk.value(ws, r, C["Amount_today_Rs"], float(g["amount"]), "inr")
            bk.value(ws, r, C["Start_mode"], "At retirement" if at_ret else "Fixed")
            bk.value(ws, r, C["Start_date_input"], None if at_ret else _month(g.get("start_date")), "date")
            bk.value(ws, r, C["End_mode"], None if lump else (g.get("end_mode") or "Occurrences"))
            bk.value(ws, r, C["End_date_input"], None if lump else _month(g.get("end_date")), "date")
            bk.value(ws, r, C["Occurrences_input"],
                     None if lump else (int(g["occurrences"]) if g.get("occurrences") is not None else None), "int")
            bk.value(ws, r, C["Payments_fixed_at_start"],
                     "Yes" if (not lump and g.get("payments_fixed_at_start")) else "No")
            if lump:
                bk.value(ws, r, C["Months_between_payments"], None)
            else:
                bk.formula(ws, r, C["Months_between_payments"],
                           f"IFERROR(VLOOKUP({L('Goal_frequency')},FreqTable,2,FALSE),0)",
                           months or 0, "int")
            # formulas
            bk.formula(ws, r, C["Goal_start_date"],
                       f'IF({L("Start_mode")}="At retirement",RetirementDate,{L("Start_date_input")})',
                       start, "date")
            bk.formula(ws, r, C["Inflation_assumption_pct"], L("Requirement_escalation_pct"),
                       float(g["inflation_percent"]) / 100.0, "pct")
            fv_formula = (f"{L('Amount_today_Rs')}*(1+{L('Inflation_assumption_pct')})"
                          f"^(MAX(0,{L('Goal_start_date')}-CurrentDate)/365.25)")
            amt_col = "Goal_amt_total" if lump else "Goal_amt_per_occurrence"
            other = "Goal_amt_per_occurrence" if lump else "Goal_amt_total"
            bk.value(ws, r, C[other], None)
            if ok["fv"]:
                bk.formula(ws, r, C[amt_col], fv_formula, fv, "inr")
            else:
                bk.value(ws, r, C[amt_col], round(fv, 2), "inr")
            if lump:
                bk.value(ws, r, C["Goal_occurrences"], None)
                bk.value(ws, r, C["Goal_end_date"], None)
            else:
                st, mo, en, ei, oi = (L("Goal_start_date"), L("Months_between_payments"),
                                      L("End_mode"), L("End_date_input"), L("Occurrences_input"))
                end_ref = f'IF({en}="Lifetime",PlanEnd,IF({ei}="",{st},{ei}))'
                occ_formula = (f'IF(AND({mo}>0,OR({en}="Lifetime",{en}="Fixed date")),'
                               f'IF({end_ref}<{st},0,INT(((YEAR({end_ref})-YEAR({st}))*12'
                               f'+MONTH({end_ref})-MONTH({st}))/{mo})+1),{oi})')
                if ok["occ"]:
                    bk.formula(ws, r, C["Goal_occurrences"], occ_formula, occ, "int")
                else:
                    bk.value(ws, r, C["Goal_occurrences"], occ, "int")
                oc = L("Goal_occurrences")
                bk.formula(ws, r, C["Goal_end_date"],
                           f'IF(OR({oc}="",{oc}<1,{mo}=0),"",EDATE({st},({oc}-1)*{mo}))',
                           end_date if end_date is not None else "", "date")
            self.refs["goals"].append({
                "id": f"G{i + 1:02d}", "row": r, "name": g.get("name", ""),
                "name_ref": self.gref(i, "Goal_name"),
                "type_ref": self.gref(i, "Goal_type"),
                "type": vals["Goal_type"],
                "structure_ref": self.gref(i, "Goal_structure"),
                "structure": g.get("structure"),
                "start_ref": self.gref(i, "Goal_start_date"), "start": start,
                "amount_ref": self.gref(i, "Amount_today_Rs"), "amount": float(g["amount"]),
                "fv_ref": self.gref(i, amt_col), "fv": fv,
                "end_ref": self.gref(i, "Goal_end_date"), "end": end_date,
                "occ_ref": self.gref(i, "Goal_occurrences"), "occ": occ,
            })
        self.formula_columns[(S_GOALS, "amount")] = ok["fv"]
        self.formula_columns[(S_GOALS, "occurrences")] = ok["occ"]
        ws.freeze_panes(1, 4)

    def payments_sheet(self, bk, ws):
        heads = ["Goal_ID", "Goal", "Payment #", "Payment date", "Amount today (₹)",
                 "Growth % a year", "Fixed at first payment", "Years of growth",
                 "Amount (₹, at payment date)"]
        bk.header(ws, 0, heads, [9, 26, 10, 13, 15, 10, 11, 10, 17])
        # replica check: dates and amounts vs the engine's tranches
        ok = True
        for g, gr, tr in zip(self.goals, self.resolved, self.tranches):
            months = _FREQ_MONTHS.get(g.get("frequency")) or 0
            start = pd.Timestamp(gr["start_date"])
            for k, (d, fv) in enumerate(tr):
                rep_d = start if g.get("structure") == "Lumpsum" else start + relativedelta(months=k * months)
                ok &= pd.Timestamp(rep_d) == pd.Timestamp(d)
                ok &= _close([fv], [_payment_fv(gr, d, self.current)])
        self.formula_columns[(S_PAYMENTS, "amount")] = ok
        r = 1
        self.pay_rows = []
        for i, (g, gr, tr) in enumerate(zip(self.goals, self.resolved, self.tranches)):
            gid = f"G{i + 1:02d}"
            for k, (d, fv) in enumerate(tr):
                er = r + 1
                bk.value(ws, r, 0, gid)
                bk.value(ws, r, 1, g.get("name", ""))
                bk.value(ws, r, 2, k + 1, "int")
                if ok:
                    gs, st = self.gref(i, "Goal_structure"), self.gref(i, "Goal_start_date")
                    mo = self.gref(i, "Months_between_payments")
                    bk.formula(ws, r, 3, f'IF({gs}="Lumpsum",{st},EDATE({st},(C{er}-1)*{mo}))',
                               d, "date")
                    bk.formula(ws, r, 4, self.gref(i, "Amount_today_Rs"), float(gr["amount"]), "inr")
                    bk.formula(ws, r, 5, self.gref(i, "Inflation_assumption_pct"),
                               float(gr["inflation_percent"]) / 100.0, "pct")
                    fixed = "Yes" if (g.get("structure") != "Lumpsum"
                                      and g.get("payments_fixed_at_start")) else "No"
                    bk.formula(ws, r, 6, self.gref(i, "Payments_fixed_at_start"), fixed, "text")
                    grows_to = pd.Timestamp(gr["start_date"]) if (
                        g.get("structure") == "Lumpsum" or fixed == "Yes") else pd.Timestamp(d)
                    years = max(0.0, (grows_to - self.current).days / 365.25)
                    bk.formula(ws, r, 7, f'MAX(0,IF(OR({gs}="Lumpsum",G{er}="Yes"),{st},D{er})'
                                         f"-CurrentDate)/365.25", years, "num2")
                    bk.formula(ws, r, 8, f"E{er}*(1+F{er})^H{er}",
                               _payment_fv(gr, d, self.current), "inr")
                else:
                    bk.value(ws, r, 3, pd.Timestamp(d), "date")
                    bk.value(ws, r, 4, float(gr["amount"]), "inr")
                    bk.value(ws, r, 5, float(gr["inflation_percent"]) / 100.0, "pct")
                    bk.value(ws, r, 8, float(fv), "inr")
                self.pay_rows.append((gid, pd.Timestamp(d),
                                      _payment_fv(gr, d, self.current) if ok else float(fv)))
                r += 1
        last = max(1, r - 1)
        bk.name("PayGoal", S_PAYMENTS, 1, 0, last, 0)
        bk.name("PayDate", S_PAYMENTS, 1, 3, last, 3)
        bk.name("PayAmount", S_PAYMENTS, 1, 8, last, 8)
        ws.freeze_panes(1, 2)

    def picklists(self, bk, ws):
        data = {
            "Goal_type": ["Non-negotiable", "Semi-negotiable", "Negotiable", None],
            "Goal_nature": ["Non-replenishing", "Replenishing", None, None],
            "Goal_structure": ["Lumpsum", "Recurring", None, None],
            "Goal_frequency": ["Monthly", "Quarterly", "Half-yearly", "Annual"],
            "Requirement_escalation_frequency": ["Annual", "Not applicable", None, None],
            "Goal_status": ["Active", "Achieved", "Cancelled", None],
        }
        heads = list(data) + ["", "Frequency", "Months"]
        bk.header(ws, 0, heads, [16, 16, 14, 14, 18, 12, 3, 12, 8])
        for j, col in enumerate(data.values()):
            for i, v in enumerate(col):
                bk.value(ws, 1 + i, j, v)
        for i, (f, m) in enumerate(_FREQ_TABLE):
            bk.value(ws, 1 + i, 7, f)
            bk.value(ws, 1 + i, 8, m, "int")
        bk.name("FreqTable", S_PICK, 1, 7, len(_FREQ_TABLE), 8)

    # -- monthly layout -----------------------------------------------------
    def value_columns(self):
        """Engine value columns of the comprehensive view, in sheet order."""
        return [c for c in self.comp.columns if c != "Date" and self.nav_key(c)]

    def nav_key(self, col):
        """Which NAV prices a value column (None = not a units x NAV column)."""
        if col == "Core Corpus Value":
            return "core"
        if col == "Debt Pool Value" or col.endswith(" Debt Value"):
            return "debt"
        if col == "Hybrid Pool Value" or col.endswith(" Hybrid Value"):
            return "hybrid"
        return None

    def nav_columns(self):
        """[(key, header, rate name/formula, rate value)] for the NAV columns."""
        return [("core", "Core NAV", "CoreReturn", self.rates["core"]),
                ("debt", "Debt NAV", "DebtReturn", self.rates["debt"]),
                ("hybrid", "Hybrid NAV", "HybridReturn", self.rates["hybrid"])]

    def total_terms(self):
        """Value columns that add up to total wealth (aggregates only)."""
        return [c for c in _POOL_VALUE_COLS if c in self.comp.columns]

    def monthly_layout(self):
        comp = self.comp
        engine_cols = [c for c in comp.columns if c != "Date"]
        self.vcols = self.value_columns()
        self.goal_debt_cols = [c for c in self.vcols if c.endswith(" Debt Value")
                               and c != "Debt Pool Value"]
        self.goal_hybrid_cols = [c for c in self.vcols if c.endswith(" Hybrid Value")
                                 and c != "Hybrid Pool Value"]
        extras = [C_TOTAL, C_GOAL_TRANCHES, C_GOAL_DEBT, C_GOAL_HYBRID] + self.extra_total_headers()
        navs = [h for _k, h, _r, _v in self.nav_columns()]
        self.mcols = ["Date"] + engine_cols + extras + navs
        self.mc = {h: j for j, h in enumerate(self.mcols)}
        self.n = len(comp)
        self.dates = [pd.Timestamp(d) for d in comp["Date"]]
        self.navs = {k: [_nav_value(rate, self.current, d) for d in self.dates]
                     for k, _h, _rn, rate in self.nav_columns()}
        self.units = {c: [_num(v) / nav for v, nav in zip(comp[c], self.navs[self.nav_key(c)])]
                      for c in self.vcols}
        self.vals = {c: [u * nav for u, nav in zip(self.units[c], self.navs[self.nav_key(c)])]
                     for c in self.vcols}

    def extra_total_headers(self):
        return []

    def mref(self, col, i, absolute=False):
        return cell(1 + i, self.mc[col], absolute)

    def mrange(self, col):
        return rng(S_MONTHLY, 1, self.mc[col], self.n, self.mc[col])

    # -- schedule replica ---------------------------------------------------
    def schedule_columns(self):
        """[(header, kind, payload)] for the Investment Schedule."""
        return [(s.get("name") or f"Stream {i + 1}", "stream", i)
                for i, s in enumerate(self.streams)]

    def schedule_values(self, kind, payload, months):
        s = self.streams[payload]
        ret = self.retirement if self.retirement is not None else self.death
        return [_stream_month_amount(s, m, self.current, ret) for m in months]

    def schedule_formula(self, kind, payload, er):
        r = 1 + payload
        S = lambda c: ref(S_STREAMS, r, c)
        return (f'IF(AND($A{er}>={S(8)},IF({S(3)}="At retirement",$A{er}<RetirementDate,'
                f'$A{er}<={S(4)})),{S(1)}*(1+{S(5)}/100)^IF({S(9)}=0,0,MAX(0,INT(((YEAR($A{er})'
                f'-YEAR({S(10)}))*12+MONTH($A{er})-MONTH({S(10)}))/{S(9)})-{S(11)})),0)')

    def schedule_engine_check(self, kind, payload, months, replica):
        s = self.streams[payload]
        ret = self.retirement if self.retirement is not None else self.death
        end = max(months) if months else self.current
        series = calculate_investment_cashflows(
            {"current_date": self.current, "investment_streams": [s]}, ret, end)
        eng = dict(zip(pd.to_datetime(series["Date"]), series["Investment"]))
        return _close([eng.get(m, 0.0) for m in months], replica)

    # -- monthly sheets -----------------------------------------------------
    def monthly(self, bk, ws, ws_sched, ws_units):
        comp, n = self.comp, self.n
        months = [d.replace(day=1) for d in self.dates]

        # Investment Schedule
        sched = self.schedule_columns()
        sched_vals, sched_ok = [], []
        for _h, kind, payload in sched:
            rep = self.schedule_values(kind, payload, months)
            sched_vals.append(rep)
            sched_ok.append(self.schedule_engine_check(kind, payload, months, rep))
        heads = ["Month"] + [h for h, _k, _p in sched] + ["Total investment (Rs)"]
        bk.header(ws_sched, 0, heads, [11] + [16] * len(sched) + [17])
        tot_col = len(sched) + 1
        sched_total = [sum(col[i] for col in sched_vals) for i in range(n)]
        for i in range(n):
            r, er = 1 + i, 2 + i
            bk.formula(ws_sched, r, 0, f"DATE(YEAR({ref(S_MONTHLY, r, 0, False)}),"
                                       f"MONTH({ref(S_MONTHLY, r, 0, False)}),1)",
                       months[i], "date")
            for j, (_h, kind, payload) in enumerate(sched):
                if sched_ok[j]:
                    bk.formula(ws_sched, r, 1 + j, self.schedule_formula(kind, payload, er),
                               sched_vals[j][i], "inr")
                else:
                    bk.value(ws_sched, r, 1 + j, sched_vals[j][i], "inr")
            if sched:
                bk.formula(ws_sched, r, tot_col,
                           f"SUM({cell(r, 1)}:{cell(r, tot_col - 1)})", sched_total[i], "inr")
            else:
                bk.value(ws_sched, r, tot_col, 0.0, "inr")
        ws_sched.freeze_panes(1, 1)
        self.formula_columns[(S_SCHEDULE, "streams")] = all(sched_ok)

        # Units (engine)
        bk.header(ws_units, 0, ["Date"] + [c[:-len(" Value")] + " (units)"
                                           if c.endswith(" Value") else f"{c} (units)"
                                           for c in self.vcols],
                  [12] + [16] * len(self.vcols))
        ucol = {c: 1 + j for j, c in enumerate(self.vcols)}
        for i in range(n):
            r = 1 + i
            bk.formula(ws_units, r, 0, ref(S_MONTHLY, r, 0, False), self.dates[i], "date")
            for c in self.vcols:
                bk.value(ws_units, r, ucol[c], self.units[c][i], "units")
        ws_units.freeze_panes(1, 1)

        # Comprehensive Monthly
        widths = [11] + [16] * (len(self.mcols) - 1)
        bk.header(ws, 0, self.mcols, widths)
        mc = self.mc
        eng = {c: [_num(v) for v in comp[c]] for c in comp.columns if c != "Date"}

        # month-end dates as a chain
        rep_dates = [(self.current + pd.offsets.MonthEnd(0)) + pd.offsets.MonthEnd(i)
                     for i in range(n)]
        dates_ok = all(pd.Timestamp(a) == pd.Timestamp(b) for a, b in zip(rep_dates, self.dates))

        pay_by_month = {}
        for _gid, d, fv in self.pay_rows:
            key = (d.year, d.month)
            pay_by_month[key] = pay_by_month.get(key, 0.0) + fv
        rep = {}
        rep["Investment"] = sched_total
        rep["Replenishing Payouts"] = [pay_by_month.get((d.year, d.month), 0.0) for d in self.dates]
        rep["Investment to Corpus"] = [max(0.0, a - b) for a, b in
                                       zip(rep["Investment"], rep["Replenishing Payouts"])]
        rep["Investment Used for Payouts"] = [max(0.0, a - b) for a, b in
                                              zip(rep["Investment"], rep["Investment to Corpus"])]
        rep["Net Payouts (Pool)"] = [max(0.0, b - a) for a, b in
                                     zip(rep["Investment"], rep["Replenishing Payouts"])]
        flow_ok = {}
        for c in rep:
            flow_ok[c] = c in eng and _close(eng[c], rep[c])
        # A column can only be a formula when every column it reads is one too.
        flow_ok["Investment to Corpus"] &= flow_ok["Investment"] and flow_ok["Replenishing Payouts"]
        flow_ok["Investment Used for Payouts"] &= flow_ok["Investment to Corpus"]
        flow_ok["Net Payouts (Pool)"] &= flow_ok["Investment"] and flow_ok["Replenishing Payouts"]
        for c, okc in flow_ok.items():
            self.formula_columns[(S_MONTHLY, c)] = okc

        nav_col = {k: mc[h] for k, h, _rn, _rv in self.nav_columns()}
        tot_terms = self.total_terms()
        self.mvals = {}
        total_vals = [sum(self.vals[c][i] for c in tot_terms) for i in range(n)]
        gd_vals = [sum(self.vals[c][i] for c in self.goal_debt_cols) for i in range(n)]
        gh_vals = [sum(self.vals[c][i] for c in self.goal_hybrid_cols) for i in range(n)]
        self.mvals.update({C_TOTAL: total_vals, C_GOAL_DEBT: gd_vals, C_GOAL_HYBRID: gh_vals,
                           C_GOAL_TRANCHES: [a + b for a, b in zip(gd_vals, gh_vals)]})
        extra_vals = self.extra_total_values()
        self.mvals.update(extra_vals)

        for i in range(n):
            r, er = 1 + i, 2 + i
            A = f"$A{er}"
            if dates_ok:
                bk.formula(ws, r, 0, "EOMONTH(CurrentDate,0)" if i == 0 else f"EOMONTH(A{er - 1},1)",
                           self.dates[i], "date")
            else:
                bk.value(ws, r, 0, self.dates[i], "date")
            for k, h, rate_name, _rv in self.nav_columns():
                bk.formula(ws, r, mc[h], f"100*(1+{rate_name})^(({A}-CurrentDate)/365)",
                           self.navs[k][i], "nav")
            for c in self.vcols:
                bk.formula(ws, r, mc[c],
                           f"{ref(S_UNITS, r, ucol[c], False)}*{cell(r, nav_col[self.nav_key(c)])}",
                           self.vals[c][i], "inr")
            inv, pay = cell(r, mc.get("Investment", 0)), cell(r, mc.get("Replenishing Payouts", 0))
            itc = cell(r, mc.get("Investment to Corpus", 0))
            ftext = {
                "Investment": ref(S_SCHEDULE, r, tot_col, False),
                "Replenishing Payouts": (f'SUMIFS(PayAmount,PayDate,">="&DATE(YEAR({A}),MONTH({A}),1),'
                                         f'PayDate,"<="&{A})'),
                "Investment to Corpus": f"MAX(0,{inv}-{pay})",
                "Investment Used for Payouts": f"MAX(0,{inv}-{itc})",
                "Net Payouts (Pool)": f"MAX(0,{pay}-{inv})",
            }
            for c in eng:
                if c in self.vcols:
                    continue
                if c in ftext and flow_ok.get(c):
                    bk.formula(ws, r, mc[c], ftext[c], rep[c][i], "inr")
                else:
                    bk.value(ws, r, mc[c], eng[c][i], "inr")
            # totals
            bk.formula(ws, r, mc[C_TOTAL],
                       "+".join(cell(r, mc[c]) for c in tot_terms + self.extra_total_terms())
                       or "0", total_vals[i] + sum(self.extra_total_add(i)), "inr")
            for hdr, cols, vals in ((C_GOAL_DEBT, self.goal_debt_cols, gd_vals),
                                    (C_GOAL_HYBRID, self.goal_hybrid_cols, gh_vals)):
                if cols:
                    bk.formula(ws, r, mc[hdr], "+".join(cell(r, mc[c]) for c in cols),
                               vals[i], "inr")
                else:
                    bk.formula(ws, r, mc[hdr], "0", 0.0, "inr")
            bk.formula(ws, r, mc[C_GOAL_TRANCHES],
                       f"{cell(r, mc[C_GOAL_DEBT])}+{cell(r, mc[C_GOAL_HYBRID])}",
                       gd_vals[i] + gh_vals[i], "inr")
            self.write_extra_totals(bk, ws, r, i)
        # the Total column's cached values include any extra terms
        self.mvals[C_TOTAL] = [total_vals[i] + sum(self.extra_total_add(i)) for i in range(n)]
        ws.freeze_panes(1, 1)
        self.refs["monthly"] = {
            "sheet": S_MONTHLY, "n": n,
            "date_range": self.mrange("Date"), "dates": self.dates,
            "total_range": self.mrange(C_TOTAL), "total": self.mvals[C_TOTAL],
            "total_last_ref": ref(S_MONTHLY, n, mc[C_TOTAL]),
            "investment_range": self.mrange("Investment") if "Investment" in mc else None,
            "investment": (rep["Investment"] if flow_ok.get("Investment")
                           else eng.get("Investment", [0.0] * n)),
        }

    # hooks for builds that add more value columns (the trial's holdings)
    def extra_total_terms(self):
        return []

    def extra_total_add(self, i):
        return []

    def extra_total_values(self):
        return {}

    def write_extra_totals(self, bk, ws, r, i):
        return None

    def snapshot_terms(self):
        """snapshot key -> monthly column holding it (total is a formula)."""
        return {"core": "Core Corpus Value", "debt": "Debt Pool Value",
                "hybrid": "Hybrid Pool Value", "goal_debt": C_GOAL_DEBT,
                "goal_hybrid": C_GOAL_HYBRID}

    def snapshot_labels(self):
        return {"core": "Core corpus", "debt": "Debt pool (all goal debt)",
                "hybrid": "Hybrid pool (all goal hybrid)",
                "goal_debt": "  of which, by goal (debt)",
                "goal_hybrid": "  of which, by goal (hybrid)",
                "total": "Total wealth"}

    def snapshot_total_keys(self):
        return ["core", "debt", "hybrid"]

    def result_sheet(self, bk, ws):
        bk.header(ws, 0, ["Field", "Value"], [40, 20])
        r = 1
        bk.label(ws, r, 0, "Success"); bk.value(ws, r, 1, bool(self.result.get("success"))); r += 1
        bk.label(ws, r, 0, "Earliest Retirement Date")
        bk.value(ws, r, 1, self.retirement, "date")
        bk.name("RetirementDate", S_RESULT, r, 1)
        self.refs["retirement_ref"] = ref(S_RESULT, r, 1)
        r += 1
        if self.result.get("success") and self.retirement is not None:
            age = _num(self.config.get("current_age")) + (self.retirement - self.current).days / 365.25
            bk.label(ws, r, 0, "Age at retirement")
            bk.formula(ws, r, 1, "CurrentAge+(RetirementDate-CurrentDate)/365.25", age, "num1")
            self.refs["age_ref"] = ref(S_RESULT, r, 1)
            r += 1
        f = self.result.get("failure")
        if f:
            bk.label(ws, r, 0, "First Failure Date"); bk.value(ws, r, 1, _month(f.get("date")), "date"); r += 1
            bk.label(ws, r, 0, "First Failure Reason"); bk.value(ws, r, 1, f.get("description", "")); r += 1
        if self.snapshot is not None and self.comp is not None and self.retirement is not None:
            r += 1
            bk.label(ws, r, 0, "-- At retirement --"); r += 1
            k = sum(1 for d in self.dates if d < self.retirement) + 1
            bk.label(ws, r, 0, "Row of the retirement month in Comprehensive Monthly (data row)")
            bk.formula(ws, r, 1, f'COUNTIF({self.mrange("Date")},"<"&RetirementDate)+1', k, "int")
            krow = ref(S_RESULT, r, 1)
            r += 1
            terms = self.snapshot_terms()
            labels = self.snapshot_labels()
            snap_refs, total_cells, total_val = {}, [], 0.0
            for key in self.snapshot:
                if key == "total":
                    continue
                col = terms.get(key)
                bk.label(ws, r, 0, labels.get(key, key))
                if col is not None and k <= self.n:
                    v = self.vals[col][k - 1] if col in self.vals else self.mvals[col][k - 1]
                    bk.formula(ws, r, 1, f"INDEX({self.mrange(col)},{krow})", v, "inr")
                else:
                    v = _num(self.snapshot[key])
                    bk.value(ws, r, 1, v, "inr")
                snap_refs[key] = (ref(S_RESULT, r, 1), v)
                if key in self.snapshot_total_keys():
                    total_cells.append(cell(r, 1)); total_val += v
                r += 1
            bk.label(ws, r, 0, labels.get("total", "total"))
            bk.formula(ws, r, 1, "+".join(total_cells) or "0", total_val, "inr")
            snap_refs["total"] = (ref(S_RESULT, r, 1), total_val)
            self.refs["snapshot"] = snap_refs

    def action_plan(self, bk, ws):
        bk.header(ws, 0, _ACTION_COLS, [11, 28, 12, 13, 13, 15, 13, 15])
        bk.value(ws, 1, 0, "Note"); bk.value(ws, 1, 1, _CAVEAT)
        df = _build_action_plan_sheet(self.goal_dfs, self.pools, self.goals)
        self._action_rows(bk, ws, df, 2)
        ws.freeze_panes(2, 0)

    def _action_rows(self, bk, ws, df, r0):
        for i, row in enumerate(df.itertuples(index=False)):
            r, er = r0 + i, r0 + i + 1
            bk.value(ws, r, 0, row[0], "date")
            for j in range(1, 5):
                bk.value(ws, r, j, row[j])
            gross, tax, net = float(row[5]), float(row[6]), float(row[7])
            bk.value(ws, r, 5, gross, "inr")
            bk.value(ws, r, 6, tax, "inr")
            if abs(gross - tax - net) <= 0.05:
                bk.formula(ws, r, 7, f"F{er}-G{er}", gross - tax, "inr")
            else:
                bk.value(ws, r, 7, net, "inr")

    def goal_sheet(self, bk, ws, i, g):
        gref = self.refs["goals"][i]
        lump = g.get("structure") == "Lumpsum"
        bk.header(ws, 0, ["Field", "Value"], [30, 22])
        rows = [
            ("Goal", "v", f"{gref['id']} {g.get('name', '')}", "text"),
            ("Category", "v", _GOAL_TYPE_TO_ADVISOR.get(g.get("type"), g.get("type") or ""), "text"),
            ("Nature", "v", g.get("nature", ""), "text"),
            ("Structure", "v", g.get("structure", ""), "text"),
            ("Amount per occurrence (Rs)", "f" if not lump else "v",
             (gref["amount_ref"], gref["amount"]) if not lump else None, "inr"),
            ("Total amount (Rs)", "f" if lump else "v",
             (gref["amount_ref"], gref["amount"]) if lump else None, "inr"),
            ("FV at start (Rs)", "f", (gref["fv_ref"], gref["fv"]), "inr"),
            ("Start date", "f", (gref["start_ref"], gref["start"]), "date"),
            ("End date", "f" if (not lump and gref["end"] is not None) else "v",
             (gref["end_ref"], gref["end"]) if (not lump and gref["end"] is not None) else None, "date"),
            ("Frequency", "v", None if lump else _FREQ_TO_ADVISOR.get(g.get("frequency")), "text"),
            ("Occurrences", "f" if not lump else "v",
             (gref["occ_ref"], gref["occ"]) if not lump else None, "int"),
            ("Caveat", "v", _CAVEAT, "text"),
        ]
        for j, (label, how, payload, kind) in enumerate(rows):
            r = 1 + j
            bk.label(ws, r, 0, label)
            if how == "f":
                bk.formula(ws, r, 1, payload[0], payload[1], kind)
            else:
                bk.value(ws, r, 1, payload, kind)
        goal_name = g.get("name", "")
        dfs = {lab: df for lab, df in self.goal_dfs.items() if _tranche_goal_name(lab) == goal_name}
        actions = _build_action_rows(dfs, [g])
        if not actions.empty:
            r0 = len(rows) + 3
            bk.header(ws, r0 - 1, _ACTION_COLS, [30, 22, 12, 13, 13, 15, 13, 15])
            self._action_rows(bk, ws, actions, r0)

    def pools_sheet(self, bk, ws):
        p = self.pools
        heads = ["Date", "Source", "Debt Pool Value (Rs)", "Inflow to Debt (Rs)",
                 "Outflow from Debt (Rs)", "Hybrid Pool Value (Rs)", "Inflow to Hybrid (Rs)",
                 "Outflow from Hybrid (Rs)", "Debt NAV", "Hybrid NAV"]
        bk.header(ws, 0, heads, [11, 34, 16, 15, 15, 16, 15, 15, 10, 10])
        dates = [pd.Timestamp(d) for d in p["Date"]]
        consecutive = all(dates[i] == self.current + relativedelta(months=i) for i in range(len(dates)))
        g = lambda c: [_num(v) for v in p[c]] if c in p.columns else [0.0] * len(p)
        din, dout, hin, hout = (g("Inflow to Debt"), g("Outflow from Debt"),
                                g("Inflow to Hybrid"), g("Outflow from Hybrid"))
        navs = {k: [_nav_value(self.rates[k], self.current, d) for d in dates] for k in ("debt", "hybrid")}

        def roll(inflow, outflow, nav):
            out, prev = [], None
            for i in range(len(inflow)):
                v = inflow[i] - outflow[i] if prev is None else prev * nav[i] / nav[i - 1] + inflow[i] - outflow[i]
                out.append(v); prev = v
            return out
        rep = {"debt": roll(din, dout, navs["debt"]), "hybrid": roll(hin, hout, navs["hybrid"])}
        ok = {"debt": _close(g("Debt Pool Value"), rep["debt"]),
              "hybrid": _close(g("Hybrid Pool Value"), rep["hybrid"])}
        self.formula_columns[(S_POOLS, "Debt Pool Value")] = ok["debt"]
        self.formula_columns[(S_POOLS, "Hybrid Pool Value")] = ok["hybrid"]
        for i, d in enumerate(dates):
            r, er = 1 + i, 2 + i
            if consecutive:
                bk.formula(ws, r, 0, "CurrentDate" if i == 0 else f"EDATE(A{er - 1},1)", d, "date")
            else:
                bk.value(ws, r, 0, d, "date")
            label = _pool_source_label(din[i], dout[i], hin[i], hout[i])
            bk.formula(ws, r, 1,
                       f'IF(AND(D{er}<=0,G{er}<=0,E{er}<=0),"Idle",IF(D{er}>0,IF(H{er}>0,'
                       f'"Hybrid->Debt transfer","Core->Debt top-up"),"")&IF(G{er}>0,IF(D{er}>0,"; ","")'
                       f'&"Core->Hybrid top-up","")&IF(E{er}>0,IF(OR(D{er}>0,G{er}>0),"; ","")'
                       f'&"Goal payout",""))', label, "text")
            for c, v in ((3, din[i]), (4, dout[i]), (6, hin[i]), (7, hout[i])):
                bk.value(ws, r, c, v, "inr")
            bk.formula(ws, r, 8, f"100*(1+DebtReturn)^((A{er}-CurrentDate)/365)", navs["debt"][i], "nav")
            bk.formula(ws, r, 9, f"100*(1+HybridReturn)^((A{er}-CurrentDate)/365)", navs["hybrid"][i], "nav")
            for key, vc, ic, oc, nc in (("debt", 2, "D", "E", "I"), ("hybrid", 5, "G", "H", "J")):
                col = xl_col_to_name(vc)
                if ok[key]:
                    f = (f"{ic}{er}-{oc}{er}" if i == 0
                         else f"{col}{er - 1}*{nc}{er}/{nc}{er - 1}+{ic}{er}-{oc}{er}")
                    bk.formula(ws, r, vc, f, rep[key][i], "inr")
                else:
                    bk.value(ws, r, vc, g("Debt Pool Value" if key == "debt" else "Hybrid Pool Value")[i], "inr")
        ws.freeze_panes(1, 1)

    def readme(self, bk, ws):
        ws.set_column(0, 0, 120)
        lines = [
            ("How to read this workbook", "title"),
            ("", None),
            ("Colours", "h"),
            ("Blue numbers are values: what the client entered, or what only the simulation can "
             "produce (the solved retirement date, the units each pot holds each month, each "
             "movement's gross and tax, the pools' inflows and outflows).", None),
            ("Black numbers are formulas. Click one to see how it is built; Ctrl+[ jumps to the "
             "cells it reads.", None),
            ("", None),
            ("What is a formula here", "h"),
            ("Every rupee value in Comprehensive Monthly is Units (engine) x the pot's NAV; each "
             "NAV is 100 x (1 + return) ^ (days / 365) from the plan's start, with the returns on "
             "Personal & Corpus.", None),
            ("Each goal's amount grows from today at its inflation (Goals); every payment is "
             "listed with its own formula (Goal Payments). Contract-fixed payments grow only to "
             "the first payment; income goals keep growing.", None),
            ("Each month's investment comes from every stream's amount and step-ups "
             "(Investment Schedule). Income pays that month's goal payments first; only the "
             "surplus reaches the core corpus (the three netting columns).", None),
            ("Total wealth adds the core corpus, the debt pool and the hybrid pool. The per-goal "
             "debt and hybrid columns are the same money split by goal, so they are never added "
             "into the total.", None),
            ("Debt and hybrid pool balances roll forward on Income & Pools: last month's balance "
             "grown by the NAV, plus inflows, minus outflows.", None),
            ("The wealth snapshot (Simulation Result) and the Summary read their numbers from "
             "these sheets.", None),
            ("", None),
            ("What does not recompute", "h"),
            ("Changing an input here updates the formulas that read it, but it does not re-run "
             "the plan: the units held, the retirement date and the movements come from the "
             "simulation. To change a plan, change it in the planner and download again.", None),
            ("Every formula was saved with its result and checked against the engine before it "
             "was written, so the numbers match the planner even before Excel recalculates.", None),
        ]
        r = 0
        for text, kind in lines:
            if kind == "title":
                ws.write_string(r, 0, text, bk.fmt("text", "label", font_size=14))
            elif kind == "h":
                ws.write_string(r, 0, text, bk.fmt("text", "label", font_color=NAVY))
            else:
                ws.write_string(r, 0, text, bk.fmt("text", "note", font_color=INK, italic=False))
            r += 1

    # -- build --------------------------------------------------------------
    def build(self, summary=None) -> bytes:
        bk = Book()
        ws_summary = bk.wb.add_worksheet("Summary") if summary is not None else None
        sheets = {name: bk.wb.add_worksheet(name) for name in self.sheet_order()}
        goal_sheets = []
        for i, g in enumerate(self.goals):
            if str(g.get("nature", "")).lower() != "replenishing":
                goal_sheets.append((i, g, bk.wb.add_worksheet(
                    _sanitise_sheet_name(f"G{i + 1:02d}", g.get("name", "")))))
        ws_pools = bk.wb.add_worksheet(S_POOLS) if self.pools is not None else None
        if self.comp is not None:
            ws_m = bk.wb.add_worksheet(S_MONTHLY)
            ws_s = bk.wb.add_worksheet(S_SCHEDULE)
            ws_u = bk.wb.add_worksheet(S_UNITS)
        ws_read = bk.wb.add_worksheet(S_README)

        self.personal(bk, sheets[S_PERSONAL])
        self.streams_sheet(bk, sheets[S_STREAMS])
        self.one_time_sheet(bk, sheets[S_ONE_TIME])
        self.picklists(bk, sheets[S_PICK])
        self.write_extra_input_sheets(bk, sheets)
        self.goals_sheet(bk, sheets[S_GOALS])
        self.payments_sheet(bk, sheets[S_PAYMENTS])
        if self.comp is not None:
            self.monthly_layout()
            self.monthly(bk, ws_m, ws_s, ws_u)
        self.result_sheet(bk, sheets[S_RESULT])
        self.action_plan(bk, sheets[S_ACTION])
        for i, g, ws in goal_sheets:
            self.goal_sheet(bk, ws, i, g)
        if ws_pools is not None:
            self.pools_sheet(bk, ws_pools)
        self.readme(bk, ws_read)
        if summary is not None:
            ws_summary.activate()
            summary(bk, ws_summary, self.refs)
        return bk.close()

    def sheet_order(self):
        """The fixed sheets after Summary, in tab order (builds may insert)."""
        return [S_PERSONAL, S_STREAMS, S_ONE_TIME, S_GOALS, S_PAYMENTS, S_PICK,
                S_RESULT, S_ACTION]

    def write_extra_input_sheets(self, bk, sheets):
        return None


# ---------------------------------------------------------------------------
# Public entrypoint
# ---------------------------------------------------------------------------

# The writer the public functions use. A build that adds sheets (the trial's
# alternate holdings) subclasses _Writer and rebinds this name.
_DEFAULT_WRITER = _Writer


def build_advisor_workbook(
    config: dict,
    result: dict,
    comprehensive_df: pd.DataFrame | None = None,
    snapshot=None,
    goal_dfs: dict | None = None,
    pool_movements_df: pd.DataFrame | None = None,
    instrument_params: dict | None = None,
    summary=None,
    writer_cls=None,
) -> bytes:
    """Build the workbook and return raw xlsx bytes.

    Args:
        config: engine config (``client_name``/``m3_id`` used in headers).
        result: ``{success, retirement_date, failure}``.
        comprehensive_df, snapshot, goal_dfs, pool_movements_df: the run's
            outputs (each optional; their sheets are omitted when absent).
        instrument_params: the run's returns and tax rates (the NAV formulas
            need the same returns the engine used). Defaults to the engine
            default (Balanced).
        summary: optional ``callable(book, worksheet, refs)`` that writes the
            first sheet. If it raises, the workbook is rebuilt without it -
            a summary problem never breaks the download.
        writer_cls: a ``_Writer`` subclass (builds that add sheets).
    """
    cls = writer_cls or _DEFAULT_WRITER
    args = (config, result, comprehensive_df, snapshot, goal_dfs, pool_movements_df,
            instrument_params)
    if summary is not None:
        try:
            return cls(*args).build(summary)
        except Exception:
            pass
    return cls(*args).build(None)


def workbook_formula_report(config, result, comprehensive_df=None, snapshot=None,
                            goal_dfs=None, pool_movements_df=None,
                            instrument_params=None, writer_cls=None) -> dict:
    """Which formula columns passed their engine check (for tests)."""
    w = (writer_cls or _DEFAULT_WRITER)(config, result, comprehensive_df, snapshot, goal_dfs,
                                pool_movements_df, instrument_params)
    w.build(None)
    return {f"{s} / {c}": ok for (s, c), ok in w.formula_columns.items()}
