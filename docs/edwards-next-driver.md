# Edwards nEXT turbo driver: protocol notes

Driver-specific note for `ferrodac/devices/edwards_next.py`. It records the **protocol
facts** the driver relies on and where they come from (interop facts, reimplemented in
our own code; nothing is copied from Edwards' software). Written 2026-12-01 against a
nEXT85iD.

## What it does

Exposes an Edwards **nEXT** turbomolecular pump (nEXT85 and the rest of the nEXT-P1/P2/P3
drive family) as **read-only sources**: rotor speed, motor power and current, supply
voltage/current/power, five temperatures, status flags, the fault/warning registers and
the run-hour and start/stop counters. Faults, warnings and run-state changes
(accelerating, at speed, decelerating, stopped, standby) become **device tags** on the
timeline. It has **no sinks**: it cannot start, stop, vent or configure the pump, and
the controller layer can only frame Modbus function 0x04 (read input registers).

## The link

The pump's **micro-USB service port** is an FTDI UART bridge (FT-X) programmed with
Edwards' USB vendor id **0x25CD** (product 0x0010 on the nEXT85), running
**Modbus RTU, 38400 baud, 8E1, slave 1**. This is the link Edwards' **nST2** PC software
uses. The pump manual (B8G0-00-880) does not document it: the manual covers only the
ASCII protocol (`!C852 1`, 9600 baud) on the 15-way logic connector, which does **not**
answer on USB at any baud rate or parity.

| OS | How the driver reaches it |
|---|---|
| Windows | Edwards' FTDI-based driver (published on Windows Update; see *Windows: no driver bound* below) makes it a **COM port**; pyserial finds it by `vid == 0x25CD` or `VID_25CD` in the hardware id (`FTDIBUS\VID_25CD+PID_0010…`). |
| Linux | No tty appears (the custom vendor id is unknown to `ftdi_sio`), so the driver talks to it as **raw USB** via pyusb/libusb and strips the two FTDI modem-status bytes at the head of every bulk-IN packet. It needs access to the device: root, or a udev rule `SUBSYSTEM=="usb", ATTR{idVendor}=="25cd", MODE="0666"`. Binding `ftdi_sio` (`echo 25cd 0010 > /sys/bus/usb-serial/drivers/ftdi_sio/new_id`) gives a tty, which is then used instead. |
| macOS | As Linux: raw USB through libusb. |

## Discovery

1. **Candidates by vendor id only.** Serial ports whose USB vendor is Edwards, plus raw
   USB devices of that vendor that no OS driver owns. No other port is ever opened or
   sent a frame. A bridge that has a tty is reached through the tty only (it is skipped
   as raw USB both by its sysfs driver link and by the tty's USB location), so a pump is
   never listed twice.
2. **Probe** (claimed in the shared serial arbiter for its duration, port closed
   afterwards): try slave ids 1-3, the range nST2 scans, for the type string at input
   register 0x0400. Only `nEXT…` is a pump. Other Edwards products share the bridge (an
   nXDS scroll pump answers `nXDS`) and are remembered as foreign.
3. **Identity**: the pump's own serial number (register 0x0418) is the hardware id
   (`EDWARDS-NEXT:<serial>`), because the bridge reports no USB serial number. A pump
   moved to another port or PC keeps its UUID. If the pump reports no serial, the
   controller's serial (0x1928) is used instead.
4. **Verdict cache**: a found pump stays found while its candidate exists (while nobody
   has added it, its serial port is probed again every 20 s, DESIGN §5.5); a foreign
   device is not probed again; *no answer* is retried after 15 s, *access denied* after
   30 s (warned once, with the udev hint; on Windows also a COM port another program
   holds, which pyserial reports as "Access is denied") and *busy* (nST2 or another
   monitor holds the USB bridge) after 10 s. A pump that is powered up, or whose
   permissions are fixed, therefore appears without a restart.

## Windows: no driver bound

Symptom: the pump shows up in Device Manager (under *Other devices*, or as
*Edwards nEXT Turbo Pump* with a warning sign), no *USB Serial Port (COMn)* appears,
and ferroDAC never lists the pump. The bridge carries Edwards' own vendor id, so the
stock FTDI driver does not claim it; Windows needs Edwards' signed driver package,
which Edwards publishes through Windows Update only (nST2's setup guide, step 7:
"additional serial/USB device drivers to access pumps should be automatically
installed by Windows update as required"). A box that cannot fetch drivers from
Windows Update (offline lab network, group policy) therefore ends up driverless.

To fix it:

1. Device Manager → right-click the device → *Update driver* → *Search automatically
   for drivers*. Works when the box may reach Windows Update.
2. Otherwise, on any connected PC download the package. It is one `.cab` (2.1 MB,
   sha256 `021d0b8d…`) holding both halves, `Edwardsbus.inf` for the USB bridge and
   `Edwardsport.inf` for the COM port, with FTDI 2.12.18 and the signed catalogs:
   <https://catalog.s.download.windowsupdate.com/c/msdownload/update/driver/drvs/2016/09/20930100_d2ec43a569af5108ad41e5023e98f2c5306687e0.cab>
   (in the Microsoft Update Catalog it is *Edwards Ltd - Other hardware - Edwards nEXT
   Turbo Pump*, Windows 10 and later). Copy it to the lab box and, in an administrator
   prompt:

       expand -F:* 20930100_d2ec43a569af5108ad41e5023e98f2c5306687e0.cab C:\EdwardsDriver
       pnputil /add-driver C:\EdwardsDriver\*.inf /install

   or *Update driver* → *Browse my computer for drivers* → `C:\EdwardsDriver`. The bus
   half binds first; the *USB Serial Port* child appears and takes the port half.
3. A *USB Serial Port (COMn)* appears; ferroDAC finds the pump on its next discovery
   pass (no restart needed). Verified on a lab box on 2026-12-01: forcing this package
   onto the driverless device made the pump appear and read correctly. Edwards'
   `nst2_setup.exe` ships no driver files.

Since 1.0.2 the driver checks for this on Windows every 30 s during discovery
(`check_windows_drivers`: SetupAPI + CfgMgr32 via ctypes, Edwards' vendor id only)
and logs one WARNING per affected device with the steps above (problem code 28 =
no driver installed), and an INFO line once it is resolved. The raw-USB path stays
off on Windows: the COM port is the supported way in there.

## Hazards encoded in the driver

- **USB without 24 V.** The manual (§2.4.1) warns against using the USB port while the
  pump's 24-48 V supply is off, which risks the controller memory. The bridge is
  bus-powered and enumerates either way, so a silent pump is re-probed only every 15 s
  and the reconnect supervisor backs off 5 s; it is never polled at the data rate.
- **A different pump on the same port.** A reconnect re-reads the serial number and
  refuses a mismatch, so one pump's data never continues under another's UUID.
- **One program at a time.** The serial port is opened exclusively (POSIX) and the USB
  interface claimed. Close nST2 or a standalone monitor before ferroDAC can see the pump.

## Registers (input registers, function 0x04)

From nST2 v1.5.2's embedded `drive_regs.json` / `device_profiles.json` /
`alerts_config.json` and its `EdwardsPumpDevice` status enum; all read and checked on
the real pump.

| Reg | Words | Content |
|---|---|---|
| 0x0010 | 15 | application name, e.g. `NEXT85ID CF63 NW16/NW16 80W` |
| 0x0030 | 8 | control software drawing number |
| 0x0040 | 5 | full-scale values: frequency 1800 Hz, voltage 100 V, current 50 A, temperature 200 °C, analogue 20 |
| 0x0060 | 5 | status 01, status 02, warning, latched fault, active fault |
| 0x0070 | 16 | speed setpoint, motor frequency, elapsed, (0x73), motor current, link voltage, motor power, motor / heatsink / controller temperature, VCC, rotor speed, link current, motor voltage, link power, motor current limit |
| 0x00E0 | 1 | run (full) speed |
| 0x0400 | 4 of 15 | type string, `nEXT-P1` |
| 0x0410 / 0x0418 | 8 / 7 | pump part number / serial number |
| 0x0701 | 2 | pump body temperature, impeller (rotor) temperature |
| 0x18D0 | 15 | control software build |
| 0x1928 | 7 | drive (controller) serial number |
| 0x1CC0 | 4 | pump run seconds (32-bit, high word first), start/stop cycles, cycles remaining |

**Scaling**: `value = raw / 32768 × FSV`, temperatures signed. Power uses
`FSV_V × FSV_I` (5000 W); link voltage × link current matches the link-power register
on the real pump.

**Status 01 bits**: 0x01 decelerating, 0x02 accelerating, 0x04 standby, 0x08 normal
speed, 0x10 above ramp speed, 0x20 above overload speed. At full speed the pump reports
0x00BA, i.e. *accelerating* stays set, so the driver ranks *normal speed* above it.

**Warning / fault bits**: labels from `alerts_config.json`. nST2 shares that table
across pump families, so a few meanings sit on two bits (power down: 0x08 and 0x10).

## Not done (yet)

- Control (start / stop / standby / vent) and configuration writes: deliberately left
  out of this read-only driver.
- The ASCII protocol on the 15-way connector (RS-232/RS-485): a different transport
  with its own command set; not needed while USB works.
- Status 02 and the 0x80 bit of status 01 are undocumented and only logged as part of
  the raw registers.
