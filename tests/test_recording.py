"""RecordingController — the recording lifecycle, now testable headless (no Qt).

Pins the policy the audit wanted out of the Qt shell: start/stop opens+closes a
REC marker and finalises (exports) the span; a crashed open recording is recovered
with an end time computed from the store's coverage.
"""
from types import SimpleNamespace

import numpy as np
import pytest
from faults import tear_epoch

from ferrodac.core.recording import RecordingController
from ferrodac.core.tag import RECORDING
from ferrodac.store import Resolver, ZarrStore


class FakeMarkers:
    def __init__(self, existing=()):
        self._m = {m.id: m for m in existing}
        self._n = 0

    def add(self, t, kind, label, comment):
        self._n += 1
        mid = f"m{self._n}"
        self._m[mid] = SimpleNamespace(id=mid, t=t, kind=kind, label=label,
                                       comment=comment, t_end=None, run_dir=None)
        return mid

    def get(self, mid):
        return self._m.get(mid)

    def update(self, mid, **kw):
        for k, v in kw.items():
            setattr(self._m[mid], k, v)

    def all(self):
        return list(self._m.values())


class FakeResolver:
    def __init__(self, cov):
        self._cov = cov

    def coverage(self, key):
        return self._cov.get(key, [])


def _controller(markers, resolver, exports, saved, commits, now=1000.0):
    def run_export(dest, sources, t0, t1, *, flush, exclusive, on_ok, on_fail):
        exports.append(SimpleNamespace(dest=dest, sources=sources, t0=t0, t1=t1,
                                       flush=flush, exclusive=exclusive,
                                       on_ok=on_ok, on_fail=on_fail))
    return RecordingController(
        markers=markers, resolver=resolver, store_writer=None,
        run_export=run_export, runs_dir=lambda: "/runs",
        export_sources=lambda: ["dev/ch"],
        on_saved=lambda mid, dest, n: saved.append((mid, dest, n)),
        commit=lambda msg: commits.append(msg), now=lambda: now)


def test_start_stop_finalises_and_saves():
    markers = FakeMarkers()
    exports, saved, commits = [], [], []
    rc = _controller(markers, FakeResolver({}), exports, saved, commits)

    assert rc.toggle() == "started" and rc.recording
    mid = rc.open_mid
    assert markers.get(mid).kind == RECORDING

    assert rc.toggle() == "stopped" and not rc.recording
    assert markers.get(mid).t_end == 1000.0            # region closed
    assert len(exports) == 1                           # export kicked off
    e = exports[0]
    assert e.dest.startswith("/runs") and "run_" in e.dest and e.flush

    e.on_ok({"sources": ["dev/ch", "dev/ch2"]})        # export finished
    assert markers.get(mid).run_dir == e.dest
    assert saved == [(mid, e.dest, 2)]
    assert commits and commits[0].startswith("Recorded run_")


def test_a_failed_export_at_stop_says_so_on_the_recording_card():
    """The export at Stop failed (the hub unreachable for a colleague's channel,
    DESIGN §22 I-16): the card kept saying "recording…" and an 8 s status line was
    the only word. The card's placeholder comment now says the export failed and how
    to export again; the status line stays 30 s. A comment the user wrote stays."""
    from ferrodac.core.recording import EXPORT_FAILED_COMMENT
    markers = FakeMarkers()
    exports, saved, commits, status = [], [], [], []
    rc = _controller(markers, FakeResolver({}), exports, saved, commits)
    rc._on_status = lambda msg, timeout=0: status.append((msg, timeout))
    rc.toggle()
    mid = rc.open_mid
    assert markers.get(mid).comment == "recording…"
    rc.toggle()
    exports[0].on_fail("Foreline (hub/f) could not be read from the hub for …")
    assert markers.get(mid).comment == EXPORT_FAILED_COMMENT
    assert "⬇ CSV" in EXPORT_FAILED_COMMENT
    assert status[-1] == ("Recording kept; export failed: Foreline (hub/f) could not "
                          "be read from the hub for …", 30000)
    assert markers.get(mid).run_dir is None and saved == [] and commits == []
    rc.toggle()                                        # the user's own comment stays
    mid2 = rc.open_mid
    markers.update(mid2, comment="leak test 3")
    rc.toggle()
    exports[1].on_fail("disk full")
    assert markers.get(mid2).comment == "leak test 3"


def test_export_again_redoes_the_export_at_stop_into_the_project():
    """The card's ⬇ CSV after a failed export at Stop (§22 I-16): the same export
    into the project's run folder — run_dir, the comment and the boundary commit as
    at Stop — and a failure is told to the caller too (a box) and keeps the mark."""
    from ferrodac.core.recording import EXPORT_FAILED_COMMENT
    markers = FakeMarkers()
    exports, saved, commits = [], [], []
    rc = _controller(markers, FakeResolver({}), exports, saved, commits)
    rc.toggle()
    mid = rc.open_mid
    assert rc.export_again(mid) is False               # still recording: nothing
    rc.toggle()
    exports[0].on_fail("the hub could not be reached")
    told = []
    assert rc.export_again(mid, on_fail=told.append) is True
    again = exports[1]
    assert (again.dest, again.t0, again.t1) == (exports[0].dest, 1000.0, 1000.0)
    again.on_fail("still down")
    assert told == ["still down"] and markers.get(mid).comment == EXPORT_FAILED_COMMENT
    assert rc.export_again(mid) is True
    exports[2].on_ok({"sources": ["dev/ch"]})
    m = markers.get(mid)
    assert (m.run_dir, m.comment) == (exports[2].dest, "1 sources")
    assert saved == [(mid, exports[2].dest, 1)] and commits[-1].startswith("Recorded run_")
    assert rc.export_again("nope") is False


def test_no_export_without_a_resolver():
    markers = FakeMarkers()
    exports = []
    rc = RecordingController(
        markers=markers, resolver=None, store_writer=None,
        run_export=lambda *a, **k: exports.append(1), runs_dir=lambda: "/runs",
        export_sources=lambda: [], now=lambda: 1.0)
    rc.toggle()                                         # start
    rc.toggle()                                         # stop → finalize is a no-op
    assert exports == []


def test_close_open_marker_without_export():
    markers = FakeMarkers()
    exports = []
    rc = _controller(markers, FakeResolver({}), exports, [], [])
    rc.toggle()
    mid = rc.open_mid
    assert rc.close_open_marker() == mid
    assert markers.get(mid).t_end == 1000.0 and not rc.recording
    assert exports == []                               # shutdown path never exports


def test_last_data_time_from_coverage():
    resolver = FakeResolver({"dev/ch": [(500.0, 900.0), (950.0, 1200.0)]})
    rc = _controller(FakeMarkers(), resolver, [], [], [], now=1000.0)
    # latest sample in [t0, now=1000] = min(1200, 1000)=1000 from the 2nd interval
    assert rc.last_data_time(600.0) == 1000.0
    assert rc.last_data_time(2000.0) is None           # nothing in range


def test_recover_open_recordings():
    open_rec = SimpleNamespace(id="old", t=600.0, kind=RECORDING, t_end=None)
    markers = FakeMarkers([open_rec])
    resolver = FakeResolver({"dev/ch": [(600.0, 880.0)]})
    exports, saved, commits = [], [], []
    rc = _controller(markers, resolver, exports, saved, commits, now=1000.0)

    assert rc.recover_open() == 1
    assert markers.get("old").t_end == 880.0           # end = last stored sample
    assert len(exports) == 1 and exports[0].t0 == 600.0 and exports[0].t1 == 880.0


def test_recover_open_after_torn_append_uses_last_real_sample(tmp_path):
    """A crash mid-append leaves the live epoch's arrays longer than its committed
    n (zero-filled rows past it). Coverage must stop at the last COMMITTED sample:
    the zero rows once turned the epoch's interval into (t0, 0.0), so
    last_data_time found nothing and the crashed recording was finalised with
    t_end = its start (a zero-length recording)."""
    path = tmp_path / "store"
    st = ZarrStore(path)
    st.add_source("dev/ch")
    t = 600.0 + np.arange(200, dtype="f8")            # 600 .. 799
    st.append("dev/ch", t, np.ones(200), epoch="s600")
    tear_epoch(path, "dev/ch", "s600", 30)            # torn: +30 rows, n still 200
    resolver = Resolver([ZarrStore(path)])            # the restart after the crash

    open_rec = SimpleNamespace(id="old", t=600.0, kind=RECORDING, t_end=None)
    markers = FakeMarkers([open_rec])
    exports = []
    rc = _controller(markers, resolver, exports, [], [], now=1000.0)

    assert rc.recover_open() == 1
    assert markers.get("old").t_end == pytest.approx(t[-1])
    assert len(exports) == 1 and exports[0].t1 == pytest.approx(t[-1])
