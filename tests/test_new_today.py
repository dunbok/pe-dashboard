"""Check the "new today" tag by running the page's own code in Node.js, on made-up rows and on every saved day.

Run:  python tests/test_new_today.py
"""
import csv
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = (ROOT / "docs" / "index.html").read_text(encoding="utf-8")
ARCHIVE = ROOT / "docs" / "archive"

GOOD = {"ticker": "A", "trailing_pe": 20, "forward_pe": 15, "tr_5y_mean": 25, "fwd_5y_mean": 18,
        "roic": 20, "fcf_yield_sbc": 3, "net_debt_ebitda": 1, "f_score": 7}


def run_js(body):
    """Run body with the page's rules loaded (everything from COLS to the row-building code, minus the page itself)."""
    code = PAGE[PAGE.index("const COLS = "):PAGE.index("// Current P/E cell: red =")]
    out = subprocess.run(["node", "-e", "const document = {};\n" + code + "\n" + body], capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout, parse_int=float)


def new_flag(now, before):
    return run_js(f"""const now = {json.dumps([now])}, before = {json.dumps(before)};
      now.forEach(addDerived); before.forEach(addDerived); markNew(now, before);
      console.log(JSON.stringify([now[0].is_new, now[0].was_listed]));""")


def test_rule():
    assert new_flag(GOOD, [GOOD]) == [False, True]                                  # passed both days
    assert new_flag(GOOD, [{**GOOD, "trailing_pe": 26}]) == [True, True]            # was above its history
    assert new_flag({**GOOD, "tr_5y_mean": 50}, [{**GOOD, "tr_5y_mean": 50, "trailing_pe": 30.1}]) == [True, True]  # was above 30
    assert new_flag(GOOD, [{**GOOD, "roic": 5}]) == [True, True]                    # failed the quality gate
    assert new_flag(GOOD, []) == [True, False]                                      # was not in the table
    assert new_flag({**GOOD, "roic": 5}, []) == [False, False]                      # does not pass now
    assert new_flag(GOOD, [{**GOOD, "forward_pe": 500, "fwd_5y_mean": 900}]) == [True, True]   # n/m P/E counts as blank


def test_previous_trading_day():
    got = run_js("""console.log(JSON.stringify(["2026-12-22", "2026-12-21", "2026-12-28", "2027-01-04"].map(prevTradingDay)));""")
    assert got == ["2026-12-21", "2026-12-18", "2026-12-24", "2026-12-31"]          # plain, weekend, Christmas, New Year


def test_csv_reader_matches_python():
    files = sorted(ARCHIVE.glob("*.csv"))
    got = run_js(f"""const fs = require("fs");
      console.log(JSON.stringify({json.dumps([str(f) for f in files])}.map((f) => parseCsv(fs.readFileSync(f, "utf8")))));""")
    text = set(json.loads(re.search(r"const TEXT_COLS = (\[.*?\]);", PAGE).group(1)))
    for f, rows in zip(files, got):
        with f.open(encoding="utf-8", newline="") as fh:
            want = [{k: None if v == "" else v if k in text else float(v) for k, v in r.items()} for r in csv.DictReader(fh)]
        assert rows == want, f.name


def test_archive_matches_live_table():
    """The saved copy of a day must give the same list as the live table, or every tag would be suspect."""
    latest = json.loads((ROOT / "docs" / "data" / "latest.json").read_text(encoding="utf-8"))
    a, b = run_js(f"""const fs = require("fs");
      const live = JSON.parse(fs.readFileSync({json.dumps(str(ROOT / "docs/data/latest.json"))}, "utf8")).rows;
      const saved = parseCsv(fs.readFileSync({json.dumps(str(ARCHIVE / (latest["date"] + ".csv")))}, "utf8"));
      console.log(JSON.stringify([live, saved].map((l) => {{ l.forEach(addDerived); return l.filter(passesDefaults).map((r) => r.ticker); }})));""")
    assert a == b


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok  ", name)
