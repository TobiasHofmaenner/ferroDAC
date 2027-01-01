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
upgrading is: close ferroDAC, unzip the new version, start it. Only one ferroDAC at a
time can use that data folder.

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
An Extech SDL200 thermometer only sends, so it must be switched on to be found (up to
half a minute later). Set its auto power-off (`PoFF`) to OFF, or it switches itself off
after 10 minutes, and choose its sensor type under **Configure…** to see its accuracy.
A device that is plugged in but missing from *Available* is usually on a port
another program holds open.

A gauge you plug into a running TPG 256 A gets its channel by itself within about ten
seconds; the status bar says so. If the project shows that controller, the channel
appears in **Sources**; route it to a chart as usual. When you unplug a gauge its channel
stays and reads *No sensor*.
If somebody changes the unit at the controller, ferroDAC notices within about five seconds
and keeps showing the unit it started with, converted.

## 3. Put a signal on a chart

1. In the **Add** menu choose **Add Chart** (there are also *7-seg display*,
   *Bars*, *Spectrum*, *Waterfall*, *Gas composition*, *Camera view*, *Photo
   tile* and *Document* panels, plus *Slider*, *Button* and *Toggle* for
   sending values to a device).
2. On the new panel click **Route ▾** and tick the sources you want on it. A
   source can be on several panels at once.
3. Arrange panels by dragging their title bars; **Edit layout** in the toolbar
   (right of the Cloud button, or **Ctrl+E**) locks and unlocks that so you do not
   move things while working.
   Panels and the side docks move, stack as tabs and resize inside the main
   window; they never become separate floating windows. A panel dropped outside
   the window goes back where it was, and an older layout that still had a
   floating window opens with it docked again.
   On a small screen the side docks go down to their title and one row and
   scroll the rest, so the window can be made much shorter than before; a window
   last used on a bigger screen opens fitted onto this one.
4. For a dashboard on the lab monitor, **View ▸ Full-screen workspace** (**F11**)
   shows only the panels on the whole screen; **Esc** or **F11** brings the docks,
   toolbar and menu back exactly as they were. **Ctrl+E** still edits the layout
   in there.

The chart shows live data immediately. The whole session (devices, panels,
routes) is restored when you start the app again.

**Panel sizes are kept as proportions.** When you drag the line between two panels
(also inside a group box), click a tab or move a panel in Edit layout, this
computer saves it within a couple of seconds, so a crash no longer loses it. After
a restart, or in a bigger or smaller window, every panel takes the same share of
the space as before, and the first picture you see is already right. A window too
small for a panel's minimum size squeezes that panel for now; your proportions come
back once there is room again. Only your own drags, tab clicks (or the mouse wheel
over the tabs) and Edit layout moves change the proportions, never a resize or full
screen. A panel you add goes to the right of the top row (in a group box, the
group's top row) and takes at most a quarter of its width; the others shrink to
make room. A panel you remove leaves its
space to its neighbours. A Player/Log strip you dragged taller stays that tall.

**Your arrangement stays on this computer.** In a project you share with
colleagues (a hub project, or a project with a git remote), dragging, tabbing or
moving panels changes only what this computer shows: the layout file and your
colleagues' dashboards are not touched, and nothing is published for it. Each
layout carries one *shared* arrangement for everyone, stored as proportions, so it
looks the same on every screen size. A computer that opens a layout for the first
time shows that shared arrangement inside its own window, with its own devices.
When a colleague shares a newer arrangement, you get it the next time you open that
layout (never while you are working in it); if you had changed the arrangement
yourself, the status bar says so and your own is kept on this computer:
**View ▸ Arrangement ▸ Back to my arrangement** brings it back (until you next
change the arrangement). A layout you add (**File ▸ Add Layout…**) takes the
arrangement on screen as its shared one. The window title names the open layout
("ferroDAC — Project — Main").

**Sharing your arrangement, on purpose.** While your arrangement of the open layout
differs from the shared one, a blue chip in the status bar says **Arrangement
changed here** (the first time, the status bar also says what that means; in full
screen a note over the panels says it for a few seconds, and the status bar
explains it when you leave full screen). The actions are buttons on the toolbar,
right of **Edit layout**: greyed out while they do not apply, with **Share
arrangement** lit blue while yours differs. They are also in the chip's menu,
**View ▸ Arrangement** and the open layout's right-click menu in the Workspace tree:

- **Share arrangement** makes yours the layout's shared arrangement. Colleagues on
  ferroDAC 1.4.3 or newer see it the next time they open the layout; nothing else
  in the layout changes, also not a colleague's newer chart names that arrived
  meanwhile. If someone shared a newer arrangement while you had the layout open,
  you are asked first (**Show theirs**, **Replace**, **Cancel**).
- **Save arrangement as new layout…** (**Save as new layout…** on the toolbar,
  enabled while yours differs) keeps your arrangement as a new layout that
  everyone can open (by default "Main_<your computer>"; an existing name is
  refused, also one that differs only in upper and lower case, because Windows
  keeps those in one file). Nobody's dashboard changes, and this window switches
  to the new layout: panels and settings you change from then on go into it, not
  into the original, which is unchanged for everyone.
- **Reset to the shared arrangement** (**Reset** on the toolbar) puts this computer
  back on the newest shared arrangement; **Undo reset** (the toolbar's Reset turns
  into it; also in View ▸ Arrangement) brings yours back (also after a restart,
  until you next change the arrangement). Only this computer changes.

When a colleague shares a new arrangement while you have the layout open, the
status bar says so once and the chip reads **Arrangement changed here · newer
shared one** (or **Shared arrangement updated** when you had not changed yours,
with **Show the shared arrangement now** in its menu; the toolbar's Reset reads
**Show shared now** and is lit blue). Each entry's tooltip says
whom it reaches; an entry that does not apply is greyed out and its tooltip says
why. A project only you use (no hub, no git remote) has no chip and none of these
actions (the toolbar shows only Edit layout): its layouts keep their arrangement themselves (to keep a copy under
another name, use **File ▸ Add Layout…**). If another project or layout opens
while one of these questions is on screen (a colleague's change arriving), the
action stops and changes nothing. After upgrading, each layout's author can share it
once (**View ▸ Arrangement ▸ Share arrangement**), so every computer on 1.4.3 or
newer gets it for every screen size.

Upgrading changes nothing on screen: every computer keeps the arrangement it had,
until a colleague shares one, or a layout made on 1.4.3 already carries one; that
one is then shown, and the status bar says your own is kept on this computer.
Opening a layout from the project's layouts in **File ▸ Open Layout** or the
Workspace tree keeps your window and your devices in a shared project (the status
bar says so when the layout lists devices that are not running here: start them
with **🔌 Devices**); in a project only you use, it still brings the layout's
window and devices along, so a layout can stay a device set there. One exception,
since 1.4.6: a layout from another computer does not switch on a device it knows
only by its port (`COM3`, `/dev/ttyUSB0`, most cameras), because a different
instrument may be on that port here; the status bar names it, and you add it with
**🔌 Devices**. Such a solo
project's layout is saved after you change its panels or their arrangement, not
every few seconds, and not because someone else saved it in a folder you share
with a sync tool; **File ▸ Open Layout** shows this computer's arrangement of it
while the file is as this computer last saved or opened it, and the file's own when
someone else saved it since (this computer keeps its own as well). In a shared
project a layout file is saved only when its panels or settings changed; in every
project, everything in it this version does not know (from a newer ferroDAC) is
kept.
This computer keeps its arrangements in the `arrangements` folder of your data
folder (`Documents/ferroDAC`), outside every project, so no project history sees
them; before its first save, 1.4.3 keeps a copy of each project's `working.json` in
the `pre-1.4.3` folder there.

**Zooming a chart.** The mouse wheel over a chart zooms its time axis around the
cursor, and dragging the plot moves along the time axis; the Y axis keeps fitting
the curves in view, so no line slides out of sight while you zoom or pan. To zoom
or move the Y axis, turn the wheel over (or drag) the Y axis itself (the numbers
beside the plot), or right-click the chart ▸ *Y axis* to set a fixed range. The
small **A** that appears in a chart's lower-left corner puts both axes back on
auto-fit; on a past window it frames the window the Timeline selected. With
**View ▸ Link time axes** on (the default), the other charts follow a time zoom or
pan.

**What a layout remembers about each panel.** Bars, the readouts of a 7-seg display
and the lines of a chart (and of its legend) keep the order in which you routed
their channels: after a restart, on another computer, and when a channel's device
or recording turns up later. To change the order, unroute a channel and route it
again: it goes to the end, and your computer keeps the new order at once (also when
you open another layout and come back). Colleagues on ferroDAC 1.4.3 or newer get
the order with your next change to the layout's panels or settings; older versions
show the routing order, and your computer puts its order back into the layout with
its next change. You can drag a chart's or spectrum's legend aside with the mouse;
it keeps its place at any panel size, as part of the panel arrangement (it stays on
this computer in a shared project, and goes into a layout you add). A Y range you
zoom a chart to and the colour range you drag a waterfall's colour bar to are this
computer's own: each layout keeps them, and they come back when you open that
layout again; the status bar then names each chart that shows
a Y range you set, and the **A** in its lower-left corner fits Y to the data again.
Moving to another time window yourself (parking, scrubbing, back to live) fits them
again, as before; opening a project whose campaign is finished does not.

A channel without a value right now shows *----* on a 7-seg display. When the
instrument says why (a TPG 256 A gauge below or above its measuring range, or
switched off), the display, gauge, bars and the channel's card in **Sources** show
the reason instead: *Underrange*, *Overrange*, *Sensor off*, *Sensor error*,
*No sensor* or *Ident error*. A chart shows a gap either way, and nothing is
recorded for that moment.

**Naming and colouring channels.** A device names its channels the way its
driver does (*Pirani*, *ch1*). To show your own name, click the **⚙** on the
channel's card in **Sources** and type it. The same dialog sets the channel's
**Colour**: pick one of the ten colours, or *Other colour…*. The name and the
colour belong to the project (everyone on the project sees them). The name is
used on charts, readouts, in the Timeline and in exports, the colour on charts,
readouts, the Sources cards and in the Timeline; the device keeps its own name,
and recorded data and tags stay with the channel. A channel keeps the colour it
had when a chart or readout of the project first showed it, so it looks the same
after a restart and on every computer of the project. In a project folder you keep
in step with git yourself (a clone with its own remote), ferroDAC does not fix
colours on its own: choose the colour in **⚙** to share it, even if it is the
one the channel shows. The **⚙** on the device's header opens the device's
configuration and controls.

**Two devices with the same name.** Two TPG 256 A, or yours and a colleague's, are two
groups in **Sources**, each with its own **⚙**. As long as their names are the same,
ferroDAC adds what tells them apart: the asset tag from the device's journal if both
have one, else the computer they are connected to, the instrument's own serial number
if ferroDAC can read it (LSA3.1, LSC, Keithley 6221, Edwards), the port, or a number
(*#1*, *#2*). The header then says *TPG 256 A · COM6*, and charts,
readouts, the Timeline and exports say *Pirani · TPG 256 A (COM6)*. Hover the header
for the driver, port and ids. To use your own words, rename one of the devices
(**⚙** on its header ▸ *Name* ▸ **Rename**). A device you switch off, unplug or hide
still counts, so none of that changes a name. A colleague's device counts from the
moment the hub shows it until you close ferroDAC. So your own channel may be exported
as *Pirani · TPG 256 A (durga)* today, and as *Pirani · TPG 256 A* tomorrow if the
colleague's computer is off when you start. If a script finds the exported columns by
name, rename the devices, or look the columns up by channel key in the export's
`manifest.json`: the keys stay the same.

A device's controls always say which device they belong to: *Setpoint · TPG 256 A* in a
slider's **Route ▾** menu. Channels that only the hub still knows, of a device it has no
name for, are listed as *Unknown device #1*, *#2*.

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

The Timeline opens at the size and place you last closed it at (maximised if
it was), with the dividers where you last dragged them, also after a restart.
This is kept on this computer only and does not change what your colleagues
see. Until you drag a divider, the ribbon opens tall enough for the project's
channels. If the screen is now smaller, the window is fitted onto it. The
dividers are kept separately for the Timeline with and without the camera
preview: when a camera's video appears or goes while the Timeline is open, they
move to where you last had them for that view.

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

**Plot images.** A recording card's **🖼 Plots** writes a PNG of each chart over
the recording into the project's reports (a document's /rec *Export now* and a
procedure's chart use the same images). They come out **light**: a white
background, dark axes and labels, and every curve, tag and recording span in its
own colour, in a darker shade where the screen's colour would be faint on white
(the yellow becomes ochre, the sky blue a mid blue). That suits reports and
print. **View ▸ Export defaults…** sets the size, the DPI and the **Theme**
(Light or Dark) for the whole project; **Export…** in a chart's **⚙** changes
them for that chart only (tick *Override the project default*). The preview
next to the settings shows the image as it will be written (with the override
unticked, the project default the chart then uses). **Dark** draws the chart as
the screen shows it. A chart's right-click ▸ **Export…** (PNG, SVG or a copy to
the clipboard, at the size you set there) follows the chart's theme too. Up to 1.4.4 every image was dark; projects that
never chose a theme now export light. A colleague still on 1.4.4 or older keeps
your choice in the shared layout but exports dark. OK in that version's export
dialog saves the settings without a theme: a chart's settings then follow the
project's theme, and the project's settings go back to Light.

**Is all the data in?** While the charts show a past window (not playing), a
small badge under each chart's time axis, at the right, says how far it is. Live,
the badge also appears on a chart you zoomed or panned (so it shows a stretch of
history while the newest data keeps arriving): it covers the time the chart shows
up to the moment of your zoom — data arriving after it is new and does not count —
and hides again when you press **A** and the chart follows the newest data again.

- **✓ Complete**: everything the hub and this PC hold for the time the chart
  shows is drawn. The chart has compared its curves with the list of stretches
  the hub and the local store hold data for, asked after it read them; a stretch
  where nothing was recorded does not count as missing. A chart that also shows
  curves computed by a processor says **✓ Stored data complete**: those are not
  checked.
- **Loading 73 %**: data is still on its way; the number is the share of the
  time shown (where data exists) that is drawn so far.
- **⚠ Incomplete — retry**: part of the data is not drawn, or could not be
  checked: the hub did not answer, even after a few tries (the hatched stretch,
  and the line at the chart's lower left names the curves). Click the badge when
  the hub is back to read the missing data again; hover it to see which curves
  and times. If the hub only failed to say which data it holds, the chart checks
  again by itself and turns *Complete* once the hub answers. On a PC that records
  its own data, its charts also say *Incomplete* while the hub cannot be reached,
  or while it is disconnected (ferroDAC Cloud… ▸ Disconnect): only this PC's data
  could be checked, and the hub may hold more.

Curves computed by a processor are not counted; the badge's tooltip names them.
Waterfalls and spectra are not checked either.

The status bar sums this up for all charts: *All chart curves loaded* (*Stored
chart curves loaded · 2 not checked* when charts show computed curves), *Loading
chart data 73 %*, or *2 charts incomplete — click to retry* (one click reads every
incomplete chart again). It is hidden while the charts are live and follow the
newest data, where there is nothing to load (a live chart you zoomed or panned
counts). If the hub receives data later (a bench still uploading, or
catching up after an outage), the chart notices within about ten seconds, goes
back to *Loading* and draws it.

An export never comes out quietly incomplete: when the hub does not deliver data
it holds for the export's time window, the CSV export stops before anything
reaches the export folder (files already there, or put there meanwhile, are left
alone), and the recording plot export writes no plot. Both say which channel and
which time span could not be read. While the hub cannot be reached, an export
that includes a colleague's channel shown on your charts stops — the hub never
said what it holds for it; a channel this PC records, a curve computed by a
processor or a hub channel no chart shows does not stop it (the export lists
them as warnings). File ▸ Export and a recording card's ⬇ CSV show the reason in a
box, and the automatic export when you stop a recording marks the recording's
card "export failed" — the data stays in the store: once the hub answers, ⬇ CSV
on that card saves the recording to the project again, as Stop would have.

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

A document saves itself while you type. If its file changes meanwhile, because a colleague's
lines arrive or you have it open in another program too, you see both, also if you both write at
the end of a log. If you both change the same line, yours stays, the header says **another
version is in conflicts/**, and the whole document as it was in the file is in the folder
`conflicts` of the project. Copy from it what you need and delete it.

While you edit a document **together with others** (👥 Collaborate), lines that arrive in the
file from elsewhere are not put into the session by themselves. The button **↻ Reload from disk**
appears; one of you clicks it, and everybody has them.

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
published it. You can keep working while it syncs. **Project ▸ History…** shows what was done, and
has Push and Pull for when you want it at once.

**When you and a colleague change the same file**, nothing is lost and nothing stops:

- Layouts, names, colours and the project's settings are merged, setting by setting.
- Notes and other text are merged line by line. If you both added lines at the same place, all of
  them stay, the earlier ones first. If you both changed the same lines, yours stay, and the
  colleague's whole document is in the project's folder `conflicts`, with the name of their
  computer and the day in its name. Copy from it what you need and delete it.
- Of a picture, a data file or a procedure's script yours stays, and theirs is in `conflicts`.
- Of a plot that a procedure makes, everybody has the later one.
- A file that one of you deleted and the other changed stays.

The status bar says so when there is a copy, and where it is. If a file is open in another
program, for example a table in Excel, only this file waits: it follows within a minute after
you close it. If a message is too long for the bar, rest the mouse on it to read all of it. When a
colleague has changed a procedure so that it runs another script, it is switched off on your
computer until you have looked at it and switch it on again.

Delete a layout in ferroDAC, not in the file manager. In a project that you share, a layout or
settings file that is just gone comes back with the next sync, because it was more likely lost
than deleted. The same goes for your other files when many are gone at once: a whole folder with
five or more of them, five or more that are over half of the project, or all there were. If you
did want them gone, **Project ▸ Changes to decide…** deletes them for everybody. Single documents
and data files you can delete with any program. If `project.json` itself is missing, nothing is
synced until it is there again: restart ferroDAC, and it is.

A project's name, channels, bookmarks and layouts also come over the hub itself, within
a moment. When you and a colleague change different things at the same time, both changes stay,
also when one of you was offline. If a message in the status bar says that changes from the hub
are waiting, it also says why. Nothing is lost then, but what you change in that project waits as
well, until the cause is gone. ferroDAC tries again on its own.

**When you both changed the same thing**, for example the title of one chart, both versions are
kept. Everybody has the newer one, and at the bottom right it says **1 to decide**. Click on it, or
choose **Project ▸ Changes to decide…**: the window shows who set what and when, and the one in use
is blue. Click the other one if you want that. It then counts on every PC, and the window says so.
**Keep all as they are** closes all questions at once, and everything stays as it is now. You do not
have to decide anything, and not at once: if nobody does, the blue one stays and nothing is lost. To
change your mind, click *Choose again* while the window is open. That works until somebody else has
changed the value; theirs then stays. It can stay open while you work.

- The sign comes on the PCs whose own change is in question. In the window you also find what
  was changed on other PCs only. Everybody can decide, and if two do so at the same moment and
  differ, you are asked once more.
- If the chart is on your screen, it changes there a second later. While a recording or a procedure
  runs nothing on the screen is rebuilt: the decision counts at once for the others, and your
  screen shows it when the recording has ended.
- If one of you deleted something that the other one has changed, it stays until somebody decides.
  *Delete the chart* takes it away for everybody and asks you first.
- A procedure that comes back or gets another script by your choice is switched off on your PC.
  Look at it, and switch it on again.
- The window also lists the copies in `conflicts` (see above), files that were missing and are
  there again, changes of yours that are gone again (because somebody has chosen or set the
  earlier value, or an older ferroDAC has replaced yours), and which PCs still run such a version.

**Project ▸ Your name…** is what the others see beside your changes, in the project's history and at
your cursor in a shared document. Without it they see the name of your computer.

**A layout that is open** does not show a colleague's change until you open it again, so nothing
moves on your screen while you work. The status bar then says **Changed since you opened it ·
Show**, and under the mouse what it is, for example "2 values and 1 new chart by colleagues".
*Show* opens the layout as it is now; so does a double-click on it in the Workspace tree. You can
go on changing things before you do: what they changed in the meantime stays, and everybody gets
both. If you change the very thing that they have changed, yours counts for now, and theirs is
in *Changes to decide*. If they deleted the whole layout and you change it, it is back for
everybody, and the window asks whether it is to stay.

If a layout cannot be saved, for example because another program holds its file open, the status
bar says **Layout NOT autosaved**. ferroDAC tries again with your next change, and when you open
the project again. If you open another layout before that, your screen is kept in a file first,
and the status bar names it. **File ▸ Open Layout…** opens that file as a layout of the project.

This needs git on your computer and ferroDAC 1.5 on **every** computer of the project. A
colleague's 1.4 still loses some of their own changes, and now and then puts an old title or panel
back over yours. The status bar then says that changes made here are gone again, and
**Changes to decide** lists what they were, so you can set them again. At its lower end it names
the computers that still have such a version. If you both write into the same place of a document,
only the 1.4 computer's text is left, and yours is to be found in the project's history only. So
update all computers of a project within a few days, those with 1.4.0 to 1.4.2 first.

In a hub project your dashboard is always kept in one of the project's shared
**layouts** (the one marked as open in the Workspace tree), so a chart name or a
new panel reaches everyone who has the same layout open: the others see it when
they next open the project, or start the app (once it has connected to the hub).
To share chart names, open the same layout on every bench. Sharing a project
that has no layout yet saves your dashboard as its **Default** layout. If a
colleague changed the layout since you last had the project open, opening it
shows their version, with what you changed in it. If something you did may not be in it any more
(an older ferroDAC on another computer has put it back, or this computer has no git), your
version is saved first in
the `hub_cache` folder of your data folder as `<project id>.working-<date and
time>.json` (the status bar names the file; **File ▸ Open Layout…** opens it and
saves it as a shared layout of the project — the copy itself is never changed;
you can delete these copies once you have checked them). A project shared with an older ferroDAC
whose dashboard was kept only on this computer gets it back as a new shared
layout named after your computer, for example `Working_layout_LABOR_1`; open it
on the other benches to see its chart names there. Deleting the layout you have
open switches to the project's next layout. A layout a colleague renamed opens
under its new name with your arrangement of it. A layout you add while the project is being
synced with its shared repository is saved when the sync has finished; if the sync
brought a layout of the same name, yours gets the next free name (for example
"Bake 2"), and if you open another project before the sync ends, the status bar
says the layout was not added.

## If something is off

- *A device shows NaN or an error badge*: open 🔌 Devices; the device's row
  shows the last error. Serial instruments reconnect on their own when the cable
  comes back.
- *"Not switched on: … known only by its port"*: the layout or session you
  opened lists an instrument without a serial number (or with one that two of its
  instruments share), under an id this computer does not know. Add it in
  🔌 Devices. For a colleague's layout that is all: its
  charts keep showing the colleague's instrument, yours gets its own channels.
  If it is your own instrument and your own session, this computer has lost its
  list of known devices (`registry.json`, in `%LOCALAPPDATA%\ferroDAC` on
  Windows, `~/.config/ferroDAC` on Linux). Added again, the instrument records
  as a new device, and its earlier data stays under the old one; to keep one
  history, close ferroDAC and put a backup of that file back first.
- *"ferroDAC is already running"*: another ferroDAC uses the same data folder. Go to
  its window, or close it and press **Try again**. If you just closed it, it may still be
  saving; give it a moment. If there is no window after some minutes, end ferroDAC in the
  Task Manager; the message's details show its process id.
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
