"""Source identity resolution — ONE place that turns a source key into a rich,
device-qualified display, for LIVE and HISTORIC sources alike.

A source key is ``"<device-id>/<channel>"`` (device-id = uuid|instance_id). Live
sources carry their device on the ``SourcePort`` (``origin``); historic sources
carry it in the store's per-device provenance record (``device_record_at``). This
module unifies both so the Timeline, charts, widgets and the lab journal all show
the same label — e.g. ``"ch1 · Sim Gauge A"`` — instead of a bare ``"ch1"``.

Qt-free and dependency-light so it's unit-testable headless and usable from the
store/writer side. Old stores (no device record) degrade to the bare channel tail,
exactly as before.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

# store dtype tag -> the display dtype the dashboard routes on
_DTYPE_MAP = {"scalar": "float", "trace": "trace", "bool": "bool"}


def label_tail(device: str, qual: str) -> str:
    """The end of a flat label that tells same-named devices apart, " (COM6)", or ""
    (a device of an unknown name is only told apart in headers). A display that has to
    shorten a label keeps this part."""
    return f" ({qual})" if qual and (device or "").strip() else ""


def compose_label(channel: str, device: str, qual: str = "") -> str:
    """The device-qualified flat label: ``"{channel} · {device}"`` when the device is
    known and not already named in the channel; else the bare channel. ``qual`` is what
    tells the device from another of the same name (core.devicenames, "" without a
    clash): ``"Pirani · TPG 256 A (COM6)"``. (``SourcePort.label`` is this rule, so
    historic + live agree.)"""
    dev = (device or "").strip()
    label = channel or ""
    if dev and dev.lower() not in label.lower():
        label = f"{label} · {dev}"
    return label + label_tail(dev, qual)


@dataclass
class SourceInfo:
    key: str
    device_id: str
    device_name: str           # "" when unknown (old store / no record)
    channel_name: str
    unit: str
    dtype: str                 # "float" | "trace" | "bool"
    kind: str                  # "device" | "remote" | "historic" | "virtual"
    is_derived: bool = False   # processor output (not persisted)
    device_meta: dict = field(default_factory=dict)
    qual: str = ""             # what tells its device from a same-named one (live ports)

    @property
    def label(self) -> str:
        return compose_label(self.channel_name, self.device_name, self.qual)


def resolve_source(key, *, live_ports=None, store=None, now=None) -> SourceInfo:
    """Resolve a source key to a `SourceInfo`, live first then historic.

    - live: a `SourcePort` in `live_ports` → its name/origin/kind (already qualified).
    - historic: the store's `source_meta` + `device_record_at` give the channel + device.
    - fallback (no record): device_name = "" → label degrades to the bare channel tail.
    """
    device_id = key.split("/", 1)[0]
    port = (live_ports or {}).get(key)
    if port is not None:
        kind = getattr(port, "kind", "device")
        dev = (getattr(port, "origin", "") or "").strip()
        if kind not in ("device", "remote", "historic"):
            dev = ""                       # match SourcePort.label: no qual for virtual/input
        return SourceInfo(
            key, device_id, dev, getattr(port, "name", "") or device_id,
            getattr(port, "unit", ""), getattr(port, "dtype", "float"), kind,
            bool(getattr(port, "proc_id", "")), {}, getattr(port, "qual", ""))

    name, unit, dtype = (store.source_meta(key) if store is not None
                         else ("", "", "scalar"))
    channel = name if (name and name != key) else key.rsplit("/", 1)[-1]
    rec = {}
    if store is not None:
        rec = store.device_record_at(device_id, time.time() if now is None else now)
    return SourceInfo(key, device_id, (rec.get("name") or "").strip(), channel,
                      unit, _DTYPE_MAP.get(dtype, "float"), "historic", False, rec)


def _model_from_dict(d):
    if not d:
        return None
    from .uncertainty import Uncertainty
    try:
        return Uncertainty.from_dict(d)
    except Exception:                        # noqa: BLE001 — corrupt/unknown model
        return None


def uncertainty_at(store, source_key: str, t: float):
    """The σ MODEL in effect for a source at time ``t`` — from the device provenance
    change-log (DESIGN §19.0) — or None. How a historic window recovers the model that
    was live when the data was taken (e.g. the Keithley's range-dependent accuracy).

    Uses the SAME rule as the windowed reconstruction (store.uncertainty): the model
    whose event-time is the greatest ≤ ``t``; if ``t`` precedes every event, the FIRST
    model; only when the field was never change-logged does it fall back to the current
    snapshot. Reading the TIME-SORTED history (not device_record_at's fold) keeps the
    point-in-time answer consistent with the band a chart draws, even for a change-log
    emitted out of time order (backfill / sync). Qt-free."""
    if store is None:
        return None
    device_id, _, channel = source_key.partition("/")
    field = f"uncertainty:{channel}"
    try:
        hist = store.device_meta_history(device_id, field)   # sorted by time
    except Exception:                        # noqa: BLE001 — missing/old store → no σ
        return None
    if not hist:                             # no epochs → the current-snapshot fold
        try:
            return _model_from_dict(store.device_record_at(device_id, float(t)).get(field))
        except Exception:                    # noqa: BLE001
            return None
    chosen = hist[0][1]                      # t before the first event → the first model
    for et, v in hist:
        if et <= t:
            chosen = v
        else:
            break
    return _model_from_dict(chosen)
