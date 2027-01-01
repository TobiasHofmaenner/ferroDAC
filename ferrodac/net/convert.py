"""Conversions between the app's Qt-free dataclasses and the wire contract.

Needs only protobuf (not grpcio), so it imports/tests on the locked host too.
The wire identity is the device **uuid** (data-plane identity); the app's
Reading keys on the device **instance_id**, so the agent supplies the uuid.
"""

from __future__ import annotations

import numbers
from typing import Any

import numpy as np
from google.protobuf import json_format
from ferrodac_contract.v1 import data_plane_pb2 as pb

from ..core.device import DeviceDescriptor, Option, Param, Sink, SinkKind
from ..core.reading import STATUS_FAILED, Reading
from ..core.samples import Sample
from ..core.tag import (Marker, ORIGIN_USER, ORIGIN_DEVICE, ORIGIN_PROCESSOR,
                        ORIGIN_SYSTEM, ORIGIN_PROCEDURE, full_refs, split_refs)
from ..core.trace import Trace

# the generated module has no type stubs; new code reaches it through this alias
_pb: Any = pb

_DTYPE_TO_PROTO = {
    "float": pb.SCALAR, "bool": pb.BOOLEAN, "trace": pb.TRACE,
    "string": pb.TEXT, "enum": pb.TEXT, "image": pb.IMAGE,
    "video": pb.VIDEO, "waveform": pb.WAVEFORM,
}
_DTYPE_FROM_PROTO = {
    pb.SCALAR: "float", pb.BOOLEAN: "bool", pb.TRACE: "trace",
    pb.TEXT: "string", pb.IMAGE: "image", pb.VIDEO: "video",
    pb.WAVEFORM: "waveform",
}
_SINKKIND_TO_PROTO = {
    SinkKind.ACTION: pb.ACTION, SinkKind.SETPOINT: pb.SETPOINT,
    SinkKind.TOGGLE: pb.TOGGLE, SinkKind.ENUM: pb.ENUM,
}
_SINKKIND_FROM_PROTO = {v: k for k, v in _SINKKIND_TO_PROTO.items()}


def sink_from_proto(sp) -> Sink:
    """Wire SinkPort -> app Sink so the VIEWER can build writable control ports for
    a hub device's sinks (the control plane's viewer leg, §5.3) — the inverse of the
    sink serialization in descriptor_to_proto."""
    kind = _SINKKIND_FROM_PROTO.get(sp.kind, SinkKind.SETPOINT)
    params: tuple = ()
    if sp.unit or sp.HasField("min") or sp.HasField("max") or sp.options:
        params = (Param(
            name=sp.id, dtype="float", unit=sp.unit or "",
            minimum=(sp.min if sp.HasField("min") else None),
            maximum=(sp.max if sp.HasField("max") else None),
            options=tuple(sp.options)),)
    which = sp.WhichOneof("value")               # current value → the config UI shows it
    value = (sp.scalar if which == "scalar" else sp.boolean if which == "boolean"
             else sp.text if which == "text" else None)
    return Sink(id=sp.id, name=sp.name, kind=kind, params=params, value=value)


def _app_version() -> str:
    try:
        from .. import __version__
        return __version__
    except Exception:
        return ""


def _tolist(a) -> list:
    if a is None:
        return []
    fn = getattr(a, "tolist", None)
    return fn() if fn else list(a)


def available_uuid(agent_id: str, instance_id: str) -> str:
    """Catalog key for an AVAILABLE remote device — it has no real uuid, and two
    clients can share an instance_id (both "sim:psu:1"), so scope it by agent."""
    return f"avail:{agent_id}:{instance_id}"


# --- descriptor (agent side) ----------------------------------------------- #
def descriptor_to_proto(d: DeviceDescriptor, available: bool = False,
                        agent_id: str = "") -> pb.DeviceDescriptor:
    sources = [pb.SourcePort(id=s.id, name=s.name, unit=s.unit or "",
                             dtype=_DTYPE_TO_PROTO.get(s.dtype, pb.SCALAR))
               for s in d.sources]
    sinks = []
    for sk in d.sinks:
        p = sk.params[0] if sk.params else None
        sp = pb.SinkPort(
            id=sk.id, name=sk.name,
            kind=_SINKKIND_TO_PROTO.get(sk.kind, pb.SINK_KIND_UNSPECIFIED),
            unit=(p.unit if p else ""),
            options=[str(o) for o in (p.options if p else ())])
        if p is not None and p.minimum is not None:
            sp.min = float(p.minimum)
        if p is not None and p.maximum is not None:
            sp.max = float(p.maximum)
        if sk.value is not None and sk.kind != SinkKind.ACTION:   # current value (readback)
            if sk.kind == SinkKind.TOGGLE:
                sp.boolean = bool(sk.value)
            elif sk.kind == SinkKind.ENUM:
                sp.text = str(sk.value)
            else:
                try:
                    sp.scalar = float(sk.value)
                except (TypeError, ValueError):
                    pass
        sinks.append(sp)
    options = [_option_to_proto(o) for o in getattr(d, "options", ()) or ()]
    uuid = (available_uuid(agent_id, d.instance_id) if available
            else (d.uuid or d.instance_id))
    return pb.DeviceDescriptor(
        uuid=uuid, instance_id=d.instance_id, name=d.name,
        driver=d.driver, hardware_id=d.hardware_id or "",
        firmware=d.firmware or "", software_version=_app_version(),
        online=True, sources=sources, sinks=sinks, options=options,
        available=available, agent_id=agent_id)


def _option_to_proto(o) -> "pb.DeviceOption":
    # a SECRET's current value never leaves the agent (settable, not readable, §13)
    val = "" if o.kind == "secret" else ("" if o.value is None else str(o.value))
    return pb.DeviceOption(
        key=o.key, name=o.name, kind=o.kind or "choice", value=val,
        choices=[pb.OptionChoice(value=str(c[0]), label=str(c[1]))
                 for c in (o.choices or ())])


def option_from_proto(op) -> Option:
    """Wire DeviceOption -> app Option so the VIEWER can render a hub device's config
    form (§5.3). A secret comes back with value="" (never sent) — the field is blank
    but settable."""
    return Option(key=op.key, name=op.name, kind=op.kind or "choice",
                  value=(op.value or None),
                  choices=tuple((c.value, c.label) for c in op.choices))


# --- trace ------------------------------------------------------------------ #
def trace_to_proto(t: Trace) -> pb.Trace:
    mt = pb.Trace(x=_tolist(t.x), y=_tolist(t.y),
                  x_label=t.x_label or "", x_unit=t.x_unit or "",
                  y_label=t.y_label or "", y_unit=t.y_unit or "")
    if t.x_lo is not None:
        mt.x_lo = float(t.x_lo)
    if t.x_hi is not None:
        mt.x_hi = float(t.x_hi)
    if t.sigma is not None:
        mt.sigma.extend(_tolist(t.sigma))
    return mt


def trace_from_proto(mt: pb.Trace) -> Trace:
    return Trace(
        x=np.asarray(mt.x, dtype=float), y=np.asarray(mt.y, dtype=float),
        x_label=mt.x_label, x_unit=mt.x_unit,
        y_label=mt.y_label, y_unit=mt.y_unit,
        x_lo=mt.x_lo if mt.HasField("x_lo") else None,
        x_hi=mt.x_hi if mt.HasField("x_hi") else None,
        sigma=np.asarray(mt.sigma, dtype=float) if len(mt.sigma) else None)


# --- reading ---------------------------------------------------------------- #
def _status_to_proto(status: int):
    return pb.OK if not status else pb.ERROR


def _code_to_proto(status) -> int:
    """A non-OK Reading.status as the wire's int32 ``code`` (field 6): the status
    itself, or 1 (a failed read) for one that is not an int32."""
    try:
        code = int(status)
    except (TypeError, ValueError, OverflowError):
        return STATUS_FAILED
    return code if -2**31 <= code < 2**31 else STATUS_FAILED


def _status_from_proto(m) -> int:
    """The app's Reading.status of a wire Reading: 0 when OK; else WHY it has no
    value — the ``code`` the sending app set (underrange, sensor off, …), or a
    failed read (1) when it is 0: a peer that predates the field."""
    if m.status in (pb.OK, pb.STATUS_UNSPECIFIED):
        return 0
    return int(m.code) or STATUS_FAILED


class FramePayload:
    """A live video frame as plain bytes — the Qt-free wire form (DESIGN §9).
    The AGENT encodes a QImage into one of these before the net layer sees it;
    the VIEWER decodes back to a QImage before publishing locally. net/ stays
    Qt-free. encoding: "jpeg" (documentation) | "rgb888" (raw, bit-exact)."""

    __slots__ = ("data", "encoding", "width", "height")

    def __init__(self, data: bytes, encoding: str, width: int, height: int):
        self.data = data
        self.encoding = encoding
        self.width = int(width)
        self.height = int(height)


def reading_to_proto(r: Reading, device_uuid: str) -> pb.Reading:
    m = pb.Reading(device_uuid=device_uuid, source_id=r.source, t=float(r.t),
                   status=_status_to_proto(r.status), partial=bool(r.partial),
                   code=_code_to_proto(r.status) if r.status else 0)   # why no value
    v = r.value
    if isinstance(v, Trace):
        m.trace.CopyFrom(trace_to_proto(v))
    elif isinstance(v, (bool, np.bool_)):
        m.boolean = bool(v)
    elif isinstance(v, numbers.Real):
        m.scalar = float(v)
    elif isinstance(v, str):
        m.text = v
    elif isinstance(v, FramePayload):
        m.frame.data = v.data
        m.frame.encoding = v.encoding
        m.frame.width = v.width
        m.frame.height = v.height
    return m


def reading_from_proto(m: pb.Reading, origin: str = "hub") -> Reading:
    """A wire Reading as an app Reading, marked ``origin`` ("hub": it came from
    the hub, so a viewer's StoreWriter keeps it out of the sync)."""
    which = m.WhichOneof("payload")
    if which == "frame":
        value = FramePayload(bytes(m.frame.data), m.frame.encoding,
                             m.frame.width, m.frame.height)
    elif which == "trace":
        value = trace_from_proto(m.trace)
    elif which == "boolean":
        value = m.boolean
    elif which == "scalar":
        value = m.scalar
    elif which == "text":
        value = m.text
    else:
        value = float("nan")
    return Reading(device=m.device_uuid, source=m.source_id, t=m.t,
                   value=value, status=_status_from_proto(m), partial=m.partial,
                   origin=origin)


# --- tag (own reliable channel, §7.3) --------------------------------------- #
_ORIGIN_TO_PROTO = {
    ORIGIN_USER: pb.TAG_ORIGIN_USER, ORIGIN_DEVICE: pb.TAG_ORIGIN_DEVICE,
    ORIGIN_PROCESSOR: pb.TAG_ORIGIN_PROCESSOR, ORIGIN_SYSTEM: pb.TAG_ORIGIN_SYSTEM,
    ORIGIN_PROCEDURE: _pb.TAG_ORIGIN_PROCEDURE,
}
_ORIGIN_FROM_PROTO = {v: k for k, v in _ORIGIN_TO_PROTO.items()}
_SEVERITY_TO_PROTO = {
    "info": pb.TAG_INFO, "warn": pb.TAG_WARN,
    "error": pb.TAG_ERROR, "critical": pb.TAG_CRITICAL,
}
_SEVERITY_FROM_PROTO = {v: k for k, v in _SEVERITY_TO_PROTO.items()}


def tag_to_proto(m: Marker) -> pb.Tag:
    t = pb.Tag(
        id=m.id, t=float(m.t), kind=m.kind or "", label=m.label or "",
        comment=m.comment or "", color=m.color or "",
        origin_kind=_ORIGIN_TO_PROTO.get(m.origin_kind, pb.TAG_ORIGIN_USER),
        origin_id=m.origin_id or "", scope=m.scope or "global",
        severity=_SEVERITY_TO_PROTO.get(m.severity, pb.TAG_INFO),
        version=int(m.version), deleted=bool(m.deleted))
    if m.t_end is not None:
        t.t_end = float(m.t_end)
    # payload values go on the wire as strings (map<string,string>)
    for k, v in (m.payload or {}).items():
        t.payload[str(k)] = v if isinstance(v, str) else str(v)
    # membership (DESIGN §18.2): `projects` for old peers, and the FULL typed list
    # (project: refs first, then sample:/procedure:) under `refs`
    t.projects.extend(m.projects or [])
    t.refs.extend(full_refs(m))
    return t


def tag_from_proto(t: pb.Tag) -> Marker:
    return Marker(
        id=t.id, t=t.t,
        kind=t.kind or "tag", label=t.label, comment=t.comment,
        color=t.color or "#ffd54f",
        t_end=t.t_end if t.HasField("t_end") else None,
        origin_kind=_ORIGIN_FROM_PROTO.get(t.origin_kind, ORIGIN_USER),
        origin_id=t.origin_id, scope=t.scope or "global",
        severity=_SEVERITY_FROM_PROTO.get(t.severity, "info"),
        payload=dict(t.payload), projects=list(t.projects),
        version=int(t.version), deleted=bool(t.deleted),
        # `projects` is authoritative for the project dimension (an old peer edits
        # only it); `refs` contributes everything else
        refs=split_refs(list(t.refs))[1])


# --- project (shared experiment index, §8.1) -------------------------------- #
# The wire form is the project's portable RECORD dict (Project.to_record()), which
# is already proto-shaped — so these are thin json_format wrappers. The hub stores
# the record as a real folder; the client renders it into a cache folder.
def project_to_proto(rec: dict) -> pb.Project:
    p = json_format.ParseDict({k: v for k, v in rec.items() if k != "layouts"},
                              pb.Project(), ignore_unknown_fields=True)
    # (json_format searches every text for broken characters, which takes 80 ms for the
    # 2 MB a project can have; this refuses them as well)
    p.layouts.update(rec.get("layouts") or {})
    return p


def project_from_proto(p: pb.Project) -> dict:
    rec = json_format.MessageToDict(p, preserving_proto_field_name=True)
    rec.setdefault("id", p.id)                   # MessageToDict omits defaults —
    rec.setdefault("version", int(p.version) or 1)   # guarantee the keys the
    rec["deleted"] = bool(p.deleted)             # client's LWW/materialise needs
    return rec


# --- sample (lab-wide catalog, §18.2) ---------------------------------------- #
def sample_to_proto(s: Sample) -> Any:
    """A Sample as a wire ``pb.Sample`` (fields: str -> str)."""
    w = _pb.Sample(id=s.id, name=s.name or "", description=s.description or "",
                   created=s.created or "", modified=s.modified or "",
                   origin_id=s.origin_id or "", version=int(s.version),
                   deleted=bool(s.deleted))
    w.parents.extend(str(p) for p in (s.parents or []))
    for k, v in (s.fields or {}).items():
        w.fields[str(k)] = v if isinstance(v, str) else str(v)
    return w


def sample_from_proto(w: Any) -> Sample:
    return Sample(id=w.id, name=w.name, description=w.description,
                  parents=list(w.parents), fields=dict(w.fields),
                  created=w.created, modified=w.modified, origin_id=w.origin_id,
                  version=int(w.version), deleted=bool(w.deleted))
