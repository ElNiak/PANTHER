"""ExperimentManager.cleanup runs its steps as one fast-fail batch.

The real ``cleanup`` runs on a manager made with ``__new__`` that holds only
what cleanup reads: a recording logger, a real ``FastFailHandler`` on it, a
real ``MetricsCollector``, a real ``GlobalConfig`` and the real
``EventManager``. A failing step goes through the fast-fail handler and the
later steps still run. The experiment's metrics observer is stopped before the
export, so the resource monitor's final snapshot reaches ``metrics.json``.
"""

import json
import logging
import time
from collections import namedtuple
from unittest.mock import MagicMock, Mock, patch

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder import DockerBuilder
from panther.core.exceptions.fast_fail import ErrorCategory, FastFailHandler
from panther.core.experiment_manager import ExperimentManager
from panther.core.metrics.metrics_collector import MetricsCollector
from panther.core.observer.factory import create_metrics, get_observer_factory
from panther.core.observer.impl.metrics_observer import MetricsObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils.log_statistics_display import display_manager

VirtualMemory = namedtuple("svmem", ["total", "available", "percent", "used", "free"])
DiskIO = namedtuple("sdiskio", ["read_bytes", "write_bytes"])
NetIO = namedtuple("snetio", ["bytes_sent", "bytes_recv"])


class _Recorder(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.rows = []

    def emit(self, record):
        self.rows.append((record.levelname, record.getMessage()))


@pytest.fixture
def mock_psutil():
    """Patch the resource monitor's psutil, as the resource monitor tests do."""
    with patch("panther.core.metrics.resource_monitor.psutil") as mock_ps:
        mock_ps.cpu_percent.return_value = 25.0
        mock_ps.cpu_count.return_value = 4
        mock_ps.virtual_memory.return_value = VirtualMemory(
            total=8 * 1024**3,
            available=4 * 1024**3,
            percent=50.0,
            used=4 * 1024**3,
            free=4 * 1024**3,
        )
        mock_ps.disk_io_counters.return_value = DiskIO(
            read_bytes=200 * 1024**2, write_bytes=100 * 1024**2
        )
        mock_ps.net_io_counters.return_value = NetIO(
            bytes_sent=50 * 1024**2, bytes_recv=150 * 1024**2
        )
        mock_ps.pids.return_value = list(range(100))
        mock_ps.getloadavg.return_value = (1.0, 0.5, 0.25)
        mock_ps.process_iter.return_value = []
        mock_ps.NoSuchProcess = type("NoSuchProcess", (Exception,), {})
        mock_ps.AccessDenied = type("AccessDenied", (Exception,), {})
        mock_ps.Process.return_value = MagicMock()
        yield mock_ps


@pytest.fixture
def no_docker():
    """Keep the Docker cleanup step away from any real daemon."""
    with patch.object(
        DockerBuilder, "get_instance", side_effect=RuntimeError("no Docker here")
    ):
        yield


@pytest.fixture
def recorder():
    """Return a recording handler on a dedicated logger."""
    rec = _Recorder()
    logger = logging.getLogger("test_experiment_cleanup_steps")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(rec)
    yield rec
    logger.removeHandler(rec)


def _manager(tmp_path, recorder, collector, event_manager):
    """Make a manager holding only what cleanup reads."""
    logger = logging.getLogger("test_experiment_cleanup_steps")
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.logger = logger
    manager.fast_fail_handler = FastFailHandler(enabled=True, logger=logger)
    manager.metrics_collector = collector
    manager.experiment_name = "cleanup_steps"
    manager.experiment_dir = tmp_path / "experiment"
    manager.experiment_dir.mkdir(parents=True, exist_ok=True)
    manager.global_config = GlobalConfig()
    manager.event_manager = event_manager
    manager.log_level = logging.INFO
    return manager


def _cpu_samples(collector):
    """Return the resource monitor's cpu_percent samples the collector holds."""
    return [
        m
        for m in collector.metrics
        if m.name == "cpu_percent" and m.component == "resource_monitor"
    ]


def test_final_resource_snapshot_reaches_the_exported_metrics(
    tmp_path, recorder, mock_psutil, no_docker
):
    """The experiment's metrics observer stops before the export."""
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    collector = MetricsCollector(
        experiment_name="cleanup_steps",
        output_dir=tmp_path / "collector",
        collection_interval=3600,
    )
    # As the experiment builds it: the factory first gets the global config
    global_config = GlobalConfig()
    get_observer_factory(global_config)
    observer = create_metrics(
        name="experiment_metrics",
        global_config=global_config,
        auto_register=False,
        output_dir=str(tmp_path / "logs"),
        metrics_collector=collector,
        enable_real_time_monitoring=True,
        resource_collection_interval=3600,
        publish_interval=3600,
    )
    event_manager.register_observer_once(
        observer=observer,
        observer_id="experiment_metrics",
        scope="experiment",
        event_types=None,
        priority=0,
    )
    try:
        deadline = time.monotonic() + 10
        while not _cpu_samples(collector) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(_cpu_samples(collector)) == 1
        manager = _manager(tmp_path, recorder, collector, event_manager)

        manager.cleanup()

        exported = json.loads(
            (manager.experiment_dir / "metrics" / "metrics.json").read_text(
                encoding="utf-8"
            )
        )
        exported_cpu = [
            m
            for m in exported["raw_metrics"]["resource_metrics"]
            if m["name"] == "cpu_percent" and m["component"] == "resource_monitor"
        ]
        assert len(exported_cpu) == 2, exported_cpu
        # The final snapshot carries no phase: monitoring started without one
        assert _cpu_samples(collector)[-1].phase is None
        assert observer.monitoring_active is False
        assert not observer.resource_monitor.monitor_thread.is_alive()
        assert manager.fast_fail_handler.error_count == 0
    finally:
        observer.stop_monitoring()


def test_a_failing_step_goes_through_fast_fail_and_later_steps_run(
    tmp_path, recorder, no_docker
):
    """One failing step is logged in fast-fail's format; the export still runs."""
    EventManager.reset_instance()
    collector = MetricsCollector(
        experiment_name="cleanup_steps",
        output_dir=tmp_path / "collector",
        collection_interval=3600,
    )
    manager = _manager(tmp_path, recorder, collector, EventManager.get_instance())
    manager.workflow_tracker = Mock(
        clear_workflow_state=Mock(side_effect=RuntimeError("tracker is gone"))
    )

    manager.cleanup()

    handler = manager.fast_fail_handler
    assert handler.error_count == 1
    assert len(handler.error_history) == 1
    recorded = handler.error_history[0][1]
    assert str(recorded) == "tracker is gone"
    assert recorded.category == ErrorCategory.COMMAND_EXECUTION
    assert recorded.context["operation"] == "clear workflow state"
    assert recorded.context["component"] == "ExperimentManager"
    warnings = [msg for level, msg in recorder.rows if level == "WARNING"]
    assert warnings == [
        "[COMMAND_EXECUTION] MEDIUM: tracker is gone (operation=clear workflow "
        "state, component=ExperimentManager, additional_context={})"
    ]
    assert (manager.experiment_dir / "metrics" / "metrics.json").is_file()


def test_five_failing_steps_log_a_cascade_and_every_step_still_runs(
    tmp_path, recorder, no_docker, monkeypatch
):
    """The fifth command-execution error in one window is a cascade; nothing raises."""
    boom = RuntimeError("step failed")

    def find_by_type(observer_type):
        # Finding the metrics observer fails; the event manager holds no other
        if observer_type is MetricsObserver:
            raise boom
        return None

    manager = _manager(
        tmp_path,
        recorder,
        Mock(finalize=Mock(side_effect=boom)),
        Mock(
            unregister_observer=Mock(side_effect=boom),
            get_observer_by_type=Mock(side_effect=find_by_type),
            get_registered_observer=Mock(return_value=None),
        ),
    )
    # Cleanup stops the displays of the process-wide display manager; this
    # test's only display fails to stop. monkeypatch puts the manager's own
    # displays back afterwards.
    failing_display = Mock(running=True, stop_display=Mock(side_effect=boom))
    monkeypatch.setattr(display_manager, "displays", {"experiment": failing_display})
    manager.state_observer = object()
    manager.workflow_tracker = Mock(clear_workflow_state=Mock(side_effect=boom))
    empty = manager.experiment_dir / "left_empty"
    empty.mkdir()

    manager.cleanup()

    handler = manager.fast_fail_handler
    # The stop step's failure is the injected display's, not another error
    failing_display.stop_display.assert_called_once_with()
    assert handler.error_count == 5
    assert [e.context.get("operation") for _, e in handler.error_history] == [
        "stop log statistics display",
        "unregister state observer",
        "clear workflow state",
        "stop metrics monitoring",
        "export metrics",
    ]
    levels = [level for level, msg in recorder.rows if level != "DEBUG"]
    assert levels.count("WARNING") == 4
    criticals = [msg for level, msg in recorder.rows if level == "CRITICAL"]
    assert len(criticals) == 1
    assert criticals[0].startswith("ERROR CASCADE DETECTED: [CASCADE] HIGH:")
    errors = [msg for level, msg in recorder.rows if level == "ERROR"]
    assert len(errors) == 1 and errors[0].startswith("[CASCADE] HIGH:")
    # The cascade error is HIGH, so it is not kept as the critical error
    assert handler.critical_error is None
    # The steps after the cascade still ran
    assert not empty.exists()
