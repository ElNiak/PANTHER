"""While run_tests' progress bar runs, INFO lines stay off the console.

With ``progress.enable_progress_bar`` and ``progress.redirect_logging`` both true,
``ExperimentManager.run_tests`` runs its test loop inside
``LoggerFactory.quiet_console(WARNING)``: console handlers, including those of a
logger made inside the loop, show WARNING and above only, file handlers keep
every record, and each console handler gets its level back when the loop ends,
also when it ends by a raise. With ``redirect_logging`` false, or with no bar,
the console is left alone.
"""

import logging
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from panther.core.experiment_manager import ExperimentManager
from panther.core.utils.logger_factory import LoggerFactory

# A feature no logger name maps to, so only this file's loggers read its level
FEATURE = "progress_bar_quiet_console_check"


@pytest.fixture
def make_logger(tmp_path):
    """Make factory loggers whose console shows INFO and that also log to a file."""
    # get_logger initializes the factory when an earlier test left it reset
    made = [LoggerFactory.get_logger(f"qcheck.setup.{uuid.uuid4().hex}")]
    LoggerFactory.update_all_feature_levels({FEATURE: "INFO"})

    def make(role):
        logger = LoggerFactory.get_feature_logger(
            f"qcheck.{role}.{uuid.uuid4().hex}", FEATURE
        )
        log_file = tmp_path / f"{role}.log"
        file_handler = logging.FileHandler(log_file)
        file_handler.setLevel(logging.DEBUG)
        logger.addHandler(file_handler)
        made.append(logger)
        return logger, log_file

    yield make

    for logger in made:
        for handler in list(logger.handlers):
            handler.close()
            logger.removeHandler(handler)


def console_levels(logger):
    """Return the levels of a logger's stream handlers that are not file handlers."""
    return [
        handler.level
        for handler in logger.handlers
        if isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, logging.FileHandler)
    ]


class LoggingCase:
    """A test case logging through a logger made before the loop and one made in it."""

    def __init__(self, tmp_path, before, make_logger, raises=None):
        self.test_config = SimpleNamespace(name="quiet-console-case")
        self.test_experiment_dir = tmp_path
        self.before = before
        self.make_logger = make_logger
        self.raises = raises
        self.inside = None
        self.inside_file = None

    def run(self):
        # get_logger re-levels an existing logger's console handlers: still quiet
        LoggerFactory.get_feature_logger(self.before.name, FEATURE)
        self.before.info("INFO-BEFORE-LOGGER")
        self.before.warning("WARN-BEFORE-LOGGER")
        self.inside, self.inside_file = self.make_logger("inside")
        self.inside.info("INFO-INSIDE-LOGGER")
        self.inside.warning("WARN-INSIDE-LOGGER")
        if self.raises is not None:
            raise self.raises
        return True


def manager_for(test_case, enable_progress_bar=True, redirect_logging=True):
    """Build an ExperimentManager with inert collaborators around run_tests."""
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.dry_run = False
    manager.experiment_name = "quiet-console-experiment"
    manager.experiment_dir = test_case.test_experiment_dir
    manager.test_cases = [test_case]
    manager.logger = MagicMock()
    manager.metrics_collector = None
    manager.experiment_emitter = MagicMock()
    manager.event_manager = MagicMock()
    manager.emitter_registry = MagicMock()
    manager.fast_fail_handler = MagicMock()
    manager._save_test_configuration = MagicMock()
    manager.global_config = SimpleNamespace(
        progress=SimpleNamespace(
            enable_progress_bar=enable_progress_bar,
            redirect_logging=redirect_logging,
            show_test_status=False,
            use_emojis=False,
        )
    )
    return manager


def test_info_stays_off_the_console_under_the_bar(tmp_path, make_logger, capsys):
    before, before_file = make_logger("before")
    case = LoggingCase(tmp_path, before, make_logger)

    assert manager_for(case).run_tests() is True
    before.info("INFO-AFTER-RETURN")

    console = capsys.readouterr().out
    assert "INFO-BEFORE-LOGGER" not in console
    assert "INFO-INSIDE-LOGGER" not in console
    assert "WARN-BEFORE-LOGGER" in console
    assert "WARN-INSIDE-LOGGER" in console
    assert "INFO-AFTER-RETURN" in console
    before_log = before_file.read_text()
    inside_log = case.inside_file.read_text()
    for marker in ("INFO-BEFORE-LOGGER", "WARN-BEFORE-LOGGER", "INFO-AFTER-RETURN"):
        assert marker in before_log
    for marker in ("INFO-INSIDE-LOGGER", "WARN-INSIDE-LOGGER"):
        assert marker in inside_log
    assert console_levels(before) == [logging.INFO]
    assert console_levels(case.inside) == [logging.INFO]


def test_console_levels_come_back_after_a_raise(tmp_path, make_logger, capsys):
    root_levels = [handler.level for handler in logging.getLogger().handlers]
    before, _ = make_logger("before")
    case = LoggingCase(tmp_path, before, make_logger, raises=KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        manager_for(case).run_tests()
    before.info("INFO-AFTER-RAISE")

    console = capsys.readouterr().out
    assert "INFO-INSIDE-LOGGER" not in console
    assert "INFO-AFTER-RAISE" in console
    assert console_levels(before) == [logging.INFO]
    assert console_levels(case.inside) == [logging.INFO]
    assert [handler.level for handler in logging.getLogger().handlers] == root_levels


def test_a_test_case_loggers_own_stderr_handler_is_quieted_too(
    tmp_path, make_logger, capsys
):
    # As a test case's logging setup does: the factory's handlers swapped for a
    # plain stderr StreamHandler
    test_case_logger, _ = make_logger("test_case_style")
    for handler in list(test_case_logger.handlers):
        if not isinstance(handler, logging.FileHandler):
            test_case_logger.removeHandler(handler)
    stderr_handler = logging.StreamHandler()
    stderr_handler.setLevel(logging.INFO)
    test_case_logger.addHandler(stderr_handler)
    case = LoggingCase(tmp_path, test_case_logger, make_logger)

    assert manager_for(case).run_tests() is True

    stderr = capsys.readouterr().err
    assert "INFO-BEFORE-LOGGER" not in stderr
    assert "WARN-BEFORE-LOGGER" in stderr
    assert stderr_handler.level == logging.INFO


@pytest.mark.parametrize(
    ("enable_progress_bar", "redirect_logging"),
    [(True, False), (False, True)],
    ids=["redirect_logging-false", "no-bar"],
)
def test_the_console_is_left_alone_without_bar_and_redirect(
    tmp_path, make_logger, capsys, enable_progress_bar, redirect_logging
):
    before, _ = make_logger("before")
    case = LoggingCase(tmp_path, before, make_logger)

    manager = manager_for(case, enable_progress_bar, redirect_logging)
    assert manager.run_tests() is True

    console = capsys.readouterr().out
    assert "INFO-BEFORE-LOGGER" in console
    assert "INFO-INSIDE-LOGGER" in console
    assert "WARN-INSIDE-LOGGER" in console
