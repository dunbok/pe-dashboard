"""Data-health checks: split detection, distorted averages, and the drops that stop a run.

Run:  python tests/test_health.py
"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import health  # noqa: E402
from src.health import split_ratio  # noqa: E402

results = []


def check(label, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {got}")
    results.append(ok)


# ratio guess: closest common ratio wins
check("exact 2-for-1", split_ratio(200.0, 100.0), "2-for-1")
check("exact 10-for-1", split_ratio(1000.0, 100.0), "10-for-1")
check("reverse 1-for-8", split_ratio(10.0, 80.0), "1-for-8")
check("3-for-2", split_ratio(150.0, 100.0), "3-for-2")
check("bad inputs", split_ratio(0, 5), None)
check("a -60% move matches no common ratio well enough", split_ratio(100.0, 40.0, tol=0.15), None)


# end to end through check(): the SNDK case (-90%), with and without Yahoo confirming a split
def run(lookup, old=797.24, cur=86.33):
    prev = pd.DataFrame([{"ticker": "SNDK", "price": old, "trailing_pe": 6.1}])
    orig = health._previous
    health._previous = lambda day: prev
    try:
        rows = [{"ticker": "SNDK", "price": cur, "trailing_pe": 0.7, "forward_pe": 2.4}]
        return health.check(rows, "2026-11-20", split_lookup=lookup)[1]
    finally:
        health._previous = orig


w = run(lambda t: "8-for-1")
check("Yahoo confirms 8-for-1 -> reported as a split, not a crash", any("8-for-1 stock split (confirmed by Yahoo)" in x for x in w), True)
w = run(lambda t: None)
check("no split listed -> hedged wording, never called a confirmed split",
      any("Yahoo lists no split" in x for x in w) and not any("confirmed" in x for x in w), True)


# a recent split only explains a jump of roughly the right size
def is_split(split, old, cur):
    return any("confirmed by Yahoo" in x for x in run(lambda t: split, old, cur))


def is_flagged(split, old, cur):
    return any(f"does not match its recent {split} stock split (bad quote?)" in x for x in run(lambda t: split, old, cur))


check("SNDK's real prices (824.26 -> 86.33) -> split", is_split("8-for-1", 824.26, 86.33), True)
check("3-for-2 split (Yahoo label 1.5-for-1) plus a 15% drop -> split", is_split("1.5-for-1", 150.0, 85.0), True)
check("reverse 1-for-8 split -> split", is_split("1-for-8", 10.0, 80.0), True)
check("bad quote (90 -> 0.90) days after a split -> flagged", is_flagged("8-for-1", 90.0, 0.9), True)
check("jump the wrong way after a split -> flagged", is_flagged("8-for-1", 90.0, 180.0), True)
check("bad quote is not also called a split", is_split("8-for-1", 90.0, 0.9), False)


# ---- distorted averages are blanked, medians and normal averages are not
def scrub(**kw):
    r = {"ticker": "X", "note": None, **kw}
    return r, health.scrub_means(r)


r, m = scrub(fwd_5y_mean=2.2e17, fwd_5y_median=15.0, tr_5y_mean=60.0, tr_5y_median=10.0, tr_10y_mean=20.0, tr_10y_median=18.0)
check("CRDO-style 2.2e17 average and a 6x-median average are blanked", (r["fwd_5y_mean"], r["tr_5y_mean"], len(m)), (None, None, 2))
check("medians and the normal average are untouched", (r["fwd_5y_median"], r["tr_5y_median"], r["tr_10y_mean"]), (15.0, 10.0, 20.0))
check("the row note says why, with the original number", "60.0 is distorted" in r["note"] and "5y trailing mean" in r["note"], True)
r, m = scrub(tr_5y_mean=600.0, tr_5y_median=300.0)
check("an average above 500 is blanked even when close to its median", (r["tr_5y_mean"], r["tr_5y_median"]), (None, 300.0))
r, m = scrub(tr_5y_mean=40.0, tr_5y_median=10.0, note="keep me")
check("4x the median is kept and the note is unchanged", (r["tr_5y_mean"], r["note"], m), (40.0, "keep me", []))
r, m = scrub(tr_5y_mean=90.0, tr_5y_median=10.0, note="keep me")
check("an existing note is kept", r["note"].startswith("keep me; "), True)
r, m = scrub(tr_5y_mean=None, tr_5y_median=None)
check("blank history stays blank", (r["tr_5y_mean"], r["note"], m), (None, None, []))


# ---- drops that must stop the run
def drop(rows, subset=False):
    orig = health._previous
    health._previous = lambda day: pd.DataFrame([{"ticker": f"T{i}", "price": 100.0, "trailing_pe": 20.0} for i in range(10)])
    try:
        return health.check(rows, "2026-01-02", subset=subset, split_lookup=lambda t: None)
    finally:
        health._previous = orig


def table(n, blank=0):
    return [{"ticker": f"T{i}", "price": 100.0, "trailing_pe": None if i < blank else 20.0, "forward_pe": 18.0} for i in range(n)]


check("same table as yesterday -> nothing flagged", drop(table(10)), ([], []))
check("20% fewer rows stops the run", any("row count" in x for x in drop(table(8))[0]), True)
check("half the trailing P/Es missing stops the run", any("trailing P/E available" in x for x in drop(table(10, 5))[0]), True)
check("a few-symbols test run skips the comparison", drop(table(1), subset=True)[0], [])

print(f"\n{sum(results)}/{len(results)} passed")


def test_all_checks_pass():
    assert all(results), f"{results.count(False)} check(s) failed"


if __name__ == "__main__":
    sys.exit(0 if all(results) else 1)
