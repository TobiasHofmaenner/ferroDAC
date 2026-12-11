"""View ▸ Full-screen workspace (user request #12): only the panels, on the whole
screen — F11 toggles, Esc leaves; the outer chrome (docks, toolbar, menu, status bar)
is stashed and comes back exactly; the working session saves the stashed
arrangement while full screen is on."""

import json

import pytest


@pytest.mark.ui
def test_fullscreen_hides_the_chrome_and_restores_it(qapp, make_window, tmp_path):
    w = make_window()
    try:
        w.resize(1000, 700)
        w.show()
        qapp.processEvents()
        assert w.fullscreen_action.shortcut().toString() == "F11"
        assert w.edit_action.shortcut().toString() == "Ctrl+E"      # usable in full screen
        before = {d.objectName(): d.isVisible() for d in w._outer_docks()}
        assert any(before.values()) and not w._fs_escape.isEnabled()
        layout_before = json.dumps(w.dashboard.export_layout(), sort_keys=True, default=str)
        state_before = bytes(w.saveState())

        w.fullscreen_action.trigger()                           # F11
        assert w.isFullScreen() and w._fullscreen is not None
        assert w.fullscreen_action.isChecked() and w._fs_escape.isEnabled()
        assert not any(d.isVisible() for d in w._outer_docks())
        assert not w.menuBar().isVisible() and not w.main_toolbar.isVisible()
        assert not w.statusBar().isVisible()
        assert w.workspace.isVisible()                          # the panels stay
        assert bytes(w._fullscreen["state"]) == state_before
        path = str(tmp_path / "session.json")                   # the session keeps the
        w._write_session(path)                                  # STASHED arrangement
        with open(path, encoding="utf-8") as fh:
            dock = json.load(fh)["dock"]
        assert dock["window"] == w._b64(w._fullscreen["state"])
        assert dock["geometry"] == w._b64(w._fullscreen["geometry"])
        assert w._fs_hint is not None and w._fs_hint.isVisible()

        w._fs_escape.trigger()                                  # Esc
        qapp.processEvents()
        assert not w.isFullScreen() and w._fullscreen is None
        assert not w.fullscreen_action.isChecked() and not w._fs_escape.isEnabled()
        assert w.menuBar().isVisible() and w.main_toolbar.isVisible()
        assert w.statusBar().isVisible()
        assert {d.objectName(): d.isVisible() for d in w._outer_docks()} == before
        assert not w._fs_hint.isVisible()
        assert json.dumps(w.dashboard.export_layout(), sort_keys=True,
                          default=str) == layout_before          # the panels never moved

        w._set_fullscreen(True)                                 # a direct call keeps the
        assert w.fullscreen_action.isChecked() and w.isFullScreen()   # menu in step
        w._set_fullscreen(False)
        assert not w.fullscreen_action.isChecked() and not w.isFullScreen()
    finally:
        w.close()
