from __future__ import annotations

from bot.coin_accounting import HodlLedger
from bot.execution_plan import (
    FeeConfig,
    VARIANT_BASE,
    VARIANT_UNHEDGE_2X,
    complete_split_hedge,
    execute_transition,
    long_stop_intent,
    split_fired,
)
from strategy.models import HEDGE, HEDGED, NAKED_LONG, UNHEDGE, Decision, StrategyParams, StrategyState


FEES = FeeConfig(slip=0.0005, perp_fee=0.0005, spot_fee=0.0010)


def _legs(event):
    return [(i.leg, i.side) for i in event.intents]


def test_unhedge_transition_closes_short_buys_spot_and_opens_long() -> None:
    state = StrategyState(state=HEDGED, hedge_entry=99.95, hedge_low=94.0)
    ledger = HodlLedger(spot_btc=1.0, short_qty=1.0, short_entry=99.95)

    new_state, event = execute_transition(
        state,
        ledger,
        Decision(UNHEDGE, "tp"),
        90.0,
        StrategyParams(),
        FEES,
        variant=VARIANT_UNHEDGE_2X,
    )

    assert new_state.state == NAKED_LONG
    assert ledger.spot_btc > 1.0
    assert ledger.long_qty == ledger.spot_btc
    assert ("perp_short", "buy") in _legs(event)
    assert ("spot", "buy") in _legs(event)
    assert ("perp_long", "buy") in _legs(event)


def test_hedge_transition_closes_long_first_then_opens_full_short() -> None:
    state = StrategyState(state=NAKED_LONG, naked_entry=90.045)
    ledger = HodlLedger(spot_btc=1.0)
    ledger.open_long(90.0, FEES.slip, FEES.perp_fee)

    new_state, event = execute_transition(
        state,
        ledger,
        Decision(HEDGE, "cross_dn"),
        110.0,
        StrategyParams(),
        FEES,
        variant=VARIANT_UNHEDGE_2X,
    )

    assert new_state.state == HEDGED
    assert ledger.long_qty == 0.0
    assert ledger.long_pnl_total > 0.0
    assert ledger.short_qty == ledger.spot_btc
    assert _legs(event)[0] == ("perp_long", "sell")
    assert _legs(event)[-1] == ("perp_short", "sell")


def test_debt_cap_transition_skips_open_long() -> None:
    state = StrategyState(state=HEDGED, hedge_entry=99.95, hedge_low=99.0)
    ledger = HodlLedger(spot_btc=1.0, short_qty=1.0, short_entry=99.95)

    _, event = execute_transition(
        state,
        ledger,
        Decision(UNHEDGE, "sl"),
        110.0,
        StrategyParams(),
        FEES,
        variant=VARIANT_UNHEDGE_2X,
        max_debt_ratio=0.001,
    )

    assert ledger.usdc < 0.0
    assert ledger.long_qty == 0.0
    assert ("perp_long", "skip") in _legs(event)


def test_long_stop_intent_and_split_completion() -> None:
    params = StrategyParams(naked_stop_pct=5.0)
    state = StrategyState(state=NAKED_LONG, naked_entry=100.0)
    ledger = HodlLedger(spot_btc=1.0)
    ledger.open_long(100.0, FEES.slip, FEES.perp_fee)

    stop = long_stop_intent(state, ledger, params)
    assert stop is not None
    assert stop.trigger_px == 95.0
    assert split_fired(state, ledger, live_long_btc=0.0, has_anchor=True)

    new_state, event = complete_split_hedge(
        state,
        ledger,
        trigger_px=95.0,
        proxy_px=94.0,
        params=params,
        fees=FEES,
    )

    assert new_state.state == HEDGED
    assert event.reason == "naked_stop_split"
    assert ledger.long_qty == 0.0
    assert ledger.long_pnl_total < 0.0
    assert ledger.short_qty == ledger.spot_btc
    assert _legs(event) == [("perp_long_stop", "filled"), ("perp_short", "sell")]


def test_base_is_safe_default_and_never_creates_perp_long() -> None:
    state = StrategyState(state=HEDGED, hedge_entry=99.95, hedge_low=94.0)
    ledger = HodlLedger(spot_btc=1.0, short_qty=1.0, short_entry=99.95)

    _, event = execute_transition(
        state,
        ledger,
        Decision(UNHEDGE, "tp"),
        90.0,
        StrategyParams(),
        FEES,
        variant=VARIANT_BASE,
    )

    assert ledger.long_qty == 0.0
    assert not any(intent.leg == "perp_long" for intent in event.intents)
