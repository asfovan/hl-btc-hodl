from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class AccountSnapshot:
    spot_btc: float = 0.0
    spot_usdc_total: float = 0.0
    spot_usdc_hold: float = 0.0
    spot_usdc_free: float = 0.0
    perp_long_qty: float = 0.0
    perp_long_entry: float = 0.0
    perp_short_qty: float = 0.0
    perp_short_entry: float = 0.0
    perp_upl: float = 0.0
    equity_usd: float = 0.0
    long_stops: tuple[dict[str, Any], ...] = ()


class HyperliquidAccountMonitor:
    """Read-only HL account monitor for spot UBTC + BTC perp overlay."""

    def __init__(self, info: Any, account_address: str) -> None:
        self.info = info
        self.address = account_address

    def user_state(self) -> dict[str, Any]:
        return self.info.user_state(self.address)

    def spot_state(self) -> dict[str, Any]:
        return self.info.spot_user_state(self.address)

    def user_fills(self, *, start_time: int = 0, end_time: int | None = None) -> list[dict[str, Any]]:
        """Read user fills, preferring the bounded-by-time endpoint when present."""
        if hasattr(self.info, "user_fills_by_time"):
            rows = self.info.user_fills_by_time(self.address, int(start_time), end_time)
        elif hasattr(self.info, "user_fills"):
            rows = self.info.user_fills(self.address)
        else:
            rows = []
        return list(rows or []) if isinstance(rows, list) else []

    def open_orders(self) -> list[dict[str, Any]]:
        if hasattr(self.info, "frontend_open_orders"):
            return list(self.info.frontend_open_orders(self.address) or [])
        return []

    def order_status(self, oid: int) -> dict[str, Any]:
        """Best-effort query for one historical/open order status."""
        for name in ("query_order_by_oid", "order_status"):
            fn = getattr(self.info, name, None)
            if fn is None:
                continue
            try:
                row = fn(self.address, int(oid))
            except TypeError:
                row = fn(int(oid))
            return row if isinstance(row, dict) else {"raw": row}
        return {}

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
            reduce_only = bool(order.get("reduceOnly"))
            is_buy = str(order.get("side")) == "B"
            if not (is_trigger and is_stop and reduce_only and not is_buy):
                continue
            out.append(
                {
                    "oid": order.get("oid"),
                    "trigger_px": _f(order.get("triggerPx")) or _f(order.get("limitPx")),
                    "sz": _f(order.get("sz") or order.get("origSz")),
                    "is_buy": is_buy,
                    "reduce_only": reduce_only,
                    "order_type": order_type,
                    "tpsl": tpsl or None,
                }
            )
        return tuple(out)

    def spot_balances(self, spot_state: dict[str, Any] | None = None, *, spot_token: str = "UBTC") -> dict[str, float]:
        state = spot_state if spot_state is not None else self.spot_state()
        out = {
            "spot_btc": 0.0,
            "spot_usdc_total": 0.0,
            "spot_usdc_hold": 0.0,
            "spot_usdc_free": 0.0,
        }
        for bal in state.get("balances", []) or []:
            coin = str(bal.get("coin"))
            total = _f(bal.get("total"))
            hold = _f(bal.get("hold"))
            if coin == spot_token:
                out["spot_btc"] = total
            elif coin == "USDC":
                out["spot_usdc_total"] = total
                out["spot_usdc_hold"] = hold
                out["spot_usdc_free"] = max(0.0, total - hold)
        return out

    def perp_positions(self, user_state: dict[str, Any] | None = None, *, symbol: str = "BTC") -> dict[str, float]:
        state = user_state if user_state is not None else self.user_state()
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
            szi = _f(pos.get("szi"))
            if szi == 0.0:
                continue
            entry = _f(pos.get("entryPx"))
            out["perp_upl"] += _f(pos.get("unrealizedPnl"))
            if szi > 0:
                out["perp_long_qty"] += abs(szi)
                out["perp_long_entry"] = entry
            else:
                out["perp_short_qty"] += abs(szi)
                out["perp_short_entry"] = entry
        return out

    def equity_usd(self, user_state: dict[str, Any], spot_balances: dict[str, float]) -> float:
        margin = user_state.get("marginSummary") or {}
        perp_equity = _f(margin.get("accountValue"))
        return perp_equity + spot_balances.get("spot_usdc_free", 0.0)

    def snapshot(self, *, symbol: str = "BTC", spot_token: str = "UBTC") -> AccountSnapshot:
        user_state = self.user_state()
        spot_state = self.spot_state()
        spot = self.spot_balances(spot_state, spot_token=spot_token)
        perp = self.perp_positions(user_state, symbol=symbol)
        return AccountSnapshot(
            **spot,
            **perp,
            equity_usd=self.equity_usd(user_state, spot),
            long_stops=self.open_sl_triggers(symbol),
        )
