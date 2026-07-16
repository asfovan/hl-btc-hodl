# hl-btc-hodl ETH Overlay（同账户 CROSS / 未来 PM）开发改造方案

> 状态：**首轮组合回测、代码改造和 unified report-only 已完成；动态 sizing 小资金灰度已上线，当前 FLAT 并挂自然回撤 ETH entry**。
>
> 本文是开发/改造方案，不是新的权威策略裁决。当前生产仍以
> `docs/hl-btc-hodl-strategy.md` 和 `AGENTS.md` 为准：BTC 仍为 `base`，ETH Overlay 进入同账户小资金灰度，
> BTC split watcher 禁用。回测、代码和 report-only 结论已同步到主文档第 3 章。
>
> 提案日期：2026-07-16 HKT。
>
> **2026-07-17 生产覆盖：**用户确认恢复原 Overlay 的 `1.0x SPOT BTC` 定义，并将 ETH cross
> 杠杆改为 `10x`；本文其余 `0.10x/5x` 内容仅保留为此前灰度方案记录，不再代表生产配置。

## 0. 本方案的核心裁决

本次改造不再沿用当前代码的“独立 HL 子账户 + BTC perp Overlay”，而是改为：

```text
同一个 hl-btc-hodl 主账户
├─ UBTC spot：BTC 底仓
├─ BTC perp：base / unhedge_2x 主状态机
└─ ETH perp LONG：额外 Overlay 状态机
```

明确边界：

1. **Overlay 标的从 BTC 改为 ETH**，解决 Hyperliquid 同账户只有一条 BTC perp 净仓、BTC 多腿与 BTC 空腿互相抵消的问题。
2. **Overlay 与 BTC 主策略共用同一个账户、同一个抵押品池**；不使用独立子账户，不使用 isolated margin。
3. 当前小资金阶段先在 **unified account + 充足 USDC + ETH cross** 下做真实小额执行/状态机灰度。
4. 正式扩资且满足资格后，将同一账户迁移为 **portfolio margin（PM）**；ETH Overlay 继续使用 cross，共享 BTC/USDC 等组合抵押品。
5. 采用该架构的前提是接受整个组合账户的尾部风险：赌账户总体不会爆仓，并由人工在深熊阶段切换/降风险/暂停。
6. 自动风险控制只负责：数据错误、真仓错误、重复订单、错误加仓和保证金不足时拒绝**新增**风险；不因正常浮亏、单腿强平距离或 isolated 预算耗尽而自动割掉已有 ETH LONG。
7. 原 Overlay 状态机的策略级 TP/SL 是否保留，与“账户是否 isolated”是两件事。首轮回测已将灰度默认收敛为 `drop 10% / mult 0.10 / SL 5% / TP 1R、1.5R、2R / 仅 NAKED_LONG 新入场`；1.0x 与无 SL 保留为研究对照。

## 1. 为什么 ETH 可以叠在 BTC 主引擎之上

### 1.1 BTC Overlay 在 HL 同账户不可行的机械原因

Hyperliquid 对同一账户、同一 perp asset 使用单一净仓 `szi`。如果 base 和 Overlay 都交易 BTC perp：

- base `HEDGED` 需要 BTC SHORT≈UBTC；
- Overlay 需要 BTC LONG；
- 交易所最终只保留二者相减后的 BTC 净仓；
- base 会把净空不足当成欠仓补空，Overlay 又会把净多不足当成欠仓补多，两个执行器会互相对冲和追单。

### 1.2 ETH Overlay 的隔离维度

ETH perp 是不同 instrument：

- BTC 主状态机只拥有 BTC perp；
- ETH Overlay 只拥有 ETH perp；
- BTC LONG/SHORT 不会与 ETH LONG 净额抵消；
- 两条状态机可以独立持久化锚点、订单 ID、TP/SL 和成交历史；
- 保证金和账户权益仍在同一账户共享，符合“整个组合共同承担风险”的设计。

### 1.3 与 btc-hodl 的相同点和不同点

相同点：

- Overlay 是主状态机之外的额外 LONG 状态机；
- 新 entry 必须依赖主引擎成功 heartbeat；
- 主引擎失效时禁止未来 entry，已有仓只做状态机允许的保护/退出维护；
- 独立订单命名空间、独立状态文件和独立 TP/SL 对账。

不同点：

- `btc-hodl` 用 OKX `BTC-USDT-SWAP` 与 `BTC-USD-SWAP` 两个同 underlying instrument；
- 本方案用 HL `BTC` 与 `ETH` 两个不同 underlying；
- 因此 ETH/BTC 相关性、beta、funding 和基差会改变组合收益/回撤，不能直接继承 BTC Overlay 回测数字。

## 2. 风险哲学：全账户承载，而不是单腿隔离

本方案按用户确认的策略前提设计：

- unhedge_2x / Overlay 是高波动进攻增强，不以传统 U 本位低回撤为目标；
- 现货底仓不因正常下跌卖出；
- 不用 isolated margin 把 ETH 腿限制成一个局部、先于总账户清算的小仓；
- 不建立独立 ETH 子账户，避免主账户仍有承载能力时 ETH 腿因局部抵押品不足被提前清算；
- 接受 PM 下所有 cross 仓位和 eligible spot collateral 共同进入账户级清算计算；
- 最大尾部风险仍是“人工避深熊失败 + BTC/ETH 同跌 + ETH LONG 亏损 + BTC 抵押价值下降 + 借款/资金费累积”。

“跌了就死扛”在执行层的含义：

1. 不因单腿 liquidation distance 自动平 ETH；
2. 不因账户短时浮亏自动降 ETH 仓；
3. 风险阈值触发时只冻结新 entry/加仓并强告警，已有仓按 Overlay 状态机继续运行；
4. 真正的深熊去风险由人工 kill-switch 决定；
5. 交易所订单、真仓或数据异常仍必须 fail-closed，不能把“死扛”解释成允许重复下单或带错仓运行。

## 3. 账户模式路线

### 3.1 当前灰度：Unified Account

当前账户约 `$500` 级 NAV，尚未达到 PM 的常规账户价值门槛。灰度阶段采用：

```text
account_mode = unified
BTC base perp = cross
ETH Overlay perp = cross
collateral = shared USDC
```

当前账户可直接进入小资金灰度；代码在挂 ETH entry 前必须实时计算：

```text
可用于 ETH 的 USDC
= spot_usdc_free
- BTC 主策略下一次 full SHORT 所需保证金储备
- 手续费/滑点/运行缓冲
- 已被 ETH 与其他 cross 仓占用的保证金
```

储备不足时只拒绝新 ETH entry，不平已有 ETH 仓，不改变 BTC FSM。

### 3.2 正式扩资：Portfolio Margin

根据 HL 官方文档（2026-07-16 查阅）：

- PM 把 eligible spot balances 与所有 cross perp positions 放在同一组合中计量；
- 当前 eligible 资产包括 HYPE、BTC、USDC、USDT；BTC LTV 为 0.5；
- PM 资格：master weighted volume `>$5M` 或 account value `>$10k`，且 account value `<$25M`；
- supply/borrow cap 触顶时可能 fallback 到非 PM 行为；
- `portfolio_margin_ratio > 0.95` 时账户进入可清算状态；
- 清算顺序不保证先 perp 或先 borrow；
- 子账户在 PM 下仍分别计量，但本方案不使用独立 ETH 子账户。

官方依据：

- <https://hyperliquid.gitbook.io/hyperliquid-docs/trading/portfolio-margin>
- <https://hyperliquid.gitbook.io/hyperliquid-docs/trading/account-abstraction-modes>
- <https://hyperliquid.gitbook.io/hyperliquid-docs/trading/margining>

PM 在本方案中的作用不是“降低 ETH 单腿风险”，而是让 BTC 现货、BTC perp、ETH perp 和稳定币余额共同承担组合波动。PM 迁移必须是独立上线 gate，不能只修改网页账户类型后继续运行旧监控代码。

## 4. 组合状态模型

### 4.1 BTC 主 FSM

当前灰度：

```text
base / NAKED_LONG = UBTC spot，BTC perp flat
base / HEDGED     = UBTC spot + BTC perp SHORT≈spot
```

未来若用户批准恢复 unhedge_2x：

```text
unhedge_2x / NAKED_LONG = UBTC spot + BTC perp LONG≈spot
unhedge_2x / HEDGED     = UBTC spot + BTC perp SHORT≈spot
```

### 4.2 ETH Overlay FSM

状态机结构保持不变，但新入场增加 BTC 状态门：

```text
FLAT
  ├─ 维护 ETH 高水位 anchor
  └─ ETH 跌至 anchor × (1 - drop_trigger)
         ↓ 仅 BTC NAKED_LONG 且所有 gate 通过时 maker/cross entry
LONG
  ├─ TP1 = entry + 1R，平 50%
  ├─ TP2 = entry + 1.5R，平 25%
  ├─ TP3 = entry + 2R，平 25%
  └─ SL = entry × (1 - sl)，平剩余并重置 anchor
```

其中 `R=drop_trigger`。首轮回测后的开发默认：

```yaml
drop_trigger: 0.10
mult: 0.10
sl: 0.05
tp_ladder: [1.0, 1.5, 2.0]
tp_splits: [0.50, 0.25, 0.25]
```

首轮回测已完成以下对照：

- `sl=0` 无策略 SL；
- `sl=5%` 当前状态机；
- SL 遭遇 5/50/100bp 滑点、完全未成交与 ETH beta 放大路径；
- `HEDGED` 允许/禁止新 entry A/B。

裁决：灰度采用 `SL=5%`、`mult=0.10`，BTC `HEDGED` 时禁止新 entry；已持 ETH LONG 不因 BTC 状态切换自动平仓。

这三组结果由用户 review 后决定生产 ETH Overlay 是否保留 SL。账户层面无论哪组都不使用 isolated liquidation stop。

### 4.3 组合笛卡尔积

组合合法状态为：

| BTC FSM | ETH Overlay | 合法真实仓位 |
| --- | --- | --- |
| base NAKED_LONG | FLAT | UBTC；BTC flat；ETH flat |
| base NAKED_LONG | LONG | UBTC；BTC flat；ETH LONG |
| base HEDGED | FLAT | UBTC；BTC SHORT≈spot；ETH flat |
| base HEDGED | LONG | UBTC；BTC SHORT≈spot；ETH LONG |
| unhedge_2x NAKED_LONG | FLAT/LONG | UBTC + BTC LONG≈spot；ETH flat/LONG |
| unhedge_2x HEDGED | FLAT/LONG | UBTC + BTC SHORT≈spot；ETH flat/LONG |

重要：`HEDGED + ETH LONG` 不再是全组合 delta-neutral。BTC 方向基本被对冲，但账户仍保留 ETH beta；这是策略选择，必须在组合回测中披露，不能由代码假设为中性。

## 5. ETH Overlay sizing 改造

现有 HL Overlay 代码使用：

```text
notional = mult × shared_btc × overlay_price
```

当 overlay_price 从 BTC 改为 ETH 后，该公式单位错误：BTC 数量乘 ETH 价格不等于 BTC 底仓市值。

改造后统一用 USD 名义：

```text
btc_inventory_usd = live_spot_btc × live_btc_price
target_eth_notional_usd = mult × btc_inventory_usd
target_eth_qty = target_eth_notional_usd / eth_entry_order_price
```

真实下单还要依次应用：

1. ETH `szDecimals` 向下取整；
2. HL 最小名义额；
3. unified/PM 账户级新增风险 gate；
4. 已有 ETH LONG 与 bot-owned resting entry 的缺口扣减。

`max_order_notional_usd` / `max_position_notional_usd` 保留为可选灾难熔断接口，但当前生产值为 0，
语义是“不设固定 USD cap”，不得截断 SPOT BTC 驱动的 0.10x 动态 sizing。

不再复用 `max_order_btc` 约束 ETH，避免把不同资产数量单位混在一起。

## 6. 配置提案

review 后建议配置形态：

```yaml
execution:
  execution_target: mainnet
  # 当前 unified；PM 迁移验收后再改 portfolio_margin。
  expected_account_mode: unified

strategy:
  overlay:
    enable: true                  # 当前 NAV 小资金灰度
    symbol: ETH
    account_scope: main           # 禁止独立 env/子账户
    margin_mode: cross            # 禁止 isolated
    require_main_engine: true
    main_engine_max_age_seconds: 1200

    drop_trigger: 0.10
    mult: 0.10
    sl: 0.05
    tp_ladder: [1.0, 1.5, 2.0]
    tp_splits: [0.50, 0.25, 0.25]
    leverage: 5
    allow_entry_when_hedged: false

    sizing_basis: btc_spot_market_value
    max_order_notional_usd: 0     # 0 = 无固定 cap，按 SPOT BTC 动态 sizing
    max_position_notional_usd: 0  # 0 = 无固定 cap

    state_path: data/eth_overlay_state.json
    nav_store: data/eth_overlay_nav.jsonl
```

生产配置校验必须拒绝：

- `symbol=BTC`；
- `account_scope!=main`；
- `margin_mode=isolated`；
- heartbeat gate 关闭；
- account mode 与配置不符；
- PM 模式下 PM snapshot/ratio 不可读取。

## 7. 主引擎生命周期与 heartbeat

### 7.1 独立状态机，不独立风险账户

ETH Overlay 保留独立状态机/订单维护循环，但所有账户读取和交易都使用主账户凭据：

```text
main engine（15m）
  └─ 成功完成行情、BTC 真仓不变量、订单后确认
       └─ 写 main_engine_heartbeat_ms

ETH overlay watcher（快轮询/每分钟 wrapper）
  ├─ 读同一主账户 ETH 仓位与订单
  ├─ heartbeat 新鲜 → 可维护 future entry + existing LONG
  └─ heartbeat 过期 → 撤 FLAT entry、禁止新仓；existing LONG 只维护状态机退出单
```

“独立 watcher”只代表调度/状态机独立，不代表子账户或保证金隔离。

### 7.2 heartbeat 不能复用 `fsm_state.updated_at`

当前 `resync_after_pause.py` 会更新 FSM `updated_at`。若 Overlay 直接把它当 heartbeat，人工 resync 会被误判为主引擎已经正常运行。

必须新增专用 heartbeat：

```text
data/main_engine_heartbeat.json
或 BotState.main_engine_heartbeat_ms
```

只允许在以下条件全部成功后写入：

1. `--execute` 第二闸成立；
2. mainnet target 成立；
3. 行情与 BTC snapshot 成功；
4. BTC FSM/真仓不变量成立；
5. 本轮任何订单已完成交易所真仓确认；
6. FSM 成功落盘。

report-only、dry-run、resync、GAP freeze、网络失败和 invariant failure 均不得续租。

## 8. 同账户并发与锁

BTC 主引擎和 ETH watcher 虽交易不同资产，但共享 USDC/PM 风险池。必须增加账户级互斥：

```text
/tmp/hl-btc-hodl_account_mutation.lock
```

规则：

- 主引擎执行订单和交易后确认期间持有 account lock；
- Overlay watcher 每个 poll 只在读真值→算 sizing→下单→确认的短临界区持锁，sleep 时释放；
- Overlay watcher 自身仍保留 anti-overlap wrapper lock；
- 所有路径统一锁顺序，禁止 state lock/account lock 反向嵌套；
- 拿不到 account lock 时跳过当前 poll，不报业务错误、不下单；
- 账户余额和 PM ratio 必须在拿到 account lock 后重新读取，不能使用锁前快照 sizing。

## 9. 行情与账户真值

### 9.1 ETH 行情

Overlay 使用独立 ETH 数据：

- ETH live midpoint/mark；
- ETH 15m closed candle（anchor/触发与回测口径按最终裁决）；
- 连续性、重复 open、陈旧度、有限正价校验与 BTC 行情同级；
- ETH 数据失败只冻结 Overlay，不冻结 BTC 主状态机；
- BTC 数据/主引擎失败时 Overlay 禁止新 entry，但已有 ETH LONG 的交易所 reduce-only exits 仍可维护。

### 9.2 多资产 snapshot

扩展账户监控，一次逻辑快照至少包含：

```text
spot_btc / spot_usdc_free
BTC perp qty / entry / uPnL
ETH perp qty / entry / uPnL
BTC orders
ETH bot-owned orders
account value / margin used
account abstraction mode
PM ratio / borrow balances / interest（PM 模式）
```

BTC invariant 只检查 BTC；ETH invariant 只检查 ETH，不能把合法 ETH LONG 报成 base `unexpected perp long`。

### 9.3 PM 专用真值

HL 官方说明 unified/PM 下余额和 holds 主要体现在 spot clearinghouse state，单个 perp DEX user state 可能不具备完整账户意义。开发阶段必须先核定 SDK/API 的 PM snapshot 结构，再实现：

- account mode 探测；
- portfolio balance；
- portfolio maintenance requirement；
- portfolio liquidation value；
- portfolio margin ratio；
- borrow/supply cap fallback；
- USDC borrow principal 与利息。

旧 `equity_usd + spot_btc × price` 只能继续作为展示口径，不能直接充当 PM 下单 gate。

## 10. 订单所有权与幂等

ETH Overlay 必须使用独立 bot order namespace，例如：

```text
HODLETH-entry
HODLETH-tp1
HODLETH-tp2
HODLETH-tp3
HODLETH-sl
```

要求：

- 只接管 namespace 内 ETH 订单；未知/人工 ETH 订单触发 freeze，不自动撤；
- ETH SHORT 永远非法；发现 SHORT 时冻结所有新增风险并报警；
- FLAT 最多一张 bot-owned entry；
- LONG 的 TP/SL 数量合计不得超过真实 remaining qty；
- 替换 SL 继续使用 new-first，确认新保护单成功后才撤旧单；
- POST 返回成功不等于目标完成，必须读取订单状态/真实 ETH qty；
- ReadTimeout 后先按稳定订单 ID 查单，不能直接重发；
- partial fill 后只按真实缺口补订单/锚点；
- dry-run/report-only 严格零订单、零状态写。

## 11. 状态与会计

ETH 独立状态文件：

```text
data/eth_overlay_state.json
```

建议字段：

```text
symbol=ETH
state=FLAT/LONG
anchor
entry_px
contracts_open
contracts_remaining
tp_done bitmap
entry_oid/cloid
tp1/2/3 oid/cloid
sl_oid/cloid
realized_usd
funding_usd
updated_ms
last_truth_ms
```

真实 ETH position 与交易所 fills/funding 是主账；本地状态只保存路径依赖锚点与订单 ownership。不能用纸面 PnL 决定 live sizing。

ETH NAV 遥测：

```text
data/eth_overlay_nav.jsonl
```

记录 `{ts, account_value, eth_qty, eth_entry, eth_upl, overlay_state, account_mode, pm_ratio}`。总账户 NAV 与 ETH 贡献必须避免重复计算。

## 12. 代码改造清单

| 文件 | 改造 |
| --- | --- |
| `strategy/overlay_machine.py` | 保留纯价格状态机；去除 BTC/OKX 命名；支持 review 后的 SL on/off 参数 |
| `bot/overlay_state.py` | 状态文件改为 ETH 命名；增加 symbol/truth/account-mode 字段与迁移校验 |
| `bot/overlay_leg.py` | 去掉独立 env/client/account；改用主账户 ETH；USD 名义 sizing；cross only；同账户储备/PM gate |
| `bot/overlay_watcher.py` | 主账户 account lock；专用 heartbeat；错误非零退出；现有 LONG protect/drain 语义 |
| `bot/state_engine.py` | 成功 mainnet tick 写专用 heartbeat；BTC invariant 忽略合法 ETH；暴露组合快照辅助函数 |
| `exchange/hl_account.py` | 支持一次读取 BTC+ETH，多资产 orders，account abstraction/PM 状态 |
| `exchange/hl_client.py` | ETH size/price 规则、稳定 cloid、cross leverage/订单恢复；不得创建 isolated position |
| `bot/config.py` | ETH/main/cross/account-mode/名义上限/heartbeat production validation |
| `configs/config.yaml` | 增加 ETH Overlay 配置，开发初期 `enable=false`、notional caps=0 |
| `bot/daily_report.py` | 增加 ETH Overlay、组合 exposure、USDC reserve、PM ratio/borrow/interest 段 |
| `bot/reporting.py` | 主卡显示 BTC FSM 与 ETH Overlay，不把 ETH LONG 当 BTC invariant 错误 |
| `scripts/run_overlay_watcher.sh` | 改名/注释为 ETH same-account watcher；保留第二实盘闸与非零 rc |
| `scripts/smoke_eth_overlay.py` | 新增默认 dry-run 的受控真实订单冒烟工具 |
| `tests/` | 删除独立子账户假设测试，新增同账户 ETH/PM/并发/幂等覆盖 |

正式开发批准后，还要同步：

- `AGENTS.md` P0；
- `docs/hl-btc-hodl-strategy.md`；
- VPS songshu wrapper/job；
- Dashboard `hl-btc-hodl` ETH Overlay 展示。

## 13. 回测要求

回测必须在 `/home/asfos/projects/binance-backtest` 新增组合级 harness，而不是只把原 BTC Overlay 的 symbol 替换成 ETH。

### 13.1 组合资产

```text
UBTC/BTC spot inventory
BTC perp base/unhedge_2x
ETH perp Overlay
USDC cash/borrow
BTC/ETH funding
PM collateral/maintenance model
```

### 13.2 必跑策略组

| 组 | BTC 主策略 | ETH Overlay |
| --- | --- | --- |
| A | base | off |
| B | unhedge_2x split | off |
| C | base | ETH SL5 |
| D | unhedge_2x split | ETH SL5 |
| E | unhedge_2x split | ETH no-SL 死扛 |
| F | D/E + 人工避熊情景 |

### 13.3 必跑风险情景

- NOBEAR、EX_W6、完整带熊窗口；
- 2022 式无反弹深熊；
- BTC/ETH 相关性上升、ETH beta 扩大；
- 15m low、开盘跳空、SL/TP 未成交；
- 人工避熊延迟 0/1/3/7 天；
- PM BTC LTV 0.5；
- USDC 自动 borrow 与利息；
- BTC/ETH funding 正反敏感性；
- borrow/supply cap fallback；
- 当前 unified 与未来 PM 两套保证金模型。

### 13.4 必须输出

```text
期末真净 BTC
期末 USD NAV / U 倍数
U-MDD
BTC 本位 MDD
ETH realized/unrealized PnL
BTC/ETH funding
USDC 最大借款与利息
最坏 portfolio_margin_ratio
BTC/ETH maintenance requirement
最薄跳空缓冲
是否账户级清算
人工避熊触发次数与延迟损失
```

回测输出必须明确：收益提高来自 ETH beta、择时、funding 还是额外杠杆，不能只看期末倍数。

### 13.5 首轮回测完成记录（2026-07-16）

证据位于：

- `/home/asfos/projects/binance-backtest/scripts/hl_btc_hodl_eth_overlay_backtest.py`
- `/home/asfos/projects/binance-backtest/docs/backtest-result/2026-07-16_hl-btc-hodl_eth-overlay_aligned-sweep.md`

完成项：

- BTC/ETH 5m 与 funding 对齐到 2021-10，主窗口仍严格使用 2023-01-09 起点；
- NOBEAR、EX_W6、FULL_W6、W6_ONLY 四窗独立冷启动；
- 2022-01-01→2023-01-09 历史深熊独立压力窗；
- BTC base 与 unhedge_2x split 在 ETH off 时逐窗对拍既有模拟器；
- `drop × mult × SL` 24 格扫参、HEDGED entry A/B、人工避熊延迟、SL 滑点/未成交、ETH beta 压力；
- HL 官方 PM 代理：BTC LTV 0.5、清算阈值 0.75、BTC/ETH 首档 MMR 1.25%/2.0%、20U borrow offset 与借款本金。

灰度候选：`drop10% / mult0.10 / SL5% / 仅 NAKED_LONG 新入场`。它不是长期生产赢家；只有完成
同账户 report-only 与真实 USDC/保证金 snapshot 已通过；当前进入全生命周期小额成交和故障恢复验收。

## 14. 测试计划

### 14.1 纯函数

- ETH anchor/entry/TP/SL 公式；
- SL on/off；
- TP partial bitmap；
- ETH USD notional sizing 和 szDecimals；
- BTC inventory USD 基数；
- unified reserve gate；
- PM ratio/borrow gate。

### 14.2 编排与故障注入

- BTC HEDGED + ETH LONG 合法；
- BTC invariant 不读取 ETH 为 BTC long；
- ETH SHORT/人工 ETH order 冻结；
- heartbeat 仅由成功 mainnet tick 续租；
- resync 不续租 heartbeat；
- base GAP freeze 时 ETH 禁止新 entry；
- 已有 ETH LONG 在 heartbeat 过期后不被强平，只维护策略退出单；
- 主引擎与 watcher account lock 互斥；
- partial entry、partial TP、SL replace；
- POST ReadTimeout 后查单恢复；
- snapshot stale/PM API unavailable；
- dry-run/report-only 零写；
- mainnet config 禁止 isolated/独立 account。

### 14.3 全量 gate

```bash
.venv/bin/python -m pytest tests/ -q
.venv/bin/python -m compileall bot exchange strategy scripts
bash -n scripts/*.sh
```

## 15. 实盘灰度流程

### Phase 0：开发前

1. 用户 review 本文并确认 §18 决策项；
2. 回测仓完成组合级回测；
3. 主文档和 AGENTS P0 同步新裁决；
4. 当前 BTC 主引擎继续运行，ETH Overlay 不接生产。

### Phase 1：代码部署但完全关闭（已完成）

1. `overlay.enable=false`；当时 caps=0 仅作关闭态配置；
2. 本地/VPS 全量测试；
3. report-only 读取同一账户 BTC/ETH/USDC；
4. 核对 account mode、ETH size step、最小名义和 cross 设置；
5. Dashboard/日报只显示，无订单。

### Phase 2：只读资金 gate（已完成）

1. 读取真实 free/hold、BTC 下一次 full SHORT 所需保证金；
2. 计算 ETH 灰度订单后的剩余储备；
3. `available-after-maintenance` 覆盖 BTC short 初始保证金 + ETH 初始保证金 + `$10` 缓冲；
4. 用户确认当前 NAV 灰度风险可承受，无需额外注资。

### Phase 3：受控执行冒烟

使用 `scripts/smoke_eth_overlay.py`，默认 dry-run，实盘需要三闸：

```text
--execute
--confirm-main-account
--confirm-notional-usd <review 值>
```

冒烟只验证交易所机械链路：

1. 小额 ETH cross entry；
2. 真仓确认；
3. TP/SL reduce-only 挂单；
4. 修改保护单 new-first；
5. 小额 partial close/full close；
6. 订单、fills、state、日报逐笔对账；
7. 冒烟状态文件与生产 Overlay state 隔离，不能伪造生产 anchor。

### Phase 4：生产状态机自然触发

1. 配置使用 `0.10 × SPOT BTC 市值` 动态 sizing，不设固定 USD cap；
2. 先启动主引擎 heartbeat；
3. 启动 ETH watcher；
4. 让 FLAT anchor 与 entry 按真实 ETH 行情自然维护；
5. 不人为追价补已错过 entry；
6. 等第一笔自然 entry、TP/SL/reset 全链路完成；
7. 验收前不扩大 notional。

### Phase 5：正式 PM 迁移

PM 资格满足后单独执行，见 §17；不能与 ETH Overlay 首次实弹同一天切换，避免同时改变账户模型和策略执行。

## 16. 暂停、回滚和故障语义

### 16.1 代码/调度暂停

- 暂停 ETH watcher，只阻止未来维护 tick；
- 取消 bot-owned FLAT entry；
- 已有 ETH LONG 不因“代码回滚”自动平仓；
- 已有 TP/SL 是否保留按用户当次人工命令决定；
- BTC 主引擎继续独立运行。

### 16.2 数据/heartbeat 故障

- 禁止新 entry；
- 不推进 anchor/state；
- 已有 LONG 不因网络错误被视为 flat；
- 订单终态未知时不 reset、不重复开仓；
- 错误非零退出并进入 Telegram。

### 16.3 人工避深熊

必须提供独立、明确的运维动作，不由普通自动风险阈值代替：

```text
暂停 ETH 新 entry
暂停/切换 BTC unhedge_2x
是否保留或人工平 ETH LONG
是否切回 base
是否追加 USDC
```

其中“是否平已有 ETH LONG”必须由人工明确决定；默认暂停动作不卖现有仓。

## 17. PM 迁移 gate

正式切 PM 前必须全部满足：

1. 官方资格与 supply/borrow caps 实时满足；
2. 账户无未知 BTC/ETH 仓位和未知订单；
3. PM API snapshot 与网页数值对拍；
4. `portfolio_margin_ratio`、borrow、interest、maintenance requirement 单测/实盘只读均通过；
5. BTC spot + BTC short carry 状态在 PM 下小额验证；
6. ETH Overlay 在 PM report-only 下 sizing 与 unified 结果差异解释清楚；
7. PM fallback 行为有故障注入；
8. 备份 FSM/Overlay state/配置/songshu jobs；
9. 暂停 BTC 与 ETH 两个交易任务后切账户模式；
10. 先只读验收，再依次恢复 BTC 主引擎、heartbeat、ETH watcher；
11. PM 切换后至少观察一个完整 BTC tick 和多个 ETH watcher tick；
12. 不在同一窗口扩大 ETH notional。

## 18. 用户 review 决策项

进入开发前请确认以下项目：

| ID | 决策 | 本文建议 |
| --- | --- | --- |
| D1 | 当前 unified account 是否先做 ETH cross 实盘 | **是**，当前 NAV 直接小额测试，不等待 PM |
| D2 | ETH Overlay 是否使用同一主账户 | **是**，禁止独立子账户/独立 env |
| D3 | ETH margin mode | **cross only**，禁止 isolated |
| D4 | ETH Overlay 参数 | **首轮灰度=`10%/0.10x/SL5%/TP 1R-1.5R-2R`**；1.0x 与 no-SL 降为研究对照 |
| D5 | 初始 `max_order_notional_usd` | **0=不限制**；用户要求贴近真实 SPOT BTC 动态 sizing |
| D6 | 初始 `max_position_notional_usd` | **0=不限制**；风险规模由 `mult=0.10` 与当前 UBTC 决定 |
| D7 | unified 阶段最低 BTC 保证金储备 | **BTC full-short 初始保证金 + ETH 初始保证金 + `$10` 缓冲** |
| D8 | heartbeat TTL | 建议 20 分钟，与 btc-hodl 一致 |
| D9 | HEDGED 状态是否允许 ETH 新 entry | **不允许**；已持 ETH 可继续维护，但只有 BTC `NAKED_LONG` 可新发车 |
| D10 | 人工避深熊时已有 ETH LONG 的默认动作 | 普通 pause 不平仓；显式 deep-bear kill-switch 平 ETH 并禁止新 entry，恢复需人工确认 |
| D11 | PM 切换时机 | ETH unified 全链路验收完成、账户满足资格后单独迁移 |

## 19. 开发完成验收标准

只有全部满足才可称为“ETH Overlay 已接入”：

1. 回测组合与生产状态机逐事件对拍；
2. 当前 unified 同账户 BTC/ETH 真仓互不混淆；
3. BTC 主引擎失败时 ETH 不新开仓；
4. resync 不伪造 heartbeat；
5. 账户级 lock 防止 BTC/ETH 同时消费余额；
6. ETH entry/partial fill/TP1/TP2/TP3/SL/reset 全链路至少一次真实小额验收；
7. 所有订单可按稳定 ID 跨进程恢复；
8. 任何网络错误不制造新仓、不误 reset；
9. BTC FSM、ETH FSM、真实账户和日报四方一致；
10. 人工 kill-switch 和“暂停但不平已有 ETH”语义实测；
11. split/ETH watcher/job 状态与 AGENTS P0 一致；
12. 临时备份在最终验收后按用户要求删除。

---

当前已完成关闭态代码、report-only 与 P0 更新；用户已批准当前 NAV 动态 sizing 灰度。下一步允许启用 ETH
watcher 的实盘 `--execute` 并等待自然 entry；split watcher 仍禁止恢复。
