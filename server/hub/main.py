"""Hub entrypoint: an async gRPC server exposing Ingest + Viewer.

Milestone 1: insecure (plaintext h2c) on :50051, no auth, no storage. TLS lands
at the cluster ingress; the auth seam is already in the contract.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from typing import Any

import grpc
from ferrodac_contract.v1 import data_plane_pb2_grpc as rpc

from .core import HUB_VERSION, Hub
from .rollups import RollupScheduler
from .service import (
    BackupServicer,
    DocsServicer,
    IngestServicer,
    ProjectsServicer,
    SamplesServicer,
    StoreServicer,
    TagsServicer,
    VideoStoreServicer,
    ViewerServicer,
)

log = logging.getLogger("hub")
_rpc: Any = rpc                   # the generated module has no stubs


def _optional(flag: str) -> bool:
    """Is the escape hatch `flag` (HUB_STORE_OPTIONAL / HUB_VIDEO_OPTIONAL) set
    to 1?"""
    return os.environ.get(flag, "").strip() == "1"


def _open_store(store_dir):
    """The hub's durable Zarr store (same engine as the app). With store_dir unset
    it returns None: a live-only hub, whose Store reads answer empty and whose
    sync RPCs abort FAILED_PRECONDITION. A store_dir that is set but fails to open
    stops the hub (SystemExit) instead of silently running without its store,
    unless HUB_STORE_OPTIONAL=1, which logs the error and returns None."""
    if not store_dir:
        return None
    try:
        from ferrodac.store import ZarrStore
        return ZarrStore(store_dir)
    except Exception as exc:                          # noqa: BLE001
        log.error("hub store %s failed to open: %s", store_dir, exc)
        if _optional("HUB_STORE_OPTIONAL"):
            log.error("HUB_STORE_OPTIONAL=1: running live-only, sync refused")
            return None
        raise SystemExit(f"hub store {store_dir} failed to open: {exc} "
                         f"(set HUB_STORE_OPTIONAL=1 to run live-only)") from exc


def _video_dir():
    """Where the hub keeps synced ambient-video segments (§9.3 phase 3):
    HUB_VIDEO_DIR, else a `video/` sibling of the Zarr store (mirroring the app's
    <app_dir>/video next to store.zarr). None: no video store (see
    _open_video_store)."""
    v = os.environ.get("HUB_VIDEO_DIR")
    if v:
        return v
    store = os.environ.get("HUB_STORE_DIR")
    if store:
        return os.path.join(os.path.dirname(os.path.abspath(store.rstrip("/"))),
                            "video")
    return None


def _open_video_store(video_dir):
    """The hub's ambient-video segment store: sync target + backfill source. With
    video_dir unset it returns None: VideoStore reads answer empty and its sync
    RPCs abort FAILED_PRECONDITION. Opening creates the directory and checks it is
    writable (VideoStore itself touches no disk until the first segment), so a
    bad path stops the hub (SystemExit) unless HUB_VIDEO_OPTIONAL=1, which logs
    the error and returns None."""
    if not video_dir:
        return None
    try:
        from ferrodac.core.videostore import VideoStore
        os.makedirs(video_dir, exist_ok=True)
        if not os.access(video_dir, os.W_OK | os.X_OK):
            raise PermissionError(f"{video_dir} is not writable")
        return VideoStore(video_dir)
    except Exception as exc:                          # noqa: BLE001
        log.error("hub video store %s failed to open: %s", video_dir, exc)
        if _optional("HUB_VIDEO_OPTIONAL"):
            log.error("HUB_VIDEO_OPTIONAL=1: running without a video store, "
                      "video sync refused")
            return None
        raise SystemExit(f"hub video store {video_dir} failed to open: {exc} "
                         f"(set HUB_VIDEO_OPTIONAL=1 to run without it)") from exc


def build_server(hub: "Hub | None" = None, store=None, video_store=None
                 ) -> "tuple[grpc.aio.Server, Hub]":
    """Wire a gRPC server around a Hub (shared by main and the e2e test). `store`
    is the hub's durable ZarrStore (sync target + read tier); `video_store` is the
    ambient-video segment store (§9.3 phase 3 sync target + backfill); both may be
    None (reads then answer empty and that service's sync RPCs abort
    FAILED_PRECONDITION).

    With a store, ``hub.rollups`` is the RollupScheduler that finalizes synced
    epochs (None without one). It is built here but NOT started: serve() starts
    it, so a test drives ``hub.rollups.run_once()`` deterministically."""
    hub = hub or Hub()
    hub.rollups = RollupScheduler(store) if store is not None else None
    # Match the clients' lifted message cap (ferrodac.net.GRPC_CHANNEL_OPTIONS): the
    # default 4 MiB is too small for a backlogged store-sync chunk or a full-res
    # ReadRawTrace response. (Clients also split sync pushes to stay well under it.)
    max_bytes = 64 * 1024 * 1024
    server = grpc.aio.server(options=[
        ("grpc.max_send_message_length", max_bytes),
        ("grpc.max_receive_message_length", max_bytes),
        # Keepalive contract with the clients (ferrodac.net.GRPC_CHANNEL_OPTIONS):
        # clients ping every 30 s even without traffic — permit that (the HTTP/2
        # default of 5 min would GOAWAY them) — and ping back, so the hub notices
        # dead clients within ~70 s and retires their devices instead of holding
        # zombie sessions after a client host drops off the network.
        ("grpc.keepalive_permit_without_calls", 1),
        ("grpc.http2.min_ping_interval_without_data_ms", 20_000),
        ("grpc.keepalive_time_ms", 60_000),
        ("grpc.keepalive_timeout_ms", 10_000),
    ])
    rpc.add_IngestServicer_to_server(IngestServicer(hub), server)
    rpc.add_ViewerServicer_to_server(ViewerServicer(hub), server)
    rpc.add_TagsServicer_to_server(TagsServicer(hub), server)
    _rpc.add_SamplesServicer_to_server(SamplesServicer(hub), server)
    rpc.add_ProjectsServicer_to_server(ProjectsServicer(hub), server)
    rpc.add_DocsServicer_to_server(DocsServicer(hub), server)
    rpc.add_StoreServicer_to_server(StoreServicer(store, rollups=hub.rollups), server)
    rpc.add_VideoStoreServicer_to_server(VideoStoreServicer(video_store), server)
    rpc.add_BackupServicer_to_server(BackupServicer(hub), server)
    return server, hub


def _tags_path():
    """Where the hub persists tags (JSON). Beside the Zarr store by default."""
    p = os.environ.get("HUB_TAGS_PATH")
    if p:
        return p
    store_dir = os.environ.get("HUB_STORE_DIR")
    return os.path.join(os.path.dirname(store_dir.rstrip("/")), "tags.json") \
        if store_dir else None


def _samples_path():
    """Where the hub persists the sample catalog (JSON, DESIGN §18.2): HUB_SAMPLES_PATH,
    else samples.json beside the tags file."""
    p = os.environ.get("HUB_SAMPLES_PATH")
    if p:
        return p
    tags = _tags_path()
    return os.path.join(os.path.dirname(tags), "samples.json") if tags else None


def _projects_dir():
    """Where the hub stores project FOLDERS (mountable, same layout as local).
    Beside the Zarr store by default."""
    p = os.environ.get("HUB_PROJECTS_DIR")
    if p:
        return p
    store_dir = os.environ.get("HUB_STORE_DIR")
    return os.path.join(os.path.dirname(store_dir.rstrip("/")), "projects") \
        if store_dir else None


def _backup_dir():
    """Where the hub mirrors project folders for durable backup (DESIGN §20). A server
    path now (a mounted Nextcloud folder later). Off unless HUB_BACKUP_DIR is set."""
    return os.environ.get("HUB_BACKUP_DIR") or None


def _gitea():
    """Transparent dial (DESIGN §8.2): if a bundled Gitea is configured, the hub
    auto-provisions a repo per project. Off unless GITEA_URL + GITEA_TOKEN are set."""
    url = os.environ.get("GITEA_URL")
    token = os.environ.get("GITEA_TOKEN")
    if not url or not token:
        return None
    from .gitea import GiteaProvisioner
    g = GiteaProvisioner(url, token, org=os.environ.get("GITEA_ORG", "ferrodac"),
                         user=os.environ.get("GITEA_USER", "ferrodac"),
                         public_url=os.environ.get("GITEA_PUBLIC_URL"))
    log.info("transparent git: provisioning repos in Gitea at %s (org %s)", url, g.org)
    return g


async def _backup_loop(hub, interval: float = 30.0) -> None:
    """Periodically flush queued project backups (off the event loop — the mirror is
    blocking file I/O). Runs an initial pass immediately so a restart re-mirrors."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            await loop.run_in_executor(None, hub.flush_backups)
        except Exception as exc:                     # noqa: BLE001 — never kill the loop
            log.warning("backup flush failed: %s", exc)
        await asyncio.sleep(interval)


async def serve() -> None:
    hub = Hub(tags_path=_tags_path(), projects_dir=_projects_dir(), gitea=_gitea(),
              backup_dir=_backup_dir(), samples_path=_samples_path())
    server, _ = build_server(
        hub=hub, store=_open_store(os.environ.get("HUB_STORE_DIR")),
        video_store=_open_video_store(_video_dir()))
    addr = os.environ.get("HUB_GRPC_ADDR", "0.0.0.0:50051")
    server.add_insecure_port(addr)
    await server.start()
    log.info("ferroDAC hub %s listening on %s (gRPC, insecure)", HUB_VERSION, addr)
    if hub.rollups is not None:
        hub.rollups.start()                          # finalizes synced epochs
    backup_task = asyncio.create_task(_backup_loop(hub)) if _backup_dir() else None

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:        # e.g. Windows
            pass
    await stop.wait()
    log.info("shutting down…")
    if backup_task is not None:
        backup_task.cancel()
        hub.flush_backups()                          # final backup before we go
    await server.stop(grace=2.0)
    hub.flush_records()                              # a coalesced write still pending
    if hub.rollups is not None:
        hub.rollups.stop()                           # no pushes left to note


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(serve())


if __name__ == "__main__":
    main()
