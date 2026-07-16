from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from bot.execution_plan import OrderIntent


@dataclass(frozen=True)
class RoutedOrder:
    intent: OrderIntent
    method: str
    kwargs: dict[str, Any]
    local_only: bool = False
    requires_spot_adapter: bool = False


def route_intents(
    intents: Iterable[OrderIntent],
    *,
    perp_symbol: str = "BTC",
    spot_symbol: str = "UBTC/USDC",
) -> tuple[RoutedOrder, ...]:
    """Translate winner order intents to Hyperliquid-style client calls.

    The route layer is intentionally thin: it records exact call intent without
    deciding quantities, PnL, or state. Spot/UBTC buys are marked as requiring a
    real adapter provided by `exchange.hl_client.HyperliquidHodlClient`.
    """
    routes: list[RoutedOrder] = []
    for intent in intents:
        if intent.side in ("skip", "filled"):
            routes.append(RoutedOrder(intent, "local_ack", {"note": intent.note or intent.side}, local_only=True))
            continue

        if intent.leg == "perp_long":
            if intent.side == "buy":
                routes.append(RoutedOrder(intent, "market_open", {"symbol": perp_symbol, "is_buy": True, "sz": intent.qty_btc}))
            elif intent.side == "sell" and intent.reduce_only:
                routes.append(RoutedOrder(intent, "market_close", {"symbol": perp_symbol, "sz": intent.qty_btc}))
            else:
                raise ValueError(f"unsupported perp_long intent: {intent}")
            continue

        if intent.leg == "perp_short":
            if intent.side == "sell":
                routes.append(RoutedOrder(intent, "market_open", {"symbol": perp_symbol, "is_buy": False, "sz": intent.qty_btc}))
            elif intent.side == "buy" and intent.reduce_only:
                routes.append(RoutedOrder(intent, "market_close", {"symbol": perp_symbol, "sz": intent.qty_btc}))
            else:
                raise ValueError(f"unsupported perp_short intent: {intent}")
            continue

        if intent.leg == "perp_long_stop":
            if intent.side != "sell" or not intent.reduce_only:
                raise ValueError(f"unsupported long stop intent: {intent}")
            routes.append(
                RoutedOrder(
                    intent,
                    "place_trigger",
                    {
                        "symbol": perp_symbol,
                        "is_buy": False,
                        "sz": intent.qty_btc,
                        "trigger_px": intent.trigger_px,
                        "tpsl": "sl",
                        "reduce_only": True,
                    },
                )
            )
            continue

        if intent.leg == "spot" and intent.side == "buy":
            routes.append(
                RoutedOrder(
                    intent,
                    "spot_market_buy",
                    {"symbol": spot_symbol, "qty_btc_est": intent.qty_btc},
                )
            )
            continue

        raise ValueError(f"unsupported intent: {intent}")
    return tuple(routes)


def execute_routes(client: Any, routes: Iterable[RoutedOrder], *, dry_run: bool = True) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for route in routes:
        row = {
            "method": route.method,
            "intent": route.intent.leg,
            "side": route.intent.side,
            "kwargs": dict(route.kwargs),
            "local_only": route.local_only,
            "requires_spot_adapter": route.requires_spot_adapter,
        }
        if dry_run or route.local_only:
            out.append({**row, "dry_run": dry_run})
            continue
        fn = getattr(client, route.method, None)
        if fn is None:
            raise AttributeError(f"execution client missing method {route.method!r}")
        row["response"] = fn(**route.kwargs)
        out.append(row)
    return out
