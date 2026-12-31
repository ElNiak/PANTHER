"""The workflow tracker follows a real run's phases, one cycle per test.

A run starts one cycle per test: the test's RUNNING marker, the test case's
own command-generation and Docker-build markers, the environment setup, the
output collection and the output analyzer's tester analysis. The services'
own preparation events and an Ivy tester's compile event arrive in the same
window and must not move the run, nor may a Docker build under any id but
the test case's marker (for example a service's own build).
"""

import logging
import threading

import pytest

from panther.core.events.environment.events import (
    EnvironmentSetupStartedEvent,
    OutputCollectionCompletedEvent,
    OutputCollectionStartedEvent,
)
from panther.core.events.experiment.events import (
    ExperimentCompletedEvent,
    ExperimentExecutionStartedEvent,
    ExperimentInitializedEvent,
    ExperimentPluginLoadingStartedEvent,
)
from panther.core.events.service.events import (
    CommandGenerationStartedEvent,
    DockerBuildStartedEvent,
    TesterAnalysisStartedEvent,
)
from panther.core.events.test.events import TestExecutionStartedEvent

EXPERIMENT = "global"

ONE_TEST_CYCLE = [
    ("running", "generating_commands"),
    ("generating_commands", "building_docker"),
    ("building_docker", "deploying"),
    ("deploying", "collecting_outputs"),
    ("collecting_outputs", "analyzing_results"),
]


# The single-pass order, which both the old and the per-test table accept.
# States are named by value: importing the workflow package at collection
# would install the logger factory's getLogger patch for every later file.
SINGLE_PASS = (
    "created",
    "loading_plugins",
    "generating_commands",
    "building_docker",
    "deploying",
    "running",
    "collecting_outputs",
    "analyzing_results",
)

TEST_PHASES = (
    "generating_commands",
    "building_docker",
    "deploying",
    "collecting_outputs",
    "analyzing_results",
)


@pytest.fixture
def observer_log(caplog, real_state_observer):
    """Capture the state observer's records, whatever its propagation."""
    logger = real_state_observer.logger
    # A propagating logger already reaches caplog's handler through the root
    attach = not logger.propagate
    if attach:
        logger.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG, logger=logger.name)
    yield caplog
    if attach:
        logger.removeHandler(caplog.handler)


def _walk_to(tracker, state):
    """Move the experiment along the single-pass order up to ``state``."""
    from panther.core.observer.workflow import WorkflowState

    for step in SINGLE_PASS[: SINGLE_PASS.index(state) + 1]:
        assert tracker.set_workflow_state(EXPERIMENT, WorkflowState(step)), step


def _observer_warnings(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "StateEventObserver" and record.levelno >= logging.WARNING
    ]


def _run_one_test(observer, test_id):
    """Send one test's events in the order a run with an Ivy tester sends them."""
    observer.on_test_execution_started(TestExecutionStartedEvent(test_id=test_id))
    observer.on_command_generation_started(
        CommandGenerationStartedEvent(
            service_id="experiment",
            service_name="experiment_services",
            phase="command_generation",
        )
    )
    # A service's own image build, then the test case's build marker
    observer.on_docker_build_started(
        DockerBuildStartedEvent(
            service_id="iut", service_name="picoquic", dockerfile_path="/D"
        )
    )
    observer.on_docker_build_started(
        DockerBuildStartedEvent(
            service_id="experiment",
            service_name="experiment_services",
            dockerfile_path="experiment_dockerfile",
        )
    )
    observer.on_environment_setup_started(
        EnvironmentSetupStartedEvent(
            environment_id="env-1",
            environment_name="docker_compose",
            environment_type="docker_compose",
        )
    )
    # A Docker build under any id but the test case's marker must not move the
    # run while it is deployed. No environment sends build events (they need a
    # service emitter, which no environment sets), so this id only stands for
    # one that is not the marker's
    observer.on_docker_build_started(
        DockerBuildStartedEvent(
            service_id="localhost_single_container",
            service_name="localhost_single_container",
            dockerfile_path="panther/plugins/services/Dockerfile",
        )
    )
    # The environment reads each service's commands: the services announce
    # their own command generation, and the Ivy tester its compile, whose
    # service id is the details dict it passes
    observer.on_command_generation_started(
        CommandGenerationStartedEvent(
            service_id="iut", service_name="picoquic", phase="run"
        )
    )
    observer.on_tester_analysis_started(
        TesterAnalysisStartedEvent(
            service_id={"test": "quic_server_test_stream", "protocol": "quic"},
            tester_name="ivy",
            inputs={},
            analysis_type="tester_analysis",
        )
    )
    observer.on_output_collection_started(
        OutputCollectionStartedEvent(
            environment_id="env-1",
            environment_name="docker_compose",
            environment_type="docker_compose",
        )
    )
    observer.on_output_collection_completed(
        OutputCollectionCompletedEvent(
            environment_id="env-1",
            environment_name="docker_compose",
            environment_type="docker_compose",
            outputs={},
            total_outputs=0,
        )
    )
    observer.on_tester_analysis_started(
        TesterAnalysisStartedEvent(
            service_id="tester_analysis",
            tester_name="Output Analysis",
            inputs={},
            analysis_type="tester_analysis",
        )
    )


def test_a_two_test_run_cycles_through_the_phases(
    real_state_observer, real_workflow_tracker, observer_log
):
    """Each test of a two-test run moves the workflow through every phase."""
    observer = real_state_observer
    observer.on_experiment_initialized(
        ExperimentInitializedEvent(experiment_id=EXPERIMENT)
    )
    observer.on_experiment_plugin_loading_started(
        ExperimentPluginLoadingStartedEvent(experiment_id=EXPERIMENT)
    )
    observer.on_experiment_execution_started(
        ExperimentExecutionStartedEvent(experiment_id=EXPERIMENT, test_count=2)
    )
    _run_one_test(observer, "t-1")
    _run_one_test(observer, "t-2")

    moves = [
        (record["old_state"], record["new_state"])
        for record in real_workflow_tracker.get_state_history(EXPERIMENT)
        if record["old_state"] != record["new_state"]
    ]
    assert moves == [
        (None, "created"),
        ("created", "loading_plugins"),
        ("loading_plugins", "running"),
        *ONE_TEST_CYCLE,
        ("analyzing_results", "running"),
        *ONE_TEST_CYCLE,
    ]
    assert _observer_warnings(observer_log) == []


def test_a_refused_transition_is_reported(
    real_event_manager, real_state_observer, real_workflow_tracker, observer_log
):
    """A move the table refuses is logged once at WARNING, with the allowed set."""
    real_event_manager.register_observer(real_state_observer, None, priority=50)
    real_event_manager.notify(ExperimentInitializedEvent(experiment_id=EXPERIMENT))
    real_event_manager.notify(
        ExperimentExecutionStartedEvent(experiment_id=EXPERIMENT, test_count=1)
    )

    assert _observer_warnings(observer_log) == [
        "Workflow 'global' refused created -> running; "
        "allowed from created: failed, loading_plugins"
    ]
    assert real_workflow_tracker.get_workflow_state(EXPERIMENT).value == "created"


def test_a_refused_start_is_reported(
    real_event_manager, real_state_observer, real_workflow_tracker, observer_log
):
    """experiment.completed for a run with no workflow is logged once at WARNING."""
    real_event_manager.register_observer(real_state_observer, None, priority=50)
    real_event_manager.notify(ExperimentCompletedEvent(experiment_id="never-created"))

    assert _observer_warnings(observer_log) == [
        "Workflow 'never-created' refused its start in completed: "
        "a workflow starts in created"
    ]
    assert real_workflow_tracker.get_workflow_state("never-created") is None


def test_a_refusal_names_the_state_it_was_refused_from(
    real_state_observer, observer_log
):
    """The WARNING names the state the move was refused from.

    The run moves between the refusal and a later read of its state, on the
    same thread inside the refusing call: the report must still name the state
    the tracker refused from. A concurrent caller is the two-thread test's.
    """
    from panther.core.observer.workflow import WorkflowState, WorkflowStateTracker

    class MovedAfterTheRefusal(WorkflowStateTracker):
        """A tracker that moves the run right after a refusal, in the same call."""

        def set_workflow_state(self, experiment_id, state):
            accepted = super().set_workflow_state(experiment_id, state)
            if not accepted:
                super().set_workflow_state(experiment_id, WorkflowState.LOADING_PLUGINS)
            return accepted

    real_state_observer.workflow_tracker = MovedAfterTheRefusal()
    real_state_observer.on_experiment_initialized(
        ExperimentInitializedEvent(experiment_id=EXPERIMENT)
    )
    real_state_observer.on_experiment_execution_started(
        ExperimentExecutionStartedEvent(experiment_id=EXPERIMENT, test_count=1)
    )

    assert _observer_warnings(observer_log) == [
        "Workflow 'global' refused created -> running; "
        "allowed from created: failed, loading_plugins"
    ]


class SeesWhoWaits:
    """A reentrant lock that records whether one thread found it held.

    The tracker builds its lock from its module's ``RLock``; a test puts this
    in its place. The watched thread's first ``with`` records whether another
    thread held the lock and sets ``arrived`` before it waits for the lock, so
    a test can release the holder once the watched thread is queued.
    """

    def __init__(self, watched):
        """Watch the thread named ``watched``."""
        self.lock = threading.RLock()
        self.watched = watched
        self.arrived = threading.Event()
        self.found_held = []

    def __enter__(self):
        """Take the lock, first recording whether the watched thread must wait."""
        free = self.lock.acquire(blocking=False)
        if (
            threading.current_thread().name == self.watched
            and not self.arrived.is_set()
        ):
            self.found_held.append(not free)
            self.arrived.set()
        if not free:
            self.lock.acquire()
        return self

    def __exit__(self, *exc_info):
        """Release the lock."""
        self.lock.release()


def _tracker_parking_the_holder(monkeypatch, lock):
    """Build a tracker on ``lock`` that parks the thread named ``holder``.

    The holder parks inside ``set_workflow_state``, before the move is made,
    until the returned ``resume`` event is set; ``parked`` is set once it is
    there.
    """
    from panther.core.observer.workflow import WorkflowStateTracker, workflow_tracker

    parked = threading.Event()
    resume = threading.Event()

    class ParksTheHolder(WorkflowStateTracker):
        """A tracker that parks the holder's thread inside the decision."""

        def set_workflow_state(self, experiment_id, state):
            if threading.current_thread().name == "holder":
                parked.set()
                resume.wait(timeout=10)
            return super().set_workflow_state(experiment_id, state)

    monkeypatch.setattr(workflow_tracker, "RLock", lambda: lock)
    return ParksTheHolder(), parked, resume


def _hold_then_queue(holder, other, parked, resume, lock):
    """Park the holder in its move, queue the other thread, then release both.

    The holder is released only once the other thread has reached the
    tracker's lock, so the lock alone orders the two moves. Each wait is
    bounded only to keep a broken tracker from hanging the test.
    """
    holder.start()
    try:
        assert parked.wait(timeout=10)
        other.start()
        assert lock.arrived.wait(timeout=10)
    finally:
        resume.set()
        holder.join(timeout=10)
        if other.ident is not None:
            other.join(timeout=10)


def test_a_move_is_decided_under_one_hold_of_the_lock(real_state_observer, monkeypatch):
    """No other caller moves the run while the observer's move is being decided.

    The observer's move parks inside the tracker's ``set_workflow_state``; a
    second thread's move finds the lock held and waits until the first is
    decided, so it is decided from the state the first one left.
    """
    from panther.core.observer.workflow import WorkflowState

    lock = SeesWhoWaits("other")
    tracker, parked, resume = _tracker_parking_the_holder(monkeypatch, lock)
    real_state_observer.workflow_tracker = tracker
    real_state_observer.on_experiment_initialized(
        ExperimentInitializedEvent(experiment_id=EXPERIMENT)
    )

    holder = threading.Thread(
        target=real_state_observer.on_experiment_plugin_loading_started,
        args=(ExperimentPluginLoadingStartedEvent(experiment_id=EXPERIMENT),),
        name="holder",
    )
    other_result = []
    other = threading.Thread(
        # Legal only after the observer's move to LOADING_PLUGINS
        target=lambda: other_result.append(
            tracker.set_workflow_state(EXPERIMENT, WorkflowState.RUNNING)
        ),
        name="other",
    )
    _hold_then_queue(holder, other, parked, resume, lock)

    assert lock.found_held == [True]
    assert other_result == [True]
    moves = [
        (record["old_state"], record["new_state"])
        for record in tracker.get_state_history(EXPERIMENT)
    ]
    assert moves == [
        (None, "created"),
        ("created", "loading_plugins"),
        ("loading_plugins", "running"),
    ]


def test_a_refusal_reads_the_state_under_the_same_hold(
    real_state_observer, observer_log, monkeypatch
):
    """A refused move names the state read under the hold that decided it.

    While the holder's move is being decided, the observer asks, on another
    thread, to complete the run. That thread waits for the lock before it
    reads the state, so its refusal names the state the holder's move left,
    the one the refusal was decided from.
    """
    lock = SeesWhoWaits("other")
    tracker, parked, resume = _tracker_parking_the_holder(monkeypatch, lock)
    real_state_observer.workflow_tracker = tracker
    real_state_observer.on_experiment_initialized(
        ExperimentInitializedEvent(experiment_id=EXPERIMENT)
    )

    holder = threading.Thread(
        target=real_state_observer.on_experiment_plugin_loading_started,
        args=(ExperimentPluginLoadingStartedEvent(experiment_id=EXPERIMENT),),
        name="holder",
    )
    other = threading.Thread(
        # Refused both before and after the holder's move
        target=real_state_observer.on_experiment_completed,
        args=(ExperimentCompletedEvent(experiment_id=EXPERIMENT),),
        name="other",
    )
    _hold_then_queue(holder, other, parked, resume, lock)

    assert lock.found_held == [True]
    assert _observer_warnings(observer_log) == [
        "Workflow 'global' refused loading_plugins -> completed; "
        "allowed from loading_plugins: failed, generating_commands, running"
    ]


def test_the_reserved_service_names_are_the_run_markers():
    """A config refuses a service named after either id the observer acts on."""
    from panther.config.core.models.experiment import RESERVED_SERVICE_NAMES
    from panther.core.observer.impl.state_observer import StateEventObserver

    assert sorted(RESERVED_SERVICE_NAMES) == sorted(
        [
            StateEventObserver.RUN_MARKER_SERVICE_ID,
            StateEventObserver.ANALYSIS_MARKER_SERVICE_ID,
        ]
    )


def test_an_accepted_move_returns_the_state_it_left(real_workflow_tracker):
    """An accepted move returns True with the state the run was in before it."""
    from panther.core.observer.workflow import WorkflowState

    _walk_to(real_workflow_tracker, "created")

    assert real_workflow_tracker.request_workflow_state(
        EXPERIMENT, WorkflowState.LOADING_PLUGINS
    ) == (True, WorkflowState.CREATED)
    assert real_workflow_tracker.get_workflow_state(EXPERIMENT).value == (
        "loading_plugins"
    )


def test_a_refused_move_returns_the_state_it_was_refused_from(real_workflow_tracker):
    """A refused move returns False with the state the run stays in."""
    from panther.core.observer.workflow import WorkflowState

    _walk_to(real_workflow_tracker, "created")

    assert real_workflow_tracker.request_workflow_state(
        EXPERIMENT, WorkflowState.RUNNING
    ) == (False, WorkflowState.CREATED)


def test_a_new_workflow_returns_no_earlier_state(real_workflow_tracker):
    """A run with no workflow starts in CREATED, and no earlier state is returned."""
    from panther.core.observer.workflow import WorkflowState

    assert real_workflow_tracker.request_workflow_state(
        EXPERIMENT, WorkflowState.CREATED
    ) == (True, None)
    assert real_workflow_tracker.get_workflow_state(EXPERIMENT).value == "created"


def test_a_move_needs_an_experiment_id(real_workflow_tracker):
    """An empty experiment id is refused with a ValueError."""
    from panther.core.observer.workflow import WorkflowState

    with pytest.raises(ValueError, match="Experiment ID cannot be empty"):
        real_workflow_tracker.request_workflow_state("", WorkflowState.CREATED)


def test_the_verdict_names_the_state_the_decision_read():
    """The returned state is the one the decision read, whatever the getter says.

    A subclass may read the state from elsewhere through ``get_workflow_state``;
    the move is still decided from the tracker's own record, so that record is
    the state returned.
    """
    from panther.core.observer.workflow import WorkflowState, WorkflowStateTracker

    class ReadsElsewhere(WorkflowStateTracker):
        """A tracker whose getter reports a state the tracker does not hold."""

        def get_workflow_state(self, experiment_id):
            return WorkflowState.FAILED

    tracker = ReadsElsewhere()
    assert tracker.set_workflow_state(EXPERIMENT, WorkflowState.CREATED)

    assert tracker.request_workflow_state(EXPERIMENT, WorkflowState.RUNNING) == (
        False,
        WorkflowState.CREATED,
    )


@pytest.mark.parametrize("state", ("running", *TEST_PHASES))
def test_the_run_can_complete_from_a_running_test(real_workflow_tracker, state):
    """The run may end after RUNNING or after any phase of a test."""
    from panther.core.observer.workflow import WorkflowState

    _walk_to(real_workflow_tracker, state)

    assert real_workflow_tracker.set_workflow_state(EXPERIMENT, WorkflowState.COMPLETED)
    assert real_workflow_tracker.is_workflow_in_terminal_state(EXPERIMENT)


@pytest.mark.parametrize("state", ("created", "loading_plugins"))
def test_the_run_cannot_complete_before_its_tests(real_workflow_tracker, state):
    """Before the tests start, the run cannot become COMPLETED."""
    from panther.core.observer.workflow import WorkflowState

    _walk_to(real_workflow_tracker, state)

    assert not real_workflow_tracker.set_workflow_state(
        EXPERIMENT, WorkflowState.COMPLETED
    )
    assert real_workflow_tracker.get_workflow_state(EXPERIMENT).value == state


@pytest.mark.parametrize("state", TEST_PHASES)
def test_the_next_test_starts_from_any_phase(
    real_state_observer, real_workflow_tracker, observer_log, state
):
    """A test that stops in any phase hands the run over to the next test."""
    real_state_observer.on_experiment_initialized(
        ExperimentInitializedEvent(experiment_id=EXPERIMENT)
    )
    _walk_to(real_workflow_tracker, state)

    real_state_observer.on_test_execution_started(
        TestExecutionStartedEvent(test_id="t-next")
    )

    assert real_workflow_tracker.get_workflow_state(EXPERIMENT).value == "running"
    assert _observer_warnings(observer_log) == []
