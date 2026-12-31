"""network_environment.enable_ipv6 turns IPv6 on in the rendered docker-compose file.

Docker Compose renders it; shadow_ns and localhost_single_container warn that
they ignore it. The same rendered file gives everything it makes the label that
PANTHER's cleanups select by.
"""

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.base_network_environment import (  # noqa: E501
    BaseNetworkEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_port_manager import (  # noqa: E501
    PANTHER_PROJECT_LABEL,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_single_container import (  # noqa: E501
    LocalhostSingleContainerEnvironment,
)
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    ShadowNSConfig,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_ns import (
    ShadowNsEnvironment,
)


class RecordingHandler(logging.Handler):
    """Keeps every record a PANTHER logger emits (they do not propagate)."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def warnings(self):
        return [r.getMessage() for r in self.records if r.levelno == logging.WARNING]


def service(name, tester):
    """A service manager with the members the compose render reads."""
    return SimpleNamespace(
        service_name=name,
        implementation_name="picoquic",
        docker_image_tag="picoquic-rfc9000:latest",
        environments={},
        volumes=[],
        run_cmd={"run_cmd": {"working_dir": "/app"}},
        is_tester=lambda: tester,
        service_config_to_test=SimpleNamespace(
            secondary_endpoints={}, ports=[], generate_new_certificates=False
        ),
    )


def render_compose(tmp_path, env_config, secondary_endpoints=None):
    """Render docker-compose.yml through generate_environment_services; return it.

    Args:
        tmp_path: The test's output folder, whose name becomes the project's.
        env_config: The environment's config.
        secondary_endpoints: The server's; with one, a second network is made.

    Returns:
        The file's text.
    """
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=env_config,
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = [service("server", False), service("client", True)]
    server_config = env.services_managers[0].service_config_to_test
    server_config.secondary_endpoints = secondary_endpoints or {}
    env.initialize(None, tmp_path, events, None)

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    env.generate_entrypoint_with_structured_args = write_entrypoint
    with patch("panther.core.docker_builder.DockerBuilder") as builder:
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        env.generate_environment_services(
            paths={
                "output_dir": str(tmp_path),
                "log_dir": str(tmp_path / "logs"),
                "template_dir": "t",
            },
            timestamp="run_timestamp",
        )
    return Path(env.services_network_config_file_path).read_text()


def test_enable_ipv6_true_turns_ipv6_on_in_every_container_and_the_network(tmp_path):
    text = render_compose(tmp_path, DockerComposeConfig(enable_ipv6=True))
    compose = yaml.safe_load(text)

    for name in ("server", "client"):
        assert compose["services"][name]["sysctls"] == [
            "net.ipv6.conf.all.disable_ipv6=0"
        ]
    # No ipam section: the Docker Engine picks the IPv6 subnet itself.
    assert compose["networks"]["panther_network"] == {
        "driver": "bridge",
        "labels": {PANTHER_PROJECT_LABEL: compose["name"]},
        "enable_ipv6": True,
    }


@pytest.mark.parametrize(
    "env_config",
    [DockerComposeConfig(), DockerComposeConfig(enable_ipv6=False), MagicMock()],
    ids=["default", "false", "mock-config"],
)
def test_without_enable_ipv6_every_container_keeps_ipv6_off(tmp_path, env_config):
    text = render_compose(tmp_path, env_config)
    compose = yaml.safe_load(text)

    for name in ("server", "client"):
        assert compose["services"][name]["sysctls"] == [
            "net.ipv6.conf.all.disable_ipv6=1"
        ]
    assert compose["networks"]["panther_network"] == {
        "driver": "bridge",
        "labels": {PANTHER_PROJECT_LABEL: compose["name"]},
    }
    assert "enable_ipv6:" not in text


def test_every_container_network_and_volume_carries_the_projects_label(tmp_path):
    """PANTHER's cleanups select by this label, so what lacks it is never removed."""
    text = render_compose(
        tmp_path,
        DockerComposeConfig(),
        secondary_endpoints={"second": "10.99.0.10"},
    )
    compose = yaml.safe_load(text)

    assert len(compose["networks"]) == 2
    assert len(compose["volumes"]) == 5
    for kind in ("services", "networks", "volumes"):
        for name, made in compose[kind].items():
            assert made["labels"] == {PANTHER_PROJECT_LABEL: compose["name"]}, name


@pytest.mark.parametrize(
    "env_class, config_class, sub_type",
    [
        (ShadowNsEnvironment, ShadowNSConfig, "shadow_ns"),
        (
            LocalhostSingleContainerEnvironment,
            LocalhostSingleContainerConfig,
            "localhost_single_container",
        ),
    ],
    ids=["shadow_ns", "localhost_single_container"],
)
@pytest.mark.parametrize("enable_ipv6", [True, False])
def test_other_environments_warn_that_they_ignore_enable_ipv6(
    tmp_path, env_class, config_class, sub_type, enable_ipv6
):
    env = env_class(
        config_class(enable_ipv6=enable_ipv6),
        str(tmp_path),
        "network_environment",
        sub_type,
        EventManager(),
    )
    env.services_managers = []
    # As setup_environment leaves it before it calls prepare_environment
    env.output_dir = tmp_path
    handler = RecordingHandler()
    env.logger.addHandler(handler)
    try:
        with patch.object(BaseNetworkEnvironment, "prepare"):
            env.prepare_environment()
    finally:
        env.logger.removeHandler(handler)

    ipv6_warnings = [w for w in handler.warnings() if "enable_ipv6" in w]
    if enable_ipv6:
        assert ipv6_warnings == [
            f"enable_ipv6 is ignored by the {sub_type} environment: "
            "only docker_compose enables IPv6"
        ]
    else:
        assert ipv6_warnings == []
