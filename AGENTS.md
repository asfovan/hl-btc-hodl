# AGENTS.md — hl-btc-hodl 强制规则

> 改本仓任何东西前先读这里。面向用户的叙述一律用中文。

## P0：生产基线（任何代码、配置、文档、部署都不得偏离）

`hl-btc-hodl` 生产是 **BTC `unhedge_2x split`，ETH Overlay 全面关闭**：

- `NAKED_LONG`：持 UBTC 现货，并持有与现货等额的 BTC 永续 LONG；SHORT=0。
- `HEDGED`：保留 UBTC 现货，并持有与现货等额的 BTC 永续 SHORT；LONG=0。
- 现货永不因状态切换卖出；平 LONG 或平 SHORT 后都按交易所真实 free USDC 在保留保证金后买入 UBTC。
- `unhedge_2x` 固有启用盘中 naked stop；reduce-only stop 先平 LONG，split watcher 仅在真实 LONG=0 且 stop 终态确认 filled 后补齐 SHORT。
- `risk.reconcile_overlay` 生产常态必须为 `false`；仅在明确的缺失 LONG 修复窗口中临时启用，修复后立即恢复 `false`。
- committed mainnet 配置必须为 `strategy.overlay.enable: false`；production lock 必须拒绝重新启用。
  ETH Overlay 代码、状态文件和历史参数只保留作研究/审计，不得在生产启动 watcher、创建 entry/TP/SL 或维护仓位。
- 生产真仓要求 ETH perp 为 flat、ETH bot-owned 挂单为 0；日报继续只读核对 `overlay(off)`。
  任何 ETH 仓位或订单都视为异常，先停止新增风险并人工处置，不得靠恢复 Overlay watcher 将其解释为合法生产状态。
- 信号计算使用 UTC 1D 日线；UI、Telegram 和人工阅读时间显示使用 HKT/UTC+8。不得把显示时区反向写入信号日界。
- 锁定参数：`base=15m`、`EMA=UTC 1d/21`、`TP=4%`、`SL=3%`、`naked_stop=5%`。
- committed mainnet 配置必须保留 `execution.production_lock: true`；该锁会拒绝以上任何漂移。
  公开实盘入口必须同时启用此锁；研究配置只能预览。ETH 生产执行入口直接拒绝交易。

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
- no_agent split watcher 任务：`7ab43d92bed1`，生产保持 active；schedule 为
  `2-14,17-29,32-44,47-59 * * * *`，避开主引擎及前一分钟。
- no_agent ETH Overlay watcher 任务：`5d2bb126af99`，生产必须保持 **paused**，不得恢复。
- no_agent 只读日报任务：`a797c93f27ad`。
- 主引擎推荐 cron：`1,16,31,46 * * * *`，命令必须包含主引擎的 `--execute` 第二闸。
- split watcher 必须同时满足 `variant=unhedge_2x` 和 CLI `--execute` 才可执行。
- 即使 ETH Overlay watcher 被误启动，`strategy.overlay.enable=false` 也必须在构建交易运行时前直接跳过；
  重新启用必须重新回测、获得用户确认并修改 production lock，不能只恢复 cron。

部署或恢复前必须核对真实账户：UBTC 现货存在；NAKED_LONG 时 BTC LONG≈UBTC、SHORT=0，HEDGED 时
BTC LONG=0、SHORT≈UBTC；ETH 必须 flat 且 ETH 挂单为 0；BTC 挂单必须属于本策略命名空间。
不能只看本地 JSON 或 Dashboard。

## GAP、网络和成交规则

- K 线必须连续、新鲜、价格有效；1d open 必须对齐 UTC 00:00。
- 新 closed bar 超过一根或与 `last_bar_ms` 断档时，默认整拍 `gap_frozen`：零订单、零 FSM 推进、零维护，禁止按当前价格回放历史信号。
- production lock 可启用 `execution.gap_auto_recovery` 的窄范围例外：只允许 2–8 根完整连续 15m bar，且 Unified 真仓、BTC/ETH 挂单、NAKED stop 全部符合生产定义并逐根判定全部为 HOLD 时，备份后仅推进游标；恢复当轮仍零订单、零维护，heartbeat 保持 `new_risk_allowed=false`，下一正常 tick 才恢复。
- 自动检查出现历史 HEDGE/UNHEDGE、超过 8 根、历史覆盖不全、真仓/订单/ETH 异常或备份失败时必须继续冻结。此时使用 `python -m scripts.resync_after_pause` 先 dry-run；只有全部检查通过才允许加 `--apply --confirm-skip-history`。
- REST/TLS 读取允许有界重试；重试耗尽必须非零退出/显式报错，不得用旧行情、旧余额或猜测值继续下单。
- production lock 下，下单后必须重读交易所真仓并满足目标状态才可提交 FSM；部分成交只补真实缺口，最终不满足即失败。
- HEDGE/split 的 `hedge_entry/hedge_low` 只认确认快照中的真实 SHORT 平均开仓价；UNHEDGE 的 `naked_entry` 只认平 SHORT 成交的加权均价。
- production lock 下缺失或非法成交价必须失败且不保存 FSM；report-only 只可用当前市价展示预估。
  此处“不保存 FSM”指不得提交未知的状态转移；待定订单、已确认成交、保护故障和原退出来源必须耐久保存。
- 市场单及新止损在 POST 前保存稳定 cloid 和提交标志。已尝试提交但查单未知时，禁止自动重发（同 ID 也不重发）；需人工对账。
- 多腿转换按“确认平净旧腿 → 按真实可用额买现货 → 补齐目标腿 → 确认保护”推进；每笔成交先落盘再查仓，现货订单归属同时保存。
- SL 部分成交保持原来源并保护真实残仓，禁止补回 LONG；仅 LONG=0、来源止损全部明确 filled 且成交数量完整对账后才允许 split 补空。
- 新止损须为唯一、精确量化触发价、全量覆盖的止损市价单，独立查询确认后才撤旧保护。缺失锚点不等于“不需要止损”。
- ETH Overlay 累计损益只认 bot-owned OID 的真实 `closedPnl - fee`；仓位变化缺少匹配 fill 或成交字段非法时等待，
  不得按当前价格猜测 TP/SL 归因。
- 本地 FSM 与真仓冲突时 fail-closed；日报仅报告，不自动把异常仓位“解释”为合法状态。
- 未知 stop 终态不是 filled。不得因订单消失或价格位置推断已触发并制造新空仓。

## 状态与遥测

- `data/fsm_state.json` 使用 `schema_version: 2`，保存 FSM、锚点、游标、split stop、耐久交易意图/成交归档和遥测字段；不能直接删除。
- 直接 Python 入口和 resync 应用共用状态文件旁的 `.lock`；状态使用唯一临时文件、文件 fsync、原子替换及目录 fsync。
- 缺失生产状态文件必须恢复经核实的原始锚点，不再以当前价格冷启动。存在待定交易时不可清空字段或回滚旧引擎绕过对账。
- `data/nav_snapshots.jsonl` 与 `data/cashflows.jsonl` 是 append-only 遥测；写失败可 fail-open，但交易真值读取不可 fail-open。
- 旧 v1 状态中的 `ledger` 只在加载时忽略；下一次安全保存自动写成 v2，仓位、USDC 和债务只认交易所 snapshot。
- Dashboard 是展示层，不是真值源。状态验收以 HL 账户 snapshot + 本地 FSM 双重核对为准。

## 项目边界

- 纯状态机：`strategy/state_machine.py`。
- 执行计划：`bot/execution_plan.py`；生产调用必须显式传 `variant=unhedge_2x`。
- live 编排：`bot/state_engine.py`。
- 生产执行链：`bot/live_engine.py`、`bot/transition_journal.py`、`bot/live_safety.py`；`_run_legacy` 的历史执行分支仅保留供内部研究回归，不是公开实盘入口。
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

部署后先 report-only/日报验收，再恢复主引擎与 split watcher；ETH Overlay watcher 始终保持 paused。

## 2026-09-10 本地修复边界

本地 `execution_target: none`、ETH Overlay 关闭及原策略参数均未改变。本轮没有读取真实账户凭据进行交易验证、没有部署或修改调度；生产真实状态未经本轮查询。暂停态交接以策略主文档 §9 为准，历史“任务 active/账户持仓”记录不能充当当前核验结果。
Unified 四周期窗 0/4 的保证金结构阻断仍然成立；代码测试通过不等于允许恢复实盘。
