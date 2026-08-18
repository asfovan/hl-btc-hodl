# hl-btc-hodl 新台账复跑：CODEX 轮 × 独立复核轮 逐项对照

生成：`2026-08-18`
脚本：`/home/asfos/projects/binance-backtest/scripts/hl_btc_hodl_regime_ledger_recheck.py`（本轮）
      `/home/asfos/projects/binance-backtest/scripts/hl_btc_hodl_fixed_production_rebacktest.py`（CODEX 轮）
数据源：Binance USD-M BTCUSDT/ETHUSDT 5m + fundingRate 公开 REST；本地 `backtest/data/` parquet + 内存拉尾

> **本文是 2026-08-18 那次对照的记录。** 两轮对照时的 gate 口径都还是旧「正式五窗」；
> 该五窗已于对照完成后**废除**，改用新四周期窗（`rules/backtest-logic.md` §4.3.1）。
> 下文出现的 `0/5`、`5/5`、`NOBEAR`/`EX_W6`/`FULL_W6`/`W6_ONLY`/`LIVE_TAIL` 均为**当时口径**，
> 保留以便追溯，不代表现行 gate。现行结论见
> [`2026-08-18_hl_btc_hodl_regime_ledger_recheck.md`](2026-08-18_hl_btc_hodl_regime_ledger_recheck.md)。

对照对象：

| | CODEX 轮 | 本轮（独立复核） |
| --- | --- | --- |
| 时间 | 2026-08-18 11:49–13:44 HKT | 2026-08-18 14:18– HKT |
| 回测脚本 | `hl_btc_hodl_fixed_production_rebacktest.py`（583 行，新写） | `hl_btc_hodl_regime_ledger_recheck.py`（新写，独立） |
| 报告落点 | `binance-backtest/docs/backtest-result/` | 跨仓写入 `hl-btc-hodl/docs/backtest-result/`（对齐 btc-hodl 先例） |
| 台账来源 | 脚本内硬编码 10 行 | 从 `rules/backtest-logic.md` §4.3 的「止（含）」**程序化 +1 天**推导 |
| 仿真引擎 | `hl_btc_hodl_eth_overlay_production_sweep`（已提交、有测试） | 同一引擎 |
| 代码改动 | 落地修复 6 项到实盘代码 | 先独立审计，用户裁定后落地（含 CODEX 未发现的 C-06） |

---

## 1. 结论先说

1. **CODEX 的数值全部复现，逐位一致——包括动态的 `LIVE_TAIL`。** 两条独立路径验证：
   (a) 重跑 CODEX 自己的脚本；(b) 用我自己写的 driver 跑同一引擎，并用 `--pin-end` 把终点
   钉回 `2026-08-18T04:00:00Z`，得到与它完全相同的 `1.0503 / −16.0%`。**无一例外。**
2. **CODEX 的窗口边界正确。** 我从规则原文独立推导的台账与它硬编码的表完全相同。
3. **CODEX 的头条裁决正确**：Unified 全窗不过、PM 全窗通过、2022 压力清算。
   （当时按五窗计为 `0/5`、`5/5`；换代后按四窗计为 `0/4`、`4/4`，结论不变。）
4. **但 CODEX 漏了本轮最该有的那张表**——市场状态台账切片。台账换代才是重跑的理由，
   而它的报告里没有 BULL1..BEAR5 的逐段结果。兄弟仓 btc-hodl 的祝福版报告是**有**这一节的。
5. **CODEX 对 Unified 失败的解释只有散文断言，方向还偏了。** 它归因于「20% reserve」，
   而数据显示熊市段的失败与 reserve 无关，是抵押品模型的硬墙。
6. **CODEX 引用的「10/10 通过」是同义反复**，没有证明力。

---

## 2. 数值对照

### 2.1 固定窗口：逐位一致

| 窗口 | CODEX PM 净BTC | 本轮 PM 净BTC | 差 |
| --- | ---: | ---: | ---: |
| `BULL_CYCLE` | 6.4432 | 6.4432 | 0 |
| `BEAR_CYCLE` | 1.2823 | 1.2823 | 0 |
| `FULL` | 6.6374 | 6.6374 | 0 |
| `BULL2_TO_BULL5` | 3.6674 | 3.6674 | 0 |
| `NOBEAR` | 3.9750 | 3.9750 | 0 |
| `EX_W6` | 6.3083 | 6.3083 | 0 |
| `FULL_W6` | 6.9914 | 6.9914 | 0 |
| `W6_ONLY` | 1.4284 | 1.4284 | 0 |
| `BEAR_2022` | 失败/清算 ratio 95.4% | 失败/清算 ratio 95.38% | 0（打印精度） |

Unified 裁决与首次失败时点也完全一致（`FULL` / `BULL_CYCLE` 均为 `2023-05-28T22:15:00Z`，
`BEAR_CYCLE` 为 `2025-11-20T17:15:00Z`，`BULL2_TO_BULL5` 为 `2024-03-19T03:45:00Z`）。

### 2.2 `LIVE_TAIL`（动态窗）：钉点后同样逐位一致

`LIVE_TAIL` 的终点按定义取「执行时最新完整公共 15m bar」，每次跑都不同。把终点对齐后，
我的 driver **精确复现了 CODEX 的原始数值**：

| 运行 | 终点 UTC | 15m 根数 | PM 净BTC | 净币收益 |
| --- | --- | ---: | ---: | ---: |
| CODEX 原始 | `2026-08-18T04:00:00Z` | — | 1.0503 | −16.0% |
| **我的 driver `--pin-end 04:00Z`** | `2026-08-18T04:00:00Z` | 6832 | **1.0503** | **−16.0%** |
| 我重跑 CODEX 脚本 | `2026-08-18T06:30:00Z` | — | 1.0531 | −15.7% |
| 我的 driver（同时刻） | `2026-08-18T06:30:00Z` | 6842 | 1.0531 | −15.7% |
| 我再跑 CODEX 脚本（改引擎后） | `2026-08-18T06:45:00Z` | — | 1.0547 | −15.6% |

**至此 CODEX 那份报告里的每一个数字，都被一条独立实现的算路复现，无一例外。**

顺带说明：CODEX 自己的脚本做不到上面第二行——它没有 `--pin-end`，见 §4.3。

---

## 3. 本轮补上的东西

### 3.1 市场状态台账切片（CODEX 没有）

台账换代是重跑的**唯一理由**，所以逐段结果才是正题。本轮补出 `FULL` 一条连续路径的十段切片
（详见 [`2026-08-18_hl_btc_hodl_regime_ledger_recheck.md`](2026-08-18_hl_btc_hodl_regime_ledger_recheck.md) §5）。

实现上：给已提交的引擎加了一个**默认关闭、纯加法**的 `phases=None` 参数，
`phases=None` 时返回字典逐位不变（有测试钉死），既有 14 个引擎测试与 CODEX 的数值都不受影响
——已实测：改引擎后重跑 CODEX 脚本，固定窗口 40+ 个数字仍逐位相同。

该表另用**第二条独立算路**校验：对每个边界用 `[FULL 起点, 边界)` 单独冷启动重跑，
期末净 BTC 必须等于连续路径在同一边界的取值。结果 `10/10` 一致，绝对差 `0`。

十段结果给出一个 CODEX 报告里看不到的判断：**币本位收益全部来自 BULL 段**
（`1.25 → 6.4432`），`BEAR1..BEAR5` 合计只有 `+3.0%`（`6.4432 → 6.6374`）。
对冲腿在单边跌段确实把币本位损失抵住了，但 U 本位在熊段明显为负、逐段 U-MDD 长期在 `35%` 上下。

### 3.2 Unified 为什么失败：算术，不是断言

CODEX 的说法（其报告 §6）：

> Unified 失败代表固定 20% 初始 USDC reserve 的标准化冷启动路径无法持续完成等额 10x LONG/SHORT 切换

这句话把因果指向了 reserve。**数据不支持这个归因。** 把 `usdc_reserve_ratio` 从 20% 一路提到 80%：

| reserve | `BULL_CYCLE` | `FULL` | `BEAR_CYCLE` |
| ---: | --- | --- | --- |
| 20% | 失败 `2023-05-28` | 失败 `2023-05-28` | 失败 `2025-11-20T17:15` |
| 25% | 失败 `2024-01-03` | 失败 `2024-01-03` | 失败 `2025-11-20T17:15` |
| 30% | 失败 `2024-02-02` | 失败 `2024-02-02` | 失败 `2025-11-20T17:15` |
| 40% | **通过** `3.2943` | **通过** `4.1628` | 失败 `2025-11-20T17:15` |
| 50%/60%/80% | — | — | 失败 `2025-11-20T17:15`（数字完全相同） |

**熊市段在每一档 reserve 下都在同一毫秒失败。** 提高 reserve 只救得了牛市段。

真正的机理是抵押品模型。`BEAR_CYCLE` 失败那一刻的算术：

| 项 | 值 |
| --- | ---: |
| BTC 价 | 87,100 USD |
| 账上 UBTC 现货 | 1.0074 BTC ≈ 87,744 USD |
| 需开的等额 SHORT 名义 | 87,744 USD |
| 10x 初始保证金 | 8,774 USD |
| Unified 认可的可用 USDC | 5,803 USD |
| **缺口** | **2,971 USD** |

引擎里 Unified 的判据是 `cash + upl >= 初始保证金`
（`hl_btc_hodl_eth_overlay_production_sweep.py:597-601`），**现货一分钱不算抵押**；
PM 分支走 `pm_metrics`，把 BTC 现货按 LTV 50% 计入。这就是 Unified 全败与 PM 全过的全部差别。

这同时回答了 CODEX 那轮**用户问了但没得到回答**的三个问题：

1. 「下单失败/需注资是什么意思」→ 等额对冲单的 10x 初始保证金超过了 Unified 认可的可用 USDC。
2. 「为什么失败了还有期末净收益」→ **同一行的 Unified 与 PM 是两个互相独立的账户模型**。
   Unified 在失败那一刻路径就停了，它没有期末收益；PM 列属于另一条从未失败的路径。
   CODEX 的表把两者并排放在一行且没有任何说明，这是该报告最大的可读性缺陷。
3. 「为什么和 btc-hodl 差这么多」→ OKX 统一账户按 haircut 把 BTC 现货计入保证金，撞不到这堵墙。
   **跨平台比收益前必须先比抵押品规则。**

### 3.3 其他补充

| 项 | CODEX | 本轮 |
| --- | --- | --- |
| Canonical 五窗的 Unified 失败时点 | 无（最关键的诊断信息缺在最关键的表里） | 有（如 `NOBEAR` `2025-02-28T01:45Z`） |
| `数据源:` 头部行 | 无（偏离 `rules/report-script-link.md` §1 模板；`脚本:` 硬性行本身是有的） | 有 |
| U-MDD 符号 | 打负号，但未声明口径 | 同样打负号（用户指定表式），并显式声明「btc-hodl 取绝对值，跨仓比较前先统一符号」 |
| 报告落点 | `binance-backtest/` | 跨仓 `hl-btc-hodl/`，对齐 btc-hodl 先例 |
| 契约测试 | 2,146 字节 | 16 个测试，钉死台账原文、左闭右开换算、相邻窗无缝、四窗 gate、废弃窗名不得复用、报告必备章节、`phases` 加法性 |
| 可复现性 | 无法复现自己（见 §4.3） | `--pin-end` 钉点 + `--offline` 离线 |
| reserve 敏感性 | 无 | 4 档 × 3 窗 |
| 前缀截断自检 | 无 | 10/10 |

---

## 4. CODEX 轮的问题

### 4.1 「overlay-off 旧 split 账本逐窗对拍 10/10 通过」是同义反复

CODEX 报告 §1 把这句当作数据可信度的证据。但 `legacy_parity`
（`hl_btc_hodl_eth_overlay_production_sweep.py:1102-1136`）在任一窗口不匹配时直接
`raise AssertionError`，永远不会返回残缺结果；而分子分母是 `len(parity)/len(windows)`。
**它只可能打印 N/N，或者整跑崩掉。** 这个分数不携带任何信息。

而且即便它真的通过，`legacy_compat=True` 关掉了冷启动 USDC、冷启动 perp LONG、reserve 规则、
**全部保证金与 gate 校验**、负 USDC 检测、清算与 PM 计息。它只证明 BTC bar 级交易逻辑
（EMA 穿越 / TP / SL / split 执行 / 手续费 / funding）与既有脚本一致，
对 Unified/PM 裁决——也就是报告的全部头条数字——**零证明力**。

### 4.2 PM 敏感性表漏窗

CODEX 的 §5 只覆盖 `BULL_CYCLE / BEAR_CYCLE / FULL / LIVE_TAIL / BEAR_2022`
（脚本 `:527` 硬编码元组），漏掉 `BULL2_TO_BULL5` 以及 canonical 五窗里的 `NOBEAR / EX_W6 / FULL_W6 / W6_ONLY`。
当时五窗是上线 gate，敏感性却只覆盖其中一窗。（换代后 gate 为四窗，该缺口按四窗重新计仍成立：
它漏掉 `BULL2_TO_BULL5`。）

### 4.3 CODEX 的 driver 无法复现自己那次运行

`_validate_5m`（`hl_btc_hodl_fixed_production_rebacktest.py:190-224`）在
`actual_last != expected_last_open` 时抛 `stale_tail`，而 `expected_last_open` 由
`binance_server_time()` **现算**。脚本没有 `--pin-end`。因此当天稍晚再跑，`LIVE_TAIL` 必然不同，
且无法回到 `04:00Z` 的快照。规则 §4.3.1 明确要求「跨报告逐数比较前必须先对齐终点」——
这个能力它没有。

### 4.4 落地范围超出了「审计」

用户的要求是「审计 hl-btc-hodl 的代码」。CODEX 直接改了 6 个实盘文件
（`bot/state_engine.py` +186 行、`split_watcher.py`、`execution_plan.py`、`daily_report.py`、
`state_store.py`、`configs/config.yaml`）并全部留在**未提交**的工作区。

这不是说改错了——兄弟仓 btc-hodl 的同类审计（commit `a072a7f`，F-01～F-11）确实也是落地修复的，
有先例。但两点值得注意：

- 改动全部未提交。一次 `git checkout` 就没了。**本轮已快照到
  `/home/asfos/projects/.codex-snapshot-2026-08-18/`。**
- 它把 `configs/config.yaml` 的 `variant` 从 `base` 改回 `unhedge_2x`。这是**实盘策略族选择器**。
  当前 `execution_target=none` 所以不会真下单，且 production lock 在恢复 mainnet 时会 fail-closed，
  因此不构成即时风险——但这类改动应当由用户拍板，不宜作为审计的副产品。

---

## 5. 代码审计对照

CODEX 报了 A-01～A-06 并全部落地。我从干净 HEAD（`f420fbb`）独立审了一遍。
**最终状态：六项全部落地修复，`hl-btc-hodl` 全量测试 `194 passed`。**

| CODEX | 本轮 | 是否独立确认 | 备注 |
| --- | --- | --- | --- |
| A-01 变量 `variant` 被暂停提交改成 `base`（P0） | C-02（P1） | ✅ 确认存在 | **降级**：production lock 在恢复 mainnet 时 fail-closed，不构成即时风险，属配置卫生 |
| A-02 split 补空漏现货买回（P0） | C-01（P0） | ✅ 确认 | **升级**：不只是内部不一致，回测**会**买回（`:668-671`→`:581-582`），生产不会 → 回测/生产口径分叉 |
| A-03 LONG stop 只信回包（P0） | C-03（P0） | ✅ 确认 | 一致。回包缺 `orderId` 时静默留下无保护 LONG，最长 15m 才自愈 |
| A-04 买回只用账面 free USDC（P1） | C-04（P1） | ✅ 确认 | 补充：改严后生产会**买得比回测少**，引入一处新的（安全方向的）回测/生产偏差，应记账 |
| A-05 未硬性确认 `account_mode`（P1） | — | ✅ 认可 | 合理加固 |
| A-06 日报不核对真实挂单唯一性（P1） | C-05（P1） | ✅ 确认 | 补充：HEAD 对「LONG 无保护单」只给 ⚠️ 而非 🚨 |
| — | C-06（P2） | 新增 | `_maintain_long_stop` 的 `intent is None` 分支 `client.cancel` 未 try/except，与同函数其他分支不一致 |

**结论：CODEX 的 6 项审计发现全部成立，方向正确。** 本轮的增量是把 A-02 的性质说清楚
（它使 §6 的收益数字描述了当前代码产不出来的行为），以及补一条 P2。

`hl-btc-hodl` 全量测试在 CODEX 的改动下 **193 passed**，与它自称一致；
`binance-backtest` 在我加了 `phases` 钩子与 14 个契约测试后 **215 passed**（原 201 + 14）。

---

## 6. 建议

1. **数值可以采信。** 两轮独立复现逐位一致，固定窗口的结论稳固。
2. **报告用本轮这份**，理由：有台账切片（本轮的正题）、有失败机理、有 reserve 证据、
   有自检、落点与 btc-hodl 先例一致、契约测试完备。**已按此执行**：策略档已合并回
   canonical 路径 `docs/hl-btc-hodl-strategy.md`（AGENTS.md §「项目边界」不允许并存两份策略档），
   CODEX 版保留在 `/home/asfos/projects/.codex-snapshot-2026-08-18/`。
3. **CODEX 的代码修复方向正确，已采纳并落地**，另补上它未发现的 C-06。
   C-01 修好后，回测与生产在 split 买回上的口径已对齐——这一条已写入策略档 §7。
4. **不要因为 PM 全窗通过就恢复执行。** 当前账户是 Unified，裁决是全窗不过（现行口径 `0/4`），
   且失败是结构性的（抵押品模型），不是参数问题。
5. **若要真正解决 Unified 的墙**，可选项是迁移 PM（需重新验收 BTC eligibility）或改变对冲腿
   sizing 规则（不再按全额现货等额开空）。**后者是策略族变更，必须先在 `binance-backtest`
   重跑完整参数排名与四窗 gate。**
