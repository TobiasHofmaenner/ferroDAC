# Writing a device driver

A ferroDAC driver turns an instrument into `Source`s (data out) and `Sink`s (control in).
This page is the contract a driver must honour — the conventions that, until now, lived
only in `ferrodac/devices/lsa31.py` by example. Read `lsa31.py` (a mature serial driver)
and `lsc.py` (a self-describing one) alongside this.

## The two-layer pattern

Split every driver in two, so the instrument logic is reusable outside ferroDAC (cal
stations, flashing scripts) and unit-testable against a fake link:

1. **A dependency-free controller** (`LSA31`, `LSC`) — plain synchronous methods over the
   transport (pyserial, VISA, a socket). No ferroDAC imports, no Qt. This is where the
   wire protocol lives.
2. **A `BaseDevice` wrapper** (`LSA31Device`, `LSCDevice`) — the thin ferroDAC adapter that
   maps the controller onto `Source`/`Sink` and implements the hooks below.

Register by subclassing `BaseDevice` with a `driver = "<name>"` class attribute; discoverable
drivers are auto-found. Set `discoverable = False` for minted-only devices (e.g. Python devices).

## The hooks you implement

| hook | contract |
|------|----------|
| `discover(cls) -> list` | class method; return live device instances. For serial, use the shared arbiter (below). |
| `_connect(self)` | open the link, verify identity, seed sink state from the **real** instrument. Raise on failure. |
| `_disconnect(self)` | close the link. **Leave physical outputs as the operator set them** — an implicit change on disconnect is an unsafe surprise. |
| `_read(self, source) -> (float, int)` | one channel's value. See the read contract. |
| `_write(self, sink, value)` | apply a control write. Raise on refusal — a refused command must never *look* accepted. |

### The `_read` contract

`_read(source)` returns **`(float value, int status)`**:

- `value` is **always a float**, whatever the source's declared dtype — a bool is `0.0/1.0`,
  an enum is its **option index**. The data plane (`Reading.value`) carries a float.
- `status` is `0` for a good reading, **non-zero for "no reading this cycle"** (with
  `value = NaN`). Return `(math.nan, 1)` for an invalid/unavailable/out-of-range sample —
  never a bogus number.
- When the instrument itself names the reason it has no value, return the matching code
  from `ferrodac/core/reading.py` instead of `1`: `STATUS_UNDERRANGE`, `STATUS_OVERRANGE`,
  `STATUS_SENSOR_OFF`, `STATUS_SENSOR_ERROR`, `STATUS_NO_SENSOR` or `STATUS_IDENT_ERROR`
  (the TPG 256 A maps its `PRx` status this way). It is still no data (never stored, a
  gap on a chart), but the readouts and the `source.read` verb show the word
  (`status_text()`: "Underrange") where a failed read shows "----". Keep `1`
  (`STATUS_FAILED`) for a failed read (link down, timeout, unparseable reply) and `2`
  (`STATUS_INVALID`) for a value the instrument flags invalid without saying why.
- `_read` runs on the device's poll thread under the platform's per-device lock (`_guard()`).
  Keep one acquisition instant shared across a cycle's sources (query the instrument once,
  cache for at most half a poll period — see `LSCDevice._fresh_meas`).

### `Source.dtype` vocabulary

The legal tokens (the router in `net/convert.py` is the authority) are: `float`, `bool`,
`trace`, `string`, `enum`, `image`, `video`, `waveform`. Because `_read` always emits a
float, scalar and categorical channels declare **`float`** (or `bool`) — declaring `"int"`
or `"str"` (which are *not* tokens) makes the router fall back and **drops the channel from
curation, CSV export, charts, and control readback**. Today `float`/`bool`/`trace`/`image`
render fully; `string`/`enum`/`waveform` are recognised by the wire but not yet first-class
in charts. (The processor pipeline's `plugin.DTYPES` — `float`/`bool`/`trace` — is a separate,
narrower vocabulary for source→processor→widget ports.)

### Channels that change while the device runs

When what the instrument offers can change (gauges plugged into a controller), look for
it in **`_before_cycle()`**: called once per poll cycle, on the poll thread under the
device's lock, before the channels are read, also while there is no channel at all. Ask
at an interval of your own (the TPG 256 A: every 5 s), and make sure a garbled reply
cannot create a channel. On a change:

- build new lists and **replace** `self._sources` / `self._sinks` whole (`describe()` reads
  them on the GUI thread), set `_sink_values` and `set_uncertainty(...)` for what is new,
- then call `_mark_sink_dirty()`: the app announces the device again within 2 s, here and
  through the hub.

Keep a channel's `id` for good, and keep the channel when its sensor is unplugged (its
readings then say `STATUS_NO_SENSOR`): charts, routes and recorded data go by the id. With
`channels_follow_hardware = True` on the class, a channel that appears is also shown in a
project that shows the device. Set it only when the channels are what is plugged in and are
known by the time `_connect` returns, never for a list that fills up or changes as the device
learns its configuration.

## Emitting tags (alarms / events) — `emit_tag`

A device raises an event (a leak, a gas-detected crossing, a FIB timeout) by building a
device-origin `Marker` and calling `self.emit_tag(marker)` (DESIGN §7.3). The platform
injects the sink when the device goes active (`DeviceManager` → `device_tag` → the TagStore);
until then it is a safe no-op. **Do not invent your own tag callback** — `set_tag_sink` is a
platform hook, not a driver one. Build the `Marker` with `origin_kind=ORIGIN_DEVICE`,
`origin_id=self.data_id`, a `severity`, and `immutable=True` (an emitted fact); see
`LSCDevice._event_to_tag`.

## Two of your instruments on one bench

Give the device a plain name; do not add the port or a serial to it. While two devices
share a name, ferroDAC shows what tells them apart, e.g. the port (DESIGN §6.2). If your
instrument reports its OWN serial number, say which id carries it, as `<prefix>:<serial>`:
`instrument_serial = "instance_id"` or `"hardware_id"` (class attribute). Leave it unset
when the id holds a USB adapter's serial.

## Serial ports: claim before you open

On Windows a serial port opens exclusively: a second open fails with "Access is denied",
even from another thread of the same process. Discovery probes every port with every
serial driver while devices connect, so ferroDAC's own opens must never overlap. Every
open therefore goes through a claim in `core.serial_arbiter`, whose one claim set is
`PORTS_IN_USE` (a port in it is claimed: by a probe while it probes, by a device while it
is connected). The module docstring holds the full contract; in a driver:

- **Probe under a claim.** In `discover()`, run each probe through
  `probe_claimed(port, probe_port, who=cls.driver)`. It claims the port at the moment of
  probing (a port a device claimed after your sweep began is skipped), runs the probe,
  keeps the claim `CLOSE_SETTLE_S` (0.1 s) after the probe closed the port, and releases
  it in a `finally`. `(False, None)` means "no verdict": cache nothing, the next pass tries
  again. You also get it while some device waits to connect to the port: it goes first.
- **Inside ferroDAC, say what is sure.** Its own drivers also pass `sure=`, a function of
  the probe's result: true when no other instrument gives that evidence (it named itself),
  and the other drivers then leave the port alone (DESIGN §5.5). When in doubt it is not
  sure: a wrong guess would hide the real instrument. The probe of a sure find is repeated
  every 20 s, so it must not change anything at the instrument. Write `who` as a fixed name
  there, not `cls.driver`: an extension's subclass of the driver is then offered next to it
  instead of hiding it. In an extension leave
  `sure` out: ferroDAC up to 1.4.6 does not know it, and without it your driver looks at
  every free port as always.
- **Probe closes the port** — `discover` must not hold it open.
- **A busy port is not a verdict.** In `probe_port`, an open that fails with
  `serial_connect.port_busy(exc)` (Windows "Access is denied" in any language, POSIX
  EACCES / EBUSY, a failed exclusive lock) must raise, not return `None`; `None` is cached
  as "not my instrument" until the port is unplugged.
- **Connect under a claim.** Give the device a `PortClaim(port)`. `_connect` calls
  `acquire()` BEFORE opening (it waits up to `CONNECT_CLAIM_WAIT_S`, 3 s, for a probe in
  flight, then raises `PortBusy`), keeps the claim on success and calls `release()` on any
  failure; `_disconnect` calls `release()` after closing. A `PortClaim` frees only what it
  holds, so never `discard` from `PORTS_IN_USE` yourself, and never another driver's port.
- **Let a busy connect raise.** The manager retries a connect whose failure is
  `port_busy` (0.25, 0.5, 1, 2, 4, 4 s, then it reports the last failure); any other
  failure is reported at once.

```python
from ..core.serial_arbiter import PORTS_IN_USE, SERIAL_LOCK, PortClaim, discovery_ports, probe_claimed
from ..core.serial_connect import port_busy

def probe_port(port):
    try:
        ser = _open_serial(port)
    except Exception as exc:
        if port_busy(exc):
            raise                      # held by someone else: no verdict yet
        return None                    # cannot open: not ours
    try:
        ...                            # identify, then close
    finally:
        ser.close()

class MyDevice(BaseDevice):
    _cache: dict = {}
    _active_ports = PORTS_IN_USE
    _cls_lock = SERIAL_LOCK

    def __init__(self, probe):
        ...
        self._port_claim = PortClaim(probe.port)

    @classmethod
    def discover(cls):
        present = {p.device for p in discovery_ports()}
        with cls._cls_lock:
            to_probe = [p for p in present if p not in cls._cache and p not in cls._active_ports]
        for p in to_probe:
            ran, res = probe_claimed(p, probe_port, who=cls.driver)
            if not ran:
                continue               # claimed or busy: next pass
            with cls._cls_lock:
                if p not in cls._active_ports:
                    cls._cache[p] = res
        ...

    def _connect(self):
        self._port_claim.acquire(should_stop=lambda: self._stop_requested)
        try:
            self._ser = _open_serial(self._port)
            ...                        # identify
        except BaseException:
            ...                        # close what was opened
            self._port_claim.release()
            raise

    def _disconnect(self):
        ...                            # close
        self._port_claim.release()
```

`lsa31.py` is the shortest complete example (a `BaseSerialDevice` helper to own this is a
planned cleanup — `AUDIT-2026-07`). The Windows-exclusive fake in
`tests/winserial_fake.py` runs a driver's real `discover()` / `_connect()` against these
rules (`tests/test_device_threading.py`).

### Reading a field report ("access denied", a device that will not connect)

Which lines of the run log (`ferrodac.log`, `<time> <LEVEL> <logger> <message>`) settle it:

- `WARNING manager <iid>: connect failed: <error>` (also in the status bar) is the final
  failure, after the retries. `<error>` tells who held the port:
  `COM3 is in use (claimed by a discovery probe or another device)` is ferroDAC's own
  arbiter for the whole budget (a bug: report it with the log); `could not open port
  'COM3': PermissionError(13, ...)` is another program (or a handle Windows never freed)
  for the whole budget: close that program; `FileNotFoundError(2, ...)` is a port that is
  gone.
- `INFO manager <iid>: port busy, retry n/6 in x s (<error>)` is a connect that met a
  busy port and is retrying; it should end in a connected device. Seen once or twice
  after a hot-plug or at startup: harmless. On every connect: the settle
  (`CLOSE_SETTLE_S`) is too short for that adapter.
- `INFO ferrodac.core.serial_arbiter discovery: COM3 busy for <driver> (<error>); not
  cached, probed again next pass` (once per driver and port) is a probe that found the
  port held outside ferroDAC's claims: another program, or a handle not yet freed.
- `INFO manager discovery: <Driver> took N s` (at 1 s and more) and `INFO manager
  discovery pass took N s` time the sweep: a probe holds a port for at most about that
  long.
- `WARNING devices.edwards_next edwards_next: an Edwards USB device at COM5 cannot be
  opened: ...` (once per port) is the Edwards driver's "denied" verdict, retried every
  30 s.

## Serial specifics

- **Know your hardware's hazards.** Example: on a SAM3X/Arduino-Due, opening the port at
  **1200 baud triggers the bootloader** and resets the instrument — the `LSC`/`LSA31`
  constructors reject 1200 outright (defence in depth). Encode such rules in the controller.
- **An instrument that only sends** (BPG400, SDL200) is listened to, never asked: bound the
  listening in `probe_port`, offer it only on evidence no other instrument gives, and
  without a checksum time the bytes too (DESIGN §5.4). Extra probing slows every driver's
  discovery, so end it as soon as the bytes rule the instrument out.
- **Resync after a timeout.** A timed-out reply can leave the stream offset by one; flag it
  and flush the input buffer before the next transaction (`LSC._desynced`) so a command can
  never read the *previous* command's reply.

## Which instrument is it? (`hardware_id`)

The hardware id is how ferroDAC recognises the *same instrument* again, also on another
computer: a layout opened there gives a device with the same id the same uuid, i.e. the
same channels (DESIGN §6.1). Build it as `<PREFIX>:<serial number>`, the instrument's own
serial number first, else the USB adapter's. When there is neither, `<PREFIX>:<port>` is
fine for this computer, but it says nothing on the next one, where another instrument is
on COM3. Say so with what the probe found:

```python
super().__init__(
    ...,
    hardware_id=f"MYDEV:{probe.serial or probe.port}",
    port_identity=not probe.serial,        # usb_serial_is_own(...) for an adapter's serial
)
```

A layout from another computer then never hands its uuid to your device; the user adds it.
Without `port_identity=` the id's text decides (`core.identity.names_only_a_port`). That
text also decides for a saved device that is not plugged in: override the class method
`port_only_id(hardware_id)` when your ids do not follow `<PREFIX>:<serial or port>`.

## Rate & lifecycle

Declare a `RateControl(mode=RateMode.SETTABLE|FIXED, native_hz, default_hz, min_hz, max_hz)`;
the platform polls at `_rate_hz`. `primary_source` names the channel shown by default. The
platform owns start/stop/poll and the io-lock — you never spawn the poll thread yourself.

## Checklist

- [ ] Two layers; the controller has no ferroDAC/Qt imports.
- [ ] `_read` returns `(float, status)`, `(nan, 1)` for no-reading; `dtype` is a legal token.
- [ ] `_write` raises on refusal.
- [ ] `_disconnect` leaves outputs untouched.
- [ ] Events go through `self.emit_tag(...)`.
- [ ] `hardware_id` holds a serial number; without one, `port_identity` is true.
- [ ] Serial: probe and connect under a claim (`probe_claimed`, `PortClaim`), a busy open
      raises instead of caching `None`, probe closes the port, hardware hazards encoded.
- [ ] Tests against a fake link cover the decode, error, and interleave paths (see `tests/test_lsc.py`).
