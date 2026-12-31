"""A found port is left alone, a connect goes first (core.serial_arbiter, DESIGN §5.5).

The first half runs the REAL discover() of the nine serial drivers, pass by pass, over a
bench on a fake clock: a port has an adapter and an instrument, and each driver's probe is
replaced by a look that says yes to its own instrument, in the driver's own result type
(that the real probes are sure of real answers is pinned in each driver's test file, with
port_looks.others_kept_away). So what is tested is who looks where and when: the drivers'
caches, their second looks after 15 or 30 s, and the arbiter between them.

The second half is about connects: single-threaded where the arbiter alone is meant, over
the manager's own lane where the pauses between its tries are.

No port is opened anywhere in this file, and nothing depends on how busy the PC is.
"""
import importlib
import threading
import time
from types import SimpleNamespace

import pytest
import serial
import serial.tools.list_ports
from faults import FakeClock
from modbus_fake import FakeModbusSerial
from modbus_fake import FakePort as ModbusPort
from pfeiffer_fake import FakePfeifferSerial, FakePort, QMSResponder, TPGResponder
from winserial_fake import access_denied

from ferrodac.core import base as base_mod
from ferrodac.core import manager as manager_mod
from ferrodac.core import serial_arbiter as arb
from ferrodac.core import serial_connect
from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, Status
from ferrodac.core.manager import DeviceManager

PORT = "COM_F1"
PASS_S = 2.0                                  # a discovery pass starts every two seconds
LOOK_S = 0.5                                  # what a look costs on this bench

# In the order discovery runs them (by driver id).
DRIVERS = {"edwards_next": "EdwardsNextDevice", "extech_sdl200": "SDL200Device",
           "inficon_bpg400": "BPG400Device", "keithley6221": "Keithley6221Device",
           "lsa31": "LSA31Device", "lsc": "LSCDevice", "modbus_temp": "ModbusTempDevice",
           "qms200": "QMS200Device", "tpg256a": "TPG256ADevice"}
GUESSES = ("modbus_temp", "qms200")
SURE = tuple(d for d in DRIVERS if d not in GUESSES)
LOOK_AGAIN = ("extech_sdl200", "inficon_bpg400", "lsc")     # after 30 s, at a port they said no to


def _module(name):
    return importlib.import_module(f"ferrodac.devices.{name}")


def _answers(name, mod):
    """(the name of the driver's probe, its yes for a port, its no)."""
    if name == "edwards_next":
        return "probe", lambda p: mod._Verdict("pump", mod.PumpInfo(
            mod.Candidate("serial", p), 1, mod.PumpIdentity("nEXT-P1", serial="A1"))), \
            lambda: mod._Verdict("silent")
    if name == "extech_sdl200":
        return "listen", lambda p: mod.Verdict("meter", mod.MeterInfo(p)), \
            lambda: mod.Verdict("silent")
    if name == "inficon_bpg400":
        return "listen", lambda p: mod.Verdict("gauge", mod.GaugeInfo(p, 10, "1.0", "mbar")), \
            lambda: mod.Verdict("silent")
    return "probe_port", {
        "keithley6221": lambda p: mod.ProbeResult(port=p),
        "lsa31": lambda p: mod.ProbeResult(port=p),
        "lsc": lambda p: mod.ProbeResult(port=p, serial="L1", firmware="f", product="P",
                                         schema={"sources": [], "sinks": []}),
        "modbus_temp": lambda p: mod.ModuleInfo(p),
        "qms200": lambda p: mod.ProbeResult(p, 19200, 4),
        "tpg256a": lambda p: mod.ProbeResult(
            p, 9600, [mod.GaugeInfo(1, "PKR", True, "FullRange CC", True)]),
    }[name], lambda: None


class _Bench:
    """Ports, what is on them, and the discovery passes over them. ``answers`` says for a
    port which drivers recognise what is there; ``looks`` is every look (driver, port, when)."""

    def __init__(self, monkeypatch):
        self.clock = FakeClock()
        self.time = SimpleNamespace(monotonic=self.clock, sleep=self.clock.advance,
                                    time=time.time)
        monkeypatch.setattr(arb, "time", self.time)
        self.rows: dict = {}                       # port -> its pyserial row
        self.answers: dict = {}                    # port -> the drivers that say yes there
        self.busy: set = set()                     # ports another program holds
        self.looks: list = []
        self.previous: dict = {}
        self.drivers: list = []
        monkeypatch.setattr(serial.tools.list_ports, "comports",
                            lambda *a, **k: list(self.rows.values()))
        for name, cls_name in DRIVERS.items():
            mod = _module(name)
            cls = getattr(mod, cls_name)
            monkeypatch.setattr(mod, "time", self.time)
            for attr in ("_cache", "_probe_cooldown", "_held"):
                if hasattr(cls, attr):
                    monkeypatch.setattr(cls, attr, {})
            probe, yes, no = _answers(name, mod)
            monkeypatch.setattr(mod, probe, self._look(name, yes, no))
            self.drivers.append(cls)
        edwards = _module("edwards_next")          # its other ways in: not this bench's
        monkeypatch.setattr(edwards, "usb_candidates", lambda skip_paths=(): [])
        monkeypatch.setattr(edwards, "check_windows_drivers", lambda: [])

    def _look(self, name, yes, no):
        def look(where):
            port = getattr(where, "where", where)  # Edwards passes a Candidate
            self.looks.append((name, port, self.clock()))
            self.clock.advance(LOOK_S)
            if port in self.busy:
                raise access_denied(port)
            return yes(port) if name in self.answers.get(port, ()) else no()
        return look

    def plug(self, port, *answers, adapter="SN1"):
        pump = "edwards_next" in answers           # the adapter is inside the pump
        self.rows[port] = SimpleNamespace(
            device=port, serial_number=adapter, location="1-1:1.0", description="",
            manufacturer="", hwid=f"USB SER={adapter}",
            vid=0x25CD if pump else 0x0403, pid=0x0010 if pump else 0x6001)
        self.answers[port] = answers

    def unplug(self, port):
        del self.rows[port], self.answers[port]

    def scan(self, seconds=0.0) -> set:
        """Passes for ``seconds`` (at least one); the (driver, port) offered by the last."""
        end = self.clock() + seconds
        while True:
            with arb.port_scan():
                self.previous = manager_mod._discovery_pass(
                    self.drivers, self.previous, threading.Event(), lambda found: None,
                    self._broken, clock=self.clock)
            offered = {(d.driver, d.describe().interface.params["port"])
                       for found in self.previous.values() for d in found}
            self.clock.advance(PASS_S)
            if self.clock() >= end:
                return offered

    @staticmethod
    def _broken(drv):
        raise AssertionError(f"{drv.__name__}.discover() raised")

    def lookers(self, since=0, port=PORT) -> list:
        """The drivers that looked at ``port``, in order, from look number ``since`` on."""
        return [name for name, p, _ in self.looks[since:] if p == port]


@pytest.fixture
def bench(monkeypatch):
    yield _Bench(monkeypatch)
    arb.release(PORT)


def _found(bench, name, port=PORT) -> int:
    """Put ``name``'s instrument on ``port`` and let it be found, and check that the other
    drivers leave it alone; returns the number of looks so far."""
    bench.plug(port, name)
    assert bench.scan() == {(name, port)}
    assert bench.scan(5 * PASS_S) == {(name, port)}
    assert bench.lookers(port=port)[-1] == name    # (the next ones used to look now)
    return len(bench.looks)


# -- a found port is left alone ------------------------------------------------------------ #

@pytest.mark.parametrize("name", SURE)
def test_the_other_drivers_leave_a_found_port_alone(name, bench):
    """Once a driver has recognised its instrument for sure, no other driver looks at that
    port, not in minutes, not those that look again every 30 s; only its own driver does,
    now and then, on their behalf. And it is offered all the time."""
    order = list(DRIVERS)
    bench.plug(PORT, name)
    assert bench.scan() == {(name, PORT)}
    before = order[:order.index(name) + 1]         # up to its driver, in the usual order
    if name != "edwards_next":                     # (the pump driver opens only pump ports)
        before.remove("edwards_next")
    assert bench.lookers() == before
    n = len(bench.looks)
    minutes = 3
    assert bench.scan(minutes * 60) == {(name, PORT)}
    assert set(bench.lookers(n)) == {name}
    assert len(bench.lookers(n)) <= minutes * 60 / arb.FOUND_CHECK_S


def test_a_silent_port_is_looked_at_by_all_in_the_usual_order(bench):
    """A "no" keeps nobody away, and the order in which the drivers look is what it was."""
    bench.plug(PORT)
    bench.rows[PORT].vid = 0x25CD                  # a port the pump driver looks at, too
    assert bench.scan() == set()
    assert bench.lookers() == list(DRIVERS)


@pytest.mark.parametrize("guess", GUESSES)
def test_a_guess_keeps_nobody_away(guess, bench):
    """The Modbus module's and the QMS's evidence is weak: another instrument may give it.
    Were they left alone, the real instrument would never be offered; so it is, next to
    the guess, as it always was."""
    bench.plug(PORT, guess, "tpg256a")
    assert bench.scan(2 * PASS_S) == {(guess, PORT), ("tpg256a", PORT)}


def test_of_two_sure_drivers_the_first_is_offered_alone(bench):
    """Both would have to recognise their own instrument's name in one answer: no
    instrument does that, and if one did, one offer that works beats two for one device."""
    bench.plug(PORT, "keithley6221", "tpg256a")
    assert bench.scan(120.0) == {("keithley6221", PORT)}


class _Extension(BaseDevice):
    """A driver as docs/writing-a-driver.md has shown it since 1.0: it knows nothing of
    sure finds. Its instrument is on every port."""
    driver = "extension"
    _cache: dict = {}

    def __init__(self, port):
        super().__init__(f"ext:{port}", "Ext", Interface("serial", {"port": port}))

    @classmethod
    def discover(cls):
        present = {p.device for p in arb.discovery_ports()}
        for p in present - set(cls._cache):
            ran, res = arb.probe_claimed(p, lambda port: port, who=cls.driver)
            if ran:
                cls._cache[p] = res
        return [cls(p) for p in cls._cache]


@pytest.mark.parametrize("extension_first", [False, True])
def test_an_extension_looks_everywhere_and_keeps_nobody_away(extension_first, bench,
                                                             monkeypatch):
    """An extension's driver need not change: it looks at a port ours has found (it may be
    for the same instrument, and the user chooses), and what it finds keeps ours out of
    nothing."""
    monkeypatch.setattr(_Extension, "_cache", {})
    if not extension_first:
        n = _found(bench, "keithley6221")
    bench.drivers.insert(0 if extension_first else len(bench.drivers), _Extension)
    bench.plug(PORT, "keithley6221")
    assert bench.scan() == {("extension", PORT), ("keithley6221", PORT)}
    if not extension_first:
        assert bench.lookers(n) == []              # ours still leave it alone


@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize("name", SURE)
def test_a_subclass_of_our_driver_is_offered_next_to_it(name, first, bench):
    """An extension may build on one of our drivers and inherits its discover(), what is
    sure included. The two know the same instrument: neither hides the other."""
    ours = bench.drivers[list(DRIVERS).index(name)]
    own = {a: {} for a in ("_cache", "_probe_cooldown", "_held") if hasattr(ours, a)}
    mine = type("Mine", (ours,), {"driver": "mine", **own})
    bench.drivers.insert(0 if first else len(bench.drivers), mine)
    bench.plug(PORT, name)
    assert bench.scan(2 * PASS_S) == {(name, PORT), ("mine", PORT)}


# -- when the verdict ends ----------------------------------------------------------------- #

def test_a_find_ends_when_the_port_is_gone(bench):
    n = _found(bench, "keithley6221")
    bench.unplug(PORT)
    assert bench.scan() == set()
    bench.plug(PORT, "tpg256a")                    # the same adapter, another instrument
    assert bench.scan() == {("tpg256a", PORT)}
    assert bench.lookers(n) == [d for d in DRIVERS if d != "edwards_next"]


@pytest.mark.parametrize("change", ["serial_number", "location", "hwid"])
def test_a_find_ends_when_another_adapter_has_the_name(change, bench):
    """Between two passes one adapter goes and the next one gets its name (Windows does
    that with COM numbers): no list of names shows it, the adapter does."""
    n = _found(bench, "keithley6221")
    bench.answers[PORT] = ("tpg256a",)
    setattr(bench.rows[PORT], change, "another")
    assert ("tpg256a", PORT) in bench.scan()
    assert bench.lookers(n)[-4:] == ["lsc", "modbus_temp", "qms200", "tpg256a"]


def test_a_find_ends_when_a_device_has_taken_the_port(bench):
    """Added, then removed again, and meanwhile the cable went to another instrument: all
    may look at once, not after the next FOUND_CHECK_S."""
    n = _found(bench, "keithley6221")
    device = arb.PortClaim(PORT)
    device.acquire()
    bench.answers[PORT] = ("tpg256a",)
    bench.scan()
    assert bench.lookers(n) == []                  # a claimed port is nobody's to look at
    device.release()
    assert ("tpg256a", PORT) in bench.scan()


@pytest.mark.parametrize("then", ["extech_sdl200", "inficon_bpg400", "lsa31", "lsc",
                                  "modbus_temp", "qms200", "tpg256a"])
def test_an_instrument_swapped_behind_the_same_adapter_is_found(then, bench, caplog):
    """No port list shows it. The find is checked at most every FOUND_CHECK_S when others
    want to look, and ends when its own driver does not recognise it any more. The drivers
    that look again after 30 s wait no longer than that, and the others, which used to have
    said no for good by now, find theirs at all."""
    _found(bench, "keithley6221")
    bench.scan(60.0)
    bench.answers[PORT] = (then,)
    swapped = bench.clock()
    with caplog.at_level("INFO", logger=arb.log.name):
        while (then, PORT) not in bench.scan():
            assert bench.clock() - swapped < 120.0, f"{then} never found"
    found = next(t for name, _, t in reversed(bench.looks) if name == then)
    assert found - swapped <= 30.0                 # what the re-look took at most
    assert f"{PORT} no longer answers as keithley6221" in caplog.text


def test_the_check_comes_before_the_second_looks():
    """The 30 s after which three drivers look again at a port they said no to is the
    longest a swapped instrument of theirs has ever waited: the check must be sooner."""
    assert all(arb.FOUND_CHECK_S < _module(d).PROBE_RETRY_S for d in LOOK_AGAIN)


def test_a_busy_port_is_no_reason_to_end_a_find(bench):
    """Another program has the port when the find is due for a check: that says nothing
    about the instrument, and the check is not tried again on every pass."""
    n = _found(bench, "keithley6221")
    bench.busy.add(PORT)
    bench.scan(3 * arb.FOUND_CHECK_S)
    assert set(bench.lookers(n)) == {"keithley6221"} and len(bench.lookers(n)) <= 3
    bench.busy.clear()
    assert bench.scan(60.0) == {("keithley6221", PORT)}
    assert set(bench.lookers(n)) == {"keithley6221"}


# -- a connect goes first ------------------------------------------------------------------ #

@pytest.fixture
def quick(monkeypatch):
    """The arbiter without its settle time; the port free at the end."""
    monkeypatch.setattr(arb, "CLOSE_SETTLE_S", 0.0)
    yield
    arb.release(PORT)


def _probe(port=PORT) -> bool:
    """A discovery driver tries its luck: True when it got into the port."""
    return arb.probe_claimed(port, lambda p: "seen", who="tpg256a")[0]


@pytest.mark.parametrize("given_up", [False, True])
def test_no_probe_starts_while_a_connect_waits_for_the_port(given_up, quick, monkeypatch):
    """A probe in flight ends while a connect waits, and the next driver is at the port
    before the connect looks again: it is turned away, else the connect meets one probe
    after the other. A connect that is given up while it waits stops counting."""
    clock = FakeClock()
    tried: list = []

    def sleep(seconds):                            # the connect waits: meanwhile…
        clock.advance(seconds)
        arb.release(PORT)                          # …the probe in flight is done
        tried.append(_probe())
        if given_up:
            arb.try_claim(PORT)                    # (some other device has it now)
    monkeypatch.setattr(arb, "time", SimpleNamespace(monotonic=clock, sleep=sleep))
    assert arb.try_claim(PORT)                     # a probe in flight
    got = arb.claim(PORT, 3.0, should_stop=lambda: given_up and len(tried) == 3)
    assert got is not given_up
    assert tried == [False] * (3 if given_up else 1)
    arb.release(PORT)
    assert _probe()                                # nobody wants it any more


def test_a_waiting_connect_holds_up_no_other_connect(quick):
    """Wanting a port keeps probes away, never a connect; and two connects that want it
    count as two: the end of one does not let the probes in on the other."""
    with arb.connect_wanted(PORT):
        with arb.connect_wanted(PORT):
            assert not _probe()
            assert arb.claim(PORT, 0.0)            # another device, at once
            arb.release(PORT)
        assert not _probe()
        assert _probe("COM_F2")                    # it is about this port alone
    assert _probe()


@pytest.mark.parametrize("name", DRIVERS)
def test_a_device_names_the_port_its_driver_claims(name, bench):
    """The manager and the reconnect want the port the interface names, the probes and the
    device claim the one the driver found: one name, or the wish keeps nobody away."""
    bench.plug(PORT, name)
    bench.scan()
    (dev,) = [d for found in bench.previous.values() for d in found]
    assert manager_mod._port_of(dev) == dev._port_claim.port == PORT


class _Active(BaseDevice):
    """An active serial device: ``answers`` says whether its instrument does."""
    driver = "active"
    reconnectable = True
    reconnect_backoff = 5.0

    def __init__(self):
        super().__init__(f"active:{PORT}", "A", Interface("serial", {"port": PORT}))
        self._port_claim = arb.PortClaim(PORT)
        self.answers = self.present = True
        self.let_go: list = []                     # did a probe get in as it let the port go

    def _connect(self):
        self._port_claim.acquire(should_stop=lambda: self._stop_requested)
        if not self.answers:
            self._port_claim.release()
            raise RuntimeError("no answer")

    def _disconnect(self):
        self._port_claim.release()
        self.let_go.append(_probe())

    def _link_healthy(self):
        return self.answers

    def _port_present(self):
        return self.present


@pytest.fixture
def active(quick, monkeypatch):
    """(an active device, the clock its reconnect supervisor and the arbiter go by)."""
    clock = FakeClock()
    for mod in (arb, base_mod):
        monkeypatch.setattr(mod, "time", SimpleNamespace(monotonic=clock, sleep=clock.advance,
                                                         time=time.time))
    dev = _Active()
    dev.connect()
    yield dev, clock
    dev.disconnect()


def _cycles(dev, clock, seconds) -> list:
    """The poll cycles of ``seconds``, once a second, a probe trying its luck after each."""
    looked = []
    for _ in range(int(seconds)):
        dev._supervise()
        looked.append(_probe())
        clock.advance(1.0)
    return looked


def test_no_probe_starts_while_a_lost_link_is_reconnected(active):
    """A pump is switched off and on: its device lets the port go and tries again every
    five seconds. A probe that got in between held the port for 16 s, with the pump back
    and its readings missing."""
    dev, clock = active
    dev.answers = False
    assert not any(_cycles(dev, clock, 20)) and dev.status == Status.ERROR
    assert dev.let_go == [False]
    dev.answers = True
    assert not any(_cycles(dev, clock, dev.reconnect_backoff + 1))
    assert dev.status == Status.CONNECTED
    dev._disconnect()
    assert dev.let_go == [False, True]             # connected again it wanted no more


@pytest.mark.parametrize("ends", ["removed", "removed as the link is lost", "port gone",
                                  "not back in time"])
def test_a_lost_device_does_not_keep_the_port_for_ever(ends, active, monkeypatch):
    """When the device is removed, and when another instrument may be there by now: the
    port was gone, or the device's own has not come back for a while. The device is still
    in the list then, and goes on trying."""
    dev, clock = active
    dev.answers = False
    if ends == "removed as the link is lost":      # stop() gave up waiting for this cycle
        monkeypatch.setattr(dev, "_link_healthy", lambda: dev.stop() or False)
        dev._supervise()
        assert _probe()
        return
    assert not any(_cycles(dev, clock, 10))
    if ends == "removed":
        dev.stop()
    elif ends == "port gone":
        dev.present = False
        dev._supervise()
        dev.present = True
    else:
        assert not any(_cycles(dev, clock, base_mod.LINK_LOST_FIRST_S - 10))
    assert all(_cycles(dev, clock, 20))
    if ends != "removed":
        dev.answers = True
        _cycles(dev, clock, dev.reconnect_backoff + 1)
        assert dev.status == Status.CONNECTED


def test_a_device_added_again_waits_for_the_probe_in_flight(quick, monkeypatch):
    """Removed and added again within one discovery pass it is the same object. Its stop()
    is history then: a connect that did not wait for the port failed after 12 s, while a
    probe can hold it for 16."""
    dev = _Active()
    dev.connect()
    dev.disconnect()
    clock = FakeClock()
    monkeypatch.setattr(arb, "time", SimpleNamespace(
        monotonic=clock, sleep=lambda s: (clock.advance(s), arb.release(PORT))))
    assert arb.try_claim(PORT)                     # a probe in flight, done while we wait
    dev.connect()
    assert dev.status == Status.CONNECTED
    dev.disconnect()


class _Connecting(BaseDevice):
    """_connect fails with ``errors`` one by one, then succeeds; before each try a
    discovery driver tries its luck (``probed``)."""
    driver = "connecting"

    def __init__(self, *errors):
        super().__init__(f"connecting:{PORT}", "C", Interface("serial", {"port": PORT}))
        self.errors = list(errors)
        self.tries = 0
        self.probed: list = []

    def _connect(self):
        self.tries += 1
        self.probed.append(_probe())
        if self.errors:
            raise self.errors.pop(0)


def _spin(app, cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    return cond()


BUSY = [access_denied(PORT) for _ in range(9)]


@pytest.mark.parametrize("how, errors, tries", [
    ("connects", BUSY[:2], 3), ("fails for good", BUSY, 7),
    ("fails otherwise", [access_denied(PORT), RuntimeError("not an LSC on this port")], 2),
    ("breaks in the pause", BUSY, 1)])
def test_no_probe_starts_from_the_first_try_to_the_last(how, errors, tries, qapp, quick,
                                                        monkeypatch):
    """The manager tries a busy port again after a pause: in the pause, too, somebody
    wants to connect to it (a pause of 4 s was enough for the next driver to take the port
    for 16). However the connect ends, the probes may look again afterwards."""
    monkeypatch.setattr(manager_mod, "CONNECT_BUSY_RETRY_S", (0.01,) * 6)
    paused: list = []
    real_backoff = DeviceManager._backoff
    monkeypatch.setattr(DeviceManager, "_backoff", staticmethod(
        lambda lane, s: (paused.append(_probe()), real_backoff(lane, s))[1]))
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Connecting(*errors)
    if how == "breaks in the pause":
        def broken():
            if dev.tries:
                raise RuntimeError("a driver's bug")
        dev.mark_connecting = broken
    try:
        mgr.add_user_device(dev, user=False)
        assert _spin(qapp, lambda: dev.tries == tries and _probe())    # …and now one does
        assert dev.probed == [False] * tries and not any(paused)
        assert len(paused) == (0 if how == "breaks in the pause" else tries - 1)
        assert (dev.status == Status.CONNECTED) is (how == "connects")
    finally:
        mgr.stop()


def test_a_device_removed_in_the_pause_wants_its_port_no_more(qapp, quick, monkeypatch):
    monkeypatch.setattr(manager_mod, "CONNECT_BUSY_RETRY_S", (600.0,) * 6)
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Connecting(*BUSY)
    try:
        mgr.add_user_device(dev, user=False)
        assert _spin(qapp, lambda: dev.tries == 1)
        assert not _probe()                        # ten minutes of pause ahead
        mgr.remove(dev.instance_id)
        assert _spin(qapp, _probe)
        assert dev.tries == 1 and dev.probed == [False]
    finally:
        mgr.stop()


def test_a_device_without_a_port_connects_as_ever(qapp, quick):
    """A camera or a simulation names no port, and an interface may carry no parameters."""
    mgr = DeviceManager([], engine=None, registry=None)
    dev = _Connecting()
    dev.describe().interface.params.clear()
    try:
        mgr.add_user_device(dev, user=False)
        assert _spin(qapp, lambda: dev.status == Status.CONNECTED)
    finally:
        mgr.stop()


def test_the_tries_of_a_connect_outlast_the_slowest_probe(monkeypatch):
    """The probe in flight when Add is pressed cannot be stopped, only waited for: the QMS
    200's holds a silent port for two baud rates of eight seconds, under one claim."""
    clock = FakeClock()
    mod = _module("qms200")

    class Silent:
        def __init__(self, timeout):
            self.timeout, self.is_open, self.in_waiting = timeout, True, 0

        def read_until(self, *a, **k):
            clock.advance(self.timeout)
            return b""

        def write(self, data):
            return len(data)

        def flush(self):
            pass

        reset_input_buffer = flush

        def close(self):
            self.is_open = False
    for m in (mod, serial_connect, arb):
        monkeypatch.setattr(m, "time", SimpleNamespace(monotonic=clock, sleep=clock.advance))
    monkeypatch.setattr(mod, "_open_serial", lambda port, baud, timeout=0.8: Silent(timeout))
    t0 = clock()
    assert arb.probe_claimed(PORT, mod.probe_port) == (True, None)
    slowest = clock() - t0
    assert slowest > 12.0                          # more than the pauses alone (11.75 s)
    pauses = manager_mod.CONNECT_BUSY_RETRY_S
    assert (len(pauses) + 1) * arb.CONNECT_CLAIM_WAIT_S + sum(pauses) > 1.5 * slowest


# -- the exclusive open ---------------------------------------------------------------------- #

@pytest.mark.parametrize("name", ["keithley6221", "modbus_temp", "qms200", "tpg256a"])
def test_the_open_is_exclusive_on_linux(name, monkeypatch):
    """Without it a second program (or a second ferroDAC) opens the port on Linux as if
    nothing were, and both read half of every answer. Windows opens exclusively anyway,
    and pyserial refuses the argument there."""
    mod = _module(name)
    asked: list = []

    def refuse(*a, **kw):
        asked.append(kw)
        raise access_denied(PORT)
    monkeypatch.setattr(mod.serial, "Serial", refuse)
    for platform in ("linux", "win32"):
        monkeypatch.setattr(serial_connect.sys, "platform", platform)
        with pytest.raises(serial.SerialException):
            mod.Keithley6221(PORT).open() if name == "keithley6221" \
                else mod._open_serial(PORT, 9600)
    assert asked[0].get("exclusive") is True and "exclusive" not in asked[1]


@pytest.mark.parametrize("name", ["modbus_temp", "qms200", "tpg256a"])
def test_a_connected_device_can_be_checked_on_an_exclusive_port(name, monkeypatch):
    """BaseDevice.check() connects a device that may be connected already. With the port
    open exclusively a second open is refused, and the failed connect would take the
    running device's claim with it: the link is closed first (as on Windows it had to be
    all along)."""
    mod = _module(name)
    clock = FakeClock()
    monkeypatch.setattr(mod, "time", SimpleNamespace(monotonic=clock, sleep=clock.advance,
                                                     time=time.time))
    fake, port = {
        "modbus_temp": lambda: (f := FakeModbusSerial(), ModbusPort(f)),
        "qms200": lambda: (f := FakePfeifferSerial(QMSResponder(), clock=clock), FakePort(f)),
        "tpg256a": lambda: (f := FakePfeifferSerial(TPGResponder()), FakePort(f)),
    }[name]()
    fake.is_open = False

    def open_exclusively(p, *a, **k):
        if fake.is_open:
            raise access_denied(p)
        return port(p, *a, **k)
    monkeypatch.setattr(mod, "_open_serial", open_exclusively)
    dev = getattr(mod, DRIVERS[name])(mod.probe_port(PORT))
    dev.connect()
    try:
        result = dev.check()
        assert result.ok, result.summary
        assert fake.is_open and arb.is_claimed(PORT)
    finally:
        dev.disconnect()
    assert not fake.is_open and not arb.is_claimed(PORT)
