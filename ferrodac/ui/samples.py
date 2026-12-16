"""Samples in the UI (DESIGN §18.2): the sample dialog and the current-sample chooser.

The model is Qt-free (``core.samples``): a lab-wide ``SampleStore`` and the
``sample`` region tags that say which sample was mounted when. This module only
shows and edits them:

* :class:`SampleDialog` creates or edits one sample: name, description, the
  parents it came from (the lineage; a choice that would make the lineage circular
  is refused inline) and free key/value fields.
* :class:`SampleChooser` is the "Sample: …" combo in the Events dock. Choosing a
  sample opens a ``sample`` region tag at now (closing the previous one); choosing
  "none" closes the open one. It always shows the sample mounted NOW, read back
  from the tags, so a peer's switch or a dragged span edge shows up too.
* :func:`set_current` is the one "make this the current sample" rule the chooser,
  the navigator and the control surface share.
"""

from __future__ import annotations

import time
from typing import Any, Callable

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import

from qtpy.QtCore import Qt
from qtpy.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.samples import close_current, current_sample_at, open_current

NONE_TEXT = "none"                  # the chooser's "no sample mounted" entry


def set_current(markers, store, sid: "str | None", t: "float | None" = None) -> "str | None":
    """Make ``sid`` the sample mounted from ``t`` (default now), or unmount the
    current one when ``sid`` is None. Choosing the sample that is already current
    changes nothing. Returns the id of the span tag opened, or None.

    The spans are this machine's: ``store.origin_id`` (``ferrodac@<hostname>``)
    is stamped on the span tag opened and only spans of that origin (or of none)
    are read or closed, so a peer's chooser never unmounts this machine's sample.

    Raises ValueError for an id that is not a live sample in ``store``."""
    t = time.time() if t is None else float(t)
    origin = machine_origin(store)
    if sid is None:
        close_current(markers, t, origin)
        return None
    if store.get(sid) is None:
        raise ValueError(f"no sample {sid!r}")
    if current_sample_at(markers, t, origin) == sid:
        return None
    return open_current(markers, sid, t, name=store.name_of(sid), origin=origin)


def machine_origin(store) -> str:
    """This machine's id on its sample span tags: the SampleStore's ``origin_id``
    (``ferrodac@<hostname>``), "" for a store without one."""
    return str(getattr(store, "origin_id", "") or "")


def lineage_text(store, sid: str, limit: int = 4) -> str:
    """A one-line lineage summary for a tooltip: where the sample came from and
    what came from it, by name (at most ``limit`` names each)."""
    def names(ids: list) -> str:
        shown = ", ".join(store.name_of(i) for i in ids[:limit])
        return shown + (f" … (+{len(ids) - limit})" if len(ids) > limit else "")
    bits = []
    up = store.ancestors(sid)
    down = store.descendants(sid)
    if up:
        bits.append(f"from: {names(up)}")
    if down:
        bits.append(f"gave: {names(down)}")
    return "  ·  ".join(bits)


class SampleDialog(QDialog):
    """Create (``sid`` None) or edit one sample of ``store``. OK applies the change
    to the store and closes; a refused change (a lineage cycle, a sample deleted
    meanwhile) is shown in the dialog, which stays open. ``sample_id`` is the
    sample's id after a successful OK."""

    def __init__(self, store, sid: "str | None" = None, parent=None):
        super().__init__(parent)
        self.store = store
        self.sample_id = sid
        cur = store.get(sid) if sid else None
        self.setWindowTitle("Edit sample" if cur is not None else "New sample")
        self.setMinimumWidth(420)
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self._name = QLineEdit(cur.name if cur is not None else "")
        self._name.setPlaceholderText("e.g. wafer W12, die W12-3")
        self._desc = QPlainTextEdit(cur.description if cur is not None else "")
        self._desc.setFixedHeight(64)
        form.addRow("Name", self._name)
        form.addRow("Description", self._desc)
        lay.addLayout(form)

        lay.addWidget(QLabel("Came from (parents)"))
        self._parents = QListWidget()
        self._parents.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._parents.setMaximumHeight(120)
        mine = set(cur.parents) if cur is not None else set()
        for s in store.visible():
            if s.id == sid:
                continue
            it = QListWidgetItem(s.name or s.id[:8])
            it.setData(Qt.ItemDataRole.UserRole, s.id)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if s.id in mine
                             else Qt.CheckState.Unchecked)
            if s.description:
                it.setToolTip(s.description)
            self._parents.addItem(it)
        # a parent that is no longer live (deleted) stays a parent unless unticked
        for pid in sorted(mine - {s.id for s in store.visible()}):
            it = QListWidgetItem(store.name_of(pid))
            it.setData(Qt.ItemDataRole.UserRole, pid)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked)
            self._parents.addItem(it)
        if self._parents.count() == 0:
            self._parents.setVisible(False)
            hint = QLabel("No other samples yet.")
            hint.setStyleSheet("color:#7f8a99;")
            lay.addWidget(hint)
        lay.addWidget(self._parents)
        self._parents.itemChanged.connect(lambda _it: self._validate())

        lay.addWidget(QLabel("Fields"))
        self._fields = QTableWidget(0, 2)
        self._fields.setHorizontalHeaderLabels(["Key", "Value"])
        header = self._fields.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        vheader = self._fields.verticalHeader()
        if vheader is not None:
            vheader.setVisible(False)
        self._fields.setMaximumHeight(150)
        for k, v in (cur.fields.items() if cur is not None else ()):
            self._add_field(k, v)
        lay.addWidget(self._fields)
        rows = QHBoxLayout()
        add = QPushButton("＋ Field")
        add.clicked.connect(lambda _=False: self._add_field("", ""))
        rm = QPushButton("− Field")
        rm.clicked.connect(lambda _=False: self._remove_field())
        rows.addWidget(add)
        rows.addWidget(rm)
        rows.addStretch(1)
        lay.addLayout(rows)

        self._msg = QLabel()                       # the inline refusal (cycle, …)
        self._msg.setWordWrap(True)
        self._msg.setStyleSheet("color:#e06c75;")
        self._msg.setVisible(False)
        lay.addWidget(self._msg)
        self._buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                         | QDialogButtonBox.StandardButton.Cancel)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)
        lay.addWidget(self._buttons)
        self._name.textChanged.connect(lambda _t: self._validate())
        self._validate()

    # -- the editors ---------------------------------------------------------
    def _add_field(self, key: str, value: str) -> None:
        r = self._fields.rowCount()
        self._fields.insertRow(r)
        self._fields.setItem(r, 0, QTableWidgetItem(key))
        self._fields.setItem(r, 1, QTableWidgetItem(value))

    def _remove_field(self) -> None:
        r = self._fields.currentRow()
        self._fields.removeRow(r if r >= 0 else self._fields.rowCount() - 1)

    def parents(self) -> list:
        """The ticked parent ids."""
        out = []
        for i in range(self._parents.count()):
            it = self._parents.item(i)
            if it is not None and it.checkState() == Qt.CheckState.Checked:
                out.append(it.data(Qt.ItemDataRole.UserRole))
        return out

    def set_parents(self, ids) -> None:
        """Tick exactly these parents (tests, and a future 'copy lineage')."""
        want = set(ids)
        for i in range(self._parents.count()):
            it = self._parents.item(i)
            if it is not None:
                it.setCheckState(Qt.CheckState.Checked
                                 if it.data(Qt.ItemDataRole.UserRole) in want
                                 else Qt.CheckState.Unchecked)

    def fields(self) -> dict:
        """The key/value rows; rows with an empty key are dropped."""
        out = {}
        for r in range(self._fields.rowCount()):
            k, v = self._fields.item(r, 0), self._fields.item(r, 1)
            key = k.text().strip() if k is not None else ""
            if key:
                out[key] = v.text() if v is not None else ""
        return out

    def values(self) -> dict:
        return {"name": self._name.text().strip(),
                "description": self._desc.toPlainText().strip(),
                "parents": self.parents(), "fields": self.fields()}

    def message(self) -> str:
        """The inline refusal shown, or ""."""
        return self._msg.text() if self._msg.isVisibleTo(self) else ""

    def _show(self, text: str) -> None:
        self._msg.setText(text)
        self._msg.setVisible(bool(text))

    def _validate(self) -> bool:
        """Grey OK out while the name is empty or the parents would close a cycle,
        saying why."""
        text = ""                                  # an empty name needs no words
        if not self._name.text().strip():
            ok = False
        elif self.sample_id and self.store.would_cycle(self.sample_id, self.parents()):
            text = ("Those parents would make the lineage circular: a sample cannot "
                    "come from itself or from a sample that came from it.")
            ok = False
        else:
            ok = True
        self._show(text)
        btn = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        if btn is not None:
            btn.setEnabled(ok)
        return ok

    def accept(self) -> None:
        if not self._validate():
            return
        v = self.values()
        try:
            if self.sample_id is None:
                s = self.store.create(v["name"], v["description"], v["parents"],
                                      v["fields"])
                self.sample_id = s.id
            elif self.store.update(self.sample_id, **v) is None:
                self._show("This sample was deleted meanwhile; nothing was saved.")
                return
        except ValueError as exc:                  # cycle / unknown parent (a peer edit)
            self._show(str(exc))
            return
        super().accept()


class SampleChooser(QWidget):
    """"Sample: [none | names…]" — which sample is mounted now. Choosing writes data
    (``set_current``); the shown value is always read back from the ``sample``
    span tags (``current_sample_at``), refreshed on every tag change and every
    sample change. ``on_current_changed(id | None)`` is called when that value
    changes, whoever changed it."""

    def __init__(self, store, markers, now: "Callable[[], float]" = time.time,
                 on_current_changed: "Callable[[str | None], None] | None" = None,
                 parent=None):
        super().__init__(parent)
        self.store = store
        self.markers = markers
        self._now = now
        self.on_current_changed = on_current_changed
        self._current: "str | None" = None
        self._items_sig: Any = None
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        lbl = QLabel("Sample:")
        lbl.setStyleSheet("color:#8b95a4; font-size:11px;")
        row.addWidget(lbl)
        self.combo = QComboBox()
        self.combo.setToolTip(
            "The sample mounted now. Choosing one starts a 'sample' span tag here and "
            "ends the previous one; new tags carry the sample whose span covers "
            "them. To fix a switch made late, unlock tags (right-click a chart ▸ "
            "Lock tags), drag the span's edge, and lock them again.")
        self.combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.combo.activated.connect(self._on_activated)
        row.addWidget(self.combo, 1)
        self._listener = lambda _s, _local: self.refresh()
        store.add_listener(self._listener)
        self.destroyed.connect(lambda _=None, st=store, fn=self._listener:
                               st.remove_listener(fn))
        markers.changed.connect(self.refresh)
        self.refresh()

    def current(self) -> "str | None":
        """The sample id mounted now (as last refreshed)."""
        return self._current

    def choose(self, sid: "str | None") -> "str | None":
        """Make ``sid`` (None = none) the current sample, as picking it does."""
        tag = set_current(self.markers, self.store, sid, self._now())
        self.refresh()
        return tag

    def _on_activated(self, idx: int) -> None:
        sid = self.combo.itemData(idx)
        try:
            self.choose(sid or None)
        except ValueError:                         # deleted between refresh and pick
            self.refresh()

    def refresh(self) -> None:
        cur = current_sample_at(self.markers, self._now(), machine_origin(self.store))
        items = [(NONE_TEXT, "")]
        items += [(s.name or s.id[:8], s.id) for s in self.store.visible()]
        if cur and all(cur != sid for _n, sid in items):
            items.append((self.store.name_of(cur), cur))   # unknown yet / deleted
        if items != self._items_sig:
            self._items_sig = items
            self.combo.blockSignals(True)
            self.combo.clear()
            for text, sid in items:
                self.combo.addItem(text, sid)
            self.combo.blockSignals(False)
        idx = self.combo.findData(cur or "")
        if idx >= 0 and idx != self.combo.currentIndex():
            self.combo.blockSignals(True)
            self.combo.setCurrentIndex(idx)
            self.combo.blockSignals(False)
        if cur != self._current:
            self._current = cur
            if self.on_current_changed is not None:
                self.on_current_changed(cur)
