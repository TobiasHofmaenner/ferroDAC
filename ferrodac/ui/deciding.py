"""Deciding, for the window and the API: what happens in the app when somebody clicks a value in
"Changes to decide" (``ui/decide.py``), and the two signs in the status bar.

``core/decisions.py`` finds the questions and writes the answers. Here is what it takes to do
that under a screen people work at:

*Looking.* The lists are made on a worker of its own: an export that keeps the others busy must
not hold them up. The first event starts 0.3 s, later ones do not start them anew (a bench that
gets a record every 0.2 s would never look), one look runs at a time, and one more if something
came meanwhile. What a look found before something was written here is thrown away.

*Deciding* (``choose``). What was typed is saved first, then the answer goes into the file, on
the window's thread, as a save does. The views, the hub and the history follow.

*Showing.* A choice can be another value than the one on the screen. The layout is then opened
again, as a double-click on it would do: once, a second after the last choice or when the window
closes, and not while a menu or a dialog is open or a mouse button is down. While a recording
or a procedure runs, nothing is built anew. It is done when that has ended, also if the window is
closed by then. Until then the screen shows the earlier value, and the card says so.

*The sign* "Changed since you opened it": ``core/layoutnews.py``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any

from qtpy.QtCore import QObject, QTimer
from qtpy.QtWidgets import QApplication

from ..core import decisions, layoutnews
from ..core.decisions import DELETE, ELSEWHERE, Cache, Decided, Here, Lists, Question, Row
from ..core.errors import report
from ..core.layoutbase import safe_canonical
from ..core.layoutsave import Seen
from ._common import LastingLine
from .decide import ChangedChip, DecideChip, DecideWindow
from .tasks import TaskRunner
from .workspace import mouse_is_up

log = logging.getLogger("ferrodac")
#: what keeps the screen as it is, and what the cards say of it
RECORDING, PROCEDURE = "recording", "procedure"
WAITS = "This screen shows it when the {} has ended."
#: the layout on screen would go away in the middle of a measurement
NOT_NOW = "Not now: a {} is running, and the layout is on this screen."
SHOW_LATER = ("A {} is running. The layout is shown anew when it has ended; to do it now, "
              "double-click it in the navigator.")
WHY_OFF = "changed in “Changes to decide”"


@dataclass(frozen=True)
class _Look:
    """What a worker needs to know for one look, and what it found."""
    here: Here
    writes: int                     # how often something was decided here before it
    asked: tuple                    # the questions that were open at the last look
    seen: "Seen | None"             # the open layout, as the screen has it
    opened: "tuple | None"          # (the file's, the screen's) when it was opened
    decided: tuple                  # places whose choice the screen does not show yet
    window: bool                    # somebody has the window open
    lists: Lists = Lists()
    ended: "dict | None" = None
    news: str = ""


class Deciding(QObject):
    """Belongs to the ``MainWindow`` ``app``. To the window "Changes to decide" it is the
    application (``decide.Actions``)."""

    LOOK_MS = 300                   # after the first event
    SHOW_MS = 1000                  # after the last choice
    WAIT_MS = 250                   # to ask again whether the person is done with a menu
    TRY_MS = 5000                   # to save again what could not be saved
    LINE_MS = 12000                 # a line in the status bar

    chip: DecideChip
    changed: ChangedChip

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self._app = app
        self.chip, self.changed = app.signs
        self.chip.clicked.connect(self.open_window)
        self.changed.clicked.connect(self._show_clicked)
        self.window: "DecideWindow | None" = None
        self._at = ("", "")                     # (id, folder) of the project it is about
        self.lists: "Lists | None" = None       # the last look at it; None: not yet
        self.news = ""                          # what the sign says
        self._runner = TaskRunner(self, max_workers=1)
        self._cache = Cache()
        self._looking = self._again = self._closed = False
        self._writes = 0
        self._say_open = False                  # a layout was opened: say what waits in it
        self._opened: "tuple | None" = None
        self._unshown: "dict[str, Question]" = {}       # decided, and not on the screen yet
        self._anew = False                      # the sign was clicked
        self._line = LastingLine(app.statusBar())
        self._look_timer, self._show_timer = QTimer(self), QTimer(self)
        for timer, what in ((self._look_timer, self._look_now), (self._show_timer, self._show)):
            timer.setSingleShot(True)
            timer.timeout.connect(what)
        gui: Any = QApplication.instance()
        gui.focusWindowChanged.connect(self._focus)

    def stop(self) -> None:
        """The app is closing."""
        self._closed = True
        self._look_timer.stop()
        self._show_timer.stop()
        if self.window is not None:
            self.window.close()
        self._runner.shutdown()

    # -- looking --------------------------------------------------------------------------------
    def look(self, *_what: Any) -> None:
        """Something may have changed."""
        if not (self._closed or self._look_timer.isActive()):
            self._look_timer.start(self.LOOK_MS)

    def _focus(self, window: Any) -> None:
        """Somebody comes back to the app: a folder that another program keeps in step has
        nobody who would tell."""
        if window is not None:
            self.look()

    def _look_now(self) -> None:
        if self._closed:
            return
        p = self._project()
        if self._at != ((p.id, p.path) if p is not None else ("", "")):
            self.switched()
        if self._looking:
            self._again = True
        elif p is not None:
            path = self._open_path()
            mine = (*self.lists.mine, *self.lists.others) if self.lists is not None else ()
            self._looking = True
            job = _Look(self.here(p), self._writes, mine, self._app._seen if path else None,
                        self._opened, tuple(self._places()), self._window_open())
            self._runner.run(lambda _ctx: _looked(job, self._cache), title="Changes to decide",
                             on_done=self._found, on_error=lambda _msg: self._found(None))

    def _found(self, got: "_Look | None") -> None:
        self._looking = False
        if self._closed:
            return
        p = self._project()
        fresh = got is not None and p is not None and got.writes == self._writes \
            and (p.id, p.path) == (got.here.pid, got.here.folder)
        if self._again or got is not None and not fresh:
            self._again = False
            self.look()
        if not fresh or got is None:
            return
        self.lists = got.lists
        self.chip.show_lists(got.lists)
        if self.window is not None:
            self.window.set_lists(got.lists, got.ended)
        # (the screen can show another layout by now: the next look knows)
        self.news = got.news if got.seen is self._app._seen else self.news
        self.changed.show_changes(self.news)
        if got.seen is self._app._seen:
            self._say_what_waits(got)

    def _say_what_waits(self, got: _Look) -> None:
        rel = got.here.open_layout
        opened, self._say_open = self._say_open, False
        if not any(q.rel == rel for q in got.lists.mine):
            self._over(self._line)              # (decided on another PC by now)
        elif opened and not self._window_open():
            name = os.path.basename(rel)[:-len(".json")]
            self._say(f"Layout “{name}” has values to decide (click “to decide”, below right)")

    def _was_read(self) -> None:
        """The person is where the lines in the status bar lead to. They do not come back after
        what is said next, when all may have been decided."""
        self._over(self._line, self._app._question_line)

    def _over(self, *lines: LastingLine) -> None:
        bar = self._app.statusBar()
        for line in lines:
            line.over()
            if line.text and bar.currentMessage() == line.text:
                bar.clearMessage()

    def _say(self, text: str) -> None:
        self._line.due(text, self.LINE_MS)
        self._app.statusBar().showMessage(text, self.LINE_MS)

    def here(self, p: Any) -> Here:
        """What only the app knows, for a worker."""
        app = self._app
        host = getattr(app, "procedures", None)
        metas = {e["id"]: host.meta(e["id"]) for e in host.entries()} if host is not None else {}
        return Here(p.path, app._this_side(), p.id, p.name, app._open_layout_file(p.id),
                    app.dashboard.source_names(),
                    {i: {name: str(param["label"]) for name, param in meta.params.items()}
                     for i, meta in metas.items() if meta is not None},
                    tuple(app._project_sync.put_back(p.id)), app.hub.versions())

    def _project(self) -> Any:
        return self._app._project_mgr.active

    def _open_path(self) -> str:
        """The file of the open layout, if the screen was built from it."""
        path = self._app._active_layout_path
        return path if path and self._app._loaded_from(path) else ""

    def _window_open(self) -> bool:
        return self.window is not None and self.window.isVisible()

    # -- what the app tells -----------------------------------------------------------------------
    def switched(self) -> None:
        """Another project is open, or none. What stood there belongs to the last one."""
        p = self._project()
        self._at = (p.id, p.path) if p is not None else ("", "")
        self.lists, self.news = None, ""
        self._over(self._line)
        self._shown()
        self.chip.show_lists(None)
        self.changed.show_changes("")
        if self.window is not None:
            if p is None:
                self.window.set_lists(Lists())
            else:
                self.window.show_looking(p.id, p.name)
        self.look()

    def layout_opened(self, filed: "str | None", seen: Seen) -> None:
        """The screen was built from a layout file that holds ``filed`` (canonical)."""
        self._opened, self._say_open = (filed, seen), True
        self._shown()
        self.look()

    def _shown(self) -> None:
        self._unshown.clear()
        self._anew = False
        self._show_timer.stop()
        if self.window is not None:
            self.window.set_waiting({})

    def open_window(self) -> None:
        if self.window is None:
            self.window = DecideWindow(self, self._app)
            if self.lists is not None:
                self.window.set_lists(self.lists)
            elif (p := self._project()) is not None:
                self.window.show_looking(p.id, p.name)
            else:
                self.window.set_lists(Lists())
        self._was_read()
        self.window.open_beside(self._app)

    def opened(self) -> None:
        """The window was opened or has the focus: what it shows is about what was typed last
        as well, and the copies in it have been seen now."""
        self._save()
        self.look()

    def closed(self) -> None:
        if self._unshown and not self._closed:
            self._show_timer.start(0)

    # -- a click -----------------------------------------------------------------------------------
    def _save(self) -> bool:
        """What was typed goes into the open layout's file, if there is anything."""
        app, p = self._app, self._project()
        if p is None or not app._autosave_on or not app._layout_unsaved(p):
            return True
        app._autosave_timer.stop()
        return app._do_autosave()

    def choose(self, q: Question, n: int) -> Decided:
        p = self._project()
        whole = not q.entry.get("field") and any(c.n == n and c.does == DELETE for c in q.choices)
        if p is None or not whole:
            return self._choose(q, lambda p, here, how: decisions.choose(p, here, q, n, **how))
        # the layout itself goes, as the navigator deletes it
        is_open = q.rel == self._app._open_layout_file(p.id)
        if is_open and (why := self._at_work()):
            return Decided(False, NOT_NOW.format(why), q)
        session = self._app._session_data() if is_open else None
        return self._choose(q, lambda p, here, how: decisions.choose(p, here, q, n, **how),
                            session)

    def choose_again(self, q: Question, n: int, was: int) -> Decided:
        return self._choose(
            q, lambda p, here, how: decisions.choose_again(p, here, q, n, was, **how))

    def _choose(self, q: Question, decide: Callable[..., Decided],
                session: "dict | None" = None) -> Decided:
        p = self._project()
        if p is None or not decisions.belongs(here := self.here(p), q):
            return Decided(False, ELSEWHERE, q)
        self._writes += 1                       # (a look that is under way saw the question)
        d = decide(p, here, {
            "save": self._save, "online": self._online(p), "switch_off": lambda ids:
            self._app._procedures_switched_on(p.path, ids, True, WHY_OFF)})
        if d.ok:
            if not q.entry["field"] and not os.path.exists(p.file_path(q.rel)):
                self._app._layout_deleted(p, q.rel, session)
            self._decided(p, [q], f"Decided: {q.title}")
        elif d.off:                             # (they are switched off all the same)
            self._app._on_project_files(p.id, [q.rel])
        self.look()
        return d

    def keep_all(self, questions: "list[Question]") -> "dict[str, Decided]":
        p = self._project()
        here = self.here(p) if p is not None else None
        ours = [q for q in questions if here is not None and decisions.belongs(here, q)]
        out = {q.id: Decided(False, ELSEWHERE, q) for q in questions if q not in ours}
        if ours and here is not None:
            self._writes += 1
            out |= decisions.keep_all(p, here, ours, save=self._save, online=self._online(p))
            done = [q for q in ours if out[q.id].ok]
            if done:
                self._decided(p, done, f"Decided: {done[0].title}" if len(done) == 1
                              else f"Decided: {len(done)} questions")
            self.look()
        return out

    def _online(self, p: Any) -> bool:
        """Whether what is decided now goes to the others now."""
        return not getattr(p, "is_hub", False) or self._app._hub_records.up

    def _decided(self, p: Any, questions: "list[Question]", message: str) -> None:
        """It is in the files. The views of them follow, the hub and the history, and the
        screen when it has to."""
        app = self._app
        self._was_read()
        app._on_project_files(p.id, sorted({q.rel for q in questions}))
        app._refresh_explorer()
        try:
            app._republish_active_if_hub()
        except OSError:                         # (the project's settings: another program)
            report(log, "publishing a choice", key=p.path)
            app._publish_pending = app._active_layout_path
            app._publish_soon()                 # the next autosave does
        app._commit_project(message)
        rel, path = app._open_layout_file(p.id), self._open_path()
        ours = {q.id: q for q in questions if q.rel == rel} if rel and path else {}
        if not ours or app._seen is None:
            return
        app._seen = app._seen.without(q.entry["field"] for q in ours.values())
        self._unshown |= ours
        if self._on_screen(path):
            self._shown()                       # (also when a choice was taken back)
        else:
            self._show_timer.start(self.SHOW_MS)
            self._say_waiting(self._at_work())

    # -- showing -------------------------------------------------------------------------------------
    def _places(self) -> "Iterable[str]":
        return {q.entry["field"] for q in self._unshown.values()}

    def _on_screen(self, path: str) -> bool:
        """Whether the screen has the values that were chosen."""
        doc, seen = self._app._read_session_data(path), self._app._seen
        return doc is not None and seen is not None \
            and layoutnews.shows(seen, doc, self._places())

    def _at_work(self) -> str:
        """What must not be disturbed: a recording or a procedure."""
        recording = getattr(self._app, "_recording", None)
        if recording is not None and recording.recording:
            return RECORDING
        host = getattr(self._app, "procedures", None)
        return PROCEDURE if host is not None and any(
            s.running for s in host.runner.states().values()) else ""

    def _say_waiting(self, why: str) -> None:
        if self.window is not None:
            self.window.set_waiting(dict.fromkeys(self._unshown, WAITS.format(why))
                                    if why else {})

    def _show_clicked(self) -> None:
        """The sign. During a measurement it waits as a choice does: whoever has to see it now
        can still open the layout in the navigator."""
        self._anew = True
        if why := self._at_work():
            self._say(SHOW_LATER.format(why))
        self._show_timer.start(0)

    def _show(self) -> None:
        """Opens the layout again, if that is needed and nobody is in the middle of
        something."""
        path = self._open_path()
        if self._closed or not path or not (self._unshown or self._anew):
            return
        why = self._at_work()                   # (for days, maybe: then the file is not read)
        if not (why or self._anew) and self._on_screen(path):
            self._shown()
            return
        self._say_waiting(why)
        if why or not mouse_is_up() or QApplication.activeModalWidget() is not None \
                or QApplication.activePopupWidget() is not None:
            self._show_timer.start(self.WAIT_MS)
            return
        if not self._save():
            self._show_timer.start(self.TRY_MS)
            return
        also = self.news if not self._anew else ""
        self._shown()
        self._app._open_layout(path, again=True)
        self._say_open = False                  # (the person is at it)
        if also:
            self._say(f"The layout is shown anew. Also changed in it: {also}.")

    # -- the other rows ---------------------------------------------------------------------------------
    def open_copy(self, row: Row) -> None:
        self._open_file(row.rel)

    def open_used(self, row: Row) -> None:
        self._open_file(row.of)

    def _open_file(self, rel: str) -> None:
        p = self._project()
        if p is not None and rel and os.path.exists(path := p.file_path(rel)):
            self._app._open_doc_external(path)

    def delete_copy(self, row: Row) -> str:
        p = self._project()
        why = decisions.delete_copy(p, self.here(p), row) if p is not None else ELSEWHERE
        if not why:
            self._writes += 1
            self._app._refresh_explorer()
            self._app._commit_project(f"Deleted {os.path.basename(row.rel)}")
        self.look()
        return why

    def keep_back(self, row: Row) -> str:
        return self._back(row, self._app._project_sync.keep_put_back)

    def delete_back(self, row: Row) -> str:
        return self._back(row, self._app._project_sync.delete_put_back)

    def _back(self, row: Row, what: Callable[[str], None]) -> str:
        p = self._project()
        if p is None:
            return ELSEWHERE
        if not decisions.is_back(self.here(p), row):
            self.look()
            return decisions.AGAIN
        self._writes += 1
        what(p.id)
        self.look()
        return ""


def _looked(job: _Look, cache: Cache) -> _Look:
    """One look, on the worker."""
    here = job.here
    lists = decisions.look(here, cache)
    if job.window and any(r.new for r in lists.copies):
        decisions.looked(here.folder, lists)
        lists = decisions.look(here, cache)
    still = {q.id for q in (*lists.mine, *lists.others)}
    gone = [q for q in job.asked if q.id not in still]
    news = ""
    if job.seen is not None:
        doc = decisions.document(here, cache, here.open_layout)
        if doc is not None:
            news = layoutnews.news(job.seen, safe_canonical(doc.get("layout")),
                                   job.opened, (*job.decided, *(
                                       str(q.entry["field"]) for q in lists.mine
                                       if q.rel == here.open_layout)))
    return replace(job, lists=lists, ended=decisions.ended(here, gone) if gone else {}, news=news)
