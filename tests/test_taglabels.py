"""Tag-label clustering (ferrodac.ui.taglabels): which tag labels stay readable
side by side. Qt-free: pixel positions + a label thickness in, groups out."""

import random

from ferrodac.ui.taglabels import (
    LABEL_GAP_PX,
    TOOLTIP_HEAD,
    TOOLTIP_TAIL,
    cluster_labels,
    cluster_suffix,
    cluster_tooltip,
    label_on_later_side,
)

S = 20.0                     # label thickness (px)


def test_no_tags_no_groups():
    assert cluster_labels([], S) == []


def test_far_apart_tags_keep_their_own_labels():
    assert cluster_labels([100.0, 300.0, 600.0], S) == [[0], [1], [2]]


def test_tags_a_few_px_apart_fold_into_one_group_shown_by_the_newest():
    groups = cluster_labels([100.0, 103.0, 106.0, 400.0], S)
    assert groups == [[0, 1, 2], [3]]
    assert groups[0][-1] == 2                        # the newest is the shown label


def test_the_boundary_is_one_label_thickness_plus_the_gap():
    apart = S + LABEL_GAP_PX
    assert cluster_labels([100.0, 100.0 + apart], S) == [[0], [1]]
    assert cluster_labels([100.0, 100.0 + apart - 0.5], S) == [[0, 1]]


def test_a_chain_is_cut_from_the_newest_end():
    # 15 px steps < S: greedy from the newest, so the newest's label shows and
    # the next shown one is the first tag clear of it
    assert cluster_labels([100.0, 115.0, 130.0, 145.0], S) == [[0, 1], [2, 3]]


def test_input_order_does_not_matter_and_indices_come_back_in_time_order():
    assert cluster_labels([106.0, 400.0, 100.0, 103.0], S) == [[2, 3, 0], [1]]


def test_on_a_tie_the_later_entry_counts_as_newer():
    assert cluster_labels([50.0, 50.0], S) == [[0, 1]]


def test_a_label_at_the_earliest_edge_sits_on_the_later_side():
    # 25 px apart clears a label thickness (+ gap) away from the edge ...
    assert cluster_labels([105.0, 130.0], S) == [[0], [1]]
    # ... but within S of the earliest edge the label flips onto the later side
    # ([p, p + S]) and so meets the next tag's label ([p - S, p])
    assert cluster_labels([5.0, 30.0], S) == [[0, 1]]
    assert cluster_labels([5.0, 30.0 + S], S) == [[0], [1]]


def test_only_lines_within_one_label_thickness_of_the_earliest_edge_switch_side():
    assert label_on_later_side(0.0, S) and label_on_later_side(S - 0.1, S)
    assert not label_on_later_side(S, S) and not label_on_later_side(300.0, S)


def test_a_line_outside_the_view_neither_shows_nor_takes_a_label():
    # W just past the view's latest edge (1009 > 1000) would be the newest, so it
    # anchored the group and hid V's label behind its own, clipped one; off
    # screen it belongs to no group and V keeps its label (no "+1")
    assert cluster_labels([500.0, 995.0, 1009.0], S, extent=1000.0) == [[0], [1]]
    # a line just before the earliest edge is dropped the same way
    assert cluster_labels([-3.0, 10.0, 300.0], S, extent=1000.0) == [[1], [2]]
    # both edges themselves are in view
    assert cluster_labels([0.0, 1000.0], S, extent=1000.0) == [[0], [1]]
    assert cluster_labels([-1.0, 1001.0], S, extent=1000.0) == []
    # without an extent every line counts, as before
    assert cluster_labels([995.0, 1009.0], S) == [[0, 1]]


def _box(p):
    return (p, p + S) if p < S else (p - S, p)


def test_shown_labels_never_overlap():
    rnd = random.Random(7)
    for _ in range(200):
        pos = [rnd.uniform(-30.0, 600.0) for _ in range(rnd.randint(1, 40))]
        groups = cluster_labels(pos, S)
        assert sorted(i for g in groups for i in g) == list(range(len(pos)))
        _check_groups(pos, groups)


def test_shown_labels_never_overlap_and_only_in_view_lines_count():
    rnd = random.Random(11)
    for _ in range(200):
        pos = [rnd.uniform(-60.0, 560.0) for _ in range(rnd.randint(1, 40))]
        groups = cluster_labels(pos, S, extent=500.0)
        assert (sorted(i for g in groups for i in g)
                == [i for i, p in enumerate(pos) if 0.0 <= p <= 500.0])
        _check_groups(pos, groups)


def _check_groups(pos, groups):
    shown = [_box(pos[g[-1]]) for g in groups]
    for (_lo0, hi0), (lo1, _hi1) in zip(shown, shown[1:], strict=False):
        assert hi0 + LABEL_GAP_PX <= lo1 + 1e-9
    for g in groups:                                 # members in time order, the
        ps = [pos[i] for i in g]                     # shown one is the newest
        assert ps == sorted(ps)


def test_suffix_counts_the_folded_tags():
    assert cluster_suffix(1) == ""
    assert cluster_suffix(2) == " +1"
    assert cluster_suffix(3) == " +2"


def test_tooltip_lists_every_tag_oldest_first():
    assert cluster_tooltip([(1.7e9, "only")]) == ""
    tip = cluster_tooltip([(1.7e9, "pump on"), (1.7e9 + 1, ""), (1.7e9 + 2, "vent")])
    lines = tip.splitlines()
    assert lines[0] == "3 tags here, oldest first:"
    assert lines[1].endswith("  pump on")
    assert lines[2].endswith("  (no label)")
    assert lines[3].endswith("  vent")


def test_a_long_group_tooltip_lists_its_oldest_and_newest_tags_only():
    n = TOOLTIP_HEAD + TOOLTIP_TAIL + 1               # still fits: every row
    tip = cluster_tooltip([(1.7e9 + i, f"step {i}") for i in range(n)])
    assert len(tip.splitlines()) == 1 + n and "more" not in tip
    n = 150                                           # a parked waterfall's cap
    lines = cluster_tooltip([(1.7e9 + i, f"step {i}") for i in range(n)]).splitlines()
    assert lines[0] == "150 tags here, oldest first:"
    assert len(lines) == 1 + TOOLTIP_HEAD + 1 + TOOLTIP_TAIL
    assert lines[TOOLTIP_HEAD].endswith("  step 3")
    assert lines[TOOLTIP_HEAD + 1] == f"… {n - TOOLTIP_HEAD - TOOLTIP_TAIL} more"
    assert lines[TOOLTIP_HEAD + 2].endswith(f"  step {n - TOOLTIP_TAIL}")
    assert lines[-1].endswith(f"  step {n - 1}")
