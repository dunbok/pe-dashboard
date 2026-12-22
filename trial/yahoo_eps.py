"""Temporary: does Yahoo's own list of reported (adjusted) EPS match Alpha Vantage's for the watchlist? And how fast is it?"""
import json, glob, time, os
from concurrent.futures import ThreadPoolExecutor
import pandas as pd, yfinance as yf
av = {os.path.basename(p)[:-5]: json.load(open(p)) for p in glob.glob("data/eps_av/*.json")}
inp = [t for t in json.load(open("data/etf_calc.json"))["funds"]]
def get(t):
    try:
        d = yf.Ticker(t).get_earnings_dates(limit=60)
        d = d[d["Reported EPS"].notna()]
        return t, [[i.date().isoformat(), float(e)] for i, e in d["Reported EPS"].items()], None
    except Exception as e:
        return t, [], f"{type(e).__name__}: {str(e)[:80]}"
t0 = time.time(); out = {}
with ThreadPoolExecutor(3) as ex:
    for t, r, w in ex.map(get, sorted(av)):
        out[t] = {"rows": r, "why": w}
print("seconds", round(time.time() - t0), "tickers", len(av))
print("failed", {t: v["why"] for t, v in out.items() if v["why"]})
ok = tot = 0; bad = []
for t, v in out.items():
    y = {pd.Timestamp(a): e for a, e in v["rows"]}
    for q in av[t].get("quarters", []):
        if q["end"] < "2019-06-30" or not q.get("reported"): continue
        near = [e for d, e in y.items() if abs((d - pd.Timestamp(q["reported"])).days) <= 3]
        if not near: continue
        tot += 1; good = abs(near[0] - q["eps"]) <= max(.03, .05 * abs(q["eps"])); ok += good
        if not good: bad.append([t, q["end"], q["eps"], near[0]])
print("quarters compared", tot, "within 5%", ok); print("differ", len(bad), bad[:60])
json.dump(out, open("trial/yahoo_eps.json", "w"))
