"""``core/sharedstate`` against random schemas, documents and edits, with fixed seeds.

The rules one by one are in test_sharedstate_rules.py; here is what must hold for any
schema and any edit. The generator and the checker (which shares no code with the
engine) are in sharedstate_random.py. A failure names its seed.
"""

from __future__ import annotations

import dataclasses
import json
import random
import re

import pytest
from sharedstate_random import (
    Checker,
    Writer,
    build,
    canon,
    facts,
    kind_of,
    odd,
    random_spec,
    said,
    tokens,
    without_defaults,
    without_order,
)
from sharedstate_screen import ANNA, BOB, CAROL, SCREEN, as_bytes, merged, screen

from ferrodac.core.sharedstate import CONFLICTS, Change, Side, dump, merge3, open_conflicts

SEEDS = range(500)


def case(seed, share=(.1, .3, .5)):
    """A random schema, a document of it, and what two benches made of it."""
    rng = random.Random(seed)
    spec = random_spec(rng)
    base = Writer(rng, "b").make(spec)
    p = rng.choice(share)
    return rng, spec, base, *(Writer(rng, who).edited(spec, base, p) for who in "on")


def body(doc):
    return {k: v for k, v in doc.items() if k != CONFLICTS}


def each(seeds=SEEDS):
    """The seeds, the current one shown when a test fails."""
    for seed in seeds:
        try:
            yield seed
        except GeneratorExit:
            print("failed at seed", seed)
            raise


# --- one merge --------------------------------------------------------------------------------

def test_nothing_is_lost_and_nothing_invented_whichever_side_is_ours():
    asked = 0
    for seed in each():
        _, spec, base, ours, theirs = case(seed)
        kind = kind_of(spec)
        got = merge3(kind.schema, base, ours, theirs, (ANNA, BOB))
        swapped = merge3(kind.schema, base, theirs, ours, (BOB, ANNA))
        assert dump(kind, got.value) == dump(kind, swapped.value)
        if ours != theirs and base not in (ours, theirs):
            Checker(spec, base, (ours, theirs), got.value).check()
        asked += len(got.conflicts)
    assert asked > 100, "or the edits do not meet, and nothing was tested"


def test_a_side_that_changed_nothing_has_no_say():
    for seed in each():
        _, spec, base, ours, theirs = case(seed)
        schema = build(spec)
        for docs, result in (((base, ours, ours), ours), ((base, base, theirs), theirs),
                             ((base, ours, base), ours), ((None, ours, None), ours)):
            assert merge3(schema, *docs, (ANNA, BOB)).value == result


def test_a_file_deleted_on_one_side_goes_or_comes_back_whole():
    gone = 0
    for seed in each():
        _, spec, base, _, theirs = case(seed, (.02, .1))
        kind = kind_of(spec)
        theirs = said(spec, base, theirs)
        got = merge3(kind.schema, base, None, theirs, (ANNA, BOB)).value
        assert got == merge3(kind.schema, base, theirs, None, (BOB, ANNA)).value
        if got is None:
            gone += 1
            assert not tokens(canon(theirs)) - tokens(canon(base))
        else:
            assert dump(kind, body(got)) == dump(kind, theirs)
            assert [c["field"] for c in got[CONFLICTS]] == [""]
    assert 20 < gone < 400


def test_merging_a_merge_again_changes_nothing():
    """Two benches merge the same two versions; then each meets the other's merge, and
    also the versions it was made of."""
    for seed in each():
        _, spec, base, ours, theirs = case(seed)
        kind = kind_of(spec)
        ours, theirs = said(spec, base, ours), said(spec, base, theirs)
        got = merge3(kind.schema, base, ours, theirs, (ANNA, BOB)).value
        for x, side in ((ours, ANNA), (theirs, BOB), (got, CAROL)):
            again = merge3(kind.schema, base, got, x, (BOB, side)).value
            assert dump(kind, again) == dump(kind, got)
            assert merge3(kind.schema, x, got, x, (BOB, side)).value == got


def test_the_order_of_keys_does_not_matter():
    def has_order(spec):
        return isinstance(spec, dict) and spec.get("ordered") is True or \
            isinstance(spec, (dict, list, tuple)) and any(
                map(has_order, spec.values() if isinstance(spec, dict) else spec))
    done = 0
    for seed in each():
        rng, spec, base, ours, theirs = case(seed)
        if has_order(spec):
            continue
        done += 1
        kind = kind_of(spec)
        got = merge3(kind.schema, base, ours, theirs, (ANNA, BOB)).value
        turned = (without_order(d, rng) for d in (base, ours, theirs))
        assert dump(kind, merge3(kind.schema, *turned, (ANNA, BOB)).value) == dump(kind, got)
    assert done > 100


def damaged(doc, rng, p):
    return {k: odd(v, rng, p) for k, v in doc.items()}


def test_odd_content_never_raises_and_loses_nothing():
    for seed in each(range(1500)):
        rng, spec, base, ours, theirs = case(seed)
        kind = kind_of(spec)
        base, ours, theirs = (damaged(d, rng, rng.choice([.02, .1]))
                              for d in (base, ours, theirs))
        if rng.random() < .3:           # damaged marks, too
            ours = merge3(kind.schema, base, ours, theirs, (ANNA, BOB)).value
            ours = damaged(ours, rng, .02)
        a, b = (dataclasses.replace(s, version=rng.choice([None, "1.4.1", "1.5.0", "x"]),
                                    record=rng.random() < .3) for s in (ANNA, BOB))
        got = merge3(kind.schema, base, ours, theirs, (a, b)).value
        assert canon(got) == canon(merge3(kind.schema, base, theirs, ours, (b, a)).value)
        dump(kind, got)
        open_conflicts(kind.schema, got)
        for side in (ours, theirs):
            assert tokens(canon(body(side))) - tokens(canon(base)) <= tokens(canon(got))


# --- open questions ------------------------------------------------------------------------------

def put(doc, field, value):
    """Sets the field a mark is on, by the path alone, as conflicts.py describes it."""
    def plain(s):
        return s.replace("~3", "]").replace("~2", "[").replace("~1", "/").replace("~0", "~")
    steps = re.findall(r"/?([^/\[\]]+)|\[([^\]]*)\]", field)
    for i, (name, key) in enumerate(steps):
        last = i == len(steps) - 1
        if key.startswith("~>"):                # the source of an input that takes one
            member = plain(key[2:])
            for members in doc.values():
                members[:] = [m for m in members if m != member]
            doc.setdefault(value, []).append(member)
            return
        if name and "+" in name:                # keys that are one value
            for k in name.split("+"):
                doc.pop(k, None)
            doc[name.split("+")[0]] = value
            return
        at = plain(name or key)
        if isinstance(doc, list):
            at = next(i for i, item in enumerate(doc) if item["id"] == at)
        if last:
            if isinstance(doc, list) or isinstance(doc.get(at), dict):
                value = {**doc[at], "unknown": value}
            doc[at] = value
        elif not name and not key:
            return
        else:                                   # nothing there: cleared, for the moment
            doc = doc[at] if isinstance(doc, list) else doc.setdefault(at, {})


@pytest.mark.parametrize("drops", [False, True], ids=["carries the entries", "drops them"])
def test_whoever_edits_a_field_closes_the_question_about_it_and_no_other(drops):
    closed = 0
    for seed in each(range(300)):
        rng, spec, base, ours, theirs = case(seed)
        kind = kind_of(spec)
        marked = merge3(kind.schema, base, ours, theirs, (ANNA, BOB)).value
        fields = [c["field"] for c in marked.get(CONFLICTS, [])]
        if not fields:
            continue
        assert [c["field"] for c in open_conflicts(kind.schema, marked)] == fields
        field = rng.choice(fields)
        edited = json.loads(json.dumps(marked))
        put(edited, field, "new.")
        # A question on or below the edited item is closed with it, or the item changed.
        rest = [f for f in fields if f != field and not field.startswith((f + "/", f + "["))]
        still = [c["field"] for c in open_conflicts(kind.schema, edited)]
        assert field not in still and set(rest) <= {*still, *(f for f in rest if "[~>" in f)}
        closed += 1
        if drops:
            edited.pop(CONFLICTS)
        elsewhere = {**marked, "unknown elsewhere": 1}
        got = merge3(kind.schema, marked, edited, elsewhere, (CAROL, BOB)).value
        left = {c["field"] for c in got.get(CONFLICTS, [])}
        assert field not in left and "new." in canon(got)
        assert not drops or not left
    assert closed > 60


# --- fleets --------------------------------------------------------------------------------------------

SIDES = (ANNA, BOB, CAROL)


def with_changes(side, base, doc):
    return dataclasses.replace(side, changes=(
        Change(side.at, side.ref, side.by, side.bench, before=base, after=doc),))


def of_two(a, b):
    """The side a merge of two makes: the newest change counts."""
    return dataclasses.replace(max(a, b, key=lambda s: s.rank), changes=a.changes + b.changes)


def in_any_order(schema, base, docs, sides):
    """The three ways to bring three benches' work together one after the other."""
    for i, j, k in ((0, 1, 2), (0, 2, 1), (1, 2, 0)):
        first = merge3(schema, base, docs[i], docs[j], (sides[i], sides[j])).value
        yield merge3(schema, base, docs[k], first, (sides[k], of_two(sides[i], sides[j]))).value


def test_three_benches_end_with_the_same_whoever_merges_first():
    """The same content and the same questions. Not promised: the order of a list, what
    is Silent, which bench is named for a deletion, and what follows when one of the
    three made an object into one of another ``kind`` (then it is one value there, and
    the parts of the other two may or may not have been put together before)."""
    def view(spec, base, doc):
        content = facts(spec, without_defaults(spec, base, body(doc)))
        return ({k: v for k, v in content.items() if k[1] not in ("order", "here")},
                {c["field"]: sorted(canon(v.get("value", sorted(v)[-1])) for v in c["values"])
                 for c in doc.get(CONFLICTS, [])})

    def other_kinds(doc):
        return any(len({v["value"].get("kind") for v in c["values"]
                        if isinstance(v.get("value"), dict)}) > 1
                   for c in doc.get(CONFLICTS, []))
    skipped = questions = 0
    for seed in each():
        rng = random.Random(seed)
        spec = random_spec(rng)
        base = Writer(rng, "b").make(spec)
        p = rng.choice([.05, .1, .3])
        docs = [said(spec, base, Writer(rng, who).edited(spec, base, p)) for who in "xyz"]
        sides = [with_changes(s, base, d) for s, d in zip(SIDES, docs, strict=True)]
        ends = list(in_any_order(build(spec), base, docs, sides))
        if any(map(other_kinds, ends)):
            skipped += 1
            continue
        views = [view(spec, base, d) for d in ends]
        questions += len(views[0][1])
        assert views[0] == views[1] == views[2]
    assert skipped < 60 and questions > 100


class Bench:
    """Works on a screen as the app does up to 1.4.6: new panels get the next number."""

    def __init__(self, rng, who):
        self.rng, self.who, self.n, self.last = rng, who, 0, 0

    def token(self):
        self.n += 1
        return f"{self.who}{self.n}."

    def work(self, doc, steps):
        doc, rng = json.loads(json.dumps(doc)), self.rng
        panels, routes = doc["panels"], doc["routes"]
        self.last = max([self.last, *(int(m[1]) for q in panels
                                      if (m := re.fullmatch(r"\w+-(\d+)", q["id"])))])
        for _ in range(steps):
            what = rng.choice(["add", "add", "remove", "title", "route", "route", "group", "log"])
            p = rng.choice(panels) if panels else None
            if what == "add":
                kind = rng.choice(["chart", "chart", "gauge", "box"])
                self.last += 1
                panels.append({"id": f"{kind}-{self.last}", "kind": kind, "made": self.token(),
                               "title": rng.choice(["Pressure", "Water", self.token()])})
                if kind != "box" and rng.random() < .8:
                    self.route(routes, panels[-1])
            elif p is None:
                continue
            elif what == "remove":
                panels.remove(p)
                for sinks in routes.values():
                    sinks[:] = [s for s in sinks if s != p["id"]]
                for q in panels:
                    if q.get("group") == p["id"]:
                        del q["group"]
            elif what == "title":
                p["title"] = self.token()
            elif what == "route" and p["kind"] != "box":
                self.route(routes, p)
            elif what == "group" and p["kind"] != "box":
                boxes = [q["id"] for q in panels if q["kind"] == "box"]
                if boxes:
                    p["group"] = rng.choice(boxes)
            elif what == "log" and p["kind"] == "chart":
                p["state"] = {"log": not p.get("state", {}).get("log", False)}
        doc["routes"] = {s: sorted(sinks) for s, sinks in routes.items() if sinks}
        return doc

    def route(self, routes, p):
        if p["kind"] == "gauge":
            for sinks in routes.values():
                sinks[:] = [s for s in sinks if s != p["id"]]
        sinks = routes.setdefault(self.rng.choice("abcdefgh"), [])
        if p["id"] not in sinks:
            sinks.append(p["id"])


def fed(doc):
    """{the token a panel was made with: the channels in it}"""
    made = {p["id"]: p["made"] for p in doc["panels"]}
    out = {}
    for source, sinks in doc["routes"].items():
        for sink in sinks:
            out.setdefault(made.get(sink, sink), set()).add(source)
    return out


def test_screens_whose_panels_were_numbered_on_two_benches():
    """Every new panel is there with its own channels, and nothing points nowhere."""
    twice = 0
    for seed in each(range(800)):
        rng = random.Random(seed)
        base = Bench(rng, "b").work(screen(), 6)
        ours, theirs = (Bench(rng, who).work(base, rng.randint(1, 6)) for who in "on")
        got = merged(base, ours, theirs)
        text = canon(got)
        ids = {p["id"] for p in got["panels"]}
        assert len(ids) == len(got["panels"])
        had = {p["id"] for p in base["panels"]}
        made = {}
        for doc in (ours, theirs):
            for p in doc["panels"]:
                if p["id"] not in had:
                    made.setdefault(p["id"], []).append(p["made"])
                    assert p["made"] in text, "a new panel is gone"
        twice += sum(len(m) == 2 for m in made.values())
        asked = {c["field"] for c in got.get(CONFLICTS, [])}
        there = {p["made"] for p in got["panels"]}
        for doc in (ours, theirs):
            for token, sources in fed(doc).items():
                new = sources - fed(base).get(token, set())
                if token in there and not any("[~>" in f for f in asked):
                    assert new <= fed(got).get(token, set()), "a channel is gone"
        for p in got["panels"]:
            assert p.get("group", p["id"]) in ids, "in a box that is not there"
        for sinks in got["routes"].values():
            assert set(sinks) <= ids, "routed into nothing"
        # Not promised where a panel is asked to be in one of two boxes, and one of these
        # was deleted: only the question still says that somebody used that box.
        if not any(f.endswith("/group") for f in asked):
            for x, side in ((ours, ANNA), (theirs, BOB)):
                assert merged(base, got, x, (CAROL, side)) == got
    assert twice > 60


def test_a_fleet_that_shares_one_history():
    """Three benches work, pull and push for a while, as with git and one hub: a bench
    that is behind merges, on the last version it had in common, and sometimes somebody
    else pushes first, so that it has to merge once more. In the end every panel somebody
    made is there, unless somebody who had it removed it; and what somebody wrote into a
    panel is in no other one."""
    behind = 0
    for seed in each(range(60)):
        rng = random.Random(seed)
        hub = Bench(rng, "s").work(screen(), 4)
        benches = [Bench(rng, who) for who in "xyz"]
        mine, last = [hub] * 3, [hub] * 3
        sides, clock = [()] * 3, 1_800_000_000
        since: list = []                        # [(position in the hub's history, change)]
        seen = [0] * 3
        removed, made = set(), {p["made"] for p in hub["panels"]}
        own: dict = {}                          # {what is written in a panel: its token}
        one: dict = {}                          # {token: those of the same panel, made twice}
        for _ in range(25):
            i = rng.randrange(3)
            clock += 60
            if rng.random() < .6:
                before = mine[i]
                mine[i] = benches[i].work(before, rng.randint(1, 3))
                sides[i] += (Change(clock, f"c{clock}", "xyz"[i], f"bench {i}",
                                    before=before, after=mine[i]),)
                for p in mine[i]["panels"]:
                    own.setdefault(p["title"], p["made"])
                was, now = ({p["id"]: p["made"] for p in d["panels"]} for d in (before, mine[i]))
                made |= set(now.values())
                for gone in {i for i in was if now.get(i) != was[i]}:   # its questions, too
                    removed |= {was[gone]} | tokens(canon(
                        [c for c in before.get(CONFLICTS, [])
                         if c["field"].startswith(f"panels[{gone}]")]))
                continue
            theirs = tuple(since[seen[i]:])
            if sides[i] and theirs:
                def side(changes):
                    c = changes[-1]
                    return Side(c.at, c.ref, c.by, c.bench, "1.5.0", changes=changes)
                merge = merge3(SCREEN, last[i], mine[i], hub, (side(sides[i]), side(theirs)))
                other = merge3(SCREEN, last[i], hub, mine[i], (side(theirs), side(sides[i])))
                assert as_bytes(merge.value) == as_bytes(other.value)
                for c in merge.conflicts:
                    if c["field"].endswith("/made"):
                        same = set().union(*(one.get(v["value"], {v["value"]})
                                             for v in c["values"]))
                        one.update(dict.fromkeys(same, same))
                if rng.random() < .3:           # somebody else pushed in the meantime
                    behind += 1
                    mine[i], last[i], seen[i] = merge.value, hub, len(since)
                    continue
                hub = merge.value
            elif sides[i]:
                hub = mine[i]
            since += sides[i]
            mine[i] = last[i] = hub
            sides[i], seen[i] = (), len(since)
        text = canon(hub)
        pushed = {t for c in since for t in tokens(canon(c.after["panels"]))}
        for token in (made & pushed) - removed:
            assert token in text, f"{token} is gone"
        for p in hub["panels"]:
            if tokens(canon(p["title"])):
                assert own[p["title"]] in one.get(p["made"], {p["made"]}), \
                    f"{p['title']} was written into another panel"
    assert behind > 40
