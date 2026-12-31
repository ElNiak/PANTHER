"""The commands that take a project down read its compose file as ``up`` did.

A mount such as ``$DATA:/z``, whose DATA only the service sets, has a host part
for ``docker compose up`` alone when ``kill`` and ``down`` run without the
services' variables. Docker Compose refuses the file then, and the containers
stay. These tests launch a rendered test and tear it down with a stand-in
``docker`` program on the PATH: it keeps a list of containers and of volumes,
and reads the file's mounts from its own environment. Docker does not run.

What a refused file means depends on the version, so each test runs with both
rules, as the programs of Docker Compose 5.5.0 and 5.8.1 were read:

- 5.5 goes by COMPOSE_PROJECT_NAME, also before ``-p``, and stops when that is
  not set. With ``-p`` and no ``-f`` it reads no file.
- 5.8 stops. With ``-p`` and no ``-f`` it reads no file either, unless
  COMPOSE_FILE names one, which a ``.env`` of the project folder may set.

A third rule stands for a version that, with no ``-f``, looks for a file in the
project folder and those above it.

``down -v`` removes the volumes that the file declares, or, without a file, all
that belong to the project.
"""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from panther.core.exceptions.fast_fail import DockerComposeException
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

SERVICE, PROJECT = "picoquic_server", "a-lab"
MOUNT = "$DATA:/z"
DOCKER = """\
import json, os, string, sys
from pathlib import Path

import yaml

here, arguments = Path(sys.argv[1]), sys.argv[2:]
state = here / "state.json"
containers, volumes = json.loads(state.read_text())
if arguments[0] == "ps":
    print("\\n".join(containers) if "--format" in arguments else "")
if arguments[0] != "compose":
    sys.exit(0)
options = dict(zip(arguments, arguments[1:]))
rule = (here / "rule").read_text()
folder = Path(options.get("--project-directory", ".")).resolve()
if (folder / ".env").is_file():
    for line in (folder / ".env").read_text().splitlines():
        os.environ.setdefault(*line.split("=", 1))
file = options.get("-f")
if not file and rule != "5.5":
    file = os.environ.get("COMPOSE_FILE") or None
if not file and rule == "searches":
    above = [each / "compose.yaml" for each in (folder, *folder.parents)]
    file = next((str(each) for each in above if each.is_file()), None)
verb = next(word for word in arguments if word in ("up", "kill", "down"))
with (here / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps([verb, dict(os.environ), file]) + "\\n")
if os.environ.get("DOCKER_API_VERSION") == "1.10":
    sys.exit("client version 1.10 is too old")
if verb == "down" and (here / "down-fails").exists():
    sys.exit("Cannot connect to the Docker daemon")
named = os.environ.get("COMPOSE_PROJECT_NAME")
read = yaml.safe_load(Path(file).read_text()) if file else {}
services = read.get("services", {})
project = options.get("-p", named)
declared = [f"{project}_{name}" for name in read.get("volumes", {})]
by_name = not file
values = {name: "" for name in ("DATA", "GONE", "OUTPUT_DIR")} | dict(os.environ)
for service in services.values():
    for volume in service["volumes"]:
        volume = string.Template(volume).safe_substitute(values)
        if not volume.startswith(":"):
            continue
        if verb == "up" or not named or rule != "5.5":
            sys.exit(f"invalid spec: {volume}: empty section between colons")
        project, by_name = named, True
if verb == "up":
    if set(services) & set(containers):
        sys.exit("Conflict. The container name is already in use")
    containers |= {name: named for name in services}
    volumes |= {name: named for name in declared}
if verb == "down":
    containers = {n: p for n, p in containers.items() if p != project}
if verb == "down" and "-v" in arguments:
    gone = [n for n, p in volumes.items() if p == project] if by_name else declared
    volumes = {n: p for n, p in volumes.items() if n not in gone}
state.write_text(json.dumps([containers, volumes]))
if verb == "up" and (here / "up-fails").exists():
    sys.exit("driver failed programming external connectivity")
"""


class Docker:
    """The stand-in docker's containers and volumes, and the calls it was given."""

    def __init__(self, folder, rule):
        """Write the program, with no container and no volume.

        Args:
            folder: A new folder of the test.
            rule: The rule the program follows: 5.5, 5.8 or searches.
        """
        self.folder, self.programs = folder, folder / "bin"
        self.programs.mkdir(parents=True)
        (folder / "docker.py").write_text(DOCKER)
        (folder / "rule").write_text(rule)
        program = self.programs / "docker"
        words = [sys.executable, "-B", str(folder / "docker.py"), str(folder)]
        program.write_text(f'#!/bin/sh\nexec {shlex.join(words)} "$@"\n')
        program.chmod(0o755)
        self.set_containers({})

    def set_containers(self, containers, volumes=None):
        """Make these the containers and volumes, each name with its project."""
        state = json.dumps([containers, volumes or {}])
        (self.folder / "state.json").write_text(state)

    def containers(self):
        """Return the containers, each name with its project."""
        return json.loads((self.folder / "state.json").read_text())[0]

    def volumes(self):
        """Return the volumes, each name with its project."""
        return json.loads((self.folder / "state.json").read_text())[1]

    def fail(self, verb):
        """Let ``up`` fail after it made the containers, or ``down`` at once."""
        (self.folder / f"{verb}-fails").touch()

    def _calls(self):
        lines = (self.folder / "calls.jsonl").read_text().splitlines()
        return [json.loads(line) for line in lines]

    def calls(self):
        """Return each compose command's verb and environment, in order."""
        return [(verb, given) for verb, given, _ in self._calls()]

    def files(self):
        """Return the compose file each compose command read, None for none."""
        return [file for _, _, file in self._calls()]


@pytest.fixture(params=["5.5", "5.8"])
def docker(request, tmp_path, monkeypatch):
    """Put the stand-in docker first on the PATH, for a host without DATA."""
    made = Docker(tmp_path / "docker", request.param)
    monkeypatch.setenv("PATH", f"{made.programs}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("DATA", "COMPOSE_PROJECT_NAME", "COMPOSE_FILE"):
        monkeypatch.delenv(name, raising=False)
    return made


def rendered(folder, environments, volumes=(MOUNT,), network_name=PROJECT):
    """Return the lifecycle manager of a rendered test with one service.

    Args:
        folder: The test's output folder, which is made.
        environments: The service's variables.
        volumes: The service's mounts.
        network_name: The project's name; None names it after the folder.
    """
    (folder / "logs").mkdir(parents=True)
    service = SimpleNamespace(
        service_name=SERVICE,
        implementation_name="picoquic",
        docker_image_tag="picoquic-rfc9000:latest",
        environments=dict(environments),
        volumes=list(volumes),
        is_tester=lambda: False,
        service_config_to_test=SimpleNamespace(
            ports=[], generate_new_certificates=False, secondary_endpoints={}
        ),
        run_cmd={
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [],
            "post_run_cmds": [],
            "run_cmd": {
                "working_dir": "",
                "command_binary": "true",
                "command_args": "",
                "timeout": None,
                "environment": {},
            },
        },
    )
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(network_name=network_name),
        output_dir=str(folder),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = [service]
    env.initialize(None, folder, events, None)
    with patch("panther.core.docker_builder.DockerBuilder") as builder:
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        env.generate_environment_services(
            paths={"output_dir": str(folder), "log_dir": str(folder / "logs")},
            timestamp="run_timestamp",
        )
    env.lifecycle_manager.port_manager = None
    return env.lifecycle_manager


def lines_of_a_teardown(manager):
    """Tear the test down and return the INFO lines on a second down."""
    with patch.object(manager.logger, "info") as info:
        manager.teardown_services()
    lines = [
        call.args[0] % call.args[1:] if call.args[1:] else call.args[0]
        for call in info.call_args_list
    ]
    return [line for line in lines if "trying again by the project's name" in line]


def in_a_shell(command, **variables):
    """Run a command in a shell that has the PATH and these variables only."""
    return subprocess.run(
        ["/bin/sh", "-c", command],
        env={"PATH": os.environ["PATH"], **variables},
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_mount_only_the_service_names_leaves_no_container(tmp_path, docker):
    for folder in ("first", "second"):
        manager = rendered(tmp_path / folder, {"DATA": "/data"})

        manager.launch_services()
        assert docker.containers() == {SERVICE: PROJECT}
        manager.teardown_services()

        assert docker.containers() == {}
        assert manager.teardown_error is None


def test_kill_and_down_get_what_up_got(tmp_path, docker):
    manager = rendered(tmp_path / "out", {"DATA": "/data", "HOME": "/root"})

    manager.launch_services()
    manager.teardown_services()

    *before, (_, up), (_, kill), (_, down) = calls = docker.calls()
    assert {verb for verb, _ in before} == {"down"}
    assert [verb for verb, _ in calls[-3:]] == ["up", "kill", "down"]
    # A shell gives its own names to the program it starts
    for name in ("_", "SHLVL", "PWD"):
        for environment in (up, kill, down):
            environment.pop(name, None)
    assert kill == down == {**up, "COMPOSE_PROJECT_NAME": ""}
    assert (up["DATA"], up["HOME"]) == ("/data", "/root")
    assert not any("DATA" in environment for _, environment in before)


def test_what_an_earlier_run_left_is_removed_before_the_launch(tmp_path, docker):
    docker.set_containers({SERVICE: PROJECT, "another": "another-project"})

    rendered(tmp_path / "out", {"DATA": "/data"}).launch_services()

    assert docker.containers() == {"another": "another-project", SERVICE: PROJECT}


def test_a_launch_that_fails_leaves_no_container(tmp_path, docker):
    docker.fail("up")
    manager = rendered(tmp_path / "out", {"DATA": "/data"})

    with pytest.raises(DockerComposeException):
        manager.launch_services()
    assert docker.containers() == {SERVICE: PROJECT}
    manager.teardown_services()

    assert docker.containers() == {}
    taken_down = docker.calls()[-2:]
    assert [(verb, given.get("DATA")) for verb, given in taken_down] == [
        ("kill", "/data"),
        ("down", "/data"),
    ]
    assert manager.teardown_error is None


def test_the_removal_command_needs_no_variable_of_the_test(tmp_path, docker):
    manager = rendered(tmp_path / "out", {"DATA": "/data"})
    manager.launch_services()

    ran = in_a_shell(manager.removal_command())

    assert ran.returncode == 0, ran.stderr
    assert docker.containers() == {}


def test_a_project_the_host_names_keeps_its_containers(tmp_path, docker, monkeypatch):
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "users-own")
    others = {"db": "users-own"}
    docker.set_containers(others)
    manager = rendered(tmp_path / "out", {"DATA": "/data"})

    manager.launch_services()
    assert docker.containers() == {**others, SERVICE: PROJECT}
    manager.teardown_services()
    assert docker.containers() == others

    docker.set_containers({**others, SERVICE: PROJECT})
    ran = in_a_shell(manager.removal_command(), COMPOSE_PROJECT_NAME="users-own")
    assert ran.returncode == 0, ran.stderr
    assert docker.containers() == others


@pytest.mark.parametrize("docker", ["5.8", "searches"], indirect=True)
@pytest.mark.parametrize("place", ["exported", "dotenv", "folder", "above"])
def test_a_compose_file_of_the_user_is_never_read(tmp_path, docker, monkeypatch, place):
    folder = tmp_path / "users" / "project"
    folder.mkdir(parents=True)
    own = (folder.parent if place == "above" else folder) / "compose.yaml"
    if place in ("exported", "dotenv"):
        own = own.with_name("mine.yaml")
    own.write_text("services: {db: {volumes: ['data:/d']}}")
    variables = {"COMPOSE_FILE": str(own)} if place == "exported" else {}
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    if place == "dotenv":
        (folder / ".env").write_text(f"COMPOSE_FILE={own}")
    monkeypatch.chdir(folder)
    manager = rendered(tmp_path / "out", {"DATA": "/data"})

    manager.launch_services()
    manager.teardown_services()
    in_a_shell(manager.removal_command(), **variables)

    downs = [file for (verb, _), file in zip(docker.calls(), docker.files())]
    assert None in downs
    assert set(downs) == {None, str(manager.config_file_path)}


@pytest.mark.parametrize(
    ("name", "value", "error", "starts"),
    [
        ("DOCKER_API_VERSION", "1.10", DockerComposeException, True),
        ("A=B", "c", ValueError, False),
        ("DATA", "x" * 2_200_000, OSError, False),
    ],
    ids=["refused", "unfit", "too-large"],
)
def test_a_variable_that_stops_docker_does_not_stop_the_teardown(
    tmp_path, docker, name, value, error, starts
):
    """The line on the second down names docker's log only when docker ran."""
    manager = rendered(tmp_path / "out", {name: "short"}, volumes=())
    # Only now: rendering a file with the large value takes long
    manager.services_managers[0].environments[name] = value

    with pytest.raises(error):
        manager.launch_services()
    docker.set_containers({SERVICE: PROJECT})
    [line] = lines_of_a_teardown(manager)

    assert docker.containers() == {}
    assert manager.teardown_error is None
    assert ("docker_compose.stderr.log" in line) is starts


@pytest.mark.parametrize("name", [PROJECT, None], ids=["the-users", "panthers"])
def test_a_name_the_user_chose_keeps_the_volumes_of_its_project(tmp_path, docker, name):
    manager = rendered(tmp_path / "out", {"DATA": "/data"}, network_name=name)
    project = manager.network_name
    volumes = {"users-data": project, "others-data": "another-project"}
    kept = {"others-data"} if name is None else set(volumes)

    docker.set_containers({"old": project}, volumes)
    manager.launch_services()
    assert docker.containers() == {SERVICE: project}
    assert kept == set(volumes) & set(docker.volumes())

    docker.set_containers({SERVICE: project}, volumes)
    assert in_a_shell(manager.removal_command()).returncode == 0
    assert (docker.containers(), set(docker.volumes())) == ({}, kept)

    stops_docker = {"DATA": "/data", "DOCKER_API_VERSION": "1.10"}
    manager = rendered(tmp_path / "again" / "out", stops_docker, network_name=name)
    with pytest.raises(DockerComposeException):
        manager.launch_services()
    docker.set_containers({SERVICE: project}, volumes)
    [line] = lines_of_a_teardown(manager)
    assert (docker.containers(), set(docker.volumes())) == ({}, kept)
    assert ("leaves the project's volumes" in line) is (name is not None)


def test_the_line_on_a_second_down_holds_no_value_of_a_variable(tmp_path, docker):
    secret = "tok-canary"
    manager = rendered(
        tmp_path / "out", {"API_TOKEN": secret}, ["$GONE:/run/$API_TOKEN"]
    )
    with pytest.raises(DockerComposeException):
        manager.launch_services()

    [line] = lines_of_a_teardown(manager)

    log = Path(manager.output_dir) / "logs" / "docker_compose.stderr.log"
    assert secret in log.read_text()
    assert secret not in line


def test_a_down_that_fails_both_ways_is_a_failed_teardown(tmp_path, docker):
    manager = rendered(tmp_path / "out", {"DATA": "/data"})
    manager.launch_services()
    docker.fail("down")

    with pytest.raises(DockerComposeException):
        manager.stop_docker_services()

    assert [verb for verb, _ in docker.calls()[-3:]] == ["kill", "down", "down"]
    assert docker.containers() == {SERVICE: PROJECT}


def test_both_downs_have_the_time_limit_of_the_step(tmp_path, docker):
    manager = rendered(tmp_path / "out", {"DATA": "/data"})
    manager.timeout = 77
    docker.fail("down")
    executor = manager.docker_executor

    with patch.object(
        executor, "execute_docker_command", wraps=executor.execute_docker_command
    ) as run:
        manager.launch_services()
        with pytest.raises(DockerComposeException):
            manager.stop_docker_services()

    given = [call.kwargs for call in run.call_args_list]
    limits = [each["timeout"] for each in given if "down" in each["docker_args"]]
    assert limits == [30, 30, 77, 77]


def test_a_down_that_takes_too_long_has_no_second(tmp_path, docker):
    manager = rendered(tmp_path / "out", {"DATA": "/data"})
    manager.launch_services()
    commands = []

    def hangs(docker_args, timeout, **_):
        commands.append(docker_args)
        if "down" in docker_args:
            raise subprocess.TimeoutExpired(["docker", *docker_args], timeout)

    with patch.object(manager.docker_executor, "execute_docker_command", hangs):
        with pytest.raises(subprocess.TimeoutExpired):
            manager.stop_docker_services()

    assert ["down" in command for command in commands] == [False, True]


def test_a_services_path_does_not_hide_docker_from_the_teardown(tmp_path, docker):
    manager = rendered(tmp_path / "out", {"PATH": "/nowhere"}, volumes=())

    with pytest.raises(FileNotFoundError):
        manager.launch_services()
    manager.teardown_services()

    assert [verb for verb, _ in docker.calls()] == ["down", "kill", "down"]
    assert manager.teardown_error is None


def test_a_test_without_such_a_mount_is_taken_down_as_before(tmp_path, docker):
    manager = rendered(tmp_path / "out", {}, ["/host/data:/z"])

    manager.launch_services()
    manager.teardown_services()

    assert docker.containers() == {}
    assert Path(manager.config_file_path).is_file()
    assert manager.teardown_error is None
