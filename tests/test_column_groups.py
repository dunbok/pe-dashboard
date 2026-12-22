"""Check that every table column sits under one theme heading, using the page's own code in Node.js.

Run:  python tests/test_column_groups.py
"""
import json
import subprocess
from pathlib import Path

PAGE = (Path(__file__).resolve().parent.parent / "docs" / "index.html").read_text(encoding="utf-8")


def load():
    start, end = PAGE.index("const COLS = ["), PAGE.index("// % difference of current P/E")
    js = PAGE[start:end] + "\nconsole.log(JSON.stringify([COLS, columnGroups(COLS)]));"
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


def test_every_column_has_a_group():
    cols, _ = load()
    assert [c["k"] for c in cols if not c.get("group")] == []


def test_no_column_is_listed_twice():
    keys = [c["k"] for c in load()[0]]
    assert len(keys) == len(set(keys))


def test_each_group_is_in_one_piece():
    names = [g["name"] for g in load()[1]]
    assert len(names) == len(set(names)), f"a group is split up: {names}"


def test_headings_cover_the_columns_in_order():
    cols, groups = load()
    assert [c["k"] for g in groups for c in g["cols"]] == [c["k"] for c in cols]


def test_a_line_closes_each_group_and_only_there():
    for g in load()[1]:
        assert [bool(c.get("edge")) for c in g["cols"]] == [False] * (len(g["cols"]) - 1) + [True], g["name"]


def test_frozen_columns_come_first():
    sticky = [bool(c.get("sticky")) for c in load()[0]]
    assert sticky == sorted(sticky, reverse=True)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok  ", name)
