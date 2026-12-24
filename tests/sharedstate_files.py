"""Helpers for the tests of the real files' schemas (``core/sharedstate/table.py``):
small layouts to merge, and the files the released versions wrote
(``tests/data/sharedstate``)."""

from __future__ import annotations

import json
import os

from ferrodac.core.sharedstate import Side, classify, dump, merge_file

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "sharedstate")
LAYOUTS = os.path.join(DATA, "layouts")
PATH = "layouts/Main.json"

# Synthetic instruments, as in the fixtures
GAUGE, RGA, SUPPLY = (f"a000000000004000800000000000000{n}" for n in (1, 2, 3))

ANNA = Side(1_765_792_323, "ab12", "Anna", "Durga", "1.4.6")
BOB = Side(1_765_792_480, "9f8e", "Bob", "Apparatnix", "1.4.6")


def bytes_of(doc, relpath=PATH):
    return None if doc is None else dump(classify(relpath), doc)


def merged(base, ours, theirs, sides=(ANNA, BOB), relpath=PATH):
    """The merge of three documents (or bytes), as a document. Every merge is done both
    ways round, and what comes out is merged with a side again: that changes nothing."""
    b, o, t = (v if isinstance(v, (bytes, type(None))) else bytes_of(v, relpath)
               for v in (base, ours, theirs))
    got = merge_file(relpath, b, o, t, sides)
    swapped = merge_file(relpath, b, t, o, sides[::-1])
    assert got.merged and got.data == swapped.data, "depends on which side is ours"
    return None if got.data is None else json.loads(got.data)


def asked(doc):
    """The open questions, short: {label: the alternatives}."""
    return {c["label"]: [v["value"] if "value" in v else "deleted" if "deleted" in v
                         else "kept" for v in c["values"]]
            for c in (doc or {}).get("_conflicts", [])}


def layout(*panels, routes=None, processors=(), detectors=(), **more):
    first = next((p["id"] for p in panels if p["kind"] == "chart"), None)
    return {"version": 1, "devices": [], "layout": {
        "panels": list(panels), "detectors": list(detectors), "processors": list(processors),
        "routes": routes or {}, "default_sink": first}, "dock": {}, **more}


def panel(kind, n, title, state=None, **more):
    return {"id": f"{kind}-{n}", "kind": kind, "title": title, **more,
            **({} if state is None else {"state": state})}


def cursor(n, mz, name, source=RGA + "/spectrum", **more):
    return {"kind": "cursor", "id": f"cur{n}", "input": source,
            "state": {"mz": mz, "name": name, "mode": "peak", "width": 1.0, **more}}


GASES = ["H2", "H2O", "N2", "O2", "Ar", "CO", "CO2", "CH4", "He", "Ne"]


def gas(n, source=RGA + "/spectrum", **more):
    return {"kind": "gas", "id": f"gas{n}", "input": source,
            "state": {"gases": GASES, "sparsity": 0.0, "mc": 64, "peak_fwhm": 0.7, **more}}


def items(doc, what="panels"):
    return {i["id"]: i for i in doc["layout"][what]}


def file_of(version, stage, name):
    """A file as ``version`` wrote it, None where it wrote none."""
    try:
        with open(os.path.join(DATA, "files", version, stage, *name.split("/")), "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None
