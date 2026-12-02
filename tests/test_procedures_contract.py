"""Procedure contract + loader (DESIGN §18.4 "The kind"): metadata read with ast
(nothing runs), the literal evaluator, the implicit manual trigger, the exec model,
the per-machine trust record, template precedence, copying into a project and the
library comparison."""

from __future__ import annotations

import os
import textwrap

import pytest

from ferrodac.procedures import contract, loader
from ferrodac.procedures.contract import (EventTrigger, ProcedureError, ProcedureLoadError,
                                          SpanTrigger, TagTrigger, ThresholdTrigger)


@pytest.fixture(autouse=True)
def config_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    return tmp_path / "cfg"


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(textwrap.dedent(text))
    return str(path)


EXAMPLE = '''\
"""Pump-down time — from the operator's tag to the threshold."""
ID = "pumpdown"
TITLE = "Pump-down time"
HEADING = "Pumpdown"
SINKS = {"pressure": {"unit": "mbar", "label": "Chamber pressure"}}
PARAMS = {"threshold": {"value": 1e-3, "unit": "mbar", "label": "Threshold"},
          "timeout_s": 3 * 3600, "neg": -2 ** 3}

from ferrodac.procedures import on_tag

@on_tag(kind="pumpdown")
def run(ctx, tag):
    pass
'''


def test_metadata_is_read_without_running_the_file(tmp_path):
    p = write(tmp_path / "pd.py", EXAMPLE + "\nraise SystemExit('must not run')\n")
    meta = contract.load_metadata(p)
    assert meta.error == ""
    assert (meta.id, meta.title, meta.heading, meta.doc) == \
        ("pumpdown", "Pump-down time", "Pumpdown", "README.md")
    assert meta.docstring.startswith("Pump-down time")
    assert meta.sinks == {"pressure": {"dtype": "float", "unit": "mbar", "required": True,
                                       "label": "Chamber pressure"}}
    # PARAMS normalised; constant arithmetic evaluates (3 * 3600), nothing else does
    assert meta.params["threshold"] == {"value": 1e-3, "unit": "mbar", "label": "Threshold"}
    assert meta.params["timeout_s"] == {"value": 10800, "unit": "", "label": "timeout_s"}
    assert meta.params["neg"]["value"] == -8
    assert meta.manual_kinds == ["pumpdown"]
    assert meta.triggers == [TagTrigger(kind="pumpdown")]


def test_id_defaults_to_stem_and_must_be_safe(tmp_path):
    meta = contract.load_metadata(write(tmp_path / "leak-test.py", "x = 1\n"))
    assert meta.id == "leak-test" and meta.title == "leak-test" and not meta.error
    bad = contract.load_metadata(write(tmp_path / "b.py", 'ID = "../evil"\n'))
    assert "safe id" in bad.error
    syn = contract.load_metadata(write(tmp_path / "s.py", "def (:\n"))
    assert "syntax error" in syn.error


def test_computed_constants_are_reported_not_run(tmp_path):
    meta = contract.load_metadata(write(tmp_path / "c.py", '''\
        import os
        TITLE = os.environ["HOME"]
        PARAMS = {"a": len("xx")}
        '''))
    assert meta.title == "c"
    assert meta.params == {}
    assert len(meta.warnings) == 2


def test_implicit_manual_trigger_static_and_exec(tmp_path):
    src = '''\
        ID = "leak"
        from ferrodac.procedures import on_threshold, on_span, on_event
        def run(ctx, event):
            pass
        @on_threshold("p", below=1.0, hold_s=5)
        def low(ctx, event):
            pass
        @on_event(lambda view, ev: True)
        def pred(ctx, event):
            pass
        @on_span()
        def window(ctx, event):
            pass
        '''
    p = write(tmp_path / "leak.py", src)
    meta = contract.load_metadata(p)
    assert meta.manual_kinds == ["leak"]
    names = {h.name: h.triggers for h in meta.handlers}
    assert names["run"] == [TagTrigger(kind="leak")]
    assert names["low"] == [ThresholdTrigger("p", below=1.0, hold_s=5.0)]
    assert names["pred"] == [EventTrigger(fn=None)]
    assert names["window"] == [SpanTrigger()]
    loaded = contract.load_module(p)
    by = {h.name: h.triggers for h in loaded.handlers}
    assert by["run"] == (TagTrigger(kind="leak"),)
    assert isinstance(by["pred"][0], EventTrigger) and by["pred"][0].fn is not None


def test_explicit_on_tag_suppresses_the_implicit_trigger(tmp_path):
    p = write(tmp_path / "x.py", '''\
        from ferrodac.procedures import on_tag
        @on_tag(kind="vent")
        def go(ctx, event):
            pass
        def run(ctx, event):
            pass
        ''')
    assert contract.load_metadata(p).manual_kinds == ["vent"]
    loaded = contract.load_module(p)
    assert [h.name for h in loaded.handlers] == ["go"]


def test_load_module_names_the_real_file_in_tracebacks(tmp_path):
    p = write(tmp_path / "boom.py", "x = 1\nraise RuntimeError('kaput')\n")
    with pytest.raises(ProcedureLoadError) as ei:
        contract.load_module(p)
    assert "kaput" in str(ei.value)
    assert f'File "{p}", line 2' in ei.value.details


def test_decorator_validation():
    with pytest.raises(ProcedureError):
        contract.on_threshold("p")
    with pytest.raises(ProcedureError):
        contract.on_threshold("p", below=1, above=2)
    with pytest.raises(ProcedureError):
        contract.on_tag("")
    with pytest.raises(ProcedureError):
        contract.on_event(42)          # type: ignore[arg-type]


def test_trust_record_per_path_and_hash(tmp_path, config_home):
    p = write(tmp_path / "t.py", "x = 1\n")
    assert not contract.is_trusted(p)
    contract.trust(p)
    assert contract.is_trusted(p)
    assert os.path.isfile(config_home / "ferrodac" / "procedures" / "trusted.json")
    write(tmp_path / "t.py", "x = 2\n")              # edited: asks again
    assert not contract.is_trusted(p)
    builtin = os.path.join(contract.LIBRARY_DIR, "pumpdown.py")
    assert contract.is_trusted(builtin)               # built-ins always


def test_trust_covers_the_companion_templates(tmp_path, config_home):
    """A colleague's edit to the procedure's report template (not its code) asks the
    trust question again, and so does a template added beside it."""
    p = write(tmp_path / "pd.py", "x = 1\n")
    md = write(tmp_path / "pd.md", "{{ x }}\n")
    contract.trust(p)
    assert contract.is_trusted(p)
    write(tmp_path / "pd.md", "{{ x }} edited\n")
    assert not contract.is_trusted(p)
    contract.trust(p)
    assert contract.is_trusted(p)
    write(tmp_path / "templates" / "pd.tex", "\\x\n")
    assert not contract.is_trusted(p)
    os.remove(md)
    contract.trust(p)
    assert contract.is_trusted(p)


def test_discovery_precedence_project_over_library_over_builtin(tmp_path, config_home):
    proj = tmp_path / "proj"
    lib = config_home / "ferrodac" / "procedures"
    write(lib / "pumpdown.py", 'ID = "pumpdown"\nTITLE = "Library pumpdown"\n')
    write(lib / "leak.py", 'TITLE = "Leak rate"\n')
    write(lib / "_private.py", 'TITLE = "hidden"\n')
    found = {t.id: t for t in loader.discover_templates(None)}
    assert found["pumpdown"].source == "library"
    assert found["leak"].title == "Leak rate"
    assert "_private" not in found
    write(proj / "procedures" / "renamed.py", 'ID = "pumpdown"\nTITLE = "Mine"\n')
    found = {t.id: t for t in loader.discover_templates(str(proj))}
    assert found["pumpdown"].source == "project" and found["pumpdown"].title == "Mine"
    os.remove(lib / "pumpdown.py")
    found = {t.id: t for t in loader.discover_templates(None)}
    assert found["pumpdown"].source == "builtin"
    assert found["pumpdown"].sha and found["pumpdown"].doc.startswith("Pump-down time")


def test_copy_into_project_takes_templates_and_detects_library_drift(tmp_path, config_home):
    proj = tmp_path / "proj"
    lib = config_home / "ferrodac" / "procedures"
    write(lib / "leak.py", 'TITLE = "Leak"\n')
    write(lib / "leak.md", "rate {{ rate }}\n")
    write(lib / "templates" / "leak.tex", "\\rate\n")
    write(lib / "templates" / "other.md", "not mine\n")
    info = loader.find_template("leak", None)
    assert info is not None
    dest = loader.copy_into_project(info, str(proj))
    assert dest == str(proj / "procedures" / "leak.py")
    assert (proj / "procedures" / "leak.md").read_text() == "rate {{ rate }}\n"
    assert (proj / "procedures" / "templates" / "leak.tex").exists()
    assert not (proj / "procedures" / "templates" / "other.md").exists()
    assert not loader.library_differs(dest)
    write(lib / "leak.md", "rate {{ rate | si('mbar l/s') }}\n")     # template drift counts
    assert loader.library_differs(dest)
    loader.copy_into_project(info, str(proj))                       # Update from library
    assert not loader.library_differs(dest)
    # a project template is returned as is
    pinfo = loader.find_template("leak", str(proj))
    assert pinfo is not None and pinfo.source == "project"
    assert loader.copy_into_project(pinfo, str(proj)) == pinfo.path
    # a project-only procedure has no library counterpart
    own = write(proj / "procedures" / "mine.py", "x = 1\n")
    assert not loader.library_differs(own)
