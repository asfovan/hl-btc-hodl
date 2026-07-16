from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class MainEngineHeartbeat:
    successful_at_ms: int
    fsm_state: str
    bar_open_ms: int
    new_risk_allowed: bool
    account_mode: str = ""

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "MainEngineHeartbeat":
        if not isinstance(raw, dict):
            raise ValueError("main heartbeat root must be an object")
        successful_at_ms = int(raw.get("successful_at_ms") or 0)
        if successful_at_ms <= 0:
            raise ValueError("main heartbeat successful_at_ms must be positive")
        fsm_state = str(raw.get("fsm_state") or "")
        if fsm_state not in {"NAKED_LONG", "HEDGED"}:
            raise ValueError(f"invalid main heartbeat fsm_state={fsm_state!r}")
        if not isinstance(raw.get("new_risk_allowed"), bool):
            raise ValueError("main heartbeat new_risk_allowed must be boolean")
        return cls(
            successful_at_ms=successful_at_ms,
            fsm_state=fsm_state,
            bar_open_ms=int(raw.get("bar_open_ms") or 0),
            new_risk_allowed=bool(raw["new_risk_allowed"]),
            account_mode=str(raw.get("account_mode") or ""),
        )


class MainEngineHeartbeatStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> MainEngineHeartbeat:
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return MainEngineHeartbeat.from_raw(raw)

    def save(self, heartbeat: MainEngineHeartbeat) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(asdict(heartbeat), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)
