"""A Shadow test's per-test header shows its network summary as a chip.

The per-test view's header shows a chip with the test's network environment
type and, for a Shadow test, one more chip with the network group's summary:
the graph Shadow runs and the values it uses.  The overview and the other
network environments show no summary chip.

The renderer is driven through ``render``, with NiceGUI's ``ui`` replaced by
a mock; the per-test view is opened by calling the view toggle's
value-change handler by hand.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from panther.webapp.services.topology_service import TopologyService

DECLARED_GRAPH = {
    "type": "shadow_ns",
    "network": {
        "latency": 10,
        "graph": {
            "type": "gml",
            "nodes": [{"id": 0}, {"id": 1}],
            "edges": [
                {"source": 0, "target": 0, "latency": 50},
                {"source": 0, "target": 1, "latency": 80},
            ],
        },
    },
    "general": {"stop_time": "30s"},
}

DECLARED_SUMMARY = (
    "Shadow gml graph: 2 nodes, 2 edges "
    "(the block's latency, jitter and packet loss are ignored)"
)


class _NoPlugins:
    """A plugin service that lists one plugin and finds none by name."""

    def list_plugins(self):
        return ["listed"]

    def get_plugin_detail(self, name):
        return None


@pytest.fixture
def header_chips(monkeypatch):
    """Return a function that renders one test and lists its header chips.

    The function takes the test's network environment block and a view mode,
    renders a one-test config, opens the per-test view when the mode is
    ``"per_test"``, and returns each ``ui.chip`` call's (text, icon) made
    while drawing that view.
    """
    # Imported here, not at file top, so the renderer is the module now in
    # sys.modules even after a test that reloads panther.
    renderer_module = importlib.import_module(
        "panther.webapp.components.topology.topology_renderer"
    )
    renderer_ui = MagicMock()
    monkeypatch.setattr(renderer_module, "ui", renderer_ui)

    def chips(network_environment, mode):
        renderer = renderer_module.TopologyRenderer()
        renderer.topology_service = TopologyService(plugin_service=_NoPlugins())
        renderer.render(
            {"tests": [{"name": "t", "network_environment": network_environment}]}
        )
        if mode == "per_test":
            toggle = renderer_ui.toggle.return_value.classes.return_value
            (update_view,) = toggle.on_value_change.call_args.args
            renderer_ui.chip.reset_mock()
            update_view(SimpleNamespace(value="per_test"))
        return [
            (chip.args[0], chip.kwargs.get("icon"))
            for chip in renderer_ui.chip.call_args_list
        ]

    return chips


def test_a_shadow_tests_header_shows_its_network_summary(header_chips):
    """The per-test header shows the type chip, then the summary chip."""
    chips = header_chips(DECLARED_GRAPH, "per_test")

    assert ("shadow_ns", "lan") in chips
    assert (DECLARED_SUMMARY, "hub") in chips
    assert chips.index((DECLARED_SUMMARY, "hub")) == (
        chips.index(("shadow_ns", "lan")) + 1
    )


def test_a_default_graph_header_shows_the_values_shadow_runs(header_chips):
    """A Shadow test on the default graph shows its block's values."""
    chips = header_chips({"type": "shadow_ns", "network": {"latency": 25}}, "per_test")

    assert (
        "Shadow default graph: latency 25 ms, jitter 10 ms, packet loss 0.0",
        "hub",
    ) in chips


def test_another_network_environments_header_shows_no_summary(header_chips):
    """A docker_compose test's header shows its type chip and no summary."""
    chips = header_chips({"type": "docker_compose"}, "per_test")

    assert ("docker_compose", "lan") in chips
    assert [icon for _, icon in chips].count("hub") == 0


def test_the_overview_shows_no_network_summary(header_chips):
    """The overview lists the network types only."""
    chips = header_chips(DECLARED_GRAPH, "aggregated")

    assert ("shadow_ns", "lan") in chips
    assert [icon for _, icon in chips].count("hub") == 0
