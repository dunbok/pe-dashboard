"""FCF yield columns: company value must follow the snapshot price (9:35 or 16:00 ET), not Yahoo's earlier one.

Run:  python tests/test_fcf_yield.py
"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import pipeline, watchlist  # noqa: E402

results = []


def check(label, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {got}" + ("" if ok else f" (expected {want})"))
    results.append(ok)


def prep(fcf=50.0, sbc=20.0, **info):
    """Worth 1000 at Yahoo's price of 100, with 50 of free cash flow and 20 of stock-based pay."""
    info = {"regularMarketPrice": 100.0, "marketCap": 1000.0, "currency": "USD", "financialCurrency": "USD",
            "sector": "Technology", "quoteType": "EQUITY", **info}
    lev = {"fcf_ttm": fcf, "sbc_ttm": sbc}
    return pipeline.Prep(watchlist.Symbol("T:X", None, "X"), info, None, pd.DataFrame(), {}, {}, lev)


def both(p, price):
    """What the daily run puts in the two columns when the snapshot price is `price`."""
    row = pipeline.finalize([p], {"X": (price, "open")})[0]
    return row["fcf_yield"], row["fcf_yield_sbc"]


check("price unchanged", both(prep(), 100.0), (5.0, 3.0))
check("opens 20% lower -> yield rises", both(prep(), 80.0), (6.2, 3.8))
check("opens 25% higher -> yield falls", both(prep(), 125.0), (4.0, 2.4))
check("burning cash stays negative", both(prep(fcf=-50.0), 80.0), (-6.2, -8.8))
check("2-for-1 split is not a cheaper company", both(prep(), 50.0), (5.0, 3.0))
check("1-for-8 reverse split is not a dearer company", both(prep(), 800.0), (5.0, 3.0))
check("no Yahoo price to compare with -> Yahoo's value as is", both(prep(regularMarketPrice=None), 80.0), (5.0, 3.0))
check("no market value -> blank", both(prep(marketCap=None), 80.0), (None, None))
check("reports in another currency -> blank", both(prep(financialCurrency="TWD"), 80.0), (None, None))

print(f"\n{sum(results)}/{len(results)} passed")


def test_all_checks_pass():
    assert all(results), f"{results.count(False)} check(s) failed"


if __name__ == "__main__":
    sys.exit(0 if all(results) else 1)
