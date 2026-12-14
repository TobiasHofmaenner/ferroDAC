"""Which tag labels stay readable side by side on a time plot (Qt-free).

A tag is a line across a plot's time axis with its label lying along it: on a
time chart the line is vertical and the label text runs top-down beside it; on
a waterfall (time = Y) the line is horizontal and so is the label. Either way a
label is a strip ``size`` px thick across the time axis, so two tags closer than
that on screen print their labels over each other. ``cluster_labels`` groups
such tags; the panel then shows ONE label per group, the newest tag's, followed
by ``" +N"`` (``cluster_suffix``), keeps every tag's line drawn, and puts the whole
group in the label's hover tooltip (``cluster_tooltip``, oldest first).

Geometry shared with the panels' label item (panels._TagLabel), which takes its
side from ``label_on_later_side`` at each layout: a label sits on the
EARLIER-time side of its line, so the newest tag at a live chart's leading edge
is never clipped; a line within one label thickness of the view's earliest edge
has its label on the later side instead, so it is not clipped there either. A
line outside the view shows no label at all (a label beside a line you cannot
see belongs to nothing on screen).
"""

from __future__ import annotations

from collections.abc import Sequence

from ._common import clock_text

LABEL_GAP_PX = 2.0      # clear space wanted between two shown labels
TOOLTIP_HEAD = 4        # a long group's tooltip lists its oldest few tags ...
TOOLTIP_TAIL = 15       # ... and its newest ones, with "… K more" between


def label_on_later_side(p: float, size: float) -> bool:
    """Whether the label of a line ``p`` px from the view's earliest edge sits on
    the line's LATER-time side: only within one label thickness of that edge."""
    return p < size


def _box(p: float, size: float) -> tuple[float, float]:
    """The px span a label occupies across the time axis (see the module doc)."""
    return (p, p + size) if label_on_later_side(p, size) else (p - size, p)


def cluster_labels(positions: Sequence[float], size: float,
                   extent: float | None = None,
                   gap: float = LABEL_GAP_PX) -> list[list[int]]:
    """Group tags whose labels would overlap on screen.

    ``positions``: each tag line's screen position in px along the time axis,
    measured from the view's EARLIEST-time edge (so it grows with time; 0 = that
    edge). ``size``: a label's thickness across the axis in px (its text height).
    ``extent``: the view's length along the time axis in px; a line outside
    ``[0, extent]`` is off screen and belongs to NO group (its label stays
    hidden, it adds nothing to a "+N"). None: every line counts.

    Greedy from the newest in-view tag: it keeps its label; each older tag whose
    label would come within ``gap`` px of that shown label joins its group (label
    hidden); the first older tag clear of it shows its own label and anchors the
    next group. Shown labels therefore never overlap, and the newest in-view
    tag's label is always the one shown (a tag just added on a live chart is
    never the one folded into "+N"). Ties keep the input order (the later one
    counts as newer).

    Returns the groups in time order, each a list of indices into ``positions``
    in time order; a group's LAST index is the tag whose label is shown."""
    s = max(float(size), 0.0)
    order = sorted(range(len(positions)), key=lambda i: positions[i])
    if extent is not None:
        order = [i for i in order if 0.0 <= positions[i] <= extent]
    if not order:
        return []
    groups: list[list[int]] = []
    head = order[-1]
    cur = [head]
    shown_lo = _box(float(positions[head]), s)[0]
    for i in reversed(order[:-1]):
        lo, hi = _box(float(positions[i]), s)
        if hi + gap > shown_lo:
            cur.append(i)
        else:
            groups.append(cur[::-1])
            cur = [i]
            shown_lo = lo
    groups.append(cur[::-1])
    groups.reverse()
    return groups


def cluster_suffix(count: int) -> str:
    """What a group of ``count`` tags appends to its shown label: ``" +N"``
    (N = the tags folded into it), nothing for a lone tag."""
    return "" if count <= 1 else f" +{count - 1}"


def cluster_tooltip(entries: Sequence[tuple[float, str]]) -> str:
    """The hover text of a group: one line per tag, ``(t, label)`` pairs in time
    order (oldest first, so the shown, newest tag is last). Empty for a lone tag.
    A long group (a procedure tagging every step, seen zoomed out) lists only its
    oldest ``TOOLTIP_HEAD`` and newest ``TOOLTIP_TAIL`` tags with "… K more"
    between, so the tooltip still fits on a screen. The fixed first line keeps Qt
    from reading a label as rich text."""
    n = len(entries)
    if n <= 1:
        return ""

    def row(entry: tuple[float, str]) -> str:
        t, label = entry
        return f"{clock_text(t)}  {label or '(no label)'}"

    if n > TOOLTIP_HEAD + TOOLTIP_TAIL + 1:
        rows = [*map(row, entries[:TOOLTIP_HEAD]),
                f"… {n - TOOLTIP_HEAD - TOOLTIP_TAIL} more",
                *map(row, entries[n - TOOLTIP_TAIL:])]
    else:
        rows = [row(e) for e in entries]
    return "\n".join([f"{n} tags here, oldest first:", *rows])
