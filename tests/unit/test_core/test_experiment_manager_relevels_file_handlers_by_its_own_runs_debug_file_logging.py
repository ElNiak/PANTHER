"""ExperimentManager re-levels existing loggers by its own run's debug_file_logging.

One process builds two real ``ExperimentManager`` objects one after the other,
each in a ``with`` block, as the webapp does. A feature logger that
``LoggerFactory`` makes during the first experiment has a console handler and a
file handler on that experiment's ``experiment.log``. Building the second
manager replaces that file handler with one on the second experiment's
``experiment.log``, made at DEBUG when the second experiment's
``logging.debug_file_logging`` is on and at the logger's console level when it
is off. It then moves the logger's console handler to the level the second
experiment sets for the logger's feature, and the new file handler there too
only when ``logging.debug_file_logging`` is off.

In a single run that sets a feature level, a logger made before the run by the
unpatched ``logging.getLogger``, as a third-party module makes one, holds a
file handler on that run's ``experiment.log`` during the run, at DEBUG while
``logging.debug_file_logging`` keeps its default (on). When the logging config
is loaded again after the run directory was removed, the directory is made
again before such a handler opens ``experiment.log`` in it.

Each test gets ``LoggerFactory``'s stored config and feature levels back as
they were before it, and the level of every handler, of the root and of each
logger that already had handlers then; a logger first configured during the
test keeps the console level it got. The file handlers opened under its
temporary directory are closed.
"""

import logging
import os
import shutil
import sys
import types
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.global_config import GlobalConfig, LoggingLevel
from panther.core.experiment_manager import ExperimentManager
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils.feature_registry import feature_registry
from panther.core.utils.logger_factory import LoggerFactory


@pytest.fixture(autouse=True)
def restore_logger_factory(tmp_path, monkeypatch):
    """Restore LoggerFactory's config and feature levels; close this test's files.

    Every handler's level goes back too, and so does the level of the root
    and of each logger that already had handlers: a run's level change
    re-levels the console of every logger the factory made in the process,
    those of other tests included. A logger the test gave its first handlers
    keeps the level it was given with them.
    """
    monkeypatch.setattr(LoggerFactory, "_config", dict(LoggerFactory._config))
    monkeypatch.setattr(
        LoggerFactory, "_feature_levels", dict(LoggerFactory._feature_levels)
    )
    levels = {}
    for logger in [logging.root] + [
        logger
        for logger in list(logging.Logger.manager.loggerDict.values())
        if isinstance(logger, logging.Logger)
    ]:
        if logger is logging.root or logger.handlers:
            levels[logger] = logger.level
        for handler in logger.handlers:
            levels[handler] = handler.level
    yield
    for target, level in levels.items():
        target.setLevel(level)
    test_dir = tmp_path.resolve()
    loggers = [logging.root] + [
        logger
        for logger in logging.Logger.manager.loggerDict.values()
        if isinstance(logger, logging.Logger)
    ]
    for logger in loggers:
        for handler in list(logger.handlers):
            if isinstance(handler, logging.FileHandler) and Path(
                handler.baseFilename
            ).resolve().is_relative_to(test_dir):
                logger.removeHandler(handler)
                handler.close()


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


def _config(tmp_path, plugin_loading_level, debug_file_logging=None):
    """Return a config that sets plugin_loading, and debug_file_logging if given."""
    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "outputs")
    if debug_file_logging is not None:
        config.logging.debug_file_logging = debug_file_logging
    config.logging.feature_levels.plugin_loading = plugin_loading_level
    return config


def _logger_made_before_the_run():
    """Return a new logger made by the unpatched getLogger, with no handler yet."""
    name = f"made_before_the_run_{uuid.uuid4().hex}"
    logger = logging._original_getLogger(name)
    assert logger.handlers == []
    return logger


def _handlers(logger):
    """Return the logger's one file handler and its one console handler."""
    files = [h for h in logger.handlers if isinstance(h, logging.FileHandler)]
    consoles = [
        h
        for h in logger.handlers
        if isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
    ]
    assert len(files) == 1, logger.handlers
    assert len(consoles) == 1, logger.handlers
    return files[0], consoles[0]


def _levels_across_two_runs(tmp_path, first_on, second_on):
    """Return the probe's file level in the first run, then both in the second.

    The first run sets plugin_loading to WARNING and the second to ERROR, so a
    file handler the second run moves ends at a level it did not start at. The
    probe's handlers are closed however either run ends.
    """
    EventManager.reset_instance()
    name = f"plugin_loader_{uuid.uuid4().hex}"
    assert feature_registry.detect_feature(name) == "plugin_loading"
    probe = None
    try:
        first = _config(tmp_path, LoggingLevel.WARNING, first_on)
        with ExperimentManager(global_config=first, experiment_name="first"):
            probe = LoggerFactory.get_logger(name)
            file_before = _handlers(probe)[0].level
        second = _config(tmp_path, LoggingLevel.ERROR, second_on)
        with ExperimentManager(global_config=second, experiment_name="second") as run:
            file_handler, console_handler = _handlers(probe)
            assert file_handler.baseFilename == os.path.abspath(
                run.logs_dir / "experiment.log"
            )
            return file_before, file_handler.level, console_handler.level
    finally:
        if probe is not None:
            for handler in list(probe.handlers):
                probe.removeHandler(handler)
                handler.close()


def test_turning_file_debug_on_gives_an_existing_logger_a_debug_file_handler(
    tmp_path, mock_docker_client, home
):
    """Run one off, run two on: the file handler on run two's log is at DEBUG."""
    with _mock_docker(mock_docker_client):
        levels = _levels_across_two_runs(tmp_path, first_on=False, second_on=True)
    assert levels == (logging.WARNING, logging.DEBUG, logging.ERROR)


def test_turning_file_debug_off_moves_an_existing_file_handler_to_the_feature_level(
    tmp_path, mock_docker_client, home
):
    """Run one on, run two off: the file handler leaves DEBUG for run two's level."""
    with _mock_docker(mock_docker_client):
        levels = _levels_across_two_runs(tmp_path, first_on=True, second_on=False)
    assert levels == (logging.DEBUG, logging.ERROR, logging.ERROR)


def test_a_second_run_without_the_first_ones_entry_shows_its_own_level(
    tmp_path, mock_docker_client, home
):
    """Both runs are at INFO; only the first one sets plugin_loading, to WARNING."""
    EventManager.reset_instance()
    probe = None
    consoles = []
    try:
        with _mock_docker(mock_docker_client):
            for name, level in (("first", LoggingLevel.WARNING), ("second", None)):
                config = _config(tmp_path, level)
                assert config.logging.level == LoggingLevel.INFO
                with ExperimentManager(global_config=config, experiment_name=name):
                    probe = probe or LoggerFactory.get_logger(
                        f"plugin_loader_{uuid.uuid4().hex}"
                    )
                    consoles.append(_handlers(probe)[1].level)
        assert consoles == [logging.WARNING, logging.INFO]
    finally:
        for handler in list(probe.handlers if probe else ()):
            probe.removeHandler(handler)
            handler.close()


def test_a_logger_made_before_a_run_gains_a_debug_file_handler_on_its_log(
    tmp_path, mock_docker_client, home
):
    """A logger the factory has not configured yet writes DEBUG to the run's log."""
    EventManager.reset_instance()
    early = _logger_made_before_the_run()
    config = _config(tmp_path, LoggingLevel.WARNING)
    with _mock_docker(mock_docker_client):
        with ExperimentManager(global_config=config, experiment_name="single") as run:
            log_file = os.path.abspath(run.logs_dir / "experiment.log")
            files = [h for h in early.handlers if isinstance(h, logging.FileHandler)]
    assert [(h.baseFilename, h.level) for h in files] == [(log_file, logging.DEBUG)]


@pytest.mark.parametrize(
    "plugin_loading",
    [None, LoggingLevel.WARNING],
    ids=["no-feature-level", "a-feature-level"],
)
def test_a_library_s_debug_records_stay_out_of_the_run_s_log(
    tmp_path, mock_docker_client, home, plugin_loading
):
    """docker, urllib3 and requests write no DEBUG line to experiment.log.

    A PANTHER logger whose name starts with "docker" still does. Without a
    feature level a logger made before the run is left unconfigured and writes
    through the root logger, whose DEBUG records stay out too.
    """
    EventManager.reset_instance()
    tag = uuid.uuid4().hex
    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "outputs")
    if plugin_loading is not None:
        config.logging.feature_levels.plugin_loading = plugin_loading
    libraries = [
        logging.getLogger(name)
        for name in ("docker.auth", "urllib3.connectionpool", "requests")
    ]
    early = _logger_made_before_the_run()
    ours = logging.getLogger(f"docker_builder.library_probe_{tag}")
    with _mock_docker(mock_docker_client):
        with ExperimentManager(global_config=config, experiment_name="libs") as run:
            # The run's level, INFO, is above DEBUG, so a library's file handler
            # at that level takes no DEBUG record
            consoles = [
                h
                for h in logging.root.handlers
                + [h for logger in libraries for h in logger.handlers]
                if isinstance(h, logging.StreamHandler)
                and not isinstance(h, logging.FileHandler)
                and getattr(h, "_panther_factory", False)
            ]
            assert consoles and min(h.level for h in consoles) > logging.DEBUG
            for logger in libraries:
                logger.debug(f"LIBRARY-DEBUG {logger.name} {tag}")
            early.debug(f"UNCONFIGURED-DEBUG {tag}")
            ours.debug(f"PANTHER-DEBUG {tag}")
            # Only the file handlers: a console handler an earlier test made
            # may write to a stream that test has closed
            for logger in [logging.root, ours, early, *libraries]:
                for handler in logger.handlers:
                    if isinstance(handler, logging.FileHandler):
                        handler.flush()
            text = (run.logs_dir / "experiment.log").read_text()

    assert f"PANTHER-DEBUG {tag}" in text
    assert [
        lg.name for lg in libraries if f"LIBRARY-DEBUG {lg.name} {tag}" in text
    ] == []
    if plugin_loading is None:
        assert f"UNCONFIGURED-DEBUG {tag}" not in text


def test_a_second_run_holds_docker_s_file_handler_to_its_new_feature_level(
    tmp_path, mock_docker_client, home
):
    """Run one sets docker_operations to DEBUG, run two to WARNING.

    docker.auth's file handler on run two's log takes the run's level, INFO,
    since WARNING is less verbose, so its DEBUG record stays out of run two's
    log.
    """
    tag = uuid.uuid4().hex
    auth = logging.getLogger("docker.auth")
    texts = []
    with _mock_docker(mock_docker_client):
        for name, level in (("one", LoggingLevel.DEBUG), ("two", LoggingLevel.WARNING)):
            EventManager.reset_instance()
            config = GlobalConfig()
            config.paths.output_dir = str(tmp_path / "outputs")
            config.logging.feature_levels.docker_operations = level
            with ExperimentManager(global_config=config, experiment_name=name) as run:
                auth.debug(f"LIBRARY-DEBUG {name} {tag}")
                # Only the file handlers: a console handler an earlier test
                # made may write to a stream that test has closed
                for handler in auth.handlers:
                    if isinstance(handler, logging.FileHandler):
                        handler.flush()
                texts.append((run.logs_dir / "experiment.log").read_text())

    assert f"LIBRARY-DEBUG one {tag}" in texts[0]
    assert f"LIBRARY-DEBUG two {tag}" not in texts[1]


@pytest.mark.parametrize(
    "run_level, debug_file_logging",
    [
        (LoggingLevel.INFO, True),
        (LoggingLevel.DEBUG, True),
        (LoggingLevel.INFO, False),
    ],
    ids=["info-run", "debug-run", "info-run-file-debug-off"],
)
def test_the_root_writes_to_the_run_s_log_at_the_run_s_level(
    tmp_path, mock_docker_client, home, monkeypatch, run_level, debug_file_logging
):
    """The root logger's file and console handlers take the run's level.

    The factory starts where a process stands after its import-time
    initialize, at ERROR, so the run's level is a change. A WARNING
    PANTHER logs through the root and an unconfigured logger's INFO still reach
    experiment.log, also with debug_file_logging off; a root DEBUG record does
    only in a run at DEBUG.
    """
    EventManager.reset_instance()
    tag = uuid.uuid4().hex
    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "outputs")
    config.logging.level = run_level
    config.logging.debug_file_logging = debug_file_logging
    consoles = [
        h
        for h in logging.root.handlers
        if isinstance(h, logging.StreamHandler)
        and not isinstance(h, logging.FileHandler)
        and getattr(h, "_panther_factory", False)
    ]
    assert consoles
    # An earlier test in the same process may have left the factory, and the
    # root's console handler, at another level than the one taken at import;
    # restore_logger_factory puts the factory's configuration back, and the
    # levels of every handler, of the root and of each logger that had
    # handlers before this test
    LoggerFactory.initialize({"level": "ERROR", "enable_colors": True})
    for handler in consoles:
        handler.setLevel(logging.ERROR)
    early = _logger_made_before_the_run()
    with _mock_docker(mock_docker_client):
        with ExperimentManager(global_config=config, experiment_name="root") as run:
            assert [h.level for h in consoles] == [
                logging.getLevelName(run_level.value)
            ] * len(consoles)
            logging.warning(f"ROOT-WARNING {tag}")
            early.info(f"UNCONFIGURED-INFO {tag}")
            logging.debug(f"ROOT-DEBUG {tag}")
            # Only the file handlers: a console handler an earlier test made
            # may write to a stream that test has closed
            for handler in logging.root.handlers:
                if isinstance(handler, logging.FileHandler):
                    handler.flush()
            text = (run.logs_dir / "experiment.log").read_text()

    assert f"ROOT-WARNING {tag}" in text
    assert f"UNCONFIGURED-INFO {tag}" in text
    assert (f"ROOT-DEBUG {tag}" in text) is (run_level == LoggingLevel.DEBUG)


def _third_party_module(monkeypatch, tag):
    """Load a stand-in third-party module (outside panther) and return its name."""
    name = f"thirdpartylib_{tag}"
    module = types.ModuleType(name)
    module.__file__ = f"/opt/site-packages/{name}/__init__.py"
    monkeypatch.setitem(sys.modules, name, module)
    return name


_LIBRARIES = ("docker.auth", "urllib3.connectionpool", "requests", "thirdparty")


@pytest.mark.parametrize(
    "run_level, docker_operations, debug_in",
    [
        (LoggingLevel.INFO, None, set()),
        (LoggingLevel.DEBUG, None, set(_LIBRARIES)),
        (LoggingLevel.INFO, LoggingLevel.DEBUG, {"docker.auth"}),
        (LoggingLevel.DEBUG, LoggingLevel.WARNING, set(_LIBRARIES)),
    ],
    ids=[
        "info-run",
        "debug-run",
        "docker-at-debug",
        "docker-at-warning-in-a-debug-run",
    ],
)
def test_a_library_s_records_reach_the_run_s_log_at_the_run_s_level(
    tmp_path,
    mock_docker_client,
    home,
    monkeypatch,
    run_level,
    docker_operations,
    debug_in,
):
    """Every library's INFO and WARNING reach experiment.log; DEBUG at a DEBUG level.

    A library logger is one named after a loaded module outside panther:
    docker.auth, urllib3.connectionpool, requests and a stand-in third-party
    module's logger. Its DEBUG records reach the log in a run at DEBUG, or when
    its feature level (docker_operations for docker's) is DEBUG; a less verbose
    feature level leaves the run's level.
    """
    EventManager.reset_instance()
    tag = uuid.uuid4().hex
    third_party = _third_party_module(monkeypatch, tag)
    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "outputs")
    config.logging.level = run_level
    if docker_operations is not None:
        config.logging.feature_levels.docker_operations = docker_operations
    loggers = {name: logging.getLogger(name) for name in _LIBRARIES[:3]}
    loggers["thirdparty"] = logging.getLogger(f"{third_party}.pool")
    with _mock_docker(mock_docker_client):
        with ExperimentManager(global_config=config, experiment_name="libs") as run:
            for key, logger in loggers.items():
                for level in (logging.DEBUG, logging.INFO, logging.WARNING):
                    name = logging.getLevelName(level)
                    logger.log(level, f"LIBRARY-{name} {key} {tag}")
            # Only the file handlers: a console handler an earlier test made
            # may write to a stream that test has closed
            for logger in loggers.values():
                for handler in logger.handlers:
                    if isinstance(handler, logging.FileHandler):
                        handler.flush()
            text = (run.logs_dir / "experiment.log").read_text()

    for key in loggers:
        assert f"LIBRARY-INFO {key} {tag}" in text
        assert f"LIBRARY-WARNING {key} {tag}" in text
    assert {key for key in loggers if f"LIBRARY-DEBUG {key} {tag}" in text} == debug_in


def test_loading_the_logging_config_again_remakes_a_removed_run_directory(
    tmp_path, mock_docker_client, home
):
    """The run directory is made again before a new file handler opens its log."""
    EventManager.reset_instance()
    config = _config(tmp_path, LoggingLevel.WARNING)
    with _mock_docker(mock_docker_client):
        with ExperimentManager(global_config=config, experiment_name="gone") as manager:
            shutil.rmtree(manager.logs_dir)
            _logger_made_before_the_run()
            manager._load_logging()
            assert manager.logs_dir.is_dir()
