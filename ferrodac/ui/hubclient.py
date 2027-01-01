"""Qt glue between the app and a hub.

`HubController` owns the (Qt-free) `HubAgent`/`HubViewer` and bridges their
worker-thread callbacks to the GUI thread via signals:

  - **agent**: publish the app's active devices + their Engine readings.
  - **viewer**: inject the hub's devices into the Dashboard (§6.1 "bind REMOTE")
    and push their readings into the Engine, so they render like local ones.

`ConnectHubDialog` is the little "where's the hub?" form (host:port + roles).
grpcio is optional — if it's missing the menu offers a clear hint instead.
"""

from __future__ import annotations

import logging
import socket
import time

from qtpy.QtCore import QObject, Qt, QTimer, Signal
from qtpy.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFormLayout,
                            QLabel, QLineEdit, QVBoxLayout)

from .. import net
from ..core.reserved import (LAB_LABEL, is_reserved_project_id, is_reserved_tag,
                             is_reserved_tag_kind, lab_refusal)
from ..net import convert
from ._common import app_settings, your_name

log = logging.getLogger("ferrodac.hubclient")

# The refusal notices already shown (RecordSync's "<kind>:<id>:v<version>:<reason>"
# keys), kept in the app settings across runs, newest last: a divergence that lasts —
# a same-version collision, a record the hub refuses — meets the same refusal on
# every connect, and is said once, not on every launch. Local preference state.
_REFUSALS_SAID_KEY = "hub/refusals_said"
_REFUSALS_SAID_MAX = 500


class HubController(QObject):
    # emitted from worker threads → slots run on the GUI thread (queued)
    _catalog = Signal(str, object)        # event_type, pb.DeviceDescriptor
    _tag = Signal(object)                 # an incoming Marker from the hub
    _sample = Signal(object)              # an incoming Sample from the hub (§18.2)
    _project = Signal(object, object)     # (link, record): an incoming project record (dict)
    _project_link = Signal(object, bool)  # (link, up): the project channel's connection
    _doc_seed = Signal(str, bool, str)    # doc_id, should_seed, text — collab session start
    _doc_update = Signal(str, str)        # doc_id, update_b64 — an incoming Yjs update
    _doc_awareness = Signal(str, str)     # doc_id, state_b64 — an incoming awareness update
    _doc_presence = Signal(str, object)   # doc_id, actors list
    _sources_loaded = Signal(object, object)  # (tier, [(key,name,unit,dtype)] or None
    #                                           when it failed) — an off-thread
    #                                           ListSources landed
    catalog_changed = Signal()            # the hub's source catalog landed (GUI thread):
    #                                       dtypes may be known now (ChartFeed rechecks)
    catalog_state = Signal()              # catalog_pending() may have changed (connect,
    #                                       the first answer or failure, disconnect)
    status = Signal(str)                  # human status line
    notice = Signal(str)                  # a status line that must not be missed (a hub
    #                                       project's local work replaced, hidden or kept)
    sync_status = Signal(str, str)        # store-sync (state, detail) — §12.1
    connection_changed = Signal(bool)     # connected ↔ disconnected (intent/mode)
    link_state = Signal(str, str)         # REAL gRPC link: connecting|connected|error|
    #                                       offline + detail (drives the button colour)
    remote_available_changed = Signal()   # other clients' available/active devices changed (Devices menu)
    # a hub device THIS client asked to onboard (request_add_remote) is active now (uuid)
    # → the app auto-curates its channels. Never for the catalog's other devices: the
    # snapshot on connect and other benches' adds would curate every bench's devices
    # into the active project (and so let their events past the Events device lens).
    remote_device_added = Signal(str)
    # interaction §7.3 hub relay — emitted from worker threads, the app connects QueuedConnection:
    remote_prompt_opened = Signal(object)  # a remote OPEN prompt (pb.WirePrompt) → inject into the inbox
    remote_prompt_closed = Signal(str)     # a remote prompt resolved (id) → withdraw from the inbox
    agent_prompt_answered = Signal(str, object, str)  # a viewer answered OUR prompt: (id, answer, by)
    # the RespondPrompt Ack for an answer WE relayed: (prompt_id, ok, detail). ok is
    # three-valued (see HubPromptWatch.respond): True=delivered, False=hub rejected it
    # (prompt gone), None=no Ack (unreachable) — the app restores the card on None.
    remote_prompt_answer_acked = Signal(str, object, str)
    _do_add = Signal(str)                 # marshal manager.add(instance_id) to the GUI thread
    _do_remove = Signal(str)              # marshal manager.remove(instance_id) to the GUI thread
    _add_refused = Signal(str, str)       # (agent_id, instance_id): our add request failed
    _record_refused = Signal(str, str)    # (key, message): the hub did not keep an edit
    # an edit of ours (tag / sample / project) the hub did NOT keep — superseded, a
    # same-version collision, deleted by a peer, refused — as one user-facing line
    # (a burst of them is summarised); each one is also a WARNING in the log
    records_refused = Signal(str)

    def __init__(self, dashboard, engine, manager, parent=None, store=None,
                 resolver=None, video_store=None, reads=None):
        super().__init__(parent)
        self.dashboard = dashboard
        self.engine = engine
        self.manager = manager
        self._store = store              # local durable ZarrStore (for hub sync)
        self._video_store = video_store  # local ambient-video store (§9.3 ph3 sync)
        self._resolver = resolver        # local read resolver (gets a hub READ tier)
        self._reads = reads              # ReadService — the read tier's bg coverage
        #                                  refreshes ride it (§21.4, no ad-hoc threads)
        self._read_chan = None           # sync channel for the hub read tier
        self._backup_client = None       # hub Backup service client (§20)
        self._gitcred_client = None      # hub git-credential client (transparent dial)
        self._hub_sources: list = []     # cached [(key,name,unit,dtype)] from the hub
        self._hub_sources_loading = False  # the connect-time ListSources is in flight
        self._hub_sources_known = False  # a ListSources answered since connect
        self._mgr_wired = False          # agent role: manager active/available → us
        self._agent = None
        self._viewer = None
        self._tagsync = None
        self._samplesync = None          # hub sample sync (auto-published, like tags)
        self._samples = None             # the app's SampleStore (set_samples)
        self._samples_wired = False
        self._promptwatch = None         # viewer-side WatchPrompts client (interaction §7.3)
        self._projsync = None            # hub project sync (opt-in, role-independent)
        self._project_sent: dict = {}    # pid -> newest version handed to THIS _projsync
        self._keep_offline = None        # (path, done) -> None: commit a folder (the app)
        self._held: dict = {}            # pid -> [token, record] waiting on that commit
        self._told_kept: set = set()     # deleted on the hub, kept here: said once
        self._told_reserved: set = set()  # Lab records not published: logged once
        self._docsync = None             # live collab-editing relay (role-independent)
        self._doc_bridges: dict = {}     # doc_id -> [DocBridge] currently collaborating
        self._aid = ""                   # this client's agent id (ferrodac@host)
        self._collab_actor = ""          # collab presence name (display name or aid)
        self._project_mgr = None         # set post-construction (after _setup_projects)
        self._on_projects = None         # (*pids) -> refresh the Projects dock
        self._intake = None              # RecordIntake: merges the records (the app)
        self._projects_from = None       # which connection records are taken from: one
        #                                  that is over may still have some in the queue
        self._sync = None                # store-and-forward SyncRunner (agent role)
        self._videosync = None           # ambient-video segment sync (§9.3 phase 3)
        self._video_backfill = None      # hub-backed VideoSyncEngine for scrub pulls
        self._read_tier = None           # HubReadTier — the playback prefetcher's source
        self._agent_unsub = None
        self._tags_wired = False
        self._local: set = set()
        self._frame_last: dict = {}     # (uuid, source) -> last doc-frame send (worker lane)
        self._link: dict = {}            # role -> live gRPC connected? (for the button)
        # remote device addition: other clients' AVAILABLE devices (agent_id -> {iid ->
        # display DeviceDescriptor}), and whether WE advertise ours (opt-out, default on).
        self._remote_available: dict = {}
        self._versions: dict = {}        # {PC: the ferroDAC version it runs}
        self._remote_active: dict = {}   # uuid -> (agent_id, display DeviceDescriptor) — active remotes
        self._requested_adds: set = set()  # (agent_id, instance_id) WE asked to onboard,
        #                                    until it turns up active (remote_device_added)
        self._share_devices = True
        self.addr = ""
        # These signals are emitted from raw (non-QThread) gRPC worker threads;
        # force QueuedConnection so the slots ALWAYS run on the GUI thread. With
        # AutoConnection, PySide6 can mis-detect a non-QThread emitter and deliver
        # directly on the worker thread → Qt-off-GUI-thread → heap corruption.
        self._catalog.connect(self._on_catalog_gui, Qt.QueuedConnection)
        self._tag.connect(self._on_tag_gui, Qt.QueuedConnection)
        self._sample.connect(self._on_sample_gui, Qt.ConnectionType.QueuedConnection)
        self._project.connect(self._on_project_came, Qt.ConnectionType.QueuedConnection)
        self._project_link.connect(self._on_project_link,
                                   Qt.ConnectionType.QueuedConnection)
        self._doc_seed.connect(self._on_doc_seed_gui, Qt.QueuedConnection)
        self._doc_update.connect(self._on_doc_update_gui, Qt.QueuedConnection)
        self._doc_awareness.connect(self._on_doc_awareness_gui, Qt.QueuedConnection)
        self._doc_presence.connect(self._on_doc_presence_gui, Qt.QueuedConnection)
        self._sources_loaded.connect(self._on_sources_gui, Qt.QueuedConnection)
        self._do_add.connect(self._gui_add_device, Qt.QueuedConnection)
        self._do_remove.connect(self._gui_remove_device, Qt.QueuedConnection)
        self._add_refused.connect(self._forget_requested_add,
                                  Qt.ConnectionType.QueuedConnection)
        self._record_refused.connect(self._on_record_refused_gui,
                                     Qt.ConnectionType.QueuedConnection)
        self._refusals_said: set = set()   # keys said this run (+ the settings' list)
        self._refusals: list = []          # messages waiting for the coalesced notice
        self._refusal_timer = QTimer(self)
        self._refusal_timer.setSingleShot(True)
        self._refusal_timer.setInterval(400)
        self._refusal_timer.timeout.connect(self._flush_refusals)
        # the hub catalog's refresh: a cheap GUI-thread check every few seconds; the
        # tier fetches (off this thread) only when one is due (HubReadTier.refresh_catalog)
        self._catalog_timer = QTimer(self)
        self._catalog_timer.setInterval(5000)
        self._catalog_timer.timeout.connect(self._refresh_catalog)

    def set_projects(self, project_mgr, on_change, keep_offline=None, intake=None) -> None:
        """Wire hub-project sync to the client ProjectManager (called by the app
        after it builds the manager). `on_change(*pids)` refreshes the Projects
        UI; `pids` names the projects whose record arrived (none on a disconnect).
        `intake` (ui/recordintake.py) merges the records. Those it does not want
        replace what is here, as in 1.4.6 (``take_in_as_before``), and for them there
        is `keep_offline(path, done)`: it commits a project folder to its history and
        then calls `done(kept: bool)`, before the hub's version replaces offline
        edits."""
        self._project_mgr = project_mgr
        self._on_projects = on_change
        self._keep_offline = keep_offline
        self._intake = intake

    def set_samples(self, store) -> None:
        """Wire hub sample sync to the app's SampleStore (core.samples). Samples
        sync like tags: the whole catalog is pushed on connect, local edits are
        published, incoming ones merged with ``SampleStore.upsert``."""
        sync = self._samplesync
        if sync is not None:
            self._unwire_samples()
        self._samples = store
        if sync is not None and store is not None:
            self._wire_samples()
            for smp in store.snapshot():
                sync.publish(smp, resync=True)

    def publish_project(self, record: dict) -> None:
        """Push a project record up (opt-in: an 'on hub' create / edit / share).
        With no link it is not sent (nor held): the edit stays in the folder, and
        the record goes up when the hub lists the project again.
        A record of the Lab (``core.reserved``) is never published from this
        version: a newer ferroDAC owns it, and ours would replace its content."""
        pid = str((record or {}).get("id") or "")
        if is_reserved_project_id(pid):
            if pid not in self._told_reserved:
                self._told_reserved.add(pid)
                log.info("project %s: record not published. %s", pid,
                         lab_refusal("published"))
            return
        if self._projsync is not None and record:
            self._projsync.publish(record)     # held + replayed across link drops
            pid = record.get("id") or ""
            self._project_sent[pid] = max(self._project_sent.get(pid, 0),
                                          int(record.get("version") or 1))

    @property
    def available(self) -> bool:
        return net.GRPC_AVAILABLE

    @property
    def connected(self) -> bool:
        return self._agent is not None or self._viewer is not None

    @property
    def backup(self):
        """The hub Backup-service client (DESIGN §20), or None when not connected."""
        return self._backup_client

    def git_credential(self, project_id: str):
        """The ephemeral `(url, username, password)` for pushing/pulling a hub-
        provisioned project repo, or None. Held in memory + injected at git time —
        never persisted (the token used to leak via the record; DESIGN §8.2)."""
        c = self._gitcred_client
        return c.get(project_id) if c is not None else None

    @property
    def roles(self) -> tuple:
        return (self._agent is not None, self._viewer is not None)

    @property
    def actor(self) -> str:
        """This client's answer-attribution label (collab display name, else agent id)."""
        return self._collab_actor or self._aid or "viewer"

    def hub_sources(self) -> list:
        """Cached [(key, name, unit, dtype)] the hub holds (fetched once on
        connect, OFF the GUI thread) — so the historic catalog/Timeline can list
        hub-only sources without a gRPC call per refresh tick. Empty until that
        fetch lands (see `hub_sources_loading`)."""
        return list(self._hub_sources)

    @property
    def hub_sources_loading(self) -> bool:
        """True while the connect-time ListSources is still in flight."""
        return self._hub_sources_loading

    def catalog_pending(self) -> bool:
        """Connected to a hub that has not listed its sources yet (its ListSources
        is in flight, or failed and is retried in the background). Cache only."""
        tier = self._read_tier
        return tier is not None and not tier.has_catalog()

    # -- lifecycle -----------------------------------------------------------
    def connect_to_hub(self, addr: str, as_agent: bool, as_viewer: bool) -> None:
        """Connect to the hub at `addr` in the given roles, dropping any current
        link first. Not named `connect`: that would shadow QObject.connect."""
        from ..net.agent import HubAgent
        from ..net.tags import HubTagSync
        from ..net.viewer import HubViewer
        self.disconnect()
        self.addr = addr
        self._link = {}                            # fresh link: "connecting" until a role reports
        self.link_state.emit("connecting", f"connecting to {addr} …")
        self._update_local()
        aid = f"ferrodac@{socket.gethostname()}"
        self._aid = aid
        self._collab_actor = your_name() or aid   # presence/cursor label
        if as_agent:
            self._agent = HubAgent(addr, agent_id=aid,
                                   on_state=self._state_cb("agent"),
                                   on_command=self._on_agent_command,
                                   on_configure=self._on_agent_configure,
                                   on_add_device=self._on_agent_add_device,
                                   on_remove_device=self._on_agent_remove_device,
                                   on_prompt_response=self._on_agent_prompt_response)
            self._agent.start()
            self._advertise_devices()          # active + (opt-out) available devices
            # per-reading protobuf conversion runs on its own bus pump, not the
            # GUI drain; the live feed is lossy by design → conflate (§21.2)
            self._agent_unsub = self.engine.subscribe(
                self._feed_agent, thread="worker", mode="conflate",
                name="hub-agent")
            if not self._mgr_wired:
                self.manager.active_changed.connect(self._on_active_changed)
                self.manager.available_changed.connect(self._on_available_changed)
                self._mgr_wired = True
            # store-and-forward: upload the local durable store to the hub (live
            # tails + backfill of anything recorded while offline). Headless —
            # a background thread, never blocks acquisition (DESIGN §12.1).
            if self._store is not None:
                from ..net.sync import SyncRunner
                self._sync = SyncRunner(
                    self._store, addr,
                    on_status=lambda s, d: self.sync_status.emit(s, d))
                self._sync.start()
            # the media-plane twin: upload ambient video segments the hub lacks
            # (store-and-forward, backfills offline captures — §9.3 phase 3).
            if self._video_store is not None:
                from ..net.videosync import VideoSyncRunner
                self._videosync = VideoSyncRunner(
                    self._video_store, addr,
                    on_status=lambda s, d: self.sync_status.emit(s, d))
                self._videosync.start()
        if as_viewer:
            self._viewer = HubViewer(
                addr,
                on_catalog=lambda et, dev: self._catalog.emit(et, dev),
                on_readings=self._on_readings_net,
                on_state=self._state_cb("viewer"))
            # live video demand follows the local routes (§9)
            self.dashboard.ports_changed.connect(self._recompute_frame_wants)
            self._recompute_frame_wants()
            self.dashboard.send_command = self._send_remote_command   # control §5.3
            self.dashboard.set_config = self._send_remote_config      # configure §5.3
            self._viewer.start()
            # interaction §7.3: watch the hub's OPEN device prompts + relay answers so a
            # viewer can answer a device request raised on another client (its owning agent).
            from ..net.prompts import HubPromptWatch
            self._promptwatch = HubPromptWatch(
                addr,
                on_open=lambda w: self.remote_prompt_opened.emit(w),
                on_close=lambda pid: self.remote_prompt_closed.emit(pid),
                on_state=self._state_cb("prompts"))
            self._promptwatch.start()
        # hub READ tier + backup admin: a sync channel, wired whenever connected
        # (independent of agent/viewer) — the read tier back-reads history a wiped
        # local store lacks (§12.1), the backup client browses/targets the hub's
        # project backup store (§20).
        if net.GRPC_AVAILABLE:
            import grpc
            from ..net.backup import HubBackupClient
            from ..net.gitcred import HubGitCredentialClient
            self._read_chan = grpc.insecure_channel(
                addr, options=net.GRPC_CHANNEL_OPTIONS)
            self._backup_client = HubBackupClient(self._read_chan)
            self._gitcred_client = HubGitCredentialClient(self._read_chan)
            if self._resolver is not None:
                from ..net.readtier import HubReadTier
                tier = HubReadTier(self._read_chan, reads=self._reads)
                tier.on_catalog = (lambda srcs, tier=tier:
                                   self._sources_loaded.emit(tier, srcs))
                self._resolver.set_remote(tier)
                self._read_tier = tier                # exposed for the playback prefetcher
                self._load_hub_sources(tier)          # one ListSources, off the GUI thread
                self._catalog_timer.start()
                self.catalog_state.emit()
            # video read side: an engine that pulls the hub's segment covering a
            # scrubbed instant the local store lacks (§9.3 phase 3 backfill).
            if self._video_store is not None:
                from ..net.videosync import backfill_engine
                self._video_backfill = backfill_engine(self._video_store, self._read_chan)
        # Tags ride their own channel and are role-independent — sync them
        # whenever connected, regardless of agent/viewer (DESIGN §7.3).
        self._tagsync = HubTagSync(addr, agent_id=aid,
                                   on_tag=lambda m: self._tag.emit(m),
                                   on_state=self._state_cb("tags"),
                                   on_refused=self._refused_cb)
        self._tagsync.start()
        self._wire_tags()
        markers = self.dashboard.markers
        for m in markers.snapshot():                  # push our current tags up
            if markers.is_local_only(m.id):           # (local-only tags stay here)
                continue
            if m.deleted and is_reserved_tag_kind(m.kind):
                # a campaign event's tombstone is a peer's delete, never ours (this
                # version deletes none): re-sent, the hub's DeleteTag would tombstone
                # it again over the newer copy a newer bench re-asserted meanwhile.
                # By kind alone — the hub's tombstone keeps no origin (core.reserved).
                # (A user's own pre-1.4.1 tag of that free-text kind deleted here
                # went up when it was deleted, while a link was up.)
                continue
            self._tagsync.publish(m, resync=True)
        # Samples ride their own channel and sync exactly like tags (§18.2): the
        # whole catalog, tombstones included, goes up on connect.
        if self._samples is not None:
            from ..net.samples import HubSampleSync
            self._samplesync = HubSampleSync(
                addr, agent_id=aid, on_sample=lambda smp: self._sample.emit(smp),
                on_state=self._state_cb("samples"), on_refused=self._refused_cb)
            self._samplesync.start()
            self._wire_samples()
            for smp in self._samples.snapshot():
                self._samplesync.publish(smp, resync=True)
        # Projects ride their own channel too, but are OPT-IN — we just watch +
        # publish on demand; we never auto-push local projects (DESIGN §8.1).
        if self._project_mgr is not None:
            from ..net.projects import HubProjectSync
            link = self._projects_from = object()
            say = self._state_cb("projects")

            def on_state(connected, detail):
                say(connected, detail)
                self._project_link.emit(link, bool(connected))
            self._projsync = HubProjectSync(
                addr, agent_id=aid,
                on_project=lambda rec: self._project.emit(link, rec),
                on_state=on_state, on_refused=self._refused_cb,
                merges=self._intake.merges if self._intake is not None else None)
            self._projsync.start()
        # Docs ride their own channel too (role-independent, opt-in): the relay is
        # always available while connected; a DocView joins a room only when the
        # user opts into collaboration (DESIGN §10.x).
        from ..net.docs import HubDocSync
        self._docsync = HubDocSync(
            addr, agent_id=aid,
            on_seed=lambda d, s, t: self._doc_seed.emit(d, s, t),
            on_update=lambda d, u: self._doc_update.emit(d, u),
            on_awareness=lambda d, a: self._doc_awareness.emit(d, a),
            on_presence=lambda d, a: self._doc_presence.emit(d, a),
            on_state=self._state_cb("docs"))
        self._docsync.start()
        self.status.emit(f"ferroDAC Cloud: connecting to {addr} — loading hub sources …"
                         if self._hub_sources_loading
                         else f"ferroDAC Cloud: connecting to {addr} …")
        self.connection_changed.emit(True)

    def _load_hub_sources(self, tier) -> None:
        """Fetch the hub's source catalog (one ListSources) for the historic
        catalog WITHOUT blocking the GUI thread: the RPC has a 4 s timeout and ran
        inline on every connect, launch autoconnect included. The tier fetches in
        the background (HubReadTier.refresh_catalog: the ReadService, §21.4; a
        daemon thread without one) and tells us through its on_catalog, marshalled
        to the GUI thread by the queued `_sources_loaded` signal; `_on_sources_gui`
        drops a result for a tier torn down meanwhile. The fetch also fills the
        tier's dtype cache (source_dtype). The catalog timer refreshes it later."""
        self._hub_sources_loading = True
        self._hub_sources_known = False
        tier.refresh_catalog()

    def _refresh_catalog(self) -> None:
        """The catalog timer (GUI thread): the tier fetches only when one is due
        (a refresh, or the retry after a failure's backoff); never blocks."""
        tier = self._read_tier
        if tier is not None:
            tier.refresh_catalog()

    def _on_sources_gui(self, tier, srcs) -> None:
        """A ListSources landed (GUI thread): ``srcs`` is the hub's catalog, None
        when the hub did not answer (the last known list stays; the catalog timer
        tries again after the backoff). A result for a tier that was disconnected
        or replaced meanwhile is stale → dropped. The ports refresh when the list
        changed; ChartFeed rechecks routes whose dtype was not known yet."""
        if tier is not self._read_tier:
            return
        first = self._hub_sources_loading
        self._hub_sources_loading = False
        if srcs is None:
            if first:
                self.status.emit("ferroDAC Cloud: the hub did not list its sources "
                                 "(no answer); trying again in the background")
                self.catalog_state.emit()
            return
        # by key: the hub lists its sources in a different order on almost every call
        # (zarr's group listing), and a reorder is no change (no ports rebuild, no
        # status line, no autosave every refresh)
        new = sorted((tuple(s) for s in srcs), key=lambda s: s[0])
        changed = new != self._hub_sources
        was_pending = not self._hub_sources_known
        self._hub_sources = new
        self._hub_sources_known = True
        n = len(new)
        if changed:
            self.dashboard.refresh_ports()  # surface the hub's historic catalog as ports
        if n and (first or changed):
            self.status.emit(f"ferroDAC Cloud: {n} hub source{'s' if n != 1 else ''} loaded")
        elif first:
            self.status.emit("ferroDAC Cloud: no hub sources listed (none recorded)")
        if was_pending:
            self.catalog_state.emit()
        self.catalog_changed.emit()

    @property
    def video_backfill(self):
        """The hub-backed VideoSyncEngine for on-demand scrub pulls (§9.3 phase 3),
        or None when not connected / there is no local video store."""
        return self._video_backfill

    @property
    def read_tier(self):
        """The live HubReadTier (§12.1) the playback prefetcher pulls from, or None
        when not connected."""
        return self._read_tier

    def disconnect(self) -> None:
        if self._agent_unsub is not None:
            self._agent_unsub()
            self._agent_unsub = None
        if self._mgr_wired:                  # only what connect wired: a disconnect of
            self._mgr_wired = False          # an unconnected slot warns (RuntimeWarning)
            for sig, slot in ((self.manager.active_changed, self._on_active_changed),
                              (self.manager.available_changed,
                               self._on_available_changed)):
                try:
                    sig.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
        self._catalog_timer.stop()
        self._unwire_tags()
        self._unwire_samples()
        if self._resolver is not None:
            self._resolver.clear_remote()
        self._backup_client = None
        self._gitcred_client = None
        if self._read_chan is not None:
            self._read_chan.close()
            self._read_chan = None
        self._hub_sources = []
        self._hub_sources_loading = False      # an in-flight fetch lands stale → dropped
        self._hub_sources_known = False
        self._video_backfill = None
        had_tier, self._read_tier = self._read_tier is not None, None
        if had_tier:
            self.catalog_state.emit()
        if self._sync is not None:
            self._sync.stop()
            self._sync = None
        if self._videosync is not None:
            self._videosync.stop()
            self._videosync = None
        # The hub stream clients stop in two phases: every one is asked to stop
        # first, then all are waited for against ONE shared 2 s deadline, so this
        # GUI-thread call is bounded at 2 s however many are slow to end (each
        # used to get its own 3 s, one after another). One still running at the
        # deadline is logged and left to exit on its own (a daemon thread).
        clients = [c for c in (self._agent, self._viewer, self._promptwatch,
                               self._tagsync, self._samplesync, self._projsync,
                               self._docsync)
                   if c is not None]
        if clients:
            from ..net.session import stop_all
            stop_all(clients, timeout=2.0)
        self._agent = self._viewer = self._promptwatch = None
        self._tagsync = self._projsync = self._docsync = None
        self._projects_from = None
        if self._intake is not None:
            self._intake.linked(False)
        self._project_sent.clear()               # its pending records went with it
        self._held.clear()                       # the next link delivers them again
        self._samplesync = None
        self._doc_bridges.clear()
        if self._project_mgr is not None:
            # hub projects STAY, as offline copies: each folder is a complete local
            # copy (DESIGN §20.1); edits are git commits, and the record goes up
            # when the hub delivers the project again
            self._project_mgr.set_hub_offline()
            if self._on_projects is not None:
                self._on_projects()
        self.dashboard.send_command = None       # control seam gone with the viewer
        self.dashboard.set_config = None
        self.dashboard.clear_remote_devices()
        if self._remote_available:               # drop other clients' available devices
            self._remote_available = {}
            self.remote_available_changed.emit()
        self._versions = {}
        self._requested_adds.clear()             # an add in flight is not ours to finish
        self._link = {}
        if self.addr:
            self.status.emit("ferroDAC Cloud: disconnected")
            self.sync_status.emit("offline", "")
            self.link_state.emit("offline", "")
            self.connection_changed.emit(False)
        self.addr = ""

    # -- tag sync (role-independent) ----------------------------------------
    def _wire_tags(self) -> None:
        if self._tags_wired:
            return
        m = self.dashboard.markers
        m.tag_changed.connect(self._publish_tag)    # local create/edit
        m.tag_removed.connect(self._publish_tag)    # local delete (tombstone)
        self._tags_wired = True

    def _unwire_tags(self) -> None:
        if not self._tags_wired:
            return
        m = self.dashboard.markers
        for sig in (m.tag_changed, m.tag_removed):
            try:
                sig.disconnect(self._publish_tag)
            except (TypeError, RuntimeError):
                pass
        self._tags_wired = False

    def _publish_tag(self, mid: str) -> None:
        """A local tag changed — push it up. raw() so a just-deleted tag's
        tombstone is publishable (get() hides it). Never a campaign event: the
        model refuses local changes to one, so a 'change' is never ours to send."""
        if self._tagsync is None or self.dashboard.markers.is_local_only(mid):
            return                                    # local-only: never published
        marker = self.dashboard.markers.raw(mid)
        if marker is not None and not is_reserved_tag(marker):
            self._tagsync.publish(marker)

    def _on_tag_gui(self, marker) -> None:
        """An incoming tag from the hub (GUI thread). upsert() merges LWW and
        emits only `changed` — it never re-fires tag_changed, so no echo."""
        self.dashboard.markers.upsert(marker)

    # -- sample sync (role-independent, like tags) ---------------------------
    def _wire_samples(self) -> None:
        if self._samples_wired or self._samples is None:
            return
        self._samples.add_listener(self._publish_sample)
        self._samples_wired = True

    def _unwire_samples(self) -> None:
        if not self._samples_wired:
            return
        if self._samples is not None:
            self._samples.remove_listener(self._publish_sample)
        self._samples_wired = False

    def _publish_sample(self, sample, local: bool) -> None:
        """A sample changed (GUI thread). Only LOCAL edits go up — a merged peer
        record (upsert, local=False) is never echoed back to the hub."""
        if local and self._samplesync is not None:
            self._samplesync.publish(sample)

    def _on_sample_gui(self, sample) -> None:
        """An incoming sample from the hub (GUI thread): merge it LWW."""
        if self._samples is not None:
            self._samples.upsert(sample)

    # -- edits the hub did not keep (all record kinds) ------------------------
    def _refused_cb(self, key: str, message: str) -> None:
        """RecordSync's on_refused (a worker thread) → the GUI thread."""
        self._record_refused.emit(key, message)

    def _on_record_refused_gui(self, key: str, message: str) -> None:
        """Queue one refusal for the coalesced notice — once per key, ever (a
        reconnect or the next launch re-pushes the catalog and may meet the same
        one; the log still has it each time). Never for a campaign event
        (``core.reserved``): no view here shows it and no edit of it is ours, so
        the log alone has it."""
        if self._is_reserved_tag_key(key):
            return
        if not self._first_refusal(key):
            return
        self._refusals.append(message)
        self._refusal_timer.start()

    def _is_reserved_tag_key(self, key: str) -> bool:
        """Whether RecordSync's refusal ``key`` (``tag:<id>:v<n>:<reason>``) names a
        campaign event held here."""
        head = key.rsplit(":", 2)[0]
        if not head.startswith("tag:"):
            return False
        m = self.dashboard.markers.raw(head[len("tag:"):])
        return m is not None and is_reserved_tag(m)

    def _first_refusal(self, key: str) -> bool:
        """Whether ``key`` is said for the first time — in this run or an earlier
        one (the app settings, bounded, oldest dropped first) — and remember it."""
        if key in self._refusals_said:
            return False
        self._refusals_said.add(key)
        try:
            raw = app_settings().value(_REFUSALS_SAID_KEY, [], type=list)
        except Exception:                             # noqa: BLE001 — per run then
            log.warning("refusal notices said before could not be read",
                        exc_info=True)
            raw = []
        said = [str(k) for k in raw] if isinstance(raw, list) else []
        if key in said:
            return False
        said.append(key)
        app_settings().setValue(_REFUSALS_SAID_KEY, said[-_REFUSALS_SAID_MAX:])
        return True

    def _flush_refusals(self) -> None:
        """One status line for a burst: the sentence itself for one refusal, else a
        count (each one is in the log already, from RecordSync)."""
        msgs, self._refusals = self._refusals, []
        if not msgs:
            return
        if len(msgs) == 1:
            self.records_refused.emit(msgs[0])
        else:
            self.records_refused.emit(
                f"The hub did not keep {len(msgs)} of your edits (newer or colliding "
                f"versions from other benches) — see the Log for which.")

    def _on_project_came(self, link, record) -> None:
        if link is self._projects_from:          # (else: of a connection that is over)
            self._on_project_gui(record)

    def _on_project_link(self, link, up: bool) -> None:
        if link is self._projects_from and self._intake is not None:
            self._intake.linked(up)

    def _on_project_gui(self, record) -> None:
        """An incoming project record from the hub (GUI thread): merged beside the user
        interface (ui/recordintake.py) where that is possible, else as before."""
        if self._project_mgr is None:
            return
        if self._intake is None or not self._intake.arrived(record):
            self.take_in_as_before(record)

    def take_in_as_before(self, record) -> None:
        """The way of 1.4.6, for a project whose records cannot be merged here (no git on
        this PC, a folder without a history yet) and for the Lab. Materialise the record
        into the ProjectManager cache (LWW); the manager applies each version once — a
        re-sent record (every (re)connect) leaves the git edits made since alone.

        A record OLDER than our copy means edits the hub never got — made offline,
        or before a restart, when there was no link to publish them on: ours goes
        up now (the publish the edit would have made). Not when that version is
        already on its way (the older record is the echo of an earlier publish).

        A record that changed the project while this copy was edited offline
        (``offline_loss``: both sides edited) wins — even an older one — but never
        silently: the copy's folder is committed first (``keep_offline``, so the
        offline state is in the project history), then the record is applied, a
        WARNING is logged and the status bar says what was replaced (a layout
        changed here that the record does not list is kept, so not named, and goes
        up in a new record: the publish its save would have made). Records for
        that project wait until the commit has run.

        A tombstone hides the copy (its folder stays); the user is told when it was
        the active project or held offline edits (then it is kept, offline).
        Then refresh the Projects UI, naming the project (its files may follow)."""
        mgr = self._project_mgr
        if mgr is None:
            return
        pid = str(record.get("id") or "")
        held = self._held.get(pid)
        if held is not None:                     # the offline copy is being committed:
            held[1] = record                     # the newest record applies after it
            return
        if mgr.offline_loss(record) and self._keep_offline is not None:
            copy = mgr.hub_copy(pid)
            token = object()
            self._held[pid] = [token, record]
            try:
                self._keep_offline(copy.path, lambda kept=True, t=token:
                                   self._release_held(pid, t, bool(kept)))
            except Exception:                    # noqa: BLE001 — apply it regardless
                log.exception("project %s: could not commit the offline copy", pid)
                self._release_held(pid, token, False)
            return
        self._apply_project(record, None)

    def holds(self, pid: str) -> bool:
        """Whether a record of ``pid`` waits here for the commit of what it replaces."""
        return pid in self._held

    def await_projects_sent(self, timeout: float) -> None:
        """At the end of the app: wait until the hub has answered what was published, for
        no longer than ``timeout`` seconds."""
        end = time.monotonic() + timeout
        while (self._projsync is not None and self._projsync.unanswered()
               and time.monotonic() < end):
            time.sleep(0.01)

    def project_taken(self, pid: str) -> int:
        """The version of our last publish of a project, if the hub has answered that it has
        taken it; else 0. (Any thread.)"""
        sync = self._projsync
        return sync.took(pid) if sync is not None else 0

    def _release_held(self, pid: str, token, kept: bool) -> None:
        held = self._held.get(pid)
        if held is None or held[0] is not token:
            return                               # a disconnect dropped it
        del self._held[pid]
        self._apply_project(held[1], kept)

    def _apply_project(self, record, kept) -> None:
        """Apply one hub record (see ``take_in_as_before``). ``kept``: whether the
        offline copy was committed first (None: no commit was attempted)."""
        mgr = self._project_mgr
        if mgr is None:
            return
        pid = str(record.get("id") or "")
        if record.get("deleted"):
            self._apply_tombstone(record)
        else:
            lost = mgr.offline_loss(record)
            saved = ""
            if lost and not kept:                # no commit: keep the record beside it
                saved = mgr.save_offline_record(pid)
            p = mgr.apply_hub_record(record, force=bool(lost))
            # a layout changed here since the last hub record is never deleted by
            # one that does not list it: it was kept, not replaced
            stayed = {f"layout “{n}”" for n in mgr.kept_layouts(pid)}
            if (stayed & set(lost) and p is not None and getattr(p, "is_hub", False)
                    and mgr.is_on_hub(pid)):
                # …and, changed here while offline, it goes up now (the publish
                # its save would have made): the record carries it to every bench,
                # with or without git, and no bench re-applying the record deletes it
                mgr.bump_hub(p)                  # published below (newer than record)
                log.info("project %s (%s): layout(s) changed here offline kept and "
                         "published at version %d: %s", p.id, p.name, p.version,
                         ", ".join(mgr.kept_layouts(pid)))
            lost = [what for what in lost if what not in stayed]
            if lost and p is not None:
                self._say_replaced(p, lost, kept, saved)
            if (p is not None and getattr(p, "is_hub", False)
                    and int(record.get("version") or 1) < p.version
                    and self._project_sent.get(p.id, 0) < p.version):
                self.publish_project(p.to_record())
        if self._on_projects is not None and pid not in self._held:
            self._on_projects(pid)

    def _say_replaced(self, p, lost: list, kept, saved: str) -> None:
        """Say that the hub's version replaced offline edits of ``p``. The Lab
        (``core.reserved``) is named as the Lab, never by its record's name, and
        its history is named by folder: this version cannot open it."""
        lab = is_reserved_project_id(p.id)
        where = ((f"they are in the history of its folder, {p.path}" if lab else
                  "they are in the project history") if kept else
                 f"they are saved in {saved}" if saved else
                 "they could NOT be saved — see the log")
        log.warning("project %s (%s): the hub's newer version replaced changes made "
                    "here offline (differs in: %s); %s", p.id, p.name, ", ".join(lost),
                    where)
        name = f"The {LAB_LABEL}" if lab else f"Project “{p.name}”"
        self.notice.emit(f"{name}: the hub's newer version replaced changes "
                         f"made here offline ({', '.join(lost)}); {where}.")

    def _apply_tombstone(self, record) -> None:
        mgr = self._project_mgr
        if mgr is None:
            return
        pid = str(record.get("id") or "")
        copy = mgr.hub_copy(pid)
        was_active = copy is not None and mgr.active is copy
        mgr.apply_hub_record(record)
        if copy is None:
            return
        if mgr.hub_copy(pid) is copy:            # kept: it holds unsent offline edits
            if pid in self._told_kept:           # (every snapshot repeats the tombstone)
                return
            self._told_kept.add(pid)
            log.warning("project %s (%s) was deleted on the hub; this copy has changes "
                        "made offline that no hub received, so it is kept (offline) at %s",
                        pid, copy.name, copy.path)
            if is_reserved_project_id(pid):      # the Lab: no Remove here, its folder
                self.notice.emit(                # is named instead
                    f"The {LAB_LABEL} was deleted on the hub — this copy has changes "
                    f"made offline and is kept at {copy.path}.")
                return
            self.notice.emit(f"Project “{copy.name}” was deleted on the hub — this copy "
                             "has changes made offline and is kept here (⌫ Remove hides it).")
        elif was_active:
            log.warning("project %s (%s) was deleted on the hub; its folder is kept at %s",
                        pid, copy.name, copy.path)
            self.notice.emit(f"Project “{copy.name}” was deleted on the hub — its folder "
                             f"is kept at {copy.path}")
        else:
            log.info("project %s (%s) was deleted on the hub; its folder is kept at %s",
                     pid, copy.name, copy.path)

    # -- docs collab relay (role-independent; opt-in per DocView) ------------
    # The hub treats THIS APP as ONE member per doc (one Docs.Session stream), so a
    # second LOCAL view of the same doc (e.g. a popped-out window) can't be seeded by
    # the hub, and the hub never echoes our own edits back to our other views. The
    # controller therefore keeps a list of local bridges per doc and fans edits out
    # to the local peers itself, seeding a newcomer from an existing one.
    # Compactions (a view's periodic full-state checkpoint) go up only while the doc
    # has ONE local view: the hub drops every log entry the compacting member authored
    # (its full state contains them), which holds only if that member is a single Yjs
    # doc. With two local views, one view's checkpoint can lack the other's in-flight
    # incrementals, so the hub would trim edits it never saw. Such a compaction is
    # dropped outright (no hub send, no local fan-out: the local peers already converge
    # through the incrementals). While a doc is popped out it therefore gets no
    # checkpoints and its hub log just grows, as it did before compaction existed;
    # nothing is lost, and checkpoints resume once a single view remains.
    def doc_open(self, doc_id: str, bridge) -> None:
        lst = self._doc_bridges.setdefault(doc_id, [])
        if bridge in lst:
            return
        first = not lst
        lst.append(bridge)
        if first:
            if self._docsync is not None:        # first local view → join the hub room;
                self._docsync.join(doc_id, actor=self._collab_actor or self._aid)
            # the hub's DocSeed → _on_doc_seed_gui → collabSeed reaches this bridge.
        else:
            # a 2nd+ local view: seed it from an existing local peer (start empty, then
            # have a peer dump its full Yjs state — routed here by doc_send_update).
            actor = self._collab_actor or self._aid
            bridge.collabSeed.emit(False, "", actor)
            for peer in lst:
                if peer is not bridge:
                    peer.collabRequestState.emit()
                    break

    def doc_close(self, doc_id: str, bridge) -> None:
        lst = self._doc_bridges.get(doc_id)
        if not lst or bridge not in lst:
            return
        lst.remove(bridge)
        if not lst:                              # last local view → leave the hub room
            self._doc_bridges.pop(doc_id, None)
            if self._docsync is not None:
                self._docsync.leave(doc_id)

    def doc_send_update(self, doc_id: str, update_b64: str,
                        compaction: bool = False, sender=None) -> None:
        if compaction and len(self._doc_bridges.get(doc_id, [])) != 1:
            return                               # >1 local view: unsafe to trim (above)
        if self._docsync is not None:
            self._docsync.send_update(doc_id, update_b64, compaction)
        self._emit_to_bridges(                   # local fan-out (hub won't echo to us)
            doc_id, lambda b: b.collabUpdate.emit(update_b64), exclude=sender)

    def doc_send_awareness(self, doc_id: str, state_b64: str, sender=None) -> None:
        if self._docsync is not None:
            self._docsync.send_awareness(doc_id, state_b64)
        self._emit_to_bridges(
            doc_id, lambda b: b.collabAwareness.emit(state_b64), exclude=sender)

    def doc_send_snapshot(self, doc_id: str, text: str) -> None:
        if self._docsync is not None:
            self._docsync.send_snapshot(doc_id, text)

    def _emit_to_bridges(self, doc_id: str, fn, exclude=None) -> None:
        """Call fn(bridge) for each bridge on doc_id (except `exclude`), dropping any
        that have been deleted (a popped-out window closed mid-session)."""
        for b in list(self._doc_bridges.get(doc_id, [])):
            if b is exclude:
                continue
            try:
                fn(b)
            except RuntimeError:                 # underlying QObject gone
                self.doc_close(doc_id, b)

    def _on_doc_seed_gui(self, doc_id, should_seed, text) -> None:
        # the actor label for THIS client's own cursor (the seed itself is anonymous)
        actor = self._collab_actor or self._aid
        self._emit_to_bridges(
            doc_id, lambda b: b.collabSeed.emit(should_seed, text, actor))

    def _on_doc_update_gui(self, doc_id, update_b64) -> None:
        self._emit_to_bridges(doc_id, lambda b: b.collabUpdate.emit(update_b64))

    def _on_doc_awareness_gui(self, doc_id, state_b64) -> None:
        self._emit_to_bridges(doc_id, lambda b: b.collabAwareness.emit(state_b64))

    def _on_doc_presence_gui(self, doc_id, actors) -> None:
        import json
        payload = json.dumps(list(actors))
        self._emit_to_bridges(doc_id, lambda b: b.collabPresence.emit(payload))

    # -- agent side (GUI thread) --------------------------------------------
    # live video wire policy (§9/§9.1): documentation = JPEG, capped; raw = as-is
    _FRAME_DOC_MAX_PX = 960
    _FRAME_DOC_MIN_DT = 1.0 / 8      # ≤8 fps
    _FRAME_DOC_QUALITY = 80

    # -- interaction prompts (§7.3): the hub relay -------------------------------
    def publish_prompt(self, prompt) -> None:
        """AGENT: mirror a device prompt raised locally up to the hub so viewers can answer
        it. No-op unless we're an agent."""
        if self._agent is not None:
            from ..net.prompts import prompt_to_wire
            self._agent.publish_prompt(prompt_to_wire(prompt))

    def close_prompt(self, prompt_id, answer_text="", by="") -> None:
        """AGENT: mirror a prompt RESOLUTION up to the hub → every viewer withdraws it."""
        if self._agent is not None:
            self._agent.close_prompt(str(prompt_id), str(answer_text), str(by))

    def reissue_prompt(self, prompt_id, answer_text="", by=""):
        """AGENT: a viewer's answer to one of OUR prompts was refused (G12) → close it on the
        hub with ``answer_text`` ("refused: <reason>") and ask the same question again
        under a new hub id, so every viewer gets the card back (HubAgent.reissue_prompt).
        Returns the new hub id; None when not an agent or the prompt was never published."""
        if self._agent is None:
            return None
        return self._agent.reissue_prompt(str(prompt_id), str(answer_text), str(by))

    def respond_remote_prompt(self, prompt_id, answer, by="") -> None:
        """VIEWER: answer a hub-relayed prompt → routed to the owning agent, which resolves it
        and drives the device (first-responder-wins). The RespondPrompt Ack surfaces on
        `remote_prompt_answer_acked` (never blocking the GUI — the RPC runs on the watch
        thread); the app restores the card when the answer went nowhere. Not a viewer →
        an immediate no-Ack, so the answer is never silently lost."""
        pid = str(prompt_id)
        if self._promptwatch is None:
            self.remote_prompt_answer_acked.emit(pid, None, "not connected to the hub")
            return
        # fires on the prompt-watch thread — the app connects QueuedConnection
        self._promptwatch.respond(
            pid, answer, by,
            on_result=lambda ok, detail, pid=pid:
                self.remote_prompt_answer_acked.emit(pid, ok, detail))

    def _on_agent_prompt_response(self, prompt_id, answer, by) -> None:
        """A viewer answered one of OUR prompts (on the agent loop) → marshal to the GUI, where
        the app resolves it in the local store (→ the driver's on_response → RESPOND)."""
        self.agent_prompt_answered.emit(str(prompt_id), answer, str(by or ""))

    def _send_remote_command(self, device_uuid, sink_id, value):
        """Dashboard → set a REMOTE device's control sink over the hub (§5.3). Non-
        blocking; a failure surfaces on the status line (the sink's readback source
        is the real success signal, §7.5). No-op unless we're a viewer."""
        if self._viewer is None:
            return

        def on_result(ok, detail):           # fires on the viewer thread → status is queued
            if not ok:
                self.status.emit(f"⚠ command failed: {detail}")
        self._viewer.send_command(device_uuid, sink_id, value, on_result=on_result)

    def _send_remote_config(self, device_uuid, **kw):
        """Dashboard → configure a REMOTE device over the hub (§5.3). Non-blocking; a
        failure surfaces on the status line. `kw`: option=(key,value) | rate_hz | rename."""
        if self._viewer is None:
            return

        def on_result(ok, detail):
            if not ok:
                self.status.emit(f"⚠ configure failed: {detail}")
        self._viewer.set_config(device_uuid, on_result=on_result, **kw)

    def _on_agent_configure(self, device_uuid, action, *args, ttl=None):
        """A hub Configure for a device THIS agent owns → apply locally (§5.3). Agent
        worker thread; returns (ok, detail) for the Ack. The re-announced descriptor
        carries the new state back to the viewer. ``ttl`` (seconds left to start it)
        bounds an option change's wait on the device lane, as for a command."""
        inst = self.manager.instance_for_uuid(device_uuid)
        if inst is None:
            return False, "device not on this agent"
        if action == "option":
            return self.manager.set_option_sync(inst, args[0], args[1], ttl=ttl)
        if action == "rate":
            return self.manager.set_rate_sync(inst, args[0])
        if action == "rename":
            return self.manager.rename_sync(inst, args[0])
        return False, f"unknown configure action: {action}"

    def _on_agent_command(self, device_uuid, sink_id, value, ttl=None):
        """A hub command for a device THIS agent owns → run the local sink write
        (§5.3). Called on the agent's worker thread (off its loop), so the blocking
        device write is safe here; returns (ok, detail) for the Ack. ``ttl`` is what is
        left of the command's time to live: the device lane does not start the write
        after it ('expired, not applied'). The device's readback source captures the
        actual effect (§7.5)."""
        inst = self.manager.instance_for_uuid(device_uuid)
        if inst is None:
            return False, "device not on this agent"
        return self.manager.write_sync(inst, sink_id, value, ttl=ttl)

    def _feed_agent(self, batch) -> None:
        if self._agent is None:
            return
        out = []
        for r in batch:
            v = r.value
            if hasattr(v, "isNull") and hasattr(v, "save"):     # a QImage frame
                fr = self._encode_frame_reading(r)
                if fr is not None:                              # demanded + enabled
                    out.append(fr)
                continue           # image readings NEVER pass through raw: an un-
                #                    encoded QImage serialized as an empty payload
                #                    and landed on viewers as a NaN scalar
            out.append(r)
        if out:
            self._agent.feed(out)

    def _encode_frame_reading(self, r):
        """QImage Reading → FramePayload Reading per the camera's hub-video mode
        (0 off / 1 documentation / 2 raw), only while a viewer holds a WatchFrames
        ref (the hub's demand signal). Runs on the agent's conflating worker lane."""
        ref = (r.device, r.source)             # r.device is the data-plane uuid
        if ref not in self._agent.demanded_frames:
            return None
        mode = 0
        for dev in self.manager.active_devices():
            if getattr(dev, "data_id", None) == r.device:
                mode = int(getattr(dev, "hub_video_mode", 0))
                break
        if mode == 0:
            return None
        from ..core.reading import Reading
        from ..net.convert import FramePayload
        from ..vision.ocr import qimage_to_rgb
        img = r.value
        if mode == 1:                          # documentation: cap rate + size, JPEG
            import time as _t
            now = _t.monotonic()
            last = self._frame_last.get(ref, 0.0)
            if now - last < self._FRAME_DOC_MIN_DT:
                return None
            self._frame_last[ref] = now
            if max(img.width(), img.height()) > self._FRAME_DOC_MAX_PX:
                from qtpy.QtCore import Qt
                img = img.scaled(self._FRAME_DOC_MAX_PX, self._FRAME_DOC_MAX_PX,
                                 Qt.KeepAspectRatio, Qt.FastTransformation)
            from qtpy.QtCore import QBuffer, QByteArray
            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(QBuffer.WriteOnly)
            if not img.save(buf, "JPG", self._FRAME_DOC_QUALITY):
                return None
            fp = FramePayload(bytes(ba.data()), "jpeg", img.width(), img.height())
        else:                                  # raw (§9.1): bit-exact, native rate
            arr = qimage_to_rgb(img)           # contiguous (H, W, 3) uint8
            fp = FramePayload(arr.tobytes(), "rgb888",
                              arr.shape[1], arr.shape[0])
        return Reading(r.device, r.source, r.t, fp, r.status)

    def _on_active_changed(self) -> None:
        self._update_local()
        self._advertise_devices()

    def _on_available_changed(self) -> None:
        self._advertise_devices()

    def _advertise_devices(self) -> None:
        """Publish our devices to the hub: ACTIVE always, plus AVAILABLE ones when
        sharing is on (opt-out, default on). One call carries the whole picture.
        Coalesced to one push per event-loop turn — a session restore emits
        active_changed ~3× per device, which used to mean ~15 redundant full-catalog
        pushes to the hub during one project load."""
        if self._agent is None:
            return
        t = getattr(self, "_advertise_timer", None)
        if t is None:
            from qtpy.QtCore import QTimer
            t = self._advertise_timer = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(0)
            t.timeout.connect(self._advertise_now)
        t.start()

    def _advertise_now(self) -> None:
        if self._agent is None:                # disconnected while the push was pending
            return
        avail = self._shared_available() if self._share_devices else []
        self._agent.set_devices(self.manager.active_descriptors(), available=avail)

    def _shared_available(self) -> list:
        """The AVAILABLE devices other clients are offered: every one this bench
        found, except the simulated ones (``core.device.is_simulated``) — every bench
        ships those, so advertising them only cluttered everyone's Devices window. A
        sim this bench ADDED is active and still published (``active_descriptors``),
        so others see and use what it really runs."""
        from ..core.device import is_simulated
        return [d for d in self.manager.available_descriptors() if not is_simulated(d)]

    # -- remote device addition (opt-out advertise + add another client's device) --
    @property
    def share_devices(self) -> bool:
        return self._share_devices

    def set_share_devices(self, on: bool) -> None:
        """Toggle advertising our available devices to other clients (default on).
        Turning off retires them from the hub immediately."""
        self._share_devices = bool(on)
        self._advertise_devices()

    def remote_available(self) -> dict:
        """{agent_id: [display DeviceDescriptor]} — other clients' addable devices."""
        return {aid: list(devs.values())
                for aid, devs in self._remote_available.items()}

    def request_add_remote(self, agent_id: str, instance_id: str) -> None:
        """Devices menu → ask a client (by agent_id) to onboard one of its available
        devices. Non-blocking; the result shows on the status line and the device
        then appears as an active remote device."""
        if self._viewer is None:
            return
        key = (str(agent_id), str(instance_id))
        self._requested_adds.add(key)            # → remote_device_added when it is active

        def on_result(ok, detail):               # (the viewer's loop thread)
            self.status.emit("✓ device added" if ok else f"⚠ add failed: {detail}")
            if not ok:
                self._add_refused.emit(*key)
        self._viewer.add_remote_device(agent_id, instance_id, on_result=on_result)

    def _forget_requested_add(self, agent_id: str, instance_id: str) -> None:
        """A refused add is no request any more: the device turning up active later
        (its own bench onboarding it) must not curate it here."""
        self._requested_adds.discard((agent_id, instance_id))

    def _on_agent_add_device(self, instance_id):
        """Another client asked us to onboard one of OUR available devices → marshal
        the add to the GUI thread (manager.add mutates + spawns threads). The Ack is
        'accepted'; the device re-announces as active once onboarded (the readback)."""
        avail = {d.instance_id for d in self._shared_available()}   # what we offer
        if instance_id not in avail:
            if self.manager.is_active(instance_id):
                return True, "already added"
            return False, "no such available device"
        self._do_add.emit(instance_id)          # → _gui_add_device on the GUI thread
        return True, ""

    def _gui_add_device(self, instance_id: str) -> None:
        self.manager.add(instance_id, user=True)

    def active_remote(self) -> dict:
        """{agent_id: [(uuid, display DeviceDescriptor)]} — active devices we onboarded
        from other clients over the hub (the removable ones)."""
        out: dict = {}
        for uuid, (aid, desc) in self._remote_active.items():
            out.setdefault(aid, []).append((uuid, desc))
        return out

    def request_remove_remote(self, device_uuid: str) -> None:
        """Devices menu → ask the owning client (by uuid) to retire an active remote
        device (the reverse of request_add_remote). Non-blocking; the result shows on the
        status line and the device then drops from the catalog on every viewer."""
        if self._viewer is None:
            return

        def on_result(ok, detail):
            self.status.emit("✓ device removed" if ok else f"⚠ remove failed: {detail}")
        self._viewer.remove_remote_device(device_uuid, on_result=on_result)

    def _on_agent_remove_device(self, instance_id):
        """Another client asked us to retire one of OUR active devices → marshal the
        remove to the GUI thread (manager.remove mutates + spawns threads). The device
        then retires from the hub and greys out on every viewer. Reverse of add."""
        if not self.manager.is_active(instance_id):
            return True, "already removed"
        self._do_remove.emit(instance_id)       # → _gui_remove_device on the GUI thread
        return True, ""

    def _gui_remove_device(self, instance_id: str) -> None:
        self.manager.remove(instance_id)

    def _update_local(self) -> None:
        self._local = self.dashboard.local_uuids()

    def _recompute_frame_wants(self, *_):
        """The demand side of live video (§9): watch exactly the REMOTE cameras
        currently routed to a local panel. Runs on every ports/routes change;
        set_frame_refs no-ops when the set is unchanged."""
        if self._viewer is None:
            return
        refs = set()
        for key, sinks in self.dashboard._routes.items():
            if not sinks:
                continue
            sp = self.dashboard._sources.get(key)
            if sp is not None and sp.dtype == "image" and sp.kind == "remote":
                refs.add(tuple(key.split("/", 1)))
        self._viewer.set_frame_refs(refs)

    # -- viewer side ---------------------------------------------------------
    def _on_readings_net(self, readings) -> None:
        # worker thread; engine.publish is thread-safe (deque append)
        from ..net.convert import FramePayload
        local = self._local
        for r in readings:
            if r.device in local:               # skip our own devices echoed back
                continue
            if isinstance(r.value, FramePayload):
                img = self._decode_frame(r.value)
                if img is None:
                    continue
                from ..core.reading import Reading
                r = Reading(r.device, r.source, r.t, img, r.status,
                            origin=r.origin)        # still hub data: never synced
            self.engine.publish(r)

    @staticmethod
    def _decode_frame(fp):
        """FramePayload → QImage (viewer worker thread; QImage is GUI-safe to
        construct off-thread — panels receive it via the normal engine drain)."""
        from qtpy.QtGui import QImage
        try:
            if fp.encoding == "jpeg":
                img = QImage.fromData(fp.data, "JPG")
                return None if img.isNull() else img
            if fp.encoding == "rgb888":
                if len(fp.data) != fp.width * fp.height * 3:
                    return None            # QImage would happily WRAP an under-
                #                            sized buffer and read past it —
                #                            validate before constructing
                img = QImage(fp.data, fp.width, fp.height,
                             fp.width * 3, QImage.Format.Format_RGB888)
                return None if img.isNull() else img.copy()   # detach from bytes
        except Exception:                       # noqa: BLE001 — a bad frame is
            pass                                # dropped, never a crash
        return None

    def _on_catalog_gui(self, etype, dev) -> None:
        if dev.uuid in self.dashboard.local_uuids():
            return                              # never inject our own as 'remote'
        if dev.available:                       # discovered-but-not-added → Devices menu
            self._on_remote_available(etype, dev)
            return
        if etype in ("ADDED", "UPDATED"):
            sources = [(s.id, s.name,
                        convert._DTYPE_FROM_PROTO.get(s.dtype, "float"), s.unit)
                       for s in dev.sources]
            sinks = [convert.sink_from_proto(sk) for sk in dev.sinks]   # control §5.3
            options = [convert.option_from_proto(o) for o in dev.options]  # configure
            self.dashboard.add_remote_device(
                dev.uuid, dev.name, sources, sinks, options, online=dev.online,
                driver=dev.driver, instance_id=dev.instance_id,
                hardware_id=dev.hardware_id, agent_id=dev.agent_id)
            self._remote_active[dev.uuid] = (dev.agent_id or "?",
                                             self._display_descriptor(dev))
            self._note_version(dev)
            self.remote_available_changed.emit()   # refresh the Devices panel's remote list
            requested = (dev.agent_id or "?", dev.instance_id)
            if requested in self._requested_adds:  # the device WE asked for is active:
                self._requested_adds.discard(requested)   # its ports exist now →
                self.remote_device_added.emit(dev.uuid)   # the app curates it
        elif etype == "REMOVED":
            self.dashboard.set_remote_offline(dev.uuid)
            if self._remote_active.pop(dev.uuid, None) is not None:
                self.remote_available_changed.emit()

    def _on_remote_available(self, etype, dev) -> None:
        """Another client's AVAILABLE device (addable) → the Devices-menu store."""
        if dev.agent_id and dev.agent_id == self._aid:
            return                              # our own available devices aren't 'remote'
        agent = dev.agent_id or "?"
        if etype == "REMOVED":
            devs = self._remote_available.get(agent)
            if devs is not None:
                devs.pop(dev.instance_id, None)
                if not devs:
                    self._remote_available.pop(agent, None)
        else:
            self._remote_available.setdefault(agent, {})[dev.instance_id] = \
                self._display_descriptor(dev)
            self._note_version(dev)
        self.remote_available_changed.emit()

    def _note_version(self, dev) -> None:
        """A PC says its version with each of its devices. One that is off now has said what
        it had then; but it may have been updated since, and its last commit tells as much."""
        pc = (dev.agent_id or "").partition("@")[2]
        if pc and dev.software_version and dev.online and dev.agent_id != self._aid:
            self._versions[pc] = dev.software_version

    def versions(self) -> dict:
        """{PC: the ferroDAC version it runs} of the other PCs this hub has named since we are
        connected (a copy)."""
        return dict(self._versions)

    @staticmethod
    def _display_descriptor(dev):
        """A minimal app DeviceDescriptor for the Devices-menu card (DeviceCard reads
        name/driver/interface.kind/status/sources/… — not the full device)."""
        from ..core.device import DeviceDescriptor, Interface, Status
        return DeviceDescriptor(
            instance_id=dev.instance_id, driver=dev.driver, name=dev.name,
            interface=Interface(kind="hub"), status=Status.DISCOVERED,
            hardware_id=dev.hardware_id or None, firmware=dev.firmware or None,
            sources=list(dev.sources))          # DeviceCard uses len() only

    def _state_cb(self, role):
        """Per-role gRPC state callback (fires on a worker thread). Surfaces the
        status line AND the REAL aggregate link state — so the UI reflects the
        actual connection, not the optimistic 'we started a thread' assumption."""
        def cb(connected, detail):
            self.status.emit(f"Cloud {role}: {detail}")
            self._link[role] = bool(connected)
            self.link_state.emit(self._overall_link(), detail)
        return cb

    def _overall_link(self) -> str:
        # only the PRIMARY roles the user connected as define the link (agent/viewer);
        # the always-on tag/project/doc channels don't gate the button.
        primary = [self._link[r] for r in ("agent", "viewer") if r in self._link]
        if not primary:
            return "connecting"                # started, no primary role has reported yet
        return "connected" if any(primary) else "error"


class ConnectHubDialog(QDialog):
    """host:port + which role(s). Result via `values()`; `disconnect_requested`
    is True if the user hit Disconnect."""

    def __init__(self, addr="localhost:50051", as_agent=True, as_viewer=True,
                 connected=False, parent=None):
        super().__init__(parent)
        self.setWindowTitle("ferroDAC Cloud")
        self.setMinimumWidth(340)
        self.disconnect_requested = False
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self._addr = QLineEdit(addr)
        self._addr.setPlaceholderText("host:port  (e.g. 10.0.0.5:50051)")
        form.addRow("Cloud address", self._addr)
        self._agent = QCheckBox("Publish my devices (agent)")
        self._agent.setChecked(as_agent)
        self._viewer = QCheckBox("Show the hub's devices (viewer)")
        self._viewer.setChecked(as_viewer)
        lay.addLayout(form)
        lay.addWidget(self._agent)
        lay.addWidget(self._viewer)
        hint = QLabel("The lab machine acts as the agent; anyone else connects "
                      "as a viewer. You can be both.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#7f8a99; font-size:11px;")
        lay.addWidget(hint)

        bb = QDialogButtonBox()
        bb.addButton("Connect", QDialogButtonBox.AcceptRole)
        if connected:
            disc = bb.addButton("Disconnect", QDialogButtonBox.DestructiveRole)
            disc.clicked.connect(self._on_disconnect)
        bb.addButton(QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _on_disconnect(self):
        self.disconnect_requested = True
        self.accept()

    def values(self) -> tuple:
        return (self._addr.text().strip(),
                self._agent.isChecked(), self._viewer.isChecked())
