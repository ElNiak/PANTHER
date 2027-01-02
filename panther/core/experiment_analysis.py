"""Experiment Analysis Mixin for PANTHER framework.

This module contains the ExperimentObserverMixin class which provides observer setup
and management functionality that can be mixed into the ExperimentManager.
"""

from collections import Counter
from typing import TYPE_CHECKING, Any, Dict, List, Tuple

from panther.config.core.models.observer import ReportFormat
from panther.core.utils.log_statistics_display import display_manager
from panther.core.utils.log_statistics_reporter import LogStatisticsReporter
from panther.core.utils.logger_factory import LoggerFactory

if TYPE_CHECKING:
    from panther.core.reporting.status_collector import ReplayCounts


class ExperimentAnalysisMixin:
    """Mixin class for managing experiment observers in the PANTHER framework.

    This class provides methods to create and manage observers for experiments,
    including logging and metrics collection.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Pass every argument on to the next class in the method order."""
        super().__init__(*args, **kwargs)

    def _setup_log_statistics(self):
        """Setup log statistics collection if enabled in configuration."""
        try:
            stats_config = getattr(
                self.global_config.logging, "statistics", None
            )  # TODO add parameter to pass stats_config
            if not stats_config or not stats_config.enabled:
                return

            # Enable statistics in LoggerFactory
            stats_dict = {
                "enabled": stats_config.enabled,
                "buffer_size": stats_config.buffer_size,
                "track_performance": stats_config.track_performance,
                "handler_type": stats_config.handler_type,
                "handler_buffer_size": stats_config.handler_buffer_size,
                "flush_interval": stats_config.flush_interval,
            }
            LoggerFactory.enable_statistics(stats_dict)

            # Setup real-time display if enabled
            if stats_config.real_time_display and hasattr(
                LoggerFactory, "_statistics_collector"
            ):
                # Registered with the process-wide display manager, whose
                # stop_all_displays the experiment's cleanup calls
                self.log_statistics_display = display_manager.create_display(
                    "experiment",
                    collector=LoggerFactory._statistics_collector,
                    display_mode="detailed",  # Could be configurable
                    interval=stats_config.collection_interval,
                    auto_clear=True,
                )

                # Start display in background
                if self.log_statistics_display.start_display():
                    self.logger.info("Started real-time log statistics display")
                else:
                    self.logger.warning("Failed to start log statistics display")

            self.logger.debug("Log statistics collection enabled")

        except Exception as e:
            self.logger.warning("Failed to setup log statistics: %s", e)

    def _generate_final_log_report(self):
        """Generate final logging statistics report."""
        try:
            stats_config = getattr(self.global_config.logging, "statistics", None)
            if (
                not stats_config
                or not stats_config.enabled
                or not stats_config.generate_reports
            ):
                return

            if not hasattr(LoggerFactory, "_statistics_collector"):
                return

            collector = LoggerFactory._statistics_collector
            reporter = LogStatisticsReporter(collector)

            # Generate reports in requested formats
            report_dir = self.experiment_dir / "log_statistics"
            report_dir.mkdir(exist_ok=True)

            base_filename = f"log_statistics_{self.experiment_name}"

            for format_type in stats_config.export_formats:
                try:
                    if format_type.lower() == "json":
                        filepath = report_dir / f"{base_filename}.json"
                        if reporter.export_to_file(filepath, "json", pretty=True):
                            self.logger.info(
                                "Generated JSON log statistics report: %s", filepath
                            )

                    elif format_type.lower() == "text":
                        filepath = report_dir / f"{base_filename}.txt"
                        if reporter.export_to_file(filepath, "text"):
                            self.logger.info(
                                "Generated text log statistics report: %s", filepath
                            )

                    elif format_type.lower() == "csv":
                        filepath = report_dir / f"{base_filename}.csv"
                        if reporter.export_to_file(filepath, "csv"):
                            self.logger.info(
                                "Generated CSV log statistics report: %s", filepath
                            )

                except Exception as e:
                    self.logger.warning(
                        "Failed to generate %s log statistics report: %s",
                        format_type,
                        e,
                    )

            # Also save the final real-time snapshot of the statistics
            try:
                snapshot_path = report_dir / f"{base_filename}_final_snapshot.json"
                if reporter.save_real_time_snapshot(snapshot_path):
                    self.logger.debug(
                        "Saved final log statistics snapshot: %s", snapshot_path
                    )
            except Exception as e:
                self.logger.debug("Failed to save final snapshot: %s", e)

            # Log summary statistics to console
            try:
                stats = collector.get_real_time_stats()
                session = stats["session_info"]
                errors = stats["error_statistics"]

                self.logger.info("📊 Final Logging Statistics Summary:")
                self.logger.info("   Total Messages: %d", session["total_messages"])
                self.logger.info(
                    "   Duration: %.1f seconds", session["duration_seconds"]
                )
                self.logger.info(
                    "   Average Rate: %.2f messages/second",
                    session["messages_per_second"],
                )
                self.logger.info(
                    "   Total Errors: %d (%.2f%%)",
                    errors["total_errors"],
                    errors["error_rate_percent"],
                )

                # Show top features if available
                top_features = stats["message_distribution"]["by_feature"]
                if top_features:
                    top_3 = list(top_features.items())[:3]
                    self.logger.info(
                        "   Top Features: %s",
                        ", ".join([f"{name}({count})" for name, count in top_3]),
                    )

            except Exception as e:
                self.logger.debug("Failed to log statistics summary: %s", e)

        except Exception as e:
            self.logger.warning("Failed to generate final log statistics report: %s", e)

    def failed_teardowns(self) -> List[Dict[str, Any]]:
        """Return the failed teardowns of the experiment's tests, in test order.

        Returns:
            List[Dict[str, Any]]: One dictionary per environment whose teardown failed:
            ``test``, the test's name; ``folder``, its output folder's name;
            ``environment``, the environment's class; ``error``; and ``command``, the
            shell command that removes what is left, or None.
        """
        return [
            {
                "test": test_case.test_config.name,
                "folder": test_case.test_experiment_dir.name,
                **failure,
            }
            for test_case in getattr(self, "test_cases", None) or []
            for failure in getattr(test_case, "teardown_failures", None) or []
        ]

    def replay_results(self) -> List["ReplayCounts"]:
        """Return how the replays of each replayed test ended, in test order.

        Returns:
            One entry per test whose ``iterations`` is above 1, its counts
            adding up to its number of test cases also when the run was
            stopped: ``iterations``, or a multiple when the same configuration
            was initialized more than once. Empty before a run reaches its
            tests, for a dry run, and without a configuration.
        """
        from panther.core.reporting.status_collector import ReplayCounts

        outcomes = getattr(self, "_test_outcomes", None)
        if outcomes is None or self.experiment_config is None:
            return []
        # By the configured test itself, which its cases share: two tests of
        # different configurations may have one name
        replayed: Dict[int, Tuple[str, Counter]] = {}
        for index, case in enumerate(self.test_cases):
            if case.replay_count > 1:
                test = case.configured_test
                _, ended = replayed.setdefault(id(test), (test.name, Counter()))
                ended[outcomes.get(index)] += 1
        return [
            ReplayCounts(
                test=name,
                replays=sum(ended.values()),
                passed=ended["passed"],
                failed=ended["failed"],
                interrupted=ended["interrupted"],
                not_run=ended[None],
            )
            for name, ended in replayed.values()
        ]

    def _generate_experiment_report(self):
        """Generate comprehensive experiment status report.

        ``observers.experiment.generate_report`` set to false, or
        ``observers.experiment.report_format`` set to json, skips the
        human-readable ``EXPERIMENT_REPORT.md``; ``experiment_summary.json`` is
        always written, because the web UI reads it.
        """
        try:
            from panther.core.reporting.experiment_reporter import ExperimentReporter

            replays = self.replay_results()
            for counts in replays:
                self.logger.info("Test '%s': %s", counts.test, counts)

            # The handler tells the report whether fast-fail stopped the run
            reporter = ExperimentReporter(
                self.experiment_dir,
                self.experiment_name,
                fast_fail_handler=self.fast_fail_handler,
                teardown_failures=self.failed_teardowns(),
                replays=replays,
            )

            if quick_summary := reporter.generate_quick_summary():
                self.logger.info("Experiment Summary: %s", quick_summary)

            experiment_config = self.global_config.observers.experiment
            include_markdown = experiment_config is None or (
                experiment_config.generate_report
                and experiment_config.report_format == ReportFormat.MARKDOWN
            )

            # Generate all report formats
            results = reporter.generate_reports(include_markdown=bool(include_markdown))

            # Log success/failure for each format
            if results.get("json"):
                self.logger.info(
                    "Generated machine-readable experiment summary: experiment_summary.json"
                )

            if results.get("markdown"):
                self.logger.info(
                    "Generated human-readable experiment report: EXPERIMENT_REPORT.md"
                )

            if results.get("text"):
                self.logger.info(
                    "Generated text experiment summary: experiment_summary.txt"
                )

            # Log if any reports failed
            failed_reports = [fmt for fmt, success in results.items() if not success]
            if failed_reports:
                self.logger.warning(
                    "Failed to generate reports: %s", ", ".join(failed_reports)
                )

        except Exception as e:
            self.logger.error(
                "Failed to generate experiment report: %s", e, exc_info=True
            )

    def _analyze_test_case_config(self, test_case):
        """Log a basic listing of a test case's configuration in a dry run.

        The dry run calls this for a test case whose ``perform_dry_run`` is
        missing or raises AttributeError. It logs the test's name; its ``iut``
        and ``tester`` by their ``name`` attribute when set (a value without a
        name attribute raises, and TestConfig, which declares neither, keeps
        one given to it as a plain mapping, so a TestConfig that sets either
        raises); the network environment's type; and each execution
        environment by its ``name`` attribute, by its ``type`` when it has no
        name attribute, or as "unnamed" when it has neither. A name set to None
        or empty is printed as it is. For a list of entries, the count, entry
        and "None configured" lines use the words and the naming expression of
        OutputAnalyzer's environment analysis; that analysis lists a value that
        is not a list differently.

        Args:
            test_case: The test case whose ``test_config`` is listed.
        """
        # Basic configuration analysis
        config = test_case.test_config

        self.logger.info("    📝 Test Name: %s", config.name)

        if hasattr(config, "iut") and config.iut:
            self.logger.info("    🎯 IUT: %s", config.iut.name)

        if hasattr(config, "tester") and config.tester:
            self.logger.info("    🧪 Tester: %s", config.tester.name)

        self.logger.info(
            "    🌐 Network Environment: %s", config.network_environment.type
        )

        if config.execution_environment:
            self.logger.info(
                "    ⚙️  Execution Environments: %d configured",
                len(config.execution_environment),
            )
            for env in config.execution_environment:
                env_name = getattr(env, "name", getattr(env, "type", "unnamed"))
                self.logger.info("      - %s", env_name)
        else:
            self.logger.info("    ⚙️  Execution Environment: None configured")
