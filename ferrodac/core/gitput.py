"""a computed merge (gitmerge.Plan) goes into the
folder. The order, and what a power cut leaves:

    1  the new files, complete, in .git/ferrodac/merge/        nothing has happened
    2  the journal .git/ferrodac/merge.json                    from here on it is finished
    3  under the lock, per file: is it what it was? rename     each file old or new
       First the project's own (typed) files, all of them in one hold, or none (``Changed``)
    4  behind.json: the files that could not go in             (the others are all in)
    5  the index becomes the merge's
    6  the branch, only if it is still where it was            the merge is done
    7  the journal goes

Only forward: there is no undo. ``finish`` carries out 3 to 7 again, from any of these states.
Nothing waits for a single file: one that another program holds open, or that this PC cannot
have, is noted in step 4, and goes in later (``late``), the same way.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from ferrodac.core import gitmerge, gitnotes
from ferrodac.core.projectgit import _atomic_write, _on_disk
from ferrodac.core.projectlock import project_lock
from ferrodac.core.projects import contained
from ferrodac.core.recordmerge import VERSION
from ferrodac.core.sharedstate import Side, classify, merge_file
from ferrodac.core.sharedstate.files import DOCUMENT, TYPED

READ_MAX = 4 << 20              # bytes; a larger file is compared, never read or merged
ROUNDS = 8                      # tries for a file that is written again and again
HELD = (0.1, 0.3, 0.6)          # s between the tries for a file that is held (virus scanners)
QUIET = 0.2
HOLD = 0.02                     # s with the lock, for files that are not the project's own
PAUSE = 0.003                   # … and without it, so that a waiting user interface gets it
FILTERS = 3600.0                # s for git's filters: git-lfs may fetch large files
FLUSHES = 32                    # files flushed at once (one by one: 4 ms and more each)
KEEP_FREE = 16 << 20            # bytes left on the disk of the project
_NO_SUCH_NAME = (errno.EINVAL, errno.ENAMETOOLONG, errno.EILSEQ)


class Busy(OSError):
    """git's index is locked, or a hub record is going in. What the journal says is still to
    be done, if there is one; try again in a moment."""


class Changed(Exception):
    """One of the project's own files was edited after the merge was computed. Nothing has
    happened: commit the edit, and compute the merge anew. (To merge the edit with the result
    is no good: in that a chart can have another number already.)"""


@dataclass
class Report:
    commit: str = ""
    pulled: list = field(default_factory=list)      # files that changed here, deleted ones too
    behind: dict = field(default_factory=dict)      # {file: why it is not in yet}
    merged_again: list = field(default_factory=list)    # edited while the merge was made
    copies: list = field(default_factory=list)      # of those, what was put into conflicts/
    aside: list = field(default_factory=list)


class GitPut:
    #: for the tests: called with the name of each step before and after it
    probe = staticmethod(lambda what: None)

    def __init__(self, git: "gitmerge.Git", folder: str, me: Side = Side()):
        self.git, self.folder, self.me = git, os.path.abspath(folder), me
        self.own = gitnotes.path(folder)
        self.ready, self.journal = gitnotes.path(folder, "merge"), gitnotes.path(folder, "merge.json")
        self.lock = project_lock(self.folder)
        self._names: dict = {}              # {folder: its files}, during one hold of the lock

    # -- in ---------------------------------------------------------------------------------
    def put(self, plan, insist: bool = False) -> Report:
        """``insist``: somebody edits all the time. The edit is merged with the result."""
        files = {r: v for r, v in plan.changed.items() if "160000" not in
                 {e[0] for e in v if e}}                    # a submodule is not ours to move
        links = {r: v[1] is not None for r, v in plan.changed.items() if r not in files}
        old = gitnotes.behind(self.folder)
        if old:                             # these files are older than the branch says
            tree = self.git.tree(plan.commit)
            for rel, note in old.items():
                files[rel] = (tuple(note["has"]) if note["has"] else None, tree.get(rel))
        no = {}
        for rel, (_before, after) in files.items():
            if after and not can_have(rel):
                no[rel] = ("name", f"{rel}: this PC cannot have a file of that name")
                files[rel] = (None, after)
        new = {r: v[1] for r, v in files.items() if v[1] and r not in no}
        self.probe("ready")
        shutil.rmtree(self.ready, ignore_errors=True)
        try:
            os.makedirs(self.ready)
            self._room(new)
            self._write_new(new, plan.commit)
            now = self._look([r for r in files if r not in no])
            job = {"format": 1, "head": plan.head, "commit": plan.commit,
                   "branch": os.path.basename(_branch_file(self.folder)), "report": {},
                   "links": links, "changed": [], "no": no, "files": {}}
            for rel, (before, after) in files.items():
                if rel in no:
                    job["files"][rel] = [None, "", None, after]
                    continue
                # "?": it is not what the merge was made from
                was = now[rel][0] if self._as_committed(before, now[rel]) else "?"
                job["files"][rel] = [was, after and self._digest(self._new(rel)), before, after]
            own = set() if insist else {r for r in job["files"].keys() - old.keys() - no.keys()
                                        if classify(r).name == TYPED}
            if any(job["files"][r][0] == "?" for r in own):
                raise Changed
            fsync_dir(self.ready)
            self.probe("journal")
            self._open(job)
        except BaseException:
            shutil.rmtree(self.ready, ignore_errors=True)       # (a full disk stays full else)
            raise
        self.probe("journal written")
        return self._carry_out(job, {r: n[1] for r, n in now.items()}, own)

    def late(self) -> "Report | None":
        """The files that could not go in, those that can by now. None: there are none."""
        notes, self._names = gitnotes.behind(self.folder), {}
        if not any(self._may_go(rel, n) for rel, n in notes.items()):
            return None
        head = self.git.line("rev-parse", "-q", "--verify", "HEAD", check=False)
        return self.put(gitmerge.Plan(head, head, head)) if head else None

    def _may_go(self, rel: str, note: dict) -> bool:
        path = self._path(rel)
        if note["kind"] == "name":          # only a new version of it is tried again
            return False
        if note["kind"] == "twin":
            return not os.path.lexists(path) or self._is_there(rel)
        if note["kind"] == "folder":
            parent = os.path.dirname(path)
            while not os.path.lexists(parent):
                parent = os.path.dirname(parent)
            return os.path.isdir(parent) and not os.path.isdir(path)
        try:
            if os.path.lexists(path):       # (Windows: refused while somebody has it open)
                os.replace(path, path)
            return True
        except OSError:
            return False

    def finish(self) -> "Report | None":
        """Go on with a merge that is in the folder in part. None: there is none, or it is
        none of ours any more: somebody has committed something else meanwhile, or the merge is
        gone from git. The next sync merges anew, and what is in already is equal there."""
        try:
            with open(self.journal, encoding="utf-8") as fh:
                job = json.load(fh)
            mine = job["format"] == 1
        except FileNotFoundError:
            shutil.rmtree(self.ready, ignore_errors=True)
            return None
        except (OSError, ValueError, TypeError, KeyError):
            mine = False
        if gitnotes.at_work(f"{self.folder}.taking"):
            raise Busy(errno.EBUSY, "a change from the hub is still going in")
        if mine:
            branch = _branch_file(self.folder)
            if job["head"] and branch and _broken(branch):  # git before 2.36, and the power went
                _atomic_write(branch, job["head"].encode() + b"\n")
            head = self.git.line("rev-parse", "-q", "--verify", "HEAD", check=False)
            self.git.cmd("cat-file", "-e", job["commit"] + "^{tree}", check=False)
            mine = not self.git.last.returncode and os.path.basename(branch) == job["branch"] \
                and head in (job["head"] or "", job["commit"])
        if not mine:
            self._drop()
            return None
        os.makedirs(self.ready, exist_ok=True)
        return self._carry_out(job, {})

    def _carry_out(self, job: dict, stamps: dict, own=()) -> Report:
        out = Report(job["commit"], **job["report"])
        no = dict(job["no"])                # {file: (kind, why)}
        waits, again = list(HELD), ROUNDS
        todo = set(job["files"])
        while True:
            held, moved, lost = self._replace(job, todo - no.keys(), stamps, no, own)
            stamps, own, todo = {}, (), {*held, *moved, *lost}
            if moved and again:
                again -= 1
                before, job = job, self._once_more(job, moved, no, out)
                todo |= job["files"].keys() - before["files"].keys()
            elif lost and again:
                again -= 1
                self._write_new({r: job["files"][r][3] for r in lost}, job["commit"])
            elif held and waits:
                time.sleep(waits.pop(0))
            else:
                break
        no.update({r: ("held", why) for r, why in held.items()})
        no.update({r: ("held", f"{r} is written all the time") for r in moved})
        no.update({r: ("held", f"{r} cannot be written here") for r in lost})
        for parent in {"", *map(os.path.dirname, job["files"])}:
            fsync_dir(os.path.join(self.folder, parent))
        for rel, stays in job["links"].items():     # a submodule: its folder, empty, as git
            try:                                    # does it. Without, it would count as deleted
                (os.makedirs if stays else os.rmdir)(self._path(rel))
            except OSError:
                pass
        self.probe("behind")
        notes = {}                          # all others are in: what was noted before is over
        for rel, (kind, why) in no.items():
            _was, _new, before, after = job["files"][rel]
            if before != after:
                notes[rel] = {"has": before, "kind": kind, "why": why}
        write_behind(self.folder, notes)
        self.probe("index")
        self.git.cmd("read-tree", "-m", "-i", job["commit"], check=False,
                     config={"core.protectNTFS": "false"})
        if self.git.last.returncode:
            raise Busy(errno.EBUSY, _said(self.git.last.stderr))
        self.probe("branch")
        if self.git.line("rev-parse", "-q", "--verify", "HEAD", check=False) != job["commit"]:
            self.git.cmd("update-ref", "-m", "ferroDAC: merged", "HEAD", job["commit"],
                         job["head"] or "0" * len(job["commit"]), check=False)
            if self.git.last.returncode:
                raise Busy(errno.EBUSY, _said(self.git.last.stderr))
        flush_refs(self.folder)             # on the disk before the journal goes
        self.probe("done")
        self._drop()
        self.probe("clean")
        out.behind = {r: why for r, (_kind, why) in no.items()}
        out.pulled = sorted({*job["files"], *job["changed"]} - no.keys())
        return out

    # -- the new files --------------------------------------------------------------------
    def _path(self, rel: str) -> str:
        return os.path.join(self.folder, *rel.split("/"))

    def _new(self, rel: str) -> str:
        return os.path.join(self.ready, _sha(rel.encode("utf-8", "surrogateescape"))[:20])

    def _room(self, files: dict) -> None:
        need = sum(self.git.size(e[1]) for e in files.values()) + KEEP_FREE
        if shutil.disk_usage(self.own).free < need:
            raise OSError(errno.ENOSPC, "there is not enough room on the disk of the project")

    def _write_new(self, files: dict, commit: str) -> None:
        """Every new file as this PC wants it (line ends, filters), by the attributes of the
        merge itself, under a name that any disk can have."""
        if not files:
            return
        there = os.path.join(self.ready, "tree")
        os.makedirs(there, exist_ok=True)
        env = {"GIT_INDEX_FILE": os.path.join(self.ready, "index"), "GIT_WORK_TREE": there,
               "GIT_DIR": os.path.join(self.folder, ".git")}
        conf = {"core.protectNTFS": "false"}
        self.git.cmd("read-tree", commit, env=env, config=conf)
        rows = self.git.text("checkout-index", "--temp", "-z", "--stdin", env=env, config=conf,
                             timeout=FILTERS, data=b"".join(
                                 r.encode("utf-8", "surrogateescape") + b"\0" for r in files))
        with open(os.path.join(self.ready, "mode"), "wb"):
            pass
        mode = os.stat(os.path.join(self.ready, "mode")).st_mode & 0o777
        plain, done = [], 0
        for row in filter(None, rows.split("\0")):
            name, _tab, rel = row.partition("\t")
            made, new = os.path.join(there, name), self._new(rel)
            done += 1
            if files[rel][0] == "120000" and os.name == "posix":
                with open(made, "rb") as fh:
                    to = fh.read()
                self._clear(new)
                os.symlink(to, os.fsencode(new))
                continue
            if os.name == "posix":
                os.chmod(made, mode | (mode & 0o444) >> 2 if files[rel][0] == "100755" else mode)
            os.replace(made, new)
            plain.append(new)
        if done < len(files):
            raise RuntimeError("git did not write all files: "
                               + self.git.last.stderr.decode(errors="replace")[-300:].strip())
        with ThreadPoolExecutor(FLUSHES) as pool:
            list(pool.map(_on_disk, plain))
        shutil.rmtree(there, ignore_errors=True)

    @staticmethod
    def _clear(path: str) -> None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    # -- what is in the folder ---------------------------------------------------------------
    def _look(self, rels) -> dict:
        """{file: (digest or None, stamp, git's id of it)}. The stamp is from before."""
        out, ask = {}, []
        self._names = {}
        for rel in rels:
            path = self._path(rel)
            stamp = _stamp(path)
            if stamp is None or not self._is_there(rel):
                out[rel] = (None, None, None)
            elif os.path.islink(path):
                link = os.fsencode(os.readlink(path))
                out[rel] = (_sha(link), stamp, self.git.line("hash-object", "--stdin", data=link))
            elif os.path.isdir(path):
                out[rel] = ("a folder", stamp, None)
            else:
                ask.append((rel, stamp, self._digest(path)))
        self._names = {}
        odd = [x for x in ask if "\n" in x[0] or x[0].startswith('"')]
        even = [x for x in ask if x not in odd]
        ids = self.git.text("hash-object", "--stdin-paths", timeout=FILTERS, data="".join(
            f"{r}\n" for r, _s, _d in even).encode("utf-8", "surrogateescape")).split() \
            if even else []
        ids += [self.git.line("hash-object", "--", r) for r, _s, _d in odd]
        for (rel, stamp, digest), sha in zip(even + odd, ids, strict=True):
            path = self._path(rel)
            same = _stamp(path) == stamp and (stamp[0] > READ_MAX or self._digest(path) == digest)
            out[rel] = (digest if same else "?", stamp, sha if same else None)
        return out

    @staticmethod
    def _as_committed(before, now) -> bool:
        return now[0] is None and before is None or before is not None and now[2] == before[1]

    @staticmethod
    def _digest(path: str) -> str:
        if os.path.islink(path):
            return _sha(os.fsencode(os.readlink(path)))
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for part in iter(lambda: fh.read(1 << 20), b""):
                h.update(part)
        return h.hexdigest()

    def _is_there(self, rel: str) -> bool:
        """By its own name: where "main" and "Main" are one file, only one is there."""
        parent, _s, name = rel.rpartition("/")
        if parent not in self._names:
            try:
                self._names[parent] = set(os.listdir(self._path(parent) if parent else self.folder))
            except OSError:
                self._names[parent] = set()
        return name in self._names[parent]

    # -- replacing ---------------------------------------------------------------------------
    def _replace(self, job: dict, todo: set, stamps: dict, no: dict, own) -> tuple:
        """Each file of ``todo`` that is still what it was gets what the merge made of it. If one
        of ``own`` is not, nothing at all happens (``Changed``).
        ({file: why} that another program holds, [changed since], [whose new file is gone])

        The project's own files first, in one go, then the others, a few at a time: the user
        interface waits for this lock, and a first sync can bring thousands."""
        held, moved, lost, big = {}, [], [], {}
        files = {r: job["files"][r] for r in todo}
        folds: dict = {}
        for rel in files:
            folds[_fold(rel)] = folds.get(_fold(rel), 0) + 1
        for rel, (was, _new, *_ids) in files.items():       # what takes long, before the lock
            st = _stamp(self._path(rel))
            if st and was not in (None, "?") and st[0] > READ_MAX and stamps.get(rel) != st \
                    and not os.path.isdir(self._path(rel)):
                big[rel] = (st, self._digest(self._path(rel)))
        order = sorted(files, key=lambda r: (
            r == "project.json", files[r][1] is not None, not r.startswith("layouts/"), r))
        typed = [r for r in order if classify(r).name == TYPED]
        rest = [r for r in order if classify(r).name != TYPED]
        while rest or typed:
            with self.lock.hold("putting in what git brought"):
                self._names = {}
                end = time.monotonic() + HOLD
                if any(self._now(r, files[r][0], stamps, big) not in files[r][:2]
                       for r in typed if r in own):
                    self._drop()
                    raise Changed
                while typed or rest and time.monotonic() < end:
                    rel = (typed or rest).pop(0)
                    self._one(rel, files[rel], stamps, big, held, moved, lost, no, folds)
            if rest:
                time.sleep(PAUSE)
        return held, moved, lost

    def _now(self, rel: str, was, stamps: dict, big: dict) -> "str | None":
        """What the file holds: its digest, None, or "a folder"."""
        path = self._path(rel)
        if not self._is_there(rel):
            return None
        if os.path.isdir(path) and not os.path.islink(path):
            return "a folder"
        st = _stamp(path)
        return was if stamps.get(rel) == st and st[0] > READ_MAX else \
            big[rel][1] if rel in big and big[rel][0] == st else self._digest(path)

    def _one(self, rel, row, stamps, big, held, moved, lost, no, folds) -> None:
        was, new, before, after = row
        path = self._path(rel)
        self.probe(f"file {rel}")
        try:
            now = self._now(rel, was, stamps, big)
            waits = new is not None and os.path.lexists(self._new(rel))
            if now == new:
                if new is not None and before and after and before[0] != after[0]:
                    self._mode(path, after[0])
            elif new is not None and not waits and now != was:
                pass                        # it is in, and was edited since
            elif now != was:
                moved.append(rel)
            elif new is None:
                gitnotes.deleted(self.folder, rel)
                os.remove(path)
                self._names[rel.rpartition("/")[0]].discard(rel.rpartition("/")[2])
                self._empty_folders(rel)
            elif now is None and os.path.lexists(path):   # main.json, and Main.json is there
                if _fold(rel) in {_fold(h) for h in held}:
                    held[rel] = f"{rel} waits for the other name"
                else:
                    no[rel] = ("twin", f"{rel}: this PC takes another file for the same name")
            elif not waits:
                lost.append(rel)
            else:
                parent, _s, name = rel.rpartition("/")
                if parent and not os.path.isdir(os.path.join(self.folder, parent)):
                    os.makedirs(os.path.join(self.folder, parent), exist_ok=True)
                    self._names.clear()
                    self._is_there(rel)
                if parent and contained(self.folder, parent) is None:
                    raise OSError(errno.ELOOP, "its folder is a link out of the project")
                self._move_in(rel, folds[_fold(rel)] > 1)
                self._names[parent].add(name)
        except (NotADirectoryError, FileExistsError):       # a file is where its folder belongs
            no[rel] = ("folder", f"{rel}: a file is in the way of its folder")
        except PermissionError:
            held[rel] = f"{rel} is open in another program"
        except OSError as exc:
            if new is not None and exc.errno in _NO_SUCH_NAME:
                no[rel] = ("name", f"{rel}: this PC cannot have a file of that name")
            else:
                held[rel] = f"{rel}: {exc.strerror or exc}"

    @staticmethod
    def _mode(path: str, mode: str) -> None:
        if os.name == "posix" and not os.path.islink(path):
            now = os.stat(path).st_mode & 0o777
            os.chmod(path, now | (now & 0o444) >> 2 if mode == "100755" else now & ~0o111)

    def _move_in(self, rel: str, careful: bool) -> None:
        for _ in range(2 if careful else 0):    # (Linux gives a new "plan.md" the name of a
            os.replace(self._new(rel), self._path(rel))     # "Plan.md" just deleted on NTFS)
            self._names.clear()
            if self._is_there(rel):
                return
            os.replace(self._path(rel), self._new(rel))
        os.replace(self._new(rel), self._path(rel))
        if careful:
            self._names.clear()
            self._is_there(rel)

    def _empty_folders(self, rel: str) -> None:
        parent = os.path.dirname(rel)
        while parent:
            try:
                os.rmdir(self._path(parent))
            except OSError:
                return
            self._names.clear()
            parent = os.path.dirname(parent)

    # -- edited while the merge was made -----------------------------------------------------
    def _once_more(self, job: dict, moved: list, no: dict, out: Report) -> dict:
        """That edit is merged with what the merge says of the file. The commit stays what it
        is, and the next one has the edit."""
        self._quiet(moved)
        files = dict(job["files"])
        now = self._look(moved)
        for rel in moved:
            _was, new, before, after = files[rel]
            digest = now[rel][0]
            if digest == "a folder":
                no[rel] = ("folder", f"{rel} is a folder here, and a file at the others")
                continue
            if digest == "?":               # it was written again just now
                continue
            if self._as_committed(before, now[rel]):
                files[rel] = [digest, new, before, after]       # written again, as it was
                continue
            result, copy = digest, False    # what is here stays …
            if digest is None:              # deleted here: what changed there comes
                result = new if (before and before[1]) != (after and after[1]) else None
            elif new is not None and new != digest:
                got = self._merge_now(rel, before, out)
                if got is None:
                    copy = True             # … and the merge's goes to conflicts/
                else:
                    result = _sha(got)
                    self._write_ready(rel, got)
            files[rel] = [digest, result, before, after]
            if copy:
                name = _copy_name(rel, new)
                self._also(rel, name)
                files[name] = [None, new, None, None]
                out.copies.append((rel, name))
            out.merged_again = sorted({*out.merged_again, rel})
        job = {**job, "files": files, "report": {
            "merged_again": out.merged_again, "copies": out.copies}}
        fsync_dir(self.ready)
        _atomic_write(self.journal, json.dumps(job).encode())   # before anything goes over a file
        return job

    def _quiet(self, rels) -> None:
        """Until none of the files was written for a moment: a program that empties a file
        first and then fills it must not be read in between. At most a second."""
        for _ in range(20):
            now = max((_stamp(self._path(r)) or (0, 0))[1] / 1e9 for r in rels)
            if time.time() - now > QUIET or now > time.time() + 1:
                return
            time.sleep(0.05)

    def _merge_now(self, rel, before, out) -> "bytes | None":
        """What is in the folder, merged with the merge's version; None: keep both."""
        kind, path, new = classify(rel).name, self._path(rel), self._new(rel)
        if kind not in (TYPED, DOCUMENT) or rel.startswith(gitmerge.COPIES + "/") \
                or any(os.path.islink(p) or os.path.getsize(p) > READ_MAX for p in (path, new)) \
                or before and (before[0] == "120000" or self.git.size(before[1]) > READ_MAX):
            return None
        with open(path, "rb") as fh:
            mine = fh.read()
        with open(new, "rb") as fh:
            theirs = fh.read()
        base = self.git.blob(before[1]) if before else None
        if kind == DOCUMENT:
            return gitmerge.merge_text(self.git, base or b"", mine, theirs, "theirs")
        got = merge_file(rel, base, mine, theirs, (self.me, Side(version=VERSION)))
        out.aside += [(rel, a.data, a.why) for a in got.aside]
        return got.data if got.merged else mine

    def _write_ready(self, rel: str, raw: bytes) -> None:
        new = self._new(rel)
        mode = os.stat(new).st_mode & 0o777
        with open(new + "+", "wb") as fh:
            fh.write(raw)
        os.chmod(new + "+", mode)
        _on_disk(new + "+")
        os.replace(new + "+", new)

    def _also(self, rel: str, name: str) -> None:
        """The merge's version of ``rel`` under a second name, for conflicts/."""
        self._clear(self._new(name))
        try:
            os.link(self._new(rel), self._new(name), follow_symlinks=False)
        except (OSError, NotImplementedError):
            shutil.copy2(self._new(rel), self._new(name), follow_symlinks=False)
            _on_disk(self._new(name))

    # -- the journal ---------------------------------------------------------------------------
    def _open(self, job: dict) -> None:
        """Never while the journal of a hub record is there (recordstate.py), nor the other way
        round: each looks for the other's and puts its own in place under one hold of the
        lock. So there is no state in which both wait."""
        with open(self.journal + ".new", "wb") as fh:
            fh.write(json.dumps(job).encode())
        _on_disk(self.journal + ".new")
        with self.lock.hold("putting in what git brought"):
            if gitnotes.at_work(f"{self.folder}.taking"):
                os.remove(self.journal + ".new")
                raise Busy(errno.EBUSY, "a change from the hub is still going in")
            os.replace(self.journal + ".new", self.journal)
        fsync_dir(self.own)

    def _drop(self) -> None:
        self._clear(self.journal)
        fsync_dir(self.own)
        shutil.rmtree(self.ready, ignore_errors=True)


# --- small things ---------------------------------------------------------------------------

def write_behind(folder: str, notes: dict) -> None:
    path = gitnotes.path(folder, "behind.json")
    if notes:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _atomic_write(path, json.dumps(notes).encode())
    elif os.path.exists(path):
        os.remove(path)
    fsync_dir(os.path.dirname(path))


#: every spelling of ``.git`` that some file system takes for it (git itself refuses them)
_GIT = re.compile(r"(\.git|git~\d+)[ .]*(:.*)?", re.IGNORECASE)
_UNSEEN = dict.fromkeys([*range(0x200c, 0x2010), *range(0x202a, 0x202f), *range(0x206a, 0x2070), 0xfeff])
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"{p}{n}" for p in ("COM", "LPT") for n in range(1, 10))}


def can_have(rel: str) -> bool:
    """Whether this PC can have a file of that name, as far as the name tells. One that leads
    into ``.git`` nobody can."""
    parts = rel.split("/")
    if any(_GIT.fullmatch(q.translate(_UNSEEN)) for p in parts for q in p.split("\\")):
        return False
    return os.name != "nt" or not any(
        p.rstrip(" .") != p or set(p) & set('<>:"\\|?*') or any(c < " " for c in p)
        or p.partition(".")[0].rstrip().upper() in _RESERVED for p in parts)


def _branch_file(folder: str) -> str:
    try:
        with open(os.path.join(folder, ".git", "HEAD"), encoding="utf-8") as fh:
            ref = fh.read().partition("ref: ")[2].strip()
    except OSError:
        return ""
    return os.path.join(folder, ".git", *ref.split("/")) if ref else ""


def _broken(path: str) -> bool:
    """A file with the id of a commit that a power cut has left empty, or full of zeros."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read(100).strip()
    except OSError:
        return False
    return not raw.startswith(b"ref: ") and not (len(raw) >= 40 and raw.isalnum())


def flush_refs(folder: str) -> None:
    """The branch and what was fetched. git before 2.36 does not flush them."""
    branch = _branch_file(folder)
    for path in (branch, branch.replace(os.path.join("refs", "heads"),
                                        os.path.join("refs", "remotes", "origin"))):
        if path and os.path.isfile(path):
            _on_disk(path)
            fsync_dir(os.path.dirname(path))
    fsync_dir(os.path.join(folder, ".git"))


def _said(err: bytes) -> str:
    text = err.decode(errors="replace").strip()
    if ".lock" in text and "File exists" in text:
        return "another git program is working in this folder"
    return next((x for x in text.splitlines() if x.startswith(("fatal:", "error:"))), text[:200])


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def fsync_dir(path: str) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except (FileNotFoundError, NotADirectoryError):
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fold(rel: str) -> str:
    return unicodedata.normalize("NFC", rel).casefold()


def _stamp(path: str) -> "tuple | None":
    try:
        st = os.lstat(path)
    except (OSError, ValueError):
        return None
    return st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns


def _copy_name(rel: str, digest: str) -> str:
    folder, _s, name = rel.removeprefix("conflicts/").rpartition("/")
    stem, ext = os.path.splitext(gitmerge._COPY.sub("", name) or name)
    return "/".join(filter(None, ("conflicts", folder, f"{stem[:150]} (merged {digest[:8]}){ext}")))
