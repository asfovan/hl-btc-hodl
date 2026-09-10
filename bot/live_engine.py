"""Production orchestration: durable transitions and independent protection recovery."""
from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime, timezone

from bot import reporting
from bot.cashflow import sync_spot_cashflows
from bot.gap_recovery import assess_hold_history, backup_state_file, operational_truth_error
from bot.live_safety import TOL, truth, order_gate, maintain_stop, status_detail, floor_size, size_decimals
from bot.main_heartbeat import MainEngineHeartbeat, MainEngineHeartbeatStore
from bot.market_data import load_market_signals
from bot.state_store import StateStore, NavSnapshotStore
from bot.transition_journal import begin, advance, transition_anchor
from exchange.hl_account import finite
from strategy.models import HOLD, HEDGE
from strategy.state_machine import decide, apply_fill, update_hedge_low


def observe_stop(state, snapshot, account, store, now_ms):
    """Partial SL never reopens LONG. Retain every source across replacements."""
    pending = state.pending_transition
    if pending and not (pending['stage'] == 3 and pending.get('effective_ms')
                        and pending['target'] == 'NAKED_LONG'):
        return False
    decreased = state.long_stop_qty > 0 and snapshot.perp_long_qty < state.long_stop_qty - TOL
    if not decreased and not state.stop_exit:
        return False
    if state.stop_exit is None:
        if not state.long_stop_oid:
            raise RuntimeError('position decreased without stop provenance')
        state.stop_exit = dict(expected_qty=state.long_stop_qty, oids=[state.long_stop_oid],
                               created_ms=state.effective_ms or max(0, now_ms - 3 * 86400000), fills={})
    exit_ = state.stop_exit
    if decreased and state.long_stop_oid not in exit_['oids']:
        exit_['oids'].append(state.long_stop_oid)
    store.save(state)
    statuses = []
    for oid in exit_['oids']:
        terminal, detail = status_detail(account.order_status(oid))
        if detail and (detail.get('coin') != 'BTC' or detail.get('side') != 'A'):
            raise RuntimeError('stop exit identity mismatch')
        statuses.append(terminal)
        for fill in account.fills_for_order(oid, exit_['created_ms'], now_ms):
            if fill['side'] != 'A':
                raise RuntimeError('wrong stop fill side')
            exit_['fills'][fill['key']] = fill
    store.save(state)
    total = sum(f['sz'] for f in exit_['fills'].values())
    if not total or abs(total + snapshot.perp_long_qty - exit_['expected_qty']) > TOL:
        raise RuntimeError('stop fill archive incomplete; preserve sources and protect remainder')
    if snapshot.perp_long_qty > 0:
        raise RuntimeError('partial stop exit; residual protection only, no LONG refill')
    if any(status != 'filled' for status in statuses):
        raise RuntimeError('stop not confirmed filled; manual reconcile required before SHORT')
    if pending:
        # The entry had already been position-confirmed and its anchor committed,
        # but its newly placed SL filled before protection verification completed.
        state.last_transition = pending
        state.pending_transition = None
        store.save(state)
    return True


def _canonical(state, snapshot, decimals):
    finite(snapshot.spot_btc, 'spot UBTC', positive=True)
    target = floor_size(snapshot.spot_btc, decimals)
    long, short = snapshot.perp_long_qty, snapshot.perp_short_qty
    if state.strategy.state == 'HEDGED':
        finite(state.strategy.hedge_entry, 'hedge_entry', positive=True)
        finite(state.strategy.hedge_low, 'hedge_low', positive=True)
        good = long == 0 and short > 0 and abs(short - target) <= TOL
    else:
        finite(state.strategy.naked_entry, 'naked_entry', positive=True)
        good = short == 0 and long > 0 and abs(long - target) <= TOL
    if not good:
        raise RuntimeError('live_position_invariant_failed; no unrecorded transition recovery')


def run(cfg, client, account, info, *, signal=None, now_ms=None):
    from bot.state_engine import _strategy_params, _retry_call, _base_interval_ms
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    ex = cfg['execution']
    store = StateStore(ex.get('state_path', 'data/fsm_state.json'))
    if not store.path.exists():
        raise RuntimeError('production state missing; restore audited original anchors, do not cold-start from price')
    state = store.load()
    if state.effective_ms > now_ms:
        raise RuntimeError('future confirmed fill timestamp')
    params = _strategy_params(cfg)
    interval = _base_interval_ms(cfg)
    warnings, errors = [], []
    snapshot = None
    gap = False
    action_note = 'no_new_bar'
    signals = []
    safe_to_maintain = False
    committed = False
    try:
        if signal is None:
            signals = _retry_call(lambda: load_market_signals(info, symbol='BTC',
                base_interval=cfg['strategy']['base'], ema_interval='1d', now_ms=now_ms))
            signal = signals[-1]
        else:
            signals = [signal]
        for row in signals:
            for key in ('close', 'prev_close', 'ema', 'prev_ema', 'last_price'):
                finite(getattr(row, key), key, positive=True)
        newest = now_ms // interval * interval - interval
        if signal.bar_open_ms != newest:
            raise RuntimeError('latest closed signal missing/stale/future')
    except Exception as exc:
        errors.append(str(exc))
        signal = None

    try:
        snapshot, eth = truth(account)
        order_gate(account, state, eth)
        safe_to_maintain = True
        if signal:
            finite(snapshot.equity_usd + snapshot.spot_btc * signal.last_price, 'account NAV', positive=True)
        decimals = size_decimals(info)
        new = [s for s in signals if s.bar_open_ms > state.last_bar_ms] if signal else []
        if signal:
            # Only skip observations that closed before a confirmed transition.
            if state.effective_ms:
                for row in new:
                    if row.bar_open_ms + interval <= state.effective_ms:
                        state.last_bar_ms = row.bar_open_ms
                new = [s for s in signals if s.bar_open_ms > state.last_bar_ms]
            gap = (state.last_bar_ms <= 0 or state.last_bar_ms > signal.bar_open_ms
                   or len(new) > 1 or bool(new and new[0].bar_open_ms != state.last_bar_ms + interval))
        if gap:
            action_note = 'gap_frozen'
            settings = ex.get('gap_auto_recovery') or {}
            if (settings.get('enabled') and not state.pending_transition
                    and not state.pending_stop and not state.stop_exit and 2 <= len(new) <= 8):
                assessed = assess_hold_history(state, new, params=params, base_ms=interval,
                    max_bars=min(8, int(settings.get('max_hold_bars', 8))))
                blocker = operational_truth_error(state, btc=snapshot, eth=eth,
                    open_orders=account.open_orders(), sz_decimals=decimals,
                    stop_fraction=params.naked_stop_frac)
                _canonical(state, snapshot, decimals)
                if assessed.eligible and not blocker:
                    backup_state_file(store.path, label='pre_auto_gap')
                    state.strategy = assessed.strategy
                    state.last_bar_ms = signal.bar_open_ms
                    state.ema_i, state.c_i, state.last_price = signal.ema, signal.close, signal.last_price
                    store.save(state)
                    action_note = 'gap_auto_recovered'
                else:
                    errors.append(blocker or assessed.reason)
            errors.append(action_note + ': zero orders/maintenance; explicit resync required if unrecoverable')
        else:
            ready_split = observe_stop(state, snapshot, account, store, now_ms)
            if ready_split and not errors:
                begin(state, HEDGE, 'naked_stop_split', signal, now_ms, store)
            if not state.pending_transition:
                _canonical(state, snapshot, decimals)
                if new and not errors:
                    updated = update_hedge_low(state.strategy, signal.close)
                    decision = decide(updated, close=signal.close, prev_close=signal.prev_close,
                        ema=signal.ema, prev_ema=signal.prev_ema, params=params)
                    action_note = decision.reason
                    if decision.action != HOLD:
                        begin(state, decision.action, decision.reason, signal, now_ms, store)
                    else:
                        state.strategy = updated
                        state.last_bar_ms = signal.bar_open_ms
                        state.ema_i, state.c_i = signal.ema, signal.close
                        store.save(state)
            if state.pending_transition:
                # Existing exposure must be protected before submitting any new LONG.
                if snapshot.perp_long_qty and state.pending_transition['target'] == 'NAKED_LONG':
                    maintain_stop(state, snapshot, cfg, client, account, store)
                if advance(state, cfg, client, account, store, now_ms=now_ms,
                           allow_submit=not errors, price=signal.last_price if signal else 0):
                    snapshot, eth = truth(account)
                    order_gate(account, state, eth)
                    pending = state.pending_transition
                    anchor = transition_anchor(state, snapshot)
                    state.strategy = apply_fill(state.strategy, pending['action'], anchor)[0]
                    pending.setdefault('effective_ms', int(time.time() * 1000))
                    state.effective_ms = pending['effective_ms']
                    state.last_bar_ms = max(state.last_bar_ms, pending['signal']['bar_open_ms'])
                    action_note = pending['reason']
                    store.save(state)  # confirmed FSM independent of subsequent protection IO
                    committed = True
    except Exception as exc:
        errors.append(f'{type(exc).__name__}:{exc}')
    finally:
        if not gap and safe_to_maintain:
            try:
                snapshot, eth = truth(account)
                order_gate(account, state, eth)
                snapshot = maintain_stop(state, snapshot, cfg, client, account, store)
                if committed:
                    # Ensure protection IO has not raced another fill before clearing intent.
                    _canonical(state, snapshot, size_decimals(info))
                    state.last_transition = state.pending_transition
                    state.pending_transition = None
                    state.stop_exit = None
                    state.last_price = signal.last_price if signal else state.last_price
                    state.updated_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
                    store.save(state)
            except Exception as exc:
                errors.append('protection/recovery failed:' + str(exc))
                # Do not label any previously read snapshot as post-trade truth.
                snapshot = None

    if snapshot is not None and not errors:
        state.last_price = signal.last_price
        state.updated_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
        if state.last_bar_ms == signal.bar_open_ms:
            state.ema_i, state.c_i = signal.ema, signal.close
        store.save(state)
        nav_path = ex.get('nav_store', str(store.path.parent / 'nav_snapshots.jsonl'))
        try:
            NavSnapshotStore(nav_path).append(ts=int(time.time() * 1000),
                nav=snapshot.equity_usd + snapshot.spot_btc * signal.last_price,
                spot_btc=snapshot.spot_btc, state=state.strategy.state)
            sync_spot_cashflows(account=account, info=info,
                cashflow_path=ex.get('cashflow_store', str(store.path.parent / 'cashflows.jsonl')),
                nav_path=nav_path, now_ms=int(time.time() * 1000), ignored_oids=state.bot_spot_oids)
        except Exception as exc:
            warnings.append('telemetry write failed:' + str(exc))
    heartbeat = MainEngineHeartbeatStore(ex.get('main_heartbeat_path', str(store.path.parent / 'main_engine_heartbeat.json')))
    try:
        if not errors:
            heartbeat.save(MainEngineHeartbeat(successful_at_ms=now_ms, fsm_state=state.strategy.state,
                bar_open_ms=signal.bar_open_ms, new_risk_allowed=True, account_mode='unified'))
        elif heartbeat.path.exists():
            heartbeat.save(replace(heartbeat.load(), new_risk_allowed=False))
    except Exception as exc:
        warnings.append('heartbeat write failed:' + str(exc))
    if errors:
        raise RuntimeError('\n'.join(dict.fromkeys(errors)))
    return reporting.render(dict(mode='mainnet', bar_open_ms=signal.bar_open_ms,
        state=state.strategy.state, action_note=action_note, spot_btc=snapshot.spot_btc,
        equity_usd=snapshot.equity_usd, nav_usd=snapshot.equity_usd + snapshot.spot_btc * signal.last_price,
        last=signal.last_price, ema=signal.ema, naked_entry=state.strategy.naked_entry,
        hedge_entry=state.strategy.hedge_entry, hedge_low=state.strategy.hedge_low,
        perp_long_qty=snapshot.perp_long_qty, perp_long_entry=snapshot.perp_long_entry,
        perp_short_qty=snapshot.perp_short_qty, perp_short_entry=snapshot.perp_short_entry,
        perp_upl=snapshot.perp_upl, naked_stop_frac=params.naked_stop_frac,
        tp_frac=params.tp_frac, sl_frac=params.sl_frac, warnings=warnings, audits=[]))
