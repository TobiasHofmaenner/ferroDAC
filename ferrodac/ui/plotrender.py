"""Off-screen plot render of a past window, without touching the shared timeline.

The recording plot export (Events 'Plots', doc /rec 'Export now') draws every plot
panel over a recording's span through the processors (derived curves, trace
displays), not just raw store reads. Parking the SHARED TimeContext did that, but it
also took the app off live, and processor-derived control is live-only (it pauses
while the timeline is not live), so an export could pause a control loop for as
long as it waited for its data. This renders from a PRIVATE TimeContext instead:

- detached copies of the plot panels (Dashboard.offscreen_copy), shown off-screen
  so they have real geometry and are never visible;
- private copies of the processors (Dashboard.processor_copies), fed the window's
  re-stream on a private bus. Their outputs are displayed only, never written to a
  device;
- a private ReplayController (its own bus and task key) re-streaming the window's
  trace and processor-input sources, and a private ChartFeed that draws the stored
  scalar curves from the window query and forwards traces and derived readings.

The live dashboard, the app's ChartFeed, the shared ReplayController and the shared
TimeContext are never touched. `ready()` reports when the window's draws and the
re-stream have landed; the caller then checks `missing()` (DESIGN §22 I-16: a
stretch the hub holds that a read could not serve, after its retries, fails the
export instead of writing an incomplete plot) and, past its deadline,
`still_loading()`, calls `prepare_export()`, exports `copies`, and calls `close()`.

The private re-stream reads STRICTLY (`_CheckedReplayReader`): a hub read that
fails is recorded instead of being read as "no data", and `missing()` names what
draws from it — a processor curve computed from it, a spectrum or waterfall of it —
so such a copy with a hole fails the export as a stored curve does. Past the
deadline `still_loading()` names those whose hub-only source the re-stream has not
read yet (a hung hub) as still loading.
"""

from __future__ import annotations

import logging

import numpy as np
from qtpy.QtCore import QCoreApplication, QEvent, QSize, Qt

from ..core.reading import Reading
from ..store.replay import ReplayController, TimeContext
from ._common import color_for
from .chartfeed import ChartFeed

log = logging.getLogger("ferrodac")

_FALLBACK_SIZE = QSize(800, 500)       # for a copy of a panel that was never laid out


class _CheckedReplayReader:
    """The private re-stream's reader (DESIGN §22 I-16): for a series only the hub
    holds, the resolver's reads through a CheckedExportReader, so a hub read that
    fails — or a hub coverage the hub did not give — is RECORDED (`failed`: [(key,
    (t0, t1), message)]) and read as nothing, never silently as "no data". A series
    this PC holds is read as before (its strict read would wait up to the bulk
    timeout on a hung hub's coverage for every source); the per-tick local reads and
    everything else are the resolver's own."""

    def __init__(self, resolver):
        from ..store.exportcheck import CheckedExportReader
        self._r = resolver
        self._checked = CheckedExportReader(resolver)
        self.failed: list = []
        self.done: set = set()        # hub-only series whose read returned or failed

    def __getattr__(self, name):
        return getattr(self._r, name)

    def _local(self, sid) -> bool:
        held = getattr(self._r, "holds_locally", None)
        return held is None or bool(held(sid))

    def local(self, sid) -> bool:
        """This PC holds `sid` (its re-stream read does not wait on the hub)."""
        return self._local(sid)

    def read_raw(self, sid, t0, t1, local_only: bool = False):
        if local_only or self._local(sid):
            return self._r.read_raw(sid, t0, t1, local_only=local_only)
        return self._read(self._checked.read_raw_strict, sid, t0, t1,
                          (np.empty(0), np.empty(0)))

    def read_raw_trace(self, sid, t0, t1, local_only: bool = False):
        if local_only or self._local(sid):
            return self._r.read_raw_trace(sid, t0, t1, local_only=local_only)
        return self._read(self._checked.read_raw_trace_strict, sid, t0, t1, [])

    def _read(self, read, sid, t0, t1, empty):
        from ..store.exportcheck import ExportIncomplete
        try:
            return read(sid, t0, t1)
        except ExportIncomplete as exc:              # recorded, then "nothing read"
            span = getattr(exc.__cause__, "span", None) or (float(t0), float(t1))
            self.failed.append((str(sid), (float(span[0]), float(span[1])), str(exc)))
            log.warning("plot export: %s", exc)
            return empty
        finally:
            self.done.add(str(sid))


class OffscreenPlotRender:
    """Off-screen copies of `panels`, drawn over [t0, t1] from a private timeline."""

    def __init__(self, dashboard, panels, t0: float, t1: float, *, resolver, reads,
                 runner=None, gui_pump=None, parent=None, prebuilt: bool = False,
                 sources=None, later=None):
        """``prebuilt=True``: ``panels`` are bare charts the caller built on the GUI
        thread for this render (a procedure's ``ctx.plot``, DESIGN §18.4) — they are
        rendered as they are (no copy, no processors) and deleted by ``close()``.
        ``sources`` (``() -> [keys]``) limits the private re-stream; the default is
        the dashboard's own replay sources. ``later`` (``(ms, fn)``, the app's
        QTimer.singleShot) retries a failed window read with the chart's backoff
        (DESIGN §22 I-14) before `missing()` reports it; None: no retry."""
        self._dashboard = dashboard
        self.window = (float(t0), float(t1))
        self.procs = {} if prebuilt else dashboard.processor_copies()
        self._failed: set = set()               # processor copies that raised (logged once)
        self.copies: list = []                  # [(original panel, off-screen copy)]
        self._drawn: dict = {}                  # id(copy) -> the keys it draws
        for p in panels:
            try:
                cp = p if prebuilt else dashboard.offscreen_copy(p, self.procs)
            except Exception:                    # noqa: BLE001 — one panel, not the export
                log.warning("plot export: panel %s could not be copied", p.panel_id,
                            exc_info=True)
                continue
            if parent is not None:
                cp.setParent(parent, Qt.Window)  # deleted with the window at the latest
            cp.setAttribute(Qt.WA_DontShowOnScreen, True)
            cp.setAttribute(Qt.WA_ShowWithoutActivating, True)
            size = p.size()                      # the on-screen aspect (height 0 keeps it)
            ok = not prebuilt and size.width() > 50 and size.height() > 50
            cp.resize(size if ok else _FALLBACK_SIZE)
            cp.show()                            # lays the plot out; never on screen
            self.copies.append((p, cp))
            try:                                 # what it draws (missing(), I-16)
                self._drawn[id(cp)] = (list(cp.curve_keys()) if prebuilt
                                       else dashboard.panel_source_keys(p))
            except Exception:                    # noqa: BLE001 — one panel
                log.debug("plot export: keys of %s not known", p.panel_id,
                          exc_info=True)
        self.tc = TimeContext(width=max(1e-3, self.window[1] - self.window[0]))
        # the re-stream reads strictly: a failed hub read is recorded (I-16)
        self._restream = _CheckedReplayReader(resolver)
        self.replay = ReplayController(
            None, resolver, self.tc,
            sources=sources if sources is not None else dashboard.replay_source_keys,
            on_reset=self._reset, reader=self._restream, runner=runner,
            gui_pump=gui_pump, exclusive="plot-render")
        # view_spec=False: the copies are framed by start() (zoom_time) and draw exactly
        # the recording's window — no margins, no bracketing (DESIGN §22 I-15 is the
        # interactive chart's)
        self.feed = ChartFeed(panels=self._panels, resolver=lambda: resolver,
                              reads=lambda: reads, time_context=lambda: self.tc,
                              replay=lambda: self.replay, view_spec=False, later=later)
        # processors first: their outputs join the bus in the same drain loop
        self.replay.bus.subscribe(self._run_processors)
        self.feed.attach(None, self.replay.bus, is_derived=dashboard.is_derived_key)

    def _panels(self) -> list:
        return [cp for _, cp in self.copies]

    def start(self) -> None:
        """Park the private timeline on the window, which re-streams and draws it,
        and frame each copy's time axis on it."""
        t0, t1 = self.window
        self.tc.park_window(t0, t1)              # → _reset (draws) + the re-stream load
        for cp in self._panels():
            try:
                cp.zoom_time(t0, t1)
            except Exception:                    # noqa: BLE001 — one panel
                log.debug("plot export: zoom failed", exc_info=True)

    def _reset(self) -> None:
        """The private replay's reset (what the app's replay reset does for the
        dashboard): clear the copies, set their time window, draw the window."""
        for cp in self._panels():
            try:
                cp.clear_history()
                cp.set_window(*self.tc.window)
            except Exception:                    # noqa: BLE001 — one panel
                log.debug("plot export: reset failed", exc_info=True)
        self.feed.reconcile(force=True)

    def _run_processors(self, batch) -> None:
        """Private-bus sink: feed each complete reading to the processor copies bound
        to it and publish their outputs back onto the private bus, where chained
        copies and the panel copies get them. Display only: no device write."""
        for r in batch:
            if getattr(r, "partial", False):     # trace preview frames
                continue
            for proc in self.procs.values():
                if proc.input_key != r.key:
                    continue
                try:
                    out = proc.process(r.value) or {}
                except Exception:                # noqa: BLE001 — a bad processor
                    if proc.id not in self._failed:
                        self._failed.add(proc.id)
                        log.warning("plot export: processor %s failed", proc.id,
                                    exc_info=True)
                    continue
                sigmas = out.get("_sigma") or {}
                for port in proc.outputs():
                    if port.key in out:
                        dev, _, src = port.key.partition("/")
                        self.replay.bus.publish(Reading(dev, src, r.t, out[port.key],
                                                        sigma=sigmas.get(port.key)))

    def ready(self) -> bool:
        """Every window draw has landed (or failed) and the re-stream has finished."""
        return self.feed.draws_pending() == 0 and not self.replay.loading

    def missing(self) -> list:
        """What the copies' reads could not serve (DESIGN §22 I-14/I-16): [(curve
        name, key, [(a, b), ...])], in copy order — a stored curve's window reads
        once their retries ran out (ChartFeed.failed_reads), and what a copy draws
        from the re-stream that could not read its source from the hub: a processor
        curve (named "<curve> (computed from <input>)"), a spectrum's or a
        waterfall's trace. Not empty: the export must fail, naming them, rather
        than write a plot that silently misses that data."""
        out = []
        for panel, key, spans in self.feed.failed_reads():
            name = panel.curve_name(key) if hasattr(panel, "curve_name") else key
            out.append((name, key, spans))
        failed: dict = {}
        for key, span, _msg in self._restream.failed:
            failed.setdefault(key, []).append(span)
        if failed:
            for name, key, src in self._restreamed():
                if src in failed:
                    out.append((name, key, failed[src]))
        return out

    def _restreamed(self) -> list:
        """[(name, key, source)] for each key a copy draws from the private
        re-stream: a chart's processor curve (``source`` its stored input, followed
        through a chain; named "<curve> (computed from <input>)", which is also its
        key here) and a key a spectrum or waterfall copy draws itself (its own
        source)."""
        out = []
        names = None
        for cp in self._panels():
            chart = hasattr(cp, "set_window_curve")
            owned = set(self.feed.owned_keys(cp)) if chart else set()
            for k in self._drawn.get(id(cp), ()):
                if k in owned:
                    continue                         # its window read: failed_reads()
                src = self._input_of(k)
                if src is not None:
                    name = cp.curve_name(k) if hasattr(cp, "curve_name") else k
                    label = f"{name} (computed from {src})"
                    out.append((label, label, src))
                elif not chart:                      # a trace it draws itself
                    if names is None:
                        try:
                            names = self._dashboard.source_names()
                        except Exception:            # noqa: BLE001 — keys then
                            names = {}
                    out.append((names.get(k, k), k, k))
        return out

    def _input_of(self, key):
        """The stored source a processor output `key` is computed from (following a
        chain of processors), or None for a key no processor copy outputs."""
        seen = set()
        while key not in seen:
            seen.add(key)
            proc = next((p for p in self.procs.values()
                         if any(port.key == key for port in p.outputs())), None)
            if proc is None:
                return None if len(seen) == 1 else key
            key = proc.input_key
        return None

    def still_loading(self) -> tuple:
        """What has not landed yet: ([(name, key)] of the stored curves whose window
        reads are in flight or due and of what a copy draws from the re-stream of a
        series only the hub holds that the re-stream has not read yet (a hung hub:
        it reads one series after another), whether a copy still waits for the
        re-stream — it runs and a copy draws from it: a processor output, a
        spectrum —, and whether any of it waits on the hub)."""
        names = []
        replayed = False
        hub = False
        local = self._restream.local
        for cp in self._panels():
            if not hasattr(cp, "set_window_curve"):
                replayed = True                      # a spectrum / waterfall copy
                continue
            owned = self.feed.owned_keys(cp)
            replayed = replayed or any(k not in owned for k in self._curve_keys(cp))
            for k in owned:
                st = self.feed.read_state(cp, k)
                if st["inflight"] or st["due"]:
                    names.append((cp.curve_name(k) if hasattr(cp, "curve_name") else k,
                                  k))
                    hub = hub or not local(k)
        loading = bool(self.replay.loading)
        if loading:
            for name, key, src in self._restreamed():
                if not local(src) and src not in self._restream.done:
                    names.append((name, key))
                    hub = True
        return names, bool(loading and replayed), hub

    @staticmethod
    def _curve_keys(cp) -> list:
        try:
            return list(cp.curve_keys())
        except Exception:                            # noqa: BLE001 — a copy torn down
            return []

    def prepare_export(self) -> None:
        """Draw what a throttle timer still holds, give spectrum copies the trend
        cursor lines, and hide recording-region overlays (clean figures)."""
        for orig, cp in self.copies:
            try:
                flush = getattr(cp, "flush_pending_draws", None)
                if flush is not None:
                    flush()
                if getattr(cp, "kind", "") in ("spectrum", "specwf"):
                    cp.set_cursors([
                        (c.id, c.name, c.mz, c.last_value, color_for(f"cur/{c.id}"))
                        for key in getattr(cp, "_curves", {})
                        for c in self.procs.values()
                        if getattr(c, "kind", "") == "cursor" and c.input_key == key])
                if hasattr(cp, "set_regions_visible"):
                    cp.set_regions_visible(False)
            except Exception:                    # noqa: BLE001 — export it as it is
                log.warning("plot export: could not finish drawing %s",
                            orig.panel_id, exc_info=True)

    def close(self) -> None:
        """Stop the private re-stream, drop the window draws still in flight, and
        delete the copies now, on the GUI thread. Safe to call twice.

        The copies must be finalised on the GUI thread: a copy holds Python-owned
        Qt objects (pyqtgraph's menus), and destroying those on a worker thread
        crashes Qt later. Nothing off the GUI thread holds a copy (ChartFeed's
        read callbacks hold panels weakly, and `copies` is emptied here), so the
        delete below releases them here and now."""
        self.replay.stop()
        self.feed.cancel_pending()
        copies, self.copies = self.copies, []
        for _, cp in copies:
            cp.hide()
            cp.deleteLater()
            QCoreApplication.sendPostedEvents(cp, QEvent.Type.DeferredDelete)
