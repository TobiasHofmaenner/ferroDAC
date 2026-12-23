"""A window's deferred calls die with the window (2026-12-22).

MainWindow defers work to the next event-loop turn with QTimer.singleShot: the
saved session's restore right after show(), the bottom-dock trim, the screen fit,
notices. A bound method given as the target fires even when the window was deleted
in between, into deleted widgets: under load the suite logged "session restore
failed: Internal C++ object (ArrangementActions) already deleted" and set the saved
session aside as ``.restore-failed`` (a test closed the window before its turn
came; in the app, a close right at start). Each call now has the window as its
timer context, so Qt drops it with the window.
"""

import os

import pytest

pytest.importorskip("qtpy")


def _turns(qapp, n=10):
    for _ in range(n):
        qapp.processEvents()


@pytest.mark.ui
def test_a_window_gone_before_its_restore_turn_restores_nothing(qapp, make_window,
                                                                 tmp_path, caplog):
    import shiboken6
    app_dir = tmp_path / "app"
    w = make_window(app_dir=app_dir)
    _turns(qapp)
    w.close()                                    # writes the session a restart restores
    path = w._working_path()
    assert os.path.exists(path)
    with open(path, "rb") as fh:
        saved = fh.read()

    w2 = make_window(app_dir=app_dir)            # its restore waits for the next turn
    w2.close()                                   # the app's shutdown, then gone,
    shiboken6.delete(w2)                         # before that turn comes
    with caplog.at_level("WARNING", logger="ferrodac"):
        _turns(qapp)

    assert "session restore failed" not in caplog.text
    folder = os.path.dirname(path)
    assert not [f for f in os.listdir(folder) if ".restore-failed" in f]
    with open(path, "rb") as fh:
        assert fh.read() == saved                # the saved session is untouched
