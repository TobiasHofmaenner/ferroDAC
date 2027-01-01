"""Projects — a curation / filter overlay on the global data plane (DESIGN §8.1).

A project does NOT isolate data: the whole catalog + history stay global and
fully accessible. A project is a FOLDER that *groups* the things that are
genuinely project-specific — analysis layouts, docs, reports, favourites, and
(later) a tag lens — so you can order your work and not drown in 1000 overlapping
tags from other experiments.

Filesystem is the source of truth for collections: `project.json` holds **meta
only**; the contents of `layouts/` (etc.) ARE the list — scan them, never mirror
them into the json (no sync burden). Qt-free + testable.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone

from . import gitnotes
from .errors import report
from .projectlock import project_lock
from .reserved import ReservedProjectError, is_reserved_project_id, lab_refusal
from .wirecheck import contained, is_safe_id

PROJECT_VERSION = 1
_META = "project.json"
_SUBDIRS = ("layouts", "docs", "reports")


def _safe(name: str) -> str:
    return re.sub(r"[^\w.-]", "_", str(name)).strip("_") or "project"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def put_file(path: str, raw: bytes) -> bool:
    """``raw`` as the whole content of ``path``: through a ``*.tmp`` sibling (git
    ignores those) and one rename, so a reader sees the old file or the new one,
    never part of one. False when the file holds these bytes already (not touched).

    Windows refuses to rename over a file another program holds open (a git reading
    it for a commit, a virus scan). The caller is the GUI thread and does not wait
    for that program: the bytes then go into the file in place, which such a reader
    allows. OSError when that is refused too (the old content stays)."""
    try:
        with open(path, "rb") as fh:
            if fh.read() == raw:
                return False
    except OSError:                                  # none yet, or not readable now
        pass
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "xb") as fh:
            fh.write(raw)
        try:
            os.replace(tmp, path)
        except PermissionError:
            with open(path, "r+b") as fh:            # (r+: refused = nothing truncated)
                fh.write(raw)
                fh.truncate()
    finally:
        try:
            os.remove(tmp)                           # (gone after a rename)
        except OSError:
            pass
    return True


def deleting(folder: str, *paths: str) -> None:
    """To be called BEFORE ferroDAC deletes or renames files of the project in ``folder``:
    ``paths``, a folder with all that is in it. Whoever deletes something for good says so
    here. What is gone without it counts as missing (a virus scanner, a disk error), no commit
    and no hub record tells the others that it was deleted, and it is put back."""
    files: list = []
    for path in paths:
        files += [os.path.join(d, n) for d, _dirs, names in os.walk(path) for n in names] \
            if os.path.isdir(path) else [path]
    gitnotes.deleted(folder, *(os.path.relpath(f, folder).replace(os.sep, "/") for f in files))


def read_json(path: str) -> dict:
    """The JSON object in ``path`` as it is now, for a write that changes a part of it:
    {} when there is none yet, or something else (as broken as none). OSError when it is
    there but cannot be read now: then it must not be written over either."""
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (FileNotFoundError, ValueError, RecursionError):
        return {}
    return doc if isinstance(doc, dict) else {}


def json_bytes(doc: dict, **kw) -> bytes:
    """``doc`` as every version writes it: indented, with this system's line ends, so a
    git diff shows only what changed."""
    return json.dumps(doc, indent=2, **kw).replace("\n", os.linesep).encode("utf-8")


def layout_lock(path: str):
    """The lock of the project folder the layout file ``path`` is in: ``with
    layout_lock(path).brief():`` around a write that keeps a part of the file."""
    return project_lock(os.path.dirname(os.path.dirname(path)))


def put_layout(path: str, raw: bytes) -> bool:
    """How the app writes a layout file (``put_file``: False when it holds these bytes
    already), with the folder's lock, so that git's merge cannot overwrite it unseen."""
    with layout_lock(path).brief():
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return put_file(path, raw)


def _day(t: float) -> str:
    """'3 Mar' in local time (no %-d: Windows strftime has no padding flag)."""
    lt = time.localtime(t)
    return f"{lt.tm_mday} {time.strftime('%b', lt)}"


# A campaign span value counts as a time only when it is finite and within these
# bounds (epoch seconds): 1973-03-03 .. 3000-01-01, the Windows localtime limit. A
# millisecond timestamp, inf or 1e20 is refused on the way in (set_span, the
# project.set_span verb, apply_record) and read back as unset, so a bad value can
# never reach time.localtime (OverflowError / OSError on every title refresh).
SPAN_MIN = 1e8
SPAN_MAX = 32503680000.0


def span_time(v) -> "float | None":
    """``v`` as a campaign-span time (epoch seconds), or None when it is not one:
    not a number, not finite, or outside ``SPAN_MIN``..``SPAN_MAX``."""
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(f) or not SPAN_MIN <= f <= SPAN_MAX:
        return None
    return f


def span_text(t0, t1) -> str:
    """A campaign span for humans, local time: '' when unset, 'since 3 Mar 2026'
    while open, '3 Mar 2026, 09:12–17:40' within one day, '3 Mar – 19 Jun 2026'
    within one year, '3 Mar 2025 – 19 Jun 2026' otherwise. Never raises: a value
    that is not a time (see :func:`span_time`) gives '' (a bad end reads as open),
    so the title, the navigator and the project dict always render."""
    try:
        return _span_text(t0, t1)
    except (OverflowError, OSError, ValueError, TypeError):
        return ""


def _span_text(t0, t1) -> str:
    t0 = span_time(t0) if t0 else None
    t1 = span_time(t1) if t1 else None
    if not t0:
        return ""
    a = time.localtime(t0)
    if not t1:
        return f"since {_day(t0)} {a.tm_year}"
    if t1 < t0:
        t0, t1 = t1, t0
        a = time.localtime(t0)
    b = time.localtime(t1)
    if (a.tm_year, a.tm_yday) == (b.tm_year, b.tm_yday):
        return (f"{_day(t0)} {a.tm_year}, {time.strftime('%H:%M', a)}"
                f"–{time.strftime('%H:%M', b)}")
    if a.tm_year == b.tm_year:
        return f"{_day(t0)} – {_day(t1)} {a.tm_year}"
    return f"{_day(t0)} {a.tm_year} – {_day(t1)} {b.tm_year}"


# the starter README a project gets when it has none (Project.ensure_readme)
README_STARTER_HINT = "_Describe this project — what, why, and what you expect to see._"


def is_readme_starter(data) -> bool:
    """True if ``data`` (bytes or str) is the untouched starter README that
    ``ensure_readme`` writes (any project name, LF or CRLF line ends)."""
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    lines = [ln.rstrip() for ln in data.replace("\r\n", "\n").strip().split("\n")]
    return (len(lines) == 3 and lines[0].startswith("# ") and not lines[1]
            and lines[2] == README_STARTER_HINT)


def is_project(path: str) -> bool:
    return os.path.isfile(os.path.join(path, _META))


def unsafe_project_dir(path: str) -> str:
    """A reason string if `path` is a dangerous place to make a project — a
    filesystem/drive root, or a system or home ROOT whose git/backup/archive ops
    would scan a huge tree (a project must be its own dedicated folder). '' if it's
    fine. Guards against the '/home became a git repo' class of bug. Cross-platform."""
    ap = os.path.abspath(path)
    reason = (f"“{ap}” is a system or home folder. Pick a location and ferroDAC "
              "will make a dedicated project subfolder inside it.")
    if os.path.dirname(ap) == ap:                 # a filesystem / drive root ("/" or "C:\")
        return reason
    home = os.path.abspath(os.path.expanduser("~"))
    bad = {home, os.path.dirname(home)}           # home + the dir that holds all homes
    if os.name == "nt":
        drive = (os.environ.get("SystemDrive", "C:") + os.sep)
        bad |= {drive, os.path.join(drive, "Users"), os.environ.get("windir", ""),
                os.environ.get("ProgramFiles", ""),
                os.environ.get("ProgramFiles(x86)", "")}
    else:
        bad |= {"/home", "/root", "/usr", "/etc", "/var", "/tmp", "/opt", "/srv",
                "/mnt", "/media", "/boot", "/dev", "/proc", "/sys", "/bin", "/lib",
                "/Users", "/Applications", "/System", "/Library"}   # incl. macOS
    key = os.path.normcase(ap.rstrip("\\/")) or os.path.normcase(os.sep)
    badkeys = {os.path.normcase(os.path.abspath(b).rstrip("\\/"))
               for b in bad if b}
    return reason if key in badkeys else ""


class Project:
    """One project folder: `project.json` (meta) + layouts/ docs/ reports/."""

    is_hub = False                    # a LOCAL folder project (vs HubProject)
    #: a worker merges the hub's records into this folder (ui/recordintake.py) and keeps
    #: the version and the repository's address in project.json, so the file is right
    merged = False

    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        self.meta: dict = {}
        self._load()

    # -- identity / meta -----------------------------------------------------
    @property
    def id(self) -> str:
        return self.meta.get("id", "")

    @property
    def name(self) -> str:
        return self.meta.get("name") or os.path.basename(self.path)

    def rename(self, name: str) -> bool:
        """Rename the project (its display name; the folder is unchanged)."""
        name = (name or "").strip()
        if not name:
            return False
        self.set_meta(name=name)
        return True

    @property
    def description(self) -> str:
        return self.meta.get("description", "")

    @property
    def git_remote(self) -> str:
        """The project's shared git repo URL (synced via the hub record). The actual
        push/pull remote lives in .git/config; this is the indexed, shareable copy."""
        return self.meta.get("git_remote", "")

    def set_git_remote(self, url: str) -> None:
        from .projectgit import strip_credentials
        self.set_meta(git_remote=strip_credentials(url or ""))   # never persist a secret

    def _load(self) -> None:
        try:
            with open(os.path.join(self.path, _META), encoding="utf-8") as fh:
                self.meta = json.load(fh)
        except Exception:
            self.meta = {}
        if not isinstance(self.meta, dict):      # JSON, but not a project's: as broken as
            self.meta = {}                       # the rest, and it must not stop the start
        self._scrub_credentials()

    def _scrub_credentials(self) -> None:
        """Self-heal a project.json written before the leak fix: an old record's
        git_remote may embed a `user:token@` credential (a hub-wide token that got
        fanned out + zipped). Strip it in memory and rewrite the file — without
        bumping `modified` (a scrub isn't a user edit)."""
        from .projectgit import strip_credentials
        raw = self.meta.get("git_remote", "")
        clean = strip_credentials(raw)
        if raw and clean != raw:
            self.meta["git_remote"] = clean
            try:
                with project_lock(self.path).brief():
                    self.meta = self._meta_now()
                    put_file(self.file_path(_META), json_bytes(self.meta))
            except Exception:                    # noqa: BLE001 — best-effort scrub
                pass

    def save(self) -> None:
        """All of ``self.meta`` as the file: for a project made or rendered from a record
        just now. An edit goes through ``_change_meta``."""
        os.makedirs(self.path, exist_ok=True)
        self.meta["modified"] = _now()
        path = os.path.join(self.path, _META)
        tmp = path + ".tmp"                       # atomic write — a crash mid-write can't
        with open(tmp, "w", encoding="utf-8") as fh:   # truncate project.json (matches
            json.dump(self.meta, fh, indent=2)         # set_sources / global-tags siblings)
        os.replace(tmp, path)

    def _meta_now(self) -> dict:
        """project.json as it is now: a git merge may have changed it since it was read
        (a colleague's project name, bookmarks, campaign span …). Two keys are this
        machine's bookkeeping and stay as they are in memory: the version (set by the
        hub's records; a skipped record may have raised it in memory only) and git_remote
        (the hub's URL for this copy, never a pulled one). A file that cannot be read, or
        that names another project, leaves what is loaded.

        In a folder that records are merged into (``merged``) the file is right about the
        version, and about an address that is not known here yet."""
        try:
            doc = read_json(self.file_path(_META))
        except OSError:
            doc = {}
        if not doc or doc.get("id") != self.meta.get("id"):
            return copy.deepcopy(self.meta)
        for key in ("version", "git_remote"):
            if self.merged and (key == "version" or not self.meta.get(key)):
                continue
            if key in self.meta:
                doc[key] = self.meta[key]
            else:
                doc.pop(key, None)
        return doc

    def _change_meta(self, change) -> bool:
        """Save one edit: ``change(doc)`` gets project.json as it is now and touches only
        its own keys. The copy in memory may be older than a git merge: saved as a whole,
        it put the old name, bookmarks and span back, for every bench. False, and
        nothing written, when ``change`` returns False."""
        with project_lock(self.path).brief():
            doc = self._meta_now()
            if change(doc) is False:
                return False
            doc["modified"] = _now()
            os.makedirs(self.path, exist_ok=True)
            put_file(self.file_path(_META), json_bytes(doc))
            self.meta = doc
        return True

    def set_meta(self, **fields) -> None:
        self._change_meta(lambda doc: doc.update(fields))

    def change_file(self, rel: str, change) -> bool:
        """One edit of a typed file of the project, ``rel`` with "/" between folders:
        ``change(doc)`` gets the file as it is now and gives back the whole new document, or
        None to leave the file as it is (False is returned then). It may be called again, when
        somebody else has written the file in between. Raises what it raises, OSError when the
        file cannot be written (``layoutsave.StillChanging``: somebody else writes it again and
        again), and ValueError when it cannot be read or is no typed file."""
        from .layoutsave import replace_file        # (they import this module)
        from .sharedstate import classify, dump
        from .sharedstate.text import crlf, read
        kind, path = classify(rel), self.file_path(rel)
        if kind.schema is None:
            raise ValueError(f"{rel} is not a file with fields")
        if rel == _META:
            def edit(doc: dict):
                new = change(copy.deepcopy(doc))
                if new is None:
                    return False
                doc.clear()
                doc.update(new)
            return self._change_meta(edit)

        def make() -> tuple:
            with open(path, "rb") as fh:
                raw = fh.read()
            doc, why = read(raw)
            if doc is None:
                raise ValueError(f"{rel} cannot be read: {why}")
            new = change(doc)
            return (None, False) if new is None else (dump(kind, new, crlf=crlf(raw)), True)
        return replace_file(path, make, self.path)

    # -- folders (scanned; the folder IS the list) ---------------------------
    def subdir(self, name: str) -> str:
        d = os.path.join(self.path, name)
        os.makedirs(d, exist_ok=True)
        return d

    @property
    def layouts_dir(self) -> str:
        return self.subdir("layouts")

    def layouts(self) -> list:
        """Named layout files in layouts/ (without the .json) — scanned fresh."""
        try:
            return sorted(f[:-5] for f in os.listdir(self.layouts_dir)
                          if f.endswith(".json"))
        except FileNotFoundError:
            return []

    def layout_path(self, name: str) -> str:
        return os.path.join(self.layouts_dir, _safe(name) + ".json")

    def layout_panels(self, name: str) -> int:
        """How many panels a saved layout holds — parsed so the Explorer can show
        a layout's shape, not just its name. 0 if the file is missing/unparseable."""
        try:
            with open(self.layout_path(name), encoding="utf-8") as fh:
                return len(json.load(fh).get("layout", {}).get("panels", []))
        except Exception:
            return 0

    def delete_layout(self, name: str) -> None:
        with project_lock(self.path).brief():
            deleting(self.path, self.layout_path(name))
            try:
                os.remove(self.layout_path(name))
            except OSError:
                pass

    def rename_layout(self, old: str, new: str) -> bool:
        new = (new or "").strip()
        src, dst = self.layout_path(old), self.layout_path(new)
        with project_lock(self.path).brief():
            if not new or os.path.exists(dst) or not os.path.exists(src):
                return False
            deleting(self.path, src)
            os.rename(src, dst)
        return True

    def duplicate_layout(self, name: str) -> "str | None":
        """Copy a layout to a fresh unique name ('<name> copy'); returns the new name."""
        with project_lock(self.path).brief():
            if not os.path.exists(self.layout_path(name)):
                return None
            base, new, i = f"{name} copy", f"{name} copy", 2
            while os.path.exists(self.layout_path(new)):
                new = f"{base} {i}"; i += 1
            with open(self.layout_path(name), "rb") as fh:
                put_layout(self.layout_path(new), fh.read())
        return new

    @property
    def working_path(self) -> str:
        """The autosaved working layout for this project (the live dashboard)."""
        return self.file_path("working.json")

    # -- file boundary -------------------------------------------------------
    # The SINGLE place a project-relative path is resolved to a concrete location.
    # Everything that touches a project file should go through this (or the dir
    # accessors), never `project.path` directly — so a future backend (e.g. a git
    # working tree living elsewhere, DESIGN §8.2) swaps HERE, not across the app.
    def file_path(self, relpath: str) -> str:
        return os.path.join(self.path, relpath)

    @property
    def readme_path(self) -> str:
        return self.file_path("README.md")

    def ensure_readme(self) -> str | None:
        """The README path, writing a starter if it's missing. Returns the path, or
        None if it couldn't be created."""
        path = self.readme_path
        if not os.path.exists(path):
            try:
                os.makedirs(self.path, exist_ok=True)
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(f"# {self.name}\n\n{README_STARTER_HINT}\n")
            except Exception:                        # noqa: BLE001
                pass
        return path if os.path.exists(path) else None

    def doc_room_relpath(self, path: str) -> str | None:
        """The collaboration room relpath for the doc at `path` — the part after
        ``"<project_id>::"`` in its hub doc_id — or None if it has no room.

        Every doc gets its OWN room (the doc view writes the room's text into the
        file it has open, so a shared room would overwrite one doc with another):
        - the root README → ``"README.md"`` (the historic id; hubs keep its
          baseline under ``docs/README.md``);
        - a .md/.markdown/.txt file under ``docs/`` → its path relative to docs/,
          '/'-separated (``"sub/x.md"``).
        None for ``docs/README.md`` (the hub stores the root README's room there,
        so it would share it — any letter case, for case-insensitive hubs), files
        outside this project's docs/, other extensions, and paths the hub refuses
        (a segment starting with '.', or a backslash in a name)."""
        if not path:
            return None
        real = os.path.realpath(path)
        key = os.path.normcase(real)
        if key == os.path.normcase(os.path.realpath(self.readme_path)):
            return "README.md"
        if os.path.splitext(real)[1].lower() not in (".md", ".markdown", ".txt"):
            return None
        docs = os.path.realpath(os.path.join(self.path, "docs"))   # don't create on a read
        dkey = os.path.normcase(docs)
        try:
            if key == dkey or os.path.commonpath([dkey, key]) != dkey:
                return None
        except ValueError:                           # different drives (Windows)
            return None
        # rel from the NON-normcased path, so a Windows client sends the same case
        # as a Linux one (normcase lowercases on Windows)
        rel = os.path.relpath(real, docs).replace(os.sep, "/")
        if rel.lower() == "readme.md" or any(
                s.startswith(".") or "\\" in s for s in rel.split("/")):
            return None
        return rel

    # -- curated source selection (a LENS over the catalog, not new data) ----
    @property
    def sources_path(self) -> str:
        return os.path.join(self.path, "sources.json")

    def sources(self) -> list:
        """The project's curated channels: [{key, label?, notes?}, …]. Each maps
        to a catalog source; the selection just filters the Sources view."""
        try:
            with open(self.sources_path, encoding="utf-8") as fh:
                return json.load(fh).get("sources", [])
        except Exception:
            return []

    def source_keys(self) -> set:
        return {s.get("key") if isinstance(s, dict) else s for s in self.sources()}

    def set_sources(self, sources: list, keep: bool = True) -> None:
        """Make ``sources`` the project's curated channels. What else the file holds
        stays: an open question of a merge (``_conflicts``), a later version's keys, and
        what a channel's entry says beyond what ``sources`` says about it. ``keep``
        False: the file holds the list and nothing else, as the hub writes the folders
        it makes from records."""
        self._change_sources(lambda _now: sources, keep)

    def curate(self, add=(), remove=()) -> None:
        """List the channels ``add`` as well and ``remove`` no more, in the list as it is
        now: what a colleague curated meanwhile stays."""
        def key(s):
            return s.get("key") if isinstance(s, dict) else s

        def change(now):
            have = {key(s) for s in now}
            return ([s for s in now if key(s) not in remove]
                    + [{"key": k} for k in add if k not in have])
        self._change_sources(change)

    def _change_sources(self, change, keep: bool = True) -> None:
        try:
            with project_lock(self.path).brief():
                doc = read_json(self.sources_path) if keep else {}
                now = doc.get("sources")
                now = now if isinstance(now, list) else []
                had = {str(s.get("key")): s for s in now if isinstance(s, dict)}
                doc["sources"] = [{**had.get(str(s.get("key")), {}), **s}
                                  if isinstance(s, dict) else s for s in change(now)]
                put_file(self.sources_path, json_bytes(doc))
        except OSError as exc:
            logging.getLogger("ferrodac").warning(
                "project %s: could not save the curated channels: %s", self.name, exc)

    # -- display names: the project's relabel of its channels ------------------
    @property
    def source_names_path(self) -> str:
        return os.path.join(self.path, "source_names.json")

    def source_names(self) -> dict:
        """key -> the display name this project gives a channel ({} when none). A
        RELABEL only: data, tags and routes stay keyed by the source key, so a name
        can change without touching history. Its own file, not part of the hub
        record (apply_record never writes it, so a hub echo cannot wipe it); it
        reaches collaborators with the folder (the git sync, DESIGN §8.2)."""
        try:
            with open(self.source_names_path, encoding="utf-8") as fh:
                names = json.load(fh).get("names", {})
        except (OSError, ValueError, AttributeError):   # absent, unreadable, not JSON
            return {}                                     # or JSON that is not an object
        if not isinstance(names, dict):
            return {}
        return {str(k): v.strip() for k, v in names.items()
                if isinstance(v, str) and v.strip()}

    def set_source_name(self, key: str, name: str) -> dict:
        """Give channel ``key`` the display name ``name``; blank = back to the name
        the device gives it. Returns the names in force afterwards. The file goes when
        nothing is left in it, so an unused project stays as it was; an open question
        of a merge (``_conflicts``) and what a later version wrote count and stay."""
        name = (name or "").strip()
        try:
            with project_lock(self.path).brief():
                doc = read_json(self.source_names_path)
                was = doc.get("names")
                names = dict(was) if isinstance(was, dict) else {}
                names.pop(key, None)
                if name:
                    names[key] = name
                doc["names"] = names
                if names or len(doc) > 1:
                    put_file(self.source_names_path, json_bytes(doc, sort_keys=True))
                elif os.path.exists(self.source_names_path):
                    deleting(self.path, self.source_names_path)
                    os.remove(self.source_names_path)
        except OSError as exc:
            logging.getLogger("ferrodac").warning(
                "project %s: could not save the channel names: %s", self.name, exc)
        return self.source_names()

    @property
    def reports_dir(self) -> str:
        return self.subdir("reports")

    def recordings(self) -> list:
        """Recorded spans filed under this project — `reports/<run>/` bundles, each
        identified by its `manifest.json`. Parsed (span, #sources, #tags) so the
        Explorer can show them as cards WITHOUT re-reading the data; scanned fresh,
        newest first. The folder IS the list (no mirrored index)."""
        out = []
        reports = os.path.join(self.path, "reports")     # don't create on a read
        try:
            names = os.listdir(reports)
        except FileNotFoundError:
            return out
        for name in names:
            d = os.path.join(reports, name)
            man = os.path.join(d, "manifest.json")
            if not os.path.isfile(man):
                continue
            try:
                with open(man, encoding="utf-8") as fh:
                    m = json.load(fh)
            except Exception:
                m = {}
            out.append({
                "name": name,
                "path": d,
                "t0": m.get("t0"),
                "t1": m.get("t1"),
                "sources": len(m.get("sources", [])),
                "tags": m.get("tags", 0),
                "exported_at": m.get("exported_at", ""),
            })
        out.sort(key=lambda r: r.get("exported_at") or r["name"], reverse=True)
        return out

    # -- docs (reference files dropped in docs/) -----------------------------
    @property
    def docs_dir(self) -> str:
        return self.subdir("docs")

    # -- media (photos/clips; DESIGN §9 — the tag substrate holds the
    #    timestamped references, kind="media", payload.file relative to here) --
    @property
    def media_dir(self) -> str:
        return self.subdir("media")

    def docs(self) -> list:
        """Reference files in docs/ (datasheets, notes, protocols, plots) — shown
        as cards so you can reopen them. Scanned fresh; the folder IS the list."""
        out = []
        docs = os.path.join(self.path, "docs")           # don't create on a read
        try:
            names = sorted(os.listdir(docs))
        except FileNotFoundError:
            return out
        for name in names:
            p = os.path.join(docs, name)
            if os.path.isfile(p):
                out.append({"name": name, "path": p,
                            "ext": os.path.splitext(name)[1].lstrip(".").lower()})
        return out

    def import_doc(self, src: str) -> str:
        """Copy an external file into docs/ (a reference attachment); returns the
        destination path. The folder stays the source of truth."""
        import shutil
        dest = os.path.join(self.docs_dir, os.path.basename(src))
        shutil.copy2(src, dest)
        return dest

    def delete_doc(self, name: str) -> None:
        deleting(self.path, os.path.join(self.docs_dir, name))
        try:
            os.remove(os.path.join(self.docs_dir, name))
        except OSError:
            pass

    def rename_doc(self, old: str, new: str) -> bool:
        new = (new or "").strip()
        src = os.path.join(self.docs_dir, old)
        dst = os.path.join(self.docs_dir, new)
        if not new or os.path.exists(dst) or not os.path.exists(src):
            return False
        deleting(self.path, src)
        os.rename(src, dst)
        return True

    def delete_recording(self, path: str) -> None:
        """Delete a recording's report folder — only within this project's reports/."""
        import shutil
        rd = os.path.abspath(self.reports_dir)
        ap = os.path.abspath(path)
        if ap.startswith(rd + os.sep) and os.path.isdir(ap):
            deleting(self.path, ap)
            shutil.rmtree(ap, ignore_errors=True)

    # -- favourites: saved time-windows (bookmarks) — a nav aid, in the meta --
    def windows(self) -> list:
        """Saved time-windows: [{name, t0, t1}, …]. A bookmark for an interesting
        span so you can jump back to it without re-finding it on the timeline."""
        return list((self.meta.get("favorites") or {}).get("windows") or [])

    def _change_windows(self, change) -> bool:
        """Save ``change(windows)``, the bookmarks as they are now → as they shall be
        (None: nothing to save)."""
        def edit(doc):
            fav = doc.setdefault("favorites", {})
            fav["windows"] = change(list(fav.get("windows") or []))
            return fav["windows"] is not None
        return self._change_meta(edit)

    def add_window(self, name: str, t0: float, t1: float) -> None:
        self._change_windows(lambda wins: [w for w in wins if w.get("name") != name]
                             + [{"name": name, "t0": float(t0), "t1": float(t1)}])

    def remove_window(self, name: str) -> None:
        self._change_windows(lambda wins: [w for w in wins if w.get("name") != name])

    def rename_window(self, old: str, new: str) -> bool:
        new = (new or "").strip()

        def change(wins):
            names = [w.get("name") for w in wins]
            if not new or new in names or old not in names:
                return None
            wins[names.index(old)]["name"] = new
            return wins
        return self._change_windows(change)

    # -- campaign span: WHEN this project's measurements happened (DESIGN §8.3) --
    # A project is a lens over the global store; the span says which stretch of
    # that store is this experiment, so a project opened years later still knows
    # when it happened. t1 is None while the campaign is open (ongoing).
    @property
    def span(self) -> tuple:
        """(t0, t1) in epoch seconds; t1 None = open; (None, None) = never set (a
        project from before this field). A stored value that is not a time
        (:func:`span_time`: inf, 1e20, milliseconds…) reads as unset, so a file
        written before the check heals itself."""
        sp = self.meta.get("span") or {}
        if not isinstance(sp, dict):
            return (None, None)
        t0 = span_time(sp.get("t0")) if sp.get("t0") else None
        if t0 is None:
            return (None, None)
        t1 = span_time(sp.get("t1")) if sp.get("t1") else None
        return (t0, t1)

    @property
    def span_text(self) -> str:
        return span_text(*self.span)

    def set_span(self, t0, t1=None) -> bool:
        """Set the campaign span; t1 None (or 0) keeps it open. A reversed pair is
        swapped. False (unchanged, nothing saved) when t0 is not a time, or t1 is
        given and is not one (:func:`span_time`)."""
        a = span_time(t0)
        if a is None:
            return False
        b = None
        if t1:
            b = span_time(t1)
            if b is None:
                return False
            if b < a:
                a, b = b, a
        self.set_meta(span={"t0": a, "t1": b})
        return True

    def close_span(self, t=None) -> bool:
        """End the campaign at `t` (default now). False if no span is set."""
        with project_lock(self.path).brief():
            self.meta = self._meta_now()
            t0, _t1 = self.span
            if t0 is None:
                return False
            return self.set_span(t0, float(t) if t else time.time())

    @property
    def version(self) -> int:
        return int(self.meta.get("version", 1))

    # -- portable record (folder <-> wire, for hub sync) ---------------------
    # A plain proto-shaped dict of the SHAREABLE content (meta + lens + bookmarks
    # + named-layout blobs). Proto-free on purpose: the hub/client convert
    # dict<->pb.Project, but the FOLDER stays the source of truth either side — so
    # a hub project is the same mountable layout as a local one (DESIGN §8.1).
    def to_record(self) -> dict:
        layouts = {}
        for name in self.layouts():
            try:
                with open(self.layout_path(name), encoding="utf-8") as fh:
                    layouts[name] = fh.read()
            except Exception:                        # noqa: BLE001  unreadable → skip
                pass
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "created": self.meta.get("created", ""),
            "modified": self.meta.get("modified", ""),
            "origin_id": self.meta.get("origin_id", ""),
            "version": self.version,
            "deleted": False,
            "git_remote": self.git_remote,           # §8.2: the hub indexes the repo URL
            "sources": list(self.source_keys()),
            "windows": [{"name": w.get("name", ""),
                         "t0": float(w.get("t0") or 0.0),
                         "t1": float(w.get("t1") or 0.0)} for w in self.windows()],
            "layouts": layouts,
            "span_t0": float(self.span[0] or 0.0),
            "span_t1": float(self.span[1] or 0.0),
        }

    def apply_record(self, rec: dict) -> None:
        """Materialise a record into THIS folder (creating it) — meta, the channel
        lens, bookmarks and the named-layout files. Used by the hub to write a
        published project as a real, mountable project folder."""
        os.makedirs(self.path, exist_ok=True)
        self.meta.setdefault("ferrodac_project", PROJECT_VERSION)
        self.meta["id"] = rec.get("id") or self.meta.get("id") or str(uuid.uuid4())
        self.meta["name"] = rec.get("name") or self.meta.get("name") or "project"
        self.meta["description"] = rec.get("description", "")
        self.meta["origin_id"] = rec.get("origin_id", "")
        self.meta["version"] = int(rec.get("version", 1))
        self.meta["git_remote"] = rec.get("git_remote", "")    # the shared repo URL
        if rec.get("created"):
            self.meta["created"] = rec["created"]
        self.meta.setdefault("favorites", {})["windows"] = [
            {"name": w.get("name", ""), "t0": w.get("t0"), "t1": w.get("t1")}
            for w in (rec.get("windows") or [])]
        self.set_sources([{"key": k} for k in (rec.get("sources") or [])],
                         keep=self.is_hub)           # (a client's copy; the hub's own is not)
        # the campaign span: a record that carries one sets it (t1 absent/0 = open);
        # a record from before the field (an older hub re-echoing this project)
        # has no span_t0 and leaves the local span alone rather than wiping it
        # A span value that is not a time (span_time) is ignored, not stored: the
        # whole span is left as it was rather than half-applied.
        if rec.get("span_t0"):
            t0 = span_time(rec["span_t0"])
            t1 = span_time(rec["span_t1"]) if rec.get("span_t1") else 0.0
            if t0 is None or t1 is None:
                logging.getLogger("ferrodac").warning(
                    "project %s: ignoring a campaign span that is not a time "
                    "(span_t0=%r, span_t1=%r)", self.meta.get("id"),
                    rec.get("span_t0"), rec.get("span_t1"))
            else:
                if t1 and t1 < t0:
                    t0, t1 = t1, t0
                self.meta["span"] = {"t0": t0, "t1": t1 or None}
        self.save()                                  # project.json (meta)
        # named layouts → layouts/*.json; drop any the record no longer carries
        wanted = rec.get("layouts") or {}
        keep = {_safe(n) for n in wanted}
        for stale in self.layouts():
            if _safe(stale) not in keep:
                deleting(self.path, self.layout_path(stale))    # (the hub's copy has no git)
                try:
                    os.remove(self.layout_path(stale))
                except OSError:
                    pass
        for name, blob in wanted.items():
            try:
                self._write_layout(name, blob)
            except Exception:                        # noqa: BLE001
                pass

    def _write_layout(self, name: str, blob: str) -> None:
        """One named layout of a record → its file (``apply_record``). In place, as
        the hub writes its project folders, which nothing commits while it writes;
        a client's copy is a git clone and writes it whole (``HubProject``)."""
        with open(self.layout_path(name), "w", encoding="utf-8") as fh:
            fh.write(blob)

    # -- creation ------------------------------------------------------------
    @classmethod
    def create(cls, path: str, name: str, description: str = "") -> "Project":
        reason = unsafe_project_dir(path)            # never make a repo at a system root
        if reason:
            raise ValueError(reason)
        os.makedirs(path, exist_ok=True)
        p = cls(path)
        p.meta = {
            "ferrodac_project": PROJECT_VERSION,
            "id": str(uuid.uuid4()),
            "name": name,
            "description": description,
            "created": _now(),
            "favorites": {"sources": [], "windows": []},
            "filters": {},
            "span": {"t0": time.time(), "t1": None},   # the campaign opens now
        }
        for d in _SUBDIRS:
            os.makedirs(os.path.join(path, d), exist_ok=True)
        p.save()
        return p


def record_changes(ours: dict, theirs: dict) -> list:
    """What applying the hub record ``theirs`` would change of a copy whose record is
    ``ours`` — the user content ``apply_record`` overwrites, named for a person
    ("name", "channels", "layout “X”" …); [] when applying it changes nothing. A
    layout only ``theirs`` has is no loss (it is added) and is not named; the hub's
    bookkeeping (version, modified, git_remote, origin_id) is not compared."""
    def wins(r):
        out = []
        for w in r.get("windows") or []:
            try:
                out.append((str(w.get("name", "")), float(w.get("t0") or 0.0),
                            float(w.get("t1") or 0.0)))
            except (TypeError, ValueError, AttributeError):
                out.append((repr(w), 0.0, 0.0))
        return sorted(out)

    def span(r):
        try:
            return (float(r.get("span_t0") or 0.0), float(r.get("span_t1") or 0.0))
        except (TypeError, ValueError):
            return (0.0, 0.0)

    out = []
    if (theirs.get("name") or ours.get("name")) != ours.get("name"):
        out.append("name")
    if (theirs.get("description") or "") != (ours.get("description") or ""):
        out.append("description")
    if (sorted(map(str, theirs.get("sources") or []))
            != sorted(map(str, ours.get("sources") or []))):
        out.append("channels")
    if wins(theirs) != wins(ours):
        out.append("bookmarks")
    if theirs.get("span_t0") and span(theirs) != span(ours):
        out.append("campaign")
    other = theirs.get("layouts") or {}
    for name, blob in sorted((ours.get("layouts") or {}).items()):
        if other.get(name) != blob:
            out.append(f"layout “{name}”")
    return out


def record_news(last: dict, rec: dict) -> list:
    """What hub record ``rec`` holds that the record ``last`` did not: the user
    content ``record_changes`` compares, plus a layout only ``rec`` lists; [] when
    ``rec`` brings nothing new. ``git_remote`` and the hub's bookkeeping (version,
    modified, origin_id) are not compared."""
    known = set(last.get("layouts") or {})
    return record_changes(last, rec) + [
        f"layout “{name}”" for name in sorted(rec.get("layouts") or {})
        if name not in known]


def canonical_layout(layout) -> "str | None":
    """A dashboard layout (``export_layout``) as one canonical string — sorted
    keys, no whitespace — WITHOUT what is derived from this machine's window: a
    group panel's Qt dock-arrangement blob (``state["dock"]``, pixel sizes that
    follow the window). The session file's ``devices`` and ``dock`` sit outside
    the layout and are per machine anyway. None when it does not serialise."""
    if not isinstance(layout, dict):
        return None
    panels = []
    for entry in layout.get("panels") or []:
        st = entry.get("state") if isinstance(entry, dict) else None
        if isinstance(st, dict) and "dock" in st:
            entry = {**entry, "state": {k: v for k, v in st.items() if k != "dock"}}
        panels.append(entry)
    try:
        return json.dumps({**layout, "panels": panels}, sort_keys=True,
                          separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return None


def _shared_layout(text: str):
    """A named layout file's shared content: the canonical layout of its session
    JSON (``canonical_layout``; its devices and window state are this machine's),
    else the text itself, line endings aside (a text-mode write on Windows turns
    the record's \n into \r\n). Never raises: a file that is JSON but not a
    layout ``canonical_layout`` reads (``"panels": 5``, a hand edit or a foreign
    tool's; nesting too deep to parse) is compared as text."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict) and isinstance(data.get("layout"), dict):
        try:
            key = canonical_layout(data["layout"])
        except (TypeError, ValueError, RecursionError):
            key = None                               # not a layout it reads: as text
        if key is not None:
            return ("layout", key)
    return ("text", text.replace("\r\n", "\n"))


def _same_layout(raw: bytes, blob) -> bool:
    """Whether a layout file (its bytes) holds the shared content of ``blob``."""
    if not isinstance(blob, str):
        return False
    return _shared_layout(raw.decode("utf-8", "replace")) == _shared_layout(blob)


class HubProject(Project):
    """A project that lives on the HUB. The folder here is a local CACHE — a
    render of the hub's authoritative record (written by apply_record; the hub
    wins), applied once per version: a re-sent record leaves the git edits made
    since alone (``ProjectManager.apply_hub_record``). Edits publish a new RECORD
    (LWW by version). `is_hub` lets the UI badge it and the app republish on change.
    The folder is also a complete local copy: it stays listed, openable and
    editable while the hub is not connected (DESIGN §20.1). An edit made then is
    noted next to the folder (``ProjectManager.bump_hub``): its record goes up when
    the hub lists the project again, unless the hub changed it meanwhile — then the
    hub's version wins and ours is kept in the project history (HubController).

    `bump()` raises the version and returns the record to publish — the app calls
    it after a local edit (curate/bookmark/layout) to push the change up."""

    is_hub = True

    def _write_layout(self, name: str, blob: str) -> None:
        """A record's layout, whole or not at all: records are applied on the GUI
        thread while the project's git sync may be committing this folder on its
        worker. Truncated and rewritten in place, the file was committed empty or
        cut off when git read it in between, and a file over 32 KB (git maps it)
        killed that git, whose index.lock then blocked the project's history for a
        quarter of an hour. A file that holds these bytes already is left alone: a
        record that only renames the project must not look like an edit of every
        layout to a merge (DESIGN §8.2, "Written during a sync")."""
        raw = blob.replace("\n", os.linesep).encode("utf-8")   # as text mode writes it
        put_layout(self.layout_path(name), raw)

    def bump(self) -> dict:
        self.set_meta(version=self.version + 1)
        return self.to_record()


class ProjectManager:
    """Tracks a REGISTRY of project folders (each may live anywhere on disk) and
    the active one. The registry — a list of folder paths + the active id — is the
    local JSON `registry_path`; the project *contents* live in those folders.

    Qt-free: the app drives the folder picker; this create-or-adopts a folder and
    records it. (Earlier 'scan one root' is gone — projects aren't confined to a
    single parent.)

    The Lab (the reserved id ``ferrodac-lab``, ``core.reserved``) belongs to a newer
    ferroDAC. Its hub record is applied and its cache folder (or a registered
    clone) kept exactly as today, so nothing is lost, but it is never listed
    (``projects``; the navigator shows ``reserved_projects`` as "Lab (needs a newer
    ferroDAC)"), resolved (``get``), activated (``set_active``, the startup restore,
    the pending landing), adopted (``track``), shared or republished."""

    DEFAULT_NAME = "Default"
    # client-local notes kept NEXT TO a hub project's cache folder (never inside it,
    # so never in its files or history; a dot is not a safe id, so never adopted):
    OFFLINE_NOTE = ".offline"   # {"base": N}: edits made with no hub link, on top of
    #                             the hub's version N — the hub has not received them
    HIDDEN_NOTE = ".hidden"     # deleted on the hub, or removed here: not listed again
    #                             until a hub lists the project (its folder is kept)
    APPLIED_NOTE = ".applied"   # {"version": N, "at": t, "record": {…}}: the last hub
    #                             record this copy took in (``applied_record``);
    #                             version 0 = none since the app's own optimistic apply
    # The applied note is a contract across app versions (a rollback reads what a later
    # version wrote): "version" an int; "record" the hub's record exactly as received,
    # every field (1.4.1 compares its content to skip a re-send: a shortened record
    # would make it re-apply, and revert, at every snapshot); version 0 with an empty
    # record = the app's own optimistic apply. Later versions keep writing that form.

    def __init__(self, registry_path: str, hub_cache_dir: str = None):
        self.registry_path = os.path.abspath(registry_path)
        self._by_id: dict = {}        # id -> Project (LOCAL folder projects)
        self._hub_by_id: dict = {}    # id -> HubProject (synced from the hub, cached)
        self._hub_live: set = set()   # ids the connected hub delivered (since the link)
        self._hub_cache = os.path.abspath(hub_cache_dir) if hub_cache_dir else \
            os.path.join(os.path.dirname(self.registry_path) or ".", "hub_cache")
        self._active: str = ""
        self._pending_active: str = ""   # a persisted-active id not resolvable at cold start —
        #                                  typically a hub project synced only AFTER connect;
        #                                  kept so the app can land on it once it materialises.
        self._gone_active = None         # the active project that just left the workspace
        #                                  (take_gone_active): the app saves its session
        #                                  into its (kept) folder and lands elsewhere
        self._kept_layouts: dict = {}    # id -> layouts the last apply kept (kept_layouts)
        self._lab_was_active = False     # the registry remembered the Lab as active
        #                                  (take_lab_was_active): never restored, said
        self._load_registry()

    # -- registry (the tracked-folder list) ----------------------------------
    def _load_registry(self) -> None:
        paths, active = [], ""
        try:
            with open(self.registry_path, encoding="utf-8") as fh:
                reg = json.load(fh)
            paths, active = reg.get("projects", []), reg.get("active", "")
        except Exception:
            pass
        self._by_id = {}
        for p in paths:
            if unsafe_project_dir(p):                # auto-heal a bad registry entry —
                logging.getLogger("ferrodac").warning(   # a project pointed at a system
                    "dropping project registered at an unsafe path: %s", p)  # /home root
                continue
            if is_project(p):                        # silently drop moved/deleted ones
                proj = Project(p)
                if proj.id:
                    self._by_id[proj.id] = proj
        self._adopt_hub_cache()                      # hub projects cached here: offline
        known = set(self._by_id) | set(self._hub_by_id)
        # the Lab is never restored as the active project (a 1.4.0 bench could open
        # it), nor awaited: the app lands on a project of its own instead, and says so
        # (take_lab_was_active) — work saved in the Lab's folder must not look lost
        lab = is_reserved_project_id(active)
        self._lab_was_active = lab
        self._active = active if (active in known and not lab) else ""
        # A persisted-active id we can't resolve yet (a hub project not synced at cold start)
        # is REMEMBERED, not discarded — so once the hub delivers it the app can land on it.
        self._pending_active = (active if (active and active not in known and not lab)
                                else "")

    def _adopt_hub_cache(self) -> None:
        """List every hub project already cached here (``hub_cache/<id>/project.json``)
        as an OFFLINE hub project: its folder is a complete local copy (DESIGN §20.1),
        so it opens and edits with no hub — edits are git commits, and its record
        goes up when the hub delivers the project again (an older hub version is
        answered with ours). Read-only: nothing in the folder is written. A folder
        whose name is not a safe id, that resolves outside the cache (a symlink),
        whose project.json names another id, that is already known, or that is
        hidden (deleted on the hub, or removed here: ``HIDDEN_NOTE``) is skipped."""
        try:
            names = sorted(os.listdir(self._hub_cache))
        except OSError:
            return                                   # no cache yet
        for name in names:
            if name in self._hub_by_id or not is_safe_id(name):
                continue
            if os.path.lexists(self._note_path(name, self.HIDDEN_NOTE)):
                continue
            folder = contained(self._hub_cache, name)
            if folder is None or not is_project(folder):
                continue
            p = HubProject(folder)
            if p.id == name:
                self._hub_by_id[name] = p

    def _save_registry(self) -> None:
        reg = {"projects": [p.path for p in self._by_id.values()],
               # keep remembering an unresolved hub active id across restarts (don't let a
               # local display-fallback overwrite it) until it's resolved or explicitly changed
               "active": self._pending_active or self._active}
        try:
            os.makedirs(os.path.dirname(self.registry_path) or ".", exist_ok=True)
            tmp = self.registry_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(reg, fh, indent=2)
            os.replace(tmp, self.registry_path)      # atomic
        except Exception:                            # noqa: BLE001 — kept in memory
            report(logging.getLogger("ferrodac"), "project registry save",
                   key=self.registry_path)

    reload = _load_registry                          # re-read the registry from disk

    # -- queries (LOCAL + HUB merged) ----------------------------------------
    def projects(self) -> list:
        # a LOCAL working copy hides the hub CACHE of the same id (you cloned it →
        # it's your checkout now; the hub entry is just the shared index). §8.2.
        # The Lab is never listed here (reserved_projects).
        local = [p for pid, p in self._by_id.items() if not is_reserved_project_id(pid)]
        hub = [p for pid, p in self._hub_by_id.items()
               if pid not in self._by_id and not is_reserved_project_id(pid)]
        return sorted(local + hub, key=lambda p: p.name.lower())

    def reserved_projects(self) -> list:
        """The copies held here of projects a newer ferroDAC owns (the Lab): its
        hub cache folder or a registered clone (the clone hides the cache, as in
        ``projects``). Listed by the navigator as "Lab (needs a newer ferroDAC)";
        never opened, changed or synced on this version."""
        out = {pid: p for pid, p in self._hub_by_id.items() if is_reserved_project_id(pid)}
        out.update((pid, p) for pid, p in self._by_id.items()
                   if is_reserved_project_id(pid))
        return [out[pid] for pid in sorted(out)]

    def get(self, pid: str):
        """The project ``pid`` (a local folder first, else its hub copy), or None.
        None for the Lab too: this version never opens or changes it."""
        if is_reserved_project_id(pid):
            return None
        return self._by_id.get(pid) or self._hub_by_id.get(pid)

    def hub_git_remote(self, pid: str) -> str:
        """The git_remote the hub assigned to a project (on its ☁ record), or ""."""
        hp = self._hub_by_id.get(pid)
        return getattr(hp, "git_remote", "") if hp is not None else ""

    def is_on_hub(self, pid: str) -> bool:
        """True if this project is shared on the hub and the hub has delivered it
        since the link came up — whether the active copy is the ☁ cache OR a LOCAL
        working copy (a clone) of the same id (collab- and git-sync-eligible).
        False for an OFFLINE hub project: one listed from its cache folder (at
        startup, or after a Disconnect) that the hub has not delivered (yet)."""
        return pid in self._hub_live and pid in self._hub_by_id

    def hub_copy(self, pid: str):
        """The ☁ copy of ``pid`` (its HubProject, cache folder) — even where a LOCAL
        working copy of the same id hides it (``get`` returns that one) — or None."""
        return self._hub_by_id.get(pid)

    # -- a hub project whose records a worker merges (ui/recordintake.py) ----------
    def hub_folder(self, pid: str) -> "str | None":
        """Where the ☁ copy of ``pid`` is kept, whether there is one or not. None for an
        id that is not safe, or a folder that is a link out of the cache."""
        return contained(self._hub_cache, pid) if is_safe_id(pid) else None

    def took_in(self, pid: str, git_remote: str = "", listed: bool = False):
        """The worker is done with ``pid``'s folder for now: read project.json again.
        ``git_remote``: the address the hub has for it, for a folder that has none (a
        pulled project.json of a 1.4.0 comes without). ``listed``: the hub has sent the
        project over the link that is up now, so it is not hidden any more, and listed if
        it was not. Returns the ☁ copy, None when there is none."""
        p = self._hub_by_id.get(pid)
        if p is None:
            folder = self.hub_folder(pid) if listed else None
            p = HubProject(folder) if folder and is_project(folder) else None
            if p is None or p.id != pid:
                return None
            self._hub_by_id[pid] = p
        p.merged = True
        known = p.meta.pop("git_remote", "")
        p.meta = p._meta_now()
        if not p.meta.get("git_remote"):
            p.meta["git_remote"] = git_remote or known
        if listed:
            self._drop_note(pid, self.HIDDEN_NOTE)
            self._hub_live.add(pid)
        return p

    # -- client-local notes next to a hub project's cache folder ------------------
    def _note_path(self, pid: str, kind: str) -> str:
        return os.path.join(self._hub_cache, pid + kind)

    def _write_note(self, pid: str, kind: str, data: dict) -> None:
        path = self._note_path(pid, kind)
        try:
            os.makedirs(self._hub_cache, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, path)                    # atomic
        except (OSError, TypeError, ValueError):     # (a record value JSON cannot hold)
            report(logging.getLogger("ferrodac"), "hub project note save", key=path)

    def _drop_note(self, pid: str, kind: str) -> None:
        try:
            os.remove(self._note_path(pid, kind))
        except FileNotFoundError:
            pass
        except OSError:
            report(logging.getLogger("ferrodac"), "hub project note remove",
                   key=self._note_path(pid, kind))

    def offline_base(self, pid: str):
        """The hub version this copy's OFFLINE edits started from (``OFFLINE_NOTE``):
        edits made with no hub link, which the hub has not received. None when
        there are none."""
        try:
            with open(self._note_path(pid, self.OFFLINE_NOTE), encoding="utf-8") as fh:
                return int(json.load(fh).get("base") or 0)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, AttributeError):
            return 0                                 # unreadable: edits, base unknown

    def applied_record(self, pid: str):
        """The last hub record this machine took in for ``pid`` (``APPLIED_NOTE``,
        kept beside the cache folder, never in its files or history):
        ``(version, record)``. Version 0 with an empty record after the app's own
        optimistic apply (``apply_hub_record(optimistic=True)``). None when there is
        no note — nothing was taken in since notes exist (the first contact after an
        upgrade from 1.4.0) — or it cannot be read (an unreadable note is absent)."""
        path = self._note_path(pid, self.APPLIED_NOTE)
        try:
            with open(path, encoding="utf-8") as fh:
                note = json.load(fh)
            version = int(note.get("version") or 0)
            rec = note.get("record", {})
            if (not isinstance(rec, dict)
                    or not isinstance(rec.get("layouts") or {}, dict)
                    or not isinstance(rec.get("sources") or [], list)
                    or not isinstance(rec.get("windows") or [], list)):
                raise TypeError("the note's record is not a record")
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, AttributeError, RecursionError):
            report(logging.getLogger("ferrodac"), "hub project applied-note read",
                   key=path)
            return None
        return version, rec

    def _note_applied(self, pid: str, rec: dict) -> None:
        self._write_note(pid, self.APPLIED_NOTE,
                         {"version": int(rec.get("version") or 1), "at": time.time(),
                          "record": rec})

    def _taken_in(self, cur, rec: dict, note) -> str:
        """How hub record ``rec`` (not older than the copy ``cur``) is taken in:
        "apply" it, "skip" it (nothing in it is new here), or take its "git_remote"
        alone. The hub re-sends every record at each (re)connect, at the version
        this machine last took in; applying it again would put the record's
        project.json, sources.json and layouts back over the git edits made since —
        a colleague's chart name (bug #20) — and the git sync would then push that
        revert to everyone.

        - Newer than the last record taken in (``note``, ``applied_record``) →
          "apply" (its version wins, as ever).
        - At or below that version: "skip" when ``record_news`` finds nothing new
          against that record and its git_remote is the same. A git_remote the hub
          set at the same version → "git_remote": the deployed hub re-sends the
          Gitea URL it made at the SAME version (the create/share echo, and
          ``_late_git_remote`` when Gitea answers after 8 s), so a version-only rule
          would leave the project without sync for good. Other news at the same
          version (the hub changed the project) → "apply".
        - No note (the first contact after an upgrade, or the note is unreadable):
          a version newer than the copy's → "apply"; the copy's own version → its
          content stays (1.4.0 re-applied that record at every connect, so what
          differs from it came by git since), and a git_remote that differs from
          the copy's is taken.
        - An empty git_remote here always takes the hub's. An EMPTY one from the
          hub is never taken at the same version: to the hub too "" means "no URL
          known" (a hub without Gitea, a stale one), and blanking the URL here
          would stop the project's git sync."""
        version = int(rec.get("version") or 1)
        theirs = rec.get("git_remote") or ""
        if note is None:
            if version > cur.version:
                return "apply"
            ref = cur.git_remote
        else:
            if version > note[0] or record_news(note[1], rec):
                return "apply"
            ref = note[1].get("git_remote") or ""
        if theirs and (theirs != ref or not cur.git_remote):
            return "git_remote"
        return "skip"

    @staticmethod
    def _reread_meta(p) -> None:
        """Read copy ``p``'s project.json into ``p.meta`` again (``_meta_now``: with this
        machine's version and git_remote), so that what is shown and published is what a
        git pull brought (DESIGN §8.2). Nothing is written."""
        p.meta = p._meta_now()

    def reread_meta(self, pid: str) -> None:
        """A git pull changed ``pid``'s project.json: read it again into the copy the
        sync works on (``get``: a local working copy, else the ☁ copy), so the
        next record from here publishes what the pull brought (``_reread_meta``)."""
        p = self.get(pid)
        if p is not None:
            self._reread_meta(p)

    @staticmethod
    def _layouts_to_keep(p, rec: dict, note) -> dict:
        """The named layout files ``apply_record`` would delete (``rec`` does not
        list them) that must stay: each one that changed HERE after the last hub
        record this machine took in (``note``) arrived — a layout a git commit
        brought or changed since (a colleague's, pulled; or one made here) — so a
        record that merely lacks it (its publisher never had it) never deletes
        it, and the git sync never pushes that deletion to everyone.

        "Changed" compares shared content, not commits or bytes: the layout as
        ``canonical_layout`` reads it, without the devices and window state this
        machine's autosave writes into the file (so a commit newer than the arrival
        that only recorded what the record wrote, or this bench's arrangement, is
        no change). A layout that the last record listed with the same content is
        the hub's to delete (a colleague deleted it); one that record did not list
        (or an optimistic apply's empty record) stays.

        Without a note (the first record after an upgrade from 1.4.0, or an
        unreadable note) the record before is unknown. A project that syncs by
        git (a git_remote here or in ``rec``) keeps every layout ``rec`` does not
        list: git may have brought it, and git carries a real deletion itself (a
        pull deletes a file nobody changed here). Without git the records are the
        only way a layout arrives, so ``apply_record``'s rule stands.

        A keep wins over a delete: a colleague's deletion (or rename) of a layout
        kept here is undone once this bench publishes its next record (the layout
        is back on every bench, nothing is lost; deleting it again sticks) —
        losing a colleague's layout for everyone is the worse error.

        ``{name: the file's bytes}``: the caller lists them in the record it hands
        ``apply_record`` (a copy: the hub's ``rec`` is not changed), which then
        rewrites rather than deletes them, and puts their exact bytes back."""
        if note is None:
            if not (p.git_remote or rec.get("git_remote")):
                return {}
            note = (0, {})                           # unknown: none was the hub's
        last = {_safe(n): blob for n, blob in (note[1].get("layouts") or {}).items()}
        wanted = {_safe(n) for n in (rec.get("layouts") or {})}
        keep: dict = {}
        for name in p.layouts():
            key = _safe(name)
            if key in wanted:
                continue
            wanted.add(key)                          # (two names, one file: read once)
            try:
                with open(p.layout_path(name), "rb") as fh:
                    raw = fh.read()
            except FileNotFoundError:
                continue                             # apply_record finds nothing either
            except OSError:
                report(logging.getLogger("ferrodac"), "hub project layout read",
                       key=p.layout_path(name))
                continue
            if not _same_layout(raw, last.get(key)):
                keep[name] = raw
        return keep

    def kept_layouts(self, pid: str) -> list:
        """The named layouts the last apply of ``pid``'s record kept although the
        record does not list them (``_layouts_to_keep``): they were not replaced."""
        return list(self._kept_layouts.get(pid, ()))

    def bump_hub(self, p) -> dict:
        """A local edit to hub project ``p``: raise its version. Returns the record
        to publish when the connected hub lists the project (``is_on_hub``), else {}
        — the edit stays in the folder and is NOTED (``offline_base``): the record
        goes up once the hub lists the project at the version the edits started
        from. Never published to a hub that does not list it (another hub's
        project, or one deleted there). The Lab is never bumped: {} and nothing
        written."""
        pid = p.id
        if is_reserved_project_id(pid):
            return {}
        if self.is_on_hub(pid):
            return p.bump()
        if self.offline_base(pid) is None:           # the first edit since the hub's
            self._write_note(pid, self.OFFLINE_NOTE, {"base": p.version})   # version
        p.bump()
        return {}

    def save_offline_record(self, pid: str) -> str:
        """Write the ☁ copy's record (everything a hub record overwrites: meta,
        channels, bookmarks, layout files) NEXT TO its cache folder, as
        ``<id>.offline-<UTC time>.json`` — the fallback when its folder could not be
        committed before the hub's version replaces offline edits. Returns the
        path, or "" when it could not be written (logged)."""
        p = self._hub_by_id.get(pid)
        if p is None:
            return ""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        path = self._note_path(pid, f".offline-{stamp}.json")
        try:
            rec = p.to_record()
            with open(path, "x", encoding="utf-8") as fh:
                json.dump(rec, fh, indent=2)
            return path
        except OSError:
            report(logging.getLogger("ferrodac"), "offline project record save",
                   key=path)
            return ""

    def offline_loss(self, rec: dict) -> list:
        """What applying hub record ``rec`` would discard of this copy's OFFLINE
        edits (``record_changes``): [] when there are none, or when the hub has not
        changed the project since they started (its version is still their base —
        then ours goes up instead). Non-empty means both sides edited: the hub's
        version wins, so the caller keeps ours in the project history first."""
        pid = rec.get("id") or ""
        cur = self._hub_by_id.get(pid)
        if cur is None or rec.get("deleted"):
            return []
        base = self.offline_base(pid)
        if base is None or int(rec.get("version") or 1) <= base:
            return []
        return record_changes(cur.to_record(), rec)

    def set_hub_offline(self) -> None:
        """The hub link is gone (an explicit Disconnect): every hub project STAYS,
        as an offline copy (``is_on_hub`` False until the hub delivers it again).
        Its folder is a complete local copy, so it opens and edits like any
        project; edits are git commits, and the record goes up on the next connect."""
        self._hub_live.clear()

    @property
    def active(self):
        return self.get(self._active)

    def set_active(self, pid: str) -> bool:
        """Make ``pid`` the active project (persisted). False for an unknown id and
        for the Lab, which this version never opens."""
        if is_reserved_project_id(pid):
            return False
        if pid in self._by_id or pid in self._hub_by_id:
            self._active = pid
            self._pending_active = ""                # an explicit activation supersedes the
            self._save_registry()                    # remembered (pending) hub id
            return True
        return False

    @property
    def pending_active(self) -> str:
        """A persisted-active id awaiting resolution — a hub project that was active last
        session but isn't synced yet. The app lands on it once the hub delivers it."""
        return self._pending_active

    # -- hub projects (synced records, cached as folders; the hub is truth) --
    def apply_hub_record(self, rec: dict, force: bool = False,
                         optimistic: bool = False):
        """Materialise/update a hub project from a wire record (LWW by version),
        rendered into the local cache folder. Returns the HubProject, or None if it
        was a tombstone (dropped) or its id is unsafe (ignored with a warning: the
        id names the cache folder, so it must not leave the hub cache). The caller
        refreshes the UI.

        A record is applied once per version: one this machine already took in
        (``APPLIED_NOTE``) is not applied again when it brings nothing new — the hub
        re-sends every record at each (re)connect, and re-applying it reverted the
        git edits made since (``_taken_in``; a git_remote the hub set at the same
        version is still taken). Applying never deletes a layout file that changed
        here since the last record arrived (``_layouts_to_keep``).

        ``force`` applies ``rec`` even when it is older than our copy: the hub's
        version wins a conflict with offline edits (``offline_loss``; the caller
        kept ours in the project history). Applying a record settles the offline
        edits (their note goes), and a project a hub lists is never hidden.

        ``optimistic``: the app's own record, rendered before the hub echoes it
        (create, share). It does not count as taken in from the hub: the hub's
        next record of the project is applied whatever it holds. ``rec`` must be
        exactly what is published then: it is noted as sent (core/recordstate.py), since
        all that a colleague adds before the answer is made from it.

        A tombstone hides the copy for good (``HIDDEN_NOTE``; its folder stays) —
        unless it holds offline edits no hub received: then it stays listed,
        offline, so that work is not hidden (⌫ Remove hides it)."""
        pid = rec.get("id")
        if not pid:
            return None
        if not is_safe_id(pid):
            logging.getLogger("ferrodac").warning(
                "ignoring hub project with unsafe id %r", pid)
            return None
        if rec.get("deleted"):
            if pid in self._hub_by_id and self.offline_base(pid) is not None:
                self._hub_live.discard(pid)          # kept, offline: unsent work
                return None
            if (os.path.isdir(os.path.join(self._hub_cache, pid)) and not
                    os.path.lexists(self._note_path(pid, self.HIDDEN_NOTE))):
                self._write_note(pid, self.HIDDEN_NOTE,
                                 {"why": "deleted on the hub",
                                  "version": int(rec.get("version") or 0)})
            self.drop_hub(pid)
            return None
        self._drop_note(pid, self.HIDDEN_NOTE)       # a hub lists it: never hidden
        self._kept_layouts.pop(pid, None)
        cur = self._hub_by_id.get(pid)
        version = int(rec.get("version") or 1)
        if cur is not None and not force and version < cur.version:
            self._hub_live.add(pid)                  # the hub lists it…
            return cur                               # stale — keep what we have
        note = self.applied_record(pid)
        if cur is not None and not force and not optimistic:
            how = self._taken_in(cur, rec, note)
            if how != "apply":                       # taken in already: the folder
                self._reread_meta(cur)               # keeps its content (as pulled)
                theirs = rec.get("git_remote") or ""
                logging.getLogger("ferrodac").debug(
                    "project %s: version %d taken in already (note: %s); %s", pid,
                    version, "none" if note is None else note[0],
                    "the hub's git_remote taken" if how == "git_remote" else "skipped")
                if how == "git_remote" and cur.git_remote != theirs:
                    cur.set_git_remote(theirs)       # (over the content as pulled)
                if how == "git_remote" or note is None:
                    self._note_applied(pid, rec)
                if cur.version < version:            # never left below the hub's version
                    cur.meta["version"] = version    # (the next bump publishes above it)
                self._hub_live.add(pid)
                return cur
        p = cur
        if p is None:
            folder = contained(self._hub_cache, pid)
            if folder is None:                       # e.g. a symlink out of the cache
                logging.getLogger("ferrodac").warning(
                    "ignoring hub project %r: cache folder outside %s", pid, self._hub_cache)
                return None
            p = HubProject(folder)
        with project_lock(p.path).brief():
            if cur is not None:                      # what the record does not set stays as
                self._reread_meta(p)                 # the file has it, not as loaded once
            keep = self._layouts_to_keep(p, rec, note)
            if keep:
                logging.getLogger("ferrodac").info(
                    "project %s: keeping layout(s) %s, changed here after the last hub "
                    "record; version %d does not list them", pid, ", ".join(sorted(keep)),
                    version)
                p.apply_record({**rec, "layouts": {
                    **(rec.get("layouts") or {}),
                    **{n: raw.decode("utf-8", "replace") for n, raw in keep.items()}}})
                self._restore_layouts(p, keep)
                self._kept_layouts[pid] = sorted(keep)
            else:
                p.apply_record(rec)
        self._hub_by_id[pid] = p
        self._hub_live.add(pid)
        self._drop_note(pid, self.OFFLINE_NOTE)      # this copy IS the hub's version now
        if optimistic:                               # ours, not the hub's: its next
            from .recordstate import RecordStore     # record applies whatever it holds
            try:                                     # (first: the note below is about it)
                RecordStore(p.path).write("sent", rec)
            except OSError:
                report(logging.getLogger("ferrodac"), "hub project note save", key=pid)
            self._write_note(pid, self.APPLIED_NOTE,
                             {"version": 0, "at": time.time(), "record": {}})
        else:
            self._note_applied(pid, rec)
        return p

    @staticmethod
    def _restore_layouts(p, keep: dict) -> None:
        """Put the exact bytes of each kept layout back (``apply_record`` wrote their
        text in text mode, which can change line endings); unchanged ones are left."""
        for name, raw in keep.items():
            path = p.layout_path(name)
            try:
                put_layout(path, raw)
            except OSError:
                report(logging.getLogger("ferrodac"), "kept layout restore", key=path)

    def drop_hub(self, pid: str) -> None:
        """Stop listing hub project ``pid`` (its cache folder stays on disk). When
        it was the active one, ``take_gone_active`` hands it to the app, which
        lands on another project; the registry forgets it as the active one."""
        gone = self._hub_by_id.pop(pid, None)
        self._hub_live.discard(pid)
        if self._active == pid and self.get(pid) is None:
            self._active = ""                        # the app picks a fallback
            self._gone_active = gone
            self._save_registry()
        if self._pending_active == pid:              # the awaited project was deleted → stop
            self._pending_active = ""                # remembering it
            self._save_registry()

    def forget_hub(self, pid: str) -> None:
        """⌫ Remove for a ☁ copy the connected hub does not list (another hub's
        project, or one deleted on the hub): hide it here for good (its folder
        stays; a hub listing it again brings it back)."""
        if pid not in self._hub_by_id:
            return
        self._write_note(pid, self.HIDDEN_NOTE, {"why": "removed here"})
        self.drop_hub(pid)

    def take_gone_active(self):
        """The active project that just left the workspace (deleted on the hub,
        or removed), once; None if none did."""
        gone, self._gone_active = self._gone_active, None
        return gone

    def share_to_hub(self, pid: str) -> dict:
        """Promote a LOCAL project to a hub project: returns the record to publish.
        The local folder stays; once the hub echoes it back it appears as a hub
        project too (same id), so the caller typically drops the local copy after.
        {} for the Lab (a clone of it is never published from this version)."""
        p = self._by_id.get(pid)
        if p is None or is_reserved_project_id(pid):
            return {}
        p.meta.setdefault("origin_id", "")
        return p.to_record()

    # -- mutations -----------------------------------------------------------
    def track(self, path: str, name: str = None) -> Project:
        """ADOPT the project in `path` if it already is one, else CREATE one there.
        Registers the folder so it's tracked from now on. Returns the Project.
        Raises ``ReservedProjectError`` for a folder holding the Lab (a clone of
        it): this version never opens it."""
        path = os.path.abspath(path)
        if is_project(path):
            p = Project(path)
            if is_reserved_project_id(p.id):
                raise ReservedProjectError(lab_refusal("opened"))
        else:
            p = Project.create(path, name or os.path.basename(path.rstrip("/\\")) or "project")
        self._by_id[p.id] = p
        if not self._active:
            self._active = p.id
        self._save_registry()
        return p

    def untrack(self, pid: str) -> None:
        """Stop tracking a LOCAL project (its folder stays on disk). Used by
        share-to-hub, which MOVES a project to the hub (its hub copy, same id,
        takes over — offline too; the local folder remains as a backup)."""
        if pid in self._by_id:
            gone = self._by_id.pop(pid, None)
            if self._active == pid and self.get(pid) is None:   # (a share keeps it:
                self._active = ""                    # its ☁ copy has the same id)
                self._gone_active = gone
            self._save_registry()

    def ensure_default(self, default_dir: str, legacy_root: str = None) -> Project:
        """Guarantee at least one project. Adopt any projects already in a legacy
        root (migration from the old 'scan one root' model), else create a
        built-in Default at `default_dir`. A folder holding a HUB project's id is
        never adopted: it is the folder a share left behind (its hub copy took
        over), and a local project of that id would hide the hub copy (projects()),
        so the user would edit the stale pre-share folder. With no local project
        left, a hub project (offline or not) is the active one then. A folder
        holding the Lab is never adopted (nor counted as a local project): with
        one at ``default_dir`` the Default is made beside it."""
        def _hub_backup(d: str) -> bool:
            if not is_project(d):
                return False
            pid = Project(d).id
            return pid in self._hub_by_id and not is_reserved_project_id(pid)

        def _lab(d: str) -> bool:
            return is_project(d) and is_reserved_project_id(Project(d).id)

        def _no_local() -> bool:
            return all(is_reserved_project_id(pid) for pid in self._by_id)

        if _no_local() and legacy_root and os.path.isdir(legacy_root):
            for name in sorted(os.listdir(legacy_root)):
                d = os.path.join(legacy_root, name)
                if is_project(d) and not _hub_backup(d) and not _lab(d):
                    self.track(d)
        if _no_local() and not _hub_backup(default_dir):
            dest, n = default_dir, 1
            while _lab(dest):                        # a Lab clone sits there: beside it
                n += 1
                dest = f"{default_dir} {n}"
            self.track(dest, self.DEFAULT_NAME)
        if not self._active:
            # DISPLAY fallback only — set _active directly, NOT via set_active(), so a
            # remembered pending (hub) active id survives to be restored once the hub syncs.
            self._active = self.projects()[0].id
        return self.active

    def take_lab_was_active(self) -> bool:
        """Whether the registry remembered the Lab as the active project (a 1.4.0
        bench could open it) — never restored on this version — and forget it: the
        app says where it landed instead and where the Lab's folder is kept
        (``reserved_projects``). The registry itself is not rewritten for it (a
        rollback to 1.4.0 opens the Lab as before), so this is said at every start
        until another project is opened."""
        was, self._lab_was_active = self._lab_was_active, False
        return was
