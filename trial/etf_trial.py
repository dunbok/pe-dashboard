"""Temporary: run the weekly calculation and keep the inputs, so checks can be redone offline."""
import json, sys
from src import etf
rec = {"companies": {}, "funds": []}
_c, _m = etf.company, etf.fund_metrics
KEEP = ("sector", "currency", "financialCurrency", "marketCap", "totalDebt", "totalCash", "ebitda", "operatingCashflow", "freeCashflow",
        "enterpriseToEbitda", "shortName", "symbol", "regularMarketPrice", "trailingPE", "forwardPE")
def company(info, lev, cap_fx):
    out = _c(info, lev, cap_fx)
    rec["companies"][info.get("symbol")] = {"info": {k: info.get(k) for k in KEEP}, "lev": lev, "cap_fx": cap_fx, "out": out}
    return out
def fund_metrics(values, total, cos):
    out = _m(values, total, cos)
    rec["funds"].append({"values": values, "total": total, "out": out})
    return out
etf.company, etf.fund_metrics = company, fund_metrics
rc = etf.main()
json.dump(rec, open("trial/calc_inputs.json", "w"), default=float)
sys.exit(rc)
# run 2
# run 3
# run 4
# run 5
# run 6
# run 7
# run 8
