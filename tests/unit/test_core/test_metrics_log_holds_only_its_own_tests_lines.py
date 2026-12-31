"""A metrics or experiment observer's log holds only its own lines once it is done.

Every MetricsObserver logs through the one process-wide 'MetricsObserver'
logger and adds a handler for its own metrics_observer.log to it; every
ExperimentObserver does the same with 'ExperimentObserver' and its
experiment_events.log. Closing the observer removes that handler, and nothing
else, so a later observer's lines stay out of an earlier observer's file; a
metrics observer first stops its monitoring, whose thread and collection timer
then log nothing more. A test case's teardown_observers closes its test's
metrics observer, and the experiment's cleanup closes the experiment's metrics
and experiment observers, each in a step of its own. The package conftest
resets the event manager and the observer factory after each test;
``no_handler_left`` removes any handler a test leaves writing under its
tmp_path.

A metrics observer's collections are read here too: one chain of timers at the
configured interval, which a failed collection does not end, the start's own
first one included, and no record by a collection that finds its monitoring
stopped. A sampler that cannot start is named in the log and stops neither the
others nor the observer. A stop holds for all that its start launched, a
restart after it or a stop inside the start included, and for nothing a later
start launched. Calls from two threads at once leave the
MetricsCollector and the ResourceMonitor no thread that a stop cannot end, and a
stop that waits for a thread holds up no start.
"""

import json
import logging
import threading
from datetime import datetime
from unittest.mock import patch

import pytest

from panther.config.core.models.global_config import GlobalConfig, MetricsConfig
from panther.core.docker_builder import DockerBuilder
from panther.core.events.test import events as test_events
from panther.core.exceptions.fast_fail import FastFailHandler
from panther.core.experiment_manager import ExperimentManager
from panther.core.experiment_observer import ExperimentObserverMixin
from panther.core.metrics.enums import Phase
from panther.core.metrics.metrics_collector import MetricsCollector
from panther.core.metrics.metrics_exporter import MetricsExporter
from panther.core.metrics.resource_monitor import ResourceMonitor, ResourceSnapshot
from panther.core.observer.base.observer_interface import IObserver
from panther.core.observer.factory import (
    create_experiment_observer,
    create_metrics,
    get_observer_factory,
)
from panther.core.observer.impl import metrics_observer as metrics_module
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.core.observer.impl.metrics_observer import MetricsObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.observer_management import ObserverManagementMixin

pytestmark = pytest.mark.usefixtures("no_handler_left")

_REAL_TIMER = threading.Timer


class _TestCaseObservers(ObserverManagementMixin):
    """A test case's observer part, holding what setup and teardown read."""

    def __init__(self, global_config, event_manager, test_name, test_experiment_dir):
        super().__init__()
        self.global_config = global_config
        self.event_manager = event_manager
        self.test_name = test_name
        self.test_experiment_dir = test_experiment_dir
        self.log_level = "INFO"
        # A bare Logger: logging.getLogger goes through LoggerFactory, which would
        # open one more experiment.log handler for each case and leave it open
        self.logger = logging.Logger(f"tests.metrics_log_own_lines.{test_name}")


class _EventLoggerWhoseCloseFails(IObserver):
    """An experiment event logger whose close raises, as a failing flush would."""

    def on_event(self, event):
        return True

    def reset_statistics(self):
        """Nothing to reset."""

    def close(self):
        raise OSError("event log could not be flushed")


def _read(path):
    """Return a log file's text, or an empty text when it was never written."""
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _handlers_writing(logger_name, path):
    """Return the handlers on a logger that write the given file."""
    return [
        handler
        for handler in logging.getLogger(logger_name).handlers
        if getattr(handler, "filepath", None) == path
    ]


def _cleanup_manager(tmp_path, event_manager, global_config):
    """Return an ExperimentManager holding only what cleanup reads."""
    logger = logging.getLogger("test_metrics_log_holds_only_its_own_tests_lines")
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.logger = logger
    manager.fast_fail_handler = FastFailHandler(enabled=True, logger=logger)
    manager.metrics_collector = MetricsCollector(
        experiment_name="own_lines",
        output_dir=tmp_path / "collector",
        collection_interval=3600,
    )
    manager.experiment_name = "own_lines"
    manager.experiment_dir = tmp_path / "experiment"
    manager.experiment_dir.mkdir(parents=True, exist_ok=True)
    manager.global_config = global_config
    manager.event_manager = event_manager
    manager.log_level = logging.INFO
    return manager


def _run_cleanup(manager):
    """Run the manager's cleanup with no Docker client to reach."""
    with patch.object(
        DockerBuilder, "get_instance", side_effect=RuntimeError("no Docker here")
    ):
        manager.cleanup()


def _register_experiment_metrics(event_manager, global_config, output_dir):
    """Build and register the experiment's metrics observer, as a run does."""
    observer = create_metrics(
        name="experiment_metrics",
        global_config=global_config,
        auto_register=False,
        output_dir=str(output_dir),
    )
    event_manager.register_observer_once(
        observer=observer,
        observer_id="experiment_metrics",
        scope="experiment",
        event_types=None,
        priority=0,
    )
    return observer


def test_a_later_tests_lines_stay_out_of_an_earlier_tests_metrics_log(tmp_path):
    """Two tests in turn: the second test's line reaches only its own log."""
    EventManager.reset_instance()
    config = GlobalConfig()
    config.observers.logger.enabled = False
    config.observers.storage.enabled = False
    config.observers.metrics.enabled = True
    config.observers.metrics.log_level = "DEBUG"
    get_observer_factory(config)
    event_manager = EventManager.get_instance()
    observers = []
    try:
        alpha = _TestCaseObservers(config, event_manager, "alpha", tmp_path / "alpha")
        alpha.setup_observers()
        alpha_observer = get_observer_factory().get_observer("test_metrics_alpha")
        observers.append(alpha_observer)
        alpha_observer.logger.info("marker-alpha")
        alpha.teardown_observers()

        assert alpha_observer.monitoring_active is False
        assert not alpha_observer.monitoring_thread.is_alive()

        beta = _TestCaseObservers(config, event_manager, "beta", tmp_path / "beta")
        beta.setup_observers()
        beta_observer = get_observer_factory().get_observer("test_metrics_beta")
        observers.append(beta_observer)
        beta_observer.logger.info("marker-beta")
        beta.teardown_observers()

        alpha_log = _read(tmp_path / "alpha" / "metrics" / "metrics_observer.log")
        beta_log = _read(tmp_path / "beta" / "metrics" / "metrics_observer.log")
        assert "marker-alpha" in alpha_log
        assert "marker-beta" in beta_log
        assert "marker-beta" not in alpha_log
    finally:
        for observer in observers:
            observer.stop_monitoring()
        get_observer_factory(GlobalConfig())
        EventManager.reset_instance()


def test_experiment_cleanup_closes_the_experiment_metrics_observer(tmp_path):
    """After cleanup, a later observer's line stays out of the experiment's log."""
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    global_config = GlobalConfig()
    get_observer_factory(global_config)
    experiment_observer = _register_experiment_metrics(
        event_manager, global_config, tmp_path / "a"
    )
    later_observer = None
    manager = _cleanup_manager(tmp_path, event_manager, global_config)
    try:
        experiment_observer.logger.info("marker-experiment")
        _run_cleanup(manager)

        later_observer = MetricsObserver(output_dir=str(tmp_path / "b"))
        later_observer.logger.info("marker-later")

        experiment_log = _read(tmp_path / "a" / "metrics_observer.log")
        later_log = _read(tmp_path / "b" / "metrics_observer.log")
        assert "marker-experiment" in experiment_log
        assert "marker-later" not in experiment_log
        assert "marker-later" in later_log
        # Neither event logger id is registered here: cleanup skips both
        assert manager.fast_fail_handler.error_count == 0
    finally:
        experiment_observer.stop_monitoring()
        if later_observer is not None:
            later_observer.stop_monitoring()
        get_observer_factory(GlobalConfig())
        EventManager.reset_instance()


def test_an_event_logger_whose_close_fails_leaves_the_metrics_observer_closed(
    tmp_path,
):
    """A failing event logger close is one error; the other two closes still run."""
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    global_config = GlobalConfig()
    get_observer_factory(global_config)
    event_manager.register_observer_once(
        observer=_EventLoggerWhoseCloseFails(),
        observer_id="experiment_logger",
        scope="experiment",
        event_types=None,
        priority=0,
    )
    experiment_observer = _register_experiment_metrics(
        event_manager, global_config, tmp_path / "a"
    )
    earlier = _register_experiment_observer(
        event_manager, global_config, tmp_path / "a"
    )
    later_observer = None
    later = None
    manager = _cleanup_manager(tmp_path, event_manager, global_config)
    try:
        earlier.logger.info("marker-earlier-experiment")
        _run_cleanup(manager)

        later_observer = MetricsObserver(output_dir=str(tmp_path / "b"))
        later_observer.logger.info("marker-later")
        later = ExperimentObserver(output_dir=str(tmp_path / "b"))
        later.logger.info("marker-later-experiment")

        assert "marker-later" not in _read(tmp_path / "a" / "metrics_observer.log")
        assert "marker-later" in _read(tmp_path / "b" / "metrics_observer.log")
        earlier_log = _read(tmp_path / "a" / "experiment_events.log")
        assert "marker-earlier-experiment" in earlier_log
        assert "marker-later-experiment" not in earlier_log
        assert "marker-later-experiment" in _read(
            tmp_path / "b" / "experiment_events.log"
        )
        assert manager.fast_fail_handler.error_count == 1
    finally:
        experiment_observer.stop_monitoring()
        if later_observer is not None:
            later_observer.stop_monitoring()
        if later is not None:
            later.close()
        get_observer_factory(GlobalConfig()).set_event_manager(None)
        EventManager.reset_instance()


def _register_experiment_observer(event_manager, global_config, output_dir):
    """Build and register the experiment observer as a run's setup does.

    The factory registers it with the event manager under no id of its own,
    so the event manager finds it only by its type; the factory itself keeps
    it under its name.
    """
    get_observer_factory(global_config).set_event_manager(event_manager)
    return create_experiment_observer(
        name="experiment_observer",
        global_config=global_config,
        auto_register=True,
        priority=101,
        output_dir=str(output_dir),
        test_name="own_lines",
        track_timing=True,
        track_steps=True,
    )


def test_experiment_cleanup_closes_the_experiment_observer(tmp_path):
    """After cleanup, a later experiment's line stays out of experiment_events.log."""
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    global_config = GlobalConfig()
    earlier = _register_experiment_observer(
        event_manager, global_config, tmp_path / "a"
    )
    later = None
    manager = _cleanup_manager(tmp_path, event_manager, global_config)
    try:
        earlier.logger.info("marker-earlier-experiment")
        _run_cleanup(manager)

        later = ExperimentObserver(output_dir=str(tmp_path / "b"))
        later.logger.info("marker-later-experiment")

        earlier_log = _read(tmp_path / "a" / "experiment_events.log")
        later_log = _read(tmp_path / "b" / "experiment_events.log")
        assert "marker-earlier-experiment" in earlier_log
        assert "marker-later-experiment" not in earlier_log
        assert "marker-later-experiment" in later_log
        assert manager.fast_fail_handler.error_count == 0
    finally:
        if later is not None:
            later.close()
        get_observer_factory(GlobalConfig()).set_event_manager(None)
        EventManager.reset_instance()


class _MetricsObserverWhoseCloseFails(IObserver):
    """An experiment metrics observer whose close raises, as a failing flush would."""

    def on_event(self, event):
        return True

    def reset_statistics(self):
        """Nothing to reset."""

    def close(self):
        raise OSError("metrics log could not be flushed")


class _EventLoggerThatCountsCloses(IObserver):
    """An experiment event logger that counts how often it is closed."""

    def __init__(self):
        super().__init__()
        self.closes = 0

    def on_event(self, event):
        return True

    def reset_statistics(self):
        """Nothing to reset."""

    def close(self):
        self.closes += 1


def test_a_metrics_observer_whose_close_fails_leaves_the_other_closes_to_run(
    tmp_path,
):
    """A failing metrics close is one error; the other two closes still run."""
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    global_config = GlobalConfig()
    event_logger = _EventLoggerThatCountsCloses()
    event_manager.register_observer_once(
        observer=event_logger,
        observer_id="experiment_logger",
        scope="experiment",
        event_types=None,
        priority=0,
    )
    event_manager.register_observer_once(
        observer=_MetricsObserverWhoseCloseFails(),
        observer_id="experiment_metrics",
        scope="experiment",
        event_types=None,
        priority=0,
    )
    earlier = _register_experiment_observer(
        event_manager, global_config, tmp_path / "a"
    )
    later = None
    manager = _cleanup_manager(tmp_path, event_manager, global_config)
    try:
        earlier.logger.info("marker-earlier-experiment")
        _run_cleanup(manager)

        later = ExperimentObserver(output_dir=str(tmp_path / "b"))
        later.logger.info("marker-later-experiment")

        earlier_log = _read(tmp_path / "a" / "experiment_events.log")
        assert "marker-earlier-experiment" in earlier_log
        assert "marker-later-experiment" not in earlier_log
        assert "marker-later-experiment" in _read(
            tmp_path / "b" / "experiment_events.log"
        )
        assert event_logger.closes == 1
        assert manager.fast_fail_handler.error_count == 1
    finally:
        if later is not None:
            later.close()
        get_observer_factory(GlobalConfig()).set_event_manager(None)
        EventManager.reset_instance()


class _ExperimentObserverWhoseCloseFails(ExperimentObserver):
    """An experiment observer that releases its log file, then raises on close."""

    def close(self):
        super().close()
        raise OSError("experiment log could not be flushed")


def test_an_experiment_observer_whose_close_fails_leaves_the_other_closes_to_run(
    tmp_path,
):
    """A failing experiment-observer close is one error; the other two closes still run.

    With the two failing-close tests above, each of the three closes is pinned as
    a step of its own, whichever of them fails.
    """
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    global_config = GlobalConfig()
    get_observer_factory(global_config)
    event_logger = _EventLoggerThatCountsCloses()
    event_manager.register_observer_once(
        observer=event_logger,
        observer_id="experiment_logger",
        scope="experiment",
        event_types=None,
        priority=0,
    )
    experiment_metrics = _register_experiment_metrics(
        event_manager, global_config, tmp_path / "a"
    )
    event_manager.register_observer_once(
        observer=_ExperimentObserverWhoseCloseFails(output_dir=str(tmp_path / "a")),
        observer_id="failing_experiment_observer",
        scope="experiment",
        event_types=None,
        priority=0,
    )
    later_observer = None
    manager = _cleanup_manager(tmp_path, event_manager, global_config)
    try:
        experiment_metrics.logger.info("marker-experiment")
        _run_cleanup(manager)

        later_observer = MetricsObserver(output_dir=str(tmp_path / "b"))
        later_observer.logger.info("marker-later")

        metrics_log = _read(tmp_path / "a" / "metrics_observer.log")
        assert "marker-experiment" in metrics_log
        assert "marker-later" not in metrics_log
        assert "marker-later" in _read(tmp_path / "b" / "metrics_observer.log")
        assert event_logger.closes == 1
        assert manager.fast_fail_handler.error_count == 1
    finally:
        experiment_metrics.stop_monitoring()
        if later_observer is not None:
            later_observer.stop_monitoring()
        get_observer_factory(GlobalConfig()).set_event_manager(None)
        EventManager.reset_instance()


def test_closing_a_metrics_observer_removes_only_its_own_handler(tmp_path):
    """close() removes the observer's own file handler; the others stay."""
    log_file = tmp_path / "metrics_observer.log"
    observer = MetricsObserver(output_dir=str(tmp_path))
    others = [
        handler
        for handler in observer.logger.handlers
        if getattr(handler, "filepath", None) != log_file
    ]
    assert len(others) == len(observer.logger.handlers) - 1

    observer.close()

    assert observer.logger.handlers == others
    observer.close()
    assert observer.logger.handlers == others


def test_closing_one_of_two_live_metrics_observers_keeps_the_others_file(tmp_path):
    """Closing one observer leaves a second, still open, observer's handler."""
    first = MetricsObserver(output_dir=str(tmp_path / "first"))
    second = MetricsObserver(output_dir=str(tmp_path / "second"))
    second_log = tmp_path / "second" / "metrics_observer.log"
    try:
        first.close()

        assert len(_handlers_writing("MetricsObserver", second_log)) == 1
        second.logger.info("marker-second")
        assert "marker-second" in _read(second_log)
        assert "marker-second" not in _read(tmp_path / "first" / "metrics_observer.log")
    finally:
        second.close()


def test_closing_a_metrics_observer_closes_its_log_file(tmp_path, monkeypatch):
    """The released handler's file is closed, not only detached."""
    closed = []
    real_close = logging.FileHandler.close

    def recording_close(handler):
        closed.append(handler.baseFilename)
        real_close(handler)

    monkeypatch.setattr(logging.FileHandler, "close", recording_close)
    observer = MetricsObserver(output_dir=str(tmp_path))
    observer.logger.info("marker-before-close")

    observer.close()

    assert str(tmp_path / "metrics_observer.log") in closed


def test_closing_a_monitoring_observer_logs_the_stop_into_its_own_file(tmp_path):
    """Monitoring stops while the observer's own handler is still in place."""
    observer = MetricsObserver(
        output_dir=str(tmp_path),
        enable_real_time_monitoring=True,
        metric_collection_interval=3600,
    )

    observer.close()

    log = _read(tmp_path / "metrics_observer.log")
    assert "Stopping real-time resource monitoring" in log


def test_closing_a_closed_observer_again_writes_nothing(tmp_path):
    """A second close() writes no line, so none reaches a later observer's file."""
    earlier = MetricsObserver(output_dir=str(tmp_path / "earlier"), log_level="DEBUG")
    earlier.close()
    later = MetricsObserver(output_dir=str(tmp_path / "later"), log_level="DEBUG")
    later_log = tmp_path / "later" / "metrics_observer.log"
    try:
        before = _read(later_log)
        earlier.close()
        assert _read(later_log) == before
    finally:
        later.close()


def test_a_released_handler_leaves_the_logger_it_was_added_to(tmp_path):
    """Rebinding the observer's logger does not keep its handler on the old one."""
    observer = MetricsObserver(output_dir=str(tmp_path))
    log_file = tmp_path / "metrics_observer.log"
    observer.logger = logging.Logger("tests.metrics_log_own_lines.rebound")

    observer.close()

    assert _handlers_writing("MetricsObserver", log_file) == []


@pytest.mark.parametrize("stop_first", [False, True], ids=["close", "stop-then-close"])
def test_a_collection_that_outlives_close_logs_nothing_into_a_later_file(
    tmp_path, stop_first
):
    """A stuck collection: the stop warns in its own file; its late error goes nowhere.

    Cleanup stops monitoring and closes the observer later, so the stop itself,
    not close, must write the WARNING.
    """
    entered = threading.Event()
    release = threading.Event()

    def stuck_collect():
        entered.set()
        release.wait(5)
        raise RuntimeError("collect-failed-late")

    earlier = MetricsObserver(
        output_dir=str(tmp_path / "earlier"),
        enable_real_time_monitoring=True,
        publish_interval=1,
        metric_collection_interval=3600,
    )
    later = None
    try:
        # Only this observer's own collector gets stuck: patched on the class, the
        # stand-in would also block an observer another test left monitoring in
        # this process, whose late lines could then reach the later file
        collector = next(
            collector
            for collector in earlier.collectors
            if isinstance(collector, metrics_module.TestMetricsCollector)
        )
        with patch.object(collector, "collect", stuck_collect):
            # The monitoring thread's next pass, within about one second, blocks
            assert entered.wait(5)
            if stop_first:
                earlier.stop_monitoring()
                # The stop has written the WARNING before close runs
                assert "Monitoring thread still running after waiting 2 s" in _read(
                    tmp_path / "earlier" / "metrics_observer.log"
                )
            earlier.close()
            assert earlier.monitoring_thread.is_alive()
            # At DEBUG, so a late DEBUG line from the earlier thread would show
            later = MetricsObserver(
                output_dir=str(tmp_path / "later"), log_level="DEBUG"
            )
            release.set()
            earlier.monitoring_thread.join(5)
        assert not earlier.monitoring_thread.is_alive()

        earlier_log = _read(tmp_path / "earlier" / "metrics_observer.log")
        later_log = _read(tmp_path / "later" / "metrics_observer.log")
        assert "Monitoring thread still running after waiting 2 s" in earlier_log
        assert "collect-failed-late" not in later_log
        assert "monitoring loop stopped" not in later_log
    finally:
        release.set()
        # A failure before close() must not leave the earlier observer
        # monitoring for the rest of the worker
        earlier.close()
        if later is not None:
            later.close()


class _StuckOnce:
    """A call that blocks once, off the test's thread, until the test releases it.

    Every other call returns ``result`` at once.
    """

    def __init__(self, test_thread, result=None, error=None):
        self.test_thread = test_thread
        self.result = result
        self.error = error
        self.entered = threading.Event()
        self.release = threading.Event()
        self.used = False

    def __call__(self, *args, **kwargs):
        """Block the first call made on another thread, then return or fail."""
        if threading.current_thread() is self.test_thread or self.used:
            return self.result
        self.used = True
        self.entered.set()
        self.release.wait(10)
        if self.error is not None:
            raise self.error
        return self.result


@pytest.mark.parametrize("stuck_in", ["collector", "aggregator"])
def test_a_restart_after_a_timed_out_stop_leaves_one_monitoring_loop(
    tmp_path, monkeypatch, stuck_in
):
    """A stop that times out on a stuck collection, then a restart: one loop runs.

    Released after the restart, the stuck collection still belongs to the
    stopped monitoring: it logs nothing, schedules no collection timer, and its
    loop ends, while the restarted loop keeps running. An error of a collector
    is caught inside the collection, one of the aggregator by the loop itself.
    The interval is a minute by then, so the old loop ends only if its sleep,
    too, reads the stop of its own start.
    """
    stuck = _StuckOnce(
        threading.current_thread(),
        result={},
        error=RuntimeError("collect-failed-late"),
    )
    timer_threads = []

    class RecordingTimer(_REAL_TIMER):
        """A timer that records the thread it was built on."""

        def __init__(self, interval, function, args=None, kwargs=None):
            super().__init__(interval, function, args, kwargs)
            timer_threads.append(threading.current_thread())

    observer = MetricsObserver(
        output_dir=str(tmp_path),
        collect_system_metrics=False,
        publish_interval=1,
        metric_collection_interval=3600,
    )
    samples = _SystemSamples(wanted=1)
    observer.collectors = [samples]
    if stuck_in == "collector":
        monkeypatch.setattr(samples, "collect", stuck)
    else:
        monkeypatch.setattr(observer.aggregator, "add_metrics", stuck)
    monkeypatch.setattr(threading, "Timer", RecordingTimer)
    try:
        observer.start_monitoring()
        old_loop = observer.monitoring_thread
        # The loop's first pass, on its own thread, blocks
        assert stuck.entered.wait(5)
        observer.stop_monitoring()
        assert old_loop.is_alive()
        observer.start_monitoring()
        new_loop = observer.monitoring_thread
        assert new_loop is not old_loop

        observer.publish_interval = 60
        stuck.release.set()
        old_loop.join(5)

        log = _read(tmp_path / "metrics_observer.log")
        assert "Monitoring thread still running after waiting 2 s" in log
        seen = {
            "old loop still running": old_loop.is_alive(),
            "old collection scheduled a timer": old_loop in timer_threads,
            "old collection logged its error": "collect-failed-late" in log,
        }
        assert seen == dict.fromkeys(seen, False)
        assert new_loop.is_alive()
    finally:
        stuck.release.set()
        # What a stop waits for at most, should a loop not end
        observer.publish_interval = 1
        observer.close()


_NO_USAGE = ResourceSnapshot(
    timestamp=0.0,
    cpu_percent=0.0,
    memory_percent=0.0,
    memory_used_mb=0.0,
    memory_available_mb=0.0,
    disk_read_mb=0.0,
    disk_write_mb=0.0,
    network_sent_mb=0.0,
    network_recv_mb=0.0,
    process_count=0,
    load_average=[],
)


def test_a_restart_after_a_timed_out_stop_leaves_one_thread_of_each_sampler(
    tmp_path, monkeypatch
):
    """The MetricsCollector and the ResourceMonitor each keep one thread too.

    Given a MetricsCollector, the observer starts these two threads and no
    monitoring thread of its own. Both are stuck when monitoring stops; once
    released after the restart, each ends, and only its successor goes on. The
    intervals are a minute by then, so an old thread ends only if its sleep,
    too, reads the stop of its own start.
    """
    collecting = _StuckOnce(threading.current_thread())
    snapshotting = _StuckOnce(threading.current_thread(), result=_NO_USAGE)
    collector = MetricsCollector(
        experiment_name="restarts", output_dir=tmp_path / "collector"
    )
    observer = MetricsObserver(
        output_dir=str(tmp_path),
        collect_system_metrics=False,
        publish_interval=0.05,
        resource_collection_interval=0.05,
        metric_collection_interval=3600,
        metrics_collector=collector,
    )
    observer.initialize_resource_monitor()
    monitor = observer.resource_monitor
    monitor.detailed_monitoring = False
    monkeypatch.setattr(collector, "_collect_basic_metrics", collecting)
    monkeypatch.setattr(monitor, "_take_snapshot", snapshotting)
    try:
        observer.start_monitoring()
        assert collecting.entered.wait(5)
        assert snapshotting.entered.wait(5)
        old = [collector.collection_thread, monitor.monitor_thread]
        observer.stop_monitoring()
        assert [thread.is_alive() for thread in old] == [True, True]
        observer.start_monitoring()
        new = [collector.collection_thread, monitor.monitor_thread]
        assert not set(new) & set(old)

        collector.collection_interval = 60
        monitor.interval = 60
        collecting.release.set()
        snapshotting.release.set()
        for thread in old:
            thread.join(5)

        assert [thread.is_alive() for thread in old] == [False, False]
        assert [thread.is_alive() for thread in new] == [True, True]
    finally:
        collecting.release.set()
        snapshotting.release.set()
        # What a stop waits for at most, should a thread not end
        collector.collection_interval = monitor.interval = 0.05
        observer.close()


@pytest.mark.parametrize("stop_in", ["first collection", "monitor", "collector"])
def test_a_stop_inside_a_start_leaves_no_sampler_running(
    tmp_path, monkeypatch, stop_in
):
    """A stop from another thread, wherever it falls in a start, stops it whole.

    It falls in the start's own first collection, for which the stop does not
    wait, or just as the start is about to start the ResourceMonitor's thread
    or the MetricsCollector's, which the stop then finds started.
    """
    samples = _SystemSamples(wanted=1)
    observer = _timer_only_observer(tmp_path, samples, 3600)
    observer.initialize_resource_monitor()
    monitor = observer.resource_monitor
    collector = observer.metrics_collector
    monkeypatch.setattr(monitor, "_take_snapshot", lambda: _NO_USAGE)
    stopper = threading.Thread(target=observer.stop_monitoring)
    stop_ended_inside = []

    def stopping_first(call, wait):
        def stop_then_call(*args, **kwargs):
            stopper.start()
            # Give the stop every chance to run before the call goes on
            stopper.join(wait)
            stop_ended_inside.append(not stopper.is_alive())
            return call(*args, **kwargs)

        return stop_then_call

    if stop_in == "first collection":
        target, name, wait = samples, "collect", 5
    elif stop_in == "monitor":
        target, name, wait = monitor, "start", 0.5
    else:
        target, name, wait = collector, "start_collection_thread", 0.5
    monkeypatch.setattr(target, name, stopping_first(getattr(target, name), wait))
    try:
        observer.start_monitoring()
        stopper.join(10)

        assert not stopper.is_alive()
        if stop_in == "first collection":
            assert stop_ended_inside == [True]
        assert observer.monitoring_active is False
        threads = [collector.collection_thread, monitor.monitor_thread]
        assert [t for t in threads if t is not None and t.is_alive()] == []
    finally:
        # Stop what the start may have left running: the observer, whose
        # monitoring is off, would not
        collector.stop_collection_thread()
        monitor.stop()
        observer.close()


class _FlagThatLetsACallIn:
    """A sampler's on/off flag that lets another call in where the flag is touched.

    Once, at the first read of the flag or as soon as it is switched off, the
    other call starts on a thread of its own. It gets half a second to end
    before the call that touched the flag goes on: without a lock it does,
    and under one it waits for that call, and ends after it.
    """

    def __init__(self, moment, other):
        self.value = False
        self.moment = moment
        self.other = threading.Thread(target=other, daemon=True)
        self.let_in = False

    def __get__(self, sampler, owner=None):
        """Read the flag, then let the other call in before it is acted on."""
        value = self.value
        self._reach("read")
        return value

    def __set__(self, sampler, value):
        """Set the flag, then let the other call in if that switched it off."""
        self.value = value
        if value is False:
            self._reach("switched off")

    def _reach(self, moment):
        if moment == self.moment and not self.let_in:
            self.let_in = True
            self.other.start()
            self.other.join(0.5)


class _Sampler:
    """One of the two samplers, with its calls and its flag under common names.

    Every sample is taken by ``sample``. Once ``over`` is set, the next sample
    of a thread still running ends that thread, so a test that fails leaves
    none behind. ``stuck``, once a test sets it, is called for every sample too.
    """

    def __init__(self, kind, tmp_path, monkeypatch):
        self.over = threading.Event()
        self.stuck = None
        self.before = set(threading.enumerate())
        collector = MetricsCollector(
            experiment_name="sampler", output_dir=tmp_path / "collector"
        )
        if kind == "collector":
            self.sampler = collector
            self.flag = "collection_running"
            self.thread_name = "MetricsCollector"
            self.stop = collector.stop_collection_thread
            monkeypatch.setattr(collector, "_collect_basic_metrics", self.sample)
        else:
            monitor = ResourceMonitor(collector, 0.05, detailed_monitoring=False)
            self.sampler = monitor
            self.flag = "monitoring"
            self.thread_name = "ResourceMonitor"
            self.stop = monitor.stop
            monkeypatch.setattr(monitor, "_take_snapshot", self.sample)

    def start(self, interval=0.05, phase=None):
        """Start the sampler; only the ResourceMonitor has a phase."""
        if self.flag == "monitoring":
            self.sampler.interval = interval
            self.sampler.start(phase)
        else:
            self.sampler.start_collection_thread(interval=interval)

    def sample(self):
        """Take an empty sample, or end the sampler's thread once it is over."""
        if self.over.is_set():
            raise SystemExit
        if self.stuck is not None:
            self.stuck()
        return _NO_USAGE

    def lock(self):
        """Return the lock its starts and stops take."""
        if self.flag == "monitoring":
            return self.sampler._monitoring_lock
        return self.sampler._collection_lock

    def told_to_end(self):
        """Return the event that a stop of the current thread sets."""
        if self.flag == "monitoring":
            return self.sampler._monitoring_stopped
        return self.sampler._collection_stopped

    def let_in(self, moment, other):
        """Give the sampler a flag that lets the other call in at that moment."""
        flag = _FlagThatLetsACallIn(moment, other)
        flag.value = getattr(self.sampler, self.flag)
        kind = type(self.sampler)
        self.sampler.__class__ = type(kind.__name__, (kind,), {self.flag: flag})
        return flag

    def threads(self):
        """Return this sampler's threads that are alive."""
        return [
            thread
            for thread in threading.enumerate()
            if thread.name == self.thread_name and thread not in self.before
        ]

    def threads_after_the_stop(self):
        """Return the threads still alive once each has had time to end."""
        for thread in self.threads():
            thread.join(2)
        return self.threads()

    def end(self):
        """End whatever thread is left; the stops are over."""
        self.over.set()
        for thread in self.threads():
            thread.join(5)


@pytest.mark.parametrize("kind", ["collector", "monitor"])
@pytest.mark.parametrize("interleaving", ["a start inside a stop", "two starts"])
def test_no_interleaving_leaves_a_sampler_thread_no_stop_ends(
    tmp_path, monkeypatch, kind, interleaving
):
    """Whatever calls from two threads do at once, one more stop ends every thread.

    The start falls just after the stop has switched the flag off, or just
    after another start has found it off.
    """
    sampler = _Sampler(kind, tmp_path, monkeypatch)
    try:
        if interleaving == "a start inside a stop":
            sampler.start()
            flag = sampler.let_in("switched off", sampler.start)
            sampler.stop()
        else:
            flag = sampler.let_in("read", sampler.start)
            sampler.start()
        assert flag.let_in
        flag.other.join(10)
        assert not flag.other.is_alive()

        sampler.stop()

        assert sampler.threads_after_the_stop() == []
    finally:
        sampler.end()


@pytest.mark.parametrize("kind", ["collector", "monitor"])
def test_a_sampler_whose_thread_cannot_start_is_off_and_starts_again(
    tmp_path, monkeypatch, kind
):
    """The error reaches the caller, and the next start samples."""
    sampler = _Sampler(kind, tmp_path, monkeypatch)
    start = threading.Thread.start
    refused = []

    def refuse_once(thread):
        if thread.name == sampler.thread_name and not refused:
            refused.append(thread)
            raise RuntimeError("can't start new thread")
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", refuse_once)
    try:
        with pytest.raises(RuntimeError, match="can't start new thread"):
            sampler.start()
        assert getattr(sampler.sampler, sampler.flag) is False

        sampler.start()

        assert len(sampler.threads()) == 1
        sampler.stop()
        assert sampler.threads_after_the_stop() == []
    finally:
        sampler.end()


@pytest.mark.parametrize("kind", ["collector", "monitor"])
def test_a_stop_on_the_thread_inside_a_start_leaves_the_sampler_off(
    tmp_path, monkeypatch, kind
):
    """A signal handler may stop a sampler that its own thread is starting.

    The stop comes before the system launches the sampler's thread, and returns
    as any other. The thread then finds that it was stopped, and ends.
    """
    sampler = _Sampler(kind, tmp_path, monkeypatch)
    start = threading.Thread.start
    stopped_inside = []
    errors = []

    def stop_then_start(thread):
        if thread.name == sampler.thread_name and not stopped_inside:
            stopped_inside.append(thread)
            sampler.stop()
        start(thread)

    def start_and_keep_the_error():
        try:
            sampler.start()
        except Exception as error:
            errors.append(error)

    monkeypatch.setattr(threading.Thread, "start", stop_then_start)
    starter = threading.Thread(target=start_and_keep_the_error, daemon=True)
    try:
        starter.start()
        starter.join(5)

        assert not starter.is_alive()
        assert errors == []
        assert len(stopped_inside) == 1
        # The sampler's thread was launched after the stop
        assert stopped_inside[0].ident is not None
        assert getattr(sampler.sampler, sampler.flag) is False
        assert sampler.threads_after_the_stop() == []
    finally:
        if starter.is_alive():
            # It waits for a lock that it holds itself: let it go on and end
            sampler.lock().release()
            starter.join(5)
        sampler.end()


@pytest.mark.parametrize("kind", ["collector", "monitor"])
def test_a_start_need_not_wait_for_a_stop_that_waits_for_a_stuck_sample(
    tmp_path, monkeypatch, kind
):
    """The stop waits for the stuck thread with the sampler's lock released."""
    sampler = _Sampler(kind, tmp_path, monkeypatch)
    sampler.stuck = _StuckOnce(threading.current_thread())
    stopper = threading.Thread(target=sampler.stop, daemon=True)
    starter = threading.Thread(target=sampler.start, args=(8,), daemon=True)
    try:
        sampler.start(8)
        assert sampler.stuck.entered.wait(5)
        told = sampler.told_to_end()
        stopper.start()
        assert told.wait(5)

        starter.start()
        starter.join(2)

        assert not starter.is_alive()
        assert stopper.is_alive()
    finally:
        sampler.stuck.release.set()
        for thread in (stopper, starter):
            if thread.ident is not None:
                thread.join(15)
        sampler.stop()
        sampler.end()


@pytest.mark.parametrize("kind", ["collector", "monitor"])
def test_the_rest_of_a_stop_does_not_wait_for_a_later_starts_thread(
    tmp_path, monkeypatch, kind
):
    """The stop waits for the thread it told to end, not for the one it finds."""
    sampler = _Sampler(kind, tmp_path, monkeypatch)
    finishing = None
    try:
        sampler.start(8)
        finish = sampler.sampler.begin_stop()
        assert sampler.threads_after_the_stop() == []
        sampler.start(8)

        finishing = threading.Thread(target=finish, daemon=True)
        finishing.start()
        finishing.join(2)

        assert not finishing.is_alive()
        assert len(sampler.threads()) == 1
    finally:
        sampler.stop()
        if finishing is not None:
            finishing.join(15)
        sampler.end()


def test_the_final_snapshot_has_the_phase_of_the_start_it_ends(tmp_path, monkeypatch):
    """A start with another phase, before the snapshot, does not change it."""
    sampler = _Sampler("monitor", tmp_path, monkeypatch)
    recorded = []
    monkeypatch.setattr(
        sampler.sampler,
        "_record_snapshot_metrics",
        lambda snapshot, phase: recorded.append((threading.current_thread(), phase)),
    )
    try:
        sampler.start(8, Phase.CONFIG_LOADING)
        finish = sampler.sampler.begin_stop()
        sampler.start(8, Phase.EXPERIMENT_INITIALIZATION)
        finish()

        here = threading.current_thread()
        assert [phase for thread, phase in recorded if thread is here] == [
            Phase.CONFIG_LOADING
        ]
    finally:
        sampler.stop()
        sampler.end()


@pytest.mark.parametrize("stuck_in", ["collector", "monitor"])
def test_the_observers_lock_is_free_while_a_stop_waits_for_a_stuck_sampler(
    tmp_path, monkeypatch, stuck_in
):
    """A start, or a collection that arms its timer, need not wait with the stop."""
    stuck = _StuckOnce(threading.current_thread(), result=_NO_USAGE)
    observer = _timer_only_observer(tmp_path, _SystemSamples(wanted=1), 3600)
    observer.publish_interval = observer.resource_collection_interval = 8
    observer.initialize_resource_monitor()
    monitor = observer.resource_monitor
    monitor.detailed_monitoring = False
    collector = observer.metrics_collector
    samples = {"collector": lambda: None, "monitor": lambda: _NO_USAGE}
    samples[stuck_in] = stuck
    monkeypatch.setattr(collector, "_collect_basic_metrics", samples["collector"])
    monkeypatch.setattr(monitor, "_take_snapshot", samples["monitor"])
    stopper = threading.Thread(target=observer.stop_monitoring, daemon=True)
    try:
        observer.start_monitoring()
        assert stuck.entered.wait(5)
        told = {
            "collector": collector._collection_stopped,
            "monitor": monitor._monitoring_stopped,
        }[stuck_in]
        stopper.start()
        assert told.wait(5)

        free = observer._monitoring_lock.acquire(timeout=2)
        if free:
            observer._monitoring_lock.release()

        assert free
        assert stopper.is_alive()
    finally:
        stuck.release.set()
        if stopper.ident is not None:
            stopper.join(15)
        observer.close()


class _LockThatLetsACallInOnRelease:
    """An observer's lock that, once armed, runs a call as soon as it is free.

    Only the release by the thread that built this lock counts: a monitoring
    loop takes the lock too. The call runs on a thread of its own, and the
    releasing thread goes on when the call has ended.
    """

    def __init__(self, lock):
        self.lock = lock
        self.thread = threading.current_thread()
        self.call = None
        self.ended = None

    def __enter__(self):
        self.lock.acquire()
        return self

    def __exit__(self, *error):
        self.lock.release()
        if self.call is not None and threading.current_thread() is self.thread:
            other = threading.Thread(target=self.call, daemon=True)
            self.call = None
            other.start()
            other.join(10)
            self.ended = not other.is_alive()


def test_a_start_inside_a_stop_keeps_its_own_samplers(tmp_path, monkeypatch):
    """A start that comes once the stop has freed the lock is not stopped by it."""
    observer = _timer_only_observer(tmp_path, _SystemSamples(wanted=1), 3600)
    observer.publish_interval = observer.resource_collection_interval = 1
    observer.initialize_resource_monitor()
    monitor = observer.resource_monitor
    collector = observer.metrics_collector
    monkeypatch.setattr(monitor, "_take_snapshot", lambda: _NO_USAGE)
    lock = _LockThatLetsACallInOnRelease(observer._monitoring_lock)
    observer._monitoring_lock = lock
    try:
        observer.start_monitoring()
        old = [collector.collection_thread, monitor.monitor_thread]
        lock.call = observer.start_monitoring
        observer.stop_monitoring()

        assert lock.ended is True
        assert observer.monitoring_active is True
        new = [collector.collection_thread, monitor.monitor_thread]
        assert [thread.is_alive() for thread in new] == [True, True]
        for thread in old:
            thread.join(5)
        assert [thread.is_alive() for thread in old] == [False, False]

        observer.stop_monitoring()

        assert [thread.is_alive() for thread in new] == [False, False]
    finally:
        # Also when the observer takes its monitoring for stopped
        collector.stop_collection_thread()
        monitor.stop()
        observer.close()


def test_a_stop_does_not_wait_for_the_loop_of_a_start_inside_it(tmp_path):
    """With no MetricsCollector, the stop waits for its own start's loop only."""
    observer = MetricsObserver(
        output_dir=str(tmp_path),
        collect_system_metrics=False,
        publish_interval=1,
        metric_collection_interval=3600,
    )
    lock = _LockThatLetsACallInOnRelease(observer._monitoring_lock)
    observer._monitoring_lock = lock
    try:
        observer.start_monitoring()
        old_loop = observer.monitoring_thread
        lock.call = observer.start_monitoring
        observer.stop_monitoring()

        assert lock.ended is True
        assert observer.monitoring_active is True
        assert observer.monitoring_thread is not old_loop
        assert observer.monitoring_thread.is_alive()
        assert not old_loop.is_alive()
        log = _read(tmp_path / "metrics_observer.log")
        assert "Monitoring thread still running" not in log
    finally:
        observer.close()


class _Levels(logging.Handler):
    """A handler that keeps the level and the text of each record."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        """Keep the record's level and text."""
        self.lines.append((record.levelname, record.getMessage()))


def test_monitoring_takes_over_a_running_collector_without_a_warning(tmp_path):
    """The collector of an experiment runs already: it keeps its interval.

    The observer starts no second thread and says so at DEBUG, and its stop
    ends the thread that the metrics section started.
    """
    collector = MetricsConfig(enabled=True, collection_interval=7).start_collector(
        "takes_over", tmp_path / "collector"
    )
    thread = collector.collection_thread
    lines = _Levels()
    collector.logger.addHandler(lines)
    observer = MetricsObserver(
        output_dir=str(tmp_path),
        log_level="DEBUG",
        collect_system_metrics=False,
        publish_interval=1,
        metric_collection_interval=3600,
        metrics_collector=collector,
    )
    try:
        observer.start_monitoring()

        assert [line for line in lines.lines if line[0] == "WARNING"] == []
        assert collector.collection_thread is thread
        assert thread.is_alive()
        assert collector.collection_interval == 7
        assert "MetricsCollector already collects every 7.0 seconds" in _read(
            tmp_path / "metrics_observer.log"
        )

        observer.stop_monitoring()

        assert not thread.is_alive()
        assert collector.collection_running is False
    finally:
        collector.logger.removeHandler(lines)
        collector.stop_collection_thread()
        observer.close()


def test_no_resource_monitor_runs_with_system_metrics_off(tmp_path):
    """The setting stops the machine's samples; the collector's own go on."""
    observer = _timer_only_observer(tmp_path, _SystemSamples(wanted=1), 3600)
    observer.publish_interval = 1
    collector = observer.metrics_collector
    try:
        observer.start_monitoring()

        assert observer.resource_monitor is None
        assert collector.get_metrics(component="resource_monitor") == []
        assert "ResourceMonitor initialized" not in _read(
            tmp_path / "metrics_observer.log"
        )
        assert collector.collection_thread.is_alive()
    finally:
        # A monitor built against the setting is stopped here too
        observer.close()


def _observer_whose_collector_arrives_late(tmp_path):
    """Return an observer, its resource samples on, that got its collector late."""
    observer = MetricsObserver(
        output_dir=str(tmp_path),
        publish_interval=1,
        resource_collection_interval=1,
        metric_collection_interval=3600,
    )
    observer.collectors = []
    observer.metrics_collector = MetricsCollector(
        experiment_name="late", output_dir=tmp_path / "collector"
    )
    return observer


class _IdleMonitor(ResourceMonitor):
    """A ResourceMonitor whose samples read nothing from the machine."""

    def _take_snapshot(self):
        return _NO_USAGE

    def _record_process_metrics(self, phase):
        """Look at no process."""


@pytest.mark.parametrize("then", ["nothing", "a start"])
def test_a_stop_does_not_wait_for_a_monitor_being_built(tmp_path, monkeypatch, then):
    """A start builds the late ResourceMonitor while a stop can still go through.

    The overtaken start puts its monitor nowhere: the observer has none, or
    keeps the one that a later start built and runs. The log names only a
    monitor that the observer got.
    """
    entered = threading.Event()
    release = threading.Event()
    built = []

    class SlowFirstMonitor(_IdleMonitor):
        """A monitor whose first instance reads its counters slowly."""

        def __init__(self, *args, **kwargs):
            built.append(self)
            if len(built) == 1:
                entered.set()
                release.wait(10)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(metrics_module, "ResourceMonitor", SlowFirstMonitor)
    observer = _observer_whose_collector_arrives_late(tmp_path)
    starter = threading.Thread(target=observer.start_monitoring, daemon=True)
    stopper = threading.Thread(target=observer.stop_monitoring, daemon=True)
    try:
        starter.start()
        assert entered.wait(5)
        stopper.start()
        stopper.join(2)
        assert not stopper.is_alive()
        if then == "a start":
            observer.start_monitoring()
            assert len(built) == 2

        release.set()
        starter.join(10)

        assert not starter.is_alive()
        assert built[0].monitor_thread is None
        log = _read(tmp_path / "metrics_observer.log")
        if then == "nothing":
            assert observer.resource_monitor is None
            assert log.count("ResourceMonitor initialized") == 0
        else:
            assert observer.resource_monitor is built[1]
            assert log.count("ResourceMonitor initialized") == 1
            assert built[1].monitor_thread.is_alive()
            observer.stop_monitoring()
            assert not built[1].monitor_thread.is_alive()
    finally:
        release.set()
        starter.join(10)
        if stopper.ident is not None:
            stopper.join(10)
        observer.close()


def test_a_callers_monitor_stays_when_it_comes_during_the_late_build(
    tmp_path, monkeypatch
):
    """The start runs the monitor it finds, and drops the one it was building."""
    observer = _observer_whose_collector_arrives_late(tmp_path)
    built = []

    class MonitorOvertakenByACallers(_IdleMonitor):
        """A monitor during whose first build a caller puts its own in place."""

        def __init__(self, *args, **kwargs):
            built.append(self)
            if len(built) == 1:
                observer.initialize_resource_monitor()
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(metrics_module, "ResourceMonitor", MonitorOvertakenByACallers)
    try:
        observer.start_monitoring()

        assert len(built) == 2
        late, callers = built
        assert observer.resource_monitor is callers
        assert callers.monitor_thread.is_alive()
        assert late.monitor_thread is None
        observer.stop_monitoring()
        assert not callers.monitor_thread.is_alive()
    finally:
        for monitor in built:
            monitor.stop()
        observer.close()


def test_a_start_stopped_in_its_first_collection_builds_no_monitor(
    tmp_path, monkeypatch
):
    """A monitor built after the stop would still record its first readings."""
    observer = _observer_whose_collector_arrives_late(tmp_path)

    class StoppingSamples(_SystemSamples):
        """Samples whose collection stops the monitoring it belongs to."""

        def collect(self):
            """Stop monitoring, then return the sample."""
            observer.stop_monitoring()
            return super().collect()

    observer.collectors = [StoppingSamples(wanted=1)]
    try:
        observer.start_monitoring()

        assert observer.monitoring_active is False
        assert observer.resource_monitor is None
        collector = observer.metrics_collector
        assert collector.get_metrics(component="resource_monitor") == []
    finally:
        observer.close()


@pytest.mark.parametrize("restart_in", ["before the callback", "in the callback"])
def test_a_timer_that_outlives_a_restart_collects_nothing(
    tmp_path, monkeypatch, restart_in
):
    """A timer of the stopped monitoring reads its own stop, not the restart.

    The restart falls before the timer's callback begins, which then starts no
    collection, or once the callback has let its collection begin, which then
    collects nothing and leaves the restarted monitoring's timer in place.
    """
    samples = _SystemSamples(wanted=1)
    observer = _timer_only_observer(tmp_path, samples, 3600)
    collect = observer._collect_current_metrics
    begun = []
    at_restart = []

    def restart():
        observer.stop_monitoring()
        observer.start_monitoring()
        at_restart.append((samples.count, observer.collection_timer))

    def collection(stopped=None):
        begun.append(stopped)
        if restart_in == "in the callback":
            monkeypatch.setattr(observer, "_collect_current_metrics", collect)
            restart()
        collect(stopped)

    try:
        observer.start_monitoring()
        old_timer = observer.collection_timer
        if restart_in == "before the callback":
            restart()
        monkeypatch.setattr(observer, "_collect_current_metrics", collection)

        # What the timer runs when it fires, run here instead of an hour later
        old_timer.function()

        assert len(begun) == (1 if restart_in == "in the callback" else 0)
        assert [(samples.count, observer.collection_timer)] == at_restart
        assert observer.monitoring_active is True
        assert not observer.collection_timer.finished.is_set()
    finally:
        observer.close()


def test_no_collection_timer_runs_after_monitoring_stops(tmp_path, monkeypatch):
    """A stop that falls while a collection timer is scheduled still cancels it.

    Only this observer's timers count. threading.Timer is patched for the whole
    process, and an observer that another test left monitoring in this worker
    keeps scheduling timers of its own meanwhile. A timer is this observer's
    when it is built during this observer's collection, on the thread running
    that collection.
    """
    timers = []
    stoppers = []
    in_own_collection = threading.local()

    class StopWhileSchedulingTimer(_REAL_TIMER):
        """A timer whose creation lets another thread stop the monitoring."""

        def __init__(self, interval, function, args=None, kwargs=None):
            super().__init__(interval, function, args, kwargs)
            if not getattr(in_own_collection, "active", False):
                return
            timers.append(self)
            if not stoppers:
                stopper = threading.Thread(target=observer.stop_monitoring)
                stoppers.append(stopper)
                stopper.start()
                # Give the stop every chance to run before this timer starts
                stopper.join(0.5)

    observer = MetricsObserver(
        output_dir=str(tmp_path),
        publish_interval=3600,
        metric_collection_interval=3600,
    )
    collect = observer._collect_current_metrics

    def own_collection(*args, **kwargs):
        in_own_collection.active = True
        try:
            collect(*args, **kwargs)
        finally:
            in_own_collection.active = False

    monkeypatch.setattr(observer, "_collect_current_metrics", own_collection)
    monkeypatch.setattr(threading, "Timer", StopWhileSchedulingTimer)
    try:
        observer.start_monitoring()
        assert stoppers, "this observer scheduled no collection timer"
        stoppers[0].join(5)

        assert observer.monitoring_active is False
        assert timers
        assert all(timer.finished.is_set() for timer in timers)
    finally:
        for timer in timers:
            timer.cancel()
        observer.close()


class _CountingCollector(metrics_module.IMetricsCollector):
    """A collector that counts its collections and says when it has enough."""

    def __init__(self, wanted):
        self.count = 0
        self.wanted = wanted
        self.enough = threading.Event()

    def collect(self):
        """Count this collection; it yields no metric."""
        self.count += 1
        if self.count >= self.wanted:
            self.enough.set()
        return {}

    def get_name(self):
        """Name the collector."""
        return "counting"


@pytest.mark.parametrize(
    "with_metrics_collector",
    [False, True],
    ids=["monitoring-thread", "metrics-collector"],
)
def test_collection_repeats_every_metric_collection_interval(
    tmp_path, with_metrics_collector
):
    """Real-time collection runs every metric_collection_interval until stopped.

    The publish interval is an hour, so after the collections monitoring makes
    as it starts, each one comes from the collection timer arming the next.
    With a MetricsCollector the observer starts no monitoring thread of its
    own, so the timer alone collects. The interval is read from the timer, not
    from the time the collections took, which a busy machine stretches.
    """
    metrics_collector = None
    if with_metrics_collector:
        metrics_collector = MetricsCollector(
            experiment_name="repeats",
            output_dir=tmp_path / "collector",
            collection_interval=3600,
        )
    observer = MetricsObserver(
        output_dir=str(tmp_path),
        log_level="DEBUG",
        collect_system_metrics=False,
        publish_interval=3600,
        metric_collection_interval=0.05,
        metrics_collector=metrics_collector,
    )
    counter = _CountingCollector(wanted=6)
    observer.collectors = [counter]
    try:
        observer.start_monitoring()
        assert counter.enough.wait(5), f"{counter.count} collections in 5 s"
        assert observer.collection_timer.interval == 0.05
    finally:
        observer.close()
    # The stop cancelled the pending timer, and no collection armed another
    assert observer.collection_timer is None
    assert "Scheduled next metrics collection in 0.05 seconds" in _read(
        tmp_path / "metrics_observer.log"
    )


@pytest.mark.parametrize(
    "interval",
    [0, -1, None, "5", float("nan")],
    ids=["zero", "negative", "none", "text", "nan"],
)
def test_an_interval_that_is_no_number_above_zero_is_refused(tmp_path, interval):
    """The observer is not built, and leaves no handler on the shared logger."""
    with pytest.raises(ValueError, match="metric_collection_interval"):
        MetricsObserver(output_dir=str(tmp_path), metric_collection_interval=interval)

    assert _handlers_writing("MetricsObserver", tmp_path / "metrics_observer.log") == []


@pytest.mark.parametrize("interval", [0.05, 1e10, float("inf"), True])
def test_any_interval_above_zero_is_accepted(tmp_path, interval):
    """Fractions, very large values and infinity build an observer."""
    observer = MetricsObserver(
        output_dir=str(tmp_path), metric_collection_interval=interval
    )
    observer.close()

    assert observer.metric_collection_interval == interval


class _SystemSamples(_CountingCollector):
    """A counting collector whose samples hold two metrics of the system."""

    def collect(self):
        """Count this collection and return its number as both metrics."""
        super().collect()
        return {
            "process_cpu_percent": float(self.count),
            "process_memory_mb": float(self.count),
        }

    def get_name(self):
        """Take the system collector's name, whose samples feed a test's snapshots."""
        return "system"


def _timer_only_observer(tmp_path, collector, interval):
    """Return an observer that only its start, its timer and its callers collect for.

    Given a MetricsCollector, an observer starts no monitoring thread of its own.

    Args:
        tmp_path: The folder of the observer's log.
        collector: The observer's one collector.
        interval: The observer's metric_collection_interval, in seconds.

    Returns:
        The observer, not monitoring yet.
    """
    observer = MetricsObserver(
        output_dir=str(tmp_path),
        collect_system_metrics=False,
        publish_interval=3600,
        metric_collection_interval=interval,
        metrics_collector=MetricsCollector(
            experiment_name="timer_only",
            output_dir=tmp_path / "collector",
            collection_interval=3600,
        ),
    )
    observer.collectors = [collector]
    return observer


def test_a_collection_from_a_caller_replaces_the_pending_timer(tmp_path):
    """However many callers collect, one timer is pending: one chain, one rate."""
    observer = _timer_only_observer(tmp_path, _CountingCollector(wanted=1), 3600)
    timers = []
    try:
        observer.start_monitoring()
        timers.append(observer.collection_timer)
        for _ in range(5):
            observer.publish_metrics_summary()
            timers.append(observer.collection_timer)

        assert len(set(timers)) == 6
        pending = [timer for timer in timers if not timer.finished.is_set()]
        assert pending == [observer.collection_timer]
    finally:
        for timer in timers:
            timer.cancel()
        observer.close()


class _UnprintableError(Exception):
    """An error whose text cannot be built."""

    def __str__(self):
        raise RuntimeError("no text")


#: An error, and what names it in the log
_ERRORS = pytest.mark.parametrize(
    "error, named",
    [
        (ValueError("one bad record"), "one bad record"),
        (_UnprintableError(), "_UnprintableError (message cannot be printed)"),
    ],
    ids=["printable", "unprintable"],
)


def _error_lines(tmp_path, text):
    """Return the ERROR lines of the observer's log that hold a text."""
    return [
        line
        for line in _read(tmp_path / "metrics_observer.log").splitlines()
        if "ERROR" in line and text in line
    ]


def _fail_collection(observer, monkeypatch, error, number):
    """Let one collection of _SystemSamples, named by its number, fail to record."""
    record_metric = observer.metrics_collector.record_metric

    def fail_then(name, value, **kwargs):
        if name == "system.process_cpu_percent" and value == float(number):
            raise error
        record_metric(name=name, value=value, **kwargs)

    monkeypatch.setattr(observer.metrics_collector, "record_metric", fail_then)


@_ERRORS
def test_a_failed_timer_collection_is_logged_and_the_next_one_runs(
    tmp_path, monkeypatch, error, named
):
    """One record that fails on the timer's thread does not end the collections."""
    samples = _SystemSamples(wanted=4)
    observer = _timer_only_observer(tmp_path, samples, 0.05)
    # The start makes the first collection, the timer the second
    _fail_collection(observer, monkeypatch, error, number=2)
    try:
        observer.start_monitoring()
        went_on = samples.enough.wait(5)
    finally:
        observer.close()

    line = f"Error in timed metrics collection: {named}"
    seen = {
        "later collections ran": went_on,
        "one ERROR names the error": len(_error_lines(tmp_path, line)) == 1,
        "the stop left no timer": observer.collection_timer is None,
    }
    assert seen == dict.fromkeys(seen, True)


def test_the_monitoring_loop_goes_on_after_an_error_that_cannot_be_printed(
    tmp_path, monkeypatch
):
    """The loop's thread outlives the error, which the log names by its class.

    At DEBUG the log also says why the error's text is missing.
    """
    observer = MetricsObserver(
        output_dir=str(tmp_path),
        log_level="DEBUG",
        collect_system_metrics=False,
        publish_interval=0.05,
        metric_collection_interval=3600,
    )
    samples = _SystemSamples(wanted=3)
    observer.collectors = [samples]
    add_metrics = observer.aggregator.add_metrics
    failed = []

    def fail_once(metrics):
        # The start collects on the test's thread, the loop on its own
        if threading.current_thread() is not test_thread and not failed:
            failed.append(metrics)
            raise _UnprintableError
        add_metrics(metrics)

    test_thread = threading.current_thread()
    monkeypatch.setattr(observer.aggregator, "add_metrics", fail_once)
    # A thread that dies of its error would only add a warning to the run
    monkeypatch.setattr(threading, "excepthook", lambda args: None)
    try:
        observer.start_monitoring()

        assert samples.enough.wait(5), f"{samples.count} collections in 5 s"
        line = (
            "Error in metrics collection loop: "
            "_UnprintableError (message cannot be printed)"
        )
        assert len(_error_lines(tmp_path, line)) == 1
        assert "\nRuntimeError: no text\n" in _read(tmp_path / "metrics_observer.log")
    finally:
        observer.close()


def test_a_collector_whose_error_cannot_be_printed_costs_only_its_own_metrics(
    tmp_path, monkeypatch
):
    """The other collectors' metrics are kept, and the log names the class."""

    def fail():
        raise _UnprintableError

    failing = _CountingCollector(wanted=1)
    monkeypatch.setattr(failing, "collect", fail)
    observer = _timer_only_observer(tmp_path, failing, 3600)
    observer.collectors.append(_SystemSamples(wanted=1))
    try:
        observer.start_monitoring()

        assert len(observer.aggregator.metrics_history) == 1
        line = (
            "Error collecting metrics from counting: "
            "_UnprintableError (message cannot be printed)"
        )
        assert len(_error_lines(tmp_path, line)) == 1
    finally:
        observer.close()


@_ERRORS
def test_a_failed_first_collection_is_logged_and_the_start_goes_on(
    tmp_path, monkeypatch, error, named
):
    """The start arms the timer and starts its samplers all the same."""
    observer = _timer_only_observer(tmp_path, _SystemSamples(wanted=1), 3600)
    _fail_collection(observer, monkeypatch, error, number=1)
    try:
        observer.start_monitoring()

        line = f"Error in first metrics collection: {named}"
        assert len(_error_lines(tmp_path, line)) == 1
        assert observer.monitoring_active is True
        assert observer.collection_timer.is_alive()
        assert observer.metrics_collector.collection_thread.is_alive()
    finally:
        observer.close()


def _fail_with(error):
    """Return a function that raises an error, whatever it is called with."""

    def fail(*args, **kwargs):
        raise error

    return fail


@pytest.mark.parametrize("cause", ["an interrupt", "a log line that fails"])
def test_an_error_that_leaves_the_first_collection_leaves_monitoring_off(
    tmp_path, monkeypatch, cause
):
    """The caller gets the error, no timer stays, and a later start works."""
    observer = _timer_only_observer(tmp_path, _SystemSamples(wanted=1), 3600)
    error = KeyboardInterrupt() if cause == "an interrupt" else OSError("no log")
    try:
        with monkeypatch.context() as patched:
            if cause == "an interrupt":
                _fail_collection(observer, patched, error, number=1)
            else:
                _fail_collection(observer, patched, ValueError("one"), number=1)
                patched.setattr(observer.logger, "error", _fail_with(error))
            with pytest.raises(type(error)) as raised:
                observer.start_monitoring()

        assert raised.value is error
        assert observer.monitoring_active is False
        assert observer.collection_timer is None
        observer.start_monitoring()
        assert observer.monitoring_active is True
        assert observer.collection_timer.is_alive()
    finally:
        observer.close()


def test_a_constructor_that_raises_from_its_start_leaves_no_timer(
    tmp_path, monkeypatch
):
    """Its caller holds no observer, so nothing else could end the timers."""
    built, armed = [], []
    start_monitoring = MetricsObserver.start_monitoring

    def recording_start(observer):
        built.append(observer)
        start_monitoring(observer)

    class RecordingTimer(_REAL_TIMER):
        """A timer that the test sees even when the observer has dropped it."""

        def start(self):
            super().start()
            # The timers of an observer that another test left are not listed
            if built and built[0].collection_timer is self:
                armed.append(self)

    def fail_errors(record):
        if record.levelno >= logging.ERROR:
            raise OSError("no log")
        return True

    monkeypatch.setattr(MetricsObserver, "start_monitoring", recording_start)
    monkeypatch.setattr(threading, "Timer", RecordingTimer)
    monkeypatch.setattr(
        metrics_module.MetricsAggregator, "add_metrics", _fail_with(ValueError("one"))
    )
    logger = logging.getLogger("MetricsObserver")
    logger.addFilter(fail_errors)
    try:
        with pytest.raises(OSError, match="no log"):
            MetricsObserver(
                output_dir=str(tmp_path),
                collect_system_metrics=False,
                metric_collection_interval=3600,
                enable_real_time_monitoring=True,
            )

        [observer], [timer] = built, armed
        assert observer.collection_timer is None
        assert observer.monitoring_active is False
        timer.join(5)
        assert not timer.is_alive()
    finally:
        logger.removeFilter(fail_errors)
        for observer in built:
            observer.close()


def test_an_interrupted_start_leaves_a_later_one_on(tmp_path, monkeypatch):
    """A signal handler may stop and start monitoring inside the first collection."""
    samples = _SystemSamples(wanted=1)
    observer = _timer_only_observer(tmp_path, samples, 3600)
    collect = samples.collect

    def restart_then_interrupt():
        sample = collect()
        if samples.count == 1:
            observer.stop_monitoring()
            observer.start_monitoring()
            raise KeyboardInterrupt
        return sample

    monkeypatch.setattr(samples, "collect", restart_then_interrupt)
    try:
        with pytest.raises(KeyboardInterrupt):
            observer.start_monitoring()

        assert observer.monitoring_active is True
        assert observer.collection_timer.is_alive()
    finally:
        observer.close()


class _LockThatTellsWhoAsks:
    """A lock that says, once told to look, when it is asked for."""

    def __init__(self, lock):
        self.lock = lock
        self.looking = False
        self.asked = threading.Event()

    def __enter__(self):
        if self.looking:
            self.asked.set()
        return self.lock.__enter__()

    def __exit__(self, *error):
        return self.lock.__exit__(*error)


def test_an_interrupted_start_switches_off_under_the_observers_lock(
    tmp_path, monkeypatch
):
    """A stop and a start on another thread cannot fall inside the switch."""
    samples = _SystemSamples(wanted=1)
    observer = _timer_only_observer(tmp_path, samples, 3600)
    real_lock = observer._monitoring_lock
    lock = observer._monitoring_lock = _LockThatTellsWhoAsks(real_lock)
    held, release = threading.Event(), threading.Event()

    def hold():
        with real_lock:
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold, daemon=True)

    def interrupt():
        holder.start()
        assert held.wait(5)
        lock.looking = True
        raise KeyboardInterrupt

    def start():
        with pytest.raises(KeyboardInterrupt):
            observer.start_monitoring()

    monkeypatch.setattr(samples, "collect", interrupt)
    starter = threading.Thread(target=start, daemon=True)
    try:
        starter.start()
        assert lock.asked.wait(5), "the start asked for no lock"
        assert observer.monitoring_active is True
        release.set()
        starter.join(5)
        assert not starter.is_alive()
        assert observer.monitoring_active is False
    finally:
        release.set()
        starter.join(5)
        observer.close()


def test_an_experiment_whose_first_sample_fails_keeps_its_metrics_observer(
    tmp_path, monkeypatch
):
    """The experiment's own observer is registered and records what is exported.

    Monitoring starts while the observer is built, so an error of the first
    sample would leave the experiment without it, and each test would then make
    a metrics observer whose records nothing exports.
    """
    EventManager.reset_instance()
    config = GlobalConfig()
    config.observers.logger.enabled = False
    config.observers.storage.enabled = False
    config.observers.metrics.enabled = True
    get_observer_factory(config)
    event_manager = EventManager.get_instance()
    experiment = ExperimentObserverMixin()
    experiment.global_config = config
    experiment.event_manager = event_manager
    experiment.logger = logging.Logger("tests.metrics_log_own_lines.experiment")
    experiment.log_level = logging.INFO
    experiment.logs_dir = tmp_path / "experiment"
    experiment.metrics_collector = MetricsCollector(
        experiment_name="first_sample",
        output_dir=tmp_path / "collector",
        collection_interval=3600,
    )
    record_metric = experiment.metrics_collector.record_metric
    failed = []

    def fail_once(name, *args, **kwargs):
        if name.startswith("system.") and not failed:
            failed.append(name)
            raise ValueError("one bad record")
        record_metric(name, *args, **kwargs)

    monkeypatch.setattr(experiment.metrics_collector, "record_metric", fail_once)
    test_case = _TestCaseObservers(config, event_manager, "alpha", tmp_path / "alpha")
    try:
        experiment.register_metric()
        test_case.setup_observers()

        assert failed
        [observer, *_] = event_manager.get_registered_observer("experiment_metrics")
        assert observer.monitoring_active is True
        assert not event_manager.has_observer("test_metrics_alpha")
        event_manager.notify(
            test_events.TestFailedEvent(test_id="alpha", error_message="it broke")
        )
        observer.stop_monitoring()
        exported = tmp_path / "metrics.json"
        MetricsExporter(experiment.metrics_collector).export_to_json(exported)
        exported_records = json.loads(_read(exported))["raw_metrics"]
        # The stop records the resource monitor's final sample
        assert "cpu_percent" in {
            record["name"] for record in exported_records["resource_metrics"]
        }
        assert ["it broke"] == [
            record["metadata"]["error_message"] for record in exported_records["errors"]
        ]
    finally:
        test_case.teardown_observers()
        for name in ("experiment_metrics", "test_metrics_alpha"):
            left = get_observer_factory().get_observer(name)
            if left is not None:
                left.close()
        experiment.metrics_collector.stop_collection_thread()
        get_observer_factory(GlobalConfig())
        EventManager.reset_instance()


class _RefusedThreads:
    """The system's refusal to start some of one observer's threads.

    ``refusals`` says how many times each kind is refused: "timer" for the
    observer's collection timers, and a sampler by its thread's name. A timer
    counts only while this observer schedules it, so those of an observer that
    another test left monitoring start as always. Each refusal raises ``error``,
    by default the system's own.
    """

    def __init__(self, monkeypatch, observer, refusals, error=None):
        self.refusals = refusals
        self.refused = []
        self.scheduling = threading.local()
        start = threading.Thread.start
        schedule = observer._schedule_next_collection

        def start_or_refuse(thread):
            kind = thread.name
            if isinstance(thread, _REAL_TIMER):
                own = getattr(self.scheduling, "active", False)
                kind = "timer" if own else None
            if self.refusals.get(kind, 0) > 0:
                self.refusals[kind] -= 1
                self.refused.append(kind)
                raise error or RuntimeError("can't start new thread")
            start(thread)

        def own_schedule(*args, **kwargs):
            self.scheduling.active = True
            try:
                schedule(*args, **kwargs)
            finally:
                self.scheduling.active = False

        monkeypatch.setattr(observer, "_schedule_next_collection", own_schedule)
        monkeypatch.setattr(threading.Thread, "start", start_or_refuse)


def _observer_with_idle_samplers(tmp_path, monkeypatch, with_metrics_collector=True):
    """Return an observer, and its ResourceMonitor, that read no machine counter."""
    if with_metrics_collector:
        observer = _timer_only_observer(tmp_path, _SystemSamples(wanted=1), 3600)
        observer.initialize_resource_monitor()
        monitor = observer.resource_monitor
        monitor.interval = 0.05
        monitor.detailed_monitoring = False
        monkeypatch.setattr(monitor, "_take_snapshot", lambda: _NO_USAGE)
    else:
        observer = MetricsObserver(
            output_dir=str(tmp_path),
            collect_system_metrics=False,
            publish_interval=1,
            metric_collection_interval=3600,
        )
        observer.collectors = [_SystemSamples(wanted=1)]
    return observer


@_ERRORS
@pytest.mark.parametrize(
    "with_metrics_collector, refused, line",
    [
        (True, "ResourceMonitor", "Could not start the ResourceMonitor"),
        (True, "MetricsCollector", "Could not start the MetricsCollector's thread"),
        (False, "MetricsObserverMonitor", "Could not start the monitoring thread"),
    ],
    ids=["resource-monitor", "metrics-collector", "monitoring-thread"],
)
def test_a_sampler_that_cannot_start_is_named_and_the_start_goes_on(
    tmp_path, monkeypatch, with_metrics_collector, refused, line, error, named
):
    """The timer and the other sampler run, and a stop and a restart work."""
    observer = _observer_with_idle_samplers(
        tmp_path, monkeypatch, with_metrics_collector
    )
    threads = _RefusedThreads(monkeypatch, observer, {refused: 1}, error)

    def running():
        found = {"timer": observer.collection_timer}
        if with_metrics_collector:
            found["ResourceMonitor"] = observer.resource_monitor.monitor_thread
            found["MetricsCollector"] = observer.metrics_collector.collection_thread
        else:
            found["MetricsObserverMonitor"] = observer.monitoring_thread
        return {
            name
            for name, thread in found.items()
            if thread is not None and thread.is_alive()
        }

    try:
        observer.start_monitoring()

        assert threads.refused == [refused]
        assert observer.monitoring_active is True
        expected = {"timer"}
        if with_metrics_collector:
            expected |= {"ResourceMonitor", "MetricsCollector"} - {refused}
        assert running() == expected
        assert len(_error_lines(tmp_path, f"{line}: {named}")) == 1
        said_started = "Started ResourceMonitor" in _read(
            tmp_path / "metrics_observer.log"
        )
        assert said_started == ("ResourceMonitor" in expected)
        if refused == "MetricsObserverMonitor":
            assert observer.monitoring_thread is None

        observer.stop_monitoring()
        assert running() == set()
        observer.start_monitoring()
        assert running() == expected | {refused}
    finally:
        observer.close()


@pytest.mark.parametrize(
    "with_metrics_collector", [True, False], ids=["metrics-collector", "alone"]
)
def test_a_start_that_can_start_nothing_leaves_monitoring_off(
    tmp_path, monkeypatch, with_metrics_collector
):
    """Monitoring reads as on only while something samples; a later start works."""
    observer = _observer_with_idle_samplers(
        tmp_path, monkeypatch, with_metrics_collector
    )
    _RefusedThreads(
        monkeypatch,
        observer,
        {
            "timer": 2,
            "ResourceMonitor": 1,
            "MetricsCollector": 1,
            "MetricsObserverMonitor": 1,
        },
    )
    samples = observer.collectors[0]
    try:
        observer.start_monitoring()

        assert observer.monitoring_active is False
        assert observer.collection_timer is None
        assert len(_error_lines(tmp_path, "Real-time monitoring is off")) == 1
        # A summary collects nothing while monitoring is off
        observer.publish_metrics_summary()
        assert samples.count == 1
        assert observer.collection_timer is None

        observer.start_monitoring()
        assert observer.monitoring_active is True
        assert observer.collection_timer.is_alive()
    finally:
        observer.close()


@pytest.mark.parametrize(
    "alone",
    [
        "timer",
        "ResourceMonitor",
        "MetricsCollector",
        "a collector that runs already",
        "MetricsObserverMonitor",
    ],
)
def test_one_sampler_alone_keeps_monitoring_on(tmp_path, monkeypatch, alone):
    """Whichever it is, a stop must find monitoring on to end it."""
    observer = _observer_with_idle_samplers(
        tmp_path, monkeypatch, alone != "MetricsObserverMonitor"
    )
    if alone == "a collector that runs already":
        observer.metrics_collector.start_collection_thread(interval=1)
    refusals = {
        "timer": 2,
        "ResourceMonitor": 1,
        "MetricsCollector": 1,
        "MetricsObserverMonitor": 1,
    }
    refusals.pop(alone, None)
    _RefusedThreads(monkeypatch, observer, refusals)
    try:
        observer.start_monitoring()

        assert observer.monitoring_active is True
        assert _error_lines(tmp_path, "Real-time monitoring is off") == []
    finally:
        observer.close()


@pytest.mark.parametrize(
    "alone, line",
    [
        ("ResourceMonitor", "Could not start the ResourceMonitor: no log"),
        ("MetricsCollector", "Could not start the MetricsCollector's thread: no log"),
        ("MetricsObserverMonitor", "Could not start the monitoring thread: no log"),
    ],
    ids=["resource-monitor", "metrics-collector", "monitoring-thread"],
)
def test_a_sampler_whose_start_fails_after_its_thread_runs_ends_at_the_stop(
    tmp_path, monkeypatch, alone, line
):
    """Its thread runs, so monitoring is on, though nothing else could start."""
    observer = _observer_with_idle_samplers(
        tmp_path, monkeypatch, alone != "MetricsObserverMonitor"
    )
    refusals = {"timer": 2, "ResourceMonitor": 1, "MetricsCollector": 1}
    refusals.pop(alone, None)
    _RefusedThreads(monkeypatch, observer, refusals)
    monitor, collector = observer.resource_monitor, observer.metrics_collector
    started = []
    start = threading.Thread.start

    def recording_start(thread):
        start(thread)
        if thread.name == alone:
            started.append(thread)
            if alone == "MetricsObserverMonitor":
                raise OSError("no log")

    def then_fail(start_sampler):
        def start_then_fail(*args, **kwargs):
            start_sampler(*args, **kwargs)
            raise OSError("no log")

        return start_then_fail

    monkeypatch.setattr(threading.Thread, "start", recording_start)
    if alone == "ResourceMonitor":
        monkeypatch.setattr(monitor, "start", then_fail(monitor.start))
    elif alone == "MetricsCollector":
        monkeypatch.setattr(
            collector,
            "start_collection_thread",
            then_fail(collector.start_collection_thread),
        )
    try:
        observer.start_monitoring()

        [thread] = started
        assert thread.is_alive()
        assert observer.monitoring_active is True
        assert len(_error_lines(tmp_path, line)) == 1
        assert _error_lines(tmp_path, "Real-time monitoring is off") == []
        observer.close()
        assert not thread.is_alive()
    finally:
        observer.close()
        if monitor is not None:
            monitor.stop()
        if collector is not None:
            collector.stop_collection_thread()


@pytest.mark.parametrize("failures", [1, 2])
def test_a_timer_whose_start_fails_after_its_thread_runs_is_cancelled(
    tmp_path, monkeypatch, failures
):
    """The observer drops the timer, so no later stop could end its thread."""
    observer = _timer_only_observer(tmp_path, _SystemSamples(wanted=1), 3600)
    failed = []
    start = threading.Thread.start

    def start_then_fail(thread):
        start(thread)
        if thread is observer.collection_timer and len(failed) < failures:
            failed.append(thread)
            raise TimeoutError("late")

    monkeypatch.setattr(threading.Thread, "start", start_then_fail)
    try:
        observer.start_monitoring()

        assert len(failed) == failures
        pending = observer.collection_timer
        assert (pending is None) == (failures == 2)
        observer.close()
        timers = failed if pending is None else [*failed, pending]
        for timer in timers:
            timer.join(2)
        assert [timer for timer in timers if timer.is_alive()] == []
    finally:
        observer.close()
        for timer in failed:
            timer.cancel()


def test_a_build_error_that_cannot_be_printed_costs_the_start_only_the_monitor(
    tmp_path, monkeypatch
):
    """The start goes on without the late ResourceMonitor, whose error is named."""
    observer = _observer_whose_collector_arrives_late(tmp_path)

    def fail(*args, **kwargs):
        raise _UnprintableError

    monkeypatch.setattr(metrics_module, "ResourceMonitor", fail)
    try:
        observer.start_monitoring()

        assert observer.resource_monitor is None
        assert observer.metrics_collector.collection_thread.is_alive()
        assert (
            "Failed to initialize ResourceMonitor: "
            "_UnprintableError (message cannot be printed)"
        ) in _read(tmp_path / "metrics_observer.log")
    finally:
        observer.close()


@_ERRORS
@pytest.mark.parametrize("refusals", [1, 2])
def test_a_timer_that_cannot_start_is_tried_once_more_then_said_to_be_over(
    tmp_path, monkeypatch, refusals, error, named
):
    """Refused once, the chain goes on; twice, the log says that it has ended.

    No timer that never started stays on the observer, and the next collection
    from elsewhere, a summary's here, arms one again.
    """
    observer = _timer_only_observer(tmp_path, _SystemSamples(wanted=1), 3600)
    try:
        observer.start_monitoring()
        threads = _RefusedThreads(monkeypatch, observer, {"timer": refusals}, error)

        # What the timer runs when it fires, run here instead of an hour later
        observer.collection_timer.function()

        assert threads.refused == ["timer"] * refusals
        retried = (
            "Could not start the timer of the next metrics collection, "
            f"trying once more: {named}"
        )
        ended = f"Timed metrics collection has ended: {named}"
        lines = _error_lines(tmp_path, "")
        assert len(lines) == refusals
        assert retried in lines[0]
        if refusals == 2:
            assert ended in lines[1]
            assert observer.collection_timer is None
            observer.publish_metrics_summary()
        assert observer.collection_timer.is_alive()
    finally:
        observer.close()


def test_a_test_whose_last_sample_arms_no_timer_is_still_counted(tmp_path, monkeypatch):
    """The refused timer costs the ending test nothing of its own."""
    observer = _timer_only_observer(tmp_path, _SystemSamples(wanted=1), 3600)
    try:
        observer.start_monitoring()
        observer.current_test_metrics = metrics_module.TestCaseMetrics(
            test_name="alpha", start_time=datetime.now()
        )
        _RefusedThreads(monkeypatch, observer, {"timer": 2})

        observer.on_test_completed(test_events.TestCompletedEvent("alpha"))

        assert [test.test_name for test in observer.completed_test_metrics] == ["alpha"]
        assert observer.current_test_metrics is None
        ended = _error_lines(tmp_path, "Timed metrics collection has ended")
        assert len(ended) == 1
    finally:
        observer.close()


@pytest.mark.parametrize("then", ["nothing", "a restart"])
def test_a_stop_while_a_timer_is_refused_leaves_none(tmp_path, monkeypatch, then):
    """A signal handler may stop monitoring on the thread that starts the timer.

    No ERROR is logged after the stop, since a later observer's file shares the
    logger, and the timer of a start that follows the stop stays.
    """
    observer = _timer_only_observer(tmp_path, _SystemSamples(wanted=1), 3600)
    start = threading.Thread.start
    refused = []

    def stop_and_refuse(thread):
        if thread is observer.collection_timer and not refused:
            refused.append(thread)
            observer.stop_monitoring()
            if then == "a restart":
                observer.start_monitoring()
            raise RuntimeError("can't start new thread")
        start(thread)

    try:
        observer.start_monitoring()
        timer = observer.collection_timer
        monkeypatch.setattr(threading.Thread, "start", stop_and_refuse)

        timer.function()

        assert len(refused) == 1
        assert _error_lines(tmp_path, "") == []
        if then == "a restart":
            assert observer.monitoring_active is True
            assert observer.collection_timer.is_alive()
        else:
            assert observer.monitoring_active is False
            assert observer.collection_timer is None
    finally:
        observer.close()


@pytest.mark.parametrize("timer", ["timer armed", "timer refused"])
@pytest.mark.parametrize(
    "refused", ["ResourceMonitor", "MetricsCollector", "MetricsObserverMonitor"]
)
def test_a_stop_while_a_sampler_is_refused_ends_the_start(
    tmp_path, monkeypatch, refused, timer
):
    """After it the start logs no ERROR and launches no other sampler."""
    observer = _observer_with_idle_samplers(
        tmp_path, monkeypatch, refused != "MetricsObserverMonitor"
    )
    launched = []
    lines_at_the_stop = []
    start = threading.Thread.start

    def stop_and_refuse(thread):
        if thread is observer.collection_timer and timer == "timer refused":
            raise RuntimeError("can't start new thread")
        if thread.name == refused:
            observer.stop_monitoring()
            lines_at_the_stop.append(_error_lines(tmp_path, ""))
            launched.clear()
            raise RuntimeError("can't start new thread")
        launched.append(thread.name)
        start(thread)

    monkeypatch.setattr(threading.Thread, "start", stop_and_refuse)
    try:
        observer.start_monitoring()

        assert observer.monitoring_active is False
        assert observer.collection_timer is None
        assert launched == []
        assert lines_at_the_stop == [_error_lines(tmp_path, "")]
    finally:
        observer.close()
        if observer.metrics_collector is not None:
            observer.metrics_collector.stop_collection_thread()


def test_a_log_line_that_fails_does_not_end_the_chain_of_timers(tmp_path, monkeypatch):
    """The next timer is armed even when the failure cannot be logged."""
    observer = _timer_only_observer(tmp_path, _SystemSamples(wanted=1), 3600)
    _fail_collection(observer, monkeypatch, ValueError("one bad record"), number=2)
    try:
        observer.start_monitoring()
        timer = observer.collection_timer
        with monkeypatch.context() as patched:
            patched.setattr(observer.logger, "error", _fail_with(OSError("no log")))
            with pytest.raises(OSError, match="no log"):
                timer.function()

        assert observer.collection_timer is not timer
        assert observer.collection_timer.is_alive()
    finally:
        observer.close()


def test_a_stop_drops_a_collection_timer_that_has_ended(tmp_path):
    """A timer whose thread is over does not stay on the stopped observer."""
    observer = _timer_only_observer(tmp_path, _CountingCollector(wanted=1), 3600)
    try:
        observer.start_monitoring()
        timer = observer.collection_timer
        timer.cancel()
        timer.join(5)
        assert not timer.is_alive()
    finally:
        observer.close()

    assert observer.collection_timer is None


@pytest.mark.parametrize("then", ["nothing", "a restart"])
@pytest.mark.parametrize("stuck_in", ["collector", "record", "failing record"])
def test_a_timer_collection_running_at_the_stop_records_nothing_more(
    tmp_path, monkeypatch, stuck_in, then
):
    """Released after the stop, the collection begins no record and logs nothing.

    It is stuck in its collector, before it records anything, or in the record
    of its first metric, which then returns or fails. Monitoring that has
    started again meanwhile changes nothing: the collection reads the stop of
    its own start, and leaves the new start's timer pending.
    """
    entered = threading.Event()
    release = threading.Event()
    test_thread = threading.current_thread()
    records = []

    def hold(where):
        if where in stuck_in and threading.current_thread() is not test_thread:
            entered.set()
            release.wait(10)

    class StuckSamples(_SystemSamples):
        """Samples whose collection on the timer's thread waits for the test."""

        def collect(self):
            """Take the sample, then wait."""
            sample = super().collect()
            hold("collector")
            return sample

    observer = _timer_only_observer(tmp_path, StuckSamples(wanted=1), 0.05)
    observer.current_test_metrics = metrics_module.TestCaseMetrics(
        test_name="stuck", start_time=datetime.now()
    )
    record_metric = observer.metrics_collector.record_metric

    def recording(name, value, **kwargs):
        if name.startswith("system.process_"):
            records.append((name, value))
            hold("record")
            if stuck_in == "failing record" and value == 2.0:
                raise RuntimeError("record-failed-late")
        record_metric(name=name, value=value, **kwargs)

    def recorded():
        return {
            "records begun": len(records),
            "aggregated": len(observer.aggregator.metrics_history),
            "snapshots": len(observer.current_test_metrics.snapshots),
        }

    monkeypatch.setattr(observer.metrics_collector, "record_metric", recording)
    try:
        observer.start_monitoring()
        assert entered.wait(5)
        timer = observer.collection_timer
        observer.stop_monitoring()
        if then == "a restart":
            observer.metric_collection_interval = 3600
            observer.start_monitoring()
        at_release = recorded()
        pending = observer.collection_timer
        assert (pending is None) == (then == "nothing")

        release.set()
        timer.join(5)

        assert not timer.is_alive()
        assert recorded() == at_release
        assert observer.collection_timer is pending
        assert pending is None or not pending.finished.is_set()
        log = _read(tmp_path / "metrics_observer.log")
        assert "record-failed-late" not in log
    finally:
        release.set()
        observer.close()


class _MetricsThatGrowTheHistory(dict):
    """A sample whose reading adds another one, as a timer's collection may."""

    def __init__(self, aggregator, sample):
        super().__init__(sample)
        self.aggregator = aggregator

    def get(self, key, default=None):
        """Append a sample to the history being read, then read this one."""
        self.aggregator.add_metrics({"system": {"process_cpu_percent": 9.0}})
        return super().get(key, default)


def test_a_trend_reads_the_history_as_it_was_when_the_read_began():
    """A sample added during the read neither stops it nor enters it."""
    aggregator = metrics_module.MetricsAggregator()
    for value in (1.0, 2.0):
        aggregator.add_metrics(
            _MetricsThatGrowTheHistory(
                aggregator, {"system": {"process_cpu_percent": value}}
            )
        )

    trend = aggregator.get_trend_analysis("system.process_cpu_percent")

    assert (trend["count"], trend["latest"]) == (2, 2.0)
    assert len(aggregator.metrics_history) == 4


def test_a_test_that_ends_during_a_sample_costs_it_no_test_counts(monkeypatch):
    """A test's first failure, recorded while the durations are read."""
    collector = metrics_module.TestMetricsCollector()
    collector.record_test("completed", 2.0)
    mean = metrics_module.mean

    def mean_while_a_test_fails(values):
        collector.record_test("failed", 1.0)
        return mean(values)

    monkeypatch.setattr(metrics_module, "mean", mean_while_a_test_fails)

    sample = collector.collect()

    assert sample["total_tests"] == 1
    assert sample["avg_durations"]["completed_avg_duration"] == 2.0
    assert collector.test_counts == {"completed": 1, "failed": 1}
