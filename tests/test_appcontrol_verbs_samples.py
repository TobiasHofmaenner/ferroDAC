"""The sample.* control verbs (DESIGN §18.2): list/get/add/update/remove/current/
set_current against a real offscreen MainWindow (the `control_surface` fixture)."""

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("pyqtgraph")

pytestmark = pytest.mark.ui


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

    assert s.dispatch("sample.current", scope="read") == {"id": None, "name": None}
    r = s.dispatch("sample.set_current", {"id": die["id"]}, scope="control")
    assert r["id"] == die["id"] and r["tag"]
    assert s.dispatch("sample.current", scope="read") == {"id": die["id"], "name": "Die"}
    with pytest.raises(ControlError):
        s.dispatch("sample.set_current", {"id": "nope"}, scope="control")

    with pytest.raises(ScopeError):                          # destructive: needs confirm
        s.dispatch("sample.remove", {"id": die["id"]}, scope="control")
    assert s.dispatch("sample.remove", {"id": die["id"]}, scope="control",
                      confirm=True) == {"ok": True, "id": die["id"]}
    # the deleted sample was current: it is unmounted, and gone from list/get
    assert s.dispatch("sample.current", scope="read") == {"id": None, "name": None}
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
