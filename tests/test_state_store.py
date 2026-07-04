from bot.state_store import BotState, StateStore
from bot.coin_accounting import HodlLedger
from strategy.models import HEDGED, StrategyState


def test_state_store_roundtrip(tmp_path) -> None:
    path = tmp_path / "state.json"
    store = StateStore(path)
    state = BotState(
        strategy=StrategyState(state=HEDGED, hedge_entry=100.0, hedge_low=90.0),
        ledger=HodlLedger(spot_btc=1.2, short_qty=1.2, short_entry=100.0),
        last_bar_ms=123,
        long_stop_oid=456,
        long_stop_trigger=95.0,
        long_stop_qty=1.2,
        bot_spot_oids=[11, 12],
        last_price=95.0,
    )
    store.save(state)

    loaded = store.load()
    assert loaded.strategy.state == HEDGED
    assert loaded.strategy.hedge_entry == 100.0
    assert loaded.strategy.hedge_low == 90.0
    assert loaded.ledger.spot_btc == 1.2
    assert loaded.ledger.short_qty == 1.2
    assert loaded.last_bar_ms == 123
    assert loaded.long_stop_oid == 456
    assert loaded.long_stop_trigger == 95.0
    assert loaded.bot_spot_oids == [11, 12]
    assert loaded.last_price == 95.0
