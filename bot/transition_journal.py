"""Crash-safe multi-leg transitions; unknown submitted orders are never replayed."""
from __future__ import annotations

import time
from dataclasses import asdict

from bot.live_safety import TOL, floor_size, new_cloid, size_decimals, status_detail, truth, order_gate
from exchange.hl_account import finite


def begin(state, action, reason, signal, now_ms, store):
    if state.pending_transition:
        raise RuntimeError('transition already pending')
    state.pending_transition = dict(action=action, reason=reason,
        origin=state.strategy.state, target='HEDGED' if action == 'HEDGE' else 'NAKED_LONG',
        signal=asdict(signal), created_ms=now_ms, stage=0, orders=[], spot_budget=None)
    store.save(state)


def _snapshot_vector(snapshot):
    return [snapshot.spot_btc, snapshot.perp_long_qty, snapshot.perp_short_qty]


def _acknowledge(row, account, info, now_ms):
    ack = row.get('ack')
    if ack is None:
        terminal, detail = status_detail(account.order_status(row['cloid']))
        if detail is None:
            if row['submitted']:
                raise RuntimeError('submitted order unknown; no replay, manual reconcile required')
            return None
        if detail.get('coin') != row['coin'] or detail.get('side') != row['side']:
            raise RuntimeError('order identity mismatch')
        if terminal not in {'filled', 'canceled', 'marginCanceled', 'reduceOnlyCanceled'}:
            raise RuntimeError('order not terminal; no new order')
        fills = account.fills_for_order(detail['oid'], row['created_ms'], now_ms, symbol=row['coin'])
        if not fills or any(f['side'] != row['side'] for f in fills):
            raise RuntimeError('terminal order fills unavailable; manual reconcile required')
        size = sum(f['sz'] for f in fills)
        ack = dict(orderId=detail['oid'], executedQty=size,
                   avgPrice=sum(f['px'] * f['sz'] for f in fills) / size,
                   fill_ms=max(f['ts'] for f in fills), resting=False)
    qty = finite(ack.get('executedQty'), 'fill size', positive=True)
    price = finite(ack.get('avgPrice'), 'fill price', positive=True)
    if (ack.get('resting') or qty > row['qty'] + TOL or type(ack.get('orderId')) is not int
            or ack['orderId'] <= 0):
        raise RuntimeError('invalid acknowledged market fill')
    return dict(ack, executedQty=qty, avgPrice=price)


def advance(state, cfg, client, account, store, *, now_ms, allow_submit, price):
    """Complete confirmed steps only. Returns False if no transition exists."""
    from bot.state_engine import _reserved_spot_buy_qty
    pending = state.pending_transition
    if not pending:
        return False
    info = client.exchange.info
    decimals = size_decimals(info)
    step = 10 ** -decimals
    target_long = pending['target'] == 'NAKED_LONG'
    for _ in range(12):  # bounded per tick; remaining work stays durable
        snapshot, eth = truth(account)
        order_gate(account, state, eth)
        row = next((o for o in pending['orders'] if not o.get('confirmed')), None)
        if row is None:
            stage = pending['stage']
            if stage == 3:
                wanted = floor_size(snapshot.spot_btc, decimals)
                actual = snapshot.perp_long_qty if target_long else snapshot.perp_short_qty
                opposite = snapshot.perp_short_qty if target_long else snapshot.perp_long_qty
                if wanted <= 0 or abs(actual - wanted) > TOL or opposite != 0:
                    raise RuntimeError('transition target position not confirmed')
                return True
            if not allow_submit:
                raise RuntimeError('pending transition needs fresh safe data before further orders')
            opposite = snapshot.perp_short_qty if target_long else snapshot.perp_long_qty
            if stage == 0:
                raw_qty, leg, method = opposite, 'close', 'market_close'
                side = 'B' if target_long else 'A'
                coin, symbol, rounding = 'BTC', 'BTC', decimals
                if opposite == 0:
                    # A prior confirmed close or verified split permits progressing.
                    if not pending['orders'] and pending['reason'] != 'naked_stop_split':
                        raise RuntimeError('missing close fill provenance; manual reconcile required')
                    pending['stage'] = 1
                    store.save(state)
                    continue
            else:
                if opposite != 0:
                    raise RuntimeError('opposite leg remains; forbid next leg')
                if stage == 1:
                    symbol = cfg['execution'].get('spot_symbol', 'UBTC/USDC')
                    coin = info.name_to_coin[symbol]
                    rounding = size_decimals(info, symbol)
                    if pending['spot_budget'] is None:
                        pending['spot_budget'] = floor_size(_reserved_spot_buy_qty(snapshot, cfg, price), rounding)
                        store.save(state)
                    filled = sum(o['ack']['executedQty'] for o in pending['orders'] if o['leg'] == 'spot' and o.get('confirmed'))
                    raw_qty = max(0., pending['spot_budget'] - filled)
                    raw_qty = min(raw_qty, _reserved_spot_buy_qty(snapshot, cfg, price))
                    leg, method, side = 'spot', 'spot_market_buy', 'B'
                else:
                    actual = snapshot.perp_long_qty if target_long else snapshot.perp_short_qty
                    raw_qty = floor_size(snapshot.spot_btc, decimals) - actual
                    if raw_qty < -TOL:
                        raise RuntimeError('target leg exceeds spot; manual reconcile required')
                    leg, method, side = 'open', 'market_open', 'B' if target_long else 'A'
                    coin, symbol, rounding = 'BTC', 'BTC', decimals
            qty = floor_size(max(0., raw_qty), rounding)
            minimum = max(10., cfg.get('risk', {}).get('min_notional_usd', 10.))
            if qty <= 0 or (stage == 1 and qty * price < minimum):
                if stage != 1 and abs(raw_qty) > TOL:
                    raise RuntimeError('non-tradable residual; manual reconcile required')
                pending['stage'] += 1
                store.save(state)
                continue
            if stage == 2 and qty * price < minimum:
                raise RuntimeError('target gap below minimum; no false state commit')
            row = dict(cloid=new_cloid(), leg=leg, method=method, side=side, qty=qty,
                symbol=symbol, coin=coin, before=_snapshot_vector(snapshot), created_ms=now_ms,
                submitted=False, ack=None, confirmed=False)
            pending['orders'].append(row)
            store.save(state)  # stable intent BEFORE query, leverage update or POST

        ack = _acknowledge(row, account, info, now_ms)
        if ack is None:
            if not allow_submit or now_ms - row['created_ms'] > 900000:
                raise RuntimeError('unsent order expired or current safety gate failed')
            if any(abs(a - b) > TOL for a, b in zip(row['before'], _snapshot_vector(snapshot))):
                raise RuntimeError('unsent intent position changed; no POST')
            if row['method'] == 'market_open':
                if target_long:
                    if snapshot.perp_long_qty:
                        from bot.live_safety import maintain_stop
                        maintain_stop(state, snapshot, cfg, client, account, store)
                    nav = snapshot.equity_usd + snapshot.spot_btc * price
                    if nav <= 0 or snapshot.borrowed_usdc / nav > cfg.get('risk', {}).get('max_debt_ratio', .60):
                        raise RuntimeError('debt cap blocks additional LONG')
                client.update_leverage('BTC', int(cfg['execution'].get('leverage', 10)), True)
            before_post, eth = truth(account)
            order_gate(account, state, eth)
            if any(abs(a - b) > TOL for a, b in zip(row['before'], _snapshot_vector(before_post))):
                raise RuntimeError('position changed immediately before POST; no submission')
            row['submitted'] = True
            store.save(state)
            kwargs = dict(symbol=row['symbol'], cloid=row['cloid'])
            if row['method'] == 'spot_market_buy':
                kwargs['qty_btc_est'] = row['qty']
            else:
                kwargs['sz'] = row['qty']
                if row['method'] == 'market_open':
                    kwargs['is_buy'] = row['side'] == 'B'
            response = getattr(client, row['method'])(**kwargs)
            candidate = dict(response, fill_ms=int(time.time() * 1000))
            # Validate facts before saving; submitted=True already prevents replay.
            ack = _acknowledge(dict(row, ack=candidate), account, info, now_ms)
        row['ack'] = ack
        if row['leg'] == 'spot' and ack['orderId'] not in state.bot_spot_oids:
            state.bot_spot_oids.append(ack['orderId'])
        store.save(state)  # ACK and cashflow ownership survive later GET/protection errors

        after, _ = truth(account)
        expected = list(row['before'])
        filled = ack['executedQty']
        if row['leg'] == 'spot':
            fills = account.fills_for_order(ack['orderId'], row['created_ms'], int(time.time() * 1000), symbol=row['coin'])
            if not fills or abs(sum(f['sz'] for f in fills) - filled) > TOL:
                raise RuntimeError('spot fee/fill archive incomplete')
            base_fee = sum(f.get('fee', 0.) for f in fills if f.get('fee_token') in {'UBTC', row['coin']})
            expected[0] += filled - base_fee
        else:
            idx = (2 if target_long else 1) if row['leg'] == 'close' else (1 if target_long else 2)
            expected[idx] += -filled if row['leg'] == 'close' else filled
        if any(abs(a - b) > TOL for a, b in zip(expected, _snapshot_vector(after))):
            raise RuntimeError('fill/position inconsistent; retain intent, no new order')
        row['confirmed'] = True
        store.save(state)
    raise RuntimeError('transition attempt limit; confirmed progress saved')


def transition_anchor(state, snapshot):
    pending = state.pending_transition
    if pending['target'] == 'HEDGED':
        return finite(snapshot.perp_short_entry, 'confirmed short entry', positive=True)
    closes = [o['ack'] for o in pending['orders'] if o['leg'] == 'close' and o.get('confirmed')]
    if not closes:
        raise RuntimeError('confirmed close SHORT fills unavailable')
    qty = sum(a['executedQty'] for a in closes)
    return sum(a['executedQty'] * a['avgPrice'] for a in closes) / qty
