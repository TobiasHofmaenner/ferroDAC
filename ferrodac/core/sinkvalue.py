"""The sink-value contract — what a control sink accepts, per kind (Qt-free).

One place decides whether a value may drive hardware. ``BaseDevice._coerce`` (so
``BaseDevice.write`` and every local write path through it: manager.write,
write_sync for the control surface and the hub agent, session restore, the QMS
lock-free override) delegates here, and a rejected value raises
:class:`SinkValueError` BEFORE it reaches the driver's ``_write`` or the held sink
state.

Accepted forms (0-d numpy scalars are unwrapped to Python scalars first):

  * TOGGLE   — a bool; the int/float 1 or 0; or a string that, stripped and
    lowercased, is true/on/yes/1 or false/off/no/0 (or parses to the number 1/0,
    e.g. "1.0"). Anything else is rejected: NaN, ±inf, 0.5, 2, -1, None, "",
    other words, containers. (``bool('false')`` is True and ``bool(nan)`` is True —
    that is exactly the trap this closes.)
  * SETPOINT — a finite number, a numeric string, or a bool (1.0/0.0). A finite
    value is clamped to the Param's minimum/maximum; a non-finite one (NaN, ±inf,
    "nan", a float-overflowing int) is rejected, never clamped to full scale.
  * ENUM     — a member of the Param's options when it declares any (exact
    ``in`` membership, no type coercion); any value but None/non-finite when it
    declares none.
  * ACTION   — the value is passed through untouched (actions carry no value).

A sink whose ``params[0]`` is not a :class:`~ferrodac.core.device.Param` is a
malformed schema and fails closed with a SinkValueError (it used to die with an
AttributeError deep in the coercion).

:func:`is_control_value` is the routing-side pre-filter: is this reading value fit
to drive a control at all (good status, not None, finite)?
"""

from __future__ import annotations

import math
import reprlib

from .device import Param, Sink, SinkKind

__all__ = [
    "SinkValueError",
    "coerce_toggle",
    "coerce_setpoint",
    "coerce_enum",
    "coerce_sink_value",
    "is_control_value",
]

_TRUE_WORDS = frozenset({"true", "on", "yes", "1"})
_FALSE_WORDS = frozenset({"false", "off", "no", "0"})


class SinkValueError(ValueError):
    """A value a sink does not accept. A ValueError, so callers that caught the old
    ENUM ``ValueError`` keep working."""


def _r(value) -> str:
    return reprlib.repr(value)


def _unwrap(value):
    """A 0-d numpy scalar/array → the equivalent Python scalar (via ``.item()``);
    anything else unchanged."""
    if value is None or type(value) in (bool, int, float, str):   # exact: np.float64 /
        return value                                               # np.str_ subclass these
    if getattr(value, "ndim", None) == 0 and callable(getattr(value, "item", None)):
        try:
            return value.item()
        except Exception:                                  # noqa: BLE001 — not a scalar
            return value
    return value


def coerce_toggle(value) -> bool:
    """The canonical bool for a TOGGLE sink, or SinkValueError."""
    v = _unwrap(value)
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        s = v.strip().lower()
        if s in _TRUE_WORDS:
            return True
        if s in _FALSE_WORDS:
            return False
        try:
            v = float(s)
        except ValueError:
            raise SinkValueError(
                f"toggle needs true/false, on/off, yes/no or 1/0 — got {_r(value)}") from None
    if isinstance(v, (int, float)):
        if v == 1:
            return True
        if v == 0:
            return False
    raise SinkValueError(f"toggle needs true/false, on/off, yes/no or 1/0 — got {_r(value)}")


def coerce_setpoint(value, param=None) -> float:
    """The canonical float for a SETPOINT sink, clamped to ``param``'s
    minimum/maximum (read via getattr; a clamped bound is returned as a float even
    when declared as an int), or SinkValueError for a non-number or a non-finite
    value."""
    v = _unwrap(value)
    if isinstance(v, str):
        try:
            v = float(v.strip())
        except ValueError:
            raise SinkValueError(f"setpoint needs a number — got {_r(value)}") from None
    if not isinstance(v, (int, float)):                    # bool is an int: 1.0 / 0.0
        raise SinkValueError(f"setpoint needs a number — got {_r(value)}")
    try:
        f = float(v)
    except OverflowError:
        raise SinkValueError(f"setpoint is out of float range — got {_r(value)}") from None
    if not math.isfinite(f):
        raise SinkValueError(f"setpoint must be a finite number — got {_r(value)}")
    lo = getattr(param, "minimum", None)
    hi = getattr(param, "maximum", None)
    if lo is not None:
        f = max(float(lo), f)                              # float(): an int bound must not
    if hi is not None:                                     # come back as an int
        f = min(float(hi), f)
    return f


def coerce_enum(value, options=()):
    """The value for an ENUM sink: one of ``options`` when there are any (exact
    membership), else anything but None / a non-finite number."""
    v = _unwrap(value)
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        raise SinkValueError(f"enum needs one of its options — got {_r(value)}")
    options = tuple(options or ())
    if options and v not in options:
        # Options in full: this message is where a caller learns the valid values.
        raise SinkValueError(f"{_r(value)} not in {options!r}")
    return v


def coerce_sink_value(schema: Sink, value):
    """Coerce ``value`` for the sink ``schema`` (see the module docstring), or raise
    SinkValueError. ACTION values pass through untouched."""
    kind = schema.kind
    if kind == SinkKind.ACTION:
        return value
    p = schema.params[0] if schema.params else None
    if p is not None and not isinstance(p, Param):
        raise SinkValueError(
            f"malformed sink schema: {schema.id!r} params must be Param, got {_r(p)}")
    if kind == SinkKind.TOGGLE:
        return coerce_toggle(value)
    if kind == SinkKind.SETPOINT:
        return coerce_setpoint(value, p)
    if kind == SinkKind.ENUM:
        return coerce_enum(value, p.options if p is not None else ())
    return value


def is_control_value(value, status=0) -> bool:
    """Whether a (value, status) reading may drive a control: False for a bad
    status or None; True for str/bytes; otherwise only a finite number (False for
    anything ``math.isfinite`` cannot judge)."""
    if status or value is None:
        return False
    if isinstance(value, (str, bytes)):
        return True
    try:
        return math.isfinite(value)
    except (TypeError, ValueError, OverflowError):
        return False
