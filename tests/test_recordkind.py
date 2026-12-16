"""core.recordkind: the LWW predicate and the durable JSON file (DESIGN §18.2)."""

from __future__ import annotations

import glob
import json
import os

import pytest

from ferrodac.core.recordkind import DurableJson, accepts, accepts_record


# (cur_version, cur_deleted, new_version, new_deleted) -> accepted
TABLE = [
    (None, False, 1, False, True),
    (None, False, 1, True, True),
    (2, False, 1, False, False),
    (2, False, 1, True, False),
    (2, True, 1, False, False),
    (2, False, 2, False, False),
    (2, False, 2, True, True),
    (2, True, 2, False, True),
    (2, True, 2, True, True),
    (2, False, 3, False, True),
    (2, True, 3, False, True),
    (2, False, 3, True, True),
]


@pytest.mark.parametrize("cv,cd,nv,nd,ok", TABLE)
def test_accepts_table(cv, cd, nv, nd, ok):
    assert accepts(cv, cd, nv, nd) is ok


@pytest.mark.parametrize("cv,cd,nv,nd,ok", TABLE)
def test_accepts_record_matches(cv, cd, nv, nd, ok):
    class R:
        def __init__(self, v, d):
            self.version, self.deleted = v, d
    cur = None if cv is None else R(cv, cd)
    assert accepts_record(cur, R(nv, nd)) is ok


# -- DurableJson ---------------------------------------------------------------
def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _read(path):
    with open(path, "rb") as fh:
        return fh.read()


def _parse(raw):
    """A parser like MarkerModel.from_list: entries must be dicts with an id."""
    if not isinstance(raw, list):
        raise ValueError("not a list")
    good = [d for d in raw if isinstance(d, dict) and "id" in d]
    bad = [d for d in raw if d not in good]
    return good, len(good), bad


def test_missing_file(tmp_path):
    f = DurableJson(str(tmp_path / "x.json"))
    value, st = f.load(_parse)
    assert value is None and st.state == "missing" and st.ok and st.message == ""
    assert not f.clean_load


def test_clean_load_then_first_save_keeps_a_bak_once(tmp_path):
    path = str(tmp_path / "x.json")
    original = json.dumps([{"id": "a"}])
    _write(path, original)
    f = DurableJson(path)
    value, st = f.load(_parse)
    assert st.state == "clean" and st.n_loaded == 1 and value == [{"id": "a"}]
    assert f.save([{"id": "a"}, {"id": "b"}])
    assert _read(path + ".bak") == original.encode()
    assert f.save([{"id": "c"}])
    assert _read(path + ".bak") == original.encode()          # once per instance
    assert json.loads(_read(path)) == [{"id": "c"}]
    assert not os.path.exists(path + ".tmp")


def test_default_parser_takes_any_list(tmp_path):
    path = str(tmp_path / "x.json")
    _write(path, "[1, 2]")
    value, st = DurableJson(path).load()
    assert value == [1, 2] and st.state == "clean"


def test_corrupt_is_quarantined_and_restored_from_bak(tmp_path):
    path = str(tmp_path / "x.json")
    _write(path, "{not json")
    _write(path + ".bak", json.dumps([{"id": "a"}, "junk"]))
    f = DurableJson(path, label="Sample catalog", noun="sample")
    value, st = f.load(_parse)
    assert st.state == "corrupt" and not st.ok and st.restored
    assert value == [{"id": "a"}] and st.n_loaded == 1 and st.n_bad == 1
    aside = glob.glob(path + ".corrupt-*")
    assert aside == [st.aside] and _read(aside[0]) == b"{not json"
    assert not os.path.exists(path)
    assert st.message.startswith(f"Sample catalog {path} is unreadable (")
    assert "moved aside to" in st.message
    assert "Restored 1 sample(s) from x.json.bak (1 unreadable kept as-is)." in st.message
    assert not f.clean_load                       # no .bak overwrite on the next save
    assert f.save([{"id": "a"}])
    assert json.loads(_read(path + ".bak")) == [{"id": "a"}, "junk"]


def test_corrupt_without_bak_and_with_a_bad_bak(tmp_path):
    path = str(tmp_path / "x.json")
    _write(path, '{"a": 1}')                      # valid JSON, parser refuses it
    value, st = DurableJson(path).load(_parse)
    assert value is None and st.state == "corrupt" and not st.restored
    assert "No x.json.bak to restore from." in st.message
    _write(path, "[")
    _write(path + ".bak", "also broken")
    _value, st2 = DurableJson(path).load(_parse)
    assert "The backup x.json.bak is unreadable too" in st2.message
    assert len(glob.glob(path + ".corrupt-*")) == 2      # the earlier one kept


def test_corrupt_that_cannot_move_blocks_saving(tmp_path, monkeypatch):
    path = str(tmp_path / "x.json")
    _write(path, "[broken")

    def no_replace(a, b):
        raise OSError("read-only")
    monkeypatch.setattr(os, "replace", no_replace)
    f = DurableJson(path, noun="tag")
    _value, st = f.load(_parse)
    monkeypatch.undo()
    assert st.aside is None and f.save_blocked
    assert "tag autosave is off for this session" in st.message
    assert f.save([{"id": "a"}]) is False
    assert _read(path) == b"[broken"               # never overwritten


def test_partial_takes_a_copy(tmp_path):
    path = str(tmp_path / "x.json")
    original = json.dumps([{"id": "a"}, "junk", {"id": "b"}])
    _write(path, original)
    f = DurableJson(path, label="Tag catalog")
    value, st = f.load(_parse)
    assert st.state == "partial" and st.n_loaded == 2 and st.n_bad == 1
    assert value == [{"id": "a"}, {"id": "b"}]
    assert st.aside and _read(st.aside) == original.encode()
    assert st.message == (f"Tag catalog {path}: 2 loaded, 1 unreadable kept as-is "
                          f"(original copied to {os.path.basename(st.aside)}).")
    assert not f.clean_load
    f.save([])
    assert not os.path.exists(path + ".bak")      # no .bak after a partial load


def test_save_fsyncs_and_reports_failures(tmp_path, monkeypatch):
    calls = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
    path = str(tmp_path / "deep" / "x.json")
    assert DurableJson(path).save({"k": 1})
    assert calls and json.loads(_read(path)) == {"k": 1}
    errors = []
    bad = DurableJson(str(tmp_path / "x.json"), on_save_error=errors.append)
    assert bad.save({"k": object()}) is False     # not serialisable
    assert errors == [str(tmp_path / "x.json")]


def test_aside_path_never_reuses_a_name(tmp_path, monkeypatch):
    # both calls in the same second (pinned: across a second boundary the stamps
    # differ and the suffix path is not exercised; that flaked on Windows CI)
    import types

    import ferrodac.core.recordkind as rk
    monkeypatch.setattr(rk, "time", types.SimpleNamespace(
        strftime=lambda _fmt: "20261216T122750"))
    p = str(tmp_path / "x.json")
    a = DurableJson.aside_path(p, "corrupt")
    _write(a, "")
    b = DurableJson.aside_path(p, "corrupt")
    _write(b, "")
    c = DurableJson.aside_path(p, "corrupt")
    assert a == p + ".corrupt-20261216T122750"
    assert (b, c) == (a + "-1", a + "-2")
