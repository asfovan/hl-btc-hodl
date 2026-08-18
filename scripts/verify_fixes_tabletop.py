#!/usr/bin/env python3
"""C-01～C-06 修复的桌面推演验收（离线、零网络、零下单）。

为什么需要它：这批修复里有一半只在 `live=True` 的分支上生效，而 report-only /
`execution_target=none` 的 tick 根本不会走到那些分支；C-01 更是只有「盘中 naked_stop
真的打掉 LONG」时才触发，等不来。所以先在这里用注入的假账户把这些路径逼出来，
看清它**会下什么单**，再上真仓验收剩下的部分。

用法：
    .venv/bin/python -m scripts.verify_fixes_tabletop

全部通过时退出码 0；任何一项不符合预期即非零退出并打印原因。
"""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

import bot.state_engine as se  # noqa: E402
from bot.config import validate_config  # noqa: E402
from bot.execution_plan import VARIANT_UNHEDGE_2X, complete_split_hedge  # noqa: E402
from bot.hl_order_router import route_intents  # noqa: E402
from exchange.hl_account import AccountSnapshot  # noqa: E402
from strategy.models import NAKED_LONG, StrategyParams, StrategyState  # noqa: E402

CONFIG = ROOT / "configs" / "config.yaml"
PARAMS = StrategyParams(tp_pct=4.0, sl_pct=3.0, naked_stop_pct=5.0)

failures: list[str] = []
def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'✅' if ok else '❌'} {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        failures.append(name)


# --------------------------------------------------------------------------
def c01_split_rebuys_spot() -> None:
    """C-01：split 补空必须先按真实可用 USDC 买回 UBTC，再开 SHORT。"""
    print("\n[C-01] split 补空路径的下单序列")
    event = complete_split_hedge(
        StrategyState(state=NAKED_LONG, naked_entry=100.0),
        long_stop_qty=1.0,
        spot_btc=1.0,
        trigger_px=95.0,
    )
    legs = [(i.leg, i.side) for i in event.intents]
    for leg, side in legs:
        print(f"      → {leg} {side}")
    check("现货买回意图存在", ("spot", "buy") in legs)
    if ("spot", "buy") in legs and ("perp_short", "sell") in legs:
        check(
            "买回排在开 SHORT 之前",
            legs.index(("spot", "buy")) < legs.index(("perp_short", "sell")),
            "否则 SHORT 会按买回前的旧现货定量",
        )
    routes = route_intents(event.intents, perp_symbol="BTC", spot_symbol="UBTC/USDC")
    check("路由后仍保留三条腿", len(routes) == 3, f"routes={[r.intent.leg for r in routes]}")


# --------------------------------------------------------------------------
class _Account:
    def __init__(self, snap: AccountSnapshot) -> None:
        self.snap = snap
        self.reads = 0

    def snapshot(self, **_kw) -> AccountSnapshot:
        self.reads += 1
        return self.snap


def c03_protection_requires_exchange_truth() -> None:
    """C-03：保护单必须回读交易所真值；缺单/重单一律 fail-closed。"""
    print("\n[C-03] LONG 保护单真值校验")
    cfg = {"execution": {"perp_symbol": "BTC"}}
    intent = se.OrderIntent(
        "perp_long_stop", "sell", qty_btc=1.0, reduce_only=True, trigger_px=95.0,
    )
    stop = {"oid": 7, "trigger_px": 95.0, "sz": 1.0}

    acct = _Account(AccountSnapshot(long_stops=(stop,)))
    got = se._verify_long_stop_truth(acct, cfg, intent)
    check("唯一且匹配 → 返回该单", got is not None and int(got["oid"]) == 7)

    for name, stops in (
        ("盘口无保护单 → 报错", ()),
        ("盘口两张单 → 报错", (stop, {"oid": 8, "trigger_px": 95.0, "sz": 1.0})),
        ("触发价漂移 → 报错", ({"oid": 9, "trigger_px": 80.0, "sz": 1.0},)),
        ("数量不符 → 报错", ({"oid": 9, "trigger_px": 95.0, "sz": 0.5},)),
    ):
        try:
            se._verify_long_stop_truth(_Account(AccountSnapshot(long_stops=stops)), cfg, intent)
            check(name, False, "预期抛 long_stop_protection_failed，实际通过了")
        except RuntimeError as exc:
            check(name, "long_stop_protection_failed" in str(exc), str(exc)[:70])

    try:
        se._verify_long_stop_truth(_Account(AccountSnapshot(long_stops=(stop,))), cfg, None)
        check("离开 NAKED_LONG 后仍有残单 → 报错", False, "预期抛错")
    except RuntimeError as exc:
        check("离开 NAKED_LONG 后仍有残单 → 报错", "expected_zero" in str(exc))


# --------------------------------------------------------------------------
def c04_spot_buy_uses_stricter_available() -> None:
    """C-04：Unified 下取 free 与 maintenance 后可用额的较小值。"""
    print("\n[C-04] 现货买回可用额口径")
    cfg = {"risk": {"usdc_reserve_ratio": 0.0}}
    price = 100.0
    lax = AccountSnapshot(
        account_mode="unified", spot_btc=0.0, equity_usd=0.0,
        spot_usdc_free=1000.0, spot_usdc_available_after_maintenance=200.0,
    )
    qty = se._reserved_spot_buy_qty(lax, cfg, price)
    check("取较小值(200)而非账面 free(1000)", abs(qty - 200.0 * 0.999 / price) < 1e-9,
          f"qty={qty:.6f} BTC")

    zero = replace(lax, spot_usdc_available_after_maintenance=0.0)
    check("maintenance 后可用额为 0 → 不买", se._reserved_spot_buy_qty(zero, cfg, price) == 0.0)

    non_unified = replace(lax, account_mode="")
    check("非 unified 不套用该收紧（保持原口径）",
          se._reserved_spot_buy_qty(non_unified, cfg, price) > 900.0 / price)


# --------------------------------------------------------------------------
class _FlakyClient:
    def __init__(self, fail_oid: int) -> None:
        self.fail_oid = fail_oid
        self.calls: list[int] = []

    def cancel(self, symbol: str, oid: int) -> None:
        self.calls.append(int(oid))
        if int(oid) == self.fail_oid:
            raise RuntimeError("exchange rejected cancel")


def c06_cancel_is_audited_and_survives_failure() -> None:
    """C-06：撤单要进审计流水，单次失败不得掀翻整拍。"""
    print("\n[C-06] 保护单清理分支的审计与容错")
    state = se.BotState(strategy=StrategyState(state=NAKED_LONG, naked_entry=0.0))
    snap = AccountSnapshot(
        spot_btc=1.0, perp_long_qty=0.0,
        long_stops=({"oid": 1001, "trigger_px": 95.0, "sz": 1.0},
                    {"oid": 1002, "trigger_px": 95.0, "sz": 1.0}),
    )
    cfg = {"execution": {"perp_symbol": "BTC"}, "strategy": {"variant": VARIANT_UNHEDGE_2X}}
    client = _FlakyClient(fail_oid=1002)
    audit = se._maintain_long_stop(
        state, snap, cfg, client, PARAMS, live=True, price=100.0, account=None,
    )
    check("两张单都尝试撤销", client.calls == [1001, 1002], f"calls={client.calls}")
    check("撤单进审计流水", len(audit) == 2, f"audit={len(audit)} 条")
    check("失败被记录而非抛出", any("error" in row for row in audit))
    check("本地锚点已清空", state.long_stop_oid is None)


# --------------------------------------------------------------------------
def c02_production_lock_accepts_committed_config() -> None:
    """C-02：把 committed 配置切到 mainnet 后，production lock 必须放行。

    这是唯一能在离线证明「暂停解除后不会被自己的配置拦下」的检查。
    只在内存里改 target，不落盘。
    """
    print("\n[C-02] committed 配置对 production lock 的合规性")
    data = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    check("committed 执行闸仍为 none（未被本脚本改动）",
          str(data["execution"]["execution_target"]) == "none")
    data["execution"]["execution_target"] = "mainnet"
    try:
        validated = validate_config(data)
        check("切到 mainnet 后 production lock 放行", True,
              f"variant={validated['strategy']['variant']}")
        check("锁定值 = unhedge_2x", validated["strategy"]["variant"] == VARIANT_UNHEDGE_2X)
        check("ETH Overlay 仍锁死关闭",
              validated["strategy"]["overlay"]["enable"] is False)
    except ValueError as exc:
        check("切到 mainnet 后 production lock 放行", False, str(exc))


def main() -> int:
    print("=" * 72)
    print("C-01～C-06 桌面推演验收（离线、零网络、零下单）")
    print("=" * 72)
    c01_split_rebuys_spot()
    c03_protection_requires_exchange_truth()
    c04_spot_buy_uses_stricter_available()
    c06_cancel_is_audited_and_survives_failure()
    c02_production_lock_accepts_committed_config()
    print("\n" + "=" * 72)
    if failures:
        print(f"❌ 未通过 {len(failures)} 项：{', '.join(failures)}")
        return 1
    print("✅ 全部通过。注意：C-05（日报对真实挂单的核对）无法离线验收，")
    print("   必须在 VPS 上对真账户跑只读日报，见策略档 §8.2。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
