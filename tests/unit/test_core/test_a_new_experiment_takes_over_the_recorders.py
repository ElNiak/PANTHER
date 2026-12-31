"""A new experiment closes the recorders an earlier one left and uses its own.

An experiment's recorders are its observers: the event log or debug log, the
metrics, the command audit, the stored events and results, the experiment's
event lines and the workflow state. They are registered in the process-wide
event manager and observer factory, so those of an experiment that was never
cleaned up stay there, also once its manager is gone. The next experiment closes
them, after they stored the events they held in their own folder, and registers
its own; one INFO line says so. An experiment built after a cleanup finds none
and logs nothing about it. An observer that PANTHER did not build stays, also
under a recorder's id.

A recorder that was built and not registered is closed, an experiment whose
constructor fails leaves none of its own registered and warns when it had closed
an earlier one's, and the cleanup of an experiment whose recorders were taken
over leaves the later one's alone.
"""

import functools
import gc
import json
import logging
import threading
import weakref
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.events.test.events import TestCompletedEvent
from panther.core.experiment_manager import ExperimentManager
from panther.core.experiment_observer import ExperimentObserverMixin
from panther.core.observer.factory import get_observer_factory
from panther.core.observer.impl import LoggerObserver, MetricsObserver
from panther.core.observer.impl.command_audit_observer import CommandAuditObserver
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.core.observer.impl.storage_observer import StorageObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.observer.workflow import WorkflowStateTracker
from panther.plugins.plugin_manager import PluginManager

pytestmark = pytest.mark.usefixtures(
    "no_metrics_observer_left_monitoring", "no_handler_left"
)

TAKEN_OVER = "an earlier experiment left registered"
FAILED = "failed to start after it had closed the recorders"
LIMIT = 30  # seconds a test waits for another thread
SECTIONS = ("logger", "metrics", "storage", "experiment", "command_audit")
RECORDERS = {
    "experiment_logger": (LoggerObserver, "create_logger_observer"),
    "experiment_metrics": (MetricsObserver, "register_metric"),
    "experiment_debug_logger": (LoggerObserver, "register_debug_logger"),
    "experiment_command_audit": (
        CommandAuditObserver,
        "register_command_audit_observer",
    ),
    "experiment_state_observer": (None, "register_state_event_observer"),
}
NAMES = ("experiment_logger", "experiment_metrics", "experiment_observer")
CLOSED = ["experiment_logger", "experiment_metrics", "experiment_debug_logger"]


class _Lines(logging.Handler):
    """Keep the level and the message of each record."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records_kept = []

    def emit(self, record):
        """Keep the record."""
        self.records_kept.append((record.levelno, record.getMessage()))

    def at(self, level):
        """Return the messages of one level."""
        return [message for kept, message in self.records_kept if kept == level]


@pytest.fixture(autouse=True)
def clean_process(monkeypatch):
    """Start without observers, names or a mock left by another test."""
    EventManager.reset_instance()
    StorageObserver.clear_instances()
    PluginManager.reset_singleton()
    for name in NAMES:
        get_observer_factory().unregister_observer(name)
    monkeypatch.setattr("panther.core.experiment_manager.PluginManager", PluginManager)


@pytest.fixture
def config(tmp_path):
    """Return a function that builds a configuration with every recorder on."""

    def make(level="INFO", off=(), auto_register=False):
        made = GlobalConfig()
        made.logging.level = level
        made.paths.output_dir = str(tmp_path / "outputs")
        for section in SECTIONS:
            getattr(made.observers, section).enabled = section not in off
        for section in SECTIONS[:4]:
            getattr(made.observers, section).auto_register = auto_register
        made.observers.metrics.collect_system_metrics = False
        made.observers.metrics.enable_real_time_monitoring = True
        return made

    return make


@pytest.fixture
def build(config, mock_docker_client):
    """Return a function that builds a real manager; each is cleaned up after."""
    built = []
    errors = MagicMock()
    for name in ("DockerException", "ImageNotFound", "NotFound", "APIError"):
        setattr(errors, name, type(name, (Exception,), {}))

    def make(name, **settings):
        manager = ExperimentManager(
            global_config=config(**settings), experiment_name=name
        )
        built.append(weakref.ref(manager))
        return manager

    with patch("panther.core.docker_builder.docker_builder.docker") as docker_module:
        docker_module.from_env.return_value = mock_docker_client
        docker_module.errors = errors
        yield make
        for reference in reversed(built):
            if reference() is not None:
                reference().cleanup()


@pytest.fixture
def listen():
    """Return a function that records what every manager logs, given one of them."""
    listening = []

    def start(manager):
        recorder = _Lines()
        manager.logger.addHandler(recorder)
        listening.append((manager.logger, recorder))
        return recorder

    yield start
    for logger, recorder in listening:
        logger.removeHandler(recorder)


def _recorders():
    """Return each recorder registered, by its id, and the experiment observer."""
    events = EventManager.get_instance()
    held = {
        observer_id: events.get_registered_observer(observer_id)
        for observer_id in [*RECORDERS, "experiment_storage"]
    }
    found = {name: entry[0] for name, entry in held.items() if entry is not None}
    named = get_observer_factory().get_observer("experiment_observer")
    return found if named is None else {**found, "experiment_observer": named}


def _subscribed():
    return [observer for _, observer in EventManager.get_instance().global_observers]


def _files_handlers_write(folder: Path):
    """Return the names of the files right in a folder that a handler writes."""
    names = set()
    for logger in [logging.root, *logging.root.manager.loggerDict.values()]:
        for handler in getattr(logger, "handlers", []):
            path = getattr(handler, "filepath", None) or getattr(
                handler, "baseFilename", None
            )
            if path is not None and Path(path).resolve().parent == folder.resolve():
                names.add(Path(path).name)
    return names


def _contents(folder: Path):
    return {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}


def _passed(name):
    return TestCompletedEvent(test_id=name, total_duration_seconds=1.0)


def _stored_types(folder: Path):
    """Return the types of the events stored in a folder, in their order."""
    text = (folder / "events.jsonl").read_text(encoding="utf-8")
    return [json.loads(line)["event_type"] for line in text.splitlines()]


def _exported_tests(folder: Path):
    """Return the tests of each results file in a folder."""
    return [
        [result["test_name"] for result in json.loads(path.read_text())["results"]]
        for path in sorted(folder.glob("test_results_*.json"))
    ]


def _run_to_its_end(manager, test):
    """Send what a run sends for one test that passed, and its end."""
    manager.experiment_emitter.emit_initialized(config={"experiment_name": test})
    manager.event_manager.notify(_passed(test))
    manager.experiment_emitter.emit_completed(summary={"passed": 1})


# What the later experiment records, and where


@pytest.mark.parametrize("left", ["open", "gone"])
@pytest.mark.parametrize("auto_register", [False, True])
def test_the_later_experiments_records_are_all_in_its_own_folder(
    build, left, auto_register
):
    first = build("first", auto_register=auto_register)
    one = first.experiment_dir
    if left == "gone":
        # These two hold the last experiment's manager until the next is built
        PluginManager.reset_singleton()
        DockerBuilder.reset_singleton()
        reference = weakref.ref(first)
        first = None
        gc.collect()
        assert reference() is None

    second = build("second", auto_register=auto_register)
    before = _contents(one)
    _run_to_its_end(second, "of_the_second")

    two = second.experiment_dir
    assert _contents(one) == before
    assert _exported_tests(two) == [["of_the_second"]]
    assert "experiment.completed" in _stored_types(two)
    assert (two / "storage_statistics.json").is_file()
    assert "of_the_second" in (two / "event_log.log").read_text(encoding="utf-8")


def test_the_earlier_experiments_recorders_are_closed_and_unregistered(build):
    first = build("first")
    earlier = _recorders()
    assert len(earlier) == 6
    assert earlier["experiment_metrics"].monitoring_active

    second = build("second")

    later = _recorders()
    assert later.keys() == earlier.keys()
    for name, recorder in earlier.items():
        assert later[name] is not recorder, name
        assert all(recorder is not observer for observer in _subscribed()), name
    assert later["experiment_state_observer"] is second.state_observer
    assert not earlier["experiment_metrics"].monitoring_active
    assert _files_handlers_write(first.experiment_dir) == set()


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({}, {"off": SECTIONS}),
        ({"level": "DEBUG"}, {}),
        ({}, {"level": "DEBUG"}),
    ],
    ids=["all then none", "debug then info", "info then debug"],
)
def test_a_recorder_the_later_experiment_does_not_have_is_closed_too(
    build, first, second
):
    earlier = build("first", **first).experiment_dir
    left = list(_recorders().values())

    build("second", **second)

    assert not [o for o in _subscribed() if any(o is recorder for recorder in left)]
    assert not [o for o in _recorders().values() if any(o is r for r in left)]
    assert _files_handlers_write(earlier) == set()


def test_one_line_says_that_the_recorders_were_taken_over(build, listen):
    first = build("first")
    lines = listen(first)

    second = build("second")

    [said] = [line for line in lines.at(logging.INFO) if TAKEN_OVER in line]
    assert str(first.experiment_dir) in said
    assert str(second.experiment_dir) not in said
    # The one warning is that the first experiment is still open
    [warning] = lines.at(logging.WARNING)
    assert "is still open" in warning


def test_an_experiment_built_after_a_cleanup_says_nothing_of_it(build, listen):
    first = build("first")
    first.cleanup()
    lines = listen(first)

    build("second")

    said = [message for _, message in lines.records_kept]
    assert not [line for line in said if TAKEN_OVER in line]
    assert lines.at(logging.WARNING) == []


# What the earlier experiment's storage observer held


def test_events_held_are_stored_in_the_earlier_experiments_folder(build, listen):
    first = build("first")
    lines = listen(first)
    first.experiment_emitter.emit_execution_started(test_count=1)
    first.experiment_emitter.emit_execution_started(test_count=2)
    assert not (first.experiment_dir / "events.jsonl").exists()

    build("second")

    assert _stored_types(first.experiment_dir) == ["experiment.started"] * 2
    assert (first.experiment_dir / "system_events.jsonl").is_file()
    assert not [line for line in lines.at(logging.WARNING) if "lost" in line]


def test_results_held_are_exported_in_the_earlier_experiments_folder(build):
    first = build("first")
    first.event_manager.notify(_passed("of_the_first"))
    assert _exported_tests(first.experiment_dir) == []

    build("second")

    assert _exported_tests(first.experiment_dir) == [["of_the_first"]]
    statistics = json.loads(
        (first.experiment_dir / "storage_statistics.json").read_text()
    )
    assert statistics["results_manager_stats"]["by_test"] == {"of_the_first": 1}


def test_the_export_of_an_experiment_that_ended_is_left_as_it_is(build):
    first = build("first")
    _run_to_its_end(first, "of_the_first")
    statistics = first.experiment_dir / "storage_statistics.json"
    written = statistics.read_bytes()
    first.experiment_emitter.emit_execution_started(test_count=1)

    build("second")

    assert statistics.read_bytes() == written
    assert _exported_tests(first.experiment_dir) == [["of_the_first"]]
    assert _stored_types(first.experiment_dir)[-1] == "experiment.started"


def test_a_warning_counts_the_events_and_results_that_are_lost(build, listen):
    first = build("first")
    lines = listen(first)
    first.experiment_emitter.emit_execution_started(test_count=1)
    first.experiment_emitter.emit_execution_started(test_count=2)
    storage = _recorders()["experiment_storage"]
    storage.results_manager.on_event(_result("of_the_first"))
    missing = first.experiment_dir / "missing"
    storage.storage_path = missing
    storage.results_manager.output_dir = str(missing)

    build("second")

    [warning] = [line for line in lines.at(logging.WARNING) if "lost" in line]
    assert "2 events and 1 test results" in warning
    assert f"were not written to {missing}" in warning


def _result(name):
    from panther.core.observer.management.results_manager import TestResultEvent

    return TestResultEvent(name="test.completed", test_name=name, result=True)


def test_statistics_that_cannot_be_written_are_named_and_nothing_is_lost(build, listen):
    first = build("first")
    lines = listen(first)
    first.event_manager.notify(_passed("of_the_first"))
    storage = _recorders()["experiment_storage"]
    refused = OSError("no space")

    with patch.object(storage, "_write_statistics_file", side_effect=refused):
        build("second")

    said = [line for line in lines.at(logging.WARNING) if "still open" not in line]
    [warning] = said
    assert str(first.experiment_dir) in warning
    assert "no space" in warning
    assert "lost" not in warning
    assert _exported_tests(first.experiment_dir) == [["of_the_first"]]


# A recorder that cannot be closed


def test_a_recorder_that_fails_to_close_leaves_the_others_to_be_closed(build, listen):
    first = build("first")
    lines = listen(first)
    metrics = _recorders()["experiment_metrics"]
    close = metrics.close

    def fail():
        close()
        raise RuntimeError("cannot close")

    with patch.object(metrics, "close", fail):
        second = build("second")

    assert _files_handlers_write(first.experiment_dir) == set()
    assert _recorders()["experiment_state_observer"] is second.state_observer
    [warning] = [line for line in lines.at(logging.WARNING) if "cannot close" in line]
    assert "MetricsObserver" in warning


def test_an_interrupted_take_over_closes_the_others_and_goes_on_to_the_caller(
    build, listen
):
    first = build("first")
    lines = listen(first)
    metrics = _recorders()["experiment_metrics"]
    close = metrics.close

    def interrupt():
        close()
        raise KeyboardInterrupt

    with patch.object(metrics, "close", interrupt):
        with pytest.raises(KeyboardInterrupt):
            build("second")

    assert _files_handlers_write(first.experiment_dir) == set()
    assert _recorders() == {}
    assert _subscribed() == []
    [said] = [line for line in lines.at(logging.INFO) if TAKEN_OVER in line]
    assert str(first.experiment_dir) in said
    assert [line for line in lines.at(logging.WARNING) if FAILED in line]


# An event that another thread sends meanwhile


class _Lock:
    """A storage observer's lock that says when it is asked for."""

    def __init__(self, lock, asked):
        self.lock = lock
        self.asked = asked

    def __enter__(self):
        self.asked()
        return self.lock.__enter__()

    def __exit__(self, *raised):
        return self.lock.__exit__(*raised)


def test_a_take_over_waits_for_the_event_being_handled(build, listen):
    first = build("first")
    lines = listen(first)
    storage = _recorders()["experiment_storage"]
    handling, asked = threading.Event(), threading.Event()

    def handle_until_the_lock_is_asked_for():
        handling.set()
        assert asked.wait(LIMIT)

    with patch.object(storage, "_check_disk_space", handle_until_the_lock_is_asked_for):
        sender = threading.Thread(
            target=first.experiment_emitter.emit_execution_started,
            kwargs={"test_count": 1},
        )
        sender.start()
        assert handling.wait(LIMIT)
        storage._handling_lock = _Lock(storage._handling_lock, asked.set)
        build("second")
        sender.join(LIMIT)

    assert not sender.is_alive()
    assert _stored_types(first.experiment_dir) == ["experiment.started"]
    assert not [line for line in lines.at(logging.WARNING) if "lost" in line]


def test_no_event_is_handled_between_the_store_and_the_release(build):
    build("first")
    storage = _recorders()["experiment_storage"]
    lock, release = storage._handling_lock, storage.release
    free = []

    def ask():
        free.append(lock.acquire(blocking=False))
        if free[-1]:
            lock.release()

    def release_and_ask():
        other = threading.Thread(target=ask)
        other.start()
        other.join(LIMIT)
        release()

    with patch.object(storage, "release", release_and_ask):
        build("second")

    assert free[0] is False


def test_an_interrupted_wait_for_the_lock_still_releases_the_observer(build):
    first = build("first")
    storage = _recorders()["experiment_storage"]
    interrupts = [KeyboardInterrupt]

    def interrupt_once():
        if interrupts:
            raise interrupts.pop()

    lock = _Lock(storage._handling_lock, interrupt_once)
    with patch.object(storage, "_handling_lock", lock):
        with pytest.raises(KeyboardInterrupt):
            build("second")

    assert StorageObserver.get_instance_count() == 0
    assert _files_handlers_write(first.experiment_dir) == set()


# A recorder that was built and is not used


class _Setup(ExperimentObserverMixin):
    """The experiment's observer setup, on the real event manager."""

    def __init__(self, global_config, folder):
        self.global_config = global_config
        self.logs_dir = folder
        self.log_level = logging.INFO
        self.metrics_collector = None
        self.workflow_tracker = WorkflowStateTracker()
        self.logger = MagicMock()
        self.event_manager = EventManager.get_instance()
        get_observer_factory(global_config).set_event_manager(self.event_manager)


@pytest.fixture
def built_recorders(monkeypatch):
    """Keep each recorder that is built from here on."""
    kept = []
    for kind in (LoggerObserver, MetricsObserver, ExperimentObserver):
        construct = kind.__init__

        # The factory reads the parameters it may pass from the constructor
        @functools.wraps(construct)
        def keep(self, *args, _construct=construct, **kwargs):
            kept.append(self)
            _construct(self, *args, **kwargs)

        monkeypatch.setattr(kind, "__init__", keep)
    return kept


@pytest.mark.parametrize("auto_register", [False, True])
@pytest.mark.parametrize("observer_id", list(RECORDERS))
def test_a_recorder_whose_id_is_taken_is_closed(
    config, tmp_path, built_recorders, observer_id, auto_register
):
    setup = _Setup(config(auto_register=auto_register), tmp_path / "two")
    (tmp_path / "two").mkdir()
    holder = MagicMock()
    setup.event_manager.register_observer_once(holder, observer_id, scope="experiment")

    getattr(setup, RECORDERS[observer_id][1])()

    assert setup.event_manager.get_registered_observer(observer_id)[0] is holder
    assert _subscribed() == [holder]
    assert get_observer_factory().get_observer(observer_id) is None
    assert _files_handlers_write(tmp_path / "two") == set()
    assert len(built_recorders) == (observer_id in CLOSED)
    assert not [o for o in built_recorders if getattr(o, "monitoring_active", False)]
    said = [str(call.args[0]) for call in setup.logger.info.call_args_list]
    assert not [line for line in said if line.startswith("Registered")]
    [line] = [
        call.args
        for call in setup.logger.debug.call_args_list
        if call.args[0].startswith("Did not register")
    ]
    assert observer_id in line


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
@pytest.mark.parametrize("observer_id", CLOSED)
def test_a_recorder_whose_registration_fails_is_closed(
    config, tmp_path, built_recorders, monkeypatch, observer_id, error
):
    setup = _Setup(config(auto_register=True), tmp_path / "two")
    refuse = MagicMock(side_effect=error("refused"))
    monkeypatch.setattr(setup.event_manager, "register_observer_once", refuse)
    register = getattr(setup, RECORDERS[observer_id][1])

    if error is RuntimeError and observer_id != "experiment_metrics":
        register()
        assert refuse.side_effect in setup.logger.warning.call_args.args
    else:
        with pytest.raises(error, match="refused"):
            register()

    assert len(built_recorders) == 1
    assert _subscribed() == []
    assert get_observer_factory().get_observer(observer_id) is None
    assert _files_handlers_write(tmp_path / "two") == set()
    assert not getattr(built_recorders[0], "monitoring_active", False)


@pytest.mark.parametrize("observer_id", CLOSED)
def test_a_recorder_interrupted_once_its_id_is_taken_stays_open(
    config, tmp_path, built_recorders, monkeypatch, observer_id
):
    setup = _Setup(config(), tmp_path / "two")
    register = setup.event_manager.register_observer_once

    def take_the_id_and_interrupt(**arguments):
        register(**arguments)
        raise KeyboardInterrupt

    monkeypatch.setattr(
        setup.event_manager, "register_observer_once", take_the_id_and_interrupt
    )
    with pytest.raises(KeyboardInterrupt):
        getattr(setup, RECORDERS[observer_id][1])()

    [recorder] = built_recorders
    assert _held(observer_id) is recorder
    assert _subscribed() == [recorder]
    assert len(_files_handlers_write(tmp_path / "two")) == 1
    # What the constructor of an interrupted experiment then does
    setup._release_own_recorders()
    assert _held(observer_id) is None
    assert _subscribed() == []
    assert _files_handlers_write(tmp_path / "two") == set()


# An experiment whose start fails


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_an_experiment_that_fails_after_its_setup_leaves_no_recorder(
    build, tmp_path, built_recorders, error
):
    raised = error("the start failed")
    with patch.object(EventManager, "cleanup_none_observers", side_effect=raised):
        with pytest.raises(error) as caught:
            build("failed")

    assert caught.value is raised
    assert len(built_recorders) == 3
    assert _recorders() == {}
    assert _subscribed() == []
    assert [get_observer_factory().get_observer(name) for name in NAMES] == [None] * 3
    [folder] = (tmp_path / "outputs").iterdir()
    assert _files_handlers_write(folder) == set()
    assert StorageObserver.get_instance_count() == 0


def test_a_failed_setup_leaves_no_recorder(build, tmp_path):
    raised = RuntimeError("no audit")
    with patch.object(
        ExperimentManager, "register_command_audit_observer", side_effect=raised
    ):
        with pytest.raises(RuntimeError) as caught:
            build("failed")

    assert caught.value is raised
    assert _recorders() == {}
    assert _subscribed() == []
    [folder] = (tmp_path / "outputs").iterdir()
    assert _files_handlers_write(folder) == set()


@pytest.mark.parametrize("failing", ["FastFailHandler", "PluginManager"])
def test_an_experiment_that_fails_before_its_setup_leaves_the_earlier_recorders(
    build, listen, failing
):
    first = build("first")
    earlier = _recorders()
    lines = listen(first)

    # The first one is built before the manager has its event manager
    with patch(
        f"panther.core.experiment_manager.{failing}",
        side_effect=RuntimeError("no start"),
    ):
        with pytest.raises(RuntimeError, match="no start"):
            build("failed")

    assert lines.at(logging.ERROR) == []
    assert not [line for line in lines.at(logging.WARNING) if FAILED in line]
    assert _recorders() == earlier
    _run_to_its_end(first, "of_the_first")
    assert _exported_tests(first.experiment_dir) == [["of_the_first"]]


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_a_release_that_fails_too_leaves_the_log_file_released(build, tmp_path, error):
    with (
        patch.object(
            EventManager,
            "cleanup_none_observers",
            side_effect=OSError("the start failed"),
        ),
        patch.object(
            EventManager, "remove_from_scope", side_effect=error("the release")
        ),
    ):
        # An interrupt of the release goes on to the caller, an error does not
        with pytest.raises(OSError if error is RuntimeError else KeyboardInterrupt):
            build("failed")

    [folder] = (tmp_path / "outputs").iterdir()
    assert _files_handlers_write(folder) == set()


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_a_failed_start_says_what_is_lost_also_when_its_release_fails(
    build, listen, error
):
    first = build("first")
    lines = listen(first)
    remove = EventManager.remove_from_scope
    removals = []

    def fail_after_the_take_over(self, observers, scope):
        remove(self, observers, scope)
        removals.append(scope)
        if len(removals) > 1:
            raise error("the release")

    with (
        patch.object(EventManager, "cleanup_none_observers", side_effect=OSError),
        patch.object(EventManager, "remove_from_scope", fail_after_the_take_over),
    ):
        with pytest.raises(OSError if error is RuntimeError else KeyboardInterrupt):
            build("failed")

    assert len(removals) == 2
    assert len([line for line in lines.at(logging.WARNING) if FAILED in line]) == 1


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_a_start_that_fails_after_its_take_over_says_what_is_lost(build, listen, error):
    first = build("first")
    lines = listen(first)
    first.experiment_emitter.emit_execution_started(test_count=1)

    with patch.object(
        EventManager, "cleanup_none_observers", side_effect=error("the start failed")
    ):
        with pytest.raises(error):
            build("failed")

    assert _recorders() == {}
    assert _subscribed() == []
    assert _files_handlers_write(first.experiment_dir) == set()
    assert _stored_types(first.experiment_dir) == ["experiment.started"]
    [warning] = [line for line in lines.at(logging.WARNING) if FAILED in line]
    assert "records no more events, results or resource samples" in warning
    # Nothing that the first one still sends is recorded
    before = _contents(first.experiment_dir)
    first.experiment_emitter.emit_execution_started(test_count=2)
    first.event_manager.notify(_passed("of_the_first"))
    assert _contents(first.experiment_dir) == before


def test_a_start_that_fails_alone_says_nothing_of_an_earlier_experiment(build, listen):
    first = build("first")
    first.cleanup()
    lines = listen(first)

    with patch.object(
        EventManager, "cleanup_none_observers", side_effect=RuntimeError("no start")
    ):
        with pytest.raises(RuntimeError):
            build("failed")

    assert not [line for line in lines.at(logging.WARNING) if FAILED in line]


def test_an_experiment_observer_that_cannot_be_registered_is_closed(build, tmp_path):
    register = EventManager.register_observer

    def refuse(self, observer, *args, **kwargs):
        if isinstance(observer, ExperimentObserver):
            raise RuntimeError("refused")
        register(self, observer, *args, **kwargs)

    with patch.object(EventManager, "register_observer", refuse):
        with pytest.raises(RuntimeError, match="refused"):
            build("failed")

    assert _recorders() == {}
    assert _subscribed() == []
    [folder] = (tmp_path / "outputs").iterdir()
    assert _files_handlers_write(folder) == set()


# An observer that PANTHER did not build


class _Mine:
    """An observer of the caller's own."""

    def __init__(self):
        self.received = []

    def on_event(self, event):
        """Keep the event."""
        self.received.append(event)


def _held(observer_id):
    """Return the observer an id points at, or None."""
    return (EventManager.get_instance().get_registered_observer(observer_id) or [None])[
        0
    ]


def _hears(mine, manager):
    """Tell whether an observer gets an event a manager sends, once."""
    before = len(mine.received)
    manager.experiment_emitter.emit_execution_started(test_count=before)
    return len(mine.received) == before + 1


@pytest.fixture(params=["mine", *RECORDERS, "experiment_storage"])
def own_id(request):
    """Return an id the caller's observer has: one of its own, or a recorder's."""
    return request.param


@pytest.fixture
def mine(own_id):
    """Return the caller's own observer, registered in the experiment's scope."""
    observer = _Mine()
    EventManager.get_instance().register_observer_once(
        observer, own_id, scope="experiment"
    )
    return observer


def test_a_take_over_leaves_an_observer_of_the_callers_own(build, mine, own_id):
    first = build("first")
    earlier = _recorders()

    second = build("second")

    assert _held(own_id) is mine
    assert _hears(mine, second)
    for name, recorder in _recorders().items():
        assert (recorder is earlier[name]) == (recorder is mine), name
    assert _files_handlers_write(first.experiment_dir) == set()

    later = _recorders()
    first.cleanup()
    assert _recorders() == later
    assert _hears(mine, second)
    # The normal cleanup of an experiment empties the experiment's scope
    second.cleanup()
    assert _recorders() == {}
    assert _subscribed() == []


def test_a_failed_start_leaves_an_observer_of_the_callers_own(build, mine, own_id):
    raised = RuntimeError("the start failed")
    with patch.object(EventManager, "cleanup_none_observers", side_effect=raised):
        with pytest.raises(RuntimeError):
            build("failed")

    assert _held(own_id) is mine
    assert _subscribed() == [mine]


def test_an_observer_with_a_recorders_id_does_not_stop_a_cleanup(
    build, built_recorders, mine
):
    manager = build("only")

    manager.cleanup()

    assert _files_handlers_write(manager.experiment_dir) == set()
    assert not [o for o in built_recorders if getattr(o, "monitoring_active", False)]
    assert _recorders() == {}
    assert _subscribed() == []


def test_a_take_over_leaves_a_factory_name_of_the_callers_own(build):
    build("first", off=("logger",))
    mine = _Mine()
    get_observer_factory().register_observer("experiment_logger", mine)

    build("second", off=("logger",))

    assert get_observer_factory().get_observer("experiment_logger") is mine


def test_a_take_over_leaves_a_storage_observer_the_caller_built_at_the_folder(
    build, config, tmp_path
):
    folder = tmp_path / "one"
    mine = StorageObserver(str(folder))
    first = _Setup(config(), folder)
    first.register_state_event_observer()
    first.register_storage_observer()
    assert _held("experiment_storage") is mine
    mine.on_event(_passed("held"))

    second = build("second")

    # The recorder that PANTHER built was taken over
    assert _held("experiment_state_observer") is second.state_observer
    assert _held("experiment_storage") is mine
    assert mine in _subscribed()
    # A release would have dropped the result it holds
    assert mine.results_manager.get_all_results()
    assert _files_handlers_write(folder) == {"storage_observer.log"}


def test_only_the_instances_and_the_scope_given_are_removed():
    class Equal(_Mine):
        """Equal to every other one."""

        def __eq__(self, other):
            return isinstance(other, Equal)

        __hash__ = None

    events = EventManager.get_instance()
    removed, equal = Equal(), Equal()
    events.register_observer_once(removed, "removed", scope="experiment")
    events.register_observer_once(removed, "removed_too", scope="experiment")
    events.register_observer_once(removed, "elsewhere", scope="mine")
    # Not subscribed, since an equal one is
    events.register_observer_once(equal, "equal", scope="experiment")

    events.remove_from_scope([removed], "experiment")

    assert _subscribed() == []
    assert _held("removed") is None
    assert _held("removed_too") is None
    assert _held("elsewhere") is removed
    assert _held("equal") is equal
    assert events.get_scoped_observer_count() == {"experiment": 1, "mine": 1}
    events.remove_from_scope([equal], "experiment")
    assert events.get_scoped_observer_count() == {"mine": 1}


# The earlier experiment's own cleanup, afterwards


def test_the_earlier_experiments_cleanup_leaves_the_later_ones_recorders(build):
    first = build("first")
    second = build("second")
    later = _recorders()

    first.cleanup()

    assert _recorders() == later
    assert later["experiment_metrics"].monitoring_active
    _run_to_its_end(second, "of_the_second")
    assert _exported_tests(second.experiment_dir) == [["of_the_second"]]
    second.cleanup()
    assert _recorders() == {}
    assert _subscribed() == []


@pytest.mark.parametrize("off", [(), SECTIONS], ids=["all on", "all off"])
def test_the_cleanup_of_two_earlier_experiments_leaves_the_third_ones_recorders(
    build, off
):
    first = build("first")
    second = build("second")
    third = build("third", off=off)
    later = _recorders()
    assert later["experiment_state_observer"] is third.state_observer

    second.cleanup()
    first.cleanup()

    assert _recorders() == later
    assert third.state_observer in _subscribed()
    third.cleanup()
    assert _recorders() == {}
    assert _subscribed() == []


def test_a_debug_line_says_that_the_steps_on_the_recorders_are_left_out(build, listen):
    first = build("first", level="DEBUG")
    second = build("second", level="DEBUG")
    lines = listen(first)

    first.cleanup()

    left_out = [line for line in lines.at(logging.DEBUG) if "leaving out" in line]
    assert len(left_out) == 1
    second.cleanup()
    assert left_out == [
        line for line in lines.at(logging.DEBUG) if "leaving out" in line
    ]
