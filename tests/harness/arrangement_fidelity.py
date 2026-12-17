"""The arrangement fidelity measurement (DESIGN §8.5.3, §8.5.11; PR 16).

Arranges a dashboard at one window size and shows it at others, then reports how
far every split lands from the arrangement's fractions (the intent the app keeps
and restores), in points (hundredths of the split's extent). It runs the real MainWindow in a process of its
own, on one large virtual offscreen screen (``screens/3840x2160.json``), optionally
with ``QT_SCALE_FACTOR`` (fractional scaling: the logical workspace shrinks, so
clamping starts earlier).

Two scenarios, from the design's prototype:

- ``one-area``: one dock area with nested splits, a tab stack and a group box whose
  inner split is 25/75 (the split 1.4.2 lost at every restart);
- ``four-areas``: top, left, right and bottom dock areas with inner splits.

Each is built at the capture size (1600x1000) and its arrangement applied there
as an intent (``_arranger.apply``, as a restore does). Every split is measured
against that intent: first at the capture size (``capture_error``; what the
widgets show there is reported as ``measured``, and a split off there that is
not clamped is a failure, so widgets and intent agree within the tolerance at
the start), then at every size of ``SIZES``:

- **live**: the window resized while the arrangement is on screen (the Keeper's size
  pass), with the error at the first frame painted after the resize;
- **restart**: the window left at that size, the app closed and started again on
  the same data root (the session's restore applies the arrangement at the restored
  size, before the first paint), with the error at that first frame.

Sizes are device pixels: with a scale factor, a window of the same size holds a
smaller logical workspace, as on a screen set to 125 %.

A split counts as clamped when one of its visible docks sits at its minimum size
along the split's axis: Qt cannot give it less, so the proportion comes back only once there
is room. ``ok`` is false for a split off by more than 0.1 point, or one pixel where
0.1 point is less than a pixel (Qt lays docks out in whole logical pixels), that is
not clamped.

Run it as ``python tests/harness/arrangement_fidelity.py --out report.json [--scale
1.25]``, or through ``measure()`` (``tests/test_arrangement_fidelity.py``). The
report is JSON: ``{"screen", "scale", "capture", "scenarios": {name: {"intent",
"measured", "capture_error", "capture_ok", "sizes": {"WxH": {"live": {...},
"restart": {...}}}}}}``, each
``{"window", "workspace", "splits": [{"where", "points", "extent", "clamped",
"ok"}], "worst", "worst_unclamped", "first_frame"}``.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCREEN = HERE / "screens" / "3840x2160.json"
CAPTURE = (1600, 1000)
SIZES = [(1024, 640), (1280, 720), (1600, 1000), (1920, 1080), (2560, 1440),
         (3200, 1800)]
TOLERANCE_PP = 0.1

ONE_AREA = {"areas": {"top": {"size": 1.0, "node": {
    "split": "h", "sizes": [0.35, 0.65], "items": [
        {"split": "v", "sizes": [0.6, 0.4], "items": [
            {"panel": "Pressure"},
            {"tabs": ["N1", "Gauge", "N2"], "current": "Gauge"}]},
        {"split": "v", "sizes": [0.55, 0.45], "items": [
            {"panel": "Temperature"},
            {"split": "h", "sizes": [0.6, 0.4], "items": [
                {"panel": "Turbo"}, {"panel": "N3"}]}]}]}}},
    "groups": {"Turbo": {"areas": {"top": {"size": 1.0, "node": {
        "split": "h", "sizes": [0.25, 0.75], "items": [
            {"panel": "Speed"}, {"panel": "Current"}]}}}}}}
ONE_AREA_PANELS = [("chart", "Pressure", None), ("chart", "Temperature", None),
                   ("numeric", "N1", None), ("gauge", "Gauge", None),
                   ("numeric", "N2", None), ("group", "Turbo", None),
                   ("numeric", "N3", None), ("chart", "Speed", "Turbo"),
                   ("chart", "Current", "Turbo")]
FOUR_AREAS = {"areas": {
    "top": {"size": 0.45, "node": {"split": "h", "sizes": [0.3, 0.7],
                                   "items": [{"panel": "C1"}, {"panel": "C2"}]}},
    "left": {"size": 0.3, "node": {"panel": "Left"}},
    "right": {"size": 0.7, "node": {"split": "v", "sizes": [0.4, 0.6],
                                    "items": [{"panel": "R1"}, {"panel": "R2"}]}},
    "bottom": {"size": 0.2, "node": {"panel": "Strip"}}}, "groups": {}}
FOUR_AREAS_PANELS = [("chart", t, None) for t in ("C1", "C2", "Left", "R1", "R2", "Strip")]
SCENARIOS = {"one-area": (ONE_AREA, ONE_AREA_PANELS),
             "four-areas": (FOUR_AREAS, FOUR_AREAS_PANELS)}


# -- the runner (the test side) --------------------------------------------------------
def measure(out: "str | os.PathLike", *, scale: "float | None" = None,
            timeout: float = 600.0) -> dict:
    """Run the measurement in a process of its own and return its report (also
    written to ``out``)."""
    env = dict(os.environ)
    env.pop("QT_SCALE_FACTOR", None)
    env["QT_QPA_PLATFORM"] = f"offscreen:configfile={SCREEN}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if scale:
        env["QT_SCALE_FACTOR"] = str(scale)
    work = tempfile.mkdtemp(prefix="fidelity-")
    proc = subprocess.run([sys.executable, str(Path(__file__)), "--out", str(out),
                           "--work", work], cwd=str(ROOT), env=env, timeout=timeout,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    if proc.returncode != 0:
        tail = "\n".join(x for x in proc.stderr.splitlines()
                         if "propagateSizeHints" not in x)[-6000:]
        raise RuntimeError(f"the fidelity measurement failed ({proc.returncode}):\n{tail}")
    with open(out, encoding="utf-8") as fh:
        return json.load(fh)


def failures(report: dict) -> list:
    """Every split of the report that is off and not clamped:
    [(scenario, size, how, where, points)]; the first frames included."""
    bad = []
    for name, sc in report["scenarios"].items():
        if not sc["capture_ok"]:
            bad.append((name, "capture", "capture", "", sc["capture_error"]))
        for size, runs in sc["sizes"].items():
            for how, run in runs.items():
                for s in run["splits"]:
                    if not s["ok"]:
                        bad.append((name, size, how, s["where"], s["points"]))
                for s in run["first_frame"] or []:
                    if not s["ok"]:
                        bad.append((name, size, how + " first frame", s["where"],
                                    s["points"]))
                if run["first_frame"] is None:
                    bad.append((name, size, how + " first frame", "", "no frame"))
    return bad


def table(report: dict) -> str:
    """The report as a plain-text table (worst unclamped error per run)."""
    lines = [f"screen {report['screen']}, scale {report['scale']}, arranged at "
             f"{report['capture']}"]
    for name, sc in report["scenarios"].items():
        lines.append(f"{name}: capture {sc['capture_error']:.2f}")
        for size, runs in sc["sizes"].items():
            cells = []
            for how in ("live", "restart"):
                r = runs[how]
                ff = max([s["points"] for s in r["first_frame"] or [] if not s["clamped"]],
                         default=0.0)
                clamp = sum(1 for s in r["splits"] if s["clamped"])
                cells.append(f"{how} {r['worst_unclamped']:.2f} (first frame {ff:.2f}"
                             f"{', %d clamped' % clamp if clamp else ''})")
            lines.append(f"  {size:>10} ws {runs['live']['workspace']}: " + "; ".join(cells))
    return "\n".join(lines)


# -- the measurement (its own process) -------------------------------------------------
def _pump(app, secs=0.0, cond=None, timeout=10.0):
    end = time.monotonic() + (timeout if cond is not None else secs)
    while time.monotonic() < end:
        app.processEvents()
        if cond is not None and cond():
            break
        time.sleep(0.003)
    app.processEvents()


def _resolve(node, ids):
    if "panel" in node:
        return {"panel": ids[node["panel"]]}
    if "tabs" in node:
        return {"tabs": [ids[t] for t in node["tabs"]], "current": ids[node["current"]]}
    return {"split": node["split"], "sizes": list(node["sizes"]),
            "items": [_resolve(c, ids) for c in node["items"]]}


def _areas(w) -> dict:
    out = {"": w.workspace}
    for p in w.dashboard.panels():
        if p.kind == "group":
            out[p.panel_id] = p.area
    return out


def _splits(w, want) -> list:
    """Every split of ``want`` as the widgets show it now."""
    from ferrodac.core import arrangement as A
    from ferrodac.ui import arrangement as UA
    out = []
    for sid, area in _areas(w).items():
        scope = want if not sid else (want.get("groups") or {}).get(sid)
        if not scope:
            continue
        rects = UA.node_rects(area, scope)
        docks = area.panel_docks()

        def at_min(pid, axis, docks=docks):
            d = docks[pid]
            g = d.geometry()                 # parked behind a tab (Qt moves it off the
            if d.isHidden() or g.x() < 0 or g.y() < 0:   # area): not laid out
                return False
            m = d.minimumSizeHint().expandedTo(d.minimumSize())
            return d.width() <= m.width() if axis == "h" else d.height() <= m.height()

        def walk(node, where, rects=rects, at_min=at_min):
            if "split" not in node:
                return
            ext = [rects[id(c)].width() if node["split"] == "h" else rects[id(c)].height()
                   for c in node["items"]]
            tot = sum(ext)
            pp = max(abs(100.0 * e / tot - 100.0 * s) for e, s in
                     zip(ext, node["sizes"], strict=True)) if tot else 100.0
            clamped = any(at_min(p, node["split"]) for p in A.leaves(node))
            ok = clamped or pp <= max(TOLERANCE_PP, 100.0 / max(tot, 1))
            out.append({"where": where, "points": round(pp, 3), "extent": tot,
                        "clamped": clamped, "ok": ok})
            for i, c in enumerate(node["items"]):
                walk(c, f"{where}/{node['split']}{i}")
        for name, a in (scope.get("areas") or {}).items():
            walk(a["node"], f"{sid or 'workspace'}:{name}")
        if len(scope.get("areas") or {}) > 1:
            got = UA.measure(area, scope)
            leaves = A.scope_leaves(scope)
            for name, a in scope["areas"].items():
                pp = 100.0 * abs(got["areas"][name]["size"] - a["size"])
                axis = "v" if name in ("top", "bottom") else "h"
                ext = area.height() if axis == "v" else area.width()
                clamped = any(at_min(p, axis) for p in leaves)   # an area's share
                out.append({"where": f"{sid or 'workspace'}:{name} (area)",   # gives
                            "points": round(pp, 3), "extent": ext,   # way to any dock
                            "clamped": clamped,                      # at its minimum
                            "ok": clamped or pp <= max(TOLERANCE_PP, 100.0 / max(ext, 1))})
    return out


def _summary(w, want, first_frame) -> dict:
    splits = _splits(w, want)
    return {"window": [w.width(), w.height()],
            "workspace": [w.workspace.width(), w.workspace.height()],
            "splits": splits,
            "worst": max([s["points"] for s in splits], default=0.0),
            "worst_unclamped": max([s["points"] for s in splits if not s["clamped"]],
                                   default=0.0),
            "first_frame": first_frame}


class _FirstPaint:
    """The splits at the workspace's first Paint after ``arm()``."""

    def __init__(self, app, want):
        from qtpy.QtCore import QEvent, QObject
        from qtpy.QtWidgets import QWidget
        outer = self
        self.window, self.seen, self.armed, self.want = None, None, False, want

        class Filter(QObject):
            def eventFilter(self, obj, ev):  # noqa: N802
                w = outer.window
                if (outer.armed and w is not None and ev.type() == QEvent.Type.Paint
                        and isinstance(obj, QWidget)
                        and (obj is w.workspace or w.workspace.isAncestorOf(obj))):
                    outer.armed = False
                    outer.seen = _splits(w, outer.want)
                return False
        self.filter = Filter()
        app.installEventFilter(self.filter)

    def arm(self, window=None):
        if window is not None:
            self.window = window
        self.seen, self.armed = None, True


def _scale() -> float:
    try:
        return float(os.environ.get("QT_SCALE_FACTOR") or 1.0)
    except ValueError:
        return 1.0


def _logical(size) -> tuple:
    """A window size in device pixels (a screen's size, as a user sees it) in the
    logical pixels Qt lays out in: with a scale factor the same window holds a
    smaller logical workspace."""
    f = _scale()
    return (round(size[0] / f), round(size[1] / f))


def _window(data_dir, size=None):
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.core.registry import load_builtin_drivers
    from ferrodac.ui.app import MainWindow
    engine = Engine()
    manager = DeviceManager(load_builtin_drivers(), engine=engine, registry=None)
    w = MainWindow(manager, engine, app_dir=data_dir)
    if size is not None:
        w.resize(*size)
    w.move(0, 0)
    return w


def _close(app, w):
    w.close()
    _pump(app, 0.05)
    try:
        w.manager.stop()
    except Exception:                         # noqa: BLE001 — disposal is best-effort
        logging.getLogger("fidelity").warning("device manager stop", exc_info=True)
    w.deleteLater()
    from qtpy.QtCore import QCoreApplication, QEvent
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _scenario(app, work, name, intent_by_title, panels) -> dict:
    from ferrodac.core import arrangement as A
    from ferrodac.ui import arrangement as UA
    data = os.path.join(work, name)
    w = _window(data, _logical(CAPTURE))
    w.show()
    _pump(app, cond=lambda: w._autosave_on, timeout=20.0)
    _pump(app, 0.2)
    d = w.dashboard
    d.import_layout({})
    ids = {}
    for kind, title, group in panels:
        ids[title] = d.add_panel(kind, title=title, group=ids.get(group) if group else None)
    tree = {"format": 1,
            "areas": {a: {"size": x["size"], "node": _resolve(x["node"], ids)}
                      for a, x in intent_by_title["areas"].items()},
            "groups": {ids[g]: {"areas": {a: {"size": x["size"],
                                              "node": _resolve(x["node"], ids)}
                                          for a, x in gt["areas"].items()}}
                       for g, gt in intent_by_title.get("groups", {}).items()}}
    w._arranger.apply(tree)
    w._arranger.first_pass()
    _pump(app, 0.3)
    # the reference is the intent (what the app keeps and restores); what the widgets
    # show at the capture size is measured against it too and reported as
    # `measured` (a split clamped there is reported as clamped, as at any size)
    want = A.canonical(w._arranger.tree())
    captured = A.empty_tree()
    captured["areas"] = UA.measure(w.workspace, want)["areas"]
    for gid, scope in (want.get("groups") or {}).items():
        captured["groups"][gid] = {"areas": UA.measure(d.panel(gid).area, scope)["areas"]}
    at_capture = _summary(w, want, None)
    spy = _FirstPaint(app, want)
    out = {"intent": want, "measured": A.canonical(captured),
           "capture_error": round(at_capture["worst_unclamped"], 3),
           "capture_ok": all(x["ok"] for x in at_capture["splits"]),
           "capture_run": at_capture, "sizes": {}}
    for size in SIZES:
        spy.arm(w)
        w.resize(*_logical(size))
        _pump(app, 0.25)
        live = _summary(w, want, spy.seen)
        w._autosave_timer.stop()
        w._do_autosave()                       # the session, at this size
        _close(app, w)
        w = _window(data)                      # a restart: the saved geometry
        spy.arm(w)
        w.show()
        _pump(app, cond=lambda w=w: w._autosave_on, timeout=20.0)
        _pump(app, 0.25)
        restart = _summary(w, want, spy.seen)
        live["logical"] = restart["logical"] = list(_logical(size))
        out["sizes"][f"{size[0]}x{size[1]}"] = {"live": live, "restart": restart}
        if A.max_error(want, A.canonical(w._arranger.tree())) > 0.0:
            restart["intent_changed"] = True   # never: pixels are derived
            for s in restart["splits"]:
                s["ok"] = False
    app.removeEventFilter(spy.filter)
    _close(app, w)
    return out


def main(argv) -> int:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", default=None, help="a folder for the benches' data")
    ap.add_argument("--scenario", choices=sorted(SCENARIOS), action="append")
    args = ap.parse_args(argv[1:])
    work = args.work or tempfile.mkdtemp(prefix="fidelity-")
    sys.path[:0] = [str(ROOT), str(ROOT / "server" / "gen"), str(HERE)]
    from fleet_bench import _isolate, _no_real_serial_ports
    _isolate(os.path.join(work, "bench"))
    _no_real_serial_ports()
    from qtpy.QtCore import QSettings
    from qtpy.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([argv[0]])
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                      os.path.join(work, "bench", "settings"))
    try:
        from ferrodac.diagnostics import install_gui_thread_gc
        install_gui_thread_gc()
    except Exception:                         # noqa: BLE001 — as the suite's qapp
        logging.getLogger("fleet").warning("no GUI-thread GC guard", exc_info=True)
    screen = app.primaryScreen().geometry()
    report = {"screen": [screen.width(), screen.height()],     # logical pixels
              "scale": os.environ.get("QT_SCALE_FACTOR") or "1",
              "capture": list(CAPTURE), "tolerance_points": TOLERANCE_PP,
              "scenarios": {}}
    for name in args.scenario or list(SCENARIOS):
        intent, panels = SCENARIOS[name]
        report["scenarios"][name] = _scenario(app, work, name, intent, panels)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    print(table(report), file=sys.stderr)
    sys.stderr.flush()
    os._exit(0)                               # no Qt teardown at exit


if __name__ == "__main__":
    sys.exit(main(sys.argv))
