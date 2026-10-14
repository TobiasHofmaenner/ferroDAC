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
"""

from __future__ import annotations

import json
import os
import uuid as _uuid
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Fingerprint:
    """What identifies *the same instrument* across sessions and machines."""
    driver: str
    hardware_id: str

    @property
    def key(self) -> str:
        return f"{self.driver}::{self.hardware_id}"


class DeviceRegistry:
    """Persistent ``uuid ↔ fingerprint`` map, plus foreign-uuid aliases (see
    :meth:`adopt`). ``path=None`` keeps it in-memory."""

    def __init__(self, path: Optional[str] = None):
        self.path = path
        self._by_uuid: dict[str, dict] = {}      # uuid -> record
        self._by_fp: dict[str, str] = {}         # fingerprint.key -> uuid
        self._aliases: dict[str, str] = {}       # foreign uuid -> local uuid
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
        rec = self._by_uuid.get(uuid)
        return rec.get("friendly") if rec else None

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

    # -- mutation ------------------------------------------------------------
    def register(self, fp: Fingerprint, friendly: str = "") -> str:
        """Get-or-create the UUID for a fingerprint (minted at onboarding)."""
        existing = self._by_fp.get(fp.key)
        if existing is not None:
            if friendly:
                self._by_uuid[existing]["friendly"] = friendly
                self._save()
            return existing
        uid = str(_uuid.uuid4())
        self._by_uuid[uid] = {
            "driver": fp.driver, "hardware_id": fp.hardware_id, "friendly": friendly,
        }
        self._by_fp[fp.key] = uid
        self._save()
        return uid

    def adopt(self, uuid: str, fp: Fingerprint, friendly: str = "") -> None:
        """Make a session's (uuid, fingerprint) resolvable here — used when loading a
        session or layout, possibly saved on another machine.

        * ``uuid`` already has a record here: nothing to do.
        * ``fp`` was never onboarded here: insert the record, so the instrument keeps
          the session's uuid (one identity across machines).
        * ``fp`` is already onboarded under a different local uuid: the local uuid
          stays the instrument's identity (re-mapping the fingerprint would split its
          history across two uuids for good); ``uuid`` is kept only as an alias that
          :meth:`resolve` maps to the local uuid. ``friendly`` is not applied."""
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
        self._aliases.pop(uuid, None)            # a record now; resolve() finds it first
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
        except Exception:
            self._by_uuid, self._by_fp, self._aliases = {}, {}, {}

    def _save(self) -> None:
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "devices": self._by_uuid,
                           "aliases": self._aliases}, fh, indent=2)
            os.replace(tmp, self.path)
        except Exception:
            pass
