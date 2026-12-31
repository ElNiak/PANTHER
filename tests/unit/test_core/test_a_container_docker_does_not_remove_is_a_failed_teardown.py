"""A container that Docker does not remove is told as a failed teardown.

Localhost and Shadow run one container and remove it when the test ends. When
Docker refuses to remove it, or gives no answer in time, the container is still
there with its name and its ports: the teardown is then told as failed, once, with
Docker's words, and the test's verdict stays. A container that is gone, whichever
command said so, is no failure.

The environments, the event manager, the test cases and the reports are the real
ones. docker is a program on PATH that answers as a test tells it to.
"""

import json
import logging
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.experiment import ExperimentConfig
from panther.core.events.environment.emitter import EnvironmentEventEmitter
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.test_case_impl import TestCase
from panther.plugins.environments.network_environment.localhost_single_container.localhost_single_container import (  # noqa: E501
    LocalhostSingleContainerEnvironment,
)
from panther.plugins.environments.network_environment.mixins import ErrorHandlerMixin
from panther.plugins.environments.network_environment.shadow_ns.shadow_ns import (
    ShadowNsEnvironment,
)

ENVIRONMENTS = {
    "localhost_single_container": (
        LocalhostSingleContainerEnvironment,
        "localhost_first",
    ),
    "shadow_ns": (ShadowNsEnvironment, "shadow_ns"),
}
FAILED = "environment.teardown_failed"
ENDS = ("environment.teardown_completed", "environment.destroyed")
#: The three commands of the clean-up, in their order
COMMANDS = ["stop", "rm", "rmi"]
#: What every command answers when there is no container of that name
GONE = "Error response from daemon: No such container: it"
DOWN = "Cannot connect to the Docker daemon at unix:///var/run/docker.sock."
BUSY = "Error response from daemon: driver failed to remove root filesystem"
#: Each docker command is written down, then answers as its own file says
PROGRAM = """#!/bin/sh
echo "$@" >> "{folder}/calls"
[ -f "{folder}/$1.answer" ] && . "{folder}/$1.answer"
exit 0
"""


class Docker:
    """The docker program on PATH, and what it was asked."""

    def __init__(self, folder):
        """Write a program that answers every command with success."""
        self.folder = folder
        self.hanging = set()
        program = folder / "docker"
        program.write_text(PROGRAM.format(folder=folder))
        program.chmod(0o755)

    def refuses(self, verb, words, code=1):
        """Make a command end with these words on stderr and this exit code."""
        (self.folder / f"{verb}.words").write_text(f"{words}\n")
        (self.folder / f"{verb}.answer").write_text(
            f'cat "{self.folder}/{verb}.words" >&2\nexit {code}\n'
        )

    def hangs(self, verb):
        """Make a command give no answer."""
        self.hanging.add(verb)
        (self.folder / f"{verb}.answer").write_text("exec sleep 600\n")

    def behaves(self, verb, how):
        """Make a command hang for None, else refuse with the words given."""
        if how is None:
            self.hangs(verb)
        else:
            self.refuses(verb, how)

    def cleanups(self):
        """Return the clean-up's commands that were run, in order."""
        lines = (self.folder / "calls").read_text().splitlines()
        return [words for words in map(str.split, lines) if words[0] in COMMANDS]


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """Put a docker program first on PATH."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return Docker(folder)


def environment_of(kind, output_dir, events, docker):
    """Return an environment whose test ended, and the lines it logs.

    A command that is to hang is given one second instead of its own limit; every
    other keeps it, so a slow machine changes no answer.
    """
    environment_class, _name = ENVIRONMENTS[kind]
    environment = environment_class(
        MagicMock(), str(output_dir), "network_environment", kind, events
    )
    environment.initialize(
        SimpleNamespace(name="first"), output_dir, events, MagicMock()
    )
    environment.services_managers = []
    # What comes before the container's removal is not looked at here
    environment._perform_final_output_registration = MagicMock()
    environment._collect_shadow_results = MagicMock()
    execute = environment.execute_command

    def execute_command(command, **options):
        if command[1] in docker.hanging:
            options["timeout"] = 1
        return execute(command, **options)

    environment.execute_command = execute_command
    lines = []
    logger = logging.Logger("environment", logging.DEBUG)
    handler = logging.Handler()
    handler.emit = lambda record: lines.append((record.levelname, record.getMessage()))
    logger.addHandler(handler)
    environment._logger = logger
    assert environment.logger is logger
    return environment, lines


class Heard:
    """Record the environment events that the event manager delivers."""

    def __init__(self):
        """Start with no event."""
        self.events = []

    def on_event(self, event):
        """Keep an environment's event."""
        if event.get_type().startswith("environment."):
            self.events.append(event)

    def of(self, *types):
        """Return the events of these types, in order."""
        return [event for event in self.events if event.get_type() in types]


class Case(EnvironmentManagementMixin):
    """A test case that is only its environment."""

    def __init__(self, events, environment):
        """Send events through the event manager."""
        self.logger = MagicMock()
        self.environment_plugin_manager = [environment]
        self.execution_environment_plugins = []
        self.emitter_registry = SimpleNamespace(
            environment_emitter=EnvironmentEventEmitter(events)
        )
        self.test_name = "0_first"
        self.test_config = SimpleNamespace(name="first")
        self.teardown_services = MagicMock()


@pytest.fixture(params=list(ENVIRONMENTS))
def torn_down(request, tmp_path, docker, real_experiment_manager):
    """Tear an environment down as a test case does.

    Yields:
        A function to a namespace of the environment, its test case, the events
        heard and the lines the environment logged.
    """
    events = real_experiment_manager.event_manager
    heard = Heard()
    events.register_observer(heard)

    def tear_down():
        out = tmp_path / "out"
        out.mkdir()
        environment, lines = environment_of(request.param, out, events, docker)
        case = Case(events, environment)
        case.teardown_environment()
        return SimpleNamespace(
            environment=environment,
            name=ENVIRONMENTS[request.param][1],
            case=case,
            heard=heard,
            lines=lines,
        )

    yield tear_down
    real_experiment_manager.cleanup()


def warnings_of(lines):
    """Return the texts of the WARNING lines."""
    return [text for level, text in lines if level == "WARNING" and "docker" in text]


def asked_for(name):
    """Return the three commands that remove one container and its image."""
    return [
        ["stop", name],
        ["rm", "--force", name],
        ["rmi", "--force", f"{name}:latest"],
    ]


NO_ANSWER = "no answer within 1 s"


@pytest.mark.parametrize(
    "stop, rm, said",
    [
        (DOWN, DOWN, DOWN),
        ("", BUSY, BUSY),
        ("", "", "exit status 1"),
        ("", f"WARNING: old client\n{BUSY}\nmore", BUSY),
        (GONE, DOWN, DOWN),
        ("", None, NO_ANSWER),
        (None, None, NO_ANSWER),
    ],
    ids=["down", "refused", "silent", "warns", "gone-then-down", "slow", "both-slow"],
)
def test_a_container_that_stays_is_a_failed_teardown(torn_down, docker, stop, rm, said):
    """One event tells it with Docker's words, and none says that it is gone."""
    if stop != "":
        docker.behaves("stop", stop)
    docker.behaves("rm", rm)

    ended = torn_down()

    error = f"docker did not remove the container '{ended.name}': {said}"
    (failed,) = ended.heard.of(FAILED)
    assert failed.error_message == error
    assert failed.error_details == {"partial_cleanup": False}
    assert ended.heard.of(*ENDS) == []
    assert ended.case.teardown_failures == [
        {
            "environment": type(ended.environment).__name__,
            "error": error,
            "command": f"docker rm -f {ended.name}",
        }
    ]
    assert warnings_of(ended.lines)[-1] == error
    # The rest of the teardown was done, and the image was tried
    assert ended.environment.teardown_complete is True
    assert docker.cleanups() == asked_for(ended.name)
    # It is told at WARNING, not at ERROR
    assert not [
        text for level, text in ended.lines if level == "ERROR" and said in text
    ]


@pytest.mark.parametrize(
    "stop, said", [(DOWN, DOWN), (None, NO_ANSWER)], ids=["refused", "slow"]
)
def test_a_refused_stop_before_a_removal_that_works_is_only_a_warning(
    torn_down, docker, stop, said
):
    """The container is gone, so the teardown is told as completed."""
    docker.behaves("stop", stop)

    ended = torn_down()

    assert warnings_of(ended.lines) == [
        f"docker did not stop the container '{ended.name}': {said}"
    ]
    assert_told_as_completed(ended)
    assert docker.cleanups() == asked_for(ended.name)


def assert_told_as_completed(ended):
    """Check that a teardown is told as completed, and as nothing else."""
    assert ended.heard.of(FAILED) == []
    assert [event.get_type() for event in ended.heard.of(*ENDS)] == [
        ENDS[0],
        ENDS[0],
        ENDS[1],
    ]
    assert ended.case.teardown_failures == []
    assert ended.environment.teardown_error is None


@pytest.mark.parametrize(
    "refused",
    [
        {},
        {"stop": GONE, "rm": GONE},
        {"stop": "Error: No such container: it", "rm": "no such container"},
        {"rm": GONE},
        {"stop": GONE},
        {"rmi": "Error response from daemon: conflict: image is being used"},
        {"rmi": None},
    ],
    ids=[
        "works",
        "gone",
        "other-words",
        "gone-after-stop",
        "forced",
        "image",
        "image-slow",
    ],
)
def test_a_container_that_is_gone_is_no_failure(torn_down, docker, refused):
    """A teardown that works, or has nothing to remove, warns of nothing."""
    for verb, how in refused.items():
        docker.behaves(verb, how)

    ended = torn_down()

    assert warnings_of(ended.lines) == []
    assert_told_as_completed(ended)
    assert docker.cleanups() == asked_for(ended.name)


def test_what_docker_says_is_told_without_a_secret(torn_down, docker):
    """The warning, the event and the record go through one mask."""
    secret = "hunter2hunter2"
    words = f"refused: -e DB_PASSWORD={secret} server"
    docker.refuses("stop", words)
    docker.refuses("rm", words)

    ended = torn_down()

    assert len(ended.heard.of(FAILED)) == 1
    told = [
        *ended.lines,
        ended.environment.teardown_error,
        ended.case.teardown_failures,
        [event.data for event in ended.heard.events],
    ]
    text = json.dumps(told, default=str)
    assert "refused: -e DB_PASSWORD=" in text
    assert secret not in text


def test_a_docker_that_cannot_be_run_is_a_failed_teardown(
    torn_down, tmp_path, monkeypatch
):
    """Nothing says that the container is gone, and the reason is given."""
    monkeypatch.setenv("PATH", str(tmp_path / "no programs"))

    ended = torn_down()

    (failed,) = ended.heard.of(FAILED)
    assert "No such file or directory" in failed.error_message
    assert ended.heard.of(*ENDS) == []


class Handler(ErrorHandlerMixin):
    """An environment that is only its clean-up."""

    def __init__(self):
        """Have a logger, and run commands without the executor's mixin."""
        self.logger = MagicMock()


def kept_error(handler):
    """Return the error the clean-up kept, None when it kept none."""
    return getattr(getattr(handler, "lifecycle_manager", None), "teardown_error", None)


def test_a_later_clean_up_that_works_keeps_no_earlier_error(docker):
    """The error kept is the last clean-up's."""
    handler = Handler()
    docker.refuses("rm", BUSY)
    handler.safe_docker_cleanup("one")
    assert kept_error(handler) == f"docker did not remove the container 'one': {BUSY}"

    docker.refuses("rm", GONE)
    handler.safe_docker_cleanup("one")

    assert kept_error(handler) is None


def test_an_error_joins_that_of_an_environments_own_manager(docker):
    """A manager that is there already is kept, with what it knew."""
    handler = Handler()
    manager = SimpleNamespace(teardown_error="down failed")
    handler.lifecycle_manager = manager
    docker.refuses("rm", BUSY)

    handler.safe_docker_cleanup("one")

    assert handler.lifecycle_manager is manager
    assert manager.teardown_error == (
        f"down failed; docker did not remove the container 'one': {BUSY}"
    )


@pytest.mark.parametrize("name", [None, ""])
def test_an_environment_that_named_no_container_has_none_to_remove(docker, name):
    """An environment torn down before it was initialized has no failure."""
    handler = Handler()

    handler.safe_docker_cleanup(name)

    assert kept_error(handler) is None
    handler.logger.warning.assert_not_called()


@pytest.mark.parametrize("own", [True, False], ids=["executor", "no-executor"])
def test_each_command_has_thirty_seconds(monkeypatch, own):
    """The limit is told when it is met, and the next command is still tried."""
    given = []

    def never_answers(command, **options):
        given.append((command[1], options["timeout"]))
        raise subprocess.TimeoutExpired(command, options["timeout"])

    handler = Handler()
    if own:
        handler.execute_command = never_answers
    else:
        monkeypatch.setattr(subprocess, "run", never_answers)

    handler.safe_docker_cleanup("one")

    assert given == [(verb, 30) for verb in COMMANDS]
    assert kept_error(handler) == (
        "docker did not remove the container 'one': no answer within 30 s"
    )


def test_a_docker_that_says_nothing_is_told_by_its_own_exit_status(docker):
    """The status is the command's, whatever it is."""
    handler = Handler()
    docker.refuses("rm", "", code=125)

    handler.safe_docker_cleanup("one")

    assert kept_error(handler) == (
        "docker did not remove the container 'one': exit status 125"
    )


def test_a_secret_over_two_lines_is_hidden_before_the_text_is_cut_to_one(docker):
    """What follows such a value in a shell's trace shows that it was read whole."""
    handler = Handler()
    docker.refuses("rm", "+ docker -e DB_PASSWORD='hunter2\nhunter3' rm one\nno")

    handler.safe_docker_cleanup("one")

    error = kept_error(handler)
    assert error.startswith(
        "docker did not remove the container 'one': + docker -e DB_PASSWORD=<"
    )
    assert error.endswith("> rm one")
    assert "hunter" not in error


def test_an_error_that_stops_docker_is_told_without_a_secret():
    """The text of an exception goes through the mask as docker's words do."""
    handler = Handler()
    handler.execute_command = MagicMock(
        side_effect=OSError("cannot run: -e DB_PASSWORD=hunter2hunter2 docker")
    )

    handler.safe_docker_cleanup("one")

    assert "cannot run: -e DB_PASSWORD=<" in kept_error(handler)
    assert "hunter2" not in str(handler.logger.mock_calls) + kept_error(handler)


def test_the_command_that_removes_the_container_quotes_its_name(docker):
    """The command can be pasted as it stands."""
    handler = Handler()
    docker.refuses("rm", BUSY)

    handler.safe_docker_cleanup("one container")

    command = handler.lifecycle_manager.removal_command()
    assert command == "docker rm -f 'one container'"


def test_the_test_passes_and_the_reports_name_the_container(
    real_experiment_manager, minimal_test_config, docker
):
    """A failed removal changes no verdict; the report says how to remove it."""
    manager = real_experiment_manager
    docker.refuses("rm", BUSY)
    phases = (
        "setup_services",
        "prepare_services",
        "setup_environment",
        "deploy_services",
        "execute_steps",
        "validate_assertions",
        "_run_tester_analysis",
    )
    patchers = [patch.object(TestCase, phase, return_value=True) for phase in phases]
    for patcher in patchers:
        patcher.start()
    try:
        with patch.object(
            manager.plugin_manager,
            "validate_experiment_plugins",
            return_value=(True, []),
        ):
            manager.initialize_experiments(
                ExperimentConfig(tests=[minimal_test_config])
            )
        manager.dry_run = False
        case = manager.test_cases[0]
        environment, _lines = environment_of(
            "localhost_single_container",
            Path(case.test_experiment_dir),
            manager.event_manager,
            docker,
        )
        case.environment_plugin_manager = [environment]
        assert manager.run_tests() is True
        manager.cleanup()
    finally:
        for patcher in patchers:
            patcher.stop()

    assert (manager.passed_test_count, manager.failed_test_count) == (1, 0)
    report = (manager.experiment_dir / "EXPERIMENT_REPORT.md").read_text("utf-8")
    assert f"docker did not remove the container 'localhost_first': {BUSY}" in report
    assert "Remove what is left with: `docker rm -f localhost_first`" in report
