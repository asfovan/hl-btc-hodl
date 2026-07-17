from __future__ import annotations

import yaml

from bot.config import DEFAULT_CONFIG
from bot.overlay_leg import run_once
from bot.overlay_watcher import nonblocking_lock


def test_overlay_run_once_disabled_skips_without_runtime(tmp_path) -> None:
    cfg = {
        "execution": {"execution_target": "mainnet"},
        "strategy": {"overlay": {"enable": False}},
    }
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    out = run_once(str(path), execute=False)

    assert "overlay skipped" in out
    assert "overlay disabled" in out


def test_committed_production_overlay_skips_even_with_execute_gate() -> None:
    out = run_once(str(DEFAULT_CONFIG), execute=True)

    assert "overlay skipped" in out
    assert "overlay disabled" in out


def test_overlay_watcher_lock_is_exclusive(tmp_path) -> None:
    lock = str(tmp_path / "overlay.lock")
    with nonblocking_lock(lock) as first:
        assert first is True
        with nonblocking_lock(lock) as second:
            assert second is False


def test_wrapper_lock_is_distinct_from_inner_watcher_lock() -> None:
    # 回归:外层 cron 包装器与 Python 内层若共用同一 flock 文件/环境变量,
    # 包装器持锁期间内层每次轮询都拿不到锁(flock 按 open file description 判冲突),
    # watcher 在生产路径 100% 空转。两级锁必须是不同文件、不同环境变量。
    from pathlib import Path

    from bot.overlay_watcher import DEFAULT_OVERLAY_LOCK

    script = Path(__file__).resolve().parent.parent / "scripts" / "run_overlay_watcher.sh"
    code = "\n".join(line for line in script.read_text(encoding="utf-8").splitlines()
                     if not line.lstrip().startswith("#"))
    assert DEFAULT_OVERLAY_LOCK not in code          # 包装器不得用内层默认锁文件(注释不算)
    assert "OVERLAY_WATCHER_LOCK:-" not in code      # 包装器不得复用内层环境变量作自己的锁
    assert "OVERLAY_WRAPPER_LOCK" in code            # 包装器有自己独立的锁变量


def test_inner_lock_acquires_while_wrapper_holds_its_own_lock(tmp_path) -> None:
    # 模拟包装器持有自己的锁文件时,内层 nonblocking_lock(另一文件)应正常拿到。
    import fcntl
    import os

    wrapper_lock = str(tmp_path / "overlay_watcher.lock")   # 外层
    inner_lock = str(tmp_path / "overlay.lock")             # 内层
    fd = os.open(wrapper_lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with nonblocking_lock(inner_lock) as ok:
            assert ok is True
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_overlay_account_lock_is_the_main_engine_lock() -> None:
    from bot.overlay_watcher import DEFAULT_ACCOUNT_LOCK

    assert DEFAULT_ACCOUNT_LOCK == "/tmp/hl-btc-hodl_state_engine.lock"


def test_shared_account_lock_blocks_overlay_poll(tmp_path) -> None:
    shared = str(tmp_path / "state_engine.lock")
    with nonblocking_lock(shared) as main_locked:
        assert main_locked is True
        with nonblocking_lock(shared) as overlay_locked:
            assert overlay_locked is False
