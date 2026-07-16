# AGENTS.md — hl-btc-hodl 强制规则

> 改本仓任何东西前先读这里。面向用户的叙述一律用中文。

## P0：生产基线（任何代码、配置、文档、部署都不得偏离）

`hl-btc-hodl` 生产是 `unhedge_2x split + ETH 0.10x/SL5`：

- `NAKED_LONG`：持 UBTC 现货，并持有与现货等额的 BTC 永续 LONG；SHORT=0。
- `HEDGED`：保留 UBTC 现货，并持有与现货等额的 BTC 永续 SHORT；LONG=0。
- 现货永不因状态切换卖出；平 LONG 或平 SHORT 后都按交易所真实 free USDC 在保留保证金后买入 UBTC。
- `unhedge_2x` 固有启用盘中 naked stop；reduce-only stop 先平 LONG，split watcher 仅在真实 LONG=0 且 stop 终态确认 filled 后补齐 SHORT。
- `risk.reconcile_overlay` 生产常态必须为 `false`；仅在明确的缺失 LONG 修复窗口中临时启用，修复后立即恢复 `false`。
- ETH Overlay 已获准在当前 NAV 上进行同主账户小资金灰度：只能使用 `ETH` perp、cross margin 与主账户凭据；
  禁止独立子账户/独立 env/BTC Overlay 路径。仓位严格为 `0.10 × UBTC数量 × BTC市价`，不得用固定
  USD cap 截断 SPOT BTC 驱动的真实 sizing。
- ETH 新 entry 必须同时满足：专用 heartbeat 新鲜、BTC=`NAKED_LONG`、`new_risk_allowed=true`、
  unified 账户模式且真实 ratio≤`risk.max_overlay_entry_account_ratio=0.70`、可用 USDC 足以覆盖 ETH 5x 初始保证金 + `$10` 运行缓冲。
  canonical unhedge_2x LONG 的当前保证金在平多后释放给下一次 BTC full-short，不可重复预留两次。
  已有 ETH LONG 在门失效时只维护 reduce-only TP/SL，不自动砍仓。
- 信号计算使用 UTC 1D 日线；UI、Telegram 和人工阅读时间显示使用 HKT/UTC+8。不得把显示时区反向写入信号日界。
- 锁定参数：`base=15m`、`EMA=UTC 1d/21`、`TP=4%`、`SL=3%`、`naked_stop=5%`。
- committed mainnet 配置必须保留 `execution.production_lock: true`；该锁会拒绝以上任何漂移。

如果代码、配置、文档或运行真仓与上述任一条冲突，立即停止下单并按故障处理；不能用“历史兼容”覆盖 P0。

## P0：改动前同步规则

按序执行：

1. `git fetch --prune origin`；
2. `git status -sb` 与 `git rev-list --left-right --count @{u}...HEAD`；
3. behind 时先 `git pull --ff-only`；
4. ahead+behind、冲突或不明本地改动时停止并向用户确认，不擅自 merge/rebase/丢弃；
5. 改代码前运行 `.venv/bin/python -m pytest tests/ -q`，保留基线结果。

## 生产运维锚点

- VPS SSH 别名：`binance-vps`（songshu 网关宿主）；部署目录：`/home/ubuntu/projects/hl-btc-hodl`。
- no_agent 主引擎任务：`cc99dedccc43`。
- no_agent split watcher 任务：`7ab43d92bed1`，生产保持 active；schedule 与 ETH watcher 一样避开主引擎及前一分钟。
- no_agent ETH Overlay watcher 任务：`5d2bb126af99`，生产小资金灰度保持 active；schedule 必须为
  `2-14,17-29,32-44,47-59 * * * *`，主动避开主引擎的 `:01/:16/:31/:46` 及其前一分钟，
  防止 55 秒 watcher 跨分钟占锁；共享锁是第二层保护。
- no_agent 只读日报任务：`a797c93f27ad`。
- 主引擎推荐 cron：`1,16,31,46 * * * *`，命令必须包含主引擎的 `--execute` 第二闸。
- split watcher 必须同时满足 `variant=unhedge_2x` 和 CLI `--execute` 才可执行。
- ETH Overlay watcher 已获准用于小资金灰度；live 必须通过专用主引擎 heartbeat、
  `NAKED_LONG` 状态门、同账户保证金门，并与主引擎共用账户变更锁。heartbeat 失效时 FLAT 撤 entry，
  已有 LONG 只维护 reduce-only TP/SL。

部署或恢复前必须核对真实账户：UBTC 现货存在；NAKED_LONG 时 BTC LONG≈UBTC、SHORT=0，HEDGED 时
BTC LONG=0、SHORT≈UBTC；ETH 只能为 flat 或 Overlay LONG，ETH SHORT 永远非法；BTC/ETH 挂单必须属于各自命名空间。
不能只看本地 JSON 或 Dashboard。

## GAP、网络和成交规则

- K 线必须连续、新鲜、价格有效；1d open 必须对齐 UTC 00:00。
- 新 closed bar 超过一根或与 `last_bar_ms` 断档时，整拍 `gap_frozen`：零订单、零 FSM 推进、零维护，禁止按当前价格回放历史信号。
- 暂停后使用 `python -m scripts.resync_after_pause` 先 dry-run；只有真实仓位符合当前 variant 且所有跳过 bar 都是 HOLD，才允许加 `--apply --confirm-skip-history`。
- REST/TLS 读取允许有界重试；重试耗尽必须非零退出/显式报错，不得用旧行情、旧余额或猜测值继续下单。
- production lock 下，下单后必须重读交易所真仓并满足目标状态才可提交 FSM；部分成交只补真实缺口，最终不满足即失败。
- HEDGE/split 的 `hedge_entry/hedge_low` 只认确认快照中的真实 SHORT 平均开仓价；UNHEDGE 的 `naked_entry` 只认平 SHORT 成交的加权均价。
- production lock 下缺失或非法成交价必须失败且不保存 FSM；report-only 只可用当前市价展示预估。
- ETH Overlay 累计损益只认 bot-owned OID 的真实 `closedPnl - fee`；仓位变化缺少匹配 fill 或成交字段非法时等待，
  不得按当前价格猜测 TP/SL 归因。
- 本地 FSM 与真仓冲突时 fail-closed；日报仅报告，不自动把异常仓位“解释”为合法状态。
- 未知 stop 终态不是 filled。不得因订单消失或价格位置推断已触发并制造新空仓。

## 状态与遥测

- `data/fsm_state.json` 使用 `schema_version: 2`，只保存 FSM、锚点、游标、split stop 和遥测字段；不能直接删除。
- `data/nav_snapshots.jsonl` 与 `data/cashflows.jsonl` 是 append-only 遥测；写失败可 fail-open，但交易真值读取不可 fail-open。
- 旧 v1 状态中的 `ledger` 只在加载时忽略；下一次安全保存自动写成 v2，仓位、USDC 和债务只认交易所 snapshot。
- Dashboard 是展示层，不是真值源。状态验收以 HL 账户 snapshot + 本地 FSM 双重核对为准。

## 项目边界

- 纯状态机：`strategy/state_machine.py`。
- 执行计划：`bot/execution_plan.py`；生产调用必须显式传 `variant=unhedge_2x`。
- live 编排：`bot/state_engine.py`。
- 账户/订单适配：`exchange/`。
- 权威主文档：`docs/hl-btc-hodl-strategy.md`。不要再新增会竞争生产口径的策略说明文档。
- 参数或策略族变更必须先在 `/home/asfos/projects/binance-backtest` 验证；不得在本仓直接把研究结论改成生产配置。

## 交付检查

至少执行：

```bash
.venv/bin/python -m pytest tests/ -q
.venv/bin/python -m compileall bot exchange strategy scripts
bash -n scripts/*.sh
```

部署后先 report-only/日报验收，再分别恢复主引擎、split watcher 与 ETH Overlay watcher。
