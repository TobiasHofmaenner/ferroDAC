"""Reading — one sample on a Source, pushed through the data plane."""

from __future__ import annotations

import numbers
from dataclasses import dataclass

import numpy as np

# -- Reading.status vocabulary ------------------------------------------------ #
# 0 is a measurement. ANY other status is not data: the store never persists it,
# charts draw a gap, procedures and history count it as bad. The non-zero codes
# only say WHY there is no value, so a display can tell "below range" from
# "cable unplugged".
STATUS_OK = 0
STATUS_FAILED = 1           # a failed read: link down, timeout, unparseable reply
STATUS_INVALID = 2          # the instrument flags its value invalid (no reason given)
# The instrument answered and named the condition (e.g. a TPG 256 A's PRx status).
STATUS_UNDERRANGE = 10      # below the gauge's measuring range
STATUS_OVERRANGE = 11       # above the gauge's measuring range
STATUS_SENSOR_OFF = 12      # the sensor is switched off
STATUS_SENSOR_ERROR = 13    # the instrument reports a sensor fault
STATUS_NO_SENSOR = 14       # nothing connected on that channel
STATUS_IDENT_ERROR = 15     # a sensor the instrument cannot identify

_STATUS_TEXT = {
    STATUS_UNDERRANGE: "Underrange",
    STATUS_OVERRANGE: "Overrange",
    STATUS_SENSOR_OFF: "Sensor off",
    STATUS_SENSOR_ERROR: "Sensor error",
    STATUS_NO_SENSOR: "No sensor",
    STATUS_IDENT_ERROR: "Ident error",
}


def status_text(status) -> str:
    """The short label a display shows for an instrument-reported condition
    ("Underrange", "Sensor off", …); "" for a measurement (0), a generic failure
    (1, 2), an unknown code or anything that is not an integer. Never raises."""
    try:
        code = int(status)
    except (TypeError, ValueError, OverflowError):
        return ""
    return _STATUS_TEXT.get(code, "")


@dataclass(frozen=True)
class Reading:
    device: str        # device instance_id
    source: str        # source id within the device
    t: float           # wall-clock timestamp (seconds)
    value: float
    status: int = 0    # 0 = ok; anything else is no data (STATUS_* above)
    partial: bool = False  # preview frame (e.g. a partially-scanned spectrum):
    #                        live displays render it, but recorders / waterfall /
    #                        cursor extraction ignore it and wait for the complete.
    sigma: "float | tuple[float, float] | None" = None
    #                        optional inline 1σ (DESIGN §19.0), for uncertainty a
    #                        transient PROCESSOR output CREATES (e.g. a fit's bootstrap
    #                        σ) — free to carry since derived outputs aren't persisted.
    #                        A scalar is symmetric ±σ; a (σ_lo, σ_hi) pair is asymmetric
    #                        (a fit against a physical bound folds — §19.7). Device
    #                        channels leave this None (their σ is a model, §19.3).
    origin: str = ""   # where this process got it: "" = acquired/derived here,
    #                    "hub" = received from the hub (a viewer's remote reading).
    #                    The StoreWriter keeps hub-origin readings in their own
    #                    origin='hub' epoch, which the store-and-forward sync
    #                    never uploads back to the hub.

    @property
    def key(self) -> str:
        """Global source key: 'device_instance/source'."""
        return f"{self.device}/{self.source}"


def scalar_value(v) -> float | None:
    """`v` as a plain float if it is a real scalar sample, else None.

    Accepts Python and numpy bools (as 1.0/0.0) and every `numbers.Real` —
    int, float and numpy's np.integer/np.floating (np.float32, np.int64, np.uint8,
    np.float16, …), which a plain `isinstance(v, (int, float))` check drops
    (only np.float64 subclasses float). Complex, text, Trace and image values
    return None, and so do Reals that can't be converted: np.timedelta64
    (registered as numbers.Integral, but float() refuses it) and ints/Fractions
    beyond float range. Never raises — the sinks call it on a whole bus batch.
    Non-finite floats pass through; callers decide about NaN/inf.
    """
    if isinstance(v, (bool, np.bool_)):
        return 1.0 if v else 0.0
    if isinstance(v, numbers.Real):
        try:
            return float(v)
        except (TypeError, ValueError, OverflowError):
            return None
    return None
