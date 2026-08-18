from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import bot.state_engine as se
from bot.execution_plan import OrderIntent
from bot.market_data import MarketSignal
from bot.state_engine import run_once
from exchange.hl_account import AccountSnapshot
from strategy.models import NAKED_LONG, StrategyParams, StrategyState


def _seed_naked_state(cfg_path: Path, *, long_stop_trigger: float, naked_entry: float = 100.0) -> None:
    """Write a NAKED_LONG state with a live long overlay + resting stop anchor."""
    state_path = cfg_path.parent / "state.json"
    state_path.write_text(
        json.dumps(
            {
                "strategy": {"state": "NAKED_LONG", "naked_entry": naked_entry,
                             "hedge_entry": 0.0, "hedge_low": 0.0},
                "last_bar_ms": 1000,
                "long_stop_oid": 999,
                "long_stop_trigger": long_stop_trigger,
                "long_stop_qty": 1.0,
                "last_price": naked_entry,
            }
        ),
        encoding="utf-8",
    )


def _config(
    tmp_path: Path,
    *,
    execution_target: str = "none",
    production_lock: bool = False,
    auto_gap: bool = False,
) -> Path:
    path = tmp_path / "config.yaml"
    state_path = tmp_path / "state.json"
    path.write_text(
        f"""
execution:
  execution_target: {execution_target}
  production_lock: {str(production_lock).lower()}
  env_path: unused.env
  spot_symbol: UBTC/USDC
  perp_symbol: BTC
  state_path: "{state_path}"
  leverage: 10
  gap_auto_recovery:
    enabled: {str(auto_gap).lower()}
    max_hold_bars: 8
strategy:
  variant: unhedge_2x
  symbol: BTC
  ema_timeframe: 1d
  base: 15m
  tp_pct: 4.0
  sl_pct: 3.0
  naked_stop_pct: 5.0
risk:
  reconcile_overlay: {str(not production_lock).lower()}
  max_debt_ratio: 0.60
  min_notional_usd: 10.0
hyperliquid:
  base_url: https://api.hyperliquid.xyz
  timeout_seconds: 1
""",
        encoding="utf-8",
    )
    return path


class FakeClient:
    account_address = "0xabc"

    def __init__(self) -> None:
        self.exchange = type("Exchange", (), {"info": object()})()
        self.calls = []

    def market_open(self, **kwargs):
        self.calls.append(("market_open", kwargs))
        return {"orderId": 1, "executedQty": kwargs.get("sz"), "avgPrice": "100"}

    def market_close(self, **kwargs):
        self.calls.append(("market_close", kwargs))
        return {"orderId": 2, "executedQty": kwargs.get("sz"), "avgPrice": "100"}

    def place_trigger(self, **kwargs):
        self.calls.append(("place_trigger", kwargs))
        return {"orderId": 3, "resting": True}

    def spot_market_buy(self, **kwargs):
        self.calls.append(("spot_market_buy", kwargs))
        return {"orderId": 4, "executedQty": kwargs.get("qty_btc_est"), "avgPrice": "100"}

    def cancel(self, symbol, oid):
        self.calls.append(("cancel", {"symbol": symbol, "oid": oid}))
        return {"status": "ok"}


class FakeAccount:
    def __init__(self, snap: AccountSnapshot, *, order_status: dict | None = None) -> None:
        self.snap = snap
        self._order_status = order_status or {}

    def snapshot(self, **kwargs):
        return self.snap

    def order_status(self, oid):
        return self._order_status


class RecoveryAccount(FakeAccount):
    def __init__(
        self,
        btc: AccountSnapshot,
        *,
        eth: AccountSnapshot | None = None,
        open_orders: list[dict] | None = None,
    ) -> None:
        super().__init__(btc)
        self.eth = eth or AccountSnapshot(symbol="ETH", account_mode="unified")
        self.orders = list(open_orders or [])

    def snapshot_many(self, **kwargs):
        return {"BTC": self.snap, "ETH": self.eth}

    def open_orders(self):
        return list(self.orders)


class SequenceAccount:
    def __init__(self, snaps: list[AccountSnapshot]) -> None:
        self.snaps = snaps
        self.index = 0

    def snapshot(self, **kwargs):
        if self.index < len(self.snaps):
            snap = self.snaps[self.index]
            self.index += 1
            return snap
        return self.snaps[-1]

    def order_status(self, oid):
        return {}


class FillSequenceAccount(SequenceAccount):
    def __init__(self, snaps: list[AccountSnapshot], fills: list[dict]) -> None:
        super().__init__(snaps)
        self.fills = fills

    def user_fills(self, *, start_time: int, end_time: int):
        return [
            f for f in self.fills
            if start_time <= int(f.get("time", 0)) <= end_time
        ]


class MutableAccount(FakeAccount):
    def __init__(self, snap: AccountSnapshot, *, order_status: dict | None = None) -> None:
        if not snap.account_mode:
            snap = replace(snap, account_mode="unified")
        super().__init__(snap, order_status=order_status)


class MutableClient(FakeClient):
    def __init__(
        self,
        account: MutableAccount,
        *,
        fill_fractions: list[float] | None = None,
        open_prices: list[float | None] | None = None,
        close_fill_fractions: list[float] | None = None,
        close_prices: list[float | None] | None = None,
    ) -> None:
        super().__init__()
        self.account = account
        self.fill_fractions = list(fill_fractions or [1.0])
        self.open_prices = list(open_prices or [100.0])
        self.close_fill_fractions = list(close_fill_fractions or [1.0])
        self.close_prices = list(close_prices or [100.0])

    def market_open(self, **kwargs):
        requested = float(kwargs["sz"])
        fraction = self.fill_fractions.pop(0) if self.fill_fractions else 1.0
        filled = requested * fraction
        price = self.open_prices.pop(0) if self.open_prices else 100.0
        snap = self.account.snap
        if kwargs["is_buy"]:
            old_qty = snap.perp_long_qty
            entry = 0.0 if price is None else (
                (old_qty * snap.perp_long_entry + filled * price) / (old_qty + filled)
            )
            self.account.snap = replace(snap, perp_long_qty=old_qty + filled, perp_long_entry=entry)
        else:
            old_qty = snap.perp_short_qty
            entry = 0.0 if price is None else (
                (old_qty * snap.perp_short_entry + filled * price) / (old_qty + filled)
            )
            self.account.snap = replace(snap, perp_short_qty=old_qty + filled, perp_short_entry=entry)
        self.calls.append(("market_open", kwargs))
        return {"orderId": len(self.calls), "executedQty": filled, "avgPrice": price}

    def market_close(self, **kwargs):
        requested = float(kwargs["sz"])
        fraction = self.close_fill_fractions.pop(0) if self.close_fill_fractions else 1.0
        filled = requested * fraction
        price = self.close_prices.pop(0) if self.close_prices else 100.0
        snap = self.account.snap
        if snap.perp_long_qty > 0.0:
            self.account.snap = replace(snap, perp_long_qty=max(0.0, snap.perp_long_qty - filled), perp_long_entry=0.0)
        else:
            self.account.snap = replace(snap, perp_short_qty=max(0.0, snap.perp_short_qty - filled), perp_short_entry=0.0)
        self.calls.append(("market_close", kwargs))
        return {"orderId": len(self.calls), "executedQty": filled, "avgPrice": price}

    def spot_market_buy(self, **kwargs):
        filled = float(kwargs["qty_btc_est"])
        snap = self.account.snap
        spent = filled * 100.0
        self.account.snap = replace(
            snap,
            spot_btc=snap.spot_btc + filled,
            spot_usdc_free=max(0.0, snap.spot_usdc_free - spent),
            spot_usdc_available_after_maintenance=max(
                0.0,
                snap.spot_usdc_available_after_maintenance - spent,
            ),
        )
        self.calls.append(("spot_market_buy", kwargs))
        return {"orderId": len(self.calls), "executedQty": filled, "avgPrice": "100"}

    def place_trigger(self, **kwargs):
        snap = self.account.snap
        oid = len(self.calls) + 1
        stop = {
            "oid": oid,
            "trigger_px": float(kwargs["trigger_px"]),
            "sz": float(kwargs["sz"]),
            "is_buy": False,
            "reduce_only": True,
        }
        self.account.snap = replace(snap, long_stops=tuple(snap.long_stops) + (stop,))
        self.calls.append(("place_trigger", kwargs))
        return {"orderId": oid, "resting": True}

    def cancel(self, symbol, oid):
        snap = self.account.snap
        self.account.snap = replace(
            snap,
            long_stops=tuple(
                stop for stop in snap.long_stops if int(stop.get("oid") or 0) != int(oid)
            ),
        )
        self.calls.append(("cancel", {"symbol": symbol, "oid": oid}))
        return {"status": "ok"}


def _base_config(tmp_path: Path, *, production: bool = False) -> Path:
    cfg = _config(tmp_path, execution_target="mainnet" if production else "none")
    text = cfg.read_text(encoding="utf-8")
    text = text.replace("execution_target: mainnet", "execution_target: mainnet\n  production_lock: true")
    text = text.replace("reconcile_overlay: true", "reconcile_overlay: false")
    text = text.replace("variant: unhedge_2x", "variant: base")
    cfg.write_text(text, encoding="utf-8")
    return cfg


def _production_config(tmp_path: Path) -> Path:
    cfg = _config(tmp_path, execution_target="mainnet", production_lock=True)
    text = cfg.read_text(encoding="utf-8")
    text = text.replace("  naked_stop_pct: 5.0", "  naked_stop_pct: 5.0\n  overlay:\n    enable: false")
    cfg.write_text(text, encoding="utf-8")
    return cfg


def _live_cfg(*, reserve_ratio: float = 0.0, min_notional: float = 10.0) -> dict:
    return {
        "execution": {
            "spot_symbol": "UBTC/USDC",
            "perp_symbol": "BTC",
            "leverage": 10,
        },
        "strategy": {"variant": "unhedge_2x"},
        "risk": {
            "reconcile_overlay": True,
            "usdc_reserve_ratio": reserve_ratio,
            "min_notional_usd": min_notional,
        },
    }


def _event(*intents: OrderIntent):
    return type("Event", (), {"intents": intents})()


def test_reserved_spot_buy_qty_formula_and_disabled_mode() -> None:
    s = AccountSnapshot(spot_btc=2.0, spot_usdc_free=100.0, equity_usd=200.0)

    qty = se._reserved_spot_buy_qty(s, _live_cfg(reserve_ratio=0.20), 50.0)

    assert abs(qty - ((100.0 * 0.999 - 0.20 * 300.0) / 50.0)) < 1e-12
    assert se._reserved_spot_buy_qty(s, _live_cfg(reserve_ratio=0.20), 0.0) == 0.0
    assert abs(se._reserved_spot_buy_qty(s, _live_cfg(reserve_ratio=0.0), 50.0) - (100.0 * 0.999 / 50.0)) < 1e-12
    assert abs(se._reserved_spot_buy_qty(s, _live_cfg(reserve_ratio=-1.0), 50.0) - (100.0 * 0.999 / 50.0)) < 1e-12
    assert se._reserved_spot_buy_qty(s, _live_cfg(reserve_ratio=2.0), 50.0) == 0.0


def test_reserved_spot_buy_uses_unified_available_after_maintenance() -> None:
    cfg = _live_cfg(reserve_ratio=0.0)
    unified = AccountSnapshot(
        spot_btc=1.0,
        spot_usdc_free=100.0,
        spot_usdc_available_after_maintenance=25.0,
        account_mode="unified",
    )
    missing_truth = replace(unified, spot_usdc_available_after_maintenance=0.0)

    assert se._reserved_spot_buy_qty(unified, cfg, 100.0) == 25.0 * 0.999 / 100.0
    assert se._reserved_spot_buy_qty(missing_truth, cfg, 100.0) == 0.0


def test_live_unhedge_spot_buy_reserves_usdc_and_opens_long() -> None:
    cfg = _live_cfg(reserve_ratio=0.20)
    price = 100.0
    buy_snap = AccountSnapshot(spot_btc=1.0, spot_usdc_free=120.0, equity_usd=120.0)
    expected_buy = se._reserved_spot_buy_qty(buy_snap, cfg, price)
    after_buy = AccountSnapshot(
        spot_btc=1.0 + expected_buy,
        spot_usdc_free=120.0 - expected_buy * price,
        equity_usd=120.0 - expected_buy * price,
    )
    account = SequenceAccount([
        AccountSnapshot(spot_btc=1.0, perp_short_qty=1.0),
        AccountSnapshot(spot_btc=1.0, perp_short_qty=1.0),
        buy_snap,
        after_buy,
    ])
    client = FakeClient()

    se._execute_event_live(
        _event(
            OrderIntent("perp_short", "buy", 1.0, reduce_only=True),
            OrderIntent("spot", "buy", 1.0),
            OrderIntent("perp_long", "buy", 1.0),
        ),
        cfg,
        client,
        account,
        StrategyParams(),
        price=price,
    )

    spot_call = next(kw for name, kw in client.calls if name == "spot_market_buy")
    long_call = next(kw for name, kw in client.calls if name == "market_open" and kw["is_buy"])
    assert abs(spot_call["qty_btc_est"] - expected_buy) < 1e-12
    assert abs(long_call["sz"] - after_buy.spot_btc) < 1e-12


def test_live_reserved_buy_disabled_matches_full_free_usdc() -> None:
    cfg = _live_cfg(reserve_ratio=0.0, min_notional=0.0)
    client = FakeClient()

    se._execute_event_live(
        _event(OrderIntent("spot", "buy", 1.0)),
        cfg,
        client,
        SequenceAccount([AccountSnapshot(spot_btc=1.0, spot_usdc_free=120.0, equity_usd=120.0)]),
        StrategyParams(),
        price=100.0,
    )

    spot_call = next(kw for name, kw in client.calls if name == "spot_market_buy")
    assert abs(spot_call["qty_btc_est"] - (120.0 * 0.999 / 100.0)) < 1e-12


def test_live_reserved_buy_skips_when_reserve_consumes_free_usdc() -> None:
    cfg = _live_cfg(reserve_ratio=1.0)
    client = FakeClient()

    audit = se._execute_event_live(
        _event(OrderIntent("spot", "buy", 1.0)),
        cfg,
        client,
        SequenceAccount([AccountSnapshot(spot_btc=1.0, spot_usdc_free=50.0, equity_usd=200.0)]),
        StrategyParams(),
        price=100.0,
    )

    assert [name for name, _ in client.calls] == []
    assert audit == [se._local_ack("spot_usdc_not_available_or_dust", OrderIntent("spot", "buy", 1.0))]


def test_live_reserved_buy_retry_does_not_repeat_after_snapshot_updates() -> None:
    cfg = _live_cfg(reserve_ratio=0.20, min_notional=10.0)
    price = 100.0
    first = AccountSnapshot(spot_btc=1.0, spot_usdc_free=120.0, equity_usd=120.0)
    first_qty = se._reserved_spot_buy_qty(first, cfg, price)
    after_first = AccountSnapshot(
        spot_btc=1.0 + first_qty,
        spot_usdc_free=120.0 - first_qty * price,
        equity_usd=120.0 - first_qty * price,
    )

    client = FakeClient()
    se._execute_event_live(
        _event(OrderIntent("spot", "buy", 1.0)),
        cfg,
        client,
        SequenceAccount([first]),
        StrategyParams(),
        price=price,
    )
    se._execute_event_live(
        _event(OrderIntent("spot", "buy", 1.0)),
        cfg,
        client,
        SequenceAccount([after_first]),
        StrategyParams(),
        price=price,
    )

    assert [name for name, _ in client.calls] == ["spot_market_buy"]


def test_live_reserved_buy_skips_below_min_notional() -> None:
    cfg = _live_cfg(reserve_ratio=0.20, min_notional=10.0)
    client = FakeClient()

    audit = se._execute_event_live(
        _event(OrderIntent("spot", "buy", 1.0)),
        cfg,
        client,
        SequenceAccount([AccountSnapshot(spot_btc=1.0, spot_usdc_free=49.049049049, equity_usd=100.0)]),
        StrategyParams(),
        price=100.0,
    )

    assert [name for name, _ in client.calls] == []
    assert audit[0]["kwargs"]["note"] == "spot_usdc_not_available_or_dust"


def test_live_open_short_does_not_spend_unrelated_free_usdc() -> None:
    cfg = _live_cfg(reserve_ratio=0.20)
    price = 100.0
    buy_snap = AccountSnapshot(spot_btc=1.0, spot_usdc_free=120.0, equity_usd=120.0)
    client = FakeClient()

    se._execute_event_live(
        _event(OrderIntent("perp_short", "sell", 1.0)),
        cfg,
        client,
        SequenceAccount([buy_snap]),
        StrategyParams(),
        price=price,
    )

    short_call = next(kw for name, kw in client.calls if name == "market_open" and not kw["is_buy"])
    assert not any(name == "spot_market_buy" for name, _ in client.calls)
    assert abs(short_call["sz"] - buy_snap.spot_btc) < 1e-12


def test_run_once_report_only_routes_hedge_without_saving(tmp_path) -> None:
    cfg = _config(tmp_path)
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0))
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=101.0,
        close=99.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=99.0,
    )

    out = run_once(str(cfg), client=client, account=account, signal=signal, now_ms=2000)

    assert "📝纸面" in out  # report_only card tag
    assert "下穿EMA开空对冲" in out  # action label for HEDGE:cross_dn
    assert "市价平" in out  # close the long overlay
    assert "市价卖" in out  # open the short hedge
    assert client.calls == []
    assert not (tmp_path / "state.json").exists()


def test_run_once_live_executes_and_saves(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0))
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=101.0,
        close=99.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=99.0,
    )

    out = run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)

    assert "📝纸面" not in out  # live (mainnet) card has no paper tag
    assert client.calls[0][0] == "market_close"
    assert client.calls[-1][0] == "market_open"
    assert (tmp_path / "state.json").exists()
    heartbeat = json.loads((tmp_path / "main_engine_heartbeat.json").read_text(encoding="utf-8"))
    assert heartbeat["successful_at_ms"] == 2000
    assert heartbeat["fsm_state"] == "HEDGED"
    assert heartbeat["new_risk_allowed"] is True


def test_run_once_live_appends_nav_snapshot(tmp_path) -> None:
    """Live tick appends one NAV line (full USD NAV + UBTC stack) next to the
    state file; report_only writes nothing."""
    signal = MarketSignal(
        bar_open_ms=1000, prev_close=101.0, close=99.0, prev_ema=100.0, ema=100.0, last_price=99.0
    )
    snap = AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0, equity_usd=500.0)
    nav_file = tmp_path / "nav_snapshots.jsonl"

    # report_only: no NAV file written.
    run_once(str(_config(tmp_path)), client=FakeClient(), account=FakeAccount(snap),
             signal=signal, now_ms=2000)
    assert not nav_file.exists()

    # live: one line appended, nav = equity_usd + spot_btc*last_price.
    run_once(str(_config(tmp_path, execution_target="mainnet")), execute=True,
             client=FakeClient(), account=FakeAccount(snap), signal=signal, now_ms=2000)
    rows = [json.loads(ln) for ln in nav_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(rows) == 1
    assert rows[0]["ts"] == 2000
    assert rows[0]["nav"] == 500.0 + 1.0 * 99.0
    assert rows[0]["spot_btc"] == 1.0


def test_run_once_live_warns_when_usdc_reserve_ratio_too_low(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    text = cfg.read_text(encoding="utf-8").replace(
        "min_notional_usd: 10.0",
        "min_notional_usd: 10.0\n  usdc_reserve_ratio: 0.05",
    )
    cfg.write_text(text, encoding="utf-8")
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=101.0,
        close=101.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=101.0,
    )

    out = run_once(
        str(cfg),
        execute=True,
        client=FakeClient(),
        account=FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0)),
        signal=signal,
        now_ms=2000,
    )

    assert "usdc_reserve_ratio_too_low_for_perp_margin:0.05" in out


def test_run_once_live_allows_spot_driven_order_above_old_point_zero_one_cap(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0))
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=101.0,
        close=99.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=99.0,
    )

    run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)
    assert any(name == "market_open" and kwargs.get("sz") == 1.0 for name, kwargs in client.calls)


def test_run_once_live_cancels_orphan_long_stop_on_cross_dn_hedge(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    client = FakeClient()
    account = FakeAccount(
        AccountSnapshot(
            spot_btc=1.0,
            perp_long_qty=1.0,
            perp_long_entry=100.0,
            long_stops=({"oid": 999, "trigger_px": 95.0, "sz": 1.0},),
        )
    )
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=101.0,
        close=99.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=99.0,
    )

    run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)

    methods = [name for name, _ in client.calls]
    assert "cancel" in methods
    cancel_kwargs = next(kw for name, kw in client.calls if name == "cancel")
    assert cancel_kwargs["oid"] == 999


def test_split_above_trigger_is_manual_close_reopens_overlay(tmp_path) -> None:
    # Long vanished but price (99) is well above the stop trigger (95): a manual/external
    # close, NOT a naked_stop fill. Must NOT open a short; re-opens the 1x long overlay.
    cfg = _config(tmp_path)
    _seed_naked_state(cfg, long_stop_trigger=95.0)
    account = FakeAccount(AccountSnapshot(
        spot_btc=1.0, perp_long_qty=0.0, perp_short_qty=0.0,
        long_stops=({"oid": 999, "trigger_px": 95.0, "sz": 1.0},),
    ))
    signal = MarketSignal(bar_open_ms=1000, prev_close=99.0, close=99.0,
                          prev_ema=100.0, ema=100.0, last_price=99.0)

    out = run_once(str(cfg), client=FakeClient(), account=account, signal=signal, now_ms=2000)

    assert "naked_stop_split" not in out
    assert "NAKED_LONG" in out
    assert "市价买" in out  # overlay re-open (a long buy)
    assert "市价卖" not in out  # not a short


def test_split_at_trigger_completes_hedge(tmp_path) -> None:
    # Long vanished and price (95) is at the trigger: a genuine intrabar naked_stop fill,
    # so the split completes -> opens the full short hedge.
    cfg = _config(tmp_path)
    _seed_naked_state(cfg, long_stop_trigger=95.0)
    account = FakeAccount(
        AccountSnapshot(spot_btc=1.0, perp_long_qty=0.0, perp_short_qty=0.0),
        order_status={"status": "filled"},
    )
    signal = MarketSignal(bar_open_ms=1000, prev_close=95.0, close=95.0,
                          prev_ema=100.0, ema=100.0, last_price=95.0)

    out = run_once(str(cfg), client=FakeClient(), account=account, signal=signal, now_ms=2000)

    assert "naked_stop_split" in out
    assert "市价卖" in out  # full short hedge opened (a sell open)


def test_live_unhedge_retry_skips_already_closed_short_and_opens_long(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "strategy": {"state": "HEDGED", "naked_entry": 0.0, "hedge_entry": 100.0, "hedge_low": 90.0},
            "last_bar_ms": 1000,
        }),
        encoding="utf-8",
    )
    client = FakeClient()
    # Previous tick already closed the short; state was not saved.
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, spot_usdc_free=120.0, perp_short_qty=0.0))
    signal = MarketSignal(bar_open_ms=2000, prev_close=94.0, close=95.0,
                          prev_ema=100.0, ema=100.0, last_price=95.0)

    run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=3000)

    methods = [name for name, _ in client.calls]
    assert "market_close" not in methods
    assert "spot_market_buy" in methods
    assert "market_open" in methods


def test_run_once_live_remembers_bot_spot_order_and_excludes_cashflow(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "strategy": {"state": "HEDGED", "naked_entry": 0.0, "hedge_entry": 100.0, "hedge_low": 90.0},
            "last_bar_ms": 1000,
        }),
        encoding="utf-8",
    )
    client = FakeClient()
    # The spot fill has oid=4, matching FakeClient.spot_market_buy(). It is a
    # strategy buy-back and must not become an external BTC cashflow.
    fills = [
        {"time": 2500, "coin": "UBTC", "side": "B", "oid": 4, "hash": "bot",
         "px": "100", "sz": "0.5"},
    ]
    account = FillSequenceAccount(
        [AccountSnapshot(spot_btc=1.0, spot_usdc_free=120.0, perp_short_qty=0.0)],
        fills,
    )
    signal = MarketSignal(bar_open_ms=2000, prev_close=94.0, close=95.0,
                          prev_ema=100.0, ema=100.0, last_price=95.0)

    run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=3000)

    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["bot_spot_oids"] == [4]
    assert not (tmp_path / "cashflows.jsonl").exists()


def test_live_cross_retry_skips_already_closed_long_and_opens_short(tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    _seed_naked_state(cfg, long_stop_trigger=95.0)
    client = FakeClient()
    # Previous cross-down tick closed the long but failed before opening the short
    # and before saving state. The old stop is still open, so this is not a
    # naked_stop split; replaying the missed cross bar must still open the short.
    account = FakeAccount(AccountSnapshot(
        spot_btc=1.0, perp_long_qty=0.0, perp_short_qty=0.0,
        long_stops=({"oid": 999, "trigger_px": 95.0, "sz": 1.0},),
    ))
    signal = MarketSignal(bar_open_ms=2000, prev_close=101.0, close=99.0,
                          prev_ema=100.0, ema=100.0, last_price=99.0)

    run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=3000)

    methods = [name for name, _ in client.calls]
    assert "market_close" not in methods
    assert ("market_open", {"symbol": "BTC", "is_buy": False, "sz": 1.0}) in client.calls


def test_run_once_freezes_missed_cross_bar(monkeypatch, tmp_path) -> None:
    cfg = _config(tmp_path)
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "strategy": {"state": "NAKED_LONG", "naked_entry": 100.0,
                         "hedge_entry": 0.0, "hedge_low": 0.0},
            "last_bar_ms": 1000,
        }),
        encoding="utf-8",
    )
    before = state_path.read_bytes()
    signals = [
        MarketSignal(bar_open_ms=2000, prev_close=101.0, close=99.0,
                     prev_ema=100.0, ema=100.0, last_price=98.0),
        MarketSignal(bar_open_ms=3000, prev_close=99.0, close=98.0,
                     prev_ema=100.0, ema=100.0, last_price=98.0),
    ]
    monkeypatch.setattr(se, "load_market_signals", lambda *args, **kwargs: signals)

    out = run_once(
        str(cfg),
        client=FakeClient(),
        account=FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=100.0)),
        now_ms=4000,
    )

    assert "gap_frozen:new_bars=2" in out
    assert "GAP冻结" in out
    assert "市价平" not in out
    assert "市价卖" not in out
    assert state_path.read_bytes() == before


def test_live_gap_freezes_overlay_without_renewing_success_heartbeat(monkeypatch, tmp_path) -> None:
    cfg = _config(tmp_path, execution_target="mainnet")
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "strategy": {"state": "NAKED_LONG", "naked_entry": 100.0,
                         "hedge_entry": 0.0, "hedge_low": 0.0},
            "last_bar_ms": 1000,
        }),
        encoding="utf-8",
    )
    heartbeat_path = tmp_path / "main_engine_heartbeat.json"
    heartbeat_path.write_text(
        json.dumps({
            "successful_at_ms": 1500,
            "fsm_state": "NAKED_LONG",
            "bar_open_ms": 1000,
            "new_risk_allowed": True,
            "account_mode": "unified",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(se, "load_market_signals", lambda *args, **kwargs: [
        MarketSignal(bar_open_ms=2000, prev_close=101.0, close=99.0,
                     prev_ema=100.0, ema=100.0, last_price=98.0),
        MarketSignal(bar_open_ms=3000, prev_close=99.0, close=98.0,
                     prev_ema=100.0, ema=100.0, last_price=98.0),
    ])

    out = run_once(
        str(cfg),
        execute=True,
        client=FakeClient(),
        account=FakeAccount(AccountSnapshot(
            spot_btc=1.0,
            perp_long_qty=1.0,
            perp_long_entry=100.0,
            account_mode="unified",
        )),
        now_ms=4000,
    )

    assert "gap_frozen:new_bars=2" in out
    heartbeat = json.loads(heartbeat_path.read_text(encoding="utf-8"))
    assert heartbeat["successful_at_ms"] == 1500
    assert heartbeat["new_risk_allowed"] is False
    assert heartbeat["bar_open_ms"] == 3000


def test_live_gap_auto_recovers_hold_only_then_next_tick_renews_heartbeat(monkeypatch, tmp_path) -> None:
    cfg = _config(
        tmp_path,
        execution_target="mainnet",
        production_lock=True,
        auto_gap=True,
    )
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "strategy": {"state": "HEDGED", "naked_entry": 110.0,
                         "hedge_entry": 100.0, "hedge_low": 100.0},
            "last_bar_ms": 1000,
        }),
        encoding="utf-8",
    )
    heartbeat_path = tmp_path / "main_engine_heartbeat.json"
    heartbeat_path.write_text(
        json.dumps({
            "successful_at_ms": 1500,
            "fsm_state": "HEDGED",
            "bar_open_ms": 1000,
            "new_risk_allowed": True,
            "account_mode": "unified",
        }),
        encoding="utf-8",
    )
    base_ms = 15 * 60_000
    signals = [
        MarketSignal(bar_open_ms=1000 + base_ms, prev_close=100.0, close=99.0,
                     prev_ema=105.0, ema=105.0, last_price=98.0),
        MarketSignal(bar_open_ms=1000 + 2 * base_ms, prev_close=99.0, close=98.0,
                     prev_ema=105.0, ema=105.0, last_price=98.0),
    ]
    monkeypatch.setattr(se, "load_market_signals", lambda *args, **kwargs: signals)
    client = FakeClient()
    account = RecoveryAccount(AccountSnapshot(
        symbol="BTC",
        spot_btc=1.0,
        perp_short_qty=1.0,
        perp_short_entry=100.0,
        account_mode="unified",
    ))

    out = run_once(str(cfg), execute=True, client=client, account=account, now_ms=2_000_000)

    assert "GAP自愈" in out
    assert "gap_auto_recovered:new_bars=2" in out
    assert client.calls == []
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["last_bar_ms"] == 1000 + 2 * base_ms
    assert saved["strategy"]["hedge_low"] == 98.0
    assert len(list(tmp_path.glob("state.json.pre_auto_gap_*.bak"))) == 1
    heartbeat = json.loads(heartbeat_path.read_text(encoding="utf-8"))
    assert heartbeat["successful_at_ms"] == 1500
    assert heartbeat["new_risk_allowed"] is False

    next_signal = MarketSignal(
        bar_open_ms=1000 + 3 * base_ms,
        prev_close=98.0,
        close=98.5,
        prev_ema=105.0,
        ema=105.0,
        last_price=98.5,
    )
    out = run_once(
        str(cfg),
        execute=True,
        client=client,
        account=account,
        signal=next_signal,
        now_ms=3_000_000,
    )
    assert "GAP自愈" not in out
    heartbeat = json.loads(heartbeat_path.read_text(encoding="utf-8"))
    assert heartbeat["successful_at_ms"] == 3_000_000
    assert heartbeat["new_risk_allowed"] is True


def test_gap_auto_recovery_refuses_historical_transition(monkeypatch, tmp_path) -> None:
    cfg = _config(
        tmp_path,
        execution_target="mainnet",
        production_lock=True,
        auto_gap=True,
    )
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "strategy": {"state": "HEDGED", "naked_entry": 110.0,
                         "hedge_entry": 100.0, "hedge_low": 100.0},
            "last_bar_ms": 1000,
        }),
        encoding="utf-8",
    )
    before = state_path.read_bytes()
    base_ms = 15 * 60_000
    monkeypatch.setattr(se, "load_market_signals", lambda *args, **kwargs: [
        MarketSignal(bar_open_ms=1000 + base_ms, prev_close=100.0, close=104.0,
                     prev_ema=105.0, ema=105.0, last_price=104.0),
        MarketSignal(bar_open_ms=1000 + 2 * base_ms, prev_close=104.0, close=104.0,
                     prev_ema=105.0, ema=105.0, last_price=104.0),
    ])
    account = RecoveryAccount(AccountSnapshot(
        symbol="BTC", spot_btc=1.0, perp_short_qty=1.0, account_mode="unified",
    ))

    out = run_once(str(cfg), execute=True, client=FakeClient(), account=account, now_ms=2_000_000)

    assert "GAP冻结" in out
    assert "historical_transition" in out
    assert state_path.read_bytes() == before
    assert not list(tmp_path.glob("state.json.pre_auto_gap_*.bak"))


def test_gap_auto_recovery_never_mutates_report_only(monkeypatch, tmp_path) -> None:
    cfg = _config(
        tmp_path,
        execution_target="mainnet",
        production_lock=True,
        auto_gap=True,
    )
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "strategy": {"state": "HEDGED", "naked_entry": 110.0,
                         "hedge_entry": 100.0, "hedge_low": 100.0},
            "last_bar_ms": 1000,
        }),
        encoding="utf-8",
    )
    before = state_path.read_bytes()
    base_ms = 15 * 60_000
    monkeypatch.setattr(se, "load_market_signals", lambda *args, **kwargs: [
        MarketSignal(bar_open_ms=1000 + base_ms, prev_close=100.0, close=99.0,
                     prev_ema=105.0, ema=105.0, last_price=98.0),
        MarketSignal(bar_open_ms=1000 + 2 * base_ms, prev_close=99.0, close=98.0,
                     prev_ema=105.0, ema=105.0, last_price=98.0),
    ])
    account = RecoveryAccount(AccountSnapshot(
        symbol="BTC", spot_btc=1.0, perp_short_qty=1.0, account_mode="unified",
    ))

    out = run_once(str(cfg), client=FakeClient(), account=account, now_ms=2_000_000)

    assert "GAP冻结" in out
    assert "GAP自愈" not in out
    assert state_path.read_bytes() == before


def test_gap_auto_recovery_accepts_naked_long_only_with_matching_stop(monkeypatch, tmp_path) -> None:
    cfg = _config(
        tmp_path,
        execution_target="mainnet",
        production_lock=True,
        auto_gap=True,
    )
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "strategy": {"state": "NAKED_LONG", "naked_entry": 100.0,
                         "hedge_entry": 0.0, "hedge_low": 0.0},
            "last_bar_ms": 1000,
            "long_stop_oid": 999,
            "long_stop_qty": 1.0,
            "long_stop_trigger": 95.0,
        }),
        encoding="utf-8",
    )
    base_ms = 15 * 60_000
    monkeypatch.setattr(se, "load_market_signals", lambda *args, **kwargs: [
        MarketSignal(bar_open_ms=1000 + base_ms, prev_close=101.0, close=101.0,
                     prev_ema=100.0, ema=100.0, last_price=101.0),
        MarketSignal(bar_open_ms=1000 + 2 * base_ms, prev_close=101.0, close=102.0,
                     prev_ema=100.0, ema=100.0, last_price=102.0),
    ])
    stop = {"oid": 999, "trigger_px": 95.0, "sz": 1.0}
    account = RecoveryAccount(
        AccountSnapshot(
            symbol="BTC",
            spot_btc=1.0,
            perp_long_qty=1.0,
            perp_long_entry=100.0,
            account_mode="unified",
            long_stops=(stop,),
        ),
        open_orders=[{"coin": "BTC", "oid": 999}],
    )
    client = FakeClient()

    out = run_once(str(cfg), execute=True, client=client, account=account, now_ms=2_000_000)

    assert "GAP自愈" in out
    assert client.calls == []
    assert json.loads(state_path.read_text(encoding="utf-8"))["last_bar_ms"] == 1000 + 2 * base_ms


def test_gap_auto_recovery_backup_failure_keeps_gap_frozen(monkeypatch, tmp_path) -> None:
    cfg = _config(
        tmp_path,
        execution_target="mainnet",
        production_lock=True,
        auto_gap=True,
    )
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "strategy": {"state": "HEDGED", "naked_entry": 110.0,
                         "hedge_entry": 100.0, "hedge_low": 100.0},
            "last_bar_ms": 1000,
        }),
        encoding="utf-8",
    )
    before = state_path.read_bytes()
    base_ms = 15 * 60_000
    monkeypatch.setattr(se, "load_market_signals", lambda *args, **kwargs: [
        MarketSignal(bar_open_ms=1000 + base_ms, prev_close=100.0, close=99.0,
                     prev_ema=105.0, ema=105.0, last_price=98.0),
        MarketSignal(bar_open_ms=1000 + 2 * base_ms, prev_close=99.0, close=98.0,
                     prev_ema=105.0, ema=105.0, last_price=98.0),
    ])
    monkeypatch.setattr(se, "backup_state_file", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")))
    account = RecoveryAccount(AccountSnapshot(
        symbol="BTC", spot_btc=1.0, perp_short_qty=1.0, account_mode="unified",
    ))

    out = run_once(str(cfg), execute=True, client=FakeClient(), account=account, now_ms=2_000_000)

    assert "GAP冻结" in out
    assert "auto_recovery_failed:OSError:disk full" in out
    assert state_path.read_bytes() == before


def test_run_once_report_only_reconciles_missing_naked_overlay(tmp_path) -> None:
    cfg = _config(tmp_path)
    client = FakeClient()
    account = FakeAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=0.0))
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=100.0,
        close=101.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=101.0,
    )

    out = run_once(str(cfg), client=client, account=account, signal=signal, now_ms=2000)

    assert "维持" in out  # action label for naked_hold
    assert "市价买" in out  # overlay re-open (a long buy)
    assert "市价卖" not in out  # not a short
    assert client.calls == []


def test_maintain_naked_overlay_respects_debt_cap() -> None:
    state = se.BotState.fresh()
    state.strategy = StrategyState(state=NAKED_LONG, naked_entry=100.0)
    snapshot = AccountSnapshot(
        spot_btc=1.0,
        perp_long_qty=0.0,
        perp_short_qty=0.0,
        borrowed_usdc=70.0,
    )
    client = FakeClient()

    audit = se._maintain_naked_overlay(
        state,
        snapshot,
        _live_cfg(),
        client,
        StrategyParams(),
        live=True,
        price=100.0,
        account=FakeAccount(snapshot),
    )

    assert client.calls == []
    assert len(audit) == 1
    assert audit[0]["kwargs"]["note"] == "debt_cap"
    assert audit[0]["intent"] == "perp_long"
    assert audit[0]["debt_ratio"] > audit[0]["max_debt_ratio"]


def test_base_report_only_hedge_opens_short_without_perp_long_or_spot_buy(tmp_path) -> None:
    cfg = _base_config(tmp_path)
    signal = MarketSignal(
        bar_open_ms=1000,
        prev_close=101.0,
        close=99.0,
        prev_ema=100.0,
        ema=100.0,
        last_price=99.0,
    )

    out = run_once(
        str(cfg),
        client=FakeClient(),
        account=FakeAccount(AccountSnapshot(spot_btc=1.0)),
        signal=signal,
        now_ms=2000,
    )

    assert "市价卖" in out
    assert "市价平" not in out
    assert "现货买" not in out
    assert "永续多" not in out


def test_production_unhedge_fails_closed_on_missing_live_long(tmp_path) -> None:
    cfg = _production_config(tmp_path)
    client = FakeClient()
    signal = MarketSignal(1000, 101.0, 101.0, 100.0, 100.0, 101.0)

    try:
        run_once(
            str(cfg),
            execute=True,
            client=client,
            account=FakeAccount(AccountSnapshot(
                spot_btc=1.0,
                perp_long_qty=0.0,
                account_mode="unified",
            )),
            signal=signal,
            now_ms=2000,
        )
    except RuntimeError as exc:
        assert "unhedge_naked_but_no_long" in str(exc)
    else:
        raise AssertionError("expected production invariant failure")

    assert client.calls == []
    assert not (tmp_path / "state.json").exists()


def test_production_fails_closed_when_account_mode_is_not_unified(tmp_path) -> None:
    cfg = _production_config(tmp_path)
    signal = MarketSignal(1000, 101.0, 101.0, 100.0, 100.0, 101.0)

    try:
        run_once(
            str(cfg),
            execute=True,
            client=FakeClient(),
            account=FakeAccount(AccountSnapshot(
                spot_btc=1.0,
                perp_long_qty=1.0,
                perp_long_entry=100.0,
                account_mode="portfolio_margin",
            )),
            signal=signal,
            now_ms=2000,
        )
    except RuntimeError as exc:
        assert "account_mode_not_unified:portfolio_margin" in str(exc)
    else:
        raise AssertionError("expected production account-mode failure")


def test_production_unhedge_retries_partial_short_and_commits_only_after_truth_matches(monkeypatch, tmp_path) -> None:
    cfg = _production_config(tmp_path)
    monkeypatch.setattr(se.time, "sleep", lambda _seconds: None)
    account = MutableAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=95.0))
    client = MutableClient(account, fill_fractions=[0.5, 1.0])
    signal = MarketSignal(1000, 101.0, 99.0, 100.0, 100.0, 99.0)

    run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)

    opens = [kwargs for name, kwargs in client.calls if name == "market_open"]
    assert [kwargs["sz"] for kwargs in opens] == [1.0, 0.5]
    saved = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert saved["strategy"]["state"] == "HEDGED"
    assert saved["strategy"]["hedge_entry"] == 100.0
    assert saved["schema_version"] == 2
    assert "ledger" not in saved


def test_production_unhedge_does_not_commit_when_exchange_truth_never_reaches_target(monkeypatch, tmp_path) -> None:
    cfg = _production_config(tmp_path)
    monkeypatch.setattr(se.time, "sleep", lambda _seconds: None)
    client = FakeClient()  # response says filled, but account truth never changes.
    signal = MarketSignal(1000, 101.0, 99.0, 100.0, 100.0, 99.0)

    try:
        run_once(
            str(cfg),
            execute=True,
            client=client,
            account=FakeAccount(AccountSnapshot(
                spot_btc=1.0,
                perp_long_qty=1.0,
                perp_long_entry=95.0,
                account_mode="unified",
            )),
            signal=signal,
            now_ms=2000,
        )
    except RuntimeError as exc:
        assert "post_transition" in str(exc)
        assert "state_hedged_but_no_short" in str(exc)
    else:
        raise AssertionError("expected post-trade truth confirmation failure")

    assert len([1 for name, _ in client.calls if name == "market_open"]) == 1
    assert not (tmp_path / "state.json").exists()


def test_production_unhedge_saves_weighted_close_short_fill_as_naked_entry(monkeypatch, tmp_path) -> None:
    cfg = _production_config(tmp_path)
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({
        "strategy": {"state": "HEDGED", "naked_entry": 110.0, "hedge_entry": 100.0, "hedge_low": 90.0},
        "last_bar_ms": 0,
    }), encoding="utf-8")
    monkeypatch.setattr(se.time, "sleep", lambda _seconds: None)
    account = MutableAccount(AccountSnapshot(
        spot_btc=1.0,
        perp_short_qty=1.0,
        perp_short_entry=100.0,
    ))
    client = MutableClient(
        account,
        open_prices=[93.0],
        close_fill_fractions=[0.4, 1.0],
        close_prices=[90.0, 92.0],
    )
    signal = MarketSignal(1000, 97.0, 95.0, 100.0, 100.0, 91.0)

    run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)

    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["strategy"]["state"] == "NAKED_LONG"
    assert abs(saved["strategy"]["naked_entry"] - 91.2) < 1e-12
    assert saved["protection_status"] == "protected"
    assert saved["protection_error"] == ""
    assert len(account.snap.long_stops) == 1
    closes = [kwargs["sz"] for name, kwargs in client.calls if name == "market_close"]
    assert closes == [1.0, 0.6]


def test_production_unhedge_missing_avg_price_keeps_old_fsm(monkeypatch, tmp_path) -> None:
    cfg = _production_config(tmp_path)
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({
        "strategy": {"state": "HEDGED", "naked_entry": 110.0, "hedge_entry": 100.0, "hedge_low": 90.0},
        "last_bar_ms": 0,
    }), encoding="utf-8")
    before = state_path.read_text(encoding="utf-8")
    monkeypatch.setattr(se.time, "sleep", lambda _seconds: None)
    account = MutableAccount(AccountSnapshot(
        spot_btc=1.0,
        perp_short_qty=1.0,
        perp_short_entry=100.0,
    ))
    client = MutableClient(account, open_prices=[93.0], close_prices=[None])
    signal = MarketSignal(1000, 97.0, 95.0, 100.0, 100.0, 91.0)

    try:
        run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)
    except RuntimeError as exc:
        assert "missing_valid_transition_fill_price:UNHEDGE" in str(exc)
    else:
        raise AssertionError("expected missing avgPrice failure")

    assert state_path.read_text(encoding="utf-8") == before


def test_production_hedge_missing_confirmed_short_entry_does_not_create_fsm(monkeypatch, tmp_path) -> None:
    cfg = _production_config(tmp_path)
    monkeypatch.setattr(se.time, "sleep", lambda _seconds: None)
    account = MutableAccount(AccountSnapshot(spot_btc=1.0, perp_long_qty=1.0, perp_long_entry=95.0))
    client = MutableClient(account, open_prices=[None])
    signal = MarketSignal(1000, 101.0, 99.0, 100.0, 100.0, 99.0)

    try:
        run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)
    except RuntimeError as exc:
        assert "missing_valid_transition_fill_price:HEDGE" in str(exc)
    else:
        raise AssertionError("expected missing confirmed short entry failure")

    assert not (tmp_path / "state.json").exists()


def test_production_split_saves_confirmed_short_entry(monkeypatch, tmp_path) -> None:
    cfg = _production_config(tmp_path)
    _seed_naked_state(cfg, long_stop_trigger=95.0)
    monkeypatch.setattr(se.time, "sleep", lambda _seconds: None)
    account = MutableAccount(
        AccountSnapshot(spot_btc=1.0, perp_long_qty=0.0),
        order_status={"status": "filled"},
    )
    client = MutableClient(account, open_prices=[94.25])
    signal = MarketSignal(1000, 100.0, 99.0, 100.0, 100.0, 94.0)

    run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)

    saved = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert saved["strategy"]["state"] == "HEDGED"
    assert saved["strategy"]["hedge_entry"] == 94.25
    assert saved["strategy"]["hedge_low"] == 94.25


def test_production_split_buys_ubtc_before_sizing_short(monkeypatch, tmp_path) -> None:
    cfg = _production_config(tmp_path)
    _seed_naked_state(cfg, long_stop_trigger=95.0)
    monkeypatch.setattr(se.time, "sleep", lambda _seconds: None)
    account = MutableAccount(
        AccountSnapshot(
            spot_btc=1.0,
            spot_usdc_free=100.0,
            spot_usdc_available_after_maintenance=100.0,
            perp_long_qty=0.0,
        ),
        order_status={"status": "filled"},
    )
    client = MutableClient(account, open_prices=[94.25])
    signal = MarketSignal(1000, 100.0, 99.0, 100.0, 100.0, 94.0)

    run_once(str(cfg), execute=True, client=client, account=account, signal=signal, now_ms=2000)

    methods = [name for name, _ in client.calls]
    assert methods.index("spot_market_buy") < methods.index("market_open")
    short_call = next(kwargs for name, kwargs in client.calls if name == "market_open")
    assert short_call["is_buy"] is False
    assert short_call["sz"] == account.snap.spot_btc
    assert short_call["sz"] > 1.0


def test_production_unprotected_long_persists_error_and_skips_heartbeat(monkeypatch, tmp_path) -> None:
    cfg = _production_config(tmp_path)
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps({
        "strategy": {"state": "NAKED_LONG", "naked_entry": 100.0,
                     "hedge_entry": 0.0, "hedge_low": 0.0},
        "last_bar_ms": 1000,
    }), encoding="utf-8")
    monkeypatch.setattr(se.time, "sleep", lambda _seconds: None)
    signal = MarketSignal(1000, 101.0, 101.0, 100.0, 100.0, 101.0)
    account = FakeAccount(AccountSnapshot(
        spot_btc=1.0,
        perp_long_qty=1.0,
        perp_long_entry=100.0,
        account_mode="unified",
    ))

    try:
        run_once(
            str(cfg),
            execute=True,
            client=FakeClient(),
            account=account,
            signal=signal,
            now_ms=2000,
        )
    except RuntimeError as exc:
        assert "long_stop_protection_failed" in str(exc)
    else:
        raise AssertionError("expected protection verification failure")

    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["strategy"]["state"] == "NAKED_LONG"
    assert saved["protection_status"] == "error"
    assert "long_stop_protection_failed" in saved["protection_error"]
    assert not (tmp_path / "main_engine_heartbeat.json").exists()


def test_live_reconcile_opens_missing_long_above_old_point_zero_one_cap() -> None:
    state = se.BotState.fresh()
    state.strategy = StrategyState(state=NAKED_LONG, naked_entry=100.0)
    account = MutableAccount(AccountSnapshot(spot_btc=1.5))
    client = MutableClient(account, open_prices=[101.0])

    audit = se._maintain_naked_overlay(
        state,
        account.snap,
        _live_cfg(),
        client,
        StrategyParams(),
        live=True,
        price=100.0,
        account=account,
    )

    assert any(row.get("intent") == "perp_long" for row in audit)
    assert ("market_open", {"symbol": "BTC", "is_buy": True, "sz": 1.5}) in client.calls


def test_reconcile_requires_enabled_risk_gate_naked_state_and_no_short() -> None:
    state = se.BotState.fresh()
    state.strategy = StrategyState(state=NAKED_LONG, naked_entry=100.0)
    snapshot = AccountSnapshot(spot_btc=1.0)
    cfg = _live_cfg()
    cfg["risk"]["reconcile_overlay"] = False
    assert se._maintain_naked_overlay(
        state, snapshot, cfg, FakeClient(), StrategyParams(), live=False, price=100.0
    ) == []

    cfg["risk"]["reconcile_overlay"] = True
    state.strategy = StrategyState(state="HEDGED", hedge_entry=100.0, hedge_low=100.0)
    assert se._maintain_naked_overlay(
        state, snapshot, cfg, FakeClient(), StrategyParams(), live=False, price=100.0
    ) == []

    state.strategy = StrategyState(state=NAKED_LONG, naked_entry=100.0)
    with_short = replace(snapshot, perp_short_qty=1.0, perp_short_entry=100.0)
    assert se._maintain_naked_overlay(
        state, with_short, cfg, FakeClient(), StrategyParams(), live=False, price=100.0
    ) == []


def test_maintain_long_stop_audits_cancels_and_survives_cancel_failure() -> None:
    """intent is None 分支：撤单必须进审计流水，且单次撤单失败不得掀翻整拍。

    其它分支都是 try/except + 记账；这一分支曾经既不记账（直接 return []）也不兜异常，
    一次 cancel 抛错就会中止整个 tick。production_lock 下的真值重读仍然 fail-closed，
    所以兜住异常不会放松安全性。
    """
    class _Client:
        def __init__(self) -> None:
            self.calls: list[int] = []

        def cancel(self, symbol: str, oid: int) -> None:
            self.calls.append(int(oid))
            if int(oid) == 1002:
                raise RuntimeError("exchange rejected cancel")

    # naked_entry=0 -> long_stop_intent 返回 None（离开 NAKED_LONG 的保护单清理路径）
    state = se.BotState(strategy=StrategyState(state=NAKED_LONG, naked_entry=0.0))
    snapshot = AccountSnapshot(
        spot_btc=1.0,
        perp_long_qty=0.0,
        long_stops=({"oid": 1001, "trigger_px": 95.0, "sz": 1.0},
                    {"oid": 1002, "trigger_px": 95.0, "sz": 1.0}),
    )
    cfg = {"execution": {"perp_symbol": "BTC"}, "strategy": {"variant": "unhedge_2x"}}
    client = _Client()

    audit = se._maintain_long_stop(
        state, snapshot, cfg, client,
        StrategyParams(tp_pct=4.0, sl_pct=3.0, naked_stop_pct=5.0),
        live=True, price=100.0, account=None,
    )

    assert client.calls == [1001, 1002]
    assert len(audit) == 2
    assert audit[0].get("error") is None
    assert "exchange rejected cancel" in audit[1]["error"]
    assert state.long_stop_oid is None
    assert state.protection_status == "not_required"
