from __future__ import annotations

import math

from .models import (
    HEDGE,
    HEDGED,
    HOLD,
    LEGACY_NAKED_2X,
    NAKED_LONG,
    UNHEDGE,
    Decision,
    StrategyParams,
    StrategyState,
)


def _finite_positive(x: float) -> bool:
    return math.isfinite(x) and x > 0.0


def _is_naked(state: StrategyState) -> bool:
    return state.state in (NAKED_LONG, LEGACY_NAKED_2X)


def update_hedge_low(state: StrategyState, close: float) -> StrategyState:
    if state.state != HEDGED or not _finite_positive(close):
        return state
    if not _finite_positive(state.hedge_low) or close < state.hedge_low:
        return StrategyState(
            state=state.state,
            naked_entry=state.naked_entry,
            hedge_entry=state.hedge_entry,
            hedge_low=close,
        )
    return state


def decide(
    state: StrategyState,
    *,
    close: float,
    prev_close: float,
    ema: float,
    prev_ema: float,
    params: StrategyParams,
) -> Decision:
    """Return the btc-hodl-compatible state transition.

    The base FSM is exactly `NAKED_LONG <-> HEDGED`, as in btc-hodl.
    `unhedge_2x` is an execution/accounting overlay: while NAKED_LONG,
    the executor may hold spot BTC plus a fixed-size 1x long perp.
    """
    if not all(_finite_positive(x) for x in (close, prev_close, ema, prev_ema)):
        return Decision(HOLD, "not_ready")

    if _is_naked(state):
        cross_dn = prev_close >= prev_ema and close < ema
        stop_dn = _finite_positive(state.naked_entry) and close <= state.naked_entry * (1.0 - params.naked_stop_frac)
        if cross_dn:
            return Decision(HEDGE, "cross_dn")
        if stop_dn:
            return Decision(HEDGE, "naked_stop")
        return Decision(HOLD, "naked_hold")

    if state.state == HEDGED:
        if not _finite_positive(state.hedge_entry):
            return Decision(HOLD, "missing_hedge_entry")
        hedge_low = state.hedge_low if _finite_positive(state.hedge_low) else min(state.hedge_entry, close)
        tp_hit = close <= state.hedge_entry * (1.0 - params.tp_frac)
        sl_hit = close >= hedge_low * (1.0 + params.sl_frac)
        if tp_hit:
            return Decision(UNHEDGE, "hedge_tp")
        if sl_hit:
            return Decision(UNHEDGE, "hedge_sl")
        return Decision(HOLD, "hedged_hold")

    return Decision(HOLD, f"unknown_state:{state.state}")


def apply_fill(state: StrategyState, action: str, fill_px_base: float, slip: float = 0.0005) -> tuple[StrategyState, float]:
    """Return the FSM state after an executed transition and the slipped fill price."""
    if not _finite_positive(fill_px_base):
        return state, fill_px_base

    if action == HEDGE:
        px_fill = fill_px_base * (1.0 - slip)
        return (
            StrategyState(
                state=HEDGED,
                naked_entry=state.naked_entry,
                hedge_entry=px_fill,
                hedge_low=px_fill,
            ),
            px_fill,
        )

    if action == UNHEDGE:
        px_fill = fill_px_base * (1.0 + slip)
        return (
            StrategyState(
                state=NAKED_LONG,
                naked_entry=px_fill,
                hedge_entry=0.0,
                hedge_low=0.0,
            ),
            px_fill,
        )

    return state, fill_px_base
