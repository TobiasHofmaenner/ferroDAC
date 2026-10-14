"""extract() — the trace → scalar reduction behind trend cursors (peak / value / area).

Area mode had no coverage and called ``np.trapz``, which numpy 2.x removed, so every
area-mode cursor raised AttributeError on each frame (swallowed + logged by the
workspace, so the cursor silently never published). Pure numpy, Qt-free."""
import math

import numpy as np
import pytest

from ferrodac.analysis.cursor import CursorProcessor
from ferrodac.core.trace import Trace, extract


def test_area_mode_integrates_window():
    tr = Trace(x=np.arange(0, 10, 0.5), y=np.ones(20))
    # window [4, 6] holds samples 4, 4.5, …, 6 → trapezoidal area of y=1 over 2.0
    assert extract(tr, 5.0, 2.0, "area") == pytest.approx(2.0)


def test_area_mode_single_sample_is_zero():
    tr = Trace(x=np.arange(0.0, 10.0, 1.0), y=np.full(10, 3.0))
    # window [4.75, 5.25] holds only x=5 → a one-point trapezoid has zero area
    assert extract(tr, 5.0, 0.5, "area") == 0.0


def test_cursor_processor_area_publishes():
    tr = Trace(x=np.arange(0, 10, 0.5), y=np.ones(20))
    out = CursorProcessor("c1", "k", mz=5, mode="area", width=2).process(tr)
    assert set(out) == {"cur/c1"}
    assert math.isfinite(out["cur/c1"])
    assert out["cur/c1"] == pytest.approx(2.0)
