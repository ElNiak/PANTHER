"""A service's build DEBUG lines mask a secret build argument.

When a service builds its image, four DEBUG lines print its build arguments:
the Docker configuration resolved for it, the per-service configuration passed
to the builder, the version configuration of the build, and a service build
argument that overrides a global one. Each names the argument and shows its
placeholder, never its value; the builder still receives the value. The
builder is replaced at its class, so no Docker daemon is reached.
"""

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.global_config import DockerConfig
from panther.config.core.models.service import ServiceConfig
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)

MIXIN_BUILDER = (
    "panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin."
    "DockerBuilder"
)
LAZY_BUILDER = "panther.core.docker_builder.docker_builder.DockerBuilder"
GLOBAL_TOKEN = "global-canary-value"
SERVICE_TOKEN = "service-canary-value"
BUILD_LINES = [
    "Resolved Docker build config for service",
    "Passing resolved per-service Docker config to build_image",
    "Using version configuration for Docker build",
    "Service build_args override",
]


class _Lines(logging.Handler):
    """Keep the message of every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class BuildingService(ServiceManagerDockerMixin):
    """The attributes prepare() reads from a service manager."""

    def __init__(self, service_config, global_config):
        super().__init__()
        self.implementation_name = "picoquic"
        self.service_name = "picoquic_server"
        self.global_config = global_config
        self.service_config_to_test = service_config

    def get_test_context(self):
        return None

    def notify_service_event(self, event, **kwargs):
        pass


@pytest.fixture
def builder():
    """A builder that finds no image and builds every one it is asked for."""
    builder = MagicMock(name="builder")
    builder.image_exists.return_value = False
    builder.generate_image_tag.return_value = "picoquic:latest"
    builder.build_image.return_value = "picoquic:latest"
    builder.validate_build_mode_for_architecture.side_effect = lambda mode: mode
    docker_class = MagicMock(name="DockerBuilder")
    docker_class.get_instance.return_value = builder
    docker_class.return_value = builder
    docker_class.was_built_this_session.return_value = False
    with patch(MIXIN_BUILDER, docker_class), patch(LAZY_BUILDER, docker_class):
        yield builder


@pytest.fixture
def plugin_manager(tmp_path):
    plugin_file = tmp_path / "picoquic.py"
    plugin_file.write_text("")
    (tmp_path / "Dockerfile").write_text("FROM ubuntu:22.04\n")
    info = SimpleNamespace(path=str(plugin_file))
    return SimpleNamespace(get_plugin=lambda name: info, experiment_context=None)


@pytest.fixture
def build_lines(builder, plugin_manager):
    """Prepare a service whose build argument overrides a global one."""
    service = BuildingService(
        ServiceConfig(
            implementation={"name": "picoquic", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
            docker={"build_args": {"GITHUB_TOKEN": SERVICE_TOKEN, "MODE": "plain"}},
        ),
        SimpleNamespace(docker=DockerConfig(build_args={"GITHUB_TOKEN": GLOBAL_TOKEN})),
    )
    lines = _Lines()
    logger = service.logger
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(lines)
    try:
        service.prepare(plugin_manager)
    finally:
        logger.removeHandler(lines)
        logger.setLevel(old_level)
    return lines.lines


@pytest.mark.parametrize("prefix", BUILD_LINES)
def test_a_build_line_masks_a_secret_build_argument(build_lines, prefix):
    """The line names the argument and shows neither the old nor the new value."""
    matching = [line for line in build_lines if line.startswith(prefix)]

    assert len(matching) == 1
    assert "GITHUB_TOKEN" in matching[0]
    assert "<TOKEN>" in matching[0]
    assert SERVICE_TOKEN not in matching[0]
    assert GLOBAL_TOKEN not in matching[0]


def test_the_builder_receives_the_service_build_argument(build_lines, builder):
    """The build itself gets the value the lines mask."""
    configs = [
        call.kwargs["config"]
        for call in builder.build_image.call_args_list
        if call.kwargs["impl_name"] == "picoquic"
    ]

    assert len(configs) == 1
    assert configs[0]["resolved_docker"]["build_args"] == {
        "GITHUB_TOKEN": SERVICE_TOKEN,
        "MODE": "plain",
    }
