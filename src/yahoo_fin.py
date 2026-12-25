"""Cash flow and quality figures from Yahoo's financial statements, for companies whose SEC filings have none (src/etf.py).

Same definitions and same output names as src/leverage.py, in the company's reporting currency:
fcf_ttm, sbc_ttm, nopat, invested, shares_chg_3y, f_score. Rule: no data -> None.
"""
from __future__ import annotations

import time
from datetime import date

import requests

URL = "https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{sym}"
FLOWS = ["OperatingCashFlow", "FreeCashFlow", "StockBasedCompensation", "OperatingIncome", "PretaxIncome", "TaxProvision",
         "NetIncome", "OperatingRevenue", "GrossProfit"]
STOCKS = ["StockholdersEquity", "TotalDebt", "CashCashEquivalentsAndShortTermInvestments", "TotalAssets", "LongTermDebt",
          "CurrentAssets", "CurrentLiabilities", "OrdinarySharesNumber", "PreferredSharesNumber"]
MAX_AGE_DAYS = 600


def fetch(sym: str) -> dict[str, dict[str, float]]:
    """{"annualFreeCashFlow": {"2025-12-31": value, ...}, ...}; empty when Yahoo has nothing."""
    types = ([f"{p}{k}" for p in ("annual", "trailing") for k in FLOWS], [f"{p}{k}" for p in ("annual", "quarterly") for k in STOCKS])
    out: dict = {}
    for part in types:
        for attempt in range(4):
            try:
                r = requests.get(URL.format(sym=sym), timeout=20, headers={"User-Agent": "Mozilla/5.0"},
                                 params={"symbol": sym, "type": ",".join(part), "period1": 1500000000, "period2": int(time.time())})
                r.raise_for_status()
                break
            except requests.RequestException:
                if attempt == 3:
                    return {}
                time.sleep(3 * (attempt + 1))
        for x in r.json()["timeseries"]["result"]:
            n = x["meta"]["type"][0]
            out[n] = {v["asOfDate"]: float(v["reportedValue"]["raw"]) for v in x.get(n) or [] if v and v.get("reportedValue")}
    return out


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def share_counts(d: dict) -> dict[str, float]:
    """Common shares at each year end. For some Korean companies Yahoo began to include the preferred shares in 2025 (Samsung,
    Hyundai), which looks like 11% to 28% new shares; they are taken out again."""
    pref, out, prev = d.get("annualPreferredSharesNumber", {}), {}, None
    for e, n in sorted(d.get("annualOrdinarySharesNumber", {}).items()):
        without = n - pref.get(e, 0.0)
        if prev and n > 1.03 * prev and 0 < without and abs(without - prev) < abs(n - prev):
            n = without
        out[e] = prev = n
    return out


def f_score(d: dict) -> int | None:
    """Piotroski F-score from the last two fiscal years, as in leverage.piotroski (one missing signal is allowed)."""
    a = lambda k, end: d.get("annual" + k, {}).get(end)
    ends = sorted(d.get("annualNetIncome", {}))[-2:]
    if len(ends) < 2 or not 350 <= _days(*ends) <= 380:
        return None
    p, t = ends
    ratio = lambda x, y: x / y if x is not None and y else None
    pair = lambda x, y: [ratio(a(x, e), a(y, e)) for e in (t, p)]
    up = lambda v: None if None in v else v[0] > v[1]
    roa, cur, gm, turn = pair("NetIncome", "TotalAssets"), pair("CurrentAssets", "CurrentLiabilities"), pair("GrossProfit", "OperatingRevenue"), pair("OperatingRevenue", "TotalAssets")
    ltd = [a("LongTermDebt", e) for e in (t, p)]
    ltd = [None, None] if ltd[1] is None and ltd[0] else [ratio(x or 0.0, a("TotalAssets", e)) for x, e in zip(ltd, (t, p))]
    cfo, ni, n = a("OperatingCashFlow", t), a("NetIncome", t), [share_counts(d).get(e) for e in (t, p)]
    sig = [None if roa[0] is None else roa[0] > 0, None if cfo is None else cfo > 0, up(roa),
           None if cfo is None or ni is None else cfo > ni,
           None if None in ltd else ltd[0] < ltd[1] or ltd == [0, 0], up(cur),
           None if None in n else n[0] <= n[1] * 1.001,          # year-end counts wobble by a few shares
           up(gm), up(turn)]
    have = [s for s in sig if s is not None]
    return sum(have) if len(have) >= 8 else None


def figures(d: dict) -> dict:
    """fetch() output -> figures named as in leverage.compute."""
    out = dict.fromkeys(["fcf_ttm", "sbc_ttm", "nopat", "invested", "shares_chg_3y", "f_score"])
    last = max((e for v in d.values() for e in v), default=None)
    if not last or _days(last, date.today().isoformat()) > MAX_AGE_DAYS:
        return out

    def ttm(k):
        """Last 12 months, else the last fiscal year if that is recent. A series Yahoo stopped updating is ignored."""
        got = [(e, v) for p in ("annual", "trailing") for e, v in d.get(p + k, {}).items()]
        e, v = max(got, default=(None, None), key=lambda x: x[0])
        return v if e and _days(e, last) <= 400 else None

    def now(k, end=None):
        both = {**d.get("annual" + k, {}), **d.get("quarterly" + k, {})}
        end = end or max(both, default=None)
        return both.get(end), end

    out["fcf_ttm"], out["sbc_ttm"] = ttm("FreeCashFlow"), ttm("StockBasedCompensation")
    if out["sbc_ttm"] is not None and out["sbc_ttm"] < 0:
        out["sbc_ttm"] = None
    eq, end = now("StockholdersEquity")
    ebit, pre, tax = ttm("OperatingIncome"), ttm("PretaxIncome"), ttm("TaxProvision")
    if eq is not None and ebit is not None and _days(end, last) <= 400:
        debt, cash = now("TotalDebt", end)[0], now("CashCashEquivalentsAndShortTermInvestments", end)[0]
        if cash is not None and (debt is not None or not d.get("quarterlyTotalDebt") and not d.get("annualTotalDebt")):
            rate = min(max(tax / pre, 0.0), 0.35) if tax is not None and pre and pre > 0 else 0.21
            out["nopat"], out["invested"] = ebit * (1 - rate), (debt or 0.0) - cash + eq
    n = share_counts(d)
    if n:
        new = max(n)
        old = [e for e in n if abs(_days(e, new) - 1095) <= 20]
        if old and n[old[0]] > 0:
            chg = (n[new] / n[old[0]] - 1) * 100
            out["shares_chg_3y"] = round(chg, 1) if abs(chg) <= 40 else None
    out["f_score"] = f_score(d)
    return out
