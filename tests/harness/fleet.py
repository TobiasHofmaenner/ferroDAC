"""The mixed-fleet harness (DESIGN §8.5.9, §8.5.11; PR 16).

Real users run 1.4.0 to 1.4.6 next to newer benches, on the same hub projects and
git repositories. This harness runs such a fleet on one machine:

- **Pinned releases.** ``source(version)`` gives the source tree of a released
  version, extracted from git by commit (the tags' commits are pinned in
  ``RELEASES``, so a moved tag cannot change what is tested) into a cache, with
  ``__version__`` stamped as a release build stamps it. ``current`` is this
  checkout. ``FERRODAC_FLEET_<1_4_2>`` points at an existing tree instead (a
  detached worktree, an unpacked release), ``FERRODAC_FLEET_CACHE`` keeps the
  extracted trees between runs, and ``FERRODAC_FLEET_CURRENT`` runs another tree as
  the new bench (a release candidate; or a release, to see the tests catch what
  it gets wrong).
- **Benches.** ``World.bench(name, version)`` starts ``fleet_bench.py`` with that
  tree, in its own process, with its own data root, home, QSettings and git
  identity under ``<world>/benches/<name>``. ``Bench.call(op, ...)`` drives it
  (start, deliver, switch, reopen, rename, add_panel, autosave, sync, offline,
  online, add_layout, open_layout, drag, close, state, py). Starting a bench of
  another version on the same name is an upgrade or a rollback of that machine.
- **The world.** One hub project (``FileHub``: the suite's project hub with the
  record on disk) and one bare git repository, its ``git_remote``, synced by the
  real ``ProjectSyncService`` of each version.
- **Reading a bench.** ``shown(state)`` is the arrangement on screen as a tree of
  fractions, decoded from Qt's own state of the workspace and its group boxes
  with this checkout's decoder, so it reads every version the same way.

The benches run on a large virtual screen (``screens/3840x2160.json``), so a
1600x1000 window fits and a restored geometry is not cut to the 800x800 default
offscreen screen.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

from .fleet_bench import PID, PROJECT_NAME, FileHub

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
DRIVER = HERE / "fleet_bench.py"
SCREENS = HERE / "screens"

# The released versions a fleet may hold, pinned by commit (the tag's commit).
RELEASES = {
    "1.4.0": "f7c598ad57006563b4b853562d73dcffa94163d7",
    "1.4.1": "6efdcacf29efd267e40fee2b1aab3c7085f7fc94",
    "1.4.2": "a1ab5671e5ae4ccf0c7f0563135c70c0c631fc59",
    "1.4.3": "7067213087c8f8ad9ea94e73b53bd9b9f78ade15",
    "1.4.4": "3c95a6f62ed80795959fcc565e8349bf47a011ca",
    "1.4.5": "0671d6a46b21142832e0108fe6bfc481fb12ebe1",
    "1.4.6": "ab177f42615dd4a3948ead8c72d51557f344c35f",
}
CURRENT = "current"


class Unavailable(RuntimeError):
    """A pinned release's sources cannot be had here (a shallow clone without the
    tag): the fleet tests that need it skip, saying how to get it."""


def _env_key(version: str) -> str:
    return "FERRODAC_FLEET_" + version.replace(".", "_")


def _git(*args, cwd=ROOT, **kw):
    """``git args`` in this checkout; no git at all reads as a failed command."""
    try:
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, **kw)
    except OSError as exc:
        return subprocess.CompletedProcess(["git", *args], 127, b"", str(exc).encode())


def source(version: str, cache: "str | os.PathLike | None" = None) -> Path:
    """The source tree of ``version`` (a key of ``RELEASES``, or ``current``)."""
    if version == CURRENT:
        given = os.environ.get("FERRODAC_FLEET_CURRENT")
        return Path(given) if given else ROOT
    if version not in RELEASES:
        raise KeyError(version)
    given = os.environ.get(_env_key(version))
    if given:
        root = Path(given)
        if not (root / "ferrodac" / "ui" / "app.py").is_file():
            raise Unavailable(f"{_env_key(version)}={given} holds no ferroDAC tree")
        return root
    sha = RELEASES[version]
    base = Path(cache or os.environ.get("FERRODAC_FLEET_CACHE")
                or os.path.join(tempfile.gettempdir(), "ferrodac-fleet"))
    root = base / f"v{version}-{sha[:12]}"
    done = root / ".fleet-complete"
    if done.is_file():
        return root
    if _git("cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
        raise Unavailable(
            f"ferroDAC {version} ({sha[:12]}) is not in this clone; fetch it with "
            f"`git fetch --depth=1 origin tag v{version}` or set {_env_key(version)} "
            "to a checkout of it")
    base.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f"v{version}-", dir=str(base)))
    proc = _git("archive", "--format=tar", sha, "ferrodac", "server/gen")
    if proc.returncode != 0:
        raise Unavailable(proc.stderr.decode(errors="replace"))
    import io
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        tar.extractall(tmp, filter="data")
    init = tmp / "ferrodac" / "__init__.py"
    text = init.read_text(encoding="utf-8")
    stamped = text.replace('__version__ = "0.0.0+dev"', f'__version__ = "{version}"', 1)
    if stamped == text:
        raise Unavailable(f"cannot stamp the version of {version}: {init}")
    init.write_text(stamped, encoding="utf-8")
    (tmp / ".fleet-complete").write_text(sha, encoding="utf-8")
    try:
        os.replace(tmp, root)
    except OSError:                      # another run got there first: use its tree
        shutil.rmtree(tmp, ignore_errors=True)
    return root


def available(version: str) -> str:
    """"" when ``version``'s sources can be had, else why not."""
    try:
        source(version)
    except Unavailable as exc:
        return str(exc)
    return ""


class BenchError(AssertionError):
    pass


class Bench:
    """One bench process. ``call(op, **args)`` returns the op's result or raises
    ``BenchError`` with the bench's traceback and the tail of its log."""

    def __init__(self, world: "World", name: str, version: str, *, screen="3840x2160",
                 scale: "float | None" = None):
        self.world, self.name, self.version = world, name, version
        self.dir = world.dir / "benches" / name
        self.dir.mkdir(parents=True, exist_ok=True)
        n = len(list(world.dir.glob(f"logs/{name}-*.log")))
        (world.dir / "logs").mkdir(exist_ok=True)
        self.log_path = world.dir / "logs" / f"{name}-{n}-{version}.log"
        env = dict(os.environ)
        for k in ("PYTHONPATH", "PYTHONSTARTUP", "QT_SCALE_FACTOR"):
            env.pop(k, None)
        env["QT_QPA_PLATFORM"] = f"offscreen:configfile={SCREENS / (screen + '.json')}"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        if scale:
            env["QT_SCALE_FACTOR"] = str(scale)
        src = source(version, world.cache)
        self._log = open(self.log_path, "wb")            # noqa: SIM115 — closed in close()
        self.proc = subprocess.Popen(
            [sys.executable, str(DRIVER), str(src), str(self.dir), str(world.dir), name],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log,
            cwd=str(self.dir), env=env, text=True, encoding="utf-8", bufsize=1)
        hello = self._read(timeout=120)
        self.ready = hello["ready"]
        world.benches.append(self)

    def _read(self, timeout: float = 180.0):
        import selectors
        sel = selectors.DefaultSelector()
        sel.register(self.proc.stdout, selectors.EVENT_READ)
        end = time.monotonic() + timeout
        try:
            while True:
                left = end - time.monotonic()
                if left <= 0 or not sel.select(left):
                    self.kill()
                    raise BenchError(f"bench {self.name} ({self.version}) did not answer "
                                     f"within {timeout:.0f} s\n{self.log_tail()}")
                line = self.proc.stdout.readline()
                if not line:
                    raise BenchError(f"bench {self.name} ({self.version}) exited "
                                     f"({self.proc.poll()})\n{self.log_tail()}")
                msg = json.loads(line)
                if not msg.get("ok"):
                    raise BenchError(f"bench {self.name} ({self.version}): "
                                     f"{msg.get('error')}\n{self.log_tail()}")
                return msg.get("result")
        finally:
            sel.close()

    def call(self, op: str, timeout: float = 180.0, **args):
        if self.proc.poll() is not None:
            raise BenchError(f"bench {self.name} has exited\n{self.log_tail()}")
        self.proc.stdin.write(json.dumps({"op": op, **args}) + "\n")
        self.proc.stdin.flush()
        return self._read(timeout)

    def __getattr__(self, op):
        if op.startswith("_"):
            raise AttributeError(op)
        return lambda **args: self.call(op, **args)

    def py(self, code: str):
        return self.call("py", code=code)

    def log_tail(self, n: int = 60) -> str:
        try:
            self._log.flush()
            lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        keep = [x for x in lines if "propagateSizeHints" not in x]
        return "\n".join(keep[-n:])

    def quit(self) -> None:
        """Quit the app (its closing autosave) and end the process."""
        if self.proc.poll() is None:
            try:
                self.call("quit", timeout=60)
            except BenchError:
                self.kill()
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.kill()
        self._close_files()

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=30)
        self._close_files()

    def _close_files(self) -> None:
        for f in (self.proc.stdin, self.proc.stdout, self._log):
            try:
                f.close()
            except OSError:
                pass
        if self in self.world.benches:
            self.world.benches.remove(self)


class World:
    """One shared hub project, its bare repository and the benches of a test."""

    def __init__(self, path, cache=None):
        self.dir = Path(path)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.cache = cache
        self.hub = FileHub(str(self.dir))
        self.remote = self.dir / "remote.git"
        self.benches: list[Bench] = []
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull}
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)],
                       check=True, env=env, capture_output=True)

    def bench(self, name: str, version: str, **kw) -> Bench:
        return Bench(self, name, version, **kw)

    def seed(self, layouts: dict, *, git: bool = True, version: int = 1) -> dict:
        """The hub's record of the shared project with ``layouts`` (name -> file
        dict), as a colleague published it: what every bench receives."""
        rec = {"id": PID, "name": PROJECT_NAME, "version": version, "deleted": False,
               "sources": [], "windows": [],
               "git_remote": str(self.remote) if git else "",
               "layouts": {n: json.dumps(d, indent=2) for n, d in layouts.items()}}
        gen = str(ROOT / "server" / "gen")         # the contract stubs (the root
        if gen not in sys.path:                    # conftest adds them under pytest)
            sys.path.insert(0, gen)
        from ferrodac.net import convert
        wire = convert.project_from_proto(convert.project_to_proto(rec))
        self.hub.take(wire, "")
        return wire

    def record_layout(self, name: str) -> "dict | None":
        rec = self.hub.record() or {}
        raw = (rec.get("layouts") or {}).get(name)
        return json.loads(raw) if raw else None

    def remote_layout(self, name: str) -> "dict | None":
        """``layouts/<name>.json`` on the remote's main branch (None: not there)."""
        proc = subprocess.run(["git", "-C", str(self.remote), "show",
                               f"main:layouts/{name}.json"], capture_output=True,
                              text=True, encoding="utf-8")
        return json.loads(proc.stdout) if proc.returncode == 0 else None

    def close(self) -> None:
        for b in list(self.benches):
            try:
                b.quit()
            except Exception:                 # noqa: BLE001 — teardown goes on
                b.kill()


# -- reading what a bench shows ------------------------------------------------------
def rows(state: dict) -> list:
    from ferrodac.core import arrangement as A
    return A.panel_rows_of((state.get("session") or {}).get("layout") or {})


def shown(state: dict):
    """The arrangement a bench shows, as a canonical tree fitted to its panels,
    decoded from Qt's own state of its workspace and group boxes."""
    from ferrodac.core import arrangement as A
    tree, _floating = A.tree_from_session(state["session"])
    return A.fit(tree, rows(state))


def titles(state: dict) -> dict:
    """{panel id: title} of a bench's dashboard (its content, as a user reads it)."""
    layout = (state.get("session") or {}).get("layout") or {}
    return {p["id"]: p.get("title") for p in layout.get("panels") or []}


def max_points(a, b) -> float:
    """The largest split difference between two trees, in points (inf when their
    structure or tab order differs; the front tab is not compared)."""
    from ferrodac.core import arrangement as A
    return A.max_error(A.canonical(a), A.canonical(b))


def moved(a, b, scope: str = "") -> float:
    """How far the splits of one scope moved from tree ``a`` to tree ``b``, in
    points: the workspace (``""``) or the group box ``scope``. Infinite when the
    scope's structure or tab order changed (a separator drag never does that)."""
    import math

    from ferrodac.core import arrangement as A
    worst = 0.0
    for where, kind, pp in A.errors(A.canonical(a), A.canonical(b)):
        head = where.split("/")[0]
        mine = head.startswith(f"{scope}:") if scope else ":" not in head
        if not mine or kind == "front tab":
            continue
        if kind not in ("proportion", "area"):
            return math.inf
        worst = max(worst, pp)
    return worst
