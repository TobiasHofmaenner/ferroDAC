"""Qt paint-time benchmark: gate a Qt/PySide6 upgrade on measured chart paint cost.

Qt 6.10 shipped a colour-management paint regression (QColorTrcLut rebuilt on
every paint, minute-long GUI freezes), so the PySide6 pin in pyproject.toml only
moves to a line that paints charts about as fast as the pinned 6.9.3. This tool
measures that, standalone (it imports pyqtgraph and the Qt binding, not ferrodac),
so the same file runs under any PySide6.

The workload: one window holds `--charts` (4) plot widgets set up like the app's
ChartPanel (date X axis, log Y, grid, legend, auto 'peak' downsampling,
clip-to-view, the app's colours), each with one curve of `--points` (50 000)
samples. Each of the `--frames` (200) timed frames scrolls every curve `step`
samples along a longer pre-generated series (setData, as a live chart does),
marks every chart's viewport dirty and forces one synchronous `window.repaint()`
(a repaint of the window alone does not repaint the QGraphicsView viewports).
Paint time is the wall time of that repaint pass (pyqtgraph's deferred autorange
and curve path rebuild, the scene paint and the backing-store flush); frame time
adds the setData. `--warmup` (20) frames run first and are not timed.

Usage, from the repo root, on the box's real display:

    # 1. the pinned Qt (the locked environment)
    uv run --no-sync python tools/qt_paint_bench.py --out paint-6.9.3.json
    # 2. a candidate Qt, layered over the same environment
    uv run --no-sync --with "PySide6==<candidate>" python tools/qt_paint_bench.py \\
        --out paint-<candidate>.json
    # 3. the verdict
    uv run --no-sync python tools/qt_paint_bench.py \\
        --compare paint-6.9.3.json paint-<candidate>.json

Acceptance (decision STQ-21): the upgrade target is the latest 6.x LTS line, and
it is accepted when its p95 paint time is at most 1.2x the 6.9.3 p95 on BOTH lab
boxes (Kali and Windows). `--compare` exits 0 on pass, 1 on fail, and 2 when the
two results are not comparable:
  - different host, platform, screen or workload;
  - either was measured on a headless platform;
  - the baseline's Qt is not on the pinned BASELINE_LINE (6.9, the pyproject.toml
    PySide6 pin): a wrong file, or BASELINE and CANDIDATE swapped (which would
    invert the ratio);
  - the candidate reports the baseline's Qt: the `--with` overlay was missing or
    did not take effect, so no candidate was measured.
The candidate is not required to be newer than the baseline, only different.

Platforms: use xcb on the Kali box (set QT_QPA_PLATFORM=xcb under a Wayland
session) and the native platform on Windows. The offscreen and minimal platforms
do not exercise colour management, so a result measured there is recorded with
`valid_for_acceptance: false` and `--compare` refuses it.
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import statistics
import sys
import time

DEFAULT_CHARTS = 4
DEFAULT_POINTS = 50_000
DEFAULT_FRAMES = 200
DEFAULT_WARMUP = 20
DEFAULT_SIZE = (1600, 1000)
MAX_RATIO = 1.2              # decision STQ-21: candidate p95 <= 1.2 x 6.9.3 p95
# The baseline's Qt line: the pyproject.toml pin (PySide6>=6.9,<6.10) that decision
# STQ-21 measures every candidate against. Move it together with that pin.
BASELINE_LINE = "6.9"
STEP = 10                    # samples each curve scrolls per frame
HEADLESS = frozenset({"offscreen", "minimal"})
_T0 = 1_700_000_000.0
# the app's pyqtgraph look (ferrodac/ui/panels.py); restored after the run
_PG_OPTIONS = {"antialias": False, "background": "#11151c", "foreground": "#c7d0db"}


def _series(n: int, frames: int, seed: int):
    """A 10 Hz, strictly positive (log axis) random-walk series long enough to
    scroll an `n`-sample window `frames` times by STEP."""
    import numpy as np
    total = n + frames * STEP
    rng = np.random.default_rng(seed)
    i = np.arange(total)
    t = _T0 + i * 0.1
    y = 1e-6 * np.exp(np.cumsum(rng.standard_normal(total)) * 0.002) \
        * (1.0 + 0.3 * np.sin(i / 500.0))
    return t, y


def _stats(samples_ms: list) -> dict:
    """p50/p95 (nearest rank), max and mean of the samples, in ms."""
    s = sorted(samples_ms)

    def rank(p):
        return s[max(0, min(len(s) - 1, math.ceil(p / 100.0 * len(s)) - 1))]
    return {"p50": rank(50), "p95": rank(95), "max": s[-1],
            "mean": statistics.fmean(s)}


def _wait_exposed(app, win, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    exposed = False
    while time.monotonic() < deadline:
        app.processEvents()
        handle = win.windowHandle()
        if handle is not None and handle.isExposed():
            exposed = True
            break
        time.sleep(0.01)
    for _ in range(5):                       # let the first layout/paint settle
        app.processEvents()
    return exposed


def _versions(qt_lib: str) -> dict:
    from importlib import metadata

    def dist(name):
        try:
            return metadata.version(name)
        except metadata.PackageNotFoundError:
            return None
    return {"binding": qt_lib, "binding_version": dist(qt_lib),
            "pyqtgraph": dist("pyqtgraph"), "numpy": dist("numpy")}


def run_bench(charts: int = DEFAULT_CHARTS, points: int = DEFAULT_POINTS,
              frames: int = DEFAULT_FRAMES, warmup: int = DEFAULT_WARMUP,
              size: tuple = DEFAULT_SIZE, seed: int = 0) -> dict:
    """Measure the workload (see the module docstring) under the running Qt and
    return the result record (what `--out` writes)."""
    import pyqtgraph as pg
    from pyqtgraph.Qt import QT_LIB, QtCore, QtWidgets

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
    saved = {k: pg.getConfigOption(k) for k in _PG_OPTIONS}
    pg.setConfigOptions(**_PG_OPTIONS)
    win = QtWidgets.QWidget()
    try:
        win.setWindowTitle("ferroDAC Qt paint bench")
        grid = QtWidgets.QGridLayout(win)
        cols = math.ceil(math.sqrt(charts))
        views, curves, series = [], [], []
        for i in range(charts):
            pw = pg.PlotWidget(
                axisItems={"bottom": pg.DateAxisItem(orientation="bottom")})
            pw.showGrid(x=True, y=True, alpha=0.25)
            pw.getAxis("bottom").enableAutoSIPrefix(False)
            pw.getAxis("left").enableAutoSIPrefix(False)
            pw.setLogMode(x=False, y=True)
            pw.addLegend(offset=(-10, 10))
            item = pw.getPlotItem()
            item.setDownsampling(auto=True, mode="peak")
            item.setClipToView(True)
            curves.append(pw.plot(name=f"chart {i + 1}",
                                  pen=pg.intColor(i, hues=max(charts, 2))))
            series.append(_series(points, warmup + frames, seed + i))
            views.append(pw)
            grid.addWidget(pw, i // cols, i % cols)
        win.resize(*size)
        win.show()
        exposed = _wait_exposed(app, win)

        def frame(k):
            app.processEvents()              # the previous frame's leftovers, untimed
            lo = k * STEP
            a = time.perf_counter()
            for curve, (t, y) in zip(curves, series, strict=True):
                curve.setData(t[lo:lo + points], y[lo:lo + points])
            b = time.perf_counter()
            for view in views:               # the viewports, then ONE synchronous
                view.viewport().update()     # paint + flush of all that is dirty
            win.repaint()
            c = time.perf_counter()
            return (c - a) * 1e3, (c - b) * 1e3

        for k in range(warmup):
            frame(k)
        frame_ms, paint_ms = [], []
        for k in range(warmup, warmup + frames):
            f, p = frame(k)
            frame_ms.append(f)
            paint_ms.append(p)
        screen = win.screen()
        qpa = QtWidgets.QApplication.platformName()
        env = {"qt": QtCore.qVersion(), **_versions(QT_LIB),
               "python": platform.python_version(), "os": platform.platform(),
               "host": platform.node(), "platform": qpa,
               "screen": screen.name() if screen is not None else None,
               "dpr": screen.devicePixelRatio() if screen is not None else None,
               "exposed": exposed}
        workload = {"charts": charts, "points": points, "frames": frames,
                    "warmup": warmup, "step": STEP,
                    "size": [win.width(), win.height()]}
    finally:
        win.close()
        win.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.Type.DeferredDelete)
        pg.setConfigOptions(**saved)
    return {"env": env, "workload": workload,
            "valid_for_acceptance": bool(exposed and qpa not in HEADLESS),
            "paint_ms": _stats(paint_ms), "frame_ms": _stats(frame_ms),
            "samples": {"paint_ms": paint_ms, "frame_ms": frame_ms}}


def _on_line(version, line: str) -> bool:
    """True when the Qt `version` ("6.9.3") belongs to the release `line` ("6.9")."""
    return str(version).split(".")[:len(line.split("."))] == line.split(".")


def compare(base: dict, cand: dict, max_ratio: float = MAX_RATIO) -> tuple:
    """(exit code, report) for the STQ-21 rule: candidate p95 paint time at most
    `max_ratio` x the baseline's, both measured on the same box, platform, screen
    and workload, neither on a headless platform. Also not comparable: a baseline
    whose Qt is not on BASELINE_LINE (a wrong file, or the arguments swapped,
    which inverts the ratio) and a candidate that reports the baseline's Qt (the
    `--with` overlay did not take effect, so no candidate was measured). Codes:
    0 pass, 1 fail, 2 not comparable."""
    problems = []
    base_qt, cand_qt = base["env"].get("qt"), cand["env"].get("qt")
    if not _on_line(base_qt, BASELINE_LINE):
        problems.append(f"baseline Qt {base_qt!r} is not on the pinned {BASELINE_LINE} "
                        f"line (the pyproject.toml PySide6 pin, decision STQ-21): "
                        f"wrong file, or BASELINE and CANDIDATE swapped?")
    if cand_qt == base_qt:
        problems.append(f"candidate reports the baseline's Qt {cand_qt!r}: the "
                        f"--with overlay was missing or did not take effect, so "
                        f"no candidate was measured")
    for key in ("host", "platform", "screen", "dpr"):
        if base["env"].get(key) != cand["env"].get(key):
            problems.append(f"{key} differs: {base['env'].get(key)!r} vs "
                            f"{cand['env'].get(key)!r}")
    if base["workload"] != cand["workload"]:
        problems.append(f"workload differs: {base['workload']} vs {cand['workload']}")
    for name, r in (("baseline", base), ("candidate", cand)):
        if not r.get("valid_for_acceptance"):
            problems.append(f"{name} is not valid for acceptance (platform "
                            f"{r['env'].get('platform')!r}, exposed "
                            f"{r['env'].get('exposed')!r})")
    b95, c95 = base["paint_ms"]["p95"], cand["paint_ms"]["p95"]
    if not b95 > 0:
        problems.append(f"baseline p95 is {b95!r} ms; no ratio")
    lines = [f"baseline  Qt {base_qt}: paint p95 {b95:.2f} ms",
             f"candidate Qt {cand_qt}: paint p95 {c95:.2f} ms"]
    if problems:
        return 2, "\n".join(lines + ["NOT COMPARABLE:"]
                            + [f"  - {p}" for p in problems])
    ratio = c95 / b95
    ok = ratio <= max_ratio
    lines.append(f"ratio {ratio:.3f} (limit {max_ratio:g}): "
                 f"{'PASS' if ok else 'FAIL'}")
    return (0 if ok else 1), "\n".join(lines)


def _summary(r: dict) -> str:
    e, w = r["env"], r["workload"]
    out = [f"Qt {e['qt']} ({e['binding']} {e['binding_version']}, pyqtgraph "
           f"{e['pyqtgraph']}) on {e['platform']}, {e['host']}, screen "
           f"{e['screen']} @ dpr {e['dpr']}",
           f"{w['charts']} charts x {w['points']} points, {w['frames']} frames "
           f"(+{w['warmup']} warmup), window {w['size'][0]}x{w['size'][1]}"]
    for name in ("paint_ms", "frame_ms"):
        s = r[name]
        out.append(f"{name[:-3]:>5}: p50 {s['p50']:.2f}  p95 {s['p95']:.2f}  "
                   f"max {s['max']:.2f}  mean {s['mean']:.2f} ms")
    if not r["valid_for_acceptance"]:
        out.append("WARNING: headless platform or unexposed window; this result "
                   "does not count for acceptance (run on a real display)")
    return "\n".join(out)


def _size(text: str) -> tuple:
    try:
        w, h = (int(v) for v in text.lower().split("x"))
    except ValueError:
        raise argparse.ArgumentTypeError(f"size must be WxH, got {text!r}") from None
    if w < 1 or h < 1:
        raise argparse.ArgumentTypeError(f"size must be positive, got {text!r}")
    return w, h


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Measure chart paint time under the running Qt, or compare "
                    "two results (STQ-21 Qt upgrade gate).")
    ap.add_argument("--charts", type=int, default=DEFAULT_CHARTS)
    ap.add_argument("--points", type=int, default=DEFAULT_POINTS)
    ap.add_argument("--frames", type=int, default=DEFAULT_FRAMES)
    ap.add_argument("--warmup", type=int, default=DEFAULT_WARMUP)
    ap.add_argument("--size", type=_size, default=DEFAULT_SIZE, metavar="WxH")
    ap.add_argument("--out", help="write the result record as JSON to this path")
    ap.add_argument("--compare", nargs=2, metavar=("BASELINE", "CANDIDATE"),
                    help="compare two --out results instead of measuring")
    ap.add_argument("--max-ratio", type=float, default=MAX_RATIO)
    args = ap.parse_args(argv)
    if args.compare:
        with open(args.compare[0]) as fb, open(args.compare[1]) as fc:
            code, report = compare(json.load(fb), json.load(fc), args.max_ratio)
        print(report)
        return code
    if args.charts < 1 or args.points < 2 or args.frames < 1 or args.warmup < 0:
        ap.error("need --charts >= 1, --points >= 2, --frames >= 1, --warmup >= 0")
    result = run_bench(args.charts, args.points, args.frames, args.warmup, args.size)
    print(_summary(result))
    if args.out:
        with open(args.out, "w") as f:
            json.dump(result, f, indent=1)
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
