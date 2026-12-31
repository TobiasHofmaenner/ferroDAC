"""The fleets and the troubles that are measured, and the runs over many seeds."""

from __future__ import annotations

import logging
import multiprocessing
import random
from collections import Counter
from concurrent.futures import ProcessPoolExecutor

from .faults import planted
from .sim import run

# An edit every 1.5 s is far more than people do: it finds in an hour what else takes months.
BUSY = dict(gap=1.5)
OUTAGES = dict(gap=8, drop=1 / 200, restart=1 / 600)
SLOW = dict(gap=2, lat=(.5, 5.), merge_time=5.)
SLOW_BROKEN = dict(gap=8, drop=1 / 60, restart=1 / 100, offline=(5., 60.), lat=(.5, 5.),
                   merge_time=5.)
OLD_SCREENS = dict(gap=20, stale=True)      # every layout is open all the time
RESTORED = dict(gap=8, hub_back=1)          # the hub is put back to a backup in the middle
#: git as today, and as it is planned: merged by the library, and an edit is a commit at once
GIT_TODAY = dict(gap=15, drop=1 / 400, restart=1 / 900, settle=3000, git="146")
GIT = {**GIT_TODAY, "git": "library", "fe6": True, "line": True, "first": True}
CLOSED = {**GIT, "closed": (200, 600)}      # most projects are closed most of the time
CLOSED_TODAY = {**GIT_TODAY, "closed": (200, 600)}

SITUATIONS = {k.lower(): v for k, v in list(globals().items())
              if k.isupper() and isinstance(v, dict)}


def fleet(text: str) -> list:
    """"3": three benches of this version; "2+1": and one 1.4.6; "5+4+1": and one 1.4.0;
    "0+3": three 1.4.6."""
    new, old, oldest = (*map(int, text.split("+")), 0, 0)[:3]
    return ["1.5"] * new + ["1.4.6"] * old + ["1.4.0"] * oldest


def rough(seed: int, mixed: bool = False) -> tuple:
    """A random fleet with every trouble at once: (seed, fleet, options)."""
    r = random.Random(seed * 7919)
    n = r.choice([2, 2, 3, 3, 4, 5, 7, 10])
    benches = ["1.5"] * n if not mixed else ["1.5"] + [
        r.choice(["1.5", "1.5", "1.4.6", "1.4.6", "1.4.3", "1.4.0"]) for _ in range(n - 1)]
    o = dict(
        edits=30, gap=r.choice([.5, 1.5, 5, 20]), crash=r.choice([0, .03, .3]),
        midedit=r.choice([0, .05, .3]), drop=r.choice([0, 0, .005, .02]),
        restart=r.choice([0, 0, 1 / 600, 1 / 100]), offline=r.choice([(5., 60.), (5., 300.)]),
        lat=r.choice([(.02, .4), (.02, .4), (.5, 5.)]), merge_time=r.choice([.5, 5.]),
        hold=r.choice([0, 0, .1]), backup=r.choice([None, None, (1, 60, 0.), (1, 60, .5)]),
        hub_restart=r.choice([0, 0, 2]), hub_back=r.choice([0, 0, 0, 1]),
        broken=r.choice([0, 0, 0, 1]), crlf=r.random() < .2, unknown=r.random() < .2,
        skew=r.choice([0, 0, 5.]), slide=r.choice([0, 0, .2]),
        git=r.choice([False, False, "library", "146"]), fe6=r.random() < .5,
        stale=r.random() < .3, hot=r.random() < .3,
        closed=r.choice([None, None, (200, 600)]))
    if not o["git"]:
        o["closed"] = None
    return seed, benches, o


def worst(o: dict) -> str:
    """What to blame for a loss in a rough fleet."""
    return "a hub restored from a backup" if o["hub_back"] else \
        "a damaged file" if o["broken"] else "git as today" if o["git"] == "146" else \
        "git by the library" if o["git"] else "none of these"


def one(job: tuple) -> dict:
    """``job``: (seed, benches, options), and "fault" in the options a planted one."""
    seed, benches, o = job
    o = dict(o)
    with planted(o.pop("fault", None)) as more:
        return {**run(seed, benches, **{**o, **more}), "seed": seed}


def many(jobs, processes: int = 1) -> list:
    if processes < 2:
        return [one(j) for j in jobs]
    # (spawned: pytest has threads, and a process with threads must not be forked)
    with ProcessPoolExecutor(processes, multiprocessing.get_context("spawn"),
                             logging.disable, (logging.CRITICAL,)) as pool:
        return list(pool.map(one, jobs, chunksize=1))


def total(rows) -> Counter:
    t: Counter = Counter()
    for r in rows:
        t.update({k: v for k, v in r.items() if isinstance(v, (int, float))})
    t["most_after_end"] = max(r["after_end"] for r in rows)
    return t


def line(title: str, rows: list) -> str:
    t, settle = total(rows), sorted(r["settle"] for r in rows)
    n, e = len(rows), max(1, t["edits"])

    def part(a, b):
        return f"{a:3d}/{b:<5d}{100 * a / b if b else 0:5.1f}%"
    return (f"{title:20s} edits {t['edits']:5d} | sent/edit {t['sent'] / e:4.2f} refused "
            f"{t['refused'] / e:4.2f} after end/run {t['after_end'] / n:4.1f} (most "
            f"{t['most_after_end']}) | 1.5: lost {part(t['lost_new'], t['edits_new'])} "
            f"({t['untold_new']} not told; told {t['gone']}+{t['undone']}) 1.4: lost "
            f"{part(t['lost_old'], t['edits_old'])} | asked {t['asked']:3d} questions "
            f"{t['questions']:3d} false {t['false']:3d} twice {t['twice']:2d} | differ "
            f"{t['differ']:2d} endless {t['endless']} | same after med {settle[n // 2]:5.1f} "
            f"max {settle[-1]:6.1f} s | crashes {t['crashes']} moved {t['moved']} backups "
            f"{t['backups']}")


def why(rows: list) -> str:
    """Every edit that is lost, with its seed: ``python -m tests.fleet trace`` follows one."""
    return "\n".join(f"seed {r['seed']}: {r['why']}" for r in rows
                     if r["lost_new"] or r["differ"] or r["endless"] or r["twice"])
