"""Project ▸ Your name…: one dialog for the name that stands in the project's history, beside a
value that somebody else has changed as well, and at the cursor in a shared document.

Until 1.4.6 it was "Git identity…", and who had not set both of its two questions was nobody:
the commits carried the PC's default and the others read "another PC". A name alone is enough
now. Where it is stored has not changed, so an older version on this PC goes on with it."""

from __future__ import annotations

from qtpy.QtWidgets import (QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
                            QVBoxLayout, QWidget)

from ..core.layoutbase import bench_label
from ._common import app_settings, your_name

TEXT = ("The others see it beside what you change, in the project's history and at your cursor "
        "in a shared document. Without a name they see only “{}”.")


class YourNameDialog(QDialog):
    def __init__(self, parent: "QWidget | None" = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Your name")
        box = QVBoxLayout(self)
        text = QLabel(TEXT.format(bench_label()))
        text.setWordWrap(True)
        box.addWidget(text)
        self.name = QLineEdit(your_name())
        self.email = QLineEdit(str(app_settings().value("git/email", "", type=str) or ""))
        self.email.setPlaceholderText("optional, for the history")
        form = QFormLayout()
        form.addRow("Name", self.name)
        form.addRow("Email", self.email)
        box.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)
        self.setMinimumWidth(420)

    def save(self) -> None:
        s, name = app_settings(), self.name.text().strip()
        for key, text in (("git/name", name), ("git/email", self.email.text().strip()),
                          ("collab/name", name)):
            s.setValue(key, text)


def ask_your_name(parent: "QWidget | None" = None) -> bool:
    """Whether the person has pressed OK; then it is stored."""
    dialog = YourNameDialog(parent)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return False
    dialog.save()
    return True
