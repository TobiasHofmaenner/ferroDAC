"""Report templates: Jinja2 with lab-friendly filters (DESIGN §18.4 "Report insertion").

A procedure's snippet is a Jinja2 template, markdown (and inline LaTeX) in, markdown
out. The environment is strict on purpose: ``StrictUndefined`` turns a misspelt
variable into an error on the card instead of an empty hole in the report, and
``autoescape`` is off because the output is markdown, not HTML.

It is also SANDBOXED (``ImmutableSandboxedEnvironment``): a template only formats
values — code belongs in the trusted ``.py`` — so a ``.md`` pulled from a colleague
cannot reach ``__globals__`` / ``os`` through attribute walks, nor mutate the values
it is given. The trust record additionally covers a procedure's companion
templates (``contract.bundle_sha``).

Filters (all tolerate ``None``/NaN, rendering ``n/a``):

* ``si(value, unit, digits=3)`` — engineering notation with an SI prefix folded into
  the unit (``0.0123 | si("A")`` → ``12.3 mA``; an already prefixed unit is
  rebased first, so ``1500 | si("mbar")`` → ``1.5 bar``). Units that take no
  prefix (°C, %, min, h) are only formatted.
* ``sci(value, digits=3)`` — ``1.23e-3``, the vacuum way of writing pressures.
* ``duration(seconds)`` — ``45 s``, ``12 min 30 s``, ``3 h 05 min``, ``2 d 03 h``.
* ``dt(t, fmt="%Y-%m-%d %H:%M")`` — an epoch time in local time.
* ``fmt(value, spec)`` — Python ``format(value, spec)``.

Lookup by precedence (``find_template``): the project's ``procedures/<name>`` and
``procedures/templates/<name>``, then the user library, then the built-ins — the
same order as the procedure files themselves, so a project copy of ``pumpdown.md``
shadows the library one.
"""

from __future__ import annotations

import datetime as _dt
import math
import os

import jinja2
from jinja2.sandbox import ImmutableSandboxedEnvironment

from ..core import units as _units
from .loader import search_dirs

_PREFIXES = {-24: "y", -21: "z", -18: "a", -15: "f", -12: "p", -9: "n", -6: "µ",
             -3: "m", 0: "", 3: "k", 6: "M", 9: "G", 12: "T", 15: "P", 18: "E",
             21: "Z", 24: "Y"}
_PINT_PREFIX = {"yocto": -24, "zepto": -21, "atto": -18, "femto": -15, "pico": -12,
                "nano": -9, "micro": -6, "milli": -3, "centi": -2, "deci": -1,
                "deca": 1, "hecto": 2, "kilo": 3, "mega": 6, "giga": 9, "tera": 12,
                "peta": 15, "exa": 18, "zetta": 21, "yotta": 24}
_NO_PREFIX = {"°C", "°F", "degC", "degF", "%", "% RH", "min", "h", "d", "a.u.", "ppm",
              "ppb", "dB", "°"}
NA = "n/a"


def _bad(value) -> bool:
    if value is None:
        return True
    try:
        return not math.isfinite(float(value))
    except (TypeError, ValueError):
        return True


def _split_prefix(unit: str) -> "tuple[int, str]":
    """``(exponent, base symbol)`` of a prefixed unit (``mbar`` → ``(-3, "bar")``),
    ``(0, unit)`` otherwise. pint decides; a unit pint names without a prefix
    (``Pa``, ``min``, ``mol``) is never split."""
    u = _units.parse(unit)
    if u is None:
        return 0, unit
    try:
        name = str(u)
        for pre, exp in _PINT_PREFIX.items():
            if name.startswith(pre) and len(name) > len(pre):
                base = _units.registry().Unit(name[len(pre):])
                return exp, f"{base:~}"
    except (ValueError, TypeError, AttributeError, LookupError):
        return 0, unit
    return 0, unit


def _sig(x: float, digits: int) -> str:
    s = f"{x:.{max(1, int(digits))}g}"
    if "e" in s:                               # 1e+03 from rounding up: write it out
        s = f"{float(s):.{max(1, int(digits))}g}"
    return s


def si(value, unit: str = "", digits: int = 3) -> str:
    if _bad(value):
        return NA
    v = float(value)
    unit = unit or ""
    if unit.strip() in _NO_PREFIX:
        return f"{_sig(v, digits)} {unit}".strip()
    exp, base = _split_prefix(unit) if unit else (0, "")
    v *= 10.0 ** exp
    if v == 0:
        return f"0 {base}".strip()
    e3 = int(math.floor(math.log10(abs(v)) / 3) * 3)
    e3 = max(-24, min(24, e3))
    scaled = v / 10.0 ** e3
    if abs(float(_sig(scaled, digits))) >= 1000 and e3 < 24:   # 999.96 → 1.00 k
        e3 += 3
        scaled = v / 10.0 ** e3
    return f"{_sig(scaled, digits)} {_PREFIXES[e3]}{base}".strip()


def sci(value, digits: int = 3) -> str:
    if _bad(value):
        return NA
    mant, _, exp = f"{float(value):.{max(1, int(digits)) - 1}e}".partition("e")
    return f"{mant}e{int(exp)}"


def duration(seconds) -> str:
    if _bad(seconds):
        return NA
    s = float(seconds)
    sign = "-" if s < 0 else ""
    s = abs(s)
    if s < 10:
        return f"{sign}{s:.1f} s"
    if s < 60:
        return f"{sign}{round(s):d} s"
    total = int(round(s))
    if total < 3600:
        m, sec = divmod(total, 60)
        return f"{sign}{m} min {sec:02d} s"
    if total < 86400:
        mins = int(round(s / 60))
        h, m = divmod(mins, 60)
        return f"{sign}{h} h {m:02d} min"
    hours = int(round(s / 3600))
    d, h = divmod(hours, 24)
    return f"{sign}{d} d {h:02d} h"


def dt(t, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if _bad(t):
        return NA
    return _dt.datetime.fromtimestamp(float(t)).strftime(fmt)


def fmt(value, spec: str = "") -> str:
    if value is None:
        return NA
    return format(value, spec)


FILTERS = {"si": si, "sci": sci, "duration": duration, "dt": dt, "fmt": fmt}


def environment() -> jinja2.Environment:
    env = ImmutableSandboxedEnvironment(autoescape=False,  # noqa: S701 — markdown, not HTML
                                        undefined=jinja2.StrictUndefined,
                                        keep_trailing_newline=True)
    env.filters.update(FILTERS)
    return env


_ENV = environment()


def template_candidates(name: str, project_dir: "str | None" = None) -> list:
    """Paths tried for ``name`` in precedence order: ``<dir>/<name>`` then
    ``<dir>/templates/<name>`` for the project, the user library and the
    built-ins; a name without an extension tries ``.md`` too."""
    names = [name] if os.path.splitext(name)[1] else [name + ".md", name]
    out = []
    for folder, _source in search_dirs(project_dir):
        for n in names:
            out.append(os.path.join(folder, n))
            out.append(os.path.join(folder, "templates", n))
    return out


def find_template(name: str, project_dir: "str | None" = None) -> "str | None":
    """The template file for ``name`` (a path that exists wins outright), or None."""
    if os.path.isabs(name) or os.sep in name or "/" in name:
        if os.path.isfile(name):
            return name
    for cand in template_candidates(os.path.basename(name), project_dir):
        if os.path.isfile(cand):
            return cand
    return None


def render_string(source: str, values: dict) -> str:
    return _ENV.from_string(source).render(**values)


def render(name_or_path: str, values: dict, *, project_dir: "str | None" = None) -> str:
    """Render the template found for ``name_or_path`` with ``values``. Raises
    FileNotFoundError when no template matches, and jinja2's errors (an undefined
    variable included) as they come."""
    path = find_template(name_or_path, project_dir)
    if path is None:
        raise FileNotFoundError(f"no report template {name_or_path!r}")
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    return _ENV.from_string(source).render(**values)
