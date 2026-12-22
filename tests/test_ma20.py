"""Distance from the 20-month moving average: the sum, the highest ever, full history, and the reasons for blanks."""
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src import ma20, pipeline, watchlist  # noqa: E402


def monthly(values, start="2020-01"):
    idx = pd.period_range(start, periods=len(values), freq="M").to_timestamp("M").normalize()
    return pd.DataFrame({"Close": [float(v) for v in values], "Split": 0.0}, index=idx)


def test_now_uses_19_month_ends_plus_todays_price():
    c = ma20.cells(monthly([100] * 19), 120.0, True, "2021-08-10", None)
    assert c["ma20_pct"] == 18.8                       # average = (19*100 + 120) / 20 = 101
    assert (c["ma20_peak_pct"], c["ma20_peak_date"]) == (18.8, "2021-08-10")


def test_earlier_days_of_this_month_are_not_counted_twice():
    px = monthly([100] * 19)
    px.loc[pd.Timestamp("2021-08-03")] = [150.0, 0.0]
    c = ma20.cells(px, 120.0, True, "2021-08-10", None)
    assert c["ma20_pct"] == 18.8
    assert (c["ma20_peak_pct"], c["ma20_peak_date"]) == (46.3, "2021-08-03")   # 150 / 102.5


def test_needs_20_months():
    c = ma20.cells(monthly([100] * 18), 120.0, True, "2021-07-10", None)
    assert (c["ma20_pct"], c["ma20_peak_pct"], c["ma20_blank"]) == (None, None, "under 20 months")


def test_older_peak_from_full_history_wins_and_a_new_high_replaces_it():
    full = {"pct": 90.0, "date": "2000-03-01", "since": "1990-01-02"}
    c = ma20.cells(monthly([100] * 19), 120.0, True, "2021-08-10", full)
    assert (c["ma20_peak_pct"], c["ma20_peak_date"], c["ma20_since"]) == (90.0, "2000-03-01", "1990-01-02")
    c = ma20.cells(monthly([100] * 19), 120.0, True, "2021-08-10", {**full, "pct": 5.0})
    assert (c["ma20_peak_pct"], c["ma20_since"]) == (18.8, "1990-01-02")


def test_never_above_is_blank():
    c = ma20.cells(monthly(range(100, 75, -1)), 70.0, True, "2022-02-10", None)
    assert c["ma20_pct"] < 0 and c["ma20_peak_pct"] is None


def test_split_day_is_blank_not_a_crash():
    c = ma20.cells(monthly([100] * 25), 12.5, True, "2022-02-10", None)
    assert (c["ma20_pct"], c["ma20_blank"]) == (None, "price jump")


def test_last_close_is_not_added_twice_and_later_days_are_ignored():
    px = monthly([100] * 19 + [120])
    assert ma20.cells(px, 120.0, False, "2021-09-01", None)["ma20_pct"] == 18.8
    px.loc[pd.Timestamp("2021-09-02")] = [500.0, 0.0]
    assert ma20.cells(px, 120.0, False, "2021-09-01", None)["ma20_peak_pct"] == 18.8


def test_one_day_bad_quote_is_ignored():
    px = monthly([100] * 25)
    px.loc[pd.Timestamp("2021-12-15")] = [900.0, 0.0]
    assert ma20.peak(ma20.clean(px.sort_index()["Close"]))["pct"] == 0.0


def test_full_history_downloaded_once_and_failures_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(ma20, "PEAK_FILE", tmp_path / "p.json")
    px = {"A": monthly([100] * 30), "B": monthly([100] * 30), "NEW": monthly([100] * 5)}
    asked = []

    def fetch(y):
        asked.append(y)
        if y == "B":
            raise OSError("down")
        return monthly([100] * 20 + [200] + [100] * 20, "1995-01")["Close"]
    assert set(ma20.refresh_peaks(px, fetch, log=lambda *_: None)) == {"A"}
    ma20.refresh_peaks(px, fetch, log=lambda *_: None)
    assert asked == ["A", "B", "B"]


def test_daily_run_row_carries_it():
    p = pipeline.Prep(watchlist.Symbol("T:X", None, "X"), {}, None, monthly([100] * 19), {}, {})
    row = pipeline.finalize([p], {"X": (120.0, "open")}, pd.Timestamp("2021-08-10 09:35"))[0]
    assert row["ma20_pct"] == 18.8
    assert [c for c in pipeline.COLUMNS if c not in row] == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
