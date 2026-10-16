"""HubController must not shadow QObject.connect (STQ-21).

`HubController.connect(addr, as_agent, as_viewer)` used to override Qt's own
`QObject.connect`; PySide 6.8 broke on that shadow, and it was one of the two
reasons the Qt line was pinned. The hub entry point is `connect_to_hub`, so
`connect` on a HubController resolves to Qt's method again.
"""

import inspect

import pytest

pytestmark = pytest.mark.ui


def test_hub_controller_does_not_shadow_qobject_connect():
    from qtpy.QtCore import QObject

    from ferrodac.ui.hubclient import HubController

    assert "connect" not in vars(HubController)
    assert HubController.connect is QObject.connect


def test_connect_to_hub_takes_the_address_and_both_roles():
    from ferrodac.ui.hubclient import HubController

    params = list(inspect.signature(HubController.connect_to_hub).parameters)
    assert params == ["self", "addr", "as_agent", "as_viewer"]
