"""``observers.experiment.generate_report`` switches the Markdown report off.

Set to false, the experiment writes no ``EXPERIMENT_REPORT.md``; its
``experiment_summary.json`` is always written, because the web UI reads it.
The switch is read where the experiment generates its reports, during the real
``ExperimentManager.cleanup``, which runs here on a manager made with
``__new__`` holding what cleanup reads. Docker is kept away from any daemon.
"""

import logging
from unittest.mock import patch

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder import DockerBuilder
from panther.core.exceptions.fast_fail import FastFailHandler
from panther.core.experiment_manager import ExperimentManager
from panther.core.metrics.metrics_collector import MetricsCollector
from panther.core.observer.management.event_manager import EventManager
from panther.core.reporting.experiment_reporter import ExperimentReporter

REPORT = "EXPERIMENT_REPORT.md"
SUMMARY = "experiment_summary.json"


@pytest.fixture
def no_docker():
    """Keep the Docker cleanup step away from any real daemon."""
    with patch.object(
        DockerBuilder, "get_instance", side_effect=RuntimeError("no Docker here")
    ):
        yield


def run_cleanup(tmp_path, global_config):
    """Run the real cleanup on a manager holding what cleanup reads.

    Args:
        tmp_path: The test's temporary directory.
        global_config: The configuration the manager holds.

    Returns:
        The experiment directory the cleanup wrote into.
    """
    EventManager.reset_instance()
    logger = logging.getLogger("test_report_generation_switch")
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.logger = logger
    manager.fast_fail_handler = FastFailHandler(enabled=True, logger=logger)
    manager.metrics_collector = MetricsCollector(
        experiment_name="report_switch",
        output_dir=tmp_path / "collector",
        collection_interval=3600,
    )
    manager.experiment_name = "report_switch"
    manager.experiment_dir = tmp_path / "experiment"
    manager.experiment_dir.mkdir(parents=True, exist_ok=True)
    manager.global_config = global_config
    manager.event_manager = EventManager.get_instance()

    manager.cleanup()

    return manager.experiment_dir


def test_generate_report_false_skips_the_markdown_report(tmp_path, no_docker):
    config = GlobalConfig(observers={"experiment": {"generate_report": False}})

    experiment_dir = run_cleanup(tmp_path, config)

    assert (experiment_dir / SUMMARY).is_file()
    assert not (experiment_dir / REPORT).exists()


def test_the_default_writes_both_reports(tmp_path, no_docker):
    experiment_dir = run_cleanup(tmp_path, GlobalConfig())

    assert (experiment_dir / SUMMARY).is_file()
    assert (experiment_dir / REPORT).is_file()


def test_the_reporter_without_markdown_writes_only_the_summary(tmp_path):
    reporter = ExperimentReporter(tmp_path, "report_switch")

    results = reporter.generate_reports(include_markdown=False)

    assert results == {"json": True}
    assert sorted(p.name for p in tmp_path.iterdir()) == [SUMMARY]
