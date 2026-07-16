from __future__ import annotations

import json

import pytest

from bot.main_heartbeat import MainEngineHeartbeat, MainEngineHeartbeatStore


def test_main_heartbeat_round_trip(tmp_path) -> None:
    store = MainEngineHeartbeatStore(tmp_path / "main_heartbeat.json")
    heartbeat = MainEngineHeartbeat(
        successful_at_ms=123456,
        fsm_state="NAKED_LONG",
        bar_open_ms=120000,
        new_risk_allowed=True,
        account_mode="unified",
    )
    store.save(heartbeat)
    assert store.load() == heartbeat


def test_main_heartbeat_rejects_invalid_payload(tmp_path) -> None:
    path = tmp_path / "main_heartbeat.json"
    path.write_text(json.dumps({"successful_at_ms": 1, "fsm_state": "UNKNOWN", "new_risk_allowed": True}))
    with pytest.raises(ValueError, match="fsm_state"):
        MainEngineHeartbeatStore(path).load()
