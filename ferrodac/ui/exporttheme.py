"""The Light theme of a plot image export (DESIGN §14, decided 2026-12-18).

The screen is dark (``panels.py``: background ``#11151c``, foreground ``#c7d0db``)
and so was every PNG a chart exported, until users asked for exports that print
and sit on a white document page. ``themed_export(exporter, theme)`` wraps one
``ImageExporter.export`` call: for "light" it hands the exporter a white
background and restyles the scene it renders for exactly as long as the export
runs, then puts every pen, brush and text colour back. For "dark" it does nothing
at all, so a dark export is the image it always was.

Restyled, never rebuilt: the same items are drawn, only their colours change
(widths, dashes, symbols, alphas, positions and data are untouched):

- chrome (axes: line, ticks, tick labels, titles; plot titles, legend text and
  frame; the default outline of bars and error bars): the screen's foreground is
  the dark theme's ink and turns ``LIGHT_FOREGROUND``; the grid is drawn with the
  tick pen at its own alpha, so it follows as a light grey; an axis drawn or
  titled in a curve's colour takes that colour's shades; a legend keeps its
  (transparent) background, a legend fill would turn white;
- everything drawn in a colour of its own (curves, σ bands, tag lines, recording
  spans, procedure threshold lines, bars): ``_common.export_color``, the one rule,
  even for a curve someone coloured like the foreground (same hue, darker shade).
  Lines and marks are shaded as drawn (``blend``): a tag line at 60 % alpha
  reaches 3:1 once blended with the white, alpha kept. Fills are shaded opaque,
  alpha kept, so a translucent span stays a light tint that hides no curve;
- words drawn in a colour (tag labels, cursor labels, condition words):
  ``export_color(text=True)`` (4.5:1), and their dark backing fill turns white at
  the same alpha, so a label over a curve stays readable on paper.

What lies over a heatmap's drawn pixels (a waterfall's image, a colour bar's
gradient: tag lines and their labels over scans, recording spans across them, the
colour bar's handles) keeps its colours: the heatmap is exported unchanged, and
those colours were chosen to read on it. What lies beside it or over its empty
rows (a heatmap's missing scans are transparent, so white on paper) is on the
paper and is restyled like a chart's. The waterfall's chrome (axes, title, the
colour bar's axis) follows the theme.

pyqtgraph's own right-click ▸ Export… on a dashboard panel goes through the same
restyle (``follow_theme_in_export_menu``): its PNG, SVG and clipboard copies come
out in the chart's export theme, at the size its own dialog sets.

The live dashboard is never changed where anyone could see it: the export is
synchronous on the GUI thread, so nothing repaints between the restyle and the
restore, and the restore puts back the very objects it took away (pens, brushes,
colours), then asks the restyled items for a repaint so any cached picture is
redrawn from them. The export dialog's preview renders the live chart this way;
the recording and procedure plots render off-screen copies (``plotrender.py``)."""

from __future__ import annotations

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

import contextlib
import logging
import math

import numpy as np
import pyqtgraph as pg
from pyqtgraph.exporters import ImageExporter, SVGExporter
from pyqtgraph.GraphicsScene.exportDialog import ExportDialog
from qtpy.QtCore import Qt
from qtpy.QtGui import QBrush, QColor, QPen
from qtpy.QtWidgets import QGraphicsPixmapItem, QGraphicsScene

from ._common import export_color, export_theme

log = logging.getLogger("ferrodac")

#: the paper: pure white, so an exported chart has no visible box on a white
#: document page or a PDF (a near-white would show as a grey rectangle)
LIGHT_BACKGROUND = "#ffffff"
#: axes, ticks, tick labels, titles and legend text of a light export (the dark
#: theme's foreground, ``#c7d0db``, maps to this); 14:1 on white
LIGHT_FOREGROUND = "#262d36"

_PLAIN_BRUSHES = frozenset({
    Qt.BrushStyle.SolidPattern, Qt.BrushStyle.Dense1Pattern,
    Qt.BrushStyle.Dense2Pattern, Qt.BrushStyle.Dense3Pattern,
    Qt.BrushStyle.Dense4Pattern, Qt.BrushStyle.Dense5Pattern,
    Qt.BrushStyle.Dense6Pattern, Qt.BrushStyle.Dense7Pattern,
    Qt.BrushStyle.HorPattern, Qt.BrushStyle.VerPattern, Qt.BrushStyle.CrossPattern,
    Qt.BrushStyle.BDiagPattern, Qt.BrushStyle.FDiagPattern,
    Qt.BrushStyle.DiagCrossPattern})


@contextlib.contextmanager
def themed_export(exporter, theme):
    """Run the ``with`` body (``exporter.export(...)``) in ``theme`` ("light" or
    "dark", or an export spec dict; ``_common.export_theme`` decides). Light: a
    white background and the scene of ``exporter.item`` restyled, every change
    undone on the way out, also when the export raises. Dark: nothing changes."""
    if export_theme(theme) != "light":
        yield
        return
    undo: list = []
    try:
        # the exporter's own background parameter too: the export dialog's exporter
        # outlives this export, and its next one may be dark
        params = exporter.parameters()
        background = params["background"]
        undo.append(lambda: params.__setitem__("background", background))
        params["background"] = QColor(LIGHT_BACKGROUND)
        _restyle(exporter.item, undo)
        yield
    finally:
        for step in reversed(undo):
            try:
                step()
            except Exception:                     # noqa: BLE001 — restore the rest
                log.warning("light export: an item could not be restored",
                            exc_info=True)


# -- colours ------------------------------------------------------------------------
def _rgb(c: QColor) -> tuple:
    return (c.red(), c.green(), c.blue())


def _light(color, *, text: bool = False, chrome: bool = False,
           blend: bool = False) -> QColor:
    """``color``'s light-export colour, alpha kept: its darker shade
    (export_color, ``blend`` for a line or a word drawn at its alpha); on
    ``chrome`` (axes, titles, legend, the default outline of bars and error bars)
    the screen's foreground is the dark theme's ink and becomes LIGHT_FOREGROUND.
    A curve or a tag someone coloured like the foreground is not chrome: it takes
    its own shade, so it stays told apart from a black one."""
    c = pg.mkColor(color)
    if chrome and _rgb(c) == _rgb(pg.mkColor(pg.getConfigOption("foreground"))):
        out = QColor(LIGHT_FOREGROUND)
    else:
        out = QColor(*export_color((*_rgb(c), c.alpha()), "light", text=text,
                                   blend=blend)[:3])
    out.setAlpha(c.alpha())
    return out


def _backdrop(color) -> QColor:
    """A fill behind words (a tag label's, a legend's): a dark one turns white at
    its own alpha; a light one stays."""
    c = pg.mkColor(color)
    if sum(_rgb(c)) >= 3 * 128:
        return c
    out = QColor(LIGHT_BACKGROUND)
    out.setAlpha(c.alpha())
    return out


def _pen(pen, *, text: bool = False, chrome: bool = False):
    """A copy of ``pen`` in its light colour, shaded as drawn at its alpha (width,
    dashes, cap, cosmetic kept); None and an invisible or gradient pen come back
    as they are."""
    if pen is None:
        return None
    p = QPen(pg.mkPen(pen))
    if p.style() == Qt.PenStyle.NoPen or p.brush().style() not in _PLAIN_BRUSHES:
        return pen
    p.setColor(_light(p.color(), text=text, chrome=chrome, blend=True))
    return p


def _brush(brush, *, backdrop: bool = False):
    """A copy of ``brush`` in its light colour, the opaque colour shaded and its
    alpha kept (a fill stays the tint it was), or, ``backdrop``, made white; None,
    no brush and a gradient or texture brush come back as they are."""
    if brush is None:
        return None
    b = QBrush(pg.mkBrush(brush))
    if b.style() not in _PLAIN_BRUSHES:
        return brush
    b.setColor(_backdrop(b.color()) if backdrop else _light(b.color()))
    return b


# -- the scene -------------------------------------------------------------------
def _restyle(item, undo: list) -> None:
    """Restyle every shown item of ``item``'s scene (the exporter renders the
    scene within the item's rectangle, so also items that are not its children:
    a tag label is its line's sibling; ``item`` may be the scene itself, pyqtgraph's
    "Entire Scene"). Every change has its undo in ``undo`` first; an item that
    cannot be restyled is exported in its screen colours."""
    items = _scene_items(item)
    images: dict = {}                          # ViewBox -> the heatmaps drawn in it
    for it in items:
        if isinstance(it, _IMAGES) and it.isVisible():
            view = _view_of(it)
            if view is not None:
                images.setdefault(view, []).append(it)
    for it in items:
        if not it.isVisible():
            continue
        for kind, fn, data_layer in _HANDLERS:
            if isinstance(it, kind):
                if data_layer and _over_heatmap(it, images.get(_view_of(it), ())):
                    break                      # on a heatmap: keeps its colours
                try:
                    fn(it, undo)
                except Exception:              # noqa: BLE001 — export it unstyled
                    log.warning("light export: %s keeps its screen colours",
                                type(it).__name__, exc_info=True)
                break


#: a heatmap (a waterfall's image) and a colour bar's gradient (a pixmap item)
_IMAGES = (pg.ImageItem, QGraphicsPixmapItem)


def _scene_items(item) -> list:
    """Every item of the scene ``item`` is drawn in (``item`` may be the scene)."""
    if isinstance(item, QGraphicsScene):
        return list(item.items())
    scene = item.scene() if hasattr(item, "scene") else None
    return list(scene.items()) if scene is not None else [item]


def _view_of(item):
    """The ViewBox ``item`` is drawn in (its nearest ViewBox ancestor), or None."""
    parent = item.parentItem()
    while parent is not None and not isinstance(parent, pg.ViewBox):
        parent = parent.parentItem()
    return parent


def _over_heatmap(item, images) -> bool:
    """``item`` lies over pixels one of ``images`` draws: its colours were chosen
    to read on the heatmap, which is exported as it is. Beside a heatmap, or over
    its empty rows (a missing scan is NaN, drawn transparent: white on paper), it
    lies on the paper instead."""
    if not images:
        return False
    rect = item.sceneBoundingRect()
    return any(_draws_under(img, rect) for img in images)


def _draws_under(img, scene_rect) -> bool:
    """``img`` (an ImageItem or a colour bar's pixmap) draws a pixel somewhere
    under ``scene_rect``: a finite value of a float image, any pixel of another."""
    r = img.mapRectFromScene(scene_rect).intersected(img.boundingRect())
    if r.width() <= 0 or r.height() <= 0:
        return False
    data = getattr(img, "image", None) if isinstance(img, pg.ImageItem) else None
    if data is None:
        return isinstance(img, QGraphicsPixmapItem)
    w, h = img.width(), img.height()
    if not w or not h:
        return False
    x0 = min(max(0, math.floor(r.left())), w - 1)
    y0 = min(max(0, math.floor(r.top())), h - 1)
    x1 = max(x0 + 1, min(w, math.ceil(r.right())))
    y1 = max(y0 + 1, min(h, math.ceil(r.bottom())))
    sub = data[x0:x1, y0:y1] if img.axisOrder == "col-major" else data[y0:y1, x0:x1]
    if not np.issubdtype(sub.dtype, np.floating):
        return sub.size > 0
    return bool(np.isfinite(sub).any())


# Each restyle registers its undo BEFORE it changes anything, so an item that
# fails half-way is put back whole.
def _axis(ax, undo: list) -> None:
    saved = (ax._pen, ax._textPen, ax._tickPen, ax.labelStyle)

    def restore():
        ax._pen, ax._textPen, ax._tickPen, ax.labelStyle = saved
        _redraw_axis(ax)
    undo.append(restore)
    ax._pen = _pen(ax.pen(), chrome=True)
    ax._textPen = _pen(ax.textPen(), text=True, chrome=True)
    if ax._tickPen is not None:
        ax._tickPen = _pen(ax._tickPen, chrome=True)
    style = dict(ax.labelStyle)
    if "color" in style:
        style["color"] = _light(style["color"], text=True, chrome=True).name()
    ax.labelStyle = style
    _redraw_axis(ax)


def _redraw_axis(ax) -> None:
    ax.picture = None                          # the cached ticks, redrawn at paint
    ax.label.setHtml(ax.labelString())         # the title's colour is in its HTML
    ax.update()


def _label(lb, undo: list) -> None:
    """A plot title or a legend entry's text (colour None = the foreground)."""
    color = lb.opts.get("color")

    def restore():
        lb.opts["color"] = color
        lb.setText(lb.text)
    undo.append(restore)
    lb.opts["color"] = _light(color if color is not None
                              else pg.getConfigOption("foreground"), text=True,
                              chrome=True)
    lb.setText(lb.text)


def _legend(lg, undo: list) -> None:
    pen, brush = lg.opts.get("pen"), lg.opts.get("brush")
    if pen is None and brush is None:          # transparent, no frame: as it is
        return

    def restore():
        lg.opts["pen"], lg.opts["brush"] = pen, brush
        lg.update()
    undo.append(restore)
    lg.opts["pen"], lg.opts["brush"] = _pen(pen, chrome=True), _brush(brush, backdrop=True)
    lg.update()


def _text(t, undo: list) -> None:
    """A TextItem (a tag's or a cursor's label, a condition word): its words in
    their text shade, a dark backing fill white."""
    saved = (t.color, t.textItem.defaultTextColor(), t.fill, t.border)

    def restore():
        t.color, default, t.fill, t.border = saved
        t.textItem.setDefaultTextColor(default)
        t.update()
    undo.append(restore)
    t.color = _light(t.color, text=True, blend=True)
    t.textItem.setDefaultTextColor(t.color)
    t.fill = _brush(t.fill, backdrop=True)
    t.border = _pen(t.border)
    t.update()


def _line(ln, undo: list) -> None:
    saved = (ln.pen, ln.hoverPen, ln.currentPen)

    def restore():
        ln.pen, ln.hoverPen, ln.currentPen = saved
        ln.update()
    undo.append(restore)
    pen, hover = _pen(ln.pen), _pen(ln.hoverPen)
    ln.currentPen = hover if saved[2] is saved[1] else pen
    ln.pen, ln.hoverPen = pen, hover
    ln.update()


def _region(rg, undo: list) -> None:
    saved = (rg.brush, rg.hoverBrush, rg.currentBrush)

    def restore():
        rg.brush, rg.hoverBrush, rg.currentBrush = saved
        rg.update()
    undo.append(restore)
    brush, hover = _brush(rg.brush), _brush(rg.hoverBrush)
    rg.currentBrush = hover if saved[2] is saved[1] else brush
    rg.brush, rg.hoverBrush = brush, hover
    rg.update()


_STYLE_KEYS = {"pen": _pen, "shadowPen": _pen, "symbolPen": _pen,
               "fillBrush": _brush, "symbolBrush": _brush, "brush": _brush}


def _one_style(v) -> bool:
    """``v`` is one pen/brush/colour (not None, not a per-point list or array)."""
    if isinstance(v, (QPen, QBrush, QColor, str)):
        return True
    return isinstance(v, tuple) and len(v) in (3, 4) \
        and all(isinstance(x, (int, float)) for x in v)


def _opts(item, keys, undo: list, after=None) -> None:
    """Restyle the pens/brushes ``item.opts`` holds under ``keys`` (the legend's
    sample of a PlotDataItem, a curve). A per-point list stays as it is."""
    saved = {k: item.opts[k] for k in keys if k in item.opts}

    def restore():
        item.opts.update(saved)
        if after is not None:
            after()
    undo.append(restore)
    for k, v in saved.items():
        if _one_style(v):
            item.opts[k] = _STYLE_KEYS[k](v)
    if after is not None:
        after()


def _data_item(d, undo: list) -> None:
    # the PlotDataItem draws nothing itself: its curve and scatter children are
    # restyled as items of their own; its opts are what its legend sample draws
    _opts(d, ("pen", "shadowPen", "fillBrush", "symbolPen", "symbolBrush"), undo)


def _curve(c, undo: list) -> None:
    _opts(c, ("pen", "shadowPen", "brush"), undo, after=c.update)


def _scatter(s, undo: list) -> None:
    pen, brush = s.opts.get("pen"), s.opts.get("brush")

    def restore():
        s.setPen(pen)
        s.setBrush(brush)
        s.opts["pen"], s.opts["brush"] = pen, brush      # the very objects
    undo.append(restore)
    s.setPen(_pen(pen))
    s.setBrush(_brush(brush))


def _fill(f, undo: list) -> None:
    pen, brush = f.pen(), f.brush()

    def restore():
        f.setPen(pen)
        f.setBrush(brush)
    undo.append(restore)
    f.setPen(_pen(pen))
    f.setBrush(_brush(brush))


def _error_bars(e, undo: list) -> None:
    pen = e.opts.get("pen")

    def restore():
        e.opts["pen"] = pen
        e.update()
    undo.append(restore)
    e.opts["pen"] = _pen(pen if pen is not None else pg.getConfigOption("foreground"),
                         chrome=True)
    e.update()


#: what pyqtgraph 0.14's BarGraphItem paints with: pens and brushes it builds from
#: its opts in setOpts (_updateColors), not the opts themselves
_BAR_CACHE = ("_sharedPen", "_sharedBrush", "_pens", "_brushes", "_singleColor",
              "_penWidth")


def _bars(b, undo: list) -> None:
    """A bar chart: its pens (the outline: the foreground by default, chrome) and
    brushes in their light colours, then the painting caches rebuilt from them.
    Not through setOpts, which would also re-range the live view; the undo puts
    the very cached objects back."""
    keys = ("pen", "brush", "pens", "brushes")
    saved = {k: b.opts.get(k) for k in keys}
    cache = {k: getattr(b, k) for k in _BAR_CACHE if hasattr(b, k)}

    def restore():
        b.opts.update(saved)
        for k, v in cache.items():
            setattr(b, k, v)
        _redraw_bars(b)
    undo.append(restore)
    b.opts.update({
        "pen": _pen(saved["pen"], chrome=True),
        "brush": _brush(saved["brush"]),
        "pens": (None if saved["pens"] is None
                 else [_pen(p, chrome=True) for p in saved["pens"]]),
        "brushes": (None if saved["brushes"] is None
                    else [_brush(x) for x in saved["brushes"]])})
    rebuild = getattr(b, "_updateColors", None)
    if rebuild is not None:                    # pyqtgraph >= 0.14 paints the caches
        rebuild(dict.fromkeys(keys))
    _redraw_bars(b)


def _redraw_bars(b) -> None:
    b.picture = None                           # BarGraphItem caches its QPicture
    b.update()


# (class, restyle, data_layer): the first class an item is an instance of decides;
# a data-layer item lying over a heatmap keeps its colours (module docstring)
_HANDLERS = (
    (pg.AxisItem, _axis, False),
    (pg.LegendItem, _legend, False),
    (pg.LabelItem, _label, False),
    (pg.TextItem, _text, True),                # InfLineLabel and the tag labels too
    (pg.InfiniteLine, _line, True),
    (pg.LinearRegionItem, _region, True),
    (pg.PlotDataItem, _data_item, True),
    (pg.PlotCurveItem, _curve, True),
    (pg.ScatterPlotItem, _scatter, True),
    (pg.FillBetweenItem, _fill, True),
    (pg.ErrorBarItem, _error_bars, True),
    (pg.BarGraphItem, _bars, True),
)


# -- pyqtgraph's own right-click ▸ Export… ---------------------------------------------
#: the formats that draw the chart (CSV, HDF5 and Matplotlib export its data)
_PICTURES = (ImageExporter, SVGExporter)


def follow_theme_in_export_menu(widget, theme_of) -> None:
    """Make pyqtgraph's own right-click ▸ Export… on every plot view in ``widget``
    (a dashboard panel) draw in the theme ``theme_of()`` returns when an export
    runs (the chart's export settings, ``Dashboard.export_spec_for``). Left as it
    is, it rendered the live scene as the screen shows it: a dark PNG whatever the
    settings said. Its PNG, SVG and clipboard copies go through ``themed_export``;
    size and the other parameters stay its dialog's own. Called again (a later
    call names the current settings), it only swaps ``theme_of``."""
    views = list(widget.findChildren(pg.GraphicsView))
    if isinstance(widget, pg.GraphicsView):
        views.insert(0, widget)
    for view in views:
        scene = view.scene()
        menu = getattr(scene, "contextMenu", None)
        if not menu:
            continue
        if getattr(scene, "_export_theme_of", None) is None:
            # pyqtgraph connected its own "Export..." action to its showExportDialog;
            # the menu is read from this list at each right-click, so an action of
            # the same name in its place opens the themed dialog instead
            action = pg.QtGui.QAction(menu[0].text(), scene)
            action.triggered.connect(lambda _=False, s=scene: _show_export_dialog(s))
            scene.contextMenu = [action, *menu[1:]]
        scene._export_theme_of = theme_of


def _show_export_dialog(scene) -> None:
    dlg = scene.exportDialog
    if not isinstance(dlg, _ThemedExportDialog):
        dlg = scene.exportDialog = _ThemedExportDialog(scene)
    dlg.show(scene.contextMenuItem)


class _ThemedExportDialog(ExportDialog):
    """pyqtgraph's export dialog, its picture exporters drawing in the theme."""

    def exportFormatChanged(self, item, prev):
        super().exportFormatChanged(item, prev)
        exp = self.currentExporter
        if isinstance(exp, _PICTURES):
            _follow_theme(exp, lambda s=self.scene: s._export_theme_of())


def _follow_theme(exp, theme_of) -> None:
    """Wrap ``exp.export`` so each render runs inside ``themed_export``. A call
    without a target only opens the file dialog, which calls ``exp.export`` back
    with the file name (pyqtgraph's Exporter.fileSaveFinished): that call renders."""
    plain = exp.export

    def export(fileName=None, toBytes=False, copy=False):
        if fileName is None and not toBytes and not copy:
            return plain()
        with themed_export(exp, theme_of()):
            return plain(fileName=fileName, toBytes=toBytes, copy=copy)
    exp.export = export
