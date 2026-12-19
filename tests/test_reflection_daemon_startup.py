import importlib.util
from pathlib import Path

import pytest

DAEMON_PATH = Path(__file__).resolve().parents[1] / "docker" / "reflection_daemon.py"
spec = importlib.util.spec_from_file_location("reflection_daemon", DAEMON_PATH)
reflection_daemon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reflection_daemon)


@pytest.mark.parametrize("delay", [600, 0, 7200])
def test_startup_schedule(monkeypatch, delay):
    interval = 3600
    full_interval = 21600
    now = 1_700_000_000.0
    monkeypatch.setattr(reflection_daemon, "INTERVAL_SEC", interval)
    monkeypatch.setattr(reflection_daemon, "FULL_INTERVAL_SEC", full_interval)
    monkeypatch.setattr(reflection_daemon, "STARTUP_DELAY_SEC", delay, raising=False)

    last_run_at, last_full_run_at = reflection_daemon._startup_schedule(now)

    due_at = now + delay
    just_before = due_at - 0.25
    assert just_before - last_run_at < interval
    assert due_at - last_run_at == interval
    assert just_before - last_full_run_at < full_interval
    assert due_at - last_full_run_at == full_interval
