"""A test's continue_on_failure keeps it running through service failures.

A failure of a service named in critical_services still ends it.
"""

from unittest.mock import Mock

import pytest

from panther.config.core.models.environment import NetworkEnvironmentConfig
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.service import (
    ImplementationConfig,
    ProtocolConfig,
    ServiceConfig,
)
from panther.plugins.environments.network_environment.base_environment_monitor import (  # noqa: E501
    ServiceHealthState,
)
from panther.plugins.environments.network_environment.docker_compose.background_service_monitor import (  # noqa: E501
    BackgroundServiceMonitor,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)


def make_test_config(
    continue_on_failure, allow_partial_deployment=False, critical_services=()
):
    """A real test config whose one service the monitor watches."""
    return TestConfig(
        name="continue_on_failure_case",
        network_environment=NetworkEnvironmentConfig(
            type="docker_compose",
            failure_threshold_count=1,
            allow_partial_deployment=allow_partial_deployment,
            critical_services=list(critical_services),
        ),
        services={
            "server": ServiceConfig(
                implementation=ImplementationConfig(name="picoquic", type="iut"),
                protocol=ProtocolConfig(name="quic", role="server"),
            )
        },
        continue_on_failure=continue_on_failure,
    )


def watch(config):
    """Monitor a Docker Compose environment whose service is never running.

    The monitor gets the network environment config as Docker Compose hands
    it over, and the environment holds the test config, as after
    ``setup_environment``.
    """
    env = Mock(spec=DockerComposeEnvironment)
    env.logger = Mock()
    env.env_name = "continue_on_failure_env"
    env.network_name = "continue_on_failure_net"
    env.test_config = config
    env.request_early_termination = Mock()
    env.execute_docker_command = Mock(return_value=Mock(stdout=""))
    monitor = BackgroundServiceMonitor(env, ["server"], config.network_environment)
    return env, monitor


def test_a_failed_service_does_not_end_a_test_that_continues_on_failure():
    env, monitor = watch(make_test_config(continue_on_failure=True))

    for _ in range(3):
        monitor._check_health()

    assert monitor.service_states["server"] == ServiceHealthState.FAILED
    assert monitor.failure_count == 3
    env.request_early_termination.assert_not_called()


@pytest.mark.parametrize("allow_partial_deployment", [False, True])
def test_without_the_override_the_partial_deployment_checks_decide(
    allow_partial_deployment,
):
    env, monitor = watch(
        make_test_config(
            continue_on_failure=False,
            allow_partial_deployment=allow_partial_deployment,
        )
    )

    monitor._check_health()

    # One service of one has failed: either policy ends the test.
    env.request_early_termination.assert_called_once()
    reason, details = env.request_early_termination.call_args[0]
    assert "server" in reason
    assert details["failed_services"] == ["server"]


def test_an_environment_without_a_test_config_has_no_override():
    env, monitor = watch(make_test_config(continue_on_failure=True))
    env.test_config = None

    monitor._check_health()

    env.request_early_termination.assert_called_once()


@pytest.mark.parametrize("allow_partial_deployment", [False, True])
def test_a_failed_critical_service_ends_a_test_that_continues_on_failure(
    allow_partial_deployment,
):
    env, monitor = watch(
        make_test_config(
            continue_on_failure=True,
            allow_partial_deployment=allow_partial_deployment,
            critical_services=["server"],
        )
    )

    monitor._check_health()

    env.request_early_termination.assert_called_once()
    reason, details = env.request_early_termination.call_args[0]
    assert "server" in reason
    assert details["failed_services"] == ["server"]


def test_a_failed_service_outside_critical_services_keeps_the_override():
    env, monitor = watch(
        make_test_config(
            continue_on_failure=True,
            allow_partial_deployment=False,
            critical_services=["other"],
        )
    )

    monitor._check_health()

    assert monitor.service_states["server"] == ServiceHealthState.FAILED
    env.request_early_termination.assert_not_called()
