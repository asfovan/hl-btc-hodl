from __future__ import annotations

import time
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
    span = _interval_ms(interval) * max(limit + 3, 4)
    rows = info.candles_snapshot(symbol, interval, int(now_ms - span), int(now_ms)) or []
    closed = [r for r in rows if int(_f(r.get("T"))) <= now_ms and _f(r.get("c")) > 0.0]
    closed.sort(key=lambda r: int(_f(r.get("t"))))
    return closed[-limit:]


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
    daily = _closed_candles(info, symbol, ema_interval, max(ema_period * 4, 90), now_ms)
    if len(base) < 2:
        raise RuntimeError("not enough closed base candles")
    if len(daily) < ema_period:
        raise RuntimeError("not enough closed EMA candles")
    daily_ema = _ema([_f(r.get("c")) for r in daily], ema_period)
    mids = info.all_mids()
    current_last = _f(mids.get(symbol)) or _f(base[-1].get("c"))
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
            # Historical missed bars decide from their closed OHLC/EMA, but any
            # live catch-up order must execute at the current market proxy.
            last_price=current_last,
        ))
    return out
