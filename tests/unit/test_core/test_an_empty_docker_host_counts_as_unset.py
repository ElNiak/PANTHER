"""An empty DOCKER_HOST counts as unset, down to the default Docker socket.

A Docker builder that finds no DOCKER_HOST asks ``docker context inspect`` for
the server, and takes the default socket when that names none. An empty
DOCKER_HOST ends the same way: the variable holds the default socket afterwards,
for the docker commands PANTHER starts too, and also after a run whose
configuration named another server. A value of only blanks, and one that is set
while the context is asked, are kept.

No case reaches a Docker server or runs a docker command: ``subprocess.run`` and
``docker.from_env`` are stand-ins, and the second notes the DOCKER_HOST it was
called with.
"""

import json
import os
import subprocess
from unittest.mock import MagicMock, patch

import docker
import pytest

import panther.core.docker_builder.utils.context_helper as context_helper
from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder.docker_builder import DockerBuilder

DEFAULT = "unix:///var/run/docker.sock"
NAMED = "unix:///named-panther-test.sock"
#: What the notes hold for each ``docker context inspect``.
ASKED = "docker context inspect"

NO_HOST = json.dumps({"Endpoints": {"docker": {"Host": ""}}})
INSPECT = ["docker", "context", "inspect"]
#: The ways ``docker context inspect`` names no server: what it raises or prints.
NO_ANSWERS = [
    pytest.param(subprocess.CalledProcessError(1, INSPECT), id="fails"),
    pytest.param(FileNotFoundError("docker"), id="no-docker-command"),
    pytest.param(subprocess.TimeoutExpired(INSPECT, 10), id="times-out"),
    pytest.param(NO_HOST, id="names-no-host"),
    pytest.param("not JSON", id="unreadable"),
]

#: Runs a case with an empty DOCKER_HOST and with none, which must end alike.
empty_or_unset = pytest.mark.parametrize("found", ["", None], ids=["empty", "unset"])


@pytest.fixture
def notes(monkeypatch):
    """List each contact's DOCKER_HOST.

    ``start_with`` adds each question to the docker context, and is what keeps a
    case from running the real docker command.
    """
    seen = []

    def contact():
        seen.append(os.environ.get("DOCKER_HOST"))
        return MagicMock(name="docker client")

    monkeypatch.setattr(docker, "from_env", contact)
    DockerBuilder.reset_singleton()
    yield seen
    DockerBuilder.reset_singleton()


@pytest.fixture
def start_with(notes, monkeypatch):
    """Return a function that sets DOCKER_HOST and what the docker context says.

    Its ``meanwhile`` is what DOCKER_HOST is set to while the context is asked.
    """

    def start(found, answer, meanwhile=None):
        def command(cmd, *args, **kwargs):
            if cmd[:3] != INSPECT:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not run")
            notes.append(ASKED)
            if meanwhile is not None:
                os.environ["DOCKER_HOST"] = meanwhile
            if isinstance(answer, Exception):
                raise answer
            return subprocess.CompletedProcess(cmd, 0, stdout=answer, stderr="")

        # Set first, so that the undo also puts back a variable that was not set
        monkeypatch.setenv("DOCKER_HOST", found or "")
        if found is None:
            monkeypatch.delenv("DOCKER_HOST")
        monkeypatch.setattr(subprocess, "run", command)

    return start


def settings(**docker_keys):
    """Return a global configuration whose docker section sets the given keys."""
    keys = {"force_build_docker_image": False, "target_platform": "linux/amd64"}
    return GlobalConfig(docker={**keys, **docker_keys})


@pytest.mark.parametrize("answer", NO_ANSWERS)
@empty_or_unset
def test_the_default_socket_is_used_when_the_context_names_no_server(
    notes, start_with, found, answer
):
    """The client is made with DOCKER_HOST on it, and the variable keeps it."""
    start_with(found, answer)

    DockerBuilder.get_instance(global_config=settings())

    assert notes == [ASKED, DEFAULT]
    assert os.environ["DOCKER_HOST"] == DEFAULT


def test_a_docker_host_of_only_blanks_stays_as_it_is(notes, start_with):
    """It counts as set: the docker context is not asked, and nothing is written."""
    start_with(" ", NO_HOST)

    DockerBuilder.get_instance(global_config=settings())

    assert notes == [" "]
    assert os.environ["DOCKER_HOST"] == " "


def test_a_docker_host_set_while_the_context_is_asked_is_kept(notes, start_with):
    """Another thread may set it during the seconds that the question can take."""
    start_with("", subprocess.CalledProcessError(1, INSPECT), meanwhile=NAMED)

    DockerBuilder.get_instance(global_config=settings())

    assert notes == [ASKED, NAMED]
    assert os.environ["DOCKER_HOST"] == NAMED


def test_the_timeout_warning_names_the_socket_docker_host_then_holds(start_with):
    """The WARNING promises the default socket, and DOCKER_HOST is that socket."""
    start_with("", subprocess.TimeoutExpired(INSPECT, 10))

    with patch.object(context_helper.logger, "warning") as warning:
        DockerBuilder.get_instance(global_config=settings())

    [told] = [call.args[0] % call.args[1:] for call in warning.call_args_list]
    assert told.endswith(f"using the default Docker socket {os.environ['DOCKER_HOST']}")


@pytest.mark.parametrize("answer", NO_ANSWERS)
@empty_or_unset
def test_the_default_socket_follows_a_first_run_that_named_another_server(
    notes, start_with, found, answer
):
    """What was found before that run is not what the next run is left with."""
    start_with(found, answer)
    builder = DockerBuilder.get_instance(
        global_config=settings(docker_host_override=NAMED)
    )

    builder.follow_docker_host(settings())

    assert notes == [NAMED, ASKED, DEFAULT]
    assert os.environ["DOCKER_HOST"] == DEFAULT


@pytest.mark.parametrize("answer", NO_ANSWERS)
@empty_or_unset
def test_the_default_socket_comes_back_after_a_run_that_named_another_server(
    notes, start_with, found, answer
):
    """It was chosen before that run, so the docker context is not asked again."""
    start_with(found, answer)
    builder = DockerBuilder.get_instance(global_config=settings())

    builder.follow_docker_host(settings(docker_host_override=NAMED))
    builder.follow_docker_host(settings())

    assert notes == [ASKED, DEFAULT, NAMED, DEFAULT]
    assert os.environ["DOCKER_HOST"] == DEFAULT
