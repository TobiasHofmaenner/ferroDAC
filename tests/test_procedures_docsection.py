"""Managed report blocks (DESIGN §18.4 "Report insertion is by heading with managed
blocks"): heading matching, placement at the end of the section, hand-edit
detection, removal, line endings — plus property-style checks over generated
documents that the text outside the markers is never changed."""

from __future__ import annotations

import difflib
import random

from ferrodac.procedures import docsection as ds

DOC = """# Report

Intro text.

## 3.2 Pump-Down

Some notes about the pumps.

### Details

More details.

## Leak rate

Leaks.
"""


def test_heading_match_ignores_numbers_case_and_whitespace():
    for h in ("Pump-Down", "pump-down", "  PUMP-DOWN ", "3.2 Pump-Down", "## pump-down"):
        assert ds.normalise_heading(h) == "pump-down"
    assert ds.normalise_heading("3 Pumpdown ##") == "pumpdown"
    assert ds.normalise_heading("3.2.  Pump   down") == "pump down"
    found = ds.find_heading(DOC, "pump-down")
    assert found is not None and found[1] == 2 and not found[2]


def test_block_goes_to_the_end_of_the_section_including_subsections():
    new, oc = ds.upsert_block(DOC, "Pump-Down", "i1:e1", "**12 min**")
    assert oc.action == ds.INSERTED and oc.changed and not oc.multiple
    lines = new.splitlines()
    begin = lines.index(next(ln for ln in lines if ln.startswith("<!-- ferrodac:block")))
    assert oc.line == begin + 1
    # after "More details." (the ### subsection belongs to the section), before "## Leak rate"
    assert lines[begin - 2] == "More details." and lines[begin - 1] == ""
    assert lines[begin + 1] == "**12 min**"
    assert lines[begin + 2] == "<!-- /ferrodac:block -->"
    assert lines[begin + 3] == "" and lines[begin + 4] == "## Leak rate"
    b = ds.find_block(new, "i1:e1")
    assert b is not None and b.body == "**12 min**" and not b.edited
    assert b.sha == ds.body_sha("**12 min**")


def test_rerun_replaces_and_a_new_event_stacks_below():
    t1, _ = ds.upsert_block(DOC, "PUMP-DOWN", "i:a", "first")
    t1b, _ = ds.upsert_block(DOC, "pump-down", "i:a", "first")
    assert t1 == t1b
    t2, oc = ds.upsert_block(t1, "pump-down", "i:a", "first, again")
    assert oc.action == ds.REPLACED and "first, again" in t2 and "first\n" not in t2
    t3, oc = ds.upsert_block(t2, "pump-down", "i:b", "second")
    assert oc.action == ds.INSERTED
    assert t3.index("first, again") < t3.index("second") < t3.index("## Leak rate")
    same, oc = ds.upsert_block(t3, "pump-down", "i:b", "second")
    assert oc.action == ds.REPLACED and not oc.changed and same == t3


def test_hand_edited_block_is_kept_unless_forced():
    t1, _ = ds.upsert_block(DOC, "Pump-Down", "i:a", "auto text")
    edited = t1.replace("auto text", "auto text, checked by Anna")
    out, oc = ds.upsert_block(edited, "Pump-Down", "i:a", "new auto text")
    assert oc.action == ds.KEPT_EDITED and out == edited and not oc.changed
    assert ds.find_block(edited, "i:a").edited
    out, oc = ds.upsert_block(edited, "Pump-Down", "i:a", "new auto text", force=True)
    assert oc.action == ds.REPLACED and "new auto text" in out and "Anna" not in out


def test_missing_heading_is_appended():
    out, oc = ds.upsert_block("# Title\n\nbody\n", "Pumpdown", "i:a", "x")
    assert oc.action == ds.HEADING_CREATED
    assert out == ("# Title\n\nbody\n\n## Pumpdown\n\n"
                   f'<!-- ferrodac:block id="i:a" sha="{ds.body_sha("x")}" -->\n'
                   "x\n<!-- /ferrodac:block -->\n")
    assert out.splitlines()[oc.line - 1].startswith("<!-- ferrodac:block")
    out2, oc2 = ds.upsert_block(out, "pumpdown", "i:b", "y")    # now it exists
    assert oc2.action == ds.INSERTED and out2.index("\nx\n") < out2.index("\ny\n")
    empty, oc3 = ds.upsert_block("", "Pumpdown", "i:a", "x")
    assert oc3.action == ds.HEADING_CREATED and empty.startswith("## Pumpdown\n\n")


def test_headings_inside_fences_and_blocks_do_not_count():
    doc = ("# R\n\n```markdown\n## Pumpdown\n```\n\n## Other\n\ntext\n")
    out, oc = ds.upsert_block(doc, "Pumpdown", "i:a", "x")
    assert oc.action == ds.HEADING_CREATED
    # a snippet that itself carries a heading must not end the section for later blocks
    doc2, _ = ds.upsert_block("## Pumpdown\n\nintro\n\n## Next\n", "Pumpdown", "i:a",
                              "## Result\n\nline")
    doc3, oc = ds.upsert_block(doc2, "Pumpdown", "i:b", "second")
    assert oc.action == ds.INSERTED
    assert doc3.index('id="i:a"') < doc3.index('id="i:b"') < doc3.index("## Next")
    assert ds.find_block(doc3, "i:a").body == "## Result\n\nline"
    # a marker shown inside a fence is documentation, not a block
    fenced = '```\n<!-- ferrodac:block id="i:z" sha="00" -->\nx\n<!-- /ferrodac:block -->\n```\n'
    assert ds.find_block(fenced, "i:z") is None


def test_an_unclosed_fence_refuses_instead_of_stacking_headings():
    """A doc ending inside an open fence (someone is typing) would swallow the
    appended heading and block as code, and every re-run would append another:
    the insertion is refused (not_placed, with the reason) and the text is kept."""
    doc = "# Notes\n\n```\nsome code\n"
    for _ in range(3):
        new, out = ds.upsert_block(doc, "Pumpdown", "A:t1", "body")
        assert out.action == ds.NOT_PLACED and out.reason == ds.OPEN_FENCE
        assert new == doc
    sect = "# Notes\n\n## Pumpdown\n\ntext\n\n```\nopen\n"         # section runs into it
    new, out = ds.upsert_block(sect, "Pumpdown", "A:t1", "body")
    assert out.action == ds.NOT_PLACED and new == sect
    # a heading BEFORE the open fence, whose section ends before it, still works
    ok = "## Pumpdown\n\ntext\n\n## Code\n\n```\nopen\n"
    new, out = ds.upsert_block(ok, "Pumpdown", "A:t1", "body")
    assert out.action == ds.INSERTED and new.index("A:t1") < new.index("## Code")
    # an existing block outside the fence is still replaced
    placed, _ = ds.upsert_block("## Pumpdown\n", "Pumpdown", "A:t1", "v1")
    new, out = ds.upsert_block(placed + "\n```\nopen\n", "Pumpdown", "A:t1", "v2")
    assert out.action == ds.REPLACED and "v2" in new
    # once the fence is closed, the block goes in
    new, out = ds.upsert_block(doc + "```\n", "Pumpdown", "A:t1", "body")
    assert out.action == ds.HEADING_CREATED


def test_multiple_matches_first_wins_and_reported():
    doc = "## Pumpdown\n\nA\n\n## 2 pumpdown\n\nB\n"
    out, oc = ds.upsert_block(doc, "Pumpdown", "i:a", "x")
    assert oc.multiple and out.index("\nx\n") < out.index("## 2 pumpdown")


def test_anchor_places_blocks_below_it():
    doc = "## Pumpdown\n\n<!-- ferrodac:anchor id=\"pd\" -->\n\ntail\n"
    out, oc = ds.upsert_block(doc, "Elsewhere", "i:a", "x", anchor="pd")
    assert oc.action == ds.INSERTED and oc.anchor_found
    out, _ = ds.upsert_block(out, "Elsewhere", "i:b", "y", anchor="pd")
    assert out.index("anchor") < out.index("\nx\n") < out.index("\ny\n") < out.index("tail")
    miss, oc = ds.upsert_block(doc, "Pumpdown", "i:c", "z", anchor="nope")
    assert oc.anchor_found is False and oc.action == ds.INSERTED


def test_remove_block():
    t1, _ = ds.upsert_block(DOC, "Pump-Down", "i:a", "auto")
    out, what = ds.remove_block(t1, "i:a")
    assert what == "removed" and out == DOC
    assert ds.remove_block(DOC, "i:a") == (DOC, "missing")
    edited = t1.replace("auto", "hand")
    assert ds.remove_block(edited, "i:a")[1] == ds.KEPT_EDITED
    assert ds.remove_block(edited, "i:a", force=True)[1] == "removed"


def test_crlf_and_missing_final_newline_are_preserved():
    crlf = DOC.replace("\n", "\r\n")
    out, _ = ds.upsert_block(crlf, "Pump-Down", "i:a", "one\ntwo")
    assert "\n" not in out.replace("\r\n", "")
    assert ds.find_block(out, "i:a").body == "one\ntwo"
    out2, oc = ds.upsert_block(out, "Pump-Down", "i:a", "one\r\ntwo")
    assert oc.action == ds.REPLACED and out2 == out          # same body, same sha
    bare = "## Pumpdown\n\ntext"
    out3, _ = ds.upsert_block(bare, "Pumpdown", "i:a", "x")
    assert not out3.endswith("\n") and out3.endswith("<!-- /ferrodac:block -->")
    assert ds.remove_block(out3, "i:a")[0] == bare
    out4, _ = ds.upsert_block("text", "Pumpdown", "i:a", "x")
    assert not out4.endswith("\n") and out4.startswith("text\n\n## Pumpdown")


# -- property-style: generated documents -------------------------------------------
_WORDS = ["Pumpdown", "Leak rate", "Bakeout", "Notes", "Results"]


def _random_doc(rng: random.Random) -> str:
    lines = []
    for _ in range(rng.randint(0, 25)):
        r = rng.random()
        if r < 0.2:
            num = rng.choice(["", "1 ", "2.3 ", "4.1.2. "])
            lines.append("#" * rng.randint(1, 4) + " " + num + rng.choice(_WORDS))
        elif r < 0.3:
            lines.append("")
        elif r < 0.35:
            lines += ["```", "## Pumpdown", "```"]
        elif r < 0.4:
            lines.append("    indented ## not a heading")
        else:
            lines.append(rng.choice(["text", "- item", "| a | b |", "$x^2$", "  "]))
    nl = rng.choice(["\n", "\r\n"])
    end = rng.choice([nl, ""])
    return nl.join(lines) + (end if lines else "")


def _only_inserts(a: str, b: str) -> bool:
    sm = difflib.SequenceMatcher(a=a.splitlines(keepends=True),
                                 b=b.splitlines(keepends=True), autojunk=False)
    for tag, i1, i2, _j1, _j2 in sm.get_opcodes():
        if tag == "equal" or tag == "insert":
            continue
        if tag == "replace" and i2 - i1 == 1 and i2 == len(a.splitlines(keepends=True)):
            continue          # the old last line only gained its missing line ending
        return False
    return True


def test_property_insert_only_adds_lines_and_round_trips():
    rng = random.Random(1234)
    for _ in range(400):
        doc = _random_doc(rng)
        heading = rng.choice(_WORDS + ["Missing"])
        body = rng.choice(["x", "a\nb", "## Sub\n\nline", ""])
        out, oc = ds.upsert_block(doc, heading, "i:e", body)
        assert oc.action in (ds.INSERTED, ds.HEADING_CREATED)
        assert _only_inserts(doc, out), (doc, out)
        assert ds.find_block(out, "i:e").body == ds._norm_body(body)
        again, oc2 = ds.upsert_block(out, heading, "i:e", body)
        assert again == out and oc2.action == ds.REPLACED
        changed, oc3 = ds.upsert_block(out, heading, "i:e", body + "\nmore")
        assert oc3.action == ds.REPLACED
        # only the block's lines differ
        before = out.splitlines()
        after = changed.splitlines()
        b = ds.find_block(out, "i:e")
        assert before[:b.start] == after[:b.start]
        assert before[b.end + 1:] == after[len(after) - (len(before) - b.end - 1):]
        if oc.action == ds.INSERTED:
            removed, what = ds.remove_block(out, "i:e")
            assert what == "removed"
            assert removed.replace("\r\n", "\n").strip("\n").split("\n") == \
                doc.replace("\r\n", "\n").strip("\n").split("\n") or \
                _only_inserts(doc, removed)
        if "\r\n" in doc:
            assert "\n" not in out.replace("\r\n", "")
        assert out.endswith(("\n",)) == (doc.endswith("\n") or doc == "")
