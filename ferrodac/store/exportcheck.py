"""The export's read of the resolver, checked (DESIGN §22 I-16).

`export_window` reads through a reader's strict reads when it has them: a failed hub
read raises and aborts the export, a hub coverage that could not be fetched becomes
a manifest warning. `CheckedExportReader` is the reader the app's exports (File ▸
Export, a recording's export, the doc /rec Export now) and the local API
(export.csv, export.window) hand it, so an export never comes out silently
incomplete:

- a hub read that fails raises `ExportIncomplete`, naming the channel (its display
  name and key) and the span it could not read, in local time;
- a hub coverage that could not be fetched for a series no local base tier (RAM,
  the local store) holds raises it too: the export would hold none of the hub's
  data for it. For a locally held series it stays a warning, as before — the hub
  spans its last-known coverage lists are still read strictly.

Resolver.query / read_raw / read_raw_strict keep their contracts for every other
caller (procedures, analysis, the Timeline). Qt-free.
"""

from __future__ import annotations

import time


class ExportIncomplete(RuntimeError):
    """An export stopped because data the hub holds could not be read."""


def span_text(a: float, b: float) -> str:
    """A time span as a lab user reads it: local date and time, the end's date only
    when it differs ("2026-12-15 10:00:00 – 10:12:30")."""
    la, lb = time.localtime(float(a)), time.localtime(float(b))
    end = time.strftime("%H:%M:%S" if la[:3] == lb[:3] else "%Y-%m-%d %H:%M:%S", lb)
    return f"{time.strftime('%Y-%m-%d %H:%M:%S', la)} – {end}"


class CheckedExportReader:
    """`export_window`'s reader over a Resolver (module docstring). ``names`` maps a
    source key to its display name, for the messages."""

    def __init__(self, resolver, names: dict | None = None):
        self._r = resolver
        self._names = dict(names or {})

    def _label(self, key) -> str:
        name = self._names.get(key)
        return f"{name} ({key})" if name and name != key else str(key)

    def read_raw(self, key, t0, t1):
        return self.read_raw_strict(key, t0, t1)

    def read_raw_trace(self, key, t0, t1):
        return self.read_raw_trace_strict(key, t0, t1)

    def read_raw_strict(self, key, t0, t1, problems: list | None = None):
        return self._checked(self._r.read_raw_strict, key, t0, t1, problems)

    def read_raw_trace_strict(self, key, t0, t1, problems: list | None = None):
        return self._checked(self._r.read_raw_trace_strict, key, t0, t1, problems)

    def _checked(self, read, key, t0, t1, problems):
        found: list = []
        try:
            out = read(key, t0, t1, problems=found)
        except Exception as exc:                     # noqa: BLE001 — named, then raised
            span = getattr(exc, "span", None) or (t0, t1)
            raise ExportIncomplete(
                f"Export stopped: {self._label(key)} could not be read from the hub "
                f"for {span_text(*span)} ({exc}). The export is incomplete and was "
                "not finished (no data.csv or manifest.json); try again when the hub "
                "answers.") from exc
        if found:
            held = getattr(self._r, "holds_locally", None)
            if held is not None and not held(key):
                raise ExportIncomplete(
                    f"Export stopped: the hub did not say which data it holds for "
                    f"{self._label(key)} over {span_text(t0, t1)} ({found[0]}), and "
                    "this PC holds none of it locally, so the export would miss it. "
                    "Try again when the hub answers.")
            if problems is not None:
                problems.extend(found)
        return out
