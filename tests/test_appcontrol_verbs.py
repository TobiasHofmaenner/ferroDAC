"""Batch 1 control-surface verbs dispatched against a REAL MainWindow.

sources / layout-routing / tags / docs — each verb is exercised end-to-end through
ControlSurface.dispatch (scope + destructive gates included) against the true model
objects, asserting the real return contracts and that nothing non-JSON-able leaks.
Marked `ui` (they build Qt) so the lightweight CI gate can skip them.
"""

import json
import os

import pytest

from ferrodac.core.control import ControlError, ScopeError
from ferrodac.core.reading import STATUS_FAILED, STATUS_UNDERRANGE, Reading
from ferrodac.ui.workspace import SourcePort


def assert_json_able(value):
    json.dumps(value)   # raises if a QObject/QImage/set/dataclass leaked through
    return value


# -- sources -----------------------------------------------------------------
@pytest.mark.ui
def test_source_list_serializes_the_real_port_catalog(control_surface):
    w, s = control_surface
    w.dashboard._sources["dev0/temp"] = SourcePort(
        "dev0/temp", "Temp", "float", "K", "PSU 1", "device")
    w.dashboard._sources["cam0/frame"] = SourcePort(
        "cam0/frame", "Frame", "image", "", "Cam 0", "device")

    listing = assert_json_able(s.dispatch("source.list", scope="read"))
    assert isinstance(listing, list)
    by_key = {e["key"]: e for e in listing}
    assert "dev0/temp" in by_key and "cam0/frame" in by_key
    assert by_key["dev0/temp"] == {
        "key": "dev0/temp", "name": "Temp", "dtype": "float", "unit": "K",
        "origin": "PSU 1", "kind": "device", "online": True}
    assert by_key["cam0/frame"]["dtype"] == "image"


@pytest.mark.ui
def test_source_read_joins_value_with_meta_and_guards_non_scalars(control_surface):
    w, s = control_surface
    w.dashboard._sources["dev0/temp"] = SourcePort(
        "dev0/temp", "Temp", "float", "K", "PSU 1", "device")
    w.dashboard._sources["cam0/frame"] = SourcePort(
        "cam0/frame", "Frame", "image", "", "Cam 0", "device")

    empty = assert_json_able(s.dispatch("source.read", {"key": "dev0/temp"}, scope="read"))
    assert empty == {"key": "dev0/temp", "name": "Temp", "unit": "K",
                     "dtype": "float", "value": None, "t": None,
                     "status": None, "status_text": ""}

    # Reading(device, source, t, value) -> key "device/source"
    w.dashboard.engine.publish(Reading("dev0", "temp", 123.0, 3.5))
    w.dashboard.engine.publish(Reading("cam0", "frame", 124.0, object()))  # image payload
    w.dashboard.engine.bus.drain()

    one = assert_json_able(s.dispatch("source.read", {"key": "dev0/temp"}, scope="read"))
    assert one["value"] == 3.5 and one["t"] == 123.0
    assert one["unit"] == "K" and one["dtype"] == "float"
    assert one["status"] == 0 and one["status_text"] == ""

    # an image source's Reading.value is NOT JSON-able — the verb must return a type
    # descriptor, never the raw payload; assert_json_able proves nothing leaked
    img = assert_json_able(s.dispatch("source.read", {"key": "cam0/frame"}, scope="read"))
    assert img["value"] == {"type": "image"}

    allv = assert_json_able(s.dispatch("source.read", scope="read"))
    keys = {e["key"] for e in allv}
    assert "dev0/temp" in keys and "cam0/frame" not in keys

    with pytest.raises(ControlError):
        s.dispatch("source.read", {"key": "nope/nope"}, scope="read")


@pytest.mark.ui
def test_source_read_nan_reads_as_null_not_a_crash(control_surface):
    # a float source whose latest reading is NaN (e.g. an offline channel) must read
    # as JSON null — a raw NaN would 500 the API response (Starlette allow_nan=False).
    w, s = control_surface
    w.dashboard._sources["dev0/t"] = SourcePort(
        "dev0/t", "T", "float", "K", "Dev", "device")
    w.dashboard.engine.publish(Reading("dev0", "t", 100.0, float("nan")))
    w.dashboard.engine.bus.drain()
    out = s.dispatch("source.read", {"key": "dev0/t"}, scope="read")
    assert out["value"] is None                 # NaN -> null, not a non-finite float
    w.dashboard.engine.publish(Reading("dev0", "t", 101.0, float("inf")))
    w.dashboard.engine.bus.drain()
    assert s.dispatch("source.read", {"key": "dev0/t"}, scope="read")["value"] is None


@pytest.mark.ui
def test_source_read_says_why_a_reading_has_no_value(control_surface):
    # a gauge below its range (TPG 256 A PRx status 1) vs. a failed read: both read
    # as null, and status / status_text tell an assistant which one it is
    w, s = control_surface
    w.dashboard._sources["tpg/ch5"] = SourcePort(
        "tpg/ch5", "CH5", "float", "mbar", "TPG 256 A", "device")
    w.dashboard._sources["tpg/ch1"] = SourcePort(
        "tpg/ch1", "CH1", "float", "mbar", "TPG 256 A", "device")
    w.dashboard.engine.publish(Reading("tpg", "ch5", 100.0, float("nan"), STATUS_UNDERRANGE))
    w.dashboard.engine.publish(Reading("tpg", "ch1", 100.0, float("nan"), STATUS_FAILED))
    w.dashboard.engine.bus.drain()
    ch5 = assert_json_able(s.dispatch("source.read", {"key": "tpg/ch5"}, scope="read"))
    assert ch5["value"] is None
    assert ch5["status"] == STATUS_UNDERRANGE and ch5["status_text"] == "Underrange"
    ch1 = assert_json_able(s.dispatch("source.read", {"key": "tpg/ch1"}, scope="read"))
    assert ch1["value"] is None and ch1["status"] == 1 and ch1["status_text"] == ""
    allv = {e["key"]: e for e in s.dispatch("source.read", scope="read")}
    assert allv["tpg/ch5"]["status_text"] == "Underrange"
    verb = next(v for v in s.describe("read")["verbs"] if v["name"] == "source.read")
    assert "status_text" in verb["returns"]


# -- layout routing ----------------------------------------------------------
@pytest.mark.ui
def test_layout_route_and_routes_dispatch(control_surface):
    w, s = control_surface
    db = w.dashboard
    db._sources["dev/temp"] = SourcePort(
        "dev/temp", "Temperature", "float", "°C", "dev", "device")
    pid = db.add_panel("chart")

    out = assert_json_able(
        s.dispatch("layout.route",
                   {"source_key": "dev/temp", "sink_key": pid}, scope="control"))
    assert out["ok"] is True and out["attached"] is True
    assert out["routed"] == [pid]                    # sorted list, JSON-able (not a set)
    assert pid in db.routed("dev/temp")

    routes = assert_json_able(s.dispatch("layout.routes", scope="read"))
    assert routes.get("dev/temp") == [pid]

    with pytest.raises(ScopeError):
        s.dispatch("layout.route",
                   {"source_key": "dev/temp", "sink_key": pid}, scope="read")
    with pytest.raises(ControlError):
        s.dispatch("layout.route", {"source_key": "dev/temp"}, scope="control")

    out2 = assert_json_able(
        s.dispatch("layout.unroute",
                   {"source_key": "dev/temp", "sink_key": pid}, scope="control"))
    assert out2["ok"] is True and out2["routed"] == [] and out2["attached"] is False
    assert pid not in db.routed("dev/temp")
    assert "dev/temp" not in s.dispatch("layout.routes", scope="read")


@pytest.mark.ui
def test_layout_remove_panel_is_destructive_and_drops_routes(control_surface):
    w, s = control_surface
    db = w.dashboard
    db._sources["dev/temp"] = SourcePort(
        "dev/temp", "Temperature", "float", "°C", "dev", "device")
    pid = db.add_panel("chart")
    s.dispatch("layout.route",
               {"source_key": "dev/temp", "sink_key": pid}, scope="control")
    assert pid in db.routed("dev/temp")

    # destructive: rejected without confirm, even at the required control scope
    with pytest.raises(ScopeError):
        s.dispatch("layout.remove_panel", {"panel_id": pid}, scope="control")
    with pytest.raises(ScopeError):
        s.dispatch("layout.remove_panel", {"panel_id": pid}, scope="read", confirm=True)

    out = assert_json_able(
        s.dispatch("layout.remove_panel", {"panel_id": pid},
                   scope="control", confirm=True))
    assert out == {"ok": True, "removed": pid}
    assert db.panel(pid) is None
    assert pid not in db.routed("dev/temp")

    with pytest.raises(ControlError):
        s.dispatch("layout.remove_panel", {"id": "nope-999"},
                   scope="control", confirm=True)


@pytest.mark.ui
def test_layout_verbs_are_self_described(control_surface):
    _w, s = control_surface
    verbs = {v["name"]: v for v in s.describe()["verbs"]}
    assert verbs["layout.route"]["kind"] == "command"
    assert verbs["layout.route"]["scope"] == "control"
    assert verbs["layout.routes"]["kind"] == "query"
    assert verbs["layout.routes"]["scope"] == "read"
    assert verbs["layout.remove_panel"]["destructive"] is True
    read_verbs = {v["name"] for v in s.describe(scope="read")["verbs"]}
    assert "layout.remove_panel" not in read_verbs
    assert "layout.routes" in read_verbs


@pytest.mark.ui
def test_layout_rename_panel(control_surface):
    w, s = control_surface
    pid = w.dashboard.add_panel("chart")
    out = assert_json_able(
        s.dispatch("layout.rename_panel", {"panel_id": pid, "title": "Battery V"},
                   scope="control"))
    assert out == {"ok": True, "panel_id": pid, "title": "Battery V"}
    assert w.dashboard.panel(pid).title == "Battery V"          # canonical title updated
    got = {p["id"]: p["title"] for p in s.dispatch("layout.get", scope="read")["panels"]}
    assert got[pid] == "Battery V"                              # persisted in the layout

    with pytest.raises(ControlError):                           # title required
        s.dispatch("layout.rename_panel", {"panel_id": pid}, scope="control")
    with pytest.raises(ControlError):                           # unknown panel
        s.dispatch("layout.rename_panel", {"panel_id": "nope", "title": "x"}, scope="control")
    with pytest.raises(ScopeError):
        s.dispatch("layout.rename_panel", {"panel_id": pid, "title": "x"}, scope="read")


@pytest.mark.ui
def test_export_csv_and_window(control_surface, tmp_path):
    w, s = control_surface
    if getattr(w, "resolver", None) is None:
        pytest.skip("no resolver/durable store in this build")
    w.dashboard._sources["dev/x"] = SourcePort(
        "dev/x", "X", "float", "µV", "Dev", "device")
    # one in-window sample straight into the RAM tier (deterministic: no worker pump)
    w.history.feed([Reading("dev", "x", 1005.0, 3.5)])

    # export.csv (read) -> data.csv text over a window
    out = assert_json_able(
        s.dispatch("export.csv", {"t0": 1000.0, "t1": 1010.0}, scope="read"))
    assert out["t0"] == 1000.0 and out["t1"] == 1010.0
    assert isinstance(out["csv"], str)
    # data.csv is written utf-8-sig; the verb reads it back without the BOM character
    assert out["csv"] and not out["csv"].startswith("\ufeff")
    assert out["csv"].startswith("time_iso,time_epoch_s,")  # header written
    assert "[µV]" in out["csv"]

    # export.window (control) -> a self-contained bundle on disk
    dest = str(tmp_path / "bundle")
    out2 = assert_json_able(
        s.dispatch("export.window", {"t0": 1000.0, "t1": 1010.0, "dest": dest},
                   scope="control"))
    assert out2["dest"] == dest and out2["manifest"].get("ferrodac_export")
    assert os.path.isfile(os.path.join(dest, "manifest.json"))

    with pytest.raises(ScopeError):                        # export.window is control
        s.dispatch("export.window", {"dest": dest}, scope="read")
    verbs = {v["name"]: v for v in s.describe()["verbs"]}
    assert verbs["export.csv"]["kind"] == "query" and verbs["export.csv"]["scope"] == "read"
    assert verbs["export.window"]["scope"] == "control"


@pytest.mark.ui
def test_export_verbs_fail_loudly_on_hub_data_they_could_not_read(control_surface,
                                                                   tmp_path):
    """DESIGN §22 I-16: export.csv / export.window name the channel and the span a hub
    read failed on, and stop on a hub coverage they could not fetch for a source only
    the hub holds — before, export.csv returned a CSV without that source's data (the
    manifest warning it wrote was dropped). export.csv now also returns the warnings."""
    from ferrodac.net.readtier import HubReadError
    w, s = control_surface
    if getattr(w, "resolver", None) is None:
        pytest.skip("no resolver/durable store in this build")

    class Hub:                                         # GetCoverage / ReadRaw fail
        cov_down = True

        def coverage(self, series):
            return [(1002.0, 1008.0)] if series == "hub/y" else []

        def coverage_strict(self, series):
            if self.cov_down:
                raise HubReadError(f"hub coverage of {series}: UNAVAILABLE")
            return self.coverage(series)

        def cached_coverage(self, series):
            return []

        def query(self, series, t0, t1, max_points=2000):
            return [], []

        def read_raw(self, series, t0, t1):
            return [], []

        def read_raw_bulk(self, series, t0, t1):
            raise HubReadError(f"hub read of {series}: DEADLINE_EXCEEDED",
                               series=series, span=(t0, t1))

    hub = Hub()
    w.resolver.set_remote(hub)
    try:
        # a colleague's channel (announced on the hub) on a chart here: watched
        w.dashboard._sources["hub/y"] = SourcePort(
            "hub/y", "Foreline", "float", "mbar", "Hub", "remote")
        w.dashboard.set_route("hub/y", w.dashboard.add_panel("chart"), True)
        with pytest.raises(ControlError) as ei:
            s.dispatch("export.csv", {"t0": 1000.0, "t1": 1010.0}, scope="read")
        assert "Foreline · Hub (hub/y)" in str(ei.value)
        assert "the hub could not be reached, so Foreline · Hub (hub/y)" in str(ei.value)
        from ferrodac.store.exportcheck import span_text
        hub.cov_down = False
        with pytest.raises(ControlError) as ei:
            s.dispatch("export.window", {"t0": 1000.0, "t1": 1010.0,
                                         "dest": str(tmp_path / "b")}, scope="control")
        assert "Foreline · Hub (hub/y)" in str(ei.value)
        assert span_text(1002.0, 1008.0) in str(ei.value)
        assert not (tmp_path / "b").exists()           # what it wrote is removed
        # 'sources': an assistant exports this PC's own channels while the hub is
        # unreachable (before: every export.csv errored until the hub was back)
        w.dashboard._sources["dev/x"] = SourcePort(
            "dev/x", "X", "float", "µV", "Dev", "device")
        w.history.feed([Reading("dev", "x", 1005.0, 3.5)])
        hub.cov_down = True
        out = s.dispatch("export.csv", {"t0": 1000.0, "t1": 1010.0,
                                        "sources": ["dev/x"]}, scope="read")
        assert "[µV]" in out["csv"] and "Foreline" not in out["csv"]
        with pytest.raises(ControlError, match="no such source to export: nope/z"):
            s.dispatch("export.csv", {"t0": 1000.0, "t1": 1010.0,
                                      "sources": ["nope/z"]}, scope="read")
        hub.cov_down = False
        del w.dashboard._sources["hub/y"]
        w.dashboard._sources["dev/x"] = SourcePort(
            "dev/x", "X", "float", "µV", "Dev", "device")
        w.history.feed([Reading("dev", "x", 1005.0, 3.5)])
        out = s.dispatch("export.csv", {"t0": 1000.0, "t1": 1010.0}, scope="read")
        assert out["warnings"] == [] and "[µV]" in out["csv"]
    finally:
        w.resolver.clear_remote()


@pytest.mark.ui
def test_export_window_without_a_dest_never_overwrites_an_earlier_call(control_surface):
    """export.window's default folder was ferrodac_export_<stamp of t1>: two exports of
    one window — this PC's channels, then the hub's, as its 'sources' invites — went
    into one folder, the second's data.csv and manifest.json over the first's, both
    calls returning that folder. Each call has a folder of its own now."""
    import shutil
    w, s = control_surface
    if getattr(w, "resolver", None) is None:
        pytest.skip("no resolver/durable store in this build")
    db = w.dashboard
    db._sources["dev/x"] = SourcePort("dev/x", "Chamber", "float", "mbar", "Bench", "device")
    db._sources["dev/y"] = SourcePort("dev/y", "Foreline", "float", "mbar", "Bench",
                                      "device")
    w.history.feed([Reading("dev", "x", 1005.0, 3.5), Reading("dev", "y", 1005.0, 7.5)])
    a = s.dispatch("export.window", {"t0": 1000.0, "t1": 1010.0, "sources": ["dev/x"]},
                   scope="control")
    b = s.dispatch("export.window", {"t0": 1000.0, "t1": 1010.0, "sources": ["dev/y"]},
                   scope="control")
    try:
        assert a["dest"] != b["dest"]
        with open(os.path.join(a["dest"], "data.csv"), encoding="utf-8-sig") as fh:
            head = fh.readline()
        assert "Chamber" in head and "Foreline" not in head, head
        with open(os.path.join(a["dest"], "manifest.json"), encoding="utf-8") as fh:
            assert [x["key"] for x in json.load(fh)["sources"]] == ["dev/x"]
    finally:
        for d in (a["dest"], b["dest"]):
            shutil.rmtree(d, ignore_errors=True)


@pytest.mark.ui
def test_export_verbs_stop_only_for_the_hub_channels_shown_or_asked_for(control_surface):
    """A trend cursor's output (stored nowhere) and a hub-catalog channel nothing
    shows stopped export.csv while the hub was unreachable ("only the hub holds
    it"); they are warnings now. A catalog channel the assistant asks for by name
    still stops it: only the hub may hold it."""
    from ferrodac.net.readtier import HubReadError
    w, s = control_surface
    if getattr(w, "resolver", None) is None:
        pytest.skip("no resolver/durable store in this build")
    db = w.dashboard

    class Hub:                                         # attached, unreachable
        def coverage(self, series):
            return []

        def coverage_strict(self, series):
            raise HubReadError(f"hub coverage of {series}: UNAVAILABLE")

        def cached_coverage(self, series):
            return []

        def query(self, *a, **k):
            return [], []

        def read_raw(self, *a, **k):
            return [], []

    db._sources["dev/x"] = SourcePort("dev/x", "Chamber", "float", "mbar", "Bench 1",
                                      "device")
    db._sources["bench3/tc"] = SourcePort("bench3/tc", "TC 3", "float", "K", "",
                                          "historic", online=False)
    cur = SourcePort("cur/cur9", "m/z 28", "float", "A", "Cursor", "virtual")
    cur.proc_id = "cur9"
    db._sources["cur/cur9"] = cur
    db.set_route("cur/cur9", db.add_panel("chart"), True)   # the trend on a chart
    w.history.feed([Reading("dev", "x", 1005.0, 3.5)])
    w.resolver.set_remote(Hub())
    try:
        out = s.dispatch("export.csv", {"t0": 1000.0, "t1": 1010.0}, scope="read")
        assert "[mbar]" in out["csv"]
        assert {x.split(":")[0] for x in out["warnings"]} >= {"cur/cur9", "bench3/tc"}
        with pytest.raises(ControlError, match=r"TC 3 \(bench3/tc\)"):
            s.dispatch("export.csv", {"t0": 1000.0, "t1": 1010.0,
                                      "sources": ["dev/x", "bench3/tc"]}, scope="read")
    finally:
        w.resolver.clear_remote()


@pytest.mark.ui
def test_record_start_stop_status(control_surface):
    w, s = control_surface
    if getattr(w, "_recording", None) is None:
        pytest.skip("no recording controller in this build")

    st = assert_json_able(s.dispatch("record.status", scope="read"))
    assert st["available"] is True and st["recording"] is False

    out = assert_json_able(
        s.dispatch("record.start", {"label": "anneal step 1"}, scope="control"))
    assert out["ok"] is True and out["recording"] is True and out["mid"]
    assert out["label"] == "anneal step 1" and w._recording.recording is True
    m = w.dashboard.markers.get(out["mid"])                # the REC marker is a tag
    assert m is not None and m.label == "anneal step 1" and m.kind == "recording"

    with pytest.raises(ControlError):                      # already recording
        s.dispatch("record.start", {}, scope="control")
    assert s.dispatch("record.status", scope="read")["mid"] == out["mid"]

    out2 = assert_json_able(s.dispatch("record.stop", {}, scope="control"))
    assert out2["ok"] is True and out2["recording"] is False and out2["mid"] == out["mid"]
    assert w._recording.recording is False
    assert w.dashboard.markers.get(out["mid"]).t_end is not None    # span closed

    with pytest.raises(ControlError):                      # not recording
        s.dispatch("record.stop", {}, scope="control")
    with pytest.raises(ScopeError):
        s.dispatch("record.start", {}, scope="read")


@pytest.mark.ui
def test_device_add_errors_on_unavailable_id(control_surface):
    """device.add on an id that isn't discovered raises (not a silent ok:true no-op, #6)."""
    w, s = control_surface
    with pytest.raises(ControlError):
        s.dispatch("device.add", {"instance_id": "lsc:nope"}, scope="control")


@pytest.mark.ui
def test_device_remove_remote_registered_and_guards(control_surface):
    w, s = control_surface
    verbs = {v["name"]: v for v in s.describe()["verbs"]}
    assert "device.remove_remote" in verbs
    assert verbs["device.remove_remote"]["scope"] == "control"
    assert verbs["device.remove_remote"]["destructive"] is True
    # destructive → needs confirm; then, not connected to a hub → a clear error
    with pytest.raises(ScopeError):
        s.dispatch("device.remove_remote", {"uuid": "nope"}, scope="control")
    with pytest.raises(ControlError):
        s.dispatch("device.remove_remote", {"uuid": "nope"}, scope="control", confirm=True)


@pytest.mark.ui
def test_device_remote_list_and_add_remote(control_surface):
    """device.remote_list enumerates the hub's remote devices (addable + active); device.add_remote
    routes the onboard to the owning client (request_add_remote) and validates the id."""
    from ferrodac.core.device import DeviceDescriptor, Interface, Status

    w, s = control_surface
    verbs = {v["name"]: v for v in s.describe()["verbs"]}
    assert verbs["device.remote_list"]["scope"] == "read"        # a read query
    assert verbs["device.add_remote"]["scope"] == "control"
    assert verbs["device.add_remote"]["destructive"] is False    # adding is not destructive

    # not connected to a hub → a clear error (not a silent empty result)
    with pytest.raises(ControlError):
        s.dispatch("device.remote_list", scope="read")
    with pytest.raises(ControlError):
        s.dispatch("device.add_remote", {"agent_id": "a", "instance_id": "b"}, scope="control")

    class _FakeHub:
        connected = True

        def __init__(self):
            self.added = []

        def remote_available(self):
            return {"ferrodac@rig-1": [DeviceDescriptor(
                instance_id="lsc:1", driver="lsc", name="LSC",
                interface=Interface(kind="hub"), status=Status.DISCOVERED)]}

        def active_remote(self):
            return {"ferrodac@rig-1": [("uuid-xyz", DeviceDescriptor(
                instance_id="psu:1", driver="psu", name="PSU", uuid="uuid-xyz",
                interface=Interface(kind="hub"), status=Status.CONNECTED))]}

        def request_add_remote(self, aid, iid):
            self.added.append((aid, iid))

        def disconnect(self):
            pass                                # MainWindow.closeEvent calls this on teardown

    w.hub = _FakeHub()
    listed = assert_json_able(s.dispatch("device.remote_list", scope="read"))
    assert [d["instance_id"] for d in listed["available"]] == ["lsc:1"]
    assert listed["available"][0]["agent_id"] == "ferrodac@rig-1"       # grouped by client
    assert listed["active"][0]["uuid"] == "uuid-xyz"                    # active remote (removable)

    out = s.dispatch("device.add_remote",
                     {"agent_id": "ferrodac@rig-1", "instance_id": "lsc:1"}, scope="control")
    assert out["ok"] and out["requested"]["instance_id"] == "lsc:1"
    assert w.hub.added == [("ferrodac@rig-1", "lsc:1")]                 # routed to the owning client

    # an id that isn't offered errors (no silent no-op — issue #6 shape)
    with pytest.raises(ControlError):
        s.dispatch("device.add_remote",
                   {"agent_id": "ferrodac@rig-1", "instance_id": "ghost"}, scope="control")


@pytest.mark.ui
def test_unified_sink_control_local_and_remote(control_surface):
    """sink.list unifies local + remote control sinks, and sink.set / device.set_sink write to
    BOTH: a local sink via the manager, a remote (hub) sink via the dashboard's send_command —
    the fix for 'LLM can't vent the remote LSC'."""
    from ferrodac.ui.workspace import SinkPort

    w, s = control_surface
    w.dashboard._sinks["psu:1#enable"] = SinkPort(
        "psu:1#enable", "Enable", "bool", "", "PSU", "device",
        device_id="psu:1", sink_id="enable", remote=False)
    w.dashboard._sinks["lsc-uuid#vent"] = SinkPort(
        "lsc-uuid#vent", "Vent", "action", "", "LSC", "device",
        device_id="lsc-uuid", sink_id="vent", remote=True)

    listed = {d["key"]: d for d in assert_json_able(s.dispatch("sink.list", scope="read"))}
    assert listed["psu:1#enable"]["location"] == "local"
    assert listed["lsc-uuid#vent"]["location"] == "remote"      # both in ONE unified list

    # a LOCAL sink routes to the manager (spy write_sync so no real device is needed)
    local = []
    w.manager.write_sync = lambda iid, sid, val: (local.append((iid, sid, val)), (True, ""))[1]
    out = s.dispatch("sink.set", {"key": "psu:1#enable", "value": True}, scope="control")
    assert out["location"] == "local" and local == [("psu:1", "enable", True)]

    # a REMOTE sink routes over the hub (send_command), by KEY and by device.set_sink alike
    sent = []
    w.dashboard.send_command = lambda did, sid, val: sent.append((did, sid, val))
    out = s.dispatch("sink.set", {"key": "lsc-uuid#vent"}, scope="control")   # an ACTION: no value
    assert out["location"] == "remote" and sent == [("lsc-uuid", "vent", None)]
    s.dispatch("device.set_sink", {"instance_id": "lsc-uuid", "sink_id": "vent"}, scope="control")
    assert sent[-1] == ("lsc-uuid", "vent", None)                # device.set_sink is remote-aware too

    # a remote write with no hub link is a clear error, not a silent no-op
    w.dashboard.send_command = None
    with pytest.raises(ControlError):
        s.dispatch("sink.set", {"key": "lsc-uuid#vent"}, scope="control")
    # sink.set needs control scope; an unknown key errors
    with pytest.raises(ScopeError):
        s.dispatch("sink.set", {"key": "psu:1#enable", "value": False}, scope="read")
    with pytest.raises(ControlError):
        s.dispatch("sink.set", {"key": "nope#x", "value": 1}, scope="control")


@pytest.mark.ui
def test_sink_set_validates_values_local_and_remote(control_surface):
    """The sink-value contract holds on BOTH sides of sink.set / device.set_sink: a local
    write is coerced by the device (a rejected value never lands), and a remote one is
    canonicalized HERE before the wire (so 'off' goes as a real false, not the string an
    older agent would read as truthy) and echoed back canonical."""
    from ferrodac.core.device import Param, Sink, SinkKind
    from ferrodac.devices.fake import FakePowerSupply

    w, s = control_surface
    dev = FakePowerSupply.discover()[0]
    w.manager._active[dev.instance_id] = dev
    iid = dev.instance_id

    def set_local(sink_id, value):
        return s.dispatch("device.set_sink",
                          {"instance_id": iid, "sink_id": sink_id, "value": value},
                          scope="control")

    set_local("enable", "on")
    assert dev._sink_values["enable"] is True
    set_local("enable", "false")
    assert dev._sink_values["enable"] is False            # bool('false') would be True
    with pytest.raises(ControlError):
        set_local("enable", "maybe")
    assert dev._sink_values["enable"] is False            # unchanged
    with pytest.raises(ControlError):
        set_local("voltage", "nan")
    assert dev._sink_values["voltage"] == 5.0             # never clamped to full scale
    set_local("voltage", "12")
    assert dev._sink_values["voltage"] == 12.0

    w.dashboard.add_remote_device(
        "r-uuid", "Remote PSU", [("v", "V", "float", "V")],
        [Sink(id="en", name="Enable", kind=SinkKind.TOGGLE),
         Sink(id="sp", name="Set V", kind=SinkKind.SETPOINT,
              params=(Param("v", unit="V", minimum=0.0, maximum=30.0),))])
    sent = []
    w.dashboard.send_command = lambda did, sid, val: sent.append((did, sid, val))
    out = assert_json_able(
        s.dispatch("sink.set", {"key": "r-uuid#en", "value": "off"}, scope="control"))
    assert sent == [("r-uuid", "en", False)] and sent[0][2] is False
    assert out["value"] is False and out["location"] == "remote"   # the canonical echo
    with pytest.raises(ControlError):
        s.dispatch("sink.set", {"key": "r-uuid#sp", "value": "nan"}, scope="control")
    assert sent == [("r-uuid", "en", False)]               # nothing more went out


@pytest.mark.ui
def test_device_list_folds_in_remote_devices(control_surface):
    """device.list is unified: local devices are location:'local'; a connected hub's remote
    devices appear alongside them tagged location:'remote'."""
    from ferrodac.core.device import DeviceDescriptor, Interface, Status

    w, s = control_surface

    class _FakeHub:
        connected = True

        def active_remote(self):
            return {"ferrodac@rig-1": [("lsc-uuid", DeviceDescriptor(
                instance_id="lsc:0001", driver="lsc", name="LSC", uuid="lsc-uuid",
                interface=Interface(kind="hub"), status=Status.CONNECTED))]}

        def remote_available(self):
            return {}

        def disconnect(self):
            pass

    w.hub = _FakeHub()
    out = assert_json_able(s.dispatch("device.list", scope="read"))
    locs = {d["name"]: d["location"] for d in out["active"]}
    assert locs.get("LSC") == "remote"                 # the remote device is IN device.list
    assert all(d.get("location") in ("local", "remote") for d in out["active"])
    # device.get resolves the remote device too
    got = s.dispatch("device.get", {"instance_id": "lsc-uuid"}, scope="read")
    assert got["location"] == "remote" and got["name"] == "LSC"


# -- tags --------------------------------------------------------------------
@pytest.mark.ui
def test_tag_update_edits_metadata_against_real_markers(control_surface):
    w, s = control_surface
    mid = w.dashboard.markers.add(1000.0, label="old", comment="", severity="info")
    out = assert_json_able(s.dispatch(
        "tag.update",
        {"id": mid, "label": "new", "comment": "hi",
         "severity": "warn", "color": "#123456"}, scope="control"))
    assert out["id"] == mid
    assert out["label"] == "new" and out["comment"] == "hi"
    assert out["severity"] == "warn" and out["color"] == "#123456"
    m = w.dashboard.markers.get(mid)
    assert m.label == "new" and m.comment == "hi"
    assert m.severity == "warn" and m.color == "#123456"


@pytest.mark.ui
def test_tag_update_partial_leaves_other_fields(control_surface):
    w, s = control_surface
    mid = w.dashboard.markers.add(1000.0, label="keep", comment="orig", severity="info")
    s.dispatch("tag.update", {"id": mid, "comment": "changed"}, scope="control")
    m = w.dashboard.markers.get(mid)
    assert m.comment == "changed" and m.label == "keep" and m.severity == "info"


@pytest.mark.ui
def test_tag_update_scope_and_error_contracts(control_surface):
    w, s = control_surface
    mid = w.dashboard.markers.add(1000.0, label="x")
    with pytest.raises(ScopeError):
        s.dispatch("tag.update", {"id": mid, "label": "y"}, scope="read")
    with pytest.raises(ControlError):
        s.dispatch("tag.update", {"label": "y"}, scope="control")
    with pytest.raises(ControlError):
        s.dispatch("tag.update", {"id": "nope", "label": "y"}, scope="control")
    with pytest.raises(ControlError):
        s.dispatch("tag.update", {"id": mid}, scope="control")
    with pytest.raises(ControlError):
        s.dispatch("tag.update", {"id": mid, "severity": "boom"}, scope="control")


@pytest.mark.ui
def test_tag_update_allows_editing_immutable_tag_metadata(control_surface):
    w, s = control_surface
    # a MEDIA tag is immutable (its TIME is pinned) — but its metadata stays editable
    mid = w.dashboard.markers.add(1000.0, label="photo", kind="media")
    assert w.dashboard.markers.get(mid).immutable is True
    out = s.dispatch("tag.update", {"id": mid, "label": "renamed"}, scope="control")
    assert out["label"] == "renamed"
    m = w.dashboard.markers.get(mid)
    assert m.label == "renamed" and m.immutable is True


@pytest.mark.ui
def test_tag_remove_tombstones_against_real_markers(control_surface):
    w, s = control_surface
    mid = w.dashboard.markers.add(1000.0, label="doomed")
    out = assert_json_able(
        s.dispatch("tag.remove", {"id": mid}, scope="control", confirm=True))
    assert out == {"ok": True, "id": mid}
    # get() hides it (tombstone) but raw() still holds it with deleted=True
    assert w.dashboard.markers.get(mid) is None
    assert w.dashboard.markers.raw(mid).deleted is True


@pytest.mark.ui
def test_tag_remove_is_destructive_and_scoped(control_surface):
    w, s = control_surface
    mid = w.dashboard.markers.add(1000.0, label="doomed")
    with pytest.raises(ScopeError):
        s.dispatch("tag.remove", {"id": mid}, scope="control")
    assert w.dashboard.markers.get(mid) is not None
    with pytest.raises(ScopeError):
        s.dispatch("tag.remove", {"id": mid}, scope="read", confirm=True)
    with pytest.raises(ControlError):
        s.dispatch("tag.remove", {"id": "nope"}, scope="control", confirm=True)


# -- docs --------------------------------------------------------------------
@pytest.mark.ui
def test_doc_append_get_list_roundtrip_on_readme(control_surface):
    w, s = control_surface
    proj = w._project_mgr.active
    assert proj is not None

    out = assert_json_able(
        s.dispatch("doc.append", {"text": "\n## Observation\nspike at t=3\n"},
                   scope="control"))
    assert out["ok"] is True and out["name"] == "README.md"
    assert os.path.isfile(proj.readme_path)

    got = assert_json_able(s.dispatch("doc.get", {"name": "README.md"}, scope="read"))
    assert got["name"] == "README.md" and "spike at t=3" in got["text"]

    s.dispatch("doc.append", {"text": "## Observation 2\n"}, scope="control")
    got2 = s.dispatch("doc.get", {"name": "README.md"}, scope="read")
    assert "spike at t=3" in got2["text"] and "Observation 2" in got2["text"]

    listing = assert_json_able(s.dispatch("doc.list", scope="read"))
    assert any(d["name"] == "README.md" and d["kind"] == "readme" for d in listing)


@pytest.mark.ui
def test_doc_get_reads_docs_folder_guards_escape_and_scope(control_surface):
    w, s = control_surface
    proj = w._project_mgr.active

    ref = os.path.join(proj.docs_dir, "protocol.md")
    with open(ref, "w", encoding="utf-8") as fh:
        fh.write("step 1: calibrate\n")

    listing = s.dispatch("doc.list", scope="read")
    entry = next(d for d in listing if d["name"] == "protocol.md")
    assert entry["kind"] == "doc" and entry["ext"] == "md" and entry["path"] == ref

    got = assert_json_able(
        s.dispatch("doc.get", {"name": "docs/protocol.md"}, scope="read"))
    assert got["text"] == "step 1: calibrate\n"
    got2 = s.dispatch("doc.get", {"path": ref}, scope="read")
    assert got2["text"] == "step 1: calibrate\n"

    with pytest.raises(ControlError):
        s.dispatch("doc.get", {"name": "../../../../etc/passwd"}, scope="read")
    with pytest.raises(ControlError):
        s.dispatch("doc.get", {"name": "nope.md"}, scope="read")
    with pytest.raises(ScopeError):
        s.dispatch("doc.append", {"text": "x"}, scope="read")


@pytest.mark.ui
def test_doc_append_to_named_docs_file_stays_guarded(control_surface):
    w, s = control_surface
    proj = w._project_mgr.active
    out = assert_json_able(
        s.dispatch("doc.append", {"name": "docs/notes.md", "text": "line 1\n"},
                   scope="control"))
    assert out == {"ok": True, "name": "docs/notes.md"}
    assert os.path.isfile(os.path.join(proj.docs_dir, "notes.md"))
    got = s.dispatch("doc.get", {"name": "docs/notes.md"}, scope="read")
    assert got["text"] == "line 1\n"
    with pytest.raises(ControlError):
        s.dispatch("doc.append", {"name": "../evil.md", "text": "x"}, scope="control")


@pytest.mark.ui
def test_docs_require_an_active_project(control_surface):
    w, s = control_surface
    saved = w._project_mgr
    w._project_mgr = None
    try:
        for verb, payload, sc in (("doc.list", None, "read"),
                                  ("doc.get", {"name": "README.md"}, "read"),
                                  ("doc.append", {"text": "x"}, "control")):
            with pytest.raises(ControlError):
                s.dispatch(verb, payload, scope=sc)
    finally:
        w._project_mgr = saved


@pytest.mark.ui
def test_hub_connect_verb_calls_connect_to_hub(control_surface):
    """The hub.connect verb drives HubController.connect_to_hub (STQ-21: the old
    HubController.connect shadowed QObject.connect), with the roles defaulting on."""
    w, s = control_surface

    class _FakeHub:
        connected = False
        roles = (False, False)
        addr = ""

        def __init__(self):
            self.calls = []

        def connect_to_hub(self, addr, as_agent, as_viewer):
            self.calls.append((addr, as_agent, as_viewer))

        def disconnect(self):
            pass                                # MainWindow.closeEvent calls this on teardown

    w.hub = _FakeHub()
    out = s.dispatch("hub.connect", {"addr": "hub:50051"}, scope="control")
    assert out == {"ok": True, "addr": "hub:50051"}
    s.dispatch("hub.connect", {"addr": "hub:50051", "as_agent": False}, scope="control")
    assert w.hub.calls == [("hub:50051", True, True), ("hub:50051", False, True)]
