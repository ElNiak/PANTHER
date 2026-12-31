"""Each observer builder works when no GlobalConfig was ever given.

ObserverFactory falls back to ObserversConfig's defaults, so create_storage,
create_metrics, create_logger and create_experiment_observer each build their
observer without a GlobalConfig, and take their values from the factory's
observer config. A null section in a GlobalConfig, or a config object whose
observers is None, still builds an observer, from the section's defaults.
"""

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.observer import (
    ExperimentObserverConfig,
    LoggerObserverConfig,
    MetricsObserverConfig,
    ObserversConfig,
    StorageObserverConfig,
)
from panther.core.observer.factory import (
    create_experiment_observer,
    create_logger,
    create_metrics,
    create_storage,
    get_observer_factory,
)
from panther.core.observer.impl import (
    ExperimentObserver,
    LoggerObserver,
    MetricsObserver,
    StorageObserver,
)


def _storage(tmp_path, global_config=None):
    return create_storage(
        global_config=global_config, output_dir=str(tmp_path / "storage")
    )


def _metrics(tmp_path, global_config=None):
    return create_metrics(
        global_config=global_config,
        output_dir=str(tmp_path / "metrics"),
        publish_metrics=False,
        collect_system_metrics=False,
        enable_real_time_monitoring=False,
    )


def _logger(tmp_path, global_config=None):
    return create_logger(
        global_config=global_config, output_file=str(tmp_path / "events.log")
    )


def _experiment(tmp_path, global_config=None):
    return create_experiment_observer(
        global_config=global_config, output_dir=str(tmp_path / "experiment")
    )


# Builder, the observer class it builds, its ObserversConfig section, and a
# section that sets one field to a value that is neither the section's default
# nor the observer constructor's default
BUILDERS = [
    (
        _storage,
        StorageObserver,
        "storage",
        StorageObserverConfig(storage_format="csv"),
        "storage_format",
        "csv",
    ),
    (
        _metrics,
        MetricsObserver,
        "metrics",
        MetricsObserverConfig(publish_interval=7),
        "publish_interval",
        7,
    ),
    (
        _logger,
        LoggerObserver,
        "logger",
        LoggerObserverConfig(max_data_length=123),
        "max_data_length",
        123,
    ),
    (
        _experiment,
        ExperimentObserver,
        "experiment",
        ExperimentObserverConfig(track_timing=False),
        "track_timing",
        False,
    ),
]
BUILDER_IDS = ["storage", "metrics", "logger", "experiment"]


def _remove_handlers_under(root: Path) -> None:
    """Remove and close each logger's handlers that write a file under root."""
    loggers = [logging.getLogger()] + [
        logger
        for logger in logging.root.manager.loggerDict.values()
        if isinstance(logger, logging.Logger)
    ]
    for logger in loggers:
        for handler in list(logger.handlers):
            path = getattr(handler, "filepath", None) or getattr(
                handler, "baseFilename", None
            )
            if path is not None and Path(path).resolve().is_relative_to(root.resolve()):
                logger.removeHandler(handler)
                handler.close()


def _release(observer, root: Path) -> None:
    """Stop what the observer started and remove its handlers under root."""
    if isinstance(observer, MetricsObserver):
        observer.stop_monitoring()
    if isinstance(observer, LoggerObserver):
        observer.close()
    _remove_handlers_under(root)


@pytest.mark.parametrize(
    ("build", "observer_class", "section", "section_config", "field", "value"),
    BUILDERS,
    ids=BUILDER_IDS,
)
def test_a_builder_builds_its_observer_without_a_global_config(
    real_observer_factory,
    tmp_path,
    build,
    observer_class,
    section,
    section_config,
    field,
    value,
):
    # real_observer_factory unsets the global factory, so the builder makes one
    # without a GlobalConfig
    observer = None
    try:
        observer = build(tmp_path)

        assert isinstance(observer, observer_class)
    finally:
        _release(observer, tmp_path)


@pytest.mark.parametrize(
    ("build", "observer_class", "section", "section_config", "field", "value"),
    BUILDERS,
    ids=BUILDER_IDS,
)
def test_a_builder_takes_its_value_from_the_factorys_section(
    real_observer_factory,
    tmp_path,
    build,
    observer_class,
    section,
    section_config,
    field,
    value,
):
    # The global factory made without a GlobalConfig, then given a section
    # whose value differs from both defaults
    get_observer_factory().set_observer_config(
        ObserversConfig(**{section: section_config})
    )
    observer = None
    try:
        observer = build(tmp_path)

        assert isinstance(observer, observer_class)
        assert getattr(observer, field) == value
    finally:
        _release(observer, tmp_path)


@pytest.mark.parametrize(
    ("build", "observer_class", "section", "section_config", "field", "value"),
    BUILDERS,
    ids=BUILDER_IDS,
)
def test_a_builder_given_a_null_section_still_builds_its_observer(
    real_observer_factory,
    tmp_path,
    build,
    observer_class,
    section,
    section_config,
    field,
    value,
):
    global_config = GlobalConfig()
    setattr(global_config.observers, section, None)
    observer = None
    try:
        observer = build(tmp_path, global_config=global_config)

        assert isinstance(observer, observer_class)
    finally:
        _release(observer, tmp_path)


def test_a_config_with_null_observers_leaves_the_factory_on_the_defaults(
    real_observer_factory, tmp_path
):
    # A config object whose observers is None, given to the factory in use
    get_observer_factory()
    get_observer_factory(SimpleNamespace(observers=None))
    observer = None
    try:
        observer = create_storage(output_dir=str(tmp_path / "storage"))

        assert isinstance(observer, StorageObserver)
    finally:
        _release(observer, tmp_path)
