"""Which accuracy a live chart's uncertainty band uses after a device re-declares it.

The band is drawn from the store's change-log (DESIGN §19.0), and a new model gets there
only with the device's next flushed reading. A real MainWindow on its isolated app dir;
the tests feed the store writer and fire the window's slow tick themselves."""
import math
import time

import numpy as np
import pytest

from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, Option, Source, Status
from ferrodac.core.reading import STATUS_FAILED, Reading
from ferrodac.core.uncertainty import Abs


class _Thermometer(BaseDevice):
    """One channel whose accuracy follows an option, as the SDL200's sensor type."""

    driver = "accuracy-test"

    def __init__(self):
        super().__init__("accuracy:1", "Thermometer", Interface(kind="sim"),
                         sources=[Source(id="t1", name="T1", unit="°C")],
                         options=[Option("bound", "Accuracy", kind="text")])

    def _read(self, source):
        return math.nan, STATUS_FAILED                  # stored: only what a test feeds

    def _on_option(self, key, value):
        self.set_uncertainty("t1", Abs(float(value)) if value else None)


class _Bench:
    def __init__(self, qapp, window):
        self.qapp, self.w, self.mgr = qapp, window, window.manager
        window._sigma_refresh.stop()                    # tick() is the only slow tick
        self.dev = _Thermometer()
        self.mgr.add_user_device(self.dev, user=False)
        self.until(lambda: self.dev.status == Status.CONNECTED)
        self.key = f"{self.dev.data_id}/t1"
        self.t = time.time()

    def until(self, cond, timeout=5.0):
        deadline = time.monotonic() + timeout
        while not cond() and time.monotonic() < deadline:
            self.qapp.processEvents()
            time.sleep(0.005)
        assert cond()

    def _declared(self):
        model = self.dev.describe().sources[0].uncertainty
        return None if model is None else model.sigma_abs

    def set_bound(self, bound):
        """The user changes the option; back when the GUI thread has dealt with it."""
        done = []
        self.mgr.provenance_changed.connect(lambda: done.append(1))
        self.mgr.set_option(self.dev.instance_id, "bound", bound)
        self.until(lambda: done and self._declared() == (float(bound) if bound else None))

    def reading_flushed(self):
        """The device delivers a reading and the writer stores it, model included."""
        self.t += 1.0
        self.w.store_writer.feed([Reading(self.dev.data_id, "t1", self.t, 200.0)])
        self.w.store_writer.flush_all()

    def tick(self):
        self.w._sigma_refresh.timeout.emit()

    def drawn(self):
        """1σ of the newest sample, as a live redraw asks for it."""
        sigma = self.w._chart_sigma(self.key, np.array([self.t]), np.array([200.0]))
        return None if sigma is None else float(sigma[0])


@pytest.fixture
def bench(qapp, make_window):
    return _Bench(qapp, make_window())


@pytest.mark.parametrize("silent_ticks", [0, 1, 10])
def test_a_changed_accuracy_reaches_the_band_whenever_the_store_logs_it(bench, silent_ticks):
    """A redraw between the change and the device's next reading reads the OLD model from
    the store again. The band kept it for good; it must end with that reading, also when
    the device (a meter that is switched off) sends none for a long time."""
    bench.set_bound("0.5")
    bench.reading_flushed()
    bench.tick()
    assert bench.drawn() == 0.5
    bench.set_bound("3.0")
    assert bench.drawn() == 0.5                         # not in the store yet
    for _ in range(silent_ticks):
        bench.tick()
        assert bench.drawn() == 0.5
    bench.reading_flushed()
    bench.tick()
    assert bench.drawn() == 3.0


def test_an_accuracy_taken_back_ends_in_the_band_and_the_export(bench):
    """The change-log held only accuracies that exist, so the end of one was never
    written: charts and exports went on applying it to everything recorded later."""
    from ferrodac.core.sourceid import uncertainty_at
    store = bench.w.store_writer.store
    bench.set_bound("0.5")
    bench.reading_flushed()
    before = bench.t
    bench.set_bound("")
    bench.reading_flushed()
    bench.tick()
    assert math.isnan(bench.drawn())
    assert uncertainty_at(store, bench.key, bench.t) is None
    assert uncertainty_at(store, bench.key, before) == Abs(0.5)     # what was recorded keeps it
    bench.set_bound("3.0")
    bench.reading_flushed()
    bench.tick()
    assert bench.drawn() == 3.0


def test_the_band_reads_the_store_only_after_the_change_log_grew(bench, monkeypatch):
    """Every such read takes the store lock on the draw path, so it must not come round
    with each tick or each stored reading."""
    import ferrodac.store.uncertainty as engine
    reads = []
    real = engine.model_timeline
    monkeypatch.setattr(engine, "model_timeline",
                        lambda store, key: reads.append(key) or real(store, key))
    bench.set_bound("0.5")
    bench.reading_flushed()
    bench.tick()
    for _ in range(5):
        assert bench.drawn() == 0.5
        bench.reading_flushed()
        bench.tick()
    assert reads == [bench.key]


def test_an_accuracy_restored_with_a_project_reaches_the_band(bench):
    """Opening a project applies its saved options by a restore, not by an option change."""
    bench.set_bound("0.5")
    bench.reading_flushed()
    bench.tick()
    assert bench.drawn() == 0.5
    (entry,) = bench.mgr.export_active()
    entry["options"]["bound"] = "3.0"
    done = []                                           # connected first: the lane's result
    bench.mgr.provenance_changed.connect(lambda: done.append(1))   # may be here at once
    bench.mgr.request_devices([entry])
    bench.until(lambda: done and bench._declared() == 3.0)
    bench.reading_flushed()
    bench.tick()
    assert bench.drawn() == 3.0
