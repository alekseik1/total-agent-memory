import os
import sys
from unittest.mock import Mock

import pytest

from src.tools import run_reflection
from tam_daemon.registry import FileLock


@pytest.mark.parametrize("held", [False, True])
def test_reflection_checks_os_lock(tmp_path, monkeypatch, held):
    lock_path = tmp_path / ".reflect.lock"
    lock_path.write_text("" if held else str(os.getpid()), encoding="utf-8")
    (tmp_path / "memory.db").touch()
    (tmp_path / ".reflect-pending").touch()
    monkeypatch.setattr(run_reflection, "_resolve_memory_dir", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["run_reflection.py", "--debounce=1"])

    class EnteredRunner(Exception):
        pass

    monkeypatch.setattr(run_reflection, "_debounce", Mock(side_effect=EnteredRunner))
    with FileLock(lock_path) as holder:
        if held:
            assert holder.try_acquire()
            assert run_reflection.main() == 0
        else:
            with pytest.raises(EnteredRunner):
                run_reflection.main()
            assert holder.try_acquire()
