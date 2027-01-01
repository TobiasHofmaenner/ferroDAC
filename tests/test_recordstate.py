"""``core/recordstate``: hub records on the real disk. What is safe when the power goes, a disk
that refuses, files that cannot be replaced or read, notes that are damaged, names and paths
that lead somewhere else. (Exchanges between benches: test_record_exchange.py.)"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import pytest

from ferrodac.core import gitnotes
from ferrodac.core import recordmerge as R
from ferrodac.core import recordstate as S
from ferrodac.core.projectlock import LockTimeout, project_lock
from ferrodac.core.sharedstate import Side, conflicts
from tests.fleet.contents import PID, T0, first_record, iso, layout_doc, open_marks, panel
from tests.fleet.disk import Disk
from tests.fleet.sim import wire

MAIN, SECOND = "layouts/Main.json", "layouts/Second.json"


# --- one bench on a disk, and a hub --------------------------------------------------------------

class Pc:
    """The app on one PC, without the app: a hub cache with one project in it. ``hub`` is the
    hub's record; the answer to a publish comes at once."""

    def __init__(self, root, rec=None):
        self.hub = wire(rec or first_record())
        self.folder = os.path.join(str(root), "cache", PID)
        os.makedirs(os.path.join(self.folder, ".git"))
        self.store = S.RecordStore(self.folder)
        self.store.backed_up = lambda: True
        self.write(R.documents(self.hub))
        # (as 1.4.x has noted it)
        self.store.write("applied", {"version": self.hub["version"], "at": T0,
                                     "record": self.hub})
        self.done, self.sent = [], lambda: None

    def write(self, files):
        for rel, raw in files.items():
            path = os.path.join(self.folder, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if raw is None:
                os.remove(path)
            else:
                with open(path, "wb") as fh:
                    fh.write(raw)

    def files(self):
        return self.store.read()

    def layout(self, change, rel=MAIN):
        """Somebody changes a layout: ``change(its panels)``."""
        doc = json.loads(self.files()[rel])
        change(doc["layout"]["panels"])
        self.write({rel: json.dumps(doc, indent=2).encode()})

    def start(self):
        self.now = T0
        self.records = S.ProjectRecords(
            self.store, Side(by="me", bench="here"), lambda: self.now, random.Random(1),
            lambda: self.now)
        return self.records

    def connect(self):
        self.records.link(True)
        self.records.heard(self.hub)
        self.settle()

    def settle(self):
        """Until nothing is left to do."""
        for _ in range(40):
            self.done.append(done := self.records.work())
            if done.send:
                self.sent()
                if done.send["version"] > self.hub["version"]:
                    self.hub = wire(done.send)
                self.records.heard(self.hub)
            elif done.again is None:
                return
            else:
                self.now = max(self.now, done.again)
        raise AssertionError("it does not end")

    def notes(self):
        return {n.rpartition(".")[2] for n in os.listdir(os.path.dirname(self.folder))
                if n.startswith(PID + ".")}


@pytest.fixture
def pc(tmp_path):
    return Pc(tmp_path)


def by_colleague(rec, change=None, **more):
    """The next record of the hub: a colleague has changed something."""
    layouts = dict(rec["layouts"])
    if change:
        doc = json.loads(layouts["Main"])
        change(doc["layout"]["panels"])
        layouts["Main"] = json.dumps(doc, indent=2)
    return wire({**rec, "layouts": layouts, "version": rec["version"] + 1,
                 "modified": "2026-12-25T10:00:00+00:00", **more})


def titles(files, rel=MAIN):
    raw = files[rel] if rel in files else files["layouts"][rel[8:-5]]
    return {p["state"]["ylabel"]: p["title"] for p in json.loads(raw)["layout"]["panels"]}


# --- the power goes, or the disk refuses ------------------------------------------------------------

def both_changed(root):
    """A bench comes back with edits of its own, and the hub has a newer record. Everything
    a take-in does happens at once: a file that comes, one that goes, one that is merged with
    a question, a reading that gets a new id and has its name in another file, a layout that
    cannot be read."""
    rec = first_record()
    rec["layouts"]["Damaged"] = rec["layouts"]["Second"]
    pc = Pc(root, rec)

    def reading(text, name):                # both have added one, with the same id
        doc = json.loads(text)
        doc["layout"]["detectors"] = [
            {"id": "det1", "name": name, "sink": "image-1", "roi": [len(name), 2, 3, 4]}]
        return json.dumps(doc, indent=2)

    def ours(panels):
        panels[0]["title"] = "from here"
        panels.append(panel("chart-9", "bHere", "new here"))
    pc.layout(ours)
    pc.write({"sources.json": b'{"sources": [{"key": "s0"}, {"key": "s1"}, {"key": "s9"}]}',
              "layouts/Damaged.json": b'{"half',
              MAIN: reading(pc.files()[MAIN], "ours").encode(),
              "source_names.json": b'{"names": {"cv/det1": "Water"}}'})
    pc.store.write("offline", {"base": rec["version"], "at": T0})

    def theirs(panels):
        panels[0]["title"] = "from there"
        panels.append(panel("chart-9", "bThere", "new there"))
        del panels[2]
    layouts = json.loads(json.dumps(pc.hub["layouts"]))
    del layouts["Second"]
    layouts["New"] = json.dumps(layout_doc([panel("chart-1", "bNew", "t")]))
    layouts["Damaged"] = layouts["New"].replace("bNew", "bRepaired")
    layouts["Main"] = reading(layouts["Main"], "theirs")
    pc.hub = by_colleague({**pc.hub, "layouts": layouts}, theirs, name="renamed there",
                          modified=iso(T0 - 100))       # (the later one gets the new id: ours)
    return pc


def said(rec):
    """A record without what is another one each time."""
    docs = {rel: json.loads(raw) for rel, raw in R.documents(rec).items()}
    docs["project.json"].pop("version")
    return re.sub(r'"(at|ref)": [^,}]+', '"at": 0', json.dumps(docs, sort_keys=True))


def check_both_changed(pc):
    assert not R.news(pc.files(), pc.hub, True)
    t = titles(pc.hub)
    assert (t.get("bHere"), t.get("bThere")) == ("new here", "new there") and "bMain3" not in t
    assert len(t) == 5
    names = {f"cv/{d['id']}": d["name"]
             for d in json.loads(pc.hub["layouts"]["Main"])["layout"]["detectors"]}
    (key, name), = json.loads(pc.files()["source_names.json"])["names"].items()
    assert sorted(names.values()) == ["ours", "theirs"]
    assert (names.get(key), name) == ("ours", "Water") and key != "cv/det1"
    (_rel, question), = open_marks(R.documents(pc.hub))
    assert "from here" in str(question) and "from there" in str(question)
    assert pc.hub["name"] == "renamed there"
    assert pc.hub["sources"] == ["s0", "s1", "s9"]
    assert sorted(pc.hub["layouts"]) == ["Damaged", "Main", "New"]
    assert "bRepaired" in pc.hub["layouts"]["Damaged"]
    aside = os.path.join(pc.folder, ".git", "ferrodac", "aside")
    kept = [os.path.join(aside, n) for n in os.listdir(aside) if not n.endswith(".tmp")]
    assert [open(path, "rb").read() for path in kept] == [b'{"half']


def own_edit(pc, change):
    pc.layout(change)
    pc.store.write("offline", {"base": 5, "at": T0})


def made_here(root):
    """No hub has answered yet, and a colleague was faster than our second edit."""
    pc = Pc(root)
    pc.store.write("sent", pc.hub)
    pc.store.write("applied", {"version": 0, "record": {}, "app": R.VERSION})
    own_edit(pc, lambda ps: ps.append(panel("chart-9", "bHere", "new here")))
    pc.hub = by_colleague(pc.hub, lambda ps: ps[1].update(title="theirs"))
    return pc


def answer_lost(root):
    """The hub has our new chart, a colleague's edit on top, and the chart has changed here."""
    pc = Pc(root)
    pc.layout(lambda ps: ps.append(panel("chart-9", "bHere", "new here")))
    sent = R.record_of(pc.files(), pc.hub, 6, iso(T0))
    pc.store.write("sent", sent)
    pc.store.write("applied", {"version": 5, "record": pc.hub, "app": R.VERSION})
    own_edit(pc, lambda ps: ps[-1].update(title="renamed here"))
    pc.hub = by_colleague(wire(sent), lambda ps: ps[1].update(title="theirs"))
    return pc


def base_apart(root):
    """The next merge starts from something else than the record: a chart and a layout that were
    deleted there stay, because they were changed here, and one layout this PC cannot have."""
    pc = Pc(root)
    pc.write({SECOND: pc.files()[SECOND].replace(b"tSecond1", b"changed here")})
    own_edit(pc, lambda ps: (ps[0].update(title="kept"), ps[1].update(title="mine")))
    pc.hub = by_colleague({**pc.hub, "layouts": {
        "Main": pc.hub["layouts"]["Main"], "ä" * 200: pc.hub["layouts"]["Main"]}},
        lambda ps: ps.pop(0))
    return pc


def check(pc, prepare, result):
    if prepare is both_changed:
        check_both_changed(pc)
    assert said(pc.hub) == result
    assert not pc.notes() & {"taking", "sent", "offline"} and not pc.records.busy
    assert set(R.news(pc.files(), pc.hub)) <= pc.records.absent     # everybody has the same


def cut_everywhere(prepare, root, **like):
    """The power goes before every step on the disk, and again before every step of what
    follows, as often as one likes: every state the disk can be left in is started from once.
    The hub may have our publish by then, or not. Returns how many states there are."""
    pc = prepare(root)
    result, states = None, 0
    with Disk(root, **like) as disk:
        todo, seen = [(dict(disk.safe), pc.hub)], set()

        def left_like_this():
            for files in disk.outcomes():
                key = json.dumps([pc.hub["version"], pc.hub["layouts"], sorted(
                    (path, raw.decode()) for path, raw in files.items() if not path.endswith(
                        ".tmp") and os.path.join("ferrodac", "taking") not in path)])
                if key not in seen:
                    seen.add(key)
                    todo.append((files, pc.hub))

        while todo:
            files, pc.hub = todo.pop()
            states += 1
            disk.before_step = pc.sent = lambda: None
            disk.power_back(files)
            disk.before_step = pc.sent = left_like_this     # (sent: the hub never gets it)
            pc.start()
            pc.connect()
            result = result or said(pc.hub)
            check(pc, prepare, result)
    return states


SITUATIONS = [both_changed, made_here, answer_lost, base_apart]


@pytest.mark.parametrize("prepare", SITUATIONS)
def test_the_same_comes_out_wherever_the_power_goes(tmp_path, prepare):
    assert cut_everywhere(prepare, tmp_path) > 30


@pytest.mark.parametrize("prepare", SITUATIONS)
def test_and_so_it_does_on_windows(tmp_path, monkeypatch, prepare):
    monkeypatch.setattr(S, "_names_on_disk", lambda folder: None)
    assert cut_everywhere(prepare, tmp_path, ordered=True) > 30


@pytest.mark.parametrize("what", ["the files", "the folders", "the journal", "what is put aside",
                                  "the base"])
def test_and_that_would_notice_what_is_not_safe(tmp_path, monkeypatch, what):
    prepare = both_changed
    if what == "the files":
        monkeypatch.setattr(S, "_on_disk", lambda path: None)
    elif what == "the folders":
        if sys.platform == "win32":
            pytest.skip("they cannot be flushed there, and need not")
        flush = S._names_on_disk
        monkeypatch.setattr(S, "_names_on_disk", lambda folder: (
            None if os.path.basename(folder) == "layouts" else flush(folder)))
    elif what == "the journal":
        write = S.RecordStore.write
        monkeypatch.setattr(S.RecordStore, "begin", lambda self, job: None)
        monkeypatch.setattr(S.RecordStore, "write", lambda self, kind, data: (
            None if kind == "taking" else write(self, kind, data)))
    elif what == "the base":
        if sys.platform == "win32":
            pytest.skip("that disk can have the name")
        prepare = base_apart
        monkeypatch.setattr(S, "_IN_ORDER", ("applied", "sent", "taking"))
    else:
        monkeypatch.setattr(S.RecordStore, "keep", lambda self, rel, data: "")
    with pytest.raises((AssertionError, FileNotFoundError, ValueError)):
        cut_everywhere(prepare, tmp_path)


@pytest.mark.parametrize("prepare", SITUATIONS)
def test_the_same_comes_out_whenever_the_disk_refuses(tmp_path, prepare):
    """Each step fails once, or it and the eleven after it. The app goes on running."""
    pc = prepare(tmp_path)
    hub, result = pc.hub, None
    with Disk(tmp_path) as disk:
        before, k, n = dict(disk.safe), 0, 1
        while k < n:
            for many in (1, 12):
                disk.power_back(before)
                pc.hub, pc.done = hub, []
                pc.start()
                disk.steps.clear()
                disk.refuse_at = range(k, k + many)
                pc.connect()
                disk.refuse_at = range(0)
                n = len(disk.steps) if many == 1 else n
                result = result or said(pc.hub)
                check(pc, prepare, result)
                if many > 1 and k < 10:
                    assert "No space left" in str([d.why for d in pc.done])
            k += 1
    assert n > 30


# --- the notes ------------------------------------------------------------------------------------

BYTES = [b"plain", b"\xef\xbb\xbf{}", b"caf\xe9 \xff\x00", "ä\u2028\U0001f600".encode(),
         b"a\r\nb", b"\xed\xa0\x80", b"", None]


def test_the_journal_keeps_any_bytes(pc):
    job = {"was": [5, "t"], "record": pc.hub, "base": {MAIN: BYTES[2], SECOND: None},
           "files": {f"layouts/{i}.json": [raw, raw] for i, raw in enumerate(BYTES)},
           "renamed": {MAIN: {"panels": {"chart-1": "chart-2"}}}, "changed": [MAIN], "absent": []}
    pc.store.write("taking", job)
    assert pc.store.note("taking") == job


RECORD = {"id": PID, "version": 5}
JOURNAL = {"was": [5, ""], "record": RECORD, "base": {}, "files": {}, "renamed": {},
           "changed": [], "absent": []}


@pytest.mark.parametrize("kind, good, bad", [
    ("applied", {"version": 5, "record": RECORD}, [
        {"version": 5}, {"record": RECORD}, {"version": None, "record": RECORD},
        {"version": 5, "record": [1]}, {"version": 5, "record": {**RECORD, "layouts": [1]}},
        {"version": 5, "record": {**RECORD, "layouts": {"Main": {}}}}]),
    ("sent", RECORD, [{"id": PID}, {**RECORD, "windows": "x"}]),
    ("base", {"for": [[5, ""]], "files": {MAIN: "{}"}, "absent": []}, [
        {"files": {}}, {"for": [], "files": [], "absent": []}, {"for": [], "files": {MAIN: 1}}]),
    ("taking", JOURNAL, [
        {**JOURNAL, "files": {MAIN: ["x"]}}, {**JOURNAL, "files": {MAIN: "xyz"}},
        {k: v for k, v in JOURNAL.items() if k != "was"},
        *({**JOURNAL, "files": {rel: [None, "x"]}} for rel in (
            "../x.json", "/etc/x.json", "layouts/../x.json", "layouts/a/b.json",
            "layouts\\..\\..\\x.json", "layouts/..\\x.json", "layouts/a:b.json", "notes.md",
            ".git/config", "layouts/CON .json"))]),
    ("mine", [[MAIN, ["a"], "1", ["0"], 1.0]], [[["x"]], {"a": 1}]),
    ("gone", [[MAIN, {"field": "f"}, 1.0]], [[[1, 2]], [[MAIN, "x", 1.0]]]),
])
def test_a_note_that_is_damaged_is_no_note(pc, kind, good, bad, caplog):
    """Half of it, another program's, somebody's edit: whatever is in the file, it is either
    used as a whole or not at all, and the log says so."""
    path = pc.folder + "." + kind

    def note(raw):
        with open(path, "wb") as fh:
            fh.write(raw)
        return pc.store.note(kind)
    text = json.dumps(good).encode()
    assert note(text) and not caplog.records
    for raw in (text[:-3], b"", b"\0" * 50, b"\xff\xfe{", b"null", b"3", b'"x"', b"[" * 100_000,
                *(json.dumps(b).encode() for b in bad)):
        assert not note(raw), raw[:80]
    assert "hub project note read" in caplog.text


def test_an_unreadable_offline_note_is_still_an_edit(pc):
    with open(pc.folder + ".offline", "wb") as fh:
        fh.write(b'{"ba')
    assert pc.store.note("offline") == {} and pc.start().own


def test_a_disk_error_on_a_note_is_no_missing_note(pc):
    """It may pass, and what the note says would be lost."""
    os.mkdir(pc.folder + ".sent")
    with pytest.raises(OSError):
        pc.store.note("sent")


def test_all_notes_are_beside_the_folder_and_old_versions_read_theirs(tmp_path):
    from ferrodac.core.projects import ProjectManager
    pc = both_changed(tmp_path)
    pc.start()
    pc.records.link(True)
    pc.records.heard(pc.hub)
    pc.records.edited()
    done = pc.records.work()                # the record is in, and ours is on its way
    assert done.version == 6 and not done.send
    pc.now = done.again
    assert pc.records.work().send["version"] == 7
    assert pc.notes() == {"applied", "offline", "sent"}
    assert not [n for n in os.listdir(pc.folder) if n not in (
        ".git", "layouts", "project.json", "sources.json", "source_names.json")]
    mgr = ProjectManager(str(tmp_path / "registry.json"), os.path.dirname(pc.folder))
    assert mgr.applied_record(PID) == (6, pc.hub) and mgr.offline_base(PID) == 5
    assert mgr.get(PID).version == 7        # ahead: it is not older than its own edit


# --- the files -------------------------------------------------------------------------------------

def test_two_at_a_time_do_not_get_each_other_s_content(pc):
    """The lane puts a record into the folder, and a git worker something else."""
    import threading
    wrong = []

    def work(rel, tag):
        store = S.RecordStore(pc.folder)
        now = store.read()[rel]
        for i in range(60):
            new = f"{tag}{i}".encode()
            got = store.put({rel: (now, new)})
            now = store.read()[rel]
            if got != S.Put() or now != new:
                wrong.append((rel, new, now, got))
    threads = [threading.Thread(target=work, args=a) for a in ((MAIN, "main"), (SECOND, "2nd"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not wrong, wrong[:3]
    # and what an app left there that was killed goes with the next one
    left = os.path.join(pc.folder, ".git", "ferrodac", "taking-1-x")
    os.makedirs(left)
    pc.store.put({MAIN: (pc.files()[MAIN], b"new")})
    assert os.listdir(os.path.dirname(left)) == []


def test_only_what_the_merge_has_seen_is_replaced(pc):
    files = pc.files()
    pc.write({SECOND: b"edited since"})
    got = pc.store.put({MAIN: (files[MAIN], b"new"), SECOND: (files[SECOND], b"over it"),
                        "layouts/Gone.json": (b"x", None), "layouts/N.json": (None, b"n")})
    assert got == S.Put(moved={SECOND: b"edited since"})        # (gone already is as wanted)
    assert pc.files() == {**files, MAIN: b"new", SECOND: b"edited since", "layouts/N.json": b"n"}
    pc.store.put({MAIN: (b"new", None), "layouts/N.json": (b"n", None)})
    assert MAIN not in pc.files() and pc.store.marks() == {MAIN, "layouts/N.json"}
    assert os.listdir(os.path.join(pc.folder, ".git", "ferrodac")) == ["deleted"]


@pytest.mark.parametrize("rel", ["../x.json", "/etc/x.json", "layouts/../../x.json", ".git/config",
                                 "layouts/..\\x.json", "layouts/.json/x.json", "notes.md"])
def test_nothing_is_written_outside_the_files_of_a_record(pc, rel):
    with pytest.raises(ValueError):
        pc.store.put({rel: (None, b"x")})


def test_layout_names_of_a_record_stay_in_the_folder(pc, tmp_path):
    """A record comes from the network."""
    names = ["../../x", "..\\..\\x", "/etc/x", "C:\\x", "a/b", ".", "..", "", "CON", "a:b", "x" * 300]
    pc.hub = by_colleague({**pc.hub, "layouts": {
        **pc.hub["layouts"], **dict.fromkeys(names, pc.hub["layouts"]["Main"])}})
    outside = {os.path.join(d, n) for d, _, ns in os.walk(tmp_path) for n in ns}
    pc.start()
    pc.connect()
    new = {os.path.join(d, n) for d, _, ns in os.walk(tmp_path) for n in ns} - outside
    layouts = os.path.join(pc.folder, "layouts") + os.sep
    assert len(new) > 5 and all(p.startswith((layouts, pc.folder + ".")) for p in new)
    assert set(pc.hub["layouts"]) == set(names) | {"Main", "Second"}    # and nobody lost one
    assert pc.hub["version"] == 6


@pytest.mark.skipif(sys.platform == "win32", reason="links need rights there")
def test_a_link_out_of_the_folder_is_not_followed(pc, tmp_path):
    """git can bring one. What it leads to is not the project's: not read, not written."""
    secret = tmp_path / "secret.json"
    secret.write_text('{"secret": 1}')
    os.remove(os.path.join(pc.folder, MAIN))
    os.symlink(secret, os.path.join(pc.folder, MAIN))
    assert pc.files()[MAIN] == S.UNKNOWN
    pc.hub = by_colleague(pc.hub, lambda ps: ps[0].update(title="theirs"), name="renamed")
    pc.start()
    pc.records.edited()
    pc.connect()
    assert secret.read_text() == '{"secret": 1}' and "secret" not in str(pc.hub)
    assert titles(pc.hub)["bMain1"] == "theirs" and len(titles(pc.hub)) == 4
    # and a whole folder that leads away
    there = tmp_path / "there"
    os.rename(os.path.join(pc.folder, "layouts"), there)
    os.symlink(there, os.path.join(pc.folder, "layouts"))
    before = {n: (there / n).read_bytes() for n in os.listdir(there)}
    got = pc.store.put({SECOND: (S.UNKNOWN, b"x"), "layouts/New.json": (None, b"x")})
    assert set(got.held) == {SECOND, "layouts/New.json"}
    assert {n: (there / n).read_bytes() for n in os.listdir(there)} == before


def test_a_name_the_disk_cannot_have_is_no_deletion(pc):
    """The layout is not here, the user is told so once, and everybody else keeps it."""
    long = "ä" * 200                        # 200 characters, 400 bytes: fine on Windows
    pc.hub = by_colleague({**pc.hub, "layouts": {**pc.hub["layouts"],
                                                 long: pc.hub["layouts"]["Main"]}})
    pc.start()
    pc.connect()
    if sys.platform == "win32":
        pytest.skip("this file system can")
    assert pc.done[0].absent == [f"layouts/{long}.json"] and not pc.store.note("taking")
    for _ in range(2):                      # still so with the next edit, and after a restart
        pc.layout(lambda ps: ps[0].update(title=ps[0]["title"] + "x"))
        pc.records.edited()
        pc.settle()
        pc.hub = by_colleague(pc.hub, lambda ps: ps[1].update(title=ps[1]["title"] + "y"))
        pc.records.heard(pc.hub)
        pc.settle()
        assert long in pc.hub["layouts"]
        pc.start()
        pc.connect()
    assert titles(pc.hub)["bMain1"] == "tMain1xx" and titles(pc.files())["bMain2"] == "tMain2yy"
    # a colleague changes it: still not a question, and still not ours to delete
    pc.hub = by_colleague({**pc.hub, "layouts": {**pc.hub["layouts"],
                                                 long: pc.hub["layouts"]["Second"]}})
    v = pc.hub["version"]
    pc.records.heard(pc.hub)
    pc.settle()
    assert pc.hub["version"] == v and not open_marks(pc.files())


def test_two_layouts_whose_names_differ_only_in_case(tmp_path):
    """On Windows one file cannot be both. Neither goes over the other."""
    pc = Pc(tmp_path)
    with Disk(tmp_path, fold=True):
        both = {**pc.hub["layouts"], "main": pc.hub["layouts"]["Second"]}
        pc.hub = by_colleague({**pc.hub, "layouts": both})
        pc.start()
        pc.connect()
        assert pc.done[0].absent == ["layouts/main.json"]
        assert "bMain1" in titles(pc.files())
        pc.layout(lambda ps: ps[0].update(title="mine"))
        pc.records.edited()
        pc.settle()
        assert titles(pc.hub)["bMain1"] == "mine" and pc.hub["layouts"]["main"] == both["main"]
        # A colleague deletes the one that is here, then the other one can be here.
        pc.hub = by_colleague({**pc.hub, "layouts": {"main": both["main"]}})
        pc.records.heard(pc.hub)
        pc.settle()
        assert list(titles(pc.files(), "layouts/main.json")) == list(titles(pc.hub, "layouts/main.json"))
        assert MAIN not in pc.files() and list(pc.hub["layouts"]) == ["main"]


def test_a_layout_renamed_only_in_case(tmp_path):
    pc = Pc(tmp_path)
    with Disk(tmp_path, fold=True):
        text = pc.hub["layouts"]["Main"]
        pc.hub = by_colleague({**pc.hub, "layouts": {"MAIN": text}})
        pc.start()
        pc.connect()
        assert [r for r in pc.files() if R.is_layout(r)] == ["layouts/MAIN.json"]
        assert not pc.done[0].absent and pc.hub["version"] == 6


def test_an_open_file_waits_alone(pc, tmp_path):
    """Another program has project.json open, on Windows. The layouts are done, and what the
    user deletes from one of them meanwhile stays deleted."""
    pc.hub = by_colleague(pc.hub, lambda ps: ps.append(panel("chart-9", "bNew", "new")),
                          name="renamed")
    pc.start()
    with Disk(tmp_path) as disk:
        disk.held = {os.path.join(pc.folder, "project.json")}
        pc.records.link(True)
        pc.records.heard(pc.hub)
        done = pc.records.work()
        assert done.why == "project.json is open in another program, or write-protected"
        assert done.again == T0 + 1 and pc.records.busy
        assert "bNew" in titles(pc.files())
        pc.layout(lambda ps: ps.pop())
        pc.records.edited()
        for wait in (5, 30, 30):
            pc.now = done.again
            done = pc.records.work()
            assert done.again == pc.now + wait and not done.send
        disk.held = set()
        pc.settle()
    assert json.loads(pc.files()["project.json"])["name"] == "renamed" and not pc.records.busy
    assert "bNew" not in titles(pc.hub) and pc.hub["version"] == 7


@pytest.mark.skipif(sys.platform != "win32", reason="elsewhere an open file can be replaced")
def test_a_file_that_is_really_open(pc):
    files = pc.files()
    with open(os.path.join(pc.folder, MAIN), "rb"):
        got = pc.store.put({MAIN: (files[MAIN], b"new"), SECOND: (files[SECOND], None)})
        assert set(got.held) == {MAIN}
    assert pc.store.put({MAIN: (files[MAIN], b"new")}) == S.Put()
    assert pc.files() == {**{r: v for r, v in files.items() if r != SECOND}, MAIN: b"new"}


def test_a_folder_that_was_wiped_is_not_a_deletion(pc):
    """Or it is on a drive that is away. Nobody else must lose the layouts for it."""
    pc.start()
    pc.records.edited()
    for d in ("layouts", ""):
        for n in os.listdir(os.path.join(pc.folder, d)):
            if n.endswith(".json"):
                os.remove(os.path.join(pc.folder, d, n))
    pc.records.link(True)
    pc.records.heard(by_colleague(pc.hub, name="x"))
    for _ in range(5):
        done = pc.records.work()
        assert done.send is None and done.why and done.again > pc.now
        pc.now = done.again
    assert not pc.store.usable() and not pc.store.note("sent")


@pytest.mark.parametrize("then", ["", "edit", "edit, start", "colleague"])
@pytest.mark.parametrize("gone", [(MAIN, SECOND), (SECOND,)])
def test_layouts_that_something_else_took_away_are_no_deletion(pc, gone, then):
    """While the app was closed a virus scanner took one, or somebody has tidied up. Nobody
    here deleted them, so everybody else keeps them, and here they are written again."""
    pc.start()
    pc.connect()
    before = pc.files()
    pc.write(dict.fromkeys(gone))
    if len(gone) == 2:
        os.rmdir(os.path.join(pc.folder, "layouts"))
    pc.start()
    if then.startswith("edit"):             # of something else, before there is a link
        meta = json.loads(pc.files()["project.json"])
        pc.write({"project.json": json.dumps({**meta, "name": "mine"}).encode()})
        pc.records.edited()
        pc.records.work()
    if "start" in then:
        pc.start()
    if then == "colleague":
        pc.hub = by_colleague(pc.hub, lambda ps: ps[0].update(title="theirs"))
    v = pc.hub["version"]
    pc.connect()
    assert sorted(pc.hub["layouts"]) == ["Main", "Second"] and not open_marks(pc.files())
    assert pc.hub["version"] == v + then.startswith("edit")
    assert set(pc.files()) == set(before) and pc.files()[SECOND] == before[SECOND]
    assert titles(pc.files()) == titles(pc.hub)
    if not then:
        assert set(pc.done[-1].changed + pc.done[-2].changed) == set(gone) and not pc.records.absent


@pytest.mark.parametrize("noted", [False, True])
@pytest.mark.parametrize("how", ["taken away", "by a git sync", "by the user"])
def test_a_layout_that_goes_while_the_app_runs(pc, how, noted):
    """By whoever deleted it, that goes up. If it was nobody, it does not: with a new link the
    files are compared again, whatever is noted. (``noted``: ferroDAC has noted deletions in
    this folder before. What a sync deletes it notes itself.)"""
    pc.start()
    pc.connect()
    if noted or how == "by a git sync":
        pc.store.mark([] if how == "taken away" else [SECOND])
    pc.write({SECOND: None})
    if how != "taken away":
        getattr(pc.records, "edited" if how == "by the user" else "synced")()
    assert pc.records.unsent() == (how != "taken away")
    pc.settle()
    pc.records.link(False)
    pc.connect()
    pc.hub = by_colleague(pc.hub, name="another record")
    pc.records.heard(pc.hub)
    pc.settle()
    assert ("Second" in pc.hub["layouts"]) == (how == "taken away")
    pc.start()
    pc.connect()                            # and at the next start it is back
    assert (SECOND in pc.files()) == ("Second" in pc.hub["layouts"]) == (how == "taken away")


def test_a_layout_that_was_taken_away_while_an_edit_is_unsent(pc):
    """The edit goes up, the layout stays: ferroDAC notes what it deletes, so what is gone
    without a note was not meant. And at the next start it is here again."""
    pc.start()
    pc.connect()
    pc.store.mark([])
    before = pc.files()
    pc.write({SECOND: None})
    pc.layout(lambda ps: ps[0].update(title="mine"))
    pc.records.edited()
    pc.settle()
    assert titles(pc.hub)["bMain1"] == "mine" and "Second" in pc.hub["layouts"]
    pc.hub = by_colleague(pc.hub, name="another record")
    pc.records.heard(pc.hub)
    pc.settle()
    pc.start()
    pc.connect()
    assert "Second" in pc.hub["layouts"] and pc.files()[SECOND] == before[SECOND]


@pytest.mark.parametrize("edit", [False, True])
def test_a_deletion_by_git_that_the_app_did_not_get_to_tell(pc, edit):
    """Git's merge has deleted a layout, and the app died before the lane knew. It was meant."""
    pc.start()
    pc.connect()
    pc.store.mark([SECOND])
    pc.write({SECOND: None})
    pc.start()
    if edit:
        pc.records.edited()
    pc.connect()
    assert list(pc.hub["layouts"]) == ["Main"] and SECOND not in pc.files()


def test_a_deletion_by_record_is_noted(pc):
    """For git: without the note the next commit would take the layout for missing. Trying
    whether this PC can have a name is no deletion."""
    pc.start()
    pc.connect()
    assert pc.store.can_have("layouts/Other.json") and pc.store.marks() is None
    pc.records.heard(wire({**pc.hub, "version": 6, "layouts": {"Main": pc.hub["layouts"]["Main"]}}))
    real, there = os.remove, []
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(os, "remove", lambda path, **k: (
            there.append(pc.store.marks()) if path.endswith("Second.json") else None,
            real(path, **k)))
        pc.records.work()
    assert SECOND not in pc.files() and there == [{SECOND}]     # (noted before it went)


def test_what_an_older_version_deleted_offline_is_noted_at_the_first_start(tmp_path):
    """It notes only that there was an edit. From this start on it is as if this version had
    deleted the layout, so what goes later does not count as meant because of it. Not so one
    that this PC cannot have."""
    rec = first_record()
    rec["layouts"].update(main=rec["layouts"]["Second"], Third=rec["layouts"]["Second"])
    pc = Pc(tmp_path, rec)
    pc.write({SECOND: None, "layouts/main.json": None})
    pc.write({MAIN: R.documents(pc.hub)[MAIN]})     # (on Windows that has just gone, too)
    pc.store.write("offline", {"base": 5, "at": 0})
    with Disk(tmp_path, fold=True):
        pc.start()
        assert pc.store.marks() == {SECOND}
        pc.write({"layouts/Third.json": None})
        pc.start()                                  # still offline
        assert pc.store.marks() == {SECOND}
        pc.connect()
        assert sorted(pc.hub["layouts"]) == ["Main", "Third", "main"]
        assert "layouts/Third.json" in pc.files()


def test_without_an_edit_nothing_is_noted_at_the_first_start(pc):
    """Then a version that notes nothing has not deleted it either."""
    pc.write({SECOND: None})
    pc.start()
    assert pc.store.marks() is None


def test_a_deletion_by_git_that_the_hub_did_not_answer(pc):
    """The app was closed before that. What we have sent says that it was meant."""
    pc.start()
    pc.connect()
    pc.store.mark([SECOND])
    pc.write({SECOND: None})
    pc.records.synced()
    pc.now += 5
    assert list(pc.records.work().send["layouts"]) == ["Main"]     # (the hub never gets it)
    pc.start()
    pc.hub = by_colleague(pc.hub, name="another record")
    pc.connect()
    assert list(pc.hub["layouts"]) == ["Main"] and SECOND not in pc.files()


def test_nothing_is_replaced_in_a_project_that_was_removed(pc):
    pc.hub = by_colleague(pc.hub, name="x")
    pc.start()
    pc.records.link(True)
    pc.records.heard(pc.hub)
    pc.store.closed = True
    before = {n: open(os.path.join(pc.folder, n), "rb").read() for n in (MAIN, "project.json")}
    done = pc.records.work()
    assert (done.send, done.again, done.why) == (None, None, "")
    pc.store.closed = False
    assert {n: pc.files()[n] for n in before} == before


def test_it_waits_for_the_lock_and_comes_again(pc):
    import threading
    pc.store.PATIENCE = 0.02
    pc.hub = by_colleague(pc.hub, name="x")
    pc.start()
    pc.records.link(True)
    pc.records.heard(pc.hub)
    has, may = threading.Event(), threading.Event()

    def git():
        with project_lock(pc.folder).hold("a git merge"):
            has.set()
            may.wait(10)
    t = threading.Thread(target=git)
    t.start()
    has.wait(10)
    try:
        done = pc.records.work()
        assert done.why == "another job is at work in the project (a git merge)"
        assert done.again == T0 + 1
        with pytest.raises(LockTimeout):
            S.ProjectRecords(pc.store, Side(), lambda: 0.0, random.Random(1), lambda: 0.0)
    finally:
        may.set()
        t.join()
    pc.settle()
    assert json.loads(pc.files()["project.json"])["name"] == "x"


# --- git's merge puts files in at the same time ----------------------------------------------------

def git_begins(pc, ago=0.0):
    """Git's journal: its merge is going into the folder since ``ago`` seconds."""
    path = gitnotes.path(pc.folder, "merge.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{}")
    os.utime(path, (time.time() - ago,) * 2)
    return path


def test_a_record_does_not_begin_while_git_does(pc):
    """Not even if git begins while the merge is worked out. It says so, and comes again."""
    pc.start()
    pc.connect()
    before, took = pc.files(), []
    with pytest.MonkeyPatch.context() as mp:
        take_in = R.take_in
        mp.setattr(R, "take_in", lambda *a: (took.append(git_begins(pc)), take_in(*a))[1])
        pc.layout(lambda ps: ps[1].update(title="here, unsaid"))
        before = pc.files()
        pc.records.heard(by_colleague(pc.hub, lambda ps: ps[0].update(title="theirs")))
        done = pc.records.work()
    assert took and "git" in done.why and done.again > pc.now and not done.version
    assert pc.files() == before and not pc.records.busy
    assert not [n for n in os.listdir(os.path.dirname(pc.folder)) if "taking" in n]
    os.remove(took[0])
    pc.now = done.again
    assert pc.records.work().version == 6 and titles(pc.files())["bMain1"] == "theirs"


def test_looking_for_git_s_journal_and_writing_ours_is_one_hold(pc, monkeypatch):
    """Else both look, both find nothing, and both begin."""
    looked, lock = [], project_lock(pc.folder)

    def look(path):
        got = []                            # what another thread can do at this moment

        def ask():
            with lock.brief() as has:
                got.append(has)
        other = threading.Thread(target=ask)
        other.start()
        other.join()
        looked.append((os.path.basename(path), got, os.path.exists(f"{pc.folder}.taking")))
        return False
    monkeypatch.setattr(gitnotes, "at_work", look)
    replace, held = os.replace, []

    def spy(src, dst):
        if str(dst).endswith(".taking"):
            held.append(lock._lock._is_owned())
        replace(src, dst)
    monkeypatch.setattr(os, "replace", spy)
    pc.start()
    pc.records.link(True)
    pc.records.heard(by_colleague(pc.hub, name="x"))
    assert pc.records.work().version == 6
    assert looked == [("merge.json", [False], False)] and held == [True]


def test_an_old_journal_of_git_stops_nobody(pc):
    """It waits for a file that another program holds, or for a git that is gone. Nor does a
    new one stop what a record has begun."""
    pc.start()
    pc.connect()
    git_begins(pc, ago=61)
    with Disk(os.path.dirname(os.path.dirname(pc.folder))) as disk:
        disk.held = {os.path.join(pc.folder, "project.json")}
        pc.records.heard(by_colleague(pc.hub, name="six"))
        assert pc.records.work().why and pc.records.busy
        git_begins(pc)
        disk.held = set()
        assert pc.records.work().version == 6 and not pc.records.busy


# --- the records git's merge asks for ----------------------------------------------------------------

def versions(known):
    return [k[0] for k in known]


def test_git_can_ask_for_the_records_this_pc_has_heard_of(pc):
    """Also for those that were overtaken before they went in. After a restart: the last one."""
    pc.start()
    assert versions(pc.records.known) == [5]
    pc.records.link(True)
    rec = pc.hub
    for n in range(3):
        rec = by_colleague(rec, lambda ps, n=n: ps[0].update(title=f"t{n}"))
        first = pc.records.known
        pc.records.heard(rec)
        assert versions(first) == [*range(5, 6 + n)]        # (another thread may be reading it)
    assert pc.records.work().version == 8
    known = pc.records.known
    assert versions(known) == [5, 6, 7, 8]
    assert [titles(docs)["bMain1"] for *_x, docs in known[1:]] == ["t0", "t1", "t2"]
    assert known[-1] == (8, datetime(2026, 12, 25, 10, tzinfo=timezone.utc).timestamp(),
                         R.documents(rec))
    assert known[-1][2][SECOND] is known[0][2][SECOND]      # (in memory once)
    pc.records.heard(rec)                   # sent again with a new link
    assert versions(pc.records.known) == [5, 6, 7, 8]
    pc.start()
    assert versions(pc.records.known) == [8]


def test_it_remembers_the_last_ones(pc):
    pc.start()
    rec = pc.hub
    for _ in range(30):
        pc.records.heard(rec := by_colleague(rec, name="x"))
    assert versions(pc.records.known) == [*range(16, 36)]


def test_a_hub_that_starts_again_with_smaller_numbers(pc):
    """What it counted before is not what it means by those numbers now."""
    pc.start()
    pc.records.heard(six := by_colleague(pc.hub, name="six"))
    pc.records.heard(by_colleague(six, name="seven"))
    pc.records.heard({**six, "name": "another six", "modified": "2026-12-26T10:00:00+00:00"})
    assert versions(pc.records.known) == [5, 6]
    assert b"another six" in pc.records.known[-1][2]["project.json"]


@pytest.mark.parametrize("stamp", ["", "yesterday"])
def test_a_record_without_a_time_does_not_stop_anything(pc, stamp):
    pc.start()
    pc.connect()
    pc.records.heard({**by_colleague(pc.hub, name="six"), "modified": stamp})
    assert pc.records.known[-1][:2] == (6, 0.0) and pc.records.work().version == 6


def test_the_record_a_crash_has_interrupted_is_known(pc):
    pc.start()
    pc.records.heard(by_colleague(pc.hub, name="six"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(S.RecordStore, "put", lambda self, changes: (_ for _ in ()).throw(OSError(5, "x")))
        assert pc.records.work().why
    pc.start()
    assert pc.records.busy and versions(pc.records.known) == [5, 6]


def test_it_works_on_a_real_clone(tmp_path):
    """``usable`` and the backup, and git sees nothing but the files."""
    pc = Pc(tmp_path)
    store = S.RecordStore(pc.folder)
    os.rmdir(os.path.join(pc.folder, ".git"))
    assert not store.usable()
    with pytest.raises(FileNotFoundError):
        store.put({MAIN: (None, b"x")})
    def git(*a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t", *a],
                              cwd=pc.folder, check=True, capture_output=True, text=True).stdout
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "x")
    assert store.usable() and not store.backed_up()
    pc.hub = by_colleague(pc.hub, lambda ps: ps[0].update(title="t"))
    pc.start()
    pc.connect()
    assert sorted(git("status", "--porcelain").split()) == ["M", "M", MAIN, "project.json"]


# --- the first start after 1.4.x --------------------------------------------------------------------

def test_a_publish_of_the_old_version_is_known(pc):
    """1.4.6 published a new chart, and was closed before the answer: it has counted
    project.json up, and that is all it leaves. The hub has the record, with a colleague's
    change on top. There must not be two charts."""
    pc.layout(lambda ps: ps.append(panel("chart-9", "bNew", "new")))
    doc = json.loads(pc.files()["project.json"])
    pc.write({"project.json": json.dumps({**doc, "version": 6}).encode()})
    taken = R.record_of(pc.files(), pc.hub, 6, "2026-12-25T09:00:00+00:00")
    pc.hub = by_colleague(taken, lambda ps: ps[0].update(title="theirs"))
    pc.start()
    assert pc.store.note("sent")["version"] == 6
    pc.connect()
    assert [t for b, t in titles(pc.hub).items() if b in ("bNew", "bMain1")] == ["theirs", "new"]
    assert len(json.loads(pc.hub["layouts"]["Main"])["layout"]["panels"]) == 5
    assert pc.hub["version"] == 7 and pc.store.note("applied")["app"] == R.VERSION


@pytest.mark.parametrize("again", [False, True])
def test_a_layout_the_old_version_could_not_write_is_not_deleted(pc, again):
    pc.write({SECOND: None})
    pc.start()
    pc.records.edited()
    if again:                               # and the app is closed before there is a link
        pc.start()
    pc.connect()
    assert "Second" in pc.hub["layouts"] and SECOND in pc.files()


def test_nor_when_there_was_an_edit_as_well(tmp_path):
    """An edit that 1.4.6 could not send could be the deletion of a layout, but not of one that
    this PC cannot have: on Windows "Main" and "main" are one file."""
    rec = first_record()
    rec["layouts"]["main"] = rec["layouts"]["Second"]
    pc = Pc(tmp_path, rec)
    pc.write({SECOND: None, "layouts/main.json": None})
    pc.write({MAIN: R.documents(pc.hub)[MAIN]})     # (on Windows that has just gone, too)
    pc.store.write("offline", {"base": 5, "at": 0})
    with Disk(tmp_path, fold=True):
        pc.start()
        pc.start()
        pc.connect()
        assert sorted(pc.hub["layouts"]) == ["Main", "main"]
        assert titles(pc.hub, "layouts/main.json") == titles(wire(rec), "layouts/main.json")


def test_the_note_of_a_publish_that_was_answered_long_ago(pc):
    """A project made here had no history yet, so its records came in the way of 1.4.x, which
    leaves the note of the first publish. It must not hide that the last one is unanswered:
    else the chart that was new in it is there twice."""
    pc.store.write("sent", {**pc.hub, "version": 1})
    pc.layout(lambda ps: ps.append(panel("chart-9", "bNew", "new")))
    doc = json.loads(pc.files()["project.json"])
    pc.write({"project.json": json.dumps({**doc, "version": 6}).encode()})
    pc.hub = wire(R.record_of(pc.files(), pc.hub, 6, "2026-12-25T09:00:00+00:00"))
    pc.start()
    pc.layout(lambda ps: ps[-1].update(title="renamed before the link was up"))
    pc.records.edited()
    pc.connect()
    panels = json.loads(pc.hub["layouts"]["Main"])["layout"]["panels"]
    assert [p["title"] for p in panels[4:]] == ["renamed before the link was up"]


def test_a_layout_the_user_deleted_offline_is(pc):
    """1.4.6 has noted that there was an edit."""
    pc.write({SECOND: None})
    pc.store.write("offline", {"base": 5, "at": 0})
    pc.start()
    pc.connect()
    assert list(pc.hub["layouts"]) == ["Main"]


def test_an_older_app_took_records_while_a_journal_was_open(pc):
    """An update, a power cut in a merge, back to 1.4.6, and the update again: what the
    journal would do is long over."""
    with Disk(os.path.dirname(os.path.dirname(pc.folder))) as disk:
        pc.start()
        disk.held = {os.path.join(pc.folder, "project.json")}
        pc.records.link(True)
        pc.records.heard(by_colleague(pc.hub, name="six"))
        pc.records.work()
    assert pc.records.busy
    pc.hub = by_colleague({**pc.hub, "version": 6}, name="seven")
    pc.write(R.documents(pc.hub))
    pc.store.write("applied", {"version": 7, "at": T0, "record": pc.hub})
    files = pc.files()
    pc.start()
    pc.records.work()
    assert pc.files() == files and pc.store.note("applied")["version"] == 7
    pc.connect()
    assert pc.files() == files and pc.hub["version"] == 7 and not pc.notes() & {"taking"}


def test_an_edit_while_the_answer_is_on_its_way(pc):
    """The answer is to the edit before it."""
    pc.start()
    pc.connect()
    pc.layout(lambda ps: ps[0].update(title="first"))
    pc.records.edited()
    pc.hub = wire(pc.records.work().send)
    pc.write({SECOND: None})
    pc.records.edited()
    pc.records.heard(pc.hub)
    assert pc.store.note("offline")
    pc.settle()
    assert titles(pc.hub)["bMain1"] == "first" and list(pc.hub["layouts"]) == ["Main"]


def test_two_edits_of_a_chart_that_got_another_id_meanwhile(pc):
    """Two colleagues made a chart with the same id. One of them reached us, and we have changed
    it twice: once in a publish that was refused, and once since. The record that was faster
    has it under a new id, with a change of its own, and the other chart under the old one."""
    five = pc.hub

    def new(birth):
        return lambda ps: ps.append(panel("chart-9", birth, f"title of {birth}"))
    six = by_colleague(five, new("bOne"), modified=iso(T0))
    other = R.documents(by_colleague(five, new("bOther")))      # made before that one
    got = R.take_in(other, R.documents(five), six, Side(T0 - 100, by="other", bench="other"))
    pc.hub = wire(R.record_of(got.files, six, 7, iso(T0 + 10)))
    pc.hub = by_colleague({**pc.hub, "version": 6}, lambda ps: next(
        p for p in ps if p["title"] == "title of bOne")["state"].update(grid=True))
    pc.write(R.documents(six))
    pc.store.write("applied", {"version": 6, "record": six, "app": R.VERSION})
    pc.layout(lambda ps: ps[-1].update(title="once"))
    pc.store.write("sent", R.record_of(pc.files(), six, 7, iso(T0)))
    own_edit(pc, lambda ps: ps[-1].update(title="twice"))
    pc.start()
    pc.connect()
    new_ones = [(p["state"]["ylabel"], p["title"]) for p in json.loads(
        pc.hub["layouts"]["Main"])["layout"]["panels"][4:]]
    assert sorted(new_ones) == [("bOne", "twice"), ("bOther", "title of bOther")]
    assert not open_marks(pc.files())


def test_a_hub_that_is_back_at_an_older_state(pc):
    """It was restored from a backup, with a colleague's edit since. Ours goes up again."""
    pc.start()
    pc.connect()
    old = pc.hub
    pc.layout(lambda ps: ps[0].update(title="ours"))
    pc.records.edited()
    pc.settle()
    pc.hub = by_colleague(pc.hub, lambda ps: ps[3].update(title="theirs, lost there"))
    pc.records.heard(pc.hub)
    pc.settle()
    pc.records.link(False)
    pc.hub = by_colleague(old, lambda ps: ps[1].update(title="since the backup"))
    pc.done.clear()
    pc.connect()
    assert pc.done[0].went_back
    assert titles(pc.hub) == {"bMain1": "ours", "bMain2": "since the backup", "bMain3": "tMain3",
                              "bMain4": "theirs, lost there"}
    assert titles(pc.files()) == titles(pc.hub) and not open_marks(pc.files())


@pytest.mark.parametrize("ours", [True, False])
def test_a_hub_that_is_back_at_a_state_we_know(pc, ours):
    """A chart is new in version 6 and edited in version 7, then the hub is back at 6: that is
    the same chart, whoever made it."""
    def change(do):
        if ours:
            pc.layout(do)
            pc.records.edited()
        else:
            pc.hub = by_colleague(pc.hub, do)
            pc.records.heard(pc.hub)
        pc.settle()
    pc.start()
    pc.connect()
    change(lambda ps: ps.append(panel("chart-9", "bNew", "new")))
    six = pc.hub
    change(lambda ps: ps[-1].update(title="its new title"))
    assert (six["version"], pc.hub["version"]) == (6, 7)
    pc.records.link(False)
    pc.hub = six
    pc.connect()
    panels = json.loads(pc.hub["layouts"]["Main"])["layout"]["panels"]
    assert [p["title"] for p in panels[4:]] == ["its new title"] and not open_marks(pc.files())


# --- the app is closed before the hub's record comes back ------------------------------------------

def closed_with(pc, *changes, taken=None):
    """The edits are made one after the other, the first one goes up, and the hub has it. Then
    the app is closed. ``taken``: what the hub has answered by then."""
    pc.start()
    pc.connect()
    pc.layout(changes[0])
    pc.records.edited()
    done = pc.records.work()
    pc.hub = wire(done.send)
    for change in changes[1:]:
        pc.layout(change)
        pc.records.edited()
    pc.records.closing(done.send["version"] if taken is None else taken)


def retitled(i, title):
    return lambda panels: panels[i].update(title=title)


@pytest.mark.parametrize("taken", [None, 0])
def test_closed_before_the_record_came_back(pc, taken):
    """A colleague has seen our title, and given another one. With the hub's answer there is
    nothing to ask; without one nobody can tell, and it is asked."""
    closed_with(pc, retitled(0, "ours"), taken=taken)
    assert ("sent" in pc.notes()) is (taken == 0)
    pc.hub = by_colleague(pc.hub, retitled(0, "theirs, knowing ours"))
    pc.start()
    pc.connect()
    assert titles(pc.files())["bMain1"] == "theirs, knowing ours" == titles(pc.hub)["bMain1"]
    assert len(open_marks(pc.files())) == (1 if taken == 0 else 0)
    assert not pc.notes() & {"sent", "offline"}


def test_closed_with_another_edit_after_the_one_the_hub_has(pc):
    """That one is unsent, and stays noted as that."""
    closed_with(pc, retitled(0, "ours"), retitled(1, "the last moment"))
    assert "offline" in pc.notes() and "sent" not in pc.notes()
    assert pc.store.note("applied")["version"] == 6
    pc.hub = by_colleague(pc.hub, retitled(0, "theirs, knowing ours"))
    pc.start()
    pc.connect()
    got = titles(pc.hub)
    assert (got["bMain1"], got["bMain2"]) == ("theirs, knowing ours", "the last moment")
    assert titles(pc.files()) == got and not open_marks(pc.files())


def test_closed_with_nothing_on_its_way(pc):
    """The hub has answered a publish that the record came back of long ago; or the folder is
    half in a merge, which the next start goes on with."""
    pc.start()
    pc.connect()
    before = pc.store.note("applied")
    for taken in (0, 4, 5, 6):
        pc.records.closing(taken)
    assert pc.store.note("applied") == before
    pc.records.sent = {**before["record"], "version": 6}
    pc.records.taking = {"half": "of a merge"}
    pc.records.closing(6)
    assert pc.store.note("applied") == before and pc.records.sent


# --- which value of a question is ours ---------------------------------------------------------------
# (What happens when nothing goes wrong is in test_record_exchange.py.)

class Cleo:
    """A colleague with an edit from before, who merges what the hub has."""

    def __init__(self, rec, change):
        self.base = R.documents(rec)
        doc = json.loads(self.base[MAIN])
        change(doc["layout"]["panels"])
        self.files = {**self.base, MAIN: json.dumps(doc, indent=2).encode()}

    def takes(self, rec):
        got = R.take_in(self.files, self.base, rec, Side(at=T0 + 100, by="Cleo", bench="CLEO-PC"))
        self.files, self.base = got.files, R.next_base(self.base, R.documents(rec), got.files)
        return wire(R.record_of(self.files, rec, rec["version"] + 1, iso(T0 + 200)))


def ours_in_question(pc):
    """(Whether each value of the one question has a name, the one that is noted as ours)"""
    [(rel, entry)] = open_marks(pc.files())
    claims = conflicts.read({conflicts.KEY: [entry]})[entry["field"]].claims
    return {key: c.bench for key, c in claims.items()}, [
        key for r, field, key in pc.store.note("asked") or [] if (r, field) == (rel, entry["field"])]


def test_our_deletion_that_an_older_version_had_undone_first(pc):
    """We delete a chart, an older ferroDAC saves it back, and only then comes the question from
    a colleague who had changed it. By then ours is not in force and not watched any more."""
    chart = json.loads(pc.hub["layouts"]["Main"])["layout"]["panels"][0]
    pc.start()
    pc.connect()
    cleo = Cleo(pc.hub, retitled(0, "of Cleo"))
    pc.layout(lambda panels: panels.pop(0))
    pc.records.edited()
    pc.settle()
    cleo.takes(pc.hub)
    pc.hub = by_colleague(pc.hub, lambda panels: panels.insert(0, chart))
    pc.records.heard(pc.hub)
    pc.settle()
    assert not pc.store.note("mine") and len(pc.store.note("gone")) == 1
    pc.hub = cleo.takes(pc.hub)
    pc.records.heard(pc.hub)
    pc.settle()
    assert ours_in_question(pc) == ({"Deleted": "", "Kept": "CLEO-PC"}, ["Deleted"])


def test_our_edit_that_the_hub_has_taken_without_our_hearing_of_it(pc):
    """The link broke before the answer, so we do not know that the value the colleague has merged
    is ours. The hub's stamp on it is later than our edit, and the record names nobody."""
    pc.start()
    pc.connect()
    cleo = Cleo(pc.hub, lambda panels: panels.pop(0))
    pc.layout(retitled(0, "ours"))
    pc.records.edited()
    sent = pc.records.work().send
    pc.hub = cleo.takes(wire({**sent, "modified": iso(pc.now + 30)}))
    pc.records.link(False)
    pc.connect()
    assert ours_in_question(pc) == ({"Deleted": "CLEO-PC", "Kept": ""}, ["Kept"])


def test_our_name_for_the_project_when_only_git_brings_the_question(pc):
    """A record has one name for the project and no question about it. The PC that merged the two
    names has one in its project.json, and that comes by git, after ours was replaced."""
    def named(files, name):
        return {**files, "project.json": json.dumps(
            {**json.loads(files["project.json"]), "name": name}).encode()}
    pc.start()
    pc.connect()
    cleo = Cleo(pc.hub, lambda panels: None)
    cleo.files = named(cleo.files, "of Cleo")
    first = pc.hub["name"]
    pc.write(named(pc.files(), "ours"))
    pc.records.edited()
    pc.settle()
    pc.hub = cleo.takes(pc.hub)
    pc.records.heard(pc.hub)
    pc.settle()
    assert json.loads(pc.files()["project.json"])["name"] == "of Cleo"
    assert not open_marks(pc.files()) and not pc.store.note("gone")
    for name in ("another", first, "of Cleo"):      # (and it may take a while)
        pc.hub = by_colleague(pc.hub, name=name)
        pc.records.heard(pc.hub)
        pc.settle()
        assert not pc.store.note("gone")            # (ours was replaced before that)
    pc.write({"project.json": cleo.files["project.json"]})
    pc.records.synced()
    pc.settle()
    names, ours = ours_in_question(pc)
    assert sorted(names.values()) == ["", "CLEO-PC"] and [names[key] for key in ours] == [""]


def test_what_a_rule_has_found_in_several_files_holds_nothing_up(pc):
    """A later version on another PC may write such an entry (sharedstate/tree.py), and git
    brings it. It has no values to choose from, and the records go on."""
    meta = json.loads(pc.files()["project.json"])
    pc.write({"project.json": json.dumps({**meta, "_conflicts": [{
        "field": "name", "label": "Project > name", "rule": "names are unique",
        "in_force": meta["name"], "files": ["campaigns/1/campaign.json"]}]}).encode()})
    pc.start()
    pc.connect()
    pc.hub = by_colleague(pc.hub, lambda panels: panels[0].update(title="Theirs"))
    pc.records.heard(pc.hub)
    pc.settle()
    assert "Theirs" in titles(pc.files()).values() and not pc.store.note("asked")
