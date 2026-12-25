"""The shared arrangement on the real MainWindow (DESIGN §8.5.4-§8.5.9, PR 14b).

A layout file of a project with colleagues (a hub project, or one with a git remote)
carries its shared arrangement as a top-level ``arrangement`` key; this bench's own
arrangement of each layout lives in its per-machine store. These tests cover the
write rules (no write without a content change, the read-modify-write and its
failure rules, the wait for a running sync), restores of a key an older bench
dropped, keys of a later format, the Lamport stamp across skewed clocks, renames,
the migration of the real files 1.4.2 wrote, the fresh open, the reopen matrix
(each reopen_choice case x this bench's own arrangement x the file's key), the
catch-up's guards, File ▸ Open, unknown keys and the pre-1.4.3 copy.
"""

import json
import os
import time

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")

from ferrodac.core import arrangement as A  # noqa: E402
from ferrodac.core.projects import json_bytes, put_layout  # noqa: E402

pytestmark = pytest.mark.ui

PID = "h1"
TWO_BENCH = os.path.join(os.path.dirname(__file__), "data", "arrangement_two_bench.json")
LAYOUT = {"panels": [{"id": "chart-1", "kind": "chart", "title": "Pressure"},
                     {"id": "chart-2", "kind": "chart", "title": "Temperature"}],
          "detectors": [], "processors": [], "routes": {}, "default_sink": "chart-1"}


def _t(node):
    return {"format": 1, "areas": {"top": {"size": 1.0, "node": node}}, "groups": {}}


def _h(a, b):
    return {"split": "h", "sizes": [a, b], "items": [{"panel": "chart-1"},
                                                     {"panel": "chart-2"}]}


K0 = _t(_h(0.3, 0.7))                                  # the shared arrangement
K1 = _t({"split": "v", "sizes": [0.5, 0.5],            # a newer Share
         "items": [{"panel": "chart-1"}, {"panel": "chart-2"}]})
L = _t(_h(0.7, 0.3))                                   # this bench's own
OLD = _t(_h(0.5, 0.5))
T0, T1, TOLD = "2026-01-05T10:00:00Z", "2026-12-16T12:00:00Z", "2025-12-15T10:00:00Z"


def _key(tree, at=T0, by="LABOR-1"):
    return {**A.canonical(tree), "shared_by": by, "shared_at": at}


def _file(layout=None, key=None, **extra):
    data = {"version": 1, "devices": [], "layout": json.loads(json.dumps(layout or LAYOUT)),
            "dock": {}}
    data.update(extra)
    if key is not None:
        data["arrangement"] = key
    return data


def _pump(qapp, cond=lambda: False, timeout=0.3):
    deadline = time.time() + timeout
    while time.time() < deadline and not cond():
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


class _Hub:
    """A hub's project table in miniature for one or two benches (as in
    test_shared_layout_binding): a publish is taken when its version is higher; a
    taken record reaches every bench at ``deliver()``."""

    def __init__(self):
        self.record = None
        self.benches = []
        self.published = {}
        self._outbox = []

    def attach(self, w):
        from ferrodac.net import convert
        from tests.test_shared_layout_binding import _inert
        w.hub._viewer = _inert()
        w.hub._intake = None        # A record is in the folder when deliver() returns: the
        #                             way without git. (Else the project went over to the
        #                             worker with its first commit, whenever that was done.)
        self.benches.append(w)
        self.published[w] = []

        def publish(rec, w=w):
            self.published[w].append(rec)
            wire = convert.project_to_proto(rec)
            if self.record is not None and wire.version <= self.record["version"]:
                return False
            self.record = convert.project_from_proto(wire)
            self._outbox.append(self.record)
            return True
        w.hub.publish_project = publish

    def put(self, files, version=None):
        """A colleague's record carrying ``files`` (name -> layout file dict)."""
        v = version or ((self.record or {}).get("version", 0) + 1)
        self.record = {"id": PID, "name": "Shared", "version": v, "deleted": False,
                       "sources": [], "windows": [], "git_remote": "",
                       "layouts": {n: json.dumps(d, indent=2) for n, d in files.items()}}
        self._outbox.append(self.record)
        self.deliver()

    def deliver(self):
        while self._outbox:
            rec = self._outbox.pop(0)
            for w in self.benches:
                w.hub._on_project_gui(json.loads(json.dumps(rec)))


def _bench(qapp, make_window, app_dir, hub=None, size=(780, 740)):
    w = make_window(app_dir=app_dir)
    w.resize(*size)
    w.show()
    assert _pump(qapp, lambda: w._autosave_on, timeout=5.0)
    for d in w._outer_docks():
        if d.objectName() not in ("LogDock", "PlayerDock"):
            d.hide()
    if hub is not None:
        hub.attach(w)
    _pump(qapp, timeout=0.1)
    return w


def _hub_bench(qapp, make_window, tmp_path, files, name="A"):
    hub = _Hub()
    w = _bench(qapp, make_window, tmp_path / name, hub)
    hub.put(files)
    w._switch_project(PID)
    _pump(qapp, timeout=0.2)
    return w, hub, w._project_mgr.get(PID)


def _with_remote(path):
    import subprocess
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin",
                    "https://hub.invalid/project.git"], check=True)


def _git_bench(qapp, make_window, tmp_path, files, name="A", folder="Clone"):
    w = _bench(qapp, make_window, tmp_path / name)
    p = w._project_mgr.track(str(tmp_path / folder), folder)
    _with_remote(p.path)
    os.makedirs(p.layouts_dir, exist_ok=True)
    for n, d in files.items():
        with open(p.layout_path(n), "w", encoding="utf-8") as fh:
            json.dump(d, fh, indent=2)
    w._switch_project(p.id)
    _pump(qapp, timeout=0.2)
    return w, None, p


def _open(qapp, make_window, tmp_path, kind, files, name="A"):
    if kind == "hub":
        return _hub_bench(qapp, make_window, tmp_path, files, name)
    return _git_bench(qapp, make_window, tmp_path, files, name)


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _write(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)


def _shown(w):
    return w._arranger.tree()


def _same(a, b):
    return A.diff(a, b) == []


def _rename(w, title, pid="chart-1"):
    w.dashboard.panel(pid).title = title
    w.dashboard._emit_ports()


def _autosave(w):
    w._autosave_timer.stop()
    w._do_autosave()
    w._autosave_timer.stop()


def _gesture(w, tree):
    """This bench's own arrangement ``tree``, as a gesture leaves it (the intent on
    screen, saved with working.json)."""
    w._arranger.apply(tree)
    w._arranger.first_pass()
    w._write_session(w._project_mgr.active.working_path, working=True)


# -- the write rules (DESIGN §8.5.4, §8.5.7) ------------------------------------------

@pytest.mark.parametrize("kind", ["hub", "git-remote"])
def test_an_older_file_the_import_normalises_is_neither_written_nor_published(
        qapp, make_window, tmp_path, kind):
    """The review's fall-through probe: a layout an older version wrote reads
    differently once imported, but nothing changed here, so its bytes stay and
    nothing is published — in a hub project and in a git-remote one (1.4.2's tail
    wrote it on every autosave there)."""
    old = {"version": 1, "layout": {"panels": [{"id": "chart-1", "kind": "chart",
                                                "title": "Old"}]}}
    w, hub, p = _open(qapp, make_window, tmp_path, kind, {"Main": old})
    raw = json.dumps(old, indent=2).encode("utf-8")        # as it arrived
    published = []
    w._republish_active_if_hub = lambda: published.append(1)
    for _ in range(3):
        w.dashboard._emit_ports()
        _autosave(w)
    assert open(p.layout_path("Main"), "rb").read() == raw and published == []


def test_a_content_change_writes_only_the_content(qapp, make_window, tmp_path):
    """A rename is written as a read-modify-write: the file's arrangement, blobs,
    devices, window and unknown keys stay as they were, and the record goes out."""
    theirs = _file(key=_key(K0), devices=[{"uuid": "theirs", "driver": "fake_psu"}],
                   dock={"geometry": "GEO", "window": "WIN", "workspace": "THEIRS"},
                   panel_order={"chart-1": {"a later version's form": ["a"]}},
                   from_a_later_version={"x": 1})
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": theirs})
    _rename(w, "Pressure (calibrated)")
    _autosave(w)
    on_disk = _read(p.layout_path("Main"))
    assert on_disk["layout"]["panels"][0]["title"] == "Pressure (calibrated)"
    for k in ("devices", "dock", "panel_order", "from_a_later_version", "arrangement"):
        assert on_disk[k] == theirs[k], k
    assert list(on_disk)[-1] == "arrangement"
    sent = json.loads(hub.published[w][-1]["layouts"]["Main"])
    assert sent["arrangement"] == theirs["arrangement"]


def test_a_locked_file_is_not_written_and_the_next_autosave_writes(
        qapp, make_window, tmp_path, monkeypatch):
    """The layout file cannot be read just before its write (a lock by an antivirus,
    backup or sync tool on Windows): nothing is written — its key stays — the
    autosave fails as a failed write does, and the next one writes."""
    import builtins
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    path = p.layout_path("Main")
    raw = open(path, "rb").read()
    real_open = builtins.open
    locked = [True]

    def guarded(file, mode="r", *a, **k):
        if locked[0] and os.path.abspath(str(file)) == os.path.abspath(path) and "r" in mode:
            raise PermissionError(13, "The process cannot access the file", path)
        return real_open(file, mode, *a, **k)
    _rename(w, "Renamed")
    monkeypatch.setattr(builtins, "open", guarded)
    _autosave(w)
    monkeypatch.setattr(builtins, "open", real_open)
    assert open(path, "rb").read() == raw
    assert w.statusBar().currentMessage() == "Layout NOT autosaved — see the log"
    assert hub.published[w] == []
    locked[0] = False
    _autosave(w)
    on_disk = _read(path)
    assert on_disk["layout"]["panels"][0]["title"] == "Renamed"
    assert on_disk["arrangement"] == _key(K0)
    assert len(hub.published[w]) == 1


def test_a_layout_file_that_is_not_json_is_kept_aside_then_written(
        qapp, make_window, tmp_path):
    """A hand edit or a foreign tool left the file unreadable as JSON: its bytes are
    kept aside first, then a content change writes it as a missing one would be —
    the live content, no devices, no window."""
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    path = p.layout_path("Main")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{ not json")
    _rename(w, "Renamed")
    _autosave(w)
    kept = [n for n in os.listdir(p.layouts_dir) if n.startswith("Main.json.restore-failed-")]
    assert len(kept) == 1
    assert open(os.path.join(p.layouts_dir, kept[0]), encoding="utf-8").read() == "{ not json"
    on_disk = _read(path)
    assert on_disk["layout"]["panels"][0]["title"] == "Renamed"
    assert on_disk["devices"] == [] and "geometry" not in on_disk.get("dock", {})
    assert on_disk["arrangement"] == _key(K0)     # the key it was opened with, restored


@pytest.mark.parametrize("kind", ["hub", "git-remote"])
def test_a_missing_layout_file_comes_back_with_a_content_change_only(
        qapp, make_window, tmp_path, kind):
    """A colleague deleted the open layout's file: an autosave without a change
    leaves it deleted; a content change here brings it back (1.4.2: a keep wins
    over a delete) with no devices or window and the shared arrangement this bench
    had from its key."""
    w, hub, p = _open(qapp, make_window, tmp_path, kind, {"Main": _file(key=_key(K0))})
    path = p.layout_path("Main")
    os.remove(path)
    _autosave(w)
    assert not os.path.exists(path)
    _rename(w, "Renamed")
    _autosave(w)
    on_disk = _read(path)
    assert on_disk["devices"] == [] and "geometry" not in on_disk.get("dock", {})
    assert on_disk["arrangement"] == _key(K0)


def test_a_layout_write_waits_for_a_running_sync(qapp, make_window, tmp_path):
    """A sync merging on the git worker may be between its write and its commit: a
    content write then would revert the merge. It waits for the sync's end and
    runs then; working.json is written at once."""
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    path = p.layout_path("Main")
    raw = open(path, "rb").read()
    sync = w._project_sync
    running = {PID}
    sync.running = lambda pid: pid in running
    _rename(w, "Renamed")
    _autosave(w)
    _autosave(w)                                   # (waits once, not twice)
    assert open(path, "rb").read() == raw and hub.published[w] == []
    assert _read(p.working_path)["layout"]["panels"][0]["title"] == "Renamed"
    running.clear()
    sync.changed.emit(PID)                         # the sync's _done
    assert _read(path)["layout"]["panels"][0]["title"] == "Renamed"
    assert len(hub.published[w]) == 1


# -- keys of a later format, restores --------------------------------------------------

@pytest.mark.parametrize("key", [{**_key(K1), "format": 2, "new": [1, 2]},
                                 {"format": 1, "areas": {"top": 5}, "shared_at": T0}],
                         ids=["format-2", "invalid"])
def test_a_later_format_or_an_invalid_key_survives_ten_content_publishes(
        qapp, make_window, tmp_path, key):
    """1.4.3 never does to a later format what 1.4.2 does to this one: a key it
    cannot apply is not applied, and every content write puts it back unchanged."""
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=key)})
    for i in range(10):
        _rename(w, f"Pressure {i}")
        _autosave(w)
        hub.deliver()
        assert _read(p.layout_path("Main"))["arrangement"] == key
        assert json.loads(hub.record["layouts"]["Main"])["arrangement"] == key
    assert len(hub.published[w]) == 10


def test_a_key_an_older_bench_dropped_is_restored_with_its_own_blobs(
        qapp, make_window, tmp_path):
    """A 1.4.2 bench rewrote the file without the key and with its own blob: this
    bench's screen does not change, and its next content write puts the key back
    with the blobs it was shared with (so the Legacy copy matches it again). An
    earlier key in the file gives way to this bench's later one the same way."""
    first = _file(key=_key(K0), dock={"workspace": "SHARED-BLOB"})
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": first})
    assert _same(_shown(w), K0)
    older = _file(dock={"workspace": "THE-142-BENCH", "geometry": "G142"})
    hub.put({"Main": older})                       # a 1.4.2 bench's autosave publish
    assert _same(_shown(w), K0)
    _rename(w, "Renamed")
    _autosave(w)
    on_disk = _read(p.layout_path("Main"))
    assert on_disk["arrangement"] == _key(K0)
    assert on_disk["dock"] == {"workspace": "SHARED-BLOB", "geometry": "G142"}
    hub.put({"Main": _file(key=_key(OLD, at=TOLD))})   # an earlier one, restored
    w._switch_project(w._project_mgr.projects()[0].id
                      if w._project_mgr.projects()[0].id != PID
                      else w._project_mgr.projects()[1].id)
    w._switch_project(PID)
    assert _same(_shown(w), K0)                     # rule 1: the later stamp wins
    _rename(w, "Again")
    _autosave(w)
    assert _read(p.layout_path("Main"))["arrangement"] == _key(K0)


# -- clocks (DESIGN §8.5.3: the Lamport stamp) ----------------------------------------

def test_a_later_arrangement_wins_on_every_bench_whatever_the_clocks(
        qapp, make_window, tmp_path, monkeypatch):
    """Bench A's clock runs a year ahead and stamps its arrangement in the future;
    bench B's runs a year behind. B makes a new shared arrangement of the layout
    after it saw A's: its stamp is still later (one second after A's), so both
    benches show B's at their next open."""
    year = 365 * 86400
    real = A.stamp
    hub = _Hub()
    a = _bench(qapp, make_window, tmp_path / "A", hub)
    b = _bench(qapp, make_window, tmp_path / "B", hub)
    hub.put({"Main": _file(key=_key(OLD))})
    for w in (a, b):
        w._switch_project(PID)
    monkeypatch.setattr(A, "stamp", lambda known=(), now=None:
                        real(known, now=time.time() + year))
    a._arranger.apply(K0)
    a._arranger.first_pass()
    a._write_session(a._project_mgr.active.layout_path("Main"))   # A's new arrangement
    a._republish_active_if_hub()
    hub.deliver()
    a_at = _read(a._project_mgr.active.layout_path("Main"))["arrangement"]["shared_at"]
    assert A.parse_stamp(a_at) > time.time() + year / 2
    home_b = b._project_mgr.projects()[0].id
    b._switch_project(home_b if home_b != PID else b._project_mgr.projects()[1].id)
    b._switch_project(PID)
    assert _same(_shown(b), K0)
    monkeypatch.setattr(A, "stamp", lambda known=(), now=None:
                        real(known, now=time.time() - year))
    b._arranger.apply(K1)
    b._arranger.first_pass()
    b._write_session(b._project_mgr.active.layout_path("Main"))   # B's, later
    b._republish_active_if_hub()
    hub.deliver()
    b_at = _read(b._project_mgr.active.layout_path("Main"))["arrangement"]["shared_at"]
    assert A.parse_stamp(b_at) == A.parse_stamp(a_at) + 1
    for w in (a, b):
        home = [q.id for q in w._project_mgr.projects() if q.id != PID][0]
        w._switch_project(home)
        w._switch_project(PID)
        assert _same(_shown(w), K1), w


# -- renames ---------------------------------------------------------------------------

def test_a_colleagues_rename_keeps_this_benchs_arrangement(qapp, make_window, tmp_path):
    """A colleague renames the open layout: the reopen follows it by content, and
    this bench's own arrangement of it moves with it (1.4.2 restored the session's
    blob there; dropping the old name's record would lose it)."""
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    assert _same(w._arrangement_store().local("Main"), L)
    raw = _read(p.layout_path("Main"))
    hub.put({"Chamber": raw})                     # the colleague's rename
    home = [q.id for q in w._project_mgr.projects() if q.id != PID][0]
    w._switch_project(home)
    w._switch_project(PID)
    assert os.path.basename(w._active_layout_path) == "Chamber.json"
    assert _same(_shown(w), L)
    store = w._arrangement_store()
    assert _same(store.local("Chamber"), L) and store.record("Main") is None
    assert "with this bench's arrangement" in w.statusBar().currentMessage()


def test_a_colleagues_rename_through_the_catch_up_keeps_this_benchs_arrangement(
        qapp, make_window, tmp_path):
    """…and the same when the rename arrives with the hub's first record after a
    restart (the catch-up reopens the project as a reopen would)."""
    hub = _Hub()
    b = _bench(qapp, make_window, tmp_path / "B", hub)
    hub.put({"Main": _file(key=_key(K0))})
    b._switch_project(PID)
    _gesture(b, L)
    _autosave(b)
    hub.benches.remove(b)
    b.close()
    _pump(qapp)
    raw = _read(b._project_mgr.get(PID).layout_path("Main"))
    b = _bench(qapp, make_window, tmp_path / "B")
    assert _same(_shown(b), L) and b._open_before_delivery is not None
    hub.attach(b)
    hub.put({"Chamber": raw})                     # the hub delivers the rename
    _pump(qapp, timeout=0.3)
    assert os.path.basename(b._active_layout_path) == "Chamber.json"
    assert _same(_shown(b), L)
    assert _same(b._arrangement_store().local("Chamber"), L)


def test_a_rename_here_moves_the_record(qapp, make_window, tmp_path, monkeypatch):
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    from qtpy.QtWidgets import QInputDialog
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("Chamber", True))
    w._navigator_edit("rename_layout", {"path": p.layout_path("Main")})
    store = w._arrangement_store()
    assert _same(store.local("Chamber"), L) and store.record("Main") is None


# -- content churn: the record keeps fitting (DESIGN §8.5.4 rule 2) -----------------

FOUR = {"panels": [{"id": f"chart-{i}", "kind": "chart", "title": f"C{i}"}
                   for i in (1, 2, 3, 4)],
        "detectors": [], "processors": [], "routes": {}, "default_sink": "chart-1"}


def _reopen(qapp, make_window, tmp_path, w, how, hub=None):
    if how == "switch":
        home = [q.id for q in w._project_mgr.projects() if q.id != w._project_mgr.active.id][0]
        pid = w._project_mgr.active.id
        w._switch_project(home)
        w.statusBar().clearMessage()
        w._switch_project(pid)
        _pump(qapp, timeout=0.2)
        return w
    if hub is not None:
        hub.benches.remove(w)
    w.close()
    _pump(qapp)
    w2 = _bench(qapp, make_window, tmp_path / "A")
    _pump(qapp, timeout=0.2)
    return w2


@pytest.mark.parametrize("how", ["switch", "restart"])
@pytest.mark.parametrize("mine", [True, False], ids=["local", "follows"])
@pytest.mark.parametrize("kind", ["hub", "git-remote"])
def test_a_layout_this_bench_changed_a_lot_keeps_its_arrangement(
        qapp, make_window, tmp_path, kind, mine, how):
    """The review's churn probe: a layout without a key, whose panels this bench
    replaced one by one (3 of 4 removed, 3 added) and then arranged, shows the same
    arrangement after a reopen or a restart. Nobody shared anything, so nothing is
    replaced and nothing goes to ``before``: the record remembers the panels the
    layout has now, and still fits it (rule 2)."""
    files = {"Main": {"version": 1, "devices": [], "layout": json.loads(json.dumps(FOUR)),
                      "dock": {}}}
    w, hub, p = _open(qapp, make_window, tmp_path, kind, files)
    if mine:
        _gesture(w, _t({"split": "v", "sizes": [0.4, 0.2, 0.2, 0.2],
                        "items": [{"panel": f"chart-{i}"} for i in (1, 2, 3, 4)]}))
    for pid in ("chart-2", "chart-3", "chart-4"):
        w.dashboard.remove_panel(pid)
    for _ in range(3):
        w.dashboard.add_panel("chart")
    _pump(qapp, timeout=0.1)
    _autosave(w)
    if mine:
        ids = [r[0] for r in w._arranger.panel_rows()]
        _gesture(w, _t({"split": "v", "sizes": [0.4, 0.2, 0.2, 0.2],
                        "items": [{"panel": i} for i in ids]}))
    _autosave(w)
    before = _shown(w)
    assert len(A.tree_leaves(before)) == 4
    w = _reopen(qapp, make_window, tmp_path, w, how, hub)
    assert w._project_mgr.active.id == p.id
    assert _same(_shown(w), before)
    store = w._arrangement_store()
    assert store.before("Main") is None
    assert (store.local("Main") is not None) == mine
    assert "arrangement" not in w.statusBar().currentMessage()


@pytest.mark.parametrize("kind", ["hub", "git-remote"])
def test_a_layout_re_created_under_the_same_name_shows_its_own_arrangement(
        qapp, make_window, tmp_path, kind):
    """…while a layout deleted and re-created under the same name by someone else
    (other panels) no longer fits this bench's record: at its next open (a reopen;
    File ▸ Open in a local clone) its file's arrangement is shown (rule 3), and this
    bench's own one, made for the old layout, is kept as
    ``before`` rather than laid over the new panels."""
    w, hub, p = _open(qapp, make_window, tmp_path, kind, {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    other = {"panels": [{"id": "gauge-7", "kind": "gauge", "title": "G"},
                        {"id": "numeric-8", "kind": "numeric", "title": "N"}],
             "detectors": [], "processors": [], "routes": {}, "default_sink": None}
    theirs = {"version": 1, "devices": [], "layout": other, "dock": {}}
    if hub is not None:                            # a reopen shows it (reopen_choice)
        hub.put({"Main": theirs})
        w = _reopen(qapp, make_window, tmp_path, w, "switch")
    else:                                          # a local project's session wins at
        _write(p.layout_path("Main"), theirs)      # a reopen: File ▸ Open shows it
        w._open_layout(p.layout_path("Main"))
    assert [x.panel_id for x in w.dashboard.panels()] == ["gauge-7", "numeric-8"]
    store = w._arrangement_store()
    assert store.local("Main") is None
    assert store.before("Main")["why"] == "file changed"
    assert _same(store.before("Main")["tree"], L)


# -- the migration (DESIGN §8.5.4) -----------------------------------------------------

def _two_bench():
    with open(TWO_BENCH, encoding="utf-8") as fh:
        return json.load(fh)["benches"]


@pytest.mark.parametrize("kind", ["hub", "git-remote"])
@pytest.mark.parametrize("bench", sorted(_two_bench()))
def test_the_upgrade_changes_nothing_on_screen_for_the_real_files(
        qapp, make_window, tmp_path, kind, bench):
    """The seven real (working.json, layouts/Default.json) pairs 1.4.2 wrote in the
    two-bench run, opened by an upgraded bench (no store yet): the arrangement shown
    is this bench's own, decoded from its working.json (what 1.4.2 showed it), it is
    pinned as the layout's shared one, ``local`` stays null (no chip in 14c), no
    status line names a shared arrangement, and nothing is written into the shared
    file."""
    pair = _two_bench()[bench]
    files = {"Default": pair["layout"]}
    w = _bench(qapp, make_window, tmp_path / "B", _Hub() if kind == "hub" else None)
    if kind == "hub":
        hub = w._hub_for_test = _Hub()
        hub.attach(w)
        hub.put(files)
        p = w._project_mgr.get(PID)
    else:
        p = w._project_mgr.track(str(tmp_path / "Clone"), "Clone")
        _with_remote(p.path)
        os.makedirs(p.layouts_dir, exist_ok=True)
        _write(p.layout_path("Default"), pair["layout"])
    _write(p.working_path, pair["working"])
    raw = open(p.layout_path("Default"), "rb").read()
    w.statusBar().clearMessage()
    w._switch_project(p.id)
    _pump(qapp, timeout=0.2)
    rows = w._arranger.panel_rows()
    want = A.fit(A.tree_from_session(pair["working"])[0], rows)
    assert _same(_shown(w), want)
    store = w._arrangement_store()
    assert store.local("Default") is None
    assert store.shared_info("Default")["from"] == "blob"
    assert "arrangement" not in w.statusBar().currentMessage()
    _autosave(w)
    assert open(p.layout_path("Default"), "rb").read() == raw


@pytest.mark.parametrize("kind", ["hub", "git-remote"])
def test_the_first_share_after_the_upgrade_keeps_this_benchs_own_arrangement(
        qapp, make_window, tmp_path, kind):
    """An upgraded bench shows its own 1.4.2 arrangement, pinned as the layout's
    shared one. The first real Share that reaches it later replaces it on screen
    (Q-A9), and this bench's own one is kept as ``before`` (``why: replaced``), as a
    ``local`` would be (Q-A1); the status line says so. 1.4.2's arrangement used to
    be lost there, with no way back."""
    pair = _two_bench()["A"]
    w = _bench(qapp, make_window, tmp_path / "B", _Hub() if kind == "hub" else None)
    if kind == "hub":
        hub = _Hub()
        hub.attach(w)
        hub.put({"Default": pair["layout"]})
        p = w._project_mgr.get(PID)
    else:
        hub = None
        p = w._project_mgr.track(str(tmp_path / "Clone"), "Clone")
        _with_remote(p.path)
        os.makedirs(p.layouts_dir, exist_ok=True)
        _write(p.layout_path("Default"), pair["layout"])
    _write(p.working_path, pair["working"])
    w._switch_project(p.id)
    _pump(qapp, timeout=0.2)
    mine = _shown(w)
    assert w._arrangement_store().shared_info("Default")["from"] == "blob"
    shared = _t({"split": "h", "sizes": [0.34, 0.33, 0.33], "items": [
        {"panel": "chart-2"}, {"panel": "chart-3"}, {"panel": "group-4"}]})
    shared["groups"] = {"group-4": {"format": 1, "areas": {"top": {"size": 1.0, "node": {
        "split": "v", "sizes": [0.5, 0.5],
        "items": [{"panel": "gauge-5"}, {"panel": "numeric-6"}]}}}}}
    assert A.diff(mine, shared)
    lay = _read(p.layout_path("Default"))
    lay["arrangement"] = _key(shared, at=T1)
    if hub is not None:
        hub.put({"Default": lay})
    else:
        _write(p.layout_path("Default"), lay)
    w = _reopen(qapp, make_window, tmp_path, w, "switch")
    assert _same(_shown(w), shared)
    store = w._arrangement_store()
    assert store.before("Default")["why"] == "replaced"
    assert _same(store.before("Default")["tree"], mine)
    assert ("Yours is kept: View ▸ Arrangement ▸ Back to my arrangement."
            in w.statusBar().currentMessage())


def test_an_upgraded_bench_keeps_its_arrangement_when_a_142_bench_rewrites_the_blob(
        qapp, make_window, tmp_path):
    """The review's rule-3 probe, inverted: once this bench has a record of the
    layout, a 1.4.2 bench's rewrite of the file's blob (bug b on that bench) changes
    nothing on this screen at the next open — a reopen, or File ▸ Open of the layout
    (14a showed the file's blob there, as 1.4.2's File ▸ Open did)."""
    pair = _two_bench()["A"]
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Default": pair["layout"]})
    shown = _shown(w)
    other = _two_bench()["Bfresh_1600x1000"]["layout"]   # a fresh bench's default
    rows = w._arranger.panel_rows()
    assert A.diff(A.fit(A.tree_from_session(other)[0], rows), shown)
    hub.put({"Default": other})
    home = [q.id for q in w._project_mgr.projects() if q.id != PID][0]
    w._switch_project(home)
    w._switch_project(PID)
    assert _same(_shown(w), shown)
    w._open_layout(p.layout_path("Default"))
    assert _same(_shown(w), shown)


def test_a_rollback_and_re_upgrade_keeps_the_store_and_the_142_change_becomes_local(
        qapp, make_window, tmp_path):
    """Rolled back to 1.4.2, which rearranged the open layout and rewrote working.json
    whole; upgraded again: the store is still there, and the arrangement 1.4.2 left
    is shown and becomes this bench's ``local`` of the layout (its shared one
    stays)."""
    app_dir = tmp_path / "A"
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    _autosave(w)
    store_path = w._arrangement_store().path
    w._arranger.apply(L)                           # what 1.4.2 arranged and saved
    w._arranger.first_pass()
    data = _read(p.working_path)
    data["dock"]["workspace"] = w._b64(w.workspace.saveState())
    w._arranger.apply(K0)
    w._arranger.first_pass()
    w.close()
    _write(p.working_path, data)                   # 1.4.2's last write of working.json
    w2 = make_window(app_dir=app_dir)
    w2.show()
    assert _pump(qapp, lambda: w2._autosave_on, timeout=5.0)
    assert _same(_shown(w2), L)
    store = A.ArrangementStore.load(store_path)
    assert _same(store.local("Main"), L) and _same(store.shared_info("Main")["tree"], K0)


def test_the_first_write_keeps_a_pre_143_copy_of_working_json(qapp, make_window, tmp_path):
    """Before 1.4.3 first writes a project's working.json it is copied, once, to
    <data root>/pre-1.4.3/, outside the project (no git sees it)."""
    w = _bench(qapp, make_window, tmp_path / "A")
    p = w._project_mgr.active
    _autosave(w)
    dest = tmp_path / "A" / "pre-1.4.3" / f"{p.id}-working.json"
    first = dest.read_bytes() if dest.exists() else None
    old = {"version": 1, "devices": [], "layout": {"panels": []}, "dock": {},
           "written_by": "1.4.2"}
    w._arr_store = None                            # a bench that never ran 1.4.3
    os.remove(w._arrangement_store().path)
    w._arr_store = None
    _write(p.working_path, old)
    _autosave(w)
    assert json.loads(dest.read_text(encoding="utf-8"))["written_by"] == "1.4.2"
    _autosave(w)
    assert json.loads(dest.read_text(encoding="utf-8"))["written_by"] == "1.4.2"
    assert first is None or first != dest.read_bytes()
    assert not any("pre-1.4.3" in r for r, _d, _f in os.walk(p.path))


# -- the fresh open in the constructor (DESIGN §8.5.5) ---------------------------------

def test_a_fresh_open_in_the_constructor_shows_the_shared_arrangement(
        qapp, make_window, tmp_path):
    """A hub project opened on a bench that has no working.json for it, at the start
    (in the constructor, before show()): the front tab and the splits of the shared
    arrangement are right once the window is up, and this bench's window and
    devices are kept (none requested)."""
    tabbed = _t({"split": "h", "sizes": [0.3, 0.7], "items": [
        {"panel": "chart-1"}, {"tabs": ["chart-2", "chart-3"], "current": "chart-3"}]})
    layout = json.loads(json.dumps(LAYOUT))
    layout["panels"].append({"id": "chart-3", "kind": "chart", "title": "Flow"})
    w, hub, p = _hub_bench(qapp, make_window, tmp_path,
                           {"Main": _file(layout, key=_key(tabbed),
                                          devices=[{"uuid": "u", "driver": "fake_psu"}])})
    w._project_mgr.set_active(PID)
    w.close()
    os.remove(p.working_path)
    asked = []
    from ferrodac.core.manager import DeviceManager
    real = DeviceManager.request_devices
    DeviceManager.request_devices = lambda self, devs: asked.append(devs)
    try:
        w2 = make_window(app_dir=tmp_path / "A")
    finally:
        DeviceManager.request_devices = real
    w2.resize(780, 740)
    w2.show()
    _pump(qapp, lambda: w2._autosave_on, timeout=5.0)
    _pump(qapp, timeout=0.2)
    assert w2._project_mgr.active.id == PID
    assert _same(_shown(w2), tabbed) and A.fronts(_shown(w2)) == {"chart-2": "chart-3"}
    from qtpy.QtWidgets import QTabBar
    bars = [b for b in w2.workspace.findChildren(QTabBar)
            if b.parent() is w2.workspace and b.isVisible() and b.count() > 1]
    assert [b.tabText(b.currentIndex()) for b in bars] == ["Flow"]
    assert [d for d in asked if d] == []


# -- the reopen matrix (DESIGN §8.5.5, §8.5.8) -----------------------------------------

@pytest.mark.parametrize("filekey", ["newer", "older", "missing"])
@pytest.mark.parametrize("mine", [False, True], ids=["shared", "local"])
@pytest.mark.parametrize("case", ["same", "unchanged", "changed here",
                                  "changed elsewhere", "both changed", "no base"])
def test_the_reopen_matrix(qapp, make_window, tmp_path, case, mine, filekey):
    """Each reopen_choice case x this bench's own arrangement (null or set) x the
    file's key (a newer Share, an older one, none): the content is decided as in
    1.4.2; the arrangement beside it: this bench's ``local``, else the shared one;
    a newer Share replaces ``local`` (kept as ``before``, said in the status line);
    an older or missing key leaves this bench's shared one, which its next content
    write restores. No arrangement difference keeps a copy aside."""
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    _autosave(w)
    if mine:
        _gesture(w, L)
    if case in ("changed here", "both changed"):
        w.dashboard.panel("chart-2").title = "Mine"
        w._write_session(p.working_path, working=True)   # not published yet
    raw = _read(p.layout_path("Main"))
    if case == "same":                             # the file holds what is on screen
        raw["layout"] = w.dashboard.export_layout()
    if case in ("changed elsewhere", "both changed"):
        raw["layout"]["panels"][0]["title"] = "Theirs"
    if case == "no base":                          # a session older than 1.4.2's note
        from ferrodac.core.layoutbase import BASE_KEY
        session = _read(p.working_path)
        session.pop(BASE_KEY, None)
        raw["layout"]["panels"][0]["title"] = "Theirs"
        _write(p.working_path, session)
    if filekey == "newer":
        raw["arrangement"] = _key(K1, at=T1)
    elif filekey == "older":
        raw["arrangement"] = _key(OLD, at=TOLD)
    else:
        raw.pop("arrangement")
    _write(p.layout_path("Main"), raw)
    w.statusBar().clearMessage()
    kept_before = set(os.listdir(os.path.dirname(p.path)))
    w._restore_working_session(p, geometry=False)
    notice = w._take_layout_notice()
    titles = [x.title for x in w.dashboard.panels()]
    if case in ("changed elsewhere", "both changed", "no base"):
        assert "Theirs" in titles
    else:
        assert "Pressure" in titles
    if case == "changed here":
        assert "Mine" in titles
    store = w._arrangement_store()
    if filekey == "newer":
        assert _same(_shown(w), K1) and store.local("Main") is None
        assert "with the arrangement LABOR-1 shared on 16 Dec 2026" in notice
        if mine:
            assert store.before("Main")["why"] == "replaced"
            assert _same(store.before("Main")["tree"], L)
            assert "Yours is kept" in notice
    else:
        assert _same(_shown(w), L if mine else K0)
        assert _same(store.shared_info("Main")["tree"], K0)
        assert "arrangement" not in notice
    added = set(os.listdir(os.path.dirname(p.path))) - kept_before
    if case in ("same", "unchanged", "changed here"):   # (an arrangement keeps nothing aside)
        assert not [n for n in added if ".working-" in n], added
    if case == "changed here" and filekey != "newer":
        _autosave(w)                               # the change goes out, the key is back
        assert _read(p.layout_path("Main"))["arrangement"] == _key(K0)


@pytest.mark.parametrize("record", ["local", "shared", "none"])
@pytest.mark.parametrize("case", ["shared unreadable", "working unreadable"])
def test_the_reopen_matrix_with_a_file_that_cannot_be_read(
        qapp, make_window, tmp_path, case, record):
    """The two unread-file rows of the reopen table (DESIGN §8.5.5). The layout file
    cannot be read ("shared unreadable"): the session is shown with this bench's
    ``local``, else this machine's shared arrangement, else (no record at all) the
    session's own blob. working.json cannot be read (_open_unreadable_session): the
    layout file is shown with this bench's ``local``, else the shared one."""
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    _autosave(w)
    if record == "local":
        _gesture(w, L)
    elif record == "none":                         # this bench's own blob, no store
        _gesture(w, OLD)
        w._arr_store = None
        os.remove(A.ArrangementStore.path_for(str(tmp_path / "A"), PID))
    if case == "shared unreadable":
        with open(p.layout_path("Main"), "w", encoding="utf-8") as fh:
            fh.write("{ not json")
    else:
        with open(p.working_path, "w", encoding="utf-8") as fh:
            fh.write("{ not json")
    w._arr_store = None
    w._restore_working_session(p, geometry=False)
    titles = [x.title for x in w.dashboard.panels()]
    assert titles == ["Pressure", "Temperature"]
    if case == "shared unreadable":
        want = {"local": L, "shared": K0, "none": OLD}[record]
    else:                                          # (no record: the file's key)
        want = {"local": L, "shared": K0, "none": K0}[record]
    assert _same(_shown(w), want)


# -- the catch-up (DESIGN §8.5.5) ------------------------------------------------------

def _catch_up_bench(qapp, make_window, tmp_path, shared_at):
    """B opened the hub project before the hub delivered (a restart), and the
    record that arrives brings a colleague's rename and an arrangement stamped
    ``shared_at``."""
    hub = _Hub()
    b = _bench(qapp, make_window, tmp_path / "B", hub)
    hub.put({"Main": _file(key=_key(K0))})
    b._switch_project(PID)
    _autosave(b)
    hub.benches.remove(b)
    b.close()
    _pump(qapp)
    b = _bench(qapp, make_window, tmp_path / "B")
    assert b._open_before_delivery is not None
    hub.attach(b)
    theirs = _file(key=_key(K1, at=shared_at))
    theirs["layout"]["panels"][0]["title"] = "Pressure NEW"
    return b, hub, theirs


def test_the_catch_up_shows_a_share_made_before_the_open(qapp, make_window, tmp_path):
    """The record the hub delivers after the open (within 120 s) brings a
    colleague's rename and a Share made before the open: the catch-up counts as part
    of the open and shows both."""
    b, hub, theirs = _catch_up_bench(qapp, make_window, tmp_path,
                                     A.format_stamp(time.time() - 60))
    hub.put({"Main": theirs})
    _pump(qapp, timeout=0.3)
    assert "Pressure NEW" in [x.title for x in b.dashboard.panels()]
    assert _same(_shown(b), K1)


def test_the_catch_up_leaves_a_share_stamped_after_the_open_to_the_next_open(
        qapp, make_window, tmp_path):
    """…a Share stamped after the open is not shown on the bench's dashboard until
    its next open (decision 4); the colleague's content still is (1.4.2)."""
    b, hub, theirs = _catch_up_bench(qapp, make_window, tmp_path,
                                     A.format_stamp(time.time() + 3600))
    hub.put({"Main": theirs})
    _pump(qapp, timeout=0.3)
    assert "Pressure NEW" in [x.title for x in b.dashboard.panels()]   # the content
    assert _same(_shown(b), K0)                    # the arrangement: at the next open
    home = [q.id for q in b._project_mgr.projects() if q.id != PID][0]
    b._switch_project(home)
    b._switch_project(PID)
    assert _same(_shown(b), K1)


def _tab_click(qapp, w):
    """A real click on the other tab of the workspace's tab bar; the tab now in
    front."""
    from qtpy.QtCore import Qt
    from qtpy.QtTest import QTest
    from qtpy.QtWidgets import QTabBar
    bars = [b for b in w.workspace.findChildren(QTabBar)
            if b.parent() is w.workspace and b.isVisible() and b.count() > 1]
    assert bars, "no tab bar"
    bar = bars[0]
    pos = bar.tabRect(1 - bar.currentIndex()).center()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, pos)
    _pump(qapp, timeout=0.3)
    # the click counts only once the arranger has polled the mouse as up, and a pause of
    # the process (a garbage collection on a CI runner) can use up all of the time above
    assert _pump(qapp, lambda: not w._arranger.busy, timeout=5.0)
    return bar.tabText(bar.currentIndex())


@pytest.mark.parametrize("gesture", ["drag", "tab click"])
def test_the_catch_up_after_an_arrangement_gesture_shows_the_content_and_keeps_the_arrangement(
        qapp, make_window, tmp_path, gesture):
    """An arrangement gesture made since the open (a drag, or one click on a tab)
    does not hold back the colleague's content that the hub delivers after the open
    (1.4.2 shows it): the catch-up shows it inside this bench's arrangement, and no
    arrangement that arrived is adopted — a Share made before the open too waits for
    the next open. This bench's next edit then publishes the colleague's content
    with its own, not a revert of it (the review's probe: one tab click turned the
    whole catch-up off)."""
    three = json.loads(json.dumps(LAYOUT))
    three["panels"].append({"id": "chart-3", "kind": "chart", "title": "Flow"})
    tabbed = _t({"split": "h", "sizes": [0.3, 0.7], "items": [
        {"panel": "chart-1"}, {"tabs": ["chart-2", "chart-3"], "current": "chart-3"}]})
    hub = _Hub()
    b = _bench(qapp, make_window, tmp_path / "B", hub)
    hub.put({"Main": _file(three, key=_key(tabbed))})
    b._switch_project(PID)
    _autosave(b)
    hub.benches.remove(b)
    b.close()
    _pump(qapp)
    b = _bench(qapp, make_window, tmp_path / "B")  # a restart, before the hub delivers
    assert b._open_before_delivery is not None and _same(_shown(b), tabbed)
    if gesture == "drag":
        mine = _t({"split": "v", "sizes": [0.6, 0.4], "items": [
            {"panel": "chart-1"}, {"tabs": ["chart-2", "chart-3"], "current": "chart-3"}]})
        b._arranger.apply(mine)
        b._arranger.first_pass()
        b._schedule_arrangement_save()             # what a gesture emits
        b._arrangement_timer.stop()
    else:
        assert _tab_click(qapp, b) == "Temperature"
        b._arrangement_timer.stop()
        mine = A.with_fronts(tabbed, {"chart-2": "chart-2"})
    assert b._gestures > 0
    hub.attach(b)
    theirs = _file(three, key=_key(K1, at=A.format_stamp(time.time() - 60)))
    theirs["layout"]["panels"][0]["title"] = "Pressure NEW"
    theirs["layout"]["panels"].append({"id": "chart-9", "kind": "chart",
                                       "title": "Their new chart"})
    hub.put({"Main": theirs})
    _pump(qapp, timeout=0.3)
    titles = [x.title for x in b.dashboard.panels()]
    assert "Pressure NEW" in titles and "Their new chart" in titles
    shown = _shown(b)
    assert _same(A.fit(shown, [r for r in b._arranger.panel_rows() if r[0] != "chart-9"]),
                 mine)
    assert A.fronts(shown) == A.fronts(mine)
    assert _same(b._arrangement_store().shared_info("Main")["tree"], tabbed)
    b.dashboard.panel("chart-2").title = "Temperature (B)"
    b.dashboard._emit_ports()
    _autosave(b)
    sent = json.loads(hub.published[b][-1]["layouts"]["Main"])
    assert [e["title"] for e in sent["layout"]["panels"]] == [
        "Pressure NEW", "Temperature (B)", "Flow", "Their new chart"]
    assert sent["arrangement"] == theirs["arrangement"]      # their Share, kept


# -- File ▸ Open (DESIGN §8.5.5) -------------------------------------------------------

@pytest.mark.parametrize("kind", ["hub", "solo"])
def test_file_open_saves_an_edit_made_within_the_debounce_first(
        qapp, make_window, tmp_path, kind):
    """An edit made less than 1.5 s before File ▸ Open of another layout reaches the
    layout it was made in (1.4.2 dropped it)."""
    if kind == "hub":
        w, hub, p = _hub_bench(qapp, make_window, tmp_path,
                               {"Main": _file(key=_key(K0)), "Other": _file()})
    else:
        w = _bench(qapp, make_window, tmp_path / "A")
        p = w._project_mgr.active
        w._write_session(p.layout_path("Other"))
        w._write_session(p.layout_path("Main"))
        w._open_layout(p.layout_path("Main"))
        _autosave(w)
    w.dashboard.panel(w.dashboard.panels()[0].panel_id).title = "Edited"
    w.dashboard._emit_ports()                      # schedules the autosave (1.5 s)
    assert _pump(qapp, lambda: w._autosave_timer.isActive())
    w._open_layout(p.layout_path("Other"))
    titles = [e["title"] for e in _read(p.layout_path("Main"))["layout"]["panels"]]
    assert "Edited" in titles


def test_a_locked_git_config_does_not_make_a_clone_write_like_a_solo_project(
        qapp, make_window, tmp_path, monkeypatch):
    """A git-remote project whose .git/config an antivirus holds during an autosave
    stays a project with colleagues for that autosave: this bench's own arrangement,
    window and devices are not written into the shared file as a stamped key (an
    accidental Share), and its own arrangement stays its own."""
    import builtins
    w, hub, p = _git_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    _gesture(w, L)
    path = p.layout_path("Main")
    raw = open(path, "rb").read()
    config = os.path.join(p.path, ".git", "config")
    real_open = builtins.open

    def locked(file, *a, **k):
        if os.path.abspath(str(file)) == os.path.abspath(config):
            raise PermissionError(13, "The process cannot access the file", config)
        return real_open(file, *a, **k)
    monkeypatch.setattr(builtins, "open", locked)
    w.dashboard._emit_ports()
    _autosave(w)
    w._save_arrangement()
    monkeypatch.setattr(builtins, "open", real_open)
    assert open(path, "rb").read() == raw
    assert _same(w._arrangement_store().local("Main"), L)


# -- solo projects (Q-A6) ---------------------------------------------------------------

def test_a_solo_layout_another_bench_wrote_into_a_synced_folder_is_not_rewritten(
        qapp, make_window, tmp_path):
    """Q-A6's caveat: two benches share a solo project's folder through a sync tool
    (no git remote). The other bench's write arrives with its arrangement, devices
    and window: device activity here (a bare autosave) does not write the layout
    back — this bench did not change its arrangement since its last write — nor
    does it after File ▸ Open of that file. A gesture here still writes this
    bench's arrangement, as Q-A6 says."""
    w = _bench(qapp, make_window, tmp_path / "A")
    p = w._project_mgr.active
    assert not A.has_colleagues(p)
    w.dashboard.add_panel("chart")
    w.dashboard.add_panel("chart")
    _pump(qapp, timeout=0.1)
    path = p.layout_path("Main")
    w._write_session(path)
    w._open_layout(path)
    _autosave(w)
    data = _read(path)
    ids = [e["id"] for e in data["layout"]["panels"]]
    sizes = [round(1 / len(ids), 4)] * len(ids)
    theirs = _t({"split": "v", "sizes": sizes, "items": [{"panel": i} for i in ids]})
    later = A.stamp([data["arrangement"]["shared_at"]])   # (it saw this bench's)
    data["arrangement"] = _key(theirs, at=later, by="OTHER-BENCH")
    data["devices"] = [{"uuid": "other", "driver": "fake_psu", "hardware_id": "sim"}]
    data["dock"]["geometry"] = "OTHER-GEO"
    _write(path, data)                             # the other bench's write, synced in
    raw = open(path, "rb").read()
    for _ in range(2):
        w.dashboard._emit_ports()                  # device activity: a bare autosave
        _autosave(w)
    assert open(path, "rb").read() == raw
    w._open_layout(path)                           # shows the file's arrangement
    assert _same(_shown(w), theirs)
    w.dashboard._emit_ports()
    _autosave(w)
    assert open(path, "rb").read() == raw
    mine = _t({"split": "h", "sizes": [0.8] + [round(0.2 / (len(ids) - 1), 4)] * (len(ids) - 1),
               "items": [{"panel": i} for i in ids]})
    w._arranger.apply(mine)                        # a gesture here: written
    w._arranger.first_pass()
    _autosave(w)
    after = _read(path)
    assert _same(after["arrangement"], mine) and after["arrangement"]["shared_by"] != "OTHER-BENCH"


# -- unknown keys (DESIGN §8.4, §8.5.2) ------------------------------------------------

def test_unknown_keys_in_a_layout_and_a_panels_state_survive_an_import_and_export(qapp):
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    engine = Engine()
    area = WorkspaceArea()
    d = Dashboard(area, engine, DeviceManager([], engine=engine, registry=None))
    layout = {"panels": [{"id": "chart-1", "kind": "chart", "title": "P",
                          "state": {"ylabel": "mbar", "y_range_of_a_later_version": [1, 2]}},
                         {"id": "group-2", "kind": "group", "title": "G",
                          "state": {"dock": "", "later": {"k": 1}}}],
              "routes": {}, "default_sink": "chart-1", "panel_extras_of_1_6": {"a": 1}}
    d.import_layout(layout)
    out = d.export_layout()
    assert out["panel_extras_of_1_6"] == {"a": 1}
    st = {p["id"]: p.get("state") for p in out["panels"]}
    assert st["chart-1"]["y_range_of_a_later_version"] == [1, 2]
    assert st["chart-1"]["ylabel"] == "mbar"
    assert st["group-2"]["later"] == {"k": 1}
    d.panel("chart-1").apply_config({"ylabel": "Pa"})   # this version's key still wins
    assert {p["id"]: p.get("state") for p in d.export_layout()["panels"]}[
        "chart-1"]["ylabel"] == "Pa"
    d.remove_panel("chart-1")
    d.add_panel("chart", pid="chart-1", title="P")
    assert "y_range_of_a_later_version" not in (
        {p["id"]: p.get("state") for p in d.export_layout()["panels"]}["chart-1"] or {})
    area.close()


def test_the_legacy_markers_key_of_an_old_layout_is_not_exported_again(qapp):
    """Layouts saved before 0.47 embedded the tags under ``markers`` (lifted into
    tags.json once since). It is a key this build drops on purpose, not a later
    version's: kept, it would carry a stale tag list into every write and publish of
    the layout and into its content key."""
    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.core.projects import canonical_layout
    from ferrodac.ui.workspace import Dashboard, WorkspaceArea
    engine = Engine()
    area = WorkspaceArea()
    d = Dashboard(area, engine, DeviceManager([], engine=engine, registry=None))
    old = {"panels": [{"id": "chart-1", "kind": "chart", "title": "P"}],
           "routes": {}, "default_sink": "chart-1",
           "markers": [{"t": 1.0, "label": "old tag"}]}
    d.import_layout(old)
    out = d.export_layout()
    assert "markers" not in out and "old tag" not in canonical_layout(out)
    area.close()



# -- line endings, File ▸ Open's devices, Add Layout after a sync, the pre-1.4.3 copy ---

def test_a_layout_write_uses_this_systems_line_endings_as_142_did(
        qapp, make_window, tmp_path, monkeypatch):
    """1.4.2 and the hub's delivery (Project.apply_record) write layout files in text
    mode: CRLF on Windows. A content write keeps that, so git shows only the lines
    that changed; a file that already holds exactly those bytes is not rewritten."""
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    monkeypatch.setattr(os, "linesep", "\r\n")   # (a Windows bench)
    _rename(w, "Pressure (calibrated)")
    _autosave(w)
    raw = open(p.layout_path("Main"), "rb").read()
    assert b"\r\n" in raw and raw.count(b"\n") == raw.count(b"\r\n")
    assert _read(p.layout_path("Main"))["layout"]["panels"][0]["title"] == \
        "Pressure (calibrated)"
    assert put_layout(p.layout_path("Main"),
                      json_bytes(_read(p.layout_path("Main")))) is False


@pytest.mark.parametrize("kind", ["hub", "git-remote"])
def test_file_open_says_when_it_does_not_start_the_layouts_devices(
        qapp, make_window, tmp_path, kind):
    """Q-A3: File ▸ Open of a layout in a project with colleagues keeps this bench's
    window and devices. When the file lists devices that are not running here
    (1.4.2 started them), the status bar says why they did not start."""
    dev = {"uuid": "rga-uuid", "driver": "fake_psu", "hardware_id": "sim",
           "friendly": "RGA", "options": {}, "rate_hz": 1.0}
    w, hub, p = _open(qapp, make_window, tmp_path, kind,
                      {"Main": _file(key=_key(K0)),
                       "Bake-out": _file(key=_key(K0), devices=[dev])})
    asked = []
    w.manager.request_devices = lambda devs: asked.append(devs)
    w.statusBar().clearMessage()
    w._open_layout(p.layout_path("Bake-out"))
    assert asked == []
    msg = w.statusBar().currentMessage()
    assert "does not start the devices it lists (1 not running here)" in msg
    assert "🔌 Devices" in msg
    w.statusBar().clearMessage()
    w._open_layout(p.layout_path("Main"))          # (it lists none: no line)
    assert "devices" not in w.statusBar().currentMessage()


def test_add_layout_after_a_sync_says_when_another_project_was_opened(
        qapp, make_window, tmp_path, monkeypatch):
    """File ▸ Add Layout during a running sync waits for its end. When another
    project is open by then, nothing is written and the status bar says so (the
    add used to be dropped silently after "Adding layout … once the project sync
    has finished")."""
    from qtpy.QtWidgets import QInputDialog
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    running = {PID}
    w._project_sync.running = lambda pid: pid in running
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("Bake", True))
    w._on_add_layout()
    assert "once the project sync has finished" in w.statusBar().currentMessage()
    home = [q.id for q in w._project_mgr.projects() if q.id != PID][0]
    w._switch_project(home)
    running.clear()
    w._project_sync.changed.emit(PID)
    assert not os.path.exists(p.layout_path("Bake"))
    assert w.statusBar().currentMessage() == (
        "Layout “Bake” was not added: another project was opened before the project "
        "sync finished.")


def test_add_layout_after_a_sync_keeps_a_layout_of_that_name_the_sync_brought(
        qapp, make_window, tmp_path, monkeypatch):
    """…and when the merge brought a colleague's layout of the same name (the user
    was not asked to replace one: there was none), that layout is kept and the new
    one takes the next free name."""
    from qtpy.QtWidgets import QInputDialog
    w, hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file(key=_key(K0))})
    running = {PID}
    w._project_sync.running = lambda pid: pid in running
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("Bake", True))
    w._on_add_layout()
    theirs = _file(key=_key(K1), from_the_colleague=True)
    _write(p.layout_path("Bake"), theirs)          # what the merge wrote
    running.clear()
    w._project_sync.changed.emit(PID)
    assert _read(p.layout_path("Bake")) == theirs
    assert os.path.exists(p.layout_path("Bake 2"))
    assert w._active_layout_path == p.layout_path("Bake 2")
    assert "“Bake” arrived with the project sync" in w.statusBar().currentMessage()


def test_the_pre_143_copy_is_made_while_the_store_cannot_be_read(
        qapp, make_window, tmp_path, monkeypatch):
    """At the first 1.4.3 write of working.json an antivirus holds the arrangement
    store: the copy of the 1.4.2 working.json is still made (it used to wait for a
    store it could mark, and a later write then copied a working.json 1.4.3 had
    written). The store is marked once it can be read, and no second copy is made."""
    import builtins
    w = _bench(qapp, make_window, tmp_path / "A")
    p = w._project_mgr.active
    _autosave(w)
    dest = tmp_path / "A" / "pre-1.4.3" / f"{p.id}-working.json"
    if dest.exists():
        dest.unlink()
    store_path = A.ArrangementStore.path_for(str(tmp_path / "A"), p.id)
    data = _read(store_path)
    data.pop("pre_1_4_3", None)                    # a store no 1.4.3 write marked yet
    _write(store_path, data)
    _write(p.working_path, {"version": 1, "devices": [], "layout": {"panels": []},
                            "dock": {}, "written_by": "1.4.2"})
    real_open = builtins.open

    def locked(file, mode="r", *a, **k):
        if os.path.abspath(str(file)) == os.path.abspath(store_path) and "r" in mode:
            raise PermissionError(13, "The process cannot access the file", store_path)
        return real_open(file, mode, *a, **k)
    w._arr_store = None
    monkeypatch.setattr(builtins, "open", locked)
    w._write_session(p.working_path, working=True)
    monkeypatch.setattr(builtins, "open", real_open)
    assert json.loads(dest.read_text(encoding="utf-8"))["written_by"] == "1.4.2"
    _autosave(w)                                   # the store is readable again
    assert json.loads(dest.read_text(encoding="utf-8"))["written_by"] == "1.4.2"
    assert _read(store_path)["pre_1_4_3"] == str(dest)


# -- the folder's lock ------------------------------------------------------------------

def _content(w):
    _rename(w, "Mine")
    _autosave(w)


def _new_file(w):
    w._write_session(w._active_layout_path)


def _shared_again(w):
    """The one retry of a Share that a record undid."""
    w._arr_actions._put_back(w._project_mgr.active, w._active_layout_path, {
        "stem": "Main", "key": _key(w._intent_now(), at=A.stamp([]), by="HERE"),
        "blobs": w._arr_actions._live_blobs()})


@pytest.mark.parametrize("write", [
    _content, _new_file, _shared_again,
    lambda w: w._arr_actions.share(replace=True, ask=False)],
    ids=["autosave", "whole", "retry", "share"])
def test_a_layout_write_keeps_what_was_written_while_it_waited(
        qapp, make_window, tmp_path, monkeypatch, write):
    """Every write of a layout keeps a part of the file. So it reads the file with the
    folder's lock held, and what a sync or a record puts there is before that read or
    after the write, never between them."""
    import threading
    from ferrodac.core import projectlock
    monkeypatch.setattr(projectlock.ProjectLock, "PATIENCE", 20)
    w, _hub, p = _hub_bench(qapp, make_window, tmp_path, {"Main": _file()})
    path, held = p.layout_path("Main"), threading.Event()
    assert w._active_layout_path == path
    before = open(path, "rb").read()

    def colleague():
        with projectlock.project_lock(p.path).hold("a record"):
            doc = {**_read(path), "later": 1}
            held.set()
            time.sleep(0.2)
            _write(path, doc)

    t = threading.Thread(target=colleague)
    t.start()
    assert held.wait(5)
    write(w)
    t.join()
    now = _read(path)
    assert now.pop("later") == 1
    assert now != json.loads(before)
