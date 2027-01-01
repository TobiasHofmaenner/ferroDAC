"""Random edits on screens that are behind: real windows on one hub, and a book of who changed
what, having seen what (tests/fleet/ledger.py). Nothing may be lost, doubled or asked for
nothing, and a question that was answered by somebody who had it on the screen is closed.

In the second half people also answer in "Changes to decide" (``Answers``): then no value may
count that nobody has chosen, and nobody is asked again about what was decided.

The same hunt with a fault planted in the code must find it. Opt-in: ``-m fleet``, about a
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

from ferrodac.core import decisions, layoutsave
from ferrodac.core import recordmerge as R
from ferrodac.core.recordstate import ProjectRecords
from ferrodac.core.sharedstate import classify, dump
from ferrodac.ui.deciding import Deciding
from tests.fleet.contents import charts, layout_doc, open_marks, panel, slots, tokens_of
from tests.fleet.ledger import Ledger
from tests.harness.two_windows import Bench, Hub, meet, pump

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

    def settle(self) -> None:
        """All are there, and nobody has anything new for anybody."""
        for b in self.benches:
            if not b.online:
                b.connect()
        for _ in range(2):
            for b in self.benches:
                self.save(b)
            meet(*self.benches)

    def end(self) -> Counter:
        self.settle()
        self.judge()
        for b in self.benches:
            b.reopen()
            self.count["shown wrong"] += b.shown() != b.filed()
            b.stop()
        return self.count

    def judge(self) -> None:
        all_files = [self.files(b) for b in self.benches]
        record = R.documents(self.hub.record)
        more = [m for f in [*all_files, record] for m in open_marks(f)]
        lost, _asked, twice = self.book.judge(record, more)
        # (what an answered alternative had replaced itself, went with it)
        went = {(s, k) for s, t in self.book.decided for k in self.book.known(s, [t])}
        lost = [x for x in lost if x[:2] not in went]
        last = {(s, k) for s, t, *_ in lost if self.outvoted(s, t, record)
                for k in self.book.known(s, [t])}
        outvoted = [x for x in lost if x[:2] in last]
        self.count["lost"] = len(lost) - len(outvoted)
        self.count["one of two choices"] = len(outvoted)
        self.count["twice"] = len(twice)
        asked = {tuple(sorted(tokens_of(m))) for _rel, m in more}
        self.count["asked"] = len(asked)
        # (an alternative that was answered can stay in a question, when somebody has added one
        # to it in the same moment: then there is something to ask all the same)
        for_nothing = [q for q in asked if len(q) > 1 and self.needless(q)]
        self.count["asked for nothing"] = len(for_nothing)
        for q in for_nothing:
            print("  ? asked for nothing:", q)
        self.count["differ"] = sum(bool(R.news(f, self.hub.record)) for f in all_files)

    def needless(self, question: tuple) -> bool:
        return all(map(self.book.false_question, combinations(question, 2)))

    def outvoted(self, slot: tuple, token: str, files: dict) -> bool:
        return False


class Answers(Hunt):
    """Somebody answers, too: one question or all of them, from a window that can be a moment
    behind, chooses again, and sees it on his screen at once or a good while later. Nobody
    has to have heard of what the others have chosen. ``hears`` False: what the hub answers
    only arrives when a link comes back."""

    def __init__(self, *args, hears: bool = True):
        super().__init__(*args)
        self.hears = hears
        #: (place, its alternatives, the one that was chosen, by whom, the question), the last
        #: of each PC
        self.chosen: list = []
        self.picked: set = set()                        # all that was ever chosen, and where
        self.rows: dict = {}

    def step(self) -> None:
        for b in self.benches:
            self.follow(b)
        if self.rng.random() < .25:
            b = self.rng.choice(self.benches)
            if self.decide(b, self.rng.random() < .25):
                self.count["decided"] += 1
        else:
            super().step()

    def follow(self, b) -> None:
        """What the window ``b`` has now: a new start is a new one."""
        d = b.w._deciding
        if hasattr(d, "busy"):
            return
        d.busy, real = False, b.w._open_layout
        d._at_work = lambda: "recording" if d.busy else ""

        def opened(path, **how):
            real(path, **how)
            self.opened(b)
        b.w._open_layout = opened
        if not self.hears:
            b.deliver = lambda n=None: Bench.deliver(b) if n is None else 0

    def edit(self, b) -> None:
        """Who has answered about a title knows all that stood there, whatever he does next."""
        super().edit(b)
        slot, token, *_ = self.book.ops[-1]
        title = ("title", *slot[1:])
        where = self.book.at if token.startswith("DEL") else self.book.sees
        where.setdefault((title, token), set()).update(self.had_to_choose(b, title))

    def had_to_choose(self, b, slot: tuple) -> set:
        return {n for c in self.chosen if c[0] == slot and c[3] == b.name for n in c[1]}

    def decide(self, b, all_of_them: bool, rest: bool = False) -> int:
        """How many questions were answered. ``rest``: all that are left, and no mistakes."""
        rng, d = self.rng, b.w._deciding
        if rest or rng.random() < .5:
            self.save(b)
        had = self.rows.get(b.name)
        lists = self.rows[b.name] = decisions.look(d.here(b.project), decisions.Cache())
        if had is not None and not rest and rng.random() < .15:
            lists = had                                 # (the window has not looked again yet)
        questions = [*lists.mine, *lists.others]
        if not questions:
            return 0
        d.busy = not rest and rng.random() < .3
        places = {q.id: self.place(b, q) for q in questions}
        knew = {q.id: self.titles(b, places[q.id]) for q in questions}
        if all_of_them:
            did = d.keep_all(questions)
            picks = [(q, did[q.id].chosen) for q in questions if did[q.id].ok]
        else:
            q = rng.choice(questions)
            n = rng.choice([c.n for c in q.choices if c.possible])
            before = self.files(b)
            got = d.choose(q, n)
            if got.ok and got.again and rng.random() < .3:
                was, n = n, rng.choice([c.n for c in q.choices if c.possible and c.n != n])
                got = d.choose_again(q, n, was)
                assert got.ok, got.text                 # (nothing has happened in between)
                self.count["chose again"] += 1
            picks = [(q, n)] if got.ok else []
            if got.ok and any(c.n == n and c.does == decisions.DELETE for c in q.choices):
                self.deleted(b, places[q.id], before)
        self.answered[b.name].clear()                   # (they were saved with it)
        self.count["refused"] += not picks
        for q, n in picks:
            assert places[q.id], "a chart that is not there any more has been decided about"
            self.chose(b, q, n, places[q.id], knew[q.id])
        b.idle()
        if not d.busy:
            assert pump(b.qapp, cond=lambda: not d._unshown)
        return len(picks)

    def place(self, b, q) -> tuple:
        """Which chart's what. (Two PCs can have given one name to two charts.) (): a row that is
        a moment old is about a chart that has gone since."""
        pid = q.entry["field"].split("[")[1].split("]")[0]
        birth = next((p["state"]["ylabel"] for p in charts(json.loads(b.raw())) if p["id"] == pid), "")
        return ("title" if q.entry["field"].endswith("/title") else "panel", "Main", birth) \
            if birth else ()

    def titles(self, b, slot: tuple) -> set:
        """What ``b`` can know of the titles of this chart: what stands there, and beside it."""
        if not slot:
            return set()
        title, doc = ("title", *slot[1:]), json.loads(b.raw())
        pid, now = next((p["id"], p["title"]) for p in charts(doc) if p["state"]["ylabel"] == slot[2])
        beside = {c[0] for m in self.marks(b) if m["field"].endswith(f"[{pid}]/title")
                  for c in self.claims(m)}
        return self.book.known(title, {now, *beside}) | self.had_to_choose(b, title)

    def chose(self, b, q, n: int, slot: tuple, knew: set) -> None:
        names = {c.n: {decisions.DELETE: "DEL", decisions.KEEP: "KEPT"}.get(
            c.does, c.text.strip("“”")) for c in q.choices}
        pick = names[n]
        self.picked.add((slot, pick))
        self.chosen = [c for c in self.chosen if (c[0], c[3]) != (slot, b.name)] + [
            (slot, {*names.values()}, pick, b.name, self.claims(q.entry), knew)]
        for t in names.values():
            tokens = {o[1] for o in self.book.ops if o[0] == slot and o[1].startswith("DEL")} \
                if t == "DEL" else {t}
            for token in tokens if t != "KEPT" else ():
                (self.book.decided.discard if t == pick else self.book.decided.add)((slot, token))
        self.saw[b.name] = [m for m in self.saw[b.name] if m["field"] != q.entry["field"]]

    @staticmethod
    def claims(entry: dict) -> set:
        """The alternatives of a question: (what, when, which PC)."""
        return {(t if t in ("DEL", "KEPT") else json.loads(t), v.get("at"), v.get("bench"))
                for t, v in zip(tokens_of(entry), entry["values"], strict=True)}

    def deleted(self, b, slot: tuple, before: dict) -> None:
        """He has deleted the chart, and with it what was written there."""
        token, title = f"DELT{next(self.tokens)}", ("title", *slot[1:])
        self.book.answer(before, slot)
        self.book.edit(slot, [slot[2]], token, b.name, time.time())
        there = next(p["title"] for p in charts(json.loads(before[MAIN]))
                     if p["state"]["ylabel"] == slot[2])
        self.book.at[title, token] = self.book.known(title, [there]) | self.had_to_choose(b, title)

    def settle(self) -> None:
        for b in self.benches:
            self.follow(b)
            b.w._deciding.busy = False
        super().settle()
        for b in self.benches:
            self.follow(b)                              # (a link that came back)
            assert pump(b.qapp, cond=lambda b=b: not b.w._deciding._unshown)
        super().settle()

    def end(self) -> Counter:
        """Each answers something before he has heard of the others, then one the rest."""
        self.settle()
        self.judge()
        self.check()
        for b in self.benches:
            self.decide(b, self.rng.random() < .5)
        self.settle()
        self.judge()
        self.check()
        b = self.rng.choice(self.benches)
        while self.decide(b, self.rng.random() < .5, rest=True):
            pass
        self.settle()
        self.check()
        self.count["still open"] += sum(len(self.marks(x)) for x in self.benches)
        self.signs()
        return super().end()

    def needless(self, question: tuple) -> bool:
        """A value that somebody has typed over, and somebody else has chosen since: both count."""
        return super().needless(question) and not self.book.older(question) <= {
            t for _slot, t in self.picked}

    def outvoted(self, slot: tuple, token: str, files: dict) -> bool:
        """Two have chosen differently, and the second answer came when nothing said any more
        that there had been a first: a trace is short-lived. Or the second one has not been heard
        of: what he has chosen is what the hub had anyway. Both had seen both values."""
        picks = {t for s, t in self.picked if s[1:] == slot[1:]}
        now = slots(files)[0].get(("title", *slot[1:]))
        said = self.book.known(("title", *slot[1:]), [now]) | {now, "KEPT"} if now else {"DEL"}
        mine = "DEL" if token.startswith("DEL") else token
        return mine in picks and bool((picks - {mine}) & said)

    def judge(self) -> None:
        was = self.count.copy()
        super().judge()
        for k in ("lost", "twice", "asked for nothing", "differ", "one of two choices"):
            self.count[k] = max(self.count[k], was[k])

    def check(self) -> None:
        """What was decided counts, everywhere, and nobody is asked about it again."""
        files = [b.raw() for b in self.benches]
        self.count["not the same bytes"] += len({*files}) - 1
        doc = json.loads(files[0])
        now = {("title", "Main", p["state"]["ylabel"]): p["title"] for p in charts(doc)}
        births = {p["id"]: p["state"]["ylabel"] for p in charts(doc)}
        for slot, names, pick, *_ in self.chosen:
            others = {c[2] for c in self.chosen if c[0] == slot}
            if slot[0] == "title" and now.get(slot) in names - others:
                self.count["a value that nobody has chosen"] += 1
                self.say(slot, names, pick, now.get(slot))
        for m in self.marks(self.benches[0]):
            path = m["field"].split("[")[1]
            slot = ("title" if path.endswith("/title") else "panel", "Main",
                    births.get(path.split("]")[0]))
            asked = self.claims(m)
            for where, names, pick, by, claims, knew in self.chosen:
                # Two who chose differently are asked. So is who hears of an answer only after
                # he has found the same two values himself: that is another question then, of
                # another PC and another moment, and an answer does not know of it.
                if where != slot or len({c[2] for c in self.chosen if c[0] == slot}) > 1 \
                        or {v[0] for v in asked} - names:
                    continue
                # And who has decided to delete a chart is asked when somebody else had typed
                # a title into it that he could not know, or has chosen one.
                again = all(v in claims or v[0] == pick and v[2] == by for v in asked)
                news = slot[0] == "panel" and pick == "DEL" and self.title_since(slot, by, knew)
                self.count["asked with news" if again and news else
                           "asked again" if again else "asked by two"] += 1
                again = again and not news
                if again:
                    self.say(slot, names, pick, asked)
                break

    def title_since(self, slot: tuple, by: str, knew: set) -> bool:
        title = ("title", *slot[1:])
        return any(o[0] == title and o[2] != by and o[1] not in knew for o in self.book.ops) \
            or any(c[0] == title and c[3] != by for c in self.chosen)

    def say(self, *what) -> None:
        print("  !", *what, [c for c in self.chosen if c[0] == what[0]],
              [o[:3] for o in self.book.ops if o[0][1:] == what[0][1:]])

    def signs(self) -> None:
        """Nothing is to decide any more: the sign is there when the screen shows something
        else than the file, and only then."""
        for b in self.benches:
            d = b.w._deciding
            d.look()
            assert pump(b.qapp, cond=lambda d=d: not (
                d._look_timer.isActive() or d._looking or d._again))
            self.count["sign wrong"] += bool(d.news) != (b.shown() != b.filed())
            self.count["signs"] += bool(d.news)


WRONG = ("lost", "twice", "asked for nothing", "differ", "shown wrong", "answered and still open",
         "a value that nobody has chosen", "asked again", "still open", "not the same bytes",
         "sign wrong")


def hunt(world, seeds, steps=40, benches=2, kind=Hunt, **how) -> Counter:
    total, (qapp, make_window, tmp_path) = Counter(), world
    for seed in seeds:
        h = kind(seed, qapp, make_window, tmp_path / f"{seed}-{benches}", benches, **how)
        for _ in range(steps):
            h.step()
        total += h.end()
    print(dict(total))
    return total


@pytest.fixture
def world(qapp, make_window, tmp_path, monkeypatch):
    monkeypatch.setattr(ProjectRecords, "ANSWER", (0.02, 0.05))
    for name in ("LOOK_MS", "SHOW_MS", "WAIT_MS"):
        monkeypatch.setattr(Deciding, name, 1)
    return qapp, make_window, tmp_path


def test_edits_on_screens_that_are_behind(world):
    got = hunt(world, [11], 60, benches=3) + hunt(world, [21])
    assert not {k: got[k] for k in WRONG if got[k]}, got
    assert got["edits"] > 55 and got["asked"]


def test_people_who_answer(world):
    got = hunt(world, [17], 60, 3, Answers) + hunt(world, [15], 60, 3, Answers, hears=False)
    assert not {k: got[k] for k in WRONG if got[k]}, got
    assert got["decided"] > 5 and got["chose again"]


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


def the_base_forgets_questions(monkeypatch):
    """While this PC has anything unsent: what is answered elsewhere looks like news from here."""
    real = R.next_base

    def next_base(base, now, got):
        out = real(base, now, got)
        for rel in filter(R.is_layout, out):
            if R.entries(out[rel]) and R.differences({rel: got[rel]}, {rel: now.get(rel)}):
                out[rel] = dump(classify(rel), {**json.loads(out[rel]), "_conflicts": [
                    m for m in R.entries(out[rel]) if not any("kept" in v for v in m["values"])]})
        return out
    monkeypatch.setattr(R, "next_base", next_base)


def test_the_hunt_with_answers_finds_who_is_asked_again(world, monkeypatch):
    the_base_forgets_questions(monkeypatch)
    got = hunt(world, [107], 60, 3, Answers)
    assert got["asked again"], got
