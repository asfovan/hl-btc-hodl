"""Read-only daily reconcile + coin-denominated status report (HL HODL idiom).

Mirrors the sibling btc-hodl `bot/reconcile.py` push pattern: a standalone,
READ-ONLY reconciler that aligns the local FSM anchors (data/fsm_state.json) with
Hyperliquid account truth (spot UBTC / perp positions / uPnL / equity /
liquidation price), folds in the NAV time-series tail, and renders a compact
plain-text card to stdout. The songshu no_agent cron forwards stdout verbatim to
Telegram once a day. **It never places orders and never mutates state** — it only
reads, exactly like the trading engine's report-only path.

Drift triage (the HL HODL analogue of btc-hodl's reconcile flags):
  - state desync : local FSM state vs the state implied by real positions.
  - perp drift   : base NAKED_LONG must have no perp; HEDGED must short spot 1:1.
  - unexpected short: a NAKED_LONG book that somehow holds a live perp short.
  - liq buffer   : current price distance to the perp liquidation price.
  - stop anchor  : whether the resting naked_stop trigger is still present.
A quiet, fully-reconciled book still emits a single "✅ reconciled" line, so the
daily cron is a positive heartbeat ("no news is good news" does NOT apply here —
this line is the once-a-day proof the bot is alive and consistent).

`python -m bot.daily_report [--config configs/config.yaml]`.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from bot.config import load_config
from bot.execution_plan import VARIANT_UNHEDGE_2X
from bot.market_data import load_market_signal
from bot.overlay_state import OverlayStateStore
from bot.state_engine import ROOT, _build_runtime, _f, _retry_call, _strategy_params, _variant
from bot.state_store import StateStore
from strategy.models import HEDGED, LEGACY_NAKED_2X, NAKED_LONG

_TOL_BTC = 1e-4  # spot/overlay reconcile tolerance (BTC); below this = noise.


def _liq_px(user_state: dict[str, Any], symbol: str = "BTC") -> float:
    """Read the perp liquidation price from raw HL user_state (read-only).

    The shared AccountSnapshot intentionally does not surface liq price (it is not
    needed on the trading path), so the report reads it straight from the raw
    assetPositions dict rather than widening the trading-path dataclass.
    """
    for ap in user_state.get("assetPositions", []) or []:
        pos = ap.get("position") or {}
        if str(pos.get("coin")) != str(symbol):
            continue
        if _f(pos.get("szi")) == 0.0:
            continue
        return _f(pos.get("liquidationPx"))
    return 0.0


def _nav_tail(path: str | Path, *, limit: int = 2) -> list[dict[str, Any]]:
    """Return up to the last `limit` NAV snapshot records (read-only, fail-open)."""
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError:
        return []
    return out[-limit:]


@dataclass
class DailyReport:
    has_local: bool
    state: str = ""
    apparent_state: str = ""
    state_match: bool = True
    # Coin-denominated reconcile (UBTC is the accumulation axis).
    real_spot_btc: float = 0.0
    # Historical unhedge_2x expectation; production base keeps this at zero.
    expected_long_btc: float = 0.0
    real_long_btc: float = 0.0
    long_diff: float = 0.0
    long_entry: float = 0.0
    real_short_btc: float = 0.0
    expected_short_btc: float = 0.0
    short_diff: float = 0.0
    perp_upl: float = 0.0
    # Risk + valuation.
    equity_usd: float = 0.0
    nav_usd: float = 0.0
    nav_prev: Optional[float] = None
    last_price: float = 0.0
    naked_entry: float = 0.0
    naked_stop_trigger: float = 0.0
    liq_px: float = 0.0
    liq_distance: Optional[float] = None  # direction-aware current price -> liq distance
    has_stop_anchor: bool = False
    updated_at: str = ""
    flags: list[str] = field(default_factory=list)
    overlay: Optional["OverlayDaily"] = None


@dataclass
class OverlayDaily:
    enabled: bool
    has_local: bool
    symbol: str = "ETH"
    state: str = ""
    anchor: float = 0.0
    entry_px: float = 0.0
    remaining: float = 0.0
    realized_usd: float = 0.0
    account_value: float = 0.0
    position_szi: float = 0.0
    open_order_count: int = 0
    sl_oid: int | None = None
    account_mode: str = ""
    usdc_available_after_maintenance: float = 0.0
    unified_account_ratio: float | None = None
    target_notional_usd: float = 0.0
    reserve_required_usd: float = 0.0
    reserve_shortfall_usd: float = 0.0
    flags: list[str] = field(default_factory=list)


def _overlay_cloid(row: dict[str, Any]) -> str:
    return str(row.get("cloid") or row.get("cloidHex") or row.get("clientOrderId") or row.get("clOrdId") or "")


def _is_overlay_order(row: dict[str, Any]) -> bool:
    cloid = _overlay_cloid(row).lower()
    # Current HODLETH plus the pre-migration HODLOV namespace.
    return cloid.startswith("0x484f444c455448") or cloid.startswith("0x484f444c4f56")


def _overlay_order_slot(row: dict[str, Any]) -> str:
    cloid = _overlay_cloid(row).lower()
    slots = {"65": "entry", "30": "tp1", "31": "tp2", "32": "tp3", "73": "sl"}
    for prefix in ("0x484f444c455448", "0x484f444c4f56"):
        if cloid.startswith(prefix):
            return slots.get(cloid[len(prefix):len(prefix) + 2], "")
    return ""


def _build_overlay_account(config: dict[str, Any]) -> Any | None:
    _client, account, _info = _build_runtime(config, None, None)
    return account


def _overlay_daily(config: dict[str, Any], *, overlay_account: Any = None,
                   symbol: str = "ETH", btc_snapshot: Any = None,
                   btc_price: float = 0.0) -> OverlayDaily | None:
    strategy = config.get("strategy") or {}
    if "overlay" not in strategy:
        return None
    overlay_cfg = strategy.get("overlay") or {}
    state_path = overlay_cfg.get("state_path") or str(ROOT / "data" / "eth_overlay_state.json")
    state_file = Path(state_path)
    enabled = bool(overlay_cfg.get("enable", False))

    local = OverlayStateStore(state_path).load()
    out = OverlayDaily(enabled=enabled, has_local=local is not None, symbol=symbol)
    if local is not None:
        out.state = local.leg.state.value
        out.anchor = local.leg.anchor
        out.entry_px = local.leg.entry_px
        out.remaining = local.leg.contracts_remaining
        out.realized_usd = local.realized_usd
        out.sl_oid = local.orders.sl_oid
    else:
        out.flags.append("ℹ️ no local overlay state")

    if overlay_account is None:
        try:
            overlay_account = _build_overlay_account(config)
        except Exception as exc:  # noqa: BLE001 - report fail-open
            out.flags.append(f"⚠️ overlay account read unavailable:{type(exc).__name__}: {exc}")
            return out
    if overlay_account is None:
        return out

    try:
        snap = _retry_call(
            lambda: overlay_account.snapshot(symbol=symbol, spot_token="UBTC"),
            attempts=3,
            backoff_seconds=0.5,
        )
        orders = _retry_call(
            lambda: [
                row for row in ((overlay_account.open_orders() if hasattr(overlay_account, "open_orders") else []) or [])
                if str(row.get("coin") or symbol) == symbol
            ],
            attempts=3,
            backoff_seconds=0.5,
        )
    except Exception as exc:  # noqa: BLE001 - report fail-open
        out.flags.append(f"⚠️ overlay account read failed:{type(exc).__name__}: {exc}")
        return out

    out.account_value = float(getattr(snap, "equity_usd", 0.0) or 0.0)
    out.position_szi = float(getattr(snap, "perp_long_qty", 0.0) or 0.0) - float(getattr(snap, "perp_short_qty", 0.0) or 0.0)
    owned_orders = [row for row in orders if _is_overlay_order(row)]
    unknown_orders = [row for row in orders if not _is_overlay_order(row)]
    slots = [_overlay_order_slot(row) for row in owned_orders]
    out.open_order_count = len(owned_orders)
    out.account_mode = str(getattr(snap, "account_mode", "") or "unknown")
    out.usdc_available_after_maintenance = float(
        getattr(snap, "spot_usdc_available_after_maintenance", 0.0) or 0.0
    )
    out.unified_account_ratio = getattr(snap, "unified_account_ratio", None)
    if btc_snapshot is not None and btc_price > 0.0:
        spot_btc = max(0.0, float(getattr(btc_snapshot, "spot_btc", 0.0) or 0.0))
        btc_inventory = spot_btc * btc_price
        mult = max(0.0, _f(overlay_cfg.get("mult"), 1.0))
        out.target_notional_usd = mult * btc_inventory
        btc_leverage = max(1.0, _f((config.get("execution") or {}).get("leverage"), 10.0))
        eth_leverage = max(1.0, _f(overlay_cfg.get("leverage"), 10.0))
        live_btc_long = max(0.0, float(getattr(btc_snapshot, "perp_long_qty", 0.0) or 0.0))
        long_tol = max(1e-5, spot_btc * 0.002)
        canonical_unhedge_long = bool(
            _variant(config) == VARIANT_UNHEDGE_2X
            and spot_btc > 0.0
            and abs(live_btc_long - spot_btc) <= long_tol
        )
        btc_short_reserve = 0.0 if canonical_unhedge_long else btc_inventory / btc_leverage
        out.reserve_required_usd = (
            btc_short_reserve
            + max(0.0, _f(overlay_cfg.get("min_operational_buffer_usd"), 10.0))
            + out.target_notional_usd / eth_leverage
        )
        out.reserve_shortfall_usd = max(
            0.0,
            out.reserve_required_usd - out.usdc_available_after_maintenance,
        )
    if out.position_szi < -_TOL_BTC:
        out.flags.append(f"🚨 overlay short position {out.position_szi:.8f} {symbol}")
    if out.state == "LONG" and not out.sl_oid:
        out.flags.append("⚠️ overlay LONG without SL anchor")
    if out.state == "FLAT":
        entry_count = slots.count("entry")
        non_entry_count = len([slot for slot in slots if slot != "entry"])
        if entry_count > 1:
            out.flags.append(f"⚠️ overlay FLAT has duplicate entries:{entry_count}")
        if non_entry_count > 0:
            out.flags.append(f"⚠️ overlay FLAT has exit orders:{non_entry_count}")
    elif out.state == "LONG" and "entry" in slots:
        out.flags.append("⚠️ overlay LONG still has entry order")
    if unknown_orders:
        out.flags.append(f"🚨 unknown/manual {symbol} orders:{len(unknown_orders)}")
    if out.reserve_shortfall_usd > 0.0:
        out.flags.append(f"⚠️ overlay USDC reserve shortfall ${out.reserve_shortfall_usd:.2f}")
    if not out.flags:
        out.flags.append("✅ overlay invariants ok")
    return out


def reconcile(config: dict[str, Any], *, client: Any = None, account: Any = None,
              overlay_account: Any = None,
              signal: Any = None, now_ms: int | None = None,
              liq_warn_pct: float = 0.20) -> DailyReport:
    """Build the read-only reconcile report. Same bootstrap as the engine."""
    execution = config.get("execution", {}) or {}
    params = _strategy_params(config)
    variant = _variant(config)
    symbol = execution.get("perp_symbol", "BTC")

    client, account, info = _build_runtime(config, client, account)
    if signal is None:
        strat = config.get("strategy", {}) or {}
        signal = _retry_call(
            lambda: load_market_signal(
                info,
                symbol=symbol,
                base_interval=strat.get("base", "15m"),
                ema_interval=strat.get("ema_timeframe", "1d"),
                now_ms=now_ms,
            ),
            attempts=3,
            backoff_seconds=1.0,
        )
    snapshot = _retry_call(
        lambda: account.snapshot(symbol=symbol, spot_token="UBTC"),
        attempts=3,
        backoff_seconds=0.5,
    )
    user_state = _retry_call(account.user_state, attempts=3, backoff_seconds=0.5)
    liq_px = _liq_px(user_state, symbol)
    last_price = signal.last_price

    store_path = execution.get("state_path") or str(ROOT / "data" / "fsm_state.json")
    nav_path = execution.get("nav_store") or str(Path(store_path).parent / "nav_snapshots.jsonl")

    ubtc_value = snapshot.spot_btc * last_price
    nav_usd = snapshot.equity_usd + ubtc_value
    nav_records = _nav_tail(nav_path, limit=2)
    nav_prev = _f(nav_records[0].get("nav")) if len(nav_records) >= 2 else None

    if not Path(store_path).exists():
        return DailyReport(
            has_local=False,
            real_spot_btc=snapshot.spot_btc, real_long_btc=snapshot.perp_long_qty,
            real_short_btc=snapshot.perp_short_qty, perp_upl=snapshot.perp_upl,
            equity_usd=snapshot.equity_usd, nav_usd=nav_usd, nav_prev=nav_prev,
            last_price=last_price, liq_px=liq_px,
            flags=["ℹ️ no local FSM state (engine not cold-started yet) — nothing to reconcile"],
            overlay=_overlay_daily(
                config,
                overlay_account=overlay_account or account,
                symbol=str(((config.get("strategy") or {}).get("overlay") or {}).get("symbol") or "ETH"),
                btc_snapshot=snapshot,
                btc_price=last_price,
            ),
        )

    state = StateStore(store_path).load()
    st = state.strategy.state
    is_naked = st in (NAKED_LONG, LEGACY_NAKED_2X)
    apparent = HEDGED if snapshot.perp_short_qty > _TOL_BTC else NAKED_LONG
    expected_long = snapshot.spot_btc if is_naked and variant == VARIANT_UNHEDGE_2X else 0.0
    expected_short = snapshot.spot_btc if st == HEDGED else 0.0
    stop_trigger = state.long_stop_trigger or (
        state.strategy.naked_entry * (1.0 - params.naked_stop_frac)
        if state.strategy.naked_entry else 0.0
    )
    if liq_px > 0 and last_price > 0 and snapshot.perp_long_qty > _TOL_BTC:
        liq_distance = 1.0 - liq_px / last_price
    elif liq_px > 0 and last_price > 0 and snapshot.perp_short_qty > _TOL_BTC:
        liq_distance = liq_px / last_price - 1.0
    else:
        liq_distance = None

    r = DailyReport(
        has_local=True,
        state=st,
        apparent_state=apparent,
        state_match=(apparent == st if not is_naked else apparent == NAKED_LONG),
        real_spot_btc=snapshot.spot_btc,
        expected_long_btc=expected_long,
        real_long_btc=snapshot.perp_long_qty,
        long_diff=expected_long - snapshot.perp_long_qty,
        long_entry=snapshot.perp_long_entry,
        real_short_btc=snapshot.perp_short_qty,
        expected_short_btc=expected_short,
        short_diff=expected_short - snapshot.perp_short_qty,
        perp_upl=snapshot.perp_upl,
        equity_usd=snapshot.equity_usd,
        nav_usd=nav_usd,
        nav_prev=nav_prev,
        last_price=last_price,
        naked_entry=state.strategy.naked_entry,
        naked_stop_trigger=stop_trigger,
        liq_px=liq_px,
        liq_distance=liq_distance,
        has_stop_anchor=bool(state.long_stop_oid),
        updated_at=state.updated_at,
        overlay=_overlay_daily(
            config,
            overlay_account=overlay_account or account,
            symbol=str(((config.get("strategy") or {}).get("overlay") or {}).get("symbol") or "ETH"),
            btc_snapshot=snapshot,
            btc_price=last_price,
        ),
    )

    # --- drift triage ---
    if str(snapshot.account_mode or "") != "unified":
        r.flags.append(f"🚨 account mode is not unified:{snapshot.account_mode or 'unknown'}")
    if state.protection_status == "error":
        r.flags.append(f"🚨 base long protection error:{state.protection_error or 'unknown'}")
    if not r.state_match:
        r.flags.append(f"🚨 state desync: local FSM={st} but real positions imply {apparent} "
                       "(missed fill / missed tick / manual intervention?)")
    if is_naked and variant == VARIANT_UNHEDGE_2X and abs(r.long_diff) > _TOL_BTC:
        r.flags.append(f"⚠️ perp long drift: expected 1x long {r.expected_long_btc:.6f} vs real "
                       f"{r.real_long_btc:.6f} BTC (diff {r.long_diff:+.6f})")
    if is_naked and variant != VARIANT_UNHEDGE_2X and r.real_long_btc > _TOL_BTC:
        r.flags.append(f"🚨 unexpected perp long {r.real_long_btc:.6f} BTC on base NAKED_LONG")
    if is_naked and r.real_short_btc > _TOL_BTC:
        r.flags.append(f"🚨 unexpected perp short {r.real_short_btc:.6f} BTC on a NAKED_LONG book")
    if st == HEDGED and r.real_long_btc > _TOL_BTC:
        r.flags.append(f"🚨 unexpected perp long {r.real_long_btc:.6f} BTC on a HEDGED book")
    if st == HEDGED and abs(r.short_diff) > _TOL_BTC:
        r.flags.append(f"🚨 hedge drift: expected short {r.expected_short_btc:.6f} vs real "
                       f"{r.real_short_btc:.6f} BTC (diff {r.short_diff:+.6f})")
    if r.liq_distance is not None and 0 <= r.liq_distance <= liq_warn_pct:
        r.flags.append(f"🚨 liq buffer thin: price {r.liq_distance*100:.1f}% above liq {r.liq_px:.1f}")
    if (is_naked and variant == VARIANT_UNHEDGE_2X
            and r.real_long_btc > _TOL_BTC and not r.has_stop_anchor):
        r.flags.append("⚠️ no resting naked_stop anchor for the live long (requires verified anchors/truth; manual reconciliation may be needed)")
    if is_naked and variant == VARIANT_UNHEDGE_2X and r.real_long_btc > _TOL_BTC:
        stops = list(snapshot.long_stops)
        if len(stops) != 1:
            r.flags.append(f"🚨 live long must have exactly one reduce-only SL:{len(stops)}")
        else:
            stop = stops[0]
            live_oid = int(stop.get("oid") or 0)
            live_qty = _f(stop.get("sz"))
            live_trigger = _f(stop.get("trigger_px"))
            qty_tol = 1e-9
            trigger_tol = 0.
            from bot.live_safety import size_decimals, stop_price
            try:
                stop_trigger = stop_price(state.strategy.naked_entry, params.naked_stop_frac, size_decimals(info))
            except Exception as exc:
                r.flags.append(f'🚨 stop anchor/rules unavailable:{exc}')
                stop_trigger = 0.
            if not (stop.get('market') is True and stop.get('reduce_only') is True and stop.get('is_buy') is False):
                r.flags.append('🚨 LONG protection is not a confirmed reduce-only stop-market')
            if not state.long_stop_oid or live_oid != int(state.long_stop_oid):
                r.flags.append(
                    f"🚨 long SL oid mismatch:local={state.long_stop_oid or 0}/live={live_oid}"
                )
            if abs(live_qty - r.real_long_btc) > qty_tol:
                r.flags.append(
                    f"🚨 long SL qty mismatch:position={r.real_long_btc:.8f}/stop={live_qty:.8f}"
                )
            if stop_trigger <= 0.0 or abs(live_trigger - stop_trigger) > trigger_tol:
                r.flags.append(
                    f"🚨 long SL trigger mismatch:expected={stop_trigger:.2f}/live={live_trigger:.2f}"
                )
    elif snapshot.long_stops:
        r.flags.append(f"🚨 unexpected BTC long SL orders:{len(snapshot.long_stops)}")
    if state.pending_transition or state.pending_stop or state.stop_exit:
        r.flags.append('🚨 unresolved execution/stop journal; reconciliation required')
    if not r.flags:
        r.flags.append("✅ reconciled (state / real spot / perp / liq buffer all consistent)")
    return r


def _pct(x: Optional[float], signed: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x*100:+.2f}%" if signed else f"{x*100:.2f}%"


def _money(v: Optional[float], decimals: int = 2) -> str:
    if v is None:
        return "—"
    return f"${v:,.{decimals}f}"


def _money_signed(v: Optional[float], decimals: int = 2) -> str:
    if v is None:
        return "—"
    sign = "+" if v >= 0 else "-"
    return f"{sign}${abs(v):,.{decimals}f}"


def _hkt(iso: str) -> str:
    """Render an ISO-8601 UTC timestamp as `HH:MM m.d HKT` (UTC+8)."""
    if not iso:
        return "—"
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        hkt = dt.astimezone(timezone(timedelta(hours=8)))
        return f"{hkt:%H:%M} {hkt.month}.{hkt.day} HKT"
    except ValueError:
        return iso


def render_daily(r: DailyReport) -> str:
    L = ["== hl-btc-hodl daily reconcile =="]
    if not r.has_local:
        L.append(r.flags[0])
        L.append(f"real spot {r.real_spot_btc:.8f} UBTC · perp_long {r.real_long_btc:.8f} · "
                 f"NAV {_money(r.nav_usd, 0)} @ {_money(r.last_price, 0)}")
        if r.overlay is not None:
            ov = r.overlay
            L.append(f"overlay({'on' if ov.enabled else 'off'}): {ov.state or 'no local state'} · "
                     f"szi {ov.position_szi:+.8f} {ov.symbol} · open_orders {ov.open_order_count}")
            for flag in ov.flags:
                L.append(f"  {flag}")
        return "\n".join(L)

    L.append(f"FSM: {r.state}  | implied: {r.apparent_state}  "
             f"{'✅ match' if r.state_match else '🚨 mismatch'}  ({_hkt(r.updated_at)})")
    L.append(f"spot UBTC (exchange): {r.real_spot_btc:.8f}")
    if r.expected_long_btc > 0 or r.real_long_btc > 0:
        L.append(f"1x perp long: expected {r.expected_long_btc:.6f} / real {r.real_long_btc:.6f} BTC  "
                 f"(diff {r.long_diff:+.6f})")
        L.append(f"  entry {_money(r.long_entry, 0)} · uPnL {_money_signed(r.perp_upl)} · "
                 f"liq {_money(r.liq_px, 0)} · price→liq {_pct(r.liq_distance)}")
    if r.expected_short_btc > 0 or r.real_short_btc > 0:
        L.append(f"perp short: expected {r.expected_short_btc:.6f} / real {r.real_short_btc:.6f} BTC  "
                 f"(diff {r.short_diff:+.6f})")
    # naked_stop continuation trigger + current EMA-relative context.
    if r.naked_entry > 0:
        gap = (r.naked_stop_trigger / r.last_price - 1.0) if (r.naked_stop_trigger and r.last_price) else None
        L.append(f"naked_entry {_money(r.naked_entry, 0)} · naked_stop trig {_money(r.naked_stop_trigger, 0)} "
                 f"({_pct(gap)}) · anchor {'on' if r.has_stop_anchor else 'off'}")
    # NAV line with day-over-day delta when a prior snapshot exists.
    nav_delta = (r.nav_usd - r.nav_prev) if r.nav_prev is not None else None
    L.append(f"NAV {_money(r.nav_usd)}  (equity {_money(r.equity_usd)} + UBTC mkt)"
             + (f"  Δ {_money_signed(nav_delta)}" if nav_delta is not None else ""))
    L.append(f"price {_money(r.last_price, 0)}")
    if r.overlay is not None:
        ov = r.overlay
        enabled = "on" if ov.enabled else "off"
        if ov.has_local:
            L.append(f"overlay({enabled}): {ov.state} · anchor {_money(ov.anchor, 0)} · "
                     f"entry {_money(ov.entry_px, 0)} · remain {ov.remaining:.8f} {ov.symbol} · "
                     f"realized {_money_signed(ov.realized_usd)}")
        else:
            L.append(f"overlay({enabled}): no local state")
        if ov.account_value or ov.position_szi or ov.open_order_count:
            L.append(f"  acct {_money(ov.account_value)} · szi {ov.position_szi:+.8f} {ov.symbol} · "
                     f"open_orders {ov.open_order_count} · sl_anchor {ov.sl_oid or 'off'}")
        L.append(
            f"  mode {ov.account_mode or 'unknown'} · ratio {_pct(ov.unified_account_ratio, signed=False)} · "
            f"USDC after-maint {_money(ov.usdc_available_after_maintenance)}"
        )
        L.append(
            f"  target {_money(ov.target_notional_usd)} · "
            f"reserve {_money(ov.reserve_required_usd)} · shortfall {_money(ov.reserve_shortfall_usd)}"
        )
        for flag in ov.flags:
            L.append(f"  {flag}")
    L.append("")
    L.append("reconcile:")
    for f in r.flags:
        L.append(f"  {f}")
    return "\n".join(L)


def main() -> int:
    ap = argparse.ArgumentParser(description="hl-btc-hodl daily reconcile + report (read-only)")
    ap.add_argument("--config", default=str(ROOT / "configs" / "config.yaml"))
    args = ap.parse_args()
    config = load_config(args.config)
    report = reconcile(config)
    print(render_daily(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
