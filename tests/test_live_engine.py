"""Production regressions use complete timestamps, SDK responses and real parsing."""
from dataclasses import replace
import json

import pytest

from tests.live_harness import Harness, BAR


@pytest.fixture
def h(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


def hedge(h):
    h.prev, h.close, h.price = 101000., 99000., 99000.


def unhedge(h):
    h.seed(hedged=True)
    h.close = h.price = 95000.


def test_normal_hold_creates_exact_stop_and_nav(h):
    h.run()
    fs=h.store.load()
    assert fs.protection_status=='protected' and fs.long_stop_qty==h.net
    assert not h.market_calls()
    assert json.loads((h.store.path.parent/'nav.jsonl').read_text())['nav']>0


def test_production_hedge_confirms_close_spot_short_and_saves_ownership(h):
    hedge(h)
    h.run()
    fs=h.store.load()
    assert fs.strategy.state=='HEDGED' and fs.strategy.hedge_entry==h.price
    assert fs.pending_transition is None and fs.bot_spot_oids
    assert [c[0] for c in h.market_calls()]==['close','spot','open']
    assert abs(abs(h.net)-h.spot)<1e-5


def test_production_unhedge_retries_partial_short_and_commits_only_after_truth_matches(h):
    unhedge(h)
    h.partial=[.5,1.]
    h.run()
    assert [c[0] for c in h.market_calls()].count('close')==2
    assert h.store.load().strategy.state=='NAKED_LONG'
    assert h.store.load().long_stop_qty==h.net


def test_production_unhedge_saves_weighted_close_short_fill_as_naked_entry(h):
    unhedge(h)
    h.partial=[.5,1.]
    h.close_prices=[94000.,96000.]
    h.run()
    assert h.store.load().strategy.naked_entry==95000.
    assert h.store.load().long_stop_trigger==90250.


@pytest.mark.parametrize('leg',['close','spot','open'])
def test_accepted_response_loss_recovers_original_id_without_repeating_leg(h,leg):
    unhedge(h)
    h.fail='after_'+leg
    with pytest.raises(RuntimeError):h.run()
    pending=h.store.load().pending_transition
    original=pending['orders'][-1]['cloid']
    if leg=='open':assert h.store.load().long_stop_oid
    h.fail=None
    h.run()
    assert sum(c[2]==original for c in h.market_calls())==1
    assert h.store.load().pending_transition is None


def test_unknown_submitted_order_never_replays(h):
    hedge(h)
    h.fail='before_market'
    with pytest.raises(RuntimeError):h.run()
    h.fail=None
    with pytest.raises(RuntimeError,match='no replay'):h.run()
    assert len(h.market_calls())==1
    assert h.store.load().long_stop_oid


def test_prepared_unsent_order_recovers_after_lookup_failure(h):
    hedge(h)
    h.fail='lookup'
    with pytest.raises(RuntimeError):h.run()
    row=h.store.load().pending_transition['orders'][0]
    assert not row['submitted'] and not h.market_calls()
    h.fail=None
    h.run()
    assert h.market_calls()[0][2]==row['cloid']


def test_partial_stop_protects_remainder_and_retains_source(h):
    h.protect()
    h.stop_fill(.005)
    with pytest.raises(RuntimeError,match='partial stop'):h.run()
    fs=h.store.load()
    assert fs.stop_exit['oids']==[555]
    assert fs.long_stop_qty==.005 and fs.long_stop_oid!=555
    assert not h.market_calls()
    h.stop_fill(.005,fs.long_stop_oid)
    h.run()
    assert h.store.load().strategy.state=='HEDGED'
    assert not any(c[0]=='close' for c in h.market_calls())


@pytest.mark.parametrize('terminal',['triggered','canceled','open'])
def test_nonfilled_stop_terminal_never_authorizes_short(h,terminal):
    h.protect()
    h.stop_fill(.01,terminal=terminal)
    with pytest.raises(RuntimeError,match='not confirmed filled'):h.run()
    assert not h.market_calls() and h.store.load().stop_exit


def test_delayed_stop_fills_keep_sources_and_no_proxy_anchor(h):
    h.protect();h.stop_fill(.01)
    h.fail='fills'
    with pytest.raises(RuntimeError):h.run()
    assert h.store.load().stop_exit['oids']==[555]
    h.fail=None;h.run()
    assert h.store.load().strategy.hedge_entry==h.price


def test_unverified_replacement_keeps_old_stop(h):
    h.protect()
    fs=h.store.load();fs.strategy=replace(fs.strategy,naked_entry=90000.);h.store.save(fs)
    h.fail='invisible_stop'
    with pytest.raises(RuntimeError,match='old protection retained'):h.run()
    assert any(o['oid']==555 for o in h.orders)
    assert not any(c[0]=='cancel' for c in h.calls)


def test_cancel_failure_retains_pending_replacement_and_recovers(h):
    h.protect()
    fs=h.store.load();fs.strategy=replace(fs.strategy,naked_entry=90000.);h.store.save(fs)
    h.fail='cancel'
    with pytest.raises(RuntimeError):h.run()
    assert len(h.orders)==2 and h.store.load().pending_stop
    h.fail=None;h.run()
    assert len(h.orders)==1 and h.store.load().pending_stop is None


@pytest.mark.parametrize('kind,quantity',[('Stop Limit',.01),('Stop Market',.00995)])
def test_stop_limit_and_undercoverage_are_replaced(h,kind,quantity):
    h.protect();h.orders[0].update(orderType=kind,sz=str(quantity))
    h.run()
    assert h.store.load().long_stop_oid!=555
    assert h.store.load().long_stop_qty==h.net


def test_missing_naked_entry_preserves_old_stop_and_fails(h):
    h.protect()
    fs=h.store.load();fs.strategy=replace(fs.strategy,naked_entry=0.);h.store.save(fs)
    with pytest.raises(RuntimeError,match='naked_entry'):h.run()
    assert not h.calls and h.orders[0]['oid']==555


@pytest.mark.parametrize('anomaly',['eth_position','eth_order','btc_limit'])
def test_normal_tick_blocks_eth_and_ordinary_orphans(h,anomaly):
    hedge(h)
    if anomaly=='eth_position':h.eth=1.
    else:h.orders.append(dict(coin='ETH' if anomaly=='eth_order' else 'BTC',oid=88,orderType='Limit',side='B',reduceOnly=False))
    with pytest.raises(RuntimeError):h.run()
    assert not h.calls


def test_production_unhedge_fails_closed_on_missing_live_long(h):
    h.net=0.
    with pytest.raises(RuntimeError,match='invariant_failed'):h.run()
    assert not h.market_calls()


def test_production_fails_closed_when_account_mode_is_not_unified(h):
    h.mode='portfolioMargin'
    with pytest.raises(RuntimeError,match='not_unified'):h.run()
    assert not h.calls


def test_production_state_missing_does_not_invent_entry_anchor(h):
    # Use a genuinely new isolated state path; never delete a real state file.
    h.config['execution']['state_path']=str(h.store.path.parent/'missing.json')
    import yaml
    h.config_path.write_text(yaml.safe_dump(h.config))
    with pytest.raises(RuntimeError,match='state missing'):h.run()
    assert not h.calls


def test_production_unhedge_missing_avg_price_keeps_old_fsm(h,monkeypatch):
    unhedge(h)
    original=h.client.market_close
    def broken(**kwargs):
        result=original(**kwargs);result['avgPrice']=None;return result
    monkeypatch.setattr(h.client,'market_close',broken)
    with pytest.raises(RuntimeError,match='fill price'):h.run()
    assert h.store.load().strategy.state=='HEDGED' and h.store.load().pending_transition
    monkeypatch.setattr(h.client,'market_close',original)
    h.run()
    assert h.store.load().strategy.state=='NAKED_LONG'


def test_production_hedge_missing_confirmed_short_entry_does_not_commit(h,monkeypatch):
    hedge(h)
    original=h.client.market_open
    def broken(**kwargs):
        result=original(**kwargs);h.entry=0.;return result
    monkeypatch.setattr(h.client,'market_open',broken)
    with pytest.raises(RuntimeError):h.run()
    assert h.store.load().strategy.state=='NAKED_LONG' and h.store.load().pending_transition


def test_production_split_saves_confirmed_short_entry(h):
    h.protect();h.stop_fill(.01)
    h.price=97000.
    h.run()
    assert h.store.load().strategy.hedge_entry==97000.


def test_production_split_buys_ubtc_before_sizing_short(h):
    h.protect();h.stop_fill(.01)
    before=h.spot;h.run()
    assert h.spot>before
    assert [c[0] for c in h.market_calls()]==['spot','open']


def test_production_unprotected_long_persists_error_and_skips_heartbeat(h):
    h.fail='invisible_stop'
    with pytest.raises(RuntimeError):h.run()
    assert h.store.load().protection_status=='error'
    assert not (h.store.path.parent/'heartbeat.json').exists()


def test_production_unhedge_does_not_commit_when_exchange_truth_never_reaches_target(h):
    unhedge(h);h.fail='post_read'
    with pytest.raises(RuntimeError):h.run()
    fs=h.store.load()
    assert fs.strategy.state=='HEDGED' and fs.pending_transition['orders'][0]['ack']
    assert not (h.store.path.parent/'nav.jsonl').exists()


def gap_history(h):
    fs=h.store.load();fs.last_bar_ms-=BAR;h.store.save(fs)
    current=h.signal()
    h.history=[replace(current,bar_open_ms=current.bar_open_ms-BAR),current]


def test_live_gap_auto_recovers_hold_only_then_next_tick_renews_heartbeat(h):
    h.protect();gap_history(h)
    with pytest.raises(RuntimeError,match='gap_auto_recovered'):h.run()
    assert not h.calls and h.store.load().last_bar_ms==h.signal().bar_open_ms
    h.history=None;h.now+=BAR;h.run()
    assert json.loads((h.store.path.parent/'heartbeat.json').read_text())['new_risk_allowed']


def test_gap_auto_recovery_refuses_historical_transition(h):
    h.protect();hedge(h);gap_history(h)
    before=h.store.path.read_bytes()
    with pytest.raises(RuntimeError,match='historical_transition'):h.run()
    assert not h.calls and h.store.path.read_bytes()==before


def test_gap_auto_recovery_accepts_naked_long_only_with_matching_stop(h):
    h.protect();h.orders[0]['sz']='0.001';gap_history(h)
    with pytest.raises(RuntimeError,match='noncanonical'):h.run()
    assert not h.calls


def test_gap_auto_recovery_backup_failure_keeps_gap_frozen(h,monkeypatch):
    h.protect();gap_history(h)
    before=h.store.path.read_bytes()
    def fail(*a,**k):raise OSError('backup failed')
    monkeypatch.setattr('bot.live_engine.backup_state_file',fail)
    with pytest.raises(RuntimeError,match='backup failed'):h.run()
    assert not h.calls and h.store.path.read_bytes()==before


def test_missing_candles_still_protects_real_long(h):
    h.fail='candles'
    with pytest.raises(RuntimeError,match='candles unavailable'):h.run()
    assert h.store.load().long_stop_oid and not h.market_calls()


def test_spot_ownership_is_saved_before_protection_failure(h):
    unhedge(h);h.fail='invisible_stop'
    with pytest.raises(RuntimeError):h.run()
    assert h.store.load().bot_spot_oids


def test_no_reverse_decision_from_same_pre_fill_candle(h):
    h.protect();h.stop_fill(.01);h.run()
    before=len(h.market_calls());h.run()
    assert len(h.market_calls())==before
