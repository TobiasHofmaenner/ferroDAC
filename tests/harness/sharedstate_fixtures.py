"""Makes ``tests/data/sharedstate/layouts``: one layout with every kind of panel, edited
by two people with every released version. The versions write the files themselves
(tests/harness/fleet.py), with simulated instruments only:

    python -m tests.harness.sharedstate_fixtures <folder> [version ...]

What Anna and Bob do is ``ANNA`` and ``BOB`` below. Anna has the instruments on her
bench, Bob has none. tests/test_sharedstate_golden.py says what a merge must make of it.

``written_by`` finds the file a version wrote. Where several versions in a row write the
same content, it is there once, under the first of them (``drop_repeated``): 1.4.0 to
1.4.2 differ in the state of their window only, and so do 1.4.3 to 1.4.6.
tests/test_sharedstate_fleet.py checks that the versions do write them.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

from . import fleet

GAUGE, RGA, SUPPLY, CAMERA = (f"a00000000000400080000000000000{n:02}" for n in (1, 2, 3, 4))
DEVICES = [{"uuid": uuid, "driver": driver, "hardware_id": hw, "friendly": name,
            "friendly_user": True, "options": {}, "rate_hz": 2.0, "sink_values": {}}
           for uuid, driver, hw, name in (
               (GAUGE, "fake_gauge", "SIM-GAUGE-A", "Gauge A"),
               (RGA, "fake_rga", "SIM-RGA-0001", "RGA"),
               (SUPPLY, "fake_psu", "SIM-PSU-0001", "Supply"))]
EMPTY = {"version": 1, "devices": [], "layout": {
    "panels": [{"id": "chart-1", "kind": "chart", "title": "Pressure"}],
    "detectors": [], "processors": [], "routes": {}, "default_sink": "chart-1"}, "dock": {}}

# No driver that looks for a real instrument is even loaded.
SAFE = """
import ferrodac.core.registry as registry, ferrodac.devices.fake as fake
drivers = [fake.FakeGaugeController, fake.FakePowerSupply, fake.FakeRGA]
registry.load_builtin_drivers = lambda: list(drivers)
"""

PLUG_IN = f"w.manager.request_devices({DEVICES!r}); settle(1.5)\nresult = True"

HELP = f"""
G, R, S, C = {GAUGE!r}, {RGA!r}, {SUPPLY!r}, {CAMERA!r}
d = w.dashboard
def conf(pid, **kw):                    # what the panel's dialog does
    d.panel(pid).apply_config(kw); d._emit_ports()
def title(pid, text):
    p = d.panel(pid)
    if hasattr(d, "retitle_panel"): d.retitle_panel(p, text)
    else: p.set_display_name(text); d._area_for(pid).set_panel_title(p, text); d._emit_ports()
"""

#: every kind of panel, a reading, a trend cursor and the gas analysis, all connected
BUILD = HELP + """
box = d.add_panel("group", title="Turbo")
sp = d.add_panel("spectrum", title="Spectrum")
wf = d.add_panel("waterfall", title="Waterfall")
sw = d.add_panel("specwf", title="Spectrum and waterfall")
num = d.add_panel("numeric", title="Readouts", group=box)
bars = d.add_panel("bars", title="Gas bars")
ga = d.add_panel("gauge", title="Chamber", group=box)
comp = d.add_panel("composition", title="Composition")
img = d.add_panel("image", title="Camera")
sl = d.add_panel("slider", title="Voltage setpoint")
bt = d.add_panel("button", title="Zero")
tg = d.add_panel("toggle", title="Enable")
doc = d.add_panel("doc", title="Notes")
ph = d.add_panel("imagetile", title="Photo")
ch2 = d.add_panel("chart", title="Supply")
conf("chart-1", ylabel="p", logy=True, show_sigma=True, sigma_2=True)
conf(sp, logy=False)
conf(wf, hold=False, rows=200)
conf(ga, min=0.0, max=1000.0, step=250.0, decimals=1, zones="0..500:green, 500..1000:red",
     marker="750")
conf(sl, min=0.0, max=30.0, step=0.5, unit="V")
conf(bt, label="Zero now"); conf(tg, label="Output on")
d.panel(doc).open("/data/project/README.md")
from ferrodac.ui.panels import ExportConfigDialog
def spec(base, width, height, dpi, own):
    dlg = ExportConfigDialog(base, None, None, overridable=own, overriding=own)
    dlg._w.setValue(width); dlg._h.setValue(height); dlg._dpi.setValue(dpi)
    out = dlg.result_spec(); dlg.deleteLater(); return out
d.export_default = spec({"width": 1600, "height": 0, "dpi": 96}, 1800, 900, 150, False)
d.panel("chart-1").export_spec = spec(d.export_spec_for(d.panel("chart-1")), 1200, 600, 300, True)
cur = d.add_processor("cursor", R + "/spectrum", mz=18.0, name="Water", mode="peak", width=1.0)
det = d.add_detector(img, "Display", (10, 20, 120, 40), parse_as="float", unit="mbar",
                     gain=2.0, vmin=0.0, vmax=5.0)
for source, sink in (
        (G + "/ch1", "chart-1"), (G + "/ch2", "chart-1"), (S + "/voltage", ch2), (G + "/ch1", num),
        (S + "/current", num), ("cv/" + det, num), (G + "/ch1", ga), (R + "/spectrum", sp),
        (R + "/spectrum", wf), (R + "/spectrum", sw), (R + "/spectrum", comp), (C + "/frame", img),
        ("ui/" + sl, S + "#voltage"), ("ui/" + bt, G + "#zero"), ("ui/" + tg, S + "#enable"),
        ("cur/" + cur, "chart-1")):
    d.set_route(source, sink, True)
gas = next(p.id for p in d._processors.values() if p.kind == "gas")
for name in ("H2O", "N2", "H2"):
    d.set_route("gas/%s/%s" % (gas, name), bars, True)
d.set_route("model/" + gas, sp, True)
settle(0.4)
"""

ANNA = HELP + """
title("chart-1", "Pressures")                           # Bob: another setting of it
conf("gauge-8", min=0.0, max=500.0)                     # Bob: its title and zones
d.set_route(G + "/ch1", "gauge-8", False); d.set_route(G + "/ch2", "gauge-8", True)
conf("slider-11", min=0.0, max=60.0, step=0.5, unit="V")    # Bob: another range
title("image-10", "Camera 1")                           # Bob: another title
d.remove_panel("bars-7")                                # Bob: retitles it
d.remove_panel("doc-14")                                # Bob: leaves it alone
p = d.panel("composition-9"); p._apply_config({**p._current_cfg(), "sparsity": 0.5})
new = d.add_panel("chart", title="Nitrogen")            # chart-17, as Bob's
cur = d.add_processor("cursor", R + "/spectrum", mz=28.0, name="N2", mode="peak", width=1.0)
d.set_route("cur/" + cur, new, True); d.set_route("cur/" + cur, "numeric-6", True)
d.set_route(G + "/ch3", "numeric-6", True)
d._emit_ports(); settle(0.3); result = [new, cur]
"""

BOB = HELP + """
conf("chart-1", ylabel="p / mbar", logy=False)
conf("waterfall-4", rows=800)
title("gauge-8", "Chamber \\u00b5bar"); conf("gauge-8", zones="0..100:green, 100..500:red")
conf("slider-11", min=0.0, max=24.0, step=0.5, unit="V")
title("image-10", "Flange camera")
title("bars-7", "Residual gas")
d.remove_panel("button-12")
new = d.add_panel("chart", title="Carbon dioxide")
cur = d.add_processor("cursor", R + "/spectrum", mz=44.0, name="CO2", mode="sum", width=1.0)
d.set_route("cur/" + cur, new, True); d.set_route(G + "/ch3", "chart-1", True)
box = d.add_panel("group", title="Foreline")
pirani = d.add_panel("numeric", title="Pirani", group=box); d.set_route(G + "/ch3", pirani, True)
d._emit_ports(); settle(0.3); result = [new, cur, box, pirani]
"""


def _bench(world, who, version, size):
    b = world.bench(who, version)
    b.py(SAFE + "\nresult = True")
    b.start(size=list(size))
    b.switch()
    return b


def _file(bench) -> bytes:
    path = bench.py("result = bench.layout_path('Rich')")
    with open(path, "rb") as fh:
        return fh.read()


def make_base(world, version: str) -> bytes:
    """The layout, built from nothing in this version."""
    world.seed({"Default": EMPTY})
    b = _bench(world, "alpha", version, (1600, 1000))
    b.py(PLUG_IN)
    b.py(BUILD + "\nresult = True")
    b.wait_autosave()
    b.add_layout(name="Rich")
    b.py("settle(0.5)\nresult = True")
    b.autosave()
    return _file(b)


def edit(world, version: str, base: bytes, who: str) -> "tuple[bytes, bytes]":
    """``base`` on Anna's or Bob's bench of ``version``: as it is after it was only
    opened, and after it was edited."""
    world.seed({"Default": EMPTY, "Rich": json.loads(base)}, git=False)
    b = _bench(world, who, version, (1440, 900))
    if who == "anna":
        b.py(PLUG_IN)
    b.open_layout(name="Rich")
    b.py("settle(1.0)\nresult = True")
    b.wait_autosave()
    b.autosave()
    opened = _file(b)
    b.py(ANNA if who == "anna" else BOB)
    b.autosave()
    return opened, _file(b)


def written_by(folder: str, base: str, what: str, version: str) -> bytes:
    """The layout of ``base`` (the version that made it) after ``what`` ("opened",
    "anna", "bob") on a bench of ``version``."""
    until = list(fleet.RELEASES).index(version) + 1
    names = [f"{base}-base"] + [f"{base}-{what}-{v}" for v in list(fleet.RELEASES)[:until]]
    paths = [os.path.join(folder, f"{n}.json") for n in names]
    with open([p for p in paths if os.path.exists(p)][-1], "rb") as fh:
        return fh.read()


def content(data: bytes) -> dict:
    """A layout without the state of the window that wrote it."""
    doc = json.loads(data)
    doc.pop("dock", None)
    for panel in doc["layout"]["panels"]:
        if panel["kind"] == "group":
            panel.get("state", {}).pop("dock", None)
    return doc


def drop_repeated(folder: str) -> None:
    for name in sorted(os.listdir(folder)):
        base, what, version = name.removesuffix(".json").split("-") + [""] * name.count("base")
        if what != "base":
            path = os.path.join(folder, name)
            with open(path, "rb") as fh:
                data = fh.read()
            os.remove(path)
            if content(written_by(folder, base, what, version)) != content(data):
                with open(path, "wb") as fh:
                    fh.write(data)


def main(argv: list) -> None:
    dest, versions = argv[0], argv[1:] or list(fleet.RELEASES)
    os.makedirs(dest, exist_ok=True)
    tmp = tempfile.mkdtemp()

    def put(name: str, data: bytes) -> None:
        with open(os.path.join(dest, name + ".json"), "wb") as fh:
            fh.write(data)

    try:
        for old in ("1.4.0", "1.4.6"):
            if not os.path.exists(os.path.join(dest, f"{old}-base.json")):
                w = fleet.World(os.path.join(tmp, f"base-{old}"))
                put(f"{old}-base", make_base(w, old))
                w.close()
            with open(os.path.join(dest, f"{old}-base.json"), "rb") as fh:
                base = fh.read()
            for v in versions:
                for who in ("anna", "bob"):
                    w = fleet.World(os.path.join(tmp, f"{old}-{v}-{who}"))
                    opened, edited = edit(w, v, base, who)
                    w.close()
                    put(f"{old}-{who}-{v}", edited)
                put(f"{old}-opened-{v}", opened)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if len(versions) == len(fleet.RELEASES):
        drop_repeated(dest)


if __name__ == "__main__":
    main(sys.argv[1:])
