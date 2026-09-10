"""Fast REST watcher for unhedge_2x naked_stop split completion (hl-btc-hodl).

The 15m state engine already owns the normal strategy transitions and, while
NAKED_LONG, maintains the reduce-only long-stop trigger on the extra 1x overlay
leg. It ALSO already contains the full split-completion logic (`run_once`
detects the fired stop and opens the short leg). This watcher is deliberately
narrow: it only shortens the detection latency. While the bot is NAKED_LONG with
a stored long-stop anchor, it polls the real HL perp position; the moment the
long leg is gone (stop fired intrabar), it delegates to the SAME `run_once`
path the 15m engine uses, so there is exactly one implementation of the
hedge/persist transition (zero semantic drift vs the main engine).

Design choices (vs the btc-hodl blueprint that re-implements the transition):
- We never re-derive the hedge here. Detection only -> delegate to `run_once`.
- Idle polls touch nothing: no orders, no fsm write, no nav snapshot. Only a
  genuine split delegates to the engine (which then writes state + one nav row).
- Same non-blocking state-engine flock as the 15m cron: a poll that collides
  with the main tick simply skips (never double-trades).
- Stop-fill attribution mirrors the engine: if the local long vanished, classify
  it from the stored stop order (still open/canceled/filled), not from a rebound
  price heuristic.

Run one live poll. It places orders only when the config target is ``mainnet``
and the CLI second gate is present; the committed ``none`` target skips:
    python -m bot.split_watcher --once --execute

Short fast-poll loop, suitable for a per-minute cron wrapper:
    python -m bot.split_watcher --loop --poll-seconds 5 --run-seconds 55 --quiet-idle --execute
"""
from __future__ import annotations

import argparse
import fcntl
import os
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Optional

from bot.config import load_config
from bot.execution_plan import VARIANT_UNHEDGE_2X, split_fired
from bot.market_data import load_market_signal
from bot.state_engine import _build_runtime, _long_stop_filled, _strategy_params, _variant, run_once
from bot.state_store import StateStore
from strategy.models import HEDGED, NAKED_LONG

DEFAULT_STATE_LOCK = "/tmp/hl-btc-hodl_state_engine.lock"


@contextmanager
def nonblocking_lock(path: str) -> Iterator[bool]:
    """Take the same short critical-section lock as the state engine.

    The watcher loops for many seconds, so it must NOT hold the lock while
    sleeping. It grabs the lock for one poll/action only. If the 15m engine is
    running, the watcher simply skips that poll.
    """
    if path != ":memory:":
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        if acquired:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _result(status: str, reason: str = "", **fields: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"status": status}
    if reason:
        out["reason"] = reason
    out.update(fields)
    return out


def watch_split_once(
    config: Dict[str, Any],
    client: Any,
    account: Any,
    info: Any,
    store: StateStore,
    *,
    live: bool,
    now_ms: Optional[int] = None,
    signal: Any = None,
) -> Dict[str, Any]:
    """One fast-poll attempt.

    Returns a small status dict. Only ``status == "completed"`` mutates state and
    places an order; that mutation is delegated to ``run_once`` (the same path the
    15m engine uses). All skip/wait/error paths leave local state untouched and
    place no orders / write no nav snapshot.
    """
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    strat = config.get("strategy", {}) or {}
    execution = config.get("execution", {}) or {}
    params = _strategy_params(config)

    if not live:
        return _result("skipped", "not_live")
    if _variant(config) != VARIANT_UNHEDGE_2X:
        return _result("skipped", "variant_not_unhedge_2x")
    if account is None:
        return _result("skipped", "missing_account")

    if not store.path.exists():
        return _result("skipped", "no_local_state")
    state = store.load()
    if state.strategy.state != NAKED_LONG:
        return _result("skipped", "not_naked_long", state=state.strategy.state)
    if not state.long_stop_oid or state.long_stop_qty <= 0.0:
        return _result("skipped", "no_long_stop_anchor")

    symbol = execution.get("perp_symbol", "BTC")
    snapshot = account.snapshot(symbol=symbol, spot_token="UBTC")
    tol_btc = 1e-8

    if (0 < snapshot.perp_long_qty < state.long_stop_qty - tol_btc or state.stop_exit):
        # Delegate partial-fill attribution/protection too. The production engine
        # still forbids SHORT until LONG=0 and every source is confirmed filled.
        report = run_once(store_config_path(config), execute=True, client=client,
                          account=account, signal=signal, now_ms=now_ms)
        if store.load().strategy.state != HEDGED:
            return _result('error', 'partial_stop_recovery_not_completed', report=report)
        return _result('completed', 'split_hedge_completed', trigger_px=state.long_stop_trigger,
                       proxy_px=state.last_price, report=report)

    if not split_fired(
        state.strategy,
        snapshot.perp_long_qty,
        long_stop_oid=state.long_stop_oid,
        long_stop_qty=state.long_stop_qty,
        tol_btc=tol_btc,
    ):
        return _result(
            "waiting",
            "long_leg_still_open",
            live_long_btc=snapshot.perp_long_qty,
            tol_btc=tol_btc,
            long_stop_oid=state.long_stop_oid,
        )

    trigger_px = state.long_stop_trigger or (
        state.strategy.naked_entry * (1.0 - params.naked_stop_frac)
        if state.strategy.naked_entry
        else 0.0
    )
    if not _long_stop_filled(state, snapshot, account):
        return _result(
            "skipped",
            "manual_close_or_stop_not_filled",
            long_stop_oid=state.long_stop_oid,
            trigger_px=trigger_px,
        )
    signal = signal if signal is not None else load_market_signal(
        info,
        symbol=execution.get("perp_symbol", strat.get("symbol", "BTC")),
        base_interval=strat.get("base", "15m"),
        ema_interval=strat.get("ema_timeframe", "1d"),
        now_ms=now_ms,
    )
    if signal.last_price <= 0:
        return _result("error", "invalid_proxy_price", last_price=signal.last_price)

    # Split confirmed: delegate the actual hedge/persist/nav transition to
    # the main engine. We pass the SAME injected runtime + signal so it reuses our
    # already-fetched snapshot path and there is one implementation of the split.
    report = run_once(
        config_path=store_config_path(config),
        execute=True,
        client=client,
        account=account,
        signal=signal,
        now_ms=now_ms,
    )
    final_state = store.load()
    final_snapshot = account.snapshot(symbol=symbol, spot_token="UBTC")
    tol = max(1e-5, final_snapshot.spot_btc * 0.002)
    if (
        final_state.strategy.state != HEDGED
        or final_snapshot.perp_long_qty > tol
        or abs(final_snapshot.perp_short_qty - final_snapshot.spot_btc) > tol
    ):
        return _result(
            "error",
            "split_delegate_not_committed",
            fsm_state=final_state.strategy.state,
            spot_btc=final_snapshot.spot_btc,
            perp_long_qty=final_snapshot.perp_long_qty,
            perp_short_qty=final_snapshot.perp_short_qty,
        )
    return _result(
        "completed",
        "split_hedge_completed",
        trigger_px=trigger_px,
        proxy_px=signal.last_price,
        report=report,
    )


def store_config_path(config: Dict[str, Any]) -> str:
    """Recover the config path used to build runtime (carried on the dict)."""
    return str(config.get("__config_path__", "configs/config.yaml"))


def format_result(res: Dict[str, Any]) -> str:
    status = res.get("status")
    reason = res.get("reason", "")
    if status == "completed":
        return (
            "✅ split watcher 已补空 "
            f"trigger={res.get('trigger_px'):.2f} proxy={res.get('proxy_px'):.2f}\n"
            f"{res.get('report', '')}"
        )
    if status == "error":
        return f"⛔ split watcher 错误:{reason} {res}"
    if status == "waiting":
        return (
            "split watcher 等待:多腿仍在 "
            f"live_long={res.get('live_long_btc'):.8f} BTC tol={res.get('tol_btc'):.8f}"
        )
    return f"split watcher 跳过:{reason or status}"


def _build_watcher_runtime(config_path: str):
    config = load_config(config_path)
    config["__config_path__"] = config_path
    execution = config.get("execution", {}) or {}
    live = str(execution.get("execution_target", "none")).lower() == "mainnet"
    client, account, info = _build_runtime(config, None, None)
    store_path = execution.get("state_path") or "data/fsm_state.json"
    return config, client, account, info, StateStore(store_path), live


def _build_watcher_runtime_with_retry(config_path: str, *, attempts: int = 3, backoff_seconds: float = 1.0):
    """Build live HL runtime with bounded retry for transient REST/TLS timeouts.

    Hyperliquid SDK fetches meta/spotMeta during Exchange construction. A single
    slow TLS/read there used to crash the cron before the watcher loop could
    catch errors. Keep this fail-open: retry briefly, then let caller skip the
    current minute without changing state or placing orders.
    """
    attempts = max(1, int(attempts))
    last_exc: Exception | None = None
    for idx in range(attempts):
        try:
            return _build_watcher_runtime(config_path), None
        except Exception as exc:  # noqa: BLE001 - startup must be fail-open for cron
            last_exc = exc
            if idx + 1 >= attempts:
                break
            time.sleep(max(0.0, float(backoff_seconds)) * (idx + 1))
    assert last_exc is not None
    return None, _result("error", f"runtime_init_failed_after_{attempts}_attempts: {type(last_exc).__name__}: {last_exc}")


def main() -> int:
    ap = argparse.ArgumentParser(description="hl-btc-hodl fast REST split watcher")
    ap.add_argument("--config", default="configs/config.yaml")
    ap.add_argument("--execute", action="store_true", help="第二实盘闸；缺省只跳过，不会下单")
    ap.add_argument("--once", action="store_true", help="只轮询一次(默认)")
    ap.add_argument("--loop", action="store_true", help="持续快轮询")
    ap.add_argument("--poll-seconds", type=float, default=5.0)
    ap.add_argument("--run-seconds", type=float, default=0.0, help="loop 模式运行时长;0=不限时")
    ap.add_argument(
        "--state-lock",
        default=os.environ.get("STATE_ENGINE_LOCK", DEFAULT_STATE_LOCK),
        help="与 state_engine 共用的短临界区 flock 文件",
    )
    ap.add_argument("--quiet-idle", action="store_true", help="waiting/skipped 不输出,只输出 completed/error")
    ap.add_argument(
        "--runtime-retries",
        type=int,
        default=int(os.environ.get("SPLIT_WATCHER_RUNTIME_RETRIES", "3")),
        help="HL runtime 初始化失败时的短重试次数;仍失败则返回非零",
    )
    ap.add_argument(
        "--runtime-backoff-seconds",
        type=float,
        default=float(os.environ.get("SPLIT_WATCHER_RUNTIME_BACKOFF_SECONDS", "1.0")),
        help="HL runtime 初始化重试递增退避基数秒数",
    )
    args = ap.parse_args()

    runtime, init_error = _build_watcher_runtime_with_retry(
        args.config,
        attempts=args.runtime_retries,
        backoff_seconds=args.runtime_backoff_seconds,
    )
    if runtime is None:
        assert init_error is not None
        print(format_result(init_error), flush=True)
        return 1
    config, client, account, info, store, target_live = runtime
    live = bool(args.execute) and bool(target_live)
    start = time.monotonic()
    had_error = False
    while True:
        with nonblocking_lock(args.state_lock) as locked:
            if not locked:
                res = _result("skipped", "state_engine_locked")
            else:
                try:
                    res = watch_split_once(config, client, account, info, store, live=live)
                except Exception as exc:  # noqa: BLE001 - keep loop alive, surface loudly
                    res = _result("error", f"{type(exc).__name__}: {exc}")
        if res["status"] == "error":
            had_error = True
        if not args.quiet_idle or res["status"] in ("completed", "error"):
            print(format_result(res), flush=True)
        if args.once or not args.loop:
            break
        if args.run_seconds > 0 and time.monotonic() - start >= args.run_seconds:
            break
        time.sleep(max(0.2, args.poll_seconds))
    return 1 if had_error else 0


if __name__ == "__main__":
    raise SystemExit(main())
