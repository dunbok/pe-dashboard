"""Daily run.

    python -m src.run                  # normal run
    python -m src.run --only NVDA,TSM  # subset (testing)
    python -m src.run --force          # skip the trading-day / time checks (testing)

Time logic (from 8:00 ET a run sleeps until 9:35 ET; after-close run at 16:10 ET, NYSE calendar) lives in src/schedule.py.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime

from . import health, pipeline, watchlist


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated Yahoo symbols (testing)")
    ap.add_argument("--force", action="store_true", help="skip the trading-day and time checks")
    ap.add_argument("--close", action="store_true", help="with --force: build the after-close (16:00 ET) table")
    ap.add_argument("--no-wait", action="store_true", help="don't sleep until the snapshot time")
    args = ap.parse_args()

    from . import schedule
    now = datetime.now(pipeline.NY)
    mode, day = ("close" if args.close else "open"), now.date()
    if args.force:
        print("[schedule] --force: skipping trading-day / time checks")
    else:
        pl = schedule.plan(now)
        if not isinstance(pl, schedule.Plan):
            print(f"[schedule] {pl}")
            return 0
        print(f"[schedule] {pl.why}")
        mode, day = pl.mode, pl.day

    name, symbols = watchlist.build()
    kept = [s for s in symbols if s.keep]
    if args.only:
        want = {x.strip().upper() for x in args.only.split(",")}
        kept = [s for s in kept if s.yahoo.upper() in want]
    print(f'[watchlist] "{name}": {len(kept)} stocks')

    preps = pipeline.prepare(kept)

    if args.force or args.no_wait:
        asof = datetime.now(pipeline.NY)
    else:
        if day == now.date():
            schedule.wait_until_target(now, target_time=schedule.TARGET if mode == "open" else schedule.CLOSE_TARGET)
        asof = schedule.price_asof(day, mode)   # 9:35:00 / 16:00:00 ET, also when this run started late
    print(f"[run] fetching prices as of {asof:%Y-%m-%d %H:%M:%S %Z}")
    live = pipeline.live_prices([p.sym.yahoo for p in preps], asof, "open" if mode == "open" else "close")
    rows = pipeline.finalize(preps, live, asof)
    # A test run (forced / subset / no wait) must never count as today's real run.
    forced = args.force or args.no_wait or bool(args.only)
    for r in rows:                              # logged only: a known quirk, not a daily banner on the page
        for m in health.scrub_means(r):
            print(f"[health] {r['ticker']}: {m}")
    severe, warns = health.check(rows, asof.date().isoformat(), subset=bool(args.only))
    for w in warns:
        print(f"[health] warning: {w}")
    if severe and not forced:
        for w in severe:
            print(f"[health] SEVERE: {w}", file=sys.stderr)
        print("[health] aborting: not publishing today's data", file=sys.stderr)
        return 1
    pipeline.write_outputs(rows, preps, asof, forced=forced, warnings=[f"SEVERE: {w}" for w in severe] + warns, session=mode)
    if not args.only:
        try:                                    # SPY benchmark row; must never break the stock table
            from . import benchmark
            benchmark.run(asof, forced=forced)
        except Exception as e:
            print(f"[benchmark] skipped: {type(e).__name__}: {e}")
        try:                                    # ETF section (after the benchmark: SPY reuses its figures)
            from . import etf
            etf.daily(rows, asof, forced=forced)
        except Exception as e:
            print(f"[etf] skipped: {type(e).__name__}: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
