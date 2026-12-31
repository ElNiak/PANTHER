"""Unit tests for PANTHER Observer System.

Tests the real observer pattern implementation: MetricsObserver,
StateEventObserver, StorageObserver, CommandAuditObserver, ResultsManager,
ObserverFactory, EventManager, and their integration.

All tests exercise real code paths with only IO boundaries mocked
(filesystem writes redirected to tmp_path via conftest fixtures).
"""

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytestmark = [pytest.mark.observer_system]


class RecordingHandler(logging.Handler):
    """Keep the message of every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


# ---------------------------------------------------------------------------
# MetricsObserver tests
# ---------------------------------------------------------------------------


class TestMetricsObserver:
    """Test real MetricsObserver functionality."""

    def test_initialization_defaults(self, real_metrics_observer):
        """MetricsObserver initializes with correct default state."""
        from panther.core.observer.impl.metrics_observer import MetricsObserver

        obs = real_metrics_observer
        assert isinstance(obs, MetricsObserver)
        assert obs.publish_metrics is False
        assert obs.collect_system_metrics is False
        assert obs.enable_real_time_monitoring is False
        assert obs.current_test_metrics is None
        assert obs.completed_test_metrics == []
        assert obs.monitoring_active is False

    def test_initialization_with_custom_params(self, tmp_path):
        """MetricsObserver accepts custom configuration parameters."""
        from panther.core.observer.impl.metrics_observer import MetricsObserver

        metrics_dir = tmp_path / "custom_metrics"
        metrics_dir.mkdir()
        obs = MetricsObserver(
            publish_metrics=True,
            collect_system_metrics=False,
            publish_interval=60,
            log_level="DEBUG",
            enable_real_time_monitoring=False,
            output_dir=str(metrics_dir),
        )
        assert obs.publish_metrics is True
        assert obs.publish_interval == 60

    def test_on_test_execution_started_creates_test_metrics(
        self, real_metrics_observer
    ):
        """on_test_execution_started creates a TestCaseMetrics for the current test."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        event = TestExecutionStartedEvent(test_id="test-001")
        result = real_metrics_observer.on_test_execution_started(event)

        assert result is True
        assert real_metrics_observer.current_test_metrics is not None
        assert real_metrics_observer.current_test_metrics.start_time is not None

    def test_on_test_completed_finalizes_metrics(self, real_metrics_observer):
        """on_test_completed finalizes the current test metrics and stores them."""
        from panther.core.events.test.events import (
            TestCompletedEvent,
            TestExecutionStartedEvent,
        )

        # Start a test first
        start_event = TestExecutionStartedEvent(test_id="test-002")
        real_metrics_observer.on_test_execution_started(start_event)

        complete_event = TestCompletedEvent(
            test_id="test-002",
            test_name="quic_transfer",
        )
        result = real_metrics_observer.on_test_completed(complete_event)

        assert result is True
        assert real_metrics_observer.current_test_metrics is None
        assert len(real_metrics_observer.completed_test_metrics) == 1

        completed = real_metrics_observer.completed_test_metrics[0]
        assert completed.end_time is not None
        assert completed.duration_seconds is not None
        assert completed.duration_seconds >= 0

    def test_on_test_failed_records_error_and_finalizes(self, real_metrics_observer):
        """on_test_failed increments error count and finalizes like completed."""
        from panther.core.events.test.events import (
            TestExecutionStartedEvent,
            TestFailedEvent,
        )

        start_event = TestExecutionStartedEvent(test_id="test-003")
        real_metrics_observer.on_test_execution_started(start_event)

        fail_event = TestFailedEvent(
            test_id="test-003",
            test_name="quic_retry",
            error_message="Connection timeout",
        )
        result = real_metrics_observer.on_test_failed(fail_event)

        assert result is True
        assert real_metrics_observer.current_test_metrics is None
        assert len(real_metrics_observer.completed_test_metrics) == 1

        completed = real_metrics_observer.completed_test_metrics[0]
        assert completed.errors_count >= 1

    def test_step_event_tracking(self, real_metrics_observer):
        """Step events increment the appropriate counters on current test metrics."""
        from panther.core.events.step.events import (
            StepExecutionCompletedEvent,
            StepExecutionFailedEvent,
            StepExecutionStartedEvent,
            StepSkippedEvent,
        )
        from panther.core.events.test.events import TestExecutionStartedEvent

        start = TestExecutionStartedEvent(test_id="test-step")
        real_metrics_observer.on_test_execution_started(start)

        # Execute step events
        real_metrics_observer.on_step_execution_started(
            StepExecutionStartedEvent(step_id="step-0", step_name="build")
        )
        real_metrics_observer.on_step_execution_completed(
            StepExecutionCompletedEvent(step_id="step-0", step_name="build")
        )
        real_metrics_observer.on_step_execution_started(
            StepExecutionStartedEvent(step_id="step-1", step_name="deploy")
        )
        real_metrics_observer.on_step_execution_failed(
            StepExecutionFailedEvent(
                step_id="step-1",
                step_name="deploy",
                error_message="Network error",
            )
        )
        real_metrics_observer.on_step_skipped(
            StepSkippedEvent(
                step_id="step-2",
                step_name="analyze",
                skip_reason="Previous step failed",
            )
        )

        metrics = real_metrics_observer.current_test_metrics
        assert metrics.steps_executed == 2
        assert metrics.steps_passed == 1
        assert metrics.steps_failed == 1
        assert metrics.steps_skipped == 1

    def test_is_interested_in_metrics_events(self, real_metrics_observer):
        """is_interested returns True for metrics.*, test.*, and step.* event types."""
        assert real_metrics_observer.is_interested("metrics.summary") is True
        assert real_metrics_observer.is_interested("metrics.collected") is True
        assert real_metrics_observer.is_interested("test.started") is True
        assert real_metrics_observer.is_interested("test.completed") is True
        assert real_metrics_observer.is_interested("step.execution_completed") is True
        assert real_metrics_observer.is_interested("environment.created") is False
        assert real_metrics_observer.is_interested("service.started") is False

    def test_aggregator_initialized(self, real_metrics_observer):
        """MetricsObserver has a MetricsAggregator for trend analysis."""
        from panther.core.observer.impl.metrics_observer import MetricsAggregator

        assert isinstance(real_metrics_observer.aggregator, MetricsAggregator)

    def test_multiple_test_lifecycle(self, real_metrics_observer):
        """Multiple test start/complete cycles accumulate in completed_test_metrics."""
        from panther.core.events.test.events import (
            TestCompletedEvent,
            TestExecutionStartedEvent,
        )

        for i in range(3):
            real_metrics_observer.on_test_execution_started(
                TestExecutionStartedEvent(test_id=f"tid-{i}")
            )
            real_metrics_observer.on_test_completed(
                TestCompletedEvent(test_id=f"tid-{i}", test_name=f"test_{i}")
            )

        assert len(real_metrics_observer.completed_test_metrics) == 3
        assert real_metrics_observer.current_test_metrics is None

    def test_finished_tests_are_counted_by_outcome(self, real_metrics_observer):
        """The test collector counts a completed and a failed test once each."""
        from panther.core.events.test.events import (
            TestCompletedEvent,
            TestExecutionStartedEvent,
            TestFailedEvent,
        )
        from panther.core.observer.impl.metrics_observer import TestMetricsCollector

        obs = real_metrics_observer
        obs.on_event(TestExecutionStartedEvent(test_id="t-ok"))
        obs.on_event(TestCompletedEvent(test_id="t-ok", test_name="ok"))
        obs.on_event(TestExecutionStartedEvent(test_id="t-bad"))
        obs.on_event(
            TestFailedEvent(test_id="t-bad", test_name="bad", error_message="boom")
        )

        [collector] = [c for c in obs.collectors if isinstance(c, TestMetricsCollector)]
        sample = collector.collect()
        assert sample["total_tests"] == 2
        assert sample["test_counts"] == {"completed": 1, "failed": 1}
        assert set(sample["avg_durations"]) == {
            f"{outcome}_{stat}_duration"
            for outcome in ("completed", "failed")
            for stat in ("avg", "max", "min")
        }

    def test_trend_analysis_reads_collector_paths(self):
        """A collector.metric path reads the value inside the collector's sample."""
        from panther.core.observer.impl.metrics_observer import MetricsAggregator

        aggregator = MetricsAggregator()
        for value in (1.0, 2.0, 3.0):
            aggregator.add_metrics({"system": {"process_cpu_percent": value}})

        trend = aggregator.get_trend_analysis("system.process_cpu_percent")
        assert trend["count"] == 3
        assert trend["mean"] == 2.0
        assert trend["latest"] == 3.0
        assert trend["trend"] == "increasing"
        assert aggregator.get_trend_analysis("system.unknown_metric") == {}

    def test_trend_is_flat_when_the_last_value_equals_the_first(self):
        """An unchanged metric reads 'flat', a falling one 'decreasing'."""
        from panther.core.observer.impl.metrics_observer import MetricsAggregator

        aggregator = MetricsAggregator()
        for cpu, memory in ((2.0, 9.0), (5.0, 8.0), (2.0, 7.0)):
            aggregator.add_metrics(
                {"system": {"process_cpu_percent": cpu, "process_memory_mb": memory}}
            )

        cpu_trend = aggregator.get_trend_analysis("system.process_cpu_percent")
        memory_trend = aggregator.get_trend_analysis("system.process_memory_mb")
        assert cpu_trend["trend"] == "flat"
        assert memory_trend["trend"] == "decreasing"

    def test_summary_logs_the_process_trend(self, tmp_path):
        """publish_metrics_summary logs one INFO line with the CPU and memory trend."""
        from panther.core.observer.impl.metrics_observer import MetricsObserver

        obs = MetricsObserver(
            publish_metrics=True,
            collect_system_metrics=False,
            enable_real_time_monitoring=False,
            log_level="INFO",
            output_dir=str(tmp_path / "trend"),
        )
        for cpu, memory in ((1.0, 100.0), (2.0, 110.0), (3.0, 120.0)):
            obs.aggregator.add_metrics(
                {"system": {"process_cpu_percent": cpu, "process_memory_mb": memory}}
            )
        recorder = RecordingHandler()
        obs.logger.addHandler(recorder)
        try:
            obs.publish_metrics_summary()
        finally:
            obs.logger.removeHandler(recorder)

        assert [m for m in recorder.messages if m.startswith("Process trend")] == [
            "Process trend: CPU increasing (mean 2.00%, latest 3.00%), "
            "memory increasing (mean 110.00 MB, latest 120.00 MB)"
        ]


# ---------------------------------------------------------------------------
# StateEventObserver tests
# ---------------------------------------------------------------------------


class TestStateEventObserver:
    """Test real StateEventObserver functionality."""

    def test_initialization(self, real_state_observer, real_workflow_tracker):
        """StateEventObserver initializes with workflow tracker reference."""
        from panther.core.observer.impl.state_observer import StateEventObserver

        assert isinstance(real_state_observer, StateEventObserver)
        assert real_state_observer.workflow_tracker is real_workflow_tracker
        assert real_state_observer.current_experiment_id is None

    def test_priority(self, real_state_observer):
        """StateEventObserver reports its priority."""
        assert real_state_observer.get_priority() == 100

    def test_is_interested_workflow_events(self, real_state_observer):
        """StateEventObserver is interested in workflow coordination events."""
        assert real_state_observer.is_interested("experiment.initialized") is True
        assert real_state_observer.is_interested("experiment.completed") is True
        assert real_state_observer.is_interested("experiment.failed") is True
        assert real_state_observer.is_interested("test.execution_started") is True
        assert real_state_observer.is_interested("service.preparation_started") is True
        assert real_state_observer.is_interested("environment.setup_started") is True
        # Not interested in non-workflow events
        assert real_state_observer.is_interested("metrics.summary") is False
        assert real_state_observer.is_interested("random.event") is False

    def test_is_interested_in_the_types_its_events_carry(self, real_state_observer):
        """Each handled event's real type is accepted; the old spellings are not."""
        from panther.core.events.environment.events import (
            OutputCollectionCompletedEvent,
            OutputCollectionStartedEvent,
        )
        from panther.core.events.service.events import (
            CommandGenerationStartedEvent,
            DockerBuildStartedEvent,
            TesterAnalysisStartedEvent,
        )

        events = [
            CommandGenerationStartedEvent(
                service_id="svc-1", service_name="picoquic", phase="build"
            ),
            DockerBuildStartedEvent(
                service_id="svc-1",
                service_name="picoquic",
                dockerfile_path="/path/Dockerfile",
            ),
            TesterAnalysisStartedEvent(
                service_id="svc-1",
                tester_name="ivy",
                inputs={},
                analysis_type="formal",
            ),
            OutputCollectionStartedEvent(
                environment_id="env-1",
                environment_name="docker_compose",
                environment_type="docker_compose",
            ),
            OutputCollectionCompletedEvent(
                environment_id="env-1",
                environment_name="docker_compose",
                environment_type="docker_compose",
                outputs={},
                total_outputs=0,
            ),
        ]
        for event in events:
            assert real_state_observer.is_interested(event.get_type()), event
        for stale in (
            "command_generation.started",
            "docker_build.started",
            "output_collection.started",
            "output_collection.completed",
            "tester_analysis.started",
            "test.setup_started",
            "test.teardown_started",
        ):
            assert real_state_observer.is_interested(stale) is False, stale

    def test_notified_events_advance_the_workflow(
        self, real_event_manager, real_state_observer, real_workflow_tracker
    ):
        """Events notified through the EventManager reach the workflow handlers."""
        from panther.core.events.environment.events import (
            OutputCollectionCompletedEvent,
            OutputCollectionStartedEvent,
        )
        from panther.core.events.experiment.events import ExperimentInitializedEvent
        from panther.core.events.service.events import (
            CommandGenerationStartedEvent,
            DockerBuildStartedEvent,
        )
        from panther.core.observer.workflow import WorkflowState

        real_event_manager.register_observer(real_state_observer, None, priority=50)
        real_event_manager.notify(ExperimentInitializedEvent(experiment_id="exp-run"))
        real_workflow_tracker.set_workflow_state(
            "exp-run", WorkflowState.LOADING_PLUGINS
        )

        real_event_manager.notify(
            CommandGenerationStartedEvent(
                service_id="experiment", service_name="picoquic", phase="build"
            )
        )
        assert (
            real_workflow_tracker.get_workflow_state("exp-run")
            == WorkflowState.GENERATING_COMMANDS
        )
        real_event_manager.notify(
            DockerBuildStartedEvent(
                service_id="experiment",
                service_name="picoquic",
                dockerfile_path="/path/Dockerfile",
            )
        )
        assert (
            real_workflow_tracker.get_workflow_state("exp-run")
            == WorkflowState.BUILDING_DOCKER
        )

        real_workflow_tracker.set_workflow_state("exp-run", WorkflowState.DEPLOYING)
        real_workflow_tracker.set_workflow_state("exp-run", WorkflowState.RUNNING)
        real_event_manager.notify(
            OutputCollectionStartedEvent(
                environment_id="env-1",
                environment_name="docker_compose",
                environment_type="docker_compose",
            )
        )
        assert (
            real_workflow_tracker.get_workflow_state("exp-run")
            == WorkflowState.COLLECTING_OUTPUTS
        )
        real_event_manager.notify(
            OutputCollectionCompletedEvent(
                environment_id="env-1",
                environment_name="docker_compose",
                environment_type="docker_compose",
                outputs={},
                total_outputs=0,
            )
        )
        assert (
            real_workflow_tracker.get_workflow_state("exp-run")
            == WorkflowState.ANALYZING_RESULTS
        )

    def test_output_collection_defaults_to_the_unknown_event_handler(self):
        """A typed observer without output handlers gets them in on_unknown_event."""
        from panther.core.events.environment.events import (
            OutputCollectionCompletedEvent,
            OutputCollectionStartedEvent,
        )
        from panther.core.observer.base.typed_observer_interface import ITypedObserver

        class UnknownRecorder(ITypedObserver):
            def __init__(self):
                super().__init__()
                self.unknown = []

            def on_unknown_event(self, event):
                self.unknown.append(type(event).__name__)
                return True

        obs = UnknownRecorder()
        obs.on_event(
            OutputCollectionStartedEvent(
                environment_id="env-1",
                environment_name="docker_compose",
                environment_type="docker_compose",
            )
        )
        obs.on_event(
            OutputCollectionCompletedEvent(
                environment_id="env-1",
                environment_name="docker_compose",
                environment_type="docker_compose",
                outputs={},
                total_outputs=0,
            )
        )
        assert obs.unknown == [
            "OutputCollectionStartedEvent",
            "OutputCollectionCompletedEvent",
        ]

    def test_the_new_table_entries_default_to_the_unknown_event_handler(
        self, real_storage_observer
    ):
        """The storage observer still stores the three classes the table gained.

        A failed build, a modified command and a rendered configuration reach
        on_unknown_event by default.
        """
        from panther.core.events.service.events import (
            CommandModifiedEvent,
            ConfigGeneratedEvent,
            DockerBuildFailedEvent,
        )

        for event in (
            DockerBuildFailedEvent("svc-1", "pico", "/D", "boom"),
            CommandModifiedEvent("svc-1", "pico", "run", "a", "strace a", "strace"),
            ConfigGeneratedEvent("net-1", "docker-compose", "/x/docker-compose.yml"),
        ):
            assert real_storage_observer.on_event(event)
        real_storage_observer.flush_all()

        stored = {
            stored_event.get("type") or stored_event.get("event_type")
            for stored_event in real_storage_observer.query_events()
        }
        assert {
            "service.error",
            "service.command_modified",
            "service.config_generated",
        } <= stored

    def test_the_three_new_classes_reach_their_own_typed_handler(self):
        """The typed table routes each to its own handler, not to on_unknown_event."""
        from panther.core.events.service.events import (
            CommandModifiedEvent,
            ConfigGeneratedEvent,
            DockerBuildFailedEvent,
        )
        from panther.core.observer.base.typed_observer_interface import ITypedObserver

        class Routed(ITypedObserver):
            """Record which handler each event reaches."""

            def __init__(self):
                super().__init__()
                self.calls = []

            def on_docker_build_failed(self, event):
                self.calls.append("on_docker_build_failed")
                return True

            def on_command_modified(self, event):
                self.calls.append("on_command_modified")
                return True

            def on_config_generated(self, event):
                self.calls.append("on_config_generated")
                return True

            def on_unknown_event(self, event):
                self.calls.append("on_unknown_event")
                return True

        observer = Routed()
        for event in (
            DockerBuildFailedEvent("svc-1", "pico", "/D", "boom"),
            CommandModifiedEvent("svc-1", "pico", "run", "a", "strace a", "strace"),
            ConfigGeneratedEvent("net-1", "docker-compose", "/x/docker-compose.yml"),
        ):
            observer.on_event(event)

        assert observer.calls == [
            "on_docker_build_failed",
            "on_command_modified",
            "on_config_generated",
        ]

    def test_experiment_initialized_sets_created_state(
        self, real_state_observer, real_workflow_tracker
    ):
        """on_experiment_initialized sets workflow to CREATED."""
        from panther.core.events.experiment.events import ExperimentInitializedEvent
        from panther.core.observer.workflow import WorkflowState

        event = ExperimentInitializedEvent(experiment_id="exp-init-001")
        result = real_state_observer.on_experiment_initialized(event)

        assert result is True
        assert real_state_observer.current_experiment_id == "exp-init-001"
        state = real_workflow_tracker.get_workflow_state("exp-init-001")
        assert state == WorkflowState.CREATED

    def test_workflow_state_transitions(
        self, real_state_observer, real_workflow_tracker
    ):
        """StateEventObserver drives valid workflow state transitions."""
        from panther.core.events.environment.events import (
            EnvironmentSetupStartedEvent,
            OutputCollectionCompletedEvent,
            OutputCollectionStartedEvent,
        )
        from panther.core.events.experiment.events import (
            ExperimentInitializedEvent,
            ExperimentPluginLoadingStartedEvent,
        )
        from panther.core.events.service.events import (
            CommandGenerationStartedEvent,
            DockerBuildStartedEvent,
        )
        from panther.core.events.test.events import TestExecutionStartedEvent
        from panther.core.observer.workflow import WorkflowState

        # Initialize
        init_event = ExperimentInitializedEvent(experiment_id="exp-lifecycle")
        real_state_observer.on_experiment_initialized(init_event)
        exp_id = "exp-lifecycle"

        real_state_observer.on_experiment_plugin_loading_started(
            ExperimentPluginLoadingStartedEvent(experiment_id=exp_id)
        )
        assert (
            real_workflow_tracker.get_workflow_state(exp_id)
            == WorkflowState.LOADING_PLUGINS
        )

        real_state_observer.on_command_generation_started(
            CommandGenerationStartedEvent(
                service_id="experiment",
                service_name="picoquic",
                phase="build",
            )
        )
        assert (
            real_workflow_tracker.get_workflow_state(exp_id)
            == WorkflowState.GENERATING_COMMANDS
        )

        real_state_observer.on_docker_build_started(
            DockerBuildStartedEvent(
                service_id="experiment",
                service_name="picoquic",
                dockerfile_path="/path/Dockerfile",
            )
        )
        assert (
            real_workflow_tracker.get_workflow_state(exp_id)
            == WorkflowState.BUILDING_DOCKER
        )

        # Deployment
        real_state_observer.on_environment_setup_started(
            EnvironmentSetupStartedEvent(
                environment_id="env-1",
                environment_name="docker_compose",
                environment_type="docker_compose",
            )
        )
        assert (
            real_workflow_tracker.get_workflow_state(exp_id) == WorkflowState.DEPLOYING
        )

        # Running
        real_state_observer.on_test_execution_started(
            TestExecutionStartedEvent(test_id="t-1")
        )
        assert real_workflow_tracker.get_workflow_state(exp_id) == WorkflowState.RUNNING

        real_state_observer.on_output_collection_started(
            OutputCollectionStartedEvent(
                environment_id="env-1",
                environment_name="docker_compose",
                environment_type="docker_compose",
            )
        )
        assert (
            real_workflow_tracker.get_workflow_state(exp_id)
            == WorkflowState.COLLECTING_OUTPUTS
        )

        # Analyzing results (via output_collection completed)
        real_state_observer.on_output_collection_completed(
            OutputCollectionCompletedEvent(
                environment_id="env-1",
                environment_name="docker_compose",
                environment_type="docker_compose",
                outputs={},
                total_outputs=0,
            )
        )
        assert (
            real_workflow_tracker.get_workflow_state(exp_id)
            == WorkflowState.ANALYZING_RESULTS
        )

    def test_experiment_failed(self, real_state_observer, real_workflow_tracker):
        """on_experiment_failed transitions to FAILED from any state."""
        from panther.core.events.experiment.events import (
            ExperimentFailedEvent,
            ExperimentInitializedEvent,
        )
        from panther.core.observer.workflow import WorkflowState

        init_event = ExperimentInitializedEvent(experiment_id="exp-fail")
        real_state_observer.on_experiment_initialized(init_event)

        fail_event = ExperimentFailedEvent(
            experiment_id="exp-fail",
            error_message="Critical error",
        )
        real_state_observer.on_experiment_failed(fail_event)
        assert (
            real_workflow_tracker.get_workflow_state("exp-fail") == WorkflowState.FAILED
        )

    def test_get_state_history(self, real_state_observer, real_workflow_tracker):
        """get_state_history returns the workflow tracker's history."""
        from panther.core.events.experiment.events import ExperimentInitializedEvent

        event = ExperimentInitializedEvent(experiment_id="exp-history")
        real_state_observer.on_experiment_initialized(event)

        history = real_state_observer.get_state_history("exp-history")
        assert len(history) >= 1
        assert history[0]["new_state"] == "created"

    def test_plugin_loading_failed_forces_fail(
        self, real_state_observer, real_workflow_tracker
    ):
        """on_experiment_plugin_loading_failed forces workflow to FAILED."""
        from panther.core.events.experiment.events import (
            ExperimentInitializedEvent,
            ExperimentPluginLoadingFailedEvent,
            ExperimentPluginLoadingStartedEvent,
        )
        from panther.core.observer.workflow import WorkflowState

        init = ExperimentInitializedEvent(experiment_id="exp-plugin-fail")
        real_state_observer.on_experiment_initialized(init)

        real_state_observer.on_experiment_plugin_loading_started(
            ExperimentPluginLoadingStartedEvent(experiment_id="exp-plugin-fail")
        )

        real_state_observer.on_experiment_plugin_loading_failed(
            ExperimentPluginLoadingFailedEvent(
                experiment_id="exp-plugin-fail",
                error_message="Missing dependency",
            )
        )
        assert (
            real_workflow_tracker.get_workflow_state("exp-plugin-fail")
            == WorkflowState.FAILED
        )


# ---------------------------------------------------------------------------
# StorageObserver tests
# ---------------------------------------------------------------------------


class TestStorageObserver:
    """Test real StorageObserver functionality."""

    def test_initialization(self, real_storage_observer, tmp_path):
        """StorageObserver initializes with correct storage path and state."""
        from panther.core.observer.impl.storage_observer import StorageObserver

        obs = real_storage_observer
        assert isinstance(obs, StorageObserver)
        assert obs.storage_path.exists()
        assert obs.pending_events == []
        assert obs.storage_stats["events_stored"] == 0

    def test_storage_path_created(self, tmp_path):
        """StorageObserver creates its storage directory."""
        from panther.core.observer.impl.storage_observer import StorageObserver

        storage_dir = tmp_path / "new_storage"
        obs = StorageObserver(
            storage_path=str(storage_dir),
            auto_backup=False,
            log_level="WARNING",
        )
        assert obs.storage_path == storage_dir
        assert storage_dir.exists()

    def test_on_test_execution_started_stores_event(self, real_storage_observer):
        """on_test_execution_started adds event to pending_events."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        event = TestExecutionStartedEvent(test_id="test-001")
        result = real_storage_observer.on_test_execution_started(event)

        assert result is True
        assert len(real_storage_observer.pending_events) == 1

    def test_on_test_completed_stores_and_flushes(self, real_storage_observer):
        """on_test_completed stores event and flushes to disk."""
        from panther.core.events.test.events import TestCompletedEvent

        event = TestCompletedEvent(
            test_id="test-002",
            test_name="quic_transfer",
        )
        result = real_storage_observer.on_test_completed(event)

        assert result is True
        # Events should be flushed (pending cleared)
        events_file = real_storage_observer.storage_path / "events.jsonl"
        assert events_file.exists()

    def test_on_test_failed_writes_error_log(self, real_storage_observer):
        """on_test_failed writes to error_events.jsonl."""
        from panther.core.events.test.events import TestFailedEvent

        event = TestFailedEvent(
            test_id="test-003",
            test_name="quic_retry",
            error_message="Timeout",
        )
        result = real_storage_observer.on_test_failed(event)

        assert result is True
        error_file = real_storage_observer.storage_path / "error_events.jsonl"
        assert error_file.exists()

    def test_on_experiment_completed_flushes_all(self, real_storage_observer):
        """on_experiment_completed flushes the events, results and statistics."""
        from panther.core.events.experiment.events import ExperimentCompletedEvent
        from panther.core.events.test.events import (
            TestCompletedEvent,
            TestExecutionStartedEvent,
        )

        # Record a result first: a completed test flushes the pending events
        real_storage_observer.on_test_execution_started(
            TestExecutionStartedEvent(test_id="tid-1")
        )
        real_storage_observer.on_test_completed(
            TestCompletedEvent(test_id="tid-1", test_name="quic_transfer")
        )
        # The next test starts, and its event is still pending
        real_storage_observer.on_test_execution_started(
            TestExecutionStartedEvent(test_id="tid-2")
        )
        pending = real_storage_observer.pending_events
        assert [(e["event_type"], e["test_id"]) for e in pending] == [
            ("test.started", "tid-2")
        ]

        event = ExperimentCompletedEvent(experiment_id="exp-1")
        result = real_storage_observer.on_experiment_completed(event)

        assert result is True
        # All pending should be flushed
        assert len(real_storage_observer.pending_events) == 0
        # The results export, holding the recorded result, and the statistics
        # are written too
        storage_path = real_storage_observer.storage_path
        exports = list(storage_path.glob("test_results_*.json"))
        assert len(exports) == 1
        data = json.loads(exports[0].read_text())
        assert [(r["test_name"], r["result"]) for r in data["results"]] == [
            ("quic_transfer", True)
        ]
        assert (storage_path / "storage_statistics.json").exists()

    def test_get_storage_statistics(self, real_storage_observer):
        """get_storage_statistics counts events by type and results by test."""
        from panther.core.events.test.events import TestCompletedEvent, TestFailedEvent

        real_storage_observer.on_test_completed(
            TestCompletedEvent(test_id="t-ok", test_name="quic_transfer")
        )
        real_storage_observer.on_test_failed(
            TestFailedEvent(test_id="t-bad", test_name="quic_retry")
        )

        stats = real_storage_observer.get_storage_statistics()

        assert stats["storage_path"] == str(real_storage_observer.storage_path)
        assert stats["pending_events"] == 0
        assert "category_counts" in stats
        assert stats["events_by_type"] == {"test.completed": 1, "test.failed": 1}
        assert stats["results_manager_stats"] == {
            "by_test": {"quic_transfer": 1, "quic_retry": 1},
            "by_category": {"default": {"success": 1, "failure": 1}},
        }

    def test_a_failed_test_is_recorded_as_a_failure(self, real_storage_observer):
        """A completed test counts as a success and a failed one as a failure."""
        from panther.core.events.test.events import TestCompletedEvent, TestFailedEvent

        real_storage_observer.on_test_completed(
            TestCompletedEvent(test_id="t-ok", test_name="quic_transfer")
        )
        real_storage_observer.on_test_failed(
            TestFailedEvent(test_id="t-bad", test_name="quic_retry")
        )

        summary = real_storage_observer.results_manager.get_summary()
        assert (summary["successful"], summary["failed"]) == (1, 1)

    def test_each_recorded_result_is_logged_at_debug(self, tmp_path):
        """Every result the observer records gets one DEBUG line."""
        from panther.core.events.test.events import TestCompletedEvent, TestFailedEvent
        from panther.core.observer.impl.storage_observer import StorageObserver

        obs = StorageObserver(
            storage_path=str(tmp_path / "results_logged"), log_level="DEBUG"
        )
        handler = RecordingHandler()
        obs.logger.addHandler(handler)
        try:
            obs.on_test_completed(
                TestCompletedEvent(test_id="t-ok", test_name="quic_transfer")
            )
            obs.on_test_failed(TestFailedEvent(test_id="t-bad", test_name="quic_retry"))
        finally:
            obs.logger.removeHandler(handler)

        recorded = [m for m in handler.messages if m.startswith("Result recorded")]
        assert recorded == [
            "Result recorded: quic_transfer -> pass",
            "Result recorded: quic_retry -> fail",
        ]

    def test_initialization_line_counts_the_live_storage_observers(self, tmp_path):
        """The INFO line at init says how many per-path observers are live."""
        from panther.core.observer.impl.storage_observer import StorageObserver

        before = StorageObserver.get_instance_count()
        StorageObserver(storage_path=str(tmp_path / "first"), log_level="WARNING")
        second = StorageObserver(storage_path=str(tmp_path / "second"))

        log_text = (second.storage_path / "storage_observer.log").read_text()
        assert f"({before + 2} storage observers live)" in log_text

    @pytest.mark.parametrize(
        ("error_type", "severity"),
        [
            ("critical_timeout", "critical"),
            ("TimeoutWarning", "warning"),
            ("timeout", "error"),
            (None, "error"),
        ],
    )
    def test_error_type_decides_the_severity_first(
        self, real_storage_observer, error_type, severity
    ):
        """A service error is stored with the severity its error_type names."""
        from panther.core.events.service.events import ServiceErrorEvent

        real_storage_observer.on_event(
            ServiceErrorEvent(
                service_id="svc-1",
                service_name="server",
                error_message="boom",
                error_type=error_type,
            )
        )

        error_file = real_storage_observer.storage_path / "error_events.jsonl"
        stored = [json.loads(line) for line in error_file.read_text().splitlines()]
        assert [entry["severity"] for entry in stored] == [severity]

    def test_query_events_empty(self, real_storage_observer):
        """query_events returns empty list when no events stored."""
        events = real_storage_observer.query_events()
        assert events == []

    def test_query_events_reads_the_typed_handlers_event_type(
        self, real_storage_observer
    ):
        """An event a typed handler stored is found by its type."""
        from panther.core.events.test.events import TestCompletedEvent

        real_storage_observer.on_test_completed(
            TestCompletedEvent(test_id="t-ok", test_name="quic_transfer")
        )

        found = real_storage_observer.query_events(event_type="test.completed")
        assert [event["test_name"] for event in found] == ["quic_transfer"]

    def test_is_interested_accepts_all_by_default(self, real_storage_observer):
        """StorageObserver with no filters is interested in all event types."""
        assert real_storage_observer.is_interested("test.started") is True
        assert real_storage_observer.is_interested("experiment.completed") is True
        assert real_storage_observer.is_interested("") is True

    def test_get_priority(self, real_storage_observer):
        """StorageObserver has medium priority (50)."""
        assert real_storage_observer.get_priority() == 50

    def test_singleton_per_path(self, tmp_path):
        """StorageObserver uses singleton pattern per storage path."""
        from panther.core.observer.impl.storage_observer import StorageObserver

        path1 = tmp_path / "singleton_a"
        path1.mkdir()
        obs1 = StorageObserver(
            storage_path=str(path1), auto_backup=False, log_level="WARNING"
        )
        obs2 = StorageObserver(
            storage_path=str(path1), auto_backup=False, log_level="WARNING"
        )
        assert obs1 is obs2

    def test_event_type_filter(self, tmp_path):
        """StorageObserver respects event_type_filters."""
        from panther.core.observer.impl.storage_observer import StorageObserver

        path = tmp_path / "filtered_storage"
        path.mkdir()
        obs = StorageObserver(
            storage_path=str(path),
            auto_backup=False,
            log_level="WARNING",
            event_type_filters=["test.", "experiment."],
        )

        assert obs.is_interested("test.completed") is True
        assert obs.is_interested("experiment.started") is True
        assert obs.is_interested("metrics.summary") is False


# ---------------------------------------------------------------------------
# CommandAuditObserver tests
# ---------------------------------------------------------------------------


class TestCommandAuditObserver:
    """Test real CommandAuditObserver functionality."""

    @pytest.fixture
    def command_audit_observer(self, tmp_path):
        """Create a CommandAuditObserver writing its audit file under tmp_path."""
        from panther.core.observer.impl.command_audit_observer import (
            CommandAuditObserver,
        )

        return CommandAuditObserver(output_dir=tmp_path / "audit")

    def test_initialization(self, command_audit_observer, tmp_path):
        """CommandAuditObserver initializes with output dir and empty history."""
        from panther.core.observer.impl.command_audit_observer import (
            CommandAuditObserver,
        )

        obs = command_audit_observer
        assert isinstance(obs, CommandAuditObserver)
        assert obs.output_dir.exists()
        assert obs.command_history == {}
        assert obs.generation_in_progress == {}

    def test_on_command_generation_started(self, command_audit_observer):
        """on_command_generation_started tracks in-progress generation."""
        from panther.core.events.service.events import CommandGenerationStartedEvent

        event = CommandGenerationStartedEvent(
            service_id="svc-1",
            service_name="picoquic",
            phase="build",
            config={"timeout": 60},
        )
        command_audit_observer.on_command_generation_started(event)

        assert "picoquic_build" in command_audit_observer.generation_in_progress
        gen_info = command_audit_observer.generation_in_progress["picoquic_build"]
        assert gen_info["service_name"] == "picoquic"
        assert gen_info["phase"] == "build"

    def test_on_command_generated(self, command_audit_observer):
        """on_command_generated records the command and saves audit trail."""
        from panther.core.events.service.events import CommandGeneratedEvent

        event = CommandGeneratedEvent(
            service_id="svc-1",
            service_name="picoquic",
            phase="build",
            command="docker build -t picoquic .",
            command_type="docker",
        )
        command_audit_observer.on_command_generated(event)

        assert "picoquic_build" in command_audit_observer.command_history
        records = command_audit_observer.command_history["picoquic_build"]
        assert len(records) == 1
        assert records[0]["command"] == "docker build -t picoquic ."

        # Audit file should be written
        assert command_audit_observer.audit_file.exists()

    def test_on_command_modified(self, command_audit_observer):
        """on_command_modified appends the modification to its service's list."""
        from panther.core.events.service.events import (
            CommandGeneratedEvent,
            CommandModifiedEvent,
        )

        # First generate a command
        gen_event = CommandGeneratedEvent(
            service_id="svc-2",
            service_name="aioquic",
            phase="run",
            command="python server.py",
            command_type="python",
        )
        command_audit_observer.on_command_generated(gen_event)

        # Then modify it
        mod_event = CommandModifiedEvent(
            service_id="svc-2",
            service_name="aioquic",
            phase="run",
            original_command="python server.py",
            modified_command="python server.py --host 0.0.0.0",
            modifier="docker_compose",
        )
        command_audit_observer.on_command_modified(mod_event)

        mods = command_audit_observer.modifications["aioquic"]
        assert len(mods) == 1
        assert mods[0]["modifier"] == "docker_compose"

    def test_get_audit_summary(self, command_audit_observer):
        """get_audit_summary returns statistics dict."""
        summary = command_audit_observer.get_audit_summary()

        assert "audit_file" in summary
        assert "statistics" in summary
        assert "last_updated" in summary
        stats = summary["statistics"]
        assert "total_services" in stats
        assert "total_commands" in stats
        assert "total_modifications" in stats

    def test_on_config_generated(self, command_audit_observer):
        """on_config_generated stores config generation record."""
        from panther.core.events.service.events import ConfigGeneratedEvent

        event = ConfigGeneratedEvent(
            service_id="config-gen",
            config_type="docker_compose",
            config_path="/tmp/docker-compose.yml",
            services_included=["picoquic", "aioquic"],
            config_content="version: '3'",
        )
        command_audit_observer.on_config_generated(event)

        assert "config_generation" in command_audit_observer.command_history
        configs = command_audit_observer.command_history["config_generation"]
        assert len(configs) == 1
        assert configs[0]["config_type"] == "docker_compose"


# ---------------------------------------------------------------------------
# ResultsManager tests
# ---------------------------------------------------------------------------


class TestResultsManager:
    """Test real ResultsManager functionality."""

    @pytest.fixture
    def results_manager(self, tmp_path):
        """Create a real ResultsManager with output directed to tmp_path."""
        from panther.core.observer.management.results_manager import ResultsManager

        return ResultsManager(output_dir=str(tmp_path / "results"))

    def test_initialization(self, results_manager):
        """ResultsManager initializes with empty aggregator."""
        summary = results_manager.get_summary()
        assert summary["total_tests"] == 0
        assert summary["successful"] == 0
        assert summary["failed"] == 0

    def test_on_event_with_test_result(self, results_manager):
        """on_event processes TestResultEvent and aggregates it."""
        from panther.core.events.test.events import TestResultEvent

        event = TestResultEvent(
            name="test.completed",
            test_name="quic_handshake",
            result=True,
            data={"duration": 5.2},
        )
        results_manager.on_event(event)

        summary = results_manager.get_summary()
        assert summary["total_tests"] == 1

    def test_multiple_results(self, results_manager):
        """Multiple test results are aggregated correctly."""
        from panther.core.events.test.events import TestResultEvent

        events = [
            TestResultEvent(
                name="test.completed",
                test_name="test_1",
                result=True,
                data={},
            ),
            TestResultEvent(
                name="test.failed",
                test_name="test_2",
                result=False,
                data={},
            ),
            TestResultEvent(
                name="test.completed",
                test_name="test_3",
                result=True,
                data={},
            ),
        ]
        for event in events:
            results_manager.on_event(event)

        summary = results_manager.get_summary()
        assert summary["total_tests"] == 3
        assert summary["successful"] == 2
        assert summary["failed"] == 1

    def test_get_all_results(self, results_manager):
        """get_all_results returns all collected results."""
        from panther.core.events.test.events import TestResultEvent

        event = TestResultEvent(
            name="test.completed",
            test_name="sample_test",
            result=True,
            data={"key": "value"},
        )
        results_manager.on_event(event)

        all_results = results_manager.get_all_results()
        assert len(all_results) == 1
        assert all_results[0]["test_name"] == "sample_test"

    def test_export_results_json(self, results_manager, tmp_path):
        """export_results creates a JSON file."""
        from panther.core.events.test.events import TestResultEvent

        event = TestResultEvent(
            name="test.completed",
            test_name="export_test",
            result=True,
            data={},
        )
        results_manager.on_event(event)

        path = results_manager.export_results("json", "test_output.json")
        assert path != ""
        assert Path(path).exists()

        with open(path) as f:
            data = json.load(f)
        assert "summary" in data
        assert "results" in data

    def test_clear_results(self, results_manager):
        """clear_results empties the aggregator."""
        from panther.core.events.test.events import TestResultEvent

        event = TestResultEvent(
            name="test.completed",
            test_name="clear_test",
            result=True,
            data={},
        )
        results_manager.on_event(event)
        results_manager.clear_results()

        summary = results_manager.get_summary()
        assert summary["total_tests"] == 0

    def test_is_interested(self, results_manager):
        """ResultsManager is interested in result event types."""
        assert results_manager.is_interested("test.result") is True
        assert results_manager.is_interested("test.result.quic") is True
        assert results_manager.is_interested("test.execution_started") is False

    def test_register_callback(self, results_manager):
        """Callbacks are triggered when matching events arrive."""
        from panther.core.events.test.events import TestResultEvent

        callback_results = []

        def on_result(event):
            callback_results.append(event.test_name)

        results_manager.register_callback("test.completed", on_result)

        event = TestResultEvent(
            name="test.completed",
            test_name="callback_test",
            result=True,
            data={},
        )
        results_manager.on_event(event)

        assert "callback_test" in callback_results


# ---------------------------------------------------------------------------
# ObserverFactory tests
# ---------------------------------------------------------------------------


class TestObserverFactory:
    """Test real ObserverFactory functionality."""

    def test_initialization(self, real_observer_factory, tmp_path):
        """ObserverFactory creates an observer of each default type."""
        from panther.core.observer.factory import ObserverFactory
        from panther.core.observer.impl import (
            ExperimentObserver,
            LoggerObserver,
            MetricsObserver,
            StorageObserver,
        )

        factory = real_observer_factory
        assert isinstance(factory, ObserverFactory)

        expected = {
            "logger": LoggerObserver,
            "event_logger": LoggerObserver,
            "metrics": MetricsObserver,
            "storage": StorageObserver,
            "experiment": ExperimentObserver,
        }
        for observer_type, observer_class in expected.items():
            obs = factory.create_observer(
                observer_type,
                output_dir=str(tmp_path / observer_type),
                storage_path=str(tmp_path / observer_type / "storage"),
                publish_metrics=False,
                collect_system_metrics=False,
                enable_real_time_monitoring=False,
                auto_backup=False,
                log_level="WARNING",
            )
            assert isinstance(obs, observer_class), observer_type

    def test_create_metrics_observer(self, real_observer_factory, tmp_path):
        """Factory creates a real MetricsObserver."""
        from panther.core.observer.impl.metrics_observer import MetricsObserver

        obs = real_observer_factory.create_observer(
            "metrics",
            publish_metrics=False,
            collect_system_metrics=False,
            enable_real_time_monitoring=False,
            log_level="WARNING",
            output_dir=str(tmp_path / "factory_metrics"),
        )
        assert isinstance(obs, MetricsObserver)

    def test_create_storage_observer(self, real_observer_factory, tmp_path):
        """Factory creates a real StorageObserver."""
        from panther.core.observer.impl.storage_observer import StorageObserver

        obs = real_observer_factory.create_observer(
            "storage",
            storage_path=str(tmp_path / "factory_storage"),
            auto_backup=False,
            log_level="WARNING",
        )
        assert isinstance(obs, StorageObserver)
        assert obs.storage_path.exists()

    def test_create_unknown_type_raises(self, real_observer_factory):
        """Creating an unknown observer type raises ValueError."""
        with pytest.raises(ValueError, match="Unknown observer type"):
            real_observer_factory.create_observer("nonexistent_type")

    def test_register_and_get_observer(self, real_observer_factory):
        """Named observers can be registered and retrieved."""
        mock_observer = MagicMock()
        real_observer_factory.register_observer("test_obs", mock_observer)

        retrieved = real_observer_factory.get_observer("test_obs")
        assert retrieved is mock_observer

    def test_unregister_observer(self, real_observer_factory):
        """Named observers can be unregistered."""
        mock_observer = MagicMock()
        real_observer_factory.register_observer("removable", mock_observer)
        assert real_observer_factory.unregister_observer("removable") is True
        assert real_observer_factory.get_observer("removable") is None

    def test_unregister_nonexistent_returns_false(self, real_observer_factory):
        """Unregistering a nonexistent observer returns False."""
        assert real_observer_factory.unregister_observer("ghost") is False

    def test_create_metrics_reads_passed_global_config(self, tmp_path):
        """create_metrics applies the passed config to the existing factory."""
        from panther.config.core.models.global_config import GlobalConfig
        from panther.core.observer.factory import create_metrics, get_observer_factory

        factory = get_observer_factory()
        kept = MagicMock()
        factory.register_observer("kept", kept)
        config = GlobalConfig()
        config.observers.metrics.publish_interval = 7

        obs = create_metrics(
            global_config=config,
            output_dir=str(tmp_path / "metrics"),
            publish_metrics=False,
            collect_system_metrics=False,
            enable_real_time_monitoring=False,
        )

        assert obs.publish_interval == 7
        assert get_observer_factory() is factory
        assert factory.get_observer("kept") is kept

    def test_create_storage_reads_passed_global_config(self, tmp_path):
        """create_storage takes its defaults from the passed config; kwargs win."""
        from panther.config.core.models.global_config import GlobalConfig
        from panther.core.observer.factory import create_storage, get_observer_factory

        get_observer_factory()
        config = GlobalConfig()
        config.observers.storage.log_level = "DEBUG"

        from_config = create_storage(
            global_config=config,
            output_dir=str(tmp_path / "from_config"),
            auto_backup=False,
        )
        overridden = create_storage(
            global_config=config,
            output_dir=str(tmp_path / "overridden"),
            auto_backup=False,
            log_level="ERROR",
        )

        assert from_config.log_level == "DEBUG"
        assert overridden.log_level == "ERROR"

    def test_auto_register_with_event_manager(
        self, real_observer_factory, real_event_manager, tmp_path
    ):
        """auto_register=True registers the observer with the EventManager."""
        real_observer_factory.set_event_manager(real_event_manager)

        obs = real_observer_factory.create_observer(
            "metrics",
            auto_register=True,
            publish_metrics=False,
            collect_system_metrics=False,
            enable_real_time_monitoring=False,
            log_level="WARNING",
            output_dir=str(tmp_path / "auto_reg_metrics"),
        )

        # Observer should be findable by type in event manager
        found = real_event_manager.get_observer_by_type(type(obs))
        assert found is obs


# ---------------------------------------------------------------------------
# EventManager tests
# ---------------------------------------------------------------------------


class EventRecorder:
    """An observer that keeps every event it is given."""

    def __init__(self):
        self.received = []

    def on_event(self, event):
        self.received.append(event)


class EqualRecorder(EventRecorder):
    """A recorder that equals every other one of its class."""

    def __eq__(self, other):
        """Return True for any recorder of this class."""
        return isinstance(other, EqualRecorder)

    def __hash__(self):
        """Return the hash that equal recorders share."""
        return hash(EqualRecorder)


#: What an observer is registered for, and what it is unregistered from: None is
#: every event type
SUBSCRIBED_AND_REMOVED = [
    (None, None),
    (["test.execution_started"], ["test.execution_started"]),
    (["test.execution_started"], None),
]


class TestEventManager:
    """Test real EventManager functionality."""

    def test_initialization(self, real_event_manager):
        """EventManager initializes with empty observer lists."""
        from panther.core.observer.management.event_manager import EventManager

        em = real_event_manager
        assert isinstance(em, EventManager)
        metrics = em.get_metrics()
        assert metrics["processed"] == 0
        assert metrics["errors"] == 0

    def test_register_and_notify_observer(self, real_event_manager):
        """Observers registered for specific events receive those events."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        mock_observer = MagicMock()
        mock_observer.is_interested.return_value = True
        real_event_manager.register_observer(
            mock_observer, ["test.execution_started"], priority=5
        )

        event = TestExecutionStartedEvent(test_id="tid-notify")
        result = real_event_manager.notify(event)

        assert result is True
        mock_observer.on_event.assert_called_once_with(event)

    def test_global_observer_receives_all(self, real_event_manager):
        """Global observers (no event_types filter) receive all events."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        mock_observer = MagicMock()
        mock_observer.is_interested.return_value = True
        real_event_manager.register_observer(mock_observer, None, priority=0)

        event = TestExecutionStartedEvent(test_id="tid-global")
        real_event_manager.notify(event)

        mock_observer.on_event.assert_called()

    def test_unregister_observer(self, real_event_manager):
        """Unregistered observers no longer receive events."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        mock_observer = MagicMock()
        mock_observer.is_interested.return_value = True
        real_event_manager.register_observer(mock_observer, ["test.execution_started"])
        real_event_manager.unregister_observer(
            mock_observer, ["test.execution_started"]
        )

        event = TestExecutionStartedEvent(test_id="tid-unreg")
        real_event_manager.notify(event)

        mock_observer.on_event.assert_not_called()

    @pytest.mark.parametrize("subscribed, removed", SUBSCRIBED_AND_REMOVED)
    def test_an_observer_that_cannot_be_compared_keeps_no_other_registered(
        self, real_event_manager, subscribed, removed
    ):
        """Another observer is unregistered beside it, and it keeps its events."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        class Incomparable(EventRecorder):
            def __ne__(self, other):
                raise RuntimeError("comparison broke")

        odd, healthy = Incomparable(), EventRecorder()
        real_event_manager.register_observer(odd, subscribed)
        real_event_manager.register_observer(healthy, subscribed)

        real_event_manager.unregister_observer(healthy, removed)

        event = TestExecutionStartedEvent(test_id="tid-incomparable")
        real_event_manager.notify(event)
        assert healthy.received == []
        assert odd.received == [event]

    @pytest.mark.parametrize("subscribed, removed", SUBSCRIBED_AND_REMOVED)
    def test_unregistering_an_observer_leaves_an_equal_one_registered(
        self, real_event_manager, subscribed, removed
    ):
        """Only the instance given is removed, not another one equal to it."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        registered, equal = EqualRecorder(), EqualRecorder()
        assert registered == equal
        real_event_manager.register_observer(registered, subscribed)

        real_event_manager.unregister_observer(equal, removed)

        event = TestExecutionStartedEvent(test_id="tid-equal")
        real_event_manager.notify(event)
        assert registered.received == [event]

    def test_an_observer_given_no_priority_is_registered_at_its_own(
        self, real_event_manager
    ):
        """No priority means get_priority(): an int, else 0; a given one wins."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        call_order = []

        class Ranked:
            def __init__(self, name, own_priority):
                self.name = name
                self.own_priority = own_priority

            def get_priority(self):
                return self.own_priority

            def is_interested(self, event_type):
                return True

            def on_event(self, event):
                call_order.append(self.name)

        class Unranked:
            def is_interested(self, event_type):
                return True

            def on_event(self, event):
                call_order.append("unranked")

        real_event_manager.register_observer(Ranked("low", 1))
        real_event_manager.register_observer(Ranked("high", 30))
        real_event_manager.register_observer(Ranked("not an int", "90"))
        real_event_manager.register_observer(Unranked())
        real_event_manager.register_observer_once(
            Ranked("scoped", 20), "scoped_probe", scope="test"
        )
        real_event_manager.register_observer(Ranked("given", 1), priority=25)

        priorities = {
            getattr(observer, "name", "unranked"): priority
            for priority, observer in real_event_manager.global_observers
        }
        assert priorities == {
            "high": 30,
            "given": 25,
            "scoped": 20,
            "low": 1,
            "not an int": 0,
            "unranked": 0,
        }

        real_event_manager.notify(TestExecutionStartedEvent(test_id="tid-own"))
        assert call_order[:4] == ["high", "given", "scoped", "low"]
        assert sorted(call_order[4:]) == ["not an int", "unranked"]

    def test_the_state_observer_registers_at_its_own_priority(self, tmp_path):
        """The experiment registers its state observer without a priority."""
        from panther.config.core.models.global_config import GlobalConfig
        from panther.core.experiment_observer import ExperimentObserverMixin
        from panther.core.observer.impl.state_observer import StateEventObserver
        from panther.core.observer.management.event_manager import EventManager
        from panther.core.observer.workflow.workflow_tracker import WorkflowStateTracker

        EventManager.reset_instance()

        class Experiment(ExperimentObserverMixin):
            def __init__(self):
                self.global_config = GlobalConfig()
                self.event_manager = EventManager.get_instance()
                self.workflow_tracker = WorkflowStateTracker()
                self.logger = logging.Logger("tests.state_observer_priority")

        experiment = Experiment()
        try:
            experiment.register_state_event_observer()
            registered = [
                (priority, observer)
                for priority, observer in experiment.event_manager.global_observers
                if isinstance(observer, StateEventObserver)
            ]
        finally:
            EventManager.reset_instance()

        assert registered == [
            (experiment.state_observer.get_priority(), experiment.state_observer)
        ]
        assert experiment.state_observer.get_priority() == 100

    def test_priority_ordering(self, real_event_manager):
        """Higher priority observers are notified first."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        call_order = []

        class OrderedObserver:
            def __init__(self, name):
                self.name = name

            def is_interested(self, event_type):
                return True

            def on_event(self, event):
                call_order.append(self.name)

        obs_low = OrderedObserver("low")
        obs_high = OrderedObserver("high")

        real_event_manager.register_observer(
            obs_low, ["test.execution_started"], priority=1
        )
        real_event_manager.register_observer(
            obs_high, ["test.execution_started"], priority=10
        )

        event = TestExecutionStartedEvent(test_id="tid-priority")
        real_event_manager.notify(event)

        assert call_order == ["high", "low"]

    def test_event_history_tracking(self, real_event_manager):
        """Events are recorded in event_history."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        event = TestExecutionStartedEvent(test_id="tid-history")
        real_event_manager.notify(event)

        history = real_event_manager.get_event_history()
        assert len(history) >= 1

    def test_metrics_tracking(self, real_event_manager):
        """Event processing metrics are updated."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        event = TestExecutionStartedEvent(test_id="tid-metrics")
        real_event_manager.notify(event)

        metrics = real_event_manager.get_metrics()
        assert metrics["processed"] >= 1

    def test_register_observer_once(self, real_event_manager):
        """register_observer_once prevents duplicate registration."""
        mock_observer = MagicMock()
        mock_observer.is_interested.return_value = True

        result1 = real_event_manager.register_observer_once(
            mock_observer, "unique_obs", scope="test"
        )
        result2 = real_event_manager.register_observer_once(
            mock_observer, "unique_obs", scope="test"
        )

        # Second call returns existing observer, not a new registration
        assert result1 is mock_observer
        assert result2 is mock_observer
        assert real_event_manager.has_observer("unique_obs") is True

    def test_cleanup_scoped_observers(self, real_event_manager):
        """cleanup_scoped_observers removes all observers in a scope."""
        mock_observer = MagicMock()
        real_event_manager.register_observer_once(
            mock_observer, "scoped_obs", scope="experiment"
        )
        assert real_event_manager.has_observer("scoped_obs") is True

        real_event_manager.cleanup_scoped_observers("experiment")
        assert real_event_manager.has_observer("scoped_obs") is False

    @pytest.mark.parametrize(
        "first, last", [("test", "experiment"), ("experiment", "test")]
    )
    def test_an_observer_in_two_scopes_keeps_its_events_until_the_last_is_cleaned(
        self, real_event_manager, caplog, first, last
    ):
        """All its subscriptions stay with the last id, then go with it.

        The logged count is of ids: it counts the one taken out of the first scope,
        although its observer stays subscribed.
        """
        from panther.core.events.test.events import (
            TestCompletedEvent,
            TestExecutionStartedEvent,
        )

        def notify_both(test_id):
            events = [
                TestExecutionStartedEvent(test_id=test_id),
                TestCompletedEvent(test_id=test_id),
            ]
            for event in events:
                real_event_manager.notify(event)
            return events

        observer = EventRecorder()
        for scope, event_type in (
            ("test", TestExecutionStartedEvent(test_id="any").get_type()),
            ("experiment", TestCompletedEvent(test_id="any").get_type()),
        ):
            real_event_manager.register_observer_once(
                observer, f"in-{scope}", scope=scope, event_types=[event_type]
            )

        logger = real_event_manager.logger
        caplog.set_level(logging.INFO, logger=logger.name)
        recorder = RecordingHandler()
        logger.addHandler(recorder)
        try:
            real_event_manager.cleanup_scoped_observers(first)
        finally:
            logger.removeHandler(recorder)

        assert recorder.messages == [f"Cleaned up 1 observers from scope '{first}'"]
        assert real_event_manager.has_observer(f"in-{first}") is False
        assert real_event_manager.has_observer(f"in-{last}") is True
        sent = notify_both("tid-one-scope-left")
        assert observer.received == sent

        real_event_manager.cleanup_scoped_observers(last)

        assert real_event_manager.has_observer(f"in-{last}") is False
        notify_both("tid-no-scope-left")
        assert observer.received == sent

    def test_an_observer_with_two_ids_in_one_scope_goes_with_the_scope(
        self, real_event_manager
    ):
        """The scope's own ids do not keep the observer subscribed."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        observer = EventRecorder()
        for observer_id in ("one", "two"):
            real_event_manager.register_observer_once(
                observer, observer_id, scope="test"
            )

        real_event_manager.cleanup_scoped_observers("test")

        real_event_manager.notify(TestExecutionStartedEvent(test_id="tid-two-ids"))
        assert observer.received == []

    def test_an_id_left_in_a_scope_takes_nothing_from_another_one(
        self, real_event_manager
    ):
        """An interrupt in a cleanup's last step leaves such an id behind."""
        from panther.core.events.test.events import TestCompletedEvent

        # No public call leaves the scope in this state
        real_event_manager._scoped_observers["test"].add("reused")
        observer = EventRecorder()
        real_event_manager.register_observer_once(
            observer, "reused", scope="experiment"
        )

        real_event_manager.cleanup_scoped_observers("test")

        assert real_event_manager.get_scoped_observer_count() == {"experiment": 1}
        assert real_event_manager.has_observer("reused") is True
        event = TestCompletedEvent(test_id="tid-reused")
        real_event_manager.notify(event)
        assert observer.received == [event]

    def test_an_equal_observer_in_another_scope_does_not_keep_one_subscribed(
        self, real_event_manager
    ):
        """Only an id that holds the same instance keeps its subscription."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        cleaned, equal = EqualRecorder(), EqualRecorder()
        real_event_manager.register_observer_once(cleaned, "cleaned", scope="test")
        real_event_manager.register_observer_once(equal, "equal", scope="experiment")

        real_event_manager.cleanup_scoped_observers("test")

        real_event_manager.notify(TestExecutionStartedEvent(test_id="tid-equal-id"))
        assert cleaned.received == []

    def test_observer_error_isolation(self, real_event_manager):
        """Observer errors don't prevent other observers from receiving events."""
        from panther.core.events.test.events import TestExecutionStartedEvent

        class FailingObserver:
            def is_interested(self, event_type):
                return True

            def on_event(self, event):
                raise ValueError("Observer crashed")

        class WorkingObserver:
            def __init__(self):
                self.received = []

            def is_interested(self, event_type):
                return True

            def on_event(self, event):
                self.received.append(event)

        failing = FailingObserver()
        working = WorkingObserver()

        # Register failing at higher priority so it runs first
        real_event_manager.register_observer(
            failing, ["test.execution_started"], priority=10
        )
        real_event_manager.register_observer(
            working, ["test.execution_started"], priority=1
        )

        event = TestExecutionStartedEvent(test_id="tid-isolation")
        real_event_manager.notify(event)

        # Working observer should still receive the event
        assert len(working.received) == 1


# ---------------------------------------------------------------------------
# Integration tests
# ---------------------------------------------------------------------------


class TestObserverSystemIntegration:
    """Integration tests for observer system components working together."""

    def test_event_manager_notifies_real_observers(
        self,
        real_event_manager,
        real_storage_observer,
        real_state_observer,
        real_workflow_tracker,
    ):
        """EventManager distributes events to registered real observers.

        Uses TestExecutionStartedEvent which both StateEventObserver and
        StorageObserver explicitly handle (via on_test_execution_started).
        StateEventObserver advances workflow to RUNNING (requires prior
        experiment init + DEPLOYING state). StorageObserver adds to
        pending_events via _store_test_event.
        """
        from panther.core.events.experiment.events import ExperimentInitializedEvent
        from panther.core.events.test.events import TestExecutionStartedEvent
        from panther.core.observer.workflow import WorkflowState

        # Register both observers as global
        real_event_manager.register_observer(real_state_observer, None, priority=10)
        real_event_manager.register_observer(real_storage_observer, None, priority=3)

        # Initialize experiment so state observer has context
        init_event = ExperimentInitializedEvent(experiment_id="int-001")
        real_event_manager.notify(init_event)
        assert (
            real_workflow_tracker.get_workflow_state("int-001") == WorkflowState.CREATED
        )

        # Advance to DEPLOYING so test_execution_started can transition to RUNNING
        real_workflow_tracker.set_workflow_state(
            "int-001", WorkflowState.LOADING_PLUGINS
        )
        real_workflow_tracker.set_workflow_state(
            "int-001", WorkflowState.GENERATING_COMMANDS
        )
        real_workflow_tracker.set_workflow_state(
            "int-001", WorkflowState.BUILDING_DOCKER
        )
        real_workflow_tracker.set_workflow_state("int-001", WorkflowState.DEPLOYING)

        # Send a test event that both observers explicitly handle
        test_event = TestExecutionStartedEvent(test_id="int-test-001")
        real_event_manager.notify(test_event)

        # StateEventObserver should have advanced to RUNNING
        assert (
            real_workflow_tracker.get_workflow_state("int-001") == WorkflowState.RUNNING
        )

        # StorageObserver should have stored the test event
        assert len(real_storage_observer.pending_events) >= 1

    def test_state_observer_with_event_manager(
        self, real_event_manager, real_state_observer, real_workflow_tracker
    ):
        """StateEventObserver correctly processes events distributed by EventManager."""
        from panther.core.events.experiment.events import ExperimentInitializedEvent
        from panther.core.observer.workflow import WorkflowState

        real_event_manager.register_observer(
            real_state_observer, ["experiment.initialized"], priority=10
        )

        event = ExperimentInitializedEvent(experiment_id="integrated-exp")
        real_event_manager.notify(event)

        state = real_workflow_tracker.get_workflow_state("integrated-exp")
        assert state == WorkflowState.CREATED

    def test_factory_created_observers_work_with_event_manager(
        self, real_observer_factory, real_event_manager, tmp_path
    ):
        """Observers created by ObserverFactory work correctly with EventManager.

        Uses StorageObserver (which accepts all event types via is_interested)
        rather than MetricsObserver (which only accepts 'metrics.*' events).
        """
        from panther.core.events.test.events import TestExecutionStartedEvent

        real_observer_factory.set_event_manager(real_event_manager)

        storage_obs = real_observer_factory.create_observer(
            "storage",
            name="test_storage",
            auto_register=True,
            storage_path=str(tmp_path / "integration_storage"),
            auto_backup=False,
            log_level="WARNING",
        )

        event = TestExecutionStartedEvent(test_id="fint-001")
        real_event_manager.notify(event)

        assert len(storage_obs.pending_events) >= 1

    def test_full_test_lifecycle_through_event_system(
        self,
        real_event_manager,
        real_storage_observer,
        real_state_observer,
        real_workflow_tracker,
    ):
        """Full test lifecycle flows through multiple observers via EventManager.

        Uses StateEventObserver (workflow transitions) and StorageObserver
        (event persistence) to verify the full lifecycle. MetricsObserver
        is excluded because its is_interested() only accepts 'metrics.*'
        events through EventManager routing.
        """
        from panther.core.events.experiment.events import ExperimentInitializedEvent
        from panther.core.events.test.events import (
            TestCompletedEvent,
            TestExecutionStartedEvent,
        )
        from panther.core.observer.workflow import WorkflowState

        real_event_manager.register_observer(real_storage_observer, None, priority=5)
        real_event_manager.register_observer(real_state_observer, None, priority=10)

        # 1. Initialize experiment (only StateEventObserver handles this)
        init_event = ExperimentInitializedEvent(experiment_id="lifecycle-exp")
        real_event_manager.notify(init_event)
        exp_id = "lifecycle-exp"

        # Verify state observer processed it
        assert real_workflow_tracker.get_workflow_state(exp_id) == WorkflowState.CREATED

        # 2. Advance workflow manually for test focus
        real_workflow_tracker.set_workflow_state(exp_id, WorkflowState.LOADING_PLUGINS)
        real_workflow_tracker.set_workflow_state(
            exp_id, WorkflowState.GENERATING_COMMANDS
        )
        real_workflow_tracker.set_workflow_state(exp_id, WorkflowState.BUILDING_DOCKER)
        real_workflow_tracker.set_workflow_state(exp_id, WorkflowState.DEPLOYING)

        # 3. Start test (both observers handle this)
        test_start = TestExecutionStartedEvent(test_id="lc-001")
        real_event_manager.notify(test_start)

        # State observer should have advanced
        assert real_workflow_tracker.get_workflow_state(exp_id) == WorkflowState.RUNNING
        # StorageObserver should have stored the test event
        assert len(real_storage_observer.pending_events) >= 1

        # 4. Complete test (StorageObserver handles and flushes)
        test_complete = TestCompletedEvent(
            test_id="lc-001",
            test_name="lifecycle_test",
        )
        real_event_manager.notify(test_complete)

        # events.jsonl should exist from on_test_completed flush
        events_file = real_storage_observer.storage_path / "events.jsonl"
        assert events_file.exists()


# ---------------------------------------------------------------------------
# WorkflowStateTracker tests (standalone)
# ---------------------------------------------------------------------------


class TestWorkflowStateTracker:
    """Test real WorkflowStateTracker functionality."""

    def test_initialization(self, real_workflow_tracker):
        """WorkflowStateTracker initializes with empty state."""
        from panther.core.observer.workflow.workflow_tracker import WorkflowStateTracker

        assert isinstance(real_workflow_tracker, WorkflowStateTracker)
        assert real_workflow_tracker.get_all_workflow_states() == {}

    def test_set_initial_state(self, real_workflow_tracker):
        """First state must be CREATED."""
        from panther.core.observer.workflow import WorkflowState

        result = real_workflow_tracker.set_workflow_state(
            "exp-1", WorkflowState.CREATED
        )
        assert result is True
        assert (
            real_workflow_tracker.get_workflow_state("exp-1") == WorkflowState.CREATED
        )

    def test_reject_non_created_initial_state(self, real_workflow_tracker):
        """Setting initial state to anything other than CREATED fails."""
        from panther.core.observer.workflow import WorkflowState

        result = real_workflow_tracker.set_workflow_state(
            "exp-2", WorkflowState.RUNNING
        )
        assert result is False
        assert real_workflow_tracker.get_workflow_state("exp-2") is None

    def test_valid_transition(self, real_workflow_tracker):
        """Valid state transitions succeed."""
        from panther.core.observer.workflow import WorkflowState

        real_workflow_tracker.set_workflow_state("exp-3", WorkflowState.CREATED)
        result = real_workflow_tracker.set_workflow_state(
            "exp-3", WorkflowState.LOADING_PLUGINS
        )
        assert result is True
        assert (
            real_workflow_tracker.get_workflow_state("exp-3")
            == WorkflowState.LOADING_PLUGINS
        )

    def test_invalid_transition(self, real_workflow_tracker):
        """Invalid state transitions are rejected."""
        from panther.core.observer.workflow import WorkflowState

        real_workflow_tracker.set_workflow_state("exp-4", WorkflowState.CREATED)
        # Can't jump from CREATED to RUNNING
        result = real_workflow_tracker.set_workflow_state(
            "exp-4", WorkflowState.RUNNING
        )
        assert result is False
        assert (
            real_workflow_tracker.get_workflow_state("exp-4") == WorkflowState.CREATED
        )

    def test_force_fail_workflow(self, real_workflow_tracker):
        """force_fail_workflow sets state to FAILED from any state."""
        from panther.core.observer.workflow import WorkflowState

        real_workflow_tracker.set_workflow_state("exp-5", WorkflowState.CREATED)
        result = real_workflow_tracker.force_fail_workflow("exp-5", "test failure")
        assert result is True
        assert real_workflow_tracker.get_workflow_state("exp-5") == WorkflowState.FAILED

    def test_terminal_state_check(self, real_workflow_tracker):
        """is_workflow_in_terminal_state detects COMPLETED and FAILED."""
        from panther.core.observer.workflow import WorkflowState

        real_workflow_tracker.set_workflow_state("exp-6", WorkflowState.CREATED)
        assert real_workflow_tracker.is_workflow_in_terminal_state("exp-6") is False

        real_workflow_tracker.force_fail_workflow("exp-6", "done")
        assert real_workflow_tracker.is_workflow_in_terminal_state("exp-6") is True

    def test_state_history(self, real_workflow_tracker):
        """State transitions are recorded in history."""
        from panther.core.observer.workflow import WorkflowState

        real_workflow_tracker.set_workflow_state("exp-7", WorkflowState.CREATED)
        real_workflow_tracker.set_workflow_state("exp-7", WorkflowState.LOADING_PLUGINS)

        history = real_workflow_tracker.get_state_history("exp-7")
        assert len(history) == 2
        assert history[0]["new_state"] == "created"
        assert history[1]["new_state"] == "loading_plugins"

    def test_get_allowed_transitions(self, real_workflow_tracker):
        """get_allowed_transitions returns valid next states."""
        allowed = real_workflow_tracker.get_allowed_transitions("created")
        assert "loading_plugins" in allowed
        assert "failed" in allowed
        assert "completed" not in allowed

    def test_clear_workflow_state(self, real_workflow_tracker):
        """clear_workflow_state removes a workflow's state."""
        from panther.core.observer.workflow import WorkflowState

        real_workflow_tracker.set_workflow_state("exp-8", WorkflowState.CREATED)
        real_workflow_tracker.clear_workflow_state("exp-8")
        assert real_workflow_tracker.get_workflow_state("exp-8") is None

    def test_empty_experiment_id_raises(self, real_workflow_tracker):
        """Empty experiment ID raises ValueError."""
        from panther.core.observer.workflow import WorkflowState

        with pytest.raises(ValueError, match="cannot be empty"):
            real_workflow_tracker.set_workflow_state("", WorkflowState.CREATED)
