"""Longer runs by hand, on six processes.

    python -m tests.fleet run SEEDS SITUATIONS FLEETS [option=value …]
    python -m tests.fleet hunt SEEDS [mixed]
    python -m tests.fleet faults SEEDS SITUATIONS
    python -m tests.fleet trace SEED SITUATION FLEET WORD [option=value …]

SEEDS "36" or "100-200"; SITUATIONS and FLEETS (situations.py) with commas: busy,git 3,2+1;
the options are those of sim.OPTS. ``hunt``: random fleets with every trouble at once.
``trace`` follows one thing, by a word in its name or value, through all files and records:
every run says which edit it has lost and in which seed.
"""

from __future__ import annotations

import ast
import json
import logging
import sys

from ferrodac.core import recordmerge as R

from . import situations as T
from .contents import T0, marks, slots, tokens_of
from .faults import FAULTS
from .sim import World

PROCESSES = 6


def seeds(text):
    a, _, b = text.partition("-")
    return range(int(a), int(b)) if b else range(int(a))


def options(words):
    return {k: ast.literal_eval(v) for k, v in (w.split("=") for w in words)}


def show(title, rows):
    print(T.line(title, rows), flush=True)


def run(which, names, fleets, *more):
    for name in names.split(","):
        for f in fleets.split(","):
            rows = T.many([(s, T.fleet(f), {**T.SITUATIONS[name], **options(more)})
                           for s in seeds(which)], PROCESSES)
            show(f"{name} {f}", rows)
            print(T.why(rows))


def hunt(which, mixed=""):
    jobs = [T.rough(s, bool(mixed)) for s in seeds(which)]
    rows, kinds = T.many(jobs, PROCESSES), {}
    show("random fleets", rows)
    for (_seed, _benches, o), r in zip(jobs, rows, strict=True):
        kinds.setdefault(T.worst(o), []).append(r)
    for kind, part in kinds.items():
        show(kind, part)
    print("differ, or do not end:", [r["seed"] for r in rows if r["differ"] or r["endless"]])


def faults(which, names):
    for name in names.split(","):
        for fault in (None, *FAULTS):
            show(f"{name} {fault}", T.many([(s, T.fleet("3"), {
                **T.SITUATIONS[name], "fault": fault}) for s in seeds(which)], PROCESSES))


def trace(seed, name, f, word, *more):
    w = World(int(seed), T.fleet(f), **{**T.SITUATIONS[name], **options(more)})
    last: dict = {}

    def look():
        for b in (*w.benches, None):
            files, who = (b.get(), b.name) if b else (R.documents(w.hub.rec), "hub")
            now = {str(k): v for k, v in slots(files)[0].items() if word in f"{k} {v}"}
            now.update({f"question {rel} {m['field']}": str(tokens_of(m))
                        for rel, m in marks(files) if word in json.dumps([rel, m])})
            was = last.setdefault(who, {})
            if now != was:
                version = json.loads(files[R.PROJECT]).get("version")
                print(f"{w.sim.now - T0:9.2f} {who:4s} v{version}", {
                    k: (was.get(k), now.get(k)) for k in {**was, **now} if was.get(k) != now.get(k)})
                last[who] = now
    step = w.sim.step

    def watched():
        n = len(w.events)
        step()
        for event in w.events[n:]:
            print("          edit", event)
        look()
    look()
    w.sim.step = watched
    try:
        print(json.dumps(w.go()["why"], default=str, indent=1))
    finally:
        w.close()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    does = {f.__name__: f for f in (run, hunt, faults, trace)}.get((sys.argv + [""])[1])
    if does is None:
        sys.exit(__doc__)
    does(*sys.argv[2:])
