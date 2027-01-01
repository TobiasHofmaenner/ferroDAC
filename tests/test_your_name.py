"""Project ▸ Your name… (ui/yourname.py): one question, and everywhere the same answer. And the
version that each other PC runs, which the window names when it can replace others' changes."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
from qtpy.QtGui import QAction
from qtpy.QtWidgets import QApplication, QDialogButtonBox

from ferrodac.core.layoutbase import bench_label
from ferrodac.core.projectgit import bench_id
from ferrodac.ui._common import app_settings, your_name
from ferrodac.ui.yourname import YourNameDialog
from tests.harness.two_windows import pump

pytestmark = pytest.mark.ui
KEYS = "git/name", "git/email", "collab/name"


@pytest.fixture(autouse=True)
def nobody(qapp):
    """Nobody has said his name on this PC."""
    s = app_settings()
    had = {key: s.value(key) for key in KEYS}
    for key in KEYS:
        s.remove(key)
    yield
    for key, value in had.items():
        s.remove(key) if value is None else s.setValue(key, value)


def answer(w, name: str, email: str = "", press="Ok") -> None:
    """The menu entry, filled in."""
    seen = []

    def fill() -> None:
        box = QApplication.activeModalWidget()
        assert isinstance(box, YourNameDialog)
        seen.append((box.name.text(), box.email.text()))
        box.name.setText(name)
        box.email.setText(email)
        box.findChild(QDialogButtonBox).button(
            getattr(QDialogButtonBox.StandardButton, press)).click()
    from qtpy.QtCore import QTimer
    QTimer.singleShot(0, fill)
    next(a for a in w.menuBar().findChildren(type(w.menuBar().actions()[0]))
         if a.text() == "Your name…").trigger()
    assert seen
    w.was = seen[0]


def test_a_name_alone_is_enough(qapp, make_window):
    """It used to take an address as well: without one, all the commits were by nobody."""
    w = make_window()
    assert w._git_identity() is None and w._this_side().by == ""
    answer(w, "  Anna Berg ")
    assert w.was == ("", "")
    assert w._git_identity() == ("Anna Berg", bench_id())
    assert (w._this_side().by, w._this_side().bench) == ("Anna Berg", bench_label())
    assert "Anna Berg" in w.statusBar().currentMessage()
    s = app_settings()
    assert [s.value(k) for k in KEYS] == ["Anna Berg", "", "Anna Berg"]     # (where it always was)
    w._commit_project("Checkpoint")
    log = ["git", "-C", w._project_mgr.active.path, "log", "-1", "--format=%an|%ae"]
    assert pump(qapp, cond=lambda: subprocess.run(
        log, capture_output=True, text=True).stdout.strip() == f"Anna Berg|{bench_id()}")
    answer(w, "Ben", "ben@example.com", press="Cancel")
    assert w.was == ("Anna Berg", "") and your_name() == "Anna Berg"
    answer(w, "Ben", "ben@example.com")
    assert w._git_identity() == ("Ben", "ben@example.com")
    answer(w, "")
    assert w._git_identity() is None and your_name() == ""


@pytest.mark.parametrize("stored, name", [
    ({}, ""), ({"git/name": "Anna"}, "Anna"), ({"collab/name": "Anna at the chamber"}, "Anna at the chamber"),
    ({"git/name": "Anna", "git/email": "a@example.com", "collab/name": "Other"}, "Anna"),
    ({"git/name": "  ", "collab/name": "Anna"}, "Anna"), ({"git/email": "a@example.com"}, "")])
def test_what_an_earlier_version_has_stored(stored, name):
    for key, value in stored.items():
        app_settings().setValue(key, value)
    assert your_name() == name


def test_the_versions_of_the_others(make_window):
    """Every device that a PC announces at the hub carries the version of its ferroDAC."""
    hub = make_window().hub
    hub._aid = "ferrodac@HERE"
    for agent, version, online in (
            ("ferrodac@CRYO-PC", "1.4.6", True), ("ferrodac@LAB-2", "1.5.0", True),
            ("ferrodac@CRYO-PC", "", True), ("", "1.4.1", True), ("ferrodac@HERE", "1.5.0", True),
            ("ferrodac@LAB-2", "1.5.1", True), ("ferrodac@LAB-2", "1.4.0", False)):  # (off: old)
        hub._note_version(SimpleNamespace(agent_id=agent, software_version=version, online=online))
    got = hub.versions()
    assert got == {"CRYO-PC": "1.4.6", "LAB-2": "1.5.1"}
    got.clear()
    assert hub.versions()


def test_the_history_names_the_entry_that_is_in_the_menu(make_window, tmp_path):
    """Whoever reads "give yours in …" there has to find it."""
    from qtpy.QtWidgets import QLabel

    from ferrodac.core.projectgit import ProjectRepo
    from ferrodac.ui.history_view import HistoryDialog
    menu = {a.text() for a in make_window().menuBar().findChildren(QAction)}
    dialog = HistoryDialog(ProjectRepo(str(tmp_path)), "P", None)
    said = next(x.text() for x in dialog.findChildren(QLabel) if "Project ▸" in x.text())
    dialog.close()
    assert said.rpartition("▸ ")[2] in menu
