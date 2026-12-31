"""A stand-in Docker for the tests that start a whole network environment.

A test asks for the ``stand_in`` fixture. Docker is then one daemon behind both
ways PANTHER reaches it: the SDK client, which builds and looks up the images
PANTHER keeps, and the docker commands, which do the rest. The Docker builder is
the real one, so a name looked for, built or started comes from the code. The
openssl that makes a test's certificate pair is a program that writes two short
files.

No fixture here is autouse, and this file imports no PANTHER module before a test
asks for the fixture: importing most of ``panther.core`` changes how the loggers
made afterwards propagate, which the other tests of this folder would see.
"""

import contextlib
import functools
import logging
import os
import re
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

# What runs a program while the stand-in daemon is in subprocess.run's place
RUN = subprocess.run
OPENSSL = """#!/bin/sh
while [ $# -gt 0 ]; do
  case "$1" in
    -keyout|-out) echo made > "$2"; shift ;;
  esac
  shift
done
"""
HEAD = """logging:
  level: ERROR
paths:
  output_dir: "{output_dir}"
docker:
  force_build_docker_image: {force}
  log_docker_image_build: false
tests:
  - name: "a pair"
    network_environment:
      type: {environment}
    services:
"""
SERVICE = """      {name}:
        timeout: 60
        implementation:
          name: {plugin}
          type: {kind}{test}
        protocol:
          name: quic
          version: rfc9000
          role: {role}{target}
        ports: []
"""


def service(name, role, target=None, ivy_test=None, plugin=None):
    """Return one service's YAML: a picoquic, or an Ivy tester with a test."""
    return SERVICE.format(
        name=name,
        role=role,
        plugin="panther_ivy" if ivy_test else plugin,
        kind="testers" if ivy_test else "iut",
        test=f"\n          test: {ivy_test}" if ivy_test else "",
        target=f"\n          target: {target}" if target else "",
    )


def service_sets(plugin, server, client):
    """Return the sets of services a test can have, by name.

    Args:
        plugin: The picoquic plugin that the set's implementations use.
        server: The server's name.
        client: The name of the picoquic client.
    """
    alone = service(server, "server", plugin=plugin)
    ivy = service("ivy_client", "client", server, "quic_server_test_stream")
    return {
        "server": alone,
        "picoquic-pair": alone + service(client, "client", server, plugin=plugin),
        "ivy-pair": alone + ivy,
    }


SERVICES = {
    "shadow_ns": service_sets("picoquic_shadow", "pico_server", "pico-client"),
    "localhost_single_container": service_sets("picoquic", "server", "client"),
}


def tagged(image):
    """Return an image's name with the tag Docker reads when it has none."""
    return image if ":" in image else f"{image}:latest"


class StandInDocker:
    """A daemon that holds images and at most one container.

    A command, an image or a container's name Docker refuses is refused. A docker
    command no test expects is refused too, and kept: the fixture fails the test
    at its end, since PANTHER goes on after many a refusal.

    Attributes:
        images: The names of the images there are.
        unexpected: The commands no test expects, and why.
        built: The names given to a build, in order, by either way.
        platforms: The platform the SDK was given for each image it built.
        fails: Whether every build by the SDK fails.
        buildx: Whether Buildx is installed; no build here goes through it.
        commands: The docker commands run, as lists of words.
        dockerfiles: The text of the Dockerfile each image was last built from.
        container: What the container was started with, None when there is none.
        programs: What each simulated host's program writes, by host and stream.
        log: What the simulator writes to its log when it starts.
        files: The files under the container's /app/logs, by relative path.
        ends: The container's exit code, and how many times its state is read
            before it is ended; None for one that does not end.
    """

    def __init__(self, *images, unexpected=None):
        """Start with the given images and no container."""
        self.unexpected = [] if unexpected is None else unexpected
        self.images = {tagged(image) for image in images}
        self.built = []
        self.platforms = {}
        self.fails = False
        self.buildx = False
        self.commands = []
        self.dockerfiles = {}
        self.container = None
        self.programs = {}
        self.log = "starting simulation\n"
        self.files = {}
        self.ends = None

    # The SDK client

    def client(self):
        """Return the client docker.from_env() gives."""
        client = MagicMock(name="docker client")
        client.images.build.side_effect = self._sdk_build
        client.images.get.side_effect = self._sdk_get
        client.api.images.return_value = []
        return client

    def _sdk_build(self, **options):
        from docker.errors import BuildError

        if self.fails:
            raise BuildError("a step failed", [])
        self.platforms[options["tag"]] = options["platform"]
        self._add(options["tag"], Path(options["path"], options["dockerfile"]))
        return SimpleNamespace(id="sha256:stand-in"), []

    def _sdk_get(self, name):
        from docker.errors import ImageNotFound

        if tagged(name) not in self.images:
            raise ImageNotFound(name)
        return SimpleNamespace(id="sha256:stand-in")

    def _add(self, name, dockerfile):
        self.built.append(name)
        self.images.add(tagged(name))
        self.dockerfiles[tagged(name)] = Path(dockerfile).read_text()

    # The docker commands

    def run(self, command, **options):
        """Stand in for subprocess.run; openssl is the fixture's program."""
        if command[0] == "openssl":
            return RUN(command, **options)
        try:
            return self._answer_to(command)
        except AssertionError as error:
            self.unexpected.append(f"{command}: {error}")
            raise

    def _answer_to(self, command):
        assert command[0] == "docker", f"no command but docker's: {command}"
        self.commands.append(list(command))
        if command[1] == "buildx":
            if self.buildx and command[2:] == ["version"]:
                return self._answer(command, 0, "github.com/docker/buildx v0.17.0 0\n")
            return self._answer(command, 1, stderr="unknown command: buildx")
        handler = getattr(self, f"_docker_{command[1]}", None)
        assert handler is not None, f"no test expects this command: {command}"
        return self._answer(command, *handler(command[2:]))

    @staticmethod
    def _answer(command, code=0, stdout="", stderr=""):
        return subprocess.CompletedProcess(command, code, stdout, stderr)

    def _docker_build(self, words):
        name, dockerfile = words[words.index("-t") + 1], words[words.index("-f") + 1]
        stages = set()
        for base, stage in re.findall(
            r"^FROM (?:--platform=\S+ )?(\S+)(?: AS (\S+))?$",
            Path(dockerfile).read_text(),
            re.M,
        ):
            if base not in stages and tagged(base) not in self.images:
                return 1, "", f"pull access denied for {base}"
            stages.add(stage)
        assert stages, "a Dockerfile starts from an image"
        self._add(name, dockerfile)
        return (0,)

    def _docker_run(self, words):
        options, position = {}, 0
        while words[position].startswith("-"):
            word = words[position]
            if word in ("--name", "--label", "-v", "--user", "--network", "-p"):
                options.setdefault(word, []).append(words[position + 1])
                position += 1
            else:
                assert word in ("-d", "--privileged") or "=" in word, word
            position += 1
        image, *command = words[position:]
        if self._is_up(options["--name"][0]):
            return 125, "", "Conflict. The container name is already in use"
        if tagged(image) not in self.images:
            return 125, "", f"Unable to find image '{tagged(image)}' locally"
        self.container = {
            "name": options["--name"][0],
            "labels": options.get("--label", []),
            "mounts": dict(
                reversed(mount.rsplit(":", 1)) for mount in options.get("-v", [])
            ),
            "image": tagged(image),
            "command": command,
            "code": None,
        }
        self._simulate(command)
        return 0, "container-id\n"

    def host_path(self, path):
        """Return the host's path of a container path, None when none holds it."""
        for folder, host in self.container["mounts"].items():
            if path.startswith(f"{folder}/"):
                return Path(host) / path[len(folder) + 1 :]
        return None

    def _simulate(self, command):
        """Read the configuration and write what the simulator writes."""
        if command[:2] == ["/bin/bash", "-c"]:
            command = shlex.split(command[2])
        words = [word for word in command if word != "exec"]
        assert words[0] == "shadow"
        config = self.host_path(words[3 if "--data-directory" in words else 1])
        if config is None:
            self.container["code"] = 1
            return
        self.hosts = yaml.safe_load(config.read_text())["hosts"] or {}
        self.host_path(words[words.index(">") + 1]).write_text(self.log)
        data = self.host_path(words[words.index("--data-directory") + 1])
        assert not data.exists(), "Shadow refuses a data directory that exists"
        for host in self.hosts:
            folder = data / "hosts" / host
            folder.mkdir(parents=True)
            for stream in ("stdout", "stderr"):
                text = self.programs.get(host, {}).get(stream, f"{host} {stream}\n")
                (folder / f"program.1000.{stream}").write_text(text)

    def _is_up(self, name):
        return self.container is not None and self.container["name"] == name

    def _docker_ps(self, words):
        if "--filter" in words:
            label = words[words.index("--filter") + 1].removeprefix("label=")
            found = self.container is not None and label in self.container["labels"]
            return 0, f"{self.container['name']}\n" if found else ""
        name = words[words.index("-f") + 1].removeprefix("name=").strip("^$")
        listed = self._is_up(name) and ("-a" in words or self.container["code"] is None)
        return 0, "container-id\n" if listed else ""

    def _docker_inspect(self, words):
        typed = words[:2] == ["--type", "container"]
        format_, state, name = words[2:] if typed else words
        assert (format_, state) == (
            "--format",
            "{{.State.Status}} {{.State.ExitCode}}",
        )
        if not self._is_up(name):
            if not typed and tagged(name) in self.images:
                # Docker then answers with the image of that name
                return 1, "\n", 'map has no entry for key "State"'
            return 1, "\n", f"No such container: {name}"
        if self.container["code"] is None and self.ends:
            code, reads = self.ends
            self.ends = (code, reads - 1)
            if reads <= 0:
                self.container["code"] = code
        code = self.container["code"]
        return 0, "running 0\n" if code is None else f"exited {code}\n"

    def _docker_cp(self, words):
        name, source = words[0].split(":", 1)
        if not self._is_up(name):
            return 1, "", f"No such container: {name}"
        if source == "/app/logs/.":
            for path, text in self.files.items():
                copy = Path(words[1]) / path
                copy.parent.mkdir(parents=True, exist_ok=True)
                copy.write_text(text)
            return (0,)
        assert source == "/results/.", "no other folder is made in the container"
        # It is the host's own folder
        return (0,)

    def _docker_stop(self, words):
        return (0,) if self._is_up(words[-1]) else (1, "", "No such container")

    def _docker_rm(self, words):
        if not self._is_up(words[-1]):
            return 1, "", "No such container"
        self.container = None
        return (0,)

    def _docker_images(self, words):
        # Every image here passes for one PANTHER built: only the name selects
        return 0, "\n".join(
            image
            for image in self.images
            if words[-1] in (image, image.split(":", 1)[0])
        )

    def _docker_image(self, words):
        verb, _image, option, asked = words
        answers = {"{{.Size}}": "1000\n", "{{json .RootFS.Layers}}": "[]\n"}
        assert (verb, option) == ("inspect", "--format") and asked in answers, words
        return 0, answers[asked]

    def _docker_volume(self, words):
        assert words[0] == "ls", words
        return (0,)

    def _docker_network(self, words):
        assert words[0] == "ls", words
        return (0,)

    def _docker_rmi(self, words):
        self.images -= {tagged(word) for word in words if not word.startswith("-")}
        return (0,)

    def verbs(self):
        """Return the docker commands' own names, in order, without buildx's."""
        return [words[1] for words in self.commands if words[1] != "buildx"]


class LocalhostDocker(StandInDocker):
    """The stand-in daemon, for a container that runs run.sh."""

    def _simulate(self, command):
        (script,) = command
        assert self.host_path(script).is_file(), "the container finds its script"


def load_test(tmp_path, environment, services=None, force=False, prepare=None):
    """Load a test and build its services' managers, as a test case does.

    Args:
        tmp_path: The folder the test's files are written in.
        environment: The type of the test's network environment.
        services: A name in SERVICES or the services' own YAML, None for a test
            that has no service.
        force: Whether the configuration forces the images' build.
        prepare: Called with the managers by name once they are built.

    Returns:
        A namespace of the test, the events' manager, the managers by name, the
        output folder and what setup_environment is given.
    """
    import panther
    from panther.config import ConfigurationManager
    from panther.core.events.emitter_registry import EmitterRegistry
    from panther.core.observer.management.event_manager import EventManager
    from panther.core.test_cases.mixins.environment_management import (
        EnvironmentManagementMixin,
    )
    from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
    from panther.plugins.plugin_manager import PluginManager

    class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
        """The two real test-case mixins, with what setup_services reads."""

    ivy_plugin = Path(panther.__file__).parent / "plugins/services/testers/panther_ivy"
    if services == "ivy-pair" and not (ivy_plugin / "panther_ivy.py").is_file():
        pytest.skip("the panther_ivy submodule is not checked out")
    config_file = tmp_path / "test.yaml"
    head = HEAD.format(
        output_dir=tmp_path / "outputs",
        force=str(force).lower(),
        environment=environment,
    )
    text = services or "server"
    if "\n" not in text:
        # The name of a set; one that is misspelt ends here, as a KeyError
        text = SERVICES[environment][text]
    config_file.write_text(head + text)
    global_config, experiment = ConfigurationManager().load_full_config(
        str(config_file)
    )
    test = experiment.tests[0]
    events = EventManager()
    managers = {}
    plugins = PluginManager(
        plugin_directories=None, event_manager=events, global_config=global_config
    )
    if services:
        host = CaseHost()
        host.logger = logging.getLogger("stood-in-docker-test")
        host.test_name = test.name
        host.test_config = test
        host.services = test.services
        host.global_config = global_config
        host.event_manager = events
        host.emitter_registry = EmitterRegistry(events)
        host.plugin_manager = plugins
        host.service_managers = []
        host.environment_plugin_manager = []
        host.execution_environment_plugins = []
        host.test_experiment_dir = str(tmp_path / "out")
        host.setup_services()
        managers = {manager.service_name: manager for manager in host.service_managers}
    for name, manager in managers.items():
        manager.docker_image_tag = f"{name.replace('_', '-')}-image:latest"
    if prepare is not None:
        prepare(managers)
    out = tmp_path / "out"
    out.mkdir()
    return SimpleNamespace(
        test=test,
        events=events,
        managers=managers,
        out=out,
        setup={
            "services_managers": list(managers.values()),
            "test_config": test,
            "global_config": global_config,
            "timestamp": "now",
            "plugin_manager": plugins,
            "execution_environment": [],
        },
    )


def set_up_shadow(tmp_path, services=None, force=False, prepare=None):
    """Set a Shadow test's environment up, as a test case does.

    Args:
        tmp_path: The folder the test's files are written in.
        services: A name in SERVICES, None for a test that has no service.
        force: Whether the configuration forces the images' build.
        prepare: Called with the managers by name before the set-up.

    Returns:
        What load_test returns, with the environment.
    """
    from panther.plugins.environments.network_environment.shadow_ns import shadow_ns
    from panther.plugins.environments.network_environment.shadow_ns.config_schema import (  # noqa: E501
        ShadowNSConfig,
    )

    loaded = load_test(tmp_path, "shadow_ns", services, force, prepare)
    env = shadow_ns.ShadowNsEnvironment(
        ShadowNSConfig(**loaded.test.network_environment.model_dump()),
        str(loaded.out),
        "network_environment",
        "shadow_ns",
        loaded.events,
    )
    env.initialize(
        loaded.test, str(loaded.out), loaded.events, loaded.setup["global_config"]
    )
    assert env.setup_environment(**loaded.setup)
    loaded.env = env
    return loaded


@contextlib.contextmanager
def standing_in(daemon, module=None):
    """Put the stand-in daemon behind both ways PANTHER reaches Docker.

    The set-up may have made the process's Docker builder, without a daemon: a
    fresh one meets the stand-in.

    Args:
        daemon: The StandInDocker.
        module: The environment's module, whose pauses are skipped; Shadow's
            when None.
    """
    from panther.core.docker_builder import docker_builder
    from panther.plugins.environments.network_environment.shadow_ns import shadow_ns

    docker_builder.DockerBuilder.reset_singleton()
    with (
        patch.object(subprocess, "run", daemon.run),
        patch.object(docker_builder.docker, "from_env", daemon.client),
        patch.object(
            module or shadow_ns, "time", SimpleNamespace(sleep=lambda _s: None)
        ),
    ):
        yield daemon


def service_images(shadow):
    """Return the names of the images the test's services were built as."""
    return [manager.docker_image_tag for manager in shadow.managers.values()]


def launch(shadow, daemon):
    """Start the test's container without its monitor."""
    shadow.env.env_config_to_test.enable_background_monitoring = False
    with standing_in(daemon):
        shadow.env.run()


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    """Give a test the stand-in Docker and the ways to start an environment on it.

    The test has its own HOME, no real Docker or openssl, and singletons of its
    own. It fails at its end when PANTHER ran a docker command that no test
    expects.
    """
    from panther.core.docker_builder.docker_builder import DockerBuilder
    from panther.core.observer.management.event_manager import EventManager
    from panther.plugins.plugin_manager import PluginManager

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-test.sock")
    monkeypatch.chdir(tmp_path)
    openssl = tmp_path / "bin" / "openssl"
    openssl.parent.mkdir()
    openssl.write_text(OPENSSL)
    openssl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{openssl.parent}{os.pathsep}{os.environ['PATH']}")
    for name in ("DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE"):
        monkeypatch.setenv(name, "1")
    levels = {name: logging.getLogger(name).level for name in ("docker", "requests")}
    resets = (
        EventManager.reset_instance,
        PluginManager.reset_singleton,
        DockerBuilder.reset_singleton,
    )
    for reset in resets:
        reset()
    unexpected = []
    yield SimpleNamespace(
        Docker=functools.partial(StandInDocker, unexpected=unexpected),
        LocalhostDocker=functools.partial(LocalhostDocker, unexpected=unexpected),
        unexpected=unexpected,
        openssl=openssl,
        tagged=tagged,
        load_test=load_test,
        set_up_shadow=set_up_shadow,
        standing_in=standing_in,
        service_images=service_images,
        launch=launch,
    )
    for reset in resets:
        reset()
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)
    assert not unexpected, "docker commands that no test expects"
