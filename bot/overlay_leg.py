from __future__ import annotations

import argparse
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from bot.config import load_config
from bot.main_heartbeat import MainEngineHeartbeat, MainEngineHeartbeatStore
from bot.market_data import load_market_signal
from bot.overlay_state import OverlayBotState, OverlayNavStore, OverlayStateStore
from bot.state_engine import ROOT, _build_runtime, _f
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

_HODLETH_HEX = "484f444c455448"
_LEGACY_HODLOV_HEX = "484f444c4f56"
_SLOTS = {"e": "65", "t0": "30", "t1": "31", "t2": "32", "s": "73"}


@dataclass(frozen=True)
class OverlayResult:
    status: str
    actions: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    state: str = ""
    intent: dict[str, Any] | None = None


@dataclass(frozen=True)
class EntryGate:
    allowed: bool
    account_mode: str
    available_after_maintenance_usd: float
    btc_short_reserve_usd: float
    operational_buffer_usd: float
    eth_initial_margin_usd: float
    total_required_usd: float
    account_ratio: float | None
    reasons: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "account_mode": self.account_mode,
            "available_after_maintenance_usd": round(self.available_after_maintenance_usd, 8),
            "btc_short_reserve_usd": round(self.btc_short_reserve_usd, 8),
            "operational_buffer_usd": round(self.operational_buffer_usd, 8),
            "eth_initial_margin_usd": round(self.eth_initial_margin_usd, 8),
            "total_required_usd": round(self.total_required_usd, 8),
            "account_ratio": self.account_ratio,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class OwnedFill:
    key: str
    oid: int
    slot: str
    time_ms: int
    size: float
    price: float
    closed_pnl: float
    fee: float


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
    if len(raw) != 34:
        return ""
    for prefix in (_HODLETH_HEX, _LEGACY_HODLOV_HEX):
        marker = "0x" + prefix
        if not raw.startswith(marker):
            continue
        slot = raw[len(marker):len(marker) + 2]
        for name, value in _SLOTS.items():
            if slot == value:
                return name
    return ""


def _cloid(slot: str, now_ms: int) -> str:
    slot_hex = _SLOTS[slot]
    tail = int(now_ms & ((1 << 64) - 1)).to_bytes(8, "big").hex()
    return "0x" + _HODLETH_HEX + slot_hex + tail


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
    return [row for row in rows if _is_sl(row, symbol) and _slot_from_cloid(_cl(row)) == "s"]


def _min_notional(config: dict[str, Any]) -> float:
    return _f((config.get("risk") or {}).get("min_notional_usd"), 10.0)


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


def _main_entry_gate(config: dict[str, Any], now_ms: int) -> tuple[MainEngineHeartbeat | None, tuple[str, ...]]:
    """Read the dedicated main-engine heartbeat used only for future ETH risk."""
    overlay_cfg = _overlay_cfg(config)
    if not overlay_cfg.get("require_main_engine", True):
        return None, ()
    execution = config.get("execution", {}) or {}
    heartbeat_path = Path(
        execution.get("main_heartbeat_path") or (ROOT / "data" / "main_engine_heartbeat.json")
    )
    try:
        heartbeat = MainEngineHeartbeatStore(heartbeat_path).load()
    except FileNotFoundError:
        return None, (f"main engine heartbeat missing:{heartbeat_path}",)
    except Exception as exc:  # noqa: BLE001 - malformed heartbeat must freeze future entry
        return None, (f"main engine heartbeat unreadable:{type(exc).__name__}: {exc}",)

    reasons: list[str] = []
    age_seconds = (now_ms - heartbeat.successful_at_ms) / 1000.0
    max_age = max(60.0, _f(overlay_cfg.get("main_engine_max_age_seconds"), 1200.0))
    if age_seconds < -300.0:
        reasons.append(f"main engine heartbeat is in the future:{age_seconds:.0f}s")
    if age_seconds > max_age:
        reasons.append(f"main engine heartbeat stale:{age_seconds:.0f}s>{max_age:.0f}s")
    if not heartbeat.new_risk_allowed:
        reasons.append("main engine forbids new risk")
    allow_hedged = bool(overlay_cfg.get("allow_entry_when_hedged", False))
    if heartbeat.fsm_state != "NAKED_LONG" and not allow_hedged:
        reasons.append(f"main FSM {heartbeat.fsm_state} forbids ETH entry")
    return heartbeat, tuple(reasons)


def _save(store: OverlayStateStore, state: OverlayBotState, now_ms: int) -> None:
    state.updated_ms = now_ms
    store.save(state)


def _set_entry(state: OverlayBotState, oid: int | None, cloid: str | None) -> None:
    state.orders.entry_oid = oid
    state.orders.entry_cloid = cloid
    if oid is not None:
        state.owned_order_slots[str(oid)] = "entry"


def _set_tp(state: OverlayBotState, idx: int, oid: int | None, cloid: str | None) -> None:
    setattr(state.orders, f"tp{idx + 1}_oid", oid)
    setattr(state.orders, f"tp{idx + 1}_cloid", cloid)
    if oid is not None:
        state.owned_order_slots[str(oid)] = f"tp{idx + 1}"


def _set_sl(state: OverlayBotState, oid: int | None, cloid: str | None) -> None:
    state.orders.sl_oid = oid
    state.orders.sl_cloid = cloid
    if oid is not None:
        state.owned_order_slots[str(oid)] = "sl"


def _get_tp(state: OverlayBotState, idx: int) -> tuple[int | None, str | None]:
    return getattr(state.orders, f"tp{idx + 1}_oid"), getattr(state.orders, f"tp{idx + 1}_cloid")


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
                 *, reduce_only: bool, cloid: str) -> tuple[int, str]:
    resp = client.place_limit_alo(symbol, is_buy, size, px, reduce_only=reduce_only, cloid=cloid)
    oid = resp.get("orderId") or resp.get("oid")
    if oid is None:
        raise RuntimeError("order response missing oid")
    return int(oid), cloid


def _place_sl(client: Any, symbol: str, size: float, trigger_px: float, cloid: str) -> tuple[int, str]:
    resp = client.place_trigger(symbol, False, size, trigger_px, "sl", True, cloid=cloid)
    oid = resp.get("orderId") or resp.get("oid")
    if oid is None:
        raise RuntimeError("order response missing oid")
    return int(oid), cloid


def _strict_fill_number(row: dict[str, Any], key: str) -> float:
    value = row.get(key)
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} is not numeric:{value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{key} is not finite:{value!r}")
    return out


def _fill_key(row: dict[str, Any], oid: int) -> str:
    tid = row.get("tid")
    if tid not in (None, ""):
        return f"tid:{tid}"
    return "fill:" + ":".join(
        str(row.get(key) or "")
        for key in ("coin", "time", "dir", "side", "px", "sz", "closedPnl", "fee")
    ) + f":{oid}"


def _owned_fills(account: Any, symbol: str, state: OverlayBotState, now_ms: int,
                 warnings: list[str]) -> list[OwnedFill] | None:
    if not state.owned_order_slots:
        return []
    if not hasattr(account, "user_fills"):
        warnings.append("user fills unavailable; cannot reconcile owned orders")
        return None
    try:
        rows = account.user_fills(
            start_time=max(0, int(state.cycle_started_ms) - 300_000),
            end_time=int(now_ms),
        )
    except Exception as exc:
        warnings.append(f"user fills read failed:{type(exc).__name__}: {exc}; retry next tick")
        return None

    fills: list[OwnedFill] = []
    seen: set[str] = set()
    for row in rows or []:
        if str(row.get("coin") or "") != symbol:
            continue
        oid = _oid(row)
        if oid is None:
            continue
        slot = state.owned_order_slots.get(str(oid))
        if slot is None:
            continue
        if slot not in {"entry", "tp1", "tp2", "tp3", "sl"}:
            warnings.append(f"invalid owned order slot oid={oid}:{slot!r}; retry next tick")
            return None
        try:
            price = _strict_fill_number(row, "px")
            size = _strict_fill_number(row, "sz")
            closed_pnl = _strict_fill_number(row, "closedPnl")
            fee = _strict_fill_number(row, "fee")
            time_ms = int(row.get("time"))
            fee_token = str(row.get("feeToken") or "")
            if price <= 0.0 or size <= 0.0:
                raise ValueError(f"non-positive px/sz:{price}/{size}")
            if time_ms < 0:
                raise ValueError(f"negative time:{time_ms}")
            if fee_token != "USDC":
                raise ValueError(f"unexpected feeToken:{fee_token!r}")
        except (TypeError, ValueError) as exc:
            warnings.append(f"invalid owned fill oid={oid}:{exc}; retry next tick")
            return None
        key = _fill_key(row, oid)
        if key in seen:
            continue
        seen.add(key)
        fills.append(OwnedFill(
            key=key,
            oid=oid,
            slot=slot,
            time_ms=time_ms,
            size=size,
            price=price,
            closed_pnl=closed_pnl,
            fee=fee,
        ))
    return sorted(fills, key=lambda fill: (fill.time_ms, fill.key))


def _finish_overlay_cycle(state: OverlayBotState, last_price: float, now_ms: int) -> None:
    on_reset(state.leg, last_price)
    state.orders = type(state.orders)()
    state.cycle_started_ms = int(now_ms)
    state.owned_order_slots.clear()
    state.processed_fill_keys.clear()


def _reconcile_fills(account: Any, client: Any, symbol: str, state: OverlayBotState,
                     params: OverlayParams, snapshot: Any, open_orders: list[dict[str, Any]],
                     last_price: float, now_ms: int,
                     warnings: list[str], actions: list[str]) -> bool:
    leg = state.leg
    live_size = float(getattr(snapshot, "perp_long_qty", 0.0) or 0.0)
    live_entry = float(getattr(snapshot, "perp_long_entry", 0.0) or 0.0)
    tol = 1e-8

    fills = _owned_fills(account, symbol, state, now_ms, warnings)
    if fills is None:
        return False
    processed = set(state.processed_fill_keys)
    new_fills = [fill for fill in fills if fill.key not in processed]
    new_entry_qty = sum(fill.size for fill in new_fills if fill.slot == "entry")
    new_close_fills = [fill for fill in new_fills if fill.slot != "entry"]
    new_close_qty = sum(fill.size for fill in new_close_fills)

    if is_flat(leg):
        if live_size <= tol:
            if new_fills:
                warnings.append("owned fills not visible in ETH position snapshot; retry next tick")
                return False
            return True
        if new_entry_qty + tol < live_size or new_close_qty > tol:
            warnings.append(
                f"live ETH LONG lacks matching owned entry fills:live={live_size:.8f}:owned={new_entry_qty:.8f}"
            )
            return False
        if not math.isfinite(live_entry) or live_entry <= 0.0:
            warnings.append(f"invalid real ETH entry price:{live_entry!r}; retry next tick")
            return False
    else:
        expected_live = leg.contracts_remaining + new_entry_qty - new_close_qty
        qty_tol = tol
        if abs(expected_live - live_size) > qty_tol:
            warnings.append(
                "ETH position change lacks matching owned fills:"
                f"prev={leg.contracts_remaining:.8f}:entry={new_entry_qty:.8f}:"
                f"close={new_close_qty:.8f}:live={live_size:.8f}"
            )
            return False
        if new_entry_qty > tol and live_size > tol and (not math.isfinite(live_entry) or live_entry <= 0.0):
            warnings.append(f"invalid real ETH entry price:{live_entry!r}; retry next tick")
            return False
        if live_size <= tol and not new_close_fills:
            warnings.append("full ETH close has no owned fill attribution; retry next tick")
            return False

    if is_flat(leg) and live_size > tol:
        on_entry_fill(leg, live_entry, live_entry * live_size, live_size)
        _set_entry(state, None, None)
        actions.append(f"entry_fill:{live_size:.8f}@{live_entry:.8f}")
        for row in _orders_for_slot(open_orders, "e", symbol):
            _cancel(client, symbol, _oid(row), warnings, actions)
    elif not is_flat(leg):
        if new_entry_qty > tol:
            leg.entry_px = live_entry
            leg.contracts_open = round(leg.contracts_open + new_entry_qty, 10)
            actions.append(f"entry_extra_fill:{new_entry_qty:.8f}@{live_entry:.8f}")
            for row in _orders_for_slot(open_orders, "e", symbol):
                _cancel(client, symbol, _oid(row), warnings, actions)
        leg.contracts_remaining = round(max(0.0, live_size), 10)
        leg.notional_usd = leg.contracts_remaining * leg.entry_px

    for fill in new_fills:
        state.realized_usd += fill.closed_pnl - fill.fee
        state.processed_fill_keys.append(fill.key)
        if fill.slot.startswith("tp"):
            actions.append(f"{fill.slot}_fill:{fill.size:.8f}@{fill.price:.8f}")
        elif fill.slot == "sl" and live_size > tol:
            actions.append(f"sl_partial_fill:{fill.size:.8f}@{fill.price:.8f}")

    if not is_flat(leg):
        tp_sizes = tp_leg_contracts(leg.contracts_open, params.tp_splits, 1e-10)
        for idx, target_qty in enumerate(tp_sizes):
            filled_qty = sum(fill.size for fill in fills if fill.slot == f"tp{idx + 1}")
            if target_qty > 0.0 and filled_qty >= target_qty - max(tol, target_qty * 0.001):
                leg.tp_done |= (1 << idx)

    if live_size > tol:
        return True

    final_time = max(fill.time_ms for fill in new_close_fills)
    final_candidates = [fill for fill in new_close_fills if fill.time_ms == final_time]
    final_close = next((fill for fill in final_candidates if fill.slot == "sl"), final_candidates[-1])
    if final_close.slot == "sl":
        on_sl_fill(leg)
        actions.append(f"sl_fill:{final_close.size:.8f}@{final_close.price:.8f}")
    elif not final_close.slot.startswith("tp"):
        warnings.append(f"unknown owned close slot:{final_close.slot}; retry next tick")
        return False
    _finish_overlay_cycle(state, last_price, now_ms)
    for row in open_orders:
        if _slot_from_cloid(_cl(row)) in ("t0", "t1", "t2", "s") or _is_sl(row, symbol):
            _cancel(client, symbol, _oid(row), warnings, actions)
    return True


def _desired_entry_size(overlay_cfg: dict[str, Any], shared_btc: float,
                        btc_price: float, eth_price: float,
                        client: Any, symbol: str) -> tuple[float, float, float]:
    params = _params(overlay_cfg)
    target_notional = entry_notional(params.mult, shared_btc, btc_price)
    size = target_notional / eth_price if eth_price > 0 else 0.0
    step = _size_step(client, symbol)
    rounded = _round_size_down(size, step)
    return rounded, rounded * eth_price, target_notional


def _entry_risk_gate(
    config: dict[str, Any],
    overlay_cfg: dict[str, Any],
    btc_snapshot: Any,
    eth_snapshot: Any,
    *,
    btc_price: float,
    order_notional: float,
    heartbeat: MainEngineHeartbeat | None,
) -> EntryGate:
    execution = config.get("execution") or {}
    account_mode = str(getattr(btc_snapshot, "account_mode", "") or "unknown")
    eth_account_mode = str(getattr(eth_snapshot, "account_mode", "") or "unknown")
    reasons: list[str] = []
    if account_mode != "unified":
        reasons.append(f"account mode mismatch:{account_mode}!=unified")
    if eth_account_mode != account_mode:
        reasons.append(f"BTC/ETH snapshot mode mismatch:{account_mode}!={eth_account_mode}")
    if heartbeat is not None and heartbeat.account_mode and heartbeat.account_mode != account_mode:
        reasons.append(f"heartbeat account mode mismatch:{heartbeat.account_mode}!={account_mode}")

    available = float(
        getattr(btc_snapshot, "spot_usdc_available_after_maintenance", 0.0) or 0.0
    )
    spot_btc = max(0.0, float(getattr(btc_snapshot, "spot_btc", 0.0) or 0.0))
    btc_inventory_usd = spot_btc * max(0.0, btc_price)
    btc_leverage = max(1.0, _f(execution.get("leverage"), 10.0))
    eth_leverage = max(1.0, _f(overlay_cfg.get("leverage"), 10.0))
    live_btc_long = max(0.0, float(getattr(btc_snapshot, "perp_long_qty", 0.0) or 0.0))
    long_tol = max(1e-5, spot_btc * 0.002)
    canonical_unhedge_long = bool(
        str((config.get("strategy") or {}).get("variant") or "base") == "unhedge_2x"
        and spot_btc > 0.0
        and abs(live_btc_long - spot_btc) <= long_tol
    )
    # In canonical unhedge_2x NAKED_LONG, closing the current BTC LONG releases
    # the margin needed by the next BTC SHORT. available-after-maintenance already
    # excludes that current LONG margin, so reserving a second full BTC leg here
    # would double-count and permanently disable the approved ETH overlay.
    btc_short_reserve = 0.0 if canonical_unhedge_long else btc_inventory_usd / btc_leverage
    operational_buffer = max(0.0, _f(overlay_cfg.get("min_operational_buffer_usd"), 10.0))
    eth_initial_margin = max(0.0, order_notional) / eth_leverage
    # available-after-maintenance already reflects current account usage. Reserve
    # only the two real future initial-margin needs plus an operating buffer; an
    # extra NAV-percentage reserve would double-count the same BTC hedge capacity.
    total_required = btc_short_reserve + operational_buffer + eth_initial_margin

    if not math.isfinite(available) or available <= 0.0:
        reasons.append("USDC available-after-maintenance unavailable")
    elif available + 1e-9 < total_required:
        reasons.append(f"USDC reserve shortfall:{total_required - available:.2f}")
    if not math.isfinite(order_notional) or order_notional <= 0.0:
        reasons.append("ETH target notional is zero")

    ratio = getattr(btc_snapshot, "unified_account_ratio", None)
    max_ratio = _f((config.get("risk") or {}).get("max_overlay_entry_account_ratio"), 0.70)
    if ratio is None:
        reasons.append("unified account ratio unavailable")
        ratio_value = None
    else:
        ratio_value = float(ratio)
        if not math.isfinite(ratio_value) or ratio_value < 0.0:
            reasons.append(f"unified account ratio invalid:{ratio_value!r}")
        elif ratio_value > max_ratio:
            reasons.append(f"unified account ratio too high:{ratio_value:.4f}>{max_ratio:.4f}")

    return EntryGate(
        allowed=not reasons,
        account_mode=account_mode,
        available_after_maintenance_usd=available,
        btc_short_reserve_usd=btc_short_reserve,
        operational_buffer_usd=operational_buffer,
        eth_initial_margin_usd=eth_initial_margin,
        total_required_usd=total_required,
        account_ratio=ratio_value,
        reasons=tuple(reasons),
    )


def _cancel_flat_stale_sl(client: Any, symbol: str, state: OverlayBotState, open_orders: list[dict[str, Any]],
                          warnings: list[str], actions: list[str]) -> bool:
    stale = _overlay_sl_orders(open_orders, symbol)
    failed = []
    for row in stale:
        oid = _oid(row)
        if not _cancel(client, symbol, oid, warnings, actions):
            failed.append(row)
    if failed:
        _set_sl(state, _oid(failed[0]), _cl(failed[0]) or state.orders.sl_cloid)
        warnings.append("overlay stale SL not fully canceled; skip new entry")
        return False
    _set_sl(state, None, None)
    return True


def _maintain_entry(config: dict[str, Any], overlay_cfg: dict[str, Any], client: Any, symbol: str,
                    state: OverlayBotState, open_orders: list[dict[str, Any]],
                    shared_btc: float, btc_price: float, last_price: float, now_ms: int,
                    warnings: list[str], actions: list[str], *, live: bool) -> None:
    params = _params(overlay_cfg)
    want_px = desired_entry_px(state.leg.anchor, params.drop_trigger)
    order_px, gapped = _entry_rest_px(want_px, last_price)
    want_size, _want_notional, _target_notional = _desired_entry_size(
        overlay_cfg, shared_btc, btc_price, order_px, client, symbol,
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
        if hasattr(client, "update_leverage"):
            client.update_leverage(
                symbol,
                int(_f(overlay_cfg.get("leverage"), 10.0)),
                True,
            )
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
        _set_sl(state, new_oid, new_cloid)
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


def _unknown_symbol_orders(rows: Iterable[dict[str, Any]], symbol: str) -> list[dict[str, Any]]:
    return [
        row for row in rows
        if str(row.get("coin") or "") == symbol and not _slot_from_cloid(_cl(row))
    ]


def _cancel_entry_orders(client: Any, symbol: str, state: OverlayBotState,
                         open_orders: list[dict[str, Any]], warnings: list[str],
                         actions: list[str]) -> None:
    seen: set[int] = set()
    failed = False
    for row in _orders_for_slot(open_orders, "e", symbol):
        oid = _oid(row)
        if oid is None or oid in seen:
            continue
        seen.add(oid)
        failed = not _cancel(client, symbol, oid, warnings, actions) or failed
    if state.orders.entry_oid is not None and state.orders.entry_oid not in seen:
        # Fresh exchange truth says the anchored order is no longer open. Do not
        # issue a blind cancel that can loop forever on an already-terminal oid.
        _set_entry(state, None, None)
    if not failed:
        _set_entry(state, None, None)


def _snapshots(account: Any, *, btc_symbol: str, eth_symbol: str) -> tuple[Any, Any]:
    if hasattr(account, "snapshot_many"):
        rows = account.snapshot_many(symbols=(btc_symbol, eth_symbol), spot_token="UBTC")
        return rows[btc_symbol], rows[eth_symbol]
    return (
        account.snapshot(symbol=btc_symbol, spot_token="UBTC"),
        account.snapshot(symbol=eth_symbol, spot_token="UBTC"),
    )


def overlay_intent(config: dict[str, Any], state: OverlayBotState, btc_snapshot: Any,
                   eth_snapshot: Any, *, btc_price: float, eth_price: float,
                   client: Any, heartbeat: MainEngineHeartbeat | None,
                   heartbeat_reasons: tuple[str, ...]) -> dict[str, Any]:
    overlay_cfg = _overlay_cfg(config)
    params = _params(overlay_cfg)
    symbol = str(overlay_cfg.get("symbol") or "ETH")
    if is_flat(state.leg):
        epx = desired_entry_px(state.leg.anchor, params.drop_trigger)
        local_warnings: list[str] = []
        size, notional, target = _desired_entry_size(
            overlay_cfg,
            float(getattr(btc_snapshot, "spot_btc", 0.0) or 0.0),
            btc_price,
            epx,
            client,
            symbol,
        )
        risk = _entry_risk_gate(
            config,
            overlay_cfg,
            btc_snapshot,
            eth_snapshot,
            btc_price=btc_price,
            order_notional=notional,
            heartbeat=heartbeat,
        )
        return {
            "state": "FLAT",
            "symbol": symbol,
            "btc_inventory_usd": float(getattr(btc_snapshot, "spot_btc", 0.0) or 0.0) * btc_price,
            "entry": {
                "px": epx,
                "sz": size,
                "target_notional_usd": target,
                "notional_usd": notional,
            },
            "entry_allowed": not heartbeat_reasons and risk.allowed,
            "heartbeat_reasons": list(heartbeat_reasons),
            "risk": risk.as_dict(),
            "warnings": local_warnings,
        }
    return {
        "state": "LONG",
        "symbol": symbol,
        "tp_pxs": desired_tp_pxs(state.leg.entry_px, params.drop_trigger, params.tp_ladder),
        "sl_px": desired_sl_px(state.leg.entry_px, params.sl),
        "remaining": state.leg.contracts_remaining,
        "protect_only": bool(heartbeat_reasons),
        "heartbeat_reasons": list(heartbeat_reasons),
    }


def maintain_overlay(config: dict[str, Any], client: Any, account: Any,
                     store: OverlayStateStore, *, eth_price: float, btc_price: float, now_ms: int,
                     live: bool) -> OverlayResult:
    overlay_cfg = _overlay_cfg(config)
    if not overlay_cfg.get("enable", False):
        return OverlayResult(status="skipped", warnings=("overlay disabled",))
    execution = config.get("execution") or {}
    symbol = str(overlay_cfg.get("symbol") or "ETH")
    btc_symbol = str((config.get("strategy") or {}).get("symbol") or execution.get("perp_symbol") or "BTC")
    params = _params(overlay_cfg)
    actions: list[str] = []
    warnings: list[str] = []
    loaded_state = store.load()
    state = loaded_state or OverlayBotState.fresh(eth_price, now_ms=now_ms)
    heartbeat, heartbeat_reasons = _main_entry_gate(config, now_ms)
    warnings.extend(heartbeat_reasons)

    try:
        btc_snapshot, overlay_snapshot = _snapshots(account, btc_symbol=btc_symbol, eth_symbol=symbol)
        open_orders = [
            row for row in list(account.open_orders())
            if str(row.get("coin") or "") == symbol
        ]
    except Exception as exc:
        warnings.append(f"overlay truth read failed:{type(exc).__name__}: {exc}")
        return OverlayResult(status="error", warnings=tuple(warnings), state=state.leg.state.value)

    state.symbol = symbol
    state.account_mode = str(getattr(overlay_snapshot, "account_mode", "") or "")
    state.last_truth_ms = now_ms

    if float(getattr(overlay_snapshot, "perp_short_qty", 0.0) or 0.0) > 1e-8:
        warnings.append(f"overlay account has short {symbol} position; freeze")
        if live:
            _cancel_entry_orders(client, symbol, state, open_orders, warnings, actions)
            if loaded_state is not None or actions:
                _save(store, state, now_ms)
        return OverlayResult(status="frozen", warnings=tuple(warnings), state=state.leg.state.value)

    unknown_orders = _unknown_symbol_orders(open_orders, symbol)
    if unknown_orders:
        warnings.append(f"unknown/manual {symbol} orders present:{len(unknown_orders)}; freeze")
        if live:
            _cancel_entry_orders(client, symbol, state, open_orders, warnings, actions)
            if loaded_state is not None or actions:
                _save(store, state, now_ms)
        return OverlayResult(
            status="frozen", actions=tuple(actions), warnings=tuple(warnings), state=state.leg.state.value,
        )

    if not live:
        if is_flat(state.leg):
            on_anchor_update(state.leg, eth_price)
        intent = overlay_intent(
            config,
            state,
            btc_snapshot,
            overlay_snapshot,
            btc_price=btc_price,
            eth_price=eth_price,
            client=client,
            heartbeat=heartbeat,
            heartbeat_reasons=heartbeat_reasons,
        )
        return OverlayResult(status="dry_run", warnings=tuple(warnings), state=state.leg.state.value, intent=intent)

    proceed = _reconcile_fills(
        account, client, symbol, state, params, overlay_snapshot, open_orders,
        eth_price, now_ms, warnings, actions,
    )
    if not proceed:
        _save(store, state, now_ms)
        return OverlayResult(status="waiting", actions=tuple(actions), warnings=tuple(warnings), state=state.leg.state.value)

    if is_flat(state.leg):
        on_anchor_update(state.leg, eth_price)
        want_px = desired_entry_px(state.leg.anchor, params.drop_trigger)
        order_px, _gapped = _entry_rest_px(want_px, eth_price)
        _size, order_notional, _target = _desired_entry_size(
            overlay_cfg,
            float(getattr(btc_snapshot, "spot_btc", 0.0) or 0.0),
            btc_price,
            order_px,
            client,
            symbol,
        )
        risk_gate = _entry_risk_gate(
            config,
            overlay_cfg,
            btc_snapshot,
            overlay_snapshot,
            btc_price=btc_price,
            order_notional=order_notional,
            heartbeat=heartbeat,
        )
        if heartbeat_reasons or not risk_gate.allowed:
            warnings.extend(risk_gate.reasons)
            _cancel_entry_orders(client, symbol, state, open_orders, warnings, actions)
            if loaded_state is not None or actions:
                _save(store, state, now_ms)
            return OverlayResult(
                status="frozen",
                actions=tuple(actions),
                warnings=tuple(dict.fromkeys(warnings)),
                state=state.leg.state.value,
                intent=overlay_intent(
                    config,
                    state,
                    btc_snapshot,
                    overlay_snapshot,
                    btc_price=btc_price,
                    eth_price=eth_price,
                    client=client,
                    heartbeat=heartbeat,
                    heartbeat_reasons=heartbeat_reasons,
                ),
            )
        if _cancel_flat_stale_sl(client, symbol, state, open_orders, warnings, actions):
            _maintain_entry(
                config, overlay_cfg, client, symbol, state, open_orders,
                float(getattr(btc_snapshot, "spot_btc", 0.0) or 0.0), btc_price, eth_price, now_ms,
                warnings, actions, live=live,
            )
    else:
        _maintain_tp_sl(config, overlay_cfg, client, symbol, state, open_orders, now_ms, warnings, actions, live=live)

    _save(store, state, now_ms)
    status = "protect_only" if heartbeat_reasons and not is_flat(state.leg) else "ok"
    return OverlayResult(status=status, actions=tuple(actions), warnings=tuple(warnings), state=state.leg.state.value)


def _build_overlay_runtime(config: dict[str, Any], *, live: bool = False):
    client, account, info = _build_runtime(config, None, None)
    return client, account, info


def run_once(config_path: str = str(ROOT / "configs" / "config.yaml"), *, execute: bool = False,
             client: Any | None = None, account: Any | None = None,
             overlay_account: Any | None = None, main_account: Any | None = None,
             signal: Any | None = None, btc_price: float | None = None,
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
    injected_account = account or overlay_account or main_account
    if live:
        raise RuntimeError('ETH production execution is disabled; research is report-only')
    if client is None or injected_account is None:
        client, account, info = _build_overlay_runtime(config, live=live)
    else:
        account = injected_account
        info = getattr(getattr(client, "exchange", None), "info", None)
    overlay_symbol = str(overlay_cfg.get("symbol") or "ETH")
    btc_symbol = str((config.get("strategy") or {}).get("symbol") or (config.get("execution") or {}).get("perp_symbol") or "BTC")
    if signal is None:
        signal = load_market_signal(
            info,
            symbol=overlay_symbol,
            base_interval=(config.get("strategy") or {}).get("base", "15m"),
            ema_interval=(config.get("strategy") or {}).get("ema_timeframe", "1d"),
            now_ms=now_ms,
        )
    if btc_price is None:
        mids = info.all_mids() if info is not None and hasattr(info, "all_mids") else {}
        btc_price = _f(mids.get(btc_symbol), 0.0)
    if btc_price <= 0.0:
        return format_result(OverlayResult(status="error", warnings=(f"invalid BTC midpoint:{btc_price!r}",)))
    store = OverlayStateStore(overlay_cfg.get("state_path") or str(ROOT / "data" / "eth_overlay_state.json"))
    result = maintain_overlay(
        config, client, account, store,
        eth_price=float(signal.last_price), btc_price=float(btc_price), now_ms=now_ms, live=live,
    )
    if live and result.status in ("ok", "waiting", "protect_only"):
        try:
            state = store.load()
            _btc_snap, snap = _snapshots(account, btc_symbol=btc_symbol, eth_symbol=overlay_symbol)
            if state is not None:
                OverlayNavStore(overlay_cfg.get("nav_store") or str(ROOT / "data" / "eth_overlay_nav.jsonl")).append(
                    ts=now_ms,
                    account_value=float(getattr(snap, "equity_usd", 0.0) or 0.0),
                    position_szi=float(getattr(snap, "perp_long_qty", 0.0) or 0.0),
                    state=state.leg.state.value,
                    entry_px=float(getattr(snap, "perp_long_entry", 0.0) or 0.0),
                    upl_usd=float(getattr(snap, "perp_upl", 0.0) or 0.0),
                    account_mode=str(getattr(snap, "account_mode", "") or ""),
                    account_ratio=getattr(snap, "unified_account_ratio", None),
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
