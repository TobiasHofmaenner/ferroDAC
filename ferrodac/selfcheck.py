"""Release self-check: ``ferroDAC --self-check [--self-check-out FILE]``.

Proves that a build (above all the FROZEN one: PyInstaller misses what it cannot
see statically, and a miss used to ship as a silently degraded exe) has
everything a release needs. The build jobs run the frozen binary with it
(.github/workflows/build.yml) and fail the release on a non-zero exit.

Each check is ``(name, required, fn)``; ``fn`` returns a detail string or raises.
The report is JSON ``{ok, version, frozen, platform, checks[]}``, one entry per
check ``{name, required, ok, detail, seconds}``, written to ``out_path`` (or
printed when there is none). It is rewritten after every check, with ``ok`` false
until the last one is done, so a run that crashes still leaves the checks it got
through. The exit code is 0 iff every required check passes.

Checks, in order: ``imports`` (the modules PyInstaller tends to miss), ``units``
(pint and its registry data), ``contract`` (hub networking: grpc + the generated
stubs, ``net.GRPC_AVAILABLE``), ``store`` (a Zarr round-trip in a temp dir),
``drivers`` (every builtin device module imports and registers its drivers),
``assets`` (bundled data files), ``git`` (git runs, commits and answers the hub
sync's credential helper; required only in the Windows build, which bundles
MinGit and must run THAT git), ``preview`` (``--migrate --dry-run`` is in the bundle
and writes its report), ``ocr`` (the General OCR engine; NOT required:
OCR is optional in a release) and, unless ``gui=False``, ``gui`` (a hidden
MainWindow is built on a temp data root and must have its durable store).

This module imports nothing heavy at module level: main.py and
``python -m ferrodac`` dispatch ``--self-check`` here before ``ferrodac.ui.app``
is imported, so an import that fails is reported by its check instead of
aborting the run. The gui check uses the platform the environment selects
(QT_QPA_PLATFORM; CI: offscreen on Windows, Xvfb on Linux) and falls back to
offscreen on a Linux host with no display.
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import platform
import sys
import tempfile
import time

# Modules the frozen app needs but PyInstaller's static analysis can miss (entry-point
# codecs, compiled extensions, runtime-selected backends, lazily imported packages).
_IMPORTS = (
    "zarr", "numcodecs.blosc", "numcodecs.zstd",
    "pint", "uncertainties", "uncertainties.unumpy",
    "serial.tools.list_ports", "segno", "cv2", "psutil",
    "PySide6.QtWebEngineWidgets", "PySide6.QtMultimedia",
)


class CheckFailed(Exception):
    """A check's failure; its message is the report's detail as is."""


def _pkg_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


# -- checks ----------------------------------------------------------------------
def _check_imports() -> str:
    failed = []
    for name in _IMPORTS:
        try:
            importlib.import_module(name)
        except Exception as exc:                      # noqa: BLE001 — reported
            failed.append(f"{name} ({type(exc).__name__}: {exc})")
    if failed:
        raise CheckFailed("not importable: " + "; ".join(failed))
    return f"{len(_IMPORTS)} modules import"


def _check_units() -> str:
    from ferrodac.core.units import convert
    got = convert(1, "mbar", "Pa")
    if got is None or not math.isclose(got, 100.0, rel_tol=1e-9):
        raise CheckFailed(f"convert(1, 'mbar', 'Pa') = {got!r}, expected 100.0")
    return "1 mbar = 100 Pa"


def _check_contract() -> str:
    from ferrodac import net
    if not net.GRPC_AVAILABLE:
        raise CheckFailed(net.GRPC_UNAVAILABLE_REASON or "GRPC_AVAILABLE is False")
    return f"grpc + contract stubs import (CONTRACT_VERSION {net.CONTRACT_VERSION})"


def _check_store() -> str:
    """Write, finalize, read back, query and reopen a scalar epoch, then write and
    read back a trace epoch, in a temp dir. The key carries ':' (illegal in Windows
    paths) like real device ids, so the on-disk name encoding is exercised too."""
    import numpy as np

    from ferrodac.store import ZarrStore

    n = 5000
    key, trace_key = "selfcheck:dev/p", "selfcheck:dev/spec"
    t = 1.7e9 + np.arange(n) * 0.1
    v = 1e-6 * (1.0 + 0.5 * np.sin(np.arange(n) / 50.0))
    with tempfile.TemporaryDirectory(prefix="ferrodac-selfcheck-store-",
                                     ignore_cleanup_errors=True) as d:
        root = os.path.join(d, "store.zarr")
        st = ZarrStore(root)
        st.add_source(key, name="selfcheck", unit="mbar")
        st.append(key, t, v, epoch="e0")
        st.finalize_rollups(key, "e0")
        rt, rv = st.read_raw(key, t[0], t[-1])
        if not (np.array_equal(rt, t) and np.array_equal(rv, v)):
            raise CheckFailed(f"read_raw round-trip differs ({len(rt)} of {n} samples)")
        qx, qy = st.query(key, t[0], t[-1], max_points=500)
        if not len(qx) or len(qx) != len(qy) or not np.isfinite(qy).any():
            raise CheckFailed(f"query returned {len(qx)} points")
        st = ZarrStore(root)                                    # reopen from disk
        got = st.epoch_lengths().get((key, "e0"))
        if got != n:
            raise CheckFailed(f"reopened epoch_lengths: {got!r}, expected {n}")
        st.add_source(trace_key, name="selfcheck spectrum", dtype="trace")
        x = np.linspace(1.0, 50.0, 64)
        scans = np.vstack([np.exp(-((x - 10.0 * (i + 1)) ** 2)) for i in range(3)])
        for i in range(3):
            st.append_trace(trace_key, t[0] + i, x, scans[i], epoch="t0")
        blocks = st.read_raw_trace(trace_key, t[0] - 1, t[0] + 10)
        if (len(blocks) != 1 or len(blocks[0][0]) != 3
                or not np.array_equal(blocks[0][1], scans)
                or not np.array_equal(blocks[0][2], x)):
            raise CheckFailed(f"read_raw_trace round-trip differs ({len(blocks)} blocks)")
    return f"{n} samples + 3 scans round-trip; query {len(qx)} pts"


def _check_drivers() -> str:
    """Every concrete Device subclass a builtin device module defines is registered
    by load_builtin_drivers() (the frozen app imports exactly that module list)."""
    from ferrodac.core.device import Device
    from ferrodac.core.registry import (_BASE_DRIVER_IDS, _BUILTIN_DEVICE_MODULES,
                                        load_builtin_drivers)
    problems, defined = [], []
    for mod_name in _BUILTIN_DEVICE_MODULES:
        full = f"ferrodac.devices.{mod_name}"
        try:
            mod = importlib.import_module(full)
        except Exception as exc:                      # noqa: BLE001 — reported
            problems.append(f"{full} does not import ({type(exc).__name__}: {exc})")
            continue
        defined += [obj for obj in vars(mod).values()
                    if isinstance(obj, type) and issubclass(obj, Device)
                    and obj.__module__ == full
                    and not getattr(obj, "__abstractmethods__", None)
                    and getattr(obj, "driver", None) not in _BASE_DRIVER_IDS]
    loaded = set(load_builtin_drivers())
    problems += [f"{cls.__module__}.{cls.__name__} not registered"
                 for cls in defined if cls not in loaded]
    if problems:
        raise CheckFailed("; ".join(problems))
    return f"{len(loaded)} drivers: " + ", ".join(sorted(c.driver for c in loaded))


def _check_assets() -> str:
    """The data files the app loads by path at runtime (the frozen app finds them
    under the bundle's ferrodac/ tree, as the spec's datas place them)."""
    pkg = _pkg_dir()
    missing = [p for p in (os.path.join(pkg, "ui", "web", "dist", "index.html"),
                           os.path.join(pkg, "assets", "app.png"))
               if not os.path.isfile(p)]
    guidance = os.path.join(pkg, "guidance")
    try:
        guides = [f for f in os.listdir(guidance) if f.endswith(".md")]
    except OSError:
        guides = []
    if not guides:
        missing.append(os.path.join(guidance, "*.md"))
    library = os.path.join(pkg, "procedures", "library")   # the built-in procedures
    try:                                                    # (loader lists it)
        procs = [f for f in os.listdir(library) if f.endswith(".py")]
    except OSError:
        procs = []
    if not procs:
        missing.append(os.path.join(library, "*.py"))
    if missing:
        raise CheckFailed("missing: " + ", ".join(missing))
    return (f"web dist index.html, app.png, {len(guides)} guidance playbooks, "
            f"{len(procs)} built-in procedures")


def _bundles_git() -> bool:
    """The Windows release bundles MinGit (packaging/ferrodac.spec): there git is
    part of the build, so the git check is required."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def _check_git() -> str:
    """git runs: project history and the hub file sync need it (DESIGN §8.2). In
    the Windows build it is BUNDLED (MinGit): it must be in the bundle with its
    licence and source offer, and be the git that runs (ferrodac/__init__.py puts
    it first on PATH). Then, in a temp dir: a project commit, and the credential
    helper the sync injects answering ``git credential fill`` — it runs in git's
    sh, which a BusyBox MinGit would lack."""
    from ferrodac.core.gitbin import BUNDLED_DIR, bundle_dir, bundled_git_cmd, probe_git
    from ferrodac.core.proc import run_hidden
    from ferrodac.core.projectgit import ProjectRepo, _credential_helper

    probe = probe_git()
    if not probe.ok:
        raise CheckFailed(probe.error + (f" ({probe.path})" if probe.path else ""))
    where = probe.path
    if _bundles_git():
        cmd = bundled_git_cmd()
        mingit = os.path.join(bundle_dir(), BUNDLED_DIR)
        if not cmd:
            raise CheckFailed("the bundled MinGit is missing (no "
                              f"{os.path.join(mingit, 'cmd', 'git.exe')})")
        if (os.path.normcase(os.path.dirname(os.path.abspath(probe.path)))
                != os.path.normcase(os.path.abspath(cmd))):
            raise CheckFailed(f"git resolves to {probe.path}, not the bundled {cmd}")
        missing = [n for n in ("LICENSE.txt", "COPYING.GPLv2.txt", "SOURCE-OFFER.txt")
                   if not os.path.isfile(os.path.join(mingit, n))]
        if missing:
            raise CheckFailed("the bundled MinGit lacks " + ", ".join(missing))
        where = "bundled MinGit"
    with tempfile.TemporaryDirectory(prefix="ferrodac-selfcheck-git-",
                                     ignore_cleanup_errors=True) as d:
        proj = os.path.join(d, "project")
        os.makedirs(proj)
        with open(os.path.join(proj, "project.json"), "w", encoding="utf-8") as f:
            f.write("{}\n")
        repo = ProjectRepo(proj)
        if not repo.commit("self-check", author=("ferroDAC self-check",
                                                 "self-check@ferrodac.local")):
            raise CheckFailed(f"a project commit failed: {repo.last_error or 'no commit'}")
        args, env = _credential_helper(("self-check", "self-check-token"))
        r = run_hidden(["git", *args, "credential", "fill"],
                       input="protocol=https\nhost=self-check.invalid\n\n",
                       capture_output=True, text=True, timeout=60, cwd=d,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0",
                            "GCM_INTERACTIVE": "never", **env})
        if "password=self-check-token" not in (r.stdout or ""):
            why = [ln.strip() for ln in (r.stderr or "").splitlines() if ln.strip()]
            raise CheckFailed("the sync's credential helper did not answer"
                              + (f" ({why[0]})" if why else ""))
    return f"{probe.version} ({where}): a commit and the sync's credential helper work"


def _check_preview() -> str:
    """``--migrate --dry-run`` (migrate.py). Only main.py imports it, and somebody who
    needs it is about to upgrade a lab: it must be in the bundle with all it reads with."""
    from ferrodac import migrate
    with tempfile.TemporaryDirectory(prefix="ferrodac-selfcheck-preview-",
                                     ignore_cleanup_errors=True) as d:
        text, todo = migrate.report(d, git="")
    if todo or "Everything is fine" not in text:
        raise CheckFailed(f"the report on an empty data folder says: {text}")
    return "reports on an empty data folder"


def _check_ocr() -> str:
    """The General OCR engine builds its model (its .onnx files + config are data
    files). A fresh instance, so the app's shared engine state is not touched."""
    import shutil

    from rapidocr_onnxruntime import RapidOCR
    RapidOCR(intra_op_num_threads=1, inter_op_num_threads=1)
    tess = "on PATH" if shutil.which("tesseract") else "not on PATH"
    return f"General engine (PP-OCR) loads; tesseract {tess}"


def _check_gui() -> str:
    """Build a MainWindow (never shown) on a temp data root, as the app does, and
    require its durable store: store_writer, resolver and replay all exist."""
    if sys.platform.startswith("linux") and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")   # no display: no abort
    from ferrodac import _qtbinding  # noqa: F401  selects QT_API before qtpy import
    from qtpy.QtCore import QCoreApplication, QEvent, Qt
    from qtpy.QtWidgets import QApplication

    if QApplication.instance() is None:
        # as app.main(): QtWebEngine wants shared GL contexts before the app exists,
        # and garbage is collected on the GUI thread only
        QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
        QApplication(["ferroDAC", "--self-check"])
        from ferrodac.diagnostics import install_gui_thread_gc
        install_gui_thread_gc()

    from ferrodac.core.engine import Engine
    from ferrodac.core.manager import DeviceManager
    from ferrodac.core.registry import load_builtin_drivers
    from ferrodac.ui.app import MainWindow

    with tempfile.TemporaryDirectory(prefix="ferrodac-selfcheck-app-",
                                     ignore_cleanup_errors=True) as app_dir:
        engine = Engine()
        manager = DeviceManager(load_builtin_drivers(), engine=engine, registry=None)
        win = MainWindow(manager, engine, app_dir=app_dir, restore_last=False)
        try:
            missing = [n for n in ("store_writer", "resolver", "replay")
                       if getattr(win, n, None) is None]
            reason = getattr(win, "store_error", None)
        finally:
            win.close()                     # closeEvent: stops devices, engine, writer
            manager.stop()                  # idempotent
            win.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    if missing:
        raise CheckFailed(f"durable store disabled ({', '.join(missing)} None): "
                          f"{reason or 'no reason recorded'}")
    return "MainWindow builds with its durable store"


# -- runner ----------------------------------------------------------------------
def _checks(gui: bool) -> list:
    checks = [
        ("imports", True, _check_imports),
        ("units", True, _check_units),
        ("contract", True, _check_contract),
        ("store", True, _check_store),
        ("drivers", True, _check_drivers),
        ("assets", True, _check_assets),
        ("git", _bundles_git(), _check_git),
        ("preview", True, _check_preview),
        ("ocr", False, _check_ocr),
    ]
    if gui:
        checks.append(("gui", True, _check_gui))
    return checks


def _say(line: str) -> None:
    """Print when there is a console (a windowed frozen exe has sys.stdout None)."""
    if sys.stdout is not None:
        try:
            print(line, flush=True)
        except Exception:                             # noqa: BLE001,S110 — best-effort print
            pass


def _write(report: dict, out_path) -> None:
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)


def run(out_path=None, gui: bool = True) -> int:
    """Run every check, write the JSON report to ``out_path`` (printed when None)
    and return 0 iff every required check passed, else 1."""
    from ferrodac import __version__
    report = {"ok": False, "version": __version__,
              "frozen": bool(getattr(sys, "frozen", False)),
              "platform": platform.platform(), "checks": []}
    for name, required, fn in _checks(gui):
        t0 = time.perf_counter()
        try:
            detail, ok = str(fn() or ""), True
        except CheckFailed as exc:
            detail, ok = str(exc), False
        except Exception as exc:                      # noqa: BLE001 — a check's result
            detail, ok = f"{type(exc).__name__}: {exc}", False
        report["checks"].append({"name": name, "required": required, "ok": ok,
                                 "detail": detail,
                                 "seconds": round(time.perf_counter() - t0, 3)})
        _say(f"[{'ok' if ok else 'FAIL' if required else 'warn'}] {name}: {detail}")
        _write(report, out_path)                      # partial: survives a crash
    report["ok"] = all(c["ok"] for c in report["checks"] if c["required"])
    _write(report, out_path)
    if not out_path:
        _say(json.dumps(report, indent=2))
    _say(f"self-check {'passed' if report['ok'] else 'FAILED'}")
    return 0 if report["ok"] else 1


def _isolate(sandbox: str) -> None:
    """Point the app's config dir (XDG_CONFIG_HOME: Python devices, connectors) and
    its QSettings store at ``sandbox`` for this process, so the gui check neither
    reads the user's saved state nor writes to it."""
    os.environ["XDG_CONFIG_HOME"] = os.path.join(sandbox, "config")
    try:
        from ferrodac import _qtbinding  # noqa: F401  selects QT_API before qtpy import
        from qtpy.QtCore import QSettings
    except Exception:                                 # noqa: BLE001 — Qt missing: the
        return                                        # imports/gui checks report it
    QSettings.setDefaultFormat(QSettings.Format.IniFormat)
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope,
                      os.path.join(sandbox, "settings"))


def main(argv=None) -> int:
    """CLI entry (main.py / ``python -m ferrodac`` pass their arguments through):
    ``--self-check [--self-check-out FILE] [--self-check-no-gui]``. Runs the checks
    with the user's config and settings isolated in a temp dir (see _isolate);
    ``--self-check-no-gui`` skips the gui check (a core-only run). Unknown
    arguments are ignored. Returns the exit code."""
    parser = argparse.ArgumentParser(prog="ferroDAC --self-check")
    parser.add_argument("--self-check", action="store_true")
    parser.add_argument("--self-check-out", dest="out", default=None)
    parser.add_argument("--self-check-no-gui", dest="no_gui", action="store_true")
    args, _unknown = parser.parse_known_args(sys.argv[1:] if argv is None else argv)
    with tempfile.TemporaryDirectory(prefix="ferrodac-selfcheck-",
                                     ignore_cleanup_errors=True) as sandbox:
        _isolate(sandbox)
        return run(args.out, gui=not args.no_gui)


if __name__ == "__main__":
    raise SystemExit(main())
