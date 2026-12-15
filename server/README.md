# ferroDAC server (hub)

The networked **hub**: the rendezvous between acquiring **agents** (today: the Qt
app publishing its local devices) and **viewers** (other clients that see those
devices *as if local*). Local-first — it runs in Docker on your bench now, and
the same images deploy to a k8s cluster later. See `docs/DESIGN.md` §5.3, §12,
§12.1 for the architecture.

## Status — Milestone 1 (in progress)

**Goal:** a hub that accepts live data from an agent and re-offers those devices
to other clients, transparently — **no storage, no auth, no control yet.**

- [x] `data_plane.proto` — the wire contract (this is the load-bearing artifact).
- [x] hub: in-memory catalog + ingest `Session` + `Subscribe`/`Catalog`/`Watch`.
- [x] `docker-compose.yml` (just the hub for now) + `Dockerfile`.
- [x] headless end-to-end integration test (agent → hub → viewer) — `tests/e2e.py`.
- [x] **net layer** in the app (`ferrodac/net/`, Qt-free): `HubAgent` (publish),
      `HubViewer` (consume), `convert` (app ↔ wire) — round-trip tested with the
      real app dataclasses incl. `Trace` (`tests/net_e2e.py`).
- [x] **Qt wiring** (`ferrodac/ui/hubclient.py`): `HubController` (agent: publish
      `DeviceManager` devices + Engine readings; viewer: inject hub devices into
      the Dashboard via the §6.1 bind-REMOTE branch + feed the Engine) and the
      `Connect to hub…` dialog (Hub menu). Remote devices grey out as placeholders
      when their agent leaves and re-bind when it returns — verified end-to-end
      (`tests/hub_viewer_e2e.py`: real hub + agent + Dashboard, offscreen Qt).

**Milestone 1 done.** Remote devices appear and stream as if local. Next: storage
(VictoriaMetrics / MinIO / Postgres) + the historic `query()` half, then control.

Scope guard: **read-only, live-only.** Remote sinks are *visible but inert* —
control transparency is a later milestone. Storage (VictoriaMetrics / MinIO /
Postgres) and the historic `query()` half of the read interface come after this.

## Layout

```
server/
  proto/ferrodac_contract/v1/data_plane.proto   the contract (source of truth)
  proto/gen.sh                                  dockerised codegen (no host toolchain)
  gen/ferrodac_contract/v1/*_pb2*.py            generated stubs (committed)
  hub/  core.py service.py main.py              the hub (catalog + fan-out + gRPC)
  tests/e2e.py    tests/net_e2e.py              hub e2e · app net-layer round-trip
  Dockerfile  docker-compose.yml  requirements.txt
```

The app-side clients live in the **app** package (`ferrodac/net/`), not here —
they ship with the app. `net_e2e.py` runs them against an in-process hub.

## Run it

```sh
cd server
docker compose up --build            # hub on :50051
docker compose --profile gitea up -d --build   # …hub + the bundled Gitea (:3000);
                                     # NB --profile goes BEFORE `up`, not after
docker compose run --rm hub python tests/e2e.py    # end-to-end test
```

## Record files and rolling back

The hub keeps its tag catalog in `tags.json` (beside `HUB_STORE_DIR`, or at
`HUB_TAGS_PATH`) and the sample catalog in `samples.json` (beside the tags file, or
at `HUB_SAMPLES_PATH`). Since the refs-aware version (DESIGN §18.2) the file is loaded
**rollback-safely** (`hub/records.py`): entries parse one by one with unknown
fields ignored, records nobody touched are written back exactly as they were read,
unreadable entries are kept verbatim, and a file that cannot be read at all (torn
or empty after a power loss, say) is **never overwritten**: the hub moves it aside
to `<file>.corrupt-<stamp>`, logs an ERROR, and starts that table empty with
persistence on (clients re-publish their records on their next connect). Only if
the move fails does it keep the table in memory only until the file is fixed and
the hub restarted. Every write is fsynced before the atomic rename.

At its first start the refs-aware hub copies `tags.json` once to
`tags.json.pre-refs` (never refreshed afterwards). When there was no `tags.json` at
that first start (a new volume, or `HUB_TAGS_PATH` moved), no copy can be a
pre-upgrade file: the hub then never makes one once the file holds a tag with
`refs` or the procedure origin, and logs a WARNING ("no tags.json.pre-refs copy
could be made") at each start. In that case use the `jq` strip in step 2 below.

**Rolling the hub back to a version before refs** (e.g. `ferrodac-hub:pre-…`): an
older hub cannot parse a tag that carries `refs` or the origin
`TAG_ORIGIN_PROCEDURE`, and its loader then persists only the tags it read before
the failure, truncating `tags.json`. So, with the hub stopped:

1. keep the current file: `cp tags.json tags.json.with-refs`;
2. either restore the pre-upgrade file (`cp tags.json.pre-refs tags.json`, only if
   that copy exists and holds no refs: `grep -c '"refs"' tags.json.pre-refs` prints
   0 — a copy taken by a hub before this check may postdate the upgrade; tags made
   since the upgrade are then missing on the hub, and every client re-publishes its
   own on the next connect), or strip what the old hub cannot read from the
   current one:
   `jq 'map(del(.refs) | if .origin_kind == "TAG_ORIGIN_PROCEDURE" then .origin_kind = "TAG_ORIGIN_SYSTEM" else . end)' tags.json.with-refs > tags.json`;
3. start the old image. `samples.json` is simply ignored by an old hub; keep it for
   the roll-forward.

Rolling forward again needs nothing: the new loader reads either file. Upgrade
every client and the hub together before using samples or procedures — an older
client re-publishing a tag drops its non-project refs. A new client connected to
an older hub (no Samples service) says once "this hub has no sample channel;
upgrade the hub" and keeps its samples until a newer hub is connected.

## Backups (Gitea repositories and shared records)

The hub's Gitea holds every hub project's files (layouts, documents, reports,
channel names) and, later, the shared Lab. Neither the hub nor Gitea backs itself
up. `ops/ferrodac-backup.sh` does, from the host's user crontab (DESIGN §23.8,
OPS-1):

```
mkdir -p ~/bin ~/backups/ferrodac && cp server/ops/ferrodac-backup.sh ~/bin/
crontab -e   # add:
PATH=/usr/local/bin:/usr/bin:/bin
17 1 * * * $HOME/bin/ferrodac-backup.sh >> $HOME/backups/ferrodac/backup.log 2>&1
```

Each run writes `~/backups/ferrodac/<UTC stamp>/`: a verified `git bundle --all`
of every non-empty Gitea repository, `hub-records.tar.gz` (the hub's `tags.json`,
`samples.json`, `tags.json.pre-refs` and `projects/`, which holds the documents'
live-editing baselines), on Sundays a full `gitea dump`, and a `MANIFEST.txt` of
SHA-256 sums. A run works in `<stamp>.partial` and renames it only when everything
succeeded; `LAST_OK` names the newest good one. Folders older than 14 days are
removed, never the newest. The script only runs `docker exec` / `docker cp` in the
RUNNING `ferrodac-gitea` and `ferrodac-hub` containers: it never starts, stops or
creates one, so it keeps working while the host cannot start containers. Settings:
`FERRODAC_BACKUP_ROOT`, `FERRODAC_GITEA_CONTAINER`, `FERRODAC_HUB_CONTAINER`,
`FERRODAC_BACKUP_KEEP_DAYS`, `FERRODAC_GITEA_DUMP_WEEKDAY` (1-7, UTC; empty =
never). Pick an hour when the host is quiet (not inside a known stall window).

**Restore.** A repository: `git clone --mirror <owner>__<repo>.bundle <repo>.git`,
then push it to a new or emptied Gitea repo of the same name
(`git -C <repo>.git push --mirror <url>`). Everything at once (database, users,
settings, repositories): the weekly `gitea-dump.zip`, following Gitea's
"Restore Command" documentation for the Gitea version in `docker-compose.yml`. The
hub's records: stop the hub, unpack `hub-records.tar.gz` into its `/data` volume
(see "Record files and rolling back" above), start it. Test a restore now and then:
clone a bundle and compare `git show-ref` with the live repository.

## The contract (`data_plane.proto`)

Two services, one per role:

- **`Ingest.Session`** (agent → hub) — a single **bidirectional** stream the
  agent **dials out** to open (egress-only; the lab takes no inbound). Up:
  `Hello` → `DeviceDescriptor` announces → `ReadingBatch`es → `Retire`/
  `Heartbeat`. Down: `Welcome`/`Ack`, and a **reserved** `Command` (control is
  later — unused in M1, but the channel exists so it never needs the hub to dial
  back into the lab).
- **`Viewer`** (client → hub) — `GetCatalog` + `WatchCatalog` (remote devices
  appear with their **original `(device_uuid, source_id)` keys**, so a layout or
  route built against them works unchanged) and `Subscribe` (the **live** half of
  the unified read interface; the historic `query()` half lands with storage).

Invariants baked into the contract:

- **Full resolution on the wire** — nothing is decimated before sending; the
  store always holds raw. Decimation is read-time, viewer-sized.
- **Compositional identity** `(device_uuid, source_id)` — the UUID is portable.
- **Auth is a reserved seam** — a `token` rides the handshake/requests, accepted
  unconditionally for now; enforcement is a later flip to a metadata interceptor.
- **Versioned** — `contract_version` rides the handshake (Hello/Welcome/HubInfo). It is
  **carried, not yet negotiated**: the hub logs a warning on a mismatch and proceeds
  (does not reject). Full negotiation/rejection is a reserved seam. The value lives once
  per deployable (`ferrodac/net/__init__.py`, `server/hub/core.py`) and must track the
  proto contract; keep them equal.

## Regenerating the stubs

```sh
server/proto/gen.sh        # runs protoc in a container; writes server/gen/
```

The stubs are committed so neither the hub nor the (pip-locked) Qt host needs a
protoc toolchain to import the contract.
