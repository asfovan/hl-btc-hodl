from __future__ import annotations

import json

import scripts.resync_after_pause as resync_mod
from bot.market_data import MarketSignal
from exchange.hl_account import AccountSnapshot
from tests.test_state_engine import _config


class _Account:
    def snapshot(self, **kwargs):
        return AccountSnapshot(
            spot_btc=1.0,
            perp_long_qty=1.0,
            perp_long_entry=100.0,
            account_mode="unified",
            long_stops=({"oid": 999, "trigger_px": 95.0, "sz": 1.0,
                         'market': True, 'reduce_only': True, 'is_buy': False},),
        )

    def snapshot_many(self, **kwargs):
        return {
            "BTC": self.snapshot(),
            "ETH": AccountSnapshot(symbol="ETH", account_mode="unified"),
        }

    def open_orders(self):
        return [{"coin": "BTC", "oid": 999}]


def test_resync_preserves_split_anchor_and_migrates_v1_to_v2(monkeypatch, tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({
        "strategy": {"state": "NAKED_LONG", "naked_entry": 100.0, "hedge_entry": 0.0, "hedge_low": 0.0},
        "ledger": {"spot_btc": 1.0, "usdc": -50.0, "long_qty": 1.0},
        "last_bar_ms": 1000,
        "long_stop_oid": 999,
        "long_stop_trigger": 95.0,
        "long_stop_qty": 1.0,
        "bot_spot_oids": [11],
    }), encoding="utf-8")
    signal = MarketSignal(
        bar_open_ms=901000,
        prev_close=101.0,
        close=101.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=101.0,
    )
    from tests.test_hl_client import FakeInfo
    monkeypatch.setattr(resync_mod, "_build_runtime", lambda config, client, account: (object(), _Account(), FakeInfo()))
    monkeypatch.setattr(resync_mod, "load_market_signals", lambda *args, **kwargs: [signal])

    dry = resync_mod.resync(str(cfg), apply=False, confirmed=False)
    assert dry["new_last_bar_ms"] == 901000
    assert json.loads(state_path.read_text(encoding="utf-8"))["ledger"]["usdc"] == -50.0

    applied = resync_mod.resync(str(cfg), apply=True, confirmed=True)
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert applied["new_last_bar_ms"] == 901000
    assert saved["schema_version"] == 2
    assert "ledger" not in saved
    assert saved["long_stop_oid"] == 999
    assert saved["long_stop_trigger"] == 95.0
    assert saved["long_stop_qty"] == 1.0
    assert saved["bot_spot_oids"] == [11]
