"""The release self-check (ferrodac/selfcheck.py, ``--self-check``) and the app's
disabled-store warning.

The build jobs run the FROZEN binary with ``--self-check`` (.github/workflows/
build.yml) so a bundling miss fails the release instead of shipping a degraded exe.
These pin the same checks from source:
  * run(gui=False) passes every required check in the dev env, in-process
    (Qt-free: no QApplication);
  * a store failure is reported in the JSON with its error and a non-zero exit;
  * the gui check flags a window built with the durable store disabled;
  * ``python main.py --self-check --self-check-out f`` exits 0 with an ok report
    (the source-tree equivalent of the CI frozen run).
And the app side of the disabled store (decision: keep the degrade, but tell the
operator): a permanent status-bar label from construction, and the critical dialog
at most once per launch, never from the window's constructor.
"""

import json
import os
import subprocess
import sys

import pytest

from ferrodac import selfcheck

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _report(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _check(report, name):
    return next(c for c in report["checks"] if c["name"] == name)


def test_selfcheck_core_checks_pass_in_dev_env(tmp_path):
    out = tmp_path / "selfcheck.json"
    rc = selfcheck.run(str(out), gui=False)
    report = _report(out)
    failed = [c for c in report["checks"] if c["required"] and not c["ok"]]
    assert rc == 0, failed
    assert report["ok"] is True
    assert not failed
    names = [c["name"] for c in report["checks"]]
    assert names == ["imports", "units", "contract", "store", "drivers", "assets", "git",
                     "preview", "ocr"]
    assert _check(report, "ocr")["required"] is False      # OCR never blocks a release
    git = _check(report, "git")                            # required only where the
    assert git["required"] is False and git["ok"], git     # build bundles it (Windows)
    assert "credential helper work" in git["detail"]
    assert all(c["required"] for c in report["checks"] if c["name"] not in ("ocr", "git"))
    assert report["frozen"] is False
    assert report["version"] and report["platform"]


def test_selfcheck_reports_broken_store(tmp_path, monkeypatch):
    from ferrodac.store import ZarrStore

    def _append(self, *a, **k):
        raise OSError("disk unwritable (injected)")

    monkeypatch.setattr(ZarrStore, "append", _append)
    out = tmp_path / "selfcheck.json"
    assert selfcheck.run(str(out), gui=False) == 1
    report = _report(out)
    assert report["ok"] is False
    store = _check(report, "store")
    assert store["ok"] is False
    assert "OSError" in store["detail"]
    assert "disk unwritable (injected)" in store["detail"]
    # only the store failed: the exit code is the store's doing
    assert all(c["ok"] for c in report["checks"]
               if c["required"] and c["name"] != "store")


def test_selfcheck_main_parses_cli_and_returns_run_code(tmp_path, monkeypatch):
    """main(argv) parses the CLI the launchers pass through, isolates the config in
    a sandbox and returns run()'s code; --self-check-no-gui is the core-only run.
    (_isolate is stubbed: it rewires process-global settings, which belong to the
    test session here.)"""
    seen, sandboxes = {}, []

    def _run(out_path=None, gui=True):
        seen.update(out=out_path, gui=gui)
        return 1

    monkeypatch.setattr(selfcheck, "run", _run)
    monkeypatch.setattr(selfcheck, "_isolate", sandboxes.append)
    out = str(tmp_path / "r.json")
    assert selfcheck.main(["--self-check", "--self-check-out", out,
                           "--self-check-no-gui"]) == 1
    assert seen == {"out": out, "gui": False}
    assert selfcheck.main(["--self-check", "-platform", "offscreen"]) == 1
    assert seen == {"out": None, "gui": True}
    assert len(sandboxes) == 2 and not any(os.path.exists(s) for s in sandboxes)


@pytest.mark.ui
def test_selfcheck_gui_flags_disabled_store(qapp, tmp_path, monkeypatch):
    from ferrodac.store import ZarrStore

    def _init(self, *a, **k):
        raise RuntimeError("store unavailable (injected)")

    monkeypatch.setattr(ZarrStore, "__init__", _init)
    out = tmp_path / "selfcheck.json"
    assert selfcheck.run(str(out), gui=True) == 1
    gui = _check(_report(out), "gui")
    assert gui["required"] is True
    assert gui["ok"] is False
    assert "durable store disabled" in gui["detail"]
    assert "store unavailable (injected)" in gui["detail"]


@pytest.mark.ui
def test_main_py_self_check_subprocess(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    out = tmp_path / "selfcheck.json"
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen",
           "HOME": str(home), "USERPROFILE": str(home),
           "XDG_CONFIG_HOME": str(tmp_path / "xdg-config"),
           "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
           "XDG_CACHE_HOME": str(tmp_path / "xdg-cache")}
    try:
        r = subprocess.run([sys.executable, os.path.join(_ROOT, "main.py"),
                            "--self-check", "--self-check-out", str(out)],
                           capture_output=True, text=True, cwd=str(tmp_path),
                           env=env, timeout=180)
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"the self-check did not exit within 180 s: "
                    f"{exc.stdout!r} {exc.stderr!r}")
    log = r.stdout + r.stderr
    assert r.returncode == 0, (r.returncode, log)
    assert "Fatal Python error" not in log, log
    report = _report(out)
    assert report["ok"] is True, report
    gui = _check(report, "gui")
    assert gui["ok"] is True and gui["required"] is True, gui


# -- app.py: the disabled durable store is visible (decision 2) --------------------
def _break_store(monkeypatch):
    from ferrodac.store import ZarrStore

    def _init(self, *a, **k):
        raise RuntimeError("store unavailable (injected)")

    monkeypatch.setattr(ZarrStore, "__init__", _init)


def _record_critical(monkeypatch):
    from ferrodac.ui import app as app_mod
    calls = []
    monkeypatch.setattr(app_mod.QMessageBox, "critical",
                        staticmethod(lambda *a, **k: calls.append(a)))
    return calls


def test_disabled_store_shows_permanent_status_label(make_window, monkeypatch):
    from qtpy.QtWidgets import QLabel
    _break_store(monkeypatch)
    calls = _record_critical(monkeypatch)
    w = make_window(restore_last=False)
    assert w.store_writer is None and w.resolver is None and w.replay is None
    assert "store unavailable (injected)" in w.store_error
    labels = [lb for lb in w.statusBar().findChildren(QLabel)
              if "Durable store disabled" in lb.text()]
    assert len(labels) == 1
    assert "store unavailable (injected)" in labels[0].toolTip()
    assert calls == []                  # the constructor never pops a modal dialog


def test_disabled_store_dialog_once_per_launch(make_window, monkeypatch):
    _break_store(monkeypatch)
    calls = _record_critical(monkeypatch)
    w = make_window(restore_last=False)
    w.alert_store_disabled()
    w.alert_store_disabled()
    assert len(calls) == 1
    assert "store unavailable (injected)" in calls[0][2]


def test_healthy_store_has_no_label_and_no_dialog(make_window, monkeypatch):
    from qtpy.QtWidgets import QLabel
    calls = _record_critical(monkeypatch)
    w = make_window(restore_last=False)
    assert w.store_writer is not None and w.store_error is None
    assert not [lb for lb in w.statusBar().findChildren(QLabel)
                if "Durable store disabled" in lb.text()]
    w.alert_store_disabled()
    assert calls == []


def test_assets_check_needs_the_bundled_procedure_library(tmp_path, monkeypatch):
    """The frozen app lists ferrodac/procedures/library at runtime: a spec whose
    datas lose it must fail the release self-check, not ship without pump-down."""
    for rel in ("ui/web/dist/index.html", "assets/app.png", "guidance/a.md"):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("x")
    monkeypatch.setattr(selfcheck, "_pkg_dir", lambda: str(tmp_path))
    with pytest.raises(selfcheck.CheckFailed, match="procedures"):
        selfcheck._check_assets()
    lib = tmp_path / "procedures" / "library"
    lib.mkdir(parents=True)
    (lib / "pumpdown.md").write_text("x")
    with pytest.raises(selfcheck.CheckFailed, match="procedures"):
        selfcheck._check_assets()
    (lib / "pumpdown.py").write_text("x")
    assert "1 built-in procedures" in selfcheck._check_assets()


def _frozen_windows(monkeypatch, bundle):
    """Pretend to be the frozen Windows app whose bundle folder is ``bundle`` (the
    platform itself stays: shutil.which must keep working here)."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setattr(selfcheck, "_bundles_git", lambda: True)


def test_git_check_is_required_where_the_build_bundles_mingit(monkeypatch):
    assert dict((n, req) for n, req, _ in selfcheck._checks(False))["git"] is False
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert dict((n, req) for n, req, _ in selfcheck._checks(False))["git"] is True


def test_git_check_fails_a_windows_build_without_its_mingit(tmp_path, monkeypatch):
    """The CI runner has its own git on PATH, so 'git runs' alone would pass a build
    that lost the bundled MinGit: the check requires the bundled one."""
    _frozen_windows(monkeypatch, tmp_path)
    with pytest.raises(selfcheck.CheckFailed, match="the bundled MinGit is missing"):
        selfcheck._check_git()
    cmd = tmp_path / "mingit" / "cmd"                     # there, but not what runs
    cmd.mkdir(parents=True)
    (cmd / "git.exe").write_bytes(b"MZ")
    with pytest.raises(selfcheck.CheckFailed, match="not the bundled"):
        selfcheck._check_git()


def test_git_check_reports_a_missing_git(tmp_path, monkeypatch):
    empty = tmp_path / "no-git-here"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    with pytest.raises(selfcheck.CheckFailed, match="git is not installed"):
        selfcheck._check_git()
