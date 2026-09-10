from __future__ import annotations

import time
import math
from dataclasses import dataclass
from typing import Any


def _interval_ms(interval: str) -> int:
    unit = interval[-1]
    value = int(interval[:-1])
    if unit == "m":
        return value * 60_000
    if unit == "h":
        return value * 60 * 60_000
    if unit == "d":
        return value * 24 * 60 * 60_000
    raise ValueError(f"unsupported interval: {interval!r}")


def _f(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


@dataclass(frozen=True)
class MarketSignal:
    bar_open_ms: int
    prev_close: float
    close: float
    prev_ema: float
    ema: float
    last_price: float


def _closed_candles(info: Any, symbol: str, interval: str, limit: int, now_ms: int) -> list[dict[str, Any]]:
    step = _interval_ms(interval)
    span = step * max(limit + 3, 4)
    rows = info.candles_snapshot(symbol, interval, int(now_ms - span), int(now_ms)) or []
    closed = []
    for row in rows:
        open_ms = int(_f(row.get("t")))
        close_ms = int(_f(row.get("T")))
        close = _f(row.get("c"))
        if interval == '1d' and open_ms % step:
            raise RuntimeError('1d candles are not UTC 00:00 aligned')
        if open_ms % step or close_ms not in (open_ms + step - 1, open_ms + step):
            raise RuntimeError(f'invalid {interval} candle timestamps')
        if close_ms <= now_ms and open_ms > 0 and close_ms >= open_ms and math.isfinite(close) and close > 0.0:
            closed.append(row)
    closed.sort(key=lambda r: int(_f(r.get("t"))))
    closed = closed[-limit:]
    if len(closed) >= 2:
        opens = [int(_f(row.get("t"))) for row in closed]
        if len(opens) != len(set(opens)):
            raise RuntimeError(f"duplicate {interval} candle opens")
        gaps = [(a, b) for a, b in zip(opens, opens[1:]) if b - a != step]
        if gaps:
            raise RuntimeError(f"non-contiguous {interval} candles:{gaps[-3:]}")
    if closed:
        last_close_ms = int(_f(closed[-1].get("T")))
        if int(_f(closed[-1].get('t'))) != now_ms // step * step - step:
            raise RuntimeError(f"stale {interval} candles:last_close_ms={last_close_ms}")
        if interval == "1d" and any(int(_f(row.get("t"))) % 86_400_000 != 0 for row in closed):
            raise RuntimeError("1d candles are not UTC 00:00 aligned")
    return closed


def _ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1.0)
    out = [values[0]]
    for value in values[1:]:
        out.append(alpha * value + (1.0 - alpha) * out[-1])
    return out


def _ema_at(daily: list[dict[str, Any]], ema_values: list[float], base_close_ms: int) -> float:
    chosen = None
    for row, value in zip(daily, ema_values):
        if int(_f(row.get("T"))) <= base_close_ms:
            chosen = value
        else:
            break
    return float(chosen or 0.0)


def load_market_signal(
    info: Any,
    *,
    symbol: str = "BTC",
    base_interval: str = "15m",
    ema_interval: str = "1d",
    ema_period: int = 21,
    now_ms: int | None = None,
) -> MarketSignal:
    return load_market_signals(
        info,
        symbol=symbol,
        base_interval=base_interval,
        ema_interval=ema_interval,
        ema_period=ema_period,
        now_ms=now_ms,
    )[-1]


def load_market_signals(
    info: Any,
    *,
    symbol: str = "BTC",
    base_interval: str = "15m",
    ema_interval: str = "1d",
    ema_period: int = 21,
    now_ms: int | None = None,
    limit: int = 96,
) -> list[MarketSignal]:
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    base = _closed_candles(info, symbol, base_interval, max(limit, 4), now_ms)
    daily = _closed_candles(info, symbol, ema_interval, max(ema_period * 14, 300), now_ms)
    if len(base) < 2:
        raise RuntimeError("not enough closed base candles")
    if len(daily) < ema_period:
        raise RuntimeError("not enough closed EMA candles")
    daily_ema = _ema([_f(r.get("c")) for r in daily], ema_period)
    mids = info.all_mids()
    current_last = _f(mids.get(symbol))
    if not math.isfinite(current_last) or current_last <= 0.0:
        raise RuntimeError(f"invalid live midpoint for {symbol}:{mids.get(symbol)!r}")
    out: list[MarketSignal] = []
    for idx in range(1, len(base)):
        prev, cur = base[idx - 1], base[idx]
        prev_close_ms = int(_f(prev.get("T")))
        close_ms = int(_f(cur.get("T")))
        out.append(MarketSignal(
            bar_open_ms=int(_f(cur.get("t"))),
            prev_close=_f(prev.get("c")),
            close=_f(cur.get("c")),
            prev_ema=_ema_at(daily, daily_ema, prev_close_ms),
            ema=_ema_at(daily, daily_ema, close_ms),
            # The full sequence is used for GAP detection/resync review. Live
            # engine execution freezes on a gap and never trades a historical bar.
            last_price=current_last,
        ))
    return out
