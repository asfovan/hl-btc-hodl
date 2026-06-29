# hl-usdc-hodl Bootstrap

生成时间：2026-06-29 19:29 CST

## 目标

新建 `hl-usdc-hodl` 仓库，用来承接“USDC 账户版 btc-hodl unhedge_2x”方向。

它不是 `hl-btc-lever` 的 V-D 小改，而是新的状态机：

| 状态 | 资产结构 | 净敞口 |
| --- | --- | ---: |
| `NAKED_2X` | spot BTC + fixed-size 1x perp long overlay | 约 2x long |
| `HEDGED` | spot BTC + full-size perp short hedge | 约 0x |

## 与 V-D 的区别

| 项 | `hl-btc-lever V-D` | `hl-usdc-hodl` |
| --- | --- | --- |
| 防御态 | `FLAT`: 全 USDC | `HEDGED`: spot BTC 不卖 + perp short |
| 进攻态 | 恒定 2x perp long | spot BTC + 固定数量 1x perp long |
| 再平衡 | 1h rebalance 到 2x equity | 不做恒定杠杆再平衡 |
| 收益目标 | U NAV 倍数 | BTC 库存增长，同时用 USDC NAV 监控风险 |
| 主要收益链 | 牛市 2x + FLAT 回补 | 空单收割买 BTC + 现货底仓 + 多腿 |

## 当前边界

- 已有最小 repo 骨架、纯状态机、状态持久化、report-only engine 和测试。
- 还没有交易所实盘执行层。
- 下一步必须先在 `binance-backtest` 新增对齐回测，再决定是否移植执行层。

## 注意

当前工作区没有 `/home/asfos/projects/hl-btc-hodl` 目录；邻仓中存在的是 `/home/asfos/projects/btc-hodl` 和 `/home/asfos/projects/hl-btc-lever`。本次按用户指定创建 `/home/asfos/projects/hl-usdc-hodl`。

