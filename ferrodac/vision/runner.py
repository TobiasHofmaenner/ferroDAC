"""CVRunner — drives all detectors off the GUI thread.

The OCR reads run in a small thread pool of ``workers`` threads (env
``FERRODAC_OCR_WORKERS``, default 2). The General engine's model runs each read on
``FERRODAC_OCR_THREADS`` cores (default 1, ``ocr.GeneralEngine``), so the reads use
at most workers x threads cores. Every 20 ms the runner (``_tick``):

  - harvests the finished reads and publishes them;
  - serves the due detectors oldest-first (by when their last read was submitted;
    one never read goes before all), so with more due detectors than free workers
    each still gets its turn;
  - fires a detector at most at its own ``rate_hz``, measured from its last
    submit, with at most one read per detector in flight;
  - submits nothing while ``workers`` reads are in flight (skip-if-busy): a due
    detector stays due and goes at the next tick with a free worker, so under
    contention the read rate falls below ``rate_hz`` instead of the CPU rising;
  - skips a frame the detector has already read (the same image object in
    ``panel._last_img``), so a camera slower than ``rate_hz`` is not re-read.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import
from qtpy.QtCore import QThread

from ..core.reading import Reading
from .ocr import _env_count, qimage_to_rgb


class CVRunner(QThread):
    def __init__(self, engine, get_detectors, parent=None, executor=None,
                 workers=None):
        """``executor``: run the reads there (owned by the caller, not shut down)
        instead of a pool of ``workers`` threads built by ``run``. ``workers``:
        reads in flight at most; None reads ``FERRODAC_OCR_WORKERS`` (default 2)."""
        super().__init__(parent)
        self._engine = engine
        self._get = get_detectors          # callable -> list[Detector]
        self._executor = executor
        self._workers = (workers if workers is not None
                         else _env_count("FERRODAC_OCR_WORKERS", 2))
        self._running = False
        self._last: dict = {}        # detector id -> last submit (monotonic)
        self._inflight: dict = {}    # detector id -> Future
        # detector id -> the frame last submitted, compared by identity: it stands
        # in for a frame sequence number
        self._last_seq: dict = {}

    def stop(self) -> None:
        self._running = False

    @staticmethod
    def _do_read(det, img):
        value, _text, status = det.read(qimage_to_rgb(img))
        return value, status

    def _tick(self, pool, now: float) -> None:
        """One scheduling pass at monotonic time ``now`` (module docstring)."""
        for did, fut in list(self._inflight.items()):
            if fut.done():
                try:
                    value, status = fut.result()
                except Exception:
                    value, status = float("nan"), 1
                self._engine.publish(Reading("cv", did, time.time(), value, status))
                del self._inflight[did]
        dets = self._get()
        ids = {det.id for det in dets}
        for did in [d for d in self._last if d not in ids]:
            # a removed detector: drop its state (and the frame it holds)
            self._last.pop(did, None)
            self._last_seq.pop(did, None)
        never = float("-inf")
        for det in sorted(dets, key=lambda d: self._last.get(d.id, never)):
            if len(self._inflight) >= self._workers:
                break                      # busy: the rest stay due
            if det.id in self._inflight:
                continue
            rate = max(getattr(det, "rate_hz", 5.0), 0.05)
            if now - self._last.get(det.id, never) < 1.0 / rate:
                continue
            img = getattr(det.panel, "_last_img", None)
            if img is None or img is self._last_seq.get(det.id):
                continue                   # no frame, or one already read
            self._last[det.id] = now
            self._last_seq[det.id] = img
            self._inflight[det.id] = pool.submit(self._do_read, det, img)

    def run(self) -> None:
        self._running = True
        own = None
        if self._executor is None:
            # named per the observability convention (§21.4): threads show up as
            # fd-ocr_0, fd-ocr_1, … in the watchdog / stats() / a crash dump
            own = ThreadPoolExecutor(max_workers=self._workers,
                                     thread_name_prefix="fd-ocr")
        pool = own if own is not None else self._executor
        try:
            while self._running:
                self._tick(pool, time.monotonic())
                self.msleep(20)
        finally:
            if own is not None:
                own.shutdown(wait=False)
