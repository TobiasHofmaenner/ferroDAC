"""The dashboard workspace + the routing graph (a patch bay).

WorkspaceArea is a nested QMainWindow whose dock widgets are the user's panels.

Dashboard is the **router**. Everything is a port:
  - **Sources** (produce data): device data-outputs + virtual inputs (sliders…).
  - **Sinks** (consume data): device control-inputs + virtual displays (charts…).
A Source may be routed to any **datatype-compatible** Sink. Device control sinks
are single-bind; display sinks accept many. Device-source → device-sink is raw
passthrough (transforms come with the scripting layer).

Data flow is uniform: every source emits Readings into the engine; display sinks
subscribe and render their routed sources; the router (an engine sink) writes
routed source values to device sinks. Only a reading fit to drive a control (good
status, not None, finite) is written; an invalid one leaves the routed sinks holding
their last value (_write_routed). A remote (hub) sink gets the canonical value for its
kind before anything goes on the wire (send_remote).

Derived (processor) control is LIVE-ONLY. A processor output drives its routed device
sinks only when the processor's input came from the live engine (or from a derived
reading that did, down a chain) and the timeline still follows live when the result
is applied on the GUI thread. A parked or playing replay, a scrub and the go-live
re-stream all feed processors recorded history through the playback bus: their
outputs are published for display and analysis but never written to hardware, so the
routed sinks hold their last value (_apply_derived, logged once per pause). Raw and
manual routes are not affected.
"""

from __future__ import annotations

import contextlib
import copy
import itertools
import logging
import socket
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

from concurrent.futures import ThreadPoolExecutor

from qtpy.QtCore import QByteArray, QEvent, QObject, Qt, QTimer, Signal
from qtpy.QtWidgets import (QApplication, QDockWidget, QFrame, QLabel, QMainWindow,
                            QToolButton, QVBoxLayout, QWidget)

from ..core import devicenames, panelorder, units
from ..core.device import Sink, SinkKind
from ..core.errors import report
from ..core.markers import MarkerModel, SessionClock
from ..core.reading import Reading, status_text
from ..core.sharedstate.ids import is_unique, unique_id
from ..core.sinkvalue import SinkValueError, coerce_sink_value, is_control_value
from ..core.sourceid import compose_label, label_tail
from ..analysis import PROCESSOR_TYPES
from ..vision import CVRunner, Detector
from ..vision.detector import CONFIG_FIELDS
from ._common import (EXPORT_THEME_DEFAULT, export_theme, project_colors,
                      set_project_colors)
from .arrangement import programmatic
from .widget import register_widget
from .panels import (PANEL_TYPES, ExportConfigDialog, LiveDrawGovernor, Panel,
                     PanelConfigDialog)

_SINK_DTYPE = {
    SinkKind.SETPOINT: "float",
    SinkKind.TOGGLE: "bool",
    SinkKind.ENUM: "enum",
    SinkKind.ACTION: "action",
}
# the inverse, for a remote sink whose app Sink schema is unknown (send_remote)
_KIND_FOR_DTYPE = {dt: kind for kind, dt in _SINK_DTYPE.items()}

log = logging.getLogger("ferrodac.workspace")


def _new_id(prefix: str) -> str:
    """The id of a panel, detector or processor somebody makes here: like no other, on
    any computer. (Up to 1.4.6 each computer counted: two that worked on one layout both
    made a "chart-3", and a merge had to guess whether that was one chart or two. Such
    ids stay as they are for ever.) What a user reads is counted: ``_next_title``."""
    return unique_id(prefix, uuid4().hex)


@dataclass(frozen=True)
class _LiveDerivedReading(Reading):
    """A processor output computed from LIVE input. It rides the playback bus like
    any derived reading; the marker type carries the live origin to a chained
    processor fed from that bus (_feed_processors), so the chain's output may drive
    control too. No new fields."""


# --------------------------------------------------------------------------- #
#  Ports
# --------------------------------------------------------------------------- #
# the kinds of source a device produces: here, on the hub, or recorded earlier. Any
# other kind (an input, a detector, a processor output) belongs to its panel or node
DEVICE_KINDS = ("device", "remote", "historic")
# key prefixes that are no device id: what an input panel or a CV detector recorded is
# a "historic" source too once its panel is gone
_NO_DEVICE = ("ui", "cv")


@dataclass
class SourcePort:
    key: str
    name: str
    dtype: str
    unit: str
    origin: str          # device name, or "input"
    kind: str            # "device" | "virtual"
    panel: Any = None    # the input panel of a virtual source (a slider…)
    online: bool = True   # False = referenced-but-absent placeholder
    proc_id: str = ""    # owning processor id, for processor OUTPUT sources
    given: str = ""      # the name the device/store gave, when the project relabelled
    #                      the channel (`name` is then the relabel); "" = not relabelled
    qual: str = ""       # what tells its device from another of the same name ("COM6");
    #                      "" = the name is the device's own. In memory only, set by the
    #                      Dashboard (_sync_device_labels, DESIGN §6.2)
    identity: str = ""   # that device's full identity, for tooltips; "" without a qual

    @property
    def device_id(self) -> str:
        """The id of the device that produces it, "" when none does."""
        did = self.key.split("/", 1)[0] if self.kind in DEVICE_KINDS else ""
        return "" if did in _NO_DEVICE else did

    @property
    def label(self) -> str:
        """Device-qualified name for FLAT displays — chart legends, the Timeline,
        readouts — where the device isn't shown separately (so two devices' bare
        'Voltage' channels are told apart): 'Voltage · PSU 1', and 'Voltage · PSU 1
        (COM6)' while another device is called PSU 1 too. The Sources panel groups by
        device, so it keeps the bare `name`."""
        if self.kind in DEVICE_KINDS:
            return compose_label(self.name, self.origin, self.qual)
        return self.name

    @property
    def tail(self) -> str:
        """The end of `label` that tells same-named devices apart ("" without a
        clash): a display that shortens the label keeps it."""
        return label_tail(self.origin, self.qual) if self.kind in DEVICE_KINDS else ""

    @property
    def short_label(self) -> str:
        """The bare `name`, for a place that never names the device, unless its
        device shares its name with another one: then the `label`."""
        return self.label if self.qual else self.name

    @property
    def device_title(self) -> str:
        """What produces it, as a header says it: the device ("PSU 1", in a clash "PSU
        1 · COM6"), or an input's or a processor's own origin."""
        if self.kind in DEVICE_KINDS:
            return devicenames.device_title(self.origin, self.qual)
        return self.origin or devicenames.UNKNOWN_DEVICE


@dataclass
class SourceGroup:
    """The ports one device, input or processor produces, under one header."""
    id: str              # "device:<device id>", else the origin: two devices of one name
    #                      are two groups
    lead: SourcePort     # the port that names the group (a live one, if there is one)
    ports: list

    @property
    def title(self) -> str:
        return self.lead.device_title


def source_groups(ports: Iterable[SourcePort]) -> list[SourceGroup]:
    """``ports`` grouped by what produces them, for the Sources panel and the Curate
    dialog: a device by its id (never its name, which another one may carry), anything
    else by its origin. In the order the ports come in; same-named devices stand
    together, COM6 before COM10."""
    by_id: dict[str, list] = {}
    for p in ports:
        did = p.device_id
        gid = f"device:{did}" if did else p.origin or devicenames.UNKNOWN_DEVICE
        by_id.setdefault(gid, []).append(p)
    out = [SourceGroup(gid, next((p for p in ps if p.kind in ("device", "remote")),
                                 next((p for p in ps if p.origin), ps[0])), ps)
           for gid, ps in by_id.items()]
    first: dict[str, int] = {}
    for i, g in enumerate(out):
        first.setdefault(g.lead.origin, i)
    out.sort(key=lambda g: (first[g.lead.origin], devicenames.natural_key(g.lead.qual)))
    return out


@dataclass
class SinkPort:
    key: str
    name: str
    dtype: str           # float / bool / enum / action / numeric
    unit: str
    origin: str          # device name, or "display"
    kind: str            # "device" | "display"
    accepts: frozenset = field(default_factory=frozenset)
    single_bind: bool = False
    device_id: str = ""
    sink_id: str = ""
    panel: Any = None    # the display panel of a display sink
    smin: float = 0.0
    smax: float = 1.0
    online: bool = True   # False = referenced-but-absent placeholder
    remote: bool = False  # True = a hub device's sink; writes go via SendCommand (§5.3)
    qual: str = ""        # as SourcePort.qual, for a device's sink

    @property
    def label(self) -> str:
        """The sink as a list of all sinks names it. A device's sink always names its
        device ('Setpoint · TPG 256 A'), clash or not: a slider routed to the wrong
        instrument's setpoint writes to it."""
        if self.kind == "device":
            return compose_label(self.name, self.origin, self.qual)
        return self.name


# --------------------------------------------------------------------------- #
#  Workspace area (dockable panels)
# --------------------------------------------------------------------------- #
# Docks never float (user request 2026-12-15). A panel dragged out of the window and
# left there became a separate top-level window that a saved layout could not bring
# back reliably and that fought full screen. In Edit layout a dock moves, tabs and
# closes inside its own window, nothing else: without DockWidgetFloatable Qt shows no
# float button, ignores a title-bar double-click and puts a dock dropped outside the
# window back where it came from. The main window's own docks follow the same rule.
DOCK_EDITABLE = (QDockWidget.DockWidgetFeature.DockWidgetMovable
                 | QDockWidget.DockWidgetFeature.DockWidgetClosable)


def redock_floating(win: QMainWindow,
                    home: Callable[[QDockWidget], Qt.DockWidgetArea] | None = None,
                    ) -> list[str]:
    """Put every floating dock of ``win`` back into ``win``; returns the titles of
    the docks it re-docked, in no particular order.

    Docks cannot float any more, but a state saved before that (an old working
    session, a named layout, one from a colleague) can still restore a dock as a
    floating window. ``setFloating(False)`` returns it to the dock area it last sat
    in; a dock that never had one first goes to ``home(dock)`` (default: the top
    area). A dock stranded mid-drag (its mouse grab lost, see Dashboard.redock_strays)
    is fine too: setFloating(False) ends that drag and Qt puts the dock back where
    the drag started. The dock and its widget are kept, nothing is removed. Only
    ``win``'s own docks are touched; a nested area (a group box's) repairs its own."""
    fixed = []
    for dock in win.findChildren(QDockWidget):
        if dock.parentWidget() is not win or not dock.isFloating():
            continue
        if win.dockWidgetArea(dock) == Qt.DockWidgetArea.NoDockWidgetArea:
            win.addDockWidget(home(dock) if home is not None
                              else Qt.DockWidgetArea.TopDockWidgetArea, dock)
        dock.setFloating(False)
        fixed.append(dock.windowTitle() or dock.objectName())
    return fixed


# Titles re-docked while a redock_batch() is open (GUI thread only), else None.
_redock_batch: list[str] | None = None


@contextmanager
def redock_batch(occasion: str) -> Iterator[None]:
    """Report every dock re-docked inside the block (note_redocked: by a restoreState
    of a group box, the workspace or the main window, or by a stray sweep) as ONE log
    line naming ``occasion``, e.g. the layout being loaded. A nested batch joins the
    outer one."""
    global _redock_batch
    if _redock_batch is not None:
        yield
        return
    _redock_batch = []
    try:
        yield
    finally:
        fixed, _redock_batch = _redock_batch, None
        _log_redocked(fixed, occasion)


def note_redocked(fixed: list[str], occasion: str) -> None:
    """Log the titles of docks just re-docked: into the open redock_batch, if there
    is one, else as a line of its own."""
    if _redock_batch is not None:
        _redock_batch.extend(fixed)
    else:
        _log_redocked(fixed, occasion)


def _log_redocked(fixed: list[str], occasion: str) -> None:
    if fixed:
        log.info("re-docked %d floating dock(s) %s (docks no longer float): %s",
                 len(fixed), occasion, ", ".join(sorted(fixed)))


def mouse_is_up() -> bool:
    """No mouse button is down, so no dock drag is in progress: the safety-net
    re-dock (Dashboard.redock_strays) never cuts a drag short."""
    return QApplication.mouseButtons() == Qt.MouseButton.NoButton


class _GearButton(QToolButton):
    """A small ⚙ overlay pinned to a panel's top-right corner, shown only in
    edit mode. Kept off the dock title bar so Qt's native drag-to-dock (with
    snap indicators) stays fully intact."""

    def __init__(self, panel: Panel, area: "WorkspaceArea"):
        super().__init__(panel)
        self._panel = panel
        self._area = area
        self.setText("⚙")
        self.setToolTip("Configure panel")
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setStyleSheet(
            "QToolButton{background:rgba(20,26,34,210);border:1px solid #3a4250;"
            "border-radius:4px;color:#cdd6e0;font-size:13px;padding:0 4px;}"
            "QToolButton:hover{background:rgba(46,57,74,235);border-color:#5b6675;}")
        self.clicked.connect(self._go)
        panel.installEventFilter(self)
        self._reposition()
        self.raise_()

    def _go(self) -> None:
        if self._area.on_configure is not None:
            self._area.on_configure(self._panel)

    def eventFilter(self, obj, ev):  # noqa: N802
        if obj is self._panel and ev.type() in (
            QEvent.Resize, QEvent.Show, QEvent.ChildAdded
        ):
            self._reposition()
        return False

    def _reposition(self) -> None:
        self.adjustSize()
        self.move(max(0, self._panel.width() - self.width() - 6), 6)
        self.raise_()


class PanelDock(QDockWidget):
    closed = Signal(object)

    def __init__(self, title: str, panel: Panel, parent=None):
        super().__init__(title, parent)
        self.panel = panel
        self.setWidget(panel)

    def closeEvent(self, event):  # noqa: N802
        self.closed.emit(self.panel)
        super().closeEvent(event)


class WorkspaceArea(QMainWindow):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDockNestingEnabled(True)
        self._docks: dict = {}
        self._gears: dict = {}
        self._edit = False              # start locked (presentation) mode
        self.on_configure: Any = None   # set by the Dashboard: fn(panel)

    def panel_docks(self) -> dict:
        """{panel id: dock} of the panels homed in this area."""
        return {p.panel_id: d for p, d in self._docks.items()}

    def add_panel(self, panel: Panel, title: str) -> PanelDock:
        dock = PanelDock(title, panel, self)
        dock.setObjectName(f"panel::{panel.panel_id}")   # for saveState/restoreState
        with programmatic():                     # never an arrangement gesture
            self.addDockWidget(Qt.DockWidgetArea.TopDockWidgetArea, dock)
        self._docks[panel] = dock
        gear = _GearButton(panel, self)
        gear.setVisible(self._edit)
        self._gears[panel] = gear
        self._apply(dock)
        return dock

    def remove_panel(self, panel: Panel) -> None:
        self._gears.pop(panel, None)        # child of the panel — dies with it
        dock = self._docks.pop(panel, None)
        if dock is not None:
            # removeDockWidget FIRST: setParent(None)+deleteLater alone leaves the
            # dock in this QMainWindow's dock accounting (deleteLater is async), so
            # saveState() keeps serializing it as a live dock. Even so Qt keeps a
            # PLACEHOLDER for it (flagged visible) in every later saveState() — a
            # blob names every panel ever removed from its area; the arrangement
            # tree prunes them (core.arrangement.fit, DESIGN §8.5.3).
            with programmatic():
                self.removeDockWidget(dock)
            dock.setParent(None)
            dock.deleteLater()

    def detach_panel(self, panel: Panel):
        """Take a panel's dock out of this area WITHOUT deleting it: it moves to
        another area (Dashboard.move_panel). Returns the dock, or None."""
        gear = self._gears.pop(panel, None)
        if gear is not None:
            gear.hide()
            gear.setParent(None)
            gear.deleteLater()
        dock = self._docks.pop(panel, None)
        if dock is not None:
            with programmatic():
                self.removeDockWidget(dock)      # keep saveState in sync (see remove_panel)
            dock.setParent(None)
        return dock

    def adopt_dock(self, dock: PanelDock, panel: Panel) -> None:
        """Home a dock detached from another area here."""
        with programmatic():
            self.addDockWidget(Qt.DockWidgetArea.TopDockWidgetArea, dock)
        self._docks[panel] = dock
        gear = _GearButton(panel, self)
        gear.setVisible(self._edit)
        self._gears[panel] = gear
        self._apply(dock)
        dock.show()                              # removeDockWidget had hidden it

    def set_panel_title(self, panel: Panel, title: str) -> None:
        dock = self._docks.get(panel)
        if dock is not None:
            dock.setWindowTitle(title)

    def set_edit_mode(self, on: bool) -> None:
        self._edit = on
        for gear in self._gears.values():
            gear.setVisible(on)
            if on:
                gear._reposition()
        for dock in self._docks.values():
            self._apply(dock)

    def restoreState(self, state, version: int | None = 0) -> bool:  # noqa: N802
        """QMainWindow.restoreState, then any panel the state brought back as a
        floating window is docked again (redock_floating), content intact."""
        with programmatic():
            ok = super().restoreState(state, version or 0)
            note_redocked(redock_floating(self), "on restore")
        return ok

    def _apply(self, dock: PanelDock) -> None:
        if self._edit:
            dock.setFeatures(DOCK_EDITABLE)         # move/tab/close; never float
            dock.setTitleBarWidget(None)            # native bar → native dragging
        else:
            dock.setFeatures(QDockWidget.DockWidgetFeature.NoDockWidgetFeatures)
            bar = QWidget()
            bar.setFixedHeight(0)
            dock.setTitleBarWidget(bar)


@register_widget("Group box")
class GroupPanel(Panel):
    """A group box: a nested workspace area, so the panels placed in it move and
    resize as one with the group (user request 2026-12-01). It carries no data
    port. Its children are ordinary Dashboard panels homed in ``self.area``
    (Dashboard.add_panel(group=) / move_panel); groups do not nest."""

    kind = "group"
    label = "Group box"
    routable = False

    def __init__(self, parent=None):
        super().__init__(parent)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        frame = QFrame()
        frame.setObjectName("GroupBox")
        frame.setStyleSheet("#GroupBox { border:1px solid #2c333d; border-radius:8px; }")
        lay = QVBoxLayout(frame)
        lay.setContentsMargins(6, 4, 6, 6)
        lay.setSpacing(2)
        self._head = QLabel("")                  # the title in locked mode (dock
        self._head.setStyleSheet(                # title bars are hidden then)
            "color:#8b95a3; font-size:11px; font-weight:700; letter-spacing:0.5px;")
        self.area = WorkspaceArea(frame)
        self.area.setWindowFlags(Qt.WindowType.Widget)   # a QMainWindow as a child
        lay.addWidget(self._head)
        lay.addWidget(self.area, 1)
        outer.addWidget(frame)

    def set_display_name(self, name):
        super().set_display_name(name)
        self._head.setText((name or "").upper())

    def set_edit_mode(self, on: bool) -> None:
        """Edit mode shows the native dock titles (this group's too), so the head
        label steps back; the inner area follows the outer one."""
        self._head.setVisible(not on)
        self.area.set_edit_mode(on)

    def state(self):
        return {"dock": bytes(self.area.saveState().toBase64().data()).decode("ascii")}

    def set_state(self, state):
        blob = (state or {}).get("dock")
        if blob:
            self.area.restoreState(QByteArray.fromBase64(str(blob).encode("ascii")))


# --------------------------------------------------------------------------- #
#  Dashboard / router
# --------------------------------------------------------------------------- #
# Built-in plot-export render settings (px + dpi + theme). A project default and
# per-panel overrides layer on top of this; height 0 = preserve the panel's on-screen
# aspect. "theme" (2026-12-18): Light unless a layer says "dark" — a spec stored
# before it existed has no "theme" and so exports light (_common.export_theme).
# Benches up to 1.4.4 keep the key through a load and a save (they store these
# dicts verbatim) and ignore it (they export dark); OK in their export dialog
# writes the spec without it.
EXPORT_DEFAULT = {"width": 1600, "height": 0, "dpi": 96, "theme": EXPORT_THEME_DEFAULT}
# the keys of a layout dict this build reads, or drops on purpose (the legacy
# "cursors", read into processors, and "markers", the tags layouts embedded before
# 0.47, lifted into tags.json once); any other (a later version's) is kept
_LAYOUT_KEYS = frozenset({"panels", "detectors", "processors", "routes", "default_sink",
                          "export_default", "cursors", "markers"})


class Dashboard(QObject):
    ports_changed = Signal()     # ports or routes changed (docks refresh)
    device_labels_changed = Signal()   # same-named devices are told apart differently
    # proc_id, t, out-dict, live_origin — worker → GUI
    _derived = Signal(str, float, object, bool)

    def __init__(self, area: WorkspaceArea, engine, manager, parent=None,
                 data_bus=None, historic_sources=None, is_live=None, on_display=None,
                 historic_devices=None, asset_tag=None):
        super().__init__(parent)
        self.area = area
        self.engine = engine
        # on_display(source_key, panel): a source was just routed onto a DISPLAY — the
        # app backfills the panel from that source's recorded history over the current
        # window, so a routed chart shows existing data (not just live from now, #8).
        self._on_display = on_display
        # on_route_refused(source_key, sink_key): a chart refused a dimensionally-incompatible
        # source (one axis per chart, Option B). Default = migrate it to a NEW sibling chart so
        # a restored dual-dimension layout never silently drops a source. The app may override
        # to add a user notice.
        self._on_route_refused = self._migrate_refused_route
        self._x_linking = False               # guard: a cross-panel X-link broadcast in flight
        self.on_chart_zoom = None             # app hook(panel, t0, t1): re-query on manual zoom
        # control plane (§5.3): set a REMOTE device sink / configure it over the hub.
        # app wires these to HubViewer.send_command / .set_config; None until connected.
        self.send_command = None
        self.set_config = None            # (uuid, option=(k,v)|rate_hz=|rename=) -> None
        # is_live() → are we following the live edge (vs a parked replay)? Heavy
        # processors run off the GUI thread while LIVE (so a slow analysis never
        # freezes acquisition); during a parked re-stream they run inline so the
        # replayed slice's derived outputs are complete/ordered (DESIGN §21.3).
        self._is_live = is_live or (lambda: True)
        # callable → [(key, name, unit, dtype)] of RECORDED channels, so historic
        # data has routable ports for replay even with no live device.
        self._historic_sources = historic_sources
        # what tells same-named devices apart (DESIGN §6.2): callable -> {device id:
        # its store provenance record}, and callable(descriptor) -> the asset tag in
        # this computer's journal
        self._historic_devices = historic_devices
        self._asset_tag = asset_tag
        self._bench = socket.gethostname()       # as the hub names it (hubclient's aid)
        # Display + analysis read from the replay playback bus (so they can
        # re-experience history); control writes stay on the live engine. While
        # following-now the bus is a pass-through of the engine, so this is
        # behaviour-identical to subscribing to the engine directly (DESIGN §7.4).
        self.data_bus = data_bus if data_bus is not None else engine
        self.manager = manager
        self._panels: dict = {}                 # panel_id -> Panel
        self._group_of: dict = {}               # panel_id -> id of the GroupPanel it is in
        self._edit = False                      # edit mode (mirrored into group areas)
        # ONE live redraw governor for every chart (closed loop on the engine's
        # drain-timer period): the redraw load is dashboard-wide, so is the throttle.
        self._draw_governor = LiveDrawGovernor(
            lambda: getattr(self.engine, "period_ms", None))
        self.clock = SessionClock()             # one shared time origin
        self.markers = MarkerModel(self)        # tags + record bookmarks
        # ports_changed is COALESCED: every mutation calls _emit_ports(), and the
        # signal fires once per event-loop turn (0 ms singleShot) — a project load
        # used to emit ~25× (per panel, per route, per device resolve), and each
        # emission tore down + rebuilt the Sources/Sinks docks (~50 full widget-tree
        # rebuilds per load; the dominant load cost, worst on Windows). Bulk ops
        # (import_layout/clear_layout) additionally freeze emission entirely and
        # flush once at the end.
        self._ports_timer = QTimer(self)
        self._ports_timer.setSingleShot(True)
        self._ports_timer.setInterval(0)
        self._ports_timer.timeout.connect(self.ports_changed.emit)
        self._ports_freeze = 0                  # >0 = bulk op in flight
        self._ports_dirty = False               # a frozen emission is pending
        # active_changed bursts (a restore emits ~3× per device) coalesce the same
        # way before the full port rebuild.
        self._devports_timer = QTimer(self)
        self._devports_timer.setSingleShot(True)
        self._devports_timer.setInterval(0)
        self._devports_timer.timeout.connect(self._rebuild_device_ports)
        self._source_lens = None                # active project's channel selection
        #                                         (a filter for the Sources view; None=all)
        self._display_names: dict[str, str] = {}   # the project's channel relabels
        #                                            (key -> display name; data stays keyed)
        self._sources: dict[str, SourcePort] = {}
        self._sinks: dict[str, SinkPort] = {}
        self._routes: dict[str, set] = {}        # source_key -> set(sink_key)
        self.default_sink_id = None              # default chart panel id
        self.export_default = None               # project-wide plot-export spec; None=built-in

        # CV detectors (virtual sources reading a ROI of an image sink)
        self._detectors: dict[str, Detector] = {}
        self._det_lock = threading.Lock()
        self._cv: CVRunner | None = None

        # processors: data-plane transforms (trend cursors today; gas-composition
        # analyzer next) that consume a source and publish derived sources.
        self._processors: dict = {}
        # procedure instances (DESIGN §18.4) are owned by the app's ProcedureHost, not
        # the layout: the dashboard only PROJECTS their sink ports (kind "procedure",
        # key "proc/<pid>#<sink>") and hands a route on one to the host.
        self.on_procedure_route = None           # (pid, sink, source_key | None) -> None
        self.on_layout_imported = None           # () -> None, after every import_layout
        # (why) -> None: a panel was added, removed or moved into or out of a group
        # ("") or a layout was imported ("import"): the app's arrangement engine
        # fits its intended arrangement to the panels (ui/arrangement.py)
        self.on_panels_changed = None
        self._importing = 0                      # >0 = inside import_layout
        # each group box's saved inner arrangement (its state["dock"] blob), held by
        # the import and applied once the outer arrangement has its size (bug a)
        self._pending_group_states: list = []
        # layout entries the last import_layout could NOT bring to life (an unknown
        # kind from a newer build / a missing plugin, or one that raised): kept
        # verbatim and re-exported so the next autosave doesn't drop them, plus one
        # human-readable line per problem (restore_problems())
        self._foreign_panels: list = []
        self._foreign_processors: list = []
        self._foreign_detectors: list = []
        # keys of the layout and of a known panel's state this build does not know
        # (a later version's): kept and re-exported, so this version never strips
        # them (DESIGN §8.4, §8.5.2)
        self._foreign_layout: dict = {}
        self._foreign_state: dict = {}           # panel id -> {key: value}
        # the order of the channels in each bars, 7-seg and chart panel (DESIGN §8.5.9,
        # core.panelorder): panel id -> its routed source keys in order (an absent
        # channel too: it goes to its place when it appears). Known: the panels whose
        # order somebody made (read from a file, remembered by this bench, or routed
        # here), the only ones the layout file gets an entry for. Kept: entries the
        # last import did not apply (a panel of a kind this build does not order, or
        # one it does not know, or an entry it cannot read), written back as found.
        self._orders: dict[str, list] = {}
        self._order_known: set = set()
        self._order_kept: dict = {}
        # (panel id) -> None: the user finished dragging a panel's legend (the app's
        # arrangement engine takes it, ui/arrangement.py)
        self.on_legend_moved = None
        # () -> None: the user changed what a panel's view keeps on this bench (a
        # chart's Y zoom, a waterfall's colour range): the app saves it
        self.on_view_changed = None
        self._restore_problems: list = []
        # device id -> its DeviceFacts, of every device that had a port in this session:
        # kept when it has none (Remove, until the store's record of it is read), so it
        # comes back under the port it had. Then, for the devices with a port: what
        # tells each from a same-named one, and the label each of its channels was last
        # shown under (_sync_device_labels)
        self._device_facts: dict[str, devicenames.DeviceFacts] = {}
        self._device_quals: dict[str, str] = {}
        self._shown_labels: dict[str, str] = {}
        self._remote_names: dict = {}            # uuid -> name (hub-viewer devices)
        self._remote_sinks: dict = {}            # uuid -> [app Sink] (for the control dialog)
        self._remote_options: dict = {}          # uuid -> [app Option] (for the config dialog)
        # the reading guard (_write_routed): routed source keys whose latest reading
        # could not drive a control (warned once per episode), and remote sink keys
        # whose last routed value the sink contract rejected (warned once per episode)
        self._invalid_sources: set = set()
        self._remote_rejects: set = set()
        # device instance_ids whose descriptor the last port rebuild could not build
        # (logged once per episode; see _rebuild_device_ports)
        self._port_build_failed: set = set()
        # off-GUI processor execution (§21.3): a worker pool runs process(), with
        # at-most-one-in-flight PER processor (conflate — the latest input wins so a
        # slow analysis can't back up), and results marshal to the GUI via _derived.
        self._proc_pool = ThreadPoolExecutor(max_workers=2,
                                             thread_name_prefix="fd-proc")
        self._proc_lock = threading.Lock()
        self._proc_latest: dict = {}             # proc_id -> (t, value, proc, live_origin)
        self._proc_busy: set = set()             # proc_ids with a worker running
        self._control_paused: set = set()        # derived keys whose pause was logged
        self._derived.connect(self._on_derived, Qt.QueuedConnection)

        self.area.on_configure = self._configure_panel
        # analysis (§22 steps 3+4): live raw arrives on the ENGINE bus but drives
        # processors only while FOLLOWING (a parked/playing analysis re-experiences
        # the historic slice — live data polluting it was the old _on_live's gate);
        # the playback (data) bus carries the re-stream + derived chains.
        engine.subscribe(self._on_live_data_batch)
        if self.data_bus is not self.engine:
            self.data_bus.subscribe(self._on_data_batch)
        engine.subscribe(self._on_control_batch)       # raw/manual control: always live
        manager.active_changed.connect(self._schedule_device_ports_rebuild)
        self._rebuild_device_ports()

    # -- coalesced change notification ---------------------------------------
    def _emit_ports(self) -> None:
        """Request a ports_changed. Coalesced to one real emission per event-loop
        turn; suppressed (→ flushed once) inside a freeze_ports() bulk op."""
        if self._ports_freeze:
            self._ports_dirty = True
        else:
            self._ports_timer.start()

    def freeze_ports(self):
        """Context manager: suppress ports_changed for a bulk mutation (a layout
        import / clear), emitting once on exit if anything changed."""
        from contextlib import contextmanager

        @contextmanager
        def _freeze():
            self._ports_freeze += 1
            try:
                yield
            finally:
                self._ports_freeze -= 1
                if not self._ports_freeze and self._ports_dirty:
                    self._ports_dirty = False
                    self._ports_timer.start()
        return _freeze()

    def _schedule_device_ports_rebuild(self) -> None:
        self._devports_timer.start()

    # -- introspection (replay / distribution read these) --------------------
    def source_keys(self) -> list:
        """All known source keys (device + virtual), online or placeholder."""
        return list(self._sources)

    def routed_source_keys(self) -> list:
        """The sources routed somewhere — onto a display or into a processor: the
        ones a past window is read for. The playback prefetcher backfills only
        these (DESIGN §22 I-15); an unrouted source is never drawn or processed.
        Called on the prefetch worker: the routes are copied in one step first (the
        GUI thread may add or drop one meanwhile)."""
        return [k for k, sinks in list(self._routes.items()) if sinks]

    def routes_device(self, uuid: str) -> bool:
        """Whether a route starts at a channel of the device ``uuid`` or ends at one of
        its outputs, the device here or not."""
        return any(sinks and (k.startswith(f"{uuid}/")
                              or any(s.startswith(f"{uuid}#") for s in sinks))
                   for k, sinks in self._routes.items())

    def replay_source_keys(self) -> list:
        """The sources the parked/playing re-stream must re-drive (§22 step 4 —
        replay serves ANALYSIS, not pixels): the TRACE sources (waterfall/spectrum
        displays consume replayed scans) plus the stored input of every BOUND
        processor (the pipeline re-experiences its history), in source order.
        Scalar curves are drawn from the store query by ChartFeed and only a
        processor consumes a raw historic scalar, so any other scalar re-streamed
        at full resolution would serve nobody — skipping them is what removes the
        park/scrub freeze. A processor chained onto another's DERIVED output needs
        no read of its own (derived keys are never stored): the upstream
        processor's re-streamed input regenerates it."""
        inputs = {p.input_key for p in self._processors.values() if p.input_key}
        return [k for k, p in self._sources.items()
                if getattr(p, "dtype", "") == "trace"
                or (k in inputs and not getattr(p, "proc_id", ""))]

    def is_derived_key(self, key: str) -> bool:
        """True for a processor OUTPUT source — transient readings that ride the
        playback bus (the engine only in degraded mode, where the data bus IS the
        engine; never the store). ChartFeed's playback forward delivers only these
        (+ traces) to panels."""
        p = self._sources.get(key)
        return bool(p is not None and getattr(p, "proc_id", ""))

    def source_names(self) -> dict:
        """key -> device-qualified display name, so the Timeline shows the same
        disambiguated channel names as the chart legends (not the raw IDs). DERIVED
        sources (processor outputs, proc_id set) are excluded: they aren't persisted,
        so they must not appear as historic/Timeline channels."""
        return {k: p.label for k, p in self._sources.items()
                if p.name and not getattr(p, "proc_id", "")}

    def image_sources(self) -> dict:
        """key -> display label of the ONLINE camera (image-dtype) sources —
        the snapshot targets (DESIGN §9)."""
        return {k: p.label for k, p in self._sources.items()
                if p.dtype == "image" and p.online}

    def set_time_window(self, t0: float, t1: float) -> None:
        """Push the shared timeline window [t0,t1] to time-axis panels (waterfall)
        so their Y range tracks the window (live growth / scrub). Charts ignore it."""
        for panel in self._panels.values():
            try:
                panel.set_window(t0, t1)
            except Exception:
                pass

    def panels(self) -> list:
        """The live panels (display + input), for the replay reset hook."""
        return list(self._panels.values())

    def panel(self, pid: str):
        """The live panel for an id (None if unknown)."""
        return self._panels.get(pid)

    # -- panels --------------------------------------------------------------
    def _area_for(self, pid: str) -> WorkspaceArea:
        """The workspace area a panel's dock lives in: a group's, or the top level."""
        host = self._panels.get(self._group_of.get(pid, ""))
        return host.area if isinstance(host, GroupPanel) else self.area

    def add_panel(self, kind: str, pid: str = None, title: str = None,
                  group: "str | None" = None) -> str:
        """Create a panel; ``group`` homes it in that group box (its panel id)."""
        label, cls = PANEL_TYPES[kind]
        host = self._panels.get(group) if group else None
        if group and (not isinstance(host, GroupPanel) or cls is GroupPanel):
            raise ValueError(f"cannot place {kind!r} in group {group!r}")
        if pid is None:
            pid = _new_id(f"{kind}-")
            title = title or self._next_title(label)
        title = str(title or pid)            # (a file can say 12)
        panel = cls()
        panel.panel_id = pid
        panel.set_display_name(title)        # let panels show their name (slider…)
        self._panels[pid] = panel

        if not getattr(cls, "routable", True):
            pass                                 # no data port (e.g. a document panel)
        elif getattr(cls, "is_input", False):
            key = f"ui/{pid}"
            self._sources[key] = SourcePort(
                key, panel.title, cls.source_dtype, "", "input", "virtual", panel
            )
            panel.emitted.connect(lambda val, key=key: self._on_virtual_emit(key, val))
        else:
            # display panels are fed by ChartFeed._forward (§22 step 3) — the single
            # forwarding point for the live tail + re-stream; no bus subscription here
            self._sinks[pid] = SinkPort(
                pid, panel.title, "numeric", "", "display", "display",
                accepts=getattr(cls, "accepts", frozenset({"float", "bool"})),
                single_bind=getattr(cls, "single_bind", False), panel=panel,
            )
            # A chart owns ONE dimension: mirror its adopted unit onto the SinkPort so the
            # routing menu (compatible_sinks) greys out dimensionally-incompatible sources.
            if hasattr(panel, "on_dim_changed"):
                panel.on_dim_changed = lambda u, pid=pid: self._on_chart_dim(pid, u)
            # Cross-panel X (time) link: a manual pan/zoom on one chart aligns the others,
            # and its 'A' button puts them back on X autorange.
            if hasattr(panel, "on_x_range"):
                panel.on_x_range = lambda t0, t1, p=panel: self._broadcast_x_range(p, t0, t1)
            if hasattr(panel, "on_x_autorange"):
                panel.on_x_autorange = lambda p=panel: self._broadcast_x_autorange(p)
            # Zoom re-resolves detail: a manual pan/zoom re-queries the visible sub-window
            # at pixel resolution (the app owns the store read). The X-link moves the
            # siblings to the same range, so with it on the app re-queries every
            # time-chart for it; with it off, only the chart the user moved.
            if hasattr(panel, "on_zoom"):
                panel.on_zoom = lambda t0, t1, p=panel: self._chart_zoomed(p, t0, t1)
            # Live redraws: every chart consults the one dashboard-wide governor.
            if hasattr(panel, "governor"):
                panel.governor = self._draw_governor
            if self.default_sink_id is None and kind == "chart":
                self.default_sink_id = pid

        # Contract hooks (Widget provides safe no-op defaults — no hasattr probing).
        panel.attach_session(self.clock, self.markers)
        panel.on_cursor_move = lambda cid, mz: self.update_cursor(cid, mz=mz)
        panel.set_processor_host(self.add_processor, self.remove_processor,
                                 self.processor, self.processors_for)
        panel.set_sigma_provider(getattr(self, "_sigma_provider", None))
        panel.set_gap_provider(getattr(self, "_gap_provider", None))
        panel.set_media_provider(getattr(self, "_media_provider", None))
        if hasattr(panel, "on_snapshot"):
            panel.on_snapshot = getattr(self, "_snapshot_handler", None)
        if hasattr(panel, "set_procedure_menu_provider"):     # chart menu (§18.4)
            panel.set_procedure_menu_provider(
                getattr(self, "_procedure_menu_provider", None))
        if hasattr(panel, "on_add_tag"):                      # chart menu: Add tag at …
            panel.on_add_tag = getattr(self, "_tag_handler", None)
        if hasattr(panel, "on_add_recording"):                # … and Add recording at …
            panel.on_add_recording = getattr(self, "_recording_handler", None)
        if self._ordered(panel):                  # the channels' order (§8.5.9)
            self._orders[pid] = []
            if not self._importing:               # a panel made here: its routing
                self._order_known.add(pid)        # order is this bench's making
        legend = panel.legend_item() if hasattr(panel, "legend_item") else None
        if legend is not None:                    # its place: the arrangement
            legend.on_moved = lambda pid=pid: self._legend_moved(pid)
        if isinstance(panel, Panel):              # Y zoom, colour range (this bench)
            panel.on_view_changed = self._view_changed
        if hasattr(panel, "export_item") and panel.export_item() is not None:
            # pyqtgraph's own right-click ▸ Export… draws in the chart's export theme
            from .exporttheme import follow_theme_in_export_menu
            follow_theme_in_export_menu(
                panel, lambda p=panel: export_theme(self.export_spec_for(p)))

        if isinstance(panel, GroupPanel):
            panel.area.on_configure = self._configure_panel
            panel.set_edit_mode(self._edit)
        area = host.area if isinstance(host, GroupPanel) else self.area
        if isinstance(host, GroupPanel):
            self._group_of[pid] = group
        dock = area.add_panel(panel, panel.title)
        dock.closed.connect(lambda _p, pid=pid: self.remove_panel(pid))
        self._emit_ports()
        self._panels_changed()
        return pid

    def move_panel(self, pid: str, group: "str | None") -> bool:
        """Re-home a panel into a group box (``group`` = its id) or back to the top
        level (None). Groups do not nest. Returns True when the panel moved."""
        panel = self._panels.get(pid)
        if panel is None or (group and isinstance(panel, GroupPanel)):
            return False
        host = self._panels.get(group) if group else None
        if group and not isinstance(host, GroupPanel):
            return False
        old = self._area_for(pid)
        new = host.area if isinstance(host, GroupPanel) else self.area
        if old is new:
            return False
        dock = old.detach_panel(panel)
        if dock is None:
            return False
        new.adopt_dock(dock, panel)
        if isinstance(host, GroupPanel):
            self._group_of[pid] = group
        else:
            self._group_of.pop(pid, None)
        self._panels_changed()
        return True

    def _panels_changed(self, why: str = "") -> None:
        """Tell the arrangement engine (on_panels_changed) that the panels changed;
        inside an import only once, at its end."""
        if self._importing and why != "import":
            return
        if self.on_panels_changed is not None:
            self.on_panels_changed(why)

    def group_of(self, pid: str):
        """The id of the group box a panel is in, or None."""
        return self._group_of.get(pid)

    def _next_title(self, label: str) -> str:
        """The title of a new panel until somebody names it: "Chart 3" is the third
        panel, or one more than the highest number a title has here."""
        numbers = [int(n) for p in self._panels.values()
                   for word, _, n in [p.title.rpartition(" ")]
                   if word == PANEL_TYPES[p.kind][0] and n.isdecimal()]
        return f"{label} {max([len(self._panels), *numbers]) + 1}"

    def add_first_chart(self) -> str:
        """The chart of a dashboard in which nobody has made anything yet. The app adds
        it by itself, on every computer, so it has the same id on all of them: two that
        open a new project at the same time make one empty chart, not two."""
        return self.add_panel("chart", pid="chart-1", title="Chart 1")

    def _configure_panel(self, panel: Panel) -> None:
        """Open the panel's settings dialog (the ⚙ on its title bar) and apply
        the result, propagating any new display name to the dock + patch-bay."""
        exportable = (hasattr(panel, "export_item")
                      and panel.export_item() is not None)
        fields = panel.config_fields()
        groups = [(gid, g.title) for gid, g in self._panels.items()
                  if isinstance(g, GroupPanel)]
        if groups and not isinstance(panel, GroupPanel):   # where the panel lives
            fields = fields + [("__group", "Place in", "choice",
                                self._group_of.get(panel.panel_id, ""),
                                {"options": [("", "(top level)")] + groups})]
        dlg = PanelConfigDialog(
            panel.title, fields, self.area,
            on_export=(lambda: self._configure_export(panel)) if exportable else None)
        if not dlg.exec():
            return
        values = dlg.values()
        target = values.pop("__group", None)
        panel.apply_config(values)
        pid = panel.panel_id
        if target is not None:
            self.move_panel(pid, target or None)
        self._propagate_title(panel)

    def retitle_panel(self, panel: Panel, title: str) -> None:
        """Rename ``panel`` the way its ⚙ dialog does (the local API's
        layout.rename_panel): its title, the dock / tab title and the patch-bay
        port label, then ports_changed — which the app's autosave follows, so the
        new name is saved and, in a hub project, shared."""
        panel.set_display_name(title)              # sets panel.title (persisted) + plot title
        self._propagate_title(panel)

    def _propagate_title(self, panel: Panel) -> None:
        """The display name doubles as the dock title and the port label."""
        pid = panel.panel_id
        self._area_for(pid).set_panel_title(panel, panel.title)
        if getattr(panel, "is_input", False):
            port = self._sources.get(f"ui/{pid}")
        else:
            port = self._sinks.get(pid)
        if port is not None:
            port.name = panel.title
        self._emit_ports()

    def _render_panel_preview(self, panel, spec):
        """A panel's CURRENT plot → QPixmap at the spec size and theme, for the export
        dialog's live preview. Width is capped for snappiness (it only needs to show
        aspect). It renders the LIVE chart: a light theme restyles it only for the
        synchronous render and puts everything back before returning
        (exporttheme.themed_export), so the chart on screen never changes."""
        from pyqtgraph.exporters import ImageExporter
        from qtpy.QtGui import QPixmap
        from .exporttheme import themed_export
        pi = panel.export_item() if hasattr(panel, "export_item") else None
        if pi is None:
            return None
        try:
            full = max(1, int(spec.get("width", 1600)))
            w = min(full, 900)                      # cap the preview render
            ex = ImageExporter(pi)
            ex.parameters()["width"] = w
            h = int(spec.get("height", 0))
            if h > 0:
                ex.parameters()["height"] = int(round(h * w / full))
            # the loading band is display-only: never in the preview's image
            hidden = getattr(panel, "band_hidden", None)
            with hidden() if hidden is not None else contextlib.nullcontext(), \
                    themed_export(ex, export_theme(spec)):
                img = ex.export(toBytes=True)
            return QPixmap.fromImage(img) if img is not None else None
        except Exception:                           # noqa: BLE001
            return None

    def _configure_export(self, panel) -> None:
        """Per-panel export override (the 'Export…' button in the ⚙ dialog). With
        the override unticked, the preview shows the project default (``fallback``):
        what the chart is then exported at."""
        dlg = ExportConfigDialog(
            self.export_spec_for(panel),
            lambda s: self._render_panel_preview(panel, s), self.area,
            title=f"Export · {panel.title}", overridable=True,
            overriding=getattr(panel, "export_spec", None) is not None,
            fallback=self._project_export_spec())
        if dlg.exec():
            panel.export_spec = dlg.result_spec()   # dict (override) or None (use default)

    def configure_export_default(self) -> None:
        """Edit the project-wide export default (a sample chart drives the preview)."""
        sample = next((p for p in self._panels.values()
                       if getattr(p, "plot", None) is not None), None)
        base = self._project_export_spec()
        render = (lambda s: self._render_panel_preview(sample, s)) if sample else None
        dlg = ExportConfigDialog(base, render, self.area,
                                 title="Export defaults · project", overridable=False)
        if dlg.exec():
            self.export_default = dlg.result_spec()

    def remove_panel(self, pid: str) -> None:
        panel = self._panels.get(pid)
        if panel is None:
            return
        self._foreign_state.pop(pid, None)
        self._orders.pop(pid, None)
        self._order_known.discard(pid)
        self._order_kept.pop(pid, None)
        if isinstance(panel, GroupPanel):        # its children survive at the top level
            for child in [c for c, g in self._group_of.items() if g == pid]:
                self.move_panel(child, None)
        area = self._area_for(pid)
        self._panels.pop(pid, None)
        self._group_of.pop(pid, None)
        cleanup = getattr(panel, "cleanup", None)
        if cleanup is not None:                  # drop any hosted processor
            cleanup()
        if getattr(panel, "is_input", False):
            key = f"ui/{pid}"
            self._sources.pop(key, None)
            self._routes.pop(key, None)
        else:
            self._sinks.pop(pid, None)
            for targets in self._routes.values():
                targets.discard(pid)
            for det in self.detectors_for(pid):     # drop detectors on this viewer
                self.remove_detector(det.id, _emit=False)
            if self.default_sink_id == pid:
                charts = [k for k, sp in self._sinks.items() if sp.kind == "display"]
                self.default_sink_id = charts[0] if charts else None
        area.remove_panel(panel)
        self._emit_ports()
        self._panels_changed()

    def offscreen_copy(self, panel, procs: dict):
        """A detached copy of a display panel for an off-screen render (the recording
        plot export): same class, name, settings and routed sources (in the
        original's order), the same σ / gap / media providers and markers. It is not
        docked, not a sink and not fed by the app's ChartFeed. Its processor host
        answers from `procs` (processor_copies()), so it never creates, removes or
        reads a live processor. The caller owns the copy and deletes it."""
        cp = type(panel)()
        cp.panel_id = panel.panel_id
        cp.set_display_name(panel.title)
        cp.set_processor_host(
            None, None, procs.get,
            lambda key, kind=None: [p for p in procs.values() if p.input_key == key
                                    and (kind is None or p.kind == kind)])
        st = panel.state()
        if st:
            cp.set_state(st)
        cp.set_sigma_provider(getattr(self, "_sigma_provider", None))
        cp.set_gap_provider(getattr(self, "_gap_provider", None))
        cp.set_media_provider(getattr(self, "_media_provider", None))
        cp.attach_session(self.clock, self.markers)
        for key in self.panel_source_keys(panel):
            src = self._sources.get(key)
            if src is not None:
                cp.add_source(key, src)
        if hasattr(panel, "legend_place") and hasattr(cp, "place_legend"):
            cp.place_legend(panel.legend_place())   # the legend where it is on screen
        return cp

    # -- CV detectors (virtual sources reading an image sink's ROI) ----------
    def add_detector(self, sink_key: str, name: str, roi: tuple,
                     parse_as: str = "float", on_fail: str = "nan",
                     did: str = None, **ocr) -> str:
        did = did or _new_id("det")
        sink = self._sinks.get(sink_key)
        panel = sink.panel if sink is not None else None
        det = Detector(id=did, name=name, sink_key=sink_key, roi=roi,
                       parse_as=parse_as, on_fail=on_fail, panel=panel, **ocr)
        with self._det_lock:
            self._detectors[did] = det
        key = f"cv/{did}"
        origin = f"CV · {sink.name}" if sink is not None else "CV"
        self._sources[key] = SourcePort(key, name, det.dtype, det.unit, origin, "virtual")
        self._routes.setdefault(key, set())
        self._ensure_cv()
        self._emit_ports()
        return did

    def update_detector(self, did: str, **fields) -> None:
        import dataclasses
        with self._det_lock:
            det = self._detectors.get(did)
            if det is None:
                return
            # Atomic swap, not in-place setattrs: the CV runner + OCR pool read the
            # detector attr-by-attr WITHOUT this lock, so a multi-field edit (ROI +
            # parse mode) could be observed half-applied — one reading cropped with
            # the new ROI but parsed with the old config. An in-flight read keeps
            # the OLD, self-consistent object; the next scheduled read sees the new.
            det = dataclasses.replace(det, **fields)
            self._detectors[did] = det
        sp = self._sources.get(f"cv/{did}")
        if sp is not None:
            sp.name = det.name
            sp.dtype = det.dtype
            sp.unit = det.unit
        self._emit_ports()

    def remove_detector(self, did: str, _emit: bool = True) -> None:
        with self._det_lock:
            self._detectors.pop(did, None)
        key = f"cv/{did}"
        self._sources.pop(key, None)
        self._routes.pop(key, None)
        if _emit:
            self._emit_ports()

    def zoom_to(self, t0: float, t1: float) -> None:
        """Frame every panel on the time window [t0,t1] (Zoom-to-recording /
        jump-to-tag / a bookmark / a campaign landing). Each panel maps it to its OWN
        time axis — a chart sets X, a waterfall sets Y (its X is m/z) — so we dispatch
        through zoom_time rather than blindly setting X (which jammed epoch time onto
        the waterfall's m/z). A chart frames the window EXACTLY (frame_window, no
        padding: the line reaches the plot's edges, DESIGN §22 I-15)."""
        if t1 <= t0:
            t1 = t0 + 1.0
        for p in self._panels.values():
            frame = getattr(p, "frame_window", None)
            if frame is not None:
                frame(t0, t1)
            else:
                p.zoom_time(t0, t1)

    def export_sources(self) -> dict:
        """ALL data-bearing sources (scalar + trace), routed or not — live,
        historic-local and hub — for a full-window export / recording bundle.
        {key: {name, unit, dtype}}. Names are the device-QUALIFIED labels (the
        same the chart legend shows): the bare name gave two same-model gauges
        identical CSV columns, and matching the wrong column against a curve
        read as corrupted data."""
        out = {}
        for key, sp in self._sources.items():
            if sp.dtype in ("float", "bool", "trace"):
                out[key] = {"name": sp.label, "unit": sp.unit, "dtype": sp.dtype}
        return out

    def export_watched_keys(self, keys=None) -> set:
        """The export sources an export must not silently miss while the hub cannot
        say what it holds (store.exportcheck ``watched``, DESIGN §22 I-16): of the
        sources routed onto a display or into a processor (or of `keys`, an explicit
        choice), those whose data comes from elsewhere — a hub-announced device of
        another bench, a recorded channel (the store's or the hub catalog's). Not
        this PC's own devices (their data is here), not an input or a CV detector
        (recorded here) and never a processor output (stored nowhere: no tier and no
        hub holds it). A catalog channel nothing shows is not watched either: the
        catalog lists every channel the hub ever stored, every bench's."""
        pool = self.routed_source_keys() if keys is None else list(keys)
        out = set()
        for k in pool:
            p = self._sources.get(k)
            if (p is not None and p.kind in ("remote", "historic")
                    and not getattr(p, "proc_id", "")):
                out.add(k)
        return out

    def panel_source_keys(self, panel) -> list:
        """The source keys a display panel draws: a chart's curves (in its order),
        else the sources routed into it."""
        if hasattr(panel, "curve_keys"):
            return list(panel.curve_keys())
        routed = [k for k, tg in list(self._routes.items()) if panel.panel_id in tg]
        if hasattr(panel, "source_order"):       # bars, readouts: in their order
            return panelorder.fit(panel.source_order(), routed)
        return routed

    def detectors_for(self, sink_key: str) -> list:
        with self._det_lock:
            return [d for d in self._detectors.values() if d.sink_key == sink_key]

    def detector(self, did: str):
        with self._det_lock:
            return self._detectors.get(did)

    # -- processors (data-plane transforms) ----------------------------------
    @staticmethod
    def processor_input_key(pid: str) -> str:
        return f"procin/{pid}"

    def add_processor(self, kind: str, input_key: str = None, pid: str = None,
                      **params) -> str:
        """Instantiate a registered Processor as a routable NODE: an input SINK you
        route a source into (None = created blank), and its output ports as virtual
        sources you route onward."""
        cls = PROCESSOR_TYPES[kind]
        pid = pid or _new_id(cls.id_prefix)
        proc = cls(pid, input_key, **params)
        name = self._processor_name(cls, pid)
        self._processors[pid] = proc
        # the input PORT — a sink that accepts the processor's input dtype (one source)
        in_key = self.processor_input_key(pid)
        self._sinks[in_key] = SinkPort(
            in_key, f"{name} input", cls.accepts, "", name, "processor",
            accepts=frozenset({cls.accepts}), single_bind=True, sink_id=pid)
        # the output PORTS — virtual sources, tagged with the owning processor
        for port in proc.outputs():
            sp = SourcePort(port.key, port.name, port.dtype, port.unit, name, "virtual")
            sp.proc_id = pid
            self._sources[port.key] = sp
            self._routes.setdefault(port.key, set())
        self._emit_ports()
        if input_key:                       # bound at creation → record it as a route too
            self.set_route(input_key, in_key, True)
        return pid

    def _processor_name(self, cls, pid: str) -> str:
        """What a processor's ports are listed under: "Gas composition 2". One with a
        counted id (up to 1.4.6) shows its own number, any other the first free one.
        Counted anew each time a layout opens, so nothing may refer to it."""
        taken = {s.origin for s in self._sinks.values() if s.kind == "processor"}
        own = [] if is_unique(pid) else [pid[len(cls.id_prefix):] or pid]
        return next(name for n in itertools.chain(own, itertools.count(1))
                    if (name := f"{cls.label} {n}".strip()) not in taken)

    def remove_processor(self, pid: str) -> None:
        proc = self._processors.pop(pid, None)
        if proc is None:
            return
        in_key = self.processor_input_key(pid)
        self._sinks.pop(in_key, None)
        for tg in self._routes.values():        # drop any route feeding its input
            tg.discard(in_key)
        for port in proc.outputs():
            self._sources.pop(port.key, None)
            self._routes.pop(port.key, None)
        self._emit_ports()

    def processor(self, pid: str):
        return self._processors.get(pid)

    def processors_for(self, input_key: str, kind: str = None) -> list:
        return [p for p in self._processors.values()
                if p.input_key == input_key and (kind is None or p.kind == kind)]

    def processor_copies(self) -> dict:
        """{pid: a fresh, private instance of each processor}: same kind, id, input
        and settings, built the way a layout restores one (cls(id, input,
        **state())). An off-screen re-stream (the recording plot export) runs these,
        so the live processors' state is never touched. A processor that cannot be
        rebuilt is left out (logged)."""
        out = {}
        for pid, proc in self._processors.items():
            try:
                out[pid] = type(proc)(pid, proc.input_key, **(proc.state() or {}))
            except Exception:                        # noqa: BLE001 — per processor
                log.warning("processor %r could not be copied for an off-screen "
                            "render", pid, exc_info=True)
        return out

    # -- trend cursors: thin wrappers over the processor machinery -----------
    def add_cursor(self, source_key: str, mz: float, name: str = None,
                   mode: str = "peak", width: float = 1.0, cid: str = None) -> str:
        return self.add_processor("cursor", source_key, pid=cid, mz=mz, name=name,
                                  mode=mode, width=width)

    def update_cursor(self, cid: str, **fields) -> None:
        proc = self._processors.get(cid)
        if proc is None:
            return
        proc.update(**fields)
        sp = self._sources.get(f"cur/{cid}")
        if sp is not None:
            sp.name = proc.name
        self._emit_ports()

    def remove_cursor(self, cid: str) -> None:
        self.remove_processor(cid)

    def cursors_for(self, source_key: str) -> list:
        return self.processors_for(source_key, kind="cursor")

    def cursor(self, cid: str):
        return self._processors.get(cid)

    def _snapshot_detectors(self) -> list:
        with self._det_lock:
            return list(self._detectors.values())

    def _ensure_cv(self) -> None:
        if self._cv is None:
            self._cv = CVRunner(self.engine, self._snapshot_detectors)
            self._cv.start()

    def shutdown(self) -> None:
        if self._cv is not None:
            self._cv.stop()
            self._cv.wait(2000)
            self._cv = None
        self._proc_pool.shutdown(wait=False)     # stop off-GUI processor workers

    # -- session (layout) serialization --------------------------------------
    def export_layout(self) -> dict:
        panels = []
        for pid, panel in self._panels.items():
            entry = {"id": pid, "kind": panel.kind, "title": panel.title}
            if pid in self._group_of:
                entry["group"] = self._group_of[pid]
            st = panel.state() if hasattr(panel, "state") else {}
            extra = self._foreign_state.get(pid)
            if extra:                                  # a later version's keys, kept
                st = {**extra, **(st or {})}
            if st:
                entry["state"] = st
            if getattr(panel, "export_spec", None):    # per-panel render override
                entry["export_spec"] = panel.export_spec
            panels.append(entry)
        detectors = []
        for det in self._snapshot_detectors():
            entry = {"id": det.id, "name": det.name, "sink": det.sink_key,
                     "roi": list(det.roi)}
            entry.update({f: getattr(det, f) for f in CONFIG_FIELDS})
            detectors.append(entry)
        processors = [{"kind": p.kind, "id": p.id, "input": p.input_key,
                       "state": p.state()} for p in self._processors.values()]
        # procedure sinks are bound by their instance (the ProcedureHost persists
        # those bindings in the project), never by the layout (DESIGN §18.4)
        routes = {k: sorted(t for t in v if not self.is_procedure_sink(t))
                  for k, v in self._routes.items()}
        routes = {k: v for k, v in routes.items() if v}
        # NOTE: markers/tags are NOT in the layout — they're GLOBAL (one catalog,
        # persisted to tags.json, filtered by the active project lens). A layout is
        # just the dashboard view; switching projects must not swap the tags.
        # round-trip entries the last import could not restore, untouched
        panels += list(self._foreign_panels)
        detectors += list(self._foreign_detectors)
        processors += list(self._foreign_processors)
        out = {"panels": panels, "detectors": detectors, "processors": processors,
               "routes": routes, "default_sink": self.default_sink_id}
        if self.export_default:
            out["export_default"] = self.export_default
        for k, v in self._foreign_layout.items():      # a later version's keys, kept
            out.setdefault(k, copy.deepcopy(v))
        return out

    def export_spec_for(self, panel) -> dict:
        """Effective plot-export settings for a panel: built-in default ← project
        default ← per-panel override, key by key (a layer without "theme" leaves the
        one below it: at the bottom, the built-in light)."""
        spec = self._project_export_spec()
        if getattr(panel, "export_spec", None):
            spec.update(panel.export_spec)
        return spec

    def _project_export_spec(self) -> dict:
        """The project's plot-export settings: built-in default ← project default."""
        spec = dict(EXPORT_DEFAULT)
        if self.export_default:
            spec.update(self.export_default)
        return spec

    def clear_layout(self) -> None:
        with self.freeze_ports():              # one notification for the whole clear
            for pid in sorted(self._panels,     # children first: no re-homing churn
                              key=lambda k: isinstance(self._panels[k], GroupPanel)):
                self.remove_panel(pid)
            for pid in list(self._processors):
                self.remove_processor(pid)
            # procedure bindings belong to the project, not the layout: keep them
            kept = {k: {t for t in v if self.is_procedure_sink(t)}
                    for k, v in self._routes.items()}
            self._routes.clear()
            self._routes.update({k: v for k, v in kept.items() if v})
            self.default_sink_id = None
            self._rebuild_device_ports()

    def import_layout(self, data: dict, order=None, memory=None, seen=None) -> None:
        """Rebuild the dashboard from the layout ``data``. ``order``: the layout
        file's ``panel_order`` (the channels' order in each panel, which sits beside
        ``layout`` in the file); ``memory``: {panel id: (kind, keys)}, this bench's
        last order of each panel, for one the file has no entry for (DESIGN
        §8.5.9); ``seen``: {panel id: (kind, keys)}, the file's entries as this bench
        last read or wrote them (an entry still equal to it gives way to ``memory``,
        _apply_orders)."""
        self._importing += 1
        try:
            with self.freeze_ports():          # one notification for the whole import
                self._import_layout_inner(data, order, memory, seen)
                if self.on_layout_imported is not None:
                    # the procedure host re-applies its bindings over whatever the
                    # layout said (DESIGN §18.4: instances belong to the project)
                    self.on_layout_imported()
        finally:
            self._importing -= 1
        if self._pending_group_states:
            # by default each group's blob is applied on the next turn, once the
            # caller has arranged the outer area: a group's area is 100x30 and
            # hidden during the import, and a blob applied there comes back with an
            # even split (bug a, DESIGN §8.5.7). The app takes them first, at once
            # (take_pending_group_states), so this finds nothing.
            QTimer.singleShot(0, self, self._apply_pending_group_states)
        self._panels_changed("import")

    def take_pending_group_states(self) -> list:
        """The group boxes' saved inner arrangements the last import held back,
        [(group panel, state)], and forget them (the default deferral then finds
        nothing): the app applies the arrangement itself, synchronously."""
        held, self._pending_group_states = self._pending_group_states, []
        return held

    def apply_group_states(self, held: list) -> list:
        """Restore each group's inner blob [(group panel, state)] — the 1.4.2 way,
        once the outer arrangement has its final size. Returns a restore problem
        for each group that did not restore (each also logged); the caller reports
        them with the import's (restore_problems() was read before this runs)."""
        problems = []
        for panel, st in held:
            if self._panels.get(panel.panel_id) is not panel:
                continue                         # cleared or replaced since
            try:
                panel.set_state(st)
            except Exception as exc:                     # noqa: BLE001 — per entry
                log.warning("group %r arrangement not restored", panel.panel_id,
                            exc_info=True)
                problems.append(f"group {panel.panel_id!r}: arrangement not restored: {exc}")
        return problems

    def _apply_pending_group_states(self) -> None:
        self.apply_group_states(self.take_pending_group_states())   # (logged)

    def _import_layout_inner(self, data: dict, order=None, memory=None,
                             seen=None) -> None:
        """Rebuild the dashboard from a layout. Each entry is restored on its own: an
        entry of an unknown kind, or one whose restore raises, is logged, recorded in
        restore_problems() and (when it was not created) kept verbatim for
        export_layout, and every later entry still restores. One bad entry used to
        abort the whole import after clear_layout, and the next autosave then saved
        the truncated layout."""
        self.clear_layout()
        # markers are GLOBAL now (one catalog in tags.json) — a layout no longer
        # carries them, so importing a layout / switching projects leaves the tag
        # catalog intact. (One-time migration of legacy embedded markers is done by
        # the app at startup, not here.)
        self.export_default = data.get("export_default") or None
        self._foreign_panels = []
        self._foreign_processors = []
        self._foreign_detectors = []
        self._foreign_layout = {k: copy.deepcopy(v) for k, v in data.items()
                                if k not in _LAYOUT_KEYS}
        self._foreign_state = {}
        self._order_kept = {}
        self._restore_problems = []
        problem = self._restore_problems.append
        entries = data.get("panels", [])
        # groups and free panels first, then the grouped ones (their group must
        # exist); a group's inner dock arrangement is restored once its children do
        ordered = ([p for p in entries if not p.get("group")]
                   + [p for p in entries if p.get("group")])
        deferred_groups = []
        for p in ordered:
            kind, pid = p.get("kind"), p.get("id")
            if kind not in PANEL_TYPES:
                # a layout from a NEWER build (or a missing plugin): preserve the
                # entry verbatim (export_layout re-emits it) instead of dropping it
                log.warning("unknown panel kind %r — preserved, not shown", kind)
                self._foreign_panels.append(p)
                problem(f"panel {pid!r} needs {kind!r} (not installed) — "
                        "kept in the layout, inactive")
                continue
            group = p.get("group")
            if group and not isinstance(self._panels.get(group), GroupPanel):
                problem(f"panel {pid!r} was in group {group!r}, which did not restore "
                        "— placed at the top level")
                group = None
            try:
                pid = self.add_panel(kind, pid=p["id"], title=p.get("title"), group=group)
                panel = self._panels.get(pid)
                if panel is not None and p.get("state") and hasattr(panel, "set_state"):
                    if isinstance(panel, GroupPanel):
                        deferred_groups.append((panel, p["state"]))
                    else:
                        panel.set_state(p["state"])
                    self._keep_foreign_state(pid, panel, p["state"])
                if panel is not None and p.get("export_spec"):
                    panel.export_spec = p["export_spec"]
            except Exception as exc:                     # noqa: BLE001 — per entry
                log.warning("panel %r (%s) could not be restored", pid, kind,
                            exc_info=True)
                if pid not in self._panels:
                    self._foreign_panels.append(p)
                problem(f"panel {pid!r} ({kind}) could not be restored: {exc}")
        self._pending_group_states = deferred_groups     # applied after the import
        try:                                     # each panel's channels' order, before
            self._apply_orders(order, memory, seen)   # the routes bring the channels
        except Exception as exc:                         # noqa: BLE001 — never stops it
            log.warning("the order of the panels' channels could not be read",
                        exc_info=True)
            problem(f"the order of the panels' channels could not be read: {exc}")
        if data.get("default_sink"):
            self.default_sink_id = data["default_sink"]
        for d in data.get("detectors", []):
            try:
                cfg = {f: d[f] for f in CONFIG_FIELDS if f in d}
                self.add_detector(d["sink"], name=d.get("name", "Reading"),
                                  roi=tuple(d["roi"]), did=d["id"], **cfg)
            except Exception as exc:                     # noqa: BLE001 — per entry
                did = d.get("id")
                log.warning("detector %r could not be restored", did, exc_info=True)
                with self._det_lock:
                    created = did in self._detectors
                if not created:
                    self._foreign_detectors.append(d)
                problem(f"detector {did!r} could not be restored: {exc}")
        for p in data.get("processors", []):
            kind, pid = p.get("kind"), p.get("id")
            if kind not in PROCESSOR_TYPES:
                log.warning("unknown processor kind %r (%r) — preserved, inactive",
                            kind, pid)
                self._foreign_processors.append(p)
                problem(f"processor {pid!r} needs {kind!r} (not installed) — "
                        "kept in the layout, inactive")
                continue
            try:
                self.add_processor(kind, p.get("input"), pid=pid,
                                   **(p.get("state") or {}))
            except Exception as exc:                     # noqa: BLE001 — per entry
                log.warning("processor %r (%s) could not be restored", pid, kind,
                            exc_info=True)
                if pid not in self._processors:
                    self._foreign_processors.append(p)
                problem(f"processor {pid!r} ({kind}) could not be restored: {exc} — "
                        "kept in the layout, inactive")
        for c in data.get("cursors", []):         # legacy sessions (pre-processors)
            try:
                self.add_cursor(c["source"], c["mz"], name=c.get("name"),
                                mode=c.get("mode", "peak"), width=c.get("width", 1.0),
                                cid=c["id"])
            except Exception as exc:                     # noqa: BLE001 — per entry
                cid = c.get("id")
                log.warning("legacy cursor %r could not be restored", cid,
                            exc_info=True)
                if cid not in self._processors:   # kept in its processor form (the
                    self._foreign_processors.append({    # legacy key isn't exported)
                        "kind": "cursor", "id": cid, "input": c.get("source"),
                        "state": {k: c[k] for k in ("mz", "name", "mode", "width")
                                  if k in c}})
                problem(f"cursor {cid!r} could not be restored: {exc} — "
                        "kept in the layout, inactive")
        for src, sinks in data.get("routes", {}).items():
            for sink in sinks:
                try:
                    # restore never actuates; a route whose _apply_route raises
                    # stays recorded as intent (set_route records it first)
                    self.set_route(src, sink, True, push=False)
                except Exception as exc:                 # noqa: BLE001 — per entry
                    log.warning("route %s -> %s could not be applied", src, sink,
                                exc_info=True)
                    problem(f"route {src} -> {sink} could not be applied: {exc}")
        self._fit_orders(problem)
        self._emit_ports()

    def _keep_foreign_state(self, pid: str, panel, saved) -> None:
        """Keep the keys of a panel's saved ``state`` that its ``state()`` does not
        give back (a later version's), so export_layout writes them again. A group's
        inner blob ("dock") is its own; its other keys are kept."""
        if not isinstance(saved, dict):
            return
        if isinstance(panel, GroupPanel):
            known = {"dock"}
        else:
            try:
                known = set(panel.state() or {})
            except Exception:                            # noqa: BLE001 — per entry
                log.warning("panel %r: its state could not be read back", pid,
                            exc_info=True)
                return
        extra = {k: copy.deepcopy(v) for k, v in saved.items() if k not in known}
        if extra:
            self._foreign_state[pid] = extra

    def restore_problems(self) -> list:
        """What the last import_layout could not restore, one human-readable line per
        entry (empty when everything restored). A copy; the app surfaces it."""
        return list(self._restore_problems)

    # -- the channels' order in each panel (DESIGN §8.5.9; core.panelorder) ------
    @staticmethod
    def _ordered(panel) -> bool:
        return panel.kind in panelorder.ORDERED_KINDS and hasattr(panel, "set_source_order")

    def _routed_into(self, pid: str) -> list:
        """The source keys routed into the panel ``pid``, in routing order."""
        return [k for k, tg in self._routes.items() if pid in tg]

    def _note_order(self, pid: str, key: str, on: bool, *, made_here: bool = True) -> None:
        """A channel was routed into (``on``) or out of an ordered panel: it joins the
        end of the panel's order, or leaves it. Done by a user (``made_here``, not an
        import), the panel's order is this bench's making from now on."""
        order = self._orders.setdefault(pid, [])
        if on and key not in order:
            order.append(key)
        elif not on and key in order:
            order.remove(key)
        else:
            return
        panel = self._panels.get(pid)
        if panel is not None:
            panel.set_source_order(order)
        if made_here and not self._importing:
            self._order_known.add(pid)
            self._order_kept.pop(pid, None)       # (ours replaces an entry kept as found)

    @staticmethod
    def _remembered(table, pid: str, panel) -> "list | None":
        """The keys ``table`` ({panel id: (kind, keys)}) holds for ``panel``, when
        they are of its kind and readable; else None."""
        mem = table.get(pid) if isinstance(table, dict) else None
        if isinstance(mem, (tuple, list)) and len(mem) == 2 and mem[0] == panel.kind:
            return panelorder.entry(mem[1])
        return None

    def _apply_orders(self, order, memory, seen=None) -> None:
        """Give each ordered panel of the import its channels' order, before the
        routes are replayed: the file's entry (``order``, a ``panel_order`` object),
        else, for a panel the file has none for, this bench's last order of it
        (``memory``: {id: (kind, keys)}, the same id and kind). A file entry equal
        to the one this bench last read from that file or wrote into it (``seen``,
        the same form) has not changed since, so this bench's own order, which may
        be newer (a re-route is not a content change and waits for one, Q-A8),
        wins over it; a file entry that differs from it is a colleague's newer
        order and wins. A panel with no order comes up in routing order and is not
        known (it gets no entry). Entries this build does not apply are kept as
        found."""
        entries = order if isinstance(order, dict) else {}
        memory = memory if isinstance(memory, dict) else {}
        foreign = {p.get("id") for p in self._foreign_panels if isinstance(p, dict)}
        for pid, raw in entries.items():
            panel = self._panels.get(pid)
            if panel is None:
                if pid in foreign:                # a panel this build does not know
                    self._order_kept[pid] = copy.deepcopy(raw)
                continue
            keys = panelorder.entry(raw) if self._ordered(panel) else None
            if keys is None:                      # not ours to read: kept as found
                self._order_kept[pid] = copy.deepcopy(raw)
                continue
            mine = self._remembered(memory, pid, panel)
            if mine is not None and keys == self._remembered(seen, pid, panel):
                keys = mine                       # the file has not changed since
            self._orders[pid] = keys
            self._order_known.add(pid)
        for pid, panel in self._panels.items():
            if not self._ordered(panel) or pid in entries:
                continue
            keys = self._remembered(memory, pid, panel)
            if keys is not None:
                self._orders[pid] = keys
                self._order_known.add(pid)
        for pid, keys in self._orders.items():
            panel = self._panels.get(pid)
            if panel is not None:
                panel.set_source_order(keys)

    def _fit_orders(self, problem=None) -> None:
        """After the import's routes: each panel's order holds exactly the channels
        routed into it (the ones it names in its order, then the others in routing
        order). Each panel on its own: one that cannot take its order is logged and
        noted (``problem``) and shows its channels as they came."""
        for pid in list(self._orders):
            keys = panelorder.fit(self._orders[pid], self._routed_into(pid))
            self._orders[pid] = keys
            panel = self._panels.get(pid)
            if panel is None:
                continue
            try:
                panel.set_source_order(keys)
            except Exception as exc:                     # noqa: BLE001 — per panel
                log.warning("panel %r: the order of its channels could not be shown",
                            pid, exc_info=True)
                if problem is not None:
                    problem(f"panel {pid!r}: the order of its channels could not be "
                            f"shown: {exc}")

    def export_panel_order(self) -> dict:
        """The ``panel_order`` this dashboard gives a layout file (DESIGN §8.5.9): the
        order of each panel somebody made (known), fitted to its routes, when it
        orders at least two channels; and the entries the last import kept as found,
        for panels still in the layout."""
        out = {}
        here = set(self._panels) | {p.get("id") for p in self._foreign_panels
                                    if isinstance(p, dict)}
        for pid, raw in self._order_kept.items():
            if pid in here:
                out[pid] = copy.deepcopy(raw)
        for pid in self._order_known:
            if pid not in self._panels or pid not in self._orders:
                continue
            keys = panelorder.fit(self._orders[pid], self._routed_into(pid))
            if len(keys) >= 2:
                out[pid] = keys
        return {pid: out[pid] for pid in sorted(out)}

    def order_owned(self) -> set:
        """The panels whose ``panel_order`` entry this dashboard decides (an order
        it knows, or an entry it kept as found): a write keeps the file's entries
        of every other panel (core.panelorder.merged)."""
        return ({pid for pid in self._order_known if pid in self._panels}
                | set(self._order_kept))

    def known_orders(self) -> dict:
        """{panel id: (kind, keys)} of every panel whose order this bench knows: what
        it remembers per layout, for an import of a file without that entry."""
        out = {}
        for pid in self._order_known:
            panel = self._panels.get(pid)
            if panel is not None and pid in self._orders:
                out[pid] = (panel.kind,
                            panelorder.fit(self._orders[pid], self._routed_into(pid)))
        return out

    # -- what each panel's view keeps on this bench (DESIGN §8.5.2, Q-A4) ---------
    def view_state(self) -> dict:
        """{panel id: its view_state()} of every panel that keeps one now (a chart's
        Y zoom, a waterfall's colour range): this bench's, per layout, never in a
        layout file."""
        out = {}
        for pid, panel in self._panels.items():
            try:
                st = panel.view_state() if isinstance(panel, Panel) else None
            except Exception:                            # noqa: BLE001 — per panel
                log.warning("panel %r: its view could not be read", pid, exc_info=True)
                continue
            if st:
                out[pid] = st
        return out

    def apply_view_state(self, view, kinds) -> list:
        """Bring back ``view`` ({panel id: view_state}) on the panels of the same id
        and kind (``kinds``: {id: kind} as the view was kept). Returns the ids of the
        panels that hold a view of their own now."""
        done: list = []
        if not isinstance(view, dict):
            return done
        kinds = kinds if isinstance(kinds, dict) else {}
        for pid, st in view.items():
            panel = self._panels.get(pid)
            if (panel is None or not isinstance(panel, Panel)
                    or kinds.get(pid) != panel.kind):
                continue
            try:
                panel.set_view_state(st)
                if panel.view_state():
                    done.append(pid)
            except Exception:                            # noqa: BLE001 — per panel
                log.warning("panel %r: its view could not be restored", pid,
                            exc_info=True)
        return done

    def _view_changed(self) -> None:
        if self.on_view_changed is not None:
            self.on_view_changed()

    def _legend_moved(self, pid: str) -> None:
        if self.on_legend_moved is not None:
            self.on_legend_moved(pid)

    # -- device ports --------------------------------------------------------
    def refresh_ports(self, *_):
        """Re-evaluate the port set (devices + historic). Public hook so e.g. a
        hub connect/disconnect can surface/retire its historic catalog ports."""
        self._rebuild_device_ports()

    # -- telling same-named devices apart (core.devicenames, DESIGN §6.2) ------
    def _note_local_facts(self, desc, order: dict) -> None:
        """What a device of this computer can be told apart by."""
        did = desc.uuid or desc.instance_id
        tag = self._asset_tag(desc) if self._asset_tag is not None else ""
        self._device_facts[did] = devicenames.local_facts(
            desc, bench=self._bench, asset_tag=tag, order=order.get(did))

    def _note_recorded_facts(self, order: dict) -> None:
        """The same for the devices only the store knows. One seen this session keeps
        what it said itself: the record has no port, and a label must not change
        because an instrument was unplugged."""
        records = self._historic_devices() if self._historic_devices is not None else {}
        for did, rec in records.items():
            had = self._device_facts.get(did)
            if had is None or had.recorded:
                fp = self.manager.registry.fingerprint_for(did)
                self._device_facts[did] = devicenames.recorded_facts(
                    did, rec, bench=self._bench, order=order.get(did),
                    hardware_id=fp.hardware_id if fp is not None else "")

    def _sync_device_labels(self) -> None:
        """Work out what tells same-named devices apart and hand it to their ports;
        a display that already shows a channel takes its new label.

        Over every device with a port, whatever the Sources panel shows: online or
        not, curated or hidden, here, on the hub or recorded. So a label changes when
        such a device becomes known or is renamed, never when one goes offline."""
        ports: list[tuple[str, SourcePort | SinkPort]] = [
            (p.device_id, p) for p in self._sources.values() if p.device_id]
        ports += [(p.key.split("#", 1)[0], p) for p in self._sinks.values()
                  if p.kind == "device"]
        names: dict[str, str] = {}               # the devices, and the name on a port
        for did, port in ports:
            names[did] = names.get(did) or (port.origin or "").strip()
        facts = {did: self._device_facts.get(did) or devicenames.DeviceFacts(did, name)
                 for did, name in names.items()}
        quals = devicenames.distinguish(facts.values())
        labels = {}
        for did, port in ports:
            port.qual = quals.get(did, "")
            if facts[did].name and (port.origin or port.qual):
                port.origin = facts[did].name    # one name for all of a device's ports
            if isinstance(port, SourcePort):
                port.identity = devicenames.identity_text(facts[did]) if port.qual else ""
                labels[port.key] = port.label
        before, self._shown_labels = self._shown_labels, labels
        for key, label in labels.items():
            if before.get(key, label) != label:
                self._rename_on_displays(key)
        if quals != self._device_quals:
            self._device_quals = quals
            self.device_labels_changed.emit()

    def device_title(self, device_id: str, name: str) -> str:
        """``name``, the name of the device ``device_id``, as a header shows it: with
        what tells the device apart while another one has the same name."""
        return devicenames.device_title(name, self._device_quals.get(device_id, ""))

    def device_qual(self, device_id: str) -> str:
        """What tells the device from another of the same name; "" without a clash."""
        return self._device_quals.get(device_id, "")

    def clashing_devices(self) -> dict[str, str]:
        """``{device id: its title}`` of the named devices that share their name."""
        return {did: self.device_title(did, f.name)
                for did, f in self._device_facts.items()
                if f.name and did in self._device_quals}

    def label_tails(self) -> set[str]:
        """The label ends (" (COM6)") that tell same-named devices apart now."""
        return {t for p in self._sources.values() if (t := p.tail)}

    def _rename_on_displays(self, key: str) -> None:
        """Show ``key`` under its present label on each display it is routed to. A
        panel renames it in place (``rename_source``); one that cannot (a plugin
        widget) drops and re-adds the source, the path a route toggle takes, backfill
        included. Data, routes and tags are keyed and never move."""
        port = self._sources[key]
        for skey in list(self._routes.get(key, ())):
            sink = self._sinks.get(skey)
            if sink is None or sink.kind != "display" or sink.panel is None:
                continue
            rename = getattr(sink.panel, "rename_source", None)
            if rename is not None:
                rename(key, port)
                continue
            sink.panel.remove_source(key)
            if self._apply_route(key, skey) is not False and self._on_display is not None:
                self._on_display(key, sink.panel)       # backfill history (#8)

    def _rebuild_device_ports(self):
        new_src, new_snk = {}, {}
        failed = set()
        order = self.manager.registry.onboarding_order()
        for d in self.manager.active_descriptors():
            # Each device's ports are built on their own and merged only when the
            # whole device succeeds: a malformed descriptor (e.g. a sink whose params
            # are not Param) is skipped, logged once per episode, instead of aborting
            # the rebuild and leaving EVERY device's ports stale.
            try:
                did = d.uuid or d.instance_id     # data-plane identity (portable)
                src, snk = {}, {}
                for s in d.sources:
                    key = f"{did}/{s.id}"
                    src[key] = SourcePort(key, s.name, getattr(s, "dtype", "float"),
                                          s.unit, d.name, "device")
                for sk in d.sinks:
                    key = f"{did}#{sk.id}"
                    dt = _SINK_DTYPE.get(sk.kind, "float")
                    p = sk.params[0] if sk.params else None
                    snk[key] = SinkPort(
                        key, sk.name, dt, p.unit if p else "", d.name, "device",
                        accepts=frozenset({dt}), single_bind=True,
                        device_id=d.instance_id, sink_id=sk.id,
                        smin=(p.minimum if p and p.minimum is not None else 0.0),
                        smax=(p.maximum if p and p.maximum is not None else 1.0),
                    )
            except Exception:                 # noqa: BLE001 — isolate the bad device
                iid = getattr(d, "instance_id", "?")
                failed.add(iid)
                if iid not in self._port_build_failed:
                    log.exception("could not build the ports of device %s; skipping it",
                                  iid)
                continue
            new_src.update(src)
            new_snk.update(snk)
            try:
                self._note_local_facts(d, order)
            except Exception:                 # noqa: BLE001 — logged; it only names it
                report(log, "device facts", key=did)
        self._port_build_failed = failed

        # SOURCES: a device source that's gone but still routed survives as an
        # offline placeholder (desired routing != binding status); unreferenced
        # ones are dropped. A live port replaces any placeholder & re-binds.
        for key in [k for k, p in self._sources.items()
                    if p.kind == "device" and k not in new_src]:
            if self._routes.get(key):
                if self._sources[key].online:
                    self._sources[key].online = False
                    self._emit_offline_gap(key)         # NaN gap, not a frozen line
            else:
                del self._sources[key]
                self._routes.pop(key, None)
        returning_src = []
        for key, port in new_src.items():
            if key not in self._sources or not self._sources[key].online:
                returning_src.append(key)
            self._sources[key] = self._named(port)

        # HISTORIC: recorded/remote channels with no live device become offline,
        # routable ports — route stored data into displays/processors for replay
        # (local store after a restart; the hub catalog when connected). A
        # historic port that's gone (e.g. hub disconnected) is dropped unless
        # still routed, in which case it survives as an offline placeholder.
        hist = ({k: (ch, dev, u, dt) for k, ch, dev, u, dt in self._historic_sources()}
                if self._historic_sources else {})
        for key in [k for k, p in self._sources.items()
                    if p.kind == "historic" and k not in hist]:
            if self._routes.get(key):
                self._sources[key].online = False
            else:
                del self._sources[key]
                self._routes.pop(key, None)
        appeared_hist = []
        for key, (channel, device, unit, dtype) in hist.items():
            if key not in self._sources:
                # origin = the device name from the store's provenance record, so the
                # port device-qualifies its label and groups under its instrument.
                self._sources[key] = self._named(SourcePort(
                    key, channel or key.rsplit("/", 1)[-1], dtype, unit,
                    device, "historic", online=False))
                appeared_hist.append(key)

        # SINKS: same — a routed-into device sink that vanished stays as an
        # offline placeholder; a live port replaces it.
        referenced = set().union(*self._routes.values()) if self._routes else set()
        for key in [k for k, p in self._sinks.items()
                    if p.kind == "device" and k not in new_snk]:
            if key in referenced:
                self._sinks[key].online = False
            else:
                del self._sinks[key]
                for targets in self._routes.values():
                    targets.discard(key)
        returning_snk = []
        for key, port in new_snk.items():
            if key not in self._sinks or not self._sinks[key].online:
                returning_snk.append(key)
            self._sinks[key] = port
        self._note_recorded_facts(order)
        self._sync_device_labels()               # before a display binds a new port

        # auto-rebind: re-apply the side-effects of existing routes that touch a
        # port which just came (back) online — without writing an input's value to a
        # returning device sink (no push: a device appearing never actuates it).
        # A chart may now REFUSE a source whose real
        # unit (arrived on reconnect) is a different dimension than the chart already holds
        # → drop that route + migrate (one axis per chart, Option B).
        refused = []
        for skey in returning_src:
            for sink_key in list(self._routes.get(skey, ())):
                if self._apply_route(skey, sink_key) is False:
                    refused.append((skey, sink_key))
        for sink_key in returning_snk:
            for skey, targets in list(self._routes.items()):
                if sink_key in targets:
                    if self._apply_route(skey, sink_key) is False:
                        refused.append((skey, sink_key))
        # a historic port that just appeared: the hub's catalog landed, or the store's
        # source info
        self._drop_refused(refused + self._bind_appeared(appeared_hist))

        # Track genuinely new device sources but DON'T auto-route them — the user
        # wires sources to sinks explicitly (silent auto-routing to the default chart
        # surprised people, and put channels on plots they never asked for).
        for key in new_src:
            self._routes.setdefault(key, set())
        self._emit_ports()

    def _bind_appeared(self, keys) -> list:
        """Source ports ``keys`` just appeared for routes restored before they existed:
        such a route had no port to bind, so its display never added the source. Bind
        it now and backfill its history (#8) — on a slow hub a layout restore always
        comes first. Returns the refused routes, for _drop_refused."""
        refused = []
        for skey in keys:
            for sink_key in list(self._routes.get(skey, ())):
                if self._apply_route(skey, sink_key) is False:
                    refused.append((skey, sink_key))
                    continue
                sink = self._sinks.get(sink_key)
                if (self._on_display is not None and sink is not None
                        and sink.kind == "display" and sink.panel is not None):
                    self._on_display(skey, sink.panel)
        return refused

    def _drop_refused(self, refused: list) -> None:
        """Drop the routes a chart refused when their source appeared, and let the app
        migrate them."""
        for skey, sink_key in refused:
            self._routes.get(skey, set()).discard(sink_key)
            if sink_key in self._orders:          # (not a user's: no order made here)
                self._note_order(sink_key, skey, False, made_here=False)
            if self._on_route_refused is not None:
                self._on_route_refused(skey, sink_key)

    def _emit_offline_gap(self, source_key: str) -> None:
        """Publish one NaN so charts show a visible break when a source drops."""
        try:
            device, source = source_key.split("/", 1)
        except ValueError:
            return
        self.engine.publish(Reading(device, source, time.time(), float("nan"), 1))

    # -- remote devices (a hub viewer injects these; §6.1 "bind REMOTE") -----
    def local_uuids(self) -> set:
        """UUIDs of locally-bound device ports — so a viewer doesn't re-inject
        its own devices as 'remote' when it also publishes to the same hub."""
        out = set()
        for key, p in self._sources.items():
            if p.kind == "device":
                out.add(key.split("/", 1)[0])
        return out

    def add_remote_device(self, uuid: str, name: str, sources, sinks=(), options=(),
                          online: bool = True, *, driver: str = "",
                          instance_id: str = "", hardware_id: str = "",
                          agent_id: str = ""):
        """Add/refresh a hub device's sources AND control sinks as local-looking
        ports. `sources` is [(source_id, name, dtype, unit)]; `sinks` is a list of app
        `Sink`s and `options` a list of app `Option`s (control plane §5.3 — writes go
        over the hub via SendCommand/SetConfig). Returning online re-binds a placeholder.
        The driver, ids and bench (``agent_id``) only tell it from a device of the same
        name (DESIGN §6.2)."""
        self._remote_names[uuid] = name
        self._device_facts[uuid] = devicenames.remote_facts(
            uuid, name, driver=driver, instance_id=instance_id, hardware_id=hardware_id,
            agent_id=agent_id)
        if sinks:
            self._remote_sinks[uuid] = list(sinks)      # for the remote control dialog
        if options:
            self._remote_options[uuid] = list(options)  # for the remote config form
        appeared = []
        for sid, sname, dtype, unit in sources:
            key = f"{uuid}/{sid}"
            existing = self._sources.get(key)
            if existing is not None and existing.kind == "remote":
                existing.online = online
                existing.origin = name           # its bench may have renamed the device
                self._apply_name(existing, sname)
            else:
                if existing is None:
                    appeared.append(key)
                self._sources[key] = self._named(SourcePort(
                    key, sname, dtype, unit, name, "remote", online=online))
        # a layout opened before the hub link was up (every start) has routes of sources
        # first seen now
        self._drop_refused(self._bind_appeared(appeared))
        for sk in sinks:                          # writable control ports, routed remotely
            key = f"{uuid}#{sk.id}"
            dt = _SINK_DTYPE.get(sk.kind, "float")
            p = sk.params[0] if sk.params else None
            self._sinks[key] = SinkPort(
                key, sk.name, dt, p.unit if p else "", name, "device",
                accepts=frozenset({dt}), single_bind=True,
                device_id=uuid, sink_id=sk.id, remote=True, online=online,
                smin=(p.minimum if p and p.minimum is not None else 0.0),
                smax=(p.maximum if p and p.maximum is not None else 1.0))
        self._sync_device_labels()
        self._emit_ports()

    def set_remote_offline(self, uuid: str):
        """A remote device left the catalog → greyed placeholder + a NaN gap,
        routes kept so it re-binds when it returns (same as a local unplug)."""
        prefix = f"{uuid}/"
        for key, p in self._sources.items():
            if p.kind == "remote" and key.startswith(prefix) and p.online:
                p.online = False
                self._emit_offline_gap(key)
        for sp in self._sinks.values():           # grey the control ports too
            if sp.remote and sp.device_id == uuid:
                sp.online = False
        self._emit_ports()

    def remove_remote_device(self, uuid: str):
        """Drop a remote device entirely (its ports + routes)."""
        prefix = f"{uuid}/"
        for key in [k for k, p in self._sources.items()
                    if p.kind == "remote" and k.startswith(prefix)]:
            del self._sources[key]
            self._routes.pop(key, None)
        for key in [k for k, p in self._sinks.items()      # + its remote control ports
                    if p.remote and p.device_id == uuid]:
            del self._sinks[key]
            for targets in self._routes.values():          # unbind any routes to them
                targets.discard(key)
        self._remote_names.pop(uuid, None)
        self._remote_sinks.pop(uuid, None)
        self._remote_options.pop(uuid, None)
        self._sync_device_labels()
        self._emit_ports()

    def remote_options(self, uuid: str) -> list:
        """The app `Option`s of a hub device (for the remote config form), or []."""
        return list(self._remote_options.get(uuid, ()))

    def source_origin(self, key: str) -> str:
        """A source port's kind ("device" local / "remote" hub / "display" / …), so a
        caller can route it to the right config surface. "" if unknown."""
        p = self._sources.get(key)
        return p.kind if p is not None else ""

    def remote_sinks(self, uuid: str) -> list:
        """The app `Sink`s of a hub device (for the remote control dialog), or []."""
        return list(self._remote_sinks.get(uuid, ()))

    def remote_name(self, uuid: str) -> str:
        return self._remote_names.get(uuid, uuid)

    def clear_remote_devices(self):
        for uuid in list(self._remote_names):
            self.set_remote_offline(uuid)

    # -- queries for the docks ----------------------------------------------
    def source_ports(self) -> list:
        return sorted(self._sources.values(), key=lambda p: (p.kind != "device", p.name))

    # -- display names (the project's relabel of its channels) --------------
    def source_port(self, key: str):
        """The SourcePort for ``key`` (None if unknown)."""
        return self._sources.get(key)

    def display_names(self) -> dict:
        """The relabels in force: key -> display name (a copy)."""
        return dict(self._display_names)

    def _apply_name(self, port: SourcePort, given: str) -> SourcePort:
        """Name a port from the name its device/store gives it (``given``) and the
        project's relabel for its key, if any: ``name`` is what every display shows,
        ``given`` is kept only while a relabel is in force (the settings dialog
        shows it, "use device name" returns to it)."""
        want = self._display_names.get(port.key, "")
        port.name = want or given
        port.given = given if want else ""
        return port

    def _named(self, port: SourcePort) -> SourcePort:
        """A freshly built port, relabelled if the project has a name for it."""
        return self._apply_name(port, port.name)

    def _refresh_name(self, key: str) -> None:
        """Re-name an existing port after its relabel changed, and on every display
        that shows it."""
        port = self._sources.get(key)
        if port is None:
            return
        self._apply_name(port, port.given or port.name)
        if key in self._shown_labels:
            self._shown_labels[key] = port.label
        self._rename_on_displays(key)

    def set_display_names(self, names) -> None:
        """Install a project's channel relabels (key -> name), replacing the set in
        force — a project switch. Ports whose name changes are re-named and their
        displays re-bound; a no-op switch does not touch a single port."""
        new = {str(k): str(v).strip() for k, v in dict(names or {}).items()
               if isinstance(v, str) and v.strip()}
        changed = [k for k in set(new) | set(self._display_names)
                   if new.get(k, "") != self._display_names.get(k, "")]
        self._display_names = new
        for key in changed:
            self._refresh_name(key)
        if changed:
            self._emit_ports()

    def set_display_name(self, key: str, name: str) -> None:
        """Relabel ONE channel for this project; a blank name returns the channel
        to the name its device gives it."""
        name = (name or "").strip()
        if self._display_names.get(key, "") == name:
            return
        if name:
            self._display_names[key] = name
        else:
            self._display_names.pop(key, None)
        self._refresh_name(key)
        self._emit_ports()

    # -- channel colours (the project's, source_colors.json) ------------------
    def channel_colors(self) -> dict:
        """The project's channel colours in force: key -> ``#rrggbb`` (a copy)."""
        return project_colors()

    def set_channel_colors(self, colors) -> None:
        """Install a project's channel colours (key -> ``#rrggbb``), replacing the
        set in force: a project switch, or a colleague's colours arriving with the
        file sync. Each display showing a channel whose colour changed is
        recoloured in place (no re-route: its history and legend order stay), and
        the Sources cards follow."""
        changed = set_project_colors(colors)
        for key in changed:
            self._recolor(key)
        if changed:
            self._emit_ports()

    def display_source_keys(self) -> list:
        """The sources routed onto a display panel (a chart, a readout, …), in
        route order: the channels the project's dashboards show."""
        out = []
        for key, targets in list(self._routes.items()):
            for skey in targets:
                sink = self._sinks.get(skey)
                if sink is not None and sink.kind == "display":
                    out.append(key)
                    break
        return out

    def _recolor(self, key: str) -> None:
        """Redraw ``key`` in its colour on each display it is routed to. A panel
        with ``recolor_source`` repaints in place; any other (a plugin widget)
        drops and re-adds the source, as a rename does."""
        for skey in list(self._routes.get(key, ())):
            sink = self._sinks.get(skey)
            if sink is None or sink.kind != "display" or sink.panel is None:
                continue
            recolor = getattr(sink.panel, "recolor_source", None)
            if recolor is not None:
                recolor(key)
                continue
            sink.panel.remove_source(key)
            if self._apply_route(key, skey) is not False and self._on_display is not None:
                self._on_display(key, sink.panel)       # backfill history (#8)

    # -- channel lens (filter the Sources VIEW to the project's selection) ---
    def set_source_lens(self, keys) -> None:
        self._source_lens = set(keys) if keys is not None else None
        self._emit_ports()               # the Sources panel re-renders

    @property
    def source_lens(self):
        return None if self._source_lens is None else set(self._source_lens)

    def visible_source_ports(self) -> list:
        """Source ports the active lens shows (all when no lens). The catalog
        (source_ports) is never filtered — this only narrows the Sources view."""
        ports = self.source_ports()
        if self._source_lens is None:
            return ports
        return [p for p in ports if p.key in self._source_lens]

    def set_sigma_provider(self, fn) -> None:
        """Wire the uncertainty-band σ provider (DESIGN §19.0) into every chart panel,
        existing and future (new panels pick it up at creation)."""
        self._sigma_provider = fn
        for panel in self._panels.values():
            panel.set_sigma_provider(fn)

    def set_gap_provider(self, fn) -> None:
        """Wire the recorded-coverage provider (DESIGN §7.4) into every chart panel,
        existing and future, so a curve breaks at a data gap instead of drawing across it."""
        self._gap_provider = fn
        for panel in self._panels.values():
            panel.set_gap_provider(fn)

    def set_media_provider(self, fn) -> None:
        """Wire the media resolve(marker) → path provider (DESIGN §9) into every
        panel, existing and future (the photo tile consumes it)."""
        self._media_provider = fn
        for panel in self._panels.values():
            panel.set_media_provider(fn)

    def set_snapshot_handler(self, fn) -> None:
        """Wire the app's take-a-photo service (§9) into every panel that offers
        an on_snapshot hook (the camera view's 📷 button), existing and future."""
        self._snapshot_handler = fn
        for panel in self._panels.values():
            if hasattr(panel, "on_snapshot"):
                panel.on_snapshot = fn

    def set_procedure_menu_provider(self, fn) -> None:
        """Wire the chart menu's *Procedures ▸* provider (DESIGN §18.4) into every
        chart, existing and future: ``fn(t) -> [(label, enabled, tooltip, cb)]``
        where ``cb(t)`` runs at the right-clicked time. Off-screen copies leave it
        unset."""
        self._procedure_menu_provider = fn
        for panel in self._panels.values():
            if hasattr(panel, "set_procedure_menu_provider"):
                panel.set_procedure_menu_provider(fn)

    def set_tag_handler(self, fn) -> None:
        """Wire the app's tag dialog into every chart's right-click *Add tag at …*
        entry, existing and future: ``fn(t)`` opens it for the right-clicked time.
        Off-screen copies leave it unset."""
        self._tag_handler = fn
        for panel in self._panels.values():
            if hasattr(panel, "on_add_tag"):
                panel.on_add_tag = fn

    def set_recording_handler(self, fn) -> None:
        """Wire the app's recording dialog into every chart's and waterfall's
        right-click *Add recording at …* entry, existing and future: ``fn(t,
        visible)`` opens it for the right-clicked time and the time span the view
        shows. Off-screen copies leave it unset."""
        self._recording_handler = fn
        for panel in self._panels.values():
            if hasattr(panel, "on_add_recording"):
                panel.on_add_recording = fn

    # -- procedure ports (DESIGN §18.4: the host owns instances; we project ports) --
    @staticmethod
    def procedure_sink_key(pid: str, sink: str) -> str:
        return f"proc/{pid}#{sink}"

    @staticmethod
    def is_procedure_sink(key: str) -> bool:
        return isinstance(key, str) and key.startswith("proc/")

    @staticmethod
    def split_procedure_sink(key: str) -> tuple:
        """``proc/<pid>#<sink>`` -> ``(pid, sink)``."""
        pid, _, sink = key[len("proc/"):].partition("#")
        return pid, sink

    def add_procedure_ports(self, pid: str, name: str, sinks: dict) -> None:
        """Register one SinkPort (kind ``procedure``, single-bind) per declared sink
        of instance ``pid`` (``sinks``: ``{name: {dtype, unit, label, required}}``).
        Idempotent: a re-add renames/re-units the ports and drops ports of sinks the
        procedure no longer declares. The ports live in ``_sinks`` only; a project
        switch or a layout import never removes them (the host does)."""
        want = {}
        for sname, spec in (sinks or {}).items():
            key = self.procedure_sink_key(pid, sname)
            dtype = str((spec or {}).get("dtype") or "float")
            label = str((spec or {}).get("label") or sname)
            want[key] = SinkPort(key, f"{name} · {label}", dtype,
                                 str((spec or {}).get("unit") or ""), name, "procedure",
                                 accepts=frozenset({dtype}), single_bind=True,
                                 sink_id=sname)
        prefix = f"proc/{pid}#"
        for key in [k for k in self._sinks if k.startswith(prefix) and k not in want]:
            del self._sinks[key]
            for tg in self._routes.values():
                tg.discard(key)
        self._sinks.update(want)
        self._emit_ports()

    def remove_procedure_ports(self, pid: str) -> None:
        prefix = f"proc/{pid}#"
        gone = [k for k in self._sinks if k.startswith(prefix)]
        for key in gone:
            del self._sinks[key]
        for tg in self._routes.values():
            tg.difference_update(gone)
        if gone:
            self._emit_ports()

    def procedure_bindings(self) -> dict:
        """``{sink key: source key}`` for every routed procedure sink — the GUI-thread
        snapshot the host compares with its own bindings."""
        out = {}
        for skey, targets in self._routes.items():
            for t in targets:
                if self.is_procedure_sink(t):
                    out[t] = skey
        return out

    def _procedure_routed(self, sink_key: str) -> None:
        if self.on_procedure_route is None:
            return
        bound = next((k for k, tg in self._routes.items() if sink_key in tg), None)
        pid, sink = self.split_procedure_sink(sink_key)
        self.on_procedure_route(pid, sink, bound)

    def sink_ports(self) -> list:
        return sorted(self._sinks.values(), key=lambda p: (
            p.kind != "device", p.name, devicenames.natural_key(p.qual)))

    def compatible_sinks(self, source_key: str) -> list:
        src = self._sources.get(source_key)
        if src is None:
            return []
        out = []
        for sp in self.sink_ports():
            if src.dtype not in sp.accepts:
                continue
            # A sink that DECLARES a unit constrains the dimension it accepts: a
            # pressure-only processor input won't take a voltage, and a chart that has
            # already adopted a dimension (its SinkPort.unit is mirrored from it, Option B)
            # won't take an incompatible one. An empty-unit sink (a fresh chart, generic
            # numeric) accepts any dimension. Fail open when either unit is unknown, so an
            # unparseable label never blocks a route.
            if sp.unit and src.unit and not units.compatible(src.unit, sp.unit):
                continue
            # procedure sinks read the STORE (in data time): a derived (processor
            # output) source is never stored, so it cannot feed one (§18.4)
            if sp.kind == "procedure" and getattr(src, "proc_id", ""):
                continue
            out.append((sp.key, sp.label))
        return out

    def routed(self, source_key: str) -> set:
        return set(self._routes.get(source_key, set()))

    def sources_into(self, sink_key: str) -> list:
        """Names of the sources routed into a sink — used by the Sinks dock. A
        source whose device shares its name carries the device (short_label)."""
        out = []
        for skey, targets in self._routes.items():
            if sink_key in targets:
                sp = self._sources.get(skey)
                out.append(sp.short_label if sp else skey)
        return out

    def source_bound_to(self, sink_key: str):
        """Single bound source name (control sinks are single-bind), or None."""
        names = self.sources_into(sink_key)
        return names[0] if names else None

    # -- routing -------------------------------------------------------------
    def set_route(self, source_key: str, sink_key: str, on: bool, *,
                  push: bool = True) -> None:
        """Record the *desired* route. Side-effects are applied only while both
        endpoints exist; an absent endpoint keeps the route as intent (it binds
        when the device appears) — never drops it.

        `push`: binding an input panel (slider/toggle) to a present device sink
        writes the input's current value — an operator routing it. A restore
        (import_layout) passes False: it restores the widget, never actuates."""
        targets = self._routes.setdefault(source_key, set())
        sink = self._sinks.get(sink_key)
        if on:
            if sink is not None and sink.single_bind:   # one source owns this sink
                for skey, tg in list(self._routes.items()):
                    if skey != source_key and sink_key in tg:
                        tg.discard(sink_key)
                        if sink.kind == "display" and sink.panel is not None:
                            sink.panel.remove_source(skey)
            targets.add(sink_key)
            if self._apply_route(source_key, sink_key, push=push) is False:
                # a chart REFUSED the source (a different physical dimension than the one it
                # already shows — one axis per chart, Option B). Drop the route and let the
                # app migrate it (spawn a sibling chart for that dimension / surface a notice).
                targets.discard(sink_key)
                if self._on_route_refused is not None:
                    self._on_route_refused(source_key, sink_key)
            else:
                if sink_key in self._orders:      # it joins the end of the panel's order
                    self._note_order(sink_key, source_key, True)
                if (self._on_display is not None and sink is not None
                        and sink.kind == "display" and sink.panel is not None):
                    self._on_display(source_key, sink.panel)   # backfill history (#8)
        else:
            targets.discard(sink_key)
            if sink_key in self._orders:
                self._note_order(sink_key, source_key, False)
            if sink is not None and sink.kind == "display" and sink.panel is not None:
                sink.panel.remove_source(source_key)
            elif sink is not None and sink.kind == "processor":
                proc = self._processors.get(sink.sink_id)
                if proc is not None:
                    proc.bind_input(None)               # unroute → unbind the processor
        if sink is not None and sink.kind == "procedure":
            self._procedure_routed(sink_key)
        self._emit_ports()

    def _apply_route(self, source_key: str, sink_key: str, *, push: bool = False):
        """Live side-effects of a route. Returns False iff a display panel REFUSED the source
        (dimensional gate); True/None otherwise (a no-op when a port is absent is not a refusal —
        the route stays intent and binds when the port appears).

        Into a device sink, an input panel adopts the sink's range; its current value is
        written only when `push` (an operator's set_route) and only when it can drive a
        control (is_control_value: not None, finite). A restore or a device (re)appearing
        re-binds without writing — restore never actuates (SP-2); the next change writes."""
        sink = self._sinks.get(sink_key)
        src = self._sources.get(source_key)
        if sink is None or src is None:
            return None
        if sink.kind == "display":
            # a port bound before _sync_device_labels has seen it: what the display
            # shows now, so that the sync knows to rename it
            self._shown_labels.setdefault(source_key, src.label)
            return sink.panel.add_source(source_key, src)   # bool: accepted / refused
        elif sink.kind == "processor":
            proc = self._processors.get(sink.sink_id)
            if proc is not None:
                proc.bind_input(source_key)             # route a source in → feed the processor
        elif sink.kind == "device":
            # Only an input panel has a value at bind time. Processor outputs and CV
            # detectors are virtual with no panel, and device sources have none either:
            # they write on their next reading (_write_routed; a processor output only
            # on its next live one, _apply_derived).
            panel = src.panel if src.kind == "virtual" else None
            if panel is None:
                return None
            if sink.dtype == "float":
                panel.set_range(sink.smin, sink.smax, sink.unit)   # no-op if not a setpoint
            if push and src.dtype in ("float", "bool"):
                value = panel.current_value()
                if is_control_value(value):
                    self._write_to_device(sink, value)

    def _on_chart_dim(self, pid: str, unit: str) -> None:
        """A chart adopted (or cleared) its dimension → mirror the unit onto its SinkPort so
        the routing menu (compatible_sinks) gates incompatible sources by dimension."""
        sp = self._sinks.get(pid)
        if sp is not None and sp.unit != unit:
            sp.unit = unit
            self._emit_ports()

    def _broadcast_x_range(self, source_panel, t0: float, t1: float) -> None:
        """A USER pan/zoom on a chart's X (time) axis → align every other time-chart to it,
        so a pan/zoom on one moves them together (Option B correlation aid). Only manual
        gestures arrive here: a chart never broadcasts its autorange or a programmatic
        setXRange, which would switch every sibling's X autorange off (the first chart
        became the master and the others stopped scrolling). A follower's set_x_range
        does not re-broadcast; the guard still stops any cascade from looping. Only
        panels with set_x_range (time charts) participate — a spectrum's X is m/z, not
        time. User-toggleable (View ▸ Link time axes): unlinked, each chart pans/zooms
        alone — resizing every chart at once was 'kind of brutal' UX-wise, and each
        broadcast also invalidates every sibling's downsample cache (a real per-frame cost
        with many charts)."""
        if self._x_linking or not getattr(self, "x_link_enabled", True):
            return
        self._x_linking = True
        try:
            for panel in self._panels.values():
                if panel is not source_panel and hasattr(panel, "set_x_range"):
                    panel.set_x_range(t0, t1)
        finally:
            self._x_linking = False

    def _broadcast_x_autorange(self, source_panel) -> None:
        """The 'A' (auto-range) button on a linked chart → put every other time-chart's X
        back on autorange, so 'A' undoes a linked pan for the whole group just as the pan
        spread to it. Each chart then fits its OWN data (no common window)."""
        if self._x_linking or not getattr(self, "x_link_enabled", True):
            return
        for panel in self._panels.values():
            if panel is not source_panel and hasattr(panel, "set_x_autorange"):
                panel.set_x_autorange()

    def _chart_zoomed(self, panel, t0: float, t1: float) -> None:
        """A manual pan/zoom settled on a chart → hand the visible range to the app so it can
        re-query the parked curves at pixel resolution (Fix B). Passes
        linked=x_link_enabled: with View ▸ Link time axes on, the X-link moved the sibling
        time-charts too (_broadcast_x_range), so all are re-queried; off, only this chart
        (DESIGN §22 I-13). No-op when unwired (live)."""
        if self.on_chart_zoom is not None:
            self.on_chart_zoom(panel, t0, t1,
                               linked=bool(getattr(self, "x_link_enabled", True)))

    def _migrate_refused_route(self, source_key: str, sink_key: str) -> None:
        """A source was refused by a chart (different dimension). Spawn a NEW chart for it and
        route it there, so a restored dual-dimension layout doesn't silently lose the source.
        Deferred to avoid re-entrancy inside the current route/rebind pass."""
        def spawn(source_key=source_key):
            if source_key not in self._sources:
                return
            # Every computer that opens the layout gets here. So the id is made of what
            # led here: they all make the same chart, not one each.
            # The same title as well, or the first two that save it would ask which one.
            pid = unique_id("chart-", f"{sink_key} {source_key}")
            if pid not in self._panels:
                first, unit = self._panels.get(sink_key), self._sources[source_key].unit
                self.add_panel("chart", pid=pid, title=f"{first.title if first else 'Chart'} "
                                                       f"({unit or source_key.split('/')[-1]})")
            self.set_route(source_key, pid, True)
            log.info("routing gate: %s didn't fit %s (different dimension) → new chart %s",
                     source_key, sink_key, pid)
        QTimer.singleShot(0, spawn)

    # -- data flow -----------------------------------------------------------
    def _on_live_data_batch(self, batch):
        """Engine sink: live raw drives processors only while FOLLOWING — while
        parked/playing, the analysis pipeline re-experiences the historic slice
        (playback bus) and live data must not pollute it (§22 step 4). These are
        the only inputs whose derived outputs may drive control."""
        if self._is_live():
            self._feed_processors(batch, True)

    def _on_data_batch(self, batch):
        """Playback-bus sink (replayable): the re-streamed historic slice, and
        derived readings for processor CHAINS. History never drives control; a
        derived reading keeps the live origin of the input it was computed from."""
        self._feed_processors(batch, False)

    def _feed_processors(self, batch, live: bool) -> None:
        """Feed each complete reading to any processor bound to it. `live`: the
        batch came from the live engine. A _LiveDerivedReading (a processor output
        computed from live input) is live-origin on either bus. Scalars/bools
        dispatch too (a float/bool processor is a first-class plugin) — routing
        already gates datatypes."""
        for r in batch:
            if not getattr(r, "partial", False):     # skip trace preview frames
                self._run_processors(r, live or isinstance(r, _LiveDerivedReading))

    def _write_routed(self, key, value, status=0):
        """Write a source value to every device control sink it's routed to: the one
        routed-control choke point (raw, manual and derived readings all come here).

        A reading that cannot drive a control (a bad status, None, NaN/±inf; see
        is_control_value) writes NOTHING: the routed sinks HOLD their last applied
        value. A failed device read, an offline gap and a CV detector's
        on_fail='nan' failure all arrive that way. One WARNING marks the source
        turning invalid and one INFO its recovery (_note_route_validity). A CV
        detector's on_fail='zero' / 'hold' substitute arrives with status 0 by the
        user's choice, so it still actuates."""
        targets = self._routes.get(key)
        if not targets:
            return
        ok = None
        for sink_key in targets:
            sp = self._sinks.get(sink_key)
            if sp is None or sp.kind != "device":
                continue
            if ok is None:                    # judged once, at the first device target
                ok = is_control_value(value, status)
                self._note_route_validity(key, ok, value, status)
                if not ok:
                    return
            self._write_to_device(sp, value)

    def _note_route_validity(self, key, ok, value=None, status=0) -> None:
        """Log a routed source's control validity once per episode: a WARNING when
        it turns invalid (its sinks now hold), an INFO when it is valid again."""
        if ok:
            if key in self._invalid_sources:
                self._invalid_sources.discard(key)
                log.info("control route %s: valid readings again; its device sinks "
                         "follow it", key)
        elif key not in self._invalid_sources:
            self._invalid_sources.add(key)
            word = status_text(status)
            log.warning("control route %s: reading cannot drive a control (value=%r, "
                        "status=%r%s); its device sinks hold their last value", key,
                        value, status, f" {word}" if word else "")

    def _on_control_batch(self, batch):
        """Engine sink: route RAW + manual source values to device control sinks.
        On the live engine so manual/raw control is always live (even during a
        replay). Derived (processor) readings are skipped: their control is
        _apply_derived's alone (live-only). In degraded mode (no playback bus) they
        ride the engine too; skipping them here keeps them from being written twice.
        The reading's status goes along, so a failed read never actuates."""
        for r in batch:
            if not self._routes.get(r.key):
                continue                             # unrouted: nothing to write
            if self.is_derived_key(r.key):
                continue                             # derived: _apply_derived owns it
            self._write_routed(r.key, r.value, r.status)

    def _run_processors(self, r, live_origin: bool):
        """Feed a reading to every processor bound to its source. process() runs
        on a worker thread while LIVE (so a slow analysis never freezes the GUI);
        inline during a parked re-stream (complete/ordered replay) or when the
        processor declares requires_gui. Derived outputs go onto the PIPELINE bus
        (transient — never persisted); `live_origin` (the input came from live
        acquisition) travels with the result and gates their control routing."""
        live = self._is_live()
        for proc in list(self._processors.values()):
            if proc.input_key != r.key:
                continue
            if live and not getattr(proc, "requires_gui", False):
                self._offload_processor(proc, r.t, r.value, live_origin)
            else:
                self._apply_derived(proc, r.t, self._compute(proc, r.value),
                                    live_origin)

    def _compute(self, proc, value) -> dict:
        try:
            return proc.process(value) or {}
        except Exception:                            # noqa: BLE001 — a bad processor
            log.exception("processor %s failed", getattr(proc, "id", "?"))
            return {}

    def _offload_processor(self, proc, t, value, live_origin: bool) -> None:
        """Submit process() to the pool, conflating: if a run is already in flight
        for this processor, just record the latest input (with its live origin) —
        the running worker picks it up when it finishes, so a slow processor never
        queues up work."""
        pid = proc.id
        with self._proc_lock:
            self._proc_latest[pid] = (t, value, proc, live_origin)
            if pid in self._proc_busy:
                return
            self._proc_busy.add(pid)
        self._proc_pool.submit(self._proc_worker, pid)

    def _proc_worker(self, pid) -> None:
        while True:
            with self._proc_lock:
                item = self._proc_latest.pop(pid, None)
                if item is None:
                    self._proc_busy.discard(pid)
                    return
            t, value, proc, live_origin = item
            out = self._compute(proc, value)
            self._derived.emit(pid, float(t), out,   # → GUI (QueuedConnection)
                               bool(live_origin))

    def _on_derived(self, pid, t, out, live_origin) -> None:
        proc = self._processors.get(pid)
        if proc is not None:
            self._apply_derived(proc, t, out, live_origin)

    def _apply_derived(self, proc, t, out, live_origin: bool = False) -> None:
        """GUI thread (never called off it): publish a processor's derived outputs
        onto the pipeline bus and, if they may drive control, write them to their
        routed device sinks (manager.write only queues each on the device's ordered
        lane, core.devicelane, and returns at once).

        Control is live-only: written only when the input was live (`live_origin`)
        AND the timeline still follows live NOW. Judged here, at apply time, so a
        worker result landing after the operator parked does not write either.
        Otherwise the routed sinks hold their last value; the outputs are still
        published (as a _LiveDerivedReading when live-origin, so a chained
        processor keeps the origin)."""
        published = False
        live_now = self._is_live()
        control = live_origin and live_now
        cls = _LiveDerivedReading if live_origin else Reading
        sigmas = out.get("_sigma") or {}             # optional inline σ per output key
        for port in proc.outputs():
            sp = self._sources.get(port.key)
            if sp is not None and not sp.unit and port.unit:
                sp.unit = port.unit                  # adopt unit once known
            if port.key in out:
                dev, _, src = port.key.partition("/")
                self.data_bus.publish(
                    cls(dev, src, t, out[port.key], sigma=sigmas.get(port.key)))
                if control:
                    self._write_routed(port.key, out[port.key])   # derived → control
                self._note_control_paused(port.key, paused=not live_now)
                published = True
        if published:
            self._schedule_bus_flush()               # deliver to panels (see below)

    def _note_control_paused(self, key, paused: bool) -> None:
        """Log once per pause that a derived source routed to a device sink is not
        driving it while the timeline is parked/playing; going live re-arms it."""
        if not paused:
            self._control_paused.discard(key)
            return
        if key in self._control_paused:
            return
        if not any(sp is not None and sp.kind == "device"
                   for sp in map(self._sinks.get, self._routes.get(key, ()))):
            return
        self._control_paused.add(key)
        log.info("derived control %s paused while the timeline is not live: its "
                 "values are not written; its device sinks hold their last value", key)

    def _schedule_bus_flush(self) -> None:
        """A derived reading needs draining so panels (via ChartFeed's forward) render
        it. The playback bus is drained by the controller on re-stream chunks only
        (§22 step 3 — it no longer sees live ticks), so EVERY derived output while
        live lands between drains — this deferred GUI-thread drain delivers them.
        No-op when the data bus IS the engine (degraded mode: the engine drains
        itself; we must not steal from it)."""
        if self.data_bus is not self.engine:
            QTimer.singleShot(0, self._flush_data_bus)

    def _flush_data_bus(self) -> None:
        while self.data_bus.drain():
            pass

    def _on_virtual_emit(self, source_key: str, value):
        src = self._sources.get(source_key)
        if src is None:
            return
        if src.dtype == "action":         # button: trigger routed device ACTION sinks only
            for sink_key in self._routes.get(source_key, ()):
                sp = self._sinks.get(sink_key)
                if sp is not None and sp.kind == "device" and sp.dtype == "action":
                    self._write_to_device(sp, None)   # local or remote (via SendCommand)
            return
        # slider/toggle: publish as a reading so displays show it; the control
        # sink (_on_control_batch) then writes it to any routed device sinks.
        self.engine.publish(
            Reading("ui", source_key.split("/", 1)[1], time.time(), float(value))
        )

    def remote_sink_schema(self, device_id: str, sink_id: str):
        """The app `Sink` a hub device announced for `sink_id`, or None if unknown."""
        for sk in self._remote_sinks.get(device_id, ()):
            if sk.id == sink_id:
                return sk
        return None

    def send_remote(self, sink: SinkPort, value):
        """Send `value` to a REMOTE (hub) device sink as the canonical value for its
        kind, and return what was sent. GUI thread. The schema is the Sink the device
        announced; failing that, a param-less Sink of the port's kind (so no made-up
        0..1 clamp). An ACTION sends None. Raises SinkValueError for a value the sink
        does not accept (nothing is sent) and RuntimeError when not connected."""
        schema = self.remote_sink_schema(sink.device_id, sink.sink_id)
        if schema is None:
            schema = Sink(sink.sink_id, sink.name,
                          kind=_KIND_FOR_DTYPE.get(sink.dtype, SinkKind.SETPOINT))
        if schema.kind == SinkKind.ACTION:
            canonical = None
        else:
            canonical = coerce_sink_value(schema, value)
        if self.send_command is None:
            raise RuntimeError("not connected to a hub — can't reach the remote device")
        self.send_command(sink.device_id, sink.sink_id, canonical)
        return canonical

    def _write_to_device(self, sink: SinkPort, value) -> None:
        if sink.remote:                       # a hub device → command over the wire (§5.3)
            if self.send_command is None:
                return
            try:
                self.send_remote(sink, value)
            except SinkValueError as exc:     # never on the wire; warn once per episode
                if sink.key not in self._remote_rejects:
                    self._remote_rejects.add(sink.key)
                    log.warning("remote sink %s rejected %r: %s", sink.key, value, exc)
                return
            self._remote_rejects.discard(sink.key)
            return
        self.manager.write(sink.device_id, sink.sink_id, value, silent=True)

    # -- edit mode -----------------------------------------------------------
    def set_edit_mode(self, on: bool) -> None:
        self._edit = on
        self.area.set_edit_mode(on)
        for p in self._panels.values():
            if isinstance(p, GroupPanel):
                p.set_edit_mode(on)

    def redock_strays(self) -> list[str]:
        """Dock again every panel left floating outside a restore: the workspace's
        and each group box's (redock_floating). Panels cannot float, but a drag whose
        mouse grab is lost (Alt+Tab mid-drag, another window taking the grab) never
        ends and strands its dock as a floating window; the app runs this whenever
        Edit layout toggles and full screen is entered or left. Does nothing while a
        mouse button is down (mouse_is_up), so a drag in progress is never cut
        short. Returns the titles of the panels it docked; the caller logs them."""
        if not mouse_is_up():
            return []
        with programmatic():                     # never an arrangement gesture
            fixed = redock_floating(self.area)
            for p in list(self._panels.values()):
                if isinstance(p, GroupPanel):
                    fixed += redock_floating(p.area)
        return fixed
