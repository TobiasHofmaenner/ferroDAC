"""Child processes in the windowed Windows build (ferrodac.core.proc).

The frozen exe has no console (packaging/ferrodac.spec: console=False), so every
console-subsystem child it starts (git, tesseract, ffmpeg) would get a console
window of its own that flashes up while it runs. run_hidden OR-s CREATE_NO_WINDOW
into creationflags on win32 and is plain subprocess.run elsewhere; the AST scan
keeps new raw subprocess launches from creeping back into ferrodac/.
"""
import ast
import subprocess
import sys
from pathlib import Path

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


# Raw process launches that are allowed to stay: (repo-relative path, call) -> why.
_ALLOWED = {
    ("ferrodac/core/proc.py", "subprocess.run"):
        "run_hidden itself",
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
