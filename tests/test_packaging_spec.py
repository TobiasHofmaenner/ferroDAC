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
    assert [ast.unparse(a) for a in coll.args] == ["exe", "a.binaries", "a.datas"]
    assert {k.arg: ast.literal_eval(k.value) for k in coll.keywords}["name"] == "ferroDAC"
