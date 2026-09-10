from __future__ import annotations

from dataclasses import dataclass
from typing import Any
import math


def finite(value: Any, name: str, *, positive=False, nonnegative=False) -> float:
    if isinstance(value, bool):
        raise ValueError(f'invalid account field {name}')
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f'missing/invalid account field {name}') from None
    if not math.isfinite(number) or (positive and number <= 0) or (nonnegative and number < 0):
        raise ValueError(f'invalid account field {name}')
    return number


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class AccountSnapshot:
    symbol: str = "BTC"
    spot_btc: float = 0.0
    spot_usdc_total: float = 0.0
    spot_usdc_hold: float = 0.0
    spot_usdc_free: float = 0.0
    spot_usdc_available_after_maintenance: float = 0.0
    perp_long_qty: float = 0.0
    perp_long_entry: float = 0.0
    perp_short_qty: float = 0.0
    perp_short_entry: float = 0.0
    perp_upl: float = 0.0
    equity_usd: float = 0.0
    account_value_usd: float = 0.0
    total_margin_used_usd: float = 0.0
    total_notional_usd: float = 0.0
    cross_maintenance_margin_used_usd: float = 0.0
    unified_account_ratio: float | None = None
    # Kept as raw exchange telemetry for research/migrations; production entry
    # policy is hardcoded to unified_account_ratio and never selects this field.
    portfolio_margin_ratio: float | None = None
    withdrawable_usd: float = 0.0
    borrowed_usdc: float = 0.0
    account_mode: str = ""
    long_stops: tuple[dict[str, Any], ...] = ()


class HyperliquidAccountMonitor:
    """Read-only HL account monitor for UBTC/USDC plus multi-asset perps."""

    def __init__(self, info: Any, account_address: str) -> None:
        self.info = info
        self.address = account_address

    def user_state(self) -> dict[str, Any]:
        return self.info.user_state(self.address)

    def spot_state(self) -> dict[str, Any]:
        return self.info.spot_user_state(self.address)

    def account_mode(self) -> str:
        fn = getattr(self.info, "query_user_abstraction_state", None)
        if fn is None:
            return "unknown"
        raw = fn(self.address)
        if isinstance(raw, dict):
            raw = raw.get("abstraction") or raw.get("mode") or raw.get("type") or ""
        value = str(raw or "")
        normalized = value.replace("_", "").replace("-", "").lower()
        if normalized in {"unified", "unifiedaccount"}:
            return "unified"
        if normalized in {"portfoliomargin", "portfolio"}:
            return "portfolio_margin"
        if normalized in {"standard", "manual", "manualaccount"}:
            return "standard"
        return value or "unknown"

    def user_fills(self, *, start_time: int = 0, end_time: int | None = None) -> list[dict[str, Any]]:
        """Read user fills, preferring the bounded-by-time endpoint when present."""
        if hasattr(self.info, "user_fills_by_time"):
            rows = self.info.user_fills_by_time(self.address, int(start_time), end_time)
        elif hasattr(self.info, "user_fills"):
            rows = self.info.user_fills(self.address)
        else:
            rows = []
        if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
            raise ValueError('invalid fills response')
        return rows

    def open_orders(self) -> list[dict[str, Any]]:
        if hasattr(self.info, "frontend_open_orders"):
            rows = self.info.frontend_open_orders(self.address)
            if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                raise ValueError('invalid open orders response')
            return rows
        raise RuntimeError('open order reader unavailable')

    def order_status(self, oid: int | str) -> dict[str, Any]:
        """Best-effort query for one historical/open order status."""
        names = ('query_order_by_cloid',) if isinstance(oid, str) and oid.startswith('0x') else ('query_order_by_oid', 'order_status')
        for name in names:
            fn = getattr(self.info, name, None)
            if fn is None:
                continue
            if name == 'query_order_by_cloid':
                from hyperliquid.utils.types import Cloid
                row = fn(self.address, Cloid.from_str(oid))
            else:
                row = fn(self.address, oid)
            if not isinstance(row, dict) or row.get('status') not in {'order', 'unknownOid'}:
                raise ValueError('invalid order status')
            return row
        raise RuntimeError('order status reader unavailable')

    def fills_for_order(self, oid: int, start_ms: int, end_ms: int, *, symbol='BTC') -> list[dict]:
        found = {}
        cursor = max(0, start_ms - 3600000)
        for _ in range(10):
            rows = self.user_fills(start_time=cursor, end_time=end_ms)
            for row in rows:
                if str(row.get('oid')) != str(oid) or row.get('coin') != symbol:
                    continue
                px = finite(row.get('px'), 'fill.px', positive=True)
                sz = finite(row.get('sz'), 'fill.sz', positive=True)
                ts = int(finite(row.get('time'), 'fill.time', positive=True))
                if ts > end_ms or row.get('side') not in {'A', 'B'}:
                    raise ValueError('invalid fill side/time')
                key = str(row.get('tid') or (oid, ts, px, sz, row.get('hash')))
                found[key] = dict(key=key, px=px, sz=sz, ts=ts, side=row['side'],
                                  fee=finite(row.get('fee'), 'fill.fee'), fee_token=row.get('feeToken'))
            if len(rows) < 2000:
                return list(found.values())
            tail = max(int(row['time']) for row in rows)
            if tail <= cursor:
                raise RuntimeError('fills pagination stalled/truncated')
            cursor = tail
        raise RuntimeError('fills pagination limit reached')

    def open_sl_triggers(self, symbol: str, orders: list[dict[str, Any]] | None = None) -> tuple[dict[str, Any], ...]:
        rows = orders if orders is not None else self.open_orders()
        out: list[dict[str, Any]] = []
        for order in rows or []:
            if str(order.get("coin")) != str(symbol):
                continue
            order_type = str(order.get("orderType", ""))
            tpsl = str(order.get("tpsl") or order.get("tpslType") or "").lower()
            is_stop = tpsl == "sl" or "stop" in order_type.lower()
            is_trigger = bool(order.get("isTrigger")) or bool(order.get("triggerPx")) or is_stop
            reduce_only = order.get("reduceOnly") is True
            is_buy = str(order.get("side")) == "B"
            if not (is_trigger and is_stop and reduce_only and order.get('side') == 'A'):
                continue
            out.append(
                {
                    "oid": order.get("oid"),
                    "trigger_px": finite(order.get('triggerPx'), 'stop.trigger', positive=True),
                    "sz": finite(order.get('sz'), 'stop.size', positive=True),
                    "is_buy": is_buy,
                    "reduce_only": reduce_only,
                    "order_type": order_type,
                    "market": order_type.lower() == 'stop market',
                    "cloid": order.get('cloid'),
                    "tpsl": tpsl or None,
                }
            )
        return tuple(out)

    def spot_balances(self, spot_state: dict[str, Any] | None = None, *, spot_token: str = "UBTC") -> dict[str, float]:
        state = spot_state if spot_state is not None else self.spot_state()
        if not isinstance(state, dict) or not isinstance(state.get('balances'), list):
            raise ValueError('missing spot balances')
        out = {
            "spot_btc": 0.0,
            "spot_usdc_total": 0.0,
            "spot_usdc_hold": 0.0,
            "spot_usdc_free": 0.0,
            "spot_usdc_available_after_maintenance": 0.0,
            "borrowed_usdc": 0.0,
        }
        for bal in state.get("balances", []) or []:
            coin = str(bal.get("coin"))
            total = finite(bal.get('total'), 'spot.total')
            hold = finite(bal.get('hold'), 'spot.hold', nonnegative=True)
            if coin == spot_token and total < 0:
                raise ValueError('negative UBTC balance')
            if hold > max(0., total) + 1e-8:
                raise ValueError('spot hold exceeds total')
            if coin == spot_token:
                out["spot_btc"] = total
            elif coin == "USDC":
                out["spot_usdc_total"] = total
                out["spot_usdc_hold"] = hold
                out["spot_usdc_free"] = max(0.0, total - hold)
                out["borrowed_usdc"] = max(0.0, -total)
        for row in state.get("tokenToAvailableAfterMaintenance", []) or []:
            if not isinstance(row, (list, tuple)) or len(row) < 2:
                continue
            try:
                token = int(row[0])
            except (TypeError, ValueError):
                continue
            if token == 0:  # native USDC token
                out["spot_usdc_available_after_maintenance"] = max(0.0, finite(row[1], 'maintenance available'))
        return out

    def perp_positions(self, user_state: dict[str, Any] | None = None, *, symbol: str = "BTC") -> dict[str, float]:
        state = user_state if user_state is not None else self.user_state()
        if not isinstance(state, dict) or not isinstance(state.get('assetPositions'), list):
            raise ValueError('missing assetPositions; unknown is not flat')
        out = {
            "perp_long_qty": 0.0,
            "perp_long_entry": 0.0,
            "perp_short_qty": 0.0,
            "perp_short_entry": 0.0,
            "perp_upl": 0.0,
        }
        for ap in state.get("assetPositions", []) or []:
            pos = ap.get("position") or {}
            if str(pos.get("coin")) != str(symbol):
                continue
            szi = finite(pos.get('szi'), 'position.size')
            if szi == 0.0:
                continue
            entry = finite(pos.get('entryPx'), 'position.entry', positive=True)
            out["perp_upl"] += finite(pos.get('unrealizedPnl'), 'position.upl')
            if szi > 0:
                out["perp_long_qty"] += abs(szi)
                out["perp_long_entry"] = entry
            else:
                out["perp_short_qty"] += abs(szi)
                out["perp_short_entry"] = entry
        return out

    def equity_usd(self, user_state: dict[str, Any], spot_balances: dict[str, float]) -> float:
        margin = user_state.get("marginSummary") or {}
        perp_equity = finite(margin.get('accountValue'), 'accountValue')
        return perp_equity + spot_balances.get("spot_usdc_free", 0.0)

    @staticmethod
    def _find_numeric(raw: Any, names: set[str]) -> float | None:
        if isinstance(raw, dict):
            for key, value in raw.items():
                if str(key) in names:
                    parsed = _f(value, float("nan"))
                    if parsed == parsed:
                        return parsed
            for value in raw.values():
                found = HyperliquidAccountMonitor._find_numeric(value, names)
                if found is not None:
                    return found
        elif isinstance(raw, (list, tuple)):
            for value in raw:
                found = HyperliquidAccountMonitor._find_numeric(value, names)
                if found is not None:
                    return found
        return None

    def _risk_fields(
        self,
        user_state: dict[str, Any],
        spot_state: dict[str, Any],
        spot: dict[str, float],
    ) -> dict[str, Any]:
        margin = user_state.get("crossMarginSummary") or user_state.get("marginSummary") or {}
        cross_mm = _f(user_state.get("crossMaintenanceMarginUsed"))
        available = spot.get("spot_usdc_total", 0.0)
        unified_ratio = None if available <= 0 else cross_mm / available
        pm_ratio = self._find_numeric(
            (spot_state, user_state),
            {"portfolioMarginRatio", "portfolio_margin_ratio", "portfolioMarginRatioAfterOrders"},
        )
        return {
            "account_value_usd": _f(margin.get("accountValue")),
            "total_margin_used_usd": _f(margin.get("totalMarginUsed")),
            "total_notional_usd": _f(margin.get("totalNtlPos")),
            "cross_maintenance_margin_used_usd": cross_mm,
            "unified_account_ratio": unified_ratio,
            "portfolio_margin_ratio": pm_ratio,
            "withdrawable_usd": _f(user_state.get("withdrawable")),
        }

    def snapshot_many(
        self,
        *,
        symbols: tuple[str, ...] = ("BTC",),
        spot_token: str = "UBTC",
    ) -> dict[str, AccountSnapshot]:
        user_state = self.user_state()
        spot_state = self.spot_state()
        orders = self.open_orders()
        spot = self.spot_balances(spot_state, spot_token=spot_token)
        risk = self._risk_fields(user_state, spot_state, spot)
        mode = self.account_mode()
        equity = self.equity_usd(user_state, spot)
        out: dict[str, AccountSnapshot] = {}
        for symbol in symbols:
            perp = self.perp_positions(user_state, symbol=symbol)
            out[symbol] = AccountSnapshot(
                symbol=symbol,
                **spot,
                **perp,
                **risk,
                equity_usd=equity,
                account_mode=mode,
                long_stops=self.open_sl_triggers(symbol, orders),
            )
        return out

    def snapshot(self, *, symbol: str = "BTC", spot_token: str = "UBTC") -> AccountSnapshot:
        return self.snapshot_many(symbols=(symbol,), spot_token=spot_token)[symbol]
