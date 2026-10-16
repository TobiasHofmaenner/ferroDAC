"""tools/qt_paint_bench.py, the STQ-21 Qt-upgrade gate, keeps working.

The real measurement is a manual run on the lab boxes' displays; these only pin
that the bench runs end to end (offscreen, a tiny workload, and the chart
viewports really are painted in the timed pass) and that --compare applies the
decision's rule: candidate p95 paint time <= 1.2x the baseline's, same box and
workload, never a headless result, the baseline on the pinned 6.9 line and the
candidate on a different Qt (else the --with overlay measured nothing, or the
two files were swapped).
"""

import copy
import importlib.util
import json
import pathlib

import pytest

pytestmark = pytest.mark.ui

_TOOL = pathlib.Path(__file__).resolve().parents[1] / "tools" / "qt_paint_bench.py"


@pytest.fixture(scope="module")
def bench():
    spec = importlib.util.spec_from_file_location("qt_paint_bench", _TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_runs_end_to_end_painting_every_chart(qapp, bench, monkeypatch):
    from pyqtgraph.graphicsItems.PlotCurveItem import PlotCurveItem
    from qtpy.QtWidgets import QWidget

    painted = []
    real_paint = PlotCurveItem.paint
    monkeypatch.setattr(PlotCurveItem, "paint",
                        lambda self, *a: (painted.append(self), real_paint(self, *a))[1])
    per_repaint = []
    real_repaint = QWidget.repaint

    def repaint(self, *a):
        n = len(painted)
        real_repaint(self, *a)
        per_repaint.append(len(painted) - n)
    monkeypatch.setattr(QWidget, "repaint", repaint)

    r = bench.run_bench(charts=2, points=500, frames=3, warmup=1, size=(320, 240))
    assert per_repaint == [2, 2, 2, 2]          # every timed pass paints both curves
    assert r["workload"] == {"charts": 2, "points": 500, "frames": 3, "warmup": 1,
                             "step": bench.STEP, "size": r["workload"]["size"]}
    assert len(r["samples"]["paint_ms"]) == len(r["samples"]["frame_ms"]) == 3
    assert r["paint_ms"]["max"] >= r["paint_ms"]["p95"] >= r["paint_ms"]["p50"] > 0
    samples = r["samples"]
    assert all(f >= p for f, p in zip(samples["frame_ms"], samples["paint_ms"], strict=True))
    assert r["env"]["platform"] == "offscreen"
    assert r["valid_for_acceptance"] is False   # headless never counts
    json.dumps(r)                               # what --out writes


BASE_QT, CAND_QT = "6.9.3", "6.11.2"     # the pinned line vs a newer 6.x LTS


def _result(p95, qt, **env):
    return {"env": {"qt": qt, "host": "lab", "platform": "xcb", "screen": "DP-1",
                    "dpr": 1.0, "exposed": True, **env},
            "workload": {"charts": 4, "points": 50_000, "frames": 200, "warmup": 20,
                         "step": 10, "size": [1600, 1000]},
            "valid_for_acceptance": True,
            "paint_ms": {"p50": p95 / 2, "p95": p95, "max": p95, "mean": p95 / 2}}


def test_compare_applies_the_1_2x_p95_rule(bench):
    base = _result(10.0, BASE_QT)
    assert bench.compare(base, _result(12.0, CAND_QT))[0] == 0    # exactly 1.2x passes
    assert bench.compare(base, _result(9.0, CAND_QT))[0] == 0
    code, report = bench.compare(base, _result(12.5, CAND_QT))
    assert code == 1 and "FAIL" in report


def test_compare_refuses_results_that_are_not_comparable(bench):
    base = _result(10.0, BASE_QT)
    assert bench.compare(base, _result(10.0, CAND_QT, host="other"))[0] == 2
    assert bench.compare(base, _result(10.0, CAND_QT, dpr=2.0))[0] == 2
    other = _result(10.0, CAND_QT)
    other["workload"]["points"] = 10_000
    assert bench.compare(base, other)[0] == 2
    headless = copy.deepcopy(base)
    headless["valid_for_acceptance"] = False
    code, report = bench.compare(headless, _result(10.0, CAND_QT))
    assert code == 2 and "baseline is not valid for acceptance" in report


def test_compare_refuses_an_unmeasured_or_swapped_candidate(bench):
    base = _result(10.0, BASE_QT)
    # the --with overlay was missing or did not take effect: both runs are 6.9.3
    code, report = bench.compare(base, _result(10.0, BASE_QT))
    assert code == 2 and "no candidate was measured" in report
    # swapped arguments: a 1.3x slower candidate would read as 0.77x and PASS
    code, report = bench.compare(_result(13.0, CAND_QT), _result(10.0, BASE_QT))
    assert code == 2
    assert f"baseline Qt {CAND_QT!r} is not on the pinned 6.9 line" in report
    # any baseline off the pinned line, even when the candidate differs from it
    code, report = bench.compare(_result(10.0, "6.8.3"), _result(10.0, CAND_QT))
    assert code == 2 and "not on the pinned 6.9 line" in report


def test_cli_compare_exit_code(bench, tmp_path):
    a, b, c = tmp_path / "a.json", tmp_path / "b.json", tmp_path / "c.json"
    a.write_text(json.dumps(_result(10.0, BASE_QT)))
    b.write_text(json.dumps(_result(13.0, CAND_QT)))
    c.write_text(json.dumps(_result(11.0, CAND_QT)))
    assert bench.main(["--compare", str(a), str(b)]) == 1
    assert bench.main(["--compare", str(a), str(c)]) == 0
    assert bench.main(["--compare", str(a), str(a)]) == 2   # same Qt: nothing measured
    assert bench.main(["--compare", str(c), str(a)]) == 2   # swapped
