from __future__ import annotations

from exchange.hl_account import HyperliquidAccountMonitor


class FakeInfo:
    def user_state(self, address):
        return {
            "marginSummary": {"accountValue": "12.5"},
            "assetPositions": [
                {"position": {"coin": "BTC", "szi": "-0.2", "entryPx": "60000", "unrealizedPnl": "3.0"}}
            ],
        }

    def spot_user_state(self, address):
        return {
            "balances": [
                {"coin": "UBTC", "total": "1.5", "hold": "0"},
                {"coin": "USDC", "total": "1000", "hold": "10"},
            ]
        }

    def frontend_open_orders(self, address):
        return [
            {
                "coin": "BTC",
                "oid": 1,
                "isTrigger": True,
                "orderType": "Stop Market",
                "reduceOnly": True,
                "side": "A",
                "triggerPx": "57000",
                "sz": "1.5",
            },
            {
                "coin": "BTC",
                "oid": 2,
                "isTrigger": True,
                "orderType": "Take Profit Market",
                "reduceOnly": True,
                "side": "A",
                "triggerPx": "65000",
                "sz": "1.5",
            },
        ]


def test_account_snapshot_parses_spot_perp_and_long_stops() -> None:
    monitor = HyperliquidAccountMonitor(FakeInfo(), "0xabc")

    snap = monitor.snapshot()

    assert snap.spot_btc == 1.5
    assert snap.spot_usdc_free == 990.0
    assert snap.perp_short_qty == 0.2
    assert snap.perp_short_entry == 60000.0
    assert snap.perp_upl == 3.0
    assert snap.equity_usd == 1002.5
    assert len(snap.long_stops) == 1
    assert snap.long_stops[0]["oid"] == 1
