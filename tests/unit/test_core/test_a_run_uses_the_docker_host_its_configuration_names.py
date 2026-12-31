"""A run uses the Docker server its configuration names, and the next run its own.

``docker.docker_host_override`` names the server. PANTHER connects to Docker
before it reads a configuration, so the loaded one moves the connection: the
builder closes its client and connects again, with DOCKER_HOST set to that
server for the docker commands PANTHER starts. A later run whose configuration
names none goes back to the server used before: the DOCKER_HOST set then, or
the docker context's. A server that does not answer is not replaced by another
one, and the message names the key. The next run tries it once more, the usual
server too: the web app connects at its start, which may be before Docker runs.

No case reaches a Docker server. Where a server has to answer,
``docker.from_env`` is a stand-in that notes the DOCKER_HOST it was called
with; elsewhere the sockets do not exist. The cases that load a configuration
as a run does start a child Python, so the singletons and the logging they set
up stay in it, with a ``docker`` command that only fails first on its PATH.
"""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import docker
import pytest
import requests

import panther
from panther.config import ConfigurationManager
from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder.caching.docker_image_cache import DockerImageCache
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.plugins.plugin_manager import PluginManager

USUAL = "unix:///usual-panther-test.sock"
NAMED = "unix:///named-panther-test.sock"
#: What the stand-in ``docker context inspect`` answers.
CONTEXT = "unix:///context-panther-test.sock"
#: The stand-in server that does not answer.
DEAD = "unix:///dead-panther-test.sock"
#: The stand-in server that answers, then breaks the connection off.
BROKEN = "unix:///broken-panther-test.sock"
#: The stand-in server whose contact ends in an error of no Docker or OS kind.
ODD = "ssh://odd-panther-test"
#: An address the Docker SDK refuses with a ValueError.
IMPOSSIBLE = "tcp://127.0.0.1:99999"

KEY = "docker.docker_host_override"
#: How a failed contact with the usual server ends.
USUAL_FAILURE = "check your DOCKER_HOST"

CONFIG = """logging:
  level: INFO
paths:
  output_dir: "{output}"
docker:
  force_build_docker_image: false
{docker}
tests:
  - name: one
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
"""

# Each argument is the configuration of one run; all runs share the process.
RUNS_CHILD = """
import json
import os
import sys
from unittest import mock

import docker
from docker.errors import DockerException

contacts = []
clients = []


def contact():
    host = os.environ.get("DOCKER_HOST")
    contacts.append(host)
    if "dead" in host:
        raise DockerException("no answer")
    client = mock.MagicMock()
    client.host = host
    clients.append(client)
    return client


docker.from_env = contact

import panther
from panther.config import ConfigurationManager
from panther.core.docker_builder import DockerBuilder
from panther.core.experiment_manager import ExperimentManager

runs = []
for path in sys.argv[1:]:
    contacts.clear()
    global_config, _ = ConfigurationManager().load_full_config(path)
    run = ExperimentManager(global_config, experiment_name=f"run{len(runs)}")
    client = run.plugin_manager.docker_builder.client
    runs.append(
        {
            "contacts": list(contacts),
            "docker_host": os.environ["DOCKER_HOST"],
            "client": None if client is None else client.host,
            "open": [each.host for each in clients if not each.close.called],
            "tag_is_fresh": DockerBuilder.was_built_this_session("image:tag"),
        }
    )
    DockerBuilder.mark_session_built("image:tag")
    run.cleanup()
print("RESULT " + json.dumps({"panther": panther.__file__, "runs": runs}))
"""

# What the installed ``panther`` script does.
RUN_COMMAND = "import sys; from panther.cli.core.main import main; sys.exit(main())"

# The same, up to where the configuration's own loader would start. The first
# argument is the configuration, and the output tells how often the loader was
# asked for, that file was opened, and any YAML was parsed.
RUN_COMMAND_WITH_NO_LOADER = """
import builtins
import sys
from unittest import mock

import yaml

from panther.cli.core.main import main

config = sys.argv.pop(1)
opened = []
real_open = open


def noting_open(file, *args, **kwargs):
    opened.append(file)
    return real_open(file, *args, **kwargs)


sys.argv[1:] = ["run", "-c", config]
stopped = mock.patch("panther.config.ConfigurationManager", side_effect=OSError("stop"))
parsing = mock.patch.object(yaml, "safe_load", wraps=yaml.safe_load)
with mock.patch.object(builtins, "open", noting_open), stopped as loader:
    with parsing as parsed:
        main()
print("RESULT", loader.call_count, opened.count(config), parsed.call_count)
"""


@pytest.fixture
def child(tmp_path):
    """Return a function that runs code in a child Python, away from Docker.

    The child has a HOME of its own, a DOCKER_HOST nothing listens on, a
    ``docker`` command that only fails, and this same PANTHER tree.
    """
    commands = tmp_path / "bin"
    commands.mkdir()
    fake_docker = commands / "docker"
    fake_docker.write_text("#!/bin/sh\nexit 1\n")
    fake_docker.chmod(0o755)
    (tmp_path / "home").mkdir()
    env = dict(os.environ)
    env["HOME"] = str(tmp_path / "home")
    env["PATH"] = f"{commands}{os.pathsep}{env['PATH']}"
    # The child must import this same PANTHER tree, not an editable install.
    env["PYTHONPATH"] = str(Path(panther.__file__).resolve().parents[1])

    def run(code, *arguments, docker_host=USUAL, **options):
        return subprocess.run(
            [sys.executable, "-c", code, *arguments],
            capture_output=True,
            text=True,
            env={**env, "DOCKER_HOST": docker_host},
            cwd=tmp_path,
            timeout=180,
            check=False,
            **options,
        )

    return run


@pytest.fixture
def write_config(tmp_path):
    """Return a function that writes a configuration with more docker keys."""

    def write(name, **docker_keys):
        lines = [f"  {key}: {value}" for key, value in docker_keys.items()]
        path = tmp_path / f"{name}.yaml"
        path.write_text(
            CONFIG.format(output=tmp_path / "outputs", docker="\n".join(lines))
        )
        return str(path)

    return write


@pytest.fixture
def run_each(child):
    """Return a function that makes one run per configuration, in one process."""

    def run(*configs):
        completed = child(RUNS_CHILD, *configs)
        output = completed.stdout + completed.stderr
        assert completed.returncode == 0, output[-4000:]
        (line,) = [
            out for out in completed.stdout.splitlines() if out.startswith("RESULT ")
        ]
        result = json.loads(line[len("RESULT ") :])
        assert Path(result["panther"]).resolve() == Path(panther.__file__).resolve()
        return result["runs"], output

    return run


def test_a_run_connects_to_the_server_its_configuration_names(run_each, write_config):
    """The loaded configuration moves the client and DOCKER_HOST, with no warning."""
    [run], output = run_each(write_config("named", docker_host_override=NAMED))

    assert run["contacts"] == [USUAL, NAMED]
    assert run["client"] == NAMED
    assert run["docker_host"] == NAMED
    assert run["open"] == [NAMED]
    assert "Unknown field" not in output


def test_a_later_run_without_the_key_goes_back_to_the_usual_server(
    run_each, write_config
):
    """Each change of server is one contact, and an image built before counts no more.

    A run on the server of the run before it makes no contact, and an image
    that run built is still fresh.
    """
    named = write_config("named", docker_host_override=NAMED)
    plain = write_config("plain")

    runs, _ = run_each(named, named, plain, plain)

    assert [run["contacts"] for run in runs] == [[USUAL, NAMED], [], [USUAL], []]
    assert [run["client"] for run in runs] == [NAMED, NAMED, USUAL, USUAL]
    assert [run["docker_host"] for run in runs] == [NAMED, NAMED, USUAL, USUAL]
    assert [run["open"] for run in runs] == [[NAMED], [NAMED], [USUAL], [USUAL]]
    assert [run["tag_is_fresh"] for run in runs] == [False, True, False, True]


def test_a_named_server_that_does_not_answer_is_tried_once_per_run(
    run_each, write_config
):
    """No other server takes its place, and a later run gets the usual one back."""
    dead = write_config("dead", docker_host_override=DEAD)

    runs, output = run_each(dead, dead, write_config("plain"))

    assert [run["contacts"] for run in runs] == [[USUAL, DEAD], [DEAD], [USUAL]]
    assert [run["client"] for run in runs] == [None, None, USUAL]
    assert [run["docker_host"] for run in runs] == [DEAD, DEAD, USUAL]
    assert f"no answer, check {KEY}" in output
    assert USUAL_FAILURE not in output


def test_runs_without_the_key_make_one_contact_in_all(run_each, write_config):
    """A configuration that names no server leaves the connection as it is."""
    plain = write_config("plain")

    runs, _ = run_each(plain, plain)

    assert [run["contacts"] for run in runs] == [[USUAL], []]
    assert [run["docker_host"] for run in runs] == [USUAL, USUAL]
    assert [run["tag_is_fresh"] for run in runs] == [False, True]


@pytest.mark.parametrize("flags", [(), ("--dry-run",)], ids=["run", "dry-run"])
def test_the_console_tells_only_of_the_server_the_file_names(
    child, write_config, flags
):
    """The usual server's failure stays off it: the run does not use that server."""
    config = write_config("named", docker_host_override=NAMED)

    completed = child(RUN_COMMAND, "run", "-c", config, *flags)

    output = completed.stdout + completed.stderr
    assert completed.returncode == (0 if flags else 1), output[-4000:]
    assert USUAL_FAILURE not in output
    assert output.count("Failed to connect to Docker daemon") == 1, output[-4000:]
    assert output.count(f"check {KEY}") == 1, output[-4000:]
    assert output.count("running in cache-only mode") == 1, output[-4000:]
    assert "Unknown field" not in output


def test_an_impossible_docker_host_stays_off_the_console_too(child, write_config):
    """The run uses the named server, whatever is wrong with the usual one."""
    config = write_config("named", docker_host_override=NAMED)

    completed = child(
        RUN_COMMAND, "run", "-c", config, "--dry-run", docker_host=IMPOSSIBLE
    )

    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output[-4000:]
    assert "Failed to initialize" not in output
    assert "Port out of range" not in output
    assert output.count(f"check {KEY}") == 1, output[-4000:]


@pytest.mark.parametrize(
    "keys, flags",
    [
        ({}, ()),
        ({}, ("--dry-run",)),
        ({"docker_host_override": '"  "'}, ("--dry-run",)),
    ],
    ids=["run", "dry-run", "blank-dry-run"],
)
def test_the_console_tells_of_the_usual_server_when_the_file_names_none(
    child, write_config, keys, flags
):
    """Its failure is an error for a run that uses it; a blank value names none."""
    completed = child(RUN_COMMAND, "run", "-c", write_config("plain", **keys), *flags)

    output = completed.stdout + completed.stderr
    assert completed.returncode == (0 if flags else 1), output[-4000:]
    assert output.count(USUAL_FAILURE) == 1, output[-4000:]
    assert output.count("running in cache-only mode") == 1, output[-4000:]
    assert KEY not in output


def test_a_file_yaml_refuses_is_refused_in_the_loaders_words(child, write_config):
    """An impossible date beside the key still ends in the line that names the file."""
    config = write_config("dated", docker_host_override=NAMED, registry="2001-13-45")

    completed = child(RUN_COMMAND, "run", "-c", config, "--dry-run")

    output = completed.stdout + completed.stderr
    assert completed.returncode == 1, output[-4000:]
    assert f"Invalid YAML syntax in configuration file: {config}" in output
    assert "month must be in 1..12" in output


def test_a_configuration_read_from_a_pipe_still_loads(child, write_config):
    """A pipe can be read once only, and the loader is the one that reads it.

    So nobody knows yet that it names a server when the usual one fails, and
    that failure is told.
    """
    config = Path(write_config("piped", docker_host_override=NAMED))
    reader, writer = os.pipe()
    try:
        os.write(writer, config.read_bytes())
        os.close(writer)
        completed = child(
            RUN_COMMAND,
            "run",
            "-c",
            f"/dev/fd/{reader}",
            "--dry-run",
            pass_fds=(reader,),
        )
    finally:
        os.close(reader)

    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output[-4000:]
    assert "Experiment ready to execute" in output
    assert output.count(USUAL_FAILURE) == 1, output[-4000:]
    assert output.count(f"check {KEY}") == 1, output[-4000:]


def test_a_named_pipe_is_left_to_the_loader(child, write_config, tmp_path):
    """It is not even opened before: its writer would lose its reader."""
    text = Path(write_config("piped", docker_host_override=NAMED)).read_bytes()
    pipe = tmp_path / "pipe.yaml"
    os.mkfifo(pipe)
    both_ends = os.open(pipe, os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(both_ends, text)
        completed = child(RUN_COMMAND_WITH_NO_LOADER, str(pipe))
        left = os.read(both_ends, len(text) + 1)
    finally:
        os.close(both_ends)

    output = completed.stdout + completed.stderr
    assert "RESULT 1 0 0\n" in completed.stdout, output[-4000:]
    assert left == text


@pytest.mark.parametrize(
    "keys, parsed",
    [({}, 0), ({"docker_host_override": NAMED}, 1)],
    ids=["without-the-key", "with-the-key"],
)
def test_only_a_file_that_holds_the_key_is_parsed_before_the_loader(
    child, write_config, keys, parsed
):
    """A large configuration without it does not start seconds later."""
    config = write_config("config", **keys)

    completed = child(RUN_COMMAND_WITH_NO_LOADER, config)

    output = completed.stdout + completed.stderr
    assert f"RESULT 1 1 {parsed}\n" in completed.stdout, output[-4000:]


def test_a_configuration_given_as_standard_input_still_loads(child, write_config):
    """Opening /dev/stdin again may go on from where the last reader stopped."""
    config = write_config("stdin", docker_host_override=NAMED)

    with open(config) as standard_input:
        completed = child(
            RUN_COMMAND, "run", "-c", "/dev/stdin", "--dry-run", stdin=standard_input
        )

    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output[-4000:]
    assert "Experiment ready to execute" in output
    assert output.count(f"check {KEY}") == 1, output[-4000:]
    assert USUAL_FAILURE not in output


def settings(**docker_keys):
    """Return a global configuration whose docker section sets the given keys."""
    keys = {"force_build_docker_image": False, "target_platform": "linux/amd64"}
    return GlobalConfig(docker={**keys, **docker_keys})


@pytest.fixture
def commands(monkeypatch):
    """Stand in for the ``docker`` command, and start from no builder.

    ``docker context inspect`` names a server; every other command fails. The
    list gets the DOCKER_HOST that command is run with.
    """
    asked = []

    def command(cmd, *args, **kwargs):
        if cmd[:3] == ["docker", "context", "inspect"]:
            asked.append(("context", os.environ.get("DOCKER_HOST")))
            answer = json.dumps({"Endpoints": {"docker": {"Host": CONTEXT}}})
            return subprocess.CompletedProcess(cmd, 0, stdout=answer, stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not run")

    monkeypatch.setenv("DOCKER_HOST", USUAL)
    monkeypatch.setattr(subprocess, "run", command)
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()
    yield asked
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()


@pytest.fixture
def clients():
    """List the stand-in clients that ``contacts`` gives out."""
    return []


@pytest.fixture
def contacts(commands, clients, monkeypatch):
    """Stand in for the Docker servers too, and list each contact's DOCKER_HOST."""

    def contact():
        host = os.environ.get("DOCKER_HOST")
        commands.append(host)
        if host == DEAD:
            raise docker.errors.DockerException("no answer")
        if host == ODD:
            raise RuntimeError("key refused")
        client = MagicMock(name=f"client of {host}")
        client.host = host
        if host == BROKEN:
            client.ping.side_effect = requests.exceptions.ConnectionError("cut off")
        clients.append(client)
        return client

    monkeypatch.setattr(docker, "from_env", contact)
    return commands


@pytest.mark.parametrize(
    "found, after",
    [
        (USUAL, [USUAL]),
        ("", [("context", ""), CONTEXT]),
        (None, [("context", None), CONTEXT]),
    ],
    ids=["set", "empty", "unset"],
)
def test_the_docker_host_found_before_the_first_build_comes_back(
    contacts, monkeypatch, found, after
):
    """An empty or unset DOCKER_HOST is put back so, and then asks the context."""
    if found is None:
        monkeypatch.delenv("DOCKER_HOST")
    else:
        monkeypatch.setenv("DOCKER_HOST", found)
    builder = DockerBuilder.get_instance(
        global_config=settings(docker_host_override=NAMED)
    )
    assert contacts == [NAMED]
    contacts.clear()

    builder.follow_docker_host(settings())

    assert contacts == after
    assert os.environ["DOCKER_HOST"] == after[-1]
    assert builder.client.host == after[-1]


def test_only_a_configuration_handed_over_to_be_followed_moves_the_builder(contacts):
    """Asking for the builder keeps the server, with another configuration too."""
    named = settings(docker_host_override=NAMED)
    builder = DockerBuilder.get_instance(global_config=named)
    client = builder.client

    DockerBuilder.get_instance()
    DockerBuilder.get_instance(global_config=settings())
    builder.follow_docker_host(None)
    builder.follow_docker_host(named)

    assert contacts == [NAMED]
    assert builder.client is client
    client.close.assert_not_called()
    assert os.environ["DOCKER_HOST"] == NAMED


@pytest.mark.parametrize(
    "config",
    [
        settings(),
        settings(docker_host_override=""),
        settings(docker_host_override=" \t"),
        MagicMock(),
        object(),
    ],
    ids=["no-key", "empty", "blank", "stand-in", "no-docker-section"],
)
def test_a_configuration_that_names_no_server_changes_nothing(contacts, config):
    """No contact, no close, no command: also for a value that is not text."""
    builder = DockerBuilder.get_instance()
    client = builder.client
    DockerBuilder.mark_session_built("image:tag")

    builder.follow_docker_host(config)

    assert contacts == [USUAL]
    assert builder.client is client
    client.close.assert_not_called()
    assert DockerBuilder.was_built_this_session("image:tag")


def test_the_image_cache_asks_the_server_the_builder_moved_to(contacts):
    """It asks the named server, and no server at all when that one is dead."""
    builder = DockerBuilder.get_instance()
    usual = builder.client

    builder.follow_docker_host(settings(docker_host_override=NAMED))
    named = builder.client
    assert builder.image_cache.image_exists("image:tag") is True
    named.images.get.assert_called_once_with("image:tag")

    builder.follow_docker_host(settings(docker_host_override=DEAD))
    assert builder.image_cache.image_exists("image:tag") is False
    named.images.get.assert_called_once_with("image:tag")
    usual.images.get.assert_not_called()


def test_a_client_that_cannot_be_closed_does_not_stop_the_change(contacts):
    """The builder connects to the named server all the same."""
    builder = DockerBuilder.get_instance()
    builder.client.close.side_effect = OSError("connection already gone")

    builder.follow_docker_host(settings(docker_host_override=NAMED))

    assert builder.client.host == NAMED


def test_the_lines_of_a_contact_name_the_key_only_for_a_named_server(contacts):
    """The usual server keeps the words it had."""
    builder = DockerBuilder.get_instance()

    with (
        patch.object(builder.logger, "info") as info,
        patch.object(builder.logger, "error") as error,
    ):
        for keys in (
            {"docker_host_override": NAMED},
            {"docker_host_override": DEAD},
            {},
        ):
            builder.follow_docker_host(settings(**keys))

    assert [call.args[0] for call in info.call_args_list] == [
        f"Connected to the Docker daemon {KEY} names.",
        "Connected to Docker daemon successfully.",
    ]
    [failure] = [call.args[0] % call.args[1:] for call in error.call_args_list]
    assert failure == f"Failed to connect to Docker daemon: no answer, check {KEY}"


@pytest.mark.parametrize(
    "host",
    [IMPOSSIBLE, "tcp://127.0.0.1:port", "tcp://[::1", "nonsense"],
)
def test_a_malformed_host_is_a_failed_contact(commands, host):
    """The Docker SDK refuses some with a ValueError; each failure names the key."""
    builder = DockerBuilder.get_instance()

    with patch.object(builder.logger, "error") as error:
        builder.follow_docker_host(settings(docker_host_override=host))

    assert builder.client is None
    assert os.environ["DOCKER_HOST"] == host
    [failure] = [call.args[0] % call.args[1:] for call in error.call_args_list]
    assert failure.endswith(f", check {KEY}")


def test_an_address_the_environment_cannot_hold_is_a_failed_contact(contacts):
    """DOCKER_HOST stays as it was, and a later run gets that server back."""
    builder = DockerBuilder.get_instance()

    with patch.object(builder.logger, "error") as error:
        builder.follow_docker_host(settings(docker_host_override="unix:///a\0b"))

    assert contacts == [USUAL]
    assert builder.client is None
    assert os.environ["DOCKER_HOST"] == USUAL
    [failure] = [call.args[0] % call.args[1:] for call in error.call_args_list]
    assert failure.endswith(f", check {KEY}")

    builder.follow_docker_host(settings())

    assert contacts == [USUAL, USUAL]
    assert builder.client.host == USUAL


def test_a_named_server_that_breaks_off_is_tried_once_more(contacts, clients):
    """It leaves no client behind, set or open, so the next run contacts it again."""
    broken = settings(docker_host_override=BROKEN)
    builder = DockerBuilder.get_instance(global_config=broken)
    assert builder.client is None

    builder.follow_docker_host(broken)

    assert contacts == [BROKEN, BROKEN]
    assert builder.client is None
    assert [client.close.call_count for client in clients] == [1, 1]


def test_going_back_to_a_server_that_breaks_off_leaves_no_client(
    contacts, clients, monkeypatch
):
    """The builder is in cache-only mode, and says that Docker is not there."""
    monkeypatch.setenv("DOCKER_HOST", BROKEN)
    builder = DockerBuilder.get_instance(
        global_config=settings(docker_host_override=NAMED)
    )

    builder.follow_docker_host(settings())

    assert contacts == [NAMED, BROKEN]
    assert builder.client is None
    assert builder.is_docker_available() is False
    assert builder.image_cache.image_exists("image:tag") is False
    assert [client.close.call_count for client in clients] == [1, 1]
    clients[1].images.get.assert_not_called()


def test_a_usual_server_that_answers_late_can_still_be_used(commands, monkeypatch):
    """Without the key, a first contact that fails at the ping keeps its client."""
    client = MagicMock()
    client.ping.side_effect = [docker.errors.DockerException("starting"), True]
    monkeypatch.setattr(docker, "from_env", lambda: client)

    builder = DockerBuilder.get_instance(global_config=settings())

    assert builder.client is client
    client.close.assert_not_called()
    assert builder.is_docker_available() is True


@pytest.fixture
def docker_is_off(contacts, monkeypatch):
    """No server answers until the returned function is called."""
    answer = docker.from_env
    state = {"off": True}

    def contact():
        if state["off"]:
            contacts.append(os.environ.get("DOCKER_HOST"))
            raise docker.errors.DockerException("no answer")
        return answer()

    monkeypatch.setattr(docker, "from_env", contact)
    return lambda: state.update(off=False)


def test_a_run_finds_a_docker_that_started_after_the_plugin_list_was_loaded(
    docker_is_off, contacts, tmp_path
):
    """The web app builds the manager at its start, and a run hands it its config."""
    manager = PluginManager(
        plugin_directories=[str(tmp_path)], event_manager=MagicMock()
    )
    builder = manager.docker_builder
    assert builder.client is None
    docker_is_off()

    PluginManager(global_config=settings())

    assert contacts == [USUAL, USUAL]
    assert builder.is_docker_available() is True
    assert builder.image_cache.image_exists("image:tag") is True
    client = builder.client

    PluginManager(global_config=settings())

    assert contacts == [USUAL, USUAL]
    assert builder.client is client


def test_a_docker_that_stays_off_is_told_once_and_tried_once_per_run(
    docker_is_off, contacts
):
    """The retry raises nothing, and its failure is no second error."""
    builder = DockerBuilder.get_instance()

    with (
        patch.object(builder.logger, "error") as error,
        patch.object(builder.logger, "warning") as warning,
    ):
        for run in (1, 2):
            builder.follow_docker_host(settings())
            assert contacts == [USUAL] * (1 + run)

    assert builder.client is None
    error.assert_not_called()
    warning.assert_not_called()

    # The server of a configuration that names one is told of, as before
    with patch.object(builder.logger, "error") as error:
        builder.follow_docker_host(settings(docker_host_override=NAMED))
    error.assert_called_once()


def test_only_a_configuration_handed_over_tries_a_docker_that_is_off_again(
    docker_is_off, contacts, tmp_path
):
    """The pages list plugins and check files without one, on the thread they share."""
    PluginManager(plugin_directories=[str(tmp_path)], event_manager=MagicMock())
    docker_is_off()

    PluginManager()
    PluginManager(enable_cache=False)
    PluginManager().discover_plugins(force_refresh=True)

    assert contacts == [USUAL]


def test_the_images_of_this_session_are_forgotten_only_when_the_server_changes(
    docker_is_off,
):
    builder = DockerBuilder.get_instance()
    DockerBuilder.mark_session_built("image:tag")
    docker_is_off()

    builder.follow_docker_host(settings())
    assert DockerBuilder.was_built_this_session("image:tag")

    builder.follow_docker_host(settings(docker_host_override=NAMED))
    assert not DockerBuilder.was_built_this_session("image:tag")


@pytest.mark.parametrize(
    "usual, keys, end",
    [
        (USUAL, {"docker_host_override": ODD}, f"check {KEY}"),
        (ODD, {}, USUAL_FAILURE),
    ],
    ids=["named", "going-back"],
)
def test_an_error_of_any_other_kind_is_a_failed_contact_too(
    contacts, monkeypatch, usual, keys, end
):
    """A run goes on after it, and the message says which setting to check."""
    monkeypatch.setenv("DOCKER_HOST", usual)
    builder = DockerBuilder.get_instance(
        global_config=settings(docker_host_override=NAMED)
    )

    with patch.object(builder.logger, "error") as error:
        builder.follow_docker_host(settings(**keys))

    assert builder.client is None
    [failure] = [call.args[0] % call.args[1:] for call in error.call_args_list]
    assert failure == f"Failed to connect to Docker daemon: key refused, {end}"


@pytest.mark.parametrize("usual", [IMPOSSIBLE, BROKEN], ids=["impossible", "broken"])
def test_only_a_quiet_first_contact_counts_every_contact_error(
    commands, monkeypatch, request, usual
):
    """Otherwise the builder is not built, and the plugins cannot be checked."""
    monkeypatch.setenv("DOCKER_HOST", usual)
    if usual == BROKEN:
        request.getfixturevalue("contacts")

    assert ConfigurationManager().plugin_discovery is None
    assert not DockerBuilder.is_built()

    with DockerBuilder.quiet_contact():
        manager = ConfigurationManager()

    assert manager.plugin_discovery is not None
    assert manager.plugin_discovery.docker_builder.client is None
    assert DockerBuilder.is_built()


def test_a_quiet_first_contact_hides_no_error_of_another_kind(contacts, monkeypatch):
    """Such an error is no failed contact, so the first build raises it."""
    monkeypatch.setenv("DOCKER_HOST", ODD)

    with DockerBuilder.quiet_contact(), pytest.raises(RuntimeError, match="refused"):
        DockerBuilder.get_instance()

    assert not DockerBuilder.is_built()


def test_a_quiet_block_inside_another_does_not_end_it(commands, monkeypatch):
    """The first contact after the inner one still counts every contact error."""
    monkeypatch.setenv("DOCKER_HOST", IMPOSSIBLE)

    with DockerBuilder.quiet_contact():
        with DockerBuilder.quiet_contact():
            pass
        builder = DockerBuilder.get_instance()

    assert DockerBuilder.is_built()
    assert builder.client is None


def test_a_build_that_runs_again_keeps_the_docker_host_found_first(
    contacts, monkeypatch
):
    """The first one raised after it had connected to the named server."""
    named = settings(docker_host_override=NAMED)
    with monkeypatch.context() as broken_cache:
        broken_cache.setattr(
            DockerImageCache, "get_cache_stats", MagicMock(side_effect=RuntimeError)
        )
        with pytest.raises(RuntimeError):
            DockerBuilder.get_instance(global_config=named)
    assert os.environ["DOCKER_HOST"] == NAMED

    builder = DockerBuilder.get_instance(global_config=named)
    builder.follow_docker_host(settings())

    assert contacts == [NAMED, NAMED, USUAL]
    assert os.environ["DOCKER_HOST"] == USUAL


def test_two_changes_of_server_do_not_overlap(contacts, monkeypatch):
    """The second waits until the first has connected."""
    builder = DockerBuilder.get_instance()
    answer = docker.from_env
    first_is_in, let_first_go_on = threading.Event(), threading.Event()
    second_is_in = threading.Event()

    def contact():
        if os.environ["DOCKER_HOST"] == NAMED:
            first_is_in.set()
            assert let_first_go_on.wait(30)
        else:
            second_is_in.set()
        return answer()

    monkeypatch.setattr(docker, "from_env", contact)
    first, second = (
        threading.Thread(
            target=builder.follow_docker_host,
            args=(settings(docker_host_override=host),),
            daemon=True,
        )
        for host in (NAMED, CONTEXT)
    )
    first.start()
    assert first_is_in.wait(30)
    second.start()
    overlapped = second_is_in.wait(0.5)
    let_first_go_on.set()
    first.join(30)
    second.join(30)

    assert not overlapped
    assert contacts == [USUAL, NAMED, CONTEXT]
    assert builder.client.host == os.environ["DOCKER_HOST"] == CONTEXT


def test_going_back_to_a_malformed_docker_host_is_a_failed_contact(
    commands, monkeypatch
):
    """The run goes on without a server, and the message names DOCKER_HOST."""
    monkeypatch.setenv("DOCKER_HOST", IMPOSSIBLE)
    builder = DockerBuilder.get_instance(
        global_config=settings(docker_host_override=NAMED)
    )

    with patch.object(builder.logger, "error") as error:
        builder.follow_docker_host(settings())

    assert builder.client is None
    assert os.environ["DOCKER_HOST"] == IMPOSSIBLE
    [failure] = [call.args[0] % call.args[1:] for call in error.call_args_list]
    assert failure.endswith(USUAL_FAILURE)


@pytest.mark.parametrize("host", [NAMED, DEAD], ids=["answers", "dead"])
@pytest.mark.parametrize("built_before", [False, True], ids=["new", "built-before"])
def test_a_new_plugin_manager_connects_once_to_the_named_server(
    contacts, tmp_path, host, built_before
):
    """It follows the configuration also when the builder is older than itself."""
    if built_before:
        DockerBuilder.get_instance()
        contacts.clear()

    manager = PluginManager(
        plugin_directories=[str(tmp_path)],
        event_manager=MagicMock(),
        global_config=settings(docker_host_override=host),
    )

    assert contacts == [host]
    assert (manager.docker_builder.client is None) is (host == DEAD)
    assert os.environ["DOCKER_HOST"] == host
