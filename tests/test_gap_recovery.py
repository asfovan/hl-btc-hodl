from __future__ import annotations

from dataclasses import replace

import functools

from bot.gap_recovery import assess_hold_history, operational_truth_error

# 生产调用方必须显式传入;测试统一用锁定参数(5 位精度、5% naked stop)。
operational_truth_error = functools.partial(operational_truth_error, sz_decimals=5, stop_fraction=.05)
from bot.market_data import MarketSignal
from bot.state_store import BotState
from exchange.hl_account import AccountSnapshot
from strategy.models import HEDGED, NAKED_LONG, StrategyParams, StrategyState


BASE_MS = 15 * 60_000


def _state(name: str = HEDGED) -> BotState:
    strategy = (
        StrategyState(state=HEDGED, naked_entry=110.0, hedge_entry=100.0, hedge_low=100.0)
        if name == HEDGED
        else StrategyState(state=NAKED_LONG, naked_entry=100.0)
    )
    return BotState(strategy=strategy, last_bar_ms=1_000)


def _signal(index: int, close: float, *, prev_close: float | None = None) -> MarketSignal:
    return MarketSignal(
        bar_open_ms=1_000 + index * BASE_MS,
        prev_close=close if prev_close is None else prev_close,
        close=close,
        prev_ema=105.0,
        ema=105.0,
        last_price=close,
    )


def test_hold_history_advances_hedge_low_without_transition() -> None:
    assessed = assess_hold_history(
        _state(),
        [_signal(1, 99.0), _signal(2, 98.0)],
        params=StrategyParams(),
        base_ms=BASE_MS,
        max_bars=8,
    )

    assert assessed.eligible is True
    assert assessed.reason == "hold_only"
    assert assessed.strategy.hedge_low == 98.0
    assert assessed.latest is not None
    assert assessed.latest.bar_open_ms == 1_000 + 2 * BASE_MS


def test_hold_history_refuses_transition_large_or_incomplete_gap() -> None:
    transition = assess_hold_history(
        _state(),
        [_signal(1, 104.0)],
        params=StrategyParams(),
        base_ms=BASE_MS,
        max_bars=8,
    )
    assert transition.eligible is False
    assert "historical_transition" in transition.reason

    too_large = assess_hold_history(
        _state(),
        [_signal(i, 99.0) for i in range(1, 10)],
        params=StrategyParams(),
        base_ms=BASE_MS,
        max_bars=8,
    )
    assert too_large.reason == "gap_too_large:9>8"

    incomplete = assess_hold_history(
        _state(),
        [_signal(2, 99.0)],
        params=StrategyParams(),
        base_ms=BASE_MS,
        max_bars=8,
    )
    assert "history_not_contiguous" in incomplete.reason

    not_ready = assess_hold_history(
        _state(),
        [replace(_signal(1, 99.0), ema=0.0)],
        params=StrategyParams(),
        base_ms=BASE_MS,
        max_bars=8,
    )
    assert "historical_hold_unproven" in not_ready.reason


def test_operational_truth_accepts_only_canonical_hedged_account() -> None:
    state = _state()
    btc = AccountSnapshot(
        symbol="BTC",
        spot_btc=1.0,
        perp_short_qty=1.0,
        account_mode="unified",
    )
    eth = AccountSnapshot(symbol="ETH", account_mode="unified")
    assert operational_truth_error(state, btc=btc, eth=eth, open_orders=[]) is None
    assert "account_mode_not_unified" in str(
        operational_truth_error(state, btc=replace(btc, account_mode="standard"), eth=eth, open_orders=[])
    )
    assert "eth_not_flat" in str(
        operational_truth_error(state, btc=btc, eth=replace(eth, perp_long_qty=0.1), open_orders=[])
    )
    assert operational_truth_error(
        state,
        btc=btc,
        eth=eth,
        open_orders=[{"coin": "BTC", "oid": 123}],
    ) == "unexpected_btc_orders:1"
    assert operational_truth_error(
        state,
        btc=btc,
        eth=eth,
        open_orders=[{"coin": "ETH", "oid": 123}],
    ) == "unexpected_eth_orders:1"


def test_operational_truth_requires_matching_naked_stop() -> None:
    state = _state(NAKED_LONG)
    state.long_stop_oid = 999
    state.long_stop_qty = 1.0
    state.long_stop_trigger = 95.0
    stop = {"oid": 999, "sz": 1.0, "trigger_px": 95.0,
            'market': True, 'reduce_only': True, 'is_buy': False}
    btc = AccountSnapshot(
        symbol="BTC",
        spot_btc=1.0,
        perp_long_qty=1.0,
        account_mode="unified",
        long_stops=(stop,),
    )
    eth = AccountSnapshot(symbol="ETH", account_mode="unified")
    orders = [{"coin": "BTC", "oid": 999}]

    assert operational_truth_error(state, btc=btc, eth=eth, open_orders=orders) is None
    assert "long_stop_oid_mismatch" in str(
        operational_truth_error(
            state,
            btc=replace(btc, long_stops=({**stop, "oid": 1000},)),
            eth=eth,
            open_orders=orders,
        )
    )
