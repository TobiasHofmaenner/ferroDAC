"""Regression tests for the read-time CSV export (ferrodac.store.export).

Pins the bundle contract: absolute time, honest sparse-vs-forward-fill, traces in
their own matrix file, and a self-describing manifest. Qt-free (numpy + zarr).
"""

import ast
import csv
import json
import os
import tempfile

import numpy as np
import pytest

from ferrodac.core.uncertainty import Rel
from ferrodac.store import Resolver, RamTier, ZarrStore, export_window
from ferrodac.core.history import HistoryBuffer

BASE = 1_700_000_000.0


def _store_with_data():
    d = tempfile.mkdtemp()
    st = ZarrStore(os.path.join(d, "s.zarr"))
    # two channels on the SAME device cadence (shared timestamps)
    gt = BASE + np.arange(10) * 1.0
    st.add_source("dev:psu/voltage", name="Voltage", unit="V")
    st.append("dev:psu/voltage", gt, 5 + 0 * gt, epoch="e0")
    st.add_source("dev:psu/current", name="Current", unit="A")
    st.append("dev:psu/current", gt, 1 + 0 * gt, epoch="e0")
    # a slower gauge on a DIFFERENT cadence (offset times → blanks under no-fill)
    ht = BASE + 0.5 + np.arange(5) * 2.0
    st.add_source("dev:g/p", name="Pirani", unit="mbar")
    st.append("dev:g/p", ht, 1e-6 + 0 * ht, epoch="e0")
    # a trace source
    ax = np.linspace(1, 50, 32)
    st.add_source("rga/spec", name="Mass spectrum", unit="mbar", dtype="trace")
    for i in range(4):
        st.append_trace("rga/spec", BASE + i * 3, ax, np.exp(-((ax - 28) ** 2)), epoch="t0")
    return d, st


def _sources():
    return {
        "dev:psu/voltage": {"name": "Voltage", "unit": "V", "dtype": "float"},
        "dev:psu/current": {"name": "Current", "unit": "A", "dtype": "float"},
        "dev:g/p": {"name": "Pirani", "unit": "mbar", "dtype": "float"},
        "rga/spec": {"name": "Mass spectrum", "unit": "mbar", "dtype": "trace"},
    }


def _read(path):
    with open(path, newline="", encoding="utf-8-sig") as fh:   # export CSVs carry a BOM
        return list(csv.reader(fh))


def test_export_adds_gum_uncertainty_columns():
    """A scalar source with a declared σ model gets a GUM companion column
    u(name) [unit] after its value column, and the manifest records the model."""
    d = tempfile.mkdtemp()
    st = ZarrStore(os.path.join(d, "s.zarr"))
    gt = BASE + np.arange(5) * 1.0
    st.add_source("dev:g/p", name="Pirani", unit="mbar")
    st.append("dev:g/p", gt, 1e-6 + 0 * gt, epoch="e0")
    model = Rel(0.1)                                   # σ = 10 % of reading
    st.put_device("dev:g", {"uncertainty:p": model.to_dict()})
    st.emit_device_meta("dev:g", BASE, "uncertainty:p", model.to_dict())

    sources = {"dev:g/p": {"name": "Pirani", "unit": "mbar", "dtype": "float"}}
    dest = os.path.join(d, "out")
    man = export_window(dest, sources, st, BASE, BASE + 10, store=st)

    header = _read(os.path.join(dest, "data.csv"))[0]
    assert "Pirani [mbar]" in header and "u(Pirani) [mbar]" in header    # GUM companion
    row = _read(os.path.join(dest, "data.csv"))[1]
    val = float(row[header.index("Pirani [mbar]")])
    u = float(row[header.index("u(Pirani) [mbar]")])
    assert u == pytest.approx(0.1 * val, rel=1e-6)     # σ = 10 % of the reading

    src = next(s for s in man["sources"] if s["key"] == "dev:g/p")
    assert src["uncertainty"]["column"] == "u(Pirani) [mbar]"
    assert src["uncertainty"]["k"] == 1
    assert src["uncertainty"]["model"] == model.to_dict()


def test_export_without_store_has_no_uncertainty_columns():
    d, st = _store_with_data()
    dest = os.path.join(d, "out")
    export_window(dest, _sources(), st, BASE, BASE + 100)     # no store= → no σ columns
    header = _read(os.path.join(dest, "data.csv"))[0]
    assert not any(h.startswith("u(") for h in header)


def test_export_bundle_structure_and_absolute_time():
    d, st = _store_with_data()
    res = Resolver([RamTier(HistoryBuffer()), st])
    dest = os.path.join(d, "out")
    man = export_window(dest, _sources(), res, BASE - 1, BASE + 30)

    assert os.path.exists(os.path.join(dest, "data.csv"))
    assert os.path.exists(os.path.join(dest, "manifest.json"))
    rows = _read(os.path.join(dest, "data.csv"))
    # ABSOLUTE time columns, then one column per scalar source
    assert rows[0][:2] == ["time_iso", "time_epoch_s"]
    assert "Voltage [V]" in rows[0] and "Pirani [mbar]" in rows[0]
    assert rows[1][0].startswith("20") and float(rows[1][1]) >= BASE  # epoch seconds

    # manifest is self-describing + reimport-ready (keys, dtypes, files)
    saved = json.load(open(os.path.join(dest, "manifest.json")))
    assert saved["fill"] == "none" and saved["time_columns"] == ["time_iso", "time_epoch_s"]
    by_key = {s["key"]: s for s in saved["sources"]}
    assert by_key["rga/spec"]["dtype"] == "trace" and by_key["rga/spec"]["file"].startswith("trace_")
    assert by_key["dev:psu/voltage"]["file"] == "data.csv"


def test_sparse_vs_forward_fill():
    d, st = _store_with_data()
    res = Resolver([RamTier(HistoryBuffer()), st])
    # no fill (default): Pirani (offset cadence) is BLANK on rows it didn't sample
    man = export_window(os.path.join(d, "raw"), _sources(), res, BASE - 1, BASE + 30, fill=False)
    rows = _read(os.path.join(d, "raw", "data.csv"))
    pir = rows[0].index("Pirani [mbar]")
    assert any(r[pir] == "" for r in rows[1:]), "no-fill should leave honest blanks"

    # forward-fill: Pirani carries its last value → no blanks once it has started
    export_window(os.path.join(d, "held"), _sources(), res, BASE - 1, BASE + 30, fill=True)
    rows_f = _read(os.path.join(d, "held", "data.csv"))
    started = [r for r in rows_f[1:] if float(r[1]) >= BASE + 0.5]
    assert started and all(r[pir] != "" for r in started), "fill should carry the last value"


def test_trace_matrix_file():
    d, st = _store_with_data()
    res = Resolver([RamTier(HistoryBuffer()), st])
    man = export_window(os.path.join(d, "out"), _sources(), res, BASE - 1, BASE + 30)
    tf = next(s["file"] for s in man["sources"] if s["dtype"] == "trace")
    rows = _read(os.path.join(d, "out", tf))
    assert rows[0][0] == "time_epoch_s" and len(rows[0]) == 1 + 32   # time + 32 m/z bins
    assert len(rows) - 1 == 4                                        # 4 scans
    assert float(rows[1][0]) >= BASE                                 # absolute scan time


def test_tags_in_export():
    d, st = _store_with_data()
    res = Resolver([RamTier(HistoryBuffer()), st])
    tags = [
        {"id": "t1", "t": BASE + 1, "label": "start", "kind": "tag",
         "severity": "info", "projects": ["pA"], "comment": "go"},
        {"id": "t2", "t": BASE - 1000, "label": "before window", "projects": ["pA"]},
        {"id": "t3", "t": BASE + 2, "t_end": BASE + 8, "label": "run",
         "kind": "recording", "projects": ["pA", "pB"]},
        {"id": "t4", "t": BASE + 3, "label": "gone", "deleted": True, "projects": ["pA"]},
    ]
    man = export_window(os.path.join(d, "out"), _sources(), res, BASE - 1, BASE + 30, tags=tags)
    assert man.get("tags_file") == "tags.csv" and man["tags"] == 2   # in-window, live
    rows = _read(os.path.join(d, "out", "tags.csv"))
    assert rows[0][:3] == ["time_iso", "time_epoch_s", "t_end_epoch_s"]
    assert {r[3] for r in rows[1:]} == {"start", "run"}     # t2 out, t4 tombstoned
    run = next(r for r in rows[1:] if r[3] == "run")
    assert run[6] == "pA;pB" and run[2]                    # projects col + span end


def test_only_sources_with_data_in_window():
    d, st = _store_with_data()
    res = Resolver([RamTier(HistoryBuffer()), st])
    # a window BEFORE any data → nothing exported, no data.csv
    man = export_window(os.path.join(d, "empty"), _sources(), res, BASE - 100, BASE - 50)
    assert man["sources"] == []
    assert not os.path.exists(os.path.join(d, "empty", "data.csv"))


def test_export_carries_span_media(tmp_path):
    """§9.3 phase 2: photos + clips in the span are copied into <dest>/media/ and
    listed in manifest['media']; out-of-span, deleted, and escaping payloads are
    excluded, a missing file is skipped, multi-part clips carry all parts."""
    from ferrodac.store import export_window
    from ferrodac.store import Resolver, RamTier, ZarrStore
    from ferrodac.core.history import HistoryBuffer
    import os
    proj = tmp_path / "proj"
    (proj / "media").mkdir(parents=True)
    for n, data in (("a.png", b"PNG"), ("c.part1.mp4", b"C1"), ("c.part2.mp4", b"C2")):
        (proj / "media" / n).write_bytes(data)
    st = ZarrStore(os.path.join(str(tmp_path), "s.zarr"))
    import numpy as np
    gt = BASE + np.arange(10) * 1.0
    st.add_source("dev/p", name="P", unit="mbar")
    st.append("dev/p", gt, 1e-6 + 0 * gt, epoch="e0")
    res = Resolver([RamTier(HistoryBuffer()), st])
    sources = {"dev/p": {"name": "P", "unit": "mbar", "dtype": "float"}}
    tags = [
        {"id": "p1", "kind": "media", "t": BASE + 2, "payload":
         {"file": "media/a.png", "format": "png", "source": "cam/frame"}},
        {"id": "c1", "kind": "media", "t": BASE + 1, "t_end": BASE + 8, "payload":
         {"file": "media/c.part1.mp4", "files": ["media/c.part1.mp4", "media/c.part2.mp4"],
          "format": "mp4", "source": "cam/frame", "rec_mid": "R1"}},
        {"id": "x1", "kind": "media", "t": BASE + 999, "payload":
         {"file": "media/a.png", "format": "png"}},                     # out of span
        {"id": "x2", "kind": "media", "t": BASE + 2, "deleted": True,
         "payload": {"file": "media/a.png", "format": "png"}},          # deleted
        {"id": "x3", "kind": "media", "t": BASE + 2,
         "payload": {"file": "../../etc/passwd", "format": "png"}},     # escape
        {"id": "x4", "kind": "media", "t": BASE + 2,
         "payload": {"file": "media/gone.png", "format": "png"}},       # missing
    ]
    dest = tmp_path / "out"
    man = export_window(str(dest), sources, res, BASE - 1, BASE + 30,
                        tags=tags, media_root=str(proj))
    assert man["media_dir"] == "media"
    bundled = sorted(os.listdir(str(dest / "media")))
    assert bundled == ["a.png", "c.part1.mp4", "c.part2.mp4"]           # 1 photo + 2 parts
    kinds = sorted(m["kind"] for m in man["media"])
    assert kinds == ["clip", "photo"]
    clip = next(m for m in man["media"] if m["kind"] == "clip")
    assert len(clip["files"]) == 2 and clip["rec_mid"] == "R1"


def test_append_media_to_bundle_patches_manifest(tmp_path):
    """A clip landing AFTER the auto-export copies into the existing run bundle +
    patches manifest.json; a re-slice of the same source replaces, not piles up."""
    from ferrodac.store import append_media_to_bundle, export_window
    from ferrodac.store import Resolver, RamTier, ZarrStore
    from ferrodac.core.history import HistoryBuffer
    import json
    import numpy as np
    import os
    proj = tmp_path / "proj"
    (proj / "media").mkdir(parents=True)
    (proj / "media" / "clip.mp4").write_bytes(b"V1")
    st = ZarrStore(os.path.join(str(tmp_path), "s.zarr"))
    gt = BASE + np.arange(5) * 1.0
    st.add_source("dev/p", name="P", unit="mbar"); st.append("dev/p", gt, 0*gt+1, epoch="e0")
    res = Resolver([RamTier(HistoryBuffer()), st])
    dest = tmp_path / "run"
    export_window(str(dest), {"dev/p": {"name": "P", "unit": "mbar", "dtype": "float"}},
                  res, BASE - 1, BASE + 10, tags=[], media_root=str(proj))  # no media yet
    assert "media" not in json.load(open(str(dest / "manifest.json")))

    clip_tag = [{"id": "c1", "kind": "media", "t": BASE + 1, "t_end": BASE + 5,
                 "payload": {"file": "media/clip.mp4", "files": ["media/clip.mp4"],
                             "format": "mp4", "source": "cam/frame", "rec_mid": "R1"}}]
    n = append_media_to_bundle(str(dest), clip_tag, BASE - 1, BASE + 10, str(proj))
    assert n == 1
    man = json.load(open(str(dest / "manifest.json")))
    assert man["media"][0]["kind"] == "clip" and os.path.exists(str(dest / "media" / "clip.mp4"))

    # re-slice: a bigger clip replaces the same source's entry (not duplicate)
    (proj / "media" / "clip2.mp4").write_bytes(b"V2-longer")
    clip_tag[0]["payload"]["files"] = ["media/clip2.mp4"]
    clip_tag[0]["payload"]["file"] = "media/clip2.mp4"
    n2 = append_media_to_bundle(str(dest), clip_tag, BASE - 1, BASE + 10, str(proj))
    man2 = json.load(open(str(dest / "manifest.json")))
    assert n2 == 1 and len(man2["media"]) == 1                          # replaced, not piled
    assert man2["media"][0]["files"] == ["clip2.mp4"]


_BOM = b"\xef\xbb\xbf"


def test_export_non_cp1252_text_roundtrips(tmp_path):
    """Text outside cp1252 (Ω, µ, superscripts, Δ, σ, →, a photo-tag emoji) must
    round-trip: every CSV is explicit UTF-8 with a BOM (utf-8-sig, so Excel opens it
    right), the manifest is plain UTF-8 with NO BOM (RFC 8259) and records both
    encodings. Before the fix these opens used the locale codepage — cp1252 on
    Windows raised UnicodeEncodeError after data.csv, leaving a bundle with no
    manifest.json."""
    st = ZarrStore(os.path.join(str(tmp_path), "s.zarr"))
    gt = BASE + np.arange(5) * 1.0
    st.add_source("dev:probe/x", name="Ω-probe", unit="µm⁻¹")
    st.append("dev:probe/x", gt, 2.5 + 0 * gt, epoch="e0")
    ax = np.linspace(1, 10, 8)
    st.add_source("rga/spec", name="Spectrum", unit="µm⁻¹", dtype="trace")
    for i in range(2):
        st.append_trace("rga/spec", BASE + i, ax, 1.0 + 0 * ax, epoch="t0")
    sources = {
        "dev:probe/x": {"name": "Ω-probe", "unit": "µm⁻¹", "dtype": "float"},
        "rga/spec": {"name": "Spectrum", "unit": "µm⁻¹", "dtype": "trace"},
    }
    label = "📷 Δp → σ"
    tags = [{"id": "p1", "t": BASE + 1, "label": label, "kind": "tag",
             "comment": "Ω µ ⁻¹"}]
    dest = str(tmp_path / "out")
    man = export_window(dest, sources, st, BASE - 1, BASE + 10, tags=tags)

    tf = next(s["file"] for s in man["sources"] if s["dtype"] == "trace")
    for fname in ("data.csv", "tags.csv", tf):
        with open(os.path.join(dest, fname), "rb") as fh:
            assert fh.read(3) == _BOM, f"{fname} must start with a UTF-8 BOM"

    rows = _read(os.path.join(dest, "data.csv"))
    assert rows[0][:2] == ["time_iso", "time_epoch_s"]       # BOM not in the first cell
    assert "Ω-probe [µm⁻¹]" in rows[0]
    trows = _read(os.path.join(dest, "tags.csv"))
    tag = next(r for r in trows[1:] if r[3] == label)
    assert tag[7] == "Ω µ ⁻¹"
    assert _read(os.path.join(dest, tf))[0][0] == "time_epoch_s"

    with open(os.path.join(dest, "manifest.json"), "rb") as fh:
        raw = fh.read()
    assert not raw.startswith(_BOM), "manifest.json must not carry a BOM (RFC 8259)"
    with open(os.path.join(dest, "manifest.json"), encoding="utf-8") as fh:
        saved = json.load(fh)
    assert saved["encoding"] == {"csv": "utf-8-sig", "json": "utf-8"}
    src = next(s for s in saved["sources"] if s["key"] == "dev:probe/x")
    assert src["name"] == "Ω-probe" and src["column"] == "Ω-probe [µm⁻¹]"


def test_export_opens_declare_encoding():
    """Deterministic guard for the Windows default codepage, without needing
    Windows: every text-mode open() in the export module — every write ('w'/'a'/
    'x') and every read — passes an explicit encoding= keyword."""
    import ferrodac.store.export as export_mod
    with open(export_mod.__file__, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    writes, missing = [], []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "open"):
            continue
        mode = node.args[1] if len(node.args) > 1 else next(
            (k.value for k in node.keywords if k.arg == "mode"), None)
        mode_s = mode.value if isinstance(mode, ast.Constant) else "r"
        if "b" in mode_s:
            continue                                         # binary: no encoding
        if any(c in mode_s for c in "wax"):
            writes.append(node.lineno)
        if not any(k.arg == "encoding" for k in node.keywords):
            missing.append(node.lineno)
    assert writes, "guard found no write-mode open() — the AST walk is stale"
    assert not missing, f"open() without encoding= at export.py lines {missing}"


# -- a hub read that fails must not export as "no data" (SY-4) -------------------
class _FakeHubTier:
    """Mimics HubReadTier: the display reads swallow a failure to empty (as the
    hub tier's do), the strict ones raise; coverage_strict answers or raises."""

    def __init__(self, cov, *, coverage_fails=False):
        self.cov = list(cov)
        self.coverage_fails = coverage_fails
        self.bulk_reads = []

    def coverage(self, series):
        return [] if self.coverage_fails else list(self.cov)

    def coverage_strict(self, series):
        if self.coverage_fails:
            raise ConnectionError("hub unreachable")
        return list(self.cov)

    def cached_coverage(self, series):
        return []

    def query(self, series, t0, t1, max_points=2000):
        return np.array([]), np.array([])

    def read_raw(self, series, t0, t1):              # display path: error → empty
        return np.array([]), np.array([])

    def read_raw_trace(self, series, t0, t1):
        return []

    def read_raw_bulk(self, series, t0, t1):
        self.bulk_reads.append((series, t0, t1))
        raise ConnectionError("ReadRaw: DEADLINE_EXCEEDED")

    def read_raw_trace_bulk(self, series, t0, t1):
        raise ConnectionError("ReadRawTrace: DEADLINE_EXCEEDED")


def test_export_fails_loudly_when_hub_read_fails(tmp_path):
    """A span the hub claims (coverage_strict) whose read fails aborts the export:
    it used to come back empty from the hub tier and the export silently left
    those samples out (6M samples exported as 0)."""
    empty = ZarrStore(str(tmp_path / "client.zarr"))
    res = Resolver([RamTier(HistoryBuffer()), empty])
    hub = _FakeHubTier([(BASE, BASE + 100.0)])
    res.set_remote(hub)
    dest = str(tmp_path / "out")
    sources = {"dev:psu/voltage": {"name": "Voltage", "unit": "V", "dtype": "float"}}
    with pytest.raises(ConnectionError, match="DEADLINE_EXCEEDED"):
        export_window(dest, sources, res, BASE, BASE + 100.0)
    assert hub.bulk_reads == [("dev:psu/voltage", BASE, BASE + 100.0)]
    assert not os.path.exists(os.path.join(dest, "data.csv"))
    assert not os.path.exists(os.path.join(dest, "manifest.json"))


def test_export_warns_when_hub_coverage_unavailable(tmp_path):
    """Decision: when the hub's coverage cannot be fetched the export completes
    from the local data, and manifest['warnings'] says what is missing."""
    d, st = _store_with_data()
    res = Resolver([RamTier(HistoryBuffer()), st])
    res.set_remote(_FakeHubTier([(BASE - 500.0, BASE + 500.0)], coverage_fails=True))
    dest = str(tmp_path / "out")
    man = export_window(dest, _sources(), res, BASE, BASE + 10.0)
    rows = _read(os.path.join(dest, "data.csv"))
    assert len(rows) > 1                                    # the local rows are there
    assert man["warnings"] and all("hub coverage unavailable" in w
                                   for w in man["warnings"])
    assert any("dev:psu/voltage" in w for w in man["warnings"])
    with open(os.path.join(dest, "manifest.json"), encoding="utf-8") as fh:
        assert json.load(fh)["warnings"] == man["warnings"]


def test_export_without_hub_has_no_warnings():
    d, st = _store_with_data()
    res = Resolver([RamTier(HistoryBuffer()), st])
    man = export_window(os.path.join(d, "ok"), _sources(), res, BASE, BASE + 10.0)
    assert "warnings" not in man and man["sources"]
