"""mvfst's echo client saves its PSK ticket in a folder mounted and made for it.

PANTHER's echo client (file_to_change/rfc9000/echo/EchoClient.h, which both
mvfst images compile whatever the version) saves and loads its PSK ticket at
$PROOTPATH joined with a fixed suffix. PANTHER sets PROOTPATH for a service
whose version configuration loads; without one the client falls back to a
developer path that no image or mount provides.

The pair is built as an experiment builds it: the config is loaded with
load_full_config and the real test-case mixins' setup_services create the
managers through a real PluginManager. The compose file is rendered from the
real template by the environment's generate_environment_services, with the
Docker builder patched and DOCKER_HOST pointing at a dead socket, so no
container starts and no image check can reach a daemon. The client's start()
and the Dockerfiles are read as text.
"""

import inspect
import logging
import os
import re
import shlex
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.plugin_manager import PluginManager
from panther.plugins.services.iut.quic.mvfst import mvfst as mvfst_module

DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
MVFST_DIR = Path(inspect.getfile(mvfst_module)).parent
ECHO_CLIENT = MVFST_DIR / "file_to_change" / "rfc9000" / "echo" / "EchoClient.h"
DOCKERFILES = ("Dockerfile", "Dockerfile.buildkit")
#: The variables a Docker builder writes into os.environ when it is built.
BUILD_VARIABLES = ("DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE")
#: The loggers a Docker builder sets to DEBUG when it is built.
BUILD_LOGGERS = ("docker", "requests")
#: A FROM or RUN instruction, as Docker reads its keyword: in any case, after
#: leading whitespace and followed by any whitespace.
INSTRUCTION = re.compile(r"\s*(FROM|RUN)\s", re.IGNORECASE)

#: A two-stage Dockerfile whose first stage is discarded. The final stage's RUN
#: is indented and continues onto a line that starts with ``from``.
DISCARDED_STAGE = """FROM ubuntu:20.04 AS build
RUN mkdir -p /opt/tickets /opt/build

{final_from}ubuntu:20.04 AS runtime
  RUN mkdir -p /app/logs && echo made \\
from the final stage
"""

PAIR = """logging:
  level: ERROR
paths:
  output_dir: "{output_dir}"
docker:
  force_build_docker_image: false
tests:
  - name: "psk ticket"
    network_environment:
      type: docker_compose
    services:
      mvfst_server:
        implementation:
          name: mvfst
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
      mvfst_client:
        implementation:
          name: mvfst
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: client
          target: mvfst_server
    steps:
      wait: 5
"""


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state under tmp_path and Docker unreachable."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)


@pytest.fixture(autouse=True)
def builder_process_state():
    """Put back the build variables and logger levels a Docker builder sets.

    Building the pair builds the real Docker builder, which writes its build
    variables into os.environ and sets the docker and requests loggers to
    DEBUG for the whole process. Each variable gets back the value it had
    before the test, or is unset again, and each logger its level.

    The loggers are looked up through the logging manager: PANTHER's logger
    factory can replace logging.getLogger with a function that sets a logger
    it has not configured yet to DEBUG, so reading a level through it would
    change the level it reads.
    """
    variables = {name: os.environ.get(name) for name in BUILD_VARIABLES}
    loggers = [logging.Logger.manager.getLogger(name) for name in BUILD_LOGGERS]
    levels = [(logger, logger.level) for logger in loggers]
    yield
    for name, value in variables.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    for logger, level in levels:
        logger.setLevel(level)


def reset_singletons():
    """Drop the event manager, plugin manager and Docker builder instances.

    The Docker builder is imported at call time, so this reaches the class
    loaded now, even after another test re-imported panther.
    """
    from panther.core.docker_builder.docker_builder import DockerBuilder

    EventManager.reset_instance()
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()


@pytest.fixture(autouse=True)
def fresh_singletons():
    """Start and end each test with no shared manager, so no observer stays behind."""
    reset_singletons()
    yield
    reset_singletons()


def build_pair(tmp_path):
    """Return the managers setup_services builds for the mvfst pair, by name."""
    config = tmp_path / "pair.yaml"
    config.write_text(PAIR.format(output_dir=tmp_path / "outputs"))
    global_config, experiment = ConfigurationManager().load_full_config(str(config))
    [test] = experiment.tests
    event_manager = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("mvfst-psk-ticket-test")
    host.test_name = test.name
    host.test_config = test
    host.services = test.services
    host.global_config = global_config
    host.event_manager = event_manager
    host.emitter_registry = EmitterRegistry(event_manager)
    host.plugin_manager = PluginManager(
        plugin_directories=None,
        event_manager=event_manager,
        global_config=global_config,
    )
    host.service_managers = []
    host.environment_plugin_manager = []
    host.execution_environment_plugins = []
    host.test_experiment_dir = str(tmp_path / "experiment")
    host.setup_services()
    return {manager.service_name: manager for manager in host.service_managers}


def render_compose(tmp_path, managers):
    """Render docker-compose.yml for the managers; return it and the output folder."""
    events = EventManager()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = list(managers.values())
    env.initialize(None, out_dir, events, None)

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    env.generate_entrypoint_with_structured_args = write_entrypoint
    with patch("panther.core.docker_builder.DockerBuilder") as builder:
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        env.generate_environment_services(
            paths={
                "output_dir": str(out_dir),
                "log_dir": str(out_dir / "logs"),
                "template_dir": "t",
            },
            timestamp="run_timestamp",
        )
    compose = yaml.safe_load(Path(env.services_network_config_file_path).read_text())
    return compose, out_dir


def start_text():
    """Return the client's start() up to its first event-base call."""
    text = ECHO_CLIENT.read_text()
    begin = text.index("void start(std::string token)")
    end = text.index("evb->runInEventBaseThreadAndWait", begin)
    return text[begin:end]


def prootpath_suffixes():
    """Return each (variable, suffix) the PROOTPATH branch of start() assigns."""
    return re.findall(
        r"(pskSaveFile|pskLoadFile)\s*=\s*std::string\(env_p\)\s*\+\s*"
        r'std::string\("([^"]*)"\)',
        start_text(),
    )


def client_ticket_folder(prootpath):
    """Return the folder the client saves its ticket in, for a PROOTPATH."""
    [suffix] = {suffix for _, suffix in prootpath_suffixes()}
    return str(Path(prootpath + suffix).parent)


def mkdir_folders(dockerfile_text):
    """Return every folder a RUN of the Dockerfile's final stage makes with mkdir.

    Continuation lines are joined first, so a continued line that starts with
    ``from`` (a Python import inside a RUN's quoted script) stays part of its
    RUN. FROM and RUN are then read as Docker reads them: in any case, after
    leading whitespace and followed by any whitespace. Only the RUN lines after
    the last FROM count: a folder made in an earlier stage is not read, even
    when the final stage is built on that stage. shlex reads each RUN's script,
    and a folder is every word after ``mkdir`` up to the next shell operator
    that is not an option.

    The check is lexical, not a build, so it can be wrong both ways. It finds
    no folder (a false red) in a mkdir that a continued RUN places after a
    comment line, in an exec-form RUN (``RUN ["mkdir", ...]``) or in a RUN
    heredoc's body, and a heredoc body line that starts with ``from`` resets
    the stage. It counts a folder (a false green) for a ``mkdir`` word that
    makes nothing, such as ``echo mkdir /x`` or a heredoc body line that
    starts with ``run``, and for a folder a later command removes.

    Args:
        dockerfile_text: The Dockerfile's text.

    Returns:
        The folders, in the order the final stage's RUN lines name them.
    """
    joined = dockerfile_text.replace("\\\n", " ")
    folders = []
    for line in joined.splitlines():
        instruction = INSTRUCTION.match(line)
        if instruction is None:
            continue
        if instruction.group(1).upper() == "FROM":
            folders = []
            continue
        lexer = shlex.shlex(
            line[instruction.end() :], posix=True, punctuation_chars=";&|()"
        )
        lexer.whitespace_split = True
        words = list(lexer)
        for index, word in enumerate(words):
            if word != "mkdir":
                continue
            for argument in words[index + 1 :]:
                if argument[0] in ";&|()":
                    break
                if not argument.startswith("-"):
                    folders.append(argument)
    return folders


def test_the_client_saves_and_loads_its_ticket_at_one_path_under_prootpath():
    assert sorted(variable for variable, _ in prootpath_suffixes()) == [
        "pskLoadFile",
        "pskSaveFile",
    ]
    assert len({suffix for _, suffix in prootpath_suffixes()}) == 1
    assert 'std::getenv("PROOTPATH")' in start_text()


def test_the_compose_file_mounts_the_tests_ticket_folder_where_the_client_saves(
    tmp_path,
):
    managers = build_pair(tmp_path)
    folder = client_ticket_folder(managers["mvfst_client"].environments["PROOTPATH"])

    compose, out_dir = render_compose(tmp_path, managers)

    ticket_dir = str(out_dir.resolve() / "ticket")
    # The template is shared, so every service gets the mount, the server too.
    for name in ("mvfst_server", "mvfst_client"):
        mounts = dict(
            reversed(volume.rsplit(":", 1))
            for volume in compose["services"][name]["volumes"]
        )
        assert mounts.get(folder) == ticket_dir, name
        # picoquic's client keeps its ticket key in /opt/ticket, the same folder.
        assert mounts.get("/opt/ticket") == ticket_dir, name


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_each_image_makes_the_folder_the_client_saves_in(tmp_path, dockerfile):
    managers = build_pair(tmp_path)
    folder = client_ticket_folder(managers["mvfst_client"].environments["PROOTPATH"])

    assert folder in mkdir_folders((MVFST_DIR / dockerfile).read_text())


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_each_image_keeps_making_the_folders_the_compose_file_mounts(dockerfile):
    folders = mkdir_folders((MVFST_DIR / dockerfile).read_text())

    for folder in ("/app/logs", "/opt/certs", "/opt/ticket"):
        assert folder in folders


@pytest.mark.parametrize(
    "final_from",
    [
        pytest.param("FROM ", id="upper-case"),
        pytest.param("from ", id="lower-case"),
        pytest.param("  FROM ", id="indented"),
        pytest.param("FROM\t", id="tab-separated"),
    ],
)
def test_a_folder_made_only_in_a_discarded_stage_is_not_counted(final_from):
    dockerfile_text = DISCARDED_STAGE.format(final_from=final_from)

    assert mkdir_folders(dockerfile_text) == ["/app/logs"]
