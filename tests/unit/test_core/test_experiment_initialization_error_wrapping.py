"""initialize_experiments wraps a failure in ExperimentInitializationError once.

The broad handler logs through ``log_and_reraise``: any other error comes out
as one ``ExperimentInitializationError`` caused by it, and an
``ExperimentInitializationError`` raised inside (as ``_save_configuration``
raises when it cannot write the config file) comes out as it is, not wrapped a
second time. Both keep the ``finished_early`` event.
"""

import logging
from unittest.mock import Mock

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.exceptions.experiment_exceptions import ExperimentInitializationError
from panther.core.experiment_manager import ExperimentManager


class _Recorder(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.rows = []

    def emit(self, record):
        self.rows.append((record.levelname, record.getMessage()))


@pytest.fixture
def recorder():
    """Return a recording handler on a dedicated logger."""
    rec = _Recorder()
    logger = logging.getLogger("test_experiment_initialization_error_wrapping")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(rec)
    yield rec
    logger.removeHandler(rec)


def _manager(experiment_dir):
    """Make a manager holding only what initialize_experiments reads first."""
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.logger = logging.getLogger("test_experiment_initialization_error_wrapping")
    manager.experiment_name = "wrapping_case"
    manager.experiment_dir = experiment_dir
    manager.global_config = GlobalConfig()
    manager.experiment_emitter = Mock()
    return manager


def test_a_save_failure_is_raised_once_not_wrapped_twice(tmp_path, recorder):
    """_save_configuration's own error reaches the caller unchanged."""
    manager = _manager(tmp_path / "missing_dir")

    with pytest.raises(ExperimentInitializationError) as raised:
        manager.initialize_experiments({"tests": []})

    error = raised.value
    assert str(error).startswith("Failed to save experiment config to ")
    assert not isinstance(error.__cause__, ExperimentInitializationError)
    assert isinstance(error.__cause__, OSError)
    manager.experiment_emitter.emit_finished_early.assert_called_once()
    details = manager.experiment_emitter.emit_finished_early.call_args.kwargs["details"]
    assert details["error_type"] == "ExperimentInitializationError"
    errors = [msg for level, msg in recorder.rows if level == "ERROR"]
    assert errors == [
        "Failed to initialize experiment: ExperimentInitializationError: " + str(error)
    ]


def test_any_other_error_is_wrapped_once(tmp_path, recorder):
    """A plain error becomes one ExperimentInitializationError caused by it."""
    manager = _manager(tmp_path)
    manager.global_config = Mock(
        model_dump=Mock(side_effect=RuntimeError("config cannot be dumped"))
    )

    with pytest.raises(ExperimentInitializationError) as raised:
        manager.initialize_experiments({"tests": []})

    error = raised.value
    assert str(error) == "Failed to initialize experiment: config cannot be dumped"
    assert isinstance(error.__cause__, RuntimeError)
    manager.experiment_emitter.emit_finished_early.assert_called_once()
    details = manager.experiment_emitter.emit_finished_early.call_args.kwargs["details"]
    assert details["error_type"] == "RuntimeError"
    errors = [msg for level, msg in recorder.rows if level == "ERROR"]
    assert errors == [
        "Failed to initialize experiment: RuntimeError: config cannot be dumped"
    ]
