"""PeriodicWorker — the ONE shared periodic-service-loop skeleton (DESIGN §21.4).

The 2026-07-17 concurrency audit found the identical hand-rolled loop (plain
daemon thread + Event stop + interval wake + bounded join) copied into
net/sync.py, net/videosync.py and store/prefetcher.py, each with gratuitously
different stop semantics. §21.4 is normative: a long-lived Qt-free service loop
uses THIS skeleton — never a bare thread at a call site.

Contract:

* ``fn`` runs every ``interval`` seconds on a **daemon** thread named exactly
  ``name`` (an ``fd-*`` / ``ferrodac-*`` name, so the watchdog, ``stats()`` and
  a crash dump can attribute it — §21.4).
* ``wake()`` runs the next pass immediately. The sleep is a condition-variable
  wait, not sleep-polling, so a wake is instant — and a wake landing DURING a
  pass is remembered (the following sleep returns at once, no lost trigger;
  the prefetcher's budget-exhausted self-wake relies on this).
* ``stop(timeout)`` = ``request_stop()`` + bounded ``join(timeout)`` —
  shutdown never blocks forever, and the thread is a daemon so a timed-out join
  cannot hang process exit either. Idempotent; ``start()`` after ``stop()``
  restarts.
* Each ``start()`` hands its loop a fresh RUN TOKEN (an Event) that
  ``request_stop()`` sets. A loop tests only its own token, so a run whose
  ``stop()`` join timed out (``fn`` still busy) finishes that pass and exits —
  a later ``start()`` never revives it. Two loops may then briefly overlap;
  ``fn`` asks ``stop_requested()`` (its own run's token) to bail out early.
* An exception escaping ``fn`` is caught and reported (``errors.report``: a
  WARNING with the traceback, the first 3 and every 100th per worker name) and
  NEVER kills the loop — a periodic service survives a bad pass and retries
  next tick. A loop that wants its own per-pass error reporting (the
  sync runners' status callbacks) simply catches inside ``fn``.
* ``run_immediately=True`` runs the first pass at start; otherwise the first
  pass happens after one interval (or the first ``wake()``).
* Optional ``on_start`` / ``on_stop`` hooks run ON the worker thread, before
  the first pass and after the loop exits — a session-owning loop opens its
  network channel on its own thread and closes it there too.

Qt-free, plain ``threading`` per the §21.3 house style; nothing here may touch
the GUI.
"""

from __future__ import annotations

import logging
import threading
import time

from .errors import report

log = logging.getLogger("ferrodac.periodic")


class PeriodicWorker:
    """Run ``fn`` every ``interval`` seconds on a named daemon thread."""

    def __init__(self, fn, interval: float, name: str, *,
                 run_immediately: bool = False, on_start=None, on_stop=None):
        self._fn = fn
        self.interval = float(interval)   # read fresh each sleep — tunable live
        self.name = str(name)
        self._run_immediately = bool(run_immediately)
        self._on_start = on_start
        self._on_stop = on_stop
        self._cond = threading.Condition()
        self._stopping = False
        self._wake_pending = False
        self._thread: "threading.Thread | None" = None
        self._token: "threading.Event | None" = None   # the current run's token
        self._local = threading.local()               # .token on each loop thread

    # -- lifecycle -----------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._thread is not None

    def start(self) -> bool:
        """Spawn the loop thread with a fresh run token. Returns False (no-op) if
        already running. A previous run still alive after a timed-out stop()
        keeps its own (set) token and exits after its current pass."""
        if self._thread is not None:
            return False
        token = threading.Event()
        with self._cond:
            self._stopping = False        # restartable after a stop()
            self._token = token
        self._thread = threading.Thread(target=self._run, args=(token,),
                                        name=self.name, daemon=True)
        self._thread.start()
        return True

    def wake(self) -> None:
        """Run the next pass NOW. Thread-safe; before start / after stop it just
        leaves a pending flag (harmless — at worst an immediate first pass)."""
        with self._cond:
            self._wake_pending = True
            self._cond.notify_all()

    def request_stop(self) -> None:
        """Signal the current run to exit after its pass, without waiting.
        Thread-safe, idempotent."""
        with self._cond:
            self._stopping = True
            if self._token is not None:
                self._token.set()
            self._cond.notify_all()

    def stop(self, timeout: float = 2.0) -> None:
        """request_stop(), then join the loop thread (bounded). Idempotent. A
        thread still alive after the join is forgotten, not revived: it exits
        once its pass returns."""
        self.request_stop()
        t = self._thread
        if t is not None:
            t.join(timeout)
            if t.is_alive():
                log.info("%s: still in a pass after %.2fs; it exits when the pass "
                         "returns", self.name, timeout)
            self._thread = None

    def stop_requested(self) -> bool:
        """On a loop thread (inside ``fn`` or a hook): whether THAT run was asked
        to stop — a long pass polls this to bail out early. Any other caller gets
        the worker's state: stopped and not started since."""
        token = getattr(self._local, "token", None)
        if token is not None:
            return token.is_set()
        return self._stopping

    # -- worker (loop thread) ------------------------------------------------
    def _run(self, token: threading.Event) -> None:
        self._local.token = token
        if self._on_start is not None:
            try:
                self._on_start()
            except Exception:             # noqa: BLE001 — broken setup aborts the loop
                log.warning("%s: on_start failed — loop aborted", self.name,
                            exc_info=True)
                self._finish()
                return
        try:
            if not self._run_immediately and not self._sleep(token):
                return                    # stopped before the first pass
            while not token.is_set():
                try:
                    self._fn()
                except Exception:         # noqa: BLE001 — a bad pass never kills the loop
                    report(log, "periodic pass", key=self.name)
                if not self._sleep(token):
                    break
        finally:
            self._finish()

    def _sleep(self, token: threading.Event) -> bool:
        """Wait one interval — or return early on wake() or this run's stop.
        False iff this run is stopping (a pending wake is then left for the
        next run, not consumed)."""
        deadline = time.monotonic() + self.interval
        with self._cond:
            while not token.is_set() and not self._wake_pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            if token.is_set():
                return False
            self._wake_pending = False
            return True

    def _finish(self) -> None:
        if self._on_stop is not None:
            try:
                self._on_stop()
            except Exception:             # noqa: BLE001
                log.warning("%s: on_stop failed", self.name, exc_info=True)
