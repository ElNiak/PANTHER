"""Configuration builders for the unified system."""

import copy
import inspect
import logging
import os
import types
import typing
from collections.abc import Iterator, Mapping, Sequence, Set
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Type, Union

import yaml
from pydantic import ConfigDict, TypeAdapter, ValidationError

from panther.core.exceptions.fast_fail import ConfigurationException
from panther.core.utils.file_utils import spell_as_listed
from panther.core.utils.logger_factory import LoggerFactory
from panther.core.utils.logging_mixin import LoggerMixin

from ..base import BaseConfig
from ..models import ExperimentConfig, GlobalConfig, ServiceConfig, TestConfig
from ..models.service import (
    DefaultVersionNote,
    ImplementationType,
    ProtocolConfig,
    RestartPolicy,
    read_port_mapping,
)
from ..utils.merge import deep_merge

# Global config sections whose keys are checked elsewhere, so the section walk
# does not enter them: the feature level keys follow the feature registry
_NESTED_EXTRA_SKIP = ("logging.feature_levels",)

# The settings of a version file that name and build the image: a service's own
# version settings do not change them
_IMAGE_SETTINGS = ("version", "commit", "dependencies")


def _section_model(annotation: Any) -> Optional[Type[BaseConfig]]:
    """Return the config model a field's annotation reads its value as.

    Args:
        annotation: A model field's annotation.

    Returns:
        The annotation itself when it is a BaseConfig subclass, the one
        BaseConfig subclass of an Optional or a Union of it, else None. A
        mapping or a list of configs is not a section, so None.
    """
    if isinstance(annotation, type) and issubclass(annotation, BaseConfig):
        return annotation
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        models = [
            arg
            for arg in typing.get_args(annotation)
            if isinstance(arg, type) and issubclass(arg, BaseConfig)
        ]
        if len(models) == 1:
            return models[0]
    return None


def reads_as_list(value: Any) -> bool:
    """Say whether a config model reads a value as a list.

    A model's list field reads any value ``iter()`` accepts, such as a tuple, a
    set, a deque or a generator, except text, bytes, a bytearray and a mapping.
    It refuses every other value, with a message that names the field. An error
    other than TypeError from ``iter()``, or one raised later in the iteration,
    reaches the caller, though the model would refuse the value.

    Args:
        value: The configured value of a list field.

    Returns:
        True when the field reads the value as a list; its entries are not
        checked.
    """
    if isinstance(value, (Mapping, str, bytes, bytearray)):
        return False
    # iter() also accepts an object that has only __getitem__, as the model
    # does and an Iterable check does not; it uses no iterator up
    try:
        iter(value)
    except TypeError:
        return False
    return True


def acts_as_mapping(value: Any) -> bool:
    """Say whether a value can be read as a mapping.

    Args:
        value: Any value.

    Returns:
        True for a Mapping, and for an object that has keys and item access as
        ``dict()`` reads them, though it is no Mapping.
    """
    return isinstance(value, Mapping) or (
        hasattr(value, "keys") and hasattr(value, "__getitem__")
    )


def refused_section(config: Mapping, dot_key: str) -> Optional[str]:
    """Find a malformed global section that setting a value in it would hide.

    ``dot_notation_update`` puts an empty mapping in place of a value on its
    path that is no dict. A value GlobalConfig accepts there, such as the null
    that switches an observer off, may go; one it refuses is an error of the
    configuration.

    Args:
        config: The global sections, before the value is set.
        dot_key: The dot-separated path of the value to set.

    Returns:
        What is wrong with the value, naming it by its path, or None when the
        path crosses no value that GlobalConfig refuses. A value that is
        refused for more than being no mapping, such as a list with a wrong
        item, gets GlobalConfig's own reason and the place it names.
    """
    section: Any = config
    path: Tuple[str, ...] = ()
    for key in dot_key.split(".")[:-1]:
        if key not in section:
            return None
        section = section[key]
        path += (key,)
        if isinstance(section, dict):
            continue
        # Checked alone, so that no other section's error is taken for its own
        alone = section
        for name in reversed(path):
            alone = {name: alone}
        try:
            GlobalConfig(**alone)
        except ValidationError as refusal:
            name = ".".join(path)
            errors = refusal.errors()
            first = errors[0]
            if (
                len(errors) == 1
                and first["loc"] == path
                and first["type"] in ("model_type", "dict_type")
            ):
                kind = "null" if section is None else type(section).__name__
                return f"section '{name}' must be a mapping, not {kind}"
            place = ".".join(str(part) for part in first["loc"])
            return f"'{name}' must be valid ({place}: {first['msg']})"
        return None
    return None


def _version_files(
    config_class: type, protocol_name: Any
) -> Tuple[Dict[str, Path], List[str]]:
    """List the version files a plugin ships for a protocol.

    They are the ``.yaml`` files of the ``version_configs`` folder beside the
    config class's module, which serve every protocol, and those of its
    subfolder that has the protocol's name in lower case. A version is looked
    up in this list, so a name that is a path finds no file.

    Args:
        config_class: The service's config class.
        protocol_name: The name of the service's protocol, as configured.

    Returns:
        The path of each version file for the protocol, by version name, and
        the protocols that have a subfolder with version files. Both are empty
        for a plugin with no version file, and when the protocol has no name.
    """
    if not isinstance(protocol_name, str) or not protocol_name:
        return {}, []
    try:
        root = Path(inspect.getfile(config_class)).parent / "version_configs"
    except (OSError, TypeError):
        # A class that no file defines, such as an interactive session's
        return {}, []
    if not root.is_dir():
        return {}, []

    def files_of(folder: Path) -> Dict[str, Path]:
        return {file.stem: file for file in sorted(folder.glob("*.yaml"))}

    by_protocol = {
        folder.name: files_of(folder) for folder in root.iterdir() if folder.is_dir()
    }
    own = by_protocol.get(protocol_name.lower(), {})
    return (
        {**own, **files_of(root)},
        sorted(name for name, files in by_protocol.items() if files),
    )


def _set_values(written: Mapping, settings: Mapping) -> Dict[str, Any]:
    """Copy a service's own version settings, without its empty sections.

    Args:
        written: The settings the service writes.
        settings: What the version file holds at the same place.

    Returns:
        A copy of the settings. A key that is null where the file holds a
        mapping is left out; null for any other setting is kept, and clears it.
    """
    kept = {}
    for key, value in written.items():
        section = settings.get(key)
        section = section if isinstance(section, Mapping) else None
        if isinstance(value, Mapping):
            kept[key] = _set_values(value, section or {})
        elif value is not None or section is None:
            kept[key] = copy.deepcopy(value)
    return kept


def _read_version_file(path: Path) -> Dict[str, Any]:
    """Read a version file.

    Args:
        path: The version file.

    Returns:
        Its settings, whose ``version`` is the file's name, as the version
        registry has it.

    Raises:
        OSError: If the file cannot be read.
        yaml.YAMLError: If the file is not YAML.
        ValueError: If the file does not hold a mapping.
    """
    settings = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(settings, dict):
        raise ValueError(f"{path} does not hold a mapping")
    return {**settings, "version": path.stem}


class BuilderContext:
    """Context for tracking builder operations."""

    def __init__(self):
        """Initialize builder context."""
        self.warnings: List[str] = []
        self.fixes_applied: List[str] = []
        self.errors: List[str] = []
        # The line that named the version chosen for a service that names none
        self.default_version_note = DefaultVersionNote()
        # The part being built, as a model error's location gives it, and what
        # refused each part that was refused
        self.place: Tuple[Any, ...] = ()
        self.refusals: List[Tuple[Tuple[Any, ...], Union[str, Exception]]] = []

    @contextmanager
    def building(self, *part: Any) -> Iterator[None]:
        """Keep which part of the configuration an error refuses.

        The error goes on to the caller. One that an inner part has already
        kept, or that sums up what inner parts kept, is not kept again.

        Args:
            part: The part's place inside the one being built, such as
                ``"tests", 0``.
        """
        outer, known = self.place, len(self.refusals)
        self.place = outer + part
        try:
            yield
        except Exception as error:
            if len(self.refusals) == known:
                self.refusals.append((self.place, error))
            raise
        finally:
            self.place = outer

    def add_warning(self, warning: str):
        """Add a warning message."""
        self.warnings.append(warning)

    def add_fix(self, fix: str):
        """Add a fix description."""
        self.fixes_applied.append(fix)

    def add_error(self, error: str):
        """Add an error message."""
        self.errors.append(error)

    def has_errors(self) -> bool:
        """Check if context has errors."""
        return len(self.errors) > 0

    def get_summary(self) -> Dict[str, Any]:
        """Get context summary."""
        return {
            "warnings": self.warnings,
            "fixes_applied": self.fixes_applied,
            "errors": self.errors,
            "has_errors": self.has_errors(),
        }


class BaseBuilder(LoggerMixin):
    """Base class for configuration builders."""

    def __init__(self, plugin_dir: Optional[Path] = None):
        """Initialize builder.

        Args:
            plugin_dir: Plugin directory path
        """
        super().__init__()
        self.plugin_dir = plugin_dir or Path("panther/plugins")
        self.context = BuilderContext()

    def reset_context(self):
        """Reset builder context."""
        self.context = BuilderContext()


class ExperimentBuilder(BaseBuilder):
    """Builder for experiment configurations with auto-fix support."""

    def build(
        self, config_dict: Dict[str, Any], auto_fix: bool = True
    ) -> ExperimentConfig:
        """Build experiment configuration with auto-fix.

        The build writes into copies of the dict, of each test that is a dict
        and of each service body and dict protocol, so a dict given is left
        as it was and can be built again. A top mapping or a test that is no
        dict is written into. The copies are shallow: a value below them can
        be the same object in the dict given and in the built configuration.

        Args:
            config_dict: Raw configuration dictionary; a dict is not modified
            auto_fix: Whether to apply automatic fixes

        Returns:
            Built ExperimentConfig

        Raises:
            ConfigurationException: A test declares execution environments its
                network environment cannot apply. It is not a ValueError.
            ValueError: A test or the experiment fails validation; or a
                service build is refused: an implementation or protocol with
                no name, a body the service's config class refuses, a
                protocol parameter its schema refuses, a protocol its plugin
                has no start command for, a protocol.version its plugin has
                no usable version file for, or, with auto_fix on, no
                implementation or protocol. A service's refusal names its
                test and the service. With auto_fix off, a service with no
                protocol is not refused: it takes the default protocol of its
                implementation's config class.
        """
        self.reset_context()
        self.logger.info("Building experiment configuration")

        # The build assigns into the top mapping, so it works on a copy
        if isinstance(config_dict, dict):
            config_dict = dict(config_dict)

        # Apply fixes if enabled
        if auto_fix:
            config_dict = self._apply_auto_fixes(config_dict)

        # Build tests. ExperimentConfig refuses a value it cannot read as a
        # list, and its message names tests, so such a value is left to it. So
        # is an entry that is no mapping, which its message names by position
        if "tests" in config_dict and reads_as_list(config_dict["tests"]):
            tests = []
            for position, test in enumerate(config_dict["tests"]):
                if acts_as_mapping(test):
                    with self.context.building("tests", position):
                        test = self._build_test(test, auto_fix)
                tests.append(test)
            config_dict["tests"] = tests

        # Create ExperimentConfig
        try:
            experiment_config = ExperimentConfig(**config_dict)

            if self.context.warnings:
                self.logger.warning(f"Built with {len(self.context.warnings)} warnings")
            if self.context.fixes_applied:
                self.logger.info(f"Applied {len(self.context.fixes_applied)} fixes")

            return experiment_config
        except Exception as e:
            self.context.add_error(str(e))
            raise ValueError(f"Failed to build experiment configuration: {e}")

    def _apply_auto_fixes(self, config_dict: Dict[str, Any]) -> Dict[str, Any]:
        """Apply automatic fixes to experiment config.

        Args:
            config_dict: Configuration dictionary

        Returns:
            Fixed configuration
        """
        self.logger.info("Applying automatic fixes to experiment configuration")
        # Use summarizer for concise config logging
        from panther.core.utils import ConfigSummarizer, log_omega_config_summary

        log_omega_config_summary(self.logger, "Initial config", config_dict)
        # The diff is logged at DEBUG, so it is skipped when the logger drops
        # DEBUG records. LoggerFactory keeps the loggers it configures at DEBUG
        # and filters in their handlers, so in a run the diff is still computed.
        log_diff = self.logger.isEnabledFor(logging.DEBUG)
        config_before_fix = copy.deepcopy(config_dict) if log_diff else None
        # Ensure tests array exists
        if "tests" not in config_dict or not config_dict["tests"]:
            self.context.add_error("No tests defined")
            config_dict["tests"] = []
        if log_diff:
            try:
                diff = ConfigSummarizer.diff_configs(config_before_fix, config_dict)
            except RecursionError:
                # A YAML alias can make the configuration contain itself
                diff = "not computed (the configuration refers to itself)"
            self.logger.debug("Auto-fix: %s", diff)
        return config_dict

    def _build_test(self, test_dict: Dict[str, Any], auto_fix: bool) -> TestConfig:
        """Build test configuration.

        Args:
            test_dict: Test configuration dictionary
            auto_fix: Whether to apply fixes

        Returns:
            Built TestConfig

        Raises:
            pydantic.ValidationError: If TestConfig refuses a section of the
                test, such as a network_environment, services block or service
                body that is not a mapping, or a network_environment that names
                no type; its message names the field.
            ValueError: If a service build is refused: an implementation or
                protocol with no name, a body the service's config class
                refuses ("Failed to build service configuration"), a protocol
                parameter its schema refuses, a protocol its plugin has no
                start command for, a protocol.version its plugin has no
                usable version file for, or, with auto_fix on, no
                implementation or protocol. Every service of the test is
                built first; the message names the test, and each refused
                service with each of its errors. With auto_fix off, a service
                with no protocol takes its config class's default protocol.
            ConfigurationException: If the test declares an execution
                environment its network environment cannot apply.
        """
        # The build assigns into the test's mapping, so it works on a copy
        if isinstance(test_dict, dict):
            test_dict = dict(test_dict)

        # Apply test-level fixes
        if auto_fix:
            test_dict = self._apply_test_fixes(test_dict)

        # Build network environment
        if "network_environment" in test_dict:
            with self.context.building("network_environment"):
                test_dict["network_environment"] = self._build_network_environment(
                    test_dict["network_environment"],
                    test_name=test_dict.get("name", "?"),
                )

        if "execution_environment" in test_dict:
            test_dict["execution_environment"] = self._build_execution_environments(
                test_dict["execution_environment"],
                test_name=test_dict.get("name", "?"),
            )

        # Build services with port conflict prevention
        if "services" in test_dict:
            test_dict["services"] = self._build_services_with_port_registry(
                test_dict["services"], auto_fix
            )

        # A service the build refused, or could complete only with a
        # placeholder name, refuses the test, before any image is built
        if self.context.has_errors():
            raise ValueError(
                f"Test {test_dict.get('name', '?')!r}: "
                + "; ".join(self.context.errors)
            )

        # Warn about unknown test-level fields
        for field_name in TestConfig.check_extra_fields(
            test_dict, context_label=f"test '{test_dict.get('name', '?')}'"
        ):
            self.context.add_warning(
                f"Test {test_dict.get('name', '?')!r}: Unknown field "
                f"'{field_name}' in test configuration"
            )

        test_config = TestConfig(**test_dict)
        self._refuse_unappliable_execution_environments(test_config)
        self._warn_on_restarting_testers(test_config)
        self._warn_on_short_waits(test_config)
        return test_config

    def _refuse_unappliable_execution_environments(
        self, test_config: TestConfig
    ) -> None:
        """Refuse execution environments the test's network environment cannot apply.

        The network environment's config class, read from the plugin registry
        as _build_network_environment reads it, says through its
        ``applies_execution_environments`` class attribute whether its run
        applies them. Every declared type is named, once. The ones on the network
        environment's ``incompatibility`` list, when it has one, are named as a
        separate group that cites the list. Of the others, a type with no
        registered execution environment config class, as
        _build_execution_environments looks it up, is named as an unknown type.
        The exception's context also carries the message under "errors", which
        ``panther config validate --explain`` lists as the fix.

        The check is only as good as the plugin registry: a network environment
        type with no registered config class is treated as applying execution
        environments, so nothing is refused, and an execution environment whose
        plugin module is not imported is named as unknown. An ExperimentBuilder
        used on its own leaves the registry as it finds it, which is empty until
        the plugin modules are imported. ConfigurationManager's constructor
        fills it, so its loads, which serve ``panther run`` and ``panther config
        validate``, refuse.

        Args:
            test_config: The built test.

        Raises:
            ConfigurationException: The test declares at least one execution
                environment and its network environment's config class sets
                ``applies_execution_environments`` to False.
        """
        # Each declared type once, in the order first declared
        declared = list(
            dict.fromkeys(entry.type for entry in test_config.execution_environment)
        )
        if not declared:
            return
        from panther.plugins.core.plugin_decorators import get_config_model

        network_type = test_config.network_environment.type
        config_class = get_config_model(network_type, "network_environment")
        if config_class is None or getattr(
            config_class, "applies_execution_environments", True
        ):
            return
        listed = list(
            getattr(test_config.network_environment, "incompatibility", None) or []
        )
        incompatible = [name for name in declared if name in listed]
        unappliable = [name for name in declared if name not in listed]
        known = [
            name
            for name in unappliable
            if get_config_model(name, "execution_environment") is not None
        ]
        unknown = [name for name in unappliable if name not in known]
        groups = []
        if incompatible:
            groups.append(
                f"{', '.join(incompatible)}, which the {network_type} network "
                "environment lists as incompatible (incompatibility: "
                f"{', '.join(listed)})"
            )
        if unappliable:
            names = [", ".join(known)] if known else []
            if len(unknown) == 1:
                names.append(f"an unknown type {unknown[0]!r}")
            elif unknown:
                names.append(
                    f"unknown types {', '.join(repr(name) for name in unknown)}"
                )
            groups.append(
                f"{', '.join(names)}, which the {network_type} network "
                "environment cannot apply"
            )
        message = (
            f"Test {test_config.name!r} declares execution environments "
            f"{', and '.join(groups)}: remove them from the test's "
            "execution_environment, or run it under docker_compose"
        )
        refusal = ConfigurationException(
            message=message,
            config_file="",
            field="execution_environment",
            validation_error=(
                f"{network_type} applies no execution environment; "
                f"declared: {', '.join(declared)}"
            ),
        )
        refusal.context["errors"] = [message]
        raise refusal

    def _warn_on_restarting_testers(self, test_config: TestConfig) -> None:
        """Warn about each tester of a Docker Compose test that Docker can restart.

        Only Docker Compose renders a service's restart_policy. Each tester
        whose built restart_policy is set and not ``no``, configured or its
        config class's default, is named once per build, on the panther.config
        logger and in the build context. The policy is still rendered as
        configured.

        Args:
            test_config: The built test; its services are read as built.
        """
        if test_config.network_environment.type != "docker_compose":
            return
        for service_name, service in test_config.services.items():
            implementation = service.implementation
            # A configured value is stored as its string; a class default may
            # stay an enum member, or be a value the compose template skips.
            implementation_type = getattr(
                implementation.type, "value", implementation.type
            )
            policy = getattr(service.restart_policy, "value", service.restart_policy)
            if (
                implementation_type != ImplementationType.TESTERS.value
                or not policy
                or policy == RestartPolicy.NO.value
            ):
                continue
            warning = (
                f"Test {test_config.name!r}: tester {service_name!r} "
                f"({implementation.name}) sets restart_policy {policy!r}, "
                "not 'no'. Docker Compose can restart it when it exits: its second "
                "pass re-runs setup, truncates the collected phase logs and takes "
                "the exited IUT's IP, the verdict comes from the last pass that "
                "started the test, and a restarting tester is never seen as exited"
            )
            logging.getLogger("panther.config").warning(warning)
            self.context.add_warning(warning)

    def _warn_on_short_waits(self, test_config: TestConfig) -> None:
        """Warn about each tester of a Docker Compose test that the wait can cut off.

        Under Docker Compose the wait step ends when the tester container exits,
        or at the test's steps.wait ceiling. Each tester whose built timeout is
        at or above the built steps.wait, configured or its config class's
        default, is named once per build, on the panther.config logger and in
        the build context: the test can be graded before that tester's compile
        and run finish. The values are used as configured.

        Args:
            test_config: The built test; its steps and services are read as built.
        """
        if test_config.network_environment.type != "docker_compose":
            return
        wait = test_config.steps.wait
        for service_name, service in test_config.services.items():
            implementation = service.implementation
            # A configured value is stored as its string; a class default may
            # stay an enum member.
            implementation_type = getattr(
                implementation.type, "value", implementation.type
            )
            if implementation_type != ImplementationType.TESTERS.value:
                continue
            timeout = service.timeout
            if not isinstance(timeout, int) or wait > timeout:
                continue
            warning = (
                f"Test {test_config.name!r}: tester {service_name!r} "
                f"({implementation.name}) has a timeout of {timeout} s, and the "
                f"test's steps.wait of {wait} s is not above it. The wait step "
                "ends at that ceiling, so the tester is not guaranteed to finish "
                "its compile and run before the test is graded: set steps.wait "
                "above the tester's timeout plus its compile time"
            )
            logging.getLogger("panther.config").warning(warning)
            self.context.add_warning(warning)

    @staticmethod
    def _hand_written_host_ports(services_dict: Mapping) -> Dict[str, Dict[int, str]]:
        """Return the host ports the test's services write under ``ports:``.

        Each mapping is read as the service model reads it, through
        ``read_port_mapping``, and its host port kept under the transport it
        publishes, as Docker Compose publishes one host port on TCP and UDP
        side by side. A ``ports`` value is read when it is a sequence or a set
        other than text, as the service model reads a list, a tuple, a set (YAML's
        ``!!set``) or a deque. A service body that is not a mapping, a
        ``ports`` value that is text, a mapping or None, and a port mapping
        that is not a string or that the model refuses are skipped: None loads
        as no ports, and TestConfig or the service model refuses each of the
        others by name. An iterator, which no YAML file loads, is not read
        either, as reading it would use it up before the model reads it: the
        model loads it, and a default may take one of its host ports.

        Args:
            services_dict: The test's services, keyed by service name.

        Returns:
            For ``"udp"`` and ``"tcp"``, each host port written by hand for
            that transport, mapped to the first service that writes it.
        """
        registry: Dict[str, Dict[int, str]] = {"udp": {}, "tcp": {}}
        for service_name, service_dict in services_dict.items():
            if not isinstance(service_dict, Mapping):
                continue
            ports = service_dict.get("ports")
            if not isinstance(ports, (Sequence, Set)) or isinstance(
                ports, (str, bytes)
            ):
                continue
            for port_mapping in ports:
                if not isinstance(port_mapping, str):
                    continue
                try:
                    host_port, _, transport = read_port_mapping(port_mapping)
                except ValueError:
                    # ServiceConfig.validate_ports refuses this mapping and
                    # names it
                    continue
                registry[transport].setdefault(host_port, service_name)
        return registry

    def _build_services_with_port_registry(
        self, services_dict: Any, auto_fix: bool
    ) -> Any:
        """Build services with port conflict prevention.

        With auto_fix, the registry of host ports taken in the test, kept per
        transport, starts with every host port a service writes by hand,
        before any default port is assigned, so a default never takes one on
        its own transport, whatever the order of the services. Each default
        assigned is added to it.

        Args:
            services_dict: The test's services value, normally a mapping of
                service names to service configurations. None (a bare
                ``services:`` key) is read as no services. Anything else that
                is not a mapping is returned unchanged, and so is each service
                body that is not a mapping, for TestConfig to reject.
            auto_fix: Whether to apply automatic fixes

        Returns:
            A dictionary of the built services, keyed by service name ({} for
            None), or the value unchanged when it is not a mapping.
        """
        # A bare 'services:' key holds no services
        if services_dict is None:
            return {}
        if not isinstance(services_dict, Mapping):
            return services_dict

        # Hand-written host ports are recorded before any default is assigned,
        # so a default never takes one, whatever the order of the services.
        # The registry is kept per transport: a default moves only off a port
        # its own transport already publishes.
        port_registry = (
            self._hand_written_host_ports(services_dict)
            if auto_fix
            else {"udp": {}, "tcp": {}}
        )
        seeded = sum(len(ports) for ports in port_registry.values())
        built_services = {}

        for service_name, service_dict in services_dict.items():
            if not isinstance(service_dict, Mapping):
                built_services[service_name] = service_dict
                continue
            # The service builder copies a dict body before it writes into it;
            # a body that is a mapping but not a dict is built from a dict copy
            if not isinstance(service_dict, dict):
                service_dict = dict(service_dict)
            # Pass port registry to the service builder for unique port assignment
            built_service = self._build_service_with_port_registry(
                service_dict, auto_fix, service_name, port_registry
            )
            built_services[service_name] = built_service

        # Logged only when a default was assigned, one list per transport
        if sum(len(ports) for ports in port_registry.values()) > seeded:
            self.logger.info(
                "Host ports taken in test (written by hand or assigned): "
                + "; ".join(
                    f"{transport} {ports}"
                    for transport, ports in port_registry.items()
                    if ports
                )
            )

        return built_services

    def _build_service_with_port_registry(
        self,
        service_dict: Dict[str, Any],
        auto_fix: bool,
        service_name: str,
        port_registry: Dict[str, Dict[int, str]],
    ) -> Any:
        """Build service configuration with port registry.

        Each error the service builder records, such as a missing
        implementation or protocol, is added to this builder's context,
        prefixed with the service name; _build_test refuses the test on it.
        A ValueError the service builder raises, such as a protocol parameter
        its schema refuses or a body its config class refuses, is added the
        same way, after the errors it recorded before it; its text is added
        once, though the service builder may also have recorded it. Each of
        them is also kept as a refusal of the service.

        Args:
            service_dict: Service configuration dictionary
            auto_fix: Whether to apply fixes
            service_name: Service name from the YAML key
            port_registry: Host ports already taken in this test, written by
                hand or assigned, by transport (``"udp"``, ``"tcp"``), each
                mapped to the service that holds it; updated in place

        Returns:
            Built ServiceConfig, or None when the service builder raised
        """
        service_builder = ServiceBuilder(self.plugin_dir)
        try:
            service = service_builder.build_with_port_registry(
                service_dict, auto_fix, service_name, port_registry
            )
            refusal = None
        except ValueError as error:
            service, refusal = None, error
        refused = [
            error
            for error in service_builder.context.errors
            if refusal is None or error not in str(refusal)
        ]
        if refusal is not None:
            refused.append(refusal)
        for error in refused:
            self.context.add_error(f"service {service_name!r}: {error}")
            self.context.refusals.append(
                ((*self.context.place, "services", service_name), error)
            )
        return service

    def _apply_test_fixes(self, test_dict: Dict[str, Any]) -> Dict[str, Any]:
        """Apply automatic fixes to test config.

        Args:
            test_dict: Test configuration dictionary

        Returns:
            Fixed configuration
        """
        # Ensure required fields
        if "name" not in test_dict:
            test_dict["name"] = "unnamed_test"
            self.context.add_fix("Added default test name")

        if "network_environment" not in test_dict:
            test_dict["network_environment"] = {"type": "docker_compose"}
            self.context.add_fix("Added default network environment")

        if "services" not in test_dict:
            test_dict["services"] = {}
            self.context.add_warning("Test has no services defined")

        return test_dict

    def _build_network_environment(self, env_dict: Any, test_name: str = "?") -> Any:
        """Build network environment configuration.

        Uses the schema registry to validate via the plugin-specific config class,
        then returns a dict so TestConfig can construct a NetworkEnvironmentConfig
        with extra="allow" (preserving plugin-specific fields). Each key the class
        does not declare adds an 'Unknown field' warning to the build context.

        Args:
            env_dict: Environment configuration mapping. Anything else is
                returned unchanged, and a mapping that names no type as a
                dict, for TestConfig to reject.
            test_name: The test's name, for the warnings.

        Returns:
            The validated environment configuration as a dict; a mapping that
            names no type as a dict, not validated; or the value
            unchanged when it is not a mapping.
        """
        if not isinstance(env_dict, Mapping):
            return env_dict
        if "type" not in env_dict:
            return dict(env_dict)

        env_type = env_dict["type"]

        # Schema registry lookup: validate via specific class, return dict
        try:
            from panther.plugins.core.plugin_decorators import get_config_model

            config_class = get_config_model(env_type, "network_environment")
            if config_class is not None:
                for field_name in config_class.check_extra_fields(
                    env_dict, context_label=f"network environment '{env_type}'"
                ):
                    self.context.add_warning(
                        f"Test {test_name!r}: Unknown field '{field_name}' in "
                        "network environment configuration"
                    )
                validated = config_class(**env_dict)
                return validated.model_dump()
        except ImportError:
            pass

        # Fallback to base class
        self.context.add_warning(
            f"Test {test_name!r}: No registered config schema for environment "
            f"type '{env_type}', using base NetworkEnvironmentConfig"
        )
        return env_dict

    def _build_execution_environments(
        self, env_entries: Any, test_name: str = "?"
    ) -> Any:
        """Build each execution environment entry of a test.

        Each entry is validated through the config class its plugin registered
        for its type, and returned as a dict (with the class's defaults filled
        in), so TestConfig can construct an ExecutionEnvironmentConfig with
        extra="allow" (preserving plugin-specific fields). Each key the class
        does not declare adds an 'Unknown field' warning to the build context.
        An entry whose type has no registered class is kept as given, with a
        warning. An entry whose ``enabled`` is false is left out, with an INFO
        line naming the test and the type, so no reader of the test sees it;
        an unregistered one adds no warning then.

        Args:
            env_entries: The test's execution_environment value, normally a
                list of entry dicts. Anything else is returned unchanged, for
                TestConfig to accept or reject.
            test_name: The test's name, for the warnings and for the line
                naming a left-out entry.

        Returns:
            The enabled entries, each registered one replaced by its validated
            dict.

        Raises:
            pydantic.ValidationError: If an entry does not satisfy its class,
                or an unregistered entry's ``enabled`` is not a boolean.
        """
        if not isinstance(env_entries, list):
            return env_entries

        from panther.plugins.core.plugin_config_resolver import (
            get_plugin_config_resolver,
        )

        # The resolver imports the type's config_schema module when no plugin
        # module has registered it yet, so a builder used before any plugin
        # import still fills the plugin's defaults.
        resolver = get_plugin_config_resolver()
        built = []
        for position, entry in enumerate(env_entries):
            env_type = entry.get("type") if isinstance(entry, dict) else None
            if not isinstance(env_type, str):
                built.append(entry)
                continue
            config_class = resolver.resolve_environment_config_class(
                env_type, "execution_environment"
            )
            if config_class is None:
                validated = entry
                enabled = TypeAdapter(
                    bool,
                    config=ConfigDict(
                        title=f"execution environment '{env_type}' enabled"
                    ),
                ).validate_python(entry.get("enabled", True))
            else:
                for field_name in config_class.check_extra_fields(
                    entry, context_label=f"execution environment '{env_type}'"
                ):
                    self.context.add_warning(
                        f"Test {test_name!r}: Unknown field '{field_name}' in "
                        "execution environment configuration"
                    )
                with self.context.building("execution_environment", position):
                    validated = config_class(**entry).model_dump()
                enabled = validated["enabled"]
            if not enabled:
                self.logger.info(
                    "Test '%s' leaves out its execution environment '%s': it sets "
                    "enabled to false",
                    test_name,
                    env_type,
                )
                continue
            if config_class is None:
                self.context.add_warning(
                    f"Test {test_name!r}: No registered config schema for "
                    f"execution environment type '{env_type}', using base "
                    "ExecutionEnvironmentConfig"
                )
            built.append(validated)
        return built


class ServiceBuilder(BaseBuilder):
    """Builder for service configurations with field preservation."""

    @staticmethod
    def _own_body(service_dict: Any) -> Any:
        """Copy the parts of a service's body that the build writes into.

        Args:
            service_dict: The service's body, as given.

        Returns:
            A shallow copy of a mapping, with a copy of its protocol when that
            is a mapping, each as a dict; any other body as given.
        """
        if not isinstance(service_dict, Mapping):
            return service_dict
        body = dict(service_dict)
        if isinstance(body.get("protocol"), Mapping):
            body["protocol"] = dict(body["protocol"])
        return body

    def build(
        self,
        service_dict: Dict[str, Any],
        auto_fix: bool = True,
        service_name: str = None,
    ) -> ServiceConfig:
        """Build service configuration preserving all fields.

        Args:
            service_dict: Service configuration dictionary; it, and a
                protocol in it, are not modified
            auto_fix: Whether to apply automatic fixes
            service_name: Service name from the YAML key

        Returns:
            Built ServiceConfig
        """
        self.reset_context()
        service_dict = self._own_body(service_dict)

        # If no explicit name is provided in the service_dict, use the service_name from the YAML key
        if "name" not in service_dict and service_name:
            service_dict["name"] = service_name
            self.context.add_fix(f"Added service name '{service_name}' from YAML key")

        # Apply fixes if enabled
        if auto_fix:
            service_dict = self._apply_auto_fixes(service_dict)

        # Resolve typed config class and extract plugin-specific fields
        # An implementation or protocol that is not a mapping reaches the config
        # class as written; the class names the field when it refuses the value
        config_class = ServiceConfig
        extra_impl_fields = {}
        own_protocol = service_dict.get("protocol")
        if isinstance(service_dict.get("implementation"), Mapping):
            config_class, extra_impl_fields = (
                self._build_implementation_and_resolve_class(service_dict)
            )

        if isinstance(service_dict.get("protocol"), Mapping):
            # One taken from the implementation has to name its role
            service_dict["protocol"] = self._build_protocol(
                service_dict["protocol"],
                fill_role=service_dict["protocol"] is own_protocol,
            )

        # After the protocol, whose parameters are refused before its version
        if isinstance(service_dict.get("implementation"), Mapping):
            extra_impl_fields.update(
                self._load_service_version(service_dict, config_class)
            )

        # Extra implementation fields become top-level on typed subclass
        service_dict.update(extra_impl_fields)

        # Warn about unknown service-level fields
        # Exclude 'name' — injected by builder from YAML key, not a declared ServiceConfig field
        # and a version merged below its class's fields: the plugin reads it
        for field_name in config_class.check_extra_fields(
            service_dict,
            context_label=f"service '{service_dict.get('name', '?')}'",
            exclude={"name"} | ({"version"} & extra_impl_fields.keys()),
        ):
            self.context.add_warning(
                f"Unknown field '{field_name}' in service configuration"
            )

        # Create typed service config
        try:
            service = config_class(**service_dict)
        except Exception as e:
            self.context.add_error(str(e))
            raise ValueError(f"Failed to build service configuration: {e}")
        service._default_version_note = self.context.default_version_note

        if auto_fix:
            self._assign_default_port(service, service_name, None)
        return service

    def build_with_port_registry(
        self,
        service_dict: Dict[str, Any],
        auto_fix: bool = True,
        service_name: str = None,
        port_registry: Optional[Dict[str, Dict[int, str]]] = None,
    ) -> ServiceConfig:
        """Build service configuration with port conflict prevention.

        Args:
            service_dict: Service configuration dictionary; it, and a
                protocol in it, are not modified
            auto_fix: Whether to apply automatic fixes
            service_name: Service name from the YAML key
            port_registry: Host ports already taken in the test, by transport
                (``"udp"``, ``"tcp"``), each mapped to the service that holds
                it; updated in place

        Returns:
            Built ServiceConfig
        """
        self.reset_context()
        service_dict = self._own_body(service_dict)

        # If no explicit name is provided in the service_dict, use the service_name from the YAML key
        if "name" not in service_dict and service_name:
            service_dict["name"] = service_name
            self.context.add_fix(f"Added service name '{service_name}' from YAML key")

        # Apply fixes if enabled
        if auto_fix:
            service_dict = self._apply_auto_fixes(service_dict)

        # Resolve typed config class and extract plugin-specific fields
        # An implementation or protocol that is not a mapping reaches the config
        # class as written; the class names the field when it refuses the value
        config_class = ServiceConfig
        extra_impl_fields = {}
        own_protocol = service_dict.get("protocol")
        if isinstance(service_dict.get("implementation"), Mapping):
            config_class, extra_impl_fields = (
                self._build_implementation_and_resolve_class(service_dict)
            )

        if isinstance(service_dict.get("protocol"), Mapping):
            # One taken from the implementation has to name its role
            service_dict["protocol"] = self._build_protocol(
                service_dict["protocol"],
                fill_role=service_dict["protocol"] is own_protocol,
            )

        # After the protocol, whose parameters are refused before its version
        if isinstance(service_dict.get("implementation"), Mapping):
            extra_impl_fields.update(
                self._load_service_version(service_dict, config_class)
            )

        # Extra implementation fields become top-level on typed subclass
        service_dict.update(extra_impl_fields)

        # Warn about unknown service-level fields
        # Exclude 'name' — injected by builder from YAML key, not a declared ServiceConfig field
        # and a version merged below its class's fields: the plugin reads it
        for field_name in config_class.check_extra_fields(
            service_dict,
            context_label=f"service '{service_dict.get('name', '?')}'",
            exclude={"name"} | ({"version"} & extra_impl_fields.keys()),
        ):
            self.context.add_warning(
                f"Unknown field '{field_name}' in service configuration"
            )

        # Create typed service config
        try:
            service = config_class(**service_dict)
        except Exception as e:
            self.context.add_error(str(e))
            raise ValueError(f"Failed to build service configuration: {e}")
        service._default_version_note = self.context.default_version_note

        # A port-less service gets its protocol's default port, unique in the test
        if auto_fix:
            self._assign_default_port(service, service_name, port_registry)
        return service

    def _assign_default_port(
        self,
        service: ServiceConfig,
        service_name: Optional[str],
        port_registry: Optional[Dict[str, Dict[int, str]]],
    ) -> None:
        """Give a built service with no ports its protocol's default port.

        The default moves only past the ports taken on its own transport, so
        it may share a number with a port of the other transport, which
        Docker Compose publishes side by side.

        Args:
            service: Built service configuration, updated in place
            service_name: Service name from the YAML key
            port_registry: Host ports already taken in the test, by transport,
                each mapped to the service that holds it, or ``None`` when
                ports are not tracked across services
        """
        taken = None
        if port_registry is not None:
            transport = service.protocol.get_transport() or "tcp"
            taken = port_registry.setdefault(transport, {})
        port = service.ensure_server_has_ports(taken, service_name)
        if port is not None:
            self.context.add_fix(
                f"Assigned port {port} to {service.protocol.name} "
                f"{service.protocol.role} '{service_name}'"
            )

    def _apply_auto_fixes(self, service_dict: Dict[str, Any]) -> Dict[str, Any]:
        """Apply automatic fixes to service config.

        A missing implementation or protocol is recorded as a context error
        and filled in with the name 'unknown', so the service still builds;
        ExperimentBuilder refuses the test on that error.

        Args:
            service_dict: Service configuration dictionary

        Returns:
            Fixed configuration
        """
        # Fix missing implementation
        if "implementation" not in service_dict:
            self.context.add_error("Missing implementation configuration")
            service_dict["implementation"] = {"name": "unknown", "type": "iut"}

        # Fix missing protocol
        if "protocol" not in service_dict:
            self.context.add_error("Missing protocol configuration")
            service_dict["protocol"] = {"name": "unknown", "role": "server"}

        # An empty YAML 'ports:' key means no ports; the default port follows the build
        if "ports" in service_dict and service_dict["ports"] is None:
            del service_dict["ports"]
            self.context.add_fix("Treated empty 'ports' as no port mappings")

        return service_dict

    def _build_implementation_and_resolve_class(
        self, service_dict: Dict[str, Any]
    ) -> Tuple[Type, Dict[str, Any]]:
        """Extract implementation fields and resolve typed service config class.

        A protocol written under the implementation takes the place of the
        service's own here, before anything reads the protocol, unless the
        service's own is no mapping: that value is left to be refused. The
        protocol's name then gets the spelling that PANTHER knows it by.

        Args:
            service_dict: Full service configuration dictionary (mutated in place
                to set ``service_dict["implementation"]``, from the
                implementation ``service_dict["protocol"]``, and the
                protocol's name)

        Returns:
            Tuple of (config_class, extra_impl_fields)
        """
        from ..models.service import ImplementationConfig
        from ..utils.field_partition import partition_fields

        impl_dict = service_dict.get("implementation", {})
        implementation_data, extra_fields = partition_fields(
            impl_dict, ImplementationConfig
        )

        # Ensure required fields
        if "name" not in implementation_data:
            implementation_data["name"] = "unknown"
            self.context.add_error("Implementation missing name")

        if "type" not in implementation_data:
            implementation_data["type"] = "iut"
            self.context.add_fix("Added default implementation type")

        service_dict["implementation"] = implementation_data

        if "protocol" in extra_fields:
            nested_protocol = extra_fields.pop("protocol")
            if isinstance(service_dict.get("protocol", {}), Mapping):
                # A copy: what the build fills in stays out of the caller's dict
                service_dict["protocol"] = (
                    dict(nested_protocol)
                    if isinstance(nested_protocol, Mapping)
                    else nested_protocol
                )

        self._spell_protocol_name(service_dict)

        # Resolve typed config class
        config_class = ServiceConfig
        impl_name = implementation_data.get("name")
        # An ImplementationType member is passed as its value, the type the
        # resolver picks the plugin's registered type by
        impl_type = implementation_data.get("type", "iut")
        impl_type = str(getattr(impl_type, "value", impl_type))

        protocol_data = service_dict.get("protocol", {})
        protocol_name = (
            protocol_data.get("name")
            if isinstance(protocol_data, Mapping)
            else getattr(protocol_data, "name", None)
        )

        if impl_name:
            try:
                from panther.plugins.core.plugin_config_resolver import (
                    get_plugin_config_resolver,
                )

                resolver = get_plugin_config_resolver()
                resolved = resolver.resolve_service_config_class(
                    impl_type, protocol_name or "", impl_name
                )
                if resolved:
                    config_class = resolved
            except Exception as e:
                # The service then builds with the plain ServiceConfig, its
                # plugin fields unchecked; say so, since this builder's
                # warnings are not kept past the service
                warning = f"Could not resolve config class for {impl_name}: {e}"
                self.logger.warning(warning)
                self.context.add_warning(warning)

        return config_class, extra_fields

    @staticmethod
    def _spell_protocol_name(service_dict: Dict[str, Any]) -> None:
        """Give a service's protocol name the letter case PANTHER knows it by.

        A configuration may write ``QUIC`` for ``quic``. The check of the
        protocol's parameters, its default port and the paths of a run, also
        those inside containers, need the exact name.

        It is the spelling of the plugin's folder of command templates or, when
        no such folder has the name in any letter case, of the registered
        protocol. A name that neither has, or that differs from two folders or
        from two protocols in letter case alone, stays as it is written.

        Args:
            service_dict: The service's body, its implementation built. The name
                is written into a dict protocol, which is the build's own copy,
                or into a copy of a ProtocolConfig.
        """
        from panther.plugins.core.plugin_decorators import get_protocol_plugins
        from panther.plugins.services.command_templates import (
            protocols_with_command_templates,
        )

        protocol = service_dict.get("protocol")
        if isinstance(protocol, dict):
            written = protocol.get("name")
        elif isinstance(protocol, ProtocolConfig):
            written = protocol.name
        else:
            return
        implementation = service_dict["implementation"]
        impl_name, impl_type = implementation["name"], implementation["type"]
        impl_type = getattr(impl_type, "value", impl_type)
        # Any other value is left for the config class to refuse
        if not all(isinstance(text, str) for text in (written, impl_name, impl_type)):
            return

        known = protocols_with_command_templates(impl_type, impl_name)
        if written.lower() not in (folder.lower() for folder in known):
            known = [
                registered["name"]
                for _, registered in get_protocol_plugins().values()
                if isinstance(registered["name"], str)
            ]
        name = spell_as_listed(written, known)
        if isinstance(protocol, dict):
            protocol["name"] = name
        elif name != written:
            service_dict["protocol"] = protocol.model_copy(update={"name": name})

    def _load_service_version(
        self, service_dict: Dict[str, Any], config_class: type
    ) -> Dict[str, Any]:
        """Load the version file a service runs, its own settings merged over it.

        The file is the one ``protocol.version`` names or, when the version is
        missing, null or empty, the one :meth:`_default_version` picks, whose
        name is then written into the service's protocol: the image's commit,
        dependencies and tag, and the run command, all follow that name.

        A service's own settings are its ``implementation.version_config`` and,
        over it, its ``version:`` block. They are merged over the file, their
        values winning, into ``implementation.version_config`` and, for a
        plugin with a typed version or a block, into the service's ``version``.
        A ``version_config`` counts as the service's own when no version is
        named or when its ``version`` is the one named, as in a saved
        configuration; any other is replaced by the file's settings, with a
        warning unless it is empty. The settings that name and build the image
        stay the file's. Without either, ``version_config`` stays unset and the
        plugin factory attaches the registered one.

        A ``version_config`` that is no mapping is left for the config class to
        refuse. Such a ``version`` is not applied, and a warning says so; only
        when no version is named does a typed plugin's config class refuse it.

        Without a version file for the protocol, or with a version that is not
        text, only a config class with a ``VERSION_CLASS`` loads its version,
        which then replaces the block. A version that cannot be loaded gives a
        warning, and the service keeps what it wrote.

        Args:
            service_dict: The service's body, its implementation and protocol
                built; the implementation is updated in place, a default
                version is written into a copy of the protocol, and a
                ``version`` that says nothing or is not applied is taken out.
            config_class: The service's config class.

        Returns:
            The service's ``version``, under that key, or nothing when the
            service keeps what it wrote or its config class's default.

        Raises:
            ValueError: If the plugin has no start command for the protocol, or
                has version files and none it can use for the version named, or
                none to take when none is named.
        """
        implementation = service_dict["implementation"]
        impl_name = implementation["name"]
        protocol = service_dict.get("protocol")
        if isinstance(protocol, Mapping):
            protocol_name, version = protocol.get("name"), protocol.get("version")
        else:
            protocol_name = getattr(protocol, "name", None)
            version = getattr(protocol, "version", None)
        # Any other value, such as 0, is left for the config class to refuse
        named = version is not None and version != ""
        files, folders = _version_files(config_class, protocol_name)
        self._refuse_protocol_without_templates(
            implementation, config_class, protocol_name, files, folders
        )
        written = service_dict.get("version")
        block = written if isinstance(written, Mapping) else {}

        chosen_because = None
        if named:
            self._refuse_unusable_version(
                version, impl_name, config_class, protocol_name, files, folders
            )
        else:
            version, chosen_because = self._default_version(
                impl_name,
                config_class,
                protocol_name,
                files,
                folders,
                block.get("version"),
            )
            if version and isinstance(protocol, ProtocolConfig):
                service_dict["protocol"] = protocol.model_copy(
                    update={"version": version}
                )
            elif version and isinstance(protocol, Mapping):
                service_dict["protocol"] = {**protocol, "version": version}

        file = files.get(version) if isinstance(version, str) else None
        typed = getattr(config_class, "VERSION_CLASS", None) is not None
        attached = implementation.get("version_config")
        has_config = isinstance(attached, Mapping)
        own = (
            attached
            if has_config and (not named or attached.get("version") == version)
            else {}
        )

        loaded = settings = None
        try:
            if typed and version:
                loaded = config_class.load_version(
                    protocol_version_override=version, protocol_name=protocol_name
                )
            if file is not None and (block or has_config or not named):
                settings = _read_version_file(file)
        except Exception as e:
            warning = f"Could not load version for {impl_name}: {e}"
            self.logger.warning(warning)
            self.context.add_warning(warning)
            return {}

        if chosen_because:
            text = (
                f"Service {service_dict.get('name', '?')!r} names no "
                f"protocol.version: {impl_name} runs {version}, {chosen_because}"
            )
            # A run sets up its log only after the load: it logs the line again
            self.context.default_version_note = DefaultVersionNote(
                text, LoggerFactory.shows_on_console(self.logger, logging.INFO)
            )
            self.logger.info("%s", text)
        if file is None:
            return {"version": loaded} if loaded else {}

        unused = []
        if has_config and attached and not own:
            other = attached.get("version")
            names = f"names {other!r}" if other else "names no version"
            unused.append(
                f"implementation.version_config {names} and is not applied; "
                f"protocol.version names {version!r}"
            )
        if written is None or isinstance(written, Mapping):
            if not block:
                service_dict.pop("version", None)
        elif named or not typed:
            runs = (
                "protocol.version names the version"
                if named
                else f"{impl_name} runs {version}"
            )
            unused.append(f"version: is no mapping and is not applied; {runs}")
            del service_dict["version"]
        else:
            # The default must not hide a value the config class refuses
            return {}
        for what in unused:
            warning = f"Service {service_dict.get('name', '?')!r}: its {what}"
            self.logger.warning(warning)
            self.context.add_warning(warning)

        if block or has_config:
            changed = {}
            for part, where in (
                (own, "implementation.version_config"),
                (block, "version: block"),
            ):
                changed = deep_merge(
                    changed,
                    self._without_image_settings(
                        part, where, service_dict, file, settings
                    ),
                )
            merged = deep_merge(settings, changed)
            if attached is None or has_config:
                implementation["version_config"] = merged
            if block and not typed:
                # No declared field reads it, but the service shows what it runs
                return {"version": merged}
            if loaded and changed:
                # Validated again by the config class, which names the service
                loaded = deep_merge(loaded.model_dump(), changed)
        return {"version": loaded} if loaded else {}

    def _refuse_protocol_without_templates(
        self,
        implementation: Mapping,
        config_class: type,
        protocol_name: Any,
        files: Dict[str, Path],
        folders: List[str],
    ) -> None:
        """Refuse a protocol that the plugin has no start command templates for.

        Only a plugin that says that it cannot start without them is asked: its
        config class sets ``RENDERS_PROTOCOL_TEMPLATES`` to True, itself and not
        through a base class, whose plugin has other folders. Any other plugin
        may make its command in another way. A protocol with no name is refused
        for that alone, and a plugin without any such folder has no protocol to
        name instead.

        Args:
            implementation: The service's implementation, built.
            config_class: The service's config class.
            protocol_name: The name of the service's protocol, as configured.
            files: The plugin's version files for the protocol, by name.
            folders: The protocols the plugin has a folder of version files for.

        Raises:
            ValueError: If the protocol is refused; the message names it, the
                protocols that the plugin has templates for and, if it has
                version files, the versions that can be used. The caller names
                the service.
        """
        if (
            not vars(config_class).get("RENDERS_PROTOCOL_TEMPLATES")
            or not isinstance(protocol_name, str)
            or not protocol_name
            or self.context.has_errors()
        ):
            return
        from panther.plugins.services.command_templates import (
            command_template_folder,
            protocols_with_command_templates,
        )

        impl_name, impl_type = implementation["name"], implementation["type"]
        impl_type = str(getattr(impl_type, "value", impl_type))
        if os.path.isdir(command_template_folder(impl_type, protocol_name, impl_name)):
            return
        served = protocols_with_command_templates(impl_type, impl_name)
        if not served:
            return
        unbuildable = getattr(config_class, "UNBUILDABLE_VERSIONS", ())
        usable = ", ".join(sorted(set(files) - set(unbuildable)))
        refusal = (
            f"{impl_name} has no start command for protocol {protocol_name!r}, only "
            f"for {', '.join(served)}; correct the protocol's name"
        )
        if files or folders:
            refusal += "; " + self._offered_versions(usable, files, folders)
        raise ValueError(refusal)

    def _refuse_unusable_version(
        self,
        version: Any,
        impl_name: str,
        config_class: type,
        protocol_name: Any,
        files: Dict[str, Path],
        folders: List[str],
    ) -> None:
        """Refuse a named version that the plugin has no usable version file for.

        A plugin with no version file at all refuses none, and a version that
        is not text is left for the config class, which refuses it.

        Args:
            version: The service's ``protocol.version``.
            impl_name: The implementation's name.
            config_class: The service's config class; it can name versions
                whose image cannot be built in ``UNBUILDABLE_VERSIONS``.
            protocol_name: The name of the service's protocol, as configured.
            files: The plugin's version files for the protocol, by name.
            folders: The protocols the plugin has a folder of version files for.

        Raises:
            ValueError: If the version is refused; the message names it and
                the versions that can be used. The caller names the service.
        """
        if not isinstance(version, str) or not (files or folders):
            return
        unbuildable = getattr(config_class, "UNBUILDABLE_VERSIONS", ())
        usable = ", ".join(sorted(set(files) - set(unbuildable)))
        if version in files and version in unbuildable:
            raise ValueError(
                f"protocol.version {version!r}: the {impl_name} image cannot be "
                f"built for it, because the {impl_name} project's repository does "
                f"not have the commit its version file names; "
                f"{usable or 'none of its version files'} can be built"
            )
        if version not in files:
            raise ValueError(
                f"protocol.version {version!r}: {impl_name} has no version file of "
                f"that name for protocol {protocol_name}; "
                + self._offered_versions(usable, files, folders)
            )

    @staticmethod
    def _offered_versions(
        usable: str, files: Dict[str, Path], folders: List[str]
    ) -> str:
        """Say which versions a plugin has files for, for a refusal's message.

        Args:
            usable: The usable versions of the service's protocol, joined.
            files: The plugin's version files for the protocol, by name.
            folders: The protocols the plugin has a folder of version files for.

        Returns:
            The versions, that none of the files for this protocol can be built,
            or, without such a file, the protocols that have one.
        """
        if usable:
            return f"available versions: {usable}"
        if files:
            return "none of its version files can be built"
        return f"it has version files for {', '.join(folders)} only"

    def _default_version(
        self,
        impl_name: str,
        config_class: type,
        protocol_name: Any,
        files: Dict[str, Path],
        folders: List[str],
        block_version: Any,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Pick the version of a service whose protocol names none.

        It is the default version that the registered protocol of that name,
        whatever the letter case, declares or, when it declares none, no plugin
        registers the protocol or the plugin has no usable file for it, the
        plugin's only version file for the protocol. A plugin with several
        files is not given one of them, even when only one can be built.

        Args:
            impl_name: The implementation's name.
            config_class: The service's config class.
            protocol_name: The name of the service's protocol, as configured.
            files: The plugin's version files for the protocol, by name.
            folders: The protocols the plugin has a folder of version files for.
            block_version: The version that the service's ``version:`` block
                names, or None. It picks no version file and builds no image, so
                a refusal says that it does not stand for ``protocol.version``.

        Returns:
            The version and why it is this one, for the line that announces it.
            Both are None for a plugin with no version file, for a service that
            is refused already because its protocol has no name, and when no
            registered protocol declares a default version, as before plugin
            discovery: no ``protocol.version`` is written then, and a plugin
            with a typed version runs its config class's own default.

        Raises:
            ValueError: If there is no default version, or the plugin has no
                usable file for it, and the plugin does not have exactly one
                file, which can be built. Without a default version the message
                names the protocols that have one, for a misspelt name.
        """
        if not (files or folders) or self.context.has_errors():
            return None, None
        from panther.plugins.core.plugin_decorators import get_protocol_plugins

        defaults: Dict[str, str] = {}
        for _, protocol in get_protocol_plugins().values():
            name, declared = protocol["name"], protocol.get("default_version")
            if declared and isinstance(name, str):
                defaults.setdefault(name.lower(), declared)
        if not defaults:
            return None, None
        default = defaults.get(protocol_name.lower())
        unbuildable = getattr(config_class, "UNBUILDABLE_VERSIONS", ())
        usable = sorted(set(files) - set(unbuildable))
        if default in usable:
            return default, f"the default version of protocol {protocol_name}"
        if len(files) == 1 and usable:
            return usable[0], "its only version file"
        if default:
            raise ValueError(
                f"no protocol.version is set, and {impl_name} has no version file "
                f"for {default}, the default version of protocol {protocol_name}; "
                + self._offered_versions(", ".join(usable), files, folders)
            )
        unset = "no protocol.version is set"
        if block_version:
            unset += f" (the {block_version!r} of the version: block does not count)"
        advice = "correct the protocol's name"
        if usable:
            advice += " or set protocol.version"
        if len(files) > 1:
            reason = f"{impl_name} has several version files"
            if len(usable) < len(files):
                reason += ", not all of which can be built"
        elif files:
            reason = f"{impl_name} has just one version file, which cannot be built"
        else:
            reason = f"{impl_name} has no version file for it"
        raise ValueError(
            f"{unset}, protocol {protocol_name!r} has no default version (the "
            f"registered protocols that have one are {', '.join(sorted(defaults))}), "
            f"and {reason}; {advice}; "
            + self._offered_versions(", ".join(usable), files, folders)
        )

    def _without_image_settings(
        self,
        written: Mapping,
        where: str,
        service_dict: Dict[str, Any],
        file: Path,
        settings: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Return a copy of a service's own version settings without the image's.

        The image is named after the version file, and built from its commit
        and dependencies. A warning names each of these that the service sets
        to another value; a saved configuration repeats the file's, which is
        not worth one. A key left empty where the file holds a mapping is left
        out too, at any depth: it says nothing, as an empty block does.

        Args:
            written: The settings the service writes.
            where: The key they stand under, for the warning.
            service_dict: The service's body, for its name.
            file: The version file.
            settings: What the version file holds.

        Returns:
            The settings, without the version, the commit and the dependencies.
            They share no value with what the service writes, which a YAML alias
            can also give to another service.
        """
        for key in _IMAGE_SETTINGS:
            # An empty value and a missing key both mean none
            if key in written and (written[key] or None) != (settings.get(key) or None):
                warning = (
                    f"Service {service_dict.get('name', '?')!r}: the {key} in its "
                    f"{where} is not applied; its image takes the {key} of the "
                    f"version file {file.name}"
                )
                self.logger.warning(warning)
                self.context.add_warning(warning)
        return _set_values(
            {
                key: value
                for key, value in written.items()
                if key not in _IMAGE_SETTINGS
            },
            settings,
        )

    def _build_protocol(
        self, proto_dict: Dict[str, Any], fill_role: bool = True
    ) -> Dict[str, Any]:
        """Build protocol configuration.

        Args:
            proto_dict: Protocol dictionary
            fill_role: Whether a missing role becomes ``server``; otherwise it
                is left out, for the config class to refuse

        Returns:
            Built protocol dict

        Raises:
            ValueError: If a protocol parameter does not match the registered
                protocol's config schema
        """
        # Ensure required fields
        if "name" not in proto_dict:
            proto_dict["name"] = "unknown"
            self.context.add_error("Protocol missing name")

        if fill_role and "role" not in proto_dict:
            proto_dict["role"] = "server"
            self.context.add_fix("Added default protocol role")

        # Fix client target
        if proto_dict.get("role") == "client" and not proto_dict.get("target"):
            self.context.add_warning("Client service missing target")

        # Warn about unknown fields
        extra_fields = ProtocolConfig.check_extra_fields(
            proto_dict, context_label="protocol"
        )
        for field_name in extra_fields:
            self.context.add_warning(
                f"Unknown field '{field_name}' in protocol configuration"
            )

        self._check_protocol_params(proto_dict, extra_fields)

        return proto_dict

    def _check_protocol_params(
        self, proto_dict: Dict[str, Any], extra_fields: List[str]
    ) -> None:
        """Check protocol-specific parameters against the protocol's schema.

        The registered protocol's ``config_schema`` maps each parameter to a
        JSON schema; parameters it does not name are not checked.

        Args:
            proto_dict: Protocol dictionary
            extra_fields: Fields of ``proto_dict`` that ProtocolConfig does
                not declare

        Raises:
            ValueError: If a parameter does not match its schema entry
        """
        if not extra_fields:
            return

        from panther.plugins.core.plugin_decorators import get_protocol_by_name

        from .validators import SchemaValidator

        protocol_name = proto_dict["name"]
        metadata = get_protocol_by_name(protocol_name)
        schema = metadata.get("config_schema") if metadata else None
        if not schema:
            return

        params = {name: proto_dict[name] for name in extra_fields}
        result = SchemaValidator().validate_against_schema(
            params, {"type": "object", "properties": schema}
        )
        if not result.is_valid:
            details = "; ".join(f"{e.field}: {e.message}" for e in result.errors)
            raise ValueError(
                f"Invalid parameter for protocol '{protocol_name}': {details}"
            )


class GlobalConfigBuilder(BaseBuilder):
    """Builder for global configuration with environment variable resolution."""

    def build(
        self, config_dict: Dict[str, Any], resolve_env: bool = True
    ) -> GlobalConfig:
        """Build global configuration.

        Each undeclared key, at the top level or inside a section, adds an
        'Unknown field' warning to the build context; the load goes on.

        Args:
            config_dict: Configuration dictionary
            resolve_env: Whether to resolve environment variables

        Returns:
            Built GlobalConfig

        Raises:
            ValueError: If the GlobalConfig cannot be built from the dictionary,
                or if an environment variable sets a value in a section that is
                malformed.
        """
        self.reset_context()
        self.logger.info("Building global configuration")

        # Apply environment variables if requested
        if resolve_env:
            config_dict = self._resolve_environment_variables(config_dict)

        config_dict = self._apply_defaults(config_dict)

        # Warn about unknown global config fields
        for field_name in GlobalConfig.check_extra_fields(
            config_dict, context_label="global config"
        ):
            self.context.add_warning(
                f"Unknown field '{field_name}' in global configuration"
            )
        self._warn_on_nested_extra_fields(GlobalConfig, config_dict)

        # Create GlobalConfig
        try:
            global_config = GlobalConfig(**config_dict)

            return global_config
        except Exception as e:
            self.context.add_error(str(e))
            raise ValueError(f"Failed to build global configuration: {e}")

    def _warn_on_nested_extra_fields(
        self,
        model_cls: Type[BaseConfig],
        config_dict: Dict[str, Any],
        prefix: str = "",
    ) -> None:
        """Warn on each undeclared key inside the global configuration's sections.

        Every field whose type is a config model (or an Optional of one) and
        whose value is a mapping is a section, walked at any depth. Each key
        its model does not declare adds one 'Unknown field' warning to the
        build context, and the 'panther.config' logger logs one line per
        section. The sections in ``_NESTED_EXTRA_SKIP`` are not walked. A
        load never fails here.

        Args:
            model_cls: The config model ``config_dict`` is read as.
            config_dict: The mapping, with the model defaults merged in, which
                hold declared keys only.
            prefix: The dotted path of ``config_dict`` in the global
                configuration followed by a dot, empty at the top level.
        """
        for name, field in model_cls.model_fields.items():
            path = f"{prefix}{name}"
            section_cls = _section_model(field.annotation)
            value = config_dict.get(name)
            if (
                section_cls is None
                or not isinstance(value, dict)
                or path in _NESTED_EXTRA_SKIP
            ):
                continue
            for field_name in section_cls.check_extra_fields(
                value, context_label=f"global config section '{path}'"
            ):
                self.context.add_warning(
                    f"Unknown field '{field_name}' in global configuration "
                    f"section '{path}'"
                )
            self._warn_on_nested_extra_fields(section_cls, value, prefix=f"{path}.")

    def _resolve_environment_variables(
        self, config_dict: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Resolve environment variables in configuration.

        Args:
            config_dict: Configuration dictionary

        Returns:
            Configuration with environment variables resolved

        Raises:
            ValueError: If a variable sets a value in a section that GlobalConfig
                refuses as it is, which the value would hide.
        """
        import os

        # Environment variable mappings
        env_mappings = {
            "PANTHER_LOG_LEVEL": "logging.level",
            "PANTHER_OUTPUT_DIR": "paths.output_dir",
            "PANTHER_PLUGIN_DIR": "paths.plugin_dir",
            "PANTHER_BUILD_IMAGES": "docker.force_build_docker_image",
            "PANTHER_FAST_FAIL": "fast_fail.enabled",
            "PANTHER_LOG_COLORS": "logging.enable_colors",
            "PANTHER_METRICS_ENABLED": "observers.metrics.enabled",
        }

        from ..utils.merge import dot_notation_update

        for env_var, config_path in env_mappings.items():
            env_value = os.environ.get(env_var)
            if env_value is not None:
                refused = refused_section(config_dict, config_path)
                if refused:
                    message = (
                        f"Global configuration {refused}, for {env_var} to set "
                        f"'{config_path}'"
                    )
                    self.context.add_error(message)
                    raise ValueError(message)
                try:
                    dot_notation_update(config_dict, config_path, env_value)
                    self.context.add_fix(f"Applied {env_var} to {config_path}")
                except Exception as e:
                    self.context.add_warning(f"Failed to apply {env_var}: {e}")

        return config_dict

    def _apply_defaults(self, config_dict: Dict[str, Any]) -> Dict[str, Any]:
        """Apply default values to global config using Pydantic model defaults.

        Args:
            config_dict: Configuration dictionary

        Returns:
            Configuration with defaults from GlobalConfig model
        """
        from ..models.global_config import GlobalConfig

        # Create a default GlobalConfig instance to extract defaults
        default_global_config = GlobalConfig()

        # Convert to dictionary to get all default values
        defaults = default_global_config.model_dump()

        # Note: Applied Pydantic model defaults for GlobalConfig

        # Merge with defaults (user config takes precedence)
        from ..utils.merge import deep_merge

        return deep_merge(defaults, config_dict)
