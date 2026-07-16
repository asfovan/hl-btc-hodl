# HL BTC-HODL 策略规范 v1（BTC base 定稿 / ETH 小资金灰度）

> 状态：**BTC base 主状态机已定；ETH Overlay 已完成组合回测、开发与 report-only，进入真实小资金灰度**。
> 当前生产为 `base + ETH Overlay`：`unhedge_2x=false`、ETH 仅 NAKED_LONG 新入场、split watcher 禁用。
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

---

## 0. 一句话定义（北极星）

**默认持有 UBTC 现货裸多；BTC 下跌信号触发时，用 BTC 永续空头对冲现货，平空后的可用正 USDC
在保留保证金后继续买回 UBTC，现货不因正常状态切换卖出。目标是在账户长期存活的前提下，最大化
剔除外部现金流后的期末真净 BTC。**

`hl-btc-hodl` 的 BTC base 逻辑与 `btc-hodl` 相同，但当前生产**不启用 `unhedge_2x`**：
`NAKED_LONG` 只有 UBTC 现货，不叠加 BTC 永续多腿。ETH Overlay 是同一主账户内、使用不同标的
ETH perp 的额外进攻腿；它已进入小资金灰度，但不能继承 `btc-hodl` 的 BTC Overlay 回测结果。

策略接受较深的 USD 本位浮亏，并以“账户总体不会爆仓、深熊由人工识别和去风险”为重要运行假设。
这是一项明确的尾部风险选择，不代表交易所强平风险消失，也不允许在数据、真仓或订单状态不可信时继续加仓。

### 0.1 赢家总表（2026-07-16）

> 口径：BTC 主引擎固定为 `base=15m / UTC 1d EMA21 / TP4% / SL3% / naked_stop5%`；ETH Overlay
> 在同一 BTC base 上扫描 `drop={10%,15%,20%} × mult={0.10,0.25,0.50,1.00} × SL={off,5%}`，
> 四窗全部独立冷启动、左闭右开。主指标为扣除手续费、滑点、funding 与其他腿盈亏后的期末真净 BTC。

> **指标勿跨仓混用：**`btc-hodl` 赢家表中的 `NOBEAR 5.19x BTC / EX_W6 11.88x BTC / 78.9x U`
> 属于 `unhedge_2x + BTC inverse Overlay`；本表属于 **HL 的 BTC base + ETH linear Overlay**。
> 两者的基座、标的、杠杆和保证金模型均不同，不能互相替换。

| 方案 | 形态 | 四窗结果摘要 | 尾部与保证金 | 当前定位 |
| --- | :---: | --- | --- | --- |
| BTC `base` | UBTC spot + 阶段性 BTC SHORT | NOBEAR `1.53x BTC / 2.84x U`；EX_W6 `1.39x BTC / 9.23x U`；全窗 U-MDD `−34.4%` | 无 BTC 永续多腿；W6_ONLY `1.43x BTC / 0.80x U` | **BTC 生产基线**，不是 ETH 扫参项 |
| ✅ `base + ETH drop10%/mult0.10/SL5` | base + 现货 BTC 市值 `0.10x` 的 ETH LONG；仅 NAKED 新入场 | NOBEAR `1.56x BTC / 2.90x U`（vs base `+1.8%`）；EX_W6 `1.42x BTC / 9.46x U`（`+2.4%`）；全窗 U-MDD `−33.9%` | FULL_W6 `+1.4%`、W6_ONLY `−0.9%`；最坏 PM ratio `60.04%`；2022 深熊 `−5.4%` | **24 格参数网格第 1 / 当前小资金灰度赢家**；尚非长期生产赢家 |
| ETH no-SL / 高倍数组 | 更长期死扛或更大 ETH beta | 代表性 `drop10%/mult1.00/noSL`：NOBEAR `+16.9%`；EX_W6 `+64.6%`；W6_ONLY `−80.9%`；W6 U-MDD `−94.2%` | `1.0x` 的部分组合触 PM 代理风险线；无 SL 尾部显著扩大 | **已降级为研究对照**，当前禁止替代灰度参数 |
| `unhedge_2x + ETH Overlay` | 约 2x BTC 多头再叠 ETH LONG | 代表性 split+ETH SL5：NOBEAR `3.95x BTC / 7.35x U`；EX_W6 `9.35x BTC / 62.10x U`；全窗 U-MDD `−99.4%` | 完整窗方案触线，且 HL 当前不具备独立 BTC 多腿生产许可 | **当前禁用** |

“赢家”只表示在本轮冻结的 24 格网格和排序规则中排名第一，不表示参数已经覆盖所有市场路径。
当前生产仍以 `AGENTS.md` P0 为准：BTC=`base`、ETH=`0.10x/SL5/仅 NAKED 入场`、同账户 unified/cross；
在真实 entry、TP1/TP2/TP3、SL、暂停恢复和未来 PM 迁移全部验收前，不得扩大倍数或称为长期生产赢家。

### 0.2 当前策略族与证据状态

| 策略族 | NAKED_LONG 形态 | HEDGED 形态 | 当前定位 |
| --- | --- | --- | --- |
| `base` | UBTC spot；BTC perp flat | UBTC spot + BTC SHORT≈spot | **当前生产基线**；BTC 状态机与参数沿用已验证 base |
| `unhedge_2x` | UBTC spot + BTC perp LONG≈spot | UBTC spot + BTC SHORT≈spot | 本仓当前禁用；不是生产收益承诺 |
| `base + ETH Overlay` | base + ETH FLAT/LONG | base hedge + ETH FLAT/LONG | **当前小资金灰度**；同账户 unified/cross，待全生命周期验收 |
| `unhedge_2x + ETH Overlay` | 约 2x BTC 多头 + ETH FLAT/LONG | BTC hedge + ETH FLAT/LONG | 高风险研究组；当前不进入生产 |

本表只说明结构和证据状态；赢家与数字统一以上一小节为准。`btc-hodl` 中任何 `unhedge_2x`、split 或 BTC Overlay 的
历史收益、U-MDD 与强平压力数字，都不能直接移植为本仓结论。

### 0.3 当前生产真仓定义

| FSM | UBTC 现货 | BTC perp LONG | BTC perp SHORT | ETH perp | 账户方向语义 |
| --- | ---: | ---: | ---: | ---: | --- |
| `NAKED_LONG` | `spot_btc > 0` | 0 | 0 | FLAT/LONG | BTC 现货 1x 裸多，可叠 ETH 灰度多腿 |
| `HEDGED` | `spot_btc > 0` | 0 | `≈ spot_btc` | FLAT/LONG | BTC 方向近似对消，已有 ETH LONG 可继续退出维护 |

ETH SHORT 永远非法；ETH LONG 必须能由 Hyperliquid 真仓与 `eth_overlay_state.json` 双重解释。
Dashboard 只负责展示，不是真值源。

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
- 当前 `base` 用 BTC SHORT 做阶段性保护；它不是永久空仓，也不是现货止损。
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

### 2.1 BTC base 主状态机（当前生产）

锁定输入口径：

| 参数 | 当前值 | 语义 |
| --- | ---: | --- |
| base bar | `15m` closed candle | 信号判断只使用已收盘 K 线 |
| EMA | `UTC 1d EMA21` | UTC 00:00 切日，向 15m 对齐 |
| HEDGED TP | `4%` | 自 `hedge_entry` 下跌 4% 摘对冲 |
| HEDGED SL | `3%` | 自对冲期最低 15m 收盘反弹 3% 摘对冲 |
| NAKED stop | `5%` | 自 `naked_entry` 下跌 5% 进入对冲 |
| intrabar split | `false` | 当前无 BTC 永续多腿，不运行 split watcher |

状态转换：

```text
NAKED_LONG
  仓位：UBTC spot；BTC perp flat
  │
  ├─ A：上一根 15m close ≥ 当时 EMA21，当前 close < 当前 EMA21
  └─ B：当前 close ≤ naked_entry × 0.95
         ↓ HEDGE
         开 BTC SHORT ≈ 当前 UBTC；现货不卖

HEDGED
  仓位：UBTC spot + BTC SHORT≈spot
  │
  ├─ TP：当前 close ≤ hedge_entry × 0.96
  └─ SL：当前 close ≥ hedge_low × 1.03
         ↓ UNHEDGE
         平 BTC SHORT；可用正 USDC 在保留保证金后买 UBTC

NAKED_LONG
```

`hedge_low` 只由 HEDGED 期间的已收盘 15m close 更新。`HEDGE` 与 `UNHEDGE` 必须依据当前交易所真仓
执行和验收；历史断档信号不得按当前价格补演。

### 2.2 与 `unhedge_2x` 的明确差异

当前 `hl-btc-hodl` 在 `UNHEDGE` 后**不新增 BTC 永续 LONG**，在下一次 `HEDGE` 前也不存在需要先平的
BTC 多腿。因此：

- `NAKED_LONG` 的合法 BTC perp LONG 始终为 0；
- `naked_stop` 仍服务于整个 base 状态机，但按 15m 收盘触发 HEDGE；
- `naked_stop_intrabar` 与 split watcher 当前关闭，因为它们是 `unhedge_2x` 多腿的盘中平多/补空执行层；
- 未来若要启用 `unhedge_2x`，必须先完成 HL 专项回测，修改 `AGENTS.md` P0 与 production lock，并重新验收
  BTC 净仓切换，不能只改一个 YAML 开关。

### 2.3 ETH Overlay 灰度状态机（已启用小资金验证）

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

首轮回测后的灰度候选为 `drop_trigger=10%`、`mult=0.10`、`SL=5%`、
TP=`1R/1.5R/2R`、拆分=`50%/25%/25%`，且**只允许 BTC `NAKED_LONG` 时新开 ETH**。
该组合是开发默认值，不是长期生产赢家；无 SL 与更高倍数继续只作研究对照。ETH sizing 必须按
BTC 底仓的 USD 名义换算，不能把 BTC 数量直接当成 ETH 数量。

生命周期边界：

- 不使用独立 ETH 子账户，不使用 isolated margin；当前为同一 unified 主账户 ETH cross。
- 当前小资金阶段验证 unified account；未来 PM 必须通过独立迁移 gate。
- 主引擎未成功运行或 heartbeat 过期时，不允许 ETH 新 entry 或加仓。
- BTC `HEDGED` 时不允许 ETH 新 entry；已存在的 ETH LONG 可以随 BTC 状态变化继续按自身状态机维护。
- heartbeat 故障本身不自动平掉已有 ETH LONG；已有仓如何退出由已定档状态机或人工 kill-switch 决定。
- 账户级风险不足时只拒绝新增风险并告警；订单、仓位或数据不可信时仍须停止交易动作。

### 2.4 组合状态语义

| BTC FSM | ETH FSM | 组合方向 | 当前合法性 |
| --- | --- | --- | --- |
| `NAKED_LONG` | `FLAT` | BTC 现货裸多 | **当前生产合法** |
| `HEDGED` | `FLAT` | BTC 方向近似中性 | **当前生产合法** |
| `NAKED_LONG` | `LONG` | BTC 裸多 + ETH 多头 beta | **小资金灰度合法** |
| `HEDGED` | `LONG` | BTC 方向近似对冲，但仍有 ETH 多头 beta | **仅已有仓延续合法；禁止此状态新 entry** |

`HEDGED + ETH LONG` 不是全组合 delta-neutral。后续组合回测必须使用 BTC 与 ETH 的真实相关性、beta、
funding、跳空和共同深熊路径，不得把 BTC 的对冲状态错误标记为整个账户已对冲。

### 2.5 已开发边界与仍待实盘裁决的问题

同账户 ETH cross 执行代码已完成并进入小资金灰度。已落地的工程边界包括：

- ETH sizing 使用 `0.10 × UBTC数量 × BTC市价` 的 USD 名义，再除以 ETH entry 价；
- 主账户 BTC/ETH 一次逻辑 snapshot，禁止独立子账户、独立凭据和 isolated；
- 专用 main heartbeat 只由成功 live tick 续租，GAP 立即置 `new_risk_allowed=false` 且不刷新成功时间；
- 只有 heartbeat 新鲜、BTC=`NAKED_LONG`、账户模式/ratio/USDC 储备通过时才允许 FLAT entry；
- heartbeat/HEDGED/储备门失效时撤 FLAT entry；已有 ETH LONG 只维护 reduce-only TP/SL；
- ETH watcher 与 BTC 主引擎共用账户变更锁；未知/人工 ETH 订单和 ETH SHORT 均 fail-closed；
- production lock 锁定 ETH/main/cross、`mult=0.10`、SL5、仅 NAKED 入场；两个绝对 USD cap 为 0，
  语义是**不设固定上限**，仓位完全按 SPOT BTC 市值动态伸缩。

仍待实盘裁决：

- unified 实盘 snapshot 与 PM 官方公式代理的差异，以及实际可用 USDC 对首笔名义的限制；
- 历史 utilization 不可得时，稳定币 borrow 利率高于最低 5% APY 的敏感性；
- supply/borrow cap fallback、交易所真实强平顺序与实时 portfolio margin ratio；
- 人工深熊信号如何下达、已有 ETH LONG 的明确 kill-switch 与恢复条件；
- 是否有任何证据支持在 HL 恢复 `unhedge_2x`，以及它与 ETH Overlay 组合后的风险上限。

---

## 3. ETH Overlay 首轮组合回测（灰度候选，不是生产赢家）

原始证据：

- 脚本：`/home/asfos/projects/binance-backtest/scripts/hl_btc_hodl_eth_overlay_backtest.py`
- 报告：`/home/asfos/projects/binance-backtest/docs/backtest-result/2026-07-16_hl-btc-hodl_eth-overlay_aligned-sweep.md`
- 数据补齐脚本：`/home/asfos/projects/binance-backtest/scripts/download_hodl_symbol_gap.py`

### 3.1 数据与窗口

BTC/ETH 5m K 线与 funding 已补齐并校验连续性。磁盘上的 BTC 与 ETH 各有 `500,941` 根 5m K 线，
覆盖 UTC `2021-10-01 00:00`→`2026-07-06 09:00`；各有 `5,219` 条 funding，5m K 线无缺口、
无重复，funding 最大相邻间隔约 `8.000009h`。BTC 主窗口 loader 为保持既有 BTC 权威口径，主动从
`2023-01-09` 截断；完整的 2021-10 起 BTC 数据专用于 2022 压力窗，并非本地缺少 ETH 或 BTC 历史。

主裁决窗口严格对齐 `btc-hodl` Overlay 口径，全部为独立冷启动、左闭右开：

| 窗口 | UTC 起点 | UTC 终点 | 用途 |
| --- | --- | --- | --- |
| `NOBEAR` | 2024-03-01 | 2025-10-01 | 2024 无深熊主窗 |
| `EX_W6` | 2023-01-09 | 2025-10-01 | 2023 对齐无深熊主窗 |
| `FULL_W6` | 2023-01-09 | 2026-06-08 | 完整带 W6 深熊 |
| `W6_ONLY` | 2025-10-01 | 2026-06-08 | W6 深熊独立新发车 |

另以 2021-10 数据预热，独立运行 `2022-01-01→2023-01-09` 历史深熊；该窗只用于压力测试，
不改变上述主窗口或 UTC EMA 口径。

#### 3.1.1 完整重跑审计（2026-07-16）

- 实际执行 `151` 次 BTC+ETH 组合逐根模拟：四窗固定方案 `28` 次、参数网格 `96` 次、人工退出 `8` 次、
  SL 滑点/未成交 `8` 次、ETH beta `6` 次、2022 深熊 `5` 次；另执行 `8` 次既有 BTC base/split 对拍。
- 组合模拟累计约 `10,993,728` 次 15m bar 迭代；四个主窗分别严格得到 `55,584`、`95,616`、
  `119,616`、`24,000` 根，2022 压力窗为 `35,808` 根，BTC/ETH 索引逐根相等且 OHLC 无空值。
- 使用当前提交 `29d9ac1` 从本地 parquet 全量重跑：wall time=`37.18s`、CPU=`39.16s`、峰值 RSS
  `419,720 KiB`、exit status=`0`。重跑报告与已提交报告的 `diff` 只有“生成时间”一行，所有结果数字一致。
- 脚本没有结果缓存、抽样、`head/tail` 截断或跳过参数组合；速度快是因为它只模拟 BTC/ETH 两个标的、
  先重采样到 15m，且网格只有 `3×4×2=24` 组。它不同于过去耗时较长的全市场评分或更大 BTC 参数空间回测。

### 3.2 灰度候选

参数网格为 `drop={10%,15%,20%}` × `mult={0.10,0.25,0.50,1.00}` × `SL={off,5%}`。
按“四窗 PM 代理不触线 → 两个无熊窗均跑赢 base → 最差窗尽量少损失 → 再看收益”排序，第一名为：

```yaml
symbol: ETH
drop_trigger: 0.10
mult: 0.10
sl: 0.05
tp_ladder: [1.0, 1.5, 2.0]
tp_splits: [0.50, 0.25, 0.25]
allow_entry_when_hedged: false
```

| 窗口 | 相对 base 真净 BTC | 结果解释 |
| --- | ---: | --- |
| `NOBEAR` | `+1.8%` | 无熊窗小幅增益 |
| `EX_W6` | `+2.4%` | 长无熊窗小幅增益 |
| `FULL_W6` | `+1.4%` | 完整带熊仍略高于 base |
| `W6_ONLY` | `−0.9%` | 深熊新发车略差，但未触 PM 代理风险线 |

该候选最坏 PM ratio 代理约 `60.04%`，低于 `95%` 风险线。PM 代理使用 2026-07-16 官方口径：
BTC LTV=`0.5`、清算阈值=`0.75`、BTC/ETH 首档 MMR=`1.25%/2.0%`、maintenance 包含
`20 USDC` borrow offset 与稳定币借款本金。它仍不能替代实盘 PM snapshot。

### 3.3 已证伪或降级的路径

- **`mult=1.0` 不作为灰度默认。**资金占用、借款和深熊损失过大；部分组合触 PM 代理风险线。
- **BTC `HEDGED` 时禁止 ETH 新 entry。**`SL5/mult1.0` 的四窗 A/B 中，只在 NAKED 入场均明显更优；
  已有 ETH 仓位不因 BTC 进入 HEDGED 自动平仓。
- **无 SL 不作为灰度默认。**它在部分无熊窗更高，但 W6 新发车和高 ETH beta 下尾部显著更差。
- **`unhedge_2x + ETH` 不进入当前生产。**仅历史对照，部分完整窗已触 PM 代理风险线。

### 3.4 压力测试边界

- 灰度候选在 SL 额外滑点 `5/50/100bp` 下均未触 PM 代理风险线；1% SL 成交劣化后完整窗增益基本消失。
- W6 中将 ETH 路径放大至 beta=`1.5`，灰度候选仍未触线，但会进一步损失 ETH 腿收益。
- 2022 历史深熊中，灰度候选相对 base 真净 BTC `−5.4%`、U-MDD `−63.8%`，未触 PM 代理风险线；
  `mult=1.0/SL5` 则触线，进一步否决 1.0x 灰度。
- 人工避熊回测证明“及时关闭并禁止 ETH 新仓”可以显著改善带熊全窗，但真实人工信号不存在完美预知，
  因此不能把该结果混入常驻策略收益。

### 3.5 开发与上线裁决

本轮批准上述候选进入**当前 NAV 小资金实盘灰度**：

- `overlay.enable=true`，但仍必须由 watcher 的显式 `--execute` 作为第二闸；
- `max_order_notional_usd=0`、`max_position_notional_usd=0` 表示无固定 USD cap；
- 真实名义始终为 `0.10 × UBTC数量 × BTC市价`，ETH 数量再按 entry 价换算；
- 保留真实保证金门：下一次 BTC full-short 初始保证金 + ETH 5x 初始保证金 + `$10` 缓冲；
- 在真实 entry、TP1/TP2/TP3、SL、暂停恢复全部验收前，不得称为生产赢家或扩大仓位。

截至 2026-07-16，代码与单元/集成测试阶段已完成：全仓 `149 passed`，并覆盖 BTC/ETH 同账户 snapshot、
BTC 市值 sizing、cross leverage、专用 heartbeat、HEDGED 禁入、GAP 不续租、Unified/PM ratio、USDC 储备、
人工订单冻结、共享账户锁、partial TP 与 SL new-first。该结果只证明工程 gate 已实现，不等于实盘状态机已验收。

下一 gate 是：部署动态 sizing 配置 → 恢复 ETH watcher → 等待自然 entry → 完成 partial fill、TP/SL/reset、
暂停恢复全生命周期验收；在此之前不得提高 `mult=0.10`。

### 3.6 Unified 真实账户 report-only（2026-07-16 HKT）

关闭态代码已部署到 VPS；两个 cap=`0` 现定义为“不设固定上限”。真实账户只读结果：

| 项目 | 结果 |
| --- | ---: |
| account mode | `unified` |
| BTC FSM | `NAKED_LONG`，真实 BTC perp flat |
| ETH perp | flat |
| UBTC | `0.0069071822` |
| USDC available-after-maintenance | `$75.354553` |
| BTC/ETH 市价（验收时） | 约 `$64,181 / $1,886.55` |
| `0.10x` ETH target | 约 `$44.33` |

移除固定 cap，并按真实保证金需要重新跑 report-only，得到：

```text
ETH target     ≈ $44.30（随 UBTC 与 BTC 市价动态变化）
ETH qty        ≈ 0.0261（随 ETH entry 价变化）
heartbeat      = fresh / NAKED_LONG / new_risk_allowed=true
account ratio  = 0.0%
required USDC  ≈ $63.17
available USDC = $75.35
shortfall      = $0
entry_allowed  = true
```

`required USDC` 包含约 `$44.3` 下一次 BTC full-short 初始保证金、约 `$8.9` ETH 5x 初始保证金和
`$10` 运行缓冲。`available-after-maintenance` 已反映当前账户占用，因此不再额外叠加一层 `20% NAV`
储备，避免重复计算同一 BTC hedge capacity。用户确认当前约 `$518` NAV 灰度金额在可承受范围内。

验收同时确认：

- dry-run 零订单、零 Overlay 状态写；VPS 不存在 `eth_overlay_state.json`；
- 主引擎 live tick 已写专用 heartbeat；
- Dashboard Open Positions 当前为 0、`overlay_state=null`，不会伪造 ETH 腿；未来真实 ETH 仓与本地
  Overlay 状态会分别展示。

因此当前 gate 已推进到“启用 ETH watcher 并等待自然 entry”；固定 USD cap 不再属于策略参数。

### 3.7 首轮实盘灰度启动（2026-07-16 HKT）

ETH watcher 已按小资金灰度上线：

| 项目 | 实际值 |
| --- | --- |
| no_agent task | `5d2bb126af99` |
| schedule | `2-14,17-29,32-44,47-59 * * * *` |
| Overlay FSM | `FLAT` |
| ETH 真仓 | flat |
| anchor | `$1,884.35` |
| resting entry | BUY `0.0261 ETH @ $1,695.90` |
| order oid | `496991838964` |
| order namespace | `HODLETH-entry` cloid |
| BTC FSM | `NAKED_LONG`，BTC perp flat |

首轮 watcher 只挂自然 `anchor−10%` entry，没有追价成交。重复轮询与并发检查后交易所始终只有一张
bot-owned ETH entry；没有 ETH position、TP 或 SL，符合 FLAT 状态语义。Dashboard 已显示 ETH Overlay
`FLAT`、anchor 与 entry trigger，Open Positions 仍为 0。

最初每分钟调度与主引擎分钟存在竞态：共享锁虽能防同时变更账户，但可能让主引擎整拍跳过。仅避开
`:01/:16/:31/:46` 仍不够，因为前一分钟启动的 55 秒 watcher 可能跨到主引擎分钟。最终 schedule 同时
排除主引擎分钟及其前一分钟；主引擎继续使用 `1,16,31,46 * * * *`，两者仍共享
`/tmp/hl-btc-hodl_state_engine.lock` 作为第二层互斥。修正后主引擎已成功补跑并刷新 heartbeat。

下一验收点是 entry 自然成交后的真实 ETH qty 对账、TP1/TP2/TP3 与 SL new-first 挂单；在完整 reset
前不得提高 `mult=0.10`、切 PM 或恢复 `unhedge_2x`。

第 4 章及以后继续按后续实盘证据与 PM 迁移结果补充，不提前填写长期收益承诺。
