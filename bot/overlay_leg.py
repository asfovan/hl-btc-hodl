from __future__ import annotations

import argparse
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from bot.config import load_config
from bot.market_data import load_market_signal
from bot.overlay_state import OverlayBotState, OverlayNavStore, OverlayOrderAnchors, OverlayStateStore
from bot.state_engine import ROOT, _build_runtime, _f
from bot.state_store import StateStore
from exchange.hl_account import HyperliquidAccountMonitor
from exchange.hl_client import HyperliquidHodlClient
from strategy.overlay_machine import (
    OverlayLeg,
    OverlayParams,
    OverlayState,
    desired_entry_px,
    desired_sl_px,
    desired_tp_pxs,
    entry_notional,
    is_flat,
    on_anchor_update,
    on_entry_fill,
    on_reset,
    on_sl_fill,
    tp_leg_contracts,
)

_HODLOV_HEX = "484f444c4f56"
_SLOTS = {"e": "65", "t0": "30", "t1": "31", "t2": "32", "s": "73"}
_FILLED_STATUS = ("filled", "triggered")
_CANCELED_STATUS = ("canceled", "cancelled", "rejected", "not found")


@dataclass(frozen=True)
class OverlayResult:
    status: str
    actions: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    state: str = ""
    intent: dict[str, Any] | None = None


def _overlay_cfg(config: dict[str, Any]) -> dict[str, Any]:
    return dict(((config.get("strategy") or {}).get("overlay") or {}))


def _params(cfg: dict[str, Any]) -> OverlayParams:
    return OverlayParams(
        drop_trigger=_f(cfg.get("drop_trigger"), 0.10),
        mult=_f(cfg.get("mult"), 1.0),
        sl=_f(cfg.get("sl"), 0.05),
        tp_ladder=tuple(float(x) for x in cfg.get("tp_ladder", (1.0, 1.5, 2.0))),
        tp_splits=tuple(float(x) for x in cfg.get("tp_splits", (0.5, 0.25, 0.25))),
    )


def _slot_from_cloid(cloid: str) -> str:
    raw = str(cloid or "").lower()
    if not raw.startswith("0x" + _HODLOV_HEX) or len(raw) != 34:
        return ""
    slot = raw[14:16]
    for name, value in _SLOTS.items():
        if slot == value:
            return name
    return ""


def _cloid(slot: str, now_ms: int) -> str:
    slot_hex = _SLOTS[slot]
    tail = int(now_ms & ((1 << 72) - 1)).to_bytes(9, "big").hex()
    return "0x" + _HODLOV_HEX + slot_hex + tail


def _oid(row: dict[str, Any]) -> int | None:
    value = row.get("oid") or row.get("orderId")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _cl(row: dict[str, Any]) -> str:
    return str(row.get("cloid") or row.get("cloidHex") or row.get("clientOrderId") or row.get("clOrdId") or "")


def _side(row: dict[str, Any]) -> str:
    raw = str(row.get("side") or "").lower()
    if raw in ("b", "buy"):
        return "buy"
    if raw in ("a", "sell", "ask"):
        return "sell"
    return raw


def _px(row: dict[str, Any]) -> float:
    return _f(row.get("limitPx") or row.get("px") or row.get("triggerPx"))


def _sz(row: dict[str, Any]) -> float:
    return _f(row.get("sz") or row.get("origSz"))


def _is_trigger(row: dict[str, Any]) -> bool:
    order_type = str(row.get("orderType") or "").lower()
    return bool(row.get("isTrigger")) or bool(row.get("triggerPx")) or "stop" in order_type or "take profit" in order_type


def _is_sl(row: dict[str, Any], symbol: str) -> bool:
    if str(row.get("coin") or symbol) != symbol:
        return False
    order_type = str(row.get("orderType") or "").lower()
    tpsl = str(row.get("tpsl") or row.get("tpslType") or "").lower()
    return _is_trigger(row) and _side(row) == "sell" and bool(row.get("reduceOnly")) and (tpsl == "sl" or "stop" in order_type)


def _order_by_oid(rows: Iterable[dict[str, Any]], oid: int | None) -> dict[str, Any] | None:
    if oid is None:
        return None
    return next((row for row in rows if _oid(row) == oid), None)


def _orders_for_slot(rows: Iterable[dict[str, Any]], slot: str, symbol: str) -> list[dict[str, Any]]:
    return [row for row in rows if str(row.get("coin") or symbol) == symbol and _slot_from_cloid(_cl(row)) == slot]


def _overlay_sl_orders(rows: Iterable[dict[str, Any]], symbol: str) -> list[dict[str, Any]]:
    return [row for row in rows if _is_sl(row, symbol) and (_slot_from_cloid(_cl(row)) == "s" or _cl(row) == "")]


def _min_notional(config: dict[str, Any]) -> float:
    return _f((config.get("risk") or {}).get("min_notional_usd"), 10.0)


def _max_order_btc(config: dict[str, Any]) -> float:
    return _f((config.get("execution") or {}).get("max_order_btc"), 0.0)


def _size_step(client: Any, symbol: str) -> float:
    info = getattr(getattr(client, "exchange", None), "info", None)
    decimals = 5
    if info is not None:
        try:
            asset = info.name_to_asset(symbol)
            decimals = int(info.asset_to_sz_decimals[asset])
        except Exception:
            decimals = 5
    return 10 ** (-decimals)


def _round_size_down(size: float, step: float) -> float:
    if step <= 0:
        return max(0.0, size)
    return max(0.0, int(size / step) * step)


def _entry_rest_px(want_px: float, last_price: float, tick: float = 1.0) -> tuple[float, bool]:
    if last_price > 0 and last_price <= want_px:
        return max(tick, last_price - tick), True
    return want_px, False


def _ensure_state(store: OverlayStateStore, last_price: float, now_ms: int) -> OverlayBotState:
    state = store.load()
    if state is None:
        state = OverlayBotState.fresh(last_price, now_ms=now_ms)
    return state


def _main_heartbeat_warning(config: dict[str, Any], now_ms: int) -> str | None:
    """Require a recent main-engine state write before an independent overlay acts."""
    overlay_cfg = _overlay_cfg(config)
    if not overlay_cfg.get("require_main_heartbeat", True):
        return None
    execution = config.get("execution", {}) or {}
    state_path = Path(execution.get("state_path") or (ROOT / "data" / "fsm_state.json"))
    if not state_path.exists():
        return f"main engine heartbeat missing:{state_path}"
    try:
        updated_at = StateStore(state_path).load().updated_at
        dt = datetime.fromisoformat(updated_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_seconds = now_ms / 1000.0 - dt.timestamp()
    except Exception as exc:  # noqa: BLE001 - malformed heartbeat must freeze overlay
        return f"main engine heartbeat unreadable:{type(exc).__name__}: {exc}"
    max_age = max(60.0, _f(overlay_cfg.get("main_heartbeat_max_age_minutes"), 45.0) * 60.0)
    if age_seconds < -300.0:
        return f"main engine heartbeat is in the future:{age_seconds:.0f}s"
    if age_seconds > max_age:
        return f"main engine heartbeat stale:{age_seconds:.0f}s>{max_age:.0f}s"
    return None


def _save(store: OverlayStateStore, state: OverlayBotState, now_ms: int) -> None:
    state.updated_ms = now_ms
    store.save(state)


def _set_entry(state: OverlayBotState, oid: int | None, cloid: str | None) -> None:
    state.orders.entry_oid = oid
    state.orders.entry_cloid = cloid


def _set_tp(state: OverlayBotState, idx: int, oid: int | None, cloid: str | None) -> None:
    setattr(state.orders, f"tp{idx + 1}_oid", oid)
    setattr(state.orders, f"tp{idx + 1}_cloid", cloid)


def _get_tp(state: OverlayBotState, idx: int) -> tuple[int | None, str | None]:
    return getattr(state.orders, f"tp{idx + 1}_oid"), getattr(state.orders, f"tp{idx + 1}_cloid")


def _clear_tps(state: OverlayBotState) -> None:
    for idx in range(3):
        _set_tp(state, idx, None, None)


def _cancel(client: Any, symbol: str, oid: int | None, warnings: list[str], actions: list[str]) -> bool:
    if oid is None:
        return True
    try:
        client.cancel(symbol, int(oid))
        actions.append(f"cancel:{oid}")
        return True
    except Exception as exc:
        warnings.append(f"cancel {oid} failed:{type(exc).__name__}: {exc}")
        return False


def _place_limit(client: Any, symbol: str, is_buy: bool, size: float, px: float,
                 *, reduce_only: bool, cloid: str) -> tuple[int | None, str]:
    resp = client.place_limit_alo(symbol, is_buy, size, px, reduce_only=reduce_only, cloid=cloid)
    oid = resp.get("orderId") or resp.get("oid")
    return (int(oid) if oid is not None else None), cloid


def _place_sl(client: Any, symbol: str, size: float, trigger_px: float, cloid: str) -> tuple[int | None, str]:
    resp = client.place_trigger(symbol, False, size, trigger_px, "sl", True, cloid=cloid)
    oid = resp.get("orderId") or resp.get("oid")
    return (int(oid) if oid is not None else None), cloid


def _book_tp_progress(state: OverlayBotState, params: OverlayParams, live_size: float,
                      maker_fee: float, actions: list[str]) -> None:
    leg = state.leg
    step = 1e-10
    tp_pxs = desired_tp_pxs(leg.entry_px, params.drop_trigger, params.tp_ladder)
    tp_legs = tp_leg_contracts(leg.contracts_open, params.tp_splits, step)
    prev_remaining = leg.contracts_remaining
    live_size = max(0.0, live_size)
    filled_before = max(0.0, leg.contracts_open - prev_remaining)
    filled_after = min(leg.contracts_open, max(filled_before, leg.contracts_open - live_size))
    for idx, qty in enumerate(tp_legs):
        before_i = min(max(filled_before - sum(tp_legs[:idx]), 0.0), qty)
        after_i = min(max(filled_after - sum(tp_legs[:idx]), 0.0), qty)
        delta = after_i - before_i
        if delta > 1e-9:
            close_px = tp_pxs[idx]
            state.realized_usd += (close_px - leg.entry_px) * delta - close_px * delta * maker_fee
            actions.append(f"tp{idx + 1}_fill:{delta:.8f}")
        if after_i >= qty - 1e-9:
            leg.tp_done |= (1 << idx)
    leg.contracts_remaining = round(live_size, 10)
    leg.notional_usd = leg.contracts_remaining * leg.entry_px


def _status_text(row: Any) -> str:
    return str(row or "").lower()


def _classify_sl_terminal(account: Any, oid: int | None) -> bool | None:
    if oid is None or not hasattr(account, "order_status"):
        return None
    row = account.order_status(int(oid))
    text = _status_text(row)
    if any(s in text for s in _FILLED_STATUS):
        return True
    if any(s in text for s in _CANCELED_STATUS):
        return False
    return None


def _reconcile_fills(account: Any, client: Any, symbol: str, state: OverlayBotState,
                     params: OverlayParams, snapshot: Any, open_orders: list[dict[str, Any]],
                     last_price: float, maker_fee: float, taker_fee: float, sl_slip: float,
                     warnings: list[str], actions: list[str]) -> bool:
    leg = state.leg
    live_size = float(getattr(snapshot, "perp_long_qty", 0.0) or 0.0)
    live_entry = float(getattr(snapshot, "perp_long_entry", 0.0) or 0.0)
    tol = 1e-8

    if is_flat(leg):
        if live_size > tol:
            entry_px = live_entry or desired_entry_px(leg.anchor, params.drop_trigger)
            on_entry_fill(leg, entry_px, entry_px * live_size, live_size)
            _set_entry(state, None, None)
            actions.append(f"entry_fill:{live_size:.8f}")
            for row in _orders_for_slot(open_orders, "e", symbol):
                _cancel(client, symbol, _oid(row), warnings, actions)
        return True

    if live_size > leg.contracts_remaining + tol:
        filled_tp = max(0.0, leg.contracts_open - leg.contracts_remaining)
        extra = live_size - leg.contracts_remaining
        leg.entry_px = live_entry or leg.entry_px
        leg.contracts_open = round(live_size + filled_tp, 10)
        leg.contracts_remaining = live_size
        leg.notional_usd = leg.entry_px * leg.contracts_open
        actions.append(f"entry_extra_fill:{extra:.8f}")
        for row in _orders_for_slot(open_orders, "e", symbol):
            _cancel(client, symbol, _oid(row), warnings, actions)
        return True

    if live_size >= leg.contracts_remaining - tol:
        return True

    if live_size > tol:
        _book_tp_progress(state, params, live_size, maker_fee, actions)
        return True

    try:
        is_sl = _classify_sl_terminal(account, state.orders.sl_oid)
    except Exception as exc:
        warnings.append(f"SL terminal query failed:{type(exc).__name__}: {exc}; retry next tick")
        return False
    if is_sl is None:
        if state.orders.sl_oid is None:
            # 无 SL 锚(挂单一直失败/崩溃丢锚)且仓位已全平:没有可查的终态,等待不会收敛。
            # 镜像 OKX 版无锚兜底:按价位启发式归因,先 reset 回 FLAT(纸面归因误差仅诊断口径)。
            is_sl = last_price <= leg.entry_px
            warnings.append("full close without SL anchor; price-heuristic attribution "
                            f"({'SL' if is_sl else 'TP/manual'})")
        else:
            warnings.append("full close attribution unknown; retry next tick")
            return False
    if is_sl:
        sl_px = desired_sl_px(leg.entry_px, params.sl) * (1.0 - sl_slip)
        state.realized_usd += (sl_px - leg.entry_px) * leg.contracts_remaining - sl_px * leg.contracts_remaining * taker_fee
        on_sl_fill(leg)
        actions.append("sl_fill")
    else:
        _book_tp_progress(state, params, 0.0, maker_fee, actions)
    on_reset(leg, last_price)
    _set_entry(state, None, None)
    _clear_tps(state)
    state.orders.sl_oid = None
    state.orders.sl_cloid = None
    for row in open_orders:
        if _slot_from_cloid(_cl(row)) in ("t0", "t1", "t2", "s") or _is_sl(row, symbol):
            _cancel(client, symbol, _oid(row), warnings, actions)
    return True


def _desired_entry_size(config: dict[str, Any], overlay_cfg: dict[str, Any], snapshot: Any,
                        shared_btc: float, price: float, client: Any, symbol: str,
                        warnings: list[str]) -> tuple[float, float]:
    params = _params(overlay_cfg)
    want_notional = entry_notional(params.mult, shared_btc, price)
    leverage = _f(overlay_cfg.get("leverage"), _f((config.get("execution") or {}).get("leverage"), 5.0))
    cap = max(0.0, float(getattr(snapshot, "equity_usd", 0.0) or 0.0) * leverage * 0.9)
    if cap > 0 and want_notional > cap:
        warnings.append(f"overlay margin cap clipped notional {want_notional:.2f}->{cap:.2f}")
        want_notional = cap
    size = want_notional / price if price > 0 else 0.0
    max_btc = _max_order_btc(config)
    if max_btc > 0 and size > max_btc:
        warnings.append(f"overlay max_order_btc clipped size {size:.8f}->{max_btc:.8f}")
        size = max_btc
        want_notional = size * price
    step = _size_step(client, symbol)
    return _round_size_down(size, step), want_notional


def _cancel_flat_stale_sl(client: Any, symbol: str, state: OverlayBotState, open_orders: list[dict[str, Any]],
                          warnings: list[str], actions: list[str]) -> bool:
    stale = _overlay_sl_orders(open_orders, symbol)
    failed = []
    for row in stale:
        oid = _oid(row)
        if not _cancel(client, symbol, oid, warnings, actions):
            failed.append(row)
    if failed:
        state.orders.sl_oid = _oid(failed[0])
        state.orders.sl_cloid = _cl(failed[0]) or state.orders.sl_cloid
        warnings.append("overlay stale SL not fully canceled; skip new entry")
        return False
    state.orders.sl_oid = None
    state.orders.sl_cloid = None
    return True


def _maintain_entry(config: dict[str, Any], overlay_cfg: dict[str, Any], client: Any, symbol: str,
                    state: OverlayBotState, snapshot: Any, open_orders: list[dict[str, Any]],
                    shared_btc: float, last_price: float, now_ms: int,
                    warnings: list[str], actions: list[str], *, live: bool) -> None:
    params = _params(overlay_cfg)
    want_px = desired_entry_px(state.leg.anchor, params.drop_trigger)
    order_px, gapped = _entry_rest_px(want_px, last_price)
    want_size, want_notional = _desired_entry_size(
        config, overlay_cfg, snapshot, shared_btc, order_px, client, symbol, warnings,
    )
    min_notional = _min_notional(config)
    if want_size <= 0 or want_size * order_px < min_notional:
        warnings.append(f"overlay entry below min notional:{want_size * order_px:.2f}")
        return
    if not live:
        return

    present = _order_by_oid(open_orders, state.orders.entry_oid)
    if present is None:
        slot_orders = _orders_for_slot(open_orders, "e", symbol)
        present = slot_orders[0] if slot_orders else None
        if present is not None:
            _set_entry(state, _oid(present), _cl(present))
            actions.append(f"entry_adopt:{_oid(present)}")

    if present is not None:
        px_ok = abs(_px(present) - order_px) <= max(1.0, order_px * 0.001)
        sz_ok = abs(_sz(present) - want_size) <= max(1e-8, want_size * 0.01)
        if px_ok and sz_ok:
            return

    if gapped:
        warnings.append(f"entry trigger crossed; ALO repriced to {order_px:.1f}")
        actions.append(f"entry_gap_reprice:{order_px:.1f}")
    old_oid = state.orders.entry_oid
    cloid = _cloid("e", now_ms)
    try:
        new_oid, new_cloid = _place_limit(client, symbol, True, want_size, order_px, reduce_only=False, cloid=cloid)
        actions.append(f"entry_place:{want_size:.8f}")
    except Exception as exc:
        warnings.append(f"entry place failed:{type(exc).__name__}: {exc}")
        return
    if old_oid is not None and old_oid != new_oid:
        if not _cancel(client, symbol, old_oid, warnings, actions):
            _cancel(client, symbol, new_oid, warnings, actions)
            return
    _set_entry(state, new_oid, new_cloid)


def _tp_sizes(leg: OverlayLeg, params: OverlayParams, min_notional: float) -> list[float]:
    sizes = tp_leg_contracts(leg.contracts_open, params.tp_splits, 1e-10)
    pxs = desired_tp_pxs(leg.entry_px, params.drop_trigger, params.tp_ladder)
    if len(sizes) <= 1:
        return sizes
    for idx in range(len(sizes) - 1):
        if sizes[idx] > 0 and sizes[idx] * pxs[idx] < min_notional:
            sizes[-1] = round(sizes[-1] + sizes[idx], 10)
            sizes[idx] = 0.0
    return sizes


def _cancel_long_orphan_sls(client: Any, symbol: str, state: OverlayBotState,
                            open_orders: list[dict[str, Any]], warnings: list[str],
                            actions: list[str]) -> None:
    keep = state.orders.sl_oid
    for row in _overlay_sl_orders(open_orders, symbol):
        oid = _oid(row)
        if oid is not None and keep is not None and oid == keep:
            continue
        _cancel(client, symbol, oid, warnings, actions)


def _maintain_tp_sl(config: dict[str, Any], overlay_cfg: dict[str, Any], client: Any, symbol: str,
                    state: OverlayBotState, open_orders: list[dict[str, Any]], now_ms: int,
                    warnings: list[str], actions: list[str], *, live: bool) -> None:
    leg = state.leg
    params = _params(overlay_cfg)
    min_notional = _min_notional(config)
    if live:
        for row in _orders_for_slot(open_orders, "e", symbol):
            _cancel(client, symbol, _oid(row), warnings, actions)
        _cancel_long_orphan_sls(client, symbol, state, open_orders, warnings, actions)

    tp_pxs = desired_tp_pxs(leg.entry_px, params.drop_trigger, params.tp_ladder)
    sizes = _tp_sizes(leg, params, min_notional)
    total_filled = max(0.0, leg.contracts_open - leg.contracts_remaining)
    for idx, total in enumerate(sizes):
        oid, _old_cloid = _get_tp(state, idx)
        if leg.tp_done & (1 << idx):
            if live:
                _cancel(client, symbol, oid, warnings, actions)
            _set_tp(state, idx, None, None)
            continue
        already = min(max(total_filled - sum(sizes[:idx]), 0.0), total)
        remain = max(0.0, total - already)
        if remain <= 1e-9 or remain * tp_pxs[idx] < min_notional:
            continue
        if _order_by_oid(open_orders, oid) is not None:
            continue
        if not live:
            continue
        cloid = _cloid(f"t{idx}", now_ms + idx)
        try:
            new_oid, new_cloid = _place_limit(client, symbol, False, remain, tp_pxs[idx], reduce_only=True, cloid=cloid)
            _set_tp(state, idx, new_oid, new_cloid)
            actions.append(f"tp{idx + 1}_place:{remain:.8f}")
        except Exception as exc:
            warnings.append(f"tp{idx + 1} place failed:{type(exc).__name__}: {exc}")

    want_sl_px = desired_sl_px(leg.entry_px, params.sl)
    sl_row = _order_by_oid(open_orders, state.orders.sl_oid)
    sl_ok = False
    if sl_row is not None:
        px_ok = abs((_f(sl_row.get("triggerPx")) or _px(sl_row)) - want_sl_px) <= max(1.0, want_sl_px * 0.001)
        sz_ok = abs(_sz(sl_row) - leg.contracts_remaining) <= max(1e-8, leg.contracts_remaining * 0.01)
        sl_ok = px_ok and sz_ok
    if sl_ok or leg.contracts_remaining * want_sl_px < min_notional:
        return
    if not live:
        return
    old_oid = state.orders.sl_oid
    cloid = _cloid("s", now_ms)
    try:
        new_oid, new_cloid = _place_sl(client, symbol, leg.contracts_remaining, want_sl_px, cloid)
        state.orders.sl_oid = new_oid
        state.orders.sl_cloid = new_cloid
        actions.append(f"sl_place:{leg.contracts_remaining:.8f}")
    except Exception as exc:
        if old_oid is not None:
            warnings.append(f"sl place failed:{type(exc).__name__}: {exc}; keep old SL {old_oid}")
        else:
            warnings.append(f"sl place failed:{type(exc).__name__}: {exc}; no SL protection")
        return
    if old_oid is not None and old_oid != new_oid:
        if not _cancel(client, symbol, old_oid, warnings, actions):
            warnings.append(f"new SL {new_oid} anchored; old SL {old_oid} remains for next sweep")


def overlay_intent(config: dict[str, Any], state: OverlayBotState, shared_btc: float,
                   last_price: float, client: Any) -> dict[str, Any]:
    overlay_cfg = _overlay_cfg(config)
    params = _params(overlay_cfg)
    symbol = (config.get("execution") or {}).get("perp_symbol", "BTC")
    if is_flat(state.leg):
        epx = desired_entry_px(state.leg.anchor, params.drop_trigger)
        size, notional = _desired_entry_size(config, overlay_cfg, type("Snap", (), {"equity_usd": 0.0})(),
                                             shared_btc, epx, client, symbol, [])
        return {"state": "FLAT", "entry": {"px": epx, "sz": size, "notional_usd": notional}}
    return {
        "state": "LONG",
        "tp_pxs": desired_tp_pxs(state.leg.entry_px, params.drop_trigger, params.tp_ladder),
        "sl_px": desired_sl_px(state.leg.entry_px, params.sl),
        "remaining": state.leg.contracts_remaining,
    }


def maintain_overlay(config: dict[str, Any], client: Any, overlay_account: Any, main_account: Any,
                     store: OverlayStateStore, *, last_price: float, now_ms: int,
                     live: bool) -> OverlayResult:
    overlay_cfg = _overlay_cfg(config)
    if not overlay_cfg.get("enable", False):
        return OverlayResult(status="skipped", warnings=("overlay disabled",))
    if live:
        heartbeat_warning = _main_heartbeat_warning(config, now_ms)
        if heartbeat_warning is not None:
            return OverlayResult(status="frozen", warnings=(heartbeat_warning,))
    symbol = (config.get("execution") or {}).get("perp_symbol", "BTC")
    params = _params(overlay_cfg)
    maker_fee = _f(overlay_cfg.get("maker_fee"), 0.0002)
    taker_fee = _f(overlay_cfg.get("taker_fee"), 0.0005)
    sl_slip = _f(overlay_cfg.get("sl_slip"), 0.0005)
    actions: list[str] = []
    warnings: list[str] = []
    state = _ensure_state(store, last_price, now_ms)

    try:
        overlay_snapshot = overlay_account.snapshot(symbol=symbol, spot_token="UBTC")
        open_orders = list(overlay_account.open_orders())
        main_snapshot = main_account.snapshot(symbol=symbol, spot_token="UBTC")
    except Exception as exc:
        warnings.append(f"overlay truth read failed:{type(exc).__name__}: {exc}")
        return OverlayResult(status="error", warnings=tuple(warnings), state=state.leg.state.value)

    if float(getattr(overlay_snapshot, "perp_short_qty", 0.0) or 0.0) > 1e-8:
        warnings.append("overlay account has short BTC position; freeze")
        return OverlayResult(status="frozen", warnings=tuple(warnings), state=state.leg.state.value)

    if not live:
        if is_flat(state.leg):
            on_anchor_update(state.leg, last_price)
        intent = overlay_intent(config, state, float(getattr(main_snapshot, "spot_btc", 0.0) or 0.0), last_price, client)
        return OverlayResult(status="dry_run", warnings=tuple(warnings), state=state.leg.state.value, intent=intent)

    proceed = _reconcile_fills(
        overlay_account, client, symbol, state, params, overlay_snapshot, open_orders,
        last_price, maker_fee, taker_fee, sl_slip, warnings, actions,
    )
    if not proceed:
        _save(store, state, now_ms)
        return OverlayResult(status="waiting", actions=tuple(actions), warnings=tuple(warnings), state=state.leg.state.value)

    if is_flat(state.leg):
        on_anchor_update(state.leg, last_price)
        if _cancel_flat_stale_sl(client, symbol, state, open_orders, warnings, actions):
            _maintain_entry(
                config, overlay_cfg, client, symbol, state, overlay_snapshot, open_orders,
                float(getattr(main_snapshot, "spot_btc", 0.0) or 0.0), last_price, now_ms,
                warnings, actions, live=live,
            )
    else:
        _maintain_tp_sl(config, overlay_cfg, client, symbol, state, open_orders, now_ms, warnings, actions, live=live)

    _save(store, state, now_ms)
    return OverlayResult(status="ok", actions=tuple(actions), warnings=tuple(warnings), state=state.leg.state.value)


def _build_overlay_runtime(config: dict[str, Any], *, live: bool = False):
    overlay_cfg = _overlay_cfg(config)
    execution = config.get("execution") or {}
    hl = config.get("hyperliquid", {}) or {}
    overlay_client = HyperliquidHodlClient.from_env(
        overlay_cfg.get("env_path", "configs/.env.overlay"),
        base_url=hl.get("base_url", "https://api.hyperliquid.xyz"),
        timeout_seconds=int(hl.get("timeout_seconds", 10)),
    )
    overlay_account = HyperliquidAccountMonitor(overlay_client.exchange.info, overlay_client.account_address)
    _main_client, main_account, _info = _build_runtime(config, None, None)
    if live and hasattr(overlay_client, "update_leverage"):
        overlay_client.update_leverage(
            execution.get("perp_symbol", "BTC"),
            int(overlay_cfg.get("leverage", execution.get("leverage", 5))),
            True,
        )
    return overlay_client, overlay_account, main_account, overlay_client.exchange.info


def run_once(config_path: str = str(ROOT / "configs" / "config.yaml"), *, execute: bool = False,
             client: Any | None = None, overlay_account: Any | None = None,
             main_account: Any | None = None, signal: Any | None = None,
             now_ms: int | None = None) -> str:
    config = load_config(config_path)
    config["__config_path__"] = config_path
    overlay_cfg = _overlay_cfg(config)
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if not overlay_cfg.get("enable", False):
        return format_result(OverlayResult(status="skipped", warnings=("overlay disabled",)))
    live = (
        bool(execute)
        and bool(overlay_cfg.get("enable", False))
        and str((config.get("execution") or {}).get("execution_target", "")).lower() == "mainnet"
    )
    if live:
        heartbeat_warning = _main_heartbeat_warning(config, now_ms)
        if heartbeat_warning is not None:
            return format_result(OverlayResult(status="frozen", warnings=(heartbeat_warning,)))
    if client is None or overlay_account is None or main_account is None:
        client, overlay_account, main_account, info = _build_overlay_runtime(config, live=live)
    else:
        info = getattr(getattr(client, "exchange", None), "info", None)
    if signal is None:
        signal = load_market_signal(
            info,
            symbol=(config.get("execution") or {}).get("perp_symbol", "BTC"),
            base_interval=(config.get("strategy") or {}).get("base", "15m"),
            ema_interval=(config.get("strategy") or {}).get("ema_timeframe", "1d"),
            now_ms=now_ms,
        )
    store = OverlayStateStore(overlay_cfg.get("state_path") or str(ROOT / "data" / "overlay_state.json"))
    result = maintain_overlay(
        config, client, overlay_account, main_account, store,
        last_price=float(signal.last_price), now_ms=now_ms, live=live,
    )
    if live and result.status in ("ok", "waiting"):
        try:
            state = store.load()
            snap = overlay_account.snapshot(symbol=(config.get("execution") or {}).get("perp_symbol", "BTC"), spot_token="UBTC")
            if state is not None:
                OverlayNavStore(overlay_cfg.get("nav_store") or str(ROOT / "data" / "overlay_nav.jsonl")).append(
                    ts=now_ms,
                    account_value=float(getattr(snap, "equity_usd", 0.0) or 0.0),
                    position_szi=float(getattr(snap, "perp_long_qty", 0.0) or 0.0),
                    state=state.leg.state.value,
                )
        except Exception:
            pass
    return format_result(result)


def format_result(result: OverlayResult) -> str:
    parts = [f"overlay {result.status} state={result.state or '-'}"]
    if result.intent:
        parts.append(f"intent={result.intent}")
    if result.actions:
        parts.append("actions=" + ",".join(result.actions))
    if result.warnings:
        parts.append("warnings=" + " | ".join(result.warnings))
    return " ".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser(description="hl-btc-hodl independent overlay leg")
    ap.add_argument("--config", default=str(ROOT / "configs" / "config.yaml"))
    ap.add_argument("--execute", action="store_true")
    args = ap.parse_args()
    print(run_once(args.config, execute=args.execute))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
