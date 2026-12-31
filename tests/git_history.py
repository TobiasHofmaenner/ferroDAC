"""Histories for the tests of core/gitmerge: commits without a folder, made by one
``git fast-import``, so that hundreds of them take no time on Windows either."""

from __future__ import annotations

import json
import subprocess

from ferrodac.core.gitmerge import Git, GitMerge
from ferrodac.core.sharedstate import classify, dump

T0 = 1_766_000_000


def layout(*panels, **more) -> bytes:
    """A layout with a chart per (id, title)."""
    return dump(classify("layouts/x.json"), {"version": 1, "layout": {"panels": [
        {"id": i, "kind": "chart", "title": t, "state": {}} for i, t in panels], **more}})


def project(name="P", **more) -> bytes:
    return dump(classify("project.json"),
                {"id": "a" * 32, "name": name, "description": "", **more})


def panels(raw: bytes) -> list:
    return [(p["id"], p["title"]) for p in json.loads(raw)["layout"]["panels"]]


class History:
    """A repository. ``with History(path) as h``."""

    def __init__(self, path, *how):
        self.path, self.n = str(path), 0
        self.marks: dict = {}
        subprocess.run(["git", "init", "-q", "--bare", *how, self.path], check=True)
        self.p = subprocess.Popen(      # (it takes any name, as a hub does)
            ["git", "-C", self.path, "-c", "core.protectNTFS=false", "-c", "core.protectHFS=false",
             "fast-import", "--quiet"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.p.stdin.close()
        self.p.wait(30)
        self.p.stdout.close()

    def commit(self, changed: dict, *parents, by="A", version="1.5.0", record="", at=None,
               written=None, text="Edited") -> str:
        """The id. ``changed`` against the first parent: ``{path: bytes, None for "deleted", or
        (mode, bytes)}``, and (mode, id) for another repository. ``version`` "": nothing of
        ferroDAC in the message. A minute passes from one commit to the next."""
        self.n += 1
        at = T0 + 60 * self.n if at is None else at
        lines = [f"ferroDAC-Version: {version}", f"Bench: ferrodac@{by}"] if version else []
        lines += [f"ferroDAC-Record: {record}"] if record else []
        message = "\n\n".join(filter(None, (text, "\n".join(lines)))).encode()
        out = [f"commit refs/heads/c{self.n}\nmark :{self.n}\n"
               f"author {by} <{by}@x> {written or at} +0000\n"
               f"committer {by} <{by}@x> {at} +0000\ndata {len(message)}\n".encode(), message, b"\n"]
        out += [f"{'merge' if i else 'from'} {self.marks.get(p, p)}\n".encode()
                for i, p in enumerate(parents)]
        for path, entry in changed.items():
            name = path.replace("\\", "\\\\").replace('"', '\\"').encode("utf-8", "surrogateescape")
            name = b'"' + name + b'"'
            if entry is None:
                out.append(b"D " + name + b"\n")
                continue
            mode, raw = entry if isinstance(entry, tuple) else ("100644", entry)
            if isinstance(raw, str):
                out.append(f"M {mode} {raw} ".encode() + name + b"\n")
            else:
                out += [f"M {mode} inline ".encode() + name + f"\ndata {len(raw)}\n".encode(),
                        raw, b"\n"]
        sha = self._say(b"".join(out) + f"\nget-mark :{self.n}\n".encode())
        self.marks[sha] = f":{self.n}"
        return sha

    def _say(self, what: bytes) -> str:
        self.p.stdin.write(what)
        self.p.stdin.flush()
        return self.p.stdout.readline().decode().strip()

    def git(self, **more) -> Git:
        """(What is not in a finished pack nobody else sees.)"""
        self._say(b"checkpoint\nprogress ready\n")
        return Git(self.path, **more)

    def files(self, commit: str) -> dict:
        with self.git() as git:
            return {r: git.blob(sha) for r, (_mode, sha) in git.tree(commit).items()}

    def merge(self, head: str, theirs: str, bench="", records=(), **more) -> "Merged":
        """``theirs`` into ``head``."""
        with self.git() as git:
            plan = GitMerge(git, records, ("Test", "test@x"), **more).plan(head, theirs, bench)
            return Merged(git, plan)

    def both(self, a: str, b: str, **more) -> "Merged":
        """a's bench merges, and b's: it has to be the same. (If there are copies, then it
        depends on the bench which version is one: ``merge``.)"""
        one, other = self.merge(a, b, **more), self.merge(b, a, **more)
        assert one.entries == other.entries
        assert not one.plan.copies and not other.plan.copies
        return one


class Merged:
    def __init__(self, git: Git, plan):
        self.plan, self.calls = plan, git.calls
        self.entries = git.tree(plan.commit)
        self.files = {r: git.blob(sha) for r, (mode, sha) in self.entries.items()
                      if mode != "160000"}
        (self.commit,) = git.commits("--no-walk=unsorted", plan.commit)
        self.message = git.text("log", "-1", "--format=%B", plan.commit)

    @property
    def copies(self) -> dict:
        return {r: raw for r, raw in self.files.items() if r.startswith("conflicts/")}

    @property
    def rest(self) -> dict:
        return {r: raw for r, raw in self.files.items() if not r.startswith("conflicts/")}
