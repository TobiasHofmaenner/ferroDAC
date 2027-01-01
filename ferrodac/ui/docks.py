"""Dockable view widgets + dialogs for the app shell.

The cards, docks, and dialogs the MainWindow composes (Sources/Sinks/Events
panels, device + config dialogs, the Project navigator, …). Split out of
app.py so the shell is the application wiring and these are the reusable views
(DESIGN §4.1 — L4 views). No dependency on MainWindow (constructed with plain
callbacks), so they stay independently testable."""

from __future__ import annotations

import json
import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, cast

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

from qtpy.QtCore import QDateTime, QRect, Qt, QTimer, Signal
from qtpy.QtGui import QColor, QIcon, QImage, QPainter, QPen, QPixmap
from qtpy.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.devicenames import local_facts, natural_key
from ..core.manager import DeviceManager
from ..core.device import DeviceDescriptor, RateMode, SinkKind, is_simulated
from ..core.reading import status_text
from ..core.recording import EARLIEST_T, LONG_RECORDING_S
from ..vision.detector import (
    DECIMAL_LABELS, FAIL_LABELS, PARSE_LABELS, WHITELIST_PRESETS, Detector,
)
from ..vision.ocr import available_engines, ocr_backend, qimage_to_rgb
from ._common import (CHANNEL_COLOR_NAMES, CHANNEL_COLORS, FLAG_COLOR, STATUS_COLORS,
                      app_settings, clear_layout, clock_text, color_for, fmt,
                      recording_entry, span_text)
from .taglock import lock_tip, tag_lock
from .workspace import Dashboard, source_groups
from ..core.tag import (GROUP_AXES, MEDIA, RECORDING, SEVERITIES, SUGGESTED_KINDS, TAG,
                        group_key, group_keys)
from ..core.tag import color_for as tag_color
from ..core.tag import NO_SAMPLE
from ..core.reserved import (LAB_LABEL, RESERVED_KIND, is_reserved_project_id,
                             is_reserved_tag_kind, lab_tip)

log = logging.getLogger("ferrodac.docks")


# --------------------------------------------------------------------------- #
#  Source card (right dock) — live value + routing dropdown
# --------------------------------------------------------------------------- #
def _origin_badge(port):
    """(text, fg, bg) for a small pill showing where a source's data comes from —
    so a card is never ambiguous about local vs a remote client vs stored/derived."""
    kind = getattr(port, "kind", "device")
    if kind == "remote":
        return ("☁ Cloud", "#58a6ff", "#102132")     # streamed by a remote client
    if kind == "historic":
        return ("🕓 Stored", "#8b96a5", "#1a1f2a")     # from the store, no live device
    if kind == "virtual":
        return (("ƒ Derived", "#d2a8ff", "#221a2e") if getattr(port, "proc_id", "")
                else ("⌁ Input", "#e3b341", "#282112"))
    return ("⬤ Local", "#3fb950", "#13251a")           # a device on this machine


class SourceCard(QFrame):
    """One source port (device output or virtual input), with a Route dropdown
    listing datatype-compatible sinks."""

    def __init__(self, port, color, sinks, routed, on_route, on_settings=None,
                 parent=None):
        super().__init__(parent)
        self.key = port.key
        self.settings_button = None
        self.unit = port.unit or ""
        self.dtype = port.dtype
        self.online = getattr(port, "online", True)
        self._color = color
        self._flagged = False            # value_label shows a condition, in amber
        self.setObjectName("SourceCard")
        border = "#232a38" if self.online else "#3a2f24"
        self.setStyleSheet(
            "#SourceCard { background:#171c26; border:1px solid " + border + ";"
            " border-radius:8px; }"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(2)

        top = QHBoxLayout()
        top.setSpacing(6)
        swatch = QLabel()
        swatch.setFixedSize(10, 10)
        swatch.setStyleSheet(f"background:{color}; border-radius:5px;")
        name = QLabel(port.name)
        name.setStyleSheet("font-weight:700;")
        given = getattr(port, "given", "")
        if given:                                     # relabelled by the project
            name.setToolTip(f"Device name: {given}")
        self.name_label = name
        top.addWidget(swatch)
        top.addWidget(name)
        top.addStretch(1)

        btext, bfg, bbg = _origin_badge(port)         # local / cloud / stored / derived
        badge = QLabel(btext)
        badge.setStyleSheet(
            f"color:{bfg}; background:{bbg}; border-radius:6px; padding:1px 6px;"
            " font-size:10px; font-weight:700;")
        top.addWidget(badge)

        route = QToolButton()
        route.setText("Route ▾")
        route.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(route)
        if sinks:
            for skey, title in sinks:
                act = menu.addAction(title)
                act.setCheckable(True)
                act.setChecked(skey in routed)
                act.toggled.connect(lambda on, skey=skey: on_route(skey, on))
        else:
            a = menu.addAction("(no compatible sinks)")
            a.setEnabled(False)
        route.setMenu(menu)
        top.addWidget(route)
        # ⚙ the channel's OWN settings (the name this project shows for it) — for
        # device, hub-remote and stored channels; a virtual input is named by its
        # panel. The device's config/control ⚙ sits on the device header above.
        if on_settings is not None and port.kind in ("device", "remote", "historic"):
            cfg = QToolButton()
            cfg.setText("⚙")
            cfg.setToolTip("Channel settings — the name and colour this project "
                           "shows for it")
            cfg.clicked.connect(lambda _=False, key=port.key: on_settings(key))
            top.addWidget(cfg)
            self.settings_button = cfg
        lay.addLayout(top)

        # the device (origin) on its own clear line — two devices' identically-named
        # channels (both "Pirani") are told apart, and a remote card names its device.
        origin = (port.origin or "").strip()
        if origin and (port.qual or origin.lower() not in port.name.lower()):
            dev = QLabel(port.device_title)
            dev.setStyleSheet("color:#aeb8c6; font-size:11px;")
            dev.setToolTip(port.identity or f"Device: {origin}")
            lay.addWidget(dev)

        self.value_label = QLabel("—")
        self.value_label.setStyleSheet(
            f"color:{color}; font-family:monospace; font-size:15px;"
        )
        lay.addWidget(self.value_label)

        bits = [port.dtype]
        if self.unit:
            bits.append(self.unit)
        if not self.online:
            bits.append("offline")
        sub = QLabel("  ·  ".join(bits))
        sub.setStyleSheet("color:#7f8a99; font-size:10px;")
        lay.addWidget(sub)
        if not self.online:
            self.value_label.setText("offline")
            self.value_label.setStyleSheet(
                "color:#caa472; font-family:monospace; font-size:15px;")

    def set_value(self, text: str) -> None:
        self.value_label.setText(text)

    def set_live(self, value, status: int = 0) -> None:
        """Show the latest reading; a scalar whose instrument reports a condition
        (status_text, e.g. "Underrange") shows that word instead of "—"."""
        if not self.online:
            return
        if self.dtype == "image":
            if isinstance(value, QImage) and not value.isNull():
                self.value_label.setText(f"▷ {value.width()}×{value.height()}")
            else:
                self.value_label.setText("▷ live")
        elif self.dtype == "trace":
            if hasattr(value, "peak"):
                self.value_label.setText(
                    f"▆ {len(value)} pts · max {fmt(value.peak, self.unit)}")
            else:
                self.value_label.setText("▆ trace")
        elif self.dtype == "string":
            self.value_label.setText(str(value) if value not in (None, "") else "—")
        else:                                         # a scalar
            word = status_text(status)
            self._set_flagged(bool(word))
            if word:
                self.value_label.setText(word)
            elif isinstance(value, bool):
                self.value_label.setText("on" if value else "off")
            else:
                self.value_label.setText(fmt(value, self.unit))

    def _set_flagged(self, on: bool) -> None:
        """The value in amber while it names a condition (as every other display
        draws one), the channel's colour otherwise. Restyled only when that
        changes: set_live runs on every live tick."""
        if on != self._flagged:
            self._flagged = on
            self.value_label.setStyleSheet(
                f"color:{FLAG_COLOR if on else self._color}; font-family:monospace;"
                " font-size:15px;")


# --------------------------------------------------------------------------- #
#  Device card (left dock)
# --------------------------------------------------------------------------- #
class DeviceCard(QFrame):
    def __init__(self, desc: DeviceDescriptor, active: bool, on_action,
                 on_configure=None, awaiting=False, parent=None, *, qual: str = ""):
        """``qual``: what tells the device from another of the same name (DESIGN §6.2),
        on a line of its own: the header row is full."""
        super().__init__(parent)
        self.desc = desc
        self.setObjectName("DeviceCard")
        self.setStyleSheet(
            "#DeviceCard { background:#171c26; border:1px solid #232a38;"
            " border-radius:10px; }"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(5)

        header = QHBoxLayout()
        header.setSpacing(8)
        dot = QLabel("●")
        dot.setStyleSheet(f"color:{STATUS_COLORS.get(desc.status, '#7f8a99')};")
        title = QLabel(desc.name)
        title.setStyleSheet("font-size:14px; font-weight:700;")
        sub = QLabel(f"{desc.driver} · {desc.interface.kind}")
        sub.setStyleSheet("color:#7f8a99;")
        header.addWidget(dot)
        header.addWidget(title)
        header.addWidget(sub)
        header.addStretch(1)
        if awaiting:                    # a device→app→device request is open (core.interaction)
            wait = QLabel("⏳ awaiting operator")
            wait.setStyleSheet("color:#ffd54f; font-weight:700; font-size:11px;")
            wait.setToolTip("This device asked the operator a question — answer it in "
                            "the Requests inbox")
            header.addWidget(wait)
        if active and on_configure is not None and (desc.sinks or desc.options):
            cfg = QPushButton("Configure…")
            cfg.clicked.connect(lambda: on_configure(desc.instance_id))
            header.addWidget(cfg)
        btn = QPushButton("Add" if not active else "Remove")
        btn.setFixedWidth(84)
        btn.clicked.connect(lambda: on_action(desc.instance_id))
        header.addWidget(btn)
        lay.addLayout(header)
        if qual:
            which = QLabel(qual)
            which.setObjectName("WhichDevice")
            which.setStyleSheet("font-size:12px; font-weight:700; color:#aeb8c6;")
            lay.addWidget(which)

        bits = [desc.status.value]
        if desc.firmware:
            bits.append(f"fw {desc.firmware}")
        if desc.hardware_id:
            bits.append(desc.hardware_id)
        port = local_facts(desc, bench="").port if qual else ""
        if port and port not in qual:       # told apart by something else, a serial say:
            bits.append(port)               # which cable it is on is still asked here
        if desc.last_error:
            bits.append(f"⚠ {desc.last_error}")
        n = len(desc.sources)
        if n:
            bits.append(f"{n} source{'s' if n != 1 else ''}")
        info = QLabel("   ·   ".join(bits))
        info.setStyleSheet("color:#8b95a4; font-size:11px;")
        if is_simulated(desc):
            # a fake_* dev/test device, not an instrument: badged on the status row
            # (the header row is already full at the default window width)
            row = QHBoxLayout()
            row.setSpacing(8)
            sim = QLabel("SIM")
            sim.setObjectName("SimBadge")
            sim.setStyleSheet("#SimBadge { color:#d2a8ff; background:#221a2e;"
                              " border-radius:6px; padding:0 5px; font-size:10px;"
                              " font-weight:700; }")
            sim.setToolTip("Simulated device: no hardware behind it")
            row.addWidget(sim)
            row.addWidget(info)
            row.addStretch(1)
            lay.addLayout(row)
        else:
            lay.addWidget(info)


# --------------------------------------------------------------------------- #
#  Configuration dialog (generated from the descriptor)
# --------------------------------------------------------------------------- #
def sink_value_text(value, unit: str = "") -> str:
    """A sink value for display: on/off for a toggle, a number with its unit, the
    text of an enum, "—" for None."""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, (int, float)):
        return f"{value:g} {unit}".rstrip()
    return str(value)


def sink_units(desc) -> dict:
    """sink_id -> unit (from the sink's first param), for sink_value_text."""
    if desc is None:
        return {}
    return {s.id: (getattr(s.params[0], "unit", "") or "") if s.params else ""
            for s in desc.sinks}


_SETPOINT_HINT = "Enter a finite number (e.g. 12.5)"


def _parse_setpoint_text(text: str) -> float | None:
    """The number typed into a setpoint edit, or None when it is not one: garbage,
    an empty field, and also 'nan', 'inf' and overflowing input such as '1e999',
    which float() accepts but no instrument should be sent. Plain float() rather
    than a QDoubleValidator, which follows the locale (a comma decimal separator
    under de/CH). No range check: the core clamps to the sink's limits."""
    try:
        val = float(text.strip())
    except (ValueError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def _flag_input(edit: QLineEdit, msg: str) -> None:
    """Mark ``edit`` invalid with ``msg`` as its tooltip and a red border, or clear
    the mark when ``msg`` is empty. The ``invalid`` property mirrors the state."""
    edit.setProperty("invalid", bool(msg))
    edit.setToolTip(msg)
    edit.setStyleSheet("border:1px solid #f85149;" if msg else "")


class ConfigDialog(QDialog):
    def __init__(self, manager: DeviceManager, instance_id: str, parent=None,
                 heading: str = ""):
        """``heading``: the device's name as the dialog's first line shows it (with
        what tells it from a same-named one); "" = its plain name."""
        super().__init__(parent)
        self.manager = manager
        self.instance_id = instance_id
        self._heading = heading
        self.setWindowTitle("Configure device")
        self.setMinimumWidth(440)
        self._setpoint_labels: dict[str, tuple] = {}
        self._setpoint_edits: dict[str, QLineEdit] = {}   # sink_id -> SETPOINT entry
        self._sink_widgets: dict[str, QWidget] = {}       # TOGGLE/ENUM widgets only
        self._option_edits: dict[str, QLineEdit] = {}     # key -> text-option entry
        self._saved_card = None            # "Saved outputs (not applied)", if any pending
        self._saved_names: dict[str, str] = {}   # sink_id -> name of the last apply
        self._info = QLabel()
        self._info.setStyleSheet("color:#8b95a4; font-size:11px;")
        self._info.setWordWrap(True)
        self._build(manager.descriptor(instance_id))
        manager.active_changed.connect(self._refresh)

    def _build(self, desc: DeviceDescriptor) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(10)
        title = QLabel(self._heading or (desc.name if desc else self.instance_id))
        title.setStyleSheet("font-size:15px; font-weight:700;")
        root.addWidget(title)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("Name"))
        self._name_edit = QLineEdit(desc.name if desc else "")
        name_row.addWidget(self._name_edit, 1)
        rn = QPushButton("Rename")
        rn.clicked.connect(
            lambda: self.manager.rename(
                self.instance_id, self._name_edit.text().strip() or self.instance_id
            )
        )
        name_row.addWidget(rn)
        root.addLayout(name_row)
        root.addWidget(self._info)

        if desc and desc.rate and desc.rate.mode == RateMode.SETTABLE:
            srow = QHBoxLayout()
            srow.addWidget(QLabel("Sample rate"))
            spin = QDoubleSpinBox()
            spin.setRange(desc.rate.min_hz or 0.01, desc.rate.max_hz or 1000.0)
            spin.setDecimals(2)
            spin.setSingleStep(0.1)
            spin.setSuffix(" Hz")
            spin.setValue(desc.rate_hz or desc.rate.default_hz or 1.0)
            spin.valueChanged.connect(
                lambda hz: self.manager.set_rate(self.instance_id, hz)
            )
            srow.addWidget(spin)
            srow.addStretch(1)
            root.addLayout(srow)

        # a driver may ship a dedicated config panel (registered by driver name); it
        # AUGMENTS this dialog (embedded below) and can opt to own the options itself.
        from .device_config import DEVICE_CONFIG_WIDGETS, DeviceConfigController
        panel_cls = DEVICE_CONFIG_WIDGETS.get(desc.driver) if desc else None
        owns_options = bool(panel_cls and getattr(panel_cls, "owns_options", False))

        if desc and desc.options and not owns_options:
            for opt in desc.options:
                orow = QHBoxLayout()
                orow.addWidget(QLabel(opt.name))
                kind = getattr(opt, "kind", "choice")
                if kind in ("text", "secret"):       # free-text / masked (server, key…)
                    edit = QLineEdit(str(opt.value or ""))
                    if kind == "secret":
                        edit.setEchoMode(QLineEdit.Password)
                    edit.setPlaceholderText(opt.name)
                    if kind == "text":
                        self._option_edits[opt.key] = edit
                    edit.editingFinished.connect(
                        lambda e=edit, key=opt.key: self._set_text_option(key, e)
                    )
                    orow.addWidget(edit, 1)
                else:                                # a dropdown over choices
                    combo = QComboBox()
                    for value, label in opt.choices:
                        combo.addItem(label, value)
                    ix = combo.findData(opt.value)
                    if ix >= 0:
                        combo.setCurrentIndex(ix)
                    combo.currentIndexChanged.connect(
                        lambda _i, c=combo, key=opt.key:
                        self.manager.set_option(self.instance_id, key, c.currentData())
                    )
                    orow.addWidget(combo, 1)
                root.addLayout(orow)

        self._sinks_box = QVBoxLayout()     # the sink section, rebuilt by _show_sinks
        self._sinks_box.setSpacing(root.spacing())
        root.addLayout(self._sinks_box)
        self._sinks_shown: tuple = ()
        self._show_sinks(desc.sinks if desc else [])

        if self.manager.saved_outputs(self.instance_id):
            root.addWidget(self._build_saved_card())

        self._driver_panel = None
        if panel_cls is not None:
            sep = QFrame()
            sep.setFrameShape(QFrame.HLine)
            sep.setStyleSheet("color:#232a38;")
            root.addWidget(sep)
            self._driver_panel = panel_cls(
                DeviceConfigController(self.manager, self.instance_id))
            root.addWidget(self._driver_panel)
            self._driver_panel.refresh(desc)

        btnrow = QHBoxLayout()
        meta = QPushButton("📝 Notes & journal…")
        meta.setToolTip("Describe this device's setup + lab-journal fields "
                        "(notes, calibration, asset tag)")
        meta.clicked.connect(self._edit_meta)
        btnrow.addWidget(meta)
        btnrow.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        btnrow.addWidget(close)
        root.addLayout(btnrow)
        self._update_info(desc)

    def _option_text(self, key: str) -> str | None:
        """The text the device's option ``key`` shows (as the edit is filled), or
        None when the device or the option is gone."""
        desc = self.manager.descriptor(self.instance_id)
        opt = next((o for o in desc.options if o.key == key), None) if desc else None
        return None if opt is None else str(opt.value or "")

    def _set_text_option(self, key: str, edit: QLineEdit) -> None:
        """A text/secret entry's editingFinished: set the option. A text option is not
        set again to the value it holds (editingFinished also fires when focus merely
        leaves the entry); _refresh keeps its entry on the device's value."""
        text = edit.text().strip()
        if key in self._option_edits and text == self._option_text(key):
            return
        self.manager.set_option(self.instance_id, key, text)

    def _edit_meta(self) -> None:
        win = self.parent()
        if win is not None and hasattr(win, "_open_device_meta"):
            win._open_device_meta(self.instance_id)

    def _show_sinks(self, sinks) -> None:
        """(Re)build the sink section when the device's sinks are not the ones it shows:
        a driver may add some while the dialog is open (a gauge plugged into a TPG 256 A).
        Their values are _refresh's; unchanged sinks keep their widgets."""
        shown = tuple((s.id, s.name, s.kind, s.params) for s in sinks)
        if shown == self._sinks_shown:
            return
        self._sinks_shown = shown
        for known in (self._sink_widgets, self._setpoint_labels, self._setpoint_edits):
            known.clear()
        while self._sinks_box.count():
            old = self._sinks_box.takeAt(0).widget()
            old.hide()
            old.deleteLater()
        if not sinks:
            return
        hdr = QLabel("Sinks")
        hdr.setStyleSheet("font-weight:700; margin-top:2px;")
        self._sinks_box.addWidget(hdr)
        card = QFrame()
        card.setObjectName("SinkCard")
        card.setStyleSheet(
            "#SinkCard { background:#171c26; border:1px solid #232a38;"
            " border-radius:8px; }"
        )
        grid = QGridLayout(card)
        grid.setContentsMargins(10, 8, 10, 8)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        for r, s in enumerate(sinks):
            lbl = QLabel(s.name)
            lbl.setStyleSheet("font-weight:600;")
            grid.addWidget(lbl, r, 0)
            grid.addWidget(self._sink_widget(s), r, 1)
        self._sinks_box.addWidget(card)

    def _sink_widget(self, s) -> QWidget:
        iid = self.instance_id
        if s.kind == SinkKind.ACTION:
            b = QPushButton(f"Trigger {s.name}")
            b.clicked.connect(lambda _=False, sid=s.id: self.manager.write(iid, sid))
            return b
        if s.kind == SinkKind.TOGGLE:
            chk = QCheckBox("on")
            chk.setChecked(bool(s.value))
            chk.toggled.connect(lambda on, sid=s.id: self.manager.write(iid, sid, on))
            self._sink_widgets[s.id] = chk
            return chk
        if s.kind == SinkKind.ENUM:
            combo = QComboBox()
            opts = list(s.params[0].options) if s.params else []
            combo.addItems(opts)
            if s.value in opts:
                combo.setCurrentText(s.value)
            combo.currentTextChanged.connect(
                lambda txt, sid=s.id: self.manager.write(iid, sid, txt)
            )
            self._sink_widgets[s.id] = combo
            return combo
        unit = s.params[0].unit if s.params else ""
        edit = QLineEdit("" if s.value is None else f"{s.value:g}")
        edit.setFixedWidth(110)
        apply = QPushButton("Apply")
        cur = QLabel()
        cur.setStyleSheet("color:#8b95a4; font-size:11px;")
        self._setpoint_labels[s.id] = (cur, unit)
        self._setpoint_edits[s.id] = edit
        self._set_current_label(cur, s.value, unit)

        def _apply(_=False, sid=s.id, e=edit):
            val = _parse_setpoint_text(e.text())
            if val is None:                    # not written: flag the entry instead
                _flag_input(e, _SETPOINT_HINT)
                return
            _flag_input(e, "")
            self.manager.write(iid, sid, val)

        apply.clicked.connect(_apply)
        edit.returnPressed.connect(_apply)
        host = QWidget()
        cell = QHBoxLayout(host)
        cell.setContentsMargins(0, 0, 0, 0)
        cell.addWidget(edit)
        cell.addWidget(QLabel(unit))
        cell.addWidget(apply)
        cell.addWidget(cur)
        cell.addStretch(1)
        return host

    # -- saved outputs: a restore remembers sink values, only the operator writes them --
    def _build_saved_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("SavedOutputsCard")
        card.setStyleSheet(
            "#SavedOutputsCard { background:#221d12; border:1px solid #5a4a1f;"
            " border-radius:8px; }"
        )
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(6)
        hdr = QLabel("Saved outputs (not applied)")
        hdr.setStyleSheet("font-weight:700; color:#e3b341;")
        hdr.setToolTip("Values saved with the session. Restoring a session never "
                       "writes them to the instrument; apply them here.")
        lay.addWidget(hdr)
        self._saved_list = QLabel()
        self._saved_list.setTextFormat(Qt.PlainText)
        self._saved_list.setWordWrap(True)
        lay.addWidget(self._saved_list)
        self._saved_status = QLabel()
        self._saved_status.setWordWrap(True)
        self._saved_status.setStyleSheet("color:#f85149; font-size:11px;")
        self._saved_status.hide()
        lay.addWidget(self._saved_status)
        row = QHBoxLayout()
        self._saved_apply = QPushButton("Apply saved outputs…")
        self._saved_apply.setToolTip("Write the saved values: setpoints and selections "
                                     "first, toggles last")
        self._saved_apply.clicked.connect(self._apply_saved_outputs)
        row.addWidget(self._saved_apply)
        discard = QPushButton("Discard")
        discard.setToolTip("Forget the saved values without writing them")
        discard.clicked.connect(self._discard_saved_outputs)
        row.addWidget(discard)
        row.addStretch(1)
        lay.addLayout(row)
        self._saved_card = card
        self._refresh_saved_card()
        return card

    def _saved_lines(self, items) -> list[str]:
        units = sink_units(self.manager.descriptor(self.instance_id))
        return [f"{name}: {sink_value_text(cur, units.get(sid, ''))} → "
                f"{sink_value_text(saved, units.get(sid, ''))}"
                for sid, name, saved, cur in items]

    def _refresh_saved_card(self) -> None:
        """Re-list the saved outputs that still differ; hide the card when none do."""
        if self._saved_card is None:
            return
        items = self.manager.saved_outputs(self.instance_id)
        if not items:
            self._saved_card.hide()
            return
        self._saved_list.setText("\n".join(self._saved_lines(items)))
        self._saved_card.show()

    def _apply_saved_outputs(self) -> None:
        items = self.manager.saved_outputs(self.instance_id)
        if not items:
            self._refresh_saved_card()
            return
        lines = "\n".join(f"  {ln}" for ln in self._saved_lines(items))
        if QMessageBox.question(
                self, "Apply saved outputs",
                f"Write these saved values to the instrument, in this order?\n\n"
                f"{lines}\n\nSetpoints and selections are written first, toggles last.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self._saved_names = {sid: name for sid, name, *_ in items}
        self._saved_apply.setEnabled(False)
        self._saved_status.hide()
        win = self.parent()                 # captured now: the dialog may close meanwhile
        self.manager.apply_saved_outputs(
            self.instance_id, sink_ids=[sid for sid, *_ in items],
            on_result=lambda results, win=win: self._on_saved_applied(results, win))

    def _on_saved_applied(self, results, win=None) -> None:
        """apply_saved_outputs finished (GUI thread): show the failures in red, in the
        status bar of ``win`` and, while the dialog is still open, in the card."""
        failed = [(self._saved_names.get(sid, sid), msg)
                  for sid, ok, msg in results if not ok]
        msg = ("Saved outputs: write failed — "
               + "; ".join(f"{name}: {m}" for name, m in failed)) if failed else ""
        if failed and win is not None and hasattr(win, "statusBar"):
            try:
                win.statusBar().showMessage(f"⚠ {msg}", 10000)
            except RuntimeError:            # the window is gone (shutdown)
                pass
        try:
            self._saved_apply.setEnabled(True)
            self._saved_status.setText(msg)
            self._saved_status.setVisible(bool(failed))
            self._refresh_saved_card()
        except RuntimeError:                # the dialog was closed (deleted) meanwhile
            pass

    def _discard_saved_outputs(self) -> None:
        self.manager.discard_saved_outputs(self.instance_id)
        self._refresh_saved_card()

    @staticmethod
    def _set_current_label(label: QLabel, value, unit: str) -> None:
        v = "—" if value is None else f"{value:g}"
        label.setText(f"current: {v} {unit}".rstrip())

    def _update_info(self, desc: DeviceDescriptor) -> None:
        if desc is None:
            return
        bits = [f"driver {desc.driver}", f"iface {desc.interface.kind}"]
        if desc.interface.params:
            bits.append(", ".join(f"{k}={v}" for k, v in desc.interface.params.items()))
        if desc.hardware_id:
            bits.append(desc.hardware_id)
        if desc.firmware:
            bits.append(f"fw {desc.firmware}")
        bits.append(f"status: {desc.status.value}")
        if desc.last_error:
            bits.append(f"⚠ {desc.last_error}")
        self._info.setText("   ·   ".join(bits))

    def _refresh(self) -> None:
        if not self.manager.is_active(self.instance_id):
            self.close()
            return
        desc = self.manager.descriptor(self.instance_id)
        if desc is None:
            return
        self._update_info(desc)
        self._refresh_saved_card()
        if getattr(self, "_driver_panel", None) is not None:
            self._driver_panel.refresh(desc)
        for opt in desc.options:            # the device's value (e.g. read back after a
            edit = self._option_edits.get(opt.key)    # set), unless it is being typed
            text = str(opt.value or "")
            if edit is not None and not edit.hasFocus() and edit.text() != text:
                edit.blockSignals(True)
                edit.setText(text)
                edit.blockSignals(False)
        self._show_sinks(desc.sinks)
        for s in desc.sinks:
            w = self._sink_widgets.get(s.id)
            if s.kind == SinkKind.SETPOINT and s.id in self._setpoint_labels:
                lbl, unit = self._setpoint_labels[s.id]
                self._set_current_label(lbl, s.value, unit)
            elif s.kind == SinkKind.TOGGLE and w is not None:
                w.blockSignals(True)
                w.setChecked(bool(s.value))
                w.blockSignals(False)
            elif s.kind == SinkKind.ENUM and w is not None and s.value:
                w.blockSignals(True)
                w.setCurrentText(s.value)
                w.blockSignals(False)

    def closeEvent(self, event):  # noqa: N802
        try:
            self.manager.active_changed.disconnect(self._refresh)
        except Exception:
            pass
        super().closeEvent(event)


class RemoteControlDialog(QDialog):
    """Control a HUB device's sinks over the wire (DESIGN §5.3). The remote analog of
    ConfigDialog's sink section: the same SETPOINT/TOGGLE/ENUM/ACTION widgets, but
    each dispatches through `send_command(sink_id, value)` (→ HubViewer.SendCommand)
    instead of the local manager. The device's readback source (on the chart) shows
    the effect (§7.5). Device OPTIONS over the hub (a Configure RPC) are a later
    milestone — this surfaces control inputs only."""

    def __init__(self, uuid, name, sinks, options, send_command, send_config,
                 dashboard=None, parent=None, heading: str = ""):
        super().__init__(parent)
        heading = heading or name          # with what tells it from a same-named one
        self._uuid = uuid
        self._send = send_command
        self._config = send_config
        self._dashboard = dashboard        # for LIVE refresh on a re-announce
        self._sink_widgets: dict = {}      # sink_id -> TOGGLE/ENUM widget (live state)
        self._setpoint_edits: dict = {}    # sink_id -> SETPOINT entry (never refreshed)
        self._option_widgets: dict = {}    # option key -> widget
        self.setWindowTitle(f"Config · {heading}")
        lay = QVBoxLayout(self)
        head = QLabel(f"{heading}   ·   hub device")
        head.setStyleSheet("font-weight:700;")
        lay.addWidget(head)
        note = QLabel("Changes are applied on the owning agent over the hub; the "
                      "readback / re-announced descriptor shows the result.")
        note.setWordWrap(True)
        note.setStyleSheet("color:#8b95a4; font-size:11px;")
        lay.addWidget(note)

        nrow = QHBoxLayout()                          # rename (§5.3 configure)
        nrow.addWidget(QLabel("Name"))
        self._name_edit = QLineEdit(name)
        nrow.addWidget(self._name_edit, 1)
        rn = QPushButton("Rename")
        rn.clicked.connect(
            lambda: self._configure(rename=self._name_edit.text().strip() or name))
        nrow.addWidget(rn)
        lay.addLayout(nrow)

        if options:                                   # config params (Configure RPC)
            lay.addWidget(self._section("Options"))
            oform = QFormLayout()
            for o in options:
                oform.addRow(o.name, self._option_widget(o))
            lay.addLayout(oform)

        if sinks:                                     # control inputs (SendCommand)
            lay.addWidget(self._section("Controls"))
            sform = QFormLayout()
            for s in sinks:
                sform.addRow(s.name, self._sink_widget(s))
            lay.addLayout(sform)

        if not sinks and not options:
            empty = QLabel("This device exposes no controls or options.")
            empty.setStyleSheet("color:#8b95a4;")
            lay.addWidget(empty)

        # LIVE refresh: when the device re-announces (a command from us or elsewhere,
        # or an external state change the driver reads back), update toggles/menus in
        # place so the dialog reflects real state — mirrors the local ConfigDialog.
        if dashboard is not None:
            dashboard.ports_changed.connect(self._on_ports_changed)

        row = QHBoxLayout()
        row.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        row.addWidget(close)
        lay.addLayout(row)

    @staticmethod
    def _section(text) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet("font-weight:700; margin-top:6px; color:#c7d0dc;")
        return lbl

    def _configure(self, **kw) -> None:
        if self._config is not None:
            self._config(self._uuid, **kw)

    def _on_ports_changed(self) -> None:
        """The device re-announced → reflect its current sink/option state."""
        if self._dashboard is None:
            return
        self._apply_state(self._dashboard.remote_sinks(self._uuid),
                          self._dashboard.remote_options(self._uuid))

    def _apply_state(self, sinks, options) -> None:
        """Update toggles + menus to the latest values WITHOUT re-sending (block
        signals) and WITHOUT clobbering a text/setpoint field the user may be editing."""
        by_id = {s.id: s for s in sinks}
        for sid, w in self._sink_widgets.items():
            s = by_id.get(sid)
            if s is None:
                continue
            w.blockSignals(True)
            if isinstance(w, QCheckBox):
                w.setChecked(bool(s.value))
            elif isinstance(w, QComboBox) and s.value is not None:
                i = w.findText(str(s.value))
                if i >= 0:
                    w.setCurrentIndex(i)
            w.blockSignals(False)
        by_key = {o.key: o for o in options}
        for key, w in self._option_widgets.items():
            o = by_key.get(key)
            if o is None or not isinstance(w, QComboBox):
                continue
            w.blockSignals(True)
            i = w.findData(o.value)
            if i >= 0:
                w.setCurrentIndex(i)
            w.blockSignals(False)

    def closeEvent(self, ev):  # noqa: N802
        if self._dashboard is not None:
            try:
                self._dashboard.ports_changed.disconnect(self._on_ports_changed)
            except (RuntimeError, TypeError):
                pass
        super().closeEvent(ev)

    def _option_widget(self, o) -> QWidget:
        if o.kind == "choice":
            combo = QComboBox()
            vals = []
            for c in (o.choices or ()):
                combo.addItem(str(c[1]), c[0])
                vals.append(c[0])
            if o.value in vals:
                combo.setCurrentIndex(vals.index(o.value))
            combo.currentIndexChanged.connect(
                lambda _i, cb=combo, key=o.key:
                self._configure(option=(key, cb.currentData())))
            self._option_widgets[o.key] = combo
            return combo
        edit = QLineEdit("" if o.value is None else str(o.value))   # text / secret
        if o.kind == "secret":
            edit.setEchoMode(QLineEdit.Password)
            edit.setPlaceholderText("(unchanged)")
        apply = QPushButton("Apply")

        def _apply(_=False, key=o.key, e=edit):
            self._configure(option=(key, e.text()))

        apply.clicked.connect(_apply)
        edit.returnPressed.connect(_apply)
        host = QWidget()
        cell = QHBoxLayout(host)
        cell.setContentsMargins(0, 0, 0, 0)
        cell.addWidget(edit, 1)
        cell.addWidget(apply)
        return host

    def _write(self, sink_id, value) -> None:
        if self._send is not None:
            self._send(self._uuid, sink_id, value)

    def _sink_widget(self, s) -> QWidget:
        if s.kind == SinkKind.ACTION:
            b = QPushButton(f"Trigger {s.name}")
            b.clicked.connect(lambda _=False, sid=s.id: self._write(sid, None))
            return b
        if s.kind == SinkKind.TOGGLE:
            chk = QCheckBox("on")
            chk.setChecked(bool(s.value))
            chk.toggled.connect(lambda on, sid=s.id: self._write(sid, on))
            self._sink_widgets[s.id] = chk           # reflect live state on re-announce
            return chk
        if s.kind == SinkKind.ENUM:
            combo = QComboBox()
            opts = list(s.params[0].options) if s.params else []
            combo.addItems(opts)
            if s.value in opts:
                combo.setCurrentText(s.value)
            combo.currentTextChanged.connect(
                lambda txt, sid=s.id: self._write(sid, txt))
            self._sink_widgets[s.id] = combo
            return combo
        unit = s.params[0].unit if s.params else ""      # SETPOINT
        edit = QLineEdit("" if s.value is None else f"{s.value:g}")
        edit.setFixedWidth(110)
        apply = QPushButton("Apply")
        self._setpoint_edits[s.id] = edit

        def _apply(_=False, sid=s.id, e=edit):
            val = _parse_setpoint_text(e.text())
            if val is None:                    # not sent: flag the entry instead
                _flag_input(e, _SETPOINT_HINT)
                return
            _flag_input(e, "")
            self._write(sid, val)

        apply.clicked.connect(_apply)
        edit.returnPressed.connect(_apply)
        host = QWidget()
        cell = QHBoxLayout(host)
        cell.setContentsMargins(0, 0, 0, 0)
        cell.addWidget(edit)
        cell.addWidget(QLabel(unit))
        cell.addWidget(apply)
        cell.addStretch(1)
        return host


# --------------------------------------------------------------------------- #
#  Devices panel (the Devices window's content)
# --------------------------------------------------------------------------- #
#: Per-machine settings of the Devices window (app_settings()).
SHOW_SIM_KEY = "devices/show_sim"      # bool, default off: simulated devices hidden
SPLIT_KEY = "devices/splitter"         # JSON [available, active, other clients] shares
_DEFAULT_SPLIT = (0.25, 0.5, 0.25)     # the old fixed 1/2/1 stretches
_SPLIT_SCALE = 10000                   # setSizes() units; QSplitter scales to its height


def load_split_ratios() -> list:
    """The Devices window's saved section proportions: three positive fractions that
    sum to 1, or the default 1/2/1 when none are saved or the value is unreadable."""
    raw = str(app_settings().value(SPLIT_KEY, "", type=str) or "")
    try:
        vals = [float(v) for v in json.loads(raw)] if raw else []
    except (TypeError, ValueError):            # not JSON, not a list of numbers
        vals = []
    if len(vals) != 3 or not all(math.isfinite(v) and v > 0 for v in vals):
        return list(_DEFAULT_SPLIT)
    total = sum(vals)
    return [v / total for v in vals]


class DevicesPanel(QWidget):
    """Available devices (this computer), Active devices and other clients' devices,
    each a section of a vertical splitter whose boundaries the user drags (the
    proportions are remembered per machine). Simulated devices are hidden unless
    "Show simulated devices" is ticked (also per machine); an active one always shows,
    badged SIM, so a running device never seems to vanish."""

    SPLIT_SAVE_MS = 400                  # a drag's last move → save the proportions

    def __init__(self, manager: DeviceManager, on_configure, hub=None,
                 interactions=None, parent=None, *, dashboard=None):
        """``dashboard``: tells same-named devices apart on their cards (DESIGN §6.2);
        without one they show their plain names."""
        super().__init__(parent)
        self.manager = manager
        self.on_configure = on_configure
        self._dashboard = dashboard
        self._hub = hub
        self._interactions = interactions   # PendingInteractions — the '⏳ awaiting' badge
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)
        # every bench has the fake_* devices (and 1.4 clients still advertise theirs),
        # so they crowd out the instruments: off by default
        self._show_sim = QCheckBox("Show simulated devices")
        self._show_sim.setToolTip("List the simulated (hardware-free) devices of this "
                                  "computer and of other clients. Active ones always show.")
        self._show_sim.setChecked(bool(app_settings().value(SHOW_SIM_KEY, False, type=bool)))
        self._show_sim.toggled.connect(self._on_show_sim)
        root.addWidget(self._show_sim)
        # opt-out: advertise our AVAILABLE devices to other clients (default on)
        self._share = QCheckBox("Share my available devices with other clients")
        self._share.setChecked(hub.share_devices if hub is not None else True)
        self._share.setVisible(hub is not None)
        if hub is not None:
            self._share.toggled.connect(hub.set_share_devices)
        root.addWidget(self._share)
        self._avail_label, _, self._avail_layout, avail_pane = self._section("Available")
        self._active_label, _, self._active_layout, active_pane = self._section("Active")
        # other clients' addable devices (grouped by client)
        self._remote_label, _, self._remote_layout, self._remote_pane = \
            self._section("Available on other clients")
        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.setObjectName("DevicesSplitter")
        self.splitter.setChildrenCollapsible(False)   # dragged small, never shut
        self.splitter.setHandleWidth(9)
        self.splitter.setStyleSheet(
            "#DevicesSplitter::handle { background:#232a38; margin:3px 36px;"
            " border-radius:1px; }"
            "#DevicesSplitter::handle:hover { background:#3a4a63; }"
            "#DevicesSplitter::handle:pressed { background:#58a6ff; }")
        for i, pane in enumerate((avail_pane, active_pane, self._remote_pane)):
            self.splitter.addWidget(pane)
            self.splitter.setCollapsible(i, False)
        self._restore_split()
        root.addWidget(self.splitter, 1)
        self._split_save = QTimer(self)
        self._split_save.setSingleShot(True)
        self._split_save.setInterval(self.SPLIT_SAVE_MS)
        self._split_save.timeout.connect(self.save_split)
        self.splitter.splitterMoved.connect(self._split_moved)
        manager.available_changed.connect(self._rebuild_available)
        manager.active_changed.connect(self._rebuild_active)
        if interactions is not None:            # an open/answered request → re-badge cards
            interactions.changed.connect(self._rebuild_active)
        if hub is not None:
            hub.remote_available_changed.connect(self._rebuild_remote)
        if dashboard is not None:
            dashboard.device_labels_changed.connect(self._refresh_names)
        self._rebuild_available()
        self._rebuild_active()
        self._rebuild_remote()

    def _section(self, title):
        """One splitter pane: a header over a scrolling list of cards. Its minimum
        height (the header plus a sliver of the list) keeps the header in view."""
        pane = QWidget()
        pv = QVBoxLayout(pane)
        pv.setContentsMargins(0, 2, 0, 0)
        pv.setSpacing(4)
        label = QLabel(title)
        label.setStyleSheet("font-size:12px; font-weight:700; color:#c7d0db;")
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setMinimumHeight(28)
        host = QWidget()
        v = QVBoxLayout(host)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        v.addStretch(1)
        scroll.setWidget(host)
        pv.addWidget(label)
        pv.addWidget(scroll, 1)
        return label, scroll, v, pane

    # -- simulated devices --
    def _on_show_sim(self, on: bool) -> None:
        app_settings().setValue(SHOW_SIM_KEY, bool(on))
        self._rebuild_available()
        self._rebuild_remote()

    def _offered(self, descs) -> "tuple[list, int]":
        """(the addable devices to list, how many simulated ones are hidden)."""
        descs = list(descs)
        if self._show_sim.isChecked():
            return descs, 0
        shown = [d for d in descs if not is_simulated(d)]
        return shown, len(descs) - len(shown)

    @staticmethod
    def _header(title: str, shown: int, hidden: int) -> str:
        note = f"  ·  {hidden} simulated hidden" if hidden else ""
        return f"{title}  ({shown}){note}"

    # -- section proportions --
    def _split_moved(self, _pos: int, _index: int) -> None:
        self._split_save.start()                 # (re)armed by every move of a drag

    def _restore_split(self) -> None:
        self.splitter.setSizes([round(r * _SPLIT_SCALE) for r in load_split_ratios()])

    def save_split(self) -> None:
        """Remember the sections' proportions, not their pixels, so they hold at any
        window height. A hidden section (nothing listed from other clients) keeps its
        saved share."""
        self._split_save.stop()
        sizes = self.splitter.sizes()
        shown = [i for i in range(self.splitter.count())
                 if not self.splitter.widget(i).isHidden()]
        if not shown or any(sizes[i] <= 0 for i in shown):
            return                               # not laid out yet: nothing to keep
        ratios = load_split_ratios()
        px = sum(sizes[i] for i in shown)
        budget = sum(ratios[i] for i in shown)
        for i in shown:
            ratios[i] = sizes[i] / px * budget
        app_settings().setValue(SPLIT_KEY, json.dumps([round(r, 4) for r in ratios]))

    def hideEvent(self, event) -> None:
        if self._split_save.isActive():          # closed right after a drag
            self.save_split()
        super().hideEvent(event)

    # -- the lists --
    def _qual(self, device_id: str) -> str:
        """What tells a running device from another of its name: its card has Configure
        and Remove. (One that is only offered has no channels yet: not told apart.)"""
        return self._dashboard.device_qual(device_id) if self._dashboard is not None else ""

    def _refresh_names(self) -> None:
        self._rebuild_active()
        self._rebuild_remote()

    def _rebuild_available(self):
        descs, hidden = self._offered(self.manager.available_descriptors())
        self._fill(self._avail_layout, descs, active=False)
        self._avail_label.setText(self._header("Available", len(descs), hidden))

    def _rebuild_active(self):
        descs = self.manager.active_descriptors()   # simulated too: running ones stay
        self._fill(self._active_layout, descs, active=True)
        self._active_label.setText(f"Active  ({len(descs)})")

    def _fill(self, layout, descs, active):
        clear_layout(layout)
        # user-initiated add (user=True → auto-curates its channels); remove as-is
        on_action = (self.manager.remove if active
                     else lambda iid: self.manager.add(iid, user=True))
        quals = {d.instance_id: self._qual(d.uuid or d.instance_id) if active else ""
                 for d in descs}
        for desc in sorted(descs, key=lambda d: (d.name, natural_key(quals[d.instance_id]))):
            awaiting = bool(active and self._interactions is not None
                            and self._interactions.has_pending(
                                getattr(desc, "uuid", None), desc.instance_id))
            layout.addWidget(
                DeviceCard(desc, active, on_action,
                           self.on_configure if active else None, awaiting=awaiting,
                           qual=quals[desc.instance_id])
            )
        layout.addStretch(1)

    def _rebuild_remote(self):
        """Other clients' devices, grouped by client. AVAILABLE ones show Add (ask that
        client to onboard it → it becomes an active remote device); the ACTIVE ones WE
        onboarded show Remove (ask that client to retire it → it drops off the hub).
        Simulated available ones follow the toggle; the active ones always show."""
        clear_layout(self._remote_layout)
        avail = self._hub.remote_available() if self._hub is not None else {}
        active = self._hub.active_remote() if self._hub is not None else {}
        total = hidden = 0
        for agent in sorted(set(avail) | set(active)):
            rows = []                                    # (kind, desc, uuid, qual)
            offered, n_hidden = self._offered(avail.get(agent, []))
            hidden += n_hidden
            for desc in sorted(offered, key=lambda d: d.name):
                rows.append(("add", desc, None, ""))
            rows += sorted((("remove", d, u, self._qual(u))
                            for u, d in active.get(agent, [])),
                           key=lambda r: (r[1].name, natural_key(r[3])))
            if not rows:
                continue
            hdr = QLabel(f"on {agent}")
            hdr.setStyleSheet("color:#8b95a4; font-size:11px; font-weight:700;"
                              " margin-top:4px;")
            self._remote_layout.addWidget(hdr)
            for kind, desc, uuid, qual in rows:
                if kind == "add":
                    on_action = (lambda iid, aid=agent:
                                 self._hub.request_add_remote(aid, iid))
                    self._remote_layout.addWidget(DeviceCard(desc, False, on_action))
                else:
                    on_action = (lambda _iid, u=uuid:
                                 self._hub.request_remove_remote(u))
                    self._remote_layout.addWidget(
                        DeviceCard(desc, True, on_action, qual=qual))
                total += 1
        self._remote_layout.addStretch(1)
        self._remote_label.setText(self._header("On other clients", total, hidden))
        # shown while another client offers something listed; only hidden simulated
        # ones would leave an empty section (the toggle at the top says why)
        show = self._hub is not None and total > 0
        if show == self._remote_pane.isHidden():
            if self._split_save.isActive():      # keep a drag that is not saved yet
                self.save_split()
            self._remote_pane.setVisible(show)
            if show:                             # back: at its saved share (a drag
                self._restore_split()            # while hidden shrank it to nothing)


class DeviceMetaDialog(QDialog):
    """Edit a device's lab-journal metadata: a prominent free-text NOTES field (the
    setup description, e.g. "RGA mounted to UHV-CTS SN:12345") plus the structured
    journal fields. User entries override what the device reports and are frozen
    alongside recorded data via the provenance change-log — so moving a sensor and
    updating its note keeps past data correctly labelled (DESIGN §5/§8.2)."""

    _FIELDS = [("manufacturer", "Manufacturer", "manufacturer"),
               ("model", "Model", "model"),
               ("serial", "Serial", "hardware_id"),
               ("firmware", "Firmware", "firmware"),
               ("cal_date", "Cal date", "cal_date"),
               ("cal_due", "Cal due", "cal_due"),
               ("cal_cert", "Cal cert", "cal_cert"),
               ("asset_tag", "Asset tag", "asset_tag")]

    def __init__(self, manager, instance_id, devmeta, on_saved=None,
                 focus_notes=False, parent=None, heading: str = ""):
        """``heading``: the device's name as the window's title shows it (with what
        tells it from a same-named one); "" = its plain name."""
        super().__init__(parent)
        from ..core.devicemeta import device_key
        self._iid = instance_id
        self._devmeta = devmeta
        self._on_saved = on_saved
        desc = manager.descriptor(instance_id)
        self._key = (device_key(desc) if desc else "") or instance_id
        self.setWindowTitle(
            f"Notes & journal — {heading or (desc.name if desc else instance_id)}")
        self.setMinimumWidth(460)
        user = devmeta.get(self._key)

        root = QVBoxLayout(self)
        root.setSpacing(8)
        intro = QLabel("Describe this device's current setup. Notes are kept with the "
                       "device and frozen alongside any data you record — so moving a "
                       "sensor and updating the note keeps past data labelled correctly.")
        intro.setWordWrap(True)
        intro.setStyleSheet("color:#8b95a4; font-size:11px;")
        root.addWidget(intro)

        lbl = QLabel("Notes / setup")
        lbl.setStyleSheet("font-weight:600;")
        root.addWidget(lbl)
        self._notes = QPlainTextEdit(user.get("notes", ""))
        self._notes.setPlaceholderText(
            "e.g. RGA mounted to UHV-CTS SN:12345 — chamber side, post-bake")
        self._notes.setFixedHeight(80)
        root.addWidget(self._notes)

        form = QFormLayout()
        self._edits = {}
        for key, label, attr in self._FIELDS:
            e = QLineEdit(user.get(key, ""))
            reported = getattr(desc, attr, None) if desc else None
            e.setPlaceholderText(f"{reported}  (reported by device)" if reported else "—")
            self._edits[key] = e
            form.addRow(label, e)
        root.addLayout(form)

        bb = QDialogButtonBox()
        bb.addButton("Save", QDialogButtonBox.AcceptRole)
        bb.addButton("Skip", QDialogButtonBox.RejectRole)
        bb.accepted.connect(self._save)
        bb.rejected.connect(self.reject)
        root.addWidget(bb)
        if focus_notes:
            self._notes.setFocus()

    def _save(self):
        fields = {k: e.text() for k, e in self._edits.items()}
        fields["notes"] = self._notes.toPlainText().strip()
        self._devmeta.set(self._key, fields)        # only non-empty user fields persist
        if self._on_saved is not None:
            self._on_saved()                        # refresh records → freeze on next flush
        self.accept()


def _hub_error_text(exc) -> str:
    """A failed hub call in a lab user's words: a gRPC timeout or an unreachable hub
    said plainly, anything else as its first line."""
    code = getattr(exc, "code", None)
    name = ""
    if callable(code):
        try:
            name = code().name
        except Exception:                              # noqa: BLE001 — a bare RpcError
            name = ""
    if not name:                                       # a task's message: the text
        text = str(exc)
        name = next((n for n in ("DEADLINE_EXCEEDED", "UNAVAILABLE") if n in text), "")
    if name == "DEADLINE_EXCEEDED":
        return "the hub did not answer in time"
    if name == "UNAVAILABLE":
        return "the hub cannot be reached"
    return (str(exc).splitlines() or [type(exc).__name__])[0]


class BackupFolderDialog(QDialog):
    """Pick (or create) a folder on the hub's backup store for a project — tree-browse
    via the Backup service. A folder used by another project can't be taken; re-selecting
    this project's own folder re-attaches. DESIGN §20 Phase 2.

    The hub calls run through ``run(fn, on_done, on_error, write=)`` — the app's
    ReadService (a listing) or TaskRunner (``write``: setting the folder), so they
    run OFF the GUI thread and the dialog stays responsive on a
    hung hub (each call has a 10 s deadline; it used to freeze the whole window that
    long). Without one (``run`` None: tests, headless) they run inline. While the
    hub is asked to use a folder the dialog cannot be cancelled: the hub applies
    the request whatever the dialog does, so the answer is shown, not dropped."""

    def __init__(self, client, project_id, project_name, parent=None, run=None):
        super().__init__(parent)
        self._client = client
        self._pid = project_id
        self._selected = ""
        self._run_fn = run
        self._setting = False                          # "Use this folder" is in flight
        self.result_detail = ""
        self.setWindowTitle(f"Hub backup folder — {project_name}")
        self.setMinimumSize(460, 440)
        root = QVBoxLayout(self)
        intro = QLabel("Choose where the hub mirrors this project. Drill in to browse, or "
                       "make a new folder. A folder used by another project can't be taken.")
        intro.setWordWrap(True)
        intro.setStyleSheet("color:#8b95a4; font-size:11px;")
        root.addWidget(intro)
        self._tree = QTreeWidget()
        self._tree.setHeaderHidden(True)
        self._tree.itemExpanded.connect(self._on_expand)
        self._tree.currentItemChanged.connect(self._on_select)
        root.addWidget(self._tree, 1)
        self._sel = QLabel("Selected: (root)")
        self._sel.setStyleSheet("font-size:11px; color:#c7d0db;")
        root.addWidget(self._sel)
        rowb = QHBoxLayout()
        newb = QPushButton("New folder…")
        newb.setToolTip("Name a new folder under the selected one; the hub creates it "
                        "when you use it")
        newb.clicked.connect(self._new_folder)
        rowb.addWidget(newb)
        rowb.addStretch(1)
        root.addLayout(rowb)
        bb = QDialogButtonBox()
        self._use_btn = bb.addButton("Use this folder", QDialogButtonBox.ButtonRole.AcceptRole)
        self._use_btn.setToolTip("Tell the hub to back this project up into the "
                                 "selected folder")
        self._cancel_btn = bb.addButton(QDialogButtonBox.StandardButton.Cancel)
        self._cancel_btn.setToolTip("Close without changing the backup folder")
        bb.accepted.connect(self._use)
        bb.rejected.connect(self.reject)
        root.addWidget(bb)
        self._fill(self._tree.invisibleRootItem(), "")

    def _run(self, fn, on_done, on_error, write: bool = False) -> None:
        """Run a hub call through the app's runner (off the GUI thread); its result
        is dropped when the dialog is gone by then. Inline without a runner.
        ``write``: it changes the hub (the dialog waits for it)."""
        def alive() -> bool:
            try:
                from shiboken6 import isValid
                return bool(isValid(self))
            except ImportError:
                return True

        def done(res):
            if alive():
                try:
                    on_done(res)
                except RuntimeError:                   # its tree row went meanwhile
                    log.debug("backup folder result dropped", exc_info=True)

        def failed(exc):
            if alive():
                try:
                    on_error(exc)
                except RuntimeError:
                    log.debug("backup folder error dropped", exc_info=True)

        if self._run_fn is None:
            try:
                res = fn()
            except Exception as exc:                   # noqa: BLE001 — shown
                failed(exc)
                return
            done(res)
            return
        self._run_fn(fn, done, failed, write=write)

    def _fill(self, parent_item, path):
        root = parent_item is self._tree.invisibleRootItem()
        parent_item.takeChildren()
        wait = QTreeWidgetItem(parent_item)
        wait.setText(0, "Asking the hub…")
        wait.setFlags(Qt.ItemFlag.NoItemFlags)
        wait.setToolTip(0, "Waiting for the hub to list its backup folders")

        def show(folders):
            parent_item.takeChildren()
            for f in folders:
                it = QTreeWidgetItem(parent_item)
                label = f["name"]
                if f["project_id"] == self._pid:
                    label += "   → (this project)"
                elif f["project_id"]:
                    label += f"   → {f['project_name'] or 'another project'}"
                it.setText(0, label)
                it.setData(0, Qt.ItemDataRole.UserRole, f)
                if f["has_children"]:
                    QTreeWidgetItem(it)                # placeholder → shows the expander

        def failed(exc):
            parent_item.takeChildren()
            if not root:                               # let a later expand ask again
                pay = parent_item.data(0, Qt.ItemDataRole.UserRole) or {}
                pay.pop("_loaded", None)
                parent_item.setData(0, Qt.ItemDataRole.UserRole, pay)
                QTreeWidgetItem(parent_item)           # keep the expander
                parent_item.setExpanded(False)
            self._sel.setText(f"Hub backup unavailable: {_hub_error_text(exc)}")

        self._run(lambda: self._client.list_folders(path), show, failed)

    def reject(self) -> None:
        """Cancel, Esc and the window's close: not while the hub is asked to use a
        folder (it applies it anyway; its answer is shown here)."""
        if self._setting:
            return
        super().reject()

    def _set_busy(self, busy: bool) -> None:
        self._setting = busy
        self._use_btn.setEnabled(not busy)
        self._cancel_btn.setEnabled(not busy)
        self._cancel_btn.setToolTip("Waiting for the hub's answer" if busy else
                                    "Close without changing the backup folder")

    def _on_expand(self, item):
        pay = item.data(0, Qt.ItemDataRole.UserRole) or {}
        if pay.get("_loaded"):
            return
        pay["_loaded"] = True
        item.setData(0, Qt.ItemDataRole.UserRole, pay)
        self._fill(item, pay.get("path", ""))

    def _on_select(self, cur, _prev):
        pay = (cur.data(0, Qt.ItemDataRole.UserRole) if cur else None) or {}
        self._selected = pay.get("path", "")
        self._sel.setText(f"Selected: {self._selected or '(root)'}")

    def _new_folder(self):
        name, ok = QInputDialog.getText(self, "New folder", "New folder name:")
        name = (name or "").strip().strip("/\\")
        if not ok or not name:
            return
        self._selected = f"{self._selected}/{name}" if self._selected else name
        self._sel.setText(f"Selected: {self._selected}   (new)")

    def _use(self):
        if not self._selected:
            self._sel.setText("Pick or create a folder first.")
            return
        folder = self._selected
        self._set_busy(True)
        self._sel.setText(f"Selected: {folder} — asking the hub to use it…")

        def done(res):
            self._set_busy(False)
            self._sel.setText(f"Selected: {folder}")
            if res["ok"]:
                self.result_detail = (("Re-attached to the backup at "
                                       if res["claimed"] else "Backing up to ")
                                      + (res["folder"] or folder))
                self.accept()
            else:
                QMessageBox.warning(self, "Can't use that folder",
                                    res["detail"] or "That folder can't be used.")

        def failed(exc):
            self._set_busy(False)
            self._sel.setText(f"Selected: {folder}")
            QMessageBox.warning(self, "Backup",
                                f"Could not set the folder: {_hub_error_text(exc)}")

        self._run(lambda: self._client.set_folder(self._pid, folder), done, failed,
                  write=True)


class DevicesWindow(QMainWindow):
    """The Devices manager as a standalone window (like the Timeline) rather than a
    cramped dock — Available + Active devices, add/remove/configure. Just hosts a
    DevicesPanel; the panel is unchanged."""

    def __init__(self, manager: DeviceManager, on_configure, hub=None,
                 interactions=None, parent=None, *, dashboard=None):
        super().__init__(parent)
        self.setWindowTitle("ferroDAC — Devices")
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.resize(460, 680)
        self.setStyleSheet(
            "QMainWindow,QWidget{background:#0e1116;color:#c7d0db;}"
            "QScrollArea{border:none;}")
        self.panel = DevicesPanel(manager, on_configure, hub=hub,
                                  interactions=interactions, dashboard=dashboard)
        self.setCentralWidget(self.panel)


# --------------------------------------------------------------------------- #
#  Sources panel (right dock) — data outputs
# --------------------------------------------------------------------------- #
class CollapsibleGroup(QWidget):
    """A titled, collapsible container — groups cards by what created them.

    ``tools``: right-aligned (text, tooltip, callback) tool buttons on the header —
    a device group's ⚙ (its config/control), the general settings next to the
    per-card ⚙ (each channel's own). ``large``: a taller header in a brighter
    colour, for a header that carries such tools (the Sources panel's devices).
    ``tip``: the header's tooltip."""

    def __init__(self, title, count, collapsed, on_toggle, action=None, parent=None,
                 *, tools=(), large=False, tip=""):
        super().__init__(parent)
        self._title = title
        self._on_toggle = on_toggle
        self.tool_buttons: list = []
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(2)
        size, pad = ("13px", "6px 4px") if large else ("11px", "3px 2px")
        color, hover = ("#c7d0db", "#ffffff") if large else ("#8b95a4", "#c7d0db")
        self._btn = QToolButton()
        self._btn.setText(f"{title}  ({count})")
        self._btn.setToolTip(tip)
        self._btn.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self._btn.setArrowType(Qt.RightArrow if collapsed else Qt.DownArrow)
        self._btn.setCursor(Qt.PointingHandCursor)
        self._btn.setStyleSheet(
            f"QToolButton {{ color:{color}; font-size:{size}; font-weight:700;"
            f" border:none; padding:{pad}; text-align:left; }}"
            f"QToolButton:hover {{ color:{hover}; }}")
        self._btn.clicked.connect(self._toggle)
        if tip:      # a title made longer by what tells same-named devices apart: in a
            #          narrow dock its middle is cut (by Qt) instead of the ⚙ beside it
            self._btn.setMinimumWidth(80)
            self._btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        head = QHBoxLayout()                     # title + optional right-aligned tools
        head.setContentsMargins(0, 0, 0, 0)
        head.addWidget(self._btn)
        head.addStretch(1)
        for text, tip, cb in tools:
            tb = QToolButton()
            tb.setText(text)
            tb.setToolTip(tip)
            tb.setCursor(Qt.CursorShape.PointingHandCursor)
            tb.setStyleSheet(
                f"QToolButton {{ color:{color}; font-size:{size}; border:none;"
                f" padding:{pad}; }} QToolButton:hover {{ color:{hover}; }}")
            tb.clicked.connect(lambda _=False, cb=cb: cb())
            head.addWidget(tb)
            self.tool_buttons.append(tb)
        if action is not None:
            text, cb = action
            ab = QToolButton()
            ab.setText(text)
            ab.setCursor(Qt.PointingHandCursor)
            ab.setStyleSheet(
                "QToolButton { color:#8b95a4; font-size:11px; border:none;"
                " padding:3px 4px; } QToolButton:hover { color:#c7d0db; }")
            ab.clicked.connect(lambda: cb())
            head.addWidget(ab)
        self._body = QWidget()
        self._bl = QVBoxLayout(self._body)
        self._bl.setContentsMargins(6, 0, 0, 4)
        self._bl.setSpacing(6)
        v.addLayout(head)
        v.addWidget(self._body)
        # visibility only AFTER the body is parented: setVisible(True) on a still-
        # parentless widget opens it as a top-level window (a popup per group).
        self._body.setVisible(not collapsed)

    def add(self, widget):
        self._bl.addWidget(widget)

    def set_count(self, count):
        """Update the count shown in the header."""
        self._btn.setText(f"{self._title}  ({count})")

    def set_widgets(self, widgets):
        """Lay the body out as exactly `widgets`, in this order (new ones are
        re-parented into the body). A widget left out is only taken out of the
        layout: it stays a child of the body, so the caller disposes of it."""
        while self._bl.count():
            self._bl.takeAt(0)
        for w in widgets:
            self._bl.addWidget(w)

    def _toggle(self):
        vis = not self._body.isVisible()
        self._body.setVisible(vis)
        self._btn.setArrowType(Qt.DownArrow if vis else Qt.RightArrow)
        self._on_toggle(self._title, not vis)


class SourcesPanel(QWidget):
    """The right dock's channel list, grouped per device under a collapsible header
    (per device id: two devices of one name are two groups, told apart in the header).
    Settings come in two levels, like a device's general and specific settings: the
    header's ⚙ is the DEVICE (its config/control dialog), each card's ⚙ is that
    CHANNEL (the name this project shows for it)."""

    def __init__(self, manager: DeviceManager, dashboard: Dashboard,
                 on_curate=None, on_lens=None, on_config=None, parent=None, *,
                 on_settings=None, hub_waiting=None):
        super().__init__(parent)
        self.manager = manager
        self.dashboard = dashboard
        self._hub_waiting = hub_waiting          # () -> True while a connected hub has
        #                                          not listed its channels yet
        self._on_curate = on_curate
        self._on_lens = on_lens
        self._on_config = on_config              # (source_key) -> open its device's config
        self._on_settings = on_settings          # (source_key) -> the channel's own settings
        self._cards: dict[str, SourceCard] = {}
        self._groups: dict[str, CollapsibleGroup] = {}   # SourceGroup.id -> its header
        self._collapsed: set[str] = set()        # ids of the groups folded by the user

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)
        head = QHBoxLayout()
        self._label = QLabel("Sources")
        self._label.setStyleSheet("font-size:12px; font-weight:700; color:#c7d0db;")
        head.addWidget(self._label)
        head.addStretch(1)
        if on_curate is not None:
            cur = QToolButton()
            cur.setText("✔ Curate")
            cur.setToolTip("Pick which channels this project shows")
            cur.clicked.connect(lambda: self._on_curate())
            head.addWidget(cur)
        self._all = QCheckBox("All")             # off = the project's channel lens
        self._all.setToolTip("Show every channel, not just the project's selection")
        self._all.toggled.connect(lambda on: self._on_lens and self._on_lens(on))
        head.addWidget(self._all)
        self._hide_offline = QCheckBox("Hide offline")     # on = declutter offline/historic
        self._hide_offline.setChecked(True)
        self._hide_offline.setToolTip("Hide offline + historic channels (default on)")
        self._hide_offline.toggled.connect(self._rebuild)
        head.addWidget(self._hide_offline)
        root.addLayout(head)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        host = QWidget()
        self._layout = QVBoxLayout(host)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._layout.addStretch(1)
        scroll.setWidget(host)
        root.addWidget(scroll, 1)

        self._last_sig = None
        dashboard.ports_changed.connect(self._rebuild)
        self._rebuild()

    def _signature(self):
        """Structural identity of every card this panel would build — keys, labels,
        colours (a colour picked in ⚙ or arriving with the project's file),
        routing, online state, and the sink set (with its names: a renamed procedure
        instance renames its sinks) that drives the route menu — but NOT
        live values (those update via update_live). A device flapping a sink-VALUE
        readback fires the global active_changed → ports_changed every ~2 s; this
        signature stays identical, so the panel doesn't churn its cards."""
        d = self.dashboard
        return (self._hide_offline.isChecked(),
                tuple((p.key, p.name, color_for(p.key), p.origin, p.online, p.dtype,
                       p.unit, p.kind, getattr(p, "proc_id", ""), p.qual, p.identity,
                       tuple(sorted(d.routed(p.key))))
                      for p in d.visible_source_ports()),
                tuple((s.key, s.label, s.unit, tuple(sorted(s.accepts)), s.online)
                      for s in d.sink_ports()),
                self._waiting())          # the empty-state's hub hint

    def refresh(self) -> None:
        """Rebuild if anything it shows changed (the hub's list of sources asked
        for, in, or failed: the empty-state text)."""
        self._rebuild()

    def _waiting(self) -> int:
        """-1 when no hub list of sources is awaited; else how many routed sources
        of the layout have no port yet (they appear when the hub lists them)."""
        f = self._hub_waiting
        try:
            if f is None or not f():
                return -1
        except Exception:                              # noqa: BLE001 — no hint then
            log.debug("hub waiting state unavailable", exc_info=True)
            return -1
        d = self.dashboard
        return sum(1 for k in d.routed_source_keys() if d.source_port(k) is None)

    def _rebuild(self):
        sig = self._signature()
        if sig == self._last_sig:
            return                    # nothing structural changed → don't rebuild
        self._last_sig = sig
        # a ports_changed rebuild tears down + recreates every card; freeze painting so
        # the clear→refill doesn't flash a blank/half-built panel (#9, cfg-event flicker)
        self.setUpdatesEnabled(False)
        try:
            self._rebuild_inner()
        finally:
            self.setUpdatesEnabled(True)

    def _rebuild_inner(self):
        clear_layout(self._layout)
        self._cards = {}
        self._groups = {}
        visible = self.dashboard.visible_source_ports()   # the project's channel lens
        total = len(self.dashboard.source_ports())
        hiding = self._hide_offline.isChecked()
        ports = ([p for p in visible if getattr(p, "online", True)] if hiding else visible)
        self._label.setText(f"Sources  ({len(ports)}/{total})" if len(ports) != total
                            else f"Sources  ({len(ports)})")
        if not ports:
            lensed = self.dashboard.source_lens is not None
            if hiding and visible:                         # everything shown is offline/historic
                msg = (f"{len(visible)} channel(s) hidden (offline / historic).\n"
                       "Untick “Hide offline” to show them.")
            elif (n := self._waiting()) >= 0:              # a hung hub: say so
                msg = ("Waiting for the hub's list of sources.\nThe hub's sources "
                       + (f"(and the {n} this layout routes) " if n else "")
                       + "appear here when it answers.")
            elif lensed:
                msg = ("No channels curated for this project.\nHit “✔ Curate”, or tick "
                       "“All”.")
            else:
                msg = "No sources yet.\nAdd a device (Devices) or an input (Add menu)."
            ph = QLabel(msg)
            ph.setStyleSheet("color:#7f8a99;")
            ph.setWordWrap(True)
            self._layout.addWidget(ph)
            self._layout.addStretch(1)
            return
        for group in source_groups(ports):
            gports = group.ports
            # a processor's outputs group under its name → give that group a Remove
            proc_id = next((p.proc_id for p in gports if getattr(p, "proc_id", "")), "")
            action = (("✕ Remove", lambda pid=proc_id: self.dashboard.remove_processor(pid))
                      if proc_id else None)
            # the device's ⚙ (config / control) lives on ITS header — once per device,
            # for a real device (local or hub-remote), not an input/derived group
            tools = ()
            dev = next((p for p in gports if p.kind in ("device", "remote")), None)
            on_config = self._on_config
            if on_config is not None and dev is not None:
                tools = (("⚙", "Device config / control",
                          lambda key=dev.key, cb=on_config: cb(key)),)
            grp = CollapsibleGroup(
                group.title, len(gports), group.id in self._collapsed,
                lambda _title, folded, gid=group.id: self._on_group_toggle(gid, folded),
                action=action, tools=tools, large=True, tip=group.lead.identity)
            self._groups[group.id] = grp
            for port in gports:
                card = SourceCard(
                    port, color_for(port.key),
                    self.dashboard.compatible_sinks(port.key),
                    self.dashboard.routed(port.key),
                    lambda skey, on, key=port.key: self.dashboard.set_route(key, skey, on),
                    on_settings=self._on_settings,
                )
                self._cards[port.key] = card
                grp.add(card)
            self._layout.addWidget(grp)
        self._layout.addStretch(1)

    def _on_group_toggle(self, gid, collapsed):
        if collapsed:
            self._collapsed.add(gid)
        else:
            self._collapsed.discard(gid)

    def update_live(self, latest: dict):
        for key, card in self._cards.items():
            r = latest.get(key)
            if r is not None:
                card.set_live(r.value, r.status)


def _swatch_icon(color: str, size: int = 14) -> QIcon:
    pm = QPixmap(size, size)
    pm.fill(QColor(color))
    return QIcon(pm)


def color_name(color: str) -> str:
    """A channel colour as the dialog names it: the palette's word, else its hex."""
    return CHANNEL_COLOR_NAMES.get(color.lower(), color.lower())


class SourceSettingsDialog(QDialog):
    """A source card's ⚙: the name and the colour THIS PROJECT shows for the
    channel. The name is a relabel that travels with the project folder
    (source_names.json); the device keeps its own name (`port.given` while
    relabelled; 'Use device name' returns to it), and data, tags and routes stay
    keyed by the source key, so history never moves. The colour travels the same
    way (source_colors.json, core.channelcolors): the same on every bench of the
    project."""

    def __init__(self, port, parent=None, color: str = "", stored: str = ""):
        super().__init__(parent)
        self.setWindowTitle("Channel settings")
        self.setMinimumWidth(400)
        given = getattr(port, "given", "") or port.name
        self._given = given
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        title = QLabel(given)
        title.setStyleSheet("font-size:15px; font-weight:700;")
        lay.addWidget(title)
        bits = [port.device_title if port.origin else "input", port.dtype]
        if port.unit:
            bits.append(port.unit)
        info = QLabel("  ·  ".join(bits))
        info.setStyleSheet("color:#8b95a4; font-size:11px;")
        lay.addWidget(info)
        form = QFormLayout()
        self._name = QLineEdit(port.name if getattr(port, "given", "") else "")
        self._name.setPlaceholderText(given)
        self._name.setToolTip("Blank = the device's own name")
        form.addRow("Display name", self._name)
        # the colour the project's file holds for it ("" = none yet): a pick is
        # stored unless it is that one — picking the colour a channel shows is how
        # it is fixed where the app does not fix colours itself (a hand-made clone)
        self._stored = stored.lower()
        self._color = (color or color_for(port.key)).lower()
        self._picked = False
        pick = QToolButton()
        pick.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        pick.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        pick.setToolTip("The colour of this channel on charts, readouts and its card, "
                        "the same on every computer of this project")
        menu = QMenu(pick)
        menu.setToolTipsVisible(True)
        for c in CHANNEL_COLORS:
            act = menu.addAction(_swatch_icon(c), color_name(c))
            act.setToolTip(f"Draw this channel in {color_name(c).lower()}")
            act.triggered.connect(lambda _=False, c=c: self.set_color(c))
        menu.addSeparator()
        other = menu.addAction("Other colour…")
        other.setToolTip("Pick any colour")
        other.triggered.connect(self._pick_color)
        pick.setMenu(menu)
        self._pick = pick
        form.addRow("Colour", pick)
        lay.addLayout(form)
        self._paint_color()
        hint = QLabel("The name and the colour belong to this project: the Sources "
                      "panel, charts, readouts and the Timeline show them, exports "
                      "carry the name, and everyone on the project sees the same. The "
                      "device keeps its own name; recorded data and tags stay with "
                      "the channel.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#8b95a4; font-size:11px;")
        lay.addWidget(hint)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                               | QDialogButtonBox.StandardButton.Cancel)
        reset = box.addButton("Use device name", QDialogButtonBox.ButtonRole.ResetRole)
        assert reset is not None
        reset.setEnabled(bool(getattr(port, "given", "")))
        reset.clicked.connect(self._use_given)
        self._reset = reset
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        lay.addWidget(box)
        self._name.setFocus()
        self._name.selectAll()

    def _use_given(self) -> None:
        self._name.clear()
        self.accept()

    def _paint_color(self) -> None:
        self._pick.setIcon(_swatch_icon(self._color))
        self._pick.setText(color_name(self._color))

    def _pick_color(self) -> None:
        c = QColorDialog.getColor(QColor(self._color), self, "Channel colour")
        if c.isValid():
            self.set_color(c.name())

    def set_color(self, color: str) -> None:
        """Choose the channel's colour (``#rrggbb``)."""
        self._color = color.lower()
        self._picked = True
        self._paint_color()

    def color(self) -> str:
        """The colour to store: "" when none was picked, or the pick is the one
        the project's file holds already."""
        return self._color if self._picked and self._color != self._stored else ""

    def name(self) -> str:
        """The relabel to store: "" when the channel is to carry the device's name
        (a blank field, or the device's own name typed in)."""
        text = self._name.text().strip()
        return "" if text == self._given else text


# --------------------------------------------------------------------------- #
#  Sinks panel (right dock) — data consumers (device controls + displays)
# --------------------------------------------------------------------------- #
class SinkCard(QFrame):
    def __init__(self, port, value_text, bound, color, on_cv=None, on_peaks=None,
                 parent=None):
        super().__init__(parent)
        self.online = getattr(port, "online", True)
        if not self.online:
            value_text = "offline"
        self.setObjectName("SinkCardItem")
        border = "#232a38" if self.online else "#3a2f24"
        self.setStyleSheet(
            "#SinkCardItem { background:#171c26; border:1px solid " + border + ";"
            " border-radius:8px; }"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(2)
        top = QHBoxLayout()
        top.setSpacing(6)
        swatch = QLabel()
        swatch.setFixedSize(10, 10)
        swatch.setStyleSheet(f"background:{color}; border-radius:5px;")
        name = QLabel(port.label)                 # a device's sink names its device
        name.setStyleSheet("font-weight:700;")
        top.addWidget(swatch)
        if port.kind == "device":                 # … on two lines where it must
            name.setWordWrap(True)
            top.addWidget(name, 1)
        else:
            top.addWidget(name)
            top.addStretch(1)
        if on_cv is not None:
            det = QToolButton()
            det.setText("◎ Detections…")
            det.clicked.connect(on_cv)
            top.addWidget(det)
        if on_peaks is not None:
            pk = QToolButton()
            pk.setText("◷ Peaks…")
            pk.clicked.connect(on_peaks)
            top.addWidget(pk)
        lay.addLayout(top)

        self.value_label = QLabel(value_text)
        self.value_label.setStyleSheet(
            f"color:{color}; font-family:monospace; font-size:14px;"
        )
        lay.addWidget(self.value_label)

        bits = [port.dtype] if port.kind == "device" else [port.origin, port.dtype]
        if port.unit:
            bits.append(port.unit)
        sub = QLabel("  ·  ".join(bits) + (f"   ←  {bound}" if bound else ""))
        sub.setStyleSheet("color:#7f8a99; font-size:10px;")
        sub.setWordWrap(True)
        lay.addWidget(sub)

    def set_value(self, text: str) -> None:
        self.value_label.setText(text)


class SinksPanel(QWidget):
    def __init__(self, manager: DeviceManager, dashboard: Dashboard,
                 on_cv=None, on_peaks=None, parent=None):
        super().__init__(parent)
        self.manager = manager
        self.dashboard = dashboard
        self._on_cv = on_cv
        self._on_peaks = on_peaks

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)
        head = QHBoxLayout()
        self._label = QLabel("Sinks")
        self._label.setStyleSheet("font-size:12px; font-weight:700; color:#c7d0db;")
        head.addWidget(self._label)
        head.addStretch(1)
        self._hide_offline = QCheckBox("Hide offline")     # on = declutter offline sinks
        self._hide_offline.setChecked(True)
        self._hide_offline.setToolTip("Hide offline sinks (default on)")
        self._hide_offline.toggled.connect(self._rebuild)
        head.addWidget(self._hide_offline)
        root.addLayout(head)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        host = QWidget()
        self._layout = QVBoxLayout(host)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._layout.addStretch(1)
        scroll.setWidget(host)
        root.addWidget(scroll, 1)

        self._cards: dict = {}      # sink_key -> (SinkCard, port)
        self._last_sig = None
        dashboard.ports_changed.connect(self._rebuild)
        self._rebuild()

    def _device_value(self, port):
        desc = self.manager.descriptor(port.device_id)
        if desc is None:
            return "—"
        for sk in desc.sinks:
            if sk.id == port.sink_id:
                return "(action)" if sk.value is None else fmt(sk.value, port.unit)
        return "—"

    def _signature(self):
        """Structural identity — keys/routing/online, NOT live values (update_live
        refreshes those on the data tick). A sink-value readback flap fires
        active_changed → ports_changed but leaves this identical → no rebuild."""
        d = self.dashboard
        return (self._hide_offline.isChecked(),
                tuple((p.key, p.label, p.origin, p.online, p.dtype, p.unit, p.kind,
                       tuple(sorted(p.accepts)), tuple(sorted(d.sources_into(p.key))))
                      for p in d.sink_ports()))

    def _rebuild(self):
        sig = self._signature()
        if sig == self._last_sig:
            return                    # nothing structural changed → don't rebuild
        self._last_sig = sig
        clear_layout(self._layout)
        self._cards = {}
        # procedure sinks live on their instance's card in the Procedures dock (§18.4)
        ports = [p for p in self.dashboard.sink_ports() if p.kind != "procedure"]
        if self._hide_offline.isChecked():
            ports = [p for p in ports if getattr(p, "online", True)]
        for port in ports:
            if port.kind == "device":
                value_text = self._device_value(port)
                bound = self.dashboard.source_bound_to(port.key)
                bound = f"from {bound}" if bound else "unbound"
            else:
                srcs = self.dashboard.sources_into(port.key)
                value_text = f"{len(srcs)} source{'s' if len(srcs) != 1 else ''}"
                bound = ", ".join(srcs) if srcs else None
            on_cv = on_peaks = None
            if port.kind == "display" and "image" in port.accepts \
                    and self._on_cv is not None:
                on_cv = lambda _=False, k=port.key: self._on_cv(k)
            if port.kind == "display" and "trace" in port.accepts \
                    and self._on_peaks is not None:
                on_peaks = lambda _=False, k=port.key: self._on_peaks(k)
            card = SinkCard(port, value_text, bound,
                            color_for("sink:" + port.key), on_cv=on_cv,
                            on_peaks=on_peaks)
            self._cards[port.key] = (card, port)
            self._layout.addWidget(card)
        self._layout.addStretch(1)
        self._label.setText(f"Sinks  ({len(ports)})")

    def update_live(self):
        for card, port in self._cards.values():
            if port.kind == "device" and getattr(port, "online", True):
                card.set_value(self._device_value(port))


# --------------------------------------------------------------------------- #
#  Events / tags (markers shared across all charts)
# --------------------------------------------------------------------------- #
class _SourceCurateDialog(QDialog):
    """Tick the channels this project should show. The selection is a LENS over
    the global catalog (it filters the Sources view), not a copy of any data."""

    def __init__(self, ports, selected, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Curate project channels")
        self.setMinimumSize(360, 440)
        lay = QVBoxLayout(self)
        hint = QLabel("Tick the channels relevant to this project — the Sources "
                      "panel will then show just these (untick “All” to see them).")
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#7f8a99; font-size:11px;")
        lay.addWidget(hint)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        host = QWidget()
        col = QVBoxLayout(host)
        col.setContentsMargins(4, 4, 4, 4)
        col.setSpacing(3)
        self._checks: dict = {}
        sel = set(selected)
        offered = [p for p in ports                 # video/camera sources are curatable too
                   if p.dtype in ("float", "bool", "trace", "image", "video")]
        for g in sorted(source_groups(offered), key=lambda g: g.lead.origin or ""):
            h = QLabel(g.title)                     # a light per-device header
            h.setStyleSheet("color:#8a93a3; font-weight:700; font-size:11px;")
            h.setToolTip(g.lead.identity)
            col.addWidget(h)
            for p in sorted(g.ports, key=lambda p: p.name):
                cb = QCheckBox(p.name)
                cb.setChecked(p.key in sel)
                self._checks[p.key] = cb
                col.addWidget(cb)
        col.addStretch(1)
        scroll.setWidget(host)
        lay.addWidget(scroll, 1)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def selected_keys(self) -> list:
        return [k for k, cb in self._checks.items() if cb.isChecked()]


class _MarkerDialog(QDialog):
    """Create or edit a tag: label, comment, type, severity, colour.

    The type is an open vocabulary (`kinds` lists the ones in use, after the usual
    suggestions) and the Events list filters by it. A recording's or a photo's type
    is fixed: it decides how the tag is drawn. The colour follows type and severity
    until the user picks one; "Auto" makes it follow again.

    ``t`` (epoch seconds) names the time the tag is placed at — a chart's
    right-click *Add tag at …* — and is shown as the first row; without it the
    dialog says nothing about time (the toolbar's ＋ Tag stamps "now" on OK).

    The type ``campaign-event`` (``core.reserved``) is never offered and OK refuses
    it with a line in the dialog: only a newer ferroDAC writes campaign events. A
    tag a user gave that type before 1.4.1 keeps it when edited (``kind`` given).

    ``t_end`` (with ``t``) makes it the dialog of a NEW recording over time that has
    already passed (a view's right-click *Add recording at …*): the type is fixed
    to recording, and editable Start and End rows replace the Time row; OK refuses
    an end that is not after the start or lies in the future, and a span longer than
    ``LONG_RECORDING_S`` takes a second OK (its export goes into the project's
    reports and history). It opens in the Label, as the tag dialog does: typing a
    name never lands in a date (the edits step seconds, and start no earlier than
    ``EARLIEST_T``). A tag dialog never yields a recording or a photo: typing
    either type is refused at OK the same way (a recording needs an end, a photo
    its file)."""

    def __init__(self, label="", comment="", parent=None, *, kind=TAG,
                 severity="info", color=None, kinds=(), lock_kind=False,
                 proc_kinds=(), t=None, t_end=None):
        super().__init__(parent)
        self._span = None                        # (start edit, end edit, t, t_end)
        self._confirmed = None                   # the long span a first OK was shown
        new_recording = t is not None and t_end is not None   # over the past
        if new_recording:
            kind, lock_kind = RECORDING, True
        self.setWindowTitle("Recording" if new_recording else "Tag")
        self.setMinimumWidth(380)
        self._lock_kind = lock_kind
        form = QFormLayout(self)
        if t is not None and t_end is not None:
            self._add_span_rows(form, float(t), float(t_end))
        elif t is not None:
            when = QLabel(_clock_text(t))
            when.setToolTip(time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)))
            form.addRow("Time", when)
        self._label = QLineEdit(label)
        if self._span is not None:
            self._label.setPlaceholderText("REC")
            self._label.setToolTip("The recording's name (REC when left empty)")
        self._comment = QLineEdit(comment)
        form.addRow("Label", self._label)
        form.addRow("Comment", self._comment)
        self._kind = QComboBox()
        self._kind.setEditable(not lock_kind)
        self._kind.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        opts = []
        for k in (*SUGGESTED_KINDS, *kinds, kind):
            if (k and k not in opts and not is_reserved_tag_kind(k)
                    and (lock_kind or k not in (RECORDING, MEDIA))):
                opts.append(k)
        self._kind.addItems(opts)
        # the trigger kinds of enabled procedures, labelled with their names (§18.4):
        # the item's text names the procedure, its data is the kind itself
        if not lock_kind:
            for k, names in proc_kinds:
                if k and k not in (RECORDING, MEDIA) and not is_reserved_tag_kind(k):
                    self._kind.addItem(f"{k}  ▶ {names}", k)
        self._kind.setCurrentText(kind)
        self._kind.setEnabled(not lock_kind)
        self._kind.setToolTip("Event type: pick one or type a new one.\n"
                              "The Events list can filter by type.")
        form.addRow("Type", self._kind)
        self._sev = QComboBox()
        self._sev.addItems(list(SEVERITIES))
        self._sev.setCurrentText(severity if severity in SEVERITIES else "info")
        form.addRow("Severity", self._sev)
        derived = tag_color(kind, severity)
        self._color = color or derived
        self._custom = bool(color) and color != derived
        self._swatch = QPushButton()
        self._swatch.setFixedWidth(84)
        self._swatch.setToolTip("Pick a colour")
        self._swatch.clicked.connect(self._pick_color)
        self._auto = QPushButton("Auto")
        self._auto.setToolTip("Colour from type and severity again")
        self._auto.clicked.connect(self._auto_color)
        crow = QHBoxLayout()
        crow.addWidget(self._swatch)
        crow.addWidget(self._auto)
        crow.addStretch(1)
        form.addRow("Colour", crow)
        self._kind.currentTextChanged.connect(self._derive)
        self._sev.currentTextChanged.connect(self._derive)
        self._paint()
        self._initial_kind = kind                # an edited tag may keep its type
        self._refusal = QLabel()                 # why OK did not close the dialog
        self._refusal.setWordWrap(True)
        self._refusal.setStyleSheet("color:#ff6b6b;")
        self._refusal.setVisible(False)
        form.addRow(self._refusal)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("OK")
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(ok)
        form.addRow(row)
        if self._span is not None:
            # a new recording opens in its name, like the tag dialog: the habit
            # "type a name, Enter" must not land in the Start's year
            self._label.setFocus(Qt.FocusReason.OtherFocusReason)

    def _add_span_rows(self, form, t0: float, t1: float) -> None:
        """Start, End and Length rows of a new recording's dialog. An edit shows
        whole seconds (milliseconds for a span under 10 s, which could otherwise
        show the same second twice); an untouched one keeps the exact time it was
        given. The edits step seconds (a wheel notch or an arrow key moves the
        span by a second, not by a year) and go back no further than
        ``EARLIEST_T``."""
        fmt_ = "yyyy-MM-dd HH:mm:ss" + (".zzz" if t1 - t0 < 10.0 else "")
        earliest = QDateTime.fromMSecsSinceEpoch(int(EARLIEST_T * 1000))
        edits = []
        for name, t, tip in (
                ("Start", t0, "Where the recording begins: the moment you right-clicked"),
                ("End", t1, "Where the recording ends; it cannot be later than now")):
            e = QDateTimeEdit(QDateTime.fromMSecsSinceEpoch(int(round(t * 1000))))
            e.setDisplayFormat(fmt_)
            e.setMinimumDateTime(earliest)
            e.setCalendarPopup(True)
            e.setCurrentSection(QDateTimeEdit.Section.SecondSection)
            e.setToolTip(tip)
            form.addRow(name, e)
            edits.append(e)
        self._span = (edits[0], edits[1], t0, t1)
        self._length = QLabel()
        form.addRow("Length", self._length)
        self._long = QLabel()                    # the cost of a long recording
        self._long.setWordWrap(True)
        self._long.setStyleSheet(f"color:{FLAG_COLOR};")
        self._long.setVisible(False)
        form.addRow(self._long)
        for e in edits:
            e.dateTimeChanged.connect(self._show_length)
        self._show_length()

    def span(self) -> "tuple | None":
        """(start, end) of a new recording, epoch seconds; None for a tag."""
        if self._span is None:
            return None
        start, end, t0, t1 = self._span
        return _edit_time(start, t0), _edit_time(end, t1)

    def _show_length(self, *_) -> None:
        a, b = self.span() or (0.0, 0.0)
        self._length.setText(span_text(b - a) if b > a else "—")
        long_ = b - a > LONG_RECORDING_S
        self._length.setStyleSheet(f"color:{FLAG_COLOR if long_ else '#8b95a4'};")
        self._long.setText(
            f"Long recording: every channel's data over {span_text(b - a)} is "
            "exported into the project's reports and kept in the project's "
            "history." if long_ else "")
        if long_ != self._long.isVisibleTo(self):
            self._long.setVisible(long_)
            if self.isVisible():                 # (before show: sized when shown)
                self._fit()

    def refusal(self) -> str:
        """Why OK was refused ("" when it was not)."""
        return self._refusal.text() if self._refusal.isVisibleTo(self) else ""

    def _refuse(self, text: str) -> None:
        """Show why OK did not close the dialog, the dialog grown to the wrapped
        line."""
        self._refusal.setText(text)
        self._refusal.setVisible(True)
        self._fit()

    def _fit(self) -> None:
        """Grow the dialog to its wrapped lines (a top-level layout does not count
        a word-wrapped label's height)."""
        lay = self.layout()
        if lay is not None:
            lay.activate()
        self.resize(self.width(), max(self.height(), self.heightForWidth(self.width()),
                                      self.sizeHint().height()))

    def accept(self) -> None:
        """OK: refused, with the reason in the dialog, for the reserved type —
        unless it is the type the edited tag already has — and, in a tag dialog,
        for a typed recording or photo type. A new recording's OK is refused for
        an end that is not after its start or lies in the future."""
        kind = self.kind()
        if is_reserved_tag_kind(kind) and kind != self._initial_kind:
            self._refuse(RESERVED_KIND)
            return
        if not self._lock_kind and kind == RECORDING:
            self._refuse("“recording” is the type of a recording, which needs an end: "
                         "use ● Record, or right-click a chart ▸ Add recording at …")
            return
        if not self._lock_kind and kind == MEDIA:
            self._refuse("“media” is the type of a photo or a clip: use 📷 Photo")
            return
        span = self.span()
        if span is not None:
            a, b = span
            if not b > a:
                self._refuse("The end must be after the start.")
                return
            if b > time.time():
                self._refuse("The end is in the future: a recording added afterwards "
                             "covers time that has already passed.")
                return
            if b - a > LONG_RECORDING_S and self._confirmed != span:
                self._confirmed = span            # the same span's next OK adds it
                self._refuse(f"This recording is {span_text(b - a)} long: press OK "
                             "again to add it, or shorten it.")
                return
        super().accept()

    def _paint(self):
        self._swatch.setText(self._color)
        self._swatch.setStyleSheet(
            f"QPushButton {{ background:{self._color}; color:#10141a; border:1px solid #444;"
            " border-radius:4px; padding:3px; font-family:monospace; }")
        self._auto.setVisible(self._custom)

    def _derive(self, *_):
        if not self._custom:
            self._color = tag_color(self.kind(), self.severity())
            self._paint()

    def _auto_color(self):
        self._custom = False
        self._derive()

    def _pick_color(self):
        c = QColorDialog.getColor(QColor(self._color), self, "Tag colour")
        if c.isValid():
            self.set_color(c.name())

    def set_color(self, color: str) -> None:
        """Choose a colour without the picker."""
        self._color = color
        self._custom = True
        self._paint()

    def kind(self) -> str:
        text = self._kind.currentText()
        idx = self._kind.findText(text)
        data = self._kind.itemData(idx) if idx >= 0 else None
        return str(data) if data else (text.strip() or TAG)

    def severity(self) -> str:
        return self._sev.currentText()

    def values(self):
        return self._label.text().strip(), self._comment.text().strip()

    def fields(self) -> dict:
        """label, comment, kind, severity, color — and a new recording's start
        ``t`` and end ``t_end``."""
        label, comment = self.values()
        out = {"label": label, "comment": comment, "kind": self.kind(),
               "severity": self.severity(), "color": self._color}
        span = self.span()
        if span is not None:
            out["t"], out["t_end"] = span
        return out


def _edit_time(edit, given: float) -> float:
    """The epoch seconds a date-time edit shows: ``given`` itself while the edit
    still shows it (the edit holds milliseconds; a click time has more)."""
    ms = edit.dateTime().toMSecsSinceEpoch()
    return float(given) if ms == int(round(given * 1000)) else ms / 1000.0


def _dispose_widget(w) -> None:
    """Take one widget down the way clear_layout does: hide() BEFORE the reparent
    (a visible widget reparented to None shows as a top-level window until its
    deleteLater lands), then schedule the delete."""
    w.hide()
    w.setParent(None)
    w.deleteLater()


def _same_widgets(a, b) -> bool:
    """Do the two widget lists hold the same widgets in the same order?"""
    return (b is not None and len(a) == len(b)
            and all(x is y for x, y in zip(a, b, strict=True)))


_SMALL_BTN_QSS = ("QToolButton { color:#8b95a4; font-size:11px; border:none;"
                  " padding:3px 4px; } QToolButton:hover { color:#c7d0db; }")
# the tag lock's button: a button like "Hidden (N)" beside it (_SMALL_BTN_QSS on the
# theme's button box), grey text while locked (the usual state, quiet), amber text
# and outline while UNLOCKED (tags can be dragged; the outline still tells the two
# apart when the button is the padlock alone). It is checked while locked, and
# checked it keeps that same box: the theme's bright checked fill would shout the
# default state.
_LOCK_BOX_QSS = (" QToolButton:checked { background:#222b3a; border:none; }"
                 " QToolButton:checked:hover { background:#2b3850; }")
_LOCKED_BTN_QSS = ("QToolButton { color:#8b95a4; font-size:11px; border:none;"
                   " padding:3px 4px; } QToolButton:hover { color:#c7d0db; }"
                   + _LOCK_BOX_QSS + " QToolButton:checked { color:#8b95a4; }"
                   " QToolButton:checked:hover { color:#c7d0db; }")
_UNLOCKED_BTN_QSS = ("QToolButton { color:#ffa94d; font-size:11px;"
                     " border:1px solid #b36b1e; padding:2px 3px; }"
                     " QToolButton:hover { color:#ffc078; border-color:#ffa94d; }"
                     + _LOCK_BOX_QSS)


_clock_text = clock_text        # the Events list's stamp (shared with the chart menu)


def _events(n: int) -> str:
    """'1 event' / 'N events'."""
    return f"{n} event" if n == 1 else f"{n} events"


def _duration_text(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} s"
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


class _EventCard(QFrame):
    """One tag/recording card. Pointer enter/leave reports the tag id, so every
    chart can thicken that tag's line while the pointer rests on its card."""

    def __init__(self, mid: str, on_hover, parent=None):
        super().__init__(parent)
        self._mid = mid
        self._on_hover = on_hover

    def enterEvent(self, event):                                     # noqa: N802
        super().enterEvent(event)
        self._on_hover(self._mid)

    def leaveEvent(self, event):                                     # noqa: N802
        super().leaveEvent(event)
        self._on_hover("")


class EventsPanel(QWidget):
    """Lists session markers (tags + record bookmarks); edit/remove.

    Updated incrementally: one card per shown marker, kept with the signature of
    what it renders (_signature). On a markers change, a card whose signature
    still matches is reused, a new or changed marker gets a new card, and the
    cards of vanished markers are disposed. While hidden the panel only marks
    itself dirty and catches up in showEvent. Each section shows its most recent
    ``_cap`` markers and ends with a 'Show N older…' button (+``_cap`` per click).
    """

    def __init__(self, markers, clock, on_zoom=None, on_export_csv=None,
                 on_export_plots=None, on_lens=None, projects_provider=None,
                 on_jump=None, on_open_media=None, media_resolver=None,
                 names_provider=None, on_add_tag=None, on_device_lens=None,
                 parent=None):
        super().__init__(parent)
        self.markers = markers
        self.clock = clock
        self._on_add_tag = on_add_tag                   # (t | None) -> the app's tag dialog
        self.on_add_recording = None                    # (t, visible) -> the app's
        #                                                 recording dialog (set by the app)
        self._names_provider = names_provider           # (axis) -> {value: display name}
        self.procedure_kinds = lambda: []               # () -> [(kind, procedure names)]
        self._filters = None                            # the Filters group, built on demand
        self._filter_axis = "label"                     # the GROUP_AXES key it lists
        self._filter_sig = None                         # what its rows render
        self._filter_rows: dict = {}                    # value -> its QCheckBox
        self._axis_box = QComboBox()                    # the axis chooser (in Filters)
        self._filter_list = QVBoxLayout()               # the checkbox rows
        self._unhide_btn = QToolButton()                # 'Unhide N tags hidden one by one'
        self._on_zoom = on_zoom
        self._on_jump = on_jump                          # jump the timeline to a tag
        self._on_open_media = on_open_media              # open a media tag's photo
        self._media_resolver = media_resolver            # marker -> abs path | None
        self._thumbs: dict = {}                          # path -> QPixmap (44 px)
        self._on_export_csv = on_export_csv
        self._on_export_plots = on_export_plots
        self._on_lens = on_lens
        self._on_device_lens = on_device_lens           # (curated only: bool) -> the app
        self._projects_provider = projects_provider     # () -> [(id, name)]
        self._collapsed: set = {"Filters"}              # folded sections
        self._cap = 300                                 # cards per section before
        #                                                 'Show older', and its step
        self._limit: dict = {}                          # section -> cards it shows
        self._cards: dict = {}                          # mid -> (card, signature)
        self._groups: dict = {}                         # section -> CollapsibleGroup
        self._order: dict = {}                          # section -> its laid-out widgets
        self._more: dict = {}                           # section -> 'Show older' button
        self._placeholder = None                        # the 'No events' hint, if shown
        self._top = None                                # widgets laid out in the host
        self._built = False                             # synced at least once
        self._dirty = False                             # a change arrived while hidden
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)
        head = QHBoxLayout()
        self._label = QLabel("Events")
        self._label.setStyleSheet("font-size:12px; font-weight:700; color:#c7d0db;")
        head.addWidget(self._label)
        head.addStretch(1)
        self._hidden_btn = QToolButton()            # "Hidden (N)": list them too, greyed
        self._hidden_btn.setCheckable(True)
        self._hidden_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hidden_btn.setToolTip("List the hidden tags too (greyed), to unhide them")
        self._hidden_btn.setStyleSheet(_SMALL_BTN_QSS)
        self._hidden_btn.toggled.connect(lambda _on: self._refresh())
        self._hidden_btn.setVisible(False)
        head.addWidget(self._hidden_btn)
        self._lock_btn = QToolButton()              # the tag lock (ui/taglock.py): on =
        self._lock_btn.setCheckable(True)           # no tag can be dragged on a chart
        self._lock_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        lock = tag_lock()
        self._lock_btn.clicked.connect(lock.set_locked)
        lock.changed.connect(self._show_lock)       # also switched from a menu
        self._show_lock(lock.locked())
        head.addWidget(self._lock_btn)
        root.addLayout(head)
        lenses = QHBoxLayout()                      # the two lenses, on their own row
        #                                             (one row with the title is wider
        #                                             than the dock's minimum width)
        self._all = QCheckBox("All projects")       # off = active project lens
        self._all.setToolTip("Show tags from every project, not just the active one")
        self._all.toggled.connect(lambda on: self._on_lens and self._on_lens(on))
        lenses.addWidget(self._all)
        self._devices = QCheckBox("Only curated devices")   # on (default) = device lens
        self._devices.setChecked(True)
        self._devices_tip = ""                      # the tooltip it shows (skip no-ops)
        self._devices.toggled.connect(self._on_devices_toggled)
        lenses.addWidget(self._devices)
        lenses.addStretch(1)
        root.addLayout(lenses)
        self._search = QLineEdit()                  # narrows the LIST, not the charts
        self._search.setPlaceholderText("Search tags: label, comment, type, device")
        self._search.setClearButtonEnabled(True)
        self._search_timer = QTimer(self)           # let typing settle before a re-sync
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self._refresh)
        self._search.textChanged.connect(lambda _t: self._search_timer.start())
        root.addWidget(self._search)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        host = QWidget()
        self._layout = QVBoxLayout(host)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._layout.addStretch(1)
        scroll.setWidget(host)
        host.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        host.customContextMenuRequested.connect(
            lambda pos, h=host: self._exec_menu(self._background_menu(), h.mapToGlobal(pos)))
        root.addWidget(scroll, 1)
        markers.changed.connect(self._refresh)          # coalesced per loop turn
        self._refresh()

    def _show_lock(self, locked: bool) -> None:
        """The lock button shows the tag lock's state: grey "🔒 Tags locked", or
        amber "🔓 Tags unlocked" while tags can be dragged. Beside "Hidden (N)" it
        is the padlock alone (its tooltip still says it all): the title, Hidden and
        the full text in one row would be wider than the dock's minimum width."""
        b = self._lock_btn
        b.setChecked(bool(locked))
        text = "🔒 Tags locked" if locked else "🔓 Tags unlocked"
        if not self._hidden_btn.isHidden():
            text = text.split(" ", 1)[0]            # the padlock alone
        b.setText(text)
        b.setToolTip(lock_tip(locked))
        b.setStyleSheet(_LOCKED_BTN_QSS if locked else _UNLOCKED_BTN_QSS)

    def _refresh(self):
        """Sync the cards with the markers; while hidden (after the first sync),
        only mark the panel dirty: showEvent catches up."""
        if self._built and not self.isVisible():
            self._dirty = True
            return
        self._sync()

    def showEvent(self, event):
        super().showEvent(event)
        if self._dirty:                             # changed while hidden: catch up
            self._sync()

    def _sync(self):
        self._built = True
        self._dirty = False
        in_lens = self.markers.visible(include_hidden=True)     # the lens, by time
        show_hidden = self._hidden_btn.isChecked()
        names = self._names("device")
        q = self._search.text().strip().lower()
        ms = [m for m in in_lens
              if (show_hidden or self.markers.hidden_reason(m) is None)
              and (not q or self._matches(m, q, names))]
        hl = self.markers.highlight
        if hl and all(m.id != hl for m in ms):          # the hovered card goes away
            self.markers.set_highlight("")
        # split by shape: a RECORDING is a slice (a span over the data), a TAG is
        # a point in time. Show them as two distinct sections, not one flat list.
        recs = [m for m in ms if m.is_region]
        tags = [m for m in ms if not m.is_region]
        old, self._cards = self._cards, {}
        live, top = [], []
        if in_lens:                                     # nothing to filter otherwise
            top.append(self._sync_filters(in_lens, names))
        elif self._filters is not None:
            self._filters.setVisible(False)
        for title, section in (("Recordings", recs), ("Tags", tags)):   # slices, points
            if section:
                live.append(title)
                top.append(self._sync_section(title, section, old))
        for card, _sig in old.values():             # deleted, out of the lens, hidden,
            _dispose_widget(card)                   # or past the section's cap
        for title in [t for t in self._groups if t not in live]:
            self._drop_more(title)                  # the section emptied
            self._order.pop(title, None)
            _dispose_widget(self._groups.pop(title))
        n_hidden = self.markers.hidden_count()
        self._hidden_btn.setText(f"Hidden ({n_hidden})")
        want_hidden_btn = n_hidden > 0 or show_hidden
        if self._hidden_btn.isHidden() == want_hidden_btn:    # it comes or goes:
            self._hidden_btn.setVisible(want_hidden_btn)
            self._show_lock(tag_lock().locked())    # the lock's text follows (_show_lock)
        n_out = self._n_outside()
        self._sync_devices_tip(n_out)
        if not ms:
            if self._placeholder is None:
                self._placeholder = QLabel()
                self._placeholder.setStyleSheet("color:#7f8a99;")
                self._placeholder.setWordWrap(True)
            if q:
                text = f"No tags match “{self._search.text().strip()}”."
            elif in_lens:
                text = ("Every tag here is hidden.\nOpen Filters, or list them with "
                        f"“Hidden ({n_hidden})”.")
            elif n_out:
                text = (f"Not shown: {_events(n_out)} from devices this project "
                        "doesn't curate.\nUntick “Only curated devices” to show them, "
                        "or curate those devices' channels (Sources ▸ ✔ Curate).")
            elif self.markers.lens is not None:
                text = "No events here.\nTick “All projects” to widen the lens."
            else:
                text = "No events.\nDrop a tag with “＋ Tag”, or hit ● Record."
            self._placeholder.setText(text)
            top.append(self._placeholder)
        elif self._placeholder is not None:
            _dispose_widget(self._placeholder)
            self._placeholder = None
        if not _same_widgets(top, self._top):
            while self._layout.count():             # widgets stay parented (reused)
                self._layout.takeAt(0)
            for w in top:
                self._layout.addWidget(w)
            self._layout.addStretch(1)
            self._top = top
        if self._filters is not None and in_lens and self._filters.isHidden():
            self._filters.setVisible(True)          # laid out again after an empty lens
        total = len(self.markers.all())
        self._label.setText(f"Events  ({len(ms)}/{total})" if len(ms) != total
                            else f"Events  ({len(ms)})")

    def _n_outside(self) -> int:
        """The events 'Only curated devices' alone keeps off the list: what
        unticking it would list (hidden ones count only in the Hidden mode)."""
        return self.markers.outside_device_lens(
            include_hidden=self._hidden_btn.isChecked())

    def _on_devices_toggled(self, on: bool) -> None:
        if self._on_device_lens:
            self._on_device_lens(on)
        # the lens may not change (a project that curates nothing: no lens either
        # way), so no re-render would refresh the tooltip: do it here
        self._sync_devices_tip(self._n_outside())

    def _sync_devices_tip(self, n_out: int) -> None:
        """The 'Only curated devices' tooltip: what it does, and how many events
        it keeps out of view right now (or that it has nothing to narrow)."""
        tip = ("Show device events only from the devices this project curates (a "
               "channel in Sources ▸ ✔ Curate). Your own tags are always shown.")
        if n_out:
            tip += f"\n{_events(n_out)} from other devices out of view now."
        elif self._devices.isChecked() and self.markers.device_lens is None:
            tip += "\nThis project curates no channels, so every device's events show."
        if tip != self._devices_tip:
            self._devices_tip = tip
            self._devices.setToolTip(tip)

    # -- the Filters section ---------------------------------------------------
    def _names(self, axis: str = "device") -> dict:
        """{value: display name} for one group axis (device ids -> device names,
        sample ids -> sample names), from the app's ``names_provider(axis)``."""
        return self._names_provider(axis) if self._names_provider is not None else {}

    def refresh_names(self) -> None:
        """The names behind an axis changed (a sample renamed, added or deleted):
        re-sync, so the Filters rows show the new names."""
        self._refresh()

    def set_sample_chooser(self, widget) -> None:
        """Put the current-sample chooser (ui.samples.SampleChooser) under the
        panel's header rows, above the search box (DESIGN §18.2)."""
        lay = self.layout()
        if isinstance(lay, QVBoxLayout):
            lay.insertWidget(max(lay.indexOf(self._search), 0), widget)

    @staticmethod
    def _matches(m, q: str, names: dict) -> bool:
        """Every word of the (lower-cased) query occurs in the tag's label, comment,
        type, severity or emitting device."""
        hay = " ".join((m.label, m.comment, m.kind, m.severity,
                        names.get(m.origin_id, m.origin_id or ""))).lower()
        return all(w in hay for w in q.split())

    @staticmethod
    def _group_title(axis: str, value: str, names: dict) -> str:
        if axis == "device":
            return names.get(value) or value or "(unknown device)"
        if axis == "label" and not value:
            return "(no label)"
        if axis == "sample":
            return "No sample" if value == NO_SAMPLE else (names.get(value) or value)
        return value

    def _sync_filters(self, in_lens, names):
        """The Filters section: a group axis, one checkbox per value in the lens
        (ticked = shown, with its count), All / None for that axis, and an
        'Unhide N tags' for the ones hidden one by one. The rows are rebuilt only
        when the axis or the values change; a hide or show just re-ticks them."""
        grp = self._filters
        if grp is None:
            grp = self._filters = CollapsibleGroup(
                "Filters", 0, "Filters" in self._collapsed, self._on_group_toggle,
                action=("Reset", self.markers.unhide_all))
            host = QWidget()
            fl = QVBoxLayout(host)
            fl.setContentsMargins(0, 0, 0, 0)
            fl.setSpacing(4)
            axis_row = QHBoxLayout()
            axis_row.setSpacing(6)
            lbl = QLabel("Group by")
            lbl.setStyleSheet("color:#8b95a4; font-size:11px;")
            for key, title in GROUP_AXES:
                self._axis_box.addItem(title, key)
            self._axis_box.currentIndexChanged.connect(self._on_axis)
            axis_row.addWidget(lbl)
            axis_row.addWidget(self._axis_box, 1)
            for text, hide, tip in (("All", False, "Show every group on this axis"),
                                    ("None", True, "Hide every group on this axis")):
                b = QToolButton()
                b.setText(text)
                b.setToolTip(tip)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setStyleSheet(_SMALL_BTN_QSS)
                b.clicked.connect(lambda _=False, h=hide: self._set_axis_hidden(h))
                axis_row.addWidget(b)
            fl.addLayout(axis_row)
            self._filter_list.setContentsMargins(0, 0, 0, 0)
            self._filter_list.setSpacing(2)
            fl.addLayout(self._filter_list)
            self._unhide_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._unhide_btn.setStyleSheet(_SMALL_BTN_QSS)
            self._unhide_btn.clicked.connect(self._unhide_tags)
            fl.addWidget(self._unhide_btn, 0, Qt.AlignmentFlag.AlignLeft)
            grp.set_widgets([host])
        axis = self._filter_axis
        if axis != "device":                    # names per axis (sample ids -> names)
            names = self._names(axis)
        counts = self.markers.group_counts(axis, in_lens)
        rows = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        sig = (axis, tuple(rows),
               tuple(sorted(names.items())) if axis in ("device", "sample") else ())
        if sig != self._filter_sig:
            self._filter_sig = sig
            while self._filter_list.count():
                item = self._filter_list.takeAt(0)
                w = item.widget() if item is not None else None
                if w is not None:
                    _dispose_widget(w)
            self._filter_rows = {}
            for value, n in rows:
                cb = QCheckBox(f"{self._group_title(axis, value, names)}  ({n})")
                cb.setStyleSheet("QCheckBox { font-size:11px; color:#c7d0db; }")
                cb.setToolTip(f"{n} tag{'s' if n != 1 else ''} in this group: "
                              "untick to hide them all, list and charts")
                key = group_key(axis, value)
                cb.toggled.connect(lambda on, k=key: self.markers.set_group_hidden(k, not on))
                self._filter_list.addWidget(cb)
                self._filter_rows[value] = cb
        for value, cb in self._filter_rows.items():
            want = not self.markers.is_group_hidden(group_key(axis, value))
            if cb.isChecked() != want:
                cb.blockSignals(True)
                cb.setChecked(want)
                cb.blockSignals(False)
        n_single = sum(1 for m in in_lens if self.markers.is_hidden(m.id))
        self._unhide_btn.setText(
            f"Unhide {n_single} tag{'s' if n_single != 1 else ''} hidden with 👁")
        self._unhide_btn.setVisible(n_single > 0)
        grp.set_count(len(self.markers.hidden_groups))
        return grp

    def _on_axis(self, idx):
        self._filter_axis = self._axis_box.itemData(idx) or "label"
        self._sync()

    def _set_axis_hidden(self, hide: bool):
        for value in list(self._filter_rows):
            self.markers.set_group_hidden(group_key(self._filter_axis, value), hide)

    def _unhide_tags(self):
        for m in self.markers.visible(include_hidden=True):
            if self.markers.is_hidden(m.id):
                self.markers.set_hidden(m.id, False)

    def set_show_all(self, on: bool) -> None:
        """Reflect a restored 'All projects' lens without re-announcing it."""
        self._all.blockSignals(True)
        self._all.setChecked(bool(on))
        self._all.blockSignals(False)

    def set_curated_only(self, on: bool) -> None:
        """Reflect a restored 'Only curated devices' lens without re-announcing it."""
        self._devices.blockSignals(True)
        self._devices.setChecked(bool(on))
        self._devices.blockSignals(False)
        self._sync_devices_tip(self._n_outside())

    def _on_card_hover(self, mid: str) -> None:
        self.markers.set_highlight(mid)

    def _kinds(self) -> list:
        """The tag types in use (for the dialog's Type list)."""
        return sorted({m.kind for m in self.markers.all()} - {RECORDING, MEDIA})

    def _sync_section(self, title, section, old):
        """Sync one section (its time-sorted markers) and return its group: the
        most recent markers up to the section's limit, each reusing its card from
        `old` (mid -> (card, signature), popped) while the signature matches, then a
        'Show N older…' button when markers are left out."""
        shown = section[-self._limit.get(title, self._cap):]
        widgets = []
        for m in shown:
            sig = self._signature(m)
            prev = old.pop(m.id, None)
            if prev is not None and prev[1] == sig:
                card = prev[0]
            else:
                if prev is not None:
                    _dispose_widget(prev[0])
                card = self._row(m)
            self._cards[m.id] = (card, sig)
            widgets.append(card)
        hidden = len(section) - len(shown)
        if hidden:
            widgets.append(self._more_button(title, hidden))
        else:
            self._drop_more(title)
        grp = self._groups.get(title)
        if grp is None:
            grp = self._groups[title] = CollapsibleGroup(
                title, len(section), title in self._collapsed, self._on_group_toggle)
        else:
            grp.set_count(len(section))
        if not _same_widgets(widgets, self._order.get(title)):   # reorder on change only
            grp.set_widgets(widgets)
            self._order[title] = widgets
        return grp

    def _more_button(self, title, hidden):
        b = self._more.get(title)
        if b is None:
            b = self._more[title] = QToolButton()
            b.setCursor(Qt.PointingHandCursor)
            b.setStyleSheet(
                "QToolButton { color:#8b95a4; font-size:11px; border:none;"
                " padding:3px 4px; } QToolButton:hover { color:#c7d0db; }")
            b.clicked.connect(lambda _=False, t=title: self._show_older(t))
        b.setText(f"Show {hidden} older…")
        return b

    def _drop_more(self, title):
        b = self._more.pop(title, None)
        if b is not None:
            _dispose_widget(b)

    def _show_older(self, title):
        """'Show N older…': this section shows another _cap cards."""
        self._limit[title] = self._limit.get(title, self._cap) + self._cap
        self._sync()

    def _signature(self, m):
        """What _row renders from the marker. A card is reused while this is
        unchanged, so every marker field _row shows must be in here."""
        return (m.label, m.color, m.t, m.t_end, m.comment, m.kind, m.severity,
                m.is_region, self._time_text(m), self._thumb_path(m),
                self.markers.hidden_reason(m))

    def _info_text(self, m):
        """The session-clock reading (the card's tooltip)."""
        if m.is_region:
            return (f"{self.clock.rel(m.t):.0f}–{self.clock.rel(m.t_end):.0f}s "
                    f"· {m.duration:.0f}s")
        return f"t={self.clock.rel(m.t):.1f}s"

    def _time_text(self, m):
        """The card's right side: the wall-clock time (a recording: its span and
        length), prefixed by the type when it is not a plain tag and by the
        severity when it is not info."""
        if m.is_region:
            txt = (f"{_clock_text(m.t)} – {_clock_text(m.t_end, ref=m.t)} · "
                   f"{_duration_text(m.duration)}")
        else:
            txt = _clock_text(m.t)
        if m.kind not in (TAG, RECORDING, MEDIA):
            txt = f"{m.kind} · {txt}"
        if m.severity in ("warn", "error", "critical"):
            txt = f"⚠ {m.severity} · {txt}"
        return txt

    def _on_group_toggle(self, title, collapsed):
        (self._collapsed.add if collapsed else self._collapsed.discard)(title)

    def _media_path(self, m):
        """A media tag's file path per media_resolver, or None."""
        if m.kind != "media" or self._media_resolver is None:
            return None
        try:
            return self._media_resolver(m) or None
        except Exception:                                # noqa: BLE001
            return None

    def _thumb_path(self, m):
        """The path of the thumbnail _row shows for m, or None when it shows none.
        In the signature, so a photo that becomes loadable gets a new card."""
        path = self._media_path(m)
        return path if path is not None and self._load_thumb(path) is not None else None

    def _media_thumb(self, m):
        """A 44 px-high thumbnail for a media tag whose file is on this machine
        (None otherwise — the 🖼 button then reports 'file on another box')."""
        path = self._media_path(m)
        return None if path is None else self._load_thumb(path)

    def _load_thumb(self, path):
        """Cached per path: every sync asks for the shown media tags' thumbnails
        (the card signature carries the path), and re-reading every photo from disk
        each time would not scale. A file that does not load is not cached."""
        pm = self._thumbs.get(path)
        if pm is None:
            src = QPixmap(path)
            if src.isNull():
                return None
            pm = src.scaledToHeight(44, Qt.SmoothTransformation)
            self._thumbs[path] = pm
        return pm

    def _row(self, m):
        hidden = self.markers.hidden_reason(m)           # None, "tag" or a group key
        card = _EventCard(m.id, self._on_card_hover)
        card.setObjectName("EventCard")
        card.setStyleSheet(
            "#EventCard { background:#121620; border:1px dashed #2a3242;"
            " border-radius:8px; }" if hidden else
            "#EventCard { background:#171c26; border:1px solid #232a38;"
            " border-radius:8px; }")
        card.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        card.customContextMenuRequested.connect(
            lambda pos, mid=m.id, c=card: self._card_menu(mid, c.mapToGlobal(pos)))
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(4)
        is_rec = m.is_region
        top = QHBoxLayout()
        top.setSpacing(6)
        dot = QLabel()
        dot.setFixedSize(10, 10)
        dot.setStyleSheet(f"background:{m.color}; border-radius:5px;")
        name = QLabel(("◧ " if is_rec else "") + m.label)
        name.setStyleSheet("font-weight:700;" + (" color:#6b7382;" if hidden else ""))
        info = QLabel(self._time_text(m))
        info.setStyleSheet("color:#7f8a99; font-size:10px;")
        info.setToolTip(f"{self._info_text(m)} on the session clock")
        top.addWidget(dot)
        top.addWidget(name)
        top.addStretch(1)
        top.addWidget(info)
        if not is_rec and self._on_jump is not None:     # points: jump the timeline here
            jump = QToolButton()
            jump.setText("⌖")
            jump.setToolTip("Jump the timeline to this tag")
            jump.clicked.connect(lambda _=False, mid=m.id: self._on_jump(mid))
            top.addWidget(jump)
        if self._projects_provider is not None:
            proj = QToolButton()
            proj.setText("🏷")
            proj.setToolTip("Assign to projects")
            proj.clicked.connect(
                lambda _=False, mid=m.id, b=None: self._assign_menu(mid, self.sender()))
            top.addWidget(proj)
        if m.kind == "media" and self._on_open_media is not None:
            show = QToolButton()
            show.setText("🖼")
            show.setToolTip("Open the photo")
            show.clicked.connect(lambda _=False, mid=m.id: self._on_open_media(mid))
            top.addWidget(show)
        thumb = self._media_thumb(m)
        if thumb is not None:
            pic = QToolButton()                          # the thumbnail IS a button
            pic.setIcon(QIcon(thumb))
            pic.setIconSize(thumb.size())
            pic.setToolTip("Open the photo")
            pic.setStyleSheet("QToolButton{border:1px solid #232a38;"
                              "border-radius:4px;padding:1px;}")
            if self._on_open_media is not None:
                pic.clicked.connect(
                    lambda _=False, mid=m.id: self._on_open_media(mid))
            lay.addWidget(pic, 0, Qt.AlignLeft)
        eye = QToolButton()
        if hidden is None:
            eye.setText("👁")
            eye.setToolTip("Hide this tag from the list and the charts.\n"
                           "Right-click the card to hide its whole group.")
            eye.clicked.connect(
                lambda _=False, mid=m.id: self.markers.set_hidden(mid, True))
        elif hidden == "tag":
            eye.setText("⊘")
            eye.setToolTip("Hidden with 👁. Click to show this tag again.")
            eye.clicked.connect(
                lambda _=False, mid=m.id: self.markers.set_hidden(mid, False))
        else:
            axis, _, value = hidden.partition(":")
            axis_title = (dict(GROUP_AXES).get(axis) or axis).lower()
            eye.setText("⊘")
            eye.setToolTip(f"Hidden with the {axis_title} group "
                           f"“{self._group_title(axis, value, self._names(axis))}”."
                           "\nClick to show that group again.")
            eye.clicked.connect(
                lambda _=False, k=hidden: self.markers.set_group_hidden(k, False))
        edit = QToolButton()
        edit.setText("✎")
        edit.setToolTip("Edit label, comment, type, severity, colour")
        edit.clicked.connect(lambda _=False, mid=m.id: self._edit(mid))
        rm = QToolButton()
        rm.setText("✕")
        rm.clicked.connect(lambda _=False, mid=m.id: self.markers.remove(mid))
        top.addWidget(eye)
        top.addWidget(edit)
        top.addWidget(rm)
        lay.addLayout(top)
        if m.comment:
            c = QLabel(m.comment)
            c.setStyleSheet("color:#8b95a4; font-size:11px;")
            c.setWordWrap(True)
            lay.addWidget(c)
        if is_rec:
            acts = QHBoxLayout()
            acts.setSpacing(4)
            for text, cb in (("⤢ Zoom", self._on_zoom),
                             ("⬇ CSV", self._on_export_csv),
                             ("🖼 Plots", self._on_export_plots)):
                if cb is None:
                    continue
                b = QToolButton()
                b.setText(text)
                b.clicked.connect(lambda _=False, cb=cb, mid=m.id: cb(mid))
                acts.addWidget(b)
            acts.addStretch(1)
            lay.addLayout(acts)
        return card

    def _assign_menu(self, mid, anchor):
        """A checkable menu of projects → add/remove this tag's membership (a tag
        can be in many). Reopen to toggle several."""
        m = self.markers.get(mid)
        if m is None or self._projects_provider is None:
            return
        member = set(m.projects or [])
        menu = QMenu(self)
        any_proj = False
        for pid, name in self._projects_provider():
            any_proj = True
            act = menu.addAction(name)
            act.setCheckable(True)
            act.setChecked(pid in member)
            act.toggled.connect(
                lambda on, pid=pid, mid=mid:
                self.markers.add_to_project(mid, pid) if on
                else self.markers.remove_from_project(mid, pid))
        if not any_proj:
            menu.addAction("(no projects)").setEnabled(False)
        pos = (anchor.mapToGlobal(anchor.rect().bottomLeft())
               if anchor is not None else self.cursor().pos())
        menu.exec(pos)

    def _edit(self, mid):
        m = self.markers.get(mid)
        if m is None:
            return
        dlg = _MarkerDialog(m.label, m.comment, self, kind=m.kind,
                            severity=m.severity, color=m.color, kinds=self._kinds(),
                            lock_kind=m.kind in (RECORDING, MEDIA),
                            proc_kinds=self.procedure_kinds())
        if dlg.exec():
            f = dlg.fields()
            self.markers.update(mid, label=f["label"] or m.label, comment=f["comment"],
                                kind=f["kind"], severity=f["severity"], color=f["color"])

    def _card_menu(self, mid, gpos):
        self._exec_menu(self._group_menu(mid), gpos)

    @staticmethod
    def _exec_menu(menu, gpos) -> None:
        if menu is not None:
            menu.exec(gpos)

    def _background_menu(self):
        """Right-click between the cards: a new tag, stamped now (the toolbar's
        ＋ Tag). Nothing until the app wires ``on_add_tag``."""
        cb = self._on_add_tag
        if cb is None:
            return None
        menu = QMenu(self)
        act = menu.addAction("Add tag…")
        if act is not None:
            act.triggered.connect(lambda _=False, cb=cb: cb(None))
        return menu

    def _group_menu(self, mid):
        """Right-click on a card: *Add tag at <this event's time>…* (a note at the
        moment a device event or another tag marks) and *Add recording at <that
        time>…* (a card has no time axis: one minute from there), then
        hide (or show) every tag that shares this one's label, device, type,
        severity or origin, with the count, plus Edit."""
        m = self.markers.get(mid)
        if m is None:
            return None
        in_lens = self.markers.visible(include_hidden=True)
        keys = group_keys(m)
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        cb = self._on_add_tag
        if cb is not None:
            add = menu.addAction(f"Add tag at {_clock_text(m.t)}…")
            if add is not None:
                add.triggered.connect(lambda _=False, cb=cb, t=float(m.t): cb(t))
        rec_cb = self.on_add_recording
        if rec_cb is not None:
            text, enabled, tip = recording_entry(float(m.t), None)
            rec = menu.addAction(text)
            if rec is not None:
                rec.setEnabled(enabled)
                rec.setToolTip(tip)
                rec.triggered.connect(
                    lambda _=False, cb=rec_cb, t=float(m.t): cb(t, None))
        if cb is not None or rec_cb is not None:
            menu.addSeparator()
        for axis, title in GROUP_AXES:
            key = next((k for k in keys if k.startswith(axis + ":")), None)
            if key is None:
                continue
            value = key[len(axis) + 1:]
            n = sum(1 for x in in_lens if key in group_keys(x))
            hidden = self.markers.is_group_hidden(key)
            act = menu.addAction(
                f"{'Show' if hidden else 'Hide'} all with {title.lower()} "
                f"“{self._group_title(axis, value, self._names(axis))}”  ({n})")
            if act is not None:
                act.triggered.connect(
                    lambda _=False, k=key, h=hidden: self.markers.set_group_hidden(k, not h))
        menu.addSeparator()
        edit = menu.addAction("Edit…")
        if edit is not None:
            edit.triggered.connect(lambda _=False: self._edit(mid))
        return menu


# --------------------------------------------------------------------------- #
#  CV text-detection config — the ROI editor
# --------------------------------------------------------------------------- #
class _ROIEditor(QWidget):
    """Shows a live frame; lets the user rubber-band a ROI and draws existing
    detector regions. ROIs are kept in image-pixel coordinates."""

    roi_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._img = None
        self._rois = []          # (label, (x,y,w,h), color, selected)
        self._roi = None         # current committed ROI (image coords)
        self._drag0 = self._drag1 = None
        self.setMinimumSize(480, 340)

    def set_frame(self, img):
        self._img = img
        self.update()

    def set_rois(self, rois):
        self._rois = rois
        self.update()

    def current_roi(self):
        return self._roi

    def set_current_roi(self, roi):
        self._roi = roi
        self.update()

    # -- coordinate mapping --------------------------------------------------
    def _content_rect(self) -> QRect:
        if self._img is None or self._img.isNull():
            return self.rect()
        iw, ih = self._img.width(), self._img.height()
        if iw == 0 or ih == 0:
            return self.rect()
        s = min(self.width() / iw, self.height() / ih)
        w, h = int(iw * s), int(ih * s)
        return QRect((self.width() - w) // 2, (self.height() - h) // 2, w, h)

    def _to_image(self, pt):
        cr = self._content_rect()
        if self._img is None or cr.width() == 0 or cr.height() == 0:
            return (0, 0)
        iw, ih = self._img.width(), self._img.height()
        x = (pt.x() - cr.x()) * iw / cr.width()
        y = (pt.y() - cr.y()) * ih / cr.height()
        return (max(0, min(iw, x)), max(0, min(ih, y)))

    def _to_widget(self, roi) -> QRect:
        cr = self._content_rect()
        if self._img is None:
            return QRect()
        iw, ih = self._img.width(), self._img.height()
        x, y, w, h = roi
        sx, sy = cr.width() / iw, cr.height() / ih
        return QRect(int(cr.x() + x * sx), int(cr.y() + y * sy),
                     int(w * sx), int(h * sy))

    # -- mouse ---------------------------------------------------------------
    def mousePressEvent(self, e):  # noqa: N802
        if self._img is not None and not self._img.isNull():
            self._drag0 = self._drag1 = e.pos()
            self.update()

    def mouseMoveEvent(self, e):  # noqa: N802
        if self._drag0 is not None:
            self._drag1 = e.pos()
            self.update()

    def mouseReleaseEvent(self, e):  # noqa: N802
        if self._drag0 is None:
            return
        p0, p1 = self._to_image(self._drag0), self._to_image(e.pos())
        x, y = int(min(p0[0], p1[0])), int(min(p0[1], p1[1]))
        w, h = int(abs(p1[0] - p0[0])), int(abs(p1[1] - p0[1]))
        self._drag0 = self._drag1 = None
        if w >= 4 and h >= 4:
            self._roi = (x, y, w, h)
            self.roi_changed.emit()
        self.update()

    def paintEvent(self, _ev):  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0b0e13"))
        if self._img is None or self._img.isNull():
            p.setPen(QColor("#5b6b7f"))
            p.drawText(self.rect(), Qt.AlignCenter, "waiting for camera frames…")
            return
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawImage(self._content_rect(), self._img)
        for label, roi, color, selected in self._rois:
            r = self._to_widget(roi)
            pen = QPen(QColor(color))
            pen.setWidth(3 if selected else 2)
            p.setPen(pen)
            p.drawRect(r)
            p.fillRect(QRect(r.x(), r.y() - 16, max(36, len(label) * 8), 15),
                       QColor(color))
            p.setPen(QColor("#0b0e13"))
            p.drawText(r.x() + 3, r.y() - 4, label)
        if self._roi is not None:
            pen = QPen(QColor("#4fc3f7"))
            pen.setStyle(Qt.DashLine)
            pen.setWidth(2)
            p.setPen(pen)
            p.drawRect(self._to_widget(self._roi))
        if self._drag0 is not None and self._drag1 is not None:
            pen = QPen(QColor("#ffd54f"))
            pen.setStyle(Qt.DashLine)
            pen.setWidth(2)
            p.setPen(pen)
            p.drawRect(QRect(self._drag0, self._drag1))


class ImageConfigDialog(QDialog):
    """Add/edit OCR text-detection sources on one image (camera) display sink.

    Its preview (Test read, the Live tick, a redrawn ROI) reads off the GUI thread:
    the ROI is cropped on the GUI thread and read by the preview detector in the
    dialog's own one-thread pool, at most one read in flight. A request while one
    runs marks the preview dirty; ``_refresh_frame`` shows a finished read and then
    requests the dirty one."""

    def __init__(self, dashboard: Dashboard, sink_key: str, parent=None):
        super().__init__(parent)
        self.dashboard = dashboard
        self.sink_key = sink_key
        sink = dashboard._sinks.get(sink_key)
        self.panel = sink.panel if sink is not None else None
        self.setWindowTitle(f"Text detection — {sink.name if sink else ''}")
        self.setMinimumSize(940, 580)

        root = QHBoxLayout(self)
        left = QVBoxLayout()
        self.editor = _ROIEditor()
        left.addWidget(self.editor, 1)
        hint = QLabel("Drag a box over the value to read, set the options, "
                      "then “Add detection”.  OCR: " + ocr_backend())
        hint.setStyleSheet("color:#8b95a4; font-size:11px;")
        hint.setWordWrap(True)
        left.addWidget(hint)
        root.addLayout(left, 3)
        root.addLayout(self._build_form(), 2)

        self._selected_did = None
        # the preview's OCR (1-2 s a read, plus the model's first load) runs here
        self._preview_pool = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="fd-ocr-preview")
        self._preview_fut = None           # the read in flight (None: idle)
        self._preview_det = None           # the detector it reads with
        self._preview_dirty = False        # asked again while it ran
        # a drawn ROI previews once it settles, not on every redraw
        self._roi_debounce = QTimer(self)
        self._roi_debounce.setSingleShot(True)
        self._roi_debounce.setInterval(250)
        self._roi_debounce.timeout.connect(self._request_preview)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh_frame)
        self._timer.start(150)
        self.editor.roi_changed.connect(lambda: self._roi_debounce.start())
        self._reload_list()

    # -- form ----------------------------------------------------------------
    def _spin(self, lo, hi, val, step=1.0, decimals=0, prefix="", suffix=""):
        s = QDoubleSpinBox() if decimals else QSpinBox()
        s.setRange(lo, hi)
        s.setValue(val)
        if decimals:
            s.setDecimals(decimals)
        s.setSingleStep(step)
        if prefix:
            s.setPrefix(prefix)
        if suffix:
            s.setSuffix(suffix)
        return s

    def _build_form(self):
        right = QVBoxLayout()
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight)
        self._name = QLineEdit("Reading")
        self._unit = QLineEdit()
        self._unit.setPlaceholderText("unit")
        self._unit.setFixedWidth(70)
        form.addRow("Name", self._pair(self._name, self._unit, 1, 0))
        self._engine = QComboBox()
        for key, label in (available_engines() or [("tesseract", "Tesseract")]):
            self._engine.addItem(label, key)
        form.addRow("Engine", self._engine)
        self._type = QComboBox()
        for val, label in PARSE_LABELS:
            self._type.addItem(label, val)
        self._type.currentIndexChanged.connect(self._on_type)
        self._fail = QComboBox()
        for val, label in FAIL_LABELS:
            self._fail.addItem(label, val)
        form.addRow("Type", self._pair(self._type, self._fail, 1, 1))
        self._whitelist = QLineEdit(WHITELIST_PRESETS["float"])
        form.addRow("Whitelist", self._whitelist)
        self._decimal = QComboBox()               # numeric types only (_on_type)
        for val, label in DECIMAL_LABELS:
            self._decimal.addItem(label, val)
        form.addRow("Decimal", self._decimal)
        self._min_conf = self._spin(0.0, 1.0, 0.7, step=0.05, decimals=2)
        self._min_conf.setToolTip(
            "Refuse a read the engine scores below this (status 1). Tesseract "
            "reports no score, so it is not applied there.")
        form.addRow("Min confidence", self._min_conf)

        # preprocessing
        self._invert = QCheckBox("Invert")
        self._thresh = QCheckBox("Threshold")
        self._adaptive = QCheckBox("Adaptive")
        self._denoise = QCheckBox("Denoise")
        pp = QHBoxLayout()
        for w in (self._invert, self._thresh, self._adaptive, self._denoise):
            pp.addWidget(w)
        pp.addStretch(1)
        form.addRow("Clean-up", self._wrap(pp))
        self._scale = self._spin(1, 6, 3, prefix="×")
        self._rotate = self._spin(-45, 45, 0, step=0.5, decimals=1, suffix="°")
        sr = QHBoxLayout()
        sr.addWidget(QLabel("Scale"))
        sr.addWidget(self._scale)
        sr.addWidget(QLabel("Rotate"))
        sr.addWidget(self._rotate)
        sr.addStretch(1)
        form.addRow("", self._wrap(sr))

        # value pipeline
        self._gain = self._spin(-1e6, 1e6, 1.0, step=0.1, decimals=4)
        self._offset = self._spin(-1e9, 1e9, 0.0, step=0.1, decimals=4)
        vt = QHBoxLayout()
        vt.addWidget(QLabel("gain ×"))
        vt.addWidget(self._gain)
        vt.addWidget(QLabel("+ offset"))
        vt.addWidget(self._offset)
        vt.addStretch(1)
        form.addRow("Value", self._wrap(vt))
        self._vmin = QLineEdit()
        self._vmin.setPlaceholderText("min")
        self._vmax = QLineEdit()
        self._vmax.setPlaceholderText("max")
        rg = QHBoxLayout()
        rg.addWidget(self._vmin)
        rg.addWidget(QLabel("…"))
        rg.addWidget(self._vmax)
        rg.addStretch(1)
        form.addRow("Accept range", self._wrap(rg))
        self._smooth = self._spin(1, 25, 1, suffix=" smpl")
        self._rate = self._spin(0.1, 10, 5, step=0.5, decimals=1, suffix=" Hz")
        sm = QHBoxLayout()
        sm.addWidget(QLabel("Stabilise"))
        sm.addWidget(self._smooth)
        sm.addWidget(QLabel("Rate"))
        sm.addWidget(self._rate)
        sm.addStretch(1)
        form.addRow("Sampling", self._wrap(sm))
        right.addLayout(form)

        # live preview
        self._preview = QLabel("draw a box, then Test")
        self._preview.setFixedHeight(64)
        self._preview.setAlignment(Qt.AlignCenter)
        self._preview.setStyleSheet("background:#0b0e13; border:1px solid #232a38;")
        right.addWidget(self._preview)
        prow = QHBoxLayout()
        self._result = QLabel("—")
        self._result.setStyleSheet("font-family:monospace; color:#4fc3f7;")
        self._live = QCheckBox("Live")
        self._live.setChecked(True)
        prow.addWidget(self._result, 1)
        prow.addWidget(self._live)
        right.addLayout(prow)

        row = QHBoxLayout()
        test = QPushButton("Test read")
        test.clicked.connect(lambda: self._request_preview())
        self._add_btn = QPushButton("Add detection")
        self._add_btn.clicked.connect(self._add)
        row.addWidget(test)
        row.addWidget(self._add_btn)
        right.addLayout(row)

        lbl = QLabel("Detections")
        lbl.setStyleSheet("font-weight:700; margin-top:6px;")
        right.addWidget(lbl)
        self._list = QListWidget()
        self._list.currentRowChanged.connect(self._on_select)
        right.addWidget(self._list, 1)
        lrow = QHBoxLayout()
        upd = QPushButton("Update selected")
        upd.clicked.connect(self._update)
        rm = QPushButton("Remove selected")
        rm.clicked.connect(self._remove)
        lrow.addWidget(upd)
        lrow.addWidget(rm)
        right.addLayout(lrow)
        return right

    @staticmethod
    def _wrap(layout):
        w = QWidget()
        w.setLayout(layout)
        return w

    def _pair(self, a, b, sa, sb):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(a, sa)
        row.addWidget(b, sb)
        return self._wrap(row)

    # -- behaviour -----------------------------------------------------------
    def _on_type(self):
        kind = self._type.currentData()
        self._whitelist.setText(WHITELIST_PRESETS.get(kind, ""))
        self._decimal.setEnabled(kind in ("float", "int"))

    def _refresh_frame(self):
        if self.panel is not None:
            self.editor.set_frame(getattr(self.panel, "_last_img", None))
        self._collect_preview()
        # live preview: request a read every ~3rd tick (~450 ms) so the value
        # tracks; with a read still running this only marks the preview dirty
        self._preview_tick = getattr(self, "_preview_tick", 0) + 1
        if (getattr(self, "_live", None) is not None and self._live.isChecked()
                and self.editor.current_roi() is not None
                and self._preview_tick % 3 == 0):
            self._request_preview()

    @staticmethod
    def _opt_float(le):
        t = le.text().strip()
        try:
            return float(t) if t else None
        except ValueError:
            return None

    def _gather(self) -> dict:
        return dict(
            name=self._name.text().strip() or "Reading",
            unit=self._unit.text().strip(),
            engine=self._engine.currentData(),
            parse_as=self._type.currentData(),
            on_fail=self._fail.currentData(),
            whitelist=self._whitelist.text(),
            decimal=self._decimal.currentData(),
            min_conf=self._min_conf.value(),
            invert=self._invert.isChecked(),
            threshold=self._thresh.isChecked(),
            adaptive=self._adaptive.isChecked(),
            denoise=self._denoise.isChecked(),
            scale=self._scale.value(),
            rotate=self._rotate.value(),
            gain=self._gain.value(),
            offset=self._offset.value(),
            vmin=self._opt_float(self._vmin),
            vmax=self._opt_float(self._vmax),
            smooth=self._smooth.value(),
            rate_hz=self._rate.value(),
        )

    def _current_detector(self):
        cfg = self._gather()
        return Detector(id="_preview", sink_key=self.sink_key,
                        roi=self.editor.current_roi() or (0, 0, 1, 1), **cfg)

    def _request_preview(self):
        """Start a preview read of the ROI on the current frame, off the GUI thread
        (the Test button, the Live tick and a settled ROI all come here). With a
        read in flight it only marks the preview dirty. The ROI is cropped here
        (the frame is the GUI's) and read whole by the detector's own read path,
        the runner's."""
        roi = self.editor.current_roi()
        img = getattr(self.panel, "_last_img", None)
        if roi is None or img is None or img.isNull():
            self._result.setText("draw a box over a live frame first")
            return
        if self._preview_fut is not None:
            self._preview_dirty = True
            return
        rect = QRect(*(int(v) for v in roi)).intersected(img.rect())
        if rect.isEmpty():
            self._result.setText("draw a box over a live frame first")
            return
        det = self._current_detector()
        det.roi = (0, 0, rect.width(), rect.height())
        crop = qimage_to_rgb(img.copy(rect))
        self._preview_det = det
        self._preview_fut = self._preview_pool.submit(det.read, crop)

    def _collect_preview(self):
        """Show the preview read once it has finished (a failed read as 'preview
        failed'), then request the next one if it was asked for meanwhile."""
        fut = self._preview_fut
        if fut is None or not fut.done():
            return
        det, self._preview_fut, self._preview_det = self._preview_det, None, None
        try:
            value, text, status = fut.result()
        except Exception as e:
            self._result.setText(f"preview failed: {str(e) or type(e).__name__}")
        else:
            self._show_preview(det, value, text, status)
        if self._preview_dirty:
            self._preview_dirty = False
            self._request_preview()

    def _show_preview(self, det, value, text, status):
        dbg = det.last_debug
        if dbg is not None and dbg.ndim == 2:        # show what the engine sees
            h, w = dbg.shape
            qimg = QImage(dbg.tobytes(), w, h, w, QImage.Format.Format_Grayscale8)
            self._preview.setPixmap(QPixmap.fromImage(qimg).scaled(
                self._preview.width(), self._preview.height(),
                Qt.KeepAspectRatio, Qt.SmoothTransformation))
        conf = "" if det.last_conf is None else f"  conf {det.last_conf:.2f}"
        if det.last_reason:
            note = f"  (refused: {det.last_reason})"
        else:
            note = "  (outside accept range)" if status else ""
        self._result.setText(f"“{text}”{conf}  →  {value}" + note)

    def _add(self):
        roi = self.editor.current_roi()
        if roi is None:
            self._result.setText("draw a box first")
            return
        cfg = self._gather()
        self.dashboard.add_detector(self.sink_key, roi=roi, **cfg)
        self.editor.set_current_roi(None)
        self._reload_list()

    def _on_select(self, row):
        if row < 0 or row >= self._list.count():
            return
        did = self._list.item(row).data(Qt.UserRole)
        det = self.dashboard.detector(did)
        if det is None:
            return
        self._selected_did = did
        self._name.setText(det.name)
        self._unit.setText(det.unit)
        self._engine.setCurrentIndex(max(0, self._engine.findData(det.engine)))
        self._type.setCurrentIndex(max(0, self._type.findData(det.parse_as)))
        self._fail.setCurrentIndex(max(0, self._fail.findData(det.on_fail)))
        self._whitelist.setText(det.whitelist)
        self._decimal.setCurrentIndex(max(0, self._decimal.findData(det.decimal)))
        self._min_conf.setValue(det.min_conf)
        self._invert.setChecked(det.invert)
        self._thresh.setChecked(det.threshold)
        self._adaptive.setChecked(det.adaptive)
        self._denoise.setChecked(det.denoise)
        self._scale.setValue(det.scale)
        self._rotate.setValue(det.rotate)
        self._gain.setValue(det.gain)
        self._offset.setValue(det.offset)
        self._vmin.setText("" if det.vmin is None else f"{det.vmin:g}")
        self._vmax.setText("" if det.vmax is None else f"{det.vmax:g}")
        self._smooth.setValue(det.smooth)
        self._rate.setValue(det.rate_hz)
        self.editor.set_current_roi(det.roi)
        self._reload_list()

    def _update(self):
        if not self._selected_did:
            return
        cfg = self._gather()
        roi = self.editor.current_roi()
        if roi is not None:
            cfg["roi"] = roi
        self.dashboard.update_detector(self._selected_did, **cfg)
        self._reload_list()

    def _remove(self):
        if not self._selected_did:
            self._result.setText("select a detection in the list to remove it")
            return
        self.dashboard.remove_detector(self._selected_did)
        self._selected_did = None
        self.editor.set_current_roi(None)
        self._reload_list()

    def _reload_list(self):
        dets = self.dashboard.detectors_for(self.sink_key)
        self._list.blockSignals(True)
        self._list.clear()
        sel_row = -1
        for i, det in enumerate(dets):
            item = QListWidgetItem(f"{det.name}  ·  {det.parse_as}")
            item.setData(Qt.UserRole, det.id)
            self._list.addItem(item)
            if det.id == self._selected_did:
                sel_row = i
        if sel_row >= 0:
            self._list.setCurrentRow(sel_row)      # restore selection (signals off)
        else:
            self._selected_did = None
        self._list.blockSignals(False)
        rois = [(d.name, d.roi, color_for(f"cv/{d.id}"), d.id == self._selected_did)
                for d in dets]
        self.editor.set_rois(rois)

    def closeEvent(self, event):  # noqa: N802
        self._timer.stop()
        self._roi_debounce.stop()
        # a read in flight finishes on its own; nothing waits for it or shows it
        self._preview_pool.shutdown(wait=False, cancel_futures=True)
        super().closeEvent(event)


# --------------------------------------------------------------------------- #
#  Trend cursors — pick peaks off a spectrum as scalar sources
# --------------------------------------------------------------------------- #
class CursorDialog(QDialog):
    """Add/remove trend cursors on a spectrum panel: each extracts a scalar
    (peak / value-at / area) from a trace at an m/z and becomes a Source."""

    def __init__(self, dashboard: Dashboard, sink_key: str, parent=None):
        super().__init__(parent)
        self.dashboard = dashboard
        self.sink_key = sink_key
        sink = dashboard._sinks.get(sink_key)
        self.panel = sink.panel if sink is not None else None
        self.setWindowTitle(f"Peaks — {sink.name if sink else ''}")
        self.setMinimumWidth(380)

        root = QVBoxLayout(self)
        form = QFormLayout()
        self._source = QComboBox()
        form.addRow("Trace", self._source)
        self._name = QLineEdit()
        self._name.setPlaceholderText("name (optional)")
        form.addRow("Name", self._name)
        self._mz = QDoubleSpinBox()
        self._mz.setRange(0, 1000)
        self._mz.setDecimals(1)
        self._mz.setValue(18)
        self._mz.setSuffix(" m/z")
        form.addRow("Mass", self._mz)
        self._mode = QComboBox()
        for v, lbl in (("peak", "Peak"), ("value", "Value at"), ("area", "Area")):
            self._mode.addItem(lbl, v)
        self._width = QDoubleSpinBox()
        self._width.setRange(0.1, 20)
        self._width.setDecimals(1)
        self._width.setValue(1.0)
        self._width.setSuffix(" u")
        er = QHBoxLayout()
        er.addWidget(self._mode)
        er.addWidget(QLabel("±"))
        er.addWidget(self._width)
        er.addStretch(1)
        w = QWidget()
        w.setLayout(er)
        form.addRow("Extract", w)
        root.addLayout(form)
        add = QPushButton("Add peak")
        add.clicked.connect(self._add)
        root.addWidget(add)
        lbl = QLabel("Peaks")
        lbl.setStyleSheet("font-weight:700; margin-top:6px;")
        root.addWidget(lbl)
        self._list = QListWidget()
        root.addWidget(self._list, 1)
        rm = QPushButton("Remove selected")
        rm.clicked.connect(self._remove)
        root.addWidget(rm)
        dashboard.ports_changed.connect(self._reload)
        self._reload()

    def _trace_sources(self):
        return list(getattr(self.panel, "_curves", {}))

    def _add(self):
        key = self._source.currentData()
        if not key:
            self._name.setPlaceholderText("route a trace source to this panel first")
            return
        self.dashboard.add_cursor(
            key, self._mz.value(), name=self._name.text().strip() or None,
            mode=self._mode.currentData(), width=self._width.value())
        self._name.clear()

    def _remove(self):
        row = self._list.currentRow()
        if row >= 0:
            self.dashboard.remove_cursor(self._list.item(row).data(Qt.UserRole))

    def _reload(self):
        keys = self._trace_sources()
        cur = self._source.currentData()
        self._source.blockSignals(True)
        self._source.clear()
        for key in keys:
            sp = self.dashboard._sources.get(key)
            self._source.addItem(sp.short_label if sp else key, key)
        ix = self._source.findData(cur)
        if ix >= 0:
            self._source.setCurrentIndex(ix)
        self._source.blockSignals(False)
        self._list.clear()
        for key in keys:
            for c in self.dashboard.cursors_for(key):
                item = QListWidgetItem(f"{c.name}  ·  m/z {c.mz:g} · {c.mode}")
                item.setData(Qt.UserRole, c.id)
                self._list.addItem(item)


@dataclass
class ProjectActions:
    """The app verbs the ProjectNavigator invokes, bundled into one object so its
    constructor takes a single `actions` instead of 18 loose callbacks. Every field
    defaults to a safe no-op / falsy query, so a navigator builds (and tests) without
    wiring the whole app."""
    active_layout: Callable = field(default=lambda: None)      # () -> current layout name
    hub_enabled: Callable = field(default=lambda: False)       # () -> is a hub connected
    activate: Callable = field(default=lambda *a: None)        # (pid) switch project
    create_local: Callable = field(default=lambda *a: None)
    create_hub: Callable = field(default=lambda *a: None)
    reveal: Callable = field(default=lambda *a: None)          # reveal the project folder
    reveal_path: Callable = field(default=lambda *a: None)     # (path) reveal a folder
    share: Callable = field(default=lambda *a: None)           # (pid)
    clone: Callable = field(default=lambda *a: None)           # (pid)
    open_layout: Callable = field(default=lambda *a: None)     # (name)
    curate: Callable = field(default=lambda *a: None)
    add_layout: Callable = field(default=lambda *a: None)
    add_doc: Callable = field(default=lambda *a: None)
    add_bookmark: Callable = field(default=lambda *a: None)
    jump_window: Callable = field(default=lambda *a: None)     # (window)
    remove_bookmark: Callable = field(default=lambda *a: None)
    open_doc: Callable = field(default=lambda *a: None)        # (doc)
    edit: Callable = field(default=lambda *a: None)            # (verb, payload) dispatcher
    label_for: Callable = field(default=lambda key: key)       # (key) -> device-qualified
    #                                                            channel label (live+historic)
    procedure_rows: Callable = field(default=lambda: [])       # () -> [(text, payload, tip)]
    add_procedure: Callable = field(default=lambda *a: None)   # the Add procedure dialog
    # samples (DESIGN §18.2): the lab-wide catalog, shown under every project
    sample_store: Callable = field(default=lambda: None)       # () -> SampleStore | None
    current_sample: Callable = field(default=lambda: None)     # () -> sample id mounted now
    add_sample: Callable = field(default=lambda *a: None)      # () new sample dialog
    edit_sample: Callable = field(default=lambda *a: None)     # (sid) edit dialog
    set_current_sample: Callable = field(default=lambda *a: None)    # (sid)
    clear_current_sample: Callable = field(default=lambda *a: None)  # ()
    remove_sample: Callable = field(default=lambda *a: None)   # (sid) confirms first
    # the open layout's arrangement (DESIGN §8.5.6): fills a submenu of the open
    # layout's context menu with View ▸ Arrangement's entries
    arrangement_menu: Callable = field(default=lambda *a: None)   # (QMenu)


class ProjectNavigator(QWidget):
    """One OneNote-style tree for the whole left side: PROJECTS (notebooks) at the top
    level; the ACTIVE project expands into SECTIONS (Layouts, Channels, Recordings,
    Docs, Bookmarks) → item rows (pages). Click a project to switch to it; click an
    item to open it; right-click for add / remove / share / clone. A VIEW over the
    unchanged ProjectManager/Project model — it scans disk fresh on every refresh,
    keeping no mirrored index. Replaces the old Projects + Project Explorer panels.

    The Lab (``core.reserved``; the manager's ``reserved_projects``) gets one greyed
    row "Lab (needs a newer ferroDAC)" after the projects: not selectable, no
    actions, a click does nothing — this version never opens it. Its tooltip says
    where the copy's folder is kept."""

    SECTIONS = ("Layouts", "Channels", "Recordings", "Docs", "Bookmarks",
                "Procedures", "Samples")

    def __init__(self, manager, actions=None, parent=None):
        super().__init__(parent)
        self.manager = manager
        # ONE bundle of app verbs instead of 18 loose constructor callbacks — adding
        # a verb is a field on ProjectActions, not a new param threaded through here
        # and the call site (the audit's 'ProjectNavigator takes 18 constructor
        # callables'). Fields default to safe no-ops so a bare navigator still builds.
        self.actions = actions or ProjectActions()
        self._expanded = None        # set of stable keys; None = first build → expand all
        self._last_active = None      # active project id at last refresh (switch → re-expand)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)
        self._label = QLabel("Workspace")
        self._label.setStyleSheet("font-size:12px; font-weight:700; color:#c7d0db;")
        root.addWidget(self._label)
        self._tree = QTreeWidget()
        self._tree.setHeaderHidden(True)
        self._tree.setColumnCount(1)
        self._tree.setIndentation(14)
        self._tree.setExpandsOnDoubleClick(False)       # single click drives everything
        self._tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self._tree.customContextMenuRequested.connect(self._context_menu)
        self._tree.itemClicked.connect(self._on_clicked)
        self._tree.itemDoubleClicked.connect(self._on_double_clicked)
        self._tree.itemSelectionChanged.connect(self._update_action_bar)
        root.addWidget(self._tree, 1)
        # bottom: a persistent "＋ Project" + a CONTEXT-SENSITIVE action bar showing the
        # selected node's actions (open / rename / delete / add / share / …).
        bottom = QHBoxLayout()
        new = QToolButton()
        new.setText("＋ Project")
        new.setToolTip("Add a project")
        new.setToolButtonStyle(Qt.ToolButtonTextOnly)
        new.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(new)
        menu.addAction("Local folder…", lambda: self.actions.create_local())
        self._hub_action = menu.addAction("On the hub…", lambda: self.actions.create_hub())
        self._hub_action.setToolTip("Create a shared project on the hub (needs a connection)")
        new.setMenu(menu)
        bottom.addWidget(new)
        self._action_host = QWidget()
        self._action_bar = QHBoxLayout(self._action_host)
        self._action_bar.setContentsMargins(0, 0, 0, 0)
        self._action_bar.setSpacing(4)
        bottom.addWidget(self._action_host, 1)
        root.addLayout(bottom)
        self.refresh()

    # -- build ---------------------------------------------------------------
    def _active_id(self):
        a = self.manager.active
        return a.id if a is not None else None

    def _hub_live(self, pid) -> bool:
        """The connected hub listed this ☁ project (else it is an offline copy)."""
        on_hub = getattr(self.manager, "is_on_hub", None)
        return bool(on_hub(pid)) if on_hub is not None else True

    def refresh(self):
        active = self.manager.active
        aid = active.id if active is not None else None
        switched = aid != self._last_active      # project changed (or first build)
        if self._expanded is not None and not switched:
            self._expanded = self._snapshot()    # same project → keep the user's fold state
        self._tree.blockSignals(True)
        self._tree.clear()
        projs = self.manager.projects()
        self._label.setText(f"Workspace  ({len(projs)})")
        hub_on = self.actions.hub_enabled()       # a hub is connected
        self._hub_action.setEnabled(hub_on)
        if self._expanded is None or switched:   # first build / switch → active project + sections open
            self._expanded = {("project", aid)} | {("section", s) for s in self.SECTIONS}
        self._last_active = aid
        for p in projs:
            on = aid is not None and p.id == aid
            pit = QTreeWidgetItem(self._tree)
            badge = "☁ " if getattr(p, "is_hub", False) else ""
            offline = bool(badge) and not self._hub_live(p.id)
            # the campaign span (WHEN this project's data was taken, DESIGN §8.3)
            # sits on the row: a project opened years later says when it happened
            span = getattr(p, "span_text", "")
            pit.setText(0, ("●  " if on else "○  ") + badge + p.name
                        + (f"   ·   {span}" if span else "")
                        + ("   ·   offline" if offline else ""))
            pit.setData(0, Qt.UserRole, {"t": "project", "id": p.id})
            if on:
                f = pit.font(0); f.setBold(True); pit.setFont(0, f)
            tip = p.description or ""
            if span:
                tip = (tip + "  ·  " if tip else "") + f"campaign {span}"
            if offline:
                tip = (tip + "  ·  " if tip else "") + (
                    "on the hub, but not listed by the connected hub (yet) — this "
                    "local copy is kept and stays editable"
                    if hub_on else
                    "on the hub — not connected: this local copy stays editable; "
                    "changes go up when the hub is connected again")
            elif getattr(p, "is_hub", False):
                tip = (tip + "  ·  " if tip else "") + "on the hub"
            if tip:
                pit.setToolTip(0, tip)
            if on:                               # only the active project shows sections
                self._build_sections(pit, p)
                pit.setExpanded(("project", p.id) in self._expanded)
            else:
                pit.setChildIndicatorPolicy(QTreeWidgetItem.DontShowIndicator)
        reserved = getattr(self.manager, "reserved_projects", None)
        for p in (reserved() if reserved is not None else ()):
            self._reserved_row(p)
        self._tree.blockSignals(False)
        self._update_action_bar()                # selection was cleared → clear the bar

    def _reserved_row(self, p) -> None:
        """The Lab's row: its fixed name (never the record's), greyed, enabled but
        not selectable (no action bar), no children; ``{"t": "reserved"}`` has no
        click, double-click or menu action. The tooltip names the copy's folder."""
        pit = QTreeWidgetItem(self._tree)
        badge = "☁ " if getattr(p, "is_hub", False) else ""
        pit.setText(0, "○  " + badge + LAB_LABEL)
        pit.setData(0, Qt.ItemDataRole.UserRole, {"t": "reserved", "id": p.id})
        pit.setToolTip(0, lab_tip(getattr(p, "path", "") or ""))
        pit.setForeground(0, QColor("#7f8a99"))
        pit.setFlags(Qt.ItemFlag.ItemIsEnabled)
        pit.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicator)

    def _build_sections(self, pit, p):
        self._section(pit, "Layouts", self._layout_rows(p))
        self._section(pit, "Channels", self._channel_rows(p))
        self._section(pit, "Recordings", self._recording_rows(p))
        self._section(pit, "Docs", self._doc_rows(p))
        self._section(pit, "Bookmarks", self._bookmark_rows(p))
        rows = getattr(self.actions, "procedure_rows", None)
        self._section(pit, "Procedures", list(rows() or []) if rows is not None else [])
        self._section(pit, "Samples", self._sample_rows(p))

    def _section(self, pit, name, rows):
        sit = QTreeWidgetItem(pit)
        sit.setText(0, f"{name}  ({len(rows)})")
        sit.setData(0, Qt.UserRole, {"t": "section", "name": name})
        f = sit.font(0); f.setBold(True); sit.setFont(0, f)
        sit.setForeground(0, QColor("#9aa4b2"))
        for text, payload, tip in rows:
            cit = QTreeWidgetItem(sit)
            cit.setText(0, text)
            cit.setData(0, Qt.UserRole, payload)
            if tip:
                cit.setToolTip(0, tip)
        sit.setExpanded(("section", name) in (self._expanded or set()))

    # -- per-section rows: (text, payload, tooltip) — reuse the Project model --
    def _layout_rows(self, p):
        active = self.actions.active_layout()
        rows = []
        for name in p.layouts():
            path = p.layout_path(name)
            n = p.layout_panels(name)
            sub = f"{n} panel{'' if n == 1 else 's'}" if n else "layout"
            is_active = active is not None and os.path.abspath(path) == os.path.abspath(active)
            label = ("● " if is_active else "") + name + ("  ·  autosaving" if is_active else "")
            rows.append((label, {"t": "layout", "path": path, "active": is_active}, sub))
        return rows

    def _channel_rows(self, p):
        rows = []
        for s in p.sources():
            key = s.get("key") if isinstance(s, dict) else s
            # human, device-qualified label ("temp · Sim Thermometer") — a curated
            # entry stores only the key, so resolve it live/historic; key as tooltip.
            label = (isinstance(s, dict) and s.get("label")) or self.actions.label_for(key)
            rows.append((label, {"t": "channel", "key": key}, key))
        return rows

    def _recording_rows(self, p):
        return [(self._rec_title(r), {"t": "recording", "path": r["path"]}, self._rec_sub(r))
                for r in p.recordings()]

    @staticmethod
    def _rec_title(r):
        t0 = r.get("t0")
        return time.strftime("%b %d, %H:%M", time.localtime(t0)) if t0 else r["name"]

    @staticmethod
    def _rec_sub(r):
        bits = []
        t0, t1 = r.get("t0"), r.get("t1")
        if t0 and t1 and t1 >= t0:
            bits.append(_dur(t1 - t0))
        bits.append(f"{r['sources']} src")
        if r.get("tags"):
            bits.append(f"{r['tags']} tags")
        return "  ·  ".join(bits)

    def _doc_rows(self, p):
        return [(d["name"], {"t": "doc", "path": d["path"]}, d.get("ext") or "file")
                for d in p.docs()]

    def _bookmark_rows(self, p):
        rows = []
        for w in p.windows():
            name, t0, t1 = w.get("name", "window"), w.get("t0"), w.get("t1")
            sub = (f"{time.strftime('%b %d, %H:%M', time.localtime(t0))}  ·  {_dur(t1 - t0)}"
                   if t0 and t1 and t1 >= t0 else "")
            rows.append((name, {"t": "bookmark", "name": name, "t0": t0, "t1": t1}, sub))
        return rows

    def _sample_rows(self, _p):
        """The lab-wide sample catalog (not per project): by name, the one mounted
        now marked "(current)"; the tooltip has the description and the lineage."""
        acts = self._acts()
        store = acts.sample_store()
        if store is None:
            return []
        from .samples import lineage_text
        cur = acts.current_sample()
        rows = []
        for s in store.visible():
            on = cur is not None and s.id == cur
            text = ("● " if on else "") + (s.name or s.id[:8]) + ("  (current)" if on else "")
            tip = "  ·  ".join(b for b in (s.description, lineage_text(store, s.id)) if b)
            rows.append((text, {"t": "sample", "id": s.id, "current": on}, tip))
        return rows

    def _acts(self) -> ProjectActions:
        """``self.actions``, typed: the checker sees QWidget.actions() there."""
        return cast(ProjectActions, self.actions)

    # -- interaction: single click selects/switches, double click opens ------
    def _on_clicked(self, item, _col=0):
        pay = item.data(0, Qt.UserRole) or {}
        t = pay.get("t")
        # Only the expand ARROW toggles fold/unfold (the tree handles that natively).
        # A click on the row BODY just SELECTS, so the bottom action bar shows the
        # node's actions without collapsing the section/project under the cursor.
        if (t == "project" and pay["id"] != self._active_id()
                and not is_reserved_project_id(pay["id"])
                and self.actions.activate is not None):
            QTimer.singleShot(0, lambda pid=pay["id"]: self.actions.activate(pid))  # switch (rebuilds)
        # section / active-project / item rows: selection only → _update_action_bar;
        # double-click opens an item row (the primary action), never a select-click.

    def _on_double_clicked(self, item, _col=0):
        pay = item.data(0, Qt.UserRole) or {}
        if pay.get("t") in ("layout", "recording", "doc", "bookmark", "procedure"):
            QTimer.singleShot(0, lambda d=dict(pay): self._open_item(d))
        elif pay.get("t") == "sample":                  # open = edit the sample
            sid = pay.get("id")
            QTimer.singleShot(0, lambda: self._acts().edit_sample(sid))

    def _open_item(self, pay):
        t = pay.get("t")
        if t == "layout" and self.actions.open_layout:  # (the open one: with what colleagues
            self.actions.open_layout(pay["path"])       # have changed in it since)
        elif t == "recording" and self.actions.reveal_path:
            self.actions.reveal_path(pay["path"])
        elif t == "doc":
            cb = self.actions.open_doc or self.actions.reveal_path
            if cb:
                cb(pay["path"])
        elif t == "bookmark" and self.actions.jump_window and pay.get("t0") and pay.get("t1"):
            self.actions.jump_window(pay["t0"], pay["t1"])
        elif t == "procedure":
            edit = getattr(self.actions, "edit", None)
            if edit is not None:
                edit("open_procedure", dict(pay))

    def _actions_for(self, pay) -> list:
        """[(label, callback|None)] — the action/edit set for a node, used by BOTH the
        right-click menu and the context-sensitive bottom bar. None = disabled. The new
        edit verbs (rename/delete/duplicate/…) route through the single `on_edit`."""
        t = pay.get("t")
        e = self.actions.edit or (lambda _v, _p: None)
        out = []
        if t == "project":
            p = self.manager.get(pay.get("id"))
            if p is None:
                return out
            out.append(("✎ Rename", lambda d=dict(pay): e("rename_project", d)))
            out.append(("🗓 Campaign…", lambda d=dict(pay): e("edit_span", d)))
            t0, t1 = getattr(p, "span", (None, None))
            jump = getattr(self.actions, "jump_window", None)
            if t0 and t1 and jump is not None:                  # finished → land on it
                out.append(("⌖ Jump to campaign", lambda a=t0, b=t1, j=jump: j(a, b)))
            if not getattr(p, "is_hub", False):
                if self.actions.share is not None:
                    out.append(("☁ Share", (lambda pid=p.id: self.actions.share(pid))
                                if self.actions.hub_enabled() else None))
                if self.actions.reveal is not None:
                    out.append(("📂 Reveal", lambda: self.actions.reveal()))
            elif self.actions.clone is not None and getattr(p, "git_remote", ""):
                # the clone's credential comes from the hub: not for an offline copy
                out.append(("⬇ Clone…", (lambda pid=p.id: self.actions.clone(pid))
                            if self._hub_live(p.id) else None))
            # a ☁ project the connected hub lists is the hub's to keep or delete;
            # an offline copy (another hub's, or deleted there) can be hidden here
            listed = getattr(p, "is_hub", False) and self._hub_live(p.id)
            out.append(("⌫ Remove", (lambda d=dict(pay): e("remove_project", d))
                        if not listed else None))
        elif t == "section":
            adders = {"Layouts": (self.actions.add_layout, "＋ Add layout"),
                      "Channels": (self.actions.curate, "✔ Curate…"),
                      "Docs": (self.actions.add_doc, "＋ Add doc…"),
                      "Bookmarks": (self.actions.add_bookmark, "＋ Add bookmark"),
                      "Procedures": (getattr(self.actions, "add_procedure", None),
                                     "＋ Add procedure…"),
                      "Samples": (self._acts().add_sample, "＋ Add sample…")}
            cb, label = adders.get(pay.get("name"), (None, ""))
            if cb is not None:
                out.append((label, lambda cb=cb: cb()))
        elif t == "layout":
            if self.actions.open_layout:
                out.append(("↗ Open again" if pay.get("active") else "↗ Open",
                            lambda path=pay["path"]: self.actions.open_layout(path)))
            out.append(("✎ Rename", lambda d=dict(pay): e("rename_layout", d)))
            out.append(("⧉ Duplicate", lambda d=dict(pay): e("duplicate_layout", d)))
            out.append(("✕ Delete", lambda d=dict(pay): e("delete_layout", d)))
        elif t == "channel":
            out.append(("✕ Uncurate", lambda d=dict(pay): e("uncurate", d)))
        elif t == "recording":
            if self.actions.reveal_path:
                out.append(("📂 Reveal", lambda path=pay["path"]: self.actions.reveal_path(path)))
            out.append(("✕ Delete", lambda d=dict(pay): e("delete_recording", d)))
        elif t == "doc":
            cb = self.actions.open_doc or self.actions.reveal_path
            if cb:
                out.append(("↗ Open", lambda path=pay["path"], cb=cb: cb(path)))
            out.append(("✎ Rename", lambda d=dict(pay): e("rename_doc", d)))
            out.append(("✕ Delete", lambda d=dict(pay): e("delete_doc", d)))
        elif t == "bookmark":
            if self.actions.jump_window and pay.get("t0") and pay.get("t1"):
                out.append(("⌖ Jump",
                            lambda t0=pay["t0"], t1=pay["t1"]: self.actions.jump_window(t0, t1)))
            out.append(("✎ Rename", lambda d=dict(pay): e("rename_bookmark", d)))
            if self.actions.remove_bookmark:
                out.append(("✕ Delete", lambda name=pay.get("name"): self.actions.remove_bookmark(name)))
        elif t == "procedure":
            out.append(("▶ Run at head", lambda d=dict(pay): e("run_procedure", d)))
            out.append(("⏻ On / off", lambda d=dict(pay): e("toggle_procedure", d)))
            out.append(("↗ Open file", lambda d=dict(pay): e("open_procedure", d)))
            out.append(("✕ Remove", lambda d=dict(pay): e("remove_procedure", d)))
        elif t == "sample":
            sid, acts = pay.get("id"), self._acts()
            if pay.get("current"):
                out.append(("○ Unmount", lambda: acts.clear_current_sample()))
            else:
                out.append(("◉ Make current", lambda: acts.set_current_sample(sid)))
            out.append(("✎ Edit…", lambda: acts.edit_sample(sid)))
            out.append(("✕ Delete", lambda: acts.remove_sample(sid)))
        return out

    def _context_menu(self, pos):
        item = self._tree.itemAt(pos)
        if item is None:
            return
        actions = self._actions_for(item.data(0, Qt.UserRole) or {})
        if not actions:
            return
        menu = QMenu(self)
        for label, cb in actions:
            a = menu.addAction(label)
            if cb is None:
                a.setEnabled(False)
            else:
                a.triggered.connect(lambda _=False, cb=cb: cb())
        self._add_arrangement_menu(menu, item.data(0, Qt.UserRole) or {})
        menu.exec(self._tree.mapToGlobal(pos))

    def _add_arrangement_menu(self, menu: QMenu, pay: dict) -> "QMenu | None":
        """The open layout's context menu ends with an Arrangement submenu: View ▸
        Arrangement's entries (Share, Save as new layout, Reset, Undo reset / Back
        to my arrangement), each with its tooltip (DESIGN §8.5.6). Returns it."""
        fill = getattr(self.actions, "arrangement_menu", None)
        if pay.get("t") != "layout" or not pay.get("active") or fill is None:
            return None
        menu.addSeparator()
        sub = menu.addMenu("Arrangement")
        sub.setToolTipsVisible(True)
        fill(sub)
        return sub

    def _update_action_bar(self) -> None:
        """Rebuild the bottom bar to the SELECTED node's actions (or empty)."""
        clear_layout(self._action_bar)
        items = self._tree.selectedItems()
        if not items:
            return
        for label, cb in self._actions_for(items[0].data(0, Qt.UserRole) or {}):
            b = QToolButton()
            b.setText(label)
            b.setToolButtonStyle(Qt.ToolButtonTextOnly)
            if cb is None:
                b.setEnabled(False)
            else:
                b.clicked.connect(lambda _=False, cb=cb: cb())
            self._action_bar.addWidget(b)
        self._action_bar.addStretch(1)

    # -- expand-state preservation across the imperative refresh -------------
    def _snapshot(self) -> set:
        keys = set()
        root = self._tree.invisibleRootItem()
        for i in range(root.childCount()):
            pit = root.child(i)
            pp = pit.data(0, Qt.UserRole) or {}
            if pit.isExpanded() and pp.get("t") == "project":
                keys.add(("project", pp["id"]))
            for j in range(pit.childCount()):
                sit = pit.child(j)
                sp = sit.data(0, Qt.UserRole) or {}
                if sit.isExpanded() and sp.get("t") == "section":
                    keys.add(("section", sp["name"]))
        return keys

    # -- stable query surface (for tests; no QTreeWidgetItem traversal needed)
    def project_ids(self) -> list:
        root = self._tree.invisibleRootItem()
        return [(root.child(i).data(0, Qt.UserRole) or {}).get("id")
                for i in range(root.childCount())]

    @property
    def active_project_name(self):
        a = self.manager.active
        return a.name if a is not None else None

    def _active_section(self, name):
        root = self._tree.invisibleRootItem()
        aid = self._active_id()
        for i in range(root.childCount()):
            pit = root.child(i)
            if (pit.data(0, Qt.UserRole) or {}).get("id") != aid:
                continue
            for j in range(pit.childCount()):
                sit = pit.child(j)
                if (sit.data(0, Qt.UserRole) or {}).get("name") == name:
                    return sit
        return None

    def section_items(self, name) -> list:
        sit = self._active_section(name)
        return ([sit.child(k).data(0, Qt.UserRole) for k in range(sit.childCount())]
                if sit is not None else [])

    def is_section_expanded(self, name) -> bool:
        sit = self._active_section(name)
        return bool(sit is not None and sit.isExpanded())


def _dur(seconds) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {(s % 3600) // 60:02d}m"
