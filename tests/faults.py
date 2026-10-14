"""Shared fault-injection helpers for failure-mode tests.

The work packages own their failure-mode tests (torn appends, write errors, a
failing source, interrupted sync, clock steps); this module only provides the
machinery they inject those faults with, so every suite drives a failure the same
way. Plain helpers, not fixtures: the ones that patch something take the test's
``monkeypatch`` so pytest undoes the patch at teardown. Import them with
``from faults import ...`` (pytest's default import mode puts tests/ on sys.path).

- ``fake_clock(monkeypatch, module)``: a controllable ``time.monotonic`` for one
  module only.
- ``flaky_array_setitem(monkeypatch, suffix, times)``: the next ``times`` zarr
  array writes to a path ending in ``suffix`` raise ``OSError(5, "I/O error")``.
- ``zarr_epoch(store_path, key, epoch)``: a raw zarr handle on one epoch group of
  a ZarrStore, bypassing the store's caches.
- ``tear_epoch(store_path, key, epoch, rows, ...)``: grow an epoch's arrays without
  committing ``n``, i.e. what a crash between the array writes and the attrs write
  leaves on disk.
- ``flaky_calls(monkeypatch, obj, name, fail_on, ...)``: make selected calls of one
  object's method raise instead of running.
- ``FlakyTransport(inner, fail_on, mode)``: a sync transport whose selected pushes
  fail before applying, after applying (lost ack), or apply late.
"""

from __future__ import annotations

import errno
import threading
import time
from collections.abc import Iterable

import zarr

from ferrodac.store.zarrstore import ZarrStore


def _numbers(spec) -> frozenset:
    """An int, or an iterable of ints (e.g. ``range(3, 7)``), as a frozenset."""
    if isinstance(spec, Iterable):
        return frozenset(int(i) for i in spec)
    return frozenset((int(spec),))


def _io_error(path=None) -> OSError:
    if path is None:
        return OSError(errno.EIO, "I/O error")
    return OSError(errno.EIO, "I/O error", path)


# -- clock ---------------------------------------------------------------------
class FakeClock:
    """A stand-in for ``time.monotonic`` that moves only when told to. Calling it
    returns the current value; ``advance(dt)`` and ``set(t)`` move it (and return
    the new value; neither refuses a step back, so keep it monotonic yourself).
    Thread-safe, so a writer thread can read it while the test advances it."""

    def __init__(self, start: float = 1000.0):
        self._now = float(start)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, dt: float) -> float:
        with self._lock:
            self._now += float(dt)
            return self._now

    def set(self, t: float) -> float:
        with self._lock:
            self._now = float(t)
            return self._now


class _TimeProxy:
    """Stands in for the ``time`` module inside one module: ``monotonic`` (and
    ``monotonic_ns``) read the fake clock, every other attribute is the real one."""

    def __init__(self, clock: FakeClock):
        self.monotonic = clock
        self.monotonic_ns = lambda: round(clock() * 1e9)

    def __getattr__(self, name):
        return getattr(time, name)


def fake_clock(monkeypatch, module, start: float = 1000.0) -> FakeClock:
    """Give ``module`` a fake monotonic clock and return it.

    Covers both import styles: a module that does ``import time`` and calls
    ``time.monotonic()`` gets its ``time`` name replaced by a proxy whose
    ``monotonic`` is the fake (all other ``time`` functions stay real); a module that
    did ``from time import monotonic`` gets that name replaced. The shared ``time``
    module itself is never patched, so other modules, threads and pytest keep the
    real clock. The default start is far from 0, like a real monotonic clock, so a
    "never happened" default of 0.0 still reads as long ago. Raises ValueError if
    the module reads the monotonic clock in neither way (a clock captured some other
    way, e.g. a ``clock=time.monotonic`` default argument, needs the FakeClock
    passed in directly; it is callable).
    """
    clock = FakeClock(start)
    patched = False
    if getattr(module, "time", None) is time:
        monkeypatch.setattr(module, "time", _TimeProxy(clock))
        patched = True
    if getattr(module, "monotonic", None) is time.monotonic:
        monkeypatch.setattr(module, "monotonic", clock)
        patched = True
    if not patched:
        name = getattr(module, "__name__", module)
        raise ValueError(f"{name} reads neither time.monotonic nor a bare monotonic")
    return clock


# -- zarr array writes ---------------------------------------------------------
class ArrayFault:
    """State of one ``flaky_array_setitem`` patch: ``remaining`` failures still
    armed, ``raised`` failures injected so far, and the array ``paths`` they hit."""

    def __init__(self, suffix: str, times: int):
        self.suffix = suffix
        self.remaining = int(times)
        self.raised = 0
        self.paths: list = []
        self._lock = threading.Lock()

    def _take(self, path: str) -> bool:
        if not path.endswith(self.suffix):
            return False
        with self._lock:
            if self.remaining <= 0:
                return False
            self.remaining -= 1
            self.raised += 1
            self.paths.append(path)
            return True


def flaky_array_setitem(monkeypatch, suffix: str, times: int = 1) -> ArrayFault:
    """Patch ``zarr.Array.__setitem__`` so the next ``times`` writes to an array
    whose path ends in ``suffix`` (e.g. ``"/v"``, ``"/t"``, ``"/y"``) raise
    ``OSError(5, "I/O error", path)`` without writing anything; every other write,
    and every matching write after that, goes through. Arm it mid-run by calling it
    at that point; calling it again stacks an independent fault."""
    fault = ArrayFault(suffix, times)
    real = zarr.Array.__setitem__

    def __setitem__(self, selection, value):
        path = str(self.path)
        if fault._take(path):
            raise _io_error(path)
        return real(self, selection, value)

    monkeypatch.setattr(zarr.Array, "__setitem__", __setitem__)
    return fault


# -- raw store access ----------------------------------------------------------
def zarr_epoch(store_path, key, epoch: str):
    """Open one epoch group of the ZarrStore at ``store_path`` through a fresh raw
    zarr handle (``root[ZarrStore._gname(key)][epoch]``). It bypasses the store
    object's caches (cached array handles, epoch lengths, chunk index), so after
    editing through it, reopen ``ZarrStore(store_path)`` to model a restart."""
    root = zarr.open_group(store=str(store_path), mode="a")
    return root[ZarrStore._gname(key)][epoch]


def tear_epoch(store_path, key, epoch: str, rows: int, arrays=("t", "v"), fill=None):
    """Simulate a torn append: grow each of ``arrays`` in the epoch by ``rows``
    along the first axis through a raw handle, without touching the epoch attrs,
    so the committed ``n`` stays what it was. For a trace epoch pass
    ``arrays=("t", "y")``; ``y`` keeps its row width. With ``fill=None`` the new
    cells hold zarr's fill value (0.0); otherwise they are set to ``fill``, a
    scalar or array used for every listed array, or a ``{name: values}`` dict
    (names missing from it keep the fill value). Returns the epoch group."""
    eg = zarr_epoch(store_path, key, epoch)
    for name in arrays:
        a = eg[name]
        n0 = a.shape[0]
        a.resize((n0 + int(rows),) + tuple(a.shape[1:]))
        value = fill.get(name) if isinstance(fill, dict) else fill
        if value is not None:
            a[n0:] = value
    return eg


# -- method calls --------------------------------------------------------------
class CallFault:
    """State of one ``flaky_calls`` patch: ``calls`` counts the matching calls,
    ``raised`` lists the (1-based) numbers of those that were made to fail."""

    def __init__(self):
        self.calls = 0
        self.raised: list = []
        self._lock = threading.Lock()


def flaky_calls(monkeypatch, obj, name: str, fail_on, *, match=None, exc=None) -> CallFault:
    """Make selected calls of ``obj.<name>`` raise instead of running.

    Calls for which ``match(*args, **kwargs)`` is true (every call when ``match``
    is None) are numbered 1, 2, 3, ...; those whose number is in ``fail_on`` (an int
    or an iterable such as ``range(3, 7)``) raise ``exc()`` without calling the real
    method, so nothing is applied. ``exc`` is an exception class or zero-argument
    factory; the default raises ``OSError(5, "I/O error")``. Every other call runs
    the real method. Only this object is patched (an instance attribute shadows the
    class method), so calls the object makes on itself are intercepted too, e.g.
    ``flaky_calls(monkeypatch, store, "append", range(3, 7),
    match=lambda key, *a, **k: key == "gaugeA/p")``."""
    fault = CallFault()
    nums = _numbers(fail_on)
    real = getattr(obj, name)
    make = exc if exc is not None else _io_error

    def wrapper(*args, **kwargs):
        if match is None or match(*args, **kwargs):
            with fault._lock:
                fault.calls += 1
                fail = fault.calls in nums
                if fail:
                    fault.raised.append(fault.calls)
            if fail:
                raise make()
        return real(*args, **kwargs)

    monkeypatch.setattr(obj, name, wrapper)
    return fault


# -- sync transport ------------------------------------------------------------
class FlakyTransport:
    """Wraps a sync transport (``state()`` / ``push(...)`` / optional
    ``finalize``); the pushes numbered in ``fail_on`` (1-based over the wrapper's
    life; an int or an iterable) raise ``ConnectionError``:

    - ``mode="before"``: the push is not applied (the request never reached the hub).
    - ``mode="after"``: the push is applied, then raises (the hub applied it and the
      ack was lost).
    - ``mode="late"``: the push is not applied now; it is applied right after the
      next ``state()`` call has read the lengths, which models a hub that finishes a
      timed-out apply behind the client's back. An exception from that late apply
      (e.g. a hub refusing a stale offset) is kept in ``late_errors``, not raised:
      nobody is waiting for it.

    Pushes are forwarded with their full arguments, so the wrapper follows changes to
    the push signature. ``pushes`` counts every push and ``failed`` lists the numbers
    that raised. Any other attribute is the inner transport's.
    """

    MODES = ("before", "after", "late")

    def __init__(self, inner, fail_on=3, mode: str = "before"):
        if mode not in self.MODES:
            raise ValueError(f"mode must be one of {self.MODES}, not {mode!r}")
        self.inner = inner
        self.fail_on = _numbers(fail_on)
        self.mode = mode
        self.pushes = 0
        self.failed: list = []
        self.late_errors: list = []
        self._late: list = []                    # (args, kwargs) awaiting the late apply

    def state(self):
        st = self.inner.state()
        late, self._late = self._late, []
        for args, kwargs in late:
            try:
                self.inner.push(*args, **kwargs)
            except Exception as e:              # noqa: BLE001 — recorded for the test
                self.late_errors.append(e)
        return st

    def push(self, *args, **kwargs):
        self.pushes += 1
        n = self.pushes
        if n not in self.fail_on:
            return self.inner.push(*args, **kwargs)
        self.failed.append(n)
        if self.mode == "after":
            self.inner.push(*args, **kwargs)
        elif self.mode == "late":
            self._late.append((args, kwargs))
        raise ConnectionError(f"injected failure on push #{n} (mode={self.mode})")

    def __getattr__(self, name):
        if name == "inner":                      # not set yet: no recursion
            raise AttributeError(name)
        return getattr(self.inner, name)
