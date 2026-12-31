"""State Event Observer Module.

This module provides a simplified observer that focuses on workflow coordination
and state history recording. Entity-specific state management is now handled
by the event-based state managers in EmitterRegistry.
"""

import logging

from panther.core.events.environment.events import (
    EnvironmentSetupStartedEvent,
    OutputCollectionCompletedEvent,
    OutputCollectionStartedEvent,
)
from panther.core.events.experiment.events import (
    ExperimentCompletedEvent,
    ExperimentExecutionStartedEvent,
    ExperimentFailedEvent,
    ExperimentInitializedEvent,
    ExperimentPluginLoadingFailedEvent,
    ExperimentPluginLoadingStartedEvent,
)
from panther.core.events.service.events import (
    CommandGenerationStartedEvent,
    DockerBuildStartedEvent,
    TesterAnalysisStartedEvent,
)
from panther.core.events.test.events import TestExecutionStartedEvent
from panther.core.observer.base.typed_observer_interface import ITypedObserver
from panther.core.observer.workflow import WorkflowState, WorkflowStateTracker


class StateEventObserver(ITypedObserver):
    """Simplified observer focused on workflow coordination and state history.

    This observer:
    - Tracks experiment-level workflow states for coordination
    - Records state history for debugging and analysis
    - Maintains compatibility with legacy StateManager
    - Lets event-based state managers handle entity-specific transitions

    Each phase event asks the tracker's ``request_workflow_state`` for its
    move, which returns the verdict with the state it was decided from, and a
    refused move is reported with its ``get_allowed_transitions``; a plugin
    loading failure calls its ``force_fail_workflow``, and
    ``get_state_history`` reads its history. A tracker stand-in must provide
    all four.
    """

    # The event types (``BaseEvent.get_type()``) this observer has a handler for.
    # The typed table picks the handler by class, so one type can serve several
    # classes: ``service.preparation_started`` carries command generation and the
    # Docker build, ``service.test_results`` carries the tester analysis.
    WORKFLOW_EVENT_TYPES = frozenset(
        {
            "experiment.initialized",
            "experiment.plugin_loading_started",
            "experiment.plugin_loading_failed",
            "experiment.execution_started",
            "experiment.completed",
            "experiment.failed",
            "service.preparation_started",
            "environment.setup_started",
            "test.execution_started",
            "environment.output_collection_started",
            "environment.output_collection_completed",
            "service.test_results",
        }
    )

    # The service ids of the run's own phase markers: the test case's command
    # generation and Docker build, and the output analyzer's tester analysis.
    # Services announce their own preparation (and an Ivy tester its compile)
    # with the same event classes while the environment is deployed; those
    # events must not move the run's workflow back.
    RUN_MARKER_SERVICE_ID = "experiment"
    ANALYSIS_MARKER_SERVICE_ID = "tester_analysis"

    def __init__(self, workflow_tracker: WorkflowStateTracker, priority: int = 100):
        """Initialize the simplified state event observer.

        Args:
            workflow_tracker: The WorkflowStateTracker instance for workflow coordination
            priority: Observer priority (higher = processed earlier)
        """
        super().__init__()
        self.workflow_tracker = workflow_tracker
        self.priority = priority
        self.logger = logging.getLogger(self.__class__.__name__)

        # Track current experiment for workflow coordination
        self.current_experiment_id = None

    def get_priority(self) -> int:
        """Get the priority for this observer."""
        return self.priority

    def is_interested(self, event_type: str) -> bool:
        """Check if this observer is interested in workflow coordination events."""
        return event_type in self.WORKFLOW_EVENT_TYPES

    def _move_workflow(
        self,
        experiment_id: str,
        state: WorkflowState,
        *,
        unstarted_is_expected: bool = False,
    ) -> None:
        """Ask the tracker for a move and report a refused one at WARNING.

        The report names the state the tracker refused from, which it returns
        with its verdict: a later read could see another caller's move.  With
        ``unstarted_is_expected``, a move refused because the experiment has
        no workflow yet is logged at DEBUG instead: the tracker made no move.
        """
        accepted, current = self.workflow_tracker.request_workflow_state(
            experiment_id, state
        )
        if accepted:
            return
        if current is None and unstarted_is_expected:
            self.logger.debug(
                "Experiment '%s' %s before its workflow started: "
                "no workflow to move",
                experiment_id,
                state.value,
            )
            return
        if current is None:
            self.logger.warning(
                "Workflow '%s' refused its start in %s: a workflow starts in %s",
                experiment_id,
                state.value,
                WorkflowState.CREATED.value,
            )
            return
        allowed = sorted(self.workflow_tracker.get_allowed_transitions(current.value))
        self.logger.warning(
            "Workflow '%s' refused %s -> %s; allowed from %s: %s",
            experiment_id,
            current.value,
            state.value,
            current.value,
            ", ".join(allowed) or "none",
        )

    # Workflow coordination event handlers (simplified)

    def on_experiment_initialized(self, event: ExperimentInitializedEvent) -> bool:
        """Handle experiment initialized - set workflow tracking."""
        try:
            self.current_experiment_id = event.entity_id
            self._move_workflow(event.entity_id, WorkflowState.CREATED)
            self.logger.debug(
                f"Workflow coordination: experiment {event.entity_id} initialized"
            )
        except Exception as e:
            self.logger.error(
                f"Error setting experiment initialized state for {event.entity_id}: {e}"
            )
        return True

    def on_experiment_plugin_loading_started(
        self, event: ExperimentPluginLoadingStartedEvent
    ) -> bool:
        """Handle plugin loading phase."""
        try:
            if self.current_experiment_id:
                self._move_workflow(
                    self.current_experiment_id, WorkflowState.LOADING_PLUGINS
                )
        except Exception as e:
            self.logger.error(
                f"Error setting plugin loading state for experiment {self.current_experiment_id}: {e}"
            )
        return True

    def on_command_generation_started(
        self, event: CommandGenerationStartedEvent
    ) -> bool:
        """Handle command generation phase: only the test case's marker moves it."""
        try:
            if (
                self.current_experiment_id
                and event.entity_id == self.RUN_MARKER_SERVICE_ID
            ):
                self._move_workflow(
                    self.current_experiment_id, WorkflowState.GENERATING_COMMANDS
                )
        except Exception as e:
            self.logger.error(
                f"Error setting command generation state for experiment {self.current_experiment_id}: {e}"
            )
        return True

    def on_docker_build_started(self, event: DockerBuildStartedEvent) -> bool:
        """Handle Docker build phase: only the test case's marker moves it."""
        try:
            if (
                self.current_experiment_id
                and event.entity_id == self.RUN_MARKER_SERVICE_ID
            ):
                self._move_workflow(
                    self.current_experiment_id, WorkflowState.BUILDING_DOCKER
                )
        except Exception as e:
            self.logger.error(
                f"Error setting docker build state for experiment {self.current_experiment_id}: {e}"
            )
        return True

    def on_environment_setup_started(self, event: EnvironmentSetupStartedEvent) -> bool:
        """Handle deployment phase."""
        try:
            if self.current_experiment_id:
                self._move_workflow(self.current_experiment_id, WorkflowState.DEPLOYING)
        except Exception as e:
            self.logger.error(
                f"Error setting deployment state for experiment {self.current_experiment_id}: {e}"
            )
        return True

    def on_test_execution_started(self, event: TestExecutionStartedEvent) -> bool:
        """Handle test execution phase."""
        try:
            if self.current_experiment_id:
                self._move_workflow(self.current_experiment_id, WorkflowState.RUNNING)
        except Exception as e:
            self.logger.error(
                f"Error setting test execution state for experiment {self.current_experiment_id}: {e}"
            )
        return True

    def on_output_collection_started(self, event: OutputCollectionStartedEvent) -> bool:
        """Handle output collection phase."""
        try:
            if self.current_experiment_id:
                self._move_workflow(
                    self.current_experiment_id, WorkflowState.COLLECTING_OUTPUTS
                )
        except Exception as e:
            self.logger.error(
                f"Error setting output collection state for experiment {self.current_experiment_id}: {e}"
            )
        return True

    def on_output_collection_completed(
        self, event: OutputCollectionCompletedEvent
    ) -> bool:
        """Handle transition to analysis phase."""
        try:
            if self.current_experiment_id:
                self._move_workflow(
                    self.current_experiment_id, WorkflowState.ANALYZING_RESULTS
                )
        except Exception as e:
            self.logger.error(
                f"Error setting analysis state after output collection for experiment {self.current_experiment_id}: {e}"
            )
        return True

    def on_tester_analysis_started(self, event: TesterAnalysisStartedEvent) -> bool:
        """Handle analysis phase: only the output analyzer's marker moves it."""
        try:
            if (
                self.current_experiment_id
                and event.entity_id == self.ANALYSIS_MARKER_SERVICE_ID
            ):
                self._move_workflow(
                    self.current_experiment_id, WorkflowState.ANALYZING_RESULTS
                )
        except Exception as e:
            self.logger.error(
                f"Error setting tester analysis state for experiment {self.current_experiment_id}: {e}"
            )
        return True

    def on_experiment_execution_started(
        self, event: ExperimentExecutionStartedEvent
    ) -> bool:
        """Handle experiment execution started."""
        try:
            if self.current_experiment_id:
                self._move_workflow(self.current_experiment_id, WorkflowState.RUNNING)
        except Exception as e:
            self.logger.error(
                f"Error setting execution started state for experiment {self.current_experiment_id}: {e}"
            )
        return True

    def on_experiment_completed(self, event: ExperimentCompletedEvent) -> bool:
        """Handle experiment completion."""
        try:
            self._move_workflow(event.entity_id, WorkflowState.COMPLETED)
            self.logger.debug(
                f"Workflow coordination: experiment {event.entity_id} completed"
            )
        except Exception as e:
            self.logger.error(
                f"Error setting completed state for experiment {event.entity_id}: {e}"
            )
        return True

    def on_experiment_failed(self, event: ExperimentFailedEvent) -> bool:
        """Handle experiment failure.

        A run can fail before its workflow starts (its configuration cannot
        be saved, say): it then has no workflow to mark FAILED, and that is
        logged at DEBUG, not reported as a refused move.
        """
        try:
            self._move_workflow(
                event.entity_id, WorkflowState.FAILED, unstarted_is_expected=True
            )
            self.logger.debug(
                f"Workflow coordination: experiment {event.entity_id} failed"
            )
        except Exception as e:
            self.logger.error(
                f"Error setting failed state for experiment {event.entity_id}: {e}"
            )
        return True

    def on_experiment_plugin_loading_failed(
        self, event: ExperimentPluginLoadingFailedEvent
    ) -> bool:
        """Handle plugin loading failure."""
        try:
            if self.current_experiment_id:
                self.workflow_tracker.force_fail_workflow(
                    self.current_experiment_id, "Plugin loading failed"
                )
        except Exception as e:
            self.logger.error(
                f"Error setting plugin loading failure state for experiment {self.current_experiment_id}: {e}"
            )
        return True

    def get_state_history(self, experiment_id: str = None):
        """Get workflow state transition history for debugging."""
        return self.workflow_tracker.get_state_history(experiment_id)
