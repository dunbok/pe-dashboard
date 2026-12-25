"""ETF section of the dashboard: each fund's P/E now, forward P/E, and its own past P/E.

Weekly (python -m src.etf, .github/workflows/etf-weekly.yml): work out P/E from what each fund holds
  holdings       the fund's quarterly SEC N-PORT filings (src/etf_holdings.py), back to late 2019
  trailing P/E   value of the holdings / their last-four-quarters GAAP earnings (SEC), week by week
  forward P/E    value of the holdings / expected earnings for the next 12 months (Yahoo consensus, this and next
                 fiscal year blended by date). Its past is approximated from the adjusted EPS companies later reported,
                 as on the Stocks tab.
  -> data/etf_calc.json and docs/data/series/{FUND}.json (chart)
Daily (called by src/run.py): move the weekly figures with the fund's price since then; earnings only change weekly.
  -> docs/data/etfs.json and data/etf_pe_history.csv

Debt, cash flow and quality columns are the holdings' figures added up as if the fund were one company (fund_metrics).
SPY keeps its existing P/E sources (multpl.com and FactSet, src/benchmark.py). Funds of foreign companies get today's
figures only, from Yahoo's company data (refresh_foreign); VXUS is worked out from its 1,500 largest companies.
Rule everywhere: no data -> None. Never a guess.
"""
from __future__ import annotations

import json
import math
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pandas as pd

from . import edgar, etf_holdings as eh, forward, leverage, prices, trailing, yahoo_fin
from .config import DATA, ROOT

CALC_FILE = DATA / "etf_calc.json"
HISTORY = DATA / "etf_pe_history.csv"
OUT = ROOT / "docs" / "data" / "etfs.json"
SERIES_DIR = ROOT / "docs" / "data" / "series"

CALC_FUNDS = ["SPY", "QQQ", "VTI", "XLK", "XLC", "XLI", "XLE", "XLU", "XLF", "XLRE", "XLY", "XLP", "XLV", "XLB", "SMH", "SOXX", "IGV"]
# Same index, better reports: SPY files none of this kind (IVV: also the S&P 500), QQQ only since 2026 (QQQM: also the Nasdaq 100).
HOLDINGS_FROM = {"SPY": "IVV", "QQQ": "QQQM"}
TOP_N = 500                # largest holdings used per report (VTI holds ~3,500; the top 500 are most of its value)
EPS_CARRY_WEEKS = 26
MIN_COVER = 0.80           # share of the fund's value that must have earnings data, else that week is blank
EST_COVER = 0.50           # today's figures that cover less than MIN_COVER but at least this much are shown, marked as an estimate
# Funds of foreign companies: no SEC earnings, so today's figures only, from Yahoo's company data. No history: Yahoo keeps
# only about four years of yearly results.
FOREIGN_FUNDS = {"EWY": None, "KWEB": None, "HUMN": None, "URNM": "Sprott Uranium Miners ETF", "DRAM": "Roundhill Memory ETF", "VXUS": None}
FOREIGN_TOP = 1500         # VXUS holds about 8,600 companies; the largest 1,500 are 86% of its value
SYMBOLS = DATA / "isin_symbols.json"
MINOR = (".SG", ".DU", ".F", ".BE", ".MU", ".HM", ".HA", ".VI", ".XC", ".XD")   # German/Austrian side listings carry no company data
CALC_MAX_AGE_DAYS = 21     # older weekly figures are not shown
PE_MIN, PE_MAX = 3.0, 150.0
MAX_GAP = 0.25             # our P/E and Yahoo's fund P/E must agree this closely, else the P/E is not shown

# The company moved to a new SEC number; its older earnings are filed under the former one.
FORMER_CIK = {"XOM": 34088, "BLK": 1364742}
# Per-share earnings are only filed per share class, so use net income / today's share count.
NET_INCOME_TICKERS = {"BRK-B", "V"}


def _f(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


# ---------------------------------------------------------------- pure calculations (tests/test_etf.py)
def blend_12m(this_fy: float | None, next_fy: float | None, days_left: float | None) -> float | None:
    """Expected EPS for the next 12 months: the rest of this fiscal year plus the start of the next one."""
    if this_fy is None or next_fy is None or days_left is None:
        return None
    w = min(max(days_left / 365.0, 0.0), 1.0)
    return w * this_fy + (1 - w) * next_fy


def fund_pe(values: dict[str, float], total: float, price0: dict, price: dict, eps: dict) -> tuple[float | None, float]:
    """(P/E, share of the fund covered). `values` = USD value of each holding when price was price0; `price` = price now.
    Blank when too little of the fund is covered, or the holdings as a whole lose money."""
    ok = [t for t in values if all(_f(d.get(t)) is not None for d in (price0, price, eps)) and price0[t] > 0]
    cover = sum(values[t] for t in ok) / total if total else 0.0
    shares = {t: values[t] / price0[t] for t in ok}
    pe = eh.aggregate(shares, price, eps)
    good = pe is not None and cover >= MIN_COVER and PE_MIN <= pe <= PE_MAX
    return (pe if good else None), cover


# Yahoo quotes these prices in pence or cents but gives the market value in the full currency.
FULL_CURRENCY = {"GBp": "GBP", "GBX": "GBP", "ILA": "ILS", "ZAc": "ZAR", "KWF": "KWD"}
STOCKPILES = {"U-UN.TO", "YCA.L"}       # hold uranium itself: no business to measure
FIN = {"Financial Services": "financial", "Real Estate": "real estate"}    # left out, as on the Stocks tab


def company(info: dict, lev: dict | None, cap_fx: float | None, stm: dict | None = None) -> dict:
    """One company's debt, cash flow and quality figures per dollar of its market value, so holdings can be added up.
    SEC filings first; Yahoo where SEC has none (`stm` = src/yahoo_fin.py). y_* = Yahoo's, for the check."""
    from .pipeline import LEVERAGE_SKIP_TICKERS

    cap, lev = _f(info.get("marketCap")), lev or {}
    skip = "finance arm" if info.get("symbol") in LEVERAGE_SKIP_TICKERS else FIN.get(info.get("sector"))
    skip = "stockpile" if info.get("symbol") in STOCKPILES else skip
    out = {"skip": skip, "f_score": _f(lev.get("f_score")), "shares": _f(lev.get("shares_chg_3y"))}
    if not cap or cap <= 0:
        return out
    if info.get("currency") == "USD":
        for k, src in [("nd", "net_debt"), ("ebitda", "ebitda_ttm"), ("fcf", "fcf_ttm"), ("sbc", "sbc_ttm"), ("nopat", "nopat"), ("invested", "invested")]:
            v = _f(lev.get(src))
            out[k] = None if v is None else v / cap
    stm, per = stm or {}, cap * cap_fx if cap_fx else None
    for k, src in [("f_score", "f_score"), ("shares", "shares_chg_3y")]:
        if out[k] is None:
            out[k] = _f(stm.get(src))
    if per:
        for keys in (("fcf",), ("sbc",), ("nopat", "invested")):      # the two halves of ROIC from the same source
            if any(out.get(k) is None for k in keys):
                got = {k: _f(stm.get({"fcf": "fcf_ttm", "sbc": "sbc_ttm"}.get(k, k))) for k in keys}
                if None not in got.values():
                    out.update({k: v / per for k, v in got.items()})
    ni, fpe = _f(info.get("netIncomeToCommon")), _f(info.get("forwardPE"))      # used for the foreign funds only
    out["ey"] = ni / (cap * cap_fx) if ni is not None and cap_fx else None
    out["fwd_ey"] = 1 / fpe if fpe and not 0 < fpe < 1 else None      # under 1: Yahoo mixed up two currencies
    if out["ey"] and out["fwd_ey"] and out["ey"] > 0 and out["fwd_ey"] > max(0.25, 4 * out["ey"]):
        out["fwd_ey"] = None                    # expected earnings not adjusted for a split (some Japanese companies)
    debt, cash, ebitda = (_f(info.get(k)) for k in ("totalDebt", "totalCash", "ebitda"))
    if cap_fx and None not in (debt, cash, ebitda):
        out["y_nd"], out["y_ebitda"] = (debt - cash) / (cap * cap_fx), ebitda / (cap * cap_fx)
        if out.get("nd") is None or out.get("ebitda") is None:
            out["nd"], out["ebitda"] = out["y_nd"], out["y_ebitda"]
    return out


def fund_metrics(values: dict[str, float], total: float, cos: dict[str, dict]) -> dict:
    """The Stocks tab's debt, cash flow and quality columns for a fund, as if it were one company made of its holdings.
    `values` = USD value of each holding now, `total` = the whole fund. Banks, insurers, card companies, real estate and
    car makers with a finance arm are left out, except in a real-estate fund; a fund of banks gets only its share count.
    Each figure needs data for EST_COVER of what remains, and is marked as an estimate below MIN_COVER ("est": % covered)."""
    skipped: dict[str, float] = defaultdict(float)
    for t, v in values.items():
        if cos.get(t, {}).get("skip"):
            skipped[cos[t]["skip"]] += v
    why = max(skipped, key=skipped.get) if skipped else None
    whole = total - sum(skipped.values()) < 0.5 * total          # the fund is mostly what we normally leave out
    if whole:
        skipped = {k: v for k, v in skipped.items() if k != why}
    base = total - sum(skipped.values())
    out = {"left_out": round(sum(skipped.values()) / total * 100, 1) if total else None, "why": why if whole and why != "real estate" else None,
           "est": {}}
    use = {t: v for t, v in values.items() if t in cos and cos[t]["skip"] not in skipped}

    def add(*keys, name=None):
        """[average of each key per dollar held], or None when too little of the fund has all of them."""
        ok = [t for t in use if all(cos[t].get(k) is not None for k in keys)]
        got = sum(use[t] for t in ok) / base
        out["cover_" + keys[-1]] = round(got * 100, 1)
        if got < EST_COVER:
            return [None] * len(keys)
        if round(got, 2) < MIN_COVER:
            out["est"][name or keys[-1]] = round(got * 100)
        return [sum(use[t] * cos[t][k] for t in ok) / (got * base) for k in keys]

    out["shares_chg_3y"], = add("shares", name="shares_chg_3y")
    if out["why"]:
        return out
    out["nd"], out["ebitda"] = add("nd", "ebitda")
    out["y_nd"], out["y_ebitda"] = add("y_nd", "y_ebitda")
    out["est"].pop("y_ebitda", None)
    out["fcf"], = add("fcf")
    # Stock pay: companies without that line in their cash flow statement (Exxon, Samsung) count as zero.
    has = [t for t in use if cos[t].get("fcf") is not None]
    out["cover_sbc"] = round(sum(use[t] for t in has if cos[t].get("sbc") is not None) / base * 100, 1)
    out["fcf_sbc"] = None if out["fcf"] is None else out["fcf"] - sum(use[t] * (cos[t].get("sbc") or 0.0) for t in has) / sum(use[t] for t in has)
    if out["fcf_sbc"] is not None and out["cover_sbc"] < MIN_COVER * 100:
        out["est"]["fcf_sbc"] = round(out["cover_sbc"])
    n, i = add("nopat", "invested", name="roic")
    out["roic"] = n / i * 100 if n is not None and i > 0 else None
    out["f_score"], = add("f_score")
    return out


def yield_pe(values: dict[str, float], total: float, cos: dict[str, dict], key: str) -> tuple[float | None, float]:
    """Fund P/E = 1 / (average earnings per dollar held). Losses count. (P/E, share of the fund covered)."""
    ok = [t for t in values if cos.get(t, {}).get(key) is not None]
    got = sum(values[t] for t in ok)
    y = sum(values[t] * cos[t][key] for t in ok) / got if got else 0
    return (1 / y if got >= EST_COVER * total and 1 / PE_MAX <= y <= 0.5 else None), (got / total if total else 0.0)


METRICS = ("net_debt_ebitda", "fcf_yield", "fcf_yield_sbc", "roic", "f_score", "shares_chg_3y")
EST_CELLS = {"ebitda": ["ev_ebitda", "net_debt_ebitda"], "fcf": ["fcf_yield", "fcf_yield_sbc"], "fcf_sbc": ["fcf_yield_sbc"],
             "roic": ["roic"], "f_score": ["f_score"], "shares_chg_3y": ["shares_chg_3y"]}


def metric_cells(m: dict | None, move: float) -> dict:
    """Weekly figures -> today's cells. `move` = the fund's price now / at the weekly run; debt and earnings do not move."""
    out = dict.fromkeys(["ev_ebitda", "ev_blank", "net_debt_ebitda", "fcf_yield", "fcf_yield_sbc", "roic", "f_score", "shares_chg_3y"])
    out.update(est={}, na={})
    if not m:
        return {**out, "ev_blank": "not verified"}
    for k, cells in EST_CELLS.items():
        if k in (m.get("est") or {}):
            out["est"].update(dict.fromkeys(cells, f"covers {m['est'][k]}% of the companies held" if k != "fcf_sbc" else
                                            f"companies without a stock pay line ({100 - m['est'][k]}% of the fund) count as zero"))
    if m.get("why"):
        text = "n/a for banks" if m["why"] == "financial" else m["why"]
        out["na"] = dict.fromkeys(["net_debt_ebitda", "fcf_yield", "fcf_yield_sbc", "roic", "f_score"], text)
        return {**out, "ev_blank": text, "shares_chg_3y": None if m["shares_chg_3y"] is None else round(m["shares_chg_3y"], 1)}
    rd = lambda v, n=1: None if v is None else round(v, n) + 0.0        # + 0.0: never "-0.0"
    ev = lambda nd, e: (move + nd) / e if nd is not None and e and e > 0 else None
    ours, yahoo = ev(m["nd"], m["ebitda"]), ev(m["y_nd"], m["y_ebitda"])
    if ours is None:
        out["ev_blank"] = "no data" if m["ebitda"] is None else "loss"
        out["na"]["net_debt_ebitda"] = out["ev_blank"]
    elif yahoo and abs(ours / yahoo - 1) > MAX_GAP:
        out["ev_blank"] = out["na"]["net_debt_ebitda"] = "sources disagree"
    else:
        out["ev_ebitda"], nd = rd(ours), m["nd"] / m["ebitda"]
        y_nd = m["y_nd"] / m["y_ebitda"] if yahoo else nd
        out["net_debt_ebitda"] = rd(nd) if abs(nd - y_nd) <= max(1.5, 0.5 * max(abs(nd), abs(y_nd))) else None     # the Stocks tab's test
    out.update({k: rd(None if m[s] is None else m[s] / move * 100) for k, s in [("fcf_yield", "fcf"), ("fcf_yield_sbc", "fcf_sbc")]})
    out.update({k: rd(m[k]) for k in ("roic", "f_score", "shares_chg_3y")})
    return out


def stats(series: pd.Series) -> dict:
    """5-year mean/median (blank under 80% coverage) plus the same over everything we have, with its start date."""
    s = series.dropna()
    if s.empty:
        return {"mean_5y": None, "median_5y": None, "since": None}
    w = trailing.window_stats(series, 5, series.index.max())
    long_enough = series.index.min() <= series.index.max() - pd.DateOffset(years=5) + pd.Timedelta(days=7)
    rd = lambda v: None if v is None else round(v, 1)
    return {"mean_5y": rd(w["mean"]) if long_enough else None, "median_5y": rd(w["median"]) if long_enough else None,
            "mean_all": rd(float(s.mean())), "median_all": rd(float(s.median())), "since": s.index.min().date().isoformat()}


# ---------------------------------------------------------------- weekly: company data
def _merged_facts(ciks: list[int]) -> dict:
    out: dict = {}
    for c in ciks:
        r = edgar._get(edgar.FACTS_URL.format(cik=c))
        if r.status_code == 404:
            continue
        for tax, concepts in r.json().get("facts", {}).items():
            for name, body in concepts.items():
                units = out.setdefault(tax, {}).setdefault(name, {"units": {}})["units"]
                for u, rows in body.get("units", {}).items():
                    units.setdefault(u, []).extend(rows)
    return {"facts": out}


def reported_quarters(rows: list, quarter_ends: list, ref_ttm: float | None) -> list[tuple[pd.Timestamp, float]]:
    """Yahoo's list of reported EPS [(announced, EPS)] -> [(quarter end, EPS)]. This is the adjusted EPS analysts forecast, so
    it belongs with today's expected EPS; SEC (GAAP) EPS is usually lower and made past forward P/Es look too high.
    Empty when it does not fit the company's own per-share figures (some foreign listings) or has holes."""
    out: dict = {}
    for day, eps in rows:
        day = pd.Timestamp(day)
        ends = [e for e in quarter_ends if 5 <= (day - e).days <= 100]
        out[max(ends) if ends else day - pd.Timedelta(days=35)] = float(eps)
    q = sorted(out.items())
    last4 = sum(v for _, v in q[-4:])
    if len(q) < 8 or (ref_ttm and ref_ttm > 0 and not 0.4 <= last4 / ref_ttm <= 2.5):
        return []
    # Use only the unbroken run up to today: a hole would silently pull in a later quarter.
    k = len(q) - 1
    while k and (q[k][0] - q[k - 1][0]).days <= 135:
        k -= 1
    return q[k:]


def _yahoo_reported(y: str) -> list:
    import yfinance as yf

    for attempt in range(3):
        try:
            d = yf.Ticker(y).get_earnings_dates(limit=60)["Reported EPS"].dropna()
            return [(i.date().isoformat(), float(v)) for i, v in d.items()]
        except TypeError:                       # no list for this company
            return []
        except Exception:
            time.sleep(2 * (attempt + 1))
    return []


def _ttm(y: str, cik: int, px: pd.DataFrame, info: dict, weeks: pd.DatetimeIndex, ratios: dict, fx,
         ntm: float | None = None, lev: dict | None = None, reported: list = ()) -> tuple[pd.Series, pd.Series] | None:
    """(last-four-quarters EPS using only what had been filed by then, EPS reported for the four quarters after each week),
    in USD per listed share. The second uses adjusted EPS where Yahoo has it, and fills quarters not reported yet from `ntm`, today's expected EPS, as the Stocks tab does.
    Also puts the company's balance-sheet figures in lev[y]."""
    raw = _merged_facts([cik] + ([FORMER_CIK[y]] if y in FORMER_CIK else []))
    if lev is not None:
        lev[y] = leverage.compute(raw)
    if y in NET_INCOME_TICKERS:
        cap, p = _f(info.get("marketCap")), _f(info.get("regularMarketPrice"))
        rows = raw["facts"].get("us-gaap", {}).get("NetIncomeLoss", {}).get("units", {}).get("USD", [])
        if not cap or not p or not rows:
            return None
        n = cap / p
        facts = [{**r, "val": r["val"] / n} for r in rows if r.get("start") and r.get("end")]
        raw = {"facts": {"us-gaap": {"EarningsPerShareDiluted": {"units": {"USD/shares": facts}}}}}
        splits = pd.Series(dtype=float)
    else:
        splits = prices.splits(px)
    e = edgar._extract(raw)
    if not e["facts"]:
        return None
    ratio, rate = 1.0, None
    if e["foreign"]:
        if y not in ratios:
            return None
        ratio = ratios[y]
    if e["currency"] != "USD":
        rate = fx(e["currency"])
        if rate is None:
            return None
    per = trailing.adjust_for_splits(e["facts"], splits, None if e["foreign"] else px["Close"])
    quarters = trailing.build_quarters(per)
    s = trailing.ttm_series(weeks, quarters, trailing.build_annuals(per))["ttm_eps"] * ratio
    if rate is not None:
        s = s * rate.reindex(weeks, method="ffill")
    gaap = [] if e["foreign"] or rate is not None else forward.quarters_from_edgar(quarters)
    ref = _f(info.get("trailingEps")) if info.get("financialCurrency") == info.get("currency") else _f(s.iloc[-1])
    later = reported_quarters(reported, [d for d, _ in gaap], ref) or gaap
    if later and gaap and later is not gaap:        # before Yahoo's list starts
        later = [x for x in gaap if x[0] < later[0][0] - pd.Timedelta(days=45)] + later
    return s, forward.forward_series(pd.Series(1.0, index=weeks), later, ntm)["fwd_eps"]


def _expected(y: str) -> dict:
    """Yahoo info plus expected EPS: this fiscal year and the next 12 months."""
    import yfinance as yf

    from .pipeline import _info

    info = _info(y)
    out = {"info": info, "fy1": None, "ntm": None, "why": None if info else "no Yahoo info"}
    if info.get("financialCurrency", "USD") == "USD":
        try:
            est = yf.Ticker(y).earnings_estimate["avg"]
            fy1, fy2 = _f(est.get("0y")), _f(est.get("+1y"))
            end = _f(info.get("nextFiscalYearEnd"))
            left = (end - datetime.now(timezone.utc).timestamp()) / 86400 if end else None
            out["fy1"], out["ntm"] = fy1, blend_12m(fy1, fy2, left)
            if out["ntm"] is None:
                out["why"] = "incomplete estimates"
        except Exception as e:
            out["why"] = type(e).__name__
    if out["ntm"] is None:                      # next fiscal year's consensus, on the listed share's price basis
        p, pe = _f(info.get("regularMarketPrice")), _f(info.get("forwardPE"))
        out["ntm"] = p / pe if p and pe else None
    return out


# ---------------------------------------------------------------- weekly: funds
def refresh(funds=CALC_FUNDS, log=print) -> dict:
    from .pipeline import _fill_roic

    cik_map = edgar.ticker_to_cik()
    names = eh.name_map(json.loads(edgar.TICKER_MAP_CACHE.read_text(encoding="utf-8")))
    ids, ratios = eh.series_ids(), trailing.load_adr_ratios()
    snaps: dict[str, list] = {}
    for t in funds:
        try:
            cik, series = ids[HOLDINGS_FROM.get(t, t)]
            reps = {}
            for acc in eh.filings(series):          # newest first: an amendment replaces the original
                d, hs = eh.load(cik, acc)
                if d in reps or not hs:
                    continue
                vals: dict[str, float] = defaultdict(float)
                for h in sorted(hs, key=lambda h: -h.value)[:TOP_N]:
                    vals[eh.match(h, names, cik_map) or "?" + h.name] += h.value
                reps[d] = (dict(vals), sum(h.value for h in hs))
            snaps[t] = sorted(reps.items())
            log(f"[etf] {t}: {len(reps)} holdings reports")
        except Exception as e:
            log(f"[etf] {t}: holdings failed: {type(e).__name__}: {e}")
    need = sorted({y for s in snaps.values() for _, (v, _t) in s for y in v if not y.startswith("?") and y in cik_map})
    log(f"[etf] {len(need)} companies")

    fx_cache: dict = {}

    def fx(cur):
        if cur not in fx_cache:
            try:
                fx_cache[cur] = prices.fx_to_usd(cur)
            except Exception:
                fx_cache[cur] = None
        return fx_cache[cur]

    weeks = pd.date_range("2019-09-30", pd.Timestamp.now().normalize(), freq="W-FRI")
    px: dict[str, pd.Series] = {}
    frames: dict[str, pd.DataFrame] = {}

    def get_px(y):
        try:
            return y, prices._download(y, "2015-12-01")
        except Exception as e:
            log(f"[etf] price {y}: {type(e).__name__}")
            return y, prices.empty()

    with ThreadPoolExecutor(4) as ex:
        frames = dict(ex.map(get_px, need + funds))
        # Expected earnings are only needed for what the funds hold now.
        held = sorted({y for s in snaps.values() if s for y in s[-1][1][0] if y in set(need)} | (NET_INCOME_TICKERS & set(need)))
        exp = dict(zip(held, ex.map(_expected, held)))
        reported = dict(zip(need, ex.map(_yahoo_reported, need)))
    log(f"[etf] adjusted EPS history from Yahoo: {sum(len(v) >= 8 for v in reported.values())} of {len(need)}")
    failed = [y for y in held if exp[y]["ntm"] is None or exp[y]["why"]]
    log(f"[etf] expected earnings: {len(held) - len(failed)} of {len(held)}; retrying the rest slowly")
    for y in failed:                                # Yahoo limits bursts of requests: once more, one at a time
        time.sleep(1)
        exp[y] = _expected(y)
    left = [f"{y} ({exp[y]['why'] or 'no estimate'})" for y in held if exp[y]["ntm"] is None]
    log(f"[etf] using next fiscal year's estimate instead of the 12-month one: {sum(bool(exp[y]['why']) for y in held)}")
    log(f"[etf] still without expected earnings: {len(left)}: {', '.join(left[:60])}")
    for y in [y for y in need if frames[y].empty]:
        time.sleep(1)
        frames[y] = get_px(y)[1]
    log(f"[etf] no prices: {', '.join(y for y in need if frames[y].empty) or 'none'}")
    px = {y: d["Close"].dropna() for y, d in frames.items() if not d.empty}
    today = max(s.index.max() for t, s in px.items() if t in funds)
    weeks = weeks[weeks < today].append(pd.DatetimeIndex([today]))
    ttm: dict[str, pd.Series] = {}
    later: dict[str, pd.Series] = {}
    lev: dict[str, dict] = {}
    for y in need:
        if y not in px:
            continue
        try:
            s = _ttm(y, cik_map[y], frames[y], exp.get(y, {}).get("info") or {}, weeks, ratios, fx, exp.get(y, {}).get("ntm"), lev, reported.get(y) or ())
            if s is not None:
                later[y] = s[1]
                ttm[y] = s[0].ffill(limit=EPS_CARRY_WEEKS)      # bridge short gaps in a company's filings, never long ones
        except Exception as e:
            log(f"[etf] earnings {y}: {type(e).__name__}: {e}")

    with ThreadPoolExecutor(4) as ex:            # operating income from Yahoo where the SEC data has none, as on the Stocks tab
        lev.update(ex.map(lambda y: (y, _fill_roic(y, lev[y])), [y for y in held if y in lev and (exp[y]["info"] or {}).get("sector") not in FIN]))
    stm = _statements([y for y in held if exp[y]["info"]], lev)
    cos = {y: company(exp[y]["info"], lev.get(y), _cap_rate(exp[y]["info"], fx), stm.get(y)) for y in held if exp[y]["info"]}
    calc = {"ref_date": today.date().isoformat(), "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "funds": {}}
    SERIES_DIR.mkdir(parents=True, exist_ok=True)
    for t, reps in snaps.items():
        if not reps or t not in px:
            continue
        pes, fwds, cov = [], [], 0.0
        for w in weeks:
            prior = [r for r in reps if pd.Timestamp(r[0]) <= w]
            if not prior:
                pes.append(None)
                fwds.append(None)
                continue
            d, (vals, tot) = prior[-1]
            at = lambda when: {y: px[y].asof(when) for y in vals if y in px}
            p0, p1 = at(pd.Timestamp(d)), at(w)
            pe, cov = fund_pe(vals, tot, p0, p1, {y: ttm[y].loc[w] for y in vals if y in ttm})
            pes.append(pe)
            fwds.append(fund_pe(vals, tot, p0, p1, {y: later[y].loc[w] for y in vals if y in later})[0])
        s, fs = (pd.Series(x, index=weeks, dtype=float) for x in (pes, fwds))
        d, (vals, tot) = reps[-1]
        p0, p1 = ({y: px[y].asof(x) for y in vals if y in px} for x in (pd.Timestamp(d), today))
        fwd, fcov = fund_pe(vals, tot, p0, p1, {y: exp[y]["ntm"] for y in vals if y in exp})
        fy1, _ = fund_pe(vals, tot, p0, p1, {y: exp[y]["fy1"] for y in vals if y in exp})
        now = {y: v * (p1[y] / p0[y] if _f(p0.get(y)) and _f(p1.get(y)) else 1) for y, v in vals.items()}
        metrics = fund_metrics(now, sum(now.values()) + tot - sum(vals.values()), cos)
        miss = sorted(((v / tot, y) for y, v in vals.items() if y not in ttm or pd.isna(ttm[y].iloc[-1])), reverse=True)
        rd = lambda v, n=2: None if v is None or pd.isna(v) else round(float(v), n)
        calc["funds"][t] = {"ref_price": rd(px[t].asof(today), 4), "trailing_pe": rd(s.iloc[-1]), "forward_pe": rd(fwd),
                            "forward_fy1_check": rd(fy1), "coverage": rd(cov * 100, 1), "forward_coverage": rd(fcov * 100, 1),
                            "holdings_date": d, "reports": len(reps), **stats(s),
                            "fwd": stats(fs), "metrics": {k: rd(v, 5) if isinstance(v, float) else v for k, v in metrics.items()},
                            "missing": [[y, round(v * 100, 1)] for v, y in miss[:6]],
                            "missing_forward": [[y, round(v / tot * 100, 1)] for y, v in sorted(vals.items(), key=lambda x: -x[1])
                                                if _f(exp.get(y, {}).get("ntm")) is None][:6]}
        doc = {"dates": [w.date().isoformat() for w in weeks], "trailing": [rd(v, 1) for v in s], "forward": [rd(v, 1) for v in fs]}
        if t != "SPY":                          # SPY's P/E comes from multpl.com and FactSet, so it has no chart here
            (SERIES_DIR / f"{t}.json").write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
        log(f"[etf] {t}: {calc['funds'][t]}")
    return calc


def _cap_rate(info: dict, fx) -> float | None:
    from .pipeline import _cap_fx

    return _cap_fx({**info, "currency": FULL_CURRENCY.get(info.get("currency"), info.get("currency"))}, fx)


def _statements(ys: list[str], lev: dict[str, dict]) -> dict[str, dict]:
    """Yahoo's cash flow and quality figures for the companies whose SEC data lacks any of them."""
    need = [y for y in ys if any((lev.get(y) or {}).get(k) is None for k in ("fcf_ttm", "sbc_ttm", "nopat", "invested", "f_score", "shares_chg_3y"))]
    with ThreadPoolExecutor(4) as ex:
        return dict(ex.map(lambda y: (y, yahoo_fin.figures(yahoo_fin.fetch(y))), need))


def _symbols(hs: list, names: dict, cik_map: dict) -> dict[str, str]:
    """Holding name -> Yahoo symbol. US-listed companies by the SEC's list, others by ISIN (looked up once, then kept on file)."""
    import yfinance as yf

    known = json.loads(SYMBOLS.read_text(encoding="utf-8")) if SYMBOLS.exists() else {}
    out = {}
    for h in hs:
        us = (h.isin or "").startswith("US")
        y = eh.match(h, names, cik_map) if us else known.get(h.isin)
        if not y and h.isin and h.isin not in known:
            for n in (8, 1):                    # Yahoo sometimes answers with nothing the first time
                try:
                    got = [q.get("symbol") for q in yf.Search(h.isin, max_results=n, news_count=0).quotes]
                except Exception:
                    got = []
                y = next((g for g in got if g and not g.endswith(MINOR)), None)
                time.sleep(0.4)
                if y:
                    known[h.isin] = y
                    break
        if y:
            out[h.name] = y
    SYMBOLS.write_text(json.dumps(known, indent=0, sort_keys=True), encoding="utf-8")
    return out


def refresh_foreign(funds: dict = FOREIGN_FUNDS, log=print) -> dict:
    """Today's P/E, forward P/E, EV/EBITDA and debt for funds of foreign companies, from Yahoo's data on each holding."""
    from .pipeline import _info

    cik_map, ids, out = edgar.ticker_to_cik(), eh.series_ids(), {}
    names = eh.name_map(json.loads(edgar.TICKER_MAP_CACHE.read_text(encoding="utf-8")))
    fx_cache: dict = {}

    def fx(cur):
        if cur not in fx_cache:
            try:
                fx_cache[cur] = None if cur == "USD" else prices.fx_to_usd(cur)
            except Exception:
                fx_cache[cur] = None
        return fx_cache[cur]

    infos: dict = {}
    stm: dict = {}
    start = (pd.Timestamp.now() - pd.Timedelta(days=270)).date().isoformat()
    for t, full_name in funds.items():
        try:
            cik, accs = (ids[t][0], eh.filings(ids[t][1])) if t in ids else eh.find_by_name(full_name)
            d, hs = eh.load(cik, accs[0])
            tot, hs = sum(h.value for h in hs), sorted(hs, key=lambda h: -h.value)[:FOREIGN_TOP]
            sym = _symbols(hs, names, cik_map)
            now: dict[str, float] = defaultdict(float)
            new = sorted({y for y in sym.values() if y not in infos})
            with ThreadPoolExecutor(2) as ex:                   # Yahoo refuses company data asked for any faster
                got = dict(ex.map(lambda y: (y, _info(y) or {}, time.sleep(0.3))[:2], new))
            for y in [y for y in new if not got[y]]:
                time.sleep(1)
                got[y] = _info(y) or {}

            def close(y):
                try:
                    return y, prices._download(y, start)["Close"].dropna()
                except Exception:
                    return y, pd.Series(dtype=float)

            with ThreadPoolExecutor(4) as ex:
                closes = dict(ex.map(close, [y for y in new if got[y]]))
            infos.update({y: (got[y], closes.get(y, pd.Series(dtype=float))) for y in new})
            for h in hs:
                y, move = sym.get(h.name), None
                if y:
                    info, px = infos[y]
                    if len(px) and info.get("currency"):
                        cur = FULL_CURRENCY.get(info["currency"], info["currency"])
                        rate = fx(cur)
                        at = lambda w: _f(px.asof(w)) and px.asof(w) * (1 if rate is None else rate.asof(w))
                        a, b = _f(at(pd.Timestamp(d))), _f(at(px.index[-1]))
                        move = b / a if a and b and 0.2 < b / a < 5 else None
                now[y or "?" + h.name] += h.value * (move or 1)
            total = sum(now.values()) + tot - sum(h.value for h in hs)
            lev = {}
            for y in now:
                if y in cik_map and infos.get(y, ({},))[0].get("financialCurrency") == "USD":
                    lev[y] = leverage.compute(_merged_facts([cik_map[y]]))
            stm.update(_statements([y for y in now if y in infos and infos[y][0] and y not in stm], lev))
            cos = {y: company(infos[y][0], lev.get(y), _cap_rate(infos[y][0], fx), stm.get(y)) for y in now if y in infos and infos[y][0]}
            pe, cov = yield_pe(now, total, cos, "ey")
            fwd, fcov = yield_pe(now, total, cos, "fwd_ey")
            fwd = fwd if pe else None               # nothing to check it against (URNM: a uranium stockpile and young miners)
            ref = prices._download(t, start)["Close"].dropna()
            rd = lambda v, n=2: None if v is None or pd.isna(v) else round(float(v), n)
            m = fund_metrics(now, total, cos)
            out[t] = {"foreign": True, "ref_price": rd(ref.iloc[-1], 4), "trailing_pe": rd(pe), "forward_pe": rd(fwd), "coverage": rd(cov * 100, 1),
                      "forward_coverage": rd(fcov * 100, 1), "holdings_date": d, "since": None,
                      "metrics": {k: rd(v, 5) if isinstance(v, float) else v for k, v in m.items()},
                      "missing": [[y, round(v / total * 100, 1)] for y, v in sorted(now.items(), key=lambda x: -x[1]) if cos.get(y, {}).get("ey") is None][:8]}
            log(f"[etf] {t}: {out[t]}")
        except Exception as e:
            log(f"[etf] {t}: not worked out: {type(e).__name__}: {e}")
    return out


def new_funds() -> list[str]:
    """ETFs added to the watchlist since the lists above were written, from the latest table."""
    f = ROOT / "docs" / "data" / "etfs.json"
    seen = [r["ticker"] for r in json.loads(f.read_text(encoding="utf-8"))["rows"]] if f.exists() else []
    return [t for t in seen if t not in CALC_FUNDS and t not in FOREIGN_FUNDS]


def main() -> int:
    calc = refresh(CALC_FUNDS + new_funds())
    if len(calc["funds"]) < 0.8 * len(CALC_FUNDS):
        print(f"[etf] only {len(calc['funds'])} funds worked: keeping last week's figures")
        return 1
    calc["funds"].update(refresh_foreign())
    CALC_FILE.write_text(json.dumps(calc, indent=1), encoding="utf-8")
    return 0


# ---------------------------------------------------------------- daily
def is_etf(r: dict) -> bool:
    return r.get("trailing_eps_src") == "Yahoo fund" or str(r.get("note") or "").startswith("ETF:")


MA20 = ("ma20_pct", "ma20_peak_pct", "ma20_peak_date", "ma20_since", "ma20_blank")
PE_STATS = [f"{a}_{y}_{b}" for a in ("tr", "fwd") for y in ("5y", "10y") for b in ("mean", "median")]


def daily_rows(rows: list[dict], calc: dict, bench: dict | None, day: str) -> list[dict]:
    """One dict per ETF for the page. `rows` = the day's table (src/pipeline.py)."""
    age = (pd.Timestamp(day) - pd.Timestamp(calc["ref_date"])).days if calc.get("ref_date") else None
    fresh = age is not None and age <= CALC_MAX_AGE_DAYS
    out = []
    for r in rows:
        if not is_etf(r):
            continue
        t = r["ticker"]
        o = {k: r.get(k) for k in ("ticker", "name", "section", "price", "price_basis")}
        o.update({k: r.get(k) for k in MA20})
        o.update(dict.fromkeys(["trailing_pe", "forward_pe", *PE_STATS, "since", "source", "as_of", "holdings_date", "coverage"]))
        o.update(has_series=False, yahoo_pe=r.get("trailing_pe"))
        c = (calc.get("funds") or {}).get(t)
        move = r["price"] / c["ref_price"] if c and fresh and r.get("price") and c.get("ref_price") else None
        ok = move is not None and 0.5 < move < 2         # outside: the fund split since the weekly run, wait for the next one
        if ok:
            o.update(metric_cells(c.get("metrics"), move), as_of=calc["ref_date"], holdings_date=c["holdings_date"],
                     left_out=(c.get("metrics") or {}).get("left_out"))
        else:
            o.update(metric_cells(None, 1), ev_blank="out of date" if c else "not verified")
        if t == "SPY" and bench:
            o.update({k: bench.get(k) for k in PE_STATS}, source="spy", trailing_pe=bench.get("trailing_pe"),
                     forward_pe=bench.get("forward_pe"), pe_as_of=bench.get("multpl_date"), forward_as_of=bench.get("factset_date"))
            if ok and o["fwd_5y_median"] is None:        # FactSet gives averages only; our average agrees with theirs
                o["fwd_5y_median"] = (c.get("fwd") or {}).get("median_5y")
        elif ok:
            up = lambda v: None if v is None else round(v * move, 1)
            f = c.get("fwd") or {}
            o.update(source="foreign" if c.get("foreign") else "calc", trailing_pe=up(c["trailing_pe"]), forward_pe=up(c["forward_pe"]), tr_5y_mean=c.get("mean_5y"),
                     tr_5y_median=c.get("median_5y"), fwd_5y_mean=f.get("mean_5y"), fwd_5y_median=f.get("median_5y"),
                     since=c.get("since"), coverage=c["coverage"], has_series=c.get("since") is not None, calc_pe=up(c["trailing_pe"]))
            if c.get("since"):                   # the page marks 5-year figures that rest on less
                o["hist_years"] = round((pd.Timestamp(day) - pd.Timestamp(c["since"])).days / 365.25, 1)
            ours, yahoo = o["trailing_pe"], o["yahoo_pe"]
            if ours and yahoo and abs(ours / yahoo - 1) > MAX_GAP:
                # Usually a few holdings with very large losses: we count them, Yahoo does not. Shown, but marked.
                o["est"]["trailing_pe"] = f"Yahoo says {yahoo:g}" + ("" if t == "VXUS" else ", which leaves out companies that lose money")
            for k, cov in [("trailing_pe", c["coverage"]), ("forward_pe", c.get("forward_coverage"))]:
                if o[k] and cov is not None and cov < MIN_COVER * 100:
                    o["est"][k] = "; ".join(filter(None, [f"covers {cov:.0f}% of the fund", o["est"].get(k)]))
            for k, cov in [("trailing_pe", c["coverage"]), ("forward_pe", c.get("forward_coverage"))]:
                if o[k] is None and cov is not None and cov >= EST_COVER * 100:
                    o["na"][k] = "almost no profit"
            if not c.get("since"):
                o["na"].update(dict.fromkeys([f"{a}_5y_{b}" for a in ("tr", "fwd") for b in ("mean", "median")], "no history"))
        else:
            o["source"] = "stale" if c else "unverified"
            why = "out of date" if c else "not worked out yet"
            o["ev_blank"], o["na"] = why, {k: why for k, v in o.items() if v is None and (k in PE_STATS or k in METRICS or k.endswith("_pe"))}
        if o.get("ma20_blank"):
            o["na"]["ma20_peak_pct"] = o["ma20_blank"]
        out.append(o)
    return out


def daily(rows: list[dict], asof: datetime, forced: bool = False, log=print) -> None:
    day = asof.date().isoformat()
    calc = json.loads(CALC_FILE.read_text(encoding="utf-8")) if CALC_FILE.exists() else {}
    bf = ROOT / "docs" / "data" / "benchmark.json"
    bench = json.loads(bf.read_text(encoding="utf-8")).get("row") if bf.exists() else None
    etfs = daily_rows(rows, calc, bench, day)
    OUT.write_text(json.dumps({"date": day, "rows": etfs}, separators=(",", ":")), encoding="utf-8")
    log(f"[etf] {len(etfs)} funds, {sum(e['forward_pe'] is not None for e in etfs)} with a forward P/E")
    if forced:                                       # test runs must not enter the saved history
        return
    head = "date,ticker,price,trailing_pe,forward_pe"
    lines = HISTORY.read_text(encoding="utf-8").splitlines()[1:] if HISTORY.exists() else []
    lines = [x for x in lines if not x.startswith(day + ",")]
    s = lambda v: "" if v is None else str(v)
    lines += [f"{day},{e['ticker']},{s(e['price'])},{s(e['trailing_pe'])},{s(e['forward_pe'])}"
              for e in etfs if e["trailing_pe"] is not None or e["forward_pe"] is not None]
    HISTORY.write_text("\n".join([head] + lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
