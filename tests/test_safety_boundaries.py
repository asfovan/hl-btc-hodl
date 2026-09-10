from dataclasses import replace
import functools
import json

import pytest

from bot.config import validate_config
from bot.gap_recovery import operational_truth_error

# 生产调用方必须显式传入;测试统一用锁定参数(5 位精度、5% naked stop)。
operational_truth_error = functools.partial(operational_truth_error, sz_decimals=5, stop_fraction=.05)
from bot.live_safety import status_detail
from bot.market_data import _closed_candles
from bot.state_engine import _position_invariant_errors, run_once
from exchange.hl_account import HyperliquidAccountMonitor
from tests.live_harness import Harness, BAR
from tests.test_config import _production
from tests.test_market_data import FakeInfo, _row


@pytest.fixture
def h(tmp_path,monkeypatch):return Harness(tmp_path,monkeypatch)


@pytest.mark.parametrize('value',[float('nan'),float('inf'),-1,1.1,True,'bad'])
def test_bad_debt_caps_rejected(value):
    cfg=_production();cfg['risk']['max_debt_ratio']=value
    with pytest.raises(ValueError):validate_config(cfg)


@pytest.mark.parametrize('section,key,value',[
    ('execution','perp_symbol','ETH'),('execution','spot_symbol','UETH/USDC'),
    ('strategy','symbol','ETH'),('execution','leverage',2.5),
    ('risk','usdc_reserve_ratio',True),('risk','min_notional_usd',False)])
def test_production_symbols_and_number_types_are_locked(section,key,value):
    cfg=_production();cfg[section][key]=value
    with pytest.raises(ValueError):validate_config(cfg)


def test_public_mainnet_entry_cannot_disable_production_lock(h):
    import yaml
    h.config['execution']['production_lock']=False
    h.config_path.write_text(yaml.safe_dump(h.config))
    with pytest.raises(RuntimeError,match='requires production_lock'):h.run()
    assert not h.calls


def test_direct_python_entry_and_resync_share_state_lock(h):
    from scripts.resync_after_pause import resync
    with h.store.lock():
        with pytest.raises(BlockingIOError):h.run()
        with pytest.raises(BlockingIOError):resync(str(h.config_path),apply=True,confirmed=True)
    assert not h.calls


def test_state_save_fsyncs_file_and_directory(h,monkeypatch):
    synced=[]
    monkeypatch.setattr('bot.state_store.os.fsync',lambda fd:synced.append(fd))
    h.store.save(h.store.load())
    assert len(synced)==2


@pytest.mark.parametrize('field,value',[
    ('last_bar_ms',True),('last_bar_ms',-1),('effective_ms',float('nan')),
    ('long_stop_qty',float('inf')),('last_price',float('nan'))])
def test_corrupted_state_fields_fail_closed(h,field,value):
    state=h.store.load();setattr(state,field,value)
    with pytest.raises(ValueError):h.store.save(state)


@pytest.mark.parametrize('field,value',[('submitted','false'),('qty',float('nan')),('cloid','bad'),('method','cancel')])
def test_corrupted_order_intent_cannot_be_submitted(h,field,value):
    h.prev,h.close=101000.,99000.;h.fail='before_market'
    with pytest.raises(RuntimeError):h.run()
    state=h.store.load();state.pending_transition['orders'][0][field]=value
    with pytest.raises(ValueError):h.store.save(state)


@pytest.mark.parametrize('raw',[{}, {'assetPositions':None}, {'assetPositions':[{'position':{'coin':'BTC','szi':'bad'}}]}])
def test_missing_or_invalid_position_fields_are_not_flat(raw):
    with pytest.raises(ValueError):HyperliquidAccountMonitor(None,'unused').perp_positions(raw)


@pytest.mark.parametrize('key',['spot_btc','perp_long_qty','perp_short_qty','equity_usd'])
def test_nonfinite_normalized_truth_cannot_pass_invariants(h,key):
    snapshot=h.account.snapshot()
    assert _position_invariant_errors('NAKED_LONG',replace(snapshot,**{key:float('nan')}),variant='unhedge_2x')


@pytest.mark.parametrize('key',['total','hold'])
def test_missing_spot_fields_are_not_zero(h,key):
    raw=h.info.spot_user_state('unused');del raw['balances'][0][key]
    with pytest.raises(ValueError):h.account.spot_balances(raw)


def test_stop_limit_undercoverage_and_wrong_anchor_block_resync(h):
    h.protect()
    state=h.store.load();state.long_stop_qty=.0001;state.long_stop_trigger=100.
    h.orders[0].update(orderType='Stop Limit',sz='.0001',triggerPx='100')
    btc,eth=(h.account.snapshot_many(symbols=('BTC','ETH'))[s] for s in ('BTC','ETH'))
    assert operational_truth_error(state,btc=btc,eth=eth,open_orders=h.orders)=='noncanonical_stop_market_price_or_coverage'


def test_resync_never_clears_pending_orders(h):
    h.prev,h.close=101000.,99000.;h.fail='before_market'
    with pytest.raises(RuntimeError):h.run()
    state=h.store.load()
    snapshots=h.account.snapshot_many(symbols=('BTC','ETH'))
    assert operational_truth_error(state,btc=snapshots['BTC'],eth=snapshots['ETH'],open_orders=h.orders)=='unresolved_execution_journal'


def test_candle_tail_must_include_latest_completed_bar():
    rows=[_row(7*BAR,BAR),_row(8*BAR,BAR)]
    with pytest.raises(RuntimeError,match='stale'):_closed_candles(FakeInfo(rows),'BTC','15m',10,10*BAR+60000)


def test_premature_exchange_close_timestamp_cannot_close_forming_bar():
    rows=[dict(t=10*BAR,T=10*BAR+1000,c='100')]
    with pytest.raises(RuntimeError,match='timestamps'):_closed_candles(FakeInfo(rows),'BTC','15m',10,10*BAR+60000)


def test_triggered_is_not_terminal_filled():
    from bot.state_engine import _order_status_filled
    assert not _order_status_filled({'status':'order','order':{'status':'triggered'}})
    assert not _order_status_filled({'status':'canceled','note':'previously filled'})


def test_sdk_cloid_roundtrip_uses_typed_query(h):
    from bot.live_safety import new_cloid
    assert h.account.order_status(new_cloid())=={'status':'unknownOid'}


def test_fills_archive_invalid_price_and_pagination_are_fail_closed(h,monkeypatch):
    h.fill(1,'BTC','A',.01,95000.);h.fills[0]['px']='nan'
    with pytest.raises(ValueError):h.account.fills_for_order(1,0,h.now)
    rows=[dict(oid=2,coin='BTC',side='A',sz='.01',px='95000',time=h.now,tid=i,fee='0',feeToken='USDC') for i in range(2000)]
    monkeypatch.setattr(h.account,'user_fills',lambda **kw:rows)
    with pytest.raises(RuntimeError,match='stalled'):h.account.fills_for_order(2,0,h.now)


def test_newly_placed_stop_filling_immediately_keeps_source_and_recovers_split(h,monkeypatch):
    h.seed(hedged=True);h.price=h.close=95000.
    original=h.client.place_trigger
    def fills_immediately(*args,**kwargs):
        result=original(*args,**kwargs)
        oid=result['orderId'];size=h.net
        h.stop_fill(size,oid,90000.)
        h.statuses[kwargs['cloid']]=h.statuses[str(oid)]
        return dict(result,resting=False,executedQty=size,avgPrice=90000.)
    monkeypatch.setattr(h.client,'place_trigger',fills_immediately)
    with pytest.raises(RuntimeError):h.run()
    monkeypatch.setattr(h.client,'place_trigger',original)
    with pytest.raises(RuntimeError,match='preserve identity'):h.run()
    assert h.store.load().long_stop_oid
    h.run()
    assert h.store.load().strategy.state=='HEDGED'


def test_split_watcher_delegates_partial_fill_to_residual_protection(h):
    from bot.split_watcher import watch_split_once
    h.protect();h.stop_fill(.005)
    cfg=dict(h.config,__config_path__=str(h.config_path))
    with pytest.raises(RuntimeError,match='partial stop'):
        watch_split_once(cfg,h.client,h.account,h.info,h.store,live=True,now_ms=h.now,signal=h.signal())
    assert h.store.load().long_stop_qty==.005 and not h.market_calls()


def test_unsent_order_cannot_bypass_current_candle_failure(h):
    h.prev,h.close=101000.,99000.;h.fail='lookup'
    with pytest.raises(RuntimeError):h.run()
    h.fail='candles'
    with pytest.raises(RuntimeError):h.run()
    assert not h.market_calls()


def test_still_live_order_is_not_resubmitted(h):
    h.prev,h.close=101000.,99000.;h.fail='before_market'
    with pytest.raises(RuntimeError):h.run()
    row=h.store.load().pending_transition['orders'][0]
    h.statuses[row['cloid']]={'status':'order','order':{'status':'open','order':{'coin':'BTC','side':'A','oid':10}}}
    h.fail=None
    with pytest.raises(RuntimeError,match='not terminal'):h.run()
    assert len(h.market_calls())==1


def test_cli_failure_is_nonzero_and_visible_on_stdout(monkeypatch,capsys):
    import bot.state_engine as se
    import sys
    monkeypatch.setattr(sys,'argv',['state_engine'])
    def failed(*a,**k):raise RuntimeError('protection not confirmed')
    monkeypatch.setattr(se,'run_once',failed)
    assert se.main()==2
    assert 'protection not confirmed' in capsys.readouterr().out


def test_network_disabled_even_if_transport_double_is_missing():
    import socket
    with pytest.raises(RuntimeError, match='NETWORK ACCESS FORBIDDEN'):
        socket.create_connection(('example.invalid', 443))


def test_legacy_long_refill_is_forbidden_on_mainnet():
    import bot.state_engine as se
    from exchange.hl_account import AccountSnapshot
    from strategy.models import NAKED_LONG, StrategyParams, StrategyState
    state = se.BotState.fresh()
    state.strategy = StrategyState(state=NAKED_LONG, naked_entry=100.0)
    snapshot = AccountSnapshot(spot_btc=1.0, perp_long_qty=0.0, perp_short_qty=0.0)
    cfg = {'execution': {'execution_target': 'mainnet', 'production_lock': True},
           'strategy': {'variant': 'unhedge_2x'}, 'risk': {'reconcile_overlay': True}}
    with pytest.raises(RuntimeError, match='research-only'):
        se._maintain_naked_overlay(state, snapshot, cfg, None, StrategyParams(),
                                   live=False, price=100.0)
