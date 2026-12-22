"""TEMPORARY trial: can past ETF P/E be calculated from SEC holdings filings? Not part of the dashboard."""
import json, sys, time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pandas as pd
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src import edgar, prices, trailing, etf_holdings as eh, pipeline
OUT = Path(__file__).parent / "results.json"
work = Path("/tmp/etfwork"); work.mkdir(exist_ok=True)
edgar.EPS_EDGAR_DIR, prices.PRICES_DIR = work / "eps", work / "px"
ALL = "SPY QQQ VTI VXUS XLK XLC XLI XLE XLU XLF XLRE XLY XLP XLV XLB EWY KWEB DRAM SMH HUMN IGV URNM".split()
DEEP = ["XLK", "XLE", "XLF"]
res = {"funds": {}, "deep": {}, "errors": []}
def err(w, e): res["errors"].append(f"{w}: {type(e).__name__}: {e}"[:200]); print(res["errors"][-1])
cik_map = edgar.ticker_to_cik()
names = eh.name_map(json.loads(edgar.TICKER_MAP_CACHE.read_text()))
ids = eh.series_ids()
hold = defaultdict(list)
for t in ALL:
    r = res["funds"][t] = {}
    try:
        info = pipeline._info(t)
        r["yahoo"] = {k: info.get(k) for k in ("trailingPE", "forwardPE", "regularMarketPrice", "navPrice", "trailingEps")}
        import yfinance as yf
        try: r["yahoo_funds_data"] = json.loads(yf.Ticker(t).funds_data.equity_holdings.to_json())
        except Exception as e: r["yahoo_funds_data"] = str(e)[:100]
        if t not in ids: r["sec"] = "not in SEC fund list"; continue
        cik, series = ids[t]; acc = eh.filings(series); r["n_filings"] = len(acc)
        for a in (acc if t in DEEP else acc[:1]):
            d, hs = eh.load(cik, a); hold[t].append((d, hs))
        if hold[t]:
            d, hs = max(hold[t], key=lambda x: x[0]); tot = sum(h.value for h in hs)
            un = sorted((h for h in hs if not eh.match(h, names, cik_map)), key=lambda h: -h.value)
            r.update(latest=d, oldest=min(x[0] for x in hold[t]), n=len(hs), matched_pct=round(100 * (1 - sum(h.value for h in un) / tot), 1),
                     unmatched=[[h.name, h.ticker, round(100 * h.value / tot, 2)] for h in un[:8]])
    except Exception as e: err(t, e)
OUT.write_text(json.dumps(res, indent=1))
need = sorted({m for t in DEEP for _, hs in hold[t] for h in hs if (m := eh.match(h, names, cik_map))})
print(len(need), "companies")
px, ttm, ratios = {}, {}, trailing.load_adr_ratios()
for y in need:
    try:
        p = prices.history(y); e = edgar.get_eps(y, cik_map)
        if p.empty or not e or not e.get("facts") or e.get("foreign") or e.get("currency") != "USD": continue
        per = trailing.adjust_for_splits(e["facts"], prices.splits(p), p["Close"])
        q, a = trailing.build_quarters(per), trailing.build_annuals(per)
        wk = p["Close"].resample("W-FRI").last().dropna(); wk = wk[wk.index >= "2019-06-01"]
        px[y] = p["Close"]; ttm[y] = trailing.ttm_series(wk.index, q, a)["ttm_eps"]
    except Exception as e: err(y, e)
with ThreadPoolExecutor(4) as ex: infos = dict(zip(need, ex.map(pipeline._info, need)))
weeks = pd.date_range("2019-09-27", pd.Timestamp.today(), freq="W-FRI")
for t in DEEP:
    snaps = sorted(hold[t], key=lambda x: x[0]); series = []
    miss = defaultdict(float)
    for w in weeks:
        prior = [s for s in snaps if pd.Timestamp(s[0]) <= w]
        if not prior: continue
        d, hs = prior[-1]; D = pd.Timestamp(d); tot = sum(h.value for h in hs); sh = defaultdict(float); cov = 0
        for h in hs:
            m = eh.match(h, names, cik_map); p0 = px[m].asof(D) if m in px else None
            if p0 is None or pd.isna(p0): continue
            sh[m] += h.value / p0
            e = ttm[m].asof(w)
            if pd.notna(e): cov += h.value
            else: miss[m] += h.value / tot
        P = {m: px[m].asof(w) for m in sh}; E = {m: ttm[m].asof(w) for m in sh}
        pos = {m: v for m, v in sh.items() if pd.notna(E[m]) and E[m] > 0}
        series.append([str(w.date()), eh.aggregate(sh, P, E), eh.aggregate(pos, P, E), round(100 * cov / tot, 1), d])
    d, hs = snaps[-1]; D = pd.Timestamp(d); sh = defaultdict(float); fw = {}; tot = sum(h.value for h in hs); cov = 0
    for h in hs:
        m = eh.match(h, names, cik_map)
        if m in px: 
            sh[m] += h.value / px[m].asof(D); f = pipeline._f(infos[m].get("forwardEps")); fw[m] = f
            cov += h.value if f is not None else 0
    P = {m: px[m].iloc[-1] for m in sh}
    v = pd.Series([s[1] for s in series], index=pd.to_datetime([s[0] for s in series]), dtype=float)
    res["deep"][t] = {"forward_now": eh.aggregate(sh, P, fw), "forward_cov": round(100 * cov / tot, 1), "price_date": str(px["AAPL"].index[-1].date()),
        "reports": len(snaps), "series": series, "stats": {y: trailing.window_stats(v, y, v.index.max()) for y in (3, 5, 7)}, "missing_eps": sorted(miss.items(), key=lambda x: -x[1])[:10]}
OUT.write_text(json.dumps(res, indent=1, default=float))
