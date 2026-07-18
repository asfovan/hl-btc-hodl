# HL BTC-HODL 策略规范 v2（unhedge_2x split，ETH Overlay off）

> 状态：**BTC 主状态机为 unhedge_2x split；ETH Overlay 全面关闭**。
> 当前生产为 `unhedge_2x split`：`strategy.overlay.enable=false`，ETH watcher paused，split watcher 启用。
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
`HEDGED` 为 UBTC + BTC SHORT。ETH Overlay 代码只保留作历史研究与只读审计，当前生产不运行该进攻腿。

策略接受较深的 USD 本位浮亏，并以“账户总体不会爆仓、深熊由人工识别和去风险”为重要运行假设。
这是一项明确的尾部风险选择，不代表交易所强平风险消失，也不允许在数据、真仓或订单状态不可信时继续加仓。

### 0.1 赢家总表（2026-07-17）

> 口径：BTC 主引擎固定为 `base=15m / UTC 1d EMA21 / TP4% / SL3% / naked_stop5%`。前四行沿用
> 2026-07-16 历史收益回测的四窗结果；当前生产行采用 §3.4 的正式五窗生产同构生存复核，2022 只作
> 附加压力。主指标均扣除手续费、滑点、funding 与其他腿盈亏，不能把两种窗口计数混写。

> **指标勿跨仓混用：**`btc-hodl` 赢家表中的 `NOBEAR 5.19x BTC / EX_W6 11.88x BTC / 78.9x U`
> 属于 `unhedge_2x + BTC inverse Overlay`；本表属于 **HL 的 BTC 主策略 + ETH linear Overlay**。

| 方案 | 结果摘要 | 关键风险 | 定位 |
| --- | --- | --- | --- |
| BTC `base` | NOBEAR `1.53x BTC / 2.84x U`；EX_W6 `1.39x BTC / 9.23x U`；全窗 U-MDD `−34.4%` | W6_ONLY `1.43x BTC / 0.80x U` | BTC 基线 |
| `base + ETH 0.10x/SL5` | NOBEAR `1.56x BTC / 2.90x U`；EX_W6 `1.42x BTC / 9.46x U`；全窗 U-MDD `−33.9%` | W6_ONLY vs base `−0.9%`；最坏 PM ratio `60.04%` | 历史生产对照 |
| `unhedge_2x split` | 生产同构正式五窗：Unified `0/5`、未来 PM `5/5` | 当前仍是 Unified；2022 附加压力 PM ratio `95.38%` 清算 | **当前生产（ETH off）** |
| `unhedge_2x split + ETH 0.10x/SL5` | NOBEAR `4.53x BTC / 8.43x U`；EX_W6 `10.10x BTC / 67.08x U`；全窗 U-MDD `−63.0%` | W6_ONLY `0.95x BTC / 0.53x U`；最坏 PM ratio `100.70%`；2022 资不抵债 | 历史灰度回测候选 |
| `unhedge_2x split + ETH 1.0x/SL5` | 恢复兄弟仓与本仓初版 Overlay 的 `1.0 × SPOT BTC市值` sizing | 2026-07-17 生产同构复核：正式五窗 Unified `0/5`、PM `5/5`；2022 附加压力 PM ratio `96.97%` 清算；125 格 Unified `0`、PM `114`、联合 `0` | **历史生产，已关闭** |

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
- ETH Overlay 当前关闭；历史代码采用同一主账户 unified/cross，未来若重启或迁移 PM 必须重新验收。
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

短时 API/网络故障导致 2–8 根连续 closed bar 积压时，生产可执行 HOLD-only GAP 自愈。主引擎必须先证明
历史覆盖完整、逐根决策全部为 HOLD，并核对 Unified 账户、BTC 真仓与挂单、NAKED stop、ETH flat/零挂单；
通过后先备份 FSM，只更新游标、EMA/close、`hedge_low` 与展示价格。自愈当轮仍不下单、不维护订单，
heartbeat 继续禁止新风险，下一次正常 15m tick 才恢复。存在历史切换信号、超过 8 根或任何真值异常时继续
`GAP冻结`，不得自动补做交易。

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

### 2.3 ETH Overlay 状态机（历史实现，当前生产关闭）

生产配置固定为 `strategy.overlay.enable=false`，no_agent ETH watcher 保持 paused。以下状态机仅用于解释
历史回测、灰度记录和保留代码；当前生产不得创建或维护任何 ETH Overlay 订单/仓位。日报仍只读核对
ETH perp 为 flat、ETH 挂单为 0。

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
此前 `mult=0.10` 是 ETH 小资金灰度降档，不是原 Overlay 的等价迁移；`1.0x` 曾于 2026-07-17 恢复，
随后根据生产同构复核关闭，不再是生产参数。

生命周期边界：

- 当前使用 unified account；关闭 ETH Overlay 不等于已经迁移 PM。
- `enable=false` 时 watcher 必须在构建交易 runtime 前直接跳过，不能创建 entry、TP、SL 或修改 ETH 状态。
- 生产 ETH perp 必须为 flat 且 ETH 挂单为 0；任何非零 ETH 仓位/订单均作为异常人工处置。
- 未来若重新启用，必须重新回测、用户确认、修改 production lock，并重新验收同账户与保证金边界。

### 2.4 组合状态语义

| BTC FSM | ETH FSM | 组合方向 | 当前合法性 |
| --- | --- | --- | --- |
| `NAKED_LONG` | `FLAT` | UBTC + 等额 BTC LONG，约 2x BTC 多头 | **当前生产合法** |
| `HEDGED` | `FLAT` | BTC 方向近似中性 | **当前生产合法** |
| `NAKED_LONG` | `LONG` | 约 2x BTC 多头 + ETH 多头 beta | **当前生产非法，按异常处置** |
| `HEDGED` | `LONG` | BTC 方向近似对冲，但仍有 ETH 多头 beta | **当前生产非法，按异常处置** |

`HEDGED + ETH LONG` 不是全组合 delta-neutral。后续组合回测必须使用 BTC 与 ETH 的真实相关性、beta、
funding、跳空和共同深熊路径，不得把 BTC 的对冲状态错误标记为整个账户已对冲。

### 2.5 已开发边界与仍待实盘裁决的问题

同账户 ETH cross 执行代码仍保留，但生产入口已关闭。历史实现边界包括：

- ETH sizing 使用 `1.0 × UBTC数量 × BTC市价` 的 USD 名义，再除以 ETH entry 价；
- 主账户 BTC/ETH 一次逻辑 snapshot，禁止独立子账户、独立凭据和 isolated；
- canonical `unhedge_2x` LONG 已占用的保证金会在下一次平多后释放给 BTC SHORT；ETH entry gate 不重复预留第二份 BTC 保证金；
- 专用 main heartbeat 只由成功 live tick 续租；GAP 与 HOLD-only 自愈当轮均置 `new_risk_allowed=false` 且不刷新成功时间，下一正常 tick 才恢复；
- 只有 heartbeat 新鲜、BTC=`NAKED_LONG`、真实 unified ratio 不高于
  `risk.max_overlay_entry_account_ratio=0.70` 且 USDC 储备通过时才允许 FLAT entry；
- heartbeat/HEDGED/储备门失效时撤 FLAT entry；已有 ETH LONG 只维护 reduce-only TP/SL；
- ETH watcher 与 BTC 主引擎共用账户变更锁；未知/人工 ETH 订单和 ETH SHORT 均 fail-closed；
- 每个 entry/TP/SL 的交易所 OID 持久化归属，累计损益只使用真实 fill 的 `closedPnl - fee`；
  仓位变化缺少 bot-owned fill、成交字段非法或 fee token 不是 USDC 时保持等待，不按当前价格猜测归因；
- production lock 现在锁定 `strategy.overlay.enable=false`；历史参数不再构成生产仓位定义。

未来若重启 Overlay 仍需重新裁决：

- unified 实盘 snapshot 与 PM 官方公式代理的差异，以及实际可用 USDC 对首笔名义的限制；
- 历史 utilization 不可得时，稳定币 borrow 利率高于最低 5% APY 的敏感性；
- supply/borrow cap fallback、交易所真实强平顺序与实时 portfolio margin ratio；
- 人工深熊信号如何下达、异常 ETH LONG 的明确人工处置与恢复条件；
- `unhedge_2x + ETH` 的收益与风险证据保留，但生产已按 §3.4/§3.5 关闭 ETH Overlay。

---

## 3. ETH Overlay 回测结果

证据：

- base+ETH：`/home/asfos/projects/binance-backtest/docs/backtest-result/2026-07-16_hl-btc-hodl_eth-overlay_aligned-sweep.md`
- unhedge_2x+ETH：`/home/asfos/projects/binance-backtest/docs/backtest-result/2026-07-16_hl-btc-hodl_unhedge2x-eth-key.md`
- 生产同构 Unified/PM sweep：`/home/asfos/projects/binance-backtest/docs/backtest-result/2026-07-17_hl-btc-hodl_eth-overlay-production-sweep.md`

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
- 无 SL 与 1.0x ETH 在 W6/2022 尾部明显恶化；该结论是关闭 1.0x 历史生产的风险依据之一。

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

相对历史 `base+ETH`，该历史组合的真净 BTC 在 NOBEAR/EX_W6/FULL_W6 分别提高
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

### 3.3 2026-07-17 历史生产倍数恢复（已撤销）

用户根据兄弟仓 `btc-hodl` §8 与本仓初版 Overlay 设计，确认 Overlay 的定义应为
`1.0 × SPOT BTC市值`，而非此前小资金灰度的 `0.10x`。生产因此改为 ETH `mult=1.0`、cross `10x`；
`drop=10% / SL5% / TP 1R·1.5R·2R / 仅 NAKED 新入场`不变。

这项定档恢复原 Overlay sizing 语义，但不抹除 §3.1/§3.2 已披露的 ETH 1.0x 尾部风险。
生产同构复核完成后，本节定档被 §3.4/§3.5 的关闭裁决覆盖；当前不再允许任何 ETH 新 entry。

### 3.4 2026-07-17 生产同构复核裁决

完整报告：`/home/asfos/projects/binance-backtest/docs/backtest-result/2026-07-17_hl-btc-hodl_eth-overlay-production-sweep.md`。

#### 3.4.1 回测口径

| 项目 | 当前 Unified | 未来 PM |
| --- | --- | --- |
| UBTC/BTC spot 抵押 | **0%**，不计入永续抵押 | BTC LTV 50%，清算阈值 75% |
| USDC 借款 | 禁止负 USDC；发生即失败 | 允许自动借款，受 LTV、borrow/supply cap 与利息约束 |
| BTC / ETH 杠杆 | 10x / 10x | 10x / 10x |
| 账户风险门 | entry ratio 70%、maintenance 后可用额、下一次 BTC SHORT 储备、`$10` buffer | portfolio margin ratio `<95%`、实时 margin tiers、`$20` offset |
| 初始资金 | `1 BTC + 0.25×起始BTC价格 USDC`，使 USDC 占初始总 NAV 20% | 相同资金，BTC 另作为 eligible collateral |
| 裁决用途 | **决定当前生产是否安全** | 只评估未来迁移，不可替代 Unified |

BTC/ETH 5m 与 funding 刷新至 `2026-07-17 06:45 UTC`；正式窗口固定为 NOBEAR、EX_W6、
FULL_W6、W6_ONLY、LIVE_TAIL 五窗，均零洞并使用 UTC 日界。`LIVE_TAIL` 本次实际范围为
`2026-06-08 → 2026-07-17 06:45 UTC`。2022 深熊仅作为附加压力窗，不计入正式通过数或排名；
其 BTC/ETH `2021-10-01 → 2024-03-01` 缺口数据于 2026-07-16 从 Binance USD-M 公共 REST 下载，
来源、范围、连续性与本地 parquet SHA256 已记录在 Git 跟踪的
`backtest/data/_ext/{BTC,ETH}USDT_history_gap_meta.json`。旧 `unhedge_2x split` overlay-off 基线对
五个正式窗加 2022 压力窗逐窗执行 `end_net_btc / fee / funding` 对拍，`6/6` 通过。

#### 3.4.2 生存门总表

| 方案 | Unified 正式五窗 | PM 正式五窗 | 2022 附加压力 | 当前生产裁决 | 核心结论 |
| --- | :---: | :---: | --- | :---: | --- |
| ETH off，仅 `unhedge_2x split` | **0/5** | **5/5** | Unified 下单失败；PM ratio `95.38%` 清算 | **不通过** | 当前 Unified 中，关闭 ETH 仍不能修复 BTC 10x 腿的保证金缺口；未来 PM 在正式五窗通过，但 2022 压力失败 |
| 历史 `drop10/mult1/SL5/TP 1-1.5-2R` | **0/5** | **5/5** | Unified 下单失败；PM ratio `96.97%` 清算 | **不通过，已关闭** | 当前生产由 Unified 裁决，BTC 基座资金缺口仍在，ETH 还会增加尾部风险 |
| 第一阶段 125 格 ETH sweep | **0/125** | **114/125** | 保留为独立压力披露，不计正式排名 | **联合 0/125** | Unified 无生存者；PM 有独立生存者，但不能替代当前 Unified 放行 |
| PM 正式五窗第 1 名 | — | `drop10/mult1/SL10` | 仍须另看 2022 与 cap/利率压力 | **仅未来迁移候选** | 最差相对 baseline `+4.2%`，最坏 PM ratio `30.2%` |
| 第二阶段细扫 | 未启动 | 未启动 | — | — | 无 Unified/联合生存者，按本轮规则停止 |

结论要点：**关闭 ETH 是必要的风险收缩，但不能让整个策略通过全窗；BTC `unhedge_2x split` 的
Unified 资金模型本身也未通过。**

#### 3.4.3 ETH off 与历史 Overlay 参数逐窗结果

| 正式窗口 | ETH off Unified | ETH off PM净BTC / ratio | 历史参数 Unified首次失败 | 历史参数 PM净BTC / ratio | 历史参数 PM结论 |
| --- | --- | ---: | --- | ---: | --- |
| NOBEAR | 下单失败/需注资 | `3.9750 / 1.53%` | `2024-04-13 20:00 UTC` | `5.0331 / 4.31%` | 通过 |
| EX_W6 | 下单失败/需注资 | `6.3083 / 24.59%` | `2023-05-01 01:45 UTC` | `9.0225 / 13.35%` | 通过 |
| FULL_W6 | 下单失败/需注资 | `6.9914 / 24.59%` | `2023-05-01 01:45 UTC` | `9.1473 / 16.72%` | 通过 |
| W6_ONLY | 下单失败/需注资 | `1.4284 / 1.59%` | `2026-01-29 18:00 UTC` | `1.3092 / 16.75%` | 通过 |
| LIVE_TAIL | 下单失败/需注资 | `1.1334 / 1.59%` | `2026-06-25 22:00 UTC` | `1.0790 / 3.49%` | 通过 |

2022 结果保留为附加压力，不计入上表五窗通过数：

| 附加压力窗 | ETH off Unified | ETH off PM净BTC / ratio | 历史参数 Unified首次失败 | 历史参数 PM净BTC / ratio | 历史参数 PM结论 |
| --- | --- | ---: | --- | ---: | --- |
| 2022 深熊 | 下单失败/需注资 | `失败 / 95.38%` | `2022-01-21 02:30 UTC` | `失败 / 96.97%` | **清算** |

Unified 的共同失败机制是：20% 初始 USDC reserve 在路径中被 BTC LONG 浮亏、funding 与费用侵蚀；
UBTC 又不能充当永续抵押，导致后续状态切换无法开出等额 BTC 10x LONG/SHORT。该失败在 ETH off 时已经存在。

#### 3.4.4 current gate 与 projected gate

| 窗口 | 下单前 current gate 通过、projected 拒绝 | 最坏 projected ratio | 最低 projected reserve headroom | 判断 |
| --- | ---: | ---: | ---: | --- |
| NOBEAR | 0 | 19.7% | `+$2,438` | 两闸一致 |
| EX_W6 | 0 | 13.0% | `+$2,963` | 两闸一致 |
| FULL_W6 | 0 | 13.0% | `+$2,963` | 两闸一致 |
| W6_ONLY | **3 次** | 21.2% | **−$1,926** | current gate 低估下单后资金占用 |
| LIVE_TAIL | 0 | 12.6% | `+$5,988` | 两闸一致 |

2022 附加压力结果为：current gate 通过但 projected gate 拒绝 **11 次**，最坏 projected ratio
`27.9%`，最低 projected reserve headroom **`−$1,873`**；该结果保留但不计入正式五窗。

历史低估主要来自下单后 maintenance/初始保证金令 reserve headroom 转负，并非 ratio 已经超过 70%。
安全研究排名一律使用 projected gate；生产 gate 是否修改仍需独立确认与部署流程。

#### 3.4.5 历史 Overlay 参数压力结果

| 压力项 | 失败窗口 | 最坏 PM ratio | 结论 |
| --- | --- | ---: | --- |
| ETH beta `2.0` | W6_ONLY、2022 | `95.6%+` | 清算 |
| ETH SL 完全未成交 | W6_ONLY、2022 | `98.2% / 99.5%` | 清算 |
| funding + PM 利率恶化 | 2022 | `100.5%` | 清算 |
| PM 可用 cap 压缩至 `0.5 BTC / 25k USDC` | FULL_W6、2022 | `120.7% / 140.3%` | 清算 |
| 人工避熊延迟 `0/1/3/7天` | Unified 仍失败 | — | 关闭 ETH 不能修复 BTC 基座资金门 |

#### 3.4.6 最终裁决

| 问题 | 裁决 |
| --- | --- |
| 历史 ETH 参数安全吗？ | **否**；正式五窗 Unified `0/5`。PM 虽为 `5/5`，但只代表未来账户模型，且 2022 附加压力清算 |
| 是否存在可替代的 ETH 参数？ | 当前 Unified **不存在**；125 格 Unified `0/125`、联合 `0/125`。PM 单独有 `114/125`，第 1 名为 `drop10/mult1/SL10`，不得替代 Unified 裁决 |
| 关闭 ETH 后能否通过全窗？ | **当前 Unified 不能：`0/5`；未来 PM 能通过正式五窗：`5/5`，但在 2022 附加压力仍清算** |
| 当前如何处置 ETH？ | **已全面关闭 ETH Overlay**；生产要求 ETH flat、ETH 挂单为 0，任何偏离均按异常处置 |
| 关闭 ETH 是否已执行？ | **是**；`strategy.overlay.enable=false`，production lock 拒绝重启，ETH watcher paused |
| 后续必须解决什么？ | BTC 基座的 10x sizing、USDC reserve 与全窗生存问题 |

任何重新启用 ETH、迁移 PM、修改 projected gate、调整 BTC sizing/杠杆或追加初始 reserve，均须用户确认后走
“回测仓 → 实盘仓 → 测试 → 部署”。

### 3.5 2026-07-17 生产切换记录：ETH off

| 项目 | 切换后生产状态 |
| --- | --- |
| 账户模式 | **Unified 不变**；本次没有迁移 PM |
| BTC 策略 | `unhedge_2x split`，主引擎与 split watcher 继续运行 |
| ETH Overlay 配置 | `strategy.overlay.enable=false`，production lock 固定为关闭 |
| 切换前真仓 | ETH perp `0`，ETH 挂单 `0`，无需平仓或撤保护单 |
| ETH watcher | no_agent `5d2bb126af99` 保持 paused |
| 只读监控 | 日报继续显示 `overlay(off)` 并核对 ETH flat / 零挂单 |
| 恢复条件 | 必须重新回测、用户确认、修改 production lock、测试并重新部署；不得只恢复 cron |

本次切换不改变 BTC FSM、不卖 UBTC、不调整 BTC 10x 杠杆、TP/SL/naked stop、UTC 日界或
`usdc_reserve_ratio=0.20`。关闭 ETH 是独立的风险收缩动作，不代表当前 Unified 的 BTC 基座已经通过正式五窗。
