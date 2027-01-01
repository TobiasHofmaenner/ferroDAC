"""The record code of released versions as benches of the simulation: their own
ProjectManager, HubProject and HubController, with the network, the clock and git replaced.
Nothing here decides anything, it only hands over.

The sources come from this repository by pinned commit (``tests/harness/fleet.source``), and
are loaded side by side with this version under other package names.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import types

from tests.harness import fleet

from .contents import PID


def load(version: str):
    """(core.projects, ui.hubclient) of a release."""
    name = "ferrodac_v" + version.replace(".", "_")
    if name not in sys.modules:
        root = fleet.source(version) / "ferrodac"
        spec = importlib.util.spec_from_file_location(
            name, root / "__init__.py", submodule_search_locations=[str(root)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return (importlib.import_module(name + ".core.projects"),
            importlib.import_module(name + ".ui.hubclient"))


class Release:
    """What the app of ``version`` does with records. ``publish(rec)`` is its hub link,
    ``commit()`` is called when it commits offline changes before it replaces them."""

    def __init__(self, version, folder, publish, commit):
        from qtpy.QtWidgets import QApplication
        # One for windows, though nothing here shows any: a process has only one, and a test
        # that runs after this one in the same process may want windows.
        self.app = QApplication.instance() or QApplication([])
        self.version, self.folder = version, folder
        self.projects, self.hubclient = load(version)
        self.publish_up, self.commit = publish, commit
        self.path = os.path.join(folder, "cache", PID)
        self.start()

    def start(self) -> None:
        """The app starts: everything it keeps in memory is new."""
        from qtpy.QtCore import QObject, Signal

        class Quiet(QObject):
            changed = Signal()
        self.mgr = self.projects.ProjectManager(os.path.join(self.folder, "reg.json"),
                                                os.path.join(self.folder, "cache"))
        quiet = Quiet()
        self.hub = self.hubclient.HubController(quiet, quiet, quiet)
        if hasattr(self.hub, "_refusal_timer"):
            self.hub._refusal_timer.stop()
        more = {} if self.version == "1.4.0" else {
            "keep_offline": lambda path, done: (self.commit(), done(True))}
        self.hub.set_projects(self.mgr, lambda *a: None, **more)

    def link(self, up: bool) -> None:
        self.hub._projsync = types.SimpleNamespace(publish=self.publish_up) if up else None
        if up:
            return
        if self.version == "1.4.0":
            self.mgr.clear_hub()
        else:
            self.hub._project_sent.clear()
            self.hub._held.clear()
            self.mgr.set_hub_offline()

    def deliver(self, rec: dict) -> None:
        self.hub._on_project_gui(json.loads(json.dumps(rec)))

    @property
    def project(self):
        return self.mgr.get(PID)

    def republish(self) -> None:
        """MainWindow._republish_if_hub."""
        p = self.project
        if p is None or not getattr(p, "is_hub", False):
            return
        rec = p.bump() if self.version == "1.4.0" else self.mgr.bump_hub(p)
        if rec:
            self.hub.publish_project(rec)

    def reread(self) -> None:
        """After a sync that brought project.json."""
        if self.version != "1.4.0":
            self.mgr.reread_meta(PID)

    # -- the files
    def files(self) -> dict:
        layouts = os.path.join(self.path, "layouts")
        found = os.listdir(layouts) if os.path.isdir(layouts) else ()
        out = {}
        for rel in ("project.json", "sources.json", "source_names.json",
                    *(f"layouts/{n}" for n in sorted(found) if n.endswith(".json"))):
            try:
                with open(os.path.join(self.path, rel), "rb") as fh:
                    out[rel] = fh.read()
            except FileNotFoundError:
                pass
        return out

    def put(self, files: dict) -> None:
        have = self.files()
        for rel in have.keys() - files.keys():
            os.remove(os.path.join(self.path, rel))
        for rel, raw in files.items():
            if have.get(rel) != raw:
                path = os.path.join(self.path, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as fh:
                    fh.write(raw)
