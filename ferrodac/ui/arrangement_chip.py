"""The arrangement chip, its texts and the Save arrangement as new layout dialog
(DESIGN §8.5.6, §8.5.10; PR 14c).

The chip sits in the status bar beside the sync and tag-lock chips; the actions are
also buttons on the main toolbar, right of Edit layout (``TB_*``, ``LIT_STYLE``). It is hidden
while the dashboard shows the open layout's shared arrangement as this machine knows
it, and has three states: this bench's arrangement differs from the shared one; it
differs and a newer shared one arrived while the layout is open; or it does not
differ and a newer shared one arrived. A click opens the menu of the three actions
(ferrodac.ui.arrangement_actions). Every text that says whom an action reaches is
here, so the menus, the status bar and the local API say the same.
"""

from __future__ import annotations

from typing import Callable

from qtpy.QtCore import Qt
from qtpy.QtWidgets import (QDialog, QDialogButtonBox, QLabel, QLineEdit, QToolButton,
                            QVBoxLayout, QWidget)

from ..core.arrangement import stamp_parts

#: the chip's states ("" = hidden: the shared arrangement is on screen)
SAME, CHANGED, CHANGED_NEWER, UPDATED = "", "changed", "changed, newer shared", "updated"
CHIP_TEXT = {CHANGED: "Arrangement changed here",
             CHANGED_NEWER: "Arrangement changed here · newer shared one",
             UPDATED: "Shared arrangement updated"}
#: the chip's colour: information, not a warning (the sync and tag-lock chips are
#: amber); the full-screen pill uses it too
CHIP_COLOR, CHIP_HOVER = "#4dabf7", "#74c0fc"
#: the full-screen pill after the gesture that made the arrangement differ
PILL_TEXT = "Arrangement changed here (this bench only)"
PILL_MS = 4000

# -- whom each action reaches (DESIGN §8.5.10) --------------------------------------
SHARE_REACH = ("Colleagues on ferroDAC 1.4.3 or newer see it the next time they "
               "open “{name}”.")
SAVE_AS_REACH = ("Adds a layout everyone can open. Nobody's dashboard changes; this "
                 "window switches to the new layout.")
THIS_BENCH = "This bench only."
# …and the local API's descriptions (the same reach, for an assistant driving it)
API_SHARE_REACH = ("Reaches every bench of the project on ferroDAC 1.4.3 or newer at "
                   "its next open of the layout.")
API_SAVE_AS_REACH = ("Adds a layout every bench sees; nobody's dashboard changes; this "
                     "window switches to it.")
API_RESET_REACH = "This bench only."


def q(name: str) -> str:
    return f"“{name}”"


def who_when(info: "dict | None", *, year: bool = False) -> tuple[str, str]:
    """(who, " on 16 Dec") of a shared arrangement; the date part is "" when the
    stamp is unknown or ahead of this clock."""
    info = info or {}
    who, date = stamp_parts(info.get("shared_by"), info.get("shared_at"), year=year)
    return who, (f" on {date}" if date else "")


def chip_tip(state: str, name: str, newer: "dict | None") -> str:
    """The chip's tooltip in ``state`` for the layout ``name``."""
    who, when = who_when(newer)
    if state == CHANGED:
        return (f"This bench's panel arrangement of {q(name)} differs from the shared "
                "one. Only this bench sees it.\nClick to share it, save it as a new "
                "layout, or reset it.")
    if state == CHANGED_NEWER:
        return (f"This bench's panel arrangement of {q(name)} differs from the shared "
                f"one. Only this bench sees it.\n{who} shared a newer arrangement of "
                f"{q(name)}{when}. It replaces yours the next time you open {q(name)}; "
                "yours is then kept one click away (View ▸ Arrangement ▸ Back to my "
                "arrangement).\nClick to share yours, save it as a new layout, or "
                "reset it.")
    if state == UPDATED:
        return (f"{who} shared a new arrangement of {q(name)}{when}. It shows the next "
                f"time you open {q(name)}.\nClick to show it now.")
    return ""


def arrival_text(name: str, info: "dict | None") -> str:
    who, _when = who_when(info)
    return (f"{who} shared a new arrangement of {q(name)}. It shows the next time you "
            "open it.")


def first_change_text() -> str:
    return ("Arrangement changed on this bench only. Share arrangement shows it to "
            "colleagues on ferroDAC 1.4.3 or newer at their next open.")


def shared_text(name: str) -> str:
    return (f"Arrangement of {q(name)} shared. Colleagues on ferroDAC 1.4.3 or newer "
            "see it the next time they open it.")


def reset_text() -> str:
    return ("Arrangement reset to the shared one (this bench only). Undo reset on the "
            "toolbar brings yours back.")


def shown_now_text(name: str, info: "dict | None") -> str:
    who, when = who_when(info)
    return (f"Showing the arrangement of {q(name)} that {who} shared{when} (this bench "
            "only).")


def back_text(name: str, why: str) -> str:
    if why == "reset":
        return f"Reset undone: your arrangement of {q(name)} is back (this bench only)."
    return f"Your arrangement of {q(name)} is back (this bench only)."


def saved_as_text(new: str, old: str) -> str:
    return f"Now working in {q(new)}. {q(old)} is unchanged for everyone."


def newer_question(name: str, newer: "dict | None") -> str:
    who, when = who_when(newer)
    return (f"{who} shared a newer arrangement of {q(name)}{when}. Replace it for "
            "everyone with yours?")


def unreadable_question(name: str) -> str:
    return (f"{q(name)} has an arrangement this version cannot read. Replace it for "
            "everyone?")


# -- why an entry does not apply (its tooltip, and the refusal's text) -------------
def no_layout_text() -> str:
    return ("No layout of this project is open: open one (File ▸ Open Layout, or the "
            "Workspace navigator) to share, save or reset its arrangement.")


def solo_text(name: str) -> str:
    return (f"{q(name)} belongs to a project only this computer uses (no hub, no git "
            "remote): its arrangement is saved straight into the layout, so there is "
            "no shared arrangement to share or reset to.")


def solo_save_as_text(name: str) -> str:
    return (f"{q(name)} belongs to a project only this computer uses: it saves its "
            "arrangement itself, so it already holds the one on screen. File ▸ Add "
            "Layout… keeps a copy under another name.")


def moved_text(done: str) -> str:
    return f"Another layout was opened meanwhile: nothing was {done}."


def opening_text() -> str:
    return "The dashboard is still being opened: try again in a moment."


def sync_running_text() -> str:
    return ("The project sync is running: nothing was changed. Try again once it has "
            "finished.")


def not_loaded_text(name: str) -> str:
    return (f"The dashboard on screen is not the one in {q(name)} (its shared version "
            "could not be shown here when the project was opened), so its arrangement "
            "is not shared. Open the layout again first.")


def unreadable_file_text(name: str, why: str) -> str:
    return f"{q(name)} could not be read ({why}): nothing was shared. Try again shortly."


def nothing_to_share_text(name: str) -> str:
    return (f"This bench shows the shared arrangement of {q(name)}: there is nothing of "
            "yours to share.")


def waiting_share_text(name: str, newer: "dict | None") -> str:
    who, when = who_when(newer)
    return (f"{who} shared a newer arrangement of {q(name)}{when}, and this bench has "
            "not changed it: there is nothing of yours to share. Show the shared "
            "arrangement now to see theirs.")


def first_share_tip(name: str) -> str:
    return (f"Store this arrangement of {q(name)} for everyone. It has none saved for "
            "every screen size yet. " + SHARE_REACH.format(name=name))


def already_shared_text(name: str) -> str:
    return f"This bench already shows the shared arrangement of {q(name)}."


def reset_tip(name: str) -> str:
    return (f"Puts this bench back on the shared arrangement of {q(name)}, the newest "
            "one in the layout. " + THIS_BENCH + " Undo reset brings yours back.")


def show_now_tip(name: str, newer: "dict | None") -> str:
    who, when = who_when(newer)
    return (f"Shows the arrangement {who} shared{when} now, instead of at the next open "
            f"of {q(name)}. " + THIS_BENCH)


def nothing_back_text(name: str) -> str:
    return (f"There is no earlier arrangement of {q(name)} on this bench to bring back. "
            "One is kept when you reset, or when a colleague's Share replaces yours at "
            "an open, until you next change the arrangement.")


_WHY = {"replaced": "a colleague's Share replaced it when the layout was opened",
        "older version": "an older ferroDAC on this computer had rearranged the layout",
        "file changed": "the layout file's own arrangement was shown when it was opened"}


def back_tip(name: str, why: str) -> str:
    if why == "reset":
        return (f"Brings back the arrangement of {q(name)} this bench had before the "
                "reset. " + THIS_BENCH)
    return (f"Brings back this bench's own arrangement of {q(name)} ("
            + _WHY.get(why, "it was replaced") + "). " + THIS_BENCH)


def exists_text(name: str, typed: "str | None" = None) -> str:
    """``name``: the layout that exists; ``typed``: the name asked for, when it
    differs from it only in upper and lower case (one file on Windows)."""
    case = (f" ({q(typed)} would be the same file on Windows)"
            if typed and typed != name else "")
    return (f"A layout named {q(name)} already exists{case}. Save arrangement as new "
            "layout never replaces a layout: choose another name.")



# -- the toolbar's buttons (user request 2026-12-17: the actions in sight) ----------
#: the buttons' short texts; their tooltips are the menus' (whom each reaches, or why
#: it does not apply)
TB_SHARE, TB_SAVE_AS, TB_RESET = "Share arrangement", "Save as new layout…", "Reset"
TB_SHOW, TB_UNDO, TB_BACK = "Show shared now", "Undo reset", "Back to mine"
#: the button for what the chip's state asks (Share while this bench's arrangement
#: differs, Show shared now when a newer one arrived) is lit in the chip's colour
LIT_STYLE = (f"QToolButton{{color:#0b0f16;background:{CHIP_COLOR};border-radius:3px;"
             "padding:2px 8px;font-weight:700;}"
             f"QToolButton:hover{{background:{CHIP_HOVER};}}")


def unchanged_save_as_text(name: str) -> str:
    """The toolbar's Save as new layout while the shared arrangement is on screen."""
    return (already_shared_text(name) + " To keep a copy of the layout as it is: "
            "View ▸ Arrangement ▸ Save arrangement as new layout…")

# -- the chip ------------------------------------------------------------------------
class ArrangementChip(QToolButton):
    """The status bar's arrangement chip: hidden while the shared arrangement is on
    screen; otherwise one of the three states, and a click opens its menu (the
    caller sets it with ``setMenu``)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ArrangementChip")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.setStyleSheet(
            f"QToolButton {{ color:{CHIP_COLOR}; font-size:11px; font-weight:bold;"
            " border:none; padding:0 6px; background:transparent; }"
            f" QToolButton:hover {{ color:{CHIP_HOVER}; }}"
            " QToolButton::menu-indicator { image:none; width:0px; }")
        self.state = SAME
        self.hide()

    def show_state(self, state: str, name: str, newer: "dict | None") -> None:
        self.state = state
        if state not in CHIP_TEXT:
            self.hide()
            return
        self.setText(CHIP_TEXT[state])
        self.setToolTip(chip_tip(state, name, newer))
        self.show()


# -- Save arrangement as new layout ---------------------------------------------------
class SaveArrangementDialog(QDialog):
    """Asks for the new layout's name (DESIGN §8.5.6, Q-A2). The default is
    "<layout>_<bench>", made unique; a name that exists is refused (Save stays
    disabled and an amber line says why): this action never replaces a layout.
    ``taken(name)`` names the layout a name would be stored as, ignoring upper and
    lower case (one file on Windows), or None. The text below the name says what the
    new layout starts as and that this window switches to it, under the name it is
    saved as (``stored``: a layout's name is its file's stem)."""

    def __init__(self, layout_name: str, default: str,
                 taken: "Callable[[str], str | None]", *,
                 stored: "Callable[[str], str] | None" = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Save arrangement as new layout")
        self._old = layout_name
        self._taken = taken
        self._stored = stored or (lambda n: n)
        box = QVBoxLayout(self)
        box.addWidget(QLabel("Name of the new layout:"))
        self.edit = QLineEdit(default)
        self.edit.setToolTip("The new layout's name. A name that already exists is "
                             "refused: this never replaces a layout.")
        self.edit.selectAll()
        box.addWidget(self.edit)
        self.info = QLabel()
        self.info.setWordWrap(True)
        self.info.setStyleSheet("color:#c7d0db; padding-top:6px;")
        box.addWidget(self.info)
        self.warn = QLabel()
        self.warn.setWordWrap(True)
        self.warn.setStyleSheet("color:#ffa94d;")
        box.addWidget(self.warn)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                                        | QDialogButtonBox.StandardButton.Cancel)
        save = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        if save is not None:
            save.setToolTip(SAVE_AS_REACH)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        box.addWidget(self.buttons)
        self.setMinimumWidth(460)
        self.edit.textChanged.connect(self._update)
        self._update()

    def name(self) -> str:
        return self.edit.text().strip()

    def _update(self, *_a) -> None:
        name, old = self.name(), self._old
        shown = self._stored(name) if name else "…"   # (a layout's name is its file's)
        renamed = (f"Saved as {q(shown)}: a layout's name is its file's name, so "
                   "characters other than letters, digits, “.” and “-” become “_”.\n"
                   if name and shown != name else "")
        text = (f"{q(shown)} starts as a copy of {q(old)} with this arrangement. "
                "Everyone can open it; nobody's dashboard changes. This window "
                f"switches to {q(shown)}: panels and settings you change from now on "
                f"go into it, not into {q(old)}.")
        self.info.setText(renamed + text)
        have = self._taken(name) if name else None
        self.warn.setText(exists_text(have, shown) if have else "")
        self.warn.setVisible(bool(have))
        save = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        if save is not None:
            save.setEnabled(bool(name) and not have)
