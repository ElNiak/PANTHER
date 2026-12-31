"""An observer turned off in observers gets no events.

A real ``with ExperimentManager(...)`` block runs, as ``panther run`` runs it,
and its experiment emitter sends the experiment's events. With
``observers.experiment.enabled`` false no ExperimentObserver is subscribed,
so the event log it writes from those events (``experiment_events.log``) is
not written; with it on, it is. The experiment's reports
(``experiment_summary.json``) come from the experiment manager, not from this
observer, and are written either way.
"""

import logging
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.models.global_config import GlobalConfig
from panther.core.experiment_manager import ExperimentManager
from panther.core.observer.factory import get_observer_factory
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.observer_management import ObserverManagementMixin

EXPERIMENT_OBSERVER_FILE = "experiment_events.log"
REPORT_FILE = "experiment_summary.json"


@contextmanager
def _mock_docker(client):
    """Keep every Docker call on a mock client."""
    errors = MagicMock()
    for name in ("DockerException", "ImageNotFound", "NotFound", "APIError"):
        setattr(errors, name, type(name, (Exception,), {}))
    with patch("panther.core.docker_builder.docker_builder.docker") as docker_mod:
        docker_mod.from_env.return_value = client
        docker_mod.errors = errors
        yield


def _run_experiment(tmp_path, client, experiment_enabled):
    """Run one experiment block; return its logs folder and its ExperimentObserver."""
    EventManager.reset_instance()
    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "outputs")
    config.observers.experiment.enabled = experiment_enabled
    try:
        with _mock_docker(client):
            with ExperimentManager(
                global_config=config, experiment_name="observed"
            ) as manager:
                observer = manager.event_manager.get_observer_by_type(
                    ExperimentObserver
                )
                emitter = manager.experiment_emitter
                emitter.emit_initialized(config={"experiment": "observed"})
                emitter.emit_execution_started(test_count=1)
                # The experiment observer logs this one at INFO, into its file
                emitter.emit_finished_early(reason="stopped by the test")
                logs_dir = Path(manager.logs_dir)
    finally:
        # The factory keeps the last config it was given: give it the defaults back
        get_observer_factory(GlobalConfig())
        EventManager.reset_instance()
    return logs_dir, observer


@pytest.mark.parametrize("experiment_enabled", [True, False])
def test_the_experiment_observer_follows_its_enabled_flag(
    tmp_path, mock_docker_client, experiment_enabled
):
    """Off, no experiment observer is subscribed and its event log is not written."""
    logs_dir, observer = _run_experiment(
        tmp_path, mock_docker_client, experiment_enabled
    )

    assert (observer is not None) is experiment_enabled
    assert (logs_dir / EXPERIMENT_OBSERVER_FILE).exists() is experiment_enabled
    assert (logs_dir / REPORT_FILE).exists()


class _TestCaseObservers(ObserverManagementMixin):
    """A test case's observer part, holding what get_experiment_observer reads."""

    def __init__(self, global_config, event_manager, logger):
        super().__init__()
        self.global_config = global_config
        self.event_manager = event_manager
        self.logger = logger


class _Records(logging.Handler):
    """Keep every record the logger it is attached to handles."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _missing_observer_levels(config, logger_name):
    """Look the experiment observer up in an empty event manager.

    Args:
        config: The global configuration the lookup reads.
        logger_name: Name of the test case's logger.

    Returns:
        The levels of the "No ExperimentObserver" lines the lookup logged.
    """
    EventManager.reset_instance()
    # Its own logger and handler: PANTHER's loggers do not propagate to caplog
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.DEBUG)
    records = _Records()
    logger.addHandler(records)
    case = _TestCaseObservers(config, EventManager.get_instance(), logger)
    try:
        assert case.get_experiment_observer() is None
    finally:
        logger.removeHandler(records)
        EventManager.reset_instance()

    return [
        record.levelno
        for record in records.records
        if "No ExperimentObserver" in record.getMessage()
    ]


@pytest.mark.parametrize(
    "experiment_enabled, level", [(True, logging.WARNING), (False, logging.DEBUG)]
)
def test_a_missing_experiment_observer_warns_only_when_it_is_enabled(
    experiment_enabled, level
):
    """Off in the config, its absence is a DEBUG line; on but absent, a WARNING."""
    config = GlobalConfig()
    config.observers.experiment.enabled = experiment_enabled

    levels = _missing_observer_levels(
        config, f"tests.missing_experiment_observer.{level}"
    )

    assert levels == [level]


def test_a_null_experiment_section_counts_as_disabled(tmp_path):
    """``observers: {experiment: null}`` loads, and the lookup logs a DEBUG line."""
    path = tmp_path / "experiment.yaml"
    path.write_text(
        yaml.dump(
            {
                "observers": {"experiment": None},
                "tests": [
                    {
                        "name": "test1",
                        "network_environment": {"type": "docker_compose"},
                        "services": {
                            "server": {
                                "implementation": {"name": "picoquic", "type": "iut"},
                                "protocol": {
                                    "name": "quic",
                                    "version": "rfc9000",
                                    "role": "server",
                                },
                            }
                        },
                    }
                ],
            }
        )
    )
    config, _ = ConfigurationManager().load_full_config(str(path))
    assert config.observers.experiment is None

    levels = _missing_observer_levels(config, "tests.missing_experiment_observer.null")

    assert levels == [logging.DEBUG]
