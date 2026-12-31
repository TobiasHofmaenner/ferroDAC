"""two commits of a project -> one, outside the
folder. Reads commits, writes objects; no working file, no index, no branch is touched.

    plan = GitMerge(repo, records).plan(head, theirs)
    plan.commit          what the branch is to point to (theirs itself: a fast-forward)

Only commands that git 2.30 has. Every git gets its paths and ids over a pipe.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from ferrodac.core import gitbase
from ferrodac.core import recordmerge as R
from ferrodac.core.proc import run_hidden
from ferrodac.core.projects import is_readme_starter
from ferrodac.core.sharedstate import Change, Side, classify, dump
from ferrodac.core.sharedstate.files import (
    BYTES, CODE, DOCUMENT, MANAGED, REGENERABLE, TYPED, completed)
from ferrodac.core.sharedstate import text3
from ferrodac.core.sharedstate.text import read

TYPED_MAX = 16 << 20            # bytes; a larger "typed" file is treated as bytes
TEXT_MAX = 4 << 20              # … a larger document
LINE_MAX = 3000                 # commits of a first-parent line that are looked at
COPIES = "conflicts"
BOTH = bool(os.environ.get("BOTH"))     # OWNER: lines both sides added at one place all stay
PATIENCE = 120.0                # s for one git command that only reads or writes objects
CACHE = 32 << 20                # bytes of small files kept in memory during one merge
_SAFE: dict = {}                # what makes this git write its objects to the disk for good


def safe(git: str, many: bool = False) -> dict:
    """``many``: for a command that can write thousands of objects (add). git before 2.36 can
    only flush one after the other, 4 ms each and more, so there it does not, as today."""
    if git not in _SAFE:
        v = subprocess.run([git, "--version"], capture_output=True, text=True).stdout
        n = tuple(map(int, re.findall(r"\d+", v)[:2]))
        _SAFE[git] = {"core.fsync": "all", "core.fsyncMethod": "batch"} if n >= (2, 36) \
            else {"core.fsyncObjectFiles": "true"}
    return {} if many and "core.fsync" not in _SAFE[git] else _SAFE[git]


_VERSION = re.compile(r"^ferroDAC-Version:[ \t]*(\S+)", re.MULTILINE)
_BENCH = re.compile(r"^Bench:[ \t]*(?:ferrodac@)?(\S+)", re.MULTILINE)
_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_COPY = re.compile(r" \([^()]{1,60} \d{4}-\d\d-\d\d [0-9a-f]{8}\)")


class Refused(Exception):
    """This repository cannot be merged by the app; the text is for the user."""


@dataclass(frozen=True)
class Commit:
    sha: str
    parents: tuple
    tree: str
    at: float
    by: str
    bench: str
    version: "str | None"       # None: 1.4.0, or no ferroDAC
    record: "int | None"
    exact: bool


@dataclass
class Plan:
    """What a merge comes to. ``changed``: {path: ((mode, blob) or None before, after)}
    against ``head``. The rest is for the user and for what follows (``SyncResult``)."""
    head: str
    theirs: str
    commit: str
    changed: dict = field(default_factory=dict)
    asked: list = field(default_factory=list)
    aside: list = field(default_factory=list)
    copies: list = field(default_factory=list)      # [(file, copy, whose)]
    gone: list = field(default_factory=list)
    renamed: dict = field(default_factory=dict)
    repaired: list = field(default_factory=list)    # fields of an older version put back
    how: str = ""                                   # "", "fast-forward", "merge"
    first: bool = False
    notes: list = field(default_factory=list)       # for the user, whole sentences


def old(version) -> bool:
    try:
        return version is None or tuple(map(int, version.split("-")[0].split(".")[:2])) < (1, 5)
    except ValueError:
        return True


class Git:
    """The plumbing. ``env`` for a dry run (another object folder)."""

    def __init__(self, path: str, env: "dict | None" = None, git: str = "git"):
        self.path, self.env, self.git = path, env or {}, git
        self._cat = None
        self._kept: dict = {}
        self.calls = 0

    def cmd(self, *args, data=None, check=True, env=None, config=None, timeout=PATIENCE) -> bytes:
        self.calls += 1
        conf = [x for k, v in {**safe(self.git), "i18n.commitEncoding": "utf-8",
                               **(config or {})}.items() for x in ("-c", f"{k}={v}")]
        r = run_hidden([self.git, "-C", self.path, *conf, *args], input=data,
                       capture_output=True, timeout=timeout,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0",
                            "LC_ALL": "C", **self.env, **(env or {})})
        if check and r.returncode:
            said = r.stderr.decode(errors="replace").strip().splitlines()
            raise RuntimeError(f"git {args[0]}: " + next(
                (x for x in said if x.startswith(("fatal:", "error:"))), (said or ["failed"])[-1]))
        self.last = r
        return r.stdout

    def text(self, *args, **kw) -> str:
        return self.cmd(*args, **kw).decode("utf-8", "surrogateescape")

    def line(self, *args, **kw) -> str:
        return self.text(*args, **kw).strip()

    def blob(self, sha: str, limit: "int | None" = None) -> "bytes | None":
        """The content of a blob; None when it is larger than ``limit``."""
        if sha in self._kept:
            return self._kept[sha]
        if limit is not None and self.size(sha) > limit:
            return None
        raw = self._ask(1, sha)
        if len(raw) < CACHE // 16:
            if sum(map(len, self._kept.values())) > CACHE:
                self._kept.clear()
            self._kept[sha] = raw
        return raw

    def size(self, sha: str) -> int:
        return self._ask(0, sha)

    def _ask(self, what: int, sha: str):
        """One git process answers all questions for sizes (0), another those for contents (1).
        One that says nothing for ``PATIENCE`` (a partial clone, and no network) is ended."""
        if self._cat is None:
            self.calls += 2
            self._cat = [subprocess.Popen(
                [self.git, "-C", self.path, "cat-file", how], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **self.env})
                for how in ("--batch-check", "--batch")]
        p = self._cat[what]
        late = threading.Timer(PATIENCE, p.kill) if what else None      # (a size is local)
        if late:
            late.daemon = True
            late.start()
        try:
            p.stdin.write(sha.encode() + b"\n")
            p.stdin.flush()
            head = p.stdout.readline().split()
            if len(head) != 3:
                raise RuntimeError(f"a part of the history is damaged or missing ({sha})")
            if not what:
                return int(head[2])
            raw = p.stdout.read(int(head[2]))
            p.stdout.read(1)
            return raw
        finally:
            if late:
                late.cancel()

    def write(self, data: bytes) -> str:
        return self.line("hash-object", "-w", "--stdin", data=data)

    def tree(self, commit: "str | None") -> dict:
        """{path: (mode, id)} of all files."""
        if not commit:
            return {}
        out = {}
        for row in self.text("ls-tree", "-r", "-z", "--full-tree", commit).split("\0"):
            if row:
                meta, _tab, path = row.partition("\t")
                mode, _type, sha = meta.split(" ")
                out[path] = (mode, sha)
        return out

    def commits(self, *what) -> list:
        """The commits of a range, oldest first, parents before children."""
        fields = "%H%x01%P%x01%T%x01%at%x01%ct%x01%an%x01%B"
        out = []
        for row in self.text("log", "--topo-order", "--reverse", "-z", "--no-show-signature",
                             f"--format={fields}", *what).split("\0"):
            if not row.strip("\n"):
                continue
            sha, parents, tree, written, committed, by, msg = row.lstrip("\n").split("\x01", 6)
            v, b = _VERSION.search(msg), _BENCH.search(msg)
            v = v and v[1]
            record, exact = gitbase.record_named(msg, float(written), float(committed))
            out.append(Commit(sha, tuple(parents.split()), tree, float(committed), by,
                              b[1] if b else by, None if v in (None, "0.0.0") else v,
                              record, exact))
        return out

    def changes(self, *what) -> dict:
        """{commit: {path: ((mode, id) or None before, the same after)}}, against the first
        parent."""
        out: dict = {}
        now = None
        parts = iter(self.text("log", "-m", "--first-parent", "--root", "--raw", "--no-abbrev",
                               "--no-renames", "-z", "--format=%x01%H", *what).split("\0"))
        for part in parts:
            part = part.lstrip("\n")
            if part.startswith("\x01"):
                now = out.setdefault(part[1:41 if len(part) < 60 else 65].strip(), {})
            elif part.startswith(":") and now is not None:
                m1, m2, b1, b2, _status = part[1:].split(" ")
                now[next(parts)] = (None if m1 == "000000" else (m1, b1),
                                    None if m2 == "000000" else (m2, b2))
        return out

    def close(self) -> None:
        for p in self._cat or ():
            p.stdin.close()
            p.wait()
            p.stdout.close()
        self._cat = None


class GitMerge:
    """One merge. ``records``: [(version, when it was published, {path: bytes})] of the hub
    records this bench knows; ``me``: (name, email) for the commit; ``trailers(files,
    named)``: the text that goes below the message of a merge with these typed files;
    ``named``: the highest record that a commit below it has in it."""

    def __init__(self, git: Git, records=(), me=None, trailers=lambda files, named: "",
                 subject: str = ""):
        self.git, self.me, self.trailers = git, me, trailers
        self.records = {n: docs for n, _at, docs in records}
        self.made = {n: at for n, at, _docs in records}
        self.subject = subject or "Merge branch 'main' of the hub"
        self.said: dict = {}

    # -- the whole -----------------------------------------------------------------------
    def plan(self, head: str, theirs: str, bench: str = "") -> Plan:
        """``head`` "": nothing is committed here yet, all of theirs is new. ``bench``: this
        one; a merge of its own that nobody has got yet is made anew, not merged once more."""
        g = self.git
        bases, last = [], head
        if head and bench:
            c = g.commits("--no-walk", head)[0]
            if len(c.parents) == 2 and c.bench == bench and not old(c.version):
                g.cmd("merge-base", "--is-ancestor", c.parents[1], theirs, check=False)
                if g.last.returncode == 0:
                    g.cmd("merge-base", "--is-ancestor", head, theirs, check=False)
                    if g.last.returncode:
                        head = c.parents[0]
        if head:
            bases = g.line("merge-base", "--all", head, theirs, check=False).split()
            if g.last.returncode > 1:
                raise Refused("git cannot compare the two histories: "
                              + g.last.stderr.decode(errors="replace").strip())
        if theirs in bases:
            return Plan(last, theirs, last, how="")
        tip = theirs
        theirs, repaired = self.repair(head, theirs) if bases else (theirs, [])
        self.bases, self.heads = bases, (head, theirs)
        self.ours, self.theirs = g.tree(head), g.tree(theirs)
        self.old = self._old_tree()
        plan = Plan(head, tip, theirs, repaired=repaired, how="fast-forward",
                    first=bool(head) and not bases)
        if head and head not in bases:
            self.sides = [g.commits(tip, *[f"^{x}" for x in (other, *bases)])
                          for tip, other in ((head, theirs), (theirs, head))]
            self.touched = [self._touched(c) for c in self.sides]
            if plan.first:
                self._same_project()
            self._merge(plan)
        if last != head:                    # the folder has the merge that was not wanted
            plan.head, self.ours = last, g.tree(last)
        self._compare(plan)
        return plan

    def _old_tree(self) -> dict:
        """The files of git's merge base. There can be several (somebody has pulled from
        another bench's folder): then per file the version that is newer than what those
        bases had in common, and of two such ones the same on every bench."""
        g = self.git
        trees = [g.tree(b) for b in self.bases] or [{}]
        if len(trees) == 1:
            return trees[0]
        before = g.tree(g.line("merge-base", "--octopus", *self.bases, check=False))
        out = {}
        for rel in {r for t in trees for r in t}:
            found = {t.get(rel) for t in trees}
            if len(found) > 1:
                found.discard(before.get(rel))
            self._keep(out, rel, min(found, key=str))
        return out

    def _same_project(self) -> None:
        ids = [(read(self._typed(t.get(R.PROJECT)) or b"{}")[0] or {}) for t in (self.ours, self.theirs)]
        if all(d.get("id") for d in ids) and ids[0]["id"] != ids[1]["id"]:
            raise Refused(f'the repository belongs to another project, "{ids[1].get("name", "")}". '
                          "Connect this one to an empty repository, or open that project from the hub.")

    def _touched(self, commits: list) -> dict:
        """{path: [(commit, before, after)]} of the commits that are no merge."""
        out: dict = {}
        if commits:
            plain = {c.sha: c for c in commits if len(c.parents) < 2}
            raw = self.git.text("diff-tree", "--stdin", "-r", "--root", "--raw", "--no-abbrev",
                                "--no-renames", "-z", data="\n".join(plain).encode() + b"\n")
            parts, now = iter(raw.split("\0")), None
            for part in parts:
                if part in plain:
                    now = plain[part]
                elif part.startswith(":"):
                    m1, m2, b1, b2, _s = part[1:].split(" ")
                    out.setdefault(next(parts), []).append(
                        (now, None if m1 == "000000" else b1, None if m2 == "000000" else b2))
        return out

    # -- what older versions did to the files ----------------------------------------------
    def repair(self, head: str, theirs: str) -> tuple:
        """(the commit to merge instead of ``theirs``, [files]). In the commits that only
        1.4.x has seen so far, a file may lack the fields that version does not know. They are
        put back, in one commit on top.

        Every bench that meets the same commits makes the same commit, to the byte, so nobody
        has to merge two repairs. And none that has a newer version's commit above it: whoever
        made that one has been here, and what was put back may have been changed since."""
        g = self.git
        there = g.commits(theirs, f"^{head}")
        seen: set = set()
        for c in reversed(there):               # children before parents
            if c.sha in seen or not old(c.version):
                seen |= {c.sha, *c.parents}
        left = [c for c in there if c.sha not in seen]
        if not left:
            return theirs, []
        tree, new = g.tree(theirs), {}
        self._fill_in(left, tree, new)
        new = {r: raw for r, raw in new.items()
               if r not in tree or _says_more(r, self._typed(tree[r]), raw)}
        if not new:
            return theirs, []
        at = f"@{int(there[-1].at)} +0000"
        who = {f"GIT_{x}_{k}": v for x in ("AUTHOR", "COMMITTER") for k, v in (
            ("NAME", "ferroDAC"), ("EMAIL", "ferrodac@localhost"), ("DATE", at))}
        entries = {r: ((tree.get(r) or ("100644",))[0], g.write(raw)) for r, raw in new.items()}
        return self._commit(theirs, entries, (theirs,), (
            "Put back what an older version left out\n\n" + "\n".join(sorted(new))
            + "\n\nferroDAC-Version: 1.5.0\n"), who), sorted(new)

    def _fill_in(self, left: list, tree: dict, new: dict) -> None:
        touched = self._touched(left)
        for rel in sorted(touched):
            if classify(rel).name != TYPED or rel not in tree:
                continue
            first, before, _after = touched[rel][0]
            now = self._typed(tree[rel])
            was = self._raw(before)
            if was is not None and now is not None:
                new[rel] = completed(rel, was, now, Side(first.at, version=None))

    # -- a real merge
    def _merge(self, plan: Plan) -> None:
        plan.how = "merge"
        out: dict = {}
        every = self.ours.keys() | self.theirs.keys() | self.old.keys()
        self._typed_files(plan, out, every)
        kinds = {rel: classify(rel).name if not rel.startswith(COPIES + "/") else BYTES
                 for rel in sorted(every) if rel not in self.done}
        units: dict = {}
        for rel, kind in kinds.items():
            if kind == CODE:
                units.setdefault(unit(rel), []).append(rel)
        for rels in units.values():
            if self._two_scripts(plan, out, rels):
                for rel in rels:
                    del kinds[rel]
        left = []
        for rel, kind in kinds.items():
            o, t, b = (v.get(rel) for v in (self.ours, self.theirs, self.old))
            if o == t or (t == b and not plan.first):
                self._keep(out, rel, o)
            elif o == b and not plan.first:
                self._keep(out, rel, t)
            else:
                left.append((rel, kind, b, o, t))
        moved = self._moved(left)
        for rel, kind, b, o, t in left:
            self._one(plan, out, rel, kind, b, o, t, moved)
        self._no_file_is_a_folder(plan, out)
        extra = {r: v for r, v in out.items() if v != self.ours.get(r)}
        extra.update({r: None for r in self.ours if r not in out})
        note = self._note(plan)
        typed = {r: raw for r in self.done if r in out and (raw := self._typed(out[r])) is not None}
        if all(c.exact for c in self.sides[0]) and all(map(travels, self.touched[0])) \
                and self._tree(plan.head, extra) == self.git.line("rev-parse", self.heads[1] + "^{tree}"):
            # all we have is records that we took in, and theirs says the same: nothing to add
            plan.commit, plan.how = self.heads[1], "nothing own"
            return
        named = max((c.record or 0 for side in self.sides for c in side), default=0)
        plan.commit = self._commit(plan.head, extra, (plan.head, plan.theirs),
                                   f"{self.subject}\n\n{note}{self.trailers(typed, named)}")

    @staticmethod
    def _keep(out, rel, entry) -> None:
        if entry is not None:
            out[rel] = entry

    # -- typed files: all through the library, also where git sees a change on one side only
    def _typed(self, entry) -> "bytes | None":
        return None if entry is None or entry[0] not in ("100644", "100755") \
            else self.git.blob(entry[1], TYPED_MAX)

    def _typed_files(self, plan, out, every) -> None:
        trees: list = [{}, {}, {}]
        self.done: set = set()
        same: dict = {}
        for rel in every:
            if classify(rel).name != TYPED:
                continue
            o, t = self.ours.get(rel), self.theirs.get(rel)
            raw = [self._typed(e) for e in (o, t)]
            if any(e is not None and r is None for e, r in zip((o, t), raw)):
                continue                # a link, or absurdly large: bytes
            self.done.add(rel)
            for tree, r in zip(trees[1:], raw):
                if r is not None:
                    tree[rel] = r
            if o == t:
                same[rel] = o
                if raw[0] is not None:
                    trees[0][rel] = raw[0]
                continue
            was = self._typed_base(rel)
            if was is None and plan.first and None not in raw:
                # a first sync, and nothing in common: the team's file stays, whole, and
                # ours goes into conflicts/. (As if we had not touched it since the base.)
                was = raw[0]
                if _facts(rel, raw[0]) != _facts(rel, raw[1]):
                    self._copy(plan, out, rel, o, 0)
            if was is not None:
                trees[0][rel] = was
        for rel in sorted(self.done - same.keys()):
            for i in (0, 1):            # what an older version cannot know is not deleted
                b, x, y = (v.get(rel) for v in (trees[0], trees[2 - i], trees[1 + i]))
                side = self._side(i, rel)
                if None not in (b, y) and x == b != y and side.changes and old(side.version):
                    new = completed(rel, b, y, side)
                    if _says_more(rel, y, new):
                        trees[1 + i][rel] = new
                        plan.repaired.append(rel)
        got = R.merge_trees(*trees, lambda rel: (self._side(0, rel), self._side(1, rel)))
        for rel, data in got.files.items():
            entry = self.ours.get(rel) or self.theirs.get(rel)
            for e, tree in ((self.ours.get(rel), trees[1]), (self.theirs.get(rel), trees[2])):
                if e is not None and tree.get(rel) == data and self._typed(e) == data:
                    out[rel] = e        # as it is stored already
                    break
            else:
                out[rel] = (entry[0], self.git.write(data))
        plan.asked = [(rel, c.get("label") or c["field"]) for rel, c in got.asked]
        plan.aside = got.aside
        plan.renamed = got.renamed

    def _typed_base(self, rel) -> "bytes | None":
        lines = self._lines(rel)
        found = gitbase.common(*lines, lambda c: self._says(rel, c))
        if found is gitbase.OLDER:
            was = self._typed(self.old.get(rel))
        else:
            if found is not None:
                found = tuple([self._bytes(c) for c in side] for side in found)
            was = gitbase.typed_base(rel, found, _all, _without_questions, len)
        ours, theirs = (self._typed(v.get(rel)) for v in (self.ours, self.theirs))
        if None in (was, ours, theirs):
            return was
        return by_item(rel, was, ours, theirs, lines, self._bytes, self._typed(self.old.get(rel)))

    def _bytes(self, content) -> "bytes | None":
        """``content``: a file in a hub record, or an entry of a tree."""
        return self._typed(content) if isinstance(content, tuple) else content

    def _says(self, rel, content):
        if not isinstance(content, tuple):
            return _facts(rel, content)
        k = rel, content[1]
        if k not in self.said:
            raw = self._typed(content)
            self.said[k] = content if raw is None else _facts(rel, raw)
        return self.said[k]

    def _lines(self, rel) -> list:
        """The states of one file on both first-parent lines (gitbase.py)."""
        self._read_lines()
        records = {n: d.get(rel) for n, d in self.records.items()} if travels(rel) else {}
        entries = [self._at(line, at, rel) for line, at in self.lines]
        if travels(rel):
            for (line, _at), now in zip(self.lines, entries):
                for n, i in gitbase.learnt([s for _c, s in line], self.made).items():
                    records.setdefault(n, now[i])
        return [gitbase.states([s for _c, s in line], now, records, self.made, taken)
                for (line, _at), now, taken in zip(self.lines, entries, self.taken)]

    def _at(self, line, at, rel) -> list:
        """The entry of ``rel`` after each step, from what the steps changed."""
        first, steps = at
        now, out = None, []
        # before the first step it was what the first change found there, or what it is now
        for c, _s in line:
            if rel in steps.get(c.sha, {}):
                now = steps[c.sha][rel][0]
                break
        else:
            now = first.get(rel)
        for c, _s in line:
            if rel in steps.get(c.sha, {}):
                now = steps[c.sha][rel][1]
            out.append(now)
        return out

    def _read_lines(self) -> None:
        """Both first-parent lines from the commit that is on both, or as far as they go."""
        if hasattr(self, "lines"):
            return
        g, tips = self.git, self.heads
        shas = [g.text("rev-list", "--first-parent", f"--max-count={LINE_MAX}", t).split()
                for t in tips]
        both = set(shas[1])
        meet = next((s for s in shas[0] if s in both), None)
        self.lines, self.taken = [], []
        for tip, line, side, tree in zip(tips, shas, self.sides, (self.ours, self.theirs)):
            upto = line[:line.index(meet) + 1] if meet else line
            known = {c.sha: c for c in side}
            if any(s not in known for s in upto):
                known.update({c.sha: c for c in g.commits(
                    "--first-parent", f"--max-count={len(upto)}", tip)})
            others = {p for s in upto for p in known[s].parents[1:]} - known.keys()
            if others:
                known.update({c.sha: c for c in g.commits("--no-walk=unsorted", *others)})
            steps = []
            for s in reversed(upto):
                c = known[s]
                n = c.record
                if len(c.parents) > 1 and not old(c.version):
                    # what a merge brought in has its records in it
                    n = max([x.record or 0 for x in (c, *(known[p] for p in c.parents[1:]))])
                steps.append((c, gitbase.Step(c.at, n or None, c.exact and n == c.record)))
            self.lines.append((steps, (tree, g.changes(f"--max-count={len(upto)}", tip))))
            self.taken.append(self._has_base(steps, side))

    def _has_base(self, steps, side) -> "int | None":
        """The first step that has git's merge base in it."""
        has = set(self.bases)
        for c in side:                  # parents before children
            if not has.isdisjoint(c.parents):
                has.add(c.sha)
        return next((i for i, (c, _s) in enumerate(steps) if c.sha in has), None)

    def _side(self, i: int, rel: str) -> Side:
        """Who changed a file since the two histories parted, and the oldest version that
        did (merge3 takes no missing field for deleted that this version did not know)."""
        found = self.touched[i].get(rel, ())
        if not found:
            return Side()
        last = found[-1][0]
        versions = [c.version for c, *_ in found]
        v = None if None in versions else min(versions, key=_numbers)
        return Side(last.at, last.sha[:8], last.by, last.bench, v, changes=tuple(
            Change(c.at, c.sha[:8], c.by, c.bench, before=self._raw(b), after=self._raw(a))
            for c, b, a in found[-40:]))

    def _raw(self, sha):
        return None if sha is None else self.git.blob(sha, TYPED_MAX)

    # -- the others
    def _one(self, plan, out, rel, kind, b, o, t, moved) -> None:
        """A file that both sides changed (or a first sync, where both have it)."""
        if o is None or t is None:              # deleted here, changed there, or the other way
            i = 0 if t is None else 1
            here = o or t
            if rel in moved[1 - i]:             # … no: the other side has renamed it
                new = moved[1 - i][rel]
                target = (self.theirs, self.ours)[i][new]
                entry = self._text(b, *((here, target) if i == 0 else (target, here)))
                if entry is not None:
                    out[new] = entry
                    return
            out[rel] = here
            return
        if "160000" in (o[0], t[0]):            # another repository in a folder: only a person
            out[rel] = t if plan.first else o   # who works in it can say which commit it is
            plan.notes.append(f"{rel} (a git submodule) differs; this PC's stays")
            return
        if all(map(_plain, (b, o, t))) and (o[0] != b[0] or t[0] != b[0]):
            mode = t[0] if o[0] == b[0] else o[0]       # "may be run" is one change, the
            b, o, t = ((mode, x[1]) for x in (b, o, t))         # content is another
            if o == t or b in (o, t):
                out[rel] = t if o == b else o
                return
        if _plain(o) and _plain(t):
            if kind == DOCUMENT and not plan.first:
                found = gitbase.common(*self._lines(rel), self._words)
                was = b if found is gitbase.OLDER else found and found[0][0]
                entry = self._text(was, o, t, self._earlier(rel)) if was else None
                if entry is not None:
                    out[rel] = entry
                    return
            elif kind == MANAGED:
                entry = self._text(b, o, t, union=True)
                out[rel] = entry or o
                return
            elif kind == REGENERABLE:           # made by a run of a procedure: the later one
                out[rel] = t if self._earlier(rel) == "ours" else o
                return
        # ours stays, and theirs is put beside it; a first sync the other way round: the
        # team's copy stays where everybody has it
        stay, other, i = (t, o, 0) if plan.first else (o, t, 1)
        out[rel] = stay
        self._copy(plan, out, rel, other, i)

    def _earlier(self, rel) -> str:
        """Which side changed the file earlier; the same on every bench."""
        at = [(self._side(i, rel).at or 0.0, str(tree.get(rel)))
              for i, tree in enumerate((self.ours, self.theirs))]
        return "ours" if at[0] < at[1] else "theirs"

    def _words(self, entry):
        raw = self.git.blob(entry[1], TEXT_MAX)
        return entry[1] if raw is None else raw.replace(b"\r\n", b"\n")

    def _text(self, b, o, t, first: str = "", union: bool = False) -> "tuple | None":
        """Three versions of a text -> an entry, or None: a conflict, or one is no text."""
        raws = [b"" if e is None else self.git.blob(e[1], TEXT_MAX) for e in (b, o, t)]
        if any(r is None for r in raws):
            return None
        merged = merge_text(self.git, *raws, first, union)
        for e, raw in ((o, raws[1]), (t, raws[2])):
            if merged == raw:
                return e
        return None if merged is None else (o[0], self.git.write(merged))

    def _moved(self, left) -> tuple:
        """({old path: new path} on our side, the same on theirs) of files that one side
        renamed and the other edited. git is only asked when there is a candidate."""
        out = []
        for i, tip in enumerate(self.heads):
            gone = {rel for rel, kind, b, o, t in left if b and (o, t)[i] is None
                    and kind in (DOCUMENT, BYTES)}
            found = {}
            if gone and self.bases:
                rows = iter(self.git.text("diff-tree", "-r", "-M", "-z", "--diff-filter=R",
                                          "--raw", min(self.bases), tip).split("\0"))
                for row in rows:
                    if row.startswith(":"):
                        a, b = next(rows), next(rows)
                        if a in gone and (self.theirs, self.ours)[i].get(b) is None:
                            found[a] = b
            out.append(found)
        return tuple(out)

    def _two_scripts(self, plan, out, rels) -> bool:
        """A script with its text and its templates (``rels``). Usually these are files like
        all others. But if both sides changed the script itself, what stays is one side's, all
        of it: a template of the other script would break this one. And a procedure that one
        side has deleted and the other has changed stays as the other has it, complete.
        Whether that was the case."""
        was, mine, other = ({r: v[r] for r in rels if r in v}
                            for v in (self.old, self.ours, self.theirs))
        script = [r for r in rels if r.endswith(".py")]
        new = [any(v.get(r) != was.get(r) for r in script) for v in (mine, other)]
        for v, w, changed in ((mine, other, new[0]), (other, mine, new[1])):
            if changed and not any(r in v for r in script) and w != was:
                out.update(w)                   # v has deleted it, w has not
                return True
        if not all(new) or all(mine.get(r) == other.get(r) for r in script):
            return False
        stay, copy, i = (other, mine, 0) if plan.first else (mine, other, 1)
        out.update(stay)
        for r, e in copy.items():
            if e not in (stay.get(r), was.get(r)):
                self._copy(plan, out, r, e, i)
        return True

    # -- conflicts/
    def _copy(self, plan, out, rel, entry, i) -> None:
        """The version of side ``i`` goes into conflicts/. The name says whose it is, and
        since when; the content makes it unique, so whoever merges the same makes the same."""
        if rel in ("README.md",) and i == 0 and plan.first and self._starter(entry):
            return
        c = (self.touched[i].get(rel) or [(self.sides[i][-1], 0, 0)])[-1][0]
        path = self._copy_path(rel, entry, c)
        while out.get(path) not in (None, (path_mode(entry), entry[1])):
            path = f"{path}~"                   # (somebody has changed the copy of that name)
        out[path] = (path_mode(entry), entry[1])
        plan.copies.append((rel, path, c.bench))

    @staticmethod
    def _copy_path(rel, entry, c: Commit) -> str:
        folder, _s, name = rel.removeprefix(COPIES + "/").rpartition("/")
        name = _COPY.sub("", name) or name      # a copy of a copy is one of the file
        stem, dot, ext = name.rpartition(".") if "." in name[1:] else (name, "", "")
        day = time.strftime("%Y-%m-%d", time.gmtime(c.at))
        whose = _BAD.sub("-", c.bench)[:24].strip(" .") or "unknown"
        tail = f" ({whose} {day} {entry[1][:8]}){dot}{ext}"
        folder = f"{COPIES}/{folder}" if folder else COPIES
        return f"{folder}/{_short(stem, 150 - len(folder) - len(tail))}{tail}"

    def _starter(self, entry) -> bool:
        return is_readme_starter(self.git.blob(entry[1], TEXT_MAX) or b"")

    def _no_file_is_a_folder(self, plan, out) -> None:
        """One side made ``a`` a file, the other a folder: the file moves out of the way."""
        for rel in sorted(out):
            parent = rel.rpartition("/")[0]
            while parent:
                if parent in out:
                    entry = out.pop(parent)
                    self._copy(plan, out, parent, entry, 0 if self.ours.get(parent) == entry else 1)
                parent = parent.rpartition("/")[0]

    # -- the commit
    def _note(self, plan) -> str:
        lines = []
        if plan.copies:
            lines.append("Both sides changed: " + ", ".join(
                f"{a} (copy: {b})" for a, b, _w in sorted(plan.copies)))
        lines += plan.notes
        if plan.asked:
            lines.append("Open questions in: " + ", ".join(sorted({r for r, _f in plan.asked})))
        return "".join(f"{x}\n" for x in lines) + "\n" if lines else ""

    def _commit(self, on: str, extra: dict, parents: tuple, message: str, who=None) -> str:
        tree = self._tree(on, extra)
        conf = {}
        if self.me and who is None:
            conf = {"user.name": self.me[0], "user.email": self.me[1]}
        args = [x for p in parents for x in ("-p", p)]
        return self.git.line("commit-tree", tree, *args, "-F", "-", env=who, config=conf,
                             data=message.encode("utf-8", "surrogateescape"))

    def _tree(self, on: str, extra: dict) -> str:
        with tempfile.TemporaryDirectory(prefix="ferrodac-index-") as d:
            env = {"GIT_INDEX_FILE": os.path.join(d, "index")}
            self.git.cmd("read-tree", on, env=env, config={"core.protectNTFS": "false"})
            if extra:
                self.git.cmd("update-index", "-z", "--index-info", env=env,
                             config={"core.protectNTFS": "false"}, data=b"".join(
                    (f"0 {'0' * len(on)}\t{r}" if e is None else f"{e[0]} {e[1]}\t{r}")
                    .encode("utf-8", "surrogateescape") + b"\0"
                    for r, e in sorted(extra.items(), key=lambda x: (x[1] is not None, x[0]))))
            return self.git.line("write-tree", env=env)

    def _compare(self, plan) -> None:
        now = self.git.tree(plan.commit)
        plan.changed = {r: (self.ours.get(r), now.get(r)) for r in self.ours.keys() | now.keys()
                        if self.ours.get(r) != now.get(r)}
        before, after = ({r: self._typed(v[i]) or b"" for r, v in plan.changed.items()
                          if classify(r).name == TYPED and v[i]} for i in (0, 1))
        plan.gone = R.unanswered(before, after)


def merge_text(git: Git, was: bytes, mine: bytes, other: bytes, first: str = "",
               union: bool = False) -> "bytes | None":
    """Three versions of a text -> one, or None: both sides changed the same lines, or it is no
    text. Line ends do not count, and stay what they are where both sides have the same.

    ``first``: the side ("ours", "theirs") that wrote earlier. With it, one text that is the
    other a moment later wins (two benches in one live document), and with ``BOTH`` the lines
    that both added at one place stay, all of them, the earlier ones first."""
    raws = was, mine, other
    if any(b"\0" in r[:8000] for r in raws):
        return None
    x = [r.replace(b"\r\n", b"\n") for r in raws]
    if x[1] == x[2]:                        # (only their line ends differ)
        return min(mine, other, key=lambda r: (b"\r\n" in r, r))
    if x[0] in x[1:]:
        return other if x[1] == x[0] else mine
    merged = _merge_file(git, *x)
    if merged is None and union:
        merged = _merge_file(git, *x, "--union")
    if merged is None and first:
        t = [r.decode("utf-8", "surrogateescape") for r in x]
        if text3.typed_further(t[1], t[2], t[0]):
            return mine
        if text3.typed_further(t[2], t[1], t[0]):
            return other
        if BOTH and (both := text3.merge(*t, both=first)) is not None:
            merged = both.encode("utf-8", "surrogateescape")
    if merged is not None and all(b"\r\n" in r for r in raws[1:]):
        merged = merged.replace(b"\n", b"\r\n")
    return merged


def _merge_file(git: Git, was, mine, other, *how) -> "bytes | None":
    with tempfile.TemporaryDirectory(prefix="ferrodac-") as d:
        names = []
        for n, r in zip(("ours", "base", "theirs"), (mine, was, other)):
            names.append(os.path.join(d, n))
            with open(names[-1], "wb") as fh:
                fh.write(r)
        got = git.cmd("merge-file", "-p", "-q", *how, *names, check=False)
    return got if git.last.returncode == 0 else None


# --- small things ---------------------------------------------------------------------------

def _plain(e) -> bool:
    return e is not None and e[0] in ("100644", "100755")


def path_mode(e) -> str:
    """The mode of a copy: a script that is only kept is not run."""
    return "100644" if _plain(e) else e[0]


def _numbers(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def _short(stem: str, room: int) -> str:
    raw = stem.encode("utf-8", "surrogateescape")       # (a disk counts bytes, or characters)
    return stem if len(raw) <= room else raw[:max(8, room)].decode("utf-8", "ignore").rstrip(" .")


def _says_more(rel: str, was: "bytes | None", now: bytes) -> bool:
    """Whether a person would see a difference (not: a key that holds nothing)."""
    if was is None or was == now or classify(rel).name != TYPED:
        return was != now
    a, b = ({k: v for k, v in R.facts(rel, raw).items() if v not in ("{}", "[]", '""', "null")}
            for raw in (was, now))
    return a != b or R.questions(rel, was) != R.questions(rel, now)


def travels(rel: str) -> bool:
    """Whether a hub record speaks of the file."""
    return rel in (R.PROJECT, R.SOURCES) or R.is_layout(rel)


def unit(rel: str) -> str:
    """The files of one procedure: ``<stem>.py``, ``<stem>.md``, ``templates/<stem>.*``."""
    parts = rel.split("/")
    if len(parts) == 2 or len(parts) == 3 and parts[1] == "templates":
        return parts[-1].partition(".")[0]
    return rel


def _once(fn):
    seen: dict = {}

    def get(rel, raw):
        k = rel, raw
        if k not in seen:
            if len(seen) > 4000:
                seen.clear()
            seen[k] = fn(rel, raw)
        return seen[k]
    return get


@_once
def _facts(rel, raw):
    if rel == R.PROJECT:                # what a record says of it, or two could not be compared
        rec = R.record_of({rel: raw}, {}, 0)
        raw = R.documents(rec)[rel] if rec["id"] else raw
    return hash(tuple(sorted(R.facts(rel, raw).items())))


def by_item(rel: str, was: bytes, ours: bytes, theirs: bytes, lines, raw_of, older) -> bytes:
    """The base ``was`` of a typed file, and in it the same rule (gitbase.common) once more for
    each chart, detector, processor, bookmark and channel that the two sides differ in. A side
    can have had a chart that is still in the other one's last commit, and have deleted it
    since, with no state of the whole file that both went through.

    ``raw_of``: the bytes of a state's content. ``older``: the file at git's merge base."""
    a, b, new = _items(rel, ours), _items(rel, theirs), None
    said = {id(s.content): raw_of(s.content) for line in lines for s in line}
    for at in sorted(a.keys() | b.keys()):
        if a.get(at, _NONE)[0] == b.get(at, _NONE)[0]:
            continue

        def of(content, at=at):
            raw = said[id(content)]
            return None if raw is None else _items(rel, raw).get(at, _NONE)[0]
        found = gitbase.common(*lines, of)
        if found is None:
            continue
        raw = older if found is gitbase.OLDER else raw_of(found[0][-1])
        item = _items(rel, raw).get(at, _NONE) if raw is not None else _NONE
        if item[0] != _items(rel, was).get(at, _NONE)[0]:
            new = new or read(was)[0]
            _put_item(new, at, item[1])
    return was if new is None else dump(classify(rel), new)


_NONE = (None, None)


@_once
def _items(rel, raw) -> dict:
    """{path of an item of a list: (what a person put into it, the item as it stands there)}"""
    out: dict = {}
    for path, text in R.facts(rel, raw).items():
        i = next((i for i in range(1, len(path) + 1) if R._is_item(path[:i])), None)
        if i:
            out.setdefault(path[:i], []).append((path[i:], text))
    doc = read(raw)[0]
    return {at: (hash(tuple(sorted(v))), _item(doc, at)[2]) for at, v in out.items()}


def _item(doc: dict, at: tuple) -> tuple:
    """(the list, the place in it, the item) of a path like ("layout", "panels", "0 chart-3")."""
    nth, _s, name = at[-1].partition(" ")
    rows: Any = doc
    for k in at[:-1]:
        rows = rows.get(k) if isinstance(rows, dict) else None
    same = [i for i, x in enumerate(rows if isinstance(rows, list) else [])
            if str(next((x[k] for k in ("id", "key", "name") if k in x), None)
                   if isinstance(x, dict) else x) == name]
    i = same[int(nth)] if len(same) > int(nth) else None
    return rows, i, None if i is None else rows[i]


def _put_item(doc: dict, at: tuple, item) -> None:
    rows, i, _was = _item(doc, at)
    if not isinstance(rows, list):
        return
    if i is not None:
        rows[i:i + 1] = [] if item is None else [item]
    elif item is not None:
        rows.append(item)


@_once
def _all(rel, raw):
    return hash((tuple(sorted(R.facts(rel, raw).items())),
                 tuple(sorted(R.questions(rel, raw).items()))))


@_once
def _without_questions(rel, raw):
    doc = read(raw)[0]
    if doc is None or "_conflicts" not in doc:
        return raw
    return dump(classify(rel), {k: v for k, v in doc.items() if k != "_conflicts"})


__all__ = ["Git", "GitMerge", "Plan", "Refused"]
