"""The API on "Changes to decide" (DESIGN §8.6.8): ``project.to_decide``, ``project.decide`` and
``project.decide_delete``. They show and do what the window does, by the same way
(``ui/deciding.py``): the open project, save first, one commit, the screen follows when it may.

An ``id`` is good for one question as it is. When somebody has answered it, or typed the value
once more, it is gone, and a call with it is refused instead of deciding something else."""

from __future__ import annotations

from typing import Any

from ..core import decisions
from ..core.control import ControlError, ControlSurface, ScopeError, scope_rank
from ..core.decisions import (BACK, COPY, DELETE, GONE, PROCEDURES, WAITING, Cache, Decided, Lists,
                              Question, Row)

KEEP_IT = "keep"                # the ``choice`` for what is in use now
LOOK = "See project.to_decide for what is open now."


def register_decide_verbs(s: ControlSurface, app: Any, on_gui: Any) -> None:
    def look() -> Lists:
        """As it is now: read on the caller's thread, which may wait for git."""
        def here() -> Any:
            p = app._project_mgr.active
            if p is None:
                raise ControlError("no active project")
            return app._deciding.here(p)
        return decisions.look(on_gui(here, effect=False), Cache())

    def to_decide(_p: dict) -> dict:
        lists = look()
        return {"project": {"id": lists.pid, "name": lists.name}, "to_decide": lists.count,
                "rows": [*map(_question, (*lists.mine, *lists.others)),
                         *map(_row, (*lists.gone, *lists.copies, *lists.back, *lists.waiting))],
                "pcs": [{"name": name, "version": version, "can_replace_changes": old}
                        for name, version, old in lists.pcs]}
    s.query("project.to_decide", to_decide,
            description="What is to decide in the active project, and what a person should know "
                        "of. kind 'question': two people changed the same value; the one with "
                        "in_use counts, the others are kept, and if nobody decides nothing is "
                        "lost. mine: one of the values was typed on this PC ('to_decide' counts "
                        "those). 'copy': the other version of a document that both changed, in "
                        "conflicts/. 'back': files that were missing and were put back. "
                        "'gone': a value typed on this PC that is not there any more. "
                        "'waiting': a file that another program holds open. pcs: who works "
                        "with this project; can_replace_changes: a version below 1.5.0, which "
                        "replaces others' changes without asking.",
            returns="{project:{id,name}, to_decide, rows:[{id, kind:'question', title, where, "
                    "mine, choices:[{n, text, who, at, in_use, possible, deletes}]} | {id, kind, "
                    "title, sub, file, used_file}], pcs:[{name, version, can_replace_changes}]}")

    def find(p: dict) -> tuple:
        lists, wanted = look(), str(p["id"])
        row = lists.question(wanted) or next(
            (r for r in (*lists.copies, *lists.back, *lists.gone, *lists.waiting)
             if r.id == wanted), None)
        if row is None:
            raise ControlError(f"nothing to decide with the id {wanted!r}. {LOOK}")
        if isinstance(row, Row) and row.kind in (GONE, WAITING):
            raise ControlError(f"{row.title}: there is nothing to choose here")
        return row, app._deciding

    def decide(p: dict) -> dict:
        row, deciding = find(p)
        choice = p["choice"]
        if isinstance(row, Row):
            if choice != KEEP_IT or row.kind == COPY:
                raise ControlError("a copy stays until project.decide_delete deletes it"
                                   if row.kind == COPY else
                                   "only 'keep' is possible here; project.decide_delete deletes")
            return {"ok": True, "text": _done(on_gui(lambda: deciding.keep_back(row)),
                                              "They stay in the project."), "switched_off": []}
        if row.rel == PROCEDURES and scope_rank(str(p.get("_scope"))) < scope_rank("admin"):
            raise ScopeError("this is about a procedure, which needs scope 'admin'")
        c = next((c for c in row.choices if c.in_use if choice == KEEP_IT), None) or next(
            (c for c in row.choices if str(c.n) == str(choice)), None)
        if c is None:
            raise ControlError(f"no choice {choice!r}: one of "
                               f"{', '.join(str(c.n) for c in row.choices)} or 'keep'")
        if c.does == DELETE and not c.in_use:
            raise ControlError("this choice deletes something for everybody: "
                               "project.decide_delete does that")
        return _decided(on_gui(lambda: deciding.choose(row, c.n)))
    s.register("project.decide", decide, with_scope=True,
               description="Decide a question of project.to_decide: what is chosen is in use "
                           "from now on, on every PC. 'choice': the n of one of its choices, or "
                           "'keep' for what is in use now. Refused when somebody has changed it "
                           "meanwhile. A question about a procedure needs scope 'admin', and a "
                           "procedure that comes back or gets another script is switched off "
                           "here ('switched_off'). For a 'back' row 'keep' keeps the files.",
               params={"id": {"type": "string", "required": True},
                       "choice": {"type": "any", "required": True}},
               returns="{ok, text, switched_off:[names]}")

    def delete(p: dict) -> dict:
        row, deciding = find(p)
        if isinstance(row, Question):
            c = next((c for c in row.choices if c.does == DELETE), None)
            if c is None:
                raise ControlError("none of its choices deletes anything: project.decide")
            return _decided(on_gui(lambda: deciding.choose(row, c.n)))
        return {"ok": True, "text": _done(on_gui(lambda: (
            deciding.delete_copy if row.kind == COPY else deciding.delete_back)(row)),
            "Deleted, for everybody."), "switched_off": []}
    s.register("project.decide_delete", delete, scope="admin", destructive=True,
               description="Delete what a row of project.to_decide is about, for everybody: the "
                           "item or the layout of a question that somebody had deleted and "
                           "somebody else had changed, a 'copy', or the files of a 'back' row.",
               params={"id": {"type": "string", "required": True}},
               returns="{ok, text, switched_off:[names]}")


def _question(q: Question) -> dict:
    return {"id": q.id, "kind": "question", "title": q.title, "where": q.where, "mine": q.mine,
            "choices": [{"n": c.n, "text": c.text, "who": c.who, "at": c.at, "in_use": c.in_use,
                         "possible": c.possible, "deletes": c.does == DELETE} for c in q.choices]}


def _row(r: Row) -> dict:
    return {"id": r.id, "kind": r.kind, "title": r.title, "sub": r.sub, "file": r.rel,
            "used_file": r.of}


def _decided(d: Decided) -> dict:
    off = f" Switched off on this PC: {', '.join(d.off)}." if d.off and not d.ok else ""
    return {"ok": True, "text": _done("" if d.ok else d.text + off, d.text),
            "switched_off": [*d.off]}


def _done(why: str, text: str) -> str:
    if why:
        raise ControlError(f"{why} {LOOK}")
    return text
