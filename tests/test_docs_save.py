"""Typing in a document while its file changes underneath: git brings a colleague's lines,
another program writes it, a live session goes on in it. With the real page, as most of it
is about what the page knows at which moment. The merge itself: test_docwrite.py."""

from __future__ import annotations

import json
import os
import random
import time

import pytest

pytest.importorskip("qtpy")
pytest.importorskip("qtpy.QtWebEngineWidgets")

from ferrodac.ui import docwrite  # noqa: E402

pytestmark = pytest.mark.ui

BASE = "# Run 7\n\npressure 1e-6\n\nleak found\n\ndone\n"


class Page:
    """A view on a document, and what people do with it."""

    def __init__(self, qapp, path, split=True):
        from ferrodac.ui.docs import DocView
        self.qapp, self.path = qapp, path
        self.dv = DocView()
        self.dv.resize(720, 420)
        self.dv.open(str(path))
        self.dv.show()                                  # (a hidden page's timers are slow)
        if split:
            assert self.until(lambda: self.dv.js_ready and self.js("!!window.__doc")
                              and self.text == self.disk)
            self.js("document.querySelector('#toolbar [data-mode=split]').click()")

    def js(self, code):
        out: list = []
        self.dv.view.page().runJavaScript(
            f"JSON.stringify([(() => {{ {code if 'return' in code else 'return ' + code} }})()])",
            out.append)
        assert self.until(lambda: out, 15), code
        return json.loads(out[0])[0]

    def pump(self, seconds):
        self.until(lambda: False, seconds)

    def until(self, done, timeout=10.0):
        end = time.monotonic() + timeout
        while not done():
            if time.monotonic() > end:
                return False
            self.qapp.processEvents()
            time.sleep(0.002)
        return True

    @property
    def text(self):
        return self.js("window.__doc.text()")

    @property
    def disk(self):
        return self.path.read_bytes().decode("utf-8").replace("\r\n", "\n")

    @property
    def header(self):
        return self.dv._title.text()

    def put(self, text, ends="\n"):
        """The file changes, as git and most editors do it."""
        new = self.path.with_name(self.path.name + ".new")
        new.write_bytes(text.replace("\n", ends).encode("utf-8"))
        os.replace(new, self.path)

    def type_at(self, after, s):
        """Click behind ``after`` and type ``s``."""
        self.js(f"window.__doc.cursor(window.__doc.text().indexOf({json.dumps(after)})"
                f" + {len(after)}); window.__doc.type({json.dumps(s)}); return true")

    def settled(self):
        """All is saved, and page and file hold the same."""
        return self.until(lambda: self.disk == self.text and self.js(
            "document.getElementById('status').textContent") in ("saved", ""))

    def busy(self, seconds):
        """The page does not come to anything for a while. (Nobody waits for it here.)"""
        self.dv.view.page().runJavaScript(
            f"{{ const end = Date.now() + {seconds * 1000}; while (Date.now() < end); }}")


@pytest.fixture
def page(qapp, tmp_path):
    """page(text) -> a Page on a document of a project that has a git remote."""
    (tmp_path / "project.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text('[remote "origin"]\n', encoding="utf-8")
    (tmp_path / "docs").mkdir()
    opened: list = []

    def make(text=BASE, name="run.md", ends="\n", **kw):
        path = tmp_path / "docs" / name
        if text is not None:
            path.write_bytes(text.replace("\n", ends).encode("utf-8"))
        opened.append(Page(qapp, path, **kw))
        return opened[-1]
    yield make
    from qtpy import QtWidgets
    left = QtWidgets.QApplication.allWidgets()
    for p in opened:
        if p.dv in left:
            p.dv._stop_collab()
            p.dv.hide()
            p.dv.deleteLater()
    qapp.processEvents()


def _copies(tmp_path):
    return [p.read_bytes().decode("utf-8")
            for p in sorted((tmp_path / "conflicts").rglob("*")) if p.is_file()]


# --- typing while the file changes ------------------------------------------------------------------

def test_lines_that_come_in_while_somebody_types(page, tmp_path):
    """One letter after the other, for some seconds, and every now and then git brings lines
    of Bob, above and below. All of both is in the file and on the page, and nobody's cursor
    jumps: the letters are one line."""
    p = page()
    words = "the leak is at the lower valve, we close it and wait until it is dry again"
    p.type_at("leak found", "\n")
    by_bob, rnd = [], random.Random(1)
    for n, letter in enumerate(words):
        p.js(f"window.__doc.type({json.dumps(letter)}); return true")
        p.pump(0.7 if n % 16 == 15 else 0.03)           # (pauses, in which it is saved)
        if n % 8 == 3:
            by_bob.append(f"Bob {n}")
            at = rnd.choice(["# Run 7\n", "done\n"])
            p.put(p.disk.replace(at, f"{at}\n{by_bob[-1]}\n"))
    assert p.settled()
    lines = p.disk.split("\n")
    assert lines.count(words) == 1, p.disk
    assert sorted(x for x in lines if x.startswith("Bob")) == sorted(by_bob)
    assert [x for x in lines if x and x != words and x not in by_bob] == [
        x for x in BASE.split("\n") if x]
    assert _copies(tmp_path) == []


def test_the_same_line_on_both_sides(page, tmp_path):
    p = page()
    p.type_at("1e-6", "2")
    theirs = BASE.replace("1e-6", "3e-6").replace("# Run 7", "# Run 7, by Bob")
    p.put(theirs)
    assert p.settled()
    assert p.disk == BASE.replace("1e-6", "1e-62").replace("# Run 7", "# Run 7, by Bob")
    assert _copies(tmp_path) == [theirs]
    assert "another version is in conflicts/" in p.header
    assert str(tmp_path / "conflicts") in p.dv._title.toolTip()
    p.type_at("done", " now")                           # and that was that
    assert p.settled() and len(_copies(tmp_path)) == 1
    p.dv.open(str(p.path))
    assert p.header == "run.md"


@pytest.mark.parametrize("typed", [False, True])
def test_undo_takes_back_only_what_was_typed_here(page, typed):
    """A colleague's lines on the page are no step of the editor's history: an undo that
    took them out would take them out of the file, too."""
    p = page()
    if typed:
        p.type_at("leak found", " here")
        assert p.settled()
    p.put(p.disk.replace("done\n", "done\nby Bob\n"))
    assert p.until(lambda: "by Bob" in p.text)
    for _ in range(3):
        p.js("""const c = document.querySelector('.cm-content'); c.focus();
                c.dispatchEvent(new KeyboardEvent('keydown', {key: 'z', code: 'KeyZ',
                    keyCode: 90, ctrlKey: true, bubbles: true, cancelable: true}));
                return true""")
    want = BASE.replace("done\n", "done\nby Bob\n")
    assert p.text == want
    assert p.settled() and p.disk == want


def test_two_views_of_one_document(page):
    """The document in the panel and in its own window: they meet in the file."""
    a, b = page(), page(None)
    for n in range(6):
        a.type_at("leak found", f" a{n}")
        b.type_at("# Run 7", f" b{n}")
        a.pump(random.Random(n).random())
    assert a.settled() and b.settled() and a.text == b.text
    got = a.text
    assert all(got.count(f" {who}{n}") == 1 for who in "ab" for n in range(6)), got


@pytest.mark.parametrize("ends", ["\r\n", "\n"])
def test_a_document_from_windows(page, ends):
    p = page(ends=ends)
    was = p.path.stat().st_mtime_ns
    p.pump(0.8)
    assert p.path.stat().st_mtime_ns == was             # (looking at it changes nothing)
    p.type_at("leak found", " here")
    p.put(BASE.replace("done\n", "done\nby Bob\n"), ends=ends)
    want = BASE.replace("leak found", "leak found here").replace("done\n", "done\nby Bob\n")
    assert p.settled() and p.text == want
    assert p.path.read_bytes() == want.replace("\n", ends).encode()


def test_a_long_document(page):
    """5,000 lines. Neither the window nor the page stands still for long."""
    base = "\n".join(f"line {i}" for i in range(5000)) + "\n"
    p = page(base)
    took: list = []
    save = p.dv.bridge.on_save

    def timed(*a):
        start = time.perf_counter()
        got = save(*a)
        took.append(time.perf_counter() - start)
        return got
    p.dv.bridge.on_save = timed
    p.type_at("line 2500", " typed")
    theirs = base
    for i in range(100, 5000, 700):
        theirs = theirs.replace(f"line {i}\n", f"line {i} by Bob\n")
    p.put(theirs)
    assert p.settled()
    assert p.text == theirs.replace("line 2500\n", "line 2500 typed\n")
    assert 0 < max(took) < 0.5, took
    ms = p.js("const a = window.__doc.text(), b = a.replaceAll('line 4', 'by Bob 4');"
              "const t = performance.now(); window.__doc.changesBetween(a, b);"
              "return performance.now() - t")
    assert ms < 300


# --- the page and Qt are not at the same place ------------------------------------------------------

def test_a_slow_page(page):
    """The page has typed text and is busy. The file changes twice until it gets on."""
    p = page()
    p.type_at("leak found", " here")
    p.busy(1.2)
    p.put(BASE.replace("# Run 7\n", "# Run 7\n\nBob 1\n"))
    p.pump(0.4)
    p.put(BASE.replace("# Run 7\n", "# Run 7\n\nBob 1\n").replace("done\n", "done\nBob 2\n"))
    assert p.settled()
    assert p.disk == ("# Run 7\n\nBob 1\n\npressure 1e-6\n\nleak found here\n\ndone\nBob 2\n")


def test_a_file_that_was_read_before_the_save_and_arrives_after_it(page):
    """Qt has read the file and tells the page, while the page's save is on its way. What it
    tells is older than what was typed: the page must not go back to it."""
    p = page()
    p.type_at("leak found", " here")
    p.js("window.__texts = []; const c = document.querySelector('.cm-content');"
         "new MutationObserver(() => window.__texts.push(window.__doc.text()))"
         ".observe(c, {childList: true, subtree: true, characterData: true}); return true")
    p.dv.view.page().runJavaScript("window.__ferrodac.finish()")
    p.put(BASE.replace("done\n", "done\nby Bob\n"))
    p.dv._reload()                                      # (before the save is looked at)
    assert p.settled()
    assert p.disk == BASE.replace("found", "found here").replace("done\n", "done\nby Bob\n")
    seen = p.js("window.__texts")
    assert seen and all("leak found here" in x for x in seen), seen
    assert p.js("window.__doc.cursor()") == p.text.index(" here") + 5


def test_the_file_changes_before_the_page_is_there(page):
    p = page(split=False)
    p.put(BASE + "by Bob\n")
    assert p.until(lambda: p.dv.js_ready)
    assert p.until(lambda: p.text == BASE + "by Bob\n")
    p.type_at("leak found", " here")
    assert p.settled() and p.disk == BASE.replace("found", "found here") + "by Bob\n"


def test_another_document_right_after_typing(page, tmp_path):
    p, other = page(), tmp_path / "docs" / "other.md"
    other.write_text("# other\n", encoding="utf-8", newline="")
    p.type_at("leak found", " here")
    p.put(BASE + "by Bob\n")
    p.dv.open(str(other))
    want = BASE.replace("found", "found here") + "by Bob\n"
    assert p.until(lambda: p.disk == want), p.disk
    assert p.until(lambda: p.text == "# other\n")
    p.pump(1.0)
    assert p.disk == want and other.read_text(encoding="utf-8") == "# other\n"
    p.dv.open(str(p.path))                              # and back: there it is
    assert p.until(lambda: p.text == want)


# --- closing ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["window", "panel", "app"])
def test_closed_right_after_typing(page, qapp, how):
    """What waits for a pause in the typing is saved, and Bob's line is in it, too. The
    view goes when it has done that."""
    from ferrodac.ui.docs import save_open_documents
    from qtpy import QtWidgets
    p = page()
    p.type_at("leak found", " here")
    p.put(BASE + "by Bob\n")
    want = BASE.replace("found", "found here") + "by Bob\n"
    if how == "app":
        save_open_documents()                           # (waits itself)
        assert p.disk == want
        return
    p.dv.close() if how == "window" else p.dv.let_go()
    assert not p.dv.isVisible()
    assert p.until(lambda: p.disk == want), p.disk
    assert p.until(lambda: p.dv not in QtWidgets.QApplication.allWidgets())


def test_a_panel_that_is_removed_saves_first(page, qapp):
    from ferrodac.ui.panels import DocPanel
    from qtpy.QtCore import QEvent
    p = page()
    panel = DocPanel()
    panel.resize(600, 400)
    panel.show()
    panel.open(str(p.path))
    look = Page.__new__(Page)
    look.qapp, look.path, look.dv = qapp, p.path, panel._view
    assert look.until(lambda: look.dv.js_ready and look.js("!!window.__doc")
                      and look.text == BASE)
    look.type_at("leak found", " here")
    panel.cleanup()
    panel.deleteLater()
    qapp.sendPostedEvents(panel, QEvent.DeferredDelete)      # (it is gone at once)
    assert p.until(lambda: p.disk == BASE.replace("found", "found here")), p.disk


def test_the_app_closes_though_a_page_does_not_answer(page):
    from ferrodac.ui.docs import save_open_documents
    p = page()
    p.busy(4)
    start = time.monotonic()
    save_open_documents()
    assert time.monotonic() - start < 2


# --- the file is gone, or cannot be written ---------------------------------------------------------

def test_a_document_that_is_deleted_meanwhile(page):
    """The page keeps what it shows, and the file stays deleted until somebody writes in
    the document: then it is whole again."""
    p = page()
    os.remove(p.path)
    assert p.until(lambda: "deleted" in p.header)
    p.pump(1.0)
    assert not p.path.exists() and p.text == BASE
    p.type_at("leak found", " here")
    assert p.until(p.path.exists) and p.settled()
    assert p.disk == BASE.replace("found", "found here") and p.header == "run.md"


@pytest.mark.parametrize("back", ["", BASE + "by Bob\n"])
def test_deleted_while_somebody_types(page, back):
    p = page()
    p.type_at("leak found", " here")
    os.remove(p.path)
    if back:                                            # and it comes back
        p.pump(0.1)
        p.put(back)
    assert p.until(p.path.exists) and p.settled()
    assert p.disk == (back or BASE).replace("found", "found here")
    assert p.header == "run.md"


@pytest.mark.parametrize("then", ["types on", "waits", "closes"])
def test_a_save_that_failed_is_made_up_for(page, monkeypatch, then):
    """The disk is full, or another program holds the file. The page has gone on from the
    text that is not in the file: the next save has that, too, and Bob's line stays."""
    p = page()
    p.type_at("leak found", " here")

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as disk:
        disk.setattr(docwrite, "write_text_atomic", full)
        assert p.until(lambda: "NOT saved" in p.header)
    assert p.disk == BASE
    p.put(BASE.replace("done\n", "done\nby Bob\n"))
    want = BASE.replace("found", "found here").replace("done\n", "done\nby Bob\n")
    if then == "types on":
        p.type_at("# Run 7", "!")
        want = want.replace("# Run 7", "# Run 7!")
    elif then == "closes":
        p.dv.close()
        assert p.until(lambda: p.disk == want, 2), p.disk
        return
    assert p.until(lambda: p.disk == want), p.disk
    assert p.settled() and p.header == "run.md" and p.text == want


def test_what_did_not_get_there_is_no_base_of_the_text_that_is_read_anew(page, tmp_path,
                                                                         monkeypatch):
    """After the failure somebody opens another document and comes back. The page has what the
    file holds, with a line of Bob's; if that is deleted, it is gone, as it says."""
    p, other = page(), tmp_path / "docs" / "other.md"
    other.write_text("# other\n", encoding="utf-8")
    p.type_at("leak found", " here")

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as disk:
        disk.setattr(docwrite, "write_text_atomic", full)
        assert p.until(lambda: "NOT saved" in p.header)
        p.dv.open(str(other))
        assert p.until(lambda: p.text == "# other\n")
    p.put(BASE.replace("done\n", "by Bob: 3e-6\ndone\n"))
    p.dv.open(str(p.path))
    assert p.until(lambda: "by Bob" in p.text)
    p.js(f"window.__ferrodac.applyText({json.dumps(BASE)}, {json.dumps(str(p.path))}); return true")
    assert p.until(lambda: p.disk == BASE) and p.settled()
    p.pump(0.3)
    assert p.disk == p.text == BASE and not _copies(tmp_path)


def test_a_document_that_is_renamed_right_after_typing(page, tmp_path):
    p = page()
    p.type_at("leak found", " here")
    new = tmp_path / "docs" / "run 7.md"
    os.replace(p.path, new)
    p.dv.moved(str(p.path), str(new))
    old, p.path = p.path, new
    assert p.until(lambda: "here" in p.disk) and p.settled()
    assert p.disk == BASE.replace("found", "found here") and not old.exists()
    p.type_at("# Run 7", "!")                           # (it is open under the new name)
    assert p.settled() and "# Run 7!" in p.disk and not old.exists()
    assert p.header == "run 7.md"


# --- a live session ---------------------------------------------------------------------------------

class Room:
    """What a view sees of the hub: everybody gets what one of them sends."""

    def __init__(self, *views):
        self.views = [v.dv.bridge for v in views]
        self.sent = 0

    def doc_send_update(self, _doc, update, _all=False, sender=None):
        self.sent += 1
        for v in self.views:
            if v is not sender:
                v.collabUpdate.emit(update)

    def doc_open(self, *_a, **_k):
        pass

    doc_close = doc_send_awareness = doc_send_snapshot = doc_open


def _join(p, room, seed):
    p.dv.set_collab_target(room, "p::run.md")
    p.dv.start_collab()
    p.dv.bridge.collabSeed.emit(seed, "", "anna@lab")
    if not seed:
        assert p.until(lambda: p.text == "")
        room.views[0].collabRequestState.emit()         # (what the hub kept of the room)
    p.until(lambda: p.text != "")


def _offered(p):
    return p.js("!document.getElementById('reload').hidden")


def test_the_session_and_what_git_brings(page):
    """The file has both. The session does not take it in by itself: every member would,
    and the lines would be there once for each. One of them can, with the button."""
    a, b = page(), page(None, name="run.md")
    b.path = a.path.with_name("other bench.md")         # (each bench has its own folder)
    b.put(BASE)
    b.dv.open(str(b.path))
    assert b.until(lambda: b.text == BASE)
    room = Room(a, b)
    _join(a, room, True)
    _join(b, room, False)
    a.type_at("leak found", " here")
    for p in (a, b):
        assert p.until(lambda p=p: "here" in p.disk), p.disk
        assert not _offered(p)                          # (a save is no news)
    here = BASE.replace("found", "found here")
    a.put(here.replace("# Run 7\n", "# Run 7\n\nby Bob\n"))
    assert a.until(lambda: _offered(a))
    b.type_at("done", " now")
    want = here.replace("done", "done now")
    assert a.until(lambda: "done now" in a.disk)
    assert a.disk == want.replace("# Run 7\n", "# Run 7\n\nby Bob\n")
    assert a.text == b.text == want and _offered(a) and not _offered(b)
    a.js("document.getElementById('reload').click()")
    for p in (a, b):
        assert p.until(lambda p=p: p.text == p.disk == want.replace(
            "# Run 7\n", "# Run 7\n\nby Bob\n")), (p.text, p.disk)
    assert not _offered(a)


def test_typed_at_the_moment_of_the_reload(page):
    p = page()
    _join(p, Room(p), True)
    p.put(BASE + "by Bob\n")
    assert p.until(lambda: _offered(p))
    p.js("document.getElementById('reload').click();"
         "window.__doc.cursor(0); window.__doc.type('typed'); return true")
    assert p.until(lambda: p.text == p.disk == "typed" + BASE + "by Bob\n"), (p.text, p.disk)


def test_who_leaves_the_session_sees_what_git_brought(page):
    p = page()
    _join(p, Room(p), True)
    p.type_at("leak found", " here")
    p.put(BASE + "by Bob\n")
    p.pump(0.2)
    p.dv._stop_collab()
    want = BASE.replace("found", "found here") + "by Bob\n"
    assert p.settled() and p.text == want
    p.type_at("# Run 7", "!")                           # alone again, and that works as ever
    assert p.settled() and p.disk == want.replace("# Run 7", "# Run 7!")


@pytest.mark.parametrize("typed", [False, True])
def test_a_session_that_knows_less_than_the_file(page, typed):
    """The hub keeps the text of the last session. Bob has worked on the document since,
    without one. (Up to 1.4.6 the old text went over his as soon as somebody joined.)"""
    old = page(BASE, name="other bench.md")
    p = page(BASE.replace("1e-6", "2e-6") + "by Bob\n")
    room = Room(old, p)
    _join(old, room, True)
    _join(p, room, False)
    assert p.text == BASE
    if typed:
        p.type_at("leak found", " here")
    p.pump(1.5)
    want = BASE.replace("1e-6", "2e-6") + "by Bob\n"
    want = want.replace("found", "found here") if typed else want
    assert p.disk == want
    assert _offered(p)
    p.js("document.getElementById('reload').click()")
    assert p.until(lambda: p.text == old.text == want), (p.text, old.text)


def test_typed_while_the_room_s_text_is_on_its_way(page):
    """The other members type on at that moment. None of it is a change made here."""
    old = page(BASE + "said in the session\n", name="other bench.md")
    p = page(BASE.replace("1e-6", "2e-6"))
    room = Room(old, p)
    _join(old, room, True)
    _join(p, room, False)
    old.type_at("done", " now")
    assert p.until(lambda: "done now" in p.text)
    p.type_at("leak found", " here")
    want = BASE.replace("1e-6", "2e-6").replace("found", "found here")
    assert p.until(lambda: "here" in p.disk)
    assert p.disk in (want, want.replace("done", "done now"),
                      want.replace("done", "done now") + "said in the session\n"), p.disk
    assert "2e-6" in p.disk


# --- what makes one text of the other ---------------------------------------------------------------

def test_the_changes_make_the_one_text_of_the_other(page):
    """For the editor and for a session: many small changes, in order, none within an emoji,
    and nothing touched that is the same in both."""
    p = page("x\n")
    pairs, rnd = [], random.Random(3)
    # (the second one begins like the first, the third one ends like it: half of it is the same)
    faces = ["leak \U0001f642", "leak \U0001f643", "leak \U0001fa42"]
    alphabet = ["", "", "a", "b", *faces, "a\U0001f642", "line", "line 2", "Prüfstand"]
    for _ in range(400):
        a = [rnd.choice(alphabet) for _ in range(rnd.randint(0, 12))]
        b = [x for x in a if rnd.random() < 0.8]
        for _ in range(rnd.randint(0, 3)):
            b.insert(rnd.randint(0, len(b)), rnd.choice(alphabet))
        pairs.append(["\n".join(a), "\n".join(b)])
    wrong = p.js(f"""
        const half = (s) => /[\\ud800-\\udbff]$|^[\\udc00-\\udfff]/.test(s);
        return {json.dumps(pairs)}.filter(([a, b]) => {{
            let out = "", at = 0, ok = true;
            for (const c of window.__doc.changesBetween(a, b)) {{
                ok = ok && c.from >= at && c.to >= c.from && !half(c.insert)
                    && !half(a.slice(c.from, c.to)) && a.slice(c.from, c.to) !== c.insert;
                out += a.slice(at, c.from) + c.insert;
                at = c.to;
            }}
            return !ok || out + a.slice(at) !== b;
        }})""")
    assert wrong == []
    got = p.js("window.__doc.changesBetween('a\\nb\\nc\\nd\\n', 'x\\na\\nb\\nc!\\nd\\n')")
    assert got == [{"from": 0, "to": 0, "insert": "x\n"}, {"from": 5, "to": 5, "insert": "!"}]
