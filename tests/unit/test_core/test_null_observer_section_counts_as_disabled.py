"""A null observers.logger, metrics or storage counts as disabled in a test case.

The experiment level already treats a null observer section as disabled
(ObserversConfig.get_enabled_observers). A test case's setup_observers does the
same: it registers no observer for that section, instead of failing on the
section's ``enabled``, and still registers the observer of each section that
is enabled beside it. The package conftest resets the EventManager, the
StorageObserver registry and the observer factory after each test; the test
itself removes the file handlers its observers leave on process-wide loggers.
"""

import logging
from pathlib import Path

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.observer_management import ObserverManagementMixin

# In the order setup_observers sets them up
SECTIONS = ("logger", "metrics", "storage")


def _writes_under(handler: logging.Handler, root: Path) -> bool:
    """Tell whether a handler writes a file under root."""
    path = getattr(handler, "filepath", None) or getattr(handler, "baseFilename", None)
    return path is not None and Path(path).resolve().is_relative_to(root.resolve())


def _remove_handlers_under(logger: logging.Logger, root: Path) -> None:
    """Remove and close the logger's handlers that write a file under root."""
    for handler in list(logger.handlers):
        if _writes_under(handler, root):
            logger.removeHandler(handler)
            handler.close()


def _handlers_under(root: Path) -> list:
    """Return the name of each logger's handler that writes a file under root."""
    loggers = [logging.getLogger()] + [
        logger
        for logger in logging.root.manager.loggerDict.values()
        if isinstance(logger, logging.Logger)
    ]
    return [
        (logger.name, type(handler).__name__)
        for logger in loggers
        for handler in logger.handlers
        if _writes_under(handler, root)
    ]


class _TestCaseObservers(ObserverManagementMixin):
    """A test case's observer part, holding what setup reads."""

    def __init__(self, global_config, event_manager, test_name, test_experiment_dir):
        super().__init__()
        self.global_config = global_config
        self.event_manager = event_manager
        self.test_name = test_name
        self.test_experiment_dir = test_experiment_dir
        self.log_level = "INFO"
        # A bare Logger: logging.getLogger goes through LoggerFactory
        self.logger = logging.Logger(f"tests.null_observer_section.{test_name}")


@pytest.mark.parametrize("section", SECTIONS)
def test_a_null_section_registers_no_observer_and_the_others_still_do(
    tmp_path, section
):
    config = GlobalConfig()
    setattr(config.observers, section, None)
    test_name = f"null_{section}"
    case = _TestCaseObservers(config, EventManager.get_instance(), test_name, tmp_path)

    try:
        case.setup_observers()

        assert case.registered_observers == [
            f"test_{other}_{test_name}" for other in SECTIONS if other != section
        ]
        assert (
            case.event_manager.get_registered_observer(f"test_{section}_{test_name}")
            is None
        )
    finally:
        kept = [
            registered[0]
            for registered in (
                case.event_manager.get_registered_observer(f"test_{other}_{test_name}")
                for other in ("metrics", "storage")
            )
            if registered is not None
        ]
        # teardown_observers closes the metrics observer, which stops its
        # monitoring; stopping it here first keeps its thread from outliving a
        # teardown that fails
        metrics = case.event_manager.get_registered_observer(
            f"test_metrics_{test_name}"
        )
        if metrics is not None:
            metrics[0].stop_monitoring()
        case.teardown_observers()
        # The storage observer's file handler outlives teardown_observers on a
        # process-wide logger; the metrics observer's close has removed its own
        for observer in kept:
            _remove_handlers_under(observer.logger, tmp_path)

    assert _handlers_under(tmp_path) == []
