"""Shadow's network graph comes from network.graph and renders into its config."""

import re
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from panther.config import ConfigurationManager
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    NetworkConfig,
    NetworkGraphConfig,
    ShadowNSConfig,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_ns import (
    ShadowNsEnvironment,
)

# The default one-node graph, for the default latency, jitter and packet_loss.
DEFAULT_GML = """graph [
  directed 0
  node [
    id 0
    host_bandwidth_down "100 Gbit"
    host_bandwidth_up "100 Gbit"
  ]
  edge [
    source 0
    target 0
    latency "10 ms"
    jitter "10 ms"
    packet_loss 0.0
  ]
]"""

# The rendered config's network block for the default graph, byte for byte.
DEFAULT_NETWORK_BLOCK = """network:
  graph:
    # use a built-in network graph containing
    # a single vertex with a bandwidth of 1 Gbit
    # type: 1_gbit_switch
    type: gml
    # file:
    # path: /app/topo.gml
    inline: |
      graph [
        directed 0
        node [
          id 0
          host_bandwidth_down "100 Gbit"
          host_bandwidth_up "100 Gbit"
        ]
        edge [
          source 0
          target 0
          latency "10 ms"
          jitter "10 ms"
          packet_loss 0.0
        ]
      ]

host_option_defaults:"""

TWO_NODES = {
    "latency": 25,
    "graph": {
        "nodes": [
            {"id": 0},
            {"id": 1, "bandwidth_down": "1 Gbit", "bandwidth_up": "500 Mbit"},
        ],
        "edges": [
            {"source": 0, "target": 1, "latency": 5, "jitter": 1, "packet_loss": 0.001},
            {"source": 0, "target": 0},
        ],
    },
}

# TWO_NODES's graph, each node and edge with its own values.
TWO_NODES_GML = """graph [
  directed 0
  node [
    id 0
    host_bandwidth_down "100 Gbit"
    host_bandwidth_up "100 Gbit"
  ]
  node [
    id 1
    host_bandwidth_down "1 Gbit"
    host_bandwidth_up "500 Mbit"
  ]
  edge [
    source 0
    target 1
    latency "5 ms"
    jitter "1 ms"
    packet_loss 0.001
  ]
  edge [
    source 0
    target 0
    latency "10 ms"
    jitter "10 ms"
    packet_loss 0.0
  ]
]"""


def test_the_default_graph_is_the_one_node_graph():
    assert NetworkConfig().graph_gml() == DEFAULT_GML


@pytest.mark.parametrize("name", ["latency", "jitter", "packet_loss"])
def test_the_block_value_says_it_feeds_only_the_default_graph(name):
    description = NetworkConfig.model_fields[name].description

    assert "default one-node graph" in description
    assert "ignored when network.graph declares nodes or is '1_gbit_switch'" in (
        description
    )


def test_the_graph_says_every_host_sits_on_node_0_and_its_routing_is_unmeasured():
    description = NetworkConfig.model_fields["graph"].description

    assert "every Shadow host on node 0" in description
    assert "was not measured" in description


def test_the_default_graph_takes_the_blocks_latency_jitter_and_packet_loss():
    gml = NetworkConfig(latency=25, jitter=3, packet_loss=0.01).graph_gml()

    assert gml == (
        DEFAULT_GML.replace('latency "10 ms"', 'latency "25 ms"')
        .replace('jitter "10 ms"', 'jitter "3 ms"')
        .replace("packet_loss 0.0", "packet_loss 0.01")
    )


def test_declared_nodes_and_edges_each_render_with_their_own_values():
    assert NetworkConfig(**TWO_NODES).graph_gml() == TWO_NODES_GML


def test_a_graph_without_an_edge_from_node_0_to_itself_loads(tmp_path):
    # Both hosts sit on node 0; how Shadow routes this graph was not measured.
    declared = {"nodes": [{"id": 0}, {"id": 1}], "edges": [{"source": 0, "target": 1}]}
    graph = NetworkGraphConfig(**declared)

    assert [(e.source, e.target) for e in graph.edges] == [(0, 1)]

    # A config file with this graph loads and renders the one edge it declares.
    text = render_shadow_config(tmp_path, {"graph": declared})
    inline = yaml.safe_load(network_block(text) + " {}")["network"]["graph"]["inline"]

    assert re.findall(r"source (\d+)\n\s*target (\d+)", inline) == [("0", "1")]


def test_the_built_in_switch_has_no_inline_graph():
    assert NetworkConfig(graph={"type": "1_gbit_switch"}).graph_gml() is None


def test_a_switch_survives_a_dump_and_rebuild():
    # The loader dumps the block and the plugin factory rebuilds it, so the
    # switch arrives with empty node and edge lists set.
    dumped = ShadowNSConfig(network={"graph": {"type": "1_gbit_switch"}}).model_dump()

    rebuilt = ShadowNSConfig(**dumped)

    assert rebuilt.network.graph.type == "1_gbit_switch"
    assert rebuilt.network.graph_gml() is None


EDGE_01 = {"source": 0, "target": 1}

# Each graph the schema refuses, with a phrase of its message that names the
# field. The phrases are the messages' own words, never pydantic's location.
REFUSED_GRAPHS = [
    pytest.param(
        {"nodes": [{"id": 0}, {"id": 1}]},
        "declares nodes but no network.graph.edges",
        id="nodes-without-edges",
    ),
    pytest.param(
        {"type": "1_gbit_switch", "nodes": [{"id": 0}]},
        "takes no network.graph.nodes",
        id="switch-with-nodes",
    ),
    pytest.param(
        {"type": "1_gbit_switch", "edges": [{"source": 0, "target": 0}]},
        "takes no network.graph.edges",
        id="switch-with-edges",
    ),
    pytest.param({"type": "mesh"}, "network.graph.type must be", id="type"),
    pytest.param(
        {"edges": [{"source": 0, "target": 0}]},
        "declares edges but no network.graph.nodes",
        id="edges-without-nodes",
    ),
    pytest.param(
        {"nodes": [{"id": 0}, {"id": 1}, {"id": 1}], "edges": [EDGE_01]},
        "network.graph.nodes declares node id 1 more than once",
        id="duplicate-node-id",
    ),
    pytest.param(
        {"nodes": [{"id": 1}, {"id": 2}], "edges": [{"source": 1, "target": 2}]},
        "network.graph.nodes declares no node with id 0",
        id="no-node-0",
    ),
    pytest.param(
        {"nodes": [{"id": 0}, {"id": 1}], "edges": [{"source": 0, "target": 2}]},
        "network.graph.edges has an edge from 0 to 2, and node id 2 is not declared",
        id="edge-to-an-undeclared-node",
    ),
    pytest.param(
        {"nodes": [{"id": 0}, {"id": 1}], "edges": [{"source": 3, "target": 0}]},
        "network.graph.edges has an edge from 3 to 0, and node id 3 is not declared",
        id="edge-from-an-undeclared-node",
    ),
    pytest.param(
        {"nodes": [{"id": 0}, {"id": 1}], "edges": [EDGE_01, EDGE_01]},
        "network.graph.edges declares the edge between nodes 0 and 1 more than once",
        id="duplicate-edge",
    ),
    pytest.param(
        {
            "nodes": [{"id": 0}, {"id": 1}],
            "edges": [EDGE_01, {"source": 1, "target": 0}],
        },
        "network.graph.edges declares the edge between nodes 1 and 0 more than once",
        id="reverse-edge",
    ),
    pytest.param(
        {
            "nodes": [{"id": 0}],
            "edges": [{"source": 0, "target": 0}, {"source": 0, "target": 0}],
        },
        "network.graph.edges declares the edge between nodes 0 and 0 more than once",
        id="duplicate-self-loop",
    ),
    pytest.param(
        {
            "nodes": [{"id": 0, "bandwidth_down": '1 "Gbit'}],
            "edges": [{"source": 0, "target": 0}],
        },
        "network.graph.nodes bandwidth_down must not hold",
        id="bandwidth-down-with-a-quote",
    ),
    pytest.param(
        {
            "nodes": [{"id": 0, "bandwidth_down": "1 Gbit\n"}],
            "edges": [{"source": 0, "target": 0}],
        },
        "network.graph.nodes bandwidth_down must not hold",
        id="bandwidth-down-with-a-newline",
    ),
    pytest.param(
        {
            "nodes": [{"id": 0, "bandwidth_up": "1\rGbit"}],
            "edges": [{"source": 0, "target": 0}],
        },
        "network.graph.nodes bandwidth_up must not hold",
        id="bandwidth-up-with-a-carriage-return",
    ),
    pytest.param(
        {
            "nodes": [{"id": 0, "bandwidth_up": '"1 Gbit"'}],
            "edges": [{"source": 0, "target": 0}],
        },
        "network.graph.nodes bandwidth_up must not hold",
        id="bandwidth-up-with-quotes",
    ),
    # In the rendered `inline: |` block, NEL, LS and PS are YAML line breaks
    # that split the GML line; PyYAML refuses a vertical tab or a form feed as
    # unprintable. Either way the rendered file no longer reads.
    pytest.param(
        {
            "nodes": [{"id": 0, "bandwidth_down": "1\x85Gbit"}],
            "edges": [{"source": 0, "target": 0}],
        },
        "network.graph.nodes bandwidth_down must not hold",
        id="bandwidth-down-with-a-next-line",
    ),
    pytest.param(
        {
            "nodes": [{"id": 0, "bandwidth_up": "1 Gbit"}],
            "edges": [{"source": 0, "target": 0}],
        },
        "network.graph.nodes bandwidth_up must not hold",
        id="bandwidth-up-with-a-line-separator",
    ),
    pytest.param(
        {
            "nodes": [{"id": 0, "bandwidth_down": "1 Gbit"}],
            "edges": [{"source": 0, "target": 0}],
        },
        "network.graph.nodes bandwidth_down must not hold",
        id="bandwidth-down-with-a-paragraph-separator",
    ),
    pytest.param(
        {
            "nodes": [{"id": 0, "bandwidth_up": "1\x0bGbit"}],
            "edges": [{"source": 0, "target": 0}],
        },
        "network.graph.nodes bandwidth_up must not hold",
        id="bandwidth-up-with-a-vertical-tab",
    ),
    pytest.param(
        {
            "nodes": [{"id": 0, "bandwidth_down": "1\x0cGbit"}],
            "edges": [{"source": 0, "target": 0}],
        },
        "network.graph.nodes bandwidth_down must not hold",
        id="bandwidth-down-with-a-form-feed",
    ),
]


@pytest.mark.parametrize("graph, message", REFUSED_GRAPHS)
def test_a_graph_shadow_cannot_use_is_refused(graph, message):
    with pytest.raises(ValidationError, match=re.escape(message)):
        NetworkGraphConfig(**graph)


def write_config(tmp_path: Path, network: dict) -> Path:
    """Write a one-test Shadow experiment config; return its path."""
    service = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
    }
    config = {
        "logging": {"level": "INFO"},
        "paths": {"output_dir": str(tmp_path / "outputs")},
        "docker": {"force_build_docker_image": False},
        "tests": [
            {
                "name": "shadow_graph",
                "network_environment": {"type": "shadow_ns", "network": network},
                "services": {"server": service},
                "steps": {"wait": 5},
            }
        ],
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


@pytest.mark.parametrize("graph, message", REFUSED_GRAPHS)
def test_loading_a_config_refuses_the_graph_and_names_the_field(
    tmp_path, graph, message
):
    path = write_config(tmp_path, {"graph": graph})

    with pytest.raises(ValidationError, match=re.escape(message)):
        ConfigurationManager().load_full_config(str(path))


def render_shadow_config(tmp_path: Path, network: dict) -> str:
    """Load a config and render Shadow's config the way a test run does."""
    global_config, experiment = ConfigurationManager().load_full_config(
        str(write_config(tmp_path, network))
    )
    test = experiment.tests[0]
    # The plugin factory builds the environment's config from the loaded block.
    env_config = ShadowNSConfig(**test.network_environment.model_dump())
    events = EventManager()
    try:
        env = ShadowNsEnvironment(
            env_config,
            str(tmp_path / "run"),
            "network_environment",
            "shadow_ns",
            events,
        )
        env.initialize(test, str(tmp_path / "run"), events, global_config)
        env.setup_environment(
            services_managers=[],
            test_config=test,
            global_config=global_config,
            timestamp="t",
            plugin_manager=None,
            execution_environment=[],
        )
        return Path(env.services_network_config_file_path).read_text()
    finally:
        EventManager.reset_instance()


def network_block(text: str) -> str:
    """Return the rendered config from its network block to host_option_defaults."""
    start = text.index("network:\n")
    return text[
        start : text.index("host_option_defaults:") + len("host_option_defaults:")
    ]


def test_the_default_config_renders_the_one_node_network_block(tmp_path):
    text = render_shadow_config(tmp_path, {})

    assert network_block(text) == DEFAULT_NETWORK_BLOCK


def test_a_declared_graph_renders_its_nodes_and_edges(tmp_path):
    text = render_shadow_config(tmp_path, TWO_NODES)
    graph = yaml.safe_load(network_block(text) + " {}")["network"]["graph"]

    assert graph["type"] == "gml"
    assert graph["inline"] == TWO_NODES_GML + "\n"


def test_the_switch_renders_its_type_and_no_inline_graph(tmp_path):
    text = render_shadow_config(tmp_path, {"graph": {"type": "1_gbit_switch"}})
    graph = yaml.safe_load(network_block(text) + " {}")["network"]["graph"]

    assert graph == {"type": "1_gbit_switch"}
