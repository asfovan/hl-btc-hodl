from __future__ import annotations

import json
import sys
from pathlib import Path

from bot.market_data import MarketSignal
import bot.split_watcher as split_watcher
from bot.split_watcher import watch_split_once
from bot.state_store import StateStore
from exchange.hl_account import AccountSnapshot
from tests.test_state_engine import FakeAccount, FakeClient, _config


def _seed_naked_state(cfg_path: Path, *, long_stop_trigger: float, naked_entry: float = 100.0,
                      long_stop_oid: int | None = 999, long_qty: float = 1.0) -> Path:
    """Write a NAKED_LONG state with a live long overlay + resting stop anchor."""
    state_path = cfg_path.parent / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "strategy": {"state": "NAKED_LONG", "naked_entry": naked_entry,
                             "hedge_entry": 0.0, "hedge_low": 0.0},
                "ledger": {"spot_btc": 1.0, "usdc": 0.0, "long_qty": long_qty,
                           "long_entry": naked_entry, "short_qty": 0.0, "short_entry": 0.0},
                "last_bar_ms": 1000,
                "long_stop_oid": long_stop_oid,
                "long_stop_trigger": long_stop_trigger,
                "long_stop_qty": long_qty,
                "last_price": naked_entry,
            }
        ),
        encoding="utf-8",
    )
    return state_path


def _signal(last_price: float) -> MarketSignal:
    return MarketSignal(bar_open_ms=1000, prev_close=last_price, close=last_price,
                        prev_ema=100.0, ema=100.0, last_price=last_price)


def _runtime(cfg: Path):
    """Build a watcher runtime dict mirroring _build_watcher_runtime, with fakes."""
    from bot.config import load_config
    config = load_config(str(cfg))
    config["__config_path__"] = str(cfg)
    return config


# --- skip / guard paths: never touch state, never order -------------------------

def test_not_live_skips(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="none")
    _seed_naked_state(cfg, long_stop_trigger=95.0)
    config = _runtime(cfg)
    store = StateStore(tmp_path / "state.json")
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=0.0))

    res = watch_split_once(config, client, account, object(), store,
                           live=False, now_ms=2000, signal=_signal(95.0))

    assert res["status"] == "skipped"
    assert res["reason"] == "not_live"
    assert client.calls == []


def test_no_anchor_skips(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked_state(cfg, long_stop_trigger=95.0, long_stop_oid=None)
    config = _runtime(cfg)
    store = StateStore(tmp_path / "state.json")
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=0.0))

    res = watch_split_once(config, client, account, object(), store,
                           live=True, now_ms=2000, signal=_signal(95.0))

    assert res["status"] == "skipped"
    assert res["reason"] == "no_long_stop_anchor"
    assert client.calls == []


def test_long_leg_still_open_waits(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked_state(cfg, long_stop_trigger=95.0)
    config = _runtime(cfg)
    store = StateStore(tmp_path / "state.json")
    client = FakeClient()
    # live long still present -> no split.
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0))

    res = watch_split_once(config, client, account, object(), store,
                           live=True, now_ms=2000, signal=_signal(95.0))

    assert res["status"] == "waiting"
    assert res["reason"] == "long_leg_still_open"
    assert client.calls == []


def test_manual_close_above_trigger_skips(tmp_path) -> None:
    # Long vanished but price (99) is well above trigger (95): manual/external close,
    # NOT the stop. Watcher must NOT force a hedge; leave it for the 15m reconcile.
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked_state(cfg, long_stop_trigger=95.0)
    config = _runtime(cfg)
    store = StateStore(tmp_path / "state.json")
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(
        spot_btc=1.0, perp_long_qty=0.0, perp_short_qty=0.0,
        long_stops=({"oid": 999, "trigger_px": 95.0, "sz": 1.0},),
    ))

    res = watch_split_once(config, client, account, object(), store,
                           live=True, now_ms=2000, signal=_signal(99.0))

    assert res["status"] == "skipped"
    assert res["reason"] == "manual_close_or_stop_not_filled"
    assert client.calls == []
    # state untouched: still NAKED_LONG with the anchor.
    reloaded = store.load()
    assert reloaded.strategy.state == "NAKED_LONG"
    assert reloaded.long_stop_oid == 999


# --- the completion path: delegates to run_once, opens the short, persists -------

def test_split_at_trigger_completes_hedge(tmp_path) -> None:
    # Long vanished and price (95) is at the trigger: a genuine intrabar naked_stop
    # fill -> watcher delegates to run_once which opens the full short hedge + saves.
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked_state(cfg, long_stop_trigger=95.0)
    config = _runtime(cfg)
    store = StateStore(tmp_path / "state.json")
    client = FakeClient()
    account = FakeAccount(
        AccountSnapshot(spot_btc=1.0, perp_long_qty=0.0, perp_short_qty=0.0),
        order_status={"status": "filled"},
    )

    res = watch_split_once(config, client, account, object(), store,
                           live=True, now_ms=2000, signal=_signal(95.0))

    assert res["status"] == "completed"
    assert res["reason"] == "split_hedge_completed"
    # delegated run_once placed the short hedge (a sell open, is_buy False).
    assert "naked_stop_split" in res["report"]
    assert "市价卖" in res["report"]
    # state persisted to HEDGED by run_once.
    reloaded = store.load()
    assert reloaded.strategy.state == "HEDGED"


def test_no_local_state_skips(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    config = _runtime(cfg)
    store = StateStore(tmp_path / "state.json")  # file not created
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=0.0))

    res = watch_split_once(config, client, account, object(), store,
                           live=True, now_ms=2000, signal=_signal(95.0))

    assert res["status"] == "skipped"
    assert res["reason"] == "no_local_state"
    assert client.calls == []


def test_runtime_init_retries_then_succeeds(monkeypatch) -> None:
    calls = {"n": 0}
    sleeps: list[float] = []
    runtime = ({"execution": {}}, object(), object(), object(), object(), True)

    def flaky_build(config_path: str):
        assert config_path == "configs/config.yaml"
        calls["n"] += 1
        if calls["n"] < 3:
            raise TimeoutError("temporary HL timeout")
        return runtime

    monkeypatch.setattr(split_watcher, "_build_watcher_runtime", flaky_build)
    monkeypatch.setattr(split_watcher.time, "sleep", lambda seconds: sleeps.append(seconds))

    got_runtime, err = split_watcher._build_watcher_runtime_with_retry(
        "configs/config.yaml", attempts=3, backoff_seconds=0.5
    )

    assert got_runtime == runtime
    assert err is None
    assert calls["n"] == 3
    assert sleeps == [0.5, 1.0]


def test_runtime_init_failure_is_fail_open_error(monkeypatch) -> None:
    calls = {"n": 0}

    def broken_build(_config_path: str):
        calls["n"] += 1
        raise TimeoutError("HL still down")

    monkeypatch.setattr(split_watcher, "_build_watcher_runtime", broken_build)
    monkeypatch.setattr(split_watcher.time, "sleep", lambda _seconds: None)

    got_runtime, err = split_watcher._build_watcher_runtime_with_retry(
        "configs/config.yaml", attempts=2, backoff_seconds=0.0
    )

    assert got_runtime is None
    assert err is not None
    assert err["status"] == "error"
    assert "runtime_init_failed_after_2_attempts" in err["reason"]
    assert "TimeoutError: HL still down" in err["reason"]
    assert calls["n"] == 2


def test_main_requires_execute_second_gate(monkeypatch) -> None:
    seen: list[bool] = []
    runtime = ({"strategy": {"variant": "unhedge_2x"}}, object(), object(), object(), object(), True)
    monkeypatch.setattr(split_watcher, "_build_watcher_runtime_with_retry", lambda *a, **k: (runtime, None))
    monkeypatch.setattr(
        split_watcher,
        "watch_split_once",
        lambda *a, live, **k: seen.append(live) or {"status": "skipped", "reason": "test"},
    )
    monkeypatch.setattr(sys, "argv", ["split_watcher", "--once", "--quiet-idle"])

    assert split_watcher.main() == 0
    assert seen == [False]


def test_main_returns_nonzero_when_poll_errors(monkeypatch) -> None:
    runtime = ({"strategy": {"variant": "unhedge_2x"}}, object(), object(), object(), object(), True)
    monkeypatch.setattr(split_watcher, "_build_watcher_runtime_with_retry", lambda *a, **k: (runtime, None))
    monkeypatch.setattr(
        split_watcher,
        "watch_split_once",
        lambda *a, **k: {"status": "error", "reason": "read timeout"},
    )
    monkeypatch.setattr(sys, "argv", ["split_watcher", "--once", "--execute", "--quiet-idle"])

    assert split_watcher.main() == 1
