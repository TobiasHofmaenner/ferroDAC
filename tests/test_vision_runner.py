"""The CV runner's scheduling and the OCR model's thread budget (AVD-5).

Reads used to cost ~1 s wall and ~17 cores each: the runner submitted every due
detector to a 4-thread pool regardless of how many reads were already running,
re-read an unchanged frame, and RapidOCR ran each read on all cores. Now the
General engine's model runs on ``FERRODAC_OCR_THREADS`` threads (default 1), and
the runner (``_tick``) keeps at most ``workers`` reads in flight (skip-if-busy: a
due detector stays due), serves due detectors oldest-first so none starves, fires
a detector at most at its ``rate_hz`` and skips a frame it already read.

AVD-6: a reading is stamped with its frame's time, and a frame that stops coming
(an offline camera, a removed source) publishes one "no value" reading at status 1
per outage instead of re-reading the frozen frame forever.

The runner is never start()ed here (except the one run-loop test): ``_tick`` is
driven with explicit ``now`` values (the monotonic clock the frames' ``mono`` is
on) and a fake executor.
"""

import math
import sys
import time
import types
from concurrent.futures import Future

from ferrodac.vision import ocr
from ferrodac.vision import runner as R
from ferrodac.vision.detector import Detector
from qtpy.QtGui import QImage


class _SyncExecutor:
    """Runs each submitted read at once: its future is done when submit returns.
    ``submitted`` lists the detector ids in submit order."""

    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args):
        self.submitted.append(args[0].id)
        fut = Future()
        try:
            fut.set_result(fn(*args))
        except Exception as e:  # pragma: no cover - the fake reads do not raise
            fut.set_exception(e)
        return fut


class _HoldExecutor:
    """Holds every submitted read: its future stays pending until ``release``."""

    def __init__(self):
        self.held = []                     # (fn, args, future)

    @property
    def submitted(self):
        return [args[0].id for _fn, args, _fut in self.held]

    def submit(self, fn, *args):
        fut = Future()
        self.held.append((fn, args, fut))
        return fut

    def release(self):
        for fn, args, fut in self.held:
            if not fut.done():
                fut.set_result(fn(*args))


class _Engine:
    """Collects what the runner publishes."""

    def __init__(self):
        self.published = []

    def publish(self, reading):
        self.published.append(reading)


def _img():
    img = QImage(8, 4, QImage.Format.Format_RGB888)
    img.fill(0)
    return img


class _Det:
    """A detector as the runner sees it: id, rate_hz, panel._last_frame (and
    _last_img, as the real ImagePanel keeps both), read() and stale_reading()."""

    def __init__(self, did, rate_hz=5.0, mono=0.0):
        self.id = did
        self.rate_hz = rate_hz
        self.panel = types.SimpleNamespace(_last_img=None, _last_frame=None)
        self._seq = 0
        self.new_frame(mono)

    def new_frame(self, mono, t=None, interval=None):
        """A new frame fed at monotonic time ``mono`` (wall time ``t``)."""
        self._seq += 1
        img = _img()
        self.panel._last_img = img
        self.panel._last_frame = R.FrameRef(img, mono if t is None else t,
                                            self._seq, mono, interval)

    def drop_frame(self):
        """The source was removed from the panel (ImagePanel.remove_source)."""
        self.panel._last_img = None
        self.panel._last_frame = None

    def read(self, rgb):
        return 1.0, "1.0", 0

    def stale_reading(self):
        return float("nan"), 1


def _runner(dets, workers=2):
    eng = _Engine()
    return R.CVRunner(eng, lambda: list(dets), workers=workers), eng


def test_inflight_bounded_by_workers():
    dets = [_Det(f"d{i}") for i in range(5)]
    run, eng = _runner(dets, workers=2)
    pool = _HoldExecutor()
    run._tick(pool, 0.0)
    assert pool.submitted == ["d0", "d1"]          # 5 due, only 2 workers
    for d in dets:
        d.new_frame(1.0)
    run._tick(pool, 1.0)                           # both still running: busy
    assert pool.submitted == ["d0", "d1"]
    pool.release()
    run._tick(pool, 2.0)                           # harvested; the others stayed due
    assert [r.source for r in eng.published] == ["d0", "d1"]
    assert pool.submitted == ["d0", "d1", "d2", "d3"]


def test_oldest_detector_served_first():
    a, b = _Det("a", rate_hz=1.0), _Det("b", rate_hz=1.0)
    run, eng = _runner([a, b], workers=1)
    pool = _SyncExecutor()
    for t in (0.0, 10.0, 20.0, 30.0):              # both due on every tick
        a.new_frame(t)
        b.new_frame(t)
        run._tick(pool, t)
    assert pool.submitted == ["a", "b", "a", "b"]  # not a, a, a, a
    assert [r.source for r in eng.published] == ["a", "b", "a"]


def test_rate_limit_honoured():
    d = _Det("d", rate_hz=1.0)
    run, _eng = _runner([d])
    pool = _SyncExecutor()
    counts = []
    for t in (0.0, 0.5, 1.01):
        d.new_frame(t)
        run._tick(pool, t)
        counts.append(len(pool.submitted))
    assert counts == [1, 1, 2]


def test_same_frame_not_reread():
    d = _Det("d", rate_hz=5.0)
    run, eng = _runner([d])
    pool = _SyncExecutor()
    for t in (0.0, 0.5, 1.0, 1.5):                 # due every tick, same frame
        run._tick(pool, t)                         # (and not yet stale)
    assert pool.submitted == ["d"]
    assert len(eng.published) == 1
    d.new_frame(1.8)
    run._tick(pool, 1.8)
    assert pool.submitted == ["d", "d"]


def test_removed_detector_state_dropped():
    a, b = _Det("a"), _Det("b")
    dets = [a, b]
    run, _eng = _runner(dets)
    pool = _SyncExecutor()
    run._tick(pool, 0.0)
    assert set(run._last_seq) == {"a", "b"}
    dets.remove(b)
    run._tick(pool, 1.0)
    assert set(run._last_seq) == {"a"}             # b's state is dropped
    assert set(run._last) == {"a"}


def test_workers_default_and_env(monkeypatch):
    monkeypatch.delenv("FERRODAC_OCR_WORKERS", raising=False)
    assert R.CVRunner(_Engine(), list)._workers == 2
    monkeypatch.setenv("FERRODAC_OCR_WORKERS", "3")
    assert R.CVRunner(_Engine(), list)._workers == 3
    assert R.CVRunner(_Engine(), list, workers=1)._workers == 1
    for bad in ("0", "-2", "two", ""):
        monkeypatch.setenv("FERRODAC_OCR_WORKERS", bad)
        assert R.CVRunner(_Engine(), list)._workers == 2


def test_run_loop_uses_injected_executor():
    d = _Det("d", mono=time.monotonic())           # the run loop's real clock
    eng = _Engine()
    pool = _SyncExecutor()
    run = R.CVRunner(eng, lambda: [d], executor=pool)
    run.start()
    try:
        deadline = time.monotonic() + 5.0
        while not eng.published and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        run.stop()
        assert run.wait(2000)
    assert [r.source for r in eng.published] == ["d"]
    assert pool.submitted == ["d"]                 # one frame, read once


def test_engine_built_with_bounded_threads(monkeypatch):
    built = []

    class RecordingRapidOCR:
        def __init__(self, **kw):
            built.append(kw)

    fake_mod = types.ModuleType("rapidocr_onnxruntime")
    fake_mod.RapidOCR = RecordingRapidOCR
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", fake_mod)
    monkeypatch.setattr(ocr.GeneralEngine, "_ok", True)

    monkeypatch.delenv("FERRODAC_OCR_THREADS", raising=False)
    monkeypatch.setattr(ocr.GeneralEngine, "_ocr", None)
    assert ocr.GeneralEngine()._engine() is not None
    assert built[-1]["intra_op_num_threads"] == 1
    assert built[-1]["inter_op_num_threads"] == 1

    monkeypatch.setenv("FERRODAC_OCR_THREADS", "3")
    monkeypatch.setattr(ocr.GeneralEngine, "_ocr", None)
    ocr.GeneralEngine()._engine()
    assert built[-1]["intra_op_num_threads"] == 3
    assert built[-1]["inter_op_num_threads"] == 1

    monkeypatch.setenv("FERRODAC_OCR_THREADS", "zero")
    monkeypatch.setattr(ocr.GeneralEngine, "_ocr", None)
    ocr.GeneralEngine()._engine()
    assert built[-1]["intra_op_num_threads"] == 1  # not a count: the default


# -- AVD-6: frame-time stamping + staleness ------------------------------------

def _values(published):
    """(value, status) pairs, NaN as the string 'nan' so lists compare."""
    return [("nan" if isinstance(r.value, float) and math.isnan(r.value)
             else r.value, r.status) for r in published]


def test_reading_stamped_with_frame_time():
    d = _Det("d")
    d.new_frame(0.0, t=1234.5)
    run, eng = _runner([d])
    pool = _SyncExecutor()
    run._tick(pool, 0.0)                           # submitted (done at once)
    run._tick(pool, 0.1)                           # harvested and published
    assert [r.t for r in eng.published] == [1234.5]   # the frame's time, not now


def test_stale_frame_publishes_one_nan_then_stops():
    d = _Det("d", rate_hz=5.0)                     # a frame at mono 0
    run, eng = _runner([d])
    pool = _SyncExecutor()
    run._tick(pool, 0.0)
    run._tick(pool, 0.5)
    assert _values(eng.published) == [(1.0, 0)]
    for t in (10.0, 10.5, 11.0, 20.0):             # the camera stopped at mono 0
        run._tick(pool, t)
    assert _values(eng.published) == [(1.0, 0), ("nan", 1)]   # once per outage
    assert pool.submitted == ["d"]                 # the frozen frame is not re-read
    d.new_frame(21.0)                              # the camera is back
    run._tick(pool, 21.0)
    run._tick(pool, 21.5)
    assert pool.submitted == ["d", "d"]
    assert _values(eng.published) == [(1.0, 0), ("nan", 1), (1.0, 0)]
    run._tick(pool, 30.0)                          # a second outage: one more
    run._tick(pool, 31.0)
    assert _values(eng.published) == [(1.0, 0), ("nan", 1), (1.0, 0), ("nan", 1)]


def test_stale_bypasses_hold_policy():
    det = Detector(id="d", name="d", sink_key="cam/frame", roi=(0, 0, 4, 4),
                   on_fail="hold")
    det._last_good = 5.0
    value, status = det.stale_reading()
    assert math.isnan(value) and status == 1       # not the held 5.0 at status 0
    for parse_as, on_fail, want in (("int", "zero", "nan"), ("text", "hold", ""),
                                    ("text", "zero", ""), ("bool", "hold", False),
                                    ("bool", "zero", False)):
        det = Detector(id="d", name="d", sink_key="cam/frame", roi=(0, 0, 4, 4),
                       parse_as=parse_as, on_fail=on_fail)
        det._last_good = {"int": 7.0, "text": "abc", "bool": True}[parse_as]
        value, status = det.stale_reading()
        got = "nan" if isinstance(value, float) and math.isnan(value) else value
        assert (got, status) == (want, 1), (parse_as, on_fail)
        assert type(value) is type(float("nan") if want == "nan" else want)


def test_stale_window_follows_frame_interval():
    d = _Det("d", rate_hz=5.0)
    d.new_frame(0.0, interval=5.0)                 # a camera sending every 5 s
    run, eng = _runner([d])
    pool = _SyncExecutor()
    run._tick(pool, 0.0)
    run._tick(pool, 0.1)
    assert _values(eng.published) == [(1.0, 0)]
    run._tick(pool, 10.0)                          # 2 intervals late: not stale
    assert _values(eng.published) == [(1.0, 0)]
    run._tick(pool, 16.0)                          # past 3 intervals: stale
    assert _values(eng.published) == [(1.0, 0), ("nan", 1)]


def test_stale_window_floor_and_rate():
    """The window is at least 2 s, and at least 3 read periods of the detector."""
    fast, slow = _Det("fast", rate_hz=10.0), _Det("slow", rate_hz=0.5)
    run, eng = _runner([fast, slow])
    pool = _SyncExecutor()
    run._tick(pool, 0.0)
    run._tick(pool, 0.1)
    assert len(eng.published) == 2
    run._tick(pool, 1.9)                           # inside the 2 s floor
    assert len(eng.published) == 2
    run._tick(pool, 2.1)                           # fast is stale; slow (6 s) not
    assert [r.source for r in eng.published[2:]] == ["fast"]
    run._tick(pool, 6.5)
    assert [r.source for r in eng.published[2:]] == ["fast", "slow"]


def test_removed_source_publishes_stale_once():
    d = _Det("d")
    never = _Det("never")
    never.drop_frame()                             # no frame ever: nothing to say
    run, eng = _runner([d, never])
    pool = _SyncExecutor()
    run._tick(pool, 0.0)
    run._tick(pool, 0.1)
    assert [(r.source, r.status) for r in eng.published] == [("d", 0)]
    d.drop_frame()                                 # remove_source cleared the frame
    for t in (0.5, 1.0, 5.0):
        run._tick(pool, t)
    assert _values(eng.published) == [(1.0, 0), ("nan", 1)]
    assert [r.source for r in eng.published] == ["d", "d"]


def test_stale_clears_smoothing_window():
    det = Detector(id="d", name="d", sink_key="cam/frame", roi=(0, 0, 4, 4),
                   smooth=3)
    det._push(1.0)
    det._push(2.0)
    det.stale_reading()
    assert not det._good
    det._push(10.0)                                # the first read after the outage
    assert det._smoothed() == 10.0                 # is not averaged with old ones
