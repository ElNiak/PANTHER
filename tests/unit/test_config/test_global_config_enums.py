"""Tests for global_config enums and constraints.

The last class checks that the top-level metrics section starts the
experiment's MetricsCollector, from ``panther run`` and from a web run, with
the experiment manager mocked so nothing is built or started.
"""

import asyncio
import contextlib
import importlib
import importlib.util
import os
from unittest import mock

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.commands.run import run
from panther.config.core.models.global_config import (
    DockerConfig,
    DockerNetworkMode,
    DockerUserMappingConfig,
    ExportFormat,
    FastFailConfig,
    FeatureLogLevelsConfig,
    LoggingConfig,
    LoggingLevel,
    MetricsConfig,
    ProgressConfig,
)
from panther.core.metrics import MetricsCollector
from panther.webapp.services.experiment_service import ExperimentService

# ``panther run`` and a web run import ExperimentManager from experiment_manager
# during the run, so a test that replaces the class patches that module.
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


class TestDockerNetworkModeEnum:
    def test_valid_values(self):
        for val in ["bridge", "host", "none", "overlay"]:
            assert DockerNetworkMode(val).value == val

    def test_invalid_value(self):
        with pytest.raises(ValueError):
            DockerNetworkMode("invalid")

    def test_docker_config_accepts_string(self):
        dc = DockerConfig(network_mode="host")
        assert dc.network_mode == DockerNetworkMode.HOST


class TestExportFormatEnum:
    def test_valid_values(self):
        for val in ["json", "csv", "prometheus"]:
            assert ExportFormat(val).value == val

    def test_metrics_config_accepts_string(self):
        mc = MetricsConfig(export_format="csv")
        assert mc.export_format == ExportFormat.CSV

    def test_metrics_config_refuses_prometheus(self):
        with pytest.raises(ValueError, match="no metrics exporter writes it"):
            MetricsConfig(export_format="prometheus")


class TestFeatureLogLevelsUsesLoggingLevel:
    def test_accepts_valid_level(self):
        flc = FeatureLogLevelsConfig(docker_operations="DEBUG")
        assert flc.docker_operations == LoggingLevel.DEBUG
        # A declared field, not an extra that keeps its raw value
        assert flc.model_extra == {}

    def test_rejects_invalid_level(self):
        with pytest.raises(Exception):
            FeatureLogLevelsConfig(docker_operations="INVALID")

    def test_accepts_trace_in_any_case(self):
        flc = FeatureLogLevelsConfig(service_managers="trace")
        assert flc.service_managers == LoggingLevel.TRACE

    def test_a_declared_feature_level_may_be_trace(self):
        flc = FeatureLogLevelsConfig.model_validate({"docker_operations": "trace"})
        assert flc.to_dict() == {"docker_operations": "TRACE"}

    def test_the_global_level_accepts_trace(self):
        assert LoggingConfig(level="TRACE").level == LoggingLevel.TRACE


class TestGlobalConfigConstraints:
    def test_uid_too_high(self):
        with pytest.raises(Exception):
            DockerUserMappingConfig(custom_uid=70000)

    def test_uid_negative(self):
        with pytest.raises(Exception):
            DockerUserMappingConfig(custom_uid=-1)

    def test_update_interval_too_low(self):
        with pytest.raises(Exception):
            ProgressConfig(update_interval=0.001)

    def test_cascade_threshold_zero(self):
        with pytest.raises(Exception):
            FastFailConfig(timeout_cascade_threshold=0)

    def test_collection_interval_zero(self):
        with pytest.raises(Exception):
            MetricsConfig(collection_interval=0)

    def test_collection_interval_too_high(self):
        with pytest.raises(Exception):
            MetricsConfig(collection_interval=3601)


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


@pytest.fixture
def collectors():
    """Collect the collectors a run started, and stop each after the test."""
    started = []
    yield started
    for collector in started:
        if collector is not None:
            collector.finalize()


def _config_file(tmp_path, metrics=None):
    """Write a one-test configuration, with ``metrics`` as its metrics section."""
    raw = {
        "paths": {"output_dir": str(tmp_path / "outputs")},
        "tests": [QUIC_TEST],
    }
    if metrics is not None:
        raw["metrics"] = metrics
    path = tmp_path / "metrics_section.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


def _passing_manager(manager):
    experiment_manager = manager.return_value.__enter__.return_value
    experiment_manager.run_tests.return_value = True
    experiment_manager.passed_test_count = 1
    experiment_manager.failed_test_count = 0


def _cli_collector(tmp_path, collectors, metrics, *flags):
    """Run ``panther run`` and return the collector it gave the manager."""
    config_file = _config_file(tmp_path, metrics)
    with mock.patch.object(EXPERIMENT_MANAGER_MODULE, "ExperimentManager") as manager:
        _passing_manager(manager)
        result = CliRunner().invoke(
            run,
            [
                "--config",
                str(config_file),
                "--output-dir",
                str(tmp_path / "out"),
                "--metrics-output-dir",
                str(tmp_path / "metrics_state"),
                *flags,
            ],
            obj={},
        )
    called = manager.call_args
    if called is not None:
        collectors.append(called.kwargs.get("metrics_collector"))
    # The CLI's own output says why a run failed before or after the manager
    assert result.exit_code == 0, result.output
    assert called is not None, result.output
    return called.kwargs["metrics_collector"]


def _no_nicegui_timer():
    """Stand in for NiceGUI's timer, where the optional web extra brought it."""
    if importlib.util.find_spec("nicegui") is None:
        return contextlib.nullcontext()
    return mock.patch("nicegui.app.timer", mock.MagicMock())


def _web_collector(tmp_path, collectors, metrics):
    """Run the web service's run and return the collector it gave the manager."""
    config_file = _config_file(tmp_path, metrics)
    service = ExperimentService()
    # The run reads the overrides, so the caller's own must not reach it
    environment = {k: v for k, v in os.environ.items() if k not in OVERRIDES}
    with (
        mock.patch.dict(os.environ, environment, clear=True),
        mock.patch.object(EXPERIMENT_MANAGER_MODULE, "ExperimentManager") as manager,
        _no_nicegui_timer(),
        # The saved observer state would land in the working folder's .nicegui
        mock.patch.object(service, "_save_observer_state"),
    ):
        _passing_manager(manager)
        asyncio.run(service.run_experiment(str(config_file)))
    called = manager.call_args
    if called is not None:
        collectors.append(called.kwargs.get("metrics_collector"))
    # The run's own log lines say why it failed before or after the manager
    assert service.status == "Completed", service.log_lines
    assert called is not None, service.log_lines
    return called.kwargs.get("metrics_collector")


class TestTheMetricsSectionStartsTheCollector:
    def test_the_section_is_off_by_default(self):
        config = MetricsConfig()
        assert config.enabled is False
        assert config.collection_interval == 1
        assert "retention_days" not in MetricsConfig.model_fields
        assert "publish_interval" not in MetricsConfig.model_fields
        assert "export_format" in MetricsConfig.model_fields

    def test_a_disabled_section_starts_no_collector(self, tmp_path, monkeypatch):
        # The class itself is patched, so a collector built or started through
        # any name bound to it is seen
        built = []
        monkeypatch.setattr(
            MetricsCollector,
            "__init__",
            lambda collector, *args, **kwargs: built.append(kwargs),
        )
        monkeypatch.setattr(
            MetricsCollector,
            "start_collection_thread",
            lambda collector, *args, **kwargs: built.append("thread"),
        )
        output_dir = tmp_path / "collector"

        assert MetricsConfig().start_collector("quic", output_dir) is None
        assert built == []
        assert not output_dir.exists()

    def test_an_enabled_section_starts_the_cli_runs_collector(
        self, tmp_path, collectors
    ):
        collector = _cli_collector(
            tmp_path, collectors, {"enabled": True, "collection_interval": 4}
        )

        assert isinstance(collector, MetricsCollector)
        assert collector.collection_interval == 4.0
        assert collector.collection_running is True

    def test_disable_metrics_on_the_command_line_wins(self, tmp_path, collectors):
        collector = _cli_collector(
            tmp_path, collectors, {"enabled": True}, "--disable-metrics"
        )

        assert collector is None

    def test_the_interval_given_on_the_command_line_wins(self, tmp_path, collectors):
        collector = _cli_collector(
            tmp_path,
            collectors,
            {"enabled": True, "collection_interval": 4},
            "--metrics-interval",
            "2",
        )

        assert collector.collection_interval == 2.0

    def test_enable_metrics_starts_a_collector_without_the_section(
        self, tmp_path, collectors
    ):
        collector = _cli_collector(
            tmp_path, collectors, None, "--enable-metrics", "--metrics-interval", "2"
        )

        assert isinstance(collector, MetricsCollector)
        assert collector.collection_interval == 2.0

    def test_no_section_and_no_flag_start_no_collector(self, tmp_path, collectors):
        assert _cli_collector(tmp_path, collectors, None) is None

    def test_an_enabled_section_starts_the_web_runs_collector(
        self, tmp_path, collectors
    ):
        collector = _web_collector(tmp_path, collectors, {"enabled": True})

        assert isinstance(collector, MetricsCollector)
        assert collector.collection_running is True
        # No empty metrics folder beside the experiment folders, which the
        # results page would list as an experiment
        assert not (tmp_path / "outputs" / "metrics").exists()

    def test_a_web_run_without_the_section_starts_no_collector(
        self, tmp_path, collectors
    ):
        assert _web_collector(tmp_path, collectors, None) is None
