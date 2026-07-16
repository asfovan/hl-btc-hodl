from __future__ import annotations

from exchange.hl_account import HyperliquidAccountMonitor


class FakeInfo:
    def __init__(self):
        self.user_state_calls = 0
        self.spot_state_calls = 0

    def user_state(self, address):
        self.user_state_calls += 1
        return {
            "marginSummary": {"accountValue": "12.5"},
            "crossMarginSummary": {
                "accountValue": "12.5", "totalMarginUsed": "4", "totalNtlPos": "300"
            },
            "crossMaintenanceMarginUsed": "2.5",
            "withdrawable": "7.5",
            "assetPositions": [
                {"position": {"coin": "BTC", "szi": "-0.2", "entryPx": "60000", "unrealizedPnl": "3.0"}},
                {"position": {"coin": "ETH", "szi": "1.25", "entryPx": "2000", "unrealizedPnl": "5.0"}},
            ],
        }

    def spot_user_state(self, address):
        self.spot_state_calls += 1
        return {
            "balances": [
                {"coin": "UBTC", "total": "1.5", "hold": "0"},
                {"coin": "USDC", "total": "1000", "hold": "10"},
            ],
            "tokenToAvailableAfterMaintenance": [[0, "975"]],
        }

    def query_user_abstraction_state(self, address):
        return "unifiedAccount"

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
    assert snap.account_mode == "unified"
    assert snap.spot_usdc_available_after_maintenance == 975.0
    assert snap.cross_maintenance_margin_used_usd == 2.5
    assert snap.unified_account_ratio == 0.0025
    assert len(snap.long_stops) == 1
    assert snap.long_stops[0]["oid"] == 1


def test_snapshot_many_reads_account_once_and_separates_symbols() -> None:
    info = FakeInfo()
    monitor = HyperliquidAccountMonitor(info, "0xabc")

    snaps = monitor.snapshot_many(symbols=("BTC", "ETH"))

    assert info.user_state_calls == 1
    assert info.spot_state_calls == 1
    assert snaps["BTC"].perp_short_qty == 0.2
    assert snaps["BTC"].perp_long_qty == 0.0
    assert snaps["ETH"].perp_long_qty == 1.25
    assert snaps["ETH"].perp_short_qty == 0.0
