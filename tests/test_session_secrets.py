"""Secret device options never land in a session or layout file (SP-1).

A device option of kind "secret" (the Shelly Cloud auth key) is kept in a per-machine,
owner-only (0600) SecretStore, keyed by the device's uuid. export_active() moves each
non-empty secret into the store and leaves it out of the saved "options"; a restore
re-injects it from the store. A blank or masked ('***') secret in a layout never clobbers
the stored one, and a legacy layout that still carries the plaintext is applied once and
then migrates into the store on the next export.

Headless: a session QApplication only, no MainWindow.
"""
import json
import os
import stat
import sys
import time

import pytest

from ferrodac.core.base import BaseDevice
from ferrodac.core.device import Interface, Option
from ferrodac.core.identity import DeviceRegistry
from ferrodac.core.manager import DeviceManager


class _Account(BaseDevice):
    """A cloud-account-like device: one plain text option, one secret."""

    driver = "fake_secret_account"

    def __init__(self):
        super().__init__("acct:1", "Account", Interface(kind="sim"),
                         options=[Option("server", "Server", kind="text"),
                                  Option("key", "Key", kind="secret")],
                         hardware_id="ACCT-0001")


class _AsyncAccount(_Account):
    """The same, configured off the GUI thread like the Shelly Cloud driver."""

    driver = "fake_secret_account_async"
    async_config = True


def _spin(app, cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    app.processEvents()
    return cond()


def _key(dev):
    return dev.describe().options[1].value


def _active(mgr, dev):
    """Inject ``dev`` straight into the manager's active set, onboarded with a uuid."""
    dev.set_uuid(mgr.registry.register(dev.fingerprint, friendly=dev.name))
    mgr._active[dev.instance_id] = dev
    return dev


def _entry(dev, options):
    return {"uuid": dev.uuid, "driver": dev.driver, "hardware_id": "ACCT-0001",
            "friendly": dev.name, "options": dict(options), "rate_hz": None,
            "sink_values": {}}


def test_export_omits_secret_values(qapp):
    mgr = DeviceManager([], registry=DeviceRegistry())
    dev = _Account()
    mgr._available[dev.instance_id] = dev
    try:
        mgr.add(dev.instance_id)
        mgr.set_option(dev.instance_id, "server", "eu.example")
        mgr.set_option(dev.instance_id, "key", "S3CRET")
        assert _spin(qapp, lambda: _key(dev) == "S3CRET")  # the device has it (lane)
        export = mgr.export_active()
        assert export[0]["options"] == {"server": "eu.example"}
        assert "key" not in export[0]["options"]
        assert "S3CRET" not in json.dumps(export)
    finally:
        mgr.stop()


@pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX file modes")
def test_secret_store_file_is_0600_and_round_trips(tmp_path):
    from ferrodac.core.secretstore import SecretStore
    path = str(tmp_path / "cfg" / "device_secrets.json")
    store = SecretStore(path)
    store.put("uuid-1", "key", "S3CRET")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert not os.path.exists(path + ".tmp")
    assert SecretStore(path).get("uuid-1", "key") == "S3CRET"
    assert SecretStore(path).get("uuid-1", "other") is None
    assert SecretStore(path).get("uuid-2", "key") is None


def test_secret_store_put_skips_unchanged_and_deletes_on_blank(tmp_path, monkeypatch):
    from ferrodac.core.secretstore import SecretStore
    path = str(tmp_path / "device_secrets.json")
    store = SecretStore(path)
    saves = []
    real_save = store._save
    monkeypatch.setattr(store, "_save", lambda: (saves.append(1), real_save()))
    store.put("u", "key", "S3CRET")
    store.put("u", "key", "S3CRET")                        # unchanged: no I/O
    assert len(saves) == 1
    store.put("u", "key", "")                              # '' deletes
    assert store.get("u", "key") is None
    assert SecretStore(path).get("u", "key") is None
    store.put("u", "key", "X")
    store.put("u", "key", None)                            # None deletes too
    assert SecretStore(path).get("u", "key") is None


def test_secret_store_tolerates_missing_and_corrupt_file(tmp_path):
    from ferrodac.core.secretstore import SecretStore
    assert SecretStore(str(tmp_path / "absent.json")).get("u", "key") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    store = SecretStore(str(bad))
    assert store.get("u", "key") is None
    store.put("u", "key", "S3CRET")                        # and is replaced on save
    assert SecretStore(str(bad)).get("u", "key") == "S3CRET"


def test_restore_reinjects_secret_from_store(qapp):
    from ferrodac.core.secretstore import SecretStore
    reg, store = DeviceRegistry(None), SecretStore(None)
    src_mgr = DeviceManager([], registry=reg, secrets=store)
    src = _Account()
    src_mgr._available[src.instance_id] = src
    mgr = DeviceManager([], registry=reg, secrets=store)   # a fresh start, same machine
    dev = _Account()
    try:
        src_mgr.add(src.instance_id)
        src_mgr.set_option(src.instance_id, "server", "eu.example")
        src_mgr.set_option(src.instance_id, "key", "S3CRET")
        assert _spin(qapp, lambda: _key(src) == "S3CRET")   # applied on src's lane
        saved = src_mgr.export_active()
        assert "key" not in saved[0]["options"]

        mgr._merge_found([dev])                             # discovered, not yet active
        mgr.request_devices(saved)
        _spin(qapp, lambda: False, timeout=0.5)
        assert mgr.is_active(dev.instance_id) and not mgr._pending
        assert dev.describe().options[0].value == "eu.example"
        assert _key(dev) == "S3CRET"
    finally:
        src_mgr.stop()
        mgr.stop()


@pytest.mark.parametrize("blank", ["", None, "***"])
def test_blank_secret_in_layout_does_not_clobber_store(qapp, blank):
    from ferrodac.core.secretstore import SecretStore
    store = SecretStore(None)
    mgr = DeviceManager([], registry=DeviceRegistry(), secrets=store)
    dev = _active(mgr, _Account())
    store.put(dev.uuid, "key", "S3CRET")
    try:
        mgr.request_devices([_entry(dev, {"server": "eu.example", "key": blank})])
        assert _spin(qapp, lambda: dev.describe().options[0].value == "eu.example")
        assert _key(dev) == "S3CRET"
        assert store.get(dev.uuid, "key") == "S3CRET"
    finally:
        mgr.stop()


def test_legacy_plaintext_secret_migrates(qapp):
    from ferrodac.core.secretstore import SecretStore
    store = SecretStore(None)
    mgr = DeviceManager([], registry=DeviceRegistry(), secrets=store)
    dev = _active(mgr, _Account())
    try:
        mgr.request_devices([_entry(dev, {"server": "eu.example", "key": "OLD"})])
        assert _spin(qapp, lambda: _key(dev) == "OLD")      # the legacy value is applied
        export = mgr.export_active()
        assert "key" not in export[0]["options"]            # ...dropped by the next export
        assert "OLD" not in json.dumps(export)
        assert store.get(dev.uuid, "key") == "OLD"          # ...and kept in the store
    finally:
        mgr.stop()


def test_restore_injects_secret_for_async_config_device(qapp):
    """An async_config device (Shelly) applies its options on a worker thread: the
    injected secret rides along as a plain value and lands on the device."""
    from ferrodac.core.secretstore import SecretStore
    store = SecretStore(None)
    mgr = DeviceManager([], registry=DeviceRegistry(), secrets=store)
    dev = _active(mgr, _AsyncAccount())
    store.put(dev.uuid, "key", "S3CRET")
    try:
        mgr.request_devices([_entry(dev, {"server": "eu.example"})])
        assert _spin(qapp, lambda: _key(dev) == "S3CRET")
        assert dev.describe().options[0].value == "eu.example"
    finally:
        mgr.stop()
