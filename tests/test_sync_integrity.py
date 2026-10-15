"""Store-and-forward sync integrity (SY-1): offsets, hub validation, single flight.

A push carries its start offset and the hub's apply_chunk appends it only at the
epoch's committed n (OffsetMismatch otherwise), so two sync passes that overlap
(a reconnect starting a new runner while the old one still pushes) cannot append
the same tail twice. The hub also refuses what it must never store: a bad epoch
name, non-finite times or values, times that go backwards (inside a chunk or
below the epoch's last time), and a legacy offset-less push that replays a range
it already holds. A refused epoch is reported and skipped; a locally flagged
(nonmono) epoch is never uploaded at all (resolution A3).

The engine stops cooperatively between chunks, checks every ack, reports a hub
that holds more than the local store, and the runner runs at most one pass per
local store at a time.

Data that came FROM the hub is never uploaded back to it (SY-2): a pin's epoch
and a viewer's persisted remote readings carry the epoch attr origin='hub' (the
writer puts the latter in a '<session epoch>__hub' epoch), and the sync reads
syncable_epoch_lengths(), which leaves them (and legacy 'pin-' epochs) out.
"""

import logging
import threading

import numpy as np
import pytest

from ferrodac.core.reading import Reading
from ferrodac.core.trace import Trace
from ferrodac.store import ChunkRejected, OffsetMismatch, StoreWriter, ZarrStore
from ferrodac.store.sync import LocalTransport, SyncEngine, SyncError

KEY = "sim:gauge:A/p"
BASE = 1_700_000_000.0


def _scalar(t, v=None):
    t = np.asarray(t, dtype="f8")
    return {"dtype": "scalar", "t": t, "v": np.sin(t) if v is None else np.asarray(v, "f8")}


def _local_and_hub(tmp_path, rows=100):
    local, hub = ZarrStore(tmp_path / "local"), ZarrStore(tmp_path / "hub")
    local.add_source(KEY)
    t = BASE + np.arange(rows, dtype="f8")
    local.append(KEY, t, np.sin(t), epoch="s1")
    return local, hub


def _assert_mirrors(local, hub):
    lt, lv = local.read_raw(KEY, 0.0, 1e12)
    ht, hv = hub.read_raw(KEY, 0.0, 1e12)
    assert len(np.unique(ht)) == len(ht), "duplicate timestamps on the hub"
    assert np.all(np.diff(ht) > 0), "hub times are not monotonic"
    np.testing.assert_array_equal(ht, lt)
    np.testing.assert_array_equal(hv, lv)
    assert hub.epoch_lengths() == local.epoch_lengths()


class _Counting:
    """Forwards to an inner transport, counting pushes."""

    def __init__(self, inner):
        self.inner = inner
        self.pushes = 0

    def state(self):
        return self.inner.state()

    def push(self, *args, **kwargs):
        self.pushes += 1
        return self.inner.push(*args, **kwargs)


# -- the hub side: apply_chunk -------------------------------------------------
def test_apply_chunk_offset_mismatch_is_refused(tmp_path):
    hub = ZarrStore(tmp_path / "hub")
    chunk = _scalar(BASE + np.arange(100.0))
    assert hub.apply_chunk(KEY, "s1", chunk, expect_start=0) == 100
    with pytest.raises(OffsetMismatch) as ei:
        hub.apply_chunk(KEY, "s1", chunk, expect_start=0)     # a stale second sender
    assert ei.value.have == 100 and ei.value.start == 0
    assert str(ei.value) == "offset mismatch: chunk starts at 0, epoch holds 100"
    assert isinstance(ei.value, ChunkRejected)
    for st in (hub, ZarrStore(tmp_path / "hub")):             # live and reopened
        assert st.epoch_lengths() == {(KEY, "s1"): 100}
        ht, _ = st.read_raw(KEY, 0.0, 1e12)
        assert len(ht) == 100 and np.all(np.diff(ht) > 0)


def test_apply_chunk_rejects_backwards_and_nonfinite(tmp_path):
    """The server-hub-F3 scenario: chunks the hub used to append blindly."""
    hub = ZarrStore(tmp_path / "hub")
    t = 1000.0 + np.arange(10.0)
    assert hub.apply_chunk(KEY, "s1", _scalar(t), expect_start=0) == 10
    cov0 = hub.coverage(KEY)
    qx0, qy0 = hub.query(KEY, 0.0, 2000.0, max_points=100)
    later = 1100.0 + np.arange(4.0)
    bad = {
        "backwards": _scalar(10.0 + np.arange(10.0)),
        "backwards inside": _scalar(1100.0 + np.array([0.0, 2.0, 1.0, 3.0])),
        "nan t": _scalar(np.array([1100.0, 1101.0, np.nan, 1103.0]), np.ones(4)),
        "inf t": _scalar(np.array([1100.0, np.inf]), np.ones(2)),
        "nan v": _scalar(later, [1.0, np.nan, 1.0, 1.0]),
        "inf v": _scalar(later, [1.0, 1.0, -np.inf, 1.0]),
        "short v": _scalar(later, np.ones(3)),
    }
    for what, chunk in bad.items():
        for start in (10, None):
            with pytest.raises(ChunkRejected):
                hub.apply_chunk(KEY, "s1", chunk, expect_start=start)
            assert hub.epoch_lengths() == {(KEY, "s1"): 10}, (what, start)
    assert hub.coverage(KEY) == cov0
    qx, qy = hub.query(KEY, 0.0, 2000.0, max_points=100)
    np.testing.assert_array_equal(qx, qx0)
    np.testing.assert_array_equal(qy, qy0)
    ht, _ = hub.read_raw(KEY, 0.0, 1e12)
    np.testing.assert_array_equal(ht, t)
    # a NaN chunk into a NEW epoch creates nothing either
    with pytest.raises(ChunkRejected):
        hub.apply_chunk("new/src", "s1", bad["nan t"], expect_start=0)
    assert "new/src" not in hub.sources()


def test_apply_chunk_with_start_accepts_an_equal_boundary_stamp(tmp_path):
    """With an offset, the next chunk may start AT the epoch's last time (equal
    stamps are legal data); only an earlier time is refused."""
    hub = ZarrStore(tmp_path / "hub")
    t = BASE + np.arange(10.0)
    hub.apply_chunk(KEY, "s1", _scalar(t), expect_start=0)
    nxt = np.concatenate([[t[-1]], t[-1] + 1.0 + np.arange(4.0)])
    assert hub.apply_chunk(KEY, "s1", _scalar(nxt), expect_start=10) == 15


def test_legacy_push_without_start_rejects_replayed_range(tmp_path):
    hub = ZarrStore(tmp_path / "hub")
    t = BASE + np.arange(100.0)
    assert hub.apply_chunk(KEY, "s1", _scalar(t)) == 100      # empty epoch: accepted
    with pytest.raises(ChunkRejected):
        hub.apply_chunk(KEY, "s1", _scalar(t))                # a blind replay
    with pytest.raises(ChunkRejected):
        hub.apply_chunk(KEY, "s1", _scalar(t[50:]))           # a partial replay
    with pytest.raises(ChunkRejected):                        # no offset: strictly later
        hub.apply_chunk(KEY, "s1", _scalar(t[-1] + np.arange(5.0)))
    assert hub.epoch_lengths() == {(KEY, "s1"): 100}
    assert hub.apply_chunk(KEY, "s1", _scalar(BASE + 100.0 + np.arange(50.0))) == 150
    ht, _ = hub.read_raw(KEY, 0.0, 1e12)
    assert len(ht) == 150 and np.all(np.diff(ht) > 0)


def test_bad_epoch_name_rejected_without_creating_groups(tmp_path):
    hub = ZarrStore(tmp_path / "hub")
    hub.apply_chunk("other", "s1", _scalar(BASE + np.arange(3.0)), expect_start=0)
    sources0 = sorted(hub.sources())
    groups0 = sorted(hub.root.group_keys())
    chunk = _scalar(BASE + np.arange(5.0))
    for epoch in ("a/b", "..", "", "../x", "a..b", ".hidden", "zarr.json",
                  "x" * 129, "s1\n", "s 1"):
        for start in (0, None):
            with pytest.raises(ChunkRejected):
                hub.apply_chunk(KEY, epoch, chunk, expect_start=start)
    with pytest.raises(ChunkRejected):
        hub.apply_chunk("", "s1", chunk, expect_start=0)      # empty source key
    assert sorted(hub.sources()) == sources0
    assert sorted(hub.root.group_keys()) == groups0
    assert hub.epoch_lengths() == {("other", "s1"): 3}
    assert hub.apply_chunk(KEY, "s1__t0-x.y+z", chunk, expect_start=0) == 5   # legal


def test_apply_chunk_trace_shape_checks(tmp_path):
    hub = ZarrStore(tmp_path / "hub")
    x = np.arange(4.0)
    t = BASE + np.arange(3.0)
    good = {"dtype": "trace", "t": t, "x": x, "y": np.ones((3, 4))}
    assert hub.apply_chunk(KEY, "e__t0", good, expect_start=0) == 3
    t2 = BASE + 10.0 + np.arange(3.0)
    bad = [
        {"dtype": "trace", "t": t2, "x": x, "y": np.ones((2, 4))},           # k rows
        {"dtype": "trace", "t": t2, "x": x[:3], "y": np.ones((3, 4))},       # len(x)
        {"dtype": "trace", "t": t2, "x": x[:3], "y": np.ones((3, 3))},       # width
        {"dtype": "trace", "t": t2, "x": x, "y": np.ones(12)},               # not 2-D
        {"dtype": "trace", "t": BASE - 5.0 + np.arange(3.0), "x": x,         # backwards
         "y": np.ones((3, 4))},
    ]
    for chunk in bad:
        with pytest.raises(ChunkRejected):
            hub.apply_chunk(KEY, "e__t0", chunk, expect_start=3)
    assert hub.epoch_lengths() == {(KEY, "e__t0"): 3}
    # a scan with NaN bins is legal data (the writer keeps partial sweeps)
    nan_bins = {"dtype": "trace", "t": t2, "x": x,
                "y": np.where(np.eye(3, 4) > 0, np.nan, 1.0)}
    assert hub.apply_chunk(KEY, "e__t0", nan_bins, expect_start=3) == 6


# -- the agent side: SyncEngine ------------------------------------------------
class _ReentrantTransport:
    """A deterministic overlap, no threads: on engine A's FIRST push, a complete
    second engine B (a new runner after a reconnect) syncs everything; only then
    is A's (now stale) push forwarded."""

    def __init__(self, local, hub):
        self.local, self.hub = local, hub
        self.inner = LocalTransport(hub)
        self.pushes = 0
        self.b_sent = None
        self.errors: list = []

    def state(self):
        return self.inner.state()

    def push(self, *args, **kwargs):
        self.pushes += 1
        if self.pushes == 1:
            self.b_sent = SyncEngine(self.local, LocalTransport(self.hub),
                                     chunk=7).sync_once()
        try:
            return self.inner.push(*args, **kwargs)
        except Exception as e:                        # noqa: BLE001 — recorded
            self.errors.append(e)
            raise


def test_overlapping_engines_cannot_duplicate(tmp_path):
    local, hub = _local_and_hub(tmp_path, rows=100)
    tx = _ReentrantTransport(local, hub)
    a = SyncEngine(local, tx, chunk=20)
    sent = a.sync_once()
    assert tx.b_sent == 100
    _assert_mirrors(local, hub)                       # B's copy, once — no A duplicate
    assert [type(e) for e in tx.errors] == [OffsetMismatch]
    assert tx.errors[0].have == 100 and tx.errors[0].start == 0
    assert sent == 0 and tx.pushes == 1               # A broke off the epoch
    assert (KEY, "s1") in a.last_report["conflicts"]
    assert a.sync_once() == 0 and not a.last_report["conflicts"]   # next pass: caught up
    _assert_mirrors(local, hub)


def test_ack_mismatch_raises_sync_error(tmp_path):
    local, _hub = _local_and_hub(tmp_path, rows=50)

    class _ZeroAck:                                   # an old store-less hub: n=0 always
        pushes = 0

        def state(self):
            return {}

        def push(self, source, epoch, chunk, start=None):
            self.pushes += 1
            return 0

    tx = _ZeroAck()
    with pytest.raises(SyncError):
        SyncEngine(local, tx, chunk=20).sync_once()
    assert tx.pushes == 1                             # stopped at the first bad ack


def test_should_stop_between_chunks(tmp_path):
    local, hub = _local_and_hub(tmp_path, rows=100)
    tx = _Counting(LocalTransport(hub))
    eng = SyncEngine(local, tx, chunk=20)
    sent = eng.sync_once(should_stop=lambda: tx.pushes >= 1)
    assert tx.pushes == 1 and sent == 20
    assert hub.epoch_lengths() == {(KEY, "s1"): 20}
    assert eng.last_report["stopped"] is True
    assert eng.sync_once() == 80                      # a later full pass resumes
    _assert_mirrors(local, hub)


def test_should_stop_before_the_first_epoch(tmp_path):
    local, hub = _local_and_hub(tmp_path, rows=100)
    tx = _Counting(LocalTransport(hub))
    assert SyncEngine(local, tx, chunk=20).sync_once(should_stop=lambda: True) == 0
    assert tx.pushes == 0 and hub.epoch_lengths() == {}


def test_hub_ahead_is_reported_not_silent(tmp_path, caplog):
    local, _hub = _local_and_hub(tmp_path, rows=100)

    class _Ahead:
        def state(self):
            return {(KEY, "s1"): 250}

        def push(self, *a, **k):
            raise AssertionError("nothing may be pushed when the hub is ahead")

    eng = SyncEngine(local, _Ahead())
    with caplog.at_level(logging.WARNING, logger="ferrodac.store.sync"):
        assert eng.sync_once() == 0
        assert eng.sync_once() == 0
    assert eng.last_report["hub_ahead"] == {(KEY, "s1"): (250, 100)}
    assert sum("ahead" in r.getMessage() for r in caplog.records) == 1   # logged once


def test_rejected_epoch_is_skipped_and_later_epochs_sync(tmp_path):
    """The hub refuses one epoch (here: it already holds a later time, so the
    local data goes backwards against it); the engine records it, stops pushing
    it for the engine's life, and still syncs every other epoch."""
    local, hub = _local_and_hub(tmp_path, rows=100)
    local.append(KEY, BASE + 1000.0 + np.arange(50.0), np.ones(50), epoch="s2")
    hub.apply_chunk(KEY, "s1", _scalar([BASE + 5000.0]), expect_start=0)   # hub n=1
    tx = _Counting(LocalTransport(hub))
    eng = SyncEngine(local, tx, chunk=20)
    assert eng.sync_once() == 50
    assert (KEY, "s1") in eng.last_report["rejected"]
    assert hub.epoch_lengths() == {(KEY, "s1"): 1, (KEY, "s2"): 50}
    pushes = tx.pushes
    assert eng.sync_once() == 0 and tx.pushes == pushes   # not retried …
    assert (KEY, "s1") in eng.last_report["rejected"]     # … but still reported


def test_sync_excludes_flagged_epoch_with_warning(tmp_path):
    """Resolution A3: a locally flagged (nonmono) epoch is never uploaded; it
    is reported on every pass, and the other epochs sync."""
    local, hub = _local_and_hub(tmp_path, rows=100)
    local.append(KEY, BASE + 50.0 + np.arange(10.0), np.ones(10), epoch="s1")   # step back
    local.append(KEY, BASE + 1000.0 + np.arange(50.0), np.ones(50), epoch="s2")
    assert local.epoch_nonmono(KEY, "s1") and not local.epoch_nonmono(KEY, "s2")
    tx = _Counting(LocalTransport(hub))
    eng = SyncEngine(local, tx)
    assert eng.sync_once() == 50
    assert hub.epoch_lengths() == {(KEY, "s2"): 50}
    assert (KEY, "s1") in eng.last_report["excluded"]
    assert eng.sync_once() == 0
    assert (KEY, "s1") in eng.last_report["excluded"]


# -- the runner: one pass per local store at a time ------------------------------
def test_runner_pass_is_single_flight_per_store(tmp_path):
    from ferrodac.net.sync import SyncRunner

    store = ZarrStore(tmp_path / "local")
    release, entered = threading.Event(), threading.Event()
    gauge = {"active": 0, "peak": 0}
    glock = threading.Lock()

    class _BlockingEngine:
        last_report: dict = {}

        def sync_once(self, should_stop=None):
            with glock:
                gauge["active"] += 1
                gauge["peak"] = max(gauge["peak"], gauge["active"])
            entered.set()
            try:
                release.wait(10.0)
            finally:
                with glock:
                    gauge["active"] -= 1
            return 0

    seen = {1: [], 2: []}
    r1 = SyncRunner(store, "127.0.0.1:1", on_status=lambda s, d: seen[1].append((s, d)))
    r2 = SyncRunner(store, "127.0.0.1:1", on_status=lambda s, d: seen[2].append((s, d)))
    r1._engine, r2._engine = _BlockingEngine(), _BlockingEngine()
    t1 = threading.Thread(target=r1._pass, daemon=True)
    t1.start()
    try:
        assert entered.wait(5.0)
        t2 = threading.Thread(target=r2._pass, daemon=True)
        t2.start()
        t2.join(5.0)
        assert not t2.is_alive(), "the second pass ran alongside the first"
        state, detail = seen[2][-1]
        assert state == "syncing"
        assert detail.startswith("waiting for the previous sync pass")
    finally:
        release.set()
        t1.join(5.0)
    assert gauge["peak"] == 1
    assert seen[1][-1] == ("idle", "up to date")
    r2._pass()                                        # the lock is free again
    assert seen[2][-1] == ("idle", "up to date")
    assert gauge["peak"] == 1


def test_runner_maps_the_report_to_status(tmp_path):
    from ferrodac.net.sync import SyncRunner

    class _Engine:
        def __init__(self, report, n=0):
            self.last_report, self.n = report, n

        def sync_once(self, should_stop=None):
            return self.n

    seen = []
    r = SyncRunner(ZarrStore(tmp_path / "local"), "127.0.0.1:1",
                   on_status=lambda s, d: seen.append((s, d)))
    woke = []
    r._worker.wake = lambda: woke.append(1)

    r._engine = _Engine({"rejected": {(KEY, "s1"): "timestamps go backwards"}})
    r._pass()
    assert seen[-1][0] == "warn" and "1 epoch" in seen[-1][1]

    r._engine = _Engine({"excluded": {(KEY, "s1"): "flagged nonmono"}})
    r._pass()
    assert seen[-1][0] == "warn"

    r._engine = _Engine({"conflicts": {(KEY, "s1"): "offset mismatch"}})
    r._pass()
    assert seen[-1] == ("syncing", "resolving overlap…") and woke == [1]
    r._pass()                                         # a conflict that persists
    assert seen[-1] == ("syncing", "resolving overlap…") and woke == [1]   # no hot loop

    r._engine = _Engine({"hub_ahead": {(KEY, "s1"): (250, 100)}}, n=7)
    r._pass()
    assert seen[-1][0] == "idle" and seen[-1][1].startswith("synced 7 samples")
    assert "hub ahead" in seen[-1][1]


def test_offset_refusal_heals_a_lagging_sync_state(monkeypatch, tmp_path):
    """A hub commit that reaches disk and THEN raises (a failing fsync) leaves
    epoch_lengths() (what GetSyncState serves) one push behind the committed n
    the offset check uses. The refusal must report the committed n there too,
    else every later pass would re-read the stale n and be refused forever."""
    import zarr

    local, hub = _local_and_hub(tmp_path, rows=100)
    real = zarr.Group.update_attributes
    raised = []

    def update_attributes(g, new_attributes):
        out = real(g, new_attributes)                 # persisted ...
        if new_attributes.get("n") == 40 and not raised:
            raised.append(1)
            raise OSError(5, "I/O error")             # ... then raised
        return out

    monkeypatch.setattr(zarr.Group, "update_attributes", update_attributes)
    eng = SyncEngine(local, LocalTransport(hub), chunk=20)
    with pytest.raises(OSError):
        eng.sync_once()
    assert raised == [1] and hub.epoch_lengths() == {(KEY, "s1"): 20}   # lags n=40
    assert eng.sync_once() == 0                       # start=20 is refused …
    assert (KEY, "s1") in eng.last_report["conflicts"]
    assert hub.epoch_lengths() == {(KEY, "s1"): 40}   # … and the state healed
    assert eng.sync_once() == 60
    _assert_mirrors(local, hub)


# -- a hub without a durable store (SY-5) --------------------------------------
def test_runner_reports_storeless_hub(tmp_path, caplog):
    from ferrodac.net.sync import HubStoreUnavailable, SyncRunner

    class _Storeless:                                 # GetSyncState aborted FAILED_PRECONDITION
        last_report: dict = {}
        calls = 0

        def sync_once(self, should_stop=None):
            self.calls += 1
            raise HubStoreUnavailable("hub has no durable store (HUB_STORE_DIR unset "
                                      "or failed to open) — sync refused")

    seen = []
    r = SyncRunner(ZarrStore(tmp_path / "local"), "127.0.0.1:1",
                   on_status=lambda s, d: seen.append((s, d)))
    r._engine = eng = _Storeless()
    with caplog.at_level(logging.INFO, logger="ferrodac.sync"):
        for _ in range(3):
            r._pass()
    assert eng.calls == 3
    assert seen[-1] == ("error", "hub has no durable store — not syncing")
    assert [d for s, d in seen if s == "error"] == \
        ["hub has no durable store — not syncing"] * 3
    assert not [s for s, _ in seen if s == "idle"]
    logged = [rec for rec in caplog.records if "durable store" in rec.getMessage()]
    assert len(logged) == 1                           # once, not every 5 s


def test_video_runner_reports_storeless_hub(tmp_path, caplog):
    """A hub without a video store refuses GetVideoState / PushSegment with
    FAILED_PRECONDITION: the video runner reports a clean one-line detail on
    every pass (it shares hubclient.sync_status with SyncRunner) and logs it
    once per outage, again only after a successful pass ended the outage."""
    grpc = pytest.importorskip("grpc")
    from ferrodac.core.videostore import VideoStore
    from ferrodac.net.videosync import VideoSyncRunner

    class _Refused(grpc.RpcError):                    # what the sync stub raises
        def code(self):
            return grpc.StatusCode.FAILED_PRECONDITION

        def details(self):
            return ("hub has no video store (HUB_VIDEO_DIR / HUB_STORE_DIR unset "
                    "or failed to open) — sync refused")

        def __str__(self):
            return ("<_InactiveRpcError of RPC that terminated with:\n"
                    "\tstatus = StatusCode.FAILED_PRECONDITION\n"
                    f"\tdetails = \"{self.details()}\"\n>")

    class _Engine:
        calls = 0
        storeless = True

        def sync_once(self):
            self.calls += 1
            if self.storeless:
                raise _Refused()
            return 0

    seen = []
    r = VideoSyncRunner(VideoStore(str(tmp_path / "video")), "127.0.0.1:1",
                        on_status=lambda s, d: seen.append((s, d)))
    r._engine = eng = _Engine()
    clean = "hub has no video store — not syncing video"
    with caplog.at_level(logging.INFO, logger="ferrodac.videosync"):
        for _ in range(3):
            r._pass()
        assert eng.calls == 3
        assert seen == [("error", clean)] * 3
        warned = [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
        assert len(warned) == 1                       # once, not every 10 s
        assert "\n" not in warned[0].getMessage()     # concise, not the RpcError repr

        eng.storeless = False                         # the hub got a store …
        r._pass()
        assert seen[-1] == ("idle", "video up to date")
        eng.storeless = True                          # … and lost it again
        r._pass()
        r._pass()
    assert seen[-1] == ("error", clean)
    warned = [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert len(warned) == 2                           # a new outage logs once more


def test_grpc_transport_maps_failed_precondition():
    grpc = pytest.importorskip("grpc")
    pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
    from ferrodac.net.sync import GrpcSyncTransport, HubStoreUnavailable

    class _Refused(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.FAILED_PRECONDITION

        def details(self):
            return "hub has no durable store — sync refused"

    class _Stub:
        def GetSyncState(self, *a, **k):              # noqa: N802
            raise _Refused()

        def PushChunk(self, *a, **k):                 # noqa: N802
            raise _Refused()

    channel = grpc.insecure_channel("127.0.0.1:1")    # lazy: never connects
    try:
        tx = GrpcSyncTransport(channel)
        tx.stub = _Stub()
        with pytest.raises(HubStoreUnavailable):
            tx.state()
        with pytest.raises(HubStoreUnavailable):
            tx.push(KEY, "s1", _scalar(BASE + np.arange(3.0)), start=0)
    finally:
        channel.close()
# -- hub-sourced data is never re-uploaded (SY-2) ---------------------------------
class _HubTier:
    """The read tier a prefetcher pins from, served by a hub ZarrStore."""

    def __init__(self, hub):
        self.hub = hub

    def coverage(self, s):
        return self.hub.coverage(s)

    def read_raw_strict(self, s, a, b):
        return self.hub.read_raw(s, a, b)

    def source_dtype(self, s):
        return "scalar"


def _epoch_attrs(store, key, epoch) -> dict:
    return store.root[ZarrStore._gname(key)][epoch].attrs.asdict()


def test_pin_epoch_is_hub_origin_and_never_synced(tmp_path):
    """A pin copies hub data into the local store; the sync used to upload it
    back under the pin's epoch name, so the hub held every pinned row twice."""
    import types

    from ferrodac.store.prefetcher import PlaybackPrefetcher

    hub = ZarrStore(tmp_path / "hub")
    hub.add_source("dev/x")
    t = BASE + np.arange(1000) * 0.1
    hub.append("dev/x", t, np.ones(1000), epoch="s9")
    local = ZarrStore(tmp_path / "local")
    pf = PlaybackPrefetcher(resolver=None, hub=_HubTier(hub), cache=None,
                            tc=types.SimpleNamespace(), sources_fn=lambda: ["dev/x"],
                            store=local)
    assert pf.pin_sync(t[0] - 1, t[-1] + 1) == 1
    SyncEngine(local, LocalTransport(hub)).sync_once()
    assert hub.epoch_lengths() == {("dev/x", "s9"): 1000}
    ht, _ = hub.read_raw("dev/x", t[0] - 1, t[-1] + 1)
    assert len(ht) == 1000 and len(np.unique(ht)) == 1000
    for st in (local, ZarrStore(tmp_path / "local")):        # live and reopened
        (pin,) = [ep for (k, ep) in st.epoch_lengths() if k == "dev/x"]
        assert st.epoch_lengths()[("dev/x", pin)] == 1000    # still listed locally
        assert _epoch_attrs(st, "dev/x", pin)["origin"] == "hub"
        assert st.syncable_epoch_lengths() == {}
    lt, _ = local.read_raw("dev/x", t[0] - 1, t[-1] + 1)
    assert len(lt) == 1000                                   # the local copy stays


def test_legacy_pin_named_epoch_excluded(tmp_path):
    """A pin epoch written before the origin attr existed is recognised by its
    'pin-' name and left out of the sync too."""
    local = ZarrStore(tmp_path / "local")
    local.add_source(KEY)
    t = BASE + np.arange(10.0)
    local.append(KEY, t, np.sin(t), epoch="pin-123-1")
    local.append(KEY, t + 100, np.sin(t), epoch="s1")
    assert "origin" not in _epoch_attrs(local, KEY, "pin-123-1")
    for st in (local, ZarrStore(tmp_path / "local")):        # live and reopened
        assert set(st.epoch_lengths()) == {(KEY, "pin-123-1"), (KEY, "s1")}
        assert st.syncable_epoch_lengths() == {(KEY, "s1"): 10}
    hub = ZarrStore(tmp_path / "hub")
    assert SyncEngine(local, LocalTransport(hub)).sync_once() == 10
    assert hub.epoch_lengths() == {(KEY, "s1"): 10}


def test_writer_routes_hub_readings_to_hub_epoch(tmp_path):
    """A viewer persists the remote readings it receives (local scroll-back) in
    a '<session epoch>__hub' epoch stamped origin='hub', apart from its own."""
    store = ZarrStore(tmp_path / "local")
    w = StoreWriter(store)
    s = w._epoch
    w.feed([Reading("loc", "a", BASE, 1.0),
            Reading("rem", "b", BASE, 2.0, origin="hub")])
    assert w.flush_all() == []
    assert set(store.epoch_lengths()) == {("loc/a", s), ("rem/b", s + "__hub")}
    assert store.syncable_epoch_lengths() == {("loc/a", s): 1}
    assert _epoch_attrs(store, "rem/b", s + "__hub")["origin"] == "hub"
    assert "origin" not in _epoch_attrs(store, "loc/a", s)
    t, v = store.read_raw("rem/b", 0.0, 1e12)
    assert list(t) == [BASE] and list(v) == [2.0]            # kept locally


def test_writer_routes_hub_scans_to_hub_trace_epoch(tmp_path):
    store = ZarrStore(tmp_path / "local")
    w = StoreWriter(store)
    s = w._epoch
    x = np.arange(4.0)
    w.feed([Reading("loc", "spec", BASE, Trace(x=x, y=x + 1)),
            Reading("rem", "spec", BASE, Trace(x=x, y=x + 2), origin="hub")])
    assert w.flush_all() == []
    assert set(store.epoch_lengths()) == {("loc/spec", s + "__t0"),
                                          ("rem/spec", s + "__hub__t0")}
    assert store.syncable_epoch_lengths() == {("loc/spec", s + "__t0"): 1}
    assert _epoch_attrs(store, "rem/spec", s + "__hub__t0")["origin"] == "hub"


def test_writer_hub_echo_of_a_local_key_rolls_nothing(tmp_path):
    """The two origins of one key are separate streams: a late hub echo of a
    local device (before the viewer learns the device is local) neither rolls
    the local epoch on its older stamp nor lands in it."""
    store = ZarrStore(tmp_path / "local")
    w = StoreWriter(store)
    s = w._epoch
    w.feed([Reading("d", "a", BASE, 1.0), Reading("d", "a", BASE + 1, 2.0)])
    w.feed([Reading("d", "a", BASE + 0.5, 1.5, origin="hub")])   # older stamp
    w.feed([Reading("d", "a", BASE + 2, 3.0)])
    assert w.flush_all() == []
    assert w.clock_steps == 0 and w.ooo_dropped == 0
    assert store.epoch_lengths() == {("d/a", s): 3, ("d/a", s + "__hub"): 1}
    assert store.syncable_epoch_lengths() == {("d/a", s): 3}


def test_viewer_dup_scenario_no_duplicates(tmp_path):
    """arch-F1: the agent records its device locally and syncs it; a viewer
    persists the same readings, received from the hub, and (when it also runs
    as an agent) syncs too. The hub must hold each sample once."""
    t = BASE + np.arange(1000) * 0.1
    agent, viewer = ZarrStore(tmp_path / "agent"), ZarrStore(tmp_path / "viewer")
    wa, wv = StoreWriter(agent), StoreWriter(viewer)
    wa._epoch, wv._epoch = "s100", "s200"                     # two launches
    wa.feed([Reading("dev", "x", ti, float(i)) for i, ti in enumerate(t)])
    wv.feed([Reading("dev", "x", ti, float(i), origin="hub") for i, ti in enumerate(t)])
    assert wa.flush_all() == [] and wv.flush_all() == []
    hub = ZarrStore(tmp_path / "hub")
    SyncEngine(agent, LocalTransport(hub)).sync_once()
    SyncEngine(viewer, LocalTransport(hub)).sync_once()
    assert hub.epoch_lengths() == {("dev/x", "s100"): 1000}
    ht, _ = hub.read_raw("dev/x", 0.0, 1e12)
    assert len(ht) == 1000 and len(np.unique(ht)) == 1000
    assert len(viewer.read_raw("dev/x", 0.0, 1e12)[0]) == 1000   # local copy kept


def test_reading_from_proto_marks_hub_origin():
    pb = pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
    from ferrodac.net import convert

    r = convert.reading_from_proto(pb.Reading(device_uuid="u", source_id="p",
                                              t=1.0, scalar=2.0))
    assert r.origin == "hub" and r.key == "u/p" and r.value == 2.0
    assert Reading("u", "p", 1.0, 2.0).origin == ""          # local by default
# -- the hub counts a read before it builds it (SY-4) ----------------------------
def _stamps(rng, n, chunk):
    """n non-decreasing stamps with equal-stamp runs: random repeats, a run
    straddling every chunk start, and one run longer than a whole chunk."""
    step = rng.choice([0.0, 0.5, 1.0, 2.0], size=n, p=[0.3, 0.2, 0.4, 0.1])
    for b in range(chunk, n, chunk):                  # runs across every chunk start
        step[max(1, b - 3):b + 3] = 0.0
    step[2 * chunk - 10:3 * chunk + 10] = 0.0         # a run over a whole chunk
    step[0] = 0.0
    return BASE + np.cumsum(step)


def _windows(rng, stamps, k):
    """k windows [a, b]: endpoints that hit stamps exactly (many of them chunk
    starts inside equal runs) or fall between them, plus the whole range, two
    single-stamp windows and one past the end."""
    pool = np.concatenate(stamps)
    lo, hi = float(pool.min()), float(pool.max())
    out = [(lo - 1.0, hi + 1.0), (lo, lo), (hi, hi), (hi + 5.0, hi + 9.0)]
    while len(out) < k:
        ends = []
        for _ in range(2):
            if rng.random() < 0.6:
                ends.append(float(rng.choice(pool)))
            else:
                ends.append(float(rng.uniform(lo - 2.0, hi + 2.0)))
        out.append((min(ends), max(ends)))
    return out


def test_count_raw_matches_read_raw(monkeypatch, tmp_path):
    """count_raw (what ReadRaw checks against its cap) equals len(read_raw) and the
    numpy truth for 200 seeded windows over 3 epochs: one indexed, one whose chunk
    index was removed (a legacy epoch: full read), one flagged nonmono (masked).
    Equal stamps straddle every chunk start, and one run covers a whole chunk:
    a window starting on such a stamp must still count (and read) the equal rows
    at the end of the previous chunk. Likewise count_raw_trace for scans x bins.
    The chunk constants are shrunk (256 / 64) so the head/tail-chunk count runs."""
    from faults import zarr_epoch
    from ferrodac.store import zarrstore
    monkeypatch.setattr(zarrstore, "_CHUNK", 256)
    monkeypatch.setattr(zarrstore, "_TCHUNK", 64)
    rng = np.random.default_rng(20261015)
    path = tmp_path / "s"
    st = ZarrStore(path)
    st.add_source(KEY)
    t1 = _stamps(rng, 256 * 7 + 77, 256)
    t2 = _stamps(rng, 256 * 5 + 3, 256) + 400.0        # overlaps e1 in time
    t3 = BASE + 100.0 + rng.uniform(0.0, 600.0, 900)   # goes backwards: flagged
    for ep, t in (("e1", t1), ("e2", t2), ("e3", t3)):
        st.append(KEY, t, np.arange(len(t), dtype="f8"), epoch=ep)
    st.add_source("rga/spec", dtype="trace")
    s1 = _stamps(rng, 64 * 6 + 9, 64)
    s2 = _stamps(rng, 64 * 4 + 1, 64) + 150.0
    st.append_traces("rga/spec", s1, np.arange(8.0), np.ones((len(s1), 8)), epoch="t1")
    st.append_traces("rga/spec", s2, np.arange(5.0), np.ones((len(s2), 5)), epoch="t2")
    assert zarr_epoch(path, KEY, "e3").attrs.get("nonmono") is True
    del zarr_epoch(path, KEY, "e2").attrs["cidx"]                # a legacy epoch
    del zarr_epoch(path, "rga/spec", "t2").attrs["cidx"]
    st = ZarrStore(path)                                          # new process

    every = np.concatenate([t1, t2, t3])
    for a, b in _windows(rng, [t1, t2, t3], 200):
        rt, _rv = st.read_raw(KEY, a, b)
        truth = int(np.count_nonzero((every >= a) & (every <= b)))
        assert len(rt) == truth, (a, b)
        assert st.count_raw(KEY, a, b) == truth, (a, b)
    for a, b in _windows(rng, [s1, s2], 200):
        blocks = st.read_raw_trace("rga/spec", a, b)
        truth = (8 * int(np.count_nonzero((s1 >= a) & (s1 <= b)))
                 + 5 * int(np.count_nonzero((s2 >= a) & (s2 <= b))))
        assert sum(len(bt) * by.shape[1] for bt, by, _bx in blocks) == truth, (a, b)
        assert st.count_raw_trace("rga/spec", a, b) == truth, (a, b)
    assert st.count_raw("nope", 0.0, 1e12) == 0
    assert st.count_raw_trace("nope", 0.0, 1e12) == 0
