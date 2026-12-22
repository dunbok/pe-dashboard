"""Checks for the ETF section's calculations. Run: python tests/test_etf.py"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import etf, etf_holdings as eh  # noqa: E402

XML = """<edgarSubmission xmlns="http://www.sec.gov/edgar/nport"><formData><genInfo><repPdDate>2026-09-30</repPdDate></genInfo>
<invstOrSecs>{}</invstOrSecs></formData></edgarSubmission>"""
SEC = "<invstOrSec><name>{}</name><curCd>USD</curCd><valUSD>{}</valUSD><assetCat>{}</assetCat><payoffProfile>{}</payoffProfile></invstOrSec>"


def test_holdings_file_keeps_only_long_shares():
    xml = XML.format(SEC.format("Apple Inc", 10, "EC", "Long") + SEC.format("Cash fund", 5, "STIV", "Long") + SEC.format("X", 3, "EC", "Short"))
    d, hs = eh.parse_nport(xml)
    assert d == "2026-09-30" and [h.name for h in hs] == ["Apple Inc"]


def test_company_names_match_the_sec_list():
    names = eh.name_map({i: {"title": t, "ticker": k} for i, (t, k) in enumerate([
        ("AMAZON COM INC", "AMZN"), ("SCHWAB CHARLES CORP", "SCHW"), ("VERTEX PHARMACEUTICALS INC / MA", "VRTX"),
        ("PRICE T ROWE GROUP INC", "TROW"), ("BERKSHIRE HATHAWAY INC", "BRK-A")])})
    for name, want in [("Amazon.com, Inc.", "AMZN"), ("Charles Schwab Corp/The", "SCHW"), ("Vertex Pharmaceuticals Inc", "VRTX"),
                       ("T Rowe Price Group Inc", "TROW"), ("Berkshire Hathaway Inc", "BRK-B"), ("Samsung Electronics Co Ltd", None)]:
        assert eh.match(eh.Holding(name, 1), names, {}) == want, name


def test_fund_pe():
    v, p0, eps = {"A": 100, "B": 100}, {"A": 10, "B": 50}, {"A": 1, "B": 2}
    assert etf.fund_pe(v, 200, p0, p0, eps)[0] == 200 / 14                       # 10 shares x 1 + 2 shares x 2
    assert etf.fund_pe(v, 200, p0, {"A": 20, "B": 100}, eps)[0] == 400 / 14      # prices doubled, earnings did not
    assert etf.fund_pe(v, 200, p0, p0, {"A": 1, "B": -2})[0] == 200 / 6          # a loss reduces the fund's earnings
    assert etf.fund_pe(v, 200, p0, p0, {"A": 1})[0] is None                      # only half covered
    assert etf.fund_pe(v, 200, p0, p0, {"A": -1, "B": -1})[0] is None            # no earnings


def test_next_12_months_blend():
    assert etf.blend_12m(10, 20, 365) == 10 and etf.blend_12m(10, 20, 0) == 20 and etf.blend_12m(10, 20, 365 / 2) == 15
    assert etf.blend_12m(10, None, 100) is None


def test_stats_need_five_years():
    long = pd.Series(20.0, index=pd.date_range("2019-10-04", "2026-12-18", freq="W-FRI"))
    assert etf.stats(long)["mean_5y"] == 20.0
    assert etf.stats(long[-100:])["mean_5y"] is None and etf.stats(long[-100:])["mean_all"] == 20.0


def test_daily_rows():
    base = {"name": "n", "section": "s", "price_basis": "close", "trailing_eps_src": "Yahoo fund"}
    rows = [{**base, "ticker": t, "price": p, "trailing_pe": 21.0 if t == "XLK" else 9.0} for t, p in [("SPY", 700), ("XLK", 110), ("IGV", 110), ("EWY", 100)]]
    rows.append({"ticker": "AAPL", "price": 1, "trailing_pe": 9.0, "trailing_eps_src": "SEC"})
    calc = {"ref_date": "2026-12-18", "funds": {"XLK": {"ref_price": 100, "trailing_pe": 20.0, "forward_pe": 10.0, "coverage": 99,
            "mean_5y": 25.0, "median_5y": 24.0, "since": "2019-10-04", "holdings_date": "2026-09-30"}}}
    calc["funds"]["IGV"] = calc["funds"]["XLK"]
    spy, xlk, igv, ewy = etf.daily_rows(rows, calc, {"trailing_pe": 23.6, "forward_pe": 16.9, "fwd_5y_mean": 19.7}, "2026-12-21")
    assert (xlk["trailing_pe"], xlk["forward_pe"], xlk["source"]) == (22.0, 11.0, "calc")
    assert igv["trailing_pe"] is None and igv["source"] == "disagree" and igv["forward_pe"] == 11.0   # 22 vs Yahoo's 9
    assert spy["forward_pe"] == 16.9 and spy["fwd_mean"] == 19.7
    assert ewy["trailing_pe"] is None and ewy["source"] == "unverified" and ewy["yahoo_pe"] == 9.0
    assert etf.daily_rows(rows, calc, None, "2027-02-01")[1]["trailing_pe"] is None      # weekly figures too old
    split = [{**rows[1], "price": 30}]
    assert etf.daily_rows(split, calc, None, "2026-12-21")[0]["trailing_pe"] is None     # price jumped like a split


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f()
            print("ok  ", k)
