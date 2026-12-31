"""The topology page names each network environment by its plugin's name.

When a config is selected, the page shows one chip per network environment
its tests use.  The three registered plugins, ``docker_compose``,
``shadow_ns`` and ``localhost_single_container``, each get their own label
and icon; any other type, such as ``localhost``, which no plugin registers,
gets the generic chip that shows the raw type.  A test that is replayed is
listed with the number of its runs.

The page is rendered with NiceGUI's ``ui``, the config service and the
topology renderer replaced by mocks, and a config is selected by calling the
config selector's ``on_change`` handler by hand.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

CONFIG_PATH = "experiment-config/base/one_test.yaml"

# (network environment type, chip label, chip icon)
CHIPS = [
    ("docker_compose", "🐳 Docker Compose", "cloud"),
    ("shadow_ns", "🌐 Shadow NS", "ac_unit"),
    ("localhost_single_container", "🖥️ Localhost", "computer"),
    ("localhost", "localhost", "lan"),
]


@pytest.fixture
def select_tests(monkeypatch):
    """Return a function that selects a config with the given tests.

    The function renders the page, selects a config that holds the tests and
    returns the page's ``ui``.
    """
    # Imported here, not at file top, so the page is the module now in
    # sys.modules even after a test that reloads panther.
    page = importlib.import_module("panther.webapp.pages.topology")
    page_ui = MagicMock()
    service = MagicMock()
    service.list_configs.return_value = []
    monkeypatch.setattr(page, "ui", page_ui)
    monkeypatch.setattr(page, "ConfigService", lambda: service)
    monkeypatch.setattr(page, "TopologyRenderer", MagicMock())

    def select(*tests):
        service.load_config.return_value = {"tests": list(tests)}
        page.content()
        on_change = page_ui.select.call_args.kwargs["on_change"]
        page_ui.reset_mock()
        on_change(SimpleNamespace(value=CONFIG_PATH))
        return page_ui

    return select


@pytest.fixture
def select_network_type(select_tests):
    """Return a function that selects a one-test config and lists its chips.

    The function takes a network environment type, selects a config whose one
    test uses that type, and returns each ``ui.chip`` call's (label, icon).
    """

    def select(net_type):
        page_ui = select_tests({"name": "t", "network_environment": {"type": net_type}})
        return [
            (chip.args[0], chip.kwargs["icon"]) for chip in page_ui.chip.call_args_list
        ]

    return select


@pytest.mark.parametrize(("net_type", "label", "icon"), CHIPS)
def test_each_network_environment_gets_its_chip(
    select_network_type, net_type, label, icon
):
    """A selected config shows exactly the chip its network environment names."""
    assert select_network_type(net_type) == [(label, icon)]


def test_a_replayed_test_is_listed_with_its_number_of_runs(select_tests):
    """The number is of runs of the whole test, and a single run has none."""
    network = {"type": "shadow_ns"}
    page_ui = select_tests(
        {"name": "once", "network_environment": network},
        {"name": "often", "network_environment": network, "iterations": 10},
    )

    shown = str(page_ui.mock_calls)
    assert "once: shadow_ns" in shown
    assert "often: shadow_ns ×10 runs" in shown
    assert shown.count(" runs") == 1
    assert "iterations" not in shown
