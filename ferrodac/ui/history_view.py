"""Project history + sync — the project's git commits and push/pull (DESIGN §8.2)."""
import time

from qtpy.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout,
                            QInputDialog, QLabel, QListWidget, QMessageBox,
                            QPushButton, QVBoxLayout)

# shown when the exclusive "project-git-sync" lane rejects an op (one already running);
# only without the app's git queue, which waits its turn instead of rejecting
_BUSY = "Busy — another git operation is running."


def _ago(ts: int) -> str:
    if not ts:
        return ""
    d = max(0, int(time.time() - ts))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= n:
            return f"{d // n}{unit} ago"
    return "just now"


class HistoryDialog(QDialog):
    def __init__(self, repo, project_name, parent=None, on_remote_changed=None,
                 author=None, cred=None, git_ops=None, sync_status=None,
                 on_pulled=None, backup=None):
        super().__init__(parent)
        self.repo = repo
        self._on_remote_changed = on_remote_changed   # app: persist URL + share if on hub
        self._on_pulled = on_pulled                   # app: after a pull, read what it
        #                                               changed (project.json) again
        self._author = author                         # (name, email) for commits, or None
        self._cred = cred                             # () -> (user, pass)|None: ephemeral
        #                                               hub git credential for push/pull
        self._git_ops = git_ops                       # app's GitOpQueue: push/pull/
        #                                               checkpoint queue behind its commits
        self._sync_status = sync_status               # () -> one line on the automatic
        #                                               hub sync (ProjectSyncService.describe)
        self._backup = backup                         # where the backup before this
        #                                               version's first merge goes
        #                                               (ProjectSyncService.backup_args)
        self.setWindowTitle(f"History · {project_name}")
        self.resize(620, 480)
        root = QVBoxLayout(self)
        intro = QLabel("Version history of this project's files — reports, layouts, docs, "
                       "exported CSVs, papers. Measurements live in the data store, not here.")
        intro.setWordWrap(True)
        intro.setStyleSheet("color:#8b95a4; font-size:11px;")
        root.addWidget(intro)

        who = (f"Commits as: {author[0]} <{author[1]}>" if author else
               "Commits use this machine's identity — set yours in Project ▸ Git identity…")
        whol = QLabel(who)
        whol.setStyleSheet("color:#6b7686; font-size:11px;")
        whol.setWordWrap(True)
        root.addWidget(whol)

        # remote: push/pull to any git URL (your GitHub/GitLab — auth via your git setup)
        rrow = QHBoxLayout()
        self._remote_lbl = QLabel("")
        self._remote_lbl.setStyleSheet("font-size:11px; color:#c7d0db;")
        self._remote_lbl.setWordWrap(True)
        rrow.addWidget(self._remote_lbl, 1)
        setb = QPushButton("Set remote…")
        setb.clicked.connect(self._set_remote)
        pullb = QPushButton("Pull")
        pullb.clicked.connect(self._pull)
        pushb = QPushButton("Push")
        pushb.clicked.connect(self._push)
        for b in (setb, pullb, pushb):
            rrow.addWidget(b)
        root.addLayout(rrow)

        # the automatic hub sync: on / off and why / failing and why (never silent)
        self._sync_lbl = QLabel("")
        self._sync_lbl.setWordWrap(True)
        self._sync_lbl.setStyleSheet("font-size:11px; color:#c7d0db;")
        self._sync_lbl.setVisible(False)
        root.addWidget(self._sync_lbl)

        self._list = QListWidget()
        self._list.setStyleSheet("font-family: monospace; font-size: 12px;")
        root.addWidget(self._list, 1)

        self._result = QLabel("")
        self._result.setWordWrap(True)
        self._result.setStyleSheet("font-size:11px; color:#8b95a4;")
        root.addWidget(self._result)

        brow = QHBoxLayout()
        cp = QPushButton("Checkpoint now…")
        cp.clicked.connect(self._checkpoint)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh)
        brow.addWidget(cp)
        brow.addStretch(1)
        brow.addWidget(refresh)
        root.addLayout(brow)

        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)
        bb.accepted.connect(self.accept)
        root.addWidget(bb)
        self.refresh()

    def refresh(self):
        self.refresh_sync()
        try:
            url = self.repo.remote_url()
        except OSError:                              # no git (FileNotFoundError)
            url = None
        self._remote_lbl.setText("Remote: unknown — git does not run here" if url is None
                                 else f"Remote: {url}" if url else "Remote: none set")
        self._list.clear()
        hist = self.repo.log(200)
        if not hist:
            self._list.addItem("No history yet — commits appear after recordings, named "
                               "layouts, settled doc edits, or a manual checkpoint.")
            return
        for h in hist:
            self._list.addItem(f"{h['sha'][:8]}   {_ago(h['time']):>9}   {h['message']}")

    def refresh_sync(self):
        """Re-read the automatic sync's line (cheap: no git runs)."""
        text = self._sync_status() if self._sync_status is not None else ""
        try:
            self._sync_lbl.setText(text)
            self._sync_lbl.setVisible(bool(text))
        except RuntimeError:                         # dialog closed
            pass

    def _set_remote(self):
        url, ok = QInputDialog.getText(
            self, "Set remote",
            "Git URL — HTTPS (with a token) or SSH.\nCredentials use your own git setup; "
            "no secrets are stored here.", text=self.repo.remote_url())
        if ok:
            url = url.strip()
            try:
                # a typed remote may be a local/NAS path; option-shaped and
                # '<transport>::' URLs are refused (nothing is changed or shared)
                self.repo.set_remote(url, allow_local=True)
            except ValueError as exc:
                QMessageBox.warning(self, "Invalid remote", str(exc))
                return
            if self._on_remote_changed is not None:   # persist + share via the hub record
                self._on_remote_changed(url)
            self.refresh()

    def _push(self):
        self._sync(lambda repo: repo.push(self._git_cred()), "Pushing…")

    def _pull(self):
        def op(repo):
            # record pending local work first, so the merge starts from a clean tree
            # and `merge --abort` (on a conflict) can't lose uncommitted edits; what is
            # written after that commit, while the pull fetches, joins it (recommit)
            backed_up = ""
            if repo.remote_url():                    # (no remote → pull just says so)
                if self._backup:                     # a pull merges like a sync: it must
                    ok, backed_up = repo.back_up(    # not be the first to do so either
                        **self._backup, author=self._author, message="Before pull")
                    if not ok:
                        return False, f"Not pulled: {backed_up}"
                repo.commit("Before pull", author=self._author)
                if repo.last_error:
                    return False, f"Not pulled: {repo.last_error}"
            ok, msg = repo.pull(self._git_cred(), recommit="Before pull",
                                author=self._author)
            if backed_up:                            # said once, like the sync's line
                msg += f"\nThe project was {backed_up}"
            return ok, msg
        self._sync(op, "Pulling…", after=self._on_pulled)

    def _git_cred(self):
        """The ephemeral hub credential for this project (a provisioned repo has no
        stored token), or None for a native remote (user's own git auth). Fetched
        fresh on the worker via _sync, so it never sits in the dialog."""
        return self._cred() if self._cred is not None else None

    def _sync(self, op, busy, after=None):
        # push/pull hit the network → off the GUI thread (no processEvents freeze).
        # op(repo) runs on a worker: queued on the app's git queue when given (one
        # git at a time per repo), else on the exclusive "project-git-sync" lane.
        # ``after()`` runs on the GUI thread once the op succeeded.
        from .tasks import run_task
        self._result.setText(busy)

        finished = []                               # a callback ran (sync fallback)

        def show(res):
            finished.append(True)
            ok, msg = res
            if ok and after is not None:
                after()                             # first: the dialog may be closed
            try:
                self._result.setText(("✔ " if ok else "✕ ") + (msg or ""))
                self.refresh()
            except RuntimeError:                     # dialog closed
                pass

        def failed(m):
            finished.append(True)
            self._safe_result(f"✕ {m}")

        if self._git_ops is not None:
            self._git_ops.run(self.repo.path, op, title="Syncing project",
                              why=busy.rstrip("… "), on_done=show, on_error=failed)
            return
        task = run_task(lambda ctx: op(self.repo), title="Syncing project",
                        why=busy.rstrip("… "), exclusive="project-git-sync",
                        on_busy="reject", on_done=show, on_error=failed)
        # run_task returns None both when the lane rejected us (busy) and after its
        # synchronous fallback already finished — only the former is "busy"
        if task is None and not finished:
            self._result.setText(_BUSY)

    def _safe_result(self, text):
        try:
            self._result.setText(text)
        except RuntimeError:
            pass

    def _checkpoint(self):
        msg, ok = QInputDialog.getText(self, "Checkpoint", "Describe this checkpoint:",
                                       text="Checkpoint")
        if ok:
            from .tasks import run_task
            finished = []

            def work(repo):
                sha = repo.commit(msg.strip() or "Checkpoint", author=self._author)
                return sha, repo.last_error

            def done(res):
                finished.append(True)
                _sha, err = res
                if err:                              # refused or failed (e.g. mid-merge)
                    self._safe_result(f"✕ Checkpoint not saved: {err}")
                self._safe_refresh()

            def failed(m):
                finished.append(True)
                self._safe_result(f"✕ {m}")

            if self._git_ops is not None:            # queued behind the app's git ops
                self._git_ops.run(self.repo.path, work, title="Saving checkpoint",
                                  why="Committing the project's history",
                                  on_done=done, on_error=failed)
                return
            task = run_task(lambda ctx: work(self.repo), title="Saving checkpoint",
                            why="Committing the project's history",
                            exclusive="project-git-sync", on_busy="reject",
                            on_done=done, on_error=failed)
            if task is None and not finished:        # rejected: the lane is busy
                self._result.setText(_BUSY)

    def _safe_refresh(self):
        try:
            self.refresh()
        except RuntimeError:
            pass
