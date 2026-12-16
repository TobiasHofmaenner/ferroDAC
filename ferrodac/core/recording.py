"""RecordingController — the recording lifecycle as a testable unit (DESIGN §4.1 L2).

A recording is just a marked SPAN over the always-on durable store: Start opens a
REC marker (the data is already being persisted), Stop closes it and auto-exports
the span as a self-describing bundle. This holds the lifecycle *policy* — start/stop,
finalise-and-export, crash recovery, and the crashed-recording end-time computation —
which used to live inline in the Qt MainWindow shell (the audit: "recording
finalisation embedded in the Qt shell, untestable headless").

It operates on INJECTED collaborators (a marker model, the tiered resolver, the
store writer, an export runner, and small callbacks), so it imports no Qt and is
unit-testable with fakes. The MainWindow supplies the real (Qt) collaborators + a
status-line callback and keeps only the thin view wiring.

A recording can also be added AFTERWARDS over time that has already passed (a
chart's right-click ▸ *Add recording at …*, the local API's ``record.add``):
``past_span`` is the rule for the span such an entry offers, ``add_closed`` makes
the same closed REC marker Stop leaves behind and finalises it the same way.
"""

from __future__ import annotations

import math
import os
import time

from .tag import RECORDING       # the Qt-free source (markers.py re-exports it but is Qt)

#: the comment an open REC marker carries until its export names its sources
OPEN_COMMENT = "recording…"

#: A recording added at a past moment spans this share of the visible time axis
#: from there (user request #17, 2026-12-14) — clamped to now, never in the future.
PAST_SPAN_SHARE = 0.10
#: ... and is not offered when the clamp to now leaves less than the last instant
#: before now: under a second, or 1 % of the visible time on a view under 100 s.
#: The moment is the live edge itself ("now"), not one that has passed.
PAST_MIN_S = 1.0
PAST_MIN_SHARE = 0.01
#: the visible time assumed where a view has no time axis (an event card): a
#: recording added there spans a tenth of it, one minute
DEFAULT_VISIBLE_S = 600.0
#: no recording starts before this (2000-01-01 UTC): no data is from then, and an
#: empty chart's default axis shows 1970 (a pre-1970 time also breaks Windows'
#: localtime, which names the run folder)
EARLIEST_T = 946684800.0
#: a recording added afterwards that is longer than this asks for a second OK:
#: its run bundle exports every channel's data over the span into the project's
#: reports, and the project's history keeps it
LONG_RECORDING_S = 3600.0

#: why ``past_span`` offers no recording at a moment
NOT_YET = "not recorded yet"
TOO_CLOSE = "too close to now"
TOO_EARLY = "no data from then"


def past_span(t, visible, now) -> tuple:
    """The span a recording added at the past moment ``t`` covers: from ``t`` over
    ``PAST_SPAN_SHARE`` of the ``visible`` time span (seconds; ``None``, zero or
    not finite: ``DEFAULT_VISIBLE_S``), the end clamped to ``now``.

    Returns ``(t0, t1, "")``, or ``(t0, t0, reason)`` when no recording can be made
    there: ``t`` is at or after ``now`` (``NOT_YET``); so close to it that the
    clamped span is shorter than ``PAST_MIN_S`` (or ``PAST_MIN_SHARE`` of a view
    under 100 s: ``TOO_CLOSE``); or before ``EARLIEST_T`` (``TOO_EARLY``). Never a
    zero-length or a future span."""
    t0, now = float(t), float(now)
    try:
        vis = float(visible) if visible is not None else 0.0
    except (TypeError, ValueError):
        vis = 0.0
    if not (math.isfinite(vis) and vis > 0):
        vis = DEFAULT_VISIBLE_S
    if not t0 < now:
        return t0, t0, NOT_YET
    if not t0 >= EARLIEST_T:
        return t0, t0, TOO_EARLY
    t1 = min(t0 + PAST_SPAN_SHARE * vis, now)
    if t1 - t0 < min(PAST_MIN_S, PAST_MIN_SHARE * vis):
        return t0, t0, TOO_CLOSE
    return t0, t1, ""


# a recording card's comment when its export at Stop failed (the data stays in the
# store): the card's ⬇ CSV then writes the bundle into the project again
# (RecordingController.export_again), as Stop would have; any export into the
# project's run folder clears it
EXPORT_FAILED_COMMENT = ("export failed — use ⬇ CSV on this card to save it to the "
                         "project again")


class RecordingController:
    def __init__(self, *, markers, resolver, store_writer, run_export, runs_dir,
                 export_sources, on_status=None, on_saved=None, commit=None,
                 now=time.time):
        self._markers = markers            # MarkerModel: add/get/update/all
        self._resolver = resolver          # tiered resolver (may be None = no store)
        self._store_writer = store_writer  # for a flush before export (may be None)
        self._run_export = run_export      # (dest, sources, t0, t1, *, flush, exclusive,
        #                                     on_ok, on_fail) — runs the export off-thread
        self._runs_dir = runs_dir          # () -> the active project's reports dir
        self._export_sources = export_sources   # () -> [source keys] to export
        self._on_status = on_status or (lambda msg, timeout=0: None)
        self._on_saved = on_saved or (lambda mid, dest, n: None)  # refresh UI on save
        self._commit = commit or (lambda msg: None)               # §8.2 boundary commit
        self._now = now
        self._open_mid = None              # the open REC marker id, or None
        self.last_closed_mid = None        # the marker id the last Stop closed (§9.3
        #                                    clip materialization keys off it)
        self._claimed: set = set()         # run folders handed to an export this
        #                                    session (it may not have made them yet)

    @property
    def recording(self) -> bool:
        return self._open_mid is not None

    @property
    def open_mid(self):
        return self._open_mid

    def toggle(self) -> str:
        """Start (open a REC marker) or Stop (close it + finalise+export). Returns
        'started' or 'stopped' so the view updates its Record button/label."""
        if self._open_mid is None:
            self._open_mid = self._markers.add(
                self._now(), kind=RECORDING, label="REC", comment=OPEN_COMMENT)
            self._on_status("● Recording — persisting to the store")
            return "started"
        mid, self._open_mid = self._open_mid, None
        m = self._markers.get(mid)
        t0 = m.t if m else self._now()
        t1 = self._now()
        self._markers.update(mid, t_end=t1)        # close the region
        self.last_closed_mid = mid
        self.finalize(mid, t0, t1)
        return "stopped"

    def close_open_marker(self):
        """Close the open REC marker (t_end=now) WITHOUT exporting — for app
        shutdown, where the store writer's stop() flush is the durability. Returns
        the mid, or None if not recording."""
        mid, self._open_mid = self._open_mid, None
        if mid is not None:
            self._markers.update(mid, t_end=self._now())
        return mid

    def add_closed(self, t0, t1, *, label="", comment="", severity="info",
                   color=None) -> str:
        """A recording over ``[t0, t1]``, time that has already passed: the same
        closed REC marker ■ Stop leaves behind — filed, stamped and published by
        the marker model like any recording — then finalised (exported as a run
        bundle) like one. Returns the marker id. Raises ``ValueError`` unless
        ``EARLIEST_T <= t0 < t1 <= now``: a recording made afterwards is never
        open, empty, in the future or from before there was data."""
        t0, t1 = float(t0), float(t1)
        if not (math.isfinite(t0) and math.isfinite(t1)) or not t0 < t1:
            raise ValueError("a recording's end must be after its start")
        if t0 < EARLIEST_T:
            raise ValueError("a recording cannot start before the year 2000")
        if t1 > self._now():
            raise ValueError("a recording's end cannot be in the future")
        mid = self._markers.add(t0, kind=RECORDING, label=label or "REC",
                                comment=comment, t_end=t1, severity=severity,
                                color=color)
        self.finalize(mid, t0, t1)
        return mid

    def _run_dest(self, t0) -> str:
        """The run folder for a recording starting at ``t0``: ``run_<start>``, or
        ``run_<start>_2``, ``_3``, … when that one exists or an export of this
        session already took it — two recordings that start in the same second
        (one added afterwards at an existing one's start) never share a bundle."""
        base = os.path.join(
            self._runs_dir(),
            "run_" + time.strftime("%Y-%m-%dT%H-%M-%S", time.localtime(t0)))
        dest, n = base, 1
        while dest in self._claimed or os.path.exists(dest):
            n += 1
            dest = f"{base}_{n}"
        self._claimed.add(dest)
        return dest

    def export_again(self, mid, on_fail=None) -> bool:
        """Redo the export Stop made, into the project's reports (its card's ⬇ CSV
        after that export failed): the run folder, the card's run_dir and comment
        and the boundary commit, as at Stop. `on_fail(msg)` is told a failure too.
        False when the recording is not closed (or unknown)."""
        m = self._markers.get(mid)
        if m is None or m.t_end is None or self._resolver is None:
            return False
        self.finalize(mid, m.t, m.t_end, on_fail=on_fail)
        return True

    def finalize(self, mid, t0, t1, on_fail=None) -> None:
        """Materialise the span [t0,t1] as a bundle via the export runner (off the
        GUI thread), into a run folder of its own (``_run_dest``). The durable Zarr
        store IS the crash-safe data, so a failed export never risks loss — the
        recording marker is kept either way. When the export lands the marker gets
        its ``run_dir``, and "N sources" as its comment unless it carries one the
        user wrote. `on_fail(msg)` (optional) is told a failure besides the status
        line; a failed export that left no folder frees its name, so the card's
        export_again writes the run folder Stop would have."""
        if self._resolver is None:
            return
        sources = self._export_sources()
        dest = self._run_dest(t0)

        def ok(man):
            n = len(man.get("sources", []))
            m = self._markers.get(mid)
            fields = {"run_dir": dest}
            # a placeholder (none, "recording…", or the failed export's mark, which
            # export_again redoes) becomes the count; a comment the user wrote stays
            if m is None or (getattr(m, "comment", "") or "") in (
                    "", OPEN_COMMENT, EXPORT_FAILED_COMMENT):
                fields["comment"] = f"{n} sources"
            self._markers.update(mid, **fields)
            self._on_saved(mid, dest, n)
            self._commit(f"Recorded {os.path.basename(dest)}")

        def fail(msg):
            # the card says so too (a status line is easy to miss): its placeholder
            # comment becomes the failure — the data is kept in the store either way
            m = self._markers.get(mid)
            if m is not None and (m.comment or "") in ("recording…", ""):
                self._markers.update(mid, comment=EXPORT_FAILED_COMMENT)
            if not os.path.exists(dest):          # it left nothing: free the name
                self._claimed.discard(dest)
            self._on_status(f"Recording kept; export failed: {msg}", 30000)
            if on_fail is not None:
                on_fail(msg)

        self._on_status("■ Saving recording in the background…", 4000)
        self._run_export(dest, sources, t0, t1, flush=True,
                         exclusive=f"export:{mid}", on_ok=ok, on_fail=fail)

    def recover_open(self) -> int:
        """A recording interrupted by a crash survives as an OPEN REC marker
        (t_end=None). Finalise each (t_end = the last data we have) + export.
        Returns how many were recovered."""
        open_recs = [m for m in self._markers.all()
                     if m.kind == RECORDING and m.t_end is None]
        for m in open_recs:
            t_end = self.last_data_time(m.t) or m.t
            self._markers.update(m.id, t_end=t_end)
            self.finalize(m.id, m.t, t_end)
        return len(open_recs)

    def last_data_time(self, t0):
        """Latest stored sample time in [t0, now] across the export sources (to
        finalise a crashed recording's end). None if nothing was stored."""
        if self._resolver is None:
            return None
        now = self._now()
        latest = None
        for key in self._export_sources():
            for a, b in self._resolver.coverage(key):
                if a <= now and b >= t0:
                    v = min(b, now)
                    latest = v if latest is None else max(latest, v)
        return latest
