from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bot.config import load_config
from bot.overlay_leg import maintain_overlay, run_once
from bot.overlay_state import OverlayBotState, OverlayStateStore
from strategy.overlay_machine import OverlayState


@dataclass
class Snap:
    spot_btc: float = 0.0
    spot_usdc_free: float = 0.0
    perp_long_qty: float = 0.0
    perp_long_entry: float = 0.0
    perp_short_qty: float = 0.0
    perp_short_entry: float = 0.0
    perp_upl: float = 0.0
    equity_usd: float = 1000.0


class FakeInfo:
    asset_to_sz_decimals = {0: 5}

    def name_to_asset(self, name):
        return 0


class FakeExchange:
    info = FakeInfo()


class FakeClient:
    account_address = "0xabc"

    def __init__(self, *, fail_sl: bool = False, fail_cancel=None, fail_alo: bool = False) -> None:
        self.exchange = FakeExchange()
        self.fail_sl = fail_sl
        self.fail_cancel = set(fail_cancel or [])
        self.fail_alo = fail_alo
        self.calls: list[tuple] = []
        self.seq = 100

    def _oid(self) -> int:
        self.seq += 1
        return self.seq

    def place_limit_alo(self, symbol, is_buy, sz, px, *, reduce_only=False, cloid=None):
        self.calls.append(("alo", symbol, is_buy, sz, px, reduce_only, cloid))
        if self.fail_alo:
            raise RuntimeError("alo failed")
        return {"orderId": self._oid(), "resting": True}

    def place_trigger(self, symbol, is_buy, sz, trigger_px, tpsl, reduce_only=True, cloid=None):
        self.calls.append(("trigger", symbol, is_buy, sz, trigger_px, tpsl, reduce_only, cloid))
        if self.fail_sl:
            raise RuntimeError("sl failed")
        return {"orderId": self._oid(), "resting": True}

    def cancel(self, symbol, oid):
        self.calls.append(("cancel", symbol, int(oid)))
        if int(oid) in self.fail_cancel:
            raise RuntimeError("cancel failed")
        return {"status": "ok"}

    def update_leverage(self, *args, **kwargs):
        self.calls.append(("update_leverage", args, kwargs))
        return {"status": "ok"}


class FakeAccount:
    def __init__(self, snap: Snap, orders=None, statuses=None, fail_snapshot: bool = False) -> None:
        self.snap = snap
        self.orders = list(orders or [])
        self.statuses = statuses or {}
        self.fail_snapshot = fail_snapshot
        self.status_calls: list[int] = []

    def snapshot(self, **kwargs):
        if self.fail_snapshot:
            raise RuntimeError("snapshot failed")
        return self.snap

    def open_orders(self):
        return list(self.orders)

    def order_status(self, oid):
        self.status_calls.append(int(oid))
        value = self.statuses.get(int(oid), {})
        if isinstance(value, BaseException):
            raise value
        return value


class Signal:
    def __init__(self, last_price: float) -> None:
        self.last_price = last_price
        self.bar_open_ms = 1
        self.close = last_price
        self.prev_close = last_price
        self.ema = last_price
        self.prev_ema = last_price


def _config(tmp_path: Path, *, enable: bool = True) -> dict[str, Any]:
    return {
        "execution": {
            "execution_target": "mainnet",
            "perp_symbol": "BTC",
            "max_order_btc": 1.0,
        },
        "risk": {"min_notional_usd": 10.0},
        "strategy": {
            "overlay": {
                "enable": enable,
                "drop_trigger": 0.10,
                "mult": 1.0,
                "sl": 0.05,
                "tp_ladder": [1.0, 1.5, 2.0],
                "tp_splits": [0.5, 0.25, 0.25],
                "leverage": 5,
                "require_main_heartbeat": False,
                "state_path": str(tmp_path / "overlay_state.json"),
                "nav_store": str(tmp_path / "overlay_nav.jsonl"),
            }
        },
    }


def _store(cfg: dict[str, Any]) -> OverlayStateStore:
    return OverlayStateStore(cfg["strategy"]["overlay"]["state_path"])


def _seed_long(store: OverlayStateStore, *, sl_oid=9, remaining=0.01) -> None:
    state = store.load()
    assert state is not None
    state.leg.state = OverlayState.LONG
    state.leg.anchor = 100000.0
    state.leg.entry_px = 90000.0
    state.leg.notional_usd = 900.0
    state.leg.contracts_open = 0.01
    state.leg.contracts_remaining = remaining
    state.orders.tp1_oid = 1
    state.orders.tp1_cloid = "0x484f444c4f5630" + "0" * 18
    state.orders.tp2_oid = 2
    state.orders.tp2_cloid = "0x484f444c4f5631" + "0" * 18
    state.orders.tp3_oid = 3
    state.orders.tp3_cloid = "0x484f444c4f5632" + "0" * 18
    state.orders.sl_oid = sl_oid
    state.orders.sl_cloid = "0x484f444c4f5673" + "0" * 18
    store.save(state)


def test_disabled_overlay_skips(tmp_path) -> None:
    cfg = _config(tmp_path, enable=False)
    res = maintain_overlay(cfg, FakeClient(), FakeAccount(Snap()), FakeAccount(Snap(spot_btc=1.0)),
                           _store(cfg), last_price=100000.0, now_ms=1, live=False)
    assert res.status == "skipped"


def test_live_overlay_freezes_without_main_engine_heartbeat(tmp_path) -> None:
    cfg = _config(tmp_path)
    cfg["strategy"]["overlay"]["require_main_heartbeat"] = True
    cfg["execution"]["state_path"] = str(tmp_path / "main_state.json")
    client = FakeClient()

    res = maintain_overlay(
        cfg,
        client,
        FakeAccount(Snap()),
        FakeAccount(Snap(spot_btc=0.1)),
        _store(cfg),
        last_price=100000.0,
        now_ms=1,
        live=True,
    )

    assert res.status == "frozen"
    assert any("heartbeat missing" in warning for warning in res.warnings)
    assert client.calls == []
    assert _store(cfg).load() is None


def test_dry_run_emits_entry_intent_without_writing_state(tmp_path) -> None:
    cfg = _config(tmp_path)
    store = _store(cfg)
    res = maintain_overlay(cfg, FakeClient(), FakeAccount(Snap()), FakeAccount(Snap(spot_btc=0.1)),
                           store, last_price=100000.0, now_ms=1, live=False)
    assert res.status == "dry_run"
    assert res.intent and res.intent["entry"]["px"] == 90000.0
    assert store.load() is None


def test_entry_fill_places_tp_and_sl(tmp_path) -> None:
    cfg = _config(tmp_path)
    store = _store(cfg)
    client = FakeClient()
    overlay = FakeAccount(Snap(perp_long_qty=0.01, perp_long_entry=90000.0, equity_usd=1000.0), orders=[])
    main = FakeAccount(Snap(spot_btc=0.1))

    res = maintain_overlay(cfg, client, overlay, main, store, last_price=90000.0, now_ms=1000, live=True)

    assert res.status == "ok"
    assert [c[0] for c in client.calls] == ["alo", "alo", "alo", "trigger"]
    state = store.load()
    assert state.leg.state.value == "LONG"
    assert state.leg.contracts_remaining == 0.01
    assert state.orders.sl_oid is not None


def test_partial_tp_replaces_sl_size_anchor_new_first(tmp_path) -> None:
    cfg = _config(tmp_path)
    store = _store(cfg)
    store.save(store.load() or OverlayBotState.fresh(100000.0))
    _seed_long(store)
    old_sl = {"coin": "BTC", "oid": 9, "cloid": "0x484f444c4f5673" + "0" * 18,
              "isTrigger": True, "orderType": "Stop Market", "side": "A",
              "reduceOnly": True, "triggerPx": "85500", "sz": "0.01"}
    client = FakeClient(fail_cancel={9})
    overlay = FakeAccount(Snap(perp_long_qty=0.008, perp_long_entry=90000.0), orders=[old_sl])
    main = FakeAccount(Snap(spot_btc=0.1))

    res = maintain_overlay(cfg, client, overlay, main, store, last_price=99000.0, now_ms=2000, live=True)

    assert any(c[0] == "trigger" and c[3] == 0.008 for c in client.calls)
    assert ("cancel", "BTC", 9) in client.calls
    assert store.load().orders.sl_oid != 9
    assert any("new SL" in w for w in res.warnings)


def test_sl_place_failure_keeps_old_anchor(tmp_path) -> None:
    cfg = _config(tmp_path)
    store = _store(cfg)
    store.save(store.load() or OverlayBotState.fresh(100000.0))
    _seed_long(store)
    old_sl = {"coin": "BTC", "oid": 9, "cloid": "0x484f444c4f5673" + "0" * 18,
              "isTrigger": True, "orderType": "Stop Market", "side": "A",
              "reduceOnly": True, "triggerPx": "85500", "sz": "0.01"}
    client = FakeClient(fail_sl=True)
    overlay = FakeAccount(Snap(perp_long_qty=0.008, perp_long_entry=90000.0), orders=[old_sl])
    main = FakeAccount(Snap(spot_btc=0.1))

    res = maintain_overlay(cfg, client, overlay, main, store, last_price=99000.0, now_ms=2000, live=True)

    assert store.load().orders.sl_oid == 9
    assert any("keep old SL 9" in w for w in res.warnings)


def test_long_sweeps_orphan_sl(tmp_path) -> None:
    cfg = _config(tmp_path)
    store = _store(cfg)
    store.save(store.load() or OverlayBotState.fresh(100000.0))
    _seed_long(store)
    orders = [
        {"coin": "BTC", "oid": 9, "cloid": "0x484f444c4f5673" + "0" * 18,
         "isTrigger": True, "orderType": "Stop Market", "side": "A", "reduceOnly": True, "triggerPx": "85500", "sz": "0.01"},
        {"coin": "BTC", "oid": 10, "cloid": "0x484f444c4f5673" + "1" * 18,
         "isTrigger": True, "orderType": "Stop Market", "side": "A", "reduceOnly": True, "triggerPx": "85500", "sz": "0.01"},
    ]
    client = FakeClient()
    overlay = FakeAccount(Snap(perp_long_qty=0.01, perp_long_entry=90000.0), orders=orders)
    main = FakeAccount(Snap(spot_btc=0.1))

    maintain_overlay(cfg, client, overlay, main, store, last_price=99000.0, now_ms=2000, live=True)

    assert ("cancel", "BTC", 10) in client.calls
    assert ("cancel", "BTC", 9) not in client.calls


def test_full_close_filled_sl_resets(tmp_path) -> None:
    cfg = _config(tmp_path)
    store = _store(cfg)
    store.save(store.load() or OverlayBotState.fresh(100000.0))
    _seed_long(store)
    overlay = FakeAccount(Snap(perp_long_qty=0.0), orders=[], statuses={9: {"status": "filled"}})
    main = FakeAccount(Snap(spot_btc=0.1))

    res = maintain_overlay(cfg, FakeClient(), overlay, main, store, last_price=85000.0, now_ms=2000, live=True)

    assert "sl_fill" in res.actions
    assert store.load().leg.state.value == "FLAT"
    assert store.load().leg.anchor == 85000.0


def test_full_close_unknown_status_waits_without_reset(tmp_path) -> None:
    cfg = _config(tmp_path)
    store = _store(cfg)
    store.save(store.load() or OverlayBotState.fresh(100000.0))
    _seed_long(store)
    overlay = FakeAccount(Snap(perp_long_qty=0.0), orders=[], statuses={9: {}})
    main = FakeAccount(Snap(spot_btc=0.1))

    res = maintain_overlay(cfg, FakeClient(), overlay, main, store, last_price=85000.0, now_ms=2000, live=True)

    assert res.status == "waiting"
    assert store.load().leg.state.value == "LONG"


def test_short_position_freezes(tmp_path) -> None:
    cfg = _config(tmp_path)
    res = maintain_overlay(cfg, FakeClient(), FakeAccount(Snap(perp_short_qty=0.01)), FakeAccount(Snap(spot_btc=0.1)),
                           _store(cfg), last_price=100000.0, now_ms=1, live=True)
    assert res.status == "frozen"


def test_truth_read_failure_is_fail_closed(tmp_path) -> None:
    cfg = _config(tmp_path)
    res = maintain_overlay(cfg, FakeClient(), FakeAccount(Snap(), fail_snapshot=True), FakeAccount(Snap(spot_btc=0.1)),
                           _store(cfg), last_price=100000.0, now_ms=1, live=True)
    assert res.status == "error"


def test_run_once_dry_uses_injected_runtime_and_config_file(tmp_path) -> None:
    cfg = _config(tmp_path)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(json.dumps(cfg), encoding="utf-8")

    out = run_once(str(config_path), execute=False, client=FakeClient(),
                   overlay_account=FakeAccount(Snap()), main_account=FakeAccount(Snap(spot_btc=0.1)),
                   signal=Signal(100000.0), now_ms=1)

    assert "overlay dry_run" in out
    assert not Path(cfg["strategy"]["overlay"]["state_path"]).exists()


def test_full_close_without_sl_anchor_price_below_entry_books_sl(tmp_path) -> None:
    # 无 SL 锚 + 全平:不能永久 waiting;价低于入场 → 按 SL 归因并 reset(镜像 OKX 无锚兜底)。
    cfg = _config(tmp_path)
    store = _store(cfg)
    store.save(OverlayBotState.fresh(100000.0))
    _seed_long(store, sl_oid=None)
    client = FakeClient()
    acct = FakeAccount(Snap(perp_long_qty=0.0))

    res = maintain_overlay(cfg, client, acct, FakeAccount(Snap(spot_btc=0.01)), store,
                           last_price=85000.0, now_ms=5000, live=True)

    assert res.status == "ok"
    assert "sl_fill" in res.actions
    assert any("price-heuristic" in w for w in res.warnings)
    state = store.load()
    assert state.leg.state.value == "FLAT" and state.leg.anchor == 85000.0
    assert acct.status_calls == []          # 无锚,不该去查终态


def test_full_close_without_sl_anchor_price_above_entry_books_tp(tmp_path) -> None:
    cfg = _config(tmp_path)
    store = _store(cfg)
    store.save(OverlayBotState.fresh(100000.0))
    _seed_long(store, sl_oid=None)
    client = FakeClient()
    acct = FakeAccount(Snap(perp_long_qty=0.0))

    res = maintain_overlay(cfg, client, acct, FakeAccount(Snap(spot_btc=0.01)), store,
                           last_price=99500.0, now_ms=5000, live=True)

    assert res.status == "ok"
    assert "sl_fill" not in res.actions
    assert any(a.startswith("tp") for a in res.actions)
    assert store.load().leg.state.value == "FLAT"
