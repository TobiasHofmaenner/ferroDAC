"""The Procedures dock (DESIGN §18.4 "The UI"): one card per instance of the active
project, plus ＋ Add procedure… and **Build report**.

A view over the ProcedureHost: every button calls a host method, every label reads
the host's copy of the runner's state. Cards are rebuilt per instance when its state
changes (coalesced per event-loop turn) and all together when the instance set does.
"""

from __future__ import annotations

import ast
import math
import os
import time

from qtpy.QtCore import QDateTime, Qt, QTimer
from qtpy.QtWidgets import (QComboBox, QDateTimeEdit, QDialog, QDialogButtonBox,
                            QFileDialog, QFormLayout, QFrame, QHBoxLayout, QLabel,
                            QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QPushButton,
                            QScrollArea, QToolButton, QTreeWidget, QTreeWidgetItem,
                            QVBoxLayout, QWidget)

from ..procedures import ProcedureError, Status
from ._common import clear_layout
from .procedures_host import ImportConflict, status_color, status_text

_SMALL = "color:#7f8a99; font-size:10px;"
_CARD_QSS = ("#ProcCard { background:#171c26; border:1px solid #232a38;"
             " border-radius:8px; }"
             " #ProcCard QToolButton { padding:1px 6px; font-size:11px; }")
_SOURCES = (("project", "In this project"), ("library", "Your library"),
            ("builtin", "Built in"))


def _clock(t) -> str:
    if not t:
        return ""
    lt = time.localtime(float(t))
    if lt[:3] == time.localtime()[:3]:
        return time.strftime("%H:%M:%S", lt)
    return time.strftime("%Y-%m-%d %H:%M", lt)


def _same_file(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _dt_edit(t: float) -> QDateTimeEdit:
    e = QDateTimeEdit(QDateTime.fromMSecsSinceEpoch(int(float(t) * 1000)))
    e.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
    e.setCalendarPopup(True)
    return e


def _epoch(e: QDateTimeEdit) -> float:
    return e.dateTime().toMSecsSinceEpoch() / 1000.0


# --------------------------------------------------------------------------- #
#  Dialogs
# --------------------------------------------------------------------------- #
class RunAtDialog(QDialog):
    """▶ Run at…: the data time the trigger tag is placed at (default: the head)."""

    def __init__(self, name: str, t: float, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Run {name} at…")
        form = QFormLayout(self)
        self.when = _dt_edit(t)
        form.addRow("Trigger at", self.when)
        note = QLabel("A trigger tag aimed at this instance is placed at that time; "
                      "the run reads the data from there.")
        note.setWordWrap(True)
        note.setStyleSheet(_SMALL)
        form.addRow(note)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def value(self) -> float:
        return _epoch(self.when)


class RunWindowDialog(QDialog):
    """Run over window… / Build report: a window, defaulting to the timeline's; the
    campaign span is one click away."""

    def __init__(self, title: str, window: tuple, campaign=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        form = QFormLayout(self)
        self.t0 = _dt_edit(window[0])
        self.t1 = _dt_edit(window[1])
        form.addRow("From", self.t0)
        form.addRow("Until", self.t1)
        if campaign is not None:
            b = QPushButton("Use the campaign span")
            b.clicked.connect(lambda: self._set(campaign))
            form.addRow(b)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def _set(self, span) -> None:
        self.t0.setDateTime(QDateTime.fromMSecsSinceEpoch(int(span[0] * 1000)))
        self.t1.setDateTime(QDateTime.fromMSecsSinceEpoch(int(span[1] * 1000)))

    def value(self) -> tuple:
        return (_epoch(self.t0), _epoch(self.t1))


_ARITH_OPS = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b,
              ast.Mult: lambda a, b: a * b, ast.Div: lambda a, b: a / b,
              ast.FloorDiv: lambda a, b: a // b, ast.Mod: lambda a, b: a % b,
              ast.Pow: lambda a, b: a ** b}


def _arith(text: str) -> "int | float":
    """A number, or simple arithmetic on numbers (``3 * 3600``, ``1e-3``, ``-2``) —
    no names, no calls. Raises ValueError otherwise."""
    def ev(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) \
                and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            v = ev(node.operand)
            return -v if isinstance(node.op, ast.USub) else v
        if isinstance(node, ast.BinOp) and type(node.op) in _ARITH_OPS:
            a, b = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow) and abs(b) > 64:
                raise ValueError("exponent too large")
            return _ARITH_OPS[type(node.op)](a, b)
        raise ValueError("not a number")
    try:
        return ev(ast.parse(text.strip(), mode="eval").body)
    except (SyntaxError, ZeroDivisionError, OverflowError, TypeError) as exc:
        raise ValueError(str(exc) or "not a number") from exc


_TRUE = ("true", "yes", "on", "1")
_FALSE = ("false", "no", "off", "0")


def _parse_param(text: str, default):
    """A param edit's text → a value of the DECLARED type (the default's): a bool
    from true/false/yes/no/on/off/1/0, an int or float from a number or simple
    arithmetic (``3 * 3600``), a str as typed; other defaults (lists, dicts, None)
    take a Python literal. Raises ValueError with a message for the dialog."""
    raw = text.strip()
    if isinstance(default, bool):
        low = raw.casefold()
        if low in _TRUE:
            return True
        if low in _FALSE:
            return False
        raise ValueError("expects yes or no (true / false)")
    if isinstance(default, int):
        try:
            v = _arith(raw)
        except ValueError:
            raise ValueError("expects a whole number") from None
        if isinstance(v, float):
            if not (math.isfinite(v) and v.is_integer()):
                raise ValueError("expects a whole number")
            v = int(v)
        return v
    if isinstance(default, float):
        try:
            v = float(_arith(raw))
        except (ValueError, OverflowError):
            raise ValueError("expects a number (simple arithmetic such as 3 * 3600 "
                             "is fine; the unit is given beside the field)") from None
        if not math.isfinite(v):
            raise ValueError("expects a finite number")
        return v
    if isinstance(default, str):
        try:
            v = ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            return raw
        return v if isinstance(v, str) else raw
    try:
        v = ast.literal_eval(raw)
    except (ValueError, SyntaxError):
        if default is None:
            return raw
        raise ValueError(f"expects a {type(default).__name__} literal") from None
    if default is not None and not isinstance(v, type(default)):
        raise ValueError(f"expects a {type(default).__name__}")
    return v


class SettingsDialog(QDialog):
    """⚙: name, params (with their labels and units), heading, doc, watch window."""

    WATCH = (("campaign", "Campaign span"), ("live", "Live (from switching it on)"),
             ("from", "From … until live"), ("fixed", "Fixed window"))

    def __init__(self, entry: dict, meta, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"{entry['name']} — settings")
        self.setMinimumWidth(420)
        self._meta = meta
        form = QFormLayout(self)
        self.name = QLineEdit(entry["name"])
        form.addRow("Name", self.name)
        self.params: dict = {}
        overrides = entry.get("params") or {}
        for pname, p in (meta.params if meta is not None else {}).items():
            default = p.get("value")
            cur = overrides.get(pname, default)
            edit = QLineEdit(repr(cur) if not isinstance(cur, str) else cur)
            edit.setToolTip(f"default: {default!r}")
            edit.textChanged.connect(self._validate)
            row = QHBoxLayout()
            row.addWidget(edit, 1)
            if p.get("unit"):
                row.addWidget(QLabel(str(p["unit"])))
            form.addRow(str(p.get("label") or pname), row)
            self.params[pname] = (edit, default)
        self.heading = QLineEdit(entry.get("heading") or "")
        self.heading.setPlaceholderText(getattr(meta, "heading", "") or entry["name"])
        form.addRow("Report heading", self.heading)
        self.doc = QLineEdit(entry.get("doc") or "")
        self.doc.setPlaceholderText(getattr(meta, "doc", "") or "README.md")
        form.addRow("Report doc", self.doc)
        self.watch = QComboBox()
        for key, label in self.WATCH:
            self.watch.addItem(label, key)
        w = entry.get("watch", "campaign")
        now = time.time()
        t0 = w.get("t0", now) if isinstance(w, dict) else now - 3600
        t1 = w.get("t1") if isinstance(w, dict) else None
        self.w_t0 = _dt_edit(t0)
        self.w_t1 = _dt_edit(t1 if t1 is not None else now)
        mode = w if isinstance(w, str) else ("fixed" if t1 is not None else "from")
        self.watch.setCurrentIndex([k for k, _ in self.WATCH].index(mode)
                                   if mode in ("campaign", "live", "from", "fixed") else 0)
        self.watch.currentIndexChanged.connect(self._sync_watch)
        form.addRow("Watch window", self.watch)
        form.addRow("  from", self.w_t0)
        form.addRow("  until", self.w_t1)
        note = QLabel("Automatic triggers fire only inside the watch window (by data "
                      "time). Tags you set yourself, and tags aimed at this instance, "
                      "always run.")
        note.setWordWrap(True)
        note.setStyleSheet(_SMALL)
        form.addRow(note)
        self._sync_watch()
        self.error = QLabel("")
        self.error.setStyleSheet("color:#ff6b6b; font-size:11px;")
        self.error.setWordWrap(True)
        form.addRow(self.error)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                              | QDialogButtonBox.StandardButton.Cancel)
        self.ok = bb.button(QDialogButtonBox.StandardButton.Ok)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)
        self._validate()

    def _validate(self, *_) -> bool:
        """Every param parses as its declared type; otherwise say which and why, and
        keep OK disabled."""
        errors = []
        for pname, (edit, default) in self.params.items():
            try:
                _parse_param(edit.text(), default)
                edit.setStyleSheet("")
            except ValueError as exc:
                edit.setStyleSheet("border:1px solid #ff6b6b;")
                label = (self._meta.params.get(pname) or {}).get("label") \
                    if self._meta is not None else None
                errors.append(f"{label or pname}: {exc}")
        self.error.setText("\n".join(errors))
        self.error.setVisible(bool(errors))
        self.ok.setEnabled(not errors)
        return not errors

    def accept(self) -> None:
        if self._validate():
            super().accept()

    def _sync_watch(self, *_):
        mode = self.watch.currentData()
        self.w_t0.setEnabled(mode in ("from", "fixed"))
        self.w_t1.setEnabled(mode == "fixed")

    def values(self) -> dict:
        params = {}
        for pname, (edit, default) in self.params.items():
            v = _parse_param(edit.text(), default)
            if v != default:
                params[pname] = v
        mode = self.watch.currentData()
        if mode == "from":
            watch = {"t0": _epoch(self.w_t0), "t1": None}
        elif mode == "fixed":
            watch = {"t0": _epoch(self.w_t0), "t1": _epoch(self.w_t1)}
        else:
            watch = mode
        return {"name": self.name.text(), "params": params,
                "heading": self.heading.text(), "doc": self.doc.text(), "watch": watch}


class AddProcedureDialog(QDialog):
    """＋ Add procedure…: the templates grouped by where they live (project, your
    library, built in) with their docstrings; Import file…; Open folder."""

    def __init__(self, host, parent=None, on_open_folder=None):
        super().__init__(parent)
        self.host = host
        self.setWindowTitle("Add a procedure")
        self.resize(620, 420)
        self.chosen = None
        root = QVBoxLayout(self)
        body = QHBoxLayout()
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.currentItemChanged.connect(self._show)
        self.tree.itemDoubleClicked.connect(lambda *_: self._accept())
        body.addWidget(self.tree, 2)
        self.doc = QPlainTextEdit()
        self.doc.setReadOnly(True)
        body.addWidget(self.doc, 3)
        root.addLayout(body, 1)
        row = QHBoxLayout()
        imp = QPushButton("Import file…")
        imp.clicked.connect(self._import)
        row.addWidget(imp)
        if on_open_folder is not None:
            fold = QPushButton("Open folder")
            fold.setToolTip("The project's procedures/ folder")
            fold.clicked.connect(lambda: on_open_folder())
            row.addWidget(fold)
        row.addStretch(1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.add_btn = bb.addButton("Add", QDialogButtonBox.ButtonRole.AcceptRole)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        row.addWidget(bb)
        root.addLayout(row)
        self._fill()

    def _fill(self, select_path: "str | None" = None) -> None:
        self.tree.clear()
        infos = self.host.templates()
        first = None
        for source, title in _SOURCES:
            group = [i for i in infos if i.source == source]
            if not group:
                continue
            top = QTreeWidgetItem(self.tree, [title])
            top.setFlags(top.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            top.setExpanded(True)
            for info in group:
                it = QTreeWidgetItem(top, [f"{info.title}   ({info.id})"])
                it.setData(0, Qt.ItemDataRole.UserRole, info)
                if info.error:
                    it.setForeground(0, Qt.GlobalColor.red)
                    it.setToolTip(0, info.error)
                if first is None or (select_path is not None and _same_file(
                        info.path, select_path)):
                    first = it
        if first is not None:
            self.tree.setCurrentItem(first)
        self.add_btn.setEnabled(first is not None)

    def _show(self, cur, _prev=None) -> None:
        info = cur.data(0, Qt.ItemDataRole.UserRole) if cur is not None else None
        if info is None:
            self.doc.setPlainText("")
            return
        text = (info.doc or "(no docstring)").strip()
        if info.error:
            text = f"⚠ {info.error}\n\n{text}"
        self.doc.setPlainText(f"{text}\n\n{info.path}")

    def _import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import a procedure", "",
                                              "Python (*.py)")
        if not path:
            return
        try:
            try:
                info = self.host.import_file(path)
            except ImportConflict as exc:
                ans = QMessageBox.question(
                    self, "Import a procedure", str(exc),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)
                if ans != QMessageBox.StandardButton.Yes:
                    return
                info = self.host.import_file(path, replace=True)
        except (ProcedureError, OSError) as exc:
            QMessageBox.warning(self, "Import a procedure", str(exc))
            return
        self._fill(select_path=info.path)

    def _accept(self) -> None:
        cur = self.tree.currentItem()
        info = cur.data(0, Qt.ItemDataRole.UserRole) if cur is not None else None
        if info is None:
            return
        self.chosen = info
        self.accept()


class OutcomesDialog(QDialog):
    """What Build report (or Run over window…) did, one line per run."""

    def __init__(self, title: str, outcomes: list, parent=None, *,
                 empty: "str | None" = None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(640, 360)
        lay = QVBoxLayout(self)
        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setPlainText(outcomes_text(outcomes, empty))
        lay.addWidget(self.text)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        bb.accepted.connect(self.accept)
        lay.addWidget(bb)


_BLOCK_TEXT = {"kept_edited": "block edited by hand — kept",
               "not_placed": "report not placed"}


def outcomes_text(outcomes: list, empty: "str | None" = None) -> str:
    """One line per RunOutcome — whatever its status (done, failed, skipped,
    cancelled, busy, timeout …) and result, the block action, the data problems and
    the last line of an error."""
    if not outcomes:
        return empty or "Nothing ran: no enabled procedure found a trigger in the window."
    lines = []
    for oc in outcomes:
        when = _clock(getattr(oc, "event_t", 0.0))
        block = getattr(oc, "block", None) or "no block"
        block = _BLOCK_TEXT.get(block, block)
        res = getattr(oc, "result", None) or ""
        line = f"{oc.name}  ·  {oc.event_id or '-'} {when}  ·  {oc.status}"
        if res:
            line += f" ({res})"
        line += f"  ·  {block}"
        problems = list(getattr(oc, "problems", None) or [])
        if problems:
            line += f"  ·  {_problems_label(problems)}: {'; '.join(problems)[:200]}"
        err = getattr(oc, "error", "") or ""
        if err.strip():
            line += f"\n    {err.strip().splitlines()[-1][:300]}"
        lines.append(line)
    return "\n".join(lines)


def _not_placed(problems) -> bool:
    return any("report not placed" in str(p) or "not_placed" in str(p)
               for p in problems or ())


def _problems_label(problems) -> str:
    """The card's / dialog's word for a run's problems: "report not placed" when the
    doc write did not land, "incomplete data" for read gaps, both when both."""
    np_ = _not_placed(problems)
    data = any(not ("report not placed" in str(p) or "not_placed" in str(p))
               for p in problems)
    return " · ".join(x for x, on in (("report not placed", np_),
                                       ("incomplete data", data)) if on)


# --------------------------------------------------------------------------- #
#  Cards + the panel
# --------------------------------------------------------------------------- #
class ProcedureCard(QFrame):
    """One instance. Attributes the tests read: ``switch``, ``badge``, ``light``,
    ``status``."""

    def __init__(self, panel: "ProceduresPanel", pid: str, parent=None):
        super().__init__(parent)
        self.pid = pid
        host = panel.host
        e = host.entry(pid) or {}
        st = host.state(pid)
        self.setObjectName("ProcCard")
        self.setStyleSheet(_CARD_QSS)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(6)
        status = st.status if st is not None else Status.DISABLED
        self.light = QLabel()
        self.light.setFixedSize(10, 10)
        self.light.setStyleSheet(f"background:{status_color(status)}; border-radius:5px;")
        self.light.setToolTip(status_text(status))
        name = QLabel(e.get("name", pid))
        name.setStyleSheet("font-weight:700;")
        top.addWidget(self.light)
        top.addWidget(name)
        top.addStretch(1)
        self.switch = QToolButton()
        self.switch.setCheckable(True)
        self.switch.setChecked(bool(st is not None and st.enabled))
        self.switch.setText("● on" if self.switch.isChecked() else "○ off")
        self.switch.setToolTip("Runs on this machine: automatic triggers fire here "
                               "(stored per machine, not in git)")
        self.switch.toggled.connect(lambda on: panel.toggle(pid, on))
        top.addWidget(self.switch)
        gear = QToolButton()
        gear.setText("⚙")
        gear.setToolTip("Name, params, report heading and doc, watch window")
        gear.clicked.connect(lambda: panel.settings(pid))
        top.addWidget(gear)
        rm = QToolButton()
        rm.setText("✕")
        rm.setToolTip("Remove this procedure from the project")
        rm.clicked.connect(lambda: panel.remove(pid))
        top.addWidget(rm)
        lay.addLayout(top)

        info = QHBoxLayout()
        info.setSpacing(6)
        path = host.path(pid) if e else ""
        src = QLabel(f"{e.get('template') or '?'} · {os.path.basename(path)}")
        src.setStyleSheet(_SMALL)
        src.setToolTip(path)
        info.addWidget(src)
        text, amber, tip = host.badge(pid)
        self.badge = QLabel(text)
        self.badge.setToolTip(tip)
        self.badge.setStyleSheet(
            "QLabel { border-radius:6px; padding:0 6px; font-size:10px; "
            + ("background:#5c3d10; color:#ffd8a8; }" if amber
               else "background:#1f3b2a; color:#b2f2bb; }"))
        info.addWidget(self.badge)
        info.addStretch(1)
        if host.library_differs(pid):
            upd = QToolButton()
            upd.setText("⬆ Update from library")
            upd.setToolTip("The library copy of this procedure differs from the "
                           "project's copy")
            upd.clicked.connect(lambda: panel.update_from_library(pid))
            info.addWidget(upd)
        lay.addLayout(info)

        line = host.status_line(pid)
        last = getattr(st, "last_result", None) or {}
        if last and st is not None:
            if st.status in (Status.OK, Status.WARNING, Status.ERROR, Status.INTERRUPTED):
                line = (f"{status_text(st.status)} {_clock(last.get('t'))}"
                        + (f" — {st.status_text}" if st.status_text else ""))
            elif st.status not in (Status.RUNNING, Status.QUEUED):
                res = last.get("result") or last.get("status") or ""
                line += f"  ·  last {res} {_clock(last.get('t'))}"
            if last.get("problems"):
                line += f"  ·  {_problems_label(last['problems'])}"
        if st is not None and st.queued:
            line += f"  ·  {st.queued} queued"
        self.status = QLabel(line)
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color:#9aa4b2; font-size:11px;")
        if last.get("problems"):
            self.status.setToolTip("\n".join(last["problems"]))
        lay.addWidget(self.status)

        if st is not None and st.skipped:
            row = QHBoxLayout()
            b = QToolButton()
            b.setText(f"{st.skipped} skipped while inactive ▾")
            b.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
            menu = QMenu(b)
            for ev in st.skipped_events[-30:]:
                eid = ev.get("id", "")
                act = menu.addAction(f"Run {eid}  ({_clock(ev.get('t'))})")
                act.triggered.connect(lambda _=False, eid=eid: panel.run_again(pid, eid))
            b.setMenu(menu)
            row.addWidget(b)
            row.addStretch(1)
            lay.addLayout(row)
        if st is not None and st.orphaned:
            o = QLabel(f"{len(st.orphaned)} result(s) orphaned: their trigger tag "
                       "was deleted")
            o.setStyleSheet("color:#ffa94d; font-size:11px;")
            o.setToolTip("\n".join(st.orphaned))
            lay.addWidget(o)
        for bid in (st.edited_blocks if st is not None else []):
            row = QHBoxLayout()
            lab = QLabel("✎ report block edited by hand — kept")
            lab.setStyleSheet("color:#ffa94d; font-size:11px;")
            lab.setToolTip(bid)
            row.addWidget(lab)
            row.addStretch(1)
            for text_, flag in (("Replace", True), ("Keep", False)):
                rb = QToolButton()
                rb.setText(text_)
                rb.clicked.connect(lambda _=False, bid=bid, f=flag:
                                   panel.resolve_edited(pid, bid, f))
                row.addWidget(rb)
            lay.addLayout(row)
        if st is not None and st.multiple_headings:
            m = QLabel("the report heading matches more than once — the first is used")
            m.setStyleSheet(_SMALL)
            lay.addWidget(m)
        if st is not None and st.error:
            row = QHBoxLayout()
            err = QLabel("⚠ " + st.error.strip().splitlines()[-1][:160])
            err.setStyleSheet("color:#ff6b6b; font-size:11px;")
            err.setWordWrap(True)
            row.addWidget(err, 1)
            det = QToolButton()
            det.setText("Details…")
            det.clicked.connect(lambda: panel.show_error(pid))
            row.addWidget(det)
            lay.addLayout(row)

        acts = QHBoxLayout()
        acts.setSpacing(4)
        has_manual = bool(host.manual_kinds(pid))
        unrouted = host.unrouted_reason(pid)     # the host's one routing check
        self.buttons: dict = {}
        for text_, cb, enabled, tip in (
                ("▶ Run at…", lambda: panel.run_at(pid), has_manual and not unrouted,
                 unrouted or "Place this procedure's trigger at a time you pick"),
                ("Run over window…", lambda: panel.run_window(pid), not unrouted,
                 unrouted or "Replay a window through the triggers, then on_span"),
                ("↻ Again", lambda: panel.run_again(pid), bool(last.get("event_id")),
                 "Run again: the last event once more (the result replaces its block "
                 "and tags)")):
            b = QToolButton()
            b.setText(text_)
            b.setToolTip(tip)
            b.setEnabled(enabled)
            b.clicked.connect(lambda _=False, cb=cb: cb())
            acts.addWidget(b)
            self.buttons[text_] = b
        if st is not None and st.status == Status.UNTRUSTED:
            b = QToolButton()
            b.setText("Trust…")
            b.setToolTip("The file is new on this machine or changed since you "
                         "trusted it: review it, then trust it to run it again")
            b.clicked.connect(lambda: panel.trust(pid))
            acts.addWidget(b)
            self.buttons["Trust…"] = b
        acts.addStretch(1)
        lay.addLayout(acts)


class ProceduresPanel(QWidget):
    """The dock's widget. ``head()`` / ``window()`` give the timeline's head and
    window (the run dialogs' defaults); ``reveal(path)`` opens a folder."""

    _REPORT_TIP = ("Replay the campaign span through every enabled procedure and list "
                   "what each wrote")

    def __init__(self, host, head=None, window=None, reveal=None, parent=None):
        super().__init__(parent)
        self.host = host
        self._head = head or time.time
        self._window = window or (lambda: (time.time() - 3600, time.time()))
        self._reveal = reveal
        self._cards: dict = {}
        self._dirty: set = set()
        self._all_dirty = True
        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)
        head_row = QHBoxLayout()
        self._label = QLabel("Procedures")
        self._label.setStyleSheet("font-size:12px; font-weight:700; color:#c7d0db;")
        head_row.addWidget(self._label)
        head_row.addStretch(1)
        self.add_btn = QToolButton()
        self.add_btn.setText("＋ Add procedure…")
        self.add_btn.clicked.connect(self.add)
        head_row.addWidget(self.add_btn)
        self.report_btn = QToolButton()
        self.report_btn.setText("Build report")
        self.report_btn.setToolTip(self._REPORT_TIP)
        self._report_running = False
        self._report_task = None                 # its Task while one runs
        self._report_gen = 0
        self.report_btn.clicked.connect(self.build_report)
        head_row.addWidget(self.report_btn)
        root.addLayout(head_row)
        self._paused = QLabel("⚠ durable store disabled — procedures paused")
        self._paused.setStyleSheet("color:#ff6b6b;")
        self._paused.setVisible(host.paused)
        root.addWidget(self._paused)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        self._layout = QVBoxLayout(body)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._layout.addStretch(1)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self._sync)
        host.instances_changed.connect(self._invalidate_all)
        host.state_changed.connect(self._invalidate)
        self._sync()

    # -- rebuild ---------------------------------------------------------------
    def _invalidate_all(self) -> None:
        self._all_dirty = True
        self._timer.start()

    def _invalidate(self, pid: str) -> None:
        self._dirty.add(pid)
        self._timer.start()

    def _sync(self) -> None:
        entries = self.host.entries()
        if self._all_dirty or set(self._cards) != {e["id"] for e in entries}:
            self._all_dirty = False
            self._dirty.clear()
            clear_layout(self._layout)
            self._cards = {}
            if not entries:
                ph = QLabel("No procedures in this project.\n＋ Add procedure… copies "
                            "one in (the pump-down example is built in).")
                ph.setStyleSheet("color:#7f8a99;")
                ph.setWordWrap(True)
                self._layout.addWidget(ph)
            for e in entries:
                card = ProcedureCard(self, e["id"])
                self._cards[e["id"]] = card
                self._layout.addWidget(card)
            self._layout.addStretch(1)
        else:
            for pid in list(self._dirty):
                old = self._cards.get(pid)
                if old is None:
                    continue
                card = ProcedureCard(self, pid)
                self._layout.replaceWidget(old, card)
                old.hide()
                old.setParent(None)
                old.deleteLater()
                self._cards[pid] = card
            self._dirty.clear()
        self._label.setText(f"Procedures  ({len(entries)})")
        self._paused.setVisible(self.host.paused)

    def card(self, pid: str) -> "ProcedureCard | None":
        """The card of ``pid`` as it is now (rebuilt if a change is pending)."""
        if self._timer.isActive():
            self._timer.stop()
            self._sync()
        return self._cards.get(pid)

    # -- actions ----------------------------------------------------------------
    def _report(self, title: str, exc: Exception) -> None:
        QMessageBox.warning(self, title, str(exc))

    def toggle(self, pid: str, on: bool) -> None:
        try:
            ok = self.host.set_enabled(pid, on)
        except ProcedureError as exc:
            self._report("Procedure", exc)
            ok = False
        if not ok:
            self._invalidate(pid)                # put the switch back

    def add(self) -> None:
        if self.host.project is None:
            return
        dlg = AddProcedureDialog(self.host, self, on_open_folder=self.open_folder)
        if not dlg.exec() or dlg.chosen is None:
            return
        try:
            self.host.add(dlg.chosen)
        except (ProcedureError, OSError) as exc:
            self._report("Add a procedure", exc)

    def open_folder(self) -> None:
        p = self.host.project
        if p is None or self._reveal is None:
            return
        folder = os.path.join(p.path, "procedures")
        os.makedirs(folder, exist_ok=True)
        self._reveal(folder)

    def run_at(self, pid: str) -> None:
        e = self.host.entry(pid)
        if e is None:
            return
        dlg = RunAtDialog(e["name"], float(self._head()), self)
        if not dlg.exec():
            return
        try:
            self.host.run_at(pid, dlg.value())
        except ProcedureError as exc:
            self._report("Run at…", exc)

    def run_window(self, pid: str) -> None:
        """Run over window…: queue the run, then list its outcomes (one line per
        trigger found in the window, plus on_span) when it finished."""
        e = self.host.entry(pid)
        if e is None:
            return
        name = e["name"]
        dlg = RunWindowDialog(f"Run {name} over a window", self._window(),
                              self.host.campaign_span(), self)
        if not dlg.exec():
            return
        t0, t1 = dlg.value()

        def done(outcomes) -> None:
            if outcomes is None:
                QMessageBox.information(
                    self, "Run over window…",
                    f"{name} is still running over the window (or the wait was "
                    "cancelled) — its card shows the result when it finishes.")
                return
            OutcomesDialog(f"Run {name} over a window", list(outcomes), self,
                           empty=f"Nothing ran: {name} found no trigger in the "
                                 "window (and has no on_span).").show()

        def failed(msg) -> None:
            QMessageBox.warning(self, "Run over window…", str(msg))
        try:
            self.host.run_window_async(pid, t0, t1, done, failed)
        except ProcedureError as exc:
            self._report("Run over window…", exc)

    def trust(self, pid: str) -> None:
        try:
            self.host.trust(pid)
        except ProcedureError as exc:
            self._report("Trust", exc)
        self._invalidate(pid)

    def run_again(self, pid: str, event_id: "str | None" = None) -> None:
        try:
            self.host.run_again(pid, event_id)
        except ProcedureError as exc:
            self._report("Run again", exc)

    def resolve_edited(self, pid: str, block_id: str, replace_block: bool) -> None:
        try:
            self.host.resolve_edited(pid, block_id, replace_block)
        except ProcedureError as exc:
            self._report("Report block", exc)

    def update_from_library(self, pid: str) -> None:
        """Ask first: the project's copy (edited or not) is replaced; what it
        overwrites is kept as ``.bak`` beside it."""
        e = self.host.entry(pid)
        if e is None:
            return
        try:
            files = self.host.library_update_files(pid)
        except (ProcedureError, OSError) as exc:
            self._report("Update from library", exc)
            return
        listed = "\n".join(f"  {f}" for f in files) or "  (no file yet)"
        ans = QMessageBox.question(
            self, "Update from library",
            f"Replace the project's copy of “{e['name']}” with the library version?\n\n"
            f"{listed}\n\nChanges made to the project copy are replaced; each "
            "overwritten file is kept beside it as <name>.bak.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            self.host.update_from_library(pid)
        except (ProcedureError, OSError) as exc:
            self._report("Update from library", exc)

    def settings(self, pid: str) -> None:
        e = self.host.entry(pid)
        if e is None:
            return
        dlg = SettingsDialog(e, self.host.meta(pid), self)
        if not dlg.exec():
            return
        self.host.update(pid, **dlg.values())

    def remove(self, pid: str) -> None:
        e = self.host.entry(pid)
        if e is None:
            return
        ans = QMessageBox.question(
            self, "Remove procedure",
            f"Remove “{e['name']}” from this project?\nIts file stays in the "
            "project's procedures/ folder; its report blocks and result tags stay.")
        if ans == QMessageBox.StandardButton.Yes:
            self.host.remove(pid)

    def show_error(self, pid: str) -> None:
        st = self.host.state(pid)
        if st is None or not st.error:
            return
        box = QMessageBox(self)
        box.setWindowTitle("Procedure error")
        box.setText(st.error.strip().splitlines()[-1][:300])
        box.setDetailedText(st.error)
        box.exec()

    def build_report(self) -> None:
        """**Build report**; while one runs the button reads *Cancel report* and
        stops waiting for it (the runs already queued go on and show on the cards)."""
        if self._report_running:
            if self._report_task is not None:
                self._report_task.cancel()
            self._report_gen += 1                # its answer, if any, is ignored
            self._report_done()
            return
        span = self.host.campaign_span()
        if span is None:
            dlg = RunWindowDialog("Build report over…", self._window(), None, self)
            if not dlg.exec():
                return
            span = dlg.value()

        self._report_gen += 1
        gen = self._report_gen                   # a cancelled report's late answer

        def done(outcomes) -> None:              # must not reset a newer one
            if gen != self._report_gen:
                return
            self._report_done()
            if outcomes is None:
                return                           # cancelled: nothing to list
            OutcomesDialog("Build report", list(outcomes), self).show()

        def failed(msg) -> None:
            if gen != self._report_gen:
                return
            self._report_done()
            QMessageBox.warning(self, "Build report", str(msg))
        self.report_btn.setText("Cancel report")
        self.report_btn.setToolTip("Stop waiting for the report (runs already queued "
                                   "finish and show on their cards)")
        self._report_running = True              # a synchronous fallback finishes
        try:                                     # inside the call below
            task = self.host.build_report(span, done, failed)
        except ProcedureError as exc:
            self._report_done()
            self._report("Build report", exc)
            return
        if self._report_running:                 # still running: keep its handle
            self._report_task = task

    def _report_done(self) -> None:
        self._report_running = False
        self._report_task = None
        self.report_btn.setText("Build report")
        self.report_btn.setToolTip(self._REPORT_TIP)
