"""One lock per project folder (core/projectlock.py): who waits for whom, and how long.
What it is for, files written while git merges, is in test_projectgit_race.py."""

import logging
import random
import threading
import time
from contextlib import contextmanager

import pytest

from ferrodac.core.projectlock import LockTimeout, project_lock


@pytest.fixture
def lock(tmp_path):
    return project_lock(str(tmp_path))


@contextmanager
def held_elsewhere(lock):
    """Another thread holds the lock (twice: it may take it again)."""
    ready, done = threading.Event(), threading.Event()

    def run():
        with lock.hold("a merge"), lock.hold("its last file"):
            ready.set()
            done.wait(20)
    t = threading.Thread(target=run)
    t.start()
    assert ready.wait(20)
    try:
        yield
    finally:
        done.set()
        t.join(20)
        assert not t.is_alive()


def _brief(lock):
    """(whether a small write of the GUI got the lock, the seconds it waited)"""
    t = time.monotonic()
    with lock.brief() as got:
        return got, time.monotonic() - t


def test_a_folder_has_one_lock_however_it_is_written(tmp_path, lock):
    assert project_lock(str(tmp_path / "." / "x" / "..")) is lock
    assert project_lock(str(tmp_path / "x")) is not lock
    try:
        (tmp_path / "link").symlink_to(tmp_path, target_is_directory=True)
    except OSError:                                  # Windows without the right to
        return
    assert project_lock(str(tmp_path / "link")) is lock


def test_a_worker_that_does_not_want_to_wait_hears_who_has_it(lock):
    with held_elsewhere(lock), pytest.raises(LockTimeout, match="its last file"):
        with lock.hold("a record", timeout=0.02):
            pass
    with lock.hold("a record", timeout=0):
        pass


def test_the_gui_waits_a_moment_and_no_longer(lock, caplog):
    assert _brief(lock)[0] and not caplog.records
    with held_elsewhere(lock):                       # should have been quick, and is not
        got, waited = _brief(lock)
        assert not got and lock.PATIENCE <= waited < 20 * lock.PATIENCE
        assert "held by: its last file" in caplog.records[-1].getMessage()
    assert _brief(lock)[0]


def test_an_error_inside_gives_it_back(lock):
    for take in (lambda: lock.hold("x"), lock.brief):
        with pytest.raises(ValueError), take():
            raise ValueError
    with held_elsewhere(lock):
        pass
    assert not lock.why


def test_never_two_inside_and_nobody_stuck(lock, caplog):
    caplog.set_level(logging.ERROR)
    inside, together = [], []

    @contextmanager
    def alone():
        inside.append(1)
        together.append(len(inside))
        try:
            yield
        finally:
            inside.pop()

    def work(seed):
        r = random.Random(seed)
        for _ in range(40):
            time.sleep(r.random() / 1000)
            try:
                if r.random() < 0.5:
                    with lock.brief() as got:
                        if got:
                            with alone():
                                pass
                    continue
                with lock.hold("w", r.choice([None, 0.01, 0.5])), alone():
                    time.sleep(r.random() / 1000)
            except LockTimeout:
                pass
    threads = [threading.Thread(target=work, args=(n,), daemon=True) for n in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not any(t.is_alive() for t in threads) and max(together) == 1
