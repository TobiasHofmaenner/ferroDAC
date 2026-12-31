# ferroDAC — Roadmap & open decisions

[DESIGN.md](DESIGN.md) is the **north star** (the full ideal). This document is
the **scale-back**: the order we'd actually build it (smallest-useful-first), and
the decisions still open. This file is expected to churn; DESIGN.md is stable.

---

## The v1.0 milestone (defined 2026-07-09)

> **Status 2026-11-30** (after the code-only audit landed as v1.0.0-rc5 and the
> Modbus RTU temperature driver as v1.0.0-rc6): items 1, 3 and 4 below are done
> (3: the backup mirrors doc edits since PR #29); item 5 is `docs/QUICKSTART.md`;
> item 2 (retention) landed in PR #31 and item 6 (discovery latency on Windows) in
> PR #30, the M7 cheap levers in PR #32. **v1.0.0 was tagged on 2026-12-01** from that
> state (decided: tag first, verify on the release); the lab verification listed in
> PRs #22, #28, #30 and #31 runs on v1.0.0 and feeds 1.0.x. The decisions taken on
> 2026-11-30 are listed under "v1 decisions" after the list.

**v1 = the complete, trustworthy single-station instrument.** Everything a bench
user needs to acquire, see, record, replay, annotate, and export — with data they
can defend in a thesis. Multi-user platform concerns (auth, web viewer, sample
tracking, the UI rework) are **v2 by decision** — the hub stays what it is today:
a trusted-network sync/viewer convenience.

Already true (verified, not aspirational):
- Data plane: always-on durable store (schema-versioned), tiered resolver, pull
  display (§22 complete + transition-matrix harness), replay, sample-exact CSV
  export round-trip (incl. GUM σ columns), gap/coverage algebra selftests.
- Recording/markers/tags (hub-synced), projects, docs/ELN, session save/restore,
  device identity + auto-rebind, extensions SDK (§21.4), locked env (uv) with
  reproducible multi-platform release binaries, GPL-2.0-only.

Remaining for v1 (in suggested order):
1. **Media plane, staged per §9** — DONE (the log.md reference became a media tag): (a) camera **snapshots** into the project's
   `media/` on the run clock — manual button, optional on-Record capture, and a
   timestamped reference into `log.md`; (b) **image tile panel** + photos as
   timeline markers (scrub surfaces time-correlated shots); (c) **recorded
   clips** per Record span (QMediaRecorder → `media/*.mp4`, timestamped).
   Live WebRTC / phone upload need the web client → v2.
2. **Retention & disk honesty** — DONE (PR #31, 2026-11-30: free-space floor that
   pauses the writer with a red status label, `File → Manage data storage…` with
   per-source usage and a manual prune that never touches a recorded span). Was: the
   store grows forever ("for now" — §7.4). v1 needs at least a disk-space guard + visible usage + a prune
   tool honoring pinned (recorded) spans; full time/size rollover policy may
   follow. Decided 2026-11-30: a free-space floor that pauses the writer with a
   visible red status, a usage view per source, and a MANUAL prune-older-than
   tool that skips recorded spans (like the video cleanup dialog); automatic
   rollover is v1.1.
3. **Trust/safety flags from the 2026-07 audit** — DONE (small, real): Gitea admin
   token out of clone URLs/backups; doc-room compaction actually invoked;
   backup dirty-tracking sees doc edits; QMS filament-off shows PENDING while
   queued behind a sweep (safety-relevant control must not look done).
4. **Driver velocity kit** — DONE (`docs/writing-a-driver.md`, `examples/ferrodac-ext-example`; the Modbus driver took a day) (the reason this tool exists — request #4 must be
   cheap): a documented driver template + "driver in a day" guide against the
   published SDK, with the sim drivers as reference implementations.
5. **User quickstart** for colleagues (install → first device → first record →
   export), separate from the dev docs. → `docs/QUICKSTART.md`.
6. **Discovery latency on Windows** — code DONE (PR #30), the Windows timing lines
   still to be collected (added 2026-11-30, user report: "super slow").
   The discovery worker runs every driver in sequence and publishes only after the
   whole pass; six serial drivers each enumerate the COM ports every 2 s pass; on
   the first pass every port that is not a given driver's instrument costs that
   driver its full probe (two baud rates × retries × a 0.6–1.5 s timeout, 30 s per
   unknown port over the nine drivers there are by now, measured on a simulated bench
   2026-12-24), and Windows' Bluetooth COM ports never answer
   and can block for seconds on open. Plan: publish the cumulative list after each
   driver; one port enumeration per pass shared through the serial arbiter; skip
   Bluetooth ports; a timing line per driver per pass; then, if still slow,
   probe ports in parallel.

**v1 decisions (2026-11-30):** retention = manual prune + floor (above); the store
write-amplification work (M7: 418× at 10 Hz) takes only the cheap levers now
(cache the source group, grow arrays per chunk), the tail-log redesign is NOT v1;
the PySide6 pin bump (needs `tools/qt_paint_bench.py` on both lab boxes) is moved
to later; security/auth stays v2; legacy epochs holding NaN values or backward
timestamps stay local-only with a sync warning, no repair tool; Modbus discovery
stays slave 1 only; a parked timeline starving the cameras (one NaN gap per
detector after 2 s) is accepted as designed, noted for later.

Explicitly **v2**: auth/roles, web components (viewer, phone capture), sample
tracking, UI rework, live video (WebRTC), waveform/block plane, multi-station
aggregation, community driver library.

**v2 ordering (stated 2026-07-13, while v1 testing runs):**
1. **Auth + webserver** — the token seam in every RPC is the auth anchor;
   web scope to be pinned (read-only viewer vs phone-capture-first).
2. **Command channel** — the reserved path end to end (driver commands →
   hub → authz → remote UI controls); deliberately AFTER auth because
   remote actuation needs the `command` permission (DESIGN §13/Phase 5).
3. **Server-managed backup** — the hub materializes read-only project
   repos on its own storage (scope confirmed below), replacing
   client-driven backup zips as the durability story.

Note: remote live camera viewing (originally staged with the web work)
landed EARLY in v0.60.0 via the native path (WatchFrames, demand-driven).

> Method (agreed): *design the best version, then scale back to a manageable
> scope.* So every phase below only **implements** a slice — the **slots** for
> the rest already exist in the design.

---

## Phasing (smallest-useful-first)

### Phase 0 — Unified local core (MVP)

The goal: replace **both** existing tools with one extensible app, at the bench,
no server, no auth, no remote.

- Core model: `Channel`, `Reading` (scalar only), catalog, the **ingest
  contract** (running against a local embedded hub).
- **Orchestrator** (basic spawn + supervise) + **driver SDK**.
- Two first drivers proving both tiers:
  - **Modbus temp** → pure **YAML** driver.
  - **TPG-256A** → **code** driver (and a stress-test of the YAML schema).
- **Qt app**: Explore + a single chart Workspace, reusing the TPG-256A ChartPanel
  (sci axis, secondary axis, notes, title, dark theme).
- **Record → folder**: one aggregated telemetry CSV + `meta.yaml`
  (auto-provenance) + `log.md` with annotations→notes. Append-only.
- Local-only (embedded hub); no waveform, video, auth, or remote.

*Exit criterion:* a bench user runs both instruments, builds a chart, hits
Record, and gets a portable project folder — using one app.

### Phase 1 — Persistence & docs polish

- Bounded-retention **live store**; **pre-roll** Record.
- **Workspace** save/load + file share; viewer-neutral JSON.
- Markdown docs + templates + passive **nudges**.
- **Python SDK** (`load_run`, `subscribe`) + **scaffolded notebook** per run.

### Phase 2 — Remote (read-mostly)

- Networked hub; subscribe over the network; **Qt remote mode** (a
  `RemoteSubscription` feed).
- **AuthN/AuthZ** v1: 3 roles + per-workspace sharing (Keycloak + OpenFGA/Keto).
- **Grafana** on the telemetry TSDB for zero-build read-only glances.
- Custom-source path documented (third parties implement the ingest contract).

### Phase 3 — Media

- Snapshots + recorded clips into `media/`; phone capture via web upload.
- Then **live video** (WebRTC via MediaMTX/LiveKit) as a video panel.

### Phase 4 — Waveform plane (only if the requirement is real)

- Block transport on the contract; **HDF5** records; **scope** renderer
  (decimated live). Triggered capture + pre-trigger.

### Phase 5 — Control

- Implement the reserved command path end-to-end: driver `commands()` →
  command bus → authz (`command` action / Operator role) → UI controls.
- Declarative **command grammar** for YAML drivers.

### Phase 6 — Scale & hardening

- Multi-station aggregation; deeper Nextcloud (WebDAV, sharing/versioning);
  packaging/installers; community driver library.

---

## Open decisions (with current leaning)

| # | Decision | Leaning | Notes |
|---|---|---|---|
| 1 | **Remote viewer tech** (Qt-primary vs web vs both) | Qt-primary + Grafana for read-only glances | Hard-tilts to Qt if the waveform plane is in scope. Deferrable — most swappable layer. |
| 2 | **Fast/waveform plane in scope?** | TBD — *needs the requirement* | How many fast channels, what rate, continuous-display vs triggered-capture, and which digitizer/SDK? Decides Phase 4's size (or removal). |
| 3 | **Multi-rate → one CSV aggregation rule** | forward-fill at a configurable record cadence | vs interpolate vs row-per-sample-with-blanks. |
| 4 | **What one Record captures** | the active dashboard's channels (with explicit add/remove) | one synchronized file per run. |
| 5 | **Live-store tech** | VictoriaMetrics or TimescaleDB (telemetry); HDF5 (waveform) | Swappable by definition (not the record). |
| 6 | **Identity provider** | Keycloak/OIDC, with local-accounts fallback | Doesn't block Phase 0–1. |
| 7 | **Nextcloud access** | folder-first (desktop sync) now; WebDAV later | WebDAV unlocks headless agents + sharing. |
| 8 | **YAML command grammar timing** | telemetry-only YAML now; add command grammar in Phase 5 | Code drivers can do commands earlier. |
| 9 | **Pre-roll default** | configurable per project; small fixed default (e.g. 60 s) | Determines hot-history retention. |
| 10 | **Repo / GitHub** | local for now (`/home/kali/ferroDAC`) | Offer: push as a private repo (as with the other two projects). |
| 11 | **License** | TBD | Business decision (Ferrovac). |
| 12 | **Name** | `ferroDAC` (working) | "Data Acquisition & Control". |

---

## Feature: embedded Python console / scripting (added 2026-06-12)

An in-app Python console + script editor where **every object has a generated
handle** (from its descriptor), so users can read data, set values, and inject
**middleware** into the live pipeline — analysis, data conditioning, or
closed-loop control (e.g. read a gauge, set a PSU) — in plain Python.

This is the **Explore/SDK surface made live**: the same facade should work in-app
(against the running engine) and standalone (against a recorded folder/stream).

How it maps onto the architecture (mostly falls out of existing pieces):
- **Handles** are generated from `SourceDescriptor.channels` / `.controls` /
  config — same self-describing mechanism as the config UI.
- **Setters** (`psu.voltage = 5`) route through `manager.invoke(...)` — already
  built.
- **Middleware** = user-registered **sinks** (read/condition) and **virtual
  sources** (emit derived signals) on the data plane; **closed-loop** = a sink
  that calls `invoke`.

Implications / constraints:
- **The data plane must expose a general `subscribe(sink)` + uniform emit path**
  (not a chart-only consumer) so scripts hook the same door. *(Honoured in the
  Phase-0 data-plane build.)*
- **Thread-safety:** user callbacks are delivered on the engine's drain thread,
  never the acquisition thread.
- **Security:** arbitrary Python = RCE. Local scripting is fine (it's the user's
  machine, like Jupyter); **remote** scripting must be gated by a `script` /
  `configure` permission and is off by default. Closed-loop actuation needs the
  `command` permission.
- **Persistence:** middleware scripts can later be saved with the project /
  workspace so they re-run.

Lands after the data plane + a viewer exist (roughly Phase 1–2), but the data
plane is being shaped now so it slots straight in.

## Decided: Device identity & resolution (2026-06-12)

Settled ahead of **workspace save/restore** (Phase 1), because the layout format
must address devices in a way that survives moving to another machine/user.

- **UUID per device, minted at onboarding**, persisted in a **registry**
  (`uuid ↔ fingerprint{driver, hardware_id}`) — local `registry.json` now, the
  **hub** later. `instance_id` = physical address; **UUID = data-plane identity**
  (Readings, routes, layouts key on it). See [DESIGN.md §6.1](DESIGN.md).
- **Resolver**: `UUID → local | remote(Phase 2) | unresolved`, reconciled on
  every discovery/hub event. The server is *only the second branch* — adding it
  never changes the layout format.
- **Disappearing devices**: desired routing (persisted) is decoupled from binding
  status (live). Absent device → greyed placeholder + NaN gaps, **never** dropped
  routes; **auto-rebinds** on return; manual re-bind available. Same mechanism
  for local-absent / remote-absent / unplugged-mid-session, and it makes
  save/restore and shared dashboards one code path.
- **Build order**: (1) registry + resolver (local branch) + resilient routes;
  (2) full-session save/restore to viewer-neutral JSON (+ Qt dock blob); (3) the
  remote branch in Phase 2.

## Idea: Hub device registry → asset & provenance DB (noted 2026-06-16)

Extends the identity registry above. Today each box mints a device UUID at
onboarding and stores `uuid ↔ fingerprint{driver, hardware_id}` locally; that
registry was always meant to graduate to the hub. Two moves on top:

- **Hardware-anchored identity.** Where a device exposes a stable hardware id
  (serial / EEPROM), the hub resolves `hardware_id → canonical uuid`, so the
  *same physical unit keeps the same uuid across every box* — killing the "same
  device, different uuid per machine" awkwardness when you move it. Devices with
  no readable hardware id fall back to today's app-minted uuid (the fingerprint
  is just weaker — the model already assumes graceful degradation).
  `DeviceDescriptor.hardware_id` is already on the wire; this makes the **hub the
  resolution authority**, not each box.
- **Asset / provenance metadata per device record.** The hub record gains
  human-curated fields: purchase date, calibration history (last + due), owner /
  location, notes, and **attached documents (cal-cert PDFs)**. Attachments are
  blobs → they ride on the deferred media/blob plane (§9).

**Payoff:** auto-generate a **lab-report header** — which instrument was used,
its serial, and its calibration provenance — straight from the run manifest +
the hub device record. Provenance for free, and a nudge toward "is this device's
cal still in date?" warnings (a natural tag emitter, ties to §7.3 Phase 6).

Open hooks for when we build it: the device-record schema (the report join key);
who may edit asset metadata (ties to the deferred auth seam); hardware-id
extraction is **per-driver and opt-in** (not all expose one).

## Decided: Record mechanics + markers/tags (2026-06-15)

MVP client features that double as on-ramps to the server data plane. See
[DESIGN.md §7.1](DESIGN.md).

- **Shared session time base** across panels (one clock) — unblocks tags,
  record markers, and the future replay timeline. Charts key x on a shared
  origin so vertical lines align across graphs.
- **One MarkerModel** holds event **tags** (timestamp + comment) and record
  **start/stop** — the same draggable vertical-marker primitive; every chart
  renders them (pyqtgraph `InfiniteLine`), **synced across all graphs**.
- **Record** = append-only raw capture (crash-safe, long format) + markers as a
  selection window; the wide `data.csv` is materialised at Stop (pre-roll
  backfill from a bounded always-on history buffer). Crash → recover the
  unfinalised capture on relaunch. Records all currently-routed sources.
- **On-ramp**: the history buffer is the data plane's hot tier; the raw capture
  is the precursor to the always-on persistence sink; markers become timeline
  cursors/jump-points. Tags → `log.md` annotations (§10).
- **Build order**: (1) shared clock + MarkerModel + synced chart tags + Events
  dock; (2) history buffer + Recorder + Record/Stop UI + recovery.

## Next: RGA / mass-spectrum modality — Pfeiffer Prisma QMS 200 (researched 2026-06-15)

The first **array-valued** source: a quadrupole RGA produces a *mass spectrum*
(intensity vs m/z), realising the waveform/spectrum modality of DESIGN §9/§11.

**Hardware**: Pfeiffer **Prisma QMS 200** (QMG electronics; `SQA` reports type 4),
RS-232-C (300…19200 baud, 8N1; LAN optional). *Not* the newer PrismaPlus QMG 220
(Ethernet/OPC).

**Protocol = the same ACK/ENQ framing as the TPG-256A** (Pfeiffer doc
BG 805 204 BE): `"MNEMONIC[,param]\r"` → `<ACK 0x06>` → `<ENQ 0x05>` → `"data\r\n"`.
First `CMO ,1` for ASCII/computer control. Our hardened TPG `_Link` (lstrip + retry)
transfers directly; factor a shared `_pfeiffer` link. Command set (clean-room from
the protocol; reference only: GPL CINF/PyExpLabSys `pfeiffer_qmg420/422.py`):
- identify/state: `SQA`, `CMO`, `ESQ` (16-bit), `ERR`/`EWN`
- filament/emission: `FIE ,1/0`, `EMI ,<cur>`; detector: `SEM`, `SHV`, `SDT`, `DTY`
- scan: `MMO ,0`, `MFM`=first mass, `MWI`=width, `MSD`=speed(s/amu), `MST`=steps/amu,
  `MRE`=resolution, range `AMO`/`ARA`/`ARL`, start `CRU ,2`
- read: poll `MBH` (field[3]=samples ready), read each point `MDB` → intensity array
- single-mass trend: `MMO ,3`, `MFM ,<mass>` → `MDB`

**Phased build:**
- **A — spectrum datatype + display (hardware-free).** `spectrum` dtype + a
  `Spectrum(mass, intensity)` Reading value; a `SpectrumPanel` (intensity vs m/z,
  log-y); a **simulated RGA** (Gaussian peaks at common masses) to prove the
  modality + routing without hardware.
- **B — QMS 200 driver (read).** Shared Pfeiffer ACK/ENQ link; cached serial
  discovery (identify via `SQA`); scan config as device **Options**; emit a
  Spectrum per scan. Validate on the real unit. Read-only first.
- **C — control sinks.** Filament on/off, emission current, SEM on/off, detector
  type. (Hardware action — never auto-actuated; user enables.)
- **D — trend channels + recording.** Selected-mass partial-pressure *scalar*
  sources (route to charts/record); spectrum recording to the folder (HDF5/block
  store per §11 — the waveform record plane).

## Built: Tags as a first-class datatype + cross-instance sync (§7.3, 2026-06-16)

Tags graduated from local chart markers to **events**: reliable, editable,
durable, and **synced across instances** through the hub (LWW by id+version,
tombstones). Built and **live-validated cross-machine** (create/edit/delete over
a real hub). Phases 1–5 of 6 done — see [DESIGN.md §7.3](DESIGN.md):
1. `Tag` entity + `TagStore` (LWW/tombstone); entity extracted to Qt-free
   `core/tag.py`. 2. role-independent `Tags` gRPC service (additive). 3. hub
   durable tag store. 4. Qt-free `HubTagSync` (watch/publish, replay-on-reconnect,
   no echo). 5. `HubController` two-way glue.

**Deferred — Phase 6: emitter API (`emit_tag`).** Inject an `emit_tag()` hook so
**devices and processors** raise tags themselves (a threshold/alarm crossing, an
RGA gas-detected event), not only the manual ＋Tag button. **Intentionally
shelved until a concrete real use case drives the API shape** — the user has one
coming; build it against that, not in the abstract. The wire seam is already in
place (`TagOrigin.DEVICE`/`PROCESSOR`, `origin_id`, `scope`, `severity`, open
`payload`), so when it lands, **alarms · notifications · automation · audit-log**
all follow as pure tag-stream consumers with no new plumbing. Leaning: a generic
threshold/alarm processor first (reusable spine), the RGA case as one instance.

## Decided: measurement campaigns + portable projects (2026-12-02)

The first user request after 1.0 was a backup story: *export a project and reimport it
on another PC — the exact same thing: data, tags, layouts.* Resolved in three steps, see
[DESIGN.md §8.3](DESIGN.md): **(1) a project owns a campaign span** (built — the
Campaign dialog, `project.set_span`, the navigator rows, the timeline band; switching
to a finished campaign lands on it), **(2) export = the backup zip + a `data.zarr`
slice of exactly that span** (export dialog; next), **(3) open an export by mounting
its store as a read tier**, never merging it into the working store (after that).

## Built: procedures — analysis scripts that write the report (2026-12-02)

User request 7: the FAC measurements on glovebox systems are the same handful every
time (pump-down time, leak rate, …). A **procedure** is a Python file that reacts to a
tag, a threshold, a closed recording or a predicate, reads the stored data in data
time, renders a chart, files a result tag and writes a templated block under a
heading of the project report ([DESIGN.md §18.4](DESIGN.md),
[procedures.md](procedures.md)). Built: the Qt-free core (triggers, run log, managed
report blocks, Jinja2 templates, the pump-down example) and the app side (the
Procedures dock, procedure sink ports, the chart's *Procedures ▸* menu, Build report,
the doc write through an open editor, the shared plot render queue, the
`procedure.*` verbs). Next: a leak-rate procedure from real data; deciding whether
procedures may chain on each other's results (today a result tag is aimed at its own
instance, so another instance's `on_tag("result")` never fires on it).

## Built: serial port claims — the Windows "access denied" report (2026-12-02)

Field report from the Windows lab box (TPG 256 A, LSC, Edwards nEXT, Modbus
temperature): COM ports "often" fail with *access denied* until the device is removed
and re-added. Reproduced against a fake with Windows open semantics (a second open of a
port fails, even from the same process): discovery probes and device connects opened
the same port at once (only edwards_next claimed a port before opening it), a busy port
was cached as "not mine" until a restart, and a first connect that failed was never
retried. Built: a claim API in `core.serial_arbiter` (probe and connect both claim
before they open; a closed port stays claimed 0.1 s), every serial driver on it, a busy
open is no probe verdict, and the manager retries a connect on a busy port for ~12 s
([writing-a-driver.md](writing-a-driver.md), "Serial ports: claim before you open").
To verify on the Windows box, the run log's lines (the same section lists them):
`INFO manager <iid>: port busy, retry n/6 …` followed by a connected device is the fix
working; `WARNING manager <iid>: connect failed: … PermissionError(13, …)` after the
retries means another program holds the port; `… is in use (claimed by a discovery
probe or another device)` would be ferroDAC's own arbiter (report it); the
`INFO manager discovery: <Driver> took N s` lines bound how long a probe holds a port.
Unconfirmed: whether that box's adapters need more than the 0.1 s settle.

## Explicitly deferred (designed, not built yet)

Tag **emitter API** (`emit_tag` for devices/processors — see above) · control ·
multi-station · waveform/video planes · web viewer · auth · WebDAV · community
driver library. All have **slots** in [DESIGN.md](DESIGN.md); none is
implemented before its phase.
