"""EV / EBITDA column: the sum itself, currencies, disagreeing sources, and the reasons for blank cells.

Run:  python tests/test_ev_ebitda.py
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


def prep(lev=None, ticker="X", rates=None, **info):
    """A stock priced at 100 with a market value of 1000, reporting in USD unless told otherwise."""
    info = {"regularMarketPrice": 100.0, "marketCap": 1000.0, "currency": "USD", "financialCurrency": "USD",
            "sector": "Technology", "quoteType": "EQUITY", **info}
    fx = pipeline._cap_fx(info, lambda c: pd.Series([rates[c], None]) if rates and c in rates else None)
    return pipeline.Prep(watchlist.Symbol("T:" + ticker, None, ticker), info, None, pd.DataFrame(), {}, {}, lev, fx)


def ev(p, price=100.0):
    v, src, blank, note = pipeline._ev_cells(p, price)
    return (None if v is None else round(v, 2)), src, blank


SEC = {"net_debt": 200.0, "ebitda_ttm": 100.0}
YAHOO = {"totalDebt": 300.0, "totalCash": 100.0, "ebitda": 100.0}

# the sum
check("(1000 + 200 debt) / 100", ev(prep(SEC)), (12.0, "SEC", None))
check("net cash lowers it", ev(prep({"net_debt": -200.0, "ebitda_ttm": 100.0})), (8.0, "SEC", None))
check("market value follows our price, not Yahoo's", ev(prep(SEC), price=110.0), (13.0, "SEC", None))
check("Yahoo fills in when SEC has no figures", ev(prep(None, **YAHOO)), (12.0, "Yahoo", None))
check("Yahoo fills in when SEC EBITDA is negative", ev(prep({"net_debt": 0.0, "ebitda_ttm": -5.0}, **YAHOO)), (12.0, "Yahoo", None))

# two sources
check("close enough -> SEC", ev(prep(SEC, **{**YAHOO, "ebitda": 110.0})), (12.0, "SEC", None))
check("Yahoo higher by a lot -> higher, marked", ev(prep(SEC, **{**YAHOO, "ebitda": 50.0})), (24.0, "Both", None))
check("SEC higher by a lot -> higher, marked", ev(prep(SEC, **{**YAHOO, "ebitda": 200.0})), (12.0, "Both", None))

# currencies: listed in USD, reports in TWD at 0.03 USD each -> 1000 USD is 33333 TWD
tw = {"financialCurrency": "TWD", "totalDebt": 0.0, "totalCash": 0.0, "ebitda": 3333.333}
check("market value is converted to the reporting currency", ev(prep(None, rates={"TWD": 0.03}, **tw)), (10.0, "Yahoo", None))
check("no exchange rate -> blank, never a guess", ev(prep(None, **tw)), (None, None, "no data"))
check("Tokyo listing reporting in yen needs no rate", ev(prep(None, currency="JPY", financialCurrency="JPY", **YAHOO)), (12.0, "Yahoo", None))
check("unknown reporting currency -> blank", ev(prep(None, financialCurrency=None, **YAHOO)), (None, None, "no data"))

# blanks say why
check("bank or card company", ev(prep(SEC, sector="Financial Services")), (None, None, "financial"))
check("REIT", ev(prep(SEC, sector="Real Estate")), (None, None, "real estate"))
check("GM and its finance arm", ev(prep(SEC, ticker="GM")), (None, None, "finance arm"))
check("ETF", ev(prep(None, quoteType="ETF", sector=None)), (None, None, "ETF"))
check("negative EBITDA", ev(prep({"net_debt": 0.0, "ebitda_ttm": -5.0})), (None, None, "loss"))
check("more cash than the company is worth", ev(prep({"net_debt": -2000.0, "ebitda_ttm": 100.0})), (None, None, "net cash"))
check("nothing available", ev(prep(None)), (None, None, "no data"))
check("no price", ev(prep(SEC), price=None), (None, None, "no data"))

# the finished row and the saved table both carry it
row = pipeline.finalize([prep(SEC)], {"X": (100.0, "close")})[0]
check("row built by the daily run", (row["ev_ebitda"], row["ev_src"], row["ev_blank"]), (12.0, "SEC", None))
check("every saved column exists in the row", [c for c in pipeline.COLUMNS if c not in row], [])

print(f"\n{sum(results)}/{len(results)} passed")


def test_all_checks_pass():
    assert all(results), f"{results.count(False)} check(s) failed"


if __name__ == "__main__":
    sys.exit(0 if all(results) else 1)
