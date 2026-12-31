"""Smoke tests for webapp service layer."""

import os
from collections import deque

import pytest


class TestPluginService:
    def test_instantiation(self):
        from panther.webapp.services.plugin_service import PluginService

        svc = PluginService()
        assert svc._plugins_cache is None

    def test_list_plugins_returns_list(self):
        from panther.webapp.services.plugin_service import PluginService

        svc = PluginService()
        plugins = svc.list_plugins()
        assert isinstance(plugins, list)

    def test_list_plugins_caches(self):
        from panther.webapp.services.plugin_service import PluginService

        svc = PluginService()
        # Pre-seed the cache to test the caching code path directly,
        # without running plugin discovery.
        sentinel = []
        svc._plugins_cache = sentinel
        first = svc.list_plugins()
        second = svc.list_plugins()
        assert first is second
        assert first is sentinel

    def test_get_plugin_detail_missing(self):
        from panther.webapp.services.plugin_service import PluginService

        svc = PluginService()
        assert svc.get_plugin_detail("nonexistent_plugin_xyz") is None


class TestConfigService:
    def test_instantiation(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        assert svc is not None

    def test_get_default_yaml(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        yaml_content = svc.get_default_yaml()
        assert isinstance(yaml_content, str)
        assert len(yaml_content) > 100
        assert "tests:" in yaml_content or "logging:" in yaml_content

    def test_validate_yaml_valid(self, sample_yaml):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        result = svc.validate_yaml(sample_yaml)
        assert result is None

    def test_validate_yaml_invalid_syntax(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        result = svc.validate_yaml("  - invalid:\n    yaml: [")
        assert result is not None
        assert "syntax" in result.lower() or "error" in result.lower()

    def test_validate_yaml_missing_tests(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        result = svc.validate_yaml("logging:\n  level: INFO\n")
        assert result is not None
        assert "tests" in result.lower()

    @pytest.mark.parametrize(
        "tests, message",
        [
            ("[1]", "tests[0] must be a mapping"),
            ("[just a string]", "tests[0] must be a mapping"),
            ("[null]", "tests[0] must be a mapping"),
            ("[[]]", "tests[0] must be a mapping"),
            ("[{name: t}, 1, null]", "tests[1] must be a mapping"),
        ],
        ids=["a-number", "a-string", "null", "an-empty-list", "the-second-of-three"],
    )
    def test_validate_yaml_names_the_first_test_that_is_not_a_mapping(
        self, tests, message
    ):
        """A tests entry that is not a mapping is refused by its index."""
        from panther.webapp.services.config_service import ConfigService

        assert ConfigService().validate_yaml(f"tests: {tests}\n") == message

    @pytest.mark.parametrize(
        "metadata",
        ["foo", "[a, b]", "''", "false", "[]", "0"],
        ids=["a-string", "a-list", "an-empty-string", "false", "an-empty-list", "zero"],
    )
    def test_validate_yaml_refuses_a_metadata_that_is_not_a_mapping(self, metadata):
        """A metadata neither a mapping nor null is refused, a falsy one too."""
        from panther.webapp.services.config_service import ConfigService

        result = ConfigService().validate_yaml(
            f"tests: [{{name: t}}]\nmetadata: {metadata}\n"
        )
        assert result == "'metadata' must be a mapping"

    @pytest.mark.parametrize(
        "text, message",
        [
            ("metadata: foo\n", "Config must contain a 'tests' section"),
            ("metadata: foo\ntests: [1]\n", "tests[0] must be a mapping"),
        ],
        ids=["no-tests", "a-test-that-is-a-number"],
    )
    def test_validate_yaml_names_a_fault_in_tests_before_one_in_metadata(
        self, text, message
    ):
        """With both sections at fault, the message is the one about tests."""
        from panther.webapp.services.config_service import ConfigService

        assert ConfigService().validate_yaml(text) == message

    def test_validate_yaml_names_a_bad_log_level_before_a_bad_test_entry(self):
        """With a bad log level and a bad test entry, the log level is named."""
        from panther.webapp.services.config_service import ConfigService

        result = ConfigService().validate_yaml(
            "logging: {level: NOT_A_LEVEL}\ntests: [1]\n"
        )
        assert result.startswith("Config validation error: ")

    @pytest.mark.parametrize(
        "text",
        [
            "tests: [{name: t}]\n",
            "tests: [{}, {name: t}]\n",
            "tests: [{name: t}]\nmetadata: null\n",
            "tests: [{name: t}]\nmetadata: {}\n",
            "tests: [{name: t}]\nmetadata: {name: m}\n",
        ],
        ids=[
            "no-metadata",
            "an-empty-test-mapping",
            "null-metadata",
            "an-empty-metadata-mapping",
            "a-metadata-mapping",
        ],
    )
    def test_validate_yaml_takes_mappings_and_a_null_or_missing_metadata(self, text):
        """Test entries that are mappings pass, and so does a null metadata."""
        from panther.webapp.services.config_service import ConfigService

        assert ConfigService().validate_yaml(text) is None

    def test_yaml_to_dict(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        data = svc.yaml_to_dict("key: value\nlist:\n  - a\n  - b\n")
        assert data == {"key": "value", "list": ["a", "b"]}

    def test_yaml_to_dict_invalid(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        assert svc.yaml_to_dict("  [invalid yaml") is None

    @pytest.mark.parametrize(
        "value",
        ["2024-02-30", "!!int ten"],
        ids=["a-date-that-does-not-exist", "a-tagged-integer-that-is-a-word"],
    )
    def test_validate_yaml_refuses_a_value_the_parser_cannot_build(self, value):
        """PyYAML raises a plain ValueError for it; the check names a YAML error."""
        from panther.webapp.services.config_service import ConfigService

        result = ConfigService().validate_yaml(f"tests: [{{name: t}}]\nwhen: {value}\n")
        assert result.startswith("YAML syntax error: ")

    @pytest.mark.parametrize(
        "value",
        ["2024-02-30", "!!int ten"],
        ids=["a-date-that-does-not-exist", "a-tagged-integer-that-is-a-word"],
    )
    def test_yaml_to_dict_returns_none_for_a_value_it_cannot_build(self, value):
        """The parser's plain ValueError gives None, as a syntax error does."""
        from panther.webapp.services.config_service import ConfigService

        assert ConfigService().yaml_to_dict(f"when: {value}\n") is None


class TestResultsService:
    def test_empty_output_dir(self, tmp_path):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(tmp_path))
        assert svc.list_experiments() == []
        assert svc.count_experiments() == 0

    def test_nonexistent_output_dir(self, tmp_path):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(tmp_path / "does_not_exist"))
        assert svc.list_experiments() == []

    def test_list_experiments_with_data(self, output_dir):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(output_dir))
        experiments = svc.list_experiments()
        assert len(experiments) == 1
        assert experiments[0]["name"] == "2026-01-15_10-00-00"
        assert experiments[0]["status"] == "completed"
        assert experiments[0]["date"] == "2026-01-15"
        assert experiments[0]["test_count"] == 2

    def test_get_experiment_detail(self, output_dir):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(output_dir))
        detail = svc.get_experiment_detail("2026-01-15_10-00-00")
        assert detail is not None
        assert detail["name"] == "2026-01-15_10-00-00"
        assert detail["log_content"] is not None
        assert "core_summary" in detail
        assert detail["report_content"] is not None

    def test_get_experiment_detail_missing(self, output_dir):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(output_dir))
        assert svc.get_experiment_detail("nonexistent") is None

    def test_get_experiment_summary(self, output_dir):
        """Test StatusCollector integration."""
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(output_dir))
        experiments = svc.list_experiments()
        assert len(experiments) > 0
        exp_path = experiments[0]["path"]
        summary = svc.get_experiment_summary(exp_path)
        # StatusCollector should return a dict (may be minimal since test data is sparse)
        assert summary is None or isinstance(summary, dict)

    def test_get_aggregate_stats(self, output_dir):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(output_dir))
        experiments = svc.list_experiments()
        exp_path = experiments[0]["path"]
        stats = svc.get_aggregate_stats(exp_path)
        assert "total" in stats
        assert "passed" in stats
        assert "failed" in stats
        assert "success_rate" in stats

    def test_get_service_health_empty(self, tmp_path):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(tmp_path))
        result = svc.get_service_health(str(tmp_path))
        assert result == []

    def test_get_experiment_summary_missing(self, tmp_path):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(tmp_path))
        result = svc.get_experiment_summary(str(tmp_path / "nonexistent"))
        assert result is None or isinstance(result, dict)

    def test_get_experiment_detail_fallback(self, tmp_path):
        """Test that get_experiment_detail falls back to StatusCollector when no JSON."""
        from panther.webapp.services.results import ResultsService

        # Create experiment dir WITHOUT experiment_summary.json (single-level)
        exp_dir = tmp_path / "2026-01-15_10-00-00_fallback"
        exp_dir.mkdir()
        (exp_dir / "experiment.log").write_text(
            "2026-01-15 10:00:00 INFO: Started\n2026-01-15 10:05:00 INFO: Done\n"
        )

        svc = ResultsService(str(tmp_path))
        detail = svc.get_experiment_detail("2026-01-15_10-00-00_fallback")
        assert detail is not None

    def test_list_tests(self, output_dir):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(output_dir))
        experiments = svc.list_experiments()
        exp_path = experiments[0]["path"]
        tests = svc.list_tests(exp_path)
        assert len(tests) == 2
        assert tests[0]["name"] == "0_test_basic"
        assert tests[0]["status"] == "passed"
        assert tests[0]["has_events"] is True
        assert tests[0]["service_count"] == 1

    def test_get_test_detail(self, output_dir):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(output_dir))
        experiments = svc.list_experiments()
        exp_path = experiments[0]["path"]
        detail = svc.get_test_detail(exp_path, "0_test_basic")
        assert detail is not None
        assert len(detail["services"]) == 1
        assert detail["services"][0]["service_name"] == "picoquic_server"
        assert detail["analysis"] is not None

    def test_get_test_events(self, output_dir):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(output_dir))
        experiments = svc.list_experiments()
        exp_path = experiments[0]["path"]
        events = svc.get_test_events(exp_path, "0_test_basic")
        assert len(events) == 2
        assert events[0]["event_type"] == "test.started"

    def test_get_service_logs(self, output_dir):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(output_dir))
        experiments = svc.list_experiments()
        exp_path = experiments[0]["path"]
        logs = svc.get_service_logs(exp_path, "0_test_basic", "picoquic_server")
        assert "compile" in logs
        assert logs["compile"]["stdout"] is not None

    def test_get_analysis_results(self, output_dir):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(output_dir))
        experiments = svc.list_experiments()
        exp_path = experiments[0]["path"]
        analysis = svc.get_analysis_results(exp_path, "0_test_basic")
        assert analysis is not None
        assert "analysis_results" in analysis

    def test_count_tests(self, output_dir):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(output_dir))
        experiments = svc.list_experiments()
        assert experiments[0]["test_count"] == 2

    def test_list_tests_no_summary(self, tmp_path):
        """list_tests falls back to filesystem scan when no summary JSON."""
        from panther.webapp.services.results import ResultsService

        exp_dir = tmp_path / "2026-01-15_10-00-00"
        exp_dir.mkdir()
        test_dir = exp_dir / "test_a"
        test_dir.mkdir()
        (test_dir / "test.log").write_text("log")

        svc = ResultsService(str(tmp_path))
        tests = svc.list_tests(str(exp_dir))
        assert len(tests) == 1
        assert tests[0]["name"] == "test_a"
        assert tests[0]["status"] == "unknown"


class TestConfigServiceValidationRules:
    """Test the enhanced service validation rules in validate_config_detailed."""

    def _make_config(self, services):
        """Build a minimal config dict with given services."""
        return {
            "tests": [
                {
                    "name": "Test1",
                    "network_environment": {"type": "docker_compose"},
                    "services": services,
                }
            ]
        }

    def test_single_service_returns_error(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        data = self._make_config(
            {
                "server": {
                    "implementation": {"name": "picoquic", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                }
            }
        )
        errors = svc.validate_config_detailed(data)
        error_msgs = [e.message for e in errors if e.severity == "error"]
        assert any("at least 2 services" in m.lower() for m in error_msgs)

    def test_no_tester_returns_warning(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        data = self._make_config(
            {
                "client": {
                    "implementation": {"name": "picoquic", "type": "iut"},
                    "protocol": {"name": "quic", "role": "client", "target": "server"},
                },
                "server": {
                    "implementation": {"name": "nginx", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                },
            }
        )
        errors = svc.validate_config_detailed(data)
        warning_msgs = [e.message for e in errors if e.severity == "warning"]
        assert any("tester service" in m.lower() for m in warning_msgs)

    def test_no_iut_returns_warning(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        data = self._make_config(
            {
                "t1": {
                    "implementation": {"name": "ivy", "type": "testers"},
                    "protocol": {"name": "quic", "role": "client", "target": "t2"},
                },
                "t2": {
                    "implementation": {"name": "ivy", "type": "testers"},
                    "protocol": {"name": "quic", "role": "server"},
                },
            }
        )
        errors = svc.validate_config_detailed(data)
        warning_msgs = [e.message for e in errors if e.severity == "warning"]
        assert any("iut service" in m.lower() for m in warning_msgs)

    def test_missing_role_counterpart_warning(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        data = self._make_config(
            {
                "s1": {
                    "implementation": {"name": "picoquic", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                },
                "s2": {
                    "implementation": {"name": "ivy", "type": "testers"},
                    "protocol": {"name": "quic", "role": "server"},
                },
            }
        )
        errors = svc.validate_config_detailed(data)
        warning_msgs = [e.message for e in errors if e.severity == "warning"]
        assert any("no client" in m for m in warning_msgs)

    def test_client_without_target_warning(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        data = self._make_config(
            {
                "client": {
                    "implementation": {"name": "picoquic", "type": "iut"},
                    "protocol": {"name": "quic", "role": "client"},
                },
                "server": {
                    "implementation": {"name": "ivy", "type": "testers"},
                    "protocol": {"name": "quic", "role": "server"},
                },
            }
        )
        errors = svc.validate_config_detailed(data)
        error_msgs = [e.message for e in errors if e.severity == "error"]
        assert any("must specify a target" in m.lower() for m in error_msgs)

    def test_valid_config_minimal_issues(self):
        from panther.webapp.services.config_service import ConfigService

        svc = ConfigService()
        data = self._make_config(
            {
                "server": {
                    "implementation": {"name": "picoquic", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                },
                "client": {
                    "implementation": {"name": "panther_ivy", "type": "testers"},
                    "protocol": {"name": "quic", "role": "client", "target": "server"},
                },
            }
        )
        # A wait longer than the tester's 120 s timeout, so the build has no
        # short-wait warning to report.
        data["tests"][0]["steps"] = {"wait": 300}
        errors = svc.validate_config_detailed(data)
        # Should have no errors and no warnings
        assert not any(e.severity == "error" for e in errors)
        assert not any(e.severity == "warning" for e in errors)


class TestExperimentService:
    def test_singleton(self):
        from panther.webapp.services.experiment_service import get_experiment_service

        svc1 = get_experiment_service()
        svc2 = get_experiment_service()
        assert svc1 is svc2

    def test_initial_state(self):
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        assert svc.status == "Idle"
        assert svc.is_running is False
        assert svc.log_lines == []
        assert svc.config_path == ""

    def test_register_unregister_callbacks(self):
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        log_cb = lambda line: None
        status_cb = lambda s: None

        svc.register_callbacks(log_cb, status_cb)
        assert log_cb in svc._log_callbacks
        assert status_cb in svc._status_callbacks

        svc.unregister_callbacks(log_cb, status_cb)
        assert log_cb not in svc._log_callbacks
        assert status_cb not in svc._status_callbacks

    def test_unregister_nonexistent_callback(self):
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        # Should not raise
        svc.unregister_callbacks(lambda x: None, lambda x: None)

    def test_emit_log(self):
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        received = []
        svc.register_callbacks(lambda line: received.append(line), lambda s: None)

        svc._emit_log("test message")
        assert svc.log_lines == ["test message"]
        assert received == ["test message"]

    def test_emit_status(self):
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        received = []
        svc.register_callbacks(lambda line: None, lambda s: received.append(s))

        svc._emit_status("Running")
        assert svc.status == "Running"
        assert received == ["Running"]

    def test_stop_sets_flag(self):
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        svc.stop()
        assert svc._stop_requested is True

    def test_log_buffer_default(self):
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        assert svc._max_log_lines == 10000

    def test_log_buffer_capped(self):
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        svc._log_lines = deque(maxlen=10)
        for i in range(25):
            svc._emit_log(f"line {i}")
        assert len(svc._log_lines) == 10
        assert svc._log_lines[0] == "line 15"
        assert svc._log_lines[-1] == "line 24"


class TestResultsServiceCaching:
    def test_get_experiment_summary_cached(self, tmp_path):
        """Second call to get_experiment_summary should use cache."""
        from unittest.mock import MagicMock, patch

        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(tmp_path))
        original_summary = {"status": "completed", "tests": {"total": 5}}

        mock_summary = MagicMock()
        mock_summary.to_dict.return_value = original_summary

        with patch(
            "panther.core.reporting.status_collector.StatusCollector"
        ) as MockCollector:
            MockCollector.return_value.collect_experiment_summary.return_value = (
                mock_summary
            )
            result1 = svc.get_experiment_summary(str(tmp_path))
            result2 = svc.get_experiment_summary(str(tmp_path))

        assert result1 == result2 == original_summary
        # StatusCollector should only be instantiated once (cached on second call)
        assert MockCollector.call_count == 1

    @pytest.fixture
    def collections(self, monkeypatch):
        """Count how often a run's summary is collected, by the real collector.

        Args:
            monkeypatch: pytest's monkeypatch fixture.

        Returns:
            The list of the folders collected so far, which grows.
        """
        from panther.core.reporting import status_collector

        collected = []

        class CountedCollector(status_collector.StatusCollector):
            def collect_experiment_summary(self):
                collected.append(self.experiment_dir)
                return super().collect_experiment_summary()

        monkeypatch.setattr(status_collector, "StatusCollector", CountedCollector)
        return collected

    @pytest.fixture
    def run_folder(self, tmp_path):
        """Write a run's folder with a log and one test's folder.

        Args:
            tmp_path: pytest's temporary folder.

        Returns:
            The folder's path.
        """
        run = tmp_path / "2026-01-15_10-00-00_run"
        (run / "0_first" / "server").mkdir(parents=True)
        (run / "0_first" / "server" / "server.log").write_text("started\n")
        (run / "experiment.log").write_text("started\n")
        return run

    def test_an_unchanged_run_is_collected_once(self, run_folder, collections):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(run_folder.parent))
        first = svc.get_experiment_summary(str(run_folder))
        assert first is not None
        assert svc.get_experiment_summary(str(run_folder)) is first
        assert collections == [run_folder]

    @pytest.mark.parametrize(
        "change",
        [
            lambda run: (run / "0_first/server/server.log").write_text(
                "started, ended\n"
            ),
            lambda run: (run / "experiment.log").write_text("started, ended\n"),
            lambda run: (run / "0_first" / "client").mkdir(),
            lambda run: (run / "1_second").mkdir(),
            lambda run: (run / "experiment.log").rename(run / "old.log"),
        ],
        ids=["nested-log", "log", "new-service", "new-test", "renamed"],
    )
    def test_a_changed_run_is_collected_again_once(
        self, run_folder, collections, change
    ):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(run_folder.parent))
        svc.get_experiment_summary(str(run_folder))
        change(run_folder)
        for _ in range(3):
            svc.get_experiment_summary(str(run_folder))
        assert len(collections) == 2

    def test_a_file_that_changes_during_the_collection_is_read_again(
        self, run_folder, collections, monkeypatch
    ):
        from panther.core.reporting import status_collector
        from panther.webapp.services.results import ResultsService

        collect = status_collector.StatusCollector.collect_experiment_summary

        def collect_while_the_run_writes(collector):
            summary = collect(collector)
            if len(collections) == 1:
                (run_folder / "experiment.log").write_text("started, ended\n")
            return summary

        monkeypatch.setattr(
            status_collector.StatusCollector,
            "collect_experiment_summary",
            collect_while_the_run_writes,
        )
        svc = ResultsService(str(run_folder.parent))
        for _ in range(3):
            svc.get_experiment_summary(str(run_folder))
        assert len(collections) == 2

    @staticmethod
    def open_window(svc, run, between=lambda: None):
        """Ask for what the results page shows of a run, in its order.

        Args:
            svc: The page's service.
            run: The run's folder.
            between: Called after each answer, as a run that goes on writes.

        Returns:
            The number of tests by the stat cards, by the chart and by the
            detail.
        """
        detail = svc.get_experiment_detail(run.name)
        between()
        stats = svc.get_aggregate_stats(str(run))
        between()
        results = svc.get_test_results(str(run))
        between()
        svc.get_service_health(str(run))
        between()
        return stats["total"], len(results), detail["test_count"]

    @pytest.fixture
    def grow(self, run_folder):
        """Give a call that lets the run write a line and start one more test."""

        def write_more():
            started = len(list(run_folder.glob("*_test")))
            test = run_folder / f"{started}_test"
            test.mkdir()
            (test / "test_config.yaml").write_text("name: more\n")
            (test / "test.log").write_text("started\n")
            with open(run_folder / "experiment.log", "a") as log:
                log.write("one more\n")

        write_more()
        return write_more

    def test_one_window_of_a_run_that_goes_on_shows_one_reading(
        self, run_folder, collections, grow
    ):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(run_folder.parent))
        svc.list_experiments()
        assert self.open_window(svc, run_folder, grow) == (2, 2, 2)
        assert len(collections) == 1
        # Four more tests started while the window was filled.
        assert self.open_window(svc, run_folder, grow) == (6, 6, 6)
        assert len(collections) == 2

    def test_one_window_beside_a_summary_file_shows_one_reading(
        self, run_folder, collections, grow
    ):
        # The detail then collects nothing: the first of the others does.
        from panther.webapp.services.results import ResultsService

        (run_folder / "experiment_summary.json").write_text('{"status": "completed"}')
        svc = ResultsService(str(run_folder.parent))
        for opened in (1, 2):
            cards, chart, _ = self.open_window(svc, run_folder, grow)
            assert cards == chart
            assert len(collections) == opened

    @pytest.mark.parametrize("windows", [1, 3])
    def test_a_window_looks_at_the_runs_files_once(
        self, run_folder, collections, monkeypatch, windows
    ):
        from panther.webapp.services.results import ResultsService, analytics_mixin

        looked = []
        look = analytics_mixin.path_state
        monkeypatch.setattr(
            analytics_mixin, "path_state", lambda p: looked.append(p) or look(p)
        )
        svc = ResultsService(str(run_folder.parent))
        for _ in range(windows):
            self.open_window(svc, run_folder)
        assert looked.count(str(run_folder / "experiment.log")) == windows
        assert len(collections) == 1
        # One state is held for the run, not an equal second one.
        path = str(run_folder)
        assert svc._window_files[path] is svc._summary_cache[path][2]

    def test_a_changed_run_is_looked_at_once_before_it_is_read_again(
        self, run_folder, collections, grow, monkeypatch
    ):
        from panther.webapp.services.results import ResultsService, analytics_mixin

        svc = ResultsService(str(run_folder.parent))
        svc.get_experiment_summary(str(run_folder))
        grow()
        looked = []
        look = analytics_mixin.path_state
        monkeypatch.setattr(
            analytics_mixin, "path_state", lambda p: looked.append(p) or look(p)
        )
        svc.get_experiment_summary(str(run_folder))
        assert looked.count(str(run_folder / "experiment.log")) == 1
        assert len(collections) == 2

    @pytest.mark.parametrize(
        "getter", ["get_aggregate_stats", "get_test_results", "get_service_health"]
    )
    @pytest.mark.parametrize("window_before", [False, True])
    def test_a_getter_outside_a_window_sees_a_changed_run(
        self, run_folder, collections, grow, getter, window_before
    ):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService(str(run_folder.parent))
        if window_before:
            self.open_window(svc, run_folder)
            svc.list_experiments()  # The page's list ends the window.
        else:
            getattr(svc, getter)(str(run_folder))
        grow()
        getattr(svc, getter)(str(run_folder))
        assert len(collections) == 2

    def test_a_linked_test_folder_is_followed_and_a_loop_ends(
        self, run_folder, collections, tmp_path, monkeypatch
    ):
        from panther.webapp.services.results import ResultsService

        elsewhere = tmp_path / "elsewhere"
        (elsewhere / "logs" / "server").mkdir(parents=True)
        log = elsewhere / "logs" / "server" / "server.err.log"
        log.write_text("")
        (run_folder / "1_linked").symlink_to(elsewhere)
        (run_folder / "0_first" / "around").symlink_to(run_folder)
        (run_folder / "0_first" / "above").symlink_to(tmp_path)
        (elsewhere / "logs" / "back").symlink_to(elsewhere)
        (run_folder / "2_gone").symlink_to(tmp_path / "nowhere")

        svc = ResultsService(str(run_folder.parent))
        svc.get_experiment_summary(str(run_folder))
        listed = []
        scandir = os.scandir
        with monkeypatch.context() as patched:
            patched.setattr(os, "scandir", lambda p: listed.append(p) or scandir(p))
            svc.get_experiment_summary(str(run_folder))
        assert len(collections) == 1
        # The run, its two test folders, a service in one, and in the other its
        # logs folder and a service in that; the links back add none.
        assert len(listed) == 6
        log.write_text("Segmentation fault\n")
        svc.get_experiment_summary(str(run_folder))
        assert len(collections) == 2

    def test_a_link_in_a_linked_run_to_a_folder_around_it_is_not_entered(
        self, run_folder, tmp_path, monkeypatch
    ):
        # The run is a link itself: the folder of all runs is around the link, and
        # the archive is around the folder it names.
        from panther.webapp.services.results import ResultsService

        archive, outputs = tmp_path / "archive", tmp_path / "outputs"
        (outputs / "2026-01-14_10-00-00_other").mkdir(parents=True)
        (archive / "2026-01-13_10-00-00_other").mkdir(parents=True)
        run = outputs / run_folder.name
        run.symlink_to(run_folder.rename(archive / run_folder.name))
        (run / "all_runs").symlink_to(outputs)
        (run / "archive").symlink_to(archive)
        svc = ResultsService(str(outputs))
        svc.get_experiment_summary(str(run))
        listed = []
        scandir = os.scandir
        with monkeypatch.context() as patched:
            patched.setattr(os, "scandir", lambda p: listed.append(p) or scandir(p))
            svc.get_experiment_summary(str(run))
        assert sorted(listed) == [
            str(run),
            str(run / "0_first"),
            str(run / "0_first" / "server"),
        ]

    def test_summary_cache_initialized(self):
        from panther.webapp.services.results import ResultsService

        svc = ResultsService()
        assert svc._summary_cache == {}


class TestExperimentServiceOnEvent:
    """ExperimentService._on_event() logs each event and sets no status."""

    def _make_event(self, event_name, entity_type_value="experiment"):
        from panther.core.events.base.event_base import BaseEvent, EventType

        entity_type_map = {
            "experiment": EventType.EXPERIMENT,
            "test": EventType.TEST,
            "service": EventType.SERVICE,
        }
        et = entity_type_map.get(entity_type_value, EventType.EXPERIMENT)

        class _ConcreteEvent(BaseEvent):
            pass

        return _ConcreteEvent(
            name=event_name,
            entity_type=et,
            entity_id="test-entity-001",
        )

    @pytest.mark.parametrize("event_name", ("started", "completed", "failed"))
    def test_an_experiment_event_leaves_the_status_alone(self, event_name):
        """The worker alone sets the run's status; an experiment event does not."""
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        svc._emit_status("Running tests...")
        statuses = []
        svc.register_callbacks(lambda line: None, statuses.append)

        svc._on_event(self._make_event(event_name, "experiment"))

        assert svc.status == "Running tests..."
        assert statuses == []

    @pytest.mark.parametrize(
        "event_class, arguments, event_type",
        (
            ("ExperimentCompletedEvent", {}, "experiment.completed"),
            (
                "ExperimentFailedEvent",
                {"error_message": "1 of 2 tests failed"},
                "experiment.failed",
            ),
        ),
    )
    def test_a_run_end_event_leaves_the_status_alone(
        self, event_class, arguments, event_type
    ):
        """A run's real end event is logged, and the status stays the worker's."""
        from panther.core.events.experiment import events
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        svc._emit_status("Running tests...")
        lines = []
        svc.register_callbacks(lines.append, lambda status: None)
        event = getattr(events, event_class)(experiment_id="global", **arguments)

        svc._on_event(event)

        assert svc.status == "Running tests..."
        assert len(lines) == 1
        assert lines[0].startswith(f"[{event_type}]")

    def test_unmatched_event_does_not_change_status(self):
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        svc._emit_status("Running")
        event = self._make_event("some_random_event", "test")
        svc._on_event(event)
        assert svc.status == "Running"

    def test_log_line_format(self):
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        received = []
        svc.register_callbacks(lambda line: received.append(line), lambda s: None)

        event = self._make_event("completed", "experiment")
        svc._on_event(event)

        assert len(received) == 1
        assert received[0].startswith("[experiment.completed]")

    def test_non_experiment_event_only_emits_log(self):
        from panther.webapp.services.experiment_service import ExperimentService

        svc = ExperimentService()
        received_statuses = []
        svc.register_callbacks(lambda line: None, lambda s: received_statuses.append(s))

        event = self._make_event("container_started", "service")
        svc._on_event(event)

        # No status update for non-experiment events
        assert received_statuses == []
        # But the log buffer should have the entry
        assert len(svc.log_lines) == 1


class TestExperimentServiceRunExperiment:
    """Tests for ExperimentService.run_experiment() lifecycle."""

    @pytest.fixture
    def svc(self):
        from panther.webapp.services.experiment_service import ExperimentService

        return ExperimentService()

    @pytest.fixture
    def status_log(self):
        return {"statuses": [], "logs": []}

    @pytest.fixture
    def svc_with_callbacks(self, svc, status_log):
        svc.register_callbacks(
            on_log=lambda line: status_log["logs"].append(line),
            on_status=lambda s: status_log["statuses"].append(s),
        )
        return svc

    def _mock_patches(self, run_tests_return=True, run_tests=None, passed=1, failed=0):
        """Return a context manager that patches all lazy imports in _run().

        Args:
            run_tests_return: What the mocked ``manager.run_tests()`` returns.
            run_tests: Optional callable run in place of
                ``manager.run_tests()``; its return value is the run's result.
            passed: The mocked manager's count of tests that passed.
            failed: The mocked manager's count of tests that failed.

        Returns:
            A context manager that applies every patch.
        """
        import contextlib
        from unittest.mock import MagicMock, patch

        mock_manager = MagicMock()
        mock_manager.__enter__ = MagicMock(return_value=mock_manager)
        mock_manager.__exit__ = MagicMock(return_value=False)
        mock_manager.run_tests.return_value = run_tests_return
        mock_manager.passed_test_count = passed
        mock_manager.failed_test_count = failed
        if run_tests is not None:
            mock_manager.run_tests.side_effect = run_tests

        mock_event_mgr = MagicMock()

        stack = contextlib.ExitStack()

        class _Patches:
            def __enter__(self_inner):
                stack.__enter__()
                stack.enter_context(
                    patch("panther.config.load_experiment", return_value=MagicMock())
                )
                stack.enter_context(
                    patch(
                        "panther.core.experiment_manager.ExperimentManager",
                        return_value=mock_manager,
                    )
                )
                stack.enter_context(
                    patch("panther.config.core.manager.get_config_manager")
                )
                stack.enter_context(
                    patch(
                        "panther.core.observer.management.event_manager.get_event_manager",
                        return_value=mock_event_mgr,
                    )
                )
                stack.enter_context(patch("builtins.open", MagicMock()))
                stack.enter_context(
                    patch("yaml.safe_load", return_value={"metadata": {"name": "test"}})
                )
                return self_inner

            def __exit__(self_inner, *args):
                stack.__exit__(*args)

        return _Patches()

    def test_status_transitions_on_success(self, svc_with_callbacks, status_log):
        import asyncio

        with self._mock_patches(run_tests_return=True):
            asyncio.run(svc_with_callbacks.run_experiment("/fake/config.yaml"))

        assert "Loading config..." in status_log["statuses"]
        assert "Initializing..." in status_log["statuses"]
        assert "Running tests..." in status_log["statuses"]
        assert "Completed" in status_log["statuses"]

    def test_status_failed_when_run_tests_returns_false(
        self, svc_with_callbacks, status_log
    ):
        import asyncio

        with self._mock_patches(run_tests_return=False, passed=0, failed=1):
            asyncio.run(svc_with_callbacks.run_experiment("/fake/config.yaml"))

        assert status_log["statuses"][-1] == "Failed: 1 of 1 tests failed"

    def test_a_run_in_which_one_of_two_tests_failed_ends_failed(
        self, svc_with_callbacks, status_log
    ):
        """One test passed and one failed: the run ends failed, with counts."""
        import asyncio
        from unittest.mock import patch

        from panther.webapp.services import experiment_service

        with (
            self._mock_patches(run_tests_return=True, passed=1, failed=1),
            patch.object(experiment_service, "logger") as service_logger,
        ):
            asyncio.run(svc_with_callbacks.run_experiment("/fake/config.yaml"))

        assert status_log["statuses"][-1] == "Failed: 1 of 2 tests failed"
        assert status_log["logs"][-1] == "Experiment failed: 1 of 2 tests failed"
        finished = [
            c.args
            for c in service_logger.info.call_args_list
            if c.args[0].startswith("Experiment run finished")
        ]
        assert [args[1:] for args in finished] == [(False, "/fake/config.yaml")]

    def test_a_run_in_which_every_test_passed_logs_success(self, svc):
        """Every test passed: the run finished line says success=True."""
        import asyncio
        from unittest.mock import patch

        from panther.webapp.services import experiment_service

        with (
            self._mock_patches(run_tests_return=True, passed=2, failed=0),
            patch.object(experiment_service, "logger") as service_logger,
        ):
            asyncio.run(svc.run_experiment("/fake/config.yaml"))

        assert svc.status == "Completed"
        finished = [
            c.args
            for c in service_logger.info.call_args_list
            if c.args[0].startswith("Experiment run finished")
        ]
        assert [args[1:] for args in finished] == [(True, "/fake/config.yaml")]

    @pytest.mark.parametrize(
        ("run_tests_return", "status", "line"),
        [
            (True, "Completed", "Experiment succeeded"),
            (False, "Failed", "Experiment failed"),
        ],
    )
    def test_a_run_that_counted_no_test_ends_on_its_own_result(
        self, svc_with_callbacks, status_log, run_tests_return, status, line
    ):
        """With no test counted, the run's result decides its status."""
        import asyncio

        with self._mock_patches(run_tests_return=run_tests_return, passed=0, failed=0):
            asyncio.run(svc_with_callbacks.run_experiment("/fake/config.yaml"))

        assert status_log["statuses"][-1] == status
        assert status_log["logs"][-1] == line

    def test_is_running_false_after_completion(self, svc):
        import asyncio

        with self._mock_patches():
            asyncio.run(svc.run_experiment("/fake/config.yaml"))

        assert svc.is_running is False

    def test_exception_sets_error_status(self, svc_with_callbacks, status_log):
        import asyncio
        from unittest.mock import MagicMock, patch

        with (
            patch(
                "panther.config.load_experiment",
                side_effect=ValueError("bad config file"),
            ),
            patch("builtins.open", MagicMock()),
            patch("yaml.safe_load", return_value={}),
        ):
            asyncio.run(svc_with_callbacks.run_experiment("/fake/config.yaml"))

        assert any(s.startswith("Error:") for s in status_log["statuses"])
        assert any("bad config file" in s for s in status_log["statuses"])
        assert svc_with_callbacks.is_running is False

    def test_a_manager_that_fails_to_start_stops_the_metrics_collector(
        self, svc_with_callbacks, status_log, tmp_path
    ):
        """The collector's thread stops, and the run ends on the manager's error."""
        import asyncio
        from unittest.mock import patch

        from panther.config.core.models.global_config import MetricsConfig

        section = MetricsConfig(enabled=True)
        started = []

        def start_collector(*args, **kwargs):
            collector = section.start_collector(*args, **kwargs)
            started.append(collector)
            return collector

        error = RuntimeError("Docker is not running")
        try:
            with (
                self._mock_patches(),
                patch(
                    "panther.config.core.manager.get_config_manager"
                ) as get_config_manager,
                patch(
                    "panther.core.experiment_manager.ExperimentManager",
                    side_effect=error,
                ),
            ):
                loader = get_config_manager.return_value
                global_config = loader.load_global_config.return_value
                global_config.metrics.start_collector.side_effect = start_collector
                global_config.paths.output_dir = str(tmp_path / "metrics_state")
                asyncio.run(svc_with_callbacks.run_experiment("/fake/config.yaml"))

            assert status_log["statuses"][-1] == f"Error: {error}"
            assert len(started) == 1
            thread = started[0].collection_thread
            assert thread is not None
            assert not thread.is_alive()
        finally:
            for collector in started:
                collector.stop_collection_thread()

    def test_log_lines_emitted(self, svc_with_callbacks, status_log):
        import asyncio

        with self._mock_patches():
            asyncio.run(svc_with_callbacks.run_experiment("/fake/config.yaml"))

        assert any("Loaded config from" in line for line in status_log["logs"])
        assert any("succeeded" in line for line in status_log["logs"])

    def test_config_path_stored(self, svc):
        import asyncio

        with self._mock_patches():
            asyncio.run(svc.run_experiment("/my/experiment.yaml"))

        assert svc.config_path == "/my/experiment.yaml"

    def test_log_buffer_cleared_between_runs(self, svc):
        import asyncio

        with self._mock_patches():
            asyncio.run(svc.run_experiment("/fake/config.yaml"))

        first_count = len(svc.log_lines)
        assert first_count > 0

        with self._mock_patches():
            asyncio.run(svc.run_experiment("/fake/config.yaml"))

        # Buffer was cleared before second run, so count should be same
        assert len(svc.log_lines) == first_count

    def test_a_second_web_run_logs_each_event_once(self, svc):
        """Each run removes its own subscription and still logs its last batch.

        A step-progress event is batched during the run.  Each of two runs
        logs it exactly once, and after both runs an event reaches no
        leftover subscriber.
        """
        import asyncio
        from unittest.mock import patch

        from panther.core.events.step.events import StepProgressEvent

        def progress_lines():
            return sum("[step.progress]" in line for line in svc.log_lines)

        def run_tests(stop_requested=None):
            svc.web_observer.on_event(
                StepProgressEvent("wait", "wait", progress_percentage=50.0)
            )
            return True

        per_run = []
        for _ in range(2):
            with self._mock_patches(run_tests=run_tests), patch("nicegui.app.timer"):
                asyncio.run(svc.run_experiment("/fake/config.yaml"))
            per_run.append(progress_lines())

        assert per_run == [1, 1]
        svc.web_observer.on_event(
            StepProgressEvent("late", "late", progress_percentage=10.0)
        )
        assert progress_lines() == 1

    def test_the_flush_timer_follows_the_batch_interval(self, svc):
        """The flush timer's period is the interval given to enable_batching."""
        import asyncio
        from unittest.mock import patch

        observer = svc.web_observer
        enable_batching = observer.enable_batching

        with (
            patch.object(
                observer,
                "enable_batching",
                side_effect=lambda interval_ms: enable_batching(250),
            ),
            self._mock_patches(),
            patch("nicegui.app.timer") as timer,
        ):
            asyncio.run(svc.run_experiment("/fake/config.yaml"))

        timer.assert_called_once()
        assert timer.call_args.args[0] == 0.25
