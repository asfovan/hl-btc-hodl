# hl-btc-hodl overlay 腿开发方案(镜像 btc-hodl §8.8,HL 落地)

> 建档 2026-07-05 13:12。方案设计=Claude;实现=CODEX;验收=Claude。
> 蓝本:`btc-hodl/docs/btc_hodl_hedge_strategy.md` §8(尤其 §8.7 执行规范 + §8.8 状态图,🔒 已锁定)
> 与 OKX 参考实现 `btc-hodl/{strategy/overlay_machine.py, bot/overlay_leg.py, bot/overlay_watcher.py}`。
> 本文同时吸收 2026-07-05 对 OKX 版的全量审计结论(§10 对照表)与其修复文档
> `btc-hodl/docs/2026-07-05_overlay_sl_stale_size_fix.md`(F1/F2/F3 直接进 HL 初版)。

---

## 0. 一句话定义

在囤币主策略之外,独立维护一条 **BTC 永续逢跌做多腿**:FLAT 维护高水位锚,回撤 `drop` 抄底
(post-only maker 买);LONG 挂 TP 阶梯 `1R/1.5R/2R@50/25/25`(maker 卖)+ SL `entry×(1−sl)`
(trigger 市价,唯一滑点敞口);回合结束锚点重置为当前价,再跌一个 drop 重开。
状态机、价位公式、TP/SL 语义与 §8.8 **逐字一致**;参数初值镜像 OKX 锁定配置
(`drop_trigger=0.10 / mult=1.0 / sl=0.05 / tp_ladder=[1,1.5,2] / tp_splits=[.5,.25,.25]`),
真值以本仓 `configs/config.yaml` 为准,代码不硬编码。

---

## 1. 关键架构决策:overlay 跑在**独立 HL 账户**(本文最重要一节)

OKX 版靠「不同 instrument」天然隔离真值(base=BTC-USDT-SWAP,overlay=BTC-USD-SWAP)。
**HL 没有这个选项**:一个账户对同一 coin 只有**一个净持仓**(无双向持仓模式),而 base 腿本身
就持有 BTC 永续(NAKED_LONG=1x 多腿 / HEDGED=等额空腿)。同账户叠 overlay 多腿的后果:

- HEDGED:overlay 多腿与 base 空腿**净额抵消** → base 的目标态幂等执行器
  (`_execute_event_live`:missing = 目标 − 真实)读到「空腿不足」→ 补空 → overlay 仓位被吞;
- NAKED_LONG:HEDGE 转移时 `market_close` 平**全部**多腿(含 overlay 的份额)→ overlay 被误平;
- 若为绕开而给 base 引擎加「逻辑份额拆分」,等于在净持仓上重建纸面账本 —— 正是
  btc-hodl state.db v2 重构刚刚根除的病,**拒绝**。

**结论:overlay 使用独立 HL 账户(新地址,单独 `.env.overlay` 凭据),与 base 账户零共享。**

- 真值隔离:overlay 账户的 BTC 净持仓 = overlay 腿仓位,天然独占(与 OKX「bot 独占 instrument」
  同款纪律,写进运维约定:该账户禁止手动交易);
- 强平隔离:overlay 打穿只烧自己的 USDC 保证金,**不摸 base 账户**(优于 OKX cross 共用抵押,
  §8.3 的合并强平压力在 HL 版天然不存在);
- 成本:需单独注资 USDC 作保证金(见 §6 注资规则);sizing 的「共用 BTC 余额」改为
  **只读主账户 UBTC**(Info 无签名读数,不需要主账户私钥)。

## 2. 冻结区

| 冻结对象 | 白名单例外 |
|---|---|
| base 全链路:`strategy/state_machine.py`、`bot/state_engine.py`、`bot/execution_plan.py`、`bot/coin_accounting.py`、`bot/split_watcher.py`、cashflow/nav 遥测 | 无(overlay 完全独立,不进 `run_once`) |
| `strategy/overlay_machine.py`:从 btc-hodl **原样复制**(纯函数,与回测对拍) | 仅模块 docstring 可加 HL 注记;公式/字段/默认值零改动 |
| `exchange/hl_client.py` 既有方法 | **仅新增**方法(§4),不改既有签名/行为 |
| 参数取值 | 以 config 为准,文档/代码不复述硬编码 |

## 3. 模块布局(全部新增,不碰 base)

| 路径 | 内容 |
|---|---|
| `strategy/overlay_machine.py` | 复制自 btc-hodl(OverlayState/OverlayParams/OverlayLeg + 价位纯函数 + 状态迁移)。`tp_leg_contracts` 的「张数」在 HL 语境=**BTC size**(szDecimals 粒度),lot_sz 参数传 HL size step |
| `bot/overlay_leg.py` | HL 编排:每 tick「读真值 → 对账 fill → 维护挂单」,结构镜像 OKX 版(§5 语义逐条对照) |
| `bot/overlay_watcher.py` | 独立 runner:5s 轮询 + `--once/--loop/--quiet-idle`,**两级独立 flock**:cron 包装器自防重叠用 `OVERLAY_WRAPPER_LOCK`(缺省 `/tmp/hl-btc-hodl_overlay_watcher.lock`),Python 内层用 `OVERLAY_WATCHER_LOCK`(缺省 `/tmp/hl-btc-hodl_overlay.lock`)。**两级必须不同文件**——flock 按 open file description 判冲突,共用一个文件时包装器持锁期间内层每拍都拿不到锁,watcher 100% 空转(2026-07-05 验收实测发现并修复,有回归测试守护);与 base 引擎无共享状态故不与其共锁 |
| `bot/overlay_state.py`(或并入 overlay_leg) | `data/overlay_state.json` 读写:leg 字段 + 订单锚(entry_oid/tp_oids/sl_oid + cloid)+ `realized_usd`;原子写(tmp+replace),模式同 `StateStore` |
| `data/overlay_nav.jsonl` | 每次维护 tick append overlay 账户 `{ts, account_value, position_szi, state}`(fail-open,只丢点不阻断)——**硬真值曲线**,灰度复盘依据 |
| `scripts/run_overlay_watcher.sh` | songshu no_agent 每分钟包装(内部 `--loop --poll-seconds 5 --run-seconds 55 --quiet-idle`),模式同 run_split_watcher.sh |

## 4. `exchange/hl_client.py` 新增方法(只增不改)

| 方法 | 用途 | HL 语义 |
|---|---|---|
| `place_limit_alo(symbol, is_buy, sz, px, cloid, reduce_only=false)` | entry 买 / TP 卖 | 已新增:`exchange.order(..., order_type={"limit": {"tif": "Alo"}}, cloid=Cloid)`;Alo=post-only,穿价返回 error(§5.4 gap 处理依赖此行为) |
| `place_trigger(..., cloid=None)` 复用 | SL | 已加可选 `cloid` 参数;仍是 trigger+isMarket+reduce_only=True,默认 None 不影响 base 调用方 |
| `cancel_by_cloid(symbol, cloid)` | 撤单 | 已新增;SDK 原生 `Exchange.cancel_by_cloid(name, Cloid)` |

**核定项①(CODEX,2026-07-05)**:`hyperliquid-python-sdk` 已确认:
`Exchange.order(..., cloid: Optional[Cloid])`、`Exchange.cancel_by_cloid(name, Cloid)`、
`Info.frontend_open_orders(address)`、`Info.query_order_by_cloid(user, Cloid)` 均存在。
`Cloid` 必须是 `0x` + 32 个 hex 字符(16 bytes),不能直接传 `hodlOV...` 字符串。
官方 SDK 只证明 `frontend_open_orders` 方法存在,未给稳定响应 schema 保证;实现按 **oid 主锚**,
cloid 作为下单/撤单/兜底查询 id,若 open_orders 行不含 cloid 则不得依赖它识别孤儿。

来源:
https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/hyperliquid/exchange.py
https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/hyperliquid/info.py
https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/hyperliquid/utils/types.py

**核定项②(CODEX,2026-07-05)**:HL 官方错误页列出 `badAloPxRejected` =
post-only 会立即成交时拒单;SDK 响应形态为 `statuses[0].error`,本仓 `_unwrap_order_response`
已按该字段抛 `HlOrderError`。gap 重挂判据写成「捕获 `HlOrderError`,若错误文本含
`Alo`/`post-only`/`immediate match`/`badAloPx` 则走降价排队」,不要绑定单一文案。

来源:https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/error-responses

## 5. `bot/overlay_leg.py` 编排语义(逐条镜像 OKX 版 + HL 差异)

真值源 = overlay 账户 `HyperliquidAccountMonitor`(perp BTC 净持仓 szi / open_orders /
order_status)+ 主账户 UBTC 只读。本地 JSON 只存元数据(锚点/entry/剩余/订单锚)。

### 5.1 每 tick 流程(与 OKX 版同构)

1. 读真值:overlay 账户 user_state(持仓 szi、accountValue、withdrawable)、
   frontend_open_orders、主账户 UBTC total;**任一读取失败 → 本 tick 不动,warn 后返回**(fail-closed);
2. `szi < 0` → 🚨 手动干预告警 + **冻结**(不下单不推状态,等人工);
3. 对账 fill(§5.2)→ 推进 leg + `realized_usd`(paper 口径,计划价入账);
4. FLAT:锚点高水位(`on_anchor_update`,用 overlay 账户可见的 BTC perp 标记价/last)→
   清扫残留 SL(镜像 `_cancel_stale_flat_algos`:撤不净则**暂停新 entry**)→ 维护 entry 单(§5.4);
5. LONG:维护 TP 阶梯 + SL(§5.5);
6. 落 `overlay_state.json` + append `overlay_nav.jsonl` + stdout 播报行。

### 5.2 fill 对账(持仓差推进,同 OKX)

- FLAT 且 szi>tol → entry 成交:接管为本回合仓位(entry_px=真实 entryPx),撤 entry 残单;
- LONG 且 szi > remaining+tol → entry 残单续成交(extra fill):按真实 entryPx 更新;
- LONG 且 szi < remaining−tol 且 szi>tol → TP 分批成交,`_tier_fill` 按档归因
  (计划 TP 价入账;**注释点名**审计已知失真:若低档 TP 缺单被跳档成交,归因偏低档价,仅诊断口径);
- 全平(szi≈0)→ SL vs TP 归因:查 `order_status(sl_oid)` 终态 —— `filled/triggered` → SL;
  `canceled/rejected` → TP/手动;**查询失败/无法识别 → 本拍不 reset,下拍重试**;
  **例外:`sl_oid` 无锚**(SL 挂单一直失败/崩溃丢锚)时等待不会收敛 → 按价位启发式归因
  (`last ≤ entry` → SL,否则 TP/手动,镜像 OKX 无锚兜底)并正常 reset,告警点名启发式归因
  (归因只影响 paper,但 reset 影响锚点,宁可慢一拍;与 base `_long_stop_filled` 的
  「默认对冲」哲学不同,overlay 全平后无风险敞口,等得起);
- 归因后 `on_reset(leg, 当前价)`,撤 TP 残单 + SL(前缀/锚双识别)。

### 5.3 订单锚与识别

首选 **oid 锚 + cloid 兜底**(镜像 OKX 的「锚 id + hodlOV 前缀」双保险,但 HL cloid
必须符合 SDK 类型):
cloid 为 `0x` + 32 hex 字符(16 bytes)。编码建议:
`0x484f444c4f56`("HODLOV" ASCII,6 bytes)+ slot(1 byte)+ timestamp/hash(9 bytes)。
不能直接传 `hodlOVe...` 字符串。

实现纪律:

- 本地 JSON 主锚存 `oid`(交易所数值 id),同时存 `cloid` 用于 `cancel_by_cloid`/`query_order_by_cloid`;
- `frontend_open_orders` 行若含 cloid,用 cloid 命名空间识别孤儿;若不含,退化为 **oid 锚 +
  (价位,size,方向,orderType,reduceOnly) 匹配**兜底;
- 「open_orders cloid 响应 schema 未被官方稳定文档承诺」写进灰度复盘清单,不得把 cloid 行字段当唯一识别路径。

### 5.4 entry 维护(FLAT)

- 目标价 `anchor×(1−drop)`;容差闸门同 OKX(px 0.1%、sz 1% 内不动,防高频抖动);
- 漂移 → **先挂新后撤旧**;撤旧失败 → 撤回新单保留旧锚(entry 无「必须在场」压力,与 SL 相反,
  维持 OKX 版保守顺序);多张 entry 孤儿 → 先清多余;
- **gap(行情已跌穿触发线)**:Alo 穿价会以 `badAloPxRejected`/post-only immediate-match 类错误拒单
  (核定项②)→ 降到 bid 下方一档挂队,仅真正挂新那一拍发一次 `entry_gap_reprice` 告警(不刷屏),
  灰度报告单独标记该路径成交偏差;
- sizing 见 §6;`< $10 min notional` → 跳过 + warn。

### 5.5 TP/SL 维护(LONG)

- TP:未完成档缺单即补(Alo 限价卖,reduce_only=True),价位固定不漂移;已完成档残单撤;
- SL:`place_trigger(..., tpsl="sl", reduce_only=True, cloid)`,**吸收 OKX 修复文档 F1/F2**——
  size 漂移重挂时「挂新即锚新,撤旧尽力而为;挂新失败保留旧锚」+ 每拍清扫非锚 SL 孤儿。
  **核定项③(CODEX,2026-07-05)**:官方错误页只确认存在 `reduceOnlyRejected` /
  `reduceOnlyCanceled` 等 reduce-only 拒绝/取消状态,未找到官方文字证明「超额 reduce-only trigger
  触发时自动 clamp 到当前仓位」。因此初版实现不得依赖 clamp:下单 size 每拍按 live szi 同步,
  漂移即 F1 重挂,F2 清扫;灰度前仍需小额实单核定超额触发到底是 clamp 还是 reject,结论再补代码注释。

### 5.6 小额优势(对照 OKX 审计发现 #3)

HL BTC size 粒度为 szDecimals(≈0.00001 BTC 级),灰度小额下 TP 阶梯 50/25/25 **不变形**
(OKX 100 USD/张在 3 张时退化为 1/0/2 的问题在 HL 消失);仅须尊重每单 $10 min notional:
任一 TP 档 notional < $10 时该档并入末档(实现于 sizing 切分处,逻辑进 `tp_leg_contracts`
的调用侧,**不改纯函数本体**)。

## 6. sizing 与注资规则

- `want_notional_usd = mult × 主账户UBTC总量 × entry_px`(镜像 §8.8「共用 BTC 余额」=主账户真实现货);
- **保证金上限钳制(HL 特有,OKX 共用抵押无此项)**:
  `cap = overlay账户可用USDC × leverage × 0.9`;`want > cap` → 按 cap 下单 + ⚠️ warn
  (灰度期靠注资保证不触 cap;触 cap 即偏离回测 sizing,进灰度复盘);
- leverage:config 键(建议初值 5,cross,开机 `update_leverage` 一次);
- **注资建议**:`USDC ≥ mult × 主账户UBTC市值 / leverage × 3`(3 倍缓冲:SL5% 每回合最多亏
  ~5%×notional+费,缓冲吸收连续止损与浮亏不触 cap);
- 利润回流:**阶段 1 不自动划转**——realized USDC 留在 overlay 账户滚入保证金(名义随之可增);
  阶段 2 再评估「定期划转主账户 → 随 base 事件 sweep 成 UBTC」,届时须同步 cashflow/TWR 登记设计。

## 7. 记账与遥测口径

- **paper 镜像**(诊断):`realized_usd` 按计划价入账(entry/TP=挂单价,SL=触发价×(1−sl_slip)),
  维度为 **USD**(HL 线性合约,与 OKX inverse 的 BTC 计价不同;展示折 BTC 用
  `realized_usd/last_price`,仅显示不落账);资金费不建模(自动反映在账户真值,
  与回测 COIN-M 代理的口径差列入灰度复盘);
- **硬真值**:`overlay_nav.jsonl` 的 accountValue 曲线 —— 灰度复盘以此为准,paper 只做过程归因;
- 播报:watcher stdout(actions/warnings,quiet-idle 只报有事之拍);
  `bot/daily_report.py` **新增 overlay 段**(只读 overlay 账户:state/锚点/持仓/挂单数/
  realized_usd/accountValue,+ 不变量:LONG 必有 SL 锚、FLAT 无残留单、szi≥0);
- dashboard 接入为阶段 2(独立小卡片),本次不做。

## 8. 配置与双闸

`configs/config.yaml` 新增(初值镜像 OKX 锁定参数):

```yaml
strategy:
  overlay:
    enable: false          # 默认关;灰度上线时置 true
    drop_trigger: 0.10
    mult: 1.0
    sl: 0.05
    tp_ladder: [1.0, 1.5, 2.0]
    tp_splits: [0.50, 0.25, 0.25]
    leverage: 5
    sl_slip: 0.0005
    env_path: configs/.env.overlay     # 独立账户凭据(新地址)
    state_path: data/overlay_state.json
    nav_store: data/overlay_nav.jsonl
```

双闸沿用本仓纪律:`enable=true` **且** `execution.execution_target=mainnet` **且**
watcher CLI `--execute` 三者齐备才发真单;否则 dry_run 只出 intent(镜像 OKX dry 分支:
锚点照推、intent 照报、零下单)。`max_order_btc` 灰度上限同样约束 overlay 每单 size(换算后)。

## 9. 冷启动 / 漏跑 / 灾备

- 冷启动:无 `overlay_state.json` → FLAT、锚=当前价;若 overlay 账户已有多头持仓,
  对账路径自动接管为本回合仓位(entry=真实 entryPx)——与 OKX 版一致,无需人工;
- 漏跑:watcher 挂掉期间锚点不推进(高水位偏低→触发线偏低→少入场,方向保守);恢复后
  对账路径自愈,无需特判;
- kill-switch:`enable=false` → watcher 跳过(与 OKX 同款「休眠不清场」);清场走手册:
  手动撤单+平仓+置 FLAT(runbook 附命令);
- 独占纪律:overlay 账户禁手动交易;`szi<0` 冻结保护(§5.1-2)。

## 10. OKX 版审计结论吸收对照

| 审计发现(OKX) | HL 版处理 |
|---|---|
| ① stale-size SL 触发可能被拒(long_short 无 reduceOnly) | HL reduceOnly 可用,但超额触发是否 clamp 官方未证实(核定项③);初版不依赖 clamp,仍实现 F1 挂新即锚新 + F2 孤儿清扫 |
| ② 锚点 tick 高水位 vs 回测 bar 口径漂移 | 同款漂移存在,写进灰度复盘清单(不改实现,两仓口径一致便于对照) |
| ③ 小额张数 TP 阶梯变形 | HL size 粒度天然解决;仅 $10 min notional 并档规则(§5.6) |
| ④ 全平归因启发式/手动平仓失真 | 用 order_status 终态归因(§5.2);失败不 reset 等下拍;手动平仓失真保留为注释点名 |
| ⑤ 日报无 overlay 不变量段 | HL 版 daily_report 首版即带 overlay 段(§7) |
| ⑥ bot 独占 instrument 假设 | 升级为独占**账户** + szi<0 冻结保护 |

## 11. 测试计划

镜像 OKX 版 23 项测试结构(fake exchange/monitor),覆盖:

- overlay_machine:与 btc-hodl 同套纯函数测试原样复制(公式对拍);
- 编排:dry intent 零下单 / entry 挂单与容差闸门 / gap 降价重挂只告警一次 / 撤旧失败回滚 /
  entry 部分成交接管+残单撤 / TP 分批归因 / SL 归因(order_status=filled|canceled|异常三态)/
  全平 reset + 残单清扫 / FLAT 残留 SL 暂停 entry / **F1 三分支锚定** / **F2 孤儿 SL 清扫** /
  szi<0 冻结 / margin cap 钳制 + warn / $10 并档 / 真值读取失败 fail-closed;
- watcher:disable 跳过 / 非 mainnet 跳过 / 独立 lock 互斥;
- daily_report:overlay 段渲染 + 不变量一正一反。

## 12. 提交拆分(CODEX 按序,每步可回滚)

实现状态(CODEX,2026-07-05):H1/H2/H3/H4 已落地;`pytest tests/` 全绿。

| # | 提交 | 内容 |
|---|---|---|
| H1 | `overlay: pure state machine (mirror btc-hodl)` | 已实现:`strategy/overlay_machine.py` 复制 + 测试 |
| H2 | `hl_client: ALO limit orders + trigger cloid (additive)` | 已实现:§4 新增方法 + 核定项①②结论入 docstring |
| H3 | `overlay: HL orchestration + fast watcher` | 已实现:`bot/overlay_leg.py` + `overlay_watcher.py` + state/nav 存储 + 测试 |
| H4 | `overlay: daily report section + cron wrapper + config` | 已实现:daily_report 增段 + scripts + config 模板(enable=false) |

## 13. 灰度上线 runbook(人工执行,不在本次代码范围)

1. 建新 HL 地址 → 写 `configs/.env.overlay` → 注资 USDC(§6 规则,按当时主账户 UBTC 市值计算);
2. `enable=true` + `execution_target` 保持 mainnet、**不带 --execute** 跑 `--once`:核对 dry intent
   (锚点/触发线/notional/cap);
3. 核定项③实单验证(最小 size):挂 reduce-only trigger 超额 → 记录 clamp/reject 真实行为,
   补代码注释后才允许放量;
4. 带 `--execute` 小额上线;接 songshu cron(每分钟 wrapper);
5. 复盘清单(跑一段后归档,归档前不上量不改参):maker 成交率、SL 实际滑点 vs §8.6-B、
   锚点 tick vs 回测 bar 口径差、gap 路径成交偏差、margin cap 是否触发、资金费实收 vs COIN-M 代理。

## 14. 验收清单(Claude,全绿才算过)

1. `pytest tests/` 全绿;base 全链路文件 diff 为零(§2 冻结区);
2. `strategy/overlay_machine.py` 与 btc-hodl 版 diff 仅 docstring;
3. `hl_client` 既有方法签名/行为零变化(base 回归测试为证);
4. 核定项①②有 SDK/官方文档出处并落注释;核定项③若无官方出处,必须有小额实单记录与代码注释,
   未完成前禁止放量;
5. dry_run 冒烟:`--once` 出 intent 零下单;fake 全链路场景(entry→TP1→SL / entry→TP 全走完)
   状态与锚点推进正确;
6. F1/F2 行为与 btc-hodl 修复文档语义一致(两仓对照走查)。
