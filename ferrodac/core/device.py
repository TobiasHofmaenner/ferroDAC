"""The **Device contract** — the load-bearing interface of ferroDAC.

Vocabulary (signal-flow):
  - a **Device** is an instrument (a driver instance).
  - a **Source** is a data-output endpoint on a device (it produces data).
  - a **Sink** is a control-input endpoint on a device (it consumes a value).

The UI/orchestrator bind to a serializable **DeviceDescriptor**, never to the
Device object. Discovery is a type-level capability; identity + lifecycle are
instance-level. The data plane (start/stop) pushes Readings from a device's
Sources; writes go to its Sinks.
"""

from __future__ import annotations

import enum
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional

from .uncertainty import Uncertainty


# --------------------------------------------------------------------------- #
#  Enumerations
# --------------------------------------------------------------------------- #
class Modality(enum.Enum):
    SCALAR = "scalar"
    WAVEFORM = "waveform"
    IMAGE = "image"
    VIDEO = "video"
    STATUS = "status"


class Status(enum.Enum):
    DISCOVERED = "discovered"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    ERROR = "error"
    DISCONNECTED = "disconnected"


class SinkKind(enum.Enum):
    ACTION = "action"        # no value (zero, degas, reset)
    SETPOINT = "setpoint"    # a typed value
    TOGGLE = "toggle"        # on / off
    ENUM = "enum"            # one of a set of options


class RateMode(enum.Enum):
    FIXED = "fixed"
    SETTABLE = "settable"
    DECIMATE_ONLY = "decimate_only"


# --------------------------------------------------------------------------- #
#  Descriptor value objects (serializable)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Param:
    name: str
    dtype: str = "float64"
    unit: str = ""
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    options: tuple = ()


@dataclass(frozen=True)
class Option:
    """A device-level configuration choice (e.g. a camera's capture format, or a
    cloud account's server + key).

    Distinct from a Sink: it is not routable, it just parameterises the device.
    ``kind`` selects the editor: "choice" (a dropdown over ``choices``, tuples of
    ``(value, label)``), "text" (a free-text line), or "secret" (a masked line, for
    keys/passwords). ``value`` is the current value.
    """
    key: str
    name: str
    choices: tuple = ()
    value: object = None
    kind: str = "choice"            # "choice" | "text" | "secret"


@dataclass(frozen=True)
class Source:
    """A data-output endpoint on a device (produces data)."""
    id: str
    name: str
    unit: str = ""
    modality: Modality = Modality.SCALAR
    # Legal dtype tokens (the router in net/convert.py is the authority): "float", "bool",
    # "trace", "string", "enum", "image", "video", "waveform". A driver's _read() ALWAYS
    # returns a float regardless (an enum → its option index, a bool → 0/1), so scalar/
    # categorical channels declare "float"/"bool" — NOT "int"/"str", which aren't tokens and
    # make the router drop the channel from curation/export/charts. See docs/writing-a-driver.md.
    dtype: str = "float"
    prefer_log: bool = False
    # First-class uncertainty (DESIGN §19.0): the declared σ MODEL for this channel, or
    # None for "no σ info" (e.g. the RGA). A function of the value — the engine
    # reconstructs σ from it over a window on demand; nothing rides the hot path. For a
    # setting-dependent spec (a Keithley's range) the driver re-declares it via
    # set_uncertainty(), which versions it into the provenance change-log (X2b).
    uncertainty: Optional[Uncertainty] = None


@dataclass(frozen=True)
class Sink:
    """A control-input endpoint on a device (consumes a value).

    Schema (id/name/kind/params) is declared by the driver; `value` is the
    current value, filled into the snapshot (None for ACTIONs).

    ``params`` holds :class:`Param` items only: every consumer (the sink-value
    contract, the workspace port builder, the hub wire format, the config dialogs)
    reads ``.unit`` / ``.minimum`` / ``.maximum`` / ``.options`` off ``params[0]``.
    An ENUM's options go in ``params=(Param(id, "str", options=(...)),)``. The
    dataclass does not enforce this (raising here would stop an out-of-tree driver
    module from importing at all); :func:`sink_schema_errors` checks it, and the
    DeviceManager runs that check when it registers a device.
    """
    id: str
    name: str
    kind: SinkKind = SinkKind.ACTION
    params: tuple = ()
    required_permission: str = "command"   # reserved for RBAC
    value: object = None


def sink_schema_errors(sinks) -> list:
    """One clear line per sink in ``sinks`` whose ``params`` is malformed, naming
    the sink, the offending value and the fix; an empty list when every sink is
    well-formed. ``params`` must be a tuple or list (``None`` counts as no params,
    which every consumer already treats so) whose items are all :class:`Param`;
    any other container (a bare Param, a string, a generator, ...) is flagged by
    its type without being iterated, because every consumer indexes
    ``params[0]``. It reads ``id`` / ``params`` with getattr, so any sink-shaped
    object can be checked."""
    hint = ("declare e.g. params=(Param(<id>, 'str', options=(...)),) for an ENUM "
            "or params=(Param(<id>, 'float', <unit>, <min>, <max>),) for a SETPOINT")
    out = []
    for s in sinks:
        sid = getattr(s, "id", "?")
        params = getattr(s, "params", ())
        if params is None:
            continue
        if not isinstance(params, (tuple, list)):
            out.append(
                f"sink {sid!r}: params must be a tuple or list of Param items, got "
                f"{type(params).__name__} {params!r} - {hint}")
            continue
        bad = [p for p in params if not isinstance(p, Param)]
        if bad:
            out.append(
                f"sink {sid!r}: params must hold Param items, got "
                f"{type(bad[0]).__name__} {bad[0]!r} - {hint}")
    return out


@dataclass(frozen=True)
class Interface:
    kind: str                        # modbus_rtu | rs232 | rs485 | tcp | usb | sim
    params: dict = field(default_factory=dict)


@dataclass(frozen=True)
class RateControl:
    mode: RateMode = RateMode.FIXED
    native_hz: Optional[float] = None
    default_hz: Optional[float] = None
    min_hz: Optional[float] = None
    max_hz: Optional[float] = None


@dataclass(frozen=True)
class CheckResult:
    """The outcome of a device's connection check — what the config GUI's "Check
    connection" button shows. Serializable, so it crosses the manager/agent boundary
    cleanly and a Qt-free driver can produce it."""
    ok: bool
    summary: str                 # one line, human-facing ("Auth OK · 16 sources")
    sources: int = 0             # how many sources the device would expose
    detail: str = ""             # optional longer explanation


@dataclass
class DeviceDescriptor:
    """A snapshot of a device's identity, capabilities and status."""
    instance_id: str
    driver: str
    name: str
    interface: Interface
    uuid: Optional[str] = None   # data-plane identity (None until onboarded)
    status: Status = Status.DISCOVERED
    hardware_id: Optional[str] = None     # serial number (the device's, if it reports one)
    model: Optional[str] = None
    firmware: Optional[str] = None
    # Lab-journal provenance: a capable instrument (Keithley, …) reports these; humble
    # ones leave them None and the user fills them in (per-device metadata). A future
    # device DB enriches the gaps from datasheets.
    manufacturer: Optional[str] = None
    cal_date: Optional[str] = None        # ISO date of last calibration
    cal_due: Optional[str] = None         # ISO date the next calibration is due
    cal_cert: Optional[str] = None        # calibration certificate reference
    asset_tag: Optional[str] = None       # internal inventory / asset id
    sources: list = field(default_factory=list)   # list[Source]
    sinks: list = field(default_factory=list)      # list[Sink]
    options: list = field(default_factory=list)    # list[Option]
    rate: Optional[RateControl] = None
    rate_hz: Optional[float] = None
    primary_source: Optional[str] = None
    last_error: Optional[str] = None

    @property
    def primary(self) -> Optional[Source]:
        if self.primary_source:
            for s in self.sources:
                if s.id == self.primary_source:
                    return s
        if len(self.sources) == 1:
            return self.sources[0]
        return None


def is_simulated(desc) -> bool:
    """True for a simulated, hardware-free device: the ``fake_*`` dev/test drivers
    every bench ships (ferrodac.devices.fake). Works on a local descriptor (interface
    kind ``sim``) and on another client's, which arrives over the hub as interface
    kind ``hub`` with only its driver and instance id, so a ``fake_`` driver or a
    ``sim:`` instance id counts too."""
    if getattr(getattr(desc, "interface", None), "kind", "") == "sim":
        return True
    driver = str(getattr(desc, "driver", "") or "")
    instance_id = str(getattr(desc, "instance_id", "") or "")
    return driver.startswith("fake_") or instance_id.startswith("sim:")


# --------------------------------------------------------------------------- #
#  The Device contract
# --------------------------------------------------------------------------- #
class Device(ABC):
    """Base contract for every device. Drivers usually extend
    :class:`ferrodac.core.base.BaseDevice`."""

    driver: str = "device"
    discoverable: bool = False
    async_config: bool = False
    """No effect; kept so drivers that set it keep working. For every driver, whatever
    this says, the manager never calls :meth:`set_option` on the GUI thread (a UI
    option change or a session-restore apply runs on the device's lane), since it may
    block on I/O."""

    @classmethod
    def discover(cls) -> list["Device"]:
        """Return instances currently found on the system (cheap enumeration)."""
        return []

    @property
    @abstractmethod
    def instance_id(self) -> str:
        """Stable key used to dedup across scans and to address the device."""

    @abstractmethod
    def describe(self) -> DeviceDescriptor:
        """A fresh snapshot of identity + capabilities + status."""

    @abstractmethod
    def connect(self) -> None: ...

    @abstractmethod
    def disconnect(self) -> None: ...

    # -- sinks (control) ------------------------------------------------------
    def write(self, sink_id: str, value=None) -> None:
        """Write to a sink: trigger an ACTION or set a value. Implemented by
        BaseDevice; devices with no sinks never receive this."""
        raise NotImplementedError(f"{self.driver} exposes no writable sinks")

    # -- configuration --------------------------------------------------------
    def set_option(self, key: str, value) -> None:
        """Set a device configuration option (see DeviceDescriptor.options)."""
        raise NotImplementedError(f"{self.driver} exposes no options")

    def check(self) -> "CheckResult":
        """Probe configuration / connectivity for the config GUI's "Check connection"
        button. Override for a real probe (auth, reachability) that returns a precise
        message + source count. Default: report the source count from a fresh
        describe() (no connection attempted)."""
        try:
            n = len(self.describe().sources)
        except Exception as exc:                       # noqa: BLE001
            return CheckResult(False, f"Check failed: {exc}")
        return CheckResult(True, f"{n} source{'' if n == 1 else 's'} available.", n)

    # -- data plane (push) ----------------------------------------------------
    def start(self, emit) -> None:
        """Begin streaming: call ``emit(reading)`` for each sample."""
        raise NotImplementedError(f"{self.driver} does not stream")

    def stop(self) -> None:
        raise NotImplementedError(f"{self.driver} does not stream")

    def __repr__(self) -> str:  # pragma: no cover
        return f"<{type(self).__name__} {self.instance_id!r}>"
