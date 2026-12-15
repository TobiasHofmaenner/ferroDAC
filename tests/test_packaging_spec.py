"""packaging/ferrodac.spec: the one-dir layout and the Qt TOC filter (stack-F8).

The release build is a one-dir app (EXE with exclude_binaries=True + COLLECT), so
nothing is extracted to a temp dir on launch; the CI build jobs self-check it from
the unpacked release zip (.github/workflows/build.yml). The self-check never opens
the document view, so nothing there would notice a filter that also dropped the
English QtWebEngine locale pak. These tests pin the filter and the layout without
PyInstaller: the spec is parsed, and only the filter's own definitions are run.
"""

import ast
import os
import re
import sys

import pytest

_SPEC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "packaging", "ferrodac.spec")


def _tree():
    with open(_SPEC, encoding="utf-8") as f:
        return ast.parse(f.read(), _SPEC)


def _unused_qt_file():
    """The spec's ``_unused_qt_file``, run with only ``_ENGLISH`` beside it."""
    nodes = [n for n in _tree().body
             if (isinstance(n, ast.FunctionDef) and n.name == "_unused_qt_file")
             or (isinstance(n, ast.Assign)
                 and any(getattr(t, "id", None) == "_ENGLISH" for t in n.targets))]
    assert len(nodes) == 2, "spec lost _ENGLISH or _unused_qt_file"
    ns = {"re": re, "os": os}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), _SPEC, "exec"), ns)
    return ns["_unused_qt_file"]


# (TOC dest name, dropped?) — Linux wheel (PySide6/Qt/...) and Windows (PySide6\...)
_CASES = [
    ("PySide6/Qt/qml/QtQuick/qmldir", True),
    ("PySide6/Qt/qml/QtQuick/libqtquick2plugin.so", True),
    ("PySide6\\qml\\QtWebEngine\\qtwebenginequickplugin.dll", True),
    ("PySide6/Qt/translations/qtbase_de.qm", True),
    ("PySide6/Qt/translations/qt_help_pt_BR.qm", True),
    ("PySide6\\translations\\qtwebengine_locales\\de.pak", True),
    ("PySide6/Qt/translations/qtwebengine_locales/zh-TW.pak", True),
    ("PySide6/Qt/translations/qt_en.qm", False),
    ("PySide6/Qt/translations/qt_help_en.qm", False),
    ("PySide6\\translations\\qtbase_en.qm", False),
    ("PySide6/Qt/translations/qtwebengine_locales/en-US.pak", False),
    ("PySide6\\translations\\qtwebengine_locales\\en-GB.pak", False),
    # the Qt Quick/QML libraries stay: QtWebEngine links them
    ("PySide6/Qt/lib/libQt6Qml.so.6", False),
    ("PySide6\\Qt6Quick.dll", False),
    ("PySide6\\QtQml.pyd", False),
    ("PySide6/Qt/plugins/platforms/libqxcb.so", False),
    ("PySide6\\resources\\qtwebengine_resources.pak", False),
    ("PySide6/Qt/libexec/QtWebEngineProcess", False),
    # outside the Qt tree nothing is touched
    ("ferrodac/ui/web/dist/index.html", False),
    ("cv2/data/translations/x_de.qm", False),
    ("PySide6", False),
]


@pytest.mark.parametrize("name, dropped", _CASES)
def test_qt_filter_drops_qml_and_non_english_translations(name, dropped):
    assert _unused_qt_file()(name) is dropped


def _call(name):
    calls = [n for n in ast.walk(_tree()) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Name) and n.func.id == name]
    assert len(calls) == 1, f"expected one {name}(...) call in the spec"
    return calls[0]


def test_spec_builds_one_dir():
    """EXE leaves the binaries out (no one-file payload to extract on every launch)
    and COLLECT lays them and the data files out beside it."""
    exe = _call("EXE")
    kw = {k.arg: k.value for k in exe.keywords}
    flag = kw.get("exclude_binaries")
    assert isinstance(flag, ast.Constant) and flag.value is True
    assert [ast.unparse(a) for a in exe.args] == ["pyz", "a.scripts", "[]"]
    coll = _call("COLLECT")
    assert [ast.unparse(a) for a in coll.args] == ["exe", "a.binaries", "a.datas",
                                                   "mingit"]
    assert {k.arg: ast.literal_eval(k.value) for k in coll.keywords}["name"] == "ferroDAC"


# -- the bundled git (MinGit) of the Windows build --------------------------------

_ROOT = os.path.dirname(os.path.dirname(_SPEC))


def _mingit_toc(monkeypatch, mingit_dir):
    """Run the spec's MinGit block (``mingit = []`` … its ``if _MINGIT:``) with
    FERRODAC_MINGIT=``mingit_dir`` ("" = unset); returns the ``mingit`` TOC."""
    body = _tree().body
    start = next(i for i, n in enumerate(body) if isinstance(n, ast.Assign)
                 and any(getattr(t, "id", None) == "mingit" for t in n.targets))
    nodes = body[start:start + 3]
    assert isinstance(nodes[-1], ast.If) and ast.unparse(nodes[-1].test) == "_MINGIT"
    if mingit_dir:
        monkeypatch.setenv("FERRODAC_MINGIT", str(mingit_dir))
    else:
        monkeypatch.delenv("FERRODAC_MINGIT", raising=False)
    ns = {"os": os, "sys": sys, "ROOT": _ROOT}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), _SPEC, "exec"), ns)
    return ns["mingit"]


def test_spec_ships_mingit_as_is_with_its_licence_and_source_offer(tmp_path, monkeypatch):
    """Every file of the unpacked MinGit under mingit/, as DATA handed straight to
    COLLECT (never through Analysis, which would reclassify its .exe/.dll files and
    pull their OpenSSL/curl beside Python's), plus the GPLv2 text and the offer."""
    m = tmp_path / "MinGit"
    for rel in ("cmd/git.exe", "ucrt64/bin/libcurl-4.dll", "usr/bin/sh.exe", "LICENSE.txt",
                "etc/gitconfig"):
        (m / rel).parent.mkdir(parents=True, exist_ok=True)
        (m / rel).write_bytes(b"x")
    toc = _mingit_toc(monkeypatch, m)
    dest = {d.replace("\\", "/"): (src, kind) for d, src, kind in toc}
    assert {k for _, k in dest.values()} == {"DATA"}
    for rel in ("cmd/git.exe", "ucrt64/bin/libcurl-4.dll", "usr/bin/sh.exe",
                "LICENSE.txt", "etc/gitconfig"):
        assert dest[f"mingit/{rel}"][0] == os.path.join(str(m), *rel.split("/"))
    assert dest["mingit/COPYING.GPLv2.txt"][0] == os.path.join(_ROOT, "LICENSE")
    offer = dest["mingit/SOURCE-OFFER.txt"][0]
    assert os.path.isfile(offer) and os.path.isfile(os.path.join(_ROOT, "LICENSE"))
    with open(os.path.join(_ROOT, "LICENSE"), encoding="utf-8") as f:
        assert "GNU GENERAL PUBLIC LICENSE" in f.read(200)
    assert len(toc) == 7
    assert _mingit_toc(monkeypatch, "") == []             # unset: no git bundled
    (m / "cmd" / "git.exe").unlink()                      # set, but not a MinGit
    with pytest.raises(SystemExit, match="no cmd/git.exe"):
        _mingit_toc(monkeypatch, m)


def test_windows_build_fetches_a_pinned_standard_mingit():
    """build-windows downloads ONE pinned MinGit (standard, not BusyBox: the sync's
    credential helper needs sh), checks its SHA-256 before use, hands it to the spec
    via FERRODAC_MINGIT — and the shipped source offer names that same build."""
    import yaml
    with open(os.path.join(_ROOT, ".github", "workflows", "build.yml"),
              encoding="utf-8") as f:
        wf = yaml.safe_load(f)
    steps = wf["jobs"]["build-windows"]["steps"]
    names = [st.get("name", "") for st in steps]
    i = next(i for i, n in enumerate(names) if n.startswith("Fetch MinGit"))
    assert i < names.index("Build the app folder and its zip")
    env, run = steps[i]["env"], steps[i]["run"]
    assert re.fullmatch(r"v\d+\.\d+\.\d+\.windows\.\d+", env["MINGIT_TAG"])
    assert re.fullmatch(r"MinGit-[\d.]+-64-bit\.zip", env["MINGIT_ZIP"])   # no busybox
    assert re.fullmatch(r"[0-9a-f]{64}", env["MINGIT_SHA256"])
    assert "github.com/git-for-windows/git/releases/download/" in run
    assert run.index("Get-FileHash") < run.index("Expand-Archive")   # verified first
    assert "exit 1" in run and "FERRODAC_MINGIT=" in run and "GITHUB_ENV" in run
    with open(os.path.join(_ROOT, "packaging", "mingit", "SOURCE-OFFER.txt"),
              encoding="utf-8") as f:
        offer = f.read()
    for value in (env["MINGIT_TAG"], env["MINGIT_ZIP"], env["MINGIT_SHA256"]):
        assert value in offer, f"SOURCE-OFFER.txt does not name {value}"
    # the written offer (GPLv2 §3(b)) says where to ask: an address, not just "ask"
    offer_part = offer[offer.index("Written offer"):]
    assert re.search(r"https://github\.com/\S+/issues", offer_part), offer_part
