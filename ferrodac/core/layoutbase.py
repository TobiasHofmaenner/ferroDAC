"""Which copy of a shared named layout a bench shows when it (re)opens a project
(bug #20, 1.4.2; DESIGN §8.2 "The working layout is bound to a shared layout").

A hub project's dashboard autosaves into a NAMED layout (``layouts/<name>.json``),
which the hub record and git carry to every bench, and into this machine's working
session (``working.json``: per machine, never in git — ``/working.json`` is ignored
since 1.0). Reopening the project finds two copies of the layout: this machine's
session and the shared file, which a colleague's record or a git pull may have
changed in the meantime. 1.4.1 always showed the session, so a colleague's chart
name never appeared here, and this bench's next layout change published its stale
copy over it.

The working session therefore carries a per-machine note, ``shared_layout_base``:
the shared layout content this machine last loaded from or wrote to the bound file
("shared"), and the dashboard's content at that moment ("here"), each as a SHA-256
of ``canonical_layout`` (the layout without this machine's window state), and
whether this machine WROTE that content there ("wrote": its own change, which a
colleague's later publish may have replaced without having it). Comparing both
copies with it tells "unchanged here" from "changed here", and "unchanged
elsewhere" from "changed elsewhere" (``reopen_choice``). An older working session
has no note; 1.4.1 rewrites the session without it (a rollback simply loses the
note, and the next open treats the session as having none).

Qt-free; the app owns the files and the dashboard (``ui/app.py``).
"""

from __future__ import annotations

import hashlib
import os
import re
import socket
from dataclasses import dataclass

from .projects import canonical_layout

#: The key of the note in a working session (``working.json``).
BASE_KEY = "shared_layout_base"

_SIG = re.compile(r"[0-9a-f]{64}")


def safe_canonical(layout) -> "str | None":
    """``canonical_layout`` that never raises: None for a layout it cannot read —
    ``"panels": 5`` or ``true`` (a hand edit, a foreign tool's file), nesting too
    deep — as for one that is not a dict. Every key the reopen and the binding
    compare goes through it: one bad layout file in a project must not stop the
    project from opening (the shared ``canonical_layout`` raises TypeError there;
    it is the hub's and stays as it is)."""
    try:
        return canonical_layout(layout)
    except (TypeError, ValueError, AttributeError, RecursionError):
        return None


def signature(canonical: "str | None") -> "str | None":
    """The SHA-256 (hex) of a ``canonical_layout`` string; None for None."""
    if not isinstance(canonical, str):
        return None
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def base_note(stem: str, shared: "str | None", here: "str | None", *,
              wrote: bool, merges: bool = False) -> "dict | None":
    """The note for the working session: the bound layout's file stem, the
    signature of the shared layout this machine last loaded or wrote there
    (``shared``, a canonical string) and of the dashboard's layout at that moment
    (``here``; None when unknown), and whether this machine wrote it there
    (``wrote``; False: it loaded it). None when ``shared`` is unknown.

    ``merges``: colleagues' versions are merged into the file (since 1.5.0, in a project
    with a repository). Then what was written here is in whatever the file holds later,
    and no copy of it has to be kept: "wrote" is False.

    Since 1.5.0 a save leaves what colleagues have changed in the file, so what it wrote
    can hold more than the dashboard shows. Then "shared" is the dashboard's own signature
    and "wrote" is False: the next open, of any version since 1.4.2, finds the file
    changed elsewhere and shows it. (A 1.4.x that found it unchanged would show the
    session, and its next edit would take the colleagues' changes back.) "file", what was
    written, and "merges" are for 1.5.0 then (``last_held``, core.layoutsave.may_be_missing)."""
    sig, mine = signature(shared), signature(here)
    if not stem or sig is None:
        return None
    note = {"layout": stem, "shared": sig, "here": mine, "wrote": bool(wrote and not merges)}
    if wrote and mine not in (None, sig):
        note.update(shared=mine, wrote=False, file=sig, merges=merges)
    return note


def read_base(data, stem: str):
    """The note of working session ``data`` for the bound layout ``stem``:
    ``(shared_sig, here_sig_or_None, wrote)``, or None when there is none, it names
    another layout, or it is malformed (a malformed note counts as absent). A
    note without a boolean "wrote" counts as written here: a reopen then keeps a
    copy rather than lose one."""
    note = data.get(BASE_KEY) if isinstance(data, dict) else None
    if not isinstance(note, dict) or not stem or note.get("layout") != stem:
        return None
    shared, here, wrote = note.get("shared"), note.get("here"), note.get("wrote")
    if not isinstance(shared, str) or not _SIG.fullmatch(shared):
        return None
    if not (isinstance(here, str) and _SIG.fullmatch(here)):
        here = None
    return shared, here, wrote if isinstance(wrote, bool) else True


def last_held(data, stem: str) -> set:
    """The signatures of what the bound layout's file held when this machine last loaded or
    wrote it, as the note of the working session ``data`` has them: whoever finds a layout
    of that content under another name has found the same one."""
    base = read_base(data, stem)
    return set() if base is None else {base[0], data[BASE_KEY].get("file")} - {None}


@dataclass(frozen=True)
class Reopen:
    """What a reopen shows. ``show``: "working" (this machine's session) or
    "shared" (the bound file's layout, inside this machine's session: its devices,
    window and panel arrangement stay). ``keep_aside``: keep a copy of the working
    session before it is replaced (it holds content nobody else has, or might).
    ``why`` names the case."""
    show: str
    keep_aside: bool = False
    why: str = ""


def reopen_choice(working, shared, base) -> Reopen:
    """Which layout a reopen shows, from the working session's layout
    (``working``), the bound shared file's (``shared``) and the session's note
    (``base``, ``read_base``). Never raises (``safe_canonical``).

    The rule of 1.4.2 to 1.4.6, which have no more than the note's signatures. Where the
    caller knows what the session held when it last met the file (core.layoutsave), it
    still shows what this says, but merges a change made here into the file before it is
    shown, and decides by itself whether a copy is kept ("changed elsewhere", "both
    changed"; ``ui/app.py``, ``_reopen_bound``).

    - the shared file unreadable → the session ("shared unreadable"; the caller
      leaves that file alone);
    - both the same → the session ("same");
    - the session's layout unreadable → the shared one, and the session is kept
      aside first ("working unreadable");
    - no note (a session older than 1.4.2): 1.4.1 wrote the session and the
      bound file together, so a difference is a colleague's layout that arrived
      after (or a git pull) → the shared one; a copy of the session is kept, as
      the difference cannot be dated ("no base");
    - the shared file unchanged since this machine last loaded or wrote it →
      the session; when the session changed since, that change goes out
      ("changed here"), else nothing ("unchanged");
    - changed elsewhere and not here → the shared one ("changed elsewhere"); when
      this machine WROTE the content the session holds, the session is kept aside
      first: a colleague's later publish may have replaced this bench's own
      change without having it (a bench still showing an older copy, a publish
      of this bench's that failed) — kept, it is not lost with the next autosave;
    - changed on both sides → the shared one (the newer publish, as the hub's
      record order has it), and the session is kept aside ("both changed")."""
    s = safe_canonical(shared)
    w = safe_canonical(working)
    if s is None:
        return Reopen("working", why="shared unreadable")
    if w == s:
        return Reopen("working", why="same")
    if w is None:
        return Reopen("shared", keep_aside=True, why="working unreadable")
    if base is None:
        return Reopen("shared", keep_aside=True, why="no base")
    shared_sig, here_sig, wrote = base
    changed_here = here_sig is None or signature(w) != here_sig
    if signature(s) == shared_sig:
        if changed_here:
            return Reopen("working", why="changed here")
        return Reopen("working", why="unchanged")
    if not changed_here:
        return Reopen("shared", keep_aside=bool(wrote), why="changed elsewhere")
    return Reopen("shared", keep_aside=True, why="both changed")


def bench_label() -> str:
    """This bench's name for a layout it shares (the host name), or "this bench"."""
    host = re.sub(r"\s+", " ", socket.gethostname() or "").strip()
    return host or "this bench"


def unique_layout_name(project, base: str) -> str:
    """``base``, or ``"<base> 2"``, ``"<base> 3"`` … — the first whose layout file
    does not exist in ``project`` (two names can share a file name)."""
    name, n = base, 1
    while os.path.exists(project.layout_path(name)):
        n += 1
        name = f"{base} {n}"
    return name
