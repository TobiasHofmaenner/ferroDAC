"""Random fleets on one hub project (tests/fleet): it ends, everybody has the same, and no edit
is lost between benches of this version. Fixed seeds, no processes, about half a minute of one
core. The long hunts and the fleets with released versions run with ``-m fleet``."""

from __future__ import annotations

import json
import os

import pytest

from tests.fleet import situations as T
from tests.fleet.contents import PID
from tests.fleet.faults import FAULTS
from tests.harness import fleet as released

#: Seeds in which an edit is lost, and why. The hub's record is then as if it had not been made,
#: but the bench that made it says so.
KNOWN = {("outages", 16): "a layout is deleted while there is still the question whether an "
                          "earlier deletion of it should stand; an edit answers that one"}


def three(name, seeds, **more):
    return [T.one((s, T.fleet("3"), {**T.SITUATIONS[name], **more})) for s in seeds]


@pytest.mark.parametrize("seeds", [range(a, a + 5) for a in range(0, 20, 5)], ids=str)
@pytest.mark.parametrize("name", ["busy", "outages", "closed"])
def test_no_edit_is_lost(name, seeds):
    """Three benches with an edit every 1.5 s; with links that break and apps that restart; and
    with the project closed most of the time, so that much comes by git."""
    rows = three(name, seeds)
    total = T.total(rows)
    assert not total["differ"] and not total["endless"] and not total["untold_new"], T.why(rows)
    assert not [r for r in rows if r["lost_new"] and (name, r["seed"]) not in KNOWN], T.why(rows)
    assert total["edits"] > 200 and total["crashes"] and total["moved"], T.line(name, rows)
    # and it is quiet: hardly more records than edits, and a few after the last one
    assert total["sent"] < total["edits"] and total["most_after_end"] <= 4, T.line(name, rows)


@pytest.mark.parametrize("name, more", [
    ("outages", {"hold": .2, "broken": 1, "crlf": True, "unknown": True,
                 "backup": (1, 60, .5), "slide": .2, "skew": 5.0}),
    ("busy", {"midedit": .3}),
    ("git_today", {"hub_restart": 1, "hub_back": 1}),
])
def test_the_store_in_memory_behaves_as_the_real_one(tmp_path, name, more):
    """The fleets above run on ``MemStore``. The same ones on the disk, event by event."""
    for seed in (1, 2):
        rows = [three(name, [seed], crash=0, **more, disk=disk)
                for disk in (None, tmp_path / str(seed))]
        assert rows[0] == rows[1]


def test_no_edit_is_lost_when_the_power_goes_in_every_third_job(tmp_path):
    """On the disk, where a part of what was not flushed may be there and the rest not."""
    rows = three("busy", range(2), crash=.3, disk=tmp_path / "a") + \
        three("outages", range(2), crash=.3, disk=tmp_path / "b")
    total = T.total(rows)
    assert not total["lost_new"] and not total["differ"] and not total["endless"], T.why(rows)
    assert total["crashes"] > 50


# In which situation a planted mistake shows, and the seeds that are enough for it.
SHOWS = {"ahead": ("busy", range(3)), "replaced": ("busy", range(1)),
         "one_in_50": ("busy", range(6)), "no_questions": ("outages", range(3)),
         "deaf_channels": ("busy", range(3)), "no_journal": ("busy", range(8)),
         "left_alone": ("busy", range(2))}


@pytest.mark.parametrize("fault", FAULTS)
def test_a_planted_mistake_is_noticed(fault):
    name, seeds = SHOWS[fault]
    rows = three(name, seeds, fault=fault)
    total = T.total(rows)
    assert total["lost_new"] + total["twice"] + total["differ"] + total["endless"], \
        T.line(fault, rows)
