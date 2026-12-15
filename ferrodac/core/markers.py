"""Session time base + the tag model (DESIGN §7.3).

A **SessionClock** gives every panel one shared time origin, so a vertical line
drawn at instant T lands at the same place in *every* chart.

The **Tag** entity itself (and its constants) lives in the Qt-free `core.tag`
module — re-exported here so existing imports keep working. This module adds the
Qt model on top: the **TagStore** (`MarkerModel`), a live, id-keyed collection
that merges last-write-wins by version, tombstones deletes, and signals charts /
the event log to re-render. Class names stay `Marker`/`MarkerModel` (no churn for
the many UI call sites); `Tag`/`TagStore` are the §7.3 aliases.

**Campaign events** (SYSTEM tags of kind ``campaign-event``, ``core.reserved``)
belong to a newer ferroDAC: the model keeps them in the catalog exactly as received
(``upsert``, ``from_list``/``to_list``, ``snapshot``, ``raw``) but every query the
views, exports and edit paths use leaves them out (``all``/``visible``/``get``/
``of_kind``), and every local change to one raises ``ReadOnlyTagError``. The kind
itself is refused for new local writes (``add``, ``upsert_local``, a change of a
tag's kind to it); a pre-1.4.1 user tag of that free-text kind stays ordinary.
"""

from __future__ import annotations

import logging
import time
import uuid as _uuid

from .. import _qtbinding  # noqa: F401  selects QT_API before qtpy import
from qtpy.QtCore import QObject, QTimer, Signal

from .recordkind import accepts_record
from .reserved import (READ_ONLY_TAG, RESERVED_KIND, ReadOnlyTagError,
                       ReservedProjectError, is_reserved_project_id, is_reserved_tag,
                       is_reserved_tag_kind, lab_refusal)

# Re-export the Qt-free entity + constants so `from ..core.markers import …`
# (Marker, RECORDING, ORIGIN_*, …) keeps resolving exactly as before.
from .tag import (  # noqa: F401
    TAG, RECORDING, MEDIA, REC_START, REC_STOP,
    ORIGIN_USER, ORIGIN_DEVICE, ORIGIN_PROCESSOR, ORIGIN_SYSTEM, ORIGIN_PROCEDURE,
    REF_DIMS, REF_PROJECT, REF_SAMPLE, REF_PROCEDURE, SAMPLE_KIND, NO_SAMPLE,
    SEVERITIES, GROUP_AXES, SUGGESTED_KINDS, Marker, Tag, color_for, group_key,
    group_keys, is_movable, marker_from_dict, marker_to_dict, make_ref, parse_ref,
    ref_ids, split_refs, full_refs, in_device_lens,
    _KIND_LABEL, _SEVERITY_COLOR, _KIND_COLOR)


class SessionClock:
    """Maps absolute epoch time ↔ seconds since the session started."""

    def __init__(self, t0: float | None = None):
        self.t0 = time.time() if t0 is None else t0

    def rel(self, t: float) -> float:
        return t - self.t0

    def abs(self, x: float) -> float:
        return self.t0 + x

    def now(self) -> float:
        return time.time()


class MarkerModel(QObject):
    """The TagStore: id-keyed, LWW-by-version, tombstoned.

    Signals:
      * ``changed``      — any mutation (UI re-render; coarse, no-arg).
      * ``tag_changed``  — a *local* create/edit, by id → the hub-sync glue
                           publishes it. NOT fired for remote ``upsert`` (so the
                           sync never echoes a tag back to the hub).
      * ``tag_removed``  — a *local* delete, by id → glue issues a DeleteTag.
      * ``view_changed`` — the hide state (tags / groups) changed → persist it.
                           A VIEW preference: per machine, never synced.
      * ``highlight_changed(mid)`` — the tag under the pointer in the Events
                           list ("" = none); charts thicken that tag's line.
    """

    changed = Signal()
    tag_changed = Signal(str)
    tag_removed = Signal(str)
    view_changed = Signal()
    highlight_changed = Signal(str)

    def _notify(self) -> None:
        """Coalesced ``changed``: one real emission per event-loop turn. The hub
        sync upserts tags ONE AT A TIME, and every emission fanned out to a full
        Events-dock rebuild + a marker re-sync on every chart — with a few hundred
        tags in the catalog that was O(N²) widget/scene churn per sync burst
        (watchdog-measured GUI stalls of 20-75 s on reconnect)."""
        t = getattr(self, "_notify_timer", None)
        if t is None:
            t = self._notify_timer = QTimer(self)
            t.setSingleShot(True)
            t.setInterval(0)
            t.timeout.connect(self.changed.emit)
        t.start()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._markers: dict[str, Marker] = {}
        self._unparsed: list = []            # catalog entries from_list could not
        #                                      read; kept verbatim so to_list() writes
        #                                      them back (never synced to the hub)
        self._label_counter = 0
        self.default_projects: list = []     # new tags are filed under these (the
        #                                      active project) unless add() overrides
        self._lens: "set | None" = None      # project-id filter for the views;
        #                                      None = show all (no lens)
        self._device_lens: "frozenset | None" = None   # the curated device ids:
        #                                      unfiled device events of others are
        #                                      kept off the views; None = no lens
        self._hidden: set = set()            # tag ids hidden one by one
        self._hidden_groups: set = set()     # "axis:value" keys (tag.group_keys)
        self._highlight = ""                 # the hovered tag id ("" = none)
        self._sample_for = None              # (t) -> sample id | None: the sample
        self._local_only: set = set()        # ids never published to the hub (a
        #                                      procedure's error tags, DESIGN §18.4)
        #                                      whose span covers t (set_sample_resolver)

    # -- local mutations (user/recorder; bump version + announce locally) ----
    def add(self, t: float, label: str = "", comment: str = "", kind: str = TAG,
            color: str = None, mid: str = None, t_end: float = None,
            run_dir: str = None, origin_kind: str = ORIGIN_USER,
            origin_id: str = "", scope: str = "global",
            severity: str = "info", payload: dict = None,
            projects: list = None, immutable: bool = None,
            refs: "list | None" = None) -> str:
        """Create a tag; returns its id. ``projects`` defaults to
        ``default_projects``; ``refs`` are typed refs ("sample:<id>",
        "procedure:<id>"; a "project:<id>" entry is filed under ``projects``).
        Without a sample ref the tag is stamped with the sample whose span covers
        ``t`` (``stamp_membership``).

        Raises ``ReadOnlyTagError`` for a reserved kind (``campaign-event``: only a
        newer ferroDAC writes those) or a ``mid`` that names a campaign event, and
        ``ReservedProjectError`` when it would file the tag under the Lab."""
        if is_reserved_tag_kind(kind):
            raise ReadOnlyTagError(RESERVED_KIND)
        if mid is None:
            mid = _uuid.uuid4().hex
        else:
            self._check_writable(mid)
        self._label_counter += 1
        color = color or color_for(kind, severity)
        if not label:
            label = _KIND_LABEL.get(kind, f"T{self._label_counter}")
        projs = list(projects) if projects is not None else list(self.default_projects)
        ref_projs, other_refs = split_refs(refs or [])
        projs += [p for p in ref_projs if p not in projs]
        if any(is_reserved_project_id(p) for p in projs):
            raise ReservedProjectError(lab_refusal("curated"))
        m = Marker(mid, float(t), kind, label, comment, color, t_end, run_dir,
                   origin_kind, origin_id, scope, severity, dict(payload or {}), projs,
                   refs=other_refs)
        # immutability defaults to the kind/origin rule (photos + emitted events
        # are fixed) unless the caller states otherwise (§ immutable tags)
        m.immutable = (not is_movable(m)) if immutable is None else bool(immutable)
        self.stamp_membership(m)
        self._markers[mid] = m
        self._local(mid)
        return mid

    def add_to_project(self, mid: str, pid: str) -> None:
        """File tag ``mid`` under project ``pid`` too. Never a campaign event
        (``ReadOnlyTagError``), never under the Lab (``ReservedProjectError``)."""
        self._check_writable(mid)
        if is_reserved_project_id(pid):
            raise ReservedProjectError(lab_refusal("curated"))
        m = self._markers.get(mid)
        if m is not None and pid and pid not in m.projects:
            m.projects = list(m.projects) + [pid]
            self._local(mid)

    def remove_from_project(self, mid: str, pid: str) -> None:
        """Take tag ``mid`` out of project ``pid``; refused like ``add_to_project``."""
        self._check_writable(mid)
        if is_reserved_project_id(pid):
            raise ReservedProjectError(lab_refusal("curated"))
        m = self._markers.get(mid)
        if m is not None and pid in (m.projects or []):
            m.projects = [p for p in m.projects if p != pid]
            self._local(mid)

    def remove(self, mid: str) -> None:
        """Tombstone (not a hard drop) so the delete propagates across peers. A
        campaign event is never deleted here (``ReadOnlyTagError``)."""
        self._check_writable(mid)
        m = self._markers.get(mid)
        if m is None or m.deleted:
            return
        m.deleted = True
        m.version += 1
        self._notify()
        self.tag_removed.emit(mid)

    def move(self, mid: str, t: float) -> None:
        """Drag a marker's time. Refused for immutable events (a photo / an
        emitted alarm is a fixed instant) — the chart also makes those lines
        non-draggable, so this is defense in depth against a stray call. A
        campaign event is never moved (``ReadOnlyTagError``)."""
        self._check_writable(mid)
        m = self._markers.get(mid)
        if m is not None and is_movable(m):
            m.t = float(t)
            self._local(mid)

    def update(self, mid: str, **fields) -> None:
        """Edit tag ``mid``'s fields. Refused (``ReadOnlyTagError``) for a campaign
        event, and for a change of kind TO ``campaign-event``: the type is reserved
        for a newer ferroDAC's events. A tag that already has that kind (a user's,
        from before 1.4.1) keeps it through an edit."""
        self._check_writable(mid)
        m = self._markers.get(mid)
        if is_reserved_tag_kind(fields.get("kind")) and (
                m is None or m.kind != fields.get("kind")):
            raise ReadOnlyTagError(RESERVED_KIND)
        if m is None:
            return
        for k, v in fields.items():
            setattr(m, k, v)
        self._local(mid)

    # -- campaign events: read-only on this version (core.reserved) ------------
    def is_read_only(self, mid: str) -> bool:
        """True for a campaign event (live or tombstoned): kept as received,
        never changed or shown here."""
        m = self._markers.get(mid)
        return m is not None and is_reserved_tag(m)

    def _check_writable(self, mid: str) -> None:
        if self.is_read_only(mid):
            raise ReadOnlyTagError(READ_ONLY_TAG)

    def _local(self, mid: str) -> None:
        """A local create/edit: bump version, re-render, and offer to the hub."""
        m = self._markers.get(mid)
        if m is not None:
            m.version += 1
        self._notify()
        self.tag_changed.emit(mid)

    # -- membership stamping (DESIGN §18.2) ----------------------------------
    def set_sample_resolver(self, fn) -> None:
        """``fn(t) -> sample id | None``: the sample whose span covers ``t`` (the
        app wires it to the ``sample`` region tags, core.samples.current_sample_at).
        None switches stamping off."""
        self._sample_for = fn

    def stamp_membership(self, m: Marker) -> Marker:
        """Stamp a new local tag with the sample mounted at its time: when ``m``
        has no ``sample:`` ref and the resolver names one for ``m.t``, append
        ``sample:<id>``. The ONE stamping rule for ``add()`` and device-emitted
        tags (``upsert_local``); it never touches ``projects`` (``add()`` files
        under ``default_projects``, device tags stay project-less). Returns ``m``."""
        fn = self._sample_for
        if fn is None or ref_ids(m, REF_SAMPLE):
            return m
        sid = fn(m.t)
        if sid:
            m.refs = list(m.refs or []) + [make_ref(REF_SAMPLE, sid)]
        return m

    def sample_ids(self, markers=None) -> list:
        """The sample ids the live tags (or ``markers``) reference, sorted — what
        the Events filter's Sample axis lists (with ``(none)``)."""
        out: set = set()
        for m in (self.all() if markers is None else markers):
            out.update(ref_ids(m, REF_SAMPLE))
        return sorted(out)

    # -- remote merge (hub-sync glue; LWW, no re-publish) --------------------
    def upsert(self, m: Marker) -> bool:
        """Merge a tag from a peer. Last-write-wins on ``version``
        (``recordkind.accepts``: a same-version write is taken unless both are
        live). Returns True if it changed our state. Emits only
        ``changed`` (never ``tag_changed``) so it does not echo back to the hub.

        The fields that never travel (``run_dir`` — where THIS machine keeps a
        recording's data — and ``immutable``) are local: a peer's version arrives
        without them, so they are carried over from the tag being replaced (a peer
        renaming a recording must not cut it off its bundle here)."""
        cur = self._markers.get(m.id)
        if not accepts_record(cur, m):
            return False                         # stale, or a same-version re-send
        if cur is not None:
            if m.run_dir is None:
                m.run_dir = cur.run_dir
            if m.immutable is None:
                m.immutable = cur.immutable
        self._markers[m.id] = m
        self._notify()
        return True

    def upsert_local(self, m: Marker) -> bool:
        """Ingest a pre-built tag that originated on THIS box — a device/processor
        raised it via ``emit_tag`` (the marker is fully built, unlike ``add``'s
        by-field create). Store it by id and announce it LOCALLY (``tag_changed``)
        so the hub-sync publishes it to peers. This is the crucial difference from
        ``upsert``, which is for tags merged FROM a peer and stays silent to avoid
        echoing them back. LWW-guarded like ``upsert`` so a stray re-emit of the
        same id can't clobber a newer edit. Returns True if it changed our state.

        Refused (False, logged) for the ``campaign-event`` kind and over a campaign
        event: a device or procedure on this box never writes that kind, nor
        overwrites one that arrived. Refused too for a tag filed under the Lab
        (its ``projects`` or a ``project:`` ref): nothing is filed under it here."""
        why = (RESERVED_KIND if is_reserved_tag_kind(m.kind)
               else READ_ONLY_TAG if self.is_read_only(m.id)
               else lab_refusal("curated")
               if any(is_reserved_project_id(p) for p in
                      [*(m.projects or ()), *split_refs(m.refs or ())[0]])
               else "")
        if why:
            logging.getLogger("ferrodac").warning(
                "tag %s (%s) from this box not stored: %s", m.id, m.kind, why)
            return False
        if not accepts_record(self._markers.get(m.id), m):
            return False                         # stale, or a same-version re-emit
        if not m.deleted:
            self.stamp_membership(m)             # the sample mounted at m.t (§18.2);
        #                                          project filing stays the device's
        self._markers[m.id] = m
        self._local(m.id)                        # bump + changed + tag_changed → publish
        return True

    # -- queries -------------------------------------------------------------
    def get(self, mid: str) -> Marker | None:
        """The live tag ``mid``; None for a tombstone, an unknown id and a
        campaign event (read-only and never shown here: ``raw`` has it)."""
        m = self._markers.get(mid)
        return None if (m is not None and (m.deleted or is_reserved_tag(m))) else m

    def all(self) -> list[Marker]:
        """Every live tag this version shows, by time: tombstones and campaign
        events (kept in the catalog, never shown) are left out."""
        return sorted((m for m in self._markers.values()
                       if not m.deleted and not is_reserved_tag(m)),
                      key=lambda m: m.t)

    # -- project lens (filter the VIEWS, never the catalog) ------------------
    def set_lens(self, project_ids) -> None:
        """Show only tags in these projects (+ unfiled). None = show everything.
        Changes what the views render; the catalog (all()/to_list) is untouched."""
        self._lens = set(project_ids) if project_ids is not None else None
        self._notify()

    @property
    def lens(self):
        return None if self._lens is None else set(self._lens)

    def set_device_lens(self, device_ids) -> None:
        """Keep the UNFILED device events of devices outside ``device_ids`` (the
        active project's curated devices, tag.curated_device_ids) off the views;
        None = no device lens. Like the project lens it filters the views, never
        the catalog. Re-applying the same set is a no-op (no re-render)."""
        lens = frozenset(device_ids) if device_ids is not None else None
        if lens != self._device_lens:
            self._device_lens = lens
            self._notify()

    @property
    def device_lens(self) -> "frozenset | None":
        return self._device_lens

    def visible(self, include_hidden: bool = False) -> list[Marker]:
        """Tags the views render, by time: the active lens (everything when there
        is none; else the lens's projects plus UNFILED tags, which are global),
        narrowed by the device lens (tag.in_device_lens), minus the hidden tags
        and hidden groups. ``include_hidden`` keeps the hidden ones (the Events
        list's 'Hidden' mode, the editor's /rec macro)."""
        ms = self.all()
        if self._lens is not None:
            ms = [m for m in ms if not m.projects or (set(m.projects) & self._lens)]
        if self._device_lens is not None:
            ms = [m for m in ms if in_device_lens(m, self._device_lens)]
        if include_hidden or not (self._hidden or self._hidden_groups):
            return ms
        return [m for m in ms if self.hidden_reason(m) is None]

    def outside_device_lens(self, include_hidden: bool = True) -> int:
        """Tags the device lens keeps off the views: the events of devices the
        active project does not curate (0 without a device lens). Only an
        UNFILED tag can fail it, and an unfiled tag is in every project lens, so
        this is also what it hides from the project lens's view.
        ``include_hidden=False`` leaves out the ones the hide state keeps off the
        views anyway: what dropping the device lens would bring into view."""
        lens = self._device_lens
        if lens is None:
            return 0
        return sum(1 for m in self._markers.values()
                   if not m.deleted and not is_reserved_tag(m)
                   and not in_device_lens(m, lens)
                   and (include_hidden or self.hidden_reason(m) is None))

    # -- show / hide (a view preference: per machine, never synced) ----------
    def set_hidden(self, mid: str, hidden: bool = True) -> None:
        """Hide one tag from every view (list, charts, timeline), or show it again."""
        if (mid in self._hidden) != bool(hidden):
            (self._hidden.add if hidden else self._hidden.discard)(mid)
            self._view_changed()

    def is_hidden(self, mid: str) -> bool:
        return mid in self._hidden

    def set_group_hidden(self, key: str, hidden: bool = True) -> None:
        """Hide every tag in a group (an "axis:value" key, see tag.group_keys)."""
        if (key in self._hidden_groups) != bool(hidden):
            (self._hidden_groups.add if hidden else self._hidden_groups.discard)(key)
            self._view_changed()

    def is_group_hidden(self, key: str) -> bool:
        return key in self._hidden_groups

    @property
    def hidden_groups(self) -> set:
        return set(self._hidden_groups)

    def hidden_reason(self, m) -> "str | None":
        """Why `m` is hidden: "tag" when hidden by itself, else the first hidden
        group it belongs to, else None (shown). The sample axis is multi-valued:
        a tag with several sample refs is hidden when ANY of them is."""
        if m.id in self._hidden:
            return "tag"
        if self._hidden_groups:
            for key in group_keys(m):
                if key in self._hidden_groups:
                    return key
        return None

    def hidden_count(self) -> int:
        """Tags in the lens that the hide state keeps off the views."""
        if not (self._hidden or self._hidden_groups):
            return 0
        return sum(1 for m in self.visible(include_hidden=True)
                   if self.hidden_reason(m) is not None)

    def unhide_all(self) -> None:
        if self._hidden or self._hidden_groups:
            self._hidden.clear()
            self._hidden_groups.clear()
            self._view_changed()

    def group_counts(self, axis: str, markers=None) -> dict:
        """value → how many of `markers` (default: the lens, hidden included) are
        in that group on `axis` — what the filter list shows next to each value."""
        pre = axis + ":"
        counts: dict = {}
        for m in (self.visible(include_hidden=True) if markers is None else markers):
            for key in group_keys(m):
                if key.startswith(pre):
                    counts[key[len(pre):]] = counts.get(key[len(pre):], 0) + 1
        return counts

    def view_state(self) -> dict:
        """The hide state to persist: hidden tag ids (minus tombstoned ones) and
        hidden group keys."""
        live = sorted(mid for mid in self._hidden
                      if not (mid in self._markers and self._markers[mid].deleted))
        return {"hidden": live, "hidden_groups": sorted(self._hidden_groups)}

    def load_view_state(self, data) -> None:
        """Restore view_state(). Not an edit: re-renders, no ``view_changed``."""
        if not isinstance(data, dict):
            return
        hidden, groups = data.get("hidden"), data.get("hidden_groups")
        self._hidden = {x for x in (hidden if isinstance(hidden, list) else [])
                        if isinstance(x, str)}
        self._hidden_groups = {x for x in (groups if isinstance(groups, list) else [])
                               if isinstance(x, str)}
        self._notify()

    def _view_changed(self) -> None:
        self._notify()
        self.view_changed.emit()

    # -- hover highlight (Events list card ↔ the tag's line in every chart) ----
    def set_highlight(self, mid: "str | None") -> None:
        mid = mid or ""
        if mid != self._highlight:
            self._highlight = mid
            self.highlight_changed.emit(mid)

    @property
    def highlight(self) -> str:
        return self._highlight

    def of_kind(self, kind: str) -> list[Marker]:
        return [m for m in self.all() if m.kind == kind]

    def raw(self, mid: str) -> "Marker | None":
        """The marker by id INCLUDING tombstones (unlike get()). The hub-sync
        glue needs this to publish a just-deleted tag's tombstone."""
        return self._markers.get(mid)

    # -- local-only tags (kept on this machine, never offered to the hub) -----
    def mark_local_only(self, mid: str, on: bool = True) -> None:
        """Keep tag ``mid`` on this machine: the hub-sync glue skips it (its
        ``tag_changed`` publish and the connect-time push). A procedure's error tags
        use it (DESIGN §18.4: "at most one LOCAL procedure-error tag"). Per session;
        the owner re-marks such tags after a restart."""
        if on:
            self._local_only.add(mid)
        else:
            self._local_only.discard(mid)

    def is_local_only(self, mid: str) -> bool:
        return mid in self._local_only

    def snapshot(self) -> list[Marker]:
        """Every marker, tombstones included — what to push to a hub on connect
        so it converges on both our live tags and our offline deletes. Entries
        from_list could not read are not markers and are never included."""
        return list(self._markers.values())

    # -- serialization (persists tombstones so offline deletes still sync) ---
    def to_list(self, *, include_unparsed: bool = True,
                include_reserved: bool = True) -> list:
        """Every marker as a dict (tombstones included), sorted by time, followed
        by the entries the last from_list could not read, verbatim — so saving
        the catalog never drops an entry this version fails to parse. Consumers
        that need well-formed marker dicts (exports) pass include_unparsed=False;
        the ones that show or export tags (tag.list, tags.csv) also pass
        include_reserved=False: campaign events are saved, never shown — nor a
        tombstone of their kind (the hub's keeps no origin to tell them apart)."""
        out = [marker_to_dict(m)
               for m in sorted(self._markers.values(), key=lambda m: m.t)
               if include_reserved or not (
                   is_reserved_tag(m) or (m.deleted and is_reserved_tag_kind(m.kind)))]
        return out + list(self._unparsed) if include_unparsed else out

    def from_list(self, data: "list | None") -> "tuple[int, list]":
        """Replace the catalog with `data` (a list of marker dicts; None = empty).
        Returns ``(n_loaded, bad)``: the number of tags now in the catalog and the
        entries that could not be read (non-dicts, no id, bad field values). The
        bad entries are kept and re-emitted by to_list(). A duplicate id keeps the
        higher version (a tie keeps the later entry). Parses into a fresh dict and
        swaps it in only at the end; raises ValueError, with the catalog
        untouched, if `data` is not a list."""
        if data is None:
            data = []
        if not isinstance(data, list):
            raise ValueError(f"tag catalog must be a list, not {type(data).__name__}")
        fresh: dict[str, Marker] = {}
        bad: list = []
        for d in data:
            if not isinstance(d, dict):
                bad.append(d)
                continue
            try:
                m = marker_from_dict(d)
                cur = None if m is None else fresh.get(m.id)   # an unhashable id raises
            except (TypeError, ValueError, KeyError, OverflowError):
                m = None                         # e.g. version: Infinity, a 400-digit t
            if m is None:
                bad.append(d)
                continue
            if cur is None or m.version >= cur.version:
                fresh[m.id] = m
        self._markers = fresh
        self._unparsed = bad
        self._label_counter = 0
        self._notify()
        return len(fresh), list(bad)

    def clear(self) -> None:
        if self._markers or self._unparsed:
            self._markers.clear()
            self._unparsed = []
            self._notify()


# §7.3 vocabulary alias — the canonical model name stays MarkerModel so existing
# UI call sites are untouched; new (net/hub) code speaks TagStore.
TagStore = MarkerModel
