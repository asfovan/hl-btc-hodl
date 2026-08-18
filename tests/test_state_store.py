from __future__ import annotations

import json

from bot.state_store import BotState, StateStore
from strategy.models import HEDGED, StrategyState


def test_state_store_roundtrip_writes_v2_without_ledger(tmp_path) -> None:
    path = tmp_path / "state.json"
    store = StateStore(path)
    state = BotState(
        strategy=StrategyState(state=HEDGED, hedge_entry=100.0, hedge_low=90.0),
        last_bar_ms=123,
        long_stop_oid=456,
        long_stop_trigger=95.0,
        long_stop_qty=1.2,
        protection_status="protected",
        protection_error="",
        bot_spot_oids=[11, 12],
        last_price=95.0,
    )
    store.save(state)

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 2
    assert "ledger" not in raw

    loaded = store.load()
    assert loaded.strategy.state == HEDGED
    assert loaded.strategy.hedge_entry == 100.0
    assert loaded.strategy.hedge_low == 90.0
    assert loaded.last_bar_ms == 123
    assert loaded.long_stop_oid == 456
    assert loaded.long_stop_trigger == 95.0
    assert loaded.long_stop_qty == 1.2
    assert loaded.protection_status == "protected"
    assert loaded.protection_error == ""
    assert loaded.bot_spot_oids == [11, 12]
    assert loaded.last_price == 95.0


def test_v1_ledger_is_ignored_and_next_save_migrates_to_v2(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({
        "strategy": {"state": HEDGED, "naked_entry": 88.0, "hedge_entry": 100.0, "hedge_low": 90.0},
        "ledger": {"spot_btc": 9.0, "usdc": -500.0, "short_qty": 9.0},
        "last_bar_ms": 123,
        "long_stop_oid": 456,
        "long_stop_trigger": 95.0,
        "long_stop_qty": 1.2,
        "bot_spot_oids": [11],
        "ema_i": 91.0,
        "c_i": 92.0,
    }), encoding="utf-8")

    store = StateStore(path)
    loaded = store.load()
    assert loaded.strategy.naked_entry == 88.0
    assert loaded.last_bar_ms == 123
    assert loaded.long_stop_oid == 456
    assert loaded.ema_i == 91.0
    assert not hasattr(loaded, "ledger")

    store.save(loaded)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 2
    assert "ledger" not in raw
    assert raw["strategy"]["naked_entry"] == 88.0
    assert raw["long_stop_oid"] == 456
    assert raw["bot_spot_oids"] == [11]
