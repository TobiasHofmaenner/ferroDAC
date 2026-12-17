"""The arrangement fidelity measurement (DESIGN §8.5.11; PR 16).

A dashboard arranged at 1600x1000 is shown at six window sizes from 1024x640 to
3200x1800, live (a resize) and through a restart, on one 3840x2160 virtual screen,
once at scale 1 and once with QT_SCALE_FACTOR=1.25 (fractional scaling: the same
window sizes in device pixels hold a smaller logical workspace). Every split must
land within 0.1 point of the arrangement's fractions (its intent, which the widgets
match at 1600x1000 too), or one pixel where 0.1 point is less than a pixel,
wherever no dock is clamped at its minimum size, at the first frame painted after
the resize or the restart as well.
Two scenarios: one dock area with a tab stack and a group box, and four dock areas.
The report (per split, per size, live and restart, with the first frames) is JSON:
``tests/harness/arrangement_fidelity.py``; with FERRODAC_FIDELITY_OUT=<folder> a
copy is kept there (CI uploads it).

Opt-in (``-m fidelity`` or ``FERRODAC_FIDELITY=1``, tests/conftest.py): CI runs it
on Linux in its own job.
"""

import os
import shutil

import pytest

from tests.harness import arrangement_fidelity as F

pytestmark = [pytest.mark.ui, pytest.mark.fidelity]


@pytest.mark.parametrize("scale", [None, 1.25], ids=["scale-1", "scale-1.25"])
def test_an_arrangement_keeps_its_fractions_at_every_window_size(tmp_path, scale):
    out = tmp_path / f"fidelity-{scale or 1}.json"
    report = F.measure(out, scale=scale)
    keep = os.environ.get("FERRODAC_FIDELITY_OUT")
    if keep:
        os.makedirs(keep, exist_ok=True)
        shutil.copy(out, os.path.join(keep, out.name))
    print(F.table(report))
    assert report["screen"] == ([3840, 2160] if not scale else [3072, 1728])
    assert set(report["scenarios"]) == {"one-area", "four-areas"}
    for sc in report["scenarios"].values():
        assert len(sc["sizes"]) == len(F.SIZES)
        # the small sizes clamp something, and the report says so
    assert any(s["clamped"] for s in
               report["scenarios"]["one-area"]["sizes"]["1024x640"]["live"]["splits"])
    assert F.failures(report) == [], F.table(report)
