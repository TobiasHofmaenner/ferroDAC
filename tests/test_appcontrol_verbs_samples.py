"""The sample.* control verbs (DESIGN §18.2): list/get/add/update/remove/current/
set_current against a real offscreen MainWindow (the `control_surface` fixture)."""

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")

pytestmark = pytest.mark.ui


def _cur(s, **p):
    """sample.current's {id, name} (its 't' is checked separately)."""
    out = s.dispatch("sample.current", p, scope="read")
    assert isinstance(out["t"], float)
    return {"id": out["id"], "name": out["name"]}


def test_sample_verbs_round_trip(control_surface):
    from ferrodac.core.control import ControlError, ScopeError
    w, s = control_surface
    wafer = s.dispatch("sample.add", {"name": "Wafer", "fields": {"lot": 7}},
                       scope="control")
    assert wafer["name"] == "Wafer" and wafer["fields"] == {"lot": "7"}
    die = s.dispatch("sample.add", {"name": "Die", "parents": [wafer["id"]]},
                     scope="control")
    assert die["parents"] == [wafer["id"]]
    assert [x["name"] for x in s.dispatch("sample.list", scope="read")] == ["Die", "Wafer"]
    assert s.dispatch("sample.get", {"id": die["id"]}, scope="read")["name"] == "Die"

    upd = s.dispatch("sample.update", {"id": die["id"], "description": "diced"},
                     scope="control")
    assert upd["description"] == "diced" and upd["version"] > die["version"]
    with pytest.raises(ControlError, match="circular"):
        s.dispatch("sample.update", {"id": wafer["id"], "parents": [die["id"]]},
                   scope="control")
    with pytest.raises(ControlError, match="nothing to change"):
        s.dispatch("sample.update", {"id": wafer["id"]}, scope="control")
    with pytest.raises(ControlError):
        s.dispatch("sample.add", {"name": " "}, scope="control")
    with pytest.raises(ControlError):
        s.dispatch("sample.add", {"name": "x", "parents": "nope"}, scope="control")

    assert _cur(s) == {"id": None, "name": None}
    r = s.dispatch("sample.set_current", {"id": die["id"]}, scope="control")
    assert r["id"] == die["id"] and r["tag"]
    assert _cur(s) == {"id": die["id"], "name": "Die"}
    with pytest.raises(ControlError):
        s.dispatch("sample.set_current", {"id": "nope"}, scope="control")

    with pytest.raises(ScopeError):                          # destructive: needs confirm
        s.dispatch("sample.remove", {"id": die["id"]}, scope="control")
    assert s.dispatch("sample.remove", {"id": die["id"]}, scope="control",
                      confirm=True) == {"ok": True, "id": die["id"]}
    # the deleted sample was current: it is unmounted, and gone from list/get
    assert _cur(s) == {"id": None, "name": None}
    assert w.sample_chooser.current() is None
    with pytest.raises(ControlError):
        s.dispatch("sample.get", {"id": die["id"]}, scope="read")
    assert [x["name"] for x in s.dispatch("sample.list", scope="read")] == ["Wafer"]

    s.dispatch("sample.set_current", {"id": wafer["id"]}, scope="control")
    assert s.dispatch("sample.set_current", {"id": None}, scope="control") == \
        {"id": None, "tag": None}
    verbs = {v["name"]: v for v in s.describe()["verbs"]}
    assert verbs["sample.remove"]["destructive"] is True
    assert verbs["sample.list"]["kind"] == "query"
    assert all(verbs[n]["description"] for n in verbs if n.startswith("sample."))


def test_sample_current_at_a_data_time(control_surface):
    """sample.current {t}: which sample was mounted on THIS machine at t — before the
    mount nothing, during it the sample; a peer's span is never this machine's."""
    import json
    import time

    from ferrodac.core.control import ControlError
    w, s = control_surface
    a = s.dispatch("sample.add", {"name": "A"}, scope="control")
    b = s.dispatch("sample.add", {"name": "B"}, scope="control")
    before = time.time() - 0.5
    s.dispatch("sample.set_current", {"id": a["id"]}, scope="control")
    mid = time.time()
    time.sleep(0.01)
    s.dispatch("sample.set_current", {"id": b["id"]}, scope="control")
    after = time.time() + 0.5
    assert s.dispatch("sample.current", {"t": before}, scope="read") == \
        {"id": None, "name": None, "t": before}
    assert s.dispatch("sample.current", {"t": mid}, scope="read") == \
        {"id": a["id"], "name": "A", "t": mid}
    out = s.dispatch("sample.current", {"t": after}, scope="read")
    assert out == {"id": b["id"], "name": "B", "t": after}
    json.dumps(out, allow_nan=False)
    # a peer machine's open span (another origin) is data, not this machine's mount
    from ferrodac.core.samples import open_current
    open_current(w.dashboard.markers, a["id"], after + 10, name="A",
                 origin="ferrodac@elsewhere")
    assert _cur(s, t=after + 20)["id"] == b["id"]
    for bad in ("soon", float("nan"), True):
        with pytest.raises(ControlError, match="sample.current"):
            s.dispatch("sample.current", {"t": bad}, scope="read")
    verbs = {v["name"]: v for v in s.describe()["verbs"]}
    assert "t" in verbs["sample.current"]["params"]
    assert "t" in verbs["sample.current"]["returns"]
