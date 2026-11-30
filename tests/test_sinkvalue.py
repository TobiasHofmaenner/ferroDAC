"""The core sink-value contract (ferrodac/core/sinkvalue.py) — Qt-free.

Every local write path (manager.write, write_sync for the control surface and the
hub agent, session restore, the QMS lock-free override) coerces through
``BaseDevice._coerce`` → ``coerce_sink_value``. These pin what each sink kind
accepts and that anything else is REJECTED before it reaches the driver, instead of
being silently turned into a hardware command (``bool('false') is True``, a NaN
setpoint clamped to full scale).
"""
import math

import numpy as np
import pytest

from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, Param, Sink, SinkKind, Source
from ferrodac.core.sinkvalue import SinkValueError, coerce_sink_value, is_control_value

NAN, INF = float("nan"), float("inf")

TOGGLE = Sink("t", "T", SinkKind.TOGGLE)
SP_RANGE = Sink("s", "S", SinkKind.SETPOINT, params=(Param("s", minimum=0.0, maximum=30.0),))
SP_MAX = Sink("s", "S", SinkKind.SETPOINT, params=(Param("s", maximum=30.0),))
SP_BARE = Sink("s", "S", SinkKind.SETPOINT)
ENUM = Sink("e", "E", SinkKind.ENUM, params=(Param("e", "str", options=("A", "B")),))
ENUM_FREE = Sink("e", "E", SinkKind.ENUM)


@pytest.mark.parametrize("value, expected", [
    (True, True), (False, False), (1, True), (0, False), (1.0, True), (0.0, False),
    (np.bool_(True), True), (np.int64(0), False), (np.float64(1.0), True),
    ("true", True), (" ON ", True), ("yes", True), ("1", True), ("1.0", True),
    ("false", False), ("off", False), ("no", False), ("0", False),
])
def test_toggle_accepts_only_explicit_spellings(value, expected):
    out = coerce_sink_value(TOGGLE, value)
    assert out is expected                      # a real Python bool, not a numpy one


@pytest.mark.parametrize("value", [
    NAN, INF, -INF, 0.5, 2, -1, "nan", "maybe", "", None, [1], {},
])
def test_toggle_rejects_ambiguous_values(value):
    """devices-F0 / control-surface-F0: bool('false') is True, bool(nan) is True,
    bool(None) is False — none of those may silently become a hardware state."""
    with pytest.raises(SinkValueError):
        coerce_sink_value(TOGGLE, value)


def test_toggle_false_string_is_false():
    assert coerce_sink_value(TOGGLE, "false") is False      # the original repro


@pytest.mark.parametrize("schema", [SP_RANGE, SP_MAX, SP_BARE], ids=["0..30", "max30", "bare"])
@pytest.mark.parametrize("value", [NAN, INF, -INF, "nan", "-inf"])
def test_setpoint_rejects_non_finite_instead_of_clamping(schema, value):
    with pytest.raises(SinkValueError):
        coerce_sink_value(schema, value)


def test_setpoint_clamps_finite_and_parses_numeric_strings():
    assert coerce_sink_value(SP_RANGE, 50) == 30.0
    assert coerce_sink_value(SP_RANGE, -5) == 0.0
    assert coerce_sink_value(SP_RANGE, "7") == 7.0
    assert coerce_sink_value(SP_RANGE, " 7.5 ") == 7.5
    out = coerce_sink_value(SP_RANGE, np.float64(3))
    assert out == 3.0 and type(out) is float
    assert coerce_sink_value(SP_RANGE, True) == 1.0         # JSON true stays 1.0 (decision)
    # Int-declared bounds still yield a float: the clamped bound is converted too.
    sp_int = Sink("s", "S", SinkKind.SETPOINT, params=(Param("s", minimum=0, maximum=30),))
    for v, want in ((-5, 0.0), (50, 30.0), (7, 7.0)):
        out = coerce_sink_value(sp_int, v)
        assert out == want and type(out) is float
    for bad in (10**400, None, "abc", [1.0]):
        with pytest.raises(SinkValueError):
            coerce_sink_value(SP_RANGE, bad)


def test_enum_membership_and_non_finite():
    assert coerce_sink_value(ENUM, "A") == "A"
    out = coerce_sink_value(ENUM, np.str_("B"))
    assert out == "B" and type(out) is str                   # numpy scalar unwrapped
    with pytest.raises(SinkValueError) as ei:
        coerce_sink_value(ENUM, "C")
    assert isinstance(ei.value, ValueError)                  # back-compat for callers
    for bad in (NAN, None):
        with pytest.raises(SinkValueError):
            coerce_sink_value(ENUM, bad)
    assert coerce_sink_value(ENUM_FREE, "x") == "x"
    with pytest.raises(SinkValueError):
        coerce_sink_value(ENUM_FREE, NAN)
    # The rejection lists EVERY option (the only place a control-surface caller
    # learns the valid values); only the offending value is abbreviated.
    many = Sink("m", "M", SinkKind.ENUM,
                params=(Param("m", "str", options=tuple(str(i) for i in range(10))),))
    with pytest.raises(SinkValueError) as ei:
        coerce_sink_value(many, "x" * 200)
    shown_value, shown_options = str(ei.value).split(" not in ", 1)
    assert "..." in shown_value                                # long value abbreviated
    assert "'9'" in shown_options and "..." not in shown_options


def test_malformed_params_fail_closed_with_a_message():
    """A Python device's ENUM declares raw choice strings as params — it used to die
    with AttributeError ('str' has no .options); now it is a clear SinkValueError."""
    bad = Sink("e", "E", SinkKind.ENUM, params=("A", "B"))
    with pytest.raises(SinkValueError, match="malformed sink schema"):
        coerce_sink_value(bad, "A")


def test_action_passes_through():
    act = Sink("z", "Z", SinkKind.ACTION, params=("junk",))
    assert coerce_sink_value(act, None) is None


@pytest.mark.parametrize("value, status, expected", [
    (1.0, 0, True), ("A", 0, True),
    (NAN, 0, False), (INF, 0, False), (1.0, 1, False), (False, 1, False),
    (None, 0, False), (object(), 0, False),
])
def test_is_control_value(value, status, expected):
    assert is_control_value(value, status) is expected


# --------------------------------------------------------------------------- #
#  The contract is enforced on the real write path (BaseDevice / QMS override)
# --------------------------------------------------------------------------- #
class _Dev(BaseDevice):
    driver = "sinkvaluetest"

    def __init__(self):
        super().__init__(
            "sv:1", "SV", Interface(kind="sim"),
            sources=[Source(id="ch", name="ch")],
            sinks=[Sink(id="en", name="EN", kind=SinkKind.TOGGLE, value=True),
                   Sink(id="sp", name="SP", kind=SinkKind.SETPOINT,
                        params=(Param("sp", minimum=0.0, maximum=30.0),), value=5.0)])
        self.sent = []

    def _read(self, src):
        return 1.0, 0

    def _write(self, sink, value):
        self.sent.append((sink.id, value))


def test_basedevice_write_never_sends_or_stores_a_rejected_value():
    dev = _Dev()
    dev.write("en", "false")
    assert dev.sent == [("en", False)]
    assert dev._sink_values["en"] is False
    before = dict(dev._sink_values)
    for sink_id in ("en", "sp"):
        with pytest.raises(SinkValueError):
            dev.write(sink_id, NAN)
    assert dev.sent == [("en", False)]                     # nothing reached the driver
    assert dev._sink_values == before                      # nor the held state


def test_qms_write_override_uses_the_contract():
    from ferrodac.devices.qms200 import ProbeResult, QMS200Device

    dev = QMS200Device(ProbeResult(port="COM_TEST", baud=19200, analyzer=0))
    dev.write("filament", "off")

    def queued():
        return [(c.sink_id, c.value) for c in dev._write_q]

    assert queued() == [("filament", False)]
    with pytest.raises(SinkValueError):
        dev.write("filament", NAN)
    assert queued() == [("filament", False)]               # queue unchanged
    dev.write("ref_pressure", 1e-6)
    with pytest.raises(SinkValueError):
        dev.write("ref_pressure", NAN)
    assert dev._ref_pressure == 1e-6
    assert not math.isnan(dev._sink_values["ref_pressure"])
