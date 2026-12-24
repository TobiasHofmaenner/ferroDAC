"""BaseDevice's platform threading contract (DESIGN §21.1).

The audit's finding: no platform-provided serialization, so each driver
reinvented its own lock (and the Keithley forgot to). These pin the contract the
platform now guarantees — Qt-free, so they run in the fast CI gate.
"""
import logging
import math
import threading
import time

import pytest

from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, Option, Sink, SinkKind, Source


class _Dev(BaseDevice):
    driver = "threadtest"

    def __init__(self, **kw):
        super().__init__(
            "tt:1", "TT", Interface(kind="sim"),
            sources=[Source(id="ch", name="ch")],
            sinks=[Sink(id="sp", name="SP", kind=SinkKind.SETPOINT)], **kw)

    def _read(self, src):
        return 1.0, 0

    def _write(self, sink, value):
        pass


def test_write_waits_for_an_in_flight_read():
    """_read and _write are serialized per device by the platform — a write can't
    run while a read holds the device (was each driver's job before)."""
    dev = _Dev()
    reading = threading.Event()
    gate = threading.Event()
    wrote = threading.Event()
    dev._read = lambda src: (reading.set(), gate.wait(3), (1.0, 0))[-1]
    dev._write = lambda sink, value: wrote.set()

    dev.start(lambda r: None)                    # poll loop → _read blocks holding lock
    assert reading.wait(2)
    threading.Thread(target=lambda: dev.write("sp", 1.0), daemon=True).start()
    assert not wrote.wait(0.3)                    # BLOCKED behind the in-flight read
    gate.set()                                    # read releases the device
    assert wrote.wait(2)                          # …now the write proceeds
    dev.stop()


def test_serialize_io_false_opts_out():
    dev = _Dev(); dev.serialize_io = False
    reading = threading.Event()
    gate = threading.Event()
    wrote = threading.Event()
    dev._read = lambda src: (reading.set(), gate.wait(3), (1.0, 0))[-1]
    dev._write = lambda sink, value: wrote.set()
    dev.start(lambda r: None)
    assert reading.wait(2)
    dev.write("sp", 1.0)                          # NOT serialized → runs immediately
    assert wrote.wait(1)
    gate.set()
    dev.stop()


def test_throttle_rate_limits_per_key():
    dev = _Dev()
    assert dev._throttle("reconnect", 100.0) is True
    assert dev._throttle("reconnect", 100.0) is False   # within the interval
    assert dev._throttle("other", 100.0) is True        # independent key


def test_serial_drivers_share_one_port_registry():
    """Cross-driver arbitration: a port held open by any serial driver is off-limits
    to every other (they used to each hide a private _active_ports)."""
    from ferrodac.core.serial_arbiter import PORTS_IN_USE, SERIAL_LOCK
    from ferrodac.devices.keithley6221 import Keithley6221Device
    from ferrodac.devices.qms200 import QMS200Device
    from ferrodac.devices.tpg256a import TPG256ADevice
    for drv in (TPG256ADevice, QMS200Device, Keithley6221Device):
        assert drv._active_ports is PORTS_IN_USE
        assert drv._cls_lock is SERIAL_LOCK


# -- the claim API (core.serial_arbiter): claim before you open ----------------------- #

@pytest.fixture
def arb():
    """The serial arbiter, with the test ports released again at teardown."""
    from ferrodac.core import serial_arbiter
    yield serial_arbiter
    with serial_arbiter.SERIAL_LOCK:
        serial_arbiter.PORTS_IN_USE.difference_update({"COMT1", "COMT2"})


def test_claims_live_in_ports_in_use_and_see_direct_adds(arb):
    """try_claim / release / is_claimed work on PORTS_IN_USE itself, so a driver that
    adds to it directly under SERIAL_LOCK takes part in the same arbitration."""
    assert arb.try_claim("COMT1") is True
    assert "COMT1" in arb.PORTS_IN_USE and arb.is_claimed("COMT1")
    assert arb.try_claim("COMT1") is False               # one claim at a time
    arb.release("COMT1")
    assert not arb.is_claimed("COMT1") and "COMT1" not in arb.PORTS_IN_USE
    with arb.SERIAL_LOCK:
        arb.PORTS_IN_USE.add("COMT2")                    # a driver claiming the old way
    assert arb.is_claimed("COMT2") and arb.try_claim("COMT2") is False
    arb.release("COMT1")                                 # releasing a free port: a no-op


def test_claim_waits_for_a_release_and_gives_up_on_timeout_or_stop(arb):
    assert arb.try_claim("COMT1")
    t0 = time.monotonic()
    assert arb.claim("COMT1", 0.15) is False             # stays claimed: gives up
    assert time.monotonic() - t0 >= 0.14
    t0 = time.monotonic()
    assert arb.claim("COMT1", 5.0, should_stop=lambda: True) is False
    assert time.monotonic() - t0 < 1.0                   # a stop ends the wait at once
    threading.Timer(0.1, arb.release, args=("COMT1",)).start()
    assert arb.claim("COMT1", 3.0) is True               # released meanwhile: claimed
    assert arb.is_claimed("COMT1")


def test_port_claim_holds_while_connected_and_frees_only_its_own_claim(arb):
    from ferrodac.core.serial_connect import PortBusy, port_busy
    c = arb.PortClaim("COMT1")
    c.acquire(timeout=0.0)
    assert c.held and arb.is_claimed("COMT1")
    c.acquire(timeout=0.0)                               # a reconnect: already ours
    c.release()
    assert not c.held and not arb.is_claimed("COMT1")
    assert arb.try_claim("COMT1")                        # a probe takes it…
    c.release()                                          # …a failed device's disconnect
    assert arb.is_claimed("COMT1")                       #    leaves the probe's claim alone
    with pytest.raises(PortBusy) as err:
        c.acquire(timeout=0.1)
    assert port_busy(err.value) and "COMT1 is in use" in str(err.value)
    assert not c.held and arb.is_claimed("COMT1")


def test_probe_claimed_holds_the_port_only_while_probing(arb, monkeypatch):
    settled = []
    monkeypatch.setattr(arb, "_settle", lambda: settled.append(arb.is_claimed("COMT1")))
    seen = []
    assert arb.probe_claimed("COMT1", lambda p: (seen.append(arb.is_claimed(p)), "res")[1]) \
        == (True, "res")
    assert seen == [True] and not arb.is_claimed("COMT1")
    assert settled == [True]                             # settled before the release

    assert arb.try_claim("COMT1")                        # a device is connecting
    called = []
    assert arb.probe_claimed("COMT1", called.append) == (False, None)
    assert called == [] and arb.is_claimed("COMT1")      # never probed, claim untouched
    arb.release("COMT1")


def test_probe_claimed_leaves_a_busy_port_for_the_next_pass(arb, monkeypatch, caplog):
    import serial
    settled = []
    monkeypatch.setattr(arb, "_settle", lambda: settled.append(1))

    def busy(port):
        raise serial.SerialException(
            f"could not open port {port!r}: PermissionError(13, 'Access is denied.', None, 5)")
    with caplog.at_level(logging.DEBUG, logger="ferrodac.core.serial_arbiter"):
        assert arb.probe_claimed("COMT1", busy, who="tpg256a") == (False, None)
        assert arb.probe_claimed("COMT1", busy, who="tpg256a") == (False, None)
    assert not arb.is_claimed("COMT1") and settled == []  # released, nothing to settle
    lines = [r for r in caplog.records if "COMT1 busy for tpg256a" in r.getMessage()]
    assert [r.levelno for r in lines] == [logging.INFO, logging.DEBUG]   # INFO once

    def broken(port):
        raise RuntimeError("driver bug")
    with pytest.raises(RuntimeError):
        arb.probe_claimed("COMT1", broken)               # not busy: propagates…
    assert not arb.is_claimed("COMT1")                   # …and still releases


# -- the serial drivers against Windows open semantics -------------------------------- #
#
# On Windows a second open of a port fails ("Access is denied"), even from the same
# process. Before the claim contract a discovery probe and a device connect could open
# one port at once and whichever came second lost: a connect that lost failed for good,
# a probe that lost cached the port as "not mine" for good. These run each driver's
# REAL discover() and connect() over winserial_fake's exclusive ports.

# (the SDL200 driver only listens, under the same claims)
_PROBING = ("tpg256a", "modbus_temp", "lsc", "keithley6221", "lsa31", "qms200",
            "extech_sdl200")


class _FastTime:
    """A driver module's ``time`` with its sleeps cut to 2 ms (real time otherwise), so
    a probe of a silent port takes milliseconds; the shared time module is untouched."""

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(seconds):
        time.sleep(min(seconds, 0.002))


def _driver(name):
    """(module, device class, make(port) -> a device to connect) for a probing driver."""
    import importlib
    mod = importlib.import_module(f"ferrodac.devices.{name}")
    make = {
        "tpg256a": lambda p: mod.TPG256ADevice(mod.ProbeResult(
            p, 9600, [mod.GaugeInfo(1, "PKR", True, "FullRange CC", True)])),
        "modbus_temp": lambda p: mod.ModbusTempDevice(mod.ModuleInfo(p)),
        "lsc": lambda p: mod.LSCDevice(mod.ProbeResult(
            port=p, serial="L1", firmware="f", product="P",
            schema={"sources": [], "sinks": []})),
        "keithley6221": lambda p: mod.Keithley6221Device(mod.ProbeResult(port=p)),
        "lsa31": lambda p: mod.LSA31Device(mod.ProbeResult(port=p)),
        "qms200": lambda p: mod.QMS200Device(mod.ProbeResult(p, 19200, 4)),
        "extech_sdl200": lambda p: mod.SDL200Device(mod.MeterInfo(p)),
    }[name]
    cls = type(make("COM_X"))
    return mod, cls, make


@pytest.fixture
def winbus(monkeypatch):
    """Windows-exclusive fake ports (winserial_fake) behind pyserial, a fast clock for
    the driver modules, and ``ports(*names)`` to set what pyserial enumerates. The
    test ports are released from the arbiter at teardown."""
    import serial
    import serial.tools.list_ports
    from types import SimpleNamespace

    from winserial_fake import WinSerialBus

    from ferrodac.core import serial_arbiter, serial_connect
    bus = WinSerialBus()
    monkeypatch.setattr(serial, "Serial", bus.Serial)
    monkeypatch.setattr(serial_connect, "time", _FastTime())
    rows: list = []
    monkeypatch.setattr(serial.tools.list_ports, "comports", lambda: list(rows))

    def ports(*names):
        rows[:] = [SimpleNamespace(device=n, serial_number="", location=None, hwid="",
                                   description="", manufacturer="") for n in names]

    def driver(name):
        mod, cls, make = _driver(name)
        monkeypatch.setattr(mod, "time", _FastTime())
        monkeypatch.setattr(cls, "_cache", {})
        for attr in ("_probe_cooldown", "_held"):
            if hasattr(cls, attr):
                monkeypatch.setattr(cls, attr, {})
        return mod, cls, make

    yield SimpleNamespace(bus=bus, ports=ports, driver=driver)
    bus.on_open = None
    if bus.gate is not None:
        bus.gate.set()
    with serial_arbiter.SERIAL_LOCK:
        serial_arbiter.PORTS_IN_USE.difference_update({"COM_W1", "COM_W2"})


def _until(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.005)
    return cond()


@pytest.mark.parametrize("name", _PROBING)
def test_discover_never_opens_a_port_claimed_mid_sweep(name, winbus):
    """The probe list is built at the start of a sweep; a device that starts connecting
    on a port while the sweep is on another one must find that port left alone (the
    claim is checked at the moment of probing), and the port gets no cached verdict:
    once free it is probed on the next pass."""
    from ferrodac.core import serial_arbiter
    _, cls, _ = winbus.driver(name)
    bus = winbus.bus
    winbus.ports("COM_W1", "COM_W2")
    taken: list = []

    def connect_elsewhere(port):          # while the sweep is inside its first port…
        if not taken:
            other = "COM_W2" if port == "COM_W1" else "COM_W1"
            if serial_arbiter.try_claim(other):   # …a device claims the other one
                taken.append(other)
    bus.on_open = connect_elsewhere
    assert cls.discover() == []           # a silent line answers nobody
    bus.on_open = None
    (other,) = taken
    probed = "COM_W1" if other == "COM_W2" else "COM_W2"
    assert bus.of("open", other) == []    # never touched while claimed
    assert bus.of("denied") == []
    assert serial_arbiter.is_claimed(other) and not serial_arbiter.is_claimed(probed)
    assert other not in cls._cache        # no verdict for a port it never probed
    serial_arbiter.release(other)         # the device let go again
    opens = len(bus.of("open", probed))
    assert cls.discover() == []
    assert bus.of("open", other) != []    # probed now
    assert len(bus.of("open", probed)) == opens   # the silent port's verdict is cached
    assert bus.held == {} and bus.of("denied") == []


@pytest.mark.parametrize("name", _PROBING)
def test_a_connect_waits_for_a_probe_in_flight(name, winbus):
    """A connect that starts while a discovery probe holds its port waits for the probe
    to close and release it, then opens: no "Access is denied", whatever the probe's
    verdict. A silent line may fail the connect's identify, never on a busy port, and
    a failed connect leaves no handle open and no claim behind."""
    from ferrodac.core.serial_arbiter import is_claimed
    from ferrodac.core.serial_connect import port_busy
    _, cls, make = winbus.driver(name)
    bus = winbus.bus
    winbus.ports("COM_W1")
    bus.gate = threading.Event()          # the probe's reads block: it stays inside
    disc = threading.Thread(target=cls.discover, name="discovery", daemon=True)
    disc.start()
    assert _until(lambda: bus.of("open", "COM_W1"))
    dev = make("COM_W1")
    errors: list = []

    def connect():
        try:
            dev.connect()
        except Exception as exc:          # noqa: BLE001 — checked below
            errors.append(exc)
    con = threading.Thread(target=connect, name="connect", daemon=True)
    con.start()
    time.sleep(0.2)
    assert bus.of("open", "COM_W1") == [("COM_W1", "discovery")]   # the connect waits
    bus.gate.set()                        # the probe finishes on its own
    disc.join(5)
    con.join(5)
    assert not disc.is_alive() and not con.is_alive()
    assert bus.of("denied") == []
    assert bus.first("open", "COM_W1", "connect") > bus.last("close", "COM_W1", "discovery")
    assert not [e for e in errors if port_busy(e)]
    dev.disconnect()
    assert bus.held == {} and not is_claimed("COM_W1")


def test_qms_control_write_is_lock_free_enqueue():
    """A filament/SEM toggle must enqueue WITHOUT blocking on the io lock the poll
    thread holds for a whole multi-second sweep — the 'toggle takes forever' fix.
    The command lands on _write_q so the poll thread can cut the sweep short and send
    it next cycle (see QMS200Device._drain_scan). The writer (the device's lane) then
    waits for the instrument's ACK: the sink shows the new state only once the poll
    thread has sent it and the instrument acknowledged it."""
    import threading
    import time

    from pfeiffer_fake import FakePfeifferSerial, QMSResponder

    from ferrodac.devices.qms200 import QMS200Device, ProbeResult, _Link

    dev = QMS200Device(ProbeResult(port="COM_TEST", baud=19200, analyzer=0))
    dev._streaming = True
    holding, release = threading.Event(), threading.Event()

    def fake_sweep():                    # the poll thread holds the serial lock
        with dev._io_lock:
            holding.set()
            release.wait(2.0)

    t = threading.Thread(target=fake_sweep)
    t.start()
    assert holding.wait(1.0)
    errors: list = []
    returned = threading.Event()

    def writer():                        # the device's lane
        try:
            dev.write_confirmed("filament", True)
        except Exception as exc:         # noqa: BLE001 — checked below
            errors.append(exc)
        finally:
            returned.set()

    w = threading.Thread(target=writer, daemon=True)
    try:
        t0 = time.monotonic()
        w.start()
        while not dev._write_q and time.monotonic() - t0 < 1.0:
            time.sleep(0.002)
        dt = time.monotonic() - t0
        assert dt < 0.1, f"control write blocked on the sweep lock ({dt:.2f}s)"
        assert [(c.sink_id, c.value) for c in dev._write_q] == [("filament", True)]
        assert dev._sink_values["filament"] is False     # queued, not acknowledged
    finally:
        release.set()
        t.join()
    assert not returned.is_set()                         # still waiting for the ACK
    fake = FakePfeifferSerial(QMSResponder())
    with dev._io_lock:                                   # the poll thread's turn
        dev._link = _Link(fake, "COM_TEST", 19200)
        dev._service_writes()
    assert returned.wait(2.0)
    w.join(2.0)
    assert errors == []
    assert fake.sent[0] == "FIE ,1"
    assert dev._sink_values["filament"] is True


def test_qms_software_sink_writes_stay_off_the_wire():
    """Software-only sinks (average/smoothing/ref_pressure) apply inline and never
    enqueue a serial command — unchanged by the lock-free write override."""
    from ferrodac.devices.qms200 import QMS200Device, ProbeResult

    dev = QMS200Device(ProbeResult(port="COM_TEST", baud=19200, analyzer=0))
    dev.write("average", "8")   # ENUM sink → string option
    dev.write("ref_pressure", 1e-6)
    assert dev._avg_n == 8 and dev._ref_pressure == 1e-6
    assert len(dev._write_q) == 0        # nothing queued for the serial line


def test_sink_cache_cannot_go_stale_after_guard_release():
    """The sink-value cache is updated INSIDE the io guard. Updated after the guard
    is released, a writer descheduled right there (A) lets a later writer (B) take
    the lock, write and cache its value, and then overwrites that cache with its own
    older value: describe() would report 1.0 while the hardware holds 2.0."""
    dev = _Dev()
    a_inside, go, b_done = threading.Event(), threading.Event(), threading.Event()
    who: dict = {}

    class _Guard:                         # the platform lock, plus a pause on A's exit
        def __enter__(self):
            dev._io_lock.acquire()

        def __exit__(self, *exc):
            dev._io_lock.release()
            if threading.get_ident() == who.get("a"):
                b_done.wait(3)            # A stalls here while B writes in full
            return False

    dev._guard = lambda: _Guard()

    def _write(sink, value):
        if value == 1.0:
            a_inside.set()
            go.wait(3)                    # A holds the lock until B is waiting on it
    dev._write = _write

    def writer_a():
        who["a"] = threading.get_ident()
        dev.write("sp", 1.0)

    def writer_b():
        dev.write("sp", 2.0)
        b_done.set()

    ta = threading.Thread(target=writer_a, daemon=True)
    ta.start()
    assert a_inside.wait(2)
    tb = threading.Thread(target=writer_b, daemon=True)
    tb.start()                            # blocks on the io lock A holds
    go.set()
    ta.join(5)
    tb.join(5)
    assert not ta.is_alive() and not tb.is_alive()
    assert dev._sink_values["sp"] == 2.0  # the last write to complete wins


def test_set_option_rolls_back_on_failure():
    """set_option stores the value before _on_option runs (drivers read it there), and
    puts the previous value back when _on_option raises."""
    seen: list = []
    dev = _Dev(options=[Option("mode", "Mode", kind="text", value="a")])

    def _on_option(key, value):
        seen.append(dev._option_values[key])
        if value == "bad":
            raise RuntimeError("refused")
    dev._on_option = _on_option

    dev.set_option("mode", "b")
    assert dev._option_values["mode"] == "b"
    with pytest.raises(RuntimeError, match="refused"):
        dev.set_option("mode", "bad")
    assert dev._option_values["mode"] == "b"           # rolled back to the old value
    assert seen == ["b", "bad"]                         # the new value, during _on_option


def test_poll_sleep_wakes_for_pending_work():
    """The poll loop's inter-cycle sleep ends early once the driver reports pending
    work (_poll_wake): at a slow rate (0.02 Hz, a 50 s cycle) a queued control must
    not wait out the whole interval."""
    import time

    dev = _Dev()
    reads: list = []
    second = threading.Event()
    wake = threading.Event()

    def _read(src):
        reads.append(time.monotonic())
        if len(reads) >= 2:
            second.set()
        return 1.0, 0
    dev._read = _read
    dev._poll_wake = wake.is_set
    dev._rate_hz = 0.02
    dev.start(lambda r: None)
    try:
        deadline = time.monotonic() + 2.0
        while not reads and time.monotonic() < deadline:
            time.sleep(0.005)
        assert reads, "the first read never ran"
        assert not second.wait(0.2)              # asleep: the cycle is 50 s
        t0 = time.monotonic()
        wake.set()                               # work arrives
        assert second.wait(0.5), "the sleep did not end for pending work"
        assert time.monotonic() - t0 < 0.5
    finally:
        wake.clear()
        dev.stop()


class _FailingReadDev(BaseDevice):
    driver = "pollfailtest"

    def __init__(self):
        super().__init__("pollfail:1", "PF", Interface(kind="sim"),
                         sources=[Source(id="ch", name="ch")])

    def _read(self, src):
        raise OSError("gauge unplugged")


def test_poll_read_failure_is_reported_rate_limited(caplog):
    """A failing _read still yields a NaN / status-1 reading per cycle, but is no
    longer invisible: reported (rate-limited, errors.report) and named in
    last_error (exception policy R3/R4)."""
    dev = _FailingReadDev()
    got = []

    def emit(r):
        got.append(r)
        if len(got) >= 10:
            dev._streaming = False               # ends _poll_loop after this cycle

    dev._emit, dev._streaming, dev._rate_hz = emit, True, 1000.0
    with caplog.at_level(logging.WARNING, logger="ferrodac.core.base"):
        dev._poll_loop()                         # runs on this thread until stopped
    assert len(got) == 10
    assert all(math.isnan(r.value) and r.status == 1 for r in got)
    warns = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warns) == 3
    assert "pollfail:1/ch" in warns[0].getMessage() and warns[0].exc_info is not None
    assert "OSError" in dev._last_error and "gauge unplugged" in dev._last_error
    assert "OSError" in (dev.describe().last_error or "")


def _poll_cycles(dev, n):
    """Run dev._poll_loop on this thread for ``n`` readings; return them."""
    got = []

    def emit(r):
        got.append(r)
        if len(got) >= n:
            dev._streaming = False

    dev._emit, dev._streaming, dev._rate_hz = emit, True, 1000.0
    dev._poll_loop()
    return got


def test_the_cycle_hook_runs_once_per_cycle_and_a_fault_in_it_costs_no_reading(caplog):
    """BaseDevice._before_cycle: before the channels are read, under the io guard."""
    class _Dev(BaseDevice):
        driver = "hooktest"

        def __init__(self):
            super().__init__("hook:1", "H", Interface(kind="sim"),
                             sources=[Source(id="a", name="a"), Source(id="b", name="b")])
            self.log = []

        def _before_cycle(self):
            assert self._io_lock._is_owned()
            self.log.append("hook")
            if self.log.count("hook") == 2:
                self._sources = [*self._sources, Source(id="c", name="c")]
                raise ValueError("odd reply")

        def _read(self, src):
            self.log.append(src.id)
            return 1.0, 0
    dev = _Dev()
    with caplog.at_level(logging.WARNING, logger="ferrodac.core.base"):
        got = _poll_cycles(dev, 5)
    assert dev.log == ["hook", "a", "b", "hook", "a", "b", "c"]   # new channel at once
    assert len(got) == 5 and dev._last_error is None
    assert [r.getMessage() for r in caplog.records if "odd reply" in r.getMessage()]


def test_poll_read_error_clears_on_recovery_and_never_replaces_another_error():
    dev = _FailingReadDev()
    calls = []

    def flaky(src):
        calls.append(src.id)
        if len(calls) <= 2:
            raise OSError("glitch")
        return 1.0, 0

    dev._read = flaky
    got = _poll_cycles(dev, 3)
    assert [r.status for r in got] == [1, 1, 0]
    assert dev._last_error is None                   # the source reads again: cleared

    dev2 = _FailingReadDev()
    dev2._last_error = "link lost — auto-reconnecting"    # set elsewhere (supervisor)
    _poll_cycles(dev2, 2)
    assert dev2._last_error == "link lost — auto-reconnecting"
