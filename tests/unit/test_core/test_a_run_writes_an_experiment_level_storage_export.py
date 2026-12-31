"""A run writes an experiment-level storage export into the experiment's folder.

When the config's observers.storage is enabled, as it is by default, the
experiment's observer setup registers one storage observer for the whole
experiment, in the experiment scope, at the experiment's output folder. It
stores the events it receives up to the run's end event, and on the run's
experiment.completed or experiment.failed it writes the run's test results and
storage statistics into that folder, beside the test folders where each test's
own storage observer writes its own. Cleanup releases it: it is unsubscribed, the
events it still holds (all of a dry run's, which sends no end event) are
dropped, its storage_observer.log is closed, its handler for that file leaves
its logger and its storage path's registry entry is forgotten; the experiment
scope's release then drops its id. A later run at the same experiment folder
therefore builds a new observer, whose lines reach the file once. An observer
the setup built but did not register (the registration failed, or another
observer holds the id) is released the same way, and the setup logs at DEBUG
which of the two it did. A disabled or null storage section registers none.
"""

import json
import logging
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil
import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.experiment_manager import ExperimentManager
from panther.core.experiment_observer import ExperimentObserverMixin
from panther.core.observer.impl.storage_observer import StorageObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.observer_management import ObserverManagementMixin

STORAGE_ID = "experiment_storage"


@contextmanager
def _mock_docker(client):
    """Keep every Docker call on a mock client."""
    errors = MagicMock()
    for name in ("DockerException", "ImageNotFound", "NotFound", "APIError"):
        setattr(errors, name, type(name, (Exception,), {}))
    with patch("panther.core.docker_builder.docker_builder.docker") as docker_mod:
        docker_mod.from_env.return_value = client
        docker_mod.errors = errors
        yield


def _config(tmp_path):
    """Return a config whose outputs go under tmp_path, with metrics off."""
    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "outputs")
    config.observers.metrics.enabled = False
    return config


def _subscribed_storage_observers(event_manager):
    return [
        observer
        for _, observer in event_manager.global_observers
        if isinstance(observer, StorageObserver)
    ]


def _held_open(path: Path) -> bool:
    """Tell whether this process holds the file open."""
    return path.resolve() in {
        Path(opened.path).resolve() for opened in psutil.Process().open_files()
    }


def _held_events(observer):
    """Count the events a storage observer still holds in memory, per list."""
    return {
        "pending": len(observer.pending_events),
        **{name: len(events) for name, events in observer.event_categories.items()},
    }


def _handlers_writing(logger, log_file: Path):
    """Return the handlers of a logger that write the given file."""
    return [
        handler
        for handler in logger.handlers
        if getattr(handler, "filepath", None) == log_file
    ]


def _one_second_clock():
    """Return a datetime class whose now() is always the same instant.

    Two managers built under it name their experiment folders by the same
    second, so two runs with the same name share one folder.
    """
    instant = datetime.now()

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    return _Clock


class _Case(ObserverManagementMixin):
    """A test case with a real config and folder that reports its own outcome.

    As a real test case does, it sends test.completed when it passes and
    test.failed when it fails, through its test's emitter. An observed case
    also sets up its own observers before it reports and tears them down
    after, as a real test case's run does, so its own storage observer
    records its result in its folder.
    """

    def __init__(self, manager, config, test_dir, passes, observed=False):
        self.test_config = config
        self.test_name = config.name
        self.test_experiment_dir = test_dir
        self.global_config = manager.global_config
        self.event_manager = manager.event_manager
        self.logger = logging.getLogger(f"{__name__}.{config.name}")
        self.log_level = logging.INFO
        self.emitter = manager.emitter_registry.get_test_emitter(config.name)
        self.passes = passes
        self.observed = observed
        self.storage_observer = None
        super().__init__()

    def run(self):
        if self.observed:
            self.setup_observers()
            registered = self.event_manager.get_registered_observer(
                f"test_storage_{self.test_name}"
            )
            self.storage_observer = registered[0]
        try:
            if self.passes:
                self.emitter.emit_completed(total_duration_seconds=1.0)
                return True
            self.emitter.emit_failed(error_message="assertion failed")
            return False
        finally:
            if self.observed:
                self.teardown_observers()

    def perform_dry_run(self):
        return True


class _RefusedRegistration(ExperimentObserverMixin):
    """The experiment's observer setup, with an event manager that refuses."""

    def __init__(self, logs_dir):
        self.global_config = GlobalConfig()
        self.logs_dir = logs_dir
        self.logger = MagicMock()
        self.event_manager = MagicMock()
        self.event_manager.register_observer_once.side_effect = RuntimeError(
            "registration refused"
        )


@pytest.fixture
def manager(real_experiment_manager):
    """Return a real manager that runs its tests, its workflow in plugin loading."""
    real_experiment_manager.dry_run = False
    real_experiment_manager.metrics_collector = None
    emitter = real_experiment_manager.experiment_emitter
    emitter.emit_initialized(config={"experiment_name": "storage-export"})
    emitter.emit_plugin_loading_started()
    return real_experiment_manager


@pytest.fixture
def case(manager, minimal_test_config):
    """Build a named test case, its folder in the experiment's, that passes or fails."""

    def build(name, passes, observed=False):
        config = minimal_test_config.model_copy(update={"name": name})
        test_dir = manager.experiment_dir / name
        test_dir.mkdir()
        return _Case(manager, config, test_dir, passes, observed)

    return build


def _export(experiment_dir):
    """Return the one run-level test results export in the experiment folder."""
    exports = sorted(experiment_dir.glob("test_results_*.json"))
    assert len(exports) == 1, exports
    return json.loads(exports[0].read_text(encoding="utf-8"))


def test_an_enabled_storage_section_registers_one_observer_at_the_experiment_folder(
    real_experiment_manager,
):
    registered = real_experiment_manager.event_manager.get_registered_observer(
        STORAGE_ID
    )

    assert registered is not None
    observer, scope = registered
    assert scope == "experiment"
    assert isinstance(observer, StorageObserver)
    assert observer.storage_path.resolve() == (
        real_experiment_manager.experiment_dir.resolve()
    )
    assert _subscribed_storage_observers(real_experiment_manager.event_manager) == [
        observer
    ]


@pytest.mark.parametrize("section", ["disabled", "null"])
def test_a_disabled_or_null_storage_section_registers_none(
    tmp_path, mock_docker_client, section
):
    EventManager.reset_instance()
    config = _config(tmp_path)
    if section == "disabled":
        config.observers.storage.enabled = False
    else:
        config.observers.storage = None

    with _mock_docker(mock_docker_client):
        with ExperimentManager(global_config=config, experiment_name=section) as run:
            assert run.event_manager.get_registered_observer(STORAGE_ID) is None
            assert _subscribed_storage_observers(run.event_manager) == []
            assert not (run.experiment_dir / "storage_observer.log").exists()


def test_a_completed_run_writes_its_results_into_the_experiment_folder(manager, case):
    observed = case("first", passes=True, observed=True)
    manager.test_cases = [observed, case("second", passes=True)]
    experiment_observer = manager.event_manager.get_registered_observer(STORAGE_ID)[0]

    assert manager.run_tests() is True

    # The observed test's own storage observer is another observer, at its own
    # folder, and its files there hold its own test's result only
    assert observed.storage_observer is not None
    assert observed.storage_observer is not experiment_observer
    test_dir = observed.test_experiment_dir
    assert observed.storage_observer.storage_path == test_dir
    exported = _export(manager.experiment_dir)
    assert sorted(result["test_name"] for result in exported["results"]) == [
        "first",
        "second",
    ]
    statistics = json.loads(
        (manager.experiment_dir / "storage_statistics.json").read_text()
    )
    assert statistics["storage_path"] == str(manager.experiment_dir)
    assert statistics["events_by_type"]["experiment.completed"] == 1
    test_exports = sorted(test_dir.glob("test_results_*.json"))
    assert len(test_exports) == 1, test_exports
    test_exported = json.loads(test_exports[0].read_text(encoding="utf-8"))
    assert [result["test_name"] for result in test_exported["results"]] == ["first"]
    test_statistics = json.loads((test_dir / "storage_statistics.json").read_text())
    assert test_statistics["storage_path"] == str(test_dir)


def test_a_failed_run_writes_its_results_into_the_experiment_folder(manager, case):
    manager.test_cases = [case("passing", passes=True), case("failing", passes=False)]

    assert manager.run_tests() is True

    exported = _export(manager.experiment_dir)
    outcomes = {result["test_name"]: result["result"] for result in exported["results"]}
    assert outcomes == {"passing": True, "failing": False}
    error_lines = (
        (manager.experiment_dir / "error_events.jsonl").read_text().splitlines()
    )
    assert any('"experiment.failed"' in line for line in error_lines)
    assert (manager.experiment_dir / "storage_statistics.json").is_file()


def test_cleanup_closes_the_storage_log_and_releases_the_observer(
    tmp_path, mock_docker_client
):
    EventManager.reset_instance()
    with _mock_docker(mock_docker_client):
        with ExperimentManager(
            global_config=_config(tmp_path), experiment_name="closing"
        ) as run:
            observer = run.event_manager.get_registered_observer(STORAGE_ID)[0]
            log_file = run.experiment_dir / "storage_observer.log"
            observer.logger.warning("before cleanup")
            assert _held_open(log_file)
            own = _handlers_writing(observer.logger, log_file)
            consoles = [
                handler
                for handler in observer.logger.handlers
                if isinstance(handler, logging.StreamHandler)
                and not isinstance(handler, logging.FileHandler)
            ]
            assert own
            assert consoles

    assert not _held_open(log_file)
    # The handlers that wrote its log leave its logger, which outlives it; the
    # console handler the logger factory gave that logger stays
    assert not [handler for handler in own if handler in observer.logger.handlers]
    assert [handler for handler in consoles if handler in observer.logger.handlers] == (
        consoles
    )
    assert run.event_manager.get_registered_observer(STORAGE_ID) is None
    assert _subscribed_storage_observers(run.event_manager) == []
    assert run.event_manager.get_scoped_observer_count("experiment") == {
        "experiment": 0
    }


def test_a_dry_runs_cleanup_drops_the_events_the_observer_holds_and_forgets_it(
    real_experiment_manager, case
):
    real_experiment_manager.dry_run = True
    real_experiment_manager.test_cases = [case("dry", passes=True)]
    observer = real_experiment_manager.event_manager.get_registered_observer(
        STORAGE_ID
    )[0]
    live = StorageObserver.get_instance_count()

    real_experiment_manager.run_tests()

    # A dry run sends no end event, so nothing has written or dropped them yet
    assert sum(_held_events(observer).values()) > 0
    assert not list(real_experiment_manager.experiment_dir.glob("test_results_*"))
    assert StorageObserver.get_instance_count() == live

    real_experiment_manager.cleanup()

    assert sum(_held_events(observer).values()) == 0
    assert StorageObserver.get_instance_count() == live - 1
    assert not _held_open(
        real_experiment_manager.experiment_dir / "storage_observer.log"
    )


def test_a_registration_that_fails_releases_the_observer_it_built(tmp_path):
    setup = _RefusedRegistration(tmp_path)
    live = StorageObserver.get_instance_count()

    setup.register_storage_observer()

    setup.logger.warning.assert_called_once()
    assert "registration refused" in str(setup.logger.warning.call_args)
    assert StorageObserver.get_instance_count() == live
    assert not _held_open(tmp_path / "storage_observer.log")


def test_a_taken_id_keeps_its_observer_and_the_one_built_is_released(tmp_path):
    EventManager.reset_instance()
    live = StorageObserver.get_instance_count()
    holder = StorageObserver(str(tmp_path / "holder"))
    setup = _RefusedRegistration(tmp_path / "later")
    setup.event_manager = EventManager.get_instance()
    setup.event_manager.register_observer_once(holder, STORAGE_ID, scope="experiment")
    try:
        setup.register_storage_observer()

        assert setup.event_manager.get_registered_observer(STORAGE_ID)[0] is holder
        assert _subscribed_storage_observers(setup.event_manager) == [holder]
        assert StorageObserver.get_instance_count() == live + 1
        later_log = tmp_path / "later" / "storage_observer.log"
        assert later_log.is_file()
        assert not _held_open(later_log)
    finally:
        holder.release()

    # The setup says it did not register its own observer, and names the path of
    # the one that keeps the id and the folder of the one it released; it does
    # not say it registered
    logged = [
        call.args[0] % call.args[1:] for call in setup.logger.debug.call_args_list
    ]
    refused = [
        line
        for line in logged
        if line.startswith("Did not register the experiment's StorageObserver")
    ]
    assert len(refused) == 1, logged
    assert f"(storage path: {tmp_path / 'holder'})" in refused[0]
    assert f"the one built for {tmp_path / 'later'} is released" in refused[0]
    assert not [
        line
        for line in logged
        if line.startswith("Registered the experiment's StorageObserver")
    ]


def test_two_runs_at_one_experiment_folder_write_each_storage_log_line_once(
    tmp_path, mock_docker_client
):
    EventManager.reset_instance()
    config = _config(tmp_path)
    line = "logged once by the second run"
    with patch("panther.core.experiment_manager.datetime", _one_second_clock()):
        with _mock_docker(mock_docker_client):
            with ExperimentManager(global_config=config, experiment_name="again") as a:
                first = a.event_manager.get_registered_observer(STORAGE_ID)[0]
            with ExperimentManager(global_config=config, experiment_name="again") as b:
                assert b.experiment_dir == a.experiment_dir
                second = b.event_manager.get_registered_observer(STORAGE_ID)[0]
                # The first run's cleanup released its observer, so this run
                # built its own at the same folder
                assert second is not first
                second.logger.warning(line)

    log_text = (b.experiment_dir / "storage_observer.log").read_text()
    assert log_text.count(line) == 1
