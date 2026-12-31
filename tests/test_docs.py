"""In-app document view (ferrodac.ui.docs) — the QtWebEngine markdown/LaTeX renderer.

Spins a real QWebEngine, so it's importorskip-guarded (skips where WebEngine isn't
installed) and marked `ui` (the lightweight CI gate skips Qt).
"""

import json
import os
import tempfile
import threading
import time

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("qtpy.QtWebEngineWidgets")


def _wait_html(qapp, webview, needle, timeout=30.0):
    """Pump the event loop until the rendered #doc HTML contains `needle`."""
    out = {"html": ""}
    end = time.time() + timeout
    while time.time() < end:
        webview.page().runJavaScript(
            "var d=document.getElementById('doc'); d?d.innerHTML:''",
            lambda h: out.__setitem__("html", h or ""))
        for _ in range(20):
            qapp.processEvents()
            time.sleep(0.02)
        if needle in out["html"]:
            return out["html"]
    return out["html"]


@pytest.mark.ui
def test_docview_centers_display_math(qapp):
    """A standalone `$$ … $$` line renders as CENTERED display math (katex-display),
    matching Obsidian/GitHub/MathJax — not left-aligned inline."""
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    p = os.path.join(d, "README.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("intro\n\n$$\\frac{\\sigma}{\\pi}$$\n")
    dv = DocView()
    dv.resize(560, 360)
    try:
        dv.open(p)
        html = _wait_html(qapp, dv.view, "katex-display")
        assert "katex-display" in html, "$$…$$ did not render as centered display math"
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_docview_edit_mode_mounts_and_saves(qapp):
    """Switching to Edit mounts the CodeMirror editor; the editor's autosave path
    writes the .md (file stays truth)."""
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    p = os.path.join(d, "README.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("# original\n")
    dv = DocView()
    dv.resize(720, 420)
    try:
        dv.open(p)
        _wait_html(qapp, dv.view, "original")          # rendered in Read mode
        dv.view.page().runJavaScript(
            "document.querySelector('#toolbar [data-mode=edit]').click()")
        got = {"v": ""}
        end = time.time() + 15
        while time.time() < end:
            dv.view.page().runJavaScript(
                "document.querySelector('.cm-editor') ? 'yes' : 'no'",
                lambda r: got.__setitem__("v", r))
            for _ in range(10):
                qapp.processEvents()
                time.sleep(0.02)
            if got["v"] == "yes":
                break
        assert got["v"] == "yes", "CodeMirror did not mount in Edit mode"
        # the editor autosaves via bridge.save (naming its doc) → the file is written
        dv.bridge.save(dv.path, "# original\n", "# edited in app\n\n$$x^2$$\n")
        for _ in range(10):
            qapp.processEvents()
            time.sleep(0.02)
        with open(p, encoding="utf-8") as fh:
            assert fh.read() == "# edited in app\n\n$$x^2$$\n"
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_doc_panel_registered_opens_and_persists(qapp):
    """The Document panel is in the Add-menu registry, carries no data route, opens
    a file, and round-trips its path through save/restore state."""
    from ferrodac.ui.panels import PANEL_TYPES, DocPanel
    assert PANEL_TYPES.get("doc", (None, None))[1] is DocPanel
    assert DocPanel.routable is False            # no patch-bay port
    d = tempfile.mkdtemp()
    p = os.path.join(d, "notes.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("# notes\n")
    panel = DocPanel()
    panel.resize(600, 400)
    other = DocPanel()
    try:
        panel.open(p)
        assert panel.state() == {"path": p}
        assert panel.state() != other.state()    # the other is still empty
        other.set_state({"path": p})             # restore from a saved layout
        assert other.state() == {"path": p}
    finally:
        panel.deleteLater()
        other.deleteLater()


def _pump(qapp, pred, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        qapp.processEvents()
        time.sleep(0.02)
    return False


def _js(qapp, webview, expr, timeout=5.0):
    """Evaluate a JS expression in the page and return the latest result."""
    out = {"v": None}
    end = time.time() + timeout
    while time.time() < end:
        webview.page().runJavaScript(expr, lambda r: out.__setitem__("v", r))
        for _ in range(10):
            qapp.processEvents()
            time.sleep(0.02)
        if out["v"] is not None:
            return out["v"]
    return out["v"]


@pytest.mark.ui
def test_mermaid_renders_to_svg(qapp):
    """A ```mermaid fence renders to an inline SVG figure (not a raw code block)."""
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    p = os.path.join(d, "M.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("# diagram\n\n```mermaid\ngraph TD; A-->B; B-->C\n```\n")
    dv = DocView()
    dv.resize(720, 520)
    try:
        dv.open(p)
        html = _wait_html(qapp, dv.view, "mermaid-figure", timeout=30)
        assert "mermaid-figure" in html, "mermaid fence was not rendered"
        assert "<svg" in html, "mermaid produced no SVG"
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_preview_preserves_scroll_on_rerender(qapp):
    """Typing re-renders the preview WITHOUT yanking it back to the top (replacing
    #doc's innerHTML resets scroll; we restore it)."""
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    p = os.path.join(d, "L.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("# top\n\n" + "\n\n".join(
            f"para {i} lorem ipsum dolor sit amet" for i in range(60)) + "\n")
    dv = DocView()
    dv.resize(700, 400)
    try:
        dv.open(p)
        _wait_html(qapp, dv.view, "para 59")
        dv.view.page().runJavaScript(
            "document.body.dataset.mode='split';"
            "document.getElementById('doc').scrollTop=800")
        assert _pump(qapp, lambda: (_js(
            qapp, dv.view, "document.getElementById('doc').scrollTop") or 0) >= 800)
        dv.view.page().runJavaScript("window.__doc.insert(' X')")   # edit → re-render
        _pump(qapp, lambda: False, 0.6)                             # let the async render run
        final = _js(qapp, dv.view, "document.getElementById('doc').scrollTop") or 0
        assert final > 100, f"preview jumped to the top on re-render (scrollTop={final})"
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_local_image_resolves_to_file_url(qapp):
    """A relative ![](pic.png) renders with an absolute file:// src under the doc's
    folder — the preview is served from dist/, so relative srcs would otherwise miss."""
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    with open(os.path.join(d, "pic.png"), "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n")                # bytes don't matter; we check the src
    p = os.path.join(d, "R.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("# d\n\n![a plot](pic.png)\n")
    dv = DocView()
    dv.resize(640, 420)
    try:
        dv.open(p)
        html = _wait_html(qapp, dv.view, "<img")
        assert "file://" in html and "pic.png" in html, html[:300]
        assert 'src="pic.png"' not in html, "relative src was not rewritten"
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_macro_bridge_recordings_and_export(qapp):
    """The /rec bridge protocol: requestRecordings → recordingsAvailable; an export
    request → recordingExported with file paths RELATIVE to the open doc."""
    import json
    from ferrodac.ui.docs import DocServices, DocView
    d = tempfile.mkdtemp()
    doc = os.path.join(d, "R.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# d\n")
    run = os.path.join(d, "reports", "run1", "plots")
    os.makedirs(run, exist_ok=True)
    png = os.path.join(run, "chart-1.png")
    with open(png, "wb") as fh:
        fh.write(b"\x89PNG\r\n")
    recs = [{"id": "rec1", "label": "Bakeout", "t0": 1.0, "t1": 2.0}]
    exp = [{"name": "Pressure", "abspath": png, "kind": "plot"}]
    dv = DocView(DocServices(list_recordings=lambda: recs,
                 export_recording=lambda rid, done: done(exp if rid == "rec1" else []),
                 list_recording_exports=lambda rid: exp if rid == "rec1" else []))
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")                 # page loaded + rendered
        got = []
        dv.bridge.recordingsAvailable.connect(lambda j: got.append(j))
        dv.bridge.requestRecordings()
        assert _pump(qapp, lambda: bool(got))
        assert json.loads(got[-1])[0]["label"] == "Bakeout"

        out = []
        dv.bridge.recordingExported.connect(lambda rid, j: out.append((rid, j)))
        dv.bridge.requestRecordingExport("rec1")
        assert _pump(qapp, lambda: bool(out))
        rid, j = out[-1]
        files = json.loads(j)
        assert rid == "rec1"
        assert files[0]["relpath"] == "reports/run1/plots/chart-1.png"
        assert files[0]["name"] == "Pressure" and files[0]["kind"] == "plot"

        existing = []                                    # list-existing path
        dv.bridge.recordingExports.connect(lambda rid, j: existing.append((rid, j)))
        dv.bridge.requestRecordingExports("rec1")
        assert _pump(qapp, lambda: bool(existing))
        rid2, j2 = existing[-1]
        assert rid2 == "rec1"
        assert json.loads(j2)[0]["relpath"] == "reports/run1/plots/chart-1.png"
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_export_recording_async_contract(qapp):
    """ui-charts-2: the recording export renders asynchronously, so the service is
    (rec_id, done) and calls done(files) when finished. recordingExported (which the
    JS awaits) is emitted then, with paths relative to the open doc. A service that
    raises still answers, with no files, so the JS never waits forever."""
    import json
    from qtpy.QtCore import QTimer
    from ferrodac.ui.docs import DocServices, DocView
    d = tempfile.mkdtemp()
    doc = os.path.join(d, "R.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# d\n")
    run = os.path.join(d, "reports", "run1", "plots")
    os.makedirs(run, exist_ok=True)
    png = os.path.join(run, "chart-1.png")
    with open(png, "wb") as fh:
        fh.write(b"\x89PNG\r\n")
    exp = [{"name": "Pressure", "abspath": png, "kind": "plot"}]
    asked = []

    def export(rid, done):
        asked.append(rid)
        QTimer.singleShot(50, lambda: done(exp))     # finishes later, not in the call

    dv = DocView(DocServices(export_recording=export))
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")
        out = []
        dv.bridge.recordingExported.connect(lambda rid, j: out.append((rid, j)))
        dv.bridge.requestRecordingExport("rec1")
        assert asked == ["rec1"] and out == []        # nothing emitted until done()
        assert _pump(qapp, lambda: bool(out))
        rid, j = out[-1]
        assert rid == "rec1"
        assert json.loads(j)[0]["relpath"] == "reports/run1/plots/chart-1.png"

        def broken(rid, done):
            raise RuntimeError("render failed")
        dv.services.export_recording = broken
        dv.bridge.requestRecordingExport("rec2")
        assert _pump(qapp, lambda: len(out) == 2)
        assert out[-1] == ("rec2", "[]")
    finally:
        dv.deleteLater()

@pytest.mark.ui
def test_slash_macro_lists_and_inserts(qapp):
    """End-to-end /rec macro: recordings reach the editor; picking one drives the
    on-demand export and inserts relative markdown the preview renders as file://."""
    from ferrodac.ui.docs import DocServices, DocView
    d = tempfile.mkdtemp()
    doc = os.path.join(d, "R.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# d\n")
    run = os.path.join(d, "reports", "run1", "plots")
    os.makedirs(run, exist_ok=True)
    png = os.path.join(run, "c1.png")
    with open(png, "wb") as fh:
        fh.write(b"\x89PNG\r\n")
    recs = [{"id": "rec1", "label": "Bakeout", "t0": 1.0, "t1": 2.0}]
    exp = [{"name": "Pressure", "abspath": png, "kind": "plot"}]
    dv = DocView(DocServices(list_recordings=lambda: recs,
                 export_recording=lambda rid, done: done(exp if rid == "rec1" else [])))
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")
        # the recordings reached the JS cache (pushed on JS-ready)
        assert _pump(qapp, lambda: _js(qapp, dv.view, "window.__doc.recordings().length") == 1)
        # the `/rec` source produces a recording completion in the dropdown
        dv.view.page().runJavaScript("window.__doc.openRecMenu();")
        assert _pump(qapp, lambda: _js(
            qapp, dv.view,
            "Array.from(document.querySelectorAll('.cm-completionLabel'))"
            ".some(e => e.textContent.indexOf('Bakeout') >= 0)"))
        # picking drives the export + inserts the image markdown
        dv.view.page().runJavaScript("window.__doc.insertFirstPlot('rec1')")
        html = _wait_html(qapp, dv.view, "Pressure")
        assert "<img" in html and "file://" in html and "c1.png" in html, html[:300]
        txt = _js(qapp, dv.view, "window.__doc.text()")
        assert "![Pressure](reports/run1/plots/c1.png)" in txt, txt
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_macro_help_popover(qapp):
    """The ⓘ button reveals a slash-command cheat-sheet (/rec, /proc)."""
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    doc = os.path.join(d, "R.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# d\n")
    dv = DocView()
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")
        html = _js(qapp, dv.view, "document.getElementById('macrohelp').innerHTML")
        assert "/rec" in html and "/proc" in html
        # starts hidden; clicking the ⓘ shows it
        assert _js(qapp, dv.view, "document.getElementById('macrohelp').hidden") is True
        dv.view.page().runJavaScript("document.getElementById('macrohelp-btn').click()")
        assert _pump(qapp, lambda: _js(
            qapp, dv.view, "document.getElementById('macrohelp').hidden") is False)
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_slash_proc_inserts_source(qapp):
    """The /proc macro: used processors reach the editor; picking one inserts its
    source as a fenced python code block (open science)."""
    from ferrodac.ui.docs import DocServices, DocView
    d = tempfile.mkdtemp()
    doc = os.path.join(d, "R.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# d\n")
    procs = [{"kind": "gas", "label": "Gas composition"}]
    src = "class GasAnalyzer(Processor):\n    def process(self, value):\n        return {}\n"
    dv = DocView(DocServices(list_processors=lambda: procs,
                 processor_source=lambda k: src if k == "gas" else ""))
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")
        assert _pump(qapp, lambda: _js(qapp, dv.view, "window.__doc.processors().length") == 1)
        dv.view.page().runJavaScript("window.__doc.insertProcessorSource('gas')")
        txt = None
        assert _pump(qapp, lambda: "GasAnalyzer" in (_js(qapp, dv.view, "window.__doc.text()") or ""))
        txt = _js(qapp, dv.view, "window.__doc.text()")
        assert "```python" in txt and "class GasAnalyzer(Processor):" in txt, txt
        assert "Gas composition — processor source" in txt, txt
        # and it renders as a highlighted code block (not raw text)
        html = _js(qapp, dv.view, "window.__doc.html()")
        assert "<code" in html and "GasAnalyzer" in html
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_slash_proc_cites_whitepaper(qapp):
    """When a processor's source comes with a white paper, /proc adds a citation link
    (relative to the doc) alongside the code block."""
    from ferrodac.ui.docs import DocServices, DocView
    d = tempfile.mkdtemp()
    os.makedirs(os.path.join(d, "papers"))
    wp = os.path.join(d, "papers", "p.md")
    with open(wp, "w", encoding="utf-8") as fh:
        fh.write("# paper")
    doc = os.path.join(d, "R.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# d\n")
    dv = DocView(DocServices(list_processors=lambda: [{"kind": "x", "label": "X Proc"}],
                 processor_source=lambda k: {"source": "class X: pass\n", "whitepaper": wp}))
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")
        assert _pump(qapp, lambda: _js(qapp, dv.view, "window.__doc.processors().length") == 1)
        dv.view.page().runJavaScript("window.__doc.insertProcessorSource('x')")
        assert _pump(qapp, lambda: "class X" in (_js(qapp, dv.view, "window.__doc.text()") or ""))
        txt = _js(qapp, dv.view, "window.__doc.text()")
        assert "[white paper](papers/p.md)" in txt, txt
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_save_pdf_renders_file(qapp):
    """Save as PDF: the rendered document prints to a real PDF (print emulation via
    QWebEnginePage), and a status line round-trips back to the editor."""
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    doc = os.path.join(d, "R.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# Report\n\nHello **world**.\n\n| a | b |\n|---|---|\n| 1 | 2 |\n")
    out = os.path.join(d, "R.pdf")
    dv = DocView()
    dv.resize(700, 520)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")
        dv.print_pdf(out)                              # bypass the file dialog
        assert _pump(qapp, lambda: os.path.exists(out) and os.path.getsize(out) > 0)
        with open(out, "rb") as fh:
            assert fh.read(5).startswith(b"%PDF")       # a real PDF
        # the editor's status shows the result (pdfExported round-trip)
        assert _pump(qapp, lambda: "saved" in (_js(
            qapp, dv.view, "document.getElementById('status').textContent") or ""))
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_slash_proc_cold_cache_still_lists(qapp):
    """Regression: typing /proc right after a reload (which resets the page caches)
    still populates the menu — the completion now AWAITS the fetch instead of
    silently returning nothing on a cold cache."""
    from ferrodac.ui.docs import DocServices, DocView
    d = tempfile.mkdtemp()
    doc = os.path.join(d, "R.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# d\n")
    procs = [{"kind": "gas", "label": "Gas composition"},
             {"kind": "cursor", "label": "Cursor"}]
    dv = DocView(DocServices(list_processors=lambda: procs, processor_source=lambda k: "x"))
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")
        assert _pump(qapp, lambda: _js(qapp, dv.view, "window.__doc.processors().length") == 2)
        # simulate a just-reloaded page, then open /proc on the cold cache
        dv.view.page().runJavaScript(
            "window.__doc._coldCaches(); window.__doc._opts = null;"
            "window.__doc.slashOptions('proc').then(r => window.__doc._opts = r);")
        assert _pump(qapp, lambda: _js(qapp, dv.view, "window.__doc._opts !== null"))
        labels = json.loads(_js(qapp, dv.view, "JSON.stringify(window.__doc._opts)"))
        assert len(labels) == 2 and any("Gas composition" in s for s in labels), labels
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_slash_dev_inserts_instruments_table(qapp):
    """The /dev macro: the app builds an instruments table (markdown) and the editor
    drops it at the cursor — a lab-journal provenance block."""
    from ferrodac.ui.docs import DocServices, DocView
    d = tempfile.mkdtemp()
    doc = os.path.join(d, "R.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# d\n")
    table = ("## Instruments\n\n"
             "| Instrument | Manufacturer | Model | Serial | Firmware | Calibration | Asset |\n"
             "|---|---|---|---|---|---|---|\n"
             "| RGA | Acme | Q200 | SN-1 | 1.2 | 2026-01-01 → due 2027-01-01 | — |\n")
    dv = DocView(DocServices(device_table=lambda: table))
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")
        dv.view.page().runJavaScript("window.__doc.insertDeviceTable()")
        assert _pump(qapp, lambda: "## Instruments" in (_js(qapp, dv.view, "window.__doc.text()") or ""))
        txt = _js(qapp, dv.view, "window.__doc.text()")
        assert "| RGA | Acme | Q200 | SN-1 |" in txt, txt
        # and it renders as a real table (not raw pipes)
        html = _js(qapp, dv.view, "window.__doc.html()")
        assert "<table" in html and "SN-1" in html
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_slash_meta_inserts_report_header(qapp):
    """The /meta macro: the app builds a report front-matter block and the editor
    drops it at the cursor."""
    from ferrodac.ui.docs import DocServices, DocView
    d = tempfile.mkdtemp()
    doc = os.path.join(d, "R.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# d\n")
    header = ("| | |\n|---|---|\n"
              "| **Experiment** | Bakeout run |\n"
              "| **Date** | 2026-06-23 |\n"
              "| **Experimenter(s)** | Tobias |\n")
    dv = DocView(DocServices(run_meta=lambda: header))
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")
        dv.view.page().runJavaScript("window.__doc.insertMeta()")
        assert _pump(qapp, lambda: "Bakeout run" in (_js(qapp, dv.view, "window.__doc.text()") or ""))
        txt = _js(qapp, dv.view, "window.__doc.text()")
        assert "| **Experiment** | Bakeout run |" in txt, txt
        # renders as a real table
        html = _js(qapp, dv.view, "window.__doc.html()")
        assert "<table" in html and "Experiment" in html
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_slash_macro_lists_existing_and_export_now(qapp):
    """Picking a recording shows its ALREADY-exported files plus an 'Export now' item."""
    from ferrodac.ui.docs import DocServices, DocView
    d = tempfile.mkdtemp()
    doc = os.path.join(d, "R.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# d\n")
    run = os.path.join(d, "reports", "run1", "plots")
    os.makedirs(run, exist_ok=True)
    png = os.path.join(run, "c1.png")
    with open(png, "wb") as fh:
        fh.write(b"\x89PNG\r\n")
    recs = [{"id": "rec1", "label": "Bakeout", "t0": 1.0, "t1": 2.0}]
    existing = [{"name": "Pressure", "abspath": png, "kind": "plot"}]
    dv = DocView(DocServices(list_recordings=lambda: recs,
                 export_recording=lambda rid, done: done([]),
                 list_recording_exports=lambda rid: existing if rid == "rec1" else []))
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")
        dv.view.page().runJavaScript("window.__doc.stage2Labels('rec1')")
        # read via JSON.stringify — runJavaScript mangles a raw array with the ⟳ glyph
        assert _pump(qapp, lambda: _js(
            qapp, dv.view, "window.__doc._lastLabels !== null") is True)
        import json
        raw = _js(qapp, dv.view, "JSON.stringify(window.__doc._lastLabels)")
        labels = json.loads(raw) if raw else []
        assert "Pressure" in labels, labels
        assert any("Export now" in t for t in labels), labels
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_collab_reload_from_disk(qapp):
    """In collab, an external .md edit surfaces a reload affordance; reloading applies
    the on-disk text to the LIVE doc (explicit last-writer-wins)."""
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    p = os.path.join(d, "R.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("# live\n")
    dv = DocView()
    dv.resize(700, 420)
    try:
        dv.open(p)
        _wait_html(qapp, dv.view, "live")
        dv.bridge.collabSeed.emit(True, "", "alice")     # enter collab, seed local "# live"
        _pump(qapp, lambda: True, 0.5)
        with open(p, "w", encoding="utf-8") as fh:       # an EXTERNAL editor saved the file
            fh.write("# external edit\n")
        assert _pump(qapp, lambda: _js(
            qapp, dv.view, "!document.getElementById('reload').hidden") is True), \
            "reload affordance did not appear on an external change"
        dv.view.page().runJavaScript("document.getElementById('reload').click()")
        html = _wait_html(qapp, dv.view, "external edit")
        assert "external edit" in html, "reload did not apply the on-disk text"
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_collab_two_views_converge_via_yjs(qapp):
    """Two DocViews exchanging one opaque Yjs update converge to identical text
    with NO duplication — the real bundle's Yjs, end-to-end. The seeder builds the
    doc from its text and emits the seed update; the other starts empty and applies
    it (the single-seeding rule that avoids CRDT duplication)."""
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    pa = os.path.join(d, "A.md")
    pb_ = os.path.join(d, "B.md")
    with open(pa, "w", encoding="utf-8") as fh:
        fh.write("# hello collab\n")              # A's local content seeds the shared doc
    with open(pb_, "w", encoding="utf-8") as fh:
        fh.write("# other\n")
    a = DocView()
    a.resize(640, 420)
    b = DocView()
    b.resize(640, 420)
    try:
        a.open(pa)
        b.open(pb_)
        _wait_html(qapp, a.view, "hello collab")  # A's bundle loaded + bridge wired
        _wait_html(qapp, b.view, "other")         # B's too

        updates = []
        a.bridge.updateRequested.connect(lambda u, c: updates.append(u))
        # A seeds from its LOCAL content (server text empty — first collaboration)
        a.bridge.collabSeed.emit(True, "", "alice")
        assert _pump(qapp, lambda: bool(updates)), "seeder emitted no Yjs update"
        seed_update = updates[0]

        # B joins empty, then applies A's update → converges
        b.bridge.collabSeed.emit(False, "", "bob")
        assert _pump(qapp, lambda: True, timeout=0.4)   # let B enter collab
        b.bridge.collabUpdate.emit(seed_update)
        html = _wait_html(qapp, b.view, "hello collab")
        assert "hello collab" in html, "B did not converge to A's text"
        assert html.count("hello collab") == 1, "content duplicated (seeding bug)"
        assert "other" not in html, "B's original text survived the merge"
    finally:
        a.deleteLater()
        b.deleteLater()


@pytest.mark.ui
def test_collab_edits_rerender_preview(qapp):
    """In a collab session BOTH the typist's and the receiver's rendered preview
    update on EVERY edit — not just the first. Render is driven by the editor's
    updateListener (fires after y-codemirror applies local AND remote changes), so a
    stale double-render can't leave the preview behind."""
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    pa = os.path.join(d, "A.md")
    pb_ = os.path.join(d, "B.md")
    with open(pa, "w", encoding="utf-8") as fh:
        fh.write("# doc\n")
    with open(pb_, "w", encoding="utf-8") as fh:
        fh.write("# old\n")
    a = DocView()
    a.resize(640, 420)
    b = DocView()
    b.resize(640, 420)
    try:
        a.open(pa)
        b.open(pb_)
        _wait_html(qapp, a.view, "doc")
        _wait_html(qapp, b.view, "old")
        ups = []
        a.bridge.updateRequested.connect(lambda u, c: ups.append(u))
        a.bridge.collabSeed.emit(True, "", "alice")
        assert _pump(qapp, lambda: bool(ups))
        b.bridge.collabSeed.emit(False, "", "bob")
        _pump(qapp, lambda: True, 0.3)
        for u in list(ups):
            b.bridge.collabUpdate.emit(u)
        _wait_html(qapp, b.view, "doc")

        # a SECOND live edit — the case the convergence test never exercised
        n = len(ups)
        a.view.page().runJavaScript("window.__doc.insert(' MORE')")
        assert _pump(qapp, lambda: len(ups) > n), "2nd edit emitted no update"
        assert "MORE" in _wait_html(qapp, a.view, "MORE"), "typist's preview stale"
        for u in ups[n:]:
            b.bridge.collabUpdate.emit(u)
        assert "MORE" in _wait_html(qapp, b.view, "MORE"), "receiver's preview stale"
    finally:
        a.deleteLater()
        b.deleteLater()


@pytest.mark.ui
def test_collab_periodic_compaction_sends_full_state(qapp):
    """A collaborating view checkpoints its doc (HY-10): the periodic compaction —
    forced here via __doc.compactNow() instead of waiting 30 s / 200 updates — sends
    the FULL Yjs state flagged compaction=True; plain edits stay incrementals."""
    import base64

    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    p = os.path.join(d, "C.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("# checkpoint\n")
    dv = DocView()
    dv.resize(640, 420)
    try:
        dv.open(p)
        _wait_html(qapp, dv.view, "checkpoint")
        sent = []
        dv.bridge.updateRequested.connect(lambda u, c: sent.append((u, c)))
        dv.bridge.collabSeed.emit(True, "", "a")         # seed from the local text
        assert _pump(qapp, lambda: bool(sent)), "seeder emitted no Yjs update"
        dv.view.page().runJavaScript("window.__doc.insert(' more')")
        assert _pump(qapp, lambda: len(sent) >= 2), "the edit emitted no update"
        assert not any(c for _, c in sent), "an incremental was flagged a compaction"

        dv.view.page().runJavaScript("window.__doc.compactNow()")
        assert _pump(qapp, lambda: any(c for _, c in sent)), "no compaction was sent"
        full = [base64.b64decode(u) for u, c in sent if c]
        assert len(full) == 1
        assert b"checkpoint" in full[0] and b" more" in full[0], \
            "the compaction is not the full doc state (seed + edit)"
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_collab_checkpoints_on_its_own_after_200_updates(qapp):
    """No test hook: the client's own 5 s check (the setInterval started in
    enterCollab) sends a compaction once 200 updates have accumulated (HY-10) — and,
    once the session stops (collabStopped clears it), sends none."""
    import base64

    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    p = os.path.join(d, "C.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("# checkpoint\n")
    dv = DocView()
    dv.resize(640, 420)
    try:
        dv.open(p)
        _wait_html(qapp, dv.view, "checkpoint")
        sent = []
        dv.bridge.updateRequested.connect(lambda u, c: sent.append((u, c)))
        dv.bridge.collabSeed.emit(True, "", "a")         # seed from the local text
        assert _pump(qapp, lambda: bool(sent)), "seeder emitted no Yjs update"

        dv.view.page().runJavaScript(
            "for (let i = 0; i < 200; i++) window.__doc.insert('x')")
        assert _pump(qapp, lambda: any(c for _, c in sent), 8.0), \
            "200 updates did not trigger a compaction within one 5 s check"
        full = [base64.b64decode(u) for u, c in sent if c]
        assert b"checkpoint" in full[0], "the compaction is not the full doc state"

        n = len(full)
        dv.bridge.collabStopped.emit()                   # leave → the check stops
        _pump(qapp, lambda: False, 0.5)
        dv.view.page().runJavaScript(
            "for (let i = 0; i < 200; i++) window.__doc.insert('y')")
        _pump(qapp, lambda: False, 5.5)                  # > one check period
        assert sum(1 for _, c in sent if c) == n, "a compaction after collabStopped"
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_collab_reseed_while_active_resends_full_state(qapp):
    """A re-join while collaborating (HY-11): after a reconnect the hub answers every
    re-join with a DocSeed, and an active view must push its FULL state back: as the
    baseline (compaction=True) when the hub picked it to seed (a restarted hub with no
    baseline), else as a healing update (compaction=False). It used to ignore the
    seed, so a restarted hub took the seeder's next keystroke for the baseline. The
    live session itself is kept (no reset of the editor or the Yjs doc)."""
    import base64

    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    p = os.path.join(d, "R.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("# rejoin\n")
    dv = DocView()
    dv.resize(640, 420)
    try:
        dv.open(p)
        _wait_html(qapp, dv.view, "rejoin")
        sent, snaps = [], []
        dv.bridge.updateRequested.connect(lambda u, c: sent.append((u, c)))
        dv.bridge.snapshotRequested.connect(snaps.append)
        dv.bridge.collabSeed.emit(True, "", "a")         # first join: seed
        assert _pump(qapp, lambda: bool(sent)), "seeder emitted no Yjs update"
        dv.view.page().runJavaScript("window.__doc.insert(' more')")
        assert _pump(qapp, lambda: len(sent) >= 2), "the edit emitted no update"
        _pump(qapp, lambda: False, 1.5)                  # the edits' snapshot settles

        for should_seed in (True, False):                # re-join: seeder, then warm
            n, k = len(sent), len(snaps)
            dv.bridge.collabSeed.emit(should_seed, "server text", "a")
            assert _pump(qapp, lambda n=n: len(sent) > n), \
                f"re-join (should_seed={should_seed}) re-sent nothing"
            assert len(sent) == n + 1
            u, c = sent[n]
            assert c is should_seed, f"compaction={c} for should_seed={should_seed}"
            full = base64.b64decode(u)
            assert b"rejoin" in full and b" more" in full, \
                "the re-sent update is not the full doc state"
            # what the relay dropped offline includes the .md snapshot: re-sent
            assert _pump(qapp, lambda k=k: len(snaps) > k, 5.0), \
                "the re-join did not re-materialise the .md snapshot"
            assert snaps[-1] == "# rejoin\n more"
        text = _js(qapp, dv.view, "window.__doc.text()")
        assert text == "# rejoin\n more", f"the re-join reset the live doc: {text!r}"
    finally:
        dv.deleteLater()


@pytest.mark.ui
@pytest.mark.parametrize("local, seeded", [
    ("", "# server text\n"),        # an empty local view: the server's text seeds
    ("# local\n", "# local\n"),     # local-first, like a fresh seeder
])
def test_collab_reseed_while_awaiting_state_seeds_first(qapp, local, seeded):
    """A view that joined as a non-seeder and still awaits its initial state, then
    is picked to seed (the hub re-designates it after the seeder left the room cold,
    or a restarted hub has no baseline blob): it must build the doc first, like a
    fresh seeder (local text over the server's), and only then push its full state
    as the baseline. It used to push its EMPTY Yjs doc (b'\\x00\\x00') with
    compaction=True, which the hub persisted as the room's baseline."""
    import base64

    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    p = os.path.join(d, "S.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(local)
    dv = DocView()
    dv.resize(640, 420)
    try:
        dv.open(p)
        assert _pump(qapp, lambda: dv._js_ready), "the page never became ready"
        if local:
            _wait_html(qapp, dv.view, local.strip("# \n"))
        sent, snaps = [], []
        dv.bridge.updateRequested.connect(lambda u, c: sent.append((u, c)))
        dv.bridge.snapshotRequested.connect(snaps.append)
        dv.bridge.collabSeed.emit(False, "", "b")        # join: wait for a peer's state
        _pump(qapp, lambda: False, 0.5)
        assert sent == [], "a waiting non-seeder sent an update"

        dv.bridge.collabSeed.emit(True, "# server text\n", "b")   # now picked to seed
        assert _pump(qapp, lambda: bool(sent)), "the re-designated seeder sent nothing"
        _pump(qapp, lambda: False, 1.5)        # the materialise (800 ms) settles too
        assert len(sent) == 1, f"expected exactly one update, got {len(sent)}"
        u, c = sent[0]
        assert c is True, "the seed did not go up as the baseline (compaction)"
        full = base64.b64decode(u)
        assert full != b"\x00\x00", "the baseline is an empty Yjs doc"
        assert seeded.encode() in full, \
            f"the baseline does not hold the seeded text {seeded!r}"
        assert _js(qapp, dv.view, "window.__doc.text()") == seeded
        assert _pump(qapp, lambda: bool(snaps), 5.0), "no .md snapshot was materialised"
        assert snaps[-1] == seeded
    finally:
        dv.deleteLater()


@pytest.mark.ui
@pytest.mark.parametrize("first, again, actor", [
    (False, True, "b"),     # awaiting state, then picked to seed: nothing to seed
    (True, True, "a"),      # an empty seeder re-joins as the seeder
    (False, False, "b"),    # awaiting state, re-joins still awaiting
])
def test_collab_rejoin_with_empty_doc_sends_nothing(qapp, first, again, actor):
    """An EMPTY doc (empty .md, empty seed text) has no Yjs history, so a re-join
    must push nothing: its full state would be b'\\x00\\x00'. As a compaction the
    hub persisted that as the room's baseline and then counted the room seeded for
    good (later joiners never became ready, the room never re-seeded from the .md);
    as an incremental it landed in the room log and blocked cold re-seeding and
    eviction. With nothing sent, an empty seeder stays the hub's pending seeder and
    its first real edit becomes the baseline."""
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    p = os.path.join(d, "E.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("")
    dv = DocView()
    dv.resize(640, 420)
    try:
        dv.open(p)
        assert _pump(qapp, lambda: dv._js_ready), "the page never became ready"
        sent = []
        dv.bridge.updateRequested.connect(lambda u, c: sent.append((u, c)))
        dv.bridge.collabSeed.emit(first, "", actor)      # join with an empty doc
        _pump(qapp, lambda: False, 0.5)
        dv.bridge.collabSeed.emit(again, "", actor)      # re-join, still empty
        _pump(qapp, lambda: False, 1.5)
        assert sent == [], f"an empty doc pushed {len(sent)} update(s): {sent!r}"
        assert _js(qapp, dv.view, "window.__doc.text()") == ""
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_collab_local_fanout_and_seed(qapp):
    """Two local views sharing one controller (docked + popped-out window of the same
    doc): the hub treats the app as ONE member, so the controller must (a) seed a 2nd
    local view from an existing peer and (b) fan a local edit to the other view itself
    (the hub never echoes our own edits back). This is the pop-out-while-collaborating
    fix — without it the second view stays stale."""
    from ferrodac.ui.hubclient import HubController
    from ferrodac.ui.docs import DocBridge
    hc = HubController(None, None, None)
    hc._aid = hc._collab_actor = "me"
    b1, b2 = DocBridge(), DocBridge()
    seeds2, req1, up1, up2 = [], [], [], []
    b2.collabSeed.connect(lambda s, t, a: seeds2.append((s, t, a)))
    b1.collabRequestState.connect(lambda: req1.append(1))
    b1.collabUpdate.connect(lambda u: up1.append(u))
    b2.collabUpdate.connect(lambda u: up2.append(u))
    try:
        hc.doc_open("D", b1)             # first local view
        hc.doc_open("D", b2)             # 2nd local view → seeded from b1
        qapp.processEvents()
        assert seeds2 and seeds2[0][0] is False, "2nd view not told to enter empty"
        assert req1, "existing peer not asked to dump its state to seed the newcomer"

        hc.doc_send_update("D", "UPD", sender=b2)   # b2 edits
        qapp.processEvents()
        assert up1 == ["UPD"], "local edit did not fan out to the peer view"
        assert up2 == [], "local edit echoed back to its own sender"

        hc.doc_close("D", b2)            # closing the window leaves b1 in the room
        assert "D" in hc._doc_bridges and b1 in hc._doc_bridges["D"]
        hc.doc_close("D", b1)            # last view → room gone
        assert "D" not in hc._doc_bridges
    finally:
        b1.deleteLater()
        b2.deleteLater()


@pytest.mark.ui
def test_collab_compaction_dropped_while_two_local_views(qapp):
    """The hub drops every log entry the compacting MEMBER authored, and this app is
    ONE member however many local views it has (HY-10). So while a doc is open in two
    local views, one view's compaction must not go up (it would trim the other view's
    in-flight incrementals it may not contain yet) nor fan out locally (the peers
    already converge through the incrementals). With one view it goes up again."""
    from ferrodac.ui.hubclient import HubController
    from ferrodac.ui.docs import DocBridge

    class _FakeDocSync:
        def __init__(self):
            self.sent = []

        def join(self, doc_id, actor="", color=""):
            pass

        def leave(self, doc_id):
            pass

        def send_update(self, doc_id, update_b64, compaction=False):
            self.sent.append((doc_id, update_b64, compaction))

    hc = HubController(None, None, None)
    hc._aid = hc._collab_actor = "me"
    hc._docsync = fake = _FakeDocSync()
    b1, b2 = DocBridge(), DocBridge()
    up2 = []
    b2.collabUpdate.connect(lambda u: up2.append(u))
    try:
        hc.doc_open("D", b1)
        hc.doc_open("D", b2)             # e.g. the popped-out window
        qapp.processEvents()

        hc.doc_send_update("D", "C", compaction=True, sender=b1)
        qapp.processEvents()
        assert fake.sent == [], "a compaction went up while two local views are open"
        assert up2 == [], "a compaction was fanned out to the peer local view"

        hc.doc_send_update("D", "U", compaction=False, sender=b1)   # incrementals flow
        qapp.processEvents()
        assert fake.sent == [("D", "U", False)] and up2 == ["U"]

        hc.doc_close("D", b2)            # back to one view → checkpoints resume
        hc.doc_send_update("D", "C", compaction=True, sender=b1)
        assert fake.sent[-1] == ("D", "C", True)
    finally:
        b1.deleteLater()
        b2.deleteLater()


def _run_hub(projects_dir, out, ready):
    import asyncio
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    from hub.core import Hub
    from hub.main import build_server
    server, _ = build_server(hub=Hub(projects_dir=projects_dir))
    port = server.add_insecure_port("127.0.0.1:0")
    loop.run_until_complete(server.start())
    out["addr"] = f"127.0.0.1:{port}"
    out["loop"] = loop
    ready.set()
    loop.run_forever()
    loop.run_until_complete(server.stop(0))
    loop.close()


def _mk_doc_controller(addr, actor):
    """A real HubController exercising ONLY its doc path (no dashboard/engine), with
    its HubDocSync wired exactly as connect() does — so this is the real relay +
    QueuedConnection routing, not a stub."""
    from ferrodac.ui.hubclient import HubController
    from ferrodac.net.docs import HubDocSync
    hc = HubController(None, None, None)
    hc._aid = hc._collab_actor = actor
    hc._docsync = HubDocSync(
        addr, agent_id=actor,
        on_seed=lambda d, s, t: hc._doc_seed.emit(d, s, t),
        on_update=lambda d, u: hc._doc_update.emit(d, u),
        on_awareness=lambda d, a: hc._doc_awareness.emit(d, a),
        on_presence=lambda d, a: hc._doc_presence.emit(d, a))
    hc._docsync.start()
    return hc


@pytest.mark.ui
@pytest.mark.skipif(
    bool(os.environ.get("CI")),
    reason="heavy full-stack co-edit (2 HubControllers + a hub thread + 2 QtWebEngine "
           "views) has fragile process-exit teardown on shared CI runners (segfaults). "
           "The pieces are covered by lighter tests + the hub-room/relay e2e; this runs "
           "locally for full-stack confidence.")
def test_collab_end_to_end_through_hub(qapp):
    """The WHOLE stack: two DocViews, two real HubControllers, one hub. A toggles
    Collaborate on a cold doc → seeds from its local text → the hub fans it to B,
    whose editor converges. Exercises DocView toggle → controller → HubDocSync → hub
    → HubDocSync → controller (QueuedConnection) → bridge → JS, both directions."""
    pytest.importorskip("grpc")
    pytest.importorskip("ferrodac_contract.v1.data_plane_pb2")
    from ferrodac.ui.docs import DocView

    tmp = tempfile.mkdtemp()
    os.makedirs(os.path.join(tmp, "proj1", "docs"), exist_ok=True)
    pa = os.path.join(tmp, "A.md")
    pb_ = os.path.join(tmp, "B.md")
    with open(pa, "w", encoding="utf-8") as fh:
        fh.write("# live doc\n")
    with open(pb_, "w", encoding="utf-8") as fh:
        fh.write("# stale\n")
    doc_id = "proj1::README.md"

    out, ready = {}, threading.Event()
    ht = threading.Thread(target=_run_hub, args=(tmp, out, ready), daemon=True)
    ht.start()
    assert ready.wait(5), "hub did not start"
    addr = out["addr"]

    hca = _mk_doc_controller(addr, "alice")
    hcb = _mk_doc_controller(addr, "bob")
    a = DocView()
    a.resize(640, 420)
    b = DocView()
    b.resize(640, 420)
    try:
        a.open(pa)
        b.open(pb_)
        _wait_html(qapp, a.view, "live doc")
        _wait_html(qapp, b.view, "stale")

        a_seeds = []
        a.bridge.collabSeed.connect(lambda s, t, act: a_seeds.append(s))
        a_updates = []
        a.bridge.updateRequested.connect(lambda u, c: a_updates.append(u))

        # A goes live first → cold room → it seeds from its local "# live doc"
        a.set_collab_target(hca, doc_id)
        a._start_collab()
        assert _pump(qapp, lambda: a_seeds and a_seeds[0] is True), "A wasn't asked to seed"
        assert _pump(qapp, lambda: bool(a_updates)), "A emitted no baseline to the hub"

        # B joins → the hub replays the baseline → B converges through the full stack
        b.set_collab_target(hcb, doc_id)
        b._start_collab()
        html = _wait_html(qapp, b.view, "live doc", timeout=20)
        assert "live doc" in html, "B did not converge through the hub"
        assert html.count("live doc") == 1, "content duplicated"
        assert "stale" not in html, "B's original text survived the merge"
    finally:
        a._stop_collab()
        b._stop_collab()
        for _ in range(10):
            qapp.processEvents()
            time.sleep(0.02)
        hca._docsync.stop()
        hcb._docsync.stop()
        a.deleteLater()
        b.deleteLater()
        if out.get("loop") is not None:
            out["loop"].call_soon_threadsafe(out["loop"].stop)
        ht.join(timeout=5)


@pytest.mark.ui
def test_docview_renders_and_reloads(qapp):
    from ferrodac.ui.docs import DocView
    d = tempfile.mkdtemp()
    p = os.path.join(d, "README.md")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write("# Title\n\nInline $x^2$ and:\n\n```python\nx = 1\n```\n")
    dv = DocView()
    dv.resize(640, 420)
    try:
        dv.open(p)
        html = _wait_html(qapp, dv.view, "katex")
        assert "Title" in html, "markdown heading not rendered"
        assert "katex" in html, "LaTeX not rendered (KaTeX)"
        assert "hljs" in html, "code block not highlighted"
        # the file is truth + live-watched → an external edit re-renders
        assert p in dv._watcher.files()         # live-watch is wired
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("# Changed\n\n$y^3$\n")
        dv._reload()                            # what QFileSystemWatcher.fileChanged calls
        html2 = _wait_html(qapp, dv.view, "Changed")
        assert "Changed" in html2 and "Title" not in html2
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_slash_macro_menus_populate(qapp):
    """Regression (2026-07-13): _push_cameras raised NameError (missing json
    import) during the js-ready handshake, killing the editor macro seeding —
    the / menus silently stopped appearing. Drive the REAL completion source
    (window.__fd_slash — synthetic key events can't reach CodeMirror) for every
    macro and require options to come back, with the caches seeded exactly the
    way a live app seeds them."""
    from ferrodac.ui.docs import DocServices, DocView
    d = tempfile.mkdtemp()
    doc = os.path.join(d, "j.md")
    with open(doc, "w") as fh:
        fh.write("# journal\n")
    dv = DocView(DocServices(
        list_recordings=lambda: [{"id": "r1", "label": "Bakeout",
                                  "t0": 1.0, "t1": 2.0}],
        list_processors=lambda: [{"kind": "gas", "label": "Gas analysis"}],
        list_cameras=lambda: [{"key": "cam/frame", "label": "Bench cam"}]))
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")                 # page up + doc rendered
        for cmd, expect_min in (("rec", 1), ("proc", 1), ("cam", 1),
                                ("dev", 1), ("meta", 1)):
            expr = f"""
              window.__slash_n = undefined;
              window.__fd_slash({{
                pos: {len(cmd) + 1}, explicit: true,
                matchBefore: (re) => ({{from: 0, to: {len(cmd) + 1},
                                        text: "/{cmd}"}})
              }}).then((r) => {{
                window.__slash_n = r && r.options ? r.options.length : 0;
              }});
              true"""
            assert _js(qapp, dv.view, expr) is not None
            n = _js(qapp, dv.view, "window.__slash_n", timeout=8.0)
            assert n is not None and n >= expect_min, \
                f"/{cmd} menu empty (got {n})"
    finally:
        dv.close()
        qapp.processEvents()


@pytest.mark.ui
def test_slash_cam_offers_existing_media(qapp):
    """/cam lists EXISTING project photos/clips to embed — not only 'take a new
    photo'. Photos become an image option, clips an 'insert existing' link (§9)."""
    import json
    from ferrodac.ui.docs import DocServices, DocView
    d = tempfile.mkdtemp()
    media = os.path.join(d, "media")
    os.makedirs(media)
    photo, clip = os.path.join(media, "shot.png"), os.path.join(media, "bench.mp4")
    open(photo, "wb").write(b"P")
    open(clip, "wb").write(b"V")
    doc = os.path.join(d, "j.md")
    with open(doc, "w", encoding="utf-8") as fh:
        fh.write("# journal\n")
    dv = DocView(DocServices(
        list_cameras=lambda: [{"key": "cam/frame", "label": "Bench cam"}],
        list_media=lambda: [
            {"name": "📷 Bench cam", "abspath": photo, "kind": "photo"},
            {"name": "🎬 Bench cam", "abspath": clip, "kind": "clip"}]))
    dv.resize(640, 420)
    try:
        dv.open(doc)
        _wait_html(qapp, dv.view, "<h1")
        expr = """
          window.__cam = null;
          window.__fd_slash({
            pos: 4, explicit: true,
            matchBefore: (re) => ({from: 0, to: 4, text: "/cam"})
          }).then((r) => {
            window.__cam = (r && r.options || []).map(
              (o) => (o.label || "") + "|" + (o.detail || ""));
          });
          true"""
        assert _js(qapp, dv.view, expr) is not None
        assert _pump(qapp, lambda: _js(qapp, dv.view, "window.__cam !== null") is True)
        raw = _js(qapp, dv.view, "JSON.stringify(window.__cam)")
        labels = json.loads(raw) if raw else []
        assert any("take photo" in t for t in labels), labels       # the new-photo option
        assert "📷 Bench cam|insert existing" in labels, labels      # existing photo
        assert "🎬 Bench cam|insert existing" in labels, labels      # existing clip
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_docview_path_is_the_open_file(qapp, tmp_path):
    """`DocView.path` (read-only) is the absolute path of the open doc — what the
    app maps to a per-document collaboration room (HY-9)."""
    from ferrodac.ui.docs import DocView
    doc = tmp_path / "notes.md"
    doc.write_text("# n\n", encoding="utf-8")
    dv = DocView()
    try:
        assert dv.path is None
        dv.open(str(doc))
        assert dv.path == os.path.abspath(str(doc))
        with pytest.raises(AttributeError):
            dv.path = "elsewhere.md"                        # read-only
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_refresh_doc_collab_targets_the_open_document(qapp, tmp_path):
    """Collaborate joins the room of the doc that's OPEN, not always the README's
    (HY-9): the DocView materialises room text into its own file, so a README room
    on docs/notes.md would overwrite notes.md with the README."""
    from types import SimpleNamespace

    from ferrodac.core.projects import Project
    from ferrodac.ui.app import MainWindow

    p = Project.create(str(tmp_path / "exp"), "Exp")
    other = Project.create(str(tmp_path / "other"), "Other")
    notes = os.path.join(p.docs_dir, "notes.md")
    open(notes, "w").write("# notes")
    calls = []
    view = SimpleNamespace(path=None,
                           set_collab_target=lambda c, d: calls.append((c, d)))
    hub = SimpleNamespace(connected=True)
    live = {"on": True}
    mgr = SimpleNamespace(active=p, is_on_hub=lambda pid: live["on"])
    win = SimpleNamespace(_docs_view=view, _project_mgr=mgr, hub=hub)

    def target(path):
        view.path = path
        MainWindow._refresh_doc_collab(win)
        return calls[-1]

    assert target(notes) == (hub, f"{p.id}::notes.md")             # its own room
    assert target(p.ensure_readme()) == (hub, f"{p.id}::README.md")  # unchanged id
    assert target(str(tmp_path / "outside.md")) == (None, None)     # not a project doc
    # the active project switched while another project's doc is still open (e.g. a
    # hub reconnect refresh) → no room, never the new project's README room
    assert target(os.path.join(other.docs_dir, "x.md")) == (None, None)
    # an offline copy the connected hub has not listed (yet) → no room
    live["on"] = False
    assert target(notes) == (None, None)
    live["on"] = True
    # no hub link → nothing to collaborate on
    hub.connected = False
    assert target(notes) == (None, None)


# -- preview links (HY-12): a link never runs script or navigates the page away --

def _open_links_doc(tmp_path, body, name="links.md"):
    from ferrodac.ui.docs import DocView
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")
    dv = DocView()
    dv.resize(640, 420)
    dv.open(str(p))
    return dv


def _record_open_url(monkeypatch):
    """Record QDesktopServices.openUrl calls (as strings) instead of launching a
    browser / file manager."""
    from qtpy.QtGui import QDesktopServices
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl",
                        lambda url: opened.append(url.toString()) or True)
    return opened


def _on_home_page(dv):
    return dv.view.url().toString().endswith("/dist/index.html")


def _js_once(qapp, webview, expr, timeout=5.0):
    """Run a side-effecting JS snippet exactly ONCE (``_js`` re-evaluates until it
    gets a result, which would click twice) and return its result."""
    out = {}
    webview.page().runJavaScript(expr, lambda r: out.__setitem__("v", r))
    _pump(qapp, lambda: "v" in out, timeout)
    return out.get("v")


@pytest.mark.ui
def test_javascript_links_are_inert(qapp, tmp_path, monkeypatch):
    """Regression (HY-12): a `javascript:` link ran script in the page that hosts the
    privileged Qt `bridge` (it could call bridge.save). Every spelling of an unsafe
    scheme loses its href, and clicking the links changes nothing."""
    _record_open_url(monkeypatch)
    dv = _open_links_doc(tmp_path, (
        "# links\n\n"
        "[plain](javascript:void(document.title='pwned'))\n\n"
        "[upper](JAVASCRIPT:void(document.title='pwned'))\n\n"
        "[tab](<java\tscript:void(document.title='pwned')>)\n\n"
        "<javascript:void(document.title='pwned')>\n\n"
        "[data](data:text/html,hi) [vb](vbscript:x) [file](file:///etc/hosts)\n"))
    try:
        html = _wait_html(qapp, dv.view, ">file</a>")
        assert ">file</a>" in html, html[:300]
        title = _js(qapp, dv.view, "document.title")
        assert title
        assert _js_once(qapp, dv.view,
                        "for (const a of document.querySelectorAll('#doc a'))"
                        " a.click(); true") is True
        _pump(qapp, lambda: False, 1.0)
        assert _on_home_page(dv), dv.view.url().toString()
        assert _js(qapp, dv.view, "document.title") == title, "a link ran script"
        low = _js(qapp, dv.view, "document.getElementById('doc').innerHTML").lower()
        for bad in ('href="javascript', 'href="vbscript', 'href="data:',
                    'href="file:'):
            assert bad not in low, (bad, low[:400])
        assert low.count("blocked-link") == 6, low[:400]
        # markdown percent-encodes a tab inside a link, so feed a RAW tab-split /
        # space-led href to the page's sanitiser directly (the URL parser
        # normalises both to javascript:)
        out = _js(qapp, dv.view,
                  "window.__doc.postProcess('<a href=\"java\\tscript:x\">t</a>"
                  "<a href=\" javascript:x\">s</a><a href=\"#sec\">h</a>"
                  "<a href=\"notes.md\">r</a><a href=\"https://e.x/\">w</a>"
                  "<a href=\"mailto:a@b.c\">m</a>')")
        assert out is not None
        assert "script:" not in out and out.count("blocked-link") == 2, out
        for kept in ('href="#sec"', 'href="notes.md"', 'href="https://e.x/"',
                     'href="mailto:a@b.c"'):
            assert kept in out, (kept, out)
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_http_link_opens_externally_not_in_view(qapp, tmp_path, monkeypatch):
    """Regression (HY-12): an http(s) link navigated the preview itself (replacing
    the editor). It now opens in the system browser and the view stays put."""
    opened = _record_open_url(monkeypatch)
    dv = _open_links_doc(tmp_path, "# l\n\n[site](https://example.com/x)\n")
    try:
        _wait_html(qapp, dv.view, "site</a>")
        assert _js_once(qapp, dv.view,
                        "document.querySelector('#doc a').click(); true") is True
        assert _pump(qapp, lambda: bool(opened), 10.0), "openUrl was not called"
        assert opened == ["https://example.com/x"]
        _pump(qapp, lambda: False, 0.5)
        assert _on_home_page(dv), dv.view.url().toString()
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_page_refuses_navigation_away(qapp, tmp_path):
    """Regression (HY-12): the page that hosts the bridge could be navigated
    anywhere. Only the bundled renderer may load; a scripted navigation is refused
    and the editor survives."""
    dv = _open_links_doc(tmp_path, "# stay\n")
    try:
        _wait_html(qapp, dv.view, "stay")
        home = dv.view.url()
        assert _on_home_page(dv), home.toString()
        dv.view.page().runJavaScript("location.href = 'file:///etc/hosts'")
        _pump(qapp, lambda: False, 1.5)
        assert dv.view.url() == home, dv.view.url().toString()
        assert _js(qapp, dv.view, "!!document.getElementById('doc')") is True
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_relative_md_link_opens_in_view(qapp, tmp_path, monkeypatch):
    """Regression (HY-12): a relative link to a sibling .md navigated the preview to
    a file under dist/ and destroyed the editor. It now opens that doc in this
    view (resolved against the doc's folder; the #fragment is dropped)."""
    _record_open_url(monkeypatch)
    other = tmp_path / "other.md"
    other.write_text("# the other doc\n", encoding="utf-8")
    dv = _open_links_doc(tmp_path, "# first\n\n[next](other.md#intro)\n")
    try:
        _wait_html(qapp, dv.view, "next</a>")
        assert _js_once(qapp, dv.view,
                        "document.querySelector('#doc a').click(); true") is True
        assert _pump(qapp, lambda: dv.path == str(other), 10.0), dv.path
        assert "the other doc" in _wait_html(qapp, dv.view, "the other doc")
        assert _on_home_page(dv), dv.view.url().toString()
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_link_policy_reveals_folders_and_ignores_the_rest(qapp, tmp_path,
                                                          monkeypatch):
    """The decision behind a clicked preview link (HY-12): http/https/mailto → the
    system handler; a relative .md/.markdown/.txt → this view; any other existing
    local target (an absolute path included) → only its FOLDER is revealed (the
    file is never opened, so never executed); every other scheme, a drive/UNC path
    or a missing target → ignored, with a status."""
    from qtpy.QtCore import QUrl
    opened = _record_open_url(monkeypatch)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "run.sh").write_text("echo hi\n", encoding="utf-8")
    (tmp_path / "my notes.txt").write_text("notes\n", encoding="utf-8")
    (tmp_path / "abs").mkdir()
    (tmp_path / "abs" / "other.md").write_text("# other\n", encoding="utf-8")
    dv = _open_links_doc(tmp_path, "# a\n", name="a.md")
    statuses = []
    dv.bridge.linkStatus.connect(statuses.append)
    folder = QUrl.fromLocalFile(str(tmp_path / "data")).toString()
    try:
        dv._open_link("mailto:a@b.c")
        dv._open_link("HTTPS://example.com/")
        dv._open_link("data/run.sh")                 # a script: reveal, never run
        dv._open_link("data")                        # a folder: reveal it
        assert opened == ["mailto:a@b.c", "https://example.com/", folder, folder]
        doc = dv.path
        for href in ("javascript:alert(1)", "data:text/html,hi", "vbscript:x",
                     "file:///etc/hosts", "//evil.example/x", "missing.md",
                     "java%09script:x", "#sec"):
            statuses.clear()
            dv._open_link(href)
            assert len(opened) == 4, (href, opened)
            assert dv.path == doc, href
            if href != "#sec":                      # an in-page anchor is no-op
                assert statuses and statuses[-1], href
        # A drive or UNC prefix, in either slash style, is refused BEFORE any
        # filesystem probe (on Windows a probe of \\host\share contacts the host).
        probes = []
        for name in ("isfile", "exists", "isdir"):
            real = getattr(os.path, name)
            monkeypatch.setattr(
                f"ferrodac.ui.docs.os.path.{name}",
                lambda p, _n=name, _r=real: probes.append((_n, p)) or _r(p))
        for href in ("%5C%5Cevil%5Cshare%5Cx.md", "%2F%2Fevil%2Fshare%2Fx.md",
                     "c%3A/x.md", "/%5Cevil%5Cshare%5Cx.md",
                     "%5C%5C%3F%5CC:%5Cx.md"):
            statuses.clear()
            probes.clear()
            dv._open_link(href)
            seen = probes[:]                        # (pytest itself may probe later)
            assert seen == [], (href, seen)
            assert len(opened) == 4, (href, opened)
            assert dv.path == doc, href
            assert statuses and statuses[-1], href
        # An absolute local path never opens in the view: only its folder is shown.
        dv._open_link(str(tmp_path / "abs" / "other.md"))
        assert dv.path == doc
        assert opened[4:] == [QUrl.fromLocalFile(str(tmp_path / "abs")).toString()]
        dv._open_link("my%20notes.txt")              # percent-decoded, relative
        assert dv.path == str(tmp_path / "my notes.txt")
        assert len(opened) == 5
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_doc_link_saves_pending_edits_to_their_own_file(qapp, tmp_path,
                                                        monkeypatch):
    """Following a .md link swaps the document under the editor (HY-12). Edits still
    waiting on the 600 ms autosave debounce are saved FIRST, into the doc they were
    made in — not, after the switch, over the linked file."""
    _record_open_url(monkeypatch)
    other = tmp_path / "b.md"
    other.write_text("# doc B\n", encoding="utf-8")
    dv = _open_links_doc(tmp_path, "# doc A\n\n[to b](b.md)\n", name="a.md")
    try:
        _wait_html(qapp, dv.view, "to b</a>")
        assert _js_once(qapp, dv.view, "document.querySelector("
                        "'#toolbar [data-mode=split]').click(); true") is True
        assert _pump(qapp, lambda: _js(
            qapp, dv.view, "!!document.querySelector('.cm-editor')") is True)
        # type, then click the link at once (inside the autosave debounce)
        assert _js_once(qapp, dv.view, "window.__doc.insert('typed in A');"
                        " document.querySelector('#doc a').click(); true") is True
        assert _pump(qapp, lambda: dv.path == str(other), 10.0), dv.path
        # past the debounce (a hidden page's timers can fire up to ~1 s late)
        _pump(qapp, lambda: False, 2.5)
        assert other.read_text(encoding="utf-8") == "# doc B\n", \
            "doc A's edits were saved over the linked file"
        assert (tmp_path / "a.md").read_text(encoding="utf-8").endswith("typed in A")
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_doc_link_not_followed_while_collaborating(qapp, tmp_path, monkeypatch):
    """Switching docs ends a live session, and the editor's final save of the
    session text reaches Qt after the switch — so while collaborating, a .md link
    is not followed in place (it would overwrite the linked file); a status line
    says why."""
    from types import SimpleNamespace
    _record_open_url(monkeypatch)
    other = tmp_path / "b.md"
    other.write_text("# doc B\n", encoding="utf-8")
    dv = _open_links_doc(tmp_path, "# doc A\n", name="a.md")
    statuses = []
    dv.bridge.linkStatus.connect(statuses.append)
    noop = lambda *a, **k: None                       # noqa: E731
    ctl = SimpleNamespace(doc_open=noop, doc_close=noop, doc_send_update=noop,
                          doc_send_awareness=noop, doc_send_snapshot=noop)
    try:
        _wait_html(qapp, dv.view, "doc A")
        dv.set_collab_target(ctl, "p::a.md")
        dv.start_collab()
        assert _pump(qapp, lambda: dv._collab_on)
        dv.bridge.collabSeed.emit(True, "", "alice")
        _pump(qapp, lambda: False, 0.5)
        dv._open_link("b.md")
        _pump(qapp, lambda: False, 1.0)
        assert dv.path == str(tmp_path / "a.md")
        assert dv._collab_on
        assert statuses and "b.md" in statuses[-1], statuses
        assert other.read_text(encoding="utf-8") == "# doc B\n"
    finally:
        dv._stop_collab()
        dv.deleteLater()


def _disk_full(*_a, **_k):
    raise OSError(28, "No space left on device")


@pytest.mark.ui
def test_failed_save_is_reported_and_shown(qapp, tmp_path, caplog, monkeypatch):
    """A save that cannot be written is reported (WARNING with the traceback, R1)
    and shown in the header until a save lands again; a failing post-save hook is
    reported while the save itself stands (exception policy, quality-F11)."""
    import logging

    from ferrodac.ui import docwrite
    from ferrodac.ui.docs import DocServices, DocView

    def hook():
        raise RuntimeError("commit hook broke")

    p = tmp_path / "README.md"
    p.write_text("# original\n", encoding="utf-8")
    dv = DocView(DocServices(saved=hook))
    try:
        dv.open(str(p))
        with caplog.at_level(logging.WARNING, logger="ferrodac.ui.docs"), \
                monkeypatch.context() as full:
            full.setattr(docwrite, "write_text_atomic", _disk_full)
            assert dv.bridge.save(str(p), "# original\n", "# lost\n") == "null"
        assert p.read_text(encoding="utf-8") == "# original\n"
        assert "NOT saved" in dv._title.text()
        recs = [r for r in caplog.records if "document save" in r.getMessage()]
        assert recs and recs[0].exc_info is not None and str(p) in recs[0].getMessage()
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="ferrodac.ui.docs"):
            assert dv.bridge.save(str(p), "# lost\n", "# saved\n") == '"# saved\\n"'
        assert p.read_text(encoding="utf-8") == "# saved\n"   # the hook failing
        assert dv._title.text() == "README.md"                # does not undo it
        assert any("post-save hook" in r.getMessage() for r in caplog.records)
    finally:
        dv.deleteLater()


# -- a doc switch never writes one document's text into another (P0.7) ----------

def _collab_stub():
    from types import SimpleNamespace
    noop = lambda *a, **k: None                       # noqa: E731
    return SimpleNamespace(doc_open=noop, doc_close=noop, doc_send_update=noop,
                           doc_send_awareness=noop, doc_send_snapshot=noop)


def _editor_text(qapp, dv):
    return _js(qapp, dv.view, "window.__doc ? window.__doc.text() : null")


@pytest.mark.ui
def test_doc_switch_while_collaborating_keeps_the_room_text_in_its_own_file(
        qapp, tmp_path):
    """Opening another doc while collaborating (the navigator, a project switch,
    the Open… picker) ends the session; the editor's final save of the room text
    reaches Qt only after ``open`` moved to the new file. It must land in the doc
    the session was on, never over the newly opened one, and the editor must
    show the new doc."""
    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    b.write_text("# doc B\n", encoding="utf-8")
    dv = _open_links_doc(tmp_path, "# doc A\n", name="a.md")
    try:
        _wait_html(qapp, dv.view, "doc A")
        dv.set_collab_target(_collab_stub(), "p::a.md")
        dv.start_collab()
        assert _pump(qapp, lambda: dv._collab_on)
        dv.bridge.collabSeed.emit(True, "", "alice")    # seed the room from "# doc A"
        assert _pump(qapp, lambda: _editor_text(qapp, dv) == "# doc A\n")
        assert _js_once(qapp, dv.view, "window.__doc.insert('live'); true") is True
        dv.open(str(b))                                 # e.g. a navigator click
        assert dv.path == str(b)
        _pump(qapp, lambda: False, 2.0)                 # the final save has landed
        assert b.read_text(encoding="utf-8") == "# doc B\n", \
            "the old room's text was written into the newly opened doc"
        assert a.read_text(encoding="utf-8") == "# doc A\nlive"
        assert _pump(qapp, lambda: _editor_text(qapp, dv) == "# doc B\n"), \
            _editor_text(qapp, dv)
        assert not dv._collab_on
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_doc_switch_saves_pending_solo_edits_to_their_own_file(qapp, tmp_path):
    """Opening another doc from Qt (not a preview link) while edits still wait on
    the 600 ms autosave debounce: the edits land in the doc they were typed in,
    the new doc keeps its text on disk, and the editor shows the new doc (not the
    old text under the new name)."""
    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    b.write_text("# doc B\n", encoding="utf-8")
    dv = _open_links_doc(tmp_path, "# doc A\n", name="a.md")
    try:
        _wait_html(qapp, dv.view, "doc A")
        assert _js_once(qapp, dv.view, "document.querySelector("
                        "'#toolbar [data-mode=split]').click(); true") is True
        assert _pump(qapp, lambda: _js(
            qapp, dv.view, "!!document.querySelector('.cm-editor')") is True)
        assert _js_once(qapp, dv.view, "window.__doc.insert('typed in A'); true") is True
        dv.open(str(b))                                 # inside the debounce
        # past the debounce (a hidden page's timers can fire up to ~1 s late)
        _pump(qapp, lambda: False, 2.5)
        assert b.read_text(encoding="utf-8") == "# doc B\n", \
            "doc A's pending edits were saved over the newly opened doc"
        assert a.read_text(encoding="utf-8") == "# doc A\ntyped in A"
        assert _pump(qapp, lambda: _editor_text(qapp, dv) == "# doc B\n"), \
            _editor_text(qapp, dv)
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_undo_after_a_doc_switch_cannot_bring_the_old_doc_back(qapp, tmp_path):
    """The new doc replaces the editor's state: Ctrl+Z right after a switch has
    nothing to undo, so it cannot put the previous doc's text into this one (whose
    autosave would then write it over the file)."""
    b = tmp_path / "b.md"
    b.write_text("# doc B\n", encoding="utf-8")
    dv = _open_links_doc(tmp_path, "# doc A\n", name="a.md")
    try:
        _wait_html(qapp, dv.view, "doc A")
        assert _js_once(qapp, dv.view, "document.querySelector("
                        "'#toolbar [data-mode=split]').click(); true") is True
        assert _pump(qapp, lambda: _js(
            qapp, dv.view, "!!document.querySelector('.cm-editor')") is True)
        dv.open(str(b))
        assert _pump(qapp, lambda: _editor_text(qapp, dv) == "# doc B\n")
        undo = ("(() => { const c = document.querySelector('.cm-content'); c.focus();"
                " c.dispatchEvent(new KeyboardEvent('keydown', {key: 'z', code: 'KeyZ',"
                " keyCode: 90, ctrlKey: true, bubbles: true, cancelable: true}));"
                " return window.__doc.text(); })()")
        assert _js_once(qapp, dv.view, undo) == "# doc B\n"
        _pump(qapp, lambda: False, 2.0)                 # past any autosave
        assert b.read_text(encoding="utf-8") == "# doc B\n"
        # the synthetic Ctrl+Z does undo a real edit (the probe above is live)
        assert _js_once(qapp, dv.view, "window.__doc.insert('x'); true") is True
        assert _js_once(qapp, dv.view, undo) == "# doc B\n"
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_a_save_lands_only_in_a_doc_the_view_showed(qapp, tmp_path, caplog):
    """A save names its doc: the open one is written; one this view showed before
    is written to ITS file (a late final save); any other key is refused, logged,
    and writes nothing; no key (nothing was open) writes nothing either."""
    import logging

    from ferrodac.ui.docs import DocView
    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    c = tmp_path / "c.md"
    for f, t in ((a, "A\n"), (b, "B\n"), (c, "C\n")):
        f.write_text(t, encoding="utf-8")
    dv = DocView()
    try:
        dv.open(str(a))
        dv.open(str(b))
        dv.bridge.save(str(b), "B\n", "B2\n")
        dv.bridge.save(str(a), "A\n", "A2\n")          # late, for the previous doc
        with caplog.at_level(logging.WARNING, logger="ferrodac.ui.docs"):
            dv.bridge.save(str(c), "C\n", "never\n")   # never shown here
            dv.bridge.save("", "", "never\n")
        assert b.read_text(encoding="utf-8") == "B2\n"
        assert a.read_text(encoding="utf-8") == "A2\n"
        assert c.read_text(encoding="utf-8") == "C\n"
        assert dv.path == str(b) and dv._title.text() == "b.md"
        assert sum("save refused" in r.getMessage() for r in caplog.records) == 1
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_editor_text_calls_refuse_a_doc_the_editor_does_not_hold(qapp, tmp_path):
    """The doc write service reads and applies through the editor, naming the doc
    it means: an editor holding another doc (a switch still in flight) answers
    "not ready" and is left untouched, so a report block cannot be built on, or
    land in, the wrong document."""
    dv = _open_links_doc(tmp_path, "# doc A\n", name="a.md")
    try:
        _wait_html(qapp, dv.view, "doc A")
        here = json.dumps(dv.path)
        other = json.dumps(str(tmp_path / "b.md"))
        assert _js_once(qapp, dv.view,
                        f"window.__ferrodac.currentText({here})") == "# doc A\n"
        nr = '{"notReady":true}'
        assert _js_once(qapp, dv.view, "JSON.stringify(window.__ferrodac"
                        f".currentText({other}))") == nr
        assert _js_once(qapp, dv.view, "JSON.stringify(window.__ferrodac"
                        f".applyText('X', {other}))") == nr
        assert _editor_text(qapp, dv) == "# doc A\n"
        got = {}
        dv.current_text(lambda r: got.__setitem__("v", r))
        assert _pump(qapp, lambda: "v" in got) and got["v"] == "# doc A\n"
    finally:
        dv.deleteLater()


@pytest.mark.ui
def test_doc_write_never_builds_on_a_not_ready_real_editor(qapp, tmp_path):
    """The REAL editor's "not ready" reply reaches Python as the sentinel dict (a
    JS object handed through runJavaScript arrives as "", which read as an EMPTY
    document: the report block was built on "" and, once the room's state landed,
    applied over the whole shared text). A collaborating view still awaiting the
    room's state is asked again, then the job ends NOT_PLACED, untouched."""
    from ferrodac.procedures import NOT_PLACED, docsection
    from ferrodac.ui.docs import DocWriteService
    a = tmp_path / "a.md"
    dv = _open_links_doc(tmp_path, "# doc A\n", name="a.md")
    try:
        _wait_html(qapp, dv.view, "doc A")
        dv.set_collab_target(_collab_stub(), "p::a.md")
        dv.start_collab()
        assert _pump(qapp, lambda: dv._collab_on)
        dv.bridge.collabSeed.emit(False, "", "bob")     # joined, awaiting the state
        replies = []
        assert _pump(qapp, lambda: dv.current_text(replies.append) or (
            replies and replies[-1] == {"notReady": True}))
        svc = DocWriteService()
        svc.REPLY_TIMEOUT_MS, svc.RETRY_MS, svc.VIEW_DEADLINE_MS = 2000, 50, 1500
        seen, got = [], []

        def mutate(t):
            seen.append(t)
            return docsection.upsert_block(t, "Pumpdown", "i:e", "BODY")
        svc.write(str(a), mutate, got.append)
        assert _pump(qapp, lambda: got, 10.0)
        assert got[0] is NOT_PLACED and seen == []
        assert a.read_text(encoding="utf-8") == "# doc A\n"
        assert _editor_text(qapp, dv) == ""             # the room text untouched
        # solo again: the same call reads the text (a plain str) and places it
        dv._stop_collab()
        assert _pump(qapp, lambda: _editor_text(qapp, dv) == "# doc A\n")
        got.clear()
        svc.write(str(a), mutate, got.append)
        assert _pump(qapp, lambda: got, 10.0)
        assert got[0] is not NOT_PLACED and seen == ["# doc A\n"]
        assert _pump(qapp, lambda: "BODY" in a.read_text(encoding="utf-8"))
    finally:
        dv._stop_collab()
        dv.deleteLater()


@pytest.mark.ui
@pytest.mark.parametrize("how", ["stop", "switch"])
def test_leaving_a_room_before_its_state_arrived_keeps_the_file(qapp, tmp_path, how):
    """Joining a warm room clears the editor until the room's state arrives. Left
    before that (Stop, or another doc opened), the view had no document: its empty
    text is NOT saved over the file, and the editor shows the file's text again."""
    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    b.write_text("# doc B\n", encoding="utf-8")
    dv = _open_links_doc(tmp_path, "# doc A\n", name="a.md")
    try:
        _wait_html(qapp, dv.view, "doc A")
        dv.set_collab_target(_collab_stub(), "p::a.md")
        dv.start_collab()
        assert _pump(qapp, lambda: dv._collab_on)
        dv.bridge.collabSeed.emit(False, "", "bob")     # joined, awaiting the state
        assert _pump(qapp, lambda: _editor_text(qapp, dv) == "")
        if how == "stop":
            dv._stop_collab()
            want = "# doc A\n"
        else:
            dv.open(str(b))
            want = "# doc B\n"
        assert _pump(qapp, lambda: _editor_text(qapp, dv) == want), \
            _editor_text(qapp, dv)
        _pump(qapp, lambda: False, 2.0)                 # past any autosave
        assert a.read_text(encoding="utf-8") == "# doc A\n"
        assert b.read_text(encoding="utf-8") == "# doc B\n"
    finally:
        dv._stop_collab()
        dv.deleteLater()


@pytest.mark.ui
def test_joining_a_room_right_after_typing_never_empties_the_file(qapp, tmp_path):
    """Typed, then joined a warm room within the 600 ms autosave debounce: the
    editor is cleared while the room's state is awaited, and the stale solo
    autosave then wrote that "" over the file (and as lastSynced, so leaving
    before the state arrived kept it empty). The typed text lands in the file
    before the join; leaving early puts it back in the editor."""
    a = tmp_path / "a.md"
    dv = _open_links_doc(tmp_path, "# doc A\n", name="a.md")
    try:
        _wait_html(qapp, dv.view, "doc A")
        assert _js_once(qapp, dv.view, "document.querySelector("
                        "'#toolbar [data-mode=split]').click(); true") is True
        assert _pump(qapp, lambda: _js(
            qapp, dv.view, "!!document.querySelector('.cm-editor')") is True)
        assert _js_once(qapp, dv.view, "window.__doc.insert('typed'); true") is True
        dv.set_collab_target(_collab_stub(), "p::a.md")
        dv.start_collab()
        assert _pump(qapp, lambda: dv._collab_on)
        dv.bridge.collabSeed.emit(False, "", "bob")     # joined, awaiting the state
        assert _pump(qapp, lambda: _editor_text(qapp, dv) == "")
        _pump(qapp, lambda: False, 2.0)                 # past the old debounce
        assert a.read_text(encoding="utf-8") == "# doc A\ntyped"
        dv._stop_collab()
        assert _pump(qapp, lambda: _editor_text(qapp, dv) == "# doc A\ntyped"), \
            _editor_text(qapp, dv)
        _pump(qapp, lambda: False, 1.0)
        assert a.read_text(encoding="utf-8") == "# doc A\ntyped"
    finally:
        dv._stop_collab()
        dv.deleteLater()


@pytest.mark.ui
def test_a_failed_late_save_of_the_previous_doc_is_named_as_that_doc(qapp, tmp_path,
                                                                     monkeypatch):
    """The final save of a.md reaching Qt after b.md was opened, and failing, set
    the header to "⚠ a.md — NOT saved" while b.md was shown, and marked b.md as
    the unsaved one. It now names a.md as the previous doc after b.md's name,
    until the next doc is opened; b.md's own saves are unaffected."""
    from ferrodac.ui import docwrite
    from ferrodac.ui.docs import DocView
    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    c = tmp_path / "c.md"
    for f in (a, b, c):
        f.write_text("x\n", encoding="utf-8")
    dv = DocView()
    try:
        dv.open(str(a))
        dv.open(str(b))
        with monkeypatch.context() as full:             # a.md cannot be written
            full.setattr(docwrite, "write_text_atomic", _disk_full)
            dv.bridge.save(str(a), "x\n", "late\n")
        title = dv._title.text()
        assert title.startswith("b.md") and "a.md (previous doc) — NOT saved" in title
        assert not dv._save_failed
        dv.bridge.save(str(b), "x\n", "B\n")            # b.md's own save: fine
        assert b.read_text(encoding="utf-8") == "B\n"
        assert "a.md (previous doc)" in dv._title.text()
        dv.open(str(c))
        assert dv._title.text() == "c.md"
    finally:
        dv.deleteLater()
