# HL BTC-HODL 策略规范 v2（unhedge_2x split + ETH 1.0x/SL5）

> 状态：**BTC 主状态机为 unhedge_2x split；ETH Overlay 恢复原始 1.0x SPOT BTC 定义，使用 10x cross / SL5**。
> 当前生产为 `unhedge_2x split + ETH 1.0x/SL5`：ETH 仅 NAKED_LONG 新入场，split watcher 启用。
>
> 计价口径：**BTC 本位优先**；USD NAV、回撤、借款与账户级强平风险是生存约束。
> 策略信号中的 `1d` 固定按 **UTC 00:00** 切日；Dashboard、Telegram 与人工阅读使用
> **HKT/UTC+8** 显示。显示时区不得反向改变信号日界。
>
> 本文是 `hl-btc-hodl` 仓唯一权威策略文档。第 3 章及以后必须在
> `/home/asfos/projects/binance-backtest` 产生对应回测证据后逐步补充；顶部赢家表只汇总已有可复现证据，
> 并严格区分“生产基线”“灰度赢家”和“长期生产赢家”。ETH Overlay 的工程提案见
> [`2026-07-16_1640_eth_overlay_pm_dev_plan.md`](2026-07-16_1640_eth_overlay_pm_dev_plan.md)，
> 该提案不覆盖本文与 `AGENTS.md` 的现行生产基线。

## 开篇：Hyperliquid BTC 抵押、LTV 与清算阈值（2026-07-17 核定）

必须先区分当前生产的 Unified Account 与未来可能启用的 Portfolio Margin（PM）：

- **当前生产仍是 `unified`，不是 PM**。bot 实际持有的是 `UBTC/USDC` 现货；永续 cross 保证金来自
  共享 USDC。当前模式下 UBTC 不直接作为 BTC/ETH 永续的抵押品，因此就“UBTC 直接抵押永续”而言，
  当前有效抵押率为 **0%**。不得因账户里有 UBTC 就减少 `usdc_reserve_ratio` 或扩大永续仓位。
- **只有迁移 PM 且该 BTC spot 被实时账户元数据确认属于 eligible BTC collateral 后**，才可使用 HL
  官方 BTC 借贷参数。官方文档使用名称 `BTC`；不能仅凭 `HBTC`/`UBTC` 的展示名称推定已经具备 PM
  抵押资格。
- **PM 的 BTC 最大借款 LTV 为 50%**：`LTV=0.5`，即 `$100` 合格 BTC 抵押品最多支持约 `$50`
  自动借款。LTV 是开单/借款上限，不是抵押品按 50% 永久计价，也不是清算触发点。
- **BTC 清算阈值为 75%**：HL 明确定义
  `liquidation_threshold = 0.5 + 0.5×LTV`，故 BTC 为 `0.5+0.5×0.5=0.75`。
  75% 不是“可借 75%”；它是在 50% 初始借款上限与清算之间留下的缓冲。简化示例中，`$100` BTC
  借 `$50` 后，若债务不变而 BTC 跌到约 `$66.67`，则 `50/66.67≈75%`。
- **实际 PM 清算仍是全账户公式**：账户在 `portfolio_margin_ratio>0.95` 时进入可清算状态，计算同时包含
  cross perp 维持保证金、各资产借款本金与利息、其他仓位 PnL、borrow/supply cap、oracle price 和
  `min_borrow_offset=20 USDC`。因此 75% 只能称为 BTC 的 liquidation threshold，不能单独当作账户强平线。
- **不能把 HL 75% 与 OKX 98% 直接等同**：OKX 98% 是抵押价值 `discountRate`；HL 50% 是借款 LTV，
  75% 是清算阈值，字段和用途不同。若仅作压力测试，可把 75% 理解为 BTC 对清算价值的保守折算代理，
  但实盘必须以 HL 的完整 portfolio margin snapshot 为准。

官方依据：<https://hyperliquid.gitbook.io/hyperliquid-docs/trading/portfolio-margin>。
在 PM 资格、账户模式、BTC eligibility 和真实 snapshot 全部验收前，本仓继续执行当前 unified/USDC
保证金纪律，不得提前把 UBTC 当作 75% 抵押品。

---

## 0. 一句话定义（北极星）

**默认持有 UBTC 现货 + 等额 BTC 永续 LONG；BTC 下跌信号触发时，先平 LONG 再用 BTC 永续 SHORT 对冲现货，
平 LONG 或 SHORT 后的可用正 USDC 在保留保证金后继续买回 UBTC，现货不因正常状态切换卖出。目标是在账户长期存活的前提下，最大化
剔除外部现金流后的期末真净 BTC。**

`hl-btc-hodl` 的 BTC 生产逻辑使用 `unhedge_2x split`：`NAKED_LONG` 为 UBTC + BTC LONG，
`HEDGED` 为 UBTC + BTC SHORT。ETH Overlay 是同一主账户内、使用 ETH perp 的额外进攻腿。

策略接受较深的 USD 本位浮亏，并以“账户总体不会爆仓、深熊由人工识别和去风险”为重要运行假设。
这是一项明确的尾部风险选择，不代表交易所强平风险消失，也不允许在数据、真仓或订单状态不可信时继续加仓。

### 0.1 赢家总表（2026-07-16）

> 口径：BTC 主引擎固定为 `base=15m / UTC 1d EMA21 / TP4% / SL3% / naked_stop5%`；ETH Overlay
> 分别叠加在 base 与 `unhedge_2x split` 上扫描 `drop={10%,15%,20%} × mult={0.10,0.25,0.50,1.00} × SL={off,5%}`，
> 四窗全部独立冷启动、左闭右开。主指标为扣除手续费、滑点、funding 与其他腿盈亏后的期末真净 BTC。

> **指标勿跨仓混用：**`btc-hodl` 赢家表中的 `NOBEAR 5.19x BTC / EX_W6 11.88x BTC / 78.9x U`
> 属于 `unhedge_2x + BTC inverse Overlay`；本表属于 **HL 的 BTC 主策略 + ETH linear Overlay**。

| 方案 | 结果摘要 | 关键风险 | 定位 |
| --- | --- | --- | --- |
| BTC `base` | NOBEAR `1.53x BTC / 2.84x U`；EX_W6 `1.39x BTC / 9.23x U`；全窗 U-MDD `−34.4%` | W6_ONLY `1.43x BTC / 0.80x U` | BTC 基线 |
| `base + ETH 0.10x/SL5` | NOBEAR `1.56x BTC / 2.90x U`；EX_W6 `1.42x BTC / 9.46x U`；全窗 U-MDD `−33.9%` | W6_ONLY vs base `−0.9%`；最坏 PM ratio `60.04%` | 历史生产对照 |
| `unhedge_2x split` | NOBEAR `4.47x BTC / 8.32x U`；EX_W6 `9.87x BTC / 65.59x U`；全窗 U-MDD `−63.0%` | W6_ONLY `0.96x BTC / 0.53x U`；最坏 PM ratio `104.12%`；2022 资不抵债 | 当前 BTC 基座 |
| `unhedge_2x split + ETH 0.10x/SL5` | NOBEAR `4.53x BTC / 8.43x U`；EX_W6 `10.10x BTC / 67.08x U`；全窗 U-MDD `−63.0%` | W6_ONLY `0.95x BTC / 0.53x U`；最坏 PM ratio `100.70%`；2022 资不抵债 | 历史灰度回测候选 |
| `unhedge_2x split + ETH 1.0x/SL5` | 恢复兄弟仓与本仓初版 Overlay 的 `1.0 × SPOT BTC市值` sizing | ETH 专项回测已证明 1.0x 尾部显著高于 0.10x；生产继续由真实 unified ratio、USDC reserve 与人工深熊 gate 约束 | **当前生产（2026-07-17 用户定档）** |

当前生产以 `AGENTS.md` P0 为准。§3.2 的保证金与 2022 深熊结果是已知尾部风险，不因上线而失效。

---

## 1. 目标函数：BTC 本位优先，账户生存为硬约束

### 1.1 指标优先级

1. **主指标：期末真净 BTC。**评价的是账户净权益在扣除负债、资金费、手续费、滑点和其他资产盈亏后，
   按期末 BTC 价格折算出的 BTC 数量，不是只看 UBTC 现货余额。
2. **基准：同额本金裸持 BTC。**策略必须与相同起点、相同外部现金流的裸持结果比较。
3. **次指标：USD NAV 与 U-MDD。**它们不凌驾于 BTC 本位目标，但用于披露持仓路径、深熊损失和人工
   介入难度。
4. **成本指标：**BTC/ETH funding、交易费、滑点、USDC borrow 与利息必须进入净结果，不能只报告毛收益。
5. **生存指标：**统一账户与未来 PM 账户必须分别报告维护保证金、抵押折扣、最坏保证金率、跳空缓冲和
   是否发生账户级清算。

“UBTC 数量没有减少”不等于策略没有回撤。负 USDC、永续浮亏、funding 与 ETH/BTC 相对表现都会使
**真净 BTC**下降；因此不得用现货币数替代账户净值。

### 1.2 外部现金流口径

实盘充值、提现、手动买卖和账户间划转不得被算成策略收益。回测与 Dashboard 至少应同时保留：

- 原始账户净值；
- 外部现金流台账；
- 剔除现金流后的 BTC 本位收益；
- 可跨不同本金比较的时间加权收益率（TWR）或等价规范化指标。

补充 USDC 只会增加安全缓冲，不会自动证明策略盈利；迁移 PM 也只是改变抵押与清算模型，不改变收益归因。

### 1.3 风险哲学与不可混淆的边界

- 现货底仓不因正常状态切换或普通浮亏自动卖出。
- 当前 `unhedge_2x split` 用 BTC SHORT 做阶段性保护；它不是永久空仓，也不是现货止损。
- 对高波动增强腿的基本假设是“整个共享保证金账户能够承受波动”，而不是给单腿配置 isolated 小金库。
- ETH Overlay 采用同一主账户 unified/cross；达到资格并完成专门验收后才考虑 PM。
- 普通风险阈值原则上只冻结**新增风险**并告警，不因短时浮亏自动砍掉已有长期仓位。
- 人工避深熊是策略运行域假设，必须在回测中测试人工响应延迟；它不能被写成无延迟、无成本的理想信号。
- 数据断档、网络超时、余额未知、真仓冲突或订单终态未知属于执行安全问题，必须 fail-closed；“跌了死扛”
  不能被解释为允许盲目下单、重复下单或错误加仓。

`naked_stop` 是从裸多切换到对冲态的保护入场信号；HEDGED 态的 `SL` 是从阶段低点反弹后摘掉空头的
反转确认。二者都不是卖出现货的传统止损。ETH Overlay 是否保留独立策略 SL，则必须由组合回测裁决。

---

## 2. 状态机

### 2.1 BTC unhedge_2x split 主状态机（当前生产）

锁定输入口径：

| 参数 | 当前值 | 语义 |
| --- | ---: | --- |
| base bar | `15m` closed candle | 信号判断只使用已收盘 K 线 |
| EMA | `UTC 1d EMA21` | UTC 00:00 切日，向 15m 对齐 |
| HEDGED TP | `4%` | 自 `hedge_entry` 下跌 4% 摘对冲 |
| HEDGED SL | `3%` | 自对冲期最低 15m 收盘反弹 3% 摘对冲 |
| NAKED stop | `5%` | 自 `naked_entry` 下跌 5% 进入对冲 |
| intrabar split | `true` | reduce-only stop 平 LONG 后由 split watcher 确认 filled 再补 SHORT |

状态转换：

```text
NAKED_LONG
  仓位：UBTC spot + BTC LONG≈spot
  │
  ├─ A：上一根 15m close ≥ 当时 EMA21，当前 close < 当前 EMA21
  └─ B：当前 close ≤ naked_entry × 0.95
         ↓ HEDGE
         平 BTC LONG；按真实 free USDC 买 UBTC；开 BTC SHORT ≈ 当前 UBTC

HEDGED
  仓位：UBTC spot + BTC SHORT≈spot
  │
  ├─ TP：当前 close ≤ hedge_entry × 0.96
  └─ SL：当前 close ≥ hedge_low × 1.03
         ↓ UNHEDGE
         平 BTC SHORT；按真实 free USDC 买 UBTC；开 BTC LONG ≈ 当前 UBTC

NAKED_LONG
```

`hedge_low` 只由 HEDGED 期间的已收盘 15m close 更新。`HEDGE` 与 `UNHEDGE` 必须依据当前交易所真仓
执行和验收；历史断档信号不得按当前价格补演。

### 2.2 split 执行语义

`unhedge_2x split` 中的 **split 是执行方式，不是仓位减半或拆账户**：

```text
NAKED_LONG：UBTC spot 1x + BTC perp LONG 1x
盘中触发 naked_stop 5%
  ① reduce-only 条件单先平 BTC LONG
  ② watcher 确认真仓 LONG=0
  ③ 再开 BTC SHORT≈UBTC，进入 HEDGED
```

之所以强调 split，是因为交易所无法保证“平多 + 开空”同一时刻、同一价格原子成交。回测使用上述可实盘执行的
两步语义；`B-atomic` 只是理想撮合上界。先确认 LONG 归零再补 SHORT，可避免“残余多仓 + 全额空仓”错配。

### 2.3 ETH Overlay 状态机（当前生产）

ETH Overlay 使用与 BTC perp 不同的 ETH perp，因此不会在交易所层面与 BTC SHORT 净额抵消；但它与
BTC 主状态机共享同一个账户权益和保证金池。

```text
FLAT
  维护 ETH 高水位 anchor
  │
  └─ ETH 跌至 anchor × (1 - drop_trigger)
         ↓ ENTRY（仅在主引擎 heartbeat、行情、真仓和保证金 gate 全部通过时）

LONG
  ETH perp LONG
  ├─ 按 TP ladder 分批退出
  ├─ 策略 SL 退出（候选 A）
  └─ 无 SL、继续持有（候选 B）
         ↓ 仓位归零并重置 anchor

FLAT
```

状态机参数为 `drop_trigger=10%`、`mult=1.0`、`SL=5%`、TP=`1R/1.5R/2R`、
拆分=`50%/25%/25%`，且**只允许 BTC `NAKED_LONG` 时新开 ETH**。`mult=1.0` 表示 ETH
开仓 USD 名义等于真实 SPOT BTC 市值；ETH 数量仍须用该名义除以 ETH 入场价，不能把 BTC 数量直接当成 ETH 数量。
此前 `mult=0.10` 是 ETH 小资金灰度降档，不是原 Overlay 的等价迁移；2026-07-17 用户明确恢复 1.0x。

生命周期边界：

- 不使用独立 ETH 子账户，不使用 isolated margin；当前为同一 unified 主账户 ETH cross。
- 当前使用 unified account；未来 PM 必须通过独立迁移 gate。
- 主引擎未成功运行或 heartbeat 过期时，不允许 ETH 新 entry 或加仓。
- BTC `HEDGED` 时不允许 ETH 新 entry；已存在的 ETH LONG 可以随 BTC 状态变化继续按自身状态机维护。
- heartbeat 故障本身不自动平掉已有 ETH LONG；已有仓如何退出由已定档状态机或人工 kill-switch 决定。
- 账户级风险不足时只拒绝新增风险并告警；订单、仓位或数据不可信时仍须停止交易动作。

### 2.4 组合状态语义

| BTC FSM | ETH FSM | 组合方向 | 当前合法性 |
| --- | --- | --- | --- |
| `NAKED_LONG` | `FLAT` | UBTC + 等额 BTC LONG，约 2x BTC 多头 | **当前生产合法** |
| `HEDGED` | `FLAT` | BTC 方向近似中性 | **当前生产合法** |
| `NAKED_LONG` | `LONG` | 约 2x BTC 多头 + ETH 多头 beta | **当前生产合法** |
| `HEDGED` | `LONG` | BTC 方向近似对冲，但仍有 ETH 多头 beta | **仅已有仓延续合法；禁止此状态新 entry** |

`HEDGED + ETH LONG` 不是全组合 delta-neutral。后续组合回测必须使用 BTC 与 ETH 的真实相关性、beta、
funding、跳空和共同深熊路径，不得把 BTC 的对冲状态错误标记为整个账户已对冲。

### 2.5 已开发边界与仍待实盘裁决的问题

同账户 ETH cross 执行代码已进入生产。已落地的工程边界包括：

- ETH sizing 使用 `1.0 × UBTC数量 × BTC市价` 的 USD 名义，再除以 ETH entry 价；
- 主账户 BTC/ETH 一次逻辑 snapshot，禁止独立子账户、独立凭据和 isolated；
- canonical `unhedge_2x` LONG 已占用的保证金会在下一次平多后释放给 BTC SHORT；ETH entry gate 不重复预留第二份 BTC 保证金；
- 专用 main heartbeat 只由成功 live tick 续租，GAP 立即置 `new_risk_allowed=false` 且不刷新成功时间；
- 只有 heartbeat 新鲜、BTC=`NAKED_LONG`、真实 unified ratio 不高于
  `risk.max_overlay_entry_account_ratio=0.70` 且 USDC 储备通过时才允许 FLAT entry；
- heartbeat/HEDGED/储备门失效时撤 FLAT entry；已有 ETH LONG 只维护 reduce-only TP/SL；
- ETH watcher 与 BTC 主引擎共用账户变更锁；未知/人工 ETH 订单和 ETH SHORT 均 fail-closed；
- 每个 entry/TP/SL 的交易所 OID 持久化归属，累计损益只使用真实 fill 的 `closedPnl - fee`；
  仓位变化缺少 bot-owned fill、成交字段非法或 fee token 不是 USDC 时保持等待，不按当前价格猜测归因；
- production lock 锁定 ETH/main/cross、`mult=1.0`、`leverage=10`、SL5、仅 NAKED 入场；不提供绝对 USD cap，
  仓位完全按 SPOT BTC 市值动态伸缩。

仍待实盘裁决：

- unified 实盘 snapshot 与 PM 官方公式代理的差异，以及实际可用 USDC 对首笔名义的限制；
- 历史 utilization 不可得时，稳定币 borrow 利率高于最低 5% APY 的敏感性；
- supply/borrow cap fallback、交易所真实强平顺序与实时 portfolio margin ratio；
- 人工深熊信号如何下达、已有 ETH LONG 的明确 kill-switch 与恢复条件；
- `unhedge_2x + ETH` 的收益证据已完成并已切换生产；保证金风险持续按 §3.2 监控。

---

## 3. ETH Overlay 回测结果

证据：

- base+ETH：`/home/asfos/projects/binance-backtest/docs/backtest-result/2026-07-16_hl-btc-hodl_eth-overlay_aligned-sweep.md`
- unhedge_2x+ETH：`/home/asfos/projects/binance-backtest/docs/backtest-result/2026-07-16_hl-btc-hodl_unhedge2x-eth-key.md`

BTC/ETH 各使用 UTC `2021-10-01→2026-07-06` 的连续 5m K 线与 funding；主窗口为
`NOBEAR / EX_W6 / FULL_W6 / W6_ONLY`，另测 2022 深熊。所有结果均含手续费、滑点和 funding。

| 名称 | UTC 窗口（左闭右开） | HKT/UTC+8 | 含义 |
| --- | --- | --- | --- |
| `NOBEAR` | `2024-03-01 00:00 → 2025-10-01 00:00` | `2024-03-01 08:00 → 2025-10-01 08:00` | 2024 起的无深熊主窗 |
| `EX_W6` | `2023-01-09 00:00 → 2025-10-01 00:00` | `2023-01-09 08:00 → 2025-10-01 08:00` | **排除 W6** 的长无熊窗，补入 2023 恢复/牛市 |
| `FULL_W6` | `2023-01-09 00:00 → 2026-06-08 00:00` | `2023-01-09 08:00 → 2026-06-08 08:00` | EX_W6 再加上完整 W6 深熊 |
| `W6_ONLY` | `2025-10-01 00:00 → 2026-06-08 00:00` | `2025-10-01 08:00 → 2026-06-08 08:00` | 只测 W6，独立从 1 BTC 冷启动，不继承前期利润垫 |

`W6` 是历史分段中的“第 6 段深熊窗口”，不是 6 周。

`PM ratio·low` 是**盘中最低价 PM 风险代理**：同一根 15m 同时取 BTC low 与 ETH low，按最低价重算
永续盈亏、BTC 抵押折扣和维持保证金，再计算 `维持保证金需求 ÷ 可清算权益`。本报告中 `100%` 表示代理
强平线，`95%` 为预警线；`low` 比只看收盘更保守。它不是 Hyperliquid 实时返回的官方 margin ratio，
最终上线仍须用真实 unified/PM snapshot 对拍。

- 维持保证金需求：`20U offset + BTC perp名义×1.25% + ETH perp名义×2% + USDC负债本金`；
- 可清算权益：`USDC + BTC/ETH永续在low价的PnL + UBTC市值×0.75`。

### 3.1 历史灰度证据：`base + ETH 0.10x/SL5`

| 窗口 | 策略 | 币本位 | U 本位 | U-MDD | ETH腿增量 | PM ratio·low |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| NOBEAR | base | 1.53x (+53%) | +184% | −30.4% | — | 21.63% |
| | base+ETH | 1.56x (+56%) | +190% | −30.8% | **+1.8%** | 18.74% |
| EX_W6 | base | 1.39x (+39%) | +823% | −34.4% | — | 69.11% |
| | base+ETH | 1.42x (+42%) | +846% | −33.9% | **+2.4%** | 60.04% |
| FULL_W6 | base | 1.95x (+95%) | +621% | −34.4% | — | 69.11% |
| | base+ETH | 1.98x (+98%) | +631% | −33.9% | **+1.4%** | 60.04% |
| W6_ONLY | base | 1.43x (+43%) | −20% | −32.2% | — | 14.96% |
| | base+ETH | 1.42x (+42%) | −21% | −32.8% | **−0.9%** | 14.21% |

关键结论：

- 24 格 base+ETH 扫参赢家为 `drop10% / mult0.10 / SL5 / 仅 NAKED 入场`。
- 2022 深熊为 `1.19x BTC / −56% U / U-MDD −63.8%`，相对 base `−5.4%`，PM ratio `25.56%`。
- 无 SL 与 1.0x ETH 在 W6/2022 尾部明显恶化；该结论是当前 1.0x 生产需要持续披露的已知风险。

### 3.2 历史组合证据：`unhedge_2x split + ETH 0.10x/SL5`

BTC 腿在 `unhedge_2x` 下固定采用盘中 naked stop + split 执行；ETH 仍只在 NAKED 新入场。

| 窗口 | 策略 | 币本位 | U 本位 | U-MDD | ETH腿增量 vs split | PM ratio·low |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| NOBEAR | split / ETH off | 4.47x (+347%) | +732% | −45.6% | — | 38.12% |
| | split+ETH | 4.53x (+353%) | +743% | −46.3% | **+1.4%** | 44.87% |
| EX_W6 | split / ETH off | 9.87x (+887%) | +6459% | −45.6% | — | 104.12% |
| | split+ETH | 10.10x (+910%) | +6608% | −46.3% | **+2.3%** | **100.70%** |
| FULL_W6 | split / ETH off | 9.39x (+839%) | +3365% | −63.0% | — | 104.12% |
| | split+ETH | 9.57x (+857%) | +3429% | −63.0% | **+1.8%** | **100.70%** |
| W6_ONLY | split / ETH off | 0.96x (−4%) | −47% | −60.5% | — | 56.56% |
| | split+ETH | 0.95x (−5%) | −47% | −60.5% | **−0.4%** | 53.99% |

相对历史 `base+ETH`，当前生产组合的真净 BTC 在 NOBEAR/EX_W6/FULL_W6 分别提高
`+191%/+609%/+383%`，但 W6_ONLY 低 `−32.8%`。

目标组合的统一账户资金压力（从 1 BTC 起）：

| 窗口 | 最坏 PM ratio·low | 最大所需外部 USDC | /初始 BTC 市值 |
| --- | ---: | ---: | ---: |
| NOBEAR | 44.87% | $100,874 | 164.6% |
| EX_W6 | **100.70%** | $224,637 | 1309.1% |
| FULL_W6 | **100.70%** | $348,350 | 2030.0% |
| W6_ONLY | 53.99% | $34,742 | 30.4% |

关键压力与裁决：

- `drop10%/mult0.10/SL5` 在 split 专属 24 格中排名第 7；主要扣分是 EX_W6/FULL 的 PM ratio
  超过 95% 风险线，不是收益不足。
- 2022 无人工避熊：split 单腿 `−0.36x BTC / U-MDD −111.2%`；split+ETH
  `−0.44x BTC / U-MDD −113.3%`，两者均资不抵债。
- ETH SL 滑点扩大至 1% 时，FULL_W6 降至 `9.28x BTC`、PM ratio `101.16%`；ETH beta=1.5 时，
  W6_ONLY 为 `0.93x BTC / U-MDD −60.0%`。
- 收益回测支持它作为“人工避深熊前提下的高收益组合”；同时必须持续监控 unified/PM ratio 与可用 USDC。
- 生产已启用 split watcher 与盘中 naked_stop；任何 stop 终态、真仓或成交价不可信时都必须 fail-closed。

### 3.3 2026-07-17 生产倍数恢复

用户根据兄弟仓 `btc-hodl` §8 与本仓初版 Overlay 设计，确认 Overlay 的定义应为
`1.0 × SPOT BTC市值`，而非此前小资金灰度的 `0.10x`。生产因此改为 ETH `mult=1.0`、cross `10x`；
`drop=10% / SL5% / TP 1R·1.5R·2R / 仅 NAKED 新入场`不变。

这项定档恢复原 Overlay sizing 语义，但不抹除 §3.1/§3.2 已披露的 ETH 1.0x 尾部风险。
新 entry 仍必须同时通过真实 unified ratio、available-after-maintenance、10x 初始保证金和 `$10` 缓冲门。
