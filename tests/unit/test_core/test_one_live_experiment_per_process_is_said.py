"""An experiment manager built while another is still open logs one warning.

PANTHER supports one live experiment per process. A manager is open from its
construction until its ``cleanup()`` ends, however it ends; a manager whose
constructor raised never is. Building one while another is open works as before,
and says so once, on the console and in the log file the two then share.

Every manager here is a real one. Each later manager gets a name of its own: two
managers of the same name built within a second share a folder, and so a log.
"""

import gc
import io
import logging
import threading
import weakref
from unittest.mock import patch

import pytest

from panther.core.experiment_manager import ExperimentManager
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.plugin_manager import PluginManager

pytestmark = pytest.mark.usefixtures(
    "no_metrics_observer_left_monitoring", "no_handler_left"
)

# How long a build waits for another thread that the lock should hold back, and
# how long a test waits for a thread that should end
GRACE = 1
LIMIT = 30


class _Warnings(logging.Handler):
    """Keep the message of each record at WARNING or above."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages = []

    def emit(self, record):
        """Keep the record's message."""
        self.messages.append(record.getMessage())


@pytest.fixture(autouse=True)
def real_plugin_manager(monkeypatch):
    """Build every manager with the real plugin manager class.

    A test elsewhere may leave a mock in its place for the rest of the process,
    and a mock keeps every manager it was given alive.
    """
    monkeypatch.setattr("panther.core.experiment_manager.PluginManager", PluginManager)


@pytest.fixture
def first(real_experiment_manager):
    """Return the manager that is open when a test starts."""
    return real_experiment_manager


@pytest.fixture
def warnings(first):
    """Return what the managers say at WARNING or above once the first is built.

    Every manager logs to the logger the first one holds.
    """
    recorder = _Warnings()
    first.logger.addHandler(recorder)
    yield recorder.messages
    first.logger.removeHandler(recorder)


@pytest.fixture
def build(first):
    """Build later managers with the first one's configuration.

    Every manager is cleaned up after the test.
    """
    managers = []

    def make(name):
        manager = ExperimentManager(
            global_config=first.global_config, experiment_name=name
        )
        assert manager.logger is first.logger
        managers.append(manager)
        return manager

    yield make
    for manager in [*managers, first]:
        manager.cleanup()


@pytest.fixture
def name_steps(first, monkeypatch):
    """Return a list of steps, each called with a manager whose name is read."""
    steps = []

    def read(manager):
        for step in list(steps):
            step(manager)
        return vars(manager)["experiment_name"]

    def write(manager, name):
        vars(manager)["experiment_name"] = name

    monkeypatch.setattr(
        ExperimentManager, "experiment_name", property(read, write), raising=False
    )
    yield steps
    steps.clear()


def _log_text(manager):
    """Return the text of the experiment.log in a manager's own folder."""
    return (manager.logs_dir / "experiment.log").read_text(encoding="utf-8")


def test_a_second_experiment_logs_one_warning_that_names_both(first, build, warnings):
    """The warning is said once on the console and once in the later log."""
    console = io.StringIO()
    with LoggerFactory.console_to(console):
        second = build("second")

    [message] = warnings
    assert first.experiment_name in message
    assert second.experiment_name in message
    assert str(second.logs_dir / "experiment.log") in message
    assert "cleanup()" in message
    assert console.getvalue().count(message) == 1
    assert _log_text(second).count(message) == 1
    assert message not in _log_text(first)


def test_the_later_experiments_cleanup_leaves_the_earlier_one_open(
    first, build, warnings
):
    """A third manager's warning names the first, still open, and not the second."""
    second = build("second")
    second.cleanup()
    warnings.clear()

    third = build("third")

    [message] = warnings
    assert first.experiment_name in message
    assert third.experiment_name in message
    assert second.experiment_name not in message


def test_a_third_experiment_names_every_open_one(first, build, warnings):
    """With two managers open, the third one's single warning names them both."""
    second = build("second")
    warnings.clear()

    third = build("third")

    [message] = warnings
    for manager in (first, second, third):
        assert manager.experiment_name in message


def test_experiments_run_one_after_the_other_log_no_warning(first, build, warnings):
    """Once every manager is cleaned up, by hand or by a with block, none is open."""
    first.cleanup()
    with build("second"):
        pass
    with build("third"):
        pass

    assert warnings == []


def test_an_interrupted_cleanup_leaves_nothing_open(first, build, warnings):
    """A KeyboardInterrupt in a cleanup step still ends the experiment."""
    with patch.object(
        first, "_generate_experiment_report", side_effect=KeyboardInterrupt
    ):
        with pytest.raises(KeyboardInterrupt):
            first.cleanup()

    build("second")

    assert warnings == []


def test_a_cleanup_interrupted_at_its_first_log_line_leaves_nothing_open(
    first, build, warnings
):
    """The experiment is closed and its log released, though no step ran."""
    with patch.object(first.logger, "info", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            first.cleanup()

    first.logger.warning("said after the cleanup")
    assert warnings == ["said after the cleanup"]
    assert "said after the cleanup" not in _log_text(first)
    warnings.clear()

    build("second")

    assert warnings == []


def test_an_interrupted_release_of_the_log_leaves_nothing_open(first, build, warnings):
    """The experiment is closed before its log is released."""
    with patch.object(
        LoggerFactory, "release_output_file", side_effect=KeyboardInterrupt
    ):
        with pytest.raises(KeyboardInterrupt):
            first.cleanup()

    build("second")

    assert warnings == []


# By signal, so that a build that waits for its own thread is interrupted and
# lets go of the lock, which would otherwise block every later build
@pytest.mark.timeout(LIMIT, method="signal")
def test_a_cleanup_in_the_middle_of_a_build_on_the_same_thread_ends(
    first, build, warnings, name_steps
):
    """A manager cleaned up while the open ones are read does not stop the build.

    The garbage collector can do that, when it closes a generator that holds a
    manager in a with block. Here the reading of the manager's name does it.
    """

    def clean_up(manager):
        if manager is first:
            name_steps.clear()
            first.cleanup()

    name_steps.append(clean_up)
    second = build("second")

    assert name_steps == []
    second.cleanup()
    warnings.clear()

    build("third")

    assert warnings == []


def test_of_two_experiments_built_at_once_exactly_one_names_the_other(
    first, build, warnings, name_steps
):
    """A build on another thread does not read the open ones while this one does.

    The other build starts while this one reads the first manager's name. It is
    held back there, and then waits, at this one's name, until this one is built.
    A lock let go between this one's reading and its joining would mostly go
    unseen here.
    """
    early_built = threading.Event()
    built = []
    other = threading.Thread(target=lambda: built.append(build("late")), daemon=True)

    def start_the_other(manager):
        if manager is first:
            name_steps[:] = [wait_for_early]
            other.start()
            other.join(timeout=GRACE)

    def wait_for_early(manager):
        its_name = vars(manager)["experiment_name"]
        if threading.current_thread() is other and its_name.endswith("early"):
            early_built.wait(timeout=LIMIT)

    name_steps.append(start_the_other)
    try:
        early = build("early")
    finally:
        early_built.set()
    assert name_steps == [wait_for_early], "the first manager's name was not read"
    other.join(timeout=LIMIT)

    assert not other.is_alive()
    [late] = built
    said = [message for message in warnings if "still open" in message]
    assert len(said) == 2
    names = (early.experiment_name, late.experiment_name)
    assert [all(name in message for name in names) for message in said].count(True) == 1


def test_a_second_cleanup_of_the_same_experiment_changes_nothing(
    first, build, warnings
):
    """Cleaning up a manager again raises nothing and opens nothing."""
    first.cleanup()
    first.cleanup()

    build("second")

    assert warnings == []


def test_a_dropped_manager_is_open_until_it_is_garbage_collected(
    first, build, warnings
):
    """A manager dropped without a cleanup is named until it is garbage collected.

    The process's plugin manager holds it until the next manager is built.
    """
    first.cleanup()
    dropped = weakref.ref(
        ExperimentManager(global_config=first.global_config, experiment_name="dropped")
    )
    name = dropped().experiment_name
    second = build("second")
    [message] = warnings
    assert name in message
    warnings.clear()

    # Also closes the dropped manager's observers, the ones registered
    second.cleanup()
    gc.collect()
    assert dropped() is None
    build("third")

    assert warnings == []


def test_an_experiment_that_fails_while_built_is_not_open(first, build, warnings):
    """A manager whose constructor raised is not named by the next one's warning."""
    first.cleanup()
    with patch(
        "panther.core.experiment_manager.PluginManager",
        side_effect=RuntimeError("the plugin manager failed"),
    ):
        # Kept until the test ends: the error's traceback holds the failed
        # manager, which would otherwise be gone before the next one is built
        with pytest.raises(RuntimeError, match="the plugin manager failed") as raised:
            build("failed")

    build("second")

    assert warnings == []
    assert raised.value is not None
