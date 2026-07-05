#!/usr/bin/env python3
from __future__ import annotations

import argparse
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bot.config import load_config
from bot.cashflow import sync_spot_cashflows
from bot.execution_plan import (
    FeeConfig,
    OrderIntent,
    complete_split_hedge,
    execute_transition,
    long_stop_intent,
    split_fired,
)
from bot.hl_order_router import execute_routes, route_intents
from bot.market_data import MarketSignal, load_market_signal, load_market_signals
from bot import reporting
from bot.state_store import BotState, NavSnapshotStore, StateStore
from exchange.hl_account import AccountSnapshot, HyperliquidAccountMonitor
from exchange.hl_client import HyperliquidHodlClient
from strategy.models import HEDGE, HOLD, HEDGED, NAKED_LONG, UNHEDGE, Decision, StrategyParams, StrategyState
from strategy.state_machine import decide, update_hedge_low

ROOT = Path(__file__).resolve().parent.parent


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _strategy_params(cfg: dict[str, Any]) -> StrategyParams:
    strat = cfg.get("strategy", {}) or {}
    return StrategyParams(
        tp_pct=_f(strat.get("tp_pct"), 4.0),
        sl_pct=_f(strat.get("sl_pct"), 3.0),
        naked_stop_pct=_f(strat.get("naked_stop_pct"), 5.0),
        long_overlay_mult=_f(strat.get("long_overlay_mult"), 1.0),
    )


def _fees(cfg: dict[str, Any]) -> FeeConfig:
    execution = cfg.get("execution", {}) or {}
    return FeeConfig(
        slip=_f(execution.get("slip"), 0.0005),
        perp_fee=_f(execution.get("perp_fee"), 0.0005),
        spot_fee=_f(execution.get("spot_fee"), 0.0010),
    )


def _usdc_reserve_ratio(cfg: dict[str, Any]) -> float:
    return max(0.0, _f((cfg.get("risk") or {}).get("usdc_reserve_ratio"), 0.0))


def _reserved_spot_buy_qty(s: AccountSnapshot, cfg: dict[str, Any], price: float) -> float:
    """Return spot BTC buy size after reserving USDC for perp margin."""
    if price <= 0.0:
        return 0.0
    nav = s.equity_usd + s.spot_btc * price
    spendable = max(0.0, s.spot_usdc_free * 0.999 - _usdc_reserve_ratio(cfg) * nav)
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


def _fresh_from_snapshot(snapshot: AccountSnapshot, price: float) -> BotState:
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
    state.ledger.spot_btc = snapshot.spot_btc
    state.ledger.long_qty = snapshot.perp_long_qty if strategy.state == NAKED_LONG else 0.0
    state.ledger.long_entry = snapshot.perp_long_entry if strategy.state == NAKED_LONG else 0.0
    state.ledger.short_qty = snapshot.perp_short_qty if strategy.state == HEDGED else 0.0
    state.ledger.short_entry = snapshot.perp_short_entry if strategy.state == HEDGED else 0.0
    state.last_price = price
    return state


def _sync_quantities(state: BotState, snapshot: AccountSnapshot) -> None:
    state.ledger.spot_btc = snapshot.spot_btc
    if state.strategy.state == HEDGED:
        state.ledger.short_qty = snapshot.perp_short_qty
        state.ledger.short_entry = snapshot.perp_short_entry or state.ledger.short_entry
        state.ledger.long_qty = 0.0
        state.ledger.long_entry = 0.0
    else:
        state.ledger.long_qty = snapshot.perp_long_qty
        state.ledger.long_entry = snapshot.perp_long_entry or state.ledger.long_entry
        state.ledger.short_qty = 0.0
        state.ledger.short_entry = 0.0


def _monitor_warnings(state: BotState, snapshot: AccountSnapshot, *, min_btc: float = 1e-8) -> list[str]:
    warnings: list[str] = []
    if snapshot.spot_btc <= min_btc:
        warnings.append("no_spot_ubtc")
    if state.strategy.state == HEDGED and snapshot.perp_short_qty <= min_btc:
        warnings.append("state_hedged_but_no_short")
    if state.strategy.state == NAKED_LONG and snapshot.perp_short_qty > min_btc:
        warnings.append("state_naked_but_live_short")
    if state.strategy.state == HEDGED and snapshot.spot_btc > min_btc and snapshot.perp_short_qty > min_btc:
        diff = abs(snapshot.spot_btc - snapshot.perp_short_qty) / snapshot.spot_btc
        if diff > 0.02:
            warnings.append(f"short_not_equal_spot:{diff:.1%}")
    if state.strategy.state == NAKED_LONG and snapshot.perp_long_qty > min_btc and snapshot.spot_btc > min_btc:
        diff = abs(snapshot.spot_btc - snapshot.perp_long_qty) / snapshot.spot_btc
        if diff > 0.02:
            warnings.append(f"long_not_equal_spot:{diff:.1%}")
    return warnings


def _known_long_stop_open(state: BotState, snapshot: AccountSnapshot) -> bool:
    if not state.long_stop_oid:
        return False
    return any(int(stop.get("oid") or 0) == int(state.long_stop_oid) for stop in snapshot.long_stops)


def _status_text(row: Any) -> str:
    return str(row or "").lower()


def _order_status_filled(row: Any) -> bool:
    text = _status_text(row)
    return "filled" in text or "triggered" in text


def _order_status_canceled(row: Any) -> bool:
    text = _status_text(row)
    return "canceled" in text or "cancelled" in text or "rejected" in text or "not found" in text


def _long_stop_filled(state: BotState, snapshot: AccountSnapshot, account: Any) -> bool:
    """Classify vanished long leg using the stored stop order, not price rebound."""
    if not state.long_stop_oid:
        return False
    if _known_long_stop_open(state, snapshot):
        return False
    status = account.order_status(int(state.long_stop_oid)) if hasattr(account, "order_status") else {}
    if _order_status_filled(status):
        return True
    if _order_status_canceled(status):
        return False
    # If the old stop is no longer open and the long leg is gone, hedge rather than
    # silently re-open risk. A true manual close should leave the stop open, or show
    # a canceled terminal status.
    return True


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


def _guard_routes(routes, cfg: dict[str, Any], *, live: bool) -> None:
    if not live:
        return
    execution = cfg.get("execution", {}) or {}
    max_order_btc = _f(execution.get("max_order_btc"), 0.001)
    if max_order_btc <= 0:
        raise ValueError("execution.max_order_btc must be positive for live execution")
    for route in routes:
        qty = _f(route.kwargs.get("sz") or route.kwargs.get("qty_btc_est"))
        if qty > max_order_btc:
            raise RuntimeError(f"route {route.method} qty {qty:.8f} BTC exceeds max_order_btc {max_order_btc:.8f}")


def _build_runtime(cfg: dict[str, Any], client: Any | None, account: Any | None):
    if client is None:
        execution = cfg.get("execution", {}) or {}
        hl = cfg.get("hyperliquid", {}) or {}
        client = HyperliquidHodlClient.from_env(
            execution.get("env_path", "configs/.env.mainnet"),
            base_url=hl.get("base_url", "https://api.hyperliquid.xyz"),
            timeout_seconds=int(hl.get("timeout_seconds", 10)),
        )
    info = client.exchange.info
    if account is None:
        account = HyperliquidAccountMonitor(info, client.account_address)
    return client, account, info


def _drop_dust_spot_buys(routes, cfg: dict[str, Any], price: float):
    """Skip sub-min-notional spot buy-backs.

    HL rejects spot orders below `min_notional_usd`; a dust UNHEDGE buy-back
    would otherwise crash the loop. Only the optional spot buy is dropped, never
    a structural perp leg. The skipped BTC self-heals: `_sync_quantities` resets
    `spot_btc` from the live snapshot on the next run.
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


def _ledger_debt_ratio(state: BotState, price: float) -> float | None:
    if state.ledger.usdc >= 0.0 or state.ledger.spot_btc <= 0.0 or price <= 0.0:
        return None
    return (-state.ledger.usdc) / (state.ledger.spot_btc * price)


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


def _execute_event_live(event, cfg: dict[str, Any], client: Any, account: Any,
                        params: StrategyParams, *, price: float = 0.0) -> list[dict[str, Any]]:
    """Execute one transition idempotently from live account truth.

    Each leg refreshes the HL snapshot before sizing. If a previous tick already
    completed a leg but failed later, the retry skips the completed leg and only
    sends the missing quantity.
    """
    execution = cfg.get("execution", {}) or {}
    perp_symbol = execution.get("perp_symbol", "BTC")
    spot_symbol = execution.get("spot_symbol", "UBTC/USDC")
    out: list[dict[str, Any]] = []

    def snap() -> AccountSnapshot:
        return account.snapshot(symbol=perp_symbol, spot_token="UBTC")

    bought_spot_this_event = False

    def buy_live_free_usdc(s: AccountSnapshot) -> AccountSnapshot:
        nonlocal bought_spot_this_event
        if bought_spot_this_event:
            return s
        qty = _reserved_spot_buy_qty(s, cfg, price)
        if not _tradeable_btc(qty, cfg, price):
            return s
        routes = route_intents(
            (OrderIntent("spot", "buy", qty, note="use_live_free_usdc"),),
            perp_symbol=perp_symbol,
            spot_symbol=spot_symbol,
        )
        _guard_routes(routes, cfg, live=True)
        out.extend(execute_routes(client, routes, dry_run=False))
        bought_spot_this_event = True
        return snap()

    for intent in event.intents:
        if intent.side in ("skip", "filled"):
            out.append(_local_ack(intent.note or intent.side, intent))
            continue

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
            s = buy_live_free_usdc(s)
            target = s.spot_btc
            missing = max(0.0, target - s.perp_short_qty)
            if _tradeable_btc(missing, cfg, price):
                adjusted = OrderIntent("perp_short", "sell", missing, note=intent.note)
            else:
                note = "perp_short_already_open_or_dust"
        elif intent.leg == "perp_long" and intent.side == "buy":
            s = buy_live_free_usdc(s)
            target = s.spot_btc * params.long_overlay_mult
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
                bought_spot_this_event = True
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
            continue
        routes = route_intents((adjusted,), perp_symbol=perp_symbol, spot_symbol=spot_symbol)
        _guard_routes(routes, cfg, live=True)
        if any(route.method == "market_open" for route in routes) and hasattr(client, "update_leverage"):
            client.update_leverage(perp_symbol, int(execution.get("leverage", 10)), True)
        out.extend(execute_routes(client, routes, dry_run=False))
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
    _guard_routes(routes, cfg, live=live)
    if live and any(route.method == "market_open" for route in routes) and hasattr(client, "update_leverage"):
        client.update_leverage(execution.get("perp_symbol", "BTC"), int(execution.get("leverage", 10)), True)
    return execute_routes(client, routes, dry_run=not live)


def _cancel_long_stops(snapshot: AccountSnapshot, cfg: dict[str, Any], client: Any, state: BotState, *, live: bool) -> list[dict[str, Any]]:
    """Cancel resting reduce-only long-stop triggers when leaving NAKED_LONG.

    A `cross_dn`/`naked_stop` HEDGE transition closes the long leg but does not
    consume the resting intrabar stop; without this it is orphaned on the book.
    """
    symbol = (cfg.get("execution", {}) or {}).get("perp_symbol", "BTC")
    out: list[dict[str, Any]] = []
    if live:
        for stop in snapshot.long_stops:
            oid = stop.get("oid")
            if oid is None:
                continue
            try:
                client.cancel(symbol, int(oid))
                out.append({"method": "cancel", "kwargs": {"symbol": symbol, "oid": int(oid)}, "local_only": False})
            except Exception as exc:  # noqa: BLE001 - surface but do not abort the transition
                out.append({"method": "cancel", "kwargs": {"symbol": symbol, "oid": int(oid)}, "error": str(exc)})
    state.long_stop_oid = None
    state.long_stop_trigger = 0.0
    state.long_stop_qty = 0.0
    return out


def _maintain_long_stop(state: BotState, snapshot: AccountSnapshot, cfg: dict[str, Any], client: Any,
                        params: StrategyParams, *, live: bool, price: float = 0.0,
                        account: Any | None = None) -> list[dict[str, Any]]:
    strat = cfg.get("strategy", {}) or {}
    if not strat.get("naked_stop_intrabar", False):
        return []
    intent = long_stop_intent(state.strategy, state.ledger, params)
    existing = list(snapshot.long_stops)
    if intent is None:
        if live:
            symbol = (cfg.get("execution", {}) or {}).get("perp_symbol", "BTC")
            for stop in existing:
                client.cancel(symbol, int(stop["oid"]))
            state.long_stop_oid = None
            state.long_stop_trigger = 0.0
            state.long_stop_qty = 0.0
        return []

    def _matches(stop: dict[str, Any]) -> bool:
        trigger_ok = abs(_f(stop.get("trigger_px")) - intent.trigger_px) <= max(1.0, intent.trigger_px * 0.002)
        qty_ok = abs(_f(stop.get("sz")) - intent.qty_btc) <= max(1e-8, intent.qty_btc * 0.01)
        return trigger_ok and qty_ok

    match = next((s for s in existing if _matches(s)), None)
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
        state.long_stop_oid = int(match["oid"])
        state.long_stop_trigger = _f(match.get("trigger_px"))
        state.long_stop_qty = _f(match.get("sz"))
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
    return audit


def _maintain_naked_overlay(state: BotState, snapshot: AccountSnapshot, cfg: dict[str, Any], client: Any,
                            params: StrategyParams, *, live: bool, price: float = 0.0,
                            account: Any | None = None) -> list[dict[str, Any]]:
    execution = cfg.get("execution", {}) or {}
    if not execution.get("reconcile_overlay", True):
        return []
    if state.strategy.state != NAKED_LONG or snapshot.perp_short_qty > 1e-8:
        return []
    desired = snapshot.spot_btc * params.long_overlay_mult
    missing = desired - snapshot.perp_long_qty
    if desired <= 0.0 or missing <= max(1e-8, desired * 0.01):
        return []
    max_debt_ratio = _f((cfg.get("risk") or {}).get("max_debt_ratio"), 0.60)
    debt_ratio = _ledger_debt_ratio(state, price)
    if debt_ratio is not None and debt_ratio > max_debt_ratio:
        ack = _local_ack("debt_cap", OrderIntent("perp_long", "skip", missing, note="debt_cap"))
        ack["dry_run"] = not live
        ack["debt_ratio"] = debt_ratio
        ack["max_debt_ratio"] = max_debt_ratio
        return [ack]
    event = type("OverlayEvent", (), {"intents": (OrderIntent("perp_long", "buy", missing),)})()
    audit = _execute_event(event, cfg, client, live=live, price=price, account=account, params=params)
    if live:
        response = next((row.get("response") for row in audit if row.get("method") == "market_open"), {})
        if response:
            filled = _f(response.get("executedQty"), missing)
            state.ledger.long_qty = snapshot.perp_long_qty + filled
            state.ledger.long_entry = _f(response.get("avgPrice"), state.ledger.long_entry)
    return audit


def run_once(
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
    params = _strategy_params(cfg)
    fees = _fees(cfg)
    client, account, info = _build_runtime(cfg, client, account)
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if signal is None:
        strat = cfg.get("strategy", {}) or {}
        signals = load_market_signals(
            info,
            symbol=execution.get("perp_symbol", strat.get("symbol", "BTC")),
            base_interval=strat.get("base", "15m"),
            ema_interval=strat.get("ema_timeframe", "1d"),
            now_ms=now_ms,
        )
        signal = signals[-1]
    else:
        signals = [signal]
    snapshot = account.snapshot(symbol=execution.get("perp_symbol", "BTC"), spot_token="UBTC")
    store_path = execution.get("state_path") or str(ROOT / "data" / "fsm_state.json")
    store = StateStore(store_path)
    state_exists = Path(store_path).exists()
    state = store.load() if state_exists else _fresh_from_snapshot(snapshot, signal.last_price)
    # Persist the live daily EMA21 + close so the dashboard can render EMA21 /
    # deviation and recompute the cross-down trigger (mirrors hl-btc-lever). As
    # BotState fields these carry through every replace()/save path below.
    state.ema_i = signal.ema
    state.c_i = signal.close
    warnings = _monitor_warnings(state, snapshot)
    if live:
        reserve_warning = _usdc_reserve_warning(cfg)
        if reserve_warning is not None:
            warnings.append(reserve_warning)
    audits: list[dict[str, Any]] = []
    decision = Decision(HOLD, "no_new_bar")
    action_note = "no_new_bar"

    # B-split: a resting long stop fired intrabar; local ledger still has long, live account does not.
    stop_trigger = state.long_stop_trigger or (
        state.strategy.naked_entry * (1.0 - params.naked_stop_frac)
        if state.strategy.naked_entry
        else 0.0
    )
    is_split = split_fired(
        state.strategy,
        state.ledger,
        snapshot.perp_long_qty,
        has_anchor=bool(state.long_stop_oid),
        tol_btc=1e-8,
    )
    if is_split and not _long_stop_filled(state, snapshot, account):
        is_split = False
        if live:
            audits.extend(_cancel_long_stops(snapshot, cfg, client, state, live=live))
        state.long_stop_oid = None
        state.long_stop_trigger = 0.0
        state.long_stop_qty = 0.0
        action_note = "manual_close_reconcile"

    if is_split:
        next_state = replace(state, ledger=replace(state.ledger))
        new_strategy, event = complete_split_hedge(
            next_state.strategy,
            next_state.ledger,
            trigger_px=state.long_stop_trigger or state.strategy.naked_entry * (1.0 - params.naked_stop_frac),
            proxy_px=signal.last_price,
            params=params,
            fees=fees,
        )
        next_state.strategy = new_strategy
        next_state.last_bar_ms = signal.bar_open_ms
        audits = _execute_event(event, cfg, client, live=live, price=signal.last_price,
                                account=account, params=params)
        action_note = event.reason
        if live:
            next_state.long_stop_oid = None
            next_state.long_stop_trigger = 0.0
            next_state.long_stop_qty = 0.0
            next_state.last_price = signal.last_price
            next_state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            store.save(next_state)
            state = next_state
    else:
        _sync_quantities(state, snapshot)
        if state_exists:
            signals_to_process = [s for s in signals if s.bar_open_ms > state.last_bar_ms]
        else:
            signals_to_process = [signal]
        if signals_to_process:
            base_ms = _base_interval_ms(cfg)
            if state_exists and (
                len(signals_to_process) > 1
                or signals_to_process[0].bar_open_ms > state.last_bar_ms + base_ms
            ):
                warnings.append(f"missed_bars_replayed:{len(signals_to_process)}")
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
                    next_state = replace(state, strategy=strategy_for_decision, ledger=replace(state.ledger))
                    new_strategy, event = execute_transition(
                        next_state.strategy,
                        next_state.ledger,
                        decision,
                        sig.last_price,
                        params,
                        fees,
                        max_debt_ratio=_f((cfg.get("risk") or {}).get("max_debt_ratio"), 0.60),
                    )
                    next_state.strategy = new_strategy
                    next_state.last_bar_ms = sig.bar_open_ms
                    audits = _execute_event(event, cfg, client, live=live, price=sig.last_price,
                                            account=account, params=params)
                    action_note = f"{decision.action}:{decision.reason}"
                    if decision.action == HEDGE:
                        # Leaving NAKED_LONG: drop the orphaned resting long-stop trigger.
                        audits.extend(_cancel_long_stops(snapshot, cfg, client, next_state, live=live))
                    if decision.action == UNHEDGE and live:
                        refreshed = account.snapshot(symbol=execution.get("perp_symbol", "BTC"), spot_token="UBTC")
                        audits.extend(_maintain_long_stop(
                            next_state, refreshed, cfg, client, params,
                            live=live, price=sig.last_price, account=account,
                        ))
                    if live:
                        next_state.last_price = sig.last_price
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
                        stop_audit = _maintain_long_stop(
                            state, snapshot, cfg, client, params,
                            live=live, price=sig.last_price, account=account,
                        )
                        audits.extend(stop_audit)
                        state.last_price = sig.last_price
                        state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                        store.save(state)
        else:
            audits.extend(_maintain_naked_overlay(
                state, snapshot, cfg, client, params,
                live=live, price=signal.last_price, account=account,
            ))
            if live:
                audits.extend(_maintain_long_stop(
                    state, snapshot, cfg, client, params,
                    live=live, price=signal.last_price, account=account,
                ))
                state.last_price = signal.last_price
                state.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
                store.save(state)

    if live:
        state_dirty = _remember_bot_spot_oids(state, _audit_spot_order_oids(audits))
        if _audit_changes_account(audits):
            try:
                snapshot = account.snapshot(
                    symbol=execution.get("perp_symbol", "BTC"),
                    spot_token="UBTC",
                )
                _sync_quantities(state, snapshot)
                state_dirty = True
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


def main() -> int:
    ap = argparse.ArgumentParser(description="hl-btc-hodl state engine")
    ap.add_argument("--config", default=str(ROOT / "configs" / "config.yaml"))
    ap.add_argument("--execute", action="store_true", help="place live orders only when execution_target=mainnet")
    args = ap.parse_args()
    print(run_once(args.config, execute=args.execute))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
