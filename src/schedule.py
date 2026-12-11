"""Run-time gating for the GitHub Actions cron.

GitHub cron is UTC and best-effort, so the workflow fires at BOTH 13:15 and
14:15 UTC (= 9:15 ET in summer / winter respectively). The firing that lands at
8:15 ET is too early and exits. GitHub can also deliver a firing many hours late;
a run that starts any time after 9:45 ET still produces today's table, using
the 9:45 ET price recovered from Yahoo's 1-minute bars. After 16:05 ET a trading day
gets an AFTER-CLOSE table instead (16:00 close price, session "close"), which replaces
the 9:45 one in latest.json. A run that arrives the next morning (or on a weekend)
rebuilds the previous trading day's close table if it was missed.
"""
from __future__ import annotations

import time as _time
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .config import DATA

NY = ZoneInfo("America/New_York")
TARGET = time(9, 45)
WINDOW_START = time(8, 50)   # earlier than this: it's the wrong-DST firing (8:15 ET)
CLOSE_WINDOW_START = time(16, 5)   # from here a trading day gets the after-close run instead
CLOSE_TARGET = time(16, 30)  # run start for the close table: official close + auction prints are settled and
                             # Yahoo's final 16:00 bar is in; later than ~17:00 only adds earnings-release noise
CLOSE_PRICE = time(16, 0)    # price used for the close table
CATCHUP_DAYS = 4             # missed close can be rebuilt from 1-minute bars (Yahoo keeps ~7 days)


def is_trading_day(d: date) -> bool:
    import pandas_market_calendars as mcal

    nyse = mcal.get_calendar("NYSE")
    return not nyse.schedule(start_date=d, end_date=d).empty


def _latest() -> dict:
    import json

    path = DATA.parent / "docs" / "data" / "latest.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def done_sessions(d: date) -> set[str]:
    """Sessions ('open', 'close') a real (non-forced) run has already produced for d.
    A close table also covers 'open'. Old files without a session field count as 'open'."""
    latest = _latest()
    if latest.get("date") != d.isoformat() or latest.get("forced", False):
        return set()
    return {"open", "close"} if latest.get("session") == "close" else {"open"}


def already_ran(d: date) -> bool:
    return bool(done_sessions(d))


def prev_trading_day(d: date, trading_check=is_trading_day) -> date:
    p = d - timedelta(days=1)
    while not trading_check(p):
        p -= timedelta(days=1)
    return p


@dataclass
class Plan:
    mode: str          # 'open' (9:45 ET prices) or 'close' (4:00 PM ET prices)
    day: date          # NY date the table is for (may be a past day when catching up)
    why: str

    @property
    def target(self) -> time:
        return TARGET if self.mode == "open" else CLOSE_TARGET


def plan(now: datetime, done=done_sessions, trading_check=is_trading_day) -> "Plan | str":
    """A Plan to run, or a string saying why there is nothing to do."""
    now = now.astimezone(NY)
    stamp = now.strftime("%Y-%m-%d %H:%M %Z")
    d, t = now.date(), now.time()
    trading = trading_check(d)

    if trading and t >= CLOSE_WINDOW_START:
        if "close" in done(d):
            return (f"{stamp}: today's after-close table already exists, exiting")
        why = (f"will wait until {CLOSE_TARGET:%H:%M} ET" if t < CLOSE_TARGET
               else f"already past {CLOSE_TARGET:%H:%M} ET (late start), using the 16:00 ET close")
        return Plan("close", d, f"{stamp}: after-close run, {why}")

    if trading and t >= WINDOW_START:
        if done(d):
            return (f"{stamp}: today's table already exists, exiting")
        why = (f"will wait until {TARGET:%H:%M} ET" if t < TARGET
               else f"already past {TARGET:%H:%M} ET (late start), using the {TARGET:%H:%M} ET price")
        return Plan("open", d, f"{stamp}: trading day, {why}")

    # Not a trading day, or before 8:50 ET: catch up on the last trading day's close if a delayed or
    # dropped cron meant it was never published (GitHub has delivered cron runs ~15 h late).
    p = prev_trading_day(d, trading_check)
    if (d - p).days <= CATCHUP_DAYS:
        if "close" not in done(p):
            return Plan("close", p, f"{stamp}: catch-up, {p} has no after-close table yet")
        return (f"{stamp}: nothing to catch up ({p} close table exists), exiting")
    return (f"{stamp}: not an NYSE trading day, exiting")


def should_run(now: datetime, done=done_sessions, trading_check=is_trading_day) -> tuple[bool, str]:
    pl = plan(now, done, trading_check)
    return (True, pl.why) if isinstance(pl, Plan) else (False, pl)


def price_asof(day: date, mode: str = "open") -> datetime:
    """The moment prices are taken: 9:45:00 ET ('open') or 16:00:00 ET ('close') of the table's date,
    even if this run started late (the 1-minute bars still hold those prices)."""
    return datetime.combine(day, TARGET if mode == "open" else CLOSE_PRICE, tzinfo=NY)


def wait_until_target(now: datetime, sleep=_time.sleep, clock=None, target_time: time = TARGET) -> datetime:
    """Sleep until target_time (default 9:45:00 ET) today (no-op if already past). Returns the time reached."""
    clock = clock or (lambda: datetime.now(NY))
    now = now.astimezone(NY)
    target = datetime.combine(now.date(), target_time, tzinfo=NY)
    while True:
        remaining = (target - clock()).total_seconds()
        if remaining <= 0:
            return clock()
        sleep(min(remaining, 30))
