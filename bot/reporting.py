from __future__ import annotations

from strategy.models import HEDGED, LEGACY_NAKED_2X, NAKED_LONG, StrategyState


def render_state(state: StrategyState) -> str:
    if state.state in (NAKED_LONG, LEGACY_NAKED_2X):
        return f"NAKED_LONG spot(+optional fixed long overlay) naked_entry={state.naked_entry:.2f}"
    if state.state == HEDGED:
        return f"HEDGED spot+short hedge_entry={state.hedge_entry:.2f} hedge_low={state.hedge_low:.2f}"
    return f"UNKNOWN {state.state}"
