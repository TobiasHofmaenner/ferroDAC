"""Planted mistakes, one at a time. A simulation that does not notice them proves nothing.

    with planted("no_journal") as options:      options: the trouble in which it shows
        run(seed, fleet, **{**BUSY, **options})
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

from ferrodac.core import gitbase
from ferrodac.core import recordmerge as R
from ferrodac.core import recordstate as S


def ahead(patch):
    """One bench publishes a version too high, so over a record that it has not seen."""
    publish = S.ProjectRecords._publish

    def higher(self, done):
        publish(self, done)
        if self.me.by == "N0" and done.send:
            self.sent = done.send = {**done.send, "version": done.send["version"] + 1}
            self.store.write("sent", self.sent)
    patch(S.ProjectRecords, "_publish", higher)


def replaced(patch):
    """As up to 1.4.6: the record instead of the merge."""
    patch(R, "take_in", lambda files, base, rec, me, sent=None: R.Merge(
        {**{r: v for r, v in files.items() if r in R.FOLLOWERS}, **R.documents(rec)}))


def now_and_then(patch):
    """One merge in twenty takes the layout of the record."""
    take_in, n = R.take_in, [0]

    def careless(files, base, rec, me, sent=None):
        got = take_in(files, base, rec, me, sent)
        n[0] += 1
        if n[0] % 20 == 0:
            got.files.update({r: v for r, v in R.documents(rec).items() if R.is_layout(r)
                              and r in base and files.get(r) not in (None, base[r])})
        return got
    patch(R, "take_in", careless)


def no_questions(patch):
    """What both have changed is decided, and nobody is asked."""
    take_in = R.take_in

    def silent(*a, **k):
        got = take_in(*a, **k)
        for rel, raw in got.files.items():
            if b"_conflicts" in raw:
                doc = json.loads(raw)
                del doc["_conflicts"]
                got.files[rel] = json.dumps(doc, indent=2).encode()
        return got
    patch(R, "take_in", silent)


def deaf_channels(patch):
    """A changed channel list is no news."""
    news = R.news
    patch(R, "news", lambda files, rec, own=False: [
        r for r in news(files, rec, own) if r != R.SOURCES])


def no_journal(patch):
    """Nobody carries on what a power cut has interrupted."""
    init = S.ProjectRecords.__init__

    def forgets(self, store, *a, **k):
        store.drop("taking")
        init(self, store, *a, **k)
    patch(S.ProjectRecords, "__init__", forgets)
    return {"crash": .3}


def left_alone(patch):
    """A file that was changed during the merge is left as it is, and the record's part of it
    counts as deleted."""
    patch(S, "merge_file", lambda _rel, _was, now, _new, _sides: SimpleNamespace(
        merged=True, data=now, aside=()))
    return {"midedit": .3}


def gits_base(patch):
    """Git merges from its own merge base, whatever both sides have had since."""
    patch(gitbase, "common", lambda lines, key: None)
    return {"gap": 5, "git": "library", "fe6": True, "line": True, "first": True}


FAULTS = {f.__name__: f for f in (
    ahead, replaced, now_and_then, no_questions, deaf_channels, no_journal, left_alone,
    gits_base)}


@contextmanager
def planted(name: "str | None"):
    was = []

    def patch(where, attr, new):
        was.append((where, attr, getattr(where, attr)))
        setattr(where, attr, new)
    try:
        yield FAULTS[name](patch) or {} if name else {}
    finally:
        for where, attr, old in reversed(was):
            setattr(where, attr, old)
