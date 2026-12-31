"""A set network_name names the Docker Compose project; unset, the output folder does.

The project name is what Compose receives as ``COMPOSE_PROJECT_NAME`` at up and
as ``-p`` at pre-launch, kill and down; Compose names the network
``<project>_panther_network`` from it. A set name is a name the user chose, so
teardown does not sweep the daemon's containers, images, volumes and networks by
it; an unset run sweeps by its folder-derived name as before. Only a
docker_compose network environment checks the name at load: the other network
environments ignore it and accept any string. It takes ``panther_network``, the
default that earlier versions wrote into every saved configuration, as unset.

Teardown waits, up to its timeout, while a container named for a service is
still listed or cannot be looked for, and names it when the time runs out. It logs
that the Docker resources were cleaned up only when the sweep reported no failure.
"""

import logging
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml
from pydantic import ValidationError

from panther.config.core.manager import ConfigurationManager
from panther.config.core.models.environment import NetworkEnvironmentConfig
from panther.plugins.environments.network_environment.docker_compose import (
    docker_compose_lifecycle_manager as lifecycle_module,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_lifecycle_manager import (  # noqa: E501
    DockerComposeLifecycleManager,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (  # noqa: E501
    ShadowNSConfig,
)
from panther.plugins.environments.network_environment.utils import (
    NetworkEnvironmentUtils,
)

#: The output folder of a test, as PANTHER names it: ``<index>_<test name>``.
FOLDER = "3_bgp_update_compliance"
#: The project name PANTHER derives from that folder.
FOLDER_PROJECT = "3-bgp-update-compliance"
#: The INFO line teardown logs instead of sweeping by a configured name.
SWEEP_SKIPPED = "Skipping the Docker resource sweep"

REFUSED = (
    "Lab_1",
    "lab_1",
    "LAB",
    "lab.1",
    "-lab",
    "lab-",
    "a--b",
    "",
    "default",
    "host",
    "bridge",
    "none",
    "a" * 65,
    "Panther_network",
    "panther_network_2",
)
ACCEPTED = ("lab", "shared-lab", "3-bgp", "a" * 64)
#: Names a docker_compose config refuses that loaded in the other network
#: environments before the check existed, and still do.
IGNORED_ELSEWHERE = ("shadow_net", "panther_network", "Lab_1")
#: The names the load check is compared with initialize() on. The empty name is
#: left out: initialize() treats it as unset, which a test of its own pins.
LOAD_CHECK_SAMPLE = tuple(name for name in REFUSED + ACCEPTED if name)


class RecordingDocker:
    """Records every Docker command the lifecycle manager runs."""

    def __init__(self):
        self.commands = []
        self.up_environments = []

    def execute_docker_command(self, docker_args, timeout=None, check=True, env=None):
        self.commands.append(list(docker_args))
        return subprocess.CompletedProcess(docker_args, 0, "", "")

    def execute_with_logging(self, command, stdout_file, stderr_file, timeout, env):
        self.up_environments.append(dict(env))


def a_service(name="server"):
    return SimpleNamespace(service_name=name, environments={})


def build(tmp_path, config):
    """A real environment for ``config``, initialized in a test's output folder."""
    output_dir = tmp_path / FOLDER
    output_dir.mkdir(parents=True)
    events = MagicMock()
    env = DockerComposeEnvironment(
        env_config_to_test=config,
        output_dir=str(output_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = [a_service()]
    env.initialize(None, output_dir, events, None)
    docker = RecordingDocker()
    env.lifecycle_manager.docker_executor = docker
    env.lifecycle_manager.wait_for_cleanup = lambda timeout=30: None
    return env, docker


def launch_as_a_run_does(tmp_path, config):
    """A real environment launched in the order a test run follows.

    The environment is initialized before it has any service managers, so it
    builds no lifecycle manager then; the services arrive afterwards, and the
    launch builds the lifecycle manager on demand.
    """
    output_dir = tmp_path / FOLDER
    output_dir.mkdir(parents=True)
    events = MagicMock()
    env = DockerComposeEnvironment(
        env_config_to_test=config,
        output_dir=str(output_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.initialize(None, output_dir, events, None)
    assert getattr(env, "lifecycle_manager", None) is None

    env.services_managers = [a_service()]
    docker = RecordingDocker()
    env.execute_docker_command = docker.execute_docker_command
    env.execute_with_logging = docker.execute_with_logging
    env.deploy_services_monitoring = lambda: True
    env.launch_environment_services()
    env.lifecycle_manager.wait_for_cleanup = lambda timeout=30: None
    return env, docker


def project_flags(commands):
    """The compose verb and ``-p`` value of each compose command, in order."""
    flags = []
    for command in commands:
        if command[:1] == ["compose"] and "-p" in command:
            at = command.index("-p")
            flags.append((command[at + 2], command[at + 1]))
    return flags


class CollectingHandler(logging.Handler):
    """Keeps every record the logger it is attached to handles."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def teardown_logging(env):
    """Tear ``env`` down with the sweep patched; return the sweep and INFO lines."""
    manager = env.lifecycle_manager
    handler = CollectingHandler()
    level = manager.logger.level
    manager.logger.addHandler(handler)
    manager.logger.setLevel(logging.INFO)
    try:
        with patch.object(NetworkEnvironmentUtils, "cleanup_docker_resources") as sweep:
            manager.teardown_services()
    finally:
        manager.logger.removeHandler(handler)
        manager.logger.setLevel(level)
    infos = [r.getMessage() for r in handler.records if r.levelno == logging.INFO]
    return sweep, infos


def test_network_name_is_unset_by_default():
    assert NetworkEnvironmentConfig(type="docker_compose").network_name is None
    assert DockerComposeConfig().network_name is None


def test_a_set_network_name_is_the_compose_project_at_up_kill_and_down(tmp_path):
    env, docker = build(tmp_path, DockerComposeConfig(network_name="shared-lab"))

    up_env = env.lifecycle_manager.extract_service_environment_variables()
    with patch.object(NetworkEnvironmentUtils, "cleanup_docker_resources"):
        env.lifecycle_manager.teardown_services()

    assert env.network_name == "shared-lab"
    assert up_env["COMPOSE_PROJECT_NAME"] == "shared-lab"
    assert project_flags(docker.commands) == [
        ("kill", "shared-lab"),
        ("down", "shared-lab"),
    ]


def test_a_launched_run_uses_the_set_name_at_pre_launch_up_kill_and_down(tmp_path):
    env, docker = launch_as_a_run_does(
        tmp_path, DockerComposeConfig(network_name="shared-lab")
    )

    assert project_flags(docker.commands) == [("down", "shared-lab")]
    assert [e["COMPOSE_PROJECT_NAME"] for e in docker.up_environments] == ["shared-lab"]

    with patch.object(NetworkEnvironmentUtils, "cleanup_docker_resources"):
        env.lifecycle_manager.teardown_services()

    assert project_flags(docker.commands) == [
        ("down", "shared-lab"),
        ("kill", "shared-lab"),
        ("down", "shared-lab"),
    ]


def test_a_network_name_set_through_the_loaded_config_reaches_the_project(tmp_path):
    loaded = NetworkEnvironmentConfig(type="docker_compose", network_name="lab")
    config = DockerComposeConfig(**loaded.model_dump())

    env, _ = build(tmp_path, config)

    assert env.network_name == "lab"


def test_a_configuration_saved_with_the_former_default_loads_as_unset(tmp_path):
    """The former default was never the project's name, so the folder names it."""
    saved = tmp_path / "experiment_config.yaml"
    picoquic = {"name": "picoquic", "type": "iut"}
    quic = {"name": "quic", "version": "rfc9000"}
    client = {**quic, "role": "client", "target": "server"}
    test = {
        "name": "saved by an earlier run",
        "network_environment": {
            "type": "docker_compose",
            "network_name": "panther_network",
        },
        "services": {
            "server": {
                "implementation": picoquic,
                "protocol": {**quic, "role": "server"},
            },
            "client": {"implementation": picoquic, "protocol": client},
        },
    }
    saved.write_text(yaml.safe_dump({"tests": [test]}), encoding="utf-8")

    loaded = ConfigurationManager().load_experiment_config(saved)

    [environment] = [test.network_environment for test in loaded.tests]
    assert environment.network_name is None
    env, _ = build(tmp_path, DockerComposeConfig(network_name="panther_network"))
    assert env.network_name == FOLDER_PROJECT


@pytest.mark.parametrize("name", REFUSED)
def test_a_name_panthers_sanitizer_would_change_is_refused_at_load(name):
    with pytest.raises(ValidationError, match="network_name"):
        NetworkEnvironmentConfig(type="docker_compose", network_name=name)
    with pytest.raises(ValidationError, match="network_name"):
        DockerComposeConfig(network_name=name)


@pytest.mark.parametrize("name", ACCEPTED)
def test_a_name_panthers_sanitizer_keeps_is_accepted(name):
    assert DockerComposeConfig(network_name=name).network_name == name


@pytest.mark.parametrize("name", IGNORED_ELSEWHERE)
@pytest.mark.parametrize(
    "load",
    [
        lambda name: ShadowNSConfig(network_name=name),
        lambda name: LocalhostSingleContainerConfig(network_name=name),
        lambda name: NetworkEnvironmentConfig(type="shadow_ns", network_name=name),
    ],
    ids=["shadow_ns", "localhost_single_container", "loaded_as_shadow_ns"],
)
def test_a_network_environment_that_ignores_the_name_accepts_any(load, name):
    assert load(name).network_name == name


def test_a_refused_name_is_reported_at_network_name_with_its_value():
    with pytest.raises(ValidationError) as caught:
        DockerComposeConfig(network_name="Lab_1")

    [error] = caught.value.errors()
    assert error["loc"] == ("network_name",)
    assert error["input"] == "Lab_1"


def test_a_refused_name_is_reported_beside_another_fields_error():
    with pytest.raises(ValidationError) as caught:
        DockerComposeConfig(network_name="Lab_1", deploy_timeout="not-a-number")

    assert sorted(error["loc"] for error in caught.value.errors()) == [
        ("deploy_timeout",),
        ("network_name",),
    ]


def test_a_refused_assignment_keeps_the_old_name():
    config = DockerComposeConfig(network_name="lab")

    with pytest.raises(ValidationError, match="network_name"):
        config.network_name = "Lab_1"

    assert config.network_name == "lab"


def test_other_fields_stay_assignable_after_a_refused_name():
    config = DockerComposeConfig(network_name="lab")
    with pytest.raises(ValidationError, match="network_name"):
        config.network_name = "Lab_1"

    config.deploy_timeout = 10

    assert config.deploy_timeout == 10


def test_an_empty_network_name_reaches_initialize_as_unset(tmp_path):
    with pytest.raises(ValidationError, match="network_name"):
        DockerComposeConfig(network_name="")

    env, _ = build(tmp_path, DockerComposeConfig.model_construct(network_name=""))

    assert env.network_name == FOLDER_PROJECT


@pytest.mark.parametrize("name", LOAD_CHECK_SAMPLE)
def test_on_a_sample_the_load_check_accepts_the_names_initialize_keeps(tmp_path, name):
    try:
        DockerComposeConfig(network_name=name)
        accepted = True
    except ValidationError:
        accepted = False
    unchecked = DockerComposeConfig.model_construct(network_name=name)

    env, _ = build(tmp_path, unchecked)

    assert (env.network_name == name) is accepted


def test_teardown_sweeps_by_name_only_when_network_name_is_unset(tmp_path):
    unset_env, _ = build(tmp_path / "unset", DockerComposeConfig())
    set_env, _ = build(tmp_path / "set", DockerComposeConfig(network_name="picoquic"))

    with patch.object(NetworkEnvironmentUtils, "cleanup_docker_resources") as sweep:
        set_env.lifecycle_manager.teardown_services()
        assert sweep.call_count == 0
        unset_env.lifecycle_manager.teardown_services()

    assert [call.kwargs["prefix"] for call in sweep.call_args_list] == [FOLDER_PROJECT]


def test_a_launched_run_skips_the_sweep_by_a_set_name_and_says_so(tmp_path):
    env, _ = launch_as_a_run_does(
        tmp_path, DockerComposeConfig(network_name="picoquic")
    )

    sweep, infos = teardown_logging(env)

    assert env.lifecycle_manager.sweep_by_prefix is False
    assert sweep.call_count == 0
    assert [line for line in infos if line.startswith(SWEEP_SKIPPED)] == [
        f"{SWEEP_SKIPPED}: project 'picoquic' is a configured network_name; "
        "compose down removes its containers and networks"
    ]


def test_a_launched_run_sweeps_by_an_unset_name(tmp_path):
    env, _ = launch_as_a_run_does(tmp_path, DockerComposeConfig())

    sweep, infos = teardown_logging(env)

    assert env.lifecycle_manager.sweep_by_prefix is True
    assert [call.kwargs["prefix"] for call in sweep.call_args_list] == [FOLDER_PROJECT]
    assert "Docker resources cleaned up" in infos
    assert not [line for line in infos if line.startswith(SWEEP_SKIPPED)]


def test_an_unset_network_name_keeps_the_output_folder_project(tmp_path):
    env, docker = build(tmp_path, DockerComposeConfig())

    up_env = env.lifecycle_manager.extract_service_environment_variables()
    with patch.object(NetworkEnvironmentUtils, "cleanup_docker_resources"):
        env.lifecycle_manager.teardown_services()

    assert env.network_name == FOLDER_PROJECT
    assert up_env["COMPOSE_PROJECT_NAME"] == FOLDER_PROJECT
    assert project_flags(docker.commands) == [
        ("kill", FOLDER_PROJECT),
        ("down", FOLDER_PROJECT),
    ]


class ListingDocker(RecordingDocker):
    """A Docker whose ``ps -a`` keeps listing the containers it was given."""

    def __init__(self, listed):
        super().__init__()
        self.listed = list(listed)

    def execute_docker_command(self, docker_args, timeout=None, check=True, env=None):
        done = super().execute_docker_command(docker_args, timeout, check)
        if docker_args[:1] == ["ps"]:
            return SimpleNamespace(stdout="".join(f"{n}\n" for n in self.listed))
        return done


class FakeClock:
    """Stands in for the lifecycle module's ``time``: a sleep only moves it on."""

    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(lifecycle_module, "time", fake)
    return fake


def a_lifecycle_manager(tmp_path, docker, services=("server",)):
    return DockerComposeLifecycleManager(
        services_managers=[a_service(name) for name in services],
        network_name=FOLDER_PROJECT,
        config_file_path=tmp_path / "docker-compose.yml",
        output_dir=tmp_path,
        timeout=5,
        docker_executor=docker,
        logger=logging.getLogger(f"{__name__}.lifecycle"),
    )


@pytest.fixture
def records():
    """Every record a lifecycle manager of this file logs."""
    logger = logging.getLogger(f"{__name__}.lifecycle")
    handler = CollectingHandler()
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


def lines_at(handler, level):
    return [r.getMessage() for r in handler.records if r.levelno == level]


def test_cleanup_waits_its_timeout_for_a_container_that_remains(
    tmp_path, clock, records
):
    manager = a_lifecycle_manager(tmp_path, ListingDocker(["server"]))

    manager.wait_for_cleanup(timeout=30)

    assert clock.now >= 30
    assert "Cleanup completed successfully" not in lines_at(records, logging.INFO)
    [warning] = lines_at(records, logging.WARNING)
    assert warning.startswith("Cleanup verification timed out after 30 seconds")
    assert "server" in warning


def test_cleanup_ends_at_once_when_no_container_remains(tmp_path, clock, records):
    manager = a_lifecycle_manager(tmp_path, ListingDocker([]))

    manager.wait_for_cleanup(timeout=30)

    assert clock.now == 0
    assert "Cleanup completed successfully" in lines_at(records, logging.INFO)
    assert lines_at(records, logging.WARNING) == []


def test_the_container_check_matches_the_service_name_whole(tmp_path):
    docker = ListingDocker(["server-backup", "old_server"])
    manager = a_lifecycle_manager(tmp_path, docker)

    assert manager.check_container_existence("server") is False
    [ps] = [command for command in docker.commands if command[:1] == ["ps"]]
    assert ps[ps.index("--filter") + 1] == "name=^server$"


def test_the_container_check_finds_a_container_of_that_name(tmp_path):
    manager = a_lifecycle_manager(tmp_path, ListingDocker(["server"]))

    assert manager.check_container_existence("server") is True


def test_teardown_logs_no_cleanup_when_the_sweep_failed(
    tmp_path, monkeypatch, clock, records
):
    def unreachable_daemon(cmd, capture_output=False, text=False, timeout=None):
        return SimpleNamespace(
            returncode=1, stdout="", stderr="Cannot connect to the Docker daemon\n"
        )

    monkeypatch.setattr(subprocess, "run", unreachable_daemon)
    manager = a_lifecycle_manager(tmp_path, ListingDocker([]))

    manager.teardown_services()

    assert "Docker resources cleaned up" not in lines_at(records, logging.INFO)
    failed = "Docker resource cleanup failed for: containers, images, volumes, networks"
    assert failed in lines_at(records, logging.DEBUG)


def test_teardown_logs_the_cleanup_when_the_sweep_succeeded(
    tmp_path, monkeypatch, clock, records
):
    def empty_daemon(cmd, capture_output=False, text=False, timeout=None):
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", empty_daemon)
    manager = a_lifecycle_manager(tmp_path, ListingDocker([]))

    manager.teardown_services()

    assert "Docker resources cleaned up" in lines_at(records, logging.INFO)


def ps_result(stdout="", stderr="", returncode=0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


#: What a scripted ``docker ps`` answers.
GONE = ps_result()
NO_DAEMON = ps_result(
    stderr="Cannot connect to the Docker daemon\nIs it running?\n", returncode=1
)
HANGS = "hangs"


class ScriptedDocker(RecordingDocker):
    """A Docker whose ``ps`` gives each service its answers in turn.

    The last answer repeats; an exception is raised. A ``ps`` that hangs uses
    its whole time limit, and each one takes ``seconds`` besides; the limit
    defaults to 300 s, as the real executor's does.
    """

    def __init__(self, clock, answers, seconds=0):
        super().__init__()
        self.clock = clock
        self.answers = {name: list(given) for name, given in answers.items()}
        self.seconds = seconds
        self.limits = []

    def execute_docker_command(self, docker_args, timeout=300, check=True, env=None):
        super().execute_docker_command(docker_args, timeout, check)
        name = docker_args[docker_args.index("--filter") + 1][len("name=^") : -1]
        given = self.answers[name]
        answer = given.pop(0) if len(given) > 1 else given[0]
        self.limits.append(timeout)
        self.clock.now += self.seconds
        if answer is HANGS:
            self.clock.now += timeout
            raise subprocess.TimeoutExpired(["docker", *docker_args], timeout)
        if isinstance(answer, Exception):
            raise answer
        return answer


def listed(name):
    return ps_result(stdout=f"{name}\n")


TIMED_OUT = "Cleanup verification timed out after"


def test_a_container_check_that_hangs_ends_with_the_wait(tmp_path, clock, records):
    docker = ScriptedDocker(clock, {"server": [HANGS]})
    manager = a_lifecycle_manager(tmp_path, docker)

    manager.wait_for_cleanup(timeout=30)

    assert clock.now == 30
    assert docker.limits == [10, 10, 6]
    assert "Cleanup completed successfully" not in lines_at(records, logging.INFO)
    assert lines_at(records, logging.WARNING) == [
        f"{TIMED_OUT} 30 seconds; could not check: server (no answer within 6 s)"
    ]


def test_each_service_the_wait_could_not_check_is_named(tmp_path, clock, records):
    names = ["s1", "s2", "s3", "s4", "s5"]
    docker = ScriptedDocker(clock, {name: [HANGS] for name in names})
    manager = a_lifecycle_manager(tmp_path, docker, names)

    manager.wait_for_cleanup(timeout=30)

    assert clock.now == 30
    assert lines_at(records, logging.WARNING) == [
        f"{TIMED_OUT} 30 seconds; could not check: s1 (no answer within 10 s), "
        "s2 (no answer within 10 s), s3 (no answer within 10 s); "
        "not checked in time: s4, s5"
    ]


@pytest.mark.parametrize(
    "answer, error",
    [
        (NO_DAEMON, "Cannot connect to the Docker daemon"),
        (ps_result(returncode=125), "exit status 125"),
        (ps_result(returncode=-9), "exit status -9"),
        (
            ps_result(
                stderr="WARNING: Error loading config file\n\nNo daemon\n",
                returncode=1,
            ),
            "No daemon",
        ),
        (
            ps_result(stderr="WARNING: first\nWARNING: next\n", returncode=1),
            "WARNING: first",
        ),
        (OSError(), "OSError"),
        (OSError("cannot start docker\nmore"), "cannot start docker"),
    ],
    ids=[
        "with_an_error_text",
        "without_one",
        "killed_by_a_signal",
        "with_a_warning_before_the_error",
        "with_warnings_only",
        "by_an_exception_without_a_text",
        "by_an_exception_of_two_lines",
    ],
)
def test_a_container_check_that_fails_is_not_a_removed_container(
    tmp_path, clock, records, answer, error
):
    docker = ScriptedDocker(clock, {"server": [answer]})
    manager = a_lifecycle_manager(tmp_path, docker)

    manager.wait_for_cleanup(timeout=30)

    assert clock.now == 30
    assert "Cleanup completed successfully" not in lines_at(records, logging.INFO)
    assert lines_at(records, logging.WARNING) == [
        f"{TIMED_OUT} 30 seconds; could not check: server ({error})"
    ]


def test_cleanup_completes_once_a_failed_container_check_succeeds(
    tmp_path, clock, records
):
    docker = ScriptedDocker(clock, {"server": [NO_DAEMON, GONE]})
    manager = a_lifecycle_manager(tmp_path, docker)

    manager.wait_for_cleanup(timeout=30)

    assert clock.now == 2
    assert "Cleanup completed successfully" in lines_at(records, logging.INFO)
    assert lines_at(records, logging.WARNING) == []


def test_a_container_seen_before_the_checks_fail_is_still_named_as_present(
    tmp_path, clock, records
):
    docker = ScriptedDocker(clock, {"server": [listed("server"), NO_DAEMON]})
    manager = a_lifecycle_manager(tmp_path, docker)

    manager.wait_for_cleanup(timeout=30)

    assert lines_at(records, logging.WARNING) == [
        f"{TIMED_OUT} 30 seconds; containers still present: server"
    ]


def test_a_container_read_as_gone_is_not_gone_once_its_check_fails(
    tmp_path, clock, records
):
    docker = ScriptedDocker(
        clock, {"client": [listed("client"), GONE], "server": [GONE, NO_DAEMON]}
    )
    manager = a_lifecycle_manager(tmp_path, docker, ["client", "server"])

    manager.wait_for_cleanup(timeout=30)

    assert "Cleanup completed successfully" not in lines_at(records, logging.INFO)
    assert lines_at(records, logging.WARNING) == [
        f"{TIMED_OUT} 30 seconds; could not check: server "
        "(Cannot connect to the Docker daemon)"
    ]


@pytest.mark.parametrize("timeout, limits", [(3, [3, 1]), (2.5, [2, 1])])
def test_the_wait_does_not_sleep_past_its_timeout(
    tmp_path, clock, records, timeout, limits
):
    # A check that starts with less than a second left still gets one.
    docker = ScriptedDocker(clock, {"server": [listed("server")]})
    manager = a_lifecycle_manager(tmp_path, docker)

    manager.wait_for_cleanup(timeout=timeout)

    assert clock.now == timeout
    assert docker.limits == limits
    assert len(lines_at(records, logging.WARNING)) == 1


def test_a_check_that_overruns_the_timeout_ends_the_wait_with_its_warning(
    tmp_path, clock, records
):
    docker = ScriptedDocker(clock, {"server": [listed("server")]}, seconds=7)
    manager = a_lifecycle_manager(tmp_path, docker)

    manager.wait_for_cleanup(timeout=30)

    assert clock.now == 34
    assert lines_at(records, logging.WARNING) == [
        f"{TIMED_OUT} 30 seconds; containers still present: server"
    ]


@pytest.mark.parametrize(
    "client_answers, info, warnings",
    [
        (
            [listed("client")],
            False,
            [f"{TIMED_OUT} 20 seconds; containers still present: client"],
        ),
        ([listed("client"), GONE], True, []),
    ],
    ids=["the_other_remains", "the_other_goes_too"],
)
def test_a_container_read_as_gone_stays_gone_when_the_time_runs_out(
    tmp_path, clock, records, client_answers, info, warnings
):
    # The second pass ends after the client's check: no time is left.
    docker = ScriptedDocker(
        clock, {"client": client_answers, "server": [GONE]}, seconds=7
    )
    manager = a_lifecycle_manager(tmp_path, docker, ["client", "server"])

    manager.wait_for_cleanup(timeout=20)

    assert len(docker.limits) == 3
    infos = lines_at(records, logging.INFO)
    assert ("Cleanup completed successfully" in infos) is info
    assert lines_at(records, logging.WARNING) == warnings


def test_the_container_check_raises_when_docker_refuses_it(tmp_path, clock):
    docker = ScriptedDocker(clock, {"server": [NO_DAEMON]})
    manager = a_lifecycle_manager(tmp_path, docker)

    with pytest.raises(RuntimeError, match="^Cannot connect to the Docker daemon$"):
        manager.check_container_existence("server")
    assert docker.limits == [10]
