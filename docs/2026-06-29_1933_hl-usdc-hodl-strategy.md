# HL USDC-HODL 主策略文档 v0

> 状态：**主文档已落地 / 待专属回测**（2026-06-29 19:33 CST）。本仓目标是把 `btc-hodl unhedge_2x`
> 的核心结构迁移成 **USDC 账户版**：保留 BTC 底仓，用永续多/空作为 overlay；不是继续沿用
> `hl-btc-lever` 的 V-D `LEVERED↔FLAT` 纯 U 本位状态机。
>
> 计价口径：主指标暂定 **BTC 库存增长**，同时强制输出 U 本位 NAV / U-MDD / 负债率 / 强平风险。
> 时区：数据 UTC；用户阅读按北京时间（UTC+8）。
>
> 本文是 `hl-usdc-hodl` 仓当前主策略指引。调参纪律：任何参数或执行机制上线前，必须先回 `/home/asfos/projects/binance-backtest` 新增专属回测；
> 本文不能把 `btc-hodl` 或 `hl-btc-lever` 的历史数值直接当成本仓生产结论。

---

## 0. 一句话定义

**用 USDC 账户持有 BTC 底仓，进攻期在底仓上叠一条固定数量 1x BTC 永续多腿；防御期不卖 BTC，
而是平多腿并开全额永续空对冲，空单利润买回 BTC。**

目标不是做一个更复杂的 V-D，而是做：

```text
spot BTC + fixed 1x perp long  <->  spot BTC + full perp short
```

而不是：

```text
2x perp long  <->  0x USDC flat
```

---

## 0.1 当前裁决表

| 类别 | 方案 | 状态 | 形态 | 核心口径 | 裁决 |
| --- | --- | --- | --- | --- | --- |
| 旧参照 | `hl-btc-lever V-D` | 已有独立仓 | `2x perp long ↔ FLAT USDC` | U 本位 NAV | 不直接改；作为对照基线 |
| 来源策略 | `btc-hodl unhedge_2x` | OKX/btc-hodl 仓已有 | `spot BTC + 1x long ↔ spot BTC + short` | BTC 本位 | 作为结构蓝本 |
| 本仓目标 | `hl-usdc-hodl` | **新建 / 待回测** | `spot BTC/UBTC + fixed 1x long ↔ spot BTC/UBTC + short` | BTC 库存 + U 风控 | 本文定义的待验证主线 |
| 不采纳 | V-D 只把 FLAT 改名 HEDGED | - | 无 BTC 底仓收割 | 混淆口径 | 不做 |
| 不采纳 | 纯 perp 模拟 spot 底仓 | - | long perp 当底仓 | funding/强平路径不同 | 仅可作临时仿真，不作生产目标 |

主判断：

- `FLAT` 与 `HEDGED` 只有**净 delta 约 0**这一点相似；资产结构和复利路径完全不同。
- 本仓必须有真实 BTC/UBTC 底仓，否则无法复刻 `btc-hodl unhedge_2x` 的“空单收割买币”收益链。
- `NAKED_2X` 不做 `hl-btc-lever` 的 1h 恒定杠杆再平衡；额外多腿是固定 BTC 数量，直到下一次状态切换。
- 当前没有生产赢家数值。`48.82x`、`65.59x U`、`9.87x BTC` 等历史数值只能作为结构动机和回测对照，不是本仓结论。

---

## 1. 目标函数

本仓同时看两套指标，但优先级不同：

| 指标 | 用途 | 说明 |
| --- | --- | --- |
| 期末净 BTC | 主目标 | `spot_btc + cash / price + perp_pnl / price`，衡量是否真正囤到更多 BTC |
| U 本位 NAV | 风险约束 | 衡量账户真实权益和回撤，避免“币多但资不抵债” |
| U-MDD | 强制风控 | `unhedge_2x` 类策略可以有 45%-60% 级别 U 回撤，必须显式披露 |
| 负债 / 现货市值 | 爆仓路径 | USDC 债务或保证金亏损不能超过底仓承载能力 |
| 强平距离 | 尾部风险 | 只看收盘会低估急跌风险，回测必须用 low 做盘中校验 |

原则：

- **BTC 库存增长是收益目标**。
- **U 本位 NAV 是生存约束**。
- 如果 BTC 增长来自不可承受的负债或强平尾部，不得上线。

---

## 2. 状态机

### 2.1 状态图

```text
默认 NAKED_2X
  spot BTC 底仓不卖
  + fixed-size 1x BTC perp long overlay
  ≈ 2x 多头

  ├─ A: 价格下穿日线 EMA21
  └─ B: 从 naked_entry 续跌 naked_stop
        ↓
     平 perp long
     开 full-size perp short
        ↓

HEDGED
  spot BTC 底仓不卖
  + full-size BTC perp short
  净 delta ≈ 0

  ├─ TP: 从 short_entry 下跌 tp%
  │      平空，空单利润买 BTC，开 fixed 1x long → NAKED_2X
  │
  └─ SL: 从 hedge_low 反弹 sl%
         平空，结算盈亏，开 fixed 1x long → NAKED_2X
```

### 2.2 动作定义

| 动作 | 执行语义 | 结果状态 |
| --- | --- | --- |
| `TO_HEDGE` | 平固定多腿；开与现货 BTC 等额的空腿 | `HEDGED` |
| `TO_NAKED_TP` | 平空；若有正现金利润则买 BTC；按现货 BTC 数量开 1x 多腿 | `NAKED_2X` |
| `TO_NAKED_SL` | 平空；结算盈亏；按现货 BTC 数量开 1x 多腿 | `NAKED_2X` |
| `HOLD` | 只更新状态锚点，不调仓 | 当前状态 |

### 2.3 与 V-D 的核心区别

| 项 | `hl-btc-lever V-D` | `hl-usdc-hodl` |
| --- | --- | --- |
| 进攻态 | 恒定 `2x` 永续多 | 现货 BTC + 固定数量 1x 永续多 |
| 防御态 | 全 USDC，`0x` | 现货 BTC + 全额空，净 `0x` |
| 下跌收益 | FLAT 只是避跌 | 空单赚钱，可买 BTC |
| 再平衡 | 1h 调回 `2.0×equity` | 不做恒定杠杆再平衡 |
| 费用结构 | 高频再平衡 + 多头 funding | 状态切换换手 + 多/空 funding |
| 目标 | U NAV | BTC 库存，U 风控 |

---

## 3. 参数

首版沿用 `btc-hodl unhedge_2x` 的锁定参数作为待验证起点：

| 参数 | 起点值 | 含义 | 状态 |
| --- | ---: | --- | --- |
| base 周期 | 15m | 状态机评估和执行粒度 | 待回测确认 |
| EMA 周期 | 1d | 下穿触发对冲 | 待回测确认 |
| TP | 4% | HEDGED 期空单下跌收割 | 待回测确认 |
| SL | 3% | HEDGED 期从最低点反弹摘对冲 | 待回测确认 |
| naked_stop | 5% | NAKED_2X 续跌保护 | 待回测确认 |
| long_overlay_mult | 1.0 | 现货 BTC 等额多腿 | 待回测确认 |
| rebalance | off | 不做恒定杠杆再平衡 | 设计约束 |

注意：

- `long_overlay_mult=1.0` 表示 `spot 1x + perp long 1x ≈ 2x`。
- 如果未来要扫 `0.5/1.0/1.5` 多腿倍率，应作为新策略族，不能混入当前 `unhedge_2x` 镜像口径。
- 任何参数变更先在 `binance-backtest` 跑跨窗，不在本仓直接调参。

---

## 4. 风险与命门

### 4.1 真实 BTC/UBTC 底仓是前提

如果只用永续多模拟现货底仓，会出现三个问题：

- 底仓也要付 funding，和现货 BTC 的零 funding 不一致。
- 底仓有强平风险，不再是“现货永不卖”。
- HEDGED 期无法自然表达“现货 + 空单”的库存收割。

因此生产目标必须是：

```text
真实 spot BTC/UBTC 底仓 + BTC perp overlay
```

纯 perp 版本只能作为临时仿真，不可直接当生产。

### 4.2 负债 / 保证金风险

`unhedge_2x` 类策略的高收益来自进攻暴露，风险也更像杠杆腿：

- 多腿下跌会造成 U 本位亏损。
- 空腿反弹摘对冲会实现亏损。
- funding 和手续费是真实磨损。
- 若采用统一账户/组合保证金，必须确认现货 BTC 与永续 BTC 是否同 risk unit 抵扣。

最低风控要求：

| 风控 | 要求 |
| --- | --- |
| `max_debt_ratio` | 初始沿用 `0.60`，只挡加注，不主动卖币 |
| 强平检查 | 用每根 low 做盘中校验 |
| funding | 真实计入，不得当作 edge |
| 切回防御 | 平多腿必须先完成，再补空 |
| 切回进攻 | 平空后利润买 BTC，再开多腿 |

### 4.3 深熊不是自动解决项

`btc-hodl base` 在深熊能靠空单收割囤币；`unhedge_2x` 因带多腿，深熊会成为最难窗口之一。

因此本仓必须在报告中同时列：

- 全程（含 W6 / 深熊）
- EX_W6（人工避深熊）
- 各 regime 独立收益和 U-MDD
- 人工切换失败时的损失

---

## 5. 回测计划

必须新增专属回测，而不是复用 `hl-btc-lever V-D` 或直接搬 `btc-hodl` 数字。

### 5.1 基准组

| 组 | 口径 | 目的 |
| --- | --- | --- |
| BTC 1x | 买入并持有 BTC | 裸持基准 |
| `hl-btc-lever V-D` | `2x perp ↔ FLAT` | 旧杠杆腿对照 |
| `btc-hodl unhedge_2x A` | 收盘·次开 | 结构蓝本对照 |
| `btc-hodl unhedge_2x B-split` | 盘中平多、下一拍补空 | 当前生产语义对照 |
| `hl-usdc-hodl A` | 收盘·次开 | 本仓基础口径 |
| `hl-usdc-hodl B-split` | 平多盘中、补空下一拍 | 本仓候选生产口径 |

### 5.2 必须输出

| 指标 | 要求 |
| --- | --- |
| 期末净 BTC | 主指标 |
| 期末 U NAV | 必须列 |
| 最大 U NAV | 识别峰值幻觉 |
| U-MDD | 必须列 |
| BTC 本位 MDD | 可选但建议 |
| 最深负债率 | 必须列 |
| 强平标记 | 全/折扣现货口径都列 |
| funding / fee | 分开列 |
| 开平多、开平空次数 | 必须列 |
| W0-W6 分窗 | 必须列 |

### 5.3 初始报告建议

建议在 `binance-backtest` 新增：

- `scripts/hl_usdc_hodl_unhedge2x_ab.py`
- `docs/backtest-result/YYYY-MM-DD_HHMM_hl-usdc-hodl-unhedge2x-ab.md`

第一版只跑：

```text
start=2023-01-09
base=15m
EMA=1d
TP=4%
SL=3%
naked_stop=5%
long_overlay_mult=1.0
A 收盘·次开
B-split
```

---

## 6. 执行层边界

当前仓库只实现了纯状态机和 report-only 骨架。生产执行层必须解决以下问题后才能接 mainnet：

| 问题 | 要求 |
| --- | --- |
| spot BTC/UBTC 下单 | 能买入并持有底仓，且状态机不主动卖底仓 |
| perp long overlay | NAKED_2X 期开固定数量多腿 |
| perp short hedge | HEDGED 期开全额空腿 |
| reduce-only 保护 | naked_stop 盘中优先平多腿 |
| split watcher | 多腿确认归零后再补全额空 |
| 账户 NAV | spot + perp + cash 不重复、不漏计 |
| 风险抵扣 | 确认 HL/统一账户下 spot 与 perp 的保证金抵扣机制 |
| 灰度验收 | 小额触发一次平多、补空、平空、开多全链路 |

### 6.1 为什么不能直接复用 `hl-btc-lever`

`hl-btc-lever` 现有执行层假设：

- 只有一个 BTC 永续净持仓。
- `LEVERED` 是 long，`FLAT` 是无仓。
- 1h 要再平衡到 `2.0×equity`。
- naked_stop 是单腿 reduce-only 平多后进入 FLAT。

本仓需要：

- spot BTC 底仓和 perp overlay 同时存在。
- perp 可在 long 与 short 之间切换。
- 不做恒定杠杆再平衡。
- naked_stop 平多后还要进入 HEDGED，补空不是 FLAT。

因此只能复用部分 HL 账户读取、取整、下单原语，不能复用 V-D 状态机。

---

## 7. 当前仓库状态

已落地：

- `strategy/state_machine.py`：纯状态机。
- `strategy/models.py`：状态、动作、参数模型。
- `bot/state_store.py`：状态持久化。
- `bot/state_engine.py`：report-only scaffold。
- `tests/`：状态机和状态存储测试。

未落地：

- HL spot/UBTC 下单。
- perp long/short overlay 执行。
- split watcher。
- 专属回测。
- 灰度验收。
- cron/mainnet。

当前纪律：

1. 先回测，再写执行层。
2. 先 report-only，再小额灰度。
3. 未明确批准前，不接 cron，不切 `execution_target: mainnet`。

---

## 8. 参考来源

- `/home/asfos/projects/btc-hodl/docs/btc_hodl_hedge_strategy.md`
- `/home/asfos/projects/btc-hodl/docs/backtest-result/2026-06-22_btc_hodl_vd_aligned_20230109_codex.md`
- `/home/asfos/projects/binance-backtest/docs/2026-06-27_btc-hodl_vs_hl-lever_return_comparison.md`
- `/home/asfos/projects/binance-backtest/docs/backtest-result/2026-06-27_btc-hodl_unhedge2x_intrabar-SPLIT_20230109_aligned.md`
- `/home/asfos/projects/hl-btc-lever/docs/2026-06-21_2231_btc-vd-cycle-summary-codex.md`
- `/home/asfos/projects/hl-usdc-hodl/docs/2026-06-29_1929_hl-usdc-hodl-bootstrap.md`
