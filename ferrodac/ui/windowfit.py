"""The main window fits a small screen (user report 2026-12-18, DESIGN §14).

The main window could not be made shorter than its tool docks' minimum heights
added up: each dock's minimum was its content's (Events 231 px with its title bar:
a header, the two lens rows, the sample chooser, the search box and a list), and
docks stacked in one area add theirs. With the default layout that was 524 px, with
every dock shown and stacked 1388 px; on a laptop, or a window brought back on a
smaller screen than it was saved on, the bottom (the Player, the status bar) was cut
off unless maximised.

- ``SqueezeScroll``: the content of each tool dock sits in a frameless scroll area
  whose minimum height is two and a half text lines, so a dock goes down to its
  title bar plus about one row and scrolls its content below the content's own
  minimum. Above that it is invisible: the content's size hint and minimum width, no
  frame, no background, no tab stop of its own. A dock the user places (drags,
  splits off, tabs) comes up whole all the same where the window has the room
  (``unsqueezed_height``, ``MainWindow._unsqueeze_docks``): Qt would size it, or its
  neighbours, down to the squeezed minimum.
- ``fit_rect``: a window geometry larger than the screen's available area is shrunk
  onto it and moved so that the title bar is on the screen
  (``MainWindow.fit_to_screen``; again once the window manager has framed the
  window, ``SETTLE_POLL_MS``).
"""

from __future__ import annotations

from qtpy.QtCore import QEvent, QRect, QSize, Qt
from qtpy.QtWidgets import QDockWidget, QFrame, QScrollArea, QWidget

# A squeezed tool dock keeps this many text lines of its content: 42 px at the app's
# 12 px font, its header row (8 px margin and a 32 px row of buttons: Sources' Curate,
# Procedures' Add procedure…) and the vertical scroll bar's two arrows. With the title
# bar that is 69 px a dock; docks stacked in one column take about 76 px each with the
# separator between them (nine: 765 px of window, menu, tool and status bar included).
SQUEEZED_LINES = 2.5

# What settles a moment later is asked about again this often, this many times (two
# seconds of event loop): the window's frame (title bar, borders), known only once
# the window manager has framed it, on X11 after show() (until then
# MainWindow.fit_to_screen assumes a title bar; a window manager that draws no frame
# never gives one), and a dropped dock's place (MainWindow._unsqueeze_docks).
SETTLE_POLL_MS = 50
SETTLE_POLLS = 40
# Un-maximised, the window manager gives the window its normal size back after the
# state change (X11): every resize this long after it is fitted. Moves are not: a
# window dragged out of maximised (and off the screen edge, on purpose) is left be.
UNMAXIMISE_SETTLE_S = 1.0


class SqueezeScroll(QScrollArea):
    """A tool dock's content in a scroll area that only shows when the dock is
    squeezed below the content's minimum height.

    ``minimumSizeHint`` is the content's minimum width (the dock keeps its width
    rules) and at most ``SQUEEZED_LINES`` text lines of height; ``sizeHint`` is the
    content's own, so a dock area's first layout is the one it had without the scroll
    area. Squeezed, the vertical scroll bar shows; a dock also at its minimum width
    then needs the bar's width as well and shows a horizontal bar, nothing is cut
    off. ``widget()`` is the content."""

    def __init__(self, content: QWidget, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        # Tab moves between the content's controls as before (QScrollArea scrolls a
        # control that takes the focus into view), never onto the area itself
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        fill = content.autoFillBackground()
        self.setWidget(content)
        content.setAutoFillBackground(fill)       # setWidget turns it on: the dock's
        self.viewport().setAutoFillBackground(False)   # look stays as it was

    def squeezed_height(self) -> int:
        """The least height the content is shown in (scrolling below its minimum)."""
        return round(SQUEEZED_LINES * self.fontMetrics().lineSpacing())

    def sizeHint(self) -> QSize:  # noqa: N802
        content = self.widget()
        if content is None:
            return super().sizeHint()
        frame = 2 * self.frameWidth()
        return content.sizeHint() + QSize(frame, frame)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        content = self.widget()
        if content is None:
            return super().minimumSizeHint()
        m = content.minimumSizeHint().expandedTo(content.minimumSize())
        frame = 2 * self.frameWidth()
        return QSize(max(m.width(), 0) + frame,
                     max(min(m.height(), self.squeezed_height()), 0) + frame)

    def event(self, event: QEvent) -> bool:
        # The content's hints changed (its layout asked the viewport to lay it out
        # again): the hints above follow them, so the dock asks for them again. Qt's
        # scroll area only updates its scroll bars there.
        if event.type() == QEvent.Type.LayoutRequest:
            self.updateGeometry()
        return super().event(event)


def unsqueezed_height(dock: QDockWidget) -> int:
    """The least height of ``dock`` (title bar included) at which its content shows
    whole, without scrolling: the dock's minimum before it could be squeezed."""
    scroll = dock.widget()
    mine = dock.minimumSizeHint().height()
    if not isinstance(scroll, SqueezeScroll) or scroll.widget() is None:
        return mine
    content = scroll.widget()
    need = content.minimumSizeHint().expandedTo(content.minimumSize()).height()
    return mine - scroll.minimumSizeHint().height() + need + 2 * scroll.frameWidth()


def fit_rect(geometry: QRect, available: QRect, margins: tuple[int, int, int, int],
             minimum: QSize | None = None) -> QRect:
    """``geometry`` (a window's inside, with ``margins`` = left, top, right, bottom
    of window frame around it) shrunk so the framed window fits ``available`` and
    moved onto it; never below ``minimum``. A window that fits comes back unchanged.
    A window still too big after the shrink (its minimum is) keeps its top left
    corner, the title bar, on the screen."""
    left, top, right, bottom = margins
    w = min(geometry.width(), available.width() - left - right)
    h = min(geometry.height(), available.height() - top - bottom)
    if minimum is not None:
        w, h = max(w, minimum.width()), max(h, minimum.height())
    x = max(min(geometry.x(), available.x() + available.width() - right - w),
            available.x() + left)
    y = max(min(geometry.y(), available.y() + available.height() - bottom - h),
            available.y() + top)
    return QRect(x, y, w, h)
