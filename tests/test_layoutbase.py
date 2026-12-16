"""core.layoutbase: the per-machine note of what a bound shared layout held, and
the reopen decision it drives (bug #20, cause 1). Qt-free; the app side is
tests/test_shared_layout_binding.py."""

from ferrodac.core.layoutbase import (BASE_KEY, Reopen, base_note, read_base,
                                      reopen_choice, safe_canonical, signature,
                                      unique_layout_name)
from ferrodac.core.projects import canonical_layout


def _layout(title, pid="chart-1"):
    return {"panels": [{"id": pid, "kind": "chart", "title": title}]}


def test_reopen_choice_tells_a_change_here_from_one_elsewhere():
    base_l, mine, theirs = _layout("base"), _layout("mine"), _layout("theirs")
    # this machine LOADED the base (a colleague's); wrote: its own change
    b = (signature(canonical_layout(base_l)), signature(canonical_layout(base_l)), False)
    wrote = b[:2] + (True,)
    # the same content, or an unreadable shared file: this machine's session
    assert reopen_choice(mine, mine, None) == Reopen("working", why="same")
    assert reopen_choice(mine, None, b).show == "working"
    # nothing changed anywhere
    assert reopen_choice(base_l, base_l, b).why == "same"
    # changed here only: the session, and its change goes out
    assert reopen_choice(mine, base_l, b) == Reopen("working", publish=True,
                                                    why="changed here")
    # changed elsewhere only: the shared one, nothing to keep — unless this machine
    # wrote what the session holds: a colleague's later publish (a bench still
    # showing an older copy) may have replaced this bench's own change without it
    assert reopen_choice(base_l, theirs, b) == Reopen("shared", why="changed elsewhere")
    assert reopen_choice(base_l, theirs, wrote) == Reopen("shared", keep_aside=True,
                                                          why="changed elsewhere")
    assert reopen_choice(mine, base_l, wrote).why == "changed here"
    # both: the shared one (the newer publish), and the session is kept aside
    assert reopen_choice(mine, theirs, b) == Reopen("shared", keep_aside=True,
                                                    why="both changed")
    # no note (1.4.1 wrote the session and the file together): the file's newer
    assert reopen_choice(mine, theirs, None) == Reopen("shared", keep_aside=True,
                                                       why="no base")
    # an unknown "here" counts as changed here
    assert reopen_choice(base_l, base_l, (b[0], None, False)).why == "same"
    assert reopen_choice(mine, base_l, (b[0], None, False)).publish


def test_a_layout_the_content_check_cannot_read_never_raises():
    """``"panels": 5`` or ``true`` (a hand edit, a foreign tool's file): the shared
    canonical_layout raises TypeError there; the reopen must not (one bad file in a
    project must not stop it opening). An unreadable shared file leaves the
    session on screen; an unreadable session gives way to the shared layout and
    is kept aside first."""
    base_l, mine, theirs = _layout("base"), _layout("mine"), _layout("theirs")
    b = (signature(canonical_layout(base_l)), signature(canonical_layout(base_l)), False)
    for bad in ({"panels": 5}, {"panels": True}, None, "x", []):
        assert safe_canonical(bad) is None
        for base in (b, None):
            assert reopen_choice(mine, bad, base) == Reopen("working",
                                                            why="shared unreadable")
            assert reopen_choice(bad, theirs, base) == Reopen(
                "shared", keep_aside=True, why="working unreadable")
    assert safe_canonical(mine) == canonical_layout(mine)


def test_the_note_names_its_layout_and_a_malformed_one_counts_as_absent():
    note = base_note("Main", canonical_layout(_layout("a")), None, wrote=False)
    assert note == {"layout": "Main", "shared": signature(canonical_layout(_layout("a"))),
                    "here": None, "wrote": False}
    assert read_base({BASE_KEY: note}, "Main") == (note["shared"], None, False)
    assert base_note("Main", canonical_layout(_layout("a")), None, wrote=True)["wrote"]
    # a note without a boolean "wrote" counts as written here (a copy is kept)
    for wrote in (None, "yes", 1):
        assert read_base({BASE_KEY: {**note, "wrote": wrote}}, "Main")[2] is True
    assert read_base({BASE_KEY: {k: v for k, v in note.items() if k != "wrote"}},
                     "Main") == (note["shared"], None, True)
    assert read_base({BASE_KEY: note}, "Other") is None      # another layout's note
    for bad in (None, [], "x", {"layout": "Main"}, {"layout": "Main", "shared": "zz"},
                {"layout": "Main", "shared": 7}):
        assert read_base({BASE_KEY: bad}, "Main") is None
    assert read_base(None, "Main") is None and read_base({}, "Main") is None
    assert read_base({BASE_KEY: {**note, "here": "nope"}}, "Main") == (note["shared"], None,
                                                                      False)
    assert (base_note("Main", None, "x", wrote=True) is None
            and base_note("", "x", "x", wrote=True) is None)


def test_unique_layout_name(tmp_path):
    from ferrodac.core.projects import Project
    p = Project.create(str(tmp_path / "p"), "P")
    assert unique_layout_name(p, "Default") == "Default"
    for name in ("Default", "Default 2"):
        with open(p.layout_path(name), "w", encoding="utf-8") as fh:
            fh.write("{}")
    assert unique_layout_name(p, "Default") == "Default 3"
