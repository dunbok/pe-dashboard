"""Temporary: save what each fund holds and Yahoo's basic data on each company, to work out the blank cells offline."""
import json, time, sys
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, ".")
import yfinance as yf
from src import edgar, etf_holdings as eh
from src.etf import CALC_FUNDS, FOREIGN_FUNDS, HOLDINGS_FROM, MINOR, SYMBOLS
from src.pipeline import _info
t0 = time.time()
cik_map = edgar.ticker_to_cik(); ids = eh.series_ids()
names = eh.name_map(json.loads(edgar.TICKER_MAP_CACHE.read_text(encoding="utf-8")))
known = json.loads(SYMBOLS.read_text()) if SYMBOLS.exists() else {}
TOP = {"VXUS": 1500}
hold = {}
for t in CALC_FUNDS + list(FOREIGN_FUNDS) + ["VXUS"]:
    try:
        cik, accs = (ids[HOLDINGS_FROM.get(t, t)][0], eh.filings(ids[HOLDINGS_FROM.get(t, t)][1])) if HOLDINGS_FROM.get(t, t) in ids else eh.find_by_name(FOREIGN_FUNDS[t])
        d, hs = eh.load(cik, accs[0])
        hold[t] = (d, sum(h.value for h in hs), sorted(hs, key=lambda h: -h.value)[:TOP.get(t, 500)], t in FOREIGN_FUNDS or t == "VXUS")
        print(t, d, len(hs), flush=True)
    except Exception as e:
        print(t, "FAILED", type(e).__name__, e, flush=True)
want = sorted({h.isin for d, tot, hs, f in hold.values() if f for h in hs if h.isin and not h.isin.startswith("US") and h.isin not in known})
print(len(want), "ISINs to look up", flush=True)
def look(i):
    for n in (8, 1, 8):
        try:
            got = [q.get("symbol") for q in yf.Search(i, max_results=n, news_count=0).quotes]
        except Exception:
            got = []; time.sleep(3)
        y = next((g for g in got if g and not g.endswith(MINOR)), None)
        if y: return i, y
        time.sleep(0.5)
    return i, None
with ThreadPoolExecutor(4) as ex:
    known.update({i: y for i, y in ex.map(look, want) if y})
print("found", sum(i in known for i in want), round(time.time() - t0), "s", flush=True)
out = {}
for t, (d, tot, hs, f) in hold.items():
    rows = []
    for h in hs:
        y = known.get(h.isin) if f and not (h.isin or "").startswith("US") else eh.match(h, names, cik_map)
        rows.append([y, h.name, h.isin, h.value])
    out[t] = {"date": d, "total": tot, "rows": rows}
syms = sorted({r[0] for o in out.values() for r in o["rows"] if r[0]})
KEEP = "symbol sector industry currency financialCurrency marketCap netIncomeToCommon forwardPE trailingPE trailingEps totalDebt totalCash ebitda regularMarketPrice sharesOutstanding country quoteType freeCashflow".split()
def info(y):
    i = _info(y); return y, {k: i[k] for k in KEEP if i.get(k) is not None}
with ThreadPoolExecutor(6) as ex:
    infos = dict(ex.map(info, syms))
print(len(syms), "companies", sum(bool(v) for v in infos.values()), "with info", round(time.time() - t0), "s", flush=True)
fi = {t: dict((k, v) for k, v in yf.Ticker(t).get_info().items() if "PE" in k or k in ("navPrice", "category")) for t in out}
json.dump({"funds": out, "infos": infos, "fund_info": fi}, open("trial/dump.json", "w"), separators=(",", ":"))
json.dump(known, open("trial/symbols.json", "w"), indent=0, sort_keys=True)
