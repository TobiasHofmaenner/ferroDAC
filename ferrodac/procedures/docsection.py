"""Managed report blocks under a markdown heading (DESIGN §18.4 "Report insertion is
by heading with managed blocks"). Pure text in, text out; no I/O.

A procedure's report snippet lives in the project doc between two HTML comments::

    <!-- ferrodac:block id="<instance>:<event>" sha="<sha256 of the body>" -->
    ...rendered template...
    <!-- /ferrodac:block -->

The comments are invisible in every markdown view, survive the collaborative
editor, and let a re-run find and replace its own block. The ``sha`` is the
fingerprint of what ferroDAC wrote: when the text between the markers no longer
hashes to it, a person edited the block, and the block is left alone
(``kept_edited``) unless the caller forces it.

Rules, all line-based:

* **Heading match.** ATX headings (``#`` … ``######``) outside fenced code and
  outside managed blocks; compared case-insensitively with leading section numbers
  (``3.2 ``, ``3 ``) and surplus whitespace ignored; the first match wins and
  ``multiple`` reports that there were more. Setext headings are not recognised.
* **Placement.** The block goes at the END of the heading's section: after its last
  non-blank line, before the next heading of the same or a higher level, separated
  by blank lines. A missing heading is appended at the end of the document as
  ``## Heading``. An ``anchor`` (``<!-- ferrodac:anchor id="…" -->`` on its own
  line) overrides the heading: blocks then stack below the anchor.
* **Never write into an open code fence.** A doc that ends inside an unclosed
  fence (someone is typing in the editor) would swallow an appended heading and
  block as code — invisible to the next run, which would append another. Such an
  insertion is refused (``not_placed``, with the reason) instead; replacing an
  existing block outside the fence still works.
* **Never touch other text.** Lines outside the markers are kept byte for byte
  (each keeps its own line ending); new lines use the document's dominant ending
  (CRLF when the text has any), and a missing final newline stays missing.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass

_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_CLOSING_HASHES = re.compile(r"(?:^|[ \t]+)#+[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_SECNUM = re.compile(r"^(?:\d+(?:\.\d+)*\.?)(?:[ \t]+|$)")
_BEGIN = re.compile(r'^[ \t]*<!--[ \t]*ferrodac:block[ \t]+id="([^"]*)"'
                    r'(?:[ \t]+sha="([0-9A-Fa-f]*)")?[ \t]*-->[ \t]*$')
_END = re.compile(r"^[ \t]*<!--[ \t]*/ferrodac:block[ \t]*-->[ \t]*$")
_ANCHOR = re.compile(r'^[ \t]*<!--[ \t]*ferrodac:anchor[ \t]+id="([^"]*)"[ \t]*-->[ \t]*$')
_ENDINGS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"

INSERTED = "inserted"
REPLACED = "replaced"
KEPT_EDITED = "kept_edited"
HEADING_CREATED = "heading_created"
NOT_PLACED = "not_placed"
OPEN_FENCE = "the doc ends inside an unclosed code fence"


@dataclass(frozen=True)
class Outcome:
    """What ``upsert_block`` did. ``line`` is the 1-based line of the block's begin
    marker in the new text (0 when nothing was placed)."""
    action: str
    block_id: str
    heading: str
    multiple: bool = False
    line: int = 0
    sha: str = ""
    changed: bool = False
    anchor_found: "bool | None" = None
    reason: str = ""                       # why a block was not placed

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class BlockInfo:
    id: str
    sha: str            # as recorded in the begin marker
    body: str           # current text between the markers, "\n"-joined
    start: int          # 0-based line index of the begin marker
    end: int            # 0-based line index of the end marker
    edited: bool        # body no longer hashes to sha


def body_sha(body: str) -> str:
    """The fingerprint of a block body: sha256 of its text with line endings
    normalised to LF and surrounding blank lines dropped, so a CRLF checkout or an
    editor's trailing newline does not count as a hand edit."""
    return hashlib.sha256(_norm_body(body).encode("utf-8")).hexdigest()


def _norm_body(body: str) -> str:
    return body.replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def normalise_heading(title: str) -> str:
    """Heading text as compared: closing ``#``s, leading section numbers and surplus
    whitespace dropped, case folded (``"3.2  Pump-Down "`` → ``"pump-down"``)."""
    s = _CLOSING_HASHES.sub("", title.strip()).strip()
    s = s.lstrip("#").strip()
    s = _SECNUM.sub("", s)
    return " ".join(s.split()).casefold()


# -- line model ------------------------------------------------------------------
def _split(text: str) -> list:
    out = []
    for ln in text.splitlines(keepends=True):
        if ln.endswith("\r\n"):
            out.append([ln[:-2], "\r\n"])
        elif ln and ln[-1] in _ENDINGS:
            out.append([ln[:-1], ln[-1]])
        else:
            out.append([ln, ""])
    return out


def _join(lines: list) -> str:
    return "".join(c + e for c, e in lines)


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


@dataclass
class _Scan:
    headings: list      # [(idx, level, normalised)]
    blocks: list        # [BlockInfo]
    anchors: dict       # id -> idx
    open_fence: "int | None" = None    # the opener of a fence still open at EOF


def _scan(lines: list) -> _Scan:
    """Two passes. First: which lines are fenced code (skipped entirely) and which
    begin/end markers pair up (a begin closes at the next end with no other begin
    in between; an unpaired marker is ordinary text). Second: headings and anchors
    outside fences and outside blocks — a heading inside a block belongs to the
    rendered snippet, not to the document's outline."""
    fenced = [False] * len(lines)
    fence = None                           # (char, length, opener idx) of the open fence
    for i, (content, _e) in enumerate(lines):
        m = _FENCE.match(content)
        if fence is not None:
            fenced[i] = True
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= fence[1] \
                    and not content.strip()[len(m.group(1)):].strip():
                fence = None
        elif m:
            fenced[i] = True
            fence = (m.group(1)[0], len(m.group(1)), i)
    blocks, inside = [], [False] * len(lines)
    open_block = None                      # (idx, id, sha)
    for i, (content, _e) in enumerate(lines):
        if fenced[i]:
            continue
        bm = _BEGIN.match(content)
        if bm:
            open_block = (i, bm.group(1), (bm.group(2) or "").lower())
        elif open_block is not None and _END.match(content):
            idx, bid, sha = open_block
            body = "\n".join(c for c, _ in lines[idx + 1:i])
            blocks.append(BlockInfo(id=bid, sha=sha, body=_norm_body(body), start=idx,
                                    end=i, edited=body_sha(body) != sha))
            for k in range(idx, i + 1):
                inside[k] = True
            open_block = None
    headings, anchors = [], {}
    for i, (content, _e) in enumerate(lines):
        if fenced[i] or inside[i]:
            continue
        am = _ANCHOR.match(content)
        if am:
            anchors.setdefault(am.group(1), i)
            continue
        hm = _HEADING.match(content)
        if hm:
            headings.append((i, len(hm.group(1)), normalise_heading(hm.group(2) or "")))
    return _Scan(headings, blocks, anchors, fence[2] if fence is not None else None)


def check_block_id(block_id: str) -> None:
    """Raise ValueError when ``block_id`` cannot sit in a begin marker (a quote, a
    line break or ``--``, which would end the HTML comment)."""
    if '"' in block_id or "\n" in block_id or "\r" in block_id or "--" in block_id:
        raise ValueError(f"block id {block_id!r} cannot sit in a marker")


def _block_lines(block_id: str, body: str, nl: str) -> "tuple[list, str]":
    check_block_id(block_id)
    text = _norm_body(body)
    sha = body_sha(text)
    lines = [[f'<!-- ferrodac:block id="{block_id}" sha="{sha}" -->', nl]]
    lines += [[ln, nl] for ln in (text.split("\n") if text else [])]
    lines.append(["<!-- /ferrodac:block -->", nl])
    return lines, sha


def _is_blank(line: list) -> bool:
    return not line[0].strip()


def _insert(lines: list, at: int, new: list, nl: str, *, blank_before: bool,
            blank_after: bool) -> int:
    """Insert ``new`` at ``at`` with separating blank lines; returns the index of the
    first ``new`` line. A document without a final newline keeps none."""
    chunk = ([["", nl]] if blank_before else []) + new + ([["", nl]] if blank_after else [])
    if at >= len(lines) and lines and lines[-1][1] == "":
        lines[-1][1] = nl                  # the old last line now needs an ending …
        chunk[-1][1] = ""                  # … and the new last line goes without
    lines[at:at] = chunk
    return at + (1 if blank_before else 0)


def find_block(text: str, block_id: str) -> "BlockInfo | None":
    for b in _scan(_split(text)).blocks:
        if b.id == block_id:
            return b
    return None


def list_blocks(text: str) -> list:
    return list(_scan(_split(text)).blocks)


def find_heading(text: str, heading: str) -> "tuple[int, int, bool] | None":
    """``(line index, level, several matched)`` of the first heading matching
    ``heading``, or None."""
    want = normalise_heading(heading)
    hits = [(i, lv) for i, lv, n in _scan(_split(text)).headings if n == want]
    return (hits[0][0], hits[0][1], len(hits) > 1) if hits else None


def upsert_block(text: str, heading: str, block_id: str, body: str, *,
                 anchor: "str | None" = None, force: bool = False) -> "tuple[str, Outcome]":
    """Place ``body`` as the managed block ``block_id``; returns ``(new_text,
    Outcome)``. An existing block is replaced in place, wherever it now sits, unless
    a person edited it (``kept_edited``; ``force=True`` replaces it anyway)."""
    nl = _newline(text)
    lines = _split(text)
    scan = _scan(lines)
    new, sha = _block_lines(block_id, body, nl)
    want = normalise_heading(heading)
    hits = [(i, lv) for i, lv, n in scan.headings if n == want]
    multiple = len(hits) > 1
    for b in scan.blocks:
        if b.id != block_id:
            continue
        if b.edited and not force:
            return text, Outcome(KEPT_EDITED, block_id, heading, multiple, b.start + 1,
                                 b.sha, False)
        new[-1][1] = lines[b.end][1]       # the end marker keeps its own ending
        for ln in new[:-1]:
            ln[1] = lines[b.start][1] or nl
        lines[b.start:b.end + 1] = new
        out = _join(lines)
        return out, Outcome(REPLACED, block_id, heading, multiple, b.start + 1, sha,
                            out != text)
    def fenced_at(at: int) -> bool:
        return scan.open_fence is not None and at > scan.open_fence

    def refuse(found=None):
        return text, Outcome(NOT_PLACED, block_id, heading, multiple, 0, sha, False, found,
                             OPEN_FENCE)

    anchor_found = None
    if anchor is not None:
        idx = scan.anchors.get(anchor)
        anchor_found = idx is not None
        if idx is not None:
            at = idx + 1
            ends = {b.start: b.end for b in scan.blocks}
            j = at
            while j < len(lines) and (_is_blank(lines[j]) or j in ends):
                if j in ends:
                    at = ends[j] + 1
                    j = at
                else:
                    j += 1
            if fenced_at(at):
                return refuse(True)
            first = _insert(lines, at, new, nl, blank_before=True,
                            blank_after=at < len(lines) and not _is_blank(lines[at]))
            return _join(lines), Outcome(INSERTED, block_id, heading, multiple, first + 1,
                                         sha, True, True)
    if hits:
        h, level = hits[0]
        stop = next((i for i, lv, _n in scan.headings if i > h and lv <= level), len(lines))
        last = h
        for k in range(h + 1, stop):
            if not _is_blank(lines[k]):
                last = k
        at = last + 1
        if fenced_at(at):
            return refuse(anchor_found)
        first = _insert(lines, at, new, nl, blank_before=True,
                        blank_after=at < len(lines) and not _is_blank(lines[at]))
        return _join(lines), Outcome(INSERTED, block_id, heading, multiple, first + 1, sha,
                                     True, anchor_found)
    # no such heading: append "## Heading" and the block at the end
    if fenced_at(len(lines)):
        return refuse(anchor_found)
    title = heading.strip().lstrip("#").strip() or "Report"
    if not lines:
        lines = [[f"## {title}", nl], ["", nl]]
        first = len(lines)
        lines += new
    else:
        last = len(lines) - 1
        while last >= 0 and _is_blank(lines[last]):
            last -= 1
        at = len(lines)
        head = [[f"## {title}", nl], ["", nl]]
        first = _insert(lines, at, head + new, nl, blank_before=last >= 0
                        and at - 1 == last, blank_after=False) + 2
    return _join(lines), Outcome(HEADING_CREATED, block_id, heading, False, first + 1, sha,
                                 True, anchor_found)


def remove_block(text: str, block_id: str, *, force: bool = False) -> "tuple[str, str]":
    """Drop the block ``block_id`` (markers and body, plus one blank line before it
    when that leaves no double blank); returns ``(new_text, "removed" | "missing" |
    "kept_edited")``. A hand-edited block is kept unless ``force``."""
    lines = _split(text)
    for b in _scan(lines).blocks:
        if b.id != block_id:
            continue
        if b.edited and not force:
            return text, KEPT_EDITED
        start, end = b.start, b.end
        after_blank = end + 1 >= len(lines) or _is_blank(lines[end + 1])
        if start > 0 and _is_blank(lines[start - 1]) and after_blank:
            start -= 1
        last_ending = lines[end][1]
        del lines[start:end + 1]
        if lines and start >= len(lines) and last_ending == "":
            lines[-1][1] = ""
        return _join(lines), "removed"
    return text, "missing"
