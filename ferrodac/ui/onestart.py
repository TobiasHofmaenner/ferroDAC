"""What a second start on the same data folder says (DESIGN §17.1): one message, and
nothing else happens. The lock itself is core/folderlock.py.

It runs before main() has set anything up, so nothing here may use the settings, the
log or the store: all of them belong to the ferroDAC that is running.
"""

from __future__ import annotations

import os
import sys
import time

from qtpy.QtCore import Qt
from qtpy.QtWidgets import QMessageBox

from ..core.folderlock import FolderLock, Holder, InUse, take

# main()'s exit code: closed without having started. (3 is a forced exit, a device
# thread that did not finish: core/manager.py.)
EXIT_IN_USE = 4

# So long after its start the first ferroDAC may well be loading still, without a window:
# a cold start, a virus scanner, many extensions. Nobody is told to end it before that.
_LOADING_S = 120

# Second starts leave their line here, beside ferrodac.log and not in it: that file is
# open in the running app, which may be about to roll it over.
NOTES_FILE = "second-starts.log"
_NOTES_MAX_BYTES = 100_000           # then it starts afresh


def ask_until_free(in_use: InUse, folder: str) -> FolderLock | None:
    """Say who uses the data folder until the user gives up (None) or [Try again] gets
    the lock (it is returned, and the start goes on). Needs a QApplication."""
    _note(in_use.holder, folder)
    box = QMessageBox()
    box.setIcon(QMessageBox.Icon.Information)
    box.setWindowTitle("ferroDAC")
    box.setTextFormat(Qt.TextFormat.PlainText)      # the PC's name is somebody's text
    again = box.addButton("Try again", QMessageBox.ButtonRole.AcceptRole)
    close = box.addButton("Close", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(again)
    box.setEscapeButton(close)
    tried = ""
    while True:
        what, advice = message(in_use.holder)
        box.setText(what)
        box.setInformativeText(advice + tried)
        box.setDetailedText(details(in_use.holder, folder))
        box.exec()
        if box.clickedButton() is not again:
            return None
        try:
            return take(folder)
        except InUse as exc:
            in_use = exc                  # (it may say by now that it is closing)
            tried = f"\n\nStill in use at {time.strftime('%H:%M:%S')}."


def message(holder: Holder) -> tuple[str, str]:
    """(what is the matter, what to do about it), in plain words."""
    if not holder.pc:
        return ("The ferroDAC data folder is already in use.",
                "ferroDAC is running on this PC, or on another PC that uses the same "
                "data folder. Close it there, then press Try again.")
    doing = "still closing" if holder.closing else "already running"
    if not holder.here:
        return (f"ferroDAC is {doing} on PC {holder.pc}.",
                "That PC uses the same data folder, and only one ferroDAC at a time can. "
                f"Close ferroDAC on {holder.pc}, then press Try again.")
    # a ferroDAC that hangs without a window would keep the user out: say how to end it
    end = ("end ferroDAC in the Task Manager" if sys.platform == "win32"
           else "end the ferroDAC process")
    if holder.closing:
        return ("ferroDAC is still closing on this PC.",
                "It is finishing its last work: saving data, an export, or an exchange "
                "with the hub. Wait a moment, then press Try again.\n\n"
                f"If it has not finished after some minutes, {end}, then press "
                "Try again.")
    if 0 <= _age(holder) < _LOADING_S:
        return ("ferroDAC is already running on this PC.",
                f"It was started at {holder.started[11:16]} and may still be loading. "
                "Give it a moment, then look for its window in the taskbar. Only one "
                "ferroDAC at a time can use the data folder.\n\n"
                "If there is no window after two minutes, press Try again.")
    return ("ferroDAC is already running on this PC.",
            "Look for its window in the taskbar. Only one ferroDAC at a time can use "
            "the data folder.\n\n"
            f"If there is no window, or it does not respond, {end}, then press "
            "Try again.")


def _age(holder: Holder) -> float:
    """Seconds since the holder was started; -1 if it does not say, or a clock was set."""
    try:
        began = time.mktime(time.strptime(holder.started, "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return -1.0
    return max(time.time() - began, -1.0)


def details(holder: Holder, folder: str) -> str:
    """What support asks for."""
    return "\n".join([
        f"Data folder: {folder}",
        f"In use by: ferroDAC {holder.version or '(unknown version)'}",
        f"PC: {holder.pc or '(unknown)'}",
        f"Process id: {holder.pid or '(unknown)'}",
        f"Started: {holder.started or '(unknown)'}"])


def _note(holder: Holder, folder: str) -> None:
    from .. import __version__
    line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} ferroDAC {__version__} (process "
            f"{os.getpid()}) did not start: "
            + details(holder, folder).replace("\n", "; "))
    print(line, file=sys.stderr)         # (None in the windowed build: prints nowhere)
    path = os.path.join(folder, NOTES_FILE)
    try:
        full = os.path.exists(path) and os.path.getsize(path) > _NOTES_MAX_BYTES
        with open(path, "w" if full else "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass                             # the message says it all, too
