"""Random fleets on one hub project (tests/fleet): it ends, everybody has the same, and no edit
is lost between benches of this version. Fixed seeds, no processes, less than a minute of one
core. Long hunts, and fleets with released versions: test_record_releases.py."""

from __future__ import annotations

import pytest

from tests.fleet import situations as T
from tests.fleet.faults import FAULTS

#: Seeds in which an edit is lost, and why; the bench that made it says so. About one edit in
#: 2,500 meets such a limit. A change in the code moves everything a little, and then it may be
#: another seed: look at it first (``python -m tests.fleet trace``).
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
    assert not total["twice"], T.why(rows)      # (what the base of the next merge is for)
    assert total["edits"] > 200 and total["crashes"] and total["moved"], T.line(name, rows)
    # and it is quiet: hardly more records than edits, and a few after the last one
    assert total["sent"] < total["edits"] and total["most_after_end"] <= 4, T.line(name, rows)


@pytest.mark.parametrize("line", [True, "exact"])
def test_no_edit_is_lost_when_records_and_commits_cross(line):
    """The project is open, and each edit goes out on both ways. The commits name the record
    that is in them, and with the word "exact" (gitbase.SAY_EXACT) a bench also learns from
    them the records that it was too late for."""
    rows = three("git", range(10, 20), line=line)
    total = T.total(rows)
    # (a layout that was deleted in the moment before an app dies can come back: below)
    lost = [op for r in rows for op in r["why"]["lost"]
            if not (op[0][0] == "lay" and op[1].startswith("DEL"))]
    assert not lost and not total["differ"] and not total["endless"], T.why(rows)
    # Without the word one that was away takes a chart for new that everybody has: seed 19.
    assert total["twice"] <= (0 if line == "exact" else 2), T.why(rows)
    assert total["edits"] > 400 and total["crashes"] and total["moved"], T.line("git", rows)


@pytest.mark.parametrize("name, more", [
    ("outages", {"hold": .2, "broken": 1, "crlf": True, "unknown": True,
                 "backup": (1, 60, .5), "slide": .2, "skew": 5.0}),
    ("busy", {"midedit": .3}),
    ("git_today", {"hub_restart": 1, "hub_back": 1}),
])
def test_the_store_in_memory_behaves_as_the_real_one(tmp_path, name, more):
    """The fleets above run on ``MemStore``. The same ones on the disk, event by event."""
    memory, disk = (three(name, (1, 2), crash=0, **more, disk=d) for d in (None, tmp_path))
    assert memory == disk


def test_no_edit_is_lost_when_the_power_goes_in_every_third_job(tmp_path):
    """On the disk, where a part of what was not flushed may be there and the rest not."""
    rows = [r for name in ("busy", "outages")
            for r in three(name, range(2), crash=.3, disk=tmp_path)]
    total = T.total(rows)
    # A layout that was deleted in the moment before can come back: the note that it was meant
    # (gitnotes.deleted) is not flushed, so it may not be on the disk yet.
    lost = [op for r in rows for op in r["why"]["lost"]
            if not (op[0][0] == "lay" and op[1].startswith("DEL"))]
    assert not lost and not total["differ"] and not total["endless"], T.why(rows)
    assert total["crashes"] > 50


@pytest.mark.parametrize("fault", FAULTS)
def test_a_planted_mistake_is_noticed(fault):
    """Within a few seeds: the rare ones show in every third."""
    name = "outages" if fault == "no_questions" else "busy"
    for seed in range(24):
        (row,) = three(name, [seed], fault=fault)
        if row["lost_new"] or row["twice"] or row["differ"] or row["endless"]:
            return
    pytest.fail(f"{fault}: 24 fleets, and nothing was wrong")
