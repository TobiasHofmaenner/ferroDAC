"""What the deployed hub gets from ``core/projects.py``, ``core/projectgit.py`` and
``core/archive.py``: byte for byte what 1.4.6 gave it. Its image is built from this tree,
so a change made for the app reaches the hub's folders as well, and nobody looks there.
The same things are done with both versions, each in a process of its own."""

import json
import os
import subprocess
import sys

import pytest

from tests.harness import fleet

DO = r'''
import hashlib, itertools, json, os, sys, types, zipfile
root, work = sys.argv[1:]
sys.path[:0] = [root]
os.chdir(work)
import ferrodac
from ferrodac.core import archive, projectgit, projects
assert os.path.realpath(ferrodac.__file__).startswith(os.path.realpath(root))
assert not [m for m in sys.modules if "PySide" in m or m.startswith("qtpy")]
ferrodac.__version__ = "x"
clock = itertools.count(1_766_000_000)
projects._now = lambda: f"now {next(clock)}"
out = {}


def tree(folder):
    return {os.path.relpath(os.path.join(at, n), folder).replace(os.sep, "/"):
            open(os.path.join(at, n), "rb").read().decode("latin-1")
            for at, dirs, names in os.walk(folder) if ".git" not in at.split(os.sep)
            for n in names}


# -- records into a folder and back (server/hub/core.py) -----------------------------
layout = json.dumps({"layout": {"panels": [{"id": "chart-1", "title": "Öl\r\n"}]}}, indent=2)
RECORDS = [
    {"id": "p1", "name": "Bakeout", "version": 1, "created": "then"},
    {"id": "p1", "name": "Bakeout", "description": "Ä", "version": 2, "origin_id": "o",
     "git_remote": "https://git.example/p1.git", "sources": ["a/1", "b/2"],
     "windows": [{"name": "w", "t0": 1.5, "t1": 2}], "layouts": {"Main": layout, "x y": "{}\n"},
     "span_t0": 1.7e9, "span_t1": 1.6e9},
    {"id": "p1", "name": "", "version": 3, "sources": ["b/2"], "span_t0": 1e300,
     "layouts": {"Main": layout + "\n", "Zwei": "not json"}},
    {"id": "p1", "name": "Bakeout 2", "version": 4, "layouts": {}, "sources": []},
]
for n, rec in enumerate(RECORDS):
    projects.Project("hub/p1").apply_record(rec)          # (the hub makes a new one each time)
    if n == 1:                                            # somebody was in the mounted folder
        for name in ("project.json", "sources.json"):
            doc = json.load(open("hub/p1/" + name))
            with open("hub/p1/" + name, "w") as fh:       # (a token: taken out when read)
                json.dump({**doc, "_conflicts": [1], "more": 2,
                           "git_remote": "https://u:token@git.example/p1.git"}, fh)
    p = projects.Project("hub/p1")
    out[f"record {n}"] = [tree("hub/p1"), p.to_record(), projects.is_project("hub/p1")]

# -- the project's history: commits, a bundle, the backup zip, syncs of two folders ----
def put(folder, rel, text):
    path = os.path.join(folder, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as fh:
        fh.write(text)


def state(repo):
    return [repo._git("log", "--format=%T %an %P %B").stdout, repo.is_dirty(),
            repo.current_branch(), repo.last_error, tree(repo.path)]


repo = projectgit.ProjectRepo("hub/p1")
out["commit"] = [bool(repo.commit("one", author=("Ada", "ada@example.com"))),
                 repo.commit("nothing"), state(repo)]
archive.archive_project(types.SimpleNamespace(path="hub/p1"), "p1.zip")
with zipfile.ZipFile("p1.zip") as z:
    out["archive"] = {n: hashlib.sha1(z.read(n)).hexdigest() for n in z.namelist()}

# (nobody else has this project: what is gone is deleted, as always. And a commit starts no
# more programs than before: on Windows each takes 30 ms and more)
put("hub/p1", "layouts/A.json", "{}\n"), put("hub/p1", "layouts/B.json", "{}\n")
started, real = [], projectgit.run_hidden
projectgit.run_hidden = lambda cmd, **kw: started.append(1) or real(cmd, **kw)
repo.commit("two layouts")
projectgit.run_hidden = real
out["git processes"] = len(started)
for name in ("layouts/A.json", "project.json"):
    os.remove("hub/p1/" + name)
out["deleted"] = [bool(repo.commit("gone")), state(repo)]

projectgit.run_hidden(["git", "init", "-q", "--bare", "-b", "main", "origin.git"], check=True)
a, b, c = (projectgit.ProjectRepo(n) for n in "abc")
put("a", "layouts/Main.json", "base\n"), put("a", "notes.txt", "base\n")
steps = []


def did(what, r):
    r = [r.ok, r.message, r.pulled, r.pushed] if hasattr(r, "ok") else list(r)
    steps.append([what, r])


a.set_remote("origin.git")
a.set_remote(os.path.abspath("origin.git"))
did("first", a.sync())
b.set_remote(os.path.abspath("origin.git"))
did("into an empty folder", b.sync())
put("b", "layouts/Main.json", "b\n"), put("b", "b.txt", "b\n")
did("b", b.sync())
did("fast-forward", a.pull())
did("again", a.pull(recommit="Before pull"))
put("b", "b.txt", "b2\n")
did("b", b.sync())
put("a", "a.txt", "a\n")
a.commit("mine")
did("pull merges", a.pull(recommit="Before pull"))
put("b", "layouts/Main.json", "b3\n")
did("b", b.sync())
put("a", "layouts/Main.json", "a3\n")
did("keeps ours", a.sync())
put("b", "notes.txt", "b4\n")
did("b", b.sync())
put("a", "notes.txt", "a4\n")
a.commit("mine")
did("pull refuses", a.pull(recommit="Before pull"))
did("sync refuses", a.sync())
put("a", "notes.txt", "b4\n")
put("a", "b.txt", "in the way\n")
did("not committed", a.pull())
put("c", "notes.txt", "c\n")
c.set_remote(os.path.abspath("origin.git"))
did("nothing in common, pull", c.pull())
did("nothing in common", c.sync())
b.set_remote(os.path.abspath("nowhere.git"))
did("nobody there", b.sync())
did("nobody there, pull", b.pull())
out["steps"], out["repos"] = steps, [state(r) for r in (a, b, c)]
print(json.dumps(out))
'''


def _done(version, tmp_path):
    """What ``version`` makes of it, in a folder that has the same path for both."""
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = hub\n\temail = hub@example.com\n")
    when = "1766000000 +0000"
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when, "PYTHONHASHSEED": "0",
           "PYTHONIOENCODING": "utf-8"}
    work = tmp_path / "work"
    work.mkdir()
    r = subprocess.run([sys.executable, "-c", DO, str(fleet.source(version)), str(work)],
                       env=env, capture_output=True, encoding="utf-8", timeout=300)
    assert r.returncode == 0, r.stderr
    work.rename(tmp_path / version)
    return json.loads(r.stdout)


def test_the_hub_gets_what_1_4_6_gave_it(tmp_path):
    if why := fleet.available("1.4.6"):
        pytest.skip(why)
    was, now = _done("1.4.6", tmp_path), _done(fleet.CURRENT, tmp_path)
    assert len(was["steps"]) == 17 and was["record 1"][0]["layouts/x_y.json"]
    for what in was:
        assert was[what] == now[what], what
    assert was.keys() == now.keys()
