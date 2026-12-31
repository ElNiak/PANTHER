"""A disk below fast_fail.disk_space_threshold_gb ends the run after a test.

Two storage observers read the free disk space during a run: the experiment's,
at the experiment folder, and each test's own, at the test's folder. When
either read less than the limit by the end of a test, the experiment manager
starts no further test: the test that ran keeps its own verdict, and the run
ends as failed, naming the free space it read. With no test left the run keeps
its tests' outcome. It happens only with fast fail on, which under
``fast_fail.test_level`` the setting of the test that just ran decides. Only
the run's own observers count: a manager built while the run goes on registers
its observer under the same id. The free space is a patched reading here; the
disk is never filled.
"""

import gc
import logging
import re
import shutil
import weakref
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

import pytest

from panther.config.core.models.experiment import ExperimentConfig
from panther.core.exceptions.experiment_exceptions import TestExecutionError
from panther.core.exceptions.fast_fail import ResourceExhaustionException
from panther.core.experiment_manager import ExperimentManager
from panther.core.observer.impl.storage_observer import StorageObserver
from panther.core.reporting.status_collector import StatusCollector, TestStatus
from panther.core.test_cases.test_case_impl import TestCase

DiskUsage = namedtuple("DiskUsage", "total used free")

#: What a test case runs between its start and its outcome, short of teardown
PHASES = (
    "setup_services",
    "prepare_services",
    "setup_environment",
    "deploy_services",
    "execute_steps",
    "validate_assertions",
)

#: The limit, in GB, both observers hold here, and a reading on each side of it
LIMIT_GB = 2.0
LOW_GB = 1.25
GOOD_GB = 50.0
LOW_TEXT = (
    "Only 1.25GB disk space remaining, below fast_fail.disk_space_threshold_gb (2.0)"
)


class _Disk:
    """Stand in for shutil.disk_usage: low at the named folders, good elsewhere."""

    def __init__(self):
        self.low = set()
        self.gb = {}
        self.low_readings = []

    def __call__(self, path):
        """Return the free space at a folder, and record a low reading."""
        name = Path(path).name
        is_low = name in self.low
        if is_low:
            self.low_readings.append(name)
        low = self.gb.get(name, LOW_GB)
        free = int((low if is_low else GOOD_GB) * 1024**3)
        return DiskUsage(total=100 * 1024**3, used=100 * 1024**3 - free, free=free)


class _Delivered:
    """Record the events the event manager delivers."""

    def __init__(self):
        self.events = []

    def on_event(self, event):
        """Keep the event."""
        self.events.append(event)

    def named(self, event_type):
        """Return the entity ids of the delivered events of one type, in order."""
        return [e.entity_id for e in self.events if e.get_type() == event_type]

    def run_ends(self):
        """Return the types of the events that end the run, in order."""
        ends = (
            "experiment.finished_early",
            "experiment.failed",
            "experiment.completed",
        )
        return [e.get_type() for e in self.events if e.get_type() in ends]


class _Lines(logging.Handler):
    """Keep the level and message of every line a logger writes."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        """Keep the record's level and message."""
        self.lines.append((record.levelno, record.getMessage()))

    def at(self, level):
        """Return the messages logged at one level."""
        return [message for found, message in self.lines if found == level]


class _Run:
    """A manager with real test cases, its events, its log lines and its disk."""

    def __init__(self, manager, disk):
        self.manager = manager
        self.disk = disk
        self.delivered = _Delivered()
        self.lines = _Lines()
        self.observer_errors = _Lines()

    @property
    def experiment_folder(self):
        """Return the name of the folder the experiment's observer reads."""
        return self.manager.experiment_dir.name

    def started(self):
        """Return the folders' names of the tests that started, in order."""
        return self.delivered.named("test.execution_started")

    def disk_errors(self):
        """Return the event manager's ERROR lines about the low disk."""
        errors = self.observer_errors.at(logging.ERROR)
        return [line for line in errors if LOW_TEXT in line]


@pytest.fixture
def disk():
    """Patch the reading of the free disk space with one a test sets."""
    stand_in = _Disk()
    with patch.object(shutil, "disk_usage", stand_in):
        yield stand_in


@pytest.fixture
def phases():
    """Give every test case phases that do nothing, unless a test sets one."""
    patchers = {
        name: patch.object(TestCase, name)
        for name in (*PHASES, "teardown_environment", "_run_tester_analysis")
    }
    mocks = {name: patcher.start() for name, patcher in patchers.items()}
    mocks["_run_tester_analysis"].return_value = True
    yield mocks
    for patcher in patchers.values():
        patcher.stop()


@pytest.fixture
def build(real_experiment_manager, minimal_test_config, disk, phases):
    """Build a run of named tests, each with its own fast-fail setting or None."""
    listened = []

    def make(
        *tests,
        enabled=True,
        test_level=False,
        limit=LIMIT_GB,
        manager=real_experiment_manager,
    ):
        fast_fail = manager.global_config.fast_fail
        fast_fail.disk_space_threshold_gb = limit
        fast_fail.enabled = enabled
        fast_fail.test_level = test_level
        manager.fast_fail_handler.enabled = enabled
        configs = [
            minimal_test_config.model_copy(
                update={"name": name, "fast_fail_enabled": setting}
            )
            for name, setting in tests
        ]
        with patch.object(
            manager.plugin_manager,
            "validate_experiment_plugins",
            return_value=(True, []),
        ):
            manager.initialize_experiments(ExperimentConfig(tests=configs))
        manager.dry_run = False
        run = _Run(manager, disk)
        manager.event_manager.register_observer(run.delivered)
        for logger, recorder in (
            (manager.logger, run.lines),
            (manager.event_manager.logger, run.observer_errors),
        ):
            logger.addHandler(recorder)
            listened.append((logger, recorder))
        # The fixture built the experiment's observer with the default limit,
        # and the events above were its first check
        observer = _experiment_observer(manager)
        if observer.storage_path == manager.experiment_dir:
            observer.disk_critical_threshold = limit
            observer.last_disk_check = 0
        return run

    yield make
    for logger, recorder in listened:
        logger.removeHandler(recorder)
    real_experiment_manager.cleanup()


@pytest.fixture
def later(real_experiment_manager, build):
    """Build a second manager while the fixture's, the earlier one, is there."""
    managers = []

    def make():
        config = real_experiment_manager.global_config.model_copy(deep=True)
        managers.append(ExperimentManager(config, experiment_name="later"))
        return managers[-1]

    yield make
    for manager in managers:
        manager.cleanup()


def _experiment_observer(manager):
    """Return the storage observer that holds the experiment's id."""
    return manager.event_manager.get_registered_observer("experiment_storage")[0]


def _report(run):
    """Return the experiment's report summary, as the run's end builds it."""
    return StatusCollector(
        run.manager.experiment_dir, fast_fail_handler=run.manager.fast_fail_handler
    ).collect_experiment_summary()


def _assert_stopped_after_the_first_test(run, text=LOW_TEXT):
    """Assert the run ended on the low disk with only its first test started."""
    with pytest.raises(TestExecutionError, match=re.escape(text)) as raised:
        run.manager.run_tests()

    assert isinstance(raised.value.__cause__, ResourceExhaustionException)
    assert run.started() == ["0_first"]
    assert run.delivered.run_ends() == [
        "experiment.finished_early",
        "experiment.failed",
    ]


def _assert_every_test_ran(run, *folders):
    """Assert a low disk was read and logged, and every test ran all the same."""
    assert run.manager.run_tests() is True

    assert run.disk.low_readings
    assert len(run.disk_errors()) == len(run.disk.low_readings)
    assert run.started() == list(folders)
    assert run.delivered.run_ends() == ["experiment.completed"]
    assert getattr(run.manager.fast_fail_handler, "terminating_error", None) is None


def test_a_low_disk_ends_the_run_after_the_test_that_ran(build):
    """The second test never runs, and the run and its report name the low disk."""
    run = build(("first", None), ("second", None), ("third", None))
    run.disk.low = {run.experiment_folder, "0_first"}

    _assert_stopped_after_the_first_test(run)

    # Both observers read the low disk, the end is told once
    assert sorted(run.disk.low_readings) == sorted(run.disk.low)
    (line,) = [m for m in run.lines.at(logging.CRITICAL) if LOW_TEXT in m]
    assert "first" in line
    assert "second" in line
    assert "third" in line
    assert "tests not run (2)" in line
    (end,) = [
        e for e in run.delivered.events if e.get_type() == "experiment.finished_early"
    ]
    assert end.data == {
        "reason": "Critical resource Failure",
        "details": {
            "test_name": "first",
            "error_type": "ResourceExhaustionException",
            "error_category": "resource",
            "error_context": {
                "resource_type": "disk_space",
                "available": LOW_GB,
                "required": LIMIT_GB,
            },
        },
    }
    # The run's handler outlives the run, so its error keeps no frame
    kept = run.manager.fast_fail_handler.terminating_error
    assert (kept.__traceback__, kept.__cause__, kept.__context__) == (None, None, None)
    summary = _report(run)
    assert summary.fast_fail.triggered is True
    assert summary.fast_fail.error_category == "resource"
    assert LOW_TEXT in summary.fast_fail.reason
    (first,) = [test for test in summary.tests if test.name == "0_first"]
    assert first.status is TestStatus.PASSED


@pytest.mark.parametrize("how", ["analysis", "error"])
def test_a_failed_test_keeps_its_own_failure_when_the_run_ends(build, phases, how):
    """A first test that fails, either way a test fails, ends the run the same."""
    run = build(("first", None), ("second", None))
    run.disk.low = {"0_first"}
    if how == "analysis":
        phases["_run_tester_analysis"].return_value = False
    else:
        phases["setup_services"].side_effect = RuntimeError("boom")

    _assert_stopped_after_the_first_test(run)

    (failure,) = [e for e in run.delivered.events if e.get_type() == "test.failed"]
    expected = {"analysis": "Tester analysis failed", "error": "boom"}[how]
    assert failure.data["error_message"] == expected


@pytest.mark.parametrize("whose", ["experiment", "test"])
def test_either_observers_low_reading_ends_the_run(build, whose):
    """One low reading is enough, at the experiment's folder or at the test's.

    The experiment's observer reads the disk on the run's first event, before
    the first test starts; that test runs all the same.
    """
    run = build(("first", None), ("second", None))
    folder = run.experiment_folder if whose == "experiment" else "0_first"
    run.disk.low = {folder}

    _assert_stopped_after_the_first_test(run)

    assert run.disk.low_readings == [folder]


def test_of_two_low_readings_the_tests_own_is_named(build):
    run = build(("first", None), ("second", None))
    run.disk.low = {run.experiment_folder, "0_first"}
    run.disk.gb = {run.experiment_folder: 1.5, "0_first": 0.75}

    _assert_stopped_after_the_first_test(run, text="Only 0.75GB")

    assert sorted(run.disk.low_readings) == sorted(run.disk.low)


@pytest.mark.parametrize("left", ["limit", "reading"])
def test_a_later_managers_observer_does_not_end_an_earlier_run(
    build, later, disk, left
):
    """A manager built while a run goes on brings its limit, or a low reading.

    Its observer takes the experiment's id over, so it reads the disk on the
    earlier run's events, at its own folder and against its own limit.
    """
    second = later()
    taken_over = _experiment_observer(second)
    assert taken_over.storage_path == second.experiment_dir
    taken_over.disk_critical_threshold = LIMIT_GB
    taken_over.last_disk_check = 0
    folder = second.experiment_dir.name
    disk.low = {folder} if left == "reading" else set()
    run = build(("first", None), ("second", None), limit=0.5)
    assert run.manager is not second
    if left == "reading":
        disk.low = set()
    else:
        taken_over.last_disk_check = 0
        disk.low = {folder, run.experiment_folder, "0_first", "1_second"}

    assert run.manager.run_tests() is True

    assert run.started() == ["0_first", "1_second"]
    assert run.delivered.run_ends() == ["experiment.completed"]
    # The low reading was made, and is left to the manager it belongs to
    assert taken_over.take_low_disk_reading().context["available"] == LOW_GB


def test_a_run_beside_an_earlier_manager_still_ends_on_its_own_tests_disk(build, later):
    run = build(("first", None), ("second", None), manager=later())
    run.disk.low = {"0_first"}

    _assert_stopped_after_the_first_test(run)


def test_a_cleaned_up_managers_low_reading_ends_no_later_run(
    build, later, disk, real_experiment_manager
):
    earlier = _experiment_observer(real_experiment_manager)
    disk.low = {real_experiment_manager.experiment_dir.name}
    build(("unrun", None))
    assert disk.low_readings
    real_experiment_manager.cleanup()
    disk.low = set()
    run = build(("first", None), ("second", None), manager=later())
    assert _experiment_observer(run.manager) is not earlier

    assert run.manager.run_tests() is True

    assert run.started() == ["0_first", "1_second"]


def test_an_observer_of_another_folder_under_the_tests_id_ends_no_run(build, tmp_path):
    """A test finds its id taken, as by a test another manager left behind."""
    run = build(("first", None), ("second", None))
    other = StorageObserver(str(tmp_path / "other" / "0_first"))
    other.disk_critical_threshold = LIMIT_GB
    run.manager.event_manager.register_observer_once(
        other, "test_storage_0_first", scope="test"
    )
    run.disk.low = {"0_first"}

    _assert_every_test_ran(run, "0_first", "1_second")

    assert other.take_low_disk_reading().context["available"] == LOW_GB


def test_a_good_reading_later_in_the_test_does_not_undo_a_low_one(build, phases):
    """A disk that was low during the test ends the run, also when it recovered."""
    run = build(("first", None), ("second", None))
    run.disk.low = {run.experiment_folder, "0_first"}
    events = run.manager.event_manager

    def recover():
        run.disk.low = set()
        for observer_id in ("experiment_storage", "test_storage_0_first"):
            events.get_registered_observer(observer_id)[0].last_disk_check = 0

    phases["execute_steps"].side_effect = recover

    _assert_stopped_after_the_first_test(run)

    checked = events.get_registered_observer("experiment_storage")[0].last_disk_check
    assert checked > 0
    assert len(run.disk.low_readings) == 2


def test_with_no_test_left_the_run_keeps_its_outcome(build):
    run = build(("only", None))
    run.disk.low = {run.experiment_folder, "0_only"}

    _assert_every_test_ran(run, "0_only")


@pytest.mark.parametrize("configured", [False, True], ids=["config", "manager"])
def test_with_fast_fail_off_every_test_runs(build, configured):
    """Off in the configuration, or only in the manager's own argument."""
    run = build(("first", None), ("second", None), enabled=configured)
    run.manager.fast_fail_handler.enabled = False
    run.disk.low = {run.experiment_folder, "0_first", "1_second"}

    _assert_every_test_ran(run, "0_first", "1_second")


def test_a_tests_own_setting_off_lets_the_run_go_on(build):
    """Under test_level the test that just ran decides, over the global switch."""
    run = build(("first", False), ("second", True), test_level=True)
    run.disk.low = {run.experiment_folder, "0_first"}

    _assert_every_test_ran(run, "0_first", "1_second")


def test_a_tests_own_setting_on_ends_the_run(build):
    """Under test_level the test that just ran decides, with fast fail off."""
    run = build(("first", True), ("second", False), enabled=False, test_level=True)
    run.disk.low = {"0_first"}

    _assert_stopped_after_the_first_test(run)

    # Its own handler is only read: it logs nothing in the ended test's log
    assert run.manager.test_cases[0].fast_fail_handler.error_count == 0


def test_a_low_reading_of_a_test_with_fast_fail_off_ends_no_later_test(build):
    """Neither observer's reading outlives the test it was taken in."""
    run = build(("first", False), ("second", True), ("third", True), test_level=True)
    run.disk.low = {run.experiment_folder, "0_first"}

    _assert_every_test_ran(run, "0_first", "1_second", "2_third")

    assert sorted(run.disk.low_readings) == sorted(run.disk.low)


def test_an_interrupt_is_not_replaced_by_the_low_disk(build, phases):
    run = build(("first", None), ("second", None))
    run.disk.low = {run.experiment_folder, "0_first"}
    phases["execute_steps"].side_effect = KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run.manager.run_tests()

    assert len(run.disk.low_readings) == 2
    assert run.delivered.run_ends() == ["experiment.failed"]


@pytest.mark.parametrize("missing", ["test_experiment_dir", "fast_fail_handler"])
def test_an_interrupt_outlives_a_test_case_that_cannot_be_read(build, phases, missing):
    """The interrupt arrives, and the test's observers are cleaned up."""
    run = build(("first", None), ("second", None), test_level=True)
    run.disk.low = {run.experiment_folder, "0_first"}

    def interrupt():
        delattr(run.manager.test_cases[0], missing)
        raise KeyboardInterrupt

    phases["execute_steps"].side_effect = interrupt

    with pytest.raises(KeyboardInterrupt):
        run.manager.run_tests()

    count = run.manager.event_manager.get_scoped_observer_count("test")
    assert count == {"test": 0}
    warnings = [m for m in run.lines.at(logging.WARNING) if missing in m]
    assert warnings


def test_a_fast_fail_setting_that_cannot_be_read_ends_nothing(build, phases):
    run = build(("first", True), ("second", True), test_level=True)
    run.disk.low = {"0_first"}

    def lose_the_handler():
        vars(run.manager.test_cases[0]).pop("fast_fail_handler", None)

    phases["execute_steps"].side_effect = lose_the_handler

    _assert_every_test_ran(run, "0_first", "1_second")

    warnings = run.lines.at(logging.WARNING)
    assert len([m for m in warnings if "fast_fail_handler" in m]) == 1


def test_the_raised_low_disk_error_is_freed_once_the_caller_drops_it(build):
    """run_tests keeps no reference to it, so it holds no frame alive."""
    run = build(("first", None), ("second", None))
    run.disk.low = {"0_first"}
    disabled = logging.root.manager.disable
    # A handler that keeps its records would keep the error they name
    logging.disable(logging.CRITICAL)
    gc.disable()
    try:
        with pytest.raises(TestExecutionError) as raised:
            run.manager.run_tests()
        error = weakref.ref(raised.value.__cause__)
        del raised
        assert error() is None
    finally:
        gc.enable()
        logging.disable(disabled)


def test_a_reading_that_cannot_be_asked_for_is_logged_and_the_run_goes_on(build):
    """A failure to ask an observer never replaces the outcome of the test."""
    run = build(("first", None), ("second", None))

    with patch.object(
        StorageObserver, "take_low_disk_reading", side_effect=RuntimeError("broken")
    ):
        assert run.manager.run_tests() is True

    assert run.started() == ["0_first", "1_second"]
    warnings = [m for m in run.lines.at(logging.WARNING) if "broken" in m]
    # Two observers, asked after each of two tests
    assert len(warnings) == 4
