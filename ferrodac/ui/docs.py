"""In-app document view: shows a document, edits it, alone or live with others.

The **`.md` file is the source of truth**. The view follows whatever *anything* writes
into it (so editing the raw file in your own editor, e.g. Neovim, Just Works: the
watcher notices the save), and its own saves leave in it what came while somebody typed
(``docwrite.save_text``). A live session lands in the file, too. QtWebEngine hosts the
bundled web page (``ferrodac/ui/web/dist``), built offline — no CDN.
"""

from __future__ import annotations

import json
import logging
import ntpath
import os
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

# Chromium flags must be set BEFORE QtWebEngine initialises (first QWebEngineView).
# Software rendering avoids the most common Linux GPU-process crashes for a
# text renderer; the sandbox is only disabled when running as root (e.g. a dev
# box) — a normal-user desktop keeps it on.
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", "--disable-gpu")
if getattr(os, "geteuid", lambda: 1)() == 0:
    os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")

from qtpy.QtCore import (
    QEventLoop,
    QFileSystemWatcher,
    QObject,
    Qt,
    QTimer,
    QUrl,
    Signal,
    Slot,
)
from qtpy.QtGui import QDesktopServices
from qtpy.QtWebChannel import QWebChannel
from qtpy.QtWebEngineCore import QWebEnginePage
from qtpy.QtWebEngineWidgets import QWebEngineView
try:                                                 # Qt6: settings live in QtWebEngineCore
    from qtpy.QtWebEngineCore import QWebEngineSettings
except Exception:                                    # pragma: no cover — binding variance
    QWebEngineSettings = None
from qtpy.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.errors import report
from ..procedures import NOT_PLACED
from ._common import app_settings
from .docwrite import placed, read_lines, save_text, write_doc_file

log = logging.getLogger(__name__)

_DIST = os.path.join(os.path.dirname(__file__), "web", "dist")
_INDEX = os.path.join(_DIST, "index.html")      # the ONLY page the preview may show
_DOC_EXTS = (".md", ".markdown", ".txt")        # a relative link to one opens in-view


def editor_command_args(command: str, path: str) -> list:
    """argv for an external-editor command template. ``{file}`` (or ``{path}``) is
    replaced with the file path; with no placeholder the path is appended.
    ``'konsole -e nvim {file}'`` → ``['konsole','-e','nvim', path]``."""
    import shlex
    parts = shlex.split(command)
    if not parts:
        return []
    if "{file}" in command or "{path}" in command:
        return [a.replace("{file}", path).replace("{path}", path) for a in parts]
    return parts + [path]


def launch_external_editor(path: str) -> str:
    """Open `path` in the user's CONFIGURED editor command (QSettings
    ``editor/command``), else the OS default handler. Returns '' on success or an
    error string. The built-in default behind a DocView's ``↗ Open externally``."""
    from qtpy.QtGui import QDesktopServices
    cmd = (app_settings().value("editor/command", "", type=str) or "").strip()
    if cmd:
        import subprocess
        try:
            subprocess.Popen(editor_command_args(cmd, path), start_new_session=True)
            return ""
        except Exception as exc:                       # noqa: BLE001
            return str(exc)
    QDesktopServices.openUrl(QUrl.fromLocalFile(path))
    return ""


def configure_editor_command(parent=None) -> None:
    """Prompt for the external-editor command and store it (QSettings). The built-in
    behind a DocView's ``⚙``."""
    from qtpy.QtWidgets import QInputDialog
    s = app_settings()
    cur = s.value("editor/command", "", type=str) or ""
    text, ok = QInputDialog.getText(
        parent, "External editor command",
        "Command to open a file (use {file} for the path; blank = OS default).\n"
        "e.g.   konsole -e nvim {file}",
        text=cur)
    if ok:
        s.setValue("editor/command", text.strip())


class DocBridge(QObject):
    """The Qt↔JS API (registered as ``bridge`` on the QWebChannel). Slice 1 just
    hands the renderer the current document's text and pushes a fresh copy on every
    (external) change. The JS calls ``ready()`` once loaded so there's no race.

    Every document carries a KEY (its absolute path): the editor takes a new key as
    another document, and names the key it holds in every save. A save can reach Qt
    after the view moved to another doc (a live session's final text, edits from
    the autosave debounce), so "save" never means "into whatever is open now".

    A save also carries the text it was made from (``base``), as the file can be changed
    while somebody types, and it is answered with the file's text after it."""

    docChanged = Signal(str, str)        # (doc_key, text) — Qt → JS (load / external edit)
    docContext = Signal(str)             # (doc_dir) — Qt → JS, for resolving local images
    assetsChanged = Signal()             # Qt → JS: project files changed → reload local images
    imageMissingReported = Signal(str)   # (src) — JS → Qt: a local image failed to load
    jsReady = Signal()                   # the JS bridge handshake completed (page ready)

    # Collaboration (Phase 2 relay). doc_id is IMPLICIT per DocView (Qt owns it);
    # only opaque base64 payloads cross the bridge. Qt → JS:
    collabSeed = Signal(bool, str, str)  # (should_seed, text, actor) — start a collab session
    collabUpdate = Signal(str)           # (update_b64) — an incoming Yjs update
    collabAwareness = Signal(str)        # (state_b64) — an incoming awareness update
    collabPresence = Signal(str)         # (actors_json) — room membership
    collabStopped = Signal()             # Qt left the session → JS tears down Yjs
    collabRequestState = Signal()        # dump full Yjs state (to seed a new local view)
    # JS → Qt (re-emitted by the slots below; DocView forwards to the HubController):
    joinRequested = Signal()
    leaveRequested = Signal()
    updateRequested = Signal(str, bool)  # (update_b64, compaction)
    awarenessRequested = Signal(str)     # (state_b64)
    snapshotRequested = Signal(str)      # (text) — leader materialises the .md

    # Editor macros (/rec): list recordings + export one on demand. Qt → JS:
    recordingsAvailable = Signal(str)    # (json [{id, label, t0, t1}])
    recordingExports = Signal(str, str)  # (rec_id, json) — files ALREADY exported
    recordingExported = Signal(str, str)  # (rec_id, json) — files from a fresh export-now
    # JS → Qt (re-emitted by the slots below; DocView forwards to the app):
    recordingsRequested = Signal()
    exportsRequested = Signal(str)       # (rec_id) — list existing
    exportRequested = Signal(str)        # (rec_id) — render fresh (export now)

    # Editor macro (/proc): cite a used processor's source (open science). Qt → JS:
    processorsAvailable = Signal(str)    # (json [{kind, label}])
    processorSource = Signal(str, str, str)  # (kind, source, whitepaper_relpath)
    processorsRequested = Signal()       # JS → Qt
    procSourceRequested = Signal(str)    # (kind)

    # Editor macro (/dev): an instruments table for the lab journal. Qt → JS / JS → Qt:
    deviceTable = Signal(str)            # (markdown)
    deviceTableRequested = Signal()

    # Editor macro (/meta): a report front-matter block. Qt → JS / JS → Qt:
    runMeta = Signal(str)                # (markdown)
    runMetaRequested = Signal()

    # Editor macro (/cam): snapshot a camera into the doc (§9). Qt → JS / JS → Qt:
    camerasAvailable = Signal(str)       # (json [{key, label}])
    camShot = Signal(str)                # (json {name, relpath} | {error})
    camerasRequested = Signal()
    camShotRequested = Signal(str)       # (source key)
    # …and pick an EXISTING project photo/clip to embed (not only take a new one):
    mediaAvailable = Signal(str)         # (json [{name, relpath, kind: photo|clip}])
    mediaRequested = Signal()

    # Save-to-PDF: JS asks, Qt prints the rendered page, then reports a status line.
    pdfRequested = Signal()              # JS → Qt
    pdfExported = Signal(str)            # Qt → JS (a status message; "" clears)

    # Preview links: the page never navigates itself. JS hands a clicked link's raw
    # href to Qt, which applies the link policy (DocView._open_link) and may report.
    linkRequested = Signal(str)          # (href) JS → Qt
    linkStatus = Signal(str)             # Qt → JS (a status message about that link)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._key = ""
        self._text = ""
        self._docdir = ""
        self.saved = 0                                    # the saves this page has sent
        #                 (key, base, text, joined) -> the file's text now, None: not saved
        self.on_save: Callable = lambda key, base, text, joined: text

    def set_doc(self, key: str, text: str, docdir: str = "") -> None:
        """Show ``text`` as the document ``key`` (the same key again: an external
        edit of it; another key: another document)."""
        self._key, self._text, self._docdir = key, text, docdir
        self.docContext.emit(docdir)
        self.docChanged.emit(key, text)

    @Slot()
    def ready(self) -> None:
        self.saved = 0
        self.jsReady.emit()                               # JS bridge wired (collab-safe now)
        self.docContext.emit(self._docdir)                # (re)send to a just-loaded page
        self.docChanged.emit(self._key, self._text)

    @Slot(str, str, str, bool, result=str)
    def save(self, key: str, base: str, text: str, joined: bool = False) -> str:
        """The editor saves ``text`` as the document ``key`` it holds, made from ``base``
        (``docwrite.save_text``). Answers, as JSON, with what the file holds now; null:
        it could not be saved."""
        self.saved += 1
        return json.dumps(self.on_save(key, base, text, joined))

    @Slot(str)
    def imageMissing(self, src: str) -> None:
        """A relative image the page could not load — the file may not be on this
        machine yet (a hub project's plot made elsewhere)."""
        self.imageMissingReported.emit(src)

    # -- editor macros: JS → Qt --------------------------------------------
    @Slot()
    def requestRecordings(self) -> None:
        self.recordingsRequested.emit()

    @Slot()
    def requestCameras(self) -> None:
        self.camerasRequested.emit()

    @Slot(str)
    def requestCameraShot(self, key: str) -> None:
        self.camShotRequested.emit(key)

    @Slot()
    def requestMedia(self) -> None:
        self.mediaRequested.emit()

    @Slot(str)
    def requestRecordingExports(self, rec_id: str) -> None:
        self.exportsRequested.emit(rec_id)        # list already-exported files

    @Slot(str)
    def requestRecordingExport(self, rec_id: str) -> None:
        self.exportRequested.emit(rec_id)         # render a fresh export now

    @Slot()
    def requestProcessors(self) -> None:
        self.processorsRequested.emit()

    @Slot(str)
    def requestProcessorSource(self, kind: str) -> None:
        self.procSourceRequested.emit(kind)

    @Slot()
    def requestDeviceTable(self) -> None:
        self.deviceTableRequested.emit()

    @Slot()
    def requestRunMeta(self) -> None:
        self.runMetaRequested.emit()

    @Slot()
    def requestPdf(self) -> None:
        self.pdfRequested.emit()

    @Slot(str)
    def openLink(self, href: str) -> None:
        self.linkRequested.emit(href)

    # -- collaboration: JS → Qt (thin re-emit; DocView forwards to the hub) --
    @Slot()
    def collabJoin(self) -> None:
        self.joinRequested.emit()

    @Slot()
    def collabLeave(self) -> None:
        self.leaveRequested.emit()

    @Slot(str, bool)
    def collabSendUpdate(self, update_b64: str, compaction: bool = False) -> None:
        self.updateRequested.emit(update_b64, compaction)

    @Slot(str)
    def collabSendAwareness(self, state_b64: str) -> None:
        self.awarenessRequested.emit(state_b64)

    @Slot(str)
    def collabSendSnapshot(self, text: str) -> None:
        self.snapshotRequested.emit(text)


@dataclass
class DocServices:
    """The app services a DocView calls into, bundled so its constructor takes one
    `services` object instead of 11 loose callbacks. Every field defaults to a safe
    no-op, so a bare DocView (e.g. a preview) builds without wiring the app."""
    edit: Callable = field(default=lambda *a: None)              # (path) open externally
    configure: Callable = field(default=lambda *a: None)
    saved: Callable = field(default=lambda *a: None)             # after an in-app save
    list_recordings: Callable = field(default=lambda: [])        # -> [{id,label,t0,t1}]
    # (rec_id, done) -> None; asynchronous: calls done([{name,abspath,kind}]) once finished
    export_recording: Callable = field(default=lambda rid, done: done([]))
    list_recording_exports: Callable = field(default=lambda *a: [])  # (rec_id) -> existing
    list_processors: Callable = field(default=lambda: [])        # -> [{kind,label}]
    processor_source: Callable = field(default=lambda *a: "")    # (kind) -> source
    device_table: Callable = field(default=lambda: "")           # -> instruments markdown
    run_meta: Callable = field(default=lambda: "")               # -> report front-matter
    list_cameras: Callable = field(default=lambda: [])           # -> [{key,label}] (§9 /cam)
    camera_shot: Callable = field(default=lambda *a: None)       # (key) -> {name,abspath}|{error}
    list_media: Callable = field(default=lambda: [])             # -> [{name,abspath,kind}] (§9 /cam)
    asset_missing: Callable = field(default=lambda *a: None)     # (src) an image that failed to load


class _DocPage(QWebEnginePage):
    """The preview page. It hosts the privileged ``bridge``, so it may only ever show
    the bundled renderer (``_INDEX``, plus its own #anchors); a sub-frame may only be
    blank. Every other navigation (a scripted ``location.href = …``, a link the JS
    did not intercept, e.g. via the context menu) is refused, and a refused link
    click is handed on as ``linkClicked`` to the view's link policy instead."""

    linkClicked = Signal(str)            # (url) a link click this page refused to follow

    def acceptNavigationRequest(self, url, nav_type, is_main_frame):  # noqa: N802
        if is_main_frame:
            if url.isLocalFile() and _same_path(url.toLocalFile(), _INDEX):
                return True
        elif url.scheme() == "about" and url.path() in ("blank", "srcdoc"):
            return True
        if nav_type == QWebEnginePage.NavigationType.NavigationTypeLinkClicked:
            self.linkClicked.emit(url.toString())
        return False


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


class DocView(QWidget):
    """Renders a project markdown file live; an external editor editing the raw file
    is just another writer the watcher catches."""

    _SHOWN_MAX = 32                  # docs a late save may still name (see _on_save)

    def __init__(self, services=None, parent=None):
        super().__init__(parent)
        # ONE bundle of app services instead of 11 loose constructor callbacks
        # (the audit's DocView callback forest). Adding a service is a field on
        # DocServices, not a new param here + at every call site.
        self.services = services or DocServices()
        self._path = None                # absolute path of the open doc
        self._dir = None                 # its folder (watched too — atomic-save safe)
        self._mtime_seen = None
        self._collab = None              # a HubController, when a hub+doc is available
        self._doc_id = None              # "<project_id>::<relpath>" for collaboration
        self._collab_on = False          # currently in a live session?
        self._js_ready = False           # has the JS bridge handshake completed?
        self._pending_collab = False     # asked to collaborate before the JS was ready
        self._save_failed = False        # the last in-app save failed (header shows it)
        self._prev_failed = ""           # a late save of the doc shown before failed (its
        #                                  name; the header says so until the next open)
        self._shown: dict = {}           # every doc this view showed (ordered, bounded):
        #                                  its path then, and where it is now
        self._made_from: dict = {}       # path -> the save of it that failed: its text, and
        #                                  what that was made from
        self._loaded = False             # the page has (or gets) the open doc's text
        self._trouble = ""               # what is wrong with the open doc's file
        self._gave_way = ""              # the file's version went here: same lines changed
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        head = QHBoxLayout()
        head.setContentsMargins(8, 6, 8, 6)
        self._title = QLabel("Document")
        self._title.setStyleSheet("font-weight:700; color:#c7d0db;")
        head.addWidget(self._title)
        head.addStretch(1)

        self._collab_btn = QPushButton("👥 Collaborate")
        self._collab_btn.setCheckable(True)
        self._collab_btn.setToolTip("Edit this document together, live, with others "
                                    "on the hub")
        self._collab_btn.setVisible(False)        # shown once a hub + doc is available
        self._collab_btn.toggled.connect(self._on_collab_toggled)
        head.addWidget(self._collab_btn)

        self._open_btn = QPushButton("📂 Open…")
        self._open_btn.setToolTip("Open another markdown file in this view")
        self._open_btn.clicked.connect(self._open_picker)
        head.addWidget(self._open_btn)

        self._win_btn = QPushButton("⤢ Window")
        self._win_btn.setToolTip("Open this document in its own window")
        self._win_btn.clicked.connect(self._pop_out)
        head.addWidget(self._win_btn)

        self._edit_btn = QPushButton("↗ Open externally")
        self._edit_btn.setToolTip("Open this file in your configured editor")
        self._edit_btn.clicked.connect(self._edit_external)
        head.addWidget(self._edit_btn)

        gear = QPushButton("⚙")
        gear.setToolTip("Set the external editor command")
        gear.clicked.connect(self._configure_external)
        head.addWidget(gear)
        root.addLayout(head)

        self.view = QWebEngineView()
        # The page hosts the privileged bridge, so it never navigates away from the
        # renderer: a clicked link goes to the link policy (_open_link) instead.
        # Installed FIRST — the settings below, the channel and the load are the page's.
        self._page = _DocPage(self.view)
        self._page.linkClicked.connect(self._open_link)
        self.view.setPage(self._page)
        # The preview page is served from dist/ (a file:// URL); let it load the
        # doc's LOCAL images (relative srcs are rewritten to file:// in the JS). This
        # is usually the default, but set it explicitly so embedded plots/figures load.
        try:
            st = self.view.settings()
            st.setAttribute(
                QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)
        except Exception:                                # noqa: BLE001 — enum/binding variance
            pass
        self.bridge = DocBridge(self)
        self.bridge.on_save = self._on_save               # in-app edits → their file
        self.bridge.imageMissingReported.connect(self._on_image_missing)
        self.bridge.jsReady.connect(self._on_js_ready)    # gate collab on the JS handshake
        # Collaboration: the bridge↔hub wiring is STATIC (connected once); the doc_id
        # and controller are dynamic state, so switching docs never re-wires signals.
        self.bridge.updateRequested.connect(self._collab_send_update)
        self.bridge.awarenessRequested.connect(self._collab_send_awareness)
        self.bridge.snapshotRequested.connect(self._collab_send_snapshot)
        self.bridge.leaveRequested.connect(self._stop_collab)
        self.bridge.recordingsRequested.connect(self._push_recordings)
        self.bridge.exportsRequested.connect(self._list_recording_exports)
        self.bridge.exportRequested.connect(self._export_recording)
        self.bridge.processorsRequested.connect(self._push_processors)
        self.bridge.procSourceRequested.connect(self._send_processor_source)
        self.bridge.camerasRequested.connect(self._push_cameras)
        self.bridge.camShotRequested.connect(self._send_camera_shot)
        self.bridge.mediaRequested.connect(self._push_media)
        self.bridge.deviceTableRequested.connect(self._send_device_table)
        self.bridge.runMetaRequested.connect(self._send_run_meta)
        self.bridge.pdfRequested.connect(self._export_pdf)
        self.bridge.linkRequested.connect(self._open_link)
        self._channel = QWebChannel(self)
        self._channel.registerObject("bridge", self.bridge)
        self.view.page().setWebChannel(self._channel)
        try:                                              # report when the PDF lands
            self.view.page().pdfPrintingFinished.connect(self._on_pdf_finished)
        except Exception:                                 # noqa: BLE001 — binding variance
            pass
        self.view.load(QUrl.fromLocalFile(_INDEX))
        root.addWidget(self.view, 1)

        self._watcher = QFileSystemWatcher(self)
        self._watcher.fileChanged.connect(self._reload)
        # …and the FOLDER: editors that save atomically (nvim, vim, VS Code) replace
        # the file's inode, which silently kills a file-only watch — a directory
        # watch still fires on the rename, so live reload survives any editor.
        self._watcher.directoryChanged.connect(self._on_dir_changed)

    @property
    def path(self) -> "str | None":
        """Absolute path of the open doc (None before the first open)."""
        return self._path

    @staticmethod
    def _file_mtime(path):
        try:
            return os.path.getmtime(path) if path else None
        except OSError:
            return None

    def open(self, path: str) -> None:
        """Show ``path``. A live session on the previous doc ends here; the editor's
        final save of it (and any edits still in its autosave debounce) reach Qt
        AFTER this switch, named with the previous doc's key, so they land in that
        doc's own file (``_on_save``), never in this one."""
        self.set_collab_target(None, None)        # a new file → drop any collab target
        for w in self._watcher.files() + self._watcher.directories():
            self._watcher.removePath(w)
        self._path = os.path.abspath(path)
        self._shown.pop(self._path, None)         # most recent last
        self._shown[self._path] = self._path
        while len(self._shown) > self._SHOWN_MAX:
            self._shown.pop(next(iter(self._shown)))
        self._dir = os.path.dirname(self._path)
        self._save_failed = False
        self._prev_failed = ""
        self._loaded, self._trouble, self._gave_way = False, "", ""
        self._show_title()
        if os.path.exists(self._path):
            self._watcher.addPath(self._path)
        if os.path.isdir(self._dir):
            self._watcher.addPath(self._dir)
        self._reload()

    def _on_dir_changed(self, _dir) -> None:
        if self._file_mtime(self._path) != self._mtime_seen:   # OUR file changed
            self._reload()

    def _reload(self, _path=None) -> None:
        """Hand the file to the page. A file that was deleted, or cannot be read just
        now, leaves the page as it is: what it shows is all there is of the document
        here, and it is whole again with the next save."""
        there, trouble = None, ""
        try:
            there = read_lines(self._path) if self._path else None
        except (OSError, ValueError):    # held by another program, or no text
            report(log, "document read", key=self._path or "")
            trouble = "⚠ cannot be read (see the log)"
        if there is None and self._loaded:
            trouble = trouble or "deleted"
        else:
            self.bridge.set_doc(self._path or "", there[0] if there else "", self._dir or "")
            self._loaded = there is not None
        self._mtime_seen = self._file_mtime(self._path)
        if trouble != self._trouble:
            self._trouble = trouble
            self._show_title()
        # re-arm watches — an atomic save drops the file watch (the dir watch persists)
        if (self._path and os.path.exists(self._path)
                and self._path not in self._watcher.files()):
            self._watcher.addPath(self._path)
        if (self._dir and os.path.isdir(self._dir)
                and self._dir not in self._watcher.directories()):
            self._watcher.addPath(self._dir)

    def _on_image_missing(self, src: str) -> None:
        """The page could not load a relative image: tell the app (which syncs a hub
        project, so a plot made on another machine arrives — DESIGN §8.2)."""
        if self.services.asset_missing is None:
            return
        try:
            self.services.asset_missing(src)
        except Exception:                        # noqa: BLE001 — a hook must not break the view
            report(log, "asset-missing hook", key=src)

    def assets_changed(self) -> None:
        """Project files changed on disk (a sync pulled them): the page reloads its
        local images, so a plot that was a broken picture a moment ago appears."""
        self.bridge.assetsChanged.emit()

    def _on_save(self, key: str, base: str, text: str, joined: bool) -> "str | None":
        """The editor saved ``text`` as the doc ``key`` it holds: ``_write``, into the
        file of THAT doc. It need not be the open one: the final text of a session the
        switch ended, or edits from the autosave debounce, reach Qt after ``open``
        moved on. A key this view never showed is refused (logged), so editor text
        never lands in a file the editor did not hold; no key (the editor held no
        document: nothing was open) is dropped, as before."""
        if key in self._shown:
            return self._write(self._shown[key], base, text, joined)
        if key:
            log.warning("document save refused: %r is not a document this view "
                        "showed", key)
        return text                              # (nothing to try again)

    def moved(self, old: str, new: str) -> None:
        """The document ``old`` is called ``new`` now. If it is open here it stays open,
        and what was typed in the last moment, which the page still saves under the old
        name, goes into the file with the new one."""
        old, new = os.path.abspath(old), os.path.abspath(new)
        self._shown.update({k: new for k, now in self._shown.items() if now == old})
        if self._path == old:
            self.open(new)

    def _write(self, target: str, base: str, text: str, joined: bool) -> "str | None":
        """Persist the in-app editor's text (the file stays truth) to ``target``, the
        open doc or one this view showed before, with what came into the file since
        ``base`` (``docwrite.save_text``). Returns what the file holds now, None if it
        could not be saved: then the next save of this doc is made from the same base,
        though the page goes on from the text that did not get there. (Unless it does not:
        another document was open in between, and the page has read the file anew.) For the
        open doc, records our own mtime so the watcher doesn't treat our save as an
        external change.

        A failed save is reported to the log (rate-limited, per path) and shown in
        the header, which reads "⚠ <name> — NOT saved" until a save succeeds. A
        failed late save of the PREVIOUS doc is named as that doc in the header
        (after the open doc's name) until the next doc is opened — it never marks
        the open doc unsaved. A failing post-save hook (``services.saved``) is
        reported; the save stands."""
        current = target == self._path
        failed, *before = self._made_from.pop(target, (None,))
        if failed == base:
            base, joined = before
        try:
            now, gave_way = save_text(target, base, text, joined)
            if gave_way:
                log.warning("%s: the same lines were changed in the file and in the editor; "
                            "the file's version is kept as %s", target, gave_way)
            if current:
                self._gave_way = gave_way or self._gave_way
                self._loaded, self._trouble = True, ""
                self._mtime_seen = self._file_mtime(target)
                if target not in self._watcher.files():
                    self._watcher.addPath(target)
                if (self._dir and os.path.isdir(self._dir)
                        and self._dir not in self._watcher.directories()):
                    self._watcher.addPath(self._dir)
            if self.services.saved is not None:        # e.g. schedule a debounced git commit
                try:
                    self.services.saved()
                except Exception:                # noqa: BLE001 — the save itself stands
                    report(log, "post-save hook", key=target)
        except Exception:                        # noqa: BLE001 — reported + shown in the header
            report(log, "document save", key=target)
            self._made_from[target] = text, base, joined
            if current:
                self._save_failed = True
            else:                                # a late save of the doc shown before
                self._prev_failed = os.path.basename(target)
            self._show_title()
            return None
        if current:                              # saved again: clear the header warning
            self._save_failed = False
        elif self._prev_failed == os.path.basename(target):
            self._prev_failed = ""               # a later save of it went through
        self._show_title()
        return now

    def _show_title(self) -> None:
        """The header: the open doc's name, flagged when its last save failed or its
        file is gone, where the file's version went when both had changed the same
        lines, and a failed late save of the previous doc named as such."""
        name = os.path.basename(self._path or "")
        text = f"⚠ {name} — NOT saved (see the log)" if self._save_failed else (
            f"{name} — {self._trouble}" if self._trouble else name)
        if self._gave_way:
            text += "   ·   ⚠ another version is in conflicts/"
        self._title.setToolTip(self._gave_way and (
            "The same lines were changed here and in the file. Yours are in the document. "
            f"The other version is kept:\n{self._gave_way}"))
        if self._prev_failed:
            text += (f"   ·   ⚠ {self._prev_failed} (previous doc) — NOT saved "
                     "(see the log)")
        self._title.setText(text)

    def _open_picker(self) -> None:
        start = self._dir or os.getcwd()
        path, _ = QFileDialog.getOpenFileName(
            self, "Open document", start,
            "Markdown (*.md *.markdown *.txt);;All files (*)")
        if path:
            self.open(path)

    def _open_link(self, href: str) -> None:
        """Follow a link clicked in the preview (the page itself never navigates):
        http/https/mailto open in the system handler; a RELATIVE link to an existing
        .md/.markdown/.txt (percent-decoded, resolved against the doc's folder) opens
        in THIS view; any other existing local target — a relative non-document, or
        an absolute local path ('/…' or '\\…', even to a .md) — only has its folder
        revealed: it is never opened in the view, nor executed. Every other scheme
        (javascript:, data:, vbscript:, file:, …), a host, a decoded path with a
        drive or UNC prefix in either slash style ('c:/…', '\\\\host\\share',
        '//host/share', '\\\\?\\…'; judged with ntpath, so the rule is the same on
        every platform), or a missing target is ignored, with a status line. The
        drive/UNC refusal comes BEFORE any filesystem call: on Windows even probing
        a UNC path contacts that host (an NTLM leak), and following it would open,
        or autosave to, a share.

        While collaborating, a document link is NOT followed in place: it would end
        the live session under the user's hands (a status line says to stop first).
        Saves name their doc, so ending it could not write into the linked file.
        (The JS saves pending solo edits before it asks.)"""
        url = QUrl(href)
        scheme = url.scheme().lower()
        if scheme in ("http", "https", "mailto"):
            QDesktopServices.openUrl(url)
            return
        path = url.path(QUrl.ComponentFormattingOption.FullyDecoded)
        if not (scheme or url.host() or path):
            return                                   # a bare #anchor / ?query
        if scheme or url.host() or not self._dir or ntpath.splitdrive(path)[0]:
            self.bridge.linkStatus.emit(f"link not opened: {href}")
            return                                   # no filesystem probe at all
        relative = not path.startswith(("/", "\\"))
        target = os.path.normpath(os.path.join(self._dir, path))
        if (relative and os.path.isfile(target)
                and target.lower().endswith(_DOC_EXTS)):
            if self._collab_on:
                self.bridge.linkStatus.emit(
                    f"stop collaborating to open {path} here")
            else:
                self.open(target)
        elif os.path.exists(target):
            folder = target if os.path.isdir(target) else os.path.dirname(target)
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
            self.bridge.linkStatus.emit(f"showing the folder of {path}")
        else:
            self.bridge.linkStatus.emit(f"link target not found: {path}")

    def _pop_out(self) -> None:
        """Open this document in its OWN top-level window — a standalone DocView on
        the same file. The file stays truth, so the two views reconcile through it
        (edit in one → the watcher re-renders the other)."""
        if not self._path:
            return
        win = DocView(self.services, parent=self.window())
        win.setWindowFlag(Qt.Window, True)              # owned, but its own OS window
        win.setAttribute(Qt.WA_DeleteOnClose, True)
        win.setWindowTitle(f"{os.path.basename(self._path)} — ferroDAC")
        win.resize(860, 640)
        win.open(self._path)
        # If this view is collaborating, the pop-out joins the SAME live session (as a
        # local peer) instead of being a solo view that just fights over the file.
        if self._collab is not None and self._doc_id:
            win.set_collab_target(self._collab, self._doc_id)
            if self._collab_on:
                win.start_collab()
        win.show()
        win.raise_()

    def closeEvent(self, event):  # noqa: N802
        if self.isWindow():       # a closed pop-out leaves the room (locally; hub iff last)
            self.let_go()
        else:
            self._stop_collab()
        super().closeEvent(event)

    def let_go(self) -> None:
        """Nobody looks at this view any more (its window is closed, its panel removed).
        It goes as soon as the page has saved what was typed in the last moment."""
        self._stop_collab()
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.hide()
        self.setParent(None)
        self.finish(self.deleteLater)

    def finish(self, done: Callable, patience: float = 1.0) -> None:
        """Have the page save what still waits for a pause in the typing, and call
        ``done()`` when it is in the file, or after ``patience`` seconds."""
        sent = [None if self._js_ready else 0]            # how many saves the page has sent
        until = time.monotonic() + patience
        look = QTimer(self)

        def looked() -> None:              # (the saves come another way than the number)
            if (sent[0] is not None and self.bridge.saved >= sent[0]
                    or time.monotonic() > until):
                look.stop()
                done()
        look.timeout.connect(looked)
        look.start(5)
        if self._js_ready:
            self.view.page().runJavaScript(
                "window.__ferrodac ? window.__ferrodac.finish() : 0",
                lambda n: sent.__setitem__(0, int(n or 0)))

    def _edit_external(self) -> None:
        if not self._path:
            return
        if self.services.edit is not None:                   # host override (status msgs)
            self.services.edit(self._path)
        else:
            launch_external_editor(self._path)          # built-in default

    def _configure_external(self) -> None:
        if self.services.configure is not None:
            self.services.configure()
        else:
            configure_editor_command(self)

    # -- collaboration -------------------------------------------------------
    def set_collab_target(self, controller, doc_id) -> None:
        """Declare which hub + doc_id this view COULD collaborate on (or (None, None)
        when none). Shows/hides the Collaborate toggle; leaves any live session whose
        target just went away (disconnected, switched to a non-hub doc, …)."""
        if self._collab_on and (controller is not self._collab or doc_id != self._doc_id):
            self._stop_collab()
        self._collab = controller
        self._doc_id = doc_id
        available = controller is not None and bool(doc_id)
        self._collab_btn.setVisible(available)
        if not available and self._collab_on:
            self._stop_collab()

    def _on_collab_toggled(self, checked: bool) -> None:
        if checked:
            self.start_collab()
        else:
            self._stop_collab()

    def _on_js_ready(self) -> None:
        self._js_ready = True
        self._push_recordings()               # seed the /rec macro's cache
        self._push_processors()               # …and /proc's
        self._push_cameras()                  # …and /cam's (cameras)
        self._push_media()                    # …and /cam's existing photos/clips
        if self._pending_collab:              # a pop-out asked to collab before JS was up
            self._pending_collab = False
            self._start_collab()

    # -- editor macros (/rec): list recordings + export one on demand --------
    def set_macros(self, on_list_recordings, on_export_recording,
                   on_list_recording_exports=None, on_list_processors=None,
                   on_processor_source=None, on_device_table=None,
                   on_run_meta=None, on_list_cameras=None,
                   on_camera_shot=None, on_list_media=None) -> None:
        """Wire the editor macros to the app's services (used by doc panels created via
        the Add menu or a layout, which can't get the callbacks at construction)."""
        self.services.list_recordings = on_list_recordings
        self.services.export_recording = on_export_recording
        self.services.list_recording_exports = on_list_recording_exports
        self.services.list_processors = on_list_processors
        self.services.processor_source = on_processor_source
        self.services.device_table = on_device_table
        self.services.run_meta = on_run_meta
        if on_list_cameras is not None:
            self.services.list_cameras = on_list_cameras
        if on_camera_shot is not None:
            self.services.camera_shot = on_camera_shot
        if on_list_media is not None:
            self.services.list_media = on_list_media
        if self._js_ready:                    # warm the caches if the page is already up
            self._push_recordings()
            self._push_processors()
            self._push_cameras()
            self._push_media()

    def _push_recordings(self) -> None:
        if self.services.list_recordings is None:
            return
        import json
        try:
            recs = self.services.list_recordings() or []
        except Exception:                     # noqa: BLE001
            recs = []
        self.bridge.recordingsAvailable.emit(json.dumps(recs))

    def _push_processors(self) -> None:
        if self.services.list_processors is None:
            return
        import json
        try:
            procs = self.services.list_processors() or []
        except Exception:                     # noqa: BLE001
            procs = []
        self.bridge.processorsAvailable.emit(json.dumps(procs))

    def _send_device_table(self) -> None:
        md = ""
        if self.services.device_table is not None:
            try:
                md = self.services.device_table() or ""
            except Exception:                 # noqa: BLE001
                md = ""
        self.bridge.deviceTable.emit(md)

    def _send_run_meta(self) -> None:
        md = ""
        if self.services.run_meta is not None:
            try:
                md = self.services.run_meta() or ""
            except Exception:                 # noqa: BLE001
                md = ""
        self.bridge.runMeta.emit(md)

    # -- save to PDF: render the live preview to a print-friendly PDF ---------
    def _export_pdf(self) -> None:
        """Ask for a destination, then print the rendered document. The page's
        `@media print` rules drop the chrome and lay it out light, so the PDF is a
        clean report of exactly what the preview shows."""
        from qtpy.QtWidgets import QFileDialog
        if self._path:
            default = os.path.splitext(self._path)[0] + ".pdf"
        else:
            default = os.path.join(os.path.expanduser("~"), "document.pdf")
        path, _ = QFileDialog.getSaveFileName(self, "Save as PDF", default,
                                              "PDF document (*.pdf)")
        if not path:
            self.bridge.pdfExported.emit("")              # cancelled → clear status
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
        self.print_pdf(path)

    def print_pdf(self, path: str) -> None:
        """Render the current preview to `path` (async; result via `pdfExported`)."""
        self._pdf_path = path
        self.bridge.pdfExported.emit("saving PDF…")
        try:
            self.view.page().printToPdf(path)             # → pdfPrintingFinished
        except Exception as e:                            # noqa: BLE001
            self.bridge.pdfExported.emit(f"PDF failed: {e}")

    def _on_pdf_finished(self, path: str, ok: bool) -> None:
        name = os.path.basename(path or getattr(self, "_pdf_path", "") or "PDF")
        self.bridge.pdfExported.emit(f"saved {name}" if ok else "PDF export failed")

    def _push_cameras(self) -> None:
        try:
            cams = self.services.list_cameras() or []
        except Exception:                     # noqa: BLE001
            cams = []
        self.bridge.camerasAvailable.emit(json.dumps(cams))

    def _push_media(self) -> None:
        """/cam: EXISTING project photos/clips to embed, with paths RELATIVE to the
        open doc (portable in-repo links) — the app hands us {name, abspath, kind}."""
        try:
            items = self.services.list_media() or []
        except Exception:                     # noqa: BLE001
            items = []
        base = self._dir or os.getcwd()
        out = []
        for m in items:
            ap = m.get("abspath")
            if not ap:
                continue
            try:
                rel = os.path.relpath(ap, base)
            except Exception:                 # noqa: BLE001 — e.g. different drive (Windows)
                rel = ap
            out.append({"name": m.get("name") or os.path.basename(ap),
                        "relpath": rel.replace(os.sep, "/"),
                        "kind": m.get("kind", "photo")})
        self.bridge.mediaAvailable.emit(json.dumps(out))

    def _send_camera_shot(self, key: str) -> None:
        """/cam picked a camera: snapshot NOW (file lands in media/ + a media tag
        like the toolbar 📷) and hand JS the doc-relative path to embed."""
        try:
            res = self.services.camera_shot(key)
        except Exception as exc:              # noqa: BLE001 — surface, never crash JS
            res = {"error": str(exc)}
        if not isinstance(res, dict) or not res.get("abspath"):
            err = (res or {}).get("error", "no snapshot") if isinstance(res, dict)                 else "no snapshot"
            self.bridge.camShot.emit(json.dumps({"error": err}))
            return
        rel = os.path.relpath(res["abspath"], self._dir or os.getcwd())
        self.bridge.camShot.emit(json.dumps(
            {"name": res.get("name") or os.path.basename(res["abspath"]),
             "relpath": rel.replace(os.sep, "/")}))

    def _send_processor_source(self, kind: str) -> None:
        src, paper = "", None
        if self.services.processor_source is not None:
            try:
                res = self.services.processor_source(kind)
            except Exception:                 # noqa: BLE001
                res = None
            if isinstance(res, dict):         # {source, whitepaper-abspath}
                src, paper = res.get("source") or "", res.get("whitepaper")
            else:
                src = res or ""
        rel = ""
        if paper:                             # path relative to the open doc (portable)
            try:
                rel = os.path.relpath(paper, self._dir or os.getcwd()).replace(os.sep, "/")
            except Exception:                 # noqa: BLE001
                rel = ""
        self.bridge.processorSource.emit(kind, src, rel)

    def _emit_files(self, signal, rec_id: str, raw) -> None:
        """Hand the JS a recording's files with paths RELATIVE to the open doc
        (portable in-repo links)."""
        import json
        files = []
        base = self._dir or os.getcwd()
        for f in (raw or []):
            ap = f.get("abspath")
            if not ap:
                continue
            try:
                rel = os.path.relpath(ap, base)
            except Exception:                 # noqa: BLE001 — e.g. different drive (Windows)
                rel = ap
            files.append({"name": f.get("name") or os.path.basename(ap),
                          "relpath": rel.replace(os.sep, "/"),
                          "kind": f.get("kind", "plot")})
        signal.emit(rec_id, json.dumps(files))

    def _list_recording_exports(self, rec_id: str) -> None:
        """The recording's ALREADY-exported files (what the macro lists first)."""
        raw = []
        if self.services.list_recording_exports is not None:
            try:
                raw = self.services.list_recording_exports(rec_id) or []
            except Exception:                 # noqa: BLE001
                raw = []
        self._emit_files(self.bridge.recordingExports, rec_id, raw)

    def _export_recording(self, rec_id: str) -> None:
        """Render a FRESH export now (the macro's Export-now option). The service
        renders asynchronously and calls `done(files)` when finished; only then is
        recordingExported emitted (the JS awaits it). A service that is missing or
        raises answers with no files, so the JS never waits forever."""
        answered = []

        def done(files, rid=rec_id):
            if answered:                      # once per request
                return
            answered.append(True)
            try:
                self._emit_files(self.bridge.recordingExported, rid, files or [])
            except RuntimeError:              # the view was closed before it finished
                pass

        if self.services.export_recording is None:
            done([])
            return
        try:
            self.services.export_recording(rec_id, done)
        except Exception:                     # noqa: BLE001
            done([])

    def start_collab(self) -> None:
        """Join the collab session — DEFERRING until the JS bridge handshake completes
        (a freshly popped-out window's page is still loading, and a collabSeed emitted
        before its JS wires up would be lost)."""
        if self._collab is None or not self._doc_id:
            return
        if self._js_ready:
            self._start_collab()
        else:
            self._pending_collab = True

    def _start_collab(self) -> None:
        if self._collab_on or self._collab is None or not self._doc_id:
            return
        self._collab_on = True
        # doc_open joins the hub room (first local view) OR seeds this view from an
        # existing local peer (a 2nd view, e.g. a popped-out window of the same doc).
        self._collab.doc_open(self._doc_id, self.bridge)
        self._collab_btn.setChecked(True)
        self._collab_btn.setText("👥 Collaborating")

    def _stop_collab(self) -> None:
        if self._collab_on and self._collab is not None and self._doc_id:
            self._collab.doc_close(self._doc_id, self.bridge)   # leaves the hub iff last
            self.bridge.collabStopped.emit()       # JS tears down Yjs → back to solo
        self._collab_on = False
        self._collab_btn.setChecked(False)
        self._collab_btn.setText("👥 Collaborate")

    def _collab_send_update(self, update_b64: str, compaction: bool) -> None:
        if self._collab_on and self._collab is not None and self._doc_id:
            self._collab.doc_send_update(self._doc_id, update_b64, compaction,
                                         sender=self.bridge)

    def _collab_send_awareness(self, state_b64: str) -> None:
        if self._collab_on and self._collab is not None and self._doc_id:
            self._collab.doc_send_awareness(self._doc_id, state_b64, sender=self.bridge)

    def _collab_send_snapshot(self, text: str) -> None:
        if self._collab_on and self._collab is not None and self._doc_id:
            self._collab.doc_send_snapshot(self._doc_id, text)

    # -- procedure report blocks: the two bridge calls (DESIGN §18.4) ----------
    @property
    def js_ready(self) -> bool:
        return self._js_ready

    @property
    def collaborating(self) -> bool:
        return self._collab_on

    def current_text(self, callback) -> None:
        """Ask the editor for its CURRENT text (unsaved edits and the live
        collaborative state included); ``callback(text | None | {"notReady": True})``
        on the GUI thread — the dict while collaborating without the room's state
        yet (its document is still empty) or while the editor does not hold the
        open doc yet (a switch in flight), None when the page has no editor."""
        self._editor_call("currentText(%s)" % json.dumps(self._path or ""), callback)

    def apply_text(self, text: str, callback) -> None:
        """Apply ``text`` inside the editor — a minimal-diff Yjs transaction when
        collaborating, else one editor change saved at once — and call
        ``callback(resulting text | None | {"notReady": True})``; not ready (as for
        ``current_text``), the text is left untouched."""
        self._editor_call("applyText(%s, %s)" % (json.dumps(text),
                                                  json.dumps(self._path or "")),
                          callback)

    def _editor_call(self, call: str, callback) -> None:
        """Run ``window.__ferrodac.<call>`` in the page; ``callback`` gets its reply
        as Python: a str, None, or the "not ready" dict. The reply crosses as JSON:
        runJavaScript hands a JS OBJECT to Python as "" — the sentinel would read as
        an empty document. A page that throws or has no editor answers None."""
        def unwrap(raw) -> None:
            try:
                reply = json.loads(raw)["r"] if isinstance(raw, str) else None
            except (ValueError, KeyError, TypeError):
                reply = None
            callback(reply)

        self.view.page().runJavaScript(
            "JSON.stringify({r: window.__ferrodac ? window.__ferrodac.%s : null})"
            % call, unwrap)


def save_open_documents() -> None:
    """The app closes: every view saves what was typed in the last moment, which waits for
    a pause in the typing. Waits for the pages, a second at most."""
    views = [w for w in QApplication.allWidgets() if isinstance(w, DocView) and w.js_ready]
    if not views:
        return
    loop, open_ = QEventLoop(), set(map(id, views))

    def done(view) -> None:
        open_.discard(id(view))
        if not open_:
            loop.quit()
    for v in views:
        v.finish(lambda v=v: done(v))
    QTimer.singleShot(1000, loop.quit)                # (a view can be deleted meanwhile)
    loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)


def _not_ready(reply) -> bool:
    """The editor's "not ready" sentinel (``{notReady: true}``): a collaborating view
    that has not received its initial state yet. It must not be read or written —
    its empty document would merge into the shared CRDT as a second copy."""
    return isinstance(reply, dict) and bool(reply.get("notReady"))


class DocWriteService(QObject):
    """The doc write for procedure report blocks (DESIGN §18.4): GUI thread, ONE
    writer per path (jobs on the same file run one after the other).

    With no DocView open on the file it reads, mutates, writes atomically and
    verifies (``docwrite.write_doc_file``). With a view open (the Docs dock, a
    DocPanel or a popped-out window) the change goes through the EDITOR: the
    view's current text is fetched, mutated and applied back, so the block rides
    the editor's own save (and the CRDT when collaborating) instead of being
    overwritten by the next keystroke's autosave. The file is written ONLY when no
    ready view is open on the path: a view that answers "not ready" (collaborating,
    still waiting for the room's state), does not answer in time or has no editor
    is asked again until ``VIEW_DEADLINE_MS``, and then the job ends NOT_PLACED —
    never with a file write the open editor would overwrite.
    ``on_done(outcome | NOT_PLACED)``; an exception from ``mutate`` goes to
    ``on_error(exc)``; ``cancelled()`` (optional) is asked before reading and before
    applying, and a job its caller gave up on ends NOT_PLACED without writing."""

    REPLY_TIMEOUT_MS = 5000
    RETRY_MS = 250
    VIEW_DEADLINE_MS = 15000

    def __init__(self, parent=None):
        super().__init__(parent)
        self._queues: dict = {}            # normalised path -> deque of jobs
        self._busy: set = set()

    @staticmethod
    def _key(path: str) -> str:
        return os.path.normcase(os.path.abspath(path))

    @staticmethod
    def view_for(path: str):
        """The DocView showing ``path`` whose page is ready (a collaborating one
        first), or None."""
        views = [w for w in QApplication.allWidgets()
                 if isinstance(w, DocView) and w.path and _same_path(w.path, path)
                 and w.js_ready]
        views.sort(key=lambda v: not v.collaborating)
        return views[0] if views else None

    def pending(self) -> int:
        return sum(len(q) for q in self._queues.values()) + len(self._busy)

    def write(self, path: str, mutate, on_done, on_error=None, cancelled=None) -> None:
        key = self._key(path)
        self._queues.setdefault(key, deque()).append(
            (os.path.abspath(path), mutate, on_done, on_error, cancelled))
        self._next(key)

    def _next(self, key: str) -> None:
        if key in self._busy:
            return
        q = self._queues.get(key)
        if not q:
            self._queues.pop(key, None)
            return
        self._busy.add(key)
        path, mutate, on_done, on_error, cancelled = q.popleft()
        state = {"done": False,
                 "deadline": time.monotonic() + self.VIEW_DEADLINE_MS / 1000.0,
                 "cancelled": cancelled or (lambda: False)}

        def finish(result=None, exc=None) -> None:
            if state["done"]:
                return
            state["done"] = True
            self._busy.discard(key)
            try:
                if exc is not None:
                    if on_error is not None:
                        on_error(exc)
                    else:
                        log.warning("doc write on %s failed: %s", path, exc)
                else:
                    on_done(result)
            finally:
                QTimer.singleShot(0, lambda: self._next(key))

        self._attempt(path, mutate, finish, state)

    def _abandoned(self, path: str, finish, state) -> bool:
        """The caller gave up on this job (its run timed out or was cancelled): end
        it without touching the doc."""
        if state["done"]:
            return True
        if state["cancelled"]():
            log.info("doc write on %s abandoned by its caller — not written", path)
            finish(NOT_PLACED)
            return True
        return False

    def _attempt(self, path, mutate, finish, state) -> None:
        if self._abandoned(path, finish, state):
            return
        view = self.view_for(path)
        if view is None:
            self._write_file(path, mutate, finish)
        else:
            self._write_view(view, path, mutate, finish, state)

    def _retry(self, path, mutate, finish, state, why: str) -> None:
        """The open view could not take the change now: ask again shortly, until the
        deadline; then the run says "report not placed" (the file is NOT written
        under an open editor, which would overwrite it with its own text)."""
        if state["done"]:
            return
        if time.monotonic() >= state["deadline"]:
            log.warning("doc write on %s: %s — report not placed", path, why)
            finish(NOT_PLACED)
            return
        QTimer.singleShot(self.RETRY_MS,
                          lambda: self._attempt(path, mutate, finish, state))

    @staticmethod
    def _write_file(path, mutate, finish) -> None:
        try:
            result = write_doc_file(path, mutate)
        except Exception as exc:                          # noqa: BLE001 — to the caller
            finish(exc=exc)
            return
        finish(result)

    def _write_view(self, view, path, mutate, finish, state) -> None:
        phase = {"p": "read"}
        timers: list = []

        def arm(on_timeout) -> None:
            t = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(self.REPLY_TIMEOUT_MS)
            t.timeout.connect(on_timeout)
            t.start()
            timers.append(t)

        def drop_timers() -> None:
            for t in timers:
                t.stop()
                t.deleteLater()
            timers.clear()

        def read_timed_out() -> None:
            drop_timers()
            if state["done"] or phase["p"] != "read":
                return
            phase["p"] = "gone"                # a stalled renderer: ask again (the
            self._retry(path, mutate, finish, state,     # file only once no view is
                        "the editor did not answer")     # open on the path)

        def apply_timed_out() -> None:
            drop_timers()
            if state["done"] or phase["p"] != "apply":
                return
            phase["p"] = "gone"                # applied, but no confirmation
            log.warning("doc write on %s: the editor did not confirm", path)
            finish(NOT_PLACED)

        def applied(result, outcome) -> None:
            if state["done"] or phase["p"] != "apply":
                return
            drop_timers()
            phase["p"] = "gone"
            if _not_ready(result):             # it left / re-joined in between; the
                self._retry(path, mutate, finish, state,     # text was not touched
                            "the collaborating editor is not ready")
                return
            finish(outcome if isinstance(result, str) and placed(result, outcome)
                   else NOT_PLACED)

        def got_text(cur) -> None:
            if state["done"] or phase["p"] != "read":
                return
            drop_timers()
            phase["p"] = "gone"
            if _not_ready(cur):
                self._retry(path, mutate, finish, state,
                            "the collaborating editor did not get the room's state")
                return
            if not isinstance(cur, str):       # no editor on that page (reloading,
                self._retry(path, mutate, finish, state,     # crashed, closing):
                            "the editor is gone")            # again, then the file
                return
            if self._abandoned(path, finish, state):
                return
            try:
                new_text, outcome = mutate(cur)
            except Exception as exc:                      # noqa: BLE001 — to the caller
                finish(exc=exc)
                return
            if getattr(outcome, "action", None) == NOT_PLACED:
                finish(outcome)                # refused by docsection: keep its reason
                return
            if new_text == cur:
                finish(outcome if placed(cur, outcome) else NOT_PLACED)
                return
            phase["p"] = "apply"
            arm(apply_timed_out)
            view.apply_text(new_text, lambda r, oc=outcome: applied(r, oc))

        arm(read_timed_out)
        view.current_text(got_text)
