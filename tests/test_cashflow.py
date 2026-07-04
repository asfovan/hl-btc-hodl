from __future__ import annotations

import json

import pytest

from bot.cashflow import read_cashflows, sync_spot_cashflows


class FakeInfo:
    name_to_coin = {"UBTC/USDC": "@142"}


class FakeAccount:
    def __init__(self, fills):
        self.fills = fills

    def user_fills(self, *, start_time: int, end_time: int):
        return [
            f for f in self.fills
            if start_time <= int(f.get("time", 0)) <= end_time
        ]


def test_sync_spot_cashflows_records_manual_spot_fills_and_excludes_bot_oids(tmp_path) -> None:
    nav = tmp_path / "nav_snapshots.jsonl"
    nav.write_text(
        json.dumps({"ts": 2000, "nav": 1000.0, "spot_btc": 1.05}) + "\n",
        encoding="utf-8",
    )
    cashflows = tmp_path / "cashflows.jsonl"
    fills = [
        {
            "time": 1500,
            "coin": "@142",
            "side": "B",
            "oid": 11,
            "hash": "h1",
            "px": "100",
            "sz": "0.1000",
            "fee": "0.0001",
            "feeToken": "@142",
        },
        {
            "time": 1600,
            "coin": "UBTC",
            "side": "A",
            "oid": 12,
            "hash": "h2",
            "px": "110",
            "sz": "0.0500",
            "fee": "0.01",
            "feeToken": "USDC",
        },
        {
            "time": 1650,
            "coin": "UBTC",
            "side": "B",
            "oid": 15,
            "hash": "rebate",
            "px": "100",
            "sz": "0.1000",
            "fee": "-0.0002",
            "feeToken": "UBTC",
        },
        {"time": 1700, "coin": "@142", "side": "B", "oid": 13, "hash": "bot", "px": "100", "sz": "0.2"},
        {"time": 1800, "coin": "BTC", "dir": "Open Long", "oid": 99, "px": "100", "sz": "1.0"},
    ]

    inserted = sync_spot_cashflows(
        account=FakeAccount(fills),
        info=FakeInfo(),
        cashflow_path=cashflows,
        nav_path=nav,
        now_ms=3000,
        ignored_oids=[13],
    )

    assert len(inserted) == 3
    rows = read_cashflows(cashflows)
    assert [r["kind"] for r in rows] == ["deposit", "withdraw", "deposit"]
    assert rows[0]["ts"] == 2000
    assert rows[0]["amount_btc"] == pytest.approx(0.0999)
    assert rows[0]["source"]["fee"] == "0.0001"
    assert rows[0]["source"]["fee_asset"] == "@142"
    assert rows[1]["amount_btc"] == pytest.approx(-0.05)
    assert rows[2]["amount_btc"] == pytest.approx(0.1002)

    again = sync_spot_cashflows(
        account=FakeAccount(fills),
        info=FakeInfo(),
        cashflow_path=cashflows,
        nav_path=nav,
        now_ms=3000,
        ignored_oids=[13],
    )

    assert again == []
    assert len(read_cashflows(cashflows)) == 3


def test_sync_spot_cashflows_waits_for_nav_point_after_fill(tmp_path) -> None:
    nav = tmp_path / "nav_snapshots.jsonl"
    nav.write_text(
        json.dumps({"ts": 1000, "nav": 1000.0, "spot_btc": 1.0}) + "\n",
        encoding="utf-8",
    )
    cashflows = tmp_path / "cashflows.jsonl"
    fills = [{"time": 1500, "coin": "UBTC", "side": "B", "oid": 1, "px": "100", "sz": "0.1"}]

    inserted = sync_spot_cashflows(
        account=FakeAccount(fills),
        info=FakeInfo(),
        cashflow_path=cashflows,
        nav_path=nav,
        now_ms=2000,
    )

    assert inserted == []
    assert read_cashflows(cashflows) == []
