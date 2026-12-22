"""How far the price is from its 20-month moving average, now and at its highest ever.

The average on any day = the last 19 completed months' closing prices plus that day's price, divided by 20 (what a monthly
chart shows). Uses closing prices, adjusted for splits but not for dividends.

The daily price cache only goes back 11 years, so the highest-ever figure needs one download of the full history per stock.
Its result is kept in data/ma20_peak.json (a percentage does not change when a stock splits); the daily cache covers
everything since.
"""
from __future__ import annotations

import json
from datetime import date

import pandas as pd

from .config import DATA

PEAK_FILE = DATA / "ma20_peak.json"
MONTHS = 20
JUMP = 1.8      # a one-day move this big that reverses the next day is a bad quote; a live price this far off is a split


def clean(close: pd.Series) -> pd.Series:
    """Closes without blanks, zeros, or one-day spikes that vanish the next day."""
    s = pd.to_numeric(close, errors="coerce").dropna()
    s = s[s > 0]
    up, back = s / s.shift(1), s / s.shift(-1)
    return s[~(((up > JUMP) & (back > JUMP)) | ((up < 1 / JUMP) & (back < 1 / JUMP)))]


def extension(close: pd.Series) -> pd.Series:
    """% above (+) or below (-) the 20-month average for each day that has 19 earlier months of prices."""
    if close.empty:
        return pd.Series(dtype=float)
    month = close.index.to_period("M")
    earlier = close.groupby(month).last().rolling(MONTHS - 1).sum().shift(1)
    avg = (earlier.reindex(month).to_numpy() + close) / MONTHS
    return ((close / avg - 1) * 100).dropna()


def peak(close: pd.Series) -> dict | None:
    """{pct, date, since} of the highest extension; `since` is the first day of price history. None if too short."""
    ext = extension(close)
    if ext.empty:
        return None
    return {"pct": round(float(ext.max()), 1), "date": ext.idxmax().date().isoformat(),
            "since": close.index[0].date().isoformat()}


def _full_history(symbol: str) -> pd.Series:
    import yfinance as yf

    df = yf.Ticker(symbol).history(period="max", auto_adjust=False)
    s = df["Close"]
    s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
    return s[s.index < pd.Timestamp(date.today())]


def load_peaks() -> dict:
    try:
        return json.loads(PEAK_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def refresh_peaks(px: dict[str, pd.DataFrame], fetch=_full_history, log=print) -> dict:
    """Full-history peaks, downloading only stocks not done yet. Stocks under 20 months old are skipped: the daily cache
    already holds all their history. A failed download is simply tried again on the next run."""
    peaks, failed = load_peaks(), []
    todo = [y for y, p in px.items() if y not in peaks and not p.empty and not extension(clean(p["Close"])).empty]
    for y in todo:
        try:
            got = peak(clean(fetch(y)))
            if got is None:
                raise ValueError("history too short")
            peaks[y] = got
        except Exception as e:
            failed.append(f"{y} ({type(e).__name__})")
    if len(todo) > len(failed):
        PEAK_FILE.write_text(json.dumps(peaks, indent=0, sort_keys=True), encoding="utf-8")
    log(f"[ma20] full price history: {len(todo) - len(failed)} downloaded, {len(failed)} failed {' '.join(failed)}".rstrip())
    return peaks


def cells(px: pd.DataFrame, price: float | None, is_live: bool, day, full: dict | None) -> dict:
    """The dashboard's figures. `price` is today's (`day`) if is_live, otherwise it is just the last close in `px`."""
    out = {"ma20_pct": None, "ma20_peak_pct": None, "ma20_peak_date": None, "ma20_since": None, "ma20_blank": None}
    close = clean(px["Close"]) if not px.empty else pd.Series(dtype=float)
    if len(close):
        close = close[close.index < pd.Timestamp(day)]
    if not len(close) or not price:
        return {**out, "ma20_blank": "no data"}
    odd = is_live and not 1 / JUMP < price / close.iloc[-1] < JUMP
    if is_live and not odd:
        close = pd.concat([close, pd.Series([float(price)], index=[pd.Timestamp(day)])])
    best = peak(close)
    if best is None:
        return {**out, "ma20_blank": "under 20 months"}
    if full:
        best = {**(full if full["pct"] >= best["pct"] else best), "since": min(full["since"], best["since"])}
    if odd:         # the history is not adjusted for a split until the next day
        out["ma20_blank"] = "price jump"
    else:
        out["ma20_pct"] = round(float(extension(close).iloc[-1]), 1)
    out["ma20_since"] = best["since"]
    if best["pct"] > 0:
        out["ma20_peak_pct"], out["ma20_peak_date"] = best["pct"], best["date"]
    return out
