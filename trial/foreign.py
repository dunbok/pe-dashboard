"""Temporary: can the foreign funds be worked out from Yahoo's company data? Also FactSet's sector page."""
import json, re, time
import yfinance as yf
import xml.etree.ElementTree as ET
from src import edgar, etf_holdings as eh, prices
from src.pipeline import _info, _cap_fx
out = {}
fxc = {}
def fx(c):
    if c not in fxc:
        try: fxc[c] = prices.fx_to_usd(c)
        except Exception: fxc[c] = None
    return fxc[c]
ids = eh.series_ids(); sym = {}; infos = {}
K = ("sector","currency","financialCurrency","marketCap","netIncomeToCommon","trailingEps","forwardEps","trailingPE","forwardPE","totalDebt","totalCash",
     "ebitda","operatingCashflow","freeCashflow","regularMarketPrice","shortName","symbol")
for t in ["EWY", "KWEB", "DRAM", "HUMN", "URNM"]:
    try:
        cik, series = ids[t]
        r = edgar._get(eh.DOC_URL.format(cik=cik, acc=eh.filings(series)[0].replace("-", "")))
        root = ET.fromstring(r.content)
        for el in root.iter(): el.tag = el.tag.split("}")[-1]
        cats = {}
        for h in root.iter("invstOrSec"):
            k = (h.findtext("assetCat") or "?") + "/" + (h.findtext("payoffProfile") or "?")
            cats[k] = round(cats.get(k, 0) + float(h.findtext("pctVal") or 0), 2)
        d, hs = eh.parse_nport(r.content)
        rows = []
        for h in sorted(hs, key=lambda h: -h.value)[:100]:
            if h.isin and h.isin not in sym:
                try: sym[h.isin] = (yf.Search(h.isin, max_results=1, news_count=0).quotes or [{}])[0].get("symbol")
                except Exception as e: sym[h.isin] = None
                time.sleep(.3)
            y = sym.get(h.isin)
            if y and y not in infos:
                i = _info(y) or {}
                infos[y] = {**{k: i.get(k) for k in K}, "cap_fx": _cap_fx(i, fx) if i else None}
                try:
                    p = yf.Ticker(y).history(start="2026-08-25", auto_adjust=False)["Close"]; p.index = p.index.tz_localize(None)
                    f = fx(i.get("currency")) if i.get("currency") != "USD" else None
                    g = lambda x: float(p.asof(x)) * (float(f.asof(x)) if f is not None else 1)
                    infos[y]["move"] = g(p.index[-1]) / g(__import__("pandas").Timestamp(d))
                except Exception as e: infos[y]["move"] = None
            rows.append([h.name, h.isin, y, h.value])
        out[t] = {"date": d, "cats": cats, "rows": rows, "equity": sum(h.value for h in hs)}
        print(t, d, cats, len(rows), sum(bool(x[2]) for x in rows), flush=True)
    except Exception as e:
        print(t, type(e).__name__, e, flush=True)
fd = {}
for t in ["SPY","QQQ","VTI","VXUS","XLK","XLC","XLI","XLE","XLU","XLF","XLRE","XLY","XLP","XLV","XLB","SMH","IGV","EWY","KWEB","DRAM","HUMN","URNM"]:
    try: fd[t] = yf.Ticker(t).funds_data.equity_holdings.to_dict()
    except Exception as e: fd[t] = str(e)
json.dump({"funds": out, "infos": infos, "yahoo_fund": fd}, open("trial/foreign.json", "w"), default=str)
import io, requests
from pypdf import PdfReader
from src import benchmark
try:
    r = requests.get(benchmark.FACTSET_URL, headers=benchmark.UA, timeout=60)
    for n, pg in enumerate(PdfReader(io.BytesIO(r.content)).pages):
        x = pg.extract_text() or ""
        if re.search(r"sector-level", x, re.I) and "P/E" in x:
            print("page", n + 1, re.findall(r"[\d.]+x?", x)[:80])
            print([l[:90] for l in x.splitlines() if "P/E" in l or "Sector" in l][:10])
except Exception as e:
    print("factset", type(e).__name__, e)
