"""A test case's own metrics observer takes observers.metrics' values.

When no experiment-level metrics observer is registered, setup_observers
registers one for the test. It is built from observers.metrics, as the
experiment-level one is: publish_interval, collect_system_metrics,
publish_metrics and enable_real_time_monitoring are the configured values. The
package conftest resets the EventManager, the StorageObserver registry and the
observer factory after each test; the no_handler_left fixture removes the file
handlers the observers leave on process-wide loggers.
"""

import logging

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.observer_management import ObserverManagementMixin

TEST_NAME = "metrics_values"


class _TestCaseObservers(ObserverManagementMixin):
    """A test case's observer part, holding what setup reads."""

    def __init__(self, global_config, event_manager, test_experiment_dir):
        super().__init__()
        self.global_config = global_config
        self.event_manager = event_manager
        self.test_name = TEST_NAME
        self.test_experiment_dir = test_experiment_dir
        self.log_level = "INFO"
        # A bare Logger: logging.getLogger goes through LoggerFactory
        self.logger = logging.Logger("tests.metrics_observer_values")


def _observer_values(observer):
    """Return the four values the observer was built with."""
    return (
        observer.publish_interval,
        observer.collect_system_metrics,
        observer.publish_metrics,
        observer.enable_real_time_monitoring,
    )


@pytest.mark.parametrize(
    "configured",
    [(60, False, False, False), (30, True, True, True), (5, True, False, True)],
    ids=["all-changed", "defaults", "mixed"],
)
@pytest.mark.usefixtures("no_handler_left")
def test_the_tests_metrics_observer_takes_the_configured_values(tmp_path, configured):
    interval, system, publish, real_time = configured
    config = GlobalConfig()
    config.observers.logger = None
    config.observers.storage = None
    metrics = config.observers.metrics
    metrics.publish_interval = interval
    metrics.collect_system_metrics = system
    metrics.publish_metrics = publish
    metrics.enable_real_time_monitoring = real_time
    case = _TestCaseObservers(config, EventManager.get_instance(), tmp_path)

    try:
        case.setup_observers()

        registered = case.event_manager.get_registered_observer(
            f"test_metrics_{TEST_NAME}"
        )
        assert registered is not None
        assert _observer_values(registered[0]) == configured
    finally:
        registered = case.event_manager.get_registered_observer(
            f"test_metrics_{TEST_NAME}"
        )
        # The metrics observer's monitoring thread outlives teardown_observers
        if registered is not None:
            registered[0].stop_monitoring()
        case.teardown_observers()
