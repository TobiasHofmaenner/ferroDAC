"""The project every fleet starts from, and what a set of files says, slot by slot."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from ferrodac.core.recordmerge import is_layout
from ferrodac.core.sharedstate import classify, open_conflicts
from ferrodac.core.sharedstate.text import read

PID = "p0"
T0 = 1_766_000_000.0                    # the clock of the simulation starts here


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat()


def panel(pid: str, birth: str, title: str) -> dict:
    """A chart. ``birth`` never changes, so it says which one it is whatever its id."""
    return {"id": pid, "kind": "chart", "title": title,
            "state": {"ylabel": birth, "show_sigma": False, "sigma_k": 1.0}}


def slider(pos) -> dict:
    return {"id": "slider-1", "kind": "slider", "title": "Valve", "state": {
        "pos": pos, "min": 0.0, "max": 1.0, "step": 0.01, "unit": "V"}}


def layout_doc(panels: list) -> dict:
    return {"version": 1, "devices": [], "layout": {
        "panels": panels, "detectors": [], "processors": [], "routes": {},
        "default_sink": panels[0]["id"] if panels else ""}, "dock": {}}


def charts(doc: dict) -> list:
    return [p for p in doc["layout"]["panels"] if "ylabel" in p["state"]]


def first_record() -> dict:
    return {"id": PID, "name": "n0", "description": "d0", "created": "2026-12-01",
            "modified": iso(T0 - 1e5), "origin_id": "", "version": 5, "deleted": False,
            "git_remote": "http://hub/git/p0.git", "sources": ["s0", "s1", "s2"],
            "windows": [{"name": f"w{i}", "t0": float(i), "t1": i + 1.0} for i in range(3)],
            "layouts": {n: json.dumps(layout_doc([
                panel(f"chart-{i}", f"b{n}{i}", f"t{n}{i}") for i in range(1, 5)]), indent=2)
                for n in ("Main", "Second")},
            "span_t0": T0 - 1e6, "span_t1": 0.0}


def doc_of(files: dict, rel: str) -> "dict | None":
    return read(files.get(rel, b""))[0]


def slots(files: dict) -> "tuple[dict, list]":
    """``{slot: token}`` of everything that can be edited, and the slots that are there
    twice (a doubled chart)."""
    out, twice = {}, []

    def put(slot, token):
        if slot in out:
            twice.append(slot)
        out[slot] = token
    meta = doc_of(files, "project.json") or {}
    put(("name",), str(meta.get("name")))
    put(("desc",), str(meta.get("description")))
    for w in (meta.get("favorites") or {}).get("windows") or ():
        put(("bm", w["name"]), w["name"])
    for s in (doc_of(files, "sources.json") or {}).get("sources") or ():
        put(("src", str(s["key"])), str(s["key"]))
    for rel in filter(is_layout, files):
        name, doc = rel[8:-5], doc_of(files, rel)
        if doc is None:
            continue
        put(("lay", name), name)
        for p in charts(doc):
            birth = p["state"]["ylabel"]
            put(("panel", name, birth), birth)
            put(("title", name, birth), p["title"])
    return out, twice


def marks(files: dict) -> list:
    """Every question in the files, (relpath, entry), answered or not: an entry whose field
    was edited since stays in the file for a while, and asks nothing."""
    return [(rel, m) for rel, raw in files.items() if b"_conflicts" in raw
            for m in (doc_of(files, rel) or {}).get("_conflicts") or ()]


def open_marks(files: dict) -> list:
    return [(rel, m) for rel, raw in files.items() if b"_conflicts" in raw
            and (doc := doc_of(files, rel)) is not None
            for m in open_conflicts(classify(rel).schema, doc)]


def tokens_of(mark: dict) -> list:
    """The alternatives of a question."""
    return [json.dumps(v.get("value")) if "value" in v else "DEL" if v.get("deleted")
            else "KEPT" for v in mark.get("values") or ()]
