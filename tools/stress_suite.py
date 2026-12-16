"""Stress loop for intermittent crashes of the Qt test suite (a SIGSEGV of pytest).

    python tools/stress_suite.py [--runs N] [--jobs J] [--burners K]
                                 [--gc-threshold T] [--alloc-threads A]
                                 [--worker-gc-ms M] [--log-dir DIR] [--pytest-opt OPT]... [-- TESTS...]

Runs pytest over TESTS (default: ``DEFAULT_TESTS``) N times, each in a fresh
process at nice 10, at most J at a time, while K busy-loop processes at nice 19
load the CPU. Each run's output goes to DIR/run_NN.log. For a run killed by a
signal it reports the signal and the test that was running (the last
``path::name`` in the verbose output).

``--gc-threshold T`` calls ``gc.set_threshold(T, 10, 10)`` in every pytest process
before any test runs. While automatic garbage collection is ENABLED, collections
then fire about 2000/T times as often, on whichever thread happens to allocate:
the window in which a collection on a worker thread frees a QObject
cross-thread, which corrupts Qt and SIGSEGVs the main thread later in
processEvents. While automatic collection is DISABLED (what the app's and the
conftest's ``install_gui_thread_gc`` set up), the threshold changes nothing.

``--alloc-threads A`` starts A daemon threads in each pytest process that allocate
short-lived lists in a loop, the way the data plane's worker threads do (zarr's
I/O loop, the store writers' flush loops): while automatic collection is enabled,
many collections then start on a worker thread. They never call gc.collect()
themselves, so while it is disabled they change nothing either.

``--worker-gc-ms M`` starts a daemon thread that runs a full collection every M ms,
but only while automatic collection is enabled: what the enabled collector does
on a busy worker thread, compressed in time. While it is disabled the thread
does nothing. This is the strongest of the three: a lowered threshold and the
allocating threads alone rarely crash a run this short (a full suite crashed
after about a thousand tests), the worker collector crashes it within a few
tests.

The default tests reproduce the 2026-12-16 crash: a first Qt test (its qapp
fixture switches automatic collection off for the session), a test that switched
it back on for the rest of the session (test_hub_projects' deadline test), then
the Qt tests that crashed most often after it. With the defaults, before the
fix 6 of 6 runs SIGSEGVed within 5 s (in test_samples_ui, the main thread in
processEvents); after it 6 of 6 ran through (139 passed each).

On Ctrl+C or SIGTERM it kills the running pytest processes and the CPU burners,
starts no further run and exits 130 (SIGINT) or 143 (SIGTERM). A burner also
stops by itself once this process is gone (e.g. after a SIGKILL).

Exit status: 0 when every run completed (pytest exit 0 or 1), 1 when a run was
killed by a signal, timed out or could not run (a pytest usage error).
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_TESTS = (
    "tests/test_ui_smoke.py::test_gui_thread_gc",   # a qapp test: GC off from here
    "tests/test_hub_projects.py::"
    "test_publish_returns_within_deadline_and_attaches_remote_later",
    "tests/test_samples_ui.py",
    "tests/test_no_floating_docks.py",
    "tests/test_procedures_ui.py",
    "tests/test_projectsync.py",
    "tests/test_shared_layout_binding.py",
    "tests/test_manager_addflow.py",
)

# Runs in each pytest process (python -c): lower priority, the GC threshold, the
# allocating threads, pytest.
_BOOT = """\
import gc, os, sys, threading, time
if hasattr(os, "nice"):
    os.nice(10)
t = int(os.environ.get("FERRODAC_STRESS_GC_THRESHOLD") or 0)
if t > 0:
    gc.set_threshold(t, 10, 10)
def _churn():
    while True:
        junk = [[] for _ in range(50)]
        del junk
        time.sleep(0.001)
for i in range(int(os.environ.get("FERRODAC_STRESS_ALLOC_THREADS") or 0)):
    threading.Thread(target=_churn, name=f"stress-alloc-{i}", daemon=True).start()
def _worker_gc(period):
    while True:
        time.sleep(period)
        if gc.isenabled():
            gc.collect()
ms = float(os.environ.get("FERRODAC_STRESS_WORKER_GC_MS") or 0)
if ms > 0:
    threading.Thread(target=_worker_gc, args=(ms / 1000.0,), name="stress-worker-gc",
                     daemon=True).start()
import pytest
sys.exit(pytest.main(sys.argv[1:]))
"""

# argv[1]: the stress loop's pid. A burner whose parent is gone stops by itself.
_BURN = """\
import os, sys
parent = int(sys.argv[1])
if hasattr(os, "nice"):
    os.nice(19)
while os.getppid() == parent:
    for _ in range(1_000_000):
        pass
"""

_NODE = re.compile(r"^(\S+\.py::\S+)", re.MULTILINE)


def _signal_name(code: int) -> str:
    try:
        return signal.Signals(-code).name
    except ValueError:
        return f"signal {-code}"


def _last_test(log_path: str) -> str:
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            found = _NODE.findall(f.read())
    except OSError:
        return "?"
    return found[-1] if found else "?"


class _Terminated(BaseException):
    """SIGTERM, raised in the main thread like KeyboardInterrupt for SIGINT."""


def _on_sigterm(_signum, _frame):
    raise _Terminated


class _Runs:
    """The pytest processes running now. Once stop() was called, no new one
    starts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._procs: set = set()
        self._stopped = False

    def start(self, cmd, **kwargs):
        with self._lock:
            if self._stopped:
                return None
            proc = subprocess.Popen(cmd, **kwargs)
            self._procs.add(proc)
            return proc

    def finished(self, proc) -> None:
        with self._lock:
            self._procs.discard(proc)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            procs = list(self._procs)
        for proc in procs:
            proc.kill()


def _run_once(i: int, args, pytest_args: list, env: dict, runs: _Runs) -> dict:
    log_path = os.path.join(args.log_dir, f"run_{i:02d}.log")
    cmd = [sys.executable, "-X", "faulthandler", "-c", _BOOT, *pytest_args]
    t0 = time.monotonic()
    with open(log_path, "w", encoding="utf-8") as log:
        proc = runs.start(cmd, cwd=ROOT, env=env, stdout=log,
                          stderr=subprocess.STDOUT)
        if proc is None:                       # interrupted before it started
            return {"run": i, "code": None, "secs": 0.0, "log": log_path,
                    "status": "NOT RUN"}
        try:
            code = proc.wait(timeout=args.timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            code = None
        finally:
            runs.finished(proc)
    res = {"run": i, "code": code, "secs": time.monotonic() - t0, "log": log_path}
    if code is None:
        res["status"] = "TIMEOUT"
    elif code < 0:
        res["status"] = _signal_name(code)
        res["test"] = _last_test(log_path)
    else:
        res["status"] = f"exit {code}"
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--runs", type=int, default=6)
    ap.add_argument("--jobs", type=int, default=1, help="concurrent pytest runs")
    ap.add_argument("--burners", type=int, default=4,
                    help="busy-loop processes (nice 19) loading the CPU")
    ap.add_argument("--gc-threshold", type=int, default=200,
                    help="gc.set_threshold(T, 10, 10) in each run; 0 = Python's default")
    ap.add_argument("--alloc-threads", type=int, default=2,
                    help="allocating daemon threads in each run (see above)")
    ap.add_argument("--worker-gc-ms", type=float, default=20.0,
                    help="period of the worker-thread collector (see above); 0 = off")
    ap.add_argument("--timeout", type=float, default=1200.0, help="seconds per run")
    ap.add_argument("--log-dir", default="",
                    help="where run_NN.log go (default: a new temp dir)")
    ap.add_argument("--pytest-opt", action="append", default=[], metavar="OPT",
                    help="an extra pytest option (repeatable), e.g. --pytest-opt=-x")
    args, rest = ap.parse_known_args(argv)
    if rest and rest[0] == "--":
        rest = rest[1:]
    pytest_args = ["-v", "-p", "no:cacheprovider", *args.pytest_opt,
                   *(rest or DEFAULT_TESTS)]
    if not args.log_dir:
        import tempfile
        args.log_dir = tempfile.mkdtemp(prefix="ferrodac-stress-")
    os.makedirs(args.log_dir, exist_ok=True)

    env = dict(os.environ)
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    env["FERRODAC_STRESS_GC_THRESHOLD"] = str(max(0, args.gc_threshold))
    env["FERRODAC_STRESS_ALLOC_THREADS"] = str(max(0, args.alloc_threads))
    env["FERRODAC_STRESS_WORKER_GC_MS"] = str(max(0.0, args.worker_gc_ms))
    env["PYTHONFAULTHANDLER"] = "1"

    print(f"stress: {args.runs} run(s), {args.jobs} at a time, {args.burners} "
          f"burner(s), gc threshold {args.gc_threshold or 'default'}, "
          f"{args.alloc_threads} allocating thread(s), worker collector "
          f"{f'every {args.worker_gc_ms:g} ms' if args.worker_gc_ms > 0 else 'off'}; "
          f"logs in {args.log_dir}",
          flush=True)
    in_main = threading.current_thread() is threading.main_thread()
    prev_term = signal.signal(signal.SIGTERM, _on_sigterm) if in_main else None
    burners = [subprocess.Popen([sys.executable, "-c", _BURN, str(os.getpid())])
               for _ in range(max(0, args.burners))]
    runs = _Runs()
    pool = ThreadPoolExecutor(max_workers=max(1, args.jobs))
    results = []
    interrupted = 0
    try:
        futs = [pool.submit(_run_once, i + 1, args, pytest_args, env, runs)
                for i in range(args.runs)]
        for fut in futs:
            r = fut.result()
            results.append(r)
            where = f" in {r['test']}" if "test" in r else ""
            print(f"run {r['run']:2d}: {r['status']}{where} after "
                  f"{r['secs']:.0f} s ({r['log']})", flush=True)
    except KeyboardInterrupt:
        interrupted = signal.SIGINT
    except _Terminated:
        interrupted = signal.SIGTERM
    finally:
        if in_main:                            # a second SIGTERM must not cut this short
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if interrupted:
            print("stress: interrupted: stopping the runs and the CPU burners",
                  flush=True)
        runs.stop()                            # kill the running pytest processes
        pool.shutdown(wait=True, cancel_futures=True)
        for b in burners:
            b.kill()
            b.wait()
        if in_main:
            signal.signal(signal.SIGTERM,
                          signal.SIG_DFL if prev_term is None else prev_term)
    if interrupted:
        return 128 + interrupted

    bad = [r for r in results if r["code"] not in (0, 1)]
    print(f"stress: {len(results) - len(bad)}/{len(results)} completed, "
          f"{len(bad)} crashed, timed out or could not run", flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
