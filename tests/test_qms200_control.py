"""QMS 200 control writes: the shown state is what the instrument acknowledged.

A filament / SEM / detector / HV write is queued for the poll thread, which sends
it between sweeps. ``write_confirmed`` (the DeviceManager's lane write) waits for
the instrument's ACK: the sink's value changes only once the command is ACKed (and
read back), a NAK / link drop / disconnect / timeout raises, and a command that
never reached the wire is withdrawn so it can never apply later. After a reopen the
real control state is read back from the instrument (no automatic retry of a
failed command).

The writer runs on a helper thread (as on the device's lane) and the test thread
plays the poll thread by calling ``_service_writes``, against ``QMSResponder``
behind ``FakePfeifferSerial`` (tests/pfeiffer_fake.py). Real time: the waits are
bounded by short timeouts.
"""

import threading
import time
from functools import partial

import pytest
from pfeiffer_fake import FakePfeifferSerial, QMSResponder

import ferrodac.devices.qms200 as mod
from ferrodac.core.devicelane import DONE, FAILED, DeviceLane, LaneOp
from ferrodac.devices.qms200 import ProbeResult, QMS200Device, _Link

PORT = "COM_TEST"


def _dev(streaming: bool = True) -> QMS200Device:
    dev = QMS200Device(ProbeResult(PORT, 19200, 0))
    dev._streaming = streaming
    return dev


def _fake(**settings) -> FakePfeifferSerial:
    resp = QMSResponder()
    resp.settings.update(settings)
    return FakePfeifferSerial(resp)


class _Writer:
    """``dev.write_confirmed(sink_id, value)`` on a helper thread (the lane)."""

    def __init__(self, dev, sink_id, value):
        self.error = None
        self.returned = threading.Event()
        self._t = threading.Thread(target=self._run, args=(dev, sink_id, value),
                                   daemon=True)
        self._t.start()

    def _run(self, dev, sink_id, value):
        try:
            dev.write_confirmed(sink_id, value)
        except Exception as exc:          # noqa: BLE001 — inspected by the test
            self.error = exc
        finally:
            self.returned.set()

    def join(self, timeout=2.0):
        assert self.returned.wait(timeout), "writer still waiting"
        self._t.join(timeout)


def _wait_queued(dev, n=1, timeout=1.0):
    deadline = time.monotonic() + timeout
    while len(dev._write_q) < n:
        assert time.monotonic() < deadline, "the command never reached _write_q"
        time.sleep(0.005)


def test_state_shown_only_after_ack():
    dev = _dev()
    w = _Writer(dev, "filament", True)
    _wait_queued(dev)
    assert dev._sink_values["filament"] is False         # queued: not shown yet
    assert not w.returned.wait(0.1)                      # waiting for the ACK
    fake = _fake(FIE=0)
    dev._link = _Link(fake, PORT, 19200)
    dev._service_writes()                                # the poll thread's turn
    w.join()
    assert w.error is None
    assert dev._sink_values["filament"] is True
    assert fake.sent == ["FIE ,1", "FIE"]                # the command, then its read-back
    assert dev.take_sink_dirty()


def test_read_back_wins_over_the_commanded_value():
    """The read-back is what the instrument holds, not what was sent."""
    dev = _dev()
    w = _Writer(dev, "sem_voltage", 1249.6)
    _wait_queued(dev)
    fake = _fake()
    fake.responder.answer = lambda m, _a=fake.responder.answer: (
        "1180" if m == "SHV" else _a(m))                 # the unit clamped it
    dev._link = _Link(fake, PORT, 19200)
    dev._service_writes()
    w.join()
    assert w.error is None
    assert fake.sent == ["SHV ,1250", "SHV"]
    assert dev._sink_values["sem_voltage"] == 1180.0


class _DeadReadbackLink(_Link):
    """A link whose port dies between the ACK and the read-back: the read-back
    query raises the OSError (SerialException) a vanished port gives."""

    def __init__(self, *args, dead: str, **kw):
        super().__init__(*args, **kw)
        self._dead = dead

    def query(self, mnemonic, *args, **kw):
        if mnemonic == self._dead:
            raise OSError("port vanished")
        return super().query(mnemonic, *args, **kw)


def test_readback_error_after_ack_still_completes_the_command():
    """The ACK was received, so the command is done even when the read-back dies on
    the port: the writer is released (not left waiting in 'sending' until it times
    out), the sink shows the ACKed value and is re-announced, and the OSError still
    reaches the poll loop."""
    dev = _dev()
    w = _Writer(dev, "filament", True)
    _wait_queued(dev)
    fake = _fake(FIE=0)
    dev._link = _DeadReadbackLink(fake, PORT, 19200, dead="FIE")
    with pytest.raises(OSError, match="port vanished"):
        dev._service_writes()                            # the poll thread's turn
    w.join()                                             # well before _ACK_TIMEOUT
    assert w.error is None
    assert dev._sink_values["filament"] is True          # ACKed
    assert dev.take_sink_dirty()
    assert fake.sent == ["FIE ,1"]                       # the read-back never got out


def test_nak_keeps_real_state_and_raises():
    dev = _dev()
    dev._sink_values["filament"] = True                  # the instrument's real state
    fake = _fake(FIE=1)
    fake.responder.fail_next("FIE ,0", 3)                # refused, every attempt
    w = _Writer(dev, "filament", False)
    _wait_queued(dev)
    dev._link = _Link(fake, PORT, 19200)
    dev._service_writes()
    w.join()
    assert isinstance(w.error, RuntimeError) and "NAK" in str(w.error)
    assert dev._sink_values["filament"] is True          # not the commanded False
    assert dev._link is None and "NAK" in dev._last_error
    assert not dev.take_sink_dirty()


def test_not_streaming_fails_fast():
    dev = _dev(streaming=False)
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="not acquiring"):
        dev.write_confirmed("filament", True)
    assert time.monotonic() - t0 < 0.1
    assert len(dev._write_q) == 0
    assert dev._sink_values["filament"] is False


def test_unsent_write_times_out_and_is_never_sent(monkeypatch):
    monkeypatch.setattr(mod, "_ACK_TIMEOUT", 0.2)
    dev = _dev()
    with pytest.raises(TimeoutError, match="not applied"):
        dev.write_confirmed("filament", True)            # nobody services it
    fake = _fake()
    dev._link = _Link(fake, PORT, 19200)
    dev._service_writes()                                # a late poll cycle
    assert fake.sent == []                               # withdrawn: never sent
    assert dev._sink_values["filament"] is False


def test_disconnect_fails_waiting_writer():
    dev = _dev()
    dev._link = None                                     # link down: never serviced
    w = _Writer(dev, "filament", True)
    _wait_queued(dev)
    dev._disconnect()
    w.join()
    assert isinstance(w.error, RuntimeError) and "disconnected" in str(w.error)
    assert len(dev._write_q) == 0


def test_stop_fails_waiting_writer():
    dev = _dev()
    w = _Writer(dev, "multiplier", True)
    _wait_queued(dev)
    dev.stop()                                           # acquisition ends
    w.join()
    assert isinstance(w.error, RuntimeError) and "acquisition stopped" in str(w.error)
    assert dev._sink_values["multiplier"] is False


def test_reopen_rereads_control_state(monkeypatch):
    dev = _dev()
    fake = _fake(FIE=1, SEM=1, SDT=1, SHV=1200)
    monkeypatch.setattr(dev, "_open_link",
                        lambda: setattr(dev, "_link", _Link(fake, PORT, 19200)))
    monkeypatch.setattr(dev, "_configure_scan", lambda: None)
    dev._last_reopen = 0.0
    assert dev._reopen() is True
    assert dev._sink_values["filament"] is True
    assert dev._sink_values["multiplier"] is True
    assert dev._sink_values["detector"] == "SEM"
    assert dev._sink_values["sem_voltage"] == 1200.0
    assert dev.take_sink_dirty()


def test_control_write_cuts_the_mdb_drain_at_once():
    """A control queued mid-batch stops the MDB drain right there, not after the
    rest of the points the buffer header reported (the sweep is discarded anyway)."""
    resp = QMSResponder(per_poll=400)
    fake = FakePfeifferSerial(resp)
    dev = _dev()
    dev._link = _Link(fake, PORT, 19200)
    resp.after("MDB", 50, lambda: dev.write("filament", True))
    _, status = dev._read(dev._sources[0])
    assert status == 1
    assert resp.read == 50                               # no further MDB after the write
    assert "FIE ,1" not in fake.sent


def test_running_poll_thread_acks_a_toggle_promptly():
    """End to end on a live poll thread at the slowest rate (0.02 Hz, a 50 s cycle):
    the queued toggle wakes the sleeping poll loop (_poll_wake), goes out and is ACKed
    well within a second, not at the next scheduled cycle."""
    dev = _dev(streaming=False)
    fake = _fake()
    dev._link = _Link(fake, PORT, 19200)
    dev._rate_hz = 0.02
    readings: list = []
    dev.start(readings.append)
    try:
        deadline = time.monotonic() + 5.0
        while not any(not r.partial for r in readings):     # first sweep done: asleep
            assert time.monotonic() < deadline, "the first sweep never completed"
            time.sleep(0.01)
        t0 = time.monotonic()
        dev.write_confirmed("filament", True)
        assert time.monotonic() - t0 < 1.0
        assert dev._sink_values["filament"] is True
        assert fake.responder.settings["FIE"] == 1
    finally:
        dev.stop()


# -- the ACK through the lane's completion (resolution A6) --------------------------- #

def _lane_write(dev, sink_id, value):
    from ferrodac.core.manager import DeviceManager
    lane = DeviceLane(dev, lambda _lane, _op: None, name="qms-test", idle_exit=0.5)
    op = LaneOp("write", run=partial(DeviceManager._run_write, dev),
                sink_id=sink_id, value=value)
    lane.submit(op)
    return op


def test_lane_write_completes_only_on_the_ack():
    dev = _dev()
    op = _lane_write(dev, "filament", True)
    _wait_queued(dev)
    assert not op.done.wait(0.2)                         # the lane waits for the ACK
    assert dev._sink_values["filament"] is False
    dev._link = _Link(_fake(), PORT, 19200)
    dev._service_writes()
    assert op.done.wait(2.0)
    assert op.state == DONE and op.error is None
    assert dev._sink_values["filament"] is True


def test_lane_write_fails_on_a_nak():
    dev = _dev()
    fake = _fake()
    fake.responder.fail_next("FIE ,1", 3)
    op = _lane_write(dev, "filament", True)
    _wait_queued(dev)
    dev._link = _Link(fake, PORT, 19200)
    dev._service_writes()
    assert op.done.wait(2.0)
    assert op.state == FAILED and "NAK" in op.error
    assert "NAK" in dev._op_errors["sink:filament"]      # noted on the device
    assert dev._sink_values["filament"] is False


def test_plain_write_still_only_enqueues():
    """write() queues the command and returns at once (the poll thread sends it):
    the non-blocking contract the existing QMS tests rely on. Nothing is shown."""
    dev = _dev(streaming=False)
    dev.write("filament", True)
    assert [(c.sink_id, c.value) for c in dev._write_q] == [("filament", True)]
    assert dev._sink_values["filament"] is False
    dev.write("average", "4")                            # software: applied inline
    assert dev._avg_n == 4 and dev._sink_values["average"] == "4"
    assert len(dev._write_q) == 1
