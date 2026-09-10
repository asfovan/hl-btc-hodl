# HL BTC-HODL 策略规范

> 最后复核：2026-09-10（暂停态执行安全修复；本轮未重跑回测、未部署）
> 本仓唯一权威策略文档。只描述**当前生产跑的是什么**，以及支撑它的证据与边界。
> 当前策略定档：**BTC `unhedge_2x split`，ETH Overlay 全面关闭**。
> 当前执行闸：`execution.execution_target=none`（已暂停下单）。
> 信号 `1d` 固定按 **UTC 00:00** 切日；Dashboard / Telegram / 人工阅读用 **HKT（UTC+8）** 显示。
> 显示时区不得反向改变信号日界。

**不在本档的东西去哪找：**

| 想找 | 去哪 |
| --- | --- |
| 强制规则、P0 生产基线、运维锚点、交付检查 | `../AGENTS.md` |
| 市场状态窗口台账、新四周期窗、2022 压力窗的定义 | `/home/asfos/projects/binance-backtest/rules/backtest-logic.md` §4.3 / §4.3.1 |
| 回测脚本与完整结果表 | `/home/asfos/projects/binance-backtest/scripts/`、本仓 `backtest-result/` |
| ETH Overlay 的历史工程方案（已非生产） | [`2026-07-16_1640_eth_overlay_pm_dev_plan.md`](2026-07-16_1640_eth_overlay_pm_dev_plan.md) |
| 兄弟仓（OKX）同族策略 | `/home/asfos/projects/btc-hodl/docs/btc_hodl_hedge_strategy.md` |

---

## 速查：当前生产是什么

**默认持 UBTC 现货 + 等额 BTC 永续 LONG；下跌信号触发时先平 LONG、再用等额 BTC 永续 SHORT 对冲现货。
平 LONG 或平 SHORT 后，按交易所真实可用 USDC 在保留保证金后买回 UBTC。现货永不因状态切换卖出。
目标：在账户长期存活的前提下，最大化剔除外部现金流后的期末真净 BTC。**

四道硬闸（任何一道不满足都不许下单）：

| 闸 | 位置 | 当前值 |
| --- | --- | --- |
| 配置执行目标 | `configs/config.yaml` `execution.execution_target` | `none`（暂停） |
| CLI 第二闸 | `--execute` | 主引擎与 split watcher 都必须显式传 |
| production lock | `execution.production_lock` | `true`，锁死 variant/参数/overlay |
| 数据与真仓 | K 线连续新鲜、真仓与 FSM 双核对 | 不满足即 `gap_frozen` / fail-closed |

三条硬禁止：

1. **不得在本仓把研究结论直接改成生产配置**。参数或策略族变更必须先在 `binance-backtest` 过回测。
2. **不得重启 ETH Overlay watcher**。`strategy.overlay.enable=false` 是 production lock 锁定项。
3. **不得用 PM 的回测结果去恢复 Unified 下的执行**。见 §3、§6。

出事看哪一节：

| 症状 | 看 |
| --- | --- |
| 不知道现在该是什么仓位 | §2.2 状态转换 |
| stop 打掉了但没补空 | §2.3 split 语义（C-01 已修） |
| LONG 没有保护单 | §2.4 保护单不变量（C-03 已修） |
| 报告写「需注资/下单失败」但又有收益 | §6.3 —— 这是两个账户模型，不是一个账户 |
| 收益和兄弟仓 btc-hodl 差很多 | §6.3 —— 抵押品规则不同，先比规则再比收益 |
| K 线断档 | §5.2 GAP 冻结 |

---

## 1. 目标函数

### 1.1 主指标与次指标

1. **主指标：期末真净 BTC。** 账户净权益扣除负债、资金费、手续费、滑点后，按期末 BTC 价折算的 BTC 数量。
   **不是** UBTC 现货余额——「UBTC 数量没少」不等于没回撤。
2. **基准：同额本金裸持 BTC。** 必须与相同起点、相同外部现金流的裸持比较。
3. **次指标：USD NAV 与 U-MDD。** 不凌驾于 BTC 本位目标，但用于披露持仓路径与人工介入难度。
4. **成本指标：** funding、手续费、滑点、USDC 借款与利息必须进净结果。
5. **生存指标：** Unified 与未来 PM 必须**分别**报告维持保证金、抵押折扣、最坏保证金率与是否账户级清算。

外部现金流（充值、提现、手动买卖、账户间划转）不得算作策略收益。补 USDC 只增加安全缓冲，
不自动证明策略盈利；迁移 PM 只改变抵押与清算模型，不改变收益归因。

### 1.2 风险哲学

- 现货底仓不因正常状态切换或普通浮亏自动卖出。
- `unhedge_2x split` 的 SHORT 是**阶段性保护**，不是永久空仓，也不是现货止损。
- `naked_stop` 是「从裸多切到对冲态」的保护入场信号；HEDGED 态的 `SL` 是「从阶段低点反弹后摘掉空头」
  的反转确认。**两者都不是卖现货**。
- 普通风险阈值只冻结**新增风险**并告警，不因短时浮亏自动砍掉已有长期仓位。
- 「跌了死扛」是**持仓哲学**，不是执行哲学。数据断档、网络超时、余额未知、真仓冲突、订单终态未知
  一律 fail-closed，绝不允许盲目下单、重复下单或错误加仓。
- 人工避深熊是运行域假设，必须在回测里计入人工响应延迟与成本，不能写成无延迟、无成本的理想信号。

### 1.3 回测冷启动口径

每个窗口独立冷启动：**1 BTC 现货 + `0.25 ×` 起始 BTC 价格的 USDC**，初始净值 = `1.25` BTC。

`0.25` 与 `usdc_reserve_ratio=0.20` 不矛盾，它们是两个分母：

```
现金 = P × 0.20/(1-0.20) = 0.25P        现金/现货 = 0.25
NAV  = 1.00P + 0.25P = 1.25P            现金/NAV  = 0.20 ✓
```

「净币收益」= `期末净BTC / 1.25 - 1`。回测 bar0 直接授予 1 BTC 的 perp LONG **且未经保证金检查**，
起点的 2x 敞口是白送的——跨口径比较时必须记住这一层。

---

## 2. BTC 主状态机

### 2.1 锁定参数

| 参数 | 锁定值 | 语义 |
| --- | ---: | --- |
| base bar | `15m` closed | 信号只用已收盘 K 线 |
| EMA | `UTC 1d EMA21` | UTC 00:00 切日，向 15m 对齐 |
| HEDGED TP | `4%` | 自 `hedge_entry` 下跌 4% 摘对冲 |
| HEDGED SL | `3%` | 自对冲期最低 15m 收盘反弹 3% 摘对冲 |
| NAKED stop | `5%` | 自 `naked_entry` 下跌 5% 进入对冲 |
| intrabar split | `true` | reduce-only stop 平 LONG，watcher 确认 filled 后补 SHORT |
| leverage | `10x` cross | `usdc_reserve_ratio` 低于 `1/(1+10)` 会告警 |

这些值由 `bot/config.py` 的 production lock 在 `execution_target=mainnet` 时硬断言。

### 2.2 状态转换

```text
NAKED_LONG                      仓位：UBTC spot + BTC LONG ≈ spot
  │
  ├─ A 下穿：上一根 15m close ≥ 当时 EMA21，且当前 close < 当前 EMA21
  └─ B 保护：当前 close ≤ naked_entry × 0.95
        ↓ HEDGE
        ① 平 BTC LONG  ② 按真实可用 USDC 买 UBTC  ③ 开 BTC SHORT ≈ 买回后的 UBTC

HEDGED                          仓位：UBTC spot + BTC SHORT ≈ spot
  │
  ├─ TP：当前 close ≤ hedge_entry × 0.96
  └─ SL：当前 close ≥ hedge_low × 1.03
        ↓ UNHEDGE
        ① 平 BTC SHORT  ② 按真实可用 USDC 买 UBTC  ③ 开 BTC LONG ≈ 买回后的 UBTC

NAKED_LONG
```

`hedge_low` 只由 HEDGED 期间**已收盘**的 15m close 更新。HEDGE / UNHEDGE 必须依据当前交易所真仓
执行与验收；历史断档信号不得按当前价格补演。

买回步骤的下单量由 `_reserved_spot_buy_qty` 决定：
`可买 = 真实可用 USDC × 0.999 − usdc_reserve_ratio × NAV`，留出下一次开对冲腿的保证金垫。

### 2.3 split 的真实语义

**split 是执行方式，不是仓位减半，也不是拆账户：**

```text
NAKED_LONG：UBTC spot 1x + BTC perp LONG 1x
盘中触发 naked_stop 5%
  ① reduce-only 条件单先平 BTC LONG
  ② split watcher 确认真仓 LONG = 0 且 stop 终态确认 filled
  ③ 再开 BTC SHORT ≈ UBTC，进入 HEDGED
```

之所以必须 split：交易所无法保证「平多 + 开空」同一时刻同一价格原子成交。先确认 LONG 归零再补 SHORT，
可避免「残余多仓 + 全额空仓」的错配。回测使用同样可实盘执行的两步语义（盘中 stop 平多、下一根 15m
开盘补空），`B-atomic` 只是理想撮合上界，不是生产口径。

**未知 stop 终态不是 filled。** 不得因订单消失或价格位置推断已触发并制造新空仓。

> 第 ② 步之后必须按真实可用 USDC 买回 UBTC，再按买回后的数量开 SHORT。
> 该步骤原先缺失（§7 C-01），已修复，现与回测口径一致。

### 2.4 LONG 保护单不变量

`NAKED_LONG` 且真实 LONG > 0 时，交易所上必须**恰好存在一张** reduce-only LONG 止损单，
且 `qty ≈ 真实 LONG`、`trigger ≈ naked_entry × 0.95`。

- 少于一张：盘中 5% 保护缺失，且 split watcher 会因 `no_long_stop_anchor` 跳过，无法接管。
- 多于一张：多余的是孤儿单，须撤销（两张都是 reduce-only，不会造成裸空，但属异常）。
- 离开 `NAKED_LONG` 时必须撤掉残留的 resting stop，否则遗留在盘口。

> 挂单后必须回读交易所真值确认唯一性、数量与触发价；确认失败即持久化 error、非零退出、不续
> heartbeat。原先只信下单回包的 `orderId`（§7 C-03），已修复。

---

## 3. Hyperliquid 账户模型（这一章决定了收益上限）

必须先分清**当前生产的 Unified** 与**未来可能启用的 Portfolio Margin（PM）**。这不是术语细节——
§6 的全部裁决都由它决定。

### 3.1 当前 Unified

- 生产账户模式是 `unified`，**不是 PM**。bot 持有的是 `UBTC/USDC` 现货；永续 cross 保证金来自共享 USDC。
- **UBTC 不作为 BTC/ETH 永续的抵押品，当前有效抵押率为 `0%`。**
  不得因为账户里有 UBTC 就调低 `usdc_reserve_ratio` 或扩大永续仓位。
- 开对冲腿的保证金**只能**由 USDC 现金 + 未实现盈亏承担。
- 后果见 §6.3：这是当前策略在 Unified 下的收益天花板，也是新四周期窗 `0/4` 的直接原因。

### 3.2 未来 Portfolio Margin

只有迁移 PM **且**实时账户元数据确认该 BTC spot 属于 eligible BTC collateral 后，才可使用 HL 官方
BTC 借贷参数。官方文档用名称 `BTC`；**不能仅凭 `HBTC`/`UBTC` 的展示名推定已具备 PM 抵押资格。**

- **BTC 最大借款 LTV = 50%**：`$100` 合格 BTC 抵押品最多支持约 `$50` 自动借款。
  LTV 是开单/借款上限，**不是**抵押品按 50% 永久计价，也**不是**清算触发点。
- **BTC 清算阈值 = 75%**：HL 定义 `liquidation_threshold = 0.5 + 0.5×LTV = 0.75`。
  75% 不是「可借 75%」，而是 50% 初始借款上限与清算之间的缓冲。
- **真实 PM 清算是全账户公式**：`portfolio_margin_ratio > 0.95` 才进入可清算状态，计算同时含 cross perp
  维持保证金、各资产借款本息、其他仓位 PnL、borrow/supply cap、oracle price 与 `min_borrow_offset=20 USDC`。
  因此 75% 只能称为 BTC 的 liquidation threshold，**不能单独当作账户强平线**。
- **不能把 HL 75% 与 OKX 98% 直接等同**：OKX 98% 是抵押价值 `discountRate`；HL 50% 是借款 LTV、
  75% 是清算阈值，字段与用途都不同。

官方依据：<https://hyperliquid.gitbook.io/hyperliquid-docs/trading/portfolio-margin>

在 PM 资格、账户模式、BTC eligibility 与真实 snapshot 全部验收前，本仓继续执行当前 Unified/USDC
保证金纪律，**不得提前把 UBTC 当作抵押品**。

---

## 4. ETH Overlay：生产关闭

`strategy.overlay.enable=false` 是 production lock 锁定项；no_agent ETH watcher 保持 **paused**。

- 保留 ETH 代码、状态文件与历史参数**仅供研究与只读审计**，不得在生产启动 watcher、
  创建 entry/TP/SL 或维护仓位。
- 生产真仓要求 **ETH perp flat、ETH bot-owned 挂单为 0**。日报继续只读核对 `overlay(off)`。
- 任何 ETH 仓位或订单都视为异常：先停止新增风险并人工处置，
  **不得靠恢复 Overlay watcher 把它解释成合法生产状态**。
- 即使 watcher 被误启动，`enable=false` 也必须在构建交易 runtime 前直接跳过。
- 重新启用必须：重新回测 → 获得用户确认 → 修改 production lock。只恢复 cron 不算。

组合状态合法性：

| BTC FSM | ETH FSM | 组合方向 | 当前合法性 |
| --- | --- | --- | --- |
| `NAKED_LONG` | `FLAT` | UBTC + 等额 BTC LONG，约 2x BTC 多头 | **合法** |
| `HEDGED` | `FLAT` | BTC 方向近似中性 | **合法** |
| 任意 | `LONG` | 含 ETH 多头 beta | **非法，按异常处置** |

`HEDGED + ETH LONG` 不是全组合 delta-neutral——BTC 对冲态不等于整个账户已对冲。

---

## 5. 数据、时间与 GAP

### 5.1 行情完整性

K 线必须连续、新鲜、价格有效；`1d` open 必须对齐 UTC 00:00。任何「增量合并时间序列」的代码
自带连续性校验，宁可全量重拉，不喂洞给指标层。

REST/TLS 读取允许有界重试；重试耗尽必须非零退出或显式报错，
**不得用旧行情、旧余额或猜测值继续下单**。

### 5.2 GAP 冻结

新 closed bar 超过一根或与 `last_bar_ms` 断档时，默认整拍 `gap_frozen`：零订单、零 FSM 推进、零维护，
禁止按当前价格回放历史信号。

production lock 下允许一个窄例外 `execution.gap_auto_recovery`：

- 只允许 **2–8 根**完整连续 15m bar；
- Unified 真仓、BTC/ETH 挂单、NAKED stop 全部符合生产定义；
- **逐根判定全部为 HOLD**；
- 备份后**仅推进游标**。恢复当轮仍零订单、零维护，heartbeat 保持 `new_risk_allowed=false`，
  下一正常 tick 才恢复。

出现历史 HEDGE/UNHEDGE、超过 8 根、历史覆盖不全、真仓/订单/ETH 异常或备份失败时**必须继续冻结**。
此时用 `python -m scripts.resync_after_pause` 先 dry-run；全部检查通过才允许
`--apply --confirm-skip-history`。

---

## 6. 当前生产配置的回测结果（2026-08-18，新市场状态台账）

> 本章只汇总裁决。完整表格、敏感性与自检见报告文件。
> **窗口边界已换代，与旧台账下的历史数值不可逐数比较。**

- 报告：[`backtest-result/2026-08-18_hl_btc_hodl_regime_ledger_recheck.md`](backtest-result/2026-08-18_hl_btc_hodl_regime_ledger_recheck.md)
- 脚本：`/home/asfos/projects/binance-backtest/scripts/hl_btc_hodl_regime_ledger_recheck.py`
- 口径：`unhedge_2x split / 15m / UTC 1d EMA21 / TP4% / SL3% / naked stop5%`，ETH Overlay = off。
  参数完全固定，**这不是一次重新选优**。
- 公共完整 15m 终点 UTC `2026-08-18T06:30:00+00:00`，新鲜度 `13.3` 分钟；5m 历史自 `2021-10-01`。
- EMA 不随窗口冷启动：日线 EMA21 由完整历史算出后再切窗，窗口起点没有 warmup 缺口。

### 6.1 裁决

> **2026-08-18 窗口口径换代**：旧「正式五窗」(`NOBEAR`/`EX_W6`/`FULL_W6`/`W6_ONLY`/`LIVE_TAIL`)
> **已废除**，不再是 gate、参数排名或「通过窗口数」的计数依据。改用与 §4.3 台账同源的
> **新四周期窗**。旧五窗的历史报告保留为历史证据，不追溯改写。见
> `/home/asfos/projects/binance-backtest/rules/backtest-logic.md` §4.3.1。

| 账户模型 | 新四周期窗通过 | 说明 |
| --- | ---: | --- |
| **当前 Unified** | **`0/4`** | 每一窗都在中途下不出对冲单。**这是当前生产的裁决。** |
| 未来 PM 代理 | `4/4` | 迁移反事实。**不能**用它恢复 Unified 下的执行。 |
| 2022 深熊压力 | 清算 | PM 最坏 ratio `95.38%`、U-MDD `-78.7%`。压力窗，不计入四窗通过数。 |

### 6.2 新四周期窗（canonical）

| 窗口 | Unified | Unified 首次失败 UTC | PM期末净BTC | PM净币收益 | PM U-MDD | PM最坏ratio |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| BULL_CYCLE | 下单失败/需注资 | 2023-05-28 22:15 | 6.4432 | +415.5% | -37.5% | 24.6% |
| BEAR_CYCLE | 下单失败/需注资 | 2025-11-20 17:15 | 1.2823 | +2.6% | -52.3% | 1.6% |
| FULL | 下单失败/需注资 | 2023-05-28 22:15 | 6.6374 | +431.0% | -52.8% | 24.6% |
| BULL2_TO_BULL5 | 下单失败/需注资 | 2024-03-19 03:45 | 3.6674 | +193.4% | -37.5% | 1.6% |

| 窗口 | UTC 左闭右开 | 含义 |
| --- | --- | --- |
| `BULL_CYCLE` | `2023-01-09 → 2025-10-07` | BULL1～BULL5，独立冷启动 |
| `BEAR_CYCLE` | `2025-10-07 → 2026-07-01` | BEAR1～BEAR5，独立冷启动 |
| `FULL` | `2023-01-09 → 2026-07-01` | BULL + BEAR 的一条连续账户路径 |
| `BULL2_TO_BULL5` | `2024-03-02 → 2025-10-07` | 排除 BULL1 的牛市区间，独立冷启动 |

`U-MDD` 按引擎口径带负号；`最坏ratio` 是正数。兄弟仓 btc-hodl 的报告对 U-MDD 取绝对值，
**跨仓比较前先统一符号**。只有 `FULL` 是连续路径，不能用 `BULL_CYCLE × BEAR_CYCLE` 替代。

### 6.3 「需注资/下单失败」到底是什么（必读）

以 `BEAR_CYCLE` 为例，Unified 第一次下不出单发生在 UTC `2025-11-20T17:15`：

| 项 | 值 |
| --- | ---: |
| 当时 BTC | `87,100` USD |
| 账上 UBTC 现货 | `1.0074` BTC（≈ `87,744` USD） |
| 需要开的等额 SHORT 名义 | `87,744` USD |
| `10x` 初始保证金要求 | `8,774` USD |
| Unified 认可的可用 USDC | `5,803` USD |
| **缺口** | **`2,971` USD** |

机理是 §3.1 的**抵押品模型**，不是策略选错方向，也不是钱不够多：

- 对冲腿的名义**被现货钉死**（现货永不卖出），所以现货越涨，所需保证金越大；
- 而现金只能靠已实现对冲盈亏慢慢长，且 UBTC 一分钱都不算抵押；
- 于是账上躺着 `87,744` USD 的 BTC，却被 `2,971` USD 的缺口卡死。

**由此必须澄清两件事：**

1. **同一行的 `Unified` 与 `PM` 是两个互相独立的账户模型跑同一段行情**，不是「一个失败了的账户还赚了钱」。
   Unified 失败的那一刻路径就停了，它**没有**期末收益；PM 列的数字属于另一条从未失败的路径。
2. **兄弟仓 `btc-hodl`（OKX）同期收益高得多，主因也在这里**：OKX 统一账户按 haircut 把 BTC 现货计入
   保证金，撞不到这堵墙。**跨平台比收益前必须先比抵押品规则**，否则是在比两件不同的事。

补充证据：把 `usdc_reserve_ratio` 从 20% 一路提到 80%，`BEAR_CYCLE` 仍在**同一时刻**失败。
提高 reserve 只救得了牛市段（40% 时 `BULL_CYCLE`/`FULL` 转为通过），救不了熊市段。
**所以这不是一个可以靠调 reserve 解决的问题。**

### 6.4 市场状态台账切片（`FULL` 的同一条连续账户路径）

台账换代才要重跑，这张表是本轮的正题。走 PM 路径——Unified 在 `2023-05-28` 就断了，切不出十段可比收益。

| 阶段 | 状态 | 净币收益 | U收益 | U-MDD | 阶段末净BTC |
| --- | --- | ---: | ---: | ---: | ---: |
| BULL1 | 单边涨 | `+59.9%` | `+481.7%` | `36.1%` | `1.9984` |
| BULL2 | 横盘 | `+74.9%` | `+97.0%` | `37.5%` | `3.4950` |
| BULL3 | 单边涨 | `+11.1%` | `+60.2%` | `12.6%` | `3.8836` |
| BULL4 | 回调 | `+35.6%` | `+10.5%` | `36.6%` | `5.2671` |
| BULL5 | 单边涨 | `+22.3%` | `+84.6%` | `16.6%` | `6.4432` |
| BEAR1 | 单边跌 | `-7.9%` | `-37.1%` | `42.8%` | `5.9312` |
| BEAR2 | 反弹（略涨） | `+8.5%` | `+23.6%` | `16.1%` | `6.4356` |
| BEAR3 | 单边跌 | `+4.6%` | `-30.9%` | `37.6%` | `6.7339` |
| BEAR4 | 反弹（略涨） | `+8.4%` | `+39.1%` | `21.5%` | `7.2969` |
| BEAR5 | 单边跌 | `-9.0%` | `-35.1%` | `35.5%` | `6.6374` |

读法：

- 十段共享**同一条**连续路径，不是十次独立冷启动。**不能把各段收益相乘，也不能当十个独立胜率。**
- 策略的币本位收益集中在 BULL 段；BEAR 段整体接近打平（`BEAR1..BEAR5` 合计
  `6.4432 → 6.6374`，约 `+3.0%`），对冲腿把单边跌段的币本位损失基本抵住了——这正是策略设计目标。
- 但 U 本位在 BEAR 段是明显负的，且逐段 U-MDD 长期在 `35%` 上下。**币不少 ≠ 不痛。**
- 该表已用第二条独立算路（前缀截断重跑）逐边界校验，`10/10` 完全一致（绝对差 `0`）。

### 6.5 模型边界

- 行情与 funding 用 Binance BTCUSDT/ETHUSDT **代理** Hyperliquid；basis、mark、盘口、队列与 API
  延迟未被逐笔还原。
- split 回测用「盘中 stop 平多、下一根 15m 开盘补空」的保守代理；生产 watcher 通常更快，
  **但不能把速度优势预先记为收益**。
- Unified 失败代表**标准化冷启动路径**无法持续完成等额 10x 切换；它不是一次真实账户余额快照，
  也不等价于「策略在真仓必然失败」。真仓必须以实时可用 USDC、maintenance 后可用额和真仓为准。
- PM 结果是迁移反事实：账户模式尚未迁移，PM 的 margin tier、利率与 cap 都可能再变。
- 本章数字是回测口径。§7 的 C-01 修复后，生产 split 路径已与该口径一致；
  但代理误差（basis/盘口/延迟）依然存在，不能把回测数字当作可实现收益承诺。


**2026-08-19 闪崩压测补充**(`binance-backtest/docs/backtest-result/2026-08-19_flash_crash_stress.md`):
在 10 次真实历史闪崩事件 × 6 档 stop 成交滑点(`0/50/200/500/1000bps` + `bar_low` 最坏档)下重放,
**PM 路径全部事件、全部滑点档均未失效**(三腿皆然);Unified 照旧下单失败(与 §6.3 的抵押品墙同因,与闪崩无关)。
机理:本腿现货**不可能被强平**,`unhedge_2x` 的多腿在 `naked_stop −5%` 就被 split 平掉,
杠杆敞口在闪崩里退出得早。**闪崩不是本腿的主要死法**——真正的死法是 §6.3 的抵押品墙与
`DEEP_BEAR` 的债务累积。⚠️ 该测的分辨率上限是 1m,部分事件穿越耗时为 0 分钟,**结果是风险下界**。

---

## 7. 代码审计（2026-08-18，独立复核）

覆盖：状态机、执行计划、主引擎、split watcher、账户快照、保护单、日报、配置锁与回测入口。
基线为提交 `f420fbb` 的干净 HEAD。

> **状态：六项全部已落地修复**，全量测试 `194 passed`。本轮没有部署 VPS、没有改 cron、
> 没有恢复执行、没有操作真实订单。

| 编号 | 严重度 | 问题 | 修复 |
| --- | --- | --- | --- |
| C-01 | **P0** | split 补空路径漏掉现货买回，且**与回测口径不一致** | split 计划加入现货买回；SHORT 按买回后的最新 UBTC 定量 |
| C-02 | P1 | 暂停提交同时把 `variant` 改成 `base`，与 AGENTS.md P0 及自身注释矛盾 | 恢复 `variant=unhedge_2x`；暂停继续只由 `execution_target=none` 表达 |
| C-03 | **P0** | LONG 保护单只信下单回包，回包缺 `orderId` 时静默留下无保护 LONG | 挂单重读 + 唯一性/数量/触发价校验；失败持久化 error、非零退出、不续 heartbeat |
| C-04 | P1 | 现货买回只用账面 free USDC，未用已读取的 maintenance 后可用额 | Unified 下取两者较小值，再套 `0.999` 与 20% NAV reserve |
| C-05 | P1 | 日报只看本地 stop anchor，不核对交易所挂单唯一性 | 日报新增账户模式、真实 stop 数量/OID/qty/trigger 与保护错误核对 |
| C-06 | P2 | `_maintain_long_stop` 的 `intent is None` 分支撤单未 try/except，且整支 `return []` 使撤单不进审计流水 | 与同函数其它分支对齐：try/except + 记账并返回 audit |

**C-01 是本轮最重要的发现，且比「内部不一致」更严重：**

- 修复前的生产：`complete_split_hedge` 只发 `(stop filled, perp_short sell)`，**没有现货买入意图**。
  stop 释放出的保证金与已实现盈亏留在 USDC 里，不转成 UBTC。
- 回测：`close_btc_long(..., buy_profit=True)`（`hl_btc_hodl_eth_overlay_production_sweep.py:668-671`
  → `:581-582`）**会**买回现货，随后的 SHORT 按**变大后**的现货规模开。
- 即两条路径落到同一个 `HEDGED` 状态，但**账本不同**——§6 的收益数字曾假设了一次生产不会执行的买回。
  修复后两侧口径一致。
- 注：SHORT 的**下单量**本身从来不受影响——`_execute_event_live` 按实时 `s.spot_btc` 重新定量。
  缺的只是买回这一步。

**C-03 修复前的风险窗口**：回包缺 `orderId` → `state.long_stop_oid` 不被设置 → 不抛异常 →
本 tick 正常结束。此时 `NAKED_LONG` 持有真实 LONG 但盘口无保护单；split watcher 因
`no_long_stop_anchor` 跳过，最长到下一根 15m tick 才自愈。

**C-04 的副作用已记账**：改用 `min(free, available_after_maintenance)` 会让生产**买得比回测少**，
即引入一处新的回测/生产偏差（方向是安全的）。这是有意的保守选择，不是新缺陷。

---

## 8. 当前裁决与恢复条件

### 8.1 裁决

- **本仓保持暂停**（`execution_target=none`）。本轮回测**没有**给出恢复执行的理由。
- Unified 新四周期窗 `0/4` 是当前账户模型下的结论；PM `4/4` 是迁移反事实，**不构成恢复依据**。
- ETH Overlay 保持关闭，watcher 保持 paused。
- 本轮没有部署 VPS、没有改 cron、没有恢复执行、没有操作真实订单。

### 8.2 恢复执行前必须重新读取的真值

不能只看本地 JSON 或 Dashboard：

1. HL 账户 snapshot：`account_mode`、真实可用 USDC、maintenance 后可用额；
2. UBTC 现货存在；`NAKED_LONG` 时 BTC LONG≈UBTC 且 SHORT=0，`HEDGED` 时 LONG=0 且 SHORT≈UBTC；
3. ETH perp flat 且 ETH 挂单为 0；
4. BTC 挂单属于本策略命名空间，且 LONG 保护单满足 §2.4 的唯一性不变量；
5. 本地 FSM 与上述真仓双向一致，冲突即 fail-closed。

### 8.3 恢复授权边界

- 恢复执行、改参数、改策略族、重启 ETH Overlay，**任一项都需要用户明确授权**。
- 参数或策略族变更必须先在 `binance-backtest` 过回测并通过新四周期窗 gate。
- §7 的六项已全部修复；恢复执行前应在 report-only / 日报上先验收这些修复。
- 旧「正式五窗」已于 2026-08-18 废除，gate 改为新四周期窗；该换代已写入
  `rules/backtest-logic.md` §4.3.1。**旧五窗的历史数值不可与四窗逐数比较。**

## 9. 2026-09-10 执行安全修复与暂停态交接

### 9.1 范围和验证

修改基线 `5e7eaf9`；修改前已 fetch，确认主分支与远端一致、工作区干净，基线 194 项测试通过。本轮不改策略参数、账户模式或配置文件，不启用实盘或 ETH Overlay，不部署、不提交/推送、不修改定时任务。真实账户及生产调度未经本轮查询，历史空仓记录不作为当前保证。

生产链由公开 `state_engine.run_once` 的配置门与文件锁进入 `live_engine`，多腿恢复在 `transition_journal`，统一账户/挂单检查和保护在 `live_safety`。原 `_run_legacy` 历史执行分支仅供内部研究回归；公开主网入口拒绝未开启生产锁的调用。ETH 入口保持关闭，并额外拒绝任何生产执行请求。

离线验证为 **263 项测试通过，无跳过**。14 项旧生产测试迁移到带完整时间戳、真实 SDK 回包形状和真实账户解析的夹具，并补充故障注入覆盖；其余原有测试保留。测试从 socket 层阻断网络，不加载真实凭据、不访问真实交易所。语法和差异检查通过，但这不是实盘验收。生产主引擎命令行故障返回 2，并在 stdout 输出明确失败信息供调度转发；resync、split watcher 等辅助入口沿用既有非零返回码 1。

### 9.2 审计问题对应修复

| 问题 | 本轮处理 |
| --- | --- |
| 成交响应丢失后无保护、旧 FSM 阻断恢复 | 每步订单先保存 cloid/原数量/提交标志；原单状态和真实 fills 恢复，成交先落盘；异常收尾重新查询真实仓位并维护保护 |
| SL 部分成交卡住 | 保留原始应退出数量、所有来源 OID 与去重成交；残仓只维护保护、不补 LONG；快速 watcher 也委托同一恢复链 |
| 新止损未确认即撤旧 | 返回订单号不是充分条件；新单必须独立查询可见且符合要求，再撤旧单，最后确认唯一性 |
| 止损限价单、错误价量被接受 | 仅认可 Stop Market、明确 reduce-only 卖出、真实量化触发价与完整剩仓数量；不再用限价替代缺失触发价 |
| 入场锚缺失导致撤保护 | 缺失或非法锚点报错，保留旧单；不以“无计划”解释为“不需要保护” |
| 缺失账户字段/NaN 被当成零 | 持仓、余额、成交、权益严格校验；读取未知不是空仓；状态及意图拒绝非有限值 |
| 正常交易遗漏 ETH/孤儿单检查 | 每次正常交易、恢复和保护前核对 BTC/ETH 与挂单归属；异常拒绝新增订单，不能把 ETH 解释为合法 Overlay |
| GAP/resync 接受覆盖不足或锚点错误的止损 | 对照真实 LONG、原始策略锚及市价止损类型验证，不仅比较本地缓存和交易所是否相同 |
| 行情漏最新收盘线、未收盘误用 | 要求最新完整收盘周期（不再允许落后 2 根），校验开盘对齐与收盘周期长度；实时定价拒用旧收盘价为基线既有行为，本轮保持并复核 |
| triggered 被当成 filled | 解析明确订单状态，不再搜索整个响应字符串；split 还须完整成交数量对账 |
| 配置锁/数值遗漏 | 锁 BTC 与 UBTC/USDC 标的，债务比例等拒绝 NaN/负值/越界/布尔值，杠杆必须为整数 |
| 直接入口/恢复并发及落盘耐久不足 | Python 入口和 resync 应用共享状态锁；唯一临时文件、文件及目录 fsync；备份唯一命名 |
| 策略买币 OID 丢失、旧快照污染净值 | 确认现货成交时立即保存订单归属；状态转换后重新核真仓，失败不写旧净值冒充最新 |

关键回归在 `tests/test_live_engine.py`、`tests/test_safety_boundaries.py`，夹具为 `tests/live_harness.py`；账户解析、策略、日报、配置、恢复和研究 Overlay 的既有测试同时运行。

### 9.3 自动恢复边界

状态仍为 v2，新增 `pending_transition`、`pending_stop`、`stop_exit`、`last_transition`、`effective_ms`。市场单及新止损的提交标志在 POST 之前耐久保存，确认响应在后续账户读取之前保存；每条腿必须满足真实数量条件才可进入下一条腿。现货手续费的币种和成交归档用于确认实际到账数量。

- **已尝试提交 + 查询 unknownOid：不重发。** 即使实际可能尚未送达，也不能从未知推断未成交。保留原 ID/原数量，要求人工对账。
- 明确尚未提交的意图，只能在仓位未变、当前行情与安全门通过且意图不超过 15 分钟时提交。已挂单、成交归档不完整、位置与成交不一致都不产生替代订单。
- SL 部分成交时持续保护剩余多仓，禁止买回。原单若取消、终态未知或成交档案不完整，可能需要人工处置；不能为追求自动恢复而将其当成 filled。只有 LONG=0、所有来源已 filled 且成交量完整确认，才执行现货买回和 SHORT 补齐。
- 成交已确认但新止损立即成交，分别保留入场事实与止损来源，后续按 split 对账；不重开刚退出的 LONG。
- GAP 仍遵循整拍零订单、零维护规则。只有完整连续且全 HOLD 的窄窗口允许仅推进游标；恢复当轮返回冻结状态、不续成功心跳，下一正常拍再交易。存在未决意图/退出来源时，自动恢复和 resync 都不能绕过它。

因此“恢复安全”不等于“所有异常均可无人干预恢复”。长时间停机、不可得历史、未知提交、外部操作及不完整 fills 都可能进入人工对账边界。

### 9.4 旧文件迁移与未来恢复

旧文件可读取，但缺锚点、非法数值或缺游标不得当作正常可交易状态。缺失生产状态文件直接拒绝当前价冷启动；禁止删除 JSON 或清空 pending 字段来消除报错。不得在有未决订单时回滚到不识别这些字段的旧引擎。

未来经授权准备恢复时，先在暂停状态备份真实配置、FSM、成交及净值资料，并重新核对真实账户、订单、原始锚点和 §8 的账户模型条件。以下为操作参考，本轮没有对真实账户运行：

```bash
# 只读预览，会联网查账户/行情；不下单、不改 FSM。
.venv/bin/python -B -m scripts.resync_after_pause --config configs/config.yaml

# 仅在全部检查通过并明确接受跳过已证明全 HOLD 的历史后应用。
.venv/bin/python -B -m scripts.resync_after_pause --config configs/config.yaml --apply --confirm-skip-history
```

恢复工具不会补造锚点、清除未决交易、放行含历史转换的缺口或启动调度。长期停机超出可得历史时需要另行对账方案，不能直接删除状态。应用和主引擎共享锁，并在原文件旁生成唯一备份。

§6 的 **Unified 四窗 0/4** 仍是独立上线阻断，本轮没有将其改成 PM 模型或调高 reserve 来掩盖。策略/账户模型若要改变，必须另行授权并先在回测仓验证。代码修复与离线测试通过本身不构成恢复交易的授权或依据。

### 9.5 验收跟进修复（2026-09-10，独立复核后同日落地）

独立验收（三路交叉核对代码、基线缺陷与测试迁移）确认 §9.2 修复声明属实后，跟进修复以下小问题：

1. `tests/conftest.py` 网络阻断由函数级 fixture 提升到模块顶层，pytest 收集与测试模块导入期同样断网；补网络阻断自检测试。
2. `order_gate` 收紧：pending cloid 白名单同时要求 `coin=='BTC'`。（复核确认：己方 Stop Limit 过闸是有意设计——由 `maintain_stop` 替换为合规 Stop Market 自愈，闸口即拒会破坏该自愈，不改。）
3. 研究分支遗留的 `_maintain_naked_overlay`（LONG 买回）加硬闸：生产配置形态（`mainnet` + `production_lock`）下直接抛错，杜绝对真实账户误用；研究用 mainnet 无锁配置不受影响；补测试。
4. `operational_truth_error` 的 `sz_decimals` 与止损比例改为必传：生产调用方显式传 `size_decimals(info)` 与 `params.naked_stop_frac`（config 真值），消除 5 位精度与 5% 的沉默默认（legacy GAP 路径此前正依赖该默认）。
5. `backup_state_file` 改为经写句柄 fsync 后再 fsync 目录项，失败清理临时文件；替代原「只读 fd fsync」。
6. 本节两处措辞精确化（§9.1 返回码范围、§9.2 行情表格行）。
