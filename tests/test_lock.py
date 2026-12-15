import os
import time

import pytest

from core.errors import RunLockedError
from core.lock import refresh_lock, run_lock


def test_second_run_is_refused_and_lock_is_released(tmp_path):
    path = tmp_path / "logs" / "run.lock"
    with run_lock(path):
        assert path.exists()
        with pytest.raises(RunLockedError, match="in progress"), run_lock(path):
            pass
        assert path.exists()  # the refused run didn't remove the holder's lock
    assert not path.exists()


def test_lock_released_when_the_run_fails(tmp_path):
    path = tmp_path / "run.lock"
    with pytest.raises(ValueError), run_lock(path):
        raise ValueError("boom")
    assert not path.exists()


def test_stale_lock_is_replaced(tmp_path):
    path = tmp_path / "run.lock"
    path.write_text("crashed run")
    old = time.time() - 4 * 3600
    os.utime(path, (old, old))
    with run_lock(path):
        assert "crashed run" not in path.read_text()


def test_refresh_keeps_a_long_run_lock_fresh(tmp_path):
    path = tmp_path / "run.lock"
    with run_lock(path):
        old = time.time() - 4 * 3600
        os.utime(path, (old, old))
        refresh_lock(path)
        with pytest.raises(RunLockedError), run_lock(path):  # a second run still sees it as held
            pass
