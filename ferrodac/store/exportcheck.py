"""The export's read of the resolver, checked (DESIGN §22 I-16).

`export_window` reads through a reader's strict reads when it has them: a failed hub
read raises and aborts the export, a hub coverage that could not be fetched becomes
a manifest warning. `CheckedExportReader` is the reader the app's exports (File ▸
Export, a recording's export, the doc /rec Export now) and the local API
(export.csv, export.window) hand it — through `export_checked`, which writes the
bundle in a private staging folder and moves it into place only once every read
succeeded — so an export never comes out silently incomplete:

- a hub read that fails raises `ExportIncomplete`, naming the channel (its display
  name and key) and the span it could not read, in local time;
- a hub coverage that could not be fetched raises it too for a series the export
  must not miss (``watched``: the caller's — the app's are the channels from
  elsewhere its charts and processors show, not this PC's own device, an input or
  a processor output, which the hub can never hold) when no local base tier (RAM,
  the local store) holds it and the hub never said what it holds for it: the
  export would hold none of the hub's data for it. Otherwise it stays a warning,
  as before — the hub spans its last-known coverage lists are still read strictly
  (a failure there stops the export as above);
- with no hub attached but one configured (``hub_configured``), a watched series
  no local tier holds gets a warning: only this PC's data was exported.

The message is a sentence a lab user reads (the callers prefix "Export failed: ");
the hub's own error (the gRPC status and details) stays on the exception's cause,
which the export task logs. A failure of anything but a hub read (a local store
error) is not wrapped: it propagates as it is.

A stopped or failed export never touches what is in the destination: it wrote only
in its staging folder (``.export-*.tmp`` inside the destination: the same disk, and
the project's .gitignore keeps *.tmp out of the history), which is removed, and the
destination itself only when the export made it and it is still empty.

Resolver.query / read_raw / read_raw_strict keep their contracts for every other
caller (procedures, analysis, the Timeline). Qt-free.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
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
    source key to its display name, for the messages; ``watched`` (a set of keys,
    None: every key) the series a hub coverage never known stops the export for;
    ``hub_configured``: a hub is set up on this PC (attached or not)."""

    def __init__(self, resolver, names: dict | None = None, watched=None,
                 hub_configured: bool = False):
        self._r = resolver
        self._names = dict(names or {})
        self._watched = None if watched is None else set(watched)
        self._hub_configured = bool(hub_configured)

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

    def _held(self, key) -> bool:
        held = getattr(self._r, "holds_locally", None)
        return held is None or bool(held(key))

    def _hub_never_said(self, key) -> bool:
        """The hub never gave its coverage of `key` (this session): nothing says
        where it holds data for it. A hub tier that cannot tell: never said."""
        last = getattr(getattr(self._r, "remote", None), "coverage_last", None)
        return last is None or last(key) is None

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
        watched = self._watched is None or key in self._watched
        if found:
            if watched and not self._held(key) and self._hub_never_said(key):
                log.warning("export: %s", found[0])  # the hub's own words
                raise ExportIncomplete(
                    f"the hub could not be reached, so {self._label(key)} for "
                    f"{span_text(t0, t1)} could not be exported (only the hub holds "
                    "it). Nothing was written. Try again when the hub answers.")
        elif (self._hub_configured and watched
              and getattr(self._r, "remote", None) is None and not self._held(key)):
            found.append(f"{key}: the hub is not connected, so only this PC's data "
                         "was exported (it holds none for this channel)")
        if problems is not None:
            problems.extend(found)
        return out


def export_checked(dest_dir: str, sources: dict, resolver, t0, t1, *, watched=None,
                   hub_configured: bool = False, **kw) -> dict:
    """`export_window` into `dest_dir` through a CheckedExportReader over `resolver`
    (the names from ``sources``' "name"; ``watched`` and ``hub_configured`` as
    there); `kw` goes to export_window. The bundle is written in a private staging
    folder inside `dest_dir` and moved into place (manifest.json last) only once
    every read succeeded; the span's media are then copied straight into
    `dest_dir`/media, deduplicated against what is there (as before). When the
    export stops (ExportIncomplete) or fails, only the staging folder is removed,
    and `dest_dir` only when this export made it and it is still empty — nothing
    another writer put there, nothing that was there before. The error is raised
    on."""
    from . import export_window                      # the package's (a test patches it)
    made = not os.path.isdir(dest_dir)
    os.makedirs(dest_dir, exist_ok=True)
    stage = tempfile.mkdtemp(prefix=".export-", suffix=".tmp", dir=dest_dir)
    media_root = kw.pop("media_root", None)
    reader = CheckedExportReader(resolver, {k: (m or {}).get("name", "")
                                            for k, m in sources.items()},
                                 watched=watched, hub_configured=hub_configured)
    try:
        man = export_window(stage, sources, reader, t0, t1, **kw)
        _move_into(stage, dest_dir)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        if made:
            try:
                os.rmdir(dest_dir)                   # only when still empty
            except OSError:  # silent-ok: another writer's file is in it: kept
                pass
        raise
    shutil.rmtree(stage, ignore_errors=True)         # emptied by the move
    if media_root:
        _add_media(dest_dir, man, kw.get("tags"), t0, t1, media_root)
    return man


def _move_into(stage: str, dest_dir: str) -> None:
    """Move the staged bundle's files into `dest_dir`, replacing files of the same
    name (a re-export), manifest.json last: a manifest is there only when the
    rest is."""
    names = sorted(os.listdir(stage), key=lambda n: (n == "manifest.json", n))
    for name in names:
        os.replace(os.path.join(stage, name), os.path.join(dest_dir, name))


def _add_media(dest_dir: str, man: dict, tags, t0, t1, media_root: str) -> None:
    """The span's photos and clips into `dest_dir`/media and the manifest
    (export_window's media step, run once the bundle is in place)."""
    from .export import _JSON_ENCODING, _write_media
    media = _write_media(dest_dir, tags or [], float(t0), float(t1), media_root)
    if not media:
        return
    man["media_dir"] = "media"
    man["media"] = media
    with open(os.path.join(dest_dir, "manifest.json"), "w",
              encoding=_JSON_ENCODING) as fh:
        json.dump(man, fh, indent=2)
