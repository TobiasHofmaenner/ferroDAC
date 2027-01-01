"""Local and shared: the chip and the three actions on the panel arrangement
(DESIGN §8.5.6, §8.5.10; PR 14c).

``ArrangementActions`` belongs to the MainWindow. It decides the chip's state for the
open layout, offers the actions in the chip's menu, View ▸ Arrangement, the
Workspace navigator's context menu and as buttons on the main toolbar (right of Edit
layout, ``add_to_toolbar``), and carries them out for the menus, the buttons and the
local API alike:

- **Share arrangement** publishes this bench's arrangement of the open layout as
  its shared one, through its own writer (core.arrangement.share_write): the file
  differs only in ``arrangement``, ``dock.workspace`` and the group blobs, so no
  content comparison of any bench sees it, and the dashboard's content note
  (``_layout_on_disk``, ``_layout_baseline``, ``_layout_wrote``) keeps its values.
  It asks first when the file holds a newer shared arrangement, or one this
  version cannot read; in a hub project it runs once more when the next record of
  the layout within ten minutes lacks it (the hub drops a same-version publish
  without telling the client).
- **Save arrangement as new layout** (Q-A2) writes a new layout with the live
  content and this arrangement, and binds this window to it; the original is not
  touched. Its default name is "<layout>_<bench>": a layout's name is its file's
  stem, where "(" and " " would become "_". A name that differs from an existing
  layout's only in upper and lower case is refused too (one file on Windows). In a
  project only this computer uses the layout already saves its arrangement itself,
  so the action is not offered there.
- A dialog runs an event loop in which a record can open another project or
  layout: an action that goes on after its question, its name dialog or a running
  sync goes on only while the same layout of the same project is open.
- **Reset to the shared arrangement** (or, when nothing of this bench's is on
  screen, **Show the shared arrangement now**) applies the newest shared one the
  file holds, keeping this bench's as ``before``; **Undo reset** / **Back to my
  arrangement** bring ``before`` back. Both touch only this machine's store and
  working session.

Nothing here changes what the hub imports: the module is the app's own.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Callable

from qtpy.QtCore import QObject, QTimer
from qtpy.QtWidgets import QMenu, QMessageBox, QPushButton, QToolBar

from ..core import arrangement as A
from ..core.errors import report
from ..core.layoutbase import bench_label
from ..core.projects import json_bytes, layout_lock, put_layout
from . import arrangement_chip as T
from ._common import app_settings
from .arrangement_chip import (CHANGED, CHANGED_NEWER, PILL_MS, PILL_TEXT, SAME, UPDATED,
                               ArrangementChip, SaveArrangementDialog)

log = logging.getLogger("ferrodac")

#: the Share's one retry watches the records of the layout for this long
RETRY_S = 600.0
#: QSettings: the one-time status line at the first change was said on this machine
FIRST_SAID = "arrangement/first_change_said"


def stored_name(p, name: str) -> str:
    """The name a layout called ``name`` gets in project ``p``: its file's stem
    (characters other than letters, digits, "." and "-" become "_")."""
    return os.path.splitext(os.path.basename(p.layout_path(name)))[0]


def existing_layout(p, name: str) -> "str | None":
    """The layout of project ``p`` that a layout called ``name`` would be stored
    as, ignoring upper and lower case, or None. Windows (the lab PCs) keeps
    "Main_durga" and "main_durga" in one file, so a second layout of that name would
    overwrite the first there when the project reaches it."""
    want = stored_name(p, name)
    for have in p.layouts():
        if have.casefold() == want.casefold():
            return have
    return want if os.path.exists(p.layout_path(want)) else None


def unique_name(p, base: str) -> str:
    """``base`` as stored, or "<base>_2", "<base>_3" …: the first name no layout of
    project ``p`` has, ignoring upper and lower case."""
    base = stored_name(p, base)
    name, n = base, 1
    while existing_layout(p, name) is not None:
        n += 1
        name = f"{base}_{n}"
    return name


class Refused(Exception):
    """An arrangement action that does not apply now; its text says why (the
    status bar, the menu entry's tooltip, the local API's error)."""


class ArrangementActions(QObject):
    """The chip, the menus and the three actions for the MainWindow ``win`` (see
    the module docstring)."""

    def __init__(self, win, parent=None) -> None:
        super().__init__(parent if parent is not None else win)
        self._w = win
        self.chip = ArrangementChip(win)
        self.chip_menu = QMenu(self.chip)
        self.chip_menu.setToolTipsVisible(True)
        self.chip_menu.aboutToShow.connect(lambda: self.populate(self.chip_menu, chip=True))
        self.chip.setMenu(self.chip_menu)
        self.state = SAME
        self._seen: "dict | None" = None        # the intent at the last look (gestures)
        self._pending = False
        self._announced: set = set()            # arrivals already said in the status bar
        self._retry: "dict | None" = None       # the Share's one retry, while armed
        #: answers a Share's question: (text, theirs: bool) -> "theirs" | "replace" |
        #: "cancel" (a QMessageBox; tests replace it)
        self.ask: Callable[[str, bool], str] = self._ask_box
        #: asks the name of a new layout: (layout, default) -> name | None
        self.ask_name: Callable[[str, str], "str | None"] = self._ask_name_dialog
        self._tb: "QToolBar | None" = None      # the main toolbar (add_to_toolbar)

    # -- what is open --------------------------------------------------------------
    def _context(self, *, act: bool = False):
        """(project, layout stem, layout path, store) of the open layout of the
        active project's layouts/ folder. Raises Refused when there is none, and
        (``act``: an action) while an open is still arranging the dashboard."""
        w = self._w
        mgr = getattr(w, "_project_mgr", None)
        p = mgr.active if mgr is not None else None
        path = w._active_layout_path
        stem = w._active_layout_stem() if p is not None else None
        store = w._arrangement_store() if stem is not None else None
        if p is None or not path or stem is None or store is None:
            raise Refused(T.no_layout_text())
        if act and not w._arranger.ready:
            raise Refused(T.opening_text())
        return p, stem, path, store

    def _at(self, p, path: str) -> tuple:
        """Where an action started: (project id, layout file)."""
        return (p.id, self._w._norm_dir(path))

    def _here(self, at: "tuple | None", done: str):
        """The open layout's context for an action, as ``_context(act=True)``.
        ``at`` (``_at``) is where the action started when it goes on after its
        question, its name dialog or a running sync: a dialog runs an event loop in
        which a hub record can open another project or layout, so then the same
        layout of the same project must still be open, else it is refused and
        nothing is ``done``."""
        try:
            ctx = self._context()
        except Refused:
            if at is None:
                raise
            raise Refused(T.moved_text(done)) from None
        if at is not None and self._at(ctx[0], ctx[2]) != at:
            raise Refused(T.moved_text(done))
        if not self._w._arranger.ready:
            raise Refused(T.opening_text())
        return ctx

    def status(self) -> dict:
        """The open layout's arrangement on this bench: ``state`` (the chip's),
        ``layout``, ``colleagues``, ``differs`` (the arrangement on screen differs
        from the shared one as this machine knows it, by §8.5.6's diff), ``shared``
        (that shared arrangement's info), ``newer`` (a later shared arrangement the
        file holds, which shows at the next open) and ``before`` (why an
        arrangement is kept to bring back, or None). Never raises."""
        out: dict[str, Any] = {"state": SAME, "layout": None, "colleagues": False,
                               "differs": False, "shared": None, "newer": None,
                               "before": None, "shown": None}
        w = self._w
        try:
            p, stem, path, store = self._context()
        except Refused:
            return out
        try:
            out["layout"] = stem
            colleagues = A.has_colleagues(p)
            out["colleagues"] = colleagues
            before = store.before(stem)
            out["before"] = before["why"] if before else None
            info = store.shared_info(stem)
            out["shared"] = info
            if not w._arranger.ready:
                return out
            rows = w._arranger.panel_rows()
            shown = w._arranger.tree()
            out["shown"] = shown
            if not colleagues or info is None:
                return out
            differs = bool(A.diff(A.fit(info["tree"], rows), shown))
            newer = A.newer_key(w._read_session_data(path), store.record(stem))
            out["differs"], out["newer"] = differs, newer
            out["state"] = (CHANGED_NEWER if differs and newer else CHANGED if differs
                            else UPDATED if newer else SAME)
        except Exception:                          # noqa: BLE001 — reported; no chip
            report(log, "arrangement state", key=str(out.get("layout")))
        return out

    # -- the chip --------------------------------------------------------------------
    def refresh_soon(self) -> None:
        """Refresh the chip on the next event-loop turn (one refresh for a burst)."""
        if not self._pending:
            self._pending = True
            QTimer.singleShot(0, self, self.refresh)

    def refresh(self) -> dict:
        """Show the open layout's state in the chip. Returns the status."""
        self._pending = False
        st = self.status()
        self.state = st["state"]
        if st["shown"] is not None:
            self._seen = st["shown"]
        try:
            self.chip.show_state(st["state"], st["layout"] or "", st["newer"])
            self._sync_toolbar(st)
        except RuntimeError:                       # silent-ok: the window is closing
            pass
        return st

    def on_gesture(self) -> None:
        """A gesture changed the intent (Arranger.changed). A real change of the
        arrangement (not a tab switch: §8.5.6's diff) drops the arrangement kept to
        bring back (``before``: until the next gesture, §8.5.4). The first gesture
        that lights the chip says once, on this machine, what it means; in full
        screen a pill says so for 4 s each time, and the one-time line waits for the
        status bar (``on_fullscreen_left``)."""
        w = self._w
        was = self.state
        seen = self._seen
        p = None
        try:
            p, stem, _path, store = self._context()
            now = w._arranger.tree()
            if seen is not None and A.diff(A.fit(seen, w._arranger.panel_rows()), now):
                store.drop_before(stem)            # saved with the gesture's save
        except Refused:
            p = None
        except Exception:                          # noqa: BLE001 — reported; secondary
            report(log, "arrangement gesture")
        st = self.refresh()
        if p is None or was in (CHANGED, CHANGED_NEWER) \
                or st["state"] not in (CHANGED, CHANGED_NEWER):
            return
        if getattr(w, "_fullscreen", None) is not None:
            w._show_fs_note(PILL_TEXT, PILL_MS, color=T.CHIP_COLOR)
            return
        self._say_first_once()

    def on_fullscreen_left(self) -> None:
        """Full screen ended: the status bar is back, so a lit chip's one-time line
        that full screen hid is said now."""
        if self.state in (CHANGED, CHANGED_NEWER):
            self._say_first_once()

    def _say_first_once(self) -> None:
        """The one-time status line at the first change (once per machine)."""
        settings = app_settings()
        if str(settings.value(FIRST_SAID, "")) != "1":
            settings.setValue(FIRST_SAID, "1")
            self._w.statusBar().showMessage(T.first_change_text(), 15000)

    def on_arrival(self, pid: str) -> None:
        """A hub record or a git sync changed project ``pid``'s files: the Share's
        retry looks at its layout, and a newer shared arrangement of the open layout
        is said once in the status bar (it is shown at the next open, never now:
        decision 4)."""
        if pid:
            self._check_retry(pid)
        st = self.refresh()
        newer, stem = st["newer"], st["layout"]
        w = self._w
        p = w._project_mgr.active if getattr(w, "_project_mgr", None) else None
        if newer is None or stem is None or p is None or (pid and pid != p.id):
            return
        said = (p.id, stem, newer.get("shared_by"), newer.get("shared_at"))
        if said not in self._announced:
            self._announced.add(said)
            w.statusBar().showMessage(T.arrival_text(stem, newer), 15000)

    # -- the menus -------------------------------------------------------------------
    def entries(self, *, chip: bool = False, st: "dict | None" = None) -> list:
        """[(text, tooltip, enabled, action)] for View ▸ Arrangement, the navigator
        and the toolbar (``chip``: the chip's menu, which offers only what its state
        means; ``st``: the ``status()`` already taken). A disabled entry's tooltip
        says why it does not apply."""
        st = st if st is not None else self.status()
        state, stem, colleagues = st["state"], st["layout"], st["colleagues"]
        if stem is None:
            why = T.no_layout_text()
            return [("Share arrangement", why, False, None),
                    ("Save arrangement as new layout…", why, False, None),
                    ("Reset to the shared arrangement", why, False, None),
                    ("Back to my arrangement", why, False, None)]
        w = self._w
        p = w._project_mgr.active
        shared = st["shared"] or {}
        # Share
        if not colleagues:
            share = ("Share arrangement", T.solo_text(stem), False, None)
        elif getattr(p, "is_hub", False) and not w._loaded_from(w._active_layout_path):
            share = ("Share arrangement", T.not_loaded_text(stem), False, None)
        elif state == UPDATED:
            share = ("Share arrangement", T.waiting_share_text(stem, st["newer"]), False,
                     None)
        elif state == SAME and shared.get("from") == "key":
            share = ("Share arrangement", T.nothing_to_share_text(stem), False, None)
        elif state == SAME:
            share = ("Share arrangement", T.first_share_tip(stem), True, self._menu_share)
        else:
            share = ("Share arrangement", T.SHARE_REACH.format(name=stem), True,
                     self._menu_share)
        save = (("Save arrangement as new layout…", T.SAVE_AS_REACH, True,
                 self._menu_save_as) if colleagues else
                ("Save arrangement as new layout…", T.solo_save_as_text(stem), False,
                 None))
        if not colleagues:
            reset = ("Reset to the shared arrangement", T.solo_text(stem), False, None)
        elif state == UPDATED:
            reset = ("Show the shared arrangement now", T.show_now_tip(stem, st["newer"]),
                     True, self._menu_reset)
        elif state in (CHANGED, CHANGED_NEWER):
            reset = ("Reset to the shared arrangement", T.reset_tip(stem), True,
                     self._menu_reset)
        else:
            reset = ("Reset to the shared arrangement", T.already_shared_text(stem),
                     False, None)
        why = st["before"]
        if why is None:
            back = ("Back to my arrangement", T.nothing_back_text(stem), False, None)
        else:
            back = ("Undo reset" if why == "reset" else "Back to my arrangement",
                    T.back_tip(stem, why), True, self._menu_back)
        if chip:
            return [reset] if state == UPDATED else [share, save, reset]
        return [share, save, reset, back]

    def populate(self, menu: QMenu, *, chip: bool = False) -> None:
        """Fill ``menu`` with the entries (its aboutToShow; the navigator's
        submenu)."""
        menu.clear()
        menu.setToolTipsVisible(True)
        for text, tip, enabled, action in self.entries(chip=chip):
            act = menu.addAction(text)
            act.setToolTip(tip)
            act.setStatusTip(tip)
            act.setEnabled(bool(enabled))
            if enabled and action is not None:
                act.triggered.connect(lambda _=False, fn=action: fn())

    # -- the toolbar (user request 2026-12-17: the actions in sight) ---------------
    def add_to_toolbar(self, tb: QToolBar) -> None:
        """The actions as buttons on ``tb`` (the main toolbar, right of Edit layout):
        Share arrangement, Save as new layout… and Reset, which is Show shared now
        when a newer shared arrangement arrived and Undo reset after a reset. Each is
        enabled only when it applies, with the menus' tooltip (a disabled one says
        why), and Save as new layout only while this bench's arrangement differs; the
        one the chip's state asks for is lit in its colour. Hidden where nothing is
        shared: no layout open, or a project only this computer uses (Q-A6)."""
        self._tb = tb
        self._tb_reset_fn: Callable[[], None] = self._menu_reset
        self.tb_share = tb.addAction(T.TB_SHARE)
        self.tb_save_as = tb.addAction(T.TB_SAVE_AS)
        self.tb_reset = tb.addAction(T.TB_RESET)
        self.tb_share.triggered.connect(lambda _=False: self._menu_share())
        self.tb_save_as.triggered.connect(lambda _=False: self._menu_save_as())
        self.tb_reset.triggered.connect(lambda _=False: self._tb_reset_fn())
        self._sync_toolbar(self.status())

    def _sync_toolbar(self, st: dict) -> None:
        """Put the toolbar's buttons in step with the status ``st`` (``refresh``)."""
        if self._tb is None:
            return
        stem, state = st["layout"], st["state"]
        shown = stem is not None and bool(st["colleagues"])
        for act in (self.tb_share, self.tb_save_as, self.tb_reset):
            act.setVisible(shown)
        if stem is None or not shown:
            return
        share, save, reset, back = self.entries(st=st)
        changed = state in (CHANGED, CHANGED_NEWER)
        self._tb_set(self.tb_share, T.TB_SHARE, share, lit=changed)
        if not changed and save[2]:
            save = (save[0], T.unchanged_save_as_text(stem), False, None)
        self._tb_set(self.tb_save_as, T.TB_SAVE_AS, save)
        if back[2] and not reset[2]:
            self._tb_set(self.tb_reset, T.TB_UNDO if st["before"] == "reset"
                         else T.TB_BACK, back)
            self._tb_reset_fn = self._menu_back
        else:
            self._tb_set(self.tb_reset, T.TB_SHOW if state == UPDATED else T.TB_RESET,
                         reset, lit=state == UPDATED)
            self._tb_reset_fn = self._menu_reset

    def _tb_set(self, act, text: str, entry: tuple, *, lit: bool = False) -> None:
        """One toolbar button from its menu ``entry`` (text, tooltip, enabled, _)."""
        _text, tip, enabled, _fn = entry
        act.setText(text)
        act.setToolTip(tip)
        act.setStatusTip(tip)
        act.setEnabled(bool(enabled))
        btn = self._tb.widgetForAction(act) if self._tb is not None else None
        if btn is not None:
            btn.setStyleSheet(T.LIT_STYLE if lit and enabled else "")

    def _say(self, text: str, ms: int = 10000) -> None:
        if text:
            self._w.statusBar().showMessage(text, ms)

    def _menu(self, fn: Callable[[], str]) -> None:
        """Run a menu action: its result, or why it was refused, in the status
        bar. Never raises (a failure is reported and said)."""
        try:
            self._say(fn())
        except Refused as exc:
            self._say(str(exc), 12000)
        except Exception:                          # noqa: BLE001 — reported + shown
            report(log, "arrangement action")
            self._say("The arrangement action failed — see the log.", 12000)

    def _publish(self, p) -> bool:
        """Publish project ``p``'s record (a hub project). False when it raised
        (reported): the layout file holds the change, and the next publish of the
        layout carries it."""
        try:
            self._w._republish_if_hub(p)
        except Exception:                          # noqa: BLE001 — reported; said
            report(log, "arrangement publish", key=getattr(p, "id", ""))
            return False
        return True

    def _menu_share(self) -> None:
        self._menu(self.share)

    def _menu_save_as(self) -> None:
        self._menu(self.save_as)

    def _menu_reset(self) -> None:
        self._menu(self.reset)

    def _menu_back(self) -> None:
        self._menu(self.restore_before)

    # -- the questions -----------------------------------------------------------------
    def question_box(self, text: str, theirs: bool):
        """The Share's question: ``(box, show theirs | None, replace)``."""
        box = QMessageBox(self._w)
        box.setWindowTitle("Share arrangement")
        box.setIcon(QMessageBox.Icon.Question)
        box.setText(text)
        show: "QPushButton | None" = None
        if theirs:
            show = box.addButton("Show theirs", QMessageBox.ButtonRole.ActionRole)
            show.setToolTip("Puts this bench on their arrangement now (Reset to the "
                            "shared arrangement). " + T.THIS_BENCH)
        # [Show theirs] [Replace] [Cancel]: both as actions, so they keep this order
        replace = box.addButton("Replace", QMessageBox.ButtonRole.ActionRole)
        replace.setToolTip(T.SHARE_REACH.format(name=self._w._active_layout_stem() or ""))
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        cancel.setToolTip("Nothing is shared.")
        box.setDefaultButton(cancel)
        return box, show, replace

    def _ask_box(self, text: str, theirs: bool) -> str:
        box, show, replace = self.question_box(text, theirs)
        box.exec()
        hit = box.clickedButton()
        box.deleteLater()
        if show is not None and hit is show:
            return "theirs"
        if hit is replace:
            return "replace"
        return "cancel"

    def _ask_name_dialog(self, stem: str, default: str) -> "str | None":
        p = self._w._project_mgr.active

        def taken(name: str) -> "str | None":
            return existing_layout(p, name) if p is not None else None

        def stored(name: str) -> str:
            return stored_name(p, name) if p is not None else name
        dlg = SaveArrangementDialog(stem, default, taken, stored=stored, parent=self._w)
        ok = dlg.exec() == SaveArrangementDialog.DialogCode.Accepted
        name = dlg.name()
        dlg.deleteLater()
        return name if ok else None

    # -- Share arrangement ---------------------------------------------------------------
    def _read_file(self, path: str, stem: str) -> dict:
        """The bound layout file, read for a Share. Raises Refused when it is
        missing, cannot be read (a lock) or is not a layout file."""
        try:
            with open(path, "rb") as fh:
                data = json.loads(fh.read().decode("utf-8"))
        except FileNotFoundError as exc:
            raise Refused(T.unreadable_file_text(stem, "it is no longer in the "
                                                 "project")) from exc
        except OSError as exc:
            report(log, "layout read for a Share", key=path)
            raise Refused(T.unreadable_file_text(stem, str(exc))) from exc
        except (ValueError, UnicodeDecodeError) as exc:
            raise Refused(T.unreadable_file_text(stem, "it is not a layout file")) from exc
        if not isinstance(data, dict):
            raise Refused(T.unreadable_file_text(stem, "it is not a layout file"))
        return data

    def share(self, *, replace: "bool | None" = None, ask: bool = True) -> str:
        """Share arrangement (DESIGN §8.5.6): this bench's arrangement of the open
        layout becomes its shared one. Refused (Refused, with the reason) as the menu
        entry is disabled: no layout of a project with colleagues open, a dashboard
        that did not load the bound file (a hub project's error paths,
        ``_loaded_from``), nothing of this bench's on screen (the shared arrangement
        from a Share, or a newer one waiting); and when the file cannot be read.
        When the file holds a newer shared arrangement, or one this version cannot
        read, it asks first (``ask``: the menu; "Show theirs" is Reset), and asks
        again when what it asked about changed before the write — or, for the local
        API (``ask`` False), goes on only with ``replace`` True and is otherwise
        refused with the question. While the project's sync runs the menu's Share
        waits for its end; the API's is refused (it would answer before knowing).
        Returns the status text ("" when the question was cancelled)."""
        return self._share(replace=bool(replace), ask=ask, at=None, answered=None)

    @staticmethod
    def _question(data, rec, stem: str) -> "tuple | None":
        """What Share asks before it replaces the file's shared arrangement ``data``
        against this machine's record ``rec``: (what it asks about, the question,
        whether "Show theirs" applies), or None when it need not ask."""
        status, key = A.file_key(data)
        newer = A.newer_key(data, rec)
        if newer is not None:
            return ("newer", A.order(newer)), T.newer_question(stem, newer), True
        if status in ("newer", "invalid"):
            return ((status, json.dumps(key, sort_keys=True, default=str)),
                    T.unreadable_question(stem), False)
        return None

    def _share(self, *, replace: bool, ask: bool, at: "tuple | None",
               answered: "tuple | None") -> str:
        """Share, from its start (``at`` None) or going on after its question or a
        sync (``at``: where it started; ``answered``: what the user answered
        Replace to)."""
        w = self._w
        p, stem, path, store = self._here(at, "shared")
        if not A.has_colleagues(p):
            raise Refused(T.solo_text(stem))
        if getattr(p, "is_hub", False) and not w._loaded_from(path):
            raise Refused(T.not_loaded_text(stem))
        st = self.status()                          # the menu's own refusals
        if st["state"] == UPDATED:
            raise Refused(T.waiting_share_text(stem, st["newer"]))
        if st["state"] == SAME and (st["shared"] or {}).get("from") == "key":
            raise Refused(T.nothing_to_share_text(stem))
        data = self._read_file(path, stem)
        asks = self._question(data, store.record(stem), stem)
        if asks is not None and asks[0] != answered:
            about, question, theirs = asks
            if not ask:
                if not replace:
                    raise Refused(question + " (Nothing was shared; pass replace: true "
                                  "to replace it.)")
            else:
                start = self._at(p, path)
                answer = self.ask(question, theirs)
                if answer == "theirs":
                    self._here(start, "changed")
                    return self.reset()
                if answer != "replace":
                    return ""
                return self._share(replace=True, ask=True, at=start, answered=about)
        if w._sync_running(p):
            if not ask:
                raise Refused(T.sync_running_text())
            start, pid = self._at(p, path), p.id
            w._when_sync_done(pid, lambda: self._menu(lambda: self._share(
                replace=replace, ask=True, at=start, answered=answered)))
            text = f"Sharing the arrangement of “{stem}” once the project sync has finished…"
            self._say(text, 6000)
            return text
        return self._share_now(p, stem, path, store)

    def _live_blobs(self) -> dict:
        """The Legacy copy of the arrangement on screen: the workspace's blob and
        each group box's, as 1.4.2 and older apply them."""
        w = self._w
        groups: dict = {}
        layout = w.dashboard.export_layout()
        for entry in layout.get("panels") or ():
            if isinstance(entry, dict) and entry.get("kind") == "group":
                st = entry.get("state")
                blob = st.get("dock") if isinstance(st, dict) else None
                if isinstance(blob, str) and blob and isinstance(entry.get("id"), str):
                    groups[entry["id"]] = blob
        return {"workspace": w._b64(w.workspace.saveState()), "groups": groups}

    def _share_now(self, p, stem: str, path: str, store) -> str:
        w = self._w
        if w._autosave_timer.isActive() and getattr(w, "_autosave_on", False):
            w._autosave_timer.stop()               # content first, under its own rules
            w._do_autosave()
        tree, blobs = w._intent_now(), self._live_blobs()
        with layout_lock(path).brief():
            data = self._read_file(path, stem)     # (read-modify-write: read again)
            status, fkey = A.file_key(data)
            known = [fkey.get("shared_at")] if status == "valid" else []
            have = store.shared_info(stem)
            if have is not None:
                known.append(have.get("shared_at"))
            key = A.new_key(tree, bench_label(), A.stamp(known))
            out = A.share_write(data, key, blobs)
            try:
                put_layout(path, json_bytes(out))
            except OSError as exc:
                report(log, "Share arrangement", key=path)
                raise Refused(f"The arrangement of “{stem}” could not be written ({exc}): "
                              "nothing was shared.") from exc
        w._note_layout_file(path, out)             # (not _layout_on_disk: the content
        try:                                       # note keeps its values, §8.5.6)
            store.pin(stem, A.key_info(key, blobs), w._arranger.kinds())
            store.clear_local(stem)
            store.set_fronts(stem, A.fronts(tree))
        except Exception:                          # noqa: BLE001 — reported; secondary
            report(log, "arrangement record", key=path)
        w._save_arrangement_store(store)
        if not self._publish(p):
            text = (f"The arrangement of “{stem}” is saved in the layout but could not "
                    "be published (see the log); it goes out with the layout's next "
                    "change.")
            w._commit_project(f"Layout arrangement: {stem}", say=text)
            self._say(text, 15000)
            self.refresh()
            return text
        if getattr(p, "is_hub", False):            # the hub may drop it unseen: once
            self._retry = {"pid": p.id, "stem": stem, "key": key, "blobs": blobs,
                           "until": time.monotonic() + RETRY_S}
        text = T.shared_text(stem)
        w._commit_project(f"Layout arrangement: {stem}", say=text)
        self._say(text, 12000)
        self.refresh()
        return text

    def _check_retry(self, pid: str) -> None:
        """The Share's one retry (DESIGN §8.5.6 step 7): the hub drops a publish
        whose version equals the one it holds, and the colleague's record then
        replaces the sharer's file. When a record of the project that arrives
        within ten minutes leaves the layout file without this Share (no key, or an
        earlier one), the Share is written into it (with the file's content) and
        published once more. Never twice, and never after a later Share reached the
        file: the later stamp wins on every bench, so this one is not put back over
        it (also when an older bench drops that later key afterwards)."""
        r = self._retry
        if not r or r["pid"] != pid:
            return
        if time.monotonic() > r["until"]:
            self._retry = None
            return
        w = self._w
        p = w._project_mgr.get(pid)
        if p is None:
            self._retry = None
            return
        path = p.layout_path(r["stem"])
        if not os.path.exists(path):              # deleted by a colleague: not put back
            self._retry = None
            return
        data = w._read_session_data(path)
        if self._overtaken(data, r):              # a later Share replaced this one
            self._retry = None
            return
        if not self._lacks(data, r):
            return
        self._retry = None
        if w._sync_running(p):
            w._when_sync_done(pid, lambda: self._put_back(p, path, r))
            return
        self._put_back(p, path, r)

    @staticmethod
    def _overtaken(data, r) -> bool:
        """The file ``data`` holds a valid key ordered after the Share ``r``'s."""
        if data is None:
            return False
        status, key = A.file_key(data)
        return status == "valid" and A.order(A.key_info(key)) > A.order(
            A.key_info(r["key"]))

    @staticmethod
    def _lacks(data, r) -> bool:
        if data is None:
            return False                           # unreadable now: not ours to judge
        status, key = A.file_key(data)
        if status == "none":
            return True
        if status != "valid":
            return False                           # a later format: never replaced
        return A.order(A.key_info(key)) < A.order(A.key_info(r["key"]))

    def _put_back(self, p, path: str, r: dict) -> None:
        w = self._w
        try:
            with layout_lock(path).brief():
                data = w._read_session_data(path)
                if not self._lacks(data, r):
                    return
                out = A.share_write(data, r["key"], r["blobs"])
                put_layout(path, json_bytes(out))
        except Exception:                          # noqa: BLE001 — reported; the restore
            report(log, "Share arrangement retry", key=path)   # of the next content
            return                                             # publish puts it back
        log.info("layout %s: a record without the arrangement shared here arrived; it "
                 "was written and published once more", os.path.basename(path))
        if p is w._project_mgr.active:
            w._note_layout_file(path, out)
        self._publish(p)

    # -- Save arrangement as new layout --------------------------------------------------
    def save_as(self, name: "str | None" = None, *, ask: bool = True) -> str:
        """Save arrangement as new layout (Q-A2): a new layout ``name`` (asked when
        None and ``ask``; else "<layout>_<bench>" made unique) with the live
        content and the arrangement on screen as its shared one; this window
        switches to it. A name that exists, also only in another case, is refused:
        it never replaces a layout. Not in a project only this computer uses (its
        layout already saves its arrangement). The original layout's file is not
        touched; only once the new file is written and bound does its ``local``
        here become null. While the project's sync runs the menu's waits for its
        end; the API's (``ask`` False) is refused. Returns the status text ("" when
        the dialog was cancelled)."""
        p, stem, path, _store = self._here(None, "saved")
        if not A.has_colleagues(p):
            raise Refused(T.solo_save_as_text(stem))
        if name is None:
            default = unique_name(p, f"{stem}_{bench_label()}")
            if not ask:
                name = default
            else:
                start = self._at(p, path)
                name = self.ask_name(stem, default)
                if name is None:
                    return ""
                return self._save_as(name, ask=True, at=start)
        return self._save_as(name, ask=ask, at=None)

    def _save_as(self, name: str, *, ask: bool, at: "tuple | None") -> str:
        """Save as, with its name; ``at``: where it started, when it goes on after
        its dialog or a sync."""
        w = self._w
        p, stem, path, _store = self._here(at, "saved")
        if not A.has_colleagues(p):
            raise Refused(T.solo_save_as_text(stem))
        name = str(name).strip()
        if not name:
            raise Refused("The new layout needs a name.")
        new_path = p.layout_path(name)
        name = stored_name(p, name)                # a layout's name is its file's
        have = existing_layout(p, name)
        if have is not None:
            raise Refused(T.exists_text(have, name))
        if w._sync_running(p):
            if not ask:
                raise Refused(T.sync_running_text())
            start, pid = self._at(p, path), p.id
            w._when_sync_done(pid, lambda: self._menu(
                lambda: self._save_as(name, ask=True, at=start)))
            text = f"Saving “{name}” once the project sync has finished…"
            self._say(text, 6000)
            return text
        return self._save_as_now(p, stem, name, new_path)

    def _save_as_now(self, p, stem: str, name: str, new_path: str) -> str:
        w = self._w
        if w._autosave_timer.isActive() and getattr(w, "_autosave_on", False):
            w._autosave_timer.stop()               # content first: into the layout it
            w._do_autosave()                       # was made in
        have = existing_layout(p, name)
        if have is not None:
            raise Refused(T.exists_text(have, name))
        try:
            w._write_session(new_path)             # the live content + this arrangement
        except Exception as exc:                   # noqa: BLE001 — reported; refused
            report(log, "Save arrangement as new layout", key=new_path)
            raise Refused(f"“{name}” could not be saved ({exc}): nothing changed.") \
                from exc
        w._active_layout_path = new_path           # bound, as File ▸ Add Layout does
        w._layout_baseline = w._layout_content_key()
        w._remember(new_path)
        store = w._arrangement_store()
        if store is not None:                      # the arrangement lives in the new
            try:                                   # layout now: the original follows
                store.clear_local(stem)            # its shared one again here
            except Exception:                      # noqa: BLE001 — reported; secondary
                report(log, "arrangement record", key=stem)
            w._save_arrangement_store(store)
        if getattr(w, "_autosave_on", False):
            try:                                   # working.json names the new layout
                w._write_session(w._working_path(), working=True)
            except Exception:                      # noqa: BLE001 — reported + shown
                report(log, "layout autosave", key=new_path)
        w._refresh_explorer()
        self._publish(p)                           # (else: with the layout's next change)
        text = T.saved_as_text(name, stem)
        w._commit_project(f"Layout: {name} (arrangement of {stem})", say=text)
        self._say(text, 12000)
        self.refresh()
        return text

    # -- Reset, Show the shared arrangement now, Undo reset, Back to my arrangement ---
    def _apply(self, tree: dict) -> None:
        w = self._w
        w._arrangement_timer.stop()               # a gesture's pending save: decided now
        w._arranger.apply(tree)
        w._arranger.first_pass()

    def _save(self, store) -> None:
        """This machine's records of the change: the store, and the working session
        (never a shared file)."""
        w = self._w
        w._save_arrangement_store(store)
        if not getattr(w, "_autosave_on", False):
            return
        p = w._project_mgr.active
        if w._active_layout_path and p is not None and not A.has_colleagues(p):
            w._autosave_timer.stop()               # a solo layout holds its own
            w._do_autosave()                       # arrangement (Q-A6)
            return
        try:
            w._write_session(w._working_path(), working=True)
        except Exception:                          # noqa: BLE001 — reported + shown
            report(log, "arrangement save")
            self._say("Layout NOT autosaved — see the log", 10000)

    def reset(self) -> str:
        """Reset to the shared arrangement, or Show the shared arrangement now
        (nothing of this bench's on screen, a newer one waiting): the file's key is
        read as an open reads it (rule 1), so the newest shared arrangement is
        shown; this bench's goes to ``before`` (``why: reset``). Only the store and
        working.json are written. Returns the status text."""
        w = self._w
        p, stem, path, store = self._context(act=True)
        if not A.has_colleagues(p):
            raise Refused(T.solo_text(stem))
        st = self.status()
        if st["state"] == SAME:
            raise Refused(T.already_shared_text(stem))
        rows, kinds = w._arranger.panel_rows(), w._arranger.kinds()
        mine = w._arranger.tree()
        had = store.shared_info(stem)
        try:
            info = A.effective_shared(w._read_session_data(path), store.record(stem), rows)
        except A.BlobError:
            info = had or {"tree": A.fit(None, rows), "from": "none"}
        store.pin(stem, info, kinds)
        shared = A.fit(info["tree"], rows)
        reset = bool(st["differs"])                # else: Show the shared arrangement now
        if reset:
            store.set_before(stem, mine, "reset")
        elif (had is not None and had.get("own") and info.get("from") == "key"
                and A.diff(A.fit(had["tree"], rows), shared)):
            store.set_before(stem, A.fit(had["tree"], rows), "replaced")
        store.clear_local(stem)
        tree = store.shown(stem) or shared
        self._apply(tree)
        self._save(store)
        self.refresh()
        return T.reset_text() if reset else T.shown_now_text(stem, info)

    def restore_before(self) -> str:
        """Undo reset / Back to my arrangement: the arrangement kept as ``before``
        is this bench's again (``local``, made against the shared one shown now, so
        only a later Share replaces it at an open). This bench only. Returns the
        status text."""
        w = self._w
        p, stem, _path, store = self._context(act=True)
        before = store.before(stem)
        if before is None:
            raise Refused(T.nothing_back_text(stem))
        rows, kinds = w._arranger.panel_rows(), w._arranger.kinds()
        tree = A.fit(before["tree"], rows)
        store.drop_before(stem)
        if A.has_colleagues(p):
            info = store.shared_info(stem)
            if info is None or A.diff(A.fit(info["tree"], rows), tree):
                store.set_mine(stem, tree, kinds,
                               A.signature(info["tree"]) if info is not None else None)
            else:
                store.clear_local(stem)
        self._apply(tree)
        self._save(store)
        self.refresh()
        return T.back_text(stem, before.get("why") or "")

    # -- the local API -----------------------------------------------------------------
    def describe(self) -> dict:
        """layout.arrangement: the open layout's shared and shown trees, whether
        they differ, who shared the shared one and when, the chip's state and a
        newer shared arrangement waiting in the file."""
        st = self.status()
        shared = st["shared"] or {}
        newer = st["newer"]
        return {"layout": st["layout"], "colleagues": st["colleagues"],
                "shared": A.canonical(shared["tree"]) if shared.get("tree") else None,
                "shown": st["shown"], "differs": st["differs"],
                "shared_by": shared.get("shared_by"),
                "shared_at": shared.get("shared_at"),
                "state": st["state"],
                "newer": ({"shared_by": newer.get("shared_by"),
                           "shared_at": newer.get("shared_at")} if newer else None),
                "before": st["before"]}
