"""Reading — one sample on a Source, pushed through the data plane."""

from __future__ import annotations

import numbers
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Reading:
    device: str        # device instance_id
    source: str        # source id within the device
    t: float           # wall-clock timestamp (seconds)
    value: float
    status: int = 0    # 0 = ok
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
