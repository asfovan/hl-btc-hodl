# HL BTC-HODL 主策略文档 v0

> 状态：**首轮专属回测完成 / 收益口径已对齐 btc-hodl / HL spot adapter、主循环、split watcher 已接入 / VPS songshu 灰度运行中 / NAKED_LONG 多腿已成交**（更新至 2026-07-02 HKT）。本仓目标是把 `btc-hodl unhedge_2x`
> 的核心结构迁移成 **USDC 账户版**：保留 BTC 底仓，用永续多/空作为 overlay；不是继续沿用
> `hl-btc-lever` 的 V-D `LEVERED↔FLAT` 纯 U 本位状态机。
>
> 计价口径：主指标暂定 **BTC 库存增长**，同时强制输出 U 本位 NAV / U-MDD / 负债率 / 强平风险。
> 时区：数据 UTC；用户阅读按北京时间（UTC+8）。
>
> 本文是 `hl-btc-hodl` 仓当前主策略指引。调参纪律：任何参数或执行机制上线前，必须先回 `/home/asfos/projects/binance-backtest` 新增专属回测；
> 本文不能把 `btc-hodl` 或 `hl-btc-lever` 的历史数值直接当成本仓生产结论。

---

## 0. 一句话定义

**用 USDC 账户持有 BTC 底仓，进攻期在底仓上叠一条固定数量 1x BTC 永续多腿；防御期不卖 BTC，
而是平多腿并开全额永续空对冲，空单利润买回 BTC。**

状态机完全参照 `btc-hodl`：base FSM 仍是 `NAKED_LONG ↔ HEDGED`；`unhedge_2x`
的固定 1x 多腿是执行/会计 overlay，不是第三个状态。目标不是做一个更复杂的 V-D，而是做：

```text
spot BTC + fixed 1x perp long  <->  spot BTC + full perp short
```

而不是：

```text
2x perp long  <->  0x USDC flat
```

---

## 0.1 赢家总表

> 口径：币本位，主指标=期末真净 BTC。日期对齐 `btc-hodl` 赢家总表：
> `2024 NOBEAR = 2024-03-01→2025-10-01`；`2023 EX_W6 = 2023-01-09→2025-10-01`。
> 两者均为独立冷启动，不是在长回测中途切窗。

| 类别 | 方案 | 改执行层 | 形态 | 末持币 / 收益 | U-MDD | 关键风险 | 结论 |
| --- | --- | :---: | :---: | ---: | ---: | --- | --- |
| base 锁定 HODL | 现货裸多 ↔ 全额对冲收割，SHORT 利润买币、现货永不卖 | 否 | 1x 无杠杆 | 2024 NOBEAR `1.5295 BTC / +53.0%`；2023 EX_W6 `1.3901 BTC / +39.0%` | 2024 `-30.4%` / 2023 `-34.4%` | 无 2x 多腿；熊市对冲收割更友好 | 防御基座；不是 `hl-btc-hodl` 当前目标主线 |
| unhedge_2x 收盘基线 | base + 平空后额外开 1x 永续多；下次 HEDGE 先平多再开空 | 否(收盘·次开) | ≈2x 多头 | 2024 NOBEAR `3.0277 BTC / +202.8% / 5.63x U`；2023 EX_W6 `6.2816 BTC / +528.2% / 41.73x U` | 2024 `-57.4%` / 2023 `-57.4%` | 负债→资不抵债路径；funding 倒贴；急跌慢一拍 | 进攻增强前身 / B-split 对照基线 |
| ✅ 当前灰度主线 unhedge_2x + naked_stop 盘中触发 | 条件单先平多腿、watcher/主引擎补空；HL spot/UBTC + perp overlay 已接入 | 是(B-split) | ≈2x | 2024 NOBEAR `4.4739 BTC / +347.4% / 8.32x U`；2023 EX_W6 `9.8735 BTC / +887.4% / 65.59x U` | 2024 `-45.6%` / 2023 `-45.6%` | 带熊全程更差；首个 split/UNHEDGE 真实链路尚未发生 | 收益口径已对齐 btc-hodl；当前 mainnet 小额灰度,未完成全链路验收 |

---

## 1. 目标函数

主目标是 **BTC 库存增长**；U 本位指标只作为生存约束。若 BTC 增长依赖不可承受的负债、强平尾部或执行假设，不得上线。

| 指标 | 用途 | 说明 |
| --- | --- | --- |
| 期末净 BTC | 主目标 | `spot_btc + cash / price + perp_pnl / price`，衡量是否真正囤到更多 BTC |
| U 本位 NAV / U-MDD | 风险约束 | 衡量账户真实权益和回撤，避免“币多但资不抵债” |
| 负债 / 现货市值 | 爆仓路径 | USDC 债务或保证金亏损不能超过底仓承载能力 |
| 强平距离 | 尾部风险 | 只看收盘会低估急跌风险，回测必须用 low 做盘中校验 |

---

## 2. 状态机

### 2.1 状态图

```text
默认态:
│  1. NAKED_LONG: 持币裸多吃涨
│  2. unhedge_2x: 额外叠加 fixed 1x perp long ≈ 2x 多头
├─ a. 价格【下穿】大周期 EMA21
└─ b. 从 naked_entry【续跌 naked_stop】 (下跌保护)

⚠️ 以上 a/b 触发任一,均执行:
〔unhedge_2x:先平 perp long(平后 USDC>0 则买回 BTC)〕+〔开 full perp short(与现货 BTC 等额)〕→ HEDGED 态

HEDGED 态(临时对冲:保护 + 收割):
├─ a. 从 short_entry【下跌 TP%】   (下跌收割)
└─ b. 从 hedge_low【最低 15m 收盘价反弹 SL%】 (反转确认,摘对冲吃反弹)

⚠️ 以上 a/b 先触发者走(动作相同),均执行:
〔平空,USDC>0 则买回 BTC(现货永不卖)〕+〔unhedge_2x:再开 fixed 1x perp long〕→ 默认态
```

### 2.2 动作定义

| 动作 | 执行语义 | 结果状态 |
| --- | --- | --- |
| `HEDGE` | 平固定多腿(USDC>0 则买回 BTC)；开与现货 BTC 等额的空腿 | `HEDGED` |
| `UNHEDGE/TP` | 平空；若有正现金利润则买 BTC；按现货 BTC 数量开 1x 多腿 | `NAKED_LONG` |
| `UNHEDGE/SL` | 平空；结算盈亏，USDC>0 则买回 BTC；按现货 BTC 数量开 1x 多腿 | `NAKED_LONG` |
| `HOLD` | 只更新状态锚点，不调仓 | 当前状态 |

### 2.3 与 V-D 的核心区别

| 项 | `hl-btc-lever V-D` | `hl-btc-hodl` |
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
| SL | 3% | HEDGED 期从最低 15m 收盘价反弹摘对冲 | 待回测确认 |
| naked_stop | 5% | NAKED_LONG 续跌保护 | 待回测确认 |
| long_overlay_mult | 1.0 | 现货 BTC 等额多腿 | 待回测确认 |
| rebalance | off | 不做恒定杠杆再平衡 | 设计约束 |

注意：

- `long_overlay_mult=1.0` 表示 `spot 1x + perp long 1x ≈ 2x`。
- 如果未来要扫 `0.5/1.0/1.5` 多腿倍率，应作为新策略族，不能混入当前 `unhedge_2x` 镜像口径。
- 任何参数变更先在 `binance-backtest` 跑跨窗，不在本仓直接调参。

---

## 4. 风险与命门

| 命门 | 要求 | 裁决 |
| --- | --- | --- |
| 真实底仓 | 生产目标必须是 `spot BTC/UBTC + BTC perp overlay` | 纯 perp 模拟底仓只能临时仿真，不可直接上线 |
| 负债 / 强平 | `max_debt_ratio` 初始沿用 `0.60`；强平检查用每根 low | 只挡加注，不主动卖币 |
| perp 保证金来源 | unified account 下 perp 只认 USDC、BTC 不顶；UNHEDGE 买币须留够下轮 perp margin | 见 §6.1;C 方案已落地为 live 预留开关 |
| 成本 | funding、手续费、滑点真实计入 | 不把 funding 当 edge |
| 切换顺序 | 切防御先平多再补空；切进攻先平空、利润买 BTC、再开多 | 必须有 split watcher 或等价确认 |
| 深熊 | 报告同时列全程、EX_W6、各 regime 独立收益和 U-MDD | `unhedge_2x` 深熊未必优，人工切换失败要单独披露 |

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
| `hl-btc-hodl A` | 收盘·次开 | 本仓基础口径 |
| `hl-btc-hodl B-split` | 平多盘中、补空下一拍 | 本仓候选生产口径 |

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

- `scripts/hl_btc_hodl_unhedge2x_ab.py`
- `docs/backtest-result/YYYY-MM-DD_HHMM_hl-btc-hodl-unhedge2x-ab.md`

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

当前仓库已经有三层本地语义：

- `strategy/state_machine.py`：`NAKED_LONG ↔ HEDGED` 判定与成交态更新。
- `bot/coin_accounting.py`：USDC 账户版币本位账本，覆盖平空买币、负债保留、固定 1x 多腿、资金费方向。
- `bot/execution_plan.py`：winner 执行计划，覆盖 `unhedge_2x` 正常切换与 `naked_stop_split` 盘中平多后补空。
- `bot/hl_order_router.py`：把执行计划翻译为 HL 风格 `market_open/market_close/place_trigger/spot_market_buy` 调用。
- `bot/state_engine.py`：串起行情信号、账户快照、状态机、执行计划、订单路由与 JSON 状态保存；默认 report-only，只有 `--execute` 且 `execution_target=mainnet` 才会下单。
- `exchange/hl_client.py`：签名执行客户端，包含 perp 开平、触发单、`UBTC/USDC` spot IOC 买入；`UBTC/USDC` 会解析到 HL 内部 spot coin `@142`。
- `exchange/hl_account.py`：读取 spot UBTC/USDC、BTC perp long/short、equity、reduce-only SL 触发单。

当前执行层状态：

| 问题 | 要求 |
| --- | --- |
| spot BTC/UBTC 下单 | `spot_market_buy()` adapter/主循环/余额读取已接入；live 重试时按真实 free USDC 扫买,不再按纸面 PnL 估算 |
| perp long overlay | NAKED_LONG 固定 1x 多腿已真实成交一次；缺腿 reconcile 受 `max_order_btc` 保护 |
| perp short hedge | HEDGED 全额空腿路由已接入；首个真实补空仍待灰度触发 |
| 多腿幂等 | live 每条腿下单前刷新真实仓位,已完成腿跳过,只补缺口；`market_close` 未成交/挂起会报错 |
| reduce-only 保护 | NAKED_LONG 会维护一张匹配的 SL 触发单；换态/手动平仓会撤旧单,UNHEDGE 当拍补新 stop |
| split watcher | 已接同一 `run_once` 实现；长腿消失后按存档 stop 订单终态归因,不再用当前价启发式 |
| 漏跑处理 | 主引擎会逐根回放本地信号路径并告警 `missed_bars_replayed:N`;live 只执行第一个转移动作,避免一拍补多笔历史单 |
| 账户 NAV | spot + perp + cash 不重复、不漏计；`nav_snapshots.jsonl` append-only |
| 保证金机制 | 已核实为 unified account:USDC 单一池 spot/perp 互通、BTC 不顶 perp 保证金 → **UNHEDGE 全买 BTC 会锁死 perp 开仓**,见 §6.1 |
| 灰度验收 | C 方案已落地,但仍缺真实触发一次平多→补空→平空→买 UBTC→开多全链路;未完成前不扩大仓位 |

运行纪律：

- 不要删除 `data/fsm_state.json`。冷启动会按当前价格/仓位重建 `naked_entry` 或 `hedge_low`;若在深回撤中重建,保护线会整体漂移,必须人工核锚。
- `ledger.usdc` 是 `btc-hodl` paper mirror/诊断口径;LIVE 首个转移后可非 0,但它不是 HL 真实借款账。真实风险看交易所 NAV、保证金与强平价。

### 6.1 HL 保证金机制与资金闭环约束(命门,2026-07-02 核实)

**HL 账户模式与 OKX 统一账户不同,分三种口径:**

- `standard/manual`:spot 与 perp 分账,靠 `usdClassTransfer` 互转;spot 余额**不**顶 perp 保证金。
- **`unified account`(本账户当前口径)**:同种资产单一余额;USDC 在 spot/perp 间互通,但**只统一 USDC**——BTC/UBTC 本身仍不作 perp 抵押。
- `portfolio margin`(2026-06-25 beta):BTC/HYPE 可作 perp 抵押(LTV 0.5)+ 不足自动借贷;门槛账户价值 `>$10,000`(或加权成交量 `>$5M`)且 `<$25M`,超 cap 自动退回 standard。

**当前账户实锤为 unified account**:2026-07-02 读链上,总 USDC 池 `117.03`,其中 spot 侧 `hold 41.4033` == perp `totalMarginUsed 41.4033`(perp 占用直接反映为 spot hold),`spot free 75.63` 两边共用。即 USDC 是**单一池互通**:`spot_market_buy` 与 perp margin 花同一坨钱,平空释放的 USDC 自动回 free 池、无需 `usdClassTransfer`。

**命门:USDC 全买 BTC → perp 开不出仓。** 策略语义是「平空后 USDC>0 全买回 BTC、现货永不卖」;但 perp long/short 在 unified 口径下**只能用 USDC 顶保证金,BTC 不顶**。若 UNHEDGE 把 free USDC 全买成 UBTC,USDC 池归零 → 当拍开 1x long 被拒、下一轮 HEDGE 也开不出 short,状态机与真实仓位脱节。当前 `_execute_event_live.buy_live_free_usdc` 正是 `free×0.999` 全额扫买 → **首个完整 `HEDGE→UNHEDGE` 轮会触发此死锁**。

**回测盲区**:币本位回测里 perp 是名义敞口、不占现金(负债记 `ledger.usdc`,可负=借入),所以回测永远看不到「USDC 被买光、开不出 perp」这层约束。B-split 的 `+347% / +887%` 是在「perp 不占保证金」假设下得到的;实盘能否兑现取决于下面的资金闭环是否闭合。

**三条解法与当前裁决(2026-07-02):**

- A｜开 **portfolio margin** 让 BTC 顶保证金(LTV 0.5)。正好匹配 HEDGED 态(spot BTC + full short = carry trade,spot/perp PnL 互抵、防强平)。代价:自动借贷利息、移除 spot↔perp firewall(**perp 强平会吃 UBTC 囤币,直接冲突「现货永不卖」命门**);且**当前 nav ~$545 < $10,000 门槛,暂不可开**。
- B｜UNHEDGE 买币时**预留下一轮 perp margin**(≈ 目标名义 / 杠杆 × 安全系数),不全买。偏离回测口径 → 必须回 `binance-backtest` 补建模 perp margin 占用后再复核 sizing。
- C｜**已落地**:维持 unified account,但 live 买 BTC 前按 `risk.usdc_reserve_ratio × NAV` 预留 USDC,剩余才买 UBTC。生产默认 `risk.usdc_reserve_ratio: 0.20`;`<=0` 或缺省等价旧的 free USDC 全额买入。该 guard 只改 live `_execute_event_live`,report-only/回测纸面路径暂不变。

参考强平垫(本账户实测维持保证金率 mmr≈4.4% 外推,NAKED_LONG long 腿,`mult=1.0`):

| 预留 USDC(占 NAV) | perp 强平价(现价下方) | 评价 |
| --- | --- | --- |
| 10% | ≈ −6.7% | 太薄,日内可击穿 |
| 15% | ≈ −13% | 偏紧 |
| **20%(生产默认)** | ≈ −21% | 接近当前 21.5%→−25% 安全度 |
| 25% | ≈ −29% | 更稳、囤币略慢 |

**当前处置**:C 方案已落地为 live 风控开关;首个完整 `HEDGE→UNHEDGE→NAKED_LONG` 全链路灰度仍需实测,完成前不扩大仓位。纸面/回测与 live 的买币口径偏差是已知事项,后续由 B 方案在 `binance-backtest` 建模 perp margin 占用后统一。

---

## 7. 裁决过程记录

### 2026-06-29 20:33 HKT：首轮专属 A/B-split 回测，口径对齐 btc-hodl 赢家总表

报告：`/home/asfos/projects/binance-backtest/docs/backtest-result/2026-06-29_2033_hl-btc-hodl-aligned.md`。

- 回测口径改为完全对齐 `btc-hodl` 赢家总表：`2024-03-01→2025-10-01` 与 `2023-01-09→2025-10-01`，两段均独立冷启动。
- 旧报告里的 `W2-W5 +135.8%` 是生产候选裁决窗口，不是 `btc-hodl` 赢家总表收益口径，容易误读，已从主表移除。
- B-split 对齐后：2024 NOBEAR `4.4739 BTC / +347.4% / 8.32x U`；2023 EX_W6 `9.8735 BTC / +887.4% / 65.59x U`。
- 裁决：收益口径已对齐 `btc-hodl`；B-split 是当前候选主线，但 `hl-btc-hodl` 仍缺 HL spot/UBTC 底仓执行、perp overlay、split watcher 和灰度验收，不能直接生产。

### 2026-06-29 21:10 HKT：winner 执行层本地语义对齐

- 新增 USDC 账户版本地账本：正 USDC 才买 BTC，负 USDC 完整保留为债；`UNHEDGE` 后开固定数量 1x 多腿，不做 1h 再平衡。
- 新增 winner 执行计划：`HEDGE` 先平多腿、买回正现金利润、再开全额空；`UNHEDGE` 先平空、利润买 BTC、再开 1x 多腿。
- 新增 B-split 本地语义：`naked_stop` 条件单盘中平多腿后，`complete_split_hedge` 按触发价记平多、按当前 proxy 开全额空，并把 FSM 推到 `HEDGED`。
- 新增 HL order router：perp 多/空切换、reduce-only 平仓、reduce-only SL 触发单已经能路由为 HL 风格调用；spot/UBTC 买入仍需要单独实盘适配。
- 裁决：代码已对齐 winner 的本地账本/执行计划/订单路由，但仍未接 HL spot/UBTC 真实买入、持仓轮询、订单幂等和灰度验收，因此仍不能 mainnet。

### 2026-06-29 21:32 HKT：补 HL spot/UBTC adapter

- 新增 `exchange/hl_client.py`：兼容 `HL_PRIVATE_KEY/HL_WALLET_ADDRESS` 与 `HL_SECRET_KEY/HL_ACCOUNT_ADDRESS` 两套 env 命名；真实实例化时拒绝 testnet base URL。
- `spot_market_buy("UBTC/USDC", qty_btc_est=...)` 会解析为 HL 内部 spot coin `@142`，再用 SDK `market_open(..., is_buy=True)` 下 aggressive IOC 买单。
- router 的 spot 路径已从“需要外部适配器”改为可调用 `spot_market_buy`；fake live 测试已覆盖。
- 裁决：spot adapter 已补，但状态机主循环还未把 signal → execution event → route → real client → state save 串起来；仍需小额 dry-run/mainnet 灰度后才能允许自动买 UBTC。

### 2026-06-29 21:55 HKT：主循环串联与账户监控

- 新增主循环 `bot/state_engine.py`：读取 market signal、账户 snapshot、JSON state，按新 bar 触发 `decide()`，生成执行计划并路由到 `HyperliquidHodlClient`。
- 新增账户监控 `exchange/hl_account.py`：读取 spot UBTC、USDC free/hold、BTC perp long/short、equity、open SL triggers。
- 新增 NAKED_LONG overlay 对齐：若账户有 UBTC 现货但 perp 多腿不足，report-only 会显示待补多腿；live 下同样受 `max_order_btc` 硬保护。
- 新增 live 硬保护：`execution.max_order_btc` 当前为 `0.01`，覆盖当前约 `0.00673 UBTC` 的全量 overlay 灰度；任何 live 路由超过该数量直接拒绝。
- live 开 perp 前会按配置显式设置 `BTC` cross leverage，当前 `execution.leverage=10`。
- 执行纪律：report-only 不下单、不保存状态；只有 `--execute` 且 `execution_target=mainnet` 才会下单并保存新状态。
- 裁决：主循环已具备 dry-run 与 fake-live 覆盖；真实 mainnet 仍只允许小额灰度，先跑 report-only 核对账户快照，再由人工确认具体测试数量。

### 2026-06-29 23:13 HKT：真实数量 NAKED_LONG overlay 灰度

- 用户确认按真实数量测试；配置切到双闸门：`execution_target=mainnet` + CLI `--execute`，并把 `max_order_btc` 调到 `0.01` 覆盖当前底仓。
- report-only 核对：账户 `spot_ubtc=0.00672731`、`usdc_free≈99.92`、无 perp long/short，计划补 `BTC long 0.0067273081`。
- 第一次 live 先被保护挡住：`execution_target=none`，未下单。
- 第二次 live 开多腿时发现 HL SDK size 精度限制，补了按 `szDecimals` 向下取整；实际多腿成交为 `0.00672 BTC @59172`。
- 随后挂 reduce-only SL 时发现 trigger 价格精度限制，补了 HL wire price 取整；SL 已 resting，订单号 `482912739510`，交易所显示 `trigger=56135.0 / sz=0.00672`。
- 当前状态：`NAKED_LONG`，现货 `0.0067273081 UBTC`，perp long `0.00672 BTC @59172`，perp short `0`，USDC free 约 `59.7`。本地 `data/fsm_state.json` 已保存对应状态与 SL 锚。
- 裁决：NAKED_LONG 进攻态真实下单链路已打通；下一次需灰度验证的是 `naked_stop` 触发后的平多与补空 split 流程，以及之后的 `UNHEDGE` 平空买 UBTC 再开多流程。

### 2026-07-02 HKT：执行层加固与文档对齐

- `bot/state_engine.py` live 执行改为按真实仓位逐腿幂等:已平的 long/short 不重复平,已开的 short/long 只补缺口;买回 BTC 使用真实 `spot_usdc_free`,不再按纸面 PnL 估算。
- 漏跑处理改为从 `load_market_signals()` 逐根回放 FSM 判据,避免穿越型下穿信号蒸发;漏跑时报告 `missed_bars_replayed:N`。
- `naked_stop` split 归因改用存档 stop 订单终态,不再用当前价反弹启发式;手动平仓/stop 未触发时不强行补空。
- long-stop 维护会撤多余/旧触发单;UNHEDGE live 转回 NAKED_LONG 当拍补保护单,减少 15m 保护空窗。
- `exchange/hl_client.market_close()` 现在拒绝 resting/未成交/零成交响应,避免把未平仓误当成功。
- 文档状态改为:VPS songshu 灰度运行中,但首个 split/UNHEDGE 全链路仍未真实发生;完成前不扩大仓位。

### 2026-07-02 HKT：HL 保证金机制核实 + 资金闭环命门(见 §6.1)

- 起因:确认「若 USDC 全买成 BTC,perp 用什么保证金」。链上核实当前账户为 **unified account**:总 USDC 池 `117.03`,spot `hold 41.4033` == perp `totalMarginUsed 41.4033`,USDC 单一池 spot/perp 互通、`spot_market_buy` 与 perp margin 同源。此前文档「spot/perp 分账、平空利润到不了 spot」的说法作废。
- 但 unified 只统一 USDC,**BTC/UBTC 不顶 perp 保证金**(那是 portfolio margin 的能力,2026-06-25 beta 才 BTC LTV 0.5,且账户价值须 `>$10,000`,当前 `nav~$545` 不够门槛)。
- **命门**:策略「USDC 全买 BTC」与「perp 需 USDC 保证金」在 unified 下互斥;`buy_live_free_usdc` 全额扫买会让首个完整 `HEDGE→UNHEDGE` 轮锁死 perp 开仓。回测币本位口径看不到此约束(perp 名义不占现金)。
- 当时待决策解法 A(portfolio margin)/B(预留 margin,回回测)/C(加 margin 预留 guard)记于 §6.1;随后已按 C 方案落地,见下一条记录。

### 2026-07-02 HKT：C 方案落地:live 买币前预留 USDC

- 新增 `risk.usdc_reserve_ratio`,生产默认 `0.20`;live 买 BTC 前先预留 `ratio × NAV` 的 USDC,只用剩余 `free×0.999 - reserve` 买 UBTC。
- `_execute_event_live` 两处 live 买币入口均改用同一纯计算 helper;`ratio<=0`/缺省保持旧行为,`min_notional_usd` 与 `max_order_btc` 保护不变。
- live 启动时若 `0 < usdc_reserve_ratio < 1/(1+leverage)` 会报告 `usdc_reserve_ratio_too_low_for_perp_margin:<ratio>` 告警,不阻断。
- 裁决:C 方案解决首轮 UNHEDGE 买光 USDC 后 perp 开不出仓的实盘死锁;纸面/回测口径仍待 B 方案建模统一。
