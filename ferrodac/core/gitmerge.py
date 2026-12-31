"""Two commits of a project -> one, beside the folder.

    with Git(folder) as git:
        plan = GitMerge(git, records, me, trailers, subject).plan(head, theirs, bench)
    plan.commit             what the branch is to point to (``theirs`` itself: nothing of our
                            own was to be merged)
    plan.changed            what that changes in the folder, file by file

Only git's objects are read and written (gitobjects.py). No file, no index and no branch
changes; until gitput.py puts the plan into the folder, nothing has happened.

What becomes of a file that both sides have changed depends on its kind (the table in
sharedstate/table.py):

* the project's own files (typed): the library merges them, value by value. Also if git sees
  a change on one side only, and with a base of their own (gitbase.py).
* documents: by lines. If both changed the same lines, ours stays and theirs is copied.
* scripts: never mixed. Ours stays, theirs is copied.
* what a procedure writes again with every run: the later one.
* pictures, data and all others: ours stays, theirs is copied.

A file that only one side has changed is taken as that side has it, and one that is deleted
on one side and changed on the other stays. Copies go to ``conflicts/`` (``copy_name``), and
nobody but the user deletes them there.

Two benches that merge the same two commits get the same files, whichever of the two is
their own, but for the choice which of two versions stays and which one is the copy. That is
why it ends: whoever has nothing to add takes what is there.
"""

from __future__ import annotations

import functools
import os
import re
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from . import gitbase
from . import recordmerge as R
from .gitobjects import Commit, Git, Refused, old, safe
from .projects import is_readme_starter
from .sharedstate import Change, Side, classify, dump, text3
from .sharedstate.files import (
    BYTES,
    CODE,
    DOCUMENT,
    MANAGED,
    REGENERABLE,
    TYPED,
    completed,
)
from .sharedstate.merge3 import numbers
from .sharedstate.table import CONFLICTS_DIR as COPIES
from .sharedstate.text import crlf, read

#: Whether two that add lines at the same place of a document (the end of a log) both keep
#: theirs, the earlier ones first. Else one version stays and the other is copied, as with any
#: other conflict. The project's owner decides, and until then it is off.
KEEP_BOTH_ADDITIONS = False

TYPED_MAX = 16 << 20            # bytes; a larger file of the project's own is merged as bytes
TEXT_MAX = 4 << 20              # a larger document
LINE_MAX = 3000                 # commits of one folder's line that are looked at
CHANGES_MAX = 40                # changes of a file that the library is told of, the newest
RENAMES_MAX = 200               # new documents that are compared to find a renamed one
NAME_MAX = 150                  # bytes, for the path of a copy

Files = Mapping[str, tuple]     # {path: (mode, id)}

_BAD = re.compile(r'[<>:"\\|?*\x00-\x1f]+')                     # not in a name on Windows
_COPY = re.compile(r" \([^()]{1,60} \d{4}-\d\d-\d\d [0-9a-f]{8}\)")     # (see copy_name)


@dataclass
class Plan:
    """What a merge comes to. The lists are for the user and for what follows the merge."""
    head: str                   # what the branch points to, "": nothing is committed yet
    theirs: str
    commit: str
    changed: dict = field(default_factory=dict)     # {path: (entry before, entry after)}
    asked: list = field(default_factory=list)       # new questions: [(file, what about)]
    aside: list = field(default_factory=list)       # unreadable versions: [(file, bytes, why)]
    copies: list = field(default_factory=list)      # [(file, its copy, whose)]
    gone: list = field(default_factory=list)        # questions nobody answered (R.unanswered)
    renamed: dict = field(default_factory=dict)     # {file: {space: {id here: its new id}}}
    repaired: list = field(default_factory=list)    # files an older version had cut short
    how: str = ""               # "" (nothing to do), "fast-forward", "merge", "nothing own"
    first: bool = False         # the two had no common commit
    notes: list = field(default_factory=list)       # for the user, whole sentences


class GitMerge:
    """``records``: [(version, when it was published, {path: bytes})] of the hub records this
    bench knows. ``me``: (name, email) for the commit. ``trailers(files, named)``: the last
    paragraph of a merge's message, for these typed files; ``named`` is the newest record that
    the merged commits name, 0 for none. ``subject``: the first line."""

    def __init__(self, git: Git, records: Any = (), me: "tuple | None" = None,
                 trailers: Callable[[dict, int], str] = lambda files, named: "",
                 subject: str = ""):
        self.git, self.me, self.trailers = git, me, trailers
        self.records = tuple(records)
        self.subject = subject or "Merge branch 'main' of the hub"

    def plan(self, head: str, theirs: str, bench: str = "") -> Plan:
        """The merge of ``theirs`` into ``head``. ``bench``: this one's name, to know its own
        merges by."""
        git = self.git
        if not head:
            return self._compared(Plan("", theirs, theirs, how="fast-forward"),
                                  {}, git.tree(theirs))
        start, past = head, _Past(git, head, theirs)
        if theirs in past.bases:
            return Plan(head, theirs, head)
        if before := past.own_merge(bench):
            start, past = before, _Past(git, before, theirs)
        plan = Plan(head, theirs, theirs, how="fast-forward", first=not past.bases)
        if past.bases:
            plan.commit, plan.repaired = self._repaired(past)
            if plan.repaired:
                past = _Past(git, start, plan.commit)
        ours, files = git.tree(head), git.tree(plan.commit)
        if start not in past.bases:
            files = _Merge(self, past, plan,
                           ours if start == head else git.tree(start), files).run()
        return self._compared(plan, ours, files)

    @staticmethod
    def _typed(git: Git, files: Files, rels: Any) -> dict:
        """{path: bytes} of those of ``rels`` that are the project's own files."""
        return {r: raw for r in rels if r in files and classify(r).name == TYPED
                and (raw := _content(git, files[r])) is not None}

    def _compared(self, plan: Plan, before: Files, after: Files) -> Plan:
        plan.changed = {r: (before.get(r), after.get(r)) for r in sorted(before.keys() | after)
                        if before.get(r) != after.get(r)}
        plan.gone = R.unanswered(*(self._typed(self.git, files, plan.changed)
                                   for files in (before, after)))
        return plan

    def _repaired(self, past: "_Past") -> tuple:
        """(the commit to merge instead of theirs, [files]).

        A 1.4.x that saves a file leaves out what it does not know (a layout's colour scheme,
        open questions). In commits that nobody newer has seen so far that is put back, in a
        commit on top of theirs. Every bench that meets them makes the same commit, to the
        byte, so there are no two repairs to merge. Not in those that have a commit of 1.5
        above them: whoever made it has been here, and may have changed it since."""
        git, theirs = self.git, past.tips[1]
        seen: set = set()
        for c in reversed(past.sides[1]):
            if c.sha in seen or not old(c.version):
                seen |= {c.sha, *c.parents}
        left = [c for c in past.sides[1] if c.sha not in seen]
        files = git.tree(theirs) if left else {}
        new = {}
        for rel, found in sorted(_touched(left, git.changes(left)).items() if left else ()):
            if classify(rel).name == TYPED and rel in files:
                first, before, _after = found[0]
                now = _content(git, files[rel])
                full = completed(rel, _content(git, before), now, Side(first.at))
                if now is not None and full is not None and _says_more(rel, now, full):
                    new[rel] = full
        if not new:
            return theirs, []
        ids = git.store([*new.values()])
        tree = git.write_tree({**files, **{r: (files[r][0], i)
                                           for r, i in zip(new, ids, strict=True)}})
        at = f"@{int(past.sides[1][-1].at)} +0000"
        return git.commit(
            tree, [theirs], "Put back what an older version left out\n\n" + "\n".join(new)
            + f"\n\nferroDAC-Version: {R.VERSION}\n", env={
                f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER") for key, value in (
                    ("NAME", "ferroDAC"), ("EMAIL", "ferrodac@localhost"), ("DATE", at))},
        ), [*new]


class _Past:
    """What happened on the two sides since they parted. A side is a commit that has things the
    other one has not; ``sides`` are all such commits, in order, ours and theirs."""

    def __init__(self, git: Git, head: str, theirs: str):
        self.git, self.tips = git, (head, theirs)
        self.bases = sorted(git.line("merge-base", "--all", head, theirs, ok=(0, 1)).split())
        apart = git.commits(f"{head}...{theirs}")
        ours = {head}
        for c in reversed(apart):
            if c.sha in ours:
                ours.update(c.parents)
        self.sides = ([c for c in apart if c.sha in ours], [c for c in apart if c.sha not in ours])

    def own_merge(self, bench: str) -> str:
        """If our side ends with a merge that this bench has made and nobody has got: what we
        had before it, else "". It lost a race for the server, and such a merge is made anew
        with what came in between. To merge the merge would give another one in every round,
        and its copies once more."""
        last = self.sides[0][-1] if self.sides[0] else None
        if not bench or last is None or last.bench != bench or len(last.parents) != 2 \
                or old(last.version) or any(c.sha == last.parents[1] for c in self.sides[0]):
            return ""
        return last.parents[0]

    @functools.cached_property
    def lines(self) -> tuple:
        """The commits of each folder itself (git's first-parent line), oldest first, from the
        newest one on that is on both. What a merge brought in is no state of the folder."""
        parents = {sha: rest for sha, *rest in map(str.split, self.git.text(
            "rev-list", "--first-parent", "--parents", f"--max-count={2 * LINE_MAX}",
            *self.tips).splitlines())}
        lines: list = [[], []]
        for line, tip in zip(lines, self.tips, strict=True):
            sha = tip
            while sha in parents and len(line) < LINE_MAX:
                line.append(sha)
                sha = next(iter(parents[sha]), "")
        there = set(lines[1])
        meet = next((sha for sha in lines[0] if sha in there), "")
        lines = [line[:line.index(meet) + 1] if meet else line for line in lines]
        known = {c.sha: c for side in self.sides for c in side}
        rest = {sha for line in lines for sha in line} - known.keys()
        if rest:
            known.update((c.sha, c) for c in self.git.commits("--no-walk=unsorted", *rest))
        return tuple([known[sha] for sha in reversed(line)] for line in lines)

    def taken(self, i: int) -> "int | None":
        """The first of these steps that has git's merge base in it."""
        have = set(self.bases)
        for c in self.sides[i]:
            if not have.isdisjoint(c.parents):
                have.add(c.sha)
        return next((n for n, c in enumerate(self.lines[i]) if c.sha in have), None)

    @functools.cached_property
    def changes(self) -> dict:
        """What each commit has changed, {id: {path: (entry before, entry after)}}."""
        return self.git.changes({c.sha: c for commits in (*self.sides, *self.lines)
                                 for c in commits}.values())


def _touched(commits: list, changes: Mapping) -> dict:
    """{path: [(commit, entry before, entry after)]}, without the merges, which only bring
    together what others did."""
    out: dict = {}
    for c in commits:
        for rel, (before, after) in changes.get(c.sha, {}).items() if len(c.parents) < 2 else ():
            out.setdefault(rel, []).append((c, before, after))
    return out


@dataclass(frozen=True)
class _Said:
    """What a version of a typed file says, to compare it with others."""
    facts: Any                  # what a person has put into it
    items: dict                 # {path: the same of one item of a list}, a chart or a bookmark
    everything: Any             # with the open questions; of project.json also what no record has


class _Merge:
    """One merge of two commits that both have something the other one has not. ``out`` is
    the result as it grows, {path: entry}."""

    def __init__(self, job: GitMerge, past: _Past, plan: Plan, ours: Files, theirs: Files):
        self.job, self.git, self.past, self.plan = job, job.git, past, plan
        self.ours, self.theirs = ours, theirs
        self.old = self._base_files()
        self.kinds = {r: classify(r).name for r in sorted(ours.keys() | theirs.keys() | self.old.keys())}
        self.touched = [_touched(side, past.changes) for side in past.sides]
        self.out: dict = {}
        self.records = {n: files for n, _at, files in job.records}
        self.made = {n: at for n, at, _files in job.records}
        self.said = functools.cache(self._said)     # (a state that both had is read once)

    def _base_files(self) -> dict:
        """The files of git's merge base. There can be several, if somebody has pulled from
        another bench's folder. Then per file the version that is newer than what those had in
        common, and of two such ones the same on every bench."""
        trees = [self.git.tree(sha) for sha in self.past.bases]
        if len(trees) < 2:
            return trees[0] if trees else {}
        before = self.git.tree(self.git.line("merge-base", "--octopus", *self.past.bases,
                                             ok=(0, 1)))
        out = {}
        for rel in {r for files in trees for r in files}:
            found = {files.get(rel) for files in trees}
            if len(found) > 1:
                found.discard(before.get(rel))
            out[rel] = min(found, key=str)
        return {r: e for r, e in out.items() if e is not None}

    def run(self) -> dict:
        plan = self.plan
        plan.how = "merge"
        if plan.first:
            self._same_project()
        self._typed_files()
        rest = [r for r in self.kinds if r not in self.done]
        rest = self._scripts(rest)
        both = []
        for rel in rest:
            b, o, t = self._three(rel)
            if o == t or t == b and not plan.first:
                self._take(rel, o)
            elif o == b and not plan.first:
                self._take(rel, t)
            else:
                both.append(rel)
        renamed = [self._renamed(i, [r for r in both if self._three(r)[1 + i] is None])
                   for i in (0, 1)]
        for rel in both:
            self._both_changed(rel, renamed)
        self._no_file_is_a_folder()
        self._commit()
        return self.out

    def _three(self, rel: str) -> tuple:
        return self.old.get(rel), self.ours.get(rel), self.theirs.get(rel)

    def _take(self, rel: str, entry: "tuple | None") -> None:
        if entry is not None:
            self.out[rel] = entry

    def _commit(self) -> None:
        git, past, plan = self.git, self.past, self.plan
        tree = git.write_tree(self.out)
        if tree == past.sides[1][-1].tree and all(c.exact for c in past.sides[0]) \
                and all(map(travels, self.touched[0])):
            # All that we have is hub records, and theirs has the same: nothing to add.
            plan.commit, plan.how = past.tips[1], "nothing own"
            return
        lines = []
        if plan.copies:
            lines.append("Both sides changed: " + ", ".join(
                f"{rel} (copy: {copy})" for rel, copy, _whose in sorted(plan.copies)))
        lines += plan.notes
        if plan.asked:
            lines.append("New questions in: " + ", ".join(sorted({r for r, _w in plan.asked})))
        named = max((c.record or 0 for side in past.sides for c in side), default=0)
        paragraphs = (self.job.subject, "\n".join(lines),
                      self.job.trailers(self.job._typed(git, self.out, self.out), named))
        plan.commit = git.commit(tree, past.tips, "\n\n".join(filter(None, paragraphs)),
                                 self.job.me)

    # -- the project's own files -------------------------------------------------------------
    def _same_project(self) -> None:
        a, b = ((read(_content(self.git, files.get(R.PROJECT)) or b"{}")[0] or {})
                for files in (self.ours, self.theirs))
        if a.get("id") and b.get("id") and a["id"] != b["id"]:
            raise Refused(
                f'the repository belongs to another project, "{b.get("name", "")}". Connect this '
                "one to an empty repository, or open that project from the hub.")

    def _typed_files(self) -> None:
        git, plan = self.git, self.plan
        base, ours, theirs = {}, {}, {}
        self.done = set()
        differ = []
        for rel in (r for r, kind in self.kinds.items() if kind == TYPED):
            _b, *entries = self._three(rel)
            raws = [_content(git, e) for e in entries]
            if any(e and raw is None for e, raw in zip(entries, raws, strict=True)):
                continue                        # a link, or absurdly large
            self.done.add(rel)
            for files, raw in zip((ours, theirs), raws, strict=True):
                if raw is not None:
                    files[rel] = raw
            was = raws[0]
            if entries[0] != entries[1]:
                differ.append(rel)
                was = self._typed_base(rel)
                if was is None and plan.first and None not in raws:
                    # Two histories that have nothing in common: the team's file stays whole,
                    # as if we had not touched it since the base, and ours is copied.
                    was = raws[0]
                    if self.said(rel, entries[0]).facts != self.said(rel, entries[1]).facts:
                        self._copy(rel, entries[0], 0)
            if was is not None:
                base[rel] = was
        for rel in differ:                      # what an older version could not know has not
            for i, mine, other in ((0, ours, theirs), (1, theirs, ours)):       # been deleted
                side = self._side(i, rel)
                if rel in mine and rel in base and other.get(rel) == base[rel] != mine[rel] \
                        and side.changes and old(side.version):
                    full = completed(rel, base[rel], mine[rel], side)
                    if full is not None and _says_more(rel, mine[rel], full):
                        mine[rel] = full
                        plan.repaired.append(rel)
        got = R.merge_trees(base, ours, theirs,
                            lambda rel: (self._side(0, rel), self._side(1, rel)))
        new = []
        for rel, raw in got.files.items():
            stored = [e for e in (self.ours.get(rel), self.theirs.get(rel))
                      if e and _content(git, e) == raw]
            if stored:
                self.out[rel] = (_mode(*self._three(rel)), stored[0][1])
            else:
                new.append(rel)
        for rel, sha in zip(new, git.store([got.files[r] for r in new]), strict=True):
            self.out[rel] = (_mode(*self._three(rel)), sha)
        plan.asked = [(rel, c.get("label") or c["field"]) for rel, c in got.asked if not any(
            ("_conflicts", c["field"]) in R.questions(rel, files[rel])
            for files in (ours, theirs) if rel in files)]
        plan.aside, plan.renamed = got.aside, got.renamed

    def _typed_base(self, rel: str) -> "bytes | None":
        lines = self._lines(rel)
        found = gitbase.common(lines, lambda content: self.said(rel, content).facts)
        if found is None:
            was = _content(self.git, self.old.get(rel))
        elif found[0][0] is None:               # the last thing both had is: no such file
            was = None
        else:
            was = self._one_of(rel, found)
        if was is None or rel not in self.ours or rel not in self.theirs:
            return was
        return self._item_by_item(rel, was, lines)

    def _one_of(self, rel: str, found: tuple) -> bytes:
        """Of versions of a file that say the same: the one for the base."""
        # Not all have the same open questions (a hub record has none of project.json). One
        # that both had with the same ones; if there is none, the base has none. The longest
        # is a folder's own, not what a record says of it.
        both = set.intersection(*({self.said(rel, c).everything for c in side} for side in found))
        same = [c for side in found for c in side if self.said(rel, c).everything in both]
        raw = max((self._raw(c) or b"" for c in same or [*found[0], *found[1]]),
                  key=lambda raw: (len(raw), raw))
        return raw if same else _without_questions(rel, raw)

    def _item_by_item(self, rel: str, was: bytes, lines: gitbase.Lines) -> bytes:
        """The base ``was`` of a file, and in it the same question once more for each chart,
        detector, processor, bookmark and channel that the two sides differ in. A side can have
        had a chart that is still in the other one's last commit, and have deleted it since,
        with no state of the whole file that both went through."""
        ours, theirs = (self.said(rel, files[rel]).items for files in (self.ours, self.theirs))
        base, doc = self.said(rel, was).items, None
        for path in sorted(p for p in ours.keys() | theirs.keys() if ours.get(p) != theirs.get(p)):
            found = gitbase.common(lines, lambda c, p=path: self.said(rel, c).items.get(p))
            content = found[0][-1] if found else self.old.get(rel)
            items = {} if content is None else self.said(rel, content).items
            if items.get(path) != base.get(path):
                doc = doc or read(was)[0] or {}
                R.put_item(doc, path, R.item(read(self._raw(content) or b"")[0], path))
        return was if doc is None else dump(classify(rel), doc)

    def _lines(self, rel: str) -> gitbase.Lines:
        """What the file went through in both folders."""
        steps, contents = zip(*(self._line(i, rel) for i in (0, 1)), strict=True)
        records = {n: d.get(rel) for n, d in self.records.items()} if travels(rel) else {}
        if travels(rel):
            for line, content in zip(steps, contents, strict=True):
                for n, at in gitbase.learnt(line, self.made).items():
                    records.setdefault(n, content[at])
        return gitbase.side_by_side(*(
            gitbase.states(steps[i], contents[i], records, self.made, self.past.taken(i))
            for i in (0, 1)))

    def _line(self, i: int, rel: str) -> tuple:
        """(the steps of one folder, the file's entry after each of them)"""
        steps = [gitbase.Step(c.at, c.record, c.exact) for c in self.past.lines[i]]
        contents: list = []
        now = (self.ours, self.theirs)[i].get(rel)
        found = [(n, self.past.changes.get(c.sha, {}).get(rel))
                 for n, c in enumerate(self.past.lines[i])]
        found = [(n, change) for n, change in found if change]
        if found:                               # what the first change found there
            now = found[0][1][0]
        for n, (_before, after) in found:
            contents += [now] * (n - len(contents))
            now = after
        return steps, contents + [now] * (len(steps) - len(contents))

    def _raw(self, content: Any) -> "bytes | None":
        """``content`` of a state: an entry, or the file as a hub record has it."""
        return _content(self.git, content) if isinstance(content, tuple) else content

    def _said(self, rel: str, content: Any) -> "_Said":
        raw = self._raw(content)
        if raw is None:
            return _Said(content, {}, content)
        facts, asked = R.facts(rel, raw), R.questions(rel, raw)
        everything = hash((frozenset(facts.items()), frozenset(asked.items())))
        if rel == R.PROJECT:            # only what a record says of it, or a state from a record
            rec = R.record_of({rel: raw}, {}, 0)        # and one from a commit never are the same
            raw = R.documents(rec)[rel] if rec["id"] else raw
        return _Said(hash(frozenset(R.facts(rel, raw).items())),
                     {p: hash(frozenset(said)) for p, said in R.items(rel, raw).items()},
                     everything)

    def _side(self, i: int, rel: str) -> Side:
        """Who has changed a file on one side."""
        found = self.touched[i].get(rel, ())
        if not found:
            return Side()
        last = found[-1][0]
        versions = [c.version for c, *_ in found]
        return Side(
            last.at, last.sha[:8], last.by, last.bench,
            None if None in versions else min(versions, key=numbers),
            changes=tuple(Change(c.at, c.sha[:8], c.by, c.bench, before=_content(self.git, b),
                                 after=_content(self.git, a)) for c, b, a in found[-CHANGES_MAX:]))

    # -- scripts -----------------------------------------------------------------------------
    def _scripts(self, rels: list) -> list:
        """The procedures that cannot be merged file by file; what is left of ``rels``.

        A script, its text and its templates are usually files like all others. But if both
        sides have changed the script itself, one side's version of the whole procedure
        stays: a template of the other script would break this one. And one that a side has
        deleted and the other has changed stays complete."""
        units: dict = {}
        for rel in rels:
            if self.kinds[rel] == CODE:
                units.setdefault(_procedure(rel), []).append(rel)
        done: set = set()
        for unit in units.values():
            if self._script(unit):
                done.update(unit)
        return [r for r in rels if r not in done]

    def _script(self, rels: list) -> bool:
        was, *sides = ({r: files[r] for r in rels if r in files}
                       for files in (self.old, self.ours, self.theirs))
        script = [r for r in rels if r.endswith(".py") and sides[0].get(r) != sides[1].get(r)]
        new = [any(files.get(r) != was.get(r) for r in script) for files in sides]
        copied = 0 if self.plan.first else 1
        for i in (0, 1):
            if new[i] and not any(r in sides[i] for r in script) and sides[1 - i] != was:
                copied = i                      # deleted here, changed there
                break
        else:
            if not all(new):
                return False
        stays = sides[1 - copied]
        self.out.update(stays)
        for rel, entry in sides[copied].items():
            if entry not in (stays.get(rel), was.get(rel)):
                self._copy(rel, entry, copied)
        return True

    # -- all others --------------------------------------------------------------------------
    def _both_changed(self, rel: str, renamed: list) -> None:
        kind = self.kinds[rel]
        b, o, t = self._three(rel)
        if o is None or t is None:              # one side has deleted it, or renamed it
            i, left = (0, t) if o is None else (1, o)
            new = renamed[i].get(rel)
            moved = self._merged(b, left, (self.ours, self.theirs)[i][new]) if new and left \
                else None
            self._take(new if moved else rel, moved or left)
            return
        if "160000" in (o[0], t[0]):            # another repository in a folder: which of its
            self.out[rel] = t if self.plan.first else o     # commits it is only a person knows
            self.plan.notes.append(f"{rel} (a git submodule) differs; this PC's stays")
            return
        if _plain(o) and _plain(t):
            merged = None
            if o[1] == t[1] or b and b[1] in (o[1], t[1]):      # at most one new content, and
                merged = t if b and o[1] == b[1] else o         # one side says "may be run"
            elif kind == DOCUMENT and not self.plan.first:
                found = gitbase.common(self._lines(rel), self._words)
                merged = self._merged(found[0][0] if found else b, o, t, self._earlier(rel))
            elif kind == MANAGED:
                merged = self._merged(b, o, t, self._earlier(rel), union=True)
            elif kind == REGENERABLE:
                merged = t if self._earlier(rel) == "ours" else o
            if merged:
                self.out[rel] = (_mode(b, o, t), merged[1])
                return
        # Ours stays. In a first sync the other way round: the team's stays where all have it.
        stays, copied, i = (t, o, 0) if self.plan.first else (o, t, 1)
        self.out[rel] = stays
        self._copy(rel, copied, i)

    def _earlier(self, rel: str) -> str:
        """Which side has changed the file earlier."""
        ours, theirs = ((self._last(i, rel).at, str(files.get(rel)))
                        for i, files in enumerate((self.ours, self.theirs)))
        return "ours" if ours < theirs else "theirs"

    def _last(self, i: int, rel: str) -> Commit:
        """The commit in which side ``i`` got the file as it is."""
        found = self.touched[i].get(rel) or self.touched[1 - i].get(rel)
        return found[-1][0] if found else min((side[-1] for side in self.past.sides if side),
                                              key=lambda c: c.sha)

    def _words(self, entry: tuple) -> Any:
        """What a document says: line ends do not count."""
        raw = _content(self.git, entry, TEXT_MAX)
        return entry if raw is None else raw.replace(b"\r\n", b"\n")

    def _merged(self, b: "tuple | None", o: tuple, t: tuple, earlier: str = "",
                union: bool = False) -> "tuple | None":
        """Three versions of a text -> an entry; None: a conflict, or it is no text."""
        if b and b[1] in (o[1], t[1]):          # (then it can be anything, and is not read)
            return _mode(b, o, t), t[1] if b[1] == o[1] else o[1]
        was, mine, other = (_content(self.git, e, TEXT_MAX) if e else b"" for e in (b, o, t))
        if was is None or mine is None or other is None:
            return None
        merged = merge_text(self.git, was, mine, other, earlier, union)
        return None if merged is None else (_mode(b, o, t), self.git.store([merged])[0])

    def _renamed(self, i: int, gone: list) -> dict:
        """{old name: new name} for those of the files ``gone`` from side ``i`` that it has
        under another name: with the same content, or a document with more than half of its
        lines."""
        files, other = (self.ours, self.theirs)[::1 if i == 0 else -1]
        new = {r: e for r, e in sorted(files.items()) if r not in self.old and r not in other} \
            if gone else {}
        out: dict = {}
        for rel in gone:
            b = self.old.get(rel)
            left = {r: e for r, e in new.items() if r not in out.values()}
            if not b or self.kinds[rel] not in (DOCUMENT, BYTES) or not _plain(b) \
                    or not self.git.size(b[1]):
                continue
            same = [r for r, e in left.items() if e[1] == b[1]]
            texts = [r for r in left if self.kinds[r] == DOCUMENT and _plain(left[r])]
            if same:
                out[rel] = same[0]
            elif self.kinds[rel] == DOCUMENT and len(texts) <= RENAMES_MAX:
                how = {r: _alike(*(_content(self.git, e, TEXT_MAX) for e in (b, left[r])))
                       for r in texts}
                best = max(how, key=lambda r: how[r], default="")
                if best and how[best] > .5:
                    out[rel] = best
        return out

    def _no_file_is_a_folder(self) -> None:
        """One side has a file where the other one has a folder: the file moves away."""
        for rel in sorted(self.out):
            above = rel.rpartition("/")[0]
            while above:
                if above in self.out:
                    entry = self.out.pop(above)
                    self._copy(above, entry, 0 if self.ours.get(above) == entry else 1)
                above = above.rpartition("/")[0]

    def _copy(self, rel: str, entry: tuple, i: int) -> None:
        """What side ``i`` has goes to ``conflicts/``. The name says whose it is and since
        when, and has a part of the content's id: whoever merges the same makes the same."""
        if rel == "README.md" and i == 0 and self.plan.first \
                and is_readme_starter(_content(self.git, entry, TEXT_MAX) or b""):
            return                              # nobody has written anything into it yet
        c = self._last(i, rel)
        whose = _short(c.bench, 24) or "unknown"
        path = copy_name(rel, f"{whose} {time.strftime('%Y-%m-%d', time.gmtime(c.at))} "
                              f"{entry[1][:8]}")
        copy = ("100644" if _plain(entry) else entry[0], entry[1])      # (a copy is not run)
        while any(files.get(path, copy) != copy for files in (self.out, self.ours, self.theirs)):
            path += "~"                         # somebody has changed the copy of that name
        self.out[path] = copy
        self.plan.copies.append((rel, path, c.bench))


# --- a copy, and its name ----------------------------------------------------------------------

def copy_name(rel: str, mark: str) -> str:
    """Where a copy of ``rel`` goes: ``conflicts/docs/notes (A 2026-12-31 3dcbad9c).md``.
    ``mark``: what stands in the brackets. Every PC can have a file of that name. The copy of
    a copy is one of the file it was made from."""
    *folders, name = rel.removeprefix(COPIES + "/").split("/")
    name = _COPY.sub("", name) or name
    stem, dot, ext = name.rpartition(".")
    if not stem or _size(ext) > 16:
        stem, dot, ext = name, "", ""
    tail = f" ({mark}){dot}{_short(ext, 16)}"
    path = [COPIES, *(_short(x, 60) or "-" for x in folders)]
    while _size("/".join(path)) > NAME_MAX // 2:
        path.pop()                              # (the first ones say more about where it was)
    room = NAME_MAX - _size("/".join(path) + "/" + tail)
    return "/".join((*path, (_short(stem, room) or "-") + tail))


def _short(text: str, most: int) -> str:
    """A part of a name that is possible on every PC, ``most`` bytes long: a disk counts
    bytes, or characters."""
    raw = _BAD.sub("-", text).encode("utf-8", "replace")[:max(0, most)]
    return raw.decode("utf-8", "ignore").strip(" .")


def _size(text: str) -> int:
    return len(text.encode("utf-8", "replace"))


# --- texts ---------------------------------------------------------------------------------------

def merge_text(git: Git, was: bytes, mine: bytes, other: bytes, earlier: str = "",
               union: bool = False) -> "bytes | None":
    """Three versions of a text -> one by lines, or None: both sides changed the same lines, or
    it is no text. Line ends do not count, and stay the Windows way where both have them so.

    ``earlier``: which side wrote first, "ours" or "theirs". With it, of two texts of which one
    is the other a moment later that one is taken: two benches that have a live document open
    together both save it. ``union``: where both changed the same lines, both stay."""
    if any(b"\0" in raw[:8000] for raw in (was, mine, other)):      # (how git tells, too)
        return None
    b, o, t = (raw.replace(b"\r\n", b"\n") for raw in (was, mine, other))
    if o == t:                                  # only their line ends differ
        return min(mine, other, key=crlf)
    if b in (o, t):
        return other if b == o else mine
    one, two = sorted((o, t))                   # (the same question on both benches)
    merged = _merge_file(git, b, one, two)
    if merged is None and union:
        one, two = (t, o) if earlier == "theirs" else (o, t)
        merged = _merge_file(git, b, one, two, "--union")
    if merged is None and earlier:
        was_, mine_, other_ = (raw.decode("utf-8", "surrogateescape") for raw in (b, o, t))
        if text3.typed_further(mine_, other_, was_):
            return mine
        if text3.typed_further(other_, mine_, was_):
            return other
        both = text3.merge(was_, mine_, other_, both=earlier) if KEEP_BOTH_ADDITIONS and b \
            else None
        merged = None if both is None else both.encode("utf-8", "surrogateescape")
    if merged is not None and crlf(mine) and crlf(other):
        merged = merged.replace(b"\n", b"\r\n")
    return merged


def _merge_file(git: Git, was: bytes, one: bytes, other: bytes, *how: str) -> "bytes | None":
    with tempfile.TemporaryDirectory(prefix="ferrodac-") as folder:
        names = [os.path.join(folder, n) for n in ("one", "base", "other")]
        for name, raw in zip(names, (one, was, other), strict=True):
            with open(name, "wb") as fh:
                fh.write(raw)
        got = git.cmd("merge-file", "-p", "-q", *how, *names, check=False)
    return got if git.last.returncode == 0 else None


def _alike(a: "bytes | None", b: "bytes | None") -> float:
    """How much of two texts is the same lines, 0 to 1."""
    if not a or not b:
        return 0.0
    x, y = (Counter(raw.replace(b"\r\n", b"\n").split(b"\n")) for raw in (a, b))
    return sum(n * (len(line) + 1) for line, n in (x & y).items()) / max(len(a), len(b))


# --- entries, and typed files ------------------------------------------------------------------

def _plain(entry: "tuple | None") -> bool:
    return entry is not None and entry[0] in ("100644", "100755")


def _content(git: Git, entry: "tuple | None", limit: int = TYPED_MAX) -> "bytes | None":
    """None also for what is no plain file, or too large."""
    return git.blob(entry[1], limit) if entry and _plain(entry) else None


def _mode(b: "tuple | None", o: "tuple | None", t: "tuple | None") -> str:
    """"May be run" is a change of its own, and the content another one."""
    was, ours, theirs = (e[0] if e else None for e in (b, o, t))
    if ours is None or theirs is None or ours == theirs:
        return ours or theirs or was or "100644"
    return theirs if ours == was else ours if theirs == was else max(ours, theirs)


def _says_more(rel: str, was: bytes, now: bytes) -> bool:
    """Whether a person would see a difference (not: a key that holds nothing)."""
    a, b = ({k: v for k, v in R.facts(rel, raw).items() if v not in ("{}", "[]", '""', "null")}
            for raw in (was, now))
    return a != b or R.questions(rel, was) != R.questions(rel, now)


def _without_questions(rel: str, raw: bytes) -> bytes:
    doc = read(raw)[0]
    if doc is None or "_conflicts" not in doc:
        return raw
    return dump(classify(rel), {k: v for k, v in doc.items() if k != "_conflicts"})


def travels(rel: str) -> bool:
    """Whether a hub record speaks of the file."""
    return rel in (R.PROJECT, R.SOURCES) or R.is_layout(rel)


def _procedure(rel: str) -> str:
    """What the files of one procedure have in common: ``procedures/<name>.py``,
    ``procedures/<name>.md``, ``procedures/templates/<name>.*``."""
    parts = rel.split("/")
    if len(parts) == 2 or len(parts) == 3 and parts[1] == "templates":
        return parts[-1].partition(".")[0]
    return rel


__all__ = ["COPIES", "KEEP_BOTH_ADDITIONS", "TYPED_MAX", "Git", "GitMerge", "Plan", "Refused",
           "copy_name", "merge_text", "safe", "travels"]
