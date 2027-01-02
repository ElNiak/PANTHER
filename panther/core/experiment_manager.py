"""Central orchestrator for PANTHER experiment lifecycle.

``ExperimentManager`` drives the four-phase execution model:

1. **Initialization** – parse YAML config, set up logging, register emitters.
2. **Plugin Loading** – discover plugins, create service managers, generate
   commands, build Docker images.
3. **Environment Deployment** – set up network (Docker Compose / Shadow NS),
   deploy containers, run health checks.
4. **Test Execution** – iterate test scenarios, collect metrics, teardown,
   generate reports.

The manager delegates to `ErrorHandlerMixin` for structured
error recovery and `FastFailHandler` for early termination on
unrecoverable failures (certificate, Ivy compilation, port conflicts,
resource exhaustion, etc.).

See Also:
    `panther.core.test_cases`
        Mixin-based test runners invoked by the manager.
    `panther.core.events`
        Event bus wiring configured during initialization.
"""

import contextlib
import dataclasses
import logging
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import weakref
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import click
import yaml
from omegaconf import OmegaConf
from omegaconf.errors import GrammarParseError, OmegaConfBaseException
from pydantic import AliasChoices, BaseModel, ConfigDict, create_model
from pydantic.fields import FieldInfo
from pydantic_core import to_jsonable_python

from panther.config.core.models import (
    ExperimentConfig,
    FeatureLogLevelsConfig,
    GlobalConfig,
    ServiceConfig,
    TestConfig,
)
from panther.config.core.models.global_config import ExportFormat
from panther.core.command_processor import masked_command_text
from panther.core.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.environment_manager_docker_mixin import (
    StagedDockerMixin,
)
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.exceptions.error_handler_mixin import ErrorHandlerMixin
from panther.core.exceptions.experiment_exceptions import (
    ExperimentInitializationError,
    PantherExperimentError,
    PluginValidationError,
    TestCaseInitializationError,
    TestExecutionError,
)
from panther.core.exceptions.fast_fail import (
    CertificateException,
    ConfigurationException,
    CriticalAssertionException,
    DockerComposeException,
    ErrorSeverity,
    FastFailHandler,
    IvyCompilationException,
    PantherException,
    PortConflictException,
    ResourceExhaustionException,
    TimeoutCascadeException,
    _without_traceback,
)
from panther.core.experiment_analysis import ExperimentAnalysisMixin
from panther.core.experiment_observer import ExperimentObserverMixin
from panther.core.metrics.enums import Phase
from panther.core.metrics.metrics_collector import MetricsCollector
from panther.core.observer.factory import get_observer_factory
from panther.core.observer.impl.command_audit_observer import CommandAuditObserver
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.core.observer.impl.metrics_observer import MetricsObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.observer.workflow import (  # pylint: disable=import-outside-toplevel
    WorkflowStateTracker,
)
from panther.core.test_cases.test_case_impl import TestCase
from panther.core.test_cases.test_interface_impl import ITestCase
from panther.core.utils.log_statistics_display import display_manager
from panther.core.utils.logger_factory import LoggerFactory, level_number
from panther.plugins.plugin_manager import PluginManager

# Context keys that carry a process's output, kept out of a test's own
# fast-fail line (the experiment manager's DEBUG record keeps them)
_PROCESS_OUTPUT_KEYS = ("stdout", "stderr", "compilation_output")


def _run_plugin_code(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call something that may run a plugin's own code, so that one error is left.

    Args:
        call: What to call: it may reach a value's ``__str__`` or ``__eq__``, a
            default factory, a serializer or a validator of a plugin.
        args: Its arguments.
        kwargs: Its keyword arguments.

    Returns:
        What the call returns.

    Raises:
        ValueError: If the call fails, whatever it raises.
    """
    try:
        return call(*args, **kwargs)
    except Exception as e:
        raise ValueError(f"{type(e).__name__} in a plugin's code") from e


def _is_at_its_default(config: BaseModel, name: str, field: FieldInfo) -> bool:
    """Tell whether nobody set a field and it holds its default.

    Args:
        config: The object that has the field.
        name: The field's name.
        field: The field, as its class declares it.

    Returns:
        False also when the default cannot be made again or compared.
    """
    if name in config.model_fields_set:
        return False

    def same():
        default = field.get_default(call_default_factory=True)
        return bool(config.__dict__[name] == default)

    try:
        return _run_plugin_code(same)
    except ValueError:
        return False


def _is_in_a_version_file(config: BaseModel, name: str) -> bool:
    """Tell whether a field is a service's typed version, read from a version file.

    Args:
        config: The object that has the field.
        name: The field's name.

    Returns:
        True only when ``protocol.version`` names a version. Loading a
        configuration fills that name in whenever it takes a version file;
        without it, the service's own ``version`` block is all there is.
    """
    return (
        name == "version"
        and isinstance(config, ServiceConfig)
        and config.VERSION_CLASS is not None
        and bool(config.protocol.version)
    )


def _name_a_load_reads(name: str, field: FieldInfo) -> Optional[str]:
    """Give the key that a load reads a field by.

    Args:
        name: The field's name.
        field: The field, as its class declares it.

    Returns:
        The field's alias, the first one of several, or its name without any;
        None when a load only reads it from inside another setting.
    """
    alias = field.validation_alias
    if alias is None:
        return name
    choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
    return next((choice for choice in choices if isinstance(choice, str)), None)


def _field_as_data(config: BaseModel, name: str) -> Any:
    """Dump one field of a model, by the model's own class, as JSON data.

    Args:
        config: The model.
        name: The field's name.

    Returns:
        The data; the text of a value that JSON has no form for.
    """
    dumped = to_jsonable_python(config, include={name}, by_alias=False, fallback=str)
    return dumped[name]


def _without_dataclass(value: Any) -> Any:
    """Give a dataclass object as a dict of its fields, any other value as it is."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
    return value


def _hides_its_text(value: Any) -> bool:
    """Tell whether a value is, or holds, one whose type hides its text.

    Args:
        value: The value of a field or of an undeclared key. Lists, tuples,
            sets, mappings and dataclass objects are looked into, and no other
            container. A model inside it is not: each of its fields and
            undeclared keys is asked for itself.

    Returns:
        True for pydantic's ``SecretStr`` and its like. They are dumped as
        stars, which a load would read as the value.
    """
    value = _without_dataclass(value)
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_hides_its_text(item) for item in value)
    return hasattr(type(value), "get_secret_value")


def _check_nothing_is_lost(value: Any, data: Any) -> None:
    """Check that a dump has something for each value, at any depth.

    JSON has no infinite number and no NaN: pydantic writes null for one in a
    field without a precise type. It also writes one key for two keys with the
    same text, such as 1 and "1".

    Args:
        value: The value of a field or of an undeclared key. A model inside it
            is not looked into, as in ``_hides_its_text``.
        data: Its dump.

    Raises:
        ValueError: If a value is not in the dump.
    """
    value = _without_dataclass(value)
    if data is None and value is not None:
        raise ValueError("null in place of a value")
    if isinstance(value, Mapping) and isinstance(data, dict):
        value, data = list(value.values()), list(data.values())
    if isinstance(value, (list, tuple, set, frozenset)) and isinstance(data, list):
        if len(value) != len(data):
            raise ValueError("fewer or more values than there are")
        for item, dumped_item in zip(value, data):
            _check_nothing_is_lost(item, dumped_item)


def _takes_none(field: FieldInfo) -> bool:
    """Ask pydantic whether a field's type accepts None.

    Args:
        field: The field, as its class declares it.

    Returns:
        True when it does.
    """
    probe = create_model(
        "Probe",
        __config__=ConfigDict(arbitrary_types_allowed=True),
        value=(field.annotation, ...),
    )
    try:
        probe(value=None)
    except ValueError:
        return False
    return True


def _why_left_out(value: Any, field: FieldInfo) -> Optional[str]:
    """Say why a field of a plugin's class cannot stand in a saved file.

    Args:
        value: The field's value.
        field: The field, as its class declares it.

    Returns:
        The reason, or None when nothing is against it.
    """
    if field.exclude:
        return "its class keeps it out of dumps"
    if _name_a_load_reads("", field) is None:
        return "a load reads it from inside another one"
    if _hides_its_text(value):
        return "its type hides its text"
    if value is None and not _takes_none(field):
        return "it is null, which its type refuses"
    return None


def _why_undeclared_left_out(value: Any, data: Any) -> Optional[str]:
    """Say why an undeclared key of a model in a plugin's field cannot be saved.

    Args:
        value: The key's value.
        data: Its dump.

    Returns:
        The reason, or None when nothing is against it.
    """
    if _hides_its_text(value):
        return "its type hides its text"
    try:
        _check_nothing_is_lost(value, data)
    except ValueError:
        return "it cannot be written as data"
    return None


class _SavedConfiguration:
    """A configuration's dump for a saved file, plugins' own settings included.

    pydantic dumps a nested object by the class its field declares. A test
    declares its services as ``ServiceConfig``, so ``model_dump()`` lacks what a
    plugin's config class adds. Each such field is added after the ones the dump
    holds, as JSON data and as it was typed; those keep their value and order.
    A load gives each value the type its field declares. In a field without a
    precise type it stays JSON data: a number that was a key and a date are text,
    a tuple is a list, and an object of another kind is its text.

    An own field is written when it was set or differs from its default, so that
    a load marks as set what was set: lsquic and aioquic act on that. One that
    was not set and differs, because code changed it, counts as set after a
    load. A model inside an own field follows the same rule, field by field. A
    load builds it by the class the plugin's field declares: what a subclass of
    that class adds is in the file, but a load does not make the subclass again.
    A model that code put into a field of several classes is saved without the
    ``Literal`` that tells them apart while that one is at its default, and a
    load then makes the first class.

    A service's typed ``version`` is not written when ``protocol.version`` names
    one: a load reads it from that version file, with the service's own settings
    in ``implementation.version_config``. Written, it would win over the file of
    a version the user names later. Without a version file for the protocol no
    version is named, and ``version`` is written as any own field.

    Args:
        config: A configuration object; anything without ``model_dump`` is kept
            as it is.
        for_omegaconf: Whether OmegaConf writes the file. It refuses a text with
            a ``${`` it cannot read; an own field with one is then left out.
    """

    def __init__(self, config: Any, for_omegaconf: bool = False) -> None:
        self._for_omegaconf = for_omegaconf
        #: The own fields left out: each one's path, with the reason
        self.left_out: Dict[str, str] = {}
        self.data = config.model_dump() if hasattr(config, "model_dump") else config
        self._complete(config, self.data, "", False)

    def _complete(self, value: Any, dumped: Any, path: str, own: bool) -> None:
        """Bring the dump of a value in line, in place, at any depth.

        Args:
            value: The object that was dumped, or a value inside it.
            dumped: Its dump.
            path: Where the value stands in the configuration.
            own: Whether the value is in a plugin's own field.
        """
        value = _without_dataclass(value)
        if isinstance(dumped, (list, tuple)) and isinstance(
            value, (list, tuple, set, frozenset)
        ):
            for place, (item, dumped_item) in enumerate(zip(value, dumped)):
                self._complete(item, dumped_item, f"{path}[{place}]", own)
        elif not isinstance(dumped, dict):
            return
        elif isinstance(value, BaseModel):
            self._complete_model(value, dumped, path, own)
        elif isinstance(value, Mapping):
            # By place: JSON data has text for a key that is a number
            for (key, item), dumped_item in zip(value.items(), dumped.values()):
                self._complete(item, dumped_item, _under(path, key), own)

    def _complete_model(
        self, config: BaseModel, dumped: Dict[str, Any], path: str, own: bool
    ) -> None:
        """Add a model's own fields to its dump, and take out what is not to stand.

        Args:
            config: The model.
            dumped: Its dump, updated in place.
            path: Where the model stands in the configuration.
            own: Whether the model is in a plugin's own field.
        """
        for name, field in type(config).model_fields.items():
            if name not in config.__dict__:
                continue
            value = config.__dict__[name]
            if name in dumped and not own:
                self._complete(value, dumped[name], _under(path, name), False)
                continue
            key = _name_a_load_reads(name, field) or name
            present, data = name in dumped, dumped.pop(name, None)
            if _is_at_its_default(config, name, field) or _is_in_a_version_file(
                config, name
            ):
                continue
            where = _under(path, key)
            try:
                reason = _run_plugin_code(_why_left_out, value, field)
                if reason is None and not present:
                    data = _run_plugin_code(_field_as_data, config, name)
                if reason is None:
                    _check_nothing_is_lost(value, data)
            except ValueError:
                reason = "it cannot be written as data"
            if reason is None and self._for_omegaconf:
                try:
                    OmegaConf.to_yaml({key: data})
                except (GrammarParseError, RecursionError):
                    reason = "OmegaConf cannot read a '${' in it"
            if reason is not None:
                self.left_out[where] = reason
                continue
            dumped[key] = data
            self._complete(value, data, where, True)
        for key, value in (config.__pydantic_extra__ or {}).items():
            if key not in dumped:
                continue
            where = _under(path, key)
            if own:
                reason = _why_undeclared_left_out(value, dumped[key])
                if reason is not None:
                    self.left_out[where] = reason
                    del dumped[key]
                    continue
            self._complete(value, dumped[key], where, own)


def _under(path: str, key: Any) -> str:
    """Give the path of a key below a path, such as ``services.server``."""
    return f"{path}.{key}" if path else str(key)


def _closing_comment(left_out: Mapping[str, str]) -> str:
    """Write the comment that ends a saved file.

    Args:
        left_out: The path of each own setting that is not in the file, with the
            reason.

    Returns:
        The lines on the settings that are not named, after one line for each
        setting left out, if any.
    """
    lines = []
    if left_out:
        lines.append("# Settings of a plugin that are not in this file:")
        # repr() keeps a line break in a key from ending the comment
        lines += [f"#   {path!r}: {reason}" for path, reason in left_out.items()]
    lines += [
        "# A plugin's setting that this file neither holds nor names had its default;",
        "# a service's version settings come from the version file that "
        "protocol.version names.",
    ]
    return "\n" + "\n".join(lines) + "\n"


def _each_key_once(
    global_data: Mapping[str, Any], experiment_data: Mapping[str, Any]
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Keep each top-level key of a saved file in one of its two halves.

    A load takes the last of two keys with one name. An experiment that the web
    app loads keeps the global sections as they were typed, as undeclared keys:
    the settings that ran stand in their place. For any other key the
    experiment's value stays: a global configuration read from a whole
    experiment file has ``tests`` too.

    Args:
        global_data: The dump of the global configuration that ran.
        experiment_data: The dump of the experiment that ran.

    Returns:
        The global half and the experiment's half, each in the order given.
    """
    experiment_half = {
        key: value
        for key, value in experiment_data.items()
        if key not in GlobalConfig.model_fields
    }
    global_half = {
        key: value for key, value in global_data.items() if key not in experiment_half
    }
    return global_half, experiment_half


def _as_plain_scalar(value: Any) -> Any:
    """Give a single value, or a key, in a type that every YAML writer takes.

    Args:
        value: The value. No list, set or mapping.

    Returns:
        An enum member's name, as OmegaConf writes it; a number, a text, bytes, a
        truth value and None as they are; the text of anything else, such as a
        date.
    """
    if isinstance(value, Enum):
        return value.name
    if value is None or type(value) in (bool, int, float, str, bytes):
        return value
    return str(value)


def _in_plain_types(value: Any) -> Any:
    """Copy a dump with each value in a type that every YAML writer takes.

    Args:
        value: The dump, or a value inside it.

    Returns:
        The copy. A tuple is a list, and so is a set, in the order of its texts.
        A key stays as it is where its text is another key of the same mapping,
        so that neither value is lost.
    """
    if isinstance(value, Mapping):
        plain = {}
        for key, item in value.items():
            name = _as_plain_scalar(key)
            if name != key and name in value:
                name = key
            plain[name] = _in_plain_types(item)
        return plain
    if isinstance(value, (set, frozenset)):
        value = sorted(value, key=str)
    if isinstance(value, (list, tuple)):
        return [_in_plain_types(item) for item in value]
    return _as_plain_scalar(value)


def _as_yaml(data: Dict[str, Any]) -> str:
    """Write one half of ``experiment_config.yaml``.

    OmegaConf refuses values that a load of a configuration accepts: a date, a
    set, a null key, a text with a ``${`` that it cannot read. A load reads
    the file as plain YAML, which holds them all.

    Args:
        data: The half, as ``_each_key_once`` gives it.

    Returns:
        OmegaConf's text, or PyYAML's when OmegaConf refuses a value. A date is
        text there; a text with such a ``${`` is as it was typed.
    """
    try:
        return OmegaConf.to_yaml(data)
    except (OmegaConfBaseException, RecursionError):
        # RecursionError: many "${" one inside the other, or deep nesting
        return yaml.safe_dump(
            _in_plain_types(data), allow_unicode=True, sort_keys=False
        )


class _BarThatReplacesNoError:
    """A progress bar whose last write never replaces an error on its way out.

    Click's bar ends its line when its block exits. A terminal that is gone
    refuses that write, and the refusal would be raised in place of what ends
    the block, such as the stop that the closed terminal itself sent. With
    nothing on its way out, the refusal is raised.
    """

    def __init__(self, bar):
        self._bar = bar

    def __enter__(self):
        return self._bar.__enter__()

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            return self._bar.__exit__(exc_type, exc_val, exc_tb)
        except (OSError, ValueError):
            # ValueError is what a closed stream raises
            if exc_type is None:
                raise
            return False


# TODO implement errors management strategy (e.g., retry, fail, etc.)
class ExperimentManager(
    ErrorHandlerMixin, ExperimentObserverMixin, ExperimentAnalysisMixin
):
    """Orchestrate experiment lifecycle with event-driven coordination.

    ExperimentManager implements the Facade pattern, coordinating multiple subsystems for
    reproducible network protocol testing. The class provides centralized control over
    experiment initialization, execution, monitoring, and cleanup.

    This class is the primary entry point for running PANTHER experiments and manages
    the complete lifecycle from configuration validation to result collection.

    Args:
        global_config: Global configuration containing paths and defaults.
        experiment_name: Optional name for the experiment (sanitized automatically).
        plugin_dir: Directory containing plugin implementations.
        logger: Optional logger instance (creates default if None).
        metrics_collector: Optional metrics collection system.
        fast_fail_enabled: Whether to terminate on critical errors. With
            ``fast_fail.test_level`` on, a test's Docker Compose, port, Ivy
            compile, resource or certificate error is decided by the test's own
            fast-fail handler instead, built from its ``fast_fail_enabled`` (the
            global ``fast_fail.enabled`` when it sets none), not from this flag;
            plugin-load errors still follow this flag.
        dry_run: Execute in validation mode without running actual tests.

    Attributes:
        global_config (GlobalConfig): Global configuration for the experiment.
        experiment_name (str): Sanitized experiment identifier with timestamp.
        experiment_dir (Path): Output directory for experiment artifacts.
        plugin_manager (PluginManager): Plugin discovery and management system.
        test_cases (List[ITestCase]): Configured test scenarios for execution.
        event_manager (EventManager): Central event coordination system.
        fast_fail_handler (FastFailHandler): Critical error management system.
        passed_test_count (int): Tests that passed in the last ``run_tests``
            call; 0 before the first and after one that raised.
        failed_test_count (int): Tests that failed (returned False or raised)
            in the last ``run_tests`` call; 0 before the first and after one
            that raised.

    Raises:
        ExperimentInitializationError: When configuration validation fails.
        PluginValidationError: When required plugins cannot be loaded.
        TestCaseInitializationError: When test cases cannot be created.

    Examples:
        >>> config = GlobalConfig.load("config.yaml")
        >>> manager = ExperimentManager(config, experiment_name="quic_test")
        >>> manager.initialize_experiments(experiment_config)
        >>> manager.run_tests()
        >>> manager.cleanup()

        Using as context manager:
        >>> with ExperimentManager(config) as manager:
        ...     manager.initialize_experiments(experiment_config)
        ...     manager.run_tests()

    Note:
        - Not thread-safe: designed for single-threaded execution
        - Uses event-driven architecture for loose coupling between components
        - Implements observer pattern for extensible monitoring and analysis
        - Resource cleanup happens automatically when used as context manager
        - One live experiment per process: a manager is open from its
          construction until its ``cleanup()`` ends, and one built while another
          is open logs a WARNING. The later one takes over the process's one log
          file, and closes the recorders (observers) an earlier one left
          registered: the earlier one's event log, stored events, results and
          resource samples end there, also when the later one then fails to
          start. What it still sends is recorded with the later one's once the
          later one is set up and until it is cleaned up, and nowhere before or
          after that

    Architecture:
        The manager coordinates four main phases:
        1. Initialization: Plugin validation and observer setup
        2. Preparation: Test case creation and environment validation
        3. Execution: Progress-tracked test running with error recovery
        4. Cleanup: Resource teardown and result aggregation
    """

    # The log file this manager's own logging gave the logger factory, which
    # its cleanup releases; None until _load_logging runs
    _log_file: Optional[Path] = None

    # How each test case of the last run ended ("passed", "failed" or
    # "interrupted"), by its place in test_cases; a case that is missing did
    # not run. None until a run that is not a dry run reaches its tests
    _test_outcomes: Optional[Dict[int, str]] = None

    # The managers of this process that are open, by identity: built, their
    # cleanup not ended. Weak references, so one that nothing holds any more
    # leaves when it is garbage collected
    _open_managers: "weakref.WeakValueDictionary[int, ExperimentManager]" = (
        weakref.WeakValueDictionary()
    )
    # Reading who is open and joining them is one step under this lock, so of
    # two managers built at once on two threads exactly one names the other.
    # Which one does, and which log file it names, is only right for builds on
    # one thread. Reentrant, since a cleanup can run on the building thread in
    # the middle of that step, from the garbage collector or a signal handler
    _open_managers_lock = threading.RLock()

    def __init__(
        self,
        global_config: GlobalConfig,
        experiment_name: str = None,
        plugin_dir: str = "panther/plugins/",
        logger: logging.Logger = None,
        metrics_collector: Optional[MetricsCollector] = None,
        fast_fail_enabled: bool = True,
        dry_run: bool = False,
    ):
        """Initialize ExperimentManager."""
        # Initialize parent class
        super().__init__()

        self.experiment_config = None
        self.global_config = global_config
        self.metrics_collector = metrics_collector
        self.dry_run = dry_run
        # The last run_tests call's counts; zero until a run counts a test
        self.passed_test_count = 0
        self.failed_test_count = 0
        if experiment_name:
            experiment_name = re.sub(r"[^a-zA-Z0-9_]", "_", experiment_name.strip())
            experiment_name = re.sub(r"_+", "_", experiment_name)

        self.experiment_name = (
            f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}_{experiment_name}"
            if experiment_name
            else f"{datetime.now().strftime('%Y-%m-%d_%H-%M-%S')}"
        )
        self.experiment_dir = (
            Path(global_config.paths.output_dir) / self.experiment_name
        )
        self.experiment_dir.mkdir(parents=True, exist_ok=True)

        # Handle logging level - could be string or enum
        level_name = (
            self.global_config.logging.level.name
            if hasattr(self.global_config.logging.level, "name")
            else str(self.global_config.logging.level)
        )
        self.log_level = level_number(level_name, default=logging.INFO)
        self.log_format = self.global_config.logging.format

        logging_config = {
            "level": (
                self.global_config.logging.level.name
                if hasattr(self.global_config.logging.level, "name")
                else str(self.global_config.logging.level)
            ),
            "format": self.global_config.logging.format,
            "enable_colors": getattr(self.global_config.logging, "enable_colors", True),
            "feature_levels": getattr(
                self.global_config.logging, "feature_levels", None
            ),
        }
        LoggerFactory.initialize(logging_config)

        # Initialize log statistics if enabled
        self.log_statistics_display = None
        self._setup_log_statistics()

        self.logs_dir = self.experiment_dir
        self.plugin_dir = plugin_dir
        # Don't assign to self.logger directly as it's a property from LoggerMixin
        if logger:
            self._logger = logger
        self._load_logging()

        # From here on a failure must not leave the loggers on this run's
        # log: the caller gets no manager, so no cleanup would release it
        try:
            # Only now that this run's log is in place, so that the warning
            # goes to it and not to the log of the experiment still open
            with self._open_managers_lock:
                # From a snapshot, which a cleanup in the middle cannot change
                still_open = sorted(
                    manager.experiment_name
                    for manager in [ref() for ref in self._open_managers.valuerefs()]
                    if manager is not None
                )
                self._open_managers[id(self)] = self
            if still_open:
                self.logger.warning(
                    "Experiment %s starts while another is still open in this "
                    "process: %s. PANTHER supports one live experiment per "
                    "process, and these now share the log file %s. Clean up an "
                    "experiment, with cleanup() or a with block, before the next "
                    "one is built",
                    self.experiment_name,
                    ", ".join(still_open),
                    self._log_file,
                )

            # Configure fast fail handler based on global config
            fast_fail_config = global_config.fast_fail
            self.fast_fail_handler = FastFailHandler(
                enabled=fast_fail_enabled and fast_fail_config.enabled,
                logger=self.logger,
            )
            self.plugin_dir = Path(plugin_dir)

            # Initialize event manager for experiment-level events
            self.event_manager = EventManager.get_instance()
            # The event manager outlives an experiment: clear its duplicate cache,
            # so this experiment's events are not dropped as repeats of an earlier
            # experiment's in the same process
            self.event_manager.clear_signature_cache()
            factory = get_observer_factory(self.global_config)
            factory.set_event_manager(self.event_manager)

            # Initialize workflow state tracker for experiment coordination
            self.workflow_tracker = WorkflowStateTracker()

            # Initialize centralized emitter registry
            self.emitter_registry = EmitterRegistry(self.event_manager)

            # Access emitters through the registry
            self.experiment_emitter = self.emitter_registry.experiment_emitter
            self.service_emitter = self.emitter_registry.service_emitter
            self.environment_emitter = self.emitter_registry.environment_emitter
            self.metrics_emitter = self.emitter_registry.metrics_emitter
            self.plugin_emitter = self.emitter_registry.plugin_emitter

            # Setup plugin manager with event manager and fast fail handler
            self.plugin_manager = PluginManager(
                plugin_directories=None,  # Use default plugin directories
                event_manager=self.event_manager,
                global_config=self.global_config,
                fast_fail_handler=self.fast_fail_handler,
                experiment_context=self,
            )

            self._setup_observers()

            # Clean up any None observers that might exist
            cleaned = self.event_manager.cleanup_none_observers()
            if cleaned > 0:
                self.logger.info(
                    "Cleaned up %d None observers during initialization", cleaned
                )

            self.test_cases: List[ITestCase] = []
        except BaseException:
            # No cleanup will follow, so the experiment is not open
            with self._open_managers_lock:
                self._open_managers.pop(id(self), None)
            # A failing release is logged, so the caller still gets the error
            # that stopped the manager from being built
            try:
                self._release_own_recorders()
            except Exception:
                self.logger.exception(
                    "Could not release the recorders of an experiment manager "
                    "that failed while it was built"
                )
            finally:
                # Also when an interrupt ends the release above
                try:
                    LoggerFactory.release_output_file(self._log_file)
                except Exception:
                    self.logger.exception(
                        "Could not release the log file %s of an experiment manager "
                        "that failed while it was built",
                        self._log_file,
                    )
            raise

    def configure_logging_features(self):
        """Configure feature-level logging from global config."""
        if (
            not hasattr(self.global_config.logging, "feature_levels")
            or not self.global_config.logging.feature_levels
        ):
            return
        feature_levels_dict = {}
        for feature in FeatureLogLevelsConfig.model_fields:
            level = self.global_config.get_feature_log_level(feature)
            if level is None:
                continue
            if hasattr(level, "name"):  # It's an enum
                feature_levels_dict[feature] = level.name
            else:
                feature_levels_dict[feature] = str(level)
        self.logger.debug(
            "Feature log levels from global config: %s", feature_levels_dict
        )
        # Only update if we have actual feature levels to set
        if feature_levels_dict:
            LoggerFactory.update_all_feature_levels(feature_levels_dict)

    def initialize_experiments(self, experiment_config: ExperimentConfig) -> None:
        """Initialize experiment with plugins, environment validation, and test case setup.

        This method orchestrates the complete experiment initialization lifecycle:
        1. Configuration validation and persistence
        2. Plugin loading and validation using PluginManager
        3. Test case initialization with shared emitter registry
        4. Event emission for state tracking through observers

        The method implements comprehensive error handling for different failure modes:
        - PluginValidationError: Missing or incompatible plugins
        - ImportError/ModuleNotFoundError: Missing dependencies
        - TestCaseInitializationError: Test configuration issues

        **Architecture Integration**:
        - Uses EventManager + EmitterRegistry for loose coupling
        - StateEventObserver automatically handles workflow state transitions
        - Plugin validation prevents runtime failures during test execution

        Args:
            experiment_config: Complete experiment configuration including tests,
                              plugins, and execution parameters

        Raises:
            ExperimentInitializationError: When initialization fails at any stage
            PluginValidationError: When required plugins are missing or incompatible
            TestCaseInitializationError: When test cases cannot be initialized

        Events Emitted:
            - experiment.initialized: When basic setup completes
            - experiment.plugin_loading_started/completed: During plugin phase
            - experiment.test_cases_initialized: When all tests are ready
            - experiment.finished_early: Once on any initialization failure,
              by the test-case step when its test cases cannot be built
            - experiment.failed: After finished_early, once per failure, with
              the error's message and type name
        """
        try:
            # State tracking now happens automatically through events

            self.experiment_config = experiment_config
            self._save_configuration()

            # Emit experiment initialized event using the experiment emitter
            self.experiment_emitter.emit_initialized(
                config={
                    "experiment_name": self.experiment_name,
                    # Each replay is a test case, and counted as one
                    "test_count": sum(
                        test.iterations for test in experiment_config.tests
                    ),
                }
            )

            # State transitions are handled automatically by StateEventObserver

            # Emit plugin loading started event
            self.experiment_emitter.emit_plugin_loading_started()

            # Validate plugins before loading
            self._validate_plugins()

            # Emit plugin loading completed event
            self.experiment_emitter.emit_plugin_loading_completed()

            self._initialize_test_cases()

            # Emit test cases initialized event to trigger workflow transition
            test_names = [test.test_config.name for test in self.test_cases]
            self.experiment_emitter.emit_test_cases_initialized(
                test_count=len(self.test_cases), test_names=test_names
            )

        except PluginValidationError as e:
            # Handle plugin validation errors specifically
            self.logger.error("Plugin validation failed: %s", e)
            # State transitions are handled automatically by StateEventObserver:
            # the plugin-loading failure marks the workflow FAILED
            self.experiment_emitter.emit_plugin_loading_failed(
                error_message=str(e), error_type="PluginValidationError"
            )
            self.experiment_emitter.emit_finished_early(
                reason="Plugin Validation Failed",
                details={
                    "phase": "initialization",
                    "error": str(e),
                    "type": "PluginValidationError",
                },
            )
            self.experiment_emitter.emit_failed(
                error_message=str(e), error_type="PluginValidationError"
            )
            raise
        except (ImportError, ModuleNotFoundError) as e:
            # Handle import-related errors separately
            # State transitions are handled automatically by StateEventObserver
            # Emit experiment finished early event with error details
            self.experiment_emitter.emit_finished_early(
                reason=f"Import Error: {type(e).__name__}",
                details={
                    "phase": "initialization",
                    "error_type": type(e).__name__,
                    "error_message": str(e),
                    "details": "Failed to import a required module",
                },
            )
            self.experiment_emitter.emit_failed(
                error_message=str(e), error_type=type(e).__name__
            )

            self.logger.error(
                "Initialization failed due to import error: %s", e, exc_info=True
            )
            raise ExperimentInitializationError(f"Import error: {str(e)}") from e

        # We need to catch all exceptions to properly handle them as initialization errors
        except Exception as e:  # pylint: disable=broad-except
            # State transitions are handled automatically by StateEventObserver

            # Emit experiment finished early event with error details, unless
            # the test-case step raised: it sends its own before it raises
            # TestCaseInitializationError, and a run sends one finished_early
            if not isinstance(e, TestCaseInitializationError):
                self.experiment_emitter.emit_finished_early(
                    reason=f"Initialization Error: {type(e).__name__}",
                    details={
                        "phase": "initialization",
                        "error_type": type(e).__name__,
                        "error_message": str(e),
                    },
                )
            self.experiment_emitter.emit_failed(
                error_message=str(e), error_type=type(e).__name__
            )

            # Logs the error, and wraps it unless it already is an
            # ExperimentInitializationError (as _save_configuration raises)
            self.log_and_reraise(
                e, "Failed to initialize experiment", ExperimentInitializationError
            )

    def _validate_plugins(self):
        """Validate that all required plugins are available and compatible.

        Checks plugin availability before attempting to run the experiment.
        """
        self.logger.info("Validating plugins for experiment...")

        # Use PluginManager's validation method
        (
            is_valid,
            errors,
        ) = self.plugin_manager.validate_experiment_plugins(self.experiment_config)

        if not is_valid:
            error_message = "Plugin validation failed:\n" + "\n".join(
                f"  - {error}" for error in errors
            )
            self.logger.error(error_message)

            # Log additional helpful information
            available_plugins = self.plugin_manager.plugins
            self.logger.info("Available plugins:")
            for plugin_type, plugins in available_plugins.items():
                self.logger.info("  %s: %s", plugin_type, plugins)

            raise PluginValidationError(error_message)

        self.logger.info("All required plugins validated successfully")

    def _save_configuration(self):
        """Save the experiment configuration file in the experiment folder.

        The file holds the global and the experiment configuration, with each
        plugin's own settings that were set or differ from their default
        (``_SavedConfiguration``). It ends with a comment that says so and names
        the settings left out; a warning names those too. A global section
        stands once, with the settings that ran, defaults and ``PANTHER_*``
        values included. Outside a plugin's own settings no value is left out: one
        that OmegaConf refuses is written without it (``_as_yaml``). A
        configuration that cannot be written as text at all, such as a list that
        holds itself, gets no file: a warning says so, and the run goes on.

        Raises:
            ExperimentInitializationError: If the file cannot be written.
        """
        config_file_path = self.experiment_dir / "experiment_config.yaml"
        try:
            # Convert Pydantic models to dicts for OmegaConf compatibility
            global_config = _SavedConfiguration(self.global_config, for_omegaconf=True)
            experiment_config = _SavedConfiguration(
                self.experiment_config, for_omegaconf=True
            )
            left_out = {**global_config.left_out, **experiment_config.left_out}
            global_half, experiment_half = _each_key_once(
                global_config.data, experiment_config.data
            )
            try:
                text = (
                    "# Global Configuration\n"
                    + _as_yaml(global_half)
                    + "\n# Experiment Configuration\n"
                    + _as_yaml(experiment_half)
                    + _closing_comment(left_out)
                )
            except ValueError as e:
                # Python refuses to write a number of more than 4300 digits
                self._warn_of_no_saved_file(config_file_path, e)
                return
            # Opened last, so that no half of a file stays behind
            with open(config_file_path, "w", encoding="utf-8") as config_file:
                config_file.write(text)
            if left_out:
                self.logger.warning(
                    "Settings left out of %s: %s", config_file_path, left_out
                )
        except OSError as e:
            raise ExperimentInitializationError(
                f"Failed to save experiment config to {config_file_path}: {e}"
            ) from e
        except RecursionError as e:
            # Already the dump of a list that holds itself never ends
            self._warn_of_no_saved_file(config_file_path, e)

    def _warn_of_no_saved_file(self, path: Path, error: Exception) -> None:
        """Say that no text can hold the configuration, so its file is missing.

        Args:
            path: The file that is not written.
            error: Why, from an ``except`` block.
        """
        self.logger.warning("Failed to save experiment config to %s: %s", path, error)
        self.logger.debug("Traceback:", exc_info=True)

    def _save_test_configuration(self, test_config, test_dir: Path):
        """Save a test's configuration as an experiment file with this one test.

        ``panther run --config`` takes the file. It holds the global settings
        that ran and the run's experiment, with this test alone in ``tests``:
        the file of one replay of a repeated test runs that replay once. A key
        that is a number is written as text. The file holds plugins' own
        settings, and ends with a comment on them, as ``experiment_config.yaml``
        does. It is not masked either.

        A file that cannot be saved is named in a warning, and the run goes on.

        Args:
            test_config: The test configuration object
            test_dir: Directory path for the test output
        """
        try:
            # Ensure test directory exists
            test_dir.mkdir(parents=True, exist_ok=True)

            # Create test config file path
            config_file_path = test_dir / "test_config.yaml"

            left_out = {}

            # Convert configurations to dictionaries with enum handling
            def convert_config_for_yaml(config):
                """Convert a config object to a YAML-serializable dictionary."""
                saved = _SavedConfiguration(config)
                left_out.update(saved.left_out)
                config_dict = saved.data

                # Use json.loads(json.dumps()) to handle enum serialization properly
                import json

                return json.loads(json.dumps(config_dict, default=str))

            # The run's experiment with this test alone; the copy does not check
            # the test again
            experiment = self.experiment_config.model_copy(
                update={"tests": [test_config]}
            )
            global_half, experiment_half = _each_key_once(
                convert_config_for_yaml(self.global_config),
                convert_config_for_yaml(experiment),
            )
            complete_config = {**global_half, **experiment_half}

            # Save the test configuration
            with open(config_file_path, "w", encoding="utf-8") as config_file:
                config_file.write(
                    "# One test of a run, as an experiment file: "
                    "panther run --config takes it.\n"
                    f"# Saved by the run {self.experiment_name} at "
                    f"{datetime.now().isoformat()}\n"
                )
                # Unsorted: services are set up in the order the file names them
                yaml.dump(
                    complete_config,
                    config_file,
                    default_flow_style=False,
                    indent=2,
                    sort_keys=False,
                )
                config_file.write(_closing_comment(left_out))
            if left_out:
                self.logger.warning(
                    "Settings left out of %s: %s", config_file_path, left_out
                )

            self.logger.info(f"Saved test configuration to: {config_file_path}")

        except Exception as e:
            self.logger.warning(
                "Failed to save test configuration to %s: %s", test_dir, e
            )
            self.logger.debug("Traceback:", exc_info=True)

    def _log_default_versions(self, test_config: TestConfig) -> None:
        """Log the version chosen for each service of a test that names none.

        The service builder logged each line while the configuration loaded,
        before this run's log was set up. A line that the console showed then
        goes to the log file alone; what another thread logs at that moment is
        missing from the console too, and the log files keep it.

        Args:
            test_config: The test, as configured.
        """
        for service in test_config.services.values():
            note = service.default_version_note
            if not note.text:
                continue
            with (
                LoggerFactory.quiet_console(logging.CRITICAL + 1)
                if note.on_console
                else contextlib.nullcontext()
            ):
                self.logger.info("%s", note.text)

    def _initialize_test_cases(self):
        """Initializes the test cases from the experiment configuration.

        A test whose ``iterations`` is above 1 gets one test case per replay.
        The number ahead of a test case's folder name is its test's place in
        the configuration, which all replays of the test share.
        """
        try:
            runs = [
                (test_index, number, configured, test_config)
                for test_index, configured in enumerate(self.experiment_config.tests)
                for number, test_config in enumerate(configured.replays(), start=1)
            ]

            for test_index, number, configured, test_config in runs:
                self.logger.info("Initializing test case: %s", test_config.name)
                if number == 1:
                    self._log_default_versions(configured)

                # Get or create a test-specific emitter for this test case
                test_specific_emitter = self.emitter_registry.get_test_emitter(
                    test_config.name
                )

                # Emit test initialization start event with test-specific emitter
                test_specific_emitter.emit_created(
                    test_name=test_config.name,
                    description=test_config.description,
                    config={"phase": "initialization"},
                )

                # Create the test case with shared emitter registry and workflow tracker
                test_case = TestCase(
                    test_config=test_config,
                    global_config=self.global_config,
                    plugin_manager=self.plugin_manager,
                    experiment_dir=self.experiment_dir,
                    metrics_collector=self.metrics_collector,
                    emitter_registry=self.emitter_registry,
                    workflow_tracker=self.workflow_tracker,
                    test_index=test_index,
                )
                test_case.replay_number = number
                test_case.replay_count = configured.iterations
                test_case.configured_test = configured
                if self.logger.isEnabledFor(logging.INFO):
                    self.logger.info(
                        "Initialized test case '%s'",
                        masked_command_text(test_case, configuration=True),
                    )
                self.test_cases.append(test_case)
                # All cases are built before the first one runs, each with log
                # files of its own: none stays open until its test runs
                LoggerFactory.close_log_files(self.experiment_dir)

                # Test initialization is already tracked by emit_created above

            # Summary of test case initialization is handled at experiment level
            self.logger.debug(
                "Initialized %d test cases: %s",
                len(runs),
                [test_config.name for *_, test_config in runs],
            )

            self.logger.info("Initialized %s test cases.", len(self.test_cases))

        # We need to catch all exceptions to properly handle them as test initialization errors
        except Exception as e:  # pylint: disable=broad-except
            # Emit experiment finished early event with error details
            self.experiment_emitter.emit_finished_early(
                reason=f"Test Case Initialization Error: {type(e).__name__}",
                details={
                    "phase": "test_case_initialization",
                    "error_type": type(e).__name__,
                    "error_message": str(e),
                },
            )

            self.logger.error("Failed to initialize test cases: %s", e, exc_info=True)
            raise TestCaseInitializationError(
                f"Failed to initialize test cases: {str(e)}"
            ) from e

    def run_tests(self, stop_requested: Optional[Callable[[], bool]] = None) -> bool:
        """Execute all test cases with comprehensive progress tracking and error handling.

        Implements the core test execution loop with:
        - Progress bar integration (click) with configurable logging redirection
        - Per-test error handling with fast-fail capability for critical errors
        - Event emission for detailed test lifecycle tracking
        - Cleanup of test-scoped observers between test executions

        **Fast-fail behavior** triggers on these high or critical errors:
        - DockerComposeException: Container orchestration failures
        - PortConflictException: Network resource conflicts (high severity)
        - ResourceExhaustionException: System resource limits
        - IvyCompilationException: Protocol compilation failures
        - CertificateException: Certificate generation or validation failures

        The experiment's fast-fail handler decides whether such an error stops
        the run; with ``fast_fail.test_level`` on, the failing test's own
        handler does, built from its ``fast_fail_enabled`` (the global
        ``fast_fail.enabled`` when the test sets none). That handler is asked
        with the error's context less a process's output (``stdout``,
        ``stderr``, ``compilation_output``), and this manager's log keeps the
        whole context at DEBUG.

        **Low disk space** ends the run too, between two tests: when this
        run's own storage observers, the experiment's or the test's, read less
        free space than ``fast_fail.disk_space_threshold_gb`` by the end of a
        test, no further test starts and the run ends as failed, naming the
        reading. One low reading is enough, also when the disk has recovered
        since: one made before the first test ends the run after that test.
        The test that ran keeps its own outcome, and with no test left so does
        the run. This holds only with fast fail on: under
        ``fast_fail.test_level`` in the handler of the test that ran, else in
        the experiment's.

        **Error Handling Strategy**:
        - Individual test failures don't stop experiment execution
        - Critical infrastructure errors terminate entire experiment
        - All errors are tracked through event emission for analysis
        - Test-scoped observers are cleaned up after each test

        **Progress Tracking**:
        - Configurable click progress bar with status updates
        - Optional emoji support for visual feedback
        - With progress.redirect_logging, console lines below WARNING go to the
          log files only while the bar runs, so they do not break the bar
        - Real-time status updates for test start/completion/failure

        Args:
            stop_requested: Asked once before each test or replay, the first
                included, whether the run is to stop. When it returns True, no
                further test starts and the run ends as after a Ctrl-C between
                two tests. A low disk that ends the run there goes first. When
                it raises an ``Exception``, one WARNING says so and that test
                runs. A dry run does not ask. None, as ``panther run`` leaves
                it, asks nothing.

        Returns:
            bool: True if any tests succeeded, False if all failed.  A run
            that returns leaves its counts in ``passed_test_count`` and
            ``failed_test_count``; both go back to 0 when the tests start,
            so a run that raises leaves them at 0.

        Raises:
            TestExecutionError: When execution infrastructure fails
            KeyboardInterrupt: On user interruption (propagated), and when
                ``stop_requested`` returned True
            SystemExit: When a SIGTERM or SIGHUP stops ``panther run``, with
                128 plus the signal's number, or on any other exit request
                (propagated)
            DockerComposeException: On a fast-fail condition; other critical
                exceptions stop the run in the same way

        Events Emitted:
            - experiment.execution_started: Before test loop begins
            - test.failed: For a test that raises an error or is interrupted,
              when its test case sent none; an error that stops the run by
              fast fail gets none from the manager.  A test case sends its own
              test.execution_started and its own outcome, under the name of
              its folder; the manager's carries the test's configured name
            - experiment.finished_early: On critical failures, and on a low
              disk with tests left
            - experiment.completed: Once the tests end, when every test passed
            - experiment.failed: Once the tests end, when any test failed
              ("<f> of <n> tests failed") or none was counted ("No test
              ran"); and once when the run raises: after its finished_early
              when an error stops it, alone when it is interrupted
              (KeyboardInterrupt or SystemExit).  A dry run sends neither
              event.
        """
        # Set once the fast-fail branch has sent finished_early, so the handler
        # below does not send a second one for the same stop
        finished_early_sent = False
        started = time.monotonic()
        try:
            # State transitions are handled automatically by StateEventObserver

            # Emit execution started event to trigger proper workflow transition
            self.experiment_emitter.emit_execution_started(
                test_count=len(self.test_cases)
            )

            # Track experiment start in metrics
            if self.metrics_collector:
                self.metrics_collector.increment_counter(
                    "experiments_total", phase=Phase.TEST_EXECUTION
                )

            # Experiment-level execution tracking is handled by experiment_emitter
            if self.dry_run:
                self.logger.info(
                    "DRY-RUN: Would execute %d test cases for experiment: %s",
                    len(self.test_cases),
                    self.experiment_name,
                )
                return self._perform_dry_run()
            else:
                self.logger.info(
                    "Starting test execution for experiment: %s", self.experiment_name
                )

            # Initialize test counters before progress handling
            successful_tests = 0
            failed_tests = 0
            self.passed_test_count = 0
            self.failed_test_count = 0
            self._test_outcomes = {}

            # An image an earlier experiment of this process built may be old
            StagedDockerMixin.reset_base_image_flag()
            DockerBuilder.forget_session_built()

            # Use Click progress bar if enabled, otherwise use a simple iterator
            if self.global_config.progress.enable_progress_bar:
                self.logger.debug("Using Click progress bar for test execution")

                # Click progress bar context
                progress_context = _BarThatReplacesNoError(
                    click.progressbar(
                        self.test_cases,
                        length=len(self.test_cases),
                        label="Running test cases",
                        show_eta=True,
                        show_percent=True,
                        show_pos=True,
                        file=sys.stdout,
                        color=True,
                    )
                )
            else:
                self.logger.debug("Progress bar disabled, using simple iterator")

                # Simple iterator wrapper for compatibility
                class SimpleProgressIterator:
                    def __init__(self, iterable):
                        self.iterable = iterable
                        self.current_test = None

                    def __iter__(self):
                        return iter(self.iterable)

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        pass

                    def update_label(self, label):
                        # No-op for simple iterator
                        pass

                progress_context = SimpleProgressIterator(self.test_cases)

            # Under the bar, console lines below WARNING go to the log files only
            if (
                self.global_config.progress.enable_progress_bar
                and self.global_config.progress.redirect_logging
            ):
                console_context = LoggerFactory.quiet_console(logging.WARNING)
            else:
                console_context = contextlib.nullcontext()

            # The low disk the test that just ended leaves the run to end on
            low_disk = None
            with console_context, progress_context as progress_bar:
                for i, test_case in enumerate(self.test_cases):
                    # Here, not after the test: a failed test's turn ends with
                    # a continue, and a raise in the finally below would
                    # replace an interrupt
                    if low_disk is not None:
                        self._announce_low_disk_end(i, low_disk)
                        finished_early_sent = True
                        try:
                            raise low_disk
                        finally:
                            # The raised error's traceback holds this
                            # frame, so the frame must not hold the error
                            low_disk = None

                    if stop_requested is not None and self._is_asked_to_stop(
                        stop_requested, test_case
                    ):
                        # The handler below reports it as it does a Ctrl-C
                        raise KeyboardInterrupt

                    # Update progress bar label for Click progress bar
                    if self.global_config.progress.enable_progress_bar:
                        # Click progress bar handles the iteration automatically
                        # We'll update the label if needed
                        progress_bar.label = f"Test {i+1}/{len(self.test_cases)} - {test_case.test_config.name}"

                    # Show important status updates (configurable)
                    if self.global_config.progress.show_test_status:
                        emoji = "🧪 " if self.global_config.progress.use_emojis else ""
                        self.logger.info(
                            f"{emoji}Starting: {test_case.test_config.name}"
                        )
                    self.logger.info(
                        "Running test case: %s", test_case.test_config.name
                    )

                    # Get test-specific emitter for this test case
                    test_specific_emitter = self.emitter_registry.get_test_emitter(
                        test_case.test_config.name
                    )

                    # Read before the try, so every arm below can tell whether
                    # this test's case reported its own failure
                    failures_before = self._count_failed_events()
                    # Set once the test's outcome is counted, so an error
                    # raised after that (by its status line) is handled
                    # without counting the test a second time
                    counted = False
                    try:
                        # Save test-specific configuration before execution
                        self._save_test_configuration(
                            test_case.test_config, test_case.test_experiment_dir
                        )

                        self.logger.info(
                            "Executing test case: %s", test_case.test_config.name
                        )
                        # Each run is timed as test_case_<name>_duration
                        run_timing = (
                            self.metrics_collector.timing_context(
                                f"test_case_{test_case.test_config.name}",
                                phase=Phase.TEST_EXECUTION,
                                test_case=test_case.test_config.name,
                            )
                            if self.metrics_collector
                            else contextlib.nullcontext()
                        )
                        with run_timing:
                            test_result = test_case.run()

                        # Click progress bar updates automatically via iteration

                        # Check if test actually passed (returns None or True for success, False for failure)
                        if test_result is False:
                            failed_tests += 1
                            self._test_outcomes[i] = "failed"
                            self._record_test_metric("failed")
                            counted = True
                            if self.global_config.progress.show_test_status:
                                emoji = (
                                    "❌ "
                                    if self.global_config.progress.use_emojis
                                    else ""
                                )
                                self.logger.info(
                                    f"{emoji}Failed: {test_case.test_config.name} - Test analysis failed"
                                )
                            # TestCase.run() already emitted TestFailedEvent
                            continue

                        successful_tests += 1
                        self._test_outcomes[i] = "passed"
                        self._record_test_metric("successful")
                        counted = True
                        if self.global_config.progress.show_test_status:
                            emoji = (
                                "✅ " if self.global_config.progress.use_emojis else ""
                            )
                            self.logger.info(
                                f"{emoji}Completed: {test_case.test_config.name}"
                            )

                        # TestCase.run() already emitted TestCompletedEvent

                    except (KeyboardInterrupt, SystemExit):
                        # Handle interrupted test - Click progress bar handles iteration automatically

                        # A test counted before the interrupt keeps its outcome
                        self._test_outcomes.setdefault(i, "interrupted")

                        # Emit interrupted test event, unless the test case
                        # reported a failure before the interrupt
                        self.logger.warning(
                            "Test interrupted: %s",
                            test_case.test_config.name,
                            exc_info=True,
                        )
                        if self._count_failed_events() == failures_before:
                            test_specific_emitter.emit_failed(
                                error_message="Test interrupted",
                                error_type="KeyboardInterrupt",
                                phase="execution",
                            )
                        raise  # Re-raise to break out of the loop

                    except (
                        TestCaseInitializationError,
                        TestExecutionError,
                        ValueError,
                        TypeError,
                        AttributeError,
                        RuntimeError,
                        OSError,
                        PantherExperimentError,
                        subprocess.CalledProcessError,
                        DockerComposeException,
                        PortConflictException,
                        IvyCompilationException,
                        ResourceExhaustionException,
                        CertificateException,
                        ConfigurationException,
                        TimeoutCascadeException,
                        CriticalAssertionException,
                    ) as test_error:
                        # Handle all expected error types with a single handler
                        self._test_outcomes.setdefault(i, "failed")
                        if not counted:
                            failed_tests += 1
                            self._record_test_metric("failed")

                        # Click progress bar handles iteration automatically

                        self.record_failed_test(test_case, test_error)

                        # Check for critical errors that should terminate experiment
                        if isinstance(
                            test_error,
                            (
                                DockerComposeException,
                                PortConflictException,
                                IvyCompilationException,
                                ResourceExhaustionException,
                                CertificateException,
                            ),
                        ):
                            # A fast-fail handler decides whether the run goes
                            # on: under fast_fail.test_level the test's own,
                            # built from its fast_fail_enabled (the global
                            # switch when the test sets none), else the
                            # experiment's
                            if self.global_config.fast_fail.test_level:
                                handler = test_case.fast_fail_handler
                                # The run's log keeps the error's whole context;
                                # the test's handler is asked with an error that
                                # leaves out a process's output, so the line it
                                # writes to test.log is one line
                                self.logger.debug(
                                    "Context of test %s's %s error: %s",
                                    test_case.test_config.name,
                                    test_error.category.value,
                                    test_error.context,
                                )
                                decided = PantherException(
                                    test_error.args[0] if test_error.args else "",
                                    test_error.severity,
                                    test_error.category,
                                    {
                                        key: value
                                        for key, value in test_error.context.items()
                                        if key not in _PROCESS_OUTPUT_KEYS
                                    },
                                )
                            else:
                                handler = self.fast_fail_handler
                                decided = test_error
                            should_continue = handler.handle_error(
                                decided, raise_on_critical=False
                            )
                            if not should_continue:
                                # The experiment report reads the error the run
                                # stopped on from the experiment's handler,
                                # whichever handler decided
                                self.fast_fail_handler.terminating_error = test_error
                                # Named by the error's own severity, as the
                                # report names it
                                severity = test_error.severity.name.title()
                                self.logger.critical(
                                    "%s %s error in test %s, terminating experiment",
                                    severity,
                                    test_error.category.value,
                                    test_case.test_config.name,
                                )
                                # Emit experiment failure and re-raise to stop execution
                                self.experiment_emitter.emit_finished_early(
                                    reason=f"{severity} {test_error.category.value} Failure",
                                    details={
                                        "test_name": test_case.test_config.name,
                                        "error_type": type(test_error).__name__,
                                        "error_category": test_error.category.value,
                                        "error_context": test_error.context,
                                    },
                                )
                                finished_early_sent = True
                                raise test_error  # This will break out of the test loop

                        # Add recursion protection for AttributeError
                        if isinstance(
                            test_error, AttributeError
                        ) and "emit_service_setup_completed" in str(test_error):
                            self.logger.error(
                                "Test case %s failed due to missing event emitter method: %s",
                                test_case.test_config.name,
                                str(test_error),
                            )
                            # Emit a simple failed event without triggering more errors,
                            # unless the test case sent its own
                            with contextlib.suppress(Exception):
                                if self._count_failed_events() == failures_before:
                                    test_specific_emitter.emit_failed(
                                        error_message=str(test_error),
                                        error_type="AttributeError",
                                        phase="setup",
                                    )
                        else:
                            self._handle_test_error(
                                test_case, test_error, failures_before
                            )
                            # Continue with other tests unless critical error occurred

                    except Exception as test_error:  # pylint: disable=broad-except
                        # Generic error handling as a fallback
                        # This is necessary to ensure all tests run even if some fail
                        self._test_outcomes.setdefault(i, "failed")
                        if not counted:
                            failed_tests += 1
                            self._record_test_metric("failed")
                        self.record_failed_test(test_case, test_error)
                        self._handle_test_error(test_case, test_error, failures_before)
                        self.logger.warning(
                            "Unexpected error type %s caught. Consider adding specific handling.",
                            type(test_error).__name__,
                        )

                    finally:
                        # Before the cleanup below removes the test's own
                        # storage observer
                        low_disk = self._take_low_disk(test_case)

                        # Clean up test-specific observers after each test completes
                        # This prevents observer duplication when multiple tests run
                        try:
                            self.event_manager.cleanup_scoped_observers("test")
                            self.logger.debug(
                                "Cleaned up test-scoped observers for test: %s",
                                test_case.test_config.name,
                            )
                        except (
                            Exception
                        ) as cleanup_error:  # pylint: disable=broad-except
                            self.logger.warning(
                                "Failed to cleanup test observers for %s: %s",
                                test_case.test_config.name,
                                cleanup_error,
                            )
                        # Clear the duplicate cache too, so a later test's
                        # events are not dropped as repeats of this one's; in
                        # its own try, so a failed observer cleanup cannot skip it
                        try:
                            self.event_manager.clear_signature_cache()
                        except Exception as clear_error:  # pylint: disable=broad-except
                            self.logger.warning(
                                "Failed to clear the event duplicate cache after "
                                "test %s: %s",
                                test_case.test_config.name,
                                clear_error,
                            )
                        # Last, since the steps above log too
                        LoggerFactory.close_log_files(self.experiment_dir)

            self.logger.info("")  # Add final newline for clean output formatting

            # Track experiment outcome in metrics
            try:
                if self.metrics_collector:
                    if failed_tests == 0:
                        self.metrics_collector.increment_counter(
                            "experiments_successful", phase=Phase.TEST_EXECUTION
                        )
                    else:
                        self.metrics_collector.increment_counter(
                            "experiments_failed", phase=Phase.TEST_EXECUTION
                        )
            except Exception as metrics_err:  # pylint: disable=broad-exception-caught
                self.logger.warning(
                    "Failed to record experiment outcome metrics: %s",
                    metrics_err,
                )

            # Experiment-level summary is handled by experiment_emitter
            self.logger.info(
                "Experiment execution summary - Total: %d, Success: %d, Failed: %d",
                len(self.test_cases),
                successful_tests,
                failed_tests,
            )

            self.logger.info(
                "All experiment tests completed. Success: %s, Failed: %s",
                successful_tests,
                failed_tests,
            )

            self.passed_test_count = successful_tests
            self.failed_test_count = failed_tests

        except (KeyboardInterrupt, SystemExit) as e:
            # A signal that stops ``panther run`` exits with 128 plus its
            # number. An exit's code can be any object, so it is compared,
            # not looked up; Windows has no SIGHUP
            stopped_by = "user"
            for name in ("SIGTERM", "SIGHUP"):
                signum = getattr(signal, name, None)
                if signum is not None and getattr(e, "code", None) == 128 + signum:
                    stopped_by = name
            self.logger.warning(
                "Experiment execution interrupted by %s", stopped_by, exc_info=True
            )
            self.experiment_emitter.emit_failed(
                error_message="Experiment execution interrupted",
                error_type=type(e).__name__,
            )
            # Just re-raise these exceptions
            raise

        except Exception as e:
            # Emit test execution failed event with all necessary information for metrics
            if not finished_early_sent:
                self.experiment_emitter.emit_finished_early(
                    reason=f"Test Execution Error: {type(e).__name__}",
                    details={
                        "phase": "test_execution",
                        "error_type": type(e).__name__,
                        "error_message": str(e),
                        "component": "experiment_manager",
                        "experiment_name": self.experiment_name,
                    },
                )
            self.experiment_emitter.emit_failed(
                error_message=str(e), error_type=type(e).__name__
            )
            self.logger.error("Failed during test execution: %s", e, exc_info=True)
            raise TestExecutionError(f"Failed during test execution: {str(e)}") from e

        # Outside the handlers above, so the end event is sent once: the run
        # fails, as the CLI and the web worker end it, when any test failed or
        # none passed
        self._emit_run_end(successful_tests, failed_tests, time.monotonic() - started)
        return successful_tests > 0

    def _is_asked_to_stop(self, stop_requested: Callable[[], bool], test_case) -> bool:
        """Ask the caller's function whether the run is to stop before a test.

        Args:
            stop_requested: The function ``run_tests`` was given.
            test_case: The test that would start next.

        Returns:
            The function's answer; False, with one WARNING, when it raises an
            ``Exception``: a broken function ends no run.
        """
        try:
            return bool(stop_requested())
        except Exception as error:  # pylint: disable=broad-except
            self.logger.warning(
                "Could not ask whether the run is to stop before test %s, so it "
                "goes on: %s",
                test_case.test_config.name,
                error,
            )
            return False

    def _take_low_disk(self, test_case) -> Optional[ResourceExhaustionException]:
        """Take the low disk readings of a test that ended.

        Both storage observers are asked after every test, also with fast fail
        off, so a reading ends no run after a later test than the one it is
        taken after. An observer counts only at this run's own folders: a
        manager built later has its own observer under the experiment's id,
        with its own limit and readings. The test's own observer is closed by
        then, and registered until the test scope is cleaned up. This runs
        while the test's own outcome, an interrupt too, may be on its way out,
        so what cannot be read is logged at WARNING and ends nothing.

        Args:
            test_case: The test that ended.

        Returns:
            The error of a low reading, the test's own observer's first, or
            None without one or with fast fail off for this test.
        """
        low_disk = None
        for scope in ("test", "experiment"):
            try:
                if scope == "test":
                    folder = test_case.test_experiment_dir
                    # A test's observers are registered under the name of
                    # its folder
                    observer_id = f"test_storage_{folder.name}"
                else:
                    folder = self.logs_dir
                    observer_id = "experiment_storage"
                registered = self.event_manager.get_registered_observer(observer_id)
                if registered is None or registered[0].storage_path != folder:
                    continue
                reading = registered[0].take_low_disk_reading()
                if low_disk is None:
                    low_disk = reading
            except Exception as error:  # pylint: disable=broad-except
                self.logger.warning(
                    "Could not ask the %s's storage observer for a low disk "
                    "reading after the test that ended: %s",
                    scope,
                    error,
                )
        if low_disk is None:
            return None
        try:
            # Only the switch is read: handle_error would write to the log of
            # a test that has ended
            handler = (
                test_case.fast_fail_handler
                if self.global_config.fast_fail.test_level
                else self.fast_fail_handler
            )
            return low_disk if handler.enabled else None
        except Exception as error:  # pylint: disable=broad-except
            self.logger.warning(
                "Could not read the fast-fail setting of the test that ended, so "
                "a low disk (%s) does not end the run: %s",
                low_disk,
                error,
            )
            return None

    def _announce_low_disk_end(
        self, tests_run: int, low_disk: ResourceExhaustionException
    ) -> None:
        """Log, record and send that a low disk ends the run between two tests.

        Args:
            tests_run: How many of the run's tests ran; one is left at least.
            low_disk: The error of the reading taken after the last of them.
        """
        ended = self.test_cases[tests_run - 1].test_config.name
        left = [case.test_config.name for case in self.test_cases[tests_run:]]
        self.logger.critical(
            "Low disk space read by the end of test %s (%s), terminating "
            "experiment; tests not run (%d): %s",
            ended,
            low_disk,
            len(left),
            ", ".join(left),
        )
        # The experiment report reads the error the run stopped on from here;
        # the handler outlives the frames the raised error passes through
        self.fast_fail_handler.terminating_error = _without_traceback(low_disk)
        self.experiment_emitter.emit_finished_early(
            reason=(
                f"{low_disk.severity.name.title()} {low_disk.category.value} Failure"
            ),
            details={
                "test_name": ended,
                "error_type": type(low_disk).__name__,
                "error_category": low_disk.category.value,
                "error_context": low_disk.context,
            },
        )

    def _emit_run_end(self, passed: int, failed: int, duration: float) -> None:
        """Send the run's end event from its test counts.

        Args:
            passed: Tests that passed.
            failed: Tests that failed.
            duration: Seconds since the tests started.
        """
        total = passed + failed
        summary = {
            "total": total,
            "successful": passed,
            "failed": failed,
            "duration_seconds": duration,
        }
        if failed == 0 and passed > 0:
            self.experiment_emitter.emit_completed(summary=summary)
        elif failed > 0:
            self.experiment_emitter.emit_failed(
                error_message=f"{failed} of {total} tests failed",
                error_type="TestsFailed",
                summary=summary,
            )
        else:
            self.experiment_emitter.emit_failed(
                error_message="No test ran", error_type="NoTestRan", summary=summary
            )

    def record_failed_test(self, test_case: ITestCase, test_error: Exception):
        """Log a failed test's status line, when progress.show_test_status is set.

        The line names the test and the first 50 characters of the error's
        text, followed by ``...`` only when the text was cut. Nothing else is
        recorded: the caller counts the failure.

        Args:
            test_case: The test that failed.
            test_error: The error it failed with.
        """
        if self.global_config.progress.show_test_status:
            emoji = "❌ " if self.global_config.progress.use_emojis else ""
            text = self._error_text(test_error)
            shown = text[:50] + ("..." if len(text) > 50 else "")
            self.logger.info(f"{emoji}Failed: {test_case.test_config.name} - {shown}")

    def _error_text(self, error: BaseException) -> str:
        """Return an error's text, or its class name when the text cannot be built.

        A test error whose ``__str__`` raises would otherwise escape the arm
        that handles it and stop the run's later tests.

        Args:
            error: The error a test failed with.

        Returns:
            The error's text, or ``"<class> (message cannot be printed)"``.
        """
        try:
            return str(error)
        except Exception:
            self.logger.warning(
                "Could not print the message of a failed test's %s; "
                "naming it by class only",
                type(error).__name__,
                exc_info=True,
            )
            return f"{type(error).__name__} (message cannot be printed)"

    def _count_failed_events(self) -> int:
        """Return how many test.failed events the event manager has recorded.

        Tests run one after another, so a count that has not moved since a
        test began means its test case has not reported a failure.

        Returns:
            The event manager's own count, which is never trimmed or reset.
        """
        return self.event_manager.get_metrics()["by_type"].get("test.failed", 0)

    def _handle_test_error(self, test_case, test_error, failures_before):
        """Log a test's error, and send test.failed when its test case sent none.

        Args:
            test_case: The test that failed.
            test_error: The error it failed with.
            failures_before: The count of test.failed events before the test.
        """
        # Get test-specific emitter for this test case
        test_specific_emitter = self.emitter_registry.get_test_emitter(
            test_case.test_config.name
        )
        error_text = self._error_text(test_error)

        # Emit test failed event, unless the test case sent its own
        if self._count_failed_events() == failures_before:
            test_specific_emitter.emit_failed(
                error_message=error_text,
                error_type=type(test_error).__name__,
                phase="execution",
                summary={"test_name": test_case.test_config.name},
            )
        self.logger.error(
            "Test case %s failed: %s",
            test_case.test_config.name,
            error_text,
            exc_info=True,
        )

    def _perform_dry_run(self) -> bool:
        """Perform a dry-run analysis of the experiment without executing commands."""
        self.logger.info("🔍 DRY-RUN: Analyzing experiment configuration...")

        for i, test_case in enumerate(self.test_cases, 1):
            self.logger.info(
                "🔍 DRY-RUN: Test %d/%d - %s",
                i,
                len(self.test_cases),
                test_case.test_config.name,
            )

            # Save test-specific configuration for dry run as well
            self._save_test_configuration(
                test_case.test_config, test_case.test_experiment_dir
            )

            # Perform dry-run for each test case
            try:
                if test_case.perform_dry_run():
                    self.logger.info("  ✅ DRY-RUN: Configuration valid")
                else:
                    self.logger.info("  ❌ DRY-RUN: Configuration issues detected")
            except AttributeError:
                # Fallback for test cases that don't support dry-run yet
                self.logger.info("  📋 DRY-RUN: Basic configuration analysis")
                self._analyze_test_case_config(test_case)

        self.logger.info("🔍 DRY-RUN: Analysis complete - no commands executed")
        return True

    def _load_logging(self):
        """Load and configure logging for the experiment manager with dual-level support."""
        # Initialize LoggerFactory with experiment-specific configuration
        # Handle both enum and string values for logging level
        level_value = self.global_config.logging.level
        if hasattr(level_value, "value"):
            level_str = level_value.value
        else:
            level_str = str(level_value)

        # Absolute, as LoggerFactory keeps it, so that releasing it at cleanup
        # still names this file after a change of the working directory
        self._log_file = (self.logs_dir / "experiment.log").absolute()
        logging_config = {
            "level": level_str,
            "format": self.log_format,
            "enable_colors": getattr(self.global_config.logging, "enable_colors", True),
            "debug_file_logging": getattr(
                self.global_config.logging, "debug_file_logging", True
            ),
            "output_file": str(self._log_file),
        }

        # Add feature levels if available
        if (
            hasattr(self.global_config.logging, "feature_levels")
            and self.global_config.logging.feature_levels
        ):
            logging_config["feature_levels"] = self.global_config.logging.feature_levels

        LoggerFactory.initialize(logging_config)

        # Create a directory for logs if it doesn't exist
        self.logs_dir.mkdir(parents=True, exist_ok=True)

        # Update the existing loggers with the new feature levels. The loggers
        # this configures for the first time, each with a file handler on
        # experiment.log, are those made before panther patched
        # logging.getLogger (third-party and webapp loggers) and the placeholder
        # parents of dotted logger names. It runs only now that this run's
        # whole logging config, its debug_file_logging and output_file
        # included, is loaded and the log directory exists, so file handlers
        # are re-levelled by this run's setting, not an earlier run's.
        self.configure_logging_features()

        # The logger is already configured through LoggerFactory, just log initialization
        self.logger.info(
            "ExperimentManager initialized for experiment: %s", self.experiment_name
        )

    def cleanup(self):
        """Clean up resources including observers and event handlers.

        The steps run as one ``handle_multiple_errors`` batch that goes on after
        an error: a failing step is logged at WARNING through the experiment's
        fast-fail handler and recorded in its error history, and the later steps
        (e.g., the metrics export) still run. The last steps close the
        experiment's event logger observers (both in one step), its metrics
        observer and its experiment observer, each step on its own (their
        metrics log and experiment_events.log then get no later experiment's
        lines), release its storage observer (the events it still holds are
        dropped unwritten, its log is closed and its registry entry forgotten),
        and release the experiment's observers from the process-wide event
        manager, so a later experiment in the same process starts with its own.
        Once a later manager has closed this one's observers and registered its
        own, the steps on them are left out, so the later one's stay.
        After the batch, even when a step or the opening log line raised
        KeyboardInterrupt or SystemExit, the experiment is no longer open, so
        the next manager built logs no warning about it, and this manager
        releases its own experiment.log, so no logger writes to it afterwards; a
        failure there is handled like a failing step. A later manager's log,
        already in place, is left as it is.
        """

        # Stop every running log statistics display: _setup_log_statistics
        # registers the experiment's own with the process-wide display manager
        def stop_log_statistics_display():
            running = any(
                display.running for display in display_manager.displays.values()
            )
            display_manager.stop_all_displays()
            if running:
                self.logger.info("Stopped log statistics display")

        # Clean up state observer, after one DEBUG line of the workflow's
        # transitions
        def unregister_state_observer():
            if hasattr(self, "state_observer"):
                workflow_id = self.state_observer.current_experiment_id
                transitions = [
                    f"{record['old_state']} -> {record['new_state']}"
                    for record in self.state_observer.get_state_history(workflow_id)
                ]
                self.logger.debug(
                    "Workflow %s transitions: %s (terminal: %s)",
                    workflow_id,
                    ", ".join(transitions) or "none",
                    self.workflow_tracker.is_workflow_in_terminal_state(workflow_id),
                )
                self.event_manager.unregister_observer(self.state_observer)
                self.logger.debug("Unregistered StateEventObserver")

        # Unsubscribe the factory's named observers from the event manager, then
        # drop their names. The factory names the metrics and logger observers
        # too, so this runs after every step that finds an observer by type.
        def unregister_factory_observers():
            factory = get_observer_factory()
            observer_names = [
                "experiment_logger",
                "experiment_metrics",
                "experiment_observer",
            ]
            for observer_name in observer_names:
                observer = factory.get_observer(observer_name)
                if observer is not None:
                    self.event_manager.unregister_observer(observer)
                if factory.unregister_observer(observer_name):
                    self.logger.debug("Unregistered %s", observer_name)
                else:
                    self.logger.debug(
                        "%s was not registered or already removed", observer_name
                    )

        # Clear workflow tracker states for this experiment
        def clear_workflow_state():
            if hasattr(self, "workflow_tracker"):
                self.workflow_tracker.clear_workflow_state(self.experiment_name)
                self.logger.debug("Cleared workflow state for experiment")

        # One INFO line of the experiment observer's status summary
        def log_experiment_status():
            observer = self.event_manager.get_observer_by_type(ExperimentObserver)
            if observer is not None:
                status = observer.get_experiment_status()
                self.logger.info(
                    "Experiment status: phase %s, %d events received, "
                    "%d environments, %d services, %.1f s elapsed, "
                    "finished early: %s",
                    status["current_phase"],
                    status["events_received"],
                    len(status["observed_environments"]),
                    len(status["observed_services"]),
                    status["elapsed_time"],
                    status["experiment_finished_early"],
                )

        # One INFO line of the command audit's summary, when the audit is on
        # and wrote its file (it writes it on the first command, modification or
        # configuration event it records)
        def log_command_audit_summary():
            observer = self.event_manager.get_observer_by_type(CommandAuditObserver)
            if observer is not None and observer.audit_file.exists():
                summary = observer.get_audit_summary()
                statistics = summary["statistics"]
                self.logger.info(
                    "Command audit: %d services, %d commands, %d modifications in %s",
                    statistics["total_services"],
                    statistics["total_commands"],
                    statistics["total_modifications"],
                    summary["audit_file"],
                )

        # Stop the experiment's metrics monitoring before the export, so the
        # resource monitor's final snapshot is in the exported metrics. The
        # factory step below unsubscribes the observer, so this step runs
        # first.
        def stop_metrics_monitoring():
            observer = self.event_manager.get_observer_by_type(MetricsObserver)
            if observer is not None:
                observer.stop_monitoring()

        # Export metrics to disk if collector is present
        def export_metrics():
            if self.metrics_collector is None:
                return
            from panther.core.metrics import MetricsExporter

            self.metrics_collector.finalize()
            exporter = MetricsExporter(self.metrics_collector)
            metrics_dir = self.experiment_dir / "metrics"
            metrics_dir.mkdir(parents=True, exist_ok=True)
            # metrics.json is always written; the metrics section's
            # export_format adds the CSV files when it is csv
            exporter.export_to_json(metrics_dir / "metrics.json")
            if self.global_config.metrics.export_format == ExportFormat.CSV:
                exporter.export_to_csv(metrics_dir)
            self.logger.info("Metrics exported to: %s", metrics_dir)
            # finalize() has recorded the total execution time, so the summary
            # always holds at least that timing
            summary = self.metrics_collector.get_summary_stats()
            timing = summary["timing_stats"]
            self.logger.info(
                "Metrics summary: %d metrics, %d errors, %d test cases, "
                "timing min/avg/max %.3f/%.3f/%.3f s",
                summary["total_metrics"],
                summary["error_count"],
                len(summary["test_cases"]),
                timing["min"],
                timing["avg"],
                timing["max"],
            )

            # Also copy the final metrics to the configured export path; the
            # copy under the experiment dir stays, for the readers of it
            export_path = self.global_config.observers.metrics.export_path
            if export_path:
                export_dir = Path(export_path) / self.experiment_name
                export_dir.mkdir(parents=True, exist_ok=True)
                for metrics_file in [metrics_dir / "metrics.json"] + sorted(
                    metrics_dir.glob("*.csv")
                ):
                    if metrics_file.is_file():
                        shutil.copy2(metrics_file, export_dir / metrics_file.name)
                self.logger.info("Metrics copied to: %s", export_dir)

        # In DEBUG runs (the switch setup_observer uses for the debug logger),
        # export the debug logger's statistics and correlations and log its
        # slow transitions; then reset each experiment logger's counts and
        # correlation maps
        def export_and_reset_event_loggers():
            if self.log_level <= logging.DEBUG:
                registered = self.event_manager.get_registered_observer(
                    "experiment_debug_logger"
                )
                if registered is not None:
                    debug_logger = registered[0]
                    export_file = self.experiment_dir / "event_debug_export.json"
                    if debug_logger.export_logs(str(export_file)):
                        self.logger.info(
                            "Event debug export written to: %s", export_file
                        )
                    for transition in debug_logger.analyze_event_flow():
                        self.logger.info(
                            "Slow event transition: %s -> %s took %.1f s",
                            transition["from_event"],
                            transition["to_event"],
                            transition["duration_seconds"],
                        )
            for observer_id in ("experiment_logger", "experiment_debug_logger"):
                registered = self.event_manager.get_registered_observer(observer_id)
                if registered is not None:
                    registered[0].reset_statistics()

        # Close the experiment's event logger observers, so their console,
        # event log and experiment.log handlers do not outlive the experiment
        # in this process. A run registers only the ids it uses, so each
        # missing id is skipped. This and the two steps after it run after the
        # metrics export and the loggers' export, and before the observers are
        # unregistered; each is a step of its own, so one that raises leaves
        # the others to run
        def close_event_loggers():
            for observer_id in ("experiment_logger", "experiment_debug_logger"):
                registered = self.event_manager.get_registered_observer(observer_id)
                if registered is not None:
                    registered[0].close()

        # Close the experiment's metrics observer, so its metrics log handler
        # leaves the shared 'MetricsObserver' logger
        def close_metrics_observer():
            registered = self.event_manager.get_registered_observer(
                "experiment_metrics"
            )
            if registered is not None:
                registered[0].close()

        # Close the experiment observer, so its experiment_events.log handler
        # leaves the shared 'ExperimentObserver' logger. It is registered under
        # the factory's name, not a fixed id, so it is found by type
        def close_experiment_observer():
            observer = self.event_manager.get_observer_by_type(ExperimentObserver)
            if observer is not None:
                observer.close()

        # Release the experiment's storage observer: drop the events it still
        # holds unwritten, close its storage_observer.log and forget its
        # storage path's registry entry, so neither stays held once the
        # experiment is over. When the run sent an end event, the observer has
        # already written its export; a dry run sends none, so it writes none.
        # The scope release below unsubscribes it
        def close_storage_observer():
            registered = self.event_manager.get_registered_observer(
                "experiment_storage"
            )
            if registered is not None:
                self._release_storage_observer(registered[0])

        # How many observers each scope still holds, before the experiment
        # scope is released
        def log_observer_scopes():
            self.logger.debug(
                "Observers still registered by scope: %s",
                self.event_manager.get_scoped_observer_count(),
            )

        # Release the experiment-scope observers from the process-wide event
        # manager, so a later experiment in this process registers its own
        def release_experiment_observers():
            self.event_manager.cleanup_scoped_observers("experiment")

        # Clean up empty directories from the experiment output tree
        def clean_empty_directories():
            from panther.core.outputs.output_cleanup import remove_empty_directories

            removed = remove_empty_directories(self.experiment_dir)
            if removed:
                self.logger.info(
                    "Cleaned %d empty directories from experiment output", removed
                )

        # The steps that find an observer by its id, name or type, which can be
        # another experiment's
        recorder_steps = (
            log_experiment_status,
            log_command_audit_summary,
            stop_metrics_monitoring,
            export_and_reset_event_loggers,
            close_event_loggers,
            close_metrics_observer,
            close_experiment_observer,
            close_storage_observer,
            unregister_factory_observers,
            release_experiment_observers,
        )

        try:
            self.logger.info("Starting experiment cleanup")
            steps = [
                # Generate final log statistics report if enabled
                (self._generate_final_log_report, "generate final log report", {}),
                (stop_log_statistics_display, "stop log statistics display", {}),
                (unregister_state_observer, "unregister state observer", {}),
                (clear_workflow_state, "clear workflow state", {}),
                # Generate experiment report
                (self._generate_experiment_report, "generate report", {}),
                (log_experiment_status, "log experiment status", {}),
                (log_command_audit_summary, "log command audit summary", {}),
                (stop_metrics_monitoring, "stop metrics monitoring", {}),
                (export_metrics, "export metrics", {}),
                (
                    export_and_reset_event_loggers,
                    "export and reset event loggers",
                    {},
                ),
                (close_event_loggers, "close event loggers", {}),
                (close_metrics_observer, "close metrics observer", {}),
                (close_experiment_observer, "close experiment observer", {}),
                (close_storage_observer, "close storage observer", {}),
                (unregister_factory_observers, "unregister observers", {}),
                (log_observer_scopes, "log observer scopes", {}),
                (
                    release_experiment_observers,
                    "release experiment observers",
                    {},
                ),
                (clean_empty_directories, "clean up empty directories", {}),
                # Clean up stale Docker resources (dangling images PANTHER
                # built, exited containers, orphan volumes)
                (self._cleanup_docker_resources, "clean up Docker resources", {}),
            ]
            if self._recorders_are_anothers():
                self.logger.debug(
                    "A later experiment registered its own observers: leaving out "
                    "the steps on them"
                )
                steps = [step for step in steps if step[0] not in recorder_steps]
            self.handle_multiple_errors(
                steps,
                continue_on_error=True,
                severity=ErrorSeverity.MEDIUM,
            )
        finally:
            # The experiment is no longer open, whatever ended the steps above
            # and whatever becomes of the release below
            with self._open_managers_lock:
                self._open_managers.pop(id(self), None)
            # Last, and also after a KeyboardInterrupt or SystemExit above:
            # close every logger's handler on this manager's own experiment.log,
            # so no logger writes to it once the experiment is over. A manager
            # whose logging was never loaded has no log file to release
            if self._log_file is not None:
                self.handle_multiple_errors(
                    [
                        (
                            LoggerFactory.release_output_file,
                            "release the experiment log",
                            {"output_file": self._log_file},
                        ),
                    ],
                    continue_on_error=True,
                    severity=ErrorSeverity.MEDIUM,
                )

    def _cleanup_docker_resources(self):
        """Remove stale Docker resources left over from the experiment.

        Cleans up the dangling images PANTHER built, and the exited containers
        and unused volumes that carry PANTHER's project label, whichever run
        made them. A project is spared, its containers and its volumes, while
        one of its containers is in any state but exited or dead (a created one
        is about to start), and until its last one stopped more than
        ``SPARED_AFTER_STOP`` ago: another run whose containers have all stopped
        may not have saved their output yet. What this run's own failed teardown
        left waits for a later run in the same way. A volume whose project has
        no container goes once it is that old itself. A time Docker does not
        give, or that cannot be read, spares.

        One listing of the containers tells which projects are spared, so when
        it fails no container and no volume is removed. Otherwise a failure in
        one step does not block the others, nor one removal the next. The
        docker config's ``remove_images_after``, ``remove_containers_after`` and
        ``remove_docker_volume`` false each skip their step, with a DEBUG line.
        They gate only this end-of-experiment prune: each docker_compose test's
        teardown still runs ``compose down -v``, which removes its project's
        containers and volumes, and the Shadow network environment removes the
        dangling images PANTHER built after each build of the simulator's
        image.
        """
        from panther.core.docker_builder import DockerBuilder
        from panther.core.docker_builder.caching.docker_image_cache import (
            PANTHER_PROJECT_LABEL,
            SPARED_AFTER_STOP,
            is_older_than,
        )

        try:
            builder = DockerBuilder.get_instance()
        except Exception:
            self.logger.debug("DockerBuilder unavailable, skipping Docker cleanup")
            return

        # The builder is a process singleton: the next experiment in this
        # process starts with an empty Docker error history
        builder.fast_fail_handler.clear_history()

        if not builder.is_docker_available():
            self.logger.debug("Docker daemon unavailable, skipping Docker cleanup")
            return

        client = builder.client
        cleaned = []
        docker_config = getattr(self.global_config, "docker", None)

        # 1. Remove dangling images PANTHER built (<none>:<none>)
        if not getattr(docker_config, "remove_images_after", True):
            self.logger.debug(
                "Docker cleanup: skipping the end-of-experiment prune of dangling "
                "panther images (remove_images_after is false); the Shadow network "
                "environment still removes them after each build of the "
                "simulator's image"
            )
        else:
            try:
                if builder.remove_dangling_images():
                    cleaned.append("dangling images")
            except Exception as e:  # pylint: disable=broad-exception-caught
                self.logger.debug("Dangling image cleanup failed: %s", e)

        remove_containers = getattr(docker_config, "remove_containers_after", True)
        remove_volumes = getattr(docker_config, "remove_docker_volume", True)
        ours = {"label": PANTHER_PROJECT_LABEL}

        # Listed before the containers, so that a container another run creates
        # between the two listings still spares its project's volumes
        volumes = []
        if remove_volumes:
            try:
                volumes = client.volumes.list(filters=ours)
            except Exception as e:  # pylint: disable=broad-exception-caught
                self.logger.debug("Volume cleanup failed: %s", e)

        # The (container, project, state) of each container, for both steps
        containers = []
        spared_projects = set()
        if remove_containers or remove_volumes:
            try:
                containers = [
                    (found, found.labels[PANTHER_PROJECT_LABEL], found.status)
                    for found in client.containers.list(
                        all=True, ignore_removed=True, filters=ours
                    )
                ]
                spared_projects = {
                    project
                    for found, project, state in containers
                    if state not in ("exited", "dead")
                    or not is_older_than(
                        found.attrs["State"].get("FinishedAt"), SPARED_AFTER_STOP
                    )
                }
            except Exception as e:  # pylint: disable=broad-exception-caught
                # Any project may be live
                containers = volumes = []
                self.logger.debug(
                    "Could not tell which projects are live, so no panther container "
                    "or volume is removed: %s",
                    e,
                )
        if spared_projects:
            self.logger.debug(
                "Docker cleanup: left alone, as live or not known to have stopped "
                "more than an hour ago: %s",
                ", ".join(sorted(spared_projects)),
            )

        # 2. Remove the exited containers of the projects that are not spared
        if not remove_containers:
            self.logger.debug(
                "Docker cleanup: skipping the end-of-experiment removal of exited "
                "panther containers (remove_containers_after is false); each "
                "docker_compose test's teardown still runs compose down -v"
            )
        else:
            removed_count = 0
            for container, project, state in containers:
                if state != "exited" or project in spared_projects:
                    continue
                try:
                    # No force: Docker refuses one that has started again since
                    container.remove()
                    removed_count += 1
                except Exception as e:  # pylint: disable=broad-exception-caught
                    self.logger.debug(
                        "Could not remove container %s: %s", container.name, e
                    )
            if removed_count:
                cleaned.append(f"{removed_count} exited containers")

        # 3. Remove the unused volumes of the projects that are not spared
        if not remove_volumes:
            self.logger.debug(
                "Docker cleanup: skipping the end-of-experiment removal of orphaned "
                "panther volumes (remove_docker_volume is false); each docker_compose "
                "test's teardown still runs compose down -v"
            )
        else:
            removed_count = 0
            with_container = {project for _, project, _ in containers}
            for volume in volumes:
                # Docker gives a volume without labels a null for them
                project = (volume.attrs.get("Labels") or {}).get(PANTHER_PROJECT_LABEL)
                if project is None or project in spared_projects:
                    continue
                # A young one may be of a run about to make its containers
                if project not in with_container and not is_older_than(
                    volume.attrs.get("CreatedAt"), SPARED_AFTER_STOP
                ):
                    continue
                try:
                    volume.remove()
                    removed_count += 1
                except Exception as e:
                    self.logger.debug("Could not remove volume %s: %s", volume.name, e)
            if removed_count:
                cleaned.append(f"{removed_count} orphaned volumes")

        if cleaned:
            self.logger.info("Docker cleanup: removed %s", ", ".join(cleaned))

    def _record_test_metric(self, outcome: str) -> None:
        """Record test outcome metrics (total + outcome-specific counter).

        Args:
            outcome: The test outcome to record (e.g., "failed", "successful").
        """
        try:
            if self.metrics_collector:
                self.metrics_collector.increment_counter(
                    "test_cases_total", phase=Phase.TEST_EXECUTION
                )
                self.metrics_collector.increment_counter(
                    f"test_cases_{outcome}", phase=Phase.TEST_EXECUTION
                )
        except Exception as metrics_err:  # pylint: disable=broad-exception-caught
            self.logger.warning(
                "Failed to record test %s metrics: %s",
                outcome,
                metrics_err,
            )

    def __enter__(self):
        """Context manager entry - return self for use in with statements."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit - ensure cleanup happens."""
        self.cleanup()
        # Don't suppress exceptions
        return False
