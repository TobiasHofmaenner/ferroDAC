"""ferroDAC UI — an IDE-style dockable shell.

  - central : a dockable **workspace** of panels (charts / 7-seg / inputs).
  - left dock "Devices" : device management (hidden by default; toolbar button).
  - right dock "Sources" : one card per data-output Source of every active
    device, each with a "Route ▾" dropdown selecting which panel(s) it feeds.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import sys
import time
from dataclasses import replace
from typing import Any

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

from qtpy.QtCore import (QAbstractAnimation, QByteArray, QEvent, QPropertyAnimation,
                         QStandardPaths, Qt, QTimer, Signal)
from qtpy.QtGui import QColor, QIcon, QKeySequence, QPalette
from qtpy.QtWidgets import (
    QApplication,
    QDockWidget,
    QFileDialog,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QStyle,
)

from ..core import channelcolors
from ..core import arrangement as arr
from ..core import layoutsave, panelorder
from ..core.device import Status
from ..core.engine import Engine
from ..core.errors import report
from ..core.history import HistoryBuffer
from ..core.interaction import AnswerRefused
from ..core.layoutbase import (BASE_KEY, bench_label, last_held, read_base,
                               reopen_choice, safe_canonical, unique_layout_name)
from ..core.layoutbase import signature as layout_signature
from ..core.manager import DeviceManager
from ..core.markers import ORIGIN_DEVICE, RECORDING
from ..core.projects import ProjectManager, json_bytes, put_layout
from ..core.registry import load_builtin_drivers
from ..core.reserved import ReservedProjectError, is_reserved_project_id, lab_refusal
from ..core.sharedstate import CONFLICTS, Side
from ..core.tag import curated_device_ids
from ..datafolder import default_data_folder
from ._common import (LastingLine, app_settings, color_for, colors_to_fix, export_theme, fmt,
                      recording_refusal, your_name)
from .arrangement import Arranger
from .arrangement_actions import ArrangementActions, existing_layout
from .decide import ChangedChip, DecideChip
from .deciding import Deciding
from .hubclient import ConnectHubDialog, HubController
from .interactions import HubReasks, PendingInteractions, RequestsPanel, RequestToast
from .logview import LogPanel, QtLogHandler, SyncStatusWidget
from .panels import PANEL_TYPES
from .taglock import MENU_TEXT as LOCK_TAGS_TEXT
from .taglock import REFUSED_MS, UnlockedChip, lock_tip, tag_lock
from .syncnews import asked_at_save
from .tasks import run_task
from .windowfit import (SETTLE_POLL_MS, SETTLE_POLLS, UNMAXIMISE_SETTLE_S,
                        SqueezeScroll, fit_rect, unsqueezed_height)
from .workspace import (DOCK_EDITABLE, Dashboard, WorkspaceArea, mouse_is_up,
                        note_redocked, redock_batch, redock_floating)
# View widgets/dialogs live in docks.py; re-exported here so the shell
# (and existing imports/tests) can reach them unchanged.
from .docks import (   # noqa: F401,E501
    _origin_badge,
    _dur,
    SourceCard,
    DeviceCard,
    ConfigDialog,
    DevicesPanel,
    DeviceMetaDialog,
    BackupFolderDialog,
    DevicesWindow,
    CollapsibleGroup,
    SourcesPanel,
    SinkCard,
    SinksPanel,
    _SourceCurateDialog,
    _MarkerDialog,
    EventsPanel,
    _ROIEditor,
    ImageConfigDialog,
    CursorDialog,
    ProjectActions,
    ProjectNavigator,
    sink_units,
    sink_value_text,
)



def _editor_args(command: str, path: str) -> list:
    """argv for an external-editor command template. ``{file}`` (or ``{path}``) is
    replaced with the file path; with no placeholder the path is appended.
    ``'konsole -e nvim {file}'`` → ``['konsole','-e','nvim', path]``."""
    import shlex
    parts = shlex.split(command)
    if not parts:
        return []
    if "{file}" in command or "{path}" in command:
        return [a.replace("{file}", path).replace("{path}", path) for a in parts]
    return parts + [path]


def _extensions_root() -> str:
    """Where installed extensions live: ``<AppConfigLocation>/extensions``, or
    ``~/.ferrodac/extensions`` when Qt reports no config location. Shared by main()
    (the launch-time ExtensionManager) and MainWindow._ensure_ext_manager (the
    fallback when main() could not build one), so both use the same directory."""
    cfg = QStandardPaths.writableLocation(QStandardPaths.AppConfigLocation)
    return (os.path.join(cfg, "extensions") if cfg else
            os.path.join(os.path.expanduser("~"), ".ferrodac", "extensions"))


# The control API binds this port by default (stable address for a connector); overridable
# via FERRODAC_CONTROL_PORT / the 'control/port' setting, or set to 0 to force ephemeral. A
# busy default falls back to an OS-assigned port at start (still discoverable via connector.json).
DEFAULT_CONTROL_PORT = 8765

# A hub project opened before the hub delivered it (a restart restores before the hub
# link is up; a switch made offline) is opened again when its first record changed
# its bound layout — only when that record comes within this many seconds of the
# open (MainWindow._finish_open_on_delivery). A record that comes later (the hub was
# down) is left to the next reopen: the dashboard is not rebuilt under a bench that
# has been measuring for hours.
CATCH_UP_WINDOW_S = 120.0

# app_settings key of MainWindow._channel_looks, as JSON {device uuid: [source id, ...]}.
_CHANNEL_LOOKS = "devices/channel_looks"

# How long the status bar shows which devices an open left off, in all (LastingLine).
LEFT_OFF_MS = 15000
# …and which question a save has raised.
QUESTION_MS = 15000

# A copy of a dashboard as _keep_working_aside names it, wherever it lies now.
_KEPT_COPY = re.compile(r"\.working-\d{8}T\d{6}Z(-\d+)?\.json$")


def _missing_text(missing) -> str:
    """The plot export's failure (DESIGN §22 I-16), naming each curve and the spans
    the hub did not deliver; "" when nothing is missing."""
    if not missing:
        return ""
    from .chartcomplete import span_text
    parts = []
    for name, key, spans in missing:
        where = ", ".join(span_text(a, b) for a, b in spans[:3])
        if len(spans) > 3:
            where += f" and {len(spans) - 3} more"
        label = name if name == key else f"{name} ({key})"
        parts.append(f"{label} for {where}")
    return ("could not read " + "; ".join(parts) + " from the hub, so no plot was "
            "written. Try again when the hub answers.")


def kept_y_text(titles) -> str:
    """The open's line about charts that show a Y range kept from last time on this
    bench (DESIGN §8.5.2, Q-A4), so a curve outside that range is not taken for
    missing data; "" for none."""
    names = ", ".join(f"“{t}”" for t in titles)
    if not names:
        return ""
    if len(titles) == 1:
        return (f"Chart {names} shows the Y range you set last time; the A in its "
                "lower-left corner fits it to the data again.")
    return (f"Charts {names} show the Y range you set last time; the A in a chart's "
            "lower-left corner fits it to the data again.")


def _loading_text(names, computing: bool, timeout_s: float, hub: bool = True) -> str:
    """The plot export's failure when its deadline passed with data still on its way
    (DESIGN §22 I-16): the curves still loading ([(name, key)]), and the curves drawn
    from the replay when `computing`; "" when nothing is. `hub`: some of it waits on
    the hub (else the window is still being read or computed here)."""
    what = [name if name == key else f"{name} ({key})" for name, key in names]
    if computing:
        what.append("the curves drawn from the replayed data (processor outputs, "
                    "spectra)")
    if not what:
        return ""
    advice = ("Try again when the hub answers." if hub else
              "This PC was still reading or computing the window; try a shorter "
              "window.")
    return (f"{', '.join(what)} still loading after {timeout_s:g} s, so no plot was "
            f"written. {advice}")


def _switched_on(path: str, ids: list, off: bool) -> list:
    """``MainWindow._procedures_switched_on`` while nothing runs procedures."""
    from ..procedures.runner import RunLog
    return RunLog(path).switched_on(ids, off)


# --------------------------------------------------------------------------- #
#  Main window — dockable shell
# --------------------------------------------------------------------------- #
class MainWindow(QMainWindow):
    # a pairing request arrives on the API server thread → hop to the GUI to pop the
    # approval dialog (external control surface).
    _pairing_request = Signal(object)
    _active_layout_v = None              # (backs _active_layout_path)

    @property
    def _active_layout_path(self):
        """The open named layout's file, None when none is open: the autosave target
        (a layout behaves like a live document). Setting it names the layout in the
        window title and refreshes the arrangement chip (DESIGN §8.5.6, §8.5.10)."""
        return self._active_layout_v

    @_active_layout_path.setter
    def _active_layout_path(self, path) -> None:
        self._active_layout_v = path
        self._update_window_title()
        acts = getattr(self, "_arr_actions", None)
        if acts is not None:
            acts.refresh_soon()

    def __init__(self, manager: DeviceManager, engine: Engine, parent=None,
                 restore_last: bool = True, extensions=None, app_dir=None):
        super().__init__(parent)
        # the data root (store, projects, tags, session); None = <Documents>/ferroDAC.
        # Set first: the store below is the first _app_dir() caller.
        self._app_dir_override = os.fspath(app_dir) if app_dir is not None else None
        self.manager = manager
        self.engine = engine
        self._restore_last = restore_last
        self._extensions = extensions      # ExtensionManager (the Extensions dialog uses it)
        self.setWindowTitle("ferroDAC")
        self.resize(1320, 840)
        self._dialogs: dict[str, ConfigDialog] = {}
        self._cv_dialogs: dict[str, ImageConfigDialog] = {}

        self.workspace = WorkspaceArea()
        self.setCentralWidget(self.workspace)

        # data plane: always-on hot history. Built BEFORE the dashboard so the
        # dashboard can render through the replay playback bus. The durable
        # StoreWriter (Zarr) is the crash-safe write path; a "recording" is just
        # a marked span over it, auto-exported on Stop (no separate capture file).
        self.history = HistoryBuffer()
        engine.subscribe(self.history.feed, thread="worker", mode="lossless",
                         name="history")
        # user-triggered waits run as background Tasks (park/scrub, exports, …)
        # so the GUI never freezes (DESIGN §21.3); the GuiBridge marshals worker
        # chunks back to the GUI thread for painting.
        from .tasks import GuiBridge, TaskRunner, set_default_runner
        self._tasks = TaskRunner(self)
        set_default_runner(self._tasks)    # reachable by dialogs deep in the tree
        from .gitqueue import GitOpQueue
        self._git_ops = GitOpQueue(self._tasks)   # project git: off the GUI thread,
        #                                           one op at a time per repo
        self._gui_bridge = GuiBridge(self)

        # durable store: persist EVERYTHING continuously (§7.4) so data survives a
        # restart and a span can be recorded retroactively. Degrades to the RAM
        # ring if zarr/disk is unavailable — never silently: store_error keeps the
        # reason, a permanent red status-bar label says so from construction, and
        # main() raises one critical dialog per launch (alert_store_disabled).
        self.store_writer = None
        self.store_error = None          # why the durable store is disabled; None = up
        self._store_alerted = False      # alert_store_disabled() already shown
        self._video_store = None         # §9.3 ambient video segment store
        self._video_capture = None       # the rotation service
        self.resolver = None
        self.reads = None                  # async resolver facade (§21.3)
        self._prefetch_cache = None        # local hub-fill cache tier (§12.1)
        self._prefetcher = None            # PlaybackPrefetcher (started on hub connect)
        self._prefetch_redraw_pending = False   # coalesce prefetch-fill chart redraws
        self.time_context = None
        self.replay = None
        self._plot_render = None           # the in-flight off-screen plot render (one)
        self._render_queue: list = []      # renders waiting behind it (FIFO, §18.4)
        # historic-catalog resolve cache — must exist BEFORE the Dashboard is
        # constructed (its _rebuild_device_ports walks _historic_sources on a
        # store that already holds sources). A provenance edit marks it STALE
        # (old entries keep serving so ports never vanish) and the off-thread
        # warm replaces them — clearing it outright forced a cold re-resolve.
        self._srcinfo_cache: dict = {}
        self._srcinfo_stale = False
        self._srcinfo_warming = False
        manager.provenance_changed.connect(self._mark_srcinfo_stale)
        # a failed device op (write / option / connect …): already throttled and
        # logged by the manager, emitted on the GUI thread → the status bar
        manager.device_op_failed.connect(self._on_device_op_failed)
        try:
            from ..store import (RamTier, ReadService, ReplayController,
                                 Resolver, StoreWriter, TimeContext, ZarrStore)
            os.makedirs(self._app_dir(), exist_ok=True)
            store = ZarrStore(os.path.join(self._app_dir(), "store.zarr"))
            self.store_writer = StoreWriter(store)
            self.store_writer.attach(engine)
            # freeze device provenance ALONGSIDE the data: push the merged snapshot
            # (descriptor + user metadata) whenever the active set changes.
            manager.active_changed.connect(self._push_device_records)
            manager.provenance_changed.connect(self._push_device_records)  # σ re-declare
            self._push_device_records()
            # the read path: one query() over the live RAM ring + the durable store
            self.resolver = Resolver([RamTier(self.history), store])
            # a local hub-fill cache sits between the store and the (future) hub tier:
            # the playback prefetcher pulls hub history into it so GUI-thread reads
            # stay local (§12.1). Always present; empty until a hub connects.
            from ..store import PrefetchCache
            self._prefetch_cache = PrefetchCache()
            self.resolver.set_prefetch(self._prefetch_cache)
            # every UI-initiated read (Timeline coverage tick + preview queries)
            # goes through here → a worker pool, off the paint thread, with a
            # coverage TTL cache + supersession (§21.3). Results marshal back via
            # the GuiBridge (queued → GUI thread).
            self.reads = ReadService(self.resolver, deliver=self._gui_bridge.post)
            # replay spine (DESIGN §7.4): one head + a playback Bus the whole
            # dashboard renders through. Following-now → the live engine passes
            # straight through (≡ today); parked → re-stream history (W2). W1
            # wires the pass-through and verifies it's behaviour-identical.
            self.time_context = TimeContext()
            # Start in GROW mode anchored at app launch: the window is
            # [launch, live] and grows — so charts and the time-axis waterfall
            # show the whole session by default (not a sliding tail). Drag the
            # back edge / hit Slide to change it.
            self.time_context.grow = True
            self.time_context.anchor = self.time_context.head
            self.replay = ReplayController(
                engine, store, self.time_context,
                # §22 step 4: the re-stream serves ANALYSIS — the bound
                # processors' stored inputs plus traces (scalar curves are
                # query-drawn); with neither, park/scrub re-streams nothing.
                sources=lambda: self.dashboard.replay_source_keys(),
                on_reset=self._replay_reset,
                on_progress=self._replay_progress,
                reader=self.resolver,        # replay full-res via RAM+store+hub tier
                runner=self._tasks,          # park/scrub off the GUI thread (§21.3)
                gui_pump=self._gui_bridge.post_and_wait,
                # a play-step's newly-entered slice reaches charts via the owner
                on_advance=lambda a, b: self.chart_feed.advance(a, b),
            )
        except Exception as exc:                       # noqa: BLE001
            logging.getLogger("ferrodac").warning("durable store disabled: %s", exc)
            self.store_error = f"{type(exc).__name__}: {exc}"
            self._store_disabled_label = QLabel("⚠ Durable store disabled — RAM only")
            self._store_disabled_label.setStyleSheet(
                "color: #ff5c5c; font-weight: bold; padding: 0 6px;")
            self._store_disabled_label.setToolTip(
                "Data is recorded into memory only and is lost when the app closes.\n"
                f"{self.store_error}")
            self.statusBar().addPermanentWidget(self._store_disabled_label)

        # §7.4 disk honesty: while the writer sits below its free-space floor (store/
        # retention.py) a red label says so; polled every 2 s from the writer's stats.
        self._store_low_label = QLabel("⚠ Store paused — disk low")
        self._store_low_label.setStyleSheet(
            "color: #ff5c5c; font-weight: bold; padding: 0 6px;")
        self._store_low_label.hide()
        self.statusBar().addPermanentWidget(self._store_low_label)
        self._store_health_timer = QTimer(self)
        self._store_health_timer.setInterval(2000)
        self._store_health_timer.timeout.connect(self._refresh_store_health)
        if self.store_writer is not None:
            self._store_health_timer.start()

        # the single owner of chart curve-buffer writes (DESIGN §22 I-6, step 1):
        # every store-query draw goes through it. Accessors late-bind because the
        # dashboard is constructed just below and the data plane may be degraded.
        from .chartfeed import ChartFeed
        self.chart_feed = ChartFeed(
            panels=lambda: self.dashboard.panels(),
            resolver=lambda: self.resolver,
            reads=lambda: self.reads,
            time_context=lambda: self.time_context,
            replay=lambda: self.replay,
            # a failed chart read is retried with backoff on the GUI thread (§22 I-14)
            later=lambda ms, fn: QTimer.singleShot(ms, fn),
            # a route backfill's dtype evidence while the hub catalog is not in yet
            # (the source port: the live descriptor / historic catalog), and where a
            # source is routed (recheck_dtypes backfills only routes still in place)
            port_dtype=lambda k: getattr(self.dashboard.source_port(k), "dtype", None),
            routed=lambda k: self.dashboard.routed(k),
        )
        # §22 I-16: each parked chart — and a live one whose X the user holds (a zoom
        # or pan) — says whether all its data is in (a badge under its time axis and
        # the status-bar summary), checked against the hub's and the local store's
        # coverage; the 500 ms live tick drives its periodic pass
        from .chartcomplete import ChartCompleteness
        self.chart_complete = ChartCompleteness(
            self.chart_feed, resolver=lambda: self.resolver, reads=lambda: self.reads,
            time_context=lambda: self.time_context,
            panels=lambda: self.dashboard.panels(),
            hub_configured=self._hub_configured)

        # the dashboard renders through the replay playback bus when available,
        # else straight off the engine (data plane disabled) — identical live.
        data_bus = self.replay.bus if self.replay is not None else engine
        self.dashboard = Dashboard(
            self.workspace, engine, manager, data_bus=data_bus,
            historic_sources=self._historic_sources,
            historic_devices=self._historic_devices, asset_tag=self._asset_tag,
            # a source routed onto a chart backfills from its recorded history (#8)
            on_display=self.chart_feed.backfill_route,
            # heavy processors run off-GUI while live, inline while parked (§21.3)
            is_live=(lambda: self.time_context.following)
            if self.time_context is not None else None)
        # the panel arrangement as fractions, held on screen by a Keeper per area
        # (DESIGN §8.5.3); a gesture saves this bench's record of it (§8.5.4)
        self._arranger = Arranger(self.dashboard, self.workspace, self)
        self._arr_store = None                # the active project's ArrangementStore
        self._window_restored = False         # the last open restored the window chrome
        self._arrangement_timer = QTimer(self)
        self._arrangement_timer.setSingleShot(True)
        self._arrangement_timer.setInterval(1500)
        self._arrangement_timer.timeout.connect(self._save_arrangement)
        self._arranger.changed.connect(self._schedule_arrangement_save)
        # §22 steps 3+4: panels are fed through ChartFeed's single forwarding point —
        # raw live tail from the ENGINE bus (LIVE mode only), derived readings and
        # traces from the playback bus. Raw historic scalars never reach a panel.
        self.chart_feed.attach(engine,
                               self.replay.bus if self.replay is not None else None,
                               is_derived=lambda k: self.dashboard.is_derived_key(k))
        self.dashboard.add_first_chart()
        # Uncertainty bands (DESIGN §19.0): charts get a σ provider — reconstruct over the
        # window, with the per-source model timeline CACHED so a live redraw is pure numpy
        # and never reads the store lock on the hot path. The cache follows the store's
        # change-log, on a slow tick: a model gets there only with its device's next
        # flushed reading, so one read again as soon as the device re-declares it
        # (provenance_changed) would be the OLD model, cached for good (2026-12-23).
        self._sigma_timelines: dict = {}
        self._sigma_log_seen = 0            # store_writer.device_log_writes at that read
        # Gap breaks (DESIGN §7.4): charts break the drawn curve at a recorded-data gap
        # via a coverage provider. resolver.coverage takes the store lock, and this is
        # consulted on the per-batch draw path, so cache it — invalidated on the same
        # slow tick as σ (coverage grows as data records) and on every park/scrub reset.
        self._coverage_cache: dict = {}
        self._coverage_stale: dict = {}     # last-known coverage per key — served while a
        #                                     miss refreshes async (never cleared: stale
        #                                     gap-breaks beat a network stall on the draw)
        self._sigma_refresh = QTimer(self)
        self._sigma_refresh.setInterval(2000)
        # never a blind clear: it made every band redraw re-read the store —
        # model_timeline takes the store lock, and the draw path must never queue
        # behind a writer/sync hold (same class as the sources() stall).
        self._sigma_refresh.timeout.connect(self._refresh_sigma_timelines)
        self._sigma_refresh.timeout.connect(self._coverage_cache.clear)
        self._sigma_refresh.timeout.connect(self._refresh_dirty_sinks)
        self._sigma_refresh.start()
        self.dashboard.set_sigma_provider(self._chart_sigma)
        self.dashboard.set_gap_provider(self._chart_coverage)
        self.dashboard.set_media_provider(self._resolve_media)   # photo tile (§9)
        self.dashboard.set_snapshot_handler(lambda key: self._snap([key]))
        self.dashboard.set_tag_handler(self._add_tag_at)     # chart menu: Add tag at …
        self.dashboard.set_recording_handler(self._add_recording_at)  # … Add recording at …
        # §9.3 ambient video: a segment store next to store.zarr + a rotation
        # service gated by each camera's mode + record state + a disk floor.
        try:
            from ..core.videostore import VideoStore
            from .videocapture import VideoCaptureService
            self._video_store = VideoStore(os.path.join(self._app_dir(), "video"))
            self._video_capture = VideoCaptureService(
                self._video_store,
                devices=self.manager.active_devices,
                is_recording=lambda: (self._recording.recording
                                      if getattr(self, "_recording", None) else False),
                now=time.time,
                on_status=lambda msg, timeout=0: self.statusBar().showMessage(
                    msg, timeout))
            self._video_capture.start()
            self.manager.active_changed.connect(self._video_capture.reconcile)
            self.dashboard.markers.tag_changed.connect(self._rematerialize_clips_for)
        except Exception:                            # noqa: BLE001 — video is optional
            logging.getLogger("ferrodac").warning(
                "ambient video unavailable", exc_info=True)
        self.dashboard.on_chart_zoom = self.chart_feed.on_chart_zoom   # zoom → re-query (Fix B)

        # recording lifecycle (start/stop span → auto-export, crash recovery) lives
        # in a Qt-free, testable controller; the shell supplies the collaborators.
        from ..core.recording import RecordingController
        self._recording = RecordingController(
            markers=self.dashboard.markers, resolver=self.resolver,
            store_writer=self.store_writer, run_export=self._run_recording_export,
            runs_dir=self._runs_dir, export_sources=self.dashboard.export_sources,
            on_status=lambda msg, timeout=0: self.statusBar().showMessage(msg, timeout),
            on_saved=self._on_recording_saved, commit=self._commit_project)

        # networking: publish to / consume from a hub (optional, needs grpcio)
        self.hub = HubController(
            self.dashboard, engine, manager, self,
            store=self.store_writer.store if self.store_writer is not None else None,
            resolver=self.resolver, video_store=self._video_store,
            reads=self.reads)   # hub read tier's bg coverage refreshes ride it (§21.4)
        # All three fire from hub worker threads (gRPC / sync) — force
        # QueuedConnection so the slots run on the GUI thread (see hubclient).
        # A bound method (not a lambda) gives the queued call an explicit
        # GUI-thread receiver, so showMessage's QTimer is never started off-thread.
        self.hub.status.connect(self._on_hub_status, Qt.QueuedConnection)
        # the hub catalog landed: a waterfall restored before it gets its history,
        # and a Timeline track drawn as a line before it is redrawn as a spectrum
        self.hub.catalog_changed.connect(self._on_hub_catalog)
        # an edit the hub did not keep (superseded / collided / refused): emitted on
        # the GUI thread by the hub controller, held longer than a status line
        self.hub.records_refused.connect(self._on_records_refused)
        self.hub.notice.connect(self._on_hub_notice, Qt.ConnectionType.QueuedConnection)
        # hub link + store-sync read-out in the status bar, and a recoloured Hub
        # button when connected (the sync runs headlessly in the background).
        self.sync_status = SyncStatusWidget()
        # left of it, so that it stays where it is when they come and go: what there is to
        # decide, and whether the open layout has changed since it was opened (``Deciding``)
        self.signs = DecideChip(self), ChangedChip(self)
        for w in (*reversed(self.signs), self.sync_status):
            self.statusBar().addPermanentWidget(w)
        self.sync_status.not_kept_opened.connect(self._show_log)
        self.hub.sync_status.connect(self.sync_status.set_state, Qt.QueuedConnection)
        self.hub.connection_changed.connect(self._on_hub_connection,
                                            Qt.QueuedConnection)
        self.hub.link_state.connect(self._on_hub_link, Qt.QueuedConnection)
        # interaction §7.3 hub relay: a viewer surfaces + answers device prompts raised on
        # the owning agent. All four fire from hub worker threads → QueuedConnection.
        self._remote_prompt_ids: set = set()   # hub-injected prompts — the agent owns their tag
        # answers relayed to an owning agent, awaiting their RespondPrompt Ack:
        # id -> Prompt, so a no-Ack failure can put the card back (nothing heard it)
        self._inflight_remote_answers: dict = {}
        self.hub.remote_prompt_opened.connect(self._on_remote_prompt_opened, Qt.QueuedConnection)
        self.hub.remote_prompt_closed.connect(self._on_remote_prompt_closed, Qt.QueuedConnection)
        self.hub.agent_prompt_answered.connect(self._on_agent_prompt_answered, Qt.QueuedConnection)
        self.hub.remote_prompt_answer_acked.connect(self._on_remote_prompt_ack, Qt.QueuedConnection)

        # working-LAYOUT autosave (per-project working.json) — layout only now
        self._active_layout_path = None    # a named layout open → autosave to it too
        # the dashboard's layout CONTENT (_canonical_layout) as last loaded or written
        # to the open named layout: a HUB project's autosave rewrites and republishes
        # the shared layout only when it differs (None = unknown → it counts as changed)
        self._layout_baseline = None
        # (path, _canonical_layout) of the layout file this dashboard last loaded from
        # or wrote to: an autosave may rewrite that file while it still holds it. For
        # the open named layout it is the BASE the working session notes
        # (core.layoutbase): a reopen tells a colleague's change from this bench's
        self._layout_on_disk = None
        # …and what colleagues have made of that file since: (that _layout_on_disk, the
        # file's content). A layout that was renamed is found again by it
        self._layout_filed = (None, None)
        # whether this bench WROTE _layout_on_disk's content there (False: loaded it);
        # noted with the base, so a reopen keeps this bench's own change aside when a
        # colleague's later publish replaced it (core.layoutbase.reopen_choice)
        self._layout_wrote = False
        # …and not all that was written here is there any more: a colleague's version has
        # replaced it, or put it back. The next open keeps this bench's version aside
        self._layout_put_back = False
        # what the dashboard held when it last met the open layout's file: a save writes
        # what was changed since then (core.layoutsave). Its content is _layout_baseline,
        # which alone is known (None here) after a version up to 1.4.6 wrote the session
        self._seen: "layoutsave.Seen | None" = None
        self._save_again = False           # the last save met a file that kept changing
        # the open named layout whose record could not be published (bump_hub raised:
        # project.json locked): the next autosave publishes it again
        self._publish_pending = None
        # a hub project's working.json that could not be read, nor kept aside, when
        # it was opened: left untouched until the next open (_open_unreadable_session)
        self._working_hold = None
        self._layout_notice = ""           # which layout a (re)open shows, and why
        self._left_off_notice = ""         # …which of its devices were not switched on
        self._view_notice = ""             # …which charts show a Y range kept from last time
        self._view_key = False             # the store record whose view the open restored
        self._publish_after_restore = False   # a change found at the startup restore
        # (pid, layout path, content key, monotonic time, gestures, wall time) of a
        # hub project opened before the hub delivered it in this session: its first
        # record may finish the open (_finish_open_on_delivery); the one a catch-up
        # waits on
        self._open_before_delivery = None
        self._catch_up_waiting = None
        # the shared arrangement (DESIGN §8.5.4-§8.5.6, PR 14b): the status line an
        # open leaves about the arrangement it shows; the arrangement gestures made
        # so far (the catch-up runs only when none was made since the open); while
        # a catch-up reopens, a key stamped after the open is not adopted
        self._arr_notice = ""
        self._gestures = 0
        self._arr_not_after = None
        self._arr_session = None           # the working session being reopened
        self._arr_session_mine = None      # (stem) its arrangement becomes `local`
        self._arr_fallback_stem = None     # an open restored a blob the 1.4.2 way
        self._arr_shared_form = False      # write new layouts as shared (Share project)
        # layout writes that wait for a running sync of their project: {pid: [fn]}
        self._after_sync: dict = {}
        self._autosave_on = False
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(1500)
        self._autosave_timer.timeout.connect(self._do_autosave)
        self.dashboard.ports_changed.connect(self._schedule_autosave)
        # the channels a dashboard shows get their colour fixed in the project
        # (_pin_channel_colours), a moment after the routes settle
        self._colour_pin_timer = QTimer(self)
        self._colour_pin_timer.setSingleShot(True)
        self._colour_pin_timer.setInterval(2000)
        self._colour_pin_timer.timeout.connect(self._pin_channel_colours)
        self.dashboard.ports_changed.connect(self._schedule_colour_pins)
        # a chart's Y zoom or a waterfall's colour range the user changed: kept on
        # this bench with the working session (the store's `view`, DESIGN §8.5.2)
        self.dashboard.on_view_changed = self._schedule_autosave
        # a device the USER adds → its channels join the active project's curated lens
        # (so a curated project doesn't silently hide a device you just plugged in)
        self.manager.device_added.connect(self._curate_new_device)
        # …and so do the channels a device gains later (a gauge plugged into its controller)
        self._looks: dict | None = None              # _channel_looks, read on first use
        self.manager.active_changed.connect(self._curate_new_channels)
        # a hub device THIS client asked to onboard → auto-curate it too (the remote twin
        # of device_added). Not every hub device that appears: the catalog snapshot on
        # connect lists every bench's devices, and curating them all would undo the
        # curation (and let every bench's events past the Events device lens).
        self.hub.remote_device_added.connect(self._curate_remote_device)
        # a device raising a tag (alarm / event / gas-detected) → the shared TagStore
        # (DESIGN §7.3). Emitted from the device's poll thread, so marshal to the GUI.
        self.manager.device_tag.connect(self._on_device_tag, Qt.QueuedConnection)
        # a device raising an operator REQUEST (core.interaction) → the shared
        # PendingInteractions store, which the inbox / toast / control surface all
        # answer through (first-responder-wins). Also from the device's poll/reader
        # thread → QueuedConnection. On resolve we auto-emit a provenance tag.
        self.interactions = PendingInteractions(self)
        # AGENT (G12): a refused hub answer re-asks our prompt on the hub under a new id,
        # paced; it also knows those ids, so our own viewer stream's echo of them is not
        # taken for another bench's prompt (see _on_agent_prompt_answered)
        self._hub_reasks = HubReasks(
            self.interactions,
            lambda pid, text, by: self.hub.reissue_prompt(pid, text, by), self)
        self.manager.device_prompt.connect(self._on_device_prompt, Qt.QueuedConnection)
        self.manager.device_prompt_withdrawn.connect(
            self._on_device_prompt_withdrawn, Qt.QueuedConnection)
        self.manager.device_removed.connect(self._on_device_removed)
        # the device lens matches a tag to its device by either of the device's ids
        # (uuid / instance_id): rebuild it when the set of active devices changes
        self.manager.active_changed.connect(self._on_active_devices_for_tag_lens)
        # a session restore REMEMBERED saved sink values (it never writes them) → tell the
        # operator once, after the restore's own status message (see _note_saved_outputs)
        self._saved_notice_ids: list = []
        self.manager.saved_outputs_pending.connect(self._note_saved_outputs)
        self.manager.devices_left_off.connect(self._note_devices_left_off)
        # (a message that is longer than the bar can be read there: it is one line, and cut)
        self.statusBar().messageChanged.connect(lambda m: self.statusBar().setToolTip(m))
        # the two lines that other messages must not hide: an instrument is off, and a save
        # has raised a question, which stands nowhere else but in the log
        self._left_off_line = LastingLine(self.statusBar())
        self._question_line = LastingLine(self.statusBar())
        self.manager.device_added.connect(self._left_off_acted_on)
        self.interactions.added.connect(self._on_prompt_added)
        self.interactions.resolved.connect(self._on_prompt_resolved)
        self.interactions.refused.connect(self._on_prompt_refused)
        self._requests_toast = RequestToast(self.interactions, self._device_name_for, self)
        # project git history (DESIGN §8.2): boundary commits are immediate; doc edits
        # debounce through this timer so a burst of edits → one "settled" commit.
        self._commit_timer = QTimer(self)
        self._commit_timer.setSingleShot(True)
        self._commit_timer.setInterval(15000)
        self._commit_timer.timeout.connect(self._do_scheduled_commit)
        self._pending_commit_msg = "Edited documents"
        self._pending_share: dict = {}      # pid -> local path: push its history once the
        #                                     hub provisions a repo (git_remote arrives)
        # tags are GLOBAL — autosaved to tags.json on any change (own debounce)
        self._tags_file = None             # DurableJson for tags.json (made on first use:
        #                                    .bak after a clean load, quarantine, fsync)
        self._tags_save_warned = False     # a failed save logs once per session
        self._tags_problem = None          # the load problem reported to the user
        self._lab_notice = ""              # the remembered Lab was not opened: said once
        self._tag_save_timer = QTimer(self)
        self._tag_save_timer.setSingleShot(True)
        self._tag_save_timer.setInterval(1000)
        self._tag_save_timer.timeout.connect(self._save_global_tags)
        self.dashboard.markers.changed.connect(self._schedule_tag_save)
        # the tag VIEW (hidden tags and groups, the 'All projects' and 'Only curated
        # devices' lenses) is a per-machine preference: tag_view.json, debounced like
        # the catalog, never synced
        self._tag_view_timer = QTimer(self)
        self._tag_view_timer.setSingleShot(True)
        self._tag_view_timer.setInterval(1000)
        self._tag_view_timer.timeout.connect(self._save_tag_view)
        self.dashboard.markers.view_changed.connect(self._tag_view_timer.start)

        self._sources_show_all = False
        self.sources_panel = SourcesPanel(manager, self.dashboard,
                                          on_curate=self._curate_sources,
                                          on_lens=self._set_source_lens_all,
                                          on_config=self._open_source_config,
                                          on_settings=self._open_source_settings,
                                          hub_waiting=self.hub.catalog_pending)
        # the hub's channel list asked for, in, or failed: the empty Sources panel
        # says it waits for the hub's list (a hung hub left it saying "No sources")
        self.hub.catalog_state.connect(self.sources_panel.refresh)
        # Every tool dock's content sits in a SqueezeScroll (ui/windowfit.py): the dock
        # goes down to its title bar and about one row, and scrolls below its content's
        # minimum, so the window fits a laptop screen however the docks are arranged
        # (stacked, their minimums add up). The Player is one row already, and the Docs
        # view a header row over a web view that scrolls itself: they stay as they are.
        self.sources_dock = QDockWidget("Sources", self)
        self.sources_dock.setObjectName("SourcesDock")
        self.sources_dock.setWidget(SqueezeScroll(self.sources_panel))
        self.sources_dock.setMinimumWidth(280)
        self.addDockWidget(Qt.RightDockWidgetArea, self.sources_dock)

        self.sinks_panel = SinksPanel(manager, self.dashboard,
                                      on_cv=self._open_cv_config,
                                      on_peaks=self._open_peaks_config)
        self.sinks_dock = QDockWidget("Sinks", self)
        self.sinks_dock.setObjectName("SinksDock")
        self.sinks_dock.setWidget(SqueezeScroll(self.sinks_panel))
        self.sinks_dock.setMinimumWidth(280)
        self.addDockWidget(Qt.RightDockWidgetArea, self.sinks_dock)
        self._tags_show_all = False
        self._tags_curated_only = True      # the device lens: on unless the user unticks it
        self._tag_lens_aliases: frozenset = frozenset()  # (uuid, instance_id) it was built on
        self.events_panel = EventsPanel(
            self.dashboard.markers, self.dashboard.clock,
            on_zoom=self._zoom_recording, on_export_csv=self._export_recording_csv,
            on_export_plots=self._export_plots, on_lens=self._set_tag_lens_all,
            on_device_lens=self._set_tag_curated_only,
            on_jump=self._jump_to_tag, on_open_media=self._open_media_tag,
            media_resolver=self._resolve_media, names_provider=self._tag_device_names,
            on_add_tag=self._add_tag_at,
            projects_provider=lambda: [(p.id, p.name)
                                       for p in self._project_mgr.projects()]
            if getattr(self, "_project_mgr", None) else [])
        self.events_panel.on_add_recording = self._add_recording_at   # card ▸ Add recording
        self.dashboard.device_labels_changed.connect(self.events_panel.refresh_names)
        self.events_dock = QDockWidget("Events", self)
        self.events_dock.setObjectName("EventsDock")
        self.events_dock.setWidget(SqueezeScroll(self.events_panel))
        self.events_dock.setMinimumWidth(280)
        self.addDockWidget(Qt.RightDockWidgetArea, self.events_dock)

        # Requests: the operator inbox for device→app→device prompts (core.interaction).
        # A persistent list with a pending badge; each row's answer controls are
        # auto-generated from the prompt's kind. The dock title carries the live count.
        self.requests_panel = RequestsPanel(self.interactions, self._device_name_for)
        self.requests_dock = QDockWidget("Requests", self)
        self.requests_dock.setObjectName("RequestsDock")
        self.requests_dock.setWidget(SqueezeScroll(self.requests_panel))
        self.requests_dock.setMinimumWidth(280)
        self.addDockWidget(Qt.RightDockWidgetArea, self.requests_dock)
        self.interactions.changed.connect(self._refresh_requests_badge)

        # Docs: an in-app markdown/LaTeX view of the project's README/notes. The
        # QtWebEngine view is created LAZILY (on first show) so launch + the UI
        # tests don't spin up Chromium, and the app still runs if WebEngine is
        # absent. The .md file is truth — edit it in your own editor too.
        self._docs_view = None
        self._docs_unavailable = False
        self.docs_dock = QDockWidget("Docs", self)
        self.docs_dock.setObjectName("DocsDock")
        self.docs_dock.setMinimumWidth(320)
        self.addDockWidget(Qt.RightDockWidgetArea, self.docs_dock)
        self.docs_dock.visibilityChanged.connect(self._on_docs_visible)

        self.tabifyDockWidget(self.sources_dock, self.sinks_dock)
        self.tabifyDockWidget(self.sinks_dock, self.events_dock)
        self.tabifyDockWidget(self.events_dock, self.requests_dock)
        self.tabifyDockWidget(self.requests_dock, self.docs_dock)
        self.docs_dock.setVisible(False)
        self.sources_dock.raise_()

        self._devices_win = None        # the Devices manager opens as a window (below)

        # projects: a curation overlay over the global catalog (the active project
        # owns the working layout; Phase 2 adds the tag lens).
        self._setup_projects()
        # ONE OneNote-style tree for the whole left side: projects (notebooks) →
        # the active one's Layouts/Channels/Recordings/Docs/Bookmarks (sections) →
        # items (pages). A view over the unchanged ProjectManager/Project model.
        self.navigator = ProjectNavigator(self._project_mgr, ProjectActions(
            active_layout=lambda: self._active_layout_path,
            hub_enabled=lambda: self.hub.connected,
            activate=self._switch_project, create_local=self._add_project,
            create_hub=self._add_project_hub, reveal=self._reveal_project,
            share=self._share_project, clone=self._clone_hub_project,
            open_layout=self._open_from_navigator, reveal_path=self._reveal_path,
            curate=self._curate_sources, add_layout=self._on_add_layout,
            add_doc=self._add_doc, add_bookmark=self._add_bookmark,
            jump_window=self._jump_to_window, remove_bookmark=self._remove_bookmark,
            open_doc=self._open_doc, edit=self._navigator_edit,
            label_for=self._source_label,
            arrangement_menu=lambda menu: self._arr_actions.populate(menu)))
        self.navigator_dock = QDockWidget("Workspace", self)
        self.navigator_dock.setObjectName("NavigatorDock")
        self.navigator_dock.setWidget(SqueezeScroll(self.navigator))
        self.navigator_dock.setMinimumWidth(240)
        self.addDockWidget(Qt.LeftDockWidgetArea, self.navigator_dock)
        self._setup_procedures()             # §18.4: before any layout restore
        self._setup_sample_ui()        # the chooser, navigator Samples, filter names

        # transport player: control the shared replay head from the main window
        # (without opening the Timeline). The app owns the clock heartbeat below
        # so the Timeline and the player never double-drive it.
        if self.time_context is not None:
            from .player import PlayerBar
            self.player = PlayerBar(self.time_context)
            self.player_dock = QDockWidget("Player", self)
            self.player_dock.setObjectName("PlayerDock")
            self.player_dock.setWidget(self.player)
            self.addDockWidget(Qt.BottomDockWidgetArea, self.player_dock)
            # the single clock heartbeat: advance the head while following and
            # walk it while playing — owned here so live/play work without the
            # Timeline and the two views never double-drive the clock.
            self._play_wall = None
            self._tc_live_timer = QTimer(self)
            self._tc_live_timer.timeout.connect(self._tc_live_tick)
            self._tc_live_timer.start(500)
            self._tc_play_timer = QTimer(self)
            self._tc_play_timer.timeout.connect(self._tc_play_tick)
            self._tc_play_timer.start(50)
            # a slim progress bar in the status bar for the (possibly slow) full-
            # res slice load on a scrub/park — so a big load reads as "loading",
            # not "frozen".
            self._load_bar = QProgressBar()
            self._load_bar.setMaximumWidth(220)
            self._load_bar.setFormat("loading %p%")
            self._load_bar.setVisible(False)
            self.statusBar().addPermanentWidget(self._load_bar)
            # §22 I-16: "All chart data loaded" / "Loading chart data NN %" /
            # "N charts incomplete — click to retry"; hidden while live (unless a
            # chart's X is held: a zoom or pan into the history under the tail)
            from .chartstatus import ChartDataStatus
            self._chart_data_status = ChartDataStatus()
            self._chart_data_status.on_retry = lambda: self.chart_complete.retry()
            self.chart_complete.on_summary = self._chart_data_status.set_summary
            self.statusBar().addPermanentWidget(self._chart_data_status)
        # the what/why/ETA/cancel readout for every background Task (§21.3)
        from .tasks import TaskStatusWidget
        self.statusBar().addPermanentWidget(TaskStatusWidget(self._tasks, self))

        # in-app log viewer: a QtLogHandler on the root logger forwards every
        # record (incl. worker-thread ones, e.g. the sync runner) here.
        self._log_handler = QtLogHandler()
        self.log_panel = LogPanel(self._log_handler)
        logging.getLogger().addHandler(self._log_handler)
        self.log_dock = QDockWidget("Log", self)
        self.log_dock.setObjectName("LogDock")
        self.log_dock.setWidget(SqueezeScroll(self.log_panel))
        self.addDockWidget(Qt.BottomDockWidgetArea, self.log_dock)
        if getattr(self, "player_dock", None) is not None:
            self.tabifyDockWidget(self.player_dock, self.log_dock)
            self.player_dock.raise_()
        else:
            self.log_dock.setVisible(False)
        self._pin_outer_docks()              # every dock is in place: none may float
        # a dock the user places (drag, split, tab) comes up whole where there is room,
        # not squeezed to its SqueezeScroll minimum (_unsqueeze_docks)
        self._restoring_state = False
        self._unsqueeze_waits = 0
        self._unsqueeze_timer = QTimer(self)
        self._unsqueeze_timer.setSingleShot(True)
        self._unsqueeze_timer.setInterval(0)
        self._unsqueeze_timer.timeout.connect(self._unsqueeze_docks)
        for dock in self._outer_docks():
            dock.dockLocationChanged.connect(self._dock_placed)

        self._build_menus()

        self.engine.tick.connect(self._on_tick)
        self.statusBar().showMessage(
            "Scanning for devices…  ·  open “Devices” to add one"
        )
        self.manager.start()
        self._restore_python_devices()       # rehydrate user-authored Python devices
        self._setup_control_api()
        if self._restore_last:
            self._init_session_persistence()    # restores markers, then recovers
            # the clock starts LIVE (sessions do not persist it): a finished campaign
            # as the last-active project lands on its data instead (DESIGN §8.3)
            self._land_at_open(self._project_mgr.active)
        if self._lab_notice:                    # queued AFTER the session restore, so
            QTimer.singleShot(0, self, self._show_lab_notice)   # its "Loaded …" is not last

    def _show_tag_lock(self, locked: bool) -> None:
        """View ▸ Lock tags shows the tag lock's state."""
        self.lock_tags_action.setChecked(bool(locked))
        self.lock_tags_action.setToolTip(lock_tip(locked))

    def _tag_drag_refused(self, message: str) -> None:
        """A drag on a tag the lock holds: one line in the status bar — and in full
        screen, where that bar is hidden, the same line in a pill over the panels."""
        self.statusBar().showMessage(message, REFUSED_MS)
        if self._fullscreen is None:
            return
        self._show_fs_note(message, REFUSED_MS)

    def _show_fs_note(self, message: str, ms: int, *, color: str = "#ffa94d") -> None:
        """A line in a pill over the panels for ``ms`` (full screen hides the
        status bar): a tag drag the lock refused, or an arrangement that now differs
        from the shared one (DESIGN §8.5.6). A new line restarts the clock."""
        note = self._fs_note
        if note is None:
            note = self._fs_note = QLabel(self.workspace)
            note.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            self._fs_note_timer = QTimer(self)
            self._fs_note_timer.setSingleShot(True)
            self._fs_note_timer.timeout.connect(note.hide)
        note.setStyleSheet(
            f"background:#1f2733; color:{color}; border:1px solid #3a4454;"
            " border-radius:12px; padding:6px 14px; font-size:12px;")
        note.setText(message)
        note.adjustSize()
        note.show()
        note.raise_()
        self._place_fullscreen_note()
        self._fs_note_timer.start(ms)

    def _place_fullscreen_note(self) -> None:
        """The full-screen refusal pill: centred, low over the panels (near where
        the status bar would be), clear of a bottom chart's time-axis labels."""
        note = self._fs_note
        if note is not None and note.isVisible():
            ws = self.workspace
            note.move(max(0, (ws.width() - note.width()) // 2),
                      max(0, ws.height() - note.height() - 40))

    def _build_menus(self):
        filemenu = self.menuBar().addMenu("&File")
        filemenu.addAction("Export CSV…", self._on_export)
        filemenu.addSeparator()
        filemenu.addAction("Add Layout…", self._on_add_layout)
        filemenu.addAction("Open Layout…", self._on_open)
        filemenu.addSeparator()
        filemenu.addAction("Back up project…", self._backup_project)
        filemenu.addAction("Set hub backup folder…", self._set_hub_backup_folder)
        filemenu.addSeparator()
        filemenu.addAction("Manage video storage…", self._open_video_cleanup)
        filemenu.addAction("Manage data storage…", self._open_store_cleanup)
        filemenu.addAction("Download project copy…", self._download_project_copy)

        projmenu = self.menuBar().addMenu("&Project")
        projmenu.addAction("Checkpoint…", self._checkpoint)
        projmenu.addAction("History…", self._open_history)
        projmenu.addAction("Changes to decide…", lambda: self._deciding.open_window())
        projmenu.addAction("Your name…", self._set_your_name)
        projmenu.addAction("Campaign…", self._edit_campaign)   # the span (DESIGN §8.3)

        view = self.menuBar().addMenu("&View")
        view.addAction(self.navigator_dock.toggleViewAction())
        view.addAction("Devices…", self._open_devices)
        view.addAction(self.sources_dock.toggleViewAction())
        view.addAction(self.sinks_dock.toggleViewAction())
        view.addAction(self.events_dock.toggleViewAction())
        view.addAction(self.requests_dock.toggleViewAction())
        if getattr(self, "procedures_dock", None) is not None:
            view.addAction(self.procedures_dock.toggleViewAction())
        view.addAction(self.docs_dock.toggleViewAction())
        if getattr(self, "player_dock", None) is not None:
            view.addAction(self.player_dock.toggleViewAction())
        view.addAction(self.log_dock.toggleViewAction())
        view.addSeparator()
        # Common time axis: pan/zoom on one chart moves them all (Option B). OFF =
        # each chart's X is independent — resizing every chart at once is brutal
        # on a busy layout, and each broadcast invalidates every sibling's
        # downsample cache. Persisted across sessions.
        self.xlink_action = view.addAction("Link time axes")
        self.xlink_action.setCheckable(True)
        _xlink = app_settings().value("view/xlink", "true") == "true"
        self.xlink_action.setChecked(_xlink)
        self.dashboard.x_link_enabled = _xlink

        def _set_xlink(on):
            self.dashboard.x_link_enabled = on
            app_settings().setValue("view/xlink", "true" if on else "false")
        self.xlink_action.toggled.connect(_set_xlink)
        # The tag lock (user request #18): on (the default), no tag or recording can be
        # dragged in any view. Per machine (app settings), never synced; the Events dock
        # and the charts' right-click menus switch the same lock.
        lock = tag_lock()
        self.lock_tags_action = view.addAction(LOCK_TAGS_TEXT)
        self.lock_tags_action.setCheckable(True)
        self.lock_tags_action.triggered.connect(lock.set_locked)
        view.setToolTipsVisible(True)               # the lock's (only explicit tips show)
        lock.changed.connect(self._show_tag_lock)
        lock.refused.connect(self._tag_drag_refused)
        self._fs_note = None                        # the refusal pill in full screen
        self._show_tag_lock(lock.locked())
        # while UNLOCKED (remembered across restarts) a chip keeps it in sight; a
        # click on it locks again
        self.tag_lock_chip = UnlockedChip(self)
        self.statusBar().addPermanentWidget(self.tag_lock_chip)
        # this bench's panel arrangement against the open layout's shared one: the
        # chip, View ▸ Arrangement and the three actions (DESIGN §8.5.6)
        self._arr_actions = ArrangementActions(self)
        self.statusBar().addPermanentWidget(self._arr_actions.chip)
        self._arranger.fitted.connect(self._arr_actions.refresh_soon)   # panels changed
        view.addSeparator()
        self.edit_action = view.addAction("Edit layout")
        self.edit_action.setCheckable(True)
        self.edit_action.setChecked(False)          # start in locked layout
        self.edit_action.toggled.connect(self.dashboard.set_edit_mode)
        self.edit_action.toggled.connect(self._arranger.set_edit_mode)
        self.edit_action.toggled.connect(self._lock_chrome)
        self._lock_chrome(False)                    # Player/Log start locked too
        self.arrangement_menu = view.addMenu("Arrangement")
        self.arrangement_menu.setToolTipsVisible(True)
        self.arrangement_menu.aboutToShow.connect(
            lambda: self._arr_actions.populate(self.arrangement_menu))
        self._arr_actions.populate(self.arrangement_menu)
        # every toggle also docks again a dock a lost drag left floating (next turn)
        self.edit_action.toggled.connect(
            lambda _on: QTimer.singleShot(0, self, self._redock_strays))
        # Full-screen workspace: only the panels, on the whole screen (F11; Esc leaves) —
        # the dashboard on the lab monitor. The shortcuts live on the WINDOW (addAction),
        # so they work while the menu bar and toolbar are hidden; Ctrl+E keeps the
        # layout editable in there.
        self.edit_action.setShortcut(QKeySequence("Ctrl+E"))
        self.addAction(self.edit_action)
        self._fullscreen = None                     # the stashed chrome while it is on
        self._fs_hint = None
        self.fullscreen_action = view.addAction("Full-screen workspace")
        self.fullscreen_action.setCheckable(True)
        self.fullscreen_action.setShortcut(QKeySequence("F11"))
        self.fullscreen_action.setStatusTip(
            "Only the panels, on the whole screen — Esc or F11 brings everything back")
        self.fullscreen_action.toggled.connect(self._set_fullscreen)
        self.addAction(self.fullscreen_action)
        self._fs_escape = self.addAction("Leave full screen", QKeySequence("Escape"))
        self._fs_escape.setShortcutContext(Qt.ShortcutContext.WindowShortcut)
        self._fs_escape.setEnabled(False)           # Esc means nothing outside full screen
        self._fs_escape.triggered.connect(lambda: self.fullscreen_action.setChecked(False))
        view.addAction("Export defaults…", self.dashboard.configure_export_default)
        view.addSeparator()
        view.addAction("Benchmark…", self._open_benchmark)   # measure the real paths

        add = self.menuBar().addMenu("&Add")
        for kind, (label, _cls) in PANEL_TYPES.items():
            act = add.addAction(f"Add {label}")
            act.triggered.connect(lambda _=False, k=kind: self._add_panel(k))
        add.addSeparator()
        procmenu = add.addMenu("Processor")
        from ..analysis import PROCESSOR_TYPES
        for pkind, pcls in sorted(PROCESSOR_TYPES.items(),
                                  key=lambda kc: getattr(kc[1], "label", kc[0]).lower()):
            procmenu.addAction(getattr(pcls, "label", pkind),
                               lambda _=False, k=pkind: self._add_processor(k))

        netmenu = self.menuBar().addMenu("&Cloud")
        self.hub_action = netmenu.addAction("ferroDAC Cloud…", self._open_hub)
        netmenu.addAction("External Control…", self._open_connections)
        netmenu.addAction("Connect a phone…", self._connect_phone)
        netmenu.addAction("Add Python device…", self._add_python_device)

        extmenu = self.menuBar().addMenu("E&xtensions")
        extmenu.addAction("Manage extensions…", self._open_extensions)

        tb = self.addToolBar("Main")
        self.main_toolbar = tb
        tb.setObjectName("MainToolBar")
        tb.setMovable(False)
        tb.addAction("🔌 Devices", self._open_devices)
        tb.addSeparator()
        self.record_action = tb.addAction("● Record", self._toggle_record)
        tb.addAction("＋ Tag", self._add_tag)
        tb.addAction("📷 Photo", self._take_photo)
        tb.addAction("🕑 Timeline", self._open_timeline)
        tb.addAction("📄 Docs", self._open_docs)
        tb.addSeparator()
        tb.addAction(self.hub_action)
        # the layout's buttons, right of the Cloud (user request 2026-12-17): Edit
        # layout, then the arrangement's Share / Save as new layout / Reset, in sight
        # (they were a right-click or a menu away), greyed while they do not apply
        tb.addSeparator()
        tb.addAction(self.edit_action)
        self._arr_actions.add_to_toolbar(tb)

    def _timeline_sources(self) -> dict:
        """{key: device-qualified name} for the Timeline: the dashboard's LIVE sources
        (derived excluded) unioned with the HISTORIC catalog (local store + hub),
        which now carries the device name so historic channels read 'ch1 · Sim Gauge
        A', not a bare 'ch1'. Live wins on key collision."""
        from ..core.sourceid import compose_label
        names = dict(self.dashboard.source_names())          # live, derived already filtered
        for key, channel, device, _u, _dt in self._historic_sources():
            names.setdefault(key, compose_label(
                channel, device, self.dashboard.device_qual(key.split("/", 1)[0])))
        return names

    def _open_benchmark(self):
        """Open the in-app benchmark (measures the real data-plane + render paths)."""
        from .benchmark import BenchmarkDialog
        if getattr(self, "_bench_dlg", None) is None:
            self._bench_dlg = BenchmarkDialog(self)
            self._bench_dlg.finished.connect(
                lambda *_: setattr(self, "_bench_dlg", None))
        self._bench_dlg.show()
        self._bench_dlg.raise_()
        self._bench_dlg.activateWindow()

    def _open_timeline(self):
        if self.resolver is None or self.time_context is None:
            self.statusBar().showMessage("Durable store unavailable — timeline disabled", 6000)
            return
        if getattr(self, "_timeline_win", None) is None:
            from .timeline import TimelineWindow
            win = TimelineWindow(self.resolver, self.store_writer.store,
                                 self.time_context, self,
                                 names=self._timeline_sources(),
                                 sources_fn=self._timeline_sources,
                                 tails_fn=self.dashboard.label_tails,
                                 lens_fn=self._curated_source_keys,
                                 reads=self.reads,
                                 markers=self.dashboard.markers,
                                 video_store=self._video_store)
            win.destroyed.connect(lambda: setattr(self, "_timeline_win", None))
            win.on_add_tag = self._add_tag_at          # right-click ▸ Add tag at …
            win.on_add_recording = self._add_recording_at   # … ▸ Add recording at …
            # a track's dtype evidence while the hub has not named the source (the
            # source port: the live descriptor, the historic catalog)
            win.port_dtype = lambda k: getattr(self.dashboard.source_port(k),
                                               "dtype", None)
            self._timeline_win = win
        # scrub-to-preview backfill: a hub-only instant pulls its segment (§9.3 ph3)
        self._timeline_win.set_video_backfill(self.hub.video_backfill)
        self._timeline_win.set_pin_handler(self._pin_window)   # §12.1 pin-to-local
        self._timeline_win.set_campaign(self._campaign())      # §8.3 the span band
        self._timeline_win.show()
        self._timeline_win.raise_()
        self._timeline_win.activateWindow()

    def _open_devices(self):
        """The Devices manager (Available + Active, add/remove/configure) as a window."""
        if getattr(self, "_devices_win", None) is None:
            win = DevicesWindow(self.manager, self._open_config,
                                hub=getattr(self, "hub", None),
                                interactions=self.interactions, parent=self,
                                dashboard=self.dashboard)
            win.destroyed.connect(lambda: setattr(self, "_devices_win", None))
            self._devices_win = win
        self._devices_win.show()
        self._devices_win.raise_()
        self._devices_win.activateWindow()

    # -- docs (in-app markdown/LaTeX view; the .md file is truth) -------------
    def _open_docs(self) -> None:
        self.docs_dock.setVisible(True)
        self.docs_dock.raise_()          # → visibilityChanged → lazy-create the view

    def _on_docs_visible(self, visible: bool) -> None:
        if visible and self._docs_view is None and not self._docs_unavailable:
            self._ensure_docs_view()

    def _ensure_docs_view(self) -> None:
        try:
            from .docs import DocView
        except Exception as exc:         # noqa: BLE001 — QtWebEngine not installed
            self._docs_unavailable = True
            ph = QLabel("Document view needs QtWebEngine.\n\nInstall:\n"
                        "python3-pyside6.qtwebenginewidgets")
            ph.setAlignment(Qt.AlignCenter)
            ph.setWordWrap(True)
            ph.setStyleSheet("color:#7f8a99; padding:24px;")
            ph.setToolTip(str(exc))
            self.docs_dock.setWidget(SqueezeScroll(ph))   # four lines + padding
            return
        from .docs import DocServices
        self._docs_view = DocView(DocServices(
            edit=self._open_doc_external, configure=self._configure_editor,
            list_recordings=self._list_recordings,
            export_recording=self._export_recording_for_doc,
            list_recording_exports=self._list_recording_exports,
            list_processors=self._list_processors,
            processor_source=self._processor_source,
            device_table=self._device_journal_markdown,
            run_meta=self._run_meta_markdown,
            list_cameras=self._doc_list_cameras,
            camera_shot=self._doc_camera_shot,
            list_media=self._doc_list_media,
            asset_missing=self._doc_asset_missing,
            saved=lambda: self._schedule_project_commit("Edited documents")))
        self.docs_dock.setWidget(self._docs_view)
        self._open_active_doc()

    def _open_doc_external(self, path: str) -> None:
        """Open `path` in the user's CONFIGURED editor command (e.g.
        ``konsole -e nvim {file}``) — run directly, no OS app-chooser. Falls back to
        the OS default when no command is set."""
        if path.lower().endswith((".py", ".pyw")):     # never the OS "open" verb:
            self._open_code_file(path)                 # Windows would RUN the file
            return
        cmd = app_settings().value("editor/command", "", type=str) or ""
        if cmd.strip():
            import subprocess
            try:
                subprocess.Popen(_editor_args(cmd, path), start_new_session=True)
                return
            except Exception as exc:                   # noqa: BLE001
                self.statusBar().showMessage(f"Editor command failed: {exc}", 7000)
        self._reveal_path(path)                        # OS default (the .md handler)

    @staticmethod
    def _code_editor_argvs(path: str, cmd: str, env=None, platform=None,
                           which=shutil.which) -> list:
        """The editors to try, in order, for a code file (a procedure ``.py``): the
        configured editor command, then a plain text editor — notepad.exe on
        Windows, ``open -t`` on macOS, else $VISUAL / $EDITOR, then xdg-open (which
        maps text/x-python to a text editor). Never the OS "open" verb for the file
        itself: on Windows that RUNS a .py with the system Python, outside the
        per-file trust gate."""
        import shlex
        import sys
        env = os.environ if env is None else env
        platform = sys.platform if platform is None else platform
        out = []
        if cmd.strip():
            out.append(_editor_args(cmd, path))
        if platform == "win32":
            out.append(["notepad.exe", path])
        elif platform == "darwin":
            out.append(["open", "-t", path])
        else:
            for var in ("VISUAL", "EDITOR"):
                ed = (env.get(var) or "").strip()
                if ed:
                    try:
                        out.append(shlex.split(ed) + [path])
                    except ValueError:         # silent-ok: an unparsable $EDITOR
                        continue               # is skipped; the next one is tried
            if which("xdg-open"):
                out.append(["xdg-open", path])
        return [a for a in out if a]

    def _open_code_file(self, path: str) -> None:
        """Open a code file in an editor (see ``_code_editor_argvs``); when none
        starts, show its folder and say how to set an editor command."""
        import subprocess
        cmd = str(app_settings().value("editor/command", "", type=str) or "")
        for argv in self._code_editor_argvs(path, cmd):
            try:
                subprocess.Popen(argv, start_new_session=True)
                return
            except (OSError, ValueError) as exc:
                logging.getLogger("ferrodac").info("editor %s did not start: %s",
                                                   argv[0], exc)
        self._reveal_path(os.path.dirname(path))
        self.statusBar().showMessage(
            f"No editor started for {os.path.basename(path)} — its folder is shown. "
            "Set an editor command (the ⚙ beside ↗ Open externally in the Docs "
            "view) to open procedure files directly.", 12000)

    def _configure_editor(self) -> None:
        s = app_settings()
        cur = s.value("editor/command", "", type=str) or ""
        text, ok = QInputDialog.getText(
            self, "External editor command",
            "Command to open a file (use {file} for the path; blank = OS default).\n"
            "e.g.   konsole -e nvim {file}",
            text=cur)
        if ok:
            s.setValue("editor/command", text.strip())
            self.statusBar().showMessage(
                f"External editor: {text.strip() or 'OS default'}", 5000)

    def _add_panel(self, kind: str) -> None:
        """Add a dashboard panel (the &Add menu). A new Document panel opens on the
        active project's README by default — same starting point as the Docs dock."""
        pid = self.dashboard.add_panel(kind)
        if kind == "doc":
            panel = self.dashboard.panel(pid)
            self._wire_doc_panels()
            readme = self._active_readme()
            if panel is not None and readme:
                panel.open(readme)

    def _add_processor(self, kind: str) -> None:
        """Add menu ▸ Processor ▸ <kind> — add a processor as a blank routable node.
        Route a source into its input (in the Sources panel), then route its outputs."""
        from ..analysis import PROCESSOR_TYPES
        self.dashboard.add_processor(kind)              # blank — bound by routing
        label = getattr(PROCESSOR_TYPES.get(kind), "label", kind)
        self.statusBar().showMessage(
            f"Added {label} — in Sources, route a source into its input, then route "
            "its outputs onward.", 9000)

    def _wire_doc_panels(self) -> None:
        """Give every Document panel's editor the /rec macro services. Doc panels are
        created generically (Add menu / layout restore), so they can't receive the
        callbacks at construction — wire them here (idempotent)."""
        for panel in self.dashboard.panels():
            if hasattr(panel, "set_doc_macros"):
                panel.set_doc_macros(self._list_recordings,
                                     self._export_recording_for_doc,
                                     self._list_recording_exports,
                                     self._list_processors,
                                     self._processor_source,
                                     self._device_journal_markdown,
                                     self._run_meta_markdown,
                                     self._doc_list_cameras,
                                     self._doc_camera_shot,
                                     self._doc_list_media)

    def _doc_asset_missing(self, src: str) -> None:
        """A document could not load a relative image: in a hub project the file may
        still be on its way from the machine that made it — sync (DESIGN §8.2)."""
        mgr = getattr(self, "_project_mgr", None)
        sync = getattr(self, "_project_sync", None)
        if mgr is not None and mgr.active is not None and sync is not None:
            sync.asset_missing(mgr.active.id, src)

    def _doc_views(self) -> list:
        """Every live document view: the Documents dock's and the Document panels'."""
        views = [self._docs_view] if getattr(self, "_docs_view", None) is not None else []
        for panel in self.dashboard.panels():
            v = getattr(panel, "_view", None)
            if v is not None and hasattr(v, "assets_changed"):
                views.append(v)
        return views

    def _on_project_synced(self, pid: str, files: list) -> None:
        """A sync brought other machines' commits into project ``pid``: show them, and
        let the hub have what its record does not say yet. A pulled project.json is
        read into the project first: the rest shows, and publishes, what it says."""
        self._hub_records.synced(pid, files)
        if "project.json" in files:
            self._project_mgr.reread_meta(pid)
        self._refresh_explorer()
        self._on_project_files(pid, files)

    def _procedures_switched_on(self, path: str, ids: list, off: bool, *why: str) -> list:
        """Which of the procedures ``ids`` of the project at ``path`` are switched on on this
        PC; ``off``: and no more from now on. For a sync, on its worker, and for a choice."""
        host = getattr(self, "procedures", None)
        if host is not None:
            return host.runner.switched_on(path, ids, off, *why)
        return _switched_on(path, ids, off)         # at the start, before there are any

    def _on_project_files(self, pid: str, files: list) -> None:
        """Colleagues' changes are in ``files`` of project ``pid``, by git or from the
        hub's record: when it is the active one, refresh what shows its files — the
        title, an open History dialog (it shows that project only), the documents'
        images (a plot that was a broken picture a moment ago appears) and the procedure
        instances when theirs changed. (The navigator is refreshed by the caller, or
        with the hub's list: _on_hub_projects_changed.)"""
        mgr = self._project_mgr
        if mgr.active is None or mgr.active.id != pid:
            return
        self._deciding.look()
        if "project.json" in files:                   # its name, its campaign
            self._update_project_title()
        rel = self._open_layout_file(pid)
        if rel in files:
            held = self._read_session_data(os.path.join(mgr.active.path, rel)) or {}
            now = self._canonical_layout(held.get("layout"))
            if now is not None:                       # (None: it is gone)
                self._layout_filed = (self._layout_on_disk, now)
        acts = getattr(self, "_arr_actions", None)
        if acts is not None:                          # a Share that arrived by git:
            acts.on_arrival(pid)                      # the chip (shown at the next open)
        if getattr(self, "_history_dialog", None) is not None:
            self._history_dialog.refresh()           # it shows the active project only
        for view in self._doc_views():
            view.assets_changed()
        if "source_names.json" in files:              # a collaborator renamed channels
            self._apply_source_names()
        if channelcolors.FILE_NAME in files:          # …or recoloured them
            self._apply_source_colours()
        if "sources.json" in files:                   # …or curated: Sources + Events
            self._follow_curation()                   # follow it
        if (any(f.startswith("procedures/") for f in files)
                and getattr(self, "procedures", None) is not None):
            self.procedures.set_project(mgr.active)

    def _on_change_put_back(self, pid: str, rel: str) -> None:
        """A record has put back a change made here in the layout file ``rel`` of project
        ``pid``. This bench's version of that layout is kept beside the project when it is
        opened the next time (core.layoutsave.may_be_missing). Until then the working session
        of a project that is not open now has it, so it is noted there."""
        active = self._project_mgr.active
        if active is not None and active.id == pid:
            self._layout_put_back = self._layout_put_back or rel == self._open_layout_file(pid)
            return
        p = self._project_mgr.get(pid)
        data = self._read_session_data(p.working_path) if p is not None else None
        note = data.get(BASE_KEY) if data is not None else None
        if (p is None or data is None or not isinstance(note, dict) or note.get("missing")
                or rel != f"layouts/{note.get('layout')}.json"):
            return
        try:
            self._put_working(p.working_path, {**data, BASE_KEY: {**note, "missing": True}})
        except OSError:
            report(logging.getLogger("ferrodac"), "working session", key=p.working_path)

    def _active_readme(self) -> str | None:
        """The active project's README.md path, bootstrapping a starter if missing."""
        p = self._project_mgr.active
        return p.ensure_readme() if p is not None else None

    def _open_active_doc(self) -> None:
        """Show the active project's README.md in the Docs dock."""
        if self._docs_view is None:
            return
        readme = self._active_readme()
        if readme:
            self._docs_view.open(readme)
        self._refresh_doc_collab()

    def _open_doc(self, path: str) -> None:
        """Open a project doc (from the navigator's Docs section) in the in-app Docs
        view; if QtWebEngine is unavailable, fall back to revealing the file."""
        self._open_docs()                                  # show the dock
        if self._docs_view is None and not self._docs_unavailable:
            self._ensure_docs_view()                       # lazy-create now
        if self._docs_view is not None:
            self._docs_view.open(path)
            self._refresh_doc_collab()
        else:
            self._reveal_path(path)

    def _refresh_doc_collab(self) -> None:
        """Offer the Docs view's Collaborate toggle when it's showing a doc of the
        active HUB project and the hub is connected; otherwise hide it (ending any
        live session). doc_id = "<project_id>::<relpath>" for the OPEN doc
        (Project.doc_room_relpath: the root README → "README.md", docs/sub/x.md →
        "sub/x.md"); the server maps it under the project's docs/ folder. A doc
        with no room (outside the active project's docs/, e.g. another project's
        file after a project switch) gets no target."""
        if self._docs_view is None:
            return
        p = self._project_mgr.active
        # collab-eligible if the connected hub delivered it: the ☁ project OR a LOCAL
        # working copy of a shared one (a clone — is_hub is False, but it's still the
        # same hub doc). An offline copy the hub has not listed (yet) has no room.
        on_hub = p is not None and self._project_mgr.is_on_hub(p.id)
        doc_id = None
        if on_hub and self.hub.connected:
            rel = p.doc_room_relpath(self._docs_view.path)
            if rel is not None:
                doc_id = f"{p.id}::{rel}"
        self._docs_view.set_collab_target(self.hub if doc_id else None, doc_id)

    def _lock_chrome(self, editable: bool) -> None:
        """Player + Log docks follow the 'Edit layout' toggle, like the panel
        docks: locked (can't be dragged/closed) when off, movable within the window
        when on (never floating, see DOCK_EDITABLE). Keeps their title bars/tabs so
        they stay usable while locked."""
        feats = DOCK_EDITABLE if editable \
            else QDockWidget.DockWidgetFeature.NoDockWidgetFeatures
        for name in ("player_dock", "log_dock"):
            dock = getattr(self, name, None)
            if dock is not None:
                dock.setFeatures(feats)

    def _outer_docks(self) -> list:
        """The main window's own docks (Workspace, Sources, Sinks, Events, Requests,
        Docs, Player, Log…) — not the panels' docks inside the workspace, which
        belong to its nested QMainWindow."""
        return [d for d in self.findChildren(QDockWidget) if d.parentWidget() is self]

    def _pin_outer_docks(self) -> None:
        """The main window's docks move, tab and close inside the window but never
        float (DOCK_EDITABLE; Player + Log then follow Edit layout, _lock_chrome).
        Each dock's area as built is its home: where redock_floating puts it if a
        restored state leaves it floating with no area of its own."""
        self._dock_homes = {}
        for dock in self._outer_docks():
            dock.setFeatures(DOCK_EDITABLE)
            self._dock_homes[dock.objectName()] = self.dockWidgetArea(dock)

    def _dock_home(self, dock) -> Qt.DockWidgetArea:
        return getattr(self, "_dock_homes", {}).get(
            dock.objectName(), Qt.DockWidgetArea.RightDockWidgetArea)

    def restoreState(self, state, version: int | None = 0) -> bool:  # noqa: N802
        """QMainWindow.restoreState, then any dock the state brought back as a
        floating window (one saved before docks stopped floating) is docked again,
        content intact (redock_floating). Every restore of the window goes through
        here: the session at startup, a named layout, leaving full screen."""
        self._restoring_state = True       # its dock moves are no placement
        pending = getattr(self, "_unsqueeze_timer", None)   # (_dock_placed): the
        if pending is not None:             # layout is the saved one, and it
            pending.stop()                  # replaces one placed before it
        try:
            ok = super().restoreState(state, version or 0)
            note_redocked(redock_floating(self, self._dock_home), "on restore")
        finally:
            self._restoring_state = False
        return ok

    def _dock_placed(self, area=None) -> None:
        """A tool dock was dragged to another place, split off or tabbed
        (dockLocationChanged): a turn later, laid out, the docks the placement left
        squeezed get their content's minimum back (_unsqueeze_docks). Not while the
        window is built, nor on a restore (every dock signals one): a restored
        layout is the one saved, a dock the user squeezed stays so. Nor as a drag
        lifts the dock out (no area; it floats until dropped): the drop signals."""
        if getattr(self, "_restoring_state", False) or not self.isVisible() \
                or area == Qt.DockWidgetArea.NoDockWidgetArea:
            return
        self._unsqueeze_waits = SETTLE_POLLS
        self._unsqueeze_timer.start(0)

    def _unsqueeze_docks(self) -> bool:
        """After a placement: every tool dock on show that is lower than its
        content's own minimum (or its tab group's tallest content's) gets that
        height back, from the docks taller than theirs, when the window has room
        for every tool dock's content minimum: the layout the docks had before
        they could squeeze (1.4.4). Qt shares a placement's room out down to each
        dock's minimum, now the squeezed one (SqueezeScroll): a dock split off
        another came up 69 px with a scroll bar where it had come up whole; a dock
        dropped with its old height squeezed the dock it was dropped by. Without
        that room (a short window, a crowded column) the placement stays as Qt made
        it. The floors hold for this one layout pass, as in _slim_bottom_dock: the
        docks still squeeze when the window is made short. True when it resized."""
        layout = self.layout()
        if layout is None or self._fullscreen is not None or not self.isVisible() \
                or self.isMinimized():
            return False
        if not mouse_is_up() or any(
                d.isFloating() or any(a.state() == QAbstractAnimation.State.Running
                                      for a in d.findChildren(QPropertyAnimation))
                for d in self._outer_docks()):
            # a drag in progress (the dock floats until dropped), or the drop's slide
            # into place (QMainWindow.AnimatedDocks): its heights are not the
            # placement's yet. Asked again in a moment, for two seconds at most (a
            # dock stranded mid-drag floats until the safety net docks it)
            self._unsqueeze_waits -= 1
            if self._unsqueeze_waits > 0:
                self._unsqueeze_timer.start(SETTLE_POLL_MS)
            return False
        layout.activate()                            # the placement, laid out
        floors = {d: unsqueezed_height(d) for d in self._outer_docks()
                  if isinstance(d.widget(), SqueezeScroll) and not d.isHidden()}
        short = {}
        for d in self._outer_docks():
            # on show: a tab behind another is not hidden but parked off the window
            if d.isHidden() or not self.rect().intersects(d.geometry()):
                continue
            need = max((floors[t] for t in [d, *self.tabifiedDockWidgets(d)]
                        if t in floors), default=0)
            if d.height() < need:
                short[d] = need
        if not short:
            return False
        held = {d: d.minimumHeight() for d in floors}
        try:
            for d, floor in floors.items():
                d.setMinimumHeight(max(held[d], floor))
            if self.minimumSizeHint().height() > self.height():
                return False                         # no room: as Qt placed them
            self.resizeDocks(list(short), list(short.values()), Qt.Orientation.Vertical)
            layout.activate()                        # laid out while the floors hold
            return True
        finally:
            for d, h in held.items():
                d.setMinimumHeight(h)                # squeezable again
            layout.activate()

    def _redock_strays(self, occasion: str = "after Edit layout toggled") -> None:
        """Safety net outside a restore: dock again every dock a drag that lost its
        mouse grab (Alt+Tab mid-drag) left floating, the main window's own and every
        panel's (Dashboard.redock_strays), logged as one line. Runs a turn after each
        Edit layout toggle, as full screen is entered (before the stash is taken) and
        as it is left. Never while a mouse button is down, so a drag in progress is
        not cut short."""
        if not mouse_is_up():
            return
        with redock_batch(occasion):
            note_redocked(redock_floating(self, self._dock_home), occasion)
            fixed = self.dashboard.redock_strays()
            note_redocked(fixed, occasion)
        if fixed:                                  # back where the intended arrangement
            self._arranger.rebuild()               # has it: a rebuild, not a capture

    # -- the window on the screen ---------------------------------------------
    def fit_to_screen(self) -> bool:
        """Shrink the window onto its screen's available area (the desktop minus the
        task bar or panels) and move it there, title bar first, when it is larger or
        off the edge; True when it changed. A geometry restored from a session saved
        on a bigger screen, the first run's 1320 x 840 on a laptop, a window
        un-maximised to such a size: the bottom (Player, status bar) was cut off.
        Qt's restoreGeometry() fits only onto the screen the session was saved on,
        and leaves the geometry as it was when that screen's width differs by more
        than a quarter. A window nothing has placed yet (the first run, before show())
        is only made smaller: the window manager still places it. Maximised,
        minimised or full screen (also the F11 workspace) it does nothing: the window
        manager sizes those. A window not framed yet (before show(); on X11 also the
        first moments after it, the restore's fit among them) is fitted with a title
        bar assumed, and once more when the window manager has framed it
        (_fit_once_framed): with xfwm4's 29 px title bar and 5 px borders the
        assumed 24 px title bar left the bottom 10 px off the screen."""
        states = (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen
                  | Qt.WindowState.WindowMinimized)
        if getattr(self, "_fullscreen", None) is not None \
                or self.windowState() & states:
            return False
        geo, frame = self.geometry(), self.frameGeometry()
        screen = QApplication.screenAt(frame.center()) or self.screen()
        if screen is None:
            return False
        area = screen.availableGeometry()
        if area.isEmpty():
            return False
        margins = (geo.left() - frame.left(), geo.top() - frame.top(),
                   frame.right() - geo.right(), frame.bottom() - geo.bottom())
        if not any(margins):                 # no frame yet (not shown, or the window
            #                                  manager has not framed it): a title bar,
            margins = (0, self.style().pixelMetric(QStyle.PixelMetric.PM_TitleBarHeight),
                       0, 0)
            self._await_frame()              # and again with the real frame
        fitted = fit_rect(geo, area, margins, self.minimumSize())
        if not self.isVisible() and not self.testAttribute(Qt.WidgetAttribute.WA_Moved):
            if fitted.size() == geo.size():
                return False
            self.resize(fitted.size())
            return True
        if fitted == geo:
            return False
        self.setGeometry(fitted)
        return True

    def _await_frame(self) -> None:
        """Fit the window again once the window manager has framed it. On X11 that
        is a moment after show(), and both fits (main()'s before show(), the
        restore's on the first event-loop turn) come before it: they had to assume
        the frame. Asked every SETTLE_POLL_MS, at most SETTLE_POLLS times; a window
        manager that draws no frame (or a closed window) ends the wait, the assumed
        title bar's fit stands."""
        timer = getattr(self, "_frame_timer", None)
        if timer is None:
            timer = self._frame_timer = QTimer(self)    # dies with the window
            timer.setInterval(SETTLE_POLL_MS)
            timer.timeout.connect(self._fit_once_framed)
        self._frame_polls = SETTLE_POLLS
        timer.start()

    def _fit_once_framed(self) -> None:
        self._frame_polls -= 1
        framed = self.frameGeometry() != self.geometry()
        if framed or self._frame_polls <= 0 or not self.isVisible():
            self._frame_timer.stop()
        if framed and self.isVisible():
            self.fit_to_screen()

    def changeEvent(self, event):  # noqa: N802
        super().changeEvent(event)
        if event.type() != QEvent.Type.WindowStateChange:
            return
        # un-maximised: the window manager gives back the size from before, which
        # may be from a bigger screen (the window moved screens maximised); fitted a
        # turn later, once the new geometry is in, and at each resize for a moment
        # (resizeEvent): on X11 the size comes after the state change (xfwm4 gave
        # back 1800 x 1200 on a 1366 x 768 screen after the turn's fit had run)
        was = getattr(event, "oldState", lambda: Qt.WindowState.WindowNoState)()
        if was & Qt.WindowState.WindowMaximized \
                and not self.windowState() & Qt.WindowState.WindowMaximized:
            self._fit_resizes_until = time.monotonic() + UNMAXIMISE_SETTLE_S
            QTimer.singleShot(0, self, self.fit_to_screen)

    # -- full-screen workspace -----------------------------------------------
    def _set_fullscreen(self, on: bool) -> None:
        """View ▸ Full-screen workspace (F11; Esc leaves): only the panels, on the
        whole screen — a lab monitor showing the dashboard. The outer chrome (docks,
        toolbar, menu, status bar) is hidden and the dock arrangement + geometry
        stashed, so leaving brings the exact layout back; while it is on, the working
        session keeps saving the STASHED arrangement, never the hidden one (a restart
        would otherwise come up with every dock gone, or full screen with the chrome
        showing). Edit layout (Ctrl+E) still works inside."""
        on = bool(on)
        if on == (self._fullscreen is not None):
            return
        if on:
            self._redock_strays("entering full screen")   # before the stash is taken
            self._fullscreen = {"state": self.saveState(), "geometry": self.saveGeometry(),
                                "maximized": self.isMaximized()}
            for dock in self._outer_docks():
                dock.hide()
            self.menuBar().hide()
            self.main_toolbar.hide()
            self.statusBar().hide()
            self.showFullScreen()
            self._fs_escape.setEnabled(True)
            self._show_fullscreen_hint()
        else:
            stash = dict(self._fullscreen or {})
            self._fullscreen = None
            self._fs_escape.setEnabled(False)
            self._hide_fullscreen_hint()
            if self._fs_note is not None:
                self._fs_note.hide()                   # the status bar is back
            self.menuBar().show()
            self.main_toolbar.show()
            self.statusBar().show()
            if stash.get("maximized"):
                self.showMaximized()
            else:
                self.showNormal()
            with redock_batch("leaving full screen"):
                state = stash.get("state")
                if state is not None:
                    self.restoreState(state)           # the docks come back as they were
                self._redock_strays("leaving full screen")
        if self.fullscreen_action.isChecked() != on:
            self.fullscreen_action.setChecked(on)      # a direct call keeps the menu in step
        acts = getattr(self, "_arr_actions", None)
        if not on and acts is not None:                # the arrangement chip's one-time
            acts.on_fullscreen_left()                  # line, which full screen hid

    def _show_fullscreen_hint(self) -> None:
        """A pill over the workspace for a few seconds: how to get back."""
        hint = self._fs_hint
        if hint is None:
            hint = self._fs_hint = QLabel(
                "Full screen   ·   Esc or F11 brings everything back   ·   "
                "Ctrl+E edits the layout", self.workspace)
            hint.setStyleSheet(
                "background:#1f2733; color:#c7d0db; border:1px solid #3a4454;"
                " border-radius:12px; padding:6px 14px; font-size:12px;")
            hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        hint.adjustSize()
        hint.show()
        hint.raise_()
        QTimer.singleShot(0, self, self._place_fullscreen_hint)   # once the window has the screen
        QTimer.singleShot(5000, self, self._hide_fullscreen_hint)

    def _place_fullscreen_hint(self) -> None:
        hint = self._fs_hint
        if hint is not None and hint.isVisible():
            hint.move(max(0, (self.workspace.width() - hint.width()) // 2), 10)

    def _hide_fullscreen_hint(self) -> None:
        if self._fs_hint is not None:
            self._fs_hint.hide()

    def _on_hub_status(self, msg: str) -> None:
        """A line from the hub client. A start that reconnects to the hub brings one
        per channel right after the restore, and every 2 s again while the hub does not
        answer: while the line about devices left off is due they stand behind it (the
        sync read-out shows the link's state too). The answer to a command ("✓ …",
        "⚠ …") is shown alone; the line comes back after it."""
        left = self._left_off_line.left()
        if left and not msg.startswith(("✓", "⚠")):
            self.statusBar().showMessage(f"{self._left_off_line.text} {msg}", left)
        else:
            self.statusBar().showMessage(msg, 6000)

    def _left_off_acted_on(self, *_) -> None:
        """The user switched a device on: the line about those left off was read, and
        may be out of date. It does not come back."""
        self._left_off_line.over()

    def _on_hub_catalog(self) -> None:
        """The hub's source catalog landed (GUI thread): the routes and Timeline
        tracks set up while it had not named a source's dtype are redone where it
        names a spectrum (DESIGN §22.4)."""
        if self.chart_feed is not None:
            self.chart_feed.recheck_dtypes()
        tl = getattr(self, "_timeline_win", None)
        if tl is not None:
            tl.recheck_dtypes()

    def _on_records_refused(self, msg: str) -> None:
        """An edit of ours the hub did not keep — say it where it is seen (the
        details are WARNINGs in the Log). The status line is soon replaced (e.g.
        by the hub's own "connected" line, which comes with the connect-time
        refusals), so the sync read-out keeps a marker until it is clicked."""
        self.statusBar().showMessage(msg, 20000)
        self.sync_status.note_not_kept(msg)

    def _show_log(self) -> None:
        self.log_dock.setVisible(True)
        self.log_dock.raise_()
    def _on_hub_notice(self, msg: str) -> None:
        """A hub project's local work was replaced, hidden or kept: said for longer."""
        self.statusBar().showMessage(msg, 20000)

    def _on_hub_connection(self, connected: bool) -> None:
        """Connection MODE changed (intent: objects exist / torn down). Seed the sync
        read-out and refresh hub-dependent views. The button COLOUR is driven
        separately by the REAL link state (`_on_hub_link`), not by this assumption."""
        self.sync_status.set_state("connecting" if connected else "offline")
        if connected:
            self._republish_local_prompts()     # seed the fresh agent's prompt mirror (§7.3)
        else:
            self._retire_remote_prompts()       # relay gone → drop un-answerable remote cards
        if self.reads is not None:
            self.reads.invalidate()             # hub tier joined/left → coverage moved
        # surface (or retire) the hub's historic catalog as routable ports — on
        # connect it is usually still loading (off-thread ListSources); the hub
        # controller refreshes the ports again when it lands
        self.dashboard.refresh_ports()
        self._refresh_explorer()                # enable/disable the “On the hub…” item
        self._refresh_doc_collab()              # offer/retire the Collaborate toggle
        if getattr(self, "_timeline_win", None) is not None:   # (dis)connect → (un)wire
            self._timeline_win.set_video_backfill(self.hub.video_backfill)   # video backfill
        self._reconcile_prefetcher(connected)   # playback prefetch follows the hub (§12.1)

    def _reconcile_prefetcher(self, connected: bool) -> None:
        """Start the playback prefetcher on hub connect, stop it on disconnect. It
        pulls hub history into the local cache ahead of the head so replay never
        blocks and never skips hub data — the head HOLDS at the buffer edge (§12.1)."""
        tier = self.hub.read_tier if getattr(self, "hub", None) is not None else None
        want = bool(connected and tier is not None and self.resolver is not None
                    and self.time_context is not None and self._prefetch_cache is not None)
        if want and self._prefetcher is None:
            from ..store import PlaybackPrefetcher
            # the backfill follows what the parked charts show (their base spans and
            # the curves drawn over them, published by ChartFeed for this worker) and
            # reads only the sources routed somewhere (DESIGN §22 I-15); the play
            # runway keeps every source
            feed = self.chart_feed
            self._prefetcher = PlaybackPrefetcher(
                resolver=self.resolver, hub=tier, cache=self._prefetch_cache,
                tc=self.time_context, sources_fn=self.dashboard.source_keys,
                store=self.store_writer.store if self.store_writer is not None else None,
                deliver=self._gui_bridge.post, on_filled=self._on_prefetch_filled,
                spans_fn=lambda: feed.prefetch_spans if feed is not None else (),
                display_sources_fn=self.dashboard.routed_source_keys,
                span_sources_fn=lambda: feed.prefetch_keys if feed is not None else ())
            self._prefetcher.start()
            self.time_context.set_buffer_gate(self._prefetcher.buffered_until)
        elif not want and self._prefetcher is not None:
            self.time_context.set_buffer_gate(None)
            self._prefetcher.stop()
            self._prefetcher = None
            if self._prefetch_cache is not None:
                self._prefetch_cache.clear()

    def _pin_window(self, t0, t1) -> None:
        """§12.1 Phase 3: promote the hub's data over [t0,t1] into the durable local
        store, so it survives a restart (the prefetch cache is RAM-only). Runs as a
        TaskRunner task (§21.4): progress, cancel, and the exit-while-busy gate —
        the old fire-and-forget thread was killed mid-zarr-write on exit."""
        if self._prefetcher is None:
            self.statusBar().showMessage("Pin needs a hub connection", 4000)
            return
        pf = self._prefetcher

        def work(ctx):
            return pf.pin_sync(t0, t1, progress=ctx.progress,
                               should_stop=lambda: ctx.cancelled)

        def pinned(n):
            left = list(pf.pin_skipped)             # the hub had not named their dtype
            msg = f"📌 Pinned {n} source(s) to the local store"
            if left:
                msg += (f"; {len(left)} not pinned: the hub has not listed "
                        f"{'it' if len(left) == 1 else 'them'} yet, pin again later")
            self.statusBar().showMessage(msg, 10000 if left else 6000)

        self._tasks.run(
            work, title="Pinning window to local store", cancellable=True,
            why=f"Promoting the hub's data over this window into the durable store "
                f"({time.strftime('%H:%M', time.localtime(t0))}–"
                f"{time.strftime('%H:%M', time.localtime(t1))})",
            exclusive="pin-window", on_busy="reject",
            on_done=pinned,
            on_error=lambda m: self.statusBar().showMessage(
                f"Pin failed: {m}", 8000))

    def _on_prefetch_filled(self) -> None:
        """A prefetched range landed (GUI thread) → let the charts pick up what the
        now-fuller LOCAL tiers can complete. Hit back-to-back during a big backfill, so
        it is COALESCED: while PLAYING the chart is left to advance() (it draws the head
        area incrementally as the head reaches each newly-cached slice); otherwise one
        ChartFeed.refresh() per ~150 ms. A fill is NOT navigation (§22 I-13): refresh()
        redraws only curves whose window draw is missing, empty or failed, never a
        drawn one. The Timeline preview throttles itself (on_data_prefetched)."""
        if self.reads is not None:
            self.reads.invalidate()             # local coverage grew
        tl = getattr(self, "_timeline_win", None)
        if tl is not None:
            tl.on_data_prefetched()
        if self.chart_feed is None:
            return
        tc = self.time_context
        if tc is not None and tc.playing:
            pf = getattr(self, "_prefetcher", None)
            if pf is not None:
                pf.take_filled()                # play: advance() draws it, and the pause
            return                              #   redraws the window — don't re-query
        if not self._prefetch_redraw_pending:   # parked: coalesce the full-window redraw
            self._prefetch_redraw_pending = True
            QTimer.singleShot(150, self, self._flush_prefetch_redraw)

    def _flush_prefetch_redraw(self) -> None:
        self._prefetch_redraw_pending = False
        tc = self.time_context
        # where the fills since the last flush brought data (None: no prefetcher)
        pf = getattr(self, "_prefetcher", None)
        filled = pf.take_filled() if pf is not None else None
        if self.chart_feed is not None and not (tc is not None and tc.playing):
            # NOT reconcile(force=True): that is navigation, and redrawing every chart
            # over tc.window on each fill replaced zoom detail, dropped data a pan had
            # drawn outside the window and cancelled zoom re-queries in flight — curves
            # popping in and out at the hub's pace (v1.4.0 report, §22 I-13)
            self.chart_feed.refresh(filled)

    def _on_hub_link(self, state: str, detail: str) -> None:
        """Recolour the Cloud button from the ACTUAL gRPC link state, so it reflects
        reality (amber connecting → green connected → red on failure), not the
        optimistic 'we started the thread' assumption."""
        color, text = {
            "connecting": ("#d29922", "ferroDAC Cloud …"),
            "connected":  ("#3fb950", "ferroDAC Cloud ✓"),
            "error":      ("#f85149", "ferroDAC Cloud ⚠"),
            "offline":    (None,      "ferroDAC Cloud…"),
        }.get(state, (None, "ferroDAC Cloud…"))
        self.hub_action.setText(text)
        btn = self.main_toolbar.widgetForAction(self.hub_action)
        if btn is not None:
            btn.setStyleSheet(
                f"QToolButton{{color:#0b0f16;background:{color};border-radius:3px;"
                "padding:2px 8px;font-weight:700;}" if color else "")
        if detail:
            self.hub_action.setToolTip(detail)
        if state == "connected":                # we genuinely linked → reconnect next launch
            app_settings().setValue("hub/autoconnect", True)
        sync = getattr(self, "_project_sync", None)   # (the link signal predates the service)
        if sync is not None:
            sync.set_connected(state == "connected")

    def _ensure_ext_manager(self):
        """The injected ExtensionManager, or — when main() could not build one — a
        fresh one over _extensions_root(), built once and kept."""
        if self._extensions is None:
            from ..extensions import ExtensionManager
            self._extensions = ExtensionManager(_extensions_root())
        return self._extensions

    def _open_extensions(self):
        # a menu slot: a failure building the manager/dialog becomes a warning box,
        # never an exception escaping into the Qt event loop.
        try:
            from .extensions_view import ExtensionsDialog
            dlg = ExtensionsDialog(self._ensure_ext_manager(), self)
        except Exception as exc:                    # noqa: BLE001
            logging.getLogger("ferrodac").warning("extensions dialog failed", exc_info=True)
            QMessageBox.warning(self, "Extensions unavailable",
                                f"Could not open the extensions manager:\n{exc}")
            return
        dlg.exec()

    def _open_hub(self):
        if not self.hub.available:
            self.statusBar().showMessage(
                "ferroDAC Cloud needs grpcio — install it in this Python "
                "environment (pip install grpcio).", 8000)
            return
        s = app_settings()
        agent, viewer = self.hub.roles
        dlg = ConnectHubDialog(
            addr=self.hub.addr or s.value("hub/addr", "localhost:50051"),
            as_agent=agent if self.hub.connected
            else s.value("hub/agent", True, type=bool),
            as_viewer=viewer if self.hub.connected
            else s.value("hub/viewer", True, type=bool),
            connected=self.hub.connected, parent=self)
        if not dlg.exec():
            return
        if dlg.disconnect_requested:
            s.setValue("hub/autoconnect", False)    # explicit disconnect → don't auto-reconnect
            self.hub.disconnect()
            return
        addr, as_agent, as_viewer = dlg.values()
        if addr and (as_agent or as_viewer):
            s.setValue("hub/addr", addr)            # remember for next time
            s.setValue("hub/agent", as_agent)
            s.setValue("hub/viewer", as_viewer)
            self.hub.connect_to_hub(addr, as_agent, as_viewer)

    def maybe_autoconnect(self) -> None:
        """Reconnect to the last hub on launch if we were connected when we quit
        (set by a successful link; cleared on an explicit disconnect). Called by the
        app entry point AFTER show — never in headless tests."""
        if not (self.hub.available and self._restore_last):
            return
        s = app_settings()
        if not s.value("hub/autoconnect", False, type=bool):
            return
        addr = s.value("hub/addr", "", type=str)
        agent = s.value("hub/agent", True, type=bool)
        viewer = s.value("hub/viewer", True, type=bool)
        if addr and (agent or viewer):
            # still-open prompts re-publish via _on_hub_connection →
            # _republish_local_prompts (the one hook every connect path shares)
            self.hub.connect_to_hub(addr, agent, viewer)

    def _add_tag(self):
        self._add_tag_at(None)

    def _add_tag_at(self, t=None):
        """The toolbar's ＋ Tag and the Events dock's background entry (``t`` None:
        stamped "now" on OK); the right-click *Add tag at …* of a chart, a
        waterfall, the Timeline or an event card (``t`` the time under the cursor
        or the card's): the same dialog, the tag placed at ``t``."""
        dlg = _MarkerDialog(parent=self, kinds=self.events_panel._kinds(),
                            proc_kinds=self._procedure_trigger_kinds(), t=t)
        if dlg.exec():
            f = dlg.fields()
            self.dashboard.markers.add(time.time() if t is None else float(t),
                                       label=f["label"], comment=f["comment"],
                                       kind=f["kind"], severity=f["severity"],
                                       color=f["color"])
            self.events_dock.raise_()

    def _add_recording_at(self, t, visible=None):
        """The right-click *Add recording at …* of a chart, a waterfall, the
        Timeline or an event card (user request #17): the recording dialog for a
        span that starts at ``t`` and ends a tenth of ``visible`` (the view's time
        span, seconds) later, never past now (``core.recording.past_span``). An
        event card has no time axis (``visible`` None): its recording spans one
        minute — not a tenth of the charts' window, which in grow mode is the
        time since the app started. Where no recording can start (now or later,
        the last instant, before any data) the status bar says why and no dialog
        opens. OK makes an ordinary recording (``_place_recording``). Returns its
        marker id, or None."""
        from ..core.recording import past_span
        t0, t1, why = past_span(float(t), visible, time.time())
        if why:
            self.statusBar().showMessage(recording_refusal(t0, why), 10000)
            return None
        dlg = _MarkerDialog(parent=self, t=t0, t_end=t1)
        if not dlg.exec():
            return None
        f = dlg.fields()
        try:
            mid = self._place_recording(f["t"], f["t_end"], label=f["label"],
                                        comment=f["comment"], severity=f["severity"],
                                        color=f["color"])
        except ValueError as exc:                    # the end passed "now" meanwhile
            self.statusBar().showMessage(
                f"No recording added: {str(exc).rstrip('.')}.", 10000)
            return None
        self.events_dock.raise_()
        return mid

    def _place_recording(self, t0, t1, *, label="", comment="", severity="info",
                         color=None) -> str:
        """An ordinary recording over ``[t0, t1]``, time that has already passed:
        the closed REC marker ● Record and ■ Stop leave behind, filed under the
        active project, stamped with the sample and published to the hub like
        theirs (``RecordingController.add_closed``), exported as a run bundle into
        the project's reports, and its cameras' ambient video cut into clips —
        what a Stop does. Raises ``ValueError`` unless ``2000 <= t0 < t1 <= now``."""
        mid = self._recording.add_closed(t0, t1, label=label, comment=comment,
                                         severity=severity, color=color)
        if self._video_store is not None:
            # the same grace as after a Stop (an end at "now" may still be in the
            # ambient segment being written), on a timer the window owns
            timer = QTimer(self)
            timer.setSingleShot(True)

            def clips(mid=mid, a=float(t0), b=float(t1)):
                timer.deleteLater()
                self._materialize_clips(mid, a, b)
            timer.timeout.connect(clips)
            timer.start(3000)
        return mid

    # -- media (DESIGN §9: snapshots) ------------------------------------------
    def _media_service(self):
        """Lazy MediaService against the ACTIVE project (it may switch)."""
        from ..core.media import MediaService
        return MediaService(
            latest=self.engine.latest,
            markers=self.dashboard.markers,
            media_dir=lambda: (self._project_mgr.active.media_dir
                               if self._project_mgr.active else ""),
            names=self.dashboard.source_names,
        )

    def _resolve_media(self, marker):
        """resolve(marker) → abs path|None against the ACTIVE project — the one
        provider the photo tile and the Events dock share."""
        from ..core.media import MediaService
        proj = self._project_mgr.active if getattr(self, "_project_mgr", None) else None
        if proj is None or marker is None:
            return None
        return MediaService.resolve(marker, proj.path)

    def _open_video_cleanup(self) -> None:
        """§9.3 manual cleanup: per-camera ambient-video usage + delete-older-than
        (the deliberate alternative to silent retention)."""
        if self._video_store is None:
            self.statusBar().showMessage("Ambient video is unavailable", 4000)
            return
        from .videocleanup import VideoCleanupDialog
        VideoCleanupDialog(self._video_store, self.dashboard.source_names(),
                           self).exec()

    def _open_store_cleanup(self) -> None:
        """§7.4 manual retention: per-source usage + delete-older-than, never a
        recorded span or an epoch still being written (the deliberate alternative
        to silent rollover, roadmap v1 item 2)."""
        if self.store_writer is None:
            self.statusBar().showMessage("The durable store is unavailable", 4000)
            return
        from .storecleanup import StoreCleanupDialog
        StoreCleanupDialog(self.store_writer.store, self.store_writer,
                           self.dashboard.source_names(), self._protected_spans,
                           self).exec()

    def _protected_spans(self) -> list:
        """The (t0, t1) spans a prune must keep: every recording marker on this
        machine (an open one to +inf) and every recording bundle of every known
        project (a marker may have been deleted; the bundle's manifest still says
        what was recorded)."""
        spans = []
        for m in self.dashboard.markers.all():
            if m.kind == RECORDING:
                end = float(m.t_end) if m.t_end is not None else math.inf
                spans.append((float(m.t), end))
        mgr = getattr(self, "_project_mgr", None)
        # the Lab's copy too: never listed or opened here, its folder is still kept
        for p in ((mgr.projects() + mgr.reserved_projects()) if mgr is not None else []):
            try:
                recs = p.recordings()
            except Exception:  # noqa: BLE001 — a hub-only project has no folder here
                recs = []
            for r in recs:
                if r.get("t0") is not None and r.get("t1") is not None:
                    spans.append((float(r["t0"]), float(r["t1"])))
        return spans

    def _refresh_store_health(self) -> None:
        """The 2 s poll behind the red 'Store paused' label."""
        w = self.store_writer
        if w is None:
            return
        st = w.stats()
        low = bool(st.get("low_disk"))
        if low:
            from ..store.retention import fmt_bytes
            self._store_low_label.setToolTip(
                f"The store's disk has {fmt_bytes(st.get('free_bytes') or 0)} free, below "
                f"the {fmt_bytes(st.get('floor_bytes') or 0)} floor: new data is NOT being "
                "written (it waits, then the oldest is dropped).\nFree space — File → "
                "Manage data storage… — and writing resumes on its own.")
        if low != self._store_low_label.isVisible():
            self._store_low_label.setVisible(low)

    def _open_media_tag(self, mid: str) -> None:
        """Events dock 🖼: open the photo in the system viewer."""
        from qtpy.QtCore import QUrl
        from qtpy.QtGui import QDesktopServices
        path = self._resolve_media(self.dashboard.markers.get(mid))
        if path is None:
            self.statusBar().showMessage(
                "Photo file not on this machine (media isn't synced in v1)", 5000)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _doc_list_cameras(self) -> list:
        """/cam macro: the online cameras as [{key, label}]."""
        return [{"key": k, "label": lbl}
                for k, lbl in sorted(self.dashboard.image_sources().items(),
                                     key=lambda kv: kv[1])]

    def _doc_list_media(self, limit: int = 50) -> list:
        """/cam macro: EXISTING project media to embed — the media tags whose files
        still exist, newest first, as [{name, abspath, kind: photo|clip}]. Lets a
        writer pick a prior photo/clip instead of only taking a fresh snapshot."""
        root = self._project_root()
        _VID = ("mp4", "mov", "mkv", "webm", "avi")
        out, seen = [], set()
        for m in reversed(self.dashboard.markers.of_kind("media")):   # newest first
            payload = m.payload or {}
            rel = payload.get("file")
            if not rel:
                continue
            ap = os.path.join(root, rel) if root else rel
            if ap in seen or not os.path.isfile(ap):
                continue
            seen.add(ap)
            kind = "clip" if (payload.get("format") or "").lower() in _VID else "photo"
            out.append({"name": m.label or os.path.basename(ap),
                        "abspath": ap, "kind": kind})
            if len(out) >= limit:
                break
        return out

    def _doc_camera_shot(self, key: str) -> dict:
        """/cam macro picked a camera: snapshot through the SAME path as the
        toolbar 📷 (file in media/ + a media tag), return {name, abspath} for the
        doc-relative embed — or {error} (shown in the editor status line)."""
        from ..core.media import MediaError
        try:
            res = self._media_service().snapshot(key)
        except MediaError as exc:
            return {"error": str(exc)}
        label = self.dashboard.image_sources().get(key, key)
        return {"name": f"📷 {label}", "abspath": res["path"]}

    def _take_photo(self):
        """Toolbar 📷: one camera → snap it; several → a menu of each plus
        'All cameras' (one tag per camera — "document the bench now")."""
        cams = self.dashboard.image_sources()
        if not cams:
            self.statusBar().showMessage("No camera source online", 4000)
            return
        if len(cams) == 1:
            self._snap([next(iter(cams))])
            return
        from qtpy.QtGui import QCursor
        from qtpy.QtWidgets import QMenu
        menu = QMenu(self)
        menu.addAction("All cameras", lambda: self._snap(list(cams)))
        menu.addSeparator()
        for key, label in sorted(cams.items(), key=lambda kv: kv[1]):
            menu.addAction(f"📷 {label}", lambda k=key: self._snap([k]))
        menu.exec(QCursor.pos())

    def _snap(self, keys: list) -> None:
        from ..core.media import MediaError
        try:
            results, errors = self._media_service().snapshot_all(keys)
        except Exception as exc:                    # noqa: BLE001 — never crash a photo
            self.statusBar().showMessage(f"Photo failed: {exc}", 6000)
            return
        if results:
            names = ", ".join(os.path.basename(r["relpath"]) for r in results)
            self.statusBar().showMessage(f"📷 saved {names}", 5000)
            self.events_dock.raise_()               # the tag is the reference
        for key, reason in errors:
            label = self.dashboard.image_sources().get(key, key)
            self.statusBar().showMessage(f"📷 {label}: {reason}", 6000)

    # -- record --------------------------------------------------------------
    def alert_store_disabled(self) -> None:
        """The critical dialog for a disabled durable store (see store_error): shown
        at most once per window, and only when called — main() calls it once per
        launch, after the window is up. Never from the constructor, so a window
        built without an event loop (the tests, the --self-check gui check) can't
        block on a modal dialog."""
        if self.store_error is None or self._store_alerted:
            return
        self._store_alerted = True
        store = os.path.join(self._app_dir(), "store.zarr")
        QMessageBox.critical(
            self, "Durable store disabled",
            "ferroDAC could not open its local data store, so this session records "
            "into memory only: the data is lost when the app closes, and the "
            "timeline and export are unavailable.\n\n"
            f"{self.store_error}\n\nStore: {store}")

    def _app_dir(self) -> str:
        """The data root: the ``app_dir`` this window was built with (tests isolate it
        that way), else <Documents>/ferroDAC."""
        return getattr(self, "_app_dir_override", None) or default_data_folder()

    def _runs_dir(self) -> str:
        """Where recordings/exports are filed — the ACTIVE project's reports/."""
        p = self._project_mgr.active if getattr(self, "_project_mgr", None) else None
        return p.reports_dir if p is not None else os.path.join(self._app_dir(), "runs")

    # -- projects (curation overlay) ----------------------------------------
    def _setup_projects(self) -> None:
        # a REGISTRY of tracked project folders (anywhere on disk); the active id
        # lives in it too. Migrates Phase-1 projects from the old scanned root.
        reg = os.path.join(self._app_dir(), "projects.json")
        hub_cache = os.path.join(self._app_dir(), "hub_cache")
        from . import projectsync, recordintake
        from ..core.projectgit import BACKUP_DIR, ProjectRepo
        from ..core.recordstate import RecordStore
        # What whoever makes a ProjectRepo has to know of the app: which hub record a folder
        # has, and the switches of the procedures (and below: the records that came in lately)
        ProjectRepo.record_note = staticmethod(lambda path: RecordStore(path).note("applied"))
        ProjectRepo.switches = staticmethod(self._procedures_switched_on)
        # Before anything reads there: what a crash has left half done, the hub's records
        # first, for a git merge waits for them
        recordintake.finish_open_merges(hub_cache, self._this_side())
        projectsync.finish_open_merges(self._git_ops, hub_cache,
                                       lambda path, res: self._project_sync.took_at(path, res))
        self._project_mgr = ProjectManager(reg, hub_cache_dir=hub_cache)
        self._project_mgr.ensure_default(
            default_dir=os.path.join(self._app_dir(), "projects", "Default"),
            legacy_root=os.path.join(self._app_dir(), "projects"))
        self._say_lab_not_restored()
        # a hub project's FILES travel by git: this keeps its folder in step
        # with its shared repo without anyone pressing Push or Pull (DESIGN §8.2).
        # The first sync of each clone by this version backs it up into
        # <data root>/pre-1.5.0/ first (DESIGN §8.2, the backup floor).
        self._project_sync = projectsync.ProjectSyncService(
            self._git_ops, self._project_mgr, self.hub, identity=self._git_identity,
            backup_dir=os.path.join(self._app_dir(), BACKUP_DIR), parent=self)
        self._project_sync.open_layout = self._open_layout_file
        self._project_sync.synced.connect(self._on_project_synced)
        self._project_sync.status.connect(lambda m: self.statusBar().showMessage(m, 8000))
        self._project_sync.notice.connect(self._on_hub_notice)
        self._git_ops.on_did = self._project_sync.took_at
        # never silent: a persistent chip while git is missing or the active
        # project's sync is failing; an open History dialog follows the state too
        self._sync_chip = projectsync.ProjectSyncChip(
            self._project_sync, self._active_project_id, self)
        # what there is to decide in the open project, and whether its open layout has
        # changed since it was opened (DESIGN §8.6.8)
        self._deciding = Deciding(self)
        self.statusBar().addPermanentWidget(self._sync_chip)
        # …and its record comes from the hub, beside that (opt-in): merged into the
        # folder by a worker, which publishes what the hub's lacks (DESIGN §8.2)
        self._hub_records = recordintake.RecordIntake(
            self._tasks, self._git_ops, self._project_mgr, self.hub, me=self._this_side,
            on_listed=self._on_hub_projects_changed, identity=self._git_identity,
            backup_args=self._project_sync.backup_args,
            open_layout=self._open_layout_file, parent=self)
        self._hub_records.files_changed.connect(self._on_project_files)
        self._hub_records.put_back.connect(self._on_change_put_back)
        self._hub_records.status.connect(lambda m: self.statusBar().showMessage(m, 10000))
        self._hub_records.notice.connect(self._on_hub_notice)
        self._hub_records.changed.connect(self._project_sync.changed)
        self._project_sync.records = self._hub_records
        ProjectRepo.records = staticmethod(self._hub_records.known)
        self.hub.set_projects(self._project_mgr, self._on_hub_projects_changed,
                              keep_offline=self._keep_offline_copy,
                              intake=self._hub_records)
        self._project_sync.changed.connect(self._on_project_sync_changed)
        self._project_sync.changed.connect(self._schedule_colour_pins)
        self._project_sync.changed.connect(self._on_sync_state)   # waiting layout writes
        self._project_sync.changed.connect(self._deciding.look)   # files that are back
        self.hub.remote_available_changed.connect(self._deciding.look)   # a PC's version
        self._probe_git()
        self._project_sync.look_for_rests()
        self._hub_records.start()
        self._migrate_legacy_session()
        # new tags file under the active project; tags themselves stay GLOBAL
        self.dashboard.markers.default_projects = [self._project_mgr.active.id]
        self._apply_tag_lens()
        self._apply_source_lens()                         # the project's channel lens
        self._apply_source_names()                        # …and its channel names
        self._apply_source_colours()                      # …and colours
        self._load_global_tags()
        self._setup_samples()
        self._load_tag_view()
        self._update_project_title()

    def _say_lab_not_restored(self) -> None:
        """Startup: the last open project was the Lab (a 1.4.0 bench could open it;
        this version never does). Log it and say in the status bar where the app
        landed and where the Lab's folder is kept, so the runs and layouts saved
        in it do not look lost (``_lab_notice`` keeps the sentence; ``__init__``
        shows it once the session is restored)."""
        mgr = self._project_mgr
        if not mgr.take_lab_was_active():
            return
        held = mgr.reserved_projects()
        where = f" Its folder is kept at {held[0].path}." if held else ""
        cur = mgr.active
        self._lab_notice = (f"The last open project was the Lab, which needs a newer "
                            f"ferroDAC; opened “{cur.name if cur else '?'}” "
                            f"instead.{where}")
        logging.getLogger("ferrodac").warning("%s", self._lab_notice)

    def _show_lab_notice(self) -> None:
        """The startup's Lab notice in the status bar (20 s), once the window has
        restored its session (queued from ``__init__``)."""
        self.statusBar().showMessage(self._lab_notice, 20000)

    def _active_project_id(self) -> str:
        mgr = getattr(self, "_project_mgr", None)
        p = mgr.active if mgr is not None else None
        return p.id if p is not None else ""

    def _probe_git(self) -> None:
        """Startup: does git run on this PC (core/gitbin.py)? Probed off the GUI
        thread; while it does not, project file sync is off and a persistent
        status-bar chip says so (it used to fail silently, as "[WinError 2]" in
        the log)."""
        from ..core.gitbin import probe_git
        sync = self._project_sync

        def done(probe) -> None:
            log = logging.getLogger("ferrodac")
            if probe.ok:
                log.info("git: %s (%s)", probe.version, probe.path)
            else:
                log.warning("project history and the hub file sync are off: %s%s",
                            probe.error, f" ({probe.path})" if probe.path else "")
            sync.set_git(probe)
            self._hub_records.set_git(probe.ok)

        self._tasks.run(lambda _ctx: probe_git(), title="Checking for git",
                        why="Project history and the hub file sync need git",
                        on_done=done)

    def _on_project_sync_changed(self, _pid: str) -> None:
        dlg = getattr(self, "_history_dialog", None)
        if dlg is not None:
            dlg.refresh_sync()

    def _apply_tag_lens(self) -> None:
        """Show all projects' tags, or just the active one's (the clutter fix), and
        of the device events only those of the project's curated devices."""
        p = self._project_mgr.active
        self.dashboard.markers.set_lens(
            None if (self._tags_show_all or p is None) else [p.id])
        self._apply_tag_device_lens()

    def _set_tag_lens_all(self, show_all: bool) -> None:
        self._tags_show_all = bool(show_all)
        self._apply_tag_lens()
        self._tag_view_timer.start()

    # -- device lens (only the curated devices' events) ----------------------
    def _active_device_aliases(self) -> frozenset:
        """(uuid, instance_id) of every active local device: the two ids one
        device's tags and channel keys may carry (tag.curated_device_ids). Hub
        devices are not aliased: their one id is the agent's data id, and an
        instance_id need not be unique across machines."""
        return frozenset((getattr(d, "uuid", None) or "", d.instance_id)
                         for d in self.manager.active_devices())

    def _tag_device_lens(self) -> "frozenset | None":
        """The device ids whose unfiled events the views show: the devices behind
        the active project's curated channels; None (no device lens) when the user
        unticked 'Only curated devices' or the project curates nothing (the same
        rule as the source lens: no curation shows everything)."""
        if not self._tags_curated_only:
            return None
        keys = self._curated_source_keys()
        if not keys:
            return None
        return curated_device_ids(keys, self._tag_lens_aliases)

    def _apply_tag_device_lens(self) -> None:
        """(Re)apply the device lens: on a project switch, any curation change
        (Curate, uncurate, a new device's channels, a collaborator's) and when the
        active devices change. A no-op when the set is unchanged."""
        if getattr(self, "_project_mgr", None) is None:
            return
        self._tag_lens_aliases = self._active_device_aliases()
        self.dashboard.markers.set_device_lens(self._tag_device_lens())

    def _on_active_devices_for_tag_lens(self) -> None:
        """active_changed also fires on every sink write: re-apply only when the
        active devices themselves (their ids) changed."""
        if self._active_device_aliases() != getattr(self, "_tag_lens_aliases", None):
            self._apply_tag_device_lens()

    def _set_tag_curated_only(self, on: bool) -> None:
        """The Events dock's 'Only curated devices' toggle (a persisted view choice)."""
        self._tags_curated_only = bool(on)
        self._apply_tag_device_lens()
        self._tag_view_timer.start()

    # -- source lens (the project's curated channels) ------------------------
    def _curated_source_keys(self) -> set:
        """The active project's curated channel keys (empty = no curation). The
        single source of truth for the Sources panel AND Timeline lens."""
        p = self._project_mgr.active
        return p.source_keys() if p is not None else set()

    def _apply_source_lens(self) -> None:
        """Filter the Sources view to the project's curated channels. An empty
        selection means 'no lens' (show all) — so a fresh project isn't blank."""
        keys = self._curated_source_keys()
        self.dashboard.set_source_lens(
            None if (self._sources_show_all or not keys) else keys)
        self._apply_tag_device_lens()          # the device events follow the curation

    def _follow_curation(self) -> None:
        """The active project's curation may have changed under us (a synced
        sources.json, a hub project record): re-apply the Sources lens when its key
        set differs (else no Sources re-render) and the device lens (a no-op when
        unchanged), so the Sources panel and the Events never disagree."""
        keys = self._curated_source_keys()
        lens = None if (self._sources_show_all or not keys) else keys
        if lens != self.dashboard.source_lens:
            self._apply_source_lens()                 # (re-applies the device lens)
        else:
            self._apply_tag_device_lens()

    def _set_source_lens_all(self, show_all: bool) -> None:
        self._sources_show_all = bool(show_all)
        self._apply_source_lens()

    # -- channel display names (the project's relabels) ----------------------
    def _apply_source_names(self) -> None:
        """Install the active project's channel names (source_names.json) in the
        dashboard: every display shows them, data stays keyed by the source key."""
        p = self._project_mgr.active
        self.dashboard.set_display_names(p.source_names() if p is not None else {})

    def _open_source_settings(self, source_key: str) -> None:
        """A source card's ⚙ → the channel's settings: the display name and the
        colour this project gives it. Stored in the project folder, applied at once,
        and nudged to the hub project's collaborators through the file sync
        (DESIGN §8.2)."""
        p = self._project_mgr.active
        port = self.dashboard.source_port(source_key)
        if p is None or port is None:
            self.statusBar().showMessage("Open a project to name its channels", 5000)
            return
        from .docks import SourceSettingsDialog
        stored = channelcolors.read(p.path)
        dlg = SourceSettingsDialog(port, self, stored=stored.colors.get(source_key, ""))
        if not dlg.exec():
            return
        color = dlg.color()
        recoloured = False
        if color:
            done = channelcolors.write(p.path, {source_key: color})
            if done is not None:
                self.dashboard.set_channel_colors(done.colors)
                recoloured = done.wrote
            if done is None or done.colors.get(source_key) != color:
                why = ("cannot be read or written (the log says why)" if done is None
                       else "holds this channel's colour in a newer ferroDAC's form; "
                            "change it there")
                self.statusBar().showMessage(
                    f"The colour was not saved: {channelcolors.FILE_NAME} in the "
                    f"project folder {why}", 10000)
        name = dlg.name()
        self.dashboard.set_display_name(source_key, name)
        p.set_source_name(source_key, name)
        self._refresh_explorer()                           # the Channels group shows it
        sync = getattr(self, "_project_sync", None)
        if sync is None:
            return
        if recoloured:                                     # at once (see _pin_channel_colours)
            sync.sync(p.id, "channel colours")
        else:
            sync.touch(p.id, "channel names")

    # -- channel colours (the project's, source_colors.json) -----------------
    def _apply_source_colours(self) -> None:
        """Install the active project's channel colours (source_colors.json,
        core.channelcolors) in every display, then fix the colours of the channels
        on its dashboards that have none yet (``_pin_channel_colours``)."""
        p = self._project_mgr.active
        self.dashboard.set_channel_colors(
            channelcolors.read(p.path).colors if p is not None else {})
        self._schedule_colour_pins()

    def _schedule_colour_pins(self, *_args) -> None:
        """Fix the shown channels' colours 2 s after the first of a burst of
        changes (routes, a sync's state): a fixed delay, not a debounce, so a device
        that flaps its ports every second cannot put it off for good."""
        timer = getattr(self, "_colour_pin_timer", None)
        if timer is not None and not timer.isActive():
            timer.start()

    def _may_pin_colours(self, p) -> bool:
        """Whether this bench may write colours into project ``p`` unasked. A hub
        project (live or listed from its cache): only while its automatic sync can
        run (hub link up, git, a repo), has succeeded in this session and is not
        running, so the bench holds its colleagues' file before adding to it and
        publishes the addition at once (one that wrote first would give a channel
        another colour than they have; one rolled back to 1.4.2 with the edit
        unpublished would stop on it). A folder with a git remote of its own: never
        (its owner may pull with git itself, which would conflict). Any other project
        has nobody to share with."""
        sync = getattr(self, "_project_sync", None)
        mgr = self._project_mgr
        if mgr.is_on_hub(p.id) or mgr.hub_copy(p.id) is not None:
            return (sync is not None and bool(sync.eligible(p.id))
                    and sync.synced_this_session(p.id) and not sync.in_flight(p.id))
        return not channelcolors.has_git_remote(p.path)

    def _pin_channel_colours(self) -> None:
        """Fix the colour of each channel the dashboard shows that the project has
        no colour for yet: the colour it has on screen goes into the project's
        source_colors.json, so it stays the same across restarts and every bench of
        the project shows it (DESIGN §8.5.13 Q-A5). Where that colour is taken by a
        project colour or another channel of the batch, a free palette colour is
        fixed instead and the channel recoloured (``colors_to_fix``), so no
        duplicate goes into the project. An entry the file holds, even one this
        version cannot draw, is never replaced; channels without a port (a layout's
        route to a source this bench does not have), inputs and processor outputs
        are left out; only where ``_may_pin_colours`` allows it. A hub project's
        sync runs at once."""
        p = self._project_mgr.active
        if p is None or not self._may_pin_colours(p):
            return
        keys = []
        for key in self.dashboard.display_source_keys():
            port = self.dashboard.source_port(key)
            if port is not None and port.kind in ("device", "remote", "historic"):
                keys.append(key)
        fixed = self.dashboard.channel_colors()
        if all(k in fixed for k in keys):
            return
        cur = channelcolors.read(p.path)
        if not cur.writable:                               # unreadable: logged, kept
            return
        self.dashboard.set_channel_colors(cur.colors)       # the file's, if it moved
        held = cur.entries
        new = colors_to_fix([k for k in keys if k not in held])
        if not new:
            return
        done = channelcolors.write(p.path, new, keep_existing=True)
        if done is None or not done.wrote:                 # refused (logged), or nothing
            return
        self.dashboard.set_channel_colors(done.colors)
        sync = getattr(self, "_project_sync", None)
        if sync is not None:
            sync.sync(p.id, "channel colours")

    def _on_device_tag(self, marker) -> None:
        """A device raised a tag (alarm/event) → merge it into the shared TagStore, from
        which charts + the event log update. Runs on the GUI thread (QueuedConnection).
        upsert_LOCAL (not upsert): the device is on THIS box, so this is a LOCAL emission
        that must be announced (tag_changed) and thus published to the hub → reaches
        viewers. Plain upsert stays silent (it's for tags merged from a peer) and would
        leave device tags stranded on the owning box (they never reached other clients)."""
        self.dashboard.markers.upsert_local(marker)

    # -- device → app → device requests (core.interaction) -------------------
    def _device_name_for(self, device_id: str) -> str:
        """A friendly name for a prompt's raising device (by uuid or instance_id),
        falling back to the id — for the inbox/toast card header."""
        for d in self.manager.active_descriptors():
            if device_id in (getattr(d, "uuid", None), d.instance_id):
                return self.dashboard.device_title(d.uuid or d.instance_id, d.name)
        return device_id

    def _on_device_prompt(self, prompt, on_response) -> None:
        """A device raised an operator REQUEST → file it in the shared store (which pops
        the toast + fills the inbox). Runs on the GUI thread (QueuedConnection); the
        driver's on_response is invoked here when the operator answers."""
        self.interactions.add(prompt, on_response)
        if self.interactions.get(prompt.id) is not None:   # not dropped by the flood guard
            self.hub.publish_prompt(prompt)                # mirror to the hub (no-op unless agent)

    def _on_device_prompt_withdrawn(self, prompt_id) -> None:
        """A device RESOLVED its own request (its front panel / another transport answered) →
        retire it from the inbox without this app answering it, so a handled-on-device modal
        doesn't linger as pending. GUI thread (QueuedConnection)."""
        self.interactions.withdraw_ids(prompt_id)
        self.hub.close_prompt(prompt_id, by="device")   # tell viewers it resolved on the device

    def _on_remote_prompt_opened(self, wire) -> None:
        """VIEWER: a device prompt raised on ANOTHER client (its owning agent) → surface it in
        OUR inbox; answering relays back to the owner over the hub. Idempotent by id (the store
        dedups a re-announce / snapshot)."""
        if self._hub_reasks.owns(wire.id):
            return               # our own prompt, re-asked under a new hub id, echoed back
        if self.interactions.get(wire.id) is not None:
            # already in our inbox → our OWN published prompt echoed back to us (we're also a
            # viewer on this hub), or a re-announced remote we already hold. Do NOT re-inject or
            # mark it 'remote' — a local prompt must keep its real driver callback + its tag/close.
            return
        from ..net.prompts import prompt_from_wire
        self._inject_remote_prompt(prompt_from_wire(wire))

    def _inject_remote_prompt(self, prompt) -> None:
        """File a hub-relayed (remote) prompt in the inbox, marked remote: answering it relays
        to the owning agent instead of a local driver. Also the restore path when a relayed
        answer got no Ack (the card comes back with the same relay callback)."""
        self._remote_prompt_ids.add(prompt.id)
        self.interactions.add(
            prompt,
            on_response=lambda answer, p=prompt: self._relay_remote_answer(p, answer),
            relayed=True)        # the owning agent checks the answer again (its kinds)

    def _relay_remote_answer(self, prompt, answer) -> None:
        """A remote card was answered on THIS viewer → relay it to the owning agent. The card
        already left the inbox (resolve dropped it — the store API answers-and-drops in one
        act); stash the prompt until the RespondPrompt Ack so a failed relay can restore it
        instead of vanishing the answer silently (`_on_remote_prompt_ack`)."""
        self._inflight_remote_answers[prompt.id] = prompt
        self.hub.respond_remote_prompt(prompt.id, answer, by=self.hub.actor)

    def _on_remote_prompt_ack(self, prompt_id, ok, detail) -> None:
        """The RespondPrompt Ack for an answer we relayed (§7.3, GUI thread). ok is
        three-valued (see HubPromptWatch.respond): True — delivered to the owning agent
        (its close broadcast withdraws the card everywhere, nothing to do). False — the
        hub REJECTED it: the prompt is gone (answered elsewhere / owner offline), so
        restoring the card would resurrect an unanswerable ghost — surface the failure
        instead (the close that removed it has already fanned out to us). None — no Ack
        at all (hub unreachable): the answer went NOWHERE and the prompt may well still
        be open, so put the card back (same relay callback) for a retry; a reconnect's
        WatchPrompts snapshot re-injects/dedups it either way."""
        prompt = self._inflight_remote_answers.pop(prompt_id, None)
        if ok is True:
            return
        msg = f"⚠ Answer not delivered — {detail or 'request no longer open on the hub'}"
        if ok is None and prompt is not None and self.hub.roles[1]:
            # roles[1]: the viewer relay is still up — a restore is answerable. After a
            # full disconnect the remote cards are retired instead (_retire_remote_prompts).
            self._inject_remote_prompt(prompt)
            msg += " — the request is back in the inbox"
        self.statusBar().showMessage(msg, 8000)

    def _on_remote_prompt_closed(self, prompt_id) -> None:
        """VIEWER: a remote prompt resolved (answered anywhere / device / owner disconnect) →
        withdraw it from our inbox. Also drops any inflight answer stash — a late no-Ack
        result must not restore a card the hub just declared closed.

        A close of one of OUR OWN still-open prompts (we are agent and viewer) is only its
        echo: the hub id it had before a refused answer re-asked it (G12), or the hub
        closing our prompts when our agent session dropped (the agent re-publishes them on
        reconnect). Our prompt stays open here; only we resolve it."""
        if self._hub_reasks.owns(prompt_id) or (
                prompt_id not in self._remote_prompt_ids
                and self.interactions.get(prompt_id) is not None):
            return
        self.interactions.withdraw_ids(prompt_id)
        self._remote_prompt_ids.discard(prompt_id)
        self._inflight_remote_answers.pop(prompt_id, None)

    def _retire_remote_prompts(self) -> None:
        """The hub relay is gone (disconnect / link drop) → retire any remote prompt cards, which
        can no longer be answered, rather than leave dead entries that silently no-op on a click."""
        self._inflight_remote_answers.clear()   # nothing to restore once the relay is gone
        if self._remote_prompt_ids:
            self.interactions.withdraw_ids(*self._remote_prompt_ids)
            self._remote_prompt_ids.clear()

    def _republish_local_prompts(self) -> None:
        """Hub (re)connected → re-publish OUR still-open prompts, so a viewer that joins (or
        rejoins after a hub restart) sees them; publish_prompt no-ops unless we're an agent.
        CRITICAL SEAM: pending() also holds REMOTE-INJECTED prompts (ones we surfaced as a
        viewer) — re-publishing those would echo another agent's prompts back as OURS, so
        only prompts we own (not in _remote_prompt_ids) go up. Below this, the agent's own
        session keeps an open-prompt mirror it replays on every RECONNECT (net.agent), so
        this seeds each fresh connection and the mirror heals every blip thereafter."""
        for prompt in self.interactions.pending():
            if prompt.id not in self._remote_prompt_ids:
                self.hub.publish_prompt(prompt)

    def _on_agent_prompt_answered(self, prompt_id, answer, by) -> None:
        """AGENT: a viewer answered a prompt WE own (over the hub) → resolve it in the local
        store, which fires the driver's on_response (→ RESPOND to the device) and broadcasts the
        resolution to every surface. first-responder-wins: a no-op if already answered.

        The store checks the answer against the prompt's kind like any other (G12). A
        refused one leaves the prompt open here (the store logged it, _on_prompt_refused
        says it); the hub already acked it to the viewer and cannot carry a refusal back,
        so the prompt is closed on the hub as "refused: <reason>" and the same question
        asked again under a new hub id: every viewer, 1.4.0 included, gets the card back.
        Paced to one re-ask per prompt per second (HubReasks); the new id is known to
        HubReasks before our own viewer's echo of it is handled."""
        who = f"hub:{by}" if by else "hub"
        try:
            self.interactions.resolve(prompt_id, answer, by=who)
        except AnswerRefused as exc:
            self._hub_reasks.refused(prompt_id, f"refused: {exc}", who)

    def _on_device_removed(self, ids) -> None:
        """A device was removed → withdraw its still-open requests (no answer, no callback
        into the now-dead driver). ids = (uuid, instance_id); a prompt carries whichever is
        its data_id, so match on both."""
        uuid, instance_id = ids
        idset = {uuid, instance_id}
        gone = [p.id for p in self.interactions.pending() if p.device_id in idset]
        self.interactions.withdraw(uuid, instance_id)
        for pid in gone:      # AGENT: close them on the hub too, else viewers keep ghost cards
            self.hub.close_prompt(pid, by="device removed")

    def _device_title(self, instance_id: str) -> str:
        """A device of this computer as a heading or a message names it: told apart from
        a same-named one (DESIGN §6.2); its id when the manager has no descriptor."""
        desc = self.manager.descriptor(instance_id)
        if desc is None:
            return instance_id
        return self.dashboard.device_title(desc.uuid or instance_id, desc.name)

    def _on_device_op_failed(self, instance_id, what, message) -> None:
        """A device op failed (manager.device_op_failed): show it in the status bar
        for 8 s, under the device's name (its id when the manager has no descriptor).
        A failed write or option change also stays in the device's last_error until
        that sink or option next succeeds (or the device reconnects)."""
        name = self._device_title(instance_id)
        self.statusBar().showMessage(f"⚠ {name}: {what} failed — {message}", 8000)

    def _note_saved_outputs(self, instance_id) -> None:
        """A restore remembered a device's saved outputs. Collect the ids and show ONE
        notice on the next event-loop turn (0 ms), so a restore of several devices gives
        one message and it lands after open_session's own "Loaded …" status."""
        if instance_id not in self._saved_notice_ids:
            self._saved_notice_ids.append(instance_id)
        if len(self._saved_notice_ids) == 1:
            QTimer.singleShot(0, self, self._show_saved_outputs_notice)

    def _show_saved_outputs_notice(self) -> None:
        """Status message (15 s) + log line listing the saved outputs that differ from
        the instruments' current values; nothing when none differ."""
        ids, self._saved_notice_ids = self._saved_notice_ids, []
        parts = []
        for iid in ids:
            items = self.manager.saved_outputs(iid)
            if not items:
                continue
            desc = self.manager.descriptor(iid)
            units = sink_units(desc)
            vals = ", ".join(f"{sid}={sink_value_text(saved, units.get(sid, ''))}"
                             for sid, _name, saved, _cur in items)
            parts.append(f"{self._device_title(iid)} ({vals})")
        if not parts:
            return
        msg = (f"Saved outputs not applied: {'; '.join(parts)} — open the device's "
               f"Configure… (⚙) to apply")
        logging.getLogger("ferrodac").info(msg)
        left_off = self._left_off_line.text        # the same open's line about devices
        if left_off and left_off in self.statusBar().currentMessage():   # left off stays
            msg = f"{left_off} {msg}"
        self.statusBar().showMessage(msg, 15000)

    def _note_devices_left_off(self, devices: list) -> None:
        """The session being opened lists devices it knows only by the port they had,
        under ids this computer does not know: the manager left them off
        (DeviceManager.request_devices). The open's own status message says so
        (_take_layout_notice), and that data recorded from now on is not under the
        layout's id: after a lost device registry that is where the device's earlier
        data is. Not of a device this computer has a uuid for: added, it goes on under
        that one. A device that runs here is named only when the layout (imported by
        now) has a route of the other id: that chart does not show this device."""
        off = [name for name, running, _uuid, _known in devices if not running]
        new = [name for name, running, _uuid, known in devices if not running and not known]
        on = [name for name, running, uuid, _known in devices
              if running and self.dashboard.routes_device(uuid)]

        def named(names):
            return ", ".join(names[:3]) + (f" (+{len(names) - 3} more)" if len(names) > 3
                                           else "")
        parts = []
        if off:
            parts.append(
                f"Not switched on: {named(off)} — known only by its port, which may have "
                "another instrument here. Add it with 🔌 Devices"
                + (f" ({'it' if len(new) == len(off) else 'one new here'} gets its own "
                   "id; earlier data keeps the old one)." if new else "."))
        if on:
            parts.append(f"{named(on)} runs here under this computer's own id, not the "
                         "one this layout's channels use.")
        self._left_off_notice = " ".join(parts)

    def _on_prompt_added(self, prompt) -> None:
        """A new request arrived → offer it to the non-blocking arrival toast (which keeps a
        visible critical banner up rather than let a routine arrival replace it; that one
        still lands in the inbox and the status bar below) and (for a critical one) surface
        the Requests inbox. Never a hard modal — the operator can keep working."""
        self._requests_toast.offer(prompt)
        if prompt.is_critical:
            self.requests_dock.show()
            self.requests_dock.raise_()
        # a badge/hint in the status bar so the count is visible even with the dock hidden
        self.statusBar().showMessage(
            f"Device request: {self._device_name_for(prompt.device_id)} — "
            f"{prompt.title or prompt.question}", 8000)

    def _on_prompt_resolved(self, entry) -> None:
        """A request was answered (by ANY surface) → drop an origin=device provenance TAG
        recording the outcome + who answered, so the timeline carries the interaction as a
        fact (reuses the tag path, like an emitted device event)."""
        prompt = entry.prompt
        answer = entry.answer
        if prompt.id in self._remote_prompt_ids:
            # a hub-injected (remote) prompt answered on THIS viewer: the answer already relayed
            # to the OWNING agent (via on_response), which emits the provenance tag + broadcasts
            # the close. We must NOT double-record it here.
            self._remote_prompt_ids.discard(prompt.id)
            return
        if answer is True:
            shown = "Yes"
        elif answer is False:
            shown = "No"
        elif answer is None:
            shown = "(no answer)"
        else:
            shown = str(answer)
        ok = getattr(entry, "ok", True)
        # The tag must not claim the device acted on the answer if its callback threw
        # (e.g. the ack write failed on a flaky link) — the audit record stays honest.
        failed = "" if ok else "  ⚠ device ack FAILED"
        self.dashboard.markers.add(
            entry.answered_at or time.time(),
            label=f"↩ {shown}" + ("" if ok else " ⚠"),
            comment=(f"{prompt.title or prompt.question} — answered by "
                     f"{entry.answered_by}{failed}"),
            kind="interaction", origin_kind=ORIGIN_DEVICE, origin_id=prompt.device_id,
            scope=f"device:{prompt.device_id}", severity=prompt.severity,
            payload={"prompt_id": prompt.id, "kind": prompt.kind, "answer": answer,
                     "answered_by": entry.answered_by, "question": prompt.question,
                     "ok": ok},
            immutable=True)
        # AGENT: broadcast the resolution over the hub so every viewer withdraws it (no-op
        # unless we're an agent). This is the close that closes it everywhere.
        self.hub.close_prompt(prompt.id, shown, entry.answered_by)

    def _on_prompt_refused(self, prompt, by, reason) -> None:
        """An answer did not fit its request's kind and was refused (any surface; the store
        logged it). The request is still open: say so where it is seen. A refused hub
        answer is also re-asked on the hub (_on_agent_prompt_answered)."""
        self.statusBar().showMessage(
            f"⚠ Answer refused — {self._device_name_for(prompt.device_id)}: "
            f"{prompt.title or prompt.question} — {reason} (from {by}); "
            f"the request is still open", 20000)

    def _refresh_requests_badge(self) -> None:
        """Keep the Requests dock title showing the pending count (a persistent badge)."""
        n = self.interactions.count()
        self.requests_dock.setWindowTitle(f"Requests ({n})" if n else "Requests")

    def _curate_new_device(self, instance_id: str) -> None:
        """A just-added device's channels join the active project's curated list, so a
        CURATED project doesn't silently hide a device you just plugged in (#6). Only
        fires on an explicit user add (not restore/reconnect), and only for a project
        that already has a lens — a show-all project already shows the new channels.
        Never re-adds a channel that's still in the list (curated-out ones stay out;
        this only appends the device's channels not already present)."""
        dev = next((d for d in self.manager.active_devices()
                    if d.instance_id == instance_id), None)
        if dev is None:
            return
        d = dev.describe()
        ids = [s.id for s in d.sources]
        if d.uuid and getattr(dev, "channels_follow_hardware", False):
            # as offered, before it connects: a gauge its first look finds is new then
            self._note_channels(d.uuid, set(ids))
        self._curate_soon([f"{d.uuid or d.instance_id}/{i}" for i in ids])

    def _curate_soon(self, keys) -> None:
        """Add channels a device here just got to the active project's curated list, one
        tick later (not in the middle of the add), if it has one: a show-all project
        shows them already. The dashboard learns of them first, so the Workspace lists
        them by name; its own rebuild is queued and comes too late for that (until
        1.4.6 the channels were looked up there, so an added device's were never
        found, and a curated project hid the device)."""
        def apply():
            if self._curated_source_keys():
                self.dashboard.refresh_ports()
                self._curate_keys(keys)
        if keys:
            QTimer.singleShot(0, self, apply)

    def _curate_remote_device(self, uuid: str) -> None:
        """A hub device this client asked to onboard (Devices ▸ another client's device,
        or the control API) is active → auto-curate its channels, like a local add
        (manager.device_added). HubController.remote_device_added drives it once the
        device's ports exist here; another bench's devices are never curated this way."""
        self._curate_dev_id(uuid)

    def _curate_dev_id(self, dev_id: str) -> None:
        """Append device `dev_id`'s channels to the active project's lens (so a curated
        project doesn't silently hide a just-arrived device). No-op for a show-all
        project or when every channel is already listed; never re-adds a curated-out one."""
        self._curate_keys([sp.key for sp in self.dashboard.source_ports()
                           if sp.key.split("/", 1)[0] == dev_id
                           and getattr(sp, "kind", "") in ("device", "remote")])

    def _curate_keys(self, keys) -> None:
        """Append the channels ``keys`` to the active project's lens (_curate_dev_id)."""
        proj = self._project_mgr.active
        existing = proj.source_keys() if proj is not None else set()
        to_add = [k for k in keys if k not in existing]
        if not existing or not to_add:
            return
        proj.curate(add=to_add)
        self._apply_source_lens()
        self._refresh_explorer()
        self._republish_active_if_hub()

    def _channel_looks(self) -> dict:
        """{device uuid: the source ids it had when last looked at}, for the devices
        whose channels are what is plugged in (_curate_new_channels); kept in the app's
        settings, so a gauge plugged in while the app was closed is noticed."""
        if self._looks is None:
            try:
                raw = json.loads(app_settings().value(_CHANNEL_LOOKS, "") or "{}")
                self._looks = {str(k): {str(c) for c in v} for k, v in raw.items()}
            except (ValueError, TypeError, AttributeError):    # unreadable: start again
                self._looks = {}
        return self._looks

    def _note_channels(self, uuid: str, ids: set) -> "set | None":
        """Remember that the device has the channels ``ids``; what is new since the last
        look, or None at the first one."""
        looks = self._channel_looks()
        last = looks.get(uuid)
        if ids != last:
            looks[uuid] = set(ids)
            app_settings().setValue(_CHANNEL_LOOKS, json.dumps(
                {k: sorted(v) for k, v in looks.items()}))
        return None if last is None else ids - last

    def _curate_new_channels(self) -> None:
        """A gauge was plugged into a controller here since the last look: say so, and
        add its channel to the active project's curated list if that shows the
        controller, or the controller had no channel at all. Otherwise the project would
        hide it. Only for drivers whose channels are what is plugged in
        (``channels_follow_hardware``): others learn their channels as they connect, or
        show a placeholder until they do, and a new one there says nothing about what
        somebody curated out. A device met for the first time adds nothing. Runs on
        every active_changed."""
        if getattr(self, "_project_mgr", None) is None:      # still being built
            return
        shown = {k.split("/", 1)[0] for k in self._curated_source_keys()}
        add, texts = [], []
        for dev in self.manager.active_devices():
            if not getattr(dev, "channels_follow_hardware", False):
                continue
            d = dev.describe()
            if not d.uuid or d.status != Status.CONNECTED:
                continue
            ids = {s.id for s in d.sources}
            new = self._note_channels(d.uuid, ids)
            if not new:
                continue
            if d.uuid in shown or new == ids:
                add += [f"{d.uuid}/{s.id}" for s in d.sources if s.id in new]
            names = [s.name for s in d.sources if s.id in new]
            texts.append(f"{self.dashboard.device_title(d.uuid, d.name)}: new channel"
                         f"{'s' if len(names) > 1 else ''} {', '.join(names)}")
        if texts:
            self.statusBar().showMessage("; ".join(texts), 10000)
        self._curate_soon(add)

    def _curate_sources(self) -> None:
        """Pick which channels this project shows (a lens over the catalog)."""
        p = self._project_mgr.active
        if p is None:
            return
        was = p.source_keys()
        dlg = _SourceCurateDialog(self.dashboard.source_ports(), was, self)
        if dlg.exec():                             # (what a colleague curated while it was
            picked = dlg.selected_keys()           # open stays)
            p.curate(add=[k for k in picked if k not in was], remove=was - set(picked))
            self._apply_source_lens()
            self._refresh_explorer()               # the Channels group reflects it
            self._republish_active_if_hub()        # sync the lens if it's a hub project

    # -- global tags (one catalog, filtered by the active project lens) ------
    def _global_tags_path(self) -> str:
        return os.path.join(self._app_dir(), "tags.json")

    def _tags_durable(self):
        """The tags.json file helper (core.recordkind.DurableJson), for the current
        app dir; it carries the session's clean-load / .bak / save-blocked state."""
        from ..core.recordkind import DurableJson
        path = self._global_tags_path()
        f = self._tags_file
        if f is None or f.path != path:
            f = self._tags_file = DurableJson(path, label="Tag catalog", noun="tag",
                                              on_save_error=self._warn_tag_save)
        return f

    def _load_global_tags(self) -> None:
        """Load tags.json into the catalog without ever losing it to a bad file.

        * Unreadable (I/O error, bad JSON, not a list): the file is moved aside to
          ``tags.json.corrupt-<stamp>``, the catalog is restored from
          ``tags.json.bak`` when that parses, the user is told, and the legacy
          migration is NOT run (it would save an old session's markers over it).
        * Partly readable: the readable tags load, the unreadable entries are kept
          verbatim for the next save, a ``tags.json.partial-<stamp>`` copy is
          taken and the user is told.
        * Clean: marks the load clean, so the session's first save backs the file
          up to ``tags.json.bak``.

        The file handling is core.recordkind.DurableJson (DESIGN §18.2).
        """
        markers = self.dashboard.markers
        _value, status = self._tags_durable().load(
            lambda raw: (None, *markers.from_list(raw)))
        if status.message:
            self._report_tags_problem(status.message)
        if status.state != "missing":
            return
        # one-time migration (no tags.json yet): lift markers embedded in a legacy
        # session / working layout into the global tag store.
        for src in (os.path.join(self._app_dir(), "session.json"),
                    self._project_mgr.active.working_path):
            if src and os.path.exists(src):
                try:
                    with open(src, encoding="utf-8") as fh:
                        embedded = json.load(fh).get("layout", {}).get("markers", [])
                except Exception:                   # noqa: BLE001
                    embedded = []
                if embedded:
                    try:
                        markers.from_list(embedded)
                    except ValueError:              # not a list → nothing to lift
                        continue
                    self._save_global_tags()
                    return

    # -- samples (DESIGN §18.2): <app dir>/samples.json, synced like tags ------
    def _setup_samples(self) -> None:
        """Load the sample catalog, save it (debounced) on every change, sync it
        through the hub like tags, and stamp new tags with the sample whose span
        covers their time (core.samples.current_sample_at)."""
        import socket

        from ..core.samples import SampleStore, current_sample_at, samples_path
        store = SampleStore(samples_path(self._app_dir()),
                            origin_id=f"ferrodac@{socket.gethostname()}",
                            on_save_error=self._warn_sample_save)
        status = store.load()                        # problems are logged by the store
        self.samples = store
        self._samples_problem = None                 # the load problem shown, if any
        if status.message:                           # …and shown, like tags.json's
            self._report_samples_problem(status.message)
        self._sample_save_timer = QTimer(self)
        self._sample_save_timer.setSingleShot(True)
        self._sample_save_timer.setInterval(1000)
        self._sample_save_timer.timeout.connect(self._save_samples)
        store.add_listener(lambda _s, _local: self._sample_save_timer.start())
        markers = self.dashboard.markers
        origin = store.origin_id                     # the current sample is PER MACHINE
        markers.set_sample_resolver(lambda t: current_sample_at(markers, t, origin))
        self.hub.set_samples(store)

    def _save_samples(self) -> None:
        store = getattr(self, "samples", None)
        if store is not None:
            store.save()

    def _report_samples_problem(self, msg: str) -> None:
        """A samples.json load problem (quarantined / partly read / restored from
        .bak): kept in ``_samples_problem`` and shown in a non-modal box on the next
        event-loop turn, like a tags.json problem. The store already logged it."""
        self._samples_problem = msg
        QTimer.singleShot(0, self, self._show_samples_problem)

    def _hub_configured(self) -> bool:
        """A hub is set up on this PC (connected now, or an address remembered from
        a connect): with none attached, its data could not be checked (§22 I-16)."""
        hub = getattr(self, "hub", None)
        if getattr(hub, "addr", ""):
            return True
        return bool(app_settings().value("hub/addr", "", type=str))

    def _show_export_failure(self, msg: str) -> None:
        """An explicit export (File ▸ Export, a recording card's export) that failed
        — e.g. hub data it should hold could not be read (§22 I-16): the reason in a
        non-modal box the user cannot miss, and in the status bar. Kept in
        ``_export_failure_box`` (the last one shown)."""
        text = f"Export failed: {msg}"
        self.statusBar().showMessage(text, 30000)
        box = QMessageBox(QMessageBox.Icon.Warning, "Export failed", text,
                          QMessageBox.StandardButton.Ok, self)
        box.setInformativeText("The recorded data is still in the store; export "
                               "again once the cause is fixed.")
        box.setModal(False)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._export_failure_box = box
        box.show()

    def _show_samples_problem(self) -> None:
        box = QMessageBox(QMessageBox.Icon.Warning, "Sample catalog",
                          self._samples_problem or "",
                          QMessageBox.StandardButton.Ok, self)
        box.setModal(False)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        box.show()

    def _setup_sample_ui(self) -> None:
        """The sample UI (DESIGN §18.2): the "Sample:" chooser in the Events dock,
        the navigator's Samples section and its verbs, and the Events filter's
        sample names. Runs once the navigator exists. A deleted sample mounted on
        this machine is unmounted (its span closed; see _on_sample_record)."""
        from .samples import SampleChooser
        store = self.samples
        self._sample_ui_timer = QTimer(self)          # coalesce a burst (a hub snapshot)
        self._sample_ui_timer.setSingleShot(True)
        self._sample_ui_timer.setInterval(50)
        self._sample_ui_timer.timeout.connect(self._on_samples_changed_ui)
        store.add_listener(self._on_sample_record)    # before the chooser's listener
        self.sample_chooser = SampleChooser(
            store, self.dashboard.markers,
            on_current_changed=lambda _sid: self._sample_ui_timer.start())
        self.events_panel.set_sample_chooser(self.sample_chooser)
        from typing import cast
        a = cast(ProjectActions, self.navigator.actions)
        a.sample_store = lambda: getattr(self, "samples", None)
        a.current_sample = self.current_sample
        a.add_sample = self._add_sample
        a.edit_sample = lambda sid: self._navigator_edit("edit_sample", {"id": sid})
        a.remove_sample = lambda sid: self._navigator_edit("remove_sample", {"id": sid})
        a.set_current_sample = self.set_current_sample
        a.clear_current_sample = lambda: self.set_current_sample(None)
        self.navigator.refresh()

    def _on_sample_record(self, s, local: bool) -> None:
        """Every sample change (local or a peer's): unmount a deleted sample that
        THIS machine has mounted, then refresh the sample views (coalesced).

        Only this machine's own span is ever closed (spans are per machine), so
        each span has one writer and no two machines race to close it with their
        own t_end. A peer's tombstone closes a legacy span (one with no origin_id,
        shared by every machine) only on the machine that deleted the sample:
        the others receive that edit through tag sync."""
        if s.deleted:
            from ..core.samples import close_current, current_span_at
            from ..core.tag import REF_SAMPLE, ref_ids
            markers = self.dashboard.markers
            origin = self.samples.origin_id
            now = time.time()
            span = current_span_at(markers, now, origin)
            if (span is not None and s.id in ref_ids(span, REF_SAMPLE)
                    and (local or span.origin_id == origin)):
                close_current(markers, now, origin)
        timer = getattr(self, "_sample_ui_timer", None)
        if timer is not None:
            timer.start()

    def _on_samples_changed_ui(self) -> None:
        self._refresh_explorer()
        self.events_panel.refresh_names()

    def current_sample(self) -> "str | None":
        """The sample mounted now ON THIS MACHINE (from its ``sample`` span tags;
        a peer's spans are data, not this setup's mount), or None."""
        from ..core.samples import current_sample_at
        store = getattr(self, "samples", None)
        origin = store.origin_id if store is not None else None
        return current_sample_at(self.dashboard.markers, time.time(), origin)

    def set_current_sample(self, sid: "str | None") -> "str | None":
        """Mount ``sid`` now (None = unmount): opens/closes the ``sample`` span
        tags. Returns the new span tag's id, or None. ValueError for a sample
        that is not live."""
        from .samples import set_current
        tag = set_current(self.dashboard.markers, self.samples, sid)
        chooser = getattr(self, "sample_chooser", None)
        if chooser is not None:
            chooser.refresh()
        return tag

    def _add_sample(self) -> None:
        from .samples import SampleDialog
        dlg = SampleDialog(self.samples, None, self)
        if dlg.exec() and dlg.sample_id:
            self.statusBar().showMessage(
                f"Sample “{self.samples.name_of(dlg.sample_id)}” added", 4000)

    def _report_tags_problem(self, msg: str) -> None:
        """Record a tag-catalog load problem (``_tags_problem``), log it as a
        WARNING and show it in a non-modal box on the next event-loop turn, so
        it never blocks startup."""
        self._tags_problem = msg
        logging.getLogger("ferrodac").warning("%s", msg)
        QTimer.singleShot(0, self, self._show_tags_problem)

    def _show_tags_problem(self) -> None:
        box = QMessageBox(QMessageBox.Warning, "Tag catalog", self._tags_problem or "",
                          QMessageBox.Ok, self)
        box.setModal(False)
        box.setAttribute(Qt.WA_DeleteOnClose, True)
        box.show()

    def _schedule_tag_save(self):
        if getattr(self, "_autosave_on", False):
            self._tag_save_timer.start()

    def _save_global_tags(self):
        """Write the catalog to tags.json durably: a temp file, flushed and
        fsynced, then an atomic replace. The session's first save after a CLEAN
        load first copies the existing tags.json to tags.json.bak. Each failure
        is shown in the status bar; it is logged as a warning (with the
        traceback) once per session."""
        self._tags_durable().save(self.dashboard.markers.to_list())

    # -- the tag view: hidden tags / groups + the two lens toggles -------------
    def _tag_view_path(self) -> str:
        return os.path.join(self._app_dir(), "tag_view.json")

    def _tag_device_names(self, axis: str = "device") -> dict:
        """{value: display name} for one Events filter axis: origin_id → device
        name (the device filter and the search), sample id → sample name ("(deleted
        sample)" / "(unknown sample)" for a dangling ref); other axes show values.
        Devices that share a name are told apart (DESIGN §6.2), a colleague's and a
        recorded one among them."""
        if axis == "sample":
            store = getattr(self, "samples", None)
            if store is None:
                return {}
            return {sid: store.name_of(sid)
                    for sid in self.dashboard.markers.sample_ids()}
        if axis != "device":
            return {}
        return ({d.data_id: d.name for d in self.manager.active_devices()}
                | self.dashboard.clashing_devices())

    def _load_tag_view(self) -> None:
        """Restore the per-machine tag view. A preference, never synced; a bad file
        is logged and ignored (the next change overwrites it)."""
        path = self._tag_view_path()
        if not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            logging.getLogger("ferrodac").warning("tag view %s not read: %s", path, exc)
            return
        if not isinstance(data, dict):
            return
        self.dashboard.markers.load_view_state(data)
        if "show_all" in data and getattr(self, "events_panel", None) is not None:
            self._tags_show_all = bool(data["show_all"])
            self.events_panel.set_show_all(self._tags_show_all)
            self._apply_tag_lens()
        if "curated_only" in data and getattr(self, "events_panel", None) is not None:
            self._tags_curated_only = bool(data["curated_only"])   # absent = on
            self.events_panel.set_curated_only(self._tags_curated_only)
            self._apply_tag_device_lens()

    def _save_tag_view(self) -> None:
        data = dict(self.dashboard.markers.view_state(), show_all=self._tags_show_all,
                    curated_only=self._tags_curated_only)
        path = self._tag_view_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=1)
            os.replace(tmp, path)                    # atomic, like tags.json
        except OSError as exc:
            logging.getLogger("ferrodac").warning("tag view %s not saved: %s", path, exc)

    def _warn_tag_save(self, path: str) -> None:
        self.statusBar().showMessage("Tag catalog NOT saved — see the log", 10000)
        if not self._tags_save_warned:
            self._tags_save_warned = True
            logging.getLogger("ferrodac").warning(
                "could not save the tag catalog to %s", path, exc_info=True)

    def _warn_sample_save(self, path: str) -> None:
        """A failed samples.json save (called inside DurableJson's except block):
        visible in the status bar, logged with the traceback once per session."""
        self.statusBar().showMessage("Sample catalog NOT saved — see the log", 10000)
        if not getattr(self, "_samples_save_warned", False):
            self._samples_save_warned = True
            logging.getLogger("ferrodac").warning(
                "could not save the sample catalog to %s", path, exc_info=True)

    def _migrate_legacy_session(self) -> None:
        """Carry an existing global session.json into the Default project's
        working layout, so upgrading users keep their dashboard (zero migration)."""
        legacy = os.path.join(self._app_dir(), "session.json")
        p = self._project_mgr.active
        if p is not None and os.path.exists(legacy) and not os.path.exists(p.working_path):
            try:
                shutil.copy2(legacy, p.working_path)
            except Exception:                       # noqa: BLE001
                pass

    def _update_project_title(self) -> None:
        self._update_window_title()
        self._refresh_explorer()
        self._push_campaign()
        if getattr(self, "procedures", None) is not None:
            self.procedures.refresh_project()       # the span bounds the watch windows

    def _update_window_title(self) -> None:
        """"ferroDAC — <project> — <layout>", and the project's campaign span: the
        open layout is always named, so a layout forked by Save arrangement as new
        layout stays visible (DESIGN §8.5.10)."""
        mgr = getattr(self, "_project_mgr", None)
        p = mgr.active if mgr is not None else None
        title = "ferroDAC"
        if p is not None:
            title += f" — {p.name}"
            path = self._active_layout_path
            if path:
                title += f" — {os.path.splitext(os.path.basename(path))[0]}"
            if p.span_text:                     # WHEN this project's data was taken (§8.3)
                title += f"  ·  {p.span_text}"
        self.setWindowTitle(title)

    # -- campaign span (DESIGN §8.3) ------------------------------------------
    def _campaign(self, p=None):
        """``(t0, t1 | None, name)`` of a project's campaign span (the active one by
        default), or None when it has none (a project from before the field)."""
        p = p if p is not None else self._project_mgr.active
        if p is None:
            return None
        t0, t1 = p.span
        return (t0, t1, p.name) if t0 else None

    def _land_on_campaign(self, p) -> None:
        """A FINISHED campaign parks the shared clock on its span and frames the
        charts, so a project opened years later lands on its data instead of the
        live tail. An open one (still measuring) or none leaves the clock live: when
        the clock is still on the park an earlier landing made (the user has not
        navigated since — ``nav`` unchanged), it goes back to live with the window
        it had before that landing, so Run at… / ▶ Run at head never use another
        project's span. A park the user made is left alone."""
        tc = self.time_context
        if tc is None:
            return
        c = self._campaign(p)
        land: dict = getattr(self, "_landing", None) or {}
        on_landing = bool(land) and not tc.following and tc.nav == land.get("nav")
        if c is None or c[1] is None:
            self._landing = None
            if on_landing:
                tc.width, tc.anchor = land["width"], land["anchor"]
                tc.follow_now()
            return
        t0, t1, _name = c
        prior = land if on_landing else {"width": tc.width, "anchor": tc.anchor}
        tc.park_window(t0, t1)
        self.dashboard.zoom_to(t0, t1)
        self._landing = {"nav": tc.nav, "width": prior["width"],
                         "anchor": prior["anchor"]}

    def _push_campaign(self) -> None:
        """Hand the active span to the Timeline's ribbon band, if it is open."""
        win = getattr(self, "_timeline_win", None)
        if win is not None:
            win.set_campaign(self._campaign())

    def _edit_campaign(self, pid=None) -> None:
        """Project ▸ Campaign… / the navigator's 🗓: edit when a project's measurements
        ran. Editing the ACTIVE project's span re-lands on it when it is finished."""
        mgr = self._project_mgr
        p = mgr.get(pid) if pid else mgr.active
        if p is None:
            return
        from .campaign import CampaignDialog
        tc = self.time_context
        dlg = CampaignDialog(p.name, *p.span, parent=self,
                             window_fn=(lambda: tc.window) if tc is not None else None)
        if not dlg.exec():
            return
        t0, t1 = dlg.values()
        if not p.set_span(t0, t1):
            return
        self._update_project_title()               # title + navigator + ribbon band
        self._republish_if_hub(p)                  # THIS project, active or not
        if mgr.active is not None and mgr.active.id == p.id:
            self._land_on_campaign(p)

    def _add_project(self) -> None:
        """Pick a folder. If it IS already a project, adopt it in place. Otherwise
        treat it as a LOCATION and create a dedicated `<location>/<name>/` subfolder
        for the project — so picking a big/system folder (e.g. /home) can never turn
        the whole tree into a project repo."""
        from ..core.projects import _safe, is_project, unsafe_project_dir
        folder = QFileDialog.getExistingDirectory(self, "Project location")
        if not folder:
            return
        if is_project(folder):                            # pointed AT an existing project
            p = self._track_project(folder)
            if p is None:
                return
        else:
            name, ok = QInputDialog.getText(self, "New project", "Project name:",
                                            text="My Project")
            if not ok or not name.strip():
                return
            reason = unsafe_project_dir(folder)
            # a system/home ROOT is fine as a LOCATION (we make a subfolder in it),
            # but not as the project itself — the subfolder keeps it contained.
            dest = os.path.join(folder, _safe(name.strip()) or "project")
            if unsafe_project_dir(dest):                  # e.g. picked "/" → dest still a root
                QMessageBox.warning(self, "Pick another location", reason or
                                    "That location can't hold a project folder.")
                return
            if is_project(dest):                          # the subfolder is already a project
                p = self._track_project(dest)
                if p is None:
                    return
            elif os.path.isdir(dest) and os.listdir(dest):
                QMessageBox.warning(
                    self, "Folder in use",
                    f"“{dest}” already exists and isn't empty — pick another name.")
                return
            else:
                try:
                    p = self._project_mgr.track(dest, name.strip())   # create the subfolder
                except ValueError as exc:
                    QMessageBox.warning(self, "Can't create project", str(exc))
                    return
        self._refresh_explorer()
        self._switch_project(p.id)

    def _track_project(self, folder: str):
        """Adopt the existing project in ``folder``; None (and the user told why)
        when it holds the Lab, which this version never opens."""
        try:
            return self._project_mgr.track(folder)
        except ReservedProjectError as exc:
            QMessageBox.warning(self, "Can't open project", str(exc))
            return None

    def _add_project_hub(self) -> None:
        """Create a NEW project on the hub (opt-in). It's published as a record; the
        hub materialises a folder and echoes it back as a ☁ project. We apply it
        optimistically so it appears at once, then switch to it."""
        if not self.hub.connected:
            self.statusBar().showMessage("Connect to a hub first (☁ Hub).", 6000)
            return
        name, ok = QInputDialog.getText(self, "New hub project", "Project name:")
        if not ok or not name.strip():
            return
        import uuid
        rec = {"id": uuid.uuid4().hex, "name": name.strip(), "version": 1,
               "sources": [], "windows": [], "layouts": {}, "deleted": False}
        # optimistic local: ours, not the hub's — its echo is applied whatever it holds
        self._project_mgr.apply_hub_record(rec, optimistic=True)
        self.hub.publish_project(rec)                     # push up (echo is idempotent)
        self._refresh_explorer()
        self._switch_project(rec["id"])

    def _share_project(self, pid: str) -> None:
        """Promote (MOVE) a LOCAL project to the hub: publish its record, render it
        as a ☁ project (same id) and untrack the local entry — the local folder
        stays on disk as a backup; the ☁ copy (its hub_cache folder) is the one
        worked in from now on, offline too. The record carries the dashboard (a
        named layout bound to it first, _layout_for_share), and the binding moves
        to the ☁ copy with it (_move_binding_to_hub_copy)."""
        if not self.hub.connected:
            self.statusBar().showMessage("Connect to a hub first (☁ Hub).", 6000)
            return
        p = self._project_mgr.get(pid)
        path = p.path if p is not None else None
        stem = (self._layout_for_share(p)
                if p is not None and not getattr(p, "is_hub", False) else None)
        notice = self._take_layout_notice()

        def do_share():                                   # GUI thread: fast, in-memory
            rec = self._project_mgr.share_to_hub(pid)
            if not rec:
                return
            # now a ☁ project (same id); optimistic: the hub's answer is applied
            self._hub_records.removed(pid)                # (shared before: a new start)
            self._project_mgr.apply_hub_record(rec, optimistic=True)
            self._project_mgr.untrack(pid)                # drop the local entry
            self._move_binding_to_hub_copy(pid, path, stem)
            self.hub.publish_project(rec)                 # async publish (own channel)
            if path:                                      # push once the hub provisions a repo
                self._pending_share[pid] = path
            self._refresh_explorer()
            self.statusBar().showMessage(
                f"Shared “{rec.get('name')}” — provisioning its repo…"
                + (f" {notice}" if notice else ""), 10000 if notice else 5000)

        if path:
            # Commit current content OFF the GUI thread, through the per-repo git queue
            # (after any git op already queued on this folder): a chain of git
            # subprocesses (init/config/add/status/commit) can block for an unbounded
            # time (a slow or networked filesystem, an index lock, slow process
            # spawn), and the watchdog caught it freezing the paint thread. Share the
            # record whether the commit succeeds, fails, or has nothing to commit —
            # never freeze. (A repeated share finds the project already untracked.)
            self.statusBar().showMessage("Preparing project to share…", 4000)
            self._git_ops.commit(path, "Shared to hub", author=self._git_identity(),
                                 on_done=lambda _sha, _err: do_share())
        else:
            do_share()

    def _layout_for_share(self, p):
        """Before LOCAL project ``p`` is shared: make its record carry the dashboard
        (bug #20: an unbound dashboard lives only in this machine's working.json,
        which is never shared). The active one is bound to a named layout of ``p``
        (_bind_shared_layout: the one with the same content, else a new one) and
        autosaved, so that file holds what is shown when the record is made; one
        not active that has no named layout gets a "Default" made from its working
        session. Returns the stem of the layout its working session is bound to, or
        None."""
        if self._project_mgr.active is p:
            if self._active_layout_stem() is None:   # nobody else has it: "Default" is free
                self._arr_shared_form = True       # a new layout made to be shared: no
                try:                               # devices or window (DESIGN §8.5.5)
                    self._bind_shared_layout(p, publish=False,
                                             new_name=None if p.layouts() else "Default")
                finally:
                    self._arr_shared_form = False
            self._autosave_timer.stop()
            self._do_autosave()                    # (a local project: nothing published)
            return self._active_layout_stem()
        if p.layouts():
            return None
        data = self._read_session_data(p.working_path)
        if data is None or not isinstance(data.get("layout"), dict):
            return None
        path = p.layout_path("Default")
        try:
            self._write_layout_file(path, data)
        except OSError:
            report(logging.getLogger("ferrodac"), "layout for share", key=path)
            return None
        return "Default"

    @staticmethod
    def _write_layout_file(path: str, data: dict) -> None:
        """Write a new named layout file, made to be shared, from a session
        ``data`` (a project shared while it is not open: its working session),
        atomically: its layout and blobs, its arrangement as the layout's shared one
        (stamped), and no devices or window (DESIGN §8.5.5)."""
        raw_dock = data.get("dock")
        dock: dict = raw_dock if isinstance(raw_dock, dict) else {}
        layout = data.get("layout", {})
        try:
            tree = arr.fit(arr.tree_from_session(data)[0], arr.panel_rows_of(layout))
        except arr.BlobError:
            tree = arr.fit(None, arr.panel_rows_of(layout))
        order = {pid: v for pid, v in panelorder.entries_of(data).items()
                 if pid in panelorder.kinds_of_layout(layout)}
        out = arr.new_layout_write(None, layout, dock.get("workspace"),
                                   arr.new_key(tree, bench_label(), arr.stamp()),
                                   order=order)
        put_layout(path, json_bytes(out))

    def _move_binding_to_hub_copy(self, pid: str, old_path, stem) -> None:
        """Project ``pid`` was just shared: its ☁ copy is the one worked in from now
        on, so the dashboard's named layout moves to it — the autosave writes the
        copy's layout, which the hub record carries, not the folder left behind —
        and the copy gets this machine's working session, bound to it, so a
        restart opens it bound. ``stem``: the layout _layout_for_share bound (for a
        project that was not the active one)."""
        mgr = self._project_mgr
        hp = mgr.hub_copy(pid)
        if hp is None or not old_path:
            return
        log = logging.getLogger("ferrodac")
        if mgr.active is hp:
            cur = self._active_layout_path
            if cur and (self._norm_dir(os.path.dirname(cur))
                        == self._norm_dir(os.path.join(old_path, "layouts"))):
                new = os.path.join(hp.layouts_dir, os.path.basename(cur))
                data = self._read_session_data(new)
                if data is not None:
                    self._layout_moved(new)
                    self._layout_on_disk = (new, safe_canonical(data.get("layout")))
            try:
                self._write_session(hp.working_path, working=True)
            except Exception:                      # noqa: BLE001 — reported; the next
                report(log, "shared project working session",   # autosave writes it
                       key=hp.working_path)
            return
        data = self._read_session_data(os.path.join(old_path, "working.json"))
        if data is None or os.path.exists(hp.working_path):
            return
        if stem:
            data["active_layout"] = stem
        try:
            os.makedirs(os.path.dirname(hp.working_path), exist_ok=True)
            tmp = hp.working_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, hp.working_path)
        except OSError:
            report(log, "shared project working session", key=hp.working_path)

    def _push_pending_shares(self) -> None:
        """When the hub provisions a repo for a just-shared project (git_remote arrives
        via the fan-out), push the project's history into it so collaborators clone the
        real thing (not an empty repo). No-op in the native dial (no auto-provision)."""
        if not self._pending_share:
            return
        from ..core.projectgit import outrun
        for pid, path in list(self._pending_share.items()):
            url = self._project_mgr.hub_git_remote(pid)
            if not url:
                continue                                  # not provisioned (yet / native dial)
            self._pending_share.pop(pid, None)
            author, backup = self._git_identity(), self._project_sync.backup_args(pid)

            def work(repo, url=url, pid=pid, author=author, backup=backup):
                # worker thread, queued per repo
                # credential-free origin; a hub-supplied URL must be a network
                # form (ValueError → on_error below otherwise)
                repo.set_remote(url, allow_local=False)
                cred = self.hub.git_credential(pid)       # ephemeral (url, user, pass)
                creds = (cred[1], cred[2]) if cred else None
                ok, said = repo.push(creds)               # token injected for this push only
                if not ok and outrun(said):               # the ☁ copy was there first (a long
                    res = repo.sync(creds, author=author, **backup)     # history takes its
                    ok, said = res.ok, res.message                      # time): together
                return ok, said

            def done(res, pid=pid):
                self.statusBar().showMessage(
                    "Pushed the shared project to its repo — collaborators can clone it now."
                    if res[0] else
                    f"Couldn't push the shared project to its repo: {res[1]}", 8000)
                if res[0]:                                # its notes and pictures, for the copy
                    self._project_sync.sync(pid, "shared")

            self._git_ops.run(
                path, work, title="Publishing shared project",
                why="Uploading the project's history so collaborators can clone it",
                on_done=done,
                on_error=lambda m: self.statusBar().showMessage(
                    f"Couldn't push the shared project to its repo: {m}", 8000))

    def _republish_active_if_hub(self) -> None:
        """A local edit to the active project: see ``_republish_if_hub``."""
        self._republish_if_hub(self._project_mgr.active)

    def _republish_if_hub(self, p) -> None:
        """A local edit to project ``p`` (active or not): when it is a hub project,
        push ITS record up. Without it an edit to a non-active hub project stays in
        its hub_cache folder until the next connect. Only to a hub that LISTS the
        project: an offline copy — another hub's project, one deleted there, or one not
        delivered yet — keeps the edit in its folder, and its record goes up once the
        hub lists it (RecordIntake)."""
        if p is not None and getattr(p, "is_hub", False):
            self._hub_records.edited(p)

    def _keep_offline_copy(self, path: str, done) -> None:
        """The hub's newer version is about to replace a hub project's offline
        edits: commit its folder first, so they are in the project history.
        ``done(kept)`` runs once the commit has run — ``kept`` is False when it
        failed (the HubController then saves the record beside the folder)."""
        def finished(sha, err):
            done(bool(sha) or not err)           # nothing to commit: HEAD holds it
        self._git_ops.commit(path, "Changes made offline (before the hub's newer "
                             "version replaced them)", author=self._git_identity(),
                             on_done=finished)

    def _clone_hub_project(self, pid: str) -> None:
        """Check out a shared (hub) project: clone its git repo to a local folder, adopt
        it as your working copy, and switch to it (§8.2 — your clone IS the checkout)."""
        from ..core.projectgit import ProjectRepo
        from ..core.projects import _safe
        p = self._project_mgr.get(pid)
        url = getattr(p, "git_remote", "") if p is not None else ""
        if not url:
            return
        parent = QFileDialog.getExistingDirectory(self, "Clone into which folder?")
        if not parent:
            return
        dest = os.path.join(parent, _safe(p.name) or "project")
        if os.path.exists(dest):
            QMessageBox.warning(self, "Folder exists",
                                f"{dest} already exists — choose another folder.")
            return
        name = p.name
        self.statusBar().showMessage(f"Cloning “{name}” in the background…", 4000)

        def done(_r):
            local = self._project_mgr.track(dest)     # adopt the clone (GUI thread)
            self._refresh_explorer()
            self._switch_project(local.id)
            self.statusBar().showMessage(f"Cloned “{name}” → {dest}", 6000)

        def clone_work(ctx, pid=pid, url=url, dest=dest):
            cred = self.hub.git_credential(pid)           # ephemeral (url, user, pass)
            creds = (cred[1], cred[2]) if cred else None
            # token injected for this clone only; the record's URL must be a network
            # form (clone's strict default) — else ValueError → "Clone failed"
            return ProjectRepo.clone(url, dest, creds)

        self._tasks.run(
            clone_work,
            title="Cloning project", why=f"Checking out “{name}” from {url}",
            exclusive=f"clone:{dest}", on_busy="reject",
            on_done=done,
            on_error=lambda m: QMessageBox.warning(self, "Clone failed", m))

    def _reveal_path(self, path: str) -> None:
        from qtpy.QtCore import QUrl
        from qtpy.QtGui import QDesktopServices
        if path and os.path.exists(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _reveal_project(self) -> None:
        p = self._project_mgr.active
        if p is not None:
            self._reveal_path(p.path)

    def _refresh_explorer(self) -> None:
        """Rebuild the unified workspace navigator (projects + the active project's
        sections). One call covers what the old Projects + Explorer panels needed."""
        nav = getattr(self, "navigator", None)
        if nav is not None:
            nav.refresh()
        self._deciding.look()                      # (whoever changes a file calls this)

    def _on_hub_projects_changed(self, *pids: str) -> None:
        """Hub projects arrived / changed / went offline (sync or disconnect) —
        refresh the Projects views. ``pids`` are the projects whose records are in now
        (none for a disconnect). Runs on the GUI thread."""
        self._land_elsewhere()                            # the active one was deleted?
        self._push_pending_shares()                       # a provisioned repo just echoed back?
        self._restore_pending_hub_project()               # land on the last-active hub project
        for pid in pids:
            self._finish_open_on_delivery(pid)            # opened before its record came?
        self._refresh_explorer()
        self._refresh_doc_collab()                        # the hub listed (or left) its doc
        self._follow_curation()                           # its curation may have changed
        # the OPEN project's record (and repo URL) may have just arrived: sync it (a
        # nudge inside the cooldown is deferred, not dropped). Only the open one: the
        # hub re-sends EVERY record at each (re)connect, and what a newer one changes
        # here every other bench has too. The others catch up when activated.
        mgr = self._project_mgr
        sync = getattr(self, "_project_sync", None)
        if sync is not None and mgr.active is not None:
            active = mgr.active.id
            live = (active, mgr.is_on_hub(active))
            # the hub listed it just now (a connect: hub projects go live only once the
            # hub sends them, after the link's own nudge found nothing to sync) → sync
            # at once, past the cooldown a quick Disconnect/Connect would still be in
            was = getattr(self, "_active_live", None)
            self._active_live = live
            just_live = live[1] and (was is None or was == (active, False))
            if just_live:
                sync.touch(active, "connect")
            elif not pids or active in pids:
                sync.touch(active, "records")
        acts = getattr(self, "_arr_actions", None)
        if acts is not None:                              # a Share that arrived (the
            for pid in pids or ("",):                     # chip), and the Share's retry
                acts.on_arrival(pid)

    def _land_elsewhere(self) -> None:
        """The active project left the workspace (deleted on the hub, or removed):
        save its working session into ITS folder (kept on disk) and open another
        project — a new Default when none is left — so there always is an active
        one (the app reads ``active.`` throughout)."""
        mgr = self._project_mgr
        gone = mgr.take_gone_active()
        if gone is None or mgr.active is not None:
            return
        rest = mgr.projects()
        if not rest:
            mgr.ensure_default(
                default_dir=os.path.join(self._app_dir(), "projects", "Default"))
            rest = mgr.projects()
        if rest:
            self._switch_project(rest[0].id, gone=gone)

    def _restore_pending_hub_project(self) -> None:
        """If a HUB project was the active one last session, it couldn't be restored during
        __init__ (the hub wasn't connected yet, so it wasn't in the registry) — the app fell
        back to a local project. Once the hub delivers that project, land on it and restore its
        full working session (layout + arrangement + devices). Fires once per launch."""
        if getattr(self, "_hub_restore_done", False):
            return
        mgr = getattr(self, "_project_mgr", None)
        if mgr is None:
            return
        pid = mgr.pending_active
        if not pid or mgr.get(pid) is None:               # nothing pending, or not synced yet
            return
        self._hub_restore_done = True                     # one-shot
        self._switch_project(pid)                         # full restore via the (fixed) switch path

    # -- docs (reference files filed under the project) ----------------------
    def _add_doc(self) -> None:
        """Pick file(s) and copy them into the project's docs/ — they then show as
        cards. (The folder is the source of truth; you can also just drop files in.)"""
        p = self._project_mgr.active
        if p is None:
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "Add document(s) to project")
        for src in paths:
            try:
                p.import_doc(src)
            except Exception as exc:                       # noqa: BLE001
                self.statusBar().showMessage(f"Could not add {os.path.basename(src)}: {exc}", 6000)
        if paths:
            self._refresh_explorer()

    # -- favourites: saved time-windows (bookmarks) --------------------------
    def _add_bookmark(self) -> None:
        """Bookmark the current timeline window under a name (a nav aid)."""
        p = self._project_mgr.active
        if p is None or self.time_context is None:
            self.statusBar().showMessage("No timeline window to bookmark.", 5000)
            return
        t0, t1 = self.time_context.window
        name, ok = QInputDialog.getText(
            self, "Add bookmark", "Name this window:",
            text=time.strftime("%b %d, %H:%M", time.localtime(t0)))
        name = name.strip()
        if ok and name:
            p.add_window(name, t0, t1)
            self._refresh_explorer()
            self._republish_active_if_hub()
            self.statusBar().showMessage(f"Bookmarked “{name}”", 4000)

    def _jump_to_window(self, t0, t1) -> None:
        """Jump the timeline to a saved window (park + frame), like a recording."""
        if self.time_context is not None:
            self.time_context.park_window(t0, t1)
        self.dashboard.zoom_to(t0, t1)

    def _remove_bookmark(self, name) -> None:
        p = self._project_mgr.active
        if p is not None:
            p.remove_window(name)
            self._refresh_explorer()
            self._republish_active_if_hub()

    # -- navigator edit actions (rename / delete / duplicate / …) -------------
    # -- procedures (DESIGN §18.4) --------------------------------------------
    def _setup_procedures(self) -> None:
        """The ProcedureHost (instances of the active project, the runner, the
        services), the Procedures dock, and the hooks the chart menu, the tag dialog
        and the navigator read. Built before any layout restore so the procedure
        ports exist before a layout's routes loop."""
        from .procedures_dock import ProceduresPanel
        from .procedures_host import ProcedureHost
        self.procedures = ProcedureHost(self, parent=self)
        tc = self.time_context
        self.procedures_panel = ProceduresPanel(
            self.procedures,
            head=(lambda: tc.head) if tc is not None else None,
            window=(lambda: tc.window) if tc is not None else None,
            reveal=self._reveal_path)
        self.procedures_dock = QDockWidget("Procedures", self)
        self.procedures_dock.setObjectName("ProceduresDock")
        self.procedures_dock.setWidget(SqueezeScroll(self.procedures_panel))
        self.procedures_dock.setMinimumWidth(280)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.procedures_dock)
        self.tabifyDockWidget(self.events_dock, self.procedures_dock)
        self.events_dock.raise_()
        self.sources_dock.raise_()
        self.events_panel.procedure_kinds = self._procedure_trigger_kinds
        acts: Any = self.navigator.actions               # the ProjectActions bundle
        acts.procedure_rows = self.procedures.navigator_rows
        acts.add_procedure = self.procedures_panel.add
        self._proc_nav_timer = QTimer(self)
        self._proc_nav_timer.setSingleShot(True)
        self._proc_nav_timer.setInterval(250)
        self._proc_nav_timer.timeout.connect(self._refresh_explorer)
        self.procedures.instances_changed.connect(self._proc_nav_timer.start)
        self.procedures.state_changed.connect(lambda _pid: self._proc_nav_timer.start())
        self._refresh_explorer()

    def _procedure_trigger_kinds(self) -> list:
        """``[(kind, procedure names)]`` for the tag dialog's Type list."""
        host = getattr(self, "procedures", None)
        return host.trigger_kinds() if host is not None else []

    def _procedure_nav(self, verb: str, pay: dict) -> None:
        """The navigator's Procedures rows: open the file, run at the head, switch
        on/off, remove."""
        from ..procedures import ProcedureError
        host = self.procedures
        pid = pay.get("id", "")
        if host.entry(pid) is None:
            return
        try:
            if verb == "open_procedure":
                self._open_doc_external(host.path(pid))
            elif verb == "run_procedure":
                tc = self.time_context
                host.run_at(pid, tc.head if tc is not None else time.time())
                self.statusBar().showMessage("Procedure run queued", 4000)
            elif verb == "toggle_procedure":
                st = host.state(pid)
                host.set_enabled(pid, not (st is not None and st.enabled))
            elif verb == "remove_procedure":
                name = (host.entry(pid) or {}).get("name", pid)
                if self._confirm(f"Remove the procedure “{name}” from this project?"):
                    host.remove(pid)
        except ProcedureError as exc:
            self.statusBar().showMessage(f"Procedure: {exc}", 8000)

    def _confirm(self, text: str) -> bool:
        return QMessageBox.question(self, "ferroDAC", text) == QMessageBox.Yes

    @staticmethod
    def _layout_name(path: str) -> str:
        return os.path.splitext(os.path.basename(path))[0]

    def _navigator_edit(self, verb: str, pay: dict) -> None:
        """One dispatcher for the workspace navigator's edit verbs. Confirms
        destructive ops, applies them via the Project model, then refreshes."""
        mgr = self._project_mgr
        if verb.endswith("_procedure"):
            self._procedure_nav(verb, pay)
            return
        if verb == "rename_project":
            proj = mgr.get(pay.get("id"))
            if proj is None:
                return
            name, ok = QInputDialog.getText(self, "Rename project", "New name:",
                                            text=proj.name)
            if ok and proj.rename(name):
                self._update_project_title()           # title + refresh
                self._republish_if_hub(proj)           # the renamed one, active or not
            return
        if verb == "edit_span":
            self._edit_campaign(pay.get("id"))
            return
        if verb == "remove_project":
            proj = mgr.get(pay.get("id"))
            if proj is None:
                return
            if getattr(proj, "is_hub", False):
                # a ☁ copy the connected hub does not list (another hub's project, or
                # one deleted there): hide it here; the hub lists the others
                if mgr.is_on_hub(proj.id):
                    return
                unsent = mgr.offline_base(proj.id) is not None
                if not self._confirm(
                        f"Remove “{proj.name}” from the workspace?\n"
                        + ("It has changes made offline that no hub has received.\n"
                           if unsent else "")
                        + f"Its folder is kept ({proj.path}); it comes back when a "
                        "hub lists the project again."):
                    return
                self._hub_records.removed(proj.id)
                mgr.forget_hub(proj.id)
            else:
                if not self._confirm(
                        f"Remove “{proj.name}” from the workspace?\n"
                        "The folder on disk is kept — this only untracks it."):
                    return
                mgr.untrack(proj.id)
            self._land_elsewhere()                     # it was the active one?
            self._refresh_explorer()
            return
        if verb in ("edit_sample", "remove_sample"):    # lab-wide, not per project
            self._sample_edit(verb, str(pay.get("id") or ""))
            return

        p = mgr.active
        if p is None:
            return
        if verb == "rename_layout":
            old = self._layout_name(pay["path"])
            name, ok = QInputDialog.getText(self, "Rename layout", "New name:", text=old)
            if ok and p.rename_layout(old, name):
                self._move_arrangement(                # this bench's record follows it
                    os.path.splitext(os.path.basename(pay["path"]))[0],
                    os.path.splitext(os.path.basename(p.layout_path(name.strip())))[0])
                if (self._active_layout_path and os.path.abspath(self._active_layout_path)
                        == os.path.abspath(pay["path"])):
                    self._layout_moved(p.layout_path(name.strip()))
                self._refresh_explorer()
                self._republish_active_if_hub()    # the layouts ARE the shared record
        elif verb == "duplicate_layout":
            p.duplicate_layout(self._layout_name(pay["path"]))
            self._refresh_explorer()
            self._republish_active_if_hub()
        elif verb == "delete_layout":
            name = self._layout_name(pay["path"])
            if self._confirm(f"Delete layout “{name}”?"):
                was_open = bool(self._active_layout_path and os.path.abspath(
                    self._active_layout_path) == os.path.abspath(pay["path"]))
                session = self._session_data() if was_open else None
                p.delete_layout(name)
                self._layout_deleted(p, pay["path"], session)
                self._refresh_explorer()
                self._republish_active_if_hub()
        elif verb == "rename_doc":
            old = os.path.basename(pay["path"])
            name, ok = QInputDialog.getText(self, "Rename doc", "New name:", text=old)
            if ok and p.rename_doc(old, name):
                for view in self._doc_views():        # (it follows, where it is open)
                    view.moved(pay["path"], os.path.join(p.docs_dir, name.strip()))
                self._refresh_doc_collab()
                self._refresh_explorer()
        elif verb == "delete_doc":
            name = os.path.basename(pay["path"])
            if self._confirm(f"Delete “{name}”?"):
                p.delete_doc(name)
                self._refresh_explorer()
        elif verb == "delete_recording":
            if self._confirm("Delete this recording and its exported files?"):
                p.delete_recording(pay["path"])
                self._refresh_explorer()
        elif verb == "rename_bookmark":
            old = pay.get("name")
            name, ok = QInputDialog.getText(self, "Rename bookmark", "New name:", text=old)
            if ok and p.rename_window(old, name):
                self._refresh_explorer()
                self._republish_active_if_hub()
        elif verb == "uncurate":
            p.curate(remove=[pay.get("key")])
            self._apply_source_lens()
            self._refresh_explorer()
            self._republish_active_if_hub()

    def _layout_deleted(self, p, path: str, session: "dict | None") -> None:
        """The user has just deleted the layout file ``path`` of the active project ``p``.
        ``session``: the dashboard as it was, when that layout was the open one (None: it was
        not)."""
        if session is not None:
            self._active_layout_path = self._layout_on_disk = None
        self._sweep_arrangements(p)                # its record: missing_since
        if session is not None and getattr(p, "is_hub", False):
            # a hub project's dashboard stays bound to a shared layout: the next
            # one opens at once (a new "Default" when none is left), inside this
            # machine's session — the deleted one never comes back renamed
            problems = self._open_first_layout(p, session=session)
            shown = self._active_layout_stem()
            self.statusBar().showMessage(
                f"Deleted layout “{self._layout_name(path)}” — "
                + (f"showing “{shown}”." if shown else self._unbound_text())
                + (f" {self._restore_problems_text(problems)}" if problems
                   else ""), 20000 if problems else 6000)

    def _sample_edit(self, verb: str, sid: str) -> None:
        """The navigator's sample verbs: edit (the sample dialog) and remove
        (confirmed; tags that reference it keep the ref and show "(deleted
        sample)"; a mounted sample is unmounted)."""
        store = getattr(self, "samples", None)
        if store is None or store.get(sid) is None:
            return
        if verb == "edit_sample":
            from .samples import SampleDialog
            SampleDialog(store, sid, self).exec()
        elif verb == "remove_sample" and self._confirm(
                f"Delete sample “{store.name_of(sid)}”?\nTags that reference it keep "
                "the reference and show it as a deleted sample."):
            store.remove(sid)

    def _switch_project(self, pid: str, gone=None) -> None:
        """Make `pid` active: persist the current project's working layout, then
        swap the dashboard to the target's (devices stay — they're global). The
        target's working session wins when it has one, and the autosave target is
        re-bound only to the named layout that was open when it was saved (its
        "active_layout"), never to whichever layout sorts first. Without a working
        session the first named layout (or a new "Default") is loaded and becomes
        the live, autosaving one. A bad saved layout never makes it raise: the
        restore is contained and any restore problems stay visible in the status
        bar after the 'Project: …' notice.

        ``gone``: the active project just left the workspace (``_land_elsewhere``);
        its session is saved into its folder, which is kept on disk.

        The Lab (``core.reserved``) is never opened: the status bar says why and
        nothing changes."""
        mgr = self._project_mgr
        if is_reserved_project_id(pid):
            self.statusBar().showMessage(lab_refusal("opened"), 8000)
            return
        cur = gone if gone is not None else mgr.active
        if cur is None or mgr.get(pid) is None or (gone is None and cur.id == pid):
            return
        self._arrangement_timer.stop()             # (saved with the working session below)
        self._view_key = False                     # (the open below sets it)
        if gone is None and getattr(self, "_autosave_on", False):
            # save current the way an autosave does: an edit made inside the autosave
            # debounce also reaches its named layout (and a hub project's record),
            # not only this machine's working session
            self._autosave_timer.stop()
            self._do_autosave()
        else:
            try:   # save current, recording which named layout (if any) is open in it
                self._write_session(cur.working_path, working=True)
            except Exception:                      # noqa: BLE001
                pass
        mgr.set_active(pid)                               # persists to the registry
        # the previous project's layout is no longer the autosave target, before the
        # target opens: a failure on the way must never let the next autosave write
        # this project's dashboard into it (each open binds its own layout)
        self._active_layout_path, self._layout_on_disk = None, None
        self._publish_pending = self._working_hold = None
        if mgr.active is None:                            # (resolved above)
            return
        self.dashboard.markers.default_projects = [pid]   # new tags file here
        self._apply_tag_lens()                            # and the view filters to it
        self._apply_source_lens()                         # follow the channel lens too
        self._apply_source_names()                        # …and the channel names (before
        #                                                   the import: legends read them)
        self._apply_source_colours()                      # …and colours (curves read them)
        if getattr(self, "procedures", None) is not None:  # §18.4: its instances +
            self.procedures.set_project(mgr.active)       # ports, before the import
        p = mgr.active
        if os.path.exists(p.working_path):
            # FULL restore — the target's live working session carries the panel ARRANGEMENT
            # and its saved DEVICES, not just the layout model. Switching a project (or
            # reopening a hub one) used to import only ["layout"], dropping both. geometry=False
            # keeps the window chrome put across a mid-session switch. Never raises; the
            # problems are logged, returned and kept visible below. It re-binds only the
            # layout that was open when the session was saved (binding names[0] would let
            # the next autosave overwrite it) — on a hub project, its shared layout.
            problems = self._restore_working_session(p, geometry=False)
        else:
            problems = self._open_first_layout(p)
        notice = self._take_layout_notice()        # which layout it shows, and why
        self._await_hub_delivery(p)                # opened offline: its record may follow
        self._wire_doc_panels()                    # macro services for any doc panels
        self._land_at_open(p)                      # a finished campaign parks the clock on it
        sync = getattr(self, "_project_sync", None)
        if sync is not None:
            sync.touch(pid, "activate")            # a hub project catches up with its repo
        chip = getattr(self, "_sync_chip", None)
        if chip is not None:
            chip.refresh()                         # the chips follow the active project
        self._deciding.switched()
        self._update_project_title()
        self._refresh_explorer()                   # show the new project's contents
        if self._docs_view is not None:
            self._open_active_doc()                # follow the switch to its README
        if problems:                               # don't let the switch notice hide them
            self.statusBar().showMessage(
                f"Project: {mgr.active.name} — {self._restore_problems_text(problems)}"
                + (f" {notice}" if notice else ""), 20000)
        elif notice:
            self.statusBar().showMessage(f"Project: {mgr.active.name} — {notice}", 15000)
        else:
            self.statusBar().showMessage(f"Project: {mgr.active.name}", 5000)

    def _on_export(self):
        """File ▸ Export CSV — materialise the current TIMELINE WINDOW for ALL
        available sources (scalars + spectra), read through the resolver (RAM +
        local store + hub), into a self-describing, reimportable bundle. So you
        can export anything you can see — not just the RAM ring or a recording.
        Per-recording slice export still lives on each Events-dock card."""
        if self.resolver is None:
            self.statusBar().showMessage("Durable store unavailable — export disabled", 6000)
            return
        sources = self.dashboard.export_sources()
        if not sources:
            self.statusBar().showMessage("Nothing to export — no data sources yet.", 5000)
            return
        if self.time_context is not None:
            t0, t1 = self.time_context.window
        else:
            t0, t1 = time.time() - 3600, time.time()
        folder = QFileDialog.getExistingDirectory(self, "Export window to folder")
        if not folder:
            return
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(t1))
        dest = os.path.join(folder, f"ferrodac_export_{stamp}")
        dur = max(0, int(t1 - t0))

        def ok(man):
            n = len(man.get("sources", []))
            self.statusBar().showMessage(
                f"Exported {n} source(s) over {dur} s → {dest}", 8000)

        self.statusBar().showMessage("Exporting in the background…", 4000)
        self._export_task(dest, sources, t0, t1, title="Exporting window", on_ok=ok,
                          on_fail=self._show_export_failure)

    # -- recording-region actions (from the Events dock) ---------------------
    def _jump_to_tag(self, mid):
        """Jump the timeline to a tag (a point in time): park a window of the
        current width centred on it, which re-streams that slice so you actually
        land on the data around the tag — the point analogue of Zoom-to-recording."""
        m = self.dashboard.markers.get(mid)
        if m is None:
            return
        if self.time_context is not None:
            w = max(1.0, self.time_context.width)
            self.time_context.park_window(m.t - w / 2, m.t + w / 2)
            self.dashboard.zoom_to(*self.time_context.window)   # frame charts + waterfalls
        else:
            w = 60.0
            self.dashboard.zoom_to(m.t - w / 2, m.t + w / 2)

    def _zoom_recording(self, mid):
        m = self.dashboard.markers.get(mid)
        if m is None or m.t_end is None:
            return
        # park the timeline window ON the recording so the controller re-streams
        # that slice (its data may not be loaded yet) — then fit the charts to it.
        if self.time_context is not None:
            self.time_context.park_window(m.t, m.t_end)
        self.dashboard.zoom_to(m.t, m.t_end)

    def _export_recording_csv(self, mid):
        """Export a recording's span as the same self-describing bundle as
        File ▸ Export — read through the resolver, so it includes TRACE sources
        (spectra) too, not just the scalar capture set the old path saw."""
        m = self.dashboard.markers.get(mid)
        if m is None or m.t_end is None:
            return
        if self.resolver is None:
            self.statusBar().showMessage("Durable store unavailable — export disabled", 6000)
            return
        sources = self.dashboard.export_sources()
        if not sources:
            self.statusBar().showMessage("Nothing to export — no data sources.", 5000)
            return
        from ..core.recording import EXPORT_FAILED_COMMENT
        if m.comment == EXPORT_FAILED_COMMENT:
            # §22 I-16: the export at Stop failed — the card says ⬇ CSV saves it to
            # the project again: the run folder (and the card's run_dir, the /rec
            # macro's and the collaborators' copy), as Stop would have
            if self._recording.export_again(mid, on_fail=self._show_export_failure):
                return
        folder = QFileDialog.getExistingDirectory(self, "Export recording to folder")
        if not folder:
            return
        label = re.sub(r"[^\w.-]", "_", m.label or "recording").strip("_") or "recording"
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(m.t))
        dest = os.path.join(folder, f"{label}_{stamp}")

        def ok(man):
            n = len(man.get("sources", []))
            if n == 0:
                self.statusBar().showMessage(
                    "This recording's window has no stored data.", 6000)
            else:
                self.statusBar().showMessage(f"Exported {n} source(s) → {dest}", 8000)

        self.statusBar().showMessage("Exporting recording in the background…", 4000)
        self._export_task(dest, sources, m.t, m.t_end, title="Exporting recording",
                          on_ok=ok, on_fail=self._show_export_failure)

    def _export_plots(self, mid=None):
        """The rec-card 🖼 Plots button: render THIS recording's charts (through the
        processors, via the off-screen render helper) into the canonical
        reports/<run>/plots/ — so the /rec macro finds them — and ALSO copy them to a
        folder of your choosing. One render, two homes. The render is asynchronous:
        the rest runs when it is done."""
        m = self.dashboard.markers.get(mid) if mid else None
        if m is None or m.t_end is None:
            self.statusBar().showMessage("Select a finished recording to export.", 6000)
            return
        dest = self._recording_run_dir(m)
        if dest is None:
            self.statusBar().showMessage("No active project — can't export plots.", 6000)
            return

        def after(files):
            if not files:
                self.statusBar().showMessage(
                    "No charts to export (or the window is empty).", 6000)
                return
            folder = QFileDialog.getExistingDirectory(self, "Also save a copy to…")
            extra = 0
            if folder:
                for f in files:
                    try:
                        shutil.copy2(f["abspath"],
                                     os.path.join(folder, os.path.basename(f["abspath"])))
                        extra += 1
                    except Exception:              # noqa: BLE001
                        pass
            tail = f" (+ copy → {folder})" if extra else ""
            self.statusBar().showMessage(
                f"Exported {len(files)} plot(s) → project reports{tail}", 7000)

        self._render_recording_plots(mid, os.path.join(dest, "plots"), on_done=after)

    # -- editor /proc macro: cite a processor's source (open science) --------
    def _list_processors(self) -> list:
        """The DISTINCT processor kinds in use (source is per-class, so dedupe by
        kind) for the editor's /proc macro: [{kind, label}]."""
        seen = {}
        for proc in self.dashboard._processors.values():
            if proc.kind not in seen:
                seen[proc.kind] = {"kind": proc.kind,
                                   "label": getattr(type(proc), "label", proc.kind)}
        return list(seen.values())

    def _processor_source(self, kind: str) -> dict:
        """The source of a used processor's class — so its analysis can be pasted,
        readable, into a doc (open science) — plus, for an extension processor that
        ships one, its white paper COPIED into the project (so the citation is
        self-contained). Returns {source, whitepaper-abspath|None}."""
        import inspect
        src = ""
        for proc in self.dashboard._processors.values():
            if proc.kind == kind:
                try:
                    src = inspect.getsource(type(proc))
                except Exception:                  # noqa: BLE001 — e.g. C-defined / no source
                    src = ""
                break
        return {"source": src, "whitepaper": self._copy_processor_whitepaper(kind)}

    def _copy_processor_whitepaper(self, kind: str):
        """If `kind` comes from an extension with a white paper, copy it into the active
        project's papers/ (idempotent) and return the destination path; else None."""
        mgr = self._extensions
        p = self._project_mgr.active
        if mgr is None or p is None:
            return None
        src = mgr.whitepaper_for(kind)
        if not src or not os.path.exists(src):
            return None
        try:
            dest = os.path.join(p.subdir("papers"), os.path.basename(src))
            import shutil
            shutil.copy2(src, dest)
            return dest
        except Exception:                          # noqa: BLE001
            return None

    # -- editor /dev macro: an "instruments used" table for the lab journal --
    def _asset_tag(self, desc) -> str:
        """The asset tag this computer's journal holds for a device."""
        from ..core.devicemeta import device_key
        return self._device_meta().get(device_key(desc)).get("asset_tag") or \
            getattr(desc, "asset_tag", None) or ""

    def _on_device_meta_saved(self) -> None:
        """A device's journal entry changed: record it with the data, and use a new
        asset tag to tell same-named devices apart."""
        self._push_device_records()
        self.dashboard.refresh_ports()

    def _push_device_records(self) -> None:
        """Push current merged device provenance (descriptor + user metadata) to the
        store writer, keyed by the data-plane id (uuid|instance_id) — the source-key
        prefix — so it's frozen alongside the data. Carries all three ids for later
        reconciliation (uuid / instance_id / serial), and each source's unit, so a
        unit change is change-logged. Also pushes each source's declaration
        (name, unit, dtype), which the writer persists with the source."""
        if getattr(self, "store_writer", None) is None:
            return
        from ..core.devicemeta import device_key, merge_device_info
        meta = self._device_meta()
        recs, decl = {}, {}
        for d in self.manager.active_descriptors():
            did = d.uuid or d.instance_id
            if not did:
                continue
            rec = merge_device_info(d, meta.get(device_key(d)))
            rec["device_id"] = did
            rec["uuid"] = d.uuid or ""
            rec["instance_id"] = d.instance_id or ""
            for s in d.sources:
                # Per-source σ MODEL (DESIGN §19.0), serialised so the change-log
                # time-resolves it (Keithley range → device_record_at at query time).
                u = getattr(s, "uncertainty", None)
                if u is not None:
                    rec[f"uncertainty:{s.id}"] = u.to_dict()
                # The unit, change-logged the same way: the export labels each
                # sample with the unit it was taken in (store/export.py).
                unit = s.unit or ""
                rec[f"unit:{s.id}"] = unit
                decl[f"{did}/{s.id}"] = {"name": s.name, "unit": unit, "dtype": s.dtype}
            recs[did] = rec
        self.store_writer.set_device_records(recs)
        self.store_writer.set_source_meta(decl)

    def _refresh_sigma_timelines(self) -> None:
        """Drop the cached σ-timelines once the writer has logged a changed device
        record: only then does the store hold the new model, however long the device
        took to deliver its next reading. Otherwise drop only the entries that resolved
        EMPTY (nothing logged yet, or a read that failed), so the draw path does not
        re-read resolved models from the store every 2 s."""
        writer = getattr(self, "store_writer", None)
        logged = writer.device_log_writes if writer is not None else 0
        if logged != self._sigma_log_seen:
            self._sigma_log_seen = logged
            self._sigma_timelines.clear()
            return
        for k in [k for k, v in self._sigma_timelines.items() if not v]:
            self._sigma_timelines.pop(k, None)

    def _chart_sigma(self, key, times, values):
        """σ(key, times, values) for a chart's uncertainty band: reconstruct over the
        window from the change-log. The per-source model timeline is cached until that log
        grows (_refresh_sigma_timelines), so a live redraw stays pure numpy and never
        blocks on the store lock. A source with no declared model → None (no band)."""
        store = self.store_writer.store if getattr(self, "store_writer", None) else None
        if store is None:
            return None
        from ..store.uncertainty import model_timeline, reconstruct
        if key not in self._sigma_timelines:
            self._sigma_timelines[key] = model_timeline(store, key)
        tl = self._sigma_timelines[key]
        if not tl:
            return None                        # no model logged (yet) → no band, no read
        return reconstruct(store, key, times, values, timeline=tl)

    def _chart_coverage(self, key):
        """coverage(key) → merged [(t0,t1), …] for a chart's gap breaks — and the
        draw path must NEVER block: with a hub attached, resolver.coverage()
        reaches the remote tier's GetCoverage (a gRPC with a 4 s timeout), and the
        2 s cache clear made every live batch draw eligible for a network stall
        (watchdog: >700 ms on the GUI thread). Stale-while-revalidate: a cache
        miss returns the LAST KNOWN intervals immediately and refreshes through
        ReadService (worker pool + its own TTL); gap breaks change on ≥30 s
        scales, so one draw of staleness is invisible. Headless (no ReadService):
        LOCAL tiers synchronously — never the network."""
        resolver = getattr(self, "resolver", None)
        if resolver is None:
            return []
        cov = self._coverage_cache.get(key)
        if cov is not None:
            return cov
        reads = getattr(self, "reads", None)
        if reads is None:                      # headless/tests: local tiers only
            try:
                cov = list(resolver.coverage(key, local_only=True))
            except Exception:                  # noqa: BLE001 — never break a draw
                cov = []
            self._coverage_cache[key] = cov
            return cov

        def _store(res):
            got = list(res.get(key, ()))
            self._coverage_cache[key] = got
            self._coverage_stale[key] = got
        reads.coverage_many([key], key=("chart-cov", key), on_result=_store)
        return self._coverage_stale.get(key, [])

    # -- device journal / notes editor ---------------------------------------
    def _open_device_meta(self, instance_id: str, focus_notes: bool = False):
        """Open the lab-journal / notes editor for a device. Returns the dialog."""
        dlg = DeviceMetaDialog(self.manager, instance_id, self._device_meta(),
                               on_saved=self._on_device_meta_saved,
                               focus_notes=focus_notes, parent=self,
                               heading=self._device_title(instance_id))
        dlg.setAttribute(Qt.WA_DeleteOnClose, True)
        dlg.show()
        return dlg

    def _maybe_prompt_device_meta(self, instance_id: str = "") -> None:
        """Gentle, skippable nudge to describe a NEWLY added device — once per device
        (remembered across sessions), never if it's already described. Wired to
        ``device_added`` (an EXPLICIT user add) — never to active_changed: that fired
        on every session restore / reconnect / config apply, and each pass could pop a
        DeviceMetaDialog per not-yet-described device (the project-load popup spam).
        Gated by ``_meta_prompt_on`` so it only fires in the live app (set in main())."""
        if not getattr(self, "_meta_prompt_on", False):
            return
        from ..core.devicemeta import device_key
        self._ensure_prompted_loaded()
        for d in self.manager.active_descriptors():
            if instance_id and d.instance_id != instance_id:
                continue                                  # only the just-added device
            key = device_key(d)
            if not key or key in self._prompted_meta:
                continue
            self._prompted_meta.add(key)                  # seen → never nag twice
            self._persist_prompted()
            if not self._device_meta().get(key):          # not yet described → nudge
                self._open_device_meta(d.instance_id, focus_notes=True)

    def _ensure_prompted_loaded(self) -> None:
        if not hasattr(self, "_prompted_meta"):
            v = app_settings().value(
                "devicemeta/prompted", [], type=list)
            self._prompted_meta = set(v or [])

    def _persist_prompted(self) -> None:
        app_settings().setValue(
            "devicemeta/prompted", list(self._prompted_meta))

    def _device_meta(self):
        if getattr(self, "_devmeta", None) is None:
            from ..core.devicemeta import DeviceMeta
            from qtpy.QtCore import QStandardPaths
            cfg = (QStandardPaths.writableLocation(QStandardPaths.AppConfigLocation)
                   or os.path.join(os.path.expanduser("~"), ".ferrodac"))
            self._devmeta = DeviceMeta(os.path.join(cfg, "device_meta.json"))
        return self._devmeta

    def _journal_devices(self) -> list:
        """Resolved journal ROWS for the DEVICES behind the project's curated sources
        (first-seen order). LIVE descriptors are merged with current user metadata;
        HISTORIC-only devices (no longer connected) come from the store's frozen
        provenance record (already merged at record time — point-in-time, per §8.2).
        Reconciled on uuid/instance_id/serial so a device shown both ways appears once.
        ``title`` is the name as a table shows it: same-named devices told apart."""
        from ..core.devicemeta import device_key, merge_device_info
        meta = self._device_meta()
        live_by_id = {}
        for d in self.manager.active_descriptors():
            for k in (d.uuid, d.instance_id, getattr(d, "hardware_id", None)):
                if k:
                    live_by_id[k] = d
        store = self.store_writer.store if getattr(self, "store_writer", None) else None
        hist_by_id = {}
        if store is not None:
            for rec in store.device_records():
                ids = [rec.get("uuid"), rec.get("instance_id"), rec.get("device_id"),
                       rec.get("serial")]
                if any(i and i in live_by_id for i in ids):
                    continue                              # already represented live
                for k in ids:
                    if k:
                        hist_by_id[k] = rec
        seen, rows = set(), []
        for p in self.dashboard.visible_source_ports():   # the curated channel lens
            if getattr(p, "kind", "") not in ("device", "historic", "remote"):
                continue
            did = p.key.split("/")[0]                     # key = "<device-id>/<source>"
            d = live_by_id.get(did)
            if d is not None:
                ident = d.uuid or d.instance_id
                if ident not in seen:
                    seen.add(ident)
                    rows.append(merge_device_info(d, meta.get(device_key(d)))
                                | {"title": self.dashboard.device_title(ident, d.name)})
                continue
            rec = hist_by_id.get(did)
            if rec is not None:
                ident = rec.get("uuid") or rec.get("instance_id") or did
                if ident not in seen:
                    seen.add(ident)
                    name = rec.get("name") or ""
                    rows.append(dict(rec) | {                   # frozen merged record
                        "title": name and self.dashboard.device_title(did, name)})
        return rows

    def _device_journal_markdown(self) -> str:
        """A Markdown 'Instruments' table for the curated devices (live + historic).
        For the /dev macro."""
        from .. import __version__
        rows = self._journal_devices()
        if not rows:
            return "_No instruments — curate some device channels first._"
        lines = ["## Instruments", "",
                 "| Instrument | Manufacturer | Model | Serial | Firmware | Calibration | Asset |",
                 "|---|---|---|---|---|---|---|"]
        for r in rows:
            cal = "—"
            if r.get("cal_date") or r.get("cal_due"):
                cal = r.get("cal_date") or "?"
                if r.get("cal_due"):
                    cal += f" → due {r['cal_due']}"
                if r.get("cal_cert"):
                    cal += f" ({r['cal_cert']})"
            cells = [r.get("title"), r.get("manufacturer"), r.get("model"), r.get("serial"),
                     r.get("firmware"), cal, r.get("asset_tag")]
            lines.append("| " + " | ".join(str(c) if c else "—" for c in cells) + " |")
        lines += ["", f"_Acquired with ferroDAC {__version__}._"]
        return "\n".join(lines)

    def _run_meta_markdown(self) -> str:
        """A report front-matter block — experiment, date(s), experimenter(s),
        sample, instruments, recordings, software. For the /meta macro. Folds
        what it can self-populate; the rest (sample) is a fill-in placeholder."""
        import datetime as _dt
        from .. import __version__
        p = self._project_mgr.active if getattr(self, "_project_mgr", None) else None
        experiment = (p.name if p is not None else "") or "Experiment"

        # experimenter(s): the user's identity, then anyone who has committed history
        people = []
        ident = self._git_identity()
        if ident:
            people.append(ident[0])
        try:
            repo = self._project_repo()
            if repo is not None:
                for row in repo.log(limit=200):
                    a = (row.get("author") or "").strip()
                    if a and a not in people:
                        people.append(a)
        except Exception:                     # noqa: BLE001
            pass
        experimenters = ", ".join(people) if people else "—"

        # date(s): the span the recordings cover, else today
        recs = self._list_recordings()
        if recs:
            d0 = _dt.date.fromtimestamp(min(r["t0"] for r in recs))
            d1 = _dt.date.fromtimestamp(max(r["t1"] for r in recs))
            date = d0.isoformat() if d0 == d1 else f"{d0.isoformat()} – {d1.isoformat()}"
        else:
            date = _dt.date.today().isoformat()

        devices = self._journal_devices()
        instruments = ", ".join(d["title"] or "?" for d in devices) if devices else "—"

        rows = [
            ("Experiment", experiment),
            ("Date", date),
            ("Experimenter(s)", experimenters),
            ("Sample", "—"),                  # fill in (pending sample tracking)
            ("Instruments", instruments),
            ("Recordings", str(len(recs)) if recs else "—"),
            ("Software", f"ferroDAC {__version__}"),
        ]
        lines = ["| | |", "|---|---|"]
        lines += [f"| **{k}** | {v} |" for k, v in rows]
        return "\n".join(lines)

    # -- editor /rec macro: list recordings + export one on demand -----------
    def _list_recordings(self) -> list:
        """Closed REC spans IN THE ACTIVE PROJECT for the editor's /rec macro:
        id, label, span. Uses the project lens (`visible()` — the same view as the
        Events list and Timeline), so a doc only offers its own experiment's
        recordings, not every recording on the machine."""
        out = []
        for m in self.dashboard.markers.visible(include_hidden=True):   # hidden = a view
            if m.kind != RECORDING or m.t_end is None:                    # choice, not
                continue                                                  # curation
            out.append({"id": m.id, "label": m.label or "recording",
                        "t0": float(m.t), "t1": float(m.t_end)})
        return out

    def _recording_run_dir(self, m, create: bool = True):
        """The canonical reports/<run>/ folder for a recording — shared by the CSV
        and plot exports (and the /rec macro) so a recording's artifacts land together.
        Reuses the marker's run_dir if set; else derives <label>_<stamp> under the
        active project and remembers it on the marker."""
        p = self._project_mgr.active
        if p is None:
            return None
        dest = m.run_dir if (m.run_dir and os.path.isdir(m.run_dir)) else None
        if dest is None:
            label = re.sub(r"[^\w.-]", "_", m.label or "recording").strip("_") or "recording"
            stamp = time.strftime("%Y-%m-%dT%H-%M-%S", time.localtime(m.t))
            dest = os.path.join(p.reports_dir, f"{label}_{stamp}")
        if create:
            os.makedirs(dest, exist_ok=True)
            if m.run_dir != dest:
                try:
                    self.dashboard.markers.update(m.id, run_dir=dest)
                except Exception:                  # noqa: BLE001
                    pass
        return dest

    def _render_recording_plots(self, rec_id: str, dest_dir: str, spec=None,
                                on_done=None, timeout_s: float = 60.0):
        """Render a recording's plot panels to PNGs via the REAL pipeline, so the
        dataflow PROCESSORS apply (charts aren't raw Zarr), and call
        `on_done([{name, abspath, kind}])` when finished. Asynchronous.

        The panels are drawn OFF-SCREEN from a PRIVATE TimeContext parked on the
        recording (ui/plotrender.py): copies of the panels and processors, fed the
        window query and the re-stream. The shared timeline is never parked, so the
        user's view stays as it is and processor-derived control, which pauses
        while the timeline is not live, keeps running (cross-check A5).

        It exports once the copies' window draws and the re-stream have landed
        (two polls in a row, 50 ms apart, so queued deliveries and autoranges
        settle). A read that could not serve a span once its retries ran out — a
        stored curve's window read, or the re-stream of a processor curve's input
        (DESIGN §22 I-14/I-16: the hub did not answer) — writes NO plot: on_done([]),
        the job's "error" and the status bar name the curve and span (as soon as
        the window reads are done, without waiting for the re-stream). After
        `timeout_s` with a stored curve's read still in flight, or a copy drawing
        from a series only the hub holds that the re-stream has not read yet (a
        hung hub), it writes no plot either; otherwise (the re-stream of a long
        recording still feeding the processor curves and spectra) it exports what
        it has, says the plots may be incomplete, and logs a warning — a
        procedure's plot (``partial_ok=False``) fails then too.
        One render runs at a time: a render asked for while another runs waits its
        turn in the render FIFO (`_render_offscreen`, shared with procedure plots,
        DESIGN §18.4). Returns the job (or None when it refused at once).

        When it refuses (no durable store) or cannot start, the reason is shown in
        the status bar AFTER on_done([]), so a caller's own "no files" message does
        not hide it."""
        done = on_done or (lambda files: None)
        m = self.dashboard.markers.get(rec_id)
        if m is None or m.t_end is None:
            done([])
            return None
        def charts() -> list:
            return [p for p in self.dashboard.panels()
                    if getattr(p, "export_item", None) and p.export_item() is not None]
        if not charts():
            done([])
            return None
        # the charts are looked up when the job STARTS: it may wait in the FIFO
        # behind another render while a layout open or a project switch deletes
        # the panels that are on the dashboard now
        return self._render_offscreen(charts, m.t, m.t_end, dest_dir, spec, done,
                                      timeout_s=timeout_s, label="Recording plots")

    def _render_offscreen(self, panels, t0: float, t1: float, dest_dir: str, spec=None,
                          on_done=None, *, timeout_s: float = 60.0,
                          prebuilt: bool = False, sources=None,
                          label: str = "Plots", partial_ok: bool = True) -> dict:
        """Queue an off-screen render of `panels` over [t0, t1] into `dest_dir`
        (`<panel_id>.png` each) behind ONE FIFO on the GUI thread: recording exports
        and procedure plots (DESIGN §18.4) share it, one render at a time.
        `on_done([{name, abspath, kind}])` runs when this job finished (or was
        refused / cancelled, with []). `prebuilt=True` renders bare charts the
        caller built (see OffscreenPlotRender); they are deleted afterwards, also
        when the job never starts. `panels` may be a callable returning the panels,
        resolved when the job starts (live dashboard panels can be deleted while it
        waits). ``partial_ok=False`` (a procedure's plot) writes no plot either when
        the deadline passes with processor curves still computing. Returns the job:
        set ``job["cancelled"] = True`` to drop it while it still waits; a failure
        leaves its reason in ``job["error"]``."""
        cb = on_done or (lambda files: None)
        called: list = []

        def done_once(files) -> None:          # a refusal that raised, then the
            if not called:                     # FIFO's guard: one callback per job
                called.append(True)
                cb(files)
        job = {"panels": panels if callable(panels) else list(panels),
               "t0": float(t0), "t1": float(t1),
               "dest": dest_dir, "spec": spec, "done": done_once,
               "timeout_s": float(timeout_s), "prebuilt": bool(prebuilt),
               "sources": sources, "label": label, "cancelled": False,
               "partial_ok": bool(partial_ok)}
        self._render_queue.append(job)
        if self._plot_render is not None:
            self.statusBar().showMessage(
                f"{label}: queued behind the plot render already running", 5000)
        self._pump_render_queue()
        return job

    @staticmethod
    def _drop_prebuilt(job) -> None:
        if job.get("prebuilt") and not callable(job.get("panels")):
            for p in job.get("panels") or ():
                try:
                    p.deleteLater()
                except RuntimeError:               # silent-ok: already deleted by Qt
                    pass

    def _pump_render_queue(self) -> None:
        """Start the next queued render when none is running (GUI thread)."""
        while self._plot_render is None and self._render_queue:
            job = self._render_queue.pop(0)
            if job.get("cancelled"):
                self._drop_prebuilt(job)
                job["done"]([])
                continue
            try:
                self._start_offscreen(job)
            except Exception:                  # noqa: BLE001 — never strand the queue
                logging.getLogger("ferrodac").warning(
                    "%s: the render could not start", job.get("label", "Plots"),
                    exc_info=True)
                self._plot_render = None
                self._drop_prebuilt(job)
                try:
                    job["done"]([])
                except Exception:              # noqa: BLE001 — the next job still runs
                    logging.getLogger("ferrodac").warning(
                        "render job callback failed", exc_info=True)

    def _start_offscreen(self, job) -> None:
        done = job["done"]
        timeout_s = job["timeout_s"]
        dest_dir = job["dest"]
        spec = job["spec"]
        label = job["label"]

        def refuse(message: str, ms: int) -> None:
            self._drop_prebuilt(job)
            try:
                done([])
            finally:                           # shown last: the reason, not the
                self.statusBar().showMessage(message, ms)   # caller's "no files"

        if self.resolver is None or self.replay is None:
            refuse("Durable store unavailable — plot export disabled", 6000)
            return
        try:
            os.makedirs(dest_dir, exist_ok=True)
        except OSError as exc:
            refuse(f"{label}: cannot create {dest_dir} ({exc})", 8000)
            return
        panels = job["panels"]() if callable(job["panels"]) else job["panels"]
        if not panels:
            refuse(f"{label}: no charts to export", 6000)
            return
        from .plotrender import OffscreenPlotRender
        render = None
        try:
            render = OffscreenPlotRender(self.dashboard, panels, job["t0"],
                                         job["t1"], resolver=self.resolver,
                                         reads=self.reads, runner=self._tasks,
                                         gui_pump=self._gui_bridge.post_and_wait,
                                         parent=self, prebuilt=job["prebuilt"],
                                         sources=job["sources"],
                                         # a failed hub read is retried (§22 I-14)
                                         later=lambda ms, fn: QTimer.singleShot(ms, fn))
            render.start()                     # private park: query draws + re-stream
        except Exception:                      # noqa: BLE001 — report, never wedge
            logging.getLogger("ferrodac").warning(
                "off-screen plot render could not start", exc_info=True)
            if render is not None:
                render.close()
            refuse("Plot export failed — see the log", 6000)
            return
        timer = QTimer(self)
        timer.setInterval(50)
        state = {"ready": 0, "deadline": time.monotonic() + float(timeout_s)}
        self._plot_render = (render, timer, done)
        self.statusBar().showMessage(f"Rendering {label.lower()}…")

        def finish(complete: bool) -> None:
            timer.stop()
            timer.deleteLater()
            self._plot_render = None
            out = []
            failed = ""
            partial = False
            try:
                # §22 I-16: hub data a read could not serve (its retries ran out)
                # fails the export — never a plot that silently misses it; so does
                # a deadline passed with a stored curve still loading, or a curve
                # drawn from a hub-only series the re-stream has not read yet (and,
                # for a procedure's plot, any computed one)
                failed = _missing_text(render.missing())
                if not failed and not complete:
                    names, computing, hub = render.still_loading()
                    computing = computing and not job.get("partial_ok", True)
                    if names or computing:
                        failed = _loading_text(names, computing, timeout_s, hub)
                    partial = True             # else: what has landed, flagged
                if failed:
                    logging.getLogger("ferrodac").warning(
                        "%s failed: %s", label, failed)
                    job["error"] = failed
                else:
                    if partial:
                        logging.getLogger("ferrodac").warning(
                            "%s: data still loading after %g s — exporting what has "
                            "landed", label, timeout_s)
                    out = self._export_offscreen_plots(render, dest_dir, spec)
            finally:
                render.close()
            if complete and not failed:
                self.statusBar().clearMessage()
            try:
                done(out)
            finally:
                if failed:                     # shown last: the caller's message
                    self.statusBar().showMessage(   # must not hide it
                        f"{label} failed: {failed}", 30000)
                elif partial:
                    self.statusBar().showMessage(
                        f"{label}: data still loading after {timeout_s:g} s "
                        "— the plots may be incomplete", 20000)
                QTimer.singleShot(0, self, self._pump_render_queue)   # the next in line

        def poll() -> None:
            if render.ready():
                state["ready"] += 1
                if state["ready"] >= 2:
                    finish(True)
                return
            state["ready"] = 0
            if render.feed.draws_pending() == 0 and render.missing():
                finish(False)                  # failed: no need to wait for the rest
            elif time.monotonic() >= state["deadline"]:
                finish(False)

        timer.timeout.connect(poll)
        timer.start()

    def _export_offscreen_plots(self, job, dest_dir: str, spec=None) -> list:
        """ImageExporter each off-screen copy at its panel's export resolution and
        theme (off-screen, independent of on-screen size and look; a procedure's bare
        chart has no override, so it takes the project default). Returns [{name,
        abspath, kind}]; a panel that fails is logged and skipped."""
        from pyqtgraph.exporters import ImageExporter

        from .exporttheme import themed_export
        job.prepare_export()
        out = []
        for p, cp in job.copies:
            try:
                pi = cp.export_item()
                if pi is None:
                    continue
                pspec = spec or self.dashboard.export_spec_for(p)   # per-panel resolution
                png = os.path.join(dest_dir, f"{p.panel_id}.png")
                scene = pi.scene()
                if scene is not None and hasattr(scene, "prepareForPaint"):
                    scene.prepareForPaint()         # apply a pending (Y) autorange
                exporter = ImageExporter(pi)
                exporter.parameters()["width"] = int(pspec.get("width", 1600))
                if int(pspec.get("height", 0)) > 0:
                    exporter.parameters()["height"] = int(pspec["height"])
                with themed_export(exporter, export_theme(pspec)):
                    exporter.export(png)
                self._tag_png_dpi(png, int(pspec.get("dpi", 0)))
                if os.path.exists(png):
                    out.append({"name": getattr(p, "title", "") or p.panel_id,
                                "abspath": png, "kind": "plot"})
            except Exception:                      # noqa: BLE001 — skip a bad panel
                logging.getLogger("ferrodac").warning(
                    "plot export failed for %s", p.panel_id, exc_info=True)
        return out

    def _cancel_plot_render(self) -> None:
        """Drop the in-flight off-screen render and every queued one (the window is
        closing): stop its poll, delete its off-screen copies, and answer each
        caller with no files."""
        queued, self._render_queue = list(self._render_queue), []
        for q in queued:
            self._drop_prebuilt(q)
            try:
                q["done"]([])
            except Exception:                      # noqa: BLE001 — closing anyway
                logging.getLogger("ferrodac").debug("plot export callback failed",
                                                    exc_info=True)
        if self._plot_render is None:
            return
        job, timer, done = self._plot_render
        self._plot_render = None
        timer.stop()
        job.close()
        try:
            done([])
        except Exception:                          # noqa: BLE001 — closing anyway
            logging.getLogger("ferrodac").debug("plot export callback failed",
                                                exc_info=True)

    @staticmethod
    def _tag_png_dpi(png: str, dpi: int) -> None:
        """Write the DPI into a freshly-exported PNG (ImageExporter sets pixels, not
        DPI) so consumers like Word/LaTeX place it at the intended physical size."""
        if dpi <= 0 or not os.path.exists(png):
            return
        try:
            from qtpy.QtGui import QImage
            img = QImage(png)
            if img.isNull():
                return
            dpm = int(round(dpi / 0.0254))         # dots per metre
            img.setDotsPerMeterX(dpm)
            img.setDotsPerMeterY(dpm)
            img.save(png)
        except Exception:                          # noqa: BLE001
            pass

    def _export_recording_for_doc(self, rec_id: str, on_done) -> None:
        """Export-NOW for the /rec macro: export the recording's CSV bundle and render
        its plots fresh into the canonical reports/<run>/, then call
        on_done([{name, abspath, kind}]). Asynchronous: the CSV export runs off the
        GUI thread as a task (the store writer flushed first, as Stop-Recording
        does), and the plots render once it has finished.

        A failed CSV export is logged and shown in the status bar ('Export failed:
        …', after on_done and after the render's own message, which it joins when the
        plots failed too); the plots still render and on_done gets them alone. A second Export now of the same
        recording while one runs is refused: on_done([]) and a status message."""
        m = self.dashboard.markers.get(rec_id)
        if m is None or m.t_end is None or self.resolver is None:
            on_done([])
            return
        dest = self._recording_run_dir(m)
        if dest is None:
            on_done([])
            return
        plots_dir = os.path.join(dest, "plots")

        def ok(man):
            from ..core.recording import EXPORT_FAILED_COMMENT
            cur = self.dashboard.markers.get(rec_id)
            if cur is not None and cur.comment == EXPORT_FAILED_COMMENT:
                # the bundle is in the project's run folder now: the card's
                # "export failed" (from Stop) no longer holds
                n = len(man.get("sources", [])) if isinstance(man, dict) else 0
                self.dashboard.markers.update(rec_id, comment=f"{n} sources")
            files = []
            csv = os.path.join(dest, "data.csv")
            if os.path.exists(csv):
                files.append({"name": "data.csv", "abspath": csv, "kind": "csv"})
            self._render_recording_plots(rec_id, plots_dir,
                                         on_done=lambda plots: on_done(files + plots))

        def fail(msg):
            logging.getLogger("ferrodac").warning(
                "recording export for document failed: %s", msg)
            box: dict = {}

            def plotted(plots):
                try:
                    on_done(plots)
                finally:                       # shown last: after the render's own
                    why = (box.get("job") or {}).get("error")   # message, joined
                    text = f"Export failed: {msg}" + (
                        f"  ·  Recording plots failed: {why}" if why else "")
                    QTimer.singleShot(
                        0, lambda: self.statusBar().showMessage(text, 30000))

            box["job"] = self._render_recording_plots(rec_id, plots_dir,
                                                      on_done=plotted)

        task = self._export_task(dest, self.dashboard.export_sources(), m.t, m.t_end,
                                 title="Exporting recording for document",
                                 on_ok=ok, on_fail=fail, flush=True,
                                 exclusive=f"docexport:{rec_id}")
        if task is None:                       # this recording's export is running
            try:
                on_done([])
            finally:                           # shown last, as the plot render does
                self.statusBar().showMessage(
                    "This recording is already being exported", 5000)

    def _list_recording_exports(self, rec_id: str) -> list:
        """The recording's ALREADY-exported files (the /rec macro lists these first,
        before offering Export-now). Scans the canonical reports/<run>/."""
        m = self.dashboard.markers.get(rec_id)
        if m is None:
            return []
        dest = self._recording_run_dir(m, create=False)
        if not dest or not os.path.isdir(dest):
            return []
        titles = {p.panel_id: (getattr(p, "title", "") or p.panel_id)
                  for p in self.dashboard.panels()}
        out = []
        csv = os.path.join(dest, "data.csv")
        if os.path.exists(csv):
            out.append({"name": "data.csv", "abspath": csv, "kind": "csv"})
        plots = os.path.join(dest, "plots")
        if os.path.isdir(plots):
            for fn in sorted(os.listdir(plots)):
                if fn.lower().endswith(".png"):
                    stem = os.path.splitext(fn)[0]
                    out.append({"name": titles.get(stem, stem),
                                "abspath": os.path.join(plots, fn), "kind": "plot"})
        return out

    def _toggle_record(self):
        """Start/stop a recording. The scalar lifecycle lives in
        RecordingController; video rides along (§9.3): capture reconciles to the
        record state, and on stop the span's ambient segments are materialized
        into clips (after a grace delay so the tail segment has landed)."""
        rec = self._recording
        state = rec.toggle()
        self.record_action.setText("■ Stop" if state == "started" else "● Record")
        if self._video_capture is not None:
            self._video_capture.reconcile()           # While-recording mode gate
        if state == "stopped" and self._video_store is not None:
            mid = rec.last_closed_mid
            m = self.dashboard.markers.get(mid) if mid else None
            if m is not None:
                QTimer.singleShot(3000,
                                  lambda mid=mid, a=m.t, b=m.t_end:
                                  self._materialize_clips(mid, a, b))

    # -- ambient video clips (§9.3) -------------------------------------------
    def _project_root(self):
        p = self._project_mgr.active if getattr(self, "_project_mgr", None) else None
        return p.path if p is not None else None

    def _clip_materializer(self, media_dir=None):
        """A ClipMaterializer over the ambient video store. Its clips go to
        `media_dir` when one is given, else to the ACTIVE project's media/ as read
        when each clip is cut."""
        from ..core.media import ClipMaterializer
        if media_dir is not None:
            return ClipMaterializer(self._video_store, media_dir=lambda: media_dir)
        return ClipMaterializer(
            self._video_store,
            media_dir=lambda: (self._project_mgr.active.media_dir
                               if self._project_mgr.active else ""))

    def _materialize_clips(self, rec_mid: str, t0: float, t1: float) -> None:
        """Clip every camera with ambient video over [t0,t1] into the project +
        a MEDIA span tag linked to the recording marker (rec_mid) so a later
        marker MOVE re-materializes it. ffmpeg runs OFF the GUI thread; the tags
        are added back on it."""
        if self._video_store is None or t0 is None or t1 is None:
            return
        mat = self._clip_materializer()
        names = self.dashboard.source_names()
        jobs = [(cam, f"{cam}/frame", names.get(f"{cam}/frame") or cam)
                for cam in self._video_store.cameras()]
        if not jobs:
            return

        def work(_ctx):
            out = []
            for cam, key, label in jobs:
                try:
                    res = mat.materialize(cam, t0, t1, label)
                except Exception:                      # noqa: BLE001
                    res = None
                if res is not None:
                    out.append((key, label, res))
            return out

        def done(out):
            new_tags = []
            for key, label, res in out:
                mid = self.dashboard.markers.add(
                    t0, t_end=t1, kind="media", label=f"🎬 {label}",
                    payload={"file": res["file"], "files": res["files"],
                             "source": key, "format": "mp4",
                             "clip": "documentation", "rec_mid": rec_mid})
                new_tags.append(self.dashboard.markers.get(mid))
            if out:
                self.statusBar().showMessage(
                    f"🎬 saved {len(out)} clip(s) to media/", 5000)
                self._bundle_clips_into_run(rec_mid, t0, t1, new_tags)

        run_task(work, title="Saving clips", exclusive=f"clip:{rec_mid}",
                 on_done=done)

    def _bundle_clips_into_run(self, rec_mid, t0, t1, tags) -> None:
        """Copy freshly-materialized clips into the recording's run bundle. The
        auto-export at Stop runs OFF the GUI thread and only sets the marker's
        run_dir when it COMPLETES — for a long/multi-source recording that can
        outlast clip materialization. So if the bundle isn't on disk yet we STASH
        the clips and let _on_recording_saved flush them once the export lands
        (previously a fixed 3 s timer raced the export and silently dropped the
        video from exactly those long recordings). Off the GUI thread; a no-op
        only if the recording is never exported to a run dir (e.g. export failed)."""
        root = self._project_root()
        if not root or not tags:
            return
        m = self.dashboard.markers.get(rec_mid)
        run_dir = getattr(m, "run_dir", None) if m is not None else None
        if not run_dir:                              # export still in flight → defer
            self.__dict__.setdefault("_pending_clip_bundles", {})[rec_mid] = \
                (t0, t1, tags)
            return
        self.__dict__.get("_pending_clip_bundles", {}).pop(rec_mid, None)
        from ..core.markers import marker_to_dict
        dicts = [marker_to_dict(t) for t in tags]

        def work(_ctx):
            from ..store import append_media_to_bundle
            try:
                return append_media_to_bundle(run_dir, dicts, t0, t1, root)
            except Exception:                        # noqa: BLE001
                return 0

        run_task(work, title="Adding clips to the run bundle",
                 exclusive=f"bundle-clip:{rec_mid}")

    def _rematerialize_clips_for(self, mid: str) -> None:
        """A RECORDING marker was edited → re-slice its clips from ambient over
        the new span (the §9.3 promise: the clip follows the marker). Debounced per
        marker; ffmpeg runs off the GUI thread. Clips whose span already matches
        the marker are left alone (_do_rematerialize), so an edit that does not
        move the span (a comment, the export's run_dir) re-slices nothing."""
        if self._video_store is None:
            return
        m = self.dashboard.markers.get(mid)
        if m is None or m.kind != "recording" or m.t_end is None:
            return
        pend = self.__dict__.setdefault("_clip_rematerialize_pending", {})
        t = pend.get(mid)
        if t is None:
            t = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(lambda mid=mid: self._do_rematerialize(mid))
            pend[mid] = t
        t.start(700)                                   # coalesce a drag's edits

    def _do_rematerialize(self, mid: str) -> None:
        """Re-slice the recording's clips whose span differs from the marker's;
        each re-pointed tag's superseded file is deleted once no tag (tombstones
        included) references it, so a re-slice leaves no orphaned clip behind.

        Bound to the project active when it is called: the new clips go to that
        project's media/ and superseded files are deleted from there, even if the
        user switches project while ffmpeg runs; a file is only deleted when this
        re-slice's clip landed in that media/.

        Re-slices can overlap (the marker moves again while ffmpeg runs; the
        superseded task never checks its cancel flag, so it still completes). So on
        completion the recording is re-read: if it is gone or no longer spans what
        this batch cut, the batch is stale — no tag is re-pointed and its new clips
        are deleted (unless something references them). Otherwise each tag's
        superseded files are read from the tag's CURRENT payload (an overlapping
        re-slice may already have re-pointed it), and a tag deleted meanwhile is
        skipped, its new clip deleted the same way."""
        m = self.dashboard.markers.get(mid)
        if m is None or m.t_end is None or self._video_store is None:
            return
        proj = self._project_root()
        if not proj:
            return
        media_dir = os.path.join(proj, "media")
        media_root = os.path.join(os.path.abspath(media_dir), "")
        a, b = m.t, m.t_end
        jobs = []
        for tag in list(self.dashboard.markers.all()):
            if tag.kind == "media" and (tag.payload or {}).get("rec_mid") == mid:
                if (tag.t_end is not None and abs(tag.t - a) < 1e-6
                        and abs(tag.t_end - b) < 1e-6):
                    continue                           # span unchanged → keep the clip
                cam = (tag.payload.get("source", "") or "").rsplit("/", 1)[0]
                jobs.append((tag.id, cam, dict(tag.payload)))
        if not jobs:
            return
        mat = self._clip_materializer(media_dir)

        def work(_ctx):
            out = []
            for tag_id, cam, payload in jobs:
                try:
                    res = mat.materialize(cam, a, b, payload.get("source", cam))
                except Exception:                      # noqa: BLE001
                    res = None
                if res is not None:
                    out.append((tag_id, res))
            return out

        def done(out):
            markers = self.dashboard.markers
            rec = markers.get(mid)
            stale = (rec is None or rec.t_end is None or abs(rec.t - a) >= 1e-6
                     or abs(rec.t_end - b) >= 1e-6)   # a newer edit owns the span
            for tag_id, res in out:
                path = res.get("path")
                landed = (isinstance(path, str) and path
                          and os.path.abspath(path).startswith(media_root))
                tag = None if stale else markers.get(tag_id)
                if tag is None:                        # stale batch / tag deleted
                    if landed:
                        self._delete_unreferenced_media(proj, res["files"])
                    continue
                payload = dict(tag.payload or {})
                prev = payload.get("files")
                prev = [*(prev if isinstance(prev, (list, tuple)) else []),
                        payload.get("file")]
                old = {f for f in prev if isinstance(f, str) and f}
                markers.update(tag_id, t=a, t_end=b,
                               payload={**payload, "file": res["file"],
                                        "files": res["files"]})
                if landed:
                    self._delete_unreferenced_media(proj, old - set(res["files"]))

        run_task(work, title="Re-slicing clips", exclusive=f"reclip:{mid}",
                 on_done=done)

    def _delete_unreferenced_media(self, project_path, rels) -> list:
        """Delete the project media files in `rels` (project-relative, e.g.
        'media/x.mp4') that no tag references any more — tombstones included, since
        a deleted tag can still sync or come back. Only files inside the project's
        media/ are touched (a '..' escape or a non-media file named by a synced
        payload is skipped). Returns the rels removed; a failed delete is logged.
        The next boundary commit records the deletion of a clip git still tracks."""
        if not project_path or not rels:
            return []
        from ..core.media import MediaService
        from ..core.projects import deleting
        referenced = set()
        for m in self.dashboard.markers.snapshot():
            pl = m.payload if isinstance(m.payload, dict) else {}
            files = pl.get("files")
            refs = list(files) if isinstance(files, (list, tuple)) else []
            refs.append(pl.get("file"))
            referenced.update(os.path.normpath(r) for r in refs
                              if isinstance(r, str) and r)
        media_root = os.path.join(os.path.abspath(project_path), "media") + os.sep
        removed = []
        for rel in sorted(r for r in rels if isinstance(r, str) and r):
            if os.path.normpath(rel) in referenced:
                continue
            p = MediaService._contained(rel, project_path)
            if p is None or not os.path.abspath(p).startswith(media_root):
                continue
            deleting(project_path, p)
            try:
                os.remove(p)
                removed.append(rel)
            except OSError as exc:
                logging.getLogger("ferrodac").warning(
                    "could not delete superseded clip %s: %s", p, exc)
        return removed

    def _run_recording_export(self, dest, sources, t0, t1, *, flush, exclusive,
                              on_ok, on_fail):
        """Adapter: the RecordingController's export runner → the shell's task-backed
        export_window helper (off the GUI thread)."""
        self._export_task(dest, sources, t0, t1, title="Saving recording",
                          on_ok=on_ok, on_fail=on_fail, flush=flush,
                          exclusive=exclusive)

    def _on_recording_saved(self, mid, dest, n):
        self._refresh_explorer()                   # the new recording card shows up
        self.statusBar().showMessage(
            f"■ Saved recording: {n} source(s) → {dest}", 8000)
        # the run bundle now exists (run_dir was set just before this fired) — flush
        # any clips that materialized while the export was still running (§9.3).
        pending = self.__dict__.get("_pending_clip_bundles", {}).pop(mid, None)
        if pending is not None:
            t0, t1, tags = pending
            self._bundle_clips_into_run(mid, t0, t1, tags)

    def _export_task(self, dest, sources, t0, t1, *, title, on_ok,
                     on_fail=None, flush=False, exclusive=""):
        """Run an export_window off the GUI thread as a background Task (§21.3),
        so Stop-Recording / File▸Export / the doc /rec Export now never freeze on a
        big span. `flush` also drains the store writer's pending buffer first
        (thread-safe); when that flush fails (it raised, or left sources unwritten)
        the export still runs, the failure is reported to the log, and the
        returned manifest carries ``flush_failed: True`` and a warning. `on_ok(man)`
        / `on_fail(msg)` run on the GUI thread. A failed hub read fails the export
        (on_fail), naming the channel and the span (store.exportcheck, §22 I-16), and
        so does a hub coverage the hub never gave for a channel from elsewhere the
        charts or processors show (Workspace.export_watched_keys) that this PC
        does not hold; an export that finished with manifest warnings (a hub coverage
        it could not fetch, a failed flush) shows them in the status bar after
        on_ok. Returns the Task, or None when there is no runner
        or resolver or an export with the same `exclusive` key is still running
        (rejected; neither callback runs)."""
        if self._tasks is None or self.resolver is None:
            return None
        resolver = self.resolver
        # §22 I-16: the channels from elsewhere the charts and processors show — a
        # hub coverage never known stops the export only for those (not for this
        # PC's own data, a processor output or a catalog channel nothing shows)
        watched = self.dashboard.export_watched_keys()
        hub_on = self._hub_configured()
        # campaign events (a newer ferroDAC's, core.reserved) are never exported
        tags = self.dashboard.markers.to_list(include_unparsed=False,
                                              include_reserved=False)
        writer = self.store_writer if flush else None
        store = self.store_writer.store if self.store_writer else None
        root = self._project_root()          # media_root: clips+photos into the bundle

        def work(ctx):
            unflushed = None                         # None: flushed (or no flush asked)
            if writer is not None:
                try:
                    unflushed = writer.flush_all() or None   # a clean stop loses nothing
                except Exception:                    # noqa: BLE001 — export anyway, flagged
                    report(logging.getLogger("ferrodac"), "export pre-flush", path=dest)
                    unflushed = ["(flush raised; see the log)"]
            # §22 I-16: a hub read that fails, or a hub coverage never known for a
            # watched source this PC does not hold, stops the export with the
            # channel and the span named — never a silently incomplete bundle (and
            # nothing in `dest` is touched: it writes in a staging folder first)
            from ..store.exportcheck import export_checked
            man = export_checked(dest, sources, resolver, t0, t1, tags=tags,
                                 store=store, media_root=root, watched=watched,
                                 hub_configured=hub_on)
            if unflushed and isinstance(man, dict):
                man["flush_failed"] = True
                man.setdefault("warnings", []).append(
                    "the store writer could not flush before the export, so its "
                    "newest samples may be missing: " + ", ".join(unflushed))
            return man

        def fail(msg):
            if on_fail is not None:
                on_fail(msg)
            else:
                self.statusBar().showMessage(f"Export failed: {msg}", 8000)

        def done(man):
            on_ok(man)
            warnings = man.get("warnings") if isinstance(man, dict) else None
            if warnings:
                self.statusBar().showMessage(
                    "⚠ Export finished with warnings: " + "; ".join(warnings), 15000)

        span = max(0, int(t1 - t0))
        return self._tasks.run(
            work, title=title,
            why=f"Materialising {span} s across {len(sources)} source(s) as a "
                "reimportable CSV bundle",
            exclusive=exclusive or f"export:{dest}", on_busy="reject",
            on_done=done, on_error=fail)

    def _recover_open_recordings(self) -> None:
        """Finalise any recording interrupted by a crash (delegated to the
        controller); tell the user how many were recovered."""
        n = self._recording.recover_open()
        if n:
            self.statusBar().showMessage(
                f"Recovered {n} recording(s) interrupted by a crash.", 8000)

    def _on_tick(self):
        self.sources_panel.update_live(self.engine.latest())
        self.sinks_panel.update_live()
        self._update_image_overlays()
        self._update_trace_cursors()

    def _update_trace_cursors(self):
        for panel in self.dashboard._panels.values():
            if getattr(panel, "kind", "") not in ("spectrum", "specwf"):
                continue                            # set_cursors is a contract no-op elsewhere
            cursors = []
            for src_key in getattr(panel, "_curves", {}):
                for cur in self.dashboard.cursors_for(src_key):
                    cursors.append((cur.id, cur.name, cur.mz, cur.last_value,
                                    color_for(f"cur/{cur.id}")))
            panel.set_cursors(cursors)

    def _update_image_overlays(self):
        for pid, panel in self.dashboard._panels.items():
            if getattr(panel, "kind", "") != "image" or not hasattr(panel, "view"):
                continue
            overlays = []
            for det in self.dashboard.detectors_for(pid):
                val = det.last_value
                ok = (isinstance(val, bool)
                      or (isinstance(val, (int, float)) and val == val)
                      or (det.dtype == "string" and bool(val)))
                if det.dtype == "string":
                    vt = str(val) if val else "?"
                elif isinstance(val, bool):
                    vt = "on" if val else "off"
                elif isinstance(val, (int, float)) and val == val:
                    vt = fmt(val, det.unit)
                else:
                    vt = "—"
                overlays.append((f"{det.name}: {vt}", det.roi,
                                 color_for(f"cv/{det.id}"), ok))
            panel.view.set_overlays(overlays)

    def _open_config(self, instance_id: str) -> None:
        dlg = self._dialogs.get(instance_id)
        if dlg is not None:
            dlg.raise_()
            dlg.activateWindow()
            return
        dlg = ConfigDialog(self.manager, instance_id, self,
                           heading=self._device_title(instance_id))
        dlg.setAttribute(Qt.WA_DeleteOnClose, True)
        dlg.destroyed.connect(lambda *_: self._dialogs.pop(instance_id, None))
        self._dialogs[instance_id] = dlg
        dlg.show()

    def _refresh_dirty_sinks(self) -> None:
        """A device polled back a changed control state (e.g. HV toggled on the front
        panel) → re-announce its descriptor so the config UIs (local + remote) reflect
        it. Checks ALL active devices so every dirty flag is cleared."""
        if self.manager is None:
            return
        dirty = [d for d in self.manager.active_devices()
                 if getattr(d, "take_sink_dirty", lambda: False)()]
        if dirty:
            self.manager.active_changed.emit()

    # -- external control surface (self-describing API for connectors) -------
    def _setup_control_api(self):
        """Build the control-surface registry + connector auth. The loopback server
        stays OFF until the user enables it in Connections — no port opens on startup."""
        self._control_surface = None
        self._connectors = None
        self._localapi = None
        self._companion = None           # phone companion (LAN) server
        self._phone_cid = None           # the phone's preshared connector id
        self._phone_win = None           # the "Connect a phone" dialog
        try:
            from ..core.connectors import ConnectorRegistry
            from .appcontrol import build_control_surface
            self._control_surface = build_control_surface(self)
            self._connectors = ConnectorRegistry()
            self._connectors.set_pairing_notifier(
                lambda p: self._pairing_request.emit(p))     # → GUI thread (queued)
            self._pairing_request.connect(self._on_pairing_request, Qt.QueuedConnection)
        except Exception:                    # noqa: BLE001 — never block startup on this
            logging.getLogger("ferrodac").warning("control API setup failed", exc_info=True)

    def _on_pairing_request(self, pairing):
        from .connections import PairingDialog
        if self._connectors is None:
            return
        dlg = PairingDialog(pairing, self)
        dlg.exec()
        decision = dlg.decision
        if decision and decision[0]:
            self._connectors.approve(pairing.id, scope=decision[1])
            self.statusBar().showMessage(
                f"Control connector “{pairing.name}” approved ({decision[1]})", 6000)
        else:
            self._connectors.deny(pairing.id)

    def _control_api_running(self) -> bool:
        return self._localapi is not None

    def _control_api_port(self) -> int:
        return self._localapi.port if self._localapi is not None else 0

    def _enable_control_api(self, on: bool):
        app_settings().setValue("control/enabled", bool(on))
        if on and self._localapi is None and self._control_surface is not None:
            from .. import __version__
            from ..net.localapi import LocalApiServer
            want = self._configured_control_port()
            attempts = [want, 0] if want else [0]    # a busy pinned/default port → ephemeral
            last = None
            for p in attempts:
                srv = LocalApiServer(
                    self._control_surface, self._connectors, version=__version__,
                    port=p, on_audit=self._on_control_audit)
                try:
                    srv.start()
                    self._localapi = srv
                    self.statusBar().showMessage(
                        f"Local control API on 127.0.0.1:{srv.port}", 6000)
                    return
                except Exception as exc:     # noqa: BLE001 — try the next candidate port
                    last = exc
                    try:
                        srv.stop()
                    except Exception:
                        pass
            self.statusBar().showMessage(f"Control API failed to start: {last}", 8000)
        elif not on and self._localapi is not None:
            self._localapi.stop()
            self._localapi = None
            self.statusBar().showMessage("Local control API stopped", 4000)

    def autostart_control_api(self) -> None:
        """On by default: bring up the loopback control API on launch unless the user turned
        it off (persisted 'control/enabled'). Called from the entry point AFTER show() — never
        from __init__, so constructing a MainWindow (tests) never opens a port."""
        try:
            enabled = app_settings().value(
                "control/enabled", True, type=bool)
        except Exception:                    # noqa: BLE001
            enabled = True
        if enabled:
            self._enable_control_api(True)

    @staticmethod
    def _configured_control_port() -> int:
        """The control-API port to bind. FERRODAC_CONTROL_PORT wins; else the persisted
        'control/port' setting; else DEFAULT_CONTROL_PORT. Set the env/setting to 0 to force
        an OS-assigned ephemeral port (carried in ~/.config/ferrodac/connector.json). A busy
        pinned/default port falls back to ephemeral at start."""
        env = os.environ.get("FERRODAC_CONTROL_PORT", "").strip()
        if env:
            try:
                return int(env)
            except ValueError:
                pass
        try:
            v = app_settings().value("control/port", None)
            if v is not None and str(v).strip() != "":
                return int(v)
        except Exception:                    # noqa: BLE001 — a bad setting → the default
            pass
        return DEFAULT_CONTROL_PORT

    def _on_control_audit(self, name, verb, ok, detail):
        logging.getLogger("ferrodac.control").info(
            "connector %s: %s %s%s", name, verb, "ok" if ok else "FAIL",
            f" ({detail})" if detail else "")

    def _open_connections(self):
        if getattr(self, "_conn_win", None) is None:
            if self._connectors is None:
                self.statusBar().showMessage("Control API unavailable", 4000)
                return
            from .connections import ConnectionsWindow
            win = ConnectionsWindow(
                self._connectors, is_running=self._control_api_running,
                on_toggle=self._enable_control_api, get_port=self._control_api_port,
                parent=self)
            win.destroyed.connect(lambda: setattr(self, "_conn_win", None))
            self._conn_win = win
        self._conn_win.show()
        self._conn_win.raise_()
        self._conn_win.activateWindow()

    def _connect_phone(self):
        """Start the LAN phone-companion server + show a QR to pair a phone (uploads
        photos into the active project over the shared control surface)."""
        if getattr(self, "_phone_win", None) is not None:      # already open
            self._phone_win.show()
            self._phone_win.raise_()
            self._phone_win.activateWindow()
            return
        if self._control_surface is None or self._connectors is None:
            self.statusBar().showMessage("Control API unavailable", 4000)
            return
        from .. import __version__
        from ..net.companion import CompanionServer
        from .phonepair import PairPhoneDialog, lan_ip

        def _active_name():
            pm = getattr(self, "_project_mgr", None)
            return pm.active.name if pm is not None and pm.active else ""

        # mint the phone's preshared key AFTER we commit to starting — and revoke it
        # on any failure so a live control-scope credential never leaks un-torn-down.
        conn, psk = self._connectors.rotate_preshared("phone", scope="control")
        self._phone_cid = conn.id
        try:
            self._companion = CompanionServer(
                self._control_surface, self._connectors, host="0.0.0.0",
                version=__version__, get_project=_active_name)
            self._companion.start()
        except Exception as exc:              # noqa: BLE001
            self._connectors.revoke(self._phone_cid)
            self._phone_cid = None
            if getattr(self, "_companion", None) is not None:
                self._companion.stop()
            self._companion = None
            self.statusBar().showMessage(f"Phone companion failed to start: {exc}", 8000)
            return
        url = f"http://{lan_ip()}:{self._companion.port}"

        def _regen():
            c, p = self._connectors.rotate_preshared("phone", scope="control")
            self._phone_cid = c.id
            return p

        def _revoke():
            if self._phone_cid:
                self._connectors.revoke(self._phone_cid)
                self._phone_cid = None

        def _teardown(*_):
            if getattr(self, "_companion", None) is not None:
                self._companion.stop()
                self._companion = None
            if self._phone_cid:
                self._connectors.revoke(self._phone_cid)   # kill the link on close
                self._phone_cid = None
            self._phone_win = None

        dlg = PairPhoneDialog(self, url=url, psk=psk,
                              on_regenerate=_regen, on_revoke=_revoke)
        dlg.finished.connect(_teardown)
        self._phone_win = dlg
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        self.statusBar().showMessage(f"Phone companion on {url}", 6000)

    # -- python devices (user-authored virtual instruments) ------------------
    def _add_python_device(self):
        """Mint a new Python device, activate it, and open its config dialog so the
        user can edit the code that produces its channels."""
        try:
            from ..devices.python_device import PythonDevice, save_def
        except Exception as exc:              # noqa: BLE001
            self.statusBar().showMessage(f"Python device unavailable: {exc}", 6000)
            return
        dev = PythonDevice.new()
        save_def(dev.instance_id, dev.code)   # persist the starter so it survives restart
        self.manager.add_user_device(dev, user=True)
        self._open_config(dev.instance_id)    # open the code editor
        self.statusBar().showMessage(
            "Added a Python device — edit its code in the config dialog", 6000)

    def _restore_python_devices(self):
        """Re-mint every saved Python device at startup so a user's virtual instruments
        survive a restart. A bad def must never block launch."""
        try:
            from ..devices.python_device import PythonDevice
            for dev in PythonDevice.restore_all():
                self.manager.add_user_device(dev, user=False)   # silent restore, no curate
        except Exception:                     # noqa: BLE001
            logging.getLogger("ferrodac").warning(
                "python device restore failed", exc_info=True)

    def _open_source_config(self, source_key: str) -> None:
        """The ⚙ on a source card → open its owning device's config/control section.
        Local devices open the ConfigDialog; hub-remote devices open the
        RemoteControlDialog (control sinks over SendCommand, §5.3)."""
        did = source_key.split("/", 1)[0]                # device identity is the first seg
        kind = self.dashboard.source_origin(source_key)
        if kind == "remote":
            from .docks import RemoteControlDialog
            dlg = self._dialogs.get(source_key)
            if dlg is not None:
                dlg.raise_(); dlg.activateWindow(); return
            dlg = RemoteControlDialog(
                did, self.dashboard.remote_name(did),
                self.dashboard.remote_sinks(did), self.dashboard.remote_options(did),
                self.dashboard.send_command, self.dashboard.set_config,
                dashboard=self.dashboard, parent=self,
                heading=self.dashboard.device_title(did, self.dashboard.remote_name(did)))
            dlg.setAttribute(Qt.WA_DeleteOnClose, True)
            dlg.destroyed.connect(lambda *_: self._dialogs.pop(source_key, None))
            self._dialogs[source_key] = dlg
            dlg.show()
        elif kind == "device":
            self._open_config(self.manager.instance_for_uuid(did) or did)

    def _open_cv_config(self, sink_key: str) -> None:
        dlg = self._cv_dialogs.get(sink_key)
        if dlg is not None:
            dlg.raise_()
            dlg.activateWindow()
            return
        dlg = ImageConfigDialog(self.dashboard, sink_key, self)
        dlg.setAttribute(Qt.WA_DeleteOnClose, True)
        dlg.destroyed.connect(lambda *_: self._cv_dialogs.pop(sink_key, None))
        self._cv_dialogs[sink_key] = dlg
        dlg.show()

    def _open_peaks_config(self, sink_key: str) -> None:
        dlg = self._cv_dialogs.get(sink_key)
        if dlg is not None:
            dlg.raise_()
            dlg.activateWindow()
            return
        dlg = CursorDialog(self.dashboard, sink_key, self)
        dlg.setAttribute(Qt.WA_DeleteOnClose, True)
        dlg.destroyed.connect(lambda *_: self._cv_dialogs.pop(sink_key, None))
        self._cv_dialogs[sink_key] = dlg
        dlg.show()

    # -- session save / restore ---------------------------------------------
    @staticmethod
    def _b64(qba) -> str:
        return bytes(qba.toBase64().data()).decode("ascii")

    def _write_session(self, path: str, *, working: bool = False) -> None:
        """Write the current session to `path`.

        `working=True` marks the active project's working.json (this machine's
        devices, window, layout and blobs): it also records "active_layout", the stem
        of the named layout open now (one in the active project's layouts/ folder) or
        None, so a project switch or a restart re-binds only a layout that was really
        open (_linked_layout), and the note ``shared_layout_base``
        (core.layoutbase): the content that layout's file held when this dashboard
        last loaded it or wrote it, so a reopen tells a colleague's change from this
        bench's (_restore_working_session). A working session that could not be read
        when its project was opened is not written over during that open
        (``_working_hold``, _open_unreadable_session). Before 1.4.3 first writes a
        project's working.json, the file is copied once to
        ``<data root>/pre-1.4.3/`` (_keep_pre_143_copy).

        Otherwise `path` is a layout file, written as a read-modify-write that keeps
        every key this version does not write (DESIGN §8.5.4): in a project with
        colleagues, a NEW shared layout (Add layout, a first "Default", "Working
        layout <host>") with the live content and blobs, the arrangement on screen as
        its stamped ``arrangement`` and no devices or window — content autosaves
        write through _write_layout_content instead; in a solo project (or a file
        outside every project) this bench's whole session, as 1.4.2 wrote it, plus
        its arrangement (Q-A6). Identical bytes are not written again."""
        hold = self._working_hold
        if working and hold and self._norm_dir(path) == self._norm_dir(hold):
            return                                 # unreadable at the open: left alone
        if not working:
            self._write_layout_file_now(path)
            return
        data = self._session_data()
        stem = self._active_layout_stem()
        data["active_layout"] = stem
        note = self._shared_base_note(stem, data["layout"])
        if note is not None:                       # per machine: what the open named
            data[BASE_KEY] = note                  # layout held when last loaded/written
        self._put_working(path, data)
        self._note_arrangement(path, data)         # this bench's arrangement record, with
        #                                            the blob it was written with

    def _put_working(self, path: str, data: dict) -> None:
        """A project's working.json, atomically: it is written every few seconds, and a
        crash meanwhile must not truncate and lose the layout."""
        self._keep_pre_143_copy(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, path)

    def _session_data(self) -> dict:
        """The current session as ``_write_session`` writes it (devices, layout,
        dock arrangement, and the channels' order in each panel whose order this
        bench knows: ``panel_order``, beside ``layout``, DESIGN §8.5.9), without the
        working session's own keys."""
        fs = getattr(self, "_fullscreen", None)    # full screen on: save the STASHED chrome
        data = {
            "version": 1,
            "devices": self.manager.export_active(),
            "layout": self.dashboard.export_layout(),
            "dock": {
                "geometry": self._b64(fs["geometry"] if fs else self.saveGeometry()),
                "window": self._b64(fs["state"] if fs else self.saveState()),
                "workspace": self._b64(self.workspace.saveState()),
            },
        }
        order = self.dashboard.export_panel_order()
        if order:
            data[panelorder.KEY] = order
        return data

    def _order_to_write(self, old, layout: dict, stem: "str | None" = None) -> "dict | None":
        """The ``panel_order`` a write of the live ``layout`` puts into the layout
        file ``old`` (its content as read just before; None when missing) of the layout
        ``stem``: this bench's entries, and the file's entries this bench does not
        decide or has not changed since a colleague did; None (the file's key stays as
        it is) when the file holds one in a form this build does not read
        (core.panelorder.merged)."""
        store = self._arrangement_store() if stem is not None else None
        mine = self.dashboard.export_panel_order()
        theirs = panelorder.changed_elsewhere(old, mine, store.order_seen(stem)) \
            if store is not None else set()
        return panelorder.merged(old, layout, {k: v for k, v in mine.items() if k not in theirs},
                                 self.dashboard.order_owned() - theirs)

    # -- layout files: read-modify-writes (DESIGN §8.5.4, PR 14b) --------------
    def _project_of_layout(self, path):
        """The project whose layouts/ folder holds ``path`` (the active one first),
        or None."""
        mgr = getattr(self, "_project_mgr", None)
        if mgr is None or not path:
            return None
        folder = self._norm_dir(os.path.dirname(path))
        try:
            cands = [mgr.active, *mgr.projects()]
        except Exception:                          # noqa: BLE001 — reported; none
            report(logging.getLogger("ferrodac"), "projects of a layout")
            cands = [mgr.active]
        for q in cands:
            if q is not None and self._norm_dir(q.layouts_dir) == folder:
                return q
        return None

    def _read_layout_for_write(self, path: str):
        """A layout file read just before it is replaced: its object, or None when it
        is missing. One that cannot be read (a lock: an antivirus, backup or sync
        tool on Windows) raises OSError, so nothing is written and the write fails
        as a failed write does. One that is not JSON, or not a JSON object (a hand
        edit, a foreign tool), counts as missing once its bytes are kept aside
        (_quarantine_session); when no copy can be made it raises OSError too."""
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, dict):
                return data
            why = "not a JSON object"
        except (ValueError, UnicodeDecodeError) as exc:
            why = str(exc)
        kept = self._quarantine_session(path)
        if not kept.startswith("the saved file was kept"):
            raise OSError(f"{os.path.basename(path)} is not a layout file ({why}) and "
                          f"{kept}: it is not written over")
        logging.getLogger("ferrodac").warning(
            "layout %s is not a layout file (%s); %s, and it is written anew", path,
            why, kept)
        return None

    def _intent_now(self) -> dict:
        """The arrangement on screen, fitted to the panels (the intent)."""
        return arr.fit(self._arranger.tree(), self._arranger.panel_rows())

    def _write_layout_file_now(self, path: str) -> None:
        """_write_session for a layout file (see there). Raises what the read and
        the write raise.

        The layout that is open is merged into its file (core.layoutsave): in a solo
        project the folder may be shared through a sync tool, and hold what another
        computer has changed. Not when the file is missing (nobody has told ferroDAC that
        it was deleted: it is written anew), nor any other layout: that one is new, or the
        user replaces it."""
        p = self._project_of_layout(path)
        stem = os.path.splitext(os.path.basename(path))[0]
        store = self._arrangement_store() if p is not None and p is self._project_mgr.active \
            else None
        rec = store.record(stem) if store is not None else None
        tree = self._intent_now()
        have = arr.info_of(rec)
        shared_form = bool(self._arr_shared_form or arr.has_colleagues(p))
        is_open = layoutsave.same_file(path, self._active_layout_path)
        session = self._session_data()

        def make() -> tuple:
            old = self._read_layout_for_write(path)
            status, fkey = arr.file_key(old)
            known = [fkey.get("shared_at")] if status == "valid" else []
            if have is not None:
                known.append(have.get("shared_at"))
            merges = is_open and old is not None
            saved = self._merged_layout(path, old if merges else None,
                                        self._seen if merges else None, session["layout"])
            layout: dict = saved.layout or {}      # (never None: only a deleted one is)
            if shared_form:
                data = arr.new_layout_write(
                    old, layout, self._b64(self.workspace.saveState()),
                    arr.new_key(tree, bench_label(), arr.stamp(known)),
                    order=self.dashboard.export_panel_order())
            else:
                key = (fkey if status == "valid"   # the same arrangement: the same bytes
                       and arr.signature(fkey) == arr.signature(tree)
                       else arr.new_key(tree, bench_label(), arr.stamp(known)))
                data = arr.solo_write(
                    old, {**session, "layout": layout}, key,
                    order=self._order_to_write(old, layout, stem if store is not None else None))
            data = layoutsave.with_marks(data, saved.marks)
            return json_bytes(data), (saved, data)
        saved, data = layoutsave.replace_file(path, make)
        self._saved_layout(path, saved, data)      # …and the blobs this bench wrote
        if store is not None and arr.file_key(data)[0] == "valid":
            try:                                   # the arrangement written is this
                store.pin(stem, arr.key_info(data[arr.KEY], arr.file_blobs(data)),
                          self._arranger.kinds())  # layout's shared one here now
                store.clear_local(stem)
                if not shared_form:                # a solo layout: what its file holds
                    store.note_written(stem, arr.canonical(data[arr.KEY]))
            except Exception:                      # noqa: BLE001 — reported; secondary
                report(logging.getLogger("ferrodac"), "arrangement record", key=path)
                return
            self._save_arrangement_store(store)

    def _write_layout_content(self, path: str) -> None:
        """What was changed on this dashboard, written into a shared layout file (a
        project with colleagues; DESIGN §8.5.4). The rest of the layout stays as the
        file holds it, also where colleagues have changed it since this dashboard
        showed it (core.layoutsave), and so does every other value — the arrangement,
        the blobs, devices and window, unknown keys — except that a shared
        arrangement an older bench dropped from the file (or an earlier one put back)
        is restored, with its own stamp and blobs (core.arrangement.restore_for).
        Never built from _session_data(): this bench's window, devices and blobs never
        reach the file. A layout that was deleted, with nothing changed here, is not
        made again. Raises what the read and the write raise; nothing is written then."""
        layout = self.dashboard.export_layout()
        if self._layout_wrote and not self._merges_versions() and self._canonical_layout(
                (self._read_session_data(path) or {}).get("layout")) != self._held(path):
            self._layout_put_back = True           # a record has replaced what was written here
        saved, data = self._put_into_layout(path, self._seen, layout, self._order_to_write)
        if data is None:
            logging.getLogger("ferrodac").info(
                "layout %s was deleted, and nothing was changed here: it stays deleted",
                os.path.basename(path))
            return
        self._saved_layout(path, saved, data)

    def _put_into_layout(self, path: str, seen, layout: dict, order) -> tuple:
        """``layout`` merged into the shared layout file ``path``, with ``seen`` as the
        base: ``(core.layoutsave.Saved, what the file holds now; None: it stays
        deleted)``. ``order``: a function of the file, its new layout and the layout's name
        that gives the ``panel_order`` for it (None: the file's)."""
        stem = self._layout_stem_of(path)
        store = self._arrangement_store() if stem is not None else None

        def make() -> tuple:
            old = self._read_layout_for_write(path)
            restore = None
            if store is not None and stem is not None:
                try:
                    restore = arr.restore_for(old, store.record(stem))
                except Exception:                  # noqa: BLE001 — reported; no restore
                    report(logging.getLogger("ferrodac"), "arrangement restore", key=path)
            # (None for a file that is there: it could not be read and was kept aside)
            broken = old is None and os.path.exists(path)
            saved = self._merged_layout(path, old, None if broken else seen, layout)
            if saved.layout is None:
                return None, (saved, None, None)
            data = layoutsave.with_marks(arr.content_write(
                old, saved.layout, restore,
                order=order(old, saved.layout, stem) if order else None), saved.marks)
            return json_bytes(data), (saved, data, restore)
        saved, data, restore = layoutsave.replace_file(path, make)
        if restore is not None:
            logging.getLogger("ferrodac").info(
                "layout %s: the shared arrangement %s (dropped by an older bench) is "
                "back in the file", os.path.basename(path),
                arr.stamp_text(restore.get("shared_by"), restore.get("shared_at")))
        return saved, data

    def _merged_layout(self, path: str, old, seen, layout: dict) -> "layoutsave.Saved":
        """core.layoutsave.merged for the layout file ``path``, which holds ``old``."""
        try:
            written = os.path.getmtime(path)
        except OSError:
            written = None
        p = self._project_of_layout(path)
        return layoutsave.merged(
            path, old, seen, layout, layoutsave.sides(
                self._this_side(), old, written, time.time(), p.version if p else 0),
            os.path.splitext(os.path.basename(path))[0])

    def _saved_layout(self, path: str, saved: "layoutsave.Saved", data: dict) -> None:
        """The dashboard was just saved into the layout file ``path``, which holds
        ``data`` now."""
        self._seen = saved.seen
        self._layout_on_disk = (path, self._canonical_layout(data["layout"]))
        self._layout_wrote = True
        self._deciding.look()                      # (what others changed is in the file now)
        self._note_layout_file(path, data)
        said = self._questions_raised(path, saved)
        if said:
            self.statusBar().showMessage(said, QUESTION_MS)

    def _questions_raised(self, path: str, saved: "layoutsave.Saved") -> str:
        """What to tell the user about the questions a save has raised in the layout file
        ``path``. The next record of the hub has them as well: that is not said again. (What
        the same action says after it, a switch or a commit, does not hide it for good.)"""
        p = self._project_of_layout(path)
        name = os.path.splitext(os.path.basename(path))[0]
        if p is not None and saved.marks:
            self._hub_records.told(p.id, f"layouts/{name}.json", saved.marks)
        for entry in saved.asked:
            logging.getLogger("ferrodac").info("layout %s: open question: %s: %s", name,
                                               entry.get("label"), entry.get("values"))
        said = " ".join(asked_at_save(name, saved.asked))
        if said:
            self._question_line.due(said, QUESTION_MS)
        return said

    def _keep_pre_143_copy(self, path: str) -> None:
        """Before 1.4.3 first writes a project's working.json, copy it once to
        ``<data root>/pre-1.4.3/<project id>-working.json``, next to the F1 bundles
        and outside the project (no git sees it). The copy is made whenever there is
        none yet and the store has no note of it, also while the store cannot be read
        (a lock), so a later write never takes a working.json 1.4.3 wrote for the
        pre-1.4.3 one; the store is marked only when it can be written. A store of a
        later format (a newer version ran here) makes none. Never raises: a copy
        that cannot be made is logged and the write goes on."""
        p = self._project_mgr.active if getattr(self, "_project_mgr", None) else None
        store = self._arr_store
        if p is not None and self._norm_dir(path) == self._norm_dir(p.working_path):
            pid = p.id
            store = self._arrangement_store()
        elif store is not None and self._norm_dir(path) == self._norm_dir(store.working_path):
            pid = store.project_id
        else:
            return
        if (not pid or store is None or getattr(store, "newer", False)
                or store.data.get("pre_1_4_3")):
            return
        safe = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in str(pid))
        dest = os.path.join(self._app_dir(), "pre-1.4.3", f"{safe}-working.json")
        try:
            if os.path.exists(path) and not os.path.exists(dest):
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.copy2(path, dest)
                logging.getLogger("ferrodac").info(
                    "kept this bench's working session of %s as it was before 1.4.3: %s",
                    pid, dest)
        except OSError:
            report(logging.getLogger("ferrodac"), "pre-1.4.3 copy", key=dest)
            return
        if store.writable:
            store.data["pre_1_4_3"] = dest if os.path.exists(dest) else "-"
            store.dirty = True

    # -- writes wait for a running sync (DESIGN §8.5.4) -------------------------
    def _sync_running(self, p) -> bool:
        sync = getattr(self, "_project_sync", None)
        return bool(sync is not None and p is not None and sync.running(p.id))

    def _when_sync_done(self, pid: str, fn) -> None:
        """Run ``fn`` once the running sync of project ``pid`` has finished: a layout
        written in the middle of it would only make its merge begin again."""
        self._after_sync.setdefault(pid, []).append(fn)

    def _on_sync_state(self, pid: str) -> None:
        """A project's sync state changed: run the layout writes that waited for it."""
        sync = getattr(self, "_project_sync", None)
        for q in ([pid] if pid else list(self._after_sync)):
            if not self._after_sync.get(q) or (sync is not None and sync.running(q)):
                continue
            for fn in self._after_sync.pop(q, []):
                try:
                    fn()
                except Exception:                  # noqa: BLE001 — reported + shown
                    report(logging.getLogger("ferrodac"), "layout write after a sync")
                    self.statusBar().showMessage("Layout NOT autosaved — see the log",
                                                 10000)

    # -- this bench's arrangement (DESIGN §8.5.3, §8.5.4) ----------------------
    def _arrangement_store(self) -> "arr.ArrangementStore | None":
        """The active project's per-machine arrangement store (loaded once per
        project): ``<app data dir>/arrangements/<project id>.json``. It follows the
        project to another folder under the same id (Share project's ☁ copy), and a
        store that could not be read (a lock) is read again until it can be. At its
        load, the records of layouts no longer in the project get ``missing_since``
        (and go after 30 days)."""
        p = self._project_mgr.active if getattr(self, "_project_mgr", None) else None
        if p is None:
            return None
        store = self._arr_store
        if (store is None or getattr(store, "project_id", None) != p.id
                or store.read_failed):
            store = arr.ArrangementStore.load(
                arr.ArrangementStore.path_for(self._app_dir(), p.id))
            store.project_id = p.id
            store.working_path = p.working_path
            self._arr_store = store
            self._sweep_arrangements(p, store)
        elif self._norm_dir(store.working_path) != self._norm_dir(p.working_path):
            store.working_path = p.working_path  # the same project, moved (☁ copy)
        store.colleagues = arr.has_colleagues(p)
        return store

    def _sweep_arrangements(self, p, store=None) -> None:
        """Note ``missing_since`` on the records of ``p``'s layouts that are gone
        (dropped 30 days later; a layout that comes back finds its record).
        Never raises."""
        try:
            store = store if store is not None else self._arrangement_store()
            if store is not None and p is not None and store.writable:
                store.sweep(p.layouts())
        except Exception:                          # noqa: BLE001 — reported; secondary
            report(logging.getLogger("ferrodac"), "arrangement records sweep")

    def _move_arrangement(self, old: str, new: str) -> None:
        """A layout of the active project was renamed (here, or by a colleague and
        found by content): this bench's record of it follows, when the new name has
        none. Never raises."""
        store = self._arrangement_store()
        if store is None or not old or not new:
            return
        try:
            moved = store.move(old, new)
        except Exception:                          # noqa: BLE001 — reported; secondary
            report(logging.getLogger("ferrodac"), "arrangement record move", key=old)
            return
        if moved:
            self._save_arrangement_store(store)

    def _save_arrangement_store(self, store) -> None:
        """Write the store when it changed. It is secondary to the session it
        describes, so a failure (a lock by an antivirus or backup tool) is logged,
        rate-limited, and never fails the save of working.json or a layout: the
        store stays dirty and the next write tries again."""
        try:
            store.save()
        except OSError:
            report(logging.getLogger("ferrodac"), "arrangement store save",
                   key=store.path)

    def _note_arrangement(self, path: str, data: dict) -> None:
        """``path`` (a project's working.json) now holds ``data``: record the
        intended arrangement on screen for the open layout, with the SHA-256 of the
        blob written beside it (``working_sig``), and save the store. In a project
        with colleagues it is this bench's ``local`` when it differs from the
        layout's shared arrangement (DESIGN §8.5.6's diff), else ``local`` is null
        and only the front tabs are kept (``front``); in a solo project it is the
        layout's arrangement itself (``shared``, Q-A6); unbound, the ``unbound``
        record. Never raises: working.json is written by now
        (see _save_arrangement_store)."""
        if not self._arranger.ready:
            return
        try:
            store = self._arrangement_store()
            if store is None or self._norm_dir(store.working_path) != self._norm_dir(path):
                store = self._arr_store            # the project being left (a switch)
                if (store is None
                        or self._norm_dir(store.working_path) != self._norm_dir(path)):
                    return
            key = self._active_layout_stem()
            tree = self._arranger.tree()
            kinds = self._arranger.kinds()
            mine = {pid: kinds[pid] for pid in arr.tree_leaves(tree) if pid in kinds}
            if key is None:                        # (arr.UNBOUND)
                store.set_local(arr.UNBOUND, tree, mine)
            else:
                self._record_on_screen(store, key, tree, kinds)
            # this bench's channel order and view of the open layout (PR 15)
            store.note_order(key, self.dashboard.known_orders())
            store.note_view(key, {pid: (kinds.get(pid, ""), st) for pid, st
                                  in self.dashboard.view_state().items()
                                  if kinds.get(pid)})
            dock = data.get("dock")
            store.note_working(key, arr.blob_signature(
                dock.get("workspace") if isinstance(dock, dict) else None))
        except Exception:                          # noqa: BLE001 — reported; secondary
            report(logging.getLogger("ferrodac"), "arrangement record", key=path)
            return
        self._save_arrangement_store(store)

    def _record_on_screen(self, store, key: str, tree: dict, kinds: dict) -> None:
        """Record ``tree`` (the intent on screen) for the layout ``key``: see
        _note_arrangement. The record also remembers the layout's panels as they are
        now (``note_panels``), so a layout this bench changed a lot, panel by panel,
        still finds its record at the next open (rule 2)."""
        store.migrate(key)
        info = store.shared_info(key)
        if info is None:                           # (every open pins one; a safety net)
            store.pin(key, {"tree": tree, "from": "blob"}, kinds)
            store.note_panels(key, kinds)
            return
        store.note_panels(key, kinds)
        if not getattr(store, "colleagues", False):
            if arr.signature(tree) != arr.signature(info["tree"]):
                store.pin(key, {"tree": tree, "from": "blob"}, kinds)
            return
        shared = arr.fit(info["tree"], self._arranger.panel_rows())
        if arr.diff(shared, tree):
            base = store.local_base(key) if store.local(key) is not None else None
            store.set_mine(key, tree, kinds, base or arr.signature(info["tree"]))
        else:
            store.clear_local(key)
            store.set_fronts(key, arr.fronts(tree))

    def _note_layout_file(self, path: str, data: dict) -> None:
        """This bench just wrote the layout file ``path`` with ``data``: when it is a
        layout of the active project, its record remembers the file's blobs
        (``file_sig``), so File ▸ Open of a solo project's layout tells this bench's
        own file from one written since by someone else, and the file's
        ``panel_order`` entries (``order_seen``, _order_for_open). Never raises."""
        try:
            stem = self._layout_stem_of(path)
            store = self._arrangement_store() if stem is not None else None
            if store is None or stem is None:
                return
            store.note_file(stem, arr.file_signature(data))
            store.note_order_seen(stem, panelorder.memory_of(   # as this bench shows them:
                {**data, panelorder.KEY: {**panelorder.entries_of(data),   # the file may have
                                          **self.dashboard.export_panel_order()}}))   # newer
        except Exception:                          # noqa: BLE001 — reported; secondary
            report(logging.getLogger("ferrodac"), "arrangement record", key=path)
            return
        self._save_arrangement_store(store)

    def _layout_stem_of(self, path) -> "str | None":
        """The stem of ``path`` when it is a layout in the active project's layouts/
        folder, else None."""
        p = self._project_mgr.active
        if p is None or not path:
            return None
        if self._norm_dir(os.path.dirname(path)) != self._norm_dir(p.layouts_dir):
            return None
        return os.path.splitext(os.path.basename(path))[0]

    def _arrangement_for_open(self, data: dict, path: str,
                              layout_from: "str | None", bound=None) -> "dict | None":
        """The arrangement an open of the session ``data`` (read from ``path``; its
        layout from ``layout_from``) shows once its layout is imported, decided
        beside the content (DESIGN §8.5.8). ``bound``: the layout file the open binds
        (default: ``layout_from``, else the layout working.json names, else
        ``path``); its record on this bench decides:

        - a project with colleagues: this bench's ``local`` arrangement of the
          layout when it has one, else the layout's shared one
          (core.arrangement.effective_shared, pinned in the record), except that a
          Share newer than the one ``local`` was made against replaces it (Q-A1: it
          is kept as ``before``, and the status line says so). The first 1.4.3 open
          pins this bench's own arrangement (working.json's blobs) as the shared
          one, and an older version's rearrangement since (``working_sig``) becomes
          ``local``, so the upgrade changes nothing on screen (§8.5.4);
        - a solo project: the layout's arrangement as this bench keeps it, or, at a
          File ▸ Open of a file written since by someone else, the file's (as 1.4.2;
          this bench's is kept as ``before``);
        - unbound, or a file outside layouts/: what this machine's working session
          or the file holds (its key, else its blobs).

        None when a blob cannot be decoded, or anything unexpected happens (logged):
        the caller restores the blob the 1.4.2 way and captures the result. Never
        raises."""
        name = os.path.basename(layout_from or path)
        self._arr_fallback_stem = None
        self._arr_notice = ""                      # (the last open's line only)
        try:
            tree = self._arrangement_for_open_inner(data, path, layout_from, bound)
            store = self._arr_store
            if store is not None and store.dirty:  # what the open decided (a pinned
                self._save_arrangement_store(store)   # shared one, `before`) is kept
            return tree
        except arr.BlobError as exc:
            logging.getLogger("ferrodac").warning(
                "the panel arrangement of %s could not be read (%s); restoring it as "
                "saved", name, exc)
        except Exception:                          # noqa: BLE001 — reported; as saved
            report(logging.getLogger("ferrodac"), "panel arrangement of an open",
                   key=name)
        return None

    def _open_bound(self, data: dict, path: str, layout_from: "str | None", bound):
        """``(bound, stem, is_working)`` of an open of the session ``data`` read from
        ``path`` (its layout from ``layout_from``): the layout file the open binds
        (``bound`` when given, else ``layout_from``, else the layout working.json
        names, else ``path``), its stem when it lies in the active project's layouts/
        folder (else None), and whether ``path`` is that project's working.json."""
        p = self._project_mgr.active
        is_working = p is not None and self._norm_dir(path) == self._norm_dir(p.working_path)
        if bound is None:
            if layout_from is not None:
                bound = layout_from
            elif is_working:
                bound = self._linked_layout(p, data)
            else:
                bound = path
        stem = self._layout_stem_of(bound) if bound else None
        return bound, stem, is_working

    def _arrangement_for_open_inner(self, data: dict, path: str,
                                    layout_from: "str | None", bound) -> "dict | None":
        p = self._project_mgr.active
        store = self._arrangement_store()
        rows = self._arranger.panel_rows()
        bound, stem, is_working = self._open_bound(data, path, layout_from, bound)
        if store is None or p is None or stem is None or not bound:
            return self._arrangement_unbound(store, data, is_working, rows)
        self._arr_fallback_stem = stem
        store.migrate(stem)
        if arr.has_colleagues(p):
            return self._arrangement_shared_open(store, stem, str(bound), data, path,
                                                 is_working, rows)
        return self._arrangement_solo_open(store, stem, str(bound), data, path,
                                           is_working, rows)

    def _arrangement_unbound(self, store, data, is_working: bool, rows) -> dict:
        """_arrangement_for_open of a dashboard bound to no layout of the project (or
        a file outside layouts/): this bench's ``unbound`` record while working.json
        still holds the blob written with it, else what the session or file holds."""
        if store is not None and is_working:
            dock = data.get("dock")
            blob = dock.get("workspace") if isinstance(dock, dict) else None
            if (store.working_sig and store.working_sig == arr.blob_signature(blob)
                    and store.working_key is arr.UNBOUND):
                rec = store.local(arr.UNBOUND)
                if rec is not None and arr.fits(rec, store.kinds(arr.UNBOUND), rows):
                    return rec
        mine = store.local(arr.UNBOUND) if store is not None and is_working else None
        tree = self._decode_session(data, legends_from=mine)
        if mine is not None and arr.diff(mine, arr.fit(tree, rows)):
            store.keep_before(arr.UNBOUND, "older version")   # an older version
        return tree                                            # arranged it since

    def _decode_session(self, data, legends_from=None) -> dict:
        """The arrangement a session or layout file holds: its valid ``arrangement``
        key, else its blobs decoded (raises BlobError). Docks saved floating are
        noted as docked again. A blob cannot hold a legend's place, so a tree
        decoded from blobs takes the legends of ``legends_from``: the arrangement
        this bench showed before, which it is compared with or replaces (an older
        version that rewrote the blob did not move a legend; arr.with_legends)."""
        status, key = arr.file_key(data)
        if status == "valid":
            return arr.canonical(key)
        tree, floating = arr.tree_from_session(data)
        if floating:                               # saved floating: docked again
            titles = {pp.panel_id: pp.title for pp in self.dashboard.panels()}
            note_redocked([titles.get(pid, pid) for pid in floating], "on restore")
        return arr.with_legends(tree, legends_from)

    def _arrangement_solo_open(self, store, stem: str, bound: str, data, path: str,
                               is_working: bool, rows) -> dict:
        """_arrangement_for_open in a solo project (Q-A6). The record's ``written``
        is the arrangement the layout file holds as this bench last wrote or loaded
        it (the autosave writes the layout only when this bench's arrangement
        differs from it, _solo_arrangement_changed); an open that shows the file's
        own arrangement notes it, and the first 1.4.3 open notes what it shows."""
        tree = self._arrangement_solo_tree(store, stem, bound, data, path, is_working,
                                           rows)
        if store.written(stem) is None:
            store.note_written(stem, tree)
        return tree

    def _arrangement_solo_tree(self, store, stem: str, bound: str, data, path: str,
                               is_working: bool, rows) -> dict:
        kinds = self._arranger.kinds()
        if is_working:
            dock = data.get("dock")
            blob = dock.get("workspace") if isinstance(dock, dict) else None
            sig_ok = bool(store.working_sig) and store.working_sig == arr.blob_signature(blob)
            if sig_ok and store.working_key == stem:
                tree = store.shown(stem)
                if tree is not None and arr.fits(tree, store.kinds(stem), rows):
                    return tree
            tree = arr.fit(self._decode_session(data, legends_from=store.shown(stem)),
                           rows)
            if not sig_ok:                         # an older version arranged it since
                for key in {stem, store.working_key}:
                    old = store.shown(key)
                    if old is not None and arr.diff(old, tree):
                        store.set_before(key, old, "older version")
            store.pin(stem, {"tree": tree, "from": "blob"}, kinds)
            return tree
        same_file = self._norm_dir(path) == self._norm_dir(bound)
        fdata = data if same_file else self._read_session_data(bound)
        fsig = arr.file_signature(fdata)
        trust = store.file_sig(stem) is None or store.file_sig(stem) == fsig
        info = arr.effective_shared(fdata, store.record(stem), rows, trust_record=trust)
        old = store.shown(stem)
        if info["rule"] == 2:
            tree = old if old is not None else arr.canonical(info["tree"])
        else:
            tree = arr.fit(info["tree"], rows)
            if info["rule"] in (3, 4) and old is not None:   # (a blob holds no legend)
                tree = arr.fit(arr.with_legends(tree, old), rows)
            if old is not None and arr.diff(old, tree):
                store.set_before(stem, old, "file changed")
            store.pin(stem, info, kinds)
            if info["rule"] != "1r":               # the file's own arrangement, shown
                store.note_written(stem, tree)
        store.note_file(stem, fsig)
        return tree

    def _arrangement_shared_open(self, store, stem: str, bound: str, data, path: str,
                                 is_working: bool, rows) -> dict:
        """_arrangement_for_open in a project with colleagues (DESIGN §8.5.4,
        §8.5.5)."""
        kinds = self._arranger.kinds()
        had = store.shared_info(stem)
        prev = arr.signature(had["tree"]) if had is not None else None
        shown_before = store.shown(stem)
        same_file = not is_working and self._norm_dir(path) == self._norm_dir(bound)
        fdata = data if same_file else self._read_session_data(bound)
        session = self._arr_session if (is_working and self._arr_session is not None) \
            else data
        info = arr.effective_shared(fdata, store.record(stem), rows,
                                    not_after=self._arr_not_after,
                                    fallback=session if fdata is None else None)
        # a tree decoded from this bench's session blob has the legends of what this
        # bench showed (its record), else of the shared arrangement: a blob cannot
        # hold a legend's place, so an older version never moved one
        ref = shown_before if had is not None else info["tree"]
        decoded = None
        if is_working and isinstance(session, dict) and session.get("active_layout") == stem:
            dock = session.get("dock")
            blob = dock.get("workspace") if isinstance(dock, dict) else None
            if not (store.working_sig and store.working_sig == arr.blob_signature(blob)
                    and store.working_key == stem):
                decoded = arr.fit(self._decode_session(session, legends_from=ref), rows)
        mine_from_session = None
        if self._arr_session_mine == stem and had is None and store.local(stem) is None:
            mine_from_session = arr.fit(
                self._decode_session(session, legends_from=info["tree"]), rows)
        replaced = False
        if decoded is not None and had is None:    # the first 1.4.3 open here
            if info["from"] == "key" and info["rule"] == 1:
                store.pin(stem, info, kinds)
                if arr.diff(arr.fit(info["tree"], rows), decoded):
                    store.set_before(stem, decoded, "replaced")
                    replaced = True
            else:                                  # this bench's own arrangement: the
                store.pin(stem, {"tree": decoded, "from": "blob",          # screen stays
                                 "own": True}, kinds)
        elif decoded is not None:                  # upgraded again: an older version
            store.pin(stem, info, kinds)           # arranged it meanwhile
            old_local = store.local(stem)
            if arr.diff(arr.fit(info["tree"], rows), decoded):
                store.set_mine(stem, decoded, kinds, arr.signature(info["tree"]))
            else:
                store.clear_local(stem)
            if old_local is not None and arr.diff(old_local, decoded):
                store.set_before(stem, old_local, "older version")
        else:
            store.pin(stem, info, kinds)
            if mine_from_session is not None and arr.diff(
                    arr.fit(info["tree"], rows), mine_from_session):
                store.set_mine(stem, mine_from_session, kinds,
                               arr.signature(info["tree"]))
            elif (had is not None and had.get("own") and info["rule"] == 1
                    and store.local(stem) is None
                    and arr.diff(arr.fit(had["tree"], rows), arr.fit(info["tree"], rows))):
                # the first Share after the upgrade replaces this bench's own 1.4.2
                # arrangement (Q-A1, Q-A9): it is kept one click away, as `local` is
                store.set_before(stem, arr.fit(had["tree"], rows), "replaced")
                replaced = True
        now = store.shared_info(stem)
        sig_now = arr.signature(now["tree"]) if now is not None else None
        mine = store.local(stem)
        if mine is not None:
            base = store.local_base(stem)
            if base is None:                       # made against the one shown so far
                store.set_mine(stem, mine, kinds, sig_now)
            elif base != sig_now and now is not None and now["from"] == "key":
                store.set_before(stem, mine, "replaced")   # Q-A1: a newer Share replaces
                store.clear_local(stem)                    # it at this open; kept as
                replaced = True                            # `before`
            elif base != sig_now:                  # re-derived (rules 3, 4), not shared:
                if arr.fits(mine, store.kinds(stem), rows):   # this bench's own stays,
                    store.set_mine(stem, mine, kinds, sig_now)   # made against it now
                else:                              # …unless it is of another layout (one
                    store.set_before(stem, mine, "file changed")   # re-created under
                    store.clear_local(stem)                        # the same name)
        store.note_panels(stem, kinds)
        if now is not None and now["from"] == "key" and store.local(stem) is None and (
                replaced or (had is not None and prev != sig_now)):
            self._arr_notice = (
                f"Opened “{stem}” with the arrangement "
                f"{arr.stamp_text(now.get('shared_by'), now.get('shared_at'))}."
                + (" Yours is kept: View ▸ Arrangement ▸ Back to my arrangement."
                   if replaced else ""))
        return store.shown(stem) or arr.fit(info["tree"], rows)

    def _arrangement_after_bind(self, path: str) -> None:
        """The dashboard on screen was just bound to the existing shared layout
        ``path`` (_bind_shared_layout, the rename match): the layout's shared
        arrangement is pinned on this bench when it was not yet, and the arrangement
        on screen becomes this bench's ``local`` when it differs from it. Never
        raises."""
        stem = self._layout_stem_of(path)
        store = self._arrangement_store() if stem is not None else None
        if store is None or stem is None or not self._arranger.ready:
            return
        try:
            store.migrate(stem)
            rows = self._arranger.panel_rows()
            kinds = self._arranger.kinds()
            if store.shared_info(stem) is None:
                try:
                    info = arr.effective_shared(self._read_session_data(path), None, rows)
                except arr.BlobError:
                    info = {"tree": arr.fit(None, rows), "from": "none"}
                store.pin(stem, info, kinds)
            self._record_on_screen(store, stem, self._arranger.tree(), kinds)
        except Exception:                          # noqa: BLE001 — reported; secondary
            report(logging.getLogger("ferrodac"), "arrangement record", key=path)
            return
        self._save_arrangement_store(store)

    # -- the channels' order and this bench's view at an open (PR 15) -------------
    def _order_for_open(self, data: dict, path: str, layout_from: "str | None",
                        bound) -> tuple:
        """``(order, memory, seen, view_key)`` of an open (see _open_session_data):

        - ``order``: the ``panel_order`` of the layout file the layout comes from
          (``layout_from``'s; the bound layout file's when this machine's session
          shows it; else the file opened);
        - ``memory``: this bench's last order of each panel of the bound layout
          (_order_memory; when this machine's session is shown, its own entries,
          the newest, over it);
        - ``seen``: the bound layout file's entries as this bench last read or wrote
          them (_order_seen_at_open): an entry of ``order`` still equal to it has not
          changed since, so ``memory`` wins over it (Dashboard._apply_orders);
        - ``view_key``: the store record whose view the open brings back (the bound
          layout's; ``arr.UNBOUND`` for this machine's unbound session; False:
          none).

        Never raises."""
        try:
            bound, stem, is_working = self._open_bound(data, path, layout_from, bound)
            memory = self._order_memory(stem)
            if layout_from is not None:
                fpath = layout_from
            elif is_working and stem is not None:
                # this bench's session of a layout: its entries are this bench's own,
                # the newest; the order is the layout file's (a colleague's may be newer)
                memory.update(panelorder.memory_of(data))
                fpath = bound
            else:
                fpath = None
            fdata = self._read_session_data(fpath) if fpath is not None else data
            order = panelorder.entries_of(fdata)
            from_bound = stem is not None and (
                self._layout_stem_of(fpath if fpath is not None else path) == stem)
            seen = self._order_seen_at_open(stem, fdata) if from_bound else {}
            view_key = stem if stem is not None else (arr.UNBOUND if is_working else False)
            return order, memory, seen, view_key
        except Exception:                          # noqa: BLE001 — reported; routing order
            report(logging.getLogger("ferrodac"), "panel order of an open")
            return None, None, None, False

    def _order_seen_at_open(self, stem, fdata) -> dict:
        """The layout ``stem``'s file entries as this bench last read or wrote them
        (the store's ``order_seen``), before this open notes the ones the file
        ``fdata`` holds now as seen. {} when there is no store. Never raises."""
        try:
            store = self._arrangement_store() if stem else None
            if store is None:
                return {}
            seen = store.order_seen(stem)
            if isinstance(fdata, dict):
                store.note_order_seen(stem, panelorder.memory_of(fdata))
                if store.dirty:
                    self._save_arrangement_store(store)
            return seen
        except Exception:                          # noqa: BLE001 — reported; none
            report(logging.getLogger("ferrodac"), "panel order seen", key=stem)
            return {}

    def _order_memory(self, stem) -> dict:
        """{panel id: (kind, keys)}: this bench's last order of each panel of the
        layout ``stem`` (DESIGN §8.5.9), for the panels its file has no entry for (an
        older bench dropped it): this machine's arrangement store, which every
        working.json write brings up to date (and every reopen path writes it
        first), else this machine's working session when it is bound to that
        layout. Never raises."""
        if not stem:
            return {}
        out: dict = {}
        try:
            sess = getattr(self, "_arr_session", None)
            if isinstance(sess, dict) and sess.get("active_layout") == stem:
                out.update(panelorder.memory_of(sess))
            store = self._arrangement_store()
            if store is not None:
                out.update(store.order(stem))
        except Exception:                          # noqa: BLE001 — reported; none
            report(logging.getLogger("ferrodac"), "panel order memory", key=stem)
        return out

    def _restore_view(self, key, *, notice: bool = True) -> None:
        """Bring back what each panel's view keeps on this bench for the layout
        ``key`` (its store record: a chart's Y zoom, a waterfall's colour range;
        Q-A4), on the panels of the same id and kind. False: nothing. The open's
        notice (``notice``) names the charts that show a Y range kept from last
        time, so a curve outside it is not taken for missing data. The key is
        remembered for the landing that follows the open (_land_at_open). Never
        raises."""
        self._view_key = key
        if notice:
            self._view_notice = ""
        if key is False:
            return
        try:
            store = self._arrangement_store()
            if store is None:
                return
            view = store.view(key)
            done = self.dashboard.apply_view_state({pid: v[1] for pid, v in view.items()},
                                                   {pid: v[0] for pid, v in view.items()})
            if notice:
                self._view_notice = kept_y_text(
                    [pp.title for pp in self.dashboard.panels() if pp.panel_id in done
                     and pp.kind == "chart" and "y" in (view[pp.panel_id][1] or {})])
        except Exception:                          # noqa: BLE001 — reported; secondary
            report(logging.getLogger("ferrodac"), "panel view of an open")

    def _land_at_open(self, p) -> None:
        """The landing on a finished campaign that an open makes (startup, a project
        switch; _land_on_campaign). Its new slice fits Y and the colour range again,
        as a navigation does, but it is not the user's: the view this bench keeps
        for the layout just opened comes back over it (Q-A4), so the next write
        does not drop it. Before a startup's deferred restore (no open yet) there
        is nothing to bring back: that restore brings it after the landing."""
        self._land_on_campaign(p)
        key = getattr(self, "_view_key", False)
        if key is not False:
            self._restore_view(key, notice=False)

    def _arrange_open(self, tree: "dict | None", held: list) -> list:
        """Show the arrangement of an open, in its first synchronous pass (before
        the window paints): ``tree``, fitted to the panels; or, when the blob could
        not be decoded (None), what 1.4.2's restore of it gave — the group blobs
        applied once the outer arrangement has its size (bug a), then captured, and
        pinned as the layout's shared arrangement here when it had none. Returns
        the restore problems (a group blob that did not restore). Never raises."""
        acts = getattr(self, "_arr_actions", None)
        if acts is not None:
            acts.refresh_soon()                    # the chip, for what this open shows
        try:
            if tree is not None:
                self._arranger.apply(tree)
                self._arranger.first_pass()
                return []
            for lay in (self.layout(), self.workspace.layout()):
                if lay is not None:
                    lay.activate()
            problems = self.dashboard.apply_group_states(held)
            self._arranger.adopt()
            self._pin_adopted()
            return problems
        except Exception as exc:                   # noqa: BLE001 — reported + returned
            report(logging.getLogger("ferrodac"), "panel arrangement")
            return [f"panel arrangement could not be applied: {exc}"]

    def _pin_adopted(self) -> None:
        """The arrangement 1.4.2's restore gave (the decoder failed) becomes the
        layout's shared arrangement on this bench when it had none (``from:
        blob``), as a decoded one would."""
        stem, self._arr_fallback_stem = self._arr_fallback_stem, None
        store = self._arrangement_store() if stem else None
        if store is None or not stem or store.shared_info(stem) is not None:
            return
        store.pin(stem, {"tree": self._arranger.tree(), "from": "blob"},
                  self._arranger.kinds())

    def _arrange_fresh(self, path, layout: "dict | None" = None, data=None) -> list:
        """A layout's panels imported without a session (a fresh open): the layout's
        arrangement on this bench (this bench's ``local`` when it has one, else its
        shared one: the file's key, else this bench's record, else its blobs
        decoded, pinned; DESIGN §8.5.4), applied before the window paints. A blob
        the decoder cannot read gives 1.4.2's fresh open: every panel side by side,
        each group box's blob restored at the group's final size (bug a), captured.
        Returns the restore problems; never raises."""
        held = self.dashboard.take_pending_group_states()
        if path is None:
            return self._arrange_open(arr.empty_tree(), [])
        fdata = data if isinstance(data, dict) else {"layout": layout or {}}
        tree = self._arrangement_for_open(fdata, path, None)
        if tree is None:
            return self._arrange_open(None, held)
        return self._arrange_open(tree, [])

    def _schedule_arrangement_save(self) -> None:
        self._gestures += 1                        # (the catch-up's guard)
        if getattr(self, "_autosave_on", False):
            self._arrangement_timer.start()
        acts = getattr(self, "_arr_actions", None)
        if acts is not None:                       # the chip; `before` until a gesture
            acts.on_gesture()

    def _save_arrangement(self) -> None:
        """A gesture changed this bench's arrangement: save its record and this
        machine's working session — never a shared layout file (DESIGN §8.5.3). A
        solo project's open layout is written too, as its autosave does (Q-A6)."""
        self._arrangement_timer.stop()
        p = self._project_mgr.active
        if not getattr(self, "_autosave_on", False) or p is None:
            return
        if self._active_layout_path and not arr.has_colleagues(p):
            self._autosave_timer.stop()
            self._do_autosave()
            return
        path = self._working_path()
        try:
            self._write_session(path, working=True)
        except Exception:                          # noqa: BLE001 — reported + shown
            report(logging.getLogger("ferrodac"), "arrangement save", path=path)
            self.statusBar().showMessage("Layout NOT autosaved — see the log", 10000)

    @staticmethod
    def _norm_dir(path: str) -> str:
        return os.path.normcase(os.path.abspath(path))

    def _active_layout_stem(self):
        """The file stem of the open named layout when it lies in the active
        project's layouts/ folder, else None (no layout open, or one opened from
        elsewhere via File ▸ Open)."""
        p = self._project_mgr.active
        path = self._active_layout_path
        if p is None or not path:
            return None
        if self._norm_dir(os.path.dirname(path)) != self._norm_dir(p.layouts_dir):
            return None
        return os.path.splitext(os.path.basename(path))[0]

    def _open_layout_file(self, pid: str) -> str:
        """The open layout of project ``pid`` as "layouts/Main.json"; "" when it is not the
        active one or has none open."""
        p, stem = self._project_mgr.active, self._active_layout_stem()
        return f"layouts/{stem}.json" if stem and p is not None and p.id == pid else ""

    def _linked_layout(self, project, data):
        """The layout file a working session `data` of `project` is bound to: its
        "active_layout" layout when that file still exists in the project's layouts/
        folder, else None. A missing key (an older working.json), unreadable data (None)
        or a stem that resolves outside layouts/ is none, so autosave writes only
        working.json."""
        stem = data.get("active_layout") if isinstance(data, dict) else None
        if project is not None and isinstance(stem, str) and stem:
            cand = os.path.join(project.layouts_dir, stem + ".json")
            if (self._norm_dir(os.path.dirname(cand)) == self._norm_dir(project.layouts_dir)
                    and os.path.isfile(cand)):
                return cand
        return None

    def _shared_base_note(self, stem, layout):
        """The working session's ``shared_layout_base`` note for the open named layout
        ``stem``, beside the dashboard's ``layout``: what the dashboard and the file
        held when they last met (``_seen``, ``_layout_on_disk``), and whether this
        bench wrote it (``_layout_wrote``). So a save after the next start knows what
        was changed here (core.layoutsave.note). None when no layout is open, or that
        is unknown."""
        path, seen = self._active_layout_path, self._seen
        if not stem or seen is None or not layoutsave.same_file(seen.path, path):
            return None
        return layoutsave.note(stem, seen, self._canonical_layout(layout),
                               self._held(path) or seen.key,
                               wrote=self._layout_wrote, merges=self._merges_versions(),
                               missing=self._layout_put_back)

    def _merges_versions(self) -> bool:
        """Whether a colleague's version of a layout is merged into the active project's
        file. A hub's record replaces it as long as the project has no repository here."""
        p = self._project_mgr.active
        return p is None or not getattr(p, "is_hub", False) or self._hub_records.merges(p.id)

    # -- the working layout is bound to a shared layout (bug #20, 1.4.2) ----------
    def _loaded_from(self, path) -> bool:
        """Whether the dashboard's layout was last loaded from, or written to, the
        file ``path`` (``_layout_on_disk``; a failed import clears it)."""
        disk = self._layout_on_disk
        return disk is not None and layoutsave.same_file(disk[0], path)

    def _held(self, path) -> "str | None":
        """What the layout file ``path`` held when this dashboard last loaded it or wrote
        it, canonical; None when it is not that file's."""
        disk = self._layout_on_disk
        return disk[1] if disk is not None and layoutsave.same_file(disk[0], path) else None

    def _layout_moved(self, new: str) -> None:
        """The file of the open layout is ``new`` from now on (it was renamed, or the
        project has moved): what is known of it goes with it."""
        old, self._active_layout_path = self._active_layout_path, new
        if self._loaded_from(old):
            self._layout_on_disk = (new, self._held(old))
        if self._seen is not None and layoutsave.same_file(self._seen.path, old):
            self._seen = replace(self._seen, path=new)
        if self._publish_pending == old:
            self._publish_pending = new

    def _open_first_layout(self, p, session=None, *, geometry: bool = False,
                           devices: bool = True) -> list:
        """Open the first named layout of project ``p`` (the active one) that
        imports and make it the live, autosaving one, or, when it has none, make a
        "Default" layout from a fresh dashboard (a hub project's goes up with the
        next autosave).

        ``session``: None when ``p`` has no working session here — its layout model
        only is imported (this machine's devices and window stay). Else this
        machine's working session (a dict as ``_write_session`` writes it), when
        the layout it was bound to is gone (_reopen_after_delete, the delete
        verb): the layout is shown inside it (its devices — requested once, when
        ``devices`` — and panel arrangement).

        A hub project's dashboard is never bound to a file it did not load: a
        layout that cannot be read or does not import (a newer format, a hand edit;
        a failed import keeps the file aside) gives way to the next one. When none
        can be shown, or the new "Default" cannot be written (a full disk, a locked
        folder), the dashboard is left unbound — ``session`` stays on screen — and
        the autosave writes only this machine's working session (the next open
        binds it, _bind_shared_layout). A local project's first layout goes live as
        before 1.4.2. Never raises: the problems are reported and returned."""
        names = p.layouts()
        wpath = p.working_path
        hub = getattr(p, "is_hub", False)
        log = logging.getLogger("ferrodac")
        self._active_layout_path = None
        problems = []
        for name in names:                         # a named layout but no working session
            path = p.layout_path(name)
            data = self._read_session_data(path)
            if data is None and hub:
                problems.append(f"layout “{name}” could not be read")
                continue
            layout = data.get("layout", {}) if data is not None else {}
            if session is None:
                # contained and reported exactly like open_session: never raises (a failed
                # import quarantines the file first)
                got = self._import_layout_contained(
                    layout, path, order=panelorder.entries_of(data),
                    memory=self._order_memory(name),
                    seen=self._order_seen_at_open(name, data),
                    marks=layoutsave.marks_of(data))
                got += self._arrange_fresh(path, layout, data)
                self._restore_view(name)
                self._report_restore_problems(path, got)
            else:
                got = self._open_session_data(self._with_layout(session, data), wpath,
                                              geometry=geometry, layout_from=path,
                                              devices=devices)
                devices = False                    # requested once
            problems += got
            # the open layout is live (autosaves to it) — a local project's first one
            # also when it did not import (its file was kept aside; nothing is shared)
            if self._loaded_from(path) or not hub:
                self._active_layout_path = path
                self._remember(path)
                return problems
        if names:                                  # none of them can be shown here
            if session is not None:                # this bench's dashboard stays
                problems += self._open_session_data(session, wpath, geometry=geometry,
                                                    devices=devices)
            else:                                  # never another project's dashboard
                problems += self._import_layout_contained({}, wpath)
            log.warning("project %s: none of its layouts could be shown; the dashboard "
                        "is not bound to a shared layout", p.id)
            return problems
        if session is None:
            self.dashboard.import_layout({})       # brand-new project → a default layout
        else:
            problems = self._open_session_data({**session, "layout": {}}, wpath,
                                               geometry=geometry, devices=devices)
        if not self.dashboard.panels():
            self.dashboard.add_first_chart()
        if session is None:
            problems += self._arrange_fresh(None)
        path = p.layout_path("Default")
        if p.layouts():                            # a colleague's has just come
            return problems + self._open_first_layout(p, session, geometry=False,
                                                      devices=False)
        try:
            self._write_session(path)              # persist it as the project's first layout
        except Exception as exc:                   # noqa: BLE001 — reported; left unbound
            report(log, "first layout", key=path)
            self._layout_on_disk = None
            problems.append(f"its first layout “Default” could not be saved ({exc}) — "
                            "the dashboard is kept on this computer only for now")
            return problems
        self._active_layout_path = path            # the open layout is live (autosaves to it)
        self._layout_baseline = None               # not shared yet: the next autosave does
        self._remember(path)
        return problems

    def _restore_working_session(self, p, *, geometry: bool, devices: bool = True) -> list:
        """Restore project ``p``'s working session (``working.json``: this machine's
        devices, window, panel arrangement and layout) and re-bind the named layout
        that was open when it was saved (_linked_layout). Returns the restore
        problems; never raises.

        A HUB project's dashboard is always bound to one of its shared named
        layouts, so what it shows — its chart names — reaches colleagues and
        theirs reach it (bug #20; _reopen_bound):

        - The bound layout's file may hold a newer version than this session: a
          colleague's, which a hub record or a git pull brought since this machine
          last had it. ``core.layoutbase.reopen_choice`` decides from the
          session's ``shared_layout_base`` note which one is shown; the shared one
          is shown inside this machine's session (its devices, window and panel
          arrangement stay), after an edit of this session that it did not get has been
          merged into it, and a session holding content nobody else may have is
          first kept beside the project's cache folder (_keep_working_aside) — if
          that copy cannot be made, or the shared layout does not import, the
          session stays on screen and nothing is written over the shared file.
        - The bound layout is gone (deleted here or by a colleague, or renamed):
          it is not brought back (_reopen_after_delete).
        - A session with no layout bound (1.4.1 left a shared local project's
          unbound) is bound to the named layout that holds the same content, else
          saved as a new one named after this bench and published
          (_bind_shared_layout).
        - A session that cannot be read (a lock, a truncated file) never leaves the
          previous project's dashboard on screen: the project's shared layout is
          opened (_open_unreadable_session).

        Anything unexpected on that path shows the session, as before 1.4.2. A
        project that is not a hub's but has a git remote opens in the same way when a
        layout was open. In a project without colleagues the session wins, and only the
        layout that was open is re-bound. ``devices=False`` (the catch-up of
        _finish_open_on_delivery): this machine's devices are not requested again
        — their saved options and rates are the live ones."""
        wpath = p.working_path
        data = self._read_session_data(wpath)
        self._working_hold = None                  # (read again: _open_unreadable_session)
        self._arr_session = data                   # this bench's arrangement (§8.5.4)
        try:
            return self._restore_working_session_inner(p, data, geometry=geometry,
                                                       devices=devices)
        finally:
            self._arr_session = self._arr_session_mine = None

    def _restore_working_session_inner(self, p, data, *, geometry: bool,
                                       devices: bool) -> list:
        wpath, path = p.working_path, self._linked_layout(p, data)
        hub = getattr(p, "is_hub", False)
        if hub or path is not None and arr.has_colleagues(p):
            try:
                if data is None:
                    return self._open_unreadable_session(p, geometry=geometry)
                if path is not None:
                    return self._reopen_bound(p, data, path, geometry=geometry,
                                              devices=devices)
                return self._reopen_unbound(p, data, geometry=geometry, devices=devices)
            except Exception:                      # noqa: BLE001 — reported; the session
                report(logging.getLogger("ferrodac"), "shared project reopen",  # is shown
                       key=p.id)
                self._layout_notice = ""
        problems = self.open_session(wpath, geometry=geometry, devices=devices)
        self._active_layout_path = path
        if path is not None and isinstance(data, dict):
            stem, doc = os.path.splitext(os.path.basename(path))[0], self._read_session_data(path)
            self._session_shown(data, path, doc, layoutsave.seen_of(data, stem, path, doc))
        return problems

    def _open_unreadable_session(self, p, *, geometry: bool) -> list:
        """Hub project ``p``'s working session cannot be read (a sharing violation
        from an antivirus, backup or sync tool on Windows; a truncated file).
        Restoring it changes nothing, so the PREVIOUS project's dashboard would
        stay on screen, the autosave would write it into this project's working
        session, and the next open would bind it and publish it into this project.
        The project's shared layout is opened instead (_open_first_layout: this
        machine's devices and window stay), after the unreadable file is kept
        aside; when even that copy cannot be made it is left untouched for this
        open — the autosave does not write over it (``_working_hold``) — and the
        next open reads it again."""
        wpath = p.working_path
        log = logging.getLogger("ferrodac")
        kept = self._keep_working_aside(p) if os.path.exists(wpath) else ""
        if not kept and os.path.exists(wpath):
            self._working_hold = wpath
        log.warning("project %s: its working session %s could not be read; its shared "
                    "layout is shown (%s)", p.id, wpath,
                    f"the session is kept in {kept}" if kept else "the session is left "
                    "untouched until the project is opened again")
        problems = self._open_first_layout(p, geometry=geometry)
        name = self._active_layout_stem()
        self._layout_notice = (
            "This bench's saved dashboard of the project could not be read — "
            + (f"showing its shared layout “{name}”." if name else
               "none of its layouts could be shown.")
            + (self._kept_aside_text(kept) if kept else
               " The saved file is left untouched until the project is opened again."))
        return problems

    def _reopen_unbound(self, p, data: dict, *, geometry: bool,
                        devices: bool = True) -> list:
        """_restore_working_session for hub project ``p`` and its working session
        ``data``, which has no layout file: that is gone, or there never was one (1.4.1)
        and the dashboard is bound to one now."""
        stem = data.get("active_layout")
        if isinstance(stem, str) and stem:
            return self._reopen_after_delete(p, data, stem, geometry=geometry,
                                             devices=devices)
        problems = self._open_session_data(data, p.working_path, geometry=geometry,
                                           devices=devices)
        self._active_layout_path = None
        if self._loaded_from(p.working_path):
            self._bind_shared_layout(p, data)
        return problems

    def _reopen_bound(self, p, data: dict, path: str, *, geometry: bool,
                      devices: bool = True) -> list:
        """_restore_working_session for the project with colleagues ``p`` and its
        working session ``data``, whose layout is the file ``path``. Returns the restore
        problems (the status bar notice it leaves in ``_layout_notice``).

        ``core.layoutbase.reopen_choice`` says which of the two is shown. An edit that
        never got into the file goes there: with the next autosave when nobody else has
        changed the file since, else before the file is shown (_show_shared_layout).
        Without such an edit nothing is written."""
        stem = os.path.splitext(os.path.basename(path))[0]
        doc = self._read_session_data(path)
        choice = reopen_choice(data.get("layout"), doc.get("layout") if doc is not None
                               else None, read_base(data, stem))
        seen = layoutsave.seen_of(data, stem, path, doc)
        if choice.show == "shared":
            if seen is not None and choice.why in ("changed elsewhere", "both changed"):
                choice = replace(choice, keep_aside=layoutsave.may_be_missing(data, stem, doc))
            return self._show_shared_layout(p, data, path, doc, choice, seen,
                                            geometry=geometry, devices=devices)
        problems = self._open_session_data(data, p.working_path, geometry=geometry,
                                           devices=devices)
        self._session_shown(data, path, doc, seen, writable=choice.why != "shared unreadable")
        logging.getLogger("ferrodac").debug(
            "project %s: layout %s reopened from this machine's session (%s)", p.id, stem,
            choice.why)
        return problems

    def _session_shown(self, data: dict, path: str, doc, seen, *, writable: bool = True) -> None:
        """This machine's session ``data`` is on screen, and its layout is the file
        ``path``, which holds ``doc``. ``seen``: what the dashboard held when it last met
        that file (core.layoutsave.seen_of; None: unknown). An edit made since then goes
        into the file with the next autosave. ``writable`` False: the file could not be
        read, and is left alone."""
        self._active_layout_path = path
        shown, self._seen = self._seen, seen
        if shown is None or seen is None:          # (the session did not import)
            return
        unsaved = safe_canonical(data.get("layout")) != seen.key
        if not unsaved:                            # as this version exports it
            self._seen = replace(shown, path=path, marks=seen.marks)
        if not writable:
            return
        stem = os.path.splitext(os.path.basename(path))[0]
        there = safe_canonical((doc or {}).get("layout"))
        # (what the file holds, unless that is more than the dashboard ever showed)
        self._layout_on_disk = (path, there if there == seen.key or layout_signature(there)
                                in last_held(data, stem) else seen.key)
        self._layout_wrote = layoutsave.may_be_missing(data, stem, doc)
        if unsaved:
            self._layout_baseline = seen.key
            self._publish_soon()

    def _show_shared_layout(self, p, data: dict, path: str, doc, choice, seen=None, *,
                            geometry: bool, devices: bool = True) -> list:
        """Show the bound shared layout ``path``, which holds ``doc``, inside this
        machine's working session ``data``, as ``choice`` (core.layoutbase.Reopen)
        says. An edit in the session that never got into the file is merged into it first
        (``seen``: its base). When that cannot be written, the session stays on screen and
        the next autosave tries again. A session nobody else may have is kept aside
        FIRST; when that copy cannot be made, or the shared layout does not import, the
        session stays on screen, bound to the file but never written to it or published
        from here (_autosave_named_layout: the dashboard did not load it) — a change made
        to it stays in this machine's working session, kept aside at the next reopen."""
        wpath = p.working_path
        stem = os.path.splitext(os.path.basename(path))[0]
        log = logging.getLogger("ferrodac")
        kept = self._keep_working_aside(p) if choice.keep_aside else None
        if kept == "":
            problems = self._open_session_data(data, wpath, geometry=geometry,
                                               devices=devices)
            self._active_layout_path = path
            log.warning("project %s: layout %s differs from this machine's session "
                        "(%s), which could not be kept aside: the session is shown",
                        p.id, stem, choice.why)
            self._layout_notice = (
                f"Layout “{stem}” was changed on another bench, but this bench's "
                "dashboard could not be saved aside, so it stays on screen and is not "
                "shared — see the log.")
            return problems
        late = ""
        if choice.why == "both changed" and seen is not None:
            try:
                data, doc, late = self._save_late_edit(p, data, path, seen)
            except Exception:                      # noqa: BLE001 — reported + shown
                report(log, "layout autosave", path=path)
                problems = self._open_session_data(data, wpath, geometry=geometry,
                                                   devices=devices)
                self._session_shown(data, path, doc, seen)
                self._layout_notice = "Layout NOT autosaved — see the log"
                return problems
        problems = self._open_session_data(self._with_layout(data, doc), wpath,
                                           geometry=geometry, layout_from=path,
                                           devices=devices)
        if not self._loaded_from(path):            # the shared layout did not import
            problems += self._open_session_data(data, wpath, geometry=geometry,
                                                devices=False)
            self._active_layout_path = path
            self._layout_notice = (f"Layout “{stem}” could not be shown — this bench's "
                                   "dashboard stays on screen (see the log).")
            return problems
        self._active_layout_path = path
        if late:
            self._layout_wrote = True
            self._publish_pending = path
            self._publish_soon()
        elif not kept and self._layout_content_key() == safe_canonical(data.get("layout")):
            return problems                        # the same once imported: no news
        msg = (late or f"Layout “{stem}” was changed on another bench — showing that version."
               ) + self._kept_aside_text(kept)
        log.log(logging.WARNING if kept else logging.INFO,
                "project %s: layout %s: the shared version is shown (%s)%s", p.id, stem,
                choice.why, f"; the previous working session is kept in {kept}"
                if kept else "")
        self._layout_notice = msg
        return problems

    def _save_late_edit(self, p, data: dict, path: str, seen) -> tuple:
        """An edit in the working session ``data`` never got into its layout file ``path``
        (another program held it open, the disk was full, the app was killed), and the
        file has changed since: it goes in now. The session on disk gets the layout as it
        is after that at once: a second start after a crash must not put the edit in
        again, over what a colleague may have decided meanwhile. Returns the session, what
        the file holds, and what to tell the user. Raises what the write raises."""
        stem = os.path.splitext(os.path.basename(path))[0]
        saved, doc = self._put_into_layout(path, seen, data["layout"], None)
        if doc is None:                            # (gone in this very moment)
            raise FileNotFoundError(path)
        data = {**data, "layout": doc["layout"]}
        shown = layoutsave.Seen.of(path, doc["layout"], saved.marks)
        data[BASE_KEY] = layoutsave.note(stem, shown, shown.key, shown.key, wrote=True,
                                         merges=self._merges_versions())
        try:
            self._put_working(p.working_path, data)
        except OSError:                            # the next autosave writes it
            report(logging.getLogger("ferrodac"), "layout autosave", path=p.working_path)
        said = self._questions_raised(path, saved)
        return data, doc, (
            f"A change made here is saved only now. {said}" if said else
            f"Layout “{stem}”: a change made here was not in the shared layout yet. It is now, "
            "together with what others have changed.")

    def _reopen_after_delete(self, p, data: dict, stem: str, *, geometry: bool,
                             devices: bool = True) -> list:
        """Hub project ``p``'s working session ``data`` was bound to the layout
        ``stem``, which is gone — deleted here or by a colleague (a record or a git
        pull), or renamed. It is never brought back under another name: the session
        is shown bound to the layout holding its content (a colleague's rename),
        else it is kept aside and the project's first layout is shown inside it (a
        new "Default" when none is left). When the copy cannot be made the session
        stays on screen and its working session keeps naming ``stem``, so nothing
        is published and the next open tries again."""
        wpath = p.working_path
        log = logging.getLogger("ferrodac")
        # the same dashboard: the session's content, or what the gone file held when this
        # bench last read or wrote it (the session may have an edit it did not get)
        match = self._layout_with_content(p, {safe_canonical(data.get("layout"))} - {None},
                                          last_held(data, stem))
        if match is not None:
            # a colleague's rename: this bench's arrangement record moves with it
            # (when the new name has none), else the session's becomes its `local`
            name = os.path.splitext(os.path.basename(match[0]))[0]
            self._move_arrangement(stem, name)
            self._arr_session_mine = name
            data = {**data, "active_layout": name}
            if isinstance(data.get(BASE_KEY), dict):
                data[BASE_KEY] = {**data[BASE_KEY], "layout": name}
            problems = self._reopen_bound(p, data, match[0], geometry=geometry,
                                          devices=devices)
            devices = False                        # requested once
            if self._loaded_from(match[0]):
                log.info("project %s: layout %s is gone; the dashboard is bound to %s "
                         "(the same content)", p.id, stem, name)
                self._layout_notice = (f"Layout “{stem}” is no longer in this project — "
                                       f"showing “{name}”, which holds the same dashboard, "
                                       "with this bench's arrangement.")
                return problems
        kept = self._keep_working_aside(p)
        if not kept:
            problems = self._open_session_data(data, wpath, geometry=geometry,
                                               devices=devices,
                                               bound=p.layout_path(stem))
            self._active_layout_path = p.layout_path(stem)   # (missing: never written,
            self._layout_notice = (                           # _autosave_named_layout)
                f"Layout “{stem}” is no longer in this project, but this bench's "
                "dashboard could not be saved aside, so it stays on screen and is not "
                "shared — see the log.")
            return problems
        problems = self._open_first_layout(p, session=data, geometry=geometry,
                                           devices=devices)
        self._sweep_arrangements(p)                # the old record: missing_since
        name = self._active_layout_stem()
        log.warning("project %s: layout %s is gone; showing %s, the previous working "
                    "session is kept in %s", p.id, stem, name or "it (unbound)", kept)
        self._layout_notice = (f"Layout “{stem}” is no longer in this project (deleted "
                               "or renamed) — "
                               + (f"showing “{name}”." if name else
                                  self._unbound_text())
                               + self._kept_aside_text(kept))
        return problems

    @staticmethod
    def _unbound_text() -> str:
        """The notice's sentence when no layout of a hub project could be shown in
        place of one that is gone (_open_first_layout left the dashboard unbound)."""
        return ("no other layout of it could be shown, so this bench's dashboard "
                "stays on screen, saved on this computer only (see the log).")

    def _layout_with_content(self, p, keys: set, sigs=()):
        """``(path, what it holds)`` of the first named layout of ``p`` whose content
        (``safe_canonical``) is one of ``keys``, or whose content's signature
        (core.layoutbase.signature) is one of ``sigs``, or None. A file that cannot
        be read is skipped."""
        for name in p.layouts():
            path = p.layout_path(name)
            disk = self._read_session_data(path)
            canon = safe_canonical(disk.get("layout")) if disk is not None else None
            if canon is not None and (canon in keys or layout_signature(canon) in sigs):
                return path, disk
        return None

    @staticmethod
    def _with_layout(session: dict, doc: "dict | None") -> dict:
        """This machine's working session ``session`` around the layout of the layout file
        ``doc``, with the questions in it."""
        doc = doc or {}
        return {**session, "layout": doc.get("layout") or {},
                CONFLICTS: doc.get(CONFLICTS)}

    def _publish_soon(self) -> None:
        """Have the autosave run soon (it publishes a hub project's changed layout);
        during the startup restore, once the autosave is on."""
        if getattr(self, "_autosave_on", False):
            self._autosave_timer.start()
        else:
            self._publish_after_restore = True

    def _keep_working_aside(self, p, session: "dict | None" = None) -> str:
        """Copy project ``p``'s working session, byte for byte, NEXT TO its folder
        (``<id>.working-<UTC time>.json`` in the hub_cache folder, for a project that is
        not a hub's in ``kept`` beside that: per machine, never in the project's files or
        history; File ▸ Open Layout opens it) before another layout replaces it on
        screen. ``session``: the one on screen instead. A copy already kept that
        holds the same layout (or the same bytes) is reused: a reopen that keeps
        finding a shared layout it cannot show must not pile them up (the devices
        and window state are this machine's and stay in the session). Returns the
        path, or "" when it could not be written (logged)."""
        folder = os.path.dirname(p.path) if getattr(p, "is_hub", False) \
            else os.path.join(self._app_dir(), "kept")
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        dest, n = os.path.join(folder, f"{p.id}.working-{stamp}.json"), 1
        try:
            os.makedirs(folder, exist_ok=True)
            if session is None:
                with open(p.working_path, "rb") as fh:
                    raw = fh.read()
                data = self._read_session_data(p.working_path)
            else:
                raw, data = json.dumps(session, indent=2).encode(), session
            mine = safe_canonical(data.get("layout")) if data is not None else None
            prefix = f"{p.id}.working-"
            for name in sorted(os.listdir(folder), reverse=True):
                if not (name.startswith(prefix) and name.endswith(".json")):
                    continue
                old = os.path.join(folder, name)
                held = self._read_session_data(old) if mine is not None else None
                if (self._file_bytes(old) == raw or (held is not None and mine
                                                     == safe_canonical(held.get("layout")))):
                    return old
            while os.path.exists(dest):
                n += 1
                dest = os.path.join(folder, f"{p.id}.working-{stamp}-{n}.json")
            with open(dest, "xb") as fh:
                fh.write(raw)
            return dest
        except OSError:
            report(logging.getLogger("ferrodac"), "working layout copy", key=dest)
            return ""

    @staticmethod
    def _kept_aside_text(kept) -> str:
        """The notice's sentence about a kept copy — its folder and file name, short
        enough for the status bar (the log has the full path) — or ""."""
        if not kept:
            return ""
        return (f" This bench's copy: {os.path.basename(os.path.dirname(kept))}/"
                f"{os.path.basename(kept)} (File ▸ Open Layout…).")

    def _bind_shared_layout(self, p, data=None, *, publish: bool = True,
                            new_name: "str | None" = None):
        """Bind the dashboard of project ``p`` (the active one), which has no named
        layout of ``p`` open, to one, so the autosave keeps what it shows in the
        shared files: the named layout whose content is the dashboard's (or the
        working session ``data``'s), else a NEW one written from the dashboard —
        ``new_name``, by default "Working layout <this bench>" (a name no other
        bench makes, so two benches binding offline never collide; never over an
        existing file: nobody's layout is overwritten) — published at once when
        ``publish`` (a hub project). Returns ``(stem, created)``, or None when the
        dashboard's layout cannot be read or the new file cannot be written."""
        key = self._layout_content_key()
        if key is None:
            return None
        mine = {key, safe_canonical(data.get("layout"))
                if isinstance(data, dict) else None} - {None}
        log = logging.getLogger("ferrodac")
        match = self._layout_with_content(p, mine)
        if match is not None:
            self._active_layout_path = match[0]
            self._layout_on_disk = match[0], safe_canonical(match[1].get("layout"))
            self._layout_wrote = True                  # (its content: this dashboard's)
            self._now_shows(match[0], layoutsave.marks_of(match[1]))
            stem = os.path.splitext(os.path.basename(match[0]))[0]
            log.info("project %s: the dashboard is bound to its layout %s (the same "
                     "content)", p.id, stem)
            self._arrangement_after_bind(match[0])     # this bench's arrangement of it
            return stem, False
        name = unique_layout_name(p, new_name or f"Working layout {bench_label()}")
        path = p.layout_path(name)
        try:
            self._write_session(path)              # notes it as written (_layout_on_disk)
        except Exception:                          # noqa: BLE001 — reported; stays unbound
            report(log, "shared layout binding", key=path)
            return None
        self._active_layout_path = path
        self._layout_baseline = key
        stem = os.path.splitext(os.path.basename(path))[0]
        log.info("project %s: the dashboard, bound to no layout, is saved as the new "
                 "layout %s", p.id, stem)
        self._layout_notice = (f"The dashboard is now the shared layout “{stem}” — "
                               "colleagues open it under Layouts to see its chart names."
                               if arr.has_colleagues(p) else
                               f"The dashboard is now the layout “{stem}” of this project.")
        if publish:
            self._republish_active_if_hub()
        return stem, True

    def _take_layout_notice(self) -> str:
        """The notice the last (re)open left about the layout it shows, about the
        devices of it left off (DESIGN §6.1), about the shared arrangement it shows
        (DESIGN §8.5.5), and about a Y range kept from last time (_restore_view),
        once."""
        notice, self._layout_notice = getattr(self, "_layout_notice", ""), ""
        off, self._left_off_notice = getattr(self, "_left_off_notice", ""), ""
        if off:                                    # (else an earlier line stays due: this
            self._left_off_line.due(off, LEFT_OFF_MS)   # open did not ask for the devices)
        line, self._arr_notice = getattr(self, "_arr_notice", ""), ""
        view, self._view_notice = getattr(self, "_view_notice", ""), ""
        return " ".join(t for t in (notice, off, line, view) if t)

    def _show_open_notice(self, notice: str, problems: list) -> None:
        """Show the notice an open left (_take_layout_notice), after its restore
        problems when there are any: neither may hide the other."""
        if notice and problems:
            self.statusBar().showMessage(
                f"{self._restore_problems_text(problems)} {notice}", 20000)
        elif notice:
            self.statusBar().showMessage(notice, 15000)

    def _await_hub_delivery(self, p) -> None:
        """Project ``p`` was just opened. When it is a hub project the hub has not
        delivered in this session yet — a restart restores before the hub link is
        up; a switch made offline — what the open showed is noted, so the
        project's first record can finish the open (_finish_open_on_delivery)."""
        mgr = self._project_mgr
        path = self._active_layout_path
        if (p is not None and getattr(p, "is_hub", False) and not mgr.is_on_hub(p.id)
                and path and self._loaded_from(path)):
            self._open_before_delivery = (p.id, path, self._layout_content_key(),
                                          time.monotonic(), self._gestures, time.time())
        else:
            self._open_before_delivery = None

    def _finish_open_on_delivery(self, pid: str) -> None:
        """The hub delivered project ``pid`` (_on_hub_projects_changed). When it is
        the project opened before that (_await_hub_delivery), its record changed
        the bound layout file meanwhile — a colleague's chart name made while this
        app was closed — and this dashboard is unchanged since the open, the
        layout is opened again as a reopen would (_restore_working_session: the
        colleague's version is shown), inside this bench's session as it is now:
        its devices are not requested again (their options and rates are the live
        ones) and the window stays put. Once per open, and only for a record that
        comes within CATCH_UP_WINDOW_S of the open: a change made here first, or
        a record that comes later (the hub was down), is left to the next reopen
        (live re-apply while a project is open: 1.4.3). While a dialog or a menu
        is open, or a mouse button is down, it waits (_catch_up_open). An arrangement
        gesture since the open does not stop it, but no arrangement that arrived is
        adopted then (DESIGN §8.5.5)."""
        pending = getattr(self, "_open_before_delivery", None)
        if pending is None or not pid or pid != pending[0]:
            return
        if self._catch_up_waiting is pending:
            return                                 # already waiting for the user
        late = time.monotonic() - pending[3]
        if late > CATCH_UP_WINDOW_S:
            self._open_before_delivery = None
            logging.getLogger("ferrodac").info(
                "project %s: the hub delivered it %.0f s after the open; a newer layout "
                "in its record shows at the next reopen", pid, late)
            return
        self._catch_up_open(pending)

    def _catch_up_open(self, pending) -> None:
        """_finish_open_on_delivery for ``pending`` (its _open_before_delivery),
        once the user is not in the middle of something: the panels are rebuilt,
        so a panel's ⚙ dialog open now would apply its edit to a panel no longer
        shown. Re-checked every 250 ms; a newer open (a project switch) drops it,
        and an edit made meanwhile leaves the colleague's version to the next
        reopen."""
        self._catch_up_waiting = None
        if self._open_before_delivery is not pending:
            return
        if (QApplication.activeModalWidget() is not None
                or QApplication.activePopupWidget() is not None or not mouse_is_up()):
            self._catch_up_waiting = pending
            QTimer.singleShot(250, self, lambda: self._catch_up_open(pending))
            return
        self._open_before_delivery = None
        pid = pending[0]
        p = self._project_mgr.active
        path, disk = pending[1], self._layout_on_disk
        if (p is None or p.id != pid or not getattr(p, "is_hub", False)
                or self._active_layout_path != path or disk is None
                or not self._loaded_from(path)
                or self._layout_content_key() != pending[2]):
            return
        data = self._read_session_data(path)
        now = safe_canonical(data.get("layout")) if data is not None else None
        if (data is not None and now is None) or now == disk[1]:
            if now is not None and self._seen is not None and now == self._seen.key:
                # the value on screen counts, and the record has brought the question
                self._seen = replace(self._seen, marks=layoutsave.marks_of(data))
            return                                 # nothing new (or not readable)
        log = logging.getLogger("ferrodac")
        self._autosave_timer.stop()
        try:                                       # this bench's arrangement + its note
            self._write_session(p.working_path, working=True)
        except Exception:                          # noqa: BLE001 — reported; as opened
            report(log, "working session before the hub's layout", key=p.working_path)
            return
        log.info("project %s: the hub delivered a newer layout %s after the open; "
                 "opening the project again", p.id, os.path.basename(path))
        # a Share stamped after the open waits for the next open; after an arrangement
        # gesture since the open (a tab click, a drag) every arrangement that arrived
        # does: the gesture is this bench's own now (the working session written
        # above recorded it), and the colleague's content is shown inside it
        self._arr_not_after = -math.inf if self._gestures != pending[4] else pending[5]
        try:
            problems = self._restore_working_session(p, geometry=False, devices=False)
        finally:
            self._arr_not_after = None
        notice = self._take_layout_notice()
        self._wire_doc_panels()
        self._refresh_explorer()
        if problems:
            self.statusBar().showMessage(self._restore_problems_text(problems)
                                         + (f" {notice}" if notice else ""), 20000)
        elif notice:
            self.statusBar().showMessage(notice, 15000)

    _file_bytes = staticmethod(layoutsave.file_bytes)

    @staticmethod
    def _read_session_data(path: str):
        """The parsed session object at `path`, or None when it cannot be read or
        is not a JSON object. Never raises."""
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:                           # noqa: BLE001
            return None
        return data if isinstance(data, dict) else None

    def save_session(self, path: str) -> None:
        self._write_session(path)
        self._remember(path)
        self._refresh_explorer()                   # a new layout card may have landed
        self.statusBar().showMessage(f"Saved {os.path.basename(path)}", 4000)

    # -- working-session autosave (so tags/layout survive a restart or crash) -
    def _schedule_autosave(self):
        if getattr(self, "_autosave_on", False):
            self._autosave_timer.start()

    def _working_path(self) -> str:
        """The active project's autosaved working layout."""
        return self._project_mgr.active.working_path

    def _do_autosave(self) -> bool:
        """Write the working layout (and the open named layout, pushed live for a
        hub project). A failure is reported to the log (rate-limited) and shown in
        the status bar; the next autosave tries again. Returns False when an edit could
        not be written into the open named layout.

        On a HUB project the named layout is shared: the record is republished only
        when this bench changed the layout's content since it was loaded or last
        written (``_layout_baseline``). An autosave for anything else — a device's
        ports re-emitted, the app closing, the panels re-arranged — must not
        bump-publish this bench's (possibly stale) dashboard over a colleague's newer
        version. Since 1.4.3 it does not write the shared file either (bug b,
        _autosave_named_layout): this bench's arrangement lives in its working
        session and its arrangement store. The working layout (this bench's own
        session) is always written, AFTER the named one, so the note it keeps of what the
        named file holds (``shared_layout_base``) is never ahead of that file; a named
        layout that cannot be written does not stop it. A device registry whose last save failed is
        written first: the uuids of the session's devices are in it."""
        self.manager.registry.save_pending()
        failed, saved, path = False, True, None      # path: the layout being written
        if self._active_layout_path:                 # a named layout open → it tracks
            path = self._active_layout_path          # live edits too (layouts autosave)
            try:
                wrote = self._autosave_named_layout(path)
                path = self._active_layout_path      # (it may have another name by now)
                self._save_again = False
                if wrote or self._publish_pending == path:
                    # …and if it's a HUB project, push the layout live (the named layout
                    # IS in the shared record; the working layout stays local). Inherits
                    # the autosave debounce, so this is ~one push per edit-burst. Before
                    # working.json: the baseline has moved on with the named file, so a
                    # working.json that cannot be written (a lock) must not hold it back
                    # — nor a publish that raised (bump_hub: project.json locked): the
                    # next autosave publishes it again (_publish_pending)
                    self._publish_pending = path
                    self._republish_active_if_hub()
                    self._publish_pending = None
            except layoutsave.StillChanging as exc:  # tried again soon, and only the
                failed, self._save_again = self._save_again, True   # second time in a row
                saved = False
                logging.getLogger("ferrodac").info("layout autosave: %s", exc)   # is said
                self._schedule_autosave()
            except Exception:                        # noqa: BLE001 — reported + shown
                failed, saved = True, False
                report(logging.getLogger("ferrodac"), "layout autosave", path=path)
        try:
            path = self._working_path()
            self._write_session(path, working=True)
        except Exception:                            # noqa: BLE001 — reported + shown
            failed = True
            report(logging.getLogger("ferrodac"), "layout autosave", path=path)
        if failed:
            self.statusBar().showMessage("Layout NOT autosaved — see the log", 10000)
        return saved

    def _autosave_named_layout(self, path: str) -> bool:
        """The named-layout part of ``_do_autosave``: write the open named layout
        ``path`` when this bench may (DESIGN §8.5.4, §8.5.7). True when the record
        should be republished: the layout changed, or was never shared (a project's
        first layout is written before this autosave, so its bytes match) — a new
        version for the same layout is churn, and offline it reads as an edit the
        hub never got (bump_hub). Raises what the write raises.

        In a project with colleagues (a hub project, or one with a git remote) a
        layout is written only when this bench changed its CONTENT since it was
        loaded or last written (``_layout_baseline``): an arrangement, a device's
        ports re-emitted, the app closing write nothing (bug b), and the write puts
        only that change into the file (_write_layout_content). Nothing is written into
        a layout the dashboard did not load (``_loaded_from``: it could not be shown, or
        this bench's session could not be kept aside before it would replace it, or the
        session's own layout did not import), nor published: the change stays in this
        machine's working session. A sync that is running, or a record that is going in,
        is no reason to wait: they look at each file again before they replace it.

        In a solo project the layout is written after a content change or a change
        of this bench's arrangement since the last write (Q-A6), with this bench's
        devices and window as 1.4.2 wrote them; identical bytes are not written."""
        p = self._project_mgr.active
        key = self._layout_content_key()
        colleagues = arr.has_colleagues(p)
        if key is not None and key == self._layout_baseline and (
                colleagues or not self._solo_arrangement_changed(path)):
            return False                           # nothing changed: no write (bug b)
        if colleagues and not self._loaded_from(path):
            return False                           # not this dashboard's to change
        if p is not None and not os.path.exists(path):
            path = self._renamed_elsewhere(p, path)
        before = self._file_bytes(path)
        unshared = self._layout_baseline is None     # never shared / unknown
        if colleagues:
            self._write_layout_content(path)
        else:
            self._write_session(path)
        self._layout_baseline = key
        return unshared or self._file_bytes(path) != before

    def _renamed_elsewhere(self, p, path: str) -> str:
        """The file ``path`` of the open layout is gone. When another layout of ``p``
        holds what it held last, somebody has renamed it: the dashboard goes on with that one,
        as an open would (_reopen_after_delete). Returns the file to save into."""
        since, filed = self._layout_filed
        if filed is not None and since is self._layout_on_disk:
            keys = {filed}                         # what it held last
        else:
            keys = {self._held(path), self._seen.key if self._seen is not None and
                    layoutsave.same_file(self._seen.path, path) else None} - {None}
        match = self._layout_with_content(p, keys)
        if match is None:
            return path
        old, new = (os.path.splitext(os.path.basename(f))[0] for f in (path, match[0]))
        self._move_arrangement(old, new)
        self._layout_moved(match[0])
        self._refresh_explorer()
        logging.getLogger("ferrodac").info(
            "project %s: layout %s is gone; the dashboard goes on with %s (the same content)",
            p.id, old, new)
        self.statusBar().showMessage(
            f"Layout “{old}” is no longer in this project. “{new}” holds the same dashboard: "
            "what you change goes there now.", 15000)
        return match[0]

    def _solo_arrangement_changed(self, path: str) -> bool:
        """Whether this bench changed its arrangement of the solo layout ``path``
        since it last wrote or loaded the file: the arrangement on screen differs
        (DESIGN §8.5.6's diff) from the one the file held then (the record's
        ``written``; without a record, the file's key, else the one this bench keeps
        for it). An arrangement someone else wrote into the file since (a folder
        two benches share through a sync tool) is no reason to write (Q-A6). A key
        of a later format or an invalid one is never replaced."""
        if not self._arranger.ready:
            return False
        status, key = arr.file_key(self._read_session_data(path))
        if status in ("newer", "invalid"):
            return False
        stem = self._layout_stem_of(path)
        store = self._arrangement_store() if stem is not None else None
        ref = store.written(stem) if store is not None and stem is not None else None
        if ref is None:
            ref = key if status == "valid" else None
        if ref is None and store is not None:
            info = store.shared_info(stem)
            ref = info["tree"] if info is not None else None
        if ref is None:
            return False
        rows = self._arranger.panel_rows()
        return bool(arr.diff(arr.fit(ref, rows), self._arranger.tree()))

    def _layout_content_key(self) -> "str | None":
        """The live dashboard's layout as ``_canonical_layout``; None when it
        cannot be read (logged) — then the next autosave counts as a change."""
        try:
            layout = self.dashboard.export_layout()
        except Exception:                           # noqa: BLE001 — reported, never raises
            report(logging.getLogger("ferrodac"), "layout content key")
            return None
        return self._canonical_layout(layout)

    # the layout's shared content (core.projects.canonical_layout): also what a hub
    # record's arrival compares before it deletes a named layout file. Never raises
    # (core.layoutbase.safe_canonical): a layout file it cannot read ("panels": 5,
    # a hand edit) is None — not this dashboard's, so the autosave leaves it alone
    _canonical_layout = staticmethod(safe_canonical)

    def _init_session_persistence(self):
        if os.path.exists(self._working_path()):
            # Freeze painting from now (before the entry point's show()) until the saved
            # layout is restored, so the window's FIRST paint is the assembled layout — not
            # the default dock arrangement flashing then re-docking into place (the
            # "windows spawn then assemble" flicker, worst on Windows). singleShot(0) runs
            # the restore on the first event-loop turn, right after show().
            self.setUpdatesEnabled(False)
            # the window as the timer's context: a window closed before the turn
            # comes (a test's first window, a close right at start) drops the call
            # instead of restoring into deleted widgets (and setting the session
            # aside as .restore-failed); every deferred call on self does the same
            QTimer.singleShot(0, self, self._restore_and_enable_autosave)
        else:
            p = self._project_mgr.active
            if getattr(p, "is_hub", False):     # a hub project is never left unbound:
                problems = self._open_first_layout(p)   # its first shared layout (or a
                self._await_hub_delivery(p)     # Default) …which its record may change
                notice = self._take_layout_notice()
                if problems:                    # (never raises: the window comes up)
                    self.statusBar().showMessage(
                        self._restore_problems_text(problems)
                        + (f" {notice}" if notice else ""), 20000)
                elif notice:
                    self.statusBar().showMessage(notice, 15000)
            self._autosave_on = True
            QTimer.singleShot(0, self, self._slim_bottom_dock)   # fresh start: after show()

    def _restore_and_enable_autosave(self):
        self._window_restored = False
        try:
            # a named layout open at quit keeps autosaving after the restart (a hub
            # project's shared layout: a colleague's newer version of it is shown)
            problems = self._restore_working_session(self._project_mgr.active,
                                                     geometry=True)
            # restored before the hub link is up: the project's record may bring a
            # colleague's newer layout (_finish_open_on_delivery)
            self._await_hub_delivery(self._project_mgr.active)
            self._show_open_notice(self._take_layout_notice(), problems)
            self._refresh_explorer()            # mark it (● … · autosaving)
            self._frame_restored_landing()
        except Exception as exc:                # a bad layout must never freeze the window
            logging.getLogger("ferrodac").warning("session restore failed: %s", exc)
        finally:
            self.setUpdatesEnabled(True)        # paint once, already assembled
        self._autosave_on = True
        if self._publish_after_restore:         # a change made here that the shared
            self._publish_after_restore = False   # layout never got goes out
            self._autosave_timer.start()
        self._recover_open_recordings()         # finalise any crash-interrupted REC
        if not self._window_restored:           # a fresh start only: a Player/Log strip
            self._slim_bottom_dock()            # the user dragged taller survives restarts

    def _frame_restored_landing(self) -> None:
        """The startup landing on a finished campaign (_land_on_campaign, in __init__)
        framed the panels __init__ built; this deferred restore replaced them, and the
        restored charts autoranged with padding, the line short of both edges. While
        the clock is still on that landing, frame the restored panels as well."""
        tc, land = self.time_context, getattr(self, "_landing", None)
        if tc is None or not land or tc.following or tc.nav != land.get("nav"):
            return
        self.dashboard.zoom_to(*tc.window)

    def _slim_bottom_dock(self):
        """The Player is a one-row transport bar, so the bottom dock it shares (tabbed)
        with the Log only needs room for a few log lines — not a third of the window.
        Restored/default layouts tend to size that tabbed area to the log view's tall
        native hint, leaving the raised Player tab mostly empty; pull it back to the
        Log's modest sizeHint. The user can still drag it taller (it re-persists).
        Never below the Log's own minimum, though: the dock can go lower (it scrolls
        then, SqueezeScroll), but a fresh start shows the Log as it always did, its
        header and four lines; the floor holds for this resize only."""
        if getattr(self, "player_dock", None) is None:
            return                              # no transport → the Log starts hidden
        try:
            h = self.log_panel.sizeHint().height()
            log = self.log_dock
            log.setMinimumHeight(unsqueezed_height(log))
            try:
                self.resizeDocks([log], [h], Qt.Vertical)
                self.layout().activate()        # laid out now, while the floor holds
            finally:
                log.setMinimumHeight(0)         # back to the squeezable minimum
        except Exception:
            pass                                # sizing is cosmetic; never break startup

    def open_session(self, path: str, *, geometry: bool = True,
                     devices: bool = True) -> list:
        """Restore a saved session (layout model, devices, dock arrangement). A bad
        layout entry never aborts it: _import_layout_contained imports the layout
        (each entry contained, reported in restore_problems()) and, if anything still
        escapes import_layout, logs it and first copies the file aside to
        ``<path>.restore-failed-<stamp>`` (an autosave would overwrite ``path`` with
        only what DID restore). The saved devices are requested regardless.
        Problems show in the status bar for 20 s and are logged one WARNING each
        (_report_restore_problems). Returns the problems, empty when the restore was
        clean. It does not raise: an unreadable file is reported in the status bar,
        nothing is changed, and the read error is the one problem returned."""
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):          # else data.get() below would raise
                raise ValueError("not a saved session (expected a JSON object)")
        except Exception as exc:
            self.statusBar().showMessage(f"Could not open layout: {exc}", 5000)
            return [f"could not open {os.path.basename(path)}: {exc}"]
        return self._open_session_data(data, path, geometry=geometry, devices=devices)

    def _open_session_data(self, data: dict, path: str, *, geometry: bool = True,
                           layout_from: "str | None" = None,
                           devices: bool = True, bound: "str | None" = None) -> list:
        """``open_session`` for the session ``data`` already read from ``path``.
        ``layout_from``: the file its layout was taken from when that is not
        ``path`` — a shared layout shown inside this machine's working session
        (_restore_working_session); the layout's problems and its quarantine copy
        name that file, and it is the one the dashboard loaded (_layout_on_disk).
        ``devices=False``: the saved devices are not requested (they were, by the
        same open, or they are the live ones: the catch-up of a hub delivery).
        ``bound``: the layout file the open binds when it is none of those (whose
        record decides the arrangement, _arrangement_for_open)."""
        src = layout_from or path
        log = logging.getLogger("ferrodac")
        order, memory, seen, view_key = self._order_for_open(data, path, layout_from,
                                                             bound)
        # docks a legacy state left floating (group boxes', workspace's, window's) are
        # docked again by each restoreState; one log line for the whole load
        with redock_batch(f"loading {os.path.basename(src)}"):
            # rebuild the model first (so docks exist), then restore Qt state
            problems = self._import_layout_contained(data.get("layout", {}), src,
                                                     once=layout_from is not None,
                                                     order=order, memory=memory,
                                                     seen=seen,
                                                     marks=layoutsave.marks_of(data))
            held = self.dashboard.take_pending_group_states()
            try:
                if devices:
                    self._left_off_line.over()      # an earlier open's line
                    self.manager.request_devices(data.get("devices", []))
            except Exception as exc:                # noqa: BLE001
                log.error("saved devices could not be requested", exc_info=True)
                problems.append(f"saved devices could not be requested: {exc}")
            # the panel ARRANGEMENT as fractions (§8.5.3): applied below, after the
            # window, at its final size; only a blob the decoder cannot read is
            # restored as saved (1.4.2's restore, also after the window)
            tree = self._arrangement_for_open(data, path, layout_from, bound)
            try:
                dock = data.get("dock", {})
                # the main-window chrome (geometry + outer dock layout) only on a full/
                # startup restore; a mid-session project switch keeps the window put
                # (geometry=False).
                if geometry and dock.get("geometry"):
                    self.restoreGeometry(QByteArray.fromBase64(dock["geometry"].encode()))
                if geometry and dock.get("window"):
                    self.restoreState(QByteArray.fromBase64(dock["window"].encode()))
                    self._window_restored = True
                if geometry and dock.get("geometry"):
                    self.fit_to_screen()    # saved on a bigger screen: onto this one,
                    #                         before the arrangement takes its size
                if tree is None and dock.get("workspace"):   # after the window: its size
                    self.workspace.restoreState(
                        QByteArray.fromBase64(dock["workspace"].encode()))
            except Exception as exc:                # noqa: BLE001
                log.error("window arrangement could not be restored", exc_info=True)
                problems.append(f"window arrangement could not be restored: {exc}")
            problems += self._arrange_open(tree, held)
            self._restore_view(view_key)
        self._remember(path)
        if problems:
            self._report_restore_problems(src, problems)
        else:
            self.statusBar().showMessage(f"Loaded {os.path.basename(src)}", 4000)
        return problems

    def _import_layout_contained(self, layout, path: str, *, once: bool = False,
                                 order=None, memory=None, seen=None, marks=()) -> list:
        """Import `layout` (read from the file `path`) into the dashboard; never
        raises. ``marks``: the open questions that file has, which whoever sees the
        layout can answer from now on (core.layoutsave). ``order``, ``memory`` and
        ``seen``: the channels' order of its panels (the file's ``panel_order``, this bench's last order of each panel,
        and the file's entries as this bench last read or wrote them;
        Dashboard.import_layout). Returns the restore problems: the
        dashboard's per-entry restore_problems(), or, when import_layout itself
        raised, one problem naming the copy of `path` that _quarantine_session kept
        before any autosave can overwrite it (``once``: or one kept before with the
        same bytes, _quarantine_once)."""
        self._layout_on_disk, self._seen = None, None
        self._layout_wrote = self._layout_put_back = False
        try:
            self.dashboard.import_layout(layout, order=order, memory=memory, seen=seen)
            problems = self.dashboard.restore_problems()
        except Exception as exc:                    # noqa: BLE001 — never lose the file
            logging.getLogger("ferrodac").error("layout import failed for %s", path,
                                                exc_info=True)
            self._layout_baseline = None
            keep = self._quarantine_once if once else self._quarantine_session
            return [f"layout import failed ({exc}); {keep(path)}"]
        self._layout_baseline = self._layout_content_key()   # what was loaded
        self._layout_on_disk = (path, self._canonical_layout(layout))   # …from where
        self._now_shows(path, marks)
        return problems

    def _now_shows(self, path: str, marks=()) -> None:
        """The dashboard shows what the layout file ``path`` holds, with the questions
        ``marks`` in it: the base of the next save (core.layoutsave)."""
        try:
            self._seen = layoutsave.Seen.of(path, self.dashboard.export_layout(), marks)
        except Exception:                           # noqa: BLE001 — reported; no base
            report(logging.getLogger("ferrodac"), "layout base", key=path)
            self._seen = None
            return
        self._deciding.layout_opened(self._held(path), self._seen)

    def _report_restore_problems(self, path: str, problems: list) -> None:
        """Log one WARNING per restore problem of `path` and show them in the status
        bar for 20 s. Nothing when `problems` is empty."""
        if not problems:
            return
        log = logging.getLogger("ferrodac")
        for problem in problems:
            log.warning("layout restore problem (%s): %s", os.path.basename(path), problem)
        self.statusBar().showMessage(self._restore_problems_text(problems), 20000)

    @staticmethod
    def _restore_problems_text(problems: list) -> str:
        """The status-bar text for restore problems (the first three; the rest are
        counted and left to the log)."""
        shown = "; ".join(problems[:3])
        if len(problems) > 3:
            shown += f" (+{len(problems) - 3} more in the log)"
        return f"⚠ Layout restored with problems: {shown}"

    @staticmethod
    def _quarantine_once(path: str) -> str:
        """``_quarantine_session`` for a shared layout shown inside the working
        session (_show_shared_layout): one that fails to import is tried again at
        every reopen, so a copy kept before with the same bytes is named instead of
        a new one (the copies would pile up in the project's layouts/ folder)."""
        raw = MainWindow._file_bytes(path)
        folder, base = os.path.split(os.path.abspath(path))
        try:
            same = sorted(name for name in os.listdir(folder)
                          if name.startswith(base + ".restore-failed-") and raw is not None
                          and MainWindow._file_bytes(os.path.join(folder, name)) == raw)
        except OSError:
            same = []
        if same:
            return f"the saved file was kept as {same[-1]}"
        return MainWindow._quarantine_session(path)

    @staticmethod
    def _quarantine_session(path: str) -> str:
        """Copy a session file whose restore failed to ``<path>.restore-failed-<stamp>``
        BEFORE any autosave can overwrite it (never replacing an earlier copy).
        Returns a short note naming the copy, for the problem report."""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest, n = f"{path}.restore-failed-{stamp}", 1
        while os.path.exists(dest):
            n += 1
            dest = f"{path}.restore-failed-{stamp}-{n}"
        try:
            shutil.copy2(path, dest)
        except OSError as exc:
            logging.getLogger("ferrodac").error("could not keep a copy of %s: %s",
                                                path, exc)
            return f"no copy of the saved file could be kept ({exc})"
        logging.getLogger("ferrodac").warning("kept the saved session as %s", dest)
        return f"the saved file was kept as {os.path.basename(dest)}"

    def _open_from_navigator(self, path: str) -> None:
        """As File ▸ Open Layout. But the row of the open layout can be opened as well, for
        what colleagues have changed in its file since; then the window and the devices stay
        in any project. (In a solo project the file's list of them can be older than what the
        user has switched off.) Nothing new in it: nothing is built anew, which a stray
        double-click in the middle of a measurement would do."""
        again = layoutsave.same_file(path, self._active_layout_path)
        if again and self._shows_all_of(path):
            self.statusBar().showMessage(
                f"Layout “{self._active_layout_stem()}” is open, and shows all that is in it.", 8000)
            return
        self._open_layout(path, again=again)

    def _shows_all_of(self, path: str) -> bool:
        """Whether the file ``path`` of the open layout holds nothing that the dashboard does
        not show: no change, question, arrangement or order of channels from a colleague."""
        doc, seen = self._read_session_data(path), self._seen
        store, stem = self._arrangement_store(), self._layout_stem_of(path)
        if doc is None or seen is None or store is None or stem is None:
            return False
        return (layoutsave.same_file(seen.path, path)
                and self._canonical_layout(doc.get("layout")) == seen.key
                and layoutsave.asked_in(doc) == seen.marks
                and self._arr_actions.status()["newer"] is None
                and not panelorder.changed_elsewhere(
                    doc, self.dashboard.export_panel_order(), store.order_seen(stem)))

    def _open_layout(self, path: str, *, again: bool = False) -> None:
        """Make `path` the active named layout: load it AND autosave edits back to
        it from now on (a layout behaves like a live document, not a snapshot). An
        edit or a gesture made within the autosave debounce is saved first, into
        the layout it was made in.

        In a project with colleagues a layout of its layouts/ folder keeps this
        bench's window and devices (DESIGN §8.5.5, Q-A3: the file's are whichever
        bench wrote it last) and shows this bench's arrangement of it, else its
        shared one; a solo project's layout restores the file's window and devices,
        as 1.4.2 did (a layout there can be a device set).

        ``again``: it is the open one, from the navigator (_open_from_navigator).

        In a HUB project a file from outside its layouts/ folder (another project's
        layout), and in any project a copy of this bench's dashboard that was kept aside
        (_keep_working_aside), is shown, with its own window, devices and arrangement,
        but never autosaved into: the dashboard is bound to one of the project's
        layouts — the one with the same content, else a new one named after this bench,
        published (_bind_shared_layout) — and its arrangement becomes this bench's of
        that layout."""
        p = self._project_mgr.active
        if self._arrangement_timer.isActive():     # a drag just made: saved with the
            self._save_arrangement()               # layout it was made in
        unsaved: "str | None" = ""
        if getattr(self, "_autosave_on", False) and p is not None and (
                self._autosave_timer.isActive() or self._layout_unsaved(p)):
            self._autosave_timer.stop()            # …and an edit, as a switch does
            if not self._do_autosave():
                name = self._active_layout_stem()
                unsaved = self._keep_unsaved(p, f"What you changed in layout “{name}” could "
                                             "not be saved")
            elif not self._loaded_from(self._active_layout_path) and self._layout_unsaved(p):
                unsaved = self._keep_unsaved(p, "The dashboard on screen was in no layout")
        if unsaved is None:
            return
        inside = (p is not None and self._norm_dir(os.path.dirname(path))
                  == self._norm_dir(p.layouts_dir))
        if p is not None and not inside and (getattr(p, "is_hub", False)
                                             or _KEPT_COPY.search(path)):
            self._active_layout_path = None
            problems = self.open_session(path)
            bound = self._bind_shared_layout(p) if self._loaded_from(path) else None
            notice = self._take_layout_notice()
            if bound is not None and not problems:
                notice = notice or (f"Opened {os.path.basename(path)} as the layout "
                                    f"“{bound[0]}” (the same content).")
            self._show_open_notice(" ".join(filter(None, (unsaved, notice))), problems)
            self._refresh_explorer()
            return
        self._active_layout_path = path
        left = 0
        if inside and (again or arr.has_colleagues(p)):   # this bench's window and devices
            problems = self.open_session(path, geometry=False, devices=False)
            if not again:
                left = self._devices_not_started(self._read_session_data(path))
        else:
            problems = self.open_session(path)
        notice = self._take_layout_notice()
        if left:                                   # (1.4.2 started them: say why not)
            notice = " ".join(t for t in (notice, (
                "Kept this computer's window and devices: in a shared project, opening "
                f"a layout does not start the devices it lists ({left} not running "
                "here). Start them with 🔌 Devices.")) if t)
        self._show_open_notice(" ".join(filter(None, (unsaved, notice))), problems)
        self._refresh_explorer()                   # mark the active layout

    def _layout_unsaved(self, p) -> bool:
        """Whether the dashboard of project ``p`` holds a layout that is in no file but
        this machine's working session: an edit that is not saved yet, or a dashboard
        that is not the open layout's (_show_shared_layout, _open_first_layout). Not one
        whose layout the user has just deleted, unless it was changed after that."""
        path, was = self._active_layout_path, self._layout_baseline
        if self._loaded_from(path):
            return self._layout_content_key() != was
        edited = was is not None and self._layout_content_key() != was
        return edited and path is not None or arr.has_colleagues(p) and (
            edited or self._layout_on_disk is not None)

    def _keep_unsaved(self, p, what: str) -> "str | None":
        """Another layout is about to be opened, and ``what`` is so of the one on screen:
        it is kept beside the project first. Returns what to tell the user, and None when
        that copy cannot be made: then the other layout is not opened."""
        kept = self._keep_working_aside(p, self._session_data())
        if kept:
            return f"{what}.{self._kept_aside_text(kept)}"
        self.statusBar().showMessage(f"The other layout is not opened. {what}, and no copy of "
                                     "it could be made — see the log.", 15000)
        return None

    def _devices_not_started(self, data) -> int:
        """How many of the devices the layout file ``data`` lists are not running
        on this bench (File ▸ Open in a project with colleagues does not request
        them, Q-A3). Never raises."""
        entries = data.get("devices") if isinstance(data, dict) else None
        n = 0
        try:
            reg = self.manager.registry
            for e in entries if isinstance(entries, list) else ():
                uuid = e.get("uuid") if isinstance(e, dict) else None
                if not isinstance(uuid, str) or not uuid:
                    continue
                local = (reg.resolve(uuid) if reg is not None else None) or uuid
                if self.manager.instance_for_uuid(local) is None:
                    n += 1
        except Exception:                          # noqa: BLE001 — reported; no line
            report(logging.getLogger("ferrodac"), "devices of an opened layout")
            return 0
        return n

    # -- project git history (DESIGN §8.2) -----------------------------------
    def _project_repo(self):
        from ..core.projectgit import ProjectRepo
        p = self._project_mgr.active
        return ProjectRepo(p.path) if p is not None else None

    def _git_identity(self):
        """(name, email) for project commits — the user's, if a name is set, else None
        (the repo's default identity is used). git wants an address as well: without one
        it is this bench's."""
        from ..core.projectgit import bench_id
        name = your_name()
        email = (app_settings().value("git/email", "", type=str) or "").strip()
        return (name, email or bench_id()) if name else None

    def _this_side(self) -> Side:
        """Who works here, on which bench, as the marks a merge leaves name them."""
        ident = self._git_identity()
        return Side(by=ident[0] if ident else "", bench=bench_label())

    def _set_your_name(self) -> None:
        """Project ▸ Your name…: whom the others see beside what was changed here."""
        from .yourname import ask_your_name
        if ask_your_name(self):
            name = your_name()
            self.statusBar().showMessage(
                f"Your name is “{name}” from now on, in the history and beside what you change."
                if name else "Others see the name of this PC only.", 6000)
            self._deciding.look()

    def _commit_project(self, message: str, say: "str | None" = None) -> None:
        """Commit the active project's folder at a boundary (recording, layout,
        checkpoint). Best-effort — never blocks or raises into the UI: the commit
        is queued on the project's git queue and runs on a worker (merged with
        other commits still waiting there); the status bar reports the outcome
        (``say``: this line instead of the commit's message, so a line that says
        whom an action reached stays readable)."""
        p = self._project_mgr.active             # the project active NOW, not when
        if p is None:                            # the queued commit gets to run
            return

        def done(sha, err):
            if sha:
                self.statusBar().showMessage(
                    f"{say}  ({sha[:8]})" if say else f"✔ {message}  ({sha[:8]})",
                    10000 if say else 4000)
                if getattr(self, "_history_dialog", None) is not None:
                    self._history_dialog.refresh()
                self._project_sync.after_commit(p.id)   # a hub project publishes it
            elif err:
                self.statusBar().showMessage(f"Project history not saved: {err}", 8000)

        self._git_ops.commit(p.path, message, author=self._git_identity(), on_done=done)

    def _schedule_project_commit(self, message: str) -> None:
        """Debounced commit for churny sources (doc edits) — coalesces a burst."""
        self._pending_commit_msg = message
        self._commit_timer.start()

    def _do_scheduled_commit(self) -> None:
        self._commit_project(self._pending_commit_msg)

    def _checkpoint(self) -> None:
        """Project ▸ Checkpoint… — a manual, named commit of the project's state."""
        if self._project_mgr.active is None:
            return
        msg, ok = QInputDialog.getText(self, "Checkpoint",
                                       "Describe this checkpoint:", text="Checkpoint")
        if ok:
            self._commit_project(msg.strip() or "Checkpoint")

    def _open_history(self) -> None:
        import subprocess

        from .history_view import HistoryDialog
        from .projectsync import hub_credential_for
        repo = self._project_repo()
        if repo is None:
            self.statusBar().showMessage("No active project.", 4000)
            return
        try:
            repo.sanitize_origin()                  # self-heal a pre-fix tokened origin
        except (OSError, subprocess.SubprocessError) as exc:   # no git: the dialog says so
            logging.getLogger("ferrodac").warning("history: origin check skipped: %s", exc)
        pid = self._active_project_id()

        def on_remote_changed(url):                 # persist the URL + share if on hub
            p = self._project_mgr.active
            if p is not None:
                p.set_git_remote(url)
                self._republish_active_if_hub()

        def hub_cred():                             # ephemeral (user, pass) for the hub's
            p = self._project_mgr.active            # own repo's manual push/pull (on the
            c = self.hub.git_credential(p.id) if p is not None else None   # git worker)
            if p is None or not c:
                return None
            try:
                url = repo.remote_url()
            except (OSError, subprocess.SubprocessError):
                return None
            return hub_credential_for(url, p.id, c)  # never the hub's token elsewhere

        def pulled(res):                            # closed before the pull ended: said here
            return self._project_sync.took(pid, res, say=self._history_dialog is not dialog)
        self._history_dialog = dialog = HistoryDialog(
            repo, self._project_mgr.active.name, self,
            on_remote_changed=on_remote_changed, author=self._git_identity(),
            cred=hub_cred, git_ops=self._git_ops,
            sync_status=lambda: self._project_sync.describe(pid),
            on_pulled=pulled,
            backup=self._project_sync.backup_args(pid))
        self._history_dialog.finished.connect(
            lambda _=0: setattr(self, "_history_dialog", None))
        self._history_dialog.show()

    def _on_add_layout(self):
        """Create a new named layout in the project's layouts/ — name it, the file
        is made for you (no file picker), and it becomes the live, autosaving one."""
        p = self._project_mgr.active
        if p is None:
            return
        name, ok = QInputDialog.getText(self, "Add layout", "Layout name:")
        name = name.strip()
        if not ok or not name:
            return
        path = p.layout_path(name)
        existed = os.path.exists(path)
        same = None if existed else existing_layout(p, name)
        if same is not None:                       # another case of an existing name:
            name, path, existed = same, p.layout_path(same), True   # one file on Windows
        question = f"A layout named “{name}” already exists. Replace it?"
        if self._loaded_from(path) and layoutsave.same_file(path, self._active_layout_path):
            # the one that is open: a save, which leaves what others have changed in it
            if not arr.has_colleagues(p):
                self._add_layout_now(p.id, name, path)
                return
            question = (f"“{name}” is the layout that is open, and what you change is saved "
                        "into it. Save it now, and make the arrangement of its panels on this "
                        "screen the shared one?")
        if existed and QMessageBox.question(self, "Replace layout?", question) \
                != QMessageBox.Yes:
            return
        if self._sync_running(p):                  # a merge may be writing layouts/:
            self.statusBar().showMessage(          # written once it has finished
                f"Adding layout “{name}” once the project sync has finished…", 6000)
            self._when_sync_done(p.id, lambda pid=p.id, name=name, path=path,
                                 existed=existed:
                                 self._add_layout_now(pid, name, path, existed))
            return
        self._add_layout_now(p.id, name, path, existed)

    def _add_layout_now(self, pid: str, name: str, path: str,
                        existed: bool = True) -> None:
        """File ▸ Add Layout's write: the dashboard on screen becomes the layout
        ``name`` (in a project with colleagues with no devices or window, and the
        arrangement on screen as its shared one), bound and autosaving. After a
        sync it waited for: when another project is open by now nothing is written
        and the status bar says so; when the sync brought a layout of that name
        (``existed`` False: the user was not asked to replace one), the new layout
        takes the next free name instead."""
        p = self._project_mgr.active
        if p is None or p.id != pid:
            self.statusBar().showMessage(
                f"Layout “{name}” was not added: another project was opened before "
                "the project sync finished.", 10000)
            return
        arrived = ""
        if not existed and os.path.exists(path):   # the merge brought one: kept
            arrived, name = name, unique_layout_name(p, name)
            path = p.layout_path(name)
        was_open = layoutsave.same_file(path, self._active_layout_path)
        try:
            self._write_session(path)              # snapshot the current dashboard
        except Exception:                          # noqa: BLE001 — reported + shown
            report(logging.getLogger("ferrodac"), "add layout", key=path)
            self.statusBar().showMessage(f"Layout “{name}” could not be saved — see "
                                         "the log", 10000)
            return
        self._active_layout_path = path            # …then keep it live (autosaves)
        self._layout_baseline = self._layout_content_key()
        self._remember(path)
        self._refresh_explorer()
        self._republish_active_if_hub()            # share the named layout if on hub
        self.statusBar().showMessage(
            (f"Saved layout “{name}”" if was_open else
             f"Added layout “{name}” — it now autosaves")
            + (f" (a layout “{arrived}” arrived with the project sync and is kept)"
               if arrived else ""), 8000 if arrived else 5000)
        self._commit_project(f"Layout: {name}")    # §8.2 boundary commit

    def _on_open(self):
        start = self._project_mgr.active.layouts_dir if self._project_mgr.active else ""
        path, _ = QFileDialog.getOpenFileName(
            self, "Open Layout", start, "ferroDAC layout (*.json)")
        if path:
            self._open_layout(path)

    def _backup_project(self) -> None:
        """File ▸ Back up project — write a self-contained .zip of the active project
        (readable metadata + an invisible git history bundle) to a user-chosen path.
        Read-only by being a zip; measurements are not included (DESIGN §20.2)."""
        p = self._project_mgr.active if self._project_mgr else None
        if p is None:
            self.statusBar().showMessage("No active project to back up.", 5000)
            return
        s = app_settings()
        last = s.value("backup/dir", "", type=str) or self._app_dir()
        safe = (p.name or "project").replace("/", "_").replace("\\", "_")
        path, _ = QFileDialog.getSaveFileName(
            self, "Back up project", os.path.join(last, f"{safe}.zip"),
            "ferroDAC backup (*.zip)")
        if not path:
            return
        if not path.lower().endswith(".zip"):
            path += ".zip"
        s.setValue("backup/dir", os.path.dirname(path))
        from ..core.archive import archive_project
        self.statusBar().showMessage(f"Backing up “{p.name}” in the background…", 4000)
        self._tasks.run(
            lambda ctx: archive_project(p, path),
            title="Backing up project",
            why=f"Zipping “{p.name}” (metadata + history bundle) to {path}",
            exclusive=f"backup:{path}", on_busy="reject",
            on_done=lambda _r: self.statusBar().showMessage(
                f"Backed up “{p.name}” → {path}", 8000),
            on_error=lambda m: self.statusBar().showMessage(f"Backup failed: {m}", 8000))

    def _set_hub_backup_folder(self) -> None:
        """File ▸ Set hub backup folder — pick where the hub mirrors the active project
        (DESIGN §20 Phase 2). The hub (server) is the authoritative writer; this just
        tells it which backend folder to use."""
        client = self.hub.backup if getattr(self, "hub", None) else None
        p = self._project_mgr.active if self._project_mgr else None
        if client is None:
            self.statusBar().showMessage("Connect to a hub first (Cloud).", 6000)
            return
        if p is None:
            self.statusBar().showMessage("No active project.", 5000)
            return
        reads = getattr(self, "reads", None)
        n = [0]

        def run(fn, on_done, on_error, write=False):
            # the Backup service's calls never run on this thread: a hung hub froze
            # the window for each 10 s deadline (§21.4). Listing rides the read pool;
            # setting the folder (a write the dialog waits for, not cancellable) is
            # a task: it starts at once, not behind chart reads queued on a hung hub
            if write or reads is None:                # (no read pool: the store did
                self._tasks.run(lambda _ctx: fn(),   # not open)
                                title=("Setting the hub backup folder" if write else
                                       "Asking the hub for its backup folders"),
                                on_done=on_done, on_error=on_error)
                return
            n[0] += 1                                 # every call its own key: none
            reads.call(fn, key=("hub-backup", n[0]),       # supersedes another
                       on_result=on_done, on_error=on_error)
        dlg = BackupFolderDialog(client, p.id, p.name, self, run=run)
        if dlg.exec():
            self.statusBar().showMessage(dlg.result_detail or "Backup folder set.", 7000)

    def _download_project_copy(self) -> None:
        """File ▸ Download project copy — fetch a self-contained zip from the hub."""
        client = self.hub.backup if getattr(self, "hub", None) else None
        p = self._project_mgr.active if self._project_mgr else None
        if client is None or p is None:
            self.statusBar().showMessage("Connect to a hub and open a project first.", 6000)
            return
        safe = (p.name or "project").replace("/", "_").replace("\\", "_")
        path, _ = QFileDialog.getSaveFileName(
            self, "Download project copy",
            os.path.join(self._app_dir(), f"{safe}.zip"), "ferroDAC backup (*.zip)")
        if not path:
            return
        if not path.lower().endswith(".zip"):
            path += ".zip"
        pid = p.id
        self.statusBar().showMessage(f"Downloading “{p.name}” in the background…", 4000)
        self._tasks.run(
            lambda ctx: client.download(pid, path),
            title="Downloading project copy",
            why=f"Fetching a self-contained zip of “{p.name}” from the hub → {path}",
            exclusive=f"download:{path}", on_busy="reject",
            on_done=lambda _r: self.statusBar().showMessage(
                f"Downloaded “{p.name}” → {path}", 8000),
            on_error=lambda m: self.statusBar().showMessage(f"Download failed: {m}", 8000))

    @staticmethod
    def _remember(path: str) -> None:
        app_settings().setValue("lastSession", path)

    def _replay_progress(self, frac) -> None:
        """ReplayController load progress: frac 0..1 → show the status-bar bar;
        None → hide. Pump the event loop so it actually paints during the
        synchronous load (the real fix for huge slices is an off-thread read)."""
        bar = getattr(self, "_load_bar", None)
        if bar is None:
            return
        if frac is None:
            bar.setVisible(False)
            return
        if not bar.isVisible():
            bar.setVisible(True)
        bar.setValue(max(0, min(100, int(frac * 100))))
        QApplication.processEvents()

    def _source_label(self, key: str) -> str:
        """A human, device-qualified label for a source key ('temp · Sim Thermometer 2
        (durga)') — live first, then the store's historic provenance; the bare key if
        nothing resolves. Used by the Workspace channel list so curated channels read as
        names, not UUIDs."""
        live = self.dashboard.source_names()          # {key: qualified label}, live
        if key in live:
            return live[key]
        from ..core.sourceid import resolve_source
        st = self.store_writer.store if self.store_writer is not None else None
        return resolve_source(key, store=st).label or key

    def _historic_devices(self) -> dict:
        """{device id: its store provenance record} of the recorded devices, as far as
        the off-thread resolve has them: what tells same-named ones apart (§6.2)."""
        return {info.device_id: info.device_meta
                for info in self._srcinfo_cache.values() if info.device_meta}

    def _historic_sources(self):
        """Recorded channels (key, channel_name, device_name, unit, dtype) routable
        for replay even with no live device: the local durable store UNIONED with the
        hub catalog. Device names come from the store's per-device provenance record
        so historic channels are device-qualified (not bare 'ch1'); unknown → "".
        Local wins on key collision; the hub fills what's only remote."""
        from ..core.sourceid import resolve_source
        dtmap = {"scalar": "float", "trace": "trace", "bool": "bool"}
        out = {}                                    # key -> (channel, device, unit, dtype)
        if self.store_writer is not None:
            st = self.store_writer.store
            missing = []
            for key in st.sources():
                info = self._srcinfo_cache.get(key)
                if info is None:
                    missing.append(key)             # resolved OFF-thread (below); the
                    continue                        # port appears when the warm lands
                out[key] = (info.channel_name, info.device_name, info.unit, info.dtype)
            if self._srcinfo_stale and not self._srcinfo_warming:
                missing = list({*missing, *self._srcinfo_cache})   # refresh everything
            if missing:
                self._warm_srcinfo(st, missing)
        if getattr(self, "hub", None) is not None:
            for key, name, unit, dtype in self.hub.hub_sources():
                if key not in out:
                    channel = name if (name and name != key) else key.rsplit("/", 1)[-1]
                    out[key] = (channel, "", unit, dtmap.get(dtype, "float"))
        return [(k, ch, dev, u, dt) for k, (ch, dev, u, dt) in out.items()]

    def _mark_srcinfo_stale(self) -> None:
        """A provenance edit invalidates the historic-catalog resolve cache — but
        entries keep SERVING until the off-thread warm replaces them (a hard clear
        made every historic port vanish, then cold-resolve on the GUI thread)."""
        self._srcinfo_stale = True
        self.dashboard.refresh_ports()             # coalesced → triggers the re-warm

    def _warm_srcinfo(self, st, keys) -> None:
        """Resolve store source metadata OFF the GUI thread. The cold startup sweep
        did one-or-more zarr reads PER EVER-RECORDED CHANNEL synchronously in
        Dashboard construction — watchdog-measured 5 s locally, part of the 17 s
        Windows startup. Rides ReadService (§21.4); ports refresh once when it lands."""
        if self._srcinfo_warming:
            return
        reads = getattr(self, "reads", None)
        from ..core.sourceid import resolve_source
        if reads is None:                           # headless/tests: resolve inline
            for key in keys:
                self._srcinfo_cache[key] = resolve_source(key, store=st)
            self._srcinfo_stale = False
            return
        self._srcinfo_warming = True

        def work(keys=list(keys)):
            return {k: resolve_source(k, store=st) for k in keys}

        def done(res):
            self._srcinfo_cache.update(res)
            self._srcinfo_stale = False
            self._srcinfo_warming = False
            self.dashboard.refresh_ports()          # the historic ports appear now

        def failed(_exc):
            self._srcinfo_warming = False            # transient store hiccup — the
        #                                              next ports rebuild retries
        reads.call(work, key="srcinfo-warm", on_result=done, on_error=failed)

    def _tc_live_tick(self) -> None:
        """Advance the head to now while following (live), and slide the live
        window — trim panels to the window start so live honours slide/grow, through
        ChartFeed, the curve buffers' one writer: a chart whose view the user holds
        keeps the history left of it (DESIGN §22 I-6/I-12)."""
        tc = self.time_context
        if tc is None:
            return
        tc.tick_live()
        if tc.following:
            self.chart_feed.trim_live(tc.window[0])
        self.dashboard.set_time_window(*tc.window)   # waterfalls track the window
        complete = getattr(self, "chart_complete", None)
        if complete is not None:
            complete.check()                         # §22 I-16: is the data all in?

    def _tc_play_tick(self) -> None:
        """Walk the parked head forward while playing — a FIXED sim-step per frame
        (speed × 0.05) with the real wall gap measured, so the achieved rate (on
        tc.rate, shown by the player + Timeline HUD) falls below requested when
        frames can't keep up. Settles to live when it catches now."""
        tc = self.time_context
        if tc is None:
            return
        # This 50 ms timer runs whether or not we're playing, so reconcile EVERY
        # frame to keep the chart's display mode in lockstep with the transport.
        # reconcile() no-ops unless the mode flipped, so it cheaply catches BOTH
        # transitions that have no reset (nav) to ride on: PARKED→PLAYING (draw the
        # window envelope under the sweeping playhead) and PLAYING→PAUSE (redraw the
        # owned parked envelope). The pause redraw used to be MISSED — we returned
        # early below before reconciling — so the chart stayed blank after Play
        # cleared it (§22 I-8).
        self.chart_feed.reconcile()
        if not tc.playing:
            self._play_wall = None
            return
        now = time.perf_counter()
        wall = (now - self._play_wall) if self._play_wall else 0.05
        self._play_wall = now
        tc.tick_play(0.05)
        if tc.playing:
            ach = min(tc.speed, (tc.speed * 0.05) / max(1e-4, wall))
            tc.rate = 0.7 * tc.rate + 0.3 * ach
        self.chart_feed.trim_live(tc.window[0])      # slide: drop data behind the window
        #                                              (playback now appends incrementally)
        self.dashboard.set_time_window(*tc.window)   # waterfalls follow the playhead

    def _replay_reset(self) -> None:
        """Called by the ReplayController when the head jumps (park / scrub /
        return to live): drop accumulated display data so the panels re-experience
        the new slice from scratch. Charts plot ABSOLUTE time (DateAxis), so no
        origin rebasing — a parked window just shows its real timestamps."""
        for panel in self.dashboard.panels():
            try:
                panel.clear_history()
            except Exception:
                pass
        self._coverage_cache.clear()                 # re-read gaps for the new slice
        if self.time_context is not None:           # re-bin waterfalls to the new window
            self.dashboard.set_time_window(*self.time_context.window)
        self.chart_feed.reconcile(force=True)        # navigation → re-derive mode, redraw
        #                                              owned envelopes / go-live history

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        if time.monotonic() < getattr(self, "_fit_resizes_until", 0.0):
            QTimer.singleShot(0, self, self.fit_to_screen)   # just un-maximised (changeEvent);
            #                                            a resize only: a drag moves
        toast = getattr(self, "_requests_toast", None)
        if toast is not None and toast.isVisible():
            toast.reposition()                    # keep the request banner top-right
        if getattr(self, "_fs_hint", None) is not None:
            self._place_fullscreen_hint()         # the full-screen hint stays centred
        if getattr(self, "_fs_note", None) is not None:
            self._place_fullscreen_note()         # …and the refusal pill

    def closeEvent(self, event):  # noqa: N802
        """The app's shutdown: runs once (a second close only closes the window;
        Qt delivers closeEvent on every close() of a window that was never shown).

        Every step runs even when an earlier one raised: a raise that skipped the
        rest left QThreads running (the device manager's discovery scan, the CV
        runner, the benchmark worker), and Qt aborted the process at exit
        ("QThread: Destroyed while thread '' is still running", SIGABRT); the
        writer's final flush never ran either. Each failure is logged with its
        traceback; once every step ran, one failure is re-raised as is, several as
        an ExceptionGroup."""
        if getattr(self, "_shut_down", False):
            super().closeEvent(event)
            return
        self._shut_down = True
        errors = []
        for what, step in self._shutdown_steps():
            try:
                step()
            except Exception as exc:              # noqa: BLE001 — raised below
                errors.append(exc)
                logging.getLogger("ferrodac").error("shutdown: %s failed", what,
                                                    exc_info=True)
        super().closeEvent(event)
        # closing the MAIN window quits the app — otherwise a still-open Timeline or
        # config dialog (a top-level window) keeps the Qt event loop alive and the
        # process never exits. (quitOnLastWindowClosed only fires if nothing lingers.)
        QApplication.quit()
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup(f"{len(errors)} shutdown steps failed", errors)

    def _shutdown_steps(self) -> list:
        """closeEvent's steps in order, as (what, callable). Each checks at call
        time whether its service exists.

        Producers stop BEFORE the durable writer: devices stop streaming, the engine
        does its final drain (delivering the tail into the writer's pump), and only
        THEN the writer flushes + builds final rollups. The old order (writer first)
        silently dropped everything sampled after its last flush on every orderly
        exit — against the writer's own lossless guarantee."""
        def optional(attr: str, method: str):
            def step() -> None:
                obj = getattr(self, attr, None)
                if obj is not None:
                    getattr(obj, method)()
            return step

        def when_autosaving(fn):
            def step() -> None:
                if self._autosave_on:
                    fn()
            return step

        def open_documents() -> None:
            docs = sys.modules.get(f"{__package__}.docs")   # (none was ever shown: not there)
            if docs is not None:
                docs.save_open_documents()

        def session_autosave() -> None:
            self._arrangement_timer.stop()  # (this bench's arrangement: saved here)
            self._do_autosave()

        def tag_view() -> None:
            if self._tag_view_timer.isActive():  # a view change still in its debounce
                self._tag_view_timer.stop()      # (a lens toggle, a hide) → write it
                self._save_tag_view()            # now, or a quick quit forgets it

        def git() -> None:
            ops = getattr(self, "_git_ops", None)
            if ops is not None:
                ops.shutdown()
            # A job that is at work still ends (a merge is not left half in the folder if there
            # is time for it), and asks for the switches of the procedures
            from ..core.projectgit import ProjectRepo
            if ProjectRepo.switches == self._procedures_switched_on:
                ProjectRepo.records = None
                ProjectRepo.switches = staticmethod(_switched_on)

        def plot_render() -> None:
            if (getattr(self, "_plot_render", None) is not None
                    or getattr(self, "_render_queue", None)):
                self._cancel_plot_render()  # its off-screen copies + private re-stream

        def default_runner() -> None:
            if getattr(self, "_tasks", None) is not None:
                from .tasks import set_default_runner
                set_default_runner(None)    # don't leave a shut-down runner as default

        def store_writer() -> None:
            if self.store_writer is not None:
                self.store_writer.stop()    # deliver the backlog, flush, final rollups

        return [
            # (set by main() only) a start from here on waits longer, and says why
            ("data folder lock", optional("folder_lock", "say_closing")),
            ("open documents", open_documents),
            # cancel runs (bounded join) before the render FIFO, the tags save and
            # git stop
            ("procedures", optional("procedures", "shutdown")),
            ("control API", optional("_localapi", "stop")),    # close its port
            ("phone companion", optional("_companion", "stop")),   # its LAN port
            ("video capture", optional("_video_capture", "stop")),  # commit segments
            # the writer's stop below flushes it
            ("changes to decide", optional("_deciding", "stop")),
            ("recording marker", optional("_recording", "close_open_marker")),
            ("session autosave", when_autosaving(session_autosave)),
            ("tag catalog", when_autosaving(lambda: self._save_global_tags())),
            ("sample catalog", when_autosaving(lambda: self._save_samples())),
            ("tag view", tag_view),
            # the last edits still go up (bounded), or are noted as unsent
            ("hub records", optional("_hub_records", "close")),
            ("hub", lambda: self.hub.disconnect()),
            ("plot render", plot_render),
            # unsubscribe the playback bus (+ cancel any in-flight re-stream)
            ("replay", optional("replay", "stop")),
            # drop unstarted git ops (the next commit's add -A records their changes)
            ("git", git),
            ("background tasks", optional("_tasks", "shutdown")),  # exports/loads
            ("default task runner", default_runner),
            # stop the benchmark worker QThread cleanly
            ("benchmark", optional("_bench_dlg", "close")),
            ("timeline reads", optional("reads", "shutdown")),    # in-flight reads
            ("prefetcher", optional("_prefetcher", "stop")),      # playback prefetch
            ("dashboard", lambda: self.dashboard.shutdown()),     # the CV runner QThread
            ("device manager", lambda: self.manager.stop()),      # its discovery QThread
            ("engine", lambda: self.engine.shutdown()),           # its final drain
            ("store writer", store_writer),
        ]


# --------------------------------------------------------------------------- #
#  Bootstrap / theming
# --------------------------------------------------------------------------- #
#: a disabled menu entry's text under the dark theme (the status bar's muted grey)
DISABLED_MENU_TEXT = "#7f8a99"


def apply_dark_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    hints = app.styleHints()
    if hasattr(hints, "setColorScheme"):
        try:
            hints.setColorScheme(Qt.ColorScheme.Dark)
        except Exception:
            pass
    base, panel, text = QColor("#11151c"), QColor("#171c26"), QColor("#c7d0db")
    pal = QPalette()
    pal.setColor(QPalette.Window, base)
    pal.setColor(QPalette.WindowText, text)
    pal.setColor(QPalette.Base, panel)
    pal.setColor(QPalette.AlternateBase, base)
    pal.setColor(QPalette.Text, text)
    pal.setColor(QPalette.Button, panel)
    pal.setColor(QPalette.ButtonText, text)
    pal.setColor(QPalette.Highlight, QColor("#4fc3f7"))
    pal.setColor(QPalette.HighlightedText, QColor("#0b0e13"))
    app.setPalette(pal)
    # menus only: a disabled entry ("Add recording at … (not recorded yet)", "(no
    # procedure with a manual trigger)") is drawn muted — the palette above gives
    # every colour group the same text colour, so it looked clickable (a toolbar's
    # disabled button, e.g. Share arrangement with nothing to share, is muted by the
    # style sheet below)
    menu_pal = QPalette(pal)
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.WindowText,
                 QPalette.ColorRole.ButtonText):
        menu_pal.setColor(QPalette.ColorGroup.Disabled, role, QColor(DISABLED_MENU_TEXT))
    # (PySide6's stub types the class name as bytes; at run time it takes a str)
    app.setPalette(menu_pal, "QMenu")  # pyright: ignore[reportArgumentType]
    app.setStyleSheet(
        """
        QWidget { font-size: 12px; }
        QPushButton, QToolButton { background:#222b3a; border:1px solid #2c374a;
            border-radius:7px; padding:5px 10px; }
        QPushButton:hover:enabled, QToolButton:hover:enabled { background:#2b3850; }
        QPushButton:checked, QToolButton:checked { background:#4dabf7;
            color:#0b0b10; border-color:#4dabf7; }
        QToolButton::menu-indicator { image: none; }
        QToolBar QToolButton:disabled { color:#5f6a7a; background:#161b24;
            border-color:#1f2633; }
        QStatusBar { color:#8b95a4; }
        QDockWidget::title { background:#171c26; padding:5px 8px; font-weight:700; }
        QToolBar { background:#11151c; border:none; spacing:6px; padding:4px; }
        """
    )


_LOG_MAX_BYTES = 20_000_000      # ferrodac.log rolls over past this size…
_LOG_BACKUPS = 3                 # …keeping ferrodac.log.1 … .3 (≤ 4 × 20 MB on disk)


def _setup_logging(log_dir: str | None = None) -> str:
    """File + console logging so the frozen (windowed) app is diagnosable.
    `log_dir` defaults to <Documents>/ferroDAC. Returns the log path. Each run
    starts a fresh ferrodac.log; the previous run's file is kept as
    ferrodac.log.1 (.1 → .2 … up to .3), so a relaunch after a crash keeps the
    evidence. A run that outgrows 20 MB rolls over the same way. A refused rename
    (Windows: another program holds the file open) falls back to appending to
    the existing file for the rest of the run."""
    import logging
    import os
    from logging.handlers import RotatingFileHandler

    class _RunLogHandler(RotatingFileHandler):
        def doRollover(self) -> None:
            try:
                super().doRollover()
            except OSError:                  # rename refused → keep appending,
                self.maxBytes = 0            # and stop retrying this run
                if self.stream is None:
                    self.stream = self._open()

    if log_dir is None:
        log_dir = default_data_folder()
    handlers = [logging.StreamHandler()]
    path = ""
    try:
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, "ferrodac.log")
        fh = _RunLogHandler(path, mode="a", maxBytes=_LOG_MAX_BYTES,
                            backupCount=_LOG_BACKUPS, encoding="utf-8")
        if os.path.getsize(path) > 0:
            fh.doRollover()                  # the previous run's log → .1
        handlers.insert(0, fh)
    except Exception:
        pass
    logging.basicConfig(
        level=logging.INFO, force=True, handlers=handlers,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return path


def _configure_video_encoding() -> None:
    """Choose the ambient-video (§9.3) H.264 encoder path. Qt's FFmpeg backend
    PREFERS hardware VAAPI, but many GPUs/drivers have no usable H.264 encode
    profile and Qt then fails ('No usable encoding profile found') WITHOUT falling
    back on its own. So: try hardware by default, and fall back to software the
    instant Qt's recorder actually reports it can't encode (camera._on_record_error
    persists a machine-global flag). Here we only honour that persisted verdict —
    Qt's real behaviour is the ground truth, not a proxy probe (a system-ffmpeg
    probe both false-positived on VAAPI and would false-negative on frozen builds).
    Must run BEFORE any Qt Multimedia object exists — Qt reads the var once. A user
    who set QT_FFMPEG_ENCODING_HW_DEVICE_TYPES themselves always wins; Linux only."""
    import logging
    import os
    import sys

    if sys.platform != "linux":                        # d3d11va/videotoolbox: trust Qt
        return
    if "QT_FFMPEG_ENCODING_HW_DEVICE_TYPES" in os.environ:
        return                                         # explicit user choice wins
    from ..core.videostore import prefer_software_encode
    if not prefer_software_encode():
        return                                         # try hardware; fall back on real failure
    os.environ["QT_FFMPEG_ENCODING_HW_DEVICE_TYPES"] = ""   # proven broken here → software
    logging.getLogger("ferrodac.video").info(
        "using software H.264 — a prior run found no usable hardware encoder here")


# How long a push or fetch may go on once the window is closed: enough for the usual one
# (a second or two), so that what was just saved still reaches the others. With the rest
# of the shutdown it stays inside the 10 s a next start waits without a word
# (folderlock.CLOSING_WAIT_S). A longer one is done again by the next sync.
GIT_GRACE_S = 5.0


def _make_app(argv) -> QApplication:
    """The process's one QApplication: name, icon and theme."""
    import sys
    # QtWebEngine (the in-app Docs view) wants shared GL contexts set BEFORE the
    # QApplication exists. Harmless when WebEngine isn't used.
    try:
        from qtpy.QtCore import Qt as _Qt
        QApplication.setAttribute(_Qt.AA_ShareOpenGLContexts)
    except Exception:                              # noqa: BLE001
        pass
    app = QApplication(sys.argv if argv is None else argv)
    app.setApplicationName("ferroDAC")
    icon_path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                             "assets", "app.png")
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))
    apply_dark_theme(app)
    return app


def main(argv=None) -> int:
    import logging
    import os
    import sys

    from qtpy.QtCore import QStandardPaths
    from .. import __version__
    from ..core import folderlock
    from ..core.identity import DeviceRegistry
    from ..core.proc import stop_children_in
    from ..core.secretstore import SecretStore

    # First of all, before the log below is rolled over: is a ferroDAC running on this
    # data folder? Then this start says so and touches nothing (DESIGN §17.1).
    app = None
    folder = default_data_folder()
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        pass                               # (the lock and the store say what is wrong)
    try:
        lock = folderlock.wait_and_take(folder)
    except folderlock.InUse as in_use:
        from .onestart import EXIT_IN_USE, ask_until_free
        app = _make_app(argv)
        lock = ask_until_free(in_use, folder)
        if lock is None:
            return EXIT_IN_USE

    logpath = _setup_logging()
    log = logging.getLogger("app")
    log.info("ferroDAC %s starting (frozen=%s); log → %s",
             __version__, getattr(sys, "frozen", False), logpath)
    if lock.problem:
        log.warning("the data folder %s could not be locked: a second ferroDAC on it "
                    "would not be noticed (%s)", folder, lock.problem)
    elif lock.waited_s >= 0.5:
        log.info("waited %.1f s for the ferroDAC before this one to end", lock.waited_s)

    # crash + threading diagnostics: a segfault now prints a Python stack of every
    # thread, and a Qt call from the wrong thread is flagged with its origin stack.
    from ..diagnostics import install as _install_diagnostics
    from ..diagnostics import install_gui_thread_gc, install_gui_watchdog
    _install_diagnostics(os.path.dirname(logpath) if logpath else "")

    # ambient video encoder selection MUST precede any Qt Multimedia init (Qt reads
    # the hw-encoder env var once): default to hardware, but honour a persisted
    # 'hardware H.264 is broken here' verdict from a prior run (§9.3).
    _configure_video_encoding()

    if app is None:                        # (else the message above needed it already)
        app = _make_app(argv)
    install_gui_thread_gc()                # collect garbage on the GUI thread only —
    #                                        prevents the zarr_io cross-thread-GC segfault
    _watchdog = install_gui_watchdog()     # log any GUI stall >0.5 s with its stack —
    #                                        keep freezes observable (DESIGN §21.2)
    if os.environ.get("FERRODAC_UI_TRACE"):
        from ..diagnostics import install_ui_trace
        install_ui_trace()                 # log every top-level window Show/Hide

    cfg = QStandardPaths.writableLocation(QStandardPaths.AppConfigLocation)
    registry = DeviceRegistry(os.path.join(cfg, "registry.json") if cfg else None)
    # secret device options (auth keys): per machine, 0600, never in a session/layout
    secrets = SecretStore(os.path.join(cfg, "device_secrets.json") if cfg else None)

    # Load enabled extensions BEFORE the driver scan + the dashboard build, so their
    # processors/widgets/drivers are registered in time (driver_types() then includes
    # extension drivers; the Add menu includes extension widgets). Defensive — a broken
    # extension is logged and skipped, never blocking launch.
    ext_mgr = None
    try:
        from ..extensions import ExtensionManager
        ext_mgr = ExtensionManager(_extensions_root())
        ext_mgr.load_enabled()
    except Exception as exc:                        # noqa: BLE001
        log.warning("extension loading failed: %s", exc)

    drivers = load_builtin_drivers()
    log.info("loaded %d driver(s): %s", len(drivers),
             ", ".join(getattr(d, "driver", "?") for d in drivers) or "—")
    engine = Engine()
    manager = DeviceManager(drivers, engine=engine, registry=registry, secrets=secrets)
    win = MainWindow(manager, engine, extensions=ext_mgr)
    win.folder_lock = lock                 # its shutdown says there that it is closing
    win.fit_to_screen()                    # the first run's 1320 x 840 on a laptop (a
    win.show()                             # restored session is fitted as it restores)
    # a disabled durable store gets its one critical dialog per launch, once the
    # event loop runs (the permanent status-bar label stays after it is dismissed)
    QTimer.singleShot(0, win.alert_store_disabled)
    win._meta_prompt_on = True              # gently nudge for notes on newly-added devices
    # device_added = an EXPLICIT user add only. active_changed (the old wiring) also
    # fires on every restore/reconnect/config-apply — each pass popped a meta dialog
    # per undescribed device, i.e. the project-load popup spam.
    manager.device_added.connect(win._maybe_prompt_device_meta)
    win.maybe_autoconnect()                # reconnect to the last hub if we were linked
    code = app.exec()
    # the window is gone and the data is saved, but the process, and with it the folder's
    # lock, lasts until its last background task is done: none may wait for a dead hub
    stop_children_in(GIT_GRACE_S)
    return code
