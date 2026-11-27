# Financial Planning Playground

The firm's **only** financial-plan build (the CRM stopped running its own in
August 2026). A Streamlit app on top of a deterministic planning engine:
enter a client's corpus, investment streams and goals; the engine solves the
earliest feasible retirement month (or tests a chosen one and sizes the extra
SIP), and shows the month-by-month plan.

Live: https://financial-playground.streamlit.app

**Engine version:** the stamp shown in the app header — currently
`v2grid+goaltaxequity+fixedstart` — is `ENGINE_SOURCE_SHA` in
`code/app/planning/engine.py`. Two saved runs with the same stamp reproduce.
Every deliberate model change bumps it and gets an entry in
[v3_docs/DECISIONS.md](v3_docs/DECISIONS.md) with its reasoning and measured
impact on the logged corpus.

## What is in the repo

| path | what |
|---|---|
| `streamlit_app.py` | the planner UI: form, run, results, downloads, client version history |
| `pages/Goal_parking.py` | second page: upload the CRM's purposes export, see what each goal needs parked in debt/hybrid and when |
| `code/app/planning/engine.py` | the simulator: `find_retirement_date` (solver) and `run_simulation` |
| `code/app/planning/grid_engine.py` | the v2 goal grid — slice plans, path-consistent sizing, chain-shaped tables |
| `code/app/planning/goal_grid.py` | the doc-literal reference calculator, validated against the model owner's worked tables |
| `code/app/planning/parking.py` | per-goal parking schedule from a CRM goal row alone |
| `code/app/planning/validation.py` | input rules |
| `code/app/planning/advisor_export.py` | the advisor Excel workbook |
| `code/tests/` | the executable spec — see below |
| `crm_samples/` | the CRM goals-contract sample files and field notes |
| `v3_docs/SIMULATION_MODEL.md` | **how the model works, end to end** — read this first |
| `v3_docs/DECISIONS.md` | **why each non-obvious choice was made**, newest first |
| `docs/` | the July 2026 handoff contracts and audit — **historical (v1)**, kept for provenance |

## Run locally

```
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -r requirements.txt
streamlit run streamlit_app.py
```

Tests (nothing but the pip install above):

```
pytest code/tests/test_planning_engine.py code/tests/test_goal_grid.py code/tests/test_planning_oracle.py code/tests/test_crm_contract.py code/tests/test_parking.py code/tests/test_advisor_workbook.py -q
```

187 passed expected (~90s). `test_planning_invariants.py` needs `psycopg2`
(an app-side dependency) and fails collection without it — pre-existing,
unrelated to the model.

## Deploy (Streamlit Community Cloud)

Push to `main` redeploys. Main file `streamlit_app.py`, Python 3.12,
dependencies from `requirements.txt`. The engine needs no secrets. Client
version history (save/load runs by phone) needs a Google service account in
the app's secrets; without it the feature reports "not configured" and
everything else works.

Two deploy gotchas: a push hot-reloads `streamlit_app.py` but not cached
engine modules or a new `pages/` file — hit **Reboot app** in the Cloud
console and confirm the header stamp. And Cloud sometimes resolves an older
pandas that breaks `merge_asof`; the pin in `requirements.txt` exists for
that.

## Reading order

1. [00_START_HERE.md](00_START_HERE.md) — orientation and ground rules.
2. [v3_docs/SIMULATION_MODEL.md](v3_docs/SIMULATION_MODEL.md) — the model.
3. [v3_docs/DECISIONS.md](v3_docs/DECISIONS.md) — before changing any behaviour.
4. `code/tests/` — what the model is contractually held to.
