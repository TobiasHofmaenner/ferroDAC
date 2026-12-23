"""Telling same-named devices apart (user request #22, DESIGN §6.2).

Most drivers give every instrument the same name ("TPG 256 A"), so two of them on one
bench, or one here and a colleague's seen through the hub, read alike in every list.
Their data never mixes (it is keyed by device id, §6.1); only the screens did. This
module works out, for each set of devices that share a name, the first thing that
tells them apart in a user's terms (:func:`distinguish`); a device whose name is its
own gets nothing and looks as it always did.

Display only: the result is computed from what is known now and never stored, sent to
the hub or written into a name. A user's own names always win: renaming a device ends
its clash.

Qt-free. The dashboard collects the facts of every device it has a port for (local,
hub, offline, recorded) and hands the answers to its ports (ui/workspace.py).
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from .devicemeta import device_key
from .registry import driver_types

UNKNOWN_DEVICE = "Unknown device"

_AGENT_PREFIX = "ferrodac@"              # hubclient's agent id: "ferrodac@<host name>"
_PORT = re.compile(r"^(COM\d+|/dev/\S+|usb:\S+)$", re.IGNORECASE)


@dataclass(frozen=True)
class DeviceFacts:
    """What is known about one device that could tell it from another ("" = unknown)."""
    id: str                     # the data-plane id: uuid, else instance id
    name: str = ""
    driver: str = ""
    bench: str = ""             # the computer it is (or was) connected to
    port: str = ""
    serial: str = ""            # the instrument's OWN serial, never a USB adapter's
    asset_tag: str = ""
    hardware_id: str = ""
    journal_key: str = ""       # its entry in THIS computer's journal (the asset tag)
    order: int | None = None    # onboarding order on this computer; None = never here
    recorded: bool = False      # read back from the store, not from the device itself


# -- the facts, per kind of device --------------------------------------------------
def local_facts(desc, *, bench: str, asset_tag: str = "",
                order: int | None = None) -> DeviceFacts:
    """A device of this computer, from its descriptor. ``asset_tag`` is the journal's
    (devicemeta), which the descriptor does not carry. A field a duck-typed descriptor
    lacks is unknown, no error."""
    def text(field: str) -> str:
        return str(getattr(desc, field, None) or "").strip()
    params = getattr(getattr(desc, "interface", None), "params", None) or {}
    iid, driver, hw = text("instance_id"), text("driver"), text("hardware_id")
    return DeviceFacts(
        text("uuid") or iid, text("name"), driver, bench,
        _port_in(iid) or str(params.get("port") or ""),
        _instrument_serial(driver, iid, hw), (asset_tag or "").strip(), hw,
        device_key(desc), order)


def remote_facts(uuid: str, name: str, *, driver: str = "", instance_id: str = "",
                 hardware_id: str = "", agent_id: str = "") -> DeviceFacts:
    """Another bench's device, from its hub announcement. That carries no asset tag,
    and a port only where the driver builds the instance id from it."""
    return DeviceFacts(
        uuid, (name or "").strip(), driver or "", bench_of(agent_id),
        _port_in(instance_id), _instrument_serial(driver, instance_id, hardware_id),
        "", hardware_id or "")


def recorded_facts(device_id: str, record: dict, *, bench: str, hardware_id: str = "",
                   order: int | None = None) -> DeviceFacts:
    """A device this computer recorded and that is not connected now, from the store's
    provenance record. The record's ``serial`` is the hardware id unless the user
    typed one over it, so ``hardware_id`` (the registry's) is preferred."""
    def text(field: str) -> str:
        return str(record.get(field) or "").strip()
    iid, driver = text("instance_id"), text("driver")
    # an id two instruments shared is registered as "<hardware id>#<instance id>"
    hw = (hardware_id or text("serial")).removesuffix(f"#{iid}")
    return DeviceFacts(
        device_id, text("name"), driver, bench, _port_in(iid),
        _instrument_serial(driver, iid, hw), text("asset_tag"), hw, hw or iid, order,
        recorded=True)


def bench_of(agent_id: str) -> str:
    """The computer behind a hub agent id, by its own name ("ferrodac@labor1" →
    "labor1"); "" when the hub names none ("?")."""
    bench = (agent_id or "").removeprefix(_AGENT_PREFIX)
    return "" if bench == "?" else bench


def _port_in(instance_id: str) -> str:
    """The port an instance id is built from ("tpg:COM6" → "COM6"), else ""."""
    tail = (instance_id or "").partition(":")[2]
    return tail if _PORT.match(tail) else ""


def _instrument_serial(driver: str, instance_id: str, hardware_id: str) -> str:
    """The instrument's own serial, from the id its driver says carries it
    (``BaseDevice.instrument_serial``); "" for every other driver, whose hardware id
    is a USB adapter's serial, and when the driver fell back to the port."""
    where = next((getattr(c, "instrument_serial", "") for c in driver_types()
                  if c.driver == driver), "")
    ident = {"instance_id": instance_id, "hardware_id": hardware_id}.get(where) or ""
    tail = ident.partition(":")[2]
    return "" if _PORT.match(tail) else tail


# -- what tells them apart ----------------------------------------------------------
# In the user's order (2026-12-23; the serial before the port 2026-12-24: it stands on
# the instrument and stays when it is plugged in elsewhere; and an LSA3.1, LSC or
# Keithley has its serial in the instance id, so other benches never learn its port).
# The adapter serial in most hardware ids is left out on purpose: it is printed nowhere
# a user looks.
_FIELDS: tuple[Callable[[DeviceFacts], str], ...] = (
    lambda d: d.asset_tag, lambda d: d.bench, lambda d: d.serial, lambda d: d.port)


def distinguish(devices: Iterable[DeviceFacts]) -> dict[str, str]:
    """``{device id: what tells it apart}`` for every device that shares its name with
    another one; a device with a name of its own is not in the result.

    The first field that separates a set names its devices. Where it separates only
    some (two here, one on another bench) the rest are told apart the same way among
    themselves, from the first field on: "durga, COM6", "durga, COM7", "labor1", or
    "durga, LAB-1", "durga, LAB-2" when those two have asset tags (a colleague's never
    shows one here). A field counts only when every device of the set has it, so that
    one kind of answer names them all; failing that, when at least two have one that
    differs. Nothing separates them: "#1", "#2", in the order they were first added on
    this computer, others after them by id.

    Devices without a name (channels only the hub holds) are all "Unknown device":
    they are only numbered, there is nothing else to tell."""
    known = list(devices)
    shared: dict[str, int] = {}          # journal entries more than one device reads:
    for d in known:                      # the tag in it belongs to one of them, and
        if d.journal_key:                # nothing says which
            shared[d.journal_key] = shared.get(d.journal_key, 0) + 1
    by_name: dict[str, list] = {}
    for d in known:
        by_name.setdefault(d.name, []).append(d)
    out: dict[str, str] = {}
    for name, group in by_name.items():
        if len(group) < 2:
            continue
        group.sort(key=lambda d: (d.order is None, d.order or 0, d.id))
        number = {d.id: f"#{i}" for i, d in enumerate(group, 1)}
        values = {} if not name else {
            d.id: tuple("" if i == 0 and shared.get(d.journal_key, 0) > 1 else f(d)
                        for i, f in enumerate(_FIELDS)) for d in group}
        out.update(_separate([d.id for d in group], values, number))
    return out


def _separate(ids: list, values: dict, number: dict) -> dict[str, str]:
    """:func:`distinguish` for one set. It splits the set into smaller ones, so it ends."""
    fields = range(len(_FIELDS)) if values else ()
    for everyone in (True, False):
        for f in fields:
            have = {i: values[i][f] for i in ids if values[i][f]}
            if len(set(have.values())) < 2 or (everyone and len(have) < len(ids)):
                continue
            out: dict[str, str] = {}
            for value in dict.fromkeys(values[i][f] for i in ids):
                part = [i for i in ids if values[i][f] == value]
                if value and len(part) == 1:
                    out[part[0]] = value
                    continue
                rest = _separate(part, values, number)
                out.update({i: f"{value}, {r}" if value else r for i, r in rest.items()})
            return out
    return {i: number[i] for i in ids}


# -- the text -----------------------------------------------------------------------
def device_title(name: str, qual: str = "") -> str:
    """A device as a header names it: "TPG 256 A", in a clash "TPG 256 A · COM6"; a
    device without a name "Unknown device", numbered when there are several. (A flat
    label puts it in brackets: core.sourceid.compose_label.)"""
    if not name:
        return f"{UNKNOWN_DEVICE} {qual}".rstrip()
    return f"{name} · {qual}" if qual else name


def identity_text(d: DeviceFacts) -> str:
    """The full identity, for a tooltip: the only place the ids are shown."""
    rows = (("Driver", d.driver), ("Bench", d.bench), ("Port", d.port),
            ("Hardware id", d.hardware_id), ("Device id", d.id))
    return "\n".join([d.name or UNKNOWN_DEVICE] + [f"{k}: {v}" for k, v in rows if v])


def natural_key(text: str) -> list:
    """Sort key that counts numbers as numbers: COM6 before COM10, #2 before #10."""
    return [int(p) if i % 2 else p for i, p in enumerate(re.split(r"(\d+)", text))]
