// ferroDAC in-app document view (editor + live preview + collaboration).
//
// The .md FILE is the source of truth. CodeMirror holds the live text:
//   * SOLO  — edits autosave (debounced) to the file via the Qt `bridge`.
//   * COLLAB — a Yjs doc (bound via y-codemirror.next, behind a Compartment so
//     solo is byte-for-byte untouched) drives the editor; opaque updates ride the
//     Qt bridge to the hub, and the text is materialised back to the .md (locally
//     and, by the room leader, on the server). Presence cursors come from Yjs
//     awareness. Three view modes — Read / Edit / Split. Bundled offline (no CDN).

import { EditorView, basicSetup } from "codemirror";
import { Compartment, EditorState, Transaction } from "@codemirror/state";
import { markdown, markdownLanguage } from "@codemirror/lang-markdown";
import { languages } from "@codemirror/language-data";
import { startCompletion } from "@codemirror/autocomplete";
import { oneDark } from "@codemirror/theme-one-dark";

import * as Y from "yjs";
import { yCollab } from "y-codemirror.next";
import {
  Awareness,
  encodeAwarenessUpdate,
  applyAwarenessUpdate,
} from "y-protocols/awareness";

import { unified } from "unified";
import remarkParse from "remark-parse";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import remarkRehype from "remark-rehype";
import rehypeKatex from "rehype-katex";
import rehypeHighlight from "rehype-highlight";
import rehypeStringify from "rehype-stringify";

import mermaid from "mermaid";
// suppressErrorRendering: don't draw mermaid's "bomb" error SVG (it gets appended to
// document.body and orphans there); we validate + show a clean inline error instead.
mermaid.initialize({ startOnLoad: false, theme: "dark", securityLevel: "strict",
                     suppressErrorRendering: true });

const processor = unified()
  .use(remarkParse)
  .use(remarkGfm)
  .use(remarkMath)
  .use(remarkRehype)
  // ignoreMissing: a ```mermaid (or other unknown) fence passes through untouched
  // (raw source preserved) instead of throwing — we render mermaid ourselves below.
  .use(rehypeHighlight, { detect: true, ignoreMissing: true })
  .use(rehypeKatex)
  .use(rehypeStringify);

// A standalone `$$ … $$` line → centered display math (what every tool does);
// remark-math only treats it as display when the fences are on their own lines.
function expandDisplayMath(md) {
  return md.replace(/^[ \t]*\$\$([^$]+?)\$\$[ \t]*$/gm,
                    (_m, inner) => `$$\n${inner.trim()}\n$$`);
}

const $ = (id) => document.getElementById(id);

let bridge = null;
let editor = null;
let docDir = "";          // the open doc's folder — resolves relative image links
let recordingsCache = [];               // [{id,label,t0,t1}] — the /rec macro's choices
const recordingsWaiters = [];           // resolvers awaiting a cold-cache fetch
let pendingRec = null;                  // {id, mode:"list"|"export"} — drives stage 2
const existingResults = new Map();      // recId → files ALREADY exported (fast scan)
const existingWaiters = new Map();
const exportResults = new Map();        // recId → files from a fresh export-now
const exportWaiters = new Map();
let processorsCache = [];               // [{kind,label}] — the /proc macro's choices
let camerasCache = [];                  // [{key,label}] — the /cam macro's choices
const camerasWaiters = [];
let awaitingCamShot = false;            // a /cam snapshot is being taken
let mediaCache = [];                    // [{name,relpath,kind}] — existing photos/clips (/cam)
const mediaWaiters = [];
const processorsWaiters = [];           // resolvers awaiting a cold-cache fetch
let awaitingProcInsert = false;         // a picked processor's source is being fetched
let awaitingDevTable = false;           // the /dev instruments table is being built
let awaitingMeta = false;               // the /meta front-matter block is being built
let mode = "read";        // read | edit | split
// The text the editor last loaded or saved: what the next save is made from. The file may
// hold more than that by then (a colleague's lines that git brought, another program's), and
// Qt puts the three together (save, below).
let lastSynced = "";
let saveTimer = null;
let saves = 0;            // all saves this page has sent, …
let unanswered = 0;       // … and those Qt has not answered yet
let unsaved = false;      // the last one did not get into the file
// The document the editor holds: Qt's key for it (its absolute path). Every save
// names it, so text can only land in the file it was typed in — a save that
// reaches Qt after a doc switch still goes to its own file, never the new one.
let docKey = null;

// -- collaboration state --------------------------------------------------
const collabCompartment = new Compartment();   // holds the yCollab binding (empty in solo)
let collabActive = false;
let collabReady = false;  // have we got our initial state? (gates materialise)
let ydoc = null;
let awareness = null;
let actorName = "";
let joining = false;      // joined a room that has a text, and not saved it here yet
let roomText = null;      // that text, before anybody changed it here
let matTimer = null;      // debounce: materialise the text → local .md + server snapshot
// Periodic checkpoint: while collaborating, every 5 s check whether the doc changed
// and 30 s passed since the last checkpoint or 200 updates accumulated; if so send
// the FULL Yjs state as a compaction. The hub keeps only the room leader's or seeder's
// (others' are dropped): it becomes the persisted baseline and trims the hub's update
// log. The Qt controller drops it while the doc is open in more than one local view.
const COMPACT_AFTER_MS = 30000;
const COMPACT_AFTER_UPDATES = 200;
let compactTimer = null;  // setInterval while collaborating
let updatesSinceCompact = 0;
let lastCompactAt = 0;

// base64 ↔ Uint8Array — Yjs updates are binary, the Qt/JS bridge carries strings.
function b64encode(u8) {
  let s = "";
  const CH = 0x8000;
  for (let i = 0; i < u8.length; i += CH)
    s += String.fromCharCode.apply(null, u8.subarray(i, i + CH));
  return btoa(s);
}
function b64decode(str) {
  const s = atob(str);
  const u8 = new Uint8Array(s.length);
  for (let i = 0; i < s.length; i++) u8[i] = s.charCodeAt(i);
  return u8;
}

function colorFor(name) {
  let h = 0;
  for (let i = 0; i < name.length; i++) h = (h * 31 + name.charCodeAt(i)) >>> 0;
  return `hsl(${h % 360} 70% 60%)`;
}

function renderPresence(actors) {
  const el = $("presence");
  if (!el) return;
  el.replaceChildren();
  for (const a of actors) {
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.title = a;
    chip.textContent = ((a.split("@")[0] || "?")[0] || "?").toUpperCase();
    chip.style.background = colorFor(a);
    el.appendChild(chip);
  }
}

let renderSeq = 0;
async function renderPreview() {
  const seq = ++renderSeq;                          // drop stale out-of-order renders
  let html;
  try {
    html = String(await processor.process(expandDisplayMath(text())));
  } catch (e) {
    html = `<pre class="render-error">render error: ${String(e)}</pre>`;
  }
  if (seq !== renderSeq) return;                    // only the latest render wins
  html = postProcess(html);
  const doc = $("doc");
  const top = doc.scrollTop;                        // replacing innerHTML resets scroll
  doc.innerHTML = html;
  doc.scrollTop = top;                              // …so put the reader back where they were
  watchLocalImages(doc);
  await renderMermaid(doc, seq);
}

// A relative image that fails to load is reported to Qt: in a hub project the file
// may simply not have arrived on this machine yet (a plot a procedure made
// elsewhere); the app syncs the project and, when files land, assetsChanged
// reloads every local image (a fresh query string defeats the cache).
function watchLocalImages(root) {
  for (const img of root.querySelectorAll("img[data-rel]")) {
    img.addEventListener("error", () => {
      if (bridge) bridge.imageMissing(img.dataset.rel);
    }, { once: true });
  }
}

function reloadLocalImages() {
  const doc = $("doc");
  if (!doc || !docDir) return;
  watchLocalImages(doc);
  for (const img of doc.querySelectorAll("img[data-rel]")) {
    try {
      const u = new URL(img.dataset.rel, "file://" + docDir + "/");
      u.searchParams.set("v", String(Date.now()));
      img.src = u.href;
    } catch (e) { /* keep what is there */ }
  }
}

// Fix up the rendered HTML before it goes live. A <template> parses inertly (no image
// fetch, no script), so each img loads exactly once, with the right URL.
//  * Images: the preview page is served from dist/, so a relative ![](plots/x.png)
//    would resolve against the BUNDLE, not the .md. Rewrite relative image srcs to
//    an absolute file:// under the doc's folder.
//  * Links: this page hosts the privileged Qt `bridge`, so a link must never run
//    script here. Only in-page anchors, http(s)/mailto and relative links keep
//    their href; every other scheme (javascript:, data:, vbscript:, file:, …) loses
//    it. Clicks never navigate this page either: see onDocLinkClick.
function postProcess(html) {
  const tmpl = document.createElement("template");
  tmpl.innerHTML = html;
  if (docDir) {
    for (const img of tmpl.content.querySelectorAll("img[src]")) {
      const src = img.getAttribute("src");
      if (!src || /^(https?:|data:|file:|blob:|\/\/)/i.test(src)) continue;
      try {
        img.setAttribute("src", new URL(src, "file://" + docDir + "/").href);
        img.dataset.rel = src;                        // kept: reloads + missing-file reports
      } catch (e) { /* leave the original src */ }
    }
  }
  for (const a of tmpl.content.querySelectorAll("a[href]")) {
    if (linkAllowed(a.getAttribute("href"))) continue;
    a.removeAttribute("href");
    a.classList.add("blocked-link");
    a.title = "Link disabled: only web, mail and relative links open from a document";
  }
  return tmpl.innerHTML;
}

// Judge the href the way the browser would: the URL parser normalises what a string
// test misses (`java\tscript:`, leading spaces, upper case). A relative link resolves
// against the http: base, so it passes like an absolute http(s) one.
const LINK_BASE = "http://x.invalid/";
function linkAllowed(href) {
  if (href.startsWith("#")) return true;            // in-page anchor (e.g. a footnote)
  let url;
  try { url = new URL(href, LINK_BASE); } catch (e) { return false; }
  return url.protocol === "http:" || url.protocol === "https:"
    || url.protocol === "mailto:";
}

// A clicked (or middle-clicked) preview link never navigates this page: Qt decides
// what it opens (system browser, this view, the target's folder, or nothing), so the
// raw href goes over the bridge, where a relative one resolves against the doc.
// In-page anchors keep the browser's default (scroll to the target).
function onDocLinkClick(e) {
  const a = e.target && e.target.closest ? e.target.closest("a") : null;
  if (!a) return;
  if (e.type === "auxclick" && e.button !== 1) return;   // right button → context menu
  const href = a.getAttribute("href");
  if (href === null || href.startsWith("#")) return;      // blocked (inert) / anchor
  e.preventDefault();
  if (!bridge) return;
  // The link may swap the document under the editor: save the edits still waiting
  // on the autosave debounce FIRST, so they land in this doc's file, not the next
  // one's (the bridge delivers the two calls in order).
  if (!collabActive) saveNow();
  bridge.openLink(href);
}

// Turn ```mermaid fences into rendered SVG. Mermaid is async, so honour the render
// sequence: bail if a newer render started while we were drawing.
async function renderMermaid(root, seq) {
  const blocks = root.querySelectorAll("code.language-mermaid, code.lang-mermaid");
  for (const code of blocks) {
    if (seq !== renderSeq) return;
    const src = code.textContent.trim();
    const host = code.closest("pre") || code;
    const fail = (e) => {
      if (seq !== renderSeq) return;
      const err = document.createElement("div");
      err.className = "mermaid-error";
      err.textContent = "⚠ mermaid: " + ((e && (e.message || e.str)) || String(e));
      host.replaceWith(err);
    };
    try {
      await mermaid.parse(src);                     // validate FIRST — no DOM, no orphan bomb
    } catch (e) {
      fail(e);
      continue;
    }
    if (seq !== renderSeq) return;
    try {
      const { svg } = await mermaid.render("m" + Math.random().toString(36).slice(2), src);
      if (seq !== renderSeq) return;
      const fig = document.createElement("div");
      fig.className = "mermaid-figure";
      fig.innerHTML = svg;
      host.replaceWith(fig);
    } catch (e) {
      fail(e);
    }
  }
}

function text() {
  return editor ? editor.state.doc.toString() : lastSynced;
}

function scheduleSave() {                       // SOLO only
  clearTimeout(saveTimer);
  saveTimer = setTimeout(saveNow, 600);
}

function saveNow() {                            // SOLO only: land pending edits now
  clearTimeout(saveTimer);
  // A live session saves through scheduleMaterialise. A solo autosave still pending
  // when a session starts must not run in it: the editor is cleared while a joining
  // view awaits the room's state, and that "" would be written over the file.
  if (collabActive) return;
  if (unsaved || text() !== lastSynced) save(text());
}

// Every save goes through here: Qt writes the text into the .md (the file stays truth), and
// with it what the file has got since the text this one was made from. It answers with what
// the file holds then, or null if it could not be written; `then` gets that (else: onFile).
function save(t, then) {
  if (!bridge) return;
  readRoom();
  const key = docKey, joined = joining;
  const base = joined ? roomText : lastSynced;
  joining = unsaved = false;
  lastSynced = t;
  saves++;
  unanswered++;
  bridge.save(key, base, t, joined, (answer) => {
    unanswered--;
    if (key !== docKey) return;                 // the editor holds another document now
    const now = JSON.parse(answer);
    if (now === null) {                         // the header says so; try again in a while
      unsaved = true;
      clearTimeout(saveTimer);
      saveTimer = setTimeout(() => { if (key === docKey && holdsText()) save(text()); }, 5000);
    } else if (then) then(now);
    else {
      if (!collabActive && text() === t) status("saved");
      onFile(now);
    }
  });
}

function holdsText() {     // (a view that waits for the room's state has no document)
  return !collabActive || collabReady;
}

// What the file holds, as Qt has just read or written it.
function onFile(now) {
  if (unanswered) return;                       // our last save was not in it yet: Qt answers that
  if (!holdsText()) { lastSynced = now; return; }
  if (collabActive) {                           // the live session is truth, not the file
    // What the file has more stays there, and is not put into the session unasked: every
    // member gets the same lines by git, and they would be in it once per member.
    const more = now !== lastSynced && now !== text();
    showReload(more);
    if (more) status("⚠ changed on disk");
    return;
  }
  // Being edited: the next save puts it together, and the answer brings it here.
  if (now === lastSynced || unsaved || text() !== lastSynced) return;
  lastSynced = now;
  applyTextToEditor(now, true);
  renderPreview();
  status("");
}

function status(s) {
  const el = $("status");
  if (el) el.textContent = s;
}

// ── editor macros: `/rec` → recording → plot/CSV → insert markdown ──────────
// Exports are on-demand: picking a recording asks Qt to materialise its CSV+plots
// (into the project's reports/), then we offer those files as the next completions.
function waitMap(results, waiters, id) {        // resolve from cache or await the signal
  if (results.has(id)) return Promise.resolve(results.get(id));
  return new Promise((resolve) => {
    const ws = waiters.get(id) || [];
    ws.push(resolve);
    waiters.set(id, ws);
  });
}

function resolveMap(results, waiters, id, files) {
  results.set(id, files);
  const ws = waiters.get(id);
  waiters.delete(id);
  if (ws) ws.forEach((r) => r(files));
}

function spanLabel(rec) {
  try {
    const when = new Date(rec.t0 * 1000).toLocaleString();
    return `${when} · ${Math.max(0, rec.t1 - rec.t0).toFixed(0)}s`;
  } catch (e) { return ""; }
}

function refMarkdown(f) {                      // image embed for plots, plain link for data
  return f.kind === "plot" ? `![${f.name}](${f.relpath})` : `[${f.name}](${f.relpath})`;
}

function fileOption(f) {                        // a completion that inserts one file's link
  return {
    label: f.name, detail: f.kind,
    type: f.kind === "plot" ? "text" : "string",
    apply: (v, c, from, to) =>
      v.dispatch({ changes: { from, to, insert: refMarkdown(f) } }),
  };
}

// /cam: an EXISTING project photo/clip. Photos embed as an image; clips insert a
// link (the remark pipeline drops raw HTML, so a <video> wouldn't render — a link
// is portable and matches how /rec inserts non-image files).
function mediaOption(m) {
  const clip = m.kind === "clip";
  const icon = clip ? "🎬" : "📷";
  const label = m.name.startsWith(icon) ? m.name : icon + " " + m.name;  // no double icon
  const md = clip ? `[${label}](${m.relpath})` : `![${m.name}](${m.relpath})`;
  return {
    label, detail: "insert existing", type: clip ? "string" : "text",
    apply: (v, c, from, to) => v.dispatch({ changes: { from, to, insert: md } }),
  };
}

// test seam: the pytest suite drives the slash menu through this
window.__fd_slash = (ctx) => Promise.resolve(slashSource(ctx));

// Resolve a macro's data cache. Always fires a refresh; when the cache is cold
// (e.g. right after a doc reload reset the page) it AWAITS the fetch so the menu
// populates on the first keystroke instead of silently showing nothing. A short
// timeout falls back to whatever we have, so the completion never hangs.
function whenCache(get, request, waiters, timeoutMs = 1500) {
  request();
  if (get().length) return get();              // warm → synchronous (snappy, as before)
  return new Promise((resolve) => {            // cold → wait for `*Available`
    let done = false;
    const finish = () => { if (done) return; done = true; resolve(get()); };
    waiters.push(finish);
    setTimeout(finish, timeoutMs);
  });
}

function flushWaiters(waiters) {               // a `*Available` arrived → wake the menu
  waiters.splice(0).forEach((fn) => fn());
}

// A completion source may answer synchronously or with a Promise — build either way.
function resolveMenu(data, build) {
  return data instanceof Promise ? data.then(build) : build(data);
}

// A single CM6 completion source driving the whole cascade via `pendingRec` state:
//   /rec → recordings → (existing files + Export-now) → [fresh files] → insert.
function slashSource(context) {
  // Stage 2 — a recording was picked. Clearing pendingRec up front keeps it transient.
  if (pendingRec) {
    const { id, mode } = pendingRec;
    pendingRec = null;
    if (mode === "export") {                   // awaited a fresh export → pick a file
      return waitMap(exportResults, exportWaiters, id).then((files) => {
        if (!files || !files.length) return null;
        return { from: context.pos, filter: false, options: files.map(fileOption) };
      });
    }
    // mode "list" — already-exported files, plus an Export-now option
    return waitMap(existingResults, existingWaiters, id).then((files) => {
      const options = (files || []).map(fileOption);
      options.push({
        label: "⟳ Export now", detail: "render fresh", type: "keyword",
        apply: (v) => {
          pendingRec = { id, mode: "export" };
          exportResults.delete(id);            // force a fresh await
          if (bridge) bridge.requestRecordingExport(id);
          startCompletion(v);                  // → stage 2 (export)
        },
      });
      return { from: context.pos, filter: false, options };
    });
  }
  // Stage 1 — a slash command: `/rec` (recordings) or `/proc` (processor source).
  const w = context.matchBefore(/\/(\w*)/);
  if (!w || (w.from === w.to && !context.explicit)) return null;
  const cmd = w.text.slice(1).toLowerCase();
  if (cmd === "rec") {
    return resolveMenu(
      whenCache(() => recordingsCache,
                () => { if (bridge) bridge.requestRecordings(); },
                recordingsWaiters),
      (recs) => !recs.length ? null : {
        from: w.from, filter: false,
        options: recs.map((rec) => ({
          label: "rec: " + rec.label, detail: spanLabel(rec), type: "function",
          apply: (v, c, from, to) => {
            v.dispatch({ changes: { from, to, insert: "" } });   // drop the `/rec`
            pendingRec = { id: rec.id, mode: "list" };
            existingResults.delete(rec.id);                       // re-scan fresh
            if (bridge) bridge.requestRecordingExports(rec.id);   // list existing exports
            startCompletion(v);                                    // → stage 2 (list)
          },
        })),
      });
  }
  if (cmd === "proc") {
    return resolveMenu(
      whenCache(() => processorsCache,
                () => { if (bridge) bridge.requestProcessors(); },
                processorsWaiters),
      (procs) => !procs.length ? null : {
        from: w.from, filter: false,
        options: procs.map((proc) => ({
          label: "proc: " + proc.label, detail: "source", type: "function",
          apply: (v, c, from, to) => {
            v.dispatch({ changes: { from, to, insert: "" } });   // drop the `/proc`
            awaitingProcInsert = true;
            if (bridge) bridge.requestProcessorSource(proc.kind);  // inserted on arrival
          },
        })),
      });
  }
  if (cmd === "cam") {
    // Two groups: take a NEW photo from a live camera, or insert an EXISTING
    // project photo/clip. Await both caches; show whichever have entries.
    const cams = whenCache(() => camerasCache,
                           () => { if (bridge) bridge.requestCameras(); },
                           camerasWaiters);
    const media = whenCache(() => mediaCache,
                            () => { if (bridge) bridge.requestMedia(); },
                            mediaWaiters);
    return Promise.all([Promise.resolve(cams), Promise.resolve(media)]).then(
      ([camList, mediaList]) => {
        const options = camList.map((cam) => ({
          label: "cam: " + cam.label, detail: "take photo", type: "function",
          apply: (v, c, from, to) => {
            v.dispatch({ changes: { from, to, insert: "" } });   // drop the `/cam`
            awaitingCamShot = true;
            if (bridge) bridge.requestCameraShot(cam.key);        // inserted on arrival
          },
        }));
        mediaList.forEach((m) => options.push(mediaOption(m)));
        return options.length ? { from: w.from, filter: false, options } : null;
      });
  }
  if (cmd === "dev") {
    return {
      from: w.from, filter: false,
      options: [{
        label: "dev: Instruments used", detail: "lab-journal table", type: "function",
        apply: (v, c, from, to) => {
          v.dispatch({ changes: { from, to, insert: "" } });   // drop the `/dev`
          awaitingDevTable = true;
          if (bridge) bridge.requestDeviceTable();              // inserted on arrival
        },
      }],
    };
  }
  if (cmd === "meta") {
    return {
      from: w.from, filter: false,
      options: [{
        label: "meta: Report header", detail: "front matter", type: "function",
        apply: (v, c, from, to) => {
          v.dispatch({ changes: { from, to, insert: "" } });   // drop the `/meta`
          awaitingMeta = true;
          if (bridge) bridge.requestRunMeta();                 // inserted on arrival
        },
      }],
    };
  }
  return null;
}

// Insert a Markdown block the app built (the curated devices, the run header, …).
function insertMarkdownBlock(md) {
  if (!editor || !md) return;
  const block = "\n\n" + md.replace(/\s+$/, "") + "\n";
  const at = editor.state.selection.main.head;
  editor.dispatch({ changes: { from: at, insert: block },
                    selection: { anchor: at + block.length } });
}

// Insert a processor's source as a fenced code block (open science — cite the
// algorithm), plus a link to its white paper when the extension ships one.
function insertProcessorSource(kind, src, paperRel) {
  if (!editor || !src) return;
  const proc = processorsCache.find((p) => p.kind === kind);
  const label = (proc && proc.label) || kind;
  const cite = paperRel ? ` ([white paper](${paperRel}))` : "";
  const block = `\n\n*${label} — processor source${cite}:*\n\n\`\`\`python\n`
    + src.replace(/\s+$/, "") + "\n```\n";
  const at = editor.state.selection.main.head;
  editor.dispatch({ changes: { from: at, insert: block },
                    selection: { anchor: at + block.length } });
}

function editorExtensions() {
  const onChange = EditorView.updateListener.of((u) => {
    if (!u.docChanged) return;
    renderPreview();
    if (collabActive) { status("collaborating"); scheduleMaterialise(); }
    else { status("editing…"); scheduleSave(); }
  });
  return [basicSetup, markdown({ codeLanguages: languages }), oneDark,
          markdownLanguage.data.of({ autocomplete: slashSource }),  // /rec macro
          collabCompartment.of([]), onChange];
}

function makeEditor(initial) {
  editor = new EditorView({ doc: initial, extensions: editorExtensions(),
                            parent: $("editor") });
}

// A fresh editor state (a new undo history) for a text that is NOT an edit of what
// the editor held: an undo could otherwise bring that text back, and the autosave
// would write it into this file. No update listener runs: the caller re-renders.
function resetEditor(t) {
  if (!editor) { makeEditor(t); return; }
  editor.setState(EditorState.create({ doc: t, extensions: editorExtensions() }));
}

// A document arrived from Qt: the initial load, ANOTHER document (a doc or project
// switch: a new key), or an EXTERNAL edit of this one (file-watch: the same key).
function onIncoming(key, incoming) {
  if (key === docKey) { onFile(incoming); return; }
  // What belongs to the old doc lands in ITS file first: a live session's final
  // text (Qt stops the session before it switches) or edits still waiting on the
  // autosave debounce. Both saves name the old key. Then the new doc replaces the
  // editor outright, so neither a save nor an undo can carry the old text into
  // the new doc.
  if (collabActive) leaveCollab(); else saveNow();
  docKey = key;
  lastSynced = incoming;
  unsaved = false;
  showReload(false);
  resetEditor(incoming);
  renderPreview();
}

// -- collaboration --------------------------------------------------------
// Send a compaction (the full doc state) if there were updates since the last one
// and 30 s have passed or 200 updates accumulated; `force` skips those thresholds.
function maybeCompact(force) {
  if (!collabActive || !collabReady || !ydoc || !bridge) return false;
  if (updatesSinceCompact === 0) return false;
  if (!force && updatesSinceCompact < COMPACT_AFTER_UPDATES
      && Date.now() - lastCompactAt < COMPACT_AFTER_MS) return false;
  updatesSinceCompact = 0;
  lastCompactAt = Date.now();
  bridge.collabSendUpdate(b64encode(Y.encodeStateAsUpdate(ydoc)), true);
  return true;
}

function scheduleMaterialise() {
  clearTimeout(matTimer);
  matTimer = setTimeout(() => {
    if (!collabActive || !collabReady || !bridge) return;
    const t = text();
    save(t);                          // local .md — file-as-truth on this client
    bridge.collabSendSnapshot(t);     // server .md — the hub honours only the leader's
  }, 800);
}

// Joined a room that has a text already: what the room had is no edit made here. Our file
// may hold what the room does not know, as others worked on it without a session, so the
// first save is made from the room's text as it was before the first change made here.
function readRoom() {
  if (joining && collabReady && roomText === null) roomText = ydoc.getText("md").toString();
}

function enterCollab(shouldSeed, seedText, actor) {
  if (collabActive) {
    // A re-join (the hub sends a DocSeed on every join, so after each reconnect):
    // keep the live session and push the FULL state. As the baseline if the hub
    // picked this view to seed (a restarted hub with no baseline, which would
    // otherwise take our next keystroke for one), else as a healing update that
    // carries every edit made while offline (idempotent in Yjs).
    // A view picked to seed while it still awaits its initial state (the hub
    // re-designated it after the seeder left the room cold, or a restarted hub has
    // no baseline blob) has no document yet: seed it first, like a fresh seeder
    // (this view's local text over the server's; lastSynced, as the editor was
    // cleared on entry and nothing materialised since), so the baseline it pushes is the
    // document and not an empty Yjs update. That seed goes up only inside the full
    // state below ("reseed" origin: the update handler does not send it again).
    // A doc with no Yjs history at all (an empty .md and an empty seed text, or a
    // waiting view that received nothing yet) pushes NOTHING: its state would be
    // the empty update b'\x00\x00', which the hub would persist as the baseline (and
    // count the room seeded for good) or log as an incremental (blocking cold
    // re-seeding and eviction). An empty seeder thus stays the hub's pending seeder,
    // like a fresh seeder whose empty seed emits nothing; its first edit is the
    // baseline.
    // The relay drops what was queued offline, so also re-materialise: a dropped
    // .md snapshot is re-sent (the hub honours only the leader's).
    if (shouldSeed && !collabReady && ydoc) {
      const ytext = ydoc.getText("md");
      joining = false;
      if (ytext.length === 0)
        ydoc.transact(() => ytext.insert(0, lastSynced || seedText || ""), "reseed");
      collabReady = true;
    }
    if (ydoc && bridge && ydoc.store.clients.size > 0)
      bridge.collabSendUpdate(b64encode(Y.encodeStateAsUpdate(ydoc)), !!shouldSeed);
    scheduleMaterialise();
    return;
  }
  actorName = actor || "editor";
  // Edits still waiting on the solo autosave land in this doc's file NOW (its key),
  // before the editor is cleared below: so the file and lastSynced hold them, and
  // leaving before the room's state arrives puts them back, not an empty text.
  saveNow();
  // The seeder establishes the shared doc. Prefer THIS view's current text (the
  // local .md the user is looking at) over the server's — on the FIRST ever
  // collaboration the server file is empty, and seeding from it would wipe the
  // local content. The server text is only a fallback (an empty local view).
  const localText = text();
  ydoc = new Y.Doc();
  const ytext = ydoc.getText("md");
  ydoc.on("update", (u, origin) => {
    updatesSinceCompact++;                             // local AND remote → checkpoint
    if (origin === "reseed") return;                   // sent as the full state instead
    if (origin !== "remote" && bridge)
      bridge.collabSendUpdate(b64encode(u), false);   // local edit → up
    else if (origin === "remote")
      collabReady = true;                              // got state from a peer
    // Render + materialise are driven by the editor's updateListener (onChange),
    // which fires AFTER y-codemirror reflects this change into the editor — so it
    // reads FRESH text. Rendering here would read the editor before that sync.
  });
  ydoc.on("beforeTransaction", (tr) => { if (tr.local) readRoom(); });
  awareness = new Awareness(ydoc);
  awareness.setLocalStateField("user", { name: actorName, color: colorFor(actorName) });
  awareness.on("update", ({ added, updated, removed }) => {
    if (!bridge) return;
    const changed = added.concat(updated, removed);
    bridge.collabSendAwareness(
      b64encode(encodeAwarenessUpdate(awareness, changed)));
  });

  if (!editor) makeEditor("");
  collabActive = true;
  collabReady = shouldSeed;                      // seeder has state now; others await it
  joining = !shouldSeed;
  roomText = null;
  updatesSinceCompact = 0;
  lastCompactAt = Date.now();
  compactTimer = setInterval(() => maybeCompact(false), 5000);
  // Clear the editor so it matches the EMPTY ytext before binding — otherwise
  // y-codemirror could push this view's stale file text into the shared doc
  // (the duplication trap). The seeder then fills the doc from the file text.
  editor.dispatch({ changes: { from: 0, to: editor.state.doc.length, insert: "" } });
  editor.dispatch({ effects: collabCompartment.reconfigure(yCollab(ytext, awareness)) });
  if (shouldSeed)
    ydoc.transact(() => ytext.insert(0, localText || seedText || ""), "seed");
  if (mode === "read") setMode("split");         // surface the collaboration
  status("collaborating");
}

function leaveCollab() {
  if (!collabActive) return;
  // A view that never got the room's state holds no document (the editor was
  // cleared on entry): saving its text would wipe the file. It goes back to the
  // text it had (the file's, as last synced) and saves nothing.
  const hadState = collabReady;
  if (hadState) save(text());            // land the final text in its own .md
  joining = false;
  editor.dispatch({ effects: collabCompartment.reconfigure([]) });
  if (awareness) awareness.destroy();
  if (ydoc) ydoc.destroy();
  ydoc = null;
  awareness = null;
  collabActive = false;
  collabReady = false;
  clearTimeout(matTimer);
  clearInterval(compactTimer);
  compactTimer = null;
  updatesSinceCompact = 0;
  if (!hadState) { resetEditor(lastSynced); renderPreview(); }   // nothing to save
  renderPresence([]);
  showReload(false);
  status("");
}

function showReload(on) {
  const b = $("reload");
  if (b) b.hidden = !on;
}

// Explicit "↻ Reload from disk": what the file has more goes into the LIVE doc (one Yjs
// transaction, broadcast to peers). The save says what that is, as of this very moment:
// if somebody typed on until its answer came, it is asked again.
function reloadFromDisk() {
  if (!collabActive || !collabReady) return;
  const t = text();
  save(t, (now) => {
    if (!collabActive) return;
    if (text() !== t) { reloadFromDisk(); return; }
    applyTextToYText(ydoc.getText("md"), now);
    showReload(false);
    status("collaborating");
  });
}

// What makes `b` of `a`: [{from, to, insert}], the positions in `a`. Many small changes, not
// one large one, so that the cursors, the undo history and what others type at the moment
// stay where they are when lines come in above AND below. By lines: those that are in both
// texts only once hold the rest in place.
function changesBetween(a, b) {
  const lines = (s) => s.match(/[^\n]*\n|[^\n]+$/g) || [];
  const A = lines(a), B = lines(b), at = [0], out = [];
  for (const line of A) at.push(at[at.length - 1] + line.length);
  const between = (a0, a1, b0, b1) => {
    while (a0 < a1 && b0 < b1 && A[a0] === B[b0]) { a0++; b0++; }
    while (a0 < a1 && b0 < b1 && A[a1 - 1] === B[b1 - 1]) { a1--; b1--; }
    if (a0 === a1 && b0 === b1) return;
    const pins = commonOnce(A, a0, a1, B, b0, b1);
    for (const [i, j] of pins) { between(a0, i, b0, j); a0 = i + 1; b0 = j + 1; }
    if (pins.length) { between(a0, a1, b0, b1); return; }
    const old = a.slice(at[a0], at[a1]), now = B.slice(b0, b1).join("");
    let s = 0, e = 0;                           // within the lines: only what differs
    const most = Math.min(old.length, now.length);
    while (s < most && old[s] === now[s]) s++;
    if (s && /[\ud800-\udbff]/.test(old[s - 1])) s--;           // (never half an emoji)
    while (e < most - s && old[old.length - 1 - e] === now[now.length - 1 - e]) e++;
    if (e && /[\udc00-\udfff]/.test(old[old.length - e])) e--;
    out.push({ from: at[a0] + s, to: at[a1] - e, insert: now.slice(s, now.length - e) });
  };
  between(0, A.length, 0, B.length);
  return out;
}

// [[place in A, place in B]] of lines that are in both parts exactly once, as many as stand
// in the same order in both.
function commonOnce(A, a0, a1, B, b0, b1) {
  const seen = new Map();                       // line → [times in A, where, times in B, where]
  for (let i = a0; i < a1; i++) {
    const w = seen.get(A[i]);
    if (w) w[0]++; else seen.set(A[i], [1, i, 0, 0]);
  }
  for (let j = b0; j < b1; j++) {
    const w = seen.get(B[j]);
    if (w) { w[2]++; w[3] = j; }
  }
  const ends = [];                              // ends[n]: the best chain of n + 1 so far
  for (const [inA, i, inB, j] of seen.values()) {
    if (inA !== 1 || inB !== 1) continue;
    let lo = 0, hi = ends.length;
    while (lo < hi) { const m = (lo + hi) >> 1; if (ends[m].j < j) lo = m + 1; else hi = m; }
    ends[lo] = { i, j, before: ends[lo - 1] };
  }
  const chain = [];
  for (let x = ends[ends.length - 1]; x; x = x.before) chain.push([x.i, x.j]);
  return chain.reverse();
}

function applyTextToYText(ytext, newText) {
  const changes = changesBetween(ytext.toString(), newText);
  if (!changes.length) return;
  ytext.doc.transact(() => {
    for (const c of changes.reverse()) {        // from the end: the places before it stay true
      if (c.to > c.from) ytext.delete(c.from, c.to - c.from);
      if (c.insert) ytext.insert(c.from, c.insert);
    }
  }, "reload");
}

// -- procedure report blocks (DESIGN §18.4 "The doc write") -----------------
// A procedure run upserts its block INSIDE an open editor instead of writing the
// file under it: Qt asks for the current text, upserts its block, and hands the
// result back here. Collaborating, it lands as one minimal-diff Yjs transaction (so
// it rides the CRDT to every peer); solo, as one editor change saved at once (so the
// editor's next autosave cannot overwrite it). Both return the text that results.
// `byOthers`: it came from the file. Then an undo passes over it: Ctrl+Z takes back what was
// typed here, not a colleague's lines, which the next save would take out of the file.
function applyTextToEditor(newText, byOthers = false) {
  if (!editor) { makeEditor(newText); return; }
  const changes = changesBetween(editor.state.doc.toString(), newText);
  if (!changes.length) return;
  editor.dispatch({ changes,
                    annotations: Transaction.addToHistory.of(!byOthers) });
}

// A collaborating view that has not received the room's state yet holds an EMPTY
// Y.Doc: reading it would hand Python "" and writing into it would merge a second
// copy of the document into the shared CRDT. Both calls answer this sentinel then,
// and applyText leaves the ytext untouched; the doc write service asks again later.
// So they do when Qt names a doc (`key`) the editor does not hold (yet): Qt moved to
// another doc and the editor has not received it, so its text is the old doc's.
const NOT_READY = { notReady: true };

function collabNotReady() {
  return collabActive && (!collabReady || !ydoc);
}

function otherDoc(key) {
  return key !== undefined && key !== docKey;
}

function currentText(key) {
  if (collabNotReady() || otherDoc(key)) return NOT_READY;
  if (collabActive) return ydoc.getText("md").toString();
  return text();
}

function applyText(newText, key) {
  if (collabNotReady() || otherDoc(key)) return NOT_READY;
  if (collabActive) {
    applyTextToYText(ydoc.getText("md"), newText);   // broadcast like any local edit
    return currentText(key);
  }
  applyTextToEditor(newText);
  renderPreview();
  saveNow();                                        // the editor's own save, now
  return currentText(key);
}

// The window closes, or the app: what waits for a pause in the typing is saved now. Returns
// how many saves this page has sent, so that Qt can wait until it has had them all.
function finish() {
  if (collabActive) leaveCollab(); else saveNow();
  return saves;
}

window.__ferrodac = { currentText, applyText, finish };

function setMode(m) {
  mode = m;
  document.body.dataset.mode = m;               // CSS shows/hides the panes
  for (const b of document.querySelectorAll("#toolbar [data-mode]"))
    b.classList.toggle("active", b.dataset.mode === m);
  if (m !== "read" && editor) editor.focus();
}

// Editor slash commands — shown by the ⓘ button (extend as more land).
const SLASH_HELP = [
  { cmd: "/rec", title: "Insert a recording's exports",
    desc: "Pick a recording → its already-exported plots / CSV (or “⟳ Export now”) → "
        + "inserts the image (or a link) with a path relative to the doc." },
  { cmd: "/proc", title: "Insert a processor's source",
    desc: "Pick a processor in use → drops its source as a python code block, plus a "
        + "white-paper link if the (plugin) processor ships one." },
  { cmd: "/dev", title: "Insert an instruments table",
    desc: "Drops a lab-journal table of the devices behind your curated sources — "
        + "manufacturer, model, serial, firmware, calibration and asset tag." },
  { cmd: "/cam", title: "Insert a camera photo — new or existing",
    desc: "Pick a camera to take a snapshot NOW (lossless, into the project's "
        + "media/, with a 📷 tag on the timeline), OR pick an existing project "
        + "photo/clip to embed — all with paths relative to the doc." },
  { cmd: "/meta", title: "Insert a report header",
    desc: "Drops a front-matter block — experiment, date(s), experimenter(s), "
        + "sample, instruments, recordings and the ferroDAC version." },
];

function buildMacroHelp() {
  const pop = $("macrohelp");
  if (!pop) return;
  pop.innerHTML =
    "<div class='mh-head'>Editor slash commands — type <code>/</code> where you want to "
    + "insert:</div>"
    + SLASH_HELP.map((c) =>
        `<div class='mh-row'><code class='mh-cmd'>${c.cmd}</code>`
        + `<div><b>${c.title}</b><br><span class='mh-desc'>${c.desc}</span></div></div>`)
      .join("");
}

function wireToolbar() {
  for (const b of document.querySelectorAll("#toolbar [data-mode]"))
    b.addEventListener("click", () => setMode(b.dataset.mode));
  const rb = $("reload");
  if (rb) rb.addEventListener("click", reloadFromDisk);
  const pb = $("savepdf");
  if (pb) pb.addEventListener("click", () => {
    renderPreview();                          // make sure the preview is current
    if (bridge) bridge.requestPdf();          // Qt picks a path + prints (status back)
    else status("PDF needs the app");
  });
  const hb = $("macrohelp-btn");
  if (hb) {
    buildMacroHelp();
    hb.addEventListener("click", () => {
      const pop = $("macrohelp");
      if (pop) pop.hidden = !pop.hidden;
    });
    document.addEventListener("click", (e) => {      // click away to dismiss
      const pop = $("macrohelp");
      if (pop && !pop.hidden && e.target !== hb && !pop.contains(e.target))
        pop.hidden = true;
    });
  }
}

// Standalone (no Qt host) → a sample so the bundle is testable on its own.
const SAMPLE = "# ferroDAC docs\n\nEdit me — autosaves to the file.\n\n$$E = mc^2$$\n";

function connect() {
  wireToolbar();
  const docEl = $("doc");
  docEl.addEventListener("click", onDocLinkClick);
  docEl.addEventListener("auxclick", onDocLinkClick);
  setMode("read");
  if (!window.qt || !window.qt.webChannelTransport || typeof QWebChannel === "undefined") {
    onIncoming("", SAMPLE);                     // dev / standalone fallback
    return;
  }
  // eslint-disable-next-line no-undef
  new QWebChannel(qt.webChannelTransport, (channel) => {
    bridge = channel.objects.bridge;
    bridge.docContext.connect((dir) => { docDir = dir || ""; renderPreview(); });
    bridge.assetsChanged.connect(reloadLocalImages);
    bridge.docChanged.connect(onIncoming);
    bridge.recordingsAvailable.connect((j) => {
      try { recordingsCache = JSON.parse(j) || []; } catch (e) { recordingsCache = []; }
      flushWaiters(recordingsWaiters);          // wake a cold-cache /rec menu
    });
    bridge.recordingExports.connect((recId, j) => {        // already-exported files
      let files = []; try { files = JSON.parse(j) || []; } catch (e) { /* none */ }
      resolveMap(existingResults, existingWaiters, recId, files);
    });
    bridge.recordingExported.connect((recId, j) => {       // a fresh export-now
      let files = []; try { files = JSON.parse(j) || []; } catch (e) { /* none */ }
      existingResults.set(recId, files);                  // it now "exists" too
      resolveMap(exportResults, exportWaiters, recId, files);
    });
    bridge.processorsAvailable.connect((j) => {
      try { processorsCache = JSON.parse(j) || []; } catch (e) { processorsCache = []; }
      flushWaiters(processorsWaiters);          // wake a cold-cache /proc menu
    });
    bridge.camerasAvailable.connect((j) => {
      try { camerasCache = JSON.parse(j) || []; } catch (e) { camerasCache = []; }
      flushWaiters(camerasWaiters);             // wake a cold-cache /cam menu
    });
    bridge.mediaAvailable.connect((j) => {      // existing photos/clips for /cam
      try { mediaCache = JSON.parse(j) || []; } catch (e) { mediaCache = []; }
      flushWaiters(mediaWaiters);
    });
    bridge.camShot.connect((j) => {            // picked /cam → the snapshot landed
      if (!awaitingCamShot) return;
      awaitingCamShot = false;
      let res = {};
      try { res = JSON.parse(j) || {}; } catch (e) { /* fall through */ }
      if (res.error) { status("📷 " + res.error); return; }
      insertMarkdownBlock(`![${res.name}](${res.relpath})`);
    });
    bridge.processorSource.connect((kind, src, paperRel) => {  // picked /proc → insert
      if (!awaitingProcInsert) return;
      awaitingProcInsert = false;
      insertProcessorSource(kind, src, paperRel);
    });
    bridge.deviceTable.connect((md) => {                   // picked /dev → insert
      if (!awaitingDevTable) return;
      awaitingDevTable = false;
      insertMarkdownBlock(md);
    });
    bridge.runMeta.connect((md) => {                       // picked /meta → insert
      if (!awaitingMeta) return;
      awaitingMeta = false;
      insertMarkdownBlock(md);
    });
    bridge.pdfExported.connect((msg) => status(msg));      // save-PDF result
    bridge.linkStatus.connect((msg) => status(msg));       // what a clicked link did
    bridge.collabSeed.connect(enterCollab);
    bridge.collabUpdate.connect((b64) => {
      if (ydoc) Y.applyUpdate(ydoc, b64decode(b64), "remote");
    });
    bridge.collabAwareness.connect((b64) => {
      if (awareness) applyAwarenessUpdate(awareness, b64decode(b64), "remote");
    });
    bridge.collabPresence.connect((actorsJson) => {
      let actors = [];
      try { actors = JSON.parse(actorsJson); } catch (e) { /* ignore */ }
      renderPresence(actors);
      const n = actors.length;
      status(`collaborating · ${n} editor${n === 1 ? "" : "s"}`);
    });
    bridge.collabStopped.connect(leaveCollab);
    bridge.collabRequestState.connect(() => {
      // a new LOCAL view (e.g. a popped-out window) needs the current doc — dump our
      // full Yjs state so it converges (it started empty).
      if (ydoc && bridge)
        bridge.collabSendUpdate(b64encode(Y.encodeStateAsUpdate(ydoc)), false);
    });
    bridge.ready();
  });
}

// Headless test/diagnostic hook (harmless in production): drive a local edit and
// read the rendered output without reaching into the IIFE scope.
window.__doc = {
  insert: (s) => editor && editor.dispatch(
    { changes: { from: editor.state.doc.length, insert: s } }),
  html: () => $("doc").innerHTML,
  text,
  postProcess,                                  // the image/link fix-up, on any HTML
  changesBetween,
  cursor: (at) => {                             // put it somewhere, or ask where it is
    if (at !== undefined) editor.dispatch({ selection: { anchor: at } });
    return editor.state.selection.main.head;
  },
  type: (s) => editor.dispatch(editor.state.replaceSelection(s)),
  // send the periodic compaction NOW (skips the 30 s / 200-update thresholds)
  compactNow: () => maybeCompact(true),
  // /rec macro test hooks
  recordings: () => recordingsCache,
  startCompletion: () => editor && startCompletion(editor),
  // simulate a just-reloaded page (caches reset) to exercise the cold-cache path
  _coldCaches: () => { recordingsCache = []; processorsCache = []; },
  // run the real completion source for "/<cmd>" at the doc end → option labels
  // (awaits the async cold-cache fetch, like CM6 does). For macro-menu regressions.
  slashOptions: (cmd) => {
    if (!editor) return Promise.resolve([]);
    const L = editor.state.doc.length;
    const ins = "\n\n/" + cmd;
    editor.dispatch({ changes: { from: L, insert: ins },
                      selection: { anchor: L + ins.length } });
    const pos = editor.state.selection.main.head;
    const ctx = {                                 // a minimal CompletionContext
      pos, explicit: true, state: editor.state,
      matchBefore: (re) => {
        const line = editor.state.doc.lineAt(pos);
        const text = line.text.slice(0, pos - line.from);
        const m = text.match(new RegExp(re.source + "$"));
        return m ? { from: pos - m[0].length, to: pos, text: m[0] } : null;
      },
    };
    return Promise.resolve(slashSource(ctx))
      .then((res) => (res && res.options) ? res.options.map((o) => o.label) : []);
  },
  // type `/rec` at the end with the cursor right after it, then open the menu
  openRecMenu: () => {
    if (!editor) return;
    const L = editor.state.doc.length;
    editor.dispatch({ changes: { from: L, insert: "\n\n/rec" },
                      selection: { anchor: L + 6 } });
    startCompletion(editor);
  },
  // /proc test hooks
  processors: () => processorsCache,
  insertProcessorSource: (kind) => {            // pick a processor → fetch + insert source
    awaitingProcInsert = true;
    if (bridge) bridge.requestProcessorSource(kind);
  },
  // /dev test hook: request the instruments table → inserted on arrival
  insertDeviceTable: () => {
    awaitingDevTable = true;
    if (bridge) bridge.requestDeviceTable();
  },
  // /meta test hook: request the report header → inserted on arrival
  insertMeta: () => {
    awaitingMeta = true;
    if (bridge) bridge.requestRunMeta();
  },
  // compute the stage-2 (list) menu for a recording → result in __doc._lastLabels
  stage2Labels: (recId) => {
    window.__doc._lastLabels = null;
    existingResults.delete(recId);
    if (bridge) bridge.requestRecordingExports(recId);
    waitMap(existingResults, existingWaiters, recId).then((files) => {
      const labels = (files || []).map((f) => f.name);
      labels.push("⟳ Export now");
      window.__doc._lastLabels = labels;
    });
  },
  // drive a fresh export→insert flow for a recording (without the dropdown UI)
  insertFirstPlot: async (recId) => {
    if (bridge) bridge.requestRecordingExport(recId);
    const files = await waitMap(exportResults, exportWaiters, recId);
    const f = files.find((x) => x.kind === "plot") || files[0];
    if (!f || !editor) return null;
    editor.dispatch(
      { changes: { from: editor.state.doc.length, insert: "\n\n" + refMarkdown(f) } });
    return f.relpath;
  },
};

window.addEventListener("DOMContentLoaded", connect);
