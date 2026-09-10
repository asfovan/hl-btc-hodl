"""Stateful wire-shape exchange double; real account parser and execution adapter."""
from dataclasses import replace

from bot.config import load_config
from bot.market_data import MarketSignal
from bot.state_store import BotState, StateStore
from exchange.hl_account import HyperliquidAccountMonitor
from exchange.hl_client import HyperliquidHodlClient
from strategy.models import StrategyState

BAR = 900000
DAY = 86400000


class Harness:
    def __init__(self, path, monkeypatch):
        import yaml
        import time
        self.now = 400 * DAY + 2 * BAR + 60000
        self.price = self.close = self.prev = 100000.
        self.spot, self.net, self.entry, self.cash = .01, .01, 100000., 1000.
        self.eth = 0.
        self.mode = 'unifiedAccount'
        self.calls, self.orders, self.fills = [], [], []
        self.statuses = {}
        self.fail = None
        self.partial = []
        self.close_prices = []
        self.read_failures = 0
        self.config = load_config('configs/config.yaml')
        self.config['execution'].update(execution_target='mainnet', state_path=str(path/'state.json'),
            nav_store=str(path/'nav.jsonl'), cashflow_store=str(path/'cashflows.jsonl'),
            main_heartbeat_path=str(path/'heartbeat.json'))
        self.config_path = path/'config.yaml'
        self.config_path.write_text(yaml.safe_dump(self.config))
        self.store = StateStore(path/'state.json')
        self.history = None
        h = self

        class Info:
            name_to_coin = {'BTC':'BTC', 'UBTC/USDC':'@142'}
            asset_to_sz_decimals = {0:5, 10142:8}
            def name_to_asset(self, name):
                return {'BTC':0, 'UBTC/USDC':10142, '@142':10142}[name]
            def user_state(self, address):
                if h.read_failures:
                    h.read_failures -= 1
                    raise TimeoutError('position query failed')
                positions=[]
                for coin, qty, px in [('BTC', h.net, h.entry), ('ETH', h.eth, 2000.)]:
                    if qty:
                        positions.append({'position':dict(coin=coin, szi=str(qty), entryPx=str(px), unrealizedPnl='0')})
                return dict(assetPositions=positions, marginSummary={'accountValue':'0'},
                    crossMarginSummary={'accountValue':'0','totalMarginUsed':'0','totalNtlPos':'0'},
                    crossMaintenanceMarginUsed='0', withdrawable=str(h.cash))
            def spot_user_state(self, address):
                return dict(balances=[dict(coin='UBTC',total=str(h.spot),hold='0'),
                    dict(coin='USDC',total=str(h.cash),hold='0')],
                    tokenToAvailableAfterMaintenance=[[0,str(h.cash)]])
            def query_user_abstraction_state(self,address): return h.mode
            def frontend_open_orders(self,address): return [dict(o) for o in h.orders]
            def query_order_by_oid(self,address,oid): return h.statuses.get(str(oid),{'status':'unknownOid'})
            def query_order_by_cloid(self,address,cloid):
                if h.fail == 'lookup': raise TimeoutError('order lookup unavailable')
                return h.statuses.get(cloid.to_raw(),{'status':'unknownOid'})
            def user_fills_by_time(self,address,start,end):
                if h.fail == 'fills': raise TimeoutError('fills unavailable')
                return [dict(f) for f in h.fills if start <= f['time'] <= end]
            def all_mids(self): return {'BTC':str(h.price)}
            def candles_snapshot(self,symbol,interval,start,end):
                if h.fail == 'candles': raise TimeoutError('candles unavailable')
                step=DAY if interval == '1d' else BAR
                tail=h.now//step*step
                return [dict(t=ts,T=ts+step-1,c=str(100000. if step==DAY else h.close))
                        for ts in range(tail-(350 if step==DAY else 98)*step,tail+step,step)]

        class Exchange:
            account_address = 'unused-test-address'
            def __init__(self): self.info=Info()
            def update_leverage(self,*a): h.calls.append(('leverage',a)); return {'status':'ok'}
            def market_open(self,name,buy,sz,px=None,slippage=.01,cloid=None):
                return h.market('spot' if name=='@142' else 'open',name,buy,sz,cloid.to_raw())
            def market_close(self,name,sz,px=None,slippage=.01,cloid=None):
                return h.market('close',name,h.net<0,sz,cloid.to_raw())
            def order(self,name,buy,sz,limit_px,order_type,reduce_only,cloid):
                h.calls.append(('stop',sz,limit_px))
                assert h.store.load().pending_stop['submitted'] is True
                oid=9000+len(h.calls)
                if h.fail != 'invisible_stop':
                    h.add_stop(oid,limit_px,sz,cloid.to_raw())
                return h.response({'resting':{'oid':oid}})
            def cancel(self,name,oid):
                h.calls.append(('cancel',oid))
                if h.fail=='cancel': raise TimeoutError('cancel timeout')
                h.orders=[o for o in h.orders if o['oid']!=oid]
                return {'status':'ok'}
        self.client=HyperliquidHodlClient(exchange=Exchange())
        self.info=self.client.exchange.info
        self.account=HyperliquidAccountMonitor(self.info,'unused-test-address')
        monkeypatch.setattr(time,'time',lambda:self.now/1000)
        monkeypatch.setattr(time,'sleep',lambda _:None)
        import bot.live_engine as le
        def signals(*a, **kw):
            if self.fail=='candles': raise TimeoutError('candles unavailable')
            return self.history or [self.signal()]
        monkeypatch.setattr(le,'load_market_signals',signals)
        self.seed()

    @staticmethod
    def response(status): return {'status':'ok','response':{'data':{'statuses':[status]}}}

    def signal(self):
        return MarketSignal(self.now//BAR*BAR-BAR,self.prev,self.close,100000.,100000.,self.price)

    def seed(self, hedged=False, **fields):
        self.net=-self.spot if hedged else self.spot
        state=BotState(strategy=StrategyState(state='HEDGED' if hedged else 'NAKED_LONG',
            naked_entry=100000.,hedge_entry=100000. if hedged else 0.,hedge_low=100000. if hedged else 0.),
            last_bar_ms=self.now//BAR*BAR-2*BAR, effective_ms=self.now-DAY)
        state=replace(state,**fields)
        self.store.save(state)
        return state

    def add_stop(self,oid=555,px=95000.,qty=None,cloid=None,kind='Stop Market'):
        qty=self.net if qty is None else qty
        order=dict(coin='BTC',oid=oid,side='A',reduceOnly=True,orderType=kind,isTrigger=True,
                   triggerPx=str(px),sz=str(qty),cloid=cloid)
        self.orders.append(order)
        self.statuses[str(oid)]={'status':'order','order':{'status':'open','order':order}}
        if cloid:self.statuses[cloid]=self.statuses[str(oid)]

    def protect(self):
        self.add_stop()
        state=self.store.load()
        state.long_stop_oid,state.long_stop_trigger,state.long_stop_qty=555,95000.,self.net
        self.store.save(state)

    def stop_fill(self,qty,oid=555,px=95000.,terminal='filled'):
        self.net=round(self.net-qty,8)
        self.orders=[o for o in self.orders if o['oid']!=oid]
        self.fill(oid,'BTC','A',qty,px)
        self.statuses[str(oid)]={'status':'order','order':{'status':terminal,'order':{'coin':'BTC','side':'A','oid':oid}}}

    def fill(self,oid,coin,side,qty,px):
        self.fills.append(dict(oid=oid,coin=coin,side=side,sz=str(qty),px=str(px),time=self.now,
                              tid=len(self.fills)+1,fee='0',feeToken='USDC'))

    def market(self,leg,coin,buy,qty,cloid):
        journal=self.store.load().pending_transition
        row=journal['orders'][-1]
        assert row['cloid']==cloid and row['submitted'] is True
        self.calls.append((leg,qty,cloid))
        if self.fail=='before_market':raise TimeoutError('unknown POST result')
        filled=round(qty*(self.partial.pop(0) if self.partial else 1.),8)
        px=self.close_prices.pop(0) if leg=='close' and self.close_prices else self.price
        if leg=='spot':
            self.spot=round(self.spot+filled,8)
            self.cash-=filled*px
        else:
            old=self.net
            self.net=round(self.net+(filled if buy else -filled),8)
            if leg=='open':
                self.entry=px if old==0 else (abs(old)*self.entry+filled*px)/(abs(old)+filled)
        oid=1000+len(self.calls)
        self.fill(oid,coin,'B' if buy else 'A',filled,px)
        detail={'status':'order','order':{'status':'filled','order':dict(coin=coin,side='B' if buy else 'A',oid=oid,cloid=cloid)}}
        self.statuses[cloid]=self.statuses[str(oid)]=detail
        if self.fail=='after_'+leg:raise TimeoutError('accepted '+leg+' response lost')
        if self.fail=='post_read':self.read_failures=6
        return self.response({'filled':dict(oid=oid,totalSz=str(filled),avgPx=str(px))})

    def run(self):
        from bot.state_engine import run_once
        return run_once(str(self.config_path),execute=True,client=self.client,account=self.account,now_ms=self.now)

    def market_calls(self):return [c for c in self.calls if c[0] in ('open','close','spot')]
