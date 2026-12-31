"""DeviceManager — background discovery + available/active device state. The work
it runs on a device goes through that device's ordered lane (core.devicelane)."""

from __future__ import annotations

import faulthandler
import logging
import math
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from functools import partial
from typing import Optional, Sequence

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import
from qtpy.QtCore import QObject, QThread, Signal

from .device import Device, DeviceDescriptor, SinkKind, sink_schema_errors
from .serial_arbiter import connect_wanted, port_scan
from .serial_connect import port_busy
from .devicelane import (FAILED, MERGE_NONE, MERGE_SETPOINT, MERGE_TAIL, DeviceLane,
                         LaneOp)
from .identity import DeviceRegistry, Fingerprint, names_only_a_port
from .secretstore import SecretStore

log = logging.getLogger("manager")

# A failed device op (device_op_failed) is logged and signalled at most once per
# FAIL_REPEAT_S seconds for the same (instance_id, what, error); the repeats in
# between are counted and the next report says how many were suppressed.
FAIL_REPEAT_S = 5.0
_FAIL_SEEN_MAX = 256       # prune the throttle table when it holds more than this…
_FAIL_SEEN_TTL_S = 60.0    # …dropping the entries last reported longer ago than this

# How long write_sync / set_option_sync wait for their op on the device's lane before
# they give up (DeviceLane.run_sync: withdrawn if not started — 'not applied' — else
# 'still executing, may yet apply'). A caller's ttl can only shorten it.
SYNC_TIMEOUT_S = 60.0


def _write_confirmed(device, sink_id: str, value) -> None:
    """A lane op's sink write: device.write_confirmed (BaseDevice; it returns once the
    value is applied, e.g. a QMS 200 control once the instrument ACKed it, and raises
    when it was not), or device.write for a duck-typed device without it."""
    confirm = getattr(device, "write_confirmed", None)
    (confirm if confirm is not None else device.write)(sink_id, value)


def _note_op_error(device, key: str, error: Optional[str]) -> None:
    """device.note_op_error(key, error) when the device has it (a BaseDevice); a
    duck-typed device without it is left alone."""
    note = getattr(device, "note_op_error", None)
    if note is not None:
        note(key, error)


def _port_scoped(fp: Fingerprint, instance_id: str) -> Fingerprint:
    """The fingerprint a device is onboarded under when another active device already
    holds its own (DeviceManager._onboard)."""
    return Fingerprint(fp.driver, f"{fp.hardware_id}#{instance_id}")


def _legacy_fingerprints(fp: Fingerprint, device) -> tuple:
    """The fingerprints of the hardware ids an older driver built for the device."""
    return tuple(Fingerprint(fp.driver, h)
                 for h in getattr(device, "legacy_hardware_ids", ()) or ())


def _identity_fingerprints(registry: DeviceRegistry, instance_id: str, device) -> tuple:
    """The registry fingerprints a discovered (not yet onboarded) device would take
    its uuid from (DeviceManager._onboard): its port-scoped one when the registry
    holds it, else its own, plus its legacy ones while its own has no record (one of
    those would be re-keyed to it)."""
    fp = getattr(device, "fingerprint", None)
    if fp is None:
        return ()
    scoped = _port_scoped(fp, instance_id)
    if registry.uuid_for(scoped) is not None:
        return (scoped,)
    if registry.uuid_for(fp) is not None:
        return (fp,)
    return (fp,) + _legacy_fingerprints(fp, device)


def _port_of(device) -> str:
    """The port a device's interface names ("COM5"), "" when it names none."""
    interface = device.describe().interface
    return str((getattr(interface, "params", None) or {}).get("port") or "")


def _scoped_from(entry: dict, fp: Fingerprint) -> bool:
    """Whether a session entry's hardware id is the port-scoped form (_port_scoped) of
    ``fp``'s: the bench that saved it had two devices with that hardware id."""
    return (entry.get("driver") == fp.driver
            and str(entry.get("hardware_id") or "").startswith(f"{fp.hardware_id}#"))


def _left_off_name(fp: Fingerprint, entry: dict) -> str:
    """How devices_left_off names a session entry: "TPG 256 A (COM3)"."""
    name = entry.get("friendly") or fp.driver
    port = re.search(r"(COM\d+|/dev/[\w./-]+)$", fp.hardware_id, re.IGNORECASE)
    return f"{name} ({port[1]})" if port else str(name)


@dataclass(eq=False)
class _ConfigOp(LaneOp):
    """A config op (option change, connection check). It may run on the shared lane of
    the devices that are not active, which has no device, so it names its own for a
    failure report (_on_op_result)."""

    instance_id: Optional[str] = None


# A driver whose discover() takes at least this long is logged at INFO — on the first
# pass each serial driver probes every port that is not its instrument, with a read
# timeout per try (roadmap v1 item 6: discovery latency on Windows).
_SLOW_DISCOVER_S = 1.0
_SLOW_PASS_S = 3.0


def _discovery_pass(drivers, previous: dict, stop, emit, failed,
                    clock=time.monotonic) -> dict:
    """One discovery pass over ``drivers``, publishing as it goes.

    After EACH driver, ``emit`` gets the cumulative list: this pass's devices for the
    drivers scanned so far plus the PREVIOUS pass's for those not yet scanned. The
    cheap drivers (sims, cameras) thus show up at once instead of after the slowest
    serial probe, and a device a slow driver found last pass never drops out of the
    list while that driver is still probing. An emit is skipped when the instance
    ids are unchanged since the last one — except the pass's final emit, which
    always happens: the manager relies on one merge per pass (a device the user
    removed returns to Available through it). ``stop`` set between drivers ends the
    pass with what was emitted so far; a driver that raises keeps its previous
    devices and is reported through ``failed``. Returns this pass's per-driver
    results, to be passed back in as ``previous``. Qt-free; _DiscoveryWorker is the
    QThread around it."""
    results: dict = {}
    if not drivers:
        emit([])
        return results
    last_ids = None
    for i, drv in enumerate(drivers):
        if stop.is_set():
            return previous
        t0 = clock()
        try:
            results[drv] = list(drv.discover())
        except Exception:  # noqa: BLE001  # silent-ok: failed() is _DiscoveryWorker._discover_failed, a rate-limited WARNING with exc_info
            failed(drv)
            results[drv] = list(previous.get(drv, ()))
        dt = clock() - t0
        name = getattr(drv, "__name__", repr(drv))
        if dt >= _SLOW_DISCOVER_S:
            log.info("discovery: %s took %.1f s", name, dt)
        else:
            log.debug("discovery: %s took %.2f s", name, dt)
        found = [d for d2 in drivers for d in results.get(d2, previous.get(d2, ()))]
        ids = tuple(d.instance_id for d in found)
        if (ids != last_ids or i == len(drivers) - 1) and not stop.is_set():
            emit(found)
            last_ids = ids
    return results


class _DiscoveryWorker(QThread):
    """The background discovery loop: scan every driver, emit what was found, sleep
    ``interval`` seconds, repeat until stopped.

    The stop flag is a ``threading.Event`` that only :meth:`start` clears (on the
    calling thread, BEFORE the OS thread exists) and only :meth:`stop` sets; run()
    never re-arms it. So a stop() that lands before run() has begun still ends the
    loop. (run() used to set its own running flag True on entry, which undid such
    an early stop: the worker spun forever and the exit reaper hung on it.)"""

    found = Signal(list)  # list[Device]

    def __init__(self, drivers: Sequence[type[Device]], interval: float, parent=None):
        super().__init__(parent)
        self._drivers = list(drivers)
        self._interval = interval
        self._stop_evt = threading.Event()
        self._discover_failures: dict[str, int] = {}   # per driver, worker thread only

    def start(self, *args, **kwargs) -> None:
        self._stop_evt.clear()          # re-arm HERE, never in run()
        super().start(*args, **kwargs)

    def stop(self) -> None:
        self._stop_evt.set()

    def run(self) -> None:
        stop = self._stop_evt
        previous: dict = {}
        while not stop.is_set():
            t0 = time.monotonic()
            with port_scan():               # one serial-port enumeration per pass
                previous = _discovery_pass(self._drivers, previous, stop,
                                           self.found.emit, self._discover_failed)
            if stop.is_set():
                return
            dt = time.monotonic() - t0
            if dt >= _SLOW_PASS_S:          # the first pass on a box with many ports
                log.info("discovery pass took %.1f s", dt)
            stop.wait(self._interval)       # wakes at once on stop()

    def _discover_failed(self, drv) -> None:
        """Log a discover() failure (call from the except block, for exc_info).
        Rate-limited per driver to the first 3 and every 100th failure: a driver
        that fails on every ~2 s scan would otherwise flood the log."""
        name = getattr(drv, "__name__", repr(drv))
        n = self._discover_failures[name] = self._discover_failures.get(name, 0) + 1
        if n <= 3 or n % 100 == 0:
            log.warning("discover() failed for driver %s (failure #%d)", name, n,
                        exc_info=True)


# Threads that outlived shutdown's bounded waits (a probe hung on a dead serial
# port, a cloud call mid-timeout): the discovery QThread, or a device lane's Python
# thread. Destroying a RUNNING QThread is a qFatal abort ("QThread: Destroyed while
# thread is still running") — the app "crashed on exit" whenever a device call ran
# long; a lane thread is a daemon, which the interpreter would cut off mid-I/O. Parked
# threads are kept here and reaped at interpreter exit (a QThread waited, a Python
# thread joined). Only DeviceManager.stop() parks, after its own bounded waits on the
# device work, so the reap (and any forced exit) always comes after stop() has waited
# that work out. The reap is BOUNDED: _REAP_TIMEOUT_S seconds in total (env
# FERRODAC_REAP_TIMEOUT_S, a finite number >= 0, default 15) across all parked threads,
# each wait() call clamped to _MAX_WAIT_MS (each join() to threading.TIMEOUT_MAX). If
# any is still running after that, the reaper logs the stuck threads, dumps every
# thread's traceback (faulthandler, to the crash log ferrodac.diagnostics keeps open,
# else to stderr; the windowed build has no stderr), flushes logging and force-exits
# the process with exit code 3
# (_EXIT_REAP_FORCED: forced exit, a parked thread did not finish) rather than
# hanging forever or aborting in Qt.
_parked: list = []

_REAP_TIMEOUT_DEFAULT_S = 15.0
# Per-call cap for QThread.wait(unsigned long), which is 32 bit on Windows: a larger
# value raises OverflowError, the reaper's except swallows it, and the still-running
# thread would count as finished (then Qt aborts on it at exit).
_MAX_WAIT_MS = 2**31 - 1


def _reap_timeout_from_env() -> float:
    """FERRODAC_REAP_TIMEOUT_S as seconds: only a finite value >= 0 is accepted;
    anything else (unset, not a number, inf, nan, negative) gives the 15 s default.
    A non-finite budget would make the reaper itself raise at exit, which ends in the
    very Qt abort ("QThread: Destroyed while thread is still running") it prevents."""
    try:
        v = float(os.environ.get("FERRODAC_REAP_TIMEOUT_S", _REAP_TIMEOUT_DEFAULT_S))
    except ValueError:
        return _REAP_TIMEOUT_DEFAULT_S
    return v if math.isfinite(v) and v >= 0 else _REAP_TIMEOUT_DEFAULT_S


_REAP_TIMEOUT_S = _reap_timeout_from_env()

_EXIT_REAP_FORCED = 3   # process exit code: forced exit, parked thread did not finish

# How long a device's connect waits, in all, for the lanes of earlier objects under
# its instance_id (a removed or replaced instance) to drain and close, i.e. for
# their disconnect to release the port. It then connects anyway, with a warning.
RETIRE_WAIT_S = 10.0

# A connect that fails because its port is busy (serial_connect.port_busy: a discovery
# probe still in it, a handle Windows has not freed yet, another program) is tried
# again after each of these delays before the failure is reported: ~12 s in all, each
# try itself waiting up to serial_arbiter.CONNECT_CLAIM_WAIT_S for the port's claim.
# With those waits 32.75 s, twice what the slowest probe in flight holds a port (QMS 200:
# 7.95 s at each of two baud rates, under one claim), and no other probe starts there
# meanwhile (serial_arbiter.connect_wanted). Any other failure is reported at once.
CONNECT_BUSY_RETRY_S = (0.25, 0.5, 1.0, 2.0, 4.0, 4.0)
_BACKOFF_POLL_S = 0.05     # how often a backoff looks whether the device was removed


def _park_thread(t) -> None:
    """Keep ``t`` for the exit reaper: a QThread (dropped again when it finishes) or
    a threading.Thread, i.e. a device lane's (the reaper just joins it)."""
    log.warning("thread %s outlived shutdown — parked for exit reaping", t)
    _parked.append(t)
    if not isinstance(t, threading.Thread):
        t.finished.connect(lambda t=t: _parked.remove(t) if t in _parked else None)


def _reap_parked() -> None:
    """atexit: wait for the parked threads within one shared _REAP_TIMEOUT_S budget
    (a QThread's wait() call at most _MAX_WAIT_MS, a threading.Thread joined); if any
    is still running, log it, dump all tracebacks (crash log, else stderr) and
    os._exit(3)."""
    if not _parked:
        return
    deadline = time.monotonic() + _REAP_TIMEOUT_S
    stuck = []
    for t in list(_parked):
        left_s = max(0.0, deadline - time.monotonic())
        try:
            if isinstance(t, threading.Thread):
                t.join(min(left_s, threading.TIMEOUT_MAX))
                finished = not t.is_alive()
            else:
                finished = t.wait(min(int(left_s * 1000), _MAX_WAIT_MS))
            if not finished:
                stuck.append(t)
        except Exception:                # noqa: BLE001 — never block exit on a broken thread
            pass
    if not stuck:
        return
    log.error("exit: %d parked thread(s) still running after the %.1f s reap budget, "
              "forcing exit with code %d: %s", len(stuck), _REAP_TIMEOUT_S,
              _EXIT_REAP_FORCED, ", ".join(repr(t) for t in stuck))
    # The windowed build (console=False) has sys.stderr None: dump to the crash log
    # diagnostics keeps open, if it was installed (looked up, not imported: core does
    # not depend on diagnostics), else to stderr.
    dump_to = getattr(sys.modules.get("ferrodac.diagnostics"), "_crash_file", None) \
        or sys.stderr
    try:
        faulthandler.dump_traceback(file=dump_to, all_threads=True)
    except Exception:                    # noqa: BLE001 — no crash log and no stderr
        pass
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:                # noqa: BLE001
            pass
    os._exit(_EXIT_REAP_FORCED)


import atexit  # noqa: E402  (module tail: the reaper must outlive every manager)

atexit.register(_reap_parked)


class DeviceManager(QObject):
    available_changed = Signal()
    active_changed = Signal()
    provenance_changed = Signal()   # a device's σ model (or other provenance) changed
    device_added = Signal(str)      # a device the USER just added (instance_id) — NOT a
    #                                 discovery/session re-add; the UI auto-curates its
    #                                 channels into the active project (never on restore)
    device_tag = Signal(object)     # a device raised a tag (Marker) — alarm / event /
    #                                 gas-detected (DESIGN §7.3). Fired from a device's
    #                                 poll thread; the app connects it with a QueuedConnection.
    device_prompt = Signal(object, object)  # a device raised an operator REQUEST — carries
    #                                 (Prompt, on_response). The request/response analogue of
    #                                 device_tag (core.interaction); same poll-thread → GUI
    #                                 QueuedConnection marshalling.
    device_removed = Signal(object)  # a device was REMOVED (user remove) — carries its
    #                                 (uuid, instance_id). The app withdraws that device's
    #                                 open prompts so none linger with a dead-driver callback.
    device_prompt_withdrawn = Signal(str)  # a device RESOLVED one of its own prompts (its
    #                                 front panel / another transport, by prompt id) — the app
    #                                 retires it from the inbox, no answer (core.interaction).
    device_op_failed = Signal(str, str, str)  # (instance_id, what, message): a device op
    #                                 failed — what is 'write <sink>', 'option <key>',
    #                                 'connect', 'restore', 'check' or 'disconnect'. Emitted
    #                                 on the GUI thread, already logged, at most once per
    #                                 FAIL_REPEAT_S for the same failure (_report_failure).
    _op_failed = Signal(str, str, str)  # internal: an inline *_sync verb's failure (an
    #                                 available-only device's set_option_sync), queued from
    #                                 its raw worker thread to _report_failure on the GUI thread
    _op_result = Signal(object, object)  # internal: (DeviceLane, LaneOp | None) — a lane op
    #                                 finished (or the lane closed); queued to the GUI thread
    saved_outputs_pending = Signal(str)  # a session restore REMEMBERED a device's saved sink
    #                                 values (instance_id). They are never written on restore;
    #                                 the UI lists the ones that differ (saved_outputs) and
    #                                 writes them only on an explicit apply_saved_outputs.
    devices_left_off = Signal(object)   # request_devices left these devices of a session
    #                                 or layout off: [(name with its port, runs here under
    #                                 this machine's own uuid, the session's uuid, this
    #                                 machine has a uuid for it already), ...]. Their
    #                                 hardware id names only the port, and the instrument
    #                                 there may be another one (DESIGN §6.1).
    _marshal = Signal(object)       # internal: re-emit a bare Signal on the manager's own
    #                                 (GUI) thread. The *_sync verbs run on RAW worker
    #                                 threads (agent asyncio.to_thread / localapi anyio) —
    #                                 emitting the public signals there leaves receivers'
    #                                 AutoConnection to classify the foreign thread, the
    #                                 exact hazard the hubclient discipline forces
    #                                 QueuedConnection everywhere else to avoid.

    def __init__(
        self,
        drivers: Sequence[type[Device]],
        scan_interval: float = 2.0,
        engine=None,
        registry: DeviceRegistry | None = None,
        parent=None,
        secrets: SecretStore | None = None,
    ):
        super().__init__(parent)
        # The manager's own (GUI) thread, the one that built it (it is never moved).
        # _emit_gui compares thread idents, not self.thread(): PySide ties the QThread
        # wrapper that call returns to this manager, and managers freed together by
        # the cyclic GC were seen to delete the GUI thread's QThread object with it
        # (Qt's next plugin load then segfaults).
        self._home_ident = threading.get_ident()
        self._discoverable = [d for d in drivers if getattr(d, "discoverable", False)]
        self._driver_types = {getattr(d, "driver", None): d for d in drivers}
        self._available: dict[str, Device] = {}
        self._active: dict[str, Device] = {}
        # One ordered lane per device (core.devicelane), keyed by instance_id. A
        # removed device's lane (_retire), and one replaced by a new device object
        # under the same id, leaves _lanes and drains in _retiring until it reports
        # closed; a connect under that id waits for it first (_connect_and_stream).
        # Available-only devices share _misc_lane.
        self._lanes: dict[str, DeviceLane] = {}
        self._retiring: dict[str, list[DeviceLane]] = {}
        self._lanes_lock = threading.Lock()
        self._misc_lane = DeviceLane(None, self._deliver, name="misc")
        # Set by stop() (under _lanes_lock): from then on _lane_for hands out the
        # closed shared lane, so any op submitted later comes back cancelled.
        self._stopped = False
        self._engine = engine
        self._registry = registry if registry is not None else DeviceRegistry()
        # secret-kind option values (auth keys) live here, never in a session: the
        # per-machine 0600 store main() passes, else an in-memory one
        self._secrets = secrets if secrets is not None else SecretStore()
        self._pending: dict[str, dict] = {}     # local uuid -> desired config (restore)
        # saved sink values a restore remembered but did NOT write, keyed by the device's
        # uuid (or 'iid:'+instance_id without one): {key: {sink_id: saved value}}
        self._saved_outputs: dict[str, dict] = {}
        self._resolving = False
        self._last_scan: set | None = None      # last discovery result (log on CHANGE only)
        # failure-report throttle (GUI thread only): (iid, what, error) ->
        # [monotonic time last reported, repeats suppressed since]
        self._fail_seen: dict[tuple, list] = {}

        self._scan = _DiscoveryWorker(self._discoverable, scan_interval)
        self._scan.found.connect(self._merge_found)
        self.available_changed.connect(self._try_resolve)
        self.active_changed.connect(self._try_resolve)
        # the trampoline is EXPLICITLY queued: the emit may come from a raw worker
        # thread, the re-emit always runs on the manager's own (GUI) thread.
        from qtpy.QtCore import Qt as _Qt
        self._marshal.connect(lambda sig: sig.emit(), _Qt.QueuedConnection)
        self._op_result.connect(self._on_op_result, _Qt.QueuedConnection)
        self._op_failed.connect(self._report_failure, _Qt.QueuedConnection)

    def _emit_gui(self, sig) -> None:
        """Emit a public signal FROM ANY THREAD, delivered on the manager's own
        thread. On the manager's thread (``_home_ident``) it's a plain synchronous
        emit (no timing change for local callers); from a foreign thread it
        trampolines through the queued ``_marshal`` — the inline *_sync verbs' road
        home (see _marshal; write_sync and an active device's set_option_sync run on
        its lane, whose results come home through _op_result instead)."""
        if threading.get_ident() == self._home_ident:
            sig.emit()
        else:
            self._marshal.emit(sig)

    # -- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        if self._discoverable and not self._scan.isRunning():
            # GUI-thread setup BEFORE the worker scans: a driver may need to touch
            # thread-affine Qt subsystems (e.g. the camera brings up Qt Multimedia
            # here, not on the discovery worker — see CameraDevice.prepare_discovery).
            for drv in self._discoverable:
                prep = getattr(drv, "prepare_discovery", None)
                if prep is not None:
                    try:
                        prep()
                    except Exception:            # noqa: BLE001
                        log.exception("prepare_discovery failed: %s", drv)
            self._scan.start()

    def stop(self) -> None:
        """Shut down: stop discovery, close the shared lane, then retire every active
        device (_retire: on its own lane, the work it already holds, then stop +
        disconnect; no device call runs on this thread). _active is left as it is and
        nothing is emitted. From here on no lane runs device work: a later write,
        option change, check, restore or connect comes back cancelled ('device
        removed'), and remove() no longer disconnects (_lane_for, remove). Each lane
        then gets at most 2 s to drain; one still busy after that is a wedged device
        call, whose thread is parked for the exit reaper rather than cut off mid-I/O.
        A second call only joins again. A device registry whose last save failed is
        saved once more first."""
        self._registry.save_pending()
        self._scan.stop()
        if not self._scan.wait(3000):
            _park_thread(self._scan)     # still probing — never destroy a running QThread
        self._misc_lane.close()          # closed before _lane_for starts handing it out
        with self._lanes_lock:
            first, self._stopped = not self._stopped, True
        for d in list(self._active.values()) if first else ():
            try:
                self._retire(d)
            except Exception:            # noqa: BLE001 — one device must not block exit
                log.exception("stop: retiring %s failed", getattr(d, "instance_id", d))
        with self._lanes_lock:
            lanes = [lane for old in self._retiring.values() for lane in old]
            leftover = list(self._lanes.values())    # lanes of no active device
        for lane in leftover:
            lane.close()
        for lane in lanes + leftover + [self._misc_lane]:
            t = lane.thread
            if not lane.join(2.0) and t is not None:
                _park_thread(t)

    # -- discovery merge -----------------------------------------------------
    def _merge_found(self, found: list) -> None:
        seen = {d.instance_id for d in found}
        if seen != self._last_scan:              # a ~2 s steady-state scan is not news:
            log.info("discovery found %d device(s): %s", len(found),   # log only when a
                     ", ".join(d.instance_id for d in found) or "—")   # device appears
            self._last_scan = set(seen)                                # or vanishes
        changed = False
        for d in found:
            iid = d.instance_id
            if iid in self._active or iid in self._available:
                continue
            self._available[iid] = d
            changed = True
        for iid in list(self._available):
            if iid not in seen:
                del self._available[iid]
                changed = True
        if changed:
            self.available_changed.emit()

    # -- user actions --------------------------------------------------------
    def _wire_tags(self, device) -> None:
        """Give the device its platform-INJECTED device→app channels, so a driver needs
        zero per-device plumbing: the device→tag emitter (DESIGN §7.3) and the
        device→app→device request/response channel (core.interaction). The device fires
        both on its poll/reader thread; the app connects ``device_tag`` / ``device_prompt``
        with a QueuedConnection to marshal them onto the GUI thread."""
        if hasattr(device, "set_tag_sink"):
            device.set_tag_sink(self.device_tag.emit)
        if hasattr(device, "set_prompt_sink"):
            device.set_prompt_sink(self.device_prompt.emit)
        if hasattr(device, "set_prompt_withdraw_sink"):
            device.set_prompt_withdraw_sink(self.device_prompt_withdrawn.emit)

    def _onboard(self, device) -> str:
        """The uuid for a device being added (minted on its first onboarding).

        A device's fingerprint is meant to name ONE instrument, but a driver cannot
        always tell two apart: on Linux every port of a multi-port USB adapter reports
        the adapter's serial. Two active devices with one uuid would mix their data,
        and a remote command for it would reach whichever was found first
        (instance_for_uuid). So when the uuid registered for the fingerprint is
        already held by another active device, a warning is logged and this one is
        registered under the port-scoped fingerprint ``<hardware_id>#<instance_id>``
        instead (a fresh uuid the first time). A device whose port-scoped fingerprint
        the registry already holds is onboarded under it straight away, whichever
        device is added first. Either way the device's ``fingerprint`` then returns
        it (``_fingerprint_override``), so sessions and the restore resolver carry it.

        The device's ``legacy_hardware_ids`` (ids an older driver built for it) are
        passed as aliases: an old record not held by an active device is re-keyed to
        the current fingerprint and keeps its uuid (DeviceRegistry.register)."""
        fp = device.fingerprint
        iid = device.instance_id
        scoped = _port_scoped(fp, iid)
        uid = self._registry.uuid_for(scoped)
        if uid is None:
            uid = self._registry.register(
                fp, friendly=device.name, aliases=_legacy_fingerprints(fp, device),
                is_active=lambda u: self.instance_for_uuid(u) is not None)
            holder = self.instance_for_uuid(uid)
            if holder is None or holder == iid:
                return uid
            log.warning("%s: its fingerprint %s is already held by the active device "
                        "%s; onboarding it under %s", iid, fp.key, holder, scoped.key)
            uid = self._registry.register(scoped, friendly=device.name)
        device._fingerprint_override = scoped
        return uid

    def _apply_user_name(self, device, uid: str) -> None:
        """Give a device being added the name a user set for it on this machine
        (the registry's, see rename) — before anything announces it, so its port
        labels and provenance carry that name from the start. A driver's default
        name stays when there is none."""
        name = self._registry.user_friendly(uid)
        if name and name != device.name and hasattr(device, "set_name"):
            device.set_name(name)

    def _check_sink_schema(self, device) -> None:
        """The sink-schema check run when a device is registered (both add paths):
        one clear ERROR per declared sink whose params are not a tuple/list of
        Param items (core.device.sink_schema_errors), naming the device and the fix. It does not
        refuse the device or raise; the workspace port rebuild and the hub agent each
        skip a descriptor they cannot build or convert, so one malformed driver
        cannot take the other devices' ports or hub announce down with it."""
        try:
            problems = sink_schema_errors(device.describe().sinks)
        except Exception:                   # noqa: BLE001 — a check must not block an add
            log.exception("%s: could not check its sink schema", device.instance_id)
            return
        for msg in problems:
            log.error("%s (driver %r): malformed sink schema: %s",
                      device.instance_id, getattr(device, "driver", "?"), msg)

    def add(self, instance_id: str, *, user: bool = False) -> None:
        """Activate a device. ``user=True`` marks an explicit user add (the Devices
        panel) vs. an automatic discovery/session re-add (``_try_resolve``) — only the
        former emits ``device_added`` so the UI auto-curates channels without doing it
        on every restart/reconnect. A malformed sink schema is logged
        (_check_sink_schema), not refused."""
        device = self._available.pop(instance_id, None)
        if device is None:
            return
        # Onboard: assign the device's stable UUID before it starts streaming, so
        # every Reading is keyed by the data-plane identity from the first sample.
        if hasattr(device, "fingerprint") and device.uuid is None:
            uid = self._onboard(device)
            device.set_uuid(uid)
            self._apply_user_name(device, uid)
        self._check_sink_schema(device)
        self._active[instance_id] = device
        self._wire_tags(device)
        if hasattr(device, "mark_connecting"):
            device.mark_connecting()
        self.available_changed.emit()
        self.active_changed.emit()
        if user:
            self.device_added.emit(instance_id)
        self._submit_connect(device)

    def add_user_device(self, device, *, user: bool = True) -> None:
        """Activate a device the APP minted itself (a Python device, or any
        discoverable=False driver) — one that never came from a discovery scan. Mirrors
        add() but injects the live object straight into _active instead of pulling it
        from _available: the discovery worker OWNS _available and purges any entry its
        scan didn't re-report, so a non-discovered device parked there would vanish on
        the next tick. It must go straight to _active. user=True (an explicit mint) emits
        device_added so the UI auto-curates its channels; pass user=False for a startup
        restore (re-minting saved defs), which must NOT auto-curate."""
        iid = device.instance_id
        if iid in self._active:
            return
        if hasattr(device, "fingerprint") and device.uuid is None:
            uid = self._onboard(device)
            device.set_uuid(uid)
            self._apply_user_name(device, uid)
        self._check_sink_schema(device)
        self._active[iid] = device
        self._wire_tags(device)
        if hasattr(device, "mark_connecting"):
            device.mark_connecting()
        self.active_changed.emit()          # _available untouched → no available_changed
        if user:
            self.device_added.emit(iid)
        self._submit_connect(device)

    def remove(self, instance_id: str) -> None:
        device = self._active.pop(instance_id, None)
        if device is None:
            return
        self.active_changed.emit()
        # Retire any operator REQUESTS this device left open, so they can't linger in the
        # inbox with a callback into a driver we're about to disconnect (core.interaction).
        self.device_removed.emit((getattr(device, "uuid", None), instance_id))
        # A user-minted device (Python device) persists its definition so it survives a
        # restart; an explicit user remove must drop that def too, else it'd be re-minted
        # on the next launch. on_forget() is the device's own cleanup hook — absent (a
        # no-op) on hardware drivers. remove() is ALWAYS user-initiated (never a transient
        # "device lost"), so forgetting the def here is safe.
        forget = getattr(device, "on_forget", None)
        if forget is not None:
            try:
                forget()
            except Exception:               # noqa: BLE001 — cleanup must not block removal
                log.exception("on_forget failed for %s", instance_id)
        if not self._stopped:               # after stop() it was retired there already
            self._retire(device)

    # -- per-device lifecycle (on the device's lane) -----------------------------
    # A device's lane carries its lifecycle: 'new', then 'connecting' and 'active'
    # (or 'failed') in _connect_and_stream, 'stopping' once _retire has run, and
    # 'closed' when the retired lane has drained (core.devicelane).
    def _submit_connect(self, device) -> None:
        """Queue the device's connect + stream on its lane (active_changed when done,
        see _on_op_result). The op first waits for the lanes still retiring under the
        same instance_id (snapshot now)."""
        lane = self._lane_for(device)
        with self._lanes_lock:
            prior = list(self._retiring.get(device.instance_id, ()))
        lane.submit(LaneOp("connect",
                           run=partial(self._connect_and_stream, lane, device, prior)))

    def _connect_and_stream(self, lane: DeviceLane, device, prior, _op) -> None:
        """A connect op, on the device's lane. Waits until every lane in ``prior``
        (earlier objects under this instance_id) has closed, i.e. their disconnect has
        released the port; after RETIRE_WAIT_S in all it logs a warning and goes on.
        If the device was removed meanwhile (``lane.stop_requested``) it never
        connects: the work queued behind it is cancelled (none of it could apply to a
        device that never connected; the disconnect alone still runs) and it returns.
        Otherwise it connects (lifecycle 'connecting'; 'failed' and re-raised on an
        error) and starts streaming ('active'). A connect that fails because the port is
        busy (port_busy) is tried again after each CONNECT_BUSY_RETRY_S delay, logged at
        INFO, the device shown connecting meanwhile; only the last failure is raised. From
        the first try to the last no new discovery probe starts on the device's port, not
        in the pauses either (connect_wanted). A
        removal during such a backoff ends it like a removal before the connect. A
        removal during the connect skips the streaming; the work queued behind this op,
        then the disconnect, run as usual."""
        deadline = time.monotonic() + RETIRE_WAIT_S
        for old in prior:
            if not old.closed_event.wait(max(0.0, deadline - time.monotonic())):
                log.warning("%s: the previous instance still holds the device after "
                            "%.0f s; connecting anyway", lane.name, RETIRE_WAIT_S)
        if lane.stop_requested:          # removed before the connect began (_retire)
            lane.cancel(lambda o: o.kind != "disconnect")
            return
        lane.lifecycle = "connecting"
        retries = len(CONNECT_BUSY_RETRY_S)
        with connect_wanted(_port_of(device)):       # ends with the loop, whatever ends it
            for attempt in range(retries + 1):
                try:
                    device.connect()
                    break
                except Exception as exc:
                    if attempt == retries or lane.stop_requested or not port_busy(exc):
                        lane.lifecycle = "failed"
                        raise
                    delay = CONNECT_BUSY_RETRY_S[attempt]
                    log.info("%s: port busy, retry %d/%d in %g s (%s)",
                             lane.name, attempt + 1, retries, delay, exc)
                mark = getattr(device, "mark_connecting", None)
                if mark is not None:
                    mark()               # still connecting, not failed (yet)
                if self._backoff(lane, delay):
                    lane.cancel(lambda o: o.kind != "disconnect")
                    return               # removed during the backoff: never connects
        if lane.stop_requested:
            return                       # removed during the connect: never stream
        if self._engine is not None:
            self._engine.start_device(device)
        if not lane.stop_requested:
            lane.lifecycle = "active"

    @staticmethod
    def _backoff(lane: DeviceLane, seconds: float) -> bool:
        """Wait ``seconds`` on the lane thread; True (at once) when the device is
        removed meanwhile (``lane.stop_requested``)."""
        deadline = time.monotonic() + seconds
        while not lane.stop_requested:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(_BACKOFF_POLL_S, left))
        return True

    def _stop_and_disconnect(self, device, _op) -> None:
        """A disconnect op, on the device's lane: stop streaming, close the link."""
        if self._engine is not None:
            self._engine.stop_device(device)
        device.disconnect()

    def _retire(self, device) -> None:
        """Stop and disconnect ``device`` on its own lane, then close that lane; it
        drains in _retiring, and a later connect under the same instance_id waits for
        it (_connect_and_stream). The device's lane leaves _lanes; a device that
        never had one gets one for the disconnect. A connect that has not started
        yet is cancelled together with everything queued (none of it could apply to
        a device that never connected; a sync waiter gets 'device removed'). The
        same holds for a connect that is still waiting for an earlier instance under
        this instance_id (or that started just now): it sees ``stop_requested``,
        cancels everything queued but the disconnect and returns without connecting
        (_connect_and_stream). Otherwise the work already queued, writes included,
        runs FIFO before the disconnect, so a commanded safe-off is never dropped.
        Emits nothing."""
        iid = device.instance_id
        with self._lanes_lock:
            lane = self._lanes.get(iid)
            if lane is not None and lane.device is device:
                del self._lanes[iid]
            else:
                lane = DeviceLane(device, self._deliver, name=iid)
            lane.stop_requested = True
            lane.lifecycle = "stopping"
            self._retiring.setdefault(iid, []).append(lane)
        if lane.cancel(lambda o: o.kind == "connect"):
            lane.cancel(lambda o: True)
        lane.submit(LaneOp("disconnect", run=partial(self._stop_and_disconnect, device)))
        lane.close()

    # -- sinks (control) -----------------------------------------------------
    def write(self, instance_id: str, sink_id: str, value=None, silent: bool = False) -> None:
        """Write to a device sink: queued on the device's lane, so this returns at once
        and the writes to one device run in the order issued, on one thread. While
        the device is busy a newer setpoint replaces a pending one for the same sink,
        and a toggle/enum write merges only into the queue's tail (core.devicelane).
        When it has run, active_changed is emitted unless `silent` (high-rate routed
        writes: the UI polls values on tick); see _on_op_result."""
        device = self._active.get(instance_id)
        if device is None:
            return
        self._lane_for(device).submit(self._write_op(device, sink_id, value, silent=silent))

    def write_sync(self, instance_id: str, sink_id: str, value=None, *,
                   ttl: Optional[float] = None) -> "tuple[bool, str]":
        """Synchronous sink write returning (ok, detail): the hub agent's remote command
        path (§5.3; it runs this OFF its loop and Acks the result) and the control
        surface's.

        It runs on the device's lane (DeviceLane.run_sync), in order with the UI and
        routed writes: behind those already queued, ahead of later ones, never merged.
        It waits at most SYNC_TIMEOUT_S, or ``ttl`` seconds (a remote command's time
        to live) when that is shorter: a write that has not started by then is
        withdrawn and never applied ('… not applied' / 'expired, not applied'); one
        already running may yet apply. From the device's own lane thread (a driver or
        script writing inside a write) it runs inline.

        Once it has run, _on_op_result refreshes the views on the GUI thread as for a
        UI write (active_changed, provenance_changed) and reports a failure like one:
        noted on the device (last_error, cleared by the sink's next success), logged
        and signalled (device_op_failed). It blocks: keep it off the GUI thread."""
        device = self._active.get(instance_id)
        if device is None:
            return False, "device not active"
        return self._run_sync(device, self._write_op(device, sink_id, value, sync=True), ttl)

    def _run_sync(self, device, op: LaneOp, ttl: Optional[float]) -> "tuple[bool, str]":
        """Run ``op`` on the device's lane and wait for it (DeviceLane.run_sync), for at
        most SYNC_TIMEOUT_S; a ``ttl`` (seconds from now) becomes the op's deadline."""
        if ttl is not None:
            op.deadline = time.monotonic() + max(0.0, float(ttl))
        return self._lane_for(device).run_sync(op, SYNC_TIMEOUT_S)

    # -- synchronous configure (control plane §5.3, remote SetConfig) ---------
    # The agent runs these OFF its loop and Acks (ok, detail). They emit the same
    # signals as the local config dialog, so the re-announced descriptor carries the
    # new state back to the viewer (the config readback).
    def set_option_sync(self, instance_id: str, key: str, value, *,
                        ttl: Optional[float] = None) -> "tuple[bool, str]":
        """(ok, detail) of a remote option change. On an active device it runs on the
        device's lane like write_sync (in order with the pending writes, waited for at
        most SYNC_TIMEOUT_S / ``ttl``; the new value is in place when this returns) and
        _on_op_result refreshes the views. An available-only device has no lane of its
        own: the option is set inline here. A failure is noted and reported like
        write_sync's ('option:<key>' / 'option <key>')."""
        device = self._active.get(instance_id) or self._available.get(instance_id)
        if device is None or not hasattr(device, "set_option"):
            return False, "device not found"
        if self._active.get(instance_id) is device:
            return self._run_sync(device, LaneOp(
                "option", key=key, value=value, run=partial(self._apply_option, device)),
                ttl)
        try:
            device.set_option(key, value)        # inline (agent is already off-loop)
        except Exception as exc:                 # noqa: BLE001 — reason → Ack
            self._sync_failed(device, instance_id, f"option:{key}", f"option {key}", exc)
            return False, str(exc)
        _note_op_error(device, f"option:{key}", None)
        self._emit_gui(self.active_changed)      # raw worker thread — marshal home
        self._emit_gui(self.available_changed)
        return True, ""

    def _sync_failed(self, device, instance_id: str, key: str, what: str, exc) -> None:
        """An inline *_sync verb failed on its worker thread: note it on the device and
        queue the report (_report_failure) to the GUI thread. (A lane op's failure is
        noted by its run and reported by _on_op_result.)"""
        msg = str(exc) or type(exc).__name__
        _note_op_error(device, key, msg)
        try:
            self._op_failed.emit(instance_id, what, msg)
        except RuntimeError:                     # the manager is already gone (teardown)
            pass

    def set_rate_sync(self, instance_id: str, hz: float) -> "tuple[bool, str]":
        device = self._active.get(instance_id)
        if device is None or not hasattr(device, "set_rate_hz"):
            return False, "device not active or fixed-rate"
        device.set_rate_hz(float(hz))
        self._emit_gui(self.active_changed)      # raw worker thread — marshal home
        return True, ""

    def rename_sync(self, instance_id: str, name: str) -> "tuple[bool, str]":
        device = self._active.get(instance_id) or self._available.get(instance_id)
        if device is None or not hasattr(device, "set_name"):
            return False, "device not found"
        device.set_name(name)
        self._remember_name(device, name)
        self._emit_gui(self.active_changed)      # raw worker thread — marshal home
        self._emit_gui(self.available_changed)
        return True, ""

    def set_rate(self, instance_id: str, hz: float) -> None:
        device = self._active.get(instance_id)
        if device is None or not hasattr(device, "set_rate_hz"):
            return
        device.set_rate_hz(hz)
        self.active_changed.emit()

    def set_option(self, instance_id: str, key: str, value) -> None:
        """Change a device option: queued on the device's lane (the shared one for a
        device that is not active), so this returns at once for every driver (a
        set_option may block on I/O: a serial exchange, a cloud enumeration). Once it
        has run, active_changed and available_changed are emitted on the GUI thread
        (_on_op_result); a failure is noted on the device (_apply_option) and
        reported as 'option <key>'. Device.async_config has no effect here."""
        device = self._active.get(instance_id) or self._available.get(instance_id)
        if device is None or not hasattr(device, "set_option"):
            return
        self._lane_for_config(instance_id, device).submit(
            _ConfigOp("option", key=key, value=value, instance_id=instance_id,
                      run=partial(self._apply_option, device)))

    def check(self, instance_id: str, on_result) -> None:
        """Run a device's connection check OFF the GUI thread, on its lane (the shared
        one for a device that is not active); call ``on_result`` with the CheckResult
        on the GUI thread when done (drives the config GUI's "Check connection"
        button). A check() that raises gives CheckResult(False, 'Check failed:
        <why>')."""
        from .device import CheckResult

        def _done(op):
            if op.state == FAILED:
                on_result(CheckResult(False, f"Check failed: {op.error}"))
            else:
                on_result(op.result or CheckResult(False, "Check failed."))

        device = self._active.get(instance_id) or self._available.get(instance_id)
        if device is None:
            on_result(CheckResult(False, "Device not found."))
            return
        self._lane_for_config(instance_id, device).submit(_ConfigOp(
            "check", instance_id=instance_id, run=lambda _op: device.check(),
            on_done=_done))

    def rename(self, instance_id: str, name: str) -> None:
        """Rename a device. The name is kept per machine in the registry (when the
        device has a uuid), so it survives rediscovery, restarts and project
        switches, and wins over the name a session or layout carries."""
        device = self._active.get(instance_id) or self._available.get(instance_id)
        if device is None or not hasattr(device, "set_name"):
            return
        device.set_name(name)
        self._remember_name(device, name)
        self.active_changed.emit()
        self.available_changed.emit()

    def _remember_name(self, device, name: str) -> None:
        """Store a user's rename as this machine's name for the device (by uuid; a
        device not yet onboarded has none to key it on)."""
        uid = getattr(device, "uuid", None)
        if uid:
            self._registry.set_friendly(uid, name)

    def is_active(self, instance_id: str) -> bool:
        return instance_id in self._active

    # -- resolution (uuid <-> live device) -----------------------------------
    @property
    def registry(self) -> DeviceRegistry:
        return self._registry

    def instance_for_uuid(self, uuid: str) -> str | None:
        """The instance_id of the active device carrying this UUID, if any."""
        # ATOMIC snapshot: called from hub agent worker threads (remote command /
        # configure handlers) while the GUI thread merges discovery into the dict.
        # list() is one C-level op (atomic under the GIL); iterating the live dict
        # could raise RuntimeError('dictionary changed size') into a remote Ack.
        for iid, dev in list(self._active.items()):
            if getattr(dev, "uuid", None) == uuid:
                return iid
        return None

    def available_for_uuid(self, uuid: str) -> str | None:
        """An *available* (not yet active) device that would be onboarded under the
        registry's fingerprint for this UUID — the resolver's local branch. That is
        the device's own fingerprint, its port-scoped one when the registry holds it
        (a device sharing its hardware id with another, see _onboard), or one of its
        legacy hardware ids (_identity_fingerprints)."""
        fp = self._registry.fingerprint_for(uuid)
        if fp is None:
            return None
        for iid, dev in list(self._available.items()):   # snapshot (see instance_for_uuid)
            if fp in _identity_fingerprints(self._registry, iid, dev):
                return iid
        return None

    # -- session restore -----------------------------------------------------
    def export_active(self) -> list[dict]:
        """Serialize active devices (uuid + fingerprint + config) for a session. The
        sink values are saved too, but a restore only offers them (saved_outputs).
        ``friendly_user`` says whether ``friendly`` is a name a user set (it is then
        applied on a machine whose registry has no user-set name for the device).
        Secret-kind options are NOT in the result: each non-empty one is put into the
        per-machine SecretStore instead (a restore re-injects it from there), since
        a session lands in layouts, the hub's project record and git history."""
        out = []
        for iid, dev in list(self._active.items()):
            d = dev.describe()
            fp = dev.fingerprint
            skey = self._saved_key(dev, iid)
            options = {}
            for o in d.options:
                if o.kind == "secret":
                    if o.value is not None and o.value != "":
                        self._secrets.put(skey, o.key, str(o.value))
                    continue
                options[o.key] = o.value
            out.append({
                "uuid": d.uuid, "driver": fp.driver, "hardware_id": fp.hardware_id,
                "friendly": d.name,
                "friendly_user": bool(d.uuid and self._registry.user_friendly(d.uuid)),
                "options": options,
                "rate_hz": d.rate_hz,
                "sink_values": {s.id: s.value for s in d.sinks if s.value is not None},
            })
        return out

    def request_devices(self, entries: list[dict]) -> None:
        """Make these devices (by uuid+fingerprint) active as they appear, then
        apply their saved options and rate (and a user-set name the registry lacks).
        Saved sink values are remembered, never written (see _apply_device_config).
        The resolver's local branch; the hub branch (Phase 2) plugs in here too.

        An entry's uuid is resolved to the LOCAL uuid first: a layout from another
        machine may name a device this machine onboarded under its own uuid, which
        the registry keeps (the foreign uuid only becomes an alias of it).

        An entry whose hardware id names only a port (_names_only_a_port) and whose
        uuid this machine does not know is left off: the instrument on that port here
        may be another one, and under the foreign uuid, or with the entry's options,
        the two would be mixed. Nothing is adopted, aliased or waited for; the user
        adds the device, which records under this machine's own uuid, and
        devices_left_off names it. So is an entry whose hardware id the session holds
        in a port-scoped form too (_scoped_from): two instruments shared that id, and
        adopted for one it would fit the other as well. The machine that saved the
        session knows the uuid from its registry (as it does an alias an older version
        made). When that file was lost, the same happens there: nothing left on disk
        tells that machine from a second one the data folder was copied to, so the uuid
        is not taken back unasked (DESIGN §6.1)."""
        left_off = []
        for e in entries:
            uuid = e.get("uuid")
            if not uuid:
                continue
            fp = Fingerprint(e["driver"], e["hardware_id"] or "")
            if self._registry.resolve(uuid) is None and (
                    self._names_only_a_port(fp)
                    or any(_scoped_from(other, fp) for other in entries)):
                left_off.append(self._leave_off(uuid, fp, e))
                self._tell_apart(fp, e, entries)
                continue
            self._registry.adopt(uuid, fp, e.get("friendly", ""))
            self._pending[self._registry.resolve(uuid) or uuid] = e
        self._try_resolve()
        if left_off:
            self.devices_left_off.emit(left_off)

    def _device_with(self, fp: Fingerprint):
        """The active, else available, device a session entry's fingerprint names
        (its own fingerprint, that one scoped to its port, or a legacy one), or None."""
        for dev in list(self._active.values()) + list(self._available.values()):
            own = getattr(dev, "fingerprint", None)
            if own is not None and (fp in (own, _port_scoped(own, dev.instance_id))
                                    or fp in _legacy_fingerprints(own, dev)):
                return dev
        return None

    def _names_only_a_port(self, fp: Fingerprint) -> bool:
        """Whether an entry's fingerprint says only where its instrument was plugged
        in. The device of that fingerprint knows it from its probe when it is here
        (BaseDevice.port_identity). Else, and for a legacy id, its driver reads the
        hardware id (port_only_id), or the general rule for a driver this machine
        lacks."""
        dev = self._device_with(fp)
        if getattr(dev, "fingerprint", None) == fp:
            return bool(getattr(dev, "port_identity", False))
        cls = self._driver_types.get(fp.driver) if dev is None else type(dev)
        return bool(getattr(cls, "port_only_id", names_only_a_port)(fp.hardware_id))

    def _leave_off(self, uuid: str, fp: Fingerprint, entry: dict) -> tuple:
        """Log that a session entry is left off (request_devices), with the uuid its
        earlier data is under. Returns its item of devices_left_off. A device of that
        fingerprint running here, under this machine's own uuid, is left as it is."""
        dev = self._device_with(fp)
        running = dev is not None and self._active.get(dev.instance_id) is dev
        log.warning("%s is not switched on for the opened session: its hardware id %s "
                    "does not say which instrument it is (only a port, or an id that two "
                    "of them share), and this computer does not know its device id %s%s",
                    entry.get("friendly") or fp.driver, fp.hardware_id, uuid,
                    f" (the device there runs under {getattr(dev, 'uuid', None)})"
                    if running else "")
        return (_left_off_name(fp, entry), running, uuid,
                self._registry.uuid_for(fp) is not None)

    def _tell_apart(self, fp: Fingerprint, entry: dict, entries: list) -> None:
        """A port-scoped entry was left off, but this machine knows the other
        instrument of that hardware id by the session's uuid: its registry is an older
        copy, from before the second one was added. Give the second one a uuid of this
        machine's own now, as _onboard does when both run. Without it the instrument on
        that port would pass for the known one (available_for_uuid, _onboard) and be
        switched on under that one's uuid. Not when the known one itself runs on that
        port."""
        for other in entries:
            uuid = other.get("uuid")
            if not (uuid and self._registry.known(uuid) and _scoped_from(
                    entry, Fingerprint(other["driver"], other["hardware_id"] or ""))):
                continue
            iid = self.instance_for_uuid(uuid)
            if iid is None or not fp.hardware_id.endswith(f"#{iid}"):
                self._registry.register(fp, friendly=entry.get("friendly", ""))

    def _try_resolve(self) -> None:
        if self._resolving or not self._pending:
            return
        self._resolving = True
        try:
            for uuid, entry in list(self._pending.items()):
                inst = self.instance_for_uuid(uuid)
                if inst is not None:
                    self._apply_device_config(inst, entry)
                    self._pending.pop(uuid, None)
                else:
                    avail = self.available_for_uuid(uuid)
                    if avail is not None:
                        self.add(avail)     # config applied on a later resolve pass
        finally:
            self._resolving = False

    def _apply_device_config(self, instance_id: str, entry: dict) -> None:
        """Restore a device's saved options and rate, as one 'restore' op on its lane
        (see apply below: every step is attempted, the failures are reported once).
        Its saved sink values are NOT written: restore (app start, project switch,
        layout open, hub restore) must never actuate an instrument without an
        operator action. They are remembered and announced (saved_outputs_pending);
        apply_saved_outputs writes them.

        Names are per machine: the session's user-set name (``friendly_user``) is
        applied, and stored as this machine's, only when the registry holds no
        user-set name for the device; otherwise the registry's name (applied on
        add) stays.

        Secret-kind options come from the SecretStore: a blank or masked ('***')
        saved secret is ignored (it never clobbers the device's key), and a secret
        the session doesn't carry is injected from the store, after the other
        options. A legacy session that still holds the plaintext is applied as is
        and the value is put into the store; the next export_active leaves it out."""
        device = self._active.get(instance_id)
        if device is None:
            return
        uid = getattr(device, "uuid", None)
        fr = entry.get("friendly")
        if (fr and entry.get("friendly_user") and uid
                and self._registry.user_friendly(uid) is None
                and fr != device.name and hasattr(device, "set_name")):
            device.set_name(fr)
            self._registry.set_friendly(uid, fr)
        options = self._restore_options(device, instance_id, entry.get("options") or {})
        hz = entry.get("rate_hz")

        def apply(_op):
            # Every step is attempted: a failing option does not stop the rest. Each
            # option's outcome is noted on the device like a UI change's
            # (_set_option_noted); the failures are raised together, so the op is
            # reported once, as 'restore' (_on_op_result). Options go through the
            # device's restore_option when it has one (BaseDevice.restore_option).
            errors: list[str] = []
            if hasattr(device, "set_option"):
                for key, value in options.items():
                    try:
                        self._set_option_noted(device, key, value, restore=True)
                    except Exception as exc:        # noqa: BLE001 — collected, raised below
                        errors.append(f"option {key}: {str(exc) or type(exc).__name__}")
            if hz and hasattr(device, "set_rate_hz"):
                try:
                    device.set_rate_hz(hz)
                except Exception as exc:            # noqa: BLE001 — collected, raised below
                    errors.append(f"rate: {str(exc) or type(exc).__name__}")
            if errors:
                raise RuntimeError("; ".join(errors))

        # Always ONE op on the device's lane, FIFO behind its connect, never on the
        # calling (GUI) thread: a set_option can block on I/O (a serial exchange, a
        # cloud enumeration: a Shelly with bad credentials used to freeze the UI ~2 s
        # on every discovery tick). This only submits, so it never raises out of
        # _try_resolve, which drops the entry from _pending right after (no retry on
        # each active_changed). active_changed once it has run (_on_op_result).
        self._lane_for(device).submit(LaneOp("restore", run=apply))

        key = self._saved_key(device, instance_id)
        saved = entry.get("sink_values") or {}
        if saved:
            self._saved_outputs[key] = dict(saved)
            self.saved_outputs_pending.emit(instance_id)
        else:
            self._saved_outputs.pop(key, None)

    def _restore_options(self, device, instance_id: str, saved: dict) -> dict:
        """The option values a restore applies (on the calling thread, so the apply
        closure only ever sees plain values): ``saved`` minus blank / masked
        secrets, plus each secret it lacks that the SecretStore holds. A legacy
        plaintext secret is kept (and put into the store right away, so it survives
        even if an export runs before an off-thread apply has landed it)."""
        kinds = {o.key: o.kind for o in device.describe().options}
        secret = {k for k, kind in kinds.items() if kind == "secret"}
        skey = self._saved_key(device, instance_id)
        options = {}
        for k, v in saved.items():
            if k in secret:
                if v is None or v == "" or v == "***":
                    continue
                self._secrets.put(skey, k, str(v))      # legacy plaintext: migrate
            options[k] = v
        for k in kinds:
            if k in secret and k not in options:
                stored = self._secrets.get(skey, k)
                if stored:
                    options[k] = stored
        return options

    # -- saved outputs (restore remembers sink values; only an operator writes them) --
    @staticmethod
    def _saved_key(device, instance_id: str) -> str:
        """The per-device key of _saved_outputs and the SecretStore: the device's
        uuid, or 'iid:'+instance_id for a device without one."""
        return getattr(device, "uuid", None) or f"iid:{instance_id}"

    def saved_outputs(self, instance_id: str) -> list[tuple]:
        """The saved sink values a restore remembered for this active device that
        differ from its current values, as ``[(sink_id, name, saved, current)]`` in
        the order apply_saved_outputs writes them: setpoints and enums first, toggles
        last, declaration order within each group. ACTION sinks, ids the device no
        longer declares and values equal to the current one are left out. Computed
        on each call from ``describe().sinks``; [] when nothing differs."""
        device = self._active.get(instance_id)
        if device is None:
            return []
        saved = self._saved_outputs.get(self._saved_key(device, instance_id))
        if not saved:
            return []
        first: list[tuple] = []
        toggles: list[tuple] = []
        for s in device.describe().sinks:
            if s.kind == SinkKind.ACTION or s.id not in saved:
                continue
            value = saved[s.id]
            if value == s.value:
                continue
            (toggles if s.kind == SinkKind.TOGGLE else first).append(
                (s.id, s.name, value, s.value))
        return first + toggles

    def apply_saved_outputs(self, instance_id: str, sink_ids=None, on_result=None) -> None:
        """Write this device's saved outputs (saved_outputs(), limited to ``sink_ids``
        when given) as ONE op on the device's lane, after the work already queued for
        it, sequentially in that order. Every write is attempted; a failure does not
        stop the later ones. Each sink's outcome is noted on the device like a UI
        write's (_run_write): a failure goes into its descriptor's last_error, a
        success clears that sink's earlier failure. On the GUI thread when done (and
        announced, _on_op_result): drop the successfully written ids (a failed one
        stays pending, so it can be retried or discarded), then call
        ``on_result([(sink_id, ok, msg)])``.
        With nothing to write, ``on_result([])`` is called at once."""
        device = self._active.get(instance_id)
        items = self.saved_outputs(instance_id)
        if sink_ids is not None:
            wanted = set(sink_ids)
            items = [it for it in items if it[0] in wanted]
        if device is None or not items:
            if on_result is not None:
                on_result([])
            return
        writes = [(sid, saved) for sid, _name, saved, _current in items]   # snapshot
        key = self._saved_key(device, instance_id)
        results: list[tuple] = []

        def _write_all(_op):
            for sid, value in writes:
                try:
                    _write_confirmed(device, sid, value)
                except Exception as exc:        # noqa: BLE001 — reported per sink
                    msg = str(exc) or type(exc).__name__
                    _note_op_error(device, f"sink:{sid}", msg)
                    results.append((sid, False, msg))
                else:
                    _note_op_error(device, f"sink:{sid}", None)
                    results.append((sid, True, ""))

        def _finished(_op):
            pending = self._saved_outputs.get(key)
            if pending is not None:
                written = dict(writes)
                for sid, ok, _msg in results:
                    # only if a restore in the meantime didn't remember a NEW value
                    if ok and sid in pending and pending[sid] == written[sid]:
                        del pending[sid]
                if not pending:
                    self._saved_outputs.pop(key, None)
            if on_result is not None:
                on_result(list(results))

        self._lane_for(device).submit(LaneOp("restore", run=_write_all, on_done=_finished))

    def discard_saved_outputs(self, instance_id: str) -> None:
        """Forget the saved outputs remembered for this device, writing nothing."""
        device = self._active.get(instance_id) or self._available.get(instance_id)
        self._saved_outputs.pop(self._saved_key(device, instance_id), None)

    def descriptor(self, instance_id: str) -> DeviceDescriptor | None:
        device = self._active.get(instance_id) or self._available.get(instance_id)
        return device.describe() if device else None

    def available_descriptors(self) -> list[DeviceDescriptor]:
        # snapshot: read from the hub agent's worker thread (see instance_for_uuid)
        return [d.describe() for d in list(self._available.values())]

    def active_descriptors(self) -> list[DeviceDescriptor]:
        return [d.describe() for d in list(self._active.values())]   # snapshot

    def active_devices(self) -> list:
        """The live Device OBJECTS (not descriptors) — for capability-probed
        cross-cutting services (e.g. the media plane's clip recorder asking
        cameras to start/stop, DESIGN §9). Read-only snapshot."""
        return list(self._active.values())

    # -- device lanes (core.devicelane) ---------------------------------------
    def _lane_for(self, device) -> DeviceLane:
        """The device's lane, reused only while it belongs to this very device object.
        A new object under the same instance_id (rediscovered, re-minted) gets a new
        lane; the old one is closed and drains in _retiring until it reports closed.
        After stop(): the closed shared lane, so whatever is submitted comes back
        cancelled ('device removed') and no lane thread starts."""
        iid = device.instance_id
        with self._lanes_lock:
            if self._stopped:
                return self._misc_lane
            old = self._lanes.get(iid)
            if old is not None and old.device is device:
                return old
            lane = self._lanes[iid] = DeviceLane(device, self._deliver, name=iid)
            if old is not None:
                self._retiring.setdefault(iid, []).append(old)
        if old is not None:
            old.close()
        return lane

    def _lane_for_config(self, instance_id: str, device) -> DeviceLane:
        """Config work's lane: the device's own when it is active, else the shared
        lane of the available-only devices."""
        if self._active.get(instance_id) is device:
            return self._lane_for(device)
        return self._misc_lane

    @staticmethod
    def _merge_class(device, sink_id: str) -> str:
        """How a pending write to this sink may merge (core.devicelane), from its kind:
        SETPOINT → setpoint, TOGGLE/ENUM → tail, anything else → none. A device
        without sink_schema (duck-typed) is never merged."""
        schema_of = getattr(device, "sink_schema", None)
        if schema_of is None:
            return MERGE_NONE
        try:
            kind = getattr(schema_of(sink_id), "kind", None)
        except Exception:                        # noqa: BLE001 — unknown: never merge
            return MERGE_NONE
        if kind == SinkKind.SETPOINT:
            return MERGE_SETPOINT
        if kind in (SinkKind.TOGGLE, SinkKind.ENUM):
            return MERGE_TAIL
        return MERGE_NONE

    def _write_op(self, device, sink_id: str, value, *, silent: bool = False,
                  sync: bool = False) -> LaneOp:
        return LaneOp("write", run=partial(self._run_write, device), sink_id=sink_id,
                      value=value, merge=self._merge_class(device, sink_id),
                      sync=sync, silent=silent)

    @staticmethod
    def _run_write(device, op: LaneOp) -> None:
        """Lane thread: write the sink (_write_confirmed), so the op completes once the
        device has applied it (a QMS 200 control: on the instrument's ACK). A failure is
        noted on the device ('sink:<id>', its descriptor's last_error) and re-raised, so
        the op fails; a success clears that sink's note."""
        try:
            _write_confirmed(device, op.sink_id, op.value)
        except Exception as exc:
            _note_op_error(device, f"sink:{op.sink_id}", str(exc) or type(exc).__name__)
            raise
        _note_op_error(device, f"sink:{op.sink_id}", None)

    @staticmethod
    def _apply_option(device, op: LaneOp) -> None:
        """Lane thread: set the option ``op.key`` to ``op.value`` (_set_option_noted)."""
        DeviceManager._set_option_noted(device, op.key, op.value)

    @staticmethod
    def _set_option_noted(device, key: str, value, *, restore: bool = False) -> None:
        """Lane thread: device.set_option(key, value), or for a ``restore`` the device's
        restore_option when it has one. A failure is noted on the device
        ('option:<key>') and re-raised; a success clears that note."""
        setter = getattr(device, "restore_option", None) if restore else None
        try:
            (setter or device.set_option)(key, value)
        except Exception as exc:
            _note_op_error(device, f"option:{key}", str(exc) or type(exc).__name__)
            raise
        _note_op_error(device, f"option:{key}", None)

    def _deliver(self, lane: DeviceLane, op) -> None:
        """A lane's completion callback (on the lane thread, or the submitter's for a
        rejected write): hand it to the GUI thread. RuntimeError: the manager's C++
        object is already gone (teardown), so there is no one left to tell."""
        try:
            self._op_result.emit(lane, op)
        except RuntimeError:
            pass

    def _on_op_result(self, lane: DeviceLane, op) -> None:
        """GUI thread: a lane op has run (or a write was rejected). Refresh what it
        changed (a write: active_changed unless silent; connect/restore: active_changed;
        option: active and available changed; then, after any of them,
        provenance_changed if the device re-declared a σ model), report it if it failed
        (_report_failure), then call its on_done, also after a failure, so a dialog
        re-syncs to the unchanged value. op None: the lane has closed and drained, so a
        retired lane is forgotten."""
        if op is None:
            with self._lanes_lock:
                for iid, old in list(self._retiring.items()):
                    if lane in old:
                        old.remove(lane)
                        if not old:
                            del self._retiring[iid]
            return
        if op.kind == "write":
            if not op.silent:
                self.active_changed.emit()
        elif op.kind in ("connect", "restore"):
            self.active_changed.emit()
        elif op.kind == "option":
            self.active_changed.emit()
            self.available_changed.emit()
        # Whatever ran may have re-declared a σ model: a write (the Keithley's range), an
        # option (an SDL200's sensor type), a restore of either. It rides even SILENT
        # writes, so its change-log entry is captured without an active_changed rebuild.
        take = getattr(lane.device, "take_provenance_dirty", None)
        if take is not None and take():
            self.provenance_changed.emit()
        if op.state == FAILED:
            # a _ConfigOp names its device (it may be on the device-less misc lane)
            iid = getattr(op, "instance_id", None) \
                or getattr(lane.device, "instance_id", None) or lane.name
            self._report_failure(iid, self._op_what(op), op.error or "failed")
        if op.on_done is not None:
            op.on_done(op)

    @staticmethod
    def _op_what(op: LaneOp) -> str:
        """What a failed op was, for device_op_failed: 'write <sink>', 'option <key>'
        or the op kind ('connect', 'restore', 'check', 'disconnect')."""
        if op.kind == "write":
            return f"write {op.sink_id}"
        if op.kind == "option":
            return f"option {op.key}"
        return op.kind

    def _report_failure(self, instance_id: str, what: str, error: str) -> None:
        """GUI thread: log a failed device op as a warning and emit device_op_failed,
        at most once per FAIL_REPEAT_S for the same (instance_id, what, error). The
        repeats in between are only counted; the next report after the window says
        how many were suppressed. The table is pruned of entries last reported over
        _FAIL_SEEN_TTL_S ago once it holds more than _FAIL_SEEN_MAX."""
        now = time.monotonic()
        key = (instance_id, what, error)
        seen = self._fail_seen.get(key)
        if seen is not None and now - seen[0] < FAIL_REPEAT_S:
            seen[1] += 1
            return
        suppressed = seen[1] if seen is not None else 0
        self._fail_seen[key] = [now, 0]
        if len(self._fail_seen) > _FAIL_SEEN_MAX:
            self._fail_seen = {k: v for k, v in self._fail_seen.items()
                               if now - v[0] <= _FAIL_SEEN_TTL_S}
        extra = f" (+{suppressed} repeats suppressed)" if suppressed else ""
        log.warning("%s: %s failed: %s%s", instance_id, what, error, extra)
        self.device_op_failed.emit(instance_id, what, error)
