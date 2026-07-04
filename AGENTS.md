# AGENTS.md — hl-btc-hodl 规则与现状

> 改本仓任何东西前先读这里。面向用户的叙述一律用中文。

## P0 前置硬规则（改任何仓内代码/配置/文档**之前**必须执行）

**先同步再动手**——动笔修改本仓任何文件前,按序:

1. `git fetch --prune origin`;
2. 确认本地分支与 upstream 同步:`git status -sb` / `git rev-list --left-right --count @{u}...HEAD`;
3. **落后(behind)** → 先 `git pull --ff-only` 再开工;
4. **分叉(ahead+behind 同时非零)/ 合并冲突 / 存在不明本地改动** → **停止,向用户确认**,不擅自 merge/rebase/丢弃。

## 项目是什么

`hl-btc-hodl` 是 `btc-hodl unhedge_2x` 在 Hyperliquid 上的 BTC-HODL 镜像,跑在 USDC/HL 账户。

北极星:

- 维持一笔 BTC 现货/UBTC 底仓。
- 进攻态:基础 FSM 状态为 `NAKED_LONG`;执行 = 持现货 BTC + 一条固定数量的 1x BTC 永续多腿叠加。
- 防守态:保留现货 BTC,把多腿叠加换成一条等额 BTC 永续空头对冲(`HEDGED`)。
- 空头对冲的盈利用来买更多 BTC。现货 BTC 不被策略状态机卖出。
- 不做 1h 恒定杠杆再平衡。永续叠加在下一次状态转移前是固定数量。
- FSM 命名与 `btc-hodl` 保持兼容:`NAKED_LONG <-> HEDGED`。不要把 `NAKED_2X` 建模成独立的第三态。

本仓不是旧的 `hl-btc-lever` V-D bot。V-D 是 `LEVERED <-> FLAT`、U 本位 NAV 导向;本仓是 BTC 库存导向,
但同样用 USDC/HL 执行账户。

## 当前现状

2026-07-02(灰度运行;VPS songshu 已接 15m engine + 1m split watcher):

- 纯状态机逻辑在 `strategy/state_machine.py`;HL 执行已接线于 `bot/state_engine.py` + `bot/hl_order_router.py`,
  受双闸保护(`--execute` 且 `execution.execution_target=mainnet`),并有 `max_order_btc` 灰度下单上限。
- `data/fsm_state.json` 只存【当前】FSM 状态。每个 LIVE tick 另会向 `data/nav_snapshots.jsonl` append 一行,
  并把手工 UBTC 现货买卖同步到 `data/cashflows.jsonl`,供只读 dashboard 画余额曲线/计算币本位 TWR ——
  见下「Dashboard 遥测与风险口径」。
- 本仓已有 `scripts/run_state_engine.sh` 与 `scripts/run_split_watcher.sh`;部署口径为 VPS songshu/no_agent:
  主引擎每 15m 跑一次,split watcher 每分钟启动、内部 5s 轮询。不要擅自扩大仓位上限、改 cron 频率或新增
  mainnet 执行入口。
- 当前 live 仍停在首个 `NAKED_LONG` 灰度态;下一步必须实测 `naked_stop` 平多→补空、以及 `UNHEDGE` 平空→买 UBTC→开多全链路。
- 任何策略/参数改动必须先在 `binance-backtest` 验证。
- 主策略文档:`docs/hl-btc-hodl-strategy.md`。

## Dashboard 遥测与风险口径(改账本 / NAV 前必读)

- **NAV 时序**:每个 LIVE tick,`run_once` 向 `data/nav_snapshots.jsonl` append 一行 —— `{ts, nav, spot_btc, state}`,
  其中 `nav` = 完整美金 NAV = `equity_usd`(perp `accountValue` + 未质押 free spot USDC)+ UBTC 库存市值。
  append-only、fail-open(写失败只丢一个点,绝不阻断交易)。dashboard 读它画「BTC Stack & Equity」曲线,并结合
  BTC cashflow 计算币本位 TWR。**保持 append-only**(不要改成 DB / 整文件原子重写)。
- **BTC cashflow 时序**:每个 LIVE tick,`run_once` 扫 HL spot fills,把非 bot 自己订单的 UBTC 买/卖写入
  `data/cashflows.jsonl`(`amount_btc`:买正卖负)。bot 自己的策略买币通过持久化 spot order oid 排除,避免把
  策略收益再投资误记成外部注资。每行 `source` 保留 coin/side/fee/oid 等审计字段,便于核验 HL 真实 fill。
  该文件只用于 dashboard 币本位 TWR 剔除外部流入/流出。
- **USDC 负债账本是策略镜像/诊断口径,不是 HL 真实借款账**。`bot/coin_accounting.py` 里 `ledger.usdc`
  与 `risk.max_debt_ratio` 建模的是 `btc-hodl unhedge_2x` 的币本位仿真;LIVE 转移保存状态时会持久化这条
  paper mirror,所以首个转移后它不保证为 0。HL 统一账户下 2x 那条腿是 **perp 保证金/杠杆**,不是借 USDC;
  真实风险仍以交易所 snapshot、NAV、强平价/保证金为准。dashboard 不能把 `ledger.usdc` 当真实 Hidden Debt。
- 不要删除 `data/fsm_state.json`。冷启动会用当前价/当前仓位重建 `naked_entry` 或 `hedge_low`;若在深回撤中重建,
  保护线会整体漂移,必须人工核锚后再继续实盘。

## 工作约定

- 策略或参数改动必须从 `/home/asfos/projects/binance-backtest` 起步。
- 未经用户明确批准,不要接 cron 或 mainnet 执行。
- 新的带日期的文档/回测报告须含 `YYYY-MM-DD_HHMM`;权威主策略文档为 `docs/hl-btc-hodl-strategy.md`。
- 本仓与 `hl-btc-lever`、`btc-hodl` 保持独立;复制概念,不共享运行时状态。
- 改代码前用 `python -m pytest tests/` 跑测试。

## 仓库地图

| 路径 | 用途 |
| --- | --- |
| `strategy/` | 纯状态机与模型代码 |
| `bot/` | 执行引擎(report-only / mainnet 双闸)、配置与状态持久化 |
| `exchange/` | HL/现货执行适配边界 |
| `configs/` | 运行时配置模板 |
| `data/` | 运行时状态(gitignored):`fsm_state.json`(当前 FSM)+ append-only `nav_snapshots.jsonl`(dashboard NAV 遥测)+ `cashflows.jsonl`(BTC 外部流入/流出) |
| `docs/` | 设计笔记与回测交接记录 |
| `tests/` | 状态机与持久化测试 |
