from __future__ import annotations

import pytest

from exchange.hl_client import (
    HlOrderError,
    HyperliquidHodlClient,
    load_mainnet_credentials,
)


def _filled(oid=1, sz="0.1", px="60000"):
    return {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"filled": {"oid": oid, "totalSz": sz, "avgPx": px}}]},
        },
    }


class FakeInfo:
    name_to_coin = {"UBTC/USDC": "@142", "@142": "@142", "BTC": "BTC"}
    asset_to_sz_decimals = {0: 5, 10142: 5}

    def name_to_asset(self, name):
        return {"BTC": 0, "@142": 10142, "UBTC/USDC": 10142}[name]


class FakeExchange:
    account_address = "0xabc"

    def __init__(self, response=None):
        self.info = FakeInfo()
        self.response = response or _filled()
        self.calls = []

    def market_open(self, name, is_buy, sz, px=None, slippage=0.01):
        self.calls.append(("market_open", name, is_buy, sz, px, slippage))
        return self.response

    def update_leverage(self, leverage, symbol, is_cross=True):
        self.calls.append(("update_leverage", leverage, symbol, is_cross))
        return {"status": "ok"}

    def market_close(self, coin, sz=None, px=None, slippage=0.01):
        self.calls.append(("market_close", coin, sz, px, slippage))
        return self.response

    def order(self, name, is_buy, sz, limit_px, order_type, reduce_only=False, cloid=None):
        self.calls.append(("order", name, is_buy, sz, limit_px, order_type, reduce_only,
                           None if cloid is None else str(cloid)))
        return self.response

    def cancel(self, symbol, oid):
        self.calls.append(("cancel", symbol, oid))
        return {"status": "ok", "response": {"data": {"statuses": [{"success": True}]}}}

    def cancel_by_cloid(self, symbol, cloid):
        self.calls.append(("cancel_by_cloid", symbol, str(cloid)))
        return {"status": "ok", "response": {"data": {"statuses": [{"success": True}]}}}


def test_spot_market_buy_resolves_ubtc_pair_to_hl_coin() -> None:
    exchange = FakeExchange(_filled(oid=42, sz="0.05"))
    client = HyperliquidHodlClient(exchange=exchange)

    out = client.spot_market_buy("UBTC/USDC", qty_btc_est=0.05, slippage=0.02)

    assert exchange.calls == [("market_open", "@142", True, 0.05, None, 0.02)]
    assert out["orderId"] == 42
    assert out["exchange_coin"] == "@142"
    assert out["symbol"] == "UBTC/USDC"
    assert out["partial"] is False


def test_order_sizes_round_down_to_hl_size_decimals() -> None:
    exchange = FakeExchange(_filled(sz="0.00672"))
    client = HyperliquidHodlClient(exchange=exchange)

    client.market_open("BTC", True, 0.0067273081)
    client.spot_market_buy("UBTC/USDC", qty_btc_est=0.0067273081)

    assert exchange.calls[0] == ("market_open", "BTC", True, 0.00672, None, 0.01)
    assert exchange.calls[1] == ("market_open", "@142", True, 0.00672, None, 0.01)


def test_trigger_price_rounds_to_hl_wire_precision() -> None:
    exchange = FakeExchange({"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 9}}]}}})
    client = HyperliquidHodlClient(exchange=exchange)

    client.place_trigger("BTC", False, 0.0067273081, 56215.774999999994, "sl")

    assert exchange.calls == [
        (
            "order",
            "BTC",
            False,
            0.00672,
            56215.0,
            {"trigger": {"triggerPx": 56215.0, "isMarket": True, "tpsl": "sl"}},
            True,
            None,
        )
    ]


def test_spot_market_buy_reports_partial_fill() -> None:
    exchange = FakeExchange(_filled(sz="0.04"))
    client = HyperliquidHodlClient(exchange=exchange)

    out = client.spot_market_buy("UBTC/USDC", qty_btc_est=0.05)

    assert out["partial"] is True
    assert out["executedQty"] == "0.04"


def test_spot_market_buy_rejects_unfilled_response() -> None:
    exchange = FakeExchange({"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 9}}]}}})
    client = HyperliquidHodlClient(exchange=exchange)

    with pytest.raises(HlOrderError):
        client.spot_market_buy("UBTC/USDC", qty_btc_est=0.05)


def test_market_close_rejects_unfilled_response() -> None:
    exchange = FakeExchange({"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 9}}]}}})
    client = HyperliquidHodlClient(exchange=exchange)

    with pytest.raises(HlOrderError):
        client.market_close("BTC", 0.05)


def test_perp_and_trigger_methods_delegate_to_exchange() -> None:
    exchange = FakeExchange(_filled())
    client = HyperliquidHodlClient(exchange=exchange)

    client.market_open("BTC", False, 0.1)
    client.market_close("BTC", 0.1)
    client.place_trigger("BTC", False, 0.1, 57000.0, "sl", True)

    assert exchange.calls[0] == ("market_open", "BTC", False, 0.1, None, 0.01)
    assert exchange.calls[1] == ("market_close", "BTC", 0.1, None, 0.01)
    assert exchange.calls[2] == (
        "order",
        "BTC",
        False,
        0.1,
        57000.0,
        {"trigger": {"triggerPx": 57000.0, "isMarket": True, "tpsl": "sl"}},
        True,
        None,
    )


def test_cancel_delegates_to_exchange() -> None:
    exchange = FakeExchange(_filled())
    client = HyperliquidHodlClient(exchange=exchange)

    assert client.cancel("BTC", 123)["status"] == "ok"
    assert exchange.calls == [("cancel", "BTC", 123)]


def test_place_limit_alo_delegates_with_cloid_and_passive_rounding() -> None:
    exchange = FakeExchange({"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 9}}]}}})
    client = HyperliquidHodlClient(exchange=exchange)
    cloid = "0x" + "1" * 32

    out = client.place_limit_alo("BTC", True, 0.0067273081, 56215.774999999994, cloid=cloid)

    assert out["resting"] is True and out["orderId"] == 9
    assert exchange.calls == [
        (
            "order",
            "BTC",
            True,
            0.00672,
            56215.0,
            {"limit": {"tif": "Alo"}},
            False,
            cloid,
        )
    ]


def test_place_limit_alo_surfaces_rejection_error() -> None:
    exchange = FakeExchange({"status": "ok", "response": {"data": {"statuses": [{"error": "BadAloPx"}]}}})
    client = HyperliquidHodlClient(exchange=exchange)

    with pytest.raises(HlOrderError, match="BadAloPx"):
        client.place_limit_alo("BTC", True, 0.1, 57000.0)


def test_place_trigger_accepts_cloid() -> None:
    exchange = FakeExchange({"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 9}}]}}})
    client = HyperliquidHodlClient(exchange=exchange)
    cloid = "0x" + "2" * 32

    client.place_trigger("BTC", False, 0.1, 57000.0, "sl", True, cloid=cloid)

    assert exchange.calls == [
        (
            "order",
            "BTC",
            False,
            0.1,
            57000.0,
            {"trigger": {"triggerPx": 57000.0, "isMarket": True, "tpsl": "sl"}},
            True,
            cloid,
        )
    ]


def test_cancel_by_cloid_delegates_to_exchange() -> None:
    exchange = FakeExchange(_filled())
    client = HyperliquidHodlClient(exchange=exchange)
    cloid = "0x" + "3" * 32

    assert client.cancel_by_cloid("BTC", cloid)["status"] == "ok"
    assert exchange.calls == [("cancel_by_cloid", "BTC", cloid)]


def test_update_leverage_delegates_to_exchange() -> None:
    exchange = FakeExchange(_filled())
    client = HyperliquidHodlClient(exchange=exchange)

    assert client.update_leverage("BTC", 10)["status"] == "ok"
    assert exchange.calls == [("update_leverage", 10, "BTC", True)]


def test_credentials_loader_accepts_both_key_name_styles(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "HL_PRIVATE_KEY=0x" + "1" * 64 + "\n"
        "HL_WALLET_ADDRESS=0x" + "2" * 40 + "\n",
        encoding="utf-8",
    )
    creds = load_mainnet_credentials(env)
    assert creds.secret_key == "0x" + "1" * 64
    assert creds.account_address == "0x" + "2" * 40

    env.write_text(
        "HL_SECRET_KEY=0x" + "3" * 64 + "\n"
        "HL_ACCOUNT_ADDRESS=0x" + "4" * 40 + "\n",
        encoding="utf-8",
    )
    creds = load_mainnet_credentials(env)
    assert creds.secret_key == "0x" + "3" * 64
    assert creds.account_address == "0x" + "4" * 40
