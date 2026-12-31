"""A failed teardown is named in the experiment's report; the test still passes.

A teardown counts as failed when one of its steps raises, or when containers
remain, or could not be checked, once its wait for them is over. The test's
verdict and the run's counts stay as they are. ``EXPERIMENT_REPORT.md`` and
``experiment_summary.json`` name the test, its folder, the error and the
command that removes what is left. A failed ``docker compose kill`` before a
``down`` that worked, and ports that are slow to come free, are no failed
teardown.

The experiment manager, the test cases and the Docker Compose environment are
the real ones; the test cases' phases before the teardown, and docker, are
replaced.
"""

import json
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.experiment import ExperimentConfig
from panther.core.exceptions.fast_fail import DockerComposeException
from panther.core.reporting.experiment_reporter import ExperimentReporter
from panther.core.reporting.status_collector import ServiceHealthSummary
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.test_case_impl import TestCase
from panther.plugins.environments.network_environment.docker_compose import (
    docker_compose_lifecycle_manager,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_single_container import (
    LocalhostSingleContainerEnvironment,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_ns import (
    ShadowNsEnvironment,
)
from panther.plugins.environments.network_environment.utils import (
    NetworkEnvironmentUtils,
    RemovedResourceCounts,
)

PHASES = (
    "setup_services",
    "prepare_services",
    "setup_environment",
    "deploy_services",
    "execute_steps",
    "validate_assertions",
)
HEADING = "## Failed Teardowns"


def docker_error(text, stderr=""):
    """Return the error a failed docker command raises."""
    return DockerComposeException(text, "docker compose", 1, stderr=stderr)


def answered(returncode=0, stdout="", stderr=""):
    """Return what a finished docker command gives."""
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class Docker:
    """Docker as one teardown sees it: each command answers or raises."""

    def __init__(self, kill=None, down=None, ps=None):
        self.answers = {"kill": kill, "down": down, "ps": ps}

    def execute_docker_command(self, docker_args, **_kwargs):
        for word, answer in self.answers.items():
            if word in docker_args and answer is not None:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return answered()


@pytest.fixture
def clock(monkeypatch):
    """Let the teardown's wait for its containers pass at once."""
    now = SimpleNamespace(seconds=0.0)
    monkeypatch.setattr(
        docker_compose_lifecycle_manager,
        "time",
        SimpleNamespace(
            time=lambda: now.seconds,
            sleep=lambda s: setattr(now, "seconds", now.seconds + s),
        ),
    )
    return now


@pytest.fixture
def sweep(monkeypatch):
    """Replace the sweep of leftovers by name; its answer can be set."""
    swept = MagicMock(return_value=RemovedResourceCounts())
    monkeypatch.setattr(NetworkEnvironmentUtils, "cleanup_docker_resources", swept)
    return swept


def compose_environment(output_dir, docker):
    """Return a deployed Docker Compose environment that talks to ``docker``."""
    events = MagicMock()
    environment = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(output_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    environment.services_managers = [
        SimpleNamespace(service_name="server", environments={})
    ]
    environment.initialize(None, output_dir, events, None)
    environment.lifecycle_manager.docker_executor = docker
    environment.lifecycle_manager.port_manager = None
    Path(environment.lifecycle_manager.config_file_path).write_text(
        "services:\n  server:\n    image: picoquic:latest\n"
    )
    environment.output_manager.perform_final_output_registration = MagicMock()
    return environment


@pytest.fixture
def run_two_tests(real_experiment_manager, minimal_test_config, clock, sweep):
    """Run two passing tests; the first tears down the environment given to it.

    Yields:
        A function from ``docker`` and ``change``, a function that alters the
        environment before the run, to the manager, once its cleanup has
        written the reports, and to the first test's environment.
    """
    manager = real_experiment_manager
    patchers = [
        patch.object(TestCase, name) for name in (*PHASES, "_run_tester_analysis")
    ]

    def run(docker, change=lambda environment: None):
        tests = [
            minimal_test_config.model_copy(update={"name": name})
            for name in ("first test", "second test")
        ]
        with patch.object(
            manager.plugin_manager,
            "validate_experiment_plugins",
            return_value=(True, []),
        ):
            manager.initialize_experiments(ExperimentConfig(tests=tests))
        manager.dry_run = False
        first = manager.test_cases[0]
        environment = compose_environment(first.test_experiment_dir, docker)
        change(environment)
        first.environment_plugin_manager = [environment]
        assert manager.run_tests() is True
        manager.cleanup()
        return manager, environment

    for patcher in patchers:
        patcher.start().return_value = True
    yield run
    for patcher in patchers:
        patcher.stop()


def reports_of(manager):
    """Return the run's Markdown report and its JSON summary."""
    folder = manager.experiment_dir
    return (
        (folder / "EXPERIMENT_REPORT.md").read_text(encoding="utf-8"),
        json.loads((folder / "experiment_summary.json").read_text(encoding="utf-8")),
    )


def registration_raises(environment):
    """Make the step before ``compose down`` raise, so that none runs."""
    environment.output_manager.perform_final_output_registration.side_effect = (
        PermissionError(13, "Permission denied", "/run/link")
    )


@pytest.mark.parametrize(
    "docker, change, error",
    [
        (
            Docker(
                down=docker_error(
                    "Docker command failed with return code 1",
                    stderr=" Container server  Stopping\npermission denied\n",
                )
            ),
            None,
            "Docker command failed with return code 1: permission denied",
        ),
        (
            Docker(down=subprocess.TimeoutExpired(["docker", "compose"], 300)),
            None,
            "no answer within 300 s",
        ),
        (
            Docker(ps=answered(stdout="server\n")),
            None,
            "Cleanup verification timed out after 30 seconds; "
            "containers still present: server",
        ),
        (
            Docker(ps=answered(1, stderr="Cannot connect to the Docker daemon")),
            None,
            "Cleanup verification timed out after 30 seconds; "
            "could not check: server (Cannot connect to the Docker daemon)",
        ),
        (
            Docker(),
            registration_raises,
            "[Errno 13] Permission denied: '/run/link'",
        ),
    ],
    ids=["down", "down-slow", "remains", "unchecked", "earlier-step"],
)
def test_the_reports_name_a_failed_teardown(run_two_tests, docker, change, error):
    """Both reports give the test, the error and the command; the test passes."""
    manager, environment = run_two_tests(docker, change or (lambda env: None))

    assert (manager.passed_test_count, manager.failed_test_count) == (2, 0)
    compose_file = environment.lifecycle_manager.config_file_path
    folder = manager.test_cases[0].test_experiment_dir.name
    project = environment.network_name
    down = f"-p {project} down -v --remove-orphans"
    command = (
        "env COMPOSE_PROJECT_NAME= "
        f"docker compose -f {shlex.quote(str(compose_file))} {down} || "
        f"env COMPOSE_PROJECT_NAME={project} COMPOSE_FILE= "
        f"docker compose --project-directory / {down}"
    )
    markdown, summary = reports_of(manager)
    assert summary["teardown_failures"] == [
        {
            "test": "first test",
            "folder": folder,
            "environment": "DockerComposeEnvironment",
            "error": error,
            "command": command,
        }
    ]
    section = markdown.split(HEADING + "\n", 1)[1].split("\n## ", 1)[0]
    assert section.strip().splitlines() == [
        f"- **first test** (`{folder}`, DockerComposeEnvironment): {error}",
        f"  - Remove what is left with: `{command}`",
    ]


def test_a_sweep_that_raises_is_a_failed_teardown(run_two_tests, sweep):
    """The sweep's error is kept beside what the wait then finds."""
    sweep.side_effect = ValueError("bad output")

    manager, _environment = run_two_tests(Docker(ps=answered(stdout="server\n")))

    (failure,) = manager.failed_teardowns()
    assert failure["error"] == (
        "bad output; Cleanup verification timed out after 30 seconds; "
        "containers still present: server"
    )


def test_each_step_that_failed_is_named(run_two_tests):
    """A failed down does not hide the error of a later step."""

    def processes_raise(environment):
        environment._cleanup_processes = MagicMock(
            side_effect=RuntimeError("process kept\nmore")
        )

    manager, _environment = run_two_tests(
        Docker(down=docker_error("down failed")), processes_raise
    )

    (failure,) = manager.failed_teardowns()
    assert failure["error"] == "down failed; process kept"


def test_the_removal_before_a_launch_is_the_command_the_report_gives(tmp_path):
    """Both take the same project down with the same arguments, in two steps."""
    docker = MagicMock()
    docker.execute_docker_command.side_effect = [answered(1), answered()]
    manager = compose_environment(tmp_path, docker).lifecycle_manager

    manager._pre_launch_cleanup()

    steps = []
    for call in docker.execute_docker_command.call_args_list:
        given = call.kwargs["env"]
        names = ["COMPOSE_PROJECT_NAME"] + ["COMPOSE_FILE"] * len(steps)
        variables = [f"{name}={given[name]}" for name in names]
        steps.append(["env", *variables, "docker", *call.kwargs["docker_args"]])
    assert " || ".join(map(shlex.join, steps)) == manager.removal_command()


def ports_stay_in_use(environment):
    """Make every port check of the wait find a port in use."""
    environment.lifecycle_manager.port_manager = SimpleNamespace(
        verify_ports_released=lambda _services: False
    )


@pytest.mark.parametrize("case", ["clean", "kill", "ports", "kind"])
def test_a_teardown_that_left_no_container_is_not_named(run_two_tests, sweep, case):
    """Nothing is said of a clean teardown, nor of these lesser failures."""
    if case == "kind":
        sweep.return_value = RemovedResourceCounts(failed_kinds=["images"])

    manager, environment = run_two_tests(
        Docker(kill=docker_error("no container") if case == "kill" else None),
        ports_stay_in_use if case == "ports" else (lambda env: None),
    )

    assert environment.teardown_complete is True
    assert (manager.passed_test_count, manager.failed_test_count) == (2, 0)
    markdown, summary = reports_of(manager)
    assert summary["teardown_failures"] == []
    assert HEADING not in markdown


def test_the_next_teardown_starts_without_the_last_ones_error(tmp_path, clock, sweep):
    """The manager's error is the last teardown's, not an earlier one's."""
    docker = Docker(down=docker_error("down failed"))
    manager = compose_environment(tmp_path, docker).lifecycle_manager
    with pytest.raises(DockerComposeException):
        manager.teardown_services()
    assert manager.teardown_error == "down failed"

    docker.answers["down"] = None
    manager.teardown_services()

    assert manager.teardown_error is None


class Case(EnvironmentManagementMixin):
    """A test case that is only its environments."""

    def __init__(self, *environments):
        self.logger = MagicMock()
        self.environment_plugin_manager = list(environments)
        self.execution_environment_plugins = []
        self.emitter_registry = None
        self.test_name = "0_first"
        self.test_config = SimpleNamespace(name="first")
        self.service_managers = []
        self.teardown_services = MagicMock()


def container_environment(**attributes):
    """Return a stand-in environment whose teardown can raise."""
    return SimpleNamespace(teardown_environment=MagicMock(), **attributes)


@pytest.mark.parametrize(
    "environment_class, kind, name",
    [
        (ShadowNsEnvironment, "shadow_ns", "shadow_ns"),
        (
            LocalhostSingleContainerEnvironment,
            "localhost_single_container",
            "localhost_first",
        ),
    ],
    ids=["shadow", "localhost"],
)
def test_a_single_container_environment_is_removed_by_its_name(
    tmp_path, environment_class, kind, name
):
    """The name is the class's own; only the error's first line is kept."""
    environment = environment_class(
        MagicMock(), str(tmp_path), "network_environment", kind, MagicMock()
    )
    environment.initialize(
        SimpleNamespace(name="first"), tmp_path, MagicMock(), MagicMock()
    )
    environment._teardown_environment = MagicMock(
        side_effect=RuntimeError("no disk\nmore")
    )
    case = Case(environment)

    case.teardown_environment()

    assert case.teardown_failures == [
        {
            "environment": environment_class.__name__,
            "error": "no disk",
            "command": f"docker rm -f {name}",
        }
    ]


def test_a_containers_name_is_quoted_for_the_shell():
    """The command can be pasted as it stands."""
    environment = container_environment(docker_name="one container")
    environment.teardown_environment.side_effect = RuntimeError("no disk")
    case = Case(environment)

    case.teardown_environment()

    (record,) = case.teardown_failures
    assert record["command"] == "docker rm -f 'one container'"


@pytest.mark.parametrize("text", ["", "\n"])
def test_an_environment_without_a_container_has_no_command(text):
    """An execution environment's error is told, by its class without a text."""
    quiet, broken = container_environment(), container_environment()
    broken.teardown_environment.side_effect = RuntimeError(text)
    case = Case(quiet, broken)

    case.teardown_environment()

    assert case.teardown_failures == [
        {"environment": "SimpleNamespace", "error": "RuntimeError", "command": None}
    ]


class Unprintable(RuntimeError):
    """An error whose text cannot be made."""

    def __str__(self):
        """Raise instead of giving a text."""
        raise ValueError("no text")


def refuses():
    """Stand in for a removal command that cannot be made."""
    raise RuntimeError("no command")


@pytest.mark.parametrize(
    "attributes, raised, error",
    [
        ({}, Unprintable(), "Unprintable"),
        ({"lifecycle_manager": SimpleNamespace()}, RuntimeError("x"), "x"),
        (
            {"lifecycle_manager": SimpleNamespace(removal_command=refuses)},
            RuntimeError("x"),
            "x",
        ),
        (
            {"lifecycle_manager": SimpleNamespace(), "teardown_complete": False},
            None,
            "not completed",
        ),
        (
            {"teardown_error": "x", "teardown_complete": False},
            RuntimeError("x"),
            "x",
        ),
    ],
    ids=["unprintable", "no-command", "command-raises", "incomplete", "met-twice"],
)
def test_a_failure_that_is_hard_to_record_stops_nothing(attributes, raised, error):
    """The next environment and the services are torn down whatever failed."""
    broken = container_environment(**attributes)
    broken.teardown_environment.side_effect = raised
    second = container_environment()
    case = Case(broken, second)

    case.teardown_environment()

    second.teardown_environment.assert_called_once()
    case.teardown_services.assert_called_once()
    assert case.teardown_failures == [
        {"environment": "SimpleNamespace", "error": error, "command": None}
    ]
    logged = [call.args[0] for call in case.logger.error.call_args_list]
    assert logged == (
        ["Failed to tear down test environment via '%s': %s"] if raised else []
    )


def test_an_environment_that_cannot_be_read_is_still_named():
    """An attribute that raises when read stops nothing and hides no error."""

    class Closed:
        """An environment whose lifecycle manager cannot be read."""

        teardown_environment = MagicMock(side_effect=RuntimeError("disk full"))

        @property
        def lifecycle_manager(self):
            raise RuntimeError("closed")

    second = container_environment()
    case = Case(Closed(), second)

    case.teardown_environment()

    second.teardown_environment.assert_called_once()
    case.teardown_services.assert_called_once()
    Closed.teardown_environment.assert_called_once()
    assert case.teardown_failures == [
        {"environment": "Closed", "error": "disk full", "command": None}
    ]


def test_two_environments_with_one_error_are_two_records():
    """Each environment has its own record, even for the same text."""
    first, second = container_environment(), container_environment()
    for environment in (first, second):
        environment.teardown_environment.side_effect = RuntimeError("no disk")
    case = Case(first, second)

    case.teardown_environment()

    assert [record["error"] for record in case.teardown_failures] == ["no disk"] * 2


@pytest.mark.parametrize(
    "later, errors",
    [
        (RuntimeError("no disk"), ["no disk", "other"]),
        (RuntimeError("no memory"), ["no memory", "other"]),
        (None, ["other"]),
    ],
    ids=["same", "another", "none"],
)
def test_a_records_error_is_its_environments_last(later, errors):
    """A teardown called again replaces that environment's record, or ends it."""
    environment, other = container_environment(), container_environment()
    environment.teardown_environment.side_effect = [RuntimeError("no disk"), later]
    other.teardown_environment.side_effect = RuntimeError("other")
    case = Case(environment, other)
    # Only a teardown that an interrupt cut starts over
    case.teardown_services.side_effect = [KeyboardInterrupt, None]

    with pytest.raises(KeyboardInterrupt):
        case.teardown_environment()
    case.teardown_environment()

    assert environment.teardown_environment.call_count == 2
    assert [record["error"] for record in case.teardown_failures] == errors


@pytest.mark.parametrize(
    "later, errors",
    [
        ("the registration raises", ["[Errno 13] Permission denied: '/run/link'"]),
        ("the Compose file is gone", []),
    ],
)
def test_a_later_call_that_runs_no_down_names_no_earlier_down(
    tmp_path, clock, sweep, later, errors
):
    """The lifecycle manager's error goes even when its teardown is not reached."""
    docker = Docker(down=docker_error("down failed"))
    environment = compose_environment(tmp_path, docker)
    environment._cleanup_processes = MagicMock(
        side_effect=[RuntimeError("process kept"), None]
    )
    case = Case(environment)
    case.teardown_services.side_effect = [KeyboardInterrupt, None]
    with pytest.raises(KeyboardInterrupt):
        case.teardown_environment()
    (record,) = case.teardown_failures
    assert record["error"] == "down failed; process kept"

    if later == "the registration raises":
        registration_raises(environment)
    else:
        Path(environment.rendered_services_network_config_file_path).unlink()
    case.teardown_environment()

    assert environment.teardown_complete is (errors == [])
    assert [record["error"] for record in case.teardown_failures] == errors


@pytest.mark.parametrize(
    "fails", ["services", "teardown_completed", "destroyed"], ids=str
)
def test_an_error_after_the_environments_ends_the_teardown(fails):
    """One error event tells it; the next call neither tears down nor stops."""
    environment, strace = container_environment(), container_environment()
    case = Case(environment, strace)
    case.execution_environment_plugins = [strace]
    emitter = MagicMock()
    case.emitter_registry = SimpleNamespace(environment_emitter=emitter)
    broken = {
        "services": case.teardown_services,
        "teardown_completed": emitter.emit_environment_teardown_completed,
        "destroyed": emitter.emit_environment_destroyed,
    }[fails]
    broken.side_effect = RuntimeError("broken")

    case.teardown_environment()
    case.teardown_environment()

    assert environment.teardown_environment.call_count == 1
    assert strace.teardown_environment.call_count == 1
    assert case.teardown_services.call_count == 1
    assert case.environment_plugin_manager == []
    assert case.execution_environment_plugins == []
    assert case.teardown_failures == []
    (told,) = emitter.emit_environment_error.call_args_list
    assert told.kwargs["error_message"] == "broken"
    if fails == "services":
        emitter.emit_environment_teardown_completed.assert_not_called()
        emitter.emit_environment_destroyed.assert_not_called()


FAILURES = [
    {
        "test": "a",
        "folder": "0_a",
        "environment": "ShadowNsEnvironment",
        "error": "boom",
        "command": "docker rm -f a",
    },
    {
        "test": "b",
        "folder": "1_b",
        "environment": "StraceEnvironment",
        "error": "bang",
        "command": None,
    },
]


@pytest.mark.parametrize("services", [False, True], ids=["alone", "before-services"])
@pytest.mark.parametrize("with_jinja", [True, False], ids=["jinja", "basic"])
def test_both_markdown_writers_give_the_same_section(tmp_path, with_jinja, services):
    """The section is the same text, and one blank line, with and without Jinja2."""
    reporter = ExperimentReporter(tmp_path, "run", teardown_failures=FAILURES)
    if not with_jinja:
        reporter.jinja_env = None
    summary = reporter.status_collector.collect_experiment_summary()
    summary.services = (
        [ServiceHealthSummary("server", "iut", "healthy", test_name="a")]
        if services
        else []
    )

    with patch.object(
        reporter.status_collector, "collect_experiment_summary", return_value=summary
    ):
        assert reporter.generate_reports() == {"json": True, "markdown": True}

    markdown = (tmp_path / "EXPERIMENT_REPORT.md").read_text(encoding="utf-8")
    before, section = markdown.split(HEADING, 1)
    assert before.endswith("\n\n")
    following = "Service Health Summary" if services else "Fast-Fail Analysis"
    assert section[: section.index("## ")] == (
        "\n\n"
        "- **a** (`0_a`, ShadowNsEnvironment): boom\n"
        "  - Remove what is left with: `docker rm -f a`\n"
        "- **b** (`1_b`, StraceEnvironment): bang\n\n"
    )
    assert section[section.index("## ") :].startswith(f"## {following}\n")
