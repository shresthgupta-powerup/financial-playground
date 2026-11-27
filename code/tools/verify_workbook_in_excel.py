"""Recalculate an advisor workbook in real Excel and check every formula.

Windows + Microsoft Excel only (not part of the pytest suite). The workbook
is written with every formula's result cached next to it; this opens it in
Excel through COM, forces a full recalculation, saves a copy, and compares
each formula cell's recalculated value with the cached one. Any mismatch,
or any Excel error value (#NAME?, #VALUE!, ...), is a bug in a formula.

    python code/tools/verify_workbook_in_excel.py plan.xlsx [more.xlsx ...]

Exit code 0 when every workbook passes.
"""

import os
import subprocess
import sys
import tempfile

from openpyxl import load_workbook

_PS = r"""
$ErrorActionPreference = 'Stop'
$xl = New-Object -ComObject Excel.Application
$xl.Visible = $false
$xl.DisplayAlerts = $false
try {
    $wb = $xl.Workbooks.Open('%IN%', 0, $true)
    $xl.CalculateFull()
    $wb.SaveAs('%OUT%', 51)
    $wb.Close($false)
} finally {
    $xl.Quit()
    [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($xl)
}
"""

_ERRORS = ("#NAME?", "#VALUE!", "#REF!", "#DIV/0!", "#N/A", "#NUM!", "#NULL!", "#SPILL!", "#CALC!")


def recalc_in_excel(path: str) -> str:
    out = os.path.join(tempfile.mkdtemp(prefix="xlverify_"), "recalculated.xlsx")
    script = _PS.replace("%IN%", os.path.abspath(path).replace("'", "''")).replace(
        "%OUT%", out.replace("'", "''"))
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                   check=True, capture_output=True, text=True, timeout=600)
    return out


def _close(a, b) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(float(a) - float(b)) <= 0.01 + 1e-9 * abs(float(a))
    if hasattr(a, "toordinal") and hasattr(b, "toordinal"):
        return a.toordinal() == b.toordinal()
    if a in (None, "") and b in (None, ""):
        return True
    return a == b


def verify(path: str, show: int = 15) -> dict:
    formulas = load_workbook(path)                      # formula text
    cached = load_workbook(path, data_only=True)        # values we wrote
    excel = load_workbook(recalc_in_excel(path), data_only=True)   # Excel's own
    n, bad, errors = 0, [], []
    for ws in formulas.worksheets:
        wc, we = cached[ws.title], excel[ws.title]
        for row in ws.iter_rows():
            for c in row:
                if not (isinstance(c.value, str) and c.value.startswith("=")):
                    continue
                n += 1
                mine, xl = wc[c.coordinate].value, we[c.coordinate].value
                if isinstance(xl, str) and xl in _ERRORS:
                    errors.append((ws.title, c.coordinate, xl, c.value))
                elif not _close(xl, mine):
                    bad.append((ws.title, c.coordinate, mine, xl, c.value))
    return {"path": path, "formulas": n, "mismatches": bad, "errors": errors,
            "ok": not bad and not errors, "show": show}


def main(paths) -> int:
    rc = 0
    for p in paths:
        r = verify(p)
        print(f"{os.path.basename(p)}: {r['formulas']} formulas recalculated in Excel - "
              f"{len(r['mismatches'])} mismatches, {len(r['errors'])} errors")
        for item in (r["errors"] + r["mismatches"])[: r["show"]]:
            print("   ", item)
        rc |= 0 if r["ok"] else 1
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
