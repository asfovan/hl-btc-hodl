"""NavSnapshotStore append-only persistence (one JSON line per tick), for the
dashboard's dense NAV / BTC-stack curve."""

from __future__ import annotations

import json

from bot.state_store import NavSnapshotStore


def _lines(path) -> list[dict]:
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_append_writes_one_json_line_per_call(tmp_path) -> None:
    p = tmp_path / "nav_snapshots.jsonl"
    store = NavSnapshotStore(p)
    store.append(ts=1700, nav=961.7, spot_btc=0.0067, state="NAKED_LONG")
    store.append(ts=1701, nav=950.2, spot_btc=0.0067, state="HEDGED")

    rows = _lines(p)
    assert len(rows) == 2  # append-only: accrues line by line, never overwrites
    assert rows[0] == {"ts": 1700, "nav": 961.7, "spot_btc": 0.0067, "state": "NAKED_LONG"}
    assert rows[1]["state"] == "HEDGED" and rows[1]["nav"] == 950.2


def test_optional_fields_omitted_when_none(tmp_path) -> None:
    p = tmp_path / "nav_snapshots.jsonl"
    NavSnapshotStore(p).append(ts=42, nav=100.0)
    assert _lines(p) == [{"ts": 42, "nav": 100.0}]  # absent fields drop their keys


def test_creates_parent_dir(tmp_path) -> None:
    p = tmp_path / "nested" / "data" / "nav_snapshots.jsonl"
    NavSnapshotStore(p).append(ts=1, nav=50.0)
    assert p.exists() and _lines(p)[0]["nav"] == 50.0
