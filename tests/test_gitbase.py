"""``core/gitbase``: which state of a file two benches have both had last. No git here: a
folder's history is a list of steps, and a file's content is a letter."""

from __future__ import annotations

import pytest

from ferrodac.core import gitbase as B
from ferrodac.core.gitbase import Step

# --- the line in a commit's message -------------------------------------------------------------


@pytest.mark.parametrize("message, says", [
    ("Synced\n\nferroDAC-Version: 1.5.0\nferroDAC-Record: 17", (17, False)),
    ("Synced\n\nferroDAC-Record: 17 exact\nBench: ferrodac@A\n\n", (17, True)),
    ("Synced\r\n\r\nferroDAC-Record: 17 exact\r\n", (17, True)),
    ("Synced\n\nferroDAC-Record: 17 exact and more", (17, True)),   # what a later version adds
    ("Synced\n\nferroDAC-Record: 17 nearly", (17, False)),
    ("Synced\n\nferroDAC-Record: 17\nferroDAC-Record: 17", (17, False)),
    # nothing one can rely on
    ("Synced\n\nferroDAC-Record: 17\nferroDAC-Record: 18", (None, False)),
    ("Synced\n\nferroDAC-Record: 17\nferroDAC-Record: 17 exact", (None, False)),
    ("ferroDAC-Record: 17\n\nthat is what the last one said", (None, False)),
    ("Synced\n\nferroDAC-Record: 0", (None, False)),
    ("Synced\n\nferroDAC-Record: 17exact", (None, False)),
    ("Synced\n\nferroDAC-Record: -1", (None, False)),
    ("Synced\n\nferroDAC-Record: 12345678901234567890", (None, False)),
    ("Synced\n\n  ferroDAC-Record: 17", (None, False)),
    ("Synced\n\nferroDAC-Version: 1.5.0", (None, False)),
    ("", (None, False)),
])
def test_what_a_message_says(message, says):
    assert B.record_named(message) == says


def test_a_commit_that_was_made_again_says_nothing():
    """Rebase and amend keep the message, and the date it was written. Not the files."""
    text = "x\n\nferroDAC-Record: 17"
    assert B.record_named(text, 100.0, 100.0) == (17, False)
    assert B.record_named(text, 100.0, 5000.0) == (None, False)


@pytest.mark.parametrize("say", [False, True])
def test_the_word_exact(monkeypatch, say):
    """Off until the project's owner has decided. It is read either way."""
    assert B.SAY_EXACT is False
    monkeypatch.setattr(B, "SAY_EXACT", say)
    assert B.record_line(17, True) == "ferroDAC-Record: 17" + " exact" * say
    assert B.record_line(17) == "ferroDAC-Record: 17"
    for exact in (False, True):
        assert B.record_named("x\n\n" + B.record_line(17, exact)) == (17, exact and say)


# --- a folder's line, and the records in it ----------------------------------------------------

def line(*steps, records=None, made=None, taken=None):
    """States of ("content", record named or None) a minute apart, and of what they say."""
    at = [Step(1000.0 + 60 * i, n) for i, (_c, n) in enumerate(steps)]
    records = records or {}
    return B.states(at, [c for c, _n in steps], records, made or dict.fromkeys(records, 0.0), taken)


def common(ours, theirs, key=str):
    """``B.common`` of the two, the contents only."""
    found = B.common(B.side_by_side(ours, theirs), key)
    return found and tuple([s.content for s in side] for side in found)


def base(ours, theirs):
    found = common(ours, theirs)
    return found and found[0][-1]


def shown(states):
    return "".join(s.content or "-" for s in states)


def test_a_record_stands_before_the_commit_that_names_it():
    records = {1: "p", 2: "q", 3: "r"}
    assert shown(line(("a", 1), ("b", 1), ("c", 3), ("d", None), ("e", 3), records=records)) == \
        "pabqrcde"
    # one that was published after the commit is not the one it names: a hub that was put back
    # to a backup counts from a smaller number again
    made = {1: 0.0, 2: 5000.0, 3: 1000.0 + 50}
    assert shown(line(("a", 1), ("c", 3), records=records, made=made)) == "parc"
    # a commit that names a smaller one than an earlier commit: nothing new
    assert shown(line(("a", 3), ("b", 2), records=records)) == "pqrab"


def test_what_an_exact_commit_shows():
    steps = [Step(100.0, 4, True), Step(200.0, 5), Step(300.0, 6, True), Step(400.0, 6, True)]
    assert B.learnt(steps, {}) == {4: 0, 6: 2}
    assert B.learnt(steps, {6: 0.0}) == {4: 0}              # this one we know
    assert B.learnt(steps, {3: 250.0}) == {6: 2}            # 3 is newer: 4 was given twice
    assert B.learnt(steps, {3: 150.0}) == {4: 0, 6: 2}      # (clocks are not that good)


@pytest.mark.parametrize("ours, theirs, last", [
    ("abc", "abd", "b"),
    ("abc", "ab", "b"),
    ("a", "b", None),
    ("-a", "-b", "-"),                          # no such file, that is a state too
    # somebody took his own change back: his file says again what it said before, but the other
    # one's change came in between
    ("aba", "abc", "b"),
    ("abab", "ab", "b"),
    ("abcab", "abcd", "c"),
    ("ab", "ba", "a"),                          # of two equally long lines the older state
])
def test_the_last_state_that_both_have_gone_through(ours, theirs, last):
    a, b = (line(*((None if c == "-" else c, None) for c in x)) for x in (ours, theirs))
    for found in (common(a, b), common(b, a)):
        assert (found and (found[0][-1] or "-")) == last


def test_all_versions_that_say_the_same_come_with_it():
    """An upper case letter says what the lower case one does."""
    a, b = line(("a", None), ("b", None), ("B", None), ("c", None)), line(("a", None), ("B", None))
    assert common(a, b, str.lower) == (["b", "B"], ["B"])


def test_from_the_last_record_that_both_have_on():
    """Both had x once, before record 2. That one of them has come to x again is his edit."""
    records = {1: "x", 2: "y"}
    a = line(("x", 1), ("y", 2), ("x", 2), records=records)
    b = line(("x", 1), ("z", 2), records=records)
    assert base(a, b) == base(b, a) == "y"
    # without the records the longest line that both have is x
    assert base(line(("x", None), ("y", None), ("x", None)), line(("x", None), ("z", None))) == "x"


def test_not_a_state_from_before_gits_merge_base():
    """m is git's merge base, the second commit on both sides. We have come back to a on
    purpose; that both had it once before does not make it the base."""
    a = line(("a", None), ("m", None), ("a", None), taken=1)
    b = line(("a", None), ("m", None), ("n", None), taken=1)
    assert base(a, b) == "m"
    # They have a after it, too, but we only before: then it is none, and git's own is.
    b = line(("k", None), ("m", None), ("a", None), taken=1)
    a = line(("a", None), ("j", None), ("n", None), taken=1)
    assert B.side_by_side(a, b).limited and base(a, b) is base(b, a) is None


def test_a_record_that_is_newer_than_gits_merge_base():
    """We had the commit already when we took the record in: then the commit says nothing more,
    and a state of that record counts, wherever they have the commit."""
    records = {2: "q"}
    a = line(("m", None), ("r", 2), ("s", 2), records=records, taken=0)     # m, q, r, s
    b = line(("k", None), ("t", 2), ("u", 2), records=records, taken=2)     # k, q, t, u
    assert not B.side_by_side(a, b).limited and base(a, b) == base(b, a) == "q"
    # Both have taken it in before they got to that commit: the commit is the newer one.
    a = line(("t", 2), ("m", 2), records=records, taken=1)
    b = line(("q", 2), ("m", 2), ("q", 2), records=records, taken=1)
    assert B.side_by_side(a, b).limited and base(a, b) == base(b, a) == "m"


def test_what_two_people_made_alike_is_no_base():
    """We tried a setting (b) and took it back; after that they made the same one. If nothing
    can have gone from one to the other in between, then it is theirs to keep."""
    a = line(("a", None), ("b", None), ("a", None), taken=0)
    b = line(("a", None), ("b", None), taken=0)
    assert B.common(B.side_by_side(a, b), str)[0][-1].content == "b"        # (we took theirs back)
    for x, y in ((a, b), (b, a)):
        assert B.common(B.side_by_side(x, y, heard=0), str)[0][-1].content == "a"
    # From the last record on that both had. Any other one than what both have heard of last:
    # we do not know what that one said, so it is as before.
    records = {3: "r"}
    a = line(("r", 3), ("b", 3), ("r", 3), records=records)
    b = line(("c", 1), ("r", 3), ("b", 3), records=records)
    assert [B.common(B.side_by_side(a, b, n), str)[0][-1].content for n in (None, 3, 4)] == \
        ["b", "r", "b"]
    # Both had that record before they had git's merge base (m): then it is that commit.
    a = line(("m", 3), ("b", 3), ("m", 3), records=records, taken=0)
    b = line(("m", 3), ("b", 3), records=records, taken=0)
    assert B.common(B.side_by_side(a, b, 3), str) is None


def steps(text):
    """"5 7 - o": commits that name 5, 7 and no record, and one by an older version."""
    return [Step(0.0, int(x) if x.isdigit() else None, old=x == "o") for x in text.split()]


@pytest.mark.parametrize("ours, theirs, says", [
    ("- -", "-", 0),                            # no hub
    ("5 5", "5", 5), ("4 5", "5", 5),
    ("5 6", "5", None),                         # we have taken in something of theirs, perhaps
    ("5", "-", None),
    ("5 -", "5", None), ("5 -", "-", None),     # one that could not say it
    ("- o", "-", None), ("5", "o 5", None),     # one that never does
])
def test_what_the_two_have_heard_of_each_other(ours, theirs, says):
    assert B.heard(steps(ours), steps(theirs)) == B.heard(steps(theirs), steps(ours)) == says


def test_a_long_history_is_looked_at_from_its_end():
    a = line(*((f"a{i}", None) for i in range(500)), ("x", None), ("y", None))
    b = line(*((f"b{i}", None) for i in range(500)), ("x", None))
    lines = B.side_by_side(a, b)
    assert len(lines.ours) == len(lines.theirs) == B.MOST + 1 and base(a, b) == "x"
    # and the first state stays: from there both came
    assert base(line(("s", None), *a[1:-2] and [(s.content, None) for s in a[1:-2]]),
                line(("s", None), *[(s.content, None) for s in b[1:-1]])) == "s"


def test_only_what_matters_is_read():
    """The content of a state can be large: of states that are the same thing one is read."""
    read = []

    def key(content):
        read.append(content)
        return content
    a, b = line(*[("a", None)] * 50, ("b", None)), line(*[("a", None)] * 50, ("c", None))
    assert common(a, b, key) == (["a"], ["a"]) and sorted(read) == list("aabc")
