"""Unit tests for topology graph generation logic."""

import pytest

from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    NetworkConfig as ShadowNetworkConfig,
)
from panther.webapp.services.topology_service import TopologyService


def _experiment_from_tests(*tests):
    return {"tests": list(tests)}


class _NoPlugins:
    """A plugin service that lists one plugin and finds none by name.

    The graph's shape does not depend on the plugins, so the tests that use it
    run no plugin discovery.
    """

    def list_plugins(self):
        return ["listed"]

    def get_plugin_detail(self, name):
        return None


def _quic_service(target=None, ports=()):
    protocol = {"name": "quic", "role": "client" if target else "server"}
    if target:
        protocol["target"] = target
    return {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": protocol,
        "ports": list(ports),
    }


def test_server_only_creates_single_node_no_edges(topology_2_service):
    service = TopologyService()
    server_only_test = {
        **topology_2_service,
        "services": {
            "picoquic_server": topology_2_service["services"]["picoquic_server"],
        },
    }

    graph = service.parse_config_to_graph(_experiment_from_tests(server_only_test))
    test_graph = graph["tests"][0]

    assert len(test_graph["nodes"]) == 1
    assert test_graph["nodes"][0]["id"] == "picoquic_server"
    assert test_graph["nodes"][0]["role"] == "server"
    assert test_graph["nodes"][0]["symbol"] == "circle"
    assert len(test_graph["edges"]) == 0


def test_server_and_client_create_directed_edge(topology_2_service):
    service = TopologyService()
    graph = service.parse_config_to_graph(_experiment_from_tests(topology_2_service))
    test_graph = graph["tests"][0]

    node_ids = {n["id"] for n in test_graph["nodes"]}
    assert node_ids == {"picoquic_server", "picoquic_client"}

    client = next(n for n in test_graph["nodes"] if n["id"] == "picoquic_client")
    assert client["role"] == "client"
    assert client["symbol"] == "roundRect"

    assert len(test_graph["edges"]) == 1
    edge = test_graph["edges"][0]
    assert edge["source"] == "picoquic_client"
    assert edge["target"] == "picoquic_server"
    assert edge["protocol"] == "quic"
    assert edge["protocol_version"] == "rfc9000"


def test_missing_target_creates_no_edge(topology_2_service):
    service = TopologyService()
    broken_target = {
        **topology_2_service,
        "services": {
            **topology_2_service["services"],
            "picoquic_client": {
                **topology_2_service["services"]["picoquic_client"],
                "protocol": {
                    **topology_2_service["services"]["picoquic_client"]["protocol"],
                    "target": "does_not_exist",
                },
            },
        },
    }

    graph = service.parse_config_to_graph(_experiment_from_tests(broken_target))
    test_graph = graph["tests"][0]

    assert len(test_graph["nodes"]) == 2
    assert len(test_graph["edges"]) == 0


def test_aggregated_dedup_counts_and_env_merge(topology_2_service):
    service = TopologyService()
    second_test = {
        **topology_2_service,
        "name": "same_services_other_env",
        "network_environment": {"type": "shadow_ns"},
        "execution_environment": [{"type": "strace"}],
    }
    first_test = {
        **topology_2_service,
        "name": "same_services_base",
        "network_environment": {"type": "docker_compose"},
        "execution_environment": [{"type": "gperf_cpu"}],
    }

    graph = service.parse_config_to_graph(
        _experiment_from_tests(first_test, second_test)
    )
    aggregated = graph["aggregated"]

    assert aggregated["total_tests"] == 2
    assert aggregated["unique_services"] == 2
    assert aggregated["unique_connections"] == 1
    assert set(aggregated["network_types"]) == {"docker_compose", "shadow_ns"}

    by_id = {n["id"]: n for n in aggregated["nodes"]}
    assert by_id["picoquic_server"]["test_count"] == 2
    assert by_id["picoquic_client"]["test_count"] == 2
    assert set(by_id["picoquic_server"]["execution_envs"]) == {"gperf_cpu", "strace"}
    assert set(by_id["picoquic_client"]["execution_envs"]) == {"gperf_cpu", "strace"}

    edge = aggregated["edges"][0]
    assert edge["count"] == 2
    assert edge["name"].endswith("×2")


def test_per_test_isolation_keeps_indexes(topology_2_service, topology_3_service):
    service = TopologyService()
    graph = service.parse_config_to_graph(
        _experiment_from_tests(topology_2_service, topology_3_service)
    )

    first = graph["tests"][0]
    second = graph["tests"][1]

    assert first["index"] == 0
    assert second["index"] == 1

    assert {n["id"] for n in first["nodes"]} == {
        "picoquic_server",
        "picoquic_client",
    }
    assert {n["id"] for n in second["nodes"]} == {
        "picoquic_server",
        "picoquic_client",
        "ivy_tester",
    }

    assert len(first["edges"]) == 1
    assert len(second["edges"]) == 2


def test_empty_config_creates_empty_aggregated_graph():
    service = TopologyService()

    graph = service.parse_config_to_graph({"tests": []})

    assert graph["tests"] == []
    assert graph["aggregated"]["total_tests"] == 0
    assert graph["aggregated"]["unique_services"] == 0
    assert graph["aggregated"]["unique_connections"] == 0
    assert graph["aggregated"]["nodes"] == []
    assert graph["aggregated"]["edges"] == []
    assert graph["aggregated"]["network_types"] == []


def test_multiple_clients_targeting_one_server_create_multiple_edges(
    topology_2_service,
):
    service = TopologyService()
    test_config = {
        **topology_2_service,
        "services": {
            **topology_2_service["services"],
            "ivy_tester": {
                "implementation": {"name": "ivy", "type": "testers"},
                "protocol": {
                    "name": "quic",
                    "version": "rfc9000",
                    "role": "client",
                    "target": "picoquic_server",
                },
            },
        },
    }

    graph = service.parse_config_to_graph(_experiment_from_tests(test_config))
    edges = graph["tests"][0]["edges"]

    assert {(edge["source"], edge["target"]) for edge in edges} == {
        ("picoquic_client", "picoquic_server"),
        ("ivy_tester", "picoquic_server"),
    }


def _network_group(network_environment):
    """Return the network group of a one-test config with no services."""
    service = TopologyService(plugin_service=_NoPlugins())
    test = {"network_environment": network_environment}

    graph = service.parse_config_to_graph(_experiment_from_tests(test))

    return graph["tests"][0]["group"]


def test_shadow_default_graph_group_shows_the_block_values_as_written():
    """Without network.graph, the block's values are the graph's values.

    A string value, such as "20ms", is shown as written.
    """
    group = _network_group(
        {
            "type": "shadow_ns",
            "network": {"latency": "20ms", "jitter": "5ms", "packet_loss": "0.1"},
            "general": {"stop_time": "30s"},
        }
    )

    assert group == {
        "type": "shadow_ns",
        "properties": {
            "graph": "default",
            "latency": "20ms",
            "jitter": "5ms",
            "packet_loss": "0.1",
            "stop_time": "30s",
        },
        "summary": "Shadow default graph: latency 20ms, jitter 5ms, packet loss 0.1",
    }


def test_shadow_default_graph_summary_gives_whole_milliseconds_a_unit():
    """A bare int latency or jitter is a number of milliseconds."""
    group = _network_group(
        {
            "type": "shadow_ns",
            "network": {"latency": 25, "jitter": 3, "packet_loss": 0.5},
        }
    )

    assert group["summary"] == (
        "Shadow default graph: latency 25 ms, jitter 3 ms, packet loss 0.5"
    )


def test_shadow_default_graph_group_fills_unset_values_with_shadows_defaults():
    """A value the block leaves out is the one Shadow runs with.

    The shadow_ns network block defaults latency and jitter to 10 ms and
    packet_loss to 0.0; an unset stop_time stays None.
    """
    group = _network_group({"type": "shadow_ns", "network": {"latency": 25}})

    assert group["properties"] == {
        "graph": "default",
        "latency": 25,
        "jitter": 10,
        "packet_loss": 0.0,
        "stop_time": None,
    }
    assert group["summary"] == (
        "Shadow default graph: latency 25 ms, jitter 10 ms, packet loss 0.0"
    )


def test_shadow_group_without_a_network_block_shows_shadows_defaults():
    """A Shadow test with no network block runs the default graph's defaults."""
    group = _network_group({"type": "shadow_ns", "general": {"stop_time": 100}})

    assert group["properties"] == {
        "graph": "default",
        "latency": 10,
        "jitter": 10,
        "packet_loss": 0.0,
        "stop_time": 100,
    }


def test_shadow_default_graph_group_keeps_an_explicit_null_as_written():
    """Only a missing key takes Shadow's default; a null value is shown as None.

    A run's config load refuses a null latency (the shadow_ns schema's int
    field), so the view shows the null as written rather than a default that
    no run would use.
    """
    group = _network_group(
        {"type": "shadow_ns", "network": {"latency": None, "jitter": 4}}
    )

    assert group["properties"]["latency"] is None
    assert group["properties"]["jitter"] == 4
    assert group["properties"]["packet_loss"] == 0.0


def test_shadow_declared_graph_group_gives_its_shape_not_the_ignored_block():
    """A gml graph that declares nodes uses its own edges' values.

    The block's latency, jitter and packet_loss are ignored, so the group
    gives the graph's node and edge counts instead of them.
    """
    group = _network_group(
        {
            "type": "shadow_ns",
            "network": {
                "latency": 10,
                "jitter": 10,
                "packet_loss": 0.0,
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
    )

    assert group["properties"] == {
        "graph": "gml",
        "graph_nodes": 2,
        "graph_edges": 2,
        "stop_time": "30s",
    }
    assert "latency" not in group["properties"]
    assert group["summary"] == (
        "Shadow gml graph: 2 nodes, 2 edges "
        "(the block's latency, jitter and packet loss are ignored)"
    )


def test_shadow_switch_group_gives_the_switch_not_the_ignored_block():
    """Shadow's built-in 1_gbit_switch ignores the block's values."""
    group = _network_group(
        {
            "type": "shadow_ns",
            "network": {"latency": 20, "graph": {"type": "1_gbit_switch"}},
            "general": {"stop_time": "30s"},
        }
    )

    assert group["properties"] == {"graph": "1_gbit_switch", "stop_time": "30s"}
    assert "latency" not in group["properties"]
    assert group["summary"] == (
        "Shadow 1_gbit_switch graph "
        "(the block's latency, jitter and packet loss are ignored)"
    )


def test_shadow_group_reads_a_malformed_graph_without_raising():
    """A graph whose edges are not a list counts no edges.

    The topology page shows a config before it is validated, so the group is
    built from whatever the YAML holds.
    """
    group = _network_group(
        {
            "type": "shadow_ns",
            "network": {"graph": {"nodes": [{"id": 0}], "edges": "0-0"}},
        }
    )

    assert group["properties"] == {
        "graph": "gml",
        "graph_nodes": 1,
        "graph_edges": 0,
        "stop_time": None,
    }


def test_shadow_group_reads_a_null_network_block_as_an_empty_one():
    """``network:`` left empty in the YAML is read as no network block."""
    group = _network_group({"type": "shadow_ns", "network": None})

    assert group["properties"]["graph"] == "default"
    assert group["properties"]["latency"] == 10


def test_shadow_declared_graph_summary_counts_one_node_and_one_edge_singly():
    """A graph of one node with an edge to itself reads '1 node, 1 edge'."""
    group = _network_group(
        {
            "type": "shadow_ns",
            "network": {
                "graph": {
                    "nodes": [{"id": 0}],
                    "edges": [{"source": 0, "target": 0}],
                }
            },
        }
    )

    assert group["summary"] == (
        "Shadow gml graph: 1 node, 1 edge "
        "(the block's latency, jitter and packet loss are ignored)"
    )


def test_shadow_declared_graph_summary_counts_two_nodes_and_one_edge():
    """Only a count of exactly one takes the singular noun."""
    group = _network_group(
        {
            "type": "shadow_ns",
            "network": {
                "graph": {
                    "nodes": [{"id": 0}, {"id": 1}],
                    "edges": [{"source": 0, "target": 1}],
                }
            },
        }
    )

    assert group["summary"].startswith("Shadow gml graph: 2 nodes, 1 edge ")


def test_shadow_declared_graph_summary_counts_no_edges_in_the_plural():
    """A count of zero takes the plural noun."""
    group = _network_group(
        {
            "type": "shadow_ns",
            "network": {"graph": {"nodes": [{"id": 0}], "edges": []}},
        }
    )

    assert group["summary"].startswith("Shadow gml graph: 1 node, 0 edges ")


def test_shadow_default_graph_summary_gives_a_whole_float_latency_a_unit():
    """A run loads a latency of 25.0 as 25 ms, so the summary says so.

    The group's properties keep the value as written.
    """
    group = _network_group({"type": "shadow_ns", "network": {"latency": 25.0}})

    assert group["properties"]["latency"] == 25.0
    assert group["summary"].startswith("Shadow default graph: latency 25 ms, ")


@pytest.mark.parametrize(
    ("latency", "shown"),
    [
        (9e18, "latency 9000000000000000000 ms, "),
        (-9e18, "latency -9000000000000000000 ms, "),
        (-25.0, "latency -25 ms, "),
        (2.0**63, "latency 9.223372036854776e+18, "),
        (-(2.0**63), "latency -9.223372036854776e+18, "),
        (1e20, "latency 1e+20, "),
    ],
    ids=["pos-9e18", "neg-9e18", "neg-25.0", "pos-2pow63", "neg-2pow63", "pos-1e20"],
)
def test_shadow_default_graph_summary_gives_a_unit_only_to_a_whole_float_a_run_loads(
    latency, shown
):
    """A whole float gets "ms" exactly when the shadow_ns schema loads it.

    That is strictly between -2**63 and 2**63, of either sign; one at or
    beyond either edge is refused by a run and shown as Python writes it.
    """
    group = _network_group({"type": "shadow_ns", "network": {"latency": latency}})
    try:
        ShadowNetworkConfig.model_validate({"latency": latency})
        loads = True
    except ValueError:
        loads = False

    assert group["summary"].startswith("Shadow default graph: " + shown)
    assert (" ms, " in shown) == loads


def test_shadow_default_graph_summary_shows_a_fractional_latency_as_written():
    """A float with a fraction is not a whole number of milliseconds."""
    group = _network_group({"type": "shadow_ns", "network": {"latency": 25.5}})

    assert group["summary"].startswith("Shadow default graph: latency 25.5, ")


def test_shadow_default_graph_summary_shows_a_text_latency_as_written():
    """A latency written as text gets no unit, even one a run reads as a number."""
    group = _network_group({"type": "shadow_ns", "network": {"latency": "25"}})

    assert group["summary"].startswith("Shadow default graph: latency 25, ")


def test_shadow_default_graph_summary_shows_a_bool_latency_as_written():
    """A bool is not shown as a number of milliseconds."""
    group = _network_group({"type": "shadow_ns", "network": {"latency": True}})

    assert group["summary"].startswith("Shadow default graph: latency True, ")


def test_shadow_group_reads_a_graph_written_as_text_as_no_graph():
    """A graph given as a plain string is read as an empty graph."""
    group = _network_group({"type": "shadow_ns", "network": {"graph": "1_gbit_switch"}})

    assert group["properties"]["graph"] == "default"


def test_shadow_group_reads_nodes_given_as_a_mapping_as_no_nodes():
    """Nodes given as a mapping instead of a list declare no node."""
    group = _network_group(
        {
            "type": "shadow_ns",
            "network": {"graph": {"nodes": {"0": {"id": 0}}, "edges": []}},
        }
    )

    assert group["properties"]["graph"] == "default"


def test_shadow_group_reads_a_network_block_given_as_a_list_as_no_block():
    """A network block given as a list takes the schema's defaults."""
    group = _network_group({"type": "shadow_ns", "network": [{"latency": 25}]})
    defaults = ShadowNetworkConfig.model_validate({})

    assert group["properties"] == {
        "graph": "default",
        "latency": defaults.latency,
        "jitter": defaults.jitter,
        "packet_loss": defaults.packet_loss,
        "stop_time": None,
    }


def test_shadow_switch_that_also_declares_nodes_is_read_as_the_switch():
    """The switch type decides over declared nodes, as the schema's rule does."""
    group = _network_group(
        {
            "type": "shadow_ns",
            "network": {
                "graph": {
                    "type": "1_gbit_switch",
                    "nodes": [{"id": 0}],
                    "edges": [{"source": 0, "target": 0}],
                }
            },
        }
    )

    assert group["properties"]["graph"] == "1_gbit_switch"
    assert group["summary"].startswith("Shadow 1_gbit_switch graph ")


@pytest.mark.parametrize(
    "network",
    [
        None,
        {"latency": 25},
        {"latency": 25, "jitter": 3, "packet_loss": 0.5},
        {"graph": {"type": "1_gbit_switch"}},
        {
            "graph": {
                "nodes": [{"id": 0}, {"id": 1}],
                "edges": [{"source": 0, "target": 1}],
            }
        },
        {"graph": {"type": "gml", "nodes": []}},
    ],
    ids=[
        "no-block",
        "latency-only",
        "latency-jitter-loss",
        "switch",
        "declared-nodes",
        "no-nodes",
    ],
)
def test_shadow_group_agrees_with_the_graph_the_schema_renders(network):
    """For these blocks, the group names the graph the schema renders.

    The group restates the shadow_ns schema's rule for the graph, so it is
    compared with the GML text ``NetworkConfig.graph_gml`` renders: the switch
    when it renders no inline graph; a declared graph's node and edge counts
    when the group says gml; otherwise the default graph's one node and one
    edge, whose lines carry the group's latency, jitter and packet loss. Each
    latency and jitter here is a bare int and each packet loss a float, which
    the GML writes as the group holds them. A latency or jitter written as a
    whole float such as 25.0, as bytes, or as text other than the number's own
    digits (such as "25.0" or "025"), is written differently there, and so is a
    packet loss written as an int, a bool, bytes, or text other than Python's
    spelling of the float (such as "1" or "0.50"). Lines are compared without
    their leading and trailing whitespace. The three values are read inside the
    edge's block, which writes no key twice and is the graph's last.
    """
    environment = {"type": "shadow_ns"}
    if network is not None:
        environment["network"] = network
    gml = ShadowNetworkConfig.model_validate(network or {}).graph_gml()

    properties = _network_group(environment)["properties"]

    assert (properties["graph"] == "1_gbit_switch") == (gml is None)
    if gml is not None:
        lines = [line.strip() for line in gml.splitlines()]
        rendered = (lines.count("node ["), lines.count("edge ["))
        if properties["graph"] == "gml":
            assert (properties["graph_nodes"], properties["graph_edges"]) == rendered
        else:
            assert properties["graph"] == "default"
            assert rendered == (1, 1)
            start = lines.index("edge [")
            end = lines.index("]", start)
            assert lines[end + 1 :] == ["]"]
            edge = lines[start + 1 : end]
            keys = [line.split()[0] for line in edge]
            assert len(keys) == len(set(keys))
            assert f'latency "{properties["latency"]} ms"' in edge
            assert f'jitter "{properties["jitter"]} ms"' in edge
            assert f"packet_loss {properties['packet_loss']}" in edge


def test_other_network_environments_get_no_group_summary():
    """Only a Shadow test's group has properties and a summary."""
    group = _network_group({"type": "docker_compose"})

    assert group == {"type": "docker_compose", "properties": {}}


def test_node_size_scales_with_ports_and_caps_at_seventy(topology_2_service):
    service = TopologyService()
    base_service = topology_2_service["services"]["picoquic_server"]

    assert service._calculate_node_size({**base_service, "ports": []}) == 40
    assert service._calculate_node_size({**base_service, "ports": [1, 2, 3]}) == 49
    assert (
        service._calculate_node_size({**base_service, "ports": list(range(20))}) == 70
    )


@pytest.mark.parametrize(
    ("node_count", "expected"),
    [
        (4, {"node_scale": 1.2, "label_font": 14, "edge_width": 2.5}),
        (8, {"node_scale": 1.0, "label_font": 12, "edge_width": 2.0}),
        (12, {"node_scale": 0.85, "label_font": 11, "edge_width": 1.5}),
        (13, {"node_scale": 0.7, "label_font": 10, "edge_width": 1.0}),
    ],
)
def test_scaling_thresholds(node_count, expected):
    service = TopologyService()

    assert service.get_scaling_factors(node_count) == expected


def test_missing_optional_fields_use_stable_defaults():
    service = TopologyService()
    graph = service.parse_config_to_graph(
        _experiment_from_tests({"services": {"minimal": {}}})
    )
    test_graph = graph["tests"][0]
    node = test_graph["nodes"][0]

    assert test_graph["name"] == "Test 1"
    assert test_graph["network_type"] == "unknown"
    assert test_graph["iterations"] == 1
    assert test_graph["execution_environment"] == []
    assert node["id"] == "minimal"
    assert node["name"] == "minimal"
    assert node["category"] == "default"
    assert node["role"] == "unknown"
    assert node["symbol"] == "circle"
    assert node["itemStyle"]["color"] == TopologyService.NODE_COLORS["default"]


def test_lowercase_implementation_types_are_normalized_to_documented_categories(
    topology_3_service,
):
    service = TopologyService()

    graph = service.parse_config_to_graph(_experiment_from_tests(topology_3_service))
    nodes_by_id = {node["id"]: node for node in graph["tests"][0]["nodes"]}

    assert nodes_by_id["picoquic_server"]["category"] == "IUT"
    assert (
        nodes_by_id["picoquic_server"]["itemStyle"]["color"]
        == TopologyService.NODE_COLORS["IUT"]
    )
    assert nodes_by_id["ivy_tester"]["category"] == "TESTERS"
    assert (
        nodes_by_id["ivy_tester"]["itemStyle"]["color"]
        == TopologyService.NODE_COLORS["TESTERS"]
    )


def test_the_overview_leaves_each_test_edge_its_own_width():
    """Building the overview does not change a test's edges.

    A test's edge is drawn 2 wide plus one per port of its source; the
    overview's copy of it is drawn 1.5 wide plus 0.5 per test that has it.
    """
    service = TopologyService(plugin_service=_NoPlugins())
    test = {
        "services": {
            "server": _quic_service(),
            "client": _quic_service(target="server", ports=[1, 2, 3]),
        }
    }

    graph = service.parse_config_to_graph(_experiment_from_tests(test))

    (test_edge,) = graph["tests"][0]["edges"]
    (overview_edge,) = graph["aggregated"]["edges"]
    assert test_edge["lineStyle"]["width"] == 5
    assert overview_edge["lineStyle"]["width"] == 2.0


def test_the_overview_keeps_edges_whose_ids_join_to_the_same_text():
    """Two edges stay apart in the overview when "source->target" reads alike.

    The edge from ``a->b`` to ``c`` and the edge from ``a`` to ``b->c`` are
    two connections, each in one test.
    """
    service = TopologyService(plugin_service=_NoPlugins())
    test = {
        "services": {
            "a->b": _quic_service(target="c"),
            "c": _quic_service(),
            "a": _quic_service(target="b->c"),
            "b->c": _quic_service(),
        }
    }

    graph = service.parse_config_to_graph(_experiment_from_tests(test))

    overview = graph["aggregated"]
    assert sorted(
        (edge["source"], edge["target"], edge["name"]) for edge in overview["edges"]
    ) == [("a", "b->c", "quic ×1"), ("a->b", "c", "quic ×1")]
    assert overview["unique_connections"] == 2
