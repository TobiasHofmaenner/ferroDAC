"""Server-side project backups — the hub is the authoritative writer (DESIGN §20).

The hub already keeps each project as a real folder (``core.projects.Project`` layout)
under its ``projects_dir``. This mirrors each project ONE-WAY and INCREMENTALLY into a
configured backend directory (a server path now; a mounted Nextcloud folder later): only
changed files are copied and vanished ones removed, so a one-byte README edit moves one
byte — not the whole archive.

The mirror is **server output, never an editing surface**, so there is no conflict
resolution: a stray edit in the backend is simply overwritten next cycle (the project,
edited through the app, is authoritative). On a Nextcloud backend the folder can also be
shared read-only as a UX nicety — an adapter concern, never a correctness dependency.

Qt-free. Best-effort: a backup hiccup must never affect the hub.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading

from ferrodac.core.wirecheck import contained, is_safe_id

log = logging.getLogger("hub.backup")

MARKER = "ferrodac-project.json"          # self-identifying; survives the strict mirror


class ProjectBackup:
    """Mirrors hub project folders (``projects_dir/<id>``) into the backend.

    The per-project backend SUBFOLDER is chosen by the client (Phase 2) and recorded by
    a ``ferrodac-project.json`` marker in that folder — so the ``id -> folder`` map is
    rebuilt by SCANNING markers, never a separate state file. Unmapped projects default
    to ``backup_dir/<id>/`` (Phase 1).

    Project ids come off the wire: every per-project entry point refuses an id that
    fails ``is_safe_id``, and the folders an id names (the source under
    ``projects_dir``, the default destination under ``backup_dir``) are resolved with
    ``contained()`` so they can never land outside their root."""

    def __init__(self, projects_dir: str, backup_dir: str) -> None:
        self.projects_dir = projects_dir
        self.backup_dir = backup_dir
        self._locks: dict[str, threading.Lock] = {}
        self._gate = threading.Lock()
        self._map: dict[str, str] = {}          # project id -> folder (relative to root)
        self._refresh_map()

    def _plock(self, pid: str) -> threading.Lock:
        with self._gate:
            return self._locks.setdefault(pid, threading.Lock())

    def _fs(self, rel: str) -> str:
        """A forward-slash LOGICAL folder path (relative to root) -> a filesystem path.
        Backend folders are logical paths (they cross the wire + go in markers), always
        '/'-separated; only here do we map to the OS separator."""
        return os.path.join(self.backup_dir, *rel.split("/")) if rel else self.backup_dir

    # -- folder map (rebuilt by scanning markers) ----------------------------
    def _refresh_map(self) -> None:
        found: dict[str, str] = {}
        for cur, dirs, files in os.walk(self.backup_dir):
            if MARKER in files:
                m = _read_marker(os.path.join(cur, MARKER))
                pid = m.get("id")
                if pid:
                    rel = os.path.relpath(cur, self.backup_dir).replace(os.sep, "/")
                    found.setdefault(pid, "" if rel == "." else rel)
                dirs[:] = []                    # a project backup — don't recurse below it
        with self._gate:
            self._map = found

    def _mapped(self, pid: str) -> str:
        """Raw mapped folder (may be the default <id>) — internal bookkeeping."""
        with self._gate:
            return self._map.get(pid, "")

    def folder_of(self, pid: str) -> str:
        """The EXPLICITLY chosen folder, or '' when the project uses the auto default."""
        f = self._mapped(pid)
        return "" if f == pid else f

    def dest_for(self, pid: str) -> "str | None":
        """The project's backend folder: its mapped folder, else the default <id>
        (contained in the backup root). None for an unsafe id."""
        if not is_safe_id(pid):
            return None
        rel = self._mapped(pid)
        return self._fs(rel) if rel else contained(self.backup_dir, pid)

    def last_backup(self, pid: str) -> str:
        """ISO-8601 UTC mtime of the project's marker (when it last mirrored), '' if
        never or for an unsafe id."""
        dest = self.dest_for(pid)
        if dest is None:
            return ""
        marker = os.path.join(dest, MARKER)
        try:
            ts = os.path.getmtime(marker)
        except OSError:
            return ""
        from datetime import datetime, timezone
        return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")

    # -- picker / claim (Phase 2) --------------------------------------------
    def _norm_rel(self, relpath: str):
        """Normalise a picker path to a forward-slash LOGICAL folder (relative to root),
        or None if it escapes the root / is absolute. OS-independent."""
        import posixpath
        rel = posixpath.normpath((relpath or "").strip().replace("\\", "/").strip("/"))
        if rel in (".", ""):
            return ""
        if (rel == ".." or rel.startswith("../") or rel.startswith("/")
                or (len(rel) > 1 and rel[1] == ":")):     # abs / drive-letter / escape
            return None
        abs_target = os.path.abspath(self._fs(rel))
        if not abs_target.startswith(os.path.abspath(self.backup_dir) + os.sep):
            return None                          # outside the root
        return rel

    def list_folders(self, relpath: str = "") -> list:
        """Subfolders under `relpath` (relative to the root) for the picker, each tagged
        with the project it backs up (if any) and whether it has sub-folders to drill into."""
        rel = self._norm_rel(relpath)
        if rel is None:
            return []
        base = self._fs(rel)
        out = []
        try:
            names = sorted(os.listdir(base))
        except OSError:
            return []
        for name in names:
            full = os.path.join(base, name)
            if not os.path.isdir(full):
                continue
            m = _read_marker(os.path.join(full, MARKER))
            try:
                kids = any(os.path.isdir(os.path.join(full, c)) for c in os.listdir(full))
            except OSError:
                kids = False
            out.append({"name": name, "path": (f"{rel}/{name}" if rel else name),
                        "project_id": m.get("id", ""), "project_name": m.get("name", ""),
                        "has_children": kids and not m})   # don't drill into a project backup
        return out

    def set_folder(self, pid: str, name: str, folder: str) -> dict:
        """Point project `pid`'s backup at `folder` (relative to the root). Empty/new →
        assign; an existing marker for THIS project → claim (re-attach); a marker for a
        DIFFERENT project → reject (never clobber); an unsafe `pid` → reject.
        Returns {ok, claimed, detail, folder}."""
        if not is_safe_id(pid):
            return {"ok": False, "claimed": False, "folder": "",
                    "detail": "Unknown project."}
        rel = self._norm_rel(folder)
        if rel is None or rel == "":
            return {"ok": False, "claimed": False, "folder": "",
                    "detail": "Pick a folder inside the backup area."}
        target = self._fs(rel)
        marker = os.path.join(target, MARKER)
        claimed = False
        if os.path.isfile(marker):
            m = _read_marker(marker)
            if m.get("id") and m.get("id") != pid:
                return {"ok": False, "claimed": False, "folder": "",
                        "detail": f"That folder already backs up “{m.get('name') or m['id']}”."}
            claimed = True
        elif os.path.isdir(target) and _has_content(target):
            return {"ok": False, "claimed": False, "folder": "",
                    "detail": "That folder isn't empty and isn't a ferroDAC backup."}
        old = self._mapped(pid)                 # reassigning? drop the superseded copy
        if old and self._norm_rel(old) != rel:
            old_abs = self._fs(old)
            if _read_marker(os.path.join(old_abs, MARKER)).get("id") == pid:
                shutil.rmtree(old_abs, ignore_errors=True)   # it's this project's old backup
        os.makedirs(target, exist_ok=True)
        self._write_marker(target, pid, name)
        self._refresh_map()
        return {"ok": True, "claimed": claimed, "folder": rel,
                "detail": "Re-attached to the existing backup." if claimed
                          else "Backup folder set."}

    def make_zip(self, pid: str, dest: str):
        """Generate a self-contained download zip of a project (files + history.bundle)
        from the hub's project folder. Returns dest, or None if unknown or unsafe."""
        src = contained(self.projects_dir, pid) if is_safe_id(pid) else None
        if src is None or not os.path.isdir(src):
            return None
        import types
        from ferrodac.core.archive import archive_project
        return archive_project(types.SimpleNamespace(path=src), dest)

    def mirror(self, pid: str, name: str = "") -> bool:
        """Incrementally mirror project `pid` to the backend. Returns True if anything
        changed; False also for an unsafe id or a folder outside its root. Never raises."""
        src = contained(self.projects_dir, pid) if is_safe_id(pid) else None
        if src is None or not os.path.isdir(src):
            return False
        mapped = self._mapped(pid)
        rel = mapped or pid                         # the LOGICAL folder (forward-slash, or the id)
        dst = self._fs(mapped) if mapped else contained(self.backup_dir, pid)
        if dst is None:
            return False
        try:
            with self._plock(pid):
                os.makedirs(dst, exist_ok=True)
                changed = _mirror_tree(src, dst, keep={MARKER})
                self._write_marker(dst, pid, name)
            with self._gate:                        # keep the map current (logical, never OS-sep)
                self._map[pid] = rel
            return changed
        except Exception as exc:                     # noqa: BLE001 — never break the hub
            log.warning("backup mirror failed for %s: %s", pid, exc)
            return False

    @staticmethod
    def _write_marker(dst: str, pid: str, name: str) -> None:
        body = json.dumps({"id": pid, "name": name}, indent=2)
        path = os.path.join(dst, MARKER)
        try:
            with open(path, encoding="utf-8") as fh:
                if fh.read() == body:
                    return                           # unchanged → don't churn it
        except OSError:
            pass
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.replace(tmp, path)


def _mirror_tree(src: str, dst: str, keep=frozenset()) -> bool:
    """One-way incremental mirror src→dst: copy new/changed files, delete vanished ones
    (except names in `keep`), excluding ``.git/``. Returns True if anything changed."""
    changed = False
    wanted: dict[str, str] = {}
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d != ".git"]
        for f in files:
            full = os.path.join(root, f)
            if os.path.isfile(full):
                wanted[os.path.relpath(full, src)] = full
    for rel, full in wanted.items():
        target = os.path.join(dst, rel)
        if _differs(full, target):
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(full, target)               # copy2 preserves mtime → no re-copy
            changed = True
    for root, dirs, files in os.walk(dst):           # strict mirror: drop what's gone
        dirs[:] = [d for d in dirs if d != ".git"]
        for f in files:
            rel = os.path.relpath(os.path.join(root, f), dst)
            if rel in keep or rel in wanted:
                continue
            os.remove(os.path.join(root, f))
            changed = True
    _prune_empty_dirs(dst)
    return changed


def _read_marker(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _has_content(path: str) -> bool:
    """True if the dir holds anything other than our marker (so we never pollute it)."""
    try:
        return any(n != MARKER for n in os.listdir(path))
    except OSError:
        return False


def _differs(src: str, dst: str) -> bool:
    try:
        ss, ds = os.stat(src), os.stat(dst)
    except OSError:
        return True
    return ss.st_size != ds.st_size or int(ss.st_mtime) != int(ds.st_mtime)


def _prune_empty_dirs(root: str) -> None:
    for cur, _dirs, _files in os.walk(root, topdown=False):
        if cur == root:
            continue
        try:
            if not os.listdir(cur):
                os.rmdir(cur)
        except OSError:
            pass
