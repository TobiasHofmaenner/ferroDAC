"""Events dock (docks.EventsPanel): incremental update, not a full rebuild.

A markers change used to tear down and rebuild every card (1.26 s per change with
1k tags, 16 s with 10k), even while the dock was hidden. The panel now keeps one
card per shown marker, keyed by id with a signature of what the card renders: an
unchanged marker keeps its card, an edited one gets a new card, a vanished one is
disposed, and a hidden panel defers the work to its next show. Each section shows
the most recent ``_cap`` markers and ends with a 'Show N older…' button."""

import time
import types

import pytest

pytest.importorskip("qtpy")

pytestmark = pytest.mark.ui


def _process_until(qapp, cond, timeout=3.0):
    """Pump the event loop until cond() is true (or timeout): the panel refreshes on
    the model's coalesced ``changed`` (a 0-ms single-shot timer)."""
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    return cond()


def _counting_row(panel):
    """Wrap panel._row so the test can count how many cards get built."""
    calls = []
    real = panel._row

    def row(m):
        calls.append(m.id)
        return real(m)

    panel._row = row
    return calls


def _panel(markers, show=True):
    from ferrodac.ui.docks import EventsPanel
    clock = types.SimpleNamespace(rel=lambda t: t)
    panel = EventsPanel(markers, clock)
    if show:
        panel.show()
    return panel


def _dispose(qapp, panel):
    panel.close()
    panel.deleteLater()
    qapp.processEvents()


def _section(panel, title):
    """The widgets laid out in a section, in layout order."""
    grp = panel._groups[title]
    return [grp._bl.itemAt(i).widget() for i in range(grp._bl.count())]


def _tags(n, t0=1000.0):
    from ferrodac.core.markers import MarkerModel
    ms = MarkerModel()
    mids = [ms.add(t0 + i, label=f"T{i}") for i in range(n)]
    return ms, mids


def test_reuses_unchanged_cards(qapp):
    ms, mids = _tags(50)
    panel = _panel(ms)
    try:
        _process_until(qapp, lambda: len(panel._cards) == 50)
        before = {mid: panel._cards[mid][0] for mid in mids}
        calls = _counting_row(panel)
        new = ms.add(5000.0, label="new")
        assert _process_until(qapp, lambda: new in panel._cards)
        assert calls == [new]                         # one card built, not 51
        for mid, card in before.items():
            assert panel._cards[mid][0] is card       # untouched cards are reused
        assert _section(panel, "Tags")[-1] is panel._cards[new][0]
        assert panel._groups["Tags"]._btn.text() == "Tags  (51)"
        assert panel._label.text() == "Events  (51)"
    finally:
        _dispose(qapp, panel)


def test_rebuilds_only_edited_card(qapp):
    ms, mids = _tags(10)
    panel = _panel(ms)
    try:
        before = {mid: panel._cards[mid][0] for mid in mids}
        calls = _counting_row(panel)
        ms.update(mids[3], label="renamed")
        panel._refresh()
        assert calls == [mids[3]]
        assert panel._cards[mids[3]][0] is not before[mids[3]]
        for mid in mids[:3] + mids[4:]:
            assert panel._cards[mid][0] is before[mid]
        assert _section(panel, "Tags")[3] is panel._cards[mids[3]][0]
        assert before[mids[3]].isHidden()             # the old card is disposed
        assert before[mids[3]].parent() is None
        # a comment edit changes what the card renders, too
        ms.update(mids[5], comment="hello")
        panel._refresh()
        assert calls == [mids[3], mids[5]]
    finally:
        _dispose(qapp, panel)


def test_removes_deleted_card(qapp):
    ms, mids = _tags(10)
    panel = _panel(ms)
    try:
        gone = panel._cards[mids[4]][0]
        calls = _counting_row(panel)
        ms.remove(mids[4])
        panel._refresh()
        assert calls == []                            # nothing rebuilt
        assert mids[4] not in panel._cards
        assert gone.isHidden() and gone.parent() is None
        assert gone not in _section(panel, "Tags")
        assert len(_section(panel, "Tags")) == 9
        assert panel._groups["Tags"]._btn.text() == "Tags  (9)"
        # the last tag gone: the empty group is disposed, the placeholder shows
        for mid in mids:
            ms.remove(mid)
        grp = panel._groups["Tags"]
        panel._refresh()
        assert panel._cards == {} and "Tags" not in panel._groups
        assert grp.isHidden() and grp.parent() is None
        assert panel._placeholder is not None
        assert panel._layout.itemAt(0).widget() is panel._placeholder
    finally:
        _dispose(qapp, panel)


def test_orders_by_time(qapp):
    ms, mids = _tags(5)
    panel = _panel(ms)
    try:
        older = ms.add(10.0, label="older")           # before every other tag
        panel._refresh()
        order = _section(panel, "Tags")
        assert order[0] is panel._cards[older][0]
        assert order[1:] == [panel._cards[mid][0] for mid in mids]
        # a moved tag moves its card (same marker, new time → rebuilt in place)
        ms.move(mids[0], 9999.0)
        panel._refresh()
        assert _section(panel, "Tags")[-1] is panel._cards[mids[0]][0]
    finally:
        _dispose(qapp, panel)


def test_recording_moves_between_sections(qapp):
    from ferrodac.core.tag import RECORDING
    from ferrodac.ui.docks import CollapsibleGroup
    ms, mids = _tags(3)
    panel = _panel(ms)
    try:
        rec = ms.add(1001.5, kind=RECORDING, label="REC")   # live: a point for now
        panel._refresh()
        assert panel._cards[rec][0] in _section(panel, "Tags")
        assert "Recordings" not in panel._groups
        ms.update(rec, t_end=1100.0)                        # stopped: now a span
        panel._refresh()
        assert _section(panel, "Recordings") == [panel._cards[rec][0]]
        assert len(_section(panel, "Tags")) == 3
        tops = [panel._layout.itemAt(i).widget() for i in range(panel._layout.count())]
        groups = [w for w in tops if isinstance(w, CollapsibleGroup)]
        assert groups == [panel._filters, panel._groups["Recordings"], panel._groups["Tags"]]
    finally:
        _dispose(qapp, panel)


def test_defers_while_hidden(qapp):
    ms, mids = _tags(3)
    panel = _panel(ms, show=False)                    # built once at construction
    try:
        assert set(panel._cards) == set(mids)
        calls = _counting_row(panel)
        new = ms.add(2000.0, label="later")
        assert _process_until(qapp, lambda: panel._dirty)
        assert calls == []                            # no card work while hidden
        assert new not in panel._cards
        panel.show()
        assert calls == [new]                         # caught up on show
        card = panel._cards[new][0]
        assert _section(panel, "Tags")[-1] is card
        assert _process_until(qapp, card.isVisible)
        assert not panel._dirty
    finally:
        _dispose(qapp, panel)


def test_cap_and_show_more(qapp):
    from qtpy.QtWidgets import QToolButton
    ms, mids = _tags(700)
    panel = _panel(ms)
    try:
        assert len(panel._cards) == 300
        assert set(panel._cards) == set(mids[-300:])  # the most recent 300
        last = _section(panel, "Tags")[-1]
        assert isinstance(last, QToolButton)
        assert last.text() == "Show 400 older…"
        assert panel._groups["Tags"]._btn.text() == "Tags  (700)"
        last.click()
        assert len(panel._cards) == 600
        assert set(panel._cards) == set(mids[-600:])
        assert _section(panel, "Tags")[-1].text() == "Show 100 older…"
        _section(panel, "Tags")[-1].click()
        assert len(panel._cards) == 700
        assert not any(isinstance(w, QToolButton) for w in _section(panel, "Tags"))
    finally:
        _dispose(qapp, panel)
