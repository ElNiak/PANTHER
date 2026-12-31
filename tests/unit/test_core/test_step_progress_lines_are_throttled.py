"""``progress.update_interval`` spaces out one step's progress lines.

With the progress bar on, the experiment observer prints a progress line for a
waiting step each time its progress moves. ``progress.update_interval`` is the
shortest gap, in seconds, between two such lines of one step; the step's
completion line always prints.

These tests drive the real ``TestExecutor.execute_steps`` through a real
``StepEventEmitter`` and a real ``EventManager`` to a real ``ExperimentObserver``,
so the progress events arrive at the cadence the wait step sends them: one every
half second for a five-second wait. One fake clock moves the executor's sleeps
and the observer's clock together. The last test reads the line the observer
logs when each step completes.
"""

import logging
import re
from types import SimpleNamespace

import pytest

from panther.config.core.models.experiment import StepsConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.events.step.emitter import StepEventEmitter
from panther.core.observer.impl import experiment_observer as observer_mod
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.execution import test_executor as executor_mod

PROGRESS_LINE = re.compile(r"^⏳ wait \(throttle-test\): .* \[(\d+)%\]$")
COMPLETION_LINE = "✅ wait completed in throttle-test"


class RecordList(logging.Handler):
    """A handler that keeps every record it receives."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class FakeClock:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def run_wait_step(monkeypatch):
    """Return a runner of a five-second wait step watched by an experiment observer.

    The runner takes the ``progress.update_interval`` to configure and returns the
    messages the observer logged. The fixture restores the shared observer
    logger and the event manager afterwards.
    """
    clock = FakeClock()
    monkeypatch.setattr(
        executor_mod, "time", SimpleNamespace(time=clock.time, sleep=clock.sleep)
    )
    monkeypatch.setattr(
        observer_mod, "time", SimpleNamespace(monotonic=clock.time), raising=False
    )
    handler = RecordList()
    # Every ExperimentObserver shares this logger and sets its level when built
    shared_logger = logging.Logger.manager.getLogger("ExperimentObserver")
    saved_level = shared_logger.level

    def run(update_interval: float) -> list:
        EventManager.reset_instance()
        event_manager = EventManager.get_instance()
        observer = observer_mod.ExperimentObserver(
            global_config=GlobalConfig(progress={"update_interval": update_interval})
        )
        assert observer.logger is shared_logger
        observer.logger.addHandler(handler)
        event_manager.register_observer(observer)
        step_emitter = StepEventEmitter(event_manager)
        test_case = SimpleNamespace(
            logger=logging.Logger("test_step_progress_throttle", logging.DEBUG),
            test_config=SimpleNamespace(steps=StepsConfig(wait=5)),
            emitter_registry=SimpleNamespace(
                get_emitter=lambda name: step_emitter if name == "step" else None
            ),
            environment_plugin_manager=[],
            test_name="throttle-test",
        )
        executor_mod.TestExecutor(test_case).execute_steps()
        return [r.getMessage() for r in handler.records]

    yield run

    shared_logger.removeHandler(handler)
    shared_logger.setLevel(saved_level)
    EventManager.reset_instance()


def progress_percentages(messages: list) -> list:
    """Return the percentage of each progress line, in the order printed."""
    return [
        int(match.group(1))
        for match in (PROGRESS_LINE.match(m) for m in messages)
        if match
    ]


def test_lines_closer_than_the_interval_are_held_back(run_wait_step):
    messages = run_wait_step(update_interval=1.2)

    # Events every 0.5 s: a line at 0.5 s, then the first event 1.2 s or more
    # after the last line, at 2.0 s, 3.5 s and 5.0 s.
    assert progress_percentages(messages) == [10, 40, 70, 100]
    assert messages.count(COMPLETION_LINE) == 1
    assert not [m for m in messages if "Progress bar error" in m]


def test_the_default_interval_prints_every_line_of_a_five_second_wait(run_wait_step):
    messages = run_wait_step(update_interval=GlobalConfig().progress.update_interval)

    assert progress_percentages(messages) == [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
    assert messages.count(COMPLETION_LINE) == 1


def test_the_completion_line_prints_when_its_progress_line_is_held_back(
    run_wait_step,
):
    messages = run_wait_step(update_interval=10.0)

    assert progress_percentages(messages) == [10]
    assert messages.count(COMPLETION_LINE) == 1
    assert not [m for m in messages if "Progress bar error" in m]


def test_each_completed_step_line_names_the_step_and_its_duration(run_wait_step):
    messages = run_wait_step(update_interval=GlobalConfig().progress.update_interval)

    # The wait step completes first, then the step run that holds it; the fake
    # clock makes each last exactly the five-second wait.
    assert [m for m in messages if m.startswith("Step completed")] == [
        "Step completed: wait (5.00s)",
        "Step completed: execute_steps (5.00s)",
    ]
