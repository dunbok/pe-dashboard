"""Checks for the ETF section's calculations. Run: python tests/test_etf.py"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import etf, etf_holdings as eh, yahoo_fin  # noqa: E402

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


def test_fund_metrics_add_up_the_holdings():
    inf = {"currency": "USD", "marketCap": 100, "sector": "Technology", "totalDebt": 30, "totalCash": 10, "ebitda": 10}
    lev = {"net_debt": 20, "ebitda_ttm": 10, "fcf_ttm": 5, "sbc_ttm": 1, "nopat": 6, "invested": 60, "f_score": 8, "shares_chg_3y": -3.0}
    a, bank = etf.company(inf, lev, 1.0), etf.company({**inf, "sector": "Financial Services"}, lev, 1.0)
    twd = etf.company({**inf, "financialCurrency": "TWD", "marketCap": 10}, {}, 10.0)       # reports in another currency: Yahoo's figures
    assert twd["nd"] == 0.2 and twd["ebitda"] == 0.1 and twd.get("fcf") is None
    loss = {"skip": None, "nd": 0.0, "ebitda": -0.02, "fcf": 0.0, "sbc": 0.0, "nopat": -0.02, "invested": 0.2, "f_score": 2.0, "shares": 9.0}
    m = etf.fund_metrics({"A": 60, "L": 20, "B": 20}, 100, {"A": a, "L": loss, "B": bank})
    assert m["left_out"] == 20 and abs(m["ebitda"] - (60 * .1 - 20 * .02) / 80) < 1e-9 and m["f_score"] == (60 * 8 + 20 * 2) / 80
    assert abs(m["roic"] - (60 * .06 - 20 * .02) / (60 * .6 + 20 * .2) * 100) < 1e-9
    assert m["est"] == {} and m["cover_y_ebitda"] == 75
    b = etf.fund_metrics({"B": 100}, 100, {"B": bank})                                  # a fund of banks: share count only
    assert b["why"] == "financial" and b["shares_chg_3y"] == -3.0 and "fcf" not in b
    cells = etf.metric_cells(b, 1.0)
    assert cells["shares_chg_3y"] == -3.0 and cells["roic"] is None and cells["na"]["roic"] == cells["ev_blank"] == "n/a for banks"
    reit = etf.fund_metrics({"R": 100}, 100, {"R": etf.company({**inf, "sector": "Real Estate"}, lev, 1.0)})
    assert reit["why"] is None and reit["fcf"] == 0.05                                   # a property fund is measured on its own
    assert etf.fund_metrics({"A": 45}, 100, {"A": a})["fcf"] is None                     # more than half the fund has no data
    part = etf.fund_metrics({"A": 60}, 100, {"A": a})
    assert part["fcf"] == 0.05 and part["est"]["fcf"] == 60 and "roic" in etf.metric_cells(part, 1.0)["est"]      # shown, marked
    one = etf.fund_metrics({"A": 100}, 100, {"A": a})
    c = etf.metric_cells(one, 1.0)
    assert (c["ev_ebitda"], c["net_debt_ebitda"], c["fcf_yield"], c["fcf_yield_sbc"], c["roic"]) == (12.0, 2.0, 5.0, 4.0, 10.0)
    assert etf.metric_cells(one, 2.0)["ev_ebitda"] == 22.0 and etf.metric_cells(one, 2.0)["fcf_yield"] == 2.5   # the price doubled
    assert etf.metric_cells({**one, "y_ebitda": 0.2}, 1.0)["ev_blank"] == "sources disagree"


def test_yahoo_statements_fill_what_the_sec_lacks():
    inf = {"currency": "USD", "marketCap": 100, "sector": "Technology"}
    stm = {"fcf_ttm": 50, "sbc_ttm": 10, "nopat": 60, "invested": 600, "f_score": 7, "shares_chg_3y": 1.5}
    c = etf.company(inf, {}, 10.0, stm)                                                 # reports in another currency, 10 to the dollar
    assert (c["fcf"], c["nopat"], c["invested"], c["f_score"], c["shares"]) == (0.05, 0.06, 0.6, 7, 1.5)
    c = etf.company(inf, {"fcf_ttm": 5, "nopat": 9, "invested": None}, 1.0, stm)
    assert c["fcf"] == 0.05 and c["nopat"] == 0.6 and c["invested"] == 6                 # SEC first; ROIC never mixes the two
    assert etf.company({**inf, "symbol": "U-UN.TO"}, {}, 1.0)["skip"] == "stockpile"
    split = etf.company({**inf, "netIncomeToCommon": 10, "forwardPE": 1.2}, {}, 1.0)
    assert split["ey"] == 0.1 and split["fwd_ey"] is None                                # forward P/E 1.2 against a trailing 10


def test_yahoo_figures():
    y = lambda *v: dict(zip(("2022-12-31", "2023-12-31", "2024-12-31", "2025-12-31"), map(float, v)))
    d = {"annualFreeCashFlow": y(1, 2, 3, 4), "trailingFreeCashFlow": {"2026-09-30": 6.0}, "trailingStockBasedCompensation": {"2019-12-31": 9.0},
         "annualOperatingIncome": y(1, 1, 1, 100), "annualPretaxIncome": y(1, 1, 1, 100), "annualTaxProvision": y(0, 0, 0, 25),
         "annualStockholdersEquity": y(1, 1, 1, 500), "annualTotalDebt": y(1, 1, 1, 100), "annualCashCashEquivalentsAndShortTermInvestments": y(0, 0, 0, 50),
         "annualOrdinarySharesNumber": y(1000, 990, 980, 1100), "annualPreferredSharesNumber": y(140, 140, 140, 140)}
    real, yahoo_fin.date = yahoo_fin.date, type("D", (__import__("datetime").date,), {"today": classmethod(lambda c: c(2026, 12, 24))})
    try:
        f = yahoo_fin.figures(d)
    finally:
        yahoo_fin.date = real
    assert f["fcf_ttm"] == 6 and f["sbc_ttm"] is None                                   # last updated in 2019: ignored
    assert f["nopat"] == 75 and f["invested"] == 550
    assert f["shares_chg_3y"] == -4.0                                                   # 2025 count includes the preferred shares


def test_reported_eps_is_placed_on_its_quarter():
    ends = pd.date_range("2023-03-31", "2026-09-30", freq="QE")
    rows = [((e + pd.Timedelta(days=28)).date().isoformat(), 1.0) for e in ends]
    assert [d for d, _ in etf.reported_quarters(rows, list(ends), 4.0)] == list(ends)
    assert etf.reported_quarters(rows, list(ends), 40.0) == []                  # another currency or share basis
    assert len(etf.reported_quarters(rows[:3] + rows[4:], list(ends), 4.0)) == len(ends) - 4      # nothing from before a hole


def test_foreign_fund_pe():
    gm = etf.company({"symbol": "GM", "marketCap": 10, "currency": "USD", "forwardPE": 0.02}, {}, 1.0)
    assert gm["skip"] == "finance arm" and gm["fwd_ey"] is None
    cos = {"A": {"ey": 0.2}, "B": {"ey": -0.1}, "C": {"ey": None}}
    assert abs(etf.yield_pe({"A": 50, "B": 40, "C": 10}, 100, cos, "ey")[0] - 90 / (10 - 4)) < 1e-9
    assert etf.yield_pe({"A": 45, "C": 55}, 100, cos, "ey")[0] is None


def test_daily_rows():
    base = {"name": "n", "section": "s", "price_basis": "close", "trailing_eps_src": "Yahoo fund"}
    rows = [{**base, "ticker": t, "price": p, "trailing_pe": 21.0 if t == "XLK" else 9.0} for t, p in [("SPY", 700), ("XLK", 110), ("IGV", 110), ("EWY", 100)]]
    rows.append({"ticker": "AAPL", "price": 1, "trailing_pe": 9.0, "trailing_eps_src": "SEC"})
    calc = {"ref_date": "2026-12-18", "funds": {"XLK": {"ref_price": 100, "trailing_pe": 20.0, "forward_pe": 10.0, "coverage": 99,
            "mean_5y": 25.0, "median_5y": 24.0, "since": "2019-10-04", "holdings_date": "2026-09-30"}}}
    calc["funds"]["IGV"] = calc["funds"]["XLK"]
    spy, xlk, igv, ewy = etf.daily_rows(rows, calc, {"trailing_pe": 23.6, "forward_pe": 16.9, "fwd_5y_mean": 19.7}, "2026-12-21")
    assert (xlk["trailing_pe"], xlk["forward_pe"], xlk["source"]) == (22.0, 11.0, "calc")
    assert igv["trailing_pe"] == 22.0 and "9" in igv["est"]["trailing_pe"] and igv["forward_pe"] == 11.0   # 22 vs Yahoo's 9: marked
    assert xlk["est"] == {} and igv["tr_5y_median"] == 24.0
    assert spy["forward_pe"] == 16.9 and spy["fwd_5y_mean"] == 19.7
    assert ewy["trailing_pe"] is None and ewy["source"] == "unverified" and ewy["yahoo_pe"] == 9.0
    assert ewy["na"]["roic"] == ewy["na"]["fwd_5y_mean"] == "not worked out yet"         # an ETF added this week
    assert etf.daily_rows(rows, calc, None, "2027-02-01")[1]["trailing_pe"] is None      # weekly figures too old
    split = [{**rows[1], "price": 30}]
    assert etf.daily_rows(split, calc, None, "2026-12-21")[0]["trailing_pe"] is None     # price jumped like a split


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_"):
            f()
            print("ok  ", k)
