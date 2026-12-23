# ferroDAC

*A local-first, plain-files lab data-acquisition, control & documentation platform.*

ferroDAC unifies live multi-instrument acquisition, a **universal routing
patch-bay** (any data source → any datatype-compatible display or control),
on-demand recording to portable open-format files, and lightweight
electronic-lab-notebook annotation — extensible to any instrument via a driver
library, local-first with a networked hub planned.

It grew out of two single-purpose tools — a Pfeiffer **TPG-256A** vacuum-gauge
monitor and a **Modbus RTU temperature** monitor — generalised into one platform.

## Status — 1.0 (in daily lab use)

Colleagues: start with [docs/QUICKSTART.md](docs/QUICKSTART.md) — it takes the
release zip from [GitHub Releases](https://github.com/TobiasHofmaenner/ferroDAC/releases)
to a first device, a first recording and a CSV export. The rest of this file is
for developers.

```bash
# one-time: install uv (https://docs.astral.sh/uv/) — curl -LsSf https://astral.sh/uv/install.sh | sh
uv sync                    # locked, reproducible env in .venv (installs Python too)
uv run python -m ferrodac
# (plain pip still works: `pip install .` — but uv.lock is what the lab actually tests)
```

What works today:

- **Universal patch-bay.** Every data endpoint is a port. Any **Source** routes
  to any datatype-compatible **Sink** (float / bool / image / string) — including
  a device source straight into another device's control input (closed loop).
  Virtual sources (slider / button / toggle) and virtual sinks (chart / 7-seg /
  camera view) sit on the same graph as device ports.
- **Devices.** Hardware-free **simulated** gauge / thermometer / bench power
  supply; a host **camera** (Qt Multimedia, with format/resolution selection);
  the **Pfeiffer TPG-256A** vacuum gauge controller over serial
  (auto-discovery, per-gauge pressures, gauge on/off, hardened framing); and the
  **Edwards nEXT** turbo pump over its micro-USB port (read-only: speed, power,
  temperatures, status, faults as timeline tags; see
  [docs/edwards-next-driver.md](docs/edwards-next-driver.md)); the **INFICON
  BPG400** Bayard-Alpert/Pirani gauge over RS232C (pressure, emission and degas state,
  sensor errors as tags; degas and display-unit controls; see
  [docs/inficon-bpg400-driver.md](docs/inficon-bpg400-driver.md)); and the **Extech
  SDL200** four-channel thermometer over its RS232/USB cable (T1–T4 in °C; see
  [docs/extech-sdl200-driver.md](docs/extech-sdl200-driver.md)).
- **Computer-vision sources.** Point a camera at a gauge or LCD, draw a box over
  the value, and OCR (Tesseract) turns it into a routable number — a *soft
  sensor* for instruments with no digital output.
- **Stable identity & resilience.** Each device gets a **UUID** (registry +
  fingerprint resolver), so layouts are portable. A device that disappears keeps
  its routes as offline placeholders and **auto-rebinds** when it returns.
- **Record & timeline.** Crash-safe **append-only** capture; each recording is a
  **region** you can zoom to / export to CSV / export plots from. Event **tags**
  (timestamp + note) render **synced across every chart** on a shared clock;
  tags and recordings are locked in place and can be dragged to a new time once
  you unlock them (*Lock tags*). Full-session **save / restore**
  (portable JSON) + autosave.
- **Dockable IDE shell.** Add and tile panels; an *Edit layout* toggle locks them
  for clean interaction.

### Building a Windows executable

CI builds one-file binaries — a Windows `.exe` and a Linux x86-64 binary —
on every tag push (`v*`) via [GitHub Actions](.github/workflows/build.yml) and
attaches both to the GitHub Release (a `-rc` tag marks it as a prerelease). To build locally **on Windows** (PyInstaller can't
cross-compile):

```bat
uv sync --group package
uv run pyinstaller packaging/ferrodac.spec      :: -> dist\ferroDAC.exe
```

The release bundles git (the official MinGit, pinned in the workflow) for project
history and the hub file sync; for a local build, set `FERRODAC_MINGIT` to an
unpacked `MinGit-<version>-64-bit.zip` first (without it the build ships no git and
its `--self-check` fails the `git` check).

The camera-OCR feature additionally needs [Tesseract](https://github.com/tesseract-ocr/tesseract)
installed and on `PATH`; it degrades gracefully without it.

## Concepts

- **Device / Source / Sink.** A **Device** is an instrument (a driver instance);
  it exposes **Sources** (data outputs) and **Sinks** (control inputs). Endpoints
  are addressed by `(device-uuid, id)`, so routes and saved layouts survive
  renames, re-plugs and moving between machines.
- **Two planes.** An always-on **live** plane (sources push `Reading`s into an
  `Engine` that fans them out to sinks) and an on-demand **Record** plane that
  materialises a slice to open files. Lock-in is forbidden only in the second.
- **Local-first.** Everything works at the bench with no server; the networked
  hub is additive (the data plane and identity already address devices the way
  the hub will).

## Layout

```
ferrodac/
  core/
    device.py     the Device contract (Device/Source/Sink descriptors + ABC)
    base.py       BaseDevice convenience base (status machine + poll loop)
    reading.py    Reading — the unit of the push stream
    engine.py     data-plane hub: fan-out to sinks, latest cache, drain timer
    manager.py    background discovery + available/active + UUID onboarding
    registry.py   loads device modules, collects Device subclasses
    identity.py   UUID registry + fingerprint resolution
    markers.py    shared session clock + tag / recording markers
    history.py    bounded in-memory hot buffer (live display + RAM read tier)
  store/          durable data plane (DESIGN §7.4); Qt-free:
    zarrstore.py  Zarr store — group/source, sub-array/config-epoch, rollup pyramid
    resolver.py   tiered read: RAM ring -> local store -> hub, nearest-wins + stitch
    writer.py     always-on durable writer (the crash-safe write path)
    replay.py     TimeContext + PlaybackSource + ReplayController (head-driven)
    export.py     read-time CSV bundle export of any window (via the resolver)
    sync.py       store-and-forward sync to the hub (DESIGN §12.1)
  net/            hub client, Qt-free: agent (publish) + viewer + read tier + sync
  devices/
    fake.py       hardware-free simulated instruments
    camera.py     host webcam via Qt Multimedia (image source)
    tpg256a.py    Pfeiffer TPG-256A vacuum gauge controller (serial)
    edwards_next.py  Edwards nEXT turbo pump (USB Modbus RTU, read-only)
    inficon_bpg400.py  INFICON BPG400 BA/Pirani gauge (RS232C frame stream)
    extech_sdl200.py  Extech SDL200 four-channel thermometer (listens only)
  vision/
    detector.py   OCR text-detection source (ROI -> parsed value)
    ocr.py        Tesseract backend + OpenCV preprocessing
    runner.py     worker thread driving detectors off the GUI
  ui/
    app.py        the shell: Devices/Sources/Sinks/Events docks, menus, Record
    workspace.py  the dashboard router (patch-bay) + dockable panel area
    panels.py     chart / 7-seg / camera-view / slider / button / toggle
```

## Guiding principles (short version)

1. **The folder is the system of record.** Captured data lives in a portable,
   human-readable / open-format project folder (Nextcloud-friendly) still usable
   in 10 years with no tool.
2. **Two planes.** An always-on *live* plane (performant, replaceable, any tech)
   and an on-demand *Record* plane (durable, open files). Lock-in is forbidden
   only in the second.
3. **Local-first.** Everything works at the bench with no server; remote is
   additive, never required.
4. **Self-describing, extensible drivers.** Add an instrument by dropping a
   driver into the library; the UI, routing and config are generated from its
   descriptor.
5. **Meet physicists where they are.** Analysis is Python-native: the folder + a
   client SDK + a scaffolded notebook per run.
6. **Design the whole; build incrementally.** Every slot for the full vision
   (the networked hub, a historic-replay timeline, waveforms, video) is designed
   now and implemented in phases.

## Testing

`pytest` runs the whole suite (also gated in CI on every push — see
`.github/workflows/tests.yml`):

```bash
uv sync --group dev           # the same locked env CI uses
make test                     # everything (offscreen Qt), in parallel
make test-core                # fast gate: Qt-free data plane + in-process gRPC e2e
make test-ui                  # PySide6 smoke tests only
make test PAR=                # the same, serially (one process)
make test-fleet               # opt-in: mixed fleet + arrangement fidelity (minutes)
```

The suite runs in parallel with pytest-xdist (`pytest -n auto`: one worker
process per physical core; CI uses `-n logical`). Each worker has its own
QApplication, settings file and HOME, and conftest.py schedules a `-n` run with
`worksteal`, so an idle worker takes over queued tests from a busy one. On a
14-core dev box the whole suite takes about 70 s instead of 9-12 min. A test may
not leave process-wide state changed for the tests after it on the same worker:
switching garbage collection on or off fails at its own teardown. Coverage of a
parallel run comes from pytest-cov: `pytest -n auto --cov`.

Each worker needs about 0.5 GiB of RAM for the full suite (its own QApplication
and QtWebEngine helper processes). When several suites run on one machine at the
same time, give each fewer workers (`make test PAR="-n 8"`); an oversubscribed
box also turns the tests' timing budgets into failures. `@pytest.mark.xdist_group`
has no effect under the worksteal scheduling: a test that must not run beside
others needs its own marker and a second, serial pass.

- **data plane** (`tests/test_dataplane.py`) — the Qt-free store / resolver /
  replay / sync / dataflow-graph self-tests, wrapped as real pass/fail.
- **export** (`tests/test_export.py`) — the read-time CSV bundle: absolute time,
  honest sparse-vs-forward-fill, trace matrices, self-describing manifest.
- **gRPC e2e** (`tests/test_grpc_e2e.py`, marker `integration`) — real grpc.aio,
  in-process hub: store-and-forward sync + the hub-as-resolver-tier read path.
- **UI smoke** (`tests/test_ui_smoke.py`, marker `ui`) — offscreen widget build
  + the paths that have actually regressed (replay, time-axis waterfall, labels).
- **mixed fleet** (`tests/test_mixed_fleet.py`, marker `fleet`, opt-in) — benches
  of the released 1.4.0, 1.4.1 and 1.4.2 (extracted from git by pinned commit,
  `tests/harness/fleet.py`) and of this checkout, each in a process of its own, take
  turns on one hub project and its git repository; nothing they share may be lost.
  Needs the release tags (`git fetch --depth=1 origin tag v1.4.2` in a shallow clone).
- **arrangement fidelity** (`tests/test_arrangement_fidelity.py`, marker `fidelity`,
  opt-in) — an arrangement captured at one window size and applied at six others on
  a 3840x2160 virtual screen (also at 125 %), reported per split in points
  (`tests/harness/arrangement_fidelity.py`).

The opt-in markers run only when named (`-m fleet`, `-m fidelity`) or with
`FERRODAC_FLEET=1` / `FERRODAC_FIDELITY=1`; CI runs both in their own job, on Linux.
They are made for Linux and are skipped on Windows (`tests/harness/optin.py` says
why).

## Design docs

- [docs/DESIGN.md](docs/DESIGN.md) — the full architecture (the ideal we aim at).
- [docs/ROADMAP.md](docs/ROADMAP.md) — phasing, MVP scope, and open decisions.
- [docs/writing-a-driver.md](docs/writing-a-driver.md) — the device-driver contract (hooks, `_read`, dtypes, `emit_tag`, serial).
- [docs/procedures.md](docs/procedures.md) — procedures: trigger-based analysis scripts that write their result into the project report.
- [docs/interaction-channel.md](docs/interaction-channel.md) — the device→app→device request/response primitive (`ask`) and the Requests inbox.

## License

GPL-2.0-only — see [LICENSE](LICENSE).
