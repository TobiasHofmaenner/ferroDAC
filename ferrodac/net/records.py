"""RecordSync — mirror one kind of LWW record to a hub channel (DESIGN §18.2).

Tags (§7.3), hub projects (§8.1) and samples (§18.2) all sync the same way, so the
client is written once and parameterised by the stub, the three RPCs and the
converters:

* every published record is held in a pending map (id -> wire record, the newest
  per id) until the hub ANSWERS it, and the records still pending are
  **re-published on every (re)connect**, tombstones included, so a write made
  while the hub was down still converges;
* a live publish of a tombstone goes through the kind's Delete RPC, everything
  else (and every replay) through its Publish RPC (samples pass their Publish RPC
  as the Delete one too, so a tombstone always carries the full record). A replay
  never turns into a Delete: the hub's Delete path bumps the version past a newer
  peer edit, so a delete queued offline would wipe that edit — instead a replayed
  tombstone the hub refuses is reported (below) and the record stays live;
* the hub's answer (the Ack) is read. Taken: the record leaves the pending map.
  The hub acks before its coalesced flush (~1 s), so a hub that dies right after
  could lose a taken record: tags and samples (``_reassert_taken``) therefore keep
  what was taken and send it once more, quietly, at the next session's replay — a
  hub that still holds it (or newer) answers "stale/duplicate" and nothing is said;
  one that lost it takes it back. Not projects: the hub writes a project before
  it answers, and keeps no project tombstones, so a re-send could undo a delete.
  Refused (``ok=False``, e.g. an invalid id) or kept-what-it-had (``ok=True`` with
  ``detail="stale/duplicate"``): the record leaves the pending map too (re-sending
  it would only be refused again) and is judged against the hub's own copy, which
  the Watch delivers. A plain re-send of what the hub already holds is silent; an
  edit the hub did NOT keep — a newer version won, another bench's edit of the same
  version won, a peer deleted it, or a newer peer edit undid a delete — is said
  ONCE (a WARNING in the log and ``on_refused``) so it never vanishes silently.
  A record pushed only to re-sync the catalog (``publish(..., resync=True)``, the
  app's connect-time push) is a copy, not an edit: a newer hub version of it is
  ordinary news, not a lost edit, so only a same-version collision (proof that
  this copy never reached the hub) or an undone delete is said for it;
* a replay goes on past a record whose RPC fails (it stays pending for the next
  reconnect); a lost link (UNAVAILABLE/CANCELLED) ends the session at once;
* the Watch stream (snapshot, then live) hands each incoming record, converted,
  to a callback. The hub fans our own writes back to us; the local stores merge
  idempotently by version, so there is no echo loop;
* "connected" is announced only after the first answered RPC or watch message
  (a session that fails at once is never announced), and a watch that ends in an
  error ends the session with that error, so the disconnect is reported;
* a hub WITHOUT the channel (an older hub answers UNIMPLEMENTED, e.g. no Samples
  service) is said once — "this hub has no <kind> channel; upgrade the hub" — and
  the client then parks until stop instead of reconnecting every 2 s. The pending
  records are kept and replay once a newer hub is connected.

Role-independent and Qt-free; grpc.aio runs in the ReconnectingClient's worker
thread and the callbacks fire on that thread (the Qt glue re-posts them to the GUI
thread). The kind-specific classes (HubTagSync, HubProjectSync, HubSampleSync)
are thin subclasses that only supply the parameters.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, AsyncIterator, Callable

import grpc

from ..core.errors import report
from .session import ReconnectingClient

#: the hub's answer for a write it did not take because it holds the same or a
#: newer version (server/hub/service.py: PublishTag/PublishSample/PublishProject)
STALE = "stale/duplicate"

# Why an edit was not kept (the ``reason`` handed to ``on_refused``).
SUPERSEDED = "superseded"            # the hub holds a newer version
CONFLICT = "conflict"                # the hub holds ANOTHER edit of the same version
DELETED = "deleted"                  # the hub holds a newer tombstone
DELETE_UNDONE = "delete_undone"      # our tombstone lost to a newer live version
REFUSED = "refused"                  # ok=False (e.g. an invalid id)


def _code(exc: BaseException):
    """The gRPC status code of ``exc``, or None when it is not a gRPC error."""
    code = getattr(exc, "code", None)
    if not callable(code):
        return None
    try:
        return code()
    except TypeError:            # silent-ok: a code() that wants arguments is not gRPC's
        return None


def _unimplemented(exc: BaseException) -> bool:
    """Whether ``exc`` is a gRPC error saying the hub has no such RPC/service."""
    return _code(exc) == grpc.StatusCode.UNIMPLEMENTED


def _link_lost(exc: BaseException) -> bool:
    """Whether ``exc`` says the CHANNEL is gone (not this one record): every later
    RPC of the session would fail the same way."""
    return _code(exc) in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.CANCELLED)


class RecordSync(ReconnectingClient):
    """One record channel. Parameters:

    * ``stub_factory(channel)`` -> the service stub;
    * ``publish_rpc(stub, wire)`` / ``delete_rpc(stub, wire)`` -> awaitable Ack —
      the Publish and Delete calls for one wire record (``delete_rpc`` receives the
      tombstone and builds the Delete request from its id/version/origin_id);
    * ``watch_rpc(stub)`` -> an async iterator of WIRE RECORDS (the subclass
      unwraps the event message);
    * ``to_proto(local)`` / ``from_proto(wire)`` — the converters;
    * ``on_record(local)`` — an incoming record (or tombstone);
    * ``on_refused(key, message)`` — an edit of ours the hub did not keep, said once
      per record version: ``key`` is ``"<kind>:<id>:v<version>:<reason>"``,
      ``message`` the sentence for the user (also logged as a WARNING);
    * ``report_as`` — the noun failures are reported under (``"tag"`` →
      ``"tag publish"`` / ``"tag replay"`` through ``core.errors.report``), or
      None to leave them unreported (they are replayed on reconnect either way);
    * ``logger`` — where reports go.

    Subclasses may set ``_title_field`` (the wire field that names a record to the
    user), ``_volatile_fields`` (wire fields the hub or a re-read rewrites, left
    out when telling a re-send from another edit of the same version) and
    ``_reassert_taken`` (re-send what the hub took at the next session — only for a
    kind whose tombstones the hub keeps, so a re-send can never undo a delete).
    """

    _thread_name = "hub-records"
    _disconnect_label = "record sync"
    _title_field = "name"
    _volatile_fields: tuple = ()
    _reassert_taken = False

    def __init__(self, addr: str, *, agent_id: str = "ferrodac",
                 stub_factory: Callable[[Any], Any],
                 publish_rpc: Callable[[Any, Any], Any],
                 delete_rpc: Callable[[Any, Any], Any],
                 watch_rpc: Callable[[Any], AsyncIterator[Any]],
                 to_proto: Callable[[Any], Any],
                 from_proto: Callable[[Any], Any],
                 on_record: "Callable[[Any], None] | None" = None,
                 on_state=None, report_as: "str | None" = None,
                 logger: "logging.Logger | None" = None,
                 on_refused: "Callable[[str, str], None] | None" = None):
        super().__init__(addr, on_state)       # thread / loop / stop / reconnect FSM
        self._agent_id = agent_id
        self._stub_factory = stub_factory
        self._publish_rpc = publish_rpc
        self._delete_rpc = delete_rpc
        self._watch_rpc = watch_rpc
        self._to_proto = to_proto
        self._from_proto = from_proto
        self._on_record = on_record
        self._on_refused = on_refused
        self._report_as = report_as
        self._log = logger or logging.getLogger("hub.records")
        self._stub: Any = None                 # set on the loop thread when connected
        self._lock = threading.Lock()
        # id -> (wire, live): not yet answered by the hub (replayed on reconnect).
        # live = a local EDIT (not just the connect-time catalog re-sync).
        self._pending: dict = {}
        # id -> (wire, live): answered "stale/duplicate", waiting for the hub's own
        # copy to say whether anything was lost; replayed again on the next
        # session if that copy never came
        self._contested: dict = {}
        self._refused: dict = {}               # id -> (version, reason) already said
        # id -> wire the hub took, not yet seen held after a reconnect: re-sent
        # quietly at the next replay (_reassert_taken kinds only)
        self._taken: dict = {}
        self._took: dict = {}                  # id -> version the hub has last taken of ours
        self._hub_copy: dict = {}              # id -> wire: the hub's copy, from the
        #                                        watch (loop thread only; per session)
        self._kind = report_as or self._disconnect_label.replace(" sync", "")
        self._announced = False                # "connected" said for this session
        self._no_channel_noted = False         # "this hub has no … channel" said once

    # -- public API (any thread) --------------------------------------------
    def publish(self, record: Any, *, resync: bool = False) -> None:
        """Publish a local record (or, if it is deleted, its tombstone). Held for
        replay on reconnect until the hub answers; sent now if connected.
        ``resync=True`` marks a catalog re-push (a copy, not a fresh edit): a hub
        that holds a newer version of it is news, not a lost edit."""
        wire = self._to_proto(record)
        with self._lock:
            prev = self._pending.get(wire.id)
            live = (not resync) or (prev is not None and prev[1]
                                    and prev[0].version == wire.version)
            self._pending[wire.id] = (wire, live)
            old = self._contested.get(wire.id)
            if old is not None and wire.version > old[0].version:
                del self._contested[wire.id]   # a newer edit of ours replaces it
            self._taken.pop(wire.id, None)     # …and replaces what was taken before
            self._took.pop(wire.id, None)
        self._schedule(self._send_one(wire, live))

    def unanswered(self) -> bool:
        """Whether something published is still without the hub's answer."""
        with self._lock:
            return bool(self._pending)

    def took(self, record_id: str) -> int:
        """The version of our last publish of a record, if the hub has taken it; else 0."""
        with self._lock:
            return self._took.get(record_id, 0)

    def refused(self) -> dict:
        """``{id: (version, reason)}`` — the edits the hub did not keep (said)."""
        with self._lock:
            return dict(self._refused)

    # -- internals -----------------------------------------------------------
    def _schedule(self, coro) -> None:
        loop = self._loop
        if loop is not None:
            loop.call_soon_threadsafe(lambda: loop.create_task(coro))
        else:
            coro.close()                       # not running yet — replayed later

    def _failed(self, what: str, key: str) -> None:
        """Called inside an ``except`` block: report the failure (rate-limited,
        with the traceback) when this kind reports, else leave it to the replay."""
        if self._report_as is not None:
            report(self._log, f"{self._report_as} {what}", key=key)

    async def _send_one(self, wire: Any, live: bool = True) -> None:
        stub = self._stub
        if stub is None:
            return                             # offline — reconnect replays it
        try:
            if wire.deleted:
                ack = await self._delete_rpc(stub, wire)
            else:
                ack = await self._publish_rpc(stub, wire)
        except Exception as exc:               # noqa: BLE001 — replayed on reconnect
            if _unimplemented(exc):
                return                         # the session parks and says so once
            self._failed("publish", wire.id)
            return
        self._connected()
        self._answered(wire, live, ack)

    def _connected(self) -> None:
        """The first answered RPC or watch message of a session: say so once."""
        if not self._announced:
            self._announced = True
            self._notify(True, f"{self._disconnect_label} connected to {self._addr}")

    # -- the hub's answer ----------------------------------------------------
    def _answered(self, wire: Any, live: "bool | None", ack: Any) -> None:
        """Act on the Ack for ``wire``. Answered means out of the pending map (a
        newer local wire for the same id stays: it is answered on its own).
        ``live`` None = a quiet re-send of a record taken before (``_replay``)."""
        ok = True if ack is None else bool(getattr(ack, "ok", True))
        detail = "" if ack is None else str(getattr(ack, "detail", "") or "")
        taken = ok and detail != STALE
        with self._lock:
            cur = self._pending.get(wire.id)
            if cur is not None and cur[0] is wire:
                del self._pending[wire.id]
            elif cur is not None:
                return                         # superseded by our own newer publish
            if taken:
                self._took[wire.id] = int(wire.version)
            if self._reassert_taken:
                if taken:
                    self._taken[wire.id] = wire          # not on the hub's disk yet
                elif self._taken.get(wire.id) is wire:
                    del self._taken[wire.id]             # held there (or newer)
        if live is None:                       # a quiet re-send: nothing to judge
            if taken:
                self._log.info("%s %s v%d: the hub no longer had it; sent again",
                               self._kind, wire.id, int(wire.version))
            return
        if not ok:
            self._not_kept(wire, None, REFUSED, detail, live)
            return
        if detail != STALE:
            return                             # taken
        theirs = self._hub_copy.get(wire.id)
        if theirs is not None and theirs.version >= wire.version:
            self._judge(wire, live, theirs)    # the hub's copy is already known
        else:
            with self._lock:                   # …or still on its way: judge it then
                self._contested[wire.id] = (wire, live)

    def _judge(self, ours: Any, live: bool, theirs: Any) -> None:
        """``ours`` was refused; the hub holds ``theirs`` (version >= ours). Say
        what was lost, if anything."""
        reason = self._verdict(ours, live, theirs)
        if reason is not None:
            self._not_kept(ours, theirs, reason, "", live)

    def _verdict(self, ours: Any, live: bool, theirs: Any) -> "str | None":
        if theirs.deleted:
            if ours.deleted or not live:
                return None                    # deleted either way / a copy caught up
            return DELETED
        if ours.deleted:
            return DELETE_UNDONE               # the record is live again here too
        if theirs.version == ours.version:
            return None if self._same_content(ours, theirs) else CONFLICT
        return SUPERSEDED if live else None

    def _same_content(self, a: Any, b: Any) -> bool:
        """Whether two wire records of the same version are the same edit (a plain
        re-send), ignoring ``_volatile_fields``."""
        if not self._volatile_fields:
            return a == b
        a2, b2 = type(a)(), type(b)()
        a2.CopyFrom(a)
        b2.CopyFrom(b)
        for f in self._volatile_fields:
            a2.ClearField(f)
            b2.ClearField(f)
        return a2 == b2

    def _title(self, wire: Any) -> str:
        return str(getattr(wire, self._title_field, "") or "") or wire.id

    def _refusal_text(self, ours: Any, theirs: Any, reason: str, detail: str,
                      live: bool = True) -> str:
        what = f"the {self._kind} “{self._title(ours)}”"
        now = self._title(theirs) if theirs is not None else ""
        if now and now != self._title(ours):
            now = f" (now “{now}”)"
        else:
            now = ""
        if reason == SUPERSEDED:
            return (f"Your edit to {what} was superseded by a newer version from "
                    f"another bench{now}.")
        if reason == CONFLICT:
            return (f"Your edit to {what} collided with another bench's edit of the "
                    f"same version; the hub kept theirs{now}. Edit it again to "
                    f"share yours.")
        if reason == DELETED:
            return f"Your edit to {what} was not kept: another bench deleted it."
        if reason == DELETE_UNDONE:              # (a catalog copy's tombstone may
            here = " here" if live else ""      # have come from a peer)
            return (f"{what[0].upper()}{what[1:]} was deleted{here}, but another "
                    f"bench edited it afterwards, so it is back{now}.")
        return f"The hub refused {what}: {detail or 'no reason given'}."

    def _not_kept(self, ours: Any, theirs: Any, reason: str, detail: str,
                  live: bool = True) -> None:
        """Say ONCE per record version that the hub did not keep ``ours``."""
        mark = (int(ours.version), reason)
        with self._lock:
            if self._refused.get(ours.id) == mark:
                return
            self._refused[ours.id] = mark
        msg = self._refusal_text(ours, theirs, reason, detail, live)
        self._log.warning("%s [%s %s: this bench v%d%s]", msg, self._kind, ours.id,
                          int(ours.version),
                          f", hub v{int(theirs.version)}" if theirs is not None
                          else f", {detail or 'refused'}")
        if self._on_refused is not None:
            try:
                self._on_refused(f"{self._kind}:{ours.id}:v{int(ours.version)}:{reason}",
                                 msg)
            except Exception:                  # noqa: BLE001 — never break the loop
                report(self._log, f"{self._kind} refusal notice", key=ours.id)

    # -- the session -----------------------------------------------------------
    async def _run_session(self, channel) -> None:
        self._stub = self._stub_factory(channel)
        self._announced = False
        stop = self._stop
        try:
            await self._replay()               # re-assert local records on (re)connect
            if stop is None:                   # unreachable: the loop made it
                return
            watch = asyncio.create_task(self._watch())
            stopper = asyncio.create_task(stop.wait())
            await asyncio.wait({watch, stopper}, return_when=asyncio.FIRST_COMPLETED)
            for t in (watch, stopper):
                t.cancel()
            await asyncio.gather(watch, stopper, return_exceptions=True)
            if not stop.is_set():
                watch.result()                 # the watch's own end: its error (or
                #                                CancelledError) → the disconnect notice
        except Exception as exc:
            if not _unimplemented(exc):
                raise
            self._stub = None                  # live publishes stay pending
            await self._park_without_channel()
        finally:
            self._stub = None

    async def _park_without_channel(self) -> None:
        """The hub has no such channel (an older hub): say so once, then wait for
        stop — reconnecting every 2 s would only repeat the answer (and flood the
        status bar). Pending records are kept for a newer hub."""
        if not self._no_channel_noted:
            self._no_channel_noted = True
            self._log.warning("%s: the hub at %s has no %s channel (UNIMPLEMENTED); "
                              "%d record(s) kept until a newer hub is connected",
                              self._disconnect_label, self._addr, self._kind,
                              len(self._pending))
            self._notify(False, f"{self._disconnect_label}: this hub has no "
                                f"{self._kind} channel; upgrade the hub")
        stop = self._stop
        if stop is not None:
            await stop.wait()

    async def _replay(self) -> None:
        """A new session: forget the last session's view of the hub (its snapshot
        follows), put back what it never judged, and re-publish everything still
        unanswered — through Publish, tombstones too — then, quietly, what the hub
        took before (``_reassert_taken``: its flush may have lost it). A record
        whose RPC fails stays for the next reconnect and the replay goes on; a lost
        link ends the session (every later RPC would fail the same way)."""
        self._hub_copy = {}
        with self._lock:
            for rid, entry in self._contested.items():
                self._pending.setdefault(rid, entry)
            self._contested.clear()
            pending = list(self._pending.values())
            pending += [(w, None) for rid, w in self._taken.items()
                        if rid not in self._pending]
        stub = self._stub
        for wire, live in pending:             # uniform replay (tombstones too)
            try:
                ack = await self._publish_rpc(stub, wire)
            except Exception as exc:           # noqa: BLE001 — the next reconnect replays
                if _unimplemented(exc) or _link_lost(exc):
                    raise                      # no channel: park / no link: reconnect
                self._failed("replay", wire.id)
                continue
            self._connected()
            self._answered(wire, live, ack)

    async def _watch(self) -> None:
        async for wire in self._watch_rpc(self._stub):
            self._connected()
            self._hub_copy[wire.id] = wire
            with self._lock:
                entry = self._contested.get(wire.id)
                if entry is not None and wire.version >= entry[0].version:
                    del self._contested[wire.id]
                else:
                    entry = None
            if entry is not None:
                self._judge(entry[0], entry[1], wire)
            if self._on_record is not None:
                self._on_record(self._from_proto(wire))
