"""A service with no ports gets its protocol class's default port when built.

The default mapping takes the protocol class's transport: ``/udp`` for a UDP
protocol, no suffix (which Compose publishes as TCP) for a TCP one. A default
moves past every host port the test's services write by hand for its own
transport, before or after it in the test; a port written for the other
transport keeps its number, as Compose publishes TCP and UDP side by side.
"""

import importlib
import logging
from collections import deque

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.components.builders import ExperimentBuilder, ServiceBuilder
from panther.config.core.models.service import (
    ProtocolConfig,
    ServiceConfig,
    host_port_and_protocol,
)
from panther.plugins.core.plugin_decorators import get_protocol_by_name

PROTOCOL_MODULES = {
    "bgp": "panther.plugins.protocols.client_server.bgp.bgp",
    "minip": "panther.plugins.protocols.client_server.minip.minip",
    "quic": "panther.plugins.protocols.client_server.quic.quic",
}


@pytest.fixture(autouse=True)
def protocols_registered():
    """Register the shipped protocols, as plugin discovery does on a run."""
    for name, module in PROTOCOL_MODULES.items():
        importlib.import_module(module)
        assert get_protocol_by_name(name) is not None


def _server(implementation, protocol, **extra):
    """Return a server service dictionary."""
    return {
        "implementation": {"name": implementation, "type": "iut"},
        "protocol": {"name": protocol, "role": "server"},
        **extra,
    }


def _client(implementation, protocol, target="server"):
    """Return a client service dictionary aimed at ``target``."""
    return {
        "implementation": {"name": implementation, "type": "iut"},
        "protocol": {"name": protocol, "role": "client", "target": target},
    }


def _ports(services):
    """Build a one-test experiment and return each service's port mappings."""
    experiment = ExperimentBuilder().build(
        {
            "tests": [
                {
                    "name": "ports",
                    "network_environment": {"type": "docker_compose"},
                    "services": services,
                }
            ]
        }
    )
    return {
        name: service.ports for name, service in experiment.tests[0].services.items()
    }


def test_a_minip_server_with_no_ports_gets_the_minip_port():
    assert _ports({"server": _server("ping_pong", "minip")}) == {
        "server": ["4443:4443/udp"]
    }


def test_a_bgp_server_with_no_ports_gets_the_bgp_port():
    assert _ports({"server": _server("frr", "bgp")}) == {"server": ["179:179"]}


def test_two_quic_servers_in_one_test_get_distinct_ports():
    ports = _ports(
        {
            "server": _server("picoquic", "quic"),
            "server2": _server("picoquic", "quic"),
        }
    )

    assert ports == {"server": ["4443:4443/udp"], "server2": ["4444:4444/udp"]}


def test_a_client_with_an_ephemeral_default_port_gets_no_mapping():
    ports = _ports(
        {"server": _server("picoquic", "quic"), "client": _client("picoquic", "quic")}
    )

    assert ports["client"] == []


def test_a_client_port_above_zero_is_mapped(monkeypatch):
    quic_class = importlib.import_module(PROTOCOL_MODULES["quic"]).QUICProtocol
    monkeypatch.setattr(
        quic_class, "get_default_client_port", classmethod(lambda cls: 5000)
    )

    ports = _ports(
        {"server": _server("picoquic", "quic"), "client": _client("picoquic", "quic")}
    )

    assert ports == {"server": ["4443:4443/udp"], "client": ["5000:5000/udp"]}


def test_a_server_with_ports_keeps_them():
    ports = _ports({"server": _server("picoquic", "quic", ports=["6443:4443"])})

    assert ports == {"server": ["6443:4443"]}


def test_an_empty_ports_key_is_treated_as_no_ports():
    ports = _ports({"server": _server("picoquic", "quic", ports=None)})

    assert ports == {"server": ["4443:4443/udp"]}


def test_a_peer_gets_no_port():
    ports = _ports(
        {
            "peer": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "role": "peer"},
            }
        }
    )

    assert ports == {"peer": []}


def test_a_protocol_with_no_class_gets_no_port():
    ports = _ports(
        {"web": _server("nginx", "http"), "other": _server("nginx", "nosuch")}
    )

    assert ports == {"web": [], "other": []}


def test_a_service_built_alone_gets_the_default_port():
    service = ServiceBuilder().build(_server("ping_pong", "minip"), service_name="srv")

    assert service.ports == ["4443:4443/udp"]


def test_no_port_is_assigned_without_auto_fix():
    service = ServiceBuilder().build(
        _server("ping_pong", "minip"), auto_fix=False, service_name="srv"
    )

    assert service.ports == []


@pytest.mark.parametrize(
    "protocol, expected",
    [
        ({"name": "quic", "role": "server"}, 4443),
        ({"name": "minip", "role": "server"}, 4443),
        ({"name": "bgp", "role": "server"}, 179),
        ({"name": "bgp", "role": "client", "target": "server"}, 0),
        ({"name": "quic", "role": "peer"}, None),
        ({"name": "http", "role": "server"}, None),
    ],
)
def test_the_default_port_comes_from_the_protocol_class(protocol, expected):
    assert ProtocolConfig(**protocol).get_default_port() == expected


@pytest.mark.parametrize(
    "protocol, expected",
    [
        ({"name": "quic", "role": "server"}, "udp"),
        ({"name": "minip", "role": "server"}, "udp"),
        ({"name": "bgp", "role": "server"}, "tcp"),
        ({"name": "quic", "role": "client", "target": "server"}, "udp"),
        ({"name": "http", "role": "server"}, None),
        ({"name": "nosuch", "role": "server"}, None),
    ],
)
def test_the_transport_comes_from_the_protocol_class(protocol, expected):
    assert ProtocolConfig(**protocol).get_transport() == expected


@pytest.mark.parametrize(
    "host_port, container_port, transport, expected",
    [
        (8080, 80, None, "8080:80"),
        (8080, 80, "tcp", "8080:80"),
        (8080, 80, "udp", "8080:80/udp"),
        (4443, 4443, "udp", "4443:4443/udp"),
    ],
)
def test_a_port_mapping_takes_a_suffix_only_for_udp(
    host_port, container_port, transport, expected
):
    service = ServiceConfig(**_server("picoquic", "quic"))

    service.add_port_mapping(host_port, container_port, transport)

    assert service.ports == [expected]


def test_a_port_mapping_added_without_a_transport_has_no_suffix():
    service = ServiceConfig(**_server("picoquic", "quic"))

    service.add_port_mapping(8080, 80)

    assert service.ports == ["8080:80"]


def test_a_quic_servers_default_mapping_publishes_udp():
    [mapping] = _ports({"server": _server("picoquic", "quic")})["server"]

    assert host_port_and_protocol(mapping) == (4443, "udp")


def _host_ports(mappings):
    """Return the host port of each mapping, read as the business rule reads it."""
    return [host_port_and_protocol(mapping)[0] for mapping in mappings]


def test_a_default_port_moves_past_a_host_port_written_earlier_in_the_test():
    ports = _ports(
        {
            "server": _server("picoquic", "quic", ports=["4443:4443/udp"]),
            "server2": _server("picoquic", "quic"),
        }
    )

    assert ports["server"] == ["4443:4443/udp"]
    assert _host_ports(ports["server2"]) == [4444]


def test_a_default_port_moves_past_a_host_port_written_later_in_the_test():
    ports = _ports(
        {
            "server": _server("picoquic", "quic"),
            "server2": _server("picoquic", "quic", ports=["4443:4443/udp"]),
        }
    )

    assert _host_ports(ports["server"]) == [4444]
    assert ports["server2"] == ["4443:4443/udp"]


@pytest.mark.parametrize("written", ["4443:4443", "4443:4443/tcp"])
def test_a_default_port_keeps_a_number_written_by_hand_for_the_other_transport(
    written,
):
    ports = _ports(
        {
            "server": _server("picoquic", "quic", ports=[written]),
            "server2": _server("picoquic", "quic"),
        }
    )

    assert ports["server"] == [written]
    assert ports["server2"] == ["4443:4443/udp"]


@pytest.mark.parametrize(
    ("written", "default"),
    [
        pytest.param("179:179", ["180:180"], id="written for tcp"),
        pytest.param("179:179/udp", ["179:179"], id="written for udp"),
    ],
)
def test_a_tcp_default_port_moves_only_past_a_host_port_written_for_tcp(
    written, default
):
    ports = _ports(
        {
            "server": _server("frr", "bgp", ports=[written]),
            "server2": _server("frr", "bgp"),
        }
    )

    assert ports["server"] == [written]
    assert ports["server2"] == default


def test_a_client_default_port_moves_past_a_host_port_written_by_hand(monkeypatch):
    quic_class = importlib.import_module(PROTOCOL_MODULES["quic"]).QUICProtocol
    monkeypatch.setattr(
        quic_class, "get_default_client_port", classmethod(lambda cls: 5000)
    )

    ports = _ports(
        {
            "server": _server("picoquic", "quic", ports=["5000:4443/udp"]),
            "client": _client("picoquic", "quic"),
        }
    )

    assert _host_ports(ports["client"]) == [5001]


def test_the_validating_loader_passes_a_default_beside_a_host_port_written_by_hand(
    tmp_path, monkeypatch
):
    # The configuration manager keeps its cache under the home folder.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    # The business rules read the built config: a default that took the
    # hand-written port was refused at a field the config never wrote.
    experiment = ConfigurationManager().load_experiment_config(
        {
            "tests": [
                {
                    "name": "ports",
                    "network_environment": {"type": "docker_compose"},
                    "services": {
                        "server": _server("picoquic", "quic", ports=["4443:4443/udp"]),
                        "server2": _server("picoquic", "quic"),
                    },
                }
            ]
        },
        validate=True,
    )

    services = experiment.tests[0].services
    assert services["server"].ports == ["4443:4443/udp"]
    assert _host_ports(services["server2"].ports) == [4444]


@pytest.mark.parametrize(
    "container",
    [
        pytest.param(set, id="set"),
        pytest.param(frozenset, id="frozenset"),
        pytest.param(deque, id="deque"),
    ],
)
def test_a_default_port_moves_past_a_host_port_written_in_any_collection(container):
    ports = _ports(
        {
            "server": _server("picoquic", "quic", ports=container(["4443:4443/udp"])),
            "server2": _server("picoquic", "quic"),
        }
    )

    assert ports["server"] == ["4443:4443/udp"]
    assert _host_ports(ports["server2"]) == [4444]


def test_a_yaml_set_of_ports_is_read_before_any_default_is_assigned(tmp_path):
    config = tmp_path / "ports.yaml"
    config.write_text(
        "tests:\n"
        "  - name: ports\n"
        "    network_environment: {type: docker_compose}\n"
        "    services:\n"
        "      server:\n"
        "        implementation: {name: picoquic, type: iut}\n"
        "        protocol: {name: quic, role: server}\n"
        "        ports: !!set {'4443:4443/udp': null}\n"
        "      server2:\n"
        "        implementation: {name: picoquic, type: iut}\n"
        "        protocol: {name: quic, role: server}\n"
    )
    experiment = ExperimentBuilder().build(yaml.safe_load(config.read_text()))

    services = experiment.tests[0].services
    assert services["server"].ports == ["4443:4443/udp"]
    assert _host_ports(services["server2"].ports) == [4444]


def test_a_port_mapping_that_is_not_text_gets_the_models_message():
    with pytest.raises(ValueError, match="Input should be a valid string"):
        _ports({"server": _server("picoquic", "quic", ports=[None])})


def test_an_integer_port_mapping_gets_the_models_advice_to_quote_it():
    with pytest.raises(ValueError, match="ports entry 4443 is an integer") as caught:
        _ports({"server": _server("picoquic", "quic", ports=[4443])})

    assert "write HOST:CONTAINER in quotes" in str(caught.value)


class _Messages(logging.Handler):
    """Keep the message and level of every record a logger hands it."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append((record.levelno, record.getMessage()))


@pytest.fixture
def coercion_records():
    """Return the records the integer coercion logs while the test runs."""
    logger = logging.getLogger("panther.config.core.components.field_coercion")
    handler = _Messages()
    level, disabled = logger.level, logger.disabled
    logger.setLevel(logging.DEBUG)
    logger.disabled = False
    logger.addHandler(handler)
    yield handler.records
    logger.removeHandler(handler)
    logger.setLevel(level)
    logger.disabled = disabled


def test_a_ports_value_written_as_text_is_left_to_the_model(coercion_records):
    with pytest.raises(ValueError, match="Input should be a valid list"):
        _ports({"server": _server("picoquic", "quic", ports="4443:4443")})

    assert coercion_records == []


def _taken_ports_lines(services):
    """Build a one-test experiment and return the builder's taken-ports lines."""
    builder = ExperimentBuilder()
    handler = _Messages()
    builder.logger.addHandler(handler)
    level = builder.logger.level
    builder.logger.setLevel(logging.DEBUG)
    try:
        builder.build(
            {
                "tests": [
                    {
                        "name": "ports",
                        "network_environment": {"type": "docker_compose"},
                        "services": services,
                    }
                ]
            }
        )
    finally:
        builder.logger.removeHandler(handler)
        builder.logger.setLevel(level)
    return [
        (levelno, message)
        for levelno, message in handler.records
        if message.startswith("Host ports taken")
    ]


def test_no_taken_ports_line_is_logged_when_every_port_is_written_by_hand():
    lines = _taken_ports_lines(
        {
            "server": _server("picoquic", "quic", ports=["4443:4443/udp"]),
            "server2": _server("picoquic", "quic", ports=["4444:4444/udp"]),
        }
    )

    assert lines == []


def test_the_taken_ports_line_names_the_first_service_writing_each_port():
    lines = _taken_ports_lines(
        {
            "server_a": _server("picoquic", "quic", ports=["4443:4443/udp"]),
            "server_b": _server("picoquic", "quic", ports=["4443:4443/udp"]),
            "server_c": _server("picoquic", "quic"),
            "server_d": _server("picoquic", "quic", ports=["4443:4443/tcp"]),
        }
    )

    # One list per transport; the first service writing a port holds it
    assert lines == [
        (
            logging.INFO,
            "Host ports taken in test (written by hand or assigned): "
            "udp {4443: 'server_a', 4444: 'server_c'}; tcp {4443: 'server_d'}",
        )
    ]
