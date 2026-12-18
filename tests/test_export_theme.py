"""Chart image exports in a Light theme (user request 2026-12-18; DESIGN §14).

Light is the default for new and existing projects: a stored export spec without
"theme" exports light, only an explicit "dark" exports dark. A light export keeps
each curve's hue in a darker shade wherever the screen's pastel would be faint on
white (``_common.export_color``: WCAG 3:1 for marks, 4.5:1 for text), on a white
background with dark axes. The chart on screen never changes: the export dialog's
preview restyles the live chart only for its synchronous render
(``exporttheme.themed_export``)."""

from __future__ import annotations

import math
import time
import types

import numpy as np
import pytest

T = 1.7e9


# -- an independent WCAG / OKLab, so the tests do not grade the code with itself -----
def _wcag(rgb) -> float:
    def lin(c):
        c /= 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(float(c)) for c in rgb[:3])
    return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05)


def _hue_chroma(rgb):
    def lin(c):
        c /= 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(float(c)) for c in rgb[:3])
    lms = [0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b,
           0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b,
           0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b]
    lc, mc, sc = (math.copysign(abs(v) ** (1 / 3), v) for v in lms)
    a = 1.9779984951 * lc - 2.4285922050 * mc + 0.4505937099 * sc
    bb = 0.0259040371 * lc + 0.7827717662 * mc - 0.8086757660 * sc
    return math.degrees(math.atan2(bb, a)) % 360.0, math.hypot(a, bb)


def _hex(c) -> tuple:
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def _on_white(rgb, alpha) -> tuple:
    """What ``rgb`` drawn at ``alpha`` (0-255) over white shows as."""
    a = alpha / 255.0
    return tuple(a * c + (1.0 - a) * 255.0 for c in rgb[:3])


def _every_chart_colour() -> list:
    """The channel palette, every tag kind's and severity's colour, the default tag
    colour, the condition (flag) amber and the procedure plot's threshold line."""
    from ferrodac.core import tag
    from ferrodac.ui._common import CHANNEL_COLORS, FLAG_COLOR
    out = list(CHANNEL_COLORS) + list(tag._KIND_COLOR.values()) \
        + list(tag._SEVERITY_COLOR.values()) + [tag.Marker("x", 0.0).color, FLAG_COLOR,
                                                 "#ffa94d", "#9aa4b2"]
    return sorted(set(c.lower() for c in out))


# -- the colour rule (pure) -----------------------------------------------------------
@pytest.mark.parametrize("color", _every_chart_colour())
def test_every_palette_and_tag_colour_keeps_3_to_1_on_white_in_its_own_hue(color):
    from ferrodac.ui._common import export_color
    mark = export_color(color, "light")
    text = export_color(color, "light", text=True)
    assert _wcag(_hex(mark)) >= 3.0, (color, mark)
    assert _wcag(_hex(text)) >= 4.5, (color, text)
    h0, c0 = _hue_chroma(_hex(color))
    for got in (mark, text):
        h1, c1 = _hue_chroma(_hex(got))
        if c0 > 0.03:                                   # a colour, not a grey
            dh = abs((h1 - h0 + 180.0) % 360.0 - 180.0)
            assert dh <= 3.0, (color, got, h0, h1)
        if _wcag(_hex(color)) < 3.0:                    # darkened just enough: never
            assert _wcag(_hex(mark)) < 3.3, (color, mark)    # a needless near-black


def test_the_palette_maps_to_these_shades():
    """The table the release note shows (each within one step of 8-bit rounding)."""
    from ferrodac.ui._common import CHANNEL_COLORS, export_color
    want = {"#4fc3f7": "#1e9fd2", "#ff8a65": "#e67450", "#81c784": "#60a463",
            "#ba68c8": "#ba68c8", "#ffd54f": "#b49100", "#e57373": "#e47373",
            "#64b5f6": "#4a9bda", "#a1887f": "#a1887f", "#4db6ac": "#38a49b",
            "#f06292": "#f06292"}
    assert set(want) == set(CHANNEL_COLORS)
    for c, w in want.items():
        got = _hex(export_color(c))
        assert max(abs(a - b) for a, b in zip(got, _hex(w), strict=True)) <= 1, (c, got)


def test_colours_dark_enough_come_back_unchanged():
    from ferrodac.ui._common import export_color
    for c in ("#ba68c8", "#f03e3e", "#000000", "#1f4e79", "#262d36"):
        assert export_color(c) is c
    rgba = (31, 78, 121, 200)
    assert export_color(rgba) is rgba
    assert export_color("#a1887f", text=True) != "#a1887f"   # 3.3:1 is not enough text


def test_the_dark_theme_is_the_identity():
    from ferrodac.ui._common import export_color
    for c in _every_chart_colour() + ["#ffffff", "#f0f0f0"]:
        assert export_color(c, "dark") is c
        assert export_color(c, "dark", text=True) is c
    t = (255, 213, 79, 80)
    assert export_color(t, "dark") is t


def test_alpha_is_kept_and_the_form_too():
    from ferrodac.ui._common import export_color
    got = export_color((255, 213, 79, 150))
    assert isinstance(got, tuple) and len(got) == 4 and got[3] == 150
    assert _wcag(got) >= 3.0
    assert export_color("#ffd54f80").endswith("80") and len(export_color("#ffd54f80")) == 9
    assert len(export_color((255, 213, 79))) == 3
    assert export_color("#FFD54F") == export_color("#ffd54f")      # lower-case hex out
    assert export_color("#fd5") == export_color("#ffdd55")


def test_a_near_white_user_pick_becomes_a_readable_grey():
    from ferrodac.ui._common import export_color
    for c in ("#ffffff", "#f0f0f0", "#fafafa"):
        g = _hex(export_color(c))
        assert g[0] == g[1] == g[2] and _wcag(g) >= 3.0, (c, g)
        t = _hex(export_color(c, text=True))
        assert t[0] == t[1] == t[2] and _wcag(t) >= 4.5, (c, t)


def test_the_rule_is_deterministic():
    from ferrodac.ui import _common
    first = [_common.export_color(c, text=t) for c in _every_chart_colour()
             for t in (False, True)]
    _common._darker_shade.cache_clear()
    again = [_common.export_color(c, text=t) for c in _every_chart_colour()
             for t in (False, True)]
    assert first == again


@pytest.mark.parametrize("color", _every_chart_colour())
def test_a_translucent_line_reaches_3_to_1_as_drawn_on_white(color):
    """A tag line is drawn at 150/255 alpha: its shade must keep 3:1 once blended
    with the white page (review 2026-12-18: the opaque 3:1 shade at 60 % alpha
    came out about 1.9:1), in its own hue, its alpha kept."""
    from ferrodac.ui._common import export_color
    rgba = (*_hex(color), 150)
    got = export_color(rgba, blend=True)
    assert len(got) == 4 and got[3] == 150
    assert _wcag(_on_white(got, 150)) >= 3.0, (color, got)
    h0, c0 = _hue_chroma(_hex(color))
    h1, c1 = _hue_chroma(got)
    if c0 > 0.03 and c1 > 0.03:
        assert abs((h1 - h0 + 180.0) % 360.0 - 180.0) <= 3.0, (color, got)
    assert _wcag(_on_white(got, 150)) < 3.3          # just enough, not near-black
    opaque = export_color((*_hex(color), 255), blend=True)
    assert opaque[:3] == export_color(_hex(color))    # opaque: the same rule
    assert export_color(rgba) == (*export_color(_hex(color)), 150)   # a fill: no blend


def test_a_line_too_faint_to_reach_3_to_1_keeps_its_tint():
    """Below ~106/255 even black is fainter than 3:1 on white: such a line was
    meant faint, and takes the opaque colour's shade, alpha kept."""
    from ferrodac.ui._common import export_color
    assert export_color((255, 213, 79, 60), blend=True) \
        == (*_hex(export_color("#ffd54f")), 60)
    assert export_color((255, 213, 79, 0), blend=True) == (255, 213, 79, 0)
    assert export_color((255, 213, 79, 150), "dark", blend=True) == (255, 213, 79, 150)
    assert export_color("#ffd54f96", blend=True) != export_color("#ffd54f96")


def test_a_bad_colour_is_refused():
    from ferrodac.ui._common import export_color
    for bad in ("#12345", "nope", (1, 2), (300, 0, 0)):
        with pytest.raises(ValueError):
            export_color(bad)


def test_only_an_explicit_dark_exports_dark():
    from ferrodac.ui._common import export_theme
    assert export_theme({}) == "light"
    assert export_theme(None) == "light"
    assert export_theme({"width": 1600, "height": 0, "dpi": 96}) == "light"   # <= 1.4.4
    assert export_theme({"theme": "sepia"}) == "light"
    assert export_theme({"theme": "dark"}) == "dark"
    assert export_theme({"theme": " Dark "}) == "dark"
    assert export_theme("dark") == "dark" and export_theme("light") == "light"


# -- Qt: the exports ----------------------------------------------------------------
def _qt():
    pytest.importorskip("qtpy")
    pytest.importorskip("pyqtgraph")


def _process_until(qapp, cond, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


YELLOW = "#ffd54f"


def _chart(qapp, monkeypatch, colours=(YELLOW,), logy=False, tags=True, panel=None):
    """A chart (``panel``, or a new one) with one curve per colour (project
    colours), a tag, a recording span and its legend, laid out on (an off-screen)
    screen."""
    from ferrodac.core.markers import MarkerModel, SessionClock
    from ferrodac.core.tag import RECORDING
    from ferrodac.ui import _common
    from ferrodac.ui.panels import ChartPanel
    from ferrodac.ui.workspace import SourcePort
    p = panel if panel is not None else ChartPanel()
    p.resize(640, 360)
    p.show()
    p.set_display_name("Bake-out")
    if not logy:
        p.apply_config({"logy": False})
    x = T + np.linspace(0.0, 600.0, 400)
    for i, c in enumerate(colours):
        key = f"dev/c{i}"
        monkeypatch.setitem(_common._PROJECT_COLORS, key, c)
        p.add_source(key, SourcePort(key, f"ch{i}", "float", "", "dev", "device"))
        y = (10.0 ** (-3 - i + np.exp(-(x - T) / 200.0)) if logy
             else 5.0 + i + np.sin((x - T) / 60.0))
        p.feed([types.SimpleNamespace(key=key, t=float(a), value=float(b), status=0)
                for a, b in zip(x, y, strict=True)])
    m = MarkerModel()
    if tags:
        m.add(T + 200.0, label="Turbo on")
        m.add(T + 330.0, kind=RECORDING, label="REC", t_end=T + 470.0)
    p.attach_session(SessionClock(T), m)
    p.zoom_time(T, T + 600.0)
    _process_until(qapp, lambda: False, 0.2)
    p._markers_keep = m                     # the model lives as long as the chart
    return p


def _export(panel, tmp_path, theme=None, spec=None, name="plot"):
    """The real off-screen export (MainWindow._export_offscreen_plots) of ``panel``
    as its own copy, at ``spec`` (default: the built-in default, ``theme`` set)."""
    from qtpy.QtGui import QImage
    from ferrodac.ui.app import MainWindow
    from ferrodac.ui.workspace import EXPORT_DEFAULT
    spec = dict(spec if spec is not None else EXPORT_DEFAULT)
    spec["width"] = 800
    if theme is not None:
        spec["theme"] = theme
    panel.panel_id = name
    tmp_path.mkdir(parents=True, exist_ok=True)
    fake = types.SimpleNamespace(
        dashboard=types.SimpleNamespace(export_spec_for=lambda p: spec),
        _tag_png_dpi=MainWindow._tag_png_dpi)
    job = types.SimpleNamespace(copies=[(panel, panel)], prepare_export=lambda: None)
    out = MainWindow._export_offscreen_plots(fake, job, str(tmp_path), None)
    assert len(out) == 1
    img = QImage(out[0]["abspath"])
    assert not img.isNull()
    return img


def _pixels(img) -> np.ndarray:
    """(h, w, 3) uint8 RGB of a QImage."""
    from qtpy.QtGui import QImage
    img = img.convertToFormat(QImage.Format.Format_RGB888)
    w, h, bpl = img.width(), img.height(), img.bytesPerLine()
    buf = np.frombuffer(img.constBits(), dtype=np.uint8, count=h * bpl)
    return buf.reshape(h, bpl)[:, :w * 3].reshape(h, w, 3).copy()


def _near(px, rgb, tol=30) -> int:
    d = np.sqrt(((px.astype(int) - np.array(rgb)) ** 2).sum(axis=2))
    return int((d <= tol).sum())


def _dominant(px) -> tuple:
    vals, counts = np.unique(px.reshape(-1, 3), axis=0, return_counts=True)
    return tuple(int(v) for v in vals[counts.argmax()])


@pytest.mark.ui
def test_a_light_export_is_white_with_dark_axes_and_the_yellow_curve_in_ochre(
        qapp, monkeypatch, tmp_path):
    _qt()
    from ferrodac.ui._common import export_color
    from ferrodac.ui.exporttheme import LIGHT_FOREGROUND
    p = _chart(qapp, monkeypatch, tags=False)
    try:
        px = _pixels(_export(p, tmp_path))                  # no theme key: light
    finally:
        p.close()
    assert _dominant(px) == (255, 255, 255)
    assert tuple(px[0, 0]) == (255, 255, 255) and tuple(px[-1, -1]) == (255, 255, 255)
    assert _near(px, _hex(LIGHT_FOREGROUND), 40) > 200       # axis line, ticks, labels
    ochre = _hex(export_color(YELLOW))
    assert _near(px, ochre) > 100, ochre                   # the curve, darker shade
    assert _near(px, _hex(YELLOW)) == 0                    # never the screen's yellow
    assert _near(px, (0x11, 0x15, 0x1c), 12) == 0          # nor the dark background


@pytest.mark.ui
def test_a_dark_export_is_the_image_it_always_was(qapp, monkeypatch, tmp_path):
    """Dark: the plain ImageExporter render the export did before themes existed,
    pixel for pixel."""
    _qt()
    from pyqtgraph.exporters import ImageExporter
    p = _chart(qapp, monkeypatch, colours=("#4fc3f7", YELLOW, "#81c784"))
    try:
        p.panel_id = "dark"
        dark = _pixels(_export(p, tmp_path / "a", theme="dark"))
        ex = ImageExporter(p.export_item())
        ex.parameters()["width"] = 800
        before = _pixels(ex.export(toBytes=True))
    finally:
        p.close()
    assert dark.shape == before.shape and (dark == before).all()
    assert _dominant(dark) == (0x11, 0x15, 0x1c)


def _style_snapshot(scene) -> list:
    """Every colour a scene's items draw with, and the pen/brush objects themselves
    (a restore must put back the very objects, not equal copies)."""
    import pyqtgraph as pg
    out = []
    for it in scene.items():
        row = [type(it).__name__, it.isVisible()]
        if isinstance(it, pg.AxisItem):
            row += [it._pen, it._textPen, it._tickPen, dict(it.labelStyle),
                    it.label.toHtml(), it.pen().color().name(), it.textPen().color().name()]
        if isinstance(it, pg.LabelItem):
            row += [it.opts.get("color"), it.item.toHtml()]
        if isinstance(it, pg.TextItem):
            row += [it.color.name(), it.textItem.defaultTextColor().name(),
                    it.fill.color().name(), it.fill.color().alpha(), it.border]
        if isinstance(it, pg.InfiniteLine):
            row += [it.pen, it.hoverPen, it.currentPen, it.pen.color().name()]
        if isinstance(it, pg.LinearRegionItem):
            row += [it.brush, it.hoverBrush, it.currentBrush, it.brush.color().name()]
        if isinstance(it, (pg.PlotDataItem, pg.PlotCurveItem)):
            row += [it.opts.get(k) for k in ("pen", "shadowPen", "brush", "fillBrush",
                                              "symbolPen", "symbolBrush")]
        if isinstance(it, pg.FillBetweenItem):
            row += [it.brush().color().name(), it.brush().color().alpha()]
        if isinstance(it, pg.LegendItem):
            row += [it.opts.get("pen"), it.opts.get("brush")]
        if isinstance(it, pg.BarGraphItem):            # what 0.14 paints with, too
            row += [it.opts.get(k) for k in ("pen", "brush", "pens", "brushes")]
            row += [it._sharedPen, it._sharedBrush, it._pens, it._brushes]
        if isinstance(it, pg.ErrorBarItem):
            row += [it.opts.get("pen")]
        out.append(row)
    return out


def _same_snapshot(a, b) -> bool:
    if len(a) != len(b):
        return False
    for ra, rb in zip(a, b, strict=True):
        if len(ra) != len(rb):
            return False
        for x, y in zip(ra, rb, strict=True):
            if hasattr(x, "color") and not isinstance(x, (str, dict)):
                if x is not y:                          # the very object back
                    return False
            elif x != y:
                return False
    return True


@pytest.mark.ui
def test_the_preview_never_changes_the_chart_on_screen(qapp, monkeypatch):
    """The dialog's preview renders the LIVE chart in light: every pen, brush, text
    colour, axis and legend style is back (the same objects) when it returns, and a
    grab of the chart is the same image before and after."""
    _qt()
    from ferrodac.ui.workspace import Dashboard
    p = _chart(qapp, monkeypatch, colours=("#4fc3f7", YELLOW, "#ff8a65"))
    try:
        p.apply_config({"show_sigma": True})                 # σ bands (FillBetween)
        _process_until(qapp, lambda: False, 0.1)
        scene = p.export_item().scene()
        before = _style_snapshot(scene)
        bg0 = p.plot.backgroundBrush()
        grab0 = p.plot.grab().toImage()
        pm = Dashboard._render_panel_preview(None, p, {"width": 700, "height": 0,
                                                        "dpi": 96, "theme": "light"})
        assert pm is not None and not pm.isNull()
        assert _dominant(_pixels(pm.toImage())) == (255, 255, 255)
        assert _same_snapshot(before, _style_snapshot(scene))
        _process_until(qapp, lambda: False, 0.1)             # whatever was posted
        assert _same_snapshot(before, _style_snapshot(scene))
        assert p.plot.backgroundBrush() == bg0
        assert p.plot.backgroundBrush().color().name() == "#11151c"
        assert p.plot.grab().toImage() == grab0
    finally:
        p.close()


@pytest.mark.ui
def test_a_failing_export_still_puts_every_colour_back(qapp, monkeypatch):
    _qt()
    from pyqtgraph.exporters import ImageExporter
    from ferrodac.ui.exporttheme import themed_export
    p = _chart(qapp, monkeypatch)
    try:
        scene = p.export_item().scene()
        before = _style_snapshot(scene)
        ex = ImageExporter(p.export_item())
        with pytest.raises(RuntimeError):
            with themed_export(ex, "light"):
                assert not _same_snapshot(before, _style_snapshot(scene))  # restyled
                raise RuntimeError("disk full")
        assert _same_snapshot(before, _style_snapshot(scene))
    finally:
        p.close()


@pytest.mark.ui
def test_tags_spans_and_labels_take_their_light_shades(qapp, monkeypatch, tmp_path):
    """Inside a light export: a tag line in the darker shade that keeps 3:1 as
    drawn at its alpha over white (alpha kept), its label in the text shade on a
    white backing, the recording span a light tint of its colour (alpha kept, so
    it hides no curve) between edges that keep 3:1 as drawn, the legend and title
    text dark."""
    _qt()
    import pyqtgraph as pg
    from pyqtgraph.exporters import ImageExporter
    from qtpy.QtGui import QColor
    from ferrodac.ui._common import export_color
    from ferrodac.ui.exporttheme import LIGHT_FOREGROUND, themed_export
    p = _chart(qapp, monkeypatch)
    try:
        line = next(it for it, kind in p._marker_lines.values() if kind == "line")
        region = next(it for it, kind in p._marker_lines.values() if kind == "region")
        seen = {}
        with themed_export(ImageExporter(p.export_item()), "light"):
            seen["line"] = QColor(line.pen.color())
            seen["label"] = QColor(line.label.textItem.defaultTextColor())
            seen["fill"] = QColor(line.label.fill.color())
            seen["region"] = QColor(region.brush.color())
            seen["edges"] = [QColor(e.pen.color()) for e in region.lines]
            seen["legend"] = [lb.opts["color"] for _s, lb in p._legend.items]
            seen["title"] = p.plot.getPlotItem().titleLabel.opts["color"]
        assert line.pen.color().name() == YELLOW              # the screen's, back
        lc = seen["line"]
        assert lc.alpha() == line.pen.color().alpha() < 255
        assert _wcag(_on_white((lc.red(), lc.green(), lc.blue()), lc.alpha())) >= 3.0
        assert (lc.red(), lc.green(), lc.blue(), lc.alpha()) \
            == export_color((*_hex(YELLOW), lc.alpha()), blend=True)
        for e, screen in zip(seen["edges"], region.lines, strict=True):
            assert e.alpha() == screen.pen.color().alpha() < 255
            assert _wcag(_on_white((e.red(), e.green(), e.blue()), e.alpha())) >= 3.0
        tc = seen["label"]
        assert (tc.red(), tc.green(), tc.blue()) == _hex(export_color(YELLOW, text=True))
        assert (seen["fill"].red(), seen["fill"].green(), seen["fill"].blue()) \
            == (255, 255, 255) and seen["fill"].alpha() == line.label.fill.color().alpha()
        rc = seen["region"]
        assert rc.alpha() == region.brush.color().alpha() == 38
        assert _wcag((rc.red(), rc.green(), rc.blue())) >= 3.0
        for c in seen["legend"] + [seen["title"]]:
            assert pg.mkColor(c).name() == LIGHT_FOREGROUND
    finally:
        p.close()


@pytest.mark.ui
def test_a_second_y_axis_in_a_curves_colour_takes_its_darker_shade(qapp, monkeypatch):
    """A plot with a second Y axis (pyqtgraph's own pattern: a ViewBox in the scene,
    a right axis drawn and titled in its curve's colour): the axis pen, its tick
    labels and its title take the colour's shades; all back afterwards."""
    _qt()
    import pyqtgraph as pg
    from pyqtgraph.exporters import ImageExporter
    from ferrodac.ui._common import export_color
    from ferrodac.ui.exporttheme import themed_export
    p = _chart(qapp, monkeypatch, colours=("#4fc3f7",), tags=False)
    try:
        pi = p.plot.getPlotItem()
        vb2 = pg.ViewBox()
        pi.showAxis("right")
        pi.scene().addItem(vb2)
        ax = pi.getAxis("right")
        ax.linkToView(vb2)
        ax.setPen(YELLOW)
        ax.setTextPen(YELLOW)
        ax.setLabel("Flow", units="l/min", color=YELLOW)
        curve = pg.PlotDataItem([0, 1, 2], [1, 3, 2], pen=pg.mkPen(YELLOW, width=1))
        vb2.addItem(curve)
        _process_until(qapp, lambda: False, 0.1)
        before = _style_snapshot(pi.scene())
        with themed_export(ImageExporter(p.export_item()), "light"):
            pen, text = ax.pen().color().name(), ax.textPen().color().name()
            title = ax.labelStyle["color"]
            cpen = curve.curve.opts["pen"].color().name()
        assert pen == cpen == export_color(YELLOW)
        assert text == title == export_color(YELLOW, text=True)
        assert _same_snapshot(before, _style_snapshot(pi.scene()))
        assert ax.pen().color().name() == YELLOW
    finally:
        p.close()


@pytest.mark.ui
@pytest.mark.parametrize("kind", ["chart", "spectrum", "waterfall", "specwf", "bars",
                                  "composition"])
def test_every_plot_panel_exports_light_and_comes_back_as_it_was(qapp, tmp_path, kind):
    _qt()
    from ferrodac.ui.panels import PANEL_TYPES
    p = PANEL_TYPES[kind][1]()
    p.resize(500, 320)
    p.show()
    try:
        p.set_display_name(kind)
        _process_until(qapp, lambda: False, 0.05)
        scene = p.export_item().scene()
        before = _style_snapshot(scene)
        light = _pixels(_export(p, tmp_path / "l", name=kind))
        assert _dominant(light) == (255, 255, 255), kind
        assert tuple(light[0, 0]) == (255, 255, 255)
        assert _near(light, (0x26, 0x2d, 0x36), 40) > 50, kind    # dark chrome
        assert _same_snapshot(before, _style_snapshot(scene)), kind
        dark = _pixels(_export(p, tmp_path / "d", theme="dark", name=kind))
        assert _dominant(dark) == (0x11, 0x15, 0x1c), kind
    finally:
        p.close()


@pytest.mark.ui
@pytest.mark.parametrize("kind", ["bars", "composition"])
def test_a_bar_chart_exports_its_bars_in_their_light_shades(qapp, tmp_path, kind):
    """pyqtgraph 0.14's BarGraphItem paints from pens and brushes it caches in
    setOpts, not from its opts (review 2026-12-18: the light export kept the
    screen's sky blue and the pale outline). The bars take their darker shade, the
    outline and the error bars the light ink; the very cached objects come back."""
    _qt()
    from ferrodac.ui._common import export_color
    from ferrodac.ui.exporttheme import LIGHT_FOREGROUND
    from ferrodac.ui.panels import PANEL_TYPES
    from ferrodac.ui.workspace import Dashboard
    p = PANEL_TYPES[kind][1]()
    p.resize(500, 320)
    p.show()
    try:
        view = p._view
        view.set_bars(["a", "b", "c", "d"], [3.0, 5.0, 2.0, 4.0],
                      errors=[0.5, 0.4, 0.3, 0.6], title=kind)
        _process_until(qapp, lambda: False, 0.05)
        bars = view._bars
        brush0, pen0 = bars._sharedBrush, bars._sharedPen
        scene = p.export_item().scene()
        before = _style_snapshot(scene)
        grab0 = view.plot.grab().toImage()
        light = _pixels(_export(p, tmp_path / "l", name=kind))
        dark = _pixels(_export(p, tmp_path / "d", theme="dark", name=kind))
        assert bars._sharedBrush is brush0 and bars._sharedPen is pen0
        assert bars._sharedBrush.color().name() == "#4fc3f7"
        assert _same_snapshot(before, _style_snapshot(scene))
        pm = Dashboard._render_panel_preview(None, p, {"width": 600, "height": 0,
                                                        "dpi": 96, "theme": "light"})
        assert pm is not None and _near(_pixels(pm.toImage()), _hex("#4fc3f7"), 12) == 0
        _process_until(qapp, lambda: False, 0.1)
        assert view.plot.grab().toImage() == grab0          # the live chart: as it was
    finally:
        p.close()
    assert _near(light, _hex("#4fc3f7"), 12) == 0, kind          # never the pastel
    assert _near(light, _hex(export_color("#4fc3f7")), 12) > 5000, kind
    assert _near(light, _hex("#c7d0db"), 6) == 0, kind            # no pale outline
    assert _near(light, _hex(LIGHT_FOREGROUND), 40) > 50, kind
    assert _near(dark, _hex("#4fc3f7"), 12) > 5000, kind          # dark: as it was


def _scan(mz, i=0):
    from ferrodac.core.trace import Trace
    y = 1e-11 + sum(a * np.exp(-((mz - c) ** 2) / 0.05)
                    for c, a in ((2, 3e-8), (18, 4e-8), (28, 2e-8 * (1 + 0.2 * i % 3))))
    return Trace(x=mz, y=y, x_label="m/z", y_label="Ion current", y_unit="A")


@pytest.mark.ui
def test_a_spectrum_exports_light_with_its_cursor_labels_readable(qapp, monkeypatch,
                                                                  tmp_path):
    _qt()
    from ferrodac.ui import _common
    from ferrodac.ui._common import export_color
    from ferrodac.ui.panels import SpectrumPanel
    from ferrodac.ui.workspace import SourcePort
    monkeypatch.setitem(_common._PROJECT_COLORS, "rga/scan", YELLOW)
    sp = SpectrumPanel()
    sp.resize(640, 360)
    sp.show()
    try:
        sp.add_source("rga/scan", SourcePort("rga/scan", "RGA", "trace", "", "rga", "device"))
        mz = np.linspace(1.0, 50.0, 1500)
        sp.feed([types.SimpleNamespace(key="rga/scan", t=T, value=_scan(mz), status=0,
                                       partial=False)])
        sp.set_cursors([("c1", "H2O", 18.0, 4e-8, "#81c784")])
        _process_until(qapp, lambda: False, 0.1)
        px = _pixels(_export(sp, tmp_path, name="spectrum"))
        assert _dominant(px) == (255, 255, 255)
        assert _near(px, _hex(export_color(YELLOW)), 30) > 30
        assert _near(px, _hex(YELLOW)) == 0
        label = sp._cursor_lines["c1"].label
        assert label.textItem.defaultTextColor().name() == "#81c784"   # restored
    finally:
        sp.close()


@pytest.mark.ui
def test_a_waterfall_keeps_its_heatmap_and_themes_its_chrome(qapp, tmp_path):
    """The colormap image is exported as it is (so are the tag lines over it, chosen
    to read on the heatmap); background, axes, title and the colour bar's axis
    follow the theme."""
    _qt()
    from ferrodac.core.markers import MarkerModel, SessionClock
    from ferrodac.ui.panels import WaterfallPanel
    wf = WaterfallPanel()
    wf.resize(640, 420)
    wf.show()
    try:
        wf.set_display_name("RGA waterfall")
        wf.add_source("rga/scan", None)
        wf.set_window(T, T + 600.0)
        mz = np.linspace(1.0, 50.0, 400)
        wf.feed([types.SimpleNamespace(key="rga/scan", t=T + 6.0 * i, value=_scan(mz, i),
                                       status=0, partial=False) for i in range(100)])
        m = MarkerModel()
        m.add(T + 200.0, label="Valve open")
        wf.attach_session(SessionClock(T), m)
        wf._render()
        wf.zoom_time(T, T + 600.0)
        _process_until(qapp, lambda: False, 0.2)
        line = next(iter(wf._marker_lines.values()))
        pen_before = line.pen
        light = _pixels(_export(wf, tmp_path / "l", name="wf"))
        dark = _pixels(_export(wf, tmp_path / "d", theme="dark", name="wf"))
    finally:
        wf.close()
    assert tuple(light[0, 0]) == (255, 255, 255) and tuple(dark[0, 0]) == (0x11, 0x15, 0x1c)
    h, w, _ = light.shape
    core = (slice(int(h * 0.15), int(h * 0.85)), slice(int(w * 0.2), int(w * 0.75)))
    same = (light[core] == dark[core]).all(axis=2).mean()
    assert same > 0.97, same                 # the heatmap (and the tag over it) as is
    assert line.pen is pen_before
    assert _near(light, (0x26, 0x2d, 0x36), 40) > 50     # its axes and title, dark


@pytest.mark.ui
def test_a_waterfall_tag_over_missing_scans_lies_on_the_paper(qapp):
    """A heatmap keeps the colours of what lies on it, but a waterfall whose scans
    cover only part of its window has empty (transparent: white) rows (review
    2026-12-18: a tag there kept its pastel line and its dark label box on the
    white page). A tag or a span over missing scans is restyled like a chart's; a
    tag over scans keeps its colours."""
    _qt()
    from pyqtgraph.exporters import ImageExporter
    from qtpy.QtGui import QColor
    from ferrodac.core.markers import MarkerModel, SessionClock
    from ferrodac.core.tag import RECORDING
    from ferrodac.ui._common import export_color
    from ferrodac.ui.exporttheme import themed_export
    from ferrodac.ui.panels import WaterfallPanel
    wf = WaterfallPanel()
    wf.resize(640, 420)
    wf.show()
    try:
        wf.add_source("rga/scan", None)
        wf.set_window(T, T + 600.0)
        mz = np.linspace(1.0, 50.0, 400)
        wf.feed([types.SimpleNamespace(key="rga/scan", t=T + 6.0 * i, value=_scan(mz, i),
                                       status=0, partial=False) for i in range(30)])
        m = MarkerModel()
        on_scans = m.add(T + 100.0, label="in data")
        past = m.add(T + 420.0, label="Valve open")
        span = m.add(T + 450.0, kind=RECORDING, label="REC", t_end=T + 540.0)
        wf.attach_session(SessionClock(T), m)
        wf._render()
        wf.zoom_time(T, T + 600.0)
        _process_until(qapp, lambda: False, 0.2)
        line_in, line_out = wf._marker_lines[on_scans], wf._marker_lines[past]
        region = wf._marker_lines[span]
        line_in, line_out = (x[0] if isinstance(x, tuple) else x
                             for x in (line_in, line_out))
        region = region[0] if isinstance(region, tuple) else region
        pen_in, fill_in = line_in.pen, QColor(line_in.label.fill.color())
        pen_out, brush_out = line_out.pen, region.brush
        with themed_export(ImageExporter(wf.export_item()), "light"):
            kept = (line_in.pen is pen_in,
                    QColor(line_in.label.fill.color()) == fill_in)
            out = QColor(line_out.pen.color())
            out_fill = QColor(line_out.label.fill.color())
            span_brush = QColor(region.brush.color())
        assert line_out.pen is pen_out and region.brush is brush_out     # put back
    finally:
        wf.close()
    assert kept == (True, True)                       # on the scans: as on screen
    screen = pen_out.color()
    assert (out_fill.red(), out_fill.green(), out_fill.blue()) == (255, 255, 255)
    assert span_brush != brush_out.color()            # the span: its light tint
    assert _wcag(_on_white((out.red(), out.green(), out.blue()), out.alpha())) >= 3.0
    assert (out.red(), out.green(), out.blue(), out.alpha()) == export_color(
        (screen.red(), screen.green(), screen.blue(), screen.alpha()), blend=True)


@pytest.mark.ui
def test_a_curve_coloured_like_the_screen_foreground_takes_its_own_shade(qapp,
                                                                         monkeypatch):
    """Only chrome (axes, titles, legend) maps the screen's foreground to the
    light ink; a curve someone coloured #c7d0db takes export_color's shade of it,
    so it stays told apart from a black curve (review 2026-12-18)."""
    _qt()
    from pyqtgraph.exporters import ImageExporter
    from ferrodac.ui._common import export_color
    from ferrodac.ui.exporttheme import LIGHT_FOREGROUND, themed_export
    p = _chart(qapp, monkeypatch, colours=("#c7d0db", "#000000"), tags=False)
    try:
        curves = [p._curves[f"dev/c{i}"] for i in range(2)]
        with themed_export(ImageExporter(p.export_item()), "light"):
            got = [c.curve.opts["pen"].color().name() for c in curves]
            axis = p.plot.getPlotItem().getAxis("left").pen().color().name()
    finally:
        p.close()
    assert got == [export_color("#c7d0db"), "#000000"]
    assert got[0] != LIGHT_FOREGROUND
    assert axis == LIGHT_FOREGROUND


@pytest.mark.ui
def test_the_right_click_export_draws_in_the_charts_theme(qapp, make_window,
                                                          monkeypatch, tmp_path):
    """pyqtgraph's own right-click ▸ Export… on a dashboard chart (review
    2026-12-18: it wrote dark images whatever the settings said): its PNG (also
    through the file dialog), its clipboard copy, its SVG and an "Entire Scene"
    export follow the chart's export theme; the live chart and the exporter's
    own background parameter come back as they were."""
    _qt()
    from pyqtgraph.exporters import ImageExporter, SVGExporter
    from qtpy.QtGui import QImage
    from qtpy.QtWidgets import QApplication
    from ferrodac.ui._common import export_color
    w = make_window()
    d = w.dashboard
    panel = d.panel(d.add_panel("chart"))
    p = _chart(qapp, monkeypatch, tags=False, panel=panel)
    scene = p.export_item().scene()
    scene.contextMenuItem = p.plot.getPlotItem().vb        # as a right-click sets it
    scene.contextMenu[0].trigger()                         # ▸ Export...
    dlg = scene.exportDialog
    dlg.selectBox.hide()                                   # as Export / Copy do
    before = _style_snapshot(scene)                        # (with its select box)
    ochre, dark_bg = _hex(export_color(YELLOW)), (0x11, 0x15, 0x1c)

    def pick(cls):
        for i in range(dlg.ui.formatList.count()):
            if dlg.ui.formatList.item(i).expClass is cls:
                dlg.ui.formatList.setCurrentRow(i)
                return dlg.currentExporter
        raise AssertionError(cls)

    def light(px):
        return (_dominant(px) == (255, 255, 255) and _near(px, ochre) > 50
                and _near(px, _hex(YELLOW)) == 0)
    try:
        exp = pick(ImageExporter)
        exp.parameters()["width"] = 600
        assert light(_pixels(exp.export(toBytes=True)))
        assert exp.parameters()["background"].name() == "#11151c"   # put back
        dlg.ui.copyBtn.click()                             # Copy
        assert light(_pixels(QApplication.clipboard().image()))
        dlg.ui.exportBtn.click()                           # Export: the file dialog
        path = str(tmp_path / "menu.png")
        exp.fileDialog.fileSelected.emit(path)             # … whose answer renders
        exp.fileDialog.close()
        assert light(_pixels(QImage(path)))
        svg = pick(SVGExporter).export(toBytes=True)
        svg = svg.decode() if isinstance(svg, bytes) else str(svg)
        assert 'fill="#ffffff"' in svg and export_color(YELLOW) in svg
        assert YELLOW not in svg.lower()
        dlg.ui.itemTree.setCurrentItem(dlg.ui.itemTree.topLevelItem(0))  # the scene
        exp = pick(ImageExporter)
        dlg.selectBox.hide()
        assert light(_pixels(exp.export(toBytes=True)))
        panel.export_spec = {"theme": "dark"}              # this chart: dark
        assert _dominant(_pixels(exp.export(toBytes=True))) == dark_bg
        assert _same_snapshot(before, _style_snapshot(scene))
    finally:
        dlg.close()


@pytest.mark.ui
def test_every_plot_panels_right_click_export_follows_the_theme(qapp, make_window):
    """Each plot view of each exporting panel kind the dashboard makes opens the
    themed export dialog from its right-click ▸ Export…."""
    _qt()
    import pyqtgraph as pg
    from ferrodac.ui.exporttheme import _ThemedExportDialog
    w = make_window()
    d = w.dashboard
    for kind in ("chart", "spectrum", "waterfall", "specwf", "bars", "composition"):
        panel = d.panel(d.add_panel(kind))
        views = panel.findChildren(pg.GraphicsView)
        assert views, kind
        for view in views:
            scene = view.scene()
            scene.contextMenuItem = None
            scene.contextMenu[0].trigger()
            assert isinstance(scene.exportDialog, _ThemedExportDialog), kind
            scene.exportDialog.close()


# -- settings: the spec, the dialog, the layout -----------------------------------
@pytest.mark.ui
def test_the_theme_layers_like_width_height_and_dpi(qapp, make_window):
    _qt()
    from ferrodac.ui.workspace import EXPORT_DEFAULT
    assert EXPORT_DEFAULT["theme"] == "light"
    w = make_window()
    d = w.dashboard
    pid = d.add_panel("chart")
    panel = d.panel(pid)
    assert d.export_spec_for(panel)["theme"] == "light"                # built-in
    d.export_default = {"width": 1200, "height": 0, "dpi": 150}         # up to 1.4.4
    assert d.export_spec_for(panel)["theme"] == "light"
    d.export_default = {"width": 1200, "height": 0, "dpi": 150, "theme": "dark"}
    assert d.export_spec_for(panel)["theme"] == "dark"                 # project
    panel.export_spec = {"width": 800, "height": 0, "dpi": 96}          # no theme: the
    assert d.export_spec_for(panel)["theme"] == "dark"                 # project's
    panel.export_spec = {"width": 800, "height": 0, "dpi": 96, "theme": "light"}
    spec = d.export_spec_for(panel)
    assert spec["theme"] == "light" and spec["width"] == 800           # per chart
    data = d.export_layout()
    assert data["export_default"]["theme"] == "dark"
    entry = next(e for e in data["panels"] if e["id"] == pid)
    assert entry["export_spec"]["theme"] == "light"
    d.clear_layout()
    d.export_default = None
    d.import_layout(data)
    assert d.export_default["theme"] == "dark"
    assert d.export_spec_for(d.panel(pid))["theme"] == "light"


@pytest.mark.ui
def test_the_dialog_edits_the_theme_and_previews_it(qapp):
    _qt()
    from ferrodac.ui.panels import ExportConfigDialog
    asked = []

    def render(spec):
        asked.append(dict(spec))
        return None
    dlg = ExportConfigDialog({"width": 1200, "height": 0, "dpi": 150}, render,
                             overridable=True, overriding=True)
    try:
        assert dlg._theme.currentData() == "light"          # no key: light
        assert asked[-1]["theme"] == "light"
        dlg._theme.setCurrentIndex(dlg._theme.findData("dark"))
        assert _process_until(qapp, lambda: asked[-1]["theme"] == "dark", 2.0)
        assert dlg.result_spec() == {"width": 1200, "height": 0, "dpi": 150,
                                     "theme": "dark"}
        dlg._override.setChecked(False)
        assert not dlg._theme.isEnabled() and dlg.result_spec() is None
    finally:
        dlg.deleteLater()
    dlg = ExportConfigDialog({"width": 900, "theme": "dark", "format": "svg"}, None)
    try:
        assert dlg._theme.currentData() == "dark"
        assert dlg.result_spec()["format"] == "svg"         # a later version's key, kept
    finally:
        dlg.deleteLater()


@pytest.mark.ui
def test_with_the_override_off_the_preview_shows_the_project_default(qapp):
    """Unticking a chart's override means it exports at the project default, so
    the preview and the size readout show that, not the greyed-out fields."""
    _qt()
    from ferrodac.ui.panels import ExportConfigDialog
    asked = []

    def render(spec):
        asked.append(dict(spec))
        return None
    project = {"width": 1600, "height": 0, "dpi": 96, "theme": "light"}
    dlg = ExportConfigDialog({"width": 800, "height": 0, "dpi": 300, "theme": "dark"},
                             render, overridable=True, overriding=True,
                             fallback=project)
    try:
        assert asked[-1]["theme"] == "dark" and asked[-1]["width"] == 800
        dlg._override.setChecked(False)
        assert _process_until(qapp, lambda: asked[-1]["theme"] == "light", 2.0)
        assert asked[-1]["width"] == 1600
        assert "1600 px" in dlg._phys.text() and "96 dpi" in dlg._phys.text()
        assert dlg._theme.currentData() == "dark"            # the edit is kept …
        dlg._override.setChecked(True)                      # … for a re-tick
        assert _process_until(qapp, lambda: asked[-1]["theme"] == "dark", 2.0)
    finally:
        dlg.deleteLater()


@pytest.mark.ui
def test_the_chart_dialog_is_given_the_project_default(qapp, make_window, monkeypatch):
    _qt()
    from ferrodac.ui import workspace
    seen = {}

    class Fake:
        def __init__(self, spec, render, parent=None, **kw):
            seen.update(kw, spec=spec)

        def exec(self):
            return False
    monkeypatch.setattr(workspace, "ExportConfigDialog", Fake)
    w = make_window()
    d = w.dashboard
    panel = d.panel(d.add_panel("chart"))
    d.export_default = {"width": 1200, "theme": "dark"}
    panel.export_spec = {"theme": "light"}
    d._configure_export(panel)
    assert seen["fallback"]["theme"] == "dark" and seen["fallback"]["width"] == 1200
    assert seen["spec"]["theme"] == "light"


@pytest.mark.ui
def test_a_theme_this_build_does_not_know_survives_ok(qapp):
    """A later version's theme value shows as the Light this build exports at and
    is written back as it came, unless the user picks a theme."""
    _qt()
    from ferrodac.ui._common import EXPORT_THEMES
    from ferrodac.ui.panels import ExportConfigDialog
    dlg = ExportConfigDialog({"width": 900, "height": 0, "dpi": 96, "theme": "print"},
                             None)
    try:
        assert [dlg._theme.itemData(i) for i in range(dlg._theme.count())] \
            == list(EXPORT_THEMES)
        assert dlg._theme.currentData() == "light"
        dlg._w.setValue(1000)                               # only the width changed
        assert dlg.result_spec() == {"width": 1000, "height": 0, "dpi": 96,
                                     "theme": "print"}
        dlg._theme.setCurrentIndex(dlg._theme.findData("dark"))
        assert dlg.result_spec()["theme"] == "dark"
    finally:
        dlg.deleteLater()


# -- the paths that write PNGs: recording plots, procedure plots ----------------
def _wait(qapp, cond, timeout=20.0):
    return _process_until(qapp, cond, timeout)


@pytest.mark.ui
def test_recording_plots_export_light_unless_the_project_says_dark(qapp, make_window,
                                                                   tmp_path):
    _qt()
    from qtpy.QtGui import QImage
    from ferrodac.core.tag import RECORDING
    from ferrodac.ui.workspace import SourcePort
    w = make_window()
    now = time.time()
    db = w.dashboard
    st = w.store_writer.store
    st.add_source("dev/a")
    ts = now - 4000.0 + np.arange(600) * 0.5
    st.append("dev/a", ts, 1.0 + np.sin(ts) ** 2, epoch="e0")
    st.finalize_rollups("dev/a")
    db._sources["dev/a"] = SourcePort("dev/a", "A", "float", "", "dev", "device")
    pid = db.default_sink_id or db.add_panel("chart")
    db.set_route("dev/a", pid, True)
    rid = db.markers.add(now - 4000.0, kind=RECORDING, label="REC")
    db.markers.update(rid, t_end=now - 3700.0)
    for theme, bg in ((None, (255, 255, 255)), ("dark", (0x11, 0x15, 0x1c))):
        db.export_default = None if theme is None else {"theme": theme}
        got = []
        w._render_recording_plots(rid, str(tmp_path / str(theme)), on_done=got.append)
        assert _wait(qapp, lambda got=got: got)
        assert len(got[0]) == 1
        px = _pixels(QImage(got[0][0]["abspath"]))
        assert _dominant(px) == bg, theme


@pytest.mark.ui
def test_a_procedure_plot_follows_the_project_default(qapp, make_window, tmp_path):
    """A procedure's ctx.plot renders a bare chart the host builds (prebuilt): it has
    no per-chart override, so the project default decides; its threshold line
    (the procedure plot's orange) takes its darker shade on white."""
    _qt()
    import pyqtgraph as pg
    from qtpy.QtCore import Qt
    from qtpy.QtGui import QImage
    from ferrodac.ui._common import export_color
    from ferrodac.ui.panels import PANEL_TYPES
    w = make_window()
    now = time.time()

    def bare(name):
        p = PANEL_TYPES["chart"][1]()
        p.panel_id = name
        p.set_display_name("Pump-down")
        p.apply_config({"logy": False})
        p.plot.addItem(pg.InfiniteLine(pos=0.5, angle=0, pen=pg.mkPen(   # (3 px: a
            "#ffa94d", width=3, style=Qt.PenStyle.DashLine)))           # solid core)
        return p

    out = {}
    for theme in (None, "dark"):
        w.dashboard.export_default = None if theme is None else {"theme": theme}
        got = []
        w._render_offscreen([bare(f"plot-{theme}")], now - 60, now,
                            str(tmp_path / str(theme)), None, got.append, prebuilt=True,
                            sources=lambda: [], label="Procedure plot")
        assert _wait(qapp, lambda got=got: got)
        assert len(got[0]) == 1
        out[theme] = _pixels(QImage(got[0][0]["abspath"]))
    assert _dominant(out[None]) == (255, 255, 255)
    assert _near(out[None], _hex(export_color("#ffa94d")), 40) > 20
    assert _near(out[None], _hex("#ffa94d"), 20) == 0
    assert _dominant(out["dark"]) == (0x11, 0x15, 0x1c)


@pytest.mark.ui
def test_the_dpi_tag_and_the_size_are_unchanged_by_the_theme(qapp, monkeypatch, tmp_path):
    _qt()
    p = _chart(qapp, monkeypatch, tags=False)
    try:
        spec = {"width": 1000, "height": 500, "dpi": 300}
        light = _export(p, tmp_path / "l", spec=spec, name="a")
        dark = _export(p, tmp_path / "d", spec={**spec, "theme": "dark"}, name="a")
    finally:
        p.close()
    assert light.size() == dark.size()
    for img in (light, dark):
        assert round(img.dotsPerMeterX() * 0.0254) == 300


def test_the_light_foreground_reads_on_white():
    from ferrodac.ui.exporttheme import LIGHT_BACKGROUND, LIGHT_FOREGROUND
    assert LIGHT_BACKGROUND == "#ffffff"
    assert _wcag(_hex(LIGHT_FOREGROUND)) >= 12.0
