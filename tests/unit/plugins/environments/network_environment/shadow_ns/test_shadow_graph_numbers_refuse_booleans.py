"""Shadow's graph and host numbers refuse a YAML true or false.

The node ids, edge ends, latencies, jitters and a host's network node are
integers written into the GML and the Shadow config; a boolean is refused,
naming the field, instead of being read as 1 or 0.
"""

import pytest
from pydantic import ValidationError

from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    HostConfig,
    NetworkConfig,
    NetworkEdgeConfig,
    NetworkNodeConfig,
)


@pytest.mark.parametrize(
    "model, values, field, flag",
    [
        (NetworkNodeConfig, {"id": True}, "id", True),
        (NetworkNodeConfig, {"id": False}, "id", False),
        (NetworkEdgeConfig, {"source": True, "target": 1}, "source", True),
        (NetworkEdgeConfig, {"source": 0, "target": False}, "target", False),
        (
            NetworkEdgeConfig,
            {"source": 0, "target": 1, "latency": True},
            "latency",
            True,
        ),
        (
            NetworkEdgeConfig,
            {"source": 0, "target": 1, "jitter": True},
            "jitter",
            True,
        ),
        (NetworkConfig, {"latency": True}, "latency", True),
        (NetworkConfig, {"jitter": False}, "jitter", False),
        (HostConfig, {"network_node_id": False}, "network_node_id", False),
        (HostConfig, {"network_node_id": True}, "network_node_id", True),
    ],
    ids=[
        "node-id-true",
        "node-id-false",
        "edge-source-true",
        "edge-target-false",
        "edge-latency-true",
        "edge-jitter-true",
        "network-latency-true",
        "network-jitter-false",
        "host-node-false",
        "host-node-true",
    ],
)
def test_a_boolean_graph_or_host_number_is_refused(model, values, field, flag):
    with pytest.raises(ValidationError, match=f"{field} must be a number, got {flag}"):
        model(**values)


def test_integer_graph_and_host_numbers_still_load():
    edge = NetworkEdgeConfig(source=0, target="1", latency=5, jitter=0)

    assert (edge.source, edge.target, edge.latency, edge.jitter) == (0, 1, 5, 0)
    assert NetworkNodeConfig(id=0).id == 0
    assert NetworkConfig(latency=20).latency == 20
    assert HostConfig(network_node_id=0).network_node_id == 0
