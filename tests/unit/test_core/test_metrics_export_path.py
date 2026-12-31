"""The metrics export writes what the metrics section asks for, and copies it.

The real ``ExperimentManager.cleanup`` runs with a real ``MetricsCollector``
and the real exporter. ``metrics.json`` is always written to the experiment
dir's ``metrics/``; the top-level ``metrics.export_format`` csv adds the CSV
files, and json, the default, adds nothing. With
``observers.metrics.export_path`` set, the files written are copied to
``<export_path>/<experiment name>/``, and the copy under the experiment dir
stays. Unset, only the experiment dir gets them. The collector itself makes no
folder.
"""

import json
import logging
from unittest.mock import patch

import pytest

from panther.config.core.models.global_config import ExportFormat, GlobalConfig
from panther.core.docker_builder import DockerBuilder
from panther.core.exceptions.fast_fail import FastFailHandler
from panther.core.experiment_manager import ExperimentManager
from panther.core.metrics.enums import Phase
from panther.core.metrics.metrics_collector import MetricsCollector, MetricType
from panther.core.observer.management.event_manager import EventManager


@pytest.fixture
def no_docker():
    """Keep the Docker cleanup step away from any real daemon."""
    with patch.object(
        DockerBuilder, "get_instance", side_effect=RuntimeError("no Docker here")
    ):
        yield


def _manager(tmp_path, export_path, export_format=ExportFormat.JSON):
    """Make a manager holding only what cleanup reads."""
    logger = logging.getLogger("test_metrics_export_path")
    collector = MetricsCollector(
        experiment_name="export_path_case",
        output_dir=tmp_path / "collector",
        collection_interval=3600,
    )
    collector.record_metric(
        "build_duration", MetricType.TIMING, 3.7, phase=Phase.TEST_EXECUTION
    )
    collector.increment_counter("tests_passed", test_case="quic_handshake")

    EventManager.reset_instance()
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.logger = logger
    manager.fast_fail_handler = FastFailHandler(enabled=True, logger=logger)
    manager.metrics_collector = collector
    manager.experiment_name = "export_path_case"
    manager.experiment_dir = tmp_path / "outputs" / manager.experiment_name
    manager.experiment_dir.mkdir(parents=True)
    manager.global_config = GlobalConfig()
    manager.global_config.observers.metrics.export_path = export_path
    manager.global_config.metrics.export_format = export_format
    manager.event_manager = EventManager.get_instance()
    manager.log_level = logging.INFO
    return manager


def _metrics_files(directory):
    return sorted(p.name for p in directory.iterdir() if p.is_file())


def test_export_path_set_gets_a_copy_and_the_experiment_dir_keeps_its_own(
    tmp_path, no_docker
):
    """Both places hold metrics.json and the same CSV files."""
    export_root = tmp_path / "exported"
    manager = _manager(tmp_path, str(export_root), ExportFormat.CSV)

    manager.cleanup()

    metrics_dir = manager.experiment_dir / "metrics"
    copy_dir = export_root / manager.experiment_name
    assert (metrics_dir / "metrics.json").is_file()
    assert copy_dir.is_dir()
    names = _metrics_files(metrics_dir)
    assert "metrics.json" in names
    assert any(name.endswith(".csv") for name in names)
    assert _metrics_files(copy_dir) == names
    for name in names:
        assert (copy_dir / name).read_bytes() == (metrics_dir / name).read_bytes()
    data = json.loads((copy_dir / "metrics.json").read_text(encoding="utf-8"))
    assert "timing_metrics" in data
    assert manager.fast_fail_handler.error_count == 0


def test_export_path_unset_writes_only_the_experiment_dir(tmp_path, no_docker):
    """With the default None, nothing is written outside the experiment dir."""
    manager = _manager(tmp_path, None)

    manager.cleanup()

    assert (manager.experiment_dir / "metrics" / "metrics.json").is_file()
    # The collector made no folder of its own under its output dir
    assert sorted(p.name for p in tmp_path.iterdir()) == ["outputs"]
    assert manager.fast_fail_handler.error_count == 0


def test_a_json_section_writes_only_metrics_json(tmp_path, no_docker):
    """The default json adds no file beside metrics.json, here or in the copy."""
    export_root = tmp_path / "exported"
    manager = _manager(tmp_path, str(export_root))

    manager.cleanup()

    assert _metrics_files(manager.experiment_dir / "metrics") == ["metrics.json"]
    assert _metrics_files(export_root / manager.experiment_name) == ["metrics.json"]
    assert manager.fast_fail_handler.error_count == 0


def test_a_csv_section_writes_metrics_json_and_the_csv_files(tmp_path, no_docker):
    """The csv format adds the exporter's CSV files beside metrics.json."""
    manager = _manager(tmp_path, None, ExportFormat.CSV)

    manager.cleanup()

    names = _metrics_files(manager.experiment_dir / "metrics")
    assert "metrics.json" in names
    assert [name for name in names if name != "metrics.json"]
    assert all(name.endswith(".csv") for name in names if name != "metrics.json")
    assert manager.fast_fail_handler.error_count == 0
