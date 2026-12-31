"""A service's Docker preparation events name the test the service belongs to."""

from unittest.mock import MagicMock, patch

import pytest
from docker.errors import DockerException

from panther.core.docker_builder.plugin_mixin.docker_operations_mixin import (
    DockerOperationError,
)
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)

# The docker_builder property imports DockerBuilder from its defining module.
LAZY_BUILDER = "panther.core.docker_builder.docker_builder.DockerBuilder"


class ServiceInTest(ServiceManagerDockerMixin):
    """A service manager whose test context is reached only through its accessor."""

    def __init__(self, test_name):
        super().__init__()
        self.implementation_name = "picoquic"
        self.service_name = "picoquic_server"
        self.global_config = None
        self._name_of_test = test_name
        self.events = []

    def get_test_context(self):
        return self._name_of_test

    def notify_service_event(self, event, **kwargs):
        self.events.append((event, kwargs["details"]))


@pytest.fixture
def docker_unavailable():
    """A DockerBuilder whose daemon check fails, so prepare() fails at once."""
    instance = MagicMock(name="docker_builder")
    instance.is_docker_available.side_effect = DockerException("no daemon")
    docker_class = MagicMock(name="DockerBuilder")
    docker_class.get_instance.return_value = instance
    with patch(LAZY_BUILDER, docker_class):
        yield instance


def test_started_and_failed_events_carry_the_test_name(docker_unavailable):
    service = ServiceInTest("t1")

    with pytest.raises(DockerOperationError):
        service.prepare()

    assert [event for event, _ in service.events] == [
        "preparation_started",
        "preparation_failed",
    ]
    assert [details["test_case"] for _, details in service.events] == ["t1", "t1"]


def test_a_service_outside_any_test_is_named_unknown_test(docker_unavailable):
    service = ServiceInTest(None)

    with pytest.raises(DockerOperationError):
        service.prepare()

    assert [details["test_case"] for _, details in service.events] == [
        "unknown_test",
        "unknown_test",
    ]
