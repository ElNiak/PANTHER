"""The topology chart draws node and edge names as written.

ECharts reads a string label formatter as a template: it replaces ``{b}``,
``{c}`` and their indexed forms with String.replace, which also reads ``$&``
and the other ``$`` patterns, and it drops every ``{@...}`` token.  A node
name or a protocol name holding them would be drawn altered.  So the graph
series' node and edge labels are functions (NiceGUI turns a ``:formatter``
key into a JavaScript function) that return the text unchanged, and each
edge carries its label's text in ``label_text`` rather than as a formatter.

The topology is rendered into a NiceGUI client; the overview's chart is read
first, then the per-test view's, after the view toggle is switched.  The
tests read the chart options, not what the browser draws: each one pins the
exact source of the series' label function, and that no node or link sets a
label formatter of its own, which ECharts would read before the series'.
"""

import copy
import importlib

import pytest

NODE_NAME = "a$&b{c0}"
PROTOCOL_NAME = "q{@x}c"
# The label functions' sources, as the chart evaluates them: each returns the
# value as text, or '' when it is missing.
NODE_LABEL_SOURCE = "(params) => params.name == null ? '' : String(params.name)"
EDGE_LABEL_SOURCE = (
    "(params) => params.data && params.data.label_text != null"
    " ? String(params.data.label_text) : ''"
)
CONFIG = {
    "tests": [
        {
            "name": "pair",
            "network_environment": {"type": "docker_compose"},
            "services": {
                "cli": {
                    "name": NODE_NAME,
                    "implementation": {"name": "x", "type": "iut"},
                    "protocol": {
                        "name": PROTOCOL_NAME,
                        "role": "client",
                        "target": "srv",
                    },
                },
                "srv": {
                    "name": "srv",
                    "implementation": {"name": "y", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                },
            },
        }
    ]
}


class _NoPlugins:
    """A plugin service that lists one plugin and finds none by name."""

    def list_plugins(self):
        return [object()]

    def get_plugin_detail(self, name):
        return None


@pytest.fixture
def graph_series(render_client):
    """Return the graph series of the overview's chart and the per-test chart.

    Each is a copy of the chart's ``options["series"][0]``, taken while the
    chart is on the page, as a (view, series) pair.
    """
    # Imported here, not at file top, so the renderer and the service are the
    # modules now in sys.modules even after a test that reloads panther.
    from nicegui import ui

    renderer_module = importlib.import_module(
        "panther.webapp.components.topology.topology_renderer"
    )
    service_module = importlib.import_module("panther.webapp.services.topology_service")

    def chart_series(client):
        [chart] = [
            element
            for element in client.layout.descendants()
            if isinstance(element, ui.echart)
        ]
        return copy.deepcopy(chart.options["series"][0])

    with render_client("/topology-labels") as client:
        renderer = renderer_module.TopologyRenderer()
        renderer.topology_service = service_module.TopologyService(
            plugin_service=_NoPlugins()
        )
        renderer.render(CONFIG)
        overview = chart_series(client)
        [toggle] = [
            element
            for element in client.layout.descendants()
            if isinstance(element, ui.toggle)
        ]
        toggle.value = "per_test"
        per_test = chart_series(client)

    return [("overview", overview), ("per_test", per_test)]


def test_a_node_label_draws_the_name_as_written(graph_series):
    """Each node's label is a function of its name; no template is set.

    The test pins the source of the series' function, which returns the
    node's name as text, and checks that no node carries a label of its own
    and that the series sets no emphasis label: ECharts reads an item's label
    first. It does not see what the canvas draws.
    """
    expected_names = {
        "overview": [f"{NODE_NAME}\n×1", "srv\n×1"],
        "per_test": [NODE_NAME, "srv"],
    }
    for view, series in graph_series:
        assert "formatter" not in series["label"], view
        assert series["label"][":formatter"] == NODE_LABEL_SOURCE, view
        assert [node["name"] for node in series["nodes"]] == expected_names[view]
        assert [node for node in series["nodes"] if "label" in node] == [], view
        assert "label" not in series.get("emphasis", {}), view


def test_an_edge_label_draws_the_protocol_as_written(graph_series):
    """Each edge's label is a function of its ``label_text``; no template is set.

    The test pins the source of the series' function, which returns the
    link's raw ``label_text`` as text, and checks that the link carries no
    label of its own and that the series sets no emphasis edge label: ECharts
    reads an item's label first. It does not see what the canvas draws.
    """
    for view, series in graph_series:
        [link] = series["links"]
        assert "formatter" not in series["edgeLabel"], view
        assert "label" not in link, view
        assert series["edgeLabel"][":formatter"] == EDGE_LABEL_SOURCE, view
        assert link["label_text"] == "Q{@X}C", view
        assert "edgeLabel" not in series.get("emphasis", {}), view
