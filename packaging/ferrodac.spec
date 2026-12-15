# PyInstaller spec for ferroDAC.
#
# Build ON WINDOWS (or a Windows CI runner), from the repo root:
#
#     uv sync --locked --group package
#     uv run pyinstaller packaging/ferrodac.spec
#
# Result: dist/ferroDAC/ — a one-dir app: ferroDAC.exe (windowed, x86-64) plus the
# _internal/ folder it loads Python, Qt and the data files from (release CI ships the
# folder as a zip). Verify it with
# `dist/ferroDAC/ferroDAC.exe --self-check --self-check-out selfcheck.json` (exit 0 =
# every required check passed; ferrodac/selfcheck.py) — both CI build jobs do.
#
# What blocks a build: the local store (zarr + numcodecs), units (pint +
# uncertainties) and hub networking (grpc + the contract stubs) are REQUIRED — a
# missing or unimportable one aborts the build instead of shipping a degraded exe.
# The General OCR engine is optional: a miss prints a CI ::warning:: and the build
# goes on (OCR then degrades to Tesseract at runtime).
#
# NOTE: PyInstaller does not cross-compile. Running this on Linux produces a
# Linux binary, not a Windows .exe. OCR (camera text detection) additionally
# needs Tesseract installed separately on the target machine; it degrades
# gracefully if `tesseract` is not on PATH.
#
# The Windows release also bundles git (MinGit, see "Git for Windows" below):
# point FERRODAC_MINGIT at an unpacked MinGit zip before building — release CI
# downloads the pinned one (.github/workflows/build.yml).

import importlib
import os
import re
import sys

from PyInstaller.utils.hooks import (collect_all, collect_submodules,
                                     collect_data_files, collect_dynamic_libs)

# The spec lives in packaging/; the app lives one level up. SPECPATH is the
# directory containing this spec file (injected by PyInstaller).
ROOT = os.path.abspath(os.path.join(SPECPATH, os.pardir))

# The generated gRPC contract (ferrodac_contract) lives outside the ferrodac
# package, under server/gen — put it on the path *before* any collect_submodules
# so it's importable while PyInstaller analyses ferrodac.net.
GEN = os.path.join(ROOT, "server", "gen")
if GEN not in sys.path:
    sys.path.insert(0, GEN)

# Device drivers are discovered dynamically (the registry imports them at
# runtime), so PyInstaller's static analysis can't see them — pull the whole
# package in explicitly so every driver/source is bundled.
hiddenimports = collect_submodules("ferrodac")
# collect_submodules("ferrodac") has proven UNRELIABLE on the Windows CI runner:
# it silently returned a list WITHOUT ferrodac.devices.*, so the drivers (incl.
# the sim devices) were never bundled and the app saw zero devices. Bundle each
# device module explicitly — driven from the SAME constant the runtime fallback
# uses, so a new driver can never be bundled-but-not-imported (or missing from
# both, as the LSC was → invisible on the frozen binary).
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
from ferrodac.core.registry import _BUILTIN_DEVICE_MODULES  # noqa: E402
hiddenimports += [f"ferrodac.devices.{m}" for m in _BUILTIN_DEVICE_MODULES]
# pyqtgraph loads a lot lazily; include its submodules but skip the optional 3D
# OpenGL package (needs PyOpenGL, which we don't use) — and the examples/jupyter/
# canvas trees, whose IMPORT during collection initializes Qt and kills the
# analysis child on a headless CI runner ("no Qt platform plugin", exit -6).
hiddenimports += collect_submodules(
    "pyqtgraph",
    filter=lambda name: not name.startswith(
        ("pyqtgraph.opengl", "pyqtgraph.examples", "pyqtgraph.jupyter",
         "pyqtgraph.canvas")
    ),
)
# pyserial picks its port-enumeration backend at runtime by platform, so the
# Windows one (serial.tools.list_ports_windows) is invisible to static analysis;
# pull every serial submodule in or the frozen app can't list COM ports at all.
hiddenimports += collect_submodules("serial")
# pyusb loads its libusb backend (usb.backend.libusb1) by name at runtime; the
# edwards_next driver's raw-USB path needs it in the frozen Linux build.
hiddenimports += collect_submodules("usb")
# segno (phone-pairing QR) is imported lazily inside qr_pixmap() and picks its PNG
# writer by name at runtime, so static analysis misses the writer submodule — pull
# the whole package in or the frozen app silently falls back to a text QR.
hiddenimports += collect_submodules("segno")
hiddenimports += [
    "PySide6.QtMultimedia",          # camera capture
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtNetwork",             # the multimedia ffmpeg backend pulls this
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtSvg",
    "PySide6.QtWebEngineWidgets",    # in-app document view (Docs / editor / collab)
    "PySide6.QtWebEngineCore",       # → pulls the QtWebEngineProcess + resources hook
    "PySide6.QtWebChannel",          # the Qt↔JS bridge for the editor
    "cv2",                           # vision preprocessing
    "psutil",                        # Timeline perf HUD (runtime import in PerfStrip)
]

datas = collect_data_files("pyqtgraph")
# Bundle the window/taskbar icon so the running app can load it.
datas += [(os.path.join(ROOT, "ferrodac", "assets", "app.png"), "ferrodac/assets")]

# Guidance playbooks (markdown) — the GuidanceLibrary os.listdir(BUILTIN_DIR)s these
# at runtime; without them in datas, guidance.list is silently empty in the frozen app.
_GUIDE = os.path.join(ROOT, "ferrodac", "guidance")
for _f in os.listdir(_GUIDE):
    if _f.endswith(".md"):
        datas += [(os.path.join(_GUIDE, _f), "ferrodac/guidance")]

# Built-in procedures (DESIGN §18.4): data files, not a package (no __init__.py), so
# the analysis never collects them as modules. procedures/loader.py os.listdir()s the
# folder at runtime; without these the add dialog offers no built-ins in the frozen
# app. The .py files are exec'd from their path, the .md files are report templates.
_PROC = os.path.join(ROOT, "ferrodac", "procedures", "library")
for _f in os.listdir(_PROC):
    if _f.endswith((".py", ".md")):
        datas += [(os.path.join(_PROC, _f), "ferrodac/procedures/library")]

# The in-app document view (Docs / editor / live collaboration) is a QtWebEngine
# page that loads the OFFLINE web bundle under ferrodac/ui/web/dist (built by
# esbuild, committed — no CDN at runtime). Ship the whole tree (HTML/JS/CSS + the
# KaTeX fonts), preserving its path so docs.py's `_DIST` resolves inside the frozen
# app. Without this the Docs panel can't load its page.
_WEB = os.path.join(ROOT, "ferrodac", "ui", "web", "dist")
for _dp, _dn, _fn in os.walk(_WEB):
    for _f in _fn:
        datas += [(os.path.join(_dp, _f), os.path.relpath(_dp, ROOT))]

binaries = []

# Git for Windows (MinGit). Project history and the hub file sync shell out to
# `git` (DESIGN §8.2), and a lab PC without git used to fail silently. Release CI
# downloads the official MinGit zip (pinned version + SHA-256; the standard build,
# not the BusyBox one: the sync's credential helper runs in its sh) and unpacks it
# into $FERRODAC_MINGIT. It ships UNMODIFIED as _internal/mingit/, with the GPLv2
# text (this repo's LICENSE) and a source offer beside it; in the frozen app
# ferrodac/__init__.py puts mingit/cmd first on PATH (core/gitbin.py).
# Its files go to COLLECT as plain DATA entries, NOT through Analysis: Analysis
# would reclassify MinGit's .exe/.dll files as binaries and pull their
# dependencies (MinGit's own OpenSSL, curl, ...) into _internal/ beside Python's.
# A Windows build without the variable warns and ships no git (the frozen
# self-check's required "git" check then fails it); a variable that does not point
# at a MinGit aborts the build.
mingit = []
_MINGIT = os.environ.get("FERRODAC_MINGIT", "")
if _MINGIT:
    if not os.path.isfile(os.path.join(_MINGIT, "cmd", "git.exe")):
        raise SystemExit(f"[ferrodac.spec] FERRODAC_MINGIT={_MINGIT!r} is not an "
                         "unpacked MinGit (no cmd/git.exe)")
    for _dp, _dn, _fn in os.walk(_MINGIT):
        for _f in _fn:
            _src = os.path.join(_dp, _f)
            mingit.append((os.path.join("mingit", os.path.relpath(_src, _MINGIT)),
                           _src, "DATA"))
    mingit += [
        (os.path.join("mingit", "COPYING.GPLv2.txt"), os.path.join(ROOT, "LICENSE"),
         "DATA"),
        (os.path.join("mingit", "SOURCE-OFFER.txt"),
         os.path.join(ROOT, "packaging", "mingit", "SOURCE-OFFER.txt"), "DATA"),
    ]
    print(f"[ferrodac.spec] bundling MinGit from {_MINGIT}: {len(mingit)} files")
elif sys.platform == "win32":
    print("::warning::[ferrodac.spec] MinGit not bundled (FERRODAC_MINGIT is unset): "
          "the app will need a git on PATH")


def _require(*modules):
    """Import modules a release cannot ship without, in this build process.
    PyInstaller's collect_* helpers only WARN about a package that is missing or
    fails to import and return nothing, so the build would go on and freeze an exe
    without it; an ImportError here aborts the build instead."""
    for _m in modules:
        importlib.import_module(_m)


# Local data store (DESIGN §7.4) — REQUIRED. zarr 3.x registers codecs via entry
# points and numcodecs ships compiled codecs, both of which PyInstaller misses
# without collect_all. Not wrapped: any error here aborts the build (a store that
# fails at runtime leaves the app recording into RAM only).
_require("zarr", "numcodecs", "numcodecs.blosc", "numcodecs.zstd")
for _pkg in ("zarr", "numcodecs"):
    _d, _b, _h = collect_all(_pkg)
    datas += _d
    binaries += _b
    hiddenimports += _h

# Units & uncertainty (DESIGN §19) — REQUIRED. pint ships a data file
# (default_en.txt) that its PyInstaller hook normally collects, but
# collect_submodules("ferrodac") has proven unreliable on the Windows runner (see the
# devices note above) — so pull pint's data explicitly and name both libs as hidden
# imports to guarantee they're frozen. Not wrapped: any error aborts the build.
_require("pint", "uncertainties", "uncertainties.unumpy")
_pd, _pb, _ph = collect_all("pint")
datas += _pd
binaries += _pb
hiddenimports += _ph
hiddenimports += ["uncertainties", "uncertainties.unumpy"]

# The "General" OCR engine (RapidOCR / ONNX Runtime) — bundle its models + libs.
# OPTIONAL: wrapped so a packaging hiccup can't break the build, but reported as a
# GitHub Actions ::warning:: annotation; the engine degrades to Tesseract at
# runtime if it isn't bundled.
try:
    _require("rapidocr_onnxruntime", "onnxruntime")
    hiddenimports += collect_submodules("rapidocr_onnxruntime")
    hiddenimports += collect_submodules("onnxruntime")
    hiddenimports += ["pyclipper", "shapely"]
    datas += collect_data_files("rapidocr_onnxruntime")   # the .onnx models + yaml
    datas += collect_data_files("onnxruntime")
    binaries += collect_dynamic_libs("onnxruntime")
    binaries += collect_dynamic_libs("shapely")
except Exception as exc:                                   # noqa: BLE001
    print(f"::warning::[ferrodac.spec] general OCR engine not bundled: {exc}")

# Hub networking (gRPC) — REQUIRED. The contract stubs live under server/gen
# (outside the ferrodac package); bundle them plus grpc + the protobuf runtime.
# Importing the _grpc stub also validates the grpc/protobuf runtimes against the
# gencode. Not wrapped: any error aborts the build (at runtime a missing piece
# would only turn networking off via net.GRPC_AVAILABLE).
_require("grpc", "google.protobuf", "ferrodac_contract.v1.data_plane_pb2",
         "ferrodac_contract.v1.data_plane_pb2_grpc")
hiddenimports += collect_submodules("ferrodac_contract")
grpc_datas, grpc_bins, grpc_hidden = collect_all("grpc")
datas += grpc_datas
binaries += grpc_bins
hiddenimports += grpc_hidden
hiddenimports += collect_submodules("google.protobuf")

# Keep only PySide6: exclude the other Qt bindings so qtpy resolves to PySide6
# and we don't bundle a second toolkit (opencv-python-headless also avoids
# shipping its own Qt).
excludes = [
    "PyQt5", "PyQt6", "PySide2",
    "OpenGL", "pyqtgraph.opengl", "pyqtgraph.examples",
    "tkinter", "matplotlib", "IPython", "pytest", "numpy.testing",
]

a = Analysis(
    [os.path.join(ROOT, "main.py")],     # absolute-import launcher (see main.py)
    pathex=[ROOT, GEN],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

# Never ship the host graphics stack or the GCC runtime (Linux): the target's
# GPU drivers (Mesa/DRI) must load against the TARGET's own libGL/libstdc++
# family. Bundling the builder's (Ubuntu 22.04) copies made Qt's GLX init
# abort on newer distros ("Could not initialize GLX" + SIGABRT on Kali,
# 2026-07-09) — the canonical frozen-Qt-on-Linux failure.
_NEVER_BUNDLE = ("libGL.so", "libGLX", "libEGL.so", "libGLdispatch",
                 "libOpenGL.so", "libgbm", "libdrm", "libglapi",
                 "libstdc++", "libgcc_s",
                 # the xcb family too: bundling the builder's libxcb.so.1 while
                 # Qt dlopens the TARGET's libxcb-cursor.so.0 mixes two xcb
                 # stacks — the xcb smoke caught the plugin refusing to load.
                 # X protocol bindings are stable ABI on every Linux desktop.
                 "libxcb")


def _wheel_vendored(name):
    """A library a wheel vendors in its ``<dist>.libs/`` dir (auditwheel): its
    SONAME is hash-mangled (``libdrm-b0291a67.so.2.4.0``), so it is a private
    copy only that package links against and never stands in for the target's
    own stack. Stripping one breaks its package: the frozen Linux binary's
    self-check found cv2 failing to import without its libdrm-<hash>
    (opencv-python-headless), and Pillow's _imaging (rapidocr imports PIL) links
    a libxcb-<hash> the same way."""
    return os.path.dirname(name.replace("\\", "/")).endswith(".libs")


a.binaries = [(name, path, kind) for (name, path, kind) in a.binaries
              if _wheel_vendored(name)
              or not os.path.basename(name).startswith(_NEVER_BUNDLE)]
# Belt for the same class: opencv wheels ship their own Qt tree (cv2/qt) that
# hijacks plugin resolution in the frozen app. The env bans full opencv-python
# (uv override), but strip any cv2/qt remnant so a transitive reintroduction
# can never break the platform plugin again.
a.binaries = [b for b in a.binaries if "cv2/qt" not in b[0].replace("\\", "/")]
a.datas = [d for d in a.datas if "cv2/qt" not in d[0].replace("\\", "/")]

# Qt files the app never loads (stack-F8): the QML module tree — no QML or Qt Quick
# is used (the document view is a QWebEngineView widget: it links the Qt Quick
# libraries, which stay, but imports no QML module) — and every translation that is
# not English: the UI is English and installs no QTranslator, and QtWebEngine falls
# back to its en-US.pak for a locale it has no .pak for. The Qt tree is PySide6/ in
# the Windows wheel and PySide6/Qt/ in the Linux one.
_ENGLISH = re.compile(r"(?:^|_)en(?:[-_][A-Za-z]+)?\.(?:qm|pak)$")


def _unused_qt_file(name):
    """True for a bundled file under the Qt tree's qml/, or under its translations/
    unless English (qt_en.qm, qtbase_en.qm, qtwebengine_locales/en-US.pak, ...)."""
    parts = name.replace("\\", "/").split("/")
    if parts[0] != "PySide6":
        return False
    sub = parts[2:] if parts[1:2] == ["Qt"] else parts[1:]
    if sub[:1] == ["qml"]:
        return True
    return sub[:1] == ["translations"] and not _ENGLISH.search(parts[-1])


a.binaries = [b for b in a.binaries if not _unused_qt_file(b[0])]
a.datas = [d for d in a.datas if not _unused_qt_file(d[0])]

pyz = PYZ(a.pure)

# One-dir build (stack-F8): the EXE holds only the bootloader and the Python code,
# and COLLECT lays the binaries and data files out beside it in _internal/. A
# one-file exe carried them all inside itself and extracted the whole ~1 GB payload
# to a temp dir on every launch.
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ferroDAC",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,        # set True for a debug console
    disable_windowed_traceback=False,
    icon=os.path.join(ROOT, "packaging", "app.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    mingit,               # _internal/mingit/, copied as is (see "Git for Windows")
    strip=False,
    upx=False,
    name="ferroDAC",
)
