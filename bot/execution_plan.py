from __future__ import annotations

from dataclasses import dataclass

from strategy.models import HEDGE, HEDGED, NAKED_LONG, UNHEDGE, Decision, StrategyParams, StrategyState


VARIANT_BASE = "base"
VARIANT_UNHEDGE_2X = "unhedge_2x"


@dataclass(frozen=True)
class OrderIntent:
    leg: str
    side: str
    qty_btc: float = 0.0
    reduce_only: bool = False
    trigger_px: float = 0.0
    note: str = ""


@dataclass(frozen=True)
class ExecutionEvent:
    action: str
    reason: str
    state_from: str
    state_to: str
    intents: tuple[OrderIntent, ...]


def execute_transition(
    state: StrategyState,
    decision: Decision,
    *,
    variant: str = VARIANT_BASE,
    spot_btc: float = 0.0,
    long_btc: float = 0.0,
    short_btc: float = 0.0,
) -> ExecutionEvent:
    """Build structural order intent without paper PnL, fees, or position mutation."""
    intents: list[OrderIntent] = []
    if decision.action == HEDGE:
        if variant == VARIANT_UNHEDGE_2X:
            intents.append(OrderIntent("perp_long", "sell", long_btc, reduce_only=True))
            intents.append(OrderIntent("spot", "buy", note="use_live_free_usdc"))
        intents.append(OrderIntent("perp_short", "sell", spot_btc))
        state_to = HEDGED
    elif decision.action == UNHEDGE:
        intents.append(OrderIntent("perp_short", "buy", short_btc, reduce_only=True))
        intents.append(OrderIntent("spot", "buy", note="use_live_free_usdc"))
        if variant == VARIANT_UNHEDGE_2X:
            intents.append(OrderIntent("perp_long", "buy", spot_btc))
        state_to = NAKED_LONG
    else:
        raise ValueError(f"unsupported action: {decision.action}")
    return ExecutionEvent(
        action=decision.action,
        reason=decision.reason,
        state_from=state.state,
        state_to=state_to,
        intents=tuple(intents),
    )


def long_stop_intent(state: StrategyState, live_long_btc: float, params: StrategyParams) -> OrderIntent | None:
    if state.state != NAKED_LONG or live_long_btc <= 0.0 or state.naked_entry <= 0.0:
        return None
    return OrderIntent(
        "perp_long_stop",
        "sell",
        qty_btc=live_long_btc,
        reduce_only=True,
        trigger_px=state.naked_entry * (1.0 - params.naked_stop_frac),
        note="intrabar_naked_stop",
    )


def split_fired(
    state: StrategyState,
    live_long_btc: float,
    *,
    long_stop_oid: int | None,
    long_stop_qty: float,
    tol_btc: float = 1e-8,
) -> bool:
    return (
        state.state == NAKED_LONG
        and bool(long_stop_oid)
        and long_stop_qty > 0.0
        and live_long_btc <= max(0.0, tol_btc)
    )


def complete_split_hedge(
    state: StrategyState,
    *,
    long_stop_qty: float,
    spot_btc: float,
    trigger_px: float,
) -> ExecutionEvent:
    """Build the post-stop short intent; the exchange snapshot supplies the anchor."""
    if state.state != NAKED_LONG:
        raise ValueError("split hedge can only complete from NAKED_LONG")
    if long_stop_qty <= 0.0:
        raise ValueError("split hedge requires a persisted long stop quantity")
    return ExecutionEvent(
        action=HEDGE,
        reason="naked_stop_split",
        state_from=state.state,
        state_to=HEDGED,
        intents=(
            OrderIntent("perp_long_stop", "filled", long_stop_qty, reduce_only=True, trigger_px=trigger_px),
            OrderIntent("spot", "buy", note="use_live_free_usdc"),
            OrderIntent("perp_short", "sell", spot_btc),
        ),
    )
