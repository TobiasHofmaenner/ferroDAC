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

**A device's channels may change while it runs** (decided 2026-12-24, field report: a gauge
plugged into a running TPG 256 A had no channel until the device was removed and added
again). The driver looks for it once per poll cycle (`BaseDevice._before_cycle`), replaces
its channel lists and is announced again like after a changed control. Rules: a channel id
means the same input for good; a channel is only ever added, never taken away while the
device runs (a loose plug must not cost a chart its source); another kind of sensor on the
same input keeps the id and changes name, σ model and controls. A project's curated list
hides what it does not name, so the computer that runs the device adds the new channel to
the active project's list, if that list shows the device already
(`MainWindow._curate_new_channels`). New means: not there at the last look, which is kept per
device in the app's settings, so a gauge plugged in while the app was closed counts too; at
the first look nothing does. A channel somebody curated out stays out while its gauge stays
plugged in; a gauge plugged into an empty input is shown again. Only for drivers that say so
(`channels_follow_hardware`). Elsewhere a longer channel list says nothing about hardware: a
cloud account or a Python device has no channels, or a placeholder, until it has connected,
and taking those for new put every curated-out channel back (found in review).

The TPG 256 A is asked for its **unit** at the same looks: it sends bare numbers in the unit
set at its front panel, so a change from mbar to Pa made every value 100 times too high under
the old unit. The channels keep the unit they were announced with, because charts and stored
data name it, and the driver converts. Values read in the at most five seconds until the look
are still wrong; asking before every value would cost a reading in ten.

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

**Instruments that only send (decided 2026-12-23, Extech SDL200).** An instrument that
streams by itself, and cannot be asked, gives a driver no transaction to check. Three
rules follow (the lost bytes and the wrong port speed were both recorded on a real meter):

- Without a checksum a message is accepted only if every byte is one the instrument can
  send, and only if its bytes arrived together. Bytes lost in between can join the head of
  one message to the tail of another into a perfect one with a wrong number; only the
  pause tells. So the driver's own reader thread times the bytes (§21.4, device I/O),
  and the poll never takes them from a buffer of unknown age.
- Bytes that keep coming without making a message mean the port, not the instrument: the
  driver opens it again. Another program had set the port's speed, and nothing but a new
  open would have ended it. Silence keeps the port open (the instrument may be off).
- Discovery listens, bounded, and offers the instrument only on evidence that sets it
  apart: for the SDL200 all four channels and then the round beginning again, because
  one maker uses the same format for many meters, a twelve-channel one among them. A stream in
  the right format from fewer or more channels is logged and tried again, not offered
  under a wrong name.

Details: [extech-sdl200-driver.md](extech-sdl200-driver.md).

### 5.5 Finding serial instruments: a found port is left alone, a connect goes first (decided 2026-12-31)

Discovery is one thread. Every two seconds it lists the serial ports and lets each driver
look, one after the other in the order of their ids, at the ports it has no answer for yet;
a look opens the port, asks (or listens), and closes it, all under a claim that the whole
process shares (`core/serial_arbiter.py`, whose docstring is the contract). Nine drivers
take 30 s to look at one silent port. Until 1.4.6 they did that also after one of them had
recognised its instrument, and Add then met a look that had nothing to find: 23 s to wait
in the middle for an instrument added when it appeared, 32.7 s at most, and one Add in
thirty failed (simulated bench, 2026-12-24). Two rules end that:

- **A port with a sure find is left alone** by the other drivers. Sure means evidence that
  only this instrument gives:

  | driver | sure | because |
  |---|---|---|
  | Edwards nEXT | yes | the pump names its type (`nEXT…`), on an Edwards USB bridge |
  | Extech SDL200 | yes | its own message format, four channels and no fifth; with no line towards the meter no other driver could learn more |
  | INFICON BPG400 | yes | two frames with a good checksum that name the sensor type |
  | Keithley 6221, LSA3.1, LSC | yes | `*IDN?` names the model |
  | TPG 256 A | yes | only a six-channel MaxiGauge acknowledges `TID` and names six gauges |
  | Modbus temperature | **no** | any slave at address 1 answers the read of a register |
  | QMS 200 | **no** | one digit is no name. And a sure find is looked at again now and then, but this look switches the analyzer to computer control |

  For the two guesses everything stays as it was: the others look, and the real instrument
  is offered next to a wrong guess.
- **A connect goes first.** From its first try to its last, the manager's pauses between
  them included, no new look starts on the port it wants. A look in flight cannot be
  stopped, it is waited for: the slowest is the QMS 200's with 16 s at a silent port, the
  tries of a connect last 32.75 s. So the Modbus module, whose find is a guess, can still
  take 16 s to add. Wanting a port keeps looks away and never another connect: two devices
  on one port compete as they always did. It ends with the connect, however that ends.
  An active device whose link is lost is connecting too, between the tries of the reconnect
  supervisor as well: a pump switched off and on for 15 to 25 s was measuring again up to
  21 s later when the others took their first look in those pauses. This one has a limit,
  a minute (`LINK_LOST_FIRST_S`), and ends at once when the port is gone: another
  instrument may be there by then, and it is found though the lost device is still listed.

**When a sure find ends.** Nobody may be kept away from an instrument that is no longer the
one that was found:

- The port is gone, or another adapter has its name (USB serial number, location and
  hardware id are compared between two port lists).
- A device takes the port. When it lets go, all may look, whatever is on the cable then.
- Its own driver no longer recognises it. When another driver wants to look, the arbiter
  asks the finder again first, at most every 20 s. That is how a cable moved to another
  instrument behind the same adapter is noticed, which no port list shows. Before, only the
  three drivers that look again after 30 s ever found theirs after such a swap; now those
  that had not looked yet do as well. 20 s, so that the longest wait of the three does not
  grow (simulated: 29 s, it was 32), though at a single moment it can be 20 s longer.

**What stays.** The order of the drivers, so nothing appears later at the start. A driver's
own memory of a port: one that said no looks again after 15 to 30 s or not at all, and the
old find stays offered next to the new one while the adapter is plugged in. What a cable
moved within the first half minute after plugging in leads to is found up to 33 s later than
before: the looks that were under way then come after the check now.

**What it costs.** The looks that a find spares its port are put off, not saved: 30 s, once
per port and start, as soon as the find ends with the port still there, be it that the
instrument was switched off before anybody added it, or that a device let the port go. In
that half minute

- Add of the same instrument, on again, may have to wait for a look in flight, 16 s at most
  (the QMS 200's); it does not fail. So Add is immediate while the find stands, not always.
- An instrument that is plugged in at another port is offered up to 25 s later than before,
  since discovery is one thread. One look per pass at such a port would end that (tried:
  27 s became 5), for a swapped instrument found up to 12 s later.
- An active device whose instrument was off for longer than its minute, up to some 100 s,
  may be measuring again up to 16 s later.

A device that was removed is offered again after the next driver, not at the end of the
pass: discovery publishes its list after each driver, also when nothing has changed.

**Two drivers, one port.** Of two drivers that are both sure, the first in order is offered
alone: each asks for its own instrument's name, no instrument gives two. A driver from an
extension does not take part, since the published interface says nothing of being sure: it
looks at every free port as always and keeps nobody away, and an instrument that both an
extension and ferroDAC know is offered twice, the user chooses. That holds for an
extension that subclasses one of our drivers too, though it inherits what is sure: each of
ours looks under its own fixed name (`who`), so to the arbiter the two are one driver.

All drivers now open their port exclusively on Linux too (TPG 256 A, QMS 200, Keithley 6221
and Modbus did not): a second program gets an error instead of half of every answer. Not
done: probing several ports at once, or one question for several drivers, which would
shorten the 30 s of a silent port.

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

**A port name is no identity (decided 2026-12-23, 1.4.6).** Opening a session or
layout used to *adopt* a uuid whose fingerprint this machine had never onboarded, so
an instrument carried to another bench kept its uuid. Where the driver has no serial
number to go by, the hardware id is only the port (`TPG256A:COM3`), and that matches
whatever instrument answers on this machine's COM3: opening bench A's layout gave
bench B's different instrument A's uuid, and both recorded under the same keys on the
hub. The rule now (`DeviceManager.request_devices`):

- An entry whose hardware id names only a port, and whose uuid this machine's registry
  does not know, is **left off**: not adopted, not aliased, not waited for, its options
  and saved outputs not applied. The layout's routes and charts keep its keys and show
  the colleague's data from the hub, also when the layout was opened before the hub link
  was up (`Dashboard._bind_appeared`). The user adds the local device, which gets this
  machine's own uuid. The open's status line names each such device and says why; the
  log line also has the uuid. No later start says it again (the next autosave drops the
  device from the session), so the line is kept on for 15 s in all: the hub client's
  lines stand behind it, and it comes back after any other message
  (`LastingLine`).
- **So is an id the session itself shows to be shared.** When it holds an id and its
  port-scoped form (AVD-12: `TPG256A:0001` and `TPG256A:0001#tpg:/dev/ttyUSB1`), the
  bench that saved it had two instruments with that id, and the plain one fits either:
  adopted, it went to whichever was found first. A registry that knows the plain one's
  uuid but not the scoped one's (an older copy of the file) switches the first
  instrument on as ever and gives the second a uuid of its own at once, so that it does
  not pass for the first.
- **The driver says which ids those are.** `BaseDevice.port_identity` is what it knows
  of a device from the probe; `port_only_id(hardware_id)` reads an id in a saved
  session when no such device is here. A doubtful id counts as a port: one click on Add
  against two instruments' data under one key.

| Driver | Hardware id | Only a port when |
|---|---|---|
| `tpg256a`, `qms200`, `modbus_temp`, `inficon_bpg400` | USB adapter's serial number (`:if<n>` for its further ports), else the port | the adapter has no serial number |
| `keithley6221` | the instrument's (`*IDN?`), else the adapter's serial number, else the port | neither has one |
| `lsa31`, `lsc` | the instrument's serial number, else the port | it reports none |
| `edwards_next` | the pump's or its controller's serial number, else the instance id (serial port or USB path) | neither has one |
| `camera` | the path Qt opens it by | always, except a Windows path that holds the camera's own serial number |
| `python_device` | an id minted with the device | never |
| `shelly_cloud`, the simulated devices | a constant | never (see below) |

  Two traps on Windows: a USB device without a serial number is named after its place on
  the bus (`6&2afb51a5&0&2`), and pyserial reports that, or for an FTDI adapter its first
  field, as the serial number (`usb_serial_is_own`). And the port-scoped form
  `<hardware id>#<instance id>`, which the manager gives the second of two devices that
  share a hardware id (AVD-12), counts as a port: only the port tells the two apart.
- **The machine that saved the session** knows the uuid from its registry, so its own
  sessions and layouts open as before. What an older version adopted, or noted as an
  alias, stays in force and is not rewritten.
- **The registry file was lost or reset there.** Its own session is then treated like a
  foreign one: the port-only devices are left off and named at the start, and one the
  user adds records under a new uuid, its earlier data staying under the old one. It is
  not taken back silently, because nothing on disk tells this case from a second machine
  the data folder (`Documents/ferroDAC`, with its sessions and store) was copied to or is
  synced with, whose COM3 is another instrument. Restoring `registry.json` from a backup
  brings the uuids back. Devices with a serial number are adopted again as ever. Because
  a port-only device's uuid comes back from this file alone, a save that failed (a virus
  scanner holding it) is made up for with the next autosave, or when the app closes
  (`DeviceRegistry.save_pending`).
- **Mixed versions:** a bench on 1.4.5 or older still adopts. Updating it does not undo
  that (records stay as they are): the two instruments share the uuid until the
  bench that took it over has the record removed from its `registry.json` by hand.
- **Not covered:** ids that are no port and still do not tell which instrument it is. A
  constant (`shelly-cloud-account`; the simulated devices, on purpose alike everywhere),
  an adapter with a factory serial number many share (`0001`, unless the session shows
  it, above), and an LSA3.1 whose EEPROM is blank (`UNSET`) are adopted as before.

### 6.2 Telling same-named devices apart (decided 2026-12-23, 1.4.6)

Most drivers give every instrument one constant name, so two "TPG 256 A" on a bench,
or one here and a colleague's on the hub, clash by construction. Their data never
mixes (§6.1); the screens mixed them: one Sources group with interleaved identical
cards and a ⚙ that opened only the first device, equal legends, two "Setpoint" in a
route menu, an export column "X (2)". Request #22.

**Groups are per device id, never per name** (`ui/workspace.source_groups`: Sources
and Curate; folding and ⚙ with them). Inputs, detectors and processors keep their
group by origin. Same-named devices stand next to each other.

**A clash adds the first thing that separates the devices** (`core/devicenames.
distinguish`), in this order:

| | shown | note |
|---|---|---|
| 1 | asset tag from the device's journal | not when two known devices share one journal entry: it is keyed by the raw hardware id, which two instruments behind one adapter have in common, and nothing says whose tag it is |
| 2 | bench, by its host name | when they are on different benches (the hub's agent id; a device in the local store was on this one) |
| 3 | the instrument's own serial | only drivers with `BaseDevice.instrument_serial`: LSA3.1, LSC, Keithley 6221, Edwards. Any other hardware id is the USB adapter's serial, printed nowhere a user looks |
| 4 | port (`COM6`, `/dev/ttyUSB0`) | a viewer and the store know it only where the driver builds the instance id from it |
| 5 | `#1`, `#2` | in the order they were onboarded here (the registry), others after them by id |

The serial was behind the port until 2026-12-24. It comes first because it stands on the
instrument and stays when it is plugged in elsewhere, and because the instance id of an
LSA3.1, LSC or Keithley 6221 holds its serial, so a viewer never learns its port: one
pair of LSA3.1 read `COM5` / `COM6` on its own bench and `24-280` / `24-281` on every
other, and on its own after a restart with one unplugged. The card in the Devices window
adds the port of a device that is told apart by something else.

A field counts when every device of the set has it and it splits the set. What it
leaves together is split the same way, from the first field on: `durga, COM6` / `durga,
COM7` / `labor1`, or `durga, LAB-1` / `durga, LAB-2` / `labor1` when the two on durga
have asset tags (labor1's never has one here: an announcement carries none). The bench
stays in front of the port then, because on labor1 a bare `COM6` would read as its own.

**The text.** A header says `TPG 256 A · COM6` (Sources, Curate, Events filter, dialog
titles, operator requests, the /dev and /meta tables), a flat label `Pirani · TPG 256 A
(COM6)` (`compose_label`: legends, readouts, bars, Timeline, exports, camera names).
The messages about saved outputs and failed writes and the journal's title use the
header's text; a running device's card in the Devices window, which has Configure and
Remove, shows what separates it on a line of its own.
Where a label is shortened, that end stays (`ui/_common.fit_name`, `SourcePort.tail`).
Driver, bench, port, hardware id and device id are in the header's tooltip only. An
export's column names change for clashing devices; the manifest's keys do not.

**Computed over every device with a port**: local, on the hub, offline, recorded,
curated out, hidden. So a label changes when such a device becomes known or is
renamed, not when one goes offline or is hidden; a device seen in this session keeps
the port it had. Displays rename a channel in place (`Panel.rename_source`): curve,
data, order and legend place stay. One that took a port before the labels were worked
out is renamed by the next sync (`_shown_labels`).

**The limit: another bench's device is known only from when the hub names it until the
app closes.** What its bench says about it is not kept. The hub retires a bench's devices when it disconnects,
and the local copy of their data has no device name. So with a namesake on another
bench, this bench's own label and CSV column are `… (durga)` once that bench was seen,
and plain after a restart while it is off. In the same way a group in which only some
have a serial goes by port while all were seen, and by serial and number after a restart
with one of the LSA3.1, LSC or Keithley 6221 in it unplugged (its record has no port).
Keeping a name fixed would need a stored
field, which was ruled out: a script that reads columns by name needs renamed devices,
or the manifest's keys.

**Nothing is stored, sent or written into a name.** The user's own names (a device
rename, the project's channel names) win and are never changed: a rename ends the
clash. Older versions are not affected. With no clash the only differences to 1.4.5
are the two below.

- **A device's control always names its device** in route menus and the Sinks dock
  (`Setpoint · TPG 256 A`), clash or not: routing a slider to it writes to it.
- **Channels only the hub knows** have no device name (ListSources carries none): one
  group per device id, `Unknown device #1`, `#2` instead of one common group. Naming
  them needs device facts on the hub (a protocol change, not made).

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
  time-marker (draggable once tags are unlocked: §7.3, tag lock), held in one
  `MarkerModel`; every chart renders them (pyqtgraph `InfiniteLine`) against a
  single session clock, so they stay **synced across all graphs**. Tags are
  session/run metadata: saved with the layout, auto-appended to `log.md` (§10),
  and (later) jump-to points on the replay timeline.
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

**Tag lock (1.4.2, user request #18).** A tag's line and a recording's span were
draggable in time on every chart and waterfall, and were moved by accident while
panning. A per-machine lock (`ui/taglock.py`, one `TagLock` per app, app setting
`tags/locked`, absent = locked) now decides whether a movable tag
(`core.tag.is_movable`) can be dragged: locked (the default), no tag item is
draggable or takes a hover highlight, the drag goes to the view (it pans), and a
drag that starts on a tag line or a recording's edge puts "Tags are locked —
unlock to move them (right-click ▸ Lock tags)" in the status bar (in full
screen, where the status bar is hidden, in a pill over the panels; a drag on a
recording's body pans silently: that is how the view is panned inside a long
recording). Every panel that draws tags applies the lock as it syncs its markers
and re-syncs when it changes; a finished drag the lock forbids is put back,
never written. The lock governs the drag only: the tag dialog, the local API
(`tag.add`, `tag.update`) and adding tags work either way, and fixed facts stay
fixed either way. It is switched from View ▸ Lock tags, the Events dock header
and the charts' and waterfalls' right-click menus; while it is OFF (remembered
across restarts) an amber "🔓 Tags unlocked" chip stays in the status bar, and a
click on it locks again. It is local: not in a project, layout or tag, never
synced, and the hub is unchanged, so a colleague's bench (any version) can still
move tags; a shared per-tag lock would need a hub change and is not proposed.

---

### 7.4 Storage backend: tiering, format & the config stream (decided 2026-06-17)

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
  Each source is one top-level group; two names are not sources and every sweep
  skips them: `devices` (per-device provenance) and `logs`, reserved since 1.4.1
  for a later release's store logs (§8.2, the backup floor).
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
and every two minutes for the active project. What becomes of a file that both sides
have changed is the next paragraph's subject. A push that origin rejects because it moved
meanwhile is tried again after another fetch and merge, up to six times. All benches hear
of a hub record, or of a hub that is back, in the same moment, and would all commit and
push at once: each waits for a random part of three seconds, only before such automatic
syncs, and for a fraction of one before it pushes again. And the record goes first: while
an edit of this bench is on its way to the hub, a sync asks again after a second, ten
times at most (`RecordIntake.sending`), so git stores what the colleagues have already.
A failing project backs off five minutes and is reported once per reason (that somebody
else is at work in the folder or at origin is not a failure: "Written during a sync"). No
hub change: the hub already provisions the repo and hands out the credential
(`Projects.GetGitCredential`).

**Two commits become one (built 2026-12-31, 1.5.0).** Up to 1.4.6 `git merge` did it, by
lines, in the folder. Where lines met, this bench's whole file stayed (layouts, documents,
the project's settings, reports), and the colleague's edits in it were gone from the
project though not from the history; any other conflict undid the merge, and the project did
not sync until somebody had resolved it with git. Now git only stores and transports. The
merge is computed from git's objects beside the folder (`core/gitmerge.py`), and no file, no
index and no branch changes until the result is complete. Then it is put in (below).
- *What becomes of a file that both sides have changed* depends on its kind
  (`sharedstate/table.py`). The project's own files (`project.json`, `sources.json`, layouts,
  names, colours, procedures) are merged value by value with the engine of §8.6, the same as
  for a hub record; where both sides gave the same thing another value, one is in force and
  the other is kept in the file as an open question. Documents are merged by lines; lines that both
  only added at one place all stay, the earlier ones first, and where the same lines were
  changed, ours stays and theirs is copied. A procedure's script is never
  mixed: ours stays, theirs is copied. Its plots (`reports/procedures/`) are made again by the
  next run, so the later one stays, without a copy. Of pictures, data and everything else
  ours stays and theirs is copied. A file that one side deleted and the other changed stays.
  So nothing blocks a sync, and no file ever has conflict markers.
- *Copies* go to `conflicts/`, under the same path, with the bench, the day and eight letters
  of their content in the name: `conflicts/docs/notes (A 2026-12-31 3dcbad9c).md`. Two benches
  that make the same copy make the same file. Nobody but the user deletes them.
- *The base* (`core/gitbase.py`). A merge needs to know what both had last, and git's answer is
  often too old, because every bench commits a hub record for itself. So the states of a file
  on both sides, commits and records (`ferroDAC-Record`, below), are laid side by side, and the
  last one that both have had is the base. States that differ only in what nobody is asked
  about, the place of a dock, a slider, a colour, say the same as questions go, but not as
  bases go: the base is the one that both have had with all its values. The first version took
  the older one, and a slider that one bench had moved went back to where it was for everybody.
  (It was also tried to ask the same question once more for each chart, bookmark and channel.
  That was left out: it gained nothing that could be measured, 19 wrong of 4,496 edits with it
  and 19 of 4,442 without, and a single chart says the same on two benches by chance much more
  often than a whole file does.) A state counts only if it can have come from the other one.
  Somebody tries a setting and takes it back; after that a colleague makes the same setting,
  because he wants it. If neither had heard of the other in between, both have "had" it, and
  as the base it would be taken back from the colleague without a word. That can be told: the
  last commits of both sides name the same record, or none is named anywhere. Then the base is
  that record, or git's merge base. With a 1.4.x among the commits nobody can tell, because it
  does not say what it had, and the setting is lost as it was before.
- *It ends.* Two benches that merge the same two commits get the same files, but for the choice
  which version stays and which is the copy. And a merge that this bench made and nobody has
  got yet is made anew instead of being merged again, when somebody else's push was faster.
- *A first sync*, with no commit in common (a new PC whose folder came from hub records, a
  bench that had no git): the team's file stays in its place and ours goes to `conflicts/`,
  unless it is an untouched starter README. The channel colours are the exception: they are one
  value per channel and made by themselves on every bench, so both sides' are kept. A
  repository whose `project.json` is another project's is refused.
- *Older benches* beside this one leave out what they do not know when they rewrite a file (the
  export theme, the order of the panels). The merge puts it back into what they pushed.
- *What it costs*, on the test PC (in brackets 1.4.6): a sync with nothing to do 12 git
  processes and 0.06 s (16, 0.06), one that publishes a file 26 and 0.15 s (30, 0.12), one that
  brings a file 27 and 0.18 s (18, 0.08), one with a file changed on both sides 44 and 0.3 to
  0.4 s (31 to 37, 0.2), one that brings 100 commits 30 and 0.3 s (18, 0.17). Large layouts
  cost more than processes do, as every state that a layout had is read to find the base: 100
  commits on each side, half of them of layouts of 84 KB, take 1.3 s (0.4), 40 such layouts
  changed on both sides 1.7 s.
- *What the window's thread pays:* nothing directly, all that is a worker's time. It is without
  an answer for 21 to 29 ms at the longest during a merge of 0.9 s (10 such layouts; 1.4.6: 11
  ms), for 17 to 23 ms while 4,000 files come in (7 to 13), and once for 55 ms shortly after 40
  such layouts came. Windows, where a process costs ten times as much, prints its numbers at the
  end of the test run in CI (`test_what_a_sync_costs`).

**After the merge (built 2026-12-31, 1.5.0).** `ProjectSyncService.took` handles what git's
work did in a folder, whoever asked for it: a sync, *History ▸ Pull*, a commit that finished an
interrupted merge.
- *The app follows* (`synced`): the views read the files again, and the lane of the hub's
  records publishes what the hub does not say yet. Questions that a merge has closed are noted
  there too.
- *What the user reads* (`ui/syncnews.py`): only what he may have to do something about. A copy
  and where it is; which values are in question; a file that is open in another program, or
  whose name this PC cannot have, once and not with every sync; what was missing and is back; a
  damaged version that was set aside; a new number of a chart under which data is recorded.
  Files that arrived and were merged without a question are the normal case: the short line
  of an ordinary sync. The message of the merge commit lists everything, and History shows it
  below the title of the merge.
- *It is one line,* since a status bar has no more. One copy is told in full, of several there is
  one sentence with the first three files, and so with questions. What still does not fit can be
  read under the mouse. The merge says whose version is in a copy, not the name of the PC: two
  can have the same one. If *History* is closed before its pull ends, the window says it.
  Another message can take its place, and may: what is to decide, the copies, the missing files
  and the files that wait stand in "Changes to decide" (§8.6.8) until somebody has dealt with
  them, and the line names that window.
- *A file that another program has open* does not stop anything (`behind.json`). It is tried
  again after 5 and 15 seconds and then every minute, without a sync, and at the next start. If
  the disk gives another reason than "refused", the user reads that one.
- *Missing files that came back* stand in "Changes to decide" until the user has said what he
  thinks of it: *Delete for everybody*, or *Keep them*. The chip there says so. (A button of
  their own in the status bar until 2027-01-01.)
- *A procedure whose entry names another script* after a merge, or that a merge brings back, is
  switched off here before the file goes in (`RunLog.switched_on`), in the run log on the disk
  and in the runner. The switches are per PC, so whoever changed it has it on still. A new
  name or setting is no reason; and a changed script needs to be trusted again, as before.
- *The app is closed in the middle of it.* The worker goes on to the end of its step, and what
  is left the next start does before anything reads the projects (`finish_open_merges`): the
  hub's records first, since git waits for those, then git, as the first job of its queue. The
  start waits three seconds at most. After that it comes like any other sync.
- *Sharing a project* publishes the history of its folder, while the hub's copy of it, a new
  folder, syncs with the same repository. If the copy is first, the push is refused, and the
  two are merged; up to 1.4.6 the notes and pictures then stayed on that PC.

**Written during a sync (1.4.6; anew 2026-12-31, 1.5.0).** The sync runs on a worker while
hub records come in and the user renames, bookmarks and writes. Up to 1.4.5 one such write made
git refuse the merge ("Your local changes … would be overwritten") and stopped the project's
sync for five minutes. 1.4.6 committed and merged again, waited for a quiet folder, and undid
merges that got stuck; and a file written in the first milliseconds of a `git merge` was still
lost, because git looks at the files once and overwrites what comes after that (134 of 499
records 0 to 20 ms after its start; 0 with a lock around it, for which others had to wait).
Nothing of that is needed any more, since git does not touch the folder:
- *Written while the merge is computed or put in:* each file is compared with what the merge was
  made from, under the folder's lock (`core/projectlock.py`), in the moment before it is
  replaced. If one of the project's own files is another one now, nothing is put in: the edit is
  committed and the merge made anew, up to four times, and the fifth merges the edit into the
  result. An edited document is merged with the result by lines. Of any other file the user's
  stays and the merge's goes to `conflicts/`, but a plot that was made again meanwhile just
  stays. None of 956 records was lost that were written 0 to 20 ms after a merge began to be
  computed or put in (Linux; Windows is not measured). A program that does not know the lock can
  still fall into the 0.2 to 0.4 ms between the last look at a file and its replacement.
- *The lock* is held for the comparing and renaming, never while git or the network is at work.
  A worker that writes a record takes it (`hold`). The user interface never waits longer than
  50 ms for it (`brief`) and then writes anyway, which is found like any other edit. A second app
  on the same data is kept out by the data folder's own lock.
- *Somebody else is at work* (`SyncResult.raced`: another git in the folder, a virus scanner on
  one of git's files, others who are faster with every push): not a failure. The sync runs again
  after 5 s; three in a row are reported, with the chip, and tried every 30 s. What such a sync,
  or one whose push failed, had merged before it stopped is announced to the app like any other
  (`took`): the files are in the folder, and no later sync names them again.
- *What cannot be done in a moment* is reported, and tried again after five minutes: a full
  disk, no network, a merge that the user has begun with git and not finished, a folder that is
  not on a branch, a damaged history. It quotes git's first error, which names the file.
- *No half-written file.* A record's layouts were truncated and rewritten in place;
  the sync could commit one empty or cut off (measured: 0.4 to 8 % of the commits
  made under constant rewriting), and a layout over 32 KB, which git maps, killed git and
  left its `index.lock`: no commit for a quarter of an hour. A hub copy writes them
  through a sibling and a rename now, and only when they change (`HubProject`; the
  hub's own folders are written as before). That is not enough, because git sizes a
  file and then opens it, and stores a longer replacement cut to the old length:
  `commit` stages again what changed while it staged. Files over 4 MB are staged once
  only: they are exports and copies that keep growing, and five tries stored a 40 MB
  CSV five times in `.git` for a commit that held a part of it either way. A file that another
  program writes piece by piece can be committed as it is at that moment; the next commit has
  the rest.
- *Setters change their own keys (2026-12-25).* A setter saved the `project.json` in memory
  as a whole, and a copy older than the last sync put a colleague's name, bookmarks and
  span back for every bench. Every setter now reads the file, changes its keys and
  writes it, under the lock (`Project._change_meta`); version and git_remote stay this
  machine's. The same for `sources.json` (`curate`), `source_names.json`,
  `source_colors.json` and `procedures/instances.json`, where a save is what was changed
  here since the file was read. An open question of a merge (`_conflicts`) and keys of a
  later version stay in all of them, and a file that cannot be read at the moment is not
  written over (`project.json` is, from memory, as before). A layout file is written
  through `put_layout`, and who keeps a part of it holds the lock from the read to the
  write. The hub's folders are written as in 1.4.6 (`tests/test_hub_as_released.py`
  compares the two).

**Missing is not deleted (decided and built 2026-12-31, 1.5.0).** `git add -A` takes every
file that is gone for deleted, and with the next sync it is deleted for everybody. A virus
scanner, a full disk, a slip in the file manager and a folder on a disk that is not there
look just the same. So a commit asks who deleted it (`ProjectRepo._hold_back`):
- *Marks.* Whoever deletes a project file in ferroDAC notes it first, one small file per name
  in `.git/ferrodac/deleted/` (`gitnotes.deleted`, before the deletion and in the same hold of
  the folder's lock). A mark goes when the file is there again, or when neither the last
  commit nor the last hub record has it. Not while a record is going in, or the hub has not
  answered our own last one: until then nobody knows what the hub's record has.
- *The rule* (`gitnotes.missing`). The project's own files (layouts, `project.json`, …) are
  only deleted in ferroDAC: without a mark they are missing. Everything else people also
  delete with other programs, so it is deleted, unless it looks like an accident:
  - a whole folder of the project with 5 files or more is gone, and nothing has come into it.
    (Whoever replaces the tables of last week by new ones has deleted the old ones.)
  - 5 files or more, and more than half of all
  - all of them, however few: only what ferroDAC itself writes is there. The hub puts
    `project.json` and the layouts back within a moment, and then a folder that was wiped
    looked like a project whose two notes somebody had deleted.

  What is in the folder unchanged under another name was moved. The numbers are constants at
  the top of `core/gitnotes.py`.
- *What happens.* The commit keeps these files as the last one had them, they are noted in
  `.git/ferrodac/behind.json`, and the next sync puts them back and names them
  (`SyncResult.missing`). A mark that is made later ("delete it for everybody") ends that.
  Without `project.json` there is no commit at all: the folder is not what it was. It comes
  back with the next start, or the next edit of the project's settings, and the chip says so.
- *The first commit after the update* finds no marks, because no version made any. Then only
  a layout counts as missing, and only if the hub's last record has it and no edit of this
  bench is unsent: that edit may be the deletion.
- *Not for a project without origin.* Nobody else would lose a file, and there is no sync
  that would put it back. Whoever deletes something there has deleted it, as up to 1.4.6.

`behind.json` holds the files that a merge could not put into the folder yet, too: another
program has them open, or this PC cannot have a file of that name. A commit leaves them alone
in the same way (else it would take back what a colleague did), and `is_dirty` does not count
them. `ProjectRepo.late` puts them in when it can; an edit made meanwhile is merged.

**The record in a commit (decided and built 2026-12-31, 1.5.0).** The files of a project
reach a bench on two ways, by hub record and by git, and git does not know what a record
brought: each bench commits it by itself. So the message of a commit says which record is in
it, `ferroDAC-Record: 17`, as one more line of the trailers. A merge finds with it what two
benches had in common last.
- *It means: all of record 17, and maybe more.* The note of the last record is read before
  the files are, so a record that comes in while git stages is not claimed. No line when a
  part of the record is not in the commit: a layout that this PC cannot have, one that another
  program holds open, one that is missing. A layout that was deleted here is an edit.
- *A merge* names the record only if it says just what that says; else the highest one that a
  commit below it names (`record_line`, `below`).
- *`17 exact` (decided 2026-12-31): and nothing else.* A bench that was away gets only the
  newest record from the hub; from such commits it learns what the ones in between said. In the
  simulation 4 instead of 9 of 6,580 edits were lost with it, and 1 instead of 11 charts was
  there twice.
- No hub, no line. The hub's own folders are never committed.

**Putting a merge into the folder (built 2026-12-31, 1.5.0).**
`core/gitput.py` takes a merge that was computed outside the folder and brings the folder, the
index and the branch there, in seven steps, each on the disk before the next: the new files
ready in `.git/ferrodac/merge/`; the journal `merge.json`; file by file with the folder's lock,
if the file still holds what the merge was made from; `behind.json`; the index; the branch, if
nobody else has moved it; the journal goes. After a crash the same steps are done again
(`finish`), by the next commit or sync, whichever comes first. Decided on the way:
- *An edited layout stops it, before anything has happened* (`Changed`): the edit is committed
  and the merge computed anew. The merge may have given a chart another number, and an edit
  merged into the result could make two of one. A document that was edited is merged with the
  result by lines; where that does not work, and for any other file, the merge's version
  becomes a copy in `conflicts/`. (Not of a plot: the one made meanwhile is the later one.)
- *No single file stops it.* What is held open is tried for a second and then noted.
- *What git has in another form is no edit.* With `core.autocrlf` git gives a file that it has
  with Windows line ends another id than the one it has, though it calls the file unchanged. So a
  file is as it was if it has the id the merge was made from in either way. (The first version
  took each such file for edited here, and the colleague's change of it was taken back.) And
  where a PC cannot tell `notes.md` from `Notes.md`, a file that was renamed only so is still the
  same file, under the name git knows, unless git knows both.
- *The lock* is held for all of the project's own files at once (100 layouts of 170 KB: 80 ms
  on the test PC), for the others 20 ms at a time with a pause, or the user interface gets no
  turn; never while git runs or a file over 4 MB is read.
- *git and a hub record* each have a journal, and each looks for the other's before it begins,
  in one hold of the lock. Nobody waits for one older than a minute.
- *A path that leads into `.git`* on any PC (`git~1/hooks`, `.GIT./x`) is never written nor
  deleted. git's own check for that is off here, because a colleague's odd file name must not
  stop the merge for everybody.
- *A merge that cannot be finished for an hour* is dropped and made anew: nothing can be
  committed while its journal is there.

**What git's merge cannot do (2026-12-31, 1.5.0).** Known, and left as it is:
- *Two files that differ only in upper and lower case.* A PC with Windows has only one of them,
  and says so, until somebody who has both gives one another name. It can come to that by itself:
  somebody renames a layout only so in the file manager and edits it at once. The hub's record
  has the new name, git on that PC goes on with the old one, and then there are two layouts with
  the same content.
- *Going back to 1.4.6 while a file waits* because another program has it open or this PC cannot
  have its name (`behind.json`), or a `git commit` typed by hand then: neither knows that note, so
  the old version in the folder counts as the user's own edit, and the colleague's newer one is
  taken back for everybody. It stays in the history.
- *`git stash` typed by hand* in the few milliseconds in which a merge is put in: what came is
  committed as taken back. `git pull` typed by hand merges by lines, as git does. A layout that
  it deletes has no mark, so it comes back, unless the hub's record has deleted it as well.
- *A program that knows no lock* and writes back what it read before the merge undoes the merge
  in that file. That is an edit like any other for ferroDAC. git still has the colleague's.
- *Beside a 1.4.x.* That bench merges as it always did, by lines, and where lines meet keeps its
  own file. So a sixth of its user's own edits is lost, as up to now, and one to four in a
  hundred of ours. Of a document whose same lines others have changed it keeps its own version,
  and theirs is gone for everybody, without a copy; the history has it.
  In the race of three of this version and a 1.4.6, all writing at the end of one document,
  that was so in each of four runs. It ends with the last 1.4.x.
- *A hub that was restored from a backup:* no better than for the records alone (above).
- *After a restart* a bench knows only the last hub record and what the messages of the commits
  say, until new ones come. A merge in that moment can take an older state for the common one.
  Then it asks about something that nobody has done, or a chart that somebody has deleted is
  back.
- *A deletion that comes back.* Somebody makes a chart and deletes it again within the time in
  which git has the first and the hub the second. A colleague's bench can then take it for new.
  It needs edits every few seconds, and nothing is lost by it.

*How it was tested, with the shipped code (Linux, 2026-12-31).* These runs are too long for the
test suite:
- *Power cut.* The disk (ext4) as it was at each of the 23 steps of a merge, continued by this
  version, by 1.4.6 and by a user who edits first, with git 2.53 and 2.30: no damaged
  repository, nothing lost, nothing twice. The same on NTFS with Linux's driver, but only for
  the app being killed: a disk of a PC with Windows that loses its power was not tried.
- *Killed twice.* All 380 pairs of steps (in 294 of them the second death came): the third start
  finishes it.
- *Fleets with real git*, 36 of three benches with outages and crashes. Layouts open: 0 of 1,560
  edits lost, 2 charts there twice. Closed: 0 of 1,596. Two of this version and a 1.4.6, 18
  fleets: 5 of 522 and 20 of 524 of ours, 70 of 464 of the 1.4.6's.
- *Everything at once.* A user, the lane of the records and git in three benches, twenty times
  faster than life, files held open now and then, and in half of the runs git's merge killed (93
  times) and the lane started anew: 14 of 2,763 charts and layouts were not at the end what
  their user had said last. 12 of them had been deleted and were back, 2 had an older title or
  were gone. All benches had the same files.

**After a power cut (built 2026-12-31, 1.5.0).** git does not wait for the disk by default, and
a power cut could leave a branch that points to a commit that is not there. The commands of
ferroDAC that write objects ask for it now (`gitmerge.safe`; git before 2.36 can do that only
one by one, so `add` stays as it was there). It costs about 20 ms per commit on an SSD. And a
lock file of git from before this PC was started is removed, whatever its name. git never does
that, and every commit failed until somebody deleted it by hand.

**Channel colours (1.4.3, §8.5.13 Q-A5).** Up to 1.4.2 every bench coloured a
channel in the order its process first met it (`ui/_common.color_for`, a round
robin over ten colours), so "Pressure is blue" differed between benches and
between restarts. The colours are now content of the project, kept like the
display names: the project's own file `source_colors.json`
(`{"colors": {key: "#rrggbb"}}`, `core/channelcolors.py`), not part of the hub
record, so `apply_record` never writes it and a record echo cannot wipe it; it
travels with the folder.
- *Where a colour comes from.* `color_for(key)` takes the open project's colour
  first. A channel without one gets, of the palette colours no project colour
  uses, the one the fewest keys use (ties in palette order); without project
  colours that is exactly the old round robin. When the project's colours are
  installed (a project switch, a colleague's file arriving), a channel without a
  project colour whose colour a project colour now uses moves to a free one and is
  recoloured, so two channels never share a colour while the palette has a free
  one (`set_project_colors`).
- *Fixing it automatically.* When a chart, readout or other display of the
  project shows a device, hub or stored channel the file has no entry for, its
  colour is written into the file (`_pin_channel_colours`, 2 s after the first of
  a burst of route or sync changes: a fixed delay, so a device flapping its ports
  cannot put it off). Nothing changes on screen, except where the shown colour is
  already a project colour's or another channel's of the same batch: then a free
  colour is fixed and shown (`colors_to_fix`). From then on the channel has that
  colour on every bench of the project and after every restart. An entry the file
  holds, even one this version cannot draw, is never replaced; routes the layout
  keeps for sources this bench does not have, inputs and processor outputs are
  not written.
- *When a bench writes it unasked.* A hub project (live, or listed from its cache
  while offline): only while its automatic sync can run (hub link up, git, a
  repo; `ProjectSyncService.eligible`), after it has succeeded in this session,
  and while no sync of it runs, so the bench holds its colleagues' file before
  adding to it; the addition is published at once (`sync`, no cooldown). A folder
  with a git remote of its own (pulled by hand): never — there a colour is shared
  by choosing it in ⚙. Any other project: when a channel is first shown. (14b's
  `has_colleagues` predicate, §8.5.2, is to take over this test.)
- *Changing it.* The channel's ⚙ on its Sources card (Channel settings) has a
  **Colour** button: the ten palette colours by name, and *Other colour…*. A pick
  is stored unless the file holds that colour already (picking the colour a
  channel shows fixes it where the app does not). Every display recolours in place
  (charts with their σ band and legend, readouts, spectra; no re-route, history
  and legend order stay), the Sources cards follow, and a hub project syncs at
  once. A plugin widget without `recolor_source` drops and re-adds the channel, as
  a rename does. An open Timeline takes the new colour at its next rebuild. An
  entry of a later version (one this version cannot draw) is not replaced; the
  status bar says the colour was not saved, as it does for an unreadable file.
- *A colleague's colours* arrive with the file sync (the status line adds
  "channel colours updated") or a History ▸ Pull: the file is read and every
  display recolours in place.
- *Both sides changed it.* The file is merged entry by entry like every file of the project's
  own ("Two commits become one"; 1.4.3 to 1.4.6 had a merge of its own for it). So a colour
  chosen by hand on one bench and one fixed automatically on another both survive. The same
  channel coloured differently on two benches has one of the two everywhere afterwards, and
  nobody is asked. In a first sync both sides' colours are kept. The file is written with LF line ends on every system, so
  that a 1.4.x that merges it by lines finds only the lines that were changed.
- *Older benches.* 1.4.2 and older ignore the file, and git carries it past them
  untouched. 1.4.2's git merge stops a sync on a conflict in it, and a 1.4.2 bench
  never edits the file — except a bench rolled back from 1.4.3 with an edit of it
  not yet published (written while offline, or the app closed within seconds of
  a pick). That bench's sync of the project then stops at every try until the
  conflict is resolved with git, so: *before going back to an older version, let
  every hub project sync once (no ⚠ chip).* Automatic colours are written only
  while the sync can run and are published at once, which keeps that window short.
- *No-wipe.* A write is a read-modify-write that keeps every top-level key and
  every entry this version does not understand; a file that exists but is not
  readable as this format is never rewritten (the dialog says the colour was not
  saved, and the log says why).
- The colours in force are one map per process (like the old round robin), which
  is right for the one main window an app runs.

**Never silent (1.4.x).** A lab PC without git logged `[WinError 2]` for weeks and
nobody saw it. Now: the Windows release bundles the official MinGit (pinned version
and SHA-256 in the build workflow; `_internal/mingit/`, first on PATH in the frozen
app; its GPLv2 text and a source offer beside it), and its self-check requires that
git to commit and to answer the sync's credential helper. At startup the app probes
git (`core/gitbin.py`) and, while it does not run, a persistent status-bar chip
says "Project file sync is off: git is not installed"; the same chip stays up while
the active project's automatic sync is failing, and the History dialog shows each
project's sync state and why it is off (`ProjectSyncService.eligible` returns the
reason). `ProjectRepo.sync` really never raises. A repo the hub provisioned (named
after the project id) is never synced without the hub's credential: when the hub
does not hand it out, the sync is skipped and says so (git without it failed as a
misleading "could not read Username"); a remote set by hand keeps using the
machine's own git credentials, and the unattended sync never lets a credential
helper open a window (`GCM_INTERACTIVE=never`); the hub's credential is injected
only for the hub's own repo (the URL it was handed out for, or a provisioned
repo), never sent to a remote set by hand. A nudge inside the 30 s cooldown
re-arms one deferred sync instead of being dropped, and at most two syncs run at
once. A hub record arriving nudges the OPEN project only, and only when it is
that project's record: the hub re-sends every record at each (re)connect and each
apply rewrites the cache's `project.json` and layouts, so syncing every project
on every record would publish those rewrites over collaborators' git-only edits
from every bench at every connect. Projects that are not open keep catching up
when activated, until the record and git have one owner.

**A record is applied once per version (1.4.1, R0 item 12).** 1.4.0 skipped only an
OLDER record, so every (re)connect re-applied the record at the version a bench
already had and put its `project.json`, `sources.json` and layouts back over the git
edits made since — a colleague's chart name (bug #20) — which the open project's
sync then pushed to everyone. Each machine now notes the last hub record it took in,
per project, beside the cache folder (`hub_cache/<id>.applied`: version, arrival
time and the record; per machine, never in the project's files or history; written
atomically, an unreadable or malformed note counts as absent). A record at or below
that version is not applied when it brings nothing new against it (`record_news`:
the content `record_changes` compares, plus a layout only it lists) and its
`git_remote` is the same. The deployed hub sends the Gitea URL it made at the SAME
version (the echo of a create or share, and `_late_git_remote` when Gitea answers
after 8 s), so a non-empty `git_remote` set at the same version is taken, alone (the
rest of `project.json` stays as pulled); an empty `git_remote` here always takes the
hub's, and an EMPTY one from the hub is never taken at the same version ("" means
"no URL known" to the hub too; blanking it would stop the sync). Anything else new
at the same version, and every newer version, is applied as before (the hub's
version wins). The app's own optimistic apply (create, share) is not "taken in": the
hub's next record is applied whatever it holds. With no note (the first contact
after an upgrade from 1.4.0) a record at the copy's own version leaves the content
(1.4.0 re-applied it at every connect, so what differs came by git) and seeds the
note.

*The note is a contract across versions* (a rollback reads what a later version
wrote): `version` an int, `record` the hub's record exactly as received with every
field (a shortened one makes 1.4.1 re-apply, and revert, at every snapshot), version
0 with an empty record for an optimistic apply. Later versions keep writing that
form.

*Layouts a record does not list.* Applying a record never deletes a layout file that
changed here after the last record arrived — one a git commit brought or changed
since, or one made here (compared by content with what that record wrote, without
this bench's devices and window state, so the sync's own commit of the record does
not count; a file that is not a readable layout is compared as text): a record that
merely lacks it (its publisher never had it) left it deleted and the deletion
pushed; it stays, byte for byte. With no note the previous record is unknown: a
project that syncs by git keeps every layout the record does not list (git carries a
real deletion itself — a pull deletes a file nobody changed here), one without git
keeps the old rule (records are its only way in). When the hub's version wins over
offline edits, a layout made offline is kept, not named as replaced, and goes up at
once in a new record (the publish its save would have made), so it reaches every
bench, with or without git, and no bench that re-applies the record deletes it. *A
keep wins over a delete:* a colleague's deletion or rename of a layout that changed
here — or, at the first record after the upgrade, of one git has not deleted here
yet — is undone once this bench publishes its next record (the layout is back
everywhere, nothing is lost; deleting it again sticks). Losing a colleague's layout
for everyone is the worse error.

*project.json as pulled.* A copy's fields live in memory, so a git pull of
`project.json` is read into the copy (`reread_meta`, after the automatic sync and the
History dialog's Pull; also when a re-sent record is skipped): the next record from
here no longer publishes the values loaded before over a colleague's name or bookmarks.
(Since 2026-12-25 an edit reads the file itself and changes its own keys only, §8.2.)
The version and `git_remote` stay this machine's (the records own them).

**Hub records are merged, by a worker (2026-12-25, 1.5.0).** Up to 1.4.6 the record of a
newer version replaced the project here, on the GUI thread, and what was edited here in
the meantime was gone, or in the history at best. Now a record is merged into the files
with the engine of §8.6, and a bench publishes when its files say something that the
hub's last record does not say, and only then. `core/recordstate.py` decides that, and is
where the rules are; `ui/recordintake.py` is the Qt part around it.
- *One lane.* What happens to a project (a record, an edit, a git sync, the link, a
  backup) is an event in its inbox. One job at a time, on a worker, hands them over in
  order, merges and brings back what is to be sent, committed and shown; the open project
  goes first. Nobody else touches that state, so the GUI thread waits for nothing. A
  result is thrown away when the project was removed meanwhile, and nothing is sent when
  the link it was made for is gone.
- *Which way.* A merge needs a history to put things back from: git on this PC, a clone
  in the folder, and the note of the last record. Without one of them the way of 1.4.6
  stays, as described above, patches included (`HubController.take_in_as_before`,
  `bump_hub`). It writes the note, so a project changes over with the first record after
  its first commit. The Lab is never merged. On the merged way `_taken_in`, the layouts
  to keep, `offline_loss` and the commit before a replacement have no part any more.
- *Changing over* is a turn of its own, the look: it finishes what a crash has
  interrupted, and finds out what 1.4.x has left behind. An edit made before the look is
  done still goes the old way, and the look is made again.
- *A layout that is missing is only a deletion when somebody deleted it:* there is an edit
  here that the hub has not got, or a git sync brought it. Else a virus scanner took it, or
  somebody has tidied up the folder, or 1.4.x could not write it and says nothing. Everybody
  would lose it, so it does not go up. What is missing at the start of the app is noted
  (`.base`, before the next edit would make a deletion of it) and written again as soon as
  the hub says that it still has it, which is before the first git sync can commit the gap.
  What goes while the app runs is back after the next start, unless something is edited
  before that: then it counts as deleted, as in 1.4.6. And a layout that was deleted in the
  moment before the power went comes back.
- *The notes* beside the folder: `.applied` as before (and `app`, the version that wrote
  it), `.offline` for an edit the hub has not got, `.sent` for the last publish until it
  is answered, and (2027-01-01) `.asked` for the values of open questions that were typed on
  this PC and carry no name (§8.6.8). Create and share write `.sent` before the note, as all
  that a colleague adds before the answer is made from it. While an edit is unsent,
  `project.json` is one version ahead of the note: a 1.4.6 that is installed again publishes
  it then.
- *The backup* (the floor above) is made before the first merge that meets edits of ours;
  records that meet none are taken in before that. One at a time: all projects at once
  would keep every worker busy, and an export waiting. If it fails nothing is merged, it is
  tried again after five minutes, and the chip says why, also for a project that is not
  open. While a record waits, edits of ours wait too: they would go up over a record that
  they do not contain. The chip says so.
- *What the user reads.* Nothing for a merge without a question. Once in the status bar:
  how many changes meet a colleague's and need a decision, and how many changes made here are
  gone again (both are listed in "Changes to decide", §8.6.8). It does not say that somebody
  has put them back: the record does not tell an older version from a person who has chosen
  otherwise. A notice for a damaged file that was set aside, with its path, for a layout this
  PC cannot store, and for a hub that is back at an older state. That the hub had another
  record when ours came is no news any more: it is merged, and goes up again. The status bar has room for one line, so what comes within a moment
  is said together, and of several projects their number and names.
- *Closing* gives the last edits one second to go up. Else they are noted as unsent. When
  the hub answers within that second, the answer counts although its record is not read any
  more (2027-01-01, `RecordSync.took`, `ProjectRecords.closing`): `.sent` becomes the note.
  Not for a project whose last turn was cut off: half of it may not be in the folder yet.
- *No git sync* while a merge is half in the folder (on Windows another program can hold
  one of the files open).
- *Git comes later than the hub.* An edit is with everybody by the hub in a moment. In the
  repository it is with the next commit or the sync every two minutes, as in 1.4.6.
- *What the window's thread pays.* 50 projects of 2 MB, one layout of each changed, come in
  at one connect (the dev box, 2026-12-25): the longest time without an answer of the
  window is 52 to 84 ms (eight runs), against 0.8 s in 1.4.6. All are in after 3.4 s (1.2 s in 1.4.6). With a
  small edit every 50 ms meanwhile it is 80 ms, and such an edit takes 1 ms, 75 ms at
  worst (3 ms in 1.4.6). With an edit of ours in each of the 50 as well it is 76 to 97 ms
  and 5 s, and all edits are there. The aim was 50 and 10 ms. What is left is Python: the
  window waits until the worker or a commit lets go of the interpreter.
  `sys.setswitchinterval(0.001)` brings it to 57 and 50 ms; that is a setting for the whole
  app and not made. For the same reason a layout that is the same in all three versions is
  not even parsed, and the layouts go into the message to the hub as they are
  (`project_to_proto`): the search through 2 MB of text for its field names held the window
  for 60 to 85 ms per publish.
- *New on this PC.* A project that has no folder here yet is written as in 1.4.6, on the
  window's thread. When a new PC connects for the first time, 50 of 2 MB stop the window
  once for half a second.

*What stays open.* Between benches of this version, on a normal link or with outages, the
hub loses next to nothing: 3 of 11,600 edits in the simulated fleets (`tests/fleet`; three
benches of 1.4.6 lose 12 % of theirs). There a bench edits what is in the file, not what is
on a screen. What a screen does, which is as old as its last opening, is §8.5.4, "A save
merges"; `tests/test_screens_fleet.py` simulates that with real windows. The limits:
- *Old screens of 1.4.x.* 1.4.0 and 1.4.1 write their whole screen over a layout when they
  open it, and any 1.4.x whose screen is older than the file does it with its next edit.
  That puts old values back over what came meanwhile, for everybody. The benches of this
  version then say that changes made here are gone again, and "Changes to decide"
  lists them (`.gone` beside the folder); about three of four are noticed. They are not
  put in again by themselves: tried, and it also undid every second change that somebody
  had taken back on purpose. It ends with the last 1.4.x, so all benches of a project
  should be updated within days.
- *Edits every few seconds on a slow link* (0.5 to 5 s) beside a 1.4.6: that one publishes
  without having heard of ours, and its version overtakes. With an edit every 2 s about one
  in five is lost, with one every 20 s one in 500. A fleet of 1.4.6 loses 44 % there.
- *A lost answer.* The link breaks after the hub took our record and before we hear of it.
  What a colleague deleted in the same minute can come back, and a new chart that they
  changed at once can stand there twice.
- *A hub that was restored from a backup* counts its versions again. The bench sees it by
  the last 20 records, and what the hub lacks goes up again. If the hub is back at one of
  those 20, that is the base, else the closest one before it. After a restart of the app
  those 20 are gone and it has to guess (up to 1 edit in 20 in rough fleets). When the hub
  has passed our version before we connect, nobody can see it.
- *A damaged layout file.* It is set aside and the hub's takes its place. What was edited in
  it and had not gone up is only in the damaged file.
- *A deleted note* (`.applied`): the next record replaces, as in 1.4.6.
- *After going back to 1.4.6* that bench loses edits as 1.4.6 does, and one that had not
  gone up can go with them. Its notes stay, and this version finds them again.
- *A 1.4.x that stays different.* When the hub refuses its publish it does not try again, so
  now and then it shows another layout than everybody else. It does so among its own kind
  too.
- *A question is answered* in the window "Changes to decide" (§8.6.8, 2027-01-01), or by
  setting the value in a layout that was opened with the question in it. Setting the value
  that counts already is no edit, so that does not close it; the window can. Whether a layout
  that somebody has deleted is to stay has no value: whoever has opened it since and changes
  anything in it has answered that, and the window asks it as *Keep* or *Delete*. (Its entry has
  `field` "" and no `in_force`.) A question that a save raises while the app is closing is in
  the window at the next start.
- *Who has found the same question himself asks once more.* Two PCs can find the same two values
  before one hears of the other, each in a merge of its own. If one has been answered by then,
  the other PC's is another question: another moment, another PC in it, and the trace of an
  answer (§8.6.8) does not say which question it was. One click more, and nothing is lost: 46
  times in the 210 runs of the simulation (§8.6.9). A PC that has an unsent edit of the very item
  or title can ask again as well, when the answer and its trace have passed meanwhile: twice.
- *Two who choose differently* are asked about that as long as the first answer can be seen. Its
  trace goes with the next edit of the layout. If the second one has not heard of the first and
  answers after that, his counts, and nobody is asked. Nor is anybody when somebody without a link
  deletes or chooses what the hub has anyway: that is no change, so nobody hears of it, and what
  another one has chosen counts. Seen in about 1 of 80 runs.
- *The screen does not follow* what colleagues change while a layout is open. The sign "Changed
  since you opened it" says so (§8.5.4), and it is shown when the layout is opened again. In a
  project without colleagues whose folder a sync program shares, a start shows this machine's
  session, as before: there it takes *Open again* in the navigator, or *Show* on the sign.
- *A link that breaks between a publish and the hub's answer*, an app that is closed in that
  moment and does not get the answer within its last second, and one that crashes: nobody can
  tell later whether the hub has taken the record (`sent`). (Up to 2026-12-31 every app that was
  closed in that moment, also when the answer came in time.) When a colleague
  has changed the same value after seeing ours, it is asked although there is nothing to ask. And
  a panel with a counted id that was deleted and restored in just that record can come out twice.
  Nothing is lost.
- *Taking back one's own edit is an edit.* Somebody changes a title that a colleague has changed
  too, without having seen that, and types the old one again: now the old one counts, the
  colleague's is kept beside it, and it is asked.
- *Two 1.4.x that add a panel in the same moment* give it the same number, and one of the two
  gets a new id in the merge. A screen that shows it under the old one goes on, and its edits
  find the panel (`sharedstate/ids.renumbered`), with one exception: somebody has changed that
  very panel since, and this screen as well. Then the next edit of it lands on the other panel
  of that number, and is asked. The channel of a slider, a toggle or a button, a cursor and a
  virtual instrument have their new name only when the layout is opened again. The user is told
  once (`syncnews.renumbered`): until then this PC records under the old one, as in 1.4.6.
- *A plugin's panel with a live value in its settings* (`state()` returns a reading) is an edit
  at every autosave, as in 1.4.6, and two benches ask each other about it. Ours have none.
- *A project without a repository on this PC* (no git, or a hub without it): a record replaces
  the files, as in 1.4.6. A save here merges all the same. What a record has replaced is kept
  beside the project when the layout is opened again.
- *A layout that was renamed elsewhere* is found by its content. When a bench was offline while
  a colleague changed the layout and then renamed it, its file never held that content: an edit
  there brings the old name back beside the new one. The user is told that it had been deleted
  or renamed, and it is asked.
- *The order of a panel's channels* (`panel_order`) is not merged and not asked: this bench's
  counts where it has changed it, else the file's (§8.5.9).

`tests/test_mixed_fleet.py` (`-m fleet`) has real windows of 1.4.0 and 1.4.6 beside this
version: edits on both sides, a question and its answer, a bench that comes back after a
day, the way back to 1.4.6 and up again, and a kill in the middle of a merge. What a 1.4.x
does stays as often as beside a 1.4.6. (Only of two titles for the same chart the newer one
is in force, and the other one is in the question.) `python -m tests.fleet` runs the
simulated fleets.

**The working layout is bound to a shared layout (1.4.2, bug #20 cause 1).** A
hub project's dashboard lived only in this machine's `working.json` (per machine,
ignored by git) whenever no named layout was bound to it, so its chart names
reached nobody: sharing a local project left the binding on the folder left
behind (or there was no named layout at all — the startup Default project has
none), and a deleted or File ▸ Open'ed layout left it unbound. Now a hub copy's
dashboard is always bound to one of its named layouts, which the record and git
carry (`MainWindow._restore_working_session`, `_bind_shared_layout`):
- *Sharing* binds the active project's dashboard first (the named layout with the
  same content, else a new one — "Default" when the project has none: nobody else
  has the project yet — saved before the share commit so the record carries it)
  and then moves the binding to the ☁ copy's file, with this machine's working
  session written into the copy, bound; a project shared while not open that has
  no named layout gets a "Default" made from its working session. A restart
  after sharing your only local project lands on the ☁ copy (the folder left
  behind is never re-adopted, `ensure_default`), bound.
- *An unbound session* (what 1.4.1 left) is bound on the next open: to the named
  layout holding the same content, else saved as a NEW layout named after this
  bench, "Working layout <host>" (shown as `Working_layout_<host>`; never
  "Default", which a colleague's bench may have published where this cache has
  not seen it yet — the bind can run offline, before the hub link is up; never
  over an existing file), published at once. The status bar names it and says
  colleagues open it under Layouts. A file opened with File ▸ Open Layout from
  outside the project's `layouts/` (a kept copy, see below) is bound the same
  way and never autosaved into. A hub project opened with no working session
  here opens its first layout (also at startup).
- *The bound layout is gone* (deleted here, or by a colleague's record or a git
  pull, or renamed): it is never brought back under another name. The session is
  bound to the layout holding its content (a colleague's rename), else kept
  aside and the project's first layout that imports is shown inside it (a new
  blank "Default" when none is left). Deleting the open layout here does that at
  once. The dashboard is never bound to a layout it did not load
  (`_open_first_layout`): when none imports, or the new "Default" cannot be
  written (a full disk), the session stays on screen unbound and the status bar
  says so; the next open binds it.
- *A reopen* (a project switch or a restart) finds two copies of the bound layout:
  this machine's session and the shared file, which a colleague's record or a git
  pull may have changed since. The working session carries a per-machine note,
  `shared_layout_base` = `{"layout": <stem>, "shared": <sha256>, "here": <sha256
  or null>, "wrote": <bool>}`: the `canonical_layout` of what the shared file held
  when this machine last loaded or wrote it (`_layout_on_disk`), of the dashboard
  then (`_layout_baseline`), and whether this machine wrote that content there
  (`_layout_wrote`; a rewrite of the panel arrangement alone keeps it; a note
  without it counts as written). `core.layoutbase.reopen_choice` decides: the
  same content → the session; the file unchanged since → the session, and a
  change made here that never reached the file (a failed write) is written and
  published by the next autosave (armed by the restore itself, also at startup);
  changed elsewhere only → the shared layout, shown inside this machine's
  session (its devices, window and panel arrangement stay) — and when this
  machine WROTE what the session holds, the session is kept aside first: a
  colleague's later publish may have replaced this bench's own change without
  having it (a bench still showing an older copy, whose next edit publishes it
  whole; a publish of this bench's that failed); changed on both sides, or no note
  (a 1.4.1 session: 1.4.1 wrote the session and the file together, so a
  difference is an arrival after it) → the shared layout, and the session is
  FIRST copied byte for byte to `hub_cache/<id>.working-<UTC>.json` (beside the
  cache folder: per machine, never in the project's files or history; File ▸
  Open Layout opens it; a copy already kept with the same layout is reused). The
  status bar says which and why, naming the copy and its folder. A local project
  restores its session as before.
- *Error paths keep the session.* Every content key on this path is
  `layoutbase.safe_canonical` (a file `canonical_layout` cannot read, `"panels":
  5`, counts as unreadable instead of raising), and anything unexpected falls
  back to showing the session, as 1.4.1 did. A shared file that cannot be read,
  a shared layout that does not import, or a session that cannot be kept aside:
  the session stays on screen, bound to the file, and the status bar says so.
  The autosave never writes or publishes a hub project's shared layout the
  dashboard did not load (`_autosave_named_layout`, `_loaded_from`): a change
  made to the session meanwhile stays in `working.json`, which then carries no
  note, so the next reopen keeps it aside before it shows the shared version.
  A working session that cannot be read (a sharing violation from an
  antivirus or sync tool on Windows; a truncated file) never leaves the
  previous project's dashboard on screen — the autosave would write it into
  this project's session and the next open would publish it into the project:
  the project's shared layout is opened, after the unreadable file is kept
  aside, or, when even that copy fails, left untouched until the next open
  (`_open_unreadable_session`, `_working_hold`). A project switch unbinds the
  previous project's layout before the target opens, so no failure on the way
  leaves it the autosave target.
- *A restart restores before the hub link is up* (the restore runs on the first
  event-loop turn, `maybe_autoconnect` after `show()`), so a colleague's version
  made while this app was closed reaches the disk only after the open. The open
  of a hub project the hub has not delivered in this session is noted
  (`_await_hub_delivery`); when its first record changed the bound file and the
  dashboard is unchanged since the open, the layout is opened again as a reopen
  would (`_finish_open_on_delivery`, once), inside this bench's session as it is
  — its devices are not requested again (their options and rates are the live
  ones) and the window stays put — and not while a dialog or a menu is open or
  a mouse button is down (a panel's ⚙ dialog would apply its edit to a panel no
  longer shown; re-checked every 250 ms). Only for a record that comes within
  `CATCH_UP_WINDOW_S` (120 s) of the open: a later one (the hub was down) is
  left to the next reopen, as is a change made here first.
- The autosave writes the named layout BEFORE the working session, so the note is
  never ahead of the file it describes, and publishes right after the named
  write (a `working.json` that cannot be written must not hold back a publish
  the named file's baseline already moved past); a publish that raised
  (`bump_hub`: `project.json` locked) is published again by the next autosave
  (`_publish_pending`). A project switch runs the
  autosave (a rename inside its 1.5 s debounce reached only `working.json`
  before), and the local API's `layout.rename_panel` renames the way the
  panel's ⚙ dialog does (port label, `ports_changed`, so the autosave follows).

The shared files keep their format (`version`, `devices`, `layout`, `dock`; the
note lives only in `working.json`), so 1.4.0/1.4.1 benches read and write them as
before; 1.4.1 rewrites `working.json` without the note, which then counts as
absent. Not covered here: a colleague's version arriving while the project is
OPEN (after the first record) is still shown only at the next reopen. Since 1.5.0 a
save merges (§8.5.4), which changes three things above: an edit made here on top of a
stale view leaves what came meanwhile; "changed on both sides" merges this machine's edit
into the file before that is shown, and keeps a session aside only where a record may have
replaced something; and a project that is not a hub's but has a git remote opens in the same
way.

`Project.apply_record` (which the hub uses to write its project folders) is
unchanged: the decisions are `ProjectManager.apply_hub_record`'s. Still open until R1
merges layouts: a NEWER record that carries a layout unchanged since the last one
still overwrites a git edit of it.

**The backup floor (1.4.1).** 1.4.1 is the version every bench can be rolled back
to, so it backs up before it changes anything and ignores what newer versions add:
- *First-sync backup (F1).* The bundled MinGit turns the sync on for folders that
  never had git, and most hub copies carry uncommitted residue from record
  re-applies. So the first `ProjectRepo.sync` of each clone by this version commits
  pending work as always (a folder without `.git` gets its initial commit), logs
  what that residue commit holds (one line per file, also kept in the watermark;
  a retry keeps the first attempt's list), and then, before it fetches anything,
  tags HEAD `ferrodac-pre-1.4.1-<UTC stamp>` (a local tag, never pushed: the sync
  pushes only its branch) and writes `git bundle create --all` to
  `<data root>/pre-1.4.1/<project id>-<stamp>.bundle`, checked with
  `git bundle verify`. `git clone <bundle>` restores the committed history, every
  branch and tag; the ignored per-machine files (`working.json`,
  `procedures/local.json`, `*.tmp`) are never in git and so not in the bundle. The
  bundles share the disk of `store.zarr`, so a bundle that would leave less free
  than the store writer's floor (`store/retention.py`, 2 GB by default) is not
  written: the data store must not pause for a backup. Only after the verify is
  the watermark written: `.git/ferrodac/backup.json` `{"f1": {release, version, at, head, tag,
  bundle, residue}}`, per clone, never tracked and never deleted (one that does not
  parse is set aside as `backup.json.corrupt-<stamp>`). A failed backup (no folder,
  too little free space, a bundle that does not verify, a git that times out)
  stops that sync with the reason on the sync chip and in the History line, leaves
  no tag and no partial bundle, and the next sync tries again; the status bar says
  once that the backup was taken (with the failure, when the sync failed after
  it). A folder with nothing committed has nothing to back up. The History
  dialog's manual Pull took no backup (it does since 1.5.0, below).
- *Merge rules of a newer version.* R1a writes its merge rules per clone into
  `.git/info/attributes` between the lines `# ferrodac begin` and `# ferrodac end`.
  Every sync and every Pull removes those blocks first and keeps every other byte of
  the file; a file left empty is removed. A bench rolled back to 1.4.1 thus merges
  as 1.4.1 again. The contract for later releases: the marker lines are exactly
  these two texts, alone on their line (surrounding whitespace and CR aside); a
  begin with no end is not a block and stays. A file that cannot be read is left
  alone (git skips it too, so none of its rules are in effect).
- *Store logs.* A top-level group `logs` in the Zarr store is reserved for the
  shared store logs of a later release: `ZarrStore.sources()` and its sweeps
  (`epoch_lengths`, `dirty_epochs`, `scan_nonmonotonic`) skip it like `devices`, so
  a rollback shows no phantom "logs" source and uploads nothing from it.
- *Commit trailers.* Every commit the app makes (`ProjectRepo.commit`, the merge
  commits of the sync and of Pull) ends with `ferroDAC-Version: <version>` and
  `Bench: ferrodac@<host>` (the hub link's agent id), appended to the message by
  the app (older git has no `commit --trailer`); `git interpret-trailers` and
  `%(trailers)` read them. The fleet check finds every bench that pushes this way,
  viewers included, which the hub's catalog cannot see. A merge says in its message
  what it has done with files that both sides had changed.

**The backup of 1.5.0 (decided and built 2026-12-24).** 1.5.0 merges files that 1.4.x
replaced (§8.6). So it backs every clone up once more before it first merges anything
there, also one that has the 1.4.1 backup. It is the same backup, with everything said
above, and this is what is new:
- *Names of its own.* `BACKUP_RELEASE` in `core/projectgit.py` is the release that last
  changed how a clone is merged, and not `__version__`: 1.5.1 must not back everything up
  again, and a later release that has to changes this one line. The tag is
  `ferrodac-pre-1.5.0-<UTC stamp>`, the bundle
  `<data root>/pre-1.5.0/<project name>-<project id>-<stamp>.bundle`, the entry in
  `backup.json` is called `pre-1.5.0`. The entry `f1` with its tag and its bundle stays as
  it is: a 1.4.x that opens the clone again looks for it there, and takes a second one
  when it does not find it.
- *The files git does not hold.* `working.json` and `procedures/local.json` (which
  procedures are switched on, on this PC) are copied into a folder beside the bundle that
  has the same name. The other ignored files are clips and temporary files, which no
  version changes.
- *Whoever merges first, takes it.* The sync, and now History's Pull. A hub record that is
  merged into the files will be the third: `ProjectRepo.backup_due` says whether a backup
  is still due (it reads one small file and runs no git, so the GUI thread may ask), and
  `ProjectRepo.back_up` takes it, on a worker. If it fails, nothing may be merged.
- *It counts only when it is there.* The bundle and the copies are flushed to the disk
  before the watermark is written, since a PC that crashes in between would keep a
  watermark for an empty file, and so is `backup.json` before it takes the place of the old
  one. And when git cannot say what is not committed yet (a slow network drive), no backup
  is taken: it would lack that work and count for ever.
- *A damaged history stops the sync.* A crash can leave an empty object in `.git`. 1.4.6
  goes on for as long as no commit needs that object, but the bundle needs all of them, so
  the backup fails at every try. There is no way around it: the message says that somebody
  who knows git has to repair the folder, and the dry run below finds it beforehand.

**How to go back.** Mostly it is enough to put the program back: close ferroDAC and start
1.4.6 (not older than 1.4.1). It opens the projects as they are now. The backup is for the
case that a project itself has to be again what it was before 1.5.0 first synced it. That
takes back what everybody did in it since, on every PC; it stays in the project's history.
1. Choose one PC that uses the project: each has a backup of its own, of the project as it
   was there. Close ferroDAC on all the others. (They should be connected to the hub
   before: what was changed there without it comes back when they start again.)
2. On the chosen PC leave ferroDAC running, connected to the hub and with the project open,
   until Project ▸ History… gives a time for the last sync that is after you closed the
   others. This PC has everything now. If it had missed something, the hub would send it as
   soon as 1.4.6 starts, and it would replace the layouts you have just brought back.
3. Close ferroDAC there too, and put 1.4.6 back on all PCs.
4. On the chosen PC open the data folder (`Documents/ferroDAC`) and in it `pre-1.5.0`. The
   project has a file `<name>-<id>-<date and time>.bundle` there, and a folder of the same
   name. The project's own folder is `hub_cache/<id>` in the data folder, or where you put
   it yourself.
5. Open a terminal in the project's own folder. (If Windows does not know `git`: it is in
   the folder of ferroDAC, `_internal\mingit\cmd\git.exe`.) The first line shows the
   name of the backup, which goes into the last one:

       git tag -l "ferrodac-pre-1.5.0-*"
       git add -A
       git commit -m "Before going back"
       git restore --source=ferrodac-pre-1.5.0-<date and time> --staged --worktree :/

   If it shows several names, take the first one after the installation that you want to
   undo. The time in it is UTC, and the file and the folder of step 4 have the same.
6. Copy what is in the folder of step 4 into the project's own folder, over what is there.
   Then delete the file `.git/ferrodac/backup.json` in the project's own folder: with it
   gone, 1.5 makes a new backup when you install it again. (So does 1.4.6 now.)
7. Start ferroDAC there, open the project and change something at once, for example the
   title of a chart. The files reach the others by themselves. But the hub keeps the
   layouts a second time, in the project's record, and that follows only with the next
   change: until then a PC that opens the project for the first time gets the newer ones,
   and brings them back for everybody.
8. Now the others can start ferroDAC again.

If only the program went back, 1.5 makes no new backup when it is installed again: the old
one stays the state from before 1.5.0, and what was done on 1.4.6 in between is only in the
project's history. ferroDAC does not make one by itself then, because a PC on which both
versions are used in turn would make one at every change. If you want one, delete
`.git/ferrodac/backup.json` in the project's own folder before you install 1.5 again.

If the project's own folder is lost, or only one file of it is wanted,
`git clone <file>.bundle <new folder>` makes the project as it was in a new folder,
without its video clips. That does not work with the backup of a folder that somebody made
with `git clone --depth`; the status line and the report below say so. (Tested:
`test_going_back_gives_the_project_as_it_was`, and with a real 1.4.6 and a colleague who
published last `test_1_4_6_opens_a_clone_again_that_this_version_backed_up`.)

**Looking beforehand: `ferroDAC --migrate --dry-run [--out FILE]` (built 2026-12-24).**
Writes down for a person what 1.5.0 will find and do in this data folder: per project what
kind it is, its backup, what is not committed, what the next sync will merge, copy and ask
as far as this PC has fetched (2026-12-31), a merge that was never finished, the shared
files that cannot be read and what is still to be decided in the others, and whether git
can read the whole history (it makes the bundle and throws it away, which takes as long as
the backup itself); at the end what somebody has to do something about. The Windows build
has no console, so the report is a text file, without `--out` a new one in the data folder.
Exit code 0, 1 when something needs attention, 2 for a wrong command line. There is no
command that migrates, because the first sync does all of it; `--migrate` alone says so.
- *It writes nothing but the report*, or nobody could run it on a real project before
  deciding. `ProjectManager` and `Project` repair and rewrite files as they load, so
  `ferrodac/migrate.py` reads the files itself, by the same rules (a test compares the
  folders it looks at with those `ProjectManager` opens). Even `git status` writes
  (it refreshes the index) and starts what the user's git settings name (a file monitor,
  hooks, filters): `_Looker` switches that off. A test compares every byte, time and mode
  of a data folder before and after, with git settings that start a program at each of
  these occasions.
- *The merge is the real one* (`core/gitmerge`), with what is not committed yet: a commit of
  it and the merge are made as git objects in a temporary folder, which git is told to write
  to (`GIT_OBJECT_DIRECTORY`) while it reads the project's own ones beside them. That folder
  goes when the preview ends, also when it is stopped.
- It takes no lock, so it runs beside a running ferroDAC, and a file that is just being
  written is read again. What cannot be looked at is a line in the report, never a crash.
- `main.py` and `python -m ferrodac` start it before the app is imported, like
  `--self-check`, which in turn tries it, so a build without it is not released. The data
  folder comes from `ferrodac/datafolder.py`, the one definition the app uses too.

### 8.3 Measurement campaign = the project's time span; portable projects mount, never merge (decided 2026-12-02)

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

### 8.4 Forward-compat guards: what a newer ferroDAC owns (decided 2026-12-15, 1.4.1)

Later versions put two things on today's shared channels (the foundation design,
§23 on its branch): the **Lab**, a hub project with the reserved id `ferrodac-lab`
(§23.2.2, A-12), and **campaign events**, create-once SYSTEM tags of kind
`campaign-event` whose payload is the canonical event JSON and whose id is its hash.
1.4.1 is the rollback floor, so it must keep both exactly as received and never act
on them. The names and predicates live in the Qt-free `core/reserved.py`; no
function the deployed hub imports changes (`is_safe_id` and `Project.apply_record`
stay as they are).

- **The Lab.** Its hub record is applied and its `hub_cache/ferrodac-lab` folder (or
  a registered clone) kept exactly as today, but `ProjectManager` never lists it
  (`projects`), resolves it (`get`), activates it (`set_active`, the startup restore,
  the pending landing after a connect), adopts a clone of it (`track`), shares or
  bumps it. The navigator shows one greyed, unselectable row "Lab (needs a newer
  ferroDAC)" (`reserved_projects`) with no actions; its tooltip names the copy's
  folder. A start whose remembered project was the Lab (a 1.4.0 bench could open it
  and record into it) logs a WARNING and says in the status bar where it landed and
  where the Lab's folder is kept (`take_lab_was_active`; the registry is not
  rewritten for it, so a rollback to 1.4.0 opens the Lab as before);
  `HubController.publish_project` never sends a Lab record (not even a tombstone);
  the hub glue's notices about it (offline edits replaced, a delete on the hub) name
  it as the Lab and its folder, never offer ⌫ Remove; `ProjectSyncService.eligible`
  says it is not synced; the store prune still protects its recordings; tags are
  never filed under it (`add`, procedures, `tag.add`, and the device tag sink
  `upsert_local`). The local API refuses `project.switch`, `project.info`,
  `project.rename`, `project.set_description`, `project.set_span`, `project.backup`,
  `project.create` on a Lab folder and `tag.add` with `project:ferrodac-lab`, each
  with "The Lab (ferrodac-lab) needs a newer ferroDAC: it cannot be … on this
  version."; `project.list` leaves it out.
- **Campaign events** are tags of kind `campaign-event` written as SYSTEM tags
  (`is_reserved_tag`): tag kinds are free text, so a tag a user, device or procedure
  gave that kind before 1.4.1 stays an ordinary tag (shown, editable, deletable),
  and only new writes of the kind are refused (`is_reserved_tag_kind`).
  `MarkerModel` stores events as received (`upsert`, `tags.json` through
  `from_list`/`to_list`, `snapshot`, `raw`), and every query the views use leaves
  them out (`all`, `visible`, `get`, `of_kind`), so the Events dock, its search and
  filters, chart and waterfall tag lines and the Timeline never show them;
  `tag.list` and `tags.csv` (`to_list(include_reserved=False)`, which also drops a
  tombstone of the kind) never carry them. Every local change raises
  `ReadOnlyTagError` (edit, drag, re-file, delete, a new tag of the kind, a kind
  changed to it); the tag dialog never offers the type and refuses it when typed
  (an edited tag that already has it keeps it); `tag.update` / `tag.remove` /
  `tag.add` refuse with a message; procedures never see one and get a
  `ProcedureError` writing one; a device's tag sink (`upsert_local`) drops one with a
  warning; a hub refusal about one is logged, never shown. A peer's newer version (a
  1.4.0 relabel or delete) is still stored as received: newer benches read only the
  payload and re-assert the event. The connect-time push re-sends the unchanged live
  copy but never a tombstone of the kind: the deployed hub's `DeleteTag` tombstones
  over any stored version (it bumps past it), so a peer's delete re-sent from here
  would undo a newer bench's re-assertion; the hub's tombstone keeps no origin, so
  this goes by kind alone.
- **New keys in layout files (1.4.3, §8.5.2).** Every version up to 1.4.2 rebuilds a
  layout file's `layout` from its own export and drops what it does not know, and
  every newer bench reads that drop as a colleague's content change. A new shared
  key therefore goes at the top level of the file, outside `layout`, while such
  benches are in the fleet (`arrangement` and `panel_order` in 1.4.3). From 1.4.3 on,
  a bench keeps what a newer one wrote: panels, detectors and processors of an
  unknown kind (as since 1.4.0), unknown keys in a known panel's `state` and in
  `layout`, unknown top-level keys (its writes are read-modify-writes), and an
  `arrangement` of a later format, which only an explicit Share replaces.

### 8.5 The layout arrangement: shared, proportional, shared on purpose (1.4.3)

*Designed 2026-12-16 from the user's decisions of that day, and revised the same day
after three reviews (data safety, user goals, feasibility), each with offscreen
probes. PRs 14a (the arrangement engine), 14b (the shared arrangement), 14c (the
chip and the three actions), 15 (the order rider and view state) and 16 (the
mixed-fleet harness and the fidelity measurement) are built; what they do
differently from the text below is in §8.5.14 to §8.5.18. 14d (the Timeline
window) is built on its own branch. For the panel arrangement
it replaces the foundation design's
"shared, advisory, the newer side wins silently, still Qt's blob" (§23.4 and
Q-F2(a) on branch `docs/foundation-design`), and in the release plan it replaces
PRs 14 and 15 and pulls PR 45 forward (§8.5.12).*

A layout's **arrangement** is where its panels sit: the dock area, the splits and
their ratios, the tab stacks with their order and front tab, and each group box's
inner splits. Up to 1.4.2 it is stored only as Qt's `saveState()` pixel blob:
`dock.workspace` at the top of the file, and a group's `state["dock"]` inside the
layout. Offscreen measurements of 1.4.2 (two benches, real MainWindow) show four
problems:
- **A fresh open ignores it.** A bench that opens a hub project for the first time
  imports the panels only and docks them side by side. Only File ▸ Open Layout
  applies the blob, and it then also moves and resizes the window and requests the
  devices listed in the file.
- **It is not proportional.** A chart that takes 22 % of the height where the blob
  was saved came out at 29, 46 and 58 % in three smaller windows. Re-applied at
  another size, the earlier fidelity study measured errors of 12-41 points.
- **Bug a:** a group box's inner split is lost on every restart, on the bench's own
  machine.
- **Bug b:** any bench that opens the layout fresh writes its default side-by-side
  arrangement over the author's in the shared file. Git and the bench's next
  content publish spread it.

The user decided (2026-12-16):
1. A dashboard looks the same on every box. The arrangement is shared with the
   layout and stored as proportions, so it does not depend on the screen size.
2. A bench that opens a project fresh (no working session for it) shows the shared
   arrangement. It does not take over that bench's window size or devices.
3. Arrangement changes stay on the bench until the user acts. The user can **Share
   arrangement** (publish it into the shared layout), **Save arrangement as new
   layout** (keep a personal or alternative variant as a new named layout, leaving
   the shared one alone), or **Reset** (back to the shared arrangement). A chip
   shows when the arrangement differs from the shared one.
4. A colleague receives a shared arrangement at their next open of the layout,
   never while they are working with it.
5. Content changes keep auto-syncing exactly as in 1.4.2. Content means panels
   added or removed, chart names, which channels are on which chart, and panel
   settings.
6. Bugs a and b are fixed.
7. Users can see which actions affect other users.

#### 8.5.1 Goals and non-goals

Goals:
- **G1 (decision 1):** one shared arrangement per named layout, stored as a tree of
  fractions. Re-applied at any window size, every split is within 0.1 point of the
  saved one unless a panel's minimum size forces Qt to clamp it.
- **G2 (decision 2):** a fresh open shows the shared arrangement inside this bench's
  window, with this bench's devices.
- **G3 (decision 3):** each bench keeps its own arrangement of each layout. It stays
  local until the user picks Share arrangement or Save arrangement as new layout.
  Reset goes back to the shared one, and a chip shows when the two differ.
- **G4 (decision 4):** a shared arrangement is applied only when a layout is
  opened, never to a dashboard on screen. A newer Share replaces this bench's own
  arrangement at that open, and this bench's is kept for one click back (Q-A1).
- **G5 (decision 6):** a restart brings back every split, group splits included,
  and the first frame painted is already right. A shared layout file is never
  rewritten with a bench's window or devices. Its arrangement changes only on
  purpose (Share, a new layout), or when a 1.4.3 bench puts back a shared
  arrangement that an older bench dropped.
- **G6 (no-wipe):** 1.4.2 and older benches keep working with these files. Nothing
  is removed from a file. The upgrade changes nothing on screen, at the first open
  or later, until someone Shares (or a layout made on 1.4.3 already carries a
  shared arrangement at this bench's first 1.4.3 open); this bench's own is then
  kept one click away (Q-A1). This bench's arrangement records live where no
  older version writes, so a rollback and a re-upgrade lose none of them.

Non-goals:
- **No change to content sync** (decision 5). The autosave writes and publishes
  content as §8.2's 1.4.2 rules say: `reopen_choice`, the `shared_layout_base`
  note, kept-aside copies and the catch-up all stay. Content that arrives while a
  layout is open is still shown at the next reopen. This section adds no live
  re-apply of content. If one is built later, it re-imports content only and leaves
  the arrangement on screen as it is (decision 4).
- **No hub, proto or record change.** `core/projects.py` is in the hub's import
  closure and does not change. That includes `canonical_layout`,
  `record_changes`, `record_news` and `apply_record`.
- **Devices, window geometry and the outer docks stay per machine** in
  `working.json`. Removing them from shared files is layouts v2 (PR 34). 1.4.3 only
  stops applying them from, and writing them into, the layouts of projects with
  colleagues. Solo projects keep 1.4.2's behaviour (Q-A3, Q-A6).
- **No floating panels** (#52), **no per-screen-size variants of an arrangement**,
  and **no merge inside an arrangement**: a shared arrangement is one value, and
  the latest Share wins.

#### 8.5.2 What is shared and what is mine

**Projects with colleagues.** The sharing rules of this section apply to hub
projects and to projects with a git remote (such as a local clone of a hub project,
`_clone_hub_project`). One predicate, `has_colleagues(project)`, decides this; #23's
later marker uses the same one (§8.5.10). A **solo project** (neither) has nobody to
share with. Its layouts keep 1.4.2's behaviour, with the arrangement stored as a
tree (§8.5.4, Q-A6).

There are four classes:
- **Content** is shared and auto-syncs under §8.2's 1.4.2 rules. In a project with
  colleagues, every content edit reaches every bench.
- **Arrangement** is shared as proportions, but only on purpose (Share arrangement,
  or a new layout). Until then it belongs to the bench, and Reset returns to the
  shared one.
- **Mine** belongs to this bench only. It is kept in `working.json`, in the
  per-machine arrangement store (§8.5.4) or in QSettings, or not saved at all.
- **Legacy** is a per-machine value that 1.4.2 and older still write into shared
  files. 1.4.3 keeps whatever it finds, but never applies or updates it in a
  project with colleagues. Layouts v2 retires it.

Rows marked **(Q-A…)** were arguable. Each carries the design's recommendation and
is asked in §8.5.13.

| Property | Stored in 1.4.2 | Class in 1.4.3 |
|---|---|---|
| `version` | top level, always 1 | format; stays 1 |
| `devices` (uuid, driver, hardware id, name, options without secrets, `rate_hz`, `sink_values`) | top level of every session and layout file; File ▸ Open Layout requests them | Mine; Legacy in the layout files of projects with colleagues (Q-A3) |
| `dock.geometry`, `dock.window` (the window; the outer docks: navigator, Sources, Events, Requests, Docs, Procedures, Player/Log strip, toolbar) | same | Mine; Legacy in the layout files of projects with colleagues (Q-A3) |
| `dock.workspace`: the dashboard's areas, splits, tab stacks, front tabs | Qt pixel blob | Arrangement, as the new `arrangement` tree; the blob stays as a Legacy copy of the shared arrangement for 1.4.2 and older |
| a group box's `state["dock"]` (its inner splits and tabs) | pixel blob inside `layout`, left out of the content key | Arrangement (`arrangement.groups`); the blob stays as a Legacy copy |
| `active_layout`, `shared_layout_base` | `working.json` | Mine (unchanged) |
| this bench's arrangement of each layout, its last known shared one, Undo | – | Mine, in the per-machine arrangement store outside the project (§8.5.4) |
| panel `id`, `kind`, `title` (chart names, group headings) | `layout.panels[]` | Content |
| order of `layout.panels[]` | implicit (creation order) | Content, incidental: it orders the panels an arrangement does not place |
| `group` (Place in ▸ group box) | `panels[]` | Content (Q-A7) |
| `export_spec` per panel, `export_default` (`width`, `height`, `dpi`; `theme` from 2026-12-18, §14) | `panels[]`, `layout` | Content |
| `routes` to panels, `default_sink` | `layout` | Content |
| `routes` into a device setpoint (`<uuid>#<sink>`) | `routes` | Content in 1.4.3; Mine with layouts v2 (Q-F2(b), Q-A7) |
| `processors` (cursor, gas), `detectors` (camera reader with its region and settings) | `layout` | Content (the region: Q-A7) |
| panels, detectors and processors of a kind this build does not know | kept verbatim since 1.4.0 (`_foreign_*`) | Content |
| unknown keys in a known panel's `state`, unknown keys of `layout` | dropped by every export up to 1.4.2 (`state()` and `export_layout` build fresh dicts) | Content, kept from 1.4.3 on (14b) |
| unknown top-level keys of a layout file | dropped by every write up to 1.4.2 (`_session_data`) | kept by 1.4.3's read-modify-write |
| chart `ylabel`, `logy`, σ band (`show_sigma`, `sigma_k`) | panel `state` | Content (σ band: Q-A7) |
| spectrum, waterfall, spectrum + waterfall, gauge, gas composition, slider, button and toggle settings | panel `state` | Content |
| slider `pos`, toggle `on` | panel `state`; published by the next autosave | Content in 1.4.3; Mine with layouts v2 (Q-A7) |
| Document `path` | panel `state`, an absolute path | Content. The absolute path is an existing bug (a colleague receives the author's path); making it project-relative is a separate fix |
| bar order, readout order, chart legend and curve order | not saved (routing order; lost on reload) | Content rider: a top-level `panel_order` key outside `layout`, written with every content write and compared by nothing (PR 15, Q-A8) |
| chart Y zoom (range, autorange off), waterfall colour levels | not saved | Mine, in the per-machine store per layout (PR 15; Q-A4) |
| legend position (chart, spectrum, spectrum + waterfall) | not saved | Arrangement: `arrangement.legends`, as a fraction of the plot (PR 15; Q-A4) |
| which tab of a stack is in front | in the blob | Arrangement records it when shared; switching tabs is Mine and never lights the chip (Q-A4) |
| channel and curve colours | not saved: the order in which each process first meets a channel | Content per project, like display names (Q-A5; a separate PR) |
| time window, live width, live/parked, slide/grow, Spectrum X zoom | in memory | Mine |
| folded groups in Sources and Events, navigator folds, Events search, Edit layout, full screen | in memory; Edit layout and full screen always start off | Mine |
| Timeline: checked channels and speed (QSettings `timeline/state`, global); its window size and split | QSettings | Mine: `timeline/geometry` (saveGeometry, at close), `timeline/split` (shares per set of shown panes, after a drag), PR 14d |
| Link time axes, tag lock, tag view (`tag_view.json`), editor command, hub address, `lastSession`, Devices window split (`devices/splitter`, already proportional) | QSettings / files | Mine (unchanged) |
| display names (`source_names.json`), channel lens (`sources.json`), bookmarks, campaign span | project files and record | Content (unchanged) |

**Two rules about `layout`:**
- **Mine stays outside `layout`.** 1.4.1 and 1.4.2 compare everything under
  `layout` as content, except a group's `state["dock"]`, and publish it. Slider
  `pos` and toggle `on` already show what happens to per-machine values kept there.
- **A new shared key stays outside `layout` while older benches are in the fleet.**
  Every 1.4.x up to 1.4.2 rebuilds `layout` from its own export, so it drops a key
  it does not know at its first autosave after an open. Every newer bench then reads
  that drop as a colleague's content change: a false "Layout changed on another
  bench" notice, a kept-aside copy, and the value lost at the next reopen, because
  the reopen import starts with `clear_layout`. A probe on 1.4.2 showed exactly this
  for the panel-state keys PR 15 had planned (`reopen_choice` gave "changed
  elsewhere", keep aside). New keys therefore go at the top level of the file, where
  no content comparison on any version looks: `arrangement` and `panel_order` in
  1.4.3. §8.4's forward-compatibility guards gain this rule.

#### 8.5.3 The arrangement model

**The tree (format 1).** The tree is JSON and holds fractions only:

```json
"arrangement": {
  "format": 1,
  "areas": {
    "top": {"size": 1.0, "node":
      {"split": "h", "sizes": [0.3503, 0.6497], "items": [
        {"split": "v", "sizes": [0.5997, 0.4003], "items": [
          {"panel": "chart-2"},
          {"tabs": ["numeric-4", "gauge-5", "numeric-6"], "current": "gauge-5"}]},
        {"split": "v", "sizes": [0.5495, 0.4505], "items": [
          {"panel": "chart-3"},
          {"split": "h", "sizes": [0.5994, 0.4006], "items": [
            {"panel": "group-7"}, {"panel": "numeric-8"}]}]}]}}},
  "groups": {"group-7": {"areas": {"top": {"size": 1.0, "node":
    {"split": "h", "sizes": [0.2507, 0.7493], "items": [
      {"panel": "chart-9"}, {"panel": "chart-10"}]}}}}},
  "shared_by": "LABOR-1",
  "shared_at": "2026-12-16T14:03:12Z"
}
```

- **Nodes.** A node is one of three things:
  - `{"panel": id}`;
  - `{"tabs": [id, …], "current": id}`;
  - `{"split": "h"|"v", "sizes": [f, …], "items": [node, …]}`, where `"h"` means
    side by side.

  Panels are named by id, not by title, because titles change and repeat.
- **Canonical form.** Two captures of the same picture give the same JSON. Splits
  are n-ary; no split sits directly inside a split of the same direction; a split
  has at least two items. Sizes sum to 1 and are written rounded to 4 decimals
  (0.01 point).
- **Areas.** `top`, `bottom`, `left` and `right` are the workspace's Qt dock areas
  (the workspace has no central widget). The `size` of `top` or `bottom` is its
  share of the height, stacked with the middle row. The `size` of `left` or `right`
  is its share of the middle row's width.
- **Groups.** `groups` holds each group box's inner area, keyed by the group's panel
  id. This also works for a group in a tab stack. Groups do not nest.
- **Legends** (PR 15, Q-A4). An optional `"legends": {"<panel id>": [x, y]}` gives
  a dragged legend's place as fractions of its plot area (as built, §8.5.17: the
  position of the legend's corner nearest to the plot's edges, the way pyqtgraph
  anchors a dragged legend; a value below 0.5 means its left or top edge). A panel
  with no entry keeps its default legend place. The key is optional within format
  1; a malformed entry is left out and never makes a tree invalid.
- **Who shared it, and when.** `shared_by` is the bench label
  (`layoutbase.bench_label`). `shared_at` is UTC to the second and orders Shares.
  Both are set when a tree becomes a layout's shared arrangement (Share, or a new
  layout). They take no part in comparisons or in the signature.
  - **The stamp is Lamport-style.** It is the later of now and one second after
    every `shared_at` this bench knows for that layout (the file's and its own
    record's). A Share therefore always beats every arrangement its bench had seen,
    even when that bench's clock is behind, or when another bench's clock ran ahead
    and dated its Share in the future.
  - A `shared_at` more than a day ahead of this bench's clock is logged once. The
    UI then names the bench but not the date ("shared by LABOR-1").
  - Equal stamps (two Shares in the same second) are ordered by `shared_by`, then by
    the signature, so every bench picks the same one.
- **Signature.** The SHA-256 of the canonical `{format, areas, groups}`, plus
  `legends` when a legend was dragged aside (PR 15): a tree without one keeps the
  signature it had before.
- **Validation.**
  - A `format` above 1 means "needs a newer ferroDAC". The tree is not applied.
  - A tree is invalid if it has an unknown node type, the same id twice, a size that
    is not finite or is negative, more than 4 areas, more than 512 leaves, depth
    above 24, or an id over 128 characters. It is logged once per file content.
  - **Neither kind is ever replaced, except by an explicit Share.** Such a key is
    written back unchanged by every 1.4.3 write, including the restore of §8.5.4,
    whatever its `shared_at` says. Share asks before replacing it. 1.4.3 thus never
    does to a later format what 1.4.2 does to this one.
  - Unknown extra keys are ignored and kept.
- **Size.** 545 bytes in compact form for the 10-panel test dashboard; its blob is
  760.
- **Position in the file.** The tree is written with the file's `indent=2` as its
  last top-level key. A Share and a colleague's content edit then fall in separate
  git hunks.

**Fitting a tree to the content.** These are pure functions in
`core/arrangement.py`:
- **Prune.** A panel the layout no longer holds is dropped: removed, or moved into
  or out of a group. Its siblings are renormalised, a split left with one child
  collapses, and same-direction nesting is merged.
  - Migration needs prune too. A 1.4.2 blob keeps a placeholder, flagged visible,
    for every panel ever removed from its area, because `removeDockWidget` leaves
    one. The comment in `WorkspaceArea.remove_panel` that says otherwise is wrong;
    this was reproduced in plain Qt 6.9.3.
- **Place extras.** A panel the tree does not place becomes a new column at the
  right of the top area. Such a panel was added since, by this bench or by a
  colleague's content. A grouped panel goes to its group's area.
  - Extras are taken in `layout.panels[]` order. Each gets an average column's
    share, at most 25 %, and the other columns shrink to make room.
  - 1.4.2's `addDockWidget(Top)` puts a new panel in the same place.
  - The rule is deterministic, so every bench places the same unplaced panel the
    same way.
  - `Dashboard.add_panel` and Place in ▸ group use the same rule. Adding or
    regrouping a panel therefore does not by itself make the arrangement differ
    from the shared one.
- **Cells.** From the fractions and an area's current size, compute every visible
  cell's width and height, top-down. Separator widths are taken off, and leftover
  pixels go to the largest remainders.

**Capture.** Capture lives in `ui/arrangement.py` and uses public Qt API only. As
built (§8.5.14), it reads the area's own layout state through `saveState()` and the
blob decoder below, which holds the sizes and order Qt lays out even while a dropped
dock is still animating or the area is hidden; the rectangles are read for the
separator hit test and for the measurements. The prototype's capture took 0.09 ms
and read:
1. each area's tab stacks, from the area's tab bars. In PySide6 6.9.3,
   `tabData(i)` is the dock's C++ pointer; when it is not, the order of
   `tabifiedDockWidgets` is the fallback;
2. each dock's area (`dockWidgetArea`);
3. the rectangles of each visible dock, and of each tab stack (its current dock
   plus its tab bar).

It then cuts each area recursively with straight cuts, left to right and then top to
bottom; Qt's dock layout can always be cut this way. A child's fraction is its
extent divided by the sum of the extents. A hidden group's inner tab stack is read
correctly too (checked in review).

**Only a user's gesture changes the intent, and only the part it touched.** Capture
never runs on a resize, full screen, a clamp, `_slim_bottom_dock` or a restore:
recapturing on a resize writes the clamping into the tree (measured: 4.31 points).
A measured tree is also never compared whole with the intent: a drag moves splits
the user did not touch, because Qt re-fits nested splits and clamps a child at its
minimum size. In review, a 330 px drag of the root separator moved an untouched
nested split by 2.85 points (a readout at its minimum), and a 150 px drag moved a
group's inner split by 0.98. A rule that took every split which moved wrote that
clamp into the intent, and dragging back did not undo it. The gestures are:
- **A separator drag.** The area itself receives the press and the release; a real
  click sent through the window reaches the `WorkspaceArea` (checked in review). An
  event filter on the workspace and on each group area hit-tests the press against
  the area's cells: the press lies on no child widget, in the gap between children
  i and i+1 of exactly one split (or between two dock areas, whose shares it then
  sets). At the release, only that split takes its measured fractions, for all
  of its children, because Qt can push beyond the two neighbours. Its descendants,
  every other split, other areas and the groups keep their intended fractions. One
  size pass then puts the nested splits back to their intent on screen. A press
  that hits no gap of the tree (an outer separator, which resizes the area) is not a
  gesture.
- **A tab moved in a stack.** The tab bar's `tabMoved` changes that stack's order
  only.
- **A dock moved or tabbed in Edit layout.** An event filter on each dock's title
  bar records a press while Edit layout is on. A `dockLocationChanged` or a tab-bar
  change counts as a gesture only between that press and the processing of its
  release. On the next event-loop turn the measured structure is compared with the
  intended one, and the smallest subtree whose structure changed is replaced by its
  measured form. Fractions outside that subtree are kept.
- **Leaving Edit layout** compares structure once more, as a safety net for a
  missed signal. It never compares fractions across the session, because a resize
  or full screen in between would read as a change.
- **A tab switched.** Only `current` is updated. It does not light the chip
  (Q-A4); while no local arrangement exists, the front tab is remembered per machine
  (`front`, §8.5.4).
- **A panel added, removed or regrouped.** This is content. The intended
  arrangement is updated by prune and place extras, not by measuring.
- **A dock re-docked after a lost drag** (`_redock_strays`). It is put back where
  the intended arrangement has it (a rebuild), not captured.

**Programmatic dock changes are never gestures.** `dockLocationChanged` also fires
when the app moves docks: in review, one apply of a tree emitted it 6 times, and
Place in ▸ group once. A depth counter is raised around every programmatic dock
change: build and rebuild, the size pass, `restoreState`, `add_panel`,
`remove_panel`, `move_panel` (detach and adopt), and the import. Gesture signals
are ignored while it is above zero, and until the event-loop turn after it drops
back. The title-bar press is the second guard. As built (§8.5.14), every gesture
starts with a user's press (on a separator, a dock's title bar in Edit layout, or a
tab bar) and is taken once the mouse is up. No Qt signal starts one, so the counter
only marks a press made inside a programmatic change as no gesture, and nothing is
muted after it: a press right after a Keeper's size pass is the user's.

**A gesture is saved on this bench only.** Each gesture that changes the intent
schedules a save of this bench's arrangement record (§8.5.4) and of `working.json`,
with the usual 1.5 s debounce. A gesture never writes a shared file; the exception
is a solo project (§8.5.4). 1.4.2 scheduled nothing on a gesture, so a crash lost
it.

**Apply.**
1. **Build.**
   - `removeDockWidget` on every dock of the area.
   - Per area, `addDockWidget(area, first leaf, orientation)`.
   - Per split, first `splitDockWidget(previous child's first leaf, next child's
     first leaf, orientation)` for all siblings, then recurse into each child. A
     dock may be split only before it becomes a sub-split or a tab stack.
   - Tab stacks come last: `tabifyDockWidget` in order, then `show()` on
     everything.
   - The current tab of each stack (the tree's, or this bench's `front`) goes on a
     one-shot list. `raise_()` does nothing until the area's tab bar exists, which
     is after the area's first layout. In review, a tree built before `show()` (the
     fresh open in the constructor) came up with every stack on its first tab.

   This takes about 19 ms for 10 panels.
2. **Size pass.** Compute every visible cell from the area's current size and call
   `resizeDocks` once for all widths and once for all heights. This takes 0.25 ms.
   Every cell must be passed, because `resizeDocks` walks up from each leaf: sizing
   a subtree through one representative leaf corrupts splits nested in the same
   direction. The first size pass that runs with the area laid out also raises the
   tabs on the one-shot list, and then clears it. Later passes do not, so the
   user's own tab switches are not undone.
3. **Order.** The workspace goes first, then each group: a group's inner area has
   its real size only after the outer pass.
4. **The Keeper** (the size gate). It is **synchronous**.
   - There is one Keeper per area: the workspace and each group area. It holds the
     intended arrangement. An event filter on the area runs the size pass in the
     area's `Resize` event and then calls `area.layout().activate()`. Qt has
     already applied its own fit at that point, because `QApplication` hands the
     event to the widget's layout before the object's event filters. The frame
     painted after a resize is therefore already right.
   - A zero-timer is not used. In review it painted one wrong frame on every
     resize, 10-23 points off with four areas, before the timer ran. Without
     `activate()` the wrong frame is painted too.
   - Resizes come from the window's final geometry and maximise at startup, a
     window resize, full screen, an outer split dragged (which resizes a group), a
     group raised from behind a tab, and the bottom strip being slimmed.
   - Pixels are derived and the intent is the truth, so a pass at an intermediate
     or tiny size does no harm.
   - A separator drag does not resize the area, so no size pass runs during one.
     After a gesture the Keeper is pointed at the new intent; nothing is rebuilt.
5. **The first pass of every open is synchronous too.** Before updates are
   re-enabled (`_restore_and_enable_autosave` re-enables them in its `finally`, the
   1.4.1 "paint once, already assembled" fix), or before the window is first shown
   on the fresh open in the constructor: activate the main window's layout, then
   the workspace's, size the workspace, then activate and size each group area.
   Leaving the first pass to a timer showed the built but unsized structure, 32.5
   points off, in review.

This replaces 1.4.2's apply-once at a fixed moment: 1.4.2 applies the workspace
blob at the constructor's 1320x840, before the window's own state, and a group's
blob at 100x30 while it is hidden.

**Minimum sizes and DPI.** Qt clamps a cell that is smaller than its dock's minimum
size. The intent is kept, and the proportion comes back once there is room again.
Layout runs in logical pixels, so the fractions hold at any scaling by
construction: scaling only makes the logical workspace smaller, so clamping starts
earlier. (The first runs at "device pixel ratio 1.5" and "144 dpi" did not test
this: in this Qt, the first left widgets at ratio 1.0 and the second became ratio
1.5 at 96 logical dpi. The rounding of `cells` is unit-tested instead.)

**Measured.** All runs are offscreen, with the real MainWindow, Dashboard and
panels. The arrangement was captured in a 1600x1000 window (workspace 968x763).
Each figure is the largest error over all splits, in points. The feasibility review
re-ran the prototype; every figure came out identical.

| Applied at (workspace) | Tree + Keeper | 1.4.2 blob, restored as today | Blob, bug a fixed |
|---|---|---|---|
| 1280x720 (848x483) | 0.07 | – | – |
| 1280x720 (648x483) | 5.02 (an inner chart at its 68 px minimum) | 24.93 | 5.02 |
| 1600x1000 (968x763) | 0.00 | 25.07 | 0.00 |
| 2560x1440 (1928x1203) | 0.03 | 25.0 | 38.65 |

The 1280x720 window gave a 848 or 648 px wide workspace depending on its side docks.

More results:
- **Four areas** (top, left, right, bottom). At 1280x720 / 1600x1000 / 2560x1440 the
  tree gave 2.06 (clamped) / 0.00 / 0.07; the blob gave 9.95 / 0.00 / 19.96. Five
  more area combinations (top + left, left only, top + bottom, left + right,
  right + bottom) stayed within 0.04 at three sizes.
- **Tabs and the current tab** came back in every run on a window that was already
  shown. Built before `show()`, they need the one-shot list above (measured: with
  it, every front tab is right).
- **Restarts.** Five restarts, recapturing each time, gave 0.00. The prototype
  applied the tree after `_restore_and_enable_autosave` had finished and the window
  had settled; the integrated path (inside the restore, updates off, a saved or
  maximised geometry arriving later) is 14a's acceptance measurement (§8.5.11).
  The blob path loses the group split every time (25.07).
- **The first frame.** A synchronous size pass followed by `activate()` makes the
  first frame painted after a resize right (2.06 clamped / 0.07 / 0.00 / 0.02 at
  four sizes). Without `activate()`, or with a zero-timer, that frame is 10-23
  points off.
- **Missing panels** gave 0.05.
- **An added panel** took 25 %. The rest stayed within 0.06, except a group's inner
  split at 1.49, which was clamped.
- **A group behind a tab** gave 20.17 with a one-shot apply and 0.00 with the Keeper
  once it was raised.
- **A window resized after the apply.** Qt's own fitting drifts 2.3-5.2 with one
  area and 10-23 with four areas. With the Keeper it stays at 0.00-0.07 wherever
  nothing is clamped, in any order of resizes.
- **A separator drag** changes only the dragged split (+12.47). It is kept through a
  resize (0.04), and Reset brings the arrangement back to 0.00.

**Code.**
- `core/arrangement.py` is Qt-free. It holds the model, validation, canonical form,
  signature, the stamp, prune, place extras, cells, `diff`, `effective_shared`
  (§8.5.4), the per-machine store, and a pure-Python decoder of Qt's `saveState`
  blob. Only the app imports it; `core/projects.py` and the hub's import closure
  stay as they are.
- `ui/arrangement.py` holds capture, build, the size pass, the Keeper and the
  gesture watcher with its guard.

#### 8.5.4 Storage and migration

**The shared layout file** (`layouts/<name>.json`) gains top-level keys after
`dock`: `arrangement` (14b) and `panel_order` (PR 15).

```json
{"version": 1,
 "devices": [],
 "layout": {"panels": [{"id": "group-7", "kind": "group", "title": "Turbo",
                        "state": {"dock": "<blob: the shared group arrangement>"}}, …], …},
 "dock": {"workspace": "<blob: the shared arrangement, for 1.4.2 and older>"},
 "panel_order": {"bars-11": ["ui/slider-13", "ui/slider-12"]},
 "arrangement": {"format": 1, "areas": {…}, "groups": {…},
                 "shared_by": "LABOR-1", "shared_at": "2026-12-16T14:03:12Z"}}
```

- **Outside `layout`.** `canonical_layout` therefore never sees either key, on any
  version, and neither do `reopen_choice`, the bind or the record's keep rules. An
  arrangement or an order is never a content change for any bench (§8.5.2).
- **`version` stays 1.** 1.4.x never checks it; layouts v2 sets 2.
- **The blobs stay.** `dock.workspace` and each group's `state["dock"]` remain as a
  Legacy copy of the shared arrangement, rendered at the sharing bench's size, and
  are written whenever the shared arrangement is written or restored. 1.4.2 and
  older apply them on File ▸ Open Layout. 1.4.3 reads them only to migrate.
- **Per-machine keys in existing files.** `devices`, `dock.geometry` and
  `dock.window` are kept as found (no-wipe). In a project with colleagues 1.4.3
  never updates or applies them (Q-A3). A solo project keeps using them as 1.4.2
  does.
- **Files 1.4.3 creates in a project with colleagues** carry `"devices": []` and no
  `geometry` or `window`. When an old bench opens one with File ▸ Open, it keeps its
  own window and requests no devices. Both keys are optional for 1.4.0-1.4.2
  (`data.get("devices", [])`, `dock.get("geometry")`), and `request_devices` only
  adds devices.

**What 1.4.3 writes into a shared file** (a project with colleagues; solo projects
follow below). Every write is a read-modify-write. The file is read just before its
atomic replace, and every value not named below is kept, unknown keys included.

| Event | `layout` | group `state["dock"]` | `arrangement` | `dock.workspace` | `devices`, `dock.geometry`, `dock.window` | `panel_order` | Publish |
|---|---|---|---|---|---|---|---|
| Autosave after a content change here | what was changed on this screen, merged into the file's (1.5.0, below) | the file's for a group the file has, live for a new group; the record's with a restore | the file's, or a restore (below) | the file's; the record's with a restore | the file's | live, known entries, plus the file's for panels this bench does not decide; a key that is not an object stays as found (as built, §8.5.9, §8.5.17) | yes (1.4.2 rule) |
| Autosave without a content change | no write | | | | | | no |
| Share arrangement | the file's | live | this bench's arrangement, stamped | live | the file's | the file's | yes, plus a commit |
| A new layout: Add layout, Save arrangement as new layout, a first "Default", "Working layout <host>", sharing a project | live (a project shared while not open: its `working.json`'s) | live | the arrangement on screen, stamped | live | `[]`, no geometry or window | live | as in 1.4.2 |
| Rename, duplicate, record apply, git | bytes kept | | | | | | as in 1.4.2 |

**No write without a content change (bug b).** In `_autosave_named_layout`, a
project with colleagues returns `False` (no write, no publish) when the live content
key equals `_layout_baseline`. This replaces 1.4.2's hub-only branch at
app.py:5745-5754 ("nothing shared changed here: keep the arrangement + devices in the
file"), which existed only to carry this bench's arrangement and devices into the
shared file. It also gates the tail of the function for git-remote projects, which
1.4.2 wrote on every autosave. Deleting the branch alone is not enough: a hub layout
would then fall through to the tail, which writes the file and returns "publish"
whenever the bytes differ from the live export (an older file the import
normalises, or another bench's write). A review probe confirmed that path: a publish
with no edit, which #20's guard forbids. After the gate, the function runs as in
1.4.2 (the `_loaded_from` guard, `unshared or bytes changed`), with the
read-modify-write as its write.

**The restore.** A content write puts back a shared arrangement that an older bench
dropped:
- When the file has no `arrangement` and this machine's record holds a shared tree
  from a key, that tree is written with its own `shared_by` and `shared_at`, and
  with the blobs it came with (the record's `blobs`), so the Legacy copy matches
  the key again.
- When the file has a valid format-1 key with an earlier stamp than the record's,
  it is replaced the same way.
- A key of a later format, or an invalid one, is written back unchanged (§8.5.3).
- A tree decoded from a blob, and this bench's local tree, are never written by a
  restore.

The restore rides on a publish that 1.4.2's rules make anyway, so it adds no
publish of its own.

**When the read fails.**
- **The file cannot be read** (an `OSError`: on Windows, antivirus, backup and sync
  tools cause sharing violations; `_open_unreadable_session` handles the same at an
  open): nothing is written. The autosave fails as a failed write does today
  ("Layout NOT autosaved — see the log"), and `_layout_baseline` and
  `_publish_pending` keep their values, so the next autosave tries again. The edit
  is safe in `working.json` meanwhile.
- **The file is missing:** a content change writes it anew (live content, this
  machine's shared tree when it came from a key, no devices or window) and
  publishes it, as 1.4.2 does. This keeps 1.4.2's rule that an edit here to a layout
  a colleague deleted brings the layout back ("a keep wins over a delete",
  `_layouts_to_keep`); deleting it again sticks. Without a content change nothing
  is written, and the next open sorts out the binding (`_reopen_after_delete`).
- **The file is not JSON, or not a JSON object** (a hand edit, a foreign tool): it
  is treated as missing, after its bytes are kept aside as `_quarantine_session`
  does. 1.4.2 also wrote its content over such a file; refusing would leave every
  later edit unsaved there. Git keeps the old bytes too.
- **A shared layout file is never built from `_session_data()`,** on any path, so a
  failure can never write this bench's window, devices or blobs into it.

**What waits for a running sync.** A Share, a new layout: they answer to a click, and say that
they wait. The autosave does not wait any more (1.5.0): a git merge and a record look at each
file again before they replace it, and begin again when it has changed; a save does the same.

**A save merges (1.5.0, decided 2026-12-31).** Up to 1.4.6 a save wrote the whole screen. But
a screen does not follow the file, so the title that a colleague had given a chart was the old
one again for everybody, and a chart they had added was gone: with two people on one layout, at
nearly every save. Now a save puts into the file what was changed on this screen and leaves the
rest (`core/layoutsave.py`, without Qt; the merge is §8.6's).

- *What was changed here* is what differs between the screen now and the **base**: the screen as
  it was when it last met the file (`Seen`). The base is the screen and not the file. Had it
  been the file, then what a colleague has added would look like something deleted here at the
  next save.
- *The base moves* when a layout is opened and when a save is written. It does not when a
  colleague's change arrives, when a write fails, or with an arrangement (its undo and redo
  included). It belongs to one file: another layout or another project has its own, a rename or
  the move of a shared project takes it along, and a new layout begins with the screen.
- *The result goes into the file, not onto the screen.* The screen shows it when the layout is
  opened again. So a chart does not move or vanish under somebody's hand.
- *The screen says that it is behind* (2027-01-01): "Changed since you opened it · Show" in the
  status bar, and in its tooltip what it is ("2 values and 1 new chart by colleagues"), counted
  between the base and the file. A sign that somebody can do nothing about or has lit himself
  is soon not looked at any more. So it leaves out (`core/layoutnews.py`): what is typed here
  and not saved yet; what nobody would be asked about either (`Silent`: the place of a dock, a
  slider, the order of the curves); what was different already when the layout was opened,
  which an older version can have left behind; what this PC is asked about, for that is what
  the chip "to decide" is for, and what was decided here and is about to be shown. A question
  between two others has no chip here. So when this screen shows another value than everybody
  else's, the sign says so. The new connections of a new chart are part of that chart.
- *Without an edit nothing is written*, whatever has arrived: no file, no record, no question.
  Opened layouts of 1.4.0 to 1.4.6 export something else than they hold (keys that are new, or
  old), and that is no edit either, because the base is the export.
- *Both changed the same value:* this screen's counts, for it was typed last, and the other one is
  kept beside it as an open question (§8.6.5). The user is told once, by the save. The question
  is answered by whoever sets that value having seen it: on a screen that was opened with it,
  and only as long as it is open in the file as well. The base therefore has the questions, too,
  from the very bytes that were shown. Somebody who types on without having opened the layout
  again answers nothing. (A question that the first record brings just after the start counts as
  one the screen was opened with: `_catch_up_open`.) *Open again*, or a double-click, on the open layout's row in the
  navigator does that; window and devices stay (Q-A3 is about other layouts). When the file
  has nothing that the screen does not show, nothing is built anew (`_shows_all_of`): a stray
  double-click must not take the charts away in the middle of a measurement.
- *The line that says so* in the status bar is often followed by others: the save belongs to a
  Share, to Add layout or to a switch of the project, and a commit comes after it. It comes back
  when those are gone, until it was on for 15 s (`LastingLine`).
- *Beside `layout`* everything stays the file's: the arrangement and its restore (above),
  devices, unknown keys. `cursors`, from before 0.39, goes into `processors`, where the import
  puts it: it is read last, so a renamed cursor got its old name back at every opening.
  `markers` stays, because the import does not read it.
- *The order of the entries* under `panels`, `detectors` and `processors` is the screen's. Nobody
  sees it, but an import changes it (the panels of a group go last), and a file that kept its own
  would be another one than the screen for somebody who works alone: the next start would call
  it a colleague's version.
- *The order of a panel's channels* is the file's when a colleague has changed it and this bench
  has not (`panelorder.changed_elsewhere`; the store's `order_seen` is the base).
- *The lock is not waited for* longer than `brief()` does (50 ms). So the file is compared with
  what was merged just before it is replaced, and if it is another one by then, it is merged
  again: three times, then the save has failed, and the next one comes 1.5 s later. Only the
  second failure in a row is told.
- *The file is gone.* If another layout of the project holds what it held last, also a
  colleague's change that the screen does not show (`_layout_filed`), somebody has renamed it:
  the dashboard goes on with that one and says so. Else it was deleted: without an edit here
  it stays deleted, with one it is written again, and asked about. In a solo project nobody can
  have said that it was deleted, so it is written again without a question, as before.

*Over a restart* the base is in the note of `working.json` (`shared_layout_base`, §8.2). When all
is saved it is the session's own layout. After a failed write the note has it in full
(`screen`), with the questions of the screen (`marks`). When the session has an edit that is not
in the file and nobody else has changed that, the session is shown and the next autosave puts the
edit in. When somebody has, it is merged first and the file is shown, so that one sees what one
works on; `working.json` is written between the two, because after a crash at that point the
edit would go in a second time, over what a colleague may have decided by then.

A crash between any two writes loses nothing: the layout file first (then the edit is in it, and
`working.json` has the old base: the next start finds the file changed, and the session not),
then the record (the next start compares the folder with the last record), then `working.json`.

*Back to 1.4.6.* After a save the file can hold more than the screen. A 1.4.6 that finds the file
as this machine wrote it shows its session, and its next edit would take the colleagues' changes
back. So the note says then that this machine last saw its own screen in the file (`shared`), and
1.4.6 finds the file changed elsewhere and shows it. What was really written is in `file`, beside
`merges`: whether records are merged into this project, and `missing`: a record has replaced or
put back something that was written here (also when that happens while another project is open).
Then, and when the project's records are not merged,
the session is kept beside the project before the file is shown, as since 1.4.2.

*Without a base* the whole screen is written, as up to 1.4.6: a new layout, one that the user
replaces, one that was unreadable and is kept aside, the first save of a solo project after a
1.4.x. Solo projects merge as well: their folder may be shared through a sync program.
"Add layout" with the name of the open one is a save that also shares the arrangement; the
question says that.

*An edit that is in no file* and would leave the screen with the next layout that is opened is
kept beside the project (`hub_cache`, or `kept` in the data folder for a project that is not a
hub's), and the notice names it. When that fails, the other layout is not opened. Whether an edit
is in the file is what the save says: a comparison with the screen would never find a plugin's
live value there. A layout that the user has deleted himself is not kept. Such a copy is opened
as a layout of the project, in any project, and is never written to.

*What it costs* the window's thread, the whole autosave with its record handed on and
`working.json` (the dev box, 2027-01-01, median of 15; 1.4.6's way in brackets):

| Panels | Routes | File | nothing edited | an edit | an edit, and the file has others' |
|---|---|---|---|---|---|
| 10 | 120 | 10 KB | 1 ms (1) | 5 ms (2) | 4 ms (3) |
| 30 | 360 | 30 KB | 2 ms (2) | 11 ms (5) | 11 ms (5) |
| 100 | 1200 | 102 KB | 8 ms (9) | 38 ms (19) | 38 ms (18) |

The longest was 40 ms.

*Tests*: `test_layoutsave.py` (the merge and the note, without a window),
`test_layout_merging_save.py` (two real windows, case by case), `test_sync_in_the_app.py` (a save
in the middle of a git merge and of a record), `test_screens_fleet.py` (`-m fleet`: random edits
on screens that are behind, and three faults planted in the code, which it finds),
`test_mixed_fleet.py` (`-m fleet`: 1.4.6 on the folder a save left behind).

**Solo projects (Q-A6).** Nobody shares them, so they have no chip and no Share. The
autosave writes the open layout when the content changed **or** a gesture changed
this bench's arrangement since the last write. Device activity alone writes nothing,
and identical bytes are not written again; 1.4.2 wrote on every autosave. The write
holds this bench's arrangement as `arrangement` (stamped, so it is an ordinary key
if the project is shared later), the live blobs, and this bench's
devices and window, so File ▸ Open can still use a layout as a device set (Q-A3),
and the layout carries its arrangement into the shared project. A missing
file of the open layout is written again at the next such write.

**This bench's arrangement records** live in a per-machine store, one file per
project: `<app data dir>/arrangements/<project id>.json`. The app data dir
(`_app_dir()`) is where the registry and `hub_cache` live. The store is outside every
project folder, so no git sees it, and no older version writes it. Two other places
were rejected:
- **`working.json`.** 1.4.2 rebuilds `working.json` from scratch at every autosave
  (`_session_data`, app.py:5069-5082). A rollback would wipe the local arrangements
  of every layout that is not open, the Undo, and this machine's knowledge of the
  shared trees, and `working.json`'s blob holds only the open layout.
- **A file in the project folder.** Older versions rewrite the managed `.gitignore`
  block with their own list (`projectgit._with_managed_block`, `_IGNORE_PATTERNS`),
  so a 1.4.2 bench would commit and push it.

```json
{"format": 1,
 "working_sig": "<sha256 of the dock.workspace blob 1.4.3 last wrote into working.json>",
 "layouts": {
  "Main":     {"shared": {…tree…}, "from": "key",
               "shared_by": "LABOR-1", "shared_at": "2026-12-16T14:03:12Z",
               "blobs": {"workspace": "<b64>", "groups": {"group-7": "<b64>"}},
               "kinds": {"chart-2": "chart", "group-7": "group", …},
               "local": {…tree…}, "local_base": "<signature of the shared tree it was made against>",
               "before": {"tree": {…tree…}, "why": "reset"},
               "view": {"chart-3": {"kind": "chart",
                                    "state": {"y": [-9.2, -5.8], "logy": true}}},
               "order": {"bars-11": {"kind": "bars",
                                     "keys": ["ui/slider-13", "ui/slider-12"]}}},
  "Bake-out": {"shared": {…tree…}, "from": "blob", "kinds": {…}, "local": null,
               "front": {"numeric-4": "gauge-5"}, "missing_since": "2026-12-20"}}}
```

- **`shared`** is the layout's shared arrangement as this machine knows it. It is
  pinned: it changes only at an open that finds a newer key (rule 1 below), at a
  Share or a new layout made here, and, in a solo project, at each gesture. An
  arrival while the layout is open, and a content write, leave it alone, so it is
  always the tree on screen while `local` is null.
- **`from`** says where it came from: `key` (a layout file's `arrangement`, or a
  Share or new layout made here), `blob` (decoded from a file written before 1.4.3,
  or this bench's own blob at the migration), or `none` (nothing to decode).
- **`shared_by`, `shared_at`, `blobs`** come with `from: key`: the key's stamp, and
  the Legacy blobs that were written with it.
- **`kinds`** maps each panel of the layout, as this bench last saw it, to its
  panel kind (rule 2).
- **`own`** (14b) marks a `shared` tree that is this bench's own arrangement,
  pinned at the upgrade; a Share that replaces it keeps it as `before`.
- **`written`** (14b, solo projects only) is the arrangement the layout file holds
  as this bench last wrote or loaded it; the autosave compares with it.
- **`local`** is this bench's own arrangement of the layout; `null` means it follows
  the shared one. **`local_base`** is the signature of the shared tree that `local`
  was made against.
- **`before`** holds a tree this bench may want back: one a Reset discarded
  (`why: reset`), or one a newer Share replaced at an open (`why: replaced`, Q-A1).
  It is kept, across restarts, until the next gesture or the next Reset.
- **`front`** records which tab is in front, per tab stack (keyed by the stack's
  first panel), while `local` is null.
- **`view`** is PR 15's per-machine view state (Y zoom, colour levels; Q-A4), and
  **`order`** this bench's last channel order of each panel whose order it knows
  (§8.5.9), each with the panel's kind.
- **`missing_since`** is set when the layout is no longer in the project. The entry
  is dropped 30 days later, so a layout that comes back finds it again (a record
  that did not list it for a while, then `_layouts_to_keep`'s keep).
- **Renames.** A rename made here moves the entry. A colleague's rename is found by
  content (`_reopen_after_delete`, §8.5.5), and the entry moves to the matched name
  when that name has none.
- **Writing.** The store is written with the `working.json` autosave (the same
  debounce, atomic: `.tmp`, then replace). An unreadable store is set aside as
  `<id>.json.corrupt-<UTC time>` and started afresh; the migration below then runs
  again from `working.json`.

`working.json` keeps its 1.4.2 keys, and gains `panel_order` (PR 15), which a
rollback drops without harm. Its `dock.workspace` and group blobs are still written
from the live dashboard, so a rollback shows this bench's arrangement of the open
layout.

**The shared arrangement of a layout** is `core.arrangement.effective_shared`. It
runs at each open and takes the first rule that applies:
1. **The file has a valid format-1 `arrangement`.** It is adopted and pinned, with
   its stamp and blobs, unless this machine's record holds one from a key with a
   later stamp. In that case the record's is kept: an older bench, or a restored
   older copy, put the earlier tree there, and this bench's next content write
   restores the later one.
2. **This machine has a record for the layout, and the record still fits the
   file.** It fits when at least half of the panels this bench last saw in the
   layout are still in the file, each with the same kind (the record's `kinds`,
   refreshed at each open and at each `working.json` write while the layout is open
   here; 14b, §8.5.15). Its `shared` is used, whatever its source. A file
   without a key, or with a key of a later format or an invalid one, changes
   nothing on this screen. In particular, a blob that a 1.4.2 bench rewrote is never
   decoded again.
3. **No record (the first open of this layout on this bench), or a record that no
   longer fits** (the layout was deleted and re-created under the same name by an
   older bench). The tree decoded from the file's `dock.workspace` and group blobs,
   pruned to the layout's panels, is pinned at once (`from: blob`).
4. **Nothing to decode.** Place extras positions every panel (1.4.2's side-by-side
   default), pinned as `from: none`.

Rules 2 and 3 replace an earlier draft's "decode the file's blob at every open". With
it, every upgraded bench followed whichever arrangement the last 1.4.2 bench had
written into the file, and bug b makes that a random one. A review probe on the real
files of the two-bench run showed the author's bench jump to a fresh bench's
side-by-side default at its next open.

**What an open shows** is `local` when there is one, else the shared arrangement,
with one exception (Q-A1):
- **When the shared arrangement's signature differs from `local_base`** and the
  shared arrangement came from a key, someone Shared since this bench's arrangement
  was made. The newer shared one is shown.
  This bench's arrangement moves to `before` (`why: replaced`), and the status bar
  says: "Opened “Main” with the arrangement LABOR-1 shared on 16 Dec. Yours is kept:
  View ▸ Arrangement ▸ Back to my arrangement."
- **Back to my arrangement** makes it `local` again, with `local_base` set to the
  current shared signature, so it is not replaced again until the next Share.
- **A shared arrangement re-derived without a key** (rules 3 and 4: a record that
  no longer fits) is no Share: `local` stays, made against the new one, unless it no
  longer fits the layout's panels either (a layout re-created under the same name);
  then it is kept as `before` (`why: file changed`) and the file's is shown (14b).

**Migration (no-wipe).**
- **The upgrade rewrites no shared file.** A file gains the key when someone Shares,
  when a new layout is created, or when a 1.4.3 bench restores a key an older bench
  dropped (§8.5.9). Git history and the F1 bundle keep every earlier version.
- **The first 1.4.3 open of a project that has a `working.json` changes nothing on
  screen, and lights no chip.**
  - For the active layout (the one `working.json` holds), `shared` is pinned to the
    tree decoded from `working.json`'s own blobs, which is this bench's
    arrangement, with `from: blob`. `local` is null.
  - The exception (14b): when the layout file already has a key at that first open
    (a layout made on 1.4.3, or Shared, before this bench upgraded), the key is
    adopted (rule 1) and this bench's own goes to `before` (`why: replaced`), with
    Q-A1's status line.
  - There was no deliberate shared arrangement before 1.4.3, so nothing is lost.
    Each bench keeps what it showed in 1.4.2, and the first real Share reaches every
    1.4.3 bench at its next open. This bench's own tree is pinned with `own`, and
    the Share that replaces it keeps it as `before` (`why: replaced`) with Q-A1's
    status line, so it stays one click away like a `local` (14b).
  - The other layouts get their record at their first open (rule 3). That shows
    what 1.4.2's File ▸ Open showed.
  - An earlier draft took the file's blob as the shared tree and this bench's as
    `local`. Which bench then had a chip, and which one silently lost its
    arrangement to the first Share, depended on who had autosaved last. Its chip
    hint, "Share stores yours", invited a bench to publish a 1.4.2 default nobody
    had chosen.
- **Share is available before anyone has shared.** While a layout's shared
  arrangement is not from a key, View ▸ Arrangement ▸ Share arrangement is enabled
  with the tooltip "Store this arrangement of “Main” for everyone. It has none saved
  for every screen size yet." No chip and no prompt invite it (Q-A9).
- **The blob decoder.** It reads Qt's state format, which is private but has not
  changed in years (QMainWindowLayout version marker 0xFF, dock state 0xFD, the
  sequence, tab and widget markers 0xFC, 0xFA, 0xFB).
  - Decoding gives the same tree as capturing the live widgets (0.00 point). A panel
    added to a group behind a tab does not trip it (checked in review).
  - It is guarded: an exception, an unknown marker or an inconsistent count gives no
    tree. In that case 1.4.2's path runs once (the blob is restored, the group blobs
    as in §8.5.7), and the tree is captured after the first synchronous pass. This
    is the one capture not caused by a gesture.
- **Old damage stays.** A blob saved while clamped (4.31 points in the test), or
  saved after bug a evened a group split, cannot be recovered from its bytes.
- **A copy before the first write.** Before 1.4.3 first writes a project's
  `working.json`, it copies the file once to
  `<data root>/pre-1.4.3/<project id>-working.json`, next to the F1 bundles and
  outside the project, so no git sees it. Shared files need no copy, because 1.4.3
  only adds top-level keys to them, and git keeps their history.
- **Rollback to 1.4.2.** 1.4.2 restores `working.json`'s blobs, so it shows this
  bench's arrangement of the open layout, with 1.4.2's restore flaws. It ignores
  `arrangement`, `panel_order` and the store, and drops both keys on its next write
  of each file (§8.5.9). The store is untouched.
- **Upgrading again.** The store is still there. When `working.json`'s
  `dock.workspace` no longer matches `working_sig`, an older version wrote it since.
  The decoded tree of the active layout then becomes `local` if it differs from the
  shared one by more than the chip's tolerance, with `local_base` set to the current
  shared signature; otherwise `local` stays null. Every other record is as 1.4.3
  left it.
- **14a without 14b.** The migration runs per field, not per store. An entry with
  `local` but no `shared` (written by 14a alone) gets `shared` pinned to that tree
  and `local` null, which changes nothing on screen.

#### 8.5.5 Behaviour per path

"Local, else shared" means: this bench's `local` arrangement of that layout when it
has one, otherwise the shared arrangement (§8.5.4); a newer Share than `local_base`
replaces `local` at the open, which stays one click away (Q-A1). Everything about
content is as in §8.2 (1.4.2). The table is for projects with colleagues; a solo
project shows its file's arrangement and keeps 1.4.2's window and devices.

| Path (entry point) | Content | Arrangement shown | Window | Devices |
|---|---|---|---|---|
| Startup, hub project with a `working.json` (`_restore_working_session(geometry=True)`) | `reopen_choice`, unchanged | local, else shared | `working.json` | `working.json` |
| Project switch, project with a `working.json` (also the pending hub landing, `_land_elsewhere`, API `project.switch`) | `reopen_choice`, unchanged | local, else shared | kept | `working.json` |
| Fresh open: startup or switch with no `working.json` (`_open_first_layout`) | the file | shared (the file's key, else its blob, pinned) | kept | none requested |
| Reopen `same`, `unchanged`, `changed here` | the session | local, else shared | as 1.4.2 | as 1.4.2 |
| Reopen `shared unreadable` | the session | local, else this machine's `shared`, else the session's blob | as 1.4.2 | as 1.4.2 |
| Reopen `changed elsewhere`, `both changed`, `no base`, `working unreadable` (`_show_shared_layout`; kept-aside copies as 1.4.2) | the file | local, else shared: one tree. 1.4.2 mixed `working.json`'s workspace blob with the file's group blobs | as 1.4.2 | as 1.4.2 |
| Unbound session left by 1.4.1 (`_bind_shared_layout`) | the session | this bench's arrangement, decoded from the session. Bound to an existing layout: that becomes `local` if it differs from the shared one. A new "Working layout <host>": it becomes the file's shared arrangement | as 1.4.2 | as 1.4.2 |
| Bound layout gone (`_reopen_after_delete`), matched by content (a colleague's rename) | as 1.4.2 | the old name's record moves to the matched name when that name has none; then local, else shared. With no record at all, the session's blob becomes `local`, which is what 1.4.2 showed. The notice says "showing “Main2”, which holds the same dashboard, with this bench's arrangement" | as 1.4.2 | as 1.4.2 |
| Bound layout gone, no match | as 1.4.2 | the layout shown next: local, else shared (1.4.2 put the old layout's blob over it). The old record gets `missing_since` | as 1.4.2 | as 1.4.2 |
| `working.json` unreadable (`_open_unreadable_session`) | the file | shared | kept | none requested |
| The 1.4.2 catch-up within 120 s of an open (`_catch_up_open`, `_finish_open_on_delivery`) | as 1.4.2 | as at the open, with the file that arrived (a rename moves the record as above). Two more guards: an arrived key is adopted only when its `shared_at` is not later than the open, and only when no arrangement gesture was made since the open (the gesture is this bench's own then, and the content is still shown inside it); a later Share waits for the next open | kept | not requested |
| File ▸ Open Layout and the navigator's Open, for a file in `layouts/` (`_open_layout`) | the file | local, else shared | **kept** (1.4.2 took the file's; Q-A3) | **not requested** (1.4.2 requested the file's; Q-A3) |
| *Open again* on the open layout's row (`_open_from_navigator`, 1.5.0) | the file | as above | kept, in solo projects too | not requested, in solo projects too |
| File ▸ Open of a file outside `layouts/` (a kept-aside copy), then bound by content | that file | that file's own blob; it becomes `local` of the layout it binds to | that file's, as 1.4.2 | that file's, as 1.4.2 |
| File ▸ Add Layout… (the app's only "save as"; `save_session` has no callers), Save arrangement as new layout (§8.5.6) | live | the arrangement on screen becomes the new layout's shared arrangement | kept | – |
| Delete the open layout (`_navigator_edit`) | as 1.4.2 | the next layout: local, else shared | kept | already active |
| Rename or duplicate a layout | bytes kept | rename: this bench's record moves with it; duplicate: the copy starts from the file's shared arrangement | kept | – |
| Share a project (`_layout_for_share`, `_write_layout_file`) | as 1.4.2 | the new shared file gets this bench's arrangement of it as its shared arrangement | – | – |

Notes:
- **Where a window or devices still come from.** In a project with colleagues,
  1.4.3 takes a window geometry, outer dock state or device list only from this
  bench's own `working.json` (startup) and from a session file opened from outside
  `layouts/`. Both are 1.4.2's intent. It never takes them from a layout in
  `layouts/`. A solo project's File ▸ Open still takes them from the file (Q-A3).
- **When the arrangement is applied.** After the content import and after
  `restoreGeometry` and `restoreState(window)` (and, since 2026-12-18, the fit of
  the window onto its screen, §14), by the synchronous first pass of
  §8.5.3, before updates are re-enabled or the window is first shown.
  `_open_session_data` no longer calls `workspace.restoreState` when a tree exists,
  and group blobs are no longer applied inside the import (§8.5.7).
- **`_open_layout` runs the pending autosave first,** as `_switch_project` does. An
  edit or gesture made within the 1.5 s debounce then reaches the layout it was made
  in. 1.4.2 drops it; this was read in the code, not measured.
- **`_slim_bottom_dock` runs only when no window state was restored** (a fresh
  start). A Player/Log strip the user dragged taller then survives a restart (the
  probe). The strip is window chrome (Mine) and is not in the tree.
- **The arrangement news line.** When an open shows a shared arrangement different
  from the one this machine last showed, the status bar says: "Opened “Main” with
  the arrangement LABOR-1 shared on 16 Dec 2026." When it replaced this bench's
  own, it adds: "Yours is kept: View ▸ Arrangement ▸ Back to my arrangement."

#### 8.5.6 Local and shared: the chip and the three actions

**When the arrangement differs.** `core.arrangement.diff` compares two intended
arrangements after fitting both to the current content: pruned, with extras placed
by the same rule. They differ when:
- the structure differs: the set of leaves under a split, a split's direction, or
  the area a panel is in;
- the order of tabs in a stack differs;
- any split or area size is more than 0.5 point apart;
- a legend is more than 0.5 point of its plot away (PR 15).

The front tab is ignored. The comparison never uses measured sizes: a clamped cell
measures about 20 points off without anything having changed. A gesture whose
result lands within the tolerance of the shared arrangement sets `local` to null,
and the chip goes out.

**The chip.** A permanent status-bar widget, beside the sync and tag-lock chips. It
is hidden while the dashboard shows the shared arrangement as this machine knows it.
It has three states:
- **"Arrangement changed here"**: `local` is set. Tooltip: "This bench's panel
  arrangement of “Main” differs from the shared one. Only this bench sees it."
- **"Arrangement changed here · newer shared one"**: `local` is set, and a newer
  shared arrangement arrived while the layout is open. The tooltip names
  `shared_by` and `shared_at`.
- **"Shared arrangement updated"**: `local` is null, and a newer shared arrangement
  arrived while the layout is open. Tooltip: "LABOR-1 shared a new arrangement of
  “Main” on 16 Dec. It shows the next time you open “Main”."

**The menu.** Clicking the chip opens:
- **Share arrangement**: "Colleagues on ferroDAC 1.4.3 or newer see it the next
  time they open “Main”." (not in the third state);
- **Save arrangement as new layout…**: "Adds a layout everyone can open. Nobody's
  dashboard changes; this window switches to the new layout." (not in the third
  state);
- **Reset to the shared arrangement** (this bench only), or in the third state
  **Show the shared arrangement now** (this bench only).

Showing a newer arrangement on the user's click keeps decision 4: nothing is applied
unless the user opens the layout or asks.

**Other places.** The same entries, plus **Undo reset** or **Back to my
arrangement** (whichever `before` holds), are always in View ▸ Arrangement (an
entry that does not apply is disabled, and its tooltip says why) and in the
navigator's context menu for the open layout.

**Full screen.** The status bar is hidden there, so a pill like the refusal pill
(`_fs_note`) shows "Arrangement changed here (this bench only)" for 4 s after the
gesture that made it differ. The chip is back when full screen ends.

**The first time.** The first gesture that lights the chip also shows a status-bar
message once: "Arrangement changed on this bench only. Share arrangement shows it to
colleagues on ferroDAC 1.4.3 or newer at their next open."

**Share arrangement.**
1. **When it is refused.** Share is refused, with the reason, when no shared layout
   is bound, when the file cannot be read, or when the dashboard did not load the
   bound file. The last is one of §8.2's error paths (`_loaded_from`), where the
   session is on screen but never written to the file.
2. **When it asks first.**
   - The file holds a newer shared arrangement than the one on this screen is
     based on: a valid key with a later stamp than this machine's pinned `shared`
     (someone Shared while this layout was open; the chip's second state). The
     question: "LABOR-1 shared a newer arrangement of “Main” on 16 Dec. Replace it
     for everyone with yours?" with [Show theirs] [Replace] [Cancel]. Show theirs
     is Reset.
   - The file's key needs a newer ferroDAC, or is invalid (§8.5.3): "“Main” has an
     arrangement this version cannot read. Replace it for everyone?"
3. **Content goes first.** The pending autosave runs, so content goes out under its
   own rules.
4. **The write.** A dedicated writer reads the bound file and writes:
   - `arrangement`: this bench's arrangement fitted to the live panels, with
     `shared_by` and the Lamport stamp (§8.5.3);
   - `dock.workspace` and each group's `state["dock"]`: the live blobs.

   Everything else stays as it is in the file. That includes a colleague's newer
   content that arrived in the file while this dashboard still shows an older one.
   The writer does not go through `_write_session`, so `_layout_on_disk`,
   `_layout_baseline` and `_layout_wrote` keep their values. Through
   `_write_session`, `_layout_on_disk` would take the colleague's content and the
   next reopen would read "unchanged" and keep the stale dashboard; this bench's
   next edit would then publish over the colleague's (bug #20).
5. **Publish and commit.** `_republish_active_if_hub` publishes; offline, the record
   goes up at the next connect like any offline edit. A commit "Layout arrangement:
   <name>" follows (§8.2's boundary commit). In a project with a git remote, the
   commit is what shares it.
6. **This bench.** In the store, `shared` becomes the tree (`from: key`, with its
   stamp and blobs) and `local` becomes null. The chip goes out, and the status bar
   says: "Arrangement of “Main” shared. Colleagues on ferroDAC 1.4.3 or newer see it
   the next time they open it."
7. **One retry.** The hub drops a publish whose version equals the one it holds
   ("idempotent same-version upsert", server/hub/core.py:707-709), and the client
   never sees that. The colleague's record then replaces the sharer's file, and the
   next sync commits it. So, once per Share: when the next record for that layout
   that arrives within 10 minutes lacks this Share (no key, or an older one), the
   Share's write and publish run once more. Never more than once, so there is no
   ping-pong with older benches, which drop the key. (As built, §8.5.16: a later
   Share in the file ends the watch, so the retry never puts an older Share back.)

Share changes no content. `canonical_layout` stays the same, so nothing reacts:
not any bench's `shared_layout_base` note, `reopen_choice`, kept-aside copies, the
bind, or the record's keep rules.

**When a colleague publishes content at the same time.**
- **A 1.4.3 colleague.** Their content write keeps the arrangement that is in their
  copy of the file (read-modify-write). The Share therefore survives every content
  publish made after the Share reached that bench's file.
- **A real race.** A record published in between, within the propagation delay,
  wins the whole file by the hub's version order, as every 1.4.x publish does. Git
  merges the two files when their hunks do not touch (the arrangement is its own
  block at the end) and otherwise keeps one side whole. The retry (step 7) puts the
  Share back.
- **Recovery beyond that.** The overwritten Share is still in git history, and the
  sharing bench still knows it with a later stamp. Rule 1 keeps it as that bench's
  shared arrangement, and that bench's next content publish restores it.
- **Two Shares.** The later stamp wins on every bench, whichever version of the file
  a bench holds. Because the stamp is Lamport-style (§8.5.3), a Share always beats
  every arrangement its bench had seen, whatever the bench clocks say. Only two
  Shares made without either bench having seen the other's are ordered by the
  clocks.
- **So, per part:** the content follows 1.4.2 (the latest record, or git's merge,
  wins), and the arrangement goes to the latest Share.

**Save arrangement as new layout…** (Q-A2; as built, §8.5.16: the default is
"<layout>_<bench>", because a layout's name is its file name; a name that differs
from an existing one only in upper and lower case is refused too; it is not offered
in a solo project; an action goes on after its dialog only while the same layout is
open)
1. **Name.** A dialog asks for the name. The default is "<layout> (<bench label>)",
   made unique with `unique_layout_name`. An existing name is refused: this action
   never replaces a layout. The dialog says: "“Main (LABOR-1)” starts as a copy of
   “Main” with this arrangement. Everyone can open it; nobody's dashboard changes.
   This window switches to “Main (LABOR-1)”: panels and settings you change from now
   on go into it, not into “Main”."
2. **Content first.** The pending autosave runs.
3. **The new file.** `layouts/<new>.json` gets the live content, the arrangement on
   screen as its `arrangement` (stamped), the live blobs, and `"devices": []`.
4. **Bind.** The dashboard is bound to the new layout, as File ▸ Add Layout does:
   `_active_layout_path`, the baseline, `_layout_on_disk`, and `_layout_wrote =
   True`. Then publish, and commit "Layout: <new> (arrangement of <old>)".
5. **The original layout.** Its file is not touched. Only after the new file is
   written and bound does its `local` on this bench become null (that arrangement is
   now saved in the new layout); a failed write leaves everything as it was.
   Opening the original again shows its shared arrangement.
6. **After saving.** The status bar says: "Now working in “Main (LABOR-1)”. “Main”
   is unchanged for everyone." The window title shows the open layout from 14c on
   ("ferroDAC — <project> — <layout>", `_update_project_title`), so a fork stays
   visible.

File ▸ Add Layout… is the same operation with its own name dialog, which keeps its
existing "Replace?" question.

**Reset to the shared arrangement.**
- `before` takes `local` (`why: reset`), `local` becomes null, and the shared
  arrangement is applied (a rebuild, then the Keeper). Reset first reads the file's
  key as an open does (rule 1), so it shows the newest shared arrangement, also one
  that arrived while the layout was open. Show the shared arrangement now is the
  same with `local` already null.
- Only the store and `working.json` are written; nothing shared changes.
- View ▸ Arrangement ▸ Undo reset brings `before` back. It is kept across restarts
  until the next gesture or the next Reset (§8.5.4).
- The status bar says: "Arrangement reset to the shared one (this bench only). View
  ▸ Arrangement ▸ Undo reset brings yours back."

**Only at the next open.**
- **On arrival.** A shared arrangement that arrives by record or git while the layout
  is open is not applied; the arrival only writes the file. The chip takes its
  second or third state, and the status bar says once: "LABOR-1 shared a new
  arrangement of “Main”. It shows the next time you open it."
- **When it is shown.** At the next open of that layout on that bench: startup, a
  project switch, File ▸ Open, or the 1.4.2 catch-up. The catch-up counts as part of
  the open: it runs only within 120 s of the open, only while the content is
  unchanged since, only if there was no arrangement gesture since, and only for a
  Share stamped no later than the open (§8.5.5).
- **With a local arrangement**, the newer shared one replaces it at that open, and
  this bench's stays one click away (§8.5.4, Q-A1).

**Local API.** Four verbs, with the same refusals and texts as the menu (as built,
§8.5.16: and refused while the project sync runs, where the menu waits). Their
descriptions carry the menu's reach text, so an assistant driving the API is told
which ones reach other benches:
- `layout.arrangement` (query): the shared and the shown tree, `differs`,
  `shared_by`, `shared_at`;
- `layout.share_arrangement`: "Reaches every bench of the project on ferroDAC 1.4.3
  or newer at its next open of the layout.";
- `layout.save_arrangement_as {name}`: "Adds a layout every bench sees; nobody's
  dashboard changes; this window switches to it.";
- `layout.reset_arrangement`: "This bench only."

They keep the default `control` scope, like the content verbs (`layout.rename_panel`
reaches every bench at once and is `control` too).

**Which projects have a chip** (Q-A6). Projects with colleagues (§8.5.2) follow this
section. A solo project has no chip and no Share (as built: and no Reset or Save
arrangement as new layout, §8.5.16), and its layouts store the arrangement directly
(§8.5.4).

#### 8.5.7 The two bugs

**(a) A group box's inner split is lost at every restart, on its own bench.**
- **Cause.** `Dashboard._import_layout_inner` applies each group's blob
  (`GroupPanel.set_state` → `self.area.restoreState`, workspace.py:1274-1280) inside
  the import. At that point the group's area is 100x30 and hidden. Qt fits the saved
  sizes into that space, the minimum sizes clamp, and the split comes back even:
  25/75 becomes 50/50, 25.07 points at every restart.
- **Spread.** Nothing re-applies the blob at the final size. The next autosave
  stores the even split in `working.json` and, through bug b's path, in the shared
  file. Every import path has the bug.
- **Fix.** The import no longer applies group blobs itself. It holds them, and by
  default applies them from `QTimer.singleShot(0, …)` after the import, so every
  caller gets the fix, tests and future import paths included. The app claims them
  first, synchronously, through `Dashboard.take_pending_group_states()`, which
  empties the list so the timer finds nothing:
  - **The tree path:** the app applies the arrangement tree in the open's first
    synchronous pass (§8.5.3: groups after the workspace, each with its Keeper).
  - **The fallback, when no tree can be made** (the decoder failed, §8.5.4): the
    app applies the held blobs after the outer `restoreState`, `restoreGeometry`
    and the window's `restoreState`, once the main window's and the workspace's
    layouts are activated, and before updates are re-enabled. Measured: the group's
    inner area is then 357x312 (its final size), and three restarts gave 0.00
    points. A timer there would paint one frame with the group unarranged.
  - The probe `test_group_inner_split_survives_a_layout_round_trip` runs at
    Dashboard level (`import_layout`, then `area.restoreState`) and passes
    pixel-exact through the default deferral; with a hand-over to the app alone it
    would stay failing. On its own the blob fix covers a restart at the same size;
    the tree covers other sizes too.
  - As built (§8.5.14), the fallback restores the window's geometry and state
    before the workspace blob too, so the outer blob is also applied at the final
    size.

**(b) A fresh bench writes its default arrangement over the author's.**
1. `_open_first_layout` handles fresh opens: startup, project switch, or an
   unreadable session. It imports only the layout's panels and binds the file.
2. The import's `ports_changed` schedules an autosave.
3. `_autosave_named_layout` finds a hub layout whose content is unchanged and which
   `_named_layout_is_ours` accepts (the same content, or unchanged since this
   dashboard loaded it: `_layout_on_disk`). It rewrites the file (app.py:5752) with
   this bench's side-by-side default `dock.workspace`, its window, its devices and
   its group blobs, which are tiny because of bug a. It does not publish.
4. Git commits and pushes the file, and the bench's next content edit publishes it
   (app.py:5759 → 5716).
5. This repeats at every autosave on every bench that has the layout open. Device
   activity counts too: `_rebuild_device_ports` ends in `_emit_ports`. Each bench
   writes its own pixels, so the file flips between benches.

1.4.1 behaves the same, 1.4.0 also publishes every time, and git-remote clones write
on every autosave through the function's tail.

**Fix:**
1. **No write without a content change** in a project with colleagues: the function
   returns `False` when the content key equals the baseline, which replaces the
   hub-only branch and gates the tail for git-remote projects (§8.5.4). Deleting the
   branch alone would make hub layouts fall through to the tail and publish without
   an edit.
2. **Every named-layout write is the read-modify-write** of §8.5.4, which never
   carries this bench's arrangement, window or devices into the file of a project
   with colleagues, and is never built from `_session_data()`.
3. **A fresh open shows the shared arrangement** (§8.5.5), so nothing on screen
   needs "correcting".
4. **A solo project** writes only after a content change or a gesture.

The probes `test_first_open_of_a_shared_layout_does_not_rewrite_its_arrangement` and
`test_device_activity_does_not_rewrite_an_unedited_named_layout` use local projects
(`track()`, `_project_mgr.active`), so they pass through rule 4. Bug b lives in
projects with colleagues, so 14b adds a hub variant and a git-remote variant of
each (§8.5.11).

#### 8.5.8 With the 1.4.2 binding rules (§8.2)

- **Content comparisons are blind to the arrangement and the order.**
  `canonical_layout` stays as it is, because the hub uses it. `arrangement` and
  `panel_order` sit outside `layout` and a group's blob is stripped, so no content
  comparison sees any of them: not `reopen_choice`, `_named_layout_is_ours`,
  `_bind_shared_layout`'s match, `_layout_with_content`, `_keep_working_aside`'s
  dedupe, `_layouts_to_keep` or `_same_layout`. An arrangement difference therefore
  never:
  - produces a `changed elsewhere`, `both changed` or `no base` case;
  - keeps a copy aside;
  - creates a "Working layout <host>";
  - counts as an edit for the autosave or the publish.
- **The content note is untouched.** Arrangement events do not change
  `shared_layout_base`. A Share does not set `wrote`, and leaves `_layout_on_disk`
  and `_layout_baseline` alone (§8.5.6).
  - The arrangement has its own per-machine base, `local_base`, in the store
    (§8.5.4).
  - 1.4.2's `read_base` ignores keys it does not know.
- **The arrangement is decided separately from the content.** The decision runs
  beside `reopen_choice` and does not depend on it. Whichever content a reopen shows
  (the session's or the shared file's), the arrangement is `local` when there is
  one, otherwise the shared one, with Q-A1's exception.
- **Notices stay content-only.** `_show_shared_layout`'s check "the same once
  imported: no news" and its notices look at content only. An arrangement arrival
  has its own status line (§8.5.5, §8.5.6) and never produces a kept-aside notice.
- **The hub glue's raw comparisons stay.** `record_changes`, `record_news` and
  `offline_loss` in `core/projects.py` (in the hub's import closure) are unchanged.
  - A Share is a publish, so a record that carries one is news.
  - An offline Share that the hub's newer record replaces is named ("layout “X”")
    and kept in the project history like any offline edit. The sharing bench's
    later stamp then restores it with that bench's next content publish (§8.5.6).
- **The catch-up is part of the open.** `_finish_open_on_delivery` and
  `_catch_up_open` apply an arrived shared arrangement as a reopen would, with two
  more guards (§8.5.5). The `working.json` write they make before reopening is
  joined by a write of the store.
- **A colleague's rename keeps this bench's arrangement.** `_reopen_after_delete`
  binds by content, as in 1.4.2, and moves the record with it (§8.5.5). In 1.4.2
  the same path restored the session's blob; dropping the old name's record would
  have lost this bench's arrangement to someone else's rename.

#### 8.5.9 Mixed fleet

1.4.2 and older benches will keep reading and writing these files for a while.

**What a 1.4.2 or 1.4.1 bench does with a 1.4.3 file:**
1. **Reading.** It ignores `arrangement` and `panel_order`: it reads only `layout`,
   `devices` and `dock.*`, and never checks `version`.
   - A fresh open shows its side-by-side default, as in 1.4.2.
   - With its own session, it shows its own arrangement.
   - File ▸ Open Layout applies `dock.workspace`, the Legacy copy of the shared
     arrangement. For a file 1.4.3 created, it keeps its own window and requests no
     devices (the file has no `geometry`, and `"devices": []`).
   - Bars, readouts and legends come up in routing order.
2. **Writing.** Every autosave rebuilds the whole file (`_session_data`). That
   drops `arrangement` and `panel_order` and writes its own `dock.workspace`,
   window, devices and group blobs. This happens at once on a fresh open (bug b) and
   at each later autosave, and git pushes the result. A content edit also publishes
   it. It also drops unknown keys inside `layout` (§8.5.2), which is why 1.4.3 adds
   none there.
3. **No false notices.** Both keys are outside `layout`, so 1.4.1 and 1.4.2 content
   comparisons do not see them appear or vanish, and neither do 1.4.3's.

**A 1.4.0 bench** behaves the same, and publishes the file without the keys at every
autosave, so within about 1.5 s of opening the layout.

**What a 1.4.3 bench does with a file an older bench wrote:**
1. **The key is missing.** It shows the shared arrangement it has pinned (rule 2),
   whatever its source. The older bench's write changes nothing on this screen,
   on an upgraded bench as on a fresh one. Only a bench that has never opened the
   layout decodes the file's blob (rule 3), once.
2. **It restores the key.** Its next content publish writes back the tree it pinned
   from a key, with its original `shared_by`, `shared_at` and blobs (§8.5.4). This
   is restoring, not sharing: no chip, and no extra publish, because it rides on a
   content publish that 1.4.2's rules make anyway. It never writes a tree decoded
   from a blob, and never this bench's local tree.
3. **Old blobs are ignored** once a layout has a record on this bench.
4. **The order is kept.** `panel_order` is gone from the file, but nothing compares
   it, so no notice and no kept-aside copy follow. On import, a panel with no entry
   keeps this bench's last order for the same panel id and kind (as built: its
   arrangement store's record of the layout, which every `working.json` write
   brings up to date, else `working.json`'s; §8.5.17), fitted to its current
   routes; a panel this bench never knew an order for comes up in routing order and
   gets **no** entry, so this bench's next content write does not spread a routing
   order as if it were someone's choice. Entries this bench knows come back with
   that write. (As built: a file entry still equal to the one this bench last read
   from the file or wrote into it gives way to this bench's own order, which may be
   newer, since a re-route waits for a content write; one that differs is a
   colleague's newer order and wins, §8.5.17.)
5. **Competing restores.** When two 1.4.3 benches know different shared trees, the
   later stamp wins on both (rule 1), so restores converge on the newest Share.
6. **Keys from later versions.** A key of a later format, or an invalid one, is kept
   unchanged by every 1.4.3 write (§8.5.3). Unknown keys inside `layout` (a known
   panel's `state`, `layout` itself) are kept by 1.4.3's export from 14b on, and
   unknown top-level keys by its read-modify-write. 1.4.3 is therefore not the
   bench that strips a later version's data. (As built: a `panel_order` that is not
   an object stays as found, and keys of one that name no panel of the file's
   layout are kept beside this bench's entries, §8.5.17.)

**The cost of a mixed fleet** is now small and visible:
- Until someone Shares a layout, every bench shows the arrangement it showed in
  1.4.2, and a bench that has never opened the layout shows the file's blob, which
  is what 1.4.2's File ▸ Open showed.
- Once a layout has a key, a 1.4.3 bench whose copy of the file lost it to an older
  bench before this bench saw it keeps its pinned arrangement (or, never having
  opened the layout, decodes the blob once) until a 1.4.3 content publish or Share
  puts the key back in its copy. Recovering the key from the file's git history was
  considered and left out: it would put a git query on the open path for a
  transition that ends with the upgrade.
- 1.4.2 benches never show a Share. The Share texts say "colleagues on ferroDAC
  1.4.3 or newer", and the release notes say so too.

**Alternation (the test).** One file is written by turns by a 1.4.2 bench (any
autosave) and a 1.4.3 bench (content edits). The 1.4.3 bench is run both as an
upgraded bench (with a `working.json` from 1.4.2) and as a fresh one:
- the 1.4.3 bench's arrangement on screen never changes;
- the key is back after each 1.4.3 content write, with blobs that match it;
- bar, readout and legend order on the 1.4.3 bench never change;
- neither side keeps a copy aside or shows a notice.

**One bench rolled back and upgraded again:** see §8.5.4. Older versions rewrite
`working.json` whole, but the store is outside their reach; `working_sig` tells
1.4.3 that an older version arranged the open layout meanwhile.

**What a 1.4.3 bench never does to older benches:**
- it never removes `devices`, `dock.geometry` or `dock.window` from a shared file,
  and never writes them when it updates one in a project with colleagues;
- whenever it writes the key (Share, a new layout, a restore), it writes the
  matching Legacy blobs, so `dock.workspace` and the group blobs hold the shared
  arrangement at the sharer's size. A content write that has no key to restore
  leaves the file's blobs as they are, so they may then hold an older bench's
  arrangement, as in 1.4.2;
- it keeps `version` at 1.

#### 8.5.10 Visibility: what affects others (#23-lite)

In 1.4.3:
- **The chip** shows at all times whether this bench's arrangement is its own or
  the shared one, and when a newer shared one is waiting.
- **The three actions say whom they reach.**
  - Share reaches "colleagues on ferroDAC 1.4.3 or newer, at their next open".
  - Save as new layout "adds a layout everyone can open; nobody's dashboard
    changes; this window switches to it".
  - Reset applies to "this bench only".
- **An open** names the shared arrangement it applied and who shared it (§8.5.5).
- **The window title** names the open layout, so a forked layout is always visible.
- **The API verbs** carry the same reach texts in their descriptions (§8.5.6).

Later (request #23, parked, not built now): in a project with colleagues, every
Content action reaches them at once. A marker would hang on the predicate that
already decides the chip, `has_colleagues(project)` (§8.5.2), and attach where the
app shares:
- **the record publishes:** the `_republish_*` calls at app.py 2368, 2380, 2769,
  3005, 3188, 3202, 3292, 3343, 3347, 3369, 3389, 3397, 5553, 5716, 6115 and 6160,
  and appcontrol.py 1809 and 1852;
- **the git-only shares:** channel names (2063) and documents (1001);
- **the ⚙ dialog's apply** (`_configure_panel` → `_propagate_title`);
- **the content API verbs** (`layout.add_panel`, `layout.route`, `layout.unroute`,
  `layout.remove_panel`, `layout.rename_panel`): the same reach text in their
  descriptions.

It would show a small "shared" badge on those actions and on the ⚙ dialog's OK, plus
a status line after each publish: "Shared with this project's benches". The classes
of §8.5.2 decide where it goes:
- Content actions get the badge.
- Arrangement actions need none: they stay local until Share, which already says
  whom it reaches.
- Mine needs none.

#### 8.5.11 Tests

The branch `fix/layout-fidelity` (at 0c258d5) holds 15 xfail(strict) probes and 2
guards. Run against main a1ab567 on 2026-12-16, all 15 probes still fail and both
guards pass. Several drive the arrangement with `resizeDocks`, `tabifyDockWidget` or
a Dashboard-level `saveState`/`restoreState`. Under 14a those are programmatic, not
gestures, and the intent lives above the Dashboard, so such a probe could never
pass and strict xfail would hide that. They are rewritten with real mouse drags sent
through `w.windowHandle()` (`QTest.mousePress`/`mouseMove`/`mouseRelease`, which in
review moved a separator by 120 px exactly like a real click).

| Probe | Passes with |
|---|---|
| group inner split survives a layout round trip | 14a (the Dashboard-level default deferral, §8.5.7) |
| restart applies the workspace arrangement at the final size | 14a |
| a save while clamped does not lose the ratios | 14a, rewritten: a real drag, a shrink, an app-level save and restart |
| restart keeps the bottom strip and the workspace size | 14a (slim only on a fresh start) |
| dragging a splitter schedules an autosave | 14a, rewritten with a real drag: the store and `working.json` are written, the shared file is not |
| Timeline reopens with its size and split | 14d, rewritten with a real drag, plus a 1920 × 1080 subprocess rerun (moved to `tests/test_timeline_window_memory.py`) |
| switching to a project with only named layouts keeps the arrangement | 14b (to within 1 px; rule 3 on a fresh open) |
| opening a named layout keeps this machine's window | 14b, moved to a hub project (Q-A3); a solo counterpart asserts 1.4.2's behaviour |
| first open of a shared layout does not rewrite its arrangement | 14b (solo rule as written; plus hub and git-remote variants) |
| device activity does not rewrite an unedited named layout | 14b (as above) |
| bar and readout order; chart legend order survive a round trip | 15, rewritten to round-trip the file (`layout` plus `panel_order`), since the order sits outside `layout` (built) |
| chart view state survives a round trip | 15, split by Q-A4: the Y range per machine, the legend in the arrangement; rewritten as a restart of the real window, with a real legend drag, in a solo and a hub project (built) |
| an arriving version of the open layout is not overwritten | stays xfail: content that arrives while a layout is open shows at the next reopen (decision 5); the reason is updated |
| a layout that arrived while closed is not overwritten at restart (a local project) | stays xfail: a local project's session wins (§8.2, decision 5) |

**Existing tests changed on purpose** (each in the PR that changes the behaviour):
- `tests/test_hub_layout_republish.py::test_an_arrangement_change_is_kept_in_the_hub_layout_without_a_republish`
  (14b). It expects the autosave to rewrite the shared file's `dock.workspace`,
  which is bug b, and uses a programmatic `tabifyDockWidget`. Rewritten as an Edit
  layout gesture: the store's `local` is written, the shared file's bytes are
  unchanged, nothing is published, reopening after another layout shows `local`,
  and (14c) the chip is lit.
- `::test_an_older_hub_layout_file_is_kept_up_to_date_until_a_colleague_replaces_it`
  (14b), inverted. An older hub file that the import normalises is no longer
  rewritten without a content change: its bytes stay and nothing is published.
  That rewrite was not a content change and published nothing in 1.4.2, but git
  carried it, and a colleague whose note held the file as it was then read
  "changed elsewhere". Dropping it is the bug b fix, not a change to content sync.
- `::test_a_local_project_layout_is_still_written_on_every_autosave` (14b),
  rewritten for Q-A6: a solo project's layout is written after a content change or
  a gesture, not on a bare autosave, and a missing file comes back at the next such
  write.
- The guard `test_returning_to_a_project_keeps_an_unsaved_splitter_drag` (14a): the
  `resizeDocks` "drag" becomes a real drag. With `resizeDocks` it would start
  failing, because switching back re-applies the intent.
- `test_hub_layout_republish.py::test_an_arrangement_change_is_kept_in_the_hub_layout_without_a_republish`
  also changes in 14a, minimally: its programmatic `tabifyDockWidget` is made inside
  Edit layout, so leaving Edit layout takes it (a programmatic tabify alone is
  undone at the next open). 14b rewrites the rest as described above.

**New tests:**
- **Qt-free** (`tests/test_arrangement_model.py`, 14a and 14b):
  - canonical form, validation and limits;
  - prune, place extras and cells, against hand-computed fractions; the rounding of
    `cells` at fractional sizes;
  - the `diff` tolerance (0.49 and 0.51 points, structure, tab order, the front tab
    ignored);
  - `effective_shared`'s four rules: each with the file's key older, equal, newer,
    missing, of format 2 and invalid; a record from a key, from a blob and none; the
    fit check with a layout re-created under the same name;
  - the Lamport stamp, ties, and a stamp a year ahead;
  - the store: per-field migration, `missing_since` and the 30-day drop, a rename,
    `working_sig`;
  - the pure-Python blob decoder against golden 1.4.0-1.4.2 blobs (with placeholder
    entries, tabs, four areas, groups), which must equal Qt's own decode;
  - stable signatures.
- **Offscreen UI** (`tests/test_arrangement.py`):
  - **Sizes (14a).** Capture at 1600x1000, apply at 1280x720, 1600x1000 and
    2560x1440: at most 0.1 point where nothing is clamped; clamped splits are
    flagged and come back within 0.1 point once the window grows.
  - **The first frame (14a).** An application event filter records the arrangement
    error at the first `Paint` after a resize and after a restart. It must be within
    0.1 point (or clamped) at that frame, not one frame later.
  - **Restarts (14a)** through the real `_restore_and_enable_autosave`, with a saved
    geometry different from the constructor's 1320x840, and once maximised; five
    restarts at 0.00; a group behind a tab; sequences of resizes; missing and added
    panels.
  - **Gestures (14a).** A real separator drag changes only that split. A drag out
    and back with a nested split clamped on the way leaves the intent equal to where
    it started (the chip stays out in 14c). Adding a panel, Place in ▸ group, a
    rebuild and `_redock_strays` with Edit layout on leave `local` unchanged.
  - **Bug a (14a)** at Dashboard level, and the app's synchronous fallback when the
    decoder fails.
  - **The write rules (14b).** An unchanged older hub file is neither written nor
    published, and the same for a git-remote project (the review's fall-through
    probe). A file locked during a content autosave keeps its key, nothing is
    written, and the retry writes. A non-JSON file is kept aside, then written as a
    missing one. A missing file is written with a content change (no devices, no
    window) and not without one. A write waits for a running sync.
  - **Restores (14b).** A format-2 key and an invalid key each survive ten content
    publishes unchanged. A restore writes the key with its own blobs.
  - **Clocks (14b).** With one bench's clock a year ahead and another's a year
    behind, a later Share wins on every bench.
  - **Renames (14b).** A colleague's rename keeps this bench's arrangement (the
    review's rename probe inverted), also through the catch-up.
  - **Migration (14b).** No chip on any of the seven real files of the two-bench
    run. An upgraded bench's arrangement does not change when a 1.4.2 bench
    rewrites the blob (the review's rule-3 probe inverted). A rollback and
    re-upgrade keep the store, and a rearrangement made under 1.4.2 becomes `local`.
  - **Fresh open (14b)** in the constructor of a hub project without a
    `working.json`: the front tabs and the splits are right after `show()`, and the
    window and devices are kept.
  - **The reopen matrix (14b):** each `reopen_choice` case × `local` null or set ×
    the file's key newer, older or missing.
  - **Catch-up (14b).** The gesture guard, and a Share stamped after the open waits
    for the next open.
  - **File ▸ Open (14b).** It runs the pending autosave first. In a hub project it
    keeps the window and requests no devices; in a solo project it takes the file's.
  - **Share (14c).** The file differs only in `arrangement`, `dock.workspace` and the
    group blobs; the canonical content is unchanged; one publish and one commit;
    `local` is null. Share is refused on §8.2's error paths. Share while the file
    holds a colleague's newer content: the next reopen shows the colleague's
    content and keeps no copy aside. Share asks when a newer shared arrangement is in
    the file. The retry runs once after a dropped same-version publish, never twice.
  - **Q-A1 (14c).** A newer Share replaces `local` at the next open, the status line
    says so, and Back to my arrangement brings it back, also after a restart.
  - **Save arrangement as new layout (14c).** A new file; the binding moves; the
    original file's bytes are unchanged; the original's `local` is cleared only
    after the new file is written (a failed write leaves it); the title names the
    new layout.
  - **Reset and Undo reset (14c)**, across a restart; with Edit layout on, Reset and
    Undo reset leave no captured `local` behind.
  - **The chip's third state (14c)** on an arrival while open, and Show the shared
    arrangement now.
  - **Order (15).** A layout file without `panel_order`: no notice, no kept-aside
    copy, and the order kept; a panel whose order this bench never knew gets no
    entry. Unknown keys in a known panel's `state` and in `layout` survive an import
    and export (14b).
- **Mixed fleet** (PR 16's harness, with a v1.4.2 fixture beside 1.4.0 and 1.4.1;
  as built: §8.5.18):
  - ten alternations with the real 1.4.2 `_session_data` write, against an upgraded
    and against a fresh 1.4.3 bench (§8.5.9);
  - a 1.4.2 fresh open, then a 1.4.3 reopen: no notice, no kept-aside copy, the
    arrangement and the order kept (the data-safety review's probe inverted);
  - a 1.4.2 File ▸ Open of a file 1.4.3 created;
  - 1.4.0 publishing at every autosave;
  - rollback and re-upgrade of `working.json` beside the store;
  - two Shares, and competing restores converging on the later stamp.
- **The measurement harness** (moved from 14a to PR 16) grows from the 2026-12-16
  prototype into `tests/harness/arrangement_fidelity.py`, with the marker
  `fidelity`; CI runs it on Linux.
  - It runs under `QT_QPA_PLATFORM=offscreen:configfile=<screens>` on one
    3840x2160 screen, and once more with `QT_SCALE_FACTOR=1.25` for fractional
    scaling. An earlier draft's 5760x3240 "ratio 1.5" screen repeated the ratio-1 run
    in this Qt, so it is dropped.
  - It has two scenarios: one area with tabs and a group, and four areas.
  - It writes the per-split error table and the first-frame errors as JSON, and
    fails above 0.1 point wherever nothing is clamped (as built: or one pixel where
    0.1 point is less than a pixel; §8.5.18).

#### 8.5.12 PRs for 1.4.3, and what moves

These replace plan PRs 14 (layout fidelity 1a) and 15 (panel-state keys), and pull
PR 45 (the fraction tree, planned after 1.8.0) forward:

| # | PR (branch) | What users get | Depends on | Effort |
|---|---|---|---|---|
| 14a | Arrangement engine (`fix/layout-arrangement-engine`) | Dashboards come back as left on this bench, at any window size, without a wrong first frame; group splits survive restarts; a drag is saved at once | 1, 10 | ~4.5-5 d |
| 14b | Shared arrangement (`feat/shared-arrangement`) | A fresh bench shows the author's arrangement; opening a layout no longer rewrites it (bug b) or moves your window; nothing changes on screen at the upgrade | 14a | ~4-4.5 d |
| 14c | Chip, Share, Save as new layout, Reset (`feat/arrangement-chip`) | The chip, the three actions, Undo reset and Back to my arrangement; the layout name in the title; the four API verbs | 14b | ~2.5 d |
| 14d | Timeline window (`fix/timeline-geometry`) | The Timeline reopens with its size and split | – | ~0.5 d |
| 15 | Order rider and view state (`feat/layout-panel-state`) | Bar, readout and legend order survive a restart and reach colleagues on 1.4.3; Y zoom is remembered on this bench; legend position joins the arrangement (Q-A4, Q-A8) | 14b | ~2 d |
| 16 | Mixed-fleet harness (`test/mixed-fleet-harness`), plus a v1.4.2 fixture, the arrangement alternation and the fidelity harness | Nothing visible | – | ~3.5 d |

- **14a** adds nothing to shared files: until 14b it writes them as 1.4.2 does.
  **It is not released on its own** (merged together with 14b): until 14b, the
  next content autosave still writes this bench's arrangement into shared files
  (bug b), and nothing offers back an arrangement kept as `before` (14c). It
  holds:
  - `core/arrangement.py` (model, validation, canonical form, signature, prune,
    place extras, cells, `diff`, the blob decoder with its golden blobs, the store
    with `local` and `front`) and `ui/arrangement.py`;
  - build, the size pass, the one-shot front tabs, and the synchronous Keeper,
    wired into the updates-off restore and the pre-show fresh open;
  - the gesture watcher: separator hit-test, title-bar presses, the suppression
    guard;
  - a save of the store and `working.json` after each gesture;
  - bug a, and the migration of this bench's own blobs;
  - `_slim_bottom_dock` only on a fresh start;
  - the six probes and the guard rewritten, the first-frame and restart acceptance
    tests.
- **14b** holds:
  - the `arrangement` key, and the read-modify-write with its failure rules, the
    sync wait and unknown-key preservation;
  - no write without a content change in projects with colleagues; the solo rule
    (Q-A6);
  - the store's `shared`, `effective_shared`, the stamp, the restore with its
    blobs, and the behaviour per path of §8.5.5, Q-A1's replacement included;
  - File ▸ Open without the file's window or devices in projects with colleagues
    (Q-A3);
  - the catch-up guards, the rename move and `missing_since`;
  - the migration, `working_sig`, and the `pre-1.4.3` copy of `working.json`;
  - the three existing tests rewritten.
- **14c** holds `ArrangementChip` with its three states, View ▸ Arrangement, the
  navigator entries, the full-screen pill, the status texts, Share's writer,
  question and retry, Save arrangement as new layout, the layout in the title, and
  the `layout.*` verbs.
- **Effort.** 14a-d and 15 come to about 13.5-14.5 agent-days, where the plan had
  4.5-6 for PRs 14 and 15; PR 16 grows from 2.5-3 to about 3.5. 1.4.3 grows by about
  9 days. Each PR ships green on its own. If 1.4.3 must stay smaller, 15 and 14d can
  move to 1.4.4 (about 2.5 days) without breaking any of the user's decisions;
  14a-c cannot be split without leaving decision 3 half-built.

What moves or is superseded:
- **Foundation §23.4 and Q-F2(a)** ("shared, advisory, the newer side wins silently,
  Qt's blob") are superseded: the arrangement is a proportional tree, local until
  shared on purpose, delivered at the next open, with a chip. Q-F2(d) is answered for
  fresh opens (decision 2), and for File ▸ Open by Q-A3. On `docs/foundation-design`:
  - §23.4's `layouts/*.json` row changes to "`arrangement` atomic, the latest stamp
    wins; `panel_order` content per panel; `dock.workspace` and the group blobs
    legacy";
  - Q-F2 is rewritten to match.
- **PR 34 (layouts v2)** takes `arrangement` as it is and moves only devices, window
  and sink routes. It may move `panel_order` into each panel's `state` once no
  1.4.2 bench is left (the fleet gate below). §23.4's per-machine
  `machine.layouts.<name>` absorbs the store's records.
- **PR 45** is done by 14a and 14b and leaves 1.9.0.
- **PR 18 (the merge engine)** types `arrangement` as one atomic value (the later
  stamp wins), `panel_order` per panel as content, and the blobs and per-machine
  keys as legacy (either side is kept).
- **Live re-apply of content while a layout is open** is not part of this design
  (decision 5). If it is built later, it leaves the arrangement on screen as it is.
- **No new fleet gate.** The later fleet gate F4 (no bench below 1.8.0) lets the
  legacy blobs and per-machine keys leave the shared files.
- **§8.4's forward-compatibility guards** gain the rule of §8.5.2: a new shared key
  goes outside `layout` while benches that rebuild `layout` are in the fleet.
- **The release notes of 1.4.3** ask each layout's author to Share it once after
  upgrading (Q-A9), and say that Shares reach colleagues on 1.4.3 or newer.

#### 8.5.13 Open questions for the user

Each question has a recommended answer, which the design above already assumes.

- **Q-A1: your arrangement against a colleague's newer Share, at your next open.**
  - Recommended (changed after review): theirs is shown. Yours is kept one click
    away (View ▸ Arrangement ▸ Back to my arrangement), across restarts, until your
    next change of the arrangement; the status bar says so at the open. Save
    arrangement as new layout is the way to keep a personal arrangement for good.
    Reason: decision 4 says colleagues receive a Share at their next open, and
    separators can be dragged in normal mode, so with "yours stays" any bench that
    once nudged a split by 5 px would never see a Share again.
  - Alternative: yours stays, the chip reads "· newer shared one", and Reset shows
    theirs. The Share texts then must say "colleagues who have not changed theirs".
- **Q-A2: what Save arrangement as new layout makes.**
  - Recommended: a full copy of the layout (its panels and this arrangement) named
    "<layout> (<bench>)". The window switches to the copy. The original is unchanged
    for everyone, and on this bench it goes back to its shared arrangement.
  - The cost: the content forks. Panels and channels you change afterwards go into
    the copy only, and colleagues' changes to the original no longer reach you. The
    dialog and a status line say so, and the window title shows the open layout.
  - Alternative: save the copy but stay on the original, which keeps your
    arrangement as local, with the chip lit (and, with Q-A1, replaced by the next
    Share).
- **Q-A3: File ▸ Open Layout and the navigator's Open.**
  - Recommended (narrowed after review): in projects with colleagues they keep this
    bench's window and devices, like every other open. 1.4.2 takes the file's
    window and requests the file's devices, and those are whichever bench wrote the
    file last. Solo projects keep 1.4.2's behaviour, so a layout there can still be
    a device set ("Bake-out" brings up the RGA with its options and rate).
  - Alternative: the same everywhere; solo users then lose layouts as device sets.
  - A session file opened from outside `layouts/` (a kept-aside copy) still restores
    its window and devices.
- **Q-A4: view state.** Recommended:
  - a chart's Y zoom and a waterfall's colour levels belong to this bench:
    remembered per layout, never shared, no chip;
  - a dragged legend is part of the arrangement: shared with Share, undone by Reset;
  - the front tab of a stack is recorded by Share, but switching tabs never lights
    the chip.

  PR 15 had planned the Y range and the legend offset as content.
- **Q-A5: channel colours.**
  - Recommended: fix colours per project and share them like display names, in a
    small separate PR outside 14a-d.
  - Today each bench colours channels in the order it first meets them, so "Pressure
    is blue" differs between benches and between restarts. That breaks decision 1
    without any layout being involved.
- **Q-A6: projects without colleagues.**
  - Recommended: a project with no hub record and no git remote saves the
    arrangement straight into its layout, with no chip and nothing to share. Its
    layout is written after a content change or an arrangement change, no longer on
    every autosave, and keeps this bench's window and devices.
  - Hub projects and projects with a git remote (local clones) get the chip and the
    actions.
  - Caveat: a project folder that two benches share through a synced folder
    (Nextcloud, a network drive) without git looks solo to this rule. Such benches
    still write their own arrangement into the file, but only on a change, not every
    few seconds as in 1.4.2.
- **Q-A7: the rest of §8.5.2.** Recommended:
  - group membership, the σ band and the camera reader's region stay content;
  - the live time window stays this bench's;
  - slider and toggle values, and routes into a device's setpoint, become this
    bench's only with layouts v2 (PR 34), not in 1.4.3.
- **Q-A8 (new): bar, readout and legend order.** The release plan put them inside
  each panel's `state`. A probe on 1.4.2 showed that a 1.4.2 bench strips such keys
  at its first autosave, and every 1.4.3 bench then reads a colleague's content
  change: a false notice, a kept-aside copy, and the order lost.
  - Recommended: a top-level `panel_order` key outside `layout`. It is written with
    every content publish and compared by nothing, so 1.4.2 benches cannot cause
    notices. The order reaches colleagues on 1.4.3 with your next content publish
    (an order change alone, re-routing the same channels, waits for one). 1.4.2
    benches show routing order. PR 34 can move it into the panels' state later.
    Your earlier "yes" on new keys in shared layout files would cover this key and
    `arrangement`.
  - Alternative: keep the order on each bench only (Mine) until no 1.4.2 bench is
    left.
- **Q-A9 (new): the first Share after the upgrade.** Until someone Shares a layout,
  every bench keeps the arrangement it had, and a new bench gets the file's legacy
  arrangement.
  - Recommended: the release notes ask each layout's author to Share it once after
    upgrading; View ▸ Arrangement ▸ Share arrangement is enabled for that, with no
    chip and no prompt.
  - Alternative: a one-time status hint on the first open of a layout that has no
    shared arrangement yet: "“Main” has no arrangement saved for every screen size.
    View ▸ Arrangement ▸ Share arrangement stores this one for everyone." The risk is
    that a bench shares a default nobody chose.

#### 8.5.14 As built: PR 14a (the arrangement engine)

14a keeps this bench's arrangement of each layout as a tree of fractions and fixes
restore fidelity. It writes nothing new into shared files and shows no chip; layout
files are written as in 1.4.2 (bug b stays until 14b). What it built, where it
differs from the text above, and why:

- **Modules.** `core/arrangement.py` (Qt-free: model, validation, canonical form,
  signature, prune, place extras, cells, `diff`, `merge_structure`, the blob decoder,
  the store) and `ui/arrangement.py` (capture, build, the size pass, the Keeper per
  area, the gesture watcher and its guard: `Arranger`, `AreaKeeper`). The stamp,
  `effective_shared` and the restore are 14b's.
- **The intent is always fitted to the panels.** A content change (a panel added,
  removed, or moved by Place in ▸) refits it by prune and place extras, rebuilds the
  areas and runs a size pass; it is never measured. Place extras adds one panel at a
  time (each takes an average column's share, at most a quarter), so adding panels
  one by one or all at once gives the same tree.
- **The store as 14a writes it.** Each `working.json` write also writes this bench's
  record of the layout open in it: `local` (the intent on screen, content refits
  included) and `kinds`. There is no `shared` yet; 14b's per-field migration turns
  such an entry into `shared` with `local` null, which changes nothing on screen. A
  dashboard bound to no layout of the project's `layouts/` folder keeps its record
  under a top-level `unbound` key. `front` is supported by the store but not used
  yet, because every 14a record has a `local`. Two more per-record keys:
  - **`file_sig`**: the SHA-256 of the layout file's arrangement blobs
    (`dock.workspace` and each group's `state["dock"]`, `file_signature`) as this
    bench last wrote or loaded the file. It is noted at every write of a layout of
    the active project's `layouts/` folder and at every File ▸ Open of one.
  - **`before`** (`{"tree", "why"}`, §8.5.4's key): a `local` that an arrangement
    this bench did not make replaced at an open, kept so nothing is lost. 14a uses
    two new reasons, `older version` (a rollback, below) and `file changed`
    (File ▸ Open, below). 14a never drops it; §8.5.4's "until the next gesture or
    Reset" starts with 14c, which offers it back.
- **The store is secondary.** A failed write of it (an antivirus or backup lock)
  never fails the save of `working.json` or a layout: it is logged, rate-limited
  (`report`), the store stays dirty and the next write tries again, so the status
  bar does not say "Layout NOT autosaved" and the hub catch-up still reopens. A
  store that could not be read at its load is not written while it cannot be read,
  and is read again at the next write. The store follows its project id to another
  folder (Share project's ☁ copy keeps the id).
- **`working_sig` is pulled forward from 14b, with `working_key`.** The store notes
  the SHA-256 of the `dock.workspace` blob written into `working.json` and the record
  written with it. A restore from `working.json` uses that record only while the
  blob is still the one written with it; otherwise (a rollback to 1.4.2 rearranged
  it, or no store yet) the blob is decoded. Without it, a rollback and re-upgrade
  would have shown the older record over 1.4.2's rearrangement.
- **Which tree an open shows in 14a.** From `working.json`: the record above if it
  still fits the panels (§8.5.4 rule 2's half-the-leaves test), else the tree decoded
  from the session's blobs. When `working_sig` no longer matches (an older version
  wrote `working.json` since), the decoded tree is shown and each record the next
  write replaces (`working_key`'s and the bound layout's) moves to `before` (`older
  version`) when it differs by more than the chip's tolerance. A 1.4.2 start alone
  counts as such a rearrangement: its restore drifts the splits and evens a group's
  (bug a), and its close autosave writes the result. File ▸ Open of a layout in
  `layouts/`: this bench's record of that layout while the file still holds the
  blobs of `file_sig` and the record fits, else the file's blobs decoded, as 1.4.2's
  File ▸ Open showed them; this bench's record then moves to `before` (`file
  changed`) and the record holds the file's arrangement with its `file_sig` at
  once, so opening another layout and coming back shows it again. Without that
  check a colleague's (or a rollback's) newer arrangement in the file was not shown
  and the next autosave wrote this bench's over it. 14b replaces the check with
  `effective_shared` in projects with colleagues. The window and devices still come
  from the file (Q-A3 is 14b). A fresh open (no session): this bench's
  record if it fits, else every panel side by side (place extras), as in 1.4.2, with
  each group box's inner arrangement decoded from the layout and applied at the
  group's final size (bug a fixed there too); 14b adds the file's workspace
  arrangement (rule 3). An import that no open arranges in the same turn adopts what
  Qt shows.
- **Front tabs built before `show()`** are raised in the area's Show event: the
  Resize that `show()` delivers comes before the area counts as visible.
- **A blob saved floating** (before docks stopped floating) decodes with the dock in
  the place it sat, at an average share, and is logged as re-docked, as 1.4.2 did.
- **Capture and gestures** are described in §8.5.3 as built: capture reads Qt's
  layout state through `saveState()` and the decoder; gestures start with a press
  and are taken when the mouse is up, so the guard needs no settle turn (in an early
  build it muted presses for two turns after every size pass, which swallowed a real
  drag that followed a resize). Leaving Edit layout's structure check is not muted.
  A wheel over a tab bar (Qt switches tabs on wheel on Linux and Windows) and a key
  on a focused one start a tab gesture too, so the front tab they bring up is the
  intent's. A drag between two dock areas sets only those two: they take the
  measured ratio between them within the share they had together (the middle row,
  left and right side by side, is what top and bottom leave), and every other
  area keeps its intended share, so a clamped area elsewhere is never written in.
- **Gestures wait for an arranged import.** Between an import that no open arranged
  and the next turn, which adopts what Qt shows, `Arranger.ready` is false: no
  gesture is taken and a `working.json` written then records nothing.
- **A hand-edited file never stops an open.** A value of the wrong type in a session
  or layout file (`"dock": "x"`, `"layout": {"panels": 5}`) counts as no blob, and
  anything unexpected on the arrangement's path is logged and falls back to 1.4.2's
  restore (or, in a fresh open, to place extras), so `open_session`,
  `_open_first_layout` and `_switch_project` keep their never-raise contracts and
  the window still comes up. A group blob that the fallback cannot restore is
  reported with the open's problems, as in 1.4.2.
- **The decoder's fallback** restores the window first, then the workspace blob,
  then the group blobs, then captures (§8.5.7). A fresh open whose group blob the
  decoder cannot read restores that blob the same way.
- **`_open_layout`** first saves an arrangement change still in its 1.5 s debounce,
  so a drag reaches the record of the layout it was made in. Running the pending
  content autosave there stays 14b's.
- **`_slim_bottom_dock`** runs only when the open restored no window state.
- **Tests.** `tests/test_arrangement_model.py` (Qt-free, with Qt-written golden blobs
  in `tests/data/arrangement_golden.json`: generated scenarios and three 1.4.2 files
  of the two-bench run), `tests/test_arrangement.py` (sizes, first frames, five
  restarts plain and maximised, gestures as real mouse events, the fallback, the
  migration rules) and `tests/test_layout_fidelity.py` (the probes, those of 14a
  turned into tests; the 14b probes now arrange their panels with gestures, so they
  keep failing for their own reason). The offscreen screen is 800x800 and a restored
  geometry is fitted to it, so the restart tests run a 780x740 window (or maximised)
  with the side docks hidden, and their tolerance is one pixel where 0.1 point is
  less than a pixel. The measurement harness on a large virtual screen stays PR 16's.
- **Place extras as specified.** Each added panel takes `min(1/(n+1), 25 %)`, so the
  second panel of a fresh dashboard gets a quarter of the row (1.4.2's Qt split gave
  it about 44 %), and on a narrow window it can stop at its minimum width. An even
  share for a row that is still a plain side-by-side row would match 1.4.2 more
  closely and stay deterministic; left for the user to decide.


#### 8.5.15 As built: PR 14b (the shared arrangement)

14b gives each layout of a project with colleagues one shared arrangement, kept as
the top-level `arrangement` key of its file, and makes every layout write a
read-modify-write. It shows no chip and has no Share (14c). What it built, where it
differs from the text above, and why:

- **Modules.** `core/arrangement.py` gains the stamp (`stamp`, `order`,
  `stamp_text`), the key (`file_key`, `key_info`, `key_of`, `new_key`),
  `effective_shared`, `restore_for`, the three writes (`content_write`,
  `new_layout_write`, `solo_write`), `panel_rows_of`, `record_fits` (rule 2) and
  `has_colleagues` (a hub project, or the git config names a remote: read
  directly, no git process; a `.git` file's `gitdir:` is followed, and a linked
  worktree's config is its main repository's, through `commondir`). **A git config
  that cannot be read** (a lock) keeps the folder's last answer, and counts as
  "colleagues" when there is none: that side never writes this bench's window,
  devices or arrangement into a layout file, so a lock cannot cause an accidental
  Share. The store gains `shared` with `from`, the stamp, `blobs`, `kinds` and
  `own`, `local` with `local_base`, `front`, `before` (`set_before`), `written`
  (solo), `missing_since` (`sweep`), `move`, `note_panels`, and `migrate` (per
  field, run at each open: an entry with `local` and no `shared`). The `unbound`
  record keeps 14a's `local`. `ProjectSyncService` gains `running(pid)`;
  `Dashboard` keeps unknown keys of `layout` and of a known panel's `state`.
- **Every layout write goes through `_write_session`.** For a layout file it reads
  the file just before the atomic replace and keeps every key it does not write.
  In a project with colleagues that is a new shared layout (live content and
  blobs, the arrangement on screen as the stamped key, `"devices": []`, no
  geometry or window); content autosaves write through `_write_layout_content`
  (`content_write`, with the restore). In a solo project, or for a file outside
  every project, it is this bench's whole session as 1.4.2 wrote it plus its
  stamped arrangement; the file's stamp is reused while the tree is unchanged, so
  an unchanged layout gives the same bytes. Identical bytes are never written
  again. Sharing a project (`_layout_for_share`) writes the layout it makes in the
  shared form, although the project is still solo at that moment.
- **When the read fails.** A lock raises: nothing is written, the autosave reports
  "Layout NOT autosaved", and the baseline and `_publish_pending` stay. A file that
  is not JSON is copied aside first (`_quarantine_session`: `<name>.json.restore-
  failed-<time>` next to it, as 1.4.2 does for a layout that does not import);
  **when that copy cannot be made the write is refused too**, rather than written
  over bytes nobody kept. A missing file written by a content change gets the live
  content (with the live group blobs, which are part of `layout`), no devices or
  window, and the record's key with its blobs when it came from a key; without one
  it gets no `dock.workspace` (the live one would be this bench's arrangement).
- **The bug b gate** is as specified, for hub and git-remote projects alike; the
  `_loaded_from` guard stays hub-only, as in 1.4.2. `_named_layout_is_ours` is
  gone with the branch it served.
- **A colleague's rename is also found by the content this bench loaded.** Since an
  unedited file is no longer rewritten into the form its import gives, an older
  file keeps the form it arrived in, and its canonical content can differ from the
  session's. `_reopen_after_delete` therefore also matches a layout whose content
  signature is the note's `shared` when the session is unchanged since (`here`).
  Without it, `test_a_deleted_layout_is_not_brought_back[colleague-renamed]` kept a
  copy aside and lost the rename.
- **Writes that wait for a sync.** The content autosave waits while
  `running(pid)`: it is queued once and runs from the sync service's `changed`
  signal, and only while the same layout of the same project is still open (else
  the change is in `working.json`, whose note says "changed here", and the next
  open publishes it). File ▸ Add Layout waits the same way and says so in the status
  bar. **Open-time new layouts do not wait** (the first "Default" of a project with
  no layout, "Working layout <host>" of a binding, the layout Share project makes):
  an open cannot be postponed, the "Working layout" name is unique to the bench, and
  "Default" is made only when the project has no layout at all; they are as exposed
  to the race as every 1.4.2 write was.
- **Which tree an open shows** (`_arrangement_for_open`, with an explicit `bound`
  where the bound layout is not `layout_from` or working.json's): in a project with
  colleagues, the bound layout's `local` when it has one, else its pinned shared one
  (`effective_shared`), with Q-A1's replacement; the first 1.4.3 open of
  working.json's layout pins this bench's own blobs as the shared arrangement
  (unless the file already has a key, which is adopted, and this bench's then goes
  to `before`, `why: replaced`, with Q-A1's status line: the one case where the
  upgrade changes what is on screen, for a layout made on 1.4.3 or Shared before
  this bench upgraded; G6 and the migration text are qualified to match); a
  `working_sig` that no longer matches makes the decoded tree `local` (an old
  `local` goes to `before`, `older version`). **A fresh open shows `local` too**
  when this bench has one (the table says "shared"): a
  first open has none, and a bench whose `working.json` is gone keeps its own
  arrangement instead of losing it at the next write. In a solo project the store's
  `shared` is the layout's arrangement as this bench keeps it; a File ▸ Open (and a
  fresh open) keeps 14a's `file_sig` check, so a file someone else wrote since
  without a newer key shows its own arrangement (`trust_record=False`), and this
  bench's goes to `before` (`file changed`). The open saves the store at once.
- **Rule 2's fit test uses the panels this bench last saw** (`record_fits`: the
  record's `kinds`, refreshed by `note_panels` at each open and each `working.json`
  write while the layout is open here), not the pinned tree's leaves as §8.5.4
  first said. A review probe showed why: a bench that replaced 3 of 4 panels itself
  and arranged the new ones fell to rule 3 or 4 at its next open, and the re-derived
  tree then replaced its own arrangement as if a Share had come. **Only a shared
  arrangement from a key replaces `local` (Q-A1).** A re-derived one (rules 3 and 4)
  leaves `local` in place, rebased onto it, unless `local` no longer fits the
  layout's panels either (a layout re-created under the same name with other
  panels): then it goes to `before` (`file changed`) and the file's is shown.
- **The first Share after the upgrade keeps this bench's own arrangement.** The
  migration pins this bench's 1.4.2 arrangement with `own`. When a key later
  replaces it (rule 1) and differs, the old tree goes to `before` (`replaced`) and
  the status line adds "Yours is kept on this bench.", as for a replaced `local`.
  §8.5.4 said "nothing is lost" because no Share existed before 1.4.3; taken with
  Q-A1 ("kept one click away"), that bench's arrangement is not lost either. A tree
  decoded from the file's blob at a first open (rule 3) is not `own`, and a Share
  replaces it without a `before`.
- **The status lines.** "Opened “Main” with the arrangement LABOR-1 shared on 16 Dec
  2026." shows when the shared arrangement shown came from a key and differs from
  the one this bench had pinned (or replaced its own); never at a bench's first
  open of a layout. Q-A1 adds "Yours is kept on this bench." — the menu path
  ("View ▸ Arrangement ▸ Back to my arrangement") joins the text in 14c, with the
  menu. A colleague's rename says "…which holds the same dashboard, with this
  bench's arrangement."
- **Solo projects (Q-A6).** A gesture's save writes the open layout too (the
  autosave runs). The autosave writes the layout after a content change or when
  the arrangement on screen differs (`diff`) from the record's `written`: the
  arrangement the file held when this bench last wrote or loaded it (set at each
  solo layout write, at an open that shows the file's own arrangement, and at the
  first 1.4.3 open to what it shows). So an arrangement someone else wrote into the
  file since (two benches sharing a folder through a sync tool, Q-A6's caveat) is
  no reason to write; a review probe showed 14b's first rule ("differs from the
  file's key") flip-flopping between two such benches on device activity. A
  later-format or invalid key is never replaced. The store's `shared` follows the
  intent at each `working.json` write (`from: blob`) and is pinned `from: key` with
  the stamp the layout write used. Front-tab changes are recorded but do not by
  themselves write the layout.
- **The catch-up** keeps 1.4.2's tuple and adds the gesture count and the wall time
  of the open. A key stamped after the open is passed over
  (`effective_shared(not_after=…)`), so the content shows and the Share waits for
  the next open. After an arrangement gesture since the open (a drag, one tab
  click) the catch-up still runs, as in 1.4.2, but adopts no arrangement that
  arrived (`not_after=-inf`): the `working.json` write just before the reopen
  records the gesture as this bench's own (or its front tab), the colleague's
  content is shown inside it, and a Share made before the open waits for the next
  open too. An earlier 14b build skipped the whole catch-up after a gesture; the
  review showed this bench's next edit then publishing its stale content over the
  colleague's (a revert for everyone).
- **Unknown keys.** A panel keeps the keys of its saved `state` that its `state()`
  does not give back after `set_state` (a group box: every key but `dock`), and the
  layout keeps keys outside the ones this build reads; the panel's own keys always
  win, and a removed panel's kept keys go with it.
- **The pre-1.4.3 copy** is made at the first `working.json` write of each project
  on this bench, and the store notes it (`pre_1_4_3`), so a project 1.4.3 created
  gets none later. The copy is made whenever none exists and the store has no
  note, also while the store cannot be read (a lock): it is marked once the store
  can be written, and the existing copy prevents a second one. A store of a later
  format makes none. A copy that cannot be made is logged; the write goes on.
- **Line endings.** Layout writes produce this system's line endings, as the
  text-mode writes of 1.4.2 and of the hub delivery (`Project.apply_record`) do
  (CRLF on Windows), so a git diff shows only the lines that changed.
- **File ▸ Open in a project with colleagues** (Q-A3) says so when the file lists
  devices that are not running here: "Kept this computer's window and devices: in a
  shared project, opening a layout does not start the devices it lists (N not
  running here). Start them with 🔌 Devices." 1.4.2 started them.
- **File ▸ Add Layout after a sync it waited for.** When another project is open
  by then, nothing is written and the status bar says "Layout “X” was not added:
  another project was opened before the project sync finished." When the merge
  brought a layout of the same name (the user was not asked to replace one), that
  layout is kept and the new one takes the next free name, said in the status bar.
- **The legacy `markers` key** (tags embedded in layouts before 0.47) counts among
  the keys this build reads or drops on purpose, beside `cursors`, so it is not kept
  as a later version's key.
- **Existing tests changed** besides the three of §8.5.11: the 14b probes of
  `tests/test_layout_fidelity.py` are tests now (with hub and git-remote variants, a
  solo counterpart of the window probe, and the splitter-drag test run in a
  git-remote and in a solo project); "a layout that arrived while closed" stays
  xfail but makes an edit, since a bare autosave no longer rewrites a solo layout;
  `SHARED_KEYS` of `tests/test_shared_layout_binding.py` includes `arrangement`;
  14a tests that hand-edit a file "as 1.4.2 wrote it" now drop the key (1.4.2
  does), a solo store's record is `shared`, and the fresh-open test asserts the
  file's arrangement; `tests/test_no_floating_docks.py`'s legacy file has no key.
  New: `tests/test_arrangement_shared.py` (write rules, restores, later formats,
  clocks — each bench makes a new shared arrangement of the layout, as Share will
  in 14c —, renames also through the catch-up, the migration of the seven real files
  of the two-bench run in `tests/data/arrangement_two_bench.json`, the rule-3 probe
  inverted, rollback and re-upgrade, the fresh open in the constructor, the reopen
  matrix of 36 cases and its two unread-file rows, the catch-up guards, File ▸
  Open, unknown keys) and the Qt-free cases in `tests/test_arrangement_model.py`.
  The review round added: content churn on a keyless layout (hub and git-remote,
  with and without `local`, reopen and restart), a layout re-created under the same
  name, the first Share after the upgrade, the catch-up after a drag and after a
  real tab click, a solo layout written by another bench in a synced folder, a
  locked `.git/config` and a linked worktree, the pre-1.4.3 copy with a locked
  store, Add Layout after a sync, line endings, the devices line of File ▸ Open, and
  the legacy `markers` key.
- **Not in 14b:** the chip, Share and its retry, Save arrangement as new layout,
  Reset, Undo reset and Back to my arrangement, the window title and the `layout.*`
  verbs (14c); `panel_order` and view state (15, §8.5.17).

#### 8.5.16 As built: PR 14c (the chip and the three actions)

14c adds the chip, the three actions with Undo reset and Back to my arrangement, the
layout in the window title and the four `layout.*` verbs. It changes no file format,
no content comparison and nothing the hub imports. What it built, where it differs
from the text above, and why:

- **Modules.** `ui/arrangement_actions.py` (`ArrangementActions`: the chip's state,
  the menus, Share with its question and retry, Save arrangement as new layout,
  Reset, Show the shared arrangement now, Undo reset / Back to my arrangement, and
  the local API's `describe`; a refusal is `Refused`, whose text is the status
  line, the disabled entry's tooltip and the API's error) and
  `ui/arrangement_chip.py` (`ArrangementChip`, `SaveArrangementDialog` and every
  text that says whom an action reaches). `core/arrangement.py` gains
  `share_write`, `newer_key`, `stamp_parts` and `ArrangementStore.drop_before`.
  The app wires them: the chip beside the sync and tag-lock chips, View ▸
  Arrangement after Edit layout, an Arrangement submenu at the end of the open
  layout's context menu in the Workspace navigator (not in its button bar), the
  arrivals (`_on_hub_projects_changed`, `_on_project_synced`) and the gestures
  (`_schedule_arrangement_save`).
- **The chip's state is computed, not read from the store.** It compares the
  arrangement on screen (`Arranger.tree()`) with the shared one this machine has
  pinned, by §8.5.6's `diff` after fitting, exactly as `_record_on_screen` decides
  `local` at each `working.json` write. The store's `local` is written up to 1.5 s
  after a gesture (the debounce), so reading it would light the chip late. "A newer
  shared arrangement arrived" is `newer_key`: the bound file holds a valid format-1
  key ordered after the pinned one (`order`: stamp, bench, signature), so a file
  whose key an older bench dropped, or a restored older copy, lights nothing. The
  chip is refreshed on the turn after every open (`_arrange_open`) and every change
  of the bound layout (`_active_layout_path` is a property now), at each gesture,
  at each change of the panels (`Arranger.fitted`: a panel added, removed or moved
  into or out of a group can make the arrangement on screen the shared one, or no
  longer), at each arrival, and after each action.
- **The menus.** View ▸ Arrangement always lists four entries: Share arrangement,
  Save arrangement as new layout…, Reset to the shared arrangement (labelled Show
  the shared arrangement now in the chip's third state, where it does that), and
  Undo reset or Back to my arrangement (by `before`'s `why`; with nothing kept it
  reads Back to my arrangement, disabled). A disabled entry's tooltip says why:
  no layout of the project open; a solo project; a hub dashboard that did not load
  the bound file (`_loaded_from`); nothing of this bench's to share (the screen
  shows a shared arrangement from a key, or, in the third state, a newer one is
  waiting); already the shared arrangement; nothing kept to bring back. Share is
  enabled with Q-A9's tooltip while the shared arrangement is not from a key. The
  chip's menu offers Share, Save as and Reset in its first two states, and only
  Show the shared arrangement now in the third. The navigator's submenu has View ▸
  Arrangement's entries. In a solo project Share, Reset and Save arrangement as new
  layout are all disabled (Q-A6: the layout saves its arrangement itself, about
  1.5 s after a gesture, so a fork could not leave “Main” "as it is"); Save as's
  tooltip says so and points to File ▸ Add Layout…, which makes a copy under
  another name. Back to my arrangement stays (an arrangement kept at an open).
- **Share** is refused (with the reason) with no layout of the project open, in a
  solo project, for a hub dashboard that did not load the bound file, when there
  is nothing of this bench's to share (the screen shows a shared arrangement from
  a key, or the chip's third state: the menu's own refusals, also for the local
  API, `replace` or not), when the file is missing, cannot be read or is not a
  layout file, and while an open is still arranging the dashboard. Its questions
  are §8.5.6's, with the buttons in the order [Show theirs] [Replace] [Cancel]
  (Cancel is the default). **After a dialog.** A question (and Save as's name
  dialog) runs a nested event loop in which hub records keep landing, and a record
  can open another project (`_restore_pending_hub_project`) or switch away from a
  deleted one (`_land_elsewhere`). The answer is therefore carried out only while
  the same layout (file) of the same project is still open; otherwise nothing is
  done and the status bar says "Another layout was opened meanwhile: nothing was
  shared." (File ▸ Add Layout's `_add_layout_now` has the same guard.) Replace
  answers the question about one newer Share (its `order`, or the unreadable
  key's bytes): when the file holds another one by the write (it arrived during
  the question, or with the sync the Share waited for), Share asks again. From
  the menu it waits for a running sync like every layout write, and goes on then
  under the same rule; the local API's Share is refused while the sync runs ("The
  project sync is running: nothing was changed. Try again once it has
  finished."), since it answers at once and could not report a later refusal.
  The writer (`share_write`) writes a group's live blob only into a group
  entry that has a `state` object: adding a `state` to an entry without one would
  change `canonical_layout`, so such a group keeps no Legacy blob until its next
  content write. The store pins the key with its blobs and clears `local`; `before`
  stays. When the publish raises (`bump_hub`: a locked `project.json`), the key is
  in the file, the status line says it goes out with the layout's next change (the
  next content publish carries it), and no retry is armed; the commit's status
  line repeats that warning, so a green "✔ Layout arrangement: Main" never
  replaces it. After a published Share the commit's status line repeats the reach
  text instead of "✔ Layout arrangement: Main" (`_commit_project(say=…)`).
- **The retry** watches the records of that project for 10 minutes (hub projects
  only) and runs at the first one that leaves the layout file without this Share
  (no key, or a key ordered before it): the Share's key and blobs are written into
  the file as it is then (the colleague's content kept) and published, once. A
  record that still carries the Share does not end the watch (the spec said "the
  next record"; a record of the same project that touches another layout would
  otherwise end it); a file of a later format or an invalid key, a deleted layout,
  a later Share (a valid key ordered after this one: the later stamp wins on every
  bench, so the retry never puts this bench's older Share back over it, also when
  an older bench drops that later key afterwards), or the 10 minutes end it. Never
  more than once.
- **Save arrangement as new layout.** A layout's name is its file's stem, and
  `Project.layout_path` turns every character other than letters, digits, "." and
  "-" into "_", so the spec's default "Main (LABOR-1)" would be saved as
  "Main__LABOR-1". The default is "<layout>_<bench>" instead ("Main_LABOR-1"),
  made unique, and the dialog names the layout as it will be saved (with a line
  saying so when the typed name is changed). **Names in another case.** The lab
  PCs run Windows, where "main_durga.json" and "Main_durga.json" are one file: a
  record or a checkout of both would write one layout's content into the other.
  So a name that matches an existing layout's ignoring upper and lower case is
  refused like an existing one ("A layout named “Main_durga” already exists
  (“main_durga” would be the same file on Windows)."), the default skips such a
  name ("Main_durga_2"), and File ▸ Add Layout… treats it as that layout (its
  "Replace?" question names it), as Windows does. The rest is as specified:
  content first, the new file through `_write_session` (the shared form with
  `"devices": []`), bound, `working.json` written at once, published, committed
  "Layout: <new> (arrangement of <old>)", and only then the original's `local`
  cleared. From the menu it waits for a running sync, and goes on only while the
  same layout is open (as Share); the local API's is refused while the sync
  runs. It is not offered in a solo project (above).
- **Reset** reads the file's key as an open does (`effective_shared`, without
  `not_after`), pins it, keeps this bench's arrangement as `before` (`why: reset`)
  when it differs from the shared one, applies it, and writes the store and
  `working.json`. **Show the shared arrangement now** is the same in the third
  state, where nothing of this bench's is on screen: `before` is left alone, except
  that a Share replacing this bench's own upgrade arrangement (`own`) keeps it as
  `before` (`why: replaced`), as an open does. **Undo reset** and **Back to my
  arrangement** apply `before`, make it `local` made against the shared one shown
  now (`local_base`, so only a later Share replaces it at an open), and drop
  `before`. In a solo project Back to my arrangement applies `before` and the
  autosave writes it into the layout (Q-A6).
- **`before` until the next gesture** (§8.5.4): a gesture that changes the
  arrangement (§8.5.6's `diff` against the arrangement before it) drops `before`;
  a tab switch does not (switching tabs is this bench's, Q-A4), so one click on a
  tab does not lose an arrangement kept to bring back.
- **The first time** is once per machine (QSettings `arrangement/first_change_said`),
  at the first gesture that lights the chip outside full screen; full screen hides
  the status bar, so a gesture there shows only the pill, and the line is said
  when full screen ends with the chip lit (`on_fullscreen_left`). **The full-screen
  pill** (`_show_fs_note`, the refusal pill's widget in the chip's blue) shows for
  4 s at each gesture that lights the chip while full screen is on. **An arrival** is said
  once per project, layout and stamp in a session.
- **Q-A1's status line** at an open now ends "Yours is kept: View ▸ Arrangement ▸
  Back to my arrangement.", also for the first Share after the upgrade (14b said
  "Yours is kept on this bench.").
- **The window title** is "ferroDAC — <project> — <layout>" (then the campaign
  span), the layout being the bound file's stem, also for a file outside
  `layouts/` that a solo project autosaves into.
- **The local API.** `layout.arrangement` (read) returns `layout`, `colleagues`,
  `shared`, `shown`, `differs`, `shared_by`, `shared_at`, `state`, `newer`
  ({shared_by, shared_at} or null) and `before` (the kept arrangement's `why`).
  `layout.share_arrangement {replace?}`: where the menu asks, the verb is refused
  with the question's text unless `replace` is true ("Show theirs" is
  `layout.reset_arrangement`), and it has the menu's refusals (nothing of this
  bench's to share, the third state). `layout.save_arrangement_as {name?}`: the
  name is optional (the default above, which its description gives as
  "'<layout>_<this bench>', made unique"; the reply's `layout` is the name it got)
  and an existing one, also in another case, is refused. Both are refused while
  the project sync runs (the menu waits instead). `layout.reset_arrangement` is
  Reset, or Show the shared arrangement now in the third state. The three commands keep the default `control` scope and are not
  `destructive`; Undo reset and Back to my arrangement have no verb (the spec names
  four).
- **Tests.** `tests/test_arrangement_chip.py` (the chip's three states and their
  tooltips through real drags and arrivals; a drag out and back; a solo project;
  View ▸ Arrangement and the navigator's submenu; Q-A9; Share's file diff, one
  publish and one commit, its four refusals, a colleague's newer content, both
  questions, the wait for a sync, the retry once and never twice, a publish that
  fails; Q-A1 with Back to my arrangement across a restart; Reset and Undo reset
  across a restart and with Edit layout on; `before` and a tab click; Save
  arrangement as new layout, its refusals, a failed write and its dialog; the
  full-screen pill and the one-time line; the window title; the four verbs; and,
  from the review: Share and Save as after another project opened during their
  dialog, Share asking again when a later Share arrived during its question or
  with the sync it waited for, the retry ending at a later Share, at 10 minutes
  and with the layout, the API's refusals as the menu's and while the sync runs,
  Save as waiting for a sync, a name in another case (also File ▸ Add Layout), the
  chip after a panel is removed, the one-time line after full screen, an arrival
  by git, and the navigator's real right-click menu) and
  Qt-free cases in `tests/test_arrangement_model.py` (`share_write`, `newer_key`,
  `drop_before`, `stamp_parts`). Changed on purpose:
  `test_hub_layout_republish.py::test_an_arrangement_change_stays_on_this_bench_without_a_write_or_a_republish`
  asserts the chip is lit (§8.5.11), and the first-Share-after-the-upgrade test of
  `test_arrangement_shared.py` the new status line.


#### 8.5.17 As built: PR 15 (the order rider and view state)

(Numbered after 14c's §8.5.16, which is built on a sibling branch.)

15 keeps the order of the channels in a panel with the layout, keeps a chart's Y
zoom and a waterfall's colour range on this bench, and makes a dragged legend part
of the arrangement (Q-A4, Q-A8). What it built, where it differs from the text
above, and why:

- **Modules.** `core/panelorder.py` (Qt-free: the `panel_order` key, `entry`,
  `fit`, `insert_at`, `arranged`, `merged`, `put`, `memory_of`). `core/arrangement.py`
  gains `LEGEND_KINDS`, `legend_value`, `legends_of`, `set_legend`, `with_legends`,
  legends in `canonical`, `fit` and `diff`, the `order` argument of the three
  writes, and the store's `view`, `order` and `order_seen` per layout. The dashboard keeps each panel's order
  (`ui/workspace.py`); the bars, 7-seg and chart panels place a channel by it; the
  chart, spectrum and spectrum + waterfall panels have a `_Legend` whose finished
  drag is a gesture (`ui/panels.py`, `ui/arrangement.py`).
- **Which panels have an order:** bars, 7-seg readouts, and a chart's curves with
  its legend lines (`ORDERED_KINDS`), as §8.5.2 lists them. A spectrum's legend
  keeps its routing order; it was left out because each of its channels has a
  "previous" ghost line in the legend too, and a spectrum rarely shows more than
  one trace.
- **An entry** is the list of the panel's channel keys, in order (bars left to
  right, readouts top to bottom, legend top to bottom and curves bottom to top).
  It is written only for a panel whose order this bench knows and that orders at
  least two channels. A panel's order is known when it came from the file's entry,
  from this bench's memory of it (below), or when the user added the panel or
  routed a channel into or out of it here. An import that has none shows the
  routing order and writes no entry (§8.5.9). An order change alone (re-routing
  the same channels) is not a content change, so it waits for the next content
  write (Q-A8).
- **A channel that appears later goes to its place.** The dashboard keeps the
  order of every channel routed into a panel, also of one whose device or
  recording is not there yet; when it appears it is put at its place, not at the
  end. A channel renamed in Sources keeps its place too (1.4.2 moved it to the end
  of every panel it was on).
- **This bench's memory of an order** is, per layout, the `order` of its
  arrangement store record (written with every `working.json` write while the
  layout is open, each entry with the panel's kind), else `working.json`'s
  `panel_order` when `working.json` is bound to that layout. §8.5.9 named the live
  dashboard first; every reopen path writes `working.json` and the store before it
  imports (File ▸ Open runs the pending autosave, a switch saves the session, the
  catch-up writes `working.json`), so the store holds the live order at that
  moment, and it also survives a rollback that rewrote `working.json`. When this
  bench's own session is shown (startup, a switch), its `panel_order` is this
  bench's newest memory, and the order read is the bound layout file's.
- **The file's entry or this bench's newer one** (added after review). A re-route
  is not a content change, so the layout file keeps its old entry until the next
  content write (Q-A8). The store's `order_seen` holds, per panel, the file's entry
  as this bench last read it (at every open from the file) or wrote it (at every
  write of the layout file). At an import, a file entry still equal to it has not
  changed since, so this bench's memory, which may be newer, wins; a file entry
  that differs is a colleague's newer order and wins. So a re-route survives
  opening another layout and coming back, File ▸ Open of the same layout and a
  restart, and a colleague's order that reached the file while this bench was
  closed is shown at the restart (before, `working.json`'s order won there, and the
  next content write put this bench's old order back over the colleague's). An
  order that reaches the file while this bench has the layout open is, like
  content (decision 5), replaced by this bench's next content write when this
  bench knows an order for that panel; a panel whose order it does not know keeps
  the colleague's entry (below).
- **Entries this build does not apply are written back as found:** one of a panel
  of a kind this build does not know, one of a kind it does not order, and one in a
  form it cannot read (a later version's). A key that names no panel of the file's
  layout nor of the live one (a later version's, a hand edit) stays too. A
  `panel_order` that is not an object (a later version's form) is left exactly as
  the file has it: this bench writes no entries over it (`merged` returns None).
  Only the entry of a panel the file's layout held and the written layout no
  longer does is dropped, with the panel.
- **A content write keeps an order a colleague wrote since** (an addition to
  §8.5.4's "live, known entries only"): the file's entries of panels of the
  written layout whose order this bench does not decide stay (`merged`). An order
  that reached the file while this bench had the layout open (content shows at the
  next open, decision 5) is therefore not dropped by this bench's next content
  write. A solo layout's write merges the same way; a new layout gets this bench's
  entries; `working.json` gets them too.
- **Position in the file:** `panel_order` before `arrangement`, which stays last.
- **The legend's place** is the position of the legend's corner nearest to the
  plot area's edges, as fractions of the plot area, clamped to 0..1 and rounded to
  4 decimals: exactly how pyqtgraph anchors a legend dragged with the mouse, so a
  restore puts it back where it was and it keeps that place at any plot size. A
  finished drag (the mouse released on the legend) is a gesture: it sets that
  legend in the intent and is saved like a separator drag, so in a project with
  colleagues it becomes this bench's `local` (the chip's diff takes a legend more
  than 0.5 point away, or dragged in one tree only), and a new layout (Add Layout,
  a first "Default", Share in 14c) carries it in its key. An arrangement applied
  at an open puts every legend where the tree has it, and back in its default
  place when the tree names none. The signature covers `legends` when there are
  any, so a tree without legends keeps its 14b signature. A plot exported from a
  recording (the off-screen copy) keeps the legend where it is on screen.
- **A blob holds no legend** (added after review). A tree decoded from a session's
  or file's blobs (a 1.4.2 write, a rollback) takes the legends of the arrangement
  it is compared with or replaces (`with_legends`): this bench's record of the
  layout (what it showed), else, at the first 1.4.3 open, the shared arrangement.
  So a legend alone never reads as a rearrangement an older version made: no fake
  `local`, no "Yours is kept" notice, no `before`, and a solo layout's dragged
  legend survives a rollback and goes into the key with the next write.
- **This bench's view (Q-A4)** is the store record's `view` of the layout: a
  chart's Y range with its log mode while the user holds the Y axis at a range of
  their own (Y autorange off), and a waterfall's (or spectrum + waterfall's) colour
  range while the user holds the colour bar where they dragged it. It is recorded
  at every `working.json` write while the layout is open; a user's change of it (a
  Y zoom, its 'A', a colour-bar drag) schedules that write. Every open of the layout on this
  bench brings it back on the panels of the same id and kind. A Y range is in the
  units of its log mode, so it waits until the chart's axis is in that mode (a
  channel's unit sets it when the channel arrives) and gives way to a user's zoom
  or pan that set Y (a pan or wheel along time leaves it waiting). Besides the
  mouse, the right-click menu's Y axis entries (a range typed in, Manual, Auto) and
  View All count as the user's change and save it at once. As before, a new slice
  that the user makes (park, scrub, back to live) fits Y and the colour range
  again, and the next write drops the kept one. The landing an open makes on a
  finished campaign (startup, a switch; and going back to live when leaving one)
  is not the user's: the kept view comes back over it (`_land_at_open`), so it
  survives those projects (added after review). An open that brings back a Y zoom
  says so in its status line ("Chart “Pressure” shows the Y range you set last
  time; the A in its lower-left corner fits it to the data again."), so a curve
  outside a kept range is not taken for missing data. No layout file holds it, and
  changing it writes nothing shared. An unbound session keeps it in the store's
  `unbound` record.
- **Tests.** `tests/test_panel_order.py` (the order module Qt-free; on the
  dashboard: a channel that appears late, no entry for an order this bench never
  knew, entries kept as found, a renamed channel, the Y zoom's log mode; on the
  real window: a file without `panel_order` from a 1.4.2 bench with and without a
  content edit, a fresh bench, a colleague's order arriving while open,
  `working.json`, Add Layout and a solo layout across a restart, the alternation
  of §8.5.9 against an upgraded and a fresh bench (ten 1.4.2 autosaves, reopened by
  a project switch and by File ▸ Open in turn), a dragged legend in a hub project
  and in a new layout, a fresh bench showing a shared legend, the Y zoom per layout,
  a waterfall's colour range across a restart; after review: a re-route not yet
  written against the file's older entry, solo and hub, and a colleague's newer
  one; a colleague's order at a restart; a shared legend through a rollback and
  re-upgrade, a solo dragged legend through one, the first upgrade with a shared
  legend; the kept Y zoom through the landing on a finished campaign, both ways,
  with its status line and a restart; a `panel_order` in a form this build does
  not read; a panel that cannot show its order; the Y menu and a pan along time).
  The alternation's 1.4.2 writes carry a blob of another arrangement, so a bench
  that took the file's blob over its pinned key fails it. The 1.4.2 bench is simulated by
  the file its autosave writes (its whole session, without the keys it does not
  know); the alternation with the real 1.4.2 code stays PR 16's harness.
  `tests/test_arrangement_model.py` gains the legends and the store's `view` and
  `order`; the three probes of `tests/test_layout_fidelity.py` are tests now (the
  view-state probe as a restart of the real window in a solo and a hub project,
  with a real legend drag). Changed on purpose: the 14b signature test (`legends`
  now signs; another unknown key stands in for it), and the 14b content-write test,
  whose `panel_order` fixture became an entry in a later version's form (kept as
  found), because a known entry is now fitted to the panel's routes.
- **Not in 15:** Reset, Undo reset and Share of a legend's place (14c, through the
  arrangement; the integration of 14c and 15 adds the test that drags a legend
  and checks the chip, Reset, Undo reset, the Share's key and a colleague's bench);
  a spectrum's legend order (above); keeping a Y zoom across the user's own
  navigation. A project shared while it is not open (`_write_layout_file`) makes
  its first layout from `working.json`'s blob, so a legend dragged in that
  project's unbound session is not in the new key.

#### 8.5.18 As built: PR 16 (the mixed-fleet harness and the fidelity measurement)

PR 16 changes nothing users see. It runs the released versions next to this one, on
one machine, and measures the arrangement at many window sizes. What it built,
where it differs from §8.5.11, and why:

- **Pinned releases** (`tests/harness/fleet.py`). `RELEASES` pins 1.4.0, 1.4.1 and
  1.4.2 by their tags' commits, so a moved tag cannot change what is tested.
  `source(version)` extracts `ferrodac/` and `server/gen/` of that commit with
  `git archive` into a cache (no worktree, no checkout, nothing written into
  `.git`) and stamps `__version__` as a release build does. `FERRODAC_FLEET_<1_4_2>`
  names an existing tree instead (a detached worktree, an unpacked release),
  `FERRODAC_FLEET_CACHE` keeps the trees between runs, and `FERRODAC_FLEET_CURRENT`
  runs another tree as the new bench. A clone without the release (CI's shallow
  checkout) gets a skip that says `git fetch --depth=1 origin tag v1.4.2`.
- **Benches** (`tests/harness/fleet_bench.py`). Each bench is a process of its own
  that runs the real `MainWindow` of its version, offscreen, on a 3840x2160 virtual
  screen. A bench is a machine: its data root, home, XDG config, QSettings INI, git
  identity, temp dir and host name (the bench label a Share is signed with) live
  under `<world>/benches/<name>`, so starting another version on the same name is
  an upgrade or a rollback of that machine. Real serial ports are guarded as in
  `tests/conftest.py`. The harness drives it line by line (JSON): start, deliver,
  reconnect, offline, online, switch, reopen, rename, add_panel, autosave,
  wait_autosave, sync, add_layout (File ▸ Add Layout with its dialog answered),
  open_layout (File ▸ Open), drag (a real separator drag through the window, which
  returns Qt's state before and after it), plug_in (an instrument in every session
  the bench writes: `export_active` lists it, no device runs, and no bench discovers
  its hardware), deliver_during_sync (the race below), resize, screenshot,
  close, state, and `py` for 1.4.3-only introspection. Only names every version
  from 1.4.0 on has are used, with fallbacks where 1.4.0 lacks one (`deferred`,
  `last_error`, `_layout_content_key`, `_project_sent`).
- **The world.** One hub project and one bare git repository. The hub is the
  suite's `_ProjectsHub` with its record on disk (`FileHub`): a publish is taken
  when its version is higher, through the real wire conversion, and fanned out to
  every connected bench (the echo included) until its next delivery; a reconnect
  sends the current record. The client's `publish_project` is replaced by
  `hub_publish`, which keeps the real method's bookkeeping: a publish sent notes its
  version in `_project_sent`, so the echo of an earlier publish is not published
  again (`_apply_project`), and going offline clears it, as `disconnect` does. The
  harness's offline is the link only (the app still sees its hub projects as
  listed): a publish made offline is dropped, as the client drops it without a
  link, and logged as unsent (`FileHub.unsent`), so the tests count those too. The
  record's `git_remote` is the bare repository, which
  the real `ProjectSyncService` of each version syncs (`allow_local`, cooldowns
  zeroed). The deployed hub's gRPC service is not in the loop: the record rules are
  the ones the suite already models.
- **Deliveries and syncs.** A bench takes the hub's records one at a time, each
  once the git sync the one before started has finished, and every explicit sync
  must succeed. In one of about thirty alternation runs, with records applied 50 ms
  apart, a sync of the 1.4.3 bench had failed with "Not synced: the merge did not
  complete (fatal: stash failed). Nothing was changed." and then backed off for five
  minutes, so the repository lagged behind the record (nothing was lost: the record
  and the bench's file had the change). The probe
  `test_records_applied_while_a_git_sync_runs_do_not_fail_it` keeps this measurable
  (`xfail`, not strict, so its XFAIL or XPASS shows in every fleet run): a colleague
  edits three times and pushes, and a bench starts a sync and takes the three
  records while it runs, 10 to 80 ms apart. With records 10 ms apart it fails at
  once, on 1.4.2 and on 1.4.3 alike: "Not synced: the merge did not complete (Merge
  with strategy ort failed.)": a record's files, written into the folder after the
  sync committed, make git's merge refuse to touch them. With 50 ms it fails only
  rarely. It is 1.4.2's (the record apply and the sync are unchanged in 1.4.3) and
  stayed open here: a fix belongs in the app, not in PR 16. (Fixed in 1.4.6, §8.2
  "Written during a sync": the probe is a plain test for the current version now,
  and 1.4.2's stays the expected failure.)
- **Reading a bench.** `state` returns Qt's own `saveState()` of the workspace and
  the exported layout (with each group's blob); `shown()` decodes them with this
  checkout's decoder into a fitted tree, so every version is read the same way. It
  also returns the status-bar messages since the last state, the copies kept aside
  (`<id>.working-*.json`, `*.restore-failed-*`), device requests, window and
  workspace sizes, and on 1.4.3 the intent and the store.
- **The tests** (`tests/test_mixed_fleet.py`, marker `fleet`, 14 cases and the
  probe above):
  - **Every drag must move** the splits it is meant to move, by at least 2 points,
    on whatever version runs it (`_drag`, from Qt's state before and after). At
    1600x1000 the seeded layout's group box sits at its minimum width and its second
    panel at its own, so a drag inside it moved nothing on 1.4.2 or 1.4.3: the
    arrangements (`_arrange`) now first widen the group box from its left edge, then
    drag inside it in the direction that is not clamped.
  - **The alternation**, 10 rounds, in five variants: the 1.4.3 bench A upgraded
    from 1.4.2 or fresh, × a layout with a shared arrangement (made by File ▸ Add
    Layout) or without one; without one, A shows its own (`local`, fresh) or the one
    it pinned (rule 2: its 1.4.2 one, upgraded; or "pinned", fresh, the blob of the
    1.4.2 bench's last publish, which A's first open decoded by rule 3). The 1.4.2
    bench B runs at another window size (1440x900), with an instrument plugged in
    (`plug_in`), so its writes never carry A's arrangement or an empty device list
    by accident. It reopens or restarts and autosaves (bug b), git-syncs, drags its
    own separators in rounds 1, 4 and 7, and edits content in three rounds (once
    offline); fresh 1.4.2 benches open the project in rounds 3 and 8; A takes it all
    in, reopens or restarts, and edits content every round (twice in round 6, once
    offline). Asserted every round: A's intent and what Qt shows never move, while
    the file A takes in holds another arrangement (in at least 8 of the 10 rounds);
    with a key, A's content write puts the key back into the file, the record and
    the repository with blobs that hold it (the group box's too), and without one it
    never writes a key; that write keeps the file's `version`, `devices`,
    `dock.geometry` and `dock.window` (B's, or the fresh bench's) in all three
    (§8.5.9); content arrives on both sides; each bench publishes once per content
    edit and never otherwise (the restore rides on that publish; an edit made
    offline is one unsent publish and one at the reconnect); no arrangement news
    line; and the upgrade itself changes nothing on screen (G6).
  - A 1.4.0, 1.4.1 and 1.4.2 bench opening the layout fresh (bug b, pushed by git)
    costs the 1.4.3 bench nothing at a reopen and a restart, and its next content
    write restores the key, with blobs (the group box's too) that hold it, in the
    file, the record and the repository (the data-safety review's probe inverted).
  - A 1.4.0, 1.4.1 and 1.4.2 bench's File ▸ Open of a layout 1.4.3 made keeps its
    window, requests no device, and shows the Legacy blob's arrangement (the top
    level within 3 points; 1.4.2's own group restore is bug a).
  - 1.4.0 publishing at every autosave: the key comes back with each 1.4.3 content
    write, no notice, no copy, the arrangement unchanged.
  - Rollback to 1.4.2 and back: 1.4.2 shows this bench's own arrangement (closer to
    it than to the key, with 1.4.2's restore flaws), never touches the store (its
    bytes are compared), drops the key; a drag made under 1.4.2 becomes `local` at
    the upgrade back, with no notice, no arrangement news line and no copy kept
    aside; the shared one stays the key's, the replaced `local` is kept as `before`
    (`older version`), and the next content write restores the key with its blobs in
    the file, the record and the repository, keeping the window 1.4.2 wrote.
  - Two Shares and competing restores: A's Add Layout, then C's Add Layout replacing
    it (a later stamp, another group split too), a 1.4.2 bench drops the key, A
    restores its earlier key, C keeps and restores its later one, and A shows C's at
    its next reopen (with the arrangement news line naming C); file, record and
    repository end on C's key with blobs that hold it. File ▸ Add Layout over an
    existing layout is 14b's only way to give a layout a new shared arrangement;
    Share (14c) joins the tests when it is built.
- **Deviations from §8.5.11, and why.**
  - **Copies kept aside.** "Neither side keeps a copy aside or shows a notice"
    holds while only the 1.4.3 bench edits content (§8.5.9's alternation). Once the
    1.4.2 bench edits content too, 1.4.2's content rule (`reopen_choice`, "changed
    elsewhere" with `wrote`) keeps a session aside whenever a colleague's content
    replaces content this bench wrote itself, on both benches. That is content sync
    (decision 5, unchanged), not the arrangement. The alternation therefore asserts:
    no notice on the 1.4.3 bench in a round where the 1.4.2 bench changed only the
    arrangement, and a copy only by that rule, at most one per such round, holding
    that bench's own last write (`_Copies`): in ten rounds, at most three per bench
    (four for the 1.4.2 bench in the "pinned" variant, whose publish comes first).
  - **1.4.0's bug #20.** A 1.4.0 bench republishes its stale session over a
    colleague's edit (fixed in 1.4.1). The 1.4.0 test shows the layout's latest
    content on 1.4.0 with File ▸ Open in its rounds, and ends with one round of #20:
    the 1.4.3 bench then shows 1.4.0's content with a notice and keeps its own edit
    in a copy (the rule above), and its arrangement does not move.
  - **Order** (`panel_order`, bar, readout and legend order) is PR 15's and is not
    asserted yet.
  - **The fidelity tolerance** is 0.1 point, or one pixel where 0.1 point is less
    than a pixel: Qt lays docks out in whole logical pixels (as in 14a's tests).
- **The fidelity measurement** (`tests/harness/arrangement_fidelity.py`, marker
  `fidelity`, `tests/test_arrangement_fidelity.py`). The two scenarios of §8.5.11 are
  built at 1600x1000 and their arrangement applied there as an intent (as a restore
  applies it). Every split is measured against that intent, the arrangement the app
  keeps and restores: at 1600x1000 first (what the widgets show there is reported
  as `measured`, and must match the intent within the tolerance unless clamped),
  then at 1024x640, 1280x720, 1600x1000, 1920x1080, 2560x1440 and 3200x1800, live
  (a resize: the Keeper) and through a restart (the window left at that size, the
  app closed and started on the same data root), with the error at the first frame
  painted after each. With `QT_SCALE_FACTOR=1.25` the sizes are device pixels, so
  the logical workspace shrinks as on a screen set to 125 %; given as logical sizes,
  the 1.25 run repeated the scale-1 run exactly. A split is clamped when one of its
  laid-out docks sits at its minimum along the split's axis; an area's share when any
  dock of the scope does along that axis. Measured (worst unclamped split, live =
  restart = first frame): scale 1, 0.03-0.14 points; scale 1.25, 0.02-0.19 points.
  - The same rule fixed `_split_errors` in `tests/test_arrangement.py`: it counted
    a dock parked behind a tab (Qt moves it off the area) as clamped, so the root
    split of the 14a scenario was never checked. It holds.
- **What it catches.** With `FERRODAC_FLEET_CURRENT` set to the 1.4.2 tree, all 14
  fleet tests fail (the keyed ones find no key; in the keyless alternations the
  arrangement of the "new" bench moves at the upgrade, or it keeps no arrangement
  record). Mutants of 1.4.3, each run as the new bench: restore never (caught in
  round 1); rule 2 off (round 1 of the upgraded and of the "pinned" keyless
  alternation); a content write that empties `devices` and drops `dock.geometry`
  and `dock.window` (round 1 of the upgraded alternations, and the rollback); a
  restore that keeps the file's group blobs (round 1 of the fresh keyed
  alternation, the fresh-open and the two-Shares tests); a reopen that keeps the
  session aside when nothing changed (the rollback, at the upgrade back). With the
  publish bookkeeping taken out of `hub_publish`, the alternation fails in round 7
  (the echo of round 6's first publish is published again). With the Keeper's size
  pass disabled after the first one, the fidelity measurement reports 147 splits
  off by 20-57 points.
- **What runs where.** The fleet and fidelity tests are opt-in (`tests/conftest.py`):
  they run when `-m` names their marker or with `FERRODAC_FLEET=1` /
  `FERRODAC_FIDELITY=1`, and are skipped otherwise. CI runs both in the job "mixed
  fleet + fidelity" on Linux, which fetches the three release tags first, sets
  `FERRODAC_FLEET_REQUIRE=1` (a missing release fails instead of skipping) and
  uploads the fidelity report. `tests/test_fleet_harness.py` (the hub model, the
  publish stub, the extraction, the state reader, `moved`, the opt-in rule) is
  Qt-free and runs in every job, Windows included. The fleet and fidelity tests
  are skipped on Windows whatever is asked (`tests/harness/optin.py`): the fleet
  reads its benches with `select()` on pipes, which Windows offers only for
  sockets, and Qt splits the virtual screen's path in `QT_QPA_PLATFORM` at the
  drive's colon. They are made for Linux, where CI runs them. Locally: `make
  test-fleet`. On the dev box the fleet takes about 9 minutes and the fidelity
  measurement about 30 seconds.
- **Not in 16:** the design's "1.4.2 blob, restored as today" column (the fleet
  tests against the 1.4.2 tree show its drift instead); the real gRPC hub in the
  loop; a Share variant (14c) and the order checks (15).

### 8.6 Files engine: merging a file two benches changed (decided 2026-12-24, 1.5.0)

Until now one side's whole file won, or the sync stopped. `ferrodac/core/sharedstate/`
merges the shared JSON files field by field instead, and asks where two people changed
the same field. It is pure functions: no git, no disk, no clock, no Qt. The hub records
are merged with it (§8.2, 2026-12-25), and what git brings (§8.2, "Two commits become one",
2026-12-31), and the screen into a layout's file (§8.5.4). How it is used stands in the
package's docstring, what a schema can say in `types.py`, what a conflict entry looks
like in `conflicts.py`, which file is what in `table.py`. Here is why it is so: first the
engine (8.6.1), then the files of a project (8.6.2 to 8.6.6), then what later steps must
keep (8.6.7), and how a person decides (8.6.8).

#### 8.6.1 The engine

- **Every bench merges for itself and gets the same bytes.** That is what makes a lock or
  an elected merger unnecessary. So the engine first puts the two sides in order of age
  (time, then commit id) and from there on does not know which one was "ours"; key order
  comes from the schema, not from a side; new ids come from content. The file says
  nothing about the bench that merged.
- **Nothing is dropped silently.** A change is in the result, or in an entry under
  `_conflicts` with the alternatives and who made them. The one node type that may drop
  something is `Silent`, and it has to say why.
- **A schema per file type, seven node types.** The first design had more: an atomic
  object is a Value; advisory, derived, legacy and newer-wins are one `Silent` with a
  rule; a window is a group of keys in a Record (`together`). A new file type is a schema
  and a row in `table.py`.
- **Missing is not deleted, for a field.** The versions up to 1.4.6 drop fields they do
  not know, and a hub record carries only some. So a missing field counts as cleared only
  if the writers express "cleared" that way (`optional`), the side's oldest writer knew
  the field (`since`), and the side can carry it (`in_record`). For entries of maps and
  lists missing is deleted.
- **What the app does by itself is no edit**: `Silent` fields, a `default` that is filled
  in, the order of a list, `1` for `1.0`. A deletion stands against that. Against an
  edit the item stays, asking Keep or Delete, and gets back what the deletion took along
  elsewhere in the file: its routes, and the readings of a camera view. Open questions on
  an item count as an edit, too, also the one which channel it shows: whoever deleted it
  without having seen them has not answered them. What does go is not named any more: a
  chart that stays is no longer in the box that goes, else every version reports a
  damaged layout.
- **An input that takes one source** (a gauge) is one value, though the file stores it
  the other way round, as members of the source's list (`Map(single=...)`). The union of
  two edits would look merged, and the app would drop one of them at the next save.
- **An entry is a set of alternatives, merged like one.** So it can hold three, and two
  benches that merged the same edits write the same entry. It is open while the field
  holds `in_force`; whoever edits the field has decided, also with a version that knows
  no entries and carries them along (1.4.x does that in `project.json`). An alternative
  that somebody claims again after the question is an answer, and stands against others
  like any new value. And what a merge fills in is no edit: it does not close a question.
- **Ids counted per bench** (`chart-3`, up to 1.4.6): `ids.py` decides whether two are
  one chart, and gives the later one a new id of the form `chart-u` + 10 hex digits. The
  `u` is there because the old counters read a tail of digits as a number. Since
  2026-12-31 the app gives every new panel, detector and processor such an id
  (`workspace._new_id`; 8.6.7), and what has a counted one keeps it for ever.
- **An item with a new id is found again.** Whoever made it goes on calling it `chart-3`
  until the bench has the merge, and `chart-3` is somebody else's in the file it gets then.
  So the next merge first looks what became of the items of the base (`renumbered`); else
  what Anna does to her own chart would be done to Bob's. That is why a new id is made
  from the document of its own side and nothing else: then it can be made again from the
  base. Where somebody had changed the chart before it got the id, `Side.changes` lead
  there; they also tell a chart from a later one that got the same number after it was
  deleted. An item that both sides have and the base has not, because a third bench had
  deleted it, is one item, not two new ones with the same number. What it was like is not
  known then, so whatever differs is asked about, also against a default.
- **Who changed the field, not who was there last.** A side is often several people's
  work. `Side.changes` takes the single commits; without it an entry names the last
  person on that side, and the time of that change decides what is in force.
- **A few files need more than the general rules**, as options of the node types: a value
  that only makes sense with others (`goes_with`), a map whose writers leave entries out
  by themselves (`sticky`), a list where a deletion stands while it is asked about
  (`deletion_stands`), a list where empty means "all" (`empty_is_all`). Where each is
  used stands below.
- **Nested more than 500 levels, a file counts as broken.** Python's own limit differs
  between systems, and written with indentation a small file nested a hundred thousand
  times takes gigabytes.

**Three benches, merged in different orders,** end with the same content and the same
questions, given `changes`. Not promised:

- the order of lists, and `Silent` values;
- which bench is named for a deletion;
- when one of the three gave an object another `kind`: there it is one value, and the
  parts the other two changed may have been put together before or not;
- when all three made the same counted id: "the same chart" is not transitive (A looks
  like B and B like C, but A not like C). Nothing is lost, but there may be one chart
  more. It takes three benches with 1.4.x: a new panel has an id of its own since;
- when benches pull from each other without one shared branch: a chart that two merges give
  a new id at the same time, after different edits, can end up there twice;
- a channel that one bench took out of a chart, or a chart out of a box, while another
  bench deleted that chart or box: it can be back in it, as taking something out says no
  more than the deletion;
- a panel asked to be in one of two boxes, one of which was deleted: the box may go in one
  order and ask Keep or Delete in the other;
- Keep or Delete on a panel in a box, when somebody removes the box and keeps its panels:
  that changes the panel, so it counts as an answer. The panel stays.

With one shared branch this hardly shows, as the first merge pushed is everybody's.

#### 8.6.2 The table: which file is what

| Files | Kind |
|---|---|
| `project.json`, `sources.json`, `source_names.json`, `source_colors.json`, `procedures/instances.json`, `layouts/*.json` | typed: merged by a schema |
| what the app put aside (`*.restore-failed-*`, `instances.json.bad-*`, `<name> (copy from <bench> <date>).json` outside `layouts/`, `procedures/**/*.bak`) | bytes |
| `procedures/**`: the scripts, their texts and templates | code: never merged by itself |
| `reports/procedures/**` | regenerable: every run writes it again |
| other `reports/**`, `media/**`, `papers/**`, `docs/**` that is no text | bytes |
| `**/*.md`, `**/*.txt` | document |
| `.gitignore` | managed |

- **The first row that matches counts, and there is none for "everything else".**
  A file without a row is bytes, which is right for what a person puts into the folder.
  For a file the app writes it has to be a decision. So `test_sharedstate_table.py` uses
  the app and looks what is in the folder then, and also reads the file names in the
  source; it fails when one has no row.
- **A typed file is one at its own place only.** `layouts/old/Main.json` or a
  `project.json` somebody put into `docs/` is just a file.
- **The text of a procedure is code, not a document.** A bench trusts the script, the
  text and the templates together, by their content.

#### 8.6.3 What the schemas say, file by file

What each version drops, fills in and rewrites by itself was measured with 1.4.0 to
1.4.6, not read from the source. Two things decide most of it. 1.4.0 to 1.4.2 write a
whole layout from their screen, some when it is only opened, without what they do not
know. 1.4.3 and later write a shared layout only for an edit, but with everything the
app has filled in since.

- **Layouts.** Panels, readings from a camera view, trend cursors and gas analyses merge
  item by item, and in an item field by field. One value together are: the range of a
  gauge, its scale, the range, step and unit of a slider, the uncertainty band, the size
  and resolution of an export, mass, width and mode of a cursor, the settings of a gas
  analysis. Half of one person's with half of another's would be a state nobody chose.
- **Kinds that are not known** (a plugin's, a later version's) keep their settings as one
  value. 1.4.x writes unknown settings back, so nothing is lost there.
- **The same counted id twice** (`chart-17` made on two benches) is one panel if the two
  are equal, or if they are of one kind and have a channel in common, or the same title
  while one of them has no channel yet. A cursor or a reading that is new itself counts
  there by what it measures, not by its id: a chart of `cur/cur2` that is N2 on one bench
  and CO2 on the other has no channel in common, and is not "without a channel" either.
  Otherwise the two would be one, as most charts have the title the app gave them.
  That title counts as one: a new chart without a channel is taken for the other bench's
  with the same number, and of two group boxes that the app named alike there is one after
  the merge, with the panels of both in it. (Not to count it would double a panel that a
  bench gets twice, from the hub and through git, while somebody works on it.)
  For three kinds of items all this says too little or too much, and something else decides:
  a **cursor** by its mass, as all cursors of a bench share spectrum and chart;
  a **gas analysis** by its spectrum, as the app makes one on every bench by itself;
  a **reading** by the camera view and the region, and on a camera view that is new
  itself by its whole content.
- **A slider's position goes with its range.** It is stored as a number of steps, so
  under the other person's range it would be another output value.
- **`project.json`: start and end of the campaign are one value**, else the campaign
  could end before it starts. The same holds for a bookmark.
- **`sources.json`: an empty list means all channels.** To empty it and to edit it are
  opposite choices, so that asks about the list as a whole. And two lists that would
  merge to an empty one ask too: otherwise "only this one" and "only that one" would
  become "all".
- **A gas analysis as the app makes it** for a new gas composition is the default, so it
  never stands against settings that a person chose.
- **No file and an empty file are the same** for the channel list, the names, the colours
  and the procedures. So nobody is asked whether such a file is to be deleted.

#### 8.6.4 Where nobody is asked

Every `Silent` in the schemas, and why it loses nothing a person wants:

| Field | Rule | Why |
|---|---|---|
| format numbers | the higher | a newer writer raises it |
| layout: `devices` | what is there, else the newer | what was connected to the writing bench. Since 1.4.3 nothing is started from it; 1.4.2 and older empty it by only opening the layout |
| layout: `dock`, a group box's `dock` | the newer; `dock` goes with the arrangement | the window of the bench that wrote it, in pixels. Only 1.4.0 to 1.4.2 read it |
| layout: `arrangement` | the later Share (`shared_at`); one that is there before none | a Share is meant to replace everybody's (8.5). 1.4.0 to 1.4.2 drop it |
| layout: `panel_order` | the newer, per panel; a missing entry is no deletion | the order of the curves; at worst they are drawn in the other bench's order |
| layout: `default_sink` | the newer | the app picks it, and nothing uses it |
| layout: a processor's `input` | the newer | the route into it says the same, and the app takes that one. The question is asked there |
| slider position, toggle state | the newer | where a control stands: the last one to move it is right |
| settings of a gas composition panel | the newer | a copy of the gas analysis behind it, where they are merged and asked about |
| project: `id`, `created` | the first, the earlier | nobody changes them |
| project: `version` | the higher, never more | the number of hub records. A bench that is ahead of the hub publishes over it |
| project: `git_remote`, `origin_id` | what is there, else the newer | the hub hands the address out; 1.4.0 empties it by itself |
| project: `modified` | the later | every applied record sets it |
| a channel's colour | the newer, per channel | the app sets most by itself, and the file does not say which ones a person chose |

Silent fields are also no edit: a deletion stands against them.

#### 8.6.5 What the questions are called

An entry's `label` is made for somebody at the instrument, with the words of the app's
menus and the names on the screen:

    Chart "Pressure" > title
    Slider "Voltage setpoint" > range, step and unit
    Gauge "Chamber" > channel
    Trend cursor "N2" > mass, width and mode
    Output "voltage" of Supply > controlled by
    Name of channel "Ion" (ch1 of instrument a0000000)
    Campaign start and end
    Procedure "Pump-down" > settings

The channel files hold only the id of an instrument, so its label can say no more. The
window that shows the question knows the instruments and the names of today, so it makes its
own title and takes the label only where it does not know the place (8.6.8).

#### 8.6.6 Procedures: a merge must not start anything

A bench where a procedure is switched on arms it as soon as `instances.json` changes.
Whether a script may run at all is decided per bench, by its content, and no merge
changes that. But a merge could start a trusted script in a way nobody asked for. So:

- **Script and settings come from one side.** The settings are one value. If the two
  sides name different scripts (`file`, `template`), the whole entry is one question,
  as the settings and channels are those of another script then.
- **A deletion stands while it is asked about.** Everywhere else an item that one
  deleted and another edited stays in the file. Here it would keep running on every
  bench where it was switched on. The question holds the entry, so *Keep* can bring it
  back.
- **`to_switch_off(before, after)`** gives the entries that are new or name another
  script after a sync. The switch is kept per bench and by id, also after a deletion.
  Without this an entry that comes back runs at once. (The versions up to 1.4.6 do that.)

#### 8.6.7 What later steps must keep

- **The merged bytes are a contract between versions.** Two versions that merge
  differently make different files of the same two edits. They still end with the same
  content, but it costs another merge and can ask about something nobody did.
  `tests/data/sharedstate/digests.json` holds the bytes of 47 merges. When it changes,
  the reason belongs here. (Until 1.5.0 is out, nobody has merged anything, and it may.)
- **A new key** of a panel, a reading or a file gets a line in its schema with `since`,
  so that an older version that drops it has not deleted it. A key without a line is
  kept, as one value.
- **A new file** gets a row in the table.
- **Git sync** (built 2026-12-31, `core/gitmerge.py`; the rest of this list says what of it
  the next steps need). It passes `Side.version` (from the commit; without it a side counts
  as older than everything with a `since`), for layouts always `Side.changes`, as they tell
  which item is which, and for the other files only when a merge asks something: each costs
  the reading of two versions of the file (2 ms for 200 KB). A side that could not be read
  comes back in `aside` and is kept beside the project's folder.
- **The other files follow the new ids of a layout.** The name of a channel, its colour,
  the channel list and the channels of a procedure say `cv/det2` for a reading. If that is
  Bob's after the merge and Anna's is `cv/detu40af58c777`, her procedure would run on his
  reading, and nobody would see it. So the layouts are merged first, all that differ
  between any two of the three versions. `FileMerge.renamed` then says for each version
  what is called otherwise now, and `follow_ids` gives the other files of that version with
  the new ids. That is for all three versions, the base included, and also for files that
  only one side has or changed. With a hub record, the bench's own files are ours, and the
  same holds for those a record does not carry. An id that a second layout has as well is
  left alone, as nothing says which one is meant (the app takes the layout that is open).
- **What was recorded** under `cv/det2` stays there. After a merge that renumbered the
  reading, the bench that made it records under the new id, and its chart shows nothing of
  the time before. The git sync says it (`syncnews`), and does nothing about it.
- **The app's own writers keep `_conflicts`**, or to name one channel would drop the
  question about another, and of a 1.5.0 that counts as an answer. Since 2026-12-25 all of
  them do (§8.2, "Setters change their own keys"); a new writer has to as well. The
  versions of 1.4.x drop them in `source_names.json`, `sources.json` and the procedures'
  entries. (A layout keeps its questions since 1.4.3, `project.json` always did.)
- **A chart with two quantities.** Anna routes a pressure into an empty chart, Bob a
  voltage. Nobody's edit is lost, so nobody is asked. But a chart shows one quantity, so
  every bench that opens the layout makes a new chart for the other one by itself
  (`_migrate_refused_route`). The merge does not know quantities. So the id of that chart
  is made of the two it is about, `unique_id("chart-", chart + source)`, and its title of the
  chart's and the unit, "Pressure (V)": all benches make the same. (Up to 1.4.6 each makes its
  own.)
- **An alternative can name an item that is gone by now**: a gauge asked whether it shows
  `cur/cur1` or a channel, and a third bench has deleted that cursor. The question stays, as
  nobody has answered it, but that alternative cannot be chosen (`answer.possible`).
- **Procedures.** What `to_switch_off` names is switched off before the merged file goes into
  the folder (`ProjectRepo.switches`; hub records carry no procedures). `file` in an entry
  can be any text: that it stays inside `procedures/` is for the app to check, not for the
  merge.
- **Hub records** are merged with the same schemas (built 2026-12-25,
  `core/recordmerge.py`): the record is turned into the documents of `project.json`,
  `sources.json` and the layouts, with `Side(record=True)`, and the last record that was
  applied is the base, made the same way. What a record leaves out because it is empty
  (description, bookmarks, channels) is written out as empty. What it leaves out because it
  says nothing (`git_remote`, `created`, `span`) stays out. Fields a record never carries
  (`in_record=False`) stay as they are in the file, and are never asked about. A record
  carries the questions of the layouts only.
- **1.4.0 to 1.4.2 drop open questions** when they only open a layout. That counts as an
  answer (whoever drops the block closes it), and the value in force stays. A bench that
  gets such a layout as a hub record says that a question was closed and keeps the other
  value in the Log and in `.gone` (`recordmerge.unanswered`). The git sync does the same
  (`SyncResult.gone`, `ProjectRecords.closed`). Since 2027-01-01 it is only said when the
  version that arrived shows that one of these wrote it: no `_conflicts` at all, and the
  arrangement or the order of the channels has gone as well. (A later version drops the order
  only when its panel has gone or has fewer than two of these channels left.) Before, a person
  who kept the value in force was reported as well. What is not noticed now: a layout that had
  neither of the two. There the question is gone and the value in force stays, but nobody is
  told, and the other value is in no list. With git, an older version of the file has it, if a
  sync ran while the question was open.
- **An edit by 1.4.0 to 1.4.2 that meets no other** comes through byte for byte, and so
  without the arrangement. The app deals with that as before (8.5).
- **A save** (built 2026-12-31, `core/layoutsave.py`, §8.5.4) is a merge as well, of the screen
  into the file. Three things of this library it relies on: `renumbered` finds the item that a
  screen still shows under its old id; a question is answered by a side that has changed the
  value and *has the question in its document*, so the screen gets only those it was opened
  with; and a deletion against an edit keeps the item.
- **Unique ids for new panels** (built 2026-12-31) make the rules for counted ids
  unnecessary, but they have to stay while 1.4.x is in use. A merge takes two items with
  one unique id for one item. So what somebody makes gets a random id, and what the app
  makes by itself on every bench gets one that they all arrive at: the chart for a second
  quantity, the analysis of a gas composition panel, and the first chart of a new project,
  which is still `chart-1`. Titles are counted as before ("Chart 3"), so two benches can
  make two charts of that title; the merge keeps both. A processor has no title of its
  own: "Gas composition 2" is counted each time a layout opens, and nothing refers to it.

#### 8.6.8 A person decides (built 2027-01-01)

Two people have changed the same value. Both values stand in the file, the newer one counts,
and nobody loses anything if nobody does anything. The window "Changes to decide" shows them,
with the channels and instruments by name, and a click chooses. `core/sharedstate/answer.py`
is what a choice does to a document, `core/decisions.py` makes the rows and writes the files,
`core/decisionwords.py` has the words. None of them knows Qt.

**An answer goes through the schema,** as the merge does, because a value rarely stands alone.
The two ends of a range are one alternative. A slider that gets another range stays at the
output value it had, as its position is counted in steps of the range. Who deletes an item also
removes what refers to it, as the app does, and questions inside it go too; an alternative of
another question that names it goes from that question. What the schema does not know cannot be
answered ("This needs a newer ferroDAC.").

**The trace.** The answered question stays in the file with the chosen value alone, who chose it and
when. One value asks nothing. It is there so that a second person who chooses otherwise at the same
time is asked about it, instead of one of the two answers getting lost in the merge. It lives until
the next merge that works through the file, or the next save by a 1.4.x: **nothing may depend on
it.** The window uses it for one thing, "Ben · CRYO-PC has chosen …", and says "Decided meanwhile."
where it is gone. Of a question that went with its layout or its chart it says that this is not
there any more: nobody has decided it, and in a layout that only has another name it is asked as
before. The answer's time is at least one second after every alternative, so a PC with a slow clock
can answer too.

**Only what the person saw can be answered.** The entry travels with the row, and `answer`
refuses when exactly this one is not open any more (`token`): another value, another one in
force, already answered. "Choose again" is a new answer to the question as it was before the
first, as long as the place still holds what was chosen here. When somebody has set anything else
there since, also if it is another value of the same question, it stays, and the card says so:
whoever presses the button sees what he chose himself, and not that. There is none after a
deletion: what referred to the item is gone from the file as well. A procedure is the exception, as
its deletion counts while it is asked about (8.6.6).

**Whose question it is.** The chip in the status bar counts only questions with a value that was
typed on this PC. Else five PCs would show a sign for what two people did. Git and a save name both
sides, or at least this PC. A hub record does not say who made it. So when a colleague's PC merges
our record with an edit of his, our value comes back to us without a name. This bench can tell it,
as it knows what it published (`.mine`) until a record has undone it. So the values of ours are
looked up in that moment and kept in `.asked` beside the folder, as (file, field, key of the value),
until the question is closed. Two more places can tell what was typed here: `.gone`, when an older
version had put our value back before the question came, and our last publish, when the link broke
before the hub's answer and the colleague has merged it all the same. Without a hub there are no
such notes, and every value of this PC has its name. A question that was there before the update is
looked up once, with what the notes still know; if they know nothing it stands under "changed on
other PCs". The PC that merges is always named, so at least one of two PCs has the chip.

Questions about the name of a project, its campaign or its sources are in no record. They are in
the file of the PC that has merged, and come to the others by git, after the record has replaced
their value. So in these files a value of ours stays in `.mine` when another one takes its place.

One case is known in which the wrong PC has the chip. A hub record reaches a PC, and its git sync
commits it. A third PC has changed the same value, has no link to the hub, and pulls by hand in
the History window. Git then names the PC that made the commit, not the one whose value it is, and
"You, on this PC" stands there for something nobody has typed there. To leave the name out is no
cure: such a commit can have edits of that PC as well. Any PC can answer, so nothing is lost by
it.

**The rows** (`look`) are made on a worker, from whole files: every writer replaces a file at
once, so this needs no lock and holds nobody up. Only what has changed since the last look is
read again. A made-up large project (50 layouts, 55 questions, 400 channels; the dev box) takes
22 ms for the first look, 11 ms after an edit and 0.1 ms if nothing has changed. A choice in its
largest layout takes 9 ms on the window's thread, and "Keep all" for the 33 questions in it 85 ms.
- *The title* has the name that the thing has now, not the one it had when it was asked.
- *Words:* settings are called as in the panel's own dialog, a channel as on the chart. Two values
  that would read the same get their JSON beside them, so nobody chooses blindly.
- *Changes of yours that are gone again* come from `.gone`: a value that an old PC has put back, or
  that somebody has chosen or typed again, and a question that an old PC has dropped. A line goes
  away when the value is in again, when the file or the item is gone, or after 14 days. Of one file
  and moment there are five at most.
- *Versions.* Who works here with less than 1.5.0 is read from the commits of the last 90 days and
  from the hub, and not asked again until `HEAD` has changed.

**A click** is a save of its own (`Project.change_file`): read, change, and write only if nobody has
written in between, else from the beginning. What was typed on the screen is saved first, if it
is that layout: it may be the answer. "Keep all" writes each file once.

**Procedures.** A choice can bring back a procedure, or give it another script, as a merge can
(8.6.6). What `to_switch_off` names is switched off on this PC *before* the file is written. If
the file then cannot be written, it stays off, and the window says so. Other PCs do the same
when it reaches them by git.

**In the app** (`ui/deciding.py`, for the window and the API alike). A click is *save, answer,
tell*: what was typed goes into the file first, and if that cannot be saved nothing is decided.
Then the answer, in a write of its own. Then the views, the hub and the history hear of it: one
record and one commit ("Decided: title of “Pump 1”"), also for "Keep all". Only the open project
is decided in: a card that was made for another one is refused, as is one whose question is not
open any more.
- *The screen* still has the value of before when the other one is chosen. It is built anew as
  by *Open again*, a second after the last choice or when the window closes, and only if what it
  shows is not what was chosen. Not while a menu or a dialog is open or a mouse button is down.
  And not while a recording or a procedure runs: it waits for the end, also when the window was
  closed meanwhile, and the card says so. Building a screen takes the charts away for a moment,
  which a person who has clicked expects and a measurement must not see. If others have changed
  more in the layout than what was decided, the status bar says it then, once.
- *The base knows what was answered.* The questions of the base (`Seen.marks`) are the open
  ones; a trace is none. And an answer given here takes its question out of it
  (`Seen.without`). Else the next save would think that whoever types the same title again had
  answered a question, and would close a new one that he has never seen.
- *To delete the layout that is on the screen* is refused during a recording or a procedure. The
  procedures that a choice affects are switched off before the file is written, with the reason
  "changed in “Changes to decide”" in the run log.
- *The looks* have a worker of their own, as exports can keep the others busy for minutes. One
  look at a time, 0.3 s after the first event and not after the last, since a bench with a
  record every 0.2 s would never look; and what a look has found is thrown away if something was
  decided here in the meantime. It also looks when the app gets the focus: of a folder that
  another program keeps in step nobody hears.
- *The API* has `project.to_decide` (read), `project.decide` (control) and
  `project.decide_delete` (admin, destructive): whatever takes something away for everybody, and
  *use this one* when that is a deletion. A choice about a procedure needs admin as well, as
  `procedure.*` does. An id is good for one question as it is, and a call with one that has
  changed is refused.
- *The lines in the status bar* that lead to the window ("Layout “Main” has values to decide", and
  what a save says about a value that others had changed as well) come back after other messages
  until they were on for their time. They are over as soon as the window is opened or something is
  decided, and the first one also when nothing in this layout waits for this PC any more. Else the
  line that is there last would say that there is something to decide when there is not.
- *The two signs* stand left of the hub's state, so that it does not move when they come and go.
- *Your name.* **Project ▸ Your name…** is one question for what three places had: the history,
  the value beside somebody else's and the cursor in a shared document. Up to 1.4.6 it was "Git
  identity…", and who gave no address was nobody in all three. It is stored where it was
  (`git/name`, `git/email`, `collab/name`), so a 1.4.6 on this PC goes on with it.
- *Older versions at work* are also known from the hub: each device that a PC announces there
  carries the version of its ferroDAC.
- *What it costs the window's thread*, measured with 50 layouts of 30 charts, 120 channels, git and
  a hub: one choice 10 ms (18 at most), "Keep all" with 40 questions in one file 70 ms (98), in ten
  files 31 ms (38). To build the screen anew takes 0.6 s, as *Open again* does. The look after a
  save is 1 ms on its worker and nothing on the window's thread, and the first look, with 33
  questions, 23 ms on the worker.

**What answers taught the merge (2027-01-01).** The simulation in which people also answer
(8.6.9) has found five mistakes:
- *An answered question in the base asks nothing.* A title was decided, and then typed anew. The
  merge took the trace in the base for an open question that the new title did not know of, and
  asked. An entry with one value is none (`conflicts.asks`).
- *An answer must not get lost when somebody is faster twice.* This bench answers, and before its
  record is up two others come in. For the second merge the base is made anew (`next_base`), and
  a question about a deleted item was left out of it as long as something here was unsent. So the
  question that this bench had just answered looked like a new one, and came back. What was
  answered here stays in the base now.
- *Three people press "Keep all" in the same moment.* The same rule put a question again that a
  colleague had answered, because this bench had decided something about another chart and was
  not heard yet: 34 times in 160 runs. It is there for an edit of the very item, which may be
  news to whoever has deleted it, and now it is only used for that. Nor is such an edit news to
  who has answered that the item stays: it goes in, and nobody is asked (`_kept_by_others`). In
  1,600 random fleets with every trouble at once as many edits are lost as before (3.9 and 3.8 %
  of 50,700, nearly all of them beside damaged files, restored hubs and the git merges of 1.4.x).
- *A change that has become a question is not gone.* Somebody deletes a gauge and a colleague
  changes it: it is there again, with a question. The bench took the record also for one that
  had put a change of it back, said so, and had a second row for it in the window.
  (`Done.in_question`) Nor are a gauge and the channel that went with it two changes
  (`recordmerge.only_connects`).
- *An item that somebody has kept is an old one.* A chart was deleted, one bench had answered that
  it stays, and another typed into it offline. The record did not have it, so the merge took the
  two for new charts that had got one number by accident, and made two of them. The question "kept
  or deleted" had been the sign that the item is older; its answer is one too. And when the next
  save has taken the answer away, it is enough that the other side asks: this version gives no
  new item a counted number (`ids._has_not_added`).

#### 8.6.9 Tests

`test_sharedstate_rules.py` has one small case per rule,
`test_sharedstate_files.py` the bytes, broken files, odd content and speed (200 KB in
60 ms on the dev box), `test_sharedstate_properties.py` random schemas, screens and
fleets with fixed seeds, against a checker that shares no code with the engine
(`sharedstate_random.py`). `test_sharedstate_ids.py` goes on where the first merge of a
counted id ends: the benches work on with the ids they have and merge again, pushes are
refused, and the other files follow.

For the files of a project: `test_sharedstate_schemas.py` has the cases per field,
`_table.py` the coverage of the table, `_records.py` the hub records, `_procedures.py` a
real window whose procedures get a merged file. `test_sharedstate_golden.py` merges
files that the released versions wrote: a layout with every kind of panel, edited by two
people in every pair of versions from 1.4.0 to 1.4.6, gives the same content and the same
three questions. `test_sharedstate_fleet.py` (opt-in, `-m fleet`) lets 1.4.0, 1.4.2,
1.4.5 and the current app open, show and save merged files. The fixtures were made by
`python -m tests.harness.sharedstate_fixtures <folder>`, which needs the release tags.

For a person's answer: `test_sharedstate_answer.py` has what an answer does to a document,
`test_decisions.py` the rows, with every kind of question that the schemas can produce from a
project with every kind of panel, and `test_deciding.py` a click on real files: refused, written
in between, held by another program, and the procedures that it has to switch off.
`test_deciding_in_the_app.py` has the same in real windows: a save that fails, a file held open
by another program, a recording, a dialog, another project, a procedure that comes back, three
PCs at one hub, a repository without a hub, and a folder that is shared with neither.
`test_layoutnews.py` is the sign, `test_decide_verbs.py` the API.
`test_screens_fleet.py` (opt-in, `-m fleet`) lets three real windows work on one layout at
random, with links that break and apps that are killed, and people who answer, answer again
and answer from a list that is a moment old. In the end all files are the same to the byte, no
value counts that nobody has chosen, nobody is asked again about what was answered, and the sign
is there where the screen shows something else. Outside the suite the last state ran with 210
seeds, half of them without the hub's answers arriving: 5,273 edits and 485 rounds of answers.
The files were the same each time, and no chart stood there twice. What is left is in §8.2: two
questions that came again, two about nothing after a lost answer, and two deletions of which
nobody heard.

For the hub records: `test_recordmerge.py` has what a merge makes of the files,
`test_recordstate.py` what survives a crash at every step on the disk, `test_record_exchange.py`
exchanges between benches case by case, `test_record_fleet.py` random fleets on a fake clock
and mistakes planted in them, `test_record_releases.py` the released versions beside them,
and `test_record_intake.py` the real app on a real link.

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

**A save leaves in the file what came while somebody typed (decided 2026-12-31, 1.5.0).**
The editor writes its whole text, 0.6 s after the last key. Up to 1.4.6 that took out what
git, a colleague or another program had brought into the file since the editor last read
it, and the next sync took it out for everybody.

- **The page says from which text its own was made, and Python puts the three together**
  (`docwrite.save_text`, with `sharedstate/text3.py`: lines, no git process, as it runs in
  the GUI thread). The answer is what the file holds then, and the page takes it in if
  nobody has typed on. If somebody has, the next save does the same again, so the page
  needs no merge of its own. It holds the project's lock for that moment (§8.2), or git
  could put a file in between the reading and the writing.
- **The same line on both sides: the editor's stays,** as whoever types sees what is on the
  screen. The file's version goes to `conflicts/` beside the project's other copies, and
  the header says so. Only if a line of it is neither in the text nor in what the text was
  made from: a copy with nothing new in it would be noise.
- **Lines that both only added at one place all stay** (decided 2026-12-31), as at the end of a
  log: those in the file first, they are older. A merge of git does the same, the earlier
  commit first. Else whoever keeps the log together with a colleague would find his lines in
  `conflicts/` every few minutes.
- **What came in is no step of the undo history.** Ctrl+Z took a colleague's lines off the
  page, and the next save out of the file. And it comes in as many small changes, not as
  one large one: the cursor and an open selection stay where they are.
- **A deleted file does not empty the page.** The page shows all there is of the document;
  the header says "deleted", and with the next change the file is whole again.
- **A save that failed is not forgotten:** the page goes on from a text that is not in the
  file. So Python keeps the base of the first one that failed, and the page tries again
  after 5 s, and when it closes. If another document was open in between, the page has read
  the file anew, and that is the base.
- **Closing waits for the page.** Closing a window, removing the panel or quitting within
  0.6 s of the last key lost that text. Now the view goes when the page has saved, after a
  second at most.
- **In a live session** the file gets both, and the session does not take in by itself what
  git brought: every member would do that, and the lines would be there once for each.
  The *Reload from disk* button offers them. **Joining a session** is no edit: the hub keeps
  the text of the last session, which can be older than the file. So the first save after
  joining is made from the room's text. Without a git remote nothing else brings what the
  others wrote, and the room's text replaces the file as before.

`test_docwrite.py` has the save, `test_docs_save.py` the real page: a slow one, a file that
changes at every letter, a full disk, a session that knows less than the file.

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

**Timeline ribbon (request #21, 1.4.2).** The ribbon (`ui/timeline.py` `Ribbon`)
gives each row a fixed pitch, `Ribbon.row_px`: 22 px (`ROW_PX`), or a name's
height plus 4 px with a larger font. Its y range is derived from the plot's pixel
height, so rows never squeeze into each other however many channels there are.
Rows sit at the top; when they overflow, `Ribbon.vbar` (laid out beside the plot
in `scroll_column()`, level with the rows, not the time axis) and an up/down
wheel over the names scroll the y range, while the wheel over the bars still
zooms time and the time axis stays put. Camera lanes scroll with the rows. Names
are drawn in a left column (`_RowGutter`, the plot's left axis), never over the
bars; it is sized to the longest known name (capped; `_fit_name` cuts the
" · device" part first, then the middle of the channel's name, never the end that
tells same-named devices apart, §6.2; full name and
source id on hover) so filtering doesn't shift the time axis, and clicks on it
read no time. The vertical splitter's children can't collapse. The **channel
search** above the source list is a view filter: every word must occur,
case-folded, in the display name (which carries the device) or the source id;
it hides list rows and drops ribbon rows (bars come back from the window's
coverage, no new read); names that resolve late re-run it. It never touches the
project's curation (`lens_fn`), the "All" lens or the checked previews (a
filtered-out checked row keeps its tick and chart; the default three ticks go to
shown rows only). With no match the count and a note over the rows say so. The
box starts empty on every open and is not stored: a kept search would hide
channels in another project or from the next user of a shared PC. Camera lanes
are not filtered.

**Timeline window memory (1.4.3, PR 14d; "Mine" in §8.5.2).** `TimelineWindow` is
WA_DeleteOnClose and rebuilt on every open; up to 1.4.2 it came back at 1100 × 720
with the default split every time. It now keeps, per machine in `app_settings()`:
- `timeline/geometry`: `saveGeometry()` as base64, written at every close of a
  shown window (the app's quit closes it too), applied in `__init__` with
  `restoreGeometry()`; the raw `saveGeometry()` bytes are read too, should a later
  version store those. Qt fits a saved window that no longer fits on the screen
  onto it. Nothing saved, or unreadable (any other type, bytes that are not a
  geometry): 1100 × 720 as before. Read without `type=str`, which raises on bytes
  that are not UTF-8.
- `timeline/split`: the vertical split (charts, video preview, ribbon) as each
  shown pane's share, rounded to 1 ppm, under the set of shown panes
  (`{"charts+ribbon": [0.62, 0.38], "charts+video+ribbon": [...]}`), because the
  video preview hides itself without a camera. Written only after a drag of a
  divider (`splitterMoved`, 400 ms after the last move, or at close if the drag
  has not settled), so an undragged split keeps following the number of rows.
  Applied at the first show, before the first paint, as whole pixels by largest
  remainder, and laid again from the shares (not from the pixels) over every new
  height of the splitter until the window has kept its size for 1 s or the user
  drags a divider: a window reopened maximised or full screen gets its size only
  after it is shown, and Qt would otherwise stretch the pixels laid at the normal
  size, where the panes' minimum heights (charts 80 px, ribbon 130 px) bend them.
  So a split comes back to the pixel at the same height, maximised too, and in
  proportion at any other. When the video preview comes or goes with the window
  open, the split saved for the new set of panes is laid the same way. Nothing
  saved for the panes shown, or unreadable: the default (the ribbon sized to its
  rows), or Qt's own share-out when the preview comes or goes.

Both keys are new and separate from `timeline/state` (ticked channels, speed),
which 1.4.2 and older rewrite whole at every close: older versions neither read
nor drop them, so a downgrade and an upgrade keep them. Nothing in a project or a
layout file changes. The test harness (root `conftest.py`) removes both keys
before every test, so each test's Timeline opens as on a first run.

**The main window on a small screen (user report 2026-12-18).** "The height of the
main window cannot be made smaller than a certain value; not maximised, the bottom
is cut off." A dock's minimum height is its content's, and docks stacked in one
area add theirs up. Measured at the app's 12 px font, title bar included: Events
231 px (a header, two lens rows, the sample chooser, the search box and a list
whose scroll bars alone want 68 px), Workspace 174, Sources and Procedures 149,
Sinks 139, Requests 134, Log 130, Player 67. The window could not be lower than
524 px with the default layout, or 1388 px with all nine docks shown and stacked:
taller than a laptop screen, or than a window brought back on a smaller screen
than it was saved on.
- **Every tool dock squeezes** (`ui/windowfit.py`). The content of Sources, Sinks,
  Events, Requests, Procedures, Workspace and Log (and the Docs placeholder shown
  without QtWebEngine) sits in a `SqueezeScroll`, a frameless scroll area whose
  minimum height is 2.5 text lines (42 px: a panel's header row). A dock now goes
  down to 69 px with its title bar; below its content's own minimum the content
  keeps that minimum and scrolls, nothing is laid over anything. At any larger
  size nothing changes: the area takes the content's size hint (a dock area's first
  layout is the same) and its minimum width (the docks keep their width rules: 280,
  240 and 320 px set on them, Procedures 357 and Sources 312 from their header
  rows), and has no frame, no background and no tab stop (Tab still walks the
  content's controls, and Qt's scroll area scrolls the focused one into view). The
  default window at 1400 x 900 is the same to the pixel. The Player (one row,
  67 px) and the Docs web view (a header row over a page that scrolls itself,
  68 px) stay as they are. Now 301 px with the default layout and 765 px with all
  nine stacked; the minimum width, 677 px, is unchanged. A limit: a 1366 x 768
  laptop leaves about 700 px under its task bar and title bar, room for eight
  docks in one column, not nine (lower than 2.5 lines a squeezed dock would cut its
  header row). Squeezed, a list's own scroll bar shows beside the area's (the area
  pans over the content at its minimum height, the list scrolls its rows, so
  neither can go); squeezed and at its minimum width as well, a dock needs the
  vertical bar's width too and shows a horizontal bar. Only while squeezed.
- **A dock placed by hand comes up whole** (`MainWindow._unsqueeze_docks`, added
  after review the same day). Qt sizes a dock dragged into an area, split off or
  tabbed, and the docks it takes room from, down to their minimums: the squeezed
  ones now, so a Log split over the Player came up 86 px (its header, no line), a
  Workspace dropped under Sources 75 px behind a scroll bar. A turn after each
  placement (`dockLocationChanged`; a drag's lift-out, the drop's slide and a
  restore are none) every dock on show that is lower than its content's minimum
  (its tab group's tallest) gets it back from the docks taller than theirs, when
  the window has room for every dock's content minimum; the minimums hold as
  floors for that one layout pass, as in `_slim_bottom_dock`. Splits are as in
  1.4.4 to the pixel; the dropped Workspace is 174 px (1.4.4: 180, Qt's drop gap
  with its separator). Without the room (a short window) the placement stays as Qt
  made it: the window is never made taller. A restored layout is the saved one,
  a dock the user dragged low stays low; it is lifted back only by the next
  placement, as every dock then is.
- **The fresh start's Player/Log strip is as before.** `_slim_bottom_dock` pulls the
  strip to the Log's size hint; the Log's minimum used to stop it at 130 px, which
  is now the floor of that one resize (`unsqueezed_height`), so the Log starts
  unsqueezed, its header and four lines.
- **A window larger than its screen is fitted onto it** (`MainWindow.fit_to_screen`,
  `windowfit.fit_rect`): shrunk to the screen's available area (minus the task bar
  or panels, with the window's frame) and moved so that its title bar is on it.
  Qt's `restoreGeometry` fits only onto the screen the geometry was saved on, and
  restores nothing when that screen's width differs by more than a quarter (the
  first run's 1320 x 840 then stays, on a laptop too). The fit runs after a
  startup restore's `restoreGeometry` and `restoreState(window)`, before the
  arrangement is applied at the final size (§8.5.5); in `main()` before the first
  `show()` (only the size: the window manager still places the window); and a turn
  after the window is un-maximised. Never when maximised, minimised or in full
  screen (F11): the window manager sizes those, and leaving F11 is unchanged.
  On X11 (checked on Xvfb with xfwm4 after review) the window manager frames a
  window a moment after `show()`, after both startup fits: they assume a title bar
  (`PM_TitleBarHeight`, 24 px), and xfwm4's 29 px bar and 5 px borders left the
  bottom 10 px off a 1366 x 768 screen. Until the frame is known the window is
  asked again every 50 ms for two seconds and fitted with the real frame
  (`_await_frame`; under a window manager that draws no frame the wait runs out
  and the assumed title bar's fit stands): 1320 x 734, the frame exactly 768 px. Un-maximised, xfwm4 gives the normal size back after
  the state change, after that turn's fit (an 1800 x 1200 came back as it was):
  every resize for a second after un-maximising is fitted too; moves are not, so a
  window dragged out of maximised is left where the hand puts it.
- The panels' docks inside the workspace and the Timeline window are not touched
  (their minimums feed the arrangement, §8.5.11).

Tests: `tests/test_window_fit.py`.

**Plot image exports: Light by default (user request, decided 2026-12-18).**
Every chart image (a recording card's 🖼 Plots, the /rec *Export now* of a
document, a procedure's `ctx.plot`, the export dialog's preview) used to be drawn
in the screen's dark theme; on a white page or in print it showed as a dark box
with pastel curves, the palette's yellow nearly invisible. The export settings
gained a `theme`, Light or Dark, next to `width`, `height` and `dpi`, layered the
same way: `EXPORT_DEFAULT` (`ui/workspace.py`) ← the project default
(`export_default`, View ▸ Export defaults…) ← the chart's override (`export_spec`,
⚙ ▸ Export…), key by key (`Dashboard.export_spec_for`). The `ExportConfigDialog`
edits it, and its preview renders the chosen theme; with a chart's override
unticked the preview and the size readout show the project default, which is
what the chart then exports at.

- **Light is the default for new and existing projects.** A spec without `theme`
  (every layout up to 1.4.4, an older bench's dialog, a procedure's bare chart,
  which has no override and takes the project default) exports light; only an
  explicit `"dark"` exports dark (`_common.export_theme`). The release note says
  that exports turn light at the upgrade.
- **The light look** (`ui/exporttheme.py`): pure white background (`#ffffff`, not
  a near-white that would show as a grey box on a white page); the chrome (axis
  lines, ticks, tick labels, axis titles, plot titles, legend text and frame, the
  default outline of bars and error bars), drawn on screen in the foreground
  `#c7d0db`, takes the light ink `#262d36` (14:1); the grid follows as the tick
  pen at its own alpha, a light grey; the legend keeps its transparent
  background; a tag's or a cursor's label keeps its backing fill, turned white at
  the same alpha. Widths, dashes, symbols, alphas, positions and data are
  unchanged: only colours change.
- **The darker-shade rule** (`_common.export_color`, one pure deterministic
  function for every colour a chart draws: the palette, a project's
  `source_colors.json` colours including near-white picks, tag kinds and
  severities, recording spans, σ bands, procedure threshold lines, bars): the
  same OKLCH hue, the lightness lowered just until the WCAG contrast against
  white is at least 3:1 for lines and marks, 4.5:1 for words drawn in the colour
  (tag labels, cursor labels, an axis title in a curve's colour). The chroma is
  cut only where sRGB cannot hold it at the lower lightness; a colour already
  dark enough is returned unchanged; alpha is kept. A line, a mark or a word is
  shaded **as drawn** (`blend`): its blend with the white page at its own alpha
  must reach the contrast, so a tag line or a recording span's edge (150/255
  alpha) takes a deeper shade than the opaque 3:1 one, which at that alpha came
  out about 1.9:1 (`#ffd54f` → `#5e4a00` at 150, blended `#a09569`, 3:1; review
  2026-12-18); a line too faint for even black to reach 3:1 (below ~106/255) was
  meant faint and takes the opaque colour's shade. A fill (a recording span, a σ
  band, a bar) is shaded opaque and keeps its alpha, so a span stays a light
  tint that hides no curve. The light ink is for the chrome alone: a curve or a
  tag someone coloured like the foreground takes its own shade (`#c7d0db` →
  `#8d95a0`), so it stays told apart from a black one. Dark is the identity. The
  palette: `#4fc3f7`→`#1e9fd2`,
  `#ff8a65`→`#e67450`, `#81c784`→`#60a463`, `#ffd54f`→`#b49100`,
  `#e57373`→`#e47373`, `#64b5f6`→`#4a9bda`, `#4db6ac`→`#38a49b`; `#ba68c8`,
  `#a1887f`, `#f06292` are dark enough already.
- **A heatmap stays as it is.** A waterfall's colormap image and a colour bar's
  gradient are exported unchanged, and so is what lies over their drawn pixels
  (tag lines and labels over scans, recording spans across them, the colour
  bar's handles), whose colours were chosen to read on the heatmap. What lies
  beside the image or over its empty rows (a missing scan is NaN, drawn
  transparent, so white on paper; a waterfall whose scans cover only part of its
  window has many) is on the paper and is restyled like a chart's: the test is
  per item, on the image's own values under the item's rectangle. A tag line
  over scans keeps its screen colour also where it runs into the narrow margin
  beside the image. The chrome around them follows the theme.
- **The chart on screen never changes.** `themed_export(exporter, theme)` wraps
  the one synchronous `ImageExporter.export` call: it walks the scene the
  exporter renders (all of it, not only the export item's children: a tag label
  is its line's sibling, a second Y axis's ViewBox a scene item of its own),
  restyles each shown item, renders, and puts back the very pen, brush and colour
  objects it took, then marks the restyled items for a repaint (an axis's cached
  picture is dropped; a bar chart, which pyqtgraph 0.14 paints from pens and
  brushes it caches in `setOpts`, has those caches rebuilt for the export and the
  very cached objects put back, not through `setOpts`, which would re-range the
  live view). The exporter's own `background` parameter is put back too. Nothing
  repaints between the restyle
  and the restore, so the preview, which renders the live chart, leaves no trace;
  the recording and procedure plots restyle their off-screen copies the same way.
  Dark does nothing at all: a dark export is pixel for pixel the image it was.
- **pyqtgraph's own right-click ▸ Export…** (every chart, spectrum, waterfall,
  bar and composition panel keeps it) rendered the live scene as the screen
  shows it: a dark PNG whatever the settings said (review 2026-12-18). For each
  dashboard panel (`Dashboard.add_panel`), `follow_theme_in_export_menu` puts a
  themed dialog behind that menu entry: its PNG and SVG exports, through the
  file dialog or the clipboard and also of the "Entire Scene", run inside
  `themed_export` in the theme of the chart's effective export settings at that
  moment. Size and the other parameters stay the dialog's own (it is the
  user's explicit, one-off choice); CSV, HDF5 and Matplotlib export data, not a
  picture, and are left as they are. No DPI tag there, as before.
- **Older benches** (1.4.0 to 1.4.4, all with the same code here): they store
  `export_default` and `export_spec` verbatim, so a layout carrying `theme` opens,
  saves and syncs with the key kept (`tests/test_mixed_fleet.py`); they ignore it
  and export dark. OK in their export dialog rebuilds the spec from its three
  fields and so drops `theme`: that level then falls back to the one below it
  (the chart to the project's theme, the project to Light). From this version on
  the dialog hands back the keys it has no control for, so a later version's key
  survives it, and a `theme` value it does not know (shown as the Light it
  exports at) is written back as it came unless the user picks a theme.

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

### 17.1 The start: one ferroDAC per data folder (decided 2026-12-22, built 2026-12-24, 1.5.0)

Up to 1.4.6 nothing stopped a second start on the same data folder
(`<Documents>/ferroDAC`). Both processes then wrote the same store, `tags.json`,
`samples.json`, project folders and git clones, fought over the serial ports, and the
second start renamed the running app's log away. The files engine needs "one writer per
data folder" as a fact.

- **The first thing `main()` does** is lock `<data folder>/ferrodac.lock`: before the log
  is rolled over, before the registry, the secrets, the extensions and the drivers. It is
  held until the process has ended, not until the window closes: threads write after that.
- **A second start** shows one message (ferroDAC is already running on this PC, or on
  PC X when the folder is shared; [Try again] [Close]) and touches nothing else. Closed,
  it exits with code 4. It leaves one line in `<data folder>/second-starts.log` (and on
  stderr), not in `ferrodac.log`, which belongs to the running app.
- **Nobody is ever locked out.** The lock is the operating system's (`flock` on Linux and
  macOS, `LockFile` on Windows) and ends with the process, also after a crash, a kill or a
  power cut. Neither the existence of the file nor the process id in it decides anything:
  ids are reused, which also ruled out `QLockFile` and its stale check. A folder that
  cannot be locked (read-only, no permission, a network folder without locks) is used
  unlocked as before, with a warning in the log. Children (git, the web view) do not
  inherit the lock. What does keep it is a ferroDAC that hangs, also one without a window:
  the message says to end that process, and its details name it. It says so only from two
  minutes after that ferroDAC's start on: before, it may still be loading, and the message
  says that instead.
- **Closing takes time.** A second start waits 3 s before it says anything, for a process
  that crashed or was killed and is not quite gone. Once the window is closed, the running
  app writes into the file that it is closing; then the wait is 10 s (the store writer
  gives each of its threads up to 10 s for the last data), and after that the message says
  "still closing".
- **Closing does not wait for a hub that is gone.** The process, and with it the lock,
  lasts until the last background task is done. A sync that hung at closing kept it for
  the two minutes git is given, and on Windows for longer: `subprocess.run` ends git there
  but not its `git-remote-https`, and then waits for that one's output without a limit. So
  5 s after the window is gone the app ends every git that waits for a server (fetch,
  push, pull, clone, the backup bundle before a first sync), with its helpers, and starts
  no more of them (`ferrodac/core/proc.py`, `stoppable`). The next sync does it again.
  Calls to the hub itself end when the app disconnects, a step of its shutdown.
- **Everything else is finished, however long it takes:** commits, merges, exports,
  backups, pinning into the store. A limit that ends the process as a whole was considered
  and rejected: it would leave a project in the middle of a merge, which refuses every
  later sync until somebody uses git by hand, or take an export the user asked for.
- **The text in the file** (PC, process id, version, start time, closing) serves the
  message only. If it cannot be read, the message names no PC. On Windows the locked byte
  lies 1 GiB into the file, where there is no text: a locked range cannot be read by
  others, and in a Documents folder kept by OneDrive the file has to stay readable. The
  file is never deleted: deleting it while it is locked would let the next start lock a
  new one.
- **What it does not cover.** 1.4.x does not know the lock: a 1.4.6 that runs beside a
  1.5.0 on the same folder is not noticed, by either. Two PCs that sync a data folder
  through OneDrive or Nextcloud each have their own copy of the file and are not kept
  apart. On a folder shared over the network, a PC that loses its power keeps the lock
  until the file server gives it up.

The lock is `ferrodac/core/folderlock.py` (no Qt, so a start without a window can take it
as well), the message `ferrodac/ui/onestart.py`. Only `main()` takes it: the tests, the
harness and `--self-check` build their windows without it. Two data folders on one PC do
not meet.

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
- *Built (no silent record failures, 1.4.x, 2026-12-15; client only, no format or
  hub change):* `RecordSync` reads the Ack. A taken record leaves the pending map (only
  unanswered records replay on a reconnect). The hub acks tags and samples before its
  coalesced flush (~1 s), so a hub that dies right after an ack loses the record;
  1.4 re-sent every record of the session on each reconnect and so healed that. Now
  tags and samples keep what was taken and send it once more, quietly, at the next
  session's replay (a hub that holds it, or newer, answers "stale/duplicate"; one
  that lost it takes it back — safe because their tombstones are kept on the hub).
  Projects are not re-sent: the hub writes a project's folder before it answers,
  and keeps no project tombstones, so a re-send could undo a delete. A record the hub
  did not keep — `ok=False`, or `ok=True` with `"stale/duplicate"` — leaves the
  pending map too and is judged against the hub's own copy from the watch: a plain
  re-send is silent; a lost edit (a newer version won, another bench's edit of the
  same version won, a peer deleted it, a newer peer edit undid a delete) is said
  once as a WARNING in the Log, on the status bar and as a "not kept" marker on the
  sync read-out until clicked; the status-bar notice is said once ever (the keys are
  kept in the app settings), since a same-version collision lasts and every connect
  meets it again. The app's connect-time catalog push is marked `resync` (a copy,
  not an edit), so only a same-version collision or an undone delete is said for it.
  A replay goes on past a failing record; a lost link (UNAVAILABLE/CANCELLED) ends
  the session. A replayed tombstone still goes through Publish, never Delete (whose
  bump would wipe a newer peer edit); its loss is now said instead of the record
  silently coming back.
  Project send failures are reported like tags and samples. `MarkerModel.upsert`
  carries the never-synced `run_dir` and `immutable` over from the tag it replaces.
  Stopgap until layouts merge: on a hub project the layout autosave republishes the
  record only when the dashboard's layout content (`MainWindow._canonical_layout`:
  the layout without the window-derived group dock blobs; devices and the panel
  arrangement are outside it) changed since it was loaded or last written — a port
  re-emit or the app closing no longer puts a stale bench's copy over a colleague's
  newer one. Without such a change the open named file is still rewritten (so the
  arrangement and devices persist) while the layout in it is this bench's — the
  dashboard's, or unchanged since this dashboard loaded or wrote it; a colleague's
  layout that a hub record put there is left alone. An arrangement-only change is
  therefore not shared until the next publish of the project. (A hub snapshot of the
  same version put the hub's copy back in the file until the next autosave; since
  1.4.1 a re-sent version is not applied again, §8.2.)
  Renaming, duplicating or deleting a named layout of a hub project now publishes at
  once. Not covered: an edit made while the app
  was never connected that a peer then superseded at a HIGHER version is
  indistinguishable from an old copy without a per-record sync base (Phase 2).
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
  Since 2026-12-16 (user request #17) each of those menus offers **Add recording
  at <time>…** right after it (`Dashboard.set_recording_handler`,
  `on_add_recording(t, visible)`): a recording made afterwards over time that has
  already passed. It starts at the clicked time and ends a tenth of the time span
  the view shows along its time axis later, clamped to now
  (`core.recording.past_span`). An event card has no time axis: its recording
  spans one minute (not a tenth of the time context's window, which in grow mode
  is the time since the app started). The entry is disabled and names the reason
  in brackets at a moment that is now or later, within the last instant before
  now (less than a second left, or 1 % of a view under 100 s), or before 2000 (an
  empty chart's axis shows 1970); the app re-checks on click and says so in the
  status bar. The dialog is the tag dialog in recording mode (`_MarkerDialog(t,
  t_end)`): the type fixed to recording, editable Start and End (stepping
  seconds, nothing before 2000), OK refused for an end that is not after the
  start or lies in the future. It opens in the Label like the tag dialog, so
  "type a name, Enter" never lands in a date. A span over an hour shows what it
  costs (every channel's data over it goes into the project's reports and its
  history) and takes a second OK. OK makes the same closed REC marker ● Record /
  ■ Stop leave (`RecordingController.add_closed`: filed under the active project,
  stamped with the sample at its start, published like a Stop's), then finalises
  it like a Stop: the run bundle export (into a folder of its own:
  `run_<start>_2`… when two recordings start in the same second; its `run_dir`
  update is published again, as after a Stop) and the camera clips, where ambient
  video of that span exists. The export no longer replaces a comment the user
  wrote with "N sources". The tag dialog in turn refuses a typed `recording` or
  `media` type: it used to make an OPEN recording (no end), which the next start
  closed at the last stored sample. The control surface has `record.add {t0, t1,
  label?, comment?}` for the same (no second OK; refused before 2000), and
  `tag.add` refuses kind `recording` without `t_end`. Under the dark theme a
  disabled menu entry is drawn muted (a `QMenu` palette; the app palette gives
  every colour group one text colour).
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
  A new model enters the change-log with the device's next flushed reading, not at the
  moment it is declared, so a chart re-reads its cached models when the log has grown
  (`StoreWriter.device_log_writes`), not when the device announces the change: read at
  that moment, the log still gave the old model, and the band kept it (2026-12-23).
  An accuracy a source no longer declares is logged as `None`, "none from here on"
  (2026-12-24). Only a driver that takes one back writes it: the SDL200, when its sensor
  type goes back to *Not set*. Readers since 1.4.0 take it that way; without the entry
  the last model went on applying to everything recorded later.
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

- **Tool-owned structured truth** — device identity + provenance change-log, tags /
  records, measurements (Zarr): **hub + Zarr**, via the sync channels. Atomic, conflict-
  policied, never hand-edited. **Never a shared editable folder** (write races, no
  atomicity, davfs caching surprises).
- **Human-curated files** — cal-cert PDFs, manuals, rig photos: **a file cloud
  (Nextcloud).** Editing *is* the feature. A hub record **references** the file
  (path/URL); it does **not** copy it into Zarr.

### 20.4 Instruments folder = Nextcloud as the authoritative FILE backend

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
- **GUI-thread scheduling** → a parented QTimer;
- **a hub RPC the GUI needs** → never on the GUI thread: hub metadata (the source
  catalog and its dtypes, coverage) is a cache the GUI reads and a worker fills
  (`HubReadTier.refresh_catalog`, the coverage refresh), and a dialog's hub call
  rides the ReadService with its result marshalled back (§22.4;
  `tests/hanging_hub.py` drives the real window against a hub that never answers).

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
  (tiers, window, view, budget)** — the view (the chart's last settled pan/zoom)
  joined the spec on 2026-12-15 (I-13). One owner per dashboard (the ChartFeed) is
  the ONLY writer of curve buffers; it reconciles on any (mode, window, sources)
  change via `resolver.query` + gap-split. Park, zoom, route-add, scrub, grow-back
  are the same code path: "spec changed → reconcile".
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
- **I-11 Async delivery** (chartfeed.py module docstring, ui-charts-4): a curve
  result that lands after its submit is applied only if it is still current, an
  un-owned result never overwrites samples newer than its own last sample, and an
  owned one requires the key to still be query-owned. Its rule (1), "the newest
  request per (panel, key) wins", is REPLACED by I-13.

Added 2026-12-15 (§22.3, the v1.4.0 hub-load flicker):

- **I-12 Never less.** A curve never shows less than it showed for the same time
  range while a refinement of that range is pending, failed, or coarser. Every
  result is SPLICED over its own span (`ChartPanel.set_window_curve(span=, keep=)`),
  never over the whole curve — only a navigation's window draw (onto a buffer
  `clear_history` just emptied, or the pause redraw) and a new route's first draw
  replace a curve whole. A coarse window result never
  overwrites the span of a finer detail drawn since the navigation, and no result
  overwrites a span its own read failed to serve. Nor does a COARSER detail
  overwrite a finer one (a zoom-out reads the wider view coarser than the zoomed-in
  view was read): each curve remembers the pieces its details served with their
  seconds per point, a base keeps them all, a detail keeps the finer ones. Keep
  means keep what is DRAWN: a detail records only the sub-spans it served, a
  re-route (a fresh buffer: a route toggle; a rename keeps the curve, §6.2) forgets
  the curve's read state, and a keep span that holds no buffered sample takes the
  result. A read IN FLIGHT takes nothing away: it never breaks the line drawn
  across its span (a zoom between two drawn samples keeps the segment joining them
  until the result is spliced in); only a span a read FAILED to serve does (I-14).
  Nor does the sliding window's trim (the live and play ticks, `ChartFeed.
  trim_live`, phase C) cut what a chart whose X the user holds shows: it trims at
  min(window start, view left − one view width); a chart following on autorange,
  and every other panel, at the window start. A held chart therefore buffers like
  the grow mode until 'A' or a navigation releases its X (bounded by the
  CurveBuffer cap and its in-place decimation) — by design, not a leak. A parked
  chart's details accumulate in its buffer the same way; a splice appends in pieces
  of at most half the cap, so a buffer at its cap coarsens in place (its left edge
  pinned) instead of dropping its oldest samples — one batch near the cap kept only
  its own newest samples, or never returned.
- **I-13 The view is in the display spec; supersession is range-aware.** ChartFeed
  holds each chart's wanted view (the last settled pan/zoom). A curve has two
  request slots, BASE (the window envelope: navigation, route backfill, fill
  refresh, retries) and DETAIL (the wanted view), with separate request tags and
  ReadService keys, so a request supersedes only its own slot — a coarse base can
  never cancel or overwrite a finer detail. In the DETAIL slot ONE read is in
  flight per curve: a newer request does not cancel it, it waits as the slot's next
  (a newer one replacing it) and is sent when the read in flight lands or fails
  (not when it came back failed with a retry due: the retry reads the wanted view);
  the read that lands is drawn, spliced over its own span (newest-cancels left a
  drag on a hub slower than the 150 ms throttle with no detail landing at all). In
  the BASE slot the newest request wins (a navigation's window replaces the old).
  Results are dropped only when a navigation (a forced or mode-changing reconcile)
  started a new generation, the key left the owned set, or (BASE) a newer request
  of the slot is in flight. A prefetch fill is NOT navigation: `ChartFeed.
  refresh(filled)` re-requests a base, spliced, only for a curve never drawn or
  failed, drawn empty when a fill brought its source data in its base span, or
  drawn when a fill brought its source data there in a stretch the curve draws
  nothing in (data the hub received after the base read: past the drawn edge, or a
  backlog inside a gap the chart drew). Such a stretch inside a detail piece leaves
  the piece, and the detail is read again: a base keeps every detail piece and a
  gesture inside the last detail asks nothing, so that data was never drawn and,
  once its coverage closed the gap, the line crossed it straight. `filled` is where the fills
  brought data (`PlaybackPrefetcher.take_filled`: the sample extents of the
  chunks fetched with data). A drawn curve the fill holds nothing new for is left
  alone, and a re-read over a span its slot already served is not banded.
  The PARKED spec (phase B): a navigation FRAMES each chart on exactly the window
  (`ChartPanel.frame_window`: no padding, Y keeps autoranging — also for bookmarks,
  jump-to-tag, zoom-to-recording and a campaign landing, through
  `Dashboard.zoom_to`) and that is its view; the base span is the window united
  with the view widened by one view width each side, never past now, at up to 3x
  the pixel budget (a window framed exactly keeps its density); a detail reads the
  view and one view width each side at the view's pixel density. A gesture re-asks
  the base when the view comes within half a view width of the span the base was
  asked for — park, fill, retry, route and gesture all read the same spec. The zoom
  re-query is a leading + trailing 150 ms THROTTLE (the restart-debounce asked only
  once a drag stopped); a gesture whose view is still inside the chart's last detail
  request (half a view width to spare each side, its width within 25 %, none of its
  detail reads failed but for one whose retry is due) asks no new detail. A drag faster than about one view width
  per hub round trip outruns the detail reads: the part of the view no read has
  reached yet shows the loading band until they catch up. A gesture re-queries
  only the charts it MOVED (phase C): the
  chart the user moved and, with View ▸ Link time axes on, the siblings the X-link
  moved with it (`Dashboard._chart_zoomed` passes `linked`) — re-querying every
  chart wrote one chart's range into its unmoved siblings' wanted view. LIVE and
  PLAYING keep the window (and a LIVE zoom its view) exactly; the recording plot
  export (`ChartFeed(view_spec=False)`) draws exactly its window, framed by
  zoom_time as before. The 'A' (auto-range) button of a parked chart, and a linked
  sibling's, frames the window exactly
  (`ChartPanel.frame_target`) and that becomes the view — the plain autorange fit
  the whole buffer (the margins, what a pan drew) with padding. A pause (LIVE or
  PLAYING → PARKED, no navigation) HOLDS each chart's X where it is
  (`ChartPanel.hold_view`, no jump) and that is its view, so the base reads past
  its edges too. Entering PLAYING puts X back on autorange where it is still at the
  range `frame_window` last held (a navigation's frame, a pause, 'A'), so Play
  follows the playhead as before the parked frame; a view the user zoomed stays.
  The prefetcher backfills, per parked chart, the window and the view with a
  quarter view width each side — their union, never the base span's hull, which
  made a drag away from the window backfill every hour in between at full
  resolution (`ChartFeed.prefetch_spans`) — after the window, only for the curves
  the charts draw there (`prefetch_keys`: never a waterfall's trace or a
  gauge-only value) and the window for the ROUTED sources, keeps them protected
  from eviction and stops before the cache is full, so a window bigger than the
  cache settles instead of thrashing; a full cache of protected data is not
  rebuilt by the eviction pass.
- **I-14 Failure is not data.** The chart display reads through the opt-in
  `Resolver.query_display` → `(x, y, failed)` (the hub tier's `coverage_known` /
  `query_strict` raise where `coverage` / `query` answer empty): a span a failing
  tier could not serve keeps what the curve showed there, the read is retried with
  bounded backoff (0.25 s, 1 s, 4 s) from the current spec, and then the curve is
  marked "failed to load" (a label over the plot, elided to its width, the curve
  names in legend order, "— pan or zoom to retry"; the drawing is still kept). One
  chart retry read is in flight per feed: a retry due while another one's read is
  on its way waits its delay again (each held a read worker for the RPC deadline on
  a hung hub). A slot so marked gets one more attempt per prefetch fill (the base
  also on a gesture's first step, never on its 150 ms throttle ticks), its count
  kept: a success clears the label, a failure keeps it without a new retry chain.
  A gesture re-arms a failed detail only once its retries ran out: while its retry
  is due, the retry reads the wanted view (the gesture's); while a read of it is in
  flight, the view waits as the slot's next, its count kept, and is left to the
  retry if that read fails too (on a hung hub every
  gesture re-armed every failed curve, each holding a read worker for the deadline:
  the other UI reads waited 15-28 s, and a user who kept panning never saw "failed
  to load").
  The coverage half applies only to a series no LOCAL base tier
  (RAM, the local store) holds — a locally recorded series is partitioned as
  `query()` does, so an acquisition PC with its hub down shows no failure — and a
  hub that sat on a GetCoverage deadline is asked again at most once a second (one
  that failed fast at most every 0.2 s), by one read at a time (a hung hub must not
  hold both ReadService workers). Every
  other caller of `Resolver.query` / `HubReadTier.query` / `coverage` (exports,
  analysis, procedures, the Timeline preview) keeps the old contract: a failed tier
  reads as no data. The LOADING BAND (phase B, `ChartPanel.set_pending`): where a
  failed span awaiting its retry covers what the curve has nothing drawn in, a
  hatched grey band sits behind the curves ("failed" in the flag colour once the
  retries ran out) and the line never bridges it with a straight segment; a span a
  read already drew is not banded again when a later retry of it fails. A read in
  flight is banded too, but only beyond the curve's drawn extent and within its
  known coverage, and it never breaks the line (I-12). A real recording gap (every
  tier answered) is only a line break, never banded. The band is display-only: the
  plot export never draws it, the export dialog's preview hides it.
- **I-15 Bracketed edges.** The parked chart's display read
  (`Resolver.query_display(bracket=True)`, `ReadService.query_display(bracket=)`)
  also returns the sample at-or-before t0 and the one at-or-after t1 where the
  window opens or closes INSIDE a coverage interval of the tier serving that edge,
  so the line reaches both edges whatever level the read lands on (raw, a raw fold,
  a pyramid level at a recording start); never across a real gap. A local tier
  (store, RAM, prefetch cache) gives it from `read_raw`; today's hub cannot be asked
  (no contract change), so its edge segment is requested a little wider (by at
  least two buckets, at most max(2 buckets, GAP_MIN_S), never past the hub's
  coverage, the budget scaled) and trimmed to one sample beyond each edge. `ZarrStore.query` (the hub's Query servicer),
  `Resolver.query` and the display read without `bracket` answer exactly as
  before (pinned).

Added 2026-12-16 (§22.5, the per-chart completeness indicator):

- **I-16 Complete means compared.** Each PARKED chart — and each LIVE chart whose
  X the user holds: a zoom or pan, or a linked sibling's under View ▸ Link time
  axes (`ChartFeed.live_held`: X autorange off, `ChartPanel.held_x_range`, and a
  wanted view from that gesture), which shows history its gesture re-queried under
  the live tail (I-13 (2)) — says whether all its data is
  in (`ui/chartcomplete.py`, ChartCompleteness, fed by `ChartFeed.on_change` and the
  app's 500 ms tick): a badge in a strip under the time axis, at the right — the
  plot's bottom margin grows for it, so it never covers data or a tick label ("✓
  Complete", "Loading NN %", "⚠ Incomplete — retry"; `ChartPanel.set_completeness`)
  — and one status-bar summary for all charts (`ui/chartstatus.py`), hidden in
  PLAYING and in LIVE while no chart is held. The curves counted:
  `ChartFeed.checked_keys` — PARKED the query-owned ones, LIVE (held) the stored
  scalar curves the gesture re-queried (`_stored_keys`, the parked draw's rule,
  applied at the gesture and kept per chart, `_live_keys`, with a curve routed or
  first drawn onto the held chart since; a set lookup per check, as PARKED's
  `_query_owned` — the rule itself asks the store under its lock), none on a chart
  following the live edge. A chart is COMPLETE only after the data
  it holds for its view (the X range on screen, up to "now" of its last navigation
  or gesture: `ChartFeed.asked_until`; LIVE the live edge, `tc.head`, its gesture's
  reads stopped at, so what the tail appends after it is new data — a held LIVE
  chart neither waits for it nor turns incomplete as the tail moves on; the LIVE
  wanted view is the view on screen, the reads clip it to the live edge) was
  compared with the COVERAGE MAP —
  `Resolver.coverage_display` → `CoverageMap`: the local base tiers' coverage and
  the hub's GetCoverage asked NOW, past the tier's TTL cache
  (`HubReadTier.coverage_fresh`), never the prefetch cache (its coverage is what it
  fetched, empty or not) — asked after the curve's last read settled
  (`ChartFeed.clock`): every covered stretch was served by a read of this
  generation (`ChartFeed.read_state`) and the curve buffer has no hole there wider
  than both GAP_MIN_S and GAP_K times the local drawn cadence (the store's own
  coverage split rule, measured on the drawing). Never while a read is in flight,
  waiting or due, or a read failed over a covered stretch; a DETAIL's failure
  counts against the view even where a coarser drawing exists (the user zoomed in;
  the hub did not answer at that density). A recording gap (not in the map) is
  never "missing". INCOMPLETE: a read failed and its retries ran out; the hub did
  not answer when asked for its map after the read (for a series a local tier
  holds too, only this PC's data could be checked — never "checked against the
  hub"), or no hub tier is attached although one is set up on this PC (an address
  remembered from a connect: `MainWindow._hub_configured`; the same words, "the hub
  is not connected"; a PC with no hub set up is complete against its own map, and
  the tooltip says "checked against the list of stretches this PC holds data
  for" — the hub is named only when a curve's map holds its answer, `CurveCheck.
  hub_checked`); or a missing stretch stayed missing after `_REREADS` re-reads OF THAT
  STRETCH (a hole met later, elsewhere, has its own budget; a map that changed for
  the curve — data arriving — starts the budget over). The badge's click (and the
  status bar's) gives the chart's failed reads a fresh retry chain
  (`ChartFeed.retry`), reads the missing stretches again and asks the hub again;
  a map the hub did not give is asked again by itself every 10 s, so the chart
  turns complete once the hub answers. A missing stretch is read again by the
  periodic pass once the curve is idle and its view settled (`ChartFeed.reread`:
  the stretch leaves the detail pieces, the detail is read from the wanted view);
  for a held LIVE chart both go through the LIVE reads (`_reissue`: the wanted
  view clipped to the live edge, un-owned under the tail; never the parked owned
  window), within the same limits (one detail read per curve in flight, one retry
  read per feed, the map job's);
  a hole such a successful re-read leaves is a gap the map does not split and is
  accepted until the map changes there. A complete chart's map is asked again
  every 10 s (data a hub receives late). The MAP JOB rides the ReadService: one at
  a time (never a second while its worker still runs), the longest unasked curves
  first; it stops asking the hub after `_JOB_BUDGET_S` (the rest go in the next
  job) and at the first ask that sat on its deadline, after which the hub is asked
  again only once per `_BACKOFF_S`, one curve first — a hung hub holds at most one
  read worker for one RPC timeout a minute (§21.4); `coverage_fresh` takes the
  tier's per-series in-flight guard, so the job and a display read never wait on
  one series' deadline together (`(None, None)`: not asked, `HUB_CACHED`). A job
  of periodic re-asks only (maps already compared: late data, a hub coming back)
  starts no sooner than `_DUTY_K` times the last job's length after it — on a slow
  hub that still answers the re-asks keep a read worker busy about a fifth of the
  time, not all of it; a curve not compared yet is asked at once; a key a job
  answered is not asked again by the next. Curves the window reads do not draw
  (processor outputs) are not counted: the badge's tooltip names them, a complete
  chart with such curves reads "✓ Stored data complete", and the status bar ("✓
  All chart curves loaded" / "✓ Stored chart curves loaded · N not checked") counts
  them; waterfalls and spectra are not checked. While playing the badge's strip
  stays (the plot does not jump at play / pause): every hide while playing keeps
  it, the one the feed's notifications make at Play (within a frame) included;
  LIVE gives it back — when a held chart's X goes back on autorange ('A', a
  navigation, going live) its badge hides at once (`on_view_moved`) and the strip
  is given back, and a strip a play kept is given back when it runs into the live
  edge; a held LIVE chart paused keeps its badge (it is checked PARKED from then
  on), so the plot does not jump, and its view wherever it is
  (`ChartPanel.hold_view` returns a view the user set also when it lies wholly
  before the window, so the pause's base reads it and the window: the history on
  screen stays drawn). The plot export (`view_spec=False`) gets the chart's
  retries and then FAILS, naming each curve and span, when a window read could not
  serve a span (`ChartFeed.failed_reads`, `OffscreenPlotRender.missing`) or the
  private re-stream could not read a hub-only series a copy draws from it — a processor
  curve's input, a spectrum's or waterfall's trace (it reads those strictly:
  `_CheckedReplayReader`) —, and when its deadline passes with a stored curve's
  read still in flight or such a series not read yet (a hung hub;
  `still_loading`; a procedure's plot also with the re-stream still feeding
  processor curves — the hub is named only when something waits on it); the data
  exports read through `store.exportcheck.export_checked` (CheckedExportReader): a
  failed hub read, and a hub coverage the hub never gave for a WATCHED source no
  local tier holds, stop the export with the channel and the span named in a
  sentence (`ExportIncomplete`; the hub's own error on its cause, in the log).
  Watched (`Workspace.export_watched_keys`): the channels from elsewhere (a
  hub-announced device of another bench, a recorded channel) routed onto a display
  or into a processor, or named by an API caller's `sources` — never this PC's own
  device, an input or a processor output (stored nowhere: no tier and no hub holds
  it), nor a catalog channel nothing shows (the catalog is every channel the hub
  ever stored, every bench's); for those, and for a watched source whose last-known
  hub coverage holds nothing in the window, it is a manifest warning. With no hub
  tier attached but one set up, a watched source this PC does not hold is a
  warning too. The bundle is written in a staging folder inside the destination
  (`.export-*.tmp`, ignored by the project's .gitignore) and moved into place,
  manifest.json last, only once every read succeeded; the span's media are copied
  after it as before. A stopped or failed export (a full disk too) removes only its
  staging folder, and the destination only when it made it and it is still empty —
  never a file another writer put there (the project sync, a colleague's plots,
  another export). File ▸ Export and a recording card's export show the failure in
  a box; the export at Stop marks the recording's card ("export failed — use ⬇ CSV
  on this card to save it to the project again"): the card's ⬇ CSV then redoes
  that export into the project's run folder (`RecordingController.export_again`,
  run_dir and the boundary commit as at Stop), and it and the doc /rec Export now
  clear the mark. export.csv / export.window take `sources` to export only some
  (this PC's own while the hub is down); export.window's default folder is a new
  one per call. `Resolver.query`, `coverage`, `read_raw(_strict)` keep their
  contracts for every other caller.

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

### 22.3 Reopened 2026-12-15 — the hub-load flicker (v1.4.0 field report)

Report: after loading a past window from the hub through the Timeline, dragging and
wheel-zooming a chart made WHOLE lines vanish and reappear (read as data loss), and
data before the window did not reach the plot's left edge. Not a 1.4 regression:
the view was never part of the I-6 spec, so the zoom re-query was a second writer
with its own window, arbitrated against the window draw by I-11 (1); on 2026-07-13
every prefetch fill was wired to `reconcile(force=True)` (a third, hub-timed
writer of the same slot), and hub-only curves joined the owned + zoom path in
v1.2.1 (5a44748). Root causes: the zoom result replaced the whole curve with the
visible sub-window; each fill redrew every chart over `tc.window` in the zoom's
request slot (detail coarsened, data outside the window dropped, zooms in flight
cancelled); a failed or timed-out hub Query, or a GetCoverage that failed with
nothing known, read as "no data" and erased the curve.

Phase A (landed, I-12/I-13/I-14): the splice write, the base/detail slots, the
fill `refresh()`, and the display read with retries and the "failed to load"
label. Repros: tests/test_chart_hub_flicker.py, test_chart_flicker_writepaths.py,
test_chart_window_edges.py (strict xfails until fixed), invariants pinned in
tests/test_chartfeed.py and tests/test_display_read.py.

Phase B (landed, the left edge — I-13's view spec, I-14's loading band, I-15): a
navigation frames the window exactly, the base and the detail reach one view width
past the view, the zoom re-query is throttled instead of debounced, a coarser
detail keeps a finer one, the parked read brackets its edges, the loading band, and
the prefetcher following the spec (routed sources, protected, capped). The
end-to-end repro (Timeline load, wheel zooms, drags across the window edge, the
prefetcher filling) shows no unprompted drop, no pop and no left-edge gap; it
counts a stretch under the loading band as shown only until the line was first
drawn in the view after the navigation (the chart says the data is coming there,
it does not claim there is none — but a band never stands in for a drawn line).

Phase B review (2026-12-15): the band had brought symptom 1 back — a read in
flight broke the line at the middle of its span, so once a view got narrower than
the base's point spacing (a fast wheel spin after a hub load) the line in view
vanished under the band until the read landed; now only a failed span breaks it.
Also: 'A' on a parked chart framed ~3x the window (the plain autorange over the
margins), a pause kept the left gap, and the parked frame (X autorange off) had
stopped Play from following the playhead; the chart margins were backfilled for
every routed source, traces included. Each is pinned in tests/test_chartfeed.py
and test_prefetch.py; the e2e rig gained a fast wheel spin and the REAL wheel
(`wheel_xy`: ViewBox.wheelEvent zooms X AND Y about the cursor and turns Y
autorange off at the first notch). Field check on helios with FERRODAC_UI_TRACE:
a curve far from the cursor leaving the Y view on a wheel zoom is the wheel's Y
zoom (pyqtgraph), not the data — watch whether users read that as a vanished line.

Phase C (landed, scoped follow-ups): the live and play ticks trim through
`ChartFeed.trim_live`, so `ChartPanel.trim_to` has one caller again (I-6), and a
chart whose X the user holds keeps the history left of its view — a LIVE zoom into
the past used to pop out on every 500 ms tick and back on every settle (I-12). A
gesture re-queries only the charts it moved (I-13): since the splice (phase A)
the unlinked re-query no longer blanked anything, but it kept the unmoved charts'
spec wrong and cost a read per chart and curve on every gesture.

Final review (2026-12-16): a parked chart's accumulated details could reach the
CurveBuffer cap, where the splice's one-batch appends cut the curve's oldest hours
or never returned (the GUI froze); the splice appends in pieces now (I-12). The
fill refresh re-read every curve drawn empty on every prefetch pass (its band
blinking over the chart) and never a drawn one (late hub data never shown): it
follows where fills brought data now (I-13). Load fixes, each measured on the rig:
the prefetcher backfills each chart's window and view instead of the base hull
(I-13); a gesture inside the last detail asks nothing (28 → 8 detail reads per
second of drag for four curves); one detail read in flight per curve, the newest
view waiting (a 400 ms hub: 144 of 174 drag reads cancelled → none, the line under
half drawn 45 → 5 frames); one chart retry read in flight and a failed base's extra
attempt per gesture (I-14); the eviction pass skips a fully protected cache; a
fast-failed hub coverage is re-asked at most every 0.2 s. Before tagging, a field
check on helios with FERRODAC_UI_TRACE (Timeline load, then wheel and drag on a
four-source dashboard): count hub Query timeouts and "Loading / Failed to load"
labels against v1.4.0. Left as a follow-up: details accumulate in the buffer
until the cap (a cost, ~4 ms per splice near it, not a leak); bringing the
samples far outside the view back to base density would bound it lower.

Merge gate (2026-12-16): data the hub received late inside a zoomed view, or a
backlog filling a gap the chart drew, was never drawn and, once its coverage closed
the gap, was crossed by a straight line; a fill now finds the stretches it brought
that the curve draws nothing in and reads the detail there again (I-13). A failed
display Query is logged and counted as `HubReadTier.query` logs it. On a hung hub
the detail retries no longer multiply with the gestures (I-14): a probe read queued
behind the charts waited 16.7 s median, now 8.9 s (main 5.4 s). What remains is the
hub's GetCoverage deadline on every read and gap-break refresh of a curve whose
drawing is kept, where main had blanked it; bounding that belongs to
`HubReadTier.coverage` (one blocking fetch per series at a time, a longer hold after
one that sat on its deadline), not done in this fix (done in 1.4.2: the coverage
hold, §22.4). The startup landing on a
finished campaign frames the charts the session restore brings.

Not done, on purpose: absolute-time bucket anchoring (I-10 bucket timing — the
envelope texture changes on every pan because each read re-buckets from its own
start). Every such grid sits in `ZarrStore.query`, which is also the hub's Query
servicer and what exports, analysis and the Timeline preview read, so anchoring
would need an opt-in display flag threaded through the store, the RAM tier, the
prefetch cache and the buffer decimator, and still could not reach a hub-only
curve (the reported case) without a contract change; the bucket width also follows
the view width, so a zoom would re-texture anyway. It changes texture, never data:
not a fix-release change.

The field answers (2026-12-15): the WHOLE line vanishes (not dimmed), users zoom
with the wheel over the plot, dashboards carry about four sources. The real-wheel
repro on a trending signal (a pump-down, `_Rig(signal=_pumpdown)`) shows the
wheel's Y zoom about the cursor pushing a curve not under the cursor out of the Y
view within a few notches, both curves with the cursor between them, while every
curve's data is in the X view and the zoom re-queries landed: Y autorange is off
from the first notch, so nothing brings the line back. That is pyqtgraph's gesture,
not the data plane. So the mouse wheel over a time chart's PLOT zooms time only and
Y keeps autoranging (`panels._TimeViewBox`; docs/QUICKSTART.md §3): every curve
stays in view. The same goes for a left/middle drag over the plot (pyqtgraph's
PanMode): pyqtgraph's pan moves X and Y, `translateBy` sets both ranges and turns Y
autorange off, so after a wheel zoom a drag into the past along a pump-down froze Y
at the zoomed fit and carried a curve out of it (the report's "dragging and
zooming"; `test_a_drag_keeps_every_curve_in_the_y_view`, the rig driving the real
`mouseDragEvent`); the chart's pan now moves time only. Y zooms or pans with the
wheel or a drag over the Y axis itself (pyqtgraph's axis gestures, axis=1) or
through the view box's right-click ▸ Y axis range; 'A' puts both axes back on
auto. Left as pyqtgraph has them, deliberate two-axis gestures: the right-drag
zoom and the rubber-band mouse mode (the menu's 1-button mode) set Y and turn its
autorange off.

Still open (a strict xfail marks it): the waterfall holding the scan before the
window into its first rows (its scans come from the replay re-stream, which also
drives processors, and `_time_binned` also draws the Timeline preview — a separate
change).

### 22.4 A slow or hung hub never blocks the GUI (1.4.2, field report 2026-12-16)

helios answered nothing for minutes after a reboot (I/O pressure ~90 %) and the
user's app stalled 12.3 s and 49.2 s on a project switch. The stack: the layout
import's `set_route` → `ChartFeed.backfill_route` → `playback._is_trace` →
`Resolver.source_dtype` → `HubReadTier.source_dtype` → a blocking ListSources on
the GUI thread, and a failed one left the catalog unknown, so every hub route
waited the whole deadline again (routes × 4 s). The same code is in 1.4.0.

- **The catalog is a cache.** `HubReadTier.source_dtype` answers from the last
  ListSources and never calls the hub on the GUI thread; the catalog is fetched in
  the background (`refresh_catalog`, on the ReadService): at connect, when the
  HubController's 5 s timer finds one due (every 600 s; 15 s after a key the
  catalog does not list was looked up), one fetch at a time. A failed fetch holds
  the next back (5 s, doubling to 60 s), never retried per call, but the first
  answer the hub gives after a failure (a GetCoverage sent after it) asks again at
  once, ONCE per failure streak: a recovered hub names its sources within moments,
  and one that answers coverage but still not ListSources is asked at the
  backoff's pace. A good answer is MERGED into the known dtypes (a source's dtype
  is set once on the hub, so a short answer never turns a known trace back into a
  placeholder). A worker waits only for the FIRST catalog. A key the hub has not
  named reads "scalar" (the resolver asks the local store and the prefetch cache
  first) and `dtype_pending` says it is a placeholder, which nothing acts on:
  - the route backfill takes the source port's dtype (the live descriptor, the
    historic catalog) as evidence, and a route it backfilled as a scalar is
    backfilled again when the catalog calls the source a trace
    (`ChartFeed.recheck_dtypes`, on the controller's `catalog_changed`), so a
    waterfall still gets its history; the Timeline's tracks likewise (a line
    track of a source the catalog now calls a trace is rebuilt in place);
  - the prefetcher leaves a pending source for a later pass (read on a guessed
    "scalar", a spectrum's ReadRaw answers nothing and the RAM cache marked the
    span filled, which then won over the hub: the waterfall stayed empty there);
  - the pin, which writes each source's dtype into the durable store once and for
    good, asks the catalog itself first (one blocking ListSources on its task,
    past the backoff, `settle_catalog`) and leaves out, and reports, a source the
    hub still has not named ("N not pinned: the hub has not listed them yet").
  The controller compares the hub's list by key: zarr lists groups in a different
  order on almost every call, and a reorder rebuilt every port (and the docks, and
  a layout autosave) on each refresh. While the hub has not listed its sources the
  empty Sources panel says it waits for the hub's list (and how many routed
  sources of the layout wait with it), not "No sources yet".
- **A route binds when its historic port appears.** A layout restored before the
  hub's catalog (or the store's source info) listed a routed source had no port to
  bind: its display never added the source, and the port appearing later bound
  nothing (the chart stayed empty until the next project switch). On a slow hub
  the restore always comes first now, so `_rebuild_device_ports` binds and
  backfills (#8) the routes of every historic port that just appeared.
- **The coverage hold** (the follow-up §22.3 left). A GetCoverage that sat on its
  deadline holds the hub as slow: for 1 s, doubling to 15 s while the probe sits on
  its deadline too, every coverage read on any thread serves the last known answer
  AT ONCE (an `_Unknown` where there is none, so I-14 still reads "not known"); once
  the hold runs out ONE reader asks again (a worker waits for it, the GUI thread
  asks in the background) and the first answer, a fast failure or a good catalog
  ends the hold. A failure of a request sent before the hub's last answer does not
  hold it again. Before, every chart read waited ~4 s per series and per read.
  `coverage_strict` (exports, pin) is unchanged.
- **The audit** (`tests/hanging_hub.py`: a real gRPC server speaking the contract
  whose every RPC hangs until its deadline, a recorder of every synchronous RPC
  started on the main thread, and a heartbeat stall probe;
  `tests/test_hub_never_blocks_gui.py` drives the real MainWindow through connect,
  a project switch with 13 hub routes, park and zoom, the Timeline, Sources,
  Events, File ▸ Export, the curation and backup dialogs, local API reads and the
  disconnect; a stall over 250 ms in which the GUI thread waited at all, or sat in
  hub code, fails it, sampled every 10 ms through the stall). Found and fixed
  besides the catalog: the hub backup folder dialog (ListBackupFolders and
  SetProjectBackup ran on the GUI thread, 10 s deadline each; the listing rides
  the ReadService now and the tree shows "Asking the hub…"; setting the folder is
  an app task, which starts at once rather than behind chart reads queued on a hung
  hub, and the dialog cannot be cancelled while the hub is asked, since the hub
  applies the folder whatever the dialog does), and
  the disconnect (`VideoSyncRunner.stop` joined a pass waiting on GetVideoState,
  30 s deadline, for the whole 2 s join; it closes the channel first now, as
  `SyncRunner.stop` does). Every other hub RPC already ran off the GUI thread:
  sync and video sync (their own loops), the prefetcher, the chart/Timeline reads
  (ReadService), git credentials (git queue, clone task), project download (task),
  video scrub backfill (task), and the stream clients (asyncio loops in `net/`,
  commands and prompt answers non-blocking).
- Also from the same log: the Timeline's second close no longer disconnects the
  markers again, and the hub controller unwires only what its connect wired (a
  disconnect before an agent connect warned "Failed to disconnect", and
  `available_changed` was never unwired, so each reconnect left one more handler).

### 22.5 The completeness indicator (2026-12-16, user request of 2026-12-15)

"The user needs a visual aid that tells them now all the data is in and it's
correct, and data is still loading and not yet complete — and we need to be sure
that in the end the user actually has all the data." Built on phase A/B's read
bookkeeping (I-16). Why a coverage COMPARISON and not "no read pending": a read
succeeds over a stretch the hub has not received yet (an acquisition PC still
uploading) and draws nothing there; counting reads would call the chart complete
for good. The map is the only statement of what exists, so the chart compares its
drawing with it, asks it again periodically, and reads what it lacks. Why the map
is asked fresh, past the hub tier's 3 s TTL: a cached answer from before the read
is no comparison with what the hub held when the chart read. Why the drawn-cadence
hole rule: the hub's coverage says where data exists, not how dense it is; a step
in the drawing wider than the store's own split threshold inside a covered stretch
cannot be a recording gap, a narrower one cannot be told from the cadence and is
left to the read bookkeeping. Why "now" of the last gesture: a parked chart at the
live edge would otherwise be "loading" forever — and a held LIVE chart's "now" is
the live edge its gesture's reads stopped at for the same reason: the tail appends
after it. Why a silent hub is INCOMPLETE even
for this PC's own data: a pruned or reinstalled local store would otherwise show ✓
over a month only the hub holds; an acquisition PC's charts say so during a hub
outage and turn complete by themselves when it answers. Why the job is bounded:
a first version asked every curve in one job and re-asked a job not answered in
30 s while the first still ran — on a hung hub both read workers sat on
GetCoverage deadlines and local chart reads waited a minute (reviewed 2026-12-16).

The e2e rig (tests/test_chart_hub_flicker.py) pins the convergence: after a
Timeline load and wheel zooms and drags on a hub answering in 200 ms and in 1 s
(the map job's GetCoverage calls count as hub round trips there, and the module's
timers run on the frame clock), every chart reaches Complete and draws the hub's
data (each drawn value a hub sample of its bucket, every hub sample inside the
drawn envelope round it, the line at both edges); at EVERY frame a chart says
Complete it is checked independently of the module — no read of it in the rig's
read pool, none due or failed, no stretch where the hub holds samples undrawn and
no drawn extreme outside the hub's samples near it (`_complete_problems`); with the
hub down it ends "Incomplete — retry" and the click (on the badge, or once on the
status bar for two charts) after the hub returns completes it; data the hub
receives late, also a backlog in steps, takes it back to Loading and is drawn,
never Incomplete; real pauses the map does not split, met one by one by zooms,
are each read once and accepted. tests/test_chart_completeness.py pins the map
job on a hung and a slow hub with the real ReadService and HubReadTier (one ask at
a time, a local read never waits, one deadline per backoff; short jobs, every
chart completes) and the states.

Held LIVE charts (2026-12-17, user report on 1.4.3): the check ran only PARKED, so
a LIVE chart the user zoomed out or panned — whose view ChartFeed re-queries from
the store and the hub and draws under the live tail, trim_live keeping one view
width left of it — showed the hatched loading bands but never "Loading NN %" or
"✓ Complete". It is checked now as a parked one (I-16 above): its curves are the
stored ones its gesture re-queried, its "now" the live edge at the gesture, its
re-reads and retry the LIVE reads; a chart following the live edge shows nothing,
as before, and PARKED and PLAYING are unchanged. The LIVE wanted view became the
view on screen (it was the view clipped to the live edge, which never matched the
X range of a view reaching past now, so the check's "view settled" test never
held and a missing stretch would never have been read again). The rig
(tests/test_chart_hub_flicker.py) pins it LIVE: zoomed out across the live edge
over the hub's history, Loading then Complete with the hub's data drawn, late hub
data inside the view read through the LIVE detail, the tail appending and the hub
receiving data after the gesture never taking it off Complete (asked at every
check), 'A' hiding it and giving the strip back; zoomed into the past with the hub
down, Incomplete, and the click reading the view again as a LIVE detail (no
parked margins, un-owned) to Complete. Its independent detector counts the last
hub sample checked in the step that ends at it (a LIVE detail reads exactly the
view, so the next drawn point past it may be the tail, an hour on).
tests/test_chart_completeness.py runs it on the real MainWindow (the local store,
a rubber-band zoom out, the engine's tail, 'A', a read failing its retries and the
click) and pins both sides with fakes.

Its review (2026-12-17) found one cost and three older faults it made visible.
The held chart's curves were the stored-curve rule run on every check — every
500 ms tick, every read state change, every drag frame — and the rule asks the
store under its lock on the GUI thread (`ZarrStore.has`, `source_dtype`) for each
curve no RAM tier holds: 4 lookups a second at rest, ~200 in a 1 s drag against
the gesture's dozen (the lock behind a recorded 7.7 s GUI wait); a hub disconnect
also dropped the hub-only curves from the check, so the badge, the summary and the
strip vanished and the plot jumped, where a parked chart keeps them. The gesture
now names them (`_live_keys`, see I-16). Pausing a chart held wholly before the
window (in 1.4.3 already): `hold_view` gave no view there, so the pause's base
read only the window and replaced the whole curve — the history went blank, the
check said Incomplete and its retry, with no view, read the window again; a view
the user set is now the parked view wherever it is. Play gave the strip back
(in 1.4.3 too): Play's reconcile notifies every chart within a frame and that hide
did not keep the strip, so the plot grew ~19 px at Play and shrank at the pause;
every hide while playing keeps it now. The unchecked curves' tooltip no longer
says they are computed "while the window replays" (live, nothing replays). The rig
pins each: no store lookup at rest and none in a drag beyond the re-queries', the
badge and the plot kept through a disconnect; the history drawn at every frame of
the pause and Complete after it; the plot's height constant through Play and
Pause.

The merge gate's second round (2026-12-16) narrowed the export's stop rule. As
first built it stopped for every source no local tier holds whose hub coverage
could not be fetched — that is also a trend cursor's output (stored nowhere) and
every channel of the hub catalog the app unions into its ports (all benches',
years of them), so during any hub outage every export on every bench stopped,
the one at Stop included, and the message blamed the hub for a channel it never
held. It now stops only where the hub may hold data the user is looking at and
nothing says where (the watched channels above, the hub never having given their
coverage); a failed hub read of a span the hub's last-known map lists still stops
any export, as before this indicator. Why a staging folder: the first cleanup
removed whatever appeared in the destination while the export ran — reports/ is
versioned and synced, so a colleague's file pulled in meanwhile was deleted and
the deletion pushed. Why the re-asks are paced: on a hub answering in a second,
the periodic re-asks of a dozen curves kept one of the ReadService's two workers
on GetCoverage all the time (measured 66–99 %), and local chart reads waited up
to a hub latency whenever the other served a hub read.

Not done, on purpose: processor curves on the interactive charts are not counted
(the shared re-stream still reads a failed hub read as no data; the badge's
tooltip names them, and the plot export reads their hub-only inputs strictly);
the export at Stop is not retried by itself once the hub answers (its card says
it failed; its ⬇ CSV saves it to the project again). Found on the way, not changed: a pyramid-level
read pads one bucket past each edge and clips its time to the edge
(`ZarrStore._query_epoch`), and the resolver ends a segment at a recording gap, so
the last point drawn before a gap inside an epoch can carry the extremes of the
first bucket after it (the hub's Query servicer, frozen in Release 1: a value
drawn at the wrong time at the gap edge, no data lost); a hub coverage that could
not be fetched for a source this PC holds stays a manifest warning in a data
export (the local data is complete; the hub stretches its last-known map lists are
still read strictly).
