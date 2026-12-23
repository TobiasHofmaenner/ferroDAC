# Extech SDL200 driver: protocol notes

Driver-specific note for `ferrodac/devices/extech_sdl200.py`: a four-channel thermometer
and data logger (thermocouples K, J, T, E, R, S on T1–T4, or Pt100 on PT1 and PT2), read
over its PC interface. The SDL200's own manual says only that the interface exists, so
every fact below carries a grade:

| Grade | Means |
|---|---|
| **measured** | seen on a real SDL200 on 2026-12-23 |
| **Extech** | Extech's sheet "Extech SW Protocol (All Versions)", "RS-232 Format Ver: 02". Extech's 407001-PRO software manual (V1.0 03/19, p. 20) assigns that version to "SDL Series Meters: ALL" |
| **manual** | SDL200 user manual V2.6 (9/23) |
| **sister** | manual of the Lutron TM-947SD (pp. 20–22). Taken to be the same meter under its maker's name, because both manuals show the same example recording, ranges and setup codes; neither maker says so |
| **guess** | no evidence beyond plausibility |

Reimplemented from these descriptions; nothing is copied from vendor or third-party code.

## What it does

| Source | Meaning |
|---|---|
| `t1` … `t4` | temperature of T1–T4 in **°C**, whatever unit the meter displays |

What a channel shows when it has no temperature:

| Readout | Status | When |
|---|---|---|
| No sensor | 14 | the meter has no number for the channel: no sensor, a broken one, **or a temperature above the range**. The meter sends the same bytes for all of these, as far as the documents say |
| Underrange | 10 | below the range (how the meter sends this is a guess) |
| `----` | 1 | no message from this channel for 3 s, or no connection |

The driver has **no controls** and never writes to a port. It tags the moment the meter
stops sending (a warning, with the reason) and the moment it sends again.

**Accuracy**: the meter never says which sensor type it is set to, so choose it under
**Configure…** ▸ *Sensor type set on the meter (tYPE)*, and change it there whenever it is
changed on the meter. Until then the channels carry no uncertainty. The figures (manual
pp. 10–11, at 23 ± 5 °C ambient) are taken as bounds:

| Sensor | Accuracy used | Not modelled |
|---|---|---|
| K, J, T, E | ±(0.4 % + 0.5 °C) | the meter has ±(0.4 % + 1 °C) below −50 °C and from 1000 °C up |
| Pt100 | ±(0.4 % + 1 °C) | |
| R, S | ±(0.5 % + 3 °C) | |

They are for the **meter only**; the error of the probe comes on top.

A change of the sensor type counts from the moment it is made, give or take two seconds; what
was recorded before keeps the accuracy it was recorded with. **Known gap: going back to *Not set*.** The device
then has no accuracy, but charts and exports go on using that of the type chosen before,
because the store's change-log records a new accuracy and not yet the end of one. Set the
type the meter is really set to instead.

## The link

| Fact | Grade |
|---|---|
| 9600 baud, 8 data bits, no parity, 1 stop bit, no handshake | measured |
| The meter sends by itself, without being asked | measured |
| One message per channel, in the order 1, 2, 3, 4; every channel once in 0.94 s (0.91–0.96 s), 0.16–0.40 s from one message to the next; up to 1.01 s and 0.43 s in the 45-minute recording, whose times are only good to about 0.05 s | measured |
| A channel without a sensor is sent too | measured (which sensor type the meter was set to was not noted) |
| One or two stray bytes come first when the port is opened, and the first message can be cut | measured |
| The cable has no line towards the meter | sister (drawing of the cable) |
| The cable needs DTR on | inferred from that drawing; the driver leaves it on and nobody has tried without |

A message is 16 bytes, without a line feed and without a checksum:

| Byte | Content | Grade |
|---|---|---|
| 0 | `02` (hex) | measured |
| 1 | `'4'`: format version 2 | measured |
| 2 | channel, `'1'`–`'4'` = T1–T4 | the digits measured, their assignment to the inputs T1–T4 sister. Extech's sheet names display positions instead, which do not quite fit this meter's display |
| 3–4 | unit: `01` °C, `02` °F | `01` measured (it read 17–23 at room temperature), `02` Extech and sister |
| 5 | sign: `'0'` +, `'1'` − | `'0'` measured, `'1'` Extech and sister |
| 6 | number of decimals | `'1'` measured, `'0'` Extech and sister. They also allow 2 and 3; the SDL200 has 0.1° or 1° steps only (manual), so those are dropped |
| 7–14 | eight digits with leading zeros | measured |
| 7–14 | `0000` and four times `18` (hex): no sensor | measured. Extech's sheet prints an upward arrow here for "over range"; `18` is that arrow in the old PC character set |
| 7–14 | `0000` and four times `19` (hex): below range | the downward arrow is Extech, the byte `19` is a **guess** |
| 15 | `0D` (hex) | measured |

Extech's sheet also describes a clock message (channel `'0'`). The SDL200 was not seen to
send one; it would be dropped.

The constants for all of this stand together at the top of the driver, and what no real
meter was seen to send is marked `NOT SEEN` there. That is the one place to correct.

## What the driver accepts

There is no checksum, so a message counts only if **every byte** is one this meter can
send and the temperature lies within −200…1700 °C. Everything else is dropped, never
repaired. Two things need more than that:

- **The head of one message and the tail of a later one** can form 16 perfect bytes, with
  the number of one channel under the name of another. This happens when bytes are lost in
  between. Only time gives it away, so a thread takes the bytes in as they arrive, and
  bytes more than 0.1 s apart never form one message.
- **A byte damaged into another byte the meter can send** cannot be noticed by anyone. That
  is not only a wrong digit: the channel, the unit, the sign and the number of decimals are
  one character each, so one damaged byte can put 18.7 °C on another channel or turn it into
  −18.7 °C, 187 °C or a reading in °F. None of this was seen in the recordings.

A value is kept for 3 s (three rounds). After that the channel reads `----`: the age counts
from the arrival of the message, however rarely the device is polled. Polling is limited
to once per second, because the meter has nothing new more often. A reading carries the
time of the poll, up to about a second after the meter sent it.

## Discovery

The driver opens a free port (claimed in the shared arbiter), listens, and closes it:

- **meter**: temperatures from all four channels, and then the round beginning again without
  a fifth, which takes 1 to 1.4 s. Identity is the USB cable's serial number, else the
  port. The meter sends no serial number, so another SDL200 on the same cable is taken for
  the same device.
- **unsure**: this message format, but from fewer channels or from more. Extech and Lutron
  use it for many meters; their twelve-channel recorder BTM-4208SD numbers its channels 1–9,
  A, B, C (its manual, p. 23), so its first four look exactly like an SDL200. Not offered,
  logged once with the channels heard, listened to again every 30 s.
- **foreign**: other traffic. Not listened to again while the port stays plugged in.
- **silent**: nothing for 0.6 s (the longest pause between messages is 0.43 s). Again after
  30 s, so a meter switched on later appears by itself.

Other Lutron-built **four-channel** thermometers with this format (TM-947SD, Omega
RDXL4SD, PCE-T390, REED SD-947) cannot be told apart from an SDL200 and are offered as one.

**Other drivers.** The probing drivers still ask their questions on the meter's port once
per start. Nothing reaches the meter, and none of them, nor the listening BPG400 driver,
takes its stream for their own instrument (tested with simulated ports). A silent port is
held 0.7 s longer per 30 s than before.

## Hazards

- **Auto power-off.** The meter switches itself off after 10 minutes without a key press
  (manual). For anything longer set `PoFF` to OFF, or use the mains adaptor (the power
  button is then disabled; whether `PoFF` is too, the manual does not say).
- **HOLD, MAX and MIN** are not marked in a message. The meter may then send a frozen or
  extreme value that looks live. Nobody has recorded what it sends.
- **T1–T2.** The meter shows the difference in the place of T4. `t4` may then carry a
  difference instead of a temperature (guess).
- **Another program on the port.** On 2026-12-23 another process on the same PC set the
  meter's port to a faster rate: the meter went on sending and the port delivered nothing
  but zero bytes, for as long as it stayed open. When bytes keep coming and none makes a
  message for 3 s, the driver drops the link and opens the port again, which restores the
  settings.

## Tested, and not tested

**On a real SDL200** (2026-12-23, Linux, an FTDI FT232R cable, one sensor at room
temperature): the driver found the meter in 1.1–1.3 s, connected, and read T1 at
23.2–23.3 °C with "No sensor" on T2–T4, as a plain recording just before and after did.
With the port set to 115200 baud from outside, it lost two polls and recovered by itself.
It also reads the five recordings made that day (about 3000 rounds in all; two recordings
contain disturbances) without a value on a wrong channel or a step of more than 0.1 °C.
The meter sent for 45 minutes without a break; how its `PoFF` was set was not noted.
**Nobody has compared the readings with the meter's display yet**, nor checked that the
sensor was in T1.

**Only against a simulated meter** built from this note: °F, temperatures below zero and
from 1000 °C up, "Underrange", sensors on T2–T4, sensors coming and going, a meter
switched off and on, an unplugged cable.

**Not known at all**, because nobody has recorded it: what the meter sends in HOLD, MAX, MIN
and T1–T2 and with its setup menu open; whether T3 and T4 are still sent in Pt mode (if
not, the meter is not found while it is in Pt mode, see *Discovery*);
whether it keeps sending while it logs to the card; what an over-range sends; whether the
line is quiet or noisy when the meter is off; and the driver on Windows.

## Recording what the meter really sends

This settles the open points. It only listens. Close ferroDAC first.

1. On the meter, hold SET for 1.5 s, press SET until `PoFF` shows, choose OFF with the
   arrows, press ENTER, then hold SET for 1.5 s.
2. Open the cover on the right side. The PC jack takes the same plug as PT1 and PT2: do not
   use those. On Extech's cable 407001-USB set the switch to **2**.
3. Find the port that appears when the cable is plugged in (Windows: Device Manager,
   *Ports*; Linux: `ls /dev/serial/by-id`). Do not try other ports.
4. Save this as `record.py` and run `python record.py COM7 30 normal` (port, seconds, name).
   It needs Python with pyserial:

   ```python
   import sys, time, serial
   port, seconds, name = sys.argv[1], float(sys.argv[2]), sys.argv[3]
   start = time.monotonic()
   with serial.Serial(port, 9600, timeout=0.02) as s, open(f"sdl200-{name}.txt", "w") as out:
       while time.monotonic() - start < seconds:
           data = s.read(s.in_waiting or 1)
           if data:
               line = f"{time.monotonic() - start:8.3f}  {data.hex(' ')}"
               print(line)
               out.write(line + "\n")
   ```

5. Repeat with a new name for each state, and note what the display shows (a photo is
   enough): a sensor on T2, T3 and T4 in turn; °F (`t-CF`); a probe below 0 °C; HOLD; MAX;
   MIN; T1–T2; `tYPE` set to Pt; logging to the card; switching the meter off and on; and,
   if a hot enough source is at hand, 1000 °C and more.

## Not done

- **The SD card's files.** An import would need one real file, copied from the card without
  opening it in Excel. Known from the manual: `TMD01/TMD01001.xls` and so on, 30 000
  readings per file, columns Place, Date, Time and four times Value and Unit (the unit cell
  reads like `T4 KTemp C`, so the file does name the sensor type), decimal point or comma
  after the `dEC` setting. Not known: whether `.xls` is a real Excel file or text, and how a
  missing sensor is written. The dates have no time zone and come from the meter's own
  clock, so an import would also have to ask how far that clock is off.
- **Setting anything on the meter.** The interface is output only.
