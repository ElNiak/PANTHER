"""Cleanup releases the experiment's observers from the process-wide event manager.

Two real ``with ExperimentManager(...)`` blocks run in one process, each with
its own ``MetricsCollector``, as ``panther run`` and the webapp run them. The
first block's ``cleanup`` unsubscribes the factory's named observers and
releases the experiment scope, so in the second block the registry and the
subscribed observers are the second experiment's own: its state observer is
registered and receives events, one ExperimentObserver is subscribed, its
storage observer writes in its own experiment directory, and its metrics
observer is the one cleanup stops, so no ResourceMonitor thread outlives either
block.
"""

import threading
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from panther.config.core.models.global_config import GlobalConfig
from panther.core.experiment_manager import ExperimentManager
from panther.core.metrics.metrics_collector import MetricsCollector
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.observer.workflow.workflow_tracker import WorkflowState

EXPERIMENT_IDS = (
    "experiment_state_observer",
    "experiment_logger",
    "experiment_metrics",
    "experiment_storage",
)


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
    """Return a config whose outputs go under tmp_path, with metrics on."""
    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "outputs")
    config.observers.metrics.enabled = True
    return config


def _collector(tmp_path, name):
    return MetricsCollector(
        experiment_name=name,
        output_dir=tmp_path / f"metrics-{name}",
        collection_interval=3600,
    )


def _registered(event_manager):
    """Return each experiment-scope id's registered observer."""
    found = {}
    for observer_id in EXPERIMENT_IDS:
        entry = event_manager.get_registered_observer(observer_id)
        found[observer_id] = entry[0] if entry else None
    return found


def _subscribed_experiment_observers(event_manager):
    return [
        observer
        for _, observer in event_manager.global_observers
        if isinstance(observer, ExperimentObserver)
    ]


def _resource_monitors_alive():
    return [
        thread
        for thread in threading.enumerate()
        if thread.name == "ResourceMonitor" and thread.is_alive()
    ]


def test_a_second_experiment_holds_only_its_own_observers(tmp_path, mock_docker_client):
    """After the first block exits, the second registers and stops its own."""
    EventManager.reset_instance()
    with _mock_docker(mock_docker_client):
        first_collector = _collector(tmp_path, "first")
        with ExperimentManager(
            global_config=_config(tmp_path),
            experiment_name="first",
            metrics_collector=first_collector,
        ) as first:
            event_manager = first.event_manager
            first_registered = _registered(event_manager)
            first_experiment_observer = event_manager.get_observer_by_type(
                ExperimentObserver
            )
        assert first_registered["experiment_state_observer"] is first.state_observer
        assert first_experiment_observer is not None
        assert _resource_monitors_alive() == []

        second_collector = _collector(tmp_path, "second")
        with ExperimentManager(
            global_config=_config(tmp_path),
            experiment_name="second",
            metrics_collector=second_collector,
        ) as second:
            assert second.event_manager is event_manager
            assert event_manager.get_scoped_observer_count("experiment") == {
                "experiment": 4
            }
            second_registered = _registered(event_manager)
            for observer_id in EXPERIMENT_IDS:
                assert second_registered[observer_id] is not None, observer_id
                assert (
                    second_registered[observer_id] is not first_registered[observer_id]
                ), observer_id
            assert (
                second_registered["experiment_state_observer"] is second.state_observer
            )
            assert (
                second_registered["experiment_metrics"].metrics_collector
                is second_collector
            )
            assert (
                second_registered["experiment_storage"].storage_path
                == second.experiment_dir
            )
            subscribed = _subscribed_experiment_observers(event_manager)
            assert len(subscribed) == 1
            assert subscribed[0] is not first_experiment_observer
            assert event_manager.has_observer("experiment_state_observer")

            # The second's state observer is subscribed: its tracker sees the event
            second.experiment_emitter.emit_initialized(config={"experiment": "second"})
            assert (
                second.workflow_tracker.get_workflow_state("global")
                == WorkflowState.CREATED
            )

        assert _resource_monitors_alive() == []
        assert not event_manager.has_observer("experiment_metrics")
        assert not event_manager.has_observer("experiment_storage")
        assert _subscribed_experiment_observers(event_manager) == []
