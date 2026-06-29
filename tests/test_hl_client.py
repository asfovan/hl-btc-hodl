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


class FakeExchange:
    account_address = "0xabc"

    def __init__(self, response=None):
        self.info = FakeInfo()
        self.response = response or _filled()
        self.calls = []

    def market_open(self, name, is_buy, sz, px=None, slippage=0.01):
        self.calls.append(("market_open", name, is_buy, sz, px, slippage))
        return self.response

    def market_close(self, coin, sz=None, px=None, slippage=0.01):
        self.calls.append(("market_close", coin, sz, px, slippage))
        return self.response

    def order(self, name, is_buy, sz, limit_px, order_type, reduce_only=False):
        self.calls.append(("order", name, is_buy, sz, limit_px, order_type, reduce_only))
        return self.response

    def cancel(self, symbol, oid):
        self.calls.append(("cancel", symbol, oid))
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
    )


def test_cancel_delegates_to_exchange() -> None:
    exchange = FakeExchange(_filled())
    client = HyperliquidHodlClient(exchange=exchange)

    assert client.cancel("BTC", 123)["status"] == "ok"
    assert exchange.calls == [("cancel", "BTC", 123)]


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
