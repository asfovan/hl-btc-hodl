"""额外 HL ETH 永续逢跌做多 Overlay 腿 —— 纯函数状态迁移（无 IO）。

与 base 状态机(strategy/state_machine.py)正交:overlay 腿是「维护 resting maker 单 + 每 tick 对账
真实 fill」的独立子系统(编排在 bot/overlay_leg.py)。本模块只做**状态数学**、不含 USD PnL(PnL 在
bot/overlay_leg.py 的 realized_usd 字段),这样纯函数可被 binance-backtest 对拍复用。

机制（首轮灰度候选，见本仓主文档 §3）：
  - FLAT:维护高水位锚点 anchor;价格跌破 `anchor×(1−drop)` 开多。
  - LONG:TP1/TP2/TP3 = 入场价上方 `1R/1.5R/2R`(R=drop),分批 50/25/25;
    SL = `入场×(1−sl)` 平全部(SL 优先于 TP);平仓后锚点重置、再跌一个 drop 重开。

HL 注：历史字段名 ``contracts_*`` 保留作状态文件兼容，实际表示 ETH perp 数量，由 ETH
``szDecimals`` 粒度约束。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import List, Tuple


class OverlayState(str, Enum):
    FLAT = "FLAT"     # 空仓:挂 1 张 maker 限价买 @ anchor×(1−drop)
    LONG = "LONG"     # 持仓:挂 3 张 maker 限价卖(TP)+ 1 张 stop-market(SL)


@dataclass(frozen=True)
class OverlayParams:
    drop_trigger: float                                  # 回撤触发(0.10)
    mult: float                                          # ETH 名义 = mult × UBTC数量 × BTC价格
    sl: float                                            # 止损(0.05)
    tp_ladder: Tuple[float, ...] = (1.0, 1.5, 2.0)       # TP 价位 = 入场×(1+drop×m)
    tp_splits: Tuple[float, ...] = (0.5, 0.25, 0.25)     # 分批 50/25/25

    def __post_init__(self) -> None:
        if not 0.0 < self.drop_trigger < 1.0:
            raise ValueError(f"drop_trigger 须在 (0,1),当前 {self.drop_trigger}")
        if self.mult <= 0.0:
            raise ValueError(f"mult 须 > 0,当前 {self.mult}")
        if not 0.0 <= self.sl < 1.0:
            raise ValueError(f"sl 须在 [0,1),当前 {self.sl}")
        if len(self.tp_ladder) != len(self.tp_splits):
            raise ValueError("tp_ladder 与 tp_splits 长度须一致")
        if abs(sum(self.tp_splits) - 1.0) > 1e-9:
            raise ValueError(f"tp_splits 之和须为 1.0,当前 {sum(self.tp_splits)}")


@dataclass
class OverlayLeg:
    """ETH Overlay 本地路径状态；真值源为 HL 主账户 ETH 仓位与订单。"""
    state: OverlayState = OverlayState.FLAT
    anchor: float = 0.0                # 高水位锚点(FLAT 时随价上移)
    entry_px: float = 0.0
    notional_usd: float = 0.0          # 开仓总名义 USD
    contracts_open: float = 0.0        # 开仓总张数
    contracts_remaining: float = 0.0   # 剩余未平张数
    tp_done: int = 0                   # 已成交 TP bitmask(bit0=TP1, bit1=TP2, bit2=TP3)
    realized_btc: float = 0.0          # 本回合已实现 BTC(诊断,reset 清零)


# ------------------------------------------------------------------ 价位(纯函数)
def desired_entry_px(anchor: float, drop_trigger: float) -> float:
    return anchor * (1.0 - drop_trigger)


def desired_tp_pxs(entry_px: float, drop_trigger: float, tp_ladder: Tuple[float, ...]) -> List[float]:
    return [entry_px * (1.0 + drop_trigger * m) for m in tp_ladder]


def desired_sl_px(entry_px: float, sl: float) -> float:
    return entry_px * (1.0 - sl)


def entry_notional(mult: float, shared_btc: float, btc_price: float) -> float:
    """ETH Overlay USD 名义 = ``mult × UBTC 数量 × BTC 市价``。"""
    return mult * shared_btc * btc_price


def tp_leg_contracts(contracts_open: float, tp_splits: Tuple[float, ...],
                     lot_sz: float = 1.0) -> List[float]:
    """把开仓总张数按 50/25/25 切成各 TP 档张数,前 n−1 档 floor 到 lotSz、末档吃取整残量,
    保证三档之和 == contracts_open(不丢量)。"""
    if lot_sz <= 0:
        lot_sz = 1.0
    n = len(tp_splits)
    legs: List[float] = []
    allocated = 0.0
    for i, frac in enumerate(tp_splits):
        if i < n - 1:
            c = math.floor((contracts_open * frac) / lot_sz) * lot_sz
            legs.append(c)
            allocated += c
        else:
            legs.append(round(contracts_open - allocated, 10))
    return legs


# ------------------------------------------------------------------ 状态迁移(原地改 leg)
def on_anchor_update(leg: OverlayLeg, price: float) -> None:
    """FLAT 时高水位锚点:anchor = max(anchor, price)。LONG 时不动锚点。"""
    if leg.state == OverlayState.FLAT and price > leg.anchor:
        leg.anchor = price


# 本模块只管 position(state/anchor/entry/notional/contracts/tp_done)；USD PnL、fee、funding
# 由编排/回测层记录，不以本地状态替代交易所真值。
def on_entry_fill(leg: OverlayLeg, entry_px: float, notional_usd: float, contracts: float) -> None:
    """入场 maker 买单成交:进 LONG。"""
    leg.state = OverlayState.LONG
    leg.entry_px = entry_px
    leg.notional_usd = notional_usd
    leg.contracts_open = contracts
    leg.contracts_remaining = contracts
    leg.tp_done = 0


def on_tp_fill(leg: OverlayLeg, idx: int, contracts: float) -> None:
    """第 idx 档(0-based)TP 成交:减剩余张、标 bit。若剩余归零→reset 由调用方触发。"""
    leg.contracts_remaining = round(leg.contracts_remaining - contracts, 10)
    leg.tp_done |= (1 << idx)


def on_sl_fill(leg: OverlayLeg) -> None:
    """SL 触发平全部剩余(SL 优先于 TP)。剩余清零;reset 由调用方触发。"""
    leg.contracts_remaining = 0.0


def on_reset(leg: OverlayLeg, price: float) -> None:
    """一回合结束(三 TP 走完 或 SL 触发):回 FLAT,锚点重置为当前价、再跌一个 drop 重开。"""
    leg.state = OverlayState.FLAT
    leg.anchor = price
    leg.entry_px = 0.0
    leg.notional_usd = 0.0
    leg.contracts_open = 0.0
    leg.contracts_remaining = 0.0
    leg.tp_done = 0


def is_flat(leg: OverlayLeg) -> bool:
    return leg.state == OverlayState.FLAT
