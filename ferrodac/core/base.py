"""BaseDevice — convenience base implementing the common Device machinery.

Drivers usually subclass this: it holds the descriptor fields, a status
state-machine, current sink values, the configured sample rate, and the
acquisition loop. A driver implements `discover` + `_connect`/`_disconnect`
(+ `_read` for sources, `_write` for sinks).

Threading contract (DESIGN §21.1) — the platform owns it so drivers don't each
reinvent it (the audit found the TPG had to invent its own lock, which a
third-party author wouldn't know to do):

  * ``_connect``/``_disconnect``/``_read``/``_write`` are all serialized per
    device by ``self._io_lock`` (a re-entrant lock the platform provides and
    holds around each call). A driver never needs its own I/O lock — one device,
    one thread of hardware access at a time. Set ``serialize_io = False`` only if
    a driver deliberately manages its own concurrency.
  * These run on worker threads (the acquisition poll thread; the device's lane,
    core.devicelane, on which the manager runs that device's writes, connect and
    disconnect one at a time, in order), **never the GUI thread** — so they must
    be Qt-free (never touch a QObject).
  * ``_throttle(key, interval)`` is the platform's reconnect/back-off helper: it
    returns True at most once per ``interval`` seconds for a given key, so a
    driver's link-reopen (or any retry) is rate-limited without a hand-rolled
    timestamp per driver.
  * Serial drivers additionally share ONE cross-driver port registry
    (core.serial_arbiter) so two drivers can't grab the same physical port: a
    discovery probe and a ``_connect`` both claim a port there BEFORE opening it
    (on Windows a second open fails with "Access is denied"); see its docstring.

A ``_read`` that raises never ends the poll loop: that source's reading for the
cycle is NaN with status 1, and the failure is reported to the log (rate-limited
per source, ``errors.report``). It is also named in ``last_error`` until that
source reads again, unless ``last_error`` already holds an error set elsewhere
(a connect or link error, a driver's own message), which it never replaces.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import replace
from typing import Optional, Sequence

from .errors import report
from .reading import Reading
from .serial_arbiter import SERIAL_LOCK, connect_wanted
from .sinkvalue import coerce_sink_value
from .identity import Fingerprint, names_only_a_port
from .device import (
    CheckResult,
    Device,
    DeviceDescriptor,
    Interface,
    Option,
    RateControl,
    RateMode,
    Sink,
    SinkKind,
    Source,
    Status,
)

log = logging.getLogger(__name__)

# How long an active device whose link is lost goes before the discovery probes at its port
# (_want_port): long enough for an instrument that is switched off and on again, whose
# readings must not wait for a probe (up to 16 s for one, 2026-12-31). Not for ever: another
# instrument may be on that cable by now, and it is to be found though nobody has removed
# the lost device.
LINK_LOST_FIRST_S = 60.0


class _NullGuard:
    """A no-op context manager for drivers that opt out of platform serialization."""
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


_NULL_GUARD = _NullGuard()


class BaseDevice(Device):
    driver = "base"   # registry skips this; real drivers override
    serialize_io = True   # platform serializes _read/_write/_connect per device
    reconnectable = False   # opt-in: the poll-loop supervisor auto-reconnects a dropped link
    #                         (DESIGN §21.1). ONLY for drivers whose _connect/_disconnect
    #                         reopen a physical link with no destructive side effects — never
    #                         sims / cloud / software / camera / drivers that self-heal.
    reconnect_backoff = 2.0   # seconds between throttled auto-reconnect attempts (§21.1)
    channels_follow_hardware = False   # the channels are what is plugged into the
    #                         instrument (gauges at a controller), known when it is
    #                         connected: one that appears later (_before_cycle), or since
    #                         the app last ran, is shown in a project that shows the
    #                         device (MainWindow._curate_new_channels)
    instrument_serial = ""    # which of its ids carries the instrument's OWN serial number,
    #                         as read from the instrument: "instance_id" or "hardware_id".
    #                         "" = neither: a USB adapter's serial tells a user nothing, so
    #                         same-named devices are not told apart by it (core.devicenames)
    legacy_hardware_ids: tuple = ()   # hardware ids an older version of the driver built
    #                         for this instrument; the manager hands them to
    #                         DeviceRegistry.register so an old record keeps its uuid

    def __init__(
        self,
        instance_id: str,
        name: str,
        interface: Interface,
        sources: Sequence[Source] = (),
        sinks: Sequence[Sink] = (),
        rate: Optional[RateControl] = None,
        primary_source: Optional[str] = None,
        hardware_id: Optional[str] = None,
        model: Optional[str] = None,
        options: Sequence[Option] = (),
        manufacturer: Optional[str] = None,
        cal_date: Optional[str] = None,
        cal_due: Optional[str] = None,
        cal_cert: Optional[str] = None,
        asset_tag: Optional[str] = None,
        port_identity: Optional[bool] = None,
    ):
        self._instance_id = instance_id
        self._name = name
        self._interface = interface
        self._sources = list(sources)
        # First-class uncertainty (DESIGN §19.0): the live σ MODEL per source, seeded
        # from each Source's declaration and re-declarable at runtime (set_uncertainty).
        self._uncertainty = {s.id: s.uncertainty for s in self._sources
                             if getattr(s, "uncertainty", None) is not None}
        self._provenance_dirty = False   # set when a model changes → app re-pushes
        self._sink_dirty = False         # set when the poll thread changes a sink value
        self._sinks = list(sinks)
        self._options = list(options)
        self._option_values = {o.key: o.value for o in self._options}
        self._rate = rate
        self._primary_source = primary_source
        self._hardware_id = hardware_id
        self._port_identity = port_identity     # None: read from the id (port_identity)
        self._model = model
        # Lab-journal provenance a capable device self-reports (the rest stays None
        # and the user / device DB fills it in). See DeviceDescriptor.
        self._manufacturer = manufacturer
        self._cal_date = cal_date
        self._cal_due = cal_due
        self._cal_cert = cal_cert
        self._asset_tag = asset_tag
        self._firmware: Optional[str] = None
        self._status = Status.DISCOVERED
        self._last_error: Optional[str] = None
        # Failed writes/option changes the manager noted (note_op_error), keyed
        # 'sink:<id>' / 'option:<key>', oldest first; folded into last_error.
        self._op_errors: dict[str, str] = {}
        self._uuid: Optional[str] = None       # data-plane identity (set at onboarding)
        # The fingerprint the manager onboarded this device under when its own was
        # already held by another active device (see fingerprint); None otherwise.
        self._fingerprint_override: Optional[Fingerprint] = None

        self._sink_values = {
            s.id: s.value for s in self._sinks if s.kind != SinkKind.ACTION
        }
        self._rate_hz = rate.default_hz if rate else None

        self._streaming = False
        # Set by stop(), cleared by connect() and start(): the reconnect supervisor stays
        # off while set (a dedicated flag: the supervisor also runs on never-started
        # devices), and a driver's _connect does not wait for a claimed port.
        self._stop_requested = False
        self._thread: Optional[threading.Thread] = None
        self._emit = None
        self._tag_sink = None            # platform-injected device→tag channel (§7.3)
        self._prompt_sink = None         # platform-injected device→app→device request channel
        self._prompt_withdraw_sink = None  # device resolved its own prompt → retire it from the inbox
        # Platform-owned per-device serialization (threading contract, above).
        # Re-entrant so a driver's own `with self._io_lock` (legacy) nests safely.
        self._io_lock = threading.RLock()
        self._throttle_at: dict = {}      # key -> next monotonic time it may fire
        self._port_wanted = contextlib.ExitStack()   # holds connect_wanted (_want_port)
        self._first_until = 0.0           # …until then at most (LINK_LOST_FIRST_S)

    # -- identity / description ----------------------------------------------
    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def data_id(self) -> str:
        """The identity Readings are keyed by: the UUID once onboarded, else the
        physical instance_id."""
        return self._uuid or self._instance_id

    @property
    def uuid(self) -> Optional[str]:
        return self._uuid

    def set_uuid(self, uuid: str) -> None:
        self._uuid = uuid

    @property
    def fingerprint(self) -> Fingerprint:
        """``(driver, hardware_id or instance_id)``, unless the manager set
        ``_fingerprint_override``: an instrument whose hardware id another active
        device already holds is onboarded under a port-scoped fingerprint
        (``<hardware_id>#<instance_id>``, DeviceManager), and that is returned."""
        if self._fingerprint_override is not None:
            return self._fingerprint_override
        return Fingerprint(self.driver, self._hardware_id or self._instance_id)

    @property
    def port_identity(self) -> bool:
        """Whether the fingerprint says only where the device is plugged in, not which
        instrument it is, so a uuid saved with it on another PC may be a different
        instrument's and is never adopted (DeviceManager.request_devices). The driver
        says so from what its probe found (``port_identity=``, e.g. no serial number);
        one that says nothing is asked about its hardware id (``port_only_id``). A
        device without a hardware id goes by its instance id, an address, and one the
        manager told apart by its port (``_fingerprint_override``) by that port."""
        if self._fingerprint_override is not None or not self._hardware_id:
            return True
        if self._port_identity is not None:
            return self._port_identity
        return self.port_only_id(self._hardware_id)

    @classmethod
    def port_only_id(cls, hardware_id: str) -> bool:
        """``port_identity`` for a hardware id of this driver in a saved session whose
        device is not here to ask. Override it when the driver's ids do not follow
        ``<prefix>:<serial or port>``."""
        return names_only_a_port(hardware_id)

    @property
    def name(self) -> str:
        return self._name

    def set_name(self, name: str) -> None:
        self._name = name

    @property
    def status(self) -> Status:
        return self._status

    def describe(self) -> DeviceDescriptor:
        sinks = []
        for s in self._sinks:
            if s.kind == SinkKind.ACTION:
                sinks.append(s)
            else:
                sinks.append(replace(s, value=self._sink_values.get(s.id, s.value)))
        return DeviceDescriptor(
            instance_id=self._instance_id,
            uuid=self._uuid,
            driver=self.driver,
            name=self._name,
            interface=self._interface,
            status=self._status,
            hardware_id=self._hardware_id,
            model=self._model,
            firmware=self._firmware,
            manufacturer=self._manufacturer,
            cal_date=self._cal_date,
            cal_due=self._cal_due,
            cal_cert=self._cal_cert,
            asset_tag=self._asset_tag,
            sources=[replace(s, uncertainty=self._uncertainty.get(s.id, s.uncertainty))
                     for s in self._sources],
            sinks=sinks,
            options=[replace(o, value=self._option_values.get(o.key, o.value))
                     for o in self._options],
            rate=self._rate,
            rate_hz=self._rate_hz,
            primary_source=self._primary_source,
            # a transport/connect error wins over a failed write or option change
            last_error=self._last_error or self._op_error_summary(),
        )

    # -- op errors (failed writes / option changes) ---------------------------
    def note_op_error(self, key: str, error: Optional[str]) -> None:
        """Record (``error``) or clear (None) the failure of the last write or option
        change for ``key`` ('sink:<id>' or 'option:<key>'). The DeviceManager calls it
        after each such op, on the device's lane or on the worker thread of a *_sync
        verb; a recorded error moves to the end, so the newest is last. describe()
        folds them into ``last_error`` when there is no transport error; connect() and
        mark_connecting() clear them all."""
        self._op_errors.pop(key, None)
        if error is not None:
            self._op_errors[key] = error

    def _op_error_summary(self) -> Optional[str]:
        """The newest op error as text ('<Sink name> write failed: <msg>' or 'option
        <key> failed: <msg>'), plus ' (+N more)' for the others; None when there are
        none. Reads a snapshot: note_op_error runs on other threads."""
        items = list(self._op_errors.items())
        if not items:
            return None
        key, msg = items[-1]
        kind, _, ident = key.partition(":")
        if kind == "sink":
            schema = self._sink_schema(ident)
            text = f"{schema.name if schema else ident} write failed: {msg}"
        elif kind == "option":
            text = f"option {ident} failed: {msg}"
        else:
            text = f"{key} failed: {msg}"
        more = len(items) - 1
        return f"{text} (+{more} more)" if more else text

    # -- lifecycle ------------------------------------------------------------
    def mark_connecting(self) -> None:
        self._status = Status.CONNECTING
        self._last_error = None
        self._op_errors.clear()

    def _guard(self):
        """Context manager serializing hardware access per device (or a no-op when
        a driver opts out with serialize_io=False). See the threading contract."""
        return self._io_lock if self.serialize_io else _NULL_GUARD

    def _throttle(self, key: str, interval: float) -> bool:
        """Rate-limit a retry/reconnect: returns True at most once per `interval`
        seconds for `key` (the platform's back-off helper — DESIGN §21.1). Thread-
        safe under the device's io lock."""
        with self._io_lock:
            now = time.monotonic()
            if now < self._throttle_at.get(key, 0.0):
                return False
            self._throttle_at[key] = now + interval
            return True

    def connect(self) -> None:
        self._stop_requested = False        # removed and added again: that stop() is over,
        self._status = Status.CONNECTING    # and the driver waits for its port again
        self._last_error = None
        self._op_errors.clear()
        try:
            with self._guard():
                self._connect()
            self._status = Status.CONNECTED
        except Exception as exc:
            self._status = Status.ERROR
            self._last_error = str(exc)
            raise

    def disconnect(self) -> None:
        self.stop()
        try:
            # Under the io guard: stop() joins the poll thread BOUNDEDLY, so a read
            # wedged past the join timeout may still be inside the port when we get
            # here — closing it mid-read is undefined on some platforms (Windows
            # pyserial close-during-read). The guard waits out the driver's own
            # read timeout instead (concurrency-audit finding).
            with self._guard():
                self._disconnect()
        finally:
            self._status = Status.DISCONNECTED

    # -- uncertainty (DESIGN §19.0) ------------------------------------------
    def set_uncertainty(self, source_id: str, model) -> None:
        """Re-declare a source's σ MODEL at runtime — e.g. a Keithley range change,
        where accuracy depends on the setting. Flags provenance dirty so the app
        re-pushes the record; the store's change-log then time-resolves which model
        was in effect at each point (device_record_at), no new time-series needed.
        Cheap + Qt-free, safe to call from a driver's worker thread."""
        if self._uncertainty.get(source_id) == model:
            return
        if model is None:
            self._uncertainty.pop(source_id, None)
        else:
            self._uncertainty[source_id] = model
        self._provenance_dirty = True

    def take_provenance_dirty(self) -> bool:
        """True (once) if a σ model changed since the last check — the app polls this
        after a write to decide whether to re-push the device record."""
        dirty, self._provenance_dirty = self._provenance_dirty, False
        return dirty

    def _mark_sink_dirty(self) -> None:
        """A driver calls this when its poll thread changes a sink value: a control
        state read back that changed outside our writes (e.g. HV toggled on the front
        panel), or a queued write the instrument has now acknowledged (QMS 200); or when
        it changes the channels themselves (``_before_cycle``). The app then
        re-announces the descriptor and the config UIs (local + remote) reflect the real
        state."""
        self._sink_dirty = True

    def take_sink_dirty(self) -> bool:
        """True (once) if a sink's readback value changed since the last check — the
        app polls active devices on its refresh tick and re-announces if any did."""
        dirty, self._sink_dirty = self._sink_dirty, False
        return dirty

    # -- sinks (control) ------------------------------------------------------
    def write(self, sink_id: str, value=None) -> None:
        schema = self._sink_schema(sink_id)
        if schema is None:
            raise KeyError(f"no sink {sink_id!r} on {self._instance_id}")
        if schema.kind != SinkKind.ACTION:
            value = self._coerce(schema, value)
        with self._guard():                  # serialized with _read/_connect
            self._write(schema, value)
            # cached INSIDE the guard: a writer descheduled after releasing it could
            # otherwise overwrite a later write's value with its older one
            if schema.kind != SinkKind.ACTION:
                self._sink_values[sink_id] = value

    def write_confirmed(self, sink_id: str, value=None) -> None:
        """Write ``sink_id`` and return only once the value has been applied; raise
        when it was not. The DeviceManager runs its sink writes (UI, routed, remote,
        saved outputs) through this on the device's lane, so the lane op completes, and
        a failure is reported, on the device's answer. Default: ``write()``, which
        hands the value to ``_write`` before returning. A driver whose ``write()`` only
        queues the change for its poll thread (QMS 200) overrides this to wait for the
        instrument's acknowledgement."""
        self.write(sink_id, value)

    def set_rate_hz(self, hz: float) -> None:
        if self._rate is None or self._rate.mode != RateMode.SETTABLE:
            return
        lo = self._rate.min_hz if self._rate.min_hz is not None else 1e-3
        hi = self._rate.max_hz if self._rate.max_hz is not None else float(hz)
        self._rate_hz = max(lo, min(hi, float(hz)))

    # -- configuration --------------------------------------------------------
    def set_option(self, key: str, value) -> None:
        """Set option ``key`` (an unknown key, or a value outside its choices, is
        ignored). The value is stored BEFORE ``_on_option`` runs, since drivers read
        it there; if ``_on_option`` raises, the previous value is put back and the
        exception propagates. Only the stored value is rolled back, not any state
        the driver derived from it before raising."""
        for o in self._options:
            if o.key == key:
                if o.choices and value not in [c[0] for c in o.choices]:
                    return
                old = self._option_values.get(key, o.value)
                self._option_values[key] = value
                try:
                    self._on_option(key, value)
                except Exception:
                    self._option_values[key] = old
                    raise
                return

    def restore_option(self, key: str, value) -> None:
        """Set option ``key`` from a saved session (app start, project switch, layout
        open, hub restore): the manager calls this, not set_option, for a restore.
        The default is set_option. A driver whose set makes a lasting change on the
        instrument (writes its non-volatile memory) overrides it, since a restore runs
        without an operator action."""
        self.set_option(key, value)

    def _on_option(self, key: str, value) -> None:
        """Hook: react to an option change (e.g. reconfigure hardware). The manager
        never calls set_option on the GUI thread (a UI change or a restore runs on the
        device's lane). Raise to refuse the change: set_option then restores the
        previous value."""

    def check(self) -> CheckResult:
        """Connect (if needed) and report the source count — a generic "is it
        working?" probe for the config GUI. Drivers with auth / remote endpoints
        override this for a precise message (which is why it lives on the contract)."""
        try:
            with self._guard():
                self._connect()
        except Exception as exc:                       # noqa: BLE001
            return CheckResult(False, f"Connection failed: {exc}")
        n = len(self._sources)
        return CheckResult(True, f"Connected · {n} source{'' if n == 1 else 's'}.", n)

    def sink_schema(self, sink_id: str) -> Optional[Sink]:
        """The declared Sink for ``sink_id``, or None. The DeviceManager reads its
        kind to decide how a pending write to it may merge (core.devicelane)."""
        return self._sink_schema(sink_id)

    def _sink_schema(self, sink_id: str) -> Optional[Sink]:
        for s in self._sinks:
            if s.id == sink_id:
                return s
        return None

    @staticmethod
    def _coerce(schema: Sink, value):
        """The canonical value for ``schema`` under the core sink-value contract
        (core.sinkvalue): strict TOGGLE spellings, a finite clamped SETPOINT, one of
        an ENUM's options. Raises SinkValueError (a ValueError) for anything else, so
        ``write`` never hands a rejected value to ``_write`` or stores it. Kept as
        a staticmethod hook: drivers (QMS) and plugins call or override it."""
        return coerce_sink_value(schema, value)

    # -- data plane (push) ----------------------------------------------------
    def start(self, emit) -> None:
        if self._streaming:
            return
        self._stop_requested = False        # supervised again (see _supervise)
        self._emit = emit
        self._streaming = True
        self._thread = threading.Thread(
            target=self._poll_loop, name=f"poll-{self._instance_id}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """End streaming and the reconnect supervisor (until the next connect() or
        start()); the poll thread is joined for at most 2 s."""
        self._stop_requested = True         # first: a late poll cycle never reconnects
        self._want_port(False)
        self._streaming = False
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._emit = None

    # -- device → tag channel (DESIGN §7.3) ---------------------------------- #
    def set_tag_sink(self, sink) -> None:
        """Platform hook: install the ``callable(Marker)`` that carries this device's
        emitted tags to the app's TagStore. Injected by the DeviceManager when the
        device goes active (the tag analogue of the ``start(emit)`` reading sink);
        ``None`` disables emission. A driver never sets this itself."""
        self._tag_sink = sink

    def emit_tag(self, marker) -> None:
        """Raise a device-origin tag — an alarm, event or gas-detected crossing (§7.3).
        A driver builds a :class:`Marker` (origin=device) and calls this; it forwards to
        the platform-injected sink, and is a safe no-op until one is wired. Runs on the
        acquisition (poll) thread — the sink marshals to the GUI thread."""
        sink = self._tag_sink
        if sink is not None:
            try:
                sink(marker)
            except Exception:              # a tag must never break acquisition
                pass

    # -- device → app → device request/response channel ---------------------- #
    def set_prompt_sink(self, sink) -> None:
        """Platform hook: install the ``callable(Prompt, on_response)`` that carries this
        device's operator REQUESTS to the app's PendingInteractions store. Injected by the
        DeviceManager when the device goes active (the request/response analogue of the
        tag sink); ``None`` disables it. A driver never sets this itself."""
        self._prompt_sink = sink

    def ask(self, prompt, on_response=None) -> None:
        """Raise a device-initiated REQUEST the operator must answer before the device
        proceeds — "Have you retracted the arm? [Yes]/[No]" (the fourth primitive, see
        core.interaction). A driver builds a :class:`Prompt` and calls this with an
        ``on_response(answer)`` callback (the driver then, e.g., sends an ack command);
        it forwards to the platform-injected sink and is a safe no-op until one is wired.
        Runs on the acquisition/reader thread — the sink marshals to the GUI thread, and
        the store invokes ``on_response`` there (once, first-responder-wins)."""
        sink = self._prompt_sink
        if sink is not None:
            try:
                sink(prompt, on_response)
            except Exception:              # a prompt must never break acquisition
                pass

    def set_prompt_withdraw_sink(self, sink) -> None:
        """Platform hook: install the ``callable(prompt_id)`` that RETIRES a device-raised
        request from the app store — the DEVICE resolved it itself (its front panel / another
        transport answered first, first-responder-wins), so it must leave the inbox WITHOUT
        this app answering it. Injected by the DeviceManager like the prompt sink; ``None``
        disables it. A driver never sets this itself."""
        self._prompt_withdraw_sink = sink

    def withdraw_prompt(self, prompt_id) -> None:
        """Retire a request THIS device raised via :meth:`ask`, because the device resolved it
        locally (its ``?DONE`` / an answer on the instrument). Drops it from the app's inbox
        WITHOUT answering it — no double-answer. Runs on the reader thread; the sink marshals
        to the GUI thread. A safe no-op until wired."""
        sink = self._prompt_withdraw_sink
        if sink is not None:
            try:
                sink(prompt_id)
            except Exception:              # a withdrawal must never break acquisition
                pass

    def _poll_loop(self) -> None:
        read_errors: dict = {}                  # source id -> its failed read's message
        while self._streaming:
            cycle = time.monotonic()
            now = time.time()
            emit = self._emit
            try:
                with self._guard():
                    self._before_cycle()
            except Exception:                   # noqa: BLE001 — the channels are read anyway
                report(log, "poll cycle hook", key=self._instance_id)
            for src in self._sources:
                try:
                    with self._guard():         # serialized with writes/reconnect
                        value, status = self._read(src)
                except Exception as exc:        # noqa: BLE001 — a NaN reading, reported
                    value, status = float("nan"), 1
                    report(log, "poll read", key=f"{self._instance_id}/{src.id}")
                    msg = f"read {src.id}: {type(exc).__name__}: {exc}"
                    if self._last_error is None or self._last_error in read_errors.values():
                        self._last_error = msg  # never over an error set elsewhere
                    read_errors[src.id] = msg
                else:
                    err = read_errors.pop(src.id, None)
                    if err is not None and self._last_error == err:   # it reads again
                        self._last_error = next(iter(read_errors.values()), None)
                if emit is not None:
                    emit(Reading(self.data_id, src.id, now, value, status))
            self._supervise()                   # auto-reconnect a dropped link (opt-in, §21.1)
            interval = 1.0 / (self._rate_hz or 1.0)
            remaining = interval - (time.monotonic() - cycle)
            # the sleep ends early when the driver has work pending (_poll_wake)
            while self._streaming and remaining > 0 and not self._poll_wake():
                chunk = min(remaining, 0.05)
                time.sleep(chunk)
                remaining -= chunk

    def _before_cycle(self) -> None:
        """Hook: called once per poll cycle on the poll thread, under the io guard,
        before the channels are read, also when the device has no channel at all. For
        a driver whose channels can change while it runs (a gauge plugged into the
        controller, TPG 256 A): look, at an interval of its own, and on a change
        REPLACE ``_sources`` / ``_sinks`` (never mutate the lists: describe() reads
        them on the GUI thread) and call ``_mark_sink_dirty``. Default: nothing."""

    def _poll_wake(self) -> bool:
        """Hook: True when the driver has work pending that its poll cycle does (a
        queued control write, a reprogram), so the poll loop ends its inter-cycle
        sleep at once instead of waiting out the interval (50 s at 0.02 Hz). Checked
        on the poll thread every 50 ms of that sleep: keep it cheap and lock-free, and
        return True only while the next cycle can actually do the work, or the loop
        spins. Default False."""
        return False

    # -- reconnect supervisor (DESIGN §21.1) ---------------------------------- #
    def _supervise(self) -> None:
        """Auto-reconnect a dropped link, once per poll cycle. OPT-IN: a no-op unless the
        driver sets ``reconnectable`` (its _connect/_disconnect genuinely reopen a physical
        link with no destructive side effects). Keys ONLY on the driver's ``_link_healthy()``
        verdict — a transport FAILURE, never a value — so a channel that legitimately reads
        NaN can't trip it. On a confirmed dead link: status → ERROR, run the low-level
        ``_disconnect`` (frees the port lock + arbiter), then reconnect on a throttled backoff
        while the port is present, and resume on success. Meanwhile no new discovery probe
        starts on the port, for LINK_LOST_FIRST_S or until the port is gone: what is plugged
        in under its name then may be another instrument. Runs on the poll thread. Never
        after stop() (until the next connect() or start()): a poll thread that outlives
        stop()'s bounded join must not reopen a link that disconnect() has closed."""
        if not self.reconnectable or self._stop_requested:
            return
        if self._status == Status.ERROR:                 # -- reconnect phase --
            present = self._port_present()
            if not present or time.monotonic() >= self._first_until:
                self._want_port(False)
            if present and self._throttle("reconnect", self.reconnect_backoff):
                try:
                    with self._guard():
                        self._connect()
                except Exception as exc:                 # noqa: BLE001 — stay ERROR, retry later
                    self._last_error = str(exc)
                else:
                    self._status = Status.CONNECTED
                    self._last_error = None
                    self._want_port(False)
            return
        if self._link_healthy() is False:                # -- the driver reports the link DOWN --
            self._status = Status.ERROR
            self._last_error = "link lost — auto-reconnecting"
            self._first_until = time.monotonic() + LINK_LOST_FIRST_S
            self._want_port(True)                        # before _disconnect lets it go
            try:
                with self._guard():
                    self._disconnect()
            except Exception:                            # noqa: BLE001
                pass

    def _want_port(self, wanted: bool) -> None:
        """Keep new discovery probes off the device's port (serial_arbiter.connect_wanted),
        or stop doing so. Never after stop(): the port of a removed device is free, also
        when its poll thread outlives stop() and finds the link lost only then."""
        with SERIAL_LOCK:
            self._port_wanted.close()
            if wanted and not self._stop_requested:
                port = str((self._interface.params or {}).get("port") or "")
                self._port_wanted.enter_context(connect_wanted(port))

    def _link_healthy(self) -> Optional[bool]:
        """A ``reconnectable`` driver's verdict on its link for the supervisor: ``False`` = it
        is DOWN (a transport failure — an exception / a hard link-down flag, NOT a value),
        ``True`` = alive, ``None`` = no opinion (the default; the device is never
        auto-reconnected). Only serial-transport failures should ever return ``False``."""
        return None

    def _port_present(self) -> bool:
        """Whether the device's physical port still exists — the supervisor won't hammer a
        reconnect at a physically-removed device. Default ``True``; serial drivers override
        to check ``serial.tools.list_ports.comports()``."""
        return True

    # -- hooks for subclasses -------------------------------------------------
    def _connect(self) -> None: ...

    def _disconnect(self) -> None: ...

    def _write(self, sink: Sink, value) -> None:
        """Send the value to hardware. Default no-op (store-only)."""

    def _read(self, source: Source):
        """Read one source: return ``(value, status)``. Override in drivers."""
        raise NotImplementedError(f"{self.driver} has no _read()")
