# hl-btc-hodl 生产策略与运维规范

> 状态：2026-07-16 全面审计、修复、部署与生产恢复均已完成。本文是本仓唯一权威策略文档。
>
> 信号时区：UTC；展示时区：HKT/UTC+8。

## 0. 生产裁决

`hl-btc-hodl` 与 `btc-hodl` 使用同一套 base 状态机和锁定信号参数，但 Hyperliquid 账户不启用 `unhedge_2x`。原因是额外永续多腿需要独立风险账户；在当前 HL 账户内叠加多腿会增加强平风险，并与用户确认的生产形态冲突。

生产只有两个合法真仓：

| FSM | UBTC 现货 | BTC perp LONG | BTC perp SHORT | 净方向 |
| --- | ---: | ---: | ---: | --- |
| `NAKED_LONG` | `spot_btc` | 0 | 0 | 现货 1x 多 |
| `HEDGED` | `spot_btc` | 0 | `≈ spot_btc` | 现货与空单近似对消 |

硬规则：

- 现货不因状态切换卖出。
- `HEDGE` 只开与现货等额的永续空，不平任何“默认多腿”，因为生产没有多腿。
- `UNHEDGE` 平空；释放出的可用正 USDC 在预留保证金后买入 UBTC；不再开永续多。
- `naked_stop` 仍是整个 base FSM 的 5% 收盘信号，但 `naked_stop_intrabar=false`：没有永续多腿可供 reduce-only stop 盘中先平，因此不运行 split watcher。
- 独立 Overlay 不属于当前生产策略，必须关闭。

`btc-hodl` 文档中的 `unhedge_2x` 赢家回测不等于本仓生产承诺。本仓没有启用该腿，因此不能把其末持币、U 倍数或 U-MDD 直接贴到本仓生产表现上；权威回测数字仍以 `/home/asfos/projects/btc-hodl/docs/btc_hodl_hedge_strategy.md` 的对应策略行和 `/home/asfos/projects/binance-backtest` 原始报告为准。

## 1. 信号与状态机

锁定参数：

| 参数 | 生产值 |
| --- | ---: |
| base bar | 15m closed candle |
| EMA | UTC 1d EMA21 |
| HEDGED TP | 从 `hedge_entry` 下跌 4% |
| HEDGED SL | 从 `hedge_low` 反弹 3% |
| NAKED stop | 从 `naked_entry` 下跌 5% |
| 日界 | UTC 00:00 |
| UI/Telegram 时间 | HKT/UTC+8 |

状态转换：

```text
NAKED_LONG（UBTC spot only）
  ├─ 15m close 下穿 UTC 1d EMA21
  └─ close <= naked_entry × 0.95
          ↓ HEDGE：开 SHORT ≈ 当前 UBTC
HEDGED（UBTC spot + equal BTC short）
  ├─ close <= hedge_entry × 0.96
  └─ close >= hedge_low × 1.03
          ↓ UNHEDGE：平 SHORT；可用正 USDC 买 UBTC
NAKED_LONG
```

`hedge_low` 只用 closed 15m close 更新。历史 bar 的判定价与 live 下单价不能混为一谈；发生 GAP 时直接冻结，不按当前价重放历史动作。

## 2. 生产配置锁

`configs/config.yaml` 的 committed mainnet 形态：

```yaml
execution:
  execution_target: mainnet
  production_lock: true
  reconcile_overlay: false

strategy:
  variant: base
  base: 15m
  ema_timeframe: 1d
  tp_pct: 4.0
  sl_pct: 3.0
  naked_stop_pct: 5.0
  naked_stop_intrabar: false
  overlay:
    enable: false
```

配置加载会校验数值、布尔类型和生产锁。mainnet + production lock 下，任何 `unhedge_2x`、盘中 split、自动补多腿、独立 Overlay 或参数漂移都会在运行时初始化前被拒绝。

## 3. 交易真值和提交规则

交易所 snapshot 是 live 真值，本地 FSM 不是下单数量来源。

### 3.1 下单前

- `NAKED_LONG/base` 必须为：spot>0、LONG=0、SHORT=0。
- `HEDGED` 必须为：spot>0、LONG=0、SHORT 与 spot 在容差内相等。
- 同时存在 LONG/SHORT、状态与真仓冲突、spot 不可用时，production lock fail-closed，零新单。

### 3.2 下单中

- 每条结构性 perp 腿下单前重读 snapshot，只发送真实缺口。
- production lock 最多做三次有界补足；`max_order_btc` 仍是每个路由的硬上限。
- `HEDGE` 不会使用账户里无关的 free USDC 买现货。
- `UNHEDGE` 的 spot 买入只使用真实 `spot_usdc_free`，并预留 `risk.usdc_reserve_ratio × NAV`；paper `ledger.usdc` 不参与 live gate。

### 3.3 下单后

- 必须再次读取 snapshot 并满足目标状态，才保存新 FSM。
- “API 返回有 executedQty”不等于完整成功；欠仓会继续按真实缺口补，最终仍不匹配则非零失败且不提交 FSM。
- 遥测写失败可以丢一个点，但不能把真仓确认失败降级成 warning。

## 4. 行情与网络安全

行情加载必须同时满足：

- close 与 live midpoint 为有限正数；不允许用旧 close 替代不可用 midpoint。
- candle open 不重复，连续间隔严格等于 timeframe。
- 最新 closed candle 不陈旧。
- 1d candle open 必须对齐 UTC 00:00。
- EMA21 使用足够 warmup（生产读取至少 300 根 1d）。

HL SDK 初始化、行情、账户 snapshot 和关键订单状态读取使用三次有界重试。重试耗尽即失败；不会继续使用旧余额或把网络错误解释成零仓位。

## 5. GAP：冻结与安全自修复

若本地 `last_bar_ms` 后出现多于一根新 closed bar，或首根新 bar 与游标不连续：

1. 本轮标记 `gap_frozen`；
2. 零订单；
3. 零 FSM 游标推进；
4. 零多腿/stop/Overlay 维护；
5. 保留真仓和现场供人工审计。

禁止旧逻辑“逐根回放信号、按当前价格执行第一个历史动作”。该做法曾在 2026-07-14 因漏三根 bar 延迟执行真实 UNHEDGE，属于时间穿越下单。

安全 resync：

```bash
python -m scripts.resync_after_pause --config configs/config.yaml
python -m scripts.resync_after_pause --config configs/config.yaml \
  --apply --confirm-skip-history
```

工具只在以下条件全部成立时推进到最新 closed 15m：

- 配置为 base；
- 真实仓位满足当前 FSM 的 base 不变量；
- 所有被跳过的 closed bar 都只产生 HOLD；
- apply 使用显式双确认。

它会先备份 FSM JSON、取消 stale long-stop、清空历史多腿/stop 锚并同步真仓。若跳过区间存在 HEDGE/UNHEDGE，工具拒绝自动 resync，必须先人工裁决真实应有状态。

## 6. split watcher 与独立 Overlay

### 6.1 split watcher

split watcher 是历史 `unhedge_2x + intrabar naked_stop` 兼容路径，生产必须 paused。代码有三层阻断：

1. `variant` 必须是 `unhedge_2x`；
2. `naked_stop_intrabar` 必须为 true；
3. CLI 必须显式传 `--execute`，且 execution target 为 mainnet。

启动或轮询错误返回非零，便于 cron/Telegram 正确告警；未知 stop 终态不会被当作 filled。

### 6.2 独立 Overlay

独立 Overlay 不是生产组成。production lock 强制 `overlay.enable=false`。研究环境若启用 live，还必须读取主引擎 `fsm_state.updated_at` heartbeat；主引擎未启动、状态缺失或超过默认 45 分钟未更新时 Overlay 冻结。Overlay dry-run 不写 state，也不推进 anchor。

## 7. 日报与 Dashboard 口径

- base `NAKED_LONG` 的 `expected_long_btc=0`；任何真实永续 LONG 都是红色异常，不是“缺腿/多腿 reconcile”。
- `HEDGED` 必须报告 expected short=spot、real short 及差值。
- short 的强平距离按 `liq/price - 1` 计算；long 才按 `1 - liq/price`。
- Dashboard 只展示，不决定状态；最终验收以交易所 snapshot 和 FSM 双重核对。
- `data/nav_snapshots.jsonl`、`data/cashflows.jsonl` 为 append-only 遥测；`ledger.usdc` 是 paper mirror，不是真实借款或可用余额。

## 8. 2026-07-16 审计与处置记录

审计发现：

1. 生产实际运行 `unhedge_2x`，与用户确认的 base 形态冲突。
2. 主引擎未把 `strategy.variant` 传给 `execute_transition()`，配置即使改 base 仍会走默认 unhedge 路径。
3. `_maintain_naked_overlay()` 不检查 variant，会自动补永续多。
4. GAP 回放历史信号并按当前价格下单；1537 次运行中有 54 次 ReadTimeout、47 次 missed-bar replay。
5. 真仓不一致只有 warning；部分成交没有最终目标确认。
6. K 线缺少连续性、新鲜度和 UTC 日界校验。
7. split watcher 缺 CLI 第二闸，错误返回 rc=0。
8. 独立 Overlay dry-run 会写状态，且缺主引擎 heartbeat。

止血动作：

- 暂停主引擎与 split watcher；日报保持只读运行。
- 平掉错误的真实 BTC 永续多腿 `0.0069 BTC @ 64,757`，orderId `496861807073`。
- 止血后账户：约 `0.0069071822 UBTC`，BTC LONG=0、SHORT=0、BTC 挂单=0，即保守 base `NAKED_LONG`。
- 部署前备份：`/home/ubuntu/backups/hl-btc-hodl/pre_base_restore_20260716T070132Z`；生产验收后已删除。

本轮修复覆盖上述所有代码路径，并加入 production lock、GAP freeze、真仓前后校验、网络重试、resync 工具及回归测试。主引擎于 2026-07-16 16:01 HKT 恢复并完成首个 scheduled tick；split watcher 保持 paused，日报保持 active。

## 9. 运维流程

正常发布：

1. 本地全量测试与静态检查；
2. commit/push；
3. 保持交易任务 paused，在 VPS `git pull --ff-only`；
4. VPS 再跑全量测试；
5. 读取真实账户，确认 LONG/SHORT/挂单；
6. resync dry-run，确认跳过区间只有 HOLD 后 apply；
7. 运行一次 report-only 与日报；
8. 只恢复主引擎；split watcher、Overlay 保持 paused/disabled；
9. 观察至少一个完整 tick，再核对 FSM、真仓和 Telegram。

主引擎推荐在 15m 收线后一分钟运行：`1,16,31,46 * * * *`。

验证命令：

```bash
.venv/bin/python -m pytest tests/ -q
.venv/bin/python -m compileall bot exchange strategy scripts
bash -n scripts/*.sh
```
