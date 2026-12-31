"""One ferroDAC bench in its own process, driven line by line (DESIGN §8.5.11, PR 16).

The mixed-fleet harness (``tests/harness/fleet.py``) starts this script once per bench
with the source tree of the version that bench runs: a pinned release (1.4.0, 1.4.1,
1.4.2, extracted from git) or this checkout. Each bench is a machine of its own:

- its data root (store, projects, hub cache, ``working.json``, the arrangement store)
  is ``<bench>/data``; its home, XDG config, QSettings INI, git config and temp dir
  are under ``<bench>`` too, so two benches never share a setting, and a bench that
  is started again (a restart, a rollback to an older version, the upgrade back)
  finds what it left;
- it runs the real ``MainWindow`` of its version, offscreen, on a virtual screen
  (``QT_QPA_PLATFORM`` comes from the harness);
- it shares one hub project with the other benches through a file-backed hub in the
  world folder (``FileHub``: the test suite's project hub, ``_ProjectsHub``, with
  the record on disk so every process sees it) and one bare git repository, the
  project's ``git_remote``, which the real ``ProjectSyncService`` of each version
  syncs.

Protocol: one JSON object per line on stdin (``{"op": ..., **args}``), one JSON
object per line back (``{"ok": true, "result": ...}`` or ``{"ok": false, "error":
traceback}``). The app's own prints go to stderr, never into the protocol.

Only names every version from 1.4.0 on has are used on the app side, so the same
driver runs each one. This file imports nothing from ferroDAC at module level, so
the harness can import it for ``FileHub`` and the constants.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import sys
import time
import traceback
from contextlib import suppress

PID = "f1ee7" + "0" * 27                  # the shared hub project's id (32 chars)
PROJECT_NAME = "Shared bench"


# -- the hub, on disk ---------------------------------------------------------------
class FileHub:
    """The hub's project table for one project, kept in ``<world>/hub`` so benches
    in separate processes share it. Mirrors the suite's ``_ProjectsHub``
    (tests/test_hub_layout_republish.py): a publish is taken when its version is
    higher than the record's (through the real wire conversion), and a taken
    record is queued for every connected bench, the sender included (the
    WatchProjects echo), until that bench's next ``deliver``. A reconnect sends one
    bench the current record (the hub's snapshot). Commands run one at a time, so
    no lock is needed."""

    def __init__(self, world: str):
        self.dir = os.path.join(world, "hub")
        os.makedirs(os.path.join(self.dir, "queue"), exist_ok=True)

    # -- files
    def _path(self, *parts) -> str:
        return os.path.join(self.dir, *parts)

    def _read(self, name, default):
        try:
            with open(self._path(name), encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return default

    def _write(self, name, value) -> None:
        tmp = self._path(name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(value, fh, indent=1)
        os.replace(tmp, self._path(name))

    def _append(self, name, value) -> None:
        with open(self._path(name), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(value) + "\n")

    def _lines(self, name) -> list:
        try:
            with open(self._path(name), encoding="utf-8") as fh:
                return [json.loads(x) for x in fh if x.strip()]
        except FileNotFoundError:
            return []

    # -- the table
    def record(self):
        return self._read("record.json", None)

    def connected(self) -> list:
        return self._read("connected.json", [])

    def set_connected(self, bench: str, on: bool) -> None:
        names = [n for n in self.connected() if n != bench]
        if on:
            names.append(bench)
        self._write("connected.json", sorted(names))

    def published(self, bench: "str | None" = None) -> list:
        """Every publish a bench sent to the hub, taken or not: ``{bench, version,
        taken, record}``."""
        return [p for p in self._lines("published.jsonl")
                if p["taken"] is not None and (bench is None or p["bench"] == bench)]

    def unsent(self, bench: "str | None" = None) -> list:
        """Every publish a bench made while its link was down (not sent, nor held,
        as the client drops it): ``{bench, version, taken: None, record}``."""
        return [p for p in self._lines("published.jsonl")
                if p["taken"] is None and (bench is None or p["bench"] == bench)]

    def drop(self, rec: dict, sender: str) -> None:
        """A publish ``sender`` made with no link: logged, never taken."""
        self._append("published.jsonl", {"bench": sender, "version": int(rec["version"]),
                                         "taken": None, "record": rec})

    def take(self, rec: dict, sender: str = "") -> bool:
        """A record published by ``sender`` ("": put there by the test). ``rec`` is
        already through the wire conversion."""
        cur = self.record()
        taken = cur is None or int(rec["version"]) > int(cur["version"])
        self._append("published.jsonl", {"bench": sender, "version": int(rec["version"]),
                                         "taken": taken, "record": rec})
        if not taken:
            return False
        self._write("record.json", rec)
        for name in self.connected():
            self._append(os.path.join("queue", name + ".jsonl"), rec)
        return True

    def pop(self, bench: str) -> list:
        q = os.path.join("queue", bench + ".jsonl")
        out = self._lines(q)
        try:
            os.remove(self._path(q))
        except FileNotFoundError:
            pass
        return out


def hub_publish(bench, client):
    """``HubClient.publish_project`` of one bench, on the file hub: with the link
    up, the record goes through the real wire conversion to ``bench.hub`` and
    ``client._project_sent`` notes its version, as the real method does (a record
    older than this bench's copy that arrives later is then the echo of this
    publish, not a reason to publish again: ``_apply_project``); with the link
    down it is not sent, nor held, and the hub logs it as unsent. 1.4.0's client
    keeps no ``_project_sent``."""
    def publish(rec):
        if not rec:
            return None
        if not bench.online:
            bench.hub.drop(json.loads(json.dumps(rec)), bench.name)
            return None
        from ferrodac.net import convert
        wire = convert.project_to_proto(rec)
        bench.hub.take(convert.project_from_proto(wire), bench.name)
        sent = getattr(client, "_project_sent", None)
        if isinstance(sent, dict):
            pid = rec.get("id") or ""
            sent[pid] = max(sent.get(pid, 0), int(rec.get("version") or 1))
        return None
    return publish


def records_idle(w, soon: float = 4.0) -> bool:
    """Whether window ``w`` is done with the hub's records: none is being merged, or
    waits for that, and nothing is published within ``soon`` seconds. (The answer to a
    publish may be longer in coming: ``op_deliver`` brings it.) Before 1.5 a record was
    taken in at once."""
    r = getattr(w, "_hub_records", None)
    now = time.monotonic()
    return r is None or not (
        r._running or r._backing_up or r._tell or any(r._may_run(p) for p in r._line)
        or any(p.again is not None and p.again - now < soon
               for p in r._projects.values()))


# -- the bench -------------------------------------------------------------------
def _settle(app, secs: float = 0.0, cond=None, timeout: float = 20.0) -> bool:
    """Run the event loop for ``secs``; with ``cond``, until it holds (or
    ``timeout``). Returns ``cond()`` (True without one)."""
    end = time.monotonic() + (timeout if cond is not None else secs)
    while time.monotonic() < end:
        app.processEvents()
        if cond is not None and cond():
            break
        time.sleep(0.005)
    app.processEvents()
    return True if cond is None else bool(cond())


class Bench:
    def __init__(self, name: str, bench_dir: str, world: str, app):
        self.name = name
        self.dir = bench_dir
        self.data = os.path.join(bench_dir, "data")
        self.world = world
        self.app = app
        self.hub = FileHub(world)
        self.w = None
        self.online = False
        self.messages: list = []            # every status-bar message since start
        self.told = 0                       # how many of them a state has reported
        self.device_requests: list = []     # every request_devices call since start

    # -- helpers
    def _inert(self):
        import types
        return types.SimpleNamespace(request_stop=lambda: None,
                                     join_worker=lambda timeout=None: True)

    def _sync(self):
        return getattr(self.w, "_project_sync", None)

    def _idle(self) -> bool:
        """No git sync of the shared project queued, running, asked for again or
        waiting for its debounce, no git op, and no hub record being merged."""
        if not records_idle(self.w):
            return False
        s = self._sync()
        if s is not None:
            deferred = getattr(s, "deferred", None)          # 1.4.0 has none
            if s.in_flight(PID) or (deferred is not None and deferred(PID)):
                return False
            if PID in getattr(s, "_again", ()):
                return False
            t = getattr(s, "_debounce", {}).get(PID)
            if t is not None and t.isActive():
                return False
        ops = getattr(self.w, "_git_ops", None)
        busy = getattr(ops, "busy", None)
        return not (callable(busy) and busy())

    def settle(self, secs: float = 0.2) -> None:
        """Run the event loop for ``secs``, then until the git work is done and has
        stayed done for a moment (a sync asked for again starts on a later turn)."""
        _settle(self.app, secs)
        end = time.monotonic() + 60.0
        calm = 0
        while calm < 3 and time.monotonic() < end:
            _settle(self.app, cond=self._idle, timeout=30.0)
            _settle(self.app, 0.05)
            calm = calm + 1 if self._idle() else 0

    def project(self):
        return self.w._project_mgr.get(PID)

    def layout_path(self, name: str) -> str:
        return self.project().layout_path(name)

    # -- ops
    def op_start(self, size=(1600, 1000), hub=True, git=True):
        """Build this bench's MainWindow on its data root and show it (a start of
        the app: a saved session restores on the first event-loop turn)."""
        from ferrodac.core.engine import Engine
        from ferrodac.core.manager import DeviceManager
        from ferrodac.core.registry import load_builtin_drivers
        from ferrodac.ui.app import MainWindow
        engine = Engine()
        manager = DeviceManager(load_builtin_drivers(), engine=engine, registry=None)
        self._plug_in_saved(manager)
        w = MainWindow(manager, engine, app_dir=self.data)
        self.w = w
        self.messages = []
        self.told = 0
        self.device_requests = []
        real_request = manager.request_devices

        def request_devices(entries, real=real_request, self=self):
            self.device_requests.append([e.get("uuid") for e in entries or []])
            return real(entries)
        manager.request_devices = request_devices
        w.statusBar().messageChanged.connect(
            lambda m: self.messages.append(m) if m else None)
        if not os.path.exists(os.path.join(self.data, "fleet-started")):
            w.resize(*size)                  # a first start; later ones restore
        w.move(0, 0)
        w.show()
        if not _settle(self.app, cond=lambda: w._autosave_on, timeout=15.0):
            raise RuntimeError("the window did not finish its start")
        with open(os.path.join(self.data, "fleet-started"), "w") as fh:
            fh.write(self.version())
        if hub:
            self._attach_hub(git)
        self.settle(0.2)
        return self.op_state()

    def _instruments_path(self) -> str:
        return os.path.join(self.dir, "fleet-instruments.json")

    def _plug_in_saved(self, manager) -> None:
        """The instruments plugged into this machine (``op_plug_in``) are in every
        session its app writes: ``export_active`` lists them."""
        try:
            with open(self._instruments_path(), encoding="utf-8") as fh:
                entries = json.load(fh)
        except FileNotFoundError:
            return
        manager.export_active = lambda entries=entries: json.loads(json.dumps(entries))

    def op_plug_in(self, entries):
        """Instruments connected to this bench, for good (restarts, other versions
        on this machine): every session and layout file its app rebuilds lists
        ``entries`` as its ``devices``, as ``DeviceManager.export_active`` would
        for a connected instrument. No device runs (no thread, no data): an entry
        names hardware no bench discovers, so a bench that requests it waits for
        it, as for an instrument that is not plugged in there."""
        with open(self._instruments_path(), "w", encoding="utf-8") as fh:
            json.dump(entries, fh)
        self._plug_in_saved(self.w.manager)
        return True

    def _attach_hub(self, git: bool) -> None:
        w = self.w
        w.hub._viewer = self._inert()        # the hub looks connected
        w.hub.publish_project = hub_publish(self, w.hub)
        s = self._sync()
        if s is not None and git:
            s._allow_local = True            # the world's bare repo is a local path
            type(s).TOUCH_COOLDOWN_S = 0.0
            type(s).COMMIT_DEBOUNCE_MS = 50
            type(s).SPREAD_S = 0.0           # (1.5.0: nobody else syncs at this moment, and
            type(s).RECORD_WAIT_S = 0.05     # the hub's answer comes with the next deliver)
        with suppress(ImportError):          # (1.5.0: so it answers a record at once, too)
            from ferrodac.core.recordstate import ProjectRecords
            ProjectRecords.ANSWER = (0.05, 0.1)
        self.online = True
        self.hub.set_connected(self.name, True)
        if s is not None and git:
            s.set_connected(True)
        self.op_reconnect()

    def op_reconnect(self):
        """The hub link comes (back) up: the hub sends its current record."""
        self.online = True
        self.hub.set_connected(self.name, True)
        self.hub.pop(self.name)              # the snapshot supersedes what was queued
        rec = self.hub.record()
        records = getattr(self.w, "_hub_records", None)
        if records is not None:
            records.linked(True)
        if rec is not None:
            self.w.hub._on_project_gui(json.loads(json.dumps(rec)))
        self.settle(0.2)
        return self.op_state()

    def op_attach(self):
        """A bench that was started without a link (``hub=False``) gets one."""
        self._attach_hub(git=True)
        self.settle(0.2)
        return self.op_state()

    def op_offline(self):
        """The hub link drops: publishes are not sent (the hub logs them as unsent),
        nothing is delivered, and what the client noted as sent goes with the link
        (``HubClient.disconnect`` clears ``_project_sent``)."""
        self.online = False
        self.hub.set_connected(self.name, False)
        sent = getattr(self.w.hub, "_project_sent", None)
        if isinstance(sent, dict):
            sent.clear()
        records = getattr(self.w, "_hub_records", None)
        if records is not None:
            records.linked(False)
        s = self._sync()
        if s is not None:
            s.set_connected(False)
        return True

    def op_online(self):
        s = self._sync()
        if s is not None:
            s.set_connected(True)
        return self.op_reconnect()

    def op_deliver(self):
        """Every record the hub took since this bench's last delivery, in order,
        each once the git sync the one before started has finished. (Applied while
        that sync merges, a record's files made git refuse the merge in 1.4.1 to
        1.4.5: the sync gave up and backed off for five minutes, seen in a round of
        the alternation; the harness keeps its rounds deterministic.)"""
        n = 0
        for rec in self.hub.pop(self.name):
            self.w.hub._on_project_gui(json.loads(json.dumps(rec)))
            n += 1
            self.settle(0.05)
        self.settle(0.2)
        return n

    def op_deliver_during_sync(self, gap=0.05):
        """The race ``op_deliver`` keeps out of the alternation (DESIGN §8.5.18):
        one git sync of the shared project is started, and every record the hub
        took since this bench's last delivery is applied while it runs, ``gap``
        seconds apart, as a real hub delivers them whatever git is doing. Returns
        whether the sync started, how many records were applied and how many of
        them while it was still running, and the sync's error ("" when it
        succeeded)."""
        s = self._sync()
        _settle(self.app, cond=self._idle, timeout=30.0)
        started = s.sync(PID, "fleet")
        applied = during = 0
        for rec in self.hub.pop(self.name):
            during += bool(s.in_flight(PID))
            self.w.hub._on_project_gui(json.loads(json.dumps(rec)))
            applied += 1
            _settle(self.app, gap)
        self.settle(0.2)
        last_error = getattr(s, "last_error", None)          # 1.4.0 has none
        return {"started": bool(started), "applied": applied, "during": during,
                "error": last_error(PID) if last_error is not None else ""}

    def op_switch(self, pid=PID):
        self.w._switch_project(pid)
        self.settle(0.3)
        return self.op_state()

    def op_switch_away(self):
        """Open this bench's home project (any project but the shared one)."""
        other = [q.id for q in self.w._project_mgr.projects() if q.id != PID]
        self.w._switch_project(other[0])
        self.settle(0.2)
        return other[0]

    def op_reopen(self):
        """Away to another project and back: the shared project's reopen."""
        self.op_switch_away()
        return self.op_switch(PID)

    def op_rename(self, panel, title):
        """A content edit: a panel's title, as its ⚙ dialog sets it."""
        d = self.w.dashboard
        d.panel(panel).title = title
        d._emit_ports()
        return True

    def op_add_panel(self, kind, title=None, group=None):
        pid = self.w.dashboard.add_panel(kind, title=title, group=group)
        self.w.dashboard._emit_ports()
        _settle(self.app, 0.05)
        return pid

    def op_autosave(self):
        """What the 1.5 s debounce runs (run now, so the test decides when)."""
        w = self.w
        w._autosave_timer.stop()
        w._do_autosave()
        w._autosave_timer.stop()
        self.settle(0.1)
        return True

    def op_wait_autosave(self, timeout=10.0):
        """Let the pending debounced saves fire by themselves: the autosave, and on a
        version with the arrangement engine the save a gesture schedules."""
        w = self.w
        timers = [t for t in (getattr(w, "_autosave_timer", None),
                              getattr(w, "_arrangement_timer", None)) if t is not None]
        _settle(self.app, 0.05)
        ok = _settle(self.app, cond=lambda: not any(t.isActive() for t in timers),
                     timeout=timeout)
        self.settle(0.1)
        return ok

    def op_sync(self):
        """One git sync of the shared project with its remote, to the end."""
        s = self._sync()
        if s is None:
            return {"ok": False, "error": "no sync service"}
        last_error = getattr(s, "last_error", None)          # 1.4.0 has none
        if last_error is not None:
            _settle(self.app, cond=self._idle, timeout=30.0)
            started = s.sync(PID, "fleet")
            self.settle(0.1)
            return {"started": bool(started), "error": last_error(PID)}
        # 1.4.0 gives up when a file is written while it merges, and then leaves the
        # project alone for five minutes. So a sync of its own that failed a moment ago
        # is no reason not to start this one, and it may take a second try.
        for _ in range(3):
            _settle(self.app, cond=self._idle, timeout=30.0)
            s._fail_until.pop(PID, None)
            started = s.sync(PID, "fleet")
            self.settle(0.1)
            if started and PID not in s._fail_until:
                break
        return {"started": bool(started),
                "error": "failed three times" if PID in s._fail_until else ""}

    def op_add_layout(self, name):
        """File ▸ Add Layout… with ``name`` typed into its dialog."""
        from qtpy import QtWidgets
        real_get, real_q = QtWidgets.QInputDialog.getText, QtWidgets.QMessageBox.question
        QtWidgets.QInputDialog.getText = staticmethod(lambda *a, **k: (name, True))
        QtWidgets.QMessageBox.question = staticmethod(
            lambda *a, **k: QtWidgets.QMessageBox.StandardButton.Yes)
        try:
            self.w._on_add_layout()
        finally:
            QtWidgets.QInputDialog.getText = real_get
            QtWidgets.QMessageBox.question = real_q
        self.settle(0.3)
        return self.op_state()

    def op_open_layout(self, name=None, path=None):
        """File ▸ Open Layout of ``layouts/<name>.json`` (or ``path``)."""
        self.w._open_layout(path or self.layout_path(name))
        self.settle(0.3)
        return self.op_state()

    def op_resize(self, size):
        self.w.resize(*size)
        _settle(self.app, 0.2)
        return [self.w.width(), self.w.height()]

    def op_drag(self, panel, dx=0, dy=0, edge="right", group=None):
        """A real mouse drag of the separator on ``edge`` of ``panel``'s dock (in
        the workspace, or in group box ``group``), sent through the window like a
        real click. Returns the docks' geometry after it, and Qt's state of the
        workspace and the group boxes before and after it (``session``, as in a
        state), so a test can check that the drag moved what it meant to move."""
        from qtpy.QtCore import QPoint, Qt
        from qtpy.QtTest import QTest
        w = self.w
        d = w.dashboard
        area = d.panel(group).area if group else w.workspace
        before = self._session()
        dock = self._dock_of(area, panel)
        g = dock.geometry()
        x, y = {"right": (g.x() + g.width() + 2, g.y() + g.height() // 2),
                "bottom": (g.x() + g.width() // 2, g.y() + g.height() + 2)}[edge]
        win = w.windowHandle()
        p = area.mapTo(w, QPoint(x, y))
        QTest.mousePress(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p)
        for i in range(1, 7):
            QTest.mouseMove(win, QPoint(p.x() + dx * i // 6, p.y() + dy * i // 6))
            _settle(self.app, 0.02)
        QTest.mouseRelease(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                           QPoint(p.x() + dx, p.y() + dy))
        arranger = getattr(w, "_arranger", None)
        if arranger is not None:
            _settle(self.app, cond=lambda: not arranger.busy, timeout=5.0)
        _settle(self.app, 0.1)
        return {"geometry": self._geometry(area), "before": before,
                "after": self._session()}

    def _workspace_blob(self) -> str:
        return base64.b64encode(bytes(self.w.workspace.saveState())).decode("ascii")

    def _session(self) -> dict:
        """Qt's own state of the workspace and the exported layout (each group box's
        state in its panel's ``state["dock"]``): what ``fleet.shown`` decodes."""
        return {"dock": {"workspace": self._workspace_blob()},
                "layout": self.w.dashboard.export_layout()}

    def _dock_of(self, area, pid):
        docks = getattr(area, "_docks", {})
        for panel, dock in docks.items():
            if getattr(panel, "panel_id", None) == pid:
                return dock
        raise KeyError(pid)

    def _geometry(self, area) -> dict:
        return {getattr(p, "panel_id", "?"): list(d.geometry().getRect())
                for p, d in getattr(area, "_docks", {}).items() if d.isVisible()}

    def op_screenshot(self, path):
        """The window as it is painted now, saved as a PNG."""
        _settle(self.app, 0.1)
        return bool(self.w.grab().save(path))

    def op_close(self):
        """Quit the app: its close (the last autosave), then the window is gone."""
        w = self.w
        w.close()
        _settle(self.app, 0.1)
        try:
            w.manager.stop()
        except Exception:                    # noqa: BLE001 — disposal is best-effort
            logging.getLogger("fleet").warning("device manager stop", exc_info=True)
        w.deleteLater()
        from qtpy.QtCore import QCoreApplication, QEvent
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.w = None
        self.hub.set_connected(self.name, False)
        return True

    def op_py(self, code):
        """Test-side introspection: run ``code`` with ``w``, ``bench``, ``PID`` in
        scope; it sets ``result``."""
        scope = {"w": self.w, "bench": self, "PID": PID, "result": None,
                 "settle": lambda s=0.2: self.settle(s)}
        exec(compile(code, "<fleet py>", "exec"), scope)       # noqa: S102 — test only
        return scope["result"]

    def version(self) -> str:
        import ferrodac
        return getattr(ferrodac, "__version__", "?")

    def op_state(self):
        """What this bench shows, in terms every version has: the dashboard's
        content, Qt's own state of the workspace and of each group box (decoded
        by the harness), window and workspace sizes, the status bar's messages,
        copies kept aside, and on a version with the arrangement engine, its
        intent and this bench's records."""
        w = self.w
        out = {"version": self.version(), "bench": self.name}
        p = w._project_mgr.active
        out["project"] = getattr(p, "id", None)
        out["layout_path"] = w._active_layout_path
        out["layout"] = (os.path.splitext(os.path.basename(w._active_layout_path))[0]
                         if w._active_layout_path else None)
        try:
            out["session"] = self._session()
        except Exception:                    # noqa: BLE001 — reported in the state
            out["session"] = {"dock": {"workspace": self._workspace_blob()},
                              "layout": None}
            out["export_error"] = traceback.format_exc()
        key = getattr(w, "_layout_content_key", None)       # 1.4.0 has none
        out["content_key"] = key() if key is not None else None
        out["window"] = [w.width(), w.height()]
        out["workspace"] = [w.workspace.width(), w.workspace.height()]
        out["messages"] = self.messages[self.told:]     # since the last state
        out["all_messages"] = list(self.messages)
        self.told = len(self.messages)
        out["status"] = w.statusBar().currentMessage()
        out["kept_aside"] = self.kept_aside()
        arranger = getattr(w, "_arranger", None)
        out["intent"] = arranger.tree() if arranger is not None else None
        store = w._arrangement_store() if hasattr(w, "_arrangement_store") else None
        out["store"] = getattr(store, "data", None) if store is not None else None
        out["online"] = self.online
        out["device_requests"] = list(self.device_requests)
        return out

    def kept_aside(self) -> list:
        """Every copy a bench keeps aside: ``<id>.working-*.json`` beside the
        project folders, and ``*.restore-failed-*`` in a layouts folder."""
        found = []
        for root, _dirs, files in os.walk(self.data):
            for f in files:
                if ".working-" in f and f.endswith(".json"):
                    found.append(os.path.relpath(os.path.join(root, f), self.data))
                elif ".restore-failed-" in f or ".json.corrupt-" in f:
                    found.append(os.path.relpath(os.path.join(root, f), self.data))
        return sorted(found)


# -- the process ---------------------------------------------------------------------
# Real instrument ports are never touched by a bench, as by any test (tests/conftest.py,
# _no_real_serial_ports): the machines the tests run on have instruments plugged in.
_REAL_PORT = re.compile(r"^(/dev/tty(USB|ACM|S|AMA|XRUSB)\d+|/dev/serial/|/dev/cu\.|COM\d+$)",
                        re.IGNORECASE)


def _no_real_serial_ports() -> None:
    """Discovery sees no serial port, and no real instrument port can be opened."""
    try:
        import serial
        import serial.tools.list_ports as list_ports
    except ImportError:                       # no pyserial: nothing to guard
        return
    list_ports.comports = lambda *a, **k: []
    real_open = serial.Serial.open

    def guarded_open(self, *a, **k):
        port = str(getattr(self, "port", "") or "")
        if _REAL_PORT.match(port):
            raise serial.SerialException(
                f"a fleet bench never opens a real instrument port ({port})")
        return real_open(self, *a, **k)
    serial.Serial.open = guarded_open


def _isolate(bench_dir: str) -> None:
    """Before Qt or ferroDAC is imported: this bench's home, config and temp dir."""
    for sub in ("home", "xdg", "settings", "tmp", "data"):
        os.makedirs(os.path.join(bench_dir, sub), exist_ok=True)
    os.environ["HOME"] = os.environ["USERPROFILE"] = os.path.join(bench_dir, "home")
    os.environ["XDG_CONFIG_HOME"] = os.path.join(bench_dir, "xdg")
    os.environ["TMPDIR"] = os.environ["TMP"] = os.environ["TEMP"] = \
        os.path.join(bench_dir, "tmp")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ["QT_API"] = "pyside6"
    gitcfg = os.path.join(bench_dir, "gitconfig")
    if not os.path.exists(gitcfg):
        with open(gitcfg, "w", encoding="utf-8") as fh:
            name = os.path.basename(bench_dir.rstrip(os.sep))
            fh.write(f"[user]\n\tname = bench {name}\n\temail = {name}@bench.invalid\n"
                     "[init]\n\tdefaultBranch = main\n")
    os.environ["GIT_CONFIG_GLOBAL"] = gitcfg
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
    import tempfile
    tempfile.tempdir = os.path.join(bench_dir, "tmp")
    import socket                             # each bench is a machine of its own:
    host = "bench-" + os.path.basename(bench_dir.rstrip(os.sep))   # its host name is
    socket.gethostname = lambda: host         # the bench label a Share is signed with


def main(argv) -> int:
    src, bench_dir, world, name = argv[1:5]
    proto = os.fdopen(os.dup(1), "w", buffering=1, encoding="utf-8")
    os.dup2(2, 1)                             # the app's prints go to stderr
    sys.stdout = sys.stderr
    _isolate(bench_dir)
    _no_real_serial_ports()
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [p for p in sys.path if os.path.abspath(p or ".") != here]
    sys.path[:0] = [src, os.path.join(src, "server", "gen")]
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    import ferrodac
    if not os.path.abspath(ferrodac.__file__).startswith(os.path.abspath(src)):
        raise SystemExit(f"ferrodac came from {ferrodac.__file__}, not {src}")
    from qtpy.QtCore import QSettings
    from qtpy.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([sys.argv[0]])
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                      os.path.join(bench_dir, "settings"))
    try:
        from ferrodac.diagnostics import install_gui_thread_gc
        install_gui_thread_gc()
    except Exception:                         # noqa: BLE001 — as the suite's qapp
        logging.getLogger("fleet").warning("no GUI-thread GC guard", exc_info=True)
    bench = Bench(name, bench_dir, world, app)
    proto.write(json.dumps({"ok": True, "result": {"ready": bench.version(),
                                                   "pid": os.getpid()}}) + "\n")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        cmd = json.loads(line)
        op = cmd.pop("op")
        if op == "quit":
            if bench.w is not None:
                bench.op_close()
            proto.write(json.dumps({"ok": True, "result": True}) + "\n")
            break
        try:
            res = getattr(bench, "op_" + op)(**cmd)
            msg = {"ok": True, "result": res}
        except Exception:                     # noqa: BLE001 — sent to the harness
            msg = {"ok": False, "error": traceback.format_exc()}
        proto.write(json.dumps(msg, default=str) + "\n")
    proto.flush()
    os._exit(0)                               # no Qt teardown at exit: the window is gone


if __name__ == "__main__":
    sys.exit(main(sys.argv))
