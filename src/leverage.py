"""Balance-sheet safety metrics from SEC EDGAR companyfacts (US GAAP, USD only).

Outputs per ticker: net_debt, ebitda_ttm, net_debt_ebitda, plus FCF, SBC, share-count change, ROIC, F-score.
Cache: data/leverage/{TICKER}.json (only the derived numbers). A ticker is re-fetched
when the EPS cache shows a periodic filing newer than the leverage cache.

Rule: no data -> None. EBITDA = operating income + D&A (not a reported line, so it is derived).
Banks / insurers / REITs are skipped by the pipeline (net debt / EBITDA is meaningless there).
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

from . import edgar
from .config import DATA

LEVERAGE_DIR = DATA / "leverage"
SCHEMA = 10
FORMS = {"10-K", "10-Q", "10-K/A", "10-Q/A"}
CURRENT_DAYS = 45       # a tag is up to date if its last period ends this close to the newest filing's
FY_ONLY_DAYS = 400      # tags given only once a year may lag by up to this much; anything older is abandoned


def _facts(gaap: dict, concept: str, instant: bool) -> list[dict]:
    rows = []
    for r in gaap.get(concept, {}).get("units", {}).get("USD", []):
        if r.get("form") not in FORMS or r.get("val") is None or not r.get("end"):
            continue
        if instant and r.get("start"):
            continue
        if not instant and not r.get("start"):
            continue
        rows.append(r)
    return rows


def _latest_instant(gaap: dict, concepts: list[str]) -> tuple[float, str] | None:
    """Most recent balance-sheet value across the concepts (latest end date wins; latest filing for ties)."""
    best = None
    for c in concepts:
        for r in _facts(gaap, c, True):
            key = (r["end"], r["filed"])
            if best is None or key > best[0]:
                best = (key, float(r["val"]))
    return (best[1], best[0][0]) if best else None


def _instant_at(gaap: dict, concepts: list[str], end: str) -> float | None:
    """Sum-free lookup: value of the first concept that has a fact at exactly `end`."""
    for c in concepts:
        vals = sorted((r for r in _facts(gaap, c, True) if r["end"] == end), key=lambda r: r["filed"])
        if vals:
            return float(vals[-1]["val"])
    return None


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def _by_freshness(gaap: dict, concepts: list[str], upto: str | None = None) -> list[str]:
    """Concepts ordered by most recent period end (ties keep priority order).

    Companies switch XBRL tags over the years (e.g. AMZN capex: PaymentsToAcquirePropertyPlantAndEquipment until 2017,
    PaymentsToAcquireProductiveAssets since). Taking the first tag that has ANY history silently uses years-old data.
    """
    def last(c: str) -> str:
        return max((r["end"] for r in _facts(gaap, c, False) if not upto or r["end"] <= upto), default="")
    return sorted(concepts, key=last, reverse=True)


def _newest_period(gaap: dict) -> str:
    """End of the newest period the company has reported (net income or operating cash flow, which everyone tags)."""
    return max((r["end"] for c in NET_INCOME + OCF for r in _facts(gaap, c, False)), default="")


def _ttm(gaap: dict, concepts: list[str], upto: str | None = None) -> tuple[float, bool] | None:
    """Trailing-twelve-month flow. Returns (value, is_fy_fallback).

    10-Q cash-flow / income facts are year-to-date, so TTM = last FY + current YTD - prior-year YTD.
    The freshest tag wins (see _by_freshness). A tag the company stopped using is skipped: GE last tagged operating
    income in 2014, and that figure must not pass for today's. One that is only behind by the quarters since the
    last annual report gives that fiscal year (is_fy_fallback = True).
    """
    newest = min(filter(None, [upto, _newest_period(gaap)]), default="")
    for c in _by_freshness(gaap, concepts, upto):
        rows = _facts(gaap, c, False)
        if not rows:
            continue
        # one value per (start, end): the latest-filed (accepts restatements)
        per: dict[tuple[str, str], float] = {}
        for r in sorted(rows, key=lambda r: r["filed"]):
            per[(r["start"], r["end"])] = float(r["val"])
        ends = sorted({e for (_, e) in per})
        if upto:
            ends = [e for e in ends if e <= upto]
        if not ends:
            continue
        latest_end = ends[-1]
        behind = _days(latest_end, newest) if newest else 0
        if behind > CURRENT_DAYS:
            last_fy = [(k, v) for k, v in per.items() if k[1] in ends and 350 <= _days(k[0], k[1]) <= 380
                       and _days(k[1], newest) <= FY_ONLY_DAYS]
            if last_fy:
                return max(last_fy, key=lambda kv: kv[0][1])[1], True
            continue
        cur = [(s, v) for (s, e), v in per.items() if e == latest_end]
        if not cur:
            continue
        s_cur, v_cur = max(cur, key=lambda sv: _days(sv[0], latest_end))
        span = _days(s_cur, latest_end)
        if 350 <= span <= 380:
            return v_cur, False
        # find the FY that ended just before this YTD started, and the prior-year YTD
        fy = [(k, v) for k, v in per.items() if 350 <= _days(k[0], k[1]) <= 380
              and 0 <= _days(k[1], s_cur) <= 10 + 1]
        py = [(k, v) for k, v in per.items()
              if abs(_days(k[1], latest_end) - 365) <= 10 and abs(_days(k[0], s_cur) - 365) <= 10]
        if fy and py:
            return fy[-1][1] + v_cur - py[-1][1], False
        # fallback: latest full fiscal year
        fys = sorted((k, v) for k, v in per.items() if 350 <= _days(k[0], k[1]) <= 380)
        if fys:
            return fys[-1][1], True
    return None


DEBT_TOTAL = ["LongTermDebt", "DebtLongtermAndShorttermCombinedAmount"]
DEBT_NONCURRENT = ["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations", "ConvertibleNotesPayableNoncurrent", "SeniorNotesNoncurrent"]
CASH = ["CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsAndShortTermInvestments"]
# Used only when none of CASH is tagged (e.g. GEV tags just the restricted-cash-inclusive line).
CASH_FALLBACK = ["CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"]
ST_INV = ["ShortTermInvestments", "MarketableSecuritiesCurrent", "AvailableForSaleSecuritiesDebtSecuritiesCurrent"]
EBIT = ["OperatingIncomeLoss"]
DA = ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
      "DepreciationAmortizationAndAccretionNet", "DepreciationAmortizationAndOther"]


OCF = ["NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"]
CAPEX = ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets", "PaymentsForCapitalImprovements",
         "PaymentsToAcquireOtherPropertyPlantAndEquipment"]      # the last one: LLY since 2022

NET_INCOME = ["NetIncomeLoss", "ProfitLoss"]

EQUITY = ["StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"]
TAX = ["IncomeTaxExpenseBenefit"]
PRETAX = ["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
          "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"]

SHARES = ["WeightedAverageNumberOfDilutedSharesOutstanding", "WeightedAverageNumberOfSharesOutstandingBasic"]


def share_change(gaap: dict) -> tuple[float | None, str | None]:
    """% change in annual weighted-average diluted shares, latest fiscal year vs 3 fiscal years earlier.

    Old years come from older 10-Ks and may not be split-adjusted, so |change| > 40% is dropped (flagged in the note).
    """
    for c in SHARES:
        per: dict[tuple[str, str], float] = {}
        for r in sorted(gaap.get(c, {}).get("units", {}).get("shares", []), key=lambda r: r.get("filed", "")):
            if r.get("form") not in {"10-K", "10-K/A"} or not r.get("start") or not r.get("end") or not r.get("val"):
                continue
            if 350 <= _days(r["start"], r["end"]) <= 380:
                per[(r["start"], r["end"])] = float(r["val"])
        if not per:
            continue
        ends = sorted(e for (_, e) in per)
        last = ends[-1]
        if _days(last, date.today().isoformat()) > 600:
            return None, "share count stale"
        old = [e for e in ends if abs(_days(e, last) - 3 * 365) <= 20]
        if not old:
            return None, "<3y share history"
        new_v = next(v for (st, e), v in per.items() if e == last)
        old_v = next(v for (st, e), v in per.items() if e == old[-1])
        chg = (new_v / old_v - 1) * 100
        if abs(chg) > 40:
            return None, f"share change {chg:+.0f}% looks like a split/merger; hidden"
        return round(chg, 1), None
    return None, "no share data"


SBC = ["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense"]
REVENUE = ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
           "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet"]


def _last_end(gaap: dict, c: str) -> str:
    return max((r["end"] for r in _facts(gaap, c, False)), default="")


def sbc_ttm(gaap: dict) -> tuple[float | None, str | None]:
    """Stock-based compensation in USD, trailing twelve months (cash-flow add-back).

    Sanity-checked against revenue (must be 0-100% of it) so a wrong tag is hidden rather than shown.
    Revenue concept: whichever tag has the most recent period (companies switch tags over the years).
    """
    sbc = _ttm(gaap, SBC)
    if sbc is None:
        return None, "no SBC data"
    revs = [(c, _last_end(gaap, c)) for c in REVENUE if _last_end(gaap, c)]
    if not revs:
        return None, "no revenue data"
    best = max(e for _, e in revs)
    rev = _ttm(gaap, [next(c for c, e in revs if e == best)])
    if rev is None or rev[0] <= 0:
        return None, "no revenue data"
    if _days(best, date.today().isoformat()) > 600:
        return None, "SBC data stale"
    pct = sbc[0] / rev[0] * 100
    if pct < 0 or pct > 100:
        return None, f"SBC {pct:.0f}% of revenue looks wrong; hidden"
    return round(sbc[0]), None


def fcf_ttm(gaap: dict) -> tuple[float | None, str | None]:
    """Free cash flow, trailing twelve months: operating cash flow minus capex (USD)."""
    ocf = _ttm(gaap, OCF)
    if ocf is None:
        return None, "no operating cash flow data"
    cap = _ttm(gaap, CAPEX)
    if cap is None and any(_facts(gaap, c, False) for c in CAPEX):
        return None, "capex tag no longer used"      # it has capex, we just can't see it: blank beats too high
    capex = cap[0] if cap is not None else 0.0   # never tagged capex: treat as zero
    if _days(max(_last_end(gaap, c) for c in OCF), date.today().isoformat()) > 600:
        return None, "cash flow data stale"
    return round(ocf[0] - capex), (None if cap is not None else "capex not tagged; FCF = OCF")


ASSETS = ["Assets"]
CUR_ASSETS = ["AssetsCurrent"]
CUR_LIAB = ["LiabilitiesCurrent"]
LT_DEBT = ["LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations", "LongTermDebt", "UnsecuredLongTermDebt"]
GROSS = ["GrossProfit"]
COGS = ["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold"]


def _fy(gaap: dict, concepts: list[str], end: str, unit: str = "USD") -> float | None:
    """Full-year flow (350-380 day period) ending exactly at `end`; latest-filed value wins."""
    for c in concepts:
        best = None
        for r in gaap.get(c, {}).get("units", {}).get(unit, []):
            if r.get("form") not in {"10-K", "10-K/A"} or r.get("end") != end or not r.get("start") or r.get("val") is None:
                continue
            if 350 <= _days(r["start"], end) <= 380 and (best is None or r["filed"] > best["filed"]):
                best = r
        if best:
            return float(best["val"])
    return None


def piotroski(gaap: dict) -> tuple[int | None, int, str | None]:
    """Piotroski F-score (0-9) from the two latest 10-K fiscal years. Returns (score, signals_evaluated, note).

    Signals (1 point each): ROA > 0; operating cash flow > 0; ROA up; cash flow > net income (accruals);
    long-term debt / assets down (or no debt both years); current ratio up; no more diluted shares than last year;
    gross margin up; asset turnover up. ROA = net income / year-end total assets (simplified).
    One missing signal is tolerated (score is then out of 8); two or more missing -> blank.
    """
    ends = sorted({r["end"] for r in gaap.get("NetIncomeLoss", {}).get("units", {}).get("USD", [])
                   if r.get("form") in {"10-K", "10-K/A"} and r.get("start") and 350 <= _days(r["start"], r["end"]) <= 380})
    if len(ends) < 2:
        return None, 0, "F-score: <2 fiscal years"
    t, p = ends[-1], ends[-2]
    if not 350 <= _days(p, t) <= 380:
        return None, 0, "F-score: fiscal years not consecutive"
    if _days(t, date.today().isoformat()) > 600:
        return None, 0, "F-score: data stale"

    def inst(concepts, end):
        return _instant_at(gaap, concepts, end)

    ni_t, ni_p = _fy(gaap, NET_INCOME, t), _fy(gaap, NET_INCOME, p)
    cfo_t, cfo_p = _fy(gaap, OCF, t), _fy(gaap, OCF, p)
    a_t, a_p = inst(ASSETS, t), inst(ASSETS, p)
    rev_t, rev_p = _fy(gaap, REVENUE, t), _fy(gaap, REVENUE, p)
    sh_t = _fy(gaap, SHARES, t, "shares")
    sh_p = _fy(gaap, SHARES, p, "shares")

    def gm(end, rev):
        if rev is None or rev <= 0:
            return None
        gp = _fy(gaap, GROSS, end)
        if gp is None:
            cogs = _fy(gaap, COGS, end)
            gp = rev - cogs if cogs is not None else None
        return gp / rev if gp is not None else None

    def ratio(a, b):
        return a / b if a is not None and b else None

    roa_t, roa_p = ratio(ni_t, a_t), ratio(ni_p, a_p)
    cr_t, cr_p = ratio(inst(CUR_ASSETS, t), inst(CUR_LIAB, t)), ratio(inst(CUR_ASSETS, p), inst(CUR_LIAB, p))
    # long-term debt: a missing tag counts as zero only if the company reports total assets that year. If only the earlier
    # year is missing, it may be a changed tag and not new debt, so the signal is left out.
    ld_t, ld_p = inst(LT_DEBT, t), inst(LT_DEBT, p)
    lev_t = ratio(ld_t if ld_t is not None else (0.0 if a_t else None), a_t)
    lev_p = None if ld_p is None and ld_t else ratio(ld_p if ld_p is not None else (0.0 if a_p else None), a_p)
    gm_t, gm_p = gm(t, rev_t), gm(p, rev_p)
    at_t, at_p = ratio(rev_t, a_t), ratio(rev_p, a_p)

    def sig(cond):
        return None if cond is None else int(cond)

    signals = [
        sig(roa_t > 0) if roa_t is not None else None,
        sig(cfo_t > 0) if cfo_t is not None else None,
        sig(roa_t > roa_p) if roa_t is not None and roa_p is not None else None,
        sig(cfo_t > ni_t) if cfo_t is not None and ni_t is not None else None,
        sig(lev_t < lev_p or (lev_t == 0 and lev_p == 0)) if lev_t is not None and lev_p is not None else None,
        sig(cr_t > cr_p) if cr_t is not None and cr_p is not None else None,
        sig(sh_t <= sh_p) if sh_t is not None and sh_p is not None else None,
        sig(gm_t > gm_p) if gm_t is not None and gm_p is not None else None,
        sig(at_t > at_p) if at_t is not None and at_p is not None else None,
    ]
    have = [s for s in signals if s is not None]
    if len(have) < 8:
        return None, len(have), f"F-score: only {len(have)} of 9 signals available"
    note = None if len(have) == 9 else "F-score out of 8 (one signal unavailable)"
    return sum(have), len(have), note


def _latest_cash(gaap: dict) -> tuple[float, str] | None:
    """Latest cash value. The restricted-cash-inclusive line is used only when the plain one is missing or was
    abandoned (LULU last tagged plain cash in Feb 2019)."""
    a, b = _latest_instant(gaap, CASH), _latest_instant(gaap, CASH_FALLBACK)
    if a and b:
        return b if _days(a[1], b[1]) > 120 else a
    return a or b


def _current_debt(gaap: dict, end: str) -> float:
    """Debt due within a year: the all-in line if tagged, else current part of long-term debt + short-term borrowings."""
    total = _instant_at(gaap, ["DebtCurrent"], end)
    if total is not None:
        return total
    long_part = _instant_at(gaap, ["LongTermDebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent"], end) or 0.0
    short = _instant_at(gaap, ["ShortTermBorrowings"], end) or 0.0
    # Some filers put the current part of long-term debt inside "ShortTermBorrowings" (AMAT 1,299 incl. 1,200; ADI 1,681
    # incl. 1,343), others keep them apart (RTX 210 + 5,679; ETN 1,594 + 710). Just above it = included: don't count twice.
    if long_part <= short <= 1.5 * long_part:
        return short
    return long_part + short


def _tax_rate(gaap: dict, end: str) -> float:
    """Tax rate 0-35% from tax and pretax income over the SAME period (21% if unknown)."""
    tax, pre = _ttm(gaap, TAX, end), _ttm(gaap, PRETAX, end)
    if tax and pre and tax[1] != pre[1]:      # one of them is annual only: use the last fiscal year for both
        fys = sorted({r["end"] for c in PRETAX for r in _facts(gaap, c, False)
                      if r["end"] <= end and 350 <= _days(r["start"], r["end"]) <= 380})
        t, p = (_fy(gaap, TAX, fys[-1]), _fy(gaap, PRETAX, fys[-1])) if fys else (None, None)
        tax, pre = (t, True) if t is not None else None, (p, True) if p is not None else None
    if tax is None or pre is None or pre[0] <= 0:
        return 0.21
    return min(max(tax[0] / pre[0], 0.0), 0.35)


def set_roic(out: dict, ebit: float) -> None:
    """ROIC = EBIT x (1 - tax rate) / (net debt + equity)."""
    out["roic"], out["roic_note"] = None, None
    out["nopat"] = None if out["invested"] is None else round(ebit * (1 - out["tax_rate"]))
    if out["invested"] is None or out["invested"] <= 0:
        out["roic_note"] = "invested capital <= 0"
        return
    roic = ebit * (1 - out["tax_rate"]) / out["invested"] * 100
    if -100 < roic < 200:
        out["roic"] = round(roic, 1)
    else:
        out["roic_note"] = "ROIC out of range; hidden"


def compute(facts_json: dict) -> dict:
    gaap = facts_json.get("facts", {}).get("us-gaap", {})
    out = {"schema": SCHEMA, "net_debt": None, "ebitda_ttm": None, "net_debt_ebitda": None,
           "balance_date": None, "note": None,
           "shares_chg_3y": None, "shares_note": None, "sbc_ttm": None, "sbc_note": None, "fcf_ttm": None, "fcf_note": None, "roic": None, "roic_note": None,
           "f_score": None, "f_signals": 0, "f_note": None,
           "invested": None, "tax_rate": None, "nopat": None}      # invested and nopat: the two halves of ROIC, added up for funds (src/etf.py)
    if not gaap:
        out["note"] = "no US-GAAP data"
        return out

    out["shares_chg_3y"], out["shares_note"] = share_change(gaap)
    out["sbc_ttm"], out["sbc_note"] = sbc_ttm(gaap)
    out["fcf_ttm"], out["fcf_note"] = fcf_ttm(gaap)
    out["f_score"], out["f_signals"], out["f_note"] = piotroski(gaap)

    # --- debt (latest balance sheet) ---
    tot = _latest_instant(gaap, DEBT_TOTAL)
    nc = _latest_instant(gaap, DEBT_NONCURRENT)
    anchor = max((x for x in (tot, nc) if x), key=lambda x: x[1], default=None)
    if anchor is None:
        # no long-term debt tagged: treat as zero only if some balance-sheet cash is reported
        cash0 = _latest_cash(gaap)
        if cash0 is None:
            out["note"] = "no debt/cash data"
            return out
        end = cash0[1]
        debt = _current_debt(gaap, end)
    else:
        end = anchor[1]
        # "Total" tags often leave out short-term borrowings, so take the larger of the total and the sum of the parts.
        parts = nc[0] + _current_debt(gaap, end) if nc and nc[1] == end else 0.0
        debt = max(tot[0] if tot and tot[1] == end else 0.0, parts)
    cash_latest = _latest_cash(gaap)
    if cash_latest and _days(end, cash_latest[1]) > 120:
        if anchor is not None and anchor[0] == 0:
            # Debt tags went stale but the last value reported was zero (filers stop tagging nil items,
            # e.g. TER after repaying its convertibles): debt-free, so use the latest balance sheet.
            end = cash_latest[1]
            debt = _current_debt(gaap, end)
        else:
            out["note"] = "debt not tagged in latest filing"
            return out
    newest = _newest_period(gaap)
    if newest and _days(end, newest) > 120:
        out["note"] = "balance sheet figures out of date"
        return out
    cash = _instant_at(gaap, CASH, end)
    if cash is None:
        cash = _instant_at(gaap, CASH_FALLBACK, end)
    if cash is None:
        out["note"] = "no cash value at balance date"
        return out
    cash += _instant_at(gaap, ST_INV, end) or 0.0
    net_debt = debt - cash
    out["net_debt"] = round(net_debt)
    out["balance_date"] = end

    # --- EBITDA (TTM) ---
    ebit = _ttm(gaap, EBIT, end)
    da = _ttm(gaap, DA, end)
    fy_basis = False
    if ebit is not None and da is not None:
        ebitda = ebit[0] + da[0]
        fy_basis = ebit[1] or da[1]
        out["ebitda_ttm"] = round(ebitda)
        if ebitda > 0:
            out["net_debt_ebitda"] = round(net_debt / ebitda, 2)
        else:
            out["note"] = "negative EBITDA"
    else:
        out["note"] = "EBITDA inputs missing"
    # --- ROIC (pipeline.py fills it with Yahoo's operating income when the SEC data has none) ---
    eq = _instant_at(gaap, EQUITY, end)
    if eq is not None:
        out["invested"], out["tax_rate"] = round(net_debt + eq), round(_tax_rate(gaap, end), 4)
    if ebit is not None and eq is not None:
        set_roic(out, ebit[0])
    else:
        out["roic_note"] = "no equity/EBIT data"
    if fy_basis:
        out["note"] = ((out["note"] + "; ") if out["note"] else "") + "EBITDA on last fiscal year"
    return out


def get(ticker: str, eps: dict | None, cik_map: dict[str, int], log=print) -> dict | None:
    """Cached leverage metrics; re-derived when EDGAR has a newer periodic filing than the cache."""
    cik = cik_map.get(ticker.upper())
    if cik is None:
        return None
    path = LEVERAGE_DIR / f"{ticker.upper()}.json"
    cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    latest = (eps or {}).get("latest_filing") or ""
    if cached and cached.get("schema") == SCHEMA and cached.get("latest_filing", "") >= latest:
        return cached
    r = edgar._get(edgar.FACTS_URL.format(cik=cik))
    if r.status_code == 404:
        return None
    data = compute(r.json())
    data.update({"ticker": ticker.upper(), "latest_filing": latest,
                 "fetched": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    LEVERAGE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return data


def cached(ticker: str) -> dict | None:
    path = LEVERAGE_DIR / f"{ticker.upper()}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
