"""Report templates (DESIGN §18.4): the strict Jinja2 environment, the lab filters
and the template lookup precedence; the built-in pump-down template renders both
its ok and its not-reached case."""

from __future__ import annotations

import datetime as _dt
import os

import jinja2
import pytest

from ferrodac.procedures import templates as tp


@pytest.fixture(autouse=True)
def config_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    return tmp_path / "cfg"


@pytest.mark.parametrize("value,unit,digits,expected", [
    (0.0123, "A", 3, "12.3 mA"),
    (1500, "mbar", 3, "1.5 bar"),             # a prefixed unit is rebased first
    (101325, "Pa", 3, "101 kPa"),             # Pa is not "peta-annum"
    (2.5e-9, "s", 3, "2.5 ns"),
    (999.96, "V", 3, "1 kV"),                 # rounding carries into the next prefix
    (0, "V", 3, "0 V"),
    (21.5, "°C", 3, "21.5 °C"),               # no prefixes on affine units
    (5, "min", 3, "5 min"),
    (1234, "", 2, "1.2 k"),
    (-0.004, "A", 3, "-4 mA"),
    (None, "V", 3, "n/a"),
    (float("nan"), "V", 3, "n/a"),
])
def test_si(value, unit, digits, expected):
    assert tp.si(value, unit, digits) == expected


def test_sci_duration_dt_fmt():
    assert tp.sci(0.00123) == "1.23e-3"
    assert tp.sci(123456, 2) == "1.2e5"
    assert tp.sci(None) == "n/a"
    assert tp.duration(4.24) == "4.2 s"
    assert tp.duration(45) == "45 s"
    assert tp.duration(750) == "12 min 30 s"
    assert tp.duration(3 * 3600 + 5 * 60) == "3 h 05 min"
    assert tp.duration(2 * 86400 + 3 * 3600) == "2 d 03 h"
    assert tp.duration(-90) == "-1 min 30 s"
    t = 1_700_000_000.0
    assert tp.dt(t) == _dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")
    assert tp.dt(t, "%H:%M:%S") == _dt.datetime.fromtimestamp(t).strftime("%H:%M:%S")
    assert tp.fmt(3.14159, ".2f") == "3.14"


def test_strict_undefined_and_no_autoescape():
    assert tp.render_string("{{ a | si('mbar') }} <b>{{ b }}</b>", {"a": 2e-3, "b": "<x>"}) \
        == "2 µbar <b><x></b>"
    with pytest.raises(jinja2.UndefinedError):
        tp.render_string("{{ missing }}", {})
    assert tp.render_string("line\n", {}) == "line\n"          # keep_trailing_newline


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


@pytest.mark.parametrize("payload", [
    "{{ cycler.__init__.__globals__.os.system('true') }}",
    "{{ ''.__class__.__mro__[1].__subclasses__() }}",
    "{{ values.update(x=1) }}",
])
def test_templates_are_sandboxed(tmp_path, config_home, payload):
    """A project .md is rendered in an immutable sandbox: attribute walks to Python
    internals and mutating the values raise instead of running."""
    folder = tmp_path / "proj" / "procedures"
    folder.mkdir(parents=True)
    (folder / "evil.md").write_text(payload, encoding="utf-8")
    with pytest.raises(jinja2.exceptions.SecurityError):
        tp.render("evil", {"values": {"a": 1}}, project_dir=str(tmp_path / "proj"))
    with pytest.raises(jinja2.exceptions.SecurityError):
        tp.render_string(payload, {"values": {"a": 1}})


def test_lookup_precedence(tmp_path, config_home):
    proj = tmp_path / "proj"
    lib = config_home / "ferrodac" / "procedures"
    # built-in pumpdown.md is the fallback
    path = tp.find_template("pumpdown", str(proj))
    assert path is not None and path.endswith(os.path.join("library", "pumpdown.md"))
    write(lib / "templates" / "pumpdown.md", "library")
    assert tp.render("pumpdown", {}, project_dir=str(proj)) == "library"
    write(proj / "procedures" / "templates" / "pumpdown.md", "project templates/")
    assert tp.render("pumpdown", {}, project_dir=str(proj)) == "project templates/"
    write(proj / "procedures" / "pumpdown.md", "project sibling")
    assert tp.render("pumpdown.md", {}, project_dir=str(proj)) == "project sibling"
    write(tmp_path / "abs.md", "absolute {{ x }}")
    assert tp.render(str(tmp_path / "abs.md"), {"x": 1}) == "absolute 1"
    with pytest.raises(FileNotFoundError):
        tp.render("nope", {}, project_dir=str(proj))


def _base(ok=True, **kw):
    v = {"instance": {"name": "Chamber A", "id": "i", "template": "pumpdown"},
         "event": {"t": 1_700_000_000.0, "id": "e"}, "params": {"threshold": 1e-3},
         "procedure": {"id": "pumpdown", "title": "Pump-down time"},
         "project": {"id": "p", "name": "P"}, "ok": ok}
    v.update(kw)
    return v


def test_builtin_pumpdown_template_renders_both_cases():
    ok = tp.render("pumpdown", _base(dt_s=750.0, t_start=1_700_000_000.0,
                                     t_end=1_700_000_750.0, threshold=1e-3, p_start=1013.0,
                                     p_end=9.5e-4, plot="reports/x/plot.png"))
    assert "**12 min 30 s**" in ok and "1.01e3 mbar" in ok and "9.50e-4 mbar" in ok
    assert "![Chamber A: pressure during pump-down](reports/x/plot.png)" in ok
    bad = tp.render("pumpdown", _base(ok=False, timeout_s=10800, reason="r"))
    assert "did **not** fall" in bad and "within 3 h 00 min" in bad and "1.00e-3" in bad
    win = tp.render("pumpdown", _base(ok=False, timeout_s=None, reason="r"))
    assert "within the watch window" in win
