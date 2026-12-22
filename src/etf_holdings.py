"""ETF P/E worked out from what a fund holds (used by src/etf.py).

Holdings: the fund's own quarterly N-PORT filing with the SEC (public, from late 2019 on).
P/E of the fund = market value of its holdings / earnings of its holdings. Loss-making holdings count (as negative
earnings), as they do in an index P/E. Holdings we cannot price or have no EPS for are left out of both sides, and the
share of the fund they make up is reported as missing coverage.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import quote

import pandas as pd

from . import edgar

MF_TICKERS_URL = "https://www.sec.gov/files/company_tickers_mf.json"
FILINGS_URL = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={series}&type=NPORT-P"
               "&dateb=&owner=include&count=100&output=atom")
SEARCH_URL = "https://efts.sec.gov/LATEST/search-index?q={name}&forms=NPORT-P"
DOC_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/primary_doc.xml"

# Same company, several share classes: the class whose price goes with the EPS the SEC data gives.
TICKER_FIX = {"BRK-A": "BRK-B"}
NAME_FIX = {"CRH": "CRH"}        # the SEC's title for CRH spells out "PUBLIC LTD CO"
_SUFFIX = re.compile(r"\b(INC|INCORPORATED|CORP|CORPORATION|CO|COS|COMPANY|COMPANIES|LTD|LIMITED|PLC|LLC|LP|NV|SA|AG|THE|"
                     r"HOLDINGS?|GROUP|TRUST|CLASS [A-Z]|CL [A-Z]|SERIES [A-Z]|NEW|REIT)\b")


@dataclass
class Holding:
    name: str
    value: float          # USD at the report date
    isin: str | None = None
    ticker: str | None = None


def norm(name: str) -> str:
    n = re.sub(r"[/\\]\s*[A-Z]{2,3}\b\s*[/\\]?", " ", name.upper()).replace("&", " AND ")
    n = re.sub(r"[.']", "", n)
    n = re.sub(r"[^A-Z0-9 ]", " ", n)
    n = re.sub(r"\bAND\b", " ", _SUFFIX.sub(" ", n))
    return re.sub(r"\s+", "", n)


def parse_nport(xml: bytes | str) -> tuple[str, list[Holding]]:
    """-> (report date, long equity holdings)."""
    root = ET.fromstring(xml)
    for el in root.iter():                      # namespaces differ between filer agents
        el.tag = el.tag.split("}")[-1]
    date = root.findtext(".//repPdDate")
    out = []
    for h in root.iter("invstOrSec"):
        cat = h.findtext("assetCat") or ""
        if cat not in ("EC", "EP") or (h.findtext("payoffProfile") or "Long") != "Long":
            continue
        if (h.findtext("curCd") or "USD") != "USD" and not h.findtext("valUSD"):
            continue
        ids = h.find("identifiers")
        get = lambda t: (ids.find(t).get("value") if ids is not None and ids.find(t) is not None else None)
        out.append(Holding((h.findtext("name") or h.findtext("title") or "").strip(), float(h.findtext("valUSD") or 0),
                           get("isin"), get("ticker")))
    return date, [h for h in out if h.value > 0]


def series_ids() -> dict[str, tuple[int, str]]:
    """Fund ticker -> (trust CIK, series id)."""
    raw = edgar._get(MF_TICKERS_URL).json()
    f = raw["fields"]
    ci, si, ti = f.index("cik"), f.index("seriesId"), f.index("symbol")
    return {str(r[ti]).upper(): (int(r[ci]), r[si]) for r in raw["data"] if r[ti]}


def filings(series: str) -> list[str]:
    """Accession numbers of the fund's N-PORT filings, newest first."""
    text = edgar._get(FILINGS_URL.format(series=series)).text
    return list(dict.fromkeys(re.findall(r"<accession-number>([\d-]+)</accession-number>", text)))


def find_by_name(fund: str) -> tuple[int, list[str]]:
    """(trust CIK, [newest N-PORT]) for a fund missing from the SEC's ticker list, by its exact name."""
    hits = edgar._get(SEARCH_URL.format(name=quote(f'"{fund}"'))).json()["hits"]["hits"]
    for h in sorted(hits, key=lambda h: h["_source"].get("period_ending") or "", reverse=True)[:12]:
        acc, cik = h["_id"].split(":")[0], int(h["_source"]["ciks"][0])
        xml = edgar._get(DOC_URL.format(cik=cik, acc=acc.replace("-", ""))).text
        name = re.search(r"<seriesName>([^<]*)</seriesName>", xml)
        if name and norm(name.group(1)) == norm(fund):
            return cik, [acc]
    raise LookupError(f"no holdings report found for {fund} ({len(hits)} search results)")


def load(cik: int, accession: str) -> tuple[str, list[Holding]]:
    r = edgar._get(DOC_URL.format(cik=cik, acc=accession.replace("-", "")))
    r.raise_for_status()
    return parse_nport(r.content)


def name_map(raw_tickers: dict) -> dict[str, str]:
    """Normalised SEC company name -> Yahoo-style ticker (SEC lists the main share class first)."""
    out: dict[str, str] = {}
    for v in raw_tickers.values():
        out.setdefault(norm(v["title"]), v["ticker"].upper())
    # Second chance for "SCHWAB CHARLES CORP" vs "Charles Schwab Corp": same letters in another order.
    for k, t in list(out.items()):
        if len(k) >= 7:
            out.setdefault("~" + "".join(sorted(k)), t)
    return {**out, **NAME_FIX}


def match(h: Holding, names: dict[str, str], tickers) -> str | None:
    t = (h.ticker or "").upper().replace(".", "-").replace("/", "-")
    n = norm(h.name)
    t = t if t in tickers else names.get(n) or names.get("~" + "".join(sorted(n)))
    return TICKER_FIX.get(t, t)


def aggregate(shares: dict[str, float], price: dict[str, float], eps: dict[str, float]) -> float | None:
    """Fund P/E = value / earnings over the holdings that have both. None when earnings are not positive."""
    ok = [t for t in shares if price.get(t) and eps.get(t) is not None and pd.notna(price[t]) and pd.notna(eps[t])]
    val, earn = sum(shares[t] * price[t] for t in ok), sum(shares[t] * eps[t] for t in ok)
    return val / earn if ok and earn > 0 else None
