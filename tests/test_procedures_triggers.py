"""Trigger logic (DESIGN §18.4 "Triggers"): the threshold state machine, edge
triggering for predicates, tag delivery (targeting, origins, own results), watch
windows — and the invariant everything rests on: the same samples fed live
(incrementally) and replayed (one batch) produce identical events."""

from __future__ import annotations

import json
import math
import random

from procedures_fakes import T0, make_tag

from ferrodac.procedures.contract import RecordingTrigger, TagTrigger, ThresholdTrigger
from ferrodac.procedures.events import (PredicateEvent, ReadingEvent, SpanEvent, TagEvent,
                                        ThresholdEvent, event_from_dict, event_to_dict)
from ferrodac.procedures.triggers import (EdgeDetector, PredicateView, ThresholdDetector,
                                          dedupe_key, resolve_window, tag_fires,
                                          tag_matches, targets, window_closed)
from ferrodac.store.intervals import GAP_MIN_S


def feed(det, samples):
    return [ev for t, v in samples if (ev := det.feed(t, v)) is not None]


def test_first_sample_only_sets_state():
    det = ThresholdDetector(ThresholdTrigger("p", below=1.0), "k")
    assert feed(det, [(0, 0.5), (1, 0.4)]) == []          # already below: no event
    assert feed(det, [(2, 2.0), (3, 0.9)]) == [ThresholdEvent("p", "k", 3.0, 0.9, below=1.0)]


def test_hold_in_data_time_and_event_at_t_cross():
    det = ThresholdDetector(ThresholdTrigger("p", below=1.0, hold_s=5), "k")
    evs = feed(det, [(0, 5), (1, 0.9), (3, 0.8), (5, 0.7), (6, 0.6), (7, 0.5)])
    assert evs == [ThresholdEvent("p", "k", 1.0, 0.9, 1.0, None, 5.0)]   # fires at 6 >= 1+5
    det2 = ThresholdDetector(ThresholdTrigger("p", below=1.0, hold_s=5), "k")
    # a blip back above before the hold elapsed restarts t_cross
    evs = feed(det2, [(0, 5), (1, 0.9), (3, 1.5), (4, 0.9), (8, 0.9), (9, 0.8)])
    assert [(e.t_cross, e.value) for e in evs] == [(4.0, 0.9)]


def test_rearm_needs_the_opposite_for_hold_s():
    det = ThresholdDetector(ThresholdTrigger("p", above=10.0, hold_s=2), "k")
    s = [(0, 0), (1, 11), (3, 12),                      # fires (t_cross 1)
         (4, 9), (5, 11), (6, 12),                      # only 1 s below: not re-armed
         (7, 9), (9, 9), (10, 11), (12, 11)]            # re-armed at 9; fires t_cross 10
    assert [e.t_cross for e in feed(det, s)] == [1.0, 10.0]


def test_gap_resets_to_unknown_and_nan_out_of_order_are_ignored():
    det = ThresholdDetector(ThresholdTrigger("p", below=1.0), "k")
    gap = GAP_MIN_S + 1
    s = [(0, 5), (1, math.nan), (2, 4), (1.5, 0.1),     # NaN and backwards: ignored
         (2 + gap, 0.5),                                # after the gap: first sample again
         (3 + gap, 0.4), (4 + gap, 2), (5 + gap, 0.3)]
    assert [e.t_cross for e in feed(det, s)] == [5 + gap]


def test_event_id_and_dedupe_key_are_pure():
    ms = round((T0 + 1.2345) * 1000)
    ev = ThresholdEvent("pressure", "dev/p", T0 + 1.2345, 1e-4, below=1e-3)
    assert ev.id == f"thr:pressure:below0.001:{ms}"
    assert dedupe_key("inst", ev) == f"inst|{ev.id}|{ms}|"
    held = ThresholdEvent("pressure", "dev/p", T0 + 1.2345, 12.0, above=10, hold_s=2)
    assert held.id == f"thr:pressure:above10:h2:{ms}"
    tag = make_tag("abc", T0, "pumpdown", t_end=T0 + 5)
    assert dedupe_key("i", TagEvent(tag)) == f"i|abc|{round(T0 * 1000)}|{round((T0 + 5) * 1000)}"


def _random_series(rng, n=3000):
    t, out = T0, []
    for _ in range(n):
        t += rng.choice([0.5, 1.0, 1.0, 2.0, GAP_MIN_S + 5 if rng.random() < 0.01 else 1.0])
        v = 5.0 + 2.5 * math.sin((t - T0) / 40.0) + rng.gauss(0, 0.4)
        if rng.random() < 0.003:
            out.append((t, math.nan))
        else:
            out.append((t, v))
        if rng.random() < 0.05:
            out.append((t, v + 0.1))                        # equal timestamps
    return out


def test_two_thresholds_on_one_sink_are_two_events():
    """One sample crossing two levels gives two events with distinct ids (two runs,
    two blocks), each naming its own trigger."""
    rough = ThresholdDetector(ThresholdTrigger("p", below=1e-2), "k")
    high = ThresholdDetector(ThresholdTrigger("p", below=1e-3), "k")
    s = [(0, 1.0), (1, 1e-4)]
    (a,), (b,) = feed(rough, s), feed(high, s)
    assert a.t == b.t and a.id != b.id
    assert dedupe_key("i", a) != dedupe_key("i", b)
    assert (a.below, b.below) == (1e-2, 1e-3)


def test_keyed_predicate_dedupes_on_the_key_not_the_time():
    """A key that fired once has the same id and dedupe key whenever it fires again
    (a fresh detector after a restart, a replay starting later)."""
    src1 = ReadingEvent("p", "k", T0 + 100, 1.0)
    src2 = ReadingEvent("p", "k", T0 + 200, 1.0)
    e1, e2 = PredicateEvent(src1, "h", "batch-42"), PredicateEvent(src2, "h", "batch-42")
    assert e1.id == e2.id == "evt:h:batch-42"
    assert dedupe_key("A", e1) == dedupe_key("A", e2) == "A|evt:h:batch-42||"
    assert PredicateEvent(src1, "other", "batch-42").id != e1.id     # per handler
    bool_ev = PredicateEvent(src1, "h", None)
    assert dedupe_key("A", bool_ev) == f"A|evt:h:{round((T0 + 100) * 1000)}|" \
        f"{round((T0 + 100) * 1000)}|"


def test_live_incremental_equals_replay_batch():
    rng = random.Random(7)
    for trig in (ThresholdTrigger("p", below=4.0), ThresholdTrigger("p", below=4.0, hold_s=3),
                 ThresholdTrigger("p", above=6.0, hold_s=10)):
        samples = _random_series(rng)
        live = ThresholdDetector(trig, "k")
        live_events = []
        i = 0
        while i < len(samples):                     # arrives in random-sized chunks
            n = rng.randint(1, 50)
            live_events += feed(live, samples[i:i + n])
            i += n
        batch = ThresholdDetector(trig, "k").feed_many([s[0] for s in samples],
                                                       [s[1] for s in samples])
        assert live_events == batch and len(batch) > 2
        assert [e.id for e in live_events] == [e.id for e in batch]


def test_edge_detector_bool_and_key():
    seq = iter([False, True, True, False, True])
    edge = EdgeDetector(lambda view, ev: next(seq), "h")
    view = PredicateView(None, {}, {})
    assert [edge.feed(view)[0] for _ in range(5)] == [False, True, False, False, True]
    keys = iter([None, "a", "a", None, "b", "a", "c"])
    edge = EdgeDetector(lambda view, ev: next(keys), "h")
    fired = [edge.feed(view) for _ in range(7)]
    assert [f for f, _k in fired] == [False, True, False, False, True, False, True]
    assert [k for f, k in fired if f] == ["a", "b", "c"]


def test_edge_detector_starts_unknown():
    """The first evaluation after (re)arming never fires: a re-arm inside a true
    region, or a replay window starting inside one, adds no event."""
    view = PredicateView(None, {}, {})
    seq = iter([True, True, False, True])
    edge = EdgeDetector(lambda view, ev: next(seq), "h")
    assert [edge.feed(view)[0] for _ in range(4)] == [False, False, False, True]
    keys = iter(["a", "a", "b"])
    edge = EdgeDetector(lambda view, ev: next(keys), "h")
    assert [edge.feed(view)[0] for _ in range(3)] == [False, False, True]


def test_predicate_view_is_restricted():
    view = PredicateView("ev", {"x": 1}, {"p": (T0, 0.5)})
    assert view.value("p") == 0.5 and view.value("q") is None
    assert not hasattr(view, "read")


def test_tag_matching_and_targeting():
    tag = make_tag("t1", T0, "pumpdown", label="A")
    assert tag_matches(TagTrigger("pumpdown"), tag)
    assert tag_matches(TagTrigger("pumpdown", label="A"), tag)
    assert not tag_matches(TagTrigger("pumpdown", label="B"), tag)
    assert not tag_matches(TagTrigger("vent"), tag)
    rec = make_tag("r", T0, "recording")
    assert not tag_matches(RecordingTrigger(), rec)        # still recording
    rec.t_end = T0 + 10
    assert tag_matches(RecordingTrigger(), rec)
    gone = make_tag("g", T0, "pumpdown", deleted=True)
    assert not tag_matches(TagTrigger("pumpdown"), gone)
    aimed = make_tag("t2", T0, "pumpdown", refs=["procedure:A", "sample:s1"])
    assert targets(aimed) == {"A"}


def test_delivery_rules():
    win = (T0 + 100, T0 + 200)
    user_old = make_tag("u", T0, "pumpdown")
    assert tag_fires("A", user_old, local=True, window=win)            # user: always
    assert not tag_fires("A", user_old, local=False, window=win)       # hub arrival
    aimed_b = make_tag("x", T0, "pumpdown", refs=["procedure:B"])
    assert not tag_fires("A", aimed_b, local=True, window=win)         # aimed elsewhere
    assert tag_fires("B", aimed_b, local=True, window=win)             # aimed here, old
    # a hub arrival never fires live, even aimed here: the manual run it records ran
    # on the machine that made it (§18.4 "Not in this step"); a replay admits it
    assert not tag_fires("B", aimed_b, local=False, window=win)
    assert tag_fires("B", aimed_b, local=False, window=win, replay=True)
    assert not tag_fires("A", aimed_b, local=False, window=win, replay=True)
    dev_out = make_tag("d", T0, "pumpdown", origin_kind="device")
    dev_in = make_tag("d2", T0 + 150, "pumpdown", origin_kind="device")
    assert not tag_fires("A", dev_out, local=True, window=win)         # window by data time
    assert tag_fires("A", dev_in, local=True, window=win)
    proc_in = make_tag("p", T0 + 150, "result", origin_kind="processor")
    assert tag_fires("A", proc_in, local=True, window=win)
    own = make_tag("o", T0 + 150, "result", origin_kind="procedure", origin_id="A",
                   refs=["procedure:A"])
    assert not tag_fires("A", own, local=True, window=win)             # never back to itself
    other = make_tag("o2", T0 + 150, "result", origin_kind="procedure", origin_id="B")
    assert tag_fires("A", other, local=True, window=win)
    # replay (Build report): hub tags count, user tags respect the window
    assert not tag_fires("A", user_old, local=True, window=win, replay=True)
    assert tag_fires("A", make_tag("h", T0 + 150, "x"), local=False, window=win, replay=True)


def test_watch_windows():
    assert resolve_window("campaign", span=(T0, None), enabled_at=T0 + 5) == (T0, None)
    assert resolve_window("campaign", span=(T0, T0 + 9)) == (T0, T0 + 9)
    assert resolve_window("campaign", span=None, enabled_at=T0 + 5) == (T0 + 5, None)
    assert resolve_window("live", span=(T0, None), enabled_at=T0 + 5) == (T0 + 5, None)
    assert resolve_window({"t0": T0 + 1, "t1": None}) == (T0 + 1, None)
    assert resolve_window({"t0": T0 + 1, "t1": T0 + 2}) == (T0 + 1, T0 + 2)
    assert resolve_window("live", enabled_at=None)[0] == math.inf     # never enabled: nothing
    assert window_closed((T0, T0 + 1), T0 + 2) and not window_closed((T0, None), T0 + 2)


def test_event_dict_round_trip():
    tag = make_tag("t", T0, "pumpdown", label="L", refs=["sample:s"], projects=["p"])
    for ev in (TagEvent(tag, True, True), ThresholdEvent("p", "k", T0, 1.5),
               ThresholdEvent("p", "k", T0, 1.5, None, 1.0, 3.0),
               SpanEvent(T0, T0 + 9), ReadingEvent("p", "k", T0, 2.0),
               PredicateEvent(ReadingEvent("p", "k", T0, 2.0), "h", "key1"),
               PredicateEvent(ReadingEvent("p", "k", T0, 2.0), "h", ("s1", 2)),
               PredicateEvent(ReadingEvent("p", "k", T0, 2.0), "h", ("s", ("n", 1))),
               PredicateEvent(TagEvent(tag), "h", None)):
        # through JSON, as the run log stores it: a tuple key comes back a tuple, so
        # Run again replaces the original block instead of writing a second one
        back = event_from_dict(json.loads(json.dumps(event_to_dict(ev))))
        assert back.id == ev.id and back.t == ev.t and type(back) is type(ev)
    back = event_from_dict(event_to_dict(TagEvent(tag)))
    assert back.tag.refs == ["sample:s"] and back.label == "L"     # attribute passthrough
    moved = make_tag("t", T0 + 7, "pumpdown")
    back = event_from_dict(event_to_dict(TagEvent(tag)), {"t": moved}.get)
    assert back.t == T0 + 7                                          # the current tag wins
