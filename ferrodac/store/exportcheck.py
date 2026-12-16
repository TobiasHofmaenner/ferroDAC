"""The export's read of the resolver, checked (DESIGN §22 I-16).

`export_window` reads through a reader's strict reads when it has them: a failed hub
read raises and aborts the export, a hub coverage that could not be fetched becomes
a manifest warning. `CheckedExportReader` is the reader the app's exports (File ▸
Export, a recording's export, the doc /rec Export now) and the local API
(export.csv, export.window) hand it — through `export_checked`, which also removes
what a stopped export wrote — so an export never comes out silently incomplete:

- a hub read that fails raises `ExportIncomplete`, naming the channel (its display
  name and key) and the span it could not read, in local time;
- a hub coverage that could not be fetched for a series no local base tier (RAM,
  the local store) holds raises it too: the export would hold none of the hub's
  data for it. For a locally held series it stays a warning, as before — the hub
  spans its last-known coverage lists are still read strictly.

The message is a sentence a lab user reads (the callers prefix "Export failed: ");
the hub's own error (the gRPC status and details) stays on the exception's cause,
which the export task logs. A failure of anything but a hub read (a local store
error) is not wrapped: it propagates as it is.

Resolver.query / read_raw / read_raw_strict keep their contracts for every other
caller (procedures, analysis, the Timeline). Qt-free.
"""

from __future__ import annotations

import logging
import os
import shutil
import time

log = logging.getLogger("ferrodac")


class ExportIncomplete(RuntimeError):
    """An export stopped because data the hub holds could not be read."""


def span_text(a: float, b: float) -> str:
    """A time span as a lab user reads it: local date and time, the end's date only
    when it differs ("2026-12-15 10:00:00 – 10:12:30")."""
    la, lb = time.localtime(float(a)), time.localtime(float(b))
    end = time.strftime("%H:%M:%S" if la[:3] == lb[:3] else "%Y-%m-%d %H:%M:%S", lb)
    return f"{time.strftime('%Y-%m-%d %H:%M:%S', la)} – {end}"


def _is_hub_error(exc) -> bool:
    """A failed hub read (net.readtier.HubReadError), not a local store's error."""
    try:
        from ..net.readtier import HubReadError
    except Exception:                                # noqa: BLE001 — no net package
        return False
    return isinstance(exc, HubReadError)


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
        except Exception as exc:
            if not _is_hub_error(exc):
                raise                                # a local error: as it is
            span = getattr(exc, "span", None) or (t0, t1)
            raise ExportIncomplete(
                f"{self._label(key)} could not be read from the hub for "
                f"{span_text(*span)}, so nothing was written. Try again when the hub "
                "answers.") from exc
        if found:
            held = getattr(self._r, "holds_locally", None)
            if held is not None and not held(key):
                log.warning("export: %s", found[0])  # the hub's own words
                raise ExportIncomplete(
                    f"the hub could not be reached, so {self._label(key)} for "
                    f"{span_text(t0, t1)} could not be exported (only the hub holds "
                    "it). Nothing was written. Try again when the hub answers.")
            if problems is not None:
                problems.extend(found)
        return out


def export_checked(dest_dir: str, sources: dict, resolver, t0, t1, **kw) -> dict:
    """`export_window` into `dest_dir` through a CheckedExportReader over `resolver`
    (the names from ``sources``' "name"); `kw` goes to export_window. When it stops
    (ExportIncomplete) what it wrote is removed — the folder when it made it, else
    only the entries it added, never one that was there before — and the error is
    raised on."""
    from . import export_window                      # the package's (a test patches it)
    existed = os.path.isdir(dest_dir)
    try:
        before = set(os.listdir(dest_dir)) if existed else set()
    except OSError:
        before = None                                # unreadable: touch nothing
    reader = CheckedExportReader(resolver, {k: (m or {}).get("name", "")
                                            for k, m in sources.items()})
    try:
        return export_window(dest_dir, sources, reader, t0, t1, **kw)
    except ExportIncomplete:
        if before is not None:
            _remove_added(dest_dir, existed, before)
        raise


def _remove_added(dest_dir: str, existed: bool, before: set) -> None:
    """Remove what a stopped export added to `dest_dir` (see export_checked)."""
    try:
        if not existed:
            shutil.rmtree(dest_dir, ignore_errors=True)
            return
        for name in set(os.listdir(dest_dir)) - before:
            path = os.path.join(dest_dir, name)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)
    except OSError:                                  # silent-ok: logged, never fatal
        log.warning("export: could not remove what a stopped export wrote in %s",
                    dest_dir, exc_info=True)
