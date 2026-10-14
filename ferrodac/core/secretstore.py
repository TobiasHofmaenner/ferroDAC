"""Per-machine store for secret device options (Qt-free).

A device option of kind ``"secret"`` (a cloud account's auth key) must never be
written into a session: the working layout, named layouts, the hub's project record
and the project's git history all carry the session JSON. The DeviceManager keeps
secrets here instead (export_active puts them, a restore gets them back).

The file is a JSON object ``{"version": 1, "devices": {device_key: {option_key:
value}}}``, owner-only (0600), replaced atomically on every change. ``device_key``
is the device's uuid, or ``"iid:" + instance_id`` for a device without one.
``path=None`` keeps the store in memory only.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Optional

log = logging.getLogger("secretstore")


class SecretStore:
    """``{device_key: {option_key: value}}``, persisted to ``path`` (0600) when given.

    Thread-safe: every access holds one lock."""

    def __init__(self, path: Optional[str] = None):
        self.path = path
        self._lock = threading.Lock()
        self._devices: dict[str, dict[str, str]] = {}
        self._dirty = False         # a save failed: retry on the next put()
        self._load()

    def get(self, device_key: str, option_key: str) -> Optional[str]:
        """The stored value, or None when nothing is stored."""
        with self._lock:
            return self._devices.get(device_key, {}).get(option_key)

    def put(self, device_key: str, option_key: str, value) -> None:
        """Store ``value`` (as a str); ``''`` or None deletes the entry. No file I/O
        when nothing changed (unless an earlier save failed)."""
        with self._lock:
            opts = self._devices.get(device_key, {})
            if value is None or value == "":
                if option_key not in opts:
                    changed = False
                else:
                    del opts[option_key]
                    if not opts:
                        self._devices.pop(device_key, None)
                    changed = True
            else:
                value = str(value)
                changed = opts.get(option_key) != value
                if changed:
                    self._devices.setdefault(device_key, opts)[option_key] = value
            if changed or self._dirty:
                self._save()

    # -- persistence (owner-only file) ------------------------------------------
    def _load(self) -> None:
        if not self.path:
            return
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (FileNotFoundError, ValueError):
            return
        except OSError as exc:
            log.warning("cannot read the device secret store %s: %s", self.path, exc)
            return
        devices = data.get("devices") if isinstance(data, dict) else None
        if not isinstance(devices, dict):
            return
        with self._lock:
            for dkey, opts in devices.items():
                if isinstance(opts, dict):
                    kept = {str(k): v for k, v in opts.items() if isinstance(v, str) and v}
                    if kept:
                        self._devices[str(dkey)] = kept

    def _save(self) -> None:
        """Write the whole store (caller holds the lock): a tmp file created 0600,
        flushed and fsynced, then os.replace'd over the store. A failure is logged
        and retried on the next put(); the in-memory value stays usable."""
        if not self.path:
            return
        tmp = self.path + ".tmp"
        try:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "devices": self._devices}, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(tmp, 0o600)        # owner-only, even if the tmp file pre-existed
            except OSError:
                pass
            os.replace(tmp, self.path)
        except OSError as exc:
            self._dirty = True
            log.warning("cannot write the device secret store %s: %s", self.path, exc)
            return
        self._dirty = False
