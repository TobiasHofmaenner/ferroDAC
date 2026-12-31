"""Child processes in the windowed Windows build (ferrodac.core.proc).

The frozen exe has no console (packaging/ferrodac.spec: console=False), so every
console-subsystem child it starts (git, tesseract, ffmpeg) would get a console
window of its own that flashes up while it runs. run_hidden OR-s CREATE_NO_WINDOW
into creationflags on win32 and is plain subprocess.run elsewhere; the AST scan
keeps new raw subprocess launches from creeping back into ferrodac/.

A "stoppable" child (a git that waits for a server) ends soon after the app is closed,
with the helpers it started; test_one_start.py has that with the real app.
"""
import ast
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "ferrodac"

NO_WINDOW = 0x08000000                    # winbase.h CREATE_NO_WINDOW


def _capture_run(monkeypatch, proc, platform):
    """Pretend to be on `platform` and record the kwargs subprocess.run receives."""
    calls = []

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, 0, "out", "")
    monkeypatch.setattr(proc.sys, "platform", platform)
    monkeypatch.setattr(proc.subprocess, "run", fake_run)
    return calls


def test_run_hidden_sets_no_window_flag_on_windows(monkeypatch):
    from ferrodac.core import proc
    assert proc.CREATE_NO_WINDOW == NO_WINDOW
    calls = _capture_run(monkeypatch, proc, "win32")

    r = proc.run_hidden(["git", "status"], capture_output=True, text=True, timeout=5)
    assert r.returncode == 0 and r.stdout == "out"          # the result comes back
    cmd, kw = calls[-1]
    assert cmd == ["git", "status"]
    assert kw == {"capture_output": True, "text": True, "timeout": 5,
                  "creationflags": NO_WINDOW}

    proc.run_hidden(["ffmpeg"], creationflags=0x200)        # a caller's flag is kept
    assert calls[-1][1]["creationflags"] == 0x200 | NO_WINDOW
    proc.run_hidden(["ffmpeg"], creationflags=None)
    assert calls[-1][1]["creationflags"] == NO_WINDOW


def test_run_hidden_passthrough_elsewhere(monkeypatch):
    from ferrodac.core import proc
    calls = _capture_run(monkeypatch, proc, "linux")
    proc.run_hidden(["git", "status"], capture_output=True, cwd="/x")
    assert calls[-1][1] == {"capture_output": True, "cwd": "/x"}   # no creationflags
    proc.run_hidden(["git"], creationflags=0x200)
    assert calls[-1][1] == {"creationflags": 0x200}
    monkeypatch.undo()

    if sys.platform != "win32":           # a real child: POSIX rejects creationflags
        r = proc.run_hidden([sys.executable, "-c", "print(41 + 1)"],
                            capture_output=True, text=True, timeout=30)
        assert r.returncode == 0 and r.stdout.strip() == "42"


# A child that starts a helper, which holds the child's output open: git and its
# git-remote-https. The helper says its process id and that it runs in `where`.
_WITH_HELPER = """
import subprocess, sys, time
helper = ("import os, sys, time; f = open(sys.argv[1], 'w'); f.write(str(os.getpid()));"
          " f.close(); time.sleep(60)")
subprocess.Popen([sys.executable, "-c", helper, sys.argv[1]])
time.sleep(60)
"""


def _run_with_helper(tmp_path, **kw):
    """Start _WITH_HELPER through run_hidden on a thread; (thread, its result box, the
    helper's process id) once the helper runs."""
    from ferrodac.core import proc
    where, box = tmp_path / "helper", {}

    def run():
        try:
            box["done"] = proc.run_hidden(
                [sys.executable, "-c", _WITH_HELPER, str(where)], capture_output=True,
                text=True, **kw)
        except Exception as exc:          # noqa: BLE001 — looked at by the test
            box["raised"] = exc
        box["at"] = time.monotonic()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    deadline = time.monotonic() + 30
    while not (where.exists() and where.read_text().strip()):
        assert time.monotonic() < deadline and t.is_alive(), box
        time.sleep(0.02)
    return t, box, int(where.read_text())


def _gone(pid: int) -> bool:
    """The process has ended (within a few seconds)."""
    for _ in range(100):
        if sys.platform == "win32":
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                                 capture_output=True, text=True).stdout
            alive = str(pid) in out.split()
        else:
            out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                                 capture_output=True, text=True).stdout.strip()
            alive = bool(out) and not out.startswith("Z")
        if not alive:
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def leaving(monkeypatch):
    """The app may be told to leave in here; the rest of the test run is not leaving."""
    from ferrodac.core import proc
    monkeypatch.setattr(proc, "_stop_at", None)
    return proc


def test_a_stoppable_child_is_run_like_any_other(leaving):
    say = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(%d)"
    r = leaving.run_hidden([sys.executable, "-c", say % 3], capture_output=True,
                           text=True, timeout=30, stoppable=True)
    assert (r.returncode, r.stdout, r.stderr) == (3, "out\n", "err\n")
    with pytest.raises(subprocess.CalledProcessError) as failed:
        leaving.run_hidden([sys.executable, "-c", say % 3], capture_output=True,
                           text=True, check=True, stoppable=True)
    assert (failed.value.returncode, failed.value.stderr) == (3, "err\n")
    with pytest.raises(FileNotFoundError):
        leaving.run_hidden(["no-such-program-here"], stoppable=True)


def test_time_up_ends_the_childs_helpers_too(leaving, tmp_path):
    """On Windows subprocess.run's own timeout did not end at all here: it waits for the
    end of the output, which the helper holds open."""
    t, box, helper = _run_with_helper(tmp_path, timeout=3, stoppable=True)
    t.join(20)
    assert isinstance(box.get("raised"), subprocess.TimeoutExpired), box
    assert box["raised"].timeout == 3
    assert _gone(helper)


def test_a_child_with_helpers_ends_with_them_but_not_when_the_app_leaves(leaving, tmp_path):
    t, box, helper = _run_with_helper(tmp_path, timeout=3, helpers=True)
    leaving.stop_children_in(0.0)
    t.join(20)
    assert isinstance(box.get("raised"), subprocess.TimeoutExpired), box
    assert box["raised"].timeout == 3 and _gone(helper)     # (not: at once)
    # one is started also after that, and what it is given arrives, however slow it is
    r = leaving.run_hidden([sys.executable, "-c", "import sys, time; time.sleep(.6); "
                                                  "print(len(sys.stdin.read()))"],
                           input=b"x" * 300_000, capture_output=True, timeout=30, helpers=True)
    assert r.stdout.split() == [b"300000"]


def test_a_child_that_stays_has_no_window_either(monkeypatch):
    from ferrodac.core import proc
    calls = []
    monkeypatch.setattr(proc.subprocess, "Popen", lambda cmd, **kw: calls.append(kw))
    for platform, flags in (("win32", {"creationflags": NO_WINDOW}), ("linux", {})):
        monkeypatch.setattr(proc.sys, "platform", platform)
        proc.start_hidden(["git", "cat-file"], stdin=-1)
        assert calls[-1] == {"stdin": -1, **flags}


def test_leaving_ends_a_stoppable_child_and_starts_no_more(leaving, tmp_path):
    t, box, helper = _run_with_helper(tmp_path, stoppable=True)     # without a limit
    time.sleep(0.6)
    assert t.is_alive()
    asked = time.monotonic()
    leaving.stop_children_in(1.0)
    t.join(20)
    assert isinstance(box.get("raised"), subprocess.TimeoutExpired), box
    assert box["at"] - asked >= 1.0       # it had its second
    assert _gone(helper)

    ran = tmp_path / "ran"
    touch = [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').close()", str(ran)]
    with pytest.raises(subprocess.TimeoutExpired):
        leaving.run_hidden(touch, timeout=30, stoppable=True)
    assert not ran.exists()
    leaving.run_hidden(touch, timeout=30, check=True)     # a commit or a merge still runs
    assert ran.exists()


# Raw process launches that are allowed to stay: (repo-relative path, call) -> why.
_ALLOWED = {
    ("ferrodac/core/proc.py", "subprocess.run"):
        "run_hidden itself (and what ends a stoppable child)",
    ("ferrodac/core/proc.py", "subprocess.Popen"):
        "start_hidden, which run_hidden uses for a child with helpers",
    ("ferrodac/__init__.py", "subprocess.run"):
        "dev-checkout git describe; a frozen exe returns before it runs",
    ("ferrodac/ui/app.py", "subprocess.Popen"):
        "the user's configured editor command (may be a console editor to see)",
    ("ferrodac/ui/docs.py", "subprocess.Popen"):
        "the user's configured editor command (may be a console editor to see)",
}

_LAUNCHERS = {
    "subprocess": {"run", "Popen", "call", "check_call", "check_output",
                   "getoutput", "getstatusoutput"},
    "os": {"system", "popen", "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv",
           "spawnve", "spawnvp", "spawnvpe", "execl", "execle", "execlp", "execlpe",
           "execv", "execve", "execvp", "execvpe", "posix_spawn", "posix_spawnp"},
}


def _raw_launches(path: Path) -> list:
    """`module.func` launches in one file, plus names imported straight out of
    subprocess/os (`from subprocess import run`), as (call, line)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in _LAUNCHERS:
            for alias in node.names:
                if alias.name in _LAUNCHERS[node.module]:
                    found.append((f"{node.module}.{alias.name}", node.lineno))
        elif (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
              and node.value.id in _LAUNCHERS
              and node.attr in _LAUNCHERS[node.value.id]):
            found.append((f"{node.value.id}.{node.attr}", node.lineno))
    return found


def test_no_raw_console_subprocess_calls():
    """Every background child goes through proc.run_hidden; a raw launch anywhere
    else in ferrodac/ is a console window flashing in the Windows build."""
    offenders, seen = [], set()
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        for call, line in _raw_launches(path):
            if (rel, call) in _ALLOWED:
                seen.add((rel, call))
            else:
                offenders.append(f"{rel}:{line} {call}")
    assert not offenders, ("raw process launch (use ferrodac.core.proc.run_hidden): "
                           + ", ".join(offenders))
    assert seen == set(_ALLOWED), f"stale allow-list entries: {set(_ALLOWED) - seen}"
