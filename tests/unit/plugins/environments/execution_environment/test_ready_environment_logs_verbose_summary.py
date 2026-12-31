"""Each execution environment setup call ends with one DEBUG summary of the environment.

The summary is the environment's verbose string: its type, subtype, output
directory and service count. The tests load a picoquic pair that declares strace
and build the managers and the strace environment through the plugin manager as a
test case does. The first test runs strace's real setup_environment for the
server alone. The second drives Docker Compose's real setup of both services,
which sets the environment up once per service. PANTHER's loggers do not
propagate, so the tests attach their own handler to the environment's logger.

Docker is pointed at a dead socket under tmp_path and the Docker builder and
plugin manager singletons start fresh, so no test reaches a Docker daemon.
"""

import contextlib
import logging
import os
from pathlib import Path

import docker
import pytest

from panther.config import ConfigurationManager
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.plugin_manager import PluginManager

CONFIG = """logging:
  level: INFO
tests:
  - name: "set up summary"
    network_environment:
      type: docker_compose
    execution_environment:
      - type: strace
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
        ports:
          - "4443:4443"
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: client
          target: server
    steps:
      wait: 5
"""
SUMMARY_PREFIX = "Execution environment set up: StraceEnvironment("
SERVICE_NAMES_PREFIX = "Service names: "


class _Records(logging.Handler):
    """Keep every record the environment's logger emits."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _logger_levels():
    """Return the level of the root logger and of every logger created so far."""
    loggers = [logging.getLogger()] + [
        logger
        for logger in logging.Logger.manager.loggerDict.values()
        if isinstance(logger, logging.Logger)
    ]
    return {logger: logger.level for logger in loggers}


def _restore_logger_levels(levels):
    """Set each logger in ``levels`` back to its recorded level."""
    for logger, level in levels.items():
        if logger.level != level:
            logger.setLevel(level)


@pytest.fixture
def dead_docker(tmp_path, monkeypatch):
    """Point Docker at a dead socket and record the host each Docker client sees.

    The Docker builder sets three Docker variables process-wide; setting them here
    first lets monkeypatch restore them. The Docker builder, plugin manager and
    event manager singletons are reset before and after the test, so the builder
    creates its client in this test and no environment built here stays
    subscribed to the process-wide event manager.

    The tests also run Docker CLI commands: the Docker builder's Buildx check
    runs ``docker buildx version`` in both tests, and in the compose test the
    port manager's check for stale containers runs ``docker ps -a``. Those
    commands reach the dead socket through DOCKER_HOST alone; the from_env
    record does not check them.

    A run changes logger levels process-wide: the Docker builder sets the docker
    and requests loggers to DEBUG. The level of every logger that exists before
    the test, the root logger included, is set back after it, even when a
    singleton reset fails. Each singleton reset runs even when an earlier one
    fails. A logger the test creates keeps the level its creator gave it.
    """
    levels = _logger_levels()
    dead_host = f"unix://{tmp_path}/no-docker.sock"
    monkeypatch.setenv("DOCKER_HOST", dead_host)
    for name in ("DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE"):
        monkeypatch.setenv(name, "1")
    hosts = []
    from_env = docker.from_env

    def recording_from_env(*args, **kwargs):
        hosts.append(os.environ.get("DOCKER_HOST"))
        return from_env(*args, **kwargs)

    monkeypatch.setattr(docker, "from_env", recording_from_env)
    DockerBuilder.reset_singleton()
    PluginManager.reset_singleton()
    EventManager.reset_instance()
    yield {"dead_host": dead_host, "hosts": hosts}
    _tear_down(levels)


def _tear_down(levels):
    """Reset the three singletons, then set the loggers back to ``levels``.

    Each step runs even when an earlier one raises; the first error raised
    surfaces once every step has run.
    """
    # An exit stack runs its callbacks last in, first out, and runs each one
    # even when a later-registered callback raised: the resets run in the
    # order Docker builder, plugin manager, event manager, then the levels.
    with contextlib.ExitStack() as teardown:
        teardown.callback(_restore_logger_levels, levels)
        teardown.callback(EventManager.reset_instance)
        teardown.callback(PluginManager.reset_singleton)
        teardown.callback(DockerBuilder.reset_singleton)


def test_teardown_runs_every_step_when_the_docker_builder_reset_fails(monkeypatch):
    calls = []
    resets = {
        "docker_builder": (DockerBuilder, "reset_singleton"),
        "plugin_manager": (PluginManager, "reset_singleton"),
        "event_manager": (EventManager, "reset_instance"),
    }
    for name, (cls, method) in resets.items():
        real = getattr(cls, method)

        def recording(name=name, real=real):
            calls.append(name)
            real()
            if name == "docker_builder":
                raise RuntimeError("the Docker builder reset failed")

        monkeypatch.setattr(cls, method, staticmethod(recording))
    root = logging.getLogger()
    level = root.level
    levels = _logger_levels()
    root.setLevel(logging.CRITICAL if level != logging.CRITICAL else logging.DEBUG)

    try:
        with pytest.raises(RuntimeError, match="the Docker builder reset failed"):
            _tear_down(levels)
        restored = root.level
    finally:
        root.setLevel(level)

    assert calls == ["docker_builder", "plugin_manager", "event_manager"]
    assert restored == level


@pytest.fixture
def picoquic_pair_with_strace(tmp_path, monkeypatch, dead_docker):
    """Return the loaded test, both services' managers, the strace environment and more.

    HOME points into tmp_path, so the plugin manager's caches stay out of the
    user's home directory.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    config_file = tmp_path / "config.yaml"
    config_file.write_text(CONFIG)
    global_config, experiment = ConfigurationManager().load_full_config(
        str(config_file)
    )
    event_manager = EventManager()
    plugin_manager = PluginManager(
        plugin_directories=None,
        event_manager=event_manager,
        global_config=global_config,
    )
    test = experiment.tests[0]
    manifest = plugin_manager.plugin_catalog.catalog.get("iut:picoquic")
    managers = {}
    for name in ("server", "client"):
        service = test.services[name]
        manager = plugin_manager.create_service_manager(
            protocol=service.protocol,
            implementation=service.implementation,
            implementation_dir=Path(manifest.file_path),
            service_config_to_test=service,
            event_manager=event_manager,
            emitter_registry=None,
            global_config=global_config,
            experiment_context=None,
        )
        manager.service_name = name
        managers[name] = manager
    output_dir = tmp_path / "exec"
    environment = plugin_manager.create_environment_manager(
        environment=test.execution_environment[0].type,
        test_config=test,
        environment_dir=output_dir,
        output_dir=output_dir,
        event_manager=event_manager,
    )
    # The builder made its Docker client while the managers were built, and
    # only through the dead socket.
    assert dead_docker["hosts"]
    assert set(dead_docker["hosts"]) == {dead_docker["dead_host"]}
    return {
        "test": test,
        "managers": managers,
        "environment": environment,
        "event_manager": event_manager,
        "global_config": global_config,
        "plugin_manager": plugin_manager,
        "output_dir": output_dir,
        "run_dir": tmp_path / "run",
    }


@pytest.fixture
def environment_records(picoquic_pair_with_strace):
    """Collect the environment logger's records at DEBUG, then restore the logger."""
    logger = picoquic_pair_with_strace["environment"].logger
    handler = _Records()
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield handler.records
    logger.removeHandler(handler)
    logger.setLevel(level)


def _summary_items(summary):
    """Return the summary's lines without their indentation or trailing comma."""
    return {line.strip().rstrip(",") for line in summary.getMessage().splitlines()}


def test_setup_logs_one_summary_of_the_environment(
    picoquic_pair_with_strace, environment_records
):
    setup = picoquic_pair_with_strace
    setup["environment"].setup_environment(
        services_managers=[setup["managers"]["server"]],
        test_config=setup["test"],
        global_config=setup["global_config"],
        timestamp="ts1",
        plugin_manager=setup["plugin_manager"],
    )

    summaries = [
        record
        for record in environment_records
        if record.getMessage().startswith(SUMMARY_PREFIX)
    ]
    assert len(summaries) == 1
    [summary] = summaries
    assert summary.levelno == logging.DEBUG
    items = _summary_items(summary)
    output_dir = setup["output_dir"].resolve()
    for item in (
        "type=execution_environment",
        "subtype=strace",
        "services=1",
        f"output_dir={output_dir}",
    ):
        assert item in items
    # The summary is the last record of the setup: it follows strace's own setup.
    assert environment_records[-1] is summary
    # The summary replaces the bare line that only named the class on entry.
    assert not [
        record
        for record in environment_records
        if "setup_environment called for" in record.getMessage()
    ]


def test_compose_sets_the_environment_up_once_per_service(
    picoquic_pair_with_strace, environment_records, dead_docker
):
    setup = picoquic_pair_with_strace
    run_dir = setup["run_dir"]
    run_dir.mkdir()
    compose = setup["plugin_manager"].create_environment_manager(
        environment="docker_compose",
        test_config=setup["test"],
        environment_dir=run_dir,
        output_dir=run_dir,
        event_manager=setup["event_manager"],
    )
    compose.initialize(
        setup["test"], str(run_dir), setup["event_manager"], setup["global_config"]
    )
    compose.setup_environment(
        services_managers=[setup["managers"]["server"], setup["managers"]["client"]],
        test_config=setup["test"],
        global_config=setup["global_config"],
        timestamp="ts1",
        plugin_manager=setup["plugin_manager"],
        execution_environment=[setup["environment"]],
    )

    # Each service's setup call names its one service, then ends with a summary
    # that counts that one service; the server is set up before the client.
    sequence = [
        record
        for record in environment_records
        if record.getMessage().startswith((SERVICE_NAMES_PREFIX, SUMMARY_PREFIX))
    ]
    assert len(sequence) == 4
    assert [record.getMessage() for record in sequence[0::2]] == [
        "Service names: ['server']",
        "Service names: ['client']",
    ]
    for summary in sequence[1::2]:
        assert summary.getMessage().startswith(SUMMARY_PREFIX)
        assert summary.levelno == logging.DEBUG
        assert "services=1" in _summary_items(summary)
    assert set(dead_docker["hosts"]) == {dead_docker["dead_host"]}
