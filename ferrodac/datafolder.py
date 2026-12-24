"""Where ferroDAC keeps its data. A module of its own, so that what looks at the folder
without the app (migrate.py) finds the same one without importing the app."""

from __future__ import annotations

import os


def default_data_folder() -> str:
    """<Documents>/ferroDAC: the store, the projects, the tags, the log, and the lock
    that keeps it to one ferroDAC at a time (core/folderlock.py). Only Qt knows where
    Documents is (a OneDrive folder, another drive)."""
    from . import _qtbinding  # noqa: F401  selects QT_API before qtpy import
    from qtpy.QtCore import QStandardPaths
    docs = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.DocumentsLocation) or os.path.expanduser("~")
    return os.path.join(docs, "ferroDAC")
