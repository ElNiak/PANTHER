"""The QUIC IUT example configs load through load_full_config.

They need no Docker daemon: ConfigurationManager still opens a Docker client,
and a missing daemon is only logged.

Each example pairs its IUT, as the server, with the Ivy QUIC tester as the
client that targets it. The server publishes its QUIC port as UDP, and the
compose file rendered from the example's services keeps that mapping.
"""

import os
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.models import ProtocolRole
from panther.config.core.models.service import ImplementationType
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig
from panther.plugins.services.iut.quic.lsquic.lsquic import LsquicServiceManager
from panther.plugins.services.iut.quic.mvfst.config_schema import MvfstConfig
from panther.plugins.services.iut.quic.quant.config_schema import QuantConfig
from panther.plugins.services.iut.quic.quiche.config_schema import QuicheConfig

EXAMPLES = (
    Path(__file__).resolve().parents[3] / "experiment-config" / "protocols" / "quic"
)

IUTS = ["lsquic", "quiche", "quant", "mvfst"]


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _load(iut):
    path = EXAMPLES / f"experiment_config_quic_{iut}.yaml"
    _, experiment = ConfigurationManager().load_full_config(str(path))
    [test] = experiment.tests
    return test


def _service_manager(name, service_config):
    """A service manager carrying its loaded config and the members the render reads."""
    return SimpleNamespace(
        service_name=name,
        implementation_name=service_config.implementation.name,
        docker_image_tag=f"{service_config.implementation.name}-rfc9000:latest",
        environments={},
        volumes=[],
        run_cmd={"run_cmd": {"working_dir": "/app"}},
        is_tester=lambda: service_config.implementation.type
        == ImplementationType.TESTERS,
        service_config_to_test=service_config,
    )


def _render_compose_text(tmp_path, services):
    """Render docker-compose.yml through generate_environment_services; read it."""
    events = EventManager()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = [
        _service_manager(name, config) for name, config in services.items()
    ]
    env.initialize(None, out_dir, events, None)

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    env.generate_entrypoint_with_structured_args = write_entrypoint
    with patch("panther.core.docker_builder.DockerBuilder") as builder:
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        env.generate_environment_services(
            paths={
                "output_dir": str(out_dir),
                "log_dir": str(out_dir / "logs"),
                "template_dir": "t",
            },
            timestamp="run_timestamp",
        )
    return Path(env.services_network_config_file_path).read_text()


@pytest.mark.parametrize(
    ("iut", "config_class"),
    [
        ("lsquic", LsquicConfig),
        ("quiche", QuicheConfig),
        ("quant", QuantConfig),
        ("mvfst", MvfstConfig),
    ],
)
def test_the_example_runs_its_iut_as_the_server(iut, config_class):
    test = _load(iut)

    [server] = [
        service
        for service in test.services.values()
        if service.implementation.type == ImplementationType.IUT
    ]
    assert server.implementation.name == iut
    assert isinstance(server, config_class)
    assert server.protocol.role == ProtocolRole.SERVER
    assert server.protocol.version == "rfc9000"
    # QUIC runs over UDP.
    assert server.ports == ["4443:4443/udp"]
    assert test.network_environment.type == "docker_compose"


@pytest.mark.parametrize("iut", IUTS)
def test_the_rendered_compose_file_publishes_the_server_port_as_udp(tmp_path, iut):
    test = _load(iut)

    text = _render_compose_text(tmp_path, test.services)

    assert '- "4443:4443/udp"' in text
    compose = yaml.safe_load(text)
    assert compose["services"][f"{iut}_server"]["ports"] == ["4443:4443/udp"]
    # The Ivy client's own mapping is not a QUIC server port; it stays as it was.
    assert compose["services"]["ivy_client"]["ports"] == ["5001:5001"]


def test_the_lsquic_server_generates_the_certificates_it_reads():
    # The server's -c option reads /opt/certs/cert.pem and key.pem. The example
    # asks for them, though a command that names them is given them anyway.
    test = _load("lsquic")

    assert test.services["lsquic_server"].generate_new_certificates is True


def test_the_lsquic_server_mounts_its_certificates_where_its_c_option_reads_them(
    tmp_path,
):
    test = _load("lsquic")
    config = test.services["lsquic_server"]
    manager = LsquicServiceManager(
        service_config_to_test=config,
        service_type="iut",
        protocol=config.protocol,
        implementation_name="lsquic",
        event_manager=EventManager(),
    )
    args = shlex.split(manager.generate_run_command()["command_args"])
    _, cert_file, key_file = args[args.index("-c") + 1].split(",")

    compose = yaml.safe_load(_render_compose_text(tmp_path, test.services))

    # PANTHER writes cert.pem and key.pem into <output_dir>/certs
    # (certificate_pair.make_the_pair names both files in its own body, so
    # they are written out here).
    mount = f"{os.path.realpath(tmp_path / 'out')}/certs:/opt/certs"
    assert mount in compose["services"]["lsquic_server"]["volumes"]
    assert (cert_file, key_file) == ("/opt/certs/cert.pem", "/opt/certs/key.pem")


def test_the_quant_server_generates_the_certificates_it_reads():
    # The server's -c and -k options read /opt/certs/cert.pem and key.pem. The
    # example asks for them, though a command that names them is given them
    # anyway.
    test = _load("quant")

    assert test.services["quant_server"].generate_new_certificates is True


def test_the_mvfst_examples_ivy_client_offers_the_alpn_the_echo_server_takes():
    # The restored echo server accepts only the ALPN "hq"; the Ivy tester
    # offers the one TEST_ALPN names, merged from the service's environment
    # into the tester's (its own version config says hq-interop).
    test = _load("mvfst")

    assert test.services["ivy_client"].environment == {"TEST_ALPN": "hq"}


@pytest.mark.parametrize("iut", IUTS)
def test_the_ivy_tester_is_the_client_that_targets_the_iut(iut):
    test = _load(iut)

    [(server_name, _)] = [
        (name, service)
        for name, service in test.services.items()
        if service.implementation.type == ImplementationType.IUT
    ]
    [client] = [
        service
        for service in test.services.values()
        if service.implementation.type == ImplementationType.TESTERS
    ]
    assert len(test.services) == 2
    assert client.implementation.name == "panther_ivy"
    # The loader moves the implementation's test key onto the service.
    assert client.test == "quic_server_test_stream"
    assert client.protocol.role == ProtocolRole.CLIENT
    assert client.protocol.version == "rfc9000"
    assert client.protocol.target == server_name
    assert client.ports == ["5001:5001"]
