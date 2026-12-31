"""configure_logging_features reads each feature level through the global config.

Each ``FeatureLogLevelsConfig`` field is read with
``GlobalConfig.get_feature_log_level``: an enum level gives its name, any other
value its ``str()``, and an unset feature is skipped. The factory is updated
only when some feature has a level. The fields are the feature registry's
features, so a level set on a registry feature reaches the factory.
"""

import importlib.util
import logging
from unittest.mock import patch

from panther.config.core.models.global_config import (
    FeatureLogLevelsConfig,
    GlobalConfig,
    LoggingConfig,
    LoggingLevel,
)
from panther.core.experiment_manager import ExperimentManager
from panther.core.utils.logger_factory import LoggerFactory


def _manager(feature_levels):
    """Make a manager holding only what configure_logging_features reads."""
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.logger = logging.getLogger("test_configure_logging_features")
    manager.global_config = GlobalConfig.model_construct(
        logging=LoggingConfig.model_construct(feature_levels=feature_levels)
    )
    return manager


def _registry_as_imported():
    """Return the registry a fresh import of the feature registry module builds.

    The shared registry also holds any feature a test registered earlier in the
    same process; a fresh copy of the module holds only the features PANTHER
    registers.
    """
    source = importlib.util.find_spec("panther.core.utils.feature_registry").origin
    spec = importlib.util.spec_from_file_location(
        "feature_registry_as_imported", source
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.feature_registry


def test_enum_and_string_levels_are_passed_and_unset_ones_skipped():
    """An enum gives its name, a string itself, and None is left out."""
    manager = _manager(
        FeatureLogLevelsConfig.model_construct(
            docker_operations=LoggingLevel.DEBUG,
            test_execution="WARNING",
            service_managers=None,
        )
    )

    with patch.object(LoggerFactory, "update_all_feature_levels") as update:
        manager.configure_logging_features()

    update.assert_called_once_with(
        {"docker_operations": "DEBUG", "test_execution": "WARNING"}
    )


def test_every_declared_feature_is_read_through_get_feature_log_level():
    """The global config's reader is asked once per declared feature."""
    manager = _manager(
        FeatureLogLevelsConfig.model_construct(docker_operations=LoggingLevel.ERROR)
    )
    real_reader = GlobalConfig.get_feature_log_level

    with (
        patch.object(
            GlobalConfig,
            "get_feature_log_level",
            autospec=True,
            side_effect=real_reader,
        ) as reader,
        patch.object(LoggerFactory, "update_all_feature_levels") as update,
    ):
        manager.configure_logging_features()

    asked = [call.args[1] for call in reader.call_args_list]
    assert asked == list(FeatureLogLevelsConfig.model_fields)
    update.assert_called_once_with({"docker_operations": "ERROR"})


def test_no_level_set_leaves_the_factory_alone():
    """With every feature unset, the factory is not updated."""
    manager = _manager(FeatureLogLevelsConfig())

    with patch.object(LoggerFactory, "update_all_feature_levels") as update:
        manager.configure_logging_features()

    update.assert_not_called()


def test_a_registry_named_key_reaches_the_factory():
    """A level a config sets on a registry feature is passed to the factory."""
    manager = _manager(
        FeatureLogLevelsConfig.model_validate({"docker_operations": "DEBUG"})
    )

    with patch.object(LoggerFactory, "update_all_feature_levels") as update:
        manager.configure_logging_features()

    update.assert_called_once_with({"docker_operations": "DEBUG"})


def test_feature_levels_keys_are_the_registry_features():
    """The declared keys are the registry's features, in the registry's order."""
    registry = _registry_as_imported()

    assert list(FeatureLogLevelsConfig.model_fields) == list(registry.features())
