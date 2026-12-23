"""Real-gRPC end-to-end against an in-process hub.

Wraps the server's e2e scripts (each `async def main() -> int`). They stand up a
real grpc.aio server in-process — no Docker — covering the contract both ways:
store-and-forward sync + the hub-as-resolver-tier read path (scalars + traces).

The Qt-wired scripts (QT_E2E, a sync `main() -> int` that builds its own
QApplication) run in a fresh interpreter each and are ui-marked.
"""

import asyncio
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

grpc = pytest.importorskip("grpc")

# server/tests scripts on the path (see conftest); each has async def main()→int.
E2E = [
    "control_e2e",  # §5.3 control plane: viewer→hub→agent Command/Ack + readback + clamp
    "configure_e2e",  # §5.3 configure: viewer→hub→agent SetConfig (option/rename) + readback
    "remote_add_e2e",  # advertise available devices + AddRemoteDevice (agent-id routing)
    "remote_remove_e2e",  # RemoveRemoteDevice: retire an active remote device (uuid routing)
    "sync_e2e",     # sync mirror + live tail + read tier (ListSources/Coverage/Query/ReadRaw/Trace)
    "video_sync_e2e",  # §9.3 ph3: segment sync mirror + live tail + on-demand backfill (byte-exact)
    "e2e",          # agent → hub → viewer: transparent remote device, subscribe, retire
    "prompts_e2e",  # §7.3 interaction prompt relay: publish → WatchPrompts → RespondPrompt routing
    "net_e2e",      # app net layer round-trip (convert + agent/viewer), incl. Trace
    "frames_e2e",   # §9 live video: demand-driven WatchFrames, raw bit-exact round-trip
    "docs_collab_e2e",  # live collab rooms: seed/fan-out/compaction/snapshot/persist
    "docs_net_e2e",     # app collab relay (HubDocSync) round-trip, base64 at the seam
    "tags_e2e",     # §7.3 tag channel: publish/edit/delete fan-out, LWW, late-watcher snapshot
    "net_tags_e2e",  # app tag-sync client (HubTagSync) round-trip + convert, Qt-free
]

# Qt-wired scripts: each builds its own QApplication (one per process), so each runs
# as a subprocess, offscreen, with the repo root + hub + stubs on PYTHONPATH.
QT_E2E = [
    "hub_agent_e2e",   # Engine readings → HubController(agent) → hub → viewer
    "hub_viewer_e2e",  # hub + agent → HubController(viewer) → remote device on a Dashboard
]


@pytest.mark.integration
@pytest.mark.parametrize("module", E2E)
def test_grpc_e2e(module):
    if sys.platform == "win32" and module.startswith("docs_"):
        pytest.skip("the collab relay e2e leaks non-daemon asyncio executor threads "
                    "that hang process exit on the Windows runner; covered on Linux")
    pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
    mod = importlib.import_module(module)
    assert asyncio.run(mod.main()) == 0, f"{module}.main() reported failure"


@pytest.mark.ui
@pytest.mark.integration
@pytest.mark.parametrize("module", QT_E2E)
def test_qt_e2e_script(module):
    pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
               PYTHONPATH=os.pathsep.join(
                   [str(root), str(root / "server"), str(root / "server" / "gen"),
                    os.environ.get("PYTHONPATH", "")]))   # keeps tests/portguard
    proc = subprocess.run(
        [sys.executable, str(root / "server" / "tests" / f"{module}.py")],
        cwd=root, env=env, capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, (
        f"{module} exited {proc.returncode}\n{proc.stdout}\n{proc.stderr}")
