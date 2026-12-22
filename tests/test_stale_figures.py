"""Out-of-date SEC tags, unscaled splits and short histories must not reach the table as if they were current.

Run:  python tests/test_stale_figures.py
"""
import json
import re
import subprocess
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from src import forward, leverage, pipeline  # noqa: E402

M = 1_000_000


def flow(val, year, form="10-K"):
    return {"start": f"{year}-01-01", "end": f"{year}-12-31", "val": val * M, "form": form, "filed": f"{year + 1}-02-15"}


def inst(val, end):
    return {"end": end, "val": val * M, "form": "10-K", "filed": f"{int(end[:4]) + 1}-02-15"}


def company(**extra):
    """A company with a fiscal year ending 2025-12-31; `extra` adds or replaces tags (None removes one)."""
    end = "2025-12-31"
    tags = {"NetIncomeLoss": [flow(80, 2024), flow(100, 2025)],
            "NetCashProvidedByUsedInOperatingActivities": [flow(120, 2024), flow(150, 2025)],
            "PaymentsToAcquirePropertyPlantAndEquipment": [flow(40, 2025)],
            "OperatingIncomeLoss": [flow(130, 2025)],
            "DepreciationDepletionAndAmortization": [flow(20, 2025)],
            "IncomeTaxExpenseBenefit": [flow(25, 2025)],
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest": [flow(125, 2025)],
            "LongTermDebtNoncurrent": [inst(300, end)],
            "CashAndCashEquivalentsAtCarryingValue": [inst(100, end)],
            "StockholdersEquity": [inst(400, end)], **extra}
    return {"facts": {"us-gaap": {k: {"units": {"USD": v}} for k, v in tags.items() if v is not None}}}


def check(name, got, want):
    assert got == want, f"{name}: expected {want}, got {got}"
    print(f"ok   {name}: {got}")


def test_leverage():
    out = leverage.compute(company())
    check("all tags current: net debt / EBITDA", out["net_debt_ebitda"], 1.33)
    check("all tags current: ROIC", out["roic"], 17.3)

    out = leverage.compute(company(OperatingIncomeLoss=[flow(900, 2014)]))                       # GE
    check("operating income last tagged in 2014: EBITDA blank", out["ebitda_ttm"], None)
    check("operating income last tagged in 2014: ROIC blank", out["roic"], None)
    filled = pipeline._fill_roic("GE", out, lambda s, d: 130 * M)
    check("... and filled with Yahoo's operating income", filled["roic"], 17.3)
    check("... without touching the saved figures", out["roic"], None)
    check("... blank stays blank if Yahoo has none", pipeline._fill_roic("GE", out, lambda s, d: None)["roic"], None)

    out = leverage.compute(company(DepreciationDepletionAndAmortization=[flow(5, 2018)]))         # TSLA
    check("depreciation last tagged in 2018: EBITDA blank", out["ebitda_ttm"], None)
    check("... ROIC does not need it", out["roic"], 17.3)

    out = leverage.compute(company(PaymentsToAcquirePropertyPlantAndEquipment=None, PaymentsToAcquireProductiveAssets=[flow(9, 2021)]))
    check("capex tag abandoned: FCF blank, not overstated", out["fcf_ttm"], None)
    out = leverage.compute(company(PaymentsToAcquirePropertyPlantAndEquipment=None, PaymentsToAcquireOtherPropertyPlantAndEquipment=[flow(60, 2025)]))
    check("capex under LLY's tag", out["fcf_ttm"], 90 * M)
    out = leverage.compute(company(PaymentsToAcquirePropertyPlantAndEquipment=None))
    check("capex never tagged: FCF = operating cash flow", out["fcf_ttm"], 150 * M)

    out = leverage.compute(company(LongTermDebtNoncurrent=None, CashAndCashEquivalentsAtCarryingValue=[inst(881, "2019-02-03")],   # LULU
                                   CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents=[inst(110, "2025-12-31")]))
    check("plain cash last tagged in 2019: balance date", (out["balance_date"], out["net_debt"]), ("2025-12-31", -110 * M))

    end = "2025-12-31"
    for name, short, current, want in (("kept apart (RTX)", 2, 57, 359), ("kept apart (ETN)", 160, 71, 531), ("included (AMAT)", 130, 120, 430)):
        g = company(ShortTermBorrowings=[inst(short, end)], LongTermDebtCurrent=[inst(current, end)], LongTermDebt=[inst(300 + current, end)])
        check(f"short-term borrowings {name}", leverage.compute(g)["net_debt"], max(want, 300 + current) * M - 100 * M)


def test_splits():
    ends = pd.date_range("2023-03-31", periods=14, freq="QE")
    gaap = [(e, 1.0 + i / 10) for i, e in enumerate(ends)]
    day = pd.Timestamp("2026-05-01")                                    # one quarter ends after it
    split = pd.Series([2.0], index=[day])
    right = [(e, v * 1.05) for e, v in gaap]
    wrong = [(e, v * (2 if e < day else 1)) for e, v in right]
    got, fixed = forward.fix_unscaled_splits(wrong, gaap, split)
    check("old quarters left at the pre-split size (APH) are found", fixed, ["2026-05-01"])
    assert all(abs(a[1] - b[1]) < 1e-9 for a, b in zip(got, right))
    assert forward.fix_unscaled_splits(right, gaap, split) == (right, [])
    print("ok   correctly restated quarters are left alone")
    noisy = [(e, v * 3 if i < 9 else v) for i, (e, v) in enumerate(wrong)]
    check("noisy old quarters, last 4 clear (SNDK later on)", forward.fix_unscaled_splits(noisy, gaap, split)[1], ["2026-05-01"])
    late = pd.Series([8.0], index=[pd.Timestamp("2026-11-20")])
    close = pd.Series(90.0, index=pd.bdate_range("2024-01-01", "2026-11-19"))
    av8 = {"quarters": [{"end": e.date().isoformat(), "eps": v * 8} for e, v in right]}
    out = forward.forward_pe("SNDK", close, av8, [type("P", (), {"end": e, "val": v}) for e, v in gaap], 12.0, 8.2, True, late)
    check("split newer than the last quarter (SNDK now): the unproven history is not used", out["source"], "edgar_gaap")
    check("spin-off factors are left alone", forward.fix_unscaled_splits(wrong, gaap, pd.Series([1.973], index=[day]))[1], [])
    av = {"quarters": [{"end": "2026-06-30", "eps": 0.4}] * 4}
    check("adjusted far above GAAP: US company keeps its history", forward.av_consistent(av, 0.3, us_filer=True), True)
    check("adjusted far above GAAP: foreign listing is still rejected", forward.av_consistent(av, 0.3), False)


def test_yahoo_ebit_gap():
    import types
    ends = pd.to_datetime(["2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"])
    def fake(trailing, quarters):
        t = {"trailing": trailing, "quarterly": quarters}
        return types.SimpleNamespace(Ticker=lambda s: types.SimpleNamespace(get_income_stmt=lambda freq: t[freq]))
    frame = lambda e, v: pd.DataFrame([v], index=["OperatingIncome"], columns=e)
    gap, full = frame(ends, [1.0, 2.0, None, 4.0]), frame(ends, [1.0, 2.0, 3.0, 4.0])
    now, old = frame(ends[3:], [11.0]), frame(ends[:1], [99.0])
    saved = sys.modules.get("yfinance")
    try:
        for name, tr, q, want in [("a quarter missing: Yahoo's 12-month total is used (ETN)", now, gap, 11.0),
                                  ("a 12-month total for another date is not used", old, gap, None),
                                  ("no 12-month total: the 4 quarters are added", None, full, 10.0)]:
            sys.modules["yfinance"] = fake(tr, q)
            check(name, pipeline.yahoo_ebit_ttm("X", "2026-09-30"), want)
    finally:
        sys.modules.pop("yfinance", None)
        if saved is not None:
            sys.modules["yfinance"] = saved


def test_short_history():
    page = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
    fn = re.search(r"^function shortHistory.*?^}", page, re.M | re.S).group(0)
    num = re.search(r"^const num = .*$", page, re.M).group(0)
    cases = [(0.5, "fwd_5y_median", "0.5y"), (2.8, "tr_10y_mean", "2.8y"), (8.4, "fwd_5y_mean", None), (8.4, "fwd_10y_mean", "8.4y"),
             (11, "tr_10y_median", None), (None, "tr_5y_mean", None), (0.5, "forward_pe", None), (0.5, "fwd_vs_5y_median_pct", None)]
    calls = [f"shortHistory({json.dumps({'hist_years': y, k: 20})}, {json.dumps(k)})" for y, k, _ in cases]
    out = json.loads(subprocess.run(["node", "-e", f"{num}\n{fn}\nconsole.log(JSON.stringify([{','.join(calls)}]))"],
                                    capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    for (y, k, want), got in zip(cases, out):
        check(f"{k} on {y} years of prices", got, want)


if __name__ == "__main__":
    test_leverage()
    test_splits()
    test_yahoo_ebit_gap()
    test_short_history()
    print("All stale-figure checks passed")
