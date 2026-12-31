"""The Docker Compose monitor reads how an IUT container ended.

An IUT container that exits 0 (a client's normal end) or 124 (a timeout) has
ended as planned, not failed. While a tester runs, such an IUT is marked
completed and the wait goes on until the tester exits; with no tester, the
first planned exit ends the wait as a completion, once the failures read in the
same check are handled: a service that reaches its failure limit in that check
ends the test as a failure, whatever the limit is. Any other exit code stays a
service failure. A failed service's exit code is read again on each check, so a
service whose read failed once still ends as planned when it exits 0 or 124.
The first failure that ends the test ends the check too. A ``ps`` that raises
counts towards the Docker circuit breaker; while the breaker is open after a
check's ``ps`` reads, that check does not inspect a service whose ``ps``
raised. Docker is never called: a stand-in answers ``ps`` and ``inspect``.
"""

import subprocess
from unittest.mock import Mock

import pytest

from panther.plugins.environments.config_schema import EnvironmentConfig
from panther.plugins.environments.network_environment.base_environment_monitor import (  # noqa: E501
    ServiceHealthState,
)
from panther.plugins.environments.network_environment.docker_compose.background_service_monitor import (  # noqa: E501
    BackgroundServiceMonitor,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)


class Containers:
    """A stand-in for ``execute_docker_command`` over one container per service.

    Each container is named after its service and runs unless ``exited`` names
    it with its exit code. ``ps`` matches its name filter exactly, so one
    service's name never matches another that contains it. Every call's
    arguments are kept in ``calls``, and each ``inspect`` is also recorded by
    container name. The next ``inspect`` of a container named in ``unreadable``
    raises once, as a Docker daemon hiccup would. Every call about a service
    named in ``hung`` times out, whichever of its container names it uses. A
    ``ps`` whose name filter is a key of ``ps_errors`` raises that error.
    """

    def __init__(self, names):
        self.names = list(names)
        self.exited = {}
        self.calls = []
        self.inspected = []
        self.unreadable = set()
        self.hung = set()
        self.ps_errors = {}

    def __call__(self, docker_args, check=False, timeout=None):
        """Answer ``ps`` and ``inspect`` from the containers' states.

        Docker matches an unanchored name filter as a substring; this stand-in
        matches the anchored and the unanchored forms exactly.
        """
        result = Mock()
        name = docker_args[-1]
        self.calls.append(list(docker_args))
        if docker_args[0] != "ps":
            self.inspected.append(name)
        if any(service in name for service in self.hung):
            raise subprocess.TimeoutExpired(["docker", *docker_args], timeout)
        if docker_args[0] == "ps":
            if name in self.ps_errors:
                raise self.ps_errors[name]
            wanted = name.removeprefix("name=").strip("^$")
            running = wanted in self.names and wanted not in self.exited
            result.stdout = "container_id\n" if running else ""
        else:
            if name in self.unreadable:
                self.unreadable.discard(name)
                raise RuntimeError(f"cannot inspect {name}")
            code = self.exited.get(name)
            result.stdout = "" if code is None else f"exited {code}\n"
        return result

    def count(self, verb):
        """How many calls so far ran one docker command, ``ps`` or ``inspect``."""
        return sum(1 for args in self.calls if args[0] == verb)


def watch(
    services,
    testers,
    critical_services=(),
    continue_on_failure=False,
    failure_threshold_count=1,
    allow_partial_deployment=False,
):
    """Monitor services on an environment double, as its running loop would.

    Args:
        services: The services the monitor checks.
        testers: The services whose exit ends the test.
        critical_services: The services whose failure ends the test.
        continue_on_failure: The test's ``continue_on_failure``.
        failure_threshold_count: Failed checks before a service has failed.
        allow_partial_deployment: Whether the test goes on until more than
            half of the services have failed.

    Returns:
        The environment double, its container stand-in and the monitor.
    """
    config = Mock(spec=EnvironmentConfig)
    config.monitoring_interval_seconds = 0.05
    config.failure_threshold_count = failure_threshold_count
    config.critical_services = list(critical_services)
    config.allow_partial_deployment = allow_partial_deployment
    containers = Containers(services)
    env = Mock(spec=DockerComposeEnvironment)
    env.logger = Mock()
    env.env_name = "iut-exit-env"
    env.network_name = "iut-exit-net"
    env.test_config = Mock(continue_on_failure=continue_on_failure)
    env.request_early_termination = Mock()
    env.execute_docker_command = Mock(side_effect=containers)
    monitor = BackgroundServiceMonitor(env, services, config, testers=testers)
    # Each check below runs as it would inside the started monitoring loop.
    monitor.monitoring_active = True
    return env, containers, monitor


def info_lines_naming(env, service):
    """The INFO lines the monitor logged that name a service."""
    return [
        call.args[0]
        for call in env.logger.info.call_args_list
        if service in call.args[0]
    ]


def error_lines_naming(env, service):
    """The ERROR lines the monitor logged that name a service."""
    return [
        call.args[0]
        for call in env.logger.error.call_args_list
        if service in call.args[0]
    ]


@pytest.mark.parametrize("exit_code", [124, 0])
def test_a_planned_iut_exit_leaves_the_wait_to_the_tester(exit_code):
    env, containers, monitor = watch(["ivy_client", "server"], ["ivy_client"])
    containers.exited["server"] = exit_code

    monitor._check_health()

    env.request_early_termination.assert_not_called()
    env.end_wait_on_completion.assert_not_called()
    assert monitor.service_states["server"] == ServiceHealthState.COMPLETED
    assert monitor.failure_counts["server"] == 0
    env.logger.error.assert_not_called()
    assert len(info_lines_naming(env, "server")) == 1

    # A later check neither reads the completed service again nor logs it again.
    inspected = len(containers.inspected)
    monitor._check_health()

    assert len(containers.inspected) == inspected
    assert len(info_lines_naming(env, "server")) == 1
    assert monitor.service_states["server"] == ServiceHealthState.COMPLETED
    env.request_early_termination.assert_not_called()
    env.end_wait_on_completion.assert_not_called()


def test_a_critical_iuts_planned_exit_leaves_the_wait_to_the_tester():
    env, containers, monitor = watch(
        ["ivy_client", "server"], ["ivy_client"], critical_services=["server"]
    )
    containers.exited["server"] = 0

    monitor._check_health()

    env.request_early_termination.assert_not_called()
    env.end_wait_on_completion.assert_not_called()
    assert monitor.service_states["server"] == ServiceHealthState.COMPLETED
    env.logger.error.assert_not_called()


def test_an_iut_named_inside_the_testers_name_completes_alone():
    env, containers, monitor = watch(["ivy_client", "client"], ["ivy_client"])
    containers.exited["client"] = 0

    monitor._check_health()

    env.request_early_termination.assert_not_called()
    env.end_wait_on_completion.assert_not_called()
    assert monitor.service_states["client"] == ServiceHealthState.COMPLETED
    assert monitor.service_states["ivy_client"] == ServiceHealthState.READY


def test_the_testers_later_exit_ends_the_wait():
    env, containers, monitor = watch(["ivy_client", "server"], ["ivy_client"])
    containers.exited["server"] = 124
    monitor._check_health()

    containers.exited["ivy_client"] = 124
    monitor._check_health()

    env.end_wait_on_completion.assert_called_once_with(
        "Tester 'ivy_client' exited (code 124)"
    )
    env.request_early_termination.assert_not_called()
    env.logger.error.assert_not_called()


def test_without_a_tester_a_planned_iut_exit_ends_the_wait():
    env, containers, monitor = watch(["client", "server"], [])
    containers.exited["client"] = 0

    monitor._check_health()

    env.end_wait_on_completion.assert_called_once_with(
        "Service 'client' exited (code 0)"
    )
    env.request_early_termination.assert_not_called()
    assert monitor.monitoring_active is False
    assert monitor.service_states["client"] == ServiceHealthState.COMPLETED
    assert info_lines_naming(env, "client") == [
        "Service 'client' exited (code 0): ending the wait"
    ]
    env.logger.error.assert_not_called()


@pytest.mark.parametrize("continue_on_failure", [False, True])
def test_without_a_tester_a_critical_crash_beside_a_planned_exit_fails(
    continue_on_failure,
):
    env, containers, monitor = watch(
        ["client", "server"],
        [],
        critical_services=["server"],
        continue_on_failure=continue_on_failure,
    )
    containers.exited["client"] = 0
    containers.exited["server"] = 139

    monitor._check_health()

    env.request_early_termination.assert_called_once()
    reason, details = env.request_early_termination.call_args[0]
    assert "Service 'server' failed" in reason
    assert details["failed_services"] == ["server"]
    assert monitor.service_states["server"] == ServiceHealthState.FAILED
    assert monitor.service_states["client"] == ServiceHealthState.COMPLETED
    env.end_wait_on_completion.assert_not_called()
    assert error_lines_naming(env, "server")


def test_without_a_tester_a_crash_beside_a_planned_exit_fails():
    env, containers, monitor = watch(["client", "server"], [])
    containers.exited["client"] = 0
    containers.exited["server"] = 139

    monitor._check_health()

    env.request_early_termination.assert_called_once()
    reason, details = env.request_early_termination.call_args[0]
    assert "Service 'server' failed" in reason
    assert details["failed_services"] == ["server"]
    assert error_lines_naming(env, "server")
    env.end_wait_on_completion.assert_not_called()


@pytest.mark.parametrize(
    ("critical_services", "continue_on_failure"),
    [(["server"], False), (["server"], True), ([], False)],
)
@pytest.mark.parametrize("limit", [2, 3])
def test_without_a_tester_a_crash_reaching_its_limit_beside_a_planned_exit_fails(
    limit, critical_services, continue_on_failure
):
    env, containers, monitor = watch(
        ["client", "server"],
        [],
        critical_services=critical_services,
        continue_on_failure=continue_on_failure,
        failure_threshold_count=limit,
    )
    containers.exited["server"] = 139
    for _ in range(limit - 1):
        monitor._check_health()
    env.request_early_termination.assert_not_called()

    # The client ends in the very check that brings the server to its limit.
    containers.exited["client"] = 0
    monitor._check_health()

    env.request_early_termination.assert_called_once()
    reason, details = env.request_early_termination.call_args[0]
    assert f"Service 'server' failed {limit} times" in reason
    assert details["failed_services"] == ["server"]
    env.end_wait_on_completion.assert_not_called()
    assert monitor.service_states["server"] == ServiceHealthState.FAILED
    assert monitor.monitoring_active is False


def test_without_a_tester_a_planned_exit_beside_a_crash_below_its_limit_completes():
    env, containers, monitor = watch(
        ["client", "server"],
        [],
        critical_services=["server"],
        failure_threshold_count=2,
    )
    containers.exited["client"] = 0
    containers.exited["server"] = 139

    monitor._check_health()

    assert monitor.service_states["server"] == ServiceHealthState.FAILING
    env.end_wait_on_completion.assert_called_once_with(
        "Service 'client' exited (code 0)"
    )
    env.request_early_termination.assert_not_called()


def test_without_a_tester_continue_on_failure_records_a_crash_then_completes():
    env, containers, monitor = watch(["client", "server"], [], continue_on_failure=True)
    containers.exited["client"] = 0
    containers.exited["server"] = 139

    monitor._check_health()

    assert monitor.service_states["server"] == ServiceHealthState.FAILED
    assert monitor._get_termination_details()["failed_services"] == ["server"]
    assert error_lines_naming(env, "server")
    env.end_wait_on_completion.assert_called_once_with(
        "Service 'client' exited (code 0)"
    )
    env.request_early_termination.assert_not_called()
    assert monitor.monitoring_active is False


def test_an_iut_crash_stays_a_failure():
    env, containers, monitor = watch(["ivy_client", "server"], ["ivy_client"])
    containers.exited["server"] = 139

    monitor._check_health()

    env.request_early_termination.assert_called_once()
    reason, details = env.request_early_termination.call_args[0]
    assert "Service 'server' failed" in reason
    assert details["failed_services"] == ["server"]
    assert "exit_code" not in details
    env.end_wait_on_completion.assert_not_called()
    assert monitor.service_states["server"] == ServiceHealthState.FAILED


@pytest.mark.parametrize("limit", [2, 3])
def test_a_crash_ends_the_test_at_its_limit_while_the_tester_runs(limit):
    env, containers, monitor = watch(
        ["ivy_client", "server"], ["ivy_client"], failure_threshold_count=limit
    )
    containers.exited["server"] = 139

    for _ in range(limit - 1):
        monitor._check_health()
    env.request_early_termination.assert_not_called()
    monitor._check_health()

    env.request_early_termination.assert_called_once()
    reason, details = env.request_early_termination.call_args[0]
    assert f"Service 'server' failed {limit} times" in reason
    assert details["failed_services"] == ["server"]
    env.end_wait_on_completion.assert_not_called()
    assert monitor.monitoring_active is False


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_a_tester_that_exits_as_a_crash_reaches_its_limit_ends_the_wait(limit):
    env, containers, monitor = watch(
        ["ivy_client", "server"],
        ["ivy_client"],
        critical_services=["server"],
        failure_threshold_count=limit,
    )
    containers.exited["server"] = 139
    for _ in range(limit - 1):
        monitor._check_health()

    containers.exited["ivy_client"] = 0
    monitor._check_health()

    env.end_wait_on_completion.assert_called_once_with(
        "Tester 'ivy_client' exited (code 0)"
    )
    env.request_early_termination.assert_not_called()


@pytest.mark.parametrize("limit", [1, 2])
def test_the_reason_counts_checks_not_the_services_that_failed_in_one(limit):
    env, containers, monitor = watch(
        ["svc-a", "svc-b", "svc-c"],
        [],
        failure_threshold_count=limit,
        allow_partial_deployment=True,
    )
    containers.exited.update({"svc-a": 139, "svc-b": 139, "svc-c": 139})

    for _ in range(limit):
        monitor._check_health()

    # Two of three services make more than half: the second one ends the test.
    env.request_early_termination.assert_called_once()
    reason, details = env.request_early_termination.call_args[0]
    assert reason == (
        f"DockerCompose-iut-exit-env failed {limit} times (threshold: {limit}) - "
        f"Service 'svc-b' failed {limit} times"
    )
    assert details["failed_services"] == ["svc-a", "svc-b"]
    assert details["failure_count"] == limit


@pytest.mark.parametrize(
    ("critical_services", "continue_on_failure", "count"),
    [([], False, 4), (["svc-b"], True, 2)],
    ids=["the-longest-failure-of-a-majority", "a-critical-service-alone"],
)
def test_the_reason_carries_the_highest_count_of_the_services_that_end_the_test(
    critical_services, continue_on_failure, count
):
    env, containers, monitor = watch(
        ["svc-a", "svc-b", "svc-c"],
        [],
        critical_services=critical_services,
        continue_on_failure=continue_on_failure,
        failure_threshold_count=2,
        allow_partial_deployment=True,
    )
    containers.exited["svc-a"] = 139
    monitor._check_health()
    monitor._check_health()
    containers.exited["svc-b"] = 139
    monitor._check_health()
    env.request_early_termination.assert_not_called()

    monitor._check_health()

    env.request_early_termination.assert_called_once()
    reason, details = env.request_early_termination.call_args[0]
    assert f"failed {count} times (threshold: 2) - Service 'svc-b'" in reason
    assert details["failure_count"] == count
    assert details["service_failure_counts"] == {"svc-a": 4, "svc-b": 2, "svc-c": 0}


def test_a_crashed_service_is_read_again_and_stays_failed():
    env, containers, monitor = watch(
        ["ivy_client", "server"], ["ivy_client"], continue_on_failure=True
    )
    containers.exited["server"] = 139
    monitor._check_health()
    assert monitor.service_states["server"] == ServiceHealthState.FAILED
    reads = containers.inspected.count("server")

    monitor._check_health()

    assert containers.inspected.count("server") == reads + 1
    assert monitor.service_states["server"] == ServiceHealthState.FAILED
    env.request_early_termination.assert_not_called()
    env.end_wait_on_completion.assert_not_called()


def test_without_a_tester_a_service_whose_read_failed_ends_the_wait_at_its_exit():
    env, containers, monitor = watch(["client", "server"], [], continue_on_failure=True)
    containers.exited["client"] = 0
    containers.unreadable.add("client")
    monitor._check_health()
    assert monitor.service_states["client"] == ServiceHealthState.FAILED
    env.request_early_termination.assert_not_called()
    env.end_wait_on_completion.assert_not_called()

    monitor._check_health()

    env.end_wait_on_completion.assert_called_once_with(
        "Service 'client' exited (code 0)"
    )
    env.request_early_termination.assert_not_called()
    assert monitor.monitoring_active is False
    assert monitor.service_states["client"] == ServiceHealthState.COMPLETED
    assert monitor.failure_counts["client"] == 0


def test_a_service_whose_read_failed_completes_at_its_exit_while_a_tester_runs():
    env, containers, monitor = watch(
        ["ivy_client", "server"], ["ivy_client"], continue_on_failure=True
    )
    containers.exited["server"] = 0
    containers.unreadable.add("server")
    monitor._check_health()
    assert monitor.service_states["server"] == ServiceHealthState.FAILED

    monitor._check_health()

    assert monitor.service_states["server"] == ServiceHealthState.COMPLETED
    assert monitor.failure_counts["server"] == 0
    assert monitor.monitoring_active is True
    env.request_early_termination.assert_not_called()
    env.end_wait_on_completion.assert_not_called()


def test_a_failing_service_that_exits_as_planned_completes_with_no_failures():
    env, containers, monitor = watch(
        ["ivy_client", "server"], ["ivy_client"], failure_threshold_count=3
    )
    containers.exited["server"] = 1
    monitor._check_health()
    assert monitor.service_states["server"] == ServiceHealthState.FAILING
    assert monitor.failure_counts["server"] == 1

    containers.exited["server"] = 0
    monitor._check_health()

    assert monitor.service_states["server"] == ServiceHealthState.COMPLETED
    assert monitor.failure_counts["server"] == 0
    env.request_early_termination.assert_not_called()
    env.end_wait_on_completion.assert_not_called()


def test_a_restarted_monitor_reads_a_completed_service_again():
    env, containers, monitor = watch(["ivy_client", "server"], ["ivy_client"])
    containers.exited["server"] = 0
    monitor._check_health()
    assert monitor.service_states["server"] == ServiceHealthState.COMPLETED
    monitor.stop_monitoring()

    # The restarted monitor's thread checks nothing: the test runs the check.
    monitor._monitor_loop = lambda: None
    containers.exited["server"] = 139
    monitor.start_monitoring()
    monitor._check_health()
    monitor.stop_monitoring()

    assert monitor.service_states["server"] == ServiceHealthState.FAILED
    env.request_early_termination.assert_called_once()
    assert "Service 'server' failed" in env.request_early_termination.call_args[0][0]


@pytest.mark.parametrize("limit", [1, 2])
def test_two_crashes_in_one_check_end_the_test_once_for_the_first(limit):
    env, containers, monitor = watch(
        ["server", "client"], [], failure_threshold_count=limit
    )
    containers.exited["server"] = 139
    containers.exited["client"] = 1

    for _ in range(limit):
        monitor._check_health()

    env.request_early_termination.assert_called_once()
    reason, details = env.request_early_termination.call_args[0]
    assert "Service 'server' failed" in reason
    assert details["failed_services"] == ["server"]
    assert len(error_lines_naming(env, "Triggering early")) == 1
    assert monitor.monitoring_active is False


def test_an_inspect_asks_for_a_container_by_type():
    env, containers, monitor = watch(["ivy_client", "server"], ["ivy_client"])
    containers.exited["server"] = 0

    monitor._check_health()

    inspects = [args for args in containers.calls if args[0] == "inspect"]
    assert [args[:3] + args[-1:] for args in inspects] == [
        ["inspect", "--type", "container", "server"]
    ]


@pytest.mark.parametrize("testers", [[], ["svc-a"]])
@pytest.mark.parametrize(
    ("services", "inspects"),
    [
        (["svc-a", "svc-b"], 4),
        (["svc-a", "svc-b", "svc-c"], 0),
        (["svc-a", "svc-b", "svc-c", "svc-d"], 0),
    ],
)
def test_the_breaker_counts_each_ps_that_raises(services, inspects, testers):
    env, containers, monitor = watch(services, testers, failure_threshold_count=5)
    containers.hung.update(services)

    monitor._check_health()

    assert containers.count("ps") == len(services)
    assert containers.count("inspect") == inspects
    assert monitor.docker_failure_count == len(services)
    assert monitor.docker_circuit_open is (len(services) >= 3)
    # The services' own failures are counted whether or not they are inspected.
    assert monitor.failure_counts == {service: 1 for service in services}


def test_the_breaker_counts_one_services_ps_over_several_checks():
    env, containers, monitor = watch(["server"], [], failure_threshold_count=5)
    containers.hung.add("server")
    monitor._check_health()
    monitor._check_health()
    assert monitor.docker_circuit_open is False
    inspects = containers.count("inspect")
    assert inspects == 4

    monitor._check_health()

    assert monitor.docker_circuit_open is True
    assert monitor.docker_failure_count == 3
    assert containers.count("inspect") == inspects
    assert monitor.failure_counts["server"] == 3

    # The count is kept over the pause: one more ps that raises opens it again.
    monitor.docker_circuit_opened_at -= monitor.docker_circuit_timeout + 1
    monitor._check_health()

    assert monitor.docker_circuit_open is True
    assert monitor.docker_failure_count == 4
    assert containers.count("inspect") == inspects


@pytest.mark.parametrize(
    ("name_filter", "error", "ps_calls"),
    [
        ("name=^server$", FileNotFoundError("docker"), 1),
        (
            "name=iut-exit-net_server_1",
            subprocess.TimeoutExpired(["docker", "ps"], 10.0),
            2,
        ),
    ],
    ids=["docker-is-missing", "the-legacy-names-ps-times-out"],
)
def test_the_breaker_counts_any_ps_that_raises(name_filter, error, ps_calls):
    env, containers, monitor = watch(["server"], [], failure_threshold_count=5)
    containers.exited["server"] = 1
    containers.ps_errors[name_filter] = error

    monitor._check_health()

    assert containers.count("ps") == ps_calls
    assert monitor.docker_failure_count == 1
    assert monitor.failure_counts["server"] == 1


@pytest.mark.parametrize(
    "services", [["svc-a", "svc-b", "svc-c"], ["svc-a", "svc-b", "svc-c", "svc-d"]]
)
def test_an_open_breaker_pauses_the_reads_then_lets_them_resume(services):
    env, containers, monitor = watch(services, [], failure_threshold_count=5)
    containers.hung.update(services)
    monitor._check_health()
    calls = len(containers.calls)

    monitor._check_health()

    assert len(containers.calls) == calls
    assert monitor.failure_counts == {service: 1 for service in services}

    # The pause is over and Docker answers again.
    monitor.docker_circuit_opened_at -= monitor.docker_circuit_timeout + 1
    containers.hung.clear()
    monitor._check_health()

    assert monitor.docker_circuit_open is False
    assert monitor.docker_failure_count == 0
    assert set(monitor.service_states.values()) == {ServiceHealthState.READY}
    assert monitor.failure_counts == {service: 0 for service in services}


def test_an_open_breaker_still_reads_a_tester_whose_ps_answered():
    hung = ["svc-a", "svc-b", "svc-c"]
    env, containers, monitor = watch(["ivy_client", *hung], ["ivy_client"])
    containers.exited["ivy_client"] = 0
    containers.hung.update(hung)

    monitor._check_health()

    env.end_wait_on_completion.assert_called_once_with(
        "Tester 'ivy_client' exited (code 0)"
    )
    env.request_early_termination.assert_not_called()
    assert containers.inspected == ["ivy_client"]


def test_an_open_breaker_still_reads_an_iut_whose_ps_answered():
    hung = ["ivy_client", "svc-a", "svc-b"]
    env, containers, monitor = watch(
        ["server", *hung], ["ivy_client"], failure_threshold_count=5
    )
    containers.exited["server"] = 0
    containers.hung.update(hung)

    monitor._check_health()

    assert monitor.docker_circuit_open is True
    assert containers.inspected == ["server"]
    assert monitor.service_states["server"] == ServiceHealthState.COMPLETED


def test_a_later_answer_in_the_same_check_closes_the_breaker():
    hung = ["svc-a", "svc-b", "svc-c"]
    env, containers, monitor = watch([*hung, "server"], [], failure_threshold_count=5)
    containers.hung.update(hung)

    monitor._check_health()

    assert monitor.docker_circuit_open is False
    assert monitor.docker_failure_count == 0
    # Docker answers, so the services whose ps raised are inspected.
    assert containers.count("inspect") == 6
    env.logger.error.assert_called_once_with(
        "Docker circuit breaker opened due to repeated failures"
    )


def test_a_hung_docker_still_ends_the_test():
    services = ["svc-a", "svc-b", "svc-c"]
    env, containers, monitor = watch(services, [])
    containers.hung.update(services)

    monitor._check_health()

    env.request_early_termination.assert_called_once()
    assert "Service 'svc-a' failed" in env.request_early_termination.call_args[0][0]
    assert monitor.monitoring_active is False
