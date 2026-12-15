# ferroDAC — North-Star Design

> This document describes the **ideal, complete** system. It is intentionally
> bigger than any first release. The deliberate scope-reduction into an MVP and
> phases lives in [ROADMAP.md](ROADMAP.md). Decisions still open are tracked
> there too; this document records what we've *agreed*.

---

## 1. Purpose & vision

ferroDAC is a **local-first, plain-files lab data-acquisition + electronic
lab-notebook platform**. One tool that:

- talks to **any instrument** in its library (vacuum gauges, temperature
  modules, power supplies, cameras, digitizers …);
- **streams** all of it live and lets you build **customizable dashboards**;
- **records** experiments, on demand, into a **portable project folder** that
  survives the tool;
- makes **documenting** an experiment easy and passively nudges the user toward
  good provenance;
- can run **standalone at the bench** or **stream to a server** for remote
  viewing;
- meets physicists where they are — analysis is **Python-native**.

It supersedes two single-purpose apps (TPG-256A gauge monitor, Modbus temp
monitor); each becomes simply a *driver* in the library.

---

## 2. Guiding principles (the invariants)

1. **The folder is the system of record — for captures.** Anything *recorded*
   lives in a portable project folder in open, self-describing formats. It must
   be fully usable in 10 years with no ferroDAC present.
2. **Two planes, two rule-sets.** The always-on **live** plane may use any
   performant/proprietary tech (it is replaceable and *not* the record). The
   **Record** plane is durable and open-format only. *Lock-in is forbidden only
   in the Record plane.*
3. **Local-first; remote is additive.** A bench rig works fully with no server
   and no network. The server is an upgrade (live sharing, aggregation), never a
   dependency.
4. **One universal boundary: the ingest contract.** Every data source — curated
   or custom, local or remote — reaches the hub through the same documented,
   versioned, language-neutral contract.
5. **Self-describing, extensible drivers.** A device is added via a declarative
   YAML description (structured protocols) or a code driver (everything else).
   The platform *generates* UI forms, the catalog, and authz checks from what a
   driver declares.
6. **Design every slot; build incrementally.** Control, multi-station,
   waveforms, and video are *designed for now*, implemented later. Slots are
   cheap; retrofits are expensive.
7. **Open formats over clever formats.** Text (CSV/TSV) for low-rate tabular
   data; HDF5/Parquet for high-rate arrays; standard containers (mp4/H.264,
   JPEG) for media. No proprietary record formats, ever.

---

## 3. Glossary

| Term | Meaning |
|---|---|
| **Source** | A producer of data with one or more channels. A device, a camera, a custom process. |
| **Channel** | A single addressable signal from a source, with a stable global ID, a unit, and a **modality**. |
| **Modality** | `scalar` (point/timeseries) · `waveform` (block/array) · `image` · `video`. |
| **Reading / Sample** | One datum on a channel (a point, a block, a frame …) with a timestamp. |
| **Driver** | The code/description that makes an instrument speak the ingest contract. YAML or code. |
| **Orchestrator** | A portable supervisor that spawns & manages **curated** driver processes on a station. Not in the data path. |
| **Station** | A machine running an orchestrator + sources (e.g. the PC next to a rig). |
| **Hub / Server** | The aggregation point: live store, catalog, subscribe, workspace store, auth. Local-at-minimum; shared ⇒ remote. |
| **Project** | A directory = the durable record of an experiment (Nextcloud-synced). |
| **Run** | One Record session → a subfolder of a project. |
| **Record** | The on-demand action that materialises a slice of the live stream into the project folder. |
| **Workspace** | A serializable dashboard layout (panels + channel/axis assignments). References channels by ID; carries no data. |
| **Catalog** | The live registry of stations/devices/channels and their capabilities. |
| **Principal** | An authenticated identity: a user, an agent/station, or a service token. |

---

## 4. Architecture at a glance

```
                          ┌─────────────────────────── clients ───────────────────────────┐
                          │ Qt app (bench ⊕ agent ⊕ viewer ⊕ analysis)  ·  Grafana (RO)    │
                          │ Python SDK / notebooks                                          │
                          └──────▲──────────────────────▲────────────────────────▲─────────┘
                                 │ subscribe (ws/gRPC)   │ catalog                 │ media (WebRTC/HLS)
  ┌──────────────── HUB / SERVER (local-at-minimum; shared = remote) ─────────────┴────────┐
  │  Catalog · Live store (telemetry TSDB | waveform blocks; bounded retention)             │
  │  Subscribe/stream · Workspace store · [Command bus — reserved]                          │
  │  AuthN (OIDC) · AuthZ (tuples: principal × action × resource)                           │
  └──────▲───────────────────────────────────────────────────────────────────────▲─────────┘
         │  INGEST CONTRACT  (gRPC .proto: auth · describe · stream · command)     │ (same contract)
  ┌──────┴──────── Orchestrator (portable supervisor) ──────────┐           ┌──────┴───────┐
  │  spawn · configure · supervise CURATED sources              │           │ CUSTOM source │
  │   ┌───────────┐  ┌───────────┐  ┌───────────┐               │           │ (your process,│
  │   │YAML driver│  │YAML driver│  │code driver│  …            │           │ self-managed) │
  │   └────┬──────┘  └────┬──────┘  └────┬──────┘               │           └──────┬───────┘
  │        └──── shared transport lib (RS232/RS485/Modbus/TCP/SCPI/…) ────┘        │
  └────────┼──────────────┼──────────────┼──────────────────────────────┘         │
       ┌───┴──┐       ┌───┴──┐       ┌────┴───┐                              ┌─────┴────┐
       │device│       │device│       │ camera │  …                           │  exotic  │
       └──────┘       └──────┘       └────────┘                              └──────────┘

   RECORD (on demand) ───────────────► Project folder (Nextcloud, open files) ◄─ system of record
```

Two orthogonal "planes" run across this:

- **Data plane** — sources → hub → consumers (live). Performant, replaceable.
- **Lifecycle plane** — the orchestrator spawns/supervises curated sources. Not
  in the data path.

And two **data regimes** (see §11): **telemetry** (scalar, ≤~kHz) and
**waveform** (blocks, kHz–GHz) — different pipelines, chosen by modality.

### 4.1 Core foundation: layers, the dataflow graph & extensibility (decided 2026-06-18)

The app grew organically; the base concepts are now settled, so we decouple them
behind defined interfaces. **Survey finding:** the *vocabulary* is already Qt-free
and clean (`Reading`, `Source`, `Sink`, `Device`/`DeviceDescriptor`, `Tag`,
`Trace`, and the `Processor.process()` base in `analysis/`); what's coupled is the
*orchestration* — the `Engine` bus is a `QObject`/`QTimer`, and **the dataflow
graph + processor lifecycle live in the UI** (`ui/workspace.py`). The nodes are
clean; the graph and bus that connect them are stuck in Qt. The decoupling:

**Four layers, Qt only at the top.**

```
L1  Vocabulary (Qt-free)        Reading · Source · Sink · Device · Tag · Trace
L2  Data plane (Qt-free)        Bus · DataTier(coverage/query/read_raw) ·
                                DataflowGraph · Processor(relocatable) · TimeContext
L3  Orchestration (Qt-free)     Executor: runs the graph live|replay, local|distributed
L4  UI (Qt) = VIEWS over L2/L3  panels=sink views · patch-bay=graph editor ·
                                timeline=TimeContext control
    Net (gRPC)                  hub agent/viewer · (future) compute dispatch
```

Key interfaces:
- **`Source`** emits readings · **`Sink`** consumes · **`DataTier`** =
  `coverage`/`query`(downsampled, display) /`read_raw`(full-res, analysis) — the
  resolver/store already implement this.
- **`Bus`** — readings → subscribers, behind a **Qt-free interface**; the GUI
  supplies the event-loop-driven impl (so headless replay/compute need no Qt).
- **`DataflowGraph`** (NEW, lifted out of the UI into core) — nodes
  (devices/sources/processors/sinks) + edges (routes); queryable: `nodes()`,
  `edges()`, `inputs_of()`, `downstream_of()`. The single substrate for the
  patch-bay, **dataflow introspection** (draw the graph), replay, and distribution.
  > **Update (2026-07-04, Coda R): `DataflowGraph` was REMOVED as dead.** The
  > intended migration (Dashboard becomes a view/editor *over* the graph) never
  > happened — the Dashboard kept the authoritative routing (`self._routes` +
  > `routed()`), and the graph became a *write-only shadow*: rebuilt and
  > republished on every `ports_changed` (~18 sites) but read by nobody, and
  > replay/persistence went through `_routes` directly. Maintaining an unread
  > mirror is pure cost + drift risk, so `core/graph.py` + its self-test are gone.
  > If introspection/distribution is built later, derive a **read model** from
  > `_routes`/`_processors` on demand (or genuinely migrate the Dashboard onto the
  > graph as its store) — do not resurrect a maintained-but-unread parallel copy.
- **`Processor`** — formalised into a **relocatable compute node** (see below).
- **`TimeContext`** (NEW) — the head (following-now | parked) that drives L3.

Decoupling refactor order (each shippable; app stays runnable):
1. **Lift `DataflowGraph` into core** (Qt-free); Dashboard becomes a view/editor.
2. **Qt-free `Bus` interface** (the `QTimer` Engine becomes one impl).
3. **Processor lifecycle onto the graph** (register on the graph, not the UI) +
   the spec/parallel-semantic/placement fields (local-only for now).
4. Then build replay (`TimeContext` + `Executor` + `PlaybackSource`) on this base.

**Distributed compute (reserve the seam; build later).** Turn hub-connected nodes
into a compute cluster: a heavy, parallelisable analysis is split into slices and
run on **other clients** and/or **autoscaled hub pods (HPA on k8s)**. The
architecture fits because gRPC is already the data-plane transport *and* the
**reserved bidi-`Session` down-channel** dispatches work to egress-only lab boxes
with no inbound exposure. The requirement it imposes on L2: a **`Processor` is a
relocatable compute unit** —
- **serializable spec** `(type, params)` (the code lives on each node; only config
  travels);
- **clean data contract** `raw-in → derived-out` (no machine/Qt coupling);
- **declared parallelisation semantic** `map | windowed(lookback) | reduce` (so the
  scheduler partitions *correctly* — wrong partitioning corrupts physics, same
  class of error as downsampling analysis input);
- **placement** `local | peer | hub` on the graph node (everything `local` today).

Composes with replay (stream a raw slice to wherever the processor lives). Clients
**advertise capabilities** (RAM, CPU, GPU, OpenCL/CUDA) on the agent `Hello`, so the
scheduler can place by capability. Auth uses the reserved token seam.

**Extensibility — two tiers, core stays Qt-free.**
1. **Core capability (required, Qt-free):** a **driver** (`Device` subclass) or a
   **processor** (`Processor` subclass) self-registers on import. Discovery extends
   from builtin-only to **entry-point discovery** (`ferrodac.drivers` /
   `ferrodac.processors`), so a pip-installed third-party plugin is found
   automatically. Descriptor `Options`/`Sinks` drive an **auto-generated generic
   UI** — zero UI code needed for a working config surface.
2. **Optional UI companion (Qt):** a plugin *may also* ship a custom Qt widget
   (`make_config_widget(device)` / a custom `Panel`), discovered *alongside* the
   core capability and used if present, else the generic UI. **The core never
   imports the UI tier** — headless deployments (hub, replay, compute nodes) load
   only L1–L3. This is how a vendor ships a rich tuning/calibration panel with
   their driver without coupling core to Qt.

---

## 5. HAL / driver layer

### 5.1 Out-of-process driver servers + orchestrator

Each source runs as its **own process** (a *driver server*). This is the
proven model of large control systems (EPICS IOCs, Tango device servers, ROS
nodes). Benefits: **fault isolation** (a hung serial read or a segfaulting
vendor DLL kills only that device), **hot-plug lifecycle**, **language
independence** (Python/Rust/C++), **distribution** (a driver can run on a Pi
next to the instrument), and **no GIL contention**.

The **orchestrator** is a *portable supervisor* (single implementation, runs on
Windows and Linux; does its own child-process spawn + heartbeat + restart — **no
systemd / no Windows SCM**). It spawns curated sources, hands them config +
hub address + a scoped token, and watches their health. **It is not in the data
path.**

### 5.2 Curated vs custom sources — one contract

- **Curated** sources are the vetted library (YAML + code drivers) the
  orchestrator knows how to run.
- **Custom** sources are any process that speaks the ingest contract and
  authenticates with a `publish`-scoped token. They bypass the orchestrator and
  talk to the hub directly; they self-supervise.

The only difference is *who manages lifecycle*. The **data path is identical**,
and both appear identically in the catalog once publishing.

### 5.3 The ingest contract (the universal boundary)

A documented, **versioned, language-neutral** API (canonical form: a gRPC
`.proto`), implemented by every source:

```
Describe()        -> capabilities: channels, commands, config schema   (drives UI/catalog/authz)
Configure(cfg)    -> validate + apply
Start() / Stop()
StreamReadings()  -> server-stream of timestamped samples (scalar/waveform blocks)
InvokeCommand(c)  -> ack/result            # RESERVED — enables control later
Health()          -> liveness / last error
```

`Describe()` makes drivers **self-describing**: UI "add device" forms, the
catalog, and permission checks are all generated from it. For a **camera**,
`Describe()` advertises a WebRTC/RTSP endpoint instead of streaming frames over
gRPC — high-bandwidth media stays on its own plane (§9); the contract carries
metadata + control only.

### 5.4 Two tiers of driver authorship

1. **Declarative (YAML).** A generic interpreter driver-server loads a YAML
   device description, uses the shared transport lib, and serves the contract —
   **no code**. Excellent for structured families (Modbus, SCPI, simple
   request/response ASCII).

   ```yaml
   device: modbus_temp_rtu
   transport:
     kind: modbus_rtu
     params: {port: {ui: true}, baudrate: {default: 9600, ui: true}, slave_id: {default: 1, ui: true}}
   probe: {read: {register: 0x0000, type: int16}}        # answers ⇒ present
   channels:
     - {id: temp, name: Temperature, unit: "°C",
        read: {register: 0x0000, type: int16}, scale: 0.1, poll_hz: 5}
   commands: []          # reserved for control
   ```

   The transport binding's `ui: true` params auto-generate the "Add device"
   form. **Discipline:** decoding is typed (int/float/bitfield/endianness) and
   scaling is a **constrained, safe arithmetic expression** only — *no
   scripting*. The moment a device needs real logic, it becomes a code driver.
   (The TPG-256A's stateful `mnemonic → ACK → ENQ → parse` protocol is the
   schema's stress test: if the YAML can express that transaction sequence it
   covers ~90% of serial instruments; if not, the TPG stays a code driver.)

2. **Code (SDK).** Implement the same contract directly (Python/Rust/C++) for
   the hard cases: stateful protocols, vendor SDKs/DLLs, binary framing, cameras,
   digitizers.

Both tiers sit on a **shared transport lib** (RS232, RS485, Modbus RTU/TCP,
TCP/IP; later SCPI/VISA). Build that once.

The **library** of YAML defs + code drivers is itself a shareable, versioned
artifact — "add any module as long as it's in the library."

---

## 6. Data model

- **Channel IDs** are hierarchical and human-readable, e.g.
  `station/device/channel` (`rig-1/tpg256a/ch3`), backed by a UUID so renames
  don't break references. **Multi-station namespacing from day one.**
- **Reading/Sample** is modality-tagged:
  - `scalar`  → `(t, value, unit, status)`
  - `trace`   → `(t, x[], y[], x_unit, y_unit, status)` — a spectrum/curve with
    an explicit (possibly non-uniform, possibly *changing*) x-axis, e.g. RGA m/z
  - `waveform`→ `(t0, dt, array, unit, status)` (a block, not N points)
  - `image`   → reference to a stored frame
  - `video`   → reference to a stream/segment
- The **catalog** publishes the live tree of stations/devices/channels and their
  declared capabilities (channels + commands + config), sourced from
  `Describe()`.

### 6.1 Device identity & resolution (decided 2026-06-12)

> **Amended by §23.5 (2026-12-15):** the device uuid stays the acquisition identity and is never re-keyed; instruments (type, unit) and system tracks are added on top, joined by a time-interval binding table.

The UUID above is the load-bearing identity. It makes layouts portable and is
the same key whether a device is local or remote.

- **Identity = UUID, minted at onboarding**, the first time a user *adds* a
  device. Hardware can't carry our UUID (a UVC webcam only has its vendor
  descriptor), so the UUID lives on a **registry record**, not the device:
  `{ uuid, friendly_name, fingerprint:{driver, hardware_id} }`. The registry is
  the **UUID ↔ hardware** bridge — a local `registry.json` now, the **hub** in
  the networked phase. `instance_id` stays a *physical address* (how the driver
  reaches hardware, e.g. `/dev/video0`); the **UUID is the data-plane identity**
  (Readings, routes, layouts all key on it). Only things *we* mint get UUIDs;
  endpoints are addressed compositionally as `(device-uuid, source/sink-id)`.
- **Resolution** maps a referenced UUID → a concrete data source, reconciled
  continuously on every discovery tick / hub event:
  `local registry match → bind LOCAL` · *(later)* `hub online → bind REMOTE` ·
  `else → UNRESOLVED placeholder`.
- **Disappearance is not deletion.** *Desired routing* (declarative, persisted)
  is decoupled from *binding status* (live, reactive). A referenced-but-absent
  device — never added, not on the server, or unplugged mid-session — keeps its
  slot as a greyed **placeholder**; its sources emit **NaN (a visible gap, never
  a frozen line)**; it **auto-rebinds** when the same UUID reappears; the user
  can **manually re-bind** a slot to a different device. One mechanism covers
  local-absent, remote-absent, and vanished-mid-session — and makes
  save/restore and shared dashboards the *same* code path.

---

## 7. The two planes: Live & Record

| | **Live plane** (always on) | **Record** (on demand) |
|---|---|---|
| When | the DAQ chain is always streaming | only when the user hits **Record** |
| Tech | anything performant — binary wire, TSDB, ring/block buffers | open formats in the **folder** |
| Durability | ephemeral / bounded retention | permanent (Nextcloud, 10-yr) |
| Lock-in | fine (replaceable, not the record) | forbidden |

- **Record materialises a slice** of the live stream into a `runs/<ts>/` folder.
  Live data nobody records simply never touches the folder.
- **Pre-trigger / pre-roll (configurable).** Because the stream is always
  buffered, Record reaches *backwards*: capture the last *N* seconds before you
  pressed it (like a scope's hardware pre-trigger or a dashcam). Same for video.
- **Crash-safe.** Record **appends** to the file as it goes; a power cut leaves a
  valid partial file. (One-writer-per-run + append-only also makes Nextcloud
  sync conflict-free.)
- **One aggregated file per run, shared timeline** (telemetry → CSV; waveform →
  HDF5), so analysis is easy. Multi-rate sources are aligned to a configurable
  record cadence (aggregation rule is an open decision — leaning forward-fill).
- **Record always writes to the project folder** — even when triggered by a
  remote viewer, it writes to the acquiring station's project (which syncs to
  Nextcloud for everyone). A separate **Export** is for personal local slices.
- **Wire format ≠ storage format.** The live wire may be binary/msgpack; the
  durable record is always open files.

### 7.1 Record mechanics & the marker model (decided 2026-06-15)

Record separates **capture** (always-on, crash-safe) from **selection** (movable
markers) — so dragging a marker never re-serialises a long run.

- **Capture = append-only raw file**, opened the instant you hit Record:
  long format `t, uuid, source, value, status`, one row per reading. Append-only
  ⇒ a crash leaves every recorded reading intact and nothing is ever rewritten.
  A `_recording.json` sidecar (raw path, capture set, start time) lets a relaunch
  detect an unfinalised capture and recover it.
- **Two markers are a *selection window*, not a re-serialise trigger.** The clean
  **wide `data.csv`** (columns-per-source, §8) is **materialised once at Stop**
  by slicing the raw capture to `[start, stop]`; dragging *start* before the
  press backfills from the always-on bounded **history buffer** (the pre-roll).
- **Evolution:** once the persistence store exists, the live store is *always*
  capturing, so Record stops needing its own file — it becomes two bookmarks over
  the store and `data.csv` becomes a query-export. The marker UI is unchanged;
  only the backing store graduates (per-record file → TSDB).
- **Markers/tags are one primitive on a shared session time base.** Event **tags**
  (timestamp + comment) and record **start/stop** are the same draggable vertical
  time-marker, held in one `MarkerModel`; every chart renders them (pyqtgraph
  `InfiniteLine`) against a single session clock, so they stay **synced across all
  graphs**. Tags are session/run metadata: saved with the layout, auto-appended to
  `log.md` (§10), and (later) jump-to points on the replay timeline.
  A label lies along its line (top-down beside a chart's vertical line), on the
  earlier-time side so the newest tag at the live edge is never clipped (the
  later side within one label thickness of the earliest edge); a line off screen
  shows no label. Tags closer on screen than a label is thick show one label, the
  newest in-view tag's, as "label +N" with the whole group in its tooltip
  (`ui/taglabels.py`, pure), the base cut with "…" to the plot so "+N" stays
  visible. The grouping and the label sides are redone together per marker
  re-sync, on a zoom or resize, and when a pan carries a line across a view edge
  or the earliest-edge band; any other pan lays nothing out.
  A tag line is context, not data: thin, faint and sparsely dashed, and on a
  chart drawn behind the curves (a recording span's edges likewise) while every
  label stays on top of them, so a label is its line's sibling in the ViewBox
  rather than its child (`panels._TagLabel`); the hovered tag's line comes to
  the front, opaque and solid. A waterfall keeps its lines over its opaque
  heatmap, and opaque there (still thin and sparse): a faint line would blend
  into the bright bands.

### 7.2 Historic plane: reimport, replay & the query interface (decided 2026-06-15)

**Invariant: everything we produce is reimportable.** A capture is never a dead
export — any recorded run can be brought *back into the running app* with its
original signature intact, so the same layouts, routes and analysis pipelines
rebind to it untouched.

- **Two tiers, by the operator's intent.** *Ambient* (un-recorded) live data is
  performance-format, retention-bounded, **expendable** — it feeds live charts and
  scroll-back and may be lost. *Recorded* captures are the sacred, self-describing,
  **pinned** tier (§8). Small captures (gauges, RGA) are materialised in full on
  Stop, so "always recoverable on restart" holds transparently and forever; a
  genuine firehose stays ambient and is kept only via deliberate **Export**.

- **Reimport / replay is a playback *Device*, not a bespoke loader.** A capture is
  opened as a **`FileDevice`** whose Sources are the captured channels,
  **reclaiming the original `(uuid, source-id)` keys** from the run manifest.
  Because identity matches, the §6.1 placeholder **auto-rebind** is the entire
  mechanism: load the file → the run's greyed ports come online → every route,
  processor and panel bound to them lights up with replayed data, **zero
  reconfiguration**. One component is the offline reimporter, the restart-recovery
  loader, *and* the replay input; the server mirror is *historic-query-as-a-source*.
  (A bare, manifest-less CSV still imports, but as a lower-fidelity *new* device
  whose columns are mapped by hand.)

- **Replay runs in its own clock.** Nothing in the data path reads wall-time
  directly: a `SessionClock` (live) and a `PlaybackClock` (driven by the file's
  timestamps) implement one interface. A loaded capture plays in its **own
  context**, so historic timestamps never collide with live data (or a still-
  connected source of the same UUID). v1 is **bulk-load-and-render** (emit rows in
  order; charts repopulate, processors fire once per scan); scrub / play-at-speed
  is a later use of the same clock seam.

- **Store raw, recompute derived.** Only measured series are truth; processor
  outputs (gas composition, cursors, normalisation) are **never persisted as
  data** — they are re-derived by replaying raw through the pipeline. The pipeline
  config travels in the run manifest, so replay offers *as-recorded* vs
  *with-current-pipeline*. ⇒ Replaying the **analysis** pipeline requires the raw
  **traces** in the capture (§8 format rule), not just the scalar outputs.

- **One windowed, resolution-aware query interface** is the only way panels read
  data, live or historic: `query(series, t0, t1, max_points)` returning **min/max
  envelope buckets** (so peaks survive downsampling) + `subscribe(series)` for the
  live tail. Live is just the special case "window = follow the tail." The same
  call powers live charts, historic navigation, and feature-hunting a downsampled
  firehose streamed back from the server. Backed by the RAM ring + per-run files
  now; VictoriaMetrics + object store later — panels don't change.

- **Autoscale is viewport-scoped.** Y auto-ranges over the data **inside the
  current X window**, never all of history — so a week-old capture loading on
  restart can't squash the view. The live chart holds only its bounded tail;
  recorded runs are *not* poured into it — they open on demand (region zoom / the
  time navigator), which sets the X window and queries that range at display
  resolution.

### 7.3 Tags / events — a first-class datatype (decided 2026-06-16)

> **Amended by §23.1 (2026-12-15):** tags still travel live, but they rest in an append-only event log inside the Zarr store, and whole-record LWW becomes a per-field merge with visible conflicts.

Tags are **events**, a category distinct from sources. Sources (scalar/trace)
are *metrics*: continuous, have a latest value, get plotted, and are
**expendable** (the live tier drops-oldest). A tag is the opposite — discrete,
timestamped, semantic, and **reliable + editable + durable**. This metrics-vs-
events split drives the whole design.

- **Load-bearing rule: tags do NOT ride the Reading/sample stream.** A tag in the
  reading `oneof` would inherit drop-oldest expendability (you'd drop an *alarm*),
  have no edit/delete, and pollute `latest()`. Tags get their **own channel**,
  sharing the hub but with **reliable** delivery.

- **The Tag entity** (evolves `MarkerModel`, not a rewrite): `id` (UUID — so it
  merges / edits / deletes across instances by id) · `t`, `t_end?` (points *and*
  spans) · `label`, `comment` · **`origin`** `{user|device|processor|system, id}`
  (provenance — what makes "devices/processors emit tags" real; enables
  attribution, filtering, future authz) · **`scope`** `global | device:<uuid> |
  source:<key>` · **`severity`** (info/warn/error/critical — a small closed enum)
  · **`kind`** (an *open string*: tag/recording/alarm/calibration/… — new kinds
  need no contract change) · **`payload`** (an *open key→value map* — the
  machine-readable extensibility hatch) · `color` (derived from kind/severity).
  `origin + scope + open kind + open payload` is the whole "don't cut us later"
  kit.

- **Three emitters, one store, one channel.** Emitters: a **user** (＋Tag), a
  **device** (driver fires an injected `emit_tag()` on an event), a **processor**
  (threshold/alarm crossings, gas-detected). Local store: `MarkerModel` graduates
  to a `TagStore` (charts/event-log subscribe to its change signal; persisted with
  the session/run + `log.md`). Hub: a **role-independent** tag API —
  `PublishTag`/`DeleteTag` (any client → hub) + `WatchTags` (any client ← hub,
  ADDED/UPDATED/REMOVED). Role-independent because a *pure viewer* must also be
  able to create tags, so they can't ride the agent-only Session stream.

- **Behaviour vs readings (all deliberate):** reliable (never dropped) · editable/
  deletable by id, **last-write-wins by id + version** (+ tombstones; full CRDT is
  overkill — that's for the markdown editor) · **no patch-bay routing** (tags are
  global annotations with a `scope`; *filter on render*, don't wire tag→sink;
  routable tags stay a future option via `scope`) · **durable** (hub `TagStore` in
  memory now; persists with the storage milestone, so late-joining viewers get
  full history and tags survive a hub restart).

- **What it unlocks** (consume-the-tag-stream, no new plumbing): **alarms**
  (processor emits `severity=warn`), **notifications** (a sink consumes alarm tags
  → email/push), **automation** (a tag triggers an action — meets the reserved
  control plane), and an **audit log** (origin + timestamp = who did what when).

- Caveat: a tag carries the emitter's absolute epoch `t`, rendered against the
  local clock (same skew caveat as readings); in replay it travels inside the run.
  Extends §7.1 (markers as one primitive on the shared clock).

**Status (2026-06-16): cross-instance sync implemented (5/6).** Built and
headless-tested end-to-end:
1. `Marker`/`MarkerModel` evolved into the §7.3 entity + LWW/tombstone store;
   Tag entity extracted to the Qt-free `core/tag.py`.
2. Contract: role-independent `Tags` service (`PublishTag`/`DeleteTag`/
   `WatchTags`) — additive, `CONTRACT_VERSION` unchanged.
3. Hub: durable in-memory TagStore (LWW, tombstones, reliable/undropped fan-out,
   snapshot-then-stream).
4. Net: Qt-free `HubTagSync` (watch + publish, replay-on-reconnect, no echo).
5. Qt glue: `HubController` syncs the local TagStore both ways, role-independent.

Live-validated cross-machine (create / edit / delete over a real hub).

**Deferred — (6) emitter API** (intentionally held until a concrete use case
drives its shape; the user has one in mind): inject `emit_tag()` so devices/
processors raise tags themselves (alarms, gas-detected), not just the ＋Tag
button. Once it exists, alarms / notifications / automation / audit-log all fall
out as tag-stream consumers with **no new plumbing** — the channel is already
built. Seam is ready (`TagOrigin.DEVICE`/`PROCESSOR`, `origin_id`, `scope`,
`severity`, open `payload`).

---

### 7.4 Storage backend: tiering, format & the config stream (decided 2026-06-17)

> **Amended by §23.1 (2026-12-15):** the device provenance change-log becomes the replicated `facts` event stream (it also covers the unused config stream); the store gains a `logs/` group and a plain-language `README.md`.

The concrete realization of §7.2's "one windowed query interface." Validated by
a prototype that browsed **150 GB / 37.5 B points with a ~38 MB app footprint**
(`prototypes/timeline_spike.py`), so the architecture below is measured, not
hoped.

#### Tiered resolver (one query, nearest-wins, coverage-aware)

All reads go through `query(series, t0, t1, max_points)` + `subscribe(series)`.
Behind it a **client-side resolver** composes tiers, each implementing the same
mini-protocol — `coverage(series) → intervals` and `read(series, t0, t1,
max_points) → envelope|raw`:

| tier (near → far) | holds | when |
|---|---|---|
| **Live RAM ring** | recent full-res tail (fast/hot) | always |
| **Local store** | **ambient durable Zarr** — *everything*, written continuously (+ rollups) | always |
| **Remote hub** | the archive: everything streamed up + rollups + other boxes | if connected |

- **Nearest-wins routing:** serve each sub-range from the nearest tier that
  covers it; **stitch** a window that straddles tiers (recorded span → live
  tail). Overlap → use the nearer (fresher + cheaper). v1: if one tier fully
  covers, use it; else stitch.
- **Live = the RAM tier.** Playhead at the right edge subscribes to its appends;
  parked = query the tiers. No separate live/historic code path.
- **Local-first: the remote tier is additive.** No hub → RAM + local, done.
  Connect → the remote tier just *extends coverage backward* and to other boxes.
- **Resolution is per-tier, read-time.** Each tier downsamples its share to its
  slice of `max_points` from its **rollup pyramid** (min/max multi-resolution
  tiers — the one genuinely new build; kills the wide-zoom wall, since min/max
  must otherwise read every sample in the window). Raw is never destroyed.
- **The server is one opaque tier** behind gRPC; it may run RAM+disk internally.
  Contract gains **`GetCoverage`** so the resolver knows what the remote holds
  without fetching.

#### Write path: always-on durable ambient, record = pin + CSV (refined 2026-06-17)

The ambient tier is **durable, not RAM-only** — a strengthening of §7.2's
expendable ambient. A **`StoreWriter`** subscribes to the engine and
**continuously** flushes *all* scalar data into the local Zarr (chunk-wise),
independent of Record. This buys three things the RAM ring can't: **scroll-back
past the ring**, **survival across restart/crash**, and — the big one —
**retroactive recording** (the data you forgot to Record is already on disk; you
just mark + export it). The RAM ring stays the hot cache on top.

- **Record decouples from persistence.** Recording is no longer "start writing";
  it's **pin a span** (mark it, retention-exempt) **+ materialise CSV over the
  marked area** (the human-readable export, scoped to recorded spans only). The
  durable raw was already being written.
- **Grows indefinitely for now** (decided 2026-06-17); a **retention policy**
  (time/size rollover, pinned spans exempt) lands with the search UI.
- **Firehose exception** (§7.2 holds): always-durable is for moderate-rate
  sources; a genuine firehose (e.g. a 326 kHz digitizer) stays RAM-ambient and is
  persisted only when recorded — otherwise it'd fill disk. Per-source, by rate.
- The local store is therefore **app-wide-continuous**, not per-run bundles; a
  recorded run is a *pinned span within it* (still *exportable* as a Zarr+CSV
  bundle for sharing/sync).

#### Format: Zarr everywhere, CSV first-class

- **Zarr is the store** for everything — local *and* on S3. Its store-backend
  abstraction (`LocalStore` vs an S3 store, same array API) means the resolver's
  **local and remote tiers run identical read code**, and **sync ≈ a chunk-set
  copy** (see §12.1). Rollups = **Zarr multiscale**, identical on disk and S3.
- The **RAM ring is the live tier**; Zarr is the **durable** tier, fed
  **chunk-sized flushes** (never per-sample) — so Zarr's append ergonomics never
  bite.
- **CSV is a first-class export *and* import** (slow, fat, rarely used in daily
  work — and that's fine). Every **pristine, marker-bounded recorded run is also
  materialized to CSV** alongside its Zarr, so the experimenter's data exists in
  a form openable with nothing but a text editor in 20 years. Import = §7.2's
  lower-fidelity reimport branch. Zarr itself is open/self-describing/numpy-native
  (no vendor lock) — the timeless guarantee holds even before CSV export.
- Prior art: this is **NeXus/HDF5** territory (measured data + the instrument
  config that produced it); we do it in Zarr for the local=remote=S3 story.

#### The config/state stream — every device, not just data sources

Data is uninterpretable without the state it was produced under (an RGA channel
is noise until filament+SEM; a raw voltage means different things by
configuration). So **every device emits, alongside its data Sources, a
config/state stream**: a sparse, reliable, timestamped sequence of `(t, key,
value)` change-events (filament/SEM/scan-range *and* interpretation metadata:
a channel's quantity/unit/calibration/sensor).

- **Fold** the events to any instant T → the device's full state at T.
- **Store raw, derive meaning** (extends §7.2): data stays raw forever;
  **validity gating, unit conversion, calibration, axis** are *recomputed* from
  `raw + config-state-at-T`. Recalibrate → new event → old data re-derives under
  the old cal, new under the new. Always correct, never destructive.
- **Capture-all + gate-on-read.** Never drop the noise at capture (irreversible);
  "valid data only" (e.g. filament-on) is a **read-time mask** folded from the
  config stream.
- **Rides the §7.3 reliable-event substrate** (sparse, timestamped,
  device-emitted) but is its own stream with distinct semantics: factual (not
  user-editable) and it **folds to state**. Config values are also **plottable**
  (filament on/off, SEM HV as step-channels).
- This is the **concrete activation of the deferred §7.3 Phase-6 emitter**:
  device config changes *are* device-emitted events.

#### Config-epochs & changing shape (one identity, segmented storage)

"One track" = one **logical identity** (the source UUID; routes/layouts bind to
it), **not** one fixed-shape array. Shape/meaning changes are handled by
segmentation, the standard scientific-computing answer (and why Zarr, a
*container* of many chunk-arrays, not a flat file):

- **Zarr layout:** a **group per source** (the identity); **one sub-array per
  config-epoch** (a contiguous span of homogeneous shape) — e.g. RGA `1–50` and
  `40–200` are two sub-arrays of different shape under one group; a group index
  maps time-range → epoch. The m/z **axis is reconstructed from the config
  recipe** (first/width/ppa), not stored per scan.
- **Shape change** (trace length, waveform rate) → **new epoch sub-array**.
  **Meaning-only change** (volts→°C recal, same shape) → **same array** + a
  config-epoch marking reinterpretation. Physical segmentation only on *shape*.
- **CSV materialization** of a run spanning a shape change = **one file per
  epoch** (each with its own header), listed in the run manifest.

#### Hue UX rule — "is this one clean table or not?"

In the track viewer, an **epoch boundary that breaks export-uniformity** is shown
as a **change of the track's hue** — the physicist's at-a-glance "you can't get a
single consistent CSV across here." It fires on **shape change** (→ export
becomes multiple files) *and* **quantity/unit change** (→ a column's meaning
shifts). Plain device-config that leaves the column uniform (filament, SEM HV)
is **a marker/pin, not a hue**. (So hue ⊇ storage segmentation: hue marks the
exported *table* breaking; segmentation marks the stored *bytes* changing shape.)
Shown on the track *and* the finder coverage band; it also enables **epoch-aware
export** (select within one hue → one tidy CSV), and the export action confirms
"this selection spans N epochs → N files" before writing.

### 7.5 Headless acquisition — the data-plane North Star (decided 2026-06-18)

> **Amended by §23.6 (2026-12-15):** "we don't record commands" gains one exception: system operations and manual writes to system-bound actuators are recorded as audit tags. Multi-device control sequences: §23.6.

The single governing rule that collapses "live vs replay" and the
write/read tangle:

> **Acquisition is headless. The write path must never depend on the read path.**
> Persist **raw device data only** — nothing derived, ever.

- **Two independent paths.** *Write* (always on): `device → Engine(raw) → persist
  (RAM ring · Zarr · remote)`. It runs identically whether you're live, replaying,
  or the UI is shut — it just faithfully records every **device channel**. *Read*
  (the viewer/analyzer): `query/stream a window → routing graph + processors →
  display (+ live control)`. The read path **never writes to the store.**
- **One pipeline; live is not special.** The routing graph is fed by a single
  switchable **raw source**: live = the just-persisted stream; replay = raw read
  from the store for the window. The graph is byte-identical either way.
- **Derived is transient — never persisted.** Persisting an analyzer's output
  would make "what's recorded" depend on "what the viewer is doing" — the exact
  coupling we forbid. So processors publish derived onto the **pipeline bus, not
  the Engine**; it's recomputed every time the pipeline runs. (No persist flag,
  no checkbox — we deliberately dropped that to keep the write path pure.)
- **Control is always live; replay never gates it.** Commands hit the real device
  *now*, in any view state. There's **no attempt to distinguish closed-loop from
  manual** (we can't reliably) — the user owns that footgun. What makes this safe
  for the *record* is the readback rule below.
- **Readback rule (how control is captured):** we don't record commands — devices
  expose their control settings as **readback channels** (e.g. RGA SEM-voltage),
  and the headless writer records *those* as ordinary raw data. So "what was the
  setpoint at T" is answered by the device's own channel, and correlation is
  post-hoc over recorded raw — acquisition stays self-contained. *(Driver
  guideline: every control input should expose a corresponding readback source.)*
- **Consequence:** ordering is the store's job (tiers are time-ordered → queries
  return ordered data; the chart is a view, not an arrival-order buffer), and a
  replay re-deriving its own analysis can never re-pollute the live record.

---

## 8. Project folder = system of record

A **project is a directory** (lives in a Nextcloud-synced folder), self-describing:

```
MyExperiment/
  project.yaml      manifest: title, people, created, FORMAT version
  README.md         the experiment writeup (markdown)
  FORMAT.md         one page describing this layout (the 10-year insurance)
  notes/            extra markdown docs (methods, results…)
  runs/
    2026-06-12T14-03_run1/
      data.csv        telemetry, shared timeline — header carries channels+units
      data.h5         (waveform captures, if any)
      meta.yaml       provenance (see below)
      log.md          run notes + auto-logged chart annotations
      media/  setup_001.jpg  clip_001.mp4
  media/            project-level photos/video
  workspaces/       UI layouts (JSON — exempt from the human-readable rule)
  .daq/             regenerable index/cache (safe to delete)
```

- **Auto-provenance** (`meta.yaml`, written automatically): device serials,
  **firmware** (we already read the TPG's `PNR`), driver versions, full config,
  sampling rates, operator, software version, start/stop times. The best
  documentation is the boring part done for you.
- **Format rule:** text for low-rate tabular; **traces/spectra as a 2-D CSV
  matrix** — a timestamp column + one column per x-bin, the **header row carrying
  the x-axis** (self-describing and reimportable; a *changed* axis starts a new
  segment); HDF5/Parquet reserved for genuine high-rate waveform/firehose arrays;
  standard containers for media. The invariant is *open + self-describing +
  reimportable*, not literally "everything is text".
- **Nextcloud:** folder-first via the desktop sync client now (zero special
  integration); optional **WebDAV** later (headless agents, sharing, versioning).

### 8.1 Project store backends (decided 2026-06-16)

The project folder is reached through a **`ProjectStore`** abstraction, not the
filesystem directly, so *where the folder lives* is pluggable:

- **Local** — a folder on disk. Zero infra, **offline-capable**, single-user. The
  default; what a solo user gets with no server.
- **Server** — the project lives server-side (via the hub) and the folder syncs
  through **Nextcloud** (desktop client now / WebDAV later) for durability +
  sharing. **Required for real-time collaboration** (§10.1).

In both, the files stay the **human-readable system of record**; the backend
changes only *where* the folder lives and *who* can reach it, never the format.

### 8.2 Hub = index + coordinator; git as the project substrate (decided 2026-06-22)

> **Superseded in part by §23.0 and §23.2 (2026-12-15):** the hub record shrinks to an index entry; definitions travel only by git with one typed three-way merge (no keep-ours, no abort); the layer table is §23.0's four homes.

§8.1's "server backend" is refined by a hard rule: **the hub never owns the project
files.** It is an **index + coordinator** over files that live where the *user*
controls. Three layers, kept strictly separate — the whole point is they must not
leak into each other, which is exactly what grinds against an external file-sync
(Nextcloud) that also touches the same bytes:

| Layer | Owner | Contents | Transport |
|---|---|---|---|
| **Bytes** | the user's world | reports `.md`, layouts, **exported CSVs**, modest attachments (PDF/CAD) | **git** (below). Measurements are the exception → **Zarr / data plane** (§7.4), never git |
| **Index** | the hub | which projects exist, metadata, membership, **the git repo URL per project**, references | the existing LWW record sync (Tags/Projects, §7.3 / §8.1) |
| **Coordination** | the hub | live collab CRDT + presence | the opaque-bytes relay (§10.1) — *transient*, never a file |

**Git is the durable project substrate, and the hub *talks to* a git remote
(PAT/SSH) — it does not reimplement git hosting.** The backend is pluggable along a
*dial of how much git the user sees*:
- **Transparent** — ferroDAC drives a bundled **Gitea** (or hub-managed bare repos);
  the user gets history/versioning/sync and never types `git`.
- **Native** — point the hub at existing infra (GitLab/…); a power user works
  git-natively with their own tools, no folder-sync at all.

…with everything between a *config* choice, not a code path. The only abstraction the
hub needs is *"a git remote + credentials,"* which makes it host-agnostic by
construction. This is *mechanism, not policy* (cf. §10.2 / §18.3): expose git as much
or as little as someone wants.

**Credentials never travel in the record (2026-07-04 security fix).** The transparent
dial's provisioned `git_remote` is **credential-free** (`https://host/org/id.git`). The
push/pull token is fetched on demand over the authenticated `Projects.GetGitCredential`
RPC, held in memory client-side, and injected at git time via an env-backed credential
helper — never written to `.git/config`, `project.json`, a backup, or a zip. (It used
to be baked into the clone URL: the hub's *shared admin* token then came to rest in
every member's `project.json` + `.git/config` and every backup/zip — a hub-wide
credential leak.) `GetGitCredential` returns the shared provisioning token today; it is
the seam where a **per-user scoped** token plugs in once the reserved auth token (§13)
is validated. `ProjectRepo.set_remote`/`clone` strip any embedded credential defensively,
and `Project` load + `sanitize_origin()` self-heal artifacts written before the fix.
**A leaked shared token must be rotated in Gitea** — a code fix can't un-leak what is
already in circulated zips/backups.

**Clients are git clients.** Each clones to **local disk** (single-writer `.git` —
safe), commits its *own* user's work (→ real authorship/`blame`), pushes/pulls; the
git server mediates merge. The corruption rule: **never put `.git` in a multi-writer
file-sync** — Nextcloud syncs git's internals partially/out-of-order across writers →
*silent* corruption (lost objects, conflicted refs). Plain working files in sync are
fine (visible "conflicted copy" at worst). So if files must *also* appear in a synced
folder for direct tooling (CAD), the client writes a **`.git`-less working-tree
checkout** there; the real clone + `.git` stay in app-managed space.

**Commits at meaningful boundaries, not keystrokes.** The CRDT layer absorbs the live
churn; **git only ever sees settled states.** Triggers: (a) **session quiescence**
(one commit per settled editing session), (b) **domain events the app knows** —
recording stopped, tag added, export run, layout saved → auto-generated messages
("Recorded run 7 (12:03–12:45)"), (c) optional **manual checkpoints** with a human
message. Auto-messages for the routine; real ones where they matter. The app needn't
be writing-task-aware — it is *domain*-aware, and that's enough.

**Self-contained repos; redundancy over cross-references.** References are
**relative, in-repo** (a report → its exported CSV / attachment) — no cross-project,
no cross-system pointers. A report's data is the **exported CSV committed beside it**,
not a live link into Zarr or Nextcloud. We accept storing a copy in git (and maybe
again in Nextcloud) over a pointer that can dangle — *"one copy too many" beats "a
broken reference."* That keeps the 10-/100-year property airtight: the repo is a
complete, tool-independent record.

**History is durable; hub turnover is survivable.** The hub keeps the live `.git`,
but periodically materialises a **`git bundle` (one self-consistent file) into the
durable store, beside the files** — atomic, safe to sync, re-importable. Re-checking-in
a project later restores its full history, **continuous across hub generations**.
So the **durable store (files + bundle + Zarr) is the source of truth and the hub is a
rebuildable working layer** — wipe the server, point a fresh hub at the store, it
reconstructs. "The server is optional" (§7.5) made literal.

This **evolves §8.1's server backend** and **relocates §10.1's collab materialisation**
from server-side/continuous to a *client/quiescent commit*. Cross-world collaborators
with **no shared filesystem** still get everything: the **git server is the common
ground** (clone from it), measurements via the data plane, live text via the CRDT relay
— so "files belong to the user's world" degrades gracefully to "put the bytes on a
transport everyone can reach," and the hub can *offer* itself as that ground when
there's no other.

**Automatic sync (built 2026-12-07, a user request).** Boundary commits were
automatic from the start; publishing them and fetching the others' were not
(the History dialog's Push/Pull), and the cache folder of a hub project had
local history but no remote — so a procedure's plot embedded in a shared report
stayed a broken image on every other machine while the text around it arrived
live through the CRDT room. `ui/projectsync.ProjectSyncService` closes that
gap for every hub project with a provisioned `git_remote`: it points the folder's
origin at it (the cache becomes the clone this section always meant) and runs
`ProjectRepo.sync` — commit pending, fetch, merge, push, in one serialised op on
the project's git queue — after each boundary commit (debounced), when a document
reports an image it cannot load (the doc view's `imageMissing` → a sync → its
`assetsChanged` reloads the images), on activation, when the hub link comes up
and every two minutes for the active project. **Conflict policy** (the
"odd sync races"): the merge never leaves markers. Files the hub re-materialises
from its record (`project.json`, `sources.json`, `layouts/*.json`) and every
document (`*.md`, whose live text the collaboration room rewrites on the next
open) keep OUR copy and the merge is committed; so does everything under
`reports/` — procedure outputs are machine-produced from shared data and
re-runnable, and a *Build report* on two machines (or two users clicking the same
tag) writes the same `reports/procedures/<instance>/<event>/` paths, which must
not block every later sync (the last merger wins, the other side fast-forwards to
it); and so do the channel display names (`source_names.json`, the project's
relabel of its channels — key → name, its own file so a hub echo of the record
cannot wipe it; two users renaming the same project must not block the sync, a
lost label is typed again). Any other conflict undoes the
merge (`merge --abort`) and is reported with the file names — the user's work is
never auto-merged away. A push origin rejects because it moved meanwhile is
retried once after another fetch+merge. Unrelated histories merge (every
existing cache folder has its own). A failing project backs off five minutes
and is reported once per reason. No hub change: the hub already provisions the
repo and hands out the credential (`Projects.GetGitCredential`).

### 8.3 Measurement campaign = the project's time span; portable projects mount, never merge (decided 2026-12-02)

> **Superseded by §23.7 (2026-12-15):** the project span becomes campaigns (definition in the Lab repository, running windows in the store); spans are migrated and stay as read-only legacy. The export and mount rules below still hold.

A project is a lens over the global store (§8.1) — but until now a lens with no time
identity: `created` was its only date, so a project opened years later could not say
WHEN its measurements happened, and "export this project" had no defined extent. The
fix is one field: **a project owns a campaign span** `[t0, t1]`. `t0` is set when the
project is created; `t1` stays open while the campaign runs and is closed by the user
(the Campaign dialog, or `project.set_span` on the control surface). The span travels
in the hub record (`span_t0` / `span_t1`, 0 = unset; a record without a span — an
older hub re-echoing the project — leaves the local span alone). A span value is a
time only when it is finite epoch seconds in 1e8..32503680000 (the year 3000, the
Windows `localtime` limit): `set_span`, the verb, the dialog and `apply_record`
refuse anything else (inf, 1e20, a millisecond stamp) before it is stored, the
reader maps a bad stored value to unset, and `span_text` never raises. Consequences,
in the order they land:

- **Landing.** Switching to a *finished* campaign parks the shared clock on its span
  and frames the charts; an open one leaves the clock live — and switching to it
  while the clock still sits on a previous landing's park (no navigation since)
  returns the clock to live with its earlier window. The title, the workspace
  navigator rows and the timeline (a labelled band behind the window region) show it.
- **Export = the folder + a store slice** (next). The backup zip (§20.2) gains
  `data.zarr`: every source's epochs clipped to the span, rollup pyramids included so a
  reader never has to write, plus the source attrs, the device provenance group and
  the tags filed under the project or inside the span; ambient video is opt-in. An
  export dialog picks the sources (default: those the project's layouts, lens and tags
  reference) and remembers its choices.
- **Import = mount, never merge** (after that). Opening an export adopts its folder as
  a project and attaches its read-only `data.zarr` to the Resolver as a tier between
  the local store and the hub tier. The tier contract (coverage + query, nearest
  covering tier wins, §7.4) gives the properties for free: no duplicates on a
  same-machine re-import, re-import = re-mount, two campaigns overlay in one chart, and
  mounted data can never reach a hub because the sync engine reads only the local store
  — the row-offset protocol (§12.1) is never fed a time-sliced epoch. Imported sources
  are a fourth port kind (`imported`, beside device / historic / remote), grouped under
  the campaign name with a badge. A separate read-only *viewer* process was considered
  and rejected: it would be a second capability profile to keep in step with the app.
- **Retention** (manual prune) gains a natural unit: "data outside any campaign".

---

## 9. Multimodal sources & the media plane

A camera and a gauge are both "sources", differing only by **modality**. Media
is a **separate transport plane** but shares the catalog, permissions, and
workspaces — a video feed is "just another source" you drop into a dashboard
tile.

| Modality | Live transport | Durable artifact | Panel |
|---|---|---|---|
| scalar timeseries | WebSocket (batched) | `data.csv` | chart |
| waveform/block | WebSocket (blocks) | `data.h5` | scope |
| image / snapshot | HTTP upload | `media/*.jpg` | image tile |
| video feed | **WebRTC** / HLS | `media/*.mp4` | video tile |

Media sources: built-in webcam, USB/IP cameras (RTSP), a **phone via the web
client** ("take photo" → uploads into `media/` and drops a timestamped reference
into `log.md`), or a dashboard screenshot. Video is the heaviest dependency and
is **staged**: snapshots + recorded clips first, live WebRTC later. Because media
is timestamped against the run clock, scrubbing the chart can surface
time-correlated photos/frames.

### 9.1 Compression policy — pixels can be data (decided 2026-07-09)

This is a lab, not a video call: a camera feed may be a **scientific image whose
pixel values are measurements**. The media plane must never silently degrade them.

- **Stills are LOSSLESS, always.** A snapshot persists the frame Reading's image
  **bit-exact as captured** — PNG for today's 8-bit RGB path; PNG-16/TIFF when a
  driver delivers deeper/mono frames. Lossy stills do not exist in ferroDAC.
  (Honesty note: the current Qt-Multimedia UVC path normalises frames to RGB888
  at ingest — that is the camera path's fidelity ceiling, and the snapshot must
  add zero loss on top. A future scientific-camera driver that emits 12/16-bit
  frames rides the same rule: persist exactly what the Reading carried.)
- **Clips have two DISTINCT intents, never conflated.**
  *Documentation clips* ("what did the bench look like") may compress (H.264),
  and are labelled as documentation in their media tag. *Pixel-critical
  continuous imaging is NOT media at all* — it is the §11 block/data modality:
  frames recorded as data (per-frame lossless, exact timestamps, replayable and
  analyzable like any other source). If a lossless video container is ever
  wanted for convenience, it is FFV1/MKV — never a lossy codec relabelled.
- **Rule of thumb:** if anyone might ever put a cursor on a pixel and read a
  number, it goes through the data plane; the media plane is for human context.

### 9.2 Media lives IN the project repo (decided 2026-07-13)

Photos AND clips are part of the experiment, so they belong in the project git
repo — §8 taken literally: a ferroDAC repo is an *experiment*, not a codebase,
and experiment repos are allowed to be heavy. Docs embed media by relative path,
so a clone renders complete; the hub's (future) read-only mirrors are thereby
complete archives with no separate blob transport needed for durability.

- Light checkouts exist when wanted: `git clone --depth 1` / `--filter=blob:none`.
- Server bulk is accepted; trimming is a RARE DELIBERATE act and priced honestly:
  git never forgets — cleanup means history rewrite (filter-repo + force-push +
  re-clone everywhere), not a delete.
- Consequence: no .gitignore for media/; `git add -A` sweeping media is CORRECT.

### 9.3 Ambient video — clips are queries over always-on capture (decided 2026-07-13)

Stage-c clips were welded to the Record button presses, so MOVABLE markers lied
for video. Fixed by applying §7.1/§7.4 to the video modality: capture is
(optionally) always-on; a clip is a SELECTION over it, re-materialized whenever
its markers move — the video twin of data.csv.

- **One pipeline, four gates.** All video flows through a rotating SEGMENT
  recorder (~2 min H.264 documentation-quality segments + a per-camera
  [t0,t1]→file index) in the app's ambient area (next to store.zarr — NOT the
  project). The per-camera option only picks when it runs:
  Off (default — a new camera never silently eats disk) · While recording ·
  Always · Always with retention (opt-in, size- or time-based; once hub video
  sync exists, a "prune only hub-confirmed segments" safety notch).
- **Philosophy: never silently delete.** Deletion is scarier than a full disk.
  No default retention; a MANUAL cleanup dialog instead. One guard: a low-disk
  floor pauses VIDEO capture (loud banner) — video stops, scalars keep flowing;
  running out mid-experiment is accepted risk, taking down the zarr store is not.
- **Materialization**: on Record stop, the span's overlapping segments are
  concatenated (ffmpeg stream-copy when available, multi-part copy otherwise)
  into <project>/media/ + a span media tag. MOVING a REC marker re-materializes
  from ambient (debounced); a span beyond ambient coverage keeps the old clip
  and warns honestly. Segment-boundary slop (~2 min) at clip edges is accepted;
  the tag carries exact t0/t1.
- **Phases**: (1) this core; (2) timeline video-coverage bars + scrub preview,
  export bundles carry clips; (3) hub segment sync + on-demand backfill (the
  zarr store-and-forward model applied to segments).

---

## 10. Documentation / ELN behaviours

The goal: **automate the boring, ask only for the "why".**

- **Auto-provenance** (§8) — zero-effort metadata capture.
- **Annotations → notes** — every vertical **note marker** dropped on a chart
  (a feature already built in TPG-256A) auto-appends a timestamped line to the
  run's `log.md`. Your documentation writes itself as you work.
- **Templates** — a new run starts from a markdown template (Objective / Setup /
  Procedure / Observations / Results).
- **Passive nudges** — gentle, dismissible, never blocking: "no description",
  "setpoint changed at t=120 s but no note", "no setup photo yet".
- **Time-correlated media** — photos/clips on the run timeline.

### 10.1 Documentation editor (decided 2026-06-16)

> **Amended by §23.3 (2026-12-15):** the room owns a document's text; git carries the file and never merges a document by itself (a two-sided change outside a live room becomes a sibling file).

The writeup surface (`README.md`, `notes/`, run `log.md`) is edited in a
**polished embedded *web* editor**, not a native Qt widget — polished editing,
collaboration, LaTeX and highlighting are the web ecosystem's strength, and a
`QWebEngineView` lets us build the component **once and reuse the identical one
in the future web client**.

- **Source + preview** (edit ⇄ render), so the **`.md` file stays the literal
  source of truth** — no lossy rich-model serialization. Same invariant as the
  data plane: *the human-readable file is truth; the live layer materialises to
  it.*
- **Stack — all mature, off-the-shelf (we implement none of the hard parts):**
  **CodeMirror 6** (editor + native syntax highlighting; **Shiki** if richer),
  **KaTeX** (inline LaTeX), **Yjs** (CRDT) + **Hocuspocus** (its sync server) for
  real-time multiplayer. Optional **LSP/lint** assist in code blocks — scope TBD.
- **Collaboration is a *server-backend* feature** (it needs the sync hub):
  Hocuspocus runs in the cluster, persists the live doc, and **materialises the
  `.md` into the project folder** (which Nextcloud then syncs). **Nextcloud is the
  file backend/sync, not the collaboration engine.** The local backend gives the
  full editor, **solo**.
- **Cost flagged:** **QtWebEngine** (embedded Chromium) is a heavy dependency
  (~100+ MB to the build; a separate package) plus a small JS build toolchain —
  the price of the web-embed, worth it vs a worse native editor.
- **Phasing:** (1) `ProjectStore` + local backend (§8.1); (2) embedded editor,
  **solo** (edit/render, LaTeX, highlighting), reusable in the web client;
  (3) Yjs + Hocuspocus **collaboration** as a server-backend phase-2.

### 10.2 Plans — the experiment as an object (decided 2026-06-20)

The headline answer to "people don't document their experiments": make the
**Plan** a first-class artifact — *the experiment as an object* that exists
**before, during, and after** the data, and that data attaches to. It front-loads
documentation to the moment of intent (when the operator actually has the context
in their head) instead of begging for it a year later (when it's gone).

**A Plan is a rich, OPTIONAL experiment record.** Fields you *may* fill, **none
required**: purpose, objective, protocol/steps, expected outcome, **success
criteria**, setup notes, free text. It can exist with or without bound data, be
authored off-instrument (in a meeting, no devices), and be edited by anyone who
has it.

**Iron rule — MECHANISM, NOT POLICY (anti-LIMS, §1/§2):** the tool provides the
Plan object and **gets out of the way**. There is **no enforced lifecycle, no
approval gate, no mandated transitions, and recording is never blocked.** *Uses*
— a solo scratchpad ⟷ a thing you screen-share with a CO ⟷ a QC procedure — are
processes **people grow into**, never modes the tool dictates. The moment the app
imposes a workflow it becomes the LIMS experimenters route around. A nudge that
can't be ignored is not a nudge. ("Approval," if a team wants it, is *emergent* —
someone types "discussed 6/20, agreed — Anya" in the notes; the tool offers a
place to say it, never asks for it.)

- **The only intrinsic distinction is OBSERVED, never imposed: has bound data, or
  not.** No data yet → an open/"ghost" card you can **▶ Arm**; data bound → a
  captured card. That's describing reality, not a state machine.
- **Arm binds intent to data:** ▶ on the card drops the REC marker on live data;
  Stop produces a bundle that is *already documented* because the Plan was filled
  up front. "Record now, document later" stays a fully first-class path (it just
  auto-creates an undocumented recording that then nags softly).
- **Lives in a Project; collaboration is just sharing.** A Plan is a lightweight
  record in the project (a `plans` entry beside `layouts`, §8.1) → it **syncs via
  the hub** exactly like the rest of the project record. The meeting-room → bench
  handoff *is* the hub sync — the CO authors on a laptop, the tech opens it at the
  instrument and arms it. The **Plan (intent) syncs as a record; the captured data
  stays in the data plane** (store sync, §12.1) — records sync, heavy bytes don't.
- **Success criteria is the seed of the §18.1 verdict.** Optional here, but the
  same field becomes the QC pass/fail condition once data is evaluated against it:
  **a Plan + execution + evaluation = a QC run.** The Plan is the on-ramp; the
  procedure engine (§18.1) is the same artifact grown up.
- **Zero-effort bookkeeping rides along (§10):** auto-context snapshot at arm
  (devices/config/sources/layout/operator/version), **auto-screenshot of the
  dashboard at start+stop** into `docs/`, a self-writing run `log.md`, and an
  always-present `meta.json`/`README.md` — so a folder opened a year later is
  *never* a bare Excel file. The human only ever supplies the irreducible *why*.
- **Nudges are soft, ambient, dismissible (§10):** provenance-debt badges on
  under-documented cards, a per-recording completeness carrot, and an
  end-of-session "still need a summary?" sweep — the last catch while context is
  fresh. Never modal, never blocking.

- **Phasing:** (1) local Plan as a rich optional record → arm → record → capture,
  with auto-context + ghost/captured cards in the Explorer; (2) soft nudges
  (auto `log.md`, stop-summary, end-of-session sweep); (3) hub-sync of plans
  (rides §8.1) + media/photos + the §10.1 editor for the prose fields.

---

## 11. Performance & data regimes

The observability stack (Prometheus/VM + Grafana) fits **telemetry** and is the
wrong tool for **waveforms** — a data-model mismatch, not a tuning problem.

| | Telemetry / slow control | Waveform / signal |
|---|---|---|
| Examples | pressure, temp, setpoints | scope traces, ADC streams, RF, pulses |
| Rate | 0.01 Hz – ~1 kHz | kHz – GHz |
| Datum | a point `(t, value)` | a block `(t0, dt, N samples)` |
| Live store | TSDB | block store (HDF5/binary) |
| Display | metrics panel / Grafana | **decimated scope view** |

**"Sample at 1 MHz and display live?"** Yes, but *not* through a metrics stack,
and "display" is always a **decimated** min/max-envelope view (a 4K screen is
~4000 px wide — you never draw 1 M points/s). The instrumentation pipeline:
**acquire in blocks → reduce near the source for live (decimate/envelope/FFT) →
render with a streaming plotter (pyqtgraph / WebGL) → record full-rate to a block
store on trigger.** This maps exactly onto Record + pre-roll (digitizers have
hardware pre-trigger). Prior art: GNU Radio, HDF5/areaDetector, sigrok,
pyqtgraph.

**Decimation is a *view* concern, never an *ingest* one.** What is stored — and
what is shipped to the hub — is always **full-rate**; the min/max-envelope
reduction happens at *read* time, sized to the viewer (the local bench display
for a stream too fast to move whole, or the hub answering a remote query at
~4000 px). The raw is always the record.

Consequence: **the telemetry and waveform planes are different pipelines; the
source modality decides which.**

> First realization of the array/waveform modality: an **RGA mass spectrum**
> (intensity vs m/z) from a Pfeiffer Prisma QMS 200 — see the plan in
> [ROADMAP.md](ROADMAP.md). A spectrum source emits a whole array per scan and
> routes (datatype-gated) to a spectrum panel, not a time-series chart.

---

## 12. Comms / server / transport

- **The hub always exists** — locally at minimum (embedded on the bench machine;
  packaging hides it so a solo user never sees it). "Remote" is just a shared
  hub over the network. One uniform data path, no special in-process case.
- **Ingest** (source → hub): the gRPC contract (§5.3), **full-resolution — no
  pre-send decimation** (decimation is read-time and viewer-sized; the store
  always holds raw).
- **Subscribe/stream** (hub → clients): gRPC for native clients; **WebSocket**
  for browsers. (WebSocket's bidirectionality also carries the reserved command
  path.)
- **Catalog API**, **Workspace store**, **Command bus (reserved)**.
- **Live store:** reuse — a TSDB (TimescaleDB/VictoriaMetrics/InfluxDB) for
  telemetry; a block store (HDF5) for waveforms. **Bounded retention** — the hot
  store is for live + recent scrubbing; anything worth keeping is *recorded* to
  the folder.

### 12.1 Topology & store-and-forward (decided 2026-06-16)

> **Amended by §23.1.7 (2026-12-15):** the store sync gains event-log replication (upload and watch, in every role) for tags, samples, device facts and campaign windows.

The hub may run **remote** (e.g. a k8s cluster — whose infra gives easy
TLS/ingress, storage and horizontal scale) **without** putting the network in the
acquisition path, because the latency-critical work lives on a **local edge
agent** in the lab, not on the hub.

- **Edge agent = the acquiring node** (today: the Qt app on the bench machine,
  same subnet/box as the instruments). It owns **acquisition, the always-on
  buffer, local recording, and any fast/closed-loop control** — all of which stay
  off the WAN. It **dials *out*** to the hub (egress only ⇒ no inbound exposure of
  the lab network; TLS + token/mTLS at the hub edge).
- **Hub = aggregation / serving / sharing** (catalog, durable store, query, remote
  viewers, cross-station). **Never in the real-time acquisition or control loop.**
- **What crosses the WAN is cheap and latency-tolerant:** full-resolution
  telemetry/traces *up* (KB/s–low-MB/s — trivial), queries and live views *down*
  (decimated at the hub to the viewer's screen), and **manual** commands (50–100 ms
  RTT is fine for a human). **Fast automated control loops never cross it.**
- **Store-and-forward is the agent's contract**, doing double duty: a
  **rate-matcher** (records full-rate locally as the durable truth, forwards to the
  hub as fast as the link allows — bursts are absorbed by the local buffer and the
  upload catches up) and an **outage buffer** (a WAN/hub outage pauses *sharing*,
  never *acquisition*; the agent keeps recording and **back-fills on reconnect**).
  The local bundle is durable until its upload completes ⇒ **zero loss**. Built
  from primitives we already have: the crash-safe append-only capture, local
  recorded bundles, and the FileDevice / historic-as-source replay (which *is* the
  back-fill).
- **The one physical wall:** only a *sustained average* rate exceeding the uplink
  (a continuous firehose) can't live-replicate to a remote hub — the buffer fills
  faster than it drains. That tier stays **local** (or gets a fatter pipe, or ships
  async/offline; the hub still eventually holds all of it). Bursty telemetry and
  finite-duration captures drain fine — not a near-term regime.

---

## 13. Permissions & auth

Resource-scoped RBAC expressed as **`(principal, action, resource)`** grants —
the tuple model reads as "3 simple roles" today and scales to fine-grained
relationship-based authz (Zanzibar-style: OpenFGA / Ory Keto) with **no schema
change**.

- **Principals:** users (OIDC/SSO or local), **agents/stations** (a rig
  authenticates as itself to publish), **service tokens** (SDK/notebooks).
- **Resources (hierarchical, perms inherit):** Station → Device → Channel; and
  **Workspace** (a first-class owned/shared resource).
- **Actions:** data → `read` · `subscribe` · `command` · `publish` ·
  `configure`; workspace → `view` · `edit` · `share` · `delete`; system →
  `admin`.
- **Control is reserved:** `command` is a real action, simply ungranted until the
  control phase.
- **v1 pragmatics:** ship 3 roles (Viewer = read+subscribe, Operator = +command,
  Admin) + per-workspace sharing (private / shared-with / org-public).
- **Reuse:** AuthN via Keycloak/OIDC; AuthZ tuples via OpenFGA or Ory Keto.

---

## 14. UI layer

Two surfaces, one built on the other:

- **Explore / Sources (raw).** Browse the catalog, subscribe to channels, do
  ad-hoc analysis, export. This is also exactly what the **Python SDK / notebook**
  hits. Power-user, bring-your-own-analysis.
- **Workspaces (curated).** User-created, shareable dashboards that *reference*
  sources by ID — owned, versioned, shareable. **A workspace is just a saved
  recipe of what you could assemble in Explore**, so it's not a second system.

**Data model vs view model** are separated: channels have stable IDs; a
**Workspace** is a serializable JSON document of panels + (channel → axis)
assignments + styling + notes. Because it references channels by ID only, it is
**viewer-neutral and shareable** — store workspaces on the hub (pull "the rig-1
dashboard" by name) plus file export/import.

Panel types map to modalities: **chart · scope · image · video · markdown**. The
existing TPG-256A chart (scientific-notation axis, secondary axis, draggable note
markers, settable title, dark theme) becomes the reusable **ChartPanel**.

**Primary client: Qt (PySide6 + pyqtgraph).** One app is simultaneously bench
tool ⊕ publishing agent ⊕ remote viewer (over the network) ⊕ analysis launcher.
This is the right call for the fast/waveform plane (a browser can't do a MHz
scope view; pyqtgraph can) and keeps everything one stack.

**Remote viewer is the most swappable, most deferrable layer.** The load-bearing
parts are the folder-as-record, the ingest contract, the catalog, and the
drivers. Since the workspace format is viewer-neutral, a web viewer can be added
later without touching the core. **Grafana pointed at the telemetry TSDB** is a
near-zero-cost, read-only "glance from your phone" window for the casual remote
case — assembled, not built. (See ROADMAP for the open viewer decision.)

---

## 15. Analysis / SDK (Python-native)

Analysis runs on the **recorded folder**, so it is independent of the live-viewer
choice. Provide:

- A **Python client lib**: `run = ferrodac.load_run("…/run1")` → a tidy object
  (pandas/xarray) with channels, units, events, media — one line to load. The
  same lib can `subscribe(...)` to the live stream for scripted/automated
  analysis (the Explore/SDK surface).
- A **scaffolded notebook per run**: on record-finish, drop an `analysis.ipynb`
  into the run folder, pre-wired to *that* run (paths, channel names, units from
  `meta.yaml`) with starter cells. The physicist double-clicks; it just works.

---

## 16. Reuse vs build

**Reuse the heavy, solved infrastructure; build the novel glue.**

| Concern | Reuse (OSS) | Verdict |
|---|---|---|
| Live store (TSDB) | TimescaleDB / VictoriaMetrics / InfluxDB | reuse |
| Ingest bus / fan-in | NATS or MQTT | reuse |
| Source↔hub contract | gRPC | reuse framework, define schema |
| Remote dashboard (telemetry) | Grafana | reuse (read-only glances) |
| Video plane | MediaMTX / LiveKit (WebRTC) | reuse |
| AuthN | Keycloak (OIDC) | reuse |
| AuthZ (fine-grained) | OpenFGA / Ory Keto (Zanzibar tuples) | reuse |
| Project store / sync | Nextcloud (WebDAV) + DataLad/git-annex | reuse |
| Driver code to mine | PyMeasure · QCoDeS · InstrumentKit · Telegraf | mine |
| YAML-driver precedent | ESPHome · Telegraf-modbus | study |
| Waveform storage | HDF5 | reuse |
| Fast-plane DSP/stream | GNU Radio · pyqtgraph | reuse/mine |

**Build ourselves (the differentiators):** the source→hub ingest contract +
orchestrator-as-supervisor (curated vs custom); the two-plane / Record /
folder-as-record semantics with pre-roll; the declarative driver schema; the Qt
app that's bench ⊕ agent ⊕ viewer; the ELN behaviours (auto-provenance,
annotations→notes, nudging); the Python SDK + scaffolded notebooks.

**Closest prior art to study** (none fits the whole, but each informs us):
**Bluesky / Ophyd / Tiled** (run "document" model ≈ our Record/run — study this),
**Tango Controls + Sardana + Taurus** (device-server + Qt control GUIs),
**ThingsBoard** (ingest + catalog + dashboards + multi-tenant RBAC).

---

## 17. Cross-cutting requirements

- **Cross-platform:** Windows + Linux, one implementation (no OS-specific
  supervision). macOS best-effort.
- **Packaging:** per the existing pattern — PyInstaller one-file exes built on a
  Windows CI runner for the Qt app; agents likewise. The local hub is embedded.
- **Versioning:** the ingest contract and the `FORMAT.md`/project layout are
  versioned; old folders remain readable.
- **Observability of ferroDAC itself:** structured logs + health from every
  driver process and the orchestrator.

---

## 18. Future modalities — semantic overlays (recorded 2026-06-20)

> **Not scheduled.** Two product directions we want, captured *now* so near-term
> architecture choices don't quietly block them. The thesis: ferroDAC is a **raw
> data plane** (Device/Source/Sink + time-indexed store, §5/§7) with **semantic
> overlays** on top. **Projects (§8) is the first overlay.** Both ideas below are
> *more overlays* — additive, not rewrites — and they ride the machinery we
> already built (the Projects folder-record + hub-sync pattern, tags §7.3,
> recordings, importers §7.2, processors/analysis §15).

### 18.1 QC / preprogrammed flows (guided procedures)

> **Amended by §23.6 (2026-12-15):** a guided flow splits into a system operation (control: leases, readback confirmation, safe state) and a procedure (the report), linked by a tag.

A reusable **procedure** that walks an operator through a process, *controls*
instruments along the way, captures data, then computes a **pass/fail verdict**
and emits a **report** autonomously. Motivating case (Ferrovac UHV·CTS): a
suitcase *bakeout* program — ramp the bake, watch RGA/pressure/temps, then
verdict + report.

- Decomposes mostly into **existing primitives**: a procedure *run* ≈ a
  **recording** (the span) + a **sequence of tags** (step start/end/result, with
  `kind` + structured `payload`, §7.3 — the audit log) + a **verdict**.
- **New pieces:** (a) the **procedure** itself = a *declarative, serializable
  program* (steps, actions, waits-for-condition, operator prompts) — authored &
  shared like a layout (a hub record, §8.1); (b) the **verdict** = a first-class
  derived artifact (not ephemeral UI state); (c) a **report generator** (templated
  doc from run + verdict + plots → `reports/`).
- **Load-bearing dependency:** the **control plane must become real** — Sinks that
  actually command devices, with read-back and wait-for-condition. The seam is
  already reserved (Sink ports + the `Command` down-channel, §5.3/§12). *Do not
  let the app calcify as monitoring-only.* (Bakeout controls heaters → control is
  safety-relevant; the procedure engine needs robust state + interlocks.)

### 18.2 Sample tracking — lifecycle provenance

> **Amended by §23.1 (2026-12-15):** samples still travel live but rest in the store's `samples` event log; the LWW record table below stays only as the bridge for 1.4 benches.

Track a **physical sample** through its whole life (e.g. sapphire wafer → dicing
→ He cryostat), **pinning every measurement and process step to the sample**
across many devices, sessions and *labs*. Add importers for fab tools
(sputter/PVD/dicing/RIE). Outcome: the full lifecycle + all data for batch
analysis (why was this batch bad/good?) and **publication-grade fab provenance**
(an under-served need in quantum-device work).

- **New entity:** a **Sample** with a stable UUID + **lineage** (a DAG: a wafer
  splits into dies; a sample moves between tools/cryostats). Mirrors the Device
  UUID + registry pattern (§5).
- **Pinning** = a *membership/reference* from data → sample. Tags already carry
  `projects: list` and a typed `scope` (`device:…`/`source:…`); a sample is just
  **another ref dimension**. The lifecycle view is the **union of recordings/tags
  that reference the sample** — you do **not** re-key the raw store (§7.4); you
  join via refs on the overlay layer.
- **Importers** (§7.2 reimport-via-FileDevice) bring fab-tool logs/recipes in,
  each emitting data pinned to (sample, step). **Cross-lab aggregation** rides the
  hub (§12) + the importers.

**Groundwork built 2026-12 (decided 2026-12-02 together with §18.4, revised after the
four-lens review):**
- **Share what is actually shared.** Tag and Project do *not* have one record
  pattern: tags are a flat LWW table with durable tombstones on both sides; projects
  are folders with hub side effects (git remote, backup queue, `rmtree`) and no durable
  tombstones. So the extraction takes exactly three pieces and leaves `MarkerModel`
  and `ProjectManager` structurally untouched: (1) `core/recordkind.py` — the LWW
  predicate `accepts(current, incoming)` and a Qt-free **durable JSON file helper**
  lifted from the tags.json machinery in the app (quarantine to `.corrupt-<stamp>`,
  `.bak` on the first clean save, `.partial` copies, fsync); (2) `net/records.py` — one
  `RecordSync` parameterised by stub, RPC names and converters, with `HubTagSync` and
  `HubProjectSync` as thin users; (3) `server/hub/records.py` — a `JsonRecordTable`
  (load, dirty flag per table, atomic flush, publish/delete with LWW, watchers) onto
  which Tags move and Samples land. Before any of it, the current merge rules are
  **pinned by table-driven tests** (MarkerModel upsert / upsert_local / remove,
  Hub.publish_tag / delete_tag, HubTagSync against a fake stub, apply_hub_record's
  tombstone rule). The hub loader becomes **rollback-safe**: it parses every entry
  with `ignore_unknown_fields`, keeps unreadable entries verbatim, sets an unreadable
  document aside to `.corrupt-<stamp>` and starts empty (never flushes over one it
  could not move), fsyncs every flush, and copies `tags.json` once to
  `tags.json.pre-refs` at its first start on the new version — so a hub rolled back
  after refs exist does not truncate the table. No copy is ever taken of a file that
  already holds `refs` or the procedure origin (a first start with no file, then a
  later one): that copy is no pre-upgrade file, so the hub logs it and the README's
  `jq` strip applies.
- **The Sample record** mirrors **Tags**, not Projects (durable lab-wide catalog,
  auto-published with tombstones on connect, snapshot-then-live watch): `id` (uuid
  hex, validated with `is_safe_id` on the hub), `name`, `description`, `parents` (ids,
  the lineage DAG; cycle-safe traversal, a local cycle check on edit, deletes never
  rewrite referencing tags — a dangling ref shows as "(deleted sample)"), `fields`
  (free key/value), `created`, `modified`, `origin_id`, `version`, `deleted`. A
  tombstone is the full record with `deleted` set (parents, fields and description
  kept) on every path: clients send it through PublishSample, and the hub's Delete
  path copies the record it holds — a bare tombstone would cut the lineage of the
  deleted sample's descendants on every machine. Proto
  `Sample` + `service Samples` (Publish/Delete/Watch); persisted in `<data
  root>/samples.json` through the durable helper and on the hub through the record
  table. A navigator *Samples* section with add / rename / describe / set parents.
- **Membership is a time span, not a toggle.** The **current sample** chooser writes
  data: choosing sample X opens a region tag of kind `sample` carrying `sample:X` at
  now and closes the previous one. A new tag is stamped with the sample whose span
  covers its time — equal to the current sample for live tags, and right for tags and
  procedure results placed in the past. Fixing a forgotten switch means dragging one
  span edge. One stamping function serves `add()` and device-emitted tags (which keep
  their project-less filing). A deleted sample clears the chooser. **The current
  sample is per machine** (two setups on one hub mount different samples): a span
  tag carries its machine's `origin_id` (`ferrodac@<hostname>`, the SampleStore's
  id), and the chooser, the stamping resolver and `close_current` read and edit only
  that machine's spans (a span without an origin, from before the rule, counts as
  this machine's). A peer's spans stay in the catalog as data. A deleted sample
  closes only this machine's own span, so every span has one writer.
- **Typed membership refs on tags**, stored in exactly one place each: `Marker.projects`
  stays authoritative for the project dimension (old peers edit it); `Marker.refs`
  holds only non-project refs and never contains `project:`; on disk and on the wire
  the full list `["project:…", …] + refs` is written for readability and split again
  on read, so `projects` equals the `project:` subset by construction. `ref =
  "<dim>:<id>"`, parsed with `partition(":")`; dims are a closed set for now:
  `project`, `sample`, `procedure` (`run:` is reserved, not produced). Proto `repeated
  string refs = 16` and `TAG_ORIGIN_PROCEDURE = 5` ship in one regeneration. **Upgrade
  every client and the hub before using samples**: an older client re-publishing a tag
  drops its non-project refs, and no carry-forward logic is built for that. The Events
  filters gain a *Sample* axis (`sample:(none)` for tags without one; a tag with
  several sample refs hides when any of them is hidden), with a per-axis name provider
  so the filter shows sample names, not ids.
- Importers, cross-lab aggregation and the lifecycle view stay future work.
- *Built (records + samples core, 2026-12-02):* `core/recordkind.py` (`accepts`,
  `DurableJson`), `net/records.py` (`RecordSync`; `net/tags.py`, `net/projects.py`,
  `net/samples.py` are thin users; "connected" is said after the first successful
  RPC or watch message, and against an older hub without the channel —
  UNIMPLEMENTED — it says once "this hub has no <kind> channel; upgrade the hub"
  and parks until stop, keeping its pending records, instead of reconnecting every
  2 s), `server/hub/records.py` (`JsonRecordTable`, tags +
  samples; rollback note in `server/README.md`), `core/samples.py` (`Sample`,
  `SampleStore`, `current_sample_at` / `open_current` / `close_current`), refs in
  `core/tag.py` + `net/convert.py`, stamping in `MarkerModel.stamp_membership`; pinned
  rules in `tests/test_record_rules.py`. The navigator section, chooser and Events
  name provider are the UI package.
- *Built (procedures UI, 2026-12-02):* procedure result tags carry the trigger's
  `sample:` refs (else the covering span's) and their `procedure:` ref through the
  host's tag upsert, error tags stay local (`MarkerModel.mark_local_only`), and
  `tag.add` takes typed `refs`.
- *UI built (2026-12-02):* `ui/samples.py` (`SampleDialog`, the "Sample:"
  `SampleChooser` in the Events dock, `set_current`), the navigator *Samples*
  section, `names_provider(axis)` in the Events filters, the samples.json load
  notice, and the `sample.*` control verbs; tests in `tests/test_samples_ui.py` and
  `tests/test_appcontrol_verbs_samples.py`; user guide in QUICKSTART §9.

### 18.3 Architectural guardrails (so neither gets blocked)

1. **Keep the overlay / data-membership model GENERAL.** *This is the one most at
   risk today.* The lens machinery is currently project-specific
   (`MarkerModel.set_lens(project_ids)`, `Marker.projects`). A Sample is a
   **parallel** grouping dimension; a QC-run is **another**. Model "what does this
   datum/tag/recording belong to" as a set of **typed refs** (`project:…`,
   `sample:…`, `run:…`) so new dimensions are *additive*, not a retrofit. Watch
   this whenever we touch membership/lens code.
2. **Keep the control/command plane first-class and real** (§18.1 dies without it).
3. **Derived results/verdicts are first-class artifacts**, not ephemeral UI state
   (both pass/fail and batch analysis need this).
4. **Reuse the folder-record + hub-service pattern** (§8.1, the `Projects` gRPC
   service + `Project.to_record()/apply_record()`) as the **template** for new
   shareable artifact types — a `Procedure` service and a `Sample` service drop in
   the same shape (mountable folders, LWW records, watch/publish).
5. **Generalize the identity/registry pattern** (§5) so Samples (and procedures)
   get UUIDs + a registry like Devices do.

**Bottom line:** both are *overlays on the existing data plane* — no rewrite. The
single decision most at risk now is guardrail #1 (the project-specific lens);
keep the membership model general and these stay cheap to add later.

### 18.4 Procedures — trigger-based analysis scripts that write the report (decided 2026-12-02, revised after the four-lens review the same day)

> **Amended by §23.6.14 (2026-12-15):** procedures never actuate; control sequences are system operations, and the two are linked by tags.

User guide: [docs/procedures.md](procedures.md).

*Built (2026-12-02):* the Qt-free core in `ferrodac/procedures/` and the app side —
`ui/procedures_host.py` (ProcedureHost: `instances.json`, ports, the Services, feeds,
trust), `ui/procedures_dock.py` (the dock), the procedure ports in `ui/workspace.py`,
the chart's *Procedures ▸* menu (`ui/panels.py`), the render FIFO
(`app._render_offscreen`), the doc write service (`ui/docs.py` `DocWriteService`,
`ui/docwrite.py`, `currentText`/`applyText` in `web/src/main.js`), and the
`procedure.*` verbs (`ui/appcontrol.py`); tests in `tests/test_procedures_*.py`.

**The use case** (user request 7, 2026-12-02): FAC measurements on glovebox systems are
always the same handful of measurements, repeated for every system. "Total pump-down
time" is one pressure chart and one number. The operator sets a tag; a script takes it
as the start, watches the pressure until a threshold is reached, takes the time,
renders the chart and places a templated markdown/LaTeX snippet under the heading
"Pumpdown" of the project report, creating the heading if it is missing. Later,
scriptable conditions detect the measurements themselves, so a complete report
assembles itself while the measurements are performed. This is §18.1's "report
generator" built first, as *code*, before any declarative procedure language: a
Python file is the most honest "declarative, serializable program" for one lab.

**What it builds on (all existing):** tags as the event substrate with a per-tag
change signal (§7.3); the Qt-free tiered read API (`Resolver.read_raw/query/coverage`,
§7.4); routable nodes with sink ports and the routing menu (processors, §4); the
Python-device exec model for user code (no sandbox; local scripting is fine, remote
scripting stays gated, roadmap "scripting"); the off-screen chart renderer used for
recording plots; report bundles under `reports/`; the `.md` file as the document's
source of truth with a watching editor; boundary commits (§8.2); the campaign span
(§8.3) as the window of a project; typed refs on tags (§18.2).

#### The kind

A **procedure** is a Python file. It declares what it needs and reacts to triggers:

```python
"""Pump-down time — from the operator's 'pumpdown' tag to the threshold."""
ID = "pumpdown"                      # optional; the file stem by default; a safe id
TITLE = "Pump-down time"
HEADING = "Pumpdown"                 # default report section (per-instance override in ⚙)
DOC = "README.md"                    # default project doc, project-relative (override in ⚙)
SINKS = {                            # routable inputs — the card exposes sink ports
    "pressure": {"dtype": "float", "unit": "mbar", "required": True,
                 "label": "Chamber pressure"},
}
PARAMS = {                           # defaults, editable per instance (⚙); unit/label optional
    "threshold": {"value": 1e-3, "unit": "mbar", "label": "Threshold"},
    "timeout_s": 3 * 3600,
}

from ferrodac.procedures import on_tag

@on_tag(kind="pumpdown")             # the MANUAL trigger: a tag of this kind
def run(ctx, tag):
    t_end, p_end = ctx.wait_until("pressure", lambda v: v < ctx.params["threshold"],
                                  after=tag.t, timeout=ctx.params["timeout_s"])
    plot = ctx.plot(["pressure"], tag.t - 60, t_end + 60, title="Pump-down",
                    log_y=True, hlines=[ctx.params["threshold"]], marks=[tag.t, t_end])
    ctx.report(dt_s=t_end - tag.t, p_end=p_end, plot=plot)      # template pumpdown.md
    ctx.tag(t_end, f"pump-down {(t_end - tag.t) / 60:.1f} min", payload={"dt_s": t_end - tag.t})
```

**Template vs instance.** The file is a *template*; adding it to a project makes an
*instance*: a routable node exactly like a processor, with one `SinkPort` per `SINKS`
entry (`proc/<instance>#<sink>`, kind `procedure`, `single_bind`), routed from the
Sources panel as usual. Several instances of one template may exist (pump-down of
chamber A and B), so every instance has a **name** (default `TITLE`, then "TITLE 2")
that appears on its card, in the chart menu, in its sink names ("Chamber A · Chamber
pressure"), in result-tag labels and as a template variable; **heading and doc are
per-instance settings** with the file's constants as defaults.

- **Instances belong to the project, not the layout.** They live in
  `<project>/procedures/instances.json` — `{id: uuid hex, name, template, params,
  watch, heading, doc, bindings: {sink: source_key}}` — owned by an app-level
  `ProcedureHost`, never by the dashboard layout: opening another named layout or
  switching projects must not disarm them. The Dashboard only *projects* their ports:
  `add_procedure_ports(pid, name, sinks)` / `remove_procedure_ports(pid)` register
  SinkPorts of kind `procedure` in `_sinks` (never in `_processors`); `clear_layout`
  and the layout's exported `routes` leave `proc/` targets alone; `set_route` on a
  procedure sink hands the binding to the host, which persists it; the host re-applies
  its bindings after every `import_layout`, and registers ports *before* the routes
  loop so `single_bind` holds on restore. Procedure sinks accept **persisted sources
  only** (device and manual `ui/` sources): `compatible_sinks` skips derived (processor
  output) sources for kind `procedure`, because derived values are never stored and
  carry the re-stream while the timeline is parked; a derived binding that arrives
  through `layout.route` is flagged on the routed badge. Bindings are **merged, never
  replaced**: while a file does not load (a syntax error, a missing file) it projects
  no ports and its stored bindings are kept; one is dropped only when the file loads
  cleanly and no longer declares that sink. An `instances.json` of the wrong shape
  never raises: what can be read is used, the original is copied aside
  (`instances.json.bad-<time>`) and the status bar says so.
- **`enabled` is per machine.** It lives with the per-machine run log in
  `<project>/procedures/local.json` (added to the managed `.gitignore` block next to
  `working.json`), so a project cloned or mounted elsewhere arrives with its instances
  *disabled* there, and automatic triggers run on exactly the machines that switched
  them on. The card says "runs on this machine".
- **Where templates live, by precedence:** the project's `procedures/` (travels with
  git and the export), the user library `default_config_dir()/procedures/` (lab-wide,
  like guidance playbooks: a project file shadows a library file with the same ID),
  and built-ins shipped as data files under `ferrodac/procedures/library/` (the
  pump-down example; no `__init__.py`, packaged like the guidance playbooks). Jinja2
  templates sit beside them: the default template is the file's stem (`pumpdown.py` →
  `pumpdown.md`), then `templates/<name>` in the same precedence. **Adding a procedure
  copies the `.py` and its template into the project's `procedures/`** so a report
  stays reproducible when the library or the app changes; the card names the file it
  runs and offers *Update from library* when the library copy differs (asked first;
  every project file it overwrites is kept as `<name>.bak`, so the boundary commit
  holds the user's version). *Import file…* refuses a file whose `ID` another project
  file has (the add would pick that one) and replaces a different file of the same
  name only after asking (old one kept as `.bak`). Hub-only
  colleagues need the git clone for `procedures/` (the hub record does not carry it).
- **Loading never runs project code by itself.** The add dialog and the cards read
  metadata with `ast` (docstring, `literal_eval` of `ID/TITLE/HEADING/DOC/SINKS/PARAMS`);
  a file is exec'd only when its instance is enabled or run, with `compile()` on the
  real path so tracebacks name `file:line`. Before the first exec of a file that is not
  built in, the app asks once ("Trust and run this procedure?") and records
  `(path, bundle sha256)` per machine in `default_config_dir()/procedures/trusted.json`
  — the fingerprint covers the `.py` **and its companion templates** (`<stem>.md`,
  `templates/<stem>.*`, `contract.bundle_sha`); it asks again when either changes. Edited files reload before their next run; a
  load error shows on the card, never as a tag.

#### Triggers

- **Manual trigger = a tag aimed at the instance.** `on_tag(kind=…)` is both the manual
  and the simplest automatic trigger. The chart's right-click **Procedures ▸ <name>**
  (the time under the cursor), the card's ▶ *Run at…*, the Events dock's Type list
  (which offers the trigger kinds of enabled instances, labelled with the procedure
  name) and `procedure.run` all create that tag; the menu and the verb add
  `refs: ["procedure:<instance id>"]` so **only the chosen instance fires**. An
  untargeted tag of the kind fires every enabled instance that declares it. A file
  with a `run` function and no `on_tag` gets an **implicit manual trigger** of kind
  `ID`, so every procedure can be placed from the chart menu. The menu lists every
  instance with a manual trigger: unrouted ones greyed with the reason, disabled ones
  as "enable and run".
- **Automatic triggers are predicates; the built-ins are sugar, and live and replayed
  runs produce the same events.** All of them consume *ok, non-partial scalar samples
  in data-time order* (the resolver's view), on the live path and on a history walk
  alike, so an event has the same id either way:
  - `on_tag(kind, label=None)` — event id = the tag id, time = `tag.t`.
  - `on_threshold(sink, below=None, above=None, hold_s=0)` — a small state machine:
    the state starts *unknown*; the first sample only sets it and never fires; the
    condition must hold for every sample until the first sample with `t ≥ t_cross +
    hold_s`, which fires with event time `t_cross` and id
    `thr:<sink>:<below|above><level>[:h<hold_s>]:<t_cross ms>` (the trigger is in the
    id, so two levels on one sink crossed by the same sample are two events, and
    *Run again* runs exactly the handler that saw the crossing);
    a gap longer than `GAP_MIN_S` resets the state; re-arming requires the opposite
    condition to hold for `hold_s` (hysteresis by construction).
  - `on_recording()` — a recording closed; event = its tag.
  - `on_event(fn)` with `fn(view, event) -> bool | key` — the general case, **edge-
    triggered** per instance (a False→True transition fires once; a returned key
    fires as event `evt:<handler>:<key>` and dedupes on that key alone, without the
    time, so a key that already ran never runs again after a restart or re-arm).
    Like a threshold, the edge starts *unknown*: the first evaluation after arming
    (live: every enable, restart or rebinding; replay: the window start) only
    records the answer and never fires, so a re-arm inside a true region adds no
    event and live and replay agree. `view` is restricted (the event, params, last values per
    sink): no reads, no waits. Predicates receive only readings of the instance's
    routed sinks and never the instance's own result or error tags; each call is
    timed, and an instance whose predicate raises or stalls repeatedly is disabled
    with the reason on the card.
  - `on_span()` — a window run (*Run over window…*, **Build report**); the handler
    scans history itself.
- **The watch window bounds automatic sources** (user: "or it will do reports for the
  past 20 years"). Per instance, `watch` is `"campaign"` (default: the campaign span,
  open end = live; a project without a span falls back to `"live"`), `"live"` (from
  the moment the instance was enabled, towards live), `{"t0": T, "t1": null}` ("from …
  until live") or a fixed `{"t0", "t1"}`. The window applies, by the event's **data
  time**, to device- and processor-origin tags and to reading predicates. **User tags
  and targeted tags always fire**: they are the operator's intent, however old the
  time they point at. Adding or enabling an instance never scans history; *Run over
  window…* and **Build report** do, explicitly.
- **The project lens bounds tags.** A run of a project's instance sees only that
  project's tags, by the Events-lens rule (`triggers.in_project`): an unfiled tag
  belongs to every project, a filed one (`projects` or `project:` refs) only to the
  projects it names, and a tag aimed at an instance belongs wherever it runs. The
  runner applies it in the live tag dispatch, in the Build report / *Run over
  window…* replay and in `ctx.tags` / `wait_for_tag`, so a parallel chamber's tags in
  an overlapping span never fire here nor write into this project's report.
- **Build report** needs no special handler: for every enabled instance it replays
  the window through the same trigger logic — matching tags for `on_tag`, the state
  machine over `read_raw` for `on_threshold`, `on_event` over the merged stream — then
  calls `on_span` handlers if any exist, and lists the blocks it wrote, skipped or
  found hand-edited. An instance busy with a live run (a pump-down waiting for hours)
  is listed as *busy* at once instead of queueing the report behind it; the report
  has one overall deadline and can be cancelled, and a scan it gives up on is taken
  out of the queue rather than running later for nobody. A hub gap in the history the
  triggers are replayed over is listed as an *incomplete* row (a warning with the
  resolver's problems), not silently fewer events.
- **Dedupe and the run log.** Each automatic event runs once per instance, keyed by
  `(instance, event id, event time, t_end)` in the per-machine run log. An event
  counts as run when the **latest** run for `(instance, event id)` has that key and
  finished `done`: a *moved* trigger tag therefore re-runs and replaces the same
  block, moving it back re-runs it again (the block never keeps the intermediate
  position), and a `failed`, `cancelled` or `interrupted` run runs again on the next
  firing and on Build report. A deleted trigger tag marks its block and results
  *orphaned* on the card. Targeted tags and *Run again* bypass dedupe. Run states are
  `started → done | failed | cancelled | interrupted`, written atomically under a
  lock. Like `DurableJson`, the run log never writes over a `local.json` it could not
  read: an unreadable or wrongly shaped file is set aside first (`.corrupt-` /
  `.partial-<stamp>`, never overwriting an earlier copy), and when even that fails
  saving stays off for the session. A run cancelled by disable, remove, a project
  switch or app close is `interrupted` (shown on the card, never a silent
  `cancelled`), and at startup every `started` entry becomes `interrupted` and the
  card offers *Run again*. One run per (instance, event) at a time; further firings
  queue and the card says "queued". Triggers matched while an
  instance is disabled are counted ("N skipped while inactive", each with a run
  button), never silently lost — and so are queued firings dropped by a disable:
  every dropped job ends with a `cancelled` outcome (no waiter hangs), a dropped
  manual run keeps the trigger tag it was to create (in the skipped list and in an
  `interrupted` run-log entry) so *Run again* still creates it.

#### Runs

- **Each firing runs in its own daemon thread** (one running per instance, the rest
  queued), with a frozen snapshot taken on the GUI thread at firing time: a copy of the
  trigger tag, the `sink → source key` map, the project's id, path and span, the
  trigger's refs. A route changed mid-run does not change what the run reads; a
  project switch cancels nothing — the run finishes against its own project (paths,
  ids, refs, and the commit through the project's repo, never through "the active
  project"), while trigger *watching* follows the active project. Such a run stays
  reachable after its instance left the armed set: remove and shutdown still cancel
  it, and when the instance comes back (switching back, *Update from library*) new
  firings queue behind it — never a second concurrent run of one instance; queued
  firings of a departing instance are dropped visibly (a `cancelled` outcome). Every wait blocks on
  the run's cancel `Event` (disable, remove, app close); shutdown stops the runner,
  cancels all runs, joins for about two seconds, marks stragglers `interrupted` and
  lets the process exit; bridge calls after shutdown raise `Cancelled`.
- **`wait_until` is a polling cursor in data time, not a subscription.** `deadline =
  after + timeout`, capped at the run window's end (the watch window, the campaign
  `t1` or the *Run over window* `t1`); the walk calls `resolver.read_raw(series,
  cursor, now)` repeatedly, keeps only samples with `t > cursor` (counting equal
  timestamps), sleeps `poll_s` on the cancel event when it has caught up with the
  present, and raises `Timeout` as soon as a sample lies past the deadline or coverage
  ends before it in a closed window. The RAM ring covers the last minutes, so "the
  present" is simply where the ring ends: there is no live/history handover to get
  wrong, and a handler cannot tell a re-run from a live run. It returns `(t, v)`.
  `ctx.value_at(name, t)` is the last ok sample at or before `t`; there is **no
  `ctx.latest`** in the handler API, because it would answer today's value inside a
  replay. Reads use strict tier reads and hand the resolver's `problems` to the run:
  a hub gap makes a run "incomplete data", not a wrong number. Without a durable
  store (`resolver is None`) the cards say "durable store disabled — procedures
  paused" and nothing arms.
- **Units.** Every read (`read`, `query`, `value_at`, `wait_until`, `on_threshold`)
  returns values converted to the sink's declared unit (`units.convert`), so a Pa
  gauge routed into an mbar sink meets an mbar threshold. The live path caches a
  source's unit only once it is known (an empty answer is asked again) and forgets
  the cache on `runner.refresh_units()`, which the host calls when its ports change,
  so live and replay convert alike.
- **Results are tags with deterministic ids.** `ctx.tag(...)` upserts a tag with id
  `uuid5(instance id, event id, key or call index)`, `origin_kind="procedure"` (new
  `TAG_ORIGIN_PROCEDURE` on the wire; not movable), `origin_id=<instance id>`, kind
  `result`, a `payload` of values (strings on the wire), `projects=[project]` and the
  refs copied from the trigger tag (its `project:` / `sample:` refs), falling back to
  the sample whose span covers the event time. A re-run or a retried bridge call
  updates the same tag instead of adding one, so results never pile up. A **timeout or
  a predicate that never held is a result**, not an alarm: a `result` tag with
  severity `warning` (filed under the same deterministic id the handler's own next
  result tag uses, so a later successful re-run replaces it and vice versa), and the
  template receives `ok=False` and renders "not reached within …". Code errors show on the card with the full traceback and leave at most
  one local `procedure-error` tag per instance and failure kind until a run succeeds.
- **Report insertion is by heading with managed blocks.** `ctx.report()` renders the
  Jinja2 template in an `ImmutableSandboxedEnvironment` (a template formats values;
  code belongs in the trusted `.py`, so a pulled `.md` cannot reach Python
  internals) (autoescape off; filters `si(unit)`, `sci`, `duration`; variables =
  the kwargs plus `procedure`, `instance`, `event`, `project`, `ok`) and upserts it
  under the instance's heading of its doc: the heading is matched case-insensitively,
  ignoring leading section numbers and whitespace, first match wins (several matches
  are noted on the card), or given as an explicit anchor; a missing heading is appended
  at the end as `## Heading`; the block goes at the **end of that heading's section**,
  wrapped in `<!-- ferrodac:block id="<instance>:<event>" sha="<rendered text>" -->` …
  `<!-- /ferrodac:block -->`. A re-run replaces its own block; a block whose text no
  longer matches its `sha` was **edited by hand and is left alone** — the card shows
  it with *Replace* / *Keep*, and Build report lists such blocks. Text outside the
  markers is never touched. Repeated measurements (a new trigger tag) add a new block
  below the earlier one. Image links are POSIX-relative to the doc's own folder.
- **The doc write is a GUI-thread service with one writer per path.** With no
  `DocView` open on the file: read, upsert, atomic write, then the boundary commit for
  *that* project. With a view open (the Docs dock or any `DocPanel`): the change is
  applied **inside the editor** — Python asks the view for its current text, upserts,
  and the view applies the result as a minimal-diff Yjs transaction in collaborative
  mode or an editor dispatch plus save in solo mode — so the block rides the CRDT and
  the editor's own save instead of being overwritten by the next keystroke (the two
  new bridge calls, `currentText` and `applyText`, and the rebuilt `dist/` ship with
  this). **The file is written only when no ready view is open on the path**: a
  collaborating view that has not received the room's state answers `currentText` /
  `applyText` with a `{notReady: true}` sentinel (and leaves the ytext alone — its
  empty Y.Doc would otherwise merge a second copy of the document into the CRDT); a
  view that does not answer in time or has no editor is asked again (250 ms apart,
  15 s in all), then the job ends NOT_PLACED. A job whose run gave up (the 30 s
  `ctx.report` deadline, a cancel, shutdown) is dropped before it reads or applies.
  After writing, the service checks the block is present and otherwise marks the
  run "report not placed": the run's result is a *warning* (never a plain "ok")
  whose problems name the doc and heading, in the run log and on the card. A doc
  that ends inside an unclosed code fence (someone mid-typing) is not written into —
  an appended heading would vanish into the fence and every re-run would add
  another — and counts as not placed with that reason. A doc write refused on
  Windows (the file held open) is retried briefly, and so is the plot's
  `os.replace` onto `plot.png`.
- **Plots come from the app's renderer through one FIFO on the GUI thread** that
  recording exports share. `ctx.plot(sinks, t0, t1, title=None, name="plot",
  log_y=None, hlines=(), marks=())` posts a job and waits on an event (cancellable,
  90 s); an omitted `t1` is DATA time — the event's end, else the latest time a
  wait returned, else the run window's end, never the wall clock (a point event
  with none of these raises), so a re-run draws the same chart: the job builds a bare chart panel over the run's captured source keys and
  renders it off-screen with the export DPI; sinks of different physical dimensions
  raise (one chart owns one dimension). `ctx.plot(panel=<id or title>, t0, t1)` renders
  an existing dashboard chart over the window. matplotlib is not a dependency and is
  excluded from the frozen build; a procedure may import it when installed (running
  from source) and hand `ctx.save(name, png_bytes)` the result. Assets are keyed by
  block — `reports/procedures/<instance>/<event id>/` — and overwritten on re-run, so
  re-runs do not grow the repository.
- **Execution:** user code is exec'd like a Python device (fresh namespace, full
  builtins, no sandbox). Predicates run on the runner thread; the runner takes
  readings from a lossless worker-lane engine subscription filtered to routed keys
  (never from the pipeline bus) and tags as copies queued from the GUI thread
  (`tag_changed` / `tag_removed`, plus hub arrivals), keeps its own tag index for
  `ctx.tags` / `wait_for_tag`, and never iterates GUI-owned containers from a worker.
  GUI-side services (tag upsert, plot render, doc write, commit scheduling) are
  reached through the GUI bridge; everything else is Qt-free and unit-tested with
  fakes.

#### The ctx API (the contract handlers program against)

`ctx.params` · `ctx.instance` (`id, name, template`) · `ctx.project` (`id, name,
path, span`) · `ctx.event` · `ctx.run_dir` · `ctx.sink(name) -> SinkHandle|None`
(`.key .name .unit .routed`) · `ctx.read(name, t0, t1) -> (t, v)` · `ctx.query(name,
t0, t1, max_points=2000)` · `ctx.value_at(name, t) -> (t, v)|None` ·
`ctx.wait_until(name, pred, after=None, timeout=None, poll_s=1.0) -> (t, v)` (raises
`Timeout`, `Cancelled`) · `ctx.wait_for_tag(kind, after=None, timeout=None) ->
Marker` (data-time deadline, same rules) · `ctx.tags(kind=None, t0=None, t1=None)` ·
`ctx.tag(t, label, kind="result", comment="", severity="info", t_end=None,
payload=None, key=None) -> id` · `ctx.plot(...) -> relpath` · `ctx.save(name, data) ->
relpath` · `ctx.report(template=None, text=None, heading=None, doc=None, **values) ->
snippet` · `ctx.log(msg)` · `ctx.status(msg)` (shown on the card) · `ctx.cancelled` /
`ctx.check()`. Events: `TagEvent(tag, local, targeted)`, `ThresholdEvent(sink, key,
t_cross, value)`, `ReadingEvent(sink, key, t, value)` (predicates only), `SpanEvent(t0,
t1)`. The Qt-free core is `ferrodac/procedures/` (contract + decorators + `ast`
metadata, loader with precedence and trust, `docsection` upsert, templates, triggers,
runner, context); the app adapts it through an injected services object.

#### The UI

- A **Procedures dock** (its own category, like Events) with one card per instance:
  name, template id and source file, an **active switch** ("runs on this machine"), a
  **routed badge** ("3/3 routed", amber when a required sink is open or bound to a
  derived source; hovering lists every sink with the source it is matched to), a
  **trigger state** light (disabled · unrouted · armed · firing · running with status
  text · queued · last result ok / warning / error with time · interrupted · outside
  watch window · N skipped while inactive · block edited by hand), ▶ *Run at…* / *Run
  over window…* / *Run again*, ⚙ name, params, heading, doc, watch window, ✕ remove.
  *Run at…* / *Run over window…* are greyed while a required sink is unrouted (the
  host's `_check_runnable` refuses every run path for the same reason, before it asks
  about trust); *Trust…* appears while the light says "not trusted" and re-arms the
  instance once trusted; *Run over window…* waits for its run off the GUI thread and
  lists the outcomes; ⚙ params keep their declared type (bool / int / float with
  simple arithmetic / str, validated before OK).
  ＋ *Add procedure…* opens the template list (project / library / built-in, with
  docstrings; *Import file…*; *Open folder*). The dock carries **Build report**,
  which waits off the GUI thread in a cancellable task (short slices, also ended by
  the host's shutdown, so a close never leaves a worker blocked; the button reads
  *Cancel report* meanwhile). Every outcome the runner returns is listed with its
  status, result, block action and problems.
  Procedure sinks do not appear as generic cards in the Sinks dock.
- The **chart right-click menu** (a submenu added to the pyqtgraph ViewBox menu,
  the cursor time taken from the click) gets *Procedures ▸*; the Timeline and the
  waterfall do not in this step. Since 2026-12-07 (a user request after v1.2.0)
  the same menu is headed by **Add tag at <time>…**: the toolbar's tag dialog,
  the tag placed at the clicked time instead of "now" (`Dashboard.set_tag_handler`
  wires the app's dialog into every chart and waterfall — `_TagMenuEntry`, the y
  under the cursor on a waterfall; off-screen copies stay unwired). The Timeline's
  ribbon and previews (ViewBox menu off) offer the same entry on a right-click,
  and an event card's menu offers it at that event's time (the dock's background:
  a tag stamped now).
- The navigator shows a *Procedures* section under the active project; opening a
  procedure uses the editor command, else a plain text editor (Notepad on Windows,
  `$VISUAL`/`$EDITOR`/`xdg-open`), else reveals its folder — a `.py` is never handed
  to the OS "open" verb, which on Windows runs it outside the trust gate.
- Control surface (scope `admin` for anything that runs code): `procedure.templates`,
  `procedure.list` (with each sink's key, label, unit and bound source),
  `procedure.add`, `procedure.remove`, `procedure.enable`, `procedure.run {id, t |
  t0,t1}` (queues and returns `{run_id}` at once), `procedure.status`; `tag.add` gains
  `kind`, `severity`, `t_end`, `payload` and `refs`. Every card action has a verb
  too: `procedure.configure` (⚙), `procedure.run_again`, `procedure.resolve_block`,
  `procedure.trust`, `procedure.import`, `procedure.library_diff` (read) and
  `procedure.update_from_library` (destructive). `procedure.wait {run_id}` (read)
  and `procedure.build_report {t0?, t1?}` WAIT on the caller's thread, never the
  GUI's (their GUI-confined reads hop over; `runner.build_report`'s one deadline
  and `busy` / `timeout` outcomes apply); `procedure.runs` (read) lists the run log.
  `doc.upsert_block` (scope control) places a managed block through the host's doc
  write (it applies inside an open editor). `tag.list` takes `kind`, `t0`/`t1`,
  `ref`, `project`, `include_deleted` filters (none = the whole catalog as before);
  `sample.current` takes a data time `t`.

#### Not in this step

A declarative procedure language, operator prompts and verdicts (§18.1 proper), a
sandbox or remote execution, a Python CRDT client, hub-arrived tags as automatic
triggers (local tags only; a tag from another machine is run by hand), a merged
cross-machine run log (results merge as tags; the log stays per machine), and
procedure sinks fed by processor outputs.

## 19. Units & uncertainty (recorded 2026-06-24)

### 19.0 First-class supersession & build plan (2026-07-04) — IN PROGRESS

> **Revisited with the user and upgraded to FIRST-CLASS.** The original capture below
> (§19.1–19.6, 2026-06-24) framed units/uncertainty as *opt-in edge/metadata* concerns.
> That framing is **superseded**: units & uncertainty are now **intrinsic, mandatory,
> enforced** properties of every value. The key reframe: **"first-class" is about the
> CONTRACT being mandatory & enforced, NOT about a heavy per-sample representation** —
> units/σ are per-*channel* (a gauge is always mbar; its σ is a *model* = f(value)), so
> first-class guarantees are affordable while the wire/store stay plain `float64`. Most
> of the original analysis (cost tables §19.2, the propagation toggle §19.3, the fit
> statistics §19.4) still holds and is reused; the deltas are below.

**Locked decisions (deltas from the original capture):**

- **Units are mandatory & validated**, not opt-in. `pint` is the authority (see
  `core/units.py` — a *thin edge adapter*: one shared registry + normalisation of the
  messy strings we already carry (`°C`, `% RH`, `a.u.`) + `validate/canonical/
  compatible/convert` wrappers; **no dimensional arithmetic written by hand**). Store &
  wire unchanged; a `Quantity` materialises only at edges.
- **Processors are barely affected:** the framework carries the unit through by
  **default** (out-unit = in-unit); only dimension-changing processors (ratio →
  dimensionless, integral → ×time, derivative → ÷time) declare `units_out()`.
- **Charts hold ONE physical dimension (revised 2026-07-06, Option B — docs/AXIS-DECISION).**
  The original per-dimension multi-viewbox design (a right-side axis per extra dimension,
  linked `ViewBox`es) regressed 3× on lifecycle transitions and fights pyqtgraph (0.14 has no
  built-in multi-axis). Now a chart adopts the dimension of its first real-unit source;
  same-dimension sources share the axis WITH conversion (mbar+Torr, K+°C); a dimensionally-
  incompatible source is **REFUSED** at routing (the chart mirrors its unit onto its SinkPort so
  the route menu greys it out) and **migrated to a sibling chart** so nothing is silently
  dropped. Single-pane cross-dimension dual-Y is the one feature traded away, for a
  correct-by-construction model.
- **Uncertainty is a derived LENS, not a streamed channel.** *Streaming σ was costed and
  rejected as the default:* 2× storage forever + redundant for the model case + it STILL
  needs the on-demand exact engine for correlations → worst of both. Instead **σ is
  reconstructed over a BOUNDED WINDOW on demand** from raw floats + the declared model —
  never a second data stream, never stored on the hot path, never computed over full
  history. A stored σ-array exists **only** for instruments that genuinely *measure* one
  (that mechanism must exist regardless, so build it — just don't default to it).
- **Time-resolved σ rides the existing config-epoch / device-provenance change-log.**
  The Keithley range-dependent-accuracy case (`σ = f(value, range(t))`) needs no new
  time-series: the driver calls `set_uncertainty(model)` in the range-change handler it
  already has → versioned + point-in-time-resolved by machinery that exists; the engine
  segments the window by epoch and applies the right model per segment. A
  `systematic_continuity` flag on a config edit tells the ufloat path whether a
  systematic persists across the seam.
- **Two compute modes stand** (§19.3): analytic scalar-σ live (cheap, independent-inputs)
  + exact `ufloat`/`unumpy` recompute on-demand over the window (correlation-correct;
  stateful chains fall back with a notice). Random/systematic split travels from source.
- **Surfaces:** CSV gains GUM `u(x)` companion columns (k=1 default; split-cols option),
  the bundle manifest carries model/split/k/epochs; charts get shaded bands + a toggle
  (off / analytic-live / exact-on-demand via the TaskRunner + status chip), a k-factor,
  and GUM sig-fig readouts.

**Phased plan (each phase CI-green & independently shippable):**

| Phase | Deliverable | Status |
|---|---|---|
| **U1** | `core/units.py` unit authority (thin pint adapter) + tests | **DONE** (28 tests) |
| **U2** | dimensional routing + charts multi-axis + processor `units_out()` | **DONE** |
| **X1** | `core/uncertainty.py` model types `Abs/Rel/FloorRel/Measured/Spec(random,systematic)` | **DONE** |
| **X2** | `Source(uncertainty=…)` + `set_uncertainty` provenance time-resolution + real drivers | **DONE** (a/b) |
| **X3** | `store/uncertainty.py` windowed reconstruction engine (adversarially hardened) | **DONE** |
| **X3b** | processor-CREATED σ rides INLINE (`Reading.sigma`, `_sigma`, CurveBuffer σ lane) → gas-fit bands | **DONE** (plumbing) |
| **X4** | surfaces — chart bands/toggle + GUM `u(x)` CSV columns + manifest | **DONE** (a/b) |
| **R** | resume the paused refactor (remove dead `DataflowGraph`; remaining glue-layer) | **DONE** (graph removed — see §4.1 note) |

Pressure-test cases for the engine: **gauge** (static model), **Keithley** (epoch model +
random/systematic split), **ratio of two channels** (the correlation case where scalar-σ
over-estimates and the ufloat path earns its keep).

### 19.7 Deconvolution σ (2026-07-04) — reviewed, rebuilt, adversarially verified

X3b surfaces the RGA gas-deconvolution's fit uncertainty as a chart band. An empirical
review found the **core fit sound** but the original bootstrap `sd` uncalibrated (frozen
`0±0` on stick spectra; boundary-folding phantoms, e.g. absent CO₂ → "137±47"). It was
**rebuilt in two rounds** — the planned refactor, then fixes for what a 42-agent
adversarial-verification workflow (4 empirical lenses × 2-skeptic verification) proved
was still wrong. All regression-pinned in `tests/test_deconvolve_sigma.py`.

**The error model as built (`analysis/deconvolve.py`):**
- **Value = the deterministic unperturbed NNLS fit** (identical to `deconvolve`); the
  bootstrap only sizes the error — an MC median flickers and biases up at the `x≥0` bound.
- **Error = asymmetric `(σ_lo, σ_hi)`** from the 16/84th bootstrap percentiles around the
  value, clamped so `value − σ_lo ≥ 0` (the bound folds the distribution; a symmetric ±σ
  dips below the physical floor and understates the upside). The inline-σ plumbing
  (`Reading.sigma`, `CurveBuffer`, chart bands, composition bars) carries the pair
  end-to-end; symmetric sources emit equal halves, so device-model bands are unchanged.
- **Noise floor is always positive & credible** when there is signal: MAD → sub-median
  std → `max·10⁻³` dynamic-range floor, with estimates `< max·10⁻⁹` rejected as float-ULP
  artifacts (a quantized flat baseline made `np.std` return ~10⁻²⁷ "noise").
- **Base-peak gate:** a gas enters the fit only if its strongest in-range fragment beat
  the noise cut — quantifying a gas from minor fragments alone was the phantom mechanism.
  A gated gas reports a one-sided **upper limit `(0, (b_base + cut)/frac)`** — the
  *observed* base intensity plus the cut (a noise-only limit *excluded* the truth in 100 %
  of frames where a just-above-limit gas fluctuated below the cut). No in-range fragment →
  `(nan, nan)`: no information.
- **No-signal spectra** (all-zero, or negative baseline clipped away) → **every** gas
  `(nan, nan)`, never a certain `0±0`. Likewise the old "keep the strongest mass anyway"
  fallback is gone — pure noise used to get a manufactured detection of its largest
  excursion; now nothing beats the cut ⇒ all gases gated to their limits.
- **Sparsity honesty:** a gas the *sparsity heuristic* pruned (not noise!) keeps its
  pre-pruning fitted support as the upper limit — "He < noise-limit" while a 70σ He peak
  sat in the scan was off by 35×.
- **Fine grids:** per-mass windows are half-open (a boundary sample belonged to two
  masses) and the keep-cut carries a look-elsewhere correction `+√(2 ln n_win)·σ` (the
  window max of 32 noise samples beats a bare 2σ cut structurally — pure noise yielded
  5-7 "present" gases).
- `rsf ≤ 0` guarded; the GUI passes a fixed seed (no frame-to-frame band flicker).

**Rendering fixes (panels.py):** the log-axis band clamps its folded lower edge to a
positive floor instead of NaN (NaN-ing one curve desynchronised `FillBetweenItem`'s
subpath pairing — the band vanished or bridged gaps, in the *default* chart mode); σ-gaps
break both band curves at the same samples; k=2 cannot scale a folded band below 0 on a
linear axis; the composition bars redraw from the derived readings (value + inline σ
travel together, race-free) instead of reading analyzer attributes one offloaded scan
behind.

**Known model limits (verified, deliberately NOT auto-mitigated — they need a scientific
prior or better extraction, physicist's call):**
1. **Covered base peak:** the gate can't tell WHOSE signal sits at a gas's base mass.
   Absent CO under strong N₂ is admitted via 28, and an 8σ artifact blip at the shared
   minor mass 12 then fits as CO ≈ 57 ± 11 (~5σ). Statistically the data *do* support
   that (nothing distinguishes "CO" from "artifact at 12"); candidate mitigations: a
   per-gas *single-line-support* flag (leave-one-mass-out collapse test), or capping a
   gas by its base-peak *surplus* after other actives.
2. **Truncated scan range:** with the base peak unscanned the gate falls back to the
   strongest in-range fragment, which a covering gas may own (CO₂-under-N₂ at m/z 28
   flickers 0↔100 with the band just touching zero; the degeneracy flag fires
   inconsistently).
3. **Overlapping analog peaks:** window statistics cannot attribute Gaussian shoulders
   (fwhm ≳ 0.8 amu at unit spacing); a real fix is peak-shape-aware extraction (fit the
   known line shape per unit mass) — a future phase.
The unresolvable-pair flag (bootstrap anti-correlation) remains the honest indicator for
1-2 but is not a per-frame guarantee.

---

> **[Original capture, 2026-06-24 — retained for reference; see §19.0 for what changed.]**
> How ferroDAC should treat
> *physical units* and *measurement uncertainty* as first-class properties of a
> value, **without taxing the streaming hot path (§11) or every plugin author
> (§15).** Core thesis: **units and uncertainty are edge / on-demand concerns, not
> hot-path ones.** Values stay plain `float64` on the wire (§6); semantics attach as
> *metadata* + an *opt-in compute mode*. Units and uncertainty are **independent
> decisions** — units are the lighter, do-first track; uncertainty the deeper one.

### 19.1 Units

- **Standard:** `pint` is the de-facto Python units library (registry, dimensional
  algebra, **affine temperature** done right — °C↔K needs an *offset*, not a scale).
  Alternatives: `unyt` (numpy-subclass arrays, faster), `astropy.units` (heavy).
  `pint`/`uncertainties` are apt-packaged (`python3-pint`, `python3-uncertainties`)
  and pure-Python, so the dev-box pip block and the PyInstaller Windows build cope.
- **Architecture = adopt pint as the unit AUTHORITY, keep values as plain floats +
  a canonical unit string on the wire; materialise a `Quantity` only at the EDGES** —
  display conversion, export, and dimensional checks when routing to an axis. Zero
  hot-path cost; **no change to `Reading`/Zarr/proto schema** — the unit string just
  becomes *validated against the registry* instead of free text.
- **New capabilities:** a core **unit registry** (Qt-free); routing/patch-bay gains
  **dimensional compatibility** (don't let mbar & Pa share a Y axis — extend the
  dtype-compat already in `compatible_sinks`); charts gain **"show in <unit>"**;
  processors **transform units on their output ports** (ratio → dimensionless,
  integral → ×x-unit). Today units are bare descriptive strings (`Source.unit`,
  `Trace.x/y_unit`, CSV `name [unit]`, proto `SourcePort.unit`) with **zero**
  conversion anywhere — the only "unit logic" is two label tables (TPG
  `{0:mbar,1:Torr,2:Pa}`, Shelly `°C` / `% RH`).

### 19.2 Uncertainty — the data model

Measured cost (`uncertainties` 3.2.3), the decision driver:

| representation | bytes/value | vs `float64` |
|---|---|---|
| plain `float64` | 8 | 1× |
| **value + σ side-channel** (2× `float64`) | **16** | **2×** |
| live `ufloat` object | 104–112 | ~14× |
| scalar `a*2+1` (1e6×) | 10 ms → **1700 ms** | **167× slower** |

Plus: a *derived* `ufloat` stores **one derivative per independent input** it
depends on → **O(N) graph growth** (measured 1 → 1000 entries) — the price of its
correlation tracking, and why it can't reduce over big arrays cheaply.

**Decisions:**
- **σ rides as a 2× parallel channel — OR is reconstructed from a model.** Most
  device specs *are* a model (`±abs`, `±rel %`, `floor + rel`) → σ is a **function
  of the value**, rebuildable at compute time with **no stored σ and no schema
  change**. Store a per-sample σ array only for instruments that genuinely *measure*
  one.
- **Split random vs systematic at the source** (§19.4). Random enters propagation; a
  systematic (calibration) is *correlated across all points* and is propagated
  *separately*. The tag must travel from the source or it's lost.
- **σ is declared at the leaves** (device-spec accuracy). Natural home: the device
  config GUI + provenance record (§5). Without it, propagation is just 0.

### 19.3 Propagation = one mechanism + a method×when toggle (NOT live-vs-replay)

The realisation that collapses the architecture: there is **one** propagation
mechanism — box the value as `ufloat`/`unumpy` and let it flow through the **same
`process()` graph** that already runs live *and* on replay (§7.4). "Live" vs
"on-demand" is **only when you pay**, not two architectures — so the engine just
gains an **element-type toggle** (float ↔ ufloat), not a new engine. The real design
space is two axes:

| | cheap: scalar-σ, analytic (2×, O(1)) | correct: full `ufloat` graph (14× / 167×) |
|---|---|---|
| **live** | instant bands; *assumes independent inputs* | OK for stateless; graph-grows for stateful |
| **on-demand** (loaded window) | — | correlation-correct, bounded cost |

- **Scalar-σ analytic** (each processor propagates its own op with numpy) is **2×
  storage + ~2× compute**, the *same* first-order accuracy class as the package, and
  **correct whenever inputs are independent** — the normal DAQ case (different
  sensors, independent noise). It only errs when two channels share an upstream
  source (`x−x`, `a/a`, a ratio against a shared calibration): it then
  *over*estimates, treating them as independent.
- **Full `ufloat` graph** re-runs the actual chain, so it tracks correlations
  automatically and gets shared-source cases *exactly right* — at 14×/167× and,
  critically, **unbounded graph growth through stateful/accumulating processors** (a
  live integrator's output depends on every past sample → O(t) memory). Hence the
  full graph belongs **on-demand over a bounded window**; stateless/point-wise use is
  fine live.
- **Default:** *cheap scalar-σ available live for instant bands; full-`ufloat`
  recompute on-demand for publication-grade, correlation-correct numbers.* Same data
  model underneath.
- **Processor ladder (§15):** pure-arithmetic processors propagate **for free**
  (operator overloading flows `ufloat` straight through); np-ufunc/linalg processors
  need a uncertainty-aware math facade or an analytic `propagate()` hook; unsupported
  processors output σ = **unknown** (never silently wrong / zero).

### 19.4 The statistics it must get right (fits)

ferroDAC already fits (gas deconvolution, §15), so this is concrete, not abstract:
- **Random** per-point σ → goes **into** the fit as weights; the parameter
  **covariance IS the propagated measurement uncertainty** (not a separate "σ on σ").
  `curve_fit(..., absolute_sigma=True)`.
- Unweighted / `absolute_sigma=False` (scipy default) → the fit **estimates the noise
  from residual scatter** (`σ̂² = χ²/(N−p)`); valid for a correct model +
  homoscedastic noise. (This is what most undergrad "statistical analysis" silently
  does.)
- **Reduced χ² is the consistency bridge:** ≈1 → your σ explain the scatter; ≫1 →
  model wrong or σ underestimated (and `absolute_sigma=True` would give *too-small*
  errors); ≪1 → σ overestimated. **Report it.**
- **Systematic** uncertainty is correlated across points → **not** a per-point
  weight; propagate separately and quote `value ± stat ± syst`. This is the *only*
  legitimate "two uncertainties," and it lives *outside* the χ².

### 19.5 Component capability map

Where the work lands (hot-path change vs *recompute/display only*):

- **Drivers / Source (§5, §6):** declare the σ-model + random/systematic tag (metadata).
- **Reading (§6):** unchanged unless a device *measures* per-sample σ (optional field).
- **Store / provenance (§7, §8):** persist σ-model + unit; a σ array only for measured σ.
- **Routing / patch-bay:** σ transparent (follows existing routes); **units** add axis dimensional-compat.
- **Processors (§15):** accept `ufloat` in `process()`; declare support level; transform output units. *Recompute.*
- **Engine:** an **element-type toggle** (float ↔ ufloat) — not a new engine.
- **Charts (§14):** bands / error bars / `value ± σ`; **units** add convert + mixed-axis guard. *Display.*
- **Export (§7.2):** `name_sigma [unit]` columns from the compute pass.
- **Hub / proto (§12):** carry σ-model + unit metadata; recompute stays client-side.
- **Plugin SDK (§15):** expose the uncertainty type, math facade, `propagate()` hook, registry; bump `API_VERSION`.
- **Control surface:** the **compute toggle** (scope?), band show/hide, and the trust-device-σ-vs-residuals choice (§19.4).

### 19.6 Open decisions — RESOLVED in §19.0 (2026-07-04)

1. **σ stored per-sample vs reconstructed from a model** → **reconstructed from a model**
   (the derived-lens); stored σ-array only for genuinely *measured* σ.
2. **Toggle scope** → per-chart, three states (off / analytic-live / exact-on-demand).
3. **Random/systematic first-class from v1** → **yes**, `Spec(random, systematic)` from X1.
4. **Processor default contract** → **out-unit = in-unit by default**; framework
   propagates σ for arithmetic; optional analytic `propagate()` hook otherwise;
   σ = unknown fallback (never silently wrong).
5. **Sequencing** → units first (Track A, U1–U2), then uncertainty (Track B, X1–X4).

**Bottom line (superseded by §19.0):** the original framing was *metadata + an opt-in
compute mode*. The build makes both **first-class and mandatory** while keeping the same
cheap mechanics — values still stay `float64` on the wire, σ is still a model reconstructed
on-demand, the heavy `uncertainties` machinery is still bounded to on-demand windows. What
changed is that units/σ are now *enforced everywhere* (not opt-in), and the framework —
not the component author — absorbs the complexity.

## 20. Local-first archival & storage backends (recorded 2026-06-26)

> **Partly building — the local zip first.** How ferroDAC keeps the **"always usable
> in N years"** guarantee (the local-first North Star, §2) once projects and provenance
> can live on a hub/server. Core thesis: **split storage by who OWNS the data** — the
> tool owns the *structured truth* (records, identity, measurements); a *file cloud*
> owns *human-curated files*. "**Use a file cloud, don't build one**" (the §8.1 hub-
> projects guardrail). And archival is a **replica + freeze** problem, **not** a merge
> problem.

### 20.1 The principle

> **Amended by §23.0 (2026-12-15):** the third bullet becomes "the one channel that owns a datum resolves its conflicts": git resolves definitions with the typed merge, and for documents it defers to the room.

- A complete, openable **local copy must survive the hub/server dying.**
- **Separate ARCHIVAL from EDITING.** Conflicts come *only* from editing a copy;
  archival needs a *replica*, which is conflict-free. Do **not** solve archival with
  bidirectional merge.
- Conflicts are already handled at the **sync-channel layer** — Yjs CRDT for docs,
  LWW for records (§7.3/§8.1). Never re-solve them at the git/file layer (ugly merge
  markers in an ELN; duplicated logic).

### 20.2 Project local backup = a client-side ZIP  *(building first)*

- The client writes a **single `.zip`** of the project's **metadata** (docs / layouts /
  records / tags / bookmarks — text, small; **NOT** measurements, which sync separately,
  §12.1) to a **user-chosen path** (local folder, a Nextcloud-synced folder, USB…). The
  tool doesn't care where it lands; if the user points it at a synced folder they get
  off-site copies for free, but that's their choice, not a dependency.
- **Format:** readable files (markdown/json) **+ an invisible `history.bundle`** (a
  `git bundle` = the whole repo + history in one file). A regular user sees a zip of
  readable files; recovery / full history is `git clone history.bundle` performed *by
  the app* — **zero git literacy required.** A plain "latest-snapshot-only" zip is the
  fallback when history isn't wanted.
- **Read-only by FORMAT, not policy.** To edit it you'd extract → edit → re-zip, and it
  isn't wired back anywhere — *obviously futile*. That's the strong-but-not-impossible
  barrier we wanted; everyone understands a zip is a sealed snapshot, not a workspace.
  No "normal-looking folder that's secretly locked," and **no dependency on any external
  ACL / read-only share** to enforce it — the container is the enforcement.
- **Personal, not canonical:** each client writes its own; one path per machine (else
  last-writer-wins, low stakes). A *shared* canonical archive, if ever wanted, is a
  separate later concern.
- Cheap to regenerate (metadata-only → KB–MB), atomic `tmp`→`replace`, on a debounced
  trigger (cadence TBD: on disconnect / a timer / on-change).

### 20.3 Storage split by data nature

> **Amended by §23.0 (2026-12-15):** tool-owned truth splits into store event logs (events, facts) and git definitions; human-curated instrument files move to the Lab repository.

- **Tool-owned structured truth** — device identity + provenance change-log, tags /
  records, measurements (Zarr): **hub + Zarr**, via the sync channels. Atomic, conflict-
  policied, never hand-edited. **Never a shared editable folder** (write races, no
  atomicity, davfs caching surprises).
- **Human-curated files** — cal-cert PDFs, manuals, rig photos: **a file cloud
  (Nextcloud).** Editing *is* the feature. A hub record **references** the file
  (path/URL); it does **not** copy it into Zarr.

### 20.4 Instruments folder = Nextcloud as the authoritative FILE backend

> **Superseded by §23.2.2 (2026-12-15):** the Lab repository's `instruments/` folder (git, versioned) replaces the Nextcloud instruments folder.

- A Nextcloud folder tree is the **authoritative source** for instrument documents.
  Humans add/remove/edit via Nextcloud (familiar); the server **observes** and reflects
  into device records. **One-directional** (Nextcloud → server) ⇒ no merge problem.
- **Folder → device mapping:** a per-folder **`instrument.json`** manifest declares the
  serial/id (humans name folders freely; binding stays unambiguous). The server stubs
  the folder on a device's first-seen.
- **One writer per file:** the server *observes*; anything it must write (skeleton, an
  auto index) goes under its **own** path (`/_auto/…`), never co-editing human files →
  races impossible.
- **Change detection is EVENTUAL** — poll the folder/API (no reliable inotify over
  WebDAV). Fine for documents.
- **Server reach:** prefer the **Nextcloud API** (atomic) for writes; a **WebDAV/davfs
  mount** is fine for a quick read/watch prototype but flaky — never the transactional
  path.
- **Auth:** Nextcloud OIDC governs who may drop; the server uses a service account.

### 20.5 The archival-integrity rule (load-bearing) — live vs frozen

> **Amended by §23.2.6 (2026-12-15):** the store records path + sha256 + Lab commit; git history is the freeze (the Lab history is never rewritten); exports still copy the bytes.

A mutable authoritative folder is great for *current* truth but **breaks archival**:
delete/replace a cert next year and every past measurement that referenced it dangles.
Resolve it with the **same live-vs-frozen pattern as device metadata** (§19.5 / the
provenance change-log):
- the Nextcloud folder = the **current, editable** truth (links resolve live);
- **at record time, FREEZE the referenced documents (the bytes + a hash) into the
  durable store**, alongside the data.

So the cert that was valid when the data was taken **travels with the data** and
survives folder-tidying years later. Without this, "authoritative mutable folder" and
"always usable in N years" directly contradict.

### 20.6 Cross-cutting

- **Pluggable backend** (echo §8.2): `local-folder | git-remote | nextcloud-webdav` —
  Nextcloud is **one** option, never a hard dependency; a plain local folder must work.
- **Provenance = a structured record (hub) + referenced docs (file backend) + frozen
  copies (durable store)** — three tiers, one resolver view.

**Bottom line:** archival is a **replica + freeze** problem, not a merge problem. Split
storage by ownership — structured truth in the hub/Zarr; human files in a file cloud you
*use* rather than rebuild; reference-live + freeze-at-record-time for integrity. The
project local backup ships first as a **client-side zip** (readable files + an invisible
history bundle), read-only purely by virtue of being a zip.

## 21. Execution model — thread affinity as a platform contract (recorded 2026-07-04)

The 2026-07 audit's core finding: the data model was right but **no contract said where
code runs**, so the whole data plane (zarr writes, O(N) rollups, protobuf conversion,
processors, chart ingest) executed on the GUI thread. §21 makes thread placement a
platform-owned, SDK-publishable contract. Design chosen by a three-way panel
(minimal-diff / contract-first / robustness-first) + grafts; every element has a
day-one in-repo consumer.

### 21.1 Invariants (normative)

- **I-1 Qt finalization.** `gc` is disabled process-wide and collected from a
  GUI-thread QTimer (`diagnostics.install_gui_thread_gc` — the segfault fix; never
  remove). Therefore QObjects are created, used, and destroyed on the GUI thread
  ONLY. Code on any worker lane, in processors, or in task fns must not construct,
  call, or hold the last reference to a QObject. Cross-thread effects go through Qt
  signals connected with explicit `Qt.QueuedConnection` (the hubclient discipline).
  The diagnostics Qt-message handler is the runtime tripwire.
- **I-2 Durable writer QoS.** StoreWriter delivery is lossless and per-source ordered;
  crash loss stays bounded by its ~2 s flush cadence. Display sinks are lossy by design.
- **I-3 Qt-free core.** `core/bus.py` and `store/replay.py` stay importable and
  drivable without Qt (server, selftests). Worker lanes are plain `threading.Thread`s.
- **I-4 SDK additive-only.** `Processor.process` / `Widget.feed` signatures never
  change; their execution THREAD is documented with a default and an opt-out.

### 21.2 Bus lanes (implemented)

`Bus.subscribe(sink, thread="inline"|"worker", mode="lossless"|"conflate", name=...)`
returns a callable `Subscription` (back-compat: calling it unsubscribes).

- `inline` (default — every pre-§21 subscriber unchanged): the sink runs during
  `drain()` on whatever thread pumps the bus. In the live app that is the GUI thread —
  the only lane that may touch Qt.
- `worker`: the Bus creates a dedicated pump — ONE plain thread **per worker sink**
  (`fd-bus-<name>`), so a blocked/slow sink (e.g. a third-party plugin) can only stall
  itself, never the store writer. `drain()` just enqueues the batch per lane (O(1))
  and never waits on workers.
- Modes: `lossless` = unbounded FIFO, never drops, backlog logged past a high-water
  mark, fully delivered on close (the writer). `conflate` = backlog beyond 8 batches
  is merged in order; beyond a reading cap the oldest are dropped and counted (agent
  feed, processors — the live view is lossy by design).
- Ordering: per sink, batches arrive in drain order, publish order within a batch →
  per-source order holds for every sink. No cross-lane ordering (the writer may lag
  the chart) — that relaxation is what buys isolation.
- `drain(max_batch)` caps a post-stall catch-up batch (the audit's death-spiral
  amplifier); the remainder stays queued for the next tick. Delay, never loss.
- Memory model: every cross-thread handoff is a lock/Condition pair or a queued Qt
  signal — each establishes happens-before. ZarrStore serializes all access behind an
  internal RLock (single writer + serialized readers; chosen over a store thread by
  all three panel designs); HistoryBuffer has its own lock; `Resolver.tiers` is
  rebound atomically and readers bind it locally. Residual (documented): a long raw
  read holds the store lock and can delay a flush by its duration — off-GUI, so never
  a freeze; Tier-1 chunking shrinks it.
- Shutdown: `Subscription.close(timeout)` delivers a lossless backlog then joins its
  own pump — so `StoreWriter.stop()` is self-sufficient and closeEvent order is
  forgiving. `Engine.shutdown()` stops the timer, stops devices, drains once, then
  `bus.close()`.
- Observability (Tier-0 deliverable, not an afterthought): pumps warn on backlog
  high-water; `bus.stats()`/`engine.stats()` expose depths/drops/errors/drain-ms;
  `diagnostics.install_gui_watchdog()` logs any GUI stall > threshold WITH the main
  thread's stack — the audit's months-invisible costs become log lines.

### 21.3 Async reads + tasks (implemented; §21.4 records the selection rule)

> NOTE (2026-07-18): TaskRunner shipped as a QObject in `ui/tasks.py` — the
> "Qt-free core/tasks.py + thin ui/taskui.py" split described below was not
> performed (the doc and code disagreed; the audit flagged it). The Qt-free-core
> intent stands as a future refactor; until then `ui/tasks.py` IS the runner.

- **ReadService** (Qt-free, `store/asyncread.py`): ALL UI-initiated resolver reads run
  on a small dedicated pool (2 threads, so a 4 s hub-RPC timeout can't starve local
  reads); results marshal to the GUI via one `GuiBridge` QObject (QueuedConnection);
  key-based coalescing/supersession (a newer Timeline tick obsoletes the in-flight
  query for the same series); a ~2 s coverage TTL cache; `sync()` accessor for task
  threads. The tier protocol itself stays synchronous.
- **TaskRunner** (Qt-free `core/tasks.py` + thin `ui/taskui.py`): every user-triggered
  wait runs as a task with what/why/progress/ETA/cancel; status-bar chip immediately,
  non-modal escalation after ~1.5 s; reentrancy via keys (park/scrub = supersede,
  duplicate export = reject); exit-while-busy shows a Wait/Cancel gate. No
  `processEvents` anywhere. First consumers: park/scrub re-stream (with a GUI-paced
  chunk pump + a generation counter so a superseded re-stream can never smear stale
  readings into a newer view) and stop-recording/crash-recovery CSV export.
- **Processors** run OFF the GUI thread while live (DONE): `Dashboard._run_processors`
  offloads `process()` to a worker pool with at-most-one-in-flight per processor
  (conflate — the latest input wins, so a slow analysis like the gas Monte-Carlo can
  never freeze acquisition); results marshal back via a `_derived` QueuedConnection
  signal where the derived reading is published + control-routed (that reaches
  `manager.write` → QThreads → must be the GUI thread). During a PARKED re-stream they
  run inline (so a replayed slice's derived outputs stay complete/ordered), and a
  processor may force inline with `requires_gui = True`. Scalars/bools dispatch to
  processors too now (a float/bool processor is a first-class plugin), not only traces.
- **The SDK contract is published** (DONE): `ferrodac.plugin` (API_VERSION 2, additive;
  `manifest.is_compatible` = `api <= host`) exports the full driver vocabulary
  (`BaseDevice`, `Source`, `Sink`, `SinkKind`, `Param`, `Option`, `Interface`,
  `Modality`, `RateControl`, `RateMode`, `Status`, `DeviceDescriptor`) so a third-party
  driver never reaches into `ferrodac.core`, plus the threading model in the module
  docstring: `Widget.feed` guaranteed GUI; `Processor.process` default worker with the
  `requires_gui` opt-out; driver `_read`/`_connect`/`_write` on the device's own
  threads. All Qt-free imports so a driver/processor-only plugin stays Qt-free.

### 21.4 Choosing the tool (normative — added after the 2026-07-17 concurrency audit)

New concurrent work picks the FIRST matching mechanism — never a bare thread at a
call site:

- a **continuous stream of readings** → a bus worker lane
  (`engine.subscribe(sink, thread="worker", mode=…, name="fd-…")`);
- a **finite user-visible job** (export, clone, download, pin) → a **TaskRunner**
  task (progress/ETA/cancel/reentrancy keys for free);
- a **UI-initiated read** of the store/resolver → **ReadService**
  (supersession + coalescing; never a thread per call);
- **per-processor compute** → the conflating processor pool (`fd-proc`);
- **device I/O** → the driver's own poll/reader threads under the platform
  contract, or `manager._run_async` when initiated from the UI;
- a **long-lived Qt-free service loop** (sync, prefetch) → the shared periodic-
  worker skeleton (daemon thread + Event stop + bounded join), or a
  `ReconnectingClient`-style asyncio-loop-in-thread if it owns a network session
  (confined to `net/`);
- **GUI-thread scheduling** → a parented QTimer.

Every worker is Qt-free and crosses back to the GUI ONLY via an explicitly
`Qt.QueuedConnection` signal or `GuiBridge.post/post_and_wait`
(`QMetaObject.invokeMethod` is reserved for Qt-Multimedia object affinity in the
camera driver — do not copy it). `QThread` is used only when the worker object
itself must emit Qt signals; everything else is a plain `threading.Thread`. Every
thread is named `fd-<purpose>` so the watchdog, `stats()` and a crash dump can
attribute it. A public signal that may be emitted from a foreign thread goes
through a queued trampoline on its owning QObject (see
`DeviceManager._emit_gui`) — receivers must never depend on AutoConnection
classifying a raw worker correctly. Never destroy a possibly-running QThread at
shutdown: bounded-join, then park + reap at exit (`manager._park_thread`).

## 22. Display plane is PULL — state-driven rendering (decided 2026-07-09)

The 2026-07 pipeline review's finding: §7.2/§7.4 decided one windowed query
interface as "the only way panels read data", but the dashboard never adopted it —
six independent write paths grew into the same per-curve buffer (live feed, full-res
re-stream, route backfill, parked window draw, zoom re-query, grow-extend-back),
arbitrated by ~8 cooperating guards spread over four files, with chart mode encoded
implicitly as TimeContext booleans × `_windowed` membership × an `own` flag. Every
replay/loading bug of 2026-06/07 was an interaction between two of those paths; the
subsampling artifacts were five resampling stages with no shared NaN/budget/timing
contract. Decision (option panel: keep-patching / two-plane / full-engine-rethink —
two-plane chosen; measured foundations show no ceiling justifying a rethink):

### 22.1 Invariants (normative)

- **I-5 Push is for ingest only.** Device → bus → {RAM ring, StoreWriter} stays the
  streaming plane (lossless, ordered, off-GUI — §21). Nothing display-shaped
  subscribes to a bus for its *content*.
- **I-6 Display pulls.** A chart's curve content is a **pure function of
  (tiers, window, budget)**. One owner per dashboard (the ChartFeed) is the ONLY
  writer of curve buffers; it reconciles on any (mode, window, sources) change via
  `resolver.query` + gap-split. Park, zoom, route-add, scrub, grow-back are the
  same code path: "spec changed → reconcile".
- **I-7 Live is a query continuation.** Mode LIVE appends the engine tail through
  the same owner — an *optimization* of "the query result grew", never a second
  authority over the buffer.
- **I-8 Mode is named.** One explicit LIVE | PARKED | PLAYING state derived from
  TimeContext in exactly one place. No boolean archaeology, no per-key ownership
  sets, no `own` flags.
- **I-9 Replay serves analysis, not pixels.** The full-res re-stream exists to
  re-drive PROCESSORS (store raw, recompute derived — §7.2); it never feeds panels.
  The playback bus leaves the live path entirely.
- **I-10 One decimation policy.** Envelope representation, NaN semantics
  (write-boundary filtering: non-finite is never data; all-NaN bucket = break),
  budget allocation (proportional by overlap), and bucket timing live in ONE shared
  module used by the store pyramid, the RAM tier, and the buffer decimator.

### 22.2 Migration (strangler order; each step ships green)

1. DONE 2026-07-09 — Extract the single writer (ChartFeed): mechanical move of the
   three query-draw paths out of app.py; `set_window_curve` is ChartFeed-only.
2. DONE 2026-07-09 — Name the state + `reconcile()`: `TimeContext.mode` is the one
   LIVE|PARKED|PLAYING derivation; deleted `enter_window`/`exit_window`/`own`/
   clear-on-Play; ownership (`_query_owned`) written only by ChartFeed.
3. DONE 2026-07-09 — Live tail re-pointed to the engine bus via ChartFeed._forward;
   `_on_live` (the live mirror / nested drain) deleted; playback bus = re-stream +
   derived only, one pump.
4. DONE 2026-07-09 — Replay serves analysis: raw historic scalars never reach
   panels (forward filters derived+traces; engine forward gated to LIVE); the
   re-stream is demand-driven (`replay_source_keys`: processors → all, waterfalls →
   traces, else nothing — park on 1M samples: 635 ms → ~0 ms + 11 ms query);
   PLAYING appends via `on_advance` → `ChartFeed.advance()`.
5. DONE 2026-07-09 — One interval/decimation algebra: `store/intervals.py`
   (split/widen/merge + gap-join epsilon) for store, RAM tier, resolver, and chart
   gap-breaks; `store/decimate.py` (NaN-robust downsample, interleave, midline —
   Timeline-ribbon-only; charts draw the envelope everywhere incl. route backfill,
   fixing the halved-spike inconsistency). Query density tracks the budget smoothly
   across the F=16 ladder (read one level finer + fold); window edges padded +
   clipped exact. Earlier same day: dirty-tail top-up, proportional epoch budgets,
   writer non-finite filter, pinned-span + anchored-gap `CurveBuffer._decimate`.
6. DONE 2026-07-09 — tests/test_chartfeed.py is the transition harness: the full
   mode-transition matrix walked with structural invariants checked per step
   (ownership == stored scalars iff PARKED; live reaches panels iff LIVE), plus
   zoom re-query + stale-delivery discard, exactly-once topology cases, and the
   envelope-backfill amplitude regression. Every 2026-06/07 whack-a-mole commit
   maps to a named case.

§22.2 is COMPLETE (all six steps landed 2026-07-09). The §22.1 invariants are now
structural: hold them in review, and grow the transition matrix with every new
display feature.

## 23. Foundation: data homes, sync tiers, identity and control (decided 2026-12-15)

> **Status: decided with the user 2026-12-14/15, not built.** This section is the base
> that campaigns, systems and the control plane are built on. It integrates three part
> designs (live tier and store; files tier and Lab repository; systems, identity and
> control) and a command-plane assessment. Evidence is cited as `file:line` against
> v1.4.0 (`f7c598a`). **VERIFIED** = read in the code, measured in a probe, or counted
> read-only on a dev machine. **INFERRED** = design reasoning or an estimate. The probes
> ran with fakes only (no hardware) in the design session; their results are quoted
> here, the scripts are not in the repo. Effort is in agent-days and always INFERRED.
>
> Numbered §23 because §22 is the display plane (46 references in code and tests).
>
> **Amends or supersedes:** §6.1 (adds instrument and track identity), §7.3 (tag storage
> and merge), §7.4 (the device change-log and config stream), §7.5 (the readback rule,
> extended for operations), §8.2 (layer table, auto-sync conflict policy), §8.3 (the
> project span becomes campaigns), §10.1 (documents and git), §12.1 (store sync gains
> event logs), §18.1 (guided flows = operations + procedures), §18.2 (sample transport),
> §18.4 (procedures never actuate), §20.1 (the conflict rule), §20.3-§20.5 (instruments
> folder, freeze rule). Each of those sections carries a one-line pointer here; their
> text is kept as history.
>
> **Version names.** §23.8 assigns the release train R0, R1a, R1b, R2-R5. In
> mixed-version text, "a 1.4 bench" means a bench without the change in question.
>
> **Revised 2026-12-15** after four reviews (migration, live tier, control safety,
> simplicity); their findings are folded in place.

### 23.0 The principle in one screen

**Every datum has exactly one home, and the channel of that home resolves its
conflicts.** Three sync tiers, four homes, plus per-machine state that never syncs.

| Home | What lives there | Tier / transport | Who resolves conflicts | Readable without the app as |
|---|---|---|---|---|
| **Live tier** | live readings, video, device catalog and control, prompts. Tags, alarms, samples and campaign End/Resume also arrive within seconds, on the store's log sync: one path, not a second channel | gRPC to the hub, seconds | nothing to resolve (transient) | — (not a record) |
| **Store** (Zarr) | measurements; **append-only event logs** for tags and alarms, samples, device facts (provenance, names and wiring *in effect*, certificate references) and campaign running windows | store sync to the hub, exactly once by row offset; the logs travel live on it | the log **fold** (per field, deterministic); a real conflict goes to the user | Zarr (open format) + JSON lines + a `README.md` inside the store |
| **Documents** | the text of markdown documents: project README and docs, campaign documents, unit journals, system notes | Yjs rooms live; git carries the file | the **room**; git never merges a document | markdown |
| **Files / definitions** | everything that **defines** a project, campaign, instrument or system | **git only** (Gitea), versioned | **one typed three-way merge**; a real conflict is written into the file and goes to the user | folders, JSON, markdown, PDF |
| **Per machine** | devices and options, window geometry, routes into hardware, operation recovery logs, approvals, sync bookkeeping | never syncs | — | JSON or OS settings |

Tier vs home: the live tier *delivers*, the store and git *keep*. Tags, samples and
campaign windows are delivered within seconds and rest in the store. Nothing rests on
the live tier.

**Where does a new datum go?** Ask in this order:
1. Does it describe *this machine* (its hardware, its window, its progress)? → per machine.
2. Is it prose people write together? → a document.
3. Is it recorded by the app or a device *as it happens* (an event, a measured or
   device-reported fact, a campaign's running window and End/Resume)? → a store log.
4. Does a person *declare or edit* it as a definition (a name, a layout, a schema, a
   sequence, or a declared time range such as a binding or a bookmark)? → a file in git.

Campaign windows are the decided exception: people set them, but End/Resume must be
live (decision E), so they are store events.

**Placement of today's data** (the table every later subsection refers to):

| Datum | Home | Where exactly |
|---|---|---|
| Readings, traces, video | store / live | as today |
| Tags, alarms, procedure result tags, operation audit tags | store log | `logs/tags` (local-only tags: `logs/local-tags`) |
| Physical samples (the catalog) | store log | `logs/samples` |
| Device facts: identity, firmware, measurement unit; σ model, channel names and wiring, bindings *in effect*; the recognised instrument unit and its certificate | store log | `logs/facts` |
| Campaign running windows, End/Resume, assigned ranges, who joined | store log | `logs/campaigns` |
| Project meta, curated sources, bookmarks, channel names and wiring (the *definition*) | git, project repo | `project.json`, `sources.json`, `source_names.json`, `source_wiring.json` |
| Shared layouts (panels, processors, chart routes, arrangement) | git, project repo | `layouts/*.json` v2 |
| Procedure instances and code | git, project repo | `procedures/` |
| Project README and docs | document | room + git file |
| Instrument types (spec, default uncertainty model, datasheets) | git, Lab repo | `instruments/types/<id>/` |
| Instrument units (serial, certificates, photos) | git, Lab repo | `instruments/units/<id>/` |
| Unit journal (replaces the per-machine `device_meta.json` notes) | document | `instruments/units/<id>/journal.md` |
| Campaign definition | git, Lab repo | `campaigns/<id>/campaign.json` |
| Campaign document | document | `campaigns/<id>/README.md` |
| System, tracks, operations, binding table | git, Lab repo | `systems/<id>/` |
| Devices, options, window geometry, routes into device sinks, active layout | per machine | `<project>/working.json` v2 |
| Operation recovery logs, approvals | per machine | `<config>/systems/` |
| Hub project record | hub index | id, name, description, git_remote, deleted (content still sent write-only to 1.4 benches during the rollout) |

**The 1000-year rule.** Everything the app stores is readable without the app:
folders, markdown, JSON, JSON lines, CSV, PDF, and Zarr (an open, documented format).
Every Zarr store carries a plain-language `README.md`; every repository carries an
app-owned `FORMAT.md`; the data root carries an app-maintained `README.md` that says
what each folder is and whether it may be deleted (§23.4). No binary holds meaning that
is not also explained in text.

**The no-wipe rule.** People use the app now. No step destroys data; a value leaves a
working file only where git history keeps it. Every conversion backs up first, is
idempotent and re-entrant (watermarks, not done flags), has a dry run and a rollback,
and states its cost. Old clients keep working or degrade visibly during the rollout.
Legacy files stay on disk, frozen after E1.

**The architecture rule.** Every change to the hub, the proto, the data model or a
storage format is flagged ARCHITECTURAL with its non-architectural alternative, and
needs the user's yes first (§23.9).

**What users will notice** (the whole foundation):
- Offline you may do anything. Edits are saved at once, and a **Sync** chip shows
  `5 changes not shared yet`. On reconnect, changes to different things merge silently
  (today one side's work can be lost).
- A real conflict (the same field changed in two places) opens one obvious dialog: both
  values, who, when; pick one. Once anyone picks, it is resolved for everyone.
- Every tag, sample, definition and journal keeps its history: who changed what, when.
- Sync failures show on the chip with the reason (`git is not installed`, `the hub gave
  no git credential`, `sync failing for "Furnace": …`).
- A shared **Lab** section in the navigator: Instruments, Campaigns, Systems.
- A colleague's layout opens with their charts, not with their devices or window size.
- Systems get an overview panel. "Vent chamber" becomes one guarded operation, started
  at the controller PC, with an Abort that is always visible on every PC (§23.6).

**Words** (one per concept, in the UI and below):

| Word | Means | Not |
|---|---|---|
| bench | a PC running ferroDAC; identified by its install id, shown by its name | "agent" (the hub's word) |
| channel | one acquisition input, `<device uuid>/<source id>` (code: source) | a track |
| track | a meaningful point of a system ("Chamber pressure"); holds no data | "position", "measurement point" |
| instrument | a type (a model) or a unit (one physical piece) | a device (the connected driver instance) |
| binding | a row: track ← channel + instrument, from-to | a wiring note (free text on a channel) |
| operation | a guarded control sequence of a system | a procedure (analysis; never actuates) |
| permissive | a standing rule on an actuator, always on | a guard (on only during a run) |
| recovery log | the per-machine crash log of operation runs | a journal (a unit's shared document) |

#### 23.0.1 Reconciled between the part designs

| Topic | Part designs said | Decided here |
|---|---|---|
| Campaign time windows | the sync study's judge: git; the user, later: store | **store** (`logs/campaigns`); the definition stays in git |
| Wiring (decisions C vs D) | D: the project holds names and wiring; C: the instrument behind a channel is in the binding table | the project holds each channel's **name** (`source_names.json`) and a free-text **wiring note** ("top flange"; `source_wiring.json`, a separate file no 1.4 writer touches; fact field `wiring:<sid>`). **Which instrument** stands behind a channel is declared only in a system binding table (§23.5). Q-I3 keeps a project-level unit link open |
| System ids | files part: natural slug; systems part: slug + random | `<slug>-<4 random base32>`: two systems with one name on two benches are not one machine |
| Unit ids | hardware-id slug vs manufacturer-model-serial | `<type id>-<serial slug>`; for a connected device the app derives type and serial from its hardware id; else `<type id>-<6 random>`. Both creation paths give one folder for one piece |
| Unit fingerprint | `hardware_ids` set vs `fingerprint {driver, hardware_id}` | one `hardware_ids` set |
| Certificate rows | two field lists | `{file, number, issued, valid_from, valid_until, lab, sha256}` |
| Operation bodies in the merge | atomic vs an ordered keyed list | **atomic** per operation and for `safe_state`: any two-sided edit is a conflict; nobody's sequence is ever stitched together from two |
| Where operations live | inside `system.json` vs one file each | one file each: `systems/<id>/operations/<op>.json` |
| Folder documents | `README.md` vs `docs/README.md`; one Lab README for people and formats | `README.md` in every folder root is the people's document (a room); an app-owned `FORMAT.md` in every repo root explains the formats (regenerable, never a room) |
| File references from the store | three shapes | one: `{repo, path, sha256, commit}`. `bound:<sid>` carries the binding and its certificate reference; `file:<role>` is for device-level files outside any binding |
| Where `bound:` is written | today's attrs change-log vs the facts stream | a `facts` field, also written to the attrs while dual-writing (§23.1.9) |
| Origin of operation audit tags | assessment: device; systems part: system | **system** origin: already on the wire (`data_plane.proto:516`) and immovable (`core/tag.py:121`). VERIFIED: the device tag sink takes any Marker (`ui/app.py:1662-1669`) |
| Bench identity | "bench id (settings)", agent id, commit trailer | the **install id** (random, in the settings, re-minted when the OS machine id changes) identifies a bench where it matters: a system's controller, copy detection (§23.1.6). The agent id `ferrodac@<hostname>` (VERIFIED `ui/hubclient.py:208`) is only the display name and commit trailer: it collides on cloned PCs and splits on a rename (A-5) |
| Status display | a "not shared yet" indicator; a Files chip | one **Sync** chip, one line per tier, plus the decision count |
| Conflict list | one each for live and git | one list, one dialog, one auto-open rule (Q-G1) |
| §20.5 freeze rule | "git history is the freeze" vs "exports freeze the bytes" | both: the store records the reference, git keeps the bytes (Lab history is never rewritten), exports copy the bytes |
| Release names | every part said "1.5" | the release train R0, R1a, R1b, R2-R5 (§23.8) |

### 23.1 Live tier and the store

#### 23.1.1 Today (VERIFIED at f7c598a)

| What | How it works | Consequence |
|---|---|---|
| Tag catalog | one `tags.json`, rewritten whole through `DurableJson` with a 1 s debounce (`ui/app.py:433-435, 1946-2000`). Dev machine: 655 tags, 244 tombstones, 314 KB | whole-file rewrites, no history |
| Tag merge | whole-record last-write-wins on `version` (`core/recordkind.py:40-50`, `core/markers.py:219-228`) | a concurrent label edit and comment edit lose one; equal versions diverge for good |
| Tag/sample wire | `RecordSync`: pending only in RAM (`net/records.py:108`), ack discarded (`:131-133, 194`); whole catalog pushed on every connect (`ui/hubclient.py:298-311`); `WatchTags` resends the full snapshot (`server/hub/service.py:253-266`) | refusals are silent (`ok=True "stale/duplicate"`, `service.py:245-247`); reconnect storms stalled the GUI 20-75 s (`core/markers.py:73-85`) |
| Tag fields on the wire | `tag_to_proto` drops `run_dir` and `immutable` (`net/convert.py:261-280`) | a peer's edit loses them |
| Hub tables | `JsonRecordTable` `tags.json` / `samples.json` (`server/hub/records.py`) | LWW, no history |
| Device provenance | `devices/<id>` attrs `meta = [[t, field, value], …]`, the whole list rewritten per field (`store/zarrstore.py:435-515`) | O(n): 54 ms per 40 emits at 700 events, 830 ms at 20 000 (measured) |
| Provenance off the bench | none: store sync carries sample arrays only (`store/sync.py`); hub `ListSources` returns empty names and units (`service.py:565-575`) | viewers cannot say what a channel was called at T |
| Store sync | exactly-once row-offset protocol (`zarrstore.py:585-656`, `store/sync.py`); every 5 s, agent role only, upload only (`net/sync.py:146`) | a sound core to reuse |
| Root groups | `ZarrStore.sources()` treats every top-level group except `devices` as a source (`zarrstore.py:288-316`) | probe: a new `logs` group shows as a phantom source on 1.4 |
| Durability | zarr 3.2.1 `LocalStore` replaces files atomically but never fsyncs (`zarr/storage/_local.py:62-85`) | a power loss can reorder writes |
| Format version | `schema_version` stamped, never checked; `MIGRATORS` empty (`zarrstore.py:182-244`) | a bump would not stop an old reader |

#### 23.1.2 The decision

1. **Append-only event logs, one per writer, inside the Zarr store.** Every change to a
   tag, sample, campaign window or device fact is one **event**: one JSON line, appended,
   never edited. Each store appends only to its **own** log per stream and keeps
   byte-identical **replicas** of the other writers' logs. This generalises the device
   change-log into one mechanism whose append cost stays constant.
2. **Current state is a fold** of the event *set*: deterministic and independent of
   arrival order and duplicates (reference model checked on 300 random concurrent
   histories × 20 delivery orders with duplicates; VERIFIED).
3. **One path, live and durable.** A local event is committed with fsync and pushed at
   once to the hub with the sample sync's row-offset protocol. The hub appends it to its
   replica and relays it to watchers. No second channel carries the same datum.
4. **The hub stores and relays; it does not order.** Benches edit offline, so meaning
   comes from causality (`base`), Lamport order (the display tie-break) and event times
   (windows, facts). A wiped hub is refilled by the benches.
5. **No compaction, no deletion.** A delete is an event. Fast startup comes from a
   disposable checkpoint outside the store.
6. **Conflicts are per field and visible.** Fields are multi-value registers; sets are
   add-wins and never conflict.
7. **1.4 benches go through a legacy bridge on the hub** (§23.1.8).

#### 23.1.3 Streams

| Stream | `rec` = | Replicated | Written by |
|---|---|---|---|
| `tags` | tag id (uuid hex) | yes | any client: user tags, device and processor alarms, procedure results, recording and media tags, sample spans, operation audit tags |
| `samples` | sample id | yes | any client |
| `campaigns` | campaign id (the definition is in the Lab repo) | yes | any client: End, Resume, assign, join, leave |
| `facts` | device id (the source-key prefix, `store/writer.py:221`) | yes | the bench that owns the device (the StoreWriter) |
| `local-tags` | tag id | never | local-only tags (`core/markers.py:411-422`; the flag is persisted from R2 on, §23.8.3 B2) |

Unknown streams and unknown event types are stored and replicated, and ignored by the
fold. A newer stream therefore passes through older benches and the hub untouched.

#### 23.1.4 The event line

One line of canonical JSON (sorted keys, compact separators, UTF-8, at most 64 KiB; the
tag dialog and the procedure result API enforce the limit at entry and show the
remaining size):

```json
{"v":1,"id":"s-k3f9x2ab7q.tags.118","writer":"s-k3f9x2ab7q","lamport":412,
 "made":1765811234.512,"skew":-0.8,"by":"Tobias @ Apparatnix","app":"1.6.0",
 "type":"tag","rec":"9f2c41e0b7d84b0c9a1e2f3d4c5b6a79","op":"edit",
 "set":{"label":"Bake start 200 °C"},"base":{"label":["s-7mq2x8zz01.tags.33"]}}
```

| Key | Meaning |
|---|---|
| `v` | envelope version (1) |
| `id` | `<writer>.<stream>.<row>`: globally unique without coordination, because one writer never writes two different lines at one row (§23.1.6 enforces it). **Derived** events (migration imports, bridge writes) use `x-<24 hex>` = sha256 of their canonical input in the legacy normal form (§23.1.8), so two converters produce one id |
| `writer` | the store id whose log holds the event |
| `lamport` | 1 + the highest `lamport` this writer had seen in the stream (derived events: 0) |
| `made`, `skew` | the writer's wall clock (UTC epoch seconds); its last measured offset to the hub's clock |
| `by`, `app` | display attribution (name @ host), app version |
| `type`, `rec`, `op` | record type, record id, operation |
| `set` | `{field: value}` |
| `base` | `{field: [event ids]}`: the heads this edit replaces |
| `add` / `remove` | set-field changes; a remove names the adds it removes |

#### 23.1.5 Fold rules (normative; defined on the event set)

**Tags and samples.**
- Operations: `create`, `edit`, `delete` (= `set deleted:true` with base), `restore`;
  derived `legacy` and `import` (renders are not events, §23.1.8). One user action is one
  event (the tag dialog's OK; a drag on release), carrying only the fields it changed.
- Fields. Tag: `t`, `t_end`, `kind`, `label`, `comment`, `color`, `origin_kind`,
  `origin_id`, `scope`, `severity`, `run_dir`, `immutable`, `payload.<key>`, `deleted`;
  sets `projects`, `refs`. Sample: `name`, `description`, `created`, `fields.<key>`,
  `deleted`; set `parents`. Unknown fields are kept and folded (today's writers drop
  them).
- **Dedupe** by `(id, sha256(line))`. The same id with different bytes is an integrity
  error, shown on the Sync chip and never settled by "first one wins".
- **Single-value fields are multi-value registers.** The heads of a field are the events
  that wrote it and that no other event names in its `base`. One distinct value among the
  heads → that value. Several → a **conflict**: the UI shows the head with the greatest
  `(lamport, made, writer, id)` and marks the field ⚠.
- **Sets are add-wins**: a concurrent add and remove keep the element.
- **Delete vs. a concurrent edit**: the record stays deleted, with a soft conflict that
  offers *Restore*.
- A local edit of `t` on an immovable tag (`core/tag.py:108-124`) is never written.
- An event whose `base` names an unseen event is applied at once; the named event is
  already superseded when it arrives.

**Campaign windows**: §23.7.

**Facts.** One `op`, `fact`: `t`, `set {field: value}`, optional `def {repo, path,
commit}`; true from `t` on; one event per flush with every changed field.

- Vocabulary: today's fields (identity, model, serial, firmware, `unit:<sid>` = the
  measurement unit; `ui/app.py:3010-3043`), plus `uncertainty:<sid>` chosen at
  acquisition (§23.2.6), `name:<sid>` and `wiring:<sid>` (copied from the project
  definition, decision D), `project` (active on the owning bench), `bound:<sid>`
  (§23.5.6), and `instrument` + `file:certificate` (the Lab unit recognised by hardware
  id and its certificate in force, `{repo, path, sha256, commit, valid_until}`;
  calibration facts come from there, §23.2.6).
- **As recorded, never corrected in the store.** A wrong name, wiring, binding or σ
  model is corrected in its definition in git; exports flag the difference (§23.5.6).
  There is no correction overlay in v1.
- **Stamped at the change**: `t = max(first sample of the flush, moment of the change)`.
  Names follow what the operator sees live. Today the stamp is the first sample of the
  oldest pending segment (`store/writer.py:494-498`): a behaviour change (Q-L10).
- **No back-extrapolation**: `fact_at(device, field, T)` is the last fact with `t ≤ T`,
  else **unknown**. Today `device_record_at` returns today's snapshot for earlier times
  (`zarrstore.py:473-486`); so existing data keeps its values, B3 writes one *inferred*
  fact per device from that snapshot, stamped at its first sample (§23.8.3).
- **Union across benches**: a device that moved has facts in two logs, merged by `t`.
  Two writers reporting different values at overlapping times raise a *provenance
  ambiguity* warning; there is no pick (facts describe reality).

**Growth.** Nothing is removed. Today's whole catalog is about 3 400 events, 1-1.5 MB
(VERIFIED count). Parsing and folding 100 000 events takes 0.27 + 0.45 s on the dev
machine (reference model, VERIFIED). A lab-year is 10⁴-10⁵ events (INFERRED). Above
about 200 000 events a checkpoint `<data root>/rebuildable/fold-<stream>.json` (folded
state plus the offsets it covers; outside the store, never synced, deletable) speeds
startup. **Storm guard**: a token bucket per (device, tag kind), a burst of 20 and then 1
per 10 s; the excess is coalesced into one region tag per burst whose `count` and
`t_end` are edited at most once a minute. One flapping device (an LN2 level; the dev
machine already holds 159 ln2-open/close pairs) then costs about 10 000 events (≈ 4 MB)
a day instead of about 950 000 (INFERRED). The budget is a lab setting (Q-L12).

#### 23.1.6 Storage layout and commit discipline

```
store.zarr/                     (bench: <Documents>/ferroDAC/store.zarr; hub: /data/hub.zarr)
  README.md                     NEW: plain-language layout (1000-year rule)
  <percent-encoded source key>/ sample data (unchanged)
  devices/<device>/             legacy provenance (kept; dual-written until R5)
  logs/                         NEW group. attrs: format "ferrodac-logs", version 1,
                                store_id, install, host, lab, created, migrations
    <stream>/                   attrs: stream, replicate
      <writer>/                 attrs: writer, host, role own|replica|export, n, nbytes,
                                tail_hash, lamport_max, made_max, app
        body/  c/0 c/1 …        uint8, codec "bytes" only, 64 KiB chunks: the event lines
        off/   c/0 …            int64 byte offset of each line (an index, rebuildable)
```

- Source group names always contain `%2F`, so `devices` and `logs` cannot collide with
  a source.
- **Commit**: grow both arrays to the end of the tail chunk; write the lines and offsets;
  **fsync** the chunk files; commit `n`, `nbytes`, `tail_hash`, `lamport_max` and
  `made_max` in **one** attrs write; fsync `zarr.json` and its directory. Rows past the
  committed `n` are invisible. A crash at any point is harmless, and a retry is
  idempotent. This is the sample epochs' discipline (`zarrstore.py:15-25`) plus fsync.
  The row, and so the id, is reserved when an event is queued; commits run strictly in
  order, and a retry writes the same bytes at the same rows.
- **Hash chain**: `tail_hash = sha256(previous ‖ line)`. A push and every relayed batch
  carry the `prev_hash` they extend, so a replica can never diverge silently.
- **Verification at open**: the last line must parse and match `off`. A full chain check
  runs once per process in the background. An **own** log is never truncated in place
  (no-wipe rule): on a mismatch the writer rotates and the damaged log becomes a replica,
  repaired from the hub. A damaged replica is re-fetched.
- **Group commit**: appends within 20 ms share one fsync. Measured: 2 000 single
  appends at a constant 3.0 ms each; the chunk files are literally the JSON lines
  (VERIFIED probe).
- **Own handle and lock**: a `LogStore` opens `store.zarr/logs` with its own thread lock
  and worker thread, so appends never wait behind the sample writer or a rollup rebuild
  (which hold the `ZarrStore` RLock for hundreds of ms).
- **One process per data root**: the app holds an OS-level exclusive lock on
  `<data root>/ferrodac.lock` (QLockFile; `fcntl`/`msvcrt` in the CLI) for its lifetime.
  A second start says "ferroDAC is already running" and exits; `ferrodac --migrate`
  refuses while the lock is held; a dry run opens stores read-only. The lock also guards
  the `tags.json`/`samples.json` dual-writes. VERIFIED: nothing locks the data root today
  (grep: only git's `index.lock`, `projectgit.py:221`, and serial-port `flock`), so two
  processes could write two different lines under one writer name.
- **Identity, copies and forks**: the store id (`s-` + 10 base36; a hub `h-`) is minted
  with `logs/`. Outside the store the bench keeps a **high-water mark**
  `{store_id, n, tail_hash}` per own log (`<data root>/state/own-logs.json`, updated after
  each commit). At open, a different install id (a copied store), or an own log shorter
  than its mark or with another tail hash (a restored backup), **rotates the writer
  before the first append**: a new store id, and the old log becomes a replica. Without a
  mark (first run, file lost) the bench asks the hub (`GetLogState`) before its first
  append. Events written after a fork are re-emitted under the new writer with fresh ids
  (their `base` mapped), so nothing typed offline is lost. Each bench keeps the list of
  all its writer ids, so "own edit" (§23.2.8) and "my campaign" (§23.7) survive a
  rotation. One writer name therefore never holds two different lines at one row.
- Rejected: the attrs change-log (O(n); one torn file loses the log); a vlen-utf8 string
  array (not core Zarr v3; chunks are not plain text); loose JSONL files inside the store
  (zarr warns on every listing; outside the hierarchy); keeping `tags.json` (no history;
  the non-architectural fallback).

**The store README** is rewritten only by a newer layout version and never deleted
(zarr tolerates it with one `ZarrUserWarning` on listing, which the app filters;
VERIFIED). It explains: what Zarr is; that `%2F` folders are channels, with `t`/`v`
float64 little-endian zstd chunks of which **only the first `n` rows are valid**; how to
read a log (read `nbytes`, concatenate `body/c/0`, `c/1`, … in numeric order, keep
`nbytes` bytes, split lines); the fold of each of the four streams in plain words (tags
and samples by hand; campaign runs and facts as rules); the `op.<id>.state` code legend
(§23.6.6); that `devices/`, `off` and the `r1_…` pyramids are legacy or rebuildable; and a
25-line standard-library reader for tags and samples.

#### 23.1.7 Replication

**RPCs** (ARCHITECTURAL: proto; additive on the existing `Store` service;
`CONTRACT_VERSION` unchanged):

```proto
message LogKey   { string stream = 1; string writer = 2; }
message LogLen   { LogKey key = 1; int64 n = 2; string tail_hash = 3; }
message LogStateRequest { string token = 1; }
message LogState { repeated LogLen logs = 1; bool durable = 2; double hub_time = 3; string lab_id = 4; }
message LogAppend { string token = 1; LogKey key = 2; int64 start = 3; string prev_hash = 4;
                    repeated string lines = 5; map<string, string> writer_info = 6; }
message LogAck   { int64 n = 1; string tail_hash = 2; double hub_time = 3; string lab_id = 4; }
message WatchLogsRequest { string token = 1; repeated LogLen have = 2; repeated string streams = 3; }
message LogBatch { LogKey key = 1; int64 start = 2; repeated string lines = 3; string tail_hash = 4;
                   double hub_time = 5; bool caught_up = 6; string prev_hash = 7; }
service Store {  // … existing RPCs …
  rpc GetLogState(LogStateRequest) returns (LogState);
  rpc AppendLog(LogAppend) returns (LogAck);
  rpc WatchLogs(WatchLogsRequest) returns (stream LogBatch);
}
```

- **Upload.** A `LogSync` worker (own thread; every role: agent, viewer, headless) wakes
  on each local commit (50 ms coalescing) and every 5 s. It pushes each own log's tail
  `[hub_n : n]` in batches of at most 1 000 lines / 4 MiB. The hub appends only when
  `start` equals its `n` and `prev_hash` its tail hash; otherwise `ABORTED "holds N"`
  (retry from N) or `FAILED_PRECONDITION "diverged"` (rotate the writer). The ack's `n`
  must equal `start + len`.
- **One lab.** A client records the hub's `lab_id` in the `logs/` attrs at its first
  connect. It pushes replicas only to a hub with that lab id; its own logs go to a hub of
  another lab only after an explicit confirmation ("This hub belongs to another lab.
  Share this PC's tags and samples there?"). It asks once before refilling a hub whose
  lab id it has not seen (one that minted a new id after a wipe). Otherwise a dev bench on
  a test hub would refill it with the whole lab, and the test events would come back
  into the lab's append-only logs for good (or leak to a customer's hub).
- **Replica refill**: a client may push a replica it holds to a hub of its lab when the
  hub is behind (after a hub wipe, or when the original bench is gone). The hash chain proves the bytes. The
  lab's events survive the loss of the hub or of any one bench (security caveat: Q-L7).
- **Watch**: `have` = the cursors of every log held. The hub registers the watcher, sends
  everything beyond the cursors, sends `caught_up`, then relays. The client checks the
  batch's `prev_hash` and appends only at its own `n` (smaller: a duplicate, skipped once
  the overlap is byte-equal; larger: a gap, resubscribe; a hash mismatch: that replica
  stops and is re-fetched into a quarantine copy).
  A slow client's overflow ends the stream and it resubscribes **from its offsets**.
  Nothing is resent in bulk (today every connect resends everything).
- **Clock**: every ack and batch carries `hub_time`. The client keeps an offset estimate,
  writes it as `skew`, and shows `this PC's clock is 3 min behind the hub` above 30 s.
- **Latency** (INFERRED): commit 1-5 ms + 50 ms window + network + hub commit + fan-out:
  typically under 150 ms on a LAN and under 1 s over a WAN, also during a sample
  backfill (own worker and channel on the client, own executor on the hub, §23.1.8).
- Rejected: (a) keep the live push on `Tags`/`Samples` and replicate the logs
  separately (one datum on two channels: the defect the sync study lists); (b) the
  sample sync as it stands (upload only, 5 s, agent role only, alarms queued behind a week
  of backfill); hub sequencing (Q-L1).

| Failure | Behaviour |
|---|---|
| Hub unreachable | everything is written locally; chip `N changes not shared yet`; upload and watch resume from offsets |
| 1.4 hub (`UNIMPLEMENTED`) | compatibility mode (§23.1.8); a one-time chip "upgrade the hub"; campaign windows and facts stay local |
| Hub store missing (`durable=false`) | the hub relays and keeps logs in RAM; a chip; the benches refill it after a restart |
| Hub wiped | it reports `n=0`; benches push their own logs and refill replicas; nothing is lost while any replica exists |
| Own log damaged, shorter than its high-water mark, or diverged from the hub | the writer rotates before the next append; the old log becomes a replica, repaired from the hub; events written after the fork are re-emitted (§23.1.6); reported once |
| A replica's chain breaks | that replica stops and is re-fetched into a quarantine copy; an integrity error on the chip |
| Disk full or append failure | the event keeps its reserved row and stays in the fold as *unsaved*; status `Tag NOT saved, see the log`; retried with the same bytes at the same row (lost on a crash before the retry, as today). Logs keep writing below the sample writer's 2 GB floor (`store/retention.py:28-32`), down to a hard floor of 100 MB |
| Power loss mid-append | rows past the committed `n` are invisible; nothing to repair |
| A hub of another lab | replicas are never pushed; own logs only after a confirmation |
| Oversize or invalid line | refused before append; the hub answers `INVALID_ARGUMENT` |

#### 23.1.8 The hub, and the legacy bridge

- **Storage**: `hub.zarr/logs/` with the same `LogStore` code (the hub image already
  contains the `ferrodac` store engine). Its own log, a fresh `h-` writer per process
  start, holds derived events only (imports of its tables, bridge writes). In memory:
  cursors, watchers, and folds of `tags`/`samples` for the bridge. Nothing it could not
  rebuild from the logs.
- **AppendLog** runs on the LogHub's **own single-thread executor**, not the default
  pool that `Query`, `ReadRaw`, `GetCoverage` and `PushChunk` share behind the
  `ZarrStore` lock (`service.py:517-640`), where an alarm could wait seconds behind a
  backfill. It checks offset and hash; validates the **envelope only**, so the hub never
  refuses future content (stream name `^[a-z][a-z0-9-]{0,31}$`, at most 64 streams; a
  safe writer id; each line one JSON object of at most 64 KiB with an integer `v`;
  `writer` equals the key's writer; id `<writer>.<stream>.<start+i>` or `x-…`); commits
  with fsync; fans out to watchers under a per-log asyncio lock; then acks. Relay order
  therefore equals offset order.
- `ListSources` and the store sweeps skip `logs/`.
- Store-less hub (`HUB_STORE_OPTIONAL=1`, `server/hub/main.py:42-60`): logs in RAM,
  `durable=false`, a chip (Q-L8).
- **Backup**: per (stream, writer) an append-only JSON-lines file in the hub's backup
  folder; each run appends the committed lines beyond the file's length after checking
  the chain, and never deletes or shrinks. Not the project mirror: it compares size and
  whole-second mtime and deletes vanished files (`server/hub/backup.py:235-286`), and a
  log's tail chunk keeps its size across appends, so it would copy torn logs (reviewer
  probe, zarr 3.2.1).
- **Lab identity**: `lab_id` comes from the hub's deployment config (env
  `FERRODAC_LAB_ID`), so it survives a `/data` wipe; a hub without one mints it into
  `/data` and warns (§23.1.7).

**Legacy bridge** (`core/legacybridge.py`, Qt-free; used by the hub, and by a new client
on an old hub).

- **Legacy normal form.** A 1.4 copy of a record differs from its owner's copy by
  construction: the wire drops `run_dir` and `immutable` and stringifies payload and
  sample field values (`net/convert.py:261-296`; VERIFIED by a reviewer's round-trip
  probe; the dev machine has 15 tags with `immutable`, 8 with `run_dir`). Legacy content
  is therefore compared and hashed only in the wire projection,
  `marker_to_dict(tag_from_proto(tag_to_proto(m)))`, on the bench and on the hub alike.
  Fields the wire does not carry are *not stated*: they never conflict and are never
  written as null. The bench that holds them imports them as its own derived event that
  sets only those fields (and the typed payload), with base = the legacy event.
- **Field diffs, not whole records.** The bridge diffs each 1.4 record against the
  table's previous record and writes a derived `legacy` event with only the changed
  fields, base = the bridge fold's heads for those fields; list changes become set
  add/remove events; a create for a known id is an edit. The client adapters do the same
  for every whole-record mutation (`upsert_local`, procedure re-emits, the recording
  finalize: `core/markers.py:230-247`, `ui/procedures_host.py:1207-1224`,
  `core/recording.py:63-109`). Otherwise a 1.4 comment edit would conflict with a native
  label edit on a field nobody changed twice.
- **L1**, a 1.4 `PublishTag`/`PublishSample`, or a live `DeleteTag`/`DeleteSample` (the
  hub mints the tombstone's version, `server/hub/records.py:289-299`), on a record no new
  client has edited: today's `accepts()` applies, then the diff event is written (the
  highest legacy version wins; equal versions with different normal-form content are a
  conflict). **Creates are always accepted, so 1.4 alarms flow.**
- **L2**, on a record a new client has edited: **refused** (`ok=false, "this tag was
  edited with a newer ferroDAC; upgrade to change it"`) and re-rendered, so the 1.4 copy
  snaps back. The refused value is kept as a derived event that offers it as a conflict
  alternative on new benches, so not even a 1.4.0 edit (which ignores the ack) is lost.
- **L3**: the first native edit of a legacy-only record names the highest legacy event
  in its `base`.
- **Render** (bookkeeping, not an event): when a record's fold changes through native
  events, the hub writes it into its `JsonRecordTable` (1.4 watchers get `UPDATED`). The
  render version is a function of the fold, the highest legacy version + the number of
  native events of the record, so the hub and a bench's dual-write (§23.1.9) give one
  state one version, also across a rollback. Fields absent from the 1.4 wire are not
  rendered; a conflict renders the displayed winner.
- **After a hub wipe** legacy publishes are answered `ok=false "hub is rebuilding"` until
  the benches have refilled it; 1.4 re-pushes its whole catalog at every connect
  (`ui/hubclient.py:296-300`), so nothing is lost and nothing is imported as a whole
  record over newer native edits.
- **After E1** every legacy publish is answered `ok=false "this hub needs ferroDAC R2 or
  newer"` and the agent id is logged: nothing lands silently in a frozen table.
- **Compatibility mode** (new client, old hub): `RecordSync` as today, acks read;
  incoming legacy records become derived events in the normal form; native changes are
  rendered with the render version. L2 cannot be enforced there, so 1.4 edits of native
  records become conflicts in the dialog.
- Optional, default off: the hub renders campaign runs as fixed SYSTEM-origin region tags
  of kind `campaign` for 1.4 benches (Q-L11).
- **Not yet verified**: L1-L3, the normal form and the render rule need their own
  reference model (recording, alarm and delete cases included) before any code.

#### 23.1.9 In-memory indexes, threading, today's APIs

| Index | Serves |
|---|---|
| tags: `by_id`, `by_time` (closed regions in an interval index; open regions, `t_end` None, in a small separate set), `by_ref` (`project:`, `sample:`, `campaign:`, `procedure:`, `system:`, `operation:`), group counts, conflicts | charts, the Events dock, lenses, stamping |
| samples: `by_id`, `children` | navigator, chooser, lineage |
| campaigns: sorted disjoint runs per campaign group; join intervals per writer; `campaign_at(t, writer)` | campaign bar, bands, stamping, export defaults |
| facts: per `(device, field)` sorted arrays plus fixes; reverse `value → (device, interval)` for serials and certificates | names and units at T, σ, exports, "where was serial 5678 used" |
| replication: per log `(n_local, n_hub_acked, tail_hash)` | the chip, upload, watch cursors |

- The fold is owned by the GUI thread (single owner, §21.1); folding one event costs
  microseconds. I/O runs on the `LogStore` worker and the `LogSync` thread. A cold start
  **and every catch-up before `caught_up`** (a laptop back after a week, a new bench)
  fold on a worker and swap the folded state in once. After `caught_up` the GUI thread
  applies only live deltas, announced once per turn through the coalesced `_notify`
  (`core/markers.py:73-85`, whose per-change fan-out caused the 20-75 s stalls).
- `MarkerModel` and `SampleStore` keep their APIs and signals, so their many UI call
  sites stay; their mutators emit field-diff events (§23.1.8) instead of mutating.
  `Marker.version` becomes the render version.
- **Dual-write while 1.4 benches exist (until R5)**: the tag and sample folds are
  rendered into `tags.json`/`samples.json` in the 1.4 format with the render version
  (the existing 1 s debounce), local-only tags and the entries 1.4 could not parse
  included (§23.8.3 B2), and facts are also written to the `devices/<id>` attrs. A
  rollback to R0 finds the same file content, offline too.

#### 23.1.10 Exports and imports

- **CSV bundle**: `EXPORT_VERSION` 3 → 4, additive (`store/export.py:52`). New
  `events.jsonl`: the verbatim lines of the tags overlapping the window (all their
  events, so history and conflicts travel), the samples they reference, the windows of
  intersecting campaigns, and the facts of the exported devices with `t ≤ t1`. New
  `provenance.csv` (for people): per channel the name, wiring, unit, σ model, binding and
  certificate (path, sha256) in force at `t0`, and every change inside the window; `null`
  for unknown. `tags.csv` stays (the folded view). New `campaigns.csv`: the folded runs
  of the intersecting campaigns with their labels in effect.
- **Store slice** (`data.zarr` in the backup zip, §8.3): `logs/<stream>/e-<export id>/`
  with the selected lines verbatim, a fresh hash chain and `role: "export"`, plus the
  `campaign.json` of each included campaign and the store README. A customer export carries only that campaign's events.
- **Import = mount, never merge** (§8.3): mounted logs fold together with the local ones
  (a union by event id, so a re-import adds nothing); they are read-only, never uploaded,
  never raise a dialog, and are badged *imported*.

### 23.2 Files tier, merge engine, Lab repository

#### 23.2.1 Today (VERIFIED at f7c598a)

- **Two channels carry one project definition.** The hub record carries meta, curated
  keys, bookmarks, the 1.2 span and every named layout (`core/projects.py:590-615`).
  Applying it rewrites `project.json` and `sources.json` (`:634`) and **deletes every
  layout file the record lacks** (`:653-661`). Git carries the same folder
  (`core/projectgit.py`, `ui/projectsync.py`).
- **Every autosave republishes the whole record** (`ui/app.py:4385-4401` →
  `_republish_active_if_hub`, `:2438-2442`; 9 call sites), app close included.
- **One writer for three kinds of state**: `_write_session` writes devices, layout and
  window state into one dict, both into `working.json` and into the open named layout
  (`app.py:4303-4327`).
- **Git conflict policy**: keep OUR whole file for `project.json`, `sources.json`,
  `layouts/*.json`, every `*.md`, `reports/**` and `source_names.json`
  (`projectgit.py:54-89`); any other conflict aborts the merge and blocks the project's
  sync (`:600-613`); the History dialog's Pull aborts on any conflict (`:489-510`).
- **Writers rebuild from scratch** and drop unknown keys (`_write_session`;
  `export_layout`, `ui/workspace.py:1016-1053`; `set_sources`, `projects.py:353-362`;
  `set_source_name`, `:383-406`). `Project.save` stamps `modified` on every save and
  writes a stale in-memory meta over a pulled file (`:200-207`).
- **Panel ids collide**: `f"{kind}-{counter}"` (`workspace.py:571-573`); two benches
  adding a chart from one base both mint `chart-N+1`.
- **Acks are ignored**: the hub refuses an equal version (`server/hub/core.py:705-709`)
  and answers `ok=True "stale/duplicate"` (`service.py:347`); `RecordSync` never reads
  the ack (`net/records.py:126-138`); replay stops at the first failure (`:188-200`).
- **Hub projects vanish on Disconnect** (`ui/hubclient.py:433-434` →
  `projects.py:851-856`).
- **Git failures are silent**: nothing probes for git; `ProjectRepo.sync` calls
  `in_conflict()`/`remote_url()` before its `try` (`projectgit.py:537-541`); a `touch()`
  inside the 30 s cooldown is dropped (`projectsync.py:141-150`); a missing credential
  runs git without one (`:199-201`); only the active project syncs on the period
  (`:166-169`).
- **Probes** (git 2.53): a per-clone `.git/info/attributes` line `-merge` keeps our bytes
  with no markers and exposes base/ours/theirs as index stages 1/2/3 (P1); the
  per-command `git -c core.attributesFile=…` behaves the same (P2); `git merge-tree
  --write-tree -z` reports conflicts without touching the working tree and honours the
  attributes (P3). Without attributes git writes `<<<<<<<` markers into the JSON. A
  *tracked* `.gitattributes` makes 1.4 benches drop a colleague's rename (the sync
  study's judge, re-run on 1.4 code); a per-clone merge keeps both renames.

#### 23.2.2 Repositories

**Project repositories** stay: one per project, provisioned by the hub in Gitea, with
`hub_cache/<id>` as the working copy of a hub project. Their rules, the hub record and
the layouts change (below).

**The Lab repository** (decision B): one per hub, the reserved hub project id
`ferrodac-lab`.

```
<Lab>/
  README.md                 the Lab's own document (people write it)
  FORMAT.md                 app-owned guide to every folder and file format (regenerable)
  lab.json                  {"format":"ferrodac.lab/1","id":"ferrodac-lab","name":…,"min_client":…}
  project.json              compat stub so 1.4 benches see a valid project; never read by new clients
  instruments/
    types/<type id>/        spec.json, README.md (document), *.pdf datasheets and manuals
    units/<unit id>/        unit.json, journal.md (document), certificates/*.pdf, photos/*
  campaigns/<campaign id>/  campaign.json, README.md (the campaign document), assets/
  systems/<system id>/      system.json, bindings.json, operations/<op>.json, README.md,
                            diagram.svg (later: a synoptic view whose element ids are track ids)
```

**Ids** are folder names: they pass `is_safe_id` (`core/wirecheck.py:40-44`), are
lowercase (Windows and macOS ignore case), at most 80 characters, and never change
(labels change). Anything that data or bindings refer to is retired, never deleted.

| Folder | Id |
|---|---|
| types | natural key: slug of the type name (`pt100-class-b`), so two benches creating it offline make the same folder and the merge reconciles its fields |
| units | `<type id>-<serial slug>`; for a connected device derived from its hardware id; else `<type id>-<6 random>` |
| campaigns | `<UTC yyyymmdd>-<6 random>` (`20261215-k3f9x2`); migrated 1.2 spans `<yyyymmdd of t0>-m<5 hex of sha1(project id)>` |
| systems | `<slug>-<4 random base32>` (`vacuum-a-k3f9`) |

**Provisioning** (ARCHITECTURAL: data model; no hub or proto code change):
- A connected new bench waits until the project watch has been quiet for 10 s (there is
  no snapshot-end marker). If no `ferrodac-lab` record arrived, it publishes
  `{id: "ferrodac-lab", name: "Lab: instruments, campaigns, systems (needs a newer
  ferroDAC)", version: 1}`. The hub's existing rules make this idempotent: an equal
  version is refused (`core.py:705-709`), the stored remote is inherited (`:737`), Gitea
  provisioning is the existing path (`server/hub/gitea.py:102-118`), and the credential
  comes from `GetGitCredential`.
- The bench clones into `<Documents>/ferroDAC/lab/<host+org key>/`. An empty remote gets a
  deterministic first commit (`FORMAT.md`, `README.md`, `lab.json`, the compat stub), so two benches
  racing produce identical files; unrelated histories merge as today
  (`projectgit.py:596`).
- No hub, or a hub without Gitea: a local Lab at `lab/local/`, with the chip `Lab not
  shared: the hub has no git server`. On the first connection to a shared Lab, the bench
  offers once to copy its local Lab in (natural keys merge; campaign ids are unique).
- A 1.4 user can delete the Lab "project" on the hub; a new bench seeing the tombstone
  republishes the index at a higher version. Gitea repos are never deleted, so no
  content is lost.
- New clients hide the reserved id from the project list and show the Lab section. 1.4
  benches list it as a project (`projects.py:813-842` has no filter); opening it there is
  harmless (at worst it commits a `sources.json`, which new clients ignore).

**The hub project record becomes an index entry** (ARCHITECTURAL: data model; no hub
code change):
- New clients apply only `id`, `git_remote` and `deleted` (plus the envelope `version`,
  `origin_id`, `created`), and use `name`/`description` only to list projects not yet
  cloned. For a cloned project the index is a **mirror derived from the merged
  `project.json`**, never applied into it, so git's merge is the only story of a rename.
- **The content mirror is mandatory until HP.** 1.4.0 and R0 benches re-apply a record
  whose version is not *lower* than theirs, an equal version included, on every snapshot
  (`projects.py:830`; unchanged on all three R0 branches), overwrite layout files from it
  and delete those it lacks (`:653-661`); their git sync then commits and pushes the
  result (`projectgit.py:367`). A new bench that stopped publishing content would see its
  git-only edit (a chart title) reverted by the next legacy reconnect, with no conflict.
  So after every push that changes `layouts/*`, `project.json` or `sources.json`, a new
  bench republishes the record at max(seen) + 1 with content from the merged tree; for
  paths it has not changed since the last record it received, it copies that record's
  content verbatim, so it never publishes content older than the record. This publish is
  also the doorbell: peers fetch at once (1-3 s).
- Otherwise it publishes only on create, share and delete; autosave, app close and the
  other bump-publish call sites stop. A refused publish (`stale/duplicate`, e.g. against
  a 1.4 autosave bump, `server/hub/core.py:706-709`) is re-derived and republished at the
  hub's version + 1, without a "superseded" message.
- R0 removes the revert at its source (§23.8.2): it never re-applies a record whose
  version equals the one this machine last applied (kept per machine, not in the tracked
  `project.json`), and never deletes a layout file with commits newer than the record's
  arrival.
- The record version moves from the tracked `project.json` into the per-clone
  `.git/ferrodac/sync.json` (this ends the "Synced with hub" commit churn); the `version`
  key left in `project.json` is typed *derived/ignore*.
- A per-machine `hub_index.json` lists hub projects offline.
- Stopping the content mirror needs a hub change first: the hub materialises project
  folders and backups with the same `apply_record` (`core.py:630-644`), so a thin record
  would empty them (HP, R5). From R1b on that mirror is a 1.4-compat artefact, not the
  backup of shared content: Gitea is (§23.8.2).

#### 23.2.3 The typed three-way merge engine

Package `ferrodac/core/sharedstate/`, Qt-free and pure (no git or I/O inside the
merge): `merge3.py`, `types.py`, `table.py` (the classification table), `canonical.py`,
`conflicts.py`, `invariants.py`, `write.py` (intents and the write guard).

`merge3(schema, base, ours, theirs, sides) -> (merged, conflicts)`. `base` is the git
merge base, i.e. the last synced commit (stage 1); `ours`/`theirs` are stages 2/3;
`sides` gives, per side, the author, bench, commit time and commit id of the newest
commit that touched the file (used only for the provisional choice and the conflict
record). Add/add uses base `{}`. Several merge bases (a criss-cross after a push race)
are folded with merge3 itself, as git's recursive strategy does.

| Type | Rule (B base, O ours, T theirs) | Conflicts? | Used for |
|---|---|---|---|
| **value** | O==T → O; O==B → T; T==B → O; else conflict | yes | names, titles, labels, comments, serials, descriptions |
| **atomic** | like value; the whole sub-object is one value, never merged inside | yes | operations, safe state, processor and detector state, uncertainty models |
| **set** | (B∩O∩T) ∪ (O−B) ∪ (T−B), stored sorted | never | favourite sources, campaign samples, `hardware_ids`, route targets |
| **map(V)** | per key: a one-sided add or delete is taken; delete vs change → conflict (the provisional value keeps the change); both present → V | via V | channel names and wiring, campaign fields, procedure params |
| **keyed(id, Item)** | a map over the id field, plus the order rule | via Item; delete vs edit | panels, processors, `sources.json` rows, procedure instances, bookmarks, certificates, binding rows, tracks |
| **order** (in keyed) | a one-sided reorder is taken; both reordered → the newer side; added items follow their predecessor on that side | never | panel order |
| **window** `{t0,t1}` | each end a value; invariants t0 ≤ t1 and a per-schema no-overlap | invariant breaks | bookmarks, binding intervals, certificate validity |
| **advisory** | a one-sided change is taken; both → the newer side, silently | never | the panel arrangement |
| **legacy** | never applied by new clients; the on-disk value is left alone; merged as advisory | never | `devices`, `dock.geometry`, `dock.window` and route targets containing `#`, in shared layouts written by 1.4 benches |
| **derived(rule)** | `max`, `min` or `ignore` | never | `modified` (max), `created` (min), format version (max), the old record `version` (ignore) |
| **immutable** | must be equal; else the file is kept twice (sibling) and listed | rare | ids, panel `kind` |
| **unknown key** | value rule; passes through | yes | fields written by a newer version |
| `_conflicts` | reserved; keyed by `field`; a removal beats an unchanged other side | never | below |

**The provisional value** while a conflict is open is the alternative of the side that
changed the file most recently (the commit time of the newest commit touching the path
since the base; ties go to the larger commit id). Both alternatives are recorded. The
rule does not depend on which bench merges, so every bench writes identical bytes
(a property test; INFERRED until built). A clock skew can pick the "wrong" side, but
only provisionally: the user decides. A file deleted on one side and edited on the
other is kept as edited, with a Keep/Delete entry ("deleted by Anna on Apparatnix").

**`_conflicts` lives in the file:**

```json
{
  "version": 2,
  "layout": {"panels": [{"id": "chart-17", "kind": "chart", "title": "P main"}]},
  "_conflicts": [
    {"field": "layout/panels[chart-17]/title", "label": "Chart \"Pressure\" > title",
     "base": "Pressure", "in_force": "P main",
     "values": [
       {"value": "Chamber pressure", "by": "Tobias", "bench": "Durga",
        "at": "2026-12-15T10:12:03Z", "commit": "ab12cd34"},
       {"value": "P main", "by": "Anna", "bench": "Apparatnix",
        "at": "2026-12-15T10:14:40Z", "commit": "9f8e7d65"}]}
  ]
}
```

- `field` is a slash path with keyed items as `[id]`; `label` is generated from schema
  hints. The entry holds nothing that depends on the detecting bench (no "detected
  by/at"), and `values` are sorted by (`at`, `commit`), so every bench writes the same
  bytes.
- Any later edit of that field by a person closes the entry (the edit is the decision;
  the dialog's choice is such an edit). A 1.4 writer that drops the block also closes it
  (§23.8.5).
- Documents and bytes cannot hold an entry. Their conflict is a committed **sibling
  file** `<stem> (conflict <author> <yyyy-mm-dd hhmm>)<ext>` (author and time of that
  side's last commit, so the name is deterministic): equally in the repo, the same on
  every bench, readable without the app.

**Unknown keys** pass through every merge and every app write: the write guard replaces
only the paths the table marks app-owned. `_conflicts` and `format` are reserved keys in
every typed file.

**Canonical JSON**: UTF-8, LF, 2-space indent, final newline, non-ASCII escaped as
`\uXXXX` like 1.4's `json.dump` defaults (`projects.py:206`) until F4, so saves that
alternate between versions do not flip `°C` and `µ` back and forth. Known keys
come in the order today's writers already use (so 1.4 and new clients produce the same
bytes and diffs stay small); unknown keys follow, sorted; maps and sets are sorted;
keyed lists are in merged order.

**Cross-file invariants**, checked on the merged tree, deterministic, written into the
`_conflicts` of every involved file:
- campaign labels are unique (compared after NFKC, casefold, inner whitespace collapsed,
  ends trimmed; retired campaigns excluded);
- a hardware id belongs to at most one unit that is not retired;
- the binding rows of one track never overlap (§23.5.2);
- a unit's type exists (a warning in the Lab, not a conflict).

**Tests that gate the engine**: idempotence merge3(B,X,X) = X; the shortcuts
merge3(B,B,T) = T and merge3(B,O,B) = O; **symmetry** (the same bytes either way round,
`_conflicts` included); no loss (every non-conflicting change kept, every conflicting
alternative recorded); unknown keys survive a merge and an app write; golden fixtures
(anonymised copies of the 19 real layouts on the dev machine); two benches against a
`file://` remote, push race included; a mixed fleet running the real 1.4 and R0
`ProjectRepo.sync` and `apply_hub_record` through reconnects, asserting that a legacy
reconnect changes no tracked file.

#### 23.2.4 The classification table

One table in `sharedstate/table.py` maps path glob → kind → schema → owner. From it the
app generates the per-clone `.git/info/attributes` managed block (`-merge` for typed
files, documents, code and bytes), the arrival dispatch, the app-owned paths for the
write guard, and the never-shared list. A CI test fails when a path the app writes into
a project or Lab folder has no row, or a `pb.Project` field has no classification (index,
write-only mirror, or none). The tracked `.gitignore` managed block keeps exactly today's
patterns (`projectgit.py:109-122`), because 1.4's `ensure_ignore` rewrites it; new
per-machine files live under `.git/ferrodac/` or in `working.json`.

**Project repository**

| Path | Kind | Schema |
|---|---|---|
| `project.json` | typed | `id` immutable; `name`, `description`, `origin_id` value; `created` min; `modified` max; `version` ignore; `git_remote` derived (non-empty wins); `favorites.sources` set; `favorites.windows` keyed(`name`) window; `filters` map; `span` value (1.2; still read by procedures, §23.7) |
| `sources.json` | typed | `sources` keyed(`key`); unknown item keys pass through |
| `source_names.json` | typed | `names` map(value): the channel-name definition (decision D) |
| `source_wiring.json` | typed | `wiring` map(value), new: one wiring note per channel (decision D). A separate file because 1.4's `set_source_name` rewrites `source_names.json` as `{"names": …}` and deletes it when empty (`projects.py:383-406`) |
| `layouts/*.json` | typed | v2 (§23.4): `panels` keyed(`id`) {`kind` immutable, `title`, `group`, `export_spec` value, `state` atomic}; `processors` keyed {`kind` immutable, `input` value, `state` atomic}; `detectors` keyed, atomic items; `routes` map(set), targets containing `#` legacy; `default_sink`, `export_default` value; `dock.workspace` advisory (Qt-private, cosmetic); `devices`, `dock.geometry`, `dock.window` legacy |
| `procedures/instances.json` | typed | `instances` keyed(`id`) {`name`, `template`, `file`, `watch`, `heading`, `doc` value; `params` map; `bindings` map(set)} |
| `procedures/**` code and templates | code | never auto-merged: both changed → keep both (sibling) and ask; the trust prompt re-asks on the new sha anyway |
| `README.md`, `docs/**` | document | the room owns the text (§23.3) |
| `FORMAT.md` | regenerable | app-owned format guide; the highest format version wins; never a room |
| `reports/procedures/**` | regenerable | the newer commit wins, logged (today's documented exception, kept) |
| `reports/**`, `media/**`, `papers/**`, anything else | bytes | keep both on a two-sided change |
| `.gitignore` | managed text | the managed block is regenerated; user lines are an ordered set (union, in order of first appearance) |

**Lab repository**

| Path | Kind | Schema |
|---|---|---|
| `lab.json` | typed | `format` max; `id` immutable; `name`, `description`, `min_client` value |
| `FORMAT.md` | regenerable | as in project repos |
| `project.json`, `sources.json` | legacy compat | never read; the newer side wins silently |
| every `README.md`; `instruments/units/*/journal.md` | document | room `ferrodac-lab::<relpath>` |
| `instruments/types/*/spec.json` | typed | §23.2.6 |
| `instruments/units/*/unit.json` | typed | §23.2.6 |
| `instruments/units/*/certificates/*` | bytes, immutable | never edited in place; same name with different bytes → keep both |
| `*.pdf`, `photos/*`, `campaigns/*/assets/**` | bytes (procedure plots: regenerable) | keep both |
| `campaigns/*/campaign.json` | typed | §23.7 |
| `systems/*/system.json` | typed | `label`, `description`, `controller`, `retired` value; `tracks`, `logic`, `permissives` keyed(`id`); `safe_state` atomic |
| `systems/*/operations/*.json` | typed | `label`, `description`, flags value; `requires`, `guards`, `steps`, `on_abort` together **atomic** |
| `systems/*/bindings.json` | typed | `bindings` keyed(`id`); interval = window; invariant: no overlap per track |

Per-machine paths: §23.4.

#### 23.2.5 Git is the only channel for definitions

**The sync loop**, for every repo (each hub project's working copy, and the Lab):
1. **Commit.** A discrete edit commits at once ("Renamed chart 'Pressure' to 'P
   main'"); a layout autosave after 30 s of quiet. Commits carry the trailer
   `Bench: ferrodac@<host>`, which conflict display uses.
2. **Fetch**: the network step, outside the repo lock.
3. **Merge** under the repo lock (milliseconds). git ≥ 2.38: `git merge-tree
   --write-tree -z HEAD FETCH_HEAD`; resolve each conflicted path by its kind;
   `hash-object -w`; build the tree; `commit-tree` with both parents; `read-tree -m -u`.
   Older git (Ubuntu 22.04 ships 2.34, INFERRED): `git merge --no-commit` with the
   attributes (no markers, VERIFIED P1), resolve from the stages, commit. Same result.
4. **Push.** If rejected, fetch and merge once more.
5. **Dispatch** the changed paths to their owners and the `_conflicts` changes to the
   conflict list.

| Kind | One side changed | Both sides changed |
|---|---|---|
| typed | taken | merge3 + invariants → canonical bytes |
| document | taken | §23.3 |
| bytes, code | taken | the newer side is provisional; the other is committed as a sibling and listed |
| regenerable | taken | the newer commit wins, logged |

The sync **never keeps ours and never aborts**. `hub_owned`/`keep_ours`
(`projectgit.py:54-89`) are deleted, and the History dialog's Pull runs the same
resolver. **Every repo syncs**, not only the active project: `git ls-remote` every 10 s
for the active project and the Lab, every 60 s for the others (cheap HTTP calls,
INFERRED). Nudges are coalesced, never dropped.

**Writing without overwriting arrivals.**
- Discrete edits are **intents**: under the repo lock the app re-reads the file, sets
  exactly the changed path, writes canonical bytes and commits (rename, description,
  bookmarks, curation, channel names and wiring, campaign/unit/spec fields, conflict
  choices). A stale in-memory copy can no longer overwrite a pulled file.
- Continuous models (the layout autosave, procedure instances) use the **three-way
  write guard**: base = what the owner last loaded or applied; mine = memory; disk = the
  file now. mine == base → no write; disk == base → write mine over the app-owned paths
  only (unknown keys, `legacy` keys and `_conflicts` survive); otherwise merge3(base,
  mine, disk), write, re-apply. A test asserts that an owner with no user edit never
  writes.
- One repo lock per working copy. Network steps run outside it, so an autosave never
  waits on the network.

**One arrival dispatcher** for every repo, fed by the automatic sync and by the manual
Pull alike (today `_on_project_synced` acts on the active project only and never
reloads layouts or meta, `app.py:955-976`):

| Path | What the owner does |
|---|---|
| `project.json` | reload `Project.meta`; refresh titles and the navigator |
| `layouts/<open>.json` | structure unchanged → patch titles and state in place; structure changed and no local edit since base → `import_layout` (`workspace.py:1079-1100`); both changed → merge, then import |
| `source_names.json`, `sources.json`, `procedures/` | as today, for every project |
| Lab rows | the instrument catalog, campaign definitions, systems (§23.5-§23.7) |
| `_conflicts` changes, sibling files | the conflict list |

**Latency**: polling gives 5-15 s (INFERRED); the content-mirror publish after a push
(§23.2.2) doubles as a doorbell, so peers fetch at once (1-3 s).

**Commit identity**: author = the git identity setting (`app.py:4561-4582`), else the
OS login (`projectgit.py:211-215`); the bench is the trailer (Q-G2).

**Later**: one working copy per project id. The default stays `hub_cache/<id>`;
"Clone" becomes "Move working copy to…"; a shared local project's own folder becomes its
working copy. This removes up to three folders per id and the clone-never-publishes
revert loop.

#### 23.2.6 Lab content

**`instruments/types/<id>/spec.json`** (`quantities` and `ranges` keyed lists;
`uncertainty` atomic; `aliases` a set):

```json
{"format": "ferrodac.instrument-type/1", "id": "pfeiffer-tpr280",
 "name": "Pfeiffer TPR 280 Pirani gauge head", "manufacturer": "Pfeiffer Vacuum",
 "model": "TPR 280", "kind": "pressure gauge head", "has_firmware": false,
 "aliases": ["TPR280", "pirani"],
 "quantities": [{"id": "pressure", "unit": "mbar", "range": [5e-4, 1000],
   "accuracy": {"stated": "±10 % of reading", "rel_pct": 10,
                "distribution": "rectangular", "source": "datasheet p. 3"},
   "uncertainty": {"type": "spec", "random": null,
                   "systematic": {"type": "rel", "rel": 0.0577}}}],
 "ranges": [], "datasheet": "TPR280-datasheet.pdf",
 "source": "built-in default (devices/uncertainty_specs.py)"}
```

`accuracy` is the human-stated bound, readable without the app; `uncertainty` is the
derived 1σ model in `core/uncertainty.py`'s own `to_dict` form (`:153-160`, VERIFIED).
Range-dependent models (Keithley 6221) go into `ranges` rows. **Precedence, applied at
acquisition** on the acquiring bench: the bound or recognised unit's
`uncertainty_override` > its type's `spec.json` > the driver's code default
(`devices/uncertainty_specs.py` stays as the factory default). The result is recorded as
the `uncertainty:<sid>` fact with `def {repo, path, commit}`, and every reader, by
channel or by track, uses the fact in effect, as today (`store/uncertainty.py:26-45`,
`core/sourceid.py:98-111`). Correcting a spec in 2027 therefore never changes a 2026
export (§20.5); re-evaluating old data with today's models is an explicit, labelled
export option. The first provisioning
exports the built-in tables as type folders; the content is deterministic, so benches
exporting at once write identical files.

**`instruments/units/<id>/unit.json`** (`hardware_ids` a set that lets the app recognise
a connected device as this unit; `certificates` keyed by `file`, validity a window;
`uncertainty_override` atomic):

```json
{"format": "ferrodac.instrument-unit/1", "id": "lsa31-23-405", "type": "lsa31",
 "serial": "23-405", "manufacturer": "", "model": "LSA31", "asset_tag": "",
 "hardware_ids": ["LSA31:23-405"], "retired": false,
 "certificates": [{"file": "certificates/2026-03-01-dkd-1234.pdf", "number": "DKD 1234",
   "issued": "2026-03-01", "valid_from": "2026-03-01", "valid_until": "2027-03-01",
   "lab": "", "sha256": "…"}],
 "uncertainty_override": null}
```

- `journal.md` is the shared device journal: a document with a room, and the one home
  for notes about the piece (`unit.json` has no notes field). App-written entries
  ("calibrated", "replaced at track …", imports) are dated blocks written as intents.
- **Recognised devices**: on connect and on every Lab change, a device whose hardware id
  is in a unit's `hardware_ids` gets the facts `instrument = <unit id>` and
  `file:certificate` (the certificate in force, with `valid_until`). Calibration facts
  come from the Lab from then on, never from the frozen `device_meta.json` (today
  `_push_device_records` merges it over the descriptor, `ui/app.py:3019-3026`). Exported
  data thus names its certificate outside systems too; `bound:` stays the mechanism for
  firmware-less parts behind a channel.
- Certificates are immutable: a correction is a new file, so a path plus its hash never
  changes meaning.
- **References from the store** have one shape, `{repo: "lab", path, sha256, commit}`.
  Git history keeps the bytes after a file leaves the working tree, so a reference never
  dangles **as long as the Lab history is preserved**: the Lab is never force-pushed or
  squashed, and Gitea is backed up (A-17, Q-I2). Removing a referenced file warns
  ("still referenced by data from 2026-03..2026-09"). Exports copy the referenced bytes
  (§20.5's freeze, kept for exports).
- Traceability ("where was serial 5678 used") comes from the binding table plus
  `unit.json` (§23.5.4).

**Import of `device_meta.json`**, once per bench, after the Lab clone reached the
remote head (VERIFIED fields: manufacturer, model, serial, firmware, cal_date, cal_due,
cal_cert, asset_tag, notes; `core/devicemeta.py:17-25`; save errors are swallowed today,
`:42-50`):
1. A dry-run preview lists the units to create or update and the journal entries to add.
2. A hardware-id key derives type and serial, hence the unit id; an instance-id key (a
   port path) creates a unit flagged "needs a serial".
3. Manufacturer, model, serial, firmware and asset tag become value fields; a different
   existing value becomes a conflict entry, never an overwrite.
4. `cal_date`, `cal_due`, `cal_cert` become a certificate row without a file.
5. `notes` becomes a journal block with id `import:<bench>:<key>` (an idempotent upsert,
   so a re-run adds nothing).
6. `device_meta.json` is left untouched; the device-meta dialog edits the Lab from then
   on. A per-machine watermark (the file's hash), not a done flag: if an older version
   changed the file meanwhile (a rollback), the changed entries become Lab edits or
   conflict entries at the next start (§23.8.3, re-entry).

`source_names.json` needs no conversion: it already is the channel-name definition and
travels only by git (`projects.py:364-406`); `source_wiring.json` starts empty. Copying
names and wiring *in effect* into the store is §23.1.5.

#### 23.2.7 Failure visibility, the git probe, MinGit

- **Find git once at startup**: `FERRODAC_GIT`, then the bundled MinGit (Windows build),
  then `PATH`; run `git --version` (≥ 2.38 → merge-tree, else the stage fallback). Every
  git call (`projectgit.py:203, 664`) uses the resolved path; `selfcheck.py` checks that
  the bundled git runs.
- `ProjectSyncService.eligible()` returns a **reason**, which drives the chip.
  `ProjectRepo.sync` never raises (`remote_url()`/`in_conflict()` move inside its
  `try`). Acks are read: a refused index publish is re-derived (§23.2.2); replay
  continues past a failing record.
- **MinGit** ships inside the Windows app folder (`packaging/ferrodac.spec`; tens of MB,
  INFERRED; GPLv2 like ferroDAC, notice included). **Unverified risk**: the injected
  credential helper is a shell function (`projectgit.py:172-176`) and MinGit may lack
  `sh`. Plan B passes the credential as `http.extraHeader` through
  `GIT_CONFIG_COUNT/KEY/VALUE` (git ≥ 2.31): no shell, nothing in argv. Verify on the
  Windows box before shipping.
- **Git becomes mandatory for shared content.** A bench without git sees hub projects as
  index entries only ("needs git to open"), and the chip says how to fix it.
- **Fleet list** (client-only): agent id → last seen `software_version`, from the device
  catalog every client already watches (`net/convert.py:118`); viewers without devices
  show as "unknown". The Sync dialog shows it, and the rollout gates read it (§23.8.4).
- **One name, two PCs**: the hub silently replaces an agent session with the same id
  (`server/hub/core.py:306-315`); a bench whose session is replaced repeatedly shows
  `another PC uses this PC's name (labor1)`.

**The Sync chip** (status bar; silent while all is well; the navigator also shows a
small per-project mark from `sync.json`):

| State | Text |
|---|---|
| decisions open | `3 decisions waiting` (opens the dialog) |
| offline | `offline: 5 changes not shared yet` |
| git missing | `Files not syncing: git is not installed` (with the fix) |
| no credential | `Files not syncing: the hub gave no git credential` |
| no Gitea | `Lab not shared: the hub has no git server` |
| failing | `sync failing for "Furnace": <git's reason>, since 10:12` |
| old hub | `This hub is older than this app: campaign windows and device facts are not shared. Upgrade the hub.` |
| store-less hub | `the hub keeps events only in memory` |
| clock | `this PC's clock is 3 min behind the hub` |
| integrity | `log integrity error (writer s-…); see the log` |
| name clash | `another PC uses this PC's name` |

#### 23.2.8 The conflict dialog (one list for the store and for git)

Model: `{source: live|git, record or path, field, candidates [{value, by, bench, at}],
kind}`. The engine's conflict cache (`.git/ferrodac/conflicts.json`) and the log fold's
conflict index feed the same list.

```
 Changes from other benches need your decision
 ---------------------------------------------------------------------------
 While this bench was offline, the same things were changed here and on
 another bench. Everything else was merged. Pick what to keep.

 Project "Furnace" > layout "Main" > chart "Pressure" > title
   ( ) Chamber pressure        you, Durga, today 10:12
   (o) P main                  Anna, Apparatnix, today 10:14   <- in use now
   ( ) Other: [                          ]

 Tag "Bake start" > label
   ( ) Bake start 200 °C       you, Durga, today 09:40
   (o) Bake start (200 °C)     Anna, Apparatnix, today 09:52   <- in use now

 Document campaigns/20261215-k3f9x2/README.md
   Both versions are kept: README.md (in use) and
   "README (conflict Anna 2026-12-15 1014).md".
   [Compare]  [Keep this one]  [Use the other]  [Merge by hand...]

 Campaign label "A-26-334" is used twice (made on Durga and Apparatnix offline)
   [Merge into one]   [Rename this one: ________ ]

                                    [Decide later]   [Apply my choices]
```

- It opens by itself only on a bench whose own edit is among the alternatives (matched
  by any of its writer ids, its commit author or bench trailer), after the first sync or `caught_up`
  that follows a connect, at most once per session per conflict. Other benches see the
  chip count (Q-G1). Offline it never opens. Mounted imports never raise it.
- A choice is an intent: in git it writes the chosen value, deletes the entry, commits
  "Resolved: <label>" and pushes; in the store it is an `edit` whose `base` lists every
  head. The first resolution on any bench ends the conflict everywhere within seconds;
  two simultaneous resolutions form a new conflict.
- *Decide later* keeps the provisional value and the chip keeps counting. Until a
  decision, procedures and exports read the displayed value, and the export manifest
  marks `conflicted: true`.
- Live-tier specials: delete vs edit ("Edited on Durga after Apparatnix deleted it"
  [Keep deleted] [Restore]); a facts ambiguity is an inspector warning, no pick;
  campaign End cases (§23.7).
- **Control safety rule**: provisional values are not authoritative for control. An
  operation, safe state, permissive or actuator binding with an open conflict is **not
  runnable and not approvable** (the engine exports `open_conflicts(repo, path)`;
  §23.6 enforces it).

### 23.3 Documents

- **The room owns the text; git carries the file and never merges a document by
  itself.** Documents are the project `README.md` and `docs/**`, and in the Lab every
  `README.md` and `instruments/units/*/journal.md`. All are `-merge` per clone.
- **Lab rooms** are `ferrodac-lab::<relpath>`. The hub already accepts any safe relpath
  (`server/hub/core.py:815-837`, VERIFIED); only the client changes (`doc_room_relpath`
  accepts only the README and `docs/**`, `projects.py:299-337`; collaboration is offered
  only for the active project's documents).
- Each clone records in `.git/ferrodac/docs.json` the sha256 of the text it last
  materialised from each room.
- **Git sees both sides changed a document**: identical texts → nothing. This bench is
  in the live room → the room's current text is the result (benches in the same room
  converge, because they all materialise the room). Otherwise the newer side is
  provisional and the other side's text is committed as a sibling markdown file
  (`README (conflict Anna 2026-12-15 1014).md`), listed with Compare / Keep this one /
  Use the other / Merge by hand. Deleting the sibling closes the conflict.
- **Joining a warm room whose text differs from the local file** (this replaces today's
  clearing of the editor, `ui/web/src/main.js:663-675`): the file's sha equals the last
  materialised sha → the file is just older, take the room's text. The room's text
  equals the last materialised text → only the file changed, push it into the room as an
  edit. Both changed → the room stays in force, the local text becomes a sibling and a
  dialog entry. No hub change and no Python Yjs: the logic sits in the JS and the bridge.
- **First join after the upgrade** (no `docs.json` entry yet; a cold room replays a
  persisted `.ycrdt` baseline that can be weeks older than the file,
  `server/hub/core.py:852-860`): room text = file → record the sha; the room text equals
  a committed version in the file's history → the room is older, push the file into it;
  the file is unchanged since HEAD and the room text is not in its history → take the
  room; otherwise → a sibling. The dry run lists the documents that would get one.
- **App-written blocks** (procedure results, journal imports, "replaced at track …") are
  intents: an upsert of a block by its id (`procedures/docsection.py:238`) on the latest
  text, through the room when it is live on this bench, otherwise as a read-modify-write
  on disk under the repo lock. Never a git merge. How several benches' pending blocks
  reach one campaign document belongs to the campaign rewrite.
- Rejected: git's `merge=union` for journals. It works (VERIFIED P4), but it is git
  merging a document by itself, and its line order depends on the merging bench.
- Left open: the hub's durable `.ycrdt` baseline is a second durable copy of the text.
  Tying it to the git file's hash would be a hub change; not proposed.

### 23.4 Per-machine state

Never synced; classified explicitly in the table (§23.2.4).

| Where | What |
|---|---|
| `<project>/working.json` v2 (already ignored by every version, `projectgit.py:115`) | per layout: devices and options, window geometry and the outer dock state, routes into device sinks; the active-layout pointer |
| `<project>/procedures/local.json` | enable switches and the run log (unchanged) |
| `.git/info/attributes` | generated from the table, per clone |
| `.git/ferrodac/sync.json` | index version, last synced commit, last result and reason, unpushed changes, migration watermarks |
| `.git/ferrodac/docs.json`, `conflicts.json` (a rebuildable cache), `backup/` | §23.3, the chip, migration bundles |
| `<Documents>/ferroDAC/hub_index.json` | hub projects listed offline |
| `<data root>/rebuildable/fold-<stream>.json` | the log checkpoint (deletable) |
| `<data root>/state/own-logs.json`, `<data root>/ferrodac.lock` | own-log high-water marks (never delete), the process lock (§23.1.6) |
| `<config>/systems/recovery/<system>.jsonl`, `<config>/systems/approved.json` | §23.6 |
| settings: install id (with the OS machine id it was minted on); "your name" | §23.0.1, §23.1.6, Q-G2 |
| QSettings, `registry.json`, secrets, `connectors.json`, `tag_view.json`, timeline state, extensions | unchanged |
| `~/.config/ferroDAC/device_meta.json` | legacy; read after the import only for re-entry |

**The data root README.** The app maintains `<data root>/README.md`: every folder and
file, its home and tier, and whether it may be deleted. `rebuildable/` may.
`hub_cache/<id>/` is the working copy of a hub project and **holds unshared work** (the
UI says so too); after E1, `tags.json` and `samples.json` are "frozen on <date>; the
catalog is `store.zarr/logs/tags`". VERIFIED: the root already mixes `hub_cache/<uuid4>`,
`projects/`, `store.zarr`, `tags.json(.bak)`, `samples.json`, `tag_view.json`,
`projects.json`, library and video, with no guide.

**The layout split** (ARCHITECTURAL: storage format).

Shared `layouts/<name>.json` v2:

```json
{"version": 2,
 "layout": {"panels": [{"id": "chart-r3f9x2a1", "kind": "chart", "title": "Pressure", "state": {}}],
            "detectors": [], "processors": [],
            "routes": {"<source key>": ["chart-r3f9x2a1"]},
            "default_sink": "chart-r3f9x2a1", "export_default": {}},
 "dock": {"workspace": "<base64 panel arrangement>"}}
```

Per machine, `<project>/working.json` v2. The v1 top-level keys stay for the active
layout, so a downgraded 1.4 install still restores:

```json
{"version": 2, "devices": [], "layout": {}, "dock": {}, "active_layout": "Main",
 "machine": {"layouts": {"Main": {
   "devices": [],
   "dock": {"geometry": "<base64>", "window": "<base64>"},
   "sink_routes": {"<source key>": ["<device uuid>#ref_pressure"]}}}}}
```

- **Shared**: panels (title, kind, group, state, export spec), processors, detectors,
  chart routes (targets that are panel ids), `default_sink` (a chart panel id,
  `workspace.py:400`), `export_default`, and the panel arrangement (advisory;
  `dock.workspace` is Qt's private `saveState()` blob, cosmetic and safe to delete, as
  `FORMAT.md` says: panels, routes and states define the layout).
  **Per machine**: the device list and options, window geometry and outer dock state,
  routes into device sinks (a target containing `#`, `workspace.py:1238, 1383`), the
  active layout. New benches read sink routes only from `working.json`; those 1.4 benches
  keep writing into shared files are `legacy` until F4 (1 of 23 shared layouts on the dev
  machine has one, reviewer count). Procedure sinks already stay out of layouts
  (`workspace.py:1037-1040`).
- **A bound shared layout** is offered in the F2 preview (default: keep the working
  session per machine). If accepted, content that exists only in `working.json` becomes
  `layouts/Main.json`, but only after a successful fetch shows the remote has no layouts;
  otherwise `layouts/<bench name>.json`. Two benches therefore never add/add one layout
  file with unrelated panels.
- **Unique panel ids** for new panels: `<kind>-<8 chars>`, the random part starting with
  a letter (`chart-r3f9x2a1`). Existing ids are kept (processor ids feed source keys);
  display titles still count ("Chart 3"). 1.4 imports such ids: `_bump_counter` ignores
  non-numeric tails (`workspace.py:674-678`, VERIFIED); an all-digit tail would have
  pushed the counter, hence the leading letter.
- `devices`, `dock.geometry`, `dock.window` and `#` route targets written into shared
  files by 1.4 benches are `legacy`: neither applied nor removed until the fleet flag
  (§23.8). A file 1.4 saved back as version 1 is read with the same schema; `version` is
  derived max, so the next new save writes 2.
- **Behaviour change** (sign-off needed, Q-F2): opening a colleague's layout no longer
  adopts their devices (`registry.adopt`) or their window geometry.

### 23.5 Identity: instruments, acquisition channels, tracks, bindings

#### 23.5.1 Three identities and one table

The store keys data by acquisition channel `<device uuid>/<source id>`
(`core/reading.py:70-73`), and the uuid is minted **per machine**
(`core/identity.py:14-18`). That key is the raw truth, but it answers "which DAQ input",
not "which sensor" or "which point of my chamber". Two everyday events show the
difference: a gauge head is replaced (same channel, different sensor and certificate);
the controller moves to another PC (a new channel, the same sensor).

| Identity | What | Where |
|---|---|---|
| **Instrument** type / unit | a model ("Pfeiffer PKR 251", generic "PT100 class B") / one physical piece with a serial, firmware-less parts (gauge heads, thermocouples) included | Lab `instruments/` |
| **Acquisition channel** | `<device uuid>/<source id>`, today's store key. Raw data is immutable and **never re-keyed** | store |
| **Track** | a meaningful point in a system, `<system id>/<track id>` (`vacuum-a-k3f9/gauge1`); kind **measure** or **actuator** (a command point plus its readback). It holds **no data**; as a series its key is `track:<system id>/<track id>` | Lab `systems/<id>/system.json` |

```
INSTRUMENT (type | unit) ──┐
                           ├── BINDING row [from, to) ──► TRACK  vacuum-a-k3f9/gauge1
ACQUISITION CHANNEL ───────┘                              (series key track:vacuum-a-k3f9/gauge1)
<uuid>/ch3  (raw, immutable)
```

Track ids are slugs, unique within their system and never renamed (rename the label).
A system or track is retired (`"retired": true`), never deleted,
once data or bindings refer to it.

#### 23.5.2 `bindings.json`

```json
{"format": "ferrodac.bindings/1",
 "bindings": [
  {"id": "b-7qx2m", "track": "gauge1",
   "from": "2026-03-01T09:00:00Z", "to": "2026-11-20T14:30:00Z",
   "channel": {"key": "3f2c9a10-…/ch3", "bench": "ferrodac@labor1", "label": "TPG 256 A #1 · ch3"},
   "instrument": {"unit": "pfeiffer-pkr251-44012345"},
   "reason": "initial setup", "by": "Tobias"},
  {"id": "b-k29fa", "track": "gauge1", "from": "2026-11-20T14:30:00Z", "to": null,
   "channel": {"key": "3f2c9a10-…/ch3", "bench": "ferrodac@labor1", "label": "TPG 256 A #1 · ch3"},
   "instrument": {"unit": "pfeiffer-pkr251-44019876"},
   "reason": "head replaced after bake-out leak", "by": "Anna"},
  {"id": "b-v3n8c", "track": "vent_valve", "from": "2026-12-01T08:00:00Z", "to": null,
   "sink": {"key": "a91e44c2-…/vent", "label": "LSC #12 · Vent valve"},
   "channel": {"key": "a91e44c2-…/vent_open", "label": "LSC #12 · Vent valve open"},
   "instrument": {"type": "ferrovac-vent-valve-dn16"}}]}
```

1. Intervals are half-open `[from, to)`; `to: null` means "until further notice". The
   file uses ISO-8601 UTC, memory uses epoch seconds. A sample taken exactly at a swap
   belongs to the new row.
2. **Per track, rows never overlap** (a post-merge invariant; a violation becomes a
   `_conflicts` entry). Gaps are allowed: the track is unbound there.
3. `channel.key` and `sink.key` are exact store keys. `bench` and `label` are advisory
   (for people and the "device moved" hint) and never used to resolve.
4. `instrument` is `{"unit": id}` or `{"type": id}` (a unit implies its type). Missing →
   exports say "instrument not declared". A binding may point to a type until its units
   exist.
5. An optional `map` translates track values to sink and readback values
   (`true` ↔ `"OPEN"`). `transform` (scale/offset, a type's curve) is **reserved**: a
   client that does not understand a row's transform serves a gap plus a problem, never
   untransformed numbers.
6. **Corrections edit rows; data is never rewritten.** The git history is the audit
   trail of corrections; `reason` and `by` are advisory. Deleting a row makes the track a
   gap there.
7. One channel may feed tracks in several systems (a shared gauge). Within one system,
   one channel on two tracks at the same time is a lint warning.

#### 23.5.3 Editing

- **Systems ▸ New system…** creates the folder; **+ Track** in the overview adds a
  measure or actuator track.
- **Bind…** offers pick lists: the channel (local devices, hub devices and historic
  channels, filtered by a compatible unit dimension); the instrument (units of the
  track's type first, then **+ New instrument…**, which creates the unit folder); `from`
  (now, or a picked time).
- **Replace sensor at \<track\>…** (from the overview, a track's menu, or a chart
  right-click at a time): in **one commit** it closes the open row at T and opens a new
  row at T (the same channel by default; the new unit is asked for), and it drops a tag
  of kind `binding` (origin user) at T.
- **Where is this channel used?** on a source card shows the reverse lookup.
- **Device moved hint**: a device appears on another bench under a new uuid, and one of
  its hardware ids belongs to a unit bound through the old uuid → the binding editor
  offers "re-bind from now". Never automatic.
- Past rows are edited in a table view. In a system with a controller, every row edit
  (Replace sensor included) is refused while an operation runs and needs approval on the
  controller bench (§23.6.8).

#### 23.5.4 Reverse lookups and certificate validity

`InstrumentIndex` (Qt-free, in memory, stateless, rebuilt from the Lab folders on every
change) answers usage by unit, type, channel or track, and splits each usage interval by
certificate coverage:

> PKR 251 s/n 44012345 · Vacuum system A / Chamber pressure · 2026-03-01 → 2026-11-20 ·
> certificate C-1234 valid 2026-01-10 → 2027-01-10 ✓

A gap or an expired span is flagged. Control verb `instrument.usage {unit|type|channel}`
(scope read).

#### 23.5.5 Serving a track: the resolver

- **`SeriesResolver`** (Qt-free, `ferrodac/systems/tracks.py`) has the `store.Resolver`
  interface (`coverage`, `knows`, `query`, `read_raw`, `read_raw_strict`,
  `read_raw_trace(_strict)`, `query_trace`, `source_dtype`). A `track:` key goes to the
  TrackResolver; every other key passes unchanged to today's Resolver
  (`store/resolver.py`). Everything that holds the Resolver today (ChartFeed, export,
  replay, the procedure services, `source.read`) gets the SeriesResolver. Channel keys
  see no change.
- `segments(track, t0, t1)` returns `[(a, b, row)]` from the binding snapshot.
  `read_raw` concatenates `read_raw(row.channel.key, a, b)` per segment with the
  existing half-open seam rule (`resolver.py:181-219`). Each segment is converted from
  the channel's unit *at that time* (the `unit:<src>` fact, as `store/export.py:105`
  reads it) to the track's declared unit (`core.units.convert`); an unconvertible
  segment becomes a gap plus a problem.
- `query` (display) does the same and inserts a **NaN break** wherever the channel or
  instrument changes, so no line joins the old sensor to the new one. The chart draws a
  **provenance pin** there (tooltip: unit, serial, channel, certificate validity). Same
  quantity and unit → a pin; a unit or quantity change → a hue change (§7.4's hue rule).
- `coverage` = ⋃ (coverage(channel_i) ∩ [from_i, to_i)). `provenance(track, t0, t1)`
  returns the rows with their certificate coverage, for exports and tooltips.
- **σ per segment** is the `uncertainty:<sid>` fact in effect when the segment was
  measured, exactly as for a channel read (§23.2.6), so one sample has one σ whether it
  is read by channel or by track. Data without a declared instrument behaves as today.
- **Live**: a `LiveAliasIndex` maps each channel key to the track keys of its open rows.
  ChartFeed's live forward (§22 I-7) and the ControlTap (§23.6.7) use it. A binding
  change triggers §22's "spec changed → reconcile" for the affected curves.
- **Snapshots**: the binding index is immutable and rebound atomically on a Lab change,
  like `Resolver.tiers` (`resolver.py:80-95`), so worker reads never see a half-edited
  table.
- **Export**: a track's column is named by the track, with a provenance block per
  segment (channel, device label, unit and serial, type, certificate path and sha256,
  Lab commit, and the as-believed mismatch flag of §23.5.6).
- **Names**: a track series shows the track label, a channel the project's channel name;
  Rename on a bound channel asks which of the two to change.
- Procedures and processors routed from a track read the stitched series, so a sensor
  swap no longer breaks them. The hub tier needs nothing new: stitched reads go through
  the per-channel resolver, which includes the hub tier.

#### 23.5.6 What the store records (as believed at measurement time; decisions C and D)

On the acquiring bench, `app._push_device_records` (`ui/app.py:3010-3043`) gains one
fact per bound source:

```
bound:<source id> = [{"system", "track", "binding", "unit", "type",
                      "cert": {"repo", "path", "sha256", "commit", "valid_until"}}]
```

- It rides the `facts` stream (§23.1.5) and is dual-written into the `devices/<id>`
  attrs while those are kept. Readers look fields up by name (`store/export.py:105`,
  `store/uncertainty.py:33`), so older readers ignore it (VERIFIED by grep). The rate is
  low.
- It answers **"what did the bench believe at T"**; the resolver serves the **current**
  table. An export flags a difference ("binding corrected after measurement; see the Lab
  history").
- Certificate bytes are not copied into Zarr: path + sha256 + commit name an immutable
  git blob (§23.2.6).
- History from before the upgrade has no `bound:` record; an export says "binding
  declared after measurement" instead of inventing one.
- Decision D, the same way: `name:<sid>` and `wiring:<sid>` are copied from the
  project's `source_names.json` and `source_wiring.json` with `def {repo, path, commit}`.

#### 23.5.7 Reservations the foundation makes now

| # | Reservation |
|---|---|
| 1 | Lab paths `systems/<id>/{system.json, bindings.json, operations/, README.md}`; in `unit.json`, `hardware_ids` and `certificates[]` with sha256 and validity dates |
| 2 | Merge engine: atomic bodies for operations and safe state; window rows with a per-key no-overlap invariant; unknown fields pass through; the `open_conflicts()` hook so a control file with `_conflicts` is never runnable or approvable |
| 3 | The series namespace `track:<system>/<track>`; no device id may start with `track:` or `system:`; every key consumer (ChartFeed, export, replay `replay_source_keys`, procedure sinks, curation) receives a resolver object, never `store.Resolver` directly |
| 4 | Tags: origin `system` (already on the wire); kinds `operation`, `operation-step`, `control`, `binding`; ref dimensions `system`, `operation`, `track`, `unit` (only the client-side `REF_DIMS` check changes, `ui/appcontrol.py:210, 361`; `refs` is a repeated string on the wire, `net/convert.py:277, 294`) |
| 5 | Facts fields `bound:`, `name:`, `wiring:`, `project`, `instrument`, `file:<role>`, documented in the store README (which also says that tracks are views and are not stored) |
| 6 | The write contract: `Origin` on `LaneOp` and on every write API; the `WritePolicy` hook in `_write_confirmed` on the lane thread; `WriteOutcome`; `core.errors.WriteRefused`; strict setpoints; the readback declaration; `manager.write` never silent |
| 7 | The ControlTap at `Engine._ingest`, with monotonic arrival stamps |
| 8 | System identity `uuid5(NS_FERRODAC_SYSTEM, "system:" + id)`; driver name `system`; instance id prefix `system:`; the controller is an install id (known locally, offline too), the hostname only its label |
| 9 | Startup order: the SystemService loads the local Lab definitions and the recovery log and installs permissives and recovery leases **before** the session restore, routes, `apply_saved_outputs` and the hub agent |
| 10 | One new step kind per release, gated by `format`; an unknown step kind makes the operation not runnable, never skipped |

### 23.6 Systems and the control plane

#### 23.6.1 Is the command plane robust enough? (the assessment)

VERIFIED by reading the code and by probes P1-P8 and a hub probe, with fakes and an
isolated configuration.

**Not yet. The single-device layer is sound and is the substrate; everything above one
write is missing. A guarded multi-device operation is not safe to offer on today's
code.**

Sound today:
- One ordered lane per device, so writes to one device run in order on one thread
  (`core/devicelane.py`). A sync write is never merged with others and returns
  `(ok, detail)` (`core/manager.py:761-782`). Non-sync writes do merge (P4: setpoints
  2, 3, 4 send only 4; a valve True then False sends only False), so a sequence must use
  sync writes. The lane is bounded at 256 ops with a visible rejection
  (`devicelane.py:138-145`).
- Values are coerced before the driver; a bad value never reaches it
  (`core/base.py:350-361`, `core/sinkvalue.py:136-152`; P7).
- A command not started by its deadline is reported "not applied"; one already running
  "may yet apply" (`devicelane.py:186-245`; P6). Honest, but only as text.
- Firmware refusals raise errors (LSA3.1 `OUTP ERR`, `devices/lsa31.py:535-539`; LSC
  `=ERR`, `devices/lsc.py:586-595`; BPG400 degas precondition,
  `devices/inficon_bpg400.py:668-672`).
- Restoring a session never writes outputs; applying saved outputs needs an operator
  confirm and runs setpoints before toggles (`manager.py:1010-1185`,
  `ui/docks.py:605-616`).
- The operator-prompt channel works, with the hub relay: first responder wins, a
  critical prompt never proceeds by itself, every answer leaves an `answered_by` tag
  (`core/interaction.py:28-55`, `ui/interactions.py:71-220`, `ui/app.py:1695-1880`). For
  control questions it is not enough yet (G12).

Missing for a system operation:

| # | Gap | Evidence |
|---|---|---|
| G1 | **No actuating sequencer.** Procedures only read and report: they work in data time, have no write, re-run a failed or interrupted run on the next firing, and depend on the active project and the store | `procedures/runner.py:15-27, 240-250, 584-592`; `procedures/context.py:1-20`; P8 |
| G2 | **No ownership.** The UI, routes, derived processors, the local API, any hub viewer and `apply_saved_outputs` converge on the lane with no owner | P5: two writers on one valve applied `[True, False, False, False, True]`; `LaneOp` has no origin (`devicelane.py:89-110`) |
| G3 | **No generic confirmation.** `write_confirmed` defaults to `write` (`base.py:363-371`); only BPG400 and QMS200 verify; the LSC seeds sink state at connect and never updates it (`lsc.py:857-865`); the TPG256A has no readback; setpoints are **clamped**, not refused (`sinkvalue.py:116-121`); a write on a never-connected device caches True | P2: an instrument that ignores the write still returns OK; P3: 50 V against a max of 10 gives 10.0; P1 |
| G4 | **No safe state and no abort path**; a write already running cannot be cancelled | — |
| G5 | **No continuous guards and no cross-device interlock**: "interlock" appears nowhere in `ferrodac/` | grep |
| G6 | **No operation recovery log**: nothing to recover from after a crash | — |
| G7 | **No durable command audit**: no tag for any sink write; sink values never reach the store (`app.py:3010-3043` pushes only σ and unit) | — |
| G8 | **The hub leg is too weak for step-by-step control**: an Ack means only "accepted" (`net/agent.py:370-376`); the hub waits 10 s (`server/hub/core.py:53`) while a QMS write may take 15+15 s (`devices/qms200.py:110-111`); the agent queue holds 64 and drops the oldest (`server/hub/service.py:57`, `core.py:76-90`), and a dropped command is reported to the viewer as "may still complete"; `CommandRequest` has no operator identity and no retry key (`data_plane.proto:427-437`); auth is allow-all over insecure gRPC (`service.py:6-8`, `net/session.py:125`); the bench runs any viewer's command (`ui/hubclient.py:692-702`) | hub probe |
| G9 | **Silent paths**: `manager.write` to an inactive device returns None (`manager.py:756-758`); a remote write while disconnected returns silently (`ui/workspace.py:2061-2064`); a local-API `sink.set` to a remote sink returns ok before any Ack (`ui/appcontrol.py:1006-1020`); remote failures show 8 s on the status line | P7 |
| G10 | **`latest()` depends on the GUI thread**: it updates only when the GUI QTimer drains the bus (`core/engine.py:103-118`, `core/bus.py:216-236`) | — |
| G11 | **Hardware for the vent example**: the Edwards nEXT driver is read-only by construction (`devices/edwards_next.py:39-41`); Shelly relays are skipped (`devices/shelly_cloud.py:158-160`); valves are reachable only through LSC firmware sinks or a Python device | — |
| G12 | **Prompt authority and typing**: every prompt is mirrored to the hub and any hub viewer or local-API connector may answer it, first responder wins; hub answers skip the kind check; a response with no value, or a trigger, arrives as True; the LSC maps any truthy answer to "yes". LSC firmware confirms are exposed today | `ui/app.py:1680-1686, 1773-1777`; `ui/appcontrol.py:30-51` (`_coerce_answer`, local API only; replaced in 1.4.1 by `core/interaction.py` `coerce_answer` for every surface, so the typing half of G12 is closed — who may answer stays open), `:1720-1735`; `net/agent.py:396-402`; `devices/lsc.py:1081-1082` |

**Verdict.** Build a bench-local, Qt-free operation runner on the sound lane layer, with
leases, typed outcomes, readback confirmation, live guards, a safe state, a journal and
audit tags. Never drive steps over the hub: in v1 viewers watch and abort; start,
operator answers and recovery happen at the controller bench, which also makes G8 touch
only the idempotent Abort. Type every prompt answer (R0). Keep safety interlocks in
firmware or hardware. All client-only for v1 (no hub or proto change); the hub hardening
for G8 is ARCHITECTURAL and comes in R5 with RBAC, together with remote start (§23.9,
Q-C3).

#### 23.6.2 What users will see

- **Systems in the navigator.** "Vacuum system A" opens an **overview panel** (also
  placeable in any layout): the tracks with live value, age and the
  instrument behind each ("Chamber pressure 2.3e-7 mbar · PKR 251 s/n 44019876"); valves
  and pumps with their **real** state from the readback (amber when command and readback
  disagree); the operations ("Pump down", "Vent chamber"), each greyed with a one-line
  reason when it cannot start ("Turbo must be below 50 Hz").
- **Running.** Press "Vent chamber" and confirm; the dialog lists the steps, the start
  conditions and what happens on abort. While it runs: the step list with the current
  step, elapsed time and step timeouts; operator questions inline ("Is the dry N2 supply
  open?"); an **Abort** button that is always visible, and a toolbar "Abort all
  operations" whenever anything runs.
- **Locked while running.** Clicking the vent valve in the device settings says *"held
  by Vacuum system A · Vent chamber (step 3/6). Abort to release."* Routes into that
  device pause and stay paused until re-armed, and other PCs get the same refusal.
- **Standing rules.** "The vent valve opens only when the turbo is below 50 Hz" refuses
  that write from **any** path, with the reason.
- **When something goes wrong** (a valve does not confirm within 5 s or moves without
  a command, the gauge stops reporting, a device disconnects, someone presses Abort) the operation stops and runs
  the system's **safe state**. The timeline gets tags for start, steps, abort and result,
  with who started it.
- **After a crash** nothing continues by itself: *"Vent chamber was interrupted at step
  6 'Open vent valve' (outcome unknown) at 14:02"*, with **Run safe state**,
  **Re-check and resume from step 6**, **Release, I will handle it**.
- **From another PC** you see the same panel and can always **Abort**. Starting,
  answering an operation's questions and recovery happen at the controller PC in v1
  (Q-C3).
- **Sensor swaps** keep the curve (§23.5).

#### 23.6.3 Requirements

| # | Requirement |
|---|---|
| C1 | An operation executes only on the **controller bench**, the one that owns the system's actuators. **No step crosses the hub**; in v1 viewers watch and abort, and start, answers and recovery are local |
| C2 | **At most once**: never re-run by a trigger; a restart never resumes by itself |
| C3 | **Live**: reads live readings with a staleness bound; independent of the active project, the timeline position, the durable store and the GUI thread |
| C4 | Start conditions are checked on fresh data at start and again once control is acquired; a resume re-checks the mid-run state |
| C5 | Every actuation has a **typed outcome** (applied / not applied / unknown) and is **confirmed** against a readback within a timeout. Unknown → abort; only compensation toward a safe value is retried |
| C6 | **Continuous guards** over declared step ranges; a violation or a stale input → abort |
| C7 | **Exclusive ownership** of the involved devices (leases) and of the states the run relies on (holds); other writers are refused visibly; routes pause until re-armed; an uncommanded change aborts |
| C8 | **Abort** from any surface at any time leads to a defined **safe state**; a write already running is waited for (bounded), and compensation is retried until confirmed |
| C9 | Operator confirmations go through the prompt channel, typed, and are answered only at the controller bench in v1; critical prompts never proceed on their own |
| C10 | A durable per-machine **recovery log**; after a crash the run is "interrupted" and the operator decides |
| C11 | An **audit trail** as live, shared tags: who, what, when, outcome |
| C12 | Definitions are readable, versioned in the Lab and checked statically; **any change to a controlled system needs approval on the controller bench**; a run uses only the resolved snapshot it started with |
| C13 | **Standing permissives** on actuators apply to every write path |
| C14 | Every failure is visible; nothing is dropped silently |
| C15 | An honest **safety boundary** (§23.6.15) |
| C16 | The controller PC stays awake while a run or a recovery lease exists |

#### 23.6.4 Architecture

```
 Lab repo (git)                         CONTROLLER BENCH (owns the devices)
 systems/<id>/system.json   ──load──►  SystemService (Qt-free, ferrodac/systems/)
              bindings.json             ├ BindingIndex · InstrumentIndex · LiveAliasIndex
              operations/*.json         ├ PolicyRegistry ──► DeviceManager write policy (leases, permissives)
                                        ├ OperationRunner (one thread per run, one run per system)
                                        │    reads  ControlTap (at Engine._ingest; GUI-independent)
                                        │    writes manager.write_outcome(origin=operation) ─► DeviceLane ─► driver
                                        │    asks   SystemDevice.ask ─► PendingInteractions ─► hub prompt relay
                                        │    tags   SystemDevice.emit_tag ─► tag log ─► hub
                                        │    logs   Recovery log <config>/systems/recovery/<id>.jsonl (fsync)
                                        └ SystemDevice (driver "system") ─ catalog · readings ─► hub ─► viewers
 VIEWER PC: overview widget (read-only) ── Command(abort) ──► hub ──► agent ──► SystemService.abort
```

#### 23.6.5 `system.json`

```json
{"format": "ferrodac.system/1", "id": "vacuum-a-k3f9", "label": "Vacuum system A",
 "description": "UHV chamber with load lock, Labor 1", "retired": false,
 "controller": {"install": "i-q7m2x8k3", "label": "Labor 1 PC (labor1)"},
 "tracks": [
  {"id": "gauge1", "label": "Chamber pressure", "kind": "measure", "unit": "mbar"},
  {"id": "turbo_speed", "label": "Turbo speed", "kind": "measure", "unit": "Hz"},
  {"id": "vent_valve", "label": "Vent valve", "kind": "actuator", "value": "toggle",
   "states": {"open": true, "closed": false}, "confirm": {"timeout_s": 5, "max_age_s": 3}},
  {"id": "iso_valve", "label": "Isolation valve", "kind": "actuator", "value": "toggle",
   "states": {"open": true, "closed": false}, "confirm": {"timeout_s": 8, "max_age_s": 3}},
  {"id": "turbo", "label": "Turbo pump", "kind": "actuator", "value": "toggle",
   "states": {"on": true, "off": false}, "confirm": {"timeout_s": 15, "max_age_s": 5}}],
 "logic": [
  {"id": "at_atmosphere", "label": "At atmosphere", "expr": "gauge1 >= 950"},
  {"id": "turbo_stopped", "label": "Turbo stopped", "expr": "turbo_speed < 50"}],
 "permissives": [
  {"id": "no-vent-while-spinning", "track": "vent_valve", "to": "open",
   "require": "turbo_stopped and iso_valve == \"closed\"", "max_age_s": 5,
   "message": "Turbo below 50 Hz and isolation valve closed before venting"}],
 "safe_state": [
  {"id": "close-vent", "do": "set", "track": "vent_valve", "value": "closed"},
  {"id": "close-iso", "do": "set", "track": "iso_valve", "value": "closed"}]}
```

- An actuator track's **series is its readback**: charting `vent_valve` shows the valve
  position. Commands go to the sink named in its binding.
- `confirm`: toggle and enum → the readback equals the command; setpoint →
  `|readback − value| ≤ tolerance`, where the readback is the controller's setpoint
  readback, *not* the process value (reaching a temperature is a separate `wait_until`).
- A named controller requires a `safe_state` (a static check).
- A **monitoring-only** system (no controller, no actuators) has no system device; its
  tracks and logic work everywhere.

#### 23.6.6 The system device

- A `BaseDevice` subclass with driver `system`, created **only on the controller
  bench** (where `controller.install` equals this bench's install id), and only after
  the `controller` field is approved there. It is added through
  `manager.add_user_device` (`core/manager.py:592-612`) with a preset uuid
  `uuid5(NS_FERRODAC_SYSTEM, "system:" + id)`; a preset uuid skips registry minting
  (`:604-607`), so every bench and the hub agree on one id. After a controller change the
  old controller keeps its device and leases until its runs end and it releases them. It
  gets the tag and prompt channels like any device (`:493-503`).

| It exposes | What | Why |
|---|---|---|
| fact sources (stored and uploaded like any device; 1 Hz and on change) | per operation `op.<id>.state` (0 idle, 1 starting, 2 running, 3 reserved, 4 aborting, 5 needs recovery; the legend is also a fact on the device and in the store README), `op.<id>.step` (1-based, 0 = none), `op.<id>.ready` (the controller's verdict on the start conditions); `lease` (0/1) | these are the controller's decisions, not derived from data, so storing them fits §7.5; viewers show the **controller's** verdict, not their own |
| sink | `abort` only (ACTION, idempotent, accepted from any origin) | no start sink in v1 (Q-C3); a 1.4 generic dialog renders an ACTION sink as an unconfirmed button (`ui/docks.py:869-872`), acceptable only for abort (Q-C9) |
| prompts and tags | `ask` / `emit_tag` → the existing inbox, hub relay and tag log | reuse |
| config widget | the system overview (§23.6.14), not the generic sink form | |

- **The SystemService owns it.** The manager refuses remove, rename and option changes
  on driver `system` from every origin ("managed by Vacuum system A"); today a hub
  `remove_device` or a local-API `device.remove` could retire it mid-run
  (`net/agent.py:471-482`, `ui/appcontrol.py:1470`). It is skipped in `export_active` and
  `saved_outputs`, never routable, and hidden from `sink.list`, `sink.set` and
  `device.set_sink`; the `system.*` verbs are its API.

- **Tracks are views**, not readings of the system device: publishing them would store
  every sample twice and freeze a binding that may later be corrected.
- **Logic outputs are derived** (§7.5 "derived is transient"): a Qt-free evaluator
  computes them on every client that shows them, controller and viewers alike, from the
  same definition and readings. They are published on the pipeline bus like processor
  outputs (`ui/workspace.py:1957-1990`), never on the Engine, so they are never stored
  (Q-C8).
- Benches that are not the controller have no system device. Their overview uses the
  remote one from the hub catalog, or says "controller Labor 1 PC offline; showing
  measurements only".

#### 23.6.7 The write contract (client-only; a core and driver contract change)

- **`Origin(kind, id, label)`** on every write. Kinds: `ui`, `route`, `derived`, `api`,
  `hub`, `restore`, `system-manual`, `operation`, `abort`, `recovery`, `unknown`.
  `LaneOp` gains `origin`; a missing one is `unknown`, refused on leased devices and
  audited as unknown.
- **`WritePolicy` hook**, asked (a) at submit, for fast feedback, and (b)
  **authoritatively on the lane thread right before the write**, in
  `manager._write_confirmed` (`manager.py:43-48`): the one function that both the lane
  write (`_run_write`, `:1262`) and the restore path (`apply_saved_outputs` →
  `_write_all`, `:1157-1160`, which bypasses `_run_write`) reach; it takes the op's Origin
  as a parameter. This closes the race between a claim and a concurrent submit. A
  refusal fails the op as NOT_APPLIED ("held by…" / "permissive…") through
  `device_op_failed`, never silently; for `route` and `derived` origins it is reported
  **once per lease**, like `_note_control_paused` (`workspace.py:1993-2006`).
- **`WriteOutcome`** from a new `manager.write_outcome(...)`; `write_sync` keeps its
  `(ok, detail)` shape:

  | Outcome | When |
  |---|---|
  | APPLIED | the driver returned |
  | NOT_APPLIED | a coercion error; a policy refusal; the lane rejected it as busy or cancelled it (`devicelane.py:150-155, 186-200`); the deadline expired or the op was withdrawn before it started; the driver raised `WriteRefused` |
  | UNKNOWN | the timeout hit while the write was running (`devicelane.py:249-251`); **any other driver exception**. This is the safe default: an old driver that raises after sending is never taken for "not applied" |
- **`core.errors.WriteRefused`**, raised by drivers when the instrument refused for
  certain (LSC `=ERR`, LSA3.1 `OUTP ERR`, the BPG400 degas precondition, the Keithley
  range check, `keithley6221.py:402-414`).
- **Strict values**: operations write with `strict=True`, so an out-of-range setpoint is
  refused, not clamped.
- **ControlTap**: `Engine._ingest` (`core/engine.py:103-105`) also hands each reading to
  a lock-protected latest-per-key map with a **monotonic arrival stamp** and
  condition-variable wakeups for watched keys. A GUI stall can no longer freeze the
  runner's view (G10), and data age uses the arrival stamp, so a wall-clock step cannot
  fake freshness.
- **Readback declaration**: a source may declare `readback_of: <sink>` and `measured`
  or `echo` (in driver code, or in the firmware's DESCRIBE); the binding row names the
  readback channel. Confirming against an `echo` or an undeclared source counts as
  unverified (amber, like `confirm: none`) and needs a stated reason: today a sink value
  is partly the cached command (`core/base.py:361`), and the LSC seeds it once at connect
  (`lsc.py:859-864`). Missing readbacks are driver work (§23.6.16).
- **Outside the policy boundary**, stated plainly: in-process code (Python devices,
  processors and extensions get live device objects through `manager.active_devices()`;
  Python devices have no sandbox) and driver-internal actuations. Drivers declare their
  internal actuations on connect and disconnect (the QMS 200 switches the filament off on
  disconnect, `qms200.py:815-824`), so the recovery text and the safe state know them.

#### 23.6.8 Leases, permissives, approval

**Leases.**
- `claim(owner, devices)` is a **sync barrier op on each involved device lane**: writes
  queued before the claim run first; after it the policy refuses everyone but the owner.
  A lease covers the **whole device** by default, because another sink of the same
  device (a firmware macro, a mode enum, an ACTION) can move the same hardware
  (`lsc.py:1204-1209` builds sinks from DESCRIBE); a sink marked `"independent": true` in
  its binding is leased alone. Lanes are claimed in a canonical order (by uuid); a
  partial claim is released on failure. Abort steps run under the same lease.
- **Holds**: an operation lists `holds: [{track, state}]` for actuators it relies on but
  does not write (a gate valve shared with the load lock); they are claimed like writes,
  and the policy refuses any change away from that state.
- **Uncommanded change**: every leased or held actuator has an implicit guard: after
  confirmation its readback must stay at the last confirmed command, else abort
  "uncommanded change: vent valve opened (front panel?)". The LSC reports front-panel
  presses (`lsc.py:866`); the LSA3.1 HV can be toggled on its panel (`lsa31.py:661-664`).
  A permissive whose target state the run holds is a continuous guard.
- The refusal names the holder and the way out. While a lease is held,
  `apply_saved_outputs` into a leased device is refused and listed as "held"; removing a
  leased device is refused; a local option change on a leased device asks for
  confirmation and is tagged; remote and API option changes are refused. A route into a
  leased device is refused, reported once, and **stays paused after release until the
  operator re-arms it**; creating a route into an actuator sink of a system with
  operations warns.
- One run per system. Two systems sharing a device cannot run at once: the second claim
  fails with "held by…".
- After a crash a **recovery lease** is rebuilt from the recovery log before anything
  else can write (reservation 9). While aborting or in recovery, a tagged manual write
  **toward** a safe-state value is allowed; only writes away from it are refused.

**Permissives.**
- Per actuator track and target state, evaluated on the ControlTap with `max_age_s`. An
  unknown or stale input **refuses**: "cannot verify turbo speed: reading 12 s old".
- On the controller bench a permissive applies to **every** write into the bound sink
  from every origin. Remote writes end in the controller's manager
  (`ui/hubclient.py:692-702`), so they are covered. **Exception**: a write of a value
  listed in `safe_state` or `on_abort` from an `abort` or `recovery` origin is never
  gated, so a dead gauge cannot block closing the vent.
- **Unbound on this PC**: on every bench, a local sink whose device hardware id matches a
  unit bound as an actuator of a controlled system is refused ("belongs to Vacuum
  system A; binding not resolved on this PC") until it is re-bound, so a valve moved to
  another PC does not silently lose its permissives.
- A local **Override permissive…** (critical confirm, tagged) is an open decision
  (Q-C7).

**Approval** (Q-C6). Each machine keeps `<config>/systems/approved.json`: system id →
sha256 over **everything the control path reads**: `system.json` without its `label` and
`description` fields, all of `bindings.json`, and `operations/`. A narrower bundle would
let a pulled edit of a logic expression, a track's `states` map or a measure track's
binding change what a permissive means while the overview says "approved". When the hash
differs, operations and manual control through the system are disabled until an operator
on the controller bench opens **Review changes…** (a diff against the stored
last-approved snapshot) and approves. Until then the last approved permissives stay
enforced. A file with `_conflicts` cannot be approved. A run uses only the resolved
snapshot it started with (§23.6.11). This is the procedures trust record's pattern
(`procedures/contract.py:497-560`).

#### 23.6.9 Operations: `systems/<id>/operations/<op>.json`

```json
{"format": "ferrodac.operation/1", "id": "vent", "label": "Vent chamber",
 "description": "Stop and isolate the turbo, vent with dry N2 to atmosphere.",
 "confirm_start": true, "max_duration_s": 3600,
 "requires": [{"check": "not at_atmosphere", "max_age_s": 10,
               "message": "Chamber is already at atmosphere"}],
 "guards": [{"id": "gauge-alive", "check": "age(gauge1) < 10", "from": "open-vent",
             "until": "close-vent", "message": "Chamber gauge stopped reporting"}],
 "steps": [
  {"id": "close-iso", "label": "Close isolation valve", "do": "set", "track": "iso_valve", "value": "closed"},
  {"id": "stop-turbo", "label": "Stop turbo", "do": "set", "track": "turbo", "value": "off"},
  {"id": "spin-down", "label": "Wait for turbo below 50 Hz", "do": "wait_until",
   "check": "turbo_stopped", "timeout_s": 1200, "max_age_s": 10},
  {"id": "n2", "label": "N2 supply", "do": "ask", "kind": "confirm",
   "question": "Is the dry N2 supply open?", "severity": "warn",
   "timeout_s": 600, "on_timeout": "abort", "on_answer": {"false": "abort"}},
  {"id": "mark", "do": "tag", "kind": "vent", "label": "Venting"},
  {"id": "open-vent", "label": "Open vent valve", "do": "set", "track": "vent_valve", "value": "open"},
  {"id": "wait-atm", "label": "Wait for atmosphere", "do": "wait_until",
   "check": "at_atmosphere", "timeout_s": 1800, "max_age_s": 10},
  {"id": "close-vent", "label": "Close vent valve", "do": "set", "track": "vent_valve",
   "value": "closed", "resumable": true}],
 "on_abort": [{"id": "abort-close-vent", "do": "set", "track": "vent_valve", "value": "closed"}]}
```

| Step kind (v1) | What it does |
|---|---|
| `require` | a check in the middle of the sequence. Any step may also carry a `require` field, checked before it starts and before a resume from it |
| `set` | write a track's sink, then confirm. `"confirm": "none"` is allowed only with a `"reason"`; the step then shows amber "unverified" (the §7.5 readback rule) |
| `wait_until` | wait for a condition; `on_timeout` is `abort` (default), `continue` with a warn tag, or `ask` |
| `wait` | wait a number of seconds while the guards keep running |
| `ask` | a prompt: confirm / choice / acknowledge; `on_answer` maps answers to `abort` |
| `tag` | emit a tag of a chosen kind, so existing procedures fire on it (e.g. `pumpdown`) |

Steps of `on_abort` and `safe_state` take `on_fail`: `stop` (default; a step that
depends on a failed one never runs) or `continue`. An operation may list `holds`
(§23.6.8). An **unknown step kind** makes the operation not runnable on this client
("needs a newer ferroDAC"). The merge passes unknown fields through, but a step is never
skipped.

**Expression language** (`check`, `require`, `expr`, permissives), a small, safe
language in the spirit of §5.4 (constrained arithmetic, no scripting):
- values: numbers, `true`/`false`, `"state names"`; names: the system's track and logic
  ids (inside `confirm` also `value`, inside steps also `elapsed`); values are in the
  track's declared unit;
- operators `+ - * /`, comparisons, `and`/`or`/`not`, parentheses; functions `abs`,
  `min`, `max`, `age(name)` (seconds since the last reading *arrived*), `fresh(name, s)`;
- **three-valued logic**: a missing or stale input, or a bad status, is **unknown**.
  UNDERRANGE and OVERRANGE are **intervals** from the source's declared range, (−∞, lo]
  and [hi, ∞): a comparison is decided when the interval lies wholly on one side of the
  threshold, else unknown. Today any status means "not a control value"
  (`sinkvalue.py:159-163`) and a TPG256A overrange is NaN + status (`tpg256a.py:82, 453`),
  so a vent to slightly above 1000 mbar would never read "at atmosphere". Unknown refuses
  a start, trips a guard and greys a logic output;
- parsed with Python `ast` and a whitelist (no attributes, subscripts, lambdas or other
  calls), at most 500 characters.

**Static checks**, shown in the overview and the binding editor; any error blocks a
start: the format version and every step kind are known; every name resolves; every
`set` targets an actuator track with a sink bound now, with a value its sink accepts and,
in strict mode, in range (checked once the device is present); every `set` confirms
against a measured readback, or states a reason (`"none"`, or an echo); **every input to
a guard, a `requires` or `require`, a confirm, a `wait_until`, a permissive, or a logic
expression these use is a local channel on the controller bench** (the ControlTap sees
only local devices, `core/engine.py:84-105`; display-only tracks may come from any bench;
Q-C12); thresholds lie inside the source's range or at its ends; a named controller
implies a safe state; no `_conflicts`; the approved hash matches.

**Python operations** are not in v1. The interpreter is written against an internal
`OperationContext` (`set`, `wait_until`, `ask`, `tag`, `check`), so a trusted Python
front end can come later with the same leases, guards, recovery log and abort, behind a
procedures-style trust record (Q-C1).

#### 23.6.10 Running an operation

```
idle ─start ok─► starting ─claim ok, re-check ok─► running(step i) ─last step ok─► done ─► idle
                   │ claim or re-check fails
                   ▼
               not started
 running ─abort─► aborting ─► aborted-safe ─► idle
                           └► aborted-unsafe ─► needs recovery
 restart with an unfinished run ─► needs recovery ─► [safe state | resume from i | release]
 abort causes: operator (any surface) · step failed · UNKNOWN outcome · not confirmed ·
   guard tripped · uncommanded change · leased device lost · max_duration_s · suspend
```

- **Start**: validate (runnable, approved, no `_conflicts`; this bench is the
  controller; every involved device connected; no other run of this system), check the
  `requires` on fresh data, record `start` with the resolved snapshot (§23.6.11). Then
  **claim** the leases and holds. Once every lane has granted, **re-check** the
  `requires` and every involved actuator's readback on readings that arrived after the
  claim: a write queued before the claim (an operator's "open vent" in the device
  dialog) has run by then (`devicelane.py:220-256`). On failure release and end "not
  started: the state changed while acquiring control". The log gets `claim`, then
  `requires-ok`.
- **set**: check the permissive → record `issued` (write-ahead) →
  `write_outcome(origin=operation, strict=True, ttl=step write timeout)` → NOT_APPLIED:
  abort (a definite failure); UNKNOWN: abort and mark the track "state uncertain";
  APPLIED: wait for a readback that **arrived after the write returned** and satisfies
  `confirm` within `timeout_s`, else abort "not confirmed".
- **wait_until, wait and guards** are evaluated on every ControlTap update of their
  inputs and on a 0.5 s tick; a stale input counts as unknown. Guards are active from
  their `from` step until their `until` step.
- **ask** goes through `SystemDevice.ask` and is answered only in the controller bench's
  own UI (§23.6.13). The runner owns the deadline on a monotonic clock and withdraws the
  prompt itself (the inbox's timeout is a GUI-thread QTimer, `ui/interactions.py:95-109`).
  `ask()` reports whether the prompt was filed; the system device is exempt from the
  per-device flood guard, and any drop fails the step visibly. A timeout or a mapped
  answer aborts; if the run aborts for another reason, the prompt is withdrawn.
- **Abort**: the abort flag can be set from any surface; `system.abort` and the toolbar
  Abort call the SystemService directly, off the GUI thread. Compensation starts at once
  on free lanes; a lane with a write still running (the lane has no watchdog,
  `devicelane.py:319-334`) is waited for up to that step's timeout, then its actuator is
  marked uncertain. `on_abort` runs if the operation has one, else the system
  `safe_state`; each step follows its `on_fail` (default `stop`). A compensating `set` is
  an idempotent write toward a safe value, so it is **retried with backoff until
  confirmed**, also across a device's auto-reconnect, up to its timeout. The result is
  **aborted-safe** (every step confirmed) or **aborted-unsafe**, which raises a critical
  prompt and a critical tag and keeps the lease as a recovery lease until the operator
  releases it.
- **Abort and leave the hardware as it is** (skips the compensation; critical confirm;
  tagged): offered or not is Q-C2.
- **App quit during a run** is refused by default with a dialog: *Abort, run the safe
  state, then quit* / *Quit and leave the hardware as is* (recorded `abandoned`) /
  *Cancel* (Q-C4).
- **The PC stays awake**: while a run or a recovery lease exists, system sleep is
  inhibited (`SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)` on Windows, a
  logind inhibitor on Linux; VERIFIED none today). A gap between the wall clock and the
  monotonic clock is recorded as a suspend and aborts the run (USB serial ports
  re-enumerate after a standby).

#### 23.6.11 Recovery log and crash recovery

`<config>/systems/recovery/<system id>.jsonl`: per machine, never synced, append-only,
one JSON object per line, fsync after each record; a torn last line is ignored. A failed
append refuses a start and aborts a running operation.

```
{"v":1,"t":"2026-12-15T14:01:40.120Z","run":"r-20261215-140140-q8vz","ev":"start","op":"vent","def_sha":"9c1e…","lab_commit":"4b7a…","snapshot":{…},"by":"Tobias","via":"local-ui"}
{"v":1,"t":"2026-12-15T14:01:40.410Z","run":"r-20261215-140140-q8vz","ev":"claim","devices":["a91e…","77d0…"]}
{"v":1,"t":"2026-12-15T14:02:11.003Z","run":"r-20261215-140140-q8vz","ev":"step","i":6,"id":"open-vent","phase":"issued","sink":"a91e…/vent","value":true}
```

`snapshot` is the resolved definition the run uses: operation, safe state, permissives,
holds, logic, and the bindings resolved to keys, units and maps. The runner and the
recovery use only the snapshot, never the current Lab, so a definition pulled while the
app was down cannot change what "Run safe state" does. Step phases: `issued`, `outcome`,
`confirmed`, `failed`. Other events: `requires-ok`, `guard`, `prompt`, `abort`,
`abort-step`, `suspend`, `end`, `shutdown`.

**On startup** (before the session restore, routes, `apply_saved_outputs` and the hub
agent): the log is folded; a run with no `end` → **needs recovery**; a **recovery lease**
goes on its devices (routes, the API, the hub and a restore are refused; manual writes
toward safe-state values are allowed, §23.6.8); missing audit tags are re-emitted
(deterministic ids); a **critical** prompt appears in the controller bench's inbox and
overview (viewers see "needs recovery at Labor 1"): **Run safe state** / **Re-check and
resume from step i** / **Release, I will handle it** (tagged). Resume checks, on fresh
data, that each actuator's readback equals its last confirmed command in the log, the
step's own `require`, and the guards active at step i; never the operation's start
conditions, which describe the state before step 1. Recovery and Release close the run
span with result `interrupted` or `released`. Recovery is never automatic, and a
critical prompt never times out into an answer. Meanwhile the hardware holds its last
state, because drivers deliberately leave outputs as set on disconnect
(`keithley6221.py:392-394`, `lsa31.py:638-644`, `lsc.py:905-909`), except the internal
actuations they declare (§23.6.7).

#### 23.6.12 Audit trail (tags: live, shared, resting in the tag log)

| Tag | Shape |
|---|---|
| **Run** | a span from start to end (`t_end` filled in at the end, or by Recovery or Release; same id); kind `operation`; origin **system**, `origin_id` = the system id; scope `device:<system device uuid>`; severity by result; refs `system:<id>` and `operation:<run id>`; payload `{op, run, result, reason, by, via, def_sha, lab_commit}` |
| **Step** | kind `operation-step`, one per completed or failed step |
| **Control** | kind `control`: manual writes to actuators bound in a system (from the overview or the device settings), overrides, permissive refusals (rate-limited) |
| **Binding** | kind `binding`, at a sensor swap (origin user) |
| `tag` steps | the user-chosen kind (e.g. `pumpdown`), so existing procedures fire on it |

- Tag ids are deterministic, `uuid5(run, step, phase)`, so a re-emit never duplicates.
- **Who did it** ("by"): local UI → the display name; local API → the paired connector
  (`core/connectors.py`, a real identity); a remote Abort → the hub viewer, recorded as
  **unauthenticated**.
- New clients refuse edit and delete of the kinds `operation`, `operation-step` and
  `control` (comments excepted) in the UI and the API; today any origin can
  (`core/markers.py:154-162`). A 1.4 bench still can, but in the R2 log an edit never
  erases the original event (append-only, hash-chained): that log is the evidence of
  record.
- This **extends §7.5**: commands issued by operations, and manual writes to system
  actuators, *are* recorded, as tags. A store-level command log and a sink-value state
  stream stay deferred (A-26).

#### 23.6.13 Remote: viewers watch and abort (v1)

- Viewers see the overview from the hub catalog, the `op.*` sources and the tags, and
  can always **Abort** through the plain, idempotent `abort` sink. A missing Ack is
  unknown, never a failure: the viewer re-sends Abort every 3 s until `op.<id>.state`
  shows aborting or idle, for up to 30 s, then shows a critical banner "Abort not
  confirmed by the controller bench".
- **Start, operator answers and recovery are local to the controller bench.** Operation
  prompts and the recovery prompt are not published to the hub (an exception in
  `app.py:1680-1686`); viewers see "step 4/8 · waiting for the operator at Labor 1".
  Device prompts keep today's relay, typed since R0 (G12).
- The hub's weaknesses (G8: no authentication, a drop-oldest queue, a 10 s Ack wait)
  then touch only Abort, which is idempotent and re-sent.
- **R5** adds remote start (a per-bench setting and a per-operation flag, both off by
  default), remote answers and recovery, together with A-22/A-23. Preconditions: the
  start decision is made where the Origin is visible (the WritePolicy hook; a driver's
  `_write` never sees it); no request value is cached, announced, saved or restorable
  (today every non-ACTION sink value is, `core/base.py:357-361`, `manager.py:971, 1124`);
  a per-prompt answer policy; a retry key; an `on_hub_loss` rule (Q-C3).

#### 23.6.14 The overview widget, and operations vs procedures

- A Qt-free `SystemViewModel` and a Qt view, rendered by pull on the engine tick (§22),
  never once per reading. The same widget everywhere: on the controller it talks to the
  SystemService, on a viewer to the remote system device and the hub readings. It appears
  as a `system` panel kind for layouts, in a Systems section of the navigator, and as the
  system device's config widget.
- Content: a header (system, controller bench and its connection, lease holder,
  definition state approved / review needed / conflict); the tracks (value, unit, age,
  amber when stale, the instrument and its certificate status); the actuators (readback
  state, mismatch with the command, manual control through the system with permissives
  shown and refusals explained); the operations (enabled, or greyed with the reason); the
  running operation (step list, elapsed time, timeout countdown, inline prompts on the
  controller, **Abort**); the system's recent operation and control tags.
- Banners: while the timeline is parked, "control shows live values; the charts show
  14:02"; on a viewer whose definition hash differs from the run's `def_sha`, "this PC
  has another version of the definition; step names come from the controller's tags".

| | Operation (control) | Procedure (analysis, §18.4) |
|---|---|---|
| Acts on hardware | yes, through leases | never (no write in `ctx`) |
| Time | live (ControlTap) | data time (the store resolver) |
| Runs | at most once, on request; never re-run | on triggers; failed runs re-run |
| Where | the controller bench only | any bench with the project armed |
| Needs the durable store | no | yes |
| Definition | declarative JSON in the Lab, approved | Python with a trust record |
| Output | audit tags, `tag` steps | result tags, report blocks, plots |

The link between them is a tag: a "Pump down" operation emits `pumpdown`, and the
existing pumpdown procedure measures the pump-down time and writes the report. §18.1's
guided QC flow becomes operation (control) + procedure (report). In v1 a procedure cannot
start an operation (Q-C11). The navigator says it in one line: *Operations act on
hardware; procedures analyse data.*

#### 23.6.15 Failure handling and the safety boundary

| Event | What happens | The user sees |
|---|---|---|
| A valve does not confirm in time | abort → safe state | "Open vent valve: not confirmed within 5 s (readback still closed)" |
| A transport error or timeout during a `set` | UNKNOWN → abort; the track is marked uncertain | amber "state uncertain" on the valve |
| Firmware refuses | NOT_APPLIED → abort | the refusal text |
| The gauge goes silent inside a guarded range | the guard trips → abort | the guard message |
| A leased device disconnects | abort; its compensation is retried across an auto-reconnect; still failing → aborted-unsafe | a critical prompt; the recovery lease is kept |
| A valve moves without a command (front panel, lost air) | the uncommanded-change guard → abort | "uncommanded change: vent valve opened" |
| Someone writes to a leased sink | refused by the policy on the lane thread | "held by …" |
| A route writes into a leased sink | refused, reported once | the route shows as paused |
| An abort step fails | retried until confirmed or its timeout; then `on_fail` (default stop) → aborted-unsafe | a critical prompt and tag |
| Two starts at once | the first wins | "already running" |
| An abort lost in the hub queue | the viewer re-sends it until the state changes | a banner after 30 s |
| The hub drops | nothing changes on the bench | viewer: "controller unreachable" |
| The viewer closes | nothing; the bench owns the run | — |
| The GUI thread stalls | the runner, its prompt deadlines and the local Abort continue (ControlTap, lane threads, SystemService); prompts and tags show late | — |
| The PC tries to sleep | inhibited while a run or recovery lease exists; a detected suspend aborts | "interrupted by a suspend" |
| The recovery log cannot be written | a start is refused; a running operation aborts | the reason |
| App crash or power loss | the hardware holds its last state; on restart → needs recovery | the recovery prompt |
| The Lab changes during a run | the run and its recovery use the resolved start snapshot; the next run needs approval | "review needed" |
| A merge conflict in a control file | not runnable | the conflict dialog |
| A start condition reads stale data | the start is refused | the reason, with the data age |
| The clock steps (NTP) | ages use monotonic arrival stamps | — |

**The safety boundary**, stated in the UI and the user docs: the app's checks
(permissives, guards, safe state) are **procedural, not safety-rated**. The app can
crash, a PC can lose power, and drivers deliberately hold outputs on disconnect.
**Interlocks that protect people or hardware belong in firmware, a PLC or hardware** —
for example the LSC coordinator, which already runs firmware modals. Where firmware
offers a sequence or interlock, an operation **delegates** to it (one `set` on the
firmware action, confirmed on the firmware's state readback) rather than re-implementing
it from individual valves.

#### 23.6.16 Hardware for the vent example

The user's example cannot be fully automated without driver work (G11): the Edwards nEXT
driver is read-only by construction; Shelly relays are skipped; the LSC's sink state goes
stale after connect (fold its `!EVT` transitions, `lsc.py:95-99`, or poll `STATE?`); the
TPG256A sink has no readback (`tpg256a.py:455-460`). Needed: LSC valve readback sources
declared `readback_of` + `measured`, and a fresh sink state; a TPG readback; Edwards
write access only if approved (Q-C5); `WriteRefused` mapped in the LSC, LSA3.1, BPG400
and Keithley drivers. A simulated vacuum
device in `devices/fake.py` serves the end-to-end tests and demos.

### 23.7 Campaigns on the foundation

Agreed earlier (decision E). The full campaign design is rewritten later on this base and
replaces the superseded draft on the branch `docs/campaign-design`. This subsection fixes
the placement and the rules the foundation depends on.

- **A campaign is a named time window** (a named set of disjoint windows) with a
  globally unique label; its id is its folder name (date + short random). Runs are
  automatic and disjoint; End and Resume are global; a bench can be "Not assigned";
  opening a campaign jumps to its project with that project's current layout; there is
  one document per campaign, and procedures write into it; past ranges can be assigned;
  a prominent **campaign bar** (a card: a search dropdown, an edit pen, End/Resume).
- **The definition is in git** (Lab `campaigns/<id>/campaign.json`):

  ```json
  {"format": "ferrodac.campaign/1", "id": "20261215-k3f9x2", "label": "A-26-334",
   "comment": "", "fields": {"customer": "", "order": ""}, "samples": [],
   "created": "2026-12-15T10:20:00Z", "created_by": "Durga", "retired": false,
   "merged_into": "", "migrated_from": {}}
  ```

  `label` and `comment` are values, `fields` a map, `samples` a set, `created` derived
  min. The label-uniqueness invariant applies (§23.2.3). Two offline creations of one
  label go to the dialog (Q-F3): **Merge into one** (the older (`created`, id) wins) or
  **Rename**. A merge writes a `merge` event (below) and, for people, `retired: true,
  merged_into: <winner>`; the folder stays, so references to its id still resolve. The
  **document** is `campaigns/<id>/README.md` (a room).
- **The running windows are in the store** (`logs/campaigns`, live within seconds):

  | `op` | Fields | Written when |
  |---|---|---|
  | `open` | `t`, `label` (in effect) | the campaign is created (unless by *Assign*), Resume, Undo of an End |
  | `close` | `t`, `closes` (the ids of the opens it ends), `seen` (its writer's log cursors) | End, *End at…* |
  | `include` | `t0`, `t1`, `project`, `label`, `note?`, `view` | *Assign to campaign…*, widening in ✎, Undo, an accepted overrun |
  | `exclude` | `t0`, `t1`, `view` | narrowing or splitting in ✎, "End at … for everyone" |
  | `join` | `t`, `project`, `project_name`, `agent` (display only), `acquiring` | a bench goes on the campaign, or changes project while on it |
  | `leave` | `t` | a bench leaves |
  | `merge` | `into`, `from` (id derived from the two campaign ids) | *Merge into one* |
  | `run_note` | `at`, `text` | a window note in ✎ |

  The fold follows the 2026-12-15 campaign revision, with its `seq` replaced by the
  envelope's `lamport`: runs of one campaign never overlap (runs that overlap or touch
  merge into one); edits (`include`/`exclude`) beat open/close evidence in
  `(lamport, made, id)` order; an End is clamped to just after the opens it closes, a
  Resume to 2 s after the latest close; times are valid in 1e8..32503680000 and not in
  the future (at most `made` + 1 s). Merges come only from `merge` events, so the fold
  depends on the event set alone. That revision's worked cases become table tests.
- **An End never cuts work it had not seen** (Q-L14). Evidence of work on the campaign
  after the End's time that lies beyond the End's `seen` cursors (a campaign event, or a
  tag with ref `campaign:<id>`, by another writer) keeps the run going past the End (up
  to a later End, if any). The End then becomes a proposal on its own bench and on the
  benches that worked past it: [End at 10:00 for everyone] (an `exclude`) [Keep
  running]. Examples: Apparatnix, offline since Monday, ends A-26-334 at Monday 10:00
  while Durga and Anna measure until Wednesday: nobody's bar flips to Ended. Durga ends at
  10:00, Apparatnix (offline) works on and ends at 10:30: the run ends at 10:30, and
  Durga is asked. A stale End (meanwhile ended and resumed elsewhere): "Your End did not
  end A-26-334: Apparatnix ended and resumed it." [End it now] [OK].
- **This bench's campaign** is the fold of its own `join`/`leave` events across its
  writer ids; nothing separate per machine. `campaign_at(t, writer)` stamps new tags with
  `campaign:<id>` refs. Tags of 1.4 benches carry no campaign ref; the campaign bar lists
  such benches as "old version: tags not stamped".
- **1.2 project spans** (§8.3). `watch: "campaign"` keeps meaning the project span on
  every version (`procedures/triggers.py:82-95`, `runner.py:102`), and the span stays
  editable as today, until a project's procedure instances are migrated explicitly in
  the B4 preview, which shows each instance's new scope. B4 migrates only spans the user
  evidently set (`t1` set, or `t0` more than 120 s from `created`; with no `created`,
  only spans with `t1`; `projects.py:685` sets `t0 = now` on create). Every field is
  pinned, so two benches write identical files: id `<yyyymmdd of t0>-m<5 hex of
  sha1(project id)>`, `created` = t0, `created_by` = "migration", label "<project name>
  <yyyy-mm-dd of t0>" (plus the id's hex if that label is taken), `migrated_from`
  {project id, span}, and `open`/`close` events with deterministic ids. Local, unshared
  projects are listed in the preview with "publish to the Lab" off by default. A span
  changed afterwards (by an older bench) becomes a dialog entry: "The span of Furnace
  changed on Durga (1.4): apply to campaign 'Furnace 2026-06-24'?".

### 23.8 Migration and rollout plan

#### 23.8.1 Rules for every step

- **Backup first.** Repos: a local tag `ferrodac/pre-<step>` (never pushed) and
  `git bundle create .git/ferrodac/backup/<step>-<date>.bundle --all`. Bench files:
  copied to `<data root>/pre-<release>/` or `.git/ferrodac/backup/<date>/`. Hub: `cp -a`
  of `tags.json`, `samples.json` and `projects/` to `/data/pre-<release>/`, and the
  running image tagged `ferrodac-hub:pre-<release>` (probe systemd before a compose
  recreate, as the helios practice requires). Gitea: nightly bundles from R1a on.
- **Idempotent, resumable, re-entrant**: deterministic ids; progress is a per-source
  **watermark** (content hash, highest `t` or mtime) in the `logs` attrs or in
  `.git/ferrodac/sync.json`, never a done flag. Every start re-runs each import for the
  delta past its watermark, so a rollback and re-upgrade loses nothing the older version
  wrote meanwhile (the re-entry row of §23.8.3).
- **Dry run**: `ferrodac --migrate --dry-run` (and an in-app preview) lists, per store,
  repo and clone, what would change, and writes nothing (stores opened read-only). The
  hub: `docker run --rm -v /data:/data:ro <new image> --migrate-dry-run` against the live
  volume, before the switch. None of this exists today (`ferrodac/__main__.py` knows only
  `--self-check`).
- **One writer**: every step that writes holds the data-root lock (§23.1.6).
- **Switches, not downgrades**: each step has its own switch, so it can be turned off
  without a reinstall. **The rollback floor is R0**, not 1.4.0: R0 skips the `logs`
  group, removes the per-clone attributes block and reads acks (Q-R2).
- **Rollback and cost** are stated per step (§23.8.3).
- Every `hub_cache` folder is loaded once, so `_scrub_credentials`/`sanitize_origin` heal
  old embedded credentials (VERIFIED: one old `hub_cache/*/project.json` on the dev
  machine still carries one).
- **Never deleted**: `tags.json`, `samples.json` and their `.bak` (bench and hub);
  `devices/` attrs; `project.json` spans; the hub `JsonRecordTable` files;
  `device_meta.json`; the `pre-*` copies; recovery logs and approvals; the Lab's hub
  record; every log line ever written.

#### 23.8.2 The release train

Each release ships on its own; benches upgrade at the lab's pace.

| Release | Content | Hub | Effort (INFERRED) |
|---|---|---|---|
| **R0** 1.4.x "stop the silent failures" | the list below; client only, no format change; the rollback floor | nothing | ~8 d |
| **R1a** files engine | merge engine, classification table, git plug (merge-tree + stage fallback; never keep-ours, never abort; attributes between markers), intents and write guard, arrival dispatcher, Sync chip, fleet list and conflict dialog; the data-root lock | **ops only**: the Gitea compose profile on; a nightly `git bundle --all` per repo (or `gitea dump`) by cron or a compose sidecar on helios, with one tested restore. No image redeploy | ~14 + ~4 migration tooling |
| **R1b** files content | layout split and unique panel ids; index-only record with the mandatory content mirror; Lab provisioning with `FORMAT.md`, instrument types and units, recognised-device facts, the `device_meta` import; `source_wiring.json`. Ships only when every bench runs R0 (§23.8.4) | nothing | ~13 + ~4 |
| **R2** live store + campaigns | `LogStore`, fold engine, `MarkerModel`/`SampleStore`/StoreWriter on events, `LogSync` with lab identity and fork safety, legacy bridge, the live tier in the conflict dialog, export v4, store README; campaigns (Lab definitions + store windows + bar); 1.2 span migration | **hub first** (logs RPCs, LogHub, bridge, table imports, log backups), then the benches | ~30 + ~3 + the campaign rewrite |
| **R3** identity + read-only systems | `system.json`/`bindings.json`, BindingIndex, SeriesResolver, live alias, binding editor, Replace sensor, reverse lookups, export provenance, `bound:` facts; system device, logic evaluator, read-only overview | nothing | ~18 |
| **R4** operations | the write contract, leases, holds and ControlTap (S1); runner, permissives, recovery log, recovery, approval, audit tags, overview control; local verbs `system.list`/`status`/`run` (destructive, confirm)/`abort`/`recover` and `instrument.usage`; viewer Abort with re-send; sleep inhibition; a simulated vacuum device; drivers for the vent example; all behind `FERRODAC_SYSTEM_CONTROL` until validated on the bench | nothing | ~27-30 + bench validation |
| **R5** later | hub control hardening (A-22, A-23, RBAC §13, TLS), then remote start, remote answers and recovery (Q-C3); the hub stops materialising project content, then the content mirror stops (HP); the fleet flag strips legacy layout keys (F4); dual-writes and the bridge end (E1) | **hub first**, then clients | later |

R0-R4 total about **115-130 agent-days**, plus the campaign rewrite and bench validation
(INFERRED: the earlier 100-110, + 8-12 for migration tooling and mixed-fleet tests, + 3-5
for this review's safety and fork fixes, − 3-5 for deferring remote start). The identity
steps (R3) are useful without any control.

**Why this order** (Q-R1): R1a needs no hub redeploy and fixes the active bug class (lost
chart names, keep-ours, blocked syncs); R1b removes the second channel for one definition
once every bench has R0. R2 is the one release that needs a hub redeploy before the
benches. Campaigns need R1b (definitions) and R2 (windows). Identity needs the Lab and the
engine; operations need identity. The write contract ships with the operations that need
it, so a regression in one never forces rolling back the other. The alternative, R2
before R1, brings history and per-field merge for tags sooner, at the cost of a hub
redeploy before the bug fixes.

**R0 status (2026-12-15, shipped on main for 1.4.1).** Items 1-9 in #53
(`fix/silent-failures`, with MinGit 2.56.1.windows.2 bundled and the frozen self-check
requiring it). Item 12 in #56: a per-machine `hub_cache/<id>.applied` note (version,
arrival, the record exactly as received); a record at or below it is skipped when
`record_news` finds nothing new and its `git_remote` is the same; a same-version
non-empty `git_remote` is taken alone; layouts that changed here are never deleted
(a keep wins over a delete); `project.json` is re-read after a pull. Items 10, 13 and 15
plus the commit trailers (`ferroDAC-Version:`, `Bench: ferrodac@<host>`) in #57: the F1
backup is a local tag `ferrodac-pre-1.4.1-<stamp>` and a verified bundle in
`<data root>/pre-1.4.1/`, its watermark in `.git/ferrodac/backup.json` (an unreadable one is
set aside as `backup.json.corrupt-<stamp>`, never overwritten); the attributes block is
exactly the lines `# ferrodac begin` / `# ferrodac end`. Item 14 in #59: one check,
`core/interaction.py` `coerce_answer`, inside `PendingInteractions.respond`; a refused hub
answer closes the prompt with `refused: <reason>` and re-asks it under a new hub id
(`HubAgent.reissue_prompt`, paced by `ui/interactions.py` `HubReasks`, one per second);
the LSC takes only `True` as yes. Forward-compat guards in #58 (`core/reserved.py`: the
Lab id and SYSTEM tags of kind `campaign-event`). Item 11 (command-plane silent paths)
moved to the control plane list (C1), at the bottom of the priorities (user,
2026-12-15). The release split that follows R0 is in the plan of 2026-12-15 (Release 1
without a hub redeploy, Release 2 with one).

**R0 content** (client only, no format change). The branches `fix/sync-visibility`
(7 commits), `fix/record-acks` (6) and `fix/offline-hub-docs` (3) are in progress
(VERIFIED 2026-12-15). They already let a record arrival nudge only the open project
(a9d37c3, which replaced 479bd37's every-arrival sync: that one committed and pushed every
clone's record residue at each connect) and make a first sync take origin's copy of
non-record files while keeping this folder's copy beside it (fd1af3d). Before R0 ships,
review them against items 12-15 and §23.2.2.
1. Resolve and probe git at startup; a persistent chip `Project sync is off: git is not
   installed`; `eligible()` returns the reason; `remote_url()`/`in_conflict()` move inside
   the `try` (`projectgit.py:537-541`); sync results go to one Files chip instead of the
   8 s status line (`projectsync.py:231-238`).
2. MinGit in the Windows build, with the credential-mechanism check (§23.2.7).
3. No credential → no sync, and say why (`projectsync.py:199-201`).
4. A `touch()` inside the cooldown re-arms one deferred sync instead of being dropped
   (`:141-150`); a record arrival nudges the open project when it is that project's
   record (`app.py:2510-2520`; done in a9d37c3).
5. Read the record acks (`net/records.py:126-138, 188-200`): accepted → prune from
   pending; `stale/duplicate` → compare with the watch copy ("superseded" or silent);
   replay continues past failures.
6. `MarkerModel.upsert` keeps `run_dir` and `immutable` on a peer edit
   (`core/markers.py:219-228`).
7. Hub projects stay listed offline: no `clear_hub` on Disconnect
   (`hubclient.py:433-434`); `hub_cache/*/project.json` projects listed at startup.
8. `DocBridge.save` carries the document path (`ui/docs.py:192-194, 445-449`): the
   doc-switch overwrite bug.
9. Autosave republishes the hub record only when the layout content changed
   (`app.py:4394-4400`).
10. `ZarrStore` skips the reserved top-level group `logs` in `sources()` and its sweeps,
    so a later rollback from R2 shows no phantom "logs" source.
11. Command plane: a refused or dropped `manager.write` is reported; a remote write while
    disconnected is reported (`workspace.py:2061-2064`); a local-API `sink.set` to a
    remote sink waits for and returns the Ack (`appcontrol.py:1006-1020`); remote command
    failures are shown persistently, not for 8 s; a hub "did not acknowledge" is shown as
    unknown.
12. Never re-apply a hub record at the version this machine last applied (kept per
    machine); never delete a layout file that has commits newer than the record's
    arrival. Today an equal version re-applies on every snapshot (`projects.py:830`;
    still so on all three branches).
13. The first sync of each repo takes the F1 backup (tag + bundle), logs what the residue
    commit contains, and says so once in the app. VERIFIED read-only on the dev machine:
    11 of 11 git-backed `hub_cache` clones are dirty; 5 of 16 folders have no `.git`.
14. Hub answers to prompts are coerced by prompt kind (`appcontrol._coerce_answer`); a
    value-less or mismatched answer is refused and the refusal reported (G12).
15. Remove the ferroDAC block (between its markers) from `.git/info/attributes` in every
    clone R0 opens, so an R1 bench rolled back to R0 merges as R0 again.

#### 23.8.3 Steps

| Step | Release | What | Backup / rollback | Idempotent / dry run | Cost (INFERRED unless noted) |
|---|---|---|---|---|---|
| F1 engine | R1a | merge engine and git plug; per-clone `.git/info/attributes` written between `# ferrodac begin` / `# ferrodac end` markers | tag + bundle per repo. Rollback: install R0, which removes the block in every clone it opens; the new build's `ferrodac --prepare-downgrade` removes it from every clone at once (its dry run lists them). 1.4.0 is no target: with `-merge` left behind, every two-sided change outside its keep-ours list aborts and blocks that clone's sync (`projectgit.py:54-89, 606-610`) | yes / yes | seconds per repo; one bundle per repo (KB-MB) |
| F2 layouts + index | R1b | copy the devices that resolve to this machine's registry (not a colleague's), dock geometry and window, and sink routes from each shared layout into `working.json` v2 `machine.layouts` (legacy keys stay in the shared files); offer a bound shared layout (default: no); copy the record version into `sync.json`; the index becomes a derived mirror with the content mirror after every push (§23.2.2) | tag + bundle; `working.json` copied aside. Rollback: switch off; R0 reads the v1 keys and slim layouts (VERIFIED, `app.py:4470-4486` reads with `.get()`) | yes / yes | a few KB per project; one publish per push. Visible: colleagues' layouts stop adopting devices |
| F3 Lab | R1b | publish the `ferrodac-lab` index (idempotent by the hub's version rule); clone; first commit; export the built-in type specs; import `device_meta.json` (preview, then confirm) | the Lab is new; `device_meta.json` untouched. Rollback: switch the Lab off. Never unregister its record: the hub would delete its folder with the rooms' `.ycrdt` baselines (`server/hub/core.py:666-680`) | yes / yes | one small repo; about 10 type folders; one unit per `device_meta` entry (2 on the dev machine) |
| H1 hub logs | R2 | create `hub.zarr/logs` and the store README | `/data/pre-<release>/`, image tag. Rollback: stop, `mv /data/hub.zarr/logs /data/logs.parked-<stamp>` (a 1.4 hub would list it as a source), start the old image | create-if-missing / `--migrate-dry-run` | one restart (seconds); under 1 MB |
| H2 hub import | R2 | the hub's `tags.json` and `samples.json` → its own log as `legacy` events in the normal form (§23.1.8) | as H1; the tables stay authoritative for an old hub | skip present ids / prints records, tombstones, same-version divergences | seconds per 1 000 records |
| H3 bridge | R2 | bridge on; the tables keep serving 1.4 benches. **Verify** with one 1.4 bench and one new bench: a 1.4 create appears on the new bench within seconds; a new-bench edit appears on 1.4 as `UPDATED`; a 1.4 edit of that tag is refused visibly, snaps back and shows as a conflict alternative; a 1.4 delete reaches the new bench | as H1 | — | none |
| B1 bench logs | R2 | create `store.zarr/logs`, mint the store id, write the README | copy `tags.json`, `samples.json`, `tag_view.json`, `projects.json` to `<data root>/pre-<release>/` (KB). Rollback: switch off; R0 ignores `logs/` | yes / yes | under 1 MB |
| B2 bench import | R2 | `tags.json` → `tags`, `samples.json` → `samples`: fold to `caught_up` first, then write only the differences, in the normal form (§23.1.8). Local-only tags go to `local-tags`, classified by the persisted shape rule (kind `procedure-error` with origin procedure, `procedures_host.py:1060-1066`; the in-memory set is per session, `core/markers.py:411-422`) and flagged from then on. Entries 1.4 could not parse (kept verbatim, `markers.py:90-92`) go into a per-machine sidecar `tags.unparsed.json` | as B1; the files are unchanged | yes / yes | 655 tags ≈ 0.4 MB, about 1 s (VERIFIED count) |
| B3 facts import | R2 | `devices/*/attrs.meta` → `facts` (ids = hash(device, t, field, value)), plus one *inferred* fact per device from `current`, stamped at its first sample ("snapshot at migration"), so existing exports keep their values | read-only source | yes / yes, counts the inferred facts | about 2 300 events on the dev machine (VERIFIED count); 24 of 131 sources hold data from before their device's first fact (reviewer count) |
| B4 spans | R2 | §23.7: spans the user evidently set → campaign definitions + window events, every field pinned; procedure instances migrated in the same preview; local projects off by default | the spans stay in `project.json`, editable | yes, per project / lists spans and instances | 1-3 events and one folder per project |
| B5 dual-write | R2 | render the folds (render version, §23.1.8), local-only tags and the unparsed sidecar into `tags.json`/`samples.json` in the 1.4 format; keep writing the `devices/` attrs | a rollback to R0 finds the same file content, offline too | — | today's cost (about 300 KB rewritten per change, debounced) |
| Re-entry | R1b and R2, every start | re-run each import past its watermark: `tags.json`/`samples.json` when their hash differs from the last render (entries equal to a render in the normal form skipped); attrs `meta` entries after the last dual-write (deduped by device, t, field, value); changed `device_meta.json` entries → Lab edits or conflict entries; a changed span → a dialog entry; a `machine.layouts[X]` that R0 erased (it rewrites `working.json` as v1, `app.py:4303-4327`) → re-seeded from that layout's legacy keys | as B1 | yes / yes | seconds |
| I1 identity | R3 | new files only in the Lab (`systems/`), one commit per user action; `bound:` facts appended, never back-filled | git history; revert the commit | — | — |
| I2 system from project | R3, optional | "Create system from project…" proposes tracks and bindings from the project's named channels; preview first; one commit; re-running proposes only what is missing; never automatic | git revert | yes / yes | ~1 d to build |
| S1 substrate | R4 | write contract, leases, holds, ControlTap; P5 (two writers interleaving) becomes a regression test | switch `FERRODAC_SYSTEM_CONTROL` off: the policy hook then admits every write | — | — |
| O1 operations | R4 | new per-machine files (recovery log, approvals); the system device appears in the catalog | switch `FERRODAC_SYSTEM_CONTROL` off; the per-machine files stay (audit evidence) | — | — |
| O2 drivers | R4 | LSC and TPG readbacks; Edwards write if approved | previous build | — | ~3-6 d + bench validation |
| F4 fleet flag | R5 | offered once the fleet list shows no agent below R1b for 30 days; a user sets `min_client` in `lab.json` (in git, so the history shows who); the write guard then strips `legacy` keys and `#` route targets from shared layouts on the next save, and the canonical writer stops escaping non-ASCII | tag + bundle; the values remain in history and in each `working.json` | — | one commit per layout over time |
| HP hub projects | R5 | once the fleet list shows no 1.4 or R0 agent: the hub stops materialising project content; durable project tombstones; `GetGitCredential` bound to the hub's own Gitea host; then the content mirror stops; later the proto content fields become `reserved` | hub backups + image tag | — | the redeploy window |
| E1 end of legacy | R5 | once the fleet list shows no agent below R2 for 4 weeks (operator override possible): stop the dual-writes, switch the bridge off; legacy publishes are answered `ok=false` (§23.1.8) | the legacy files stay on disk, frozen; the data-root README says so | — | — |

#### 23.8.4 Order of hub redeploys and client upgrades

1. R0 on every bench, any order. No hub change.
2. Hub ops: the Gitea profile on, nightly Gitea bundles, one tested restore.
3. R1a on the benches, any order.
4. R1b once every bench runs R0 or newer.
5. **R2: the hub first** (dry run against the live volume, then the redeploy), verified
   (H3), then the benches.
6. R3 and R4 on the benches. No hub change.
7. R5: the hub first (additive proto fields, which old clients ignore), then clients.

**Gates read the fleet list** (§23.2.7): "no agent below version X seen in N days" for
R1b (X = R0), the R2 benches after H3, F4, HP and E1, each with an explicit operator
override that names the agents not seen and the viewers shown as unknown. The hub keeps
no census; the client-only list suffices because every agent's catalog entry carries its
version (`net/convert.py:118`). Until R0 is everywhere, a 1.4.0 bench silently undoes an
L2-refused edit, drops `run_dir`/`immutable` from its own recording tags on a render,
and forgets hub projects on Disconnect.

No proto change and no hub image redeploy is needed for R0, R1a, R1b, R3 and R4.

#### 23.8.5 Mixed versions

| Situation | What happens |
|---|---|
| Per-clone attributes | invisible to 1.4 (per clone, on new benches only). A tracked `.gitattributes` would make 1.4 drop a colleague's rename (VERIFIED by the judge), hence per clone. R0 removes the block on a rolled-back bench |
| Typed merge commits | 1.4 fast-forwards to them as ordinary commits. A 1.4 bench that merges second still keeps ours and can drop a colleague's edit, until it is upgraded |
| `_conflicts` in files | `Project.save` keeps it (it writes the whole meta); `set_sources`, `set_source_name` and the 1.4 layout autosave drop it, which silently "resolves" the conflict to the 1.4 value (documented) |
| Hub record on a legacy reconnect | 1.4.0 and R0 re-apply the newest record at an equal version and push what it wrote; the mandatory content mirror keeps that record equal to the merged git tree, and R0 stops re-applying an equal version (§23.2.2) |
| Channel wiring | in `source_wiring.json`, which no 1.4 writer touches; a 1.4 rename rewrites only `source_names.json` |
| Layout v2 | 1.4 loads it (devices and dock read with `.get()`); its autosave writes devices, dock and `#` routes back in, as version 1; new clients read that file with the same schema, type those keys `legacy` and never apply them (no ping-pong) |
| Unique panel ids | 1.4 imports them |
| Canonical JSON | non-ASCII escaped and known keys in 1.4's order: no churn when versions alternate |
| Lab repo | 1.4 lists "Lab … (needs a newer ferroDAC)"; the deletion is guarded (§23.2.2) |
| Unit journal | 1.4 keeps its local `device_meta.json`; its edits reach the Lab by re-entry when the bench upgrades |
| Project span | 1.4 edits spans and scopes procedures by them; new benches read `watch: "campaign"` as the same span until the instance migration; a later span change becomes a dialog entry |
| 1.4 bench ↔ R2 hub | tags and samples work as today: creates always accepted; edits and deletes of legacy-only records accepted as field diffs; edits of records a new bench edited refused visibly (or snapping back on 1.4.0) and kept as a conflict alternative; no campaign refs on its tags; campaign windows and facts invisible (optional SYSTEM bands, Q-L11); after E1 every publish answered `ok=false` |
| R2 bench ↔ R2 hub | per-field merge, history, conflicts; campaign windows and facts shared live |
| R2 bench ↔ 1.4 hub (wrong order) | compatibility mode with the chip "upgrade the hub"; 1.4 edits of native records become conflicts; campaign windows and facts stay local |
| Rollback to R0 and back | R0 finds current `tags.json`/`samples.json`/attrs and skips `logs/`; the re-upgrade imports what R0 wrote meanwhile (re-entry) |
| `track:` keys in shared layouts | 1.4 keeps such a route as intent (`workspace.py:1690-1699`, VERIFIED) and renders it blank (INFERRED; a test must show that a 1.4 re-save keeps the route). The app warns before a shared layout uses track keys while 1.4 benches use the project |
| System device | 1.4 viewers see its sources and an unconfirmed "Trigger Abort" button (Q-C9); they cannot start operations |
| Lease refusals | 1.4 viewers receive them as Ack detail text |

### 23.9 Architectural flags (each needs the user's yes)

| # | Change | Kind | Release | Non-architectural alternative |
|---|---|---|---|---|
| A-1 | A `logs/` group in every Zarr store, bench and hub: uint8 JSON-lines arrays with the bytes-only codec, an offset index, a commit point and a hash chain; a store id in `logs/zarr.json`; a store `README.md` | storage format | R2 | keep `tags.json`/`samples.json`/attrs as the rest: no history, whole-file rewrites, the O(n) attrs log; contradicts "in the Zarr store" |
| A-2 | The `Store` service gains `GetLogState`/`AppendLog`/`WatchLogs` and their messages, with the hub's `lab_id` in `LogState`/`LogAck` and `prev_hash` in `LogBatch`; additive, `CONTRACT_VERSION` unchanged | proto | R2 | a client-only cut: logs rest locally and the wire stays `Tags`/`Samples` LWW; campaign windows and facts are then not shared at all |
| A-3 | Hub `LogHub`: replicas in `hub.zarr/logs`, fsync commit on its own executor, fan-out before the ack, a RAM-only mode, `logs/` skipped in `ListSources` and the sweeps, append-only JSON-lines log backups, a `lab_id` in the deployment config | hub | R2 | none that shares facts or campaign windows |
| A-4 | Tags and samples: whole-record LWW → per-field causal merge (multi-value registers, add-wins sets for projects, refs, parents), written as field diffs by every writer; `Marker.version` becomes the legacy render version; conflicts become user state | data model | R2 | keep LWW, losing concurrent edits of different fields and the live-tier conflict dialog |
| A-5 | Writer identity = a store id minted with `logs/`, rotated before the first append when a copy, a restored backup or a fork is detected (install id, an outside high-water mark); event ids `<writer>.<stream>.<row>`; the install id also names a system's controller | data model | R2 (controller R3) | the hostname, which collides for cloned PCs and splits history on a rename |
| A-6 | Device provenance → the replicated `facts` stream: one event per flush, stamped at the change, no back-extrapolation, new fields `name:`/`wiring:`/`project`/`bound:`/`instrument`/`file:<role>`; σ chosen at acquisition from the Lab; no correction overlay; attrs dual-written until R5 | storage format | R2 (`bound:` in R3) | keep the attrs log on each bench, so provenance never leaves the bench |
| A-7 | The legacy bridge refuses a 1.4 edit of a record a new bench has edited (it snaps back; the value is kept as a conflict alternative); creates, edits and deletes of 1.4-only records accepted as field diffs; after E1 legacy publishes answered `ok=false` | hub behaviour, mixed versions | R2 | accept every 1.4 edit as LWW (silently overriding concurrent edits), or make 1.4 read-only for tags (1.4 alarms then lost from the shared view) |
| A-8 | `EXPORT_VERSION` 3 → 4: `events.jsonl`, `provenance.csv`, provenance timelines in the manifest; store-slice exports carry filtered export logs | export format | R2 | `tags.csv` only: no edit history, no names, wiring or certificate in effect |
| A-9 | Rolling the hub back from R2 requires parking `hub.zarr/logs`; the hub must be deployed before any R2 bench | hub operations | R2 | also ship a 1.4.x hub patch with the reserved-group skip |
| A-10 | 1.2 project spans become campaign definitions (Lab) and window events with deterministic ids; the span stays as read-only legacy | data model | R2 | keep the project span as the only campaign notion |
| A-11 | The hub project record becomes an index entry derived from `project.json`; its content is republished write-only after every push until HP, so 1.4 and R0 benches never revert git edits. No hub code change | data model | R1b | keep applying content and stop only the autosave bump (the 1.4.x stopgap): two channels for one datum remain |
| A-12 | The Lab repository as the reserved hub project id `ferrodac-lab`, provisioned through the existing PublishProject + Gitea path; 1.4 benches list it as a project | data model | R1b | a hand-provisioned Gitea URL in settings, or a local-only Lab (nothing shared) |
| A-13 | Typed files gain the reserved `_conflicts` and `format` keys and are written by one canonical writer; document and byte conflicts become committed sibling files | storage format (tracked files) | R1a | keep-ours and abort (today) |
| A-14 | The layout split: shared `layouts/*.json` v2; `working.json` v2 `machine.layouts`; a bound shared layout offered per project; unique panel ids. Behaviour change: a colleague's layout no longer adopts their devices or window geometry | storage format | R1b | keep one session dict in shared layouts (devices and window travel; the ping-pong stays) |
| A-15 | Lab formats (`format` as the version key everywhere, ISO-8601 UTC times, one `retired` flag; `FORMAT.md` in every repo): `lab.json`; `spec.json` incl. the default uncertainty model; `unit.json`, `journal.md`, immutable `certificates/`; `campaign.json`; `system.json`, `bindings.json`, `operations/*.json` | storage format | R1b-R4 | definitions stay in code and per-machine files |
| A-16 | Per clone, never tracked: `.git/info/attributes`; `.git/ferrodac/{sync.json, docs.json, conflicts.json, backup/, backup.json}` (`backup.json` = the 1.4.1 F1 watermark, never deleted; unreadable copies kept as `backup.json.corrupt-<stamp>`) (the record version moves out of `project.json`); per machine `hub_index.json` | storage format (untracked) | R1a | per-command `-c core.attributesFile` for the attributes (Q-F1) |
| A-17 | Git becomes mandatory for shared content; MinGit bundled in the Windows build (tens of MB, GPLv2 notice); Gitea mandatory and backed up, since it holds the Lab and the targets of the store's certificate references | dependency / deployment | R0-R1a | git optional, shared content silently unsynced (today) |
| A-18 | A new typed file `source_wiring.json` (wiring notes, decision D), separate because 1.4 rewrites `source_names.json` | storage format (additive) | R1b | wiring only as notes inside systems |
| A-19 | Identity concepts (instrument type/unit, acquisition channel, track, the time-interval binding table) and the reserved `track:` series namespace that layouts, exports, replay and procedure sinks may reference | data model (client-only) | R3 | none needed; flagged because layouts and exports start carrying a new kind of key |
| A-20 | The write contract: `Origin` on writes, `WritePolicy` in `_write_confirmed` on the lane thread, `WriteOutcome`, `WriteRefused`, strict setpoints, the readback declaration (`readback_of`, measured or echo), declared internal actuations; the GUI-independent ControlTap | core and driver contract (not wire, not storage) | R4 | classify outcomes by error text and read `engine.latest()` (fragile; freezes when the GUI stalls) |
| A-21 | The system device: a virtual device (driver `system`) with one `abort` sink and `op.*` fact sources over the existing catalog, Command, prompt and tag RPCs; no start sink in v1 | device contract on the existing wire | R4 | this *is* the non-architectural path (chosen over A-24) |
| A-22 | Hub: a never-drop control queue for Command/Configure/Abort, separate from frame demand; an Ack wait per command that fits slow drivers | hub | R5 | viewers treat a missing Ack as unknown, confirm through the state source, re-send the idempotent Abort (v1) |
| A-23 | `CommandRequest.by` and an idempotency key; token enforcement (RBAC §13); TLS | proto + hub | R5 | no remote start (v1) |
| A-24 | Dedicated `RunOperation`/`WatchOperations` RPCs with a progress stream | proto + hub | not chosen | A-21 |
| A-25 | The hub stops materialising project content; Gitea bundle backups; durable project tombstones; `GetGitCredential` bound to the hub's Gitea host; later the proto content fields `reserved` | hub, then proto | R5 | keep the write-only content mirror for good |
| A-26 | An append-only command/control log and a sink-value state stream in the store | storage format | deferred | audit as tags (chosen for v1) |
| A-27 | Principles: §7.5 "we don't record commands" now has an exception (operations and system actuators, recorded as tags); §20.5 "freeze the bytes into the store" becomes "path + sha256 + commit; git history is the freeze; exports copy the bytes", which requires that the **Lab history is never rewritten** | design principle | R1b-R4 | copy certificate bytes into the store at record time |
| A-28 | Design record: §20.1 becomes "the one channel that owns a datum resolves its conflicts" (git resolves definitions with the typed merge; for documents it defers to the room); §8.2's layer table and conflict paragraph replaced by §23.0/§23.2; §20.4's Nextcloud instruments folder superseded by the Lab repository | design record | R1a | — |

### 23.10 Open questions for the user

Each has a recommendation and states the trade-off. Resolved questions are dropped
without renumbering (Q-F8: the content mirror is the doorbell; Q-C10: no Pause in v1).

**General**
- **Q-G1 Who gets the conflict dialog automatically?** Recommended: only benches whose
  own edit is among the alternatives; the others see the chip count. Alternative: every
  bench that pulls the conflict (louder; more interruptions).
- **Q-G2 One "Your name"**, asked once and used for commit authorship, conflict display,
  room presence, the tag `origin_id` and the operation `by`? Today `git/name` exists
  (`app.py:4561-4582`), but `collab/name` has no setter and user tags carry
  `origin_id ''`.
- **Q-G3 Numbering**: this is §23 because §22 (the display plane) is referenced 46 times
  in code and tests. OK?

**Live tier and store**
- **Q-L1 Ordering**: the hub stores and relays and does not order (causality, Lamport,
  event times; the fold is verified order-independent). Alternative: hub sequencing (one
  linear history, but offline benches see their state reshuffled on reconnect, and a
  wiped hub cannot be refilled without picking an authoritative bench).
- **Q-L2 1.4 edits of a tag a new bench already edited**: refuse visibly and keep the
  1.4 value as a conflict alternative (recommended; creates and edits of 1.4-only tags
  still work) or accept as LWW (silently overrides concurrent edits, as 1.4 does today)?
- **Q-L3 Placement of the RPCs**: on the existing `Store` service (recommended; the
  literal "through the store sync") or a new `Logs` service. The same proto change
  either way.
- **Q-L4 Concurrent drags of a tag's time** on two benches: a conflict to pick
  (recommended; consistent with every other field) or "the later drag wins" silently?
- **Q-L5 Delete vs. a concurrent edit**: keep deleted with a "Restore?" notice
  (recommended), a full conflict dialog, or "the edit resurrects it"?
- **Q-L6 Redaction**: logs are append-only and replicated, so a secret typed into a tag
  comment can be hidden but not erased. Is an operator tool needed that rewrites every
  replica of one writer's log (and rotates that writer), or is "hide" enough?
- **Q-L7 Replica refill**: any bench may refill a wiped hub of its own lab (`lab_id`), so
  the lab survives losing the hub or any one bench. Until per-writer keys exist (RBAC
  §13) that also lets a client forge another writer's events, as forging a tag is
  possible today. All benches, or admin only?
- **Q-L8 Store-less hub** (`HUB_STORE_OPTIONAL=1`): relay logs from RAM with a "not
  durable" chip, or refuse logs there?
- **Q-L9 Export privacy**: should `events.jsonl` carry the full edit history of exported
  tags (who changed what; current design) or only their final state?
- **Q-L10 Facts stamping** at the moment of the change instead of today's first sample of
  the oldest pending segment, which can be minutes early while the writer backs off. More
  correct, but a behaviour change. OK?
- **Q-L11 Campaign bands for 1.4 benches** (the hub renders runs as fixed SYSTEM tags of
  kind `campaign`) during the rollout, or leave 1.4 without campaigns?
- **Q-L12 Storm guard**: a token bucket per device and tag kind (a burst of 20, then 1
  per 10 s; the excess coalesced into one region tag per burst): about 10 000 events a
  day for one flapping device instead of about 950 000. The right default, as a lab
  setting?
- **Q-L13 Dual-write window**: renders and attrs kept current until 4 weeks after the
  last legacy client. Right for your lab, including the Windows bench?
- **Q-L14 A late campaign End** (an offline bench ended a campaign others kept working
  on): the End does not cut work it had not seen and becomes a proposal (recommended), or
  the earliest End wins outright, as the 2026-12-15 campaign revision said (simpler, but
  the benches that kept working see the campaign end in the past and their later tags
  lose the stamp)?

**Files tier and Lab**
- **Q-F1 Attributes mechanism**: decided as per-clone `.git/info/attributes`. Verified
  alternative: `git -c core.attributesFile=<file>` per app command gives the same `-merge`
  behaviour and leaves no residue, so a bench downgraded to 1.4 (or a user's own git) does
  not inherit whole-file keep-ours; but then a power user's manual `git pull` writes
  markers into JSON. Suggestion: per-command for app operations, and write
  `info/attributes` only after the fleet flag.
- **Q-F2 Layout split**: (a) is the panel arrangement shared (recommended: yes,
  advisory, the newer side wins silently) or per machine; (b) routes into another bench's
  device sinks per machine (recommended); (c) is it OK that benches with different
  hardware see each other's charts in the shared Main layout (absent sources as
  placeholders, §6.1); (d) is it OK that opening a colleague's layout no longer adopts
  their devices and window geometry?
- **Q-F3 Two offline campaigns with one label**: ask via the dialog (decision E;
  recommended) or merge automatically (the old draft)?
- **Q-F4 A bench without git**: index entries only (recommended) or a read-only render
  of the write-only record content (only possible until R5)?
- **Q-F5 Procedure code conflicts**: keep both and ask (recommended; no automatic line
  merge for executable code) or git's line merge when hunks do not overlap (the trust
  prompt re-asks on the new sha anyway)?
- **Q-F6 Built-in uncertainty specs**: exported as editable type folders (versioned;
  anyone may edit; the code stays the factory default; recommended) or read-only factory
  types plus per-lab overrides?
- **Q-F7 Certificates people keep in Nextcloud**: copy the PDF into git
  (self-contained; the repo grows about 0.1-2 MB per certificate) or store only a link
  (smaller, but it can dangle)?
- **Q-F9 Lab provisioning**: automatic by the first new bench that connects (announced
  in the status bar; recommended) or an explicit "Set up shared Lab" button?
- **Q-F10 Fleet flag**: set by a user, offered once the client-only fleet list shows no
  older agent for 30 days (recommended), or set automatically from that list (viewers
  without devices are invisible to it)?
- **Q-F11 `device_meta.json` after the import**: left in place, read-only, as a backup
  (recommended), or archived after a grace period?
- **Q-F12 MinGit**: confirm the size budget, and verify the shell-function credential
  helper on the Windows box (else switch to env-passed `http.extraHeader`).
- **Q-F13 Gitea in the default compose**, with git-bundle backups, and `GetGitCredential`
  bound to the hub's own Gitea host?

**Identity**
- **Q-I1 Unit ids** `<type id>-<serial slug>` (a natural key, so two benches creating the
  same physical unit offline converge on one folder; recommended) vs date + random (no
  accidental merges, but duplicates of one unit need a manual merge). Units from an
  instance-id key are flagged "needs a serial": acceptable?
- **Q-I2 The Lab history is never rewritten** (no force push, no squash), so certificate
  references never dangle. Accept as a rule (A-27)?
- **Q-I3 A project-level unit link**: the instrument behind a channel is declared only in
  a system binding table (recommended; a lab creates a simple system for loose bench
  sensors) vs also a project-level "connected to unit X" for channels outside systems (a
  second wiring table to keep consistent). Decision D's names and wiring notes stay in
  the project either way.

**Control**
- **Q-C1 Operation language**: declarative JSON steps (reviewable git diffs, statically
  checkable, rendered directly as the step list, readable without the app, merged by the
  typed engine; recommended) vs Python like procedures (more powerful, needs a trust
  record, cannot be checked in advance). The interpreter's internal `OperationContext`
  keeps a trusted Python front end possible later.
- **Q-C2 Manual override while an operation holds a lease**: block all other writers
  until Abort (recommended, with an always-visible one-click Abort) vs "Take manual
  control", which aborts the operation first. Also offer "Abort and leave the hardware as
  it is" (skips the safe state; critical confirm; tagged)?
- **Q-C3 Remote start in v1?** Recommended: no. In v1 an operation is started, its
  questions answered and a crash recovered at the controller PC; every PC sees the panel
  and can Abort. Remote start, remote answers and recovery come in R5 with
  authentication, a never-drop queue and an `on_hub_loss` rule. Trade-off: until R5 a user
  at another PC must walk to the bench or use remote desktop, vs an unauthenticated start
  path over a queue that drops the oldest command. Driving single valves remotely through
  the device settings stays possible (with permissives).
- **Q-C4 App shutdown during a run**: refuse to quit until it finishes or is aborted
  (recommended default), run the safe state then quit, or quit and leave the hardware as
  it is (today's driver philosophy, recorded as `abandoned`)?
- **Q-C5 Pumps in the vent example**: enable start/stop/vent in the Edwards nEXT driver,
  which is read-only by construction today, or keep pump control in the LSC firmware or
  a dedicated controller? Should Shelly relays become sinks?
- **Q-C6 Approval gate**: any change to a controlled system except its labels and
  descriptions (operations, safe state, permissives, logic, tracks, controller, every
  binding row) pulled from git disables its operations on the controller bench until an
  operator there reviews the diff and approves (recommended; per machine, by content
  hash). Trade-off: protection against a colleague's edit silently changing what a button
  does, vs one extra click after each edit. Who may approve once RBAC exists?
- **Q-C7 Standing permissives on every write path**: should a rule like "the vent valve
  opens only if the turbo is below 50 Hz" also refuse writes from the plain device
  settings, routes, the local API and other PCs (recommended), and should a local
  "Override permissive…" (critical confirm, tagged) exist? Trade-off: protection vs the
  people who drive valves directly from the device settings today.
- **Q-C8 Logic outputs** ("at atmosphere"): derived and recomputed wherever shown
  (recommended; consistent with §7.5; a corrected binding re-derives history) or
  persisted on the controller (simpler for 1.4 viewers, but it freezes old bindings)?
  The controller's own decisions (`op.*.ready`, `op.*.state`) are stored either way.
- **Q-C9 Abort for everyone**: in v1 anyone can Abort from any PC, hub viewers included;
  once RBAC exists, Abort from any authenticated surface and Start with the Operator role.
  Trade-off: 1.4 viewers render the abort sink as an unconfirmed "Trigger Abort" button
  (`ui/docks.py:869-872`; new clients hide it from `sink.list` in favour of
  `system.abort`), so a stray click aborts a run and drives the safe state (valves close
  mid-process). A reason prompt would slow a real emergency, so none is asked. Agree?
- **Q-C11 Automation**: may a tag, a procedure result or a schedule start an operation
  ("vent automatically after the bake-out report says done")? Recommended: not in v1;
  operations start only on an explicit request.
- **Q-C12 Systems spanning several benches**: v1 requires every actuator and every input
  the control path reads (guards, conditions, confirms, permissives, logic) to be local
  to the one controller bench (display-only tracks may come from anywhere). Acceptable,
  or is a cross-bench system needed soon? It would need A-22 and A-23 first.

**Rollout**
- **Q-R1 Release order**: the files tier first (R1a/R1b: no hub redeploy, fixes the
  active bugs; recommended) or the live store first (history and per-field merge for tags
  sooner, but a hub redeploy before the bug fixes)?
- **Q-R2 Rollback floor**: once R1a has run, a bench rolls back to R0, not to 1.4.0
  (1.4.0 would block syncs on the leftover per-clone `-merge` and, after R2, show a
  phantom `logs` source). Acceptable?
