"""Shared production truth gates and durable, exchange-verified BTC protection."""
from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
import uuid

from exchange.hl_account import finite

PREFIX = '0x484f444c425443'  # HODLBTC, 128-bit SDK cloid namespace
TOL = 1e-9


def new_cloid():
    return PREFIX + uuid.uuid4().hex[:32 - len(PREFIX) + 2]


def size_decimals(info, symbol='BTC'):
    if hasattr(info, 'name_to_asset'):
        return int(info.asset_to_sz_decimals[info.name_to_asset(symbol)])
    for row in info.meta()['universe']:
        if row['name'] == symbol:
            return int(row['szDecimals'])
    raise RuntimeError('exchange size rules unavailable')


def floor_size(qty, decimals):
    finite(qty, 'order size', nonnegative=True)
    return float(Decimal(str(qty)).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN))


def stop_price(entry, fraction=.05, decimals=5):
    value = Decimal(str(finite(entry, 'naked_entry', positive=True))) * (1 - Decimal(str(fraction)))
    precision = max(0, min(6 - decimals, 5 - (value.adjusted() + 1)))
    return float(value.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_DOWN))


def stop_matches(stop, px, qty):
    return (stop.get('market') is True and stop.get('reduce_only') is True
            and stop.get('is_buy') is False and type(stop.get('oid')) is int
            and stop['oid'] > 0 and stop.get('trigger_px') == px
            and abs(stop.get('sz', 0) - qty) <= TOL)


def status_detail(row):
    if not isinstance(row, dict) or row.get('status') not in {'order', 'unknownOid'}:
        raise RuntimeError('invalid order lookup response')
    if row['status'] == 'unknownOid':
        return None, None
    detail = row.get('order')
    if not isinstance(detail, dict) or not isinstance(detail.get('order'), dict):
        raise RuntimeError('invalid order status body')
    return detail.get('status'), detail['order']


def truth(account):
    from bot.state_engine import _retry_call
    rows = _retry_call(lambda: account.snapshot_many(symbols=('BTC', 'ETH'), spot_token='UBTC'))
    if not isinstance(rows, dict) or not {'BTC', 'ETH'} <= set(rows):
        raise RuntimeError('incomplete BTC/ETH truth')
    for symbol in ('BTC', 'ETH'):
        snapshot = rows[symbol]
        if snapshot.account_mode != 'unified':
            raise RuntimeError('account_mode_not_unified')
        for key in ('spot_btc', 'perp_long_qty', 'perp_short_qty'):
            finite(getattr(snapshot, key), key, nonnegative=True)
        finite(snapshot.equity_usd, 'equity')
        if snapshot.perp_long_qty:
            finite(snapshot.perp_long_entry, 'long entry', positive=True)
        if snapshot.perp_short_qty:
            finite(snapshot.perp_short_entry, 'short entry', positive=True)
    return rows['BTC'], rows['ETH']


def order_gate(account, state, eth):
    if eth.perp_long_qty != 0 or eth.perp_short_qty != 0:
        raise RuntimeError('ETH position is forbidden; manual reconcile required')
    pending = state.pending_transition or {}
    allowed = {row['cloid'] for row in pending.get('orders', [])}
    if state.pending_stop:
        allowed.add(state.pending_stop['cloid'])
    old_oids = list((state.pending_stop or {}).get('old_oids', []))
    if state.pending_stop and state.pending_stop.get('oid'):
        old_oids.append(state.pending_stop['oid'])
    rows = account.open_orders()
    if not isinstance(rows, list):
        raise RuntimeError('invalid open orders')
    for order in rows:
        coin = order.get('coin')
        cloid = order.get('cloid') or ''
        if coin == 'ETH':
            raise RuntimeError('ETH orders are forbidden')
        if coin == 'BTC' and cloid in allowed:
            continue
        owned = (order.get('oid') == state.long_stop_oid or order.get('oid') in old_oids
                 or str(cloid).startswith(PREFIX))
        stop = 'stop' in str(order.get('orderType', '')).lower()
        if not (coin == 'BTC' and owned and stop and order.get('reduceOnly') is True
                and order.get('side') == 'A'):
            raise RuntimeError('unexpected/ordinary open order; manual reconcile required')


def maintain_stop(state, snapshot, cfg, client, account, store):
    """May only be called with current truth and outside a GAP freeze.

    Preserve old protection until the new stop is independently visible. A
    submitted unknown stop is never replayed, including with the same cloid.
    """
    try:
        snapshot, eth = truth(account)
        order_gate(account, state, eth)
        existing = list(snapshot.long_stops)
        if snapshot.perp_long_qty == 0:
            if state.pending_stop and state.pending_stop['submitted']:
                pending_stop = state.pending_stop
                terminal, detail = status_detail(account.order_status(pending_stop['cloid']))
                if terminal == 'filled' and detail and detail.get('coin') == 'BTC' and detail.get('side') == 'A':
                    state.long_stop_oid = int(detail['oid'])
                    state.long_stop_qty, state.long_stop_trigger = pending_stop['qty'], pending_stop['px']
                    state.pending_stop = None
                    store.save(state)
                    raise RuntimeError('new stop filled; preserve identity for next split reconciliation')
            if state.pending_transition and state.pending_transition['target'] == 'NAKED_LONG':
                # An uncertain entry may not yet be visible; never use zero to cancel.
                raise RuntimeError('entry/stop outcome unresolved; preserving stop sources')
            if state.pending_stop:
                raise RuntimeError('stop submission unresolved; retain source for reconcile')
            for stop in existing:
                client.cancel('BTC', stop['oid'])
            after, _ = truth(account)
            if after.perp_long_qty != 0 or after.long_stops:
                raise RuntimeError('flat stop cancellation not confirmed')
            state.long_stop_oid = None
            state.long_stop_qty = state.long_stop_trigger = 0.
            state.protection_status, state.protection_error = 'not_required', ''
            store.save(state)
            return after

        entry = state.strategy.naked_entry
        # New entries are provisionally protected using actual fill facts. The
        # episode anchor itself is committed only after the entire transition.
        pending = state.pending_transition
        if pending and pending['target'] == 'NAKED_LONG':
            closes = [o['ack'] for o in pending['orders'] if o['leg'] == 'close' and o.get('ack')]
            if not closes:
                raise RuntimeError('entry anchor unresolved; preserve existing protection')
            total = sum(a['executedQty'] for a in closes)
            entry = sum(a['executedQty'] * a['avgPrice'] for a in closes) / total
        decimals = size_decimals(client.exchange.info)
        px = stop_price(entry, cfg['strategy']['naked_stop_pct'] / 100, decimals)
        qty = floor_size(snapshot.perp_long_qty, decimals)
        if qty <= 0 or abs(qty - snapshot.perp_long_qty) > TOL:
            raise RuntimeError('non-tradable remaining LONG quantity')
        match = next((s for s in existing if stop_matches(s, px, qty)), None)
        intent = state.pending_stop
        if intent:
            match = next((s for s in existing if s.get('cloid') == intent['cloid']
                          or (intent.get('oid') and s.get('oid') == intent['oid'])), None)
            if match is None and intent['submitted']:
                terminal, detail = status_detail(account.order_status(intent['cloid']))
                if detail and terminal == 'filled' and detail.get('coin') == 'BTC' and detail.get('side') == 'A':
                    state.long_stop_oid = int(detail['oid'])
                    state.long_stop_trigger, state.long_stop_qty = intent['px'], intent['qty']
                    state.pending_stop = None
                    store.save(state)
                    raise RuntimeError('new stop already filled; defer to split fill reconciliation')
                raise RuntimeError('submitted stop not visible; no replay, manual reconcile required')
            if match and not stop_matches(match, px, qty):
                raise RuntimeError('pending stop differs from current protection requirement')
        if match is None:
            if intent is None:
                intent = dict(cloid=new_cloid(), qty=qty, px=px, submitted=False,
                              old_oids=[s['oid'] for s in existing])
                state.pending_stop = intent
                store.save(state)
            if intent['qty'] != qty or intent['px'] != px:
                raise RuntimeError('unsent stop intent no longer matches position')
            intent['submitted'] = True
            store.save(state)
            response = client.place_trigger('BTC', is_buy=False, sz=qty, trigger_px=px,
                tpsl='sl', reduce_only=True, cloid=intent['cloid'])
            intent['oid'] = response.get('orderId')
            store.save(state)
            if response.get('resting') is not True or not intent['oid']:
                raise RuntimeError('new stop not confirmed resting')
            verified, _ = truth(account)
            if verified.perp_long_qty != snapshot.perp_long_qty:
                raise RuntimeError('position changed during stop placement')
            match = next((s for s in verified.long_stops if s['oid'] == intent['oid']
                          and stop_matches(s, px, qty)), None)
            if match is None:
                raise RuntimeError('new stop not independently visible; old protection retained')
        # Save the new identity before any cancellation or crash.
        state.long_stop_oid = match['oid']
        state.long_stop_qty, state.long_stop_trigger = qty, px
        store.save(state)
        current, _ = truth(account)
        for stop in current.long_stops:
            if stop['oid'] != match['oid']:
                client.cancel('BTC', stop['oid'])
        final, _ = truth(account)
        if (final.perp_long_qty != qty or len(final.long_stops) != 1
                or final.long_stops[0]['oid'] != match['oid'] or not stop_matches(final.long_stops[0], px, qty)):
            raise RuntimeError('unique full-size stop protection not confirmed')
        state.pending_stop = None
        state.protection_status, state.protection_error = 'protected', ''
        store.save(state)
        return final
    except Exception as exc:
        state.protection_status, state.protection_error = 'error', str(exc)
        store.save(state)
        raise
