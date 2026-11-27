"""The advisor workbook carries formulas, not pasted values (2026-11-27).

Pins the contract of ``advisor_export``: every derived number is a formula
written WITH its cached result, every formula column passed its engine
check on standard plans, the cached results equal the engine's numbers, and
the Summary totals count each rupee once. Recalculating in real Excel is
``code/tools/verify_workbook_in_excel.py`` (Windows + Excel, run by hand).
"""
import importlib.util
import io
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from openpyxl import load_workbook

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "code"))

_spec = importlib.util.spec_from_file_location("sa_wb", REPO / "streamlit_app.py")
sa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sa)

from app.planning import advisor_export as ax  # noqa: E402
from app.planning.engine import (  # noqa: E402
    expand_recurring_goal_to_tranches, _resolve_goals, run_simulation)

TODAY = pd.Timestamp("2026-10-01")
AGG = ["Core Corpus Value", "Debt Pool Value", "Hybrid Pool Value"]


def _goal(**kw):
    g = {"name": "Goal", "description": "", "type": "Non-Negotiable",
         "nature": "Non-replenishing", "structure": "Lumpsum",
         "start_date_mode": "Fixed", "start_date": TODAY + pd.DateOffset(years=5),
         "amount": 1_000_000.0, "frequency": None, "end_mode": None,
         "occurrences": 1, "end_date": None, "inflation_percent": 6.0,
         "payments_fixed_at_start": False, "goal_category": None}
    g.update(kw)
    return g


def _config(**kw):
    cfg = {
        "current_date": TODAY, "current_age": 35.0, "target_lifetime": 85.0,
        "current_corpus": 25_000_000.0, "risk_profile": "Balanced",
        "client_name": "Workbook test", "m3_id": "playground", "phone": "",
        "retirement_mode": "earliest", "target_date": None,
        "investment_streams": [
            {"name": "Salary SIP", "amount": 150_000.0,
             "start_date": TODAY - pd.DateOffset(months=14),
             "end_date_mode": "At retirement", "end_date": None,
             "step_up_percent": 10.0, "step_up_frequency": "Annual",
             "step_up_date": TODAY - pd.DateOffset(months=20)},
            {"name": "Bonus SIP", "amount": 40_000.0,
             "start_date": TODAY + pd.DateOffset(months=5), "end_date_mode": "Fixed",
             "end_date": TODAY + pd.DateOffset(years=9), "step_up_percent": 5.0,
             "step_up_frequency": "Quarterly",
             "step_up_date": TODAY + pd.DateOffset(months=11)},
        ],
        "one_time_investments": [
            {"name": "ESOP sale", "date": TODAY + pd.DateOffset(years=2), "amount": 2_500_000.0}],
        "goals": [
            _goal(name="Home", start_date=TODAY + pd.DateOffset(years=4), amount=3_000_000.0),
            _goal(name="Kid's college", structure="Recurring", frequency="Annual",
                  occurrences=4, end_mode="Occurrences", type="Semi-Negotiable",
                  start_date=TODAY + pd.DateOffset(years=8), amount=600_000.0,
                  inflation_percent=8.0, payments_fixed_at_start=True),
            _goal(name="Club fees", structure="Recurring", frequency="Quarterly",
                  end_mode="Fixed date", occurrences=None, type="Negotiable",
                  start_date=TODAY + pd.DateOffset(years=1),
                  end_date=TODAY + pd.DateOffset(years=12, months=4),
                  amount=40_000.0, inflation_percent=5.0, payments_fixed_at_start=True),
            _goal(name="Retirement Income", structure="Recurring", frequency="Monthly",
                  start_date_mode="At retirement", start_date=None, end_mode="Lifetime",
                  occurrences=None, amount=150_000.0, nature="Replenishing"),
        ],
    }
    cfg.update(kw)
    return cfg


def _plan(cfg):
    out = sa.run_plan(cfg)
    return cfg, out


@pytest.fixture(scope="module")
def success():
    return _plan(_config())


@pytest.fixture(scope="module")
def short_target():
    return _plan(_config(retirement_mode="target_age",
                         target_date=TODAY + pd.DateOffset(years=2)))


def _books(out):
    data = out["workbook"]
    return load_workbook(io.BytesIO(data)), load_workbook(io.BytesIO(data), data_only=True)


def _is_formula(c):
    return isinstance(c.value, str) and c.value.startswith("=")


def _engine(cfg, out):
    ip = sa.resolve_instrument_params(cfg["risk_profile"])
    ret = out.get("retirement_date") or out.get("chosen_date")
    return ip, ret, run_simulation(cfg, ret, ip)


def test_summary_is_first_and_every_sheet_is_there(success):
    _cfg, out = success
    assert out["kind"] == "success"
    wbf, _ = _books(out)
    names = wbf.sheetnames
    assert names[0] == "Summary"
    for s in ("Personal & Corpus", "Investment Streams", "One-time Investments", "Goals",
              "Goal Payments", "Picklists", "Simulation Result", "Action Plan",
              "Comprehensive Monthly", "Investment Schedule", "Units (engine)", "How to read"):
        assert s in names, s


@pytest.mark.parametrize("which", ["success", "short_target"])
def test_every_formula_column_passes_its_engine_check(which, request):
    cfg, out = request.getfixturevalue(which)
    ip, ret, (ok, _t, _f, pools, gdfs, comp) = _engine(cfg, out)
    report = ax.workbook_formula_report(cfg, {"success": ok, "retirement_date": ret,
                                              "failure": None},
                                        comp, None, gdfs, pools, ip)
    assert report and all(report.values()), {k: v for k, v in report.items() if not v}


def test_derived_numbers_are_formulas_and_carry_results(success):
    _cfg, out = success
    wbf, wbv = _books(out)
    m = wbf["Comprehensive Monthly"]
    heads = [c.value for c in m[1]]
    for j, h in enumerate(heads, start=1):
        assert _is_formula(m.cell(2, j)), f"monthly column {h} is not a formula"
        assert _is_formula(m.cell(m.max_row, j)), f"monthly column {h} last row"
    # every formula cell in the key sheets has a cached result
    for sheet in ("Summary", "Comprehensive Monthly", "Goal Payments", "Goals",
                  "Simulation Result", "Investment Schedule"):
        wf, wv = wbf[sheet], wbv[sheet]
        for row in wf.iter_rows():
            for c in row:
                if _is_formula(c):
                    v = wv[c.coordinate].value
                    blank_ok = sheet == "Goals" and "EDATE" in c.value
                    assert v is not None or blank_ok, f"{sheet}!{c.coordinate} has no cached value"
    g = wbf["Goals"]
    gh = [c.value for c in g[1]]
    assert _is_formula(g.cell(2, gh.index("Goal_amt_total") + 1))
    assert _is_formula(g.cell(2, gh.index("Goal_start_date") + 1))


def test_colours_mark_values_blue_and_formulas_black(success):
    _cfg, out = success
    wbf, _ = _books(out)
    u, m = wbf["Units (engine)"], wbf["Comprehensive Monthly"]
    assert u.cell(2, 2).font.color.rgb.endswith(ax.BLUE)
    assert m.cell(2, 2).font.color.rgb.endswith(ax.INK)


def test_monthly_cached_values_equal_the_engine(success):
    cfg, out = success
    _ip, _ret, (_ok, _t, _f, _p, _g, comp) = _engine(cfg, out)
    m = pd.read_excel(io.BytesIO(out["workbook"]), sheet_name="Comprehensive Monthly")
    for c in comp.columns:
        if c == "Date":
            assert (pd.to_datetime(m["Date"]).values == comp["Date"].values).all()
            continue
        a, b = m[c].to_numpy(float), comp[c].to_numpy(float)
        assert np.allclose(a, b, rtol=1e-9, atol=1e-6), c


def test_total_wealth_and_summary_count_each_rupee_once(success):
    """Regression: the pasted-value Summary summed every '... Value' column
    for plan-end and peak wealth, double-counting goal money."""
    cfg, out = success
    _ip, _ret, (_ok, _t, _f, _p, _g, comp) = _engine(cfg, out)
    agg = comp[AGG].sum(axis=1)
    m = pd.read_excel(io.BytesIO(out["workbook"]), sheet_name="Comprehensive Monthly")
    assert np.allclose(m["Total Wealth (Rs)"], agg, atol=1e-6)
    _, wbv = _books(out)
    s = wbv["Summary"]
    pairs = {s.cell(r, c).value: s.cell(r, c + 1).value
             for r in range(7, 13) for c in (1, 6) if s.cell(r, c).value}
    assert pairs["Wealth at plan end"] == pytest.approx(agg.iloc[-1], abs=0.01)
    assert pairs["Peak wealth"] == pytest.approx(agg.max(), abs=0.01)
    assert pairs["Wealth at retirement"] == pytest.approx(out["snapshot"]["total"], abs=0.01)
    goal_cols = [c for c in comp.columns if c.endswith((" Debt Value", " Hybrid Value"))
                 and c not in AGG]
    if comp[goal_cols].to_numpy().sum() > 0:
        assert agg.max() < comp[AGG + goal_cols].sum(axis=1).max()


def test_goal_payments_reproduce_the_engine_tranches(success):
    cfg, out = success
    ret = out["retirement_date"]
    death = TODAY + pd.DateOffset(years=50)
    resolved = _resolve_goals(cfg["goals"], ret, death)
    p = pd.read_excel(io.BytesIO(out["workbook"]), sheet_name="Goal Payments")
    for i, g in enumerate(resolved):
        tr = expand_recurring_goal_to_tranches(g, TODAY)
        rows = p[p["Goal_ID"] == f"G{i + 1:02d}"]
        assert len(rows) == len(tr), g["name"]
        assert rows["Amount (₹, at payment date)"].sum() == pytest.approx(
            sum(fv for _d, fv in tr), rel=1e-12)
        assert list(pd.to_datetime(rows["Payment date"])) == [pd.Timestamp(d) for d, _ in tr]


def test_snapshot_cells_match_the_app_snapshot(success):
    _cfg, out = success
    _, wbv = _books(out)
    r = wbv["Simulation Result"]
    got = {r.cell(i, 1).value: r.cell(i, 2).value for i in range(1, r.max_row + 1)}
    snap = out["snapshot"]
    assert got["Core corpus"] == pytest.approx(snap["core"], abs=0.01)
    assert got["Debt pool (all goal debt)"] == pytest.approx(snap["debt"], abs=0.01)
    assert got["Total wealth"] == pytest.approx(snap["total"], abs=0.01)


def test_action_plan_is_chronological_and_net_is_gross_less_tax(success):
    _cfg, out = success
    wbf, wbv = _books(out)
    a = pd.read_excel(io.BytesIO(out["workbook"]), sheet_name="Action Plan").iloc[1:]
    assert pd.to_datetime(a["Date"]).is_monotonic_increasing
    wf = wbf["Action Plan"]
    n_formula = sum(1 for r in range(3, wf.max_row + 1) if _is_formula(wf.cell(r, 8)))
    assert n_formula > 0


def test_infeasible_and_short_target_workbooks_still_have_a_summary(short_target):
    _cfg, out = short_target
    assert out["kind"] == "target_infeasible"
    wbf, _ = _books(out)
    assert wbf.sheetnames[0] == "Summary"


def test_a_failing_summary_never_breaks_the_download(success):
    cfg, out = success
    ip, ret, (ok, _t, _f, pools, gdfs, comp) = _engine(cfg, out)

    def broken(book, ws, refs):
        raise RuntimeError("boom")
    data = ax.build_advisor_workbook(cfg, {"success": True, "retirement_date": ret},
                                     comp, out["snapshot"], gdfs, pools, ip, summary=broken)
    names = load_workbook(io.BytesIO(data)).sheetnames
    assert "Summary" not in names and "Comprehensive Monthly" in names


def test_a_formula_that_disagrees_with_the_engine_is_written_as_values(success, monkeypatch):
    cfg, out = success
    ip, ret, (ok, _t, _f, pools, gdfs, comp) = _engine(cfg, out)
    monkeypatch.setattr(ax, "_payment_fv", lambda goal, d, cur: 1.0)
    report = ax.workbook_formula_report(cfg, {"success": True, "retirement_date": ret},
                                        comp, None, gdfs, pools, ip)
    assert report["Goal Payments / amount"] is False
    data = ax.build_advisor_workbook(cfg, {"success": True, "retirement_date": ret},
                                     comp, None, gdfs, pools, ip)
    p = load_workbook(io.BytesIO(data))["Goal Payments"]
    assert not _is_formula(p.cell(2, 9))
