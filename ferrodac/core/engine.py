"""Engine — the Qt wrapper around the data-plane Bus.

The publish/subscribe/batch-drain mechanics live in the Qt-free `core.bus.Bus`
(so replay/compute can use them headlessly, DESIGN §4.1). The Engine just owns a
Bus, **pumps `drain()` from a `QTimer`** on the GUI thread, emits `tick`, and
manages device lifecycle — so the consume/repaint rate stays decoupled from the
sample rate.

This is the one door everything hangs off:
  - the live cards subscribe (via the `tick` signal + `latest()`),
  - the chart subscribes as a sink,
  - the CSV/store/network sinks and user scripts register here too.
"""

from __future__ import annotations

import time

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import
from qtpy.QtCore import QObject, Qt, QTimer, Signal

from .bus import Bus
from .reading import Reading


class Engine(QObject):
    #: emitted on the GUI thread after each drain (consumers may read latest())
    tick = Signal()

    def __init__(self, drain_ms: int = 50, parent=None, max_batch: int = 5000):
        super().__init__(parent)
        self._bus = Bus()
        self._devices: dict[str, object] = {}
        self._max_batch = max_batch     # caps a post-stall catch-up batch (§21.2)
        self._drain_ms = 0.0            # EWMA of the GUI drain cost
        self._drain_ms_max = 0.0
        # EWMA of the timer's INTER-FIRE period, seeded at the nominal interval: it
        # stretches past drain_ms when the GUI thread is too busy to fire the timer on
        # time, so it measures the whole thread's load, not just the drain cost
        self._period_ms = float(drain_ms)
        self._last_fire = None          # monotonic time of the previous fire
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._drain)
        # PreciseTimer so the measured period reads the real load on every platform:
        # Qt on Windows delivers a CoarseTimer over 20 ms as a USER timer on the
        # 15.625 ms system tick, so a 50 ms drain would read ~62.5 ms, above the
        # LiveDrawGovernor's leave_ms=60, and the governor would never release after
        # the first stall over 75 ms (every live chart stuck on the trailing draw)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.start(drain_ms)

    @property
    def bus(self) -> Bus:
        return self._bus

    # -- bus delegation (same public API as before) --------------------------
    def publish(self, reading: Reading) -> None:
        self._bus.publish(reading)

    def subscribe(self, sink, **kw):
        """Register a bus sink. Affinity/QoS kwargs (`thread=`, `mode=`, `name=`)
        pass through to Bus.subscribe — DESIGN §21.2."""
        return self._bus.subscribe(sink, **kw)

    def latest(self) -> dict:
        return self._bus.latest()

    @property
    def period_ms(self) -> float:
        """EWMA of the drain timer's inter-fire period in ms: about the nominal
        drain_ms while the GUI event loop keeps up, longer when the GUI thread is
        overloaded. The dashboard's LiveDrawGovernor reads it."""
        return self._period_ms

    def stats(self) -> dict:
        """Drain timing (cost + timer period) + per-sink lane stats — the
        observability hook (§21.2)."""
        return {"drain_ms": round(self._drain_ms, 2),
                "drain_ms_max": round(self._drain_ms_max, 2),
                "period_ms": round(self._period_ms, 2),
                **self._bus.stats()}

    # -- device streaming ----------------------------------------------------
    def start_device(self, device) -> None:
        if getattr(self, "_closed", False):
            return                       # a connect completing after shutdown must
        #                                  not start a poll thread into a dead bus
        self._devices[device.instance_id] = device
        device.start(self._ingest)

    def stop_device(self, device) -> None:
        """Stop ``device`` streaming. The engine drops it only while it is the object
        held under its instance_id: stopping an older (removed) object never evicts a
        newer one started under the same id."""
        iid = device.instance_id
        if self._devices.get(iid) is device:
            self._devices.pop(iid, None)
        try:
            device.stop()
        except Exception:
            pass

    def _ingest(self, reading: Reading) -> None:
        """Called from a device's acquisition thread — must stay cheap & safe."""
        self._bus.publish(reading)

    # -- drain (GUI thread): pump the bus, then notify -----------------------
    def _drain(self) -> None:
        t0 = time.monotonic()
        if self._last_fire is not None:        # the first fire has no interval yet
            period = (t0 - self._last_fire) * 1000.0
            self._period_ms += 0.1 * (period - self._period_ms)
        self._last_fire = t0
        if self._bus.drain(self._max_batch):   # inline sinks + worker enqueues
            dt = (time.monotonic() - t0) * 1000.0
            self._drain_ms += 0.1 * (dt - self._drain_ms)
            self._drain_ms_max = max(self._drain_ms_max, dt)
            self.tick.emit()

    def shutdown(self) -> None:
        self._closed = True              # refuse late start_device (async connects)
        self._timer.stop()
        for d in list(self._devices.values()):
            try:
                d.stop()
            except Exception:
                pass
        self._bus.drain()                # flush stragglers to every lane…
        self._bus.close(timeout=10.0)    # …then join the pumps (lossless flushed)
