from __future__ import annotations

import pytest

from bot.market_data import _closed_candles


class FakeInfo:
    def __init__(self, rows):
        self.rows = rows

    def candles_snapshot(self, *args, **kwargs):
        return list(self.rows)


def _row(open_ms: int, step: int, close: float = 100.0) -> dict:
    return {"t": open_ms, "T": open_ms + step, "c": str(close)}


def test_closed_candles_rejects_internal_gap() -> None:
    step = 15 * 60_000
    rows = [_row(step, step), _row(2 * step, step), _row(4 * step, step)]
    with pytest.raises(RuntimeError, match="non-contiguous 15m candles"):
        _closed_candles(FakeInfo(rows), "BTC", "15m", 10, 5 * step)


def test_closed_candles_rejects_stale_tail() -> None:
    step = 15 * 60_000
    rows = [_row(step, step), _row(2 * step, step)]
    with pytest.raises(RuntimeError, match="stale 15m candles"):
        _closed_candles(FakeInfo(rows), "BTC", "15m", 10, 6 * step)


def test_daily_candles_must_be_utc_midnight_aligned() -> None:
    step = 24 * 60 * 60_000
    offset = 8 * 60 * 60_000
    rows = [_row(step + offset, step), _row(2 * step + offset, step)]
    with pytest.raises(RuntimeError, match="UTC 00:00 aligned"):
        _closed_candles(FakeInfo(rows), "BTC", "1d", 10, 4 * step)


def test_closed_candles_accepts_contiguous_fresh_utc_rows() -> None:
    step = 24 * 60 * 60_000
    rows = [_row(step, step), _row(2 * step, step), _row(3 * step, step)]
    got = _closed_candles(FakeInfo(rows), "BTC", "1d", 10, 4 * step)
    assert [row["t"] for row in got] == [step, 2 * step, 3 * step]
