"""One ferroDAC per data folder: the lock (ferrodac/core/folderlock.py, DESIGN §17.1).

With real processes, because the point is what the operating system does when one ends.
No Qt, and nothing here is POSIX only unless it says so: the Windows job runs this file.
What main() makes of the lock is in test_one_start.py.
"""

import errno
import gc
import os
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from ferrodac.core import folderlock
from ferrodac.core.folderlock import FILE_NAME, Holder, InUse, take, wait_and_take

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# takes the lock, starts a child that outlives it, says so, waits to be killed. (Its own
# pid: a virtual environment's python.exe on Windows is a launcher with another one.)
_HOLDER = textwrap.dedent("""
    import os, subprocess, sys, time
    from ferrodac.core.folderlock import take
    lock = take(sys.argv[1])
    # close_fds=False: as Qt starts its helpers, which get every inheritable handle
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                             close_fds=False, stdout=subprocess.DEVNULL)
    print(os.getpid(), child.pid, lock.problem or "locked", flush=True)
    time.sleep(120)
""")


@pytest.fixture
def holder(tmp_path):
    """Another process that has the lock on tmp_path: (its pid, kill it, its child's pid)."""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        p for p in (_ROOT, os.environ.get("PYTHONPATH")) if p)}
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER, str(tmp_path)], env=env,
                            stdout=subprocess.PIPE, text=True)
    pid = child = 0

    def kill():
        _kill(pid)
        proc.wait(30)
    try:
        said = proc.stdout.readline().split(maxsplit=2)
        pid, child = int(said[0]), int(said[1])
        assert said[2].strip() == "locked"
        yield pid, kill, child
    finally:
        for p in filter(None, (pid, child)):
            _kill(p)
        proc.kill()
        proc.wait(30)
        proc.stdout.close()


def _kill(pid: int) -> None:
    import signal
    try:
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))   # (Windows: TERM ends it)
    except OSError:
        pass


def _in_use(folder) -> Holder:
    with pytest.raises(InUse) as raised:
        take(str(folder))
    return raised.value.holder


def test_a_second_process_is_told_who_has_the_folder(tmp_path, holder):
    from ferrodac import __version__
    pid, _kill_it, _child = holder
    who = _in_use(tmp_path)
    assert who.pid == pid
    assert who.version == __version__
    assert who.here and who.pc
    assert not who.closing
    started = time.mktime(time.strptime(who.started, "%Y-%m-%d %H:%M:%S"))
    assert abs(time.time() - started) < 120


def test_a_killed_process_leaves_no_lock_and_neither_does_its_child(tmp_path, holder):
    """The file is still there and still names the dead process: neither may matter."""
    _pid, kill, child = holder
    _in_use(tmp_path)
    kill()
    lock = wait_and_take(str(tmp_path))
    try:
        assert not lock.problem and lock.waited_s < 1
        if sys.platform != "win32":                # (there, signal 0 is Ctrl+C)
            os.kill(child, 0)                      # the child lives on
        assert _in_use(tmp_path).pid == os.getpid()                # ours now, and it says so
    finally:
        lock.release()


def test_the_lock_lasts_until_it_is_released(tmp_path):
    """…not until the object goes: main() returns before its threads have ended."""
    lock = take(str(tmp_path))
    fd = lock._fd
    del lock
    gc.collect()
    _in_use(tmp_path)
    os.close(fd)
    again = take(str(tmp_path))
    assert not again.problem
    again.release()
    take(str(tmp_path)).release()


def test_two_data_folders_do_not_meet(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    a, b = take(str(tmp_path / "a")), take(str(tmp_path / "b"))
    assert not a.problem and not b.problem
    a.release()
    b.release()


@pytest.mark.parametrize("text", [
    b"", b"\xff\xfe\x00", b"[1]", b"null", b"{", b"[" * 4000,
    b'{"pc": ["x"], "pid": "7", "version": null, "started": 5, "closing": "yes"}',
], ids=["empty", "binary", "list", "null", "cut", "deep", "wrong-types"])
def test_odd_text_in_the_file_does_not_matter(tmp_path, text):
    (tmp_path / FILE_NAME).write_bytes(text)       # left by whoever: no lock
    lock = take(str(tmp_path))
    try:
        assert not lock.problem
        assert _in_use(tmp_path).pid == os.getpid()
        (tmp_path / FILE_NAME).write_bytes(text)   # …and while it is locked
        assert _in_use(tmp_path) == Holder()
    finally:
        lock.release()


def test_names_from_the_file_are_cut_to_a_line(tmp_path):
    lock = take(str(tmp_path))
    try:
        (tmp_path / FILE_NAME).write_text('{"pc": "lab\\n\\u0007' + "x" * 500 + '"}')
        who = _in_use(tmp_path)
        assert who.pc == "lab" + "x" * 77
        assert not who.here
    finally:
        lock.release()


def test_the_text_can_be_read_while_it_is_locked(tmp_path):
    """A backup, OneDrive or a virus scanner reads the file like any other; on Windows a
    locked range cannot be read, so it must not cover the text."""
    lock = take(str(tmp_path))
    try:
        text = (tmp_path / FILE_NAME).read_text()
        assert f'"pid": {os.getpid()}' in text
    finally:
        lock.release()


def test_a_folder_that_cannot_be_locked_is_used_unlocked(tmp_path, monkeypatch):
    missing = tmp_path / "missing"
    assert take(str(missing)).problem
    assert not missing.exists()                    # (its caller's business)

    (tmp_path / "odd" / FILE_NAME).mkdir(parents=True)
    lock = take(str(tmp_path / "odd"))
    assert lock.problem
    lock.say_closing()                             # all of it harmless without a lock
    lock.release()

    def no_locks(_fd):
        raise OSError(errno.ENOLCK, "No locks available")
    monkeypatch.setattr(folderlock, "_try_lock", no_locks)
    lock = wait_and_take(str(tmp_path))
    assert "No locks available" in lock.problem
    assert lock.waited_s < 1


def test_a_file_of_another_account_is_locked_all_the_same(tmp_path, monkeypatch):
    """ferroDAC ran here once as root, say: every start after that by the usual user went
    without the lock, for good."""
    path = tmp_path / FILE_NAME
    path.write_text('{"pc": "' + folderlock._pc_name() + '", "pid": 7, "closing": true}')
    path.chmod(0o444)
    if os.access(path, os.W_OK):                   # root may write it all the same
        real = os.open

        def refuse(name, flags, *args, **kw):
            if flags & os.O_RDWR:
                raise PermissionError(errno.EACCES, "Permission denied", name)
            return real(name, flags, *args, **kw)
        monkeypatch.setattr(os, "open", refuse)
    before = path.read_bytes()
    lock = take(str(tmp_path))
    try:
        assert not lock.problem
        lock.say_closing()                         # nobody can write it: harmless
        assert path.read_bytes() == before
        assert _in_use(tmp_path) == Holder()       # not what the old text says
    finally:
        lock.release()
        path.chmod(0o666)


@pytest.mark.skipif(sys.platform == "win32", reason="flock()'s errors")
def test_eacces_means_somebody_has_it_only_on_a_windows_share(tmp_path, monkeypatch):
    """Linux on an SMB share reports a lock held elsewhere as EACCES, and then the file
    cannot be read; a system that forbids locking says EACCES too, and must not keep
    the user out."""
    import fcntl

    def eacces(*_a):
        raise PermissionError(errno.EACCES, "Permission denied")
    monkeypatch.setattr(fcntl, "flock", eacces)
    assert "Permission denied" in take(str(tmp_path)).problem
    monkeypatch.setattr(os, "pread", eacces)
    _in_use(tmp_path)


def test_waiting_is_short_for_a_running_one(tmp_path, monkeypatch):
    monkeypatch.setattr(folderlock, "WAIT_S", 0.4)
    lock = take(str(tmp_path))
    try:
        t0 = time.monotonic()
        with pytest.raises(InUse):
            wait_and_take(str(tmp_path))
        assert 0.4 <= time.monotonic() - t0 < 5
    finally:
        lock.release()


def test_waiting_is_longer_for_one_that_says_it_is_closing(tmp_path, monkeypatch):
    monkeypatch.setattr(folderlock, "WAIT_S", 0.0)
    first = take(str(tmp_path))
    first.say_closing()
    assert _in_use(tmp_path).closing
    timer = threading.Timer(0.8, first.release)
    timer.start()
    second = wait_and_take(str(tmp_path))
    timer.join()
    try:
        assert not second.problem and second.waited_s >= 0.5
        assert not _in_use(tmp_path).closing       # the new holder's own text
    finally:
        second.release()

    monkeypatch.setattr(folderlock, "CLOSING_WAIT_S", 0.3)
    stuck = take(str(tmp_path))
    stuck.say_closing()
    try:
        with pytest.raises(InUse) as raised:       # not for ever, either
            wait_and_take(str(tmp_path))
        assert raised.value.holder.closing
    finally:
        stuck.release()


def test_the_lock_needs_no_qt():
    """`--migrate --dry-run` takes it in a start without a window."""
    env = {**os.environ, "PYTHONPATH": _ROOT}
    script = ("import sys, ferrodac.core.folderlock\n"
              "print([m for m in sys.modules if m.split('.')[0] in "
              "('qtpy', 'PySide6', 'PyQt6', 'zarr', 'numpy')])")
    r = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True,
                       text=True, timeout=60)
    assert r.stdout.strip() == "[]", r.stdout + r.stderr
