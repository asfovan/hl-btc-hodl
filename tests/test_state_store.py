from bot.state_store import BotState, StateStore
from strategy.models import HEDGED, StrategyState


def test_state_store_roundtrip(tmp_path) -> None:
    path = tmp_path / "state.json"
    store = StateStore(path)
    state = BotState(strategy=StrategyState(state=HEDGED, hedge_entry=100.0, hedge_low=90.0), last_price=95.0)
    store.save(state)

    loaded = store.load()
    assert loaded.strategy.state == HEDGED
    assert loaded.strategy.hedge_entry == 100.0
    assert loaded.strategy.hedge_low == 90.0
    assert loaded.last_price == 95.0

