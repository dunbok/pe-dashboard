"""ETF section of the dashboard: each fund's P/E now, forward P/E, and its own past P/E.

Weekly (python -m src.etf, .github/workflows/etf-weekly.yml): work out P/E from what each fund holds
  holdings       the fund's quarterly SEC N-PORT filings (src/etf_holdings.py), back to late 2019
  trailing P/E   value of the holdings / their last-four-quarters GAAP earnings (SEC), week by week
  forward P/E    value of the holdings / expected earnings for the next 12 months (Yahoo consensus, this and next
                 fiscal year blended by date). There is no free history of it, so daily values are saved from now on.
  -> data/etf_calc.json and docs/data/series/{FUND}.json (chart)
Daily (called by src/run.py): move the weekly figures with the fund's price since then; earnings only change weekly.
  -> docs/data/etfs.json and data/etf_pe_history.csv

SPY keeps its existing sources (multpl.com and FactSet, src/benchmark.py). Funds that mostly hold foreign companies
have no usable earnings data, and Yahoo's figure for them could not be confirmed, so their P/E stays blank.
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

from . import edgar, etf_holdings as eh, forward, leverage, prices, trailing
from .config import DATA, ROOT

CALC_FILE = DATA / "etf_calc.json"
HISTORY = DATA / "etf_pe_history.csv"
OUT = ROOT / "docs" / "data" / "etfs.json"
SERIES_DIR = ROOT / "docs" / "data" / "series"

CALC_FUNDS = ["SPY", "QQQ", "VTI", "XLK", "XLC", "XLI", "XLE", "XLU", "XLF", "XLRE", "XLY", "XLP", "XLV", "XLB", "SMH", "IGV"]
HOLDINGS_FROM = {"SPY": "IVV"}  # SPY files no holdings reports of this kind; IVV holds the same S&P 500 index
TOP_N = 500                # largest holdings used per report (VTI holds ~3,500; the top 500 are most of its value)
EPS_CARRY_WEEKS = 26
MIN_COVER = 0.80           # share of the fund's value that must have earnings data, else that week is blank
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


FIN = {"Financial Services": "financial", "Real Estate": "real estate"}    # left out, as on the Stocks tab


def company(info: dict, lev: dict | None, cap_fx: float | None) -> dict:
    """One company's debt, cash flow and quality figures per dollar of its market value, so holdings can be added up.
    SEC filings first; Yahoo for net debt and EBITDA where SEC has none (foreign companies). y_* = Yahoo's, for the check."""
    cap, lev = _f(info.get("marketCap")), lev or {}
    out = {"skip": FIN.get(info.get("sector")), "f_score": _f(lev.get("f_score")), "shares": _f(lev.get("shares_chg_3y"))}
    if not cap or cap <= 0:
        return out
    if info.get("currency") == "USD":
        for k, src in [("nd", "net_debt"), ("ebitda", "ebitda_ttm"), ("fcf", "fcf_ttm"), ("sbc", "sbc_ttm"), ("nopat", "nopat"), ("invested", "invested")]:
            v = _f(lev.get(src))
            out[k] = None if v is None else v / cap
    debt, cash, ebitda = (_f(info.get(k)) for k in ("totalDebt", "totalCash", "ebitda"))
    if cap_fx and None not in (debt, cash, ebitda):
        out["y_nd"], out["y_ebitda"] = (debt - cash) / (cap * cap_fx), ebitda / (cap * cap_fx)
        if out.get("nd") is None or out.get("ebitda") is None:
            out["nd"], out["ebitda"] = out["y_nd"], out["y_ebitda"]
    return out


def fund_metrics(values: dict[str, float], total: float, cos: dict[str, dict]) -> dict:
    """The Stocks tab's debt, cash flow and quality columns for a fund, as if it were one company made of its holdings.
    `values` = USD value of each holding now, `total` = the whole fund. Banks, insurers, card companies and real estate are
    left out; each figure needs data for MIN_COVER of what remains, else it is blank."""
    skipped: dict[str, float] = defaultdict(float)
    for t, v in values.items():
        if cos.get(t, {}).get("skip"):
            skipped[cos[t]["skip"]] += v
    base = total - sum(skipped.values())
    out = {"left_out": round(sum(skipped.values()) / total * 100, 1) if total else None, "why": None}
    if base < 0.5 * total:
        return {**out, "why": max(skipped, key=skipped.get)}
    use = {t: v for t, v in values.items() if t in cos and not cos[t]["skip"]}

    def add(*keys):
        """[average of each key per dollar held], or None when too little of the fund has all of them."""
        ok = [t for t in use if all(cos[t].get(k) is not None for k in keys)]
        got = sum(use[t] for t in ok)
        out["cover_" + keys[-1]] = round(got / base * 100, 1)
        return [sum(use[t] * cos[t][k] for t in ok) / got for k in keys] if got >= MIN_COVER * base else [None] * len(keys)

    out["nd"], out["ebitda"] = add("nd", "ebitda")
    out["y_nd"], out["y_ebitda"] = add("y_nd", "y_ebitda")
    out["fcf"], = add("fcf")
    f, s = add("fcf", "sbc")
    out["fcf_sbc"] = None if f is None else f - s
    n, i = add("nopat", "invested")
    out["roic"] = n / i * 100 if n is not None and i > 0 else None
    out["f_score"], = add("f_score")
    out["shares_chg_3y"], = add("shares")
    return out


def metric_cells(m: dict | None, move: float) -> dict:
    """Weekly figures -> today's cells. `move` = the fund's price now / at the weekly run; debt and earnings do not move."""
    out = dict.fromkeys(["ev_ebitda", "ev_blank", "net_debt_ebitda", "fcf_yield", "fcf_yield_sbc", "roic", "f_score", "shares_chg_3y"])
    if not m:
        return {**out, "ev_blank": "not verified"}
    if m.get("why"):
        return {**out, "ev_blank": m["why"]}
    rd = lambda v, n=1: None if v is None else round(v, n)
    ev = lambda nd, e: (move + nd) / e if nd is not None and e and e > 0 else None
    ours, yahoo = ev(m["nd"], m["ebitda"]), ev(m["y_nd"], m["y_ebitda"])
    if ours is None:
        out["ev_blank"] = "no data"
    elif yahoo and abs(ours / yahoo - 1) > MAX_GAP:
        out["ev_blank"] = "sources disagree"
    else:
        out.update(ev_ebitda=rd(ours), net_debt_ebitda=rd(m["nd"] / m["ebitda"]))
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


def _ttm(y: str, cik: int, px: pd.DataFrame, info: dict, weeks: pd.DatetimeIndex, ratios: dict, fx,
         ntm: float | None = None, lev: dict | None = None) -> tuple[pd.Series, pd.Series] | None:
    """(last-four-quarters EPS using only what had been filed by then, EPS reported for the four quarters after each week),
    in USD per listed share. The second fills quarters not reported yet from `ntm`, today's expected EPS, as the Stocks tab does.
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
    if e["foreign"] or rate is not None:            # quarterly figures are not filed in the same form
        return s, pd.Series(float("nan"), index=weeks)
    return s, forward.forward_series(pd.Series(1.0, index=weeks), forward.quarters_from_edgar(quarters), ntm)["fwd_eps"]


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
    from .pipeline import _cap_fx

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
            s = _ttm(y, cik_map[y], frames[y], exp.get(y, {}).get("info") or {}, weeks, ratios, fx, exp.get(y, {}).get("ntm"), lev)
            if s is not None:
                later[y] = s[1]
                ttm[y] = s[0].ffill(limit=EPS_CARRY_WEEKS)      # bridge short gaps in a company's filings, never long ones
        except Exception as e:
            log(f"[etf] earnings {y}: {type(e).__name__}: {e}")

    cos = {y: company(exp[y]["info"], lev.get(y), _cap_fx(exp[y]["info"], fx)) for y in held if exp[y]["info"]}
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


def main() -> int:
    calc = refresh()
    old = json.loads(CALC_FILE.read_text(encoding="utf-8"))["funds"] if CALC_FILE.exists() else {}
    if len(calc["funds"]) < 0.8 * max(len(old), len(CALC_FUNDS)):
        print(f"[etf] only {len(calc['funds'])} funds worked: keeping last week's figures")
        return 1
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
        elif ok:
            up = lambda v: None if v is None else round(v * move, 1)
            f = c.get("fwd") or {}
            o.update(source="calc", trailing_pe=up(c["trailing_pe"]), forward_pe=up(c["forward_pe"]), tr_5y_mean=c.get("mean_5y"),
                     tr_5y_median=c.get("median_5y"), fwd_5y_mean=f.get("mean_5y"), fwd_5y_median=f.get("median_5y"),
                     since=c.get("since"), coverage=c["coverage"], has_series=c.get("since") is not None, calc_pe=up(c["trailing_pe"]))
            ours, yahoo = o["trailing_pe"], o["yahoo_pe"]
            if ours and yahoo and abs(ours / yahoo - 1) > MAX_GAP:
                # Usually a few very large one-off losses among the holdings. Neither figure can be trusted alone.
                o.update(dict.fromkeys(["trailing_pe", *PE_STATS]), source="disagree", has_series=False)
        else:
            o["source"] = "stale" if c else "unverified"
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
