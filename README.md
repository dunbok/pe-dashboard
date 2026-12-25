# P/E Dashboard

Daily valuation table for the stocks in the TradingView "Stocks" watchlist, published at
**https://dunbok.github.io/pe-dashboard/**. Built every NYSE trading day by GitHub Actions: a morning
table with 9:35 AM ET prices, then a closing table with 4:00 PM ET prices. GitHub often starts updates late, so a table can
appear later than that; its prices are still from those times.

See the original plan for the full spec. How it works:

| Piece | File |
|---|---|
| Watchlist scrape, symbol mapping, equity filter | `src/watchlist.py`, `symbol_overrides.json` |
| SEC EDGAR GAAP EPS cache | `src/edgar.py` -> `data/eps_edgar/` |
| Prices + splits + FX | `src/prices.py` -> `data/prices/` |
| Trailing P/E history (point-in-time, split-adjusted) | `src/trailing.py` |
| Alpha Vantage adjusted EPS, 25 calls/day budget | `src/alphavantage.py` -> `data/eps_av/`, `data/av_backfill_state.json` |
| Approximate forward P/E history | `src/forward.py` |
| ETF section: the Stocks tab's columns worked out from fund holdings (weekly), moved with the price (daily) | `src/etf.py`, `src/etf_holdings.py`, `src/yahoo_fin.py`, `.github/workflows/etf-weekly.yml` -> `data/etf_calc.json`, `docs/data/etfs.json` |
| Table assembly | `src/pipeline.py` -> `data/daily/*.csv`, `data/fwd_pe_history.csv`, `docs/data/` |
| Run-time gating (DST-safe, NYSE calendar, waits for 9:35 or 16:10 ET) | `src/schedule.py`, `tests/test_schedule.py` |
| Dashboard | `docs/index.html` |
| Workflow | `.github/workflows/daily.yml` |
| Publishing (up to 3 tries; later runs publish if the live site is behind) | `.github/actions/publish/action.yml`, `src/publish_check.py`, `tests/test_publish_check.py` |

## The quality filter

"Passes quality gate" checks four measures: ROIC of at least 12%, free cash flow yield after stock-based pay above 0,
net debt / EBITDA below 3, and an F-score of at least 6.

- **Pass**: all four are available and good.
- **Not scored**: every available measure is good, but some are missing (common for non-US companies). The stock stays in
  the list with a tag such as "1 of 4 checked".
- **Hidden**: any measure misses its limit, or none of the four is available (ETFs, banks). A line above the
  table counts how many of these match your other filters.

`python tests/test_quality_gate.py` checks these rules using the page's own code (needs Node.js).

## Run locally

```powershell
pip install -r requirements.txt
$env:SEC_USER_AGENT = "pe-dashboard you@example.com"      # required by the SEC
$env:ALPHAVANTAGE_API_KEY = "..."
python -m src.run --force --only NVDA,AAPL                # test run (flagged as a test, never blocks the real run)
python tests/test_schedule.py                             # cron / DST / holiday simulations
python tests/test_column_groups.py                        # column theme headings (needs Node.js)
python tests/test_new_today.py                            # "new today" tag rules (needs Node.js)
```

## Repo settings it relies on

- Secrets: `ALPHAVANTAGE_API_KEY`, `SEC_USER_AGENT`
- Pages source: **GitHub Actions**
- GitHub disables scheduled workflows after 60 days without repository activity. The daily data commits normally
  count, but if the schedule ever stops, re-enable it from the Actions tab.
