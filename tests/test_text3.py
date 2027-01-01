"""Three texts -> one in Python (``core/sharedstate/text3.py``): the same as git's own merge
where that finds one, nothing lost, and which text is another one a moment later."""

from __future__ import annotations

import random
import subprocess
import time

import pytest

from ferrodac.core.sharedstate import text3
from ferrodac.core.sharedstate.text3 import merge, typed_further


def edit(r, lines, who):
    """Like people do it: a few lines more, less, or other ones."""
    out = list(lines)
    for _ in range(r.randint(0, 4)):
        k, i = r.random(), r.randint(0, len(out))
        if k < .45:
            out[i:i] = [r.choice([f"{who}{r.randint(0, 9)}", "", f"line {r.randint(0, 9)}"])
                        for _ in range(r.randint(1, 3))]
        elif k < .7:
            del out[i:i + r.randint(1, 3)]
        elif i < len(out):
            out[i] = f"{who}{r.randint(0, 99)}"
    return out


def three(seed):
    """A text (with lines that are there twice) and what two people made of it."""
    r = random.Random(seed)
    few = r.choice((3, 8, 60))
    base = [r.choice((f"line {i % few}", "", f"line {i}")) for i in range(r.randint(0, 40))]
    return ["\n".join(x) + ("\n" if x and r.random() < .9 else "")
            for x in (base, edit(r, base, "a"), edit(r, base, "b"))]


def by_git(tmp_path, base, ours, theirs):
    names = [tmp_path / n for n in ("ours", "base", "theirs")]
    for name, text in zip(names, (ours, base, theirs), strict=True):
        name.write_bytes(text.encode())
    r = subprocess.run(["git", "merge-file", "-p", "-q", *map(str, names)], capture_output=True)
    return r.stdout.decode() if r.returncode == 0 else None


def test_it_merges_as_git_does(tmp_path):
    """Both choose which lines are the same ones, so where a line stands there several times
    they may choose differently. That is rare, and no line anybody wrote is lost by it."""
    same = only_git = other = conflicts = 0
    for seed in range(250):
        base, ours, theirs = three(seed)
        got, want = merge(base, ours, theirs), by_git(tmp_path, base, ours, theirs)
        same += got == want
        conflicts += got is None and want is None
        only_git += got is None and want is not None
        other += None not in (got, want) and got != want
    assert same >= 230 and only_git <= 5 and other <= 5 and conflicts > 20, (
        same, only_git, other, conflicts)


def test_it_loses_nothing_and_does_not_know_who_is_ours():
    kept = 0
    for seed in range(400):
        base, ours, theirs = three(seed)
        said = set(base.split("\n"))
        got = merge(base, ours, theirs)
        assert got == merge(base, theirs, ours)
        assert merge(base, ours, base) == ours == merge(base, base, ours) == merge(base, ours, ours)
        both = merge(base, ours, theirs, both="ours")
        assert both == merge(base, theirs, ours, both="theirs")
        for text in filter(None, (got, both)):
            for side in (ours, theirs):
                assert set(side.split("\n")) - said <= set(text.split("\n")), (seed, text)
        kept += got is None and both is not None
        mine = merge(base, ours, theirs, favour_ours=True)
        assert set(ours.split("\n")) - said <= set(mine.split("\n")) and (got is None or mine == got)
    assert kept > 5


def test_where_both_changed_the_same_lines():
    base = "# Log\none\ntwo\n"
    assert merge(base, base + "A\n", base + "B\n") is None
    assert merge(base, base + "A\n", base + "B\n", both="ours") == base + "A\nB\n"
    assert merge(base, base + "A\n", base + "B\n", both="theirs") == base + "B\nA\n"
    # not two additions: one of them took a line out as well
    assert merge(base, "# Log\none\nTWO\n", base + "B\n", both="ours") is None
    assert merge(base, "# Log\none\nTWO\n", "# Log\none\n2\n", favour_ours=True) == "# Log\none\nTWO\n"
    # what is elsewhere is merged also then
    assert merge("1\n2\n3\n4\n5\n", "A\n2\n3\n4\n5\n", "B\n2\n3\n4\nB\n", favour_ours=True) == "A\n2\n3\n4\nB\n"


BASE = "# Notes\nvalve open\nvalve closed\n"


@pytest.mark.parametrize("less, more", [
    ("we have sta", "we have started the pump\n"),
    ("we have sta\n", "we have started the pump\nand it runs\n"),
    ("one\ntwo\nthr", "one\ntwo\nthree\nfour\n"),
    ("", "all of it\n"),
    ("Bias: 5", "Bias: 5 V\n"),
])
def test_one_text_is_the_other_a_moment_later(less, more):
    assert typed_further(BASE + more, BASE + less, BASE)
    assert not typed_further(BASE + less, BASE + more, BASE)


@pytest.mark.parametrize("less, more", [
    ("Bias: 5 V", "Bias: 15 V"), ("p = 1e-5 mbar", "p = 1e-15 mbar"),      # another number
    ("Bias: 5", "Bias: 50"), ("p = 3.1", "p = 3.14"), ("U = 5", "U = 5e3"), ("x = -", "x = -5"),
    ("one\ntwo", "one more\ntwo more"),                                    # two unfinished lines
    ("mine", "yours"), ("mine\n", ""), ("one\ntwo\n", "two\none\n"),
    ("valve open\n", "we go on\n"),         # a line that stands above as well was added, too
    ("valve open\nvalve open\n", "valve open\n"),
])
def test_two_texts_that_say_different_things(less, more):
    assert not typed_further(BASE + more, BASE + less, BASE)
    assert not typed_further(BASE + less, BASE + more, BASE) or more in less


def test_what_one_has_taken_out_must_not_come_back():
    base = "1. close V1\n2. open V3 while hot\n3. start pump\n"
    less = "1. close V1\n3. start pump\nwait 10 min\n"
    assert not typed_further(base + "wait 10 min, then vent\n", less, base)
    assert typed_further(less + "and vent\n", less, base)
    # two notes of the same words: each has taken out another one
    base = "OK\na\nOK\nb\n"
    assert not typed_further("OK\na\nb\nmore\n", "a\nOK\nb\n", base)


@pytest.mark.parametrize("line", [lambda i: "" if i % 2 else f"{i} some text", lambda i: "| 1.0 | ok |",
                                  lambda i: f"line {i % 100}", lambda i: f"line {i}"])
def test_a_long_text_does_not_hold_up_the_editor(line):
    """The editor does this on the GUI thread. (The limit is for a slow PC under load.)"""
    b = [line(i) for i in range(5000)]
    ours, theirs = ["x", *b[1:-1], "x"], [b[0], "y", *b[2:-3], "y", *b[-2:]]
    began = time.perf_counter()
    merge(*("\n".join(x) for x in (b, ours, theirs)))
    assert time.perf_counter() - began < 1.0


def test_an_endless_text_is_left_to_git():
    long = "x\n" * (text3.MOST + 1)
    assert merge(long, long + "a", "b" + long) is None
    assert merge(long, long + "a", "b" + long, favour_ours=True) == long + "a"
    assert not typed_further(long + "ab", long + "a", long)
