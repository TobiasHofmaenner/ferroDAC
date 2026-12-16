# ferroDAC quickstart

From the release zip to a first device, a first recording and a CSV export, in
about ten minutes. Nothing here needs a lab instrument: the app ships with
simulated devices, so you can try every step at your desk first.

## 1. Install

1. Download the zip for your system from the
   [Releases page](https://github.com/TobiasHofmaenner/ferroDAC/releases):
   `ferroDAC-<version>-windows-x64.zip` or `ferroDAC-<version>-linux-x64.zip`.
2. Unzip it anywhere you like. The folder holds the program and everything it
   needs; nothing is installed system-wide.
3. Start it:
   - Windows: double-click `ferroDAC.exe` in the unzipped folder. Windows may show
     an "unknown publisher" warning the first time; choose *More info* →
     *Run anyway*.
   - Linux: run `./ferroDAC` in the unzipped folder.

Your data (the always-on store, projects, tags, the saved session) lives in
`Documents/ferroDAC`. Deleting the unzipped folder never touches it, so
upgrading is: unzip the new version, start it.

## 2. Add a device

Click **🔌 Devices** in the toolbar. The Devices window has three lists:

- **Available**: everything found on this computer — instruments on serial ports
  (found automatically, give it a few seconds; the first scan on Windows can take
  a while) and, once you tick **Show simulated devices** at the top, the
  simulated devices *Sim Gauge Ctrl*, *Sim Thermometer*, *Sim Power Supply* and
  *Sim RGA*.
- **Active**: the devices you are using.
- **On other clients**: once you are connected to a lab hub (see below), the
  devices other computers offer; shown only while there are some.

Simulated devices are hidden by default (an active one stays listed, marked
*SIM*), and you can drag the bars between the lists to give one more room; the
window remembers both on this computer.

Click **Add** next to a device. It moves to *Active* and starts streaming. Tick
**Show simulated devices** and pick *Sim Gauge Ctrl* and *Sim Thermometer* for a
dry run.

Each active device has **Configure…** for its options (a camera's format, a
Modbus module's slave address, a gauge's unit) and **Test read** to check it
answers.

Instruments are found at their factory line settings: a TPG 256 A at 9600 or
19200 baud, a Modbus RTU temperature module at 9600 8N1 and slave address 1.
A device that is plugged in but missing from *Available* is usually on a port
another program holds open.

## 3. Put a signal on a chart

1. In the **Add** menu choose **Add Chart** (there are also *7-seg display*,
   *Bars*, *Spectrum*, *Waterfall*, *Gas composition*, *Camera view*, *Photo
   tile* and *Document* panels, plus *Slider*, *Button* and *Toggle* for
   sending values to a device).
2. On the new panel click **Route ▾** and tick the sources you want on it. A
   source can be on several panels at once.
3. Arrange panels by dragging their title bars; **Edit layout** in the toolbar
   (or **Ctrl+E**) locks and unlocks that so you do not move things while working.
   Panels and the side docks move, stack as tabs and resize inside the main
   window; they never become separate floating windows. A panel dropped outside
   the window goes back where it was, and an older layout that still had a
   floating window opens with it docked again.
4. For a dashboard on the lab monitor, **View ▸ Full-screen workspace** (**F11**)
   shows only the panels on the whole screen; **Esc** or **F11** brings the docks,
   toolbar and menu back exactly as they were. **Ctrl+E** still edits the layout
   in there.

The chart shows live data immediately. The whole session (devices, panels,
routes) is restored when you start the app again.

**Zooming a chart.** The mouse wheel over a chart zooms its time axis around the
cursor, and dragging the plot moves along the time axis; the Y axis keeps fitting
the curves in view, so no line slides out of sight while you zoom or pan. To zoom
or move the Y axis, turn the wheel over (or drag) the Y axis itself (the numbers
beside the plot), or right-click the chart ▸ *Y axis* to set a fixed range. The
small **A** that appears in a chart's lower-left corner puts both axes back on
auto-fit; on a past window it frames the window the Timeline selected. With
**View ▸ Link time axes** on (the default), the other charts follow a time zoom or
pan.

A channel without a value right now shows *----* on a 7-seg display. When the
instrument says why (a TPG 256 A gauge below or above its measuring range, or
switched off), the display, gauge, bars and the channel's card in **Sources** show
the reason instead: *Underrange*, *Overrange*, *Sensor off*, *Sensor error*,
*No sensor* or *Ident error*. A chart shows a gap either way, and nothing is
recorded for that moment.

**Naming channels.** A device names its channels the way its driver does
(*Pirani*, *ch1*). To show your own name, click the **⚙** on the channel's card in
**Sources** and type it. The name belongs to the project (everyone on the project
sees it) and is used on charts, in the Timeline and in exports; the device keeps
its own name, and recorded data and tags stay with the channel. The **⚙** on the
device's header opens the device's configuration and controls.

## 4. Create a project

In the **Project** menu choose **＋ Project** and pick a folder. The project
folder collects what belongs to an experiment: its recordings, notes, photos and
tags. You can record without a project; a project is what you archive and share.

A new project opens a **campaign**: it remembers from when its measurements run. When
the experiment is over, end the campaign (right-click the project ▸ **Campaign…**, or
**Project ▸ Campaign…**). Switching back to a finished campaign later lands the
timeline on its data, however long ago that was.

## 5. Record

- **● Record** in the toolbar starts a recording; the same button becomes
  **■ Stop**.
- While recording, **＋ Tag** adds a timestamped note that shows up as a marker
  on every chart, and **📷 Photo** takes a still from a camera source into the
  project's `media/` folder, also as a marker. Right-click a chart, a
  waterfall or the Timeline ▸ **Add tag at …** places the same note at the time
  under the cursor, so a moment you spot on the curve afterwards can still be
  tagged where it happened; on an event card it offers that event's time.
- **Add recording at …**, right below it in the same menus, adds a recording
  afterwards. It starts at that moment and ends a tenth of the time the view
  shows later (on an event card: one minute later), but never later than now;
  the dialog shows Start and End, and you can change both. The recording is
  kept, exported to the project's reports and shared like one made with
  **● Record**. A recording longer than an hour asks you to press OK twice: all
  of its data goes into the project's reports and history. A moment that is now
  or later cannot start one: the entry says so; use **● Record** to record from
  now on.
- A tag's label is written along its line: top-down beside a chart's vertical
  line, level beside a waterfall's horizontal one. Where tags sit too close
  together for each label to be read, only the newest one's shows, followed by
  **+N** for the others; hover that label to list them all, or zoom in to spread
  them out. A label too long for the plot is shortened with "…", so the **+N**
  always shows. The tag lines themselves are thin and faint and run behind a
  chart's curves; hovering a tag's card in the **Events** dock brings its line
  to the front.
- Tags and recordings are **locked in place** by default, so a drag on a chart
  or a waterfall moves the view and never a tag by accident. To move a tag, or
  stretch a recording by its edges, click **🔒 Tags locked** (just **🔒** while
  **Hidden** shows beside it) at the top of the **Events** dock (it turns into
  an amber **🔓 Tags unlocked**), drag it, and click again to lock. **View ▸ Lock
  tags** and the chart's right-click menu ▸ **Lock tags** do the same. While
  tags are unlocked, an amber **🔓 Tags unlocked** stays in the status bar at the
  bottom; click it to lock them again. While locked, a drag that starts on a tag
  line says *Tags are locked — unlock to move them (right-click ▸ Lock tags)* in
  the status bar. Editing a tag (the pencil) and adding tags work either way;
  photos and device events never move. The lock is a setting of this computer:
  colleagues on other computers can still move tags.

Data is written continuously whether you record or not; a recording marks the
span that matters and keeps it from ever being pruned.

## 6. Look back and export

**🕑 Timeline** opens the timeline window. Every recording is a region on the
ribbon; markers and photos sit at their time. From a recording's menu you can
zoom the charts to it or **export it as CSV**: choose a folder and you get CSV
files with the raw samples and their uncertainty columns, plus a manifest that
names what was exported.

The ribbon at the bottom of the Timeline has one row per channel, its name in
the column on the left. Rows keep the same height however many channels there
are; when they don't all fit, a scroll bar appears on the ribbon's right (or turn
the mouse wheel over the names). Over the bars the wheel zooms time. Drag
the divider above the ribbon to show more rows at once; the ribbon can't be
dragged shut. A long name is shortened in the column, the device part first;
hover a name to read it in full.

**Many channels?** Type in the search box above the Timeline's channel list
(**Find: name, device, ID**). The list and the ribbon then show only the
channels whose name, device or ID contains every word you type, in any case
(`tpg ch2`, `leak`); the line under the box counts them ("12 of 60 channels"),
and the ✕ clears the box. When nothing matches, the ribbon says so. The search
only changes this window: the project's channel selection (**Sources ▸ ✔
Curate**) and the ticked charts stay as they are. The box is empty each time you
open the Timeline.

**File → Export CSV…** does the same for whatever time window the charts show
right now, recording or not.

**Too many tags on the charts?** The **Events** dock (next to Sources) is the
place to thin them out. The eye on a card hides that one tag from the list and
every chart; right-click a card to hide everything with the same label, from the
same device, or of the same type in one go; **Filters** at the top lists those
groups with counts and lets you tick them on and off, **Reset** brings everything
back, and **Hidden (N)** lists what is hidden so you can unhide it. The search box
narrows the list only. Hiding is a view setting on this computer: the tags stay in
the catalog and on the hub. Hovering a card thickens that tag's line in the
charts, and the pencil edits a tag's label, comment, type, severity and colour.

The Events dock shows the active project's tags (tick **All projects** for every
project's) and, of the events devices raise, only those of the devices the
project curates: a device whose channels are in **Sources ▸ ✔ Curate**. Another
bench's alarms stay off the list and the charts; untick **Only curated devices**
to see every device's events. Your own tags always show, and a project that
curates no channels shows every device's events.

A device you add joins the curated project's channels, including one you add
from another bench over the hub; the devices other benches have on the hub do
not. Versions up to 1.3.0 curated every bench's hub devices into the active
project when they connected, so an older curated project may list channels of
benches you don't use: remove them once in **Sources ▸ ✔ Curate**.

## 7. Notes

**📄 Docs** opens the project's Markdown notes. Plots of a recording can be
exported straight into a document, so the lab book and the data stay together.

## 8. Procedures: measurements that write the report

A procedure is a short Python file that waits for a tag or a condition in your data,
works out a result, renders a chart and writes a paragraph under a heading of the
project's README. The pump-down time is built in:

1. **View ▸ Procedures**, then **＋ Add procedure…** ▸ *Pump-down time* ▸ **Add**.
   Say yes to "Trust and run this procedure?" if you trust the file.
2. In **Sources**, open the pressure gauge's routing menu and route it into
   *Pump-down time · Chamber pressure*. The card's badge now reads **1/1 routed**.
3. Switch the card **on** ("runs on this machine").
4. When the pumps start, set a tag of type *pumpdown* (**＋ Tag**, the type list
   names the procedure), or right-click the chart at that moment ▸ **Procedures ▸
   Pump-down time**, or use the card's **▶ Run at…**.

Once the pressure is below the threshold, the README gets a *Pumpdown* section with
the time and the chart, and the result is filed as a tag. **⚙** sets the threshold,
the heading and the watch window; **Build report** runs every trigger over the
campaign that has no finished run yet (new, failed or interrupted ones) and lists
the rest as skipped — use the card's **Run over window…** to recompute everything,
for example after changing ⚙ params. The full guide: [procedures.md](procedures.md).

## 9. Samples

A **sample** is the physical thing you measure: a wafer, a die, a chip in the
cryostat. Samples are a lab-wide catalog, the same under every project. Add one with
**＋ Add sample…** in the **Samples** section of the Workspace tree; double-click a
sample to edit its name, description, the samples it came from (a die from its
wafer) and free fields such as a lot number.

The **Sample:** chooser at the top of the Events dock says which sample is mounted
*now*. Choosing one drops a `sample` span tag at the current time and ends the
previous one; **none** ends it. Every tag made while a span is open (by you, a
device or a procedure) carries that sample, and a tag placed in the past gets the
sample whose span covered that time. The Workspace tree marks the current sample,
and right-clicking a sample there can make it current too. The current sample is
**per machine**: on a shared hub every setup mounts its own, so choosing a sample
here never ends the span another setup opened (their spans still show on the
charts, and still filter, as lab data).

To look at one sample's tags, open **Filters** in the Events dock, set *Group by*
to **Sample** and untick the others; **No sample** is the group of tags made with
nothing mounted.

**Forgot to switch?** The span is an ordinary tag on the charts: unlock tags
(**🔒 Tags locked** in the Events dock), drag its start (or, once it has ended,
either edge of the band) to when you really swapped the sample, and lock again.
Tags made from then on follow the corrected span; tags already made keep the
sample they were given.

## Connecting to the lab hub

If your lab runs a ferroDAC hub, **Cloud → ferroDAC Cloud…** connects this
computer to it: devices on other machines appear under *Available on other
clients*, and tags, projects and documents are shared live. Ask whoever runs the
hub for its address.

A hub project's **files** travel too: its folder is a clone of the project's
shared repository, and the app keeps it in step on its own — after every
boundary commit (a run, a report block, a photo, settled document edits), when a
document shows an image that has not arrived yet, when you switch to the
project, and every couple of minutes while connected. A plot a procedure made on
another machine appears in the shared report a moment after that machine
published it. If two machines edit the same file while apart, the sync keeps
your copy for the files the hub re-materialises (project settings, layouts),
for documents (their live text lives in the collaboration room) and for
procedure outputs under `reports/` (the same run on two machines; both end with
one copy), and reports anything else in the status bar — **Project ▸ History…** is the manual path
(Push / Pull) for those.

## If something is off

- *A device shows NaN or an error badge*: open 🔌 Devices; the device's row
  shows the last error. Serial instruments reconnect on their own when the cable
  comes back.
- *The first device scan on Windows is slow*: known, and being worked on.
  Cameras appear at once (and the simulated devices, with **Show simulated
  devices** ticked); serial instruments follow.
- *The hub is slow or does not answer*: the app keeps working. The status bar
  says when the hub did not list its sources and that the app tries again in the
  background; until it does, the Sources panel says it is waiting for the hub's
  list of sources. Charts, waterfalls and Timeline tracks of a layout opened
  meantime fill in once the hub lists its sources; after that a chart labels what
  the hub could not send ("Loading", "Failed to load"). A pin leaves out a source
  the hub has not listed yet and says so: pin again once the hub answers.
- *Something crashed*: the app writes a crash log next to its data in
  `Documents/ferroDAC`; attach it to your report.
