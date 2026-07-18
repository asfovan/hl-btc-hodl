"""Per-tick report_only / mainnet briefing render (Telegram-friendly card).

Pure functions, clean stdout (the songshu gateway forwards stdout verbatim to
Telegram; this repo holds no Telegram code). Layout mirrors the sister repo
`btc-hodl` `bot/reporting.py`: compact card, box-drawing separator, emoji info
blocks, `·`-packed multi-field lines, HKT (UTC+8) timestamp. hl-btc additions vs
btc-hodl: a 💰 NAV line (full USD account NAV + USDC share), since this bot runs on
a USDC/HL unified account. Positions and balances come only from exchange truth.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from strategy.models import HEDGED, LEGACY_NAKED_2X, NAKED_LONG, StrategyState

SEP = "────────────"


def _pct(x: Optional[float], signed: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x * 100:+.2f}%" if signed else f"{x * 100:.2f}%"


def _money(v: Optional[float], decimals: int = 0) -> str:
    if v is None:
        return "—"
    return f"${v:,.{decimals}f}"


def _money_signed(v: Optional[float], decimals: int = 2) -> str:
    """Signed amount: profit +$3.21, loss -$2.10, None -> —."""
    if v is None:
        return "—"
    sign = "+" if v >= 0 else "-"
    return f"{sign}${abs(v):,.{decimals}f}"


def _px(v: Optional[float]) -> str:
    """Bare entry price (no `$` after `@`); None/0 -> —."""
    if not v:
        return "—"
    return f"{v:,.0f}"


def _hkt_stamp(ms: int) -> str:
    """Bar-close ms -> `HH:MM m.d HKT` (Beijing time, UTC+8)."""
    try:
        dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
        hkt = dt.astimezone(timezone(timedelta(hours=8)))
        return f"{hkt:%H:%M} {hkt.month}.{hkt.day} HKT"
    except Exception:
        return str(ms)


def _gap_to(close: Optional[float], target: Optional[float]) -> str:
    """Signed deviation from current price to a target line (target/close - 1)."""
    if not close or not target or close <= 0:
        return "—"
    return _pct((target / close) - 1.0)


def _trigger_block(close: Optional[float], candidates) -> list:
    """⏭️ next-step trigger block: one line per trigger, nearest-to-current first.

    candidates: [(label, price), ...]; empty prices dropped. Each renders as
    `label price (gap%)`. First line carries ⏭️, the rest are indent-aligned.
    """
    valid = [(lab, px) for lab, px in candidates if px and px > 0] if (close and close > 0) else []
    valid.sort(key=lambda lp: abs(lp[1] / close - 1.0))
    items = [f"{lab} {_money(px, 0)} ({_gap_to(close, px)})" for lab, px in valid] or ["—"]
    return [f"      ⏭️ {items[0]}"] + [f"         {it}" for it in items[1:]]


# action_note (engine decision/event reason) -> compact Chinese header label.
_ACTION_ZH = {
    "no_new_bar": "维持",
    "naked_hold": "维持",
    "hedged_hold": "维持",
    "not_ready": "数据未就绪",
    "manual_close_reconcile": "手动平仓对账",
    "gap_frozen": "GAP冻结",
    "gap_auto_recovered": "GAP自愈",
    "cross_dn": "下穿EMA开空对冲",
    "naked_stop": "续跌开空对冲",
    "hedge_tp": "TP 平空买回",
    "hedge_sl": "SL 平空买回",
}


def _action_label(note: Optional[str]) -> str:
    if not note:
        return "维持"
    key = note.split(":")[-1]  # "HEDGE:cross_dn" -> "cross_dn"
    return _ACTION_ZH.get(key, _ACTION_ZH.get(note, note))


def _btc(sz: float) -> str:
    """Trim trailing zeros: 1.0 -> 1BTC, 0.006720 -> 0.00672BTC."""
    return f"{float(sz):.6f}".rstrip("0").rstrip(".") + "BTC"


def _audit_line(a: Any) -> str:
    """One order-audit entry as a compact Chinese line: `市价卖 0.00672BTC`.

    Falls back to the raw route dict for an unexpected shape so nothing is silently
    dropped (reconcile / watcher consumers can still read the exact intent)."""
    if not isinstance(a, dict):
        return str(a)
    kw = a.get("kwargs") or {}
    is_buy = kw.get("is_buy")
    verb = {
        "market_open": "市价买" if is_buy else "市价卖",
        "market_close": "市价平",
        "spot_market_buy": "现货买",
        "place_trigger": "挂触发单买" if is_buy else "挂触发单卖",
        "cancel": "撤单",
        "local_ack": "本地确认",
    }.get(a.get("method", ""))
    if verb is None:
        return str(a)  # unexpected shape -> raw, nothing lost
    parts = [verb]
    sz = next((kw[k] for k in ("sz", "qty_btc_est", "qty") if kw.get(k) is not None), None)
    if sz is not None:
        parts.append(_btc(sz))
    trig = kw.get("trigger_px") or kw.get("triggerPx")
    if trig:
        parts.append(f"@{_px(trig)}")
    oid = a.get("ordId") or a.get("oid") or kw.get("oid")
    if oid:
        parts.append(f"oid={oid}")
    if a.get("method") == "local_ack" and kw.get("note"):
        parts.append(str(kw["note"]))
    if a.get("skipped"):
        parts.append(f"跳过({a['skipped']})")
    return " ".join(parts)


def render(snap: dict[str, Any]) -> str:
    """Render the per-tick status card from a flat snapshot dict (see state_engine)."""
    state = snap["state"]
    last = snap.get("last")
    ema = snap.get("ema")
    spot_btc = snap.get("spot_btc") or 0.0
    nav = snap.get("nav_usd")
    usdc = snap.get("equity_usd")  # USDC-side equity (perp accountValue + free USDC)
    nss = snap.get("naked_stop_frac") or 0.0
    tpf = snap.get("tp_frac") or 0.0
    slf = snap.get("sl_frac") or 0.0
    stamp = _hkt_stamp(snap.get("bar_open_ms") or 0)
    paper = " · 📝纸面" if snap.get("mode") != "mainnet" else ""

    ema_gap = (last / ema - 1.0) if (last and ema) else None
    mkt = spot_btc * last if last else None
    usdc_share = (usdc / nav) if (usdc is not None and nav) else None

    L = [
        f"₿ HL-Hodl {stamp} · {_action_label(snap.get('action_note'))}{paper}",
        SEP,
        f"🎯 持仓 {spot_btc:.8f} BTC ·市值 {_money(mkt, 0)}",
        f"💰 NAV {_money(nav, 0)} ·USDC {_money(usdc, 0)} ({_pct(usdc_share, signed=False)})",
        f"🚦 {_money(last, 0)} ·EMA21 {_money(ema, 0)} ·乖离 {_pct(ema_gap)}",
    ]

    for w in snap.get("warnings") or []:
        L.append(f"⚠️ {w}")

    if state == HEDGED:
        # Active perp short hedge. uPnL = exchange-real snapshot.perp_upl (the only
        # open perp leg in HEDGED), ROE = upl / (qty * price).
        se = snap.get("perp_short_entry") or snap.get("hedge_entry") or 0.0
        sq = snap.get("perp_short_qty") or 0.0
        s_upl = snap.get("perp_upl")
        s_roe = (s_upl / (sq * last)) if (s_upl is not None and sq and last) else None
        L.append(f"🔴 永续空 HEDGED @{_px(se)} {_money_signed(s_upl)} {_pct(s_roe)}")
        he = snap.get("hedge_entry") or 0.0
        hl = snap.get("hedge_low") or 0.0
        # TP/SL lines mirror state_machine.decide: tp = hedge_entry*(1-tp), sl = hedge_low*(1+sl).
        L.extend(_trigger_block(last, [
            (f"TP跌{tpf * 100:.0f}%平空", he * (1 - tpf) if he > 0 else None),
            (f"SL反弹{slf * 100:.0f}%平空", hl * (1 + slf) if hl > 0 else None),
        ]))
    else:  # NAKED_LONG
        ne = snap.get("naked_entry") or 0.0
        # Spot leg: no exchange uPnL -> computed (last - naked_entry) * stack.
        long_pnl = (last - ne) * spot_btc if (ne > 0 and last) else None
        long_roe = (last / ne - 1.0) if (ne > 0 and last) else None
        L.append(f"🟢 现货多 NAKED_LONG @{_px(ne)} {_money_signed(long_pnl)} {_pct(long_roe)}")
        # unhedge_2x fixed 1x perp long overlay -> exchange-real uPnL.
        lq = snap.get("perp_long_qty") or 0.0
        if lq > 0:
            le = snap.get("perp_long_entry") or 0.0
            p_upl = snap.get("perp_upl")
            p_roe = (p_upl / (lq * last)) if (p_upl is not None and lq and last) else None
            L.append(f"🟢 永续多 @{_px(le)} {_money_signed(p_upl)} {_pct(p_roe)}")
        # naked_stop continuation + EMA21 cross-down (only shown when price is still
        # above EMA21; a cross-down can't fire from below). Mirrors state_machine.decide.
        L.extend(_trigger_block(last, [
            ("下穿EMA21开空", ema if (ema and last and last > ema) else None),
            (f"续跌{nss * 100:.0f}%开空", ne * (1 - nss) if ne > 0 else None),
        ]))

    audits = snap.get("audits") or []
    if audits:
        L.append(f"✅ 本轮 {len(audits)} 笔指令:")
        for a in audits:
            L.append(f"      ↳ {_audit_line(a)}")

    return "\n".join(L)


def render_state(state: StrategyState) -> str:
    if state.state in (NAKED_LONG, LEGACY_NAKED_2X):
        return f"NAKED_LONG spot(+optional fixed long overlay) naked_entry={state.naked_entry:.2f}"
    if state.state == HEDGED:
        return f"HEDGED spot+short hedge_entry={state.hedge_entry:.2f} hedge_low={state.hedge_low:.2f}"
    return f"UNKNOWN {state.state}"
