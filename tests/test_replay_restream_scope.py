"""Park/scrub re-stream scope and memory (M4).

With any processor bound, replay_source_keys used to return EVERY source, so a park
re-streamed all of them at full resolution although only the bound processors
consume raw historic scalars (panels draw stored scalar curves from the window
query). And PlaybackSource.stream built one Reading per sample for the whole window
before emitting the first chunk, so parking a long window allocated gigabytes. Now
the re-stream covers only the bound processors' (stored) input keys plus trace
sources, and the per-source arrays are k-way merged lazily: Readings are built one
chunk at a time, in the same global order the old full sort produced.
"""

import os
import tempfile

import numpy as np
import pytest

from ferrodac.analysis import PROCESSOR_TYPES
from ferrodac.analysis.processor import Port, Processor
from ferrodac.core.bus import Bus
from ferrodac.core.reading import Reading
from ferrodac.core.trace import Trace
from ferrodac.store import PlaybackSource, ReplayController, TimeContext, ZarrStore

BASE = 1_000_000.0


class _Double(Processor):
    """A float processor whose single output is `m4dbl/<id>`."""
    kind = "m4_double"
    label = "Double"
    accepts = "float"
    id_prefix = "m4dbl"
    requires_gui = True

    def outputs(self):
        return [Port(f"m4dbl/{self.id}", "out", "float", "V")]

    def process(self, value):
        return {f"m4dbl/{self.id}": 2.0 * float(value)}


class _RecordingStore:
    """A ZarrStore proxy recording which keys the replay reads."""

    def __init__(self, st):
        self._st = st
        self.reads = []

    def read_raw(self, sid, t0, t1, local_only=False):
        self.reads.append(sid)
        return self._st.read_raw(sid, t0, t1, local_only=local_only)

    def read_raw_trace(self, sid, t0, t1, local_only=False):
        self.reads.append(sid)
        return self._st.read_raw_trace(sid, t0, t1, local_only=local_only)

    def __getattr__(self, name):
        return getattr(self._st, name)


@pytest.fixture
def rig(qapp, monkeypatch):
    """(dash, ctl, rec): a Dashboard knowing three stored scalar sources (dev/a,
    dev/b, dev/c, 200 samples at 10 Hz each) and a trace source (rga/spec), with no
    processors yet; a synchronous ReplayController whose playback bus is the
    dashboard's data bus and whose source selection is the dashboard's; and the
    recording reader the controller reads through."""
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, SourcePort, WorkspaceArea

    monkeypatch.setitem(PROCESSOR_TYPES, _Double.kind, _Double)
    st = ZarrStore(os.path.join(tempfile.mkdtemp(), "s.zarr"))
    for key in ("dev/a", "dev/b", "dev/c"):
        st.add_source(key)
        st.append(key, BASE + np.arange(200) * 0.1, np.arange(200, dtype="f8"),
                  epoch="e0")
    rec = _RecordingStore(st)
    engine = Engine()
    engine._timer.stop()
    mgr = DeviceManager([], engine=engine, registry=None)
    mgr.active_descriptors = lambda: []
    tc = TimeContext(width=30.0, now_fn=lambda: BASE + 1000)
    holder = {}
    ctl = ReplayController(engine, st, tc, reader=rec,
                           sources=lambda: holder["dash"].replay_source_keys())
    d = Dashboard(WorkspaceArea(), engine, mgr, data_bus=ctl.bus,
                  is_live=lambda: tc.following)
    holder["dash"] = d
    for key, dtype in (("dev/a", "float"), ("dev/b", "float"),
                       ("rga/spec", "trace"), ("dev/c", "float")):
        d._sources[key] = SourcePort(key, key.rsplit("/", 1)[-1], dtype, "", "dev",
                                     "historic", online=False)
        d._routes.setdefault(key, set())
    yield d, ctl, rec
    ctl.stop()
    d.shutdown()
    engine.shutdown()


# -- which keys a park re-streams ---------------------------------------------------

def test_replay_source_keys_are_only_bound_processor_inputs_plus_traces(rig):
    dash = rig[0]
    dash.add_processor(_Double.kind, "dev/a", pid="m4dbl1")
    assert dash.replay_source_keys() == ["dev/a", "rga/spec"]


def test_replay_source_keys_skip_a_chains_derived_input(rig):
    """A -> B: B's input is A's DERIVED output, which is never stored — A's re-streamed
    input produces it. Only A's stored input is read."""
    dash = rig[0]
    dash.add_processor(_Double.kind, "dev/b", pid="m4dbl1")
    dash.add_processor(_Double.kind, "m4dbl/m4dbl1", pid="m4dbl2")
    assert dash.replay_source_keys() == ["dev/b", "rga/spec"]


def test_replay_source_keys_ignore_unbound_processors(rig):
    dash = rig[0]
    dash.add_processor(_Double.kind, None, pid="m4dbl1")       # created blank
    assert dash.replay_source_keys() == ["rga/spec"]


def test_replay_source_keys_without_processors_are_traces_only(rig):
    """Pins kept behaviour: no processor bound → only trace sources re-stream."""
    dash = rig[0]
    assert dash.replay_source_keys() == ["rga/spec"]


def test_park_with_one_processor_bound_reads_only_its_input(rig):
    dash, ctl, rec = rig
    dash.add_processor(_Double.kind, "dev/a", pid="m4dbl1")
    got = []
    ctl.bus.subscribe(
        lambda b: got.extend(r.value for r in b if r.key == "m4dbl/m4dbl1"))
    ctl.tc.park_window(BASE, BASE + 10)              # scrub → synchronous re-stream
    assert "dev/a" in rec.reads
    assert set(rec.reads) <= {"dev/a", "rga/spec"}   # never dev/b or dev/c
    assert len(got) >= 100                           # the processor re-experienced it
    assert got == [2.0 * i for i in range(len(got))]


# -- the lazy k-way merge ------------------------------------------------------------

class _FakeStore:
    """read_raw / read_raw_trace from fixed arrays (trace keys end in '/spec')."""

    def __init__(self, scalars, traces):
        self.scalars, self.traces = scalars, traces

    def source_dtype(self, sid):
        return "trace" if sid in self.traces else "scalar"

    def read_raw(self, sid, t0, t1, local_only=False):
        t, v = self.scalars.get(sid, (np.array([]), np.array([])))
        return np.asarray(t, dtype="f8"), np.asarray(v, dtype="f8")

    def read_raw_trace(self, sid, t0, t1, local_only=False):
        return self.traces.get(sid, [])


def _reference_order(store, sources):
    """The old algorithm: every sample as (t, Reading), one stable global sort."""
    rows = []
    for sid in sources:
        if sid in store.traces:
            for times, Y, _x in store.traces[sid]:
                rows.extend((float(times[j]), (sid, float(times[j]), ("trace", j, id(Y))))
                            for j in range(len(times)))
        else:
            t, v = store.read_raw(sid, 0, 0)
            rows.extend((float(t[j]), (sid, float(t[j]), float(v[j])))
                        for j in range(len(t)))
    rows.sort(key=lambda r: r[0])
    return [r for _, r in rows]


def _signature(readings, store):
    out = []
    for r in readings:
        if isinstance(r.value, Trace):
            for times, Y, _x in store.traces[r.key]:
                hits = [j for j in range(len(times))
                        if float(times[j]) == r.t and np.shares_memory(Y[j], r.value.y)
                        and np.array_equal(Y[j], r.value.y)]
                if hits:
                    out.append((r.key, r.t, ("trace", hits[0], id(Y))))
                    break
            else:
                out.append((r.key, r.t, "?"))
        else:
            out.append((r.key, r.t, r.value))
    return out


def _mixed_store():
    rng = np.random.default_rng(7)
    ta = np.sort(np.round(rng.uniform(0, 50, 400), 1))      # rounded → many exact ties
    tb = np.sort(np.round(rng.uniform(0, 50, 250), 1))
    tc = np.arange(0, 50, 0.5)                              # ties with a and b
    scalars = {"dev/a": (ta, np.arange(len(ta), dtype="f8")),
               "dev/b": (tb, 1000 + np.arange(len(tb), dtype="f8")),
               "dev/c": (tc, 2000 + np.arange(len(tc), dtype="f8"))}
    x = np.arange(4, dtype="f8")
    t1 = np.arange(0, 30, 1.0)                              # two OVERLAPPING blocks
    t2 = np.arange(20, 50, 1.5)
    traces = {"rga/spec": [(t1, np.arange(len(t1) * 4, dtype="f8").reshape(-1, 4), x),
                           (t2, -np.arange(len(t2) * 4, dtype="f8").reshape(-1, 4), x)]}
    return _FakeStore(scalars, traces)


@pytest.mark.parametrize("chunk", [1, 3, 64, 20000])
def test_stream_emits_the_old_global_time_order(chunk):
    """The lazy merge emits exactly what the old one-shot stable sort did — ties
    broken by source order, then by a trace's block order, then by position."""
    store = _mixed_store()
    sources = ["dev/a", "rga/spec", "dev/b", "dev/c"]
    bus = Bus()
    out = []
    bus.subscribe(out.extend)
    n = PlaybackSource(store, bus, chunk=chunk).stream(sources, 0, 50)
    assert n == len(out) == sum(len(t) for t, _ in store.scalars.values()) \
        + sum(len(b[0]) for b in store.traces["rga/spec"])
    assert _signature(out, store) == _reference_order(store, sources)
    rw = PlaybackSource(store, None, chunk=chunk).read_window(sources, 0, 50)
    assert _signature(rw, store) == _reference_order(store, sources)


def test_stream_sorts_a_source_whose_samples_are_out_of_order():
    t = np.array([3.0, 1.0, 2.0, 1.0])
    store = _FakeStore({"dev/a": (t, np.arange(4, dtype="f8")),
                        "dev/b": (np.array([1.0, 2.5]), np.array([10.0, 11.0]))}, {})
    bus = Bus()
    out = []
    bus.subscribe(out.extend)
    PlaybackSource(store, bus, chunk=2).stream(["dev/a", "dev/b"], 0, 5)
    assert [(r.key, r.t, r.value) for r in out] == _reference_order(store,
                                                                     ["dev/a", "dev/b"])


def test_stream_builds_readings_one_chunk_at_a_time(monkeypatch):
    """Regression: every Reading of the window was built before the first emit."""
    import ferrodac.store.replay as replay_mod

    built = [0]

    def counting_reading(*a, **kw):
        built[0] += 1
        return Reading(*a, **kw)

    monkeypatch.setattr(replay_mod, "Reading", counting_reading)
    n = 5000
    store = _FakeStore({f"dev/s{i}": (np.arange(n) * 0.01 + i * 1e-4,
                                      np.zeros(n)) for i in range(4)}, {})
    seen = []

    def pump(batch):
        seen.append((len(batch), built[0]))

    chunk = 100
    total = PlaybackSource(store, Bus(), chunk=chunk).stream(
        [f"dev/s{i}" for i in range(4)], 0, 100, pump=pump)
    assert total == 4 * n
    assert all(size == chunk for size, _ in seen[:-1])
    # at each emit only about one chunk is built ahead — never the whole window
    assert max(b - sum(s for s, _ in seen[:k + 1]) for k, (_, b) in enumerate(seen)) \
        <= 2 * chunk


def test_stream_stops_between_chunks():
    store = _FakeStore({"dev/a": (np.arange(100.0), np.zeros(100))}, {})
    calls = [0]

    def should_stop():
        calls[0] += 1
        return calls[0] > 3                       # the read + two chunks, then stop

    n = PlaybackSource(store, Bus(), chunk=10).stream(["dev/a"], 0, 100,
                                                      should_stop=should_stop)
    assert n == 20
