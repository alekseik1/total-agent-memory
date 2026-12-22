import importlib.util
import os
import sys
from pathlib import Path


def test_prune_state_job_limits_expired_claims(tmp_path, monkeypatch, capsys):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("CLAUDE_TOTAL_MEMORY_SRC", str(root / "src"))
    monkeypatch.setenv("TAM_MEMORY_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("scheduler_daemon", root / "docker" / "scheduler_daemon.py")
    daemon = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, daemon)
    spec.loader.exec_module(daemon)

    jobs = {job.name: job for job in daemon.JOBS}
    prune = jobs["prune_state"]
    assert prune.next_fire is jobs["orphan_backfill"].next_fire
    assert daemon.PRUNE_STATE_LIMIT == 20_000
    monkeypatch.setattr(daemon, "PRUNE_STATE_LIMIT", 2)

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    old_claims = [state_dir / f"ambient-tooluse-old-{i}.claim" for i in range(3)]
    for claim in old_claims:
        claim.touch()
        os.utime(claim, (0, 0))
    fresh = state_dir / "ambient-tooluse-fresh.claim"
    fresh.touch()
    (state_dir / "ambient-fresh.json").touch()

    prune.fn()

    assert sum(claim.exists() for claim in old_claims) == 1
    assert fresh.exists()
    assert capsys.readouterr().out == "[scheduler] prune_state removed=2 remaining_claims=2\n"
