"""The Tag entity — a first-class, Qt-free datatype (DESIGN §7.3).

A **Tag** (historically a *Marker*) is a discrete, timestamped, semantic event:
the opposite of a Source's continuous, expendable metric. It is reliable,
editable, and merges across instances **by id, last-write-wins on `version`**,
with tombstones so deletes propagate.

Vocabulary:

* ``kind`` — an OPEN string (``tag``, ``recording``, ``media``, ``alarm``,
  ``sample``, ``result``, …); ``SUGGESTED_KINDS`` are the usual ones. One is
  reserved: ``campaign-event`` belongs to a newer ferroDAC and is read-only and
  never shown here (``core.reserved``, DESIGN §8.4).
* ``origin_kind`` — who emitted it: ``user`` | ``device`` | ``processor`` |
  ``system`` | ``procedure`` (a procedure run's result/error, DESIGN §18.4).
* ``severity`` — a closed enum (``SEVERITIES``).
* membership — ``projects`` (project ids, the curation lens, §8.1) and ``refs``:
  typed ``"<dim>:<id>"`` refs for the OTHER dimensions (``sample:<id>``,
  ``procedure:<instance id>``; ``REF_DIMS``), never ``project:`` (DESIGN §18.2).
  On disk and on the wire the full list (``full_refs``: ``project:`` refs first)
  is written and split again on read (``split_refs``), so ``projects`` stays the
  one place for the project dimension. A ``sample`` region tag (kind ``sample``,
  ``refs ["sample:<id>"]``) is a span during which that sample was mounted.

This module is deliberately **Qt-free** so the net layer (`ferrodac.net`, which
runs grpc.aio in worker threads) can convert tags without importing a GUI
toolkit. The Qt model that owns a live collection of these — the `TagStore` —
lives in `markers.py` and re-exports everything here.
"""

from __future__ import annotations

from dataclasses import dataclass, field

TAG = "tag"
RECORDING = "recording"
MEDIA = "media"          # a photo/clip event (DESIGN §9): the FILE lives in the
#                          project's media/ dir; the tag is its timestamped
#                          reference — payload {"file": <project-relative path>,
#                          "source": <camera key>, "format": "png"|...}
# legacy point kinds (still parsed from old sessions)
REC_START = "record-start"
REC_STOP = "record-stop"

# origin.kind — provenance of a tag (the "who emitted it" axis)
ORIGIN_USER = "user"
ORIGIN_DEVICE = "device"
ORIGIN_PROCESSOR = "processor"
ORIGIN_SYSTEM = "system"
ORIGIN_PROCEDURE = "procedure"   # a procedure run's result/error tag (DESIGN §18.4)

# typed membership refs "<dim>:<id>" (DESIGN §18.2); a closed set of dims for now
# ("run:" is reserved, not produced). "project" refs live in Marker.projects.
REF_PROJECT = "project"
REF_SAMPLE = "sample"
REF_PROCEDURE = "procedure"
REF_DIMS = (REF_PROJECT, REF_SAMPLE, REF_PROCEDURE)
SAMPLE_KIND = "sample"           # the kind of a "this sample was mounted" region tag

# severity — a small CLOSED enum (kind stays an open string)
SEVERITIES = ("info", "warn", "error", "critical")

_KIND_COLOR = {TAG: "#ffd54f", RECORDING: "#ff6b6b", MEDIA: "#4dabf7",
               REC_START: "#69db7c", REC_STOP: "#ff6b6b"}
_KIND_LABEL = {RECORDING: "REC", REC_START: "REC", REC_STOP: "STOP",
               MEDIA: "📷"}
# severity tints the marker when the kind doesn't pin a colour itself
_SEVERITY_COLOR = {"warn": "#ffa94d", "error": "#ff6b6b", "critical": "#f03e3e"}


@dataclass
class Marker:
    """A tag/event on the shared session clock. See module docstring + §7.3."""
    id: str                       # UUID hex — globally unique → cross-instance merge
    t: float                      # absolute epoch seconds (point, or region start)
    kind: str = TAG               # OPEN string: tag|recording|alarm|calibration|…
    label: str = ""
    comment: str = ""
    color: str = "#ffd54f"
    t_end: float | None = None    # region end (None = point, or live recording)
    run_dir: str | None = None    # for recordings: where the captured data lives
    # -- tag-overhaul fields (DESIGN §7.3) -----------------------------------
    origin_kind: str = ORIGIN_USER    # user|device|processor|system
    origin_id: str = ""               # which user/device/processor emitted it
    scope: str = "global"             # global | device:<uuid> | source:<key>
    severity: str = "info"            # info|warn|error|critical (closed enum)
    payload: dict = field(default_factory=dict)   # open machine-readable map
    projects: list = field(default_factory=list)  # project ids — curation lens (§8.1)
    version: int = 1                  # LWW: higher wins on merge by id
    deleted: bool = False             # tombstone — propagates a delete across peers
    immutable: "bool | None" = None   # is the TIME fixed? True/False is AUTHORITATIVE
    #                                   (a photo/emitted alarm pins to its instant;
    #                                   an explicit False un-pins). None = derive from
    #                                   kind/origin — legacy tags predate the flag.
    #                                   add() resolves None→bool at creation; the
    #                                   label/comment stay editable either way.
    refs: list = field(default_factory=list)      # typed "<dim>:<id>" refs OTHER than
    #                                   project (sample:…, procedure:…) — §18.2; the
    #                                   project dimension stays in `projects`

    @property
    def is_region(self) -> bool:
        return self.t_end is not None

    @property
    def duration(self) -> float:
        return (self.t_end - self.t) if self.t_end is not None else 0.0


def is_movable(m) -> bool:
    """Whether a marker's TIME may be dragged. Immutable events are fixed facts:
    photos (a captured instant) and device/processor/system-emitted events (an
    alarm happened WHEN it happened). User annotations and recording spans stay
    movable (a REC marker moving re-slices its clip — §9.3). The explicit
    `immutable` flag is authoritative in BOTH directions (True pins any tag,
    False un-pins even a photo); only when it is None (a legacy tag persisted
    before the flag existed) do we derive fixedness from the kind/origin."""
    imm = getattr(m, "immutable", None)
    if imm is not None:                        # explicit / add()-resolved flag wins
        return not imm
    if m.kind == MEDIA:                        # legacy tag: photos + clip refs fixed
        return False
    if m.origin_kind in (ORIGIN_DEVICE, ORIGIN_PROCESSOR, ORIGIN_SYSTEM,
                         ORIGIN_PROCEDURE):
        return False                           # emitted facts, not annotations
    return True


# -- view groups (the clutter controls) ---------------------------------------
# A tag belongs to one group per axis; hiding a group hides every tag in it. Keys
# are plain "axis:value" strings, so a persisted filter survives restarts without
# a schema. `label` is the axis that matters in a lived-in session (one device
# event repeated hundreds of times); `device` is the emitting device of a
# device-origin tag (user tags have none).
GROUP_AXES = (("label", "Label"), ("device", "Device"), ("kind", "Type"),
              ("severity", "Severity"), ("origin", "Origin"), ("sample", "Sample"))
NO_SAMPLE = "(none)"             # the sample-axis value of a tag with no sample ref

# types offered when a user creates or edits a tag — an open vocabulary (any string
# is a valid kind; device events bring their own slugs), these are just the usual ones
SUGGESTED_KINDS = (TAG, "note", "alarm", "calibration", "maintenance", "sample")


def group_key(axis: str, value: str) -> str:
    return f"{axis}:{value}"


def group_keys(m) -> tuple:
    """The filter groups `m` belongs to (see GROUP_AXES). The sample axis is
    multi-valued: one ``sample:<id>`` key per sample ref, ``sample:(none)`` when
    the tag has none."""
    keys = [group_key("label", m.label), group_key("kind", m.kind),
            group_key("severity", m.severity), group_key("origin", m.origin_kind)]
    if m.origin_kind == ORIGIN_DEVICE and m.origin_id:
        keys.append(group_key("device", m.origin_id))
    samples = ref_ids(m, REF_SAMPLE)
    keys.extend(group_key("sample", sid) for sid in (samples or [NO_SAMPLE]))
    return tuple(keys)


# -- the curated-devices lens (the Events dock's "Only curated devices") -------
# Device events are filed under no project (a driver does not know one), so the
# project lens lets every device's events through in every project. This lens
# keeps the device events of the devices the active project CURATES: those with a
# channel in its curated list. One id names a device everywhere: a driver stamps
# ``origin_id = data_id`` (the uuid once onboarded, else the instance_id), its
# Readings, and so its channel keys ``"<data_id>/<source>"``, use the same id, and
# a hub device's id on a viewer is the agent's data_id too (net.convert).


def tag_device_id(m) -> str:
    """The device a DEVICE-origin tag came from: its ``origin_id``, else the
    device named by its scope (``device:<id>``, ``source:<id>/<channel>``). ""
    for a tag of any other origin, or a device tag that names no device."""
    if getattr(m, "origin_kind", "") != ORIGIN_DEVICE:
        return ""
    if m.origin_id:
        return str(m.origin_id)
    dim, _sep, rest = str(m.scope or "").partition(":")
    if dim == "device":
        return rest
    if dim == "source":
        return rest.split("/", 1)[0]
    return ""


def curated_device_ids(source_keys, aliases=()) -> frozenset:
    """The ids of the devices behind curated channel keys
    (``"<device id>/<channel>"``). ``aliases`` are ``(uuid, instance_id)`` pairs
    of devices this app knows: when either id of a pair is curated, both count,
    so a tag stamped with the other id (one emitted before the device was
    onboarded, or a channel curated before it was) still matches."""
    ids = {str(k).split("/", 1)[0] for k in source_keys or () if k}
    ids.discard("")
    for pair in aliases or ():
        names = {str(x) for x in pair if x}
        if names & ids:
            ids |= names
    return frozenset(ids)


def in_device_lens(m, device_ids) -> bool:
    """Whether ``m`` passes the curated-devices lens ``device_ids`` (None = no
    lens: everything passes). Only an UNFILED device event can fail it: a tag of
    any other origin (user, procedure, processor, system), a device tag filed in
    a project (the project lens decides those) and a device tag that names no
    device always pass; the rest pass when their device is curated."""
    if device_ids is None or m.projects:
        return True
    dev = tag_device_id(m)
    return not dev or dev in device_ids


# -- typed membership refs (DESIGN §18.2) --------------------------------------
def parse_ref(ref: str) -> "tuple[str, str]":
    """``"<dim>:<id>"`` -> ``(dim, id)``; split at the FIRST colon (an id may hold
    more). A string without a colon parses as ``(ref, "")``."""
    dim, _sep, rid = str(ref).partition(":")
    return dim, rid


def make_ref(dim: str, rid: str) -> str:
    return f"{dim}:{rid}"


def split_refs(refs) -> "tuple[list, list]":
    """A full ref list -> ``(projects, refs)``: the project ids of the
    ``project:`` entries, and every other entry as it is. Order kept, duplicates
    dropped."""
    projects: list = []
    others: list = []
    for r in refs or ():
        r = str(r)
        dim, rid = parse_ref(r)
        if dim == REF_PROJECT:
            if rid and rid not in projects:
                projects.append(rid)
        elif r not in others:
            others.append(r)
    return projects, others


def full_refs(m) -> list:
    """The tag's full membership list as written on disk and on the wire:
    ``project:<id>`` for each project, then the non-project refs."""
    _p, others = split_refs(getattr(m, "refs", None) or ())
    return [make_ref(REF_PROJECT, p) for p in (m.projects or [])] + others


def ref_ids(m, dim: str) -> list:
    """The ids of `m`'s refs in dimension `dim` (``project`` reads
    ``m.projects``)."""
    if dim == REF_PROJECT:
        return list(m.projects or [])
    out = []
    for r in getattr(m, "refs", None) or ():
        d, rid = parse_ref(r)
        if d == dim and rid and rid not in out:
            out.append(rid)
    return out


def color_for(kind: str, severity: str = "info") -> str:
    """The render colour: severity tint wins, else the kind's colour, else gold."""
    return _SEVERITY_COLOR.get(severity) or _KIND_COLOR.get(kind, "#ffd54f")


def marker_to_dict(m: Marker) -> dict:
    return {"id": m.id, "t": m.t, "kind": m.kind, "label": m.label,
            "comment": m.comment, "color": m.color, "t_end": m.t_end,
            "run_dir": m.run_dir, "origin_kind": m.origin_kind,
            "origin_id": m.origin_id, "scope": m.scope, "severity": m.severity,
            "payload": m.payload, "projects": list(m.projects),
            "version": m.version, "deleted": m.deleted, "immutable": m.immutable,
            "refs": full_refs(m)}


def marker_from_dict(d: dict) -> "Marker | None":
    mid = d.get("id")
    if mid is None:
        return None
    # refs: the full list on disk; `projects` stays authoritative for the project
    # dimension (a dict without it takes the project: refs). Legacy dicts have none.
    raw_refs = d.get("refs") or []
    if not isinstance(raw_refs, list):
        raise ValueError(f"tag refs must be a list, not {type(raw_refs).__name__}")
    ref_projects, refs = split_refs(raw_refs)
    projects = d.get("projects")
    return Marker(
        mid, float(d["t"]), d.get("kind", TAG), d.get("label", ""),
        d.get("comment", ""), d.get("color", "#ffd54f"),
        d.get("t_end"), d.get("run_dir"),
        d.get("origin_kind", ORIGIN_USER), d.get("origin_id", ""),
        d.get("scope", "global"), d.get("severity", "info"),
        dict(d.get("payload") or {}),
        list(projects or []) if projects is not None else ref_projects,
        int(d.get("version", 1)), bool(d.get("deleted", False)),
        # ABSENT → None (a legacy tag: is_movable derives from kind); present →
        # keep the stored bool as authoritative (an explicit un-pin round-trips).
        (None if d.get("immutable") is None else bool(d["immutable"])),
        refs)


# §7.3 vocabulary alias — the entity is a Tag; "Marker" is the legacy name.
Tag = Marker
