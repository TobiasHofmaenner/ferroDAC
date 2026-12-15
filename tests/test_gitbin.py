"""core.gitbin — which git the app runs and whether it runs at all (DESIGN §8.2).

A lab PC without git failed silently for weeks ("[WinError 2]" in the log). The
Windows build bundles MinGit and the frozen app puts it first on PATH; a startup
probe says whether git runs, and why not (the app shows that in a chip)."""

import os
import sys

import pytest

from ferrodac.core import gitbin


def _fake_bundle(tmp_path):
    cmd = tmp_path / "bundle" / "mingit" / "cmd"
    cmd.mkdir(parents=True)
    (cmd / "git.exe").write_bytes(b"MZ")
    return tmp_path / "bundle", str(cmd)


def test_probe_finds_the_git_of_the_dev_env():
    p = gitbin.probe_git()
    assert p.ok and p.version.startswith("git version") and p.path and not p.error


def test_probe_says_git_is_not_installed(tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    p = gitbin.probe_git()
    assert not p.ok and p.error == gitbin.GIT_MISSING == "git is not installed"


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX shell-script stand-in")
@pytest.mark.parametrize("script, expect", [
    ("echo 'error while loading shared libraries: libpcre2' >&2; exit 127",
     "git does not run (error while loading shared libraries: libpcre2)"),
    ("exit 3", "git does not run (exit code 3)"),
    ("exec /bin/sleep 5", "git did not answer within 0.3 s"),
])
def test_probe_reports_a_git_that_does_not_run(tmp_path, monkeypatch, script, expect):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "git"
    fake.write_text(f"#!/bin/sh\n{script}\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    p = gitbin.probe_git(timeout=0.3)
    assert not p.ok and p.error == expect and p.path == str(fake)


def test_no_bundle_outside_the_frozen_app(tmp_path):
    assert gitbin.bundle_dir() == "" and gitbin.bundled_git_cmd() == ""
    assert gitbin.bundled_git_cmd(str(tmp_path)) == ""      # a bundle without MinGit
    env = {"PATH": "/usr/bin"}
    assert gitbin.use_bundled_git(str(tmp_path), env) == "" and env == {"PATH": "/usr/bin"}


def test_bundled_git_goes_first_on_path_once(tmp_path):
    base, cmd = _fake_bundle(tmp_path)
    env = {"PATH": os.pathsep.join(["/usr/bin", cmd, "/bin"])}
    assert gitbin.use_bundled_git(str(base), env) == cmd
    assert env["PATH"].split(os.pathsep) == [cmd, "/usr/bin", "/bin"]
    gitbin.use_bundled_git(str(base), env)                    # idempotent
    assert env["PATH"].split(os.pathsep) == [cmd, "/usr/bin", "/bin"]
    env = {}
    assert gitbin.use_bundled_git(str(base), env) == cmd and env["PATH"] == cmd


def test_the_frozen_app_puts_its_mingit_first_at_import(tmp_path, monkeypatch):
    """ferrodac/__init__.py runs it when the package is imported in a frozen app."""
    import ferrodac
    base, cmd = _fake_bundle(tmp_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(base), raising=False)
    monkeypatch.setenv("PATH", os.pathsep.join(["/usr/bin", "/bin"]))
    assert gitbin.bundle_dir() == str(base)
    ferrodac._use_bundled_git()
    assert os.environ["PATH"].split(os.pathsep)[0] == cmd
