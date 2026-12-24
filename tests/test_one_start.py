"""A second ferroDAC on the same data folder (DESIGN §17.1): it says so and touches
nothing, and nobody is ever locked out.

The real main() in processes of their own, as in test_clean_exit.py: what is under test
is what one process leaves for the next. The lock by itself: test_folderlock.py.
"""

import json
import os
import queue
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest

pytest.importorskip("qtpy")

pytestmark = [
    pytest.mark.ui,
    pytest.mark.skipif(sys.platform == "win32", reason="stops and kills with signals"),
]

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# main() as the user starts it, plus: it reports on stdout ("RUNNING", "MESSAGE {…}"), and
# does what it reads on stdin ("press Close", "close", …) from inside its event loop.
_APP = textwrap.dedent("""
    import json, os, queue, subprocess, sys, threading
    from qtpy.QtCore import QProcess, QTimer
    from qtpy.QtWidgets import QApplication, QMessageBox
    from ferrodac.core import folderlock
    from ferrodac.ui.app import MainWindow, main

    def say(*what):
        print(*what, flush=True)

    todo = queue.Queue()
    threading.Thread(target=lambda: [todo.put(ln.strip()) for ln in sys.stdin],
                     daemon=True).start()

    def obey():
        try:
            what = todo.get_nowait()
        except queue.Empty:
            return
        box = QApplication.activeModalWidget()
        if what.startswith("press "):
            next(b for b in box.buttons() if b.text() == what[6:]).click()
        elif what == "close":
            if box is not None:                  # (the store's "disabled" message)
                box.close()
            for w in QApplication.topLevelWidgets():
                if isinstance(w, MainWindow):
                    w.close()
        elif what.startswith("sync with "):      # as a project's sync does it
            def sync(repo):
                repo.set_remote(what[10:], allow_local=False)
                say("SYNCING")
                return repo.sync()
            win = next(w for w in QApplication.topLevelWidgets()
                       if isinstance(w, MainWindow))
            win._git_ops.run(win._project_mgr.active.path, sync, title="Syncing")
        elif what == "start children":
            sleep = [sys.executable, "-c", "import time; time.sleep(120)"]
            _ok, qt_child = QProcess.startDetached(sleep[0], sleep[1:])
            child = subprocess.Popen(sleep, close_fds=False, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
            say("CHILDREN", json.dumps([qt_child, child.pid]))

    def obeying(real, before):
        def exec_(*args):
            before(*args)
            timer = QTimer()
            timer.timeout.connect(obey)
            timer.start(20)
            return real(*args)
        return exec_

    def show(box):
        say("MESSAGE", json.dumps({"text": box.text(), "info": box.informativeText(),
                                   "details": box.detailedText(),
                                   "buttons": [b.text() for b in box.buttons()]}))

    QMessageBox.exec = obeying(QMessageBox.exec, show)
    QApplication.exec = staticmethod(obeying(QApplication.exec, lambda: say("RUNNING")))

    option = sys.argv[1] if len(sys.argv) > 1 else ""
    if option == "slow to close":                 # the last flush, until told
        real_flush = MainWindow._save_samples
        def flush(self, *a, **k):
            say("CLOSING")
            while todo.get() != "finish closing":
                pass
            return real_flush(self, *a, **k)
        MainWindow._save_samples = flush
    if option == "no locks here":                 # a network folder without them
        def none(_fd):
            raise OSError(37, "No locks available")
        folderlock._try_lock = none
    real_take = folderlock.wait_and_take
    def wait_and_take(folder):
        say("WAITING")
        return real_take(folder)
    folderlock.wait_and_take = wait_and_take

    rc = main(["ferrodac"])
    say("ENDED", rc)
    sys.exit(rc)
""")


class _App:
    def __init__(self, base, option=""):
        env = {**os.environ, "QT_QPA_PLATFORM": "offscreen",
               "HOME": str(base / "home"), "USERPROFILE": str(base / "home"),
               "XDG_CONFIG_HOME": str(base / "home" / "config"),
               "XDG_DATA_HOME": str(base / "home" / "data"),
               "XDG_STATE_HOME": str(base / "home" / "state"),
               "XDG_CACHE_HOME": str(base / "cache"),
               "FERRODAC_CONTROL_PORT": "0",      # never contend for the default port
               "PYTHONPATH": os.pathsep.join(p for p in (
                   _ROOT, os.path.join(_ROOT, "server", "gen"),
                   os.environ.get("PYTHONPATH")) if p)}
        self._err = open(base / f"stderr-{time.monotonic_ns()}", "w+", encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, "-c", _APP, option], env=env,
                                     cwd=str(base), stdin=subprocess.PIPE, text=True,
                                     stdout=subprocess.PIPE, stderr=self._err)
        self.said = []                            # everything so far, for a failure
        self._lines = queue.Queue()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        for line in self.proc.stdout:
            self._lines.put(line.rstrip("\n"))
        self._lines.put(None)

    @property
    def err(self) -> str:
        with open(self._err.name, encoding="utf-8") as f:
            return f.read()

    def expect(self, word, timeout=90.0):
        """The rest of the next line, which must begin with `word`."""
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            pytest.fail(f"no {word!r} within {timeout:g} s; so far {self.said}\n{self.err}")
        self.said.append(line)
        assert line is not None and line.split(" ", 1)[0] == word, (self.said, self.err)
        rest = line[len(word) + 1:]
        return json.loads(rest) if rest else None

    def tell(self, what):
        self.proc.stdin.write(what + "\n")
        self.proc.stdin.flush()

    def ended(self, rc, timeout=60):
        assert self.proc.wait(timeout) == rc, (self.said, self.err)
        assert "Fatal Python error" not in self.err

    def dispose(self):
        if self.proc.poll() is None:
            self.proc.kill()                      # (a stopped process, too)
        self.proc.wait(30)
        self._reader.join(10)
        self.proc.stdin.close()
        self.proc.stdout.close()
        self._err.close()


@pytest.fixture
def start(tmp_path):
    """start(option="") → the app, on this test's one data folder."""
    (tmp_path / "home").mkdir()
    apps = []

    def _start(option=""):
        apps.append(_App(tmp_path, option))
        apps[-1].expect("WAITING")
        return apps[-1]
    yield _start
    for app in apps:
        app.dispose()


@pytest.fixture
def folder(tmp_path):
    return tmp_path / "home" / "Documents" / "ferroDAC"


def _files(home) -> dict:
    """Every file under `home`: its content and when it was written."""
    out = {}
    for root, _dirs, names in os.walk(home):
        for name in names:
            path = os.path.join(root, name)
            with open(path, "rb") as f:
                out[os.path.relpath(path, home)] = (os.stat(path).st_mtime_ns, f.read())
    return out


def _settled(home) -> None:
    """Wait until a just started app has stopped writing (its first git commit, …)."""
    before, deadline = _files(home), time.monotonic() + 30
    while time.monotonic() < deadline:
        time.sleep(0.7)
        now = _files(home)
        if now == before:
            return
        before = now
    pytest.fail("the first app never stopped writing")


def test_a_second_start_says_so_and_touches_nothing(tmp_path, start, folder):
    first = start()
    first.expect("RUNNING")
    _settled(tmp_path / "home")
    # stopped, so that whatever changes from here on is the second start's doing (and a
    # ferroDAC that hangs still counts as running)
    first.proc.send_signal(signal.SIGSTOP)
    before = _files(tmp_path / "home")
    assert "Documents/ferroDAC/ferrodac.log" in before

    second = start()
    said = second.expect("MESSAGE")
    assert said["text"] == "ferroDAC is already running on this PC."
    assert said["buttons"] == ["Try again", "Close", "Show Details..."]
    assert f"Process id: {first.proc.pid}" in said["details"]
    assert str(folder) in said["details"]
    assert str(first.proc.pid) not in said["text"] + said["info"]
    second.tell("press Close")
    assert second.expect("ENDED") == 4            # (3: a device thread did not finish)
    second.ended(4)

    after = _files(tmp_path / "home")
    _mtime, note = after.pop("Documents/ferroDAC/second-starts.log")
    assert after == before
    assert note.count(b"\n") == 1 and b"did not start" in note
    assert f"process {second.proc.pid}".encode() in note
    assert f"Process id: {first.proc.pid}".encode() in note
    assert note.decode().strip() in second.err

    first.proc.send_signal(signal.SIGCONT)
    first.tell("close")                           # none the worse for it
    first.expect("ENDED")
    first.ended(0)


def test_try_again_starts_once_the_first_is_closed(start, folder):
    first = start()
    first.expect("RUNNING")
    second = start()
    assert "Still in use" not in second.expect("MESSAGE")["info"]
    second.tell("press Try again")
    assert "Still in use at " in second.expect("MESSAGE")["info"]    # it did try
    first.tell("close")
    first.expect("ENDED")
    first.ended(0)

    second.tell("press Try again")
    second.expect("RUNNING")
    time.sleep(1.0)                               # the message was the last window to
    assert second.proc.poll() is None             # close: that must not end the app
    # one log per run, as ever: the first one's is now .1
    assert (folder / "ferrodac.log.1").exists()
    assert not (folder / "ferrodac.log.2").exists()
    second.tell("close")
    second.expect("ENDED")
    second.ended(0)


def test_a_start_while_the_first_is_closing_waits_and_starts(start, folder):
    """Closed and started again right away, while the first still writes its data."""
    from ferrodac.core.folderlock import WAIT_S
    first = start("slow to close")
    first.expect("RUNNING")
    first.tell("close")
    first.expect("CLOSING")
    second = start()
    time.sleep(WAIT_S + 1.0)                      # past the wait for one that just runs
    first.tell("finish closing")
    first.expect("ENDED")
    first.ended(0)
    second.expect("RUNNING")                      # without a message
    log = (folder / "ferrodac.log").read_text(encoding="utf-8")
    assert "for the ferroDAC before this one to end" in log
    second.tell("close")
    second.expect("ENDED")
    second.ended(0)


def test_a_sync_that_hangs_at_closing_does_not_keep_the_next_start_out(start):
    """The hub's git server accepts and never answers. The window is gone and the data is
    saved, but the process lived, and kept the folder locked, for the 120 s git is given
    (on Windows longer): the next start gave up after 10 s with a message."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(60)
        url = f"http://127.0.0.1:{server.getsockname()[1]}/x.git"
        first = start()
        first.expect("RUNNING")
        first.tell(f"sync with {url}")
        first.expect("SYNCING")
        connection, _addr = server.accept()       # it has asked, and waits
        with connection:
            helpers = _git_processes(url)
            assert helpers
            first.tell("close")
            first.expect("ENDED")
            second = start()
            second.expect("RUNNING")              # without a message
            first.ended(0)                        # by itself, not forced out
            assert not _git_processes(url)
    second.tell("close")
    second.expect("ENDED")
    second.ended(0)


def _git_processes(url) -> list:
    """The git processes (fetch's helpers) that were given `url`."""
    out = subprocess.run(["ps", "-A", "-o", "args="], capture_output=True, text=True,
                         check=True).stdout
    return [line for line in out.splitlines() if url in line and "git" in line]


def test_after_a_kill_the_next_start_works_at_once(start, folder):
    """…also while children of the killed one live on (a git, a web view)."""
    first = start()
    first.expect("RUNNING")
    first.tell("start children")
    children = first.expect("CHILDREN")
    try:
        first.proc.kill()
        first.ended(-signal.SIGKILL)
        for pid in children:
            os.kill(pid, 0)                       # they do live on
        second = start()
        second.expect("RUNNING")
        log = (folder / "ferrodac.log").read_text(encoding="utf-8")
        assert "starting" in log and "waited" not in log
        assert "could not be locked" not in log
        second.tell("close")
        second.expect("ENDED")
        second.ended(0)
    finally:
        for pid in children:
            os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("why", [
    "no locks here", "something else has the name",
    pytest.param("read-only folder", marks=pytest.mark.skipif(
        getattr(os, "geteuid", lambda: 1)() == 0, reason="root may write everywhere")),
])
def test_a_folder_that_cannot_be_locked_starts_with_a_warning(start, folder, why):
    folder.mkdir(parents=True)
    if why == "something else has the name":
        (folder / "ferrodac.lock").mkdir()
    if why == "read-only folder":                 # (one that was in use: without any
        app = start()                             # project the app never could start)
        app.expect("RUNNING")
        app.tell("close")
        app.expect("ENDED")
        app.ended(0)
        (folder / "ferrodac.lock").unlink()       # (that alone could be locked)
        folder.chmod(0o555)
    try:
        app = start(why)
        app.expect("RUNNING")
        assert "could not be locked" in app.err   # (the log's lines go there as well)
        app.tell("close")
        app.expect("ENDED")
        app.ended(0)
    finally:
        folder.chmod(0o755)


def test_the_words():
    """What the message says for each holder; the process id is in the details only."""
    from ferrodac.core.folderlock import Holder, _pc_name
    from ferrodac.ui.onestart import details, message
    here = Holder(pc=_pc_name().upper(), pid=4711, version="1.5.0",
                  started="2026-12-23 11:20:33")
    there = Holder(pc="LAB-7", pid=4711)
    closing = Holder(pc=_pc_name(), pid=4711, closing=True)
    closing_there = Holder(pc="LAB-7", closing=True)
    assert message(here)[0] == "ferroDAC is already running on this PC."
    assert message(there)[0] == "ferroDAC is already running on PC LAB-7."
    assert "LAB-7" in message(there)[1]
    assert message(closing)[0] == "ferroDAC is still closing on this PC."
    assert message(closing_there)[0] == "ferroDAC is still closing on PC LAB-7."
    assert message(Holder())[0] == "The ferroDAC data folder is already in use."
    for holder in (here, there, closing, closing_there, Holder()):
        what, advice = message(holder)
        assert "Try again" in advice
        assert "4711" not in what + advice
    assert details(here, "/data").splitlines() == [
        "Data folder: /data", "In use by: ferroDAC 1.5.0", f"PC: {here.pc}",
        "Process id: 4711", "Started: 2026-12-23 11:20:33"]
    assert "(unknown)" in details(Holder(), "/data")


def test_nobody_is_told_to_end_a_ferrodac_that_is_still_loading():
    """A slow start has no window yet, and somebody clicks again: "if there is no window,
    end it" would kill it. That advice comes once it had the time to load."""
    from ferrodac.core.folderlock import Holder, _pc_name
    from ferrodac.ui.onestart import message

    def advice(seconds_ago):
        started = time.localtime(time.time() - seconds_ago)
        what, how = message(Holder(pc=_pc_name(), started=time.strftime(
            "%Y-%m-%d %H:%M:%S", started)))
        assert what == "ferroDAC is already running on this PC."
        return how, time.strftime("%H:%M", started)
    how, at = advice(5)
    assert f"started at {at} and may still be loading" in how
    assert "end " not in how and "Try again" in how
    for seconds_ago in (200, -3600):              # (or somebody set the clock)
        how, _at = advice(seconds_ago)
        assert "loading" not in how
        assert "If there is no window" in how and "end " in how
    assert "loading" not in message(Holder(pc=_pc_name(), started="yesterday"))[1]
    assert "may still be loading" not in message(Holder(pc="LAB-7", started=time.strftime(
        "%Y-%m-%d %H:%M:%S")))[1]


def test_the_notes_of_second_starts_do_not_grow_for_ever(tmp_path, capfd):
    from ferrodac.core.folderlock import Holder
    from ferrodac.ui import onestart
    notes = tmp_path / onestart.NOTES_FILE
    onestart._note(Holder(), str(tmp_path))
    onestart._note(Holder(), str(tmp_path))
    assert len(notes.read_text(encoding="utf-8").splitlines()) == 2
    notes.write_text("x" * (onestart._NOTES_MAX_BYTES + 1))
    onestart._note(Holder(), str(tmp_path))
    assert len(notes.read_text(encoding="utf-8").splitlines()) == 1
    onestart._note(Holder(), str(tmp_path / "missing"))    # nowhere to write: said only
    assert capfd.readouterr().err.count("did not start") == 4
