"""StoreCleanupDialog — manual retention for the durable store (DESIGN §7.4,
roadmap v1 item 2). The deliberate alternative to silent rollover: shows each
source's data span, epoch count and size, the store's total, the disk's free
space and the writer's floor, and deletes a source's epochs older than a chosen
age — never one that overlaps a recorded span (a recording pins its data) and
never one the writer is still appending to. The decision is
``store.retention.prunable``; this only renders and confirms it.
"""

from __future__ import annotations

import time

from qtpy.QtWidgets import (QComboBox, QDialog, QDialogButtonBox, QHBoxLayout,
                            QLabel, QMessageBox, QPushButton, QTableWidget,
                            QTableWidgetItem, QVBoxLayout)

from ..store.retention import fmt_bytes, prunable

_USER_ROLE = 0x0100                                  # Qt.UserRole


class StoreCleanupDialog(QDialog):
    _AGES = [("Everything", 0.0), ("Older than 1 day", 86400.0),
             ("Older than 1 week", 7 * 86400.0), ("Older than 30 days", 30 * 86400.0),
             ("Older than 90 days", 90 * 86400.0), ("Older than 1 year", 365 * 86400.0)]

    def __init__(self, store, writer, names: dict, protected_spans, parent=None):
        """``store``: the ZarrStore; ``writer``: its StoreWriter (for the live epochs
        and the floor state; None when the app runs without one); ``names``: source
        key -> display name; ``protected_spans``: a callable returning the
        ``(t0, t1)`` spans that pin their data (the recordings), evaluated at open
        and again right before a delete."""
        super().__init__(parent)
        self._store = store
        self._writer = writer
        self._names = names or {}
        self._protected = protected_spans
        self.setWindowTitle("Manage data storage")
        self.resize(640, 420)
        lay = QVBoxLayout(self)

        self._summary = QLabel()
        self._summary.setWordWrap(True)
        lay.addWidget(self._summary)

        self._table = QTableWidget(0, 4, self)
        self._table.setHorizontalHeaderLabels(["Source", "Data span", "Epochs", "Size"])
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.setColumnWidth(0, 260)
        self._table.setColumnWidth(1, 200)
        self._table.setColumnWidth(2, 70)
        self._table.setSelectionBehavior(self._table.SelectionBehavior.SelectRows)
        self._table.setEditTriggers(self._table.EditTrigger.NoEditTriggers)
        lay.addWidget(self._table, 1)

        row = QHBoxLayout()
        row.addWidget(QLabel("Delete:"))
        self._age = QComboBox()
        for label, _s in self._AGES:
            self._age.addItem(label)
        self._age.setCurrentIndex(3)                 # default: older than 30 days
        row.addWidget(self._age, 1)
        self._del_one = QPushButton("Delete for selected source")
        self._del_one.clicked.connect(self._delete_selected)
        row.addWidget(self._del_one)
        self._del_all = QPushButton("Delete for all sources")
        self._del_all.clicked.connect(self._delete_all)
        row.addWidget(self._del_all)
        lay.addLayout(row)

        note = QLabel("Recorded spans are never deleted, nor the data still being written. "
                      "Deleting is permanent; data already synced to the hub stays there.")
        note.setWordWrap(True)
        lay.addWidget(note)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(self.reject)
        bb.accepted.connect(self.accept)
        lay.addWidget(bb)
        self._reload()

    # -- view ------------------------------------------------------------------------
    def _label(self, key: str) -> str:
        name = self._names.get(key)
        if not name:
            meta = self._store.source_meta(key)
            name = meta[0] if meta and meta[0] else None
        return name or key

    def _reload(self) -> None:
        keys = sorted(self._store.sources(), key=lambda k: self._label(k).lower())
        self._table.setRowCount(len(keys))
        for r, key in enumerate(keys):
            spans = self._store.epoch_spans(key)
            span = "—"
            if spans:
                t0 = min(s.t0 for s in spans)
                t1 = max(s.t1 for s in spans)
                span = (f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(t0))} → "
                        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(t1))}")
            it = QTableWidgetItem(self._label(key))
            it.setData(_USER_ROLE, key)
            self._table.setItem(r, 0, it)
            self._table.setItem(r, 1, QTableWidgetItem(span))
            self._table.setItem(r, 2, QTableWidgetItem(str(len(spans))))
            self._table.setItem(r, 3, QTableWidgetItem(fmt_bytes(sum(s.bytes for s in spans))))
        if keys:
            self._table.selectRow(0)
        self._summary.setText(self._summary_text(len(keys)))

    def _summary_text(self, n_sources: int) -> str:
        parts = [f"Store: {fmt_bytes(self._store.usage())} across {n_sources} source(s)",
                 f"{fmt_bytes(self._store.free_bytes())} free on disk"]
        st = self._writer.stats() if self._writer is not None else {}
        floor = st.get("floor_bytes")
        if floor:
            parts.append(f"writer floor {fmt_bytes(floor)}")
        if st.get("low_disk"):
            parts.append("⚠ the writer is PAUSED: below the floor, nothing is being written")
        return " · ".join(parts)

    # -- delete ------------------------------------------------------------------------
    def _cutoff(self) -> float:
        window = self._AGES[self._age.currentIndex()][1]
        return time.time() - window if window else float("inf")

    def _plan(self, key: str) -> tuple:
        """(epochs to delete, kept-for-a-reason count) for one source at the chosen age."""
        spans = self._store.epoch_spans(key)
        cutoff = self._cutoff()
        protected = list(self._protected() or ())
        live = {ep for k, ep in (self._writer.live_epochs() if self._writer is not None
                                 else ()) if k == key}
        todo = prunable(spans, cutoff, protected, live)
        old = [s for s in spans if s.t1 < cutoff]
        return todo, len(old) - len(todo)

    def _key_at(self, row: int):
        it = self._table.item(row, 0)
        return it.data(_USER_ROLE) if it is not None else None

    def _selected_key(self):
        items = self._table.selectedItems()
        return self._key_at(items[0].row()) if items else None

    def _delete_selected(self) -> None:
        key = self._selected_key()
        if key is not None:
            self._delete({key: self._plan(key)})

    def _delete_all(self) -> None:
        keys = [k for k in (self._key_at(r) for r in range(self._table.rowCount()))
                if k is not None]
        self._delete({k: self._plan(k) for k in keys})

    def _delete(self, plans: dict) -> None:
        n = sum(len(todo) for todo, _ in plans.values())
        size = sum(s.bytes for todo, _ in plans.values() for s in todo)
        kept = sum(k for _, k in plans.values())
        if n == 0:
            QMessageBox.information(
                self, "Nothing to delete",
                "No epochs match." + (f" {kept} older epoch(s) are kept: they overlap a "
                                      "recording or are still being written." if kept else ""))
            return
        srcs = [self._label(k) for k, (todo, _) in plans.items() if todo]
        text = (f"Delete {n} epoch(s), {fmt_bytes(size)}, from "
                f"{', '.join(srcs[:4])}{' …' if len(srcs) > 4 else ''}?\n\n"
                "This cannot be undone." +
                (f"\n{kept} older epoch(s) stay: they overlap a recording or are still "
                 "being written." if kept else ""))
        if QMessageBox.question(self, "Delete data", text) != QMessageBox.StandardButton.Yes:
            return
        freed = 0
        for key, (todo, _) in plans.items():
            if todo:
                freed += self._store.delete_epochs(key, [s.epoch for s in todo])
        self._reload()
        self._summary.setText(self._summary.text() + f"  —  freed {fmt_bytes(freed)}")
