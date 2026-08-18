from __future__ import annotations

from bot.execution_plan import (
    VARIANT_BASE,
    VARIANT_UNHEDGE_2X,
    complete_split_hedge,
    execute_transition,
    long_stop_intent,
    split_fired,
)
from strategy.models import HEDGE, HEDGED, NAKED_LONG, UNHEDGE, Decision, StrategyParams, StrategyState


def _legs(event):
    return [(i.leg, i.side) for i in event.intents]


def test_unhedge_plan_closes_short_buys_spot_and_opens_long() -> None:
    event = execute_transition(
        StrategyState(state=HEDGED, hedge_entry=100.0, hedge_low=94.0),
        Decision(UNHEDGE, "tp"),
        variant=VARIANT_UNHEDGE_2X,
        spot_btc=1.2,
        short_btc=1.2,
    )
    assert event.state_to == NAKED_LONG
    assert _legs(event) == [("perp_short", "buy"), ("spot", "buy"), ("perp_long", "buy")]


def test_hedge_plan_closes_long_buys_spot_then_opens_short() -> None:
    event = execute_transition(
        StrategyState(state=NAKED_LONG, naked_entry=90.0),
        Decision(HEDGE, "cross_dn"),
        variant=VARIANT_UNHEDGE_2X,
        spot_btc=1.2,
        long_btc=1.2,
    )
    assert event.state_to == HEDGED
    assert _legs(event) == [("perp_long", "sell"), ("spot", "buy"), ("perp_short", "sell")]


def test_long_stop_and_split_require_persisted_stop_quantity() -> None:
    params = StrategyParams(naked_stop_pct=5.0)
    state = StrategyState(state=NAKED_LONG, naked_entry=100.0)
    stop = long_stop_intent(state, 1.0, params)
    assert stop is not None and stop.trigger_px == 95.0 and stop.qty_btc == 1.0
    assert split_fired(state, 0.0, long_stop_oid=999, long_stop_qty=1.0)
    assert not split_fired(state, 0.0, long_stop_oid=999, long_stop_qty=0.0)

    event = complete_split_hedge(state, long_stop_qty=1.0, spot_btc=1.1, trigger_px=95.0)
    assert event.reason == "naked_stop_split"
    assert _legs(event) == [
        ("perp_long_stop", "filled"),
        ("spot", "buy"),
        ("perp_short", "sell"),
    ]


def test_base_plan_never_creates_perp_long() -> None:
    event = execute_transition(
        StrategyState(state=HEDGED, hedge_entry=100.0, hedge_low=94.0),
        Decision(UNHEDGE, "tp"),
        variant=VARIANT_BASE,
        spot_btc=1.0,
        short_btc=1.0,
    )
    assert not any(intent.leg == "perp_long" for intent in event.intents)
