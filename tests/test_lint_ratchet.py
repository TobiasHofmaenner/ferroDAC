"""tools/lint_ratchet.py: the compare/update logic on synthetic count dicts.

Pure functions only: no ruff or pyright run (the CI lint job runs the real tools).
"""

import importlib.util
import json
import os
import sys

import pytest

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "tools", "lint_ratchet.py")
_spec = importlib.util.spec_from_file_location("lint_ratchet", _PATH)
lr = importlib.util.module_from_spec(_spec)
sys.modules["lint_ratchet"] = lr          # dataclasses resolve through sys.modules
_spec.loader.exec_module(lr)


BASE = {("ferrodac/core/bus.py", "B023"): 2,
        ("ferrodac/store/writer.py", "F841"): 1}


def test_unchanged_counts_pass():
    cmp = lr.compare(dict(BASE), BASE)
    assert cmp.ok and cmp.failures == [] and cmp.hints == []


def test_new_key_fails():
    cur = dict(BASE)
    cur[("ferrodac/core/bus.py", "F841")] = 1            # new code in a known file
    cur[("ferrodac/core/new.py", "B023")] = 1            # known code in a new file
    cmp = lr.compare(cur, BASE)
    assert not cmp.ok
    assert len(cmp.failures) == 2 and len(cmp.increases) == 2
    assert any("ferrodac/core/bus.py: F841" in m and "new" in m for m in cmp.failures)
    assert any("ferrodac/core/new.py: B023" in m for m in cmp.failures)


def test_increase_fails():
    cur = dict(BASE)
    cur[("ferrodac/core/bus.py", "B023")] = 3
    cmp = lr.compare(cur, BASE)
    assert not cmp.ok
    assert cmp.failures == ["ferrodac/core/bus.py: B023 2 -> 3 -- grew"]


def test_decrease_passes_with_hint():
    cur = {("ferrodac/core/bus.py", "B023"): 1}         # 2 -> 1, writer.py F841 gone
    cmp = lr.compare(cur, BASE)
    assert cmp.ok and cmp.failures == []
    assert sorted(cmp.hints) == ["ferrodac/core/bus.py: B023 2 -> 1",
                                 "ferrodac/store/writer.py: F841 1 -> 0"]


@pytest.mark.parametrize("code", ["F821", "F811", "F632", "F706", "E902",
                                  "invalid-syntax", "reportUndefinedVariable"])
def test_zero_tolerance_ignores_baseline(code):
    key = ("ferrodac/ui/app.py", code)
    cmp = lr.compare({key: 2}, {key: 2})                 # baselined: still fails
    assert not cmp.ok and cmp.zero_tolerance and "zero tolerance" in cmp.failures[0]
    cmp = lr.compare({key: 1}, {key: 5})                 # even when it shrank
    assert not cmp.ok
    # --update never records it, --allow-increase or not
    assert lr.refuse_update(cmp, allow_increase=True) is not None


@pytest.mark.parametrize("code", ["F841", "F401", "B023", "E501", "S110",
                                  "reportAttributeAccessIssue", "unruled-error"])
def test_ordinary_codes_are_ratcheted(code):
    assert not lr.is_zero_tolerance(code)


def test_update_refuses_increase_without_allow():
    cur = dict(BASE)
    cur[("ferrodac/core/bus.py", "B023")] = 3
    cmp = lr.compare(cur, BASE)
    assert lr.refuse_update(cmp, allow_increase=False) is not None
    assert lr.refuse_update(cmp, allow_increase=True) is None
    shrunk = lr.compare({("ferrodac/core/bus.py", "B023"): 1}, BASE)
    assert lr.refuse_update(shrunk, allow_increase=False) is None


def test_windows_paths_normalised():
    root = "C:\\work\\ferroDAC"
    for p in ("C:\\work\\ferroDAC\\ferrodac\\ui\\app.py",
              "c:\\work\\ferroDAC\\ferrodac\\ui\\app.py",     # drive-letter case
              "C:/work/ferroDAC/ferrodac/ui/app.py",
              "ferrodac\\ui\\app.py",
              ".\\ferrodac\\ui\\app.py"):
        assert lr.normalise_path(p, root) == "ferrodac/ui/app.py", p
    assert lr.normalise_path("/repo/ferrodac/ui/app.py", "/repo/") == "ferrodac/ui/app.py"
    # the same finding keys identically from a Windows and a Linux run
    win = lr.reduce_ruff([{"filename": "C:\\r\\ferrodac\\ui\\app.py", "code": "F841"}],
                         "C:\\r")
    lin = lr.reduce_ruff([{"filename": "/r/ferrodac/ui/app.py", "code": "F841"}], "/r")
    assert win == lin == {("ferrodac/ui/app.py", "F841"): 1}


def test_reduce_ruff_counts_without_lines_and_names_syntax_errors():
    findings = [
        {"filename": "/r/a.py", "code": "F841", "location": {"row": 1}},
        {"filename": "/r/a.py", "code": "F841", "location": {"row": 9}},
        {"filename": "/r/a.py", "code": None, "location": {"row": 3}},   # older ruff
        {"filename": "/r/b.py", "code": "invalid-syntax"},
    ]
    assert lr.reduce_ruff(findings, "/r") == {("a.py", "F841"): 2,
                                              ("a.py", "invalid-syntax"): 1,
                                              ("b.py", "invalid-syntax"): 1}


def test_reduce_pyright_counts_errors_and_warnings_by_rule():
    report = {"generalDiagnostics": [
        {"file": "/r/x.py", "severity": "error", "rule": "reportArgumentType"},
        {"file": "/r/x.py", "severity": "error", "rule": "reportArgumentType"},
        {"file": "/r/x.py", "severity": "warning", "rule": "reportSelfClsParameterName"},
        {"file": "/r/x.py", "severity": "information", "rule": "reportFoo"},
        {"file": "/r/x.py", "severity": "error"},
    ]}
    assert lr.reduce_pyright(report, "/r") == {
        ("x.py", "reportArgumentType"): 2,
        ("x.py", "reportSelfClsParameterName"): 1,
        ("x.py", "unruled-error"): 1}


def test_excepts_codes_split_from_ruff():
    counts = {("a.py", "BLE001"): 3, ("a.py", "S110"): 2, ("a.py", "S112"): 1,
              ("a.py", "B023"): 4}
    rest, exc = lr.split_excepts(counts)
    assert rest == {("a.py", "B023"): 4}
    assert exc == {("a.py", "BLE001"): 3, ("a.py", "S110"): 2, ("a.py", "S112"): 1}


def test_baseline_json_round_trip():
    data = lr.to_json({**BASE, ("z.py", "F401"): 0})
    assert list(data) == sorted(data) and "z.py" not in data      # zeros dropped
    assert lr.from_json(json.loads(json.dumps(data))) == BASE


def test_committed_baselines_are_valid_and_hold_no_zero_tolerance_codes():
    for check in lr.CHECKS:
        with open(lr.baseline_path(check), encoding="utf-8") as fh:
            counts = lr.from_json(json.load(fh))
        assert counts, check
        assert all(n > 0 and "\\" not in p and not os.path.isabs(p)
                   for (p, _), n in counts.items()), check
        assert not [k for k in counts if lr.is_zero_tolerance(k[1])], check
        if check == "excepts":
            assert {c for _, c in counts} <= lr.EXCEPT_CODES
        elif check == "ruff":
            assert not {c for _, c in counts} & lr.EXCEPT_CODES
