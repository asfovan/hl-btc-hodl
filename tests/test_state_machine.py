from strategy.models import HEDGED, HOLD, NAKED_2X, TO_HEDGE, TO_NAKED_SL, TO_NAKED_TP, StrategyParams, StrategyState
from strategy.state_machine import decide, update_hedge_low


def test_naked_cross_down_to_hedge() -> None:
    d = decide(
        StrategyState(state=NAKED_2X, naked_entry=100.0),
        close=99.0,
        prev_close=101.0,
        ema=100.0,
        prev_ema=100.0,
        params=StrategyParams(),
    )
    assert d.action == TO_HEDGE
    assert d.reason == "cross_dn"


def test_naked_stop_to_hedge() -> None:
    d = decide(
        StrategyState(state=NAKED_2X, naked_entry=100.0),
        close=94.9,
        prev_close=99.0,
        ema=100.0,
        prev_ema=100.0,
        params=StrategyParams(naked_stop_pct=5.0),
    )
    assert d.action == TO_HEDGE
    assert d.reason == "naked_stop"


def test_hedged_tp_to_naked() -> None:
    d = decide(
        StrategyState(state=HEDGED, hedge_entry=100.0, hedge_low=98.0),
        close=95.9,
        prev_close=98.0,
        ema=100.0,
        prev_ema=100.0,
        params=StrategyParams(tp_pct=4.0),
    )
    assert d.action == TO_NAKED_TP


def test_hedged_sl_to_naked() -> None:
    d = decide(
        StrategyState(state=HEDGED, hedge_entry=100.0, hedge_low=99.0),
        close=102.0,
        prev_close=100.0,
        ema=100.0,
        prev_ema=100.0,
        params=StrategyParams(sl_pct=3.0),
    )
    assert d.action == TO_NAKED_SL


def test_hedge_low_tracks_lower_close() -> None:
    st = update_hedge_low(StrategyState(state=HEDGED, hedge_entry=100.0, hedge_low=99.0), 95.0)
    assert st.hedge_low == 95.0


def test_not_ready_holds() -> None:
    d = decide(
        StrategyState(state=NAKED_2X, naked_entry=100.0),
        close=100.0,
        prev_close=100.0,
        ema=0.0,
        prev_ema=100.0,
        params=StrategyParams(),
    )
    assert d.action == HOLD
