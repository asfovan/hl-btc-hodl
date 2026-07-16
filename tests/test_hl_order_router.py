from __future__ import annotations

import pytest

from bot.execution_plan import OrderIntent
from bot.hl_order_router import execute_routes, route_intents


def test_routes_perp_switch_and_long_stop() -> None:
    routes = route_intents(
        [
            OrderIntent("perp_long", "sell", 1.2, reduce_only=True),
            OrderIntent("perp_short", "sell", 1.2),
            OrderIntent("perp_long_stop", "sell", 1.2, reduce_only=True, trigger_px=95.0),
        ],
        perp_symbol="BTC",
    )

    assert [r.method for r in routes] == ["market_close", "market_open", "place_trigger"]
    assert routes[0].kwargs == {"symbol": "BTC", "sz": 1.2}
    assert routes[1].kwargs == {"symbol": "BTC", "is_buy": False, "sz": 1.2}
    assert routes[2].kwargs == {
        "symbol": "BTC",
        "is_buy": False,
        "sz": 1.2,
        "trigger_px": 95.0,
        "tpsl": "sl",
        "reduce_only": True,
    }


def test_routes_unhedge_and_spot_buy() -> None:
    routes = route_intents(
        [
            OrderIntent("perp_short", "buy", 1.0, reduce_only=True),
            OrderIntent("spot", "buy", 0.1),
            OrderIntent("perp_long", "buy", 1.1),
        ],
        spot_symbol="UBTC/USDC",
    )

    assert [r.method for r in routes] == ["market_close", "spot_market_buy", "market_open"]
    assert routes[1].requires_spot_adapter is False
    assert routes[2].kwargs["is_buy"] is True


def test_execute_routes_dry_run_and_live_fake() -> None:
    routes = route_intents([OrderIntent("perp_short", "sell", 0.5)])
    dry = execute_routes(None, routes, dry_run=True)
    assert dry == [
        {
            "method": "market_open",
            "intent": "perp_short",
            "side": "sell",
            "kwargs": {"symbol": "BTC", "is_buy": False, "sz": 0.5},
            "local_only": False,
            "requires_spot_adapter": False,
            "dry_run": True,
        }
    ]

    class FakeClient:
        def __init__(self) -> None:
            self.calls = []

        def market_open(self, **kwargs):
            self.calls.append(("market_open", kwargs))
            return {"orderId": 1}

    client = FakeClient()
    live = execute_routes(client, routes, dry_run=False)
    assert client.calls == [("market_open", {"symbol": "BTC", "is_buy": False, "sz": 0.5})]
    assert live[0]["response"] == {"orderId": 1}


def test_execute_routes_fails_if_spot_adapter_missing_live() -> None:
    routes = route_intents([OrderIntent("spot", "buy", 0.1)])
    with pytest.raises(AttributeError):
        execute_routes(object(), routes, dry_run=False)


def test_execute_routes_calls_spot_adapter_live() -> None:
    routes = route_intents([OrderIntent("spot", "buy", 0.1)], spot_symbol="UBTC/USDC")

    class FakeClient:
        def __init__(self) -> None:
            self.calls = []

        def spot_market_buy(self, **kwargs):
            self.calls.append(("spot_market_buy", kwargs))
            return {"orderId": 7, "executedQty": "0.1"}

    client = FakeClient()
    live = execute_routes(client, routes, dry_run=False)
    assert client.calls == [("spot_market_buy", {"symbol": "UBTC/USDC", "qty_btc_est": 0.1})]
    assert live[0]["response"]["orderId"] == 7
