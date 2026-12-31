"""A handler the logger factory sets later reaches the loggers it already made.

``LoggerFactory`` gives each logger it makes a console handler, a file handler on
the experiment's log file and, while statistics are on, the statistics handler.
When the log file or the statistics change later, the factory moves the file and
statistics handlers of the root logger and of every logger it made that still
holds one of its handlers; console handlers keep theirs. A log file that cannot
be opened leaves every logger, and the factory's configuration, on the previous
file; while the move runs, each logger opens its new file before it closes the
old one. An experiment's cleanup closes its event logger observers and then
releases its own log file, also when a cleanup step is interrupted, and an
experiment that fails while it is built releases its log file too, and raises
its own error when that release fails. Between two
experiments no logger the factory made writes to either experiment's log, and
one experiment's cleanup leaves a later experiment's log in place.

No configuration turns statistics on today (``LoggingConfig`` has no
``statistics`` field), so the statistics test gives a manager a stand-in section
holding the fields ``_setup_log_statistics`` reads.
"""

import errno
import logging
import os
import signal
import sys
import types
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import panther
from panther.config.core.models.global_config import GlobalConfig
from panther.core.exceptions.fast_fail import FastFailHandler
from panther.core.experiment_manager import ExperimentManager
from panther.core.observer.impl.logger_observer import LoggerObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils.log_statistics_display import display_manager
from panther.core.utils.logger_factory import LoggerFactory

pytestmark = pytest.mark.usefixtures("no_metrics_observer_left_monitoring")


def _every_logger():
    """Return the root logger and every logger in the logger table."""
    return [logging.root] + [
        logger
        for logger in list(logging.Logger.manager.loggerDict.values())
        if isinstance(logger, logging.Logger)
    ]


def _file_handlers_on(path):
    """Return each file handler, on any logger, that writes to ``path``.

    A closed handler counts: it opens its file again on its next record.

    Args:
        path: The log file.

    Returns:
        A list of (logger name, handler) pairs.
    """
    target = str(Path(path).resolve())
    return [
        (logger.name, handler)
        for logger in _every_logger()
        for handler in logger.handlers
        if isinstance(handler, logging.FileHandler)
        and str(Path(handler.baseFilename).resolve()) == target
    ]


def _open_file_handlers_on(path):
    """Return each open file handler, on any logger, that writes to ``path``.

    Args:
        path: The log file.

    Returns:
        A list of (logger name, handler) pairs.
    """
    return [
        (name, handler)
        for name, handler in _file_handlers_on(path)
        if handler.stream is not None
    ]


def _forget(*loggers):
    """Remove and close the handlers of the test's own loggers.

    A logger left with none of the factory's handlers gets none from a later
    move of the log file in the same worker. The statistics handler every
    logger shares is removed but not closed: closing it would stop the
    statistics of every other logger.
    """
    for logger in loggers:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            if not getattr(handler, "_panther_shared", False):
                handler.close()


@pytest.fixture
def restored_factory_config(monkeypatch):
    """Put the factory's stored configuration back as it was before the test."""
    monkeypatch.setattr(LoggerFactory, "_config", dict(LoggerFactory._config))


@pytest.fixture
def released_log_file(tmp_path, restored_factory_config):
    """Yield a log file path, and release it from the factory after the test."""
    log_file = tmp_path / "experiment.log"
    yield log_file
    LoggerFactory.release_output_file(log_file)


@pytest.fixture
def closed_file_handlers(tmp_path):
    """Remove and close, after the test, every file handler under ``tmp_path``."""
    yield
    test_dir = tmp_path.resolve()
    for logger in _every_logger():
        for handler in list(logger.handlers):
            if isinstance(handler, logging.FileHandler) and Path(
                handler.baseFilename
            ).resolve().is_relative_to(test_dir):
                logger.removeHandler(handler)
                handler.close()


@pytest.fixture
def mocked_docker(mock_docker_client):
    """Keep every Docker call of the experiment on a mock client."""
    errors = MagicMock()
    for name in ("DockerException", "ImageNotFound", "NotFound", "APIError"):
        setattr(errors, name, type(name, (Exception,), {}))
    with patch("panther.core.docker_builder.docker_builder.docker") as docker_mod:
        docker_mod.from_env.return_value = mock_docker_client
        docker_mod.errors = errors
        yield


@pytest.fixture
def clean_displays(monkeypatch):
    """Give the test an empty display manager, and put everything back after it.

    A display installs SIGINT and SIGTERM handlers when it starts, and
    turning statistics on gives the root logger and every logger the factory
    made the statistics handler: both are undone.
    """
    monkeypatch.setattr(display_manager, "displays", {})
    monkeypatch.setattr(display_manager, "default_display", None)
    saved_signals = {
        signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)
    }
    yield
    for display in list(display_manager.displays.values()):
        display.stop_display()
    for signum, handler in saved_signals.items():
        signal.signal(signum, handler)
    LoggerFactory.disable_statistics()


def _experiment_config(tmp_path):
    """Return a default config whose outputs go under ``tmp_path``."""
    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "outputs")
    return config


def _statistics_section():
    """Return a stand-in ``logging.statistics`` section with a real-time display."""
    return SimpleNamespace(
        enabled=True,
        buffer_size=100,
        track_performance=False,
        handler_type="standard",
        handler_buffer_size=10,
        flush_interval=1.0,
        real_time_display=True,
        collection_interval=3600,
        generate_reports=False,
        export_formats=[],
    )


def _statistics_manager(tmp_path, logger):
    """Make a manager holding what ``_setup_log_statistics`` reads."""
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.logger = logger
    manager.fast_fail_handler = FastFailHandler(enabled=True, logger=logger)
    manager.experiment_name = "statistics"
    manager.experiment_dir = tmp_path / "statistics"
    manager.experiment_dir.mkdir(parents=True, exist_ok=True)
    manager.global_config = SimpleNamespace(
        logging=SimpleNamespace(statistics=_statistics_section()),
    )
    manager.log_statistics_display = None
    return manager


def _total_messages(collector):
    """Return how many records the statistics collector has counted."""
    return collector.get_real_time_stats()["session_info"]["total_messages"]


def test_a_logger_made_before_the_log_file_is_set_writes_into_it(released_log_file):
    """Setting the log file later gives an existing logger and the root a handler."""
    early = LoggerFactory.get_logger(f"made_before_the_file_{uuid.uuid4().hex}")
    log_file = released_log_file
    try:
        LoggerFactory.initialize(
            {
                "enable_colors": True,
                "debug_file_logging": True,
                "output_file": str(log_file),
            }
        )
        early.info("written after the log file was set")

        assert "written after the log file was set" in log_file.read_text()
        holders = [name for name, _ in _open_file_handlers_on(log_file)]
        assert early.name in holders
        assert "root" in holders
    finally:
        _forget(early)


def test_a_log_file_that_cannot_be_opened_leaves_every_logger_on_the_previous_one(
    tmp_path, restored_factory_config
):
    """A failed move keeps the previous file; the same call moves all once it opens.

    The configuration still names the previous file after the failure: a
    logger made then writes to it, and the same settings, called again once the
    directory exists, move every logger to the new file.
    """
    previous = tmp_path / "previous" / "experiment.log"
    previous.parent.mkdir()
    missing = tmp_path / "missing" / "experiment.log"
    settings = {"enable_colors": True, "output_file": str(missing)}
    LoggerFactory.initialize({"enable_colors": True, "output_file": str(previous)})
    early = LoggerFactory.get_logger(f"made_before_the_failure_{uuid.uuid4().hex}")
    made_after = None
    try:
        with pytest.raises(FileNotFoundError):
            LoggerFactory.initialize(settings)

        holders = [name for name, _ in _open_file_handlers_on(previous)]
        assert "root" in holders
        assert early.name in holders
        assert _file_handlers_on(missing) == []
        made_after = LoggerFactory.get_logger(
            f"made_after_the_failure_{uuid.uuid4().hex}"
        )
        assert made_after.name in [name for name, _ in _open_file_handlers_on(previous)]

        missing.parent.mkdir()
        LoggerFactory.initialize(settings)
        early.info("written once the new file opened")

        assert _file_handlers_on(previous) == []
        holders = [name for name, _ in _open_file_handlers_on(missing)]
        assert "root" in holders
        assert early.name in holders
        assert made_after.name in holders
        assert "written once the new file opened" in missing.read_text()
    finally:
        LoggerFactory.release_output_file(missing)
        LoggerFactory.release_output_file(previous)
        _forget(*[logger for logger in (early, made_after) if logger])


@pytest.mark.parametrize("failing_open", [1, 2])
def test_a_logger_keeps_its_old_file_open_until_its_new_file_opens(
    tmp_path, restored_factory_config, monkeypatch, failing_open
):
    """At a failed open of the new file, no logger has lost its log file.

    The n-th open of the new file fails. At that moment, before initialize
    puts the previous configuration back, every logger that wrote to the
    previous file still holds an open file handler on the previous or the new
    file: the move opens a logger's new file before it closes the old one.
    """
    previous = tmp_path / "previous.log"
    new = tmp_path / "new.log"
    LoggerFactory.initialize({"enable_colors": True, "output_file": str(previous)})
    made = [
        LoggerFactory.get_logger(f"keeps_its_old_file_{n}_{uuid.uuid4().hex}")
        for n in range(3)
    ]
    writers = {name for name, _ in _open_file_handlers_on(previous)}
    opens = []
    without_a_file = []
    real_open = logging.FileHandler._open

    def open_or_refuse(handler):
        if handler.baseFilename == os.path.abspath(new):
            opens.append(handler)
            if len(opens) == failing_open:
                holding = {
                    name
                    for name, _ in _open_file_handlers_on(previous)
                    + _open_file_handlers_on(new)
                }
                without_a_file.extend(sorted(writers - holding))
                raise PermissionError(errno.EACCES, "refused by the test", str(new))
        return real_open(handler)

    try:
        with monkeypatch.context() as patched:
            patched.setattr(logging.FileHandler, "_open", open_or_refuse)
            with pytest.raises(PermissionError):
                LoggerFactory.initialize(
                    {"enable_colors": True, "output_file": str(new)}
                )

        assert len(opens) == failing_open
        assert {logger.name for logger in made} <= writers
        assert without_a_file == []
    finally:
        LoggerFactory.release_output_file(new)
        LoggerFactory.release_output_file(previous)
        _forget(*made)


@pytest.mark.parametrize("debug_file_logging", [True, False])
def test_the_root_s_new_file_handler_takes_the_configured_level_not_the_old_one(
    tmp_path, restored_factory_config, monkeypatch, debug_file_logging
):
    """The root's file handler at CRITICAL moves to the configured level, INFO.

    The root's console handler is held at ERROR, its level from import, so
    neither the console level nor the old CRITICAL is the configured level.
    """
    previous = tmp_path / "previous.log"
    new = tmp_path / "new.log"
    consoles = [
        h
        for h in logging.root.handlers
        if getattr(h, "_panther_factory", False)
        and not isinstance(h, logging.FileHandler)
    ]
    assert consoles
    for handler in consoles:
        monkeypatch.setattr(handler, "level", logging.ERROR)
    settings = {
        "enable_colors": True,
        "debug_file_logging": debug_file_logging,
        "level": "INFO",
    }

    def root_files():
        return [
            h
            for h in logging.root.handlers
            if isinstance(h, logging.FileHandler)
            and getattr(h, "_panther_factory", False)
        ]

    LoggerFactory.initialize({**settings, "output_file": str(previous)})
    try:
        [old_handler] = root_files()
        assert old_handler.baseFilename == os.path.abspath(previous)
        old_handler.setLevel(logging.CRITICAL)

        LoggerFactory.initialize({**settings, "output_file": str(new)})

        assert [(h.baseFilename, h.level) for h in root_files()] == [
            (os.path.abspath(new), logging.INFO)
        ]
    finally:
        LoggerFactory.release_output_file(new)
        LoggerFactory.release_output_file(previous)


@pytest.mark.parametrize("debug_file_logging", [True, False])
def test_a_library_s_new_file_handler_takes_the_run_s_level_not_its_console_s(
    tmp_path, restored_factory_config, monkeypatch, debug_file_logging
):
    """A third-party module's logger moves to a new log at the run's level, INFO.

    Its console handler is held at ERROR and its old file handler set to
    CRITICAL, so neither the console level, the old level nor DEBUG is the
    run's level.
    """
    name = f"thirdpartylib_{uuid.uuid4().hex}"
    module = types.ModuleType(name)
    module.__file__ = f"/opt/site-packages/{name}/__init__.py"
    monkeypatch.setitem(sys.modules, name, module)
    previous = tmp_path / "previous.log"
    new = tmp_path / "new.log"
    settings = {
        "enable_colors": True,
        "debug_file_logging": debug_file_logging,
        "level": "INFO",
    }
    LoggerFactory.initialize({**settings, "output_file": str(previous)})
    logger = LoggerFactory.get_logger(f"{name}.pool")
    try:
        [old_handler] = [
            h for h in logger.handlers if isinstance(h, logging.FileHandler)
        ]
        [console] = [
            h
            for h in logger.handlers
            if isinstance(h, logging.StreamHandler)
            and not isinstance(h, logging.FileHandler)
        ]
        monkeypatch.setattr(console, "level", logging.ERROR)
        old_handler.setLevel(logging.CRITICAL)

        LoggerFactory.initialize({**settings, "output_file": str(new)})

        files = [h for h in logger.handlers if isinstance(h, logging.FileHandler)]
        assert [(h.baseFilename, h.level) for h in files] == [
            (os.path.abspath(new), logging.INFO)
        ]
    finally:
        LoggerFactory.release_output_file(new)
        LoggerFactory.release_output_file(previous)
        _forget(logger)


@pytest.mark.parametrize("kind", ["panther-name", "module-inside-panther"])
def test_this_package_s_loggers_keep_a_debug_file_handler(
    tmp_path, restored_factory_config, monkeypatch, kind
):
    """A logger of this package is not a library's: its file handler is at DEBUG.

    The run is at INFO. One logger is named "panther.<x>"; the other is named
    after a loaded module whose file is inside the panther package, as a
    package installed from inside this one (panther_ivy) is.
    """
    tag = uuid.uuid4().hex
    if kind == "panther-name":
        name = f"panther.probe_{tag}"
    else:
        top = f"pantherplugin_{tag}"
        module = types.ModuleType(top)
        module.__file__ = os.path.join(
            os.path.dirname(os.path.abspath(panther.__file__)),
            "plugins",
            top,
            "__init__.py",
        )
        monkeypatch.setitem(sys.modules, top, module)
        name = f"{top}.pool"
    log_file = tmp_path / "experiment.log"
    LoggerFactory.initialize(
        {
            "enable_colors": True,
            "debug_file_logging": True,
            "level": "INFO",
            "output_file": str(log_file),
        }
    )
    logger = LoggerFactory.get_logger(name)
    try:
        files = [h for h in logger.handlers if isinstance(h, logging.FileHandler)]
        assert [(h.baseFilename, h.level) for h in files] == [
            (os.path.abspath(log_file), logging.DEBUG)
        ]
    finally:
        LoggerFactory.release_output_file(log_file)
        _forget(logger)


def test_two_experiments_each_write_only_into_their_own_log(
    tmp_path, home, mocked_docker
):
    """Each experiment's log gets its manager's lines and none of the other's.

    A logger made during the first experiment writes a line logged during the
    second into the second's log only, and between the two no logger holds a
    file handler on the first experiment's log, open or closed.
    """
    EventManager.reset_instance()
    with ExperimentManager(
        global_config=_experiment_config(tmp_path), experiment_name="first"
    ) as first:
        first_log = first.logs_dir / "experiment.log"
        made_in_first = LoggerFactory.get_logger(f"made_in_first_{uuid.uuid4().hex}")
    try:
        assert _file_handlers_on(first_log) == []

        with ExperimentManager(
            global_config=_experiment_config(tmp_path), experiment_name="second"
        ) as second:
            second_log = second.logs_dir / "experiment.log"
            made_in_first.warning("logged during the second experiment")

        first_text = first_log.read_text()
        second_text = second_log.read_text()
        assert (
            f"ExperimentManager initialized for experiment: {first.experiment_name}"
            in first_text
        )
        assert (
            f"ExperimentManager initialized for experiment: {second.experiment_name}"
            in second_text
        )
        assert "logged during the second experiment" in second_text
        assert "logged during the second experiment" not in first_text
        assert _file_handlers_on(first_log) == []
        assert _file_handlers_on(second_log) == []
    finally:
        _forget(made_in_first)
        EventManager.reset_instance()


def test_one_experiments_cleanup_leaves_a_later_experiments_log_in_place(
    tmp_path, home, mocked_docker, closed_file_handlers
):
    """The first manager's cleanup releases only its own log, not the second's.

    The second manager is built before the first one's cleanup. A logger made
    before the second manager and one made after the first one's cleanup both
    write into the second experiment's log.
    """
    EventManager.reset_instance()
    first = ExperimentManager(
        global_config=_experiment_config(tmp_path), experiment_name="first"
    )
    first_cleaned = False
    second = None
    made_before_second = None
    made_after_cleanup = None
    try:
        made_before_second = LoggerFactory.get_logger(
            f"made_before_second_{uuid.uuid4().hex}"
        )
        second = ExperimentManager(
            global_config=_experiment_config(tmp_path), experiment_name="second"
        )
        second_log = second.logs_dir / "experiment.log"

        first.cleanup()
        first_cleaned = True
        made_after_cleanup = LoggerFactory.get_logger(
            f"made_after_cleanup_{uuid.uuid4().hex}"
        )
        made_before_second.warning("made before the second manager")
        made_after_cleanup.warning("made after the first manager's cleanup")

        second_text = second_log.read_text()
        assert "made before the second manager" in second_text
        assert "made after the first manager's cleanup" in second_text
    finally:
        if second is not None:
            second.cleanup()
        if not first_cleaned:
            first.cleanup()
        _forget(
            *[logger for logger in (made_before_second, made_after_cleanup) if logger]
        )
        EventManager.reset_instance()


def test_an_experiment_that_fails_while_built_releases_its_log(
    tmp_path, home, mocked_docker, closed_file_handlers
):
    """A manager that raises after loading its logging leaves no handler on its log."""
    EventManager.reset_instance()
    try:
        with patch(
            "panther.core.experiment_manager.PluginManager",
            side_effect=RuntimeError("the plugin manager failed"),
        ):
            with pytest.raises(RuntimeError, match="the plugin manager failed"):
                ExperimentManager(
                    global_config=_experiment_config(tmp_path),
                    experiment_name="failed",
                )

        [log_file] = sorted((tmp_path / "outputs").glob("*/experiment.log"))
        assert "ExperimentManager initialized for experiment" in log_file.read_text()
        assert _file_handlers_on(log_file) == []
    finally:
        EventManager.reset_instance()


def test_a_failing_release_while_built_still_raises_the_build_error(
    tmp_path, home, mocked_docker, closed_file_handlers
):
    """A release that fails after a failed build is logged, not raised instead."""
    EventManager.reset_instance()
    release = LoggerFactory.release_output_file
    try:
        with (
            patch(
                "panther.core.experiment_manager.PluginManager",
                side_effect=RuntimeError("the plugin manager failed"),
            ),
            patch.object(
                LoggerFactory,
                "release_output_file",
                side_effect=OSError("the release failed"),
            ),
        ):
            with pytest.raises(RuntimeError, match="the plugin manager failed"):
                ExperimentManager(
                    global_config=_experiment_config(tmp_path),
                    experiment_name="release_fails",
                )

        [log_file] = sorted((tmp_path / "outputs").glob("*/experiment.log"))
        text = log_file.read_text()
        assert "Could not release the log file" in text
        assert "the release failed" in text
    finally:
        # The real release, so no later test finds the factory on this log
        for log in (tmp_path / "outputs").glob("*/experiment.log"):
            release(log)
        EventManager.reset_instance()


def test_an_interrupted_cleanup_still_releases_the_experiments_log(
    tmp_path, home, mocked_docker, closed_file_handlers
):
    """A KeyboardInterrupt in a cleanup step still leaves no handler on the log."""
    EventManager.reset_instance()
    try:
        manager = ExperimentManager(
            global_config=_experiment_config(tmp_path), experiment_name="interrupted"
        )
        log_file = manager.logs_dir / "experiment.log"
        assert _file_handlers_on(log_file) != []

        with patch.object(
            manager, "_cleanup_docker_resources", side_effect=KeyboardInterrupt
        ):
            with pytest.raises(KeyboardInterrupt):
                manager.cleanup()

        assert _file_handlers_on(log_file) == []
    finally:
        EventManager.reset_instance()


def test_cleanup_closes_the_experiments_event_logger_observer(
    tmp_path, home, mocked_docker
):
    """The experiment's event logger observer leaves cleanup closed and silent."""
    EventManager.reset_instance()
    try:
        with ExperimentManager(
            global_config=_experiment_config(tmp_path), experiment_name="closed"
        ) as manager:
            registered = manager.event_manager.get_registered_observer(
                "experiment_logger"
            )
            assert registered is not None
            observer = registered[0]
            assert isinstance(observer, LoggerObserver)
            assert not observer.logger.disabled

        assert observer.logger.disabled
        assert [type(h) for h in observer.logger.handlers] == [logging.NullHandler]
    finally:
        EventManager.reset_instance()


def test_statistics_count_the_records_of_every_factory_logger(tmp_path, clean_displays):
    """Loggers made before and after statistics turn on are counted once each.

    Closing a logger observer leaves the shared statistics handler working for
    every other logger.
    """
    made_before = LoggerFactory.get_logger(f"counted_before_{uuid.uuid4().hex}")
    manager = _statistics_manager(tmp_path, made_before)
    observer = None
    made_after = None
    try:
        manager._setup_log_statistics()
        collector = display_manager.displays["experiment"].collector
        made_after = LoggerFactory.get_logger(f"counted_after_{uuid.uuid4().hex}")
        observer = LoggerObserver(
            log_to_file=False, log_to_console=False, enable_colors=False
        )

        before = _total_messages(collector)
        made_before.error("counted, made before statistics")
        made_after.error("counted, made after statistics")
        assert _total_messages(collector) == before + 2

        observer.close()
        made_before.error("counted after an observer closed")
        assert _total_messages(collector) == before + 3
    finally:
        if observer is not None:
            observer.close()
        _forget(*[logger for logger in (made_before, made_after) if logger])
