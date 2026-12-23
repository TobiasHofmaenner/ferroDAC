"""Device identity & the onboarding registry.

A device's stable identity is a **UUID**, minted the first time it is onboarded
(added). Hardware can't carry our UUID, so it lives on a registry record keyed by
the device's **fingerprint** ``(driver, hardware_id)``. The registry is the
UUID ↔ hardware bridge: a local JSON file now, the networked hub later.

``instance_id`` stays a *physical address* (how a driver reaches the hardware);
the **UUID is the data-plane identity** — Readings, routes and saved layouts all
key on it, so a layout is portable across machines and resolvable to a local or
(later) remote device.

One instrument has ONE uuid per registry. A layout from another machine may name an
instrument this machine onboarded under its own uuid; adopting it then keeps the
local uuid and records the foreign one as an **alias** that only resolves the layout's
device entry to the local device (:meth:`DeviceRegistry.resolve`). It is never minted
onto the device, and the layout's own ``<uuid>/<source>`` keys are not rewritten.

Adopting takes a hardware id that says WHICH instrument it is. One built only from the
port ("TPG256A:COM3", a USB adapter without a serial number) says where an instrument
was plugged in on the PC that wrote it; on another PC a different instrument sits there,
and with the foreign uuid both would record under the same keys on the hub. The
DeviceManager therefore never adopts such a uuid (``request_devices``, DESIGN §6.1);
the driver says which ids those are (``BaseDevice.port_identity``,
:func:`names_only_a_port`).

A device's display name is per machine too. The record's ``friendly`` is the name the
device had when it was first onboarded (often a driver default, which may be dynamic,
e.g. it names the host) and is never overwritten by a later onboarding. A user's
rename is stored on the record with ``friendly_user`` set
(:meth:`DeviceRegistry.set_friendly`); only such a name is re-applied when the device
is added again (:meth:`DeviceRegistry.user_friendly`), and it wins over a name a
session or layout carries. Records written before the flag existed carry no user-set
name.

One hardware id, one instrument is what the fingerprint assumes; where a driver's id
cannot tell two instruments apart (every port of a multi-port USB adapter reporting
the adapter's serial), the DeviceManager onboards the second one under a port-scoped
fingerprint (``<hardware_id>#<instance_id>``) so it gets its own uuid. A driver that
changes how it builds a hardware id names its old ids (``legacy_hardware_ids``) and
:meth:`DeviceRegistry.register` re-keys the old record to the new id, keeping its uuid.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid as _uuid
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from .errors import quarantine, report

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Fingerprint:
    """What identifies *the same instrument* across sessions and machines."""
    driver: str
    hardware_id: str

    @property
    def key(self) -> str:
        return f"{self.driver}::{self.hardware_id}"


# What pyserial calls a serial port ("COM3"; "/dev/ttyUSB0", "/dev/cu.usbserial-10"),
# a by-id link and a video device included ("/dev/serial/by-id/...", "/dev/video0").
_PORT_NAME = re.compile(r"/dev/|(\\\\[.?]\\)?COM\d+$", re.IGNORECASE)


def usb_serial_is_own(serial: Optional[str]) -> bool:
    """Whether a USB serial number, as pyserial reports it, is the adapter's own.
    Windows gives a USB device without one an id made from its place on the bus
    ("6&2afb51a5&0&2"). pyserial hands that on as the serial number of a composite
    device, and its first field alone ("6") as the one of an FTDI adapter: such a
    number names the USB port, not the adapter."""
    return bool(serial) and "&" not in str(serial) and len(str(serial)) > 1


def names_only_a_port(hardware_id: str) -> bool:
    """Whether a hardware id (``<driver prefix>:<serial or port>``) names only the
    port, read from the text: for a session entry whose device is not here to ask
    (``BaseDevice.port_identity``). The manager's port-scoped form
    ``<hardware_id>#<instance_id>`` counts as one: its hardware id is shared by two
    devices, and only the port tells them apart. A doubtful text counts as a port:
    a uuid not adopted costs one click on Add, a wrong one mixes two instruments'
    data."""
    base, scoped, _instance_id = hardware_id.partition("#")
    ident = (base.partition(":")[2] or base).partition(":if")[0]
    return bool(scoped) or bool(_PORT_NAME.match(ident)) or not usb_serial_is_own(ident)


class DeviceRegistry:
    """Persistent ``uuid ↔ fingerprint`` map, plus foreign-uuid aliases (see
    :meth:`adopt`) and per-machine device names (see :meth:`set_friendly`).
    ``path=None`` keeps it in-memory. Mutations and saves hold a lock: a rename can
    arrive on a control-plane worker thread (``DeviceManager.rename_sync``).

    An unreadable registry file is logged as an ERROR and moved aside to
    ``<path>.corrupt-<UTC stamp>`` (``errors.quarantine``) before the registry
    starts empty: devices are then onboarded under new uuids, but the old mapping
    stays there for recovery instead of being overwritten by the next save. If
    the rename itself fails, the file stays at ``path`` and saves are off for the
    rest of the session (the ERROR says so): the registry then lives in memory
    only, so no save overwrites that only copy. A failed save is reported to the
    log (rate-limited); the registry stays in memory and :meth:`save_pending` tries
    again: a device known only by its port gets its uuid back from this file alone."""

    def __init__(self, path: Optional[str] = None):
        self.path = path
        self._lock = threading.RLock()
        self._by_uuid: dict[str, dict] = {}      # uuid -> record
        self._by_fp: dict[str, str] = {}         # fingerprint.key -> uuid
        self._aliases: dict[str, str] = {}       # foreign uuid -> local uuid
        self._save_blocked = False   # unreadable file could not be moved: never save over it
        self._unsaved = False        # the last save failed (save_pending)
        self._load()

    # -- lookups -------------------------------------------------------------
    def uuid_for(self, fp: Fingerprint) -> Optional[str]:
        return self._by_fp.get(fp.key)

    def fingerprint_for(self, uuid: str) -> Optional[Fingerprint]:
        rec = self._by_uuid.get(uuid)
        if rec is None:
            return None
        return Fingerprint(rec["driver"], rec["hardware_id"])

    def friendly_for(self, uuid: str) -> Optional[str]:
        """The record's name, user-set or not (see :meth:`user_friendly`)."""
        rec = self._by_uuid.get(uuid)
        return rec.get("friendly") if rec else None

    def user_friendly(self, uuid: str) -> Optional[str]:
        """The name a user gave this device on this machine (:meth:`set_friendly`),
        else None. A first-contact or driver-default name is not one."""
        rec = self._by_uuid.get(uuid)
        if rec and rec.get("friendly_user"):
            return rec.get("friendly") or None
        return None

    def known(self, uuid: str) -> bool:
        """True for a uuid this registry holds a record for (an alias is not one)."""
        return uuid in self._by_uuid

    def resolve(self, uuid: str) -> Optional[str]:
        """The local uuid a session's uuid resolves to: itself when it has a record
        here, the local uuid it aliases when it is a foreign uuid :meth:`adopt` kept
        as an alias, else None. For resolving a layout's device reference only — the
        device itself always carries the local uuid."""
        if uuid in self._by_uuid:
            return uuid
        return self._aliases.get(uuid)

    def onboarding_order(self) -> dict[str, int]:
        """``{uuid: its place}`` in the order the devices were first added here (the
        file keeps it): what numbers same-named devices that nothing else tells apart
        (core.devicenames)."""
        return {uid: i for i, uid in enumerate(list(self._by_uuid))}

    # -- mutation ------------------------------------------------------------
    def register(self, fp: Fingerprint, friendly: str = "",
                 aliases: Iterable[Fingerprint] = (),
                 is_active: Optional[Callable[[str], bool]] = None) -> str:
        """Get-or-create the UUID for a fingerprint (minted at onboarding).
        ``friendly`` is stored only on a NEW record; a known fingerprint keeps its
        record's name (a driver default never overwrites a user's rename).

        ``aliases`` are fingerprints the same instrument was onboarded under before
        (an older driver's hardware id, e.g. the camera's truncated one). When ``fp``
        is unknown, the first alias with a record whose uuid is not in use
        (``is_active(uuid)`` false, or no ``is_active``) is re-keyed to ``fp``: the
        record, its uuid and its name are kept and the alias fingerprint no longer
        maps to it. Otherwise a new record is minted."""
        with self._lock:
            existing = self._by_fp.get(fp.key)
            if existing is not None:
                return existing
            for alias in aliases:
                old = self._by_fp.get(alias.key)
                if old is None or alias.key == fp.key:
                    continue
                if is_active is not None and is_active(old):
                    continue
                rec = self._by_uuid[old]
                rec["driver"], rec["hardware_id"] = fp.driver, fp.hardware_id
                del self._by_fp[alias.key]
                self._by_fp[fp.key] = old
                self._save()
                return old
            uid = str(_uuid.uuid4())
            self._by_uuid[uid] = {
                "driver": fp.driver, "hardware_id": fp.hardware_id, "friendly": friendly,
            }
            self._by_fp[fp.key] = uid
            self._save()
            return uid

    def set_friendly(self, uuid: str, name: str, *, user: bool = True) -> None:
        """Store ``name`` as this device's name on this machine, flagged as user-set
        (``user=True``) so :meth:`user_friendly` returns it and a later add re-applies
        it. A no-op for a uuid without a record here."""
        with self._lock:
            rec = self._by_uuid.get(uuid)
            if rec is None:
                return
            if rec.get("friendly") == name and bool(rec.get("friendly_user")) == user:
                return
            rec["friendly"] = name
            rec["friendly_user"] = user
            self._save()

    def adopt(self, uuid: str, fp: Fingerprint, friendly: str = "") -> None:
        """Make a session's (uuid, fingerprint) resolvable here — used when loading a
        session or layout, possibly saved on another machine. The caller has made sure
        that ``fp`` tells which instrument it is (DeviceManager.request_devices): the
        registry takes it at its word.

        * ``uuid`` already has a record here: nothing to do.
        * ``fp`` was never onboarded here: insert the record, so the instrument keeps
          the session's uuid (one identity across machines).
        * ``fp`` is already onboarded under a different local uuid: the local uuid
          stays the instrument's identity (re-mapping the fingerprint would split its
          history across two uuids for good); ``uuid`` is kept only as an alias that
          :meth:`resolve` maps to the local uuid. ``friendly`` is not applied.

        An inserted record's ``friendly`` is not a user-set name here; whether the
        session's name applies is the manager's call (``_apply_device_config``)."""
        with self._lock:
            if uuid in self._by_uuid:
                return
            local = self._by_fp.get(fp.key)
            if local is not None:
                if self._aliases.get(uuid) != local:
                    self._aliases[uuid] = local
                    self._save()
                return
            self._by_uuid[uuid] = {
                "driver": fp.driver, "hardware_id": fp.hardware_id, "friendly": friendly,
            }
            self._by_fp[fp.key] = uuid
            self._aliases.pop(uuid, None)        # a record now; resolve() finds it first
            self._save()

    # -- persistence ---------------------------------------------------------
    def _load(self) -> None:
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            self._by_uuid = dict(data.get("devices", {}))
            self._by_fp = {
                Fingerprint(r["driver"], r["hardware_id"]).key: uid
                for uid, r in self._by_uuid.items()
            }
            self._aliases = {
                alias: local for alias, local in dict(data.get("aliases", {})).items()
                if local in self._by_uuid
            }
        except Exception:                           # noqa: BLE001 — logged, quarantined
            moved = quarantine(self.path)
            if moved:
                note = f"moved aside to {moved}"
            elif os.path.exists(self.path):
                self._save_blocked = True           # it stays at `path`: never save over it
                note = ("it could not be moved aside; registry saves are off this "
                        "session so it is not overwritten")
            else:
                note = "it no longer exists"
            log.error("device registry %s is unreadable; %s; starting with an empty "
                      "registry (devices get new uuids)", self.path, note, exc_info=True)
            self._by_uuid, self._by_fp, self._aliases = {}, {}, {}

    def save_pending(self) -> None:
        """Save again when the last save failed (on Windows a virus scanner holding the
        file is enough). A no-op otherwise. Called with the window's autosave and when
        the manager stops."""
        if self._unsaved:
            self._save()

    def _save(self) -> None:
        if not self.path or self._save_blocked:
            return
        with self._lock:
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump({"version": 1, "devices": self._by_uuid,
                               "aliases": self._aliases}, fh, indent=2)
                os.replace(tmp, self.path)
                self._unsaved = False
            except Exception:                       # noqa: BLE001 — kept in memory
                self._unsaved = True
                report(log, "device registry save", key=self.path)
