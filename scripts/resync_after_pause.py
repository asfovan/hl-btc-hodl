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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bot.config import load_config
from bot.gap_recovery import assess_hold_history, backup_state_file, operational_truth_error
from bot.market_data import load_market_signals
from bot.live_safety import size_decimals
from bot.state_engine import (
    ROOT,
    _base_interval_ms,
    _build_runtime,
    _position_invariant_errors,
    _retry_call,
    _strategy_params,
    _variant,
)
from bot.state_store import StateStore


def _json_default(value: Any) -> str:
    return str(value)


def _resync_locked(config_path: str, *, apply: bool, confirmed: bool) -> dict[str, Any]:
    config = load_config(config_path)
    variant = _variant(config)
    if apply and not confirmed:
        raise RuntimeError("--apply requires --confirm-skip-history")

    execution = config.get("execution", {}) or {}
    strategy_cfg = config.get("strategy", {}) or {}
    _client, account, info = _build_runtime(config, None, None)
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
    if not hasattr(account, "snapshot_many") or not hasattr(account, "open_orders"):
        raise RuntimeError("exchange truth reader lacks snapshot_many/open_orders")
    snapshots = _retry_call(
        lambda: account.snapshot_many(symbols=(symbol, "ETH"), spot_token="UBTC"),
        attempts=3,
        backoff_seconds=0.5,
    )
    if not isinstance(snapshots, dict) or symbol not in snapshots or "ETH" not in snapshots:
        raise RuntimeError("exchange truth snapshot incomplete")
    snapshot = snapshots[symbol]
    eth_snapshot = snapshots["ETH"]
    open_orders = _retry_call(lambda: account.open_orders(), attempts=3, backoff_seconds=0.5)

    state_path = Path(execution.get("state_path") or (ROOT / "data" / "fsm_state.json"))
    if not state_path.exists():
        raise RuntimeError(f"local FSM state missing:{state_path}")
    store = StateStore(state_path)
    state = store.load()
    if state.effective_ms > now_ms:
        raise RuntimeError('future fill timestamp')
    if state.last_bar_ms > latest.bar_open_ms:
        raise RuntimeError('future cursor; resync cannot move backward')
    invariant_errors = _position_invariant_errors(
        state.strategy.state,
        snapshot,
        variant=variant,
    )
    if invariant_errors:
        raise RuntimeError(f"exchange truth is not canonical {variant}:" + ",".join(invariant_errors))
    params = _strategy_params(config)
    truth_error = operational_truth_error(
        state,
        btc=snapshot,
        eth=eth_snapshot,
        open_orders=open_orders or [],
        sz_decimals=size_decimals(info),
        stop_fraction=params.naked_stop_frac,
    )
    if truth_error:
        raise RuntimeError(f"exchange truth blocks cursor recovery:{truth_error}")

    skipped = [signal for signal in signals if signal.bar_open_ms > state.last_bar_ms]
    assessment = assess_hold_history(
        state,
        skipped,
        params=params,
        base_ms=_base_interval_ms(config),
    )
    if not assessment.eligible:
        raise RuntimeError(f"refusing to skip history:{assessment.reason}")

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

    backup = backup_state_file(state_path, label="pre_resync")
    state.strategy = assessment.strategy
    state.last_bar_ms = latest.bar_open_ms
    state.ema_i = latest.ema
    state.c_i = latest.close
    state.last_price = latest.last_price
    state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    store.save(state)
    result["backup"] = str(backup)
    result["updated_at"] = state.updated_at
    return result


def resync(config_path: str, *, apply: bool, confirmed: bool) -> dict[str, Any]:
    from contextlib import nullcontext
    cfg = load_config(config_path)
    store = StateStore(cfg['execution'].get('state_path', str(ROOT / 'data' / 'fsm_state.json')))
    with store.lock() if apply else nullcontext():
        return _resync_locked(config_path, apply=apply, confirmed=confirmed)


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
