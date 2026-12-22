"""Check the quality filter's pass / not scored / fail rules by running the page's own code in Node.js.

Run:  python tests/test_quality_gate.py
"""
import json
import re
import subprocess
from pathlib import Path

PAGE = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text(encoding="utf-8")

GOOD = {"roic": 12, "fcf_yield_sbc": 0.1, "net_debt_ebitda": 2.9, "f_score": 6}   # every measure just inside its limit
BAD = {"roic": 11.9, "fcf_yield_sbc": 0, "net_debt_ebitda": 3, "f_score": 5}      # every measure just outside

CASES = [("all four good", GOOD, "pass"), ("no data (ETF, bank)", dict.fromkeys(GOOD), "nodata"),
         ("debt only, good (TSM)", {"net_debt_ebitda": -0.8}, "unscored"),
         ("debt only, bad", {"net_debt_ebitda": 14.2}, "fail")]
for k in GOOD:
    CASES.append((f"{k} missing", {**GOOD, k: None}, "unscored"))
    CASES.append((f"{k} bad", {**GOOD, k: BAD[k]}, "fail"))
    other = next(o for o in GOOD if o != k)
    CASES.append((f"{k} missing and {other} bad", {**GOOD, k: None, other: BAD[other]}, "fail"))


def main():
    start, end = PAGE.index("const GATE = "), PAGE.index("const redFlagList")
    num = re.search(r"^const num = .*$", PAGE, re.M).group(0)
    js = (num + "\n" + PAGE[start:end] +
          f"\nconsole.log(JSON.stringify({json.dumps([c[1] for c in CASES])}.map((r) => [gateStatus(r), passesGate(r)])));")
    got = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    for (name, _, want), (status, shown) in zip(CASES, got):
        assert status == want, f"{name}: expected {want}, got {status}"
        assert shown == (want in ("pass", "unscored")), f"{name}: filter shows it = {shown}"
        print(f"ok   {name}: {status}")
    print(f"All {len(CASES)} quality gate checks passed")


if __name__ == "__main__":
    main()
