"""ZarrStore.coverage() is memoised per source and invalidated on write.

Regression for a play-tick GUI freeze: coverage() re-splits the whole DIRTY tail
array every call, and the resolver's partition path calls it per tier per source on
the GUI thread (chart advance / redraw) while the prefetch worker hammers it too.
Without the memo, both block on the store lock + zarr sync for tens of ms per call
on a large live epoch. The memo must stay CORRECT — a stale coverage would under-
report the store and drop on-disk samples from reads/exports."""

import os
import tempfile

import numpy as np
import zarr

from ferrodac.store import ZarrStore, intervals, zarrstore

BASE = 1_000_000.0


def _store():
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s.zarr"))
    st.add_source("dev/a")
    return st


def test_coverage_is_memoised_and_invalidated_on_append():
    st = _store()
    t = BASE + np.arange(1000) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e")          # dirty epoch
    cov1 = st.coverage("dev/a")
    assert cov1 and cov1[0][0] == BASE
    assert st._cov_cache["dev/a"]["out"] is cov1         # cached (same object) on 2nd read
    assert st.coverage("dev/a") is cov1

    # an append must invalidate ITS epoch → coverage grows to include the new tail
    t2 = t[-1] + np.arange(1, 501) * 0.1
    st.append("dev/a", t2, np.zeros(500), epoch="e")
    assert "e" in st._cov_cache["dev/a"]["stale"]        # only that epoch marked stale
    cov2 = st.coverage("dev/a")
    assert cov2 is not cov1
    assert cov2[-1][1] >= float(t2[-1]) - 1e-6           # the new data is reported

    # an append to epoch B must NOT force a re-split of untouched epoch A
    st.append("dev/a", t2 + 10_000.0, np.zeros(500), epoch="e2")
    per_before = st._cov_cache["dev/a"]["per"]["e"]
    st.coverage("dev/a")
    assert st._cov_cache["dev/a"]["per"]["e"] is per_before   # epoch 'e' reused, not recomputed


def test_coverage_memo_matches_uncached_including_gaps():
    """The fast path must return exactly what the slow path computes — including a
    real recording gap that _split_intervals breaks into two intervals."""
    st = _store()
    a = BASE + np.arange(400) * 0.1                       # [BASE, BASE+40)
    b = BASE + 200.0 + np.arange(400) * 0.1               # a 160 s gap, then more
    t = np.concatenate([a, b])
    st.append("dev/a", t, np.sin(t), epoch="e")
    cold = ZarrStore(st.root.store.root)                  # a fresh store object = no memo
    assert st.coverage("dev/a") == cold.coverage("dev/a")
    assert len(st.coverage("dev/a")) == 2                # the gap is preserved, not memo'd away


def test_coverage_memo_survives_finalize():
    st = _store()
    t = BASE + np.arange(2000) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e")
    before = list(st.coverage("dev/a"))
    st.finalize_rollups("dev/a", "e")                    # dirty→clean: must invalidate + agree
    assert st.coverage("dev/a") == before


def test_epoch_lengths_cached_and_correct():
    """epoch_lengths() used to sweep every source × epoch group under the store lock
    (the sync thread calls it every 5 s — the metronomic store-writer backlog). It is
    now maintained in-memory on append; it must still match a cold full sweep."""
    st = _store()
    t = BASE + np.arange(100) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e1")
    st.append("dev/a", t + 100, np.sin(t), epoch="e2")
    st.add_source("dev/b", dtype="trace")
    st.append_trace("dev/b", BASE, np.arange(8.0), np.zeros(8), epoch="tr0")
    st.append_trace("dev/b", BASE + 1, np.arange(8.0), np.ones(8), epoch="tr0")

    live = st.epoch_lengths()
    assert live[("dev/a", "e1")] == 100
    assert live[("dev/a", "e2")] == 100
    assert live[("dev/b", "tr0")] == 2

    st.append("dev/a", t + 200, np.sin(t), epoch="e2")   # cache must track growth
    assert st.epoch_lengths()[("dev/a", "e2")] == 200

    cold = ZarrStore(st.root.store.root)                 # fresh object = full sweep
    assert cold.epoch_lengths() == st.epoch_lengths()


def test_append_after_finalize_preserves_rollup_attrs():
    """Attribute writes go through per-epoch cached handles; update_attributes
    rewrites the WHOLE doc from the handle's in-memory attrs, so an append through a
    stale handle silently dropped the rollup's levels/rolled_n/intervals (found by
    the store selftest: the dirty-tail top-up lost its watermark)."""
    st = _store()
    t = BASE + np.arange(60_000) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e")
    st.finalize_rollups("dev/a", "e")
    t2 = t[-1] + 0.1 + np.arange(100) * 0.1
    st.append("dev/a", t2, np.zeros(100), epoch="e")     # append AFTER the rollup
    g = st.root["dev%2Fa"]["e"]
    assert g.attrs.get("levels", 0) >= 1                 # rollup attrs survived
    assert g.attrs.get("rolled_n") == 60_000
    assert g.attrs.get("dirty") is True                  # the tail is honestly dirty
    assert g.attrs.get("n") == 60_100


def test_windowed_read_uses_chunk_index_and_matches_full_read(monkeypatch):
    """read_raw/read_raw_trace/query bisect the per-chunk time index ('cidx') to the
    chunks a window touches instead of decompressing the whole t array (O(epoch) per
    read; the play tick reads a small window every 50 ms). The windowed result must
    be IDENTICAL to a full-array searchsorted, across chunk boundaries.

    The chunk constants are shrunk for this test (256 scalar samples, 64 trace
    scans; production keeps 16384 / 4096): the structure under test — one cidx
    entry per chunk, windows inside and across chunk boundaries — is the same at
    any chunk size, and filling 2 production trace chunks took 8,292 single-scan
    appends (30-45 s)."""
    monkeypatch.setattr(zarrstore, "_CHUNK", 256)
    monkeypatch.setattr(zarrstore, "_TCHUNK", 64)
    st = _store()
    # 3.5 chunks of scalars at 1 Hz
    n = 256 * 3 + 125
    t = BASE + np.arange(n, dtype="f8")
    for i in range(0, n, 100):                       # batch appends crossing boundaries
        st.append("dev/a", t[i:i + 100], np.sin(t[i:i + 100]), epoch="e")
    g = st.root["dev%2Fa"]["e"]
    assert g["t"].chunks == (256,)                   # the shrunk chunk took effect
    cidx = g.attrs.get("cidx")
    assert cidx is not None and len(cidx) == 4       # one entry per chunk
    assert cidx[0] == t[0] and cidx[1] == t[256]

    # windows: inside one chunk, spanning a boundary, spanning everything
    for (a, b) in [(BASE + 100, BASE + 200),
                   (BASE + 250, BASE + 260),
                   (BASE - 10, BASE + n + 10)]:
        rt, rv = st.read_raw("dev/a", a, b)
        j0 = int(np.searchsorted(t, a, side="left"))
        j1 = int(np.searchsorted(t, b, side="right"))
        assert np.array_equal(rt, t[j0:j1]), (a, b)
        assert np.array_equal(rv, np.sin(t[j0:j1])), (a, b)

    # trace path: 2 chunks of scans + 10 (a third t-chunk)
    st.add_source("dev/tr", dtype="trace")
    x = np.arange(8.0)
    for i in range(64 * 2 + 10):
        st.append_trace("dev/tr", BASE + i, x, np.full(8, float(i)), epoch="tr")
    tg = st.root["dev%2Ftr"]["tr"]
    assert tg["t"].chunks == (64,)
    tcidx = tg.attrs.get("cidx")
    assert tcidx == [BASE, BASE + 64, BASE + 128]    # one entry per trace t-chunk
    blocks = st.read_raw_trace("dev/tr", BASE + 60, BASE + 70)
    assert len(blocks) == 1
    bt, by, bx = blocks[0]
    assert list(bt) == [BASE + i for i in range(60, 71)]
    assert by[0][0] == 60.0 and by[-1][0] == 70.0


# -- incremental coverage of a dirty epoch: re-split only the new tail (SI-9) ----
def _record_t_reads(monkeypatch) -> list:
    """Record the length of every selection read from an epoch's 't' array (the
    writer's cached handle and fresh read handles alike) into the returned list."""
    seen: list = []
    orig = zarr.Array.__getitem__

    def rec(self, sel):
        out = orig(self, sel)
        if str(self.path).rsplit("/", 1)[-1] == "t":
            seen.append(int(np.shape(out)[0]) if np.ndim(out) else 1)
        return out

    monkeypatch.setattr(zarr.Array, "__getitem__", rec)
    return seen


def _cold(st, key="dev/a"):
    """coverage() from a fresh store object: no memo, no tail state, the full split."""
    return ZarrStore(st.root.store.root).coverage(key)


def test_incremental_coverage_equals_full_split_fast_source(monkeypatch):
    """A 10 Hz source with random 40-120 s outages (at an append seam and inside a
    batch), 200 appends of 1-50 samples: after EVERY append the warm, incremental
    coverage equals the full split of everything appended, and every 10th append
    (and the last) a cold ZarrStore's coverage too (a cold open costs ~30 ms, the
    in-memory split is the same answer). A finalize midway (clean, then dirty
    again) must not break the tail state either."""
    rng = np.random.default_rng(9)
    st = _store()
    seen = _record_t_reads(monkeypatch)
    t_last = None
    n = tail_steps = 0
    ts: list = []
    for i in range(200):
        k = 20 if i == 0 else int(rng.integers(1, 51))
        dt = np.full(k, 0.1)
        if i and rng.random() < 0.1:                     # an outage at the seam
            dt[0] = rng.uniform(40.0, 120.0)
        if k > 2 and rng.random() < 0.05:                # an outage inside the batch
            dt[int(rng.integers(1, k))] = rng.uniform(40.0, 120.0)
        start = BASE if t_last is None else t_last
        t = start + np.cumsum(dt) - (dt[0] if t_last is None else 0.0)
        t_last = float(t[-1])
        st.append("dev/a", t, np.sin(t), epoch="e")
        n += k
        ts.append(t)
        if i == 120:
            st.finalize_rollups("dev/a", "e")
        seen.clear()
        warm = st.coverage("dev/a")
        tail_steps += max(seen, default=0) < n           # read less than the epoch
        assert warm == intervals.split_intervals(np.concatenate(ts)), i
        if i % 10 == 9:
            assert warm == _cold(st), i
    assert tail_steps > 150                              # the tail path really ran
    assert len(st.coverage("dev/a")) > 5                 # and real gaps were split


def test_incremental_coverage_reads_only_the_tail(monkeypatch):
    """After a warm coverage(), a 20-sample append re-reads only the new tail plus
    the last covered sample (21 timestamps) — not the whole epoch (188 ms per call
    on a 4M-sample epoch, under the store lock)."""
    st = _store()
    t = BASE + np.arange(1000) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e")
    st.coverage("dev/a")                                 # warm: baselines the epoch
    t2 = t[-1] + 0.1 + np.arange(20) * 0.1
    st.append("dev/a", t2, np.zeros(20), epoch="e")
    seen = _record_t_reads(monkeypatch)
    cov = st.coverage("dev/a")
    monkeypatch.undo()
    assert seen and max(seen) <= 21, seen
    assert cov == _cold(st) == [(float(t[0]), float(t2[-1]))]


def test_incremental_coverage_rebaselines_on_doubling(monkeypatch):
    """A slow source's gap threshold is frozen between re-baselines: a 20 s
    cadence baselines at 8 x 20 = 160 s. The source then speeds up to 10 s with a
    100 s outage. Until n reaches 2 x n_base only the tail is read; once it crosses,
    the whole epoch is re-split with a fresh threshold (80 s), which cuts the
    outage exactly as the full split does."""
    st = _store()
    t = BASE + np.arange(20) * 20.0                      # n_base = 20
    st.append("dev/a", t, np.sin(t), epoch="e")
    assert st.coverage("dev/a") == _cold(st)
    t2 = t[-1] + 100.0 + np.arange(15) * 10.0            # n = 35 < 40: tail only
    st.append("dev/a", t2, np.zeros(15), epoch="e")
    seen = _record_t_reads(monkeypatch)
    cov = st.coverage("dev/a")
    assert seen and max(seen) <= 16, seen                # the tail + the last covered
    assert cov == _cold(st) == [(float(t[0]), float(t2[-1]))]   # 160 s threshold
    t3 = t2[-1] + 10.0 + np.arange(10) * 10.0            # n = 45 >= 40: re-baseline
    st.append("dev/a", t3, np.zeros(10), epoch="e")
    seen.clear()
    cov = st.coverage("dev/a")
    monkeypatch.undo()
    assert max(seen) == 45, seen                         # the whole epoch, re-split
    assert cov == _cold(st)
    assert cov == [(float(t[0]), float(t[-1])), (float(t2[0]), float(t3[-1]))]


def test_coverage_new_gap_at_tail_seam():
    """The first appended sample lands > 30 s after the last covered one: the gap
    sits exactly on the seam between the covered rows and the new tail, so a new
    interval must start at the first new sample (no phantom bridge, no lost row)."""
    st = _store()
    t = BASE + np.arange(500) * 0.1
    st.append("dev/a", t, np.sin(t), epoch="e")
    assert st.coverage("dev/a") == [(float(t[0]), float(t[-1]))]
    t2 = t[-1] + 45.0 + np.arange(30) * 0.1
    st.append("dev/a", t2, np.zeros(30), epoch="e")
    cov = st.coverage("dev/a")
    assert cov == [(float(t[0]), float(t[-1])), (float(t2[0]), float(t2[-1]))]
    assert cov == _cold(st)
    t3 = t2[-1] + 0.1 + np.arange(30) * 0.1              # continues the new interval
    st.append("dev/a", t3, np.zeros(30), epoch="e")
    cov = st.coverage("dev/a")
    assert cov == [(float(t[0]), float(t[-1])), (float(t2[0]), float(t3[-1]))]
    assert cov == _cold(st)


def _old_split_intervals(t, gap_k=intervals.GAP_K):
    """split_intervals as it was before gap_threshold/split_raw were factored out."""
    t = np.asarray(t, dtype="f8")
    if t.size == 0:
        return []
    if t.size < 3:
        return [intervals.widen(float(t[0]), float(t[-1]))]
    d = np.diff(t)
    pos = d[d > 0]
    med = float(np.median(pos)) if pos.size else 0.0
    thresh = max(intervals.GAP_MIN_S, gap_k * med) if med > 0 else intervals.GAP_MIN_S
    cut = np.nonzero(d > thresh)[0]
    if cut.size == 0:
        return [intervals.widen(float(t[0]), float(t[-1]))]
    starts = [float(t[0])] + [float(t[i + 1]) for i in cut]
    ends = [float(t[i]) for i in cut] + [float(t[-1])]
    return [intervals.widen(s, e) for s, e in zip(starts, ends, strict=True)]


def test_split_intervals_parity_after_refactor():
    """split_intervals, now composed of gap_threshold + split_raw, returns exactly
    what the old inline algorithm did: empty, 1-2 samples, all-equal stamps,
    duplicates, mixed cadences with gaps, and a non-default gap_k."""
    rng = np.random.default_rng(3)
    cases = [np.array([]), np.array([BASE]), np.array([BASE, BASE + 500.0]),
             np.full(5, BASE), np.full(2, BASE),
             np.array([BASE, BASE, BASE + 100.0, BASE + 100.0])]
    for _ in range(300):
        n = int(rng.integers(0, 60))
        cad = float(rng.choice([0.01, 0.1, 1.0, 5.0, 20.0]))
        dt = np.where(rng.random(n) < 0.1, rng.uniform(10.0, 500.0, n), cad)
        dt[rng.random(n) < 0.1] = 0.0                    # duplicate stamps
        cases.append(BASE + np.cumsum(dt))
    for t in cases:
        for gap_k in (intervals.GAP_K, 3.0):
            assert intervals.split_intervals(t, gap_k) == _old_split_intervals(t, gap_k)
