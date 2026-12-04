# Procedures — analysis scripts that write the report

A **procedure** is a short Python file that waits for something to happen in your
data (an operator's tag, a pressure crossing a threshold, a recording that closed),
analyses it, renders a chart, files the result as a tag and writes a templated
paragraph under a heading of the project report. The same handful of measurements
repeated for every system — pump-down time, leak rate, bake-out — then document
themselves while they are performed.

The design and its reasons are in [DESIGN §18.4](DESIGN.md#184-procedures--trigger-based-analysis-scripts-that-write-the-report-decided-2026-12-02-revised-after-the-four-lens-review-the-same-day).
This page is the user guide.

## A procedure, annotated

The built-in pump-down procedure (`ferrodac/procedures/library/pumpdown.py`):

```python
"""Pump-down time — from the operator's 'pumpdown' tag to the pressure threshold.

(The docstring is shown in the Add procedure dialog.)
"""

ID = "pumpdown"            # optional; defaults to the file name without .py
TITLE = "Pump-down time"   # shown on the card; the default instance name
HEADING = "Pumpdown"       # the report section (each instance can override it)
DOC = "README.md"          # the project doc, relative to the project folder
SINKS = {                  # inputs you route sources into, like a chart
    "pressure": {"dtype": "float", "unit": "mbar", "required": True,
                 "label": "Chamber pressure"},
}
PARAMS = {                 # defaults, editable per instance
    "threshold": {"value": 1e-3, "unit": "mbar", "label": "Threshold"},
    "timeout_s": {"value": 3 * 3600, "unit": "s", "label": "Give up after"},
}

from ferrodac.procedures import on_tag


@on_tag(kind="pumpdown")   # runs when a tag of kind "pumpdown" is set
def run(ctx, tag):
    threshold = ctx.params["threshold"]
    ctx.status(f"waiting for p < {threshold:g} mbar")          # shown on the card
    t_end, p_end = ctx.wait_until("pressure", lambda p: p < threshold,
                                  after=tag.t, timeout=ctx.params["timeout_s"])
    dt_s = t_end - tag.t
    start = ctx.value_at("pressure", tag.t)                    # (t, v) or None
    plot = ctx.plot(["pressure"], tag.t - 60, t_end + 60, title=ctx.instance.name,
                    log_y=True, hlines=[threshold], marks=[tag.t, t_end])
    ctx.report(dt_s=dt_s, t_start=tag.t, t_end=t_end, threshold=threshold,
               p_start=start[1] if start else None, p_end=p_end, plot=plot)
    ctx.tag(t_end, f"{ctx.instance.name}: pump-down {dt_s / 60:.1f} min",
            payload={"dt_s": round(dt_s, 1), "p_end": p_end, "threshold": threshold})
```

Rules for the constants: they must be literals (numbers, strings, lists, dicts) —
arithmetic between numbers such as `3 * 3600` is fine — because ferroDAC reads them
**without running the file**. `ID` and the sink names must be simple ids (letters,
digits, `_`, `-`).

The handler's second argument is the **event**. For a tag trigger it carries the
tag: `tag.t`, `tag.id`, `tag.t_end`, and the tag's own fields (`tag.label`,
`tag.kind`, …) read straight through.

## Templates and instances

The file is a *template*. Adding it to a project (Procedures dock ▸ ＋ Add
procedure…) **copies** the `.py` and its report template into the project's
`procedures/` folder and makes an *instance*: a card with a name, its own params,
heading, doc, watch window and sink bindings. Two instances of one template (chamber
A and chamber B) are normal; route each one's sinks from the Sources panel.

Templates are found in three places; the first one with a given `ID` wins:

| Where | Path | Travels with |
| --- | --- | --- |
| the project | `<project>/procedures/` | git and the project export |
| your library | `~/.config/ferrodac/procedures/` (under your user folder on Windows too) | this machine |
| built-ins | shipped with ferroDAC | the app |

Because the project keeps its own copy, a report stays reproducible when the library
or the app changes. When the library copy differs, the card offers *Update from
library*.

## In the app

- **The Procedures dock** (View ▸ Procedures, tabbed next to Events) has one card
  per instance of the active project: its name, template ID and file, the
  **● on / ○ off** switch ("runs on this machine"), the **routed badge** ("1/1
  routed"; amber when a required sink is open or bound to a derived source — hover
  it for every sink and the source it is bound to), the state light (off · not
  trusted · load error · unrouted · armed · running · queued · ok / warning / error
  with the time · interrupted · outside watch window · paused), the skipped and
  orphaned counts, hand-edited blocks with *Replace* / *Keep*, "report not placed"
  or "incomplete data" after the last result (hover for which), and the last error
  with *Details…*. Its buttons: **▶ Run at…** (a time picker, default the timeline
  head), **Run over window…** (default the timeline window; the campaign span is
  one click away; when the runs finish it lists what each did — or says it found
  no trigger), **↻ Again** (the last event once more), **⚙** (name, params with
  their labels and units, report heading and doc, watch window) and **✕** (removes
  the instance; its file, report blocks and result tags stay). *Run at…* and *Run
  over window…* stay greyed until every required sink is routed (the tooltip says
  so); while the light says "not trusted" the card offers **Trust…**, which asks
  the trust question for the file as it is now and arms the instance again. **⚙**
  checks each param against its declared type — a number takes simple arithmetic
  (`3 * 3600`), not a unit (the unit is shown beside the field) — and keeps OK
  greyed with the reason until every value fits. When the library copy differs
  the card offers **⬆ Update from library**: it asks first, lists the files it
  replaces and keeps each as `<name>.bak` beside it. **＋ Add procedure…** lists
  the templates grouped *In this project* / *Your library* / *Built in* with their
  docstrings, imports a file from anywhere (refused when another project file has
  the same `ID`; a different file of the same name is replaced only after asking,
  the old one kept as `.bak`) and opens the project's `procedures/` folder. **Build
  report** replays the campaign span through every switched-on instance: it runs
  every trigger that has no finished run yet (new, failed or interrupted ones),
  lists the rest as skipped, and lists what each run did; an instance in the middle
  of a live run (a pump-down still waiting) is listed as *busy* — build again when
  it has finished; while it waits the button reads **Cancel report**. To recompute
  everything — after changing ⚙ params, say — use *Run over window…*.
- **Routing.** A procedure's sinks appear in the Sources panel's routing menu like
  a chart's ("Chamber A · Chamber pressure"); they take stored sources only (device
  channels and manual inputs — not processor outputs, which are never stored). The
  binding is saved with the instance in `procedures/instances.json`, not in the
  layout: opening another layout keeps it. Procedure sinks are not listed in the
  Sinks dock; the card is their home.
- **The chart's right-click menu** has *Procedures ▸* with every instance that has
  a manual trigger: picking one places its trigger tag at the time under the
  cursor. An unrouted instance is greyed with the reason (on or off); one that is
  off but routed offers *Enable and run*.
- **＋ Tag** (and editing a tag) offers the trigger kinds of switched-on instances
  in its Type list, labelled with the procedure's name.
- **The navigator** lists the instances under *Procedures* with their state;
  double-click opens the file in your editor command (none set: Notepad on
  Windows, `$VISUAL` / `$EDITOR` or `xdg-open` elsewhere, else its folder — a `.py`
  is never handed to the system's "open", which on Windows would run it),
  right-click runs at the head, switches it on/off or removes it.
- **Without the durable store** procedures cannot read data: the cards say
  "durable store disabled — procedures paused" and nothing runs.
- **Control surface** (scope `admin` for anything that adds, enables or runs code):
  `procedure.templates`, `procedure.list` (each sink's port key, label, unit and
  bound source), `procedure.add {template, name?}`, `procedure.remove {id}`,
  `procedure.enable {id, on}`, `procedure.run {id, t | t0, t1}` (returns
  `{run_id}` at once) and `procedure.status {id?}`. A file this machine has not
  trusted runs through a verb only with `"trust": true`. `tag.add` takes `kind`,
  `severity`, `t_end`, `payload` and `refs` too. The card's other actions:
  `procedure.configure {id, name?, params?, heading?, doc?, watch?}` (⚙; params
  typed like the dialog, `null` resets one; watch `"campaign"` | `"live"` |
  `{t0, t1|null}`), `procedure.run_again {id, event_id?, trust?}`,
  `procedure.resolve_block {id, block_id, replace}` (Replace / Keep for a
  hand-edited block), `procedure.trust {id}`, `procedure.import {path, replace?}`,
  `procedure.library_diff {id}` (read) and `procedure.update_from_library {id}`
  (destructive: `confirm`). The waits block the caller, never the GUI:
  `procedure.wait {run_id, timeout?}` (read; ≤ 300 s) returns a run's outcomes,
  `procedure.build_report {t0?, t1?, timeout?}` builds the report over the
  campaign span or a window (≤ 600 s, one deadline: a busy instance gets `busy`, a
  job still queued at the deadline `timeout`). `procedure.runs {id?, limit?}`
  (read) is this machine's run history. `doc.upsert_block {heading, block_id,
  body, name?, force?, anchor?}` (scope `control`) writes a managed block of your
  own through the same doc service; `tag.list` filters by `kind`, `t0`/`t1`,
  `ref`, `project` and `include_deleted`; `sample.current {t?}` answers for a
  past data time.

## Triggers

| Decorator | Fires when | Event |
| --- | --- | --- |
| `@on_tag(kind, label=None)` | a tag of that kind (and label) is set on this machine | `TagEvent` |
| `@on_threshold(sink, below=… or above=…, hold_s=0)` | the sink crosses the value and stays there `hold_s` seconds | `ThresholdEvent(sink, key, t_cross, value)` |
| `@on_recording()` | a recording is stopped | `TagEvent` of the recording |
| `@on_event(predicate)` | `predicate(view, event)` turns true, or returns a new key | `PredicateEvent(source, handler, key)` |
| `@on_span()` | *Run over window…* or **Build report** | `SpanEvent(t0, t1)` |

**Manual runs.** A tag trigger doubles as the manual trigger: the chart's right-click
*Procedures ▸ name*, the card's ▶ *Run at…* and the `procedure.run` verb create a tag
of that kind aimed at one instance (`refs: ["procedure:<id>"]`), so only that
instance runs. An untargeted tag of the kind runs every enabled instance that
declares it. A file with a `run` function and no `@on_tag` gets an implicit
`@on_tag(kind=ID)`, so every procedure can be placed from the chart.

**Thresholds** work in data time: the first sample only establishes the state (a
pressure already below the threshold does not fire), the condition must hold for
`hold_s` seconds of samples, the event time is the first sample past the threshold,
and re-arming needs the opposite condition for `hold_s` too. A data gap longer than
30 s starts over.

**Predicates** (`on_event`) see `view.event` (a `TagEvent` or a
`ReadingEvent(sink, key, t, value)`), `view.params` and `view.last[sink] = (t, v)`.
A predicate is edge-triggered: returning `True` fires when it was false before, and
returning a key (a string, number or tuple) fires once per key — ever, across
restarts. The first evaluation after the instance is switched on (or the app starts,
or a sink is re-routed) only learns the current answer and never fires, so a
condition that already holds does not fire again.
They must be fast filters: no reads, no waits. A predicate that raises or takes
longer than 50 ms three times in a row switches its instance off, with the reason on
the card.

**What never triggers:** tags that arrived from the hub (a colleague's tag runs on
their machine; run it here by hand) — even one aimed at an instance here, because
that manual run already ran on the machine that placed it — and a procedure's own
result and error tags.

### The watch window

Automatic triggers only fire for events whose **data time** lies in the instance's
watch window, so a new procedure does not write reports for the last twenty years:

- `campaign` (default) — the project's campaign span; without a span, like `live`;
- `live` — from the moment the instance was enabled;
- from a time until live, or a fixed window.

The window applies to device- and processor-made tags and to readings. **Tags you
set yourself, and tags aimed at the instance, always fire**, whatever time they point
at. Enabling an instance never scans history; *Run over window…* and **Build
report** do, explicitly.

Tags filed under **another project** never trigger an instance here (nor show in
`ctx.tags`), even when that project's campaign overlaps this one: a procedure sees
its own project's tags, unfiled tags and tags aimed at it.

### Enabled, per machine

The active switch is stored per machine in `<project>/procedures/local.json` (kept out
of git by the managed `.gitignore` block). A project cloned or opened elsewhere
arrives with its procedures **off** there; automatic triggers run on exactly the
machines that switched them on. Triggers that match while an instance is off are
counted ("N skipped while inactive"), each with a run button.

### Runs, once each

Every automatic event runs once per instance. The run log keys a run by
`(instance, event id, event time, end time)`:

- **moving** a trigger tag runs it again and replaces its report block and result
  tags (they have fixed ids); moving it back runs it once more;
- **deleting** a trigger tag marks its block and results *orphaned* on the card;
- *Run again* and targeted manual runs always run;
- a run that was in progress when the app closed, or when you switched the
  instance off or removed it, shows as *interrupted*;
- only a run that **finished** counts: a failed or interrupted run runs again the
  next time its trigger fires and on **Build report**.

One run per instance at a time; later firings queue ("queued" on the card).

## The `ctx` API

| Call | What it does |
| --- | --- |
| `ctx.params` | the instance's params (`{name: value}`) |
| `ctx.instance` | `.id`, `.name`, `.template` |
| `ctx.project` | `.id`, `.name`, `.path`, `.span` |
| `ctx.event` | the trigger event |
| `ctx.run_dir` | `<project>/reports/procedures/<instance>/<event id>/` |
| `ctx.sink(name)` | `.key`, `.name`, `.unit`, `.label`, `.routed` (or None) |
| `ctx.read(name, t0, t1)` | full-resolution `(t, v)` arrays |
| `ctx.query(name, t0, t1, max_points=2000)` | decimated `(t, v)` (min/max per bucket) |
| `ctx.value_at(name, t)` | the last sample at or before `t`, `(t, v)` or None |
| `ctx.wait_until(name, pred, after=None, timeout=None, poll_s=1.0)` | the first sample after `after` with `pred(v)` true → `(t, v)`; raises `Timeout`, `Cancelled` |
| `ctx.wait_for_tag(kind, after=None, timeout=None)` | the first tag of `kind` after `after`; same rules |
| `ctx.tags(kind=None, t0=None, t1=None)` | tags, by time |
| `ctx.tag(t, label, kind="result", comment="", severity="info", t_end=None, payload=None, key=None)` | files a result tag → id |
| `ctx.plot(sinks, t0, t1, title=None, name="plot", log_y=None, hlines=(), marks=())` | renders a chart → project-relative path; `t0` defaults to the event time, `t1` to the event's end, else where your last `wait_until`/`wait_for_tag` returned, else the run window's end (never "now", so a re-run draws the same chart) |
| `ctx.plot(panel="<chart id or title>", t0=…, t1=…)` | renders an existing dashboard chart |
| `ctx.save(name, data)` | writes bytes/text into the run folder → path |
| `ctx.report(template=None, text=None, heading=None, doc=None, anchor=None, **values)` | renders and places the report block → the snippet |
| `ctx.log(msg)` / `ctx.status(msg)` | the log / the card's status line |
| `ctx.cancelled` / `ctx.check()` | cancellation, for long loops |

**Data time, everywhere.** `wait_until` does not subscribe to live data; it walks the
stored data from `after` towards the present and polls once it has caught up. The
deadline is `after + timeout` in data time, capped at the end of the watch window (or
of the window being rebuilt). A re-run months later reads the same samples and
returns the same answer; there is deliberately no "latest value" call.

**Units.** Every read returns values in the **sink's** declared unit: a gauge that
reports Pa, routed into an mbar sink, arrives in mbar.

**Incomplete data.** Reads are strict: when part of the window could only come from
an unreachable hub, the gap is recorded with the run (`problems` in its outcome and
the card's last result), so an incomplete run is visible instead of quietly computing
a wrong number. The same goes for **Build report**: when the history it replays has
such a gap, it lists an *incomplete data* row, since triggers in the gap may be
missing.

**Cancelled** is raised from waits when the instance is switched off or removed or
the app closes. It deliberately does not derive from `Exception`, so a broad
`except Exception:` in your handler does not swallow it.

## Report templates and filters

`ctx.report(**values)` renders the template named after the procedure file
(`pumpdown.py` → `pumpdown.md`, looked up in the project's `procedures/` and
`procedures/templates/`, then the library, then the built-ins), or `template="name"`,
or an inline `text="…"`. Templates are [Jinja2](https://jinja.palletsprojects.com/):

```jinja
{% if ok -%}
**{{ instance.name }}**: below {{ threshold | sci }} mbar after **{{ dt_s | duration }}**.

![pressure]({{ plot }})
{%- else -%}
**{{ instance.name }}**: not reached within {{ timeout_s | duration }}.
{%- endif %}
```

Variables: your keyword arguments, plus `procedure` (`id`, `title`), `instance`
(`id`, `name`, `template`), `event` (`id`, `t`, `t_end`, and `kind`/`label` for tags,
`sink`/`value` for thresholds), `project` (`id`, `name`, `path`, `span`), `params`
and `ok` (True unless you pass it). A misspelt variable is an **error** (shown on the
card), not an empty gap. Templates render in Jinja2's sandbox: they read and format
values but cannot call into Python internals or change the values (put logic in the
`.py`). Paths returned by `ctx.plot`/`ctx.save` are rewritten
relative to the doc's own folder, so image links work wherever the doc sits.

| Filter | Example | Result |
| --- | --- | --- |
| `si(unit, digits=3)` | `{{ 0.0123 \| si("A") }}` | `12.3 mA` |
| `sci(digits=3)` | `{{ 0.00123 \| sci }}` | `1.23e-3` |
| `duration` | `{{ 750 \| duration }}` | `12 min 30 s` (`3 h 05 min`, `2 d 03 h`) |
| `dt(fmt="%Y-%m-%d %H:%M")` | `{{ event.t \| dt }}` | local time |
| `fmt(spec)` | `{{ 3.14159 \| fmt(".2f") }}` | `3.14` |

Missing or non-finite values render as `n/a`.

## Report blocks

The snippet lands in the doc between two invisible markers:

```markdown
<!-- ferrodac:block id="<instance>:<event id>" sha="…" -->
…the rendered template…
<!-- /ferrodac:block -->
```

- **Placement.** Under the instance's heading, at the **end of that section**
  (after any sub-sections, before the next heading of the same or a higher level).
  Headings match case-insensitively and ignore section numbers: `Pumpdown` finds
  `## 3.2 pumpdown`. If several match, the first wins and the card says so. A missing
  heading is added at the end of the doc as `## Pumpdown`. To pin blocks to an exact
  spot, put `<!-- ferrodac:anchor id="pd" -->` on its own line and pass
  `ctx.report(anchor="pd", …)`.
- **Re-runs replace their own block**, wherever you moved it. A new trigger tag (the
  next measurement) adds a new block below the earlier ones.
- **Hand edits are respected.** The `sha` is a fingerprint of what ferroDAC wrote. If
  you edit the text inside a block, the next run leaves it alone and the card offers
  *Replace* / *Keep*; Build report lists such blocks.
- Nothing outside the markers is ever changed.
- **An open doc takes the block through its editor.** When the doc is open in the
  Docs view, a doc panel or a pop-out, the block is applied inside the editor (and
  the live session when collaborating), so your next keystroke does not save over
  it. The file is written directly only when no editor has it open. An editor that
  cannot take it yet — still joining a collaboration room, busy rendering — is
  asked again for a few seconds; if it still cannot, the run says **report not
  placed** instead of writing under it.
- **Not placed.** If the block could not be written (the doc was held open on
  Windows, the editor did not confirm it, or the doc ends inside an unclosed
  ```` ``` ```` code fence), the run finishes as a *warning* and the card says
  "report not placed" with the doc and heading. Fix the cause and *Run again*.

## Results as tags

`ctx.tag(...)` files a tag of kind `result` (or any kind you pass) at the time you
give, with origin *procedure*, the project, the trigger tag's sample, and a
`procedure:<instance>` ref. Its id is derived from the instance, the event and the
call (or your `key=`), so a re-run **updates** the same tag instead of adding another.
Payload values are stored as strings.

A **timeout is a result**: if `wait_until`'s condition never holds, the runner files a
`warn` result tag at the deadline ("not reached within 3 h 00 min") and renders your
template with `ok=False` — so write the `{% else %}` branch. The warning takes the
place of the handler's first result tag, so a re-run that succeeds replaces it
instead of leaving both. A **code error** shows
on the card with the traceback and leaves one local `procedure-error` tag per kind of
failure until a run succeeds.

## Trust

A procedure is ordinary Python with the full rights of the app: there is no sandbox.
When you add a procedure, and before a file runs on this machine for the first time,
ferroDAC asks once ("Trust and run this procedure?", with the file's path and the
start of its sha256) and remembers the file's path and a content hash of the file
**and its report templates** (`<name>.md`, `templates/<name>.*`) in
`~/.config/ferrodac/procedures/trusted.json`. The project keeps its own copy, so a
built-in procedure added to a project is asked about once too. If the file or one of
its templates changes — a colleague pushed an edit — it asks again. Templates
themselves render in a sandbox: they can format the values they are given, not run
code. Reading a file to list it never runs it.
Only trust code you would run yourself.

## Where files live

| File | What |
| --- | --- |
| `<project>/procedures/<name>.py` | the procedure (versioned with the project) |
| `<project>/procedures/<name>.md`, `procedures/templates/` | its report templates |
| `<project>/procedures/instances.json` | the instances: id, name, template ID and file, params, heading, doc, watch window, sink bindings |
| `<project>/procedures/local.json` | per machine, not in git: enabled switches and the run log |
| `<project>/reports/procedures/<instance>/<event>/` | charts and saved files of each run (overwritten on re-run) |
| `~/.config/ferrodac/procedures/` | your procedure library and `trusted.json` |

## Troubleshooting

- **Nothing happens when I set the tag.** Is the instance switched on *on this
  machine*? Is the tag's kind exactly the trigger kind? Is the required sink routed
  (the routed badge)? A device-made tag outside the watch window is ignored; a tag
  you set yourself always runs.
- **"N skipped while inactive".** Triggers matched while the instance was off. Run
  them from the card, or use *Run over window…*.
- **"not trusted".** The file is new on this machine or changed since you trusted it.
  Review it, then use **Trust…** on the card.
- **"report not placed".** The block could not be written into the doc: the file
  was held open (Windows) or the open editor could not take it in time. Run again
  once the doc is free.
- **"instances.json had the wrong shape".** The file was edited by hand or by a
  tool into something ferroDAC cannot read. What could be read is loaded, the
  original is kept beside it as `instances.json.bad-<time>`; fix and copy back.
- **The block did not change after a re-run.** It was edited by hand; choose
  *Replace* on the card.
- **`UndefinedError` on the card.** The template uses a variable the handler did not
  pass — often in the `ok=False` branch, which only gets `reason`, `timeout_s`,
  `deadline`, `after` and `what` besides the standard variables.
- **"durable store disabled — procedures paused".** Procedures read stored data;
  enable the local store.
- **Units do not convert.** The routed source's unit has a different dimension from
  the sink's (Pa into a K sink); route the right source.
