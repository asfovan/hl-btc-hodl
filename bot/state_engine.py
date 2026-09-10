#!/usr/bin/env python3
from __future__ import annotations

import argparse
import math
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bot.config import load_config
from bot.cashflow import sync_spot_cashflows
from bot.execution_plan import (
    OrderIntent,
    VARIANT_BASE,
    VARIANT_UNHEDGE_2X,
    complete_split_hedge,
    execute_transition,
    long_stop_intent,
    split_fired,
)
from bot.gap_recovery import assess_hold_history, backup_state_file, operational_truth_error
from bot.hl_order_router import execute_routes, route_intents
from bot.market_data import MarketSignal, load_market_signal, load_market_signals
from bot.main_heartbeat import MainEngineHeartbeat, MainEngineHeartbeatStore
from bot import reporting
from bot.state_store import BotState, NavSnapshotStore, StateStore
from exchange.hl_account import AccountSnapshot, HyperliquidAccountMonitor
from exchange.hl_client import HyperliquidHodlClient
from strategy.models import HEDGE, HOLD, HEDGED, NAKED_LONG, UNHEDGE, Decision, StrategyParams, StrategyState
from strategy.state_machine import apply_fill, decide, update_hedge_low

ROOT = Path(__file__).resolve().parent.parent


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _variant(cfg: dict[str, Any]) -> str:
    value = str((cfg.get("strategy") or {}).get("variant") or VARIANT_BASE)
    if value not in {VARIANT_BASE, VARIANT_UNHEDGE_2X}:
        raise ValueError(f"unknown strategy.variant={value!r}")
    return value


def _retry_call(fn, *, attempts: int = 3, backoff_seconds: float = 1.0):
    """Bounded retry for read-only HL REST/TLS operations."""
    attempts = max(1, int(attempts))
    last_exc: Exception | None = None
    for idx in range(attempts):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - read path retries are fail-closed
            last_exc = exc
            if idx + 1 >= attempts:
                break
            time.sleep(max(0.0, float(backoff_seconds)) * (idx + 1))
    assert last_exc is not None
    raise last_exc


def _strategy_params(cfg: dict[str, Any]) -> StrategyParams:
    strat = cfg.get("strategy", {}) or {}
    return StrategyParams(
        tp_pct=_f(strat.get("tp_pct"), 4.0),
        sl_pct=_f(strat.get("sl_pct"), 3.0),
        naked_stop_pct=_f(strat.get("naked_stop_pct"), 5.0),
    )


def _usdc_reserve_ratio(cfg: dict[str, Any]) -> float:
    return max(0.0, _f((cfg.get("risk") or {}).get("usdc_reserve_ratio"), 0.0))


def _reserved_spot_buy_qty(s: AccountSnapshot, cfg: dict[str, Any], price: float) -> float:
    """Return spot BTC buy size after reserving USDC for perp margin."""
    if price <= 0.0:
        return 0.0
    nav = s.equity_usd + s.spot_btc * price
    free_usdc = max(0.0, s.spot_usdc_free)
    if str(s.account_mode or "") == "unified":
        # Unified spot cash can be nominally free while still required by the
        # cross-perp maintenance calculation.  Hyperliquid exposes the stricter
        # spendable truth separately; a missing/zero value therefore fails
        # closed instead of falling back to the larger bookkeeping balance.
        free_usdc = min(
            free_usdc,
            max(0.0, s.spot_usdc_available_after_maintenance),
        )
    spendable = max(0.0, free_usdc * 0.999 - _usdc_reserve_ratio(cfg) * nav)
    return spendable / price


def _usdc_reserve_warning(cfg: dict[str, Any]) -> str | None:
    ratio = _usdc_reserve_ratio(cfg)
    if ratio <= 0.0:
        return None
    leverage = _f((cfg.get("execution") or {}).get("leverage"), 10.0)
    if leverage <= 0.0:
        return None
    min_ratio = 1.0 / (1.0 + leverage)
    if ratio < min_ratio:
        return f"usdc_reserve_ratio_too_low_for_perp_margin:{ratio:g}"
    return None


def _fresh_from_snapshot(snapshot: AccountSnapshot, price: float, *, variant: str = VARIANT_BASE) -> BotState:
    if snapshot.perp_short_qty > 0.0:
        strategy = StrategyState(
            state=HEDGED,
            hedge_entry=snapshot.perp_short_entry,
            hedge_low=snapshot.perp_short_entry,
            naked_entry=price,
        )
    else:
        strategy = StrategyState(state=NAKED_LONG, naked_entry=price)
    state = BotState.fresh()
    state.strategy = strategy
    state.last_price = price
    return state


def _position_invariant_errors(
    state_name: str,
    snapshot: AccountSnapshot,
    *,
    variant: str,
    min_btc: float = 1e-8,
    require_unified: bool = False,
) -> list[str]:
    """Return exchange-truth violations for one canonical FSM state."""
    errors: list[str] = []
    for key in ('spot_btc', 'perp_long_qty', 'perp_short_qty', 'equity_usd'):
        value = getattr(snapshot, key)
        if isinstance(value, bool) or not math.isfinite(value) or (key != 'equity_usd' and value < 0):
            errors.append(f'invalid_account_field:{key}')
    if errors:
        return errors
    if require_unified and str(snapshot.account_mode or "") != "unified":
        errors.append(f"account_mode_not_unified:{snapshot.account_mode or 'unknown'}")
    tol = max(min_btc, 1e-5, snapshot.spot_btc * 0.002)
    if snapshot.spot_btc <= min_btc:
        errors.append("no_spot_ubtc")
    if snapshot.perp_short_qty > tol and snapshot.perp_long_qty > tol:
        errors.append("simultaneous_long_and_short")

    def drift(label: str, qty: float) -> str:
        if snapshot.spot_btc <= min_btc:
            return f"{label}:spot_unavailable"
        return f"{label}:{abs(snapshot.spot_btc - qty) / snapshot.spot_btc:.1%}"

    if state_name == HEDGED:
        if snapshot.perp_long_qty > tol:
            errors.append("state_hedged_but_live_long")
        if snapshot.perp_short_qty <= min_btc:
            errors.append("state_hedged_but_no_short")
        elif abs(snapshot.spot_btc - snapshot.perp_short_qty) > tol:
            errors.append(drift("short_not_equal_spot", snapshot.perp_short_qty))
    elif state_name == NAKED_LONG:
        if snapshot.perp_short_qty > tol:
            errors.append("state_naked_but_live_short")
        if variant == VARIANT_BASE:
            if snapshot.perp_long_qty > tol:
                errors.append("base_naked_but_live_long")
        elif variant == VARIANT_UNHEDGE_2X:
            if snapshot.perp_long_qty <= min_btc:
                errors.append("unhedge_naked_but_no_long")
            elif abs(snapshot.spot_btc - snapshot.perp_long_qty) > tol:
                errors.append(drift("long_not_equal_spot", snapshot.perp_long_qty))
        else:
            errors.append(f"unknown_variant:{variant}")
    else:
        errors.append(f"unknown_state:{state_name}")
    return errors


def _monitor_warnings(
    state: BotState,
    snapshot: AccountSnapshot,
    *,
    variant: str = VARIANT_BASE,
    min_btc: float = 1e-8,
) -> list[str]:
    return _position_invariant_errors(
        state.strategy.state,
        snapshot,
        variant=variant,
        min_btc=min_btc,
    )


def _require_live_invariants(
    state_name: str,
    snapshot: AccountSnapshot,
    *,
    variant: str,
    context: str,
    require_unified: bool = False,
) -> None:
    errors = _position_invariant_errors(
        state_name,
        snapshot,
        variant=variant,
        require_unified=require_unified,
    )
    if errors:
        raise RuntimeError(f"live_position_invariant_failed:{context}:{','.join(errors)}")


def _known_long_stop_open(state: BotState, snapshot: AccountSnapshot) -> bool:
    if not state.long_stop_oid:
        return False
    return any(int(stop.get("oid") or 0) == int(state.long_stop_oid) for stop in snapshot.long_stops)


def _status_text(row: Any) -> str:
    return str(row or "").lower()


def _order_status_filled(row: Any) -> bool:
    return (isinstance(row, dict) and row.get('status') == 'order'
            and isinstance(row.get('order'), dict) and row['order'].get('status') == 'filled')


def _order_status_canceled(row: Any) -> bool:
    return (isinstance(row, dict) and row.get('status') == 'order'
            and isinstance(row.get('order'), dict)
            and row['order'].get('status') in {'canceled', 'marginCanceled', 'reduceOnlyCanceled', 'rejected'})


def _long_stop_filled(state: BotState, snapshot: AccountSnapshot, account: Any) -> bool:
    """Classify vanished long leg using the stored stop order, not price rebound."""
    if not state.long_stop_oid:
        return False
    if _known_long_stop_open(state, snapshot):
        return False
    status = (
        _retry_call(
            lambda: account.order_status(int(state.long_stop_oid)),
            attempts=3,
            backoff_seconds=0.5,
        )
        if hasattr(account, "order_status")
        else {}
    )
    if _order_status_filled(status):
        return True
    if _order_status_canceled(status):
        return False
    # Unknown is not evidence of a fill. Fail closed and retry/reconcile later;
    # opening a short from an unconfirmed stop would manufacture a new position.
    return False


def _base_interval_ms(cfg: dict[str, Any]) -> int:
    raw = str((cfg.get("strategy") or {}).get("base", "15m"))
    try:
        value = int(raw[:-1])
    except ValueError:
        return 15 * 60_000
    unit = raw[-1]
    if unit == "m":
        return value * 60_000
    if unit == "h":
        return value * 60 * 60_000
    if unit == "d":
        return value * 24 * 60 * 60_000
    return 15 * 60_000


def _gap_auto_recovery_settings(cfg: dict[str, Any]) -> tuple[bool, int]:
    raw = ((cfg.get("execution") or {}).get("gap_auto_recovery") or {})
    return bool(raw.get("enabled", False)), int(raw.get("max_hold_bars", 8))


def _gap_recovery_truth(account: Any) -> tuple[AccountSnapshot, AccountSnapshot, list[dict[str, Any]]]:
    if not hasattr(account, "snapshot_many") or not hasattr(account, "open_orders"):
        raise RuntimeError("gap_truth_capability_missing")
    snapshots = _retry_call(
        lambda: account.snapshot_many(symbols=("BTC", "ETH"), spot_token="UBTC"),
        attempts=3,
        backoff_seconds=0.5,
    )
    if not isinstance(snapshots, dict) or "BTC" not in snapshots or "ETH" not in snapshots:
        raise RuntimeError("gap_truth_snapshot_incomplete")
    orders = _retry_call(lambda: account.open_orders(), attempts=3, backoff_seconds=0.5)
    return snapshots["BTC"], snapshots["ETH"], list(orders or [])


def _build_runtime(cfg: dict[str, Any], client: Any | None, account: Any | None):
    if client is None:
        execution = cfg.get("execution", {}) or {}
        hl = cfg.get("hyperliquid", {}) or {}
        client = _retry_call(
            lambda: HyperliquidHodlClient.from_env(
                execution.get("env_path", "configs/.env.mainnet"),
                base_url=hl.get("base_url", "https://api.hyperliquid.xyz"),
                timeout_seconds=int(hl.get("timeout_seconds", 10)),
            ),
            attempts=3,
            backoff_seconds=1.0,
        )
    info = client.exchange.info
    if account is None:
        account = HyperliquidAccountMonitor(info, client.account_address)
    return client, account, info


def _drop_dust_spot_buys(routes, cfg: dict[str, Any], price: float):
    """Skip sub-min-notional spot buy-backs.

    HL rejects spot orders below `min_notional_usd`; a dust UNHEDGE buy-back
    would otherwise crash the loop. Only the optional spot buy is dropped, never
    a structural perp leg. The next run sizes again from the live snapshot.
    """
    min_notional = _f((cfg.get("risk") or {}).get("min_notional_usd"), 0.0)
    if min_notional <= 0.0 or price <= 0.0:
        return list(routes)
    kept = []
    for route in routes:
        if route.method == "spot_market_buy":
            notional = _f(route.kwargs.get("qty_btc_est")) * price
            if notional < min_notional:
                continue
        kept.append(route)
    return kept


def _min_notional(cfg: dict[str, Any]) -> float:
    return _f((cfg.get("risk") or {}).get("min_notional_usd"), 0.0)


def _tradeable_btc(qty: float, cfg: dict[str, Any], price: float) -> bool:
    if qty <= 1e-8:
        return False
    min_notional = _min_notional(cfg)
    return min_notional <= 0.0 or price <= 0.0 or qty * price >= min_notional


def _snapshot_debt_ratio(snapshot: AccountSnapshot, price: float) -> float | None:
    if snapshot.borrowed_usdc <= 0.0 or snapshot.spot_btc <= 0.0 or price <= 0.0:
        return None
    return snapshot.borrowed_usdc / (snapshot.spot_btc * price)


def _local_ack(note: str, intent: OrderIntent | None = None) -> dict[str, Any]:
    return {
        "method": "local_ack",
        "kwargs": {"note": note},
        "local_only": True,
        "dry_run": False,
        **({"intent": intent.leg} if intent is not None else {}),
    }


def _audit_spot_order_oids(audits: list[dict[str, Any]]) -> list[int]:
    out: list[int] = []
    for row in audits:
        if row.get("method") != "spot_market_buy":
            continue
        response = row.get("response") or {}
        oid = response.get("orderId") or response.get("oid")
        if oid is not None:
            out.append(int(oid))
    return out


def _remember_bot_spot_oids(state: BotState, oids: list[int], *, limit: int = 500) -> bool:
    if not oids:
        return False
    seen = set(state.bot_spot_oids)
    changed = False
    for oid in oids:
        if oid not in seen:
            state.bot_spot_oids.append(oid)
            seen.add(oid)
            changed = True
    if len(state.bot_spot_oids) > limit:
        state.bot_spot_oids = state.bot_spot_oids[-limit:]
    return changed


def _audit_changes_account(audits: list[dict[str, Any]]) -> bool:
    changing = {"market_open", "market_close", "spot_market_buy"}
    return any(row.get("method") in changing and row.get("response") for row in audits)


def _positive_finite(value: Any) -> float | None:
    parsed = _f(value, float("nan"))
    return parsed if math.isfinite(parsed) and parsed > 0.0 else None


def _weighted_fill_price(audits: list[dict[str, Any]], *, intent_leg: str) -> float | None:
    """Aggregate partial fills using executedQty × avgPrice."""
    total_qty = 0.0
    total_notional = 0.0
    for row in audits:
        if row.get("intent") != intent_leg:
            continue
        response = row.get("response") or {}
        qty = _positive_finite(response.get("executedQty"))
        avg_price = _positive_finite(response.get("avgPrice"))
        if response and (qty is None or avg_price is None):
            return None
        if qty is None:
            continue
        total_qty += qty
        total_notional += qty * avg_price
    if total_qty <= 0.0:
        return None
    return total_notional / total_qty


def _confirmed_transition_price(
    action: str,
    audits: list[dict[str, Any]],
    snapshot: AccountSnapshot,
    *,
    market_price: float,
    production_lock: bool,
) -> float:
    if action == HEDGE:
        fill_price = _positive_finite(snapshot.perp_short_entry)
        source = "confirmed_short_entry"
    elif action == UNHEDGE:
        fill_price = _weighted_fill_price(audits, intent_leg="perp_short")
        source = "close_short_avgPrice"
    else:
        raise ValueError(f"unsupported transition action:{action}")
    if fill_price is not None:
        return fill_price
    if production_lock:
        raise RuntimeError(f"missing_valid_transition_fill_price:{action}:{source}")
    fallback = _positive_finite(market_price)
    if fallback is None:
        raise RuntimeError(f"missing_valid_transition_fill_price:{action}:market")
    return fallback


def _execute_event_live(event, cfg: dict[str, Any], client: Any, account: Any,
                        params: StrategyParams, *, price: float = 0.0) -> list[dict[str, Any]]:
    """Execute one transition idempotently from live account truth.

    Each leg refreshes the HL snapshot before sizing. If a previous tick already
    completed a leg but failed later, the retry skips the completed leg and only
    sends the missing quantity.
    """
    execution = cfg.get("execution", {}) or {}
    variant = _variant(cfg)
    perp_symbol = execution.get("perp_symbol", "BTC")
    spot_symbol = execution.get("spot_symbol", "UBTC/USDC")
    out: list[dict[str, Any]] = []

    def snap() -> AccountSnapshot:
        return _retry_call(
            lambda: account.snapshot(symbol=perp_symbol, spot_token="UBTC"),
            attempts=3,
            backoff_seconds=0.5,
        )

    production_lock = bool(execution.get("production_lock", False))
    intents = list(event.intents)
    if getattr(event, "action", None) == UNHEDGE and not any(intent.leg == "spot" for intent in intents):
        insert_at = next(
            (idx + 1 for idx, intent in enumerate(intents) if intent.leg == "perp_short"),
            0,
        )
        intents.insert(insert_at, OrderIntent("spot", "buy", 0.0, note="recover_live_free_usdc"))
    if any(intent.leg == "perp_long" and intent.side == "buy" for intent in intents):
        before = snap()
        debt_ratio = _snapshot_debt_ratio(before, price)
        max_debt_ratio = _f((cfg.get("risk") or {}).get("max_debt_ratio"), 0.60)
        if debt_ratio is not None and debt_ratio > max_debt_ratio:
            ack = _local_ack("debt_cap", OrderIntent("perp_long", "skip", note="debt_cap"))
            ack["debt_ratio"] = debt_ratio
            ack["max_debt_ratio"] = max_debt_ratio
            return [ack]
    for intent in intents:
        if intent.side in ("skip", "filled"):
            out.append(_local_ack(intent.note or intent.side, intent))
            continue
        if variant == VARIANT_BASE and intent.leg in {"perp_long", "perp_long_stop"}:
            raise RuntimeError(f"base_variant_rejected_intent:{intent.leg}:{intent.side}")
        max_attempts = 3 if production_lock and intent.leg in {"perp_long", "perp_short", "spot"} else 1
        for _attempt in range(max_attempts):
            s = snap()
            adjusted: OrderIntent | None = None
            note = ""
            if intent.leg == "perp_long" and intent.side == "sell" and intent.reduce_only:
                qty = s.perp_long_qty
                if _tradeable_btc(qty, cfg, price):
                    adjusted = OrderIntent("perp_long", "sell", qty, reduce_only=True, note=intent.note)
                else:
                    note = "perp_long_already_closed_or_dust"
            elif intent.leg == "perp_short" and intent.side == "buy" and intent.reduce_only:
                qty = s.perp_short_qty
                if _tradeable_btc(qty, cfg, price):
                    adjusted = OrderIntent("perp_short", "buy", qty, reduce_only=True, note=intent.note)
                else:
                    note = "perp_short_already_closed_or_dust"
            elif intent.leg == "perp_short" and intent.side == "sell":
                target = s.spot_btc
                missing = max(0.0, target - s.perp_short_qty)
                if _tradeable_btc(missing, cfg, price):
                    adjusted = OrderIntent("perp_short", "sell", missing, note=intent.note)
                else:
                    note = "perp_short_already_open_or_dust"
            elif intent.leg == "perp_long" and intent.side == "buy":
                debt_ratio = _snapshot_debt_ratio(s, price)
                max_debt_ratio = _f((cfg.get("risk") or {}).get("max_debt_ratio"), 0.60)
                if debt_ratio is not None and debt_ratio > max_debt_ratio:
                    ack = _local_ack("debt_cap", OrderIntent("perp_long", "skip", note="debt_cap"))
                    ack["debt_ratio"] = debt_ratio
                    ack["max_debt_ratio"] = max_debt_ratio
                    out.append(ack)
                    break
                target = s.spot_btc
                missing = max(0.0, target - s.perp_long_qty)
                if _tradeable_btc(missing, cfg, price):
                    adjusted = OrderIntent("perp_long", "buy", missing, note=intent.note)
                else:
                    note = "perp_long_already_open_or_dust"
            elif intent.leg == "spot" and intent.side == "buy":
                # Use true free USDC, not the paper PnL estimate. This absorbs real
                # fees/slippage and makes retry after a successful close_short/close_long
                # safe: the second tick buys only what is actually available.
                qty = _reserved_spot_buy_qty(s, cfg, price)
                if _tradeable_btc(qty, cfg, price):
                    adjusted = OrderIntent("spot", "buy", qty, note="use_live_free_usdc")
                else:
                    note = "spot_usdc_not_available_or_dust"
            elif intent.leg == "perp_long_stop" and intent.side == "sell" and intent.reduce_only:
                qty = s.perp_long_qty
                if _tradeable_btc(qty, cfg, price):
                    adjusted = OrderIntent(
                        "perp_long_stop", "sell", qty, reduce_only=True,
                        trigger_px=intent.trigger_px, note=intent.note,
                    )
                else:
                    note = "perp_long_stop_no_live_long"
            else:
                raise ValueError(f"unsupported live intent: {intent}")

            if adjusted is None:
                out.append(_local_ack(note, intent))
                break
            routes = route_intents((adjusted,), perp_symbol=perp_symbol, spot_symbol=spot_symbol)
            if any(route.method == "market_open" for route in routes) and hasattr(client, "update_leverage"):
                client.update_leverage(perp_symbol, int(execution.get("leverage", 10)), True)
            rows = execute_routes(client, routes, dry_run=False)
            out.extend(rows)
            response = (rows[-1].get("response") or {}) if rows else {}
            filled = _f(response.get("executedQty"))
            if intent.leg == "spot":
                if not production_lock or filled >= adjusted.qty_btc * 0.999:
                    break
                if filled > 0.0:
                    for progress_attempt in range(3):
                        progressed = snap().spot_btc >= s.spot_btc + filled * 0.9
                        if progressed:
                            break
                        if progress_attempt < 2:
                            time.sleep(0.25 * (progress_attempt + 1))
                    else:
                        raise RuntimeError("partial_fill_snapshot_not_visible:spot")
            elif intent.leg in {"perp_long", "perp_short"}:
                if not production_lock or filled >= adjusted.qty_btc * 0.999:
                    break
                if filled > 0.0:
                    def progress_visible(after: AccountSnapshot) -> bool:
                        if intent.leg == "perp_long" and intent.side == "buy":
                            return after.perp_long_qty >= s.perp_long_qty + filled * 0.9
                        if intent.leg == "perp_long":
                            return after.perp_long_qty <= max(0.0, s.perp_long_qty - filled * 0.9)
                        if intent.side == "sell":
                            return after.perp_short_qty >= s.perp_short_qty + filled * 0.9
                        return after.perp_short_qty <= max(0.0, s.perp_short_qty - filled * 0.9)

                    for progress_attempt in range(3):
                        if progress_visible(snap()):
                            break
                        if progress_attempt < 2:
                            time.sleep(0.25 * (progress_attempt + 1))
                    else:
                        raise RuntimeError(f"partial_fill_snapshot_not_visible:{intent.leg}")
            elif intent.leg not in {"perp_long", "perp_short"}:
                break
    return out


def _execute_event(event, cfg: dict[str, Any], client: Any, *, live: bool, price: float = 0.0,
                   account: Any | None = None, params: StrategyParams | None = None) -> list[dict[str, Any]]:
    if live:
        if account is None or params is None:
            raise RuntimeError("live execution requires account and params for idempotent sizing")
        return _execute_event_live(event, cfg, client, account, params, price=price)
    execution = cfg.get("execution", {}) or {}
    routes = list(
        route_intents(
            event.intents,
            perp_symbol=execution.get("perp_symbol", "BTC"),
            spot_symbol=execution.get("spot_symbol", "UBTC/USDC"),
        )
    )
    routes = _drop_dust_spot_buys(routes, cfg, price)
    return execute_routes(client, routes, dry_run=not live)


def _long_stop_matches(stop: dict[str, Any], intent: OrderIntent) -> bool:
    from bot.live_safety import stop_matches, stop_price
    return stop_matches(stop, stop_price(intent.trigger_px, 0), intent.qty_btc)


def _verify_long_stop_truth(
    account: Any,
    cfg: dict[str, Any],
    intent: OrderIntent | None,
) -> dict[str, Any] | None:
    """Require exchange truth to show zero or exactly one canonical LONG SL."""
    symbol = (cfg.get("execution", {}) or {}).get("perp_symbol", "BTC")
    last: tuple[dict[str, Any], ...] = ()
    for attempt in range(3):
        snapshot = _retry_call(
            lambda: account.snapshot(symbol=symbol, spot_token="UBTC"),
            attempts=3,
            backoff_seconds=0.5,
        )
        last = tuple(snapshot.long_stops)
        if intent is None:
            if not last:
                return None
        elif len(last) == 1 and _long_stop_matches(last[0], intent):
            return last[0]
        if attempt < 2:
            time.sleep(0.5 * (attempt + 1))
    if intent is None:
        raise RuntimeError(f"long_stop_protection_failed:expected_zero:live={len(last)}")
    matching = sum(1 for stop in last if _long_stop_matches(stop, intent))
    raise RuntimeError(
        "long_stop_protection_failed:"
        f"expected_unique:live={len(last)}:matching={matching}:"
        f"trigger={intent.trigger_px:.8f}:qty={intent.qty_btc:.8f}"
    )


def _maintain_long_stop(state: BotState, snapshot: AccountSnapshot, cfg: dict[str, Any], client: Any,
                        params: StrategyParams, *, live: bool, price: float = 0.0,
                        account: Any | None = None) -> list[dict[str, Any]]:
    if _variant(cfg) != VARIANT_UNHEDGE_2X:
        return []
    if state.strategy.state == NAKED_LONG and snapshot.perp_long_qty > 0 and not _positive_finite(state.strategy.naked_entry):
        raise RuntimeError('missing valid naked_entry; preserve existing protection')
    intent = long_stop_intent(state.strategy, snapshot.perp_long_qty, params)
    existing = list(snapshot.long_stops)
    production_lock = bool((cfg.get("execution") or {}).get("production_lock", False))
    if intent is None:
        audit: list[dict[str, Any]] = []
        if live:
            symbol = (cfg.get("execution", {}) or {}).get("perp_symbol", "BTC")
            for stop in existing:
                # Mirror the other branches: record the cancel instead of letting a
                # single failure abort the tick. Under production_lock the truth
                # re-read below still fails closed if any stop actually survived.
                try:
                    client.cancel(symbol, int(stop["oid"]))
                    audit.append({"method": "cancel", "kwargs": {"symbol": symbol, "oid": int(stop["oid"])}})
                except Exception as exc:  # noqa: BLE001
                    audit.append({"method": "cancel", "kwargs": {"symbol": symbol, "oid": int(stop["oid"])}, "error": str(exc)})
            if production_lock:
                if account is None:
                    raise RuntimeError("long_stop_protection_failed:missing_account")
                _verify_long_stop_truth(account, cfg, None)
            state.long_stop_oid = None
            state.long_stop_trigger = 0.0
            state.long_stop_qty = 0.0
            state.protection_status = "not_required"
            state.protection_error = ""
        return audit

    match = next((s for s in existing if _long_stop_matches(s, intent)), None)
    if match is not None:
        audit: list[dict[str, Any]] = []
        if live:
            symbol = (cfg.get("execution", {}) or {}).get("perp_symbol", "BTC")
            for stop in existing:
                if int(stop.get("oid") or 0) == int(match["oid"]):
                    continue
                try:
                    client.cancel(symbol, int(stop["oid"]))
                    audit.append({"method": "cancel", "kwargs": {"symbol": symbol, "oid": int(stop["oid"])}})
                except Exception as exc:  # noqa: BLE001
                    audit.append({"method": "cancel", "kwargs": {"symbol": symbol, "oid": int(stop["oid"])}, "error": str(exc)})
        verified = match
        if live and production_lock:
            if account is None:
                raise RuntimeError("long_stop_protection_failed:missing_account")
            verified = _verify_long_stop_truth(account, cfg, intent) or match
        state.long_stop_oid = int(verified["oid"])
        state.long_stop_trigger = _f(verified.get("trigger_px"))
        state.long_stop_qty = _f(verified.get("sz"))
        state.protection_status = "protected"
        state.protection_error = ""
        return audit

    event = type("StopEvent", (), {"intents": (intent,)})()
    audit = _execute_event(event, cfg, client, live=live, price=price, account=account, params=params)
    if live:
        response = next((row.get("response") for row in audit if row.get("method") == "place_trigger"), {})
        if response and response.get("orderId") is not None:
            state.long_stop_oid = int(response.get("orderId"))
            state.long_stop_trigger = intent.trigger_px
            state.long_stop_qty = intent.qty_btc
            symbol = (cfg.get("execution", {}) or {}).get("perp_symbol", "BTC")
            for stop in existing:
                try:
                    client.cancel(symbol, int(stop["oid"]))
                    audit.append({"method": "cancel", "kwargs": {"symbol": symbol, "oid": int(stop["oid"])}})
                except Exception as exc:  # noqa: BLE001
                    audit.append({"method": "cancel", "kwargs": {"symbol": symbol, "oid": int(stop["oid"])}, "error": str(exc)})
        if production_lock:
            if account is None:
                raise RuntimeError("long_stop_protection_failed:missing_account")
            verified = _verify_long_stop_truth(account, cfg, intent)
            assert verified is not None
            state.long_stop_oid = int(verified["oid"])
            state.long_stop_trigger = _f(verified.get("trigger_px"))
            state.long_stop_qty = _f(verified.get("sz"))
        if not state.long_stop_oid:
            raise RuntimeError("long_stop_protection_failed:missing_order_id")
        state.protection_status = "protected"
        state.protection_error = ""
    return audit


def _maintain_naked_overlay(state: BotState, snapshot: AccountSnapshot, cfg: dict[str, Any], client: Any,
                            params: StrategyParams, *, live: bool, price: float = 0.0,
                            account: Any | None = None) -> list[dict[str, Any]]:
    risk = cfg.get("risk", {}) or {}
    if _variant(cfg) != VARIANT_UNHEDGE_2X or not risk.get("reconcile_overlay", False):
        return []
    execution = cfg.get("execution") or {}
    if execution.get("execution_target") == "mainnet" and execution.get("production_lock") is True:
        raise RuntimeError("legacy LONG refill is research-only; forbidden on production mainnet")
    if state.strategy.state != NAKED_LONG or snapshot.perp_short_qty > 1e-8:
        return []
    desired = snapshot.spot_btc
    missing = desired - snapshot.perp_long_qty
    if desired <= 0.0 or missing <= max(1e-8, desired * 0.01):
        return []
    max_debt_ratio = _f(risk.get("max_debt_ratio"), 0.60)
    debt_ratio = _snapshot_debt_ratio(snapshot, price)
    if debt_ratio is not None and debt_ratio > max_debt_ratio:
        ack = _local_ack("debt_cap", OrderIntent("perp_long", "skip", missing, note="debt_cap"))
        ack["dry_run"] = not live
        ack["debt_ratio"] = debt_ratio
        ack["max_debt_ratio"] = max_debt_ratio
        return [ack]
    event = type("OverlayEvent", (), {"intents": (OrderIntent("perp_long", "buy", missing),)})()
    audit = _execute_event(event, cfg, client, live=live, price=price, account=account, params=params)
    return audit


def _run_legacy(
    config_path: str = str(ROOT / "configs" / "config.yaml"),
    *,
    execute: bool = False,
    client: Any | None = None,
    account: Any | None = None,
    signal: MarketSignal | None = None,
    now_ms: int | None = None,
) -> str:
    cfg = load_config(config_path)
    execution = cfg.get("execution", {}) or {}
    live = bool(execute) and str(execution.get("execution_target", "none")).lower() == "mainnet"
    production_lock = bool(execution.get("production_lock", False))
    variant = _variant(cfg)
    params = _strategy_params(cfg)
    client, account, info = _build_runtime(cfg, client, account)
    if live and production_lock:
        from bot.live_engine import run
        return run(cfg, client, account, info, signal=signal, now_ms=now_ms)
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if signal is None:
        strat = cfg.get("strategy", {}) or {}
        signals = _retry_call(
            lambda: load_market_signals(
                info,
                symbol=execution.get("perp_symbol", strat.get("symbol", "BTC")),
                base_interval=strat.get("base", "15m"),
                ema_interval=strat.get("ema_timeframe", "1d"),
                now_ms=now_ms,
            ),
            attempts=3,
            backoff_seconds=1.0,
        )
        signal = signals[-1]
    else:
        signals = [signal]

    def snapshot_now() -> AccountSnapshot:
        return _retry_call(
            lambda: account.snapshot(symbol=execution.get("perp_symbol", "BTC"), spot_token="UBTC"),
            attempts=3,
            backoff_seconds=0.5,
        )

    def confirmed_snapshot(state_name: str, *, context: str) -> AccountSnapshot:
        last_snapshot: AccountSnapshot | None = None
        last_errors: list[str] = []
        for attempt in range(3):
            last_snapshot = snapshot_now()
            last_errors = _position_invariant_errors(
                state_name,
                last_snapshot,
                variant=variant,
                require_unified=production_lock,
            )
            if not last_errors:
                return last_snapshot
            if attempt < 2:
                time.sleep(0.5 * (attempt + 1))
        raise RuntimeError(f"live_position_invariant_failed:{context}:{','.join(last_errors)}")

    snapshot = snapshot_now()
    store_path = execution.get("state_path") or str(ROOT / "data" / "fsm_state.json")
    store = StateStore(store_path)
    state_exists = Path(store_path).exists()
    state = store.load() if state_exists else _fresh_from_snapshot(snapshot, signal.last_price, variant=variant)

    def maintain_long_protection(
        target_state: BotState,
        target_snapshot: AccountSnapshot,
        *,
        price: float,
    ) -> list[dict[str, Any]]:
        try:
            return _maintain_long_stop(
                target_state,
                target_snapshot,
                cfg,
                client,
                params,
                live=live,
                price=price,
                account=account,
            )
        except Exception as exc:
            target_state.protection_status = "error"
            target_state.protection_error = f"{type(exc).__name__}:{exc}"
            if live:
                target_state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                store.save(target_state)
            raise
    # Persist the live daily EMA21 + close so the dashboard can render EMA21 /
    # deviation and recompute the cross-down trigger (mirrors hl-btc-lever). As
    # BotState fields these carry through every replace()/save path below.
    warnings = _monitor_warnings(state, snapshot, variant=variant)
    if live:
        reserve_warning = _usdc_reserve_warning(cfg)
        if reserve_warning is not None:
            warnings.append(reserve_warning)
    audits: list[dict[str, Any]] = []
    decision = Decision(HOLD, "no_new_bar")
    action_note = "no_new_bar"

    if state_exists:
        signals_to_process = [s for s in signals if s.bar_open_ms > state.last_bar_ms]
    else:
        signals_to_process = [signal]
    base_ms = _base_interval_ms(cfg)
    gap_frozen = bool(
        state_exists
        and signals_to_process
        and (
            len(signals_to_process) > 1
            or signals_to_process[0].bar_open_ms > state.last_bar_ms + base_ms
        )
    )
    gap_auto_recovered = False
    gap_auto_refusal = ""
    if gap_frozen:
        auto_enabled, max_hold_bars = _gap_auto_recovery_settings(cfg)
        if live and production_lock and auto_enabled:
            assessment = assess_hold_history(
                state,
                signals_to_process,
                params=params,
                base_ms=base_ms,
                max_bars=max_hold_bars,
            )
            gap_auto_refusal = assessment.reason if not assessment.eligible else ""
            if assessment.eligible and assessment.latest is not None:
                try:
                    truth_btc, truth_eth, truth_orders = _gap_recovery_truth(account)
                    invariant_errors = _position_invariant_errors(
                        state.strategy.state,
                        truth_btc,
                        variant=variant,
                    )
                    if invariant_errors:
                        gap_auto_refusal = "position_invariant_failed:" + ",".join(invariant_errors)
                    else:
                        from bot.live_safety import size_decimals
                        gap_auto_refusal = operational_truth_error(
                            state,
                            btc=truth_btc,
                            eth=truth_eth,
                            open_orders=truth_orders,
                            sz_decimals=size_decimals(info),
                            stop_fraction=params.naked_stop_frac,
                        ) or ""
                    if not gap_auto_refusal:
                        old_last_bar_ms = state.last_bar_ms
                        next_state = replace(
                            state,
                            strategy=assessment.strategy,
                            last_bar_ms=assessment.latest.bar_open_ms,
                            ema_i=assessment.latest.ema,
                            c_i=assessment.latest.close,
                            last_price=assessment.latest.last_price,
                            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        )
                        backup = backup_state_file(store_path, label="pre_auto_gap")
                        store.save(next_state)
                        state = next_state
                        snapshot = truth_btc
                        warnings = _monitor_warnings(state, snapshot, variant=variant)
                        reserve_warning = _usdc_reserve_warning(cfg)
                        if reserve_warning is not None:
                            warnings.append(reserve_warning)
                        warnings.append(
                            "gap_auto_recovered:"
                            f"new_bars={assessment.skipped_bars}:"
                            f"last_bar_ms={old_last_bar_ms}:"
                            f"latest_bar_ms={assessment.latest.bar_open_ms}:"
                            f"backup={backup.name}"
                        )
                        action_note = "gap_auto_recovered"
                        gap_auto_recovered = True
                except Exception as exc:  # noqa: BLE001 - any uncertainty keeps the GAP frozen
                    gap_auto_refusal = f"auto_recovery_failed:{type(exc).__name__}:{exc}"
        if not gap_auto_recovered:
            warning = (
                "gap_frozen:"
                f"new_bars={len(signals_to_process)}:"
                f"last_bar_ms={state.last_bar_ms}:"
                f"latest_bar_ms={signals_to_process[-1].bar_open_ms}"
            )
            if gap_auto_refusal:
                warning += f":auto_recovery_refused={gap_auto_refusal}"
            warnings.append(warning)
            action_note = "gap_frozen"

    # B-split: the persisted reduce-only stop has a positive size, live LONG is
    # zero, and the exchange confirms the stop reached a filled terminal state.
    stop_trigger = state.long_stop_trigger or (
        state.strategy.naked_entry * (1.0 - params.naked_stop_frac)
        if state.strategy.naked_entry
        else 0.0
    )
    is_split = bool(
        not gap_frozen
        and variant == VARIANT_UNHEDGE_2X
        and split_fired(
            state.strategy,
            snapshot.perp_long_qty,
            long_stop_oid=state.long_stop_oid,
            long_stop_qty=state.long_stop_qty,
            tol_btc=1e-8,
        )
    )
    is_split = bool(is_split and _long_stop_filled(state, snapshot, account))

    if not gap_frozen and live and production_lock and not is_split:
        errors = _position_invariant_errors(
            state.strategy.state,
            snapshot,
            variant=variant,
            require_unified=production_lock,
        )
        repairable_long_gap = bool(
            errors
            and variant == VARIANT_UNHEDGE_2X
            and state.strategy.state == NAKED_LONG
            and (cfg.get("risk") or {}).get("reconcile_overlay", False)
            and snapshot.perp_short_qty <= 1e-8
            and all(error.startswith(("unhedge_naked_but_no_long", "long_not_equal_spot")) for error in errors)
        )
        if repairable_long_gap:
            audits.extend(_maintain_naked_overlay(
                state, snapshot, cfg, client, params,
                live=True, price=signal.last_price, account=account,
            ))
            snapshot = confirmed_snapshot(NAKED_LONG, context="pre_trade_reconcile")
            warnings = _monitor_warnings(state, snapshot, variant=variant)
        else:
            _require_live_invariants(
                state.strategy.state,
                snapshot,
                variant=variant,
                context="pre_trade",
                require_unified=production_lock,
            )

    if gap_frozen:
        pass
    elif is_split:
        next_state = replace(state)
        event = complete_split_hedge(
            next_state.strategy,
            long_stop_qty=state.long_stop_qty,
            spot_btc=snapshot.spot_btc,
            trigger_px=stop_trigger,
        )
        next_state.last_bar_ms = signal.bar_open_ms
        audits.extend(_execute_event(event, cfg, client, live=live, price=signal.last_price,
                                     account=account, params=params))
        action_note = event.reason
        if live:
            refreshed = (
                confirmed_snapshot(event.state_to, context="post_split")
                if production_lock
                else snapshot_now()
            )
            snapshot = refreshed
        anchor = _confirmed_transition_price(
            HEDGE,
            audits,
            snapshot,
            market_price=signal.last_price,
            production_lock=live and production_lock,
        )
        next_state.strategy = apply_fill(next_state.strategy, HEDGE, anchor)[0]
        next_state.long_stop_oid = None
        next_state.long_stop_trigger = 0.0
        next_state.long_stop_qty = 0.0
        audits.extend(maintain_long_protection(next_state, snapshot, price=signal.last_price))
        next_state.last_price = signal.last_price
        if live:
            next_state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            store.save(next_state)
        state = next_state
    else:
        if signals_to_process:
            for idx, sig in enumerate(signals_to_process):
                is_latest_signal = idx == len(signals_to_process) - 1
                state.ema_i = sig.ema
                state.c_i = sig.close
                strategy_for_decision = update_hedge_low(state.strategy, sig.close)
                decision = decide(
                    strategy_for_decision,
                    close=sig.close,
                    prev_close=sig.prev_close,
                    ema=sig.ema,
                    prev_ema=sig.prev_ema,
                    params=params,
                )
                if decision.action != HOLD:
                    next_state = replace(state, strategy=strategy_for_decision)
                    event = execute_transition(
                        next_state.strategy,
                        decision,
                        variant=variant,
                        spot_btc=snapshot.spot_btc,
                        long_btc=snapshot.perp_long_qty,
                        short_btc=snapshot.perp_short_qty,
                    )
                    next_state.last_bar_ms = sig.bar_open_ms
                    audits.extend(_execute_event(event, cfg, client, live=live, price=sig.last_price,
                                                 account=account, params=params))
                    action_note = f"{decision.action}:{decision.reason}"
                    if live:
                        refreshed = (
                            confirmed_snapshot(event.state_to, context="post_transition")
                            if production_lock
                            else snapshot_now()
                        )
                        snapshot = refreshed
                    anchor = _confirmed_transition_price(
                        decision.action,
                        audits,
                        snapshot,
                        market_price=sig.last_price,
                        production_lock=live and production_lock,
                    )
                    next_state.strategy = apply_fill(next_state.strategy, decision.action, anchor)[0]
                    audits.extend(maintain_long_protection(next_state, snapshot, price=sig.last_price))
                    next_state.last_price = sig.last_price
                    if live:
                        next_state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                        store.save(next_state)
                    state = next_state
                    break
                state.strategy = strategy_for_decision
                state.last_bar_ms = sig.bar_open_ms
                action_note = decision.reason
                if is_latest_signal:
                    overlay_audit = _maintain_naked_overlay(
                        state, snapshot, cfg, client, params,
                        live=live, price=sig.last_price, account=account,
                    )
                    audits.extend(overlay_audit)
                    if live:
                        if _audit_changes_account(overlay_audit):
                            snapshot = (
                                confirmed_snapshot(state.strategy.state, context="post_reconcile")
                                if production_lock
                                else snapshot_now()
                            )
                        stop_audit = maintain_long_protection(
                            state,
                            snapshot,
                            price=sig.last_price,
                        )
                        audits.extend(stop_audit)
                        state.last_price = sig.last_price
                        state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                        store.save(state)
        else:
            overlay_audit = _maintain_naked_overlay(
                state, snapshot, cfg, client, params,
                live=live, price=signal.last_price, account=account,
            )
            audits.extend(overlay_audit)
            if live:
                if _audit_changes_account(overlay_audit):
                    snapshot = (
                        confirmed_snapshot(state.strategy.state, context="post_reconcile")
                        if production_lock
                        else snapshot_now()
                    )
                audits.extend(maintain_long_protection(
                    state,
                    snapshot,
                    price=signal.last_price,
                ))
                state.last_price = signal.last_price
                state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                store.save(state)

    if live:
        state_dirty = _remember_bot_spot_oids(state, _audit_spot_order_oids(audits))
        if _audit_changes_account(audits):
            try:
                snapshot = snapshot_now()
            except Exception as exc:  # noqa: BLE001 - post-trade telemetry must not block
                warnings.append(f"post-trade snapshot refresh failed (ignored): {exc}")
        if state_dirty:
            state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            store.save(state)

    mode = "mainnet" if live else "report_only"
    ubtc_value = snapshot.spot_btc * signal.last_price
    # equity_usd = perp accountValue (held margin + perp uPnL) + free spot USDC.
    # NAV adds the UBTC inventory market value, the strategy's primary asset.
    nav_usd = snapshot.equity_usd + ubtc_value

    # NAV time-series telemetry: append one line per live tick (full USD NAV +
    # UBTC stack) for the dashboard's dense balance curve. Pure telemetry ->
    # fail-open: a write failure loses one point but must never block trading.
    nav_store_path = execution.get("nav_store") or str(Path(store_path).parent / "nav_snapshots.jsonl")
    if live and nav_usd > 0:
        try:
            NavSnapshotStore(nav_store_path).append(
                ts=now_ms, nav=nav_usd, spot_btc=snapshot.spot_btc, state=state.strategy.state,
            )
        except Exception as exc:  # noqa: BLE001 - telemetry write must not block trading
            warnings.append(f"nav snapshot append failed (ignored): {exc}")

    if live:
        cashflow_path = execution.get("cashflow_store") or str(Path(store_path).parent / "cashflows.jsonl")
        lookback_ms = int(_f(execution.get("cashflow_lookback_days"), 3.0) * 24 * 60 * 60 * 1000)
        try:
            sync_spot_cashflows(
                account=account,
                info=info,
                cashflow_path=cashflow_path,
                nav_path=nav_store_path,
                now_ms=now_ms,
                spot_symbol=execution.get("spot_symbol", "UBTC/USDC"),
                spot_token="UBTC",
                ignored_oids=state.bot_spot_oids,
                lookback_ms=lookback_ms,
            )
        except Exception as exc:  # noqa: BLE001 - cashflow telemetry must not block trading
            warnings.append(f"cashflow sync failed (ignored): {exc}")

    if live:
        heartbeat_path = execution.get("main_heartbeat_path") or str(
            Path(store_path).parent / "main_engine_heartbeat.json"
        )
        try:
            heartbeat_store = MainEngineHeartbeatStore(heartbeat_path)
            if gap_frozen:
                # GAP 不是成功 tick：立即冻结 Overlay 新风险，但不得把成功时间续租。
                try:
                    previous = heartbeat_store.load()
                except FileNotFoundError:
                    previous = None
                if previous is not None:
                    heartbeat_store.save(
                        replace(
                            previous,
                            fsm_state=state.strategy.state,
                            bar_open_ms=signal.bar_open_ms,
                            new_risk_allowed=False,
                            account_mode=str(getattr(snapshot, "account_mode", "") or ""),
                        )
                    )
            else:
                heartbeat_store.save(
                    MainEngineHeartbeat(
                        successful_at_ms=now_ms,
                        fsm_state=state.strategy.state,
                        bar_open_ms=signal.bar_open_ms,
                        new_risk_allowed=True,
                        account_mode=str(getattr(snapshot, "account_mode", "") or ""),
                    )
                )
        except Exception as exc:  # noqa: BLE001 - heartbeat failure must stop Overlay, not base
            warnings.append(f"main heartbeat write failed (overlay will freeze): {exc}")

    return reporting.render({
        "mode": mode,
        "bar_open_ms": signal.bar_open_ms,
        "state": state.strategy.state,
        "action_note": action_note,
        "spot_btc": snapshot.spot_btc,
        "equity_usd": snapshot.equity_usd,  # USDC-side equity
        "nav_usd": nav_usd,
        "last": signal.last_price,
        "ema": signal.ema,
        "naked_entry": state.strategy.naked_entry,
        "hedge_entry": state.strategy.hedge_entry,
        "hedge_low": state.strategy.hedge_low,
        "perp_long_qty": snapshot.perp_long_qty,
        "perp_long_entry": snapshot.perp_long_entry,
        "perp_short_qty": snapshot.perp_short_qty,
        "perp_short_entry": snapshot.perp_short_entry,
        "perp_upl": snapshot.perp_upl,
        "naked_stop_frac": params.naked_stop_frac,
        "tp_frac": params.tp_frac,
        "sl_frac": params.sl_frac,
        "warnings": warnings,
        "audits": audits,
    })


def run_once(config_path: str = str(ROOT / 'configs' / 'config.yaml'), *, execute=False,
             client=None, account=None, signal=None, now_ms=None):
    """All writable direct and scheduled entry points share a per-state lock."""
    from contextlib import nullcontext
    cfg = load_config(config_path)
    ex = cfg['execution']
    live = execute and ex.get('execution_target') == 'mainnet'
    if live and ex.get('production_lock') is not True:
        raise RuntimeError('mainnet execution requires production_lock=true; research is report-only')
    store = StateStore(ex.get('state_path', str(ROOT / 'data' / 'fsm_state.json')))
    with store.lock() if live else nullcontext():
        return _run_legacy(config_path, execute=execute, client=client, account=account,
                           signal=signal, now_ms=now_ms)


def main() -> int:
    ap = argparse.ArgumentParser(description="hl-btc-hodl state engine")
    ap.add_argument("--config", default=str(ROOT / "configs" / "config.yaml"))
    ap.add_argument("--execute", action="store_true", help="place live orders only when execution_target=mainnet")
    args = ap.parse_args()
    try:
        print(run_once(args.config, execute=args.execute))
        return 0
    except Exception as exc:
        print(f'🚨 本轮失败：{type(exc).__name__}: {exc}', flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
