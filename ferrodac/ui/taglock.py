"""The tag lock (user request #18, 2026-12-14): tags and recordings stay where they are.

A tag's line and a recording's span could be dragged in time on every chart and
waterfall, and lab users moved them by accident while panning. While the lock is
on (the default) none can be dragged or resized in any view: a drag that starts
on one moves the view instead, the line shows no hover highlight, and a drag that
starts on a tag line or on a recording's edge says so in the status bar
(:data:`REFUSED`). A drag on a recording's body pans without a word: inside a long
recording that is how the view is panned. Editing a tag (its dialog, the local
API) and adding tags work either way; the lock only governs the drag.

The lock is this machine's: one app setting (:data:`KEY`, through
``app_settings()``), not part of a project, a layout or a tag, never synced, and
the hub knows nothing of it, so a colleague's bench, on any version, can still
move tags. Tags that are fixed facts (photos, emitted events:
``core.tag.is_movable``) are never movable, locked or not.

There is one lock per app (:func:`tag_lock`): the charts read it as they draw a
tag and follow :attr:`TagLock.changed`; the View menu, the Events dock and the
charts' right-click menus toggle it; the main window shows :attr:`TagLock.refused`
in its status bar (in full screen, where that bar is hidden, over the panels),
and while tags are UNLOCKED keeps :class:`UnlockedChip` in the status bar, so an
unlock that outlives the edit it was made for stays in sight.
"""

from __future__ import annotations

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

from qtpy.QtCore import QCoreApplication, QObject, Qt
from qtpy.QtCore import Signal  # pyright: ignore[reportPrivateImportUsage] — qtpy re-export
from qtpy.QtWidgets import QToolButton, QWidget

from ..core.tag import is_movable
from ._common import app_settings

#: The app setting that remembers the lock on this machine (absent = locked).
KEY = "tags/locked"
#: The status-bar line for a drag the lock refused. It names the one switch every
#: view has, in full screen too (the Events dock and the View menu may be hidden).
REFUSED = "Tags are locked — unlock to move them (right-click ▸ Lock tags)"
#: How long that line stays, ms.
REFUSED_MS = 4000

#: The toggle's text and tooltip, the same in every place that offers it.
MENU_TEXT = "Lock tags"
TIP_LOCKED = ("Tags and recordings are locked in place: a drag on a chart moves the "
              "view, not a tag. Unlock to drag a tag, or a recording's edges, to a "
              "new time. Editing a tag (✎) and adding tags work either way. "
              "This setting is for this computer only.")
TIP_UNLOCKED = ("Tags and recordings can be dragged in time on the charts and "
                "waterfalls. Lock them so they are not moved by accident. "
                "This setting is for this computer only.")


#: The status-bar chip shown while tags are unlocked (:class:`UnlockedChip`).
CHIP_TEXT = "🔓 Tags unlocked"
CHIP_TIP = ("Tags and recordings can be dragged in time on the charts and waterfalls, "
            "and may be moved by accident. Click to lock them again. "
            "This setting is for this computer only.")


def lock_tip(locked: bool) -> str:
    """The toggle's tooltip for the lock's state."""
    return TIP_LOCKED if locked else TIP_UNLOCKED


class TagLock(QObject):
    """The lock's state, read from and written to the app settings."""

    changed = Signal(bool)          # the lock was switched (the new state)
    refused = Signal(str)           # a drag was refused while locked (the message)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._locked = bool(app_settings().value(KEY, True, type=bool))

    def locked(self) -> bool:
        return self._locked

    def set_locked(self, on: bool) -> None:
        """Lock (or unlock) every tag in every view, and remember it here."""
        on = bool(on)
        if on == self._locked:
            return
        self._locked = on
        app_settings().setValue(KEY, on)
        self.changed.emit(on)

    def can_drag(self, m) -> bool:
        """Whether tag ``m`` may be dragged now: a movable tag, unlocked."""
        return not self._locked and is_movable(m)

    def holds(self, m) -> bool:
        """Whether the lock is what keeps tag ``m`` still (a movable tag, locked)."""
        return self._locked and is_movable(m)

    def refuse(self) -> None:
        """A drag on a tag the lock holds: say so (the status bar)."""
        self.refused.emit(REFUSED)


_LOCK: TagLock | None = None


def tag_lock() -> TagLock:
    """The app's one tag lock (made on first use, owned by the application)."""
    global _LOCK
    if _LOCK is None:
        _LOCK = TagLock(QCoreApplication.instance())
    return _LOCK


def note_refused_drag(ev) -> None:
    """``ev`` (a pyqtgraph MouseDragEvent) starts a left-button drag on an item
    the lock holds: say so once, at the start. The caller leaves the event
    unaccepted, so the drag goes on to the view (it pans)."""
    if ev.isStart() and ev.button() == Qt.MouseButton.LeftButton:
        tag_lock().refuse()


class UnlockedChip(QToolButton):
    """The status bar's "🔓 Tags unlocked" chip: shown only while the tag lock is
    OFF, so an unlock (kept across restarts) never goes unnoticed; a click locks
    the tags again. Amber, like the Events dock's button in the same state."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setText(CHIP_TEXT)
        self.setToolTip(CHIP_TIP)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(
            "QToolButton { color:#ffa94d; font-size:11px; font-weight:bold;"
            " border:none; padding:0 6px; background:transparent; }"
            " QToolButton:hover { color:#ffc078; }")
        lock = tag_lock()
        self.clicked.connect(lambda _=False: tag_lock().set_locked(True))
        lock.changed.connect(self._show)
        self._show(lock.locked())

    def _show(self, locked: bool) -> None:
        self.setVisible(not locked)
