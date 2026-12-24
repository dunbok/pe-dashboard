"""Temporary: the companies Yahoo refused the first time, asked for slowly."""
import json, time, sys
from concurrent.futures import ThreadPoolExecutor
sys.path.insert(0, ".")
import yfinance as yf
d = json.load(open("trial/dump.json")); t0 = time.time()
KEEP = "symbol sector industry currency financialCurrency marketCap netIncomeToCommon forwardPE trailingPE trailingEps totalDebt totalCash ebitda regularMarketPrice sharesOutstanding country quoteType freeCashflow".split()
errs = {}
def info(y):
    try:
        i = yf.Ticker(y).get_info() or {}
    except Exception as e:
        errs[type(e).__name__] = errs.get(type(e).__name__, 0) + 1
        return y, None
    time.sleep(0.3)
    return y, {k: i[k] for k in KEEP if i.get(k) is not None}
todo = [y for y, v in d["infos"].items() if not v]
for rnd in range(6):
    if not todo or time.time() - t0 > 1500: break
    with ThreadPoolExecutor(2) as ex:
        for y, v in ex.map(info, todo):
            if v is not None: d["infos"][y] = v
    left = [y for y in todo if not d["infos"][y]]
    print(rnd, len(todo), "->", len(left), errs, round(time.time() - t0), "s", flush=True)
    if len(left) == len(todo): time.sleep(60)
    todo = left; errs.clear(); time.sleep(20)
json.dump(d, open("trial/dump.json", "w"), separators=(",", ":"))
