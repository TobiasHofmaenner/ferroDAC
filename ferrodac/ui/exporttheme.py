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

- axes: line, ticks and tick labels in ``LIGHT_FOREGROUND``; the grid is drawn
  with the tick pen at its own alpha, so it follows as a light grey; an axis title
  in the screen's foreground turns ``LIGHT_FOREGROUND``, one in a curve's colour
  takes that colour's text shade;
- plot titles and legend labels (pyqtgraph ``LabelItem``) the same way; a legend
  keeps its (transparent) background, a legend fill would turn white;
- curves, σ bands, tag lines, recording spans, procedure threshold lines, bars,
  error bars: ``_common.export_color`` (same hue, darker shade until 3:1 on white,
  alpha kept: a translucent span stays a light tint that hides no curve);
- words drawn in a colour (tag labels, cursor labels, condition words):
  ``export_color(text=True)`` (4.5:1), and their dark backing fill turns white at
  the same alpha, so a label over a curve stays readable on paper.

What lies over a heatmap (in the view of a waterfall's image or of a colour bar's
gradient: tag lines, their labels, recording spans, the colour bar's handles)
keeps its colours: the heatmap is exported unchanged, and those colours were
chosen to read on it. The waterfall's
chrome around it (axes, title, the colour bar's axis) follows the theme.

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

import pyqtgraph as pg
from qtpy.QtCore import Qt
from qtpy.QtGui import QBrush, QColor, QPen
from qtpy.QtWidgets import QGraphicsPixmapItem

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
    exporter.parameters()["background"] = QColor(LIGHT_BACKGROUND)
    undo: list = []
    try:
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


def _light(color, *, text: bool = False) -> QColor:
    """``color``'s light-export colour: the screen's foreground becomes
    LIGHT_FOREGROUND, any other colour its darker shade (export_color); alpha kept."""
    c = pg.mkColor(color)
    if _rgb(c) == _rgb(pg.mkColor(pg.getConfigOption("foreground"))):
        out = QColor(LIGHT_FOREGROUND)
    else:
        out = QColor(*export_color(_rgb(c), "light", text=text))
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


def _pen(pen, *, text: bool = False):
    """A copy of ``pen`` in its light colour (width, dashes, cap, cosmetic kept);
    None and an invisible or gradient pen come back as they are."""
    if pen is None:
        return None
    p = QPen(pg.mkPen(pen))
    if p.style() == Qt.PenStyle.NoPen or p.brush().style() not in _PLAIN_BRUSHES:
        return pen
    p.setColor(_light(p.color(), text=text))
    return p


def _brush(brush, *, backdrop: bool = False):
    """A copy of ``brush`` in its light colour (or, ``backdrop``, made white); None,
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
    a tag label is its line's sibling). Every change has its undo in ``undo``
    first; an item that cannot be restyled is exported in its screen colours."""
    scene = item.scene() if hasattr(item, "scene") else None
    items = list(scene.items()) if scene is not None else [item]
    on_image = {_view_of(it) for it in items
                if isinstance(it, _IMAGES) and it.isVisible()} - {None}
    for it in items:
        if not it.isVisible():
            continue
        for kind, fn, data_layer in _HANDLERS:
            if isinstance(it, kind):
                if data_layer and on_image and _view_of(it) in on_image:
                    break                      # over a heatmap: keeps its colours
                try:
                    fn(it, undo)
                except Exception:              # noqa: BLE001 — export it unstyled
                    log.warning("light export: %s keeps its screen colours",
                                type(it).__name__, exc_info=True)
                break


#: a heatmap (a waterfall's image) and a colour bar's gradient (a pixmap item)
_IMAGES = (pg.ImageItem, QGraphicsPixmapItem)


def _view_of(item):
    """The ViewBox ``item`` is drawn in (its nearest ViewBox ancestor), or None."""
    parent = item.parentItem()
    while parent is not None and not isinstance(parent, pg.ViewBox):
        parent = parent.parentItem()
    return parent


# Each restyle registers its undo BEFORE it changes anything, so an item that
# fails half-way is put back whole.
def _axis(ax, undo: list) -> None:
    saved = (ax._pen, ax._textPen, ax._tickPen, ax.labelStyle)

    def restore():
        ax._pen, ax._textPen, ax._tickPen, ax.labelStyle = saved
        _redraw_axis(ax)
    undo.append(restore)
    ax._pen = _pen(ax.pen())
    ax._textPen = _pen(ax.textPen(), text=True)
    if ax._tickPen is not None:
        ax._tickPen = _pen(ax._tickPen)
    style = dict(ax.labelStyle)
    if "color" in style:
        style["color"] = _light(style["color"], text=True).name()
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
                              else pg.getConfigOption("foreground"), text=True)
    lb.setText(lb.text)


def _legend(lg, undo: list) -> None:
    pen, brush = lg.opts.get("pen"), lg.opts.get("brush")
    if pen is None and brush is None:          # transparent, no frame: as it is
        return

    def restore():
        lg.opts["pen"], lg.opts["brush"] = pen, brush
        lg.update()
    undo.append(restore)
    lg.opts["pen"], lg.opts["brush"] = _pen(pen), _brush(brush, backdrop=True)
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
    t.color = _light(t.color, text=True)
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
    e.opts["pen"] = _pen(pen if pen is not None else pg.getConfigOption("foreground"))
    e.update()


def _bars(b, undo: list) -> None:
    saved = {k: b.opts.get(k) for k in ("pen", "brush", "pens", "brushes")}

    def restore():
        b.opts.update(saved)
        _redraw_bars(b)
    undo.append(restore)
    if saved["pen"] is None and saved["pens"] is None:
        b.opts["pen"] = _pen(pg.getConfigOption("foreground"))   # its default
    elif saved["pen"] is not None:
        b.opts["pen"] = _pen(saved["pen"])
    if saved["pens"] is not None:
        b.opts["pens"] = [_pen(p) for p in saved["pens"]]
    if saved["brush"] is not None:
        b.opts["brush"] = _brush(saved["brush"])
    if saved["brushes"] is not None:
        b.opts["brushes"] = [_brush(x) for x in saved["brushes"]]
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
