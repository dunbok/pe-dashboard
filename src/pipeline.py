"""Step 4: assemble the daily table.

Two phases so the slow work happens before 9:45 ET:
  prepare()   - EDGAR, price history, Alpha Vantage budget, Yahoo info, P/E histories
  finalize()  - needs the 9:45 prices: current P/Es, comparison column, outputs

Rule everywhere: no data -> None (blank cell). Never zeros, never guesses.
"""
from __future__ import annotations

import json
import math
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from . import alphavantage as av_mod, edgar, leverage, ma20, prices, watchlist
from .config import DATA, ROOT
from .forward import forward_pe
from .trailing import adjust_for_splits, build_quarters, load_adr_ratios, trailing_pe

NY = ZoneInfo("America/New_York")
DOCS = ROOT / "docs"
DAILY_DIR = DATA / "daily"
FWD_HISTORY_FILE = DATA / "fwd_pe_history.csv"
SERIES_YEARS = 10

COLUMNS = [
    "ticker", "tv_symbol", "name", "section", "price", "price_basis",
    "trailing_pe", "trailing_eps_src", "forward_pe",
    "tr_5y_mean", "tr_5y_median", "tr_10y_mean", "tr_10y_median",
    "fwd_5y_mean", "fwd_5y_median", "fwd_10y_mean", "fwd_10y_median",
    "fwd_vs_5y_median_pct", "fwd_hist_src",
    "ma20_pct", "ma20_peak_pct", "ma20_peak_date", "ma20_since", "ma20_blank",
    "ev_ebitda", "ev_src", "ev_blank", "ev_note",
    "net_debt_ebitda", "shares_chg_3y", "fcf_yield", "fcf_yield_sbc", "roic", "f_score", "lev_src", "lev_note", "note",
    "hist_years",
]
# net debt / EBITDA is meaningless for banks, insurers and REITs
LEVERAGE_SKIP_SECTORS = {"Financial Services", "Real Estate"}
# captive-finance parents: SEC debt tags miss the finance arm's debt, so net debt / EBITDA looks like net cash
LEVERAGE_SKIP_TICKERS = {"GM", "F"}
EV_DISAGREE = 0.25      # SEC and Yahoo EV/EBITDA further apart than this: show the higher one and mark it


def _f(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _r(x, nd=2):
    v = _f(x)
    return None if v is None else round(v, nd)


@dataclass
class Prep:
    sym: watchlist.Symbol
    info: dict
    eps: dict | None
    px: pd.DataFrame
    tr: dict
    fw: dict
    lev: dict | None = None
    cap_fx: float | None = None      # market cap x this = market cap in the currency the company reports in
    notes: list[str] = field(default_factory=list)
    peak20: dict | None = None       # highest ever distance above the 20-month average (src/ma20.py)


def _cap_at(info: dict, price: float | None) -> float | None:
    """Yahoo's market cap moved to our snapshot price: Yahoo is read before the open, so its cap is at the last close.
    A gap that looks like a split (2-for-1 or bigger, either way) keeps Yahoo's own cap: a split changes the price,
    not what the company is worth."""
    cap, ref = _f(info.get("marketCap")), _f(info.get("regularMarketPrice")) or _f(info.get("currentPrice"))
    if not cap or cap <= 0:
        return None
    if price and ref and 0.55 < price / ref < 1.8:
        cap *= price / ref
    return cap


def _fcf_yield(p, price: float | None = None) -> float | None:
    """FCF yield % = SEC trailing free cash flow / market cap at our price (USD only; blank otherwise)."""
    fcf = _f((p.lev or {}).get("fcf_ttm"))
    cap = _cap_at(p.info, price)
    if fcf is None or not cap or cap <= 0 or p.info.get("financialCurrency", "USD") != "USD":
        return None
    y = fcf / cap * 100
    return round(y, 1) if -100 < y < 100 else None


def _fcf_yield_sbc(p, price: float | None = None) -> float | None:
    """(SEC FCF - SEC stock-based comp) / market cap at our price %: FCF yield after treating SBC as a real cost."""
    fcf, sbc = _f((p.lev or {}).get("fcf_ttm")), _f((p.lev or {}).get("sbc_ttm"))
    cap = _cap_at(p.info, price)
    if fcf is None or sbc is None or not cap or cap <= 0 or p.info.get("financialCurrency", "USD") != "USD":
        return None
    y = (fcf - sbc) / cap * 100
    return round(y, 1) if -100 < y < 100 else None


def _cap_fx(info: dict, fx) -> float | None:
    """Factor from the listing currency to the reporting currency (TSM trades in USD but reports in TWD).
    None if either currency or its rate is unknown. `fx(cur)` gives a USD-per-unit series, None for USD."""
    cur, fin = info.get("currency"), info.get("financialCurrency")
    if not cur or not fin:
        return None
    if cur == fin:
        return 1.0

    def usd(c):
        if c == "USD":
            return 1.0
        s = fx(c)
        s = s.dropna() if s is not None else None
        return _f(s.iloc[-1]) if s is not None and len(s) else None

    a, b = usd(cur), usd(fin)
    return a / b if a and b else None


def _ev_cells(p: "Prep", price: float | None) -> tuple:
    """(EV/EBITDA, source, short reason if blank, longer note).

    EV = market cap at our price + net debt. SEC figures first, Yahoo fallback; when both exist and disagree the
    higher multiple is shown, so a stock never looks cheaper than one of the sources says.
    """
    lev, info = p.lev or {}, p.info
    if info.get("quoteType") == "ETF":
        return None, None, "ETF", "a fund has no debt or operating profit of its own"
    if info.get("sector") in LEVERAGE_SKIP_SECTORS:
        kind = "real estate" if info["sector"] == "Real Estate" else "financial"
        return None, None, kind, f"not meaningful for {info['sector']} companies"
    if p.sym.yahoo in LEVERAGE_SKIP_TICKERS:
        return None, None, "finance arm", "the finance arm's debt makes this not comparable"

    cap, ref = _f(info.get("marketCap")), _f(info.get("regularMarketPrice")) or _f(info.get("currentPrice"))
    if cap and cap > 0 and price and ref:
        cap *= price / ref                      # Yahoo's market cap is at Yahoo's price; use the snapshot price
    else:
        cap = None
    debt, cash = _f(info.get("totalDebt")), _f(info.get("totalCash"))
    sources = [                                 # (source, market cap, net debt, EBITDA), each in one currency
        ("SEC", cap if info.get("currency") == "USD" else None, _f(lev.get("net_debt")), _f(lev.get("ebitda_ttm"))),
        ("Yahoo", cap * p.cap_fx if cap and p.cap_fx else None,
         debt - cash if debt is not None and cash is not None else None, _f(info.get("ebitda"))),
    ]
    got, loss, net_cash = {}, False, False
    for src, c, nd, ebitda in sources:
        if c is None or nd is None or ebitda is None:
            continue
        if ebitda <= 0:
            loss = True
        elif c + nd <= 0:
            net_cash = True
        else:
            got[src] = (c + nd) / ebitda
    if not got:
        if loss:
            return None, None, "loss", "operating profit before depreciation (EBITDA) is negative"
        if net_cash:
            return None, None, "net cash", "cash is larger than market value plus debt"
        return None, None, "no data", "market value, debt, cash or EBITDA is missing"
    fy = "EBITDA on last fiscal year" if "SEC" in got and "last fiscal year" in (lev.get("note") or "") else None
    if len(got) == 2:
        lo, hi = sorted(got.values())
        if 1 - lo / hi > EV_DISAGREE:
            note = f"SEC {got['SEC']:.1f} vs Yahoo {got['Yahoo']:.1f} disagree; showing the higher"
            return hi, "Both", None, "; ".join(filter(None, [note, fy]))
    src = "SEC" if "SEC" in got else "Yahoo"
    return got[src], src, None, fy


def _info(sym: str) -> dict:
    import yfinance as yf

    for attempt in range(3):
        try:
            return yf.Ticker(sym).get_info() or {}
        except Exception:
            time.sleep(2 ** attempt)
    return {}


def yahoo_ebit_ttm(sym: str, balance_date: str) -> float | None:
    """Operating income over the last 4 quarters from Yahoo: its 12-month total, or 4 quarters in a row. Either must end with
    our balance sheet, else None."""
    import yfinance as yf

    # Yahoo's own 12-month total first: it can be there when one of the quarters is missing (ETN, Jun 2026).
    tk = yf.Ticker(sym)
    df = tk.get_income_stmt(freq="trailing")
    if df is not None and "OperatingIncome" in df.index:
        for end, v in df.loc["OperatingIncome"].dropna().items():
            if abs((pd.Timestamp(end) - pd.Timestamp(balance_date)).days) <= 20:
                return float(v)
    df = tk.get_income_stmt(freq="quarterly")
    if df is None or "OperatingIncome" not in df.index:
        return None
    s = df.loc["OperatingIncome"].dropna().sort_index().iloc[-4:]
    ends = [pd.Timestamp(x) for x in s.index]
    if len(s) < 4 or not all(80 <= (b - a).days <= 100 for a, b in zip(ends, ends[1:])):
        return None
    return float(s.sum()) if abs((ends[-1] - pd.Timestamp(balance_date)).days) <= 20 else None


def _fill_roic(sym: str, lev: dict | None, ebit_lookup=None) -> dict | None:
    """ROIC for companies whose SEC data has no up-to-date operating income (GE, ETN, LLY): Yahoo's operating income,
    everything else from the SEC. The saved file is not changed."""
    if not lev or lev.get("roic") is not None or not lev.get("invested") or lev.get("roic_note") != "no equity/EBIT data":
        return lev
    try:
        ebit = (ebit_lookup or yahoo_ebit_ttm)(sym, lev["balance_date"])
    except Exception:
        return lev
    if ebit is None:
        return lev
    lev = dict(lev)
    leverage.set_roic(lev, ebit)
    return lev


def prepare(symbols: list[watchlist.Symbol], log=print) -> list[Prep]:
    ysyms = [s.yahoo for s in symbols]
    cik_map = edgar.ticker_to_cik()
    ratios = load_adr_ratios()

    log(f"[prep] EDGAR + price history for {len(ysyms)} tickers")
    eps, px, notes = {}, {}, {y: [] for y in ysyms}
    for y in ysyms:
        try:
            eps[y] = edgar.get_eps(y, cik_map)
        except Exception as e:
            log(f"  EDGAR {y}: {type(e).__name__}: {e} (using cache)")
            eps[y] = edgar.cached(y)
            notes[y].append("EDGAR unreachable, cached EPS")
        try:
            px[y] = prices.history(y)
        except Exception as e:
            log(f"  prices {y}: {type(e).__name__}: {e} (using cache)")
            px[y] = prices.cached(y)
            notes[y].append("Yahoo price history unreachable, cached")

    latest = {y: (eps[y] or {}).get("latest_filing") for y in ysyms}
    last_split = {}
    for y in ysyms:
        sp = prices.splits(px[y])
        last_split[y] = sp.index.max().date().isoformat() if len(sp) else None
    log("[prep] Alpha Vantage refresh")
    try:
        s = av_mod.refresh(ysyms, latest, last_split, log=log)
        log(f"  AV: fetched {len(s['fetched'])}, still due {len(s['still_due'])}, "
            f"never fetched {s['never_fetched']}, calls today {s['calls_today']}/25")
    except Exception as e:
        log(f"  AV refresh failed: {type(e).__name__}: {e}")

    log("[prep] Yahoo info")
    with ThreadPoolExecutor(4) as ex:
        infos = dict(zip(ysyms, ex.map(_info, ysyms)))

    try:
        peaks = ma20.refresh_peaks(px, log=log)
    except Exception as e:
        log(f"[ma20] skipped: {type(e).__name__}: {e}")
        peaks = {}

    fx_cache: dict = {}

    def fx(cur):
        if cur in (None, "USD"):
            return None
        if cur not in fx_cache:
            try:
                fx_cache[cur] = prices.fx_to_usd(cur)
            except Exception:
                fx_cache[cur] = None
        return fx_cache[cur]

    log("[prep] P/E histories")
    out = []
    for s in symbols:
        y = s.yahoo
        info, e, p = infos[y], eps[y], px[y]
        if not info:
            notes[y].append("Yahoo info unavailable")
        cur = (e or {}).get("currency")
        tr = trailing_pe(y, e, p, fx(cur) if cur else None, ratios)
        gaapq = []
        if e and e.get("facts") and not e.get("foreign") and not p.empty:
            gaapq = build_quarters(adjust_for_splits(e["facts"], prices.splits(p), p["Close"]))
        fw = forward_pe(y, p["Close"], av_mod.load(y), gaapq, _f(info.get("forwardEps")),
                        _f(info.get("trailingEps")), us_filer=bool(e and e.get("currency") == "USD" and not e.get("foreign")),
                        splits=prices.splits(p)) if not p.empty else \
            {"source": None, "pe_series": None, "pe_5y": {}, "pe_10y": {}, "note": "no price history"}
        lev = None
        if info.get("sector") in LEVERAGE_SKIP_SECTORS:
            lev = {"note": f"n/a for {info['sector']}"}
        elif e is not None:
            try:
                lev = leverage.get(y, e, cik_map)
            except Exception as ex:
                log(f"  leverage {y}: {type(ex).__name__}: {ex} (using cache)")
                lev = leverage.cached(y)
            lev = _fill_roic(y, lev)
        out.append(Prep(s, info, e, p, tr, fw, lev, _cap_fx(info, fx), notes[y], peaks.get(y)))
    return out


def live_prices(ysyms: list[str], asof: datetime, fresh_label: str = "open") -> dict[str, tuple[float, str]]:
    """Last 1-minute close at/before `asof`. Basis 'open'/'close' if the bar is recent,
    'last close' if the market is closed (e.g. Tokyo)."""
    import yfinance as yf

    out: dict[str, tuple[float, str]] = {}
    try:
        # 1-minute bars: 1d is enough for today, a catch-up for an earlier day needs more
        age = (datetime.now(NY).date() - asof.date()).days
        df = yf.download(ysyms, period="1d" if age <= 0 else "7d", interval="1m", group_by="ticker",
                         progress=False, threads=True, auto_adjust=False)
    except Exception:
        return out
    for s in ysyms:
        try:
            # yfinance returns (ticker, field) columns when group_by="ticker", even for ONE ticker
            multi = isinstance(df.columns, pd.MultiIndex) and s in df.columns.get_level_values(0)
            d = (df[s]["Close"] if multi else df["Close"]).dropna()
        except KeyError:
            continue
        if d.empty:
            continue
        idx = d.index
        d.index = (idx.tz_localize("UTC") if idx.tz is None else idx).tz_convert(NY)
        d = d[d.index <= asof + pd.Timedelta(seconds=59)]
        if d.empty or d.index[-1].date() != asof.date():
            continue
        fresh = (asof - d.index[-1]).total_seconds() <= 600
        out[s] = (float(d.iloc[-1]), fresh_label if fresh else "last close")
    return out


def _yahoo_pe(info: dict, eps_key: str, pe_key: str, price: float) -> float | None:
    """price / Yahoo EPS, guarding against Yahoo giving EPS in another currency
    (some ADRs): if Yahoo's own P/E disagrees with price/EPS, trust its P/E."""
    eps, ype = _f(info.get(eps_key)), _f(info.get(pe_key))
    ref = _f(info.get("regularMarketPrice")) or _f(info.get("currentPrice"))
    if eps is None or eps <= 0:
        return None
    if ype and ref:
        if abs(ref / eps / ype - 1) < 0.1:
            return price / eps
        return ype * price / ref
    return price / eps


def _leverage_cells(p: "Prep") -> tuple:
    """(net debt/EBITDA, source, note, Yahoo value for cross-check). SEC first, Yahoo fallback.
    Banks/insurers/REITs and captive-finance parents (GM, F) stay blank."""
    lev, info = p.lev or {}, p.info
    if info.get("sector") in LEVERAGE_SKIP_SECTORS:
        return None, None, lev.get("note"), None
    if p.sym.yahoo in LEVERAGE_SKIP_TICKERS:
        return None, None, "n/a: captive finance arm debt not comparable", None
    nd = _f(lev.get("net_debt_ebitda"))
    debt, cash, ebitda = _f(info.get("totalDebt")), _f(info.get("totalCash")), _f(info.get("ebitda"))
    ynd = (debt - cash) / ebitda if debt is not None and cash is not None and ebitda and ebitda > 0 else None
    if nd is not None and ynd is not None and abs(nd - ynd) > max(1.5, 0.5 * max(abs(nd), abs(ynd))):
        # The sources disagree (SEC can miss finance-arm debt or tag only part of D&A; Yahoo counts leases
        # and adjusts EBITDA). Show the HIGHER ratio so a debt risk is never understated, and say so.
        note = (f"SEC {nd:.1f}x vs Yahoo {ynd:.1f}x disagree; showing the higher (more conservative)"
                + (f"; {lev['note']}" if lev.get("note") else ""))
        return max(nd, ynd), "Both", note, ynd
    if nd is not None:
        return nd, "SEC", lev.get("note"), ynd
    if ynd is not None:
        return ynd, "Yahoo", None, ynd
    note = lev.get("note")
    if ebitda is not None and ebitda <= 0 and not note:
        note = "negative EBITDA"
    return None, None, note, None


def finalize(preps: list[Prep], live: dict[str, tuple[float, str]], asof: datetime | None = None) -> list[dict]:
    rows = []
    day = (asof or datetime.now(NY)).date()
    for p in preps:
        y, info, tr, fw = p.sym.yahoo, p.info, p.tr, p.fw
        notes = list(p.notes)

        price, basis = None, None
        if y in live:
            price, basis = live[y]
        elif not p.px.empty and p.px["Close"].notna().any():
            # last *real* close: Yahoo sometimes returns a split-day bar with an empty Close
            price, basis = float(p.px["Close"].dropna().iloc[-1]), "prior close"
        elif _f(info.get("regularMarketPrice")):
            price, basis = float(info["regularMarketPrice"]), "Yahoo quote"
        if price is not None and price <= 0:
            price = None

        t_pe, t_src = None, None
        if price:
            domestic_ok = (tr.get("basis") == "Q" and tr.get("ttm_eps_usd") is not None
                           and not (p.eps or {}).get("foreign"))
            if domestic_ok:
                if tr["ttm_eps_usd"] > 0:
                    t_pe, t_src = price / tr["ttm_eps_usd"], "SEC"
                else:
                    notes.append("negative TTM EPS")
            else:
                t_pe, t_src = _yahoo_pe(info, "trailingEps", "trailingPE", price), "Yahoo"
                if t_pe is None:
                    t_src = None
                    if _f(info.get("trailingEps")) is not None and info["trailingEps"] <= 0:
                        notes.append("negative TTM EPS")
        is_etf = info.get("quoteType") == "ETF"
        if is_etf and t_pe is None and price and _f(info.get("trailingPE")):
            # Funds have no EPS: Yahoo's fund-level P/E (holdings-weighted) rescaled to our price.
            ref = _f(info.get("regularMarketPrice")) or _f(info.get("navPrice")) or price
            t_pe, t_src = info["trailingPE"] * price / ref, "Yahoo fund"
        f_pe = _yahoo_pe(info, "forwardEps", "forwardPE", price) if price else None
        if price and f_pe is None and _f(info.get("forwardEps")) is not None and info["forwardEps"] <= 0:
            notes.append("negative forward EPS")

        f5 = fw.get("pe_5y", {}).get("median")
        vs = (f_pe / f5 - 1) * 100 if f_pe and f5 else None
        # The trailing-EPS note only matters when the trailing cell is blank.
        for n in (tr.get("note") if t_pe is None else None, fw.get("note")):
            if n and n not in notes:
                notes.append(n)

        lev_nd, lev_src, lev_note, lev_y = _leverage_cells(p)
        ev, ev_src, ev_blank, ev_note = _ev_cells(p, price)
        if is_etf:
            notes = ["ETF: holdings-weighted P/E from Yahoo; no P/E history or company fundamentals"]
        rows.append({
            "ticker": y, "tv_symbol": p.sym.tv,
            "name": info.get("shortName") or info.get("longName"),
            "section": p.sym.section,
            "price": _r(price), "price_basis": basis,
            "trailing_pe": _r(t_pe, 1), "trailing_eps_src": t_src,
            "forward_pe": _r(f_pe, 1),
            "tr_5y_mean": _r(tr.get("pe_5y", {}).get("mean"), 1),
            "tr_5y_median": _r(tr.get("pe_5y", {}).get("median"), 1),
            "tr_10y_mean": _r(tr.get("pe_10y", {}).get("mean"), 1),
            "tr_10y_median": _r(tr.get("pe_10y", {}).get("median"), 1),
            "fwd_5y_mean": _r(fw.get("pe_5y", {}).get("mean"), 1),
            "fwd_5y_median": _r(f5, 1),
            "fwd_10y_mean": _r(fw.get("pe_10y", {}).get("mean"), 1),
            "fwd_10y_median": _r(fw.get("pe_10y", {}).get("median"), 1),
            "fwd_vs_5y_median_pct": _r(vs, 1),
            "fwd_hist_src": fw.get("source"),
            **ma20.cells(p.px, price, y in live, day, p.peak20),
            "ev_ebitda": _r(ev, 1), "ev_src": ev_src, "ev_blank": ev_blank, "ev_note": ev_note,
            "net_debt_ebitda": _r(lev_nd, 1),
            "shares_chg_3y": _f((p.lev or {}).get("shares_chg_3y")),
            "fcf_yield": _fcf_yield(p, price),
            "fcf_yield_sbc": _fcf_yield_sbc(p, price),
            "roic": _f((p.lev or {}).get("roic")),
            "f_score": (p.lev or {}).get("f_score"),
            "lev_src": lev_src,
            "lev_note": lev_note,
            "note": "; ".join(notes) or None,
            "hist_years": _hist_years(p.px, day),
            "_fwd_eps": _f(info.get("forwardEps")),
            "_lev_yahoo": lev_y,
        })
    return rows


def _hist_years(px: pd.DataFrame, day) -> float | None:
    """Years of price history behind the 5y/10y P/E figures (the page marks figures that rest on less than their label)."""
    if px.empty:
        return None
    return round((pd.Timestamp(day) - px.index.min()).days / 365.25, 1)


def _series_file(p: Prep, outdir) -> bool:
    """Weekly trailing + forward P/E history for the dashboard chart."""
    frames = {}
    if p.tr.get("pe_series") is not None:
        frames["trailing"] = p.tr["pe_series"]
    if p.fw.get("pe_series") is not None:
        frames["forward"] = p.fw["pe_series"]
    if not frames:
        return False
    df = pd.DataFrame(frames)
    df = df[df.index > df.index.max() - pd.DateOffset(years=SERIES_YEARS)]
    wk = df.resample("W-FRI").last().dropna(how="all")
    if wk.empty:
        return False
    doc = {"dates": [d.date().isoformat() for d in wk.index]}
    for k in ("trailing", "forward"):
        doc[k] = [_r(v, 1) for v in wk[k]] if k in wk else [None] * len(wk)
    (outdir / f"{p.sym.yahoo}.json").write_text(json.dumps(doc, separators=(",", ":")), encoding="utf-8")
    return True


def write_outputs(rows: list[dict], preps: list[Prep], asof: datetime, forced: bool = False, log=print,
                  warnings: list[str] | None = None, session: str = "open") -> None:
    day = asof.date().isoformat()
    DAILY_DIR.mkdir(parents=True, exist_ok=True)
    (DOCS / "data" / "series").mkdir(parents=True, exist_ok=True)
    (DOCS / "archive").mkdir(parents=True, exist_ok=True)

    has_series = {p.sym.yahoo: _series_file(p, DOCS / "data" / "series") for p in preps}
    for r in rows:
        r["has_series"] = has_series.get(r["ticker"], False)

    df = pd.DataFrame(rows)
    csv_path = DAILY_DIR / f"{day}.csv"
    df[COLUMNS].to_csv(csv_path, index=False)
    shutil.copyfile(csv_path, DOCS / "archive" / f"{day}.csv")

    # Real forward P/E snapshots: over time these replace the approximation.
    # (Test runs are skipped: only real 9:45 runs should feed the real history.)
    if not forced:
        snap = pd.DataFrame([{"date": day, "ticker": r["ticker"], "price": r["price"],
                              "fwd_eps": r["_fwd_eps"], "forward_pe": r["forward_pe"]}
                             for r in rows if r["forward_pe"] is not None])
        if FWD_HISTORY_FILE.exists():
            old = pd.read_csv(FWD_HISTORY_FILE)
            snap = pd.concat([old[old["date"] != day], snap], ignore_index=True)
        snap.to_csv(FWD_HISTORY_FILE, index=False)

    dates = sorted(p.stem for p in DAILY_DIR.glob("*.csv"))
    (DOCS / "data" / "archive.json").write_text(json.dumps(dates), encoding="utf-8")

    public = [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]
    latest = {
        "asof": asof.strftime("%Y-%m-%d %H:%M ET"),
        "date": day,
        "forced": forced,
        "session": session,          # 'open' = 9:35 ET prices, 'close' = 4:00 PM ET prices
        "generated": datetime.now(NY).isoformat(timespec="seconds"),
        "count": len(public),
        "warnings": warnings or [],
        "rows": public,
    }
    (DOCS / "data" / "latest.json").write_text(json.dumps(latest, separators=(",", ":")), encoding="utf-8")
    log(f"[out] {csv_path.name}: {len(public)} rows; series files: {sum(has_series.values())}")
