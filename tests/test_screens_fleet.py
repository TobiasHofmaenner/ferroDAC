"""Random edits on screens that are behind: real windows on one hub, and a book of who changed
what, having seen what (tests/fleet/ledger.py). Nothing may be lost, doubled or asked for
nothing, and a question that was answered by somebody who had it on the screen is closed.

The same hunt with a fault planted in the code must find it. Opt-in: ``-m fleet``, under a
minute."""

from __future__ import annotations

import json
import os
import random
import time
from collections import Counter
from dataclasses import replace
from itertools import combinations

import pytest

from ferrodac.core import layoutsave
from ferrodac.core import recordmerge as R
from ferrodac.core.recordstate import ProjectRecords
from tests.fleet.contents import layout_doc, open_marks, panel, slots, tokens_of
from tests.fleet.ledger import Ledger
from tests.harness.two_windows import Bench, Hub, meet

pytestmark = [pytest.mark.ui, pytest.mark.fleet]
MAIN = "layouts/Main.json"


class Hunt:
    def __init__(self, seed: int, qapp, make_window, folder, benches: int):
        self.rng, self.count = random.Random(seed), Counter()
        self.hub = Hub({"Main": layout_doc([panel(f"chart-{i}", f"b{i}", f"t{i}")
                                            for i in range(1, 6)])})
        self.benches = [Bench(qapp, make_window, self.hub, f"N{i}", folder / f"N{i}")
                        for i in range(benches)]
        meet(*self.benches)
        self.book = Ledger(R.documents(self.hub.record))
        self.tokens = iter(range(1, 10 ** 6))
        #: per bench: the questions in the file its screen was built from, and of those the
        #: ones that were answered on the screen since and are not saved yet, {field: question}
        self.saw: dict = {b.name: [] for b in self.benches}
        self.answered: dict = {b.name: {} for b in self.benches}

    def files(self, b) -> dict:
        out = {}
        for rel in ("project.json", "sources.json", MAIN):
            path = os.path.join(b.project.path, rel)
            if os.path.exists(path):
                with open(path, "rb") as fh:
                    out[rel] = fh.read()
        return out

    def shown(self, b) -> dict:
        """{birth: (panel id, panel)}: which chart it is, whatever its id."""
        return {p.state()["ylabel"]: (i, p) for i, p in b.d._panels.items()
                if p.state().get("ylabel")}

    def marks(self, b) -> list:
        return [m for _rel, m in open_marks({MAIN: b.raw()})]

    # -- what happens
    def edit(self, b) -> None:
        rng, token, now = self.rng, f"T{next(self.tokens)}", time.time()
        have = self.shown(b)
        what = rng.choices(["title", "add", "delete"], [8, 2, 1.2])[0] if have else "add"
        if what == "add":
            pid = b.d.add_panel("chart", title="t" + token)
            b.d.panel(pid).apply_config({"ylabel": "b" + token})
            self.book.edit(("panel", "Main", "b" + token), (), "b" + token, b.name, now)
            self.book.sees[("title", "Main", "b" + token), "t" + token] = set()
        else:
            birth = rng.choice(sorted(have))
            pid, p = have[birth]
            title, slot = (("title", "Main", birth),
                           ("title" if what == "title" else "panel", "Main", birth))
            self.answer(b, slot, pid, what)
            if what == "title":
                self.book.edit(slot, [p.title], token, b.name, now)
                b.d.retitle_panel(p, token)
            else:
                self.book.edit(slot, [birth], "DEL" + token, b.name, now)
                self.book.at.setdefault((title, "DEL" + token), set()).update(
                    self.book.known(title, [p.title]))
                b.d.remove_panel(pid)
        b.d._emit_ports()
        self.count["edits"] += 1

    def answer(self, b, slot, pid, what) -> None:
        """An edit of something answers the question about it that was on the screen: its
        alternatives, and not one that has come into the file since."""
        now = self.marks(b)
        there = {m["field"]: tokens_of(m) for m in now}
        known = [{**m, "values": left} for m in self.saw[b.name] if (left := [
            v for v, t in zip(m["values"], tokens_of(m), strict=True)
            if t in there.get(m["field"], ())])]
        if known:
            doc = b.doc()
            doc["_conflicts"] = known
            self.book.answer({**self.files(b), MAIN: json.dumps(doc).encode()}, slot)
            field = f"layout/panels[{pid}]" + ("/title" if what == "title" else "")
            self.answered[b.name].update({m["field"]: m for m in known
                                          if m["field"] == field and m in now})

    def save(self, b) -> None:
        before = {m["field"]: m for m in self.marks(b)}
        b.save()
        after = {m["field"]: tokens_of(m) for m in self.marks(b)}
        for field, known in self.answered[b.name].items():
            # (when the file has the very same question: nothing new to ask about)
            if before.get(field) == known and {*tokens_of(known)} & {*after.get(field, ())}:
                self.count["answered and still open"] += 1
        self.answered[b.name].clear()

    def opened(self, b) -> None:
        self.saw[b.name] = self.marks(b)
        self.answered[b.name].clear()

    def step(self) -> None:
        b, r = self.rng.choice(self.benches), self.rng.random()
        if r < .55:
            self.edit(b)
            if self.rng.random() < .7:
                self.save(b)
        elif r < .80:
            b.deliver(self.rng.choice([1, 1, None]))
        elif r < .84:
            self.save(b)
        elif r < .91:
            self.save(b)
            b.reopen()
            self.opened(b)
        elif r < .95:
            b.disconnect() if b.online else b.connect()
        else:
            self.save(b)
            b.restart(killed=True)
            self.opened(b)

    def end(self) -> Counter:
        for b in self.benches:
            if not b.online:
                b.connect()
        for _ in range(2):
            for b in self.benches:
                self.save(b)
            meet(*self.benches)
        all_files = [self.files(b) for b in self.benches]
        record = R.documents(self.hub.record)
        more = [m for f in [*all_files, record] for m in open_marks(f)]
        lost, _asked, twice = self.book.judge(record, more)
        # (what an answered alternative had replaced itself, went with it)
        went = {(s, k) for s, t in self.book.decided for k in self.book.known(s, [t])}
        self.count["lost"] = len([x for x in lost if x[:2] not in went])
        self.count["twice"] = len(twice)
        asked = {tuple(sorted(tokens_of(m))) for _rel, m in more}
        self.count["asked"] = len(asked)
        # (an alternative that was answered can stay in a question, when somebody has added one
        # to it in the same moment: then there is something to ask all the same)
        self.count["asked for nothing"] = sum(len(q) > 1 and all(
            map(self.book.false_question, combinations(q, 2))) for q in asked)
        self.count["differ"] = sum(bool(R.news(f, self.hub.record)) for f in all_files)
        for b in self.benches:
            b.reopen()
            self.count["shown wrong"] += b.shown() != b.filed()
            b.stop()
        return self.count


WRONG = ("lost", "twice", "asked for nothing", "differ", "shown wrong", "answered and still open")


def hunt(world, seeds, steps=40, benches=2) -> Counter:
    total, (qapp, make_window, tmp_path) = Counter(), world
    for seed in seeds:
        h = Hunt(seed, qapp, make_window, tmp_path / f"{seed}-{benches}", benches)
        for _ in range(steps):
            h.step()
        total += h.end()
    print(dict(total))
    return total


@pytest.fixture
def world(qapp, make_window, tmp_path, monkeypatch):
    monkeypatch.setattr(ProjectRecords, "ANSWER", (0.02, 0.05))
    return qapp, make_window, tmp_path


def test_edits_on_screens_that_are_behind(world):
    got = hunt(world, [11], 60, benches=3) + hunt(world, [21])
    assert not {k: got[k] for k in WRONG if got[k]}, got
    assert got["edits"] > 55 and got["asked"]


def the_base_is_the_file(monkeypatch):
    real = layoutsave.merged

    def merged(*args):
        got = real(*args)
        return replace(got, seen=replace(got.seen, layout=got.layout or got.seen.layout))
    monkeypatch.setattr(layoutsave, "merged", merged)


def the_base_does_not_move(monkeypatch):
    real = layoutsave.merged
    monkeypatch.setattr(layoutsave, "merged", lambda path, doc, seen, *args: replace(
        got := real(path, doc, seen, *args), seen=seen or got.seen))


def the_own_session_knows_no_questions(monkeypatch):
    """Whose value counts is shown this machine's own session, which equals the file."""
    real = layoutsave.seen_of
    monkeypatch.setattr(layoutsave, "seen_of", lambda *args: (
        got := real(*args)) and replace(got, marks=()))


@pytest.mark.parametrize("fault, seed", [
    (the_base_is_the_file, 24), (the_base_does_not_move, 24),
    (the_own_session_knows_no_questions, 22)])
def test_the_hunt_finds(world, monkeypatch, fault, seed):
    fault(monkeypatch)
    got = hunt(world, [seed])
    assert [k for k in WRONG if got[k]], got
