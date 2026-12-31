"""The topology view draws a config whose service has a null or odd value.

YAML reads a key without a value as null.  One such ``protocol:``, a target
given as a list, or another value the view looks up, used to fail the whole
view.  A null section reads as an empty one, and a value that is not text
names nothing.
"""

import pytest

from panther.webapp.components.topology.topology_renderer import TopologyRenderer
from panther.webapp.services.topology_service import TopologyService


class _NoPlugins:
    """A plugin service that lists one plugin and finds none by name."""

    def list_plugins(self):
        return ["listed"]

    def get_plugin_detail(self, name):
        return None


def _draw(client):
    """Return the test's graph for a config whose client is ``client``.

    Both views' chart options are built too, as the page builds them.
    """
    server = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "role": "server"},
    }
    service = TopologyService(plugin_service=_NoPlugins())
    graph = service.parse_config_to_graph(
        {
            "tests": [
                {
                    "network_environment": {"type": "docker_compose"},
                    "services": {"srv": server, 1: server, "cli": client},
                    "execution_environment": [{"type": "gdb"}, {"type": "strace"}],
                }
            ]
        }
    )
    [test_graph] = graph["tests"]
    scaling = service.get_scaling_factors(3)
    for view in (test_graph, graph["aggregated"]):
        TopologyRenderer()._build_echarts_options(view, scaling)
    return test_graph


def _client(**sections):
    return {
        "implementation": {"name": "quant", "type": "iut"},
        "protocol": {"name": "quic", "role": "client", "target": "srv"},
        "ports": ["4443:4443"],
        **sections,
    }


def _without(section):
    client = _client()
    del client[section]
    return client


@pytest.mark.parametrize("section", ["implementation", "protocol", "ports"])
def test_a_null_section_is_drawn_as_a_missing_one(section):
    drawn = _draw(_client(**{section: None}))

    assert drawn == _draw(_without(section))
    assert [node["id"] for node in drawn["nodes"]] == ["srv", 1, "cli"]


def test_a_null_service_is_drawn_as_an_empty_one():
    drawn = _draw(None)

    assert drawn == _draw({})
    assert drawn["nodes"][-1]["name"] == "cli"


@pytest.mark.parametrize("target", [["srv"], {"srv": None}, 1, None])
def test_a_target_that_is_not_text_gives_no_edge(target):
    """Not even the integer 1, though a service has that key.

    ECharts reads an integer end of an edge as a node's place in the chart,
    counted from 0, not as its id.
    """
    protocol = {"name": "quic", "role": "client", "target": target}

    drawn = _draw(_client(protocol=protocol))

    assert len(drawn["nodes"]) == 3
    assert drawn["edges"] == []


@pytest.mark.parametrize("value", [["server"], {"server": None}])
def test_a_role_or_a_type_that_is_not_text_gets_the_default_look(value):
    """A list or a mapping cannot be looked up in the view's tables."""
    drawn = _draw(_client(implementation={"type": value}, protocol={"role": value}))

    node = drawn["nodes"][-1]
    assert node["symbol"] == "circle"
    assert node["itemStyle"] == {"color": TopologyService.NODE_COLORS["default"]}


@pytest.mark.parametrize("name, label", [(None, ""), (7, "7"), ("quic", "QUIC")])
def test_a_protocol_name_that_is_null_or_a_number_labels_its_edge(name, label):
    protocol = {"name": name, "role": "client", "target": "srv"}

    [edge] = _draw(_client(protocol=protocol))["edges"]

    assert edge["label_text"] == label
