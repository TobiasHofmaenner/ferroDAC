"""tools/stress_suite.py, interrupted: it leaves no CPU burner and no pytest run
behind. SIGTERM used to kill only the loop itself: its busy-loop burners kept a
core each busy until someone killed them by hand."""

import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

pytestmark = pytest.mark.skipif(not os.path.isdir("/proc/self/task"),
                                reason="reads the process table from /proc (Linux)")


def _children(pid: int) -> dict:
    """{child pid: its command line} of `pid`'s live children."""
    found = {}
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="utf-8") as f:
                stat = f.read()
            with open(f"/proc/{name}/cmdline", "rb") as f:
                cmdline = f.read().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        fields = stat[stat.rindex(")") + 2:].split()     # after "pid (comm) "
        if int(fields[1]) == pid and fields[0] != "Z":
            found[int(name)] = cmdline
    return found


def _running(pid: int) -> bool:
    """Alive and not a zombie (killed, waiting to be reaped)."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            stat = f.read()
    except OSError:
        return False
    return stat[stat.rindex(")") + 2:].split()[0] != "Z"


def test_sigterm_stops_the_burners_and_the_runs(tmp_path):
    test_file = tmp_path / "test_wait.py"
    test_file.write_text(textwrap.dedent("""
        import time

        def test_wait():
            time.sleep(60)
    """))
    cmd = [sys.executable, os.path.join(_ROOT, "tools", "stress_suite.py"),
           "--runs", "2", "--burners", "1", "--gc-threshold", "0",
           "--alloc-threads", "0", "--worker-gc-ms", "0", "--timeout", "120",
           "--log-dir", str(tmp_path / "logs"), "--", str(test_file)]
    out_path = tmp_path / "stress.out"
    with open(out_path, "w", encoding="utf-8") as out_file:
        proc = subprocess.Popen(cmd, cwd=_ROOT, stdout=out_file,
                                stderr=subprocess.STDOUT,
                                start_new_session=True)    # its own process group
    try:
        deadline = time.monotonic() + 30
        kids = {}
        while time.monotonic() < deadline:
            kids = _children(proc.pid)
            burners = [p for p, c in kids.items() if "os.nice(19)" in c]
            runs = [p for p, c in kids.items() if "pytest.main" in c]
            if burners and runs:
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"no burner and pytest run started: {kids}")
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
        out = out_path.read_text(encoding="utf-8", errors="replace")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and any(map(_running, burners + runs)):
            time.sleep(0.1)
        left = [p for p in burners + runs if _running(p)]
        assert not left, f"still running after SIGTERM: {left}\n{out}"
        assert proc.returncode == 128 + signal.SIGTERM, (proc.returncode, out)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)            # whatever it left behind
        except ProcessLookupError:
            pass
        proc.wait()
