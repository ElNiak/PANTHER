"""A web run loads its global settings as ``panther run`` does.

``ExperimentService.run_experiment`` hands the experiment manager the global
configuration that ``load_full_config``, the loader ``panther run`` calls, builds
from the same file.  A file that leaves global sections out starts on their
defaults; ``version``, ``fast_fail`` and the environment variables that override
global settings count; a section set to null is refused; and an unknown key
inside a section is warned about.  The run's name is the one the file gives, or
``web_experiment``.

Each run here loads a real file through a real configuration manager.  The
experiment manager is replaced, so nothing is built or started.
"""

import asyncio
import importlib
import importlib.util
import logging
from unittest import mock

import pytest
import yaml

from panther.config.core import manager as config_manager
from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.plugins.plugin_manager import PluginManager
from panther.webapp.services.experiment_service import ExperimentService

# A web run imports ExperimentManager from experiment_manager during the run, so a
# test that replaces the class patches that module.
EXPERIMENT_MANAGER_MODULE = importlib.import_module("panther.core.experiment_manager")

#: Every environment variable that overrides a global setting.
OVERRIDES = (
    "PANTHER_LOG_LEVEL",
    "PANTHER_OUTPUT_DIR",
    "PANTHER_PLUGIN_DIR",
    "PANTHER_BUILD_IMAGES",
    "PANTHER_FAST_FAIL",
    "PANTHER_LOG_COLORS",
    "PANTHER_METRICS_ENABLED",
)

QUIC_TEST = {
    "name": "handshake",
    "network_environment": {"type": "docker_compose"},
    "services": {
        "server": {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "role": "server"},
        },
        "client": {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "role": "client", "target": "server"},
        },
    },
}


class _RecordList(logging.Handler):
    """Keep every record a logger passes, at any level."""

    def __init__(self):
        super().__init__(logging.NOTSET)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def loader(tmp_path, monkeypatch):
    """Give the process one fresh configuration manager, and return it.

    The run gets its own HOME, plugin manager and Docker builder, and an
    environment that overrides no global setting.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    for name in OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()
    shared = config_manager.ConfigurationManager()
    monkeypatch.setattr(config_manager, "get_config_manager", lambda: shared)
    yield shared
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()


@pytest.fixture
def web_run(loader, monkeypatch):
    """Return a function that runs a file from the web.

    It returns the service and the mocked ExperimentManager class, whose run
    passes one test.
    """
    # An install without the optional web extra has no timer to replace
    if importlib.util.find_spec("nicegui") is not None:
        monkeypatch.setattr("nicegui.app.timer", mock.MagicMock())

    def run(config_path):
        service = ExperimentService()
        # The saved observer state would land in the working folder's .nicegui
        monkeypatch.setattr(service, "_save_observer_state", mock.MagicMock())
        with mock.patch.object(
            EXPERIMENT_MANAGER_MODULE, "ExperimentManager"
        ) as manager_class:
            manager = manager_class.return_value.__enter__.return_value
            manager.run_tests.return_value = True
            manager.passed_test_count = 1
            manager.failed_test_count = 0
            asyncio.run(service.run_experiment(config_path))
        return service, manager_class

    return run


@pytest.fixture
def config_warnings():
    """Collect the warnings of the 'panther.config' logger.

    PANTHER's logging setup can turn the logger's propagation off, so the
    records are read from a handler of its own; the logger's level and disabled
    flag are put back afterwards.
    """
    logger = logging.getLogger("panther.config")
    records = _RecordList()
    saved_level, saved_disabled = logger.level, logger.disabled
    logger.setLevel(logging.DEBUG)
    logger.disabled = False
    logger.addHandler(records)
    try:
        yield lambda: [
            record.getMessage()
            for record in records.records
            if record.levelno == logging.WARNING
        ]
    finally:
        logger.removeHandler(records)
        logger.setLevel(saved_level)
        logger.disabled = saved_disabled


def _write_config(tmp_path, **global_sections):
    """Write a one-test experiment file with the given global sections."""
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump({**global_sections, "tests": [QUIC_TEST]}))
    return str(path)


def _given_global_config(service, manager_class):
    """Return the global configuration a completed run gave the manager."""
    # The run's own log lines say why it failed before or after the manager
    assert service.status == "Completed", service.log_lines
    manager_class.assert_called_once()
    return manager_class.call_args.kwargs["global_config"]


def test_a_file_with_tests_only_runs_on_the_defaults(tmp_path, loader, web_run):
    config_path = _write_config(tmp_path)

    given = _given_global_config(*web_run(config_path))

    assert given == GlobalConfig()
    assert given == loader.load_full_config(config_path)[0]


def test_the_files_fast_fail_section_and_version_count(tmp_path, loader, web_run):
    config_path = _write_config(
        tmp_path,
        version="2.0",
        fast_fail={"enabled": False},
        progress={},
        observers={},
    )

    given = _given_global_config(*web_run(config_path))

    assert given.version == "2.0"
    assert given.fast_fail.enabled is False
    assert given == loader.load_full_config(config_path)[0]


def test_an_environment_variable_overrides_the_file(tmp_path, monkeypatch, web_run):
    config_path = _write_config(
        tmp_path, fast_fail={"enabled": True}, progress={}, observers={}
    )
    monkeypatch.setenv("PANTHER_FAST_FAIL", "false")

    given = _given_global_config(*web_run(config_path))

    assert given.fast_fail.enabled is False


@pytest.mark.parametrize(
    ("metadata", "name"),
    [({"author": "x"}, "web_experiment"), ({"name": "handshakes"}, "handshakes")],
    ids=["no-name", "named"],
)
def test_the_run_takes_the_name_the_file_gives(tmp_path, web_run, metadata, name):
    config_path = _write_config(tmp_path, metadata=metadata, progress={}, observers={})

    service, manager_class = web_run(config_path)

    assert service.status == "Completed", service.log_lines
    assert manager_class.call_args.kwargs["experiment_name"] == name


@pytest.mark.parametrize("section", list(GlobalConfig.model_fields))
def test_a_null_global_section_is_refused_by_name(tmp_path, loader, web_run, section):
    sections = {"progress": {}, "observers": {}, section: None}
    config_path = _write_config(tmp_path, **sections)

    service, manager_class = web_run(config_path)

    # Pydantic names the refused field on a line of its own
    assert service.status.startswith("Error: ")
    assert f"\n{section}\n" in service.status
    manager_class.assert_not_called()
    with pytest.raises(ValueError, match=f"\n{section}\n"):
        loader.load_full_config(config_path)


def test_an_unknown_key_inside_a_section_is_warned(tmp_path, web_run, config_warnings):
    config_path = _write_config(
        tmp_path, docker={"use_buildz": True}, progress={}, observers={}
    )

    _given_global_config(*web_run(config_path))

    (warning,) = config_warnings()
    assert "global config section 'docker'" in warning
    assert "use_buildz" in warning
