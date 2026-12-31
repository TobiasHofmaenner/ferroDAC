# INFICON BPG400 driver: protocol notes

Driver-specific note for `ferrodac/devices/inficon_bpg400.py`. It records the **protocol
facts** the driver relies on and where they come from: the INFICON operating manual
*Bayard-Alpert Pirani Gauge BPG400* **tina03e1-b (2004-02)**, §4.6 "RS232C Interface"
(pp. 31–33), §2 "Technical Data" and §4.4 "Degas". Reimplemented from the manual's
description; nothing is copied from vendor software. Written 2026-12-02 without hardware:
every behaviour below is tested against a simulated gauge built from the manual. The tests
have not been run against a real BPG400.

## What it does

Exposes a BPG400 on its RS232C line (sensor cable pins 13 TxD, 14 RxD, 5 GND; an RS232
adapter such as a USB-serial cable) as:

| Source | Meaning |
|---|---|
| `pressure` | total pressure in **mbar**, whatever unit the gauge displays; NaN (status 2) while the gauge reports a BA or Pirani error |
| `emission` | 0 off (Pirani only), 1 = 25 µA, 2 = 5 mA, 3 = degas |
| `hot_cathode`, `degas` | the BA filament is on / degas is running |
| `adjusting` | 1000 mbar (Pirani) adjustment in progress |
| `sensor_error`, `pirani_warning`, `error_code` | error byte: 8 BA error, 9 Pirani error, 5 Pirani adjusted poorly (as on the gauge's display, "error = 8/9") |

| Sink | Command |
|---|---|
| `degas` (toggle) | degas on / off. The gauge ends degas by itself after 3 min, and the toggle follows. **Refused** unless the gauge is at 5 mA emission and below 7.2×10⁻⁶ mbar (manual §4.4). |
| `display_unit` (enum) | mbar / Torr / Pa on the gauge's own display. The `pressure` source stays in mbar. |
| `store_unit` (action) | store the current display unit so it survives a power cycle |

Tags: a sensor error appearing (critical) or clearing, a poorly adjusted Pirani (warning),
degas start and end, and the gauge going silent or coming back. The first frame after a
connect is the baseline, so a condition already present then shows on the sources without
a tag.

## The link

9600 baud, 8 data bits, 1 stop bit, no parity, no handshake. The gauge **transmits a
nine-byte frame about every 20 ms without being asked**:

| Byte | Content |
|---|---|
| 0 | length of the data string, always 7 |
| 1 | page number, 5 |
| 2 | status: bits 0–1 emission (00 off, 01 25 µA, 10 5 mA, 11 degas); bit 2 1000 mbar adjustment; bit 3 toggle (flips for every command the gauge received correctly); bits 4–5 unit (00 mbar, 01 Torr, 10 Pa) |
| 3 | error: bits 4–7 = 0101 Pirani adjusted poorly, 1000 BA error, 1001 Pirani error; bits 0–3 unused |
| 4, 5 | measurement high and low byte |
| 6 | software version × 20 (20 = 1.0, 32 = 1.6) |
| 7 | sensor type, 10 = BPG400 |
| 8 | checksum: low byte of the sum of bytes 1–7 |

**Pressure** = 10^((high × 256 + low) / 4000 − c), with c = 12.5 for mbar, 12.625 for Torr,
10.5 for Pa, according to the unit in status bits 4–5. The driver applies the rule for the
reported unit and converts to mbar. The three offsets differ by exactly the unit
conversion, so the result is the same either way. Manual example: `7 5 0 0 242 48 20 10 69`
is 1000 mbar, version 1.0.

**Synchronisation** (manual): byte 0 = 7, byte 1 = 5 and the checksum. The driver
re-synchronises byte by byte on those three checks after every input flush.

**Commands** are five bytes: 3, three data bytes, the low byte of their sum. These are the
manual's six, and the controller can send no others (`COMMANDS`):

| Command | Bytes |
|---|---|
| unit mbar / Torr / Pa | `3 16 62 0 78` / `3 16 62 1 79` / `3 16 62 2 80` |
| store the unit (power-failure safe) | `3 32 62 62 156` |
| degas on (ends by itself after 3 min) | `3 16 93 148 1` |
| degas off | `3 16 93 105 214` |

A command counts as accepted only when the **toggle bit flips**. Without that it is resent
once, then the write fails. Unit and degas commands must also show up in the frames within
2 s, or the write fails. A refused command is never shown as accepted, and the controls
always show the gauge's real state.

## Discovery

The driver **listens and never transmits** during discovery and polling. For each serial
port (claimed in the shared arbiter for the probe, closed afterwards) it listens for 0.3 s
for two valid frames of a known sensor type:

- **gauge**: found. The other drivers then leave the port alone, and while nobody has added
  the gauge it is listened to again every 20 s (DESIGN §5.5). Identity is the USB adapter's
  serial number (plus `:if<n>` on a non-zero interface of a multi-port adapter), else the
  port name. The BPG400 itself sends
  no serial number, so a gauge moved to another adapter is a new device, and a different
  gauge on the same adapter keeps the old one's UUID.
- **foreign**: other traffic, or frames of another sensor type. Not listened to again
  while the port stays plugged in.
- **silent**: no bytes, or too few frames (a gauge without its 24 V, or one powering up).
  Listened to again every 30 s, so a gauge switched on after its adapter was plugged in
  appears without a restart.
- **unavailable**: the port would not open. Retried every 30 s.

## Hazards encoded in the driver

- **Degas** heats the grid to about 700 °C by electron bombardment. The manual says to run
  it only below 7.2×10⁻⁶ mbar (5 mA emission), so the driver refuses it otherwise.
  Disconnecting leaves a running degas alone, because the gauge stops it after 3 minutes.
- **Fieldbus at the same time**: the manual forbids running RS232C together with
  DeviceNet / Profibus / RS485 (BPG400-SD/-SP/-SR) because of transmission errors. The
  checksum check drops corrupted frames, but such a setup is unsupported.
- **Gauge silent while connected**: the port stays open and readings are NaN, with one tag
  when the data stops and one when it returns. A serial error (adapter unplugged) drops the
  link, and the reconnect supervisor reopens it when the port is back.

## Not done (yet)

- Other gauges sharing this framing (BPG402, HPG400, BCG450) use other sensor-type codes.
  They are recognised only once their manuals confirm the codes.
- The analog output (0–10 V, p = 10^((U − 7.75) / 0.75) mbar) and the hardware degas pin.
