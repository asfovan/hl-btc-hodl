from __future__ import annotations

import shutil
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from bot.market_data import MarketSignal
from bot.state_store import BotState
from exchange.hl_account import AccountSnapshot
from strategy.models import HEDGED, HOLD, NAKED_LONG, StrategyParams, StrategyState
from strategy.state_machine import decide, update_hedge_low


@dataclass(frozen=True)
class HoldHistoryAssessment:
    eligible: bool
    reason: str
    skipped_bars: int
    strategy: StrategyState
    latest: MarketSignal | None = None


def _positive_float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0.0 else None


def assess_hold_history(
    state: BotState,
    skipped: list[MarketSignal],
    *,
    params: StrategyParams,
    base_ms: int,
    max_bars: int | None = None,
) -> HoldHistoryAssessment:
    """Prove that a complete closed-bar history contains HOLD decisions only."""
    count = len(skipped)
    if max_bars is not None and count > max_bars:
        return HoldHistoryAssessment(
            False,
            f"gap_too_large:{count}>{max_bars}",
            count,
            state.strategy,
            skipped[-1] if skipped else None,
        )
    if not skipped:
        return HoldHistoryAssessment(True, "no_skipped_bars", 0, state.strategy, None)

    expected = state.last_bar_ms + base_ms
    if skipped[0].bar_open_ms != expected:
        return HoldHistoryAssessment(
            False,
            f"history_not_contiguous:first={skipped[0].bar_open_ms}:expected={expected}",
            count,
            state.strategy,
            skipped[-1],
        )
    for previous, current in zip(skipped, skipped[1:]):
        expected = previous.bar_open_ms + base_ms
        if current.bar_open_ms != expected:
            return HoldHistoryAssessment(
                False,
                f"history_not_contiguous:bar={current.bar_open_ms}:expected={expected}",
                count,
                state.strategy,
                skipped[-1],
            )

    strategy = state.strategy
    for signal in skipped:
        strategy = update_hedge_low(strategy, signal.close)
        decision = decide(
            strategy,
            close=signal.close,
            prev_close=signal.prev_close,
            ema=signal.ema,
            prev_ema=signal.prev_ema,
            params=params,
        )
        if decision.action != HOLD:
            return HoldHistoryAssessment(
                False,
                "historical_transition:"
                f"bar={signal.bar_open_ms}:action={decision.action}:reason={decision.reason}",
                count,
                strategy,
                skipped[-1],
            )
        expected_hold_reason = "hedged_hold" if strategy.state == HEDGED else "naked_hold"
        if decision.reason != expected_hold_reason:
            return HoldHistoryAssessment(
                False,
                "historical_hold_unproven:"
                f"bar={signal.bar_open_ms}:reason={decision.reason}",
                count,
                strategy,
                skipped[-1],
            )
    return HoldHistoryAssessment(True, "hold_only", count, strategy, skipped[-1])


def operational_truth_error(
    state: BotState,
    *,
    btc: AccountSnapshot,
    eth: AccountSnapshot,
    open_orders: Iterable[dict[str, Any]],
) -> str | None:
    """Return the first production-truth blocker for cursor-only GAP recovery."""
    if str(btc.account_mode or "") != "unified":
        return f"account_mode_not_unified:{btc.account_mode or 'unknown'}"

    eth_tol = 1e-8
    if eth.perp_long_qty > eth_tol or eth.perp_short_qty > eth_tol:
        return (
            "eth_not_flat:"
            f"long={eth.perp_long_qty:.8f}:short={eth.perp_short_qty:.8f}"
        )

    rows = [row for row in open_orders if isinstance(row, dict)]
    btc_orders = [row for row in rows if str(row.get("coin") or "") == "BTC"]
    eth_orders = [row for row in rows if str(row.get("coin") or "") == "ETH"]
    if eth_orders:
        return f"unexpected_eth_orders:{len(eth_orders)}"

    if state.strategy.state == HEDGED:
        if state.long_stop_oid or state.long_stop_qty > 0.0 or state.long_stop_trigger > 0.0:
            return "hedged_local_stop_present"
        if btc_orders:
            return f"unexpected_btc_orders:{len(btc_orders)}"
        if btc.long_stops:
            return f"unexpected_btc_long_stops:{len(btc.long_stops)}"
        return None

    if state.strategy.state != NAKED_LONG:
        return f"unknown_fsm_state:{state.strategy.state}"
    if not state.long_stop_oid or state.long_stop_qty <= 0.0 or state.long_stop_trigger <= 0.0:
        return "missing_long_stop_anchor"
    if len(btc_orders) != 1:
        return f"unexpected_btc_orders:{len(btc_orders)}"
    if len(btc.long_stops) != 1:
        return f"unexpected_btc_long_stops:{len(btc.long_stops)}"

    stop = btc.long_stops[0]
    try:
        stop_oid = int(stop.get("oid") or 0)
    except (TypeError, ValueError):
        stop_oid = 0
    if stop_oid != int(state.long_stop_oid):
        return f"long_stop_oid_mismatch:live={stop_oid}:local={state.long_stop_oid}"

    live_qty = _positive_float(stop.get("sz"))
    if live_qty is None:
        return f"invalid_long_stop_qty:{stop.get('sz')!r}"
    qty_tol = max(1e-8, state.long_stop_qty * 0.002)
    if abs(live_qty - state.long_stop_qty) > qty_tol:
        return (
            "long_stop_qty_mismatch:"
            f"live={live_qty:.8f}:local={state.long_stop_qty:.8f}"
        )
    live_trigger = _positive_float(stop.get("trigger_px"))
    if live_trigger is None:
        return f"invalid_long_stop_trigger:{stop.get('trigger_px')!r}"
    trigger_tol = max(1.0, state.long_stop_trigger * 0.002)
    if abs(live_trigger - state.long_stop_trigger) > trigger_tol:
        return (
            "long_stop_trigger_mismatch:"
            f"live={live_trigger:.2f}:local={state.long_stop_trigger:.2f}"
        )
    return None


def backup_state_file(path: str | Path, *, label: str) -> Path:
    state_path = Path(path)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = state_path.with_name(f"{state_path.name}.{label}_{stamp}.bak")
    shutil.copy2(state_path, backup)
    return backup
