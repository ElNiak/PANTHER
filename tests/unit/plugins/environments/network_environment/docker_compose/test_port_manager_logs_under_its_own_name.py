"""A Docker Compose environment's port manager logs under its own name.

A logger's name decides its feature, and so the ``logging.feature_levels`` key
that sets its console level. The environment builds its port manager without
handing over its own logger, so the port manager's lines follow
``port_management`` and the environment's follow ``docker_compose``. A real
environment is built; Docker is never called.
"""

from unittest.mock import MagicMock

import pytest

from panther.core.observer.management.event_manager import EventManager
from panther.core.utils.feature_registry import feature_registry
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)


@pytest.fixture
def environment(tmp_path):
    """A Docker Compose environment on a fresh event manager, reset afterwards."""
    EventManager.reset_instance()
    yield DockerComposeEnvironment(
        env_config_to_test=MagicMock(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=EventManager.get_instance(),
    )
    EventManager.reset_instance()


def test_the_port_managers_logger_is_its_own(environment):
    """The port manager's lines follow port_management, the environment's do not."""
    port_logger = environment.port_manager.logger

    assert port_logger.name == "DockerComposePortManager"
    assert feature_registry.detect_feature(port_logger.name) == "port_management"
    assert feature_registry.detect_feature(environment.logger.name) == "docker_compose"
