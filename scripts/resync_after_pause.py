#!/usr/bin/env python3
"""Safely advance the local FSM cursor after an intentional engine pause.

Default mode is read-only. Applying requires both ``--apply`` and
``--confirm-skip-history``. The tool refuses to advance when exchange truth is
not a canonical base position or any skipped closed bar would have emitted a
real transition.
"""
from __future__ import annotations

import argparse
import json
import shutil
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bot.config import load_config
from bot.execution_plan import VARIANT_BASE
from bot.market_data import load_market_signals
from bot.state_engine import (
    ROOT,
    _build_runtime,
    _position_invariant_errors,
    _retry_call,
    _strategy_params,
    _sync_quantities,
    _variant,
)
from bot.state_store import StateStore
from strategy.models import HOLD
from strategy.state_machine import decide, update_hedge_low


def _json_default(value: Any) -> str:
    return str(value)


def resync(config_path: str, *, apply: bool, confirmed: bool) -> dict[str, Any]:
    config = load_config(config_path)
    if _variant(config) != VARIANT_BASE:
        raise RuntimeError("resync_after_pause only supports strategy.variant=base")
    if apply and not confirmed:
        raise RuntimeError("--apply requires --confirm-skip-history")

    execution = config.get("execution", {}) or {}
    strategy_cfg = config.get("strategy", {}) or {}
    client, account, info = _build_runtime(config, None, None)
    symbol = execution.get("perp_symbol", strategy_cfg.get("symbol", "BTC"))
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    signals = _retry_call(
        lambda: load_market_signals(
            info,
            symbol=symbol,
            base_interval=strategy_cfg.get("base", "15m"),
            ema_interval=strategy_cfg.get("ema_timeframe", "1d"),
            now_ms=now_ms,
        ),
        attempts=3,
        backoff_seconds=1.0,
    )
    latest = signals[-1]
    snapshot = _retry_call(
        lambda: account.snapshot(symbol=symbol, spot_token="UBTC"),
        attempts=3,
        backoff_seconds=0.5,
    )

    state_path = Path(execution.get("state_path") or (ROOT / "data" / "fsm_state.json"))
    if not state_path.exists():
        raise RuntimeError(f"local FSM state missing:{state_path}")
    store = StateStore(state_path)
    state = store.load()
    invariant_errors = _position_invariant_errors(
        state.strategy.state,
        snapshot,
        variant=VARIANT_BASE,
    )
    if invariant_errors:
        raise RuntimeError("exchange truth is not canonical base:" + ",".join(invariant_errors))

    skipped = [signal for signal in signals if signal.bar_open_ms > state.last_bar_ms]
    probe_strategy = replace(state.strategy)
    transitions: list[dict[str, Any]] = []
    params = _strategy_params(config)
    for signal in skipped:
        probe_strategy = update_hedge_low(probe_strategy, signal.close)
        decision = decide(
            probe_strategy,
            close=signal.close,
            prev_close=signal.prev_close,
            ema=signal.ema,
            prev_ema=signal.prev_ema,
            params=params,
        )
        if decision.action != HOLD:
            transitions.append(
                {
                    "bar_open_ms": signal.bar_open_ms,
                    "action": decision.action,
                    "reason": decision.reason,
                }
            )
            break
    if transitions:
        raise RuntimeError(
            "refusing to skip a historical transition:" + json.dumps(transitions[0], ensure_ascii=False)
        )

    result: dict[str, Any] = {
        "mode": "apply" if apply else "dry_run",
        "state_path": str(state_path),
        "state": state.strategy.state,
        "spot_btc": snapshot.spot_btc,
        "perp_long_qty": snapshot.perp_long_qty,
        "perp_short_qty": snapshot.perp_short_qty,
        "old_last_bar_ms": state.last_bar_ms,
        "new_last_bar_ms": latest.bar_open_ms,
        "skipped_hold_bars": len(skipped),
        "stale_long_stops": len(snapshot.long_stops),
    }
    if not apply:
        return result

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = state_path.with_name(f"{state_path.name}.pre_resync_{stamp}.bak")
    shutil.copy2(state_path, backup)
    for stop in snapshot.long_stops:
        oid = stop.get("oid")
        if oid is not None:
            client.cancel(symbol, int(oid))

    state.strategy = probe_strategy
    _sync_quantities(state, snapshot)
    state.ledger.long_qty = 0.0
    state.ledger.long_entry = 0.0
    state.long_stop_oid = None
    state.long_stop_trigger = 0.0
    state.long_stop_qty = 0.0
    state.last_bar_ms = latest.bar_open_ms
    state.ema_i = latest.ema
    state.c_i = latest.close
    state.last_price = latest.last_price
    state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    store.save(state)
    result["backup"] = str(backup)
    result["updated_at"] = state.updated_at
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="safe hl-btc-hodl cursor resync after an intentional pause")
    parser.add_argument("--config", default=str(ROOT / "configs" / "config.yaml"))
    parser.add_argument("--apply", action="store_true", help="write the state after all safety checks pass")
    parser.add_argument(
        "--confirm-skip-history",
        action="store_true",
        help="explicitly confirm advancing over HOLD-only closed bars",
    )
    args = parser.parse_args()
    try:
        result = resync(args.config, apply=args.apply, confirmed=args.confirm_skip_history)
    except Exception as exc:  # noqa: BLE001 - CLI must emit one actionable nonzero failure
        print(f"resync refused:{type(exc).__name__}: {exc}")
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, default=_json_default))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
