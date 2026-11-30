"""Read-time CSV export of a time window (DESIGN §7.2 / §7.4).

Materializes any window ``[t0, t1]`` for a set of sources — read through the
**resolver** (RAM + local store + hub), so you can export anything you can see,
not just what's in RAM or a recording — into a self-describing, reimportable
bundle:

    <dest>/
      data.csv        scalars: ABSOLUTE time (time_iso + time_epoch_s) + one
                      column per source. Sparse by default (a cell is blank when
                      that channel wasn't sampled at that instant); forward-fill
                      is opt-in (fill=True).
      trace_<n>.csv   one per trace source (one file per config-epoch): a matrix
                      of time_epoch_s + the swept-axis columns (header = the axis).
      manifest.json   source keys / dtypes / units / files → reimportable.

Units are the units the samples were TAKEN in. With ``store`` given, a source's
unit change-log (the device provenance field ``unit:<source id>`` the
StoreWriter logs) labels every sample, so old data keeps its old unit after the
source switched, and a source whose unit changed inside the window is split: one
data.csv column per unit (its manifest entries list the spans), one trace file
per epoch and unit. With no change-log the caller's unit labels everything.

Encoding is explicit, never the platform default (cp1252 on Windows cannot write
µ, Ω, ⁻¹ or a photo tag's 📷): every CSV is UTF-8 WITH a BOM (``utf-8-sig`` — Excel
then opens it as UTF-8; read it back with ``encoding="utf-8-sig"``), manifest.json
is plain UTF-8 with no BOM (RFC 8259 forbids one). ``manifest["encoding"]`` records
both.

Qt-free; `reader` is anything exposing ``read_raw(key,t0,t1) -> (t, v)`` and
``read_raw_trace(key,t0,t1) -> [(times, Y, x), ...]`` (the Resolver, a ZarrStore).
A reader that also has ``read_raw_strict`` / ``read_raw_trace_strict`` (the
Resolver) is read through those: a failed hub read RAISES and aborts the export
rather than silently leaving out the span the hub holds, and a hub coverage that
could not be fetched is listed in ``manifest["warnings"]`` (the export then holds
the local data plus whatever the last-known hub coverage pointed at).
"""

from __future__ import annotations

import csv
import json
import os
import re
from datetime import datetime, timezone

import numpy as np

from ..core.sourceid import uncertainty_at
from .uncertainty import reconstruct

EXPORT_VERSION = 3   # v2 (2026-07-09): time_iso is LOCAL time with UTC offset (matches
#                      the chart's clock axis — a UTC column read against a local-time
#                      graph looked like the data "didn't match"); duplicate source
#                      names are disambiguated; duplicate timestamps are never collapsed.
#                      v3: units come from the store's unit change-log; a source whose
#                      unit changed in the window has one column (entry) per unit


def _safe(name: str) -> str:
    return re.sub(r"[^\w.-]", "_", str(name)).strip("_") or "source"


def _iso(ts: float) -> str:
    """ISO 8601 in LOCAL time with an explicit UTC offset — the same wall clock the
    chart's time axis shows, so a human can line a CSV row up with the graph. The
    time_epoch_s column stays the timezone-free machine truth."""
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone().isoformat()


def _num(v) -> str:
    return f"{float(v):.10g}"


def _column(name: str, unit: str) -> str:
    return f"{name} [{unit}]" if unit else (name or "value")


def _u_column(name: str, unit: str) -> str:
    """GUM standard-uncertainty companion column: ``u(pressure) [mbar]``."""
    base = f"u({name})" if name else "u"
    return f"{base} [{unit}]" if unit else base


def _claim(name: str, unit: str, used: set) -> str:
    """``name``, or ``name (n)`` with the smallest n >= 2 that makes (name, unit)
    unused; claims it in ``used``."""
    base, n = name, 1
    while (name, unit) in used:
        n += 1
        name = f"{base} ({n})"
    used.add((name, unit))
    return name


def _unit_timeline(store, key: str) -> list:
    """The source's unit change-log, ``[(t, unit), ...]`` sorted by time: the
    device provenance field ``unit:<source id>`` the StoreWriter logs. [] with
    no store, when the device logged no unit (an older store, a non-device key)
    or when the store cannot be read."""
    if store is None:
        return []
    device_id, _, channel = str(key).partition("/")
    try:
        hist = store.device_meta_history(device_id, f"unit:{channel}")
    except Exception:                               # noqa: BLE001 — the given unit
        return []
    return [(float(t), "" if u is None else str(u)) for t, u in hist]


def _unit_runs(times, timeline: list, unit: str) -> list:
    """Split samples (time order) into runs taken in one unit: ``[(unit, i0, i1)]``
    in time order, samples ``[i0:i1)``. A sample takes the unit of the latest
    change-log event at or before it, and a sample before the first event the
    first logged unit (the σ-model rule, store/uncertainty.py). Consecutive
    events with the same unit make one run. No change-log: one run in ``unit``."""
    n = len(times)
    if n == 0:
        return []
    if not timeline:
        return [(unit, 0, n)]
    ids: dict = {}                                   # unit -> id, first-seen order
    ev = np.array([ids.setdefault(u, len(ids)) for _t, u in timeline])
    at = np.searchsorted(np.array([t for t, _u in timeline], dtype="f8"),
                         np.asarray(times, dtype="f8"), side="right") - 1
    per = ev[np.maximum(at, 0)]
    bounds = [0, *(np.flatnonzero(np.diff(per)) + 1).tolist(), n]
    names = list(ids)
    return [(names[per[a]], a, b) for a, b in zip(bounds[:-1], bounds[1:], strict=True)]


_CSV_ENCODING = "utf-8-sig"    # UTF-8 + BOM: Excel + pandas detect it; csv needs utf-8-sig
_JSON_ENCODING = "utf-8"       # no BOM — RFC 8259 forbids one in JSON text


def export_window(dest_dir: str, sources: dict, reader, t0, t1, fill: bool = False,
                  tags: list = None, store=None, media_root: str = None) -> dict:
    """Export ``[t0,t1]`` for `sources` ({key: {name, unit, dtype}}) via `reader`.
    Writes the bundle described in the module docstring; returns the manifest.
    `tags` (marker dicts) overlapping the window are written to `tags.csv`.

    When `store` is given, a source's unit change-log overrides the given unit:
    each sample is labelled with the unit it was taken in, and a source whose unit
    changed inside the window gets one column per unit (a manifest entry each,
    with ``spans``: the [first, last] sample time of each run in that unit).

    When `store` is given, each scalar source that has a declared σ model gets a GUM
    companion column ``u(name) [unit]`` right after its value column (DESIGN §19.0) —
    the standard uncertainty reconstructed over the window from the change-log; the
    manifest records the column, k=1, and the model for reproducibility.

    When `media_root` (the project root) is given, the span's PHOTOS and video
    CLIPS (kind="media" tags whose files live under media_root) are copied into
    ``<dest>/media/`` and recorded in ``manifest["media"]`` — so an exported run
    is self-contained: data + tags + video (DESIGN §9.3 phase 2).

    Reads go through the reader's strict reads when it has them (see the module
    docstring): a read that raises aborts the export before data.csv and
    manifest.json are written; the problems they report (a hub coverage that
    could not be fetched) become ``manifest["warnings"]``."""
    os.makedirs(dest_dir, exist_ok=True)
    t0, t1 = float(t0), float(t1)
    problems: list = []
    strict_raw = getattr(reader, "read_raw_strict", None)
    strict_trace = getattr(reader, "read_raw_trace_strict", None)

    def read_raw(key):
        if strict_raw is not None:
            return strict_raw(key, t0, t1, problems=problems)
        return reader.read_raw(key, t0, t1)

    def read_raw_trace(key):
        if strict_trace is not None:
            return strict_trace(key, t0, t1, problems=problems)
        return reader.read_raw_trace(key, t0, t1)

    manifest = {
        "ferrodac_export": EXPORT_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "t0": t0, "t1": t1,
        "time_columns": ["time_iso", "time_epoch_s"],
        "time_iso_zone": "local with UTC offset (matches the chart axis); "
                         "time_epoch_s is UTC epoch seconds",
        "values": "raw as stored, in each column's stated unit (the unit the samples "
                  "were taken in; a source whose unit changed in the window has one "
                  "column per unit) — a chart may display the same data converted "
                  "to its axis unit",
        "fill": "forward" if fill else "none",
        "encoding": {"csv": _CSV_ENCODING, "json": _JSON_ENCODING},
        "sources": [],
    }
    scalars: list = []          # (header, t_array, v_array)
    used_files: set = set()
    used_names: set = set()
    for key, meta in sources.items():
        dtype = meta.get("dtype", "scalar")
        base = meta.get("name") or key.rsplit("/", 1)[-1]
        unit = meta.get("unit", "")
        timeline = _unit_timeline(store, key)       # [] → `unit` labels everything
        # Two sources may carry the SAME display name + unit (two gauges of one
        # model). Identical CSV headers are a data-trust hazard — a reader matching
        # a column to a curve can silently pick the wrong channel — so disambiguate
        # deterministically (_claim, per name + unit actually written); the
        # manifest maps each key to its exact column.
        if dtype == "trace":
            pieces = []                              # one file per epoch and unit
            for times, Y, x in read_raw_trace(key):
                for u, a, b in _unit_runs(times, timeline, unit):
                    pieces.append((u, times[a:b], Y[a:b], x))
            names: dict = {}
            for i, (u, times, Y, x) in enumerate(pieces):
                if u not in names:
                    names[u] = _claim(base, u, used_names)
                name = names[u]
                stem = _safe(name) + ("" if len(pieces) == 1 else f"_{i + 1}")
                fname = _unique(f"trace_{stem}.csv", used_files)
                _write_trace(os.path.join(dest_dir, fname), times, Y, x)
                manifest["sources"].append({
                    "key": key, "name": name, "unit": u, "dtype": "trace",
                    "file": fname, "scans": int(len(times)), "bins": int(np.asarray(x).size)})
        else:
            t, v = read_raw(key)
            if len(t) == 0:
                continue
            t = np.asarray(t, dtype="f8")
            v = np.asarray(v, dtype="f8")
            by_unit: dict = {}                       # unit -> [(i0, i1)] runs, in order
            for u, a, b in _unit_runs(t, timeline, unit):
                by_unit.setdefault(u, []).append((a, b))
            # GUM companion σ (DESIGN §19.0), reconstructed over the window when a
            # model applies; split by unit like the values.
            sig = reconstruct(store, key, t, v) if store is not None else None
            for u, runs in by_unit.items():
                sel = slice(*runs[0]) if len(runs) == 1 else \
                    np.concatenate([np.arange(a, b) for a, b in runs])
                tu, vu = t[sel], v[sel]
                name = _claim(base, u, used_names)
                header = _column(name, u)
                scalars.append((header, tu, vu))
                src_entry = {
                    "key": key, "name": name, "unit": u, "dtype": dtype,
                    "file": "data.csv", "column": header, "samples": int(len(tu))}
                if len(by_unit) > 1:                 # split: where this unit applies
                    src_entry["spans"] = [[float(t[a]), float(t[b - 1])] for a, b in runs]
                # Only finite σ is written → a blank cell where no σ.
                if sig is not None:
                    su = sig[sel]
                    finite = np.isfinite(su)
                    if finite.any():
                        u_header = _u_column(name, u)
                        scalars.append((u_header, tu[finite], su[finite]))
                        unc = {"column": u_header, "k": 1,
                               "coverage": "standard uncertainty (k=1, 1σ)"}
                        model = uncertainty_at(store, key, t1)
                        if model is not None:
                            unc["model"] = model.to_dict()
                        src_entry["uncertainty"] = unc
                manifest["sources"].append(src_entry)
    if scalars:
        _write_scalars(os.path.join(dest_dir, "data.csv"), scalars, fill)
    n_tags = _write_tags(os.path.join(dest_dir, "tags.csv"), tags or [], t0, t1)
    if n_tags:
        manifest["tags_file"] = "tags.csv"
        manifest["tags"] = n_tags
    if media_root:
        media = _write_media(dest_dir, tags or [], t0, t1, media_root)
        if media:
            manifest["media_dir"] = "media"
            manifest["media"] = media
    if problems:
        manifest["warnings"] = list(dict.fromkeys(problems))   # once each, in order
    with open(os.path.join(dest_dir, "manifest.json"), "w", encoding=_JSON_ENCODING) as fh:
        json.dump(manifest, fh, indent=2)
    return manifest


def _write_media(dest_dir: str, tags: list, t0: float, t1: float,
                 media_root: str, used: set = None) -> list:
    """Copy the span's photos + clips into ``<dest>/media/`` and return manifest
    entries. Enumeration (span filter, containment, multi-part) is done Qt-free by
    MediaService.media_files_in; here we only copy + name. `used` dedupes bundle
    filenames across repeated calls (append_media_to_bundle)."""
    from ..core.media import MediaService
    import shutil
    entries = MediaService.media_files_in(tags, t0, t1, media_root)
    if not entries:
        return []
    mdir = os.path.join(dest_dir, "media")
    os.makedirs(mdir, exist_ok=True)
    used = used if used is not None else set(os.listdir(mdir))
    out = []
    for e in entries:
        bundled = []
        for src in e["files"]:
            fname = _unique(os.path.basename(src), used)
            try:
                shutil.copyfile(src, os.path.join(mdir, fname))
            except OSError:
                continue                            # a vanished file ≠ fatal
            bundled.append(fname)
        if not bundled:
            continue
        out.append({"kind": e["kind"], "label": e["label"], "format": e["format"],
                    "source": e["source"], "t": e["t"], "t_end": e["t_end"],
                    "rec_mid": e["rec_mid"], "files": bundled})
    return out


def append_media_to_bundle(dest_dir: str, tags: list, t0: float, t1: float,
                           media_root: str) -> int:
    """Add media to an ALREADY-written run bundle + patch its manifest.json — for
    clips that land AFTER the recording's auto-export ran (§9.3: clips finalize
    ~seconds after Stop). Idempotent-ish: filenames are deduped against what's
    already in <dest>/media/, and manifest media entries are replaced for the
    same (source, t, files) so a re-slice refreshes rather than piles up.
    Returns the number of media items now in the bundle."""
    mpath = os.path.join(dest_dir, "manifest.json")
    try:
        with open(mpath, encoding="utf-8") as fh:
            manifest = json.load(fh)
    except Exception:                               # noqa: BLE001 — no bundle → nothing
        return 0
    existing = manifest.get("media", [])
    # drop prior entries for the (kind, source) we're refreshing (a re-slice
    # supersedes) — key on the ENTRY kind (clip|photo, derived from format), the
    # same kind _write_media stores, not the tag's "media" kind
    def _ekind(d):
        return "clip" if (d.get("payload") or {}).get("format") == "mp4" else "photo"
    fresh = {(_ekind(d), (d.get("payload") or {}).get("source"))
             for d in tags if d.get("kind") == "media" and not d.get("deleted")}
    kept = [m for m in existing if (m.get("kind"), m.get("source")) not in fresh]
    used = set(os.listdir(os.path.join(dest_dir, "media"))) \
        if os.path.isdir(os.path.join(dest_dir, "media")) else set()
    added = _write_media(dest_dir, tags, t0, t1, media_root, used=used)
    manifest["media"] = kept + added
    if manifest["media"]:
        manifest["media_dir"] = "media"
    with open(mpath, "w", encoding=_JSON_ENCODING) as fh:
        json.dump(manifest, fh, indent=2)
    return len(manifest["media"])


def _unique(fname: str, used: set) -> str:
    base, ext = os.path.splitext(fname)
    out, n = fname, 1
    while out in used:
        n += 1
        out = f"{base}_{n}{ext}"
    used.add(out)
    return out


def _write_scalars(path: str, cols: list, fill: bool) -> None:
    """cols = [(header, t_array, v_array)] → wide CSV on the UNION of timestamps,
    absolute time. A cell is blank where that source has no sample at that instant
    (honest); forward-filled only if `fill`. Channels from one device share a
    timestamp (one engine cycle) so they line up on a row.

    A k-way merge over per-source cursors — NEVER a ``{t: v}`` dict, which
    silently collapsed two samples sharing a timestamp into one (sample loss in
    a data export). Each row consumes at most ONE sample per source, so a
    duplicate timestamp within a source yields two rows, both values kept."""
    headers = [c[0] for c in cols]
    ts_arrs = [np.asarray(t, dtype="f8") for _h, t, _v in cols]
    vs_arrs = [np.asarray(v, dtype="f8") for _h, _t, v in cols]
    k = len(cols)
    idx = [0] * k
    last = [None] * k
    with open(path, "w", newline="", encoding=_CSV_ENCODING) as fh:
        w = csv.writer(fh)
        w.writerow(["time_iso", "time_epoch_s"] + headers)
        while True:
            heads = [ts_arrs[i][idx[i]] for i in range(k) if idx[i] < len(ts_arrs[i])]
            if not heads:
                break
            ts = min(heads)
            cells = []
            for i in range(k):
                if idx[i] < len(ts_arrs[i]) and ts_arrs[i][idx[i]] == ts:
                    last[i] = vs_arrs[i][idx[i]]
                    idx[i] += 1                      # consume ONE sample per row
                    cells.append(_num(last[i]))
                elif fill and last[i] is not None:
                    cells.append(_num(last[i]))
                else:
                    cells.append("")
            w.writerow([_iso(ts), f"{ts:.6f}"] + cells)


def _write_tags(path: str, tags: list, t0: float, t1: float) -> int:
    """Tags/events overlapping [t0,t1] → tags.csv (absolute time + project ids).
    `tags` are marker dicts (marker_to_dict). Returns the count written (0 → no
    file). The projects column lets a consumer filter without losing the catalog."""
    rows = []
    for d in tags:
        t = float(d.get("t", 0.0))
        te = d.get("t_end")
        end = float(te) if te is not None else t
        if t <= t1 and end >= t0 and not d.get("deleted"):
            rows.append(d)
    if not rows:
        return 0
    rows.sort(key=lambda d: d.get("t", 0.0))
    with open(path, "w", newline="", encoding=_CSV_ENCODING) as fh:
        w = csv.writer(fh)
        w.writerow(["time_iso", "time_epoch_s", "t_end_epoch_s", "label", "kind",
                    "severity", "projects", "comment", "origin"])
        for d in rows:
            t = float(d.get("t", 0.0))
            te = d.get("t_end")
            w.writerow([_iso(t), f"{t:.6f}",
                        f"{float(te):.6f}" if te is not None else "",
                        d.get("label", ""), d.get("kind", ""), d.get("severity", ""),
                        ";".join(d.get("projects") or []), d.get("comment", ""),
                        d.get("origin_kind", "")])
    return len(rows)


def _write_trace(path: str, times, Y, x) -> None:
    """One scan per row: time_epoch_s + intensities; header row = the swept axis."""
    Y = np.asarray(Y)
    x = np.asarray(x)
    with open(path, "w", newline="", encoding=_CSV_ENCODING) as fh:
        w = csv.writer(fh)
        w.writerow(["time_epoch_s"] + [f"{mz:g}" for mz in x])
        for i in range(len(times)):
            w.writerow([f"{float(times[i]):.6f}"] + [f"{v:.6E}" for v in Y[i]])
