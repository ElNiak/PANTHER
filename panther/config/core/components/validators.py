"""Configuration validators for the unified system."""

import logging
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from itertools import chain
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from pydantic import ValidationError as PydanticValidationError

from panther.core.utils.logging_mixin import LoggerMixin

from ..base import BaseConfig

logger = logging.getLogger(__name__)


class ValidationError:
    """Validation error details."""

    def __init__(self, field: str, message: str, severity: str = "error"):
        """Initialize validation error."""
        self.field = field
        self.message = message
        self.severity = severity
        # The test a business rule found it in, which its text does not name
        self.test: Optional[str] = None

    def __str__(self):
        """Return formatted error string."""
        return f"{self.severity.upper()}: {self.field} - {self.message}"


class ValidationResult:
    """Validation result container."""

    def __init__(self, is_valid: bool = True):
        """Initialize validation result."""
        self.is_valid = is_valid
        self.errors: List[ValidationError] = []
        self.warnings: List[ValidationError] = []

    def add_error(self, field: str, message: str):
        """Add an error to the result."""
        self.errors.append(ValidationError(field, message, "error"))
        self.is_valid = False

    def add_warning(self, field: str, message: str):
        """Add a warning to the result."""
        self.warnings.append(ValidationError(field, message, "warning"))

    def merge(self, other: "ValidationResult"):
        """Merge another validation result into this one."""
        self.errors.extend(other.errors)
        self.warnings.extend(other.warnings)
        self.is_valid = self.is_valid and other.is_valid


class BaseValidator(LoggerMixin, ABC):
    """Base class for validators."""

    @abstractmethod
    def validate(self, config: Any) -> ValidationResult:
        """Validate configuration.

        Args:
            config: Configuration to validate

        Returns:
            Validation result
        """
        pass


class ConfigValidator(BaseValidator):
    """Main validator that combines Pydantic and business rules validation."""

    def __init__(self):
        """Initialize unified validator."""
        super().__init__()
        self.pydantic_validator = PydanticValidator()
        self.business_validator = BusinessRulesValidator()

    def validate(self, config: Any) -> ValidationResult:
        """Validate configuration using all validators.

        Args:
            config: Configuration to validate

        Returns:
            Combined validation result
        """
        result = ValidationResult()

        # Run Pydantic validation
        pydantic_result = self.pydantic_validator.validate(config)
        result.merge(pydantic_result)

        # Run business rules validation
        business_result = self.business_validator.validate(config)
        result.merge(business_result)

        return result


class SchemaValidator:
    """JSON Schema validator for data that no pydantic model describes."""

    def validate_against_schema(
        self, data: Dict[str, Any], schema: Dict[str, Any]
    ) -> ValidationResult:
        """Validate data against a specific schema.

        Args:
            data: Data to validate
            schema: JSON schema

        Returns:
            Validation result
        """
        result = ValidationResult()

        try:
            import jsonschema

            jsonschema.validate(data, schema)
        except jsonschema.ValidationError as e:
            result.add_error(".".join(str(p) for p in e.path), str(e.message))
        except Exception as e:
            result.add_error("schema", f"Schema validation failed: {e}")

        return result


class PydanticValidator(BaseValidator):
    """Pydantic model validator."""

    def validate(self, config: Any) -> ValidationResult:
        """Validate using Pydantic.

        Args:
            config: Configuration to validate

        Returns:
            Validation result
        """
        result = ValidationResult()

        # If it's already a Pydantic model, validate it
        if isinstance(config, BaseConfig):
            try:
                config.model_validate(config.model_dump())
            except PydanticValidationError as e:
                self.logger.error(
                    f"Pydantic validation failed with {len(e.errors())} error(s)"
                )
                for error in e.errors():
                    field_path = ".".join(str(loc) for loc in error["loc"])
                    error_msg = error["msg"]
                    self.logger.error(
                        f"Validation error at '{field_path}': {error_msg}"
                    )
                    result.add_error(field_path, error_msg)
        elif isinstance(config, dict):
            # Try to infer the model type and validate
            result.add_warning("type", "Cannot validate dict without model type")

        return result


class BusinessRulesValidator(BaseValidator):
    """Business rules validator for domain-specific validation."""

    def validate(self, config: Any) -> ValidationResult:
        """Validate business rules.

        Args:
            config: Configuration to validate

        Returns:
            Validation result
        """
        result = ValidationResult()

        # Get config type
        if hasattr(config, "__class__"):
            config_type = config.__class__.__name__
        else:
            config_type = type(config).__name__

        # Apply specific validators based on type
        if "ServiceConfig" in config_type:
            result.merge(self._validate_service_rules(config))
        elif "TestConfig" in config_type:
            result.merge(self._validate_test_rules(config))
        elif "ExperimentConfig" in config_type:
            result.merge(self._validate_experiment_rules(config))
        elif "GlobalConfig" in config_type:
            result.merge(self._validate_global_rules(config))

        return result

    def validate_experiment(self, config: Any) -> ValidationResult:
        """Validate experiment configuration (interface method for ValidationOperationsMixin).

        Args:
            config: Experiment configuration to validate

        Returns:
            Validation result
        """
        return self._validate_experiment_rules(config)

    def validate_global(
        self, config: Any, base_dir: Optional[Union[str, Path]] = None
    ) -> ValidationResult:
        """Validate global configuration (interface method for ValidationOperationsMixin).

        Args:
            config: Global configuration to validate
            base_dir: Directory a relative ``paths.plugin_dir`` is resolved
                against; the working directory when omitted

        Returns:
            Validation result
        """
        return self._validate_global_rules(config, base_dir)

    def validate_service(self, config: Any) -> ValidationResult:
        """Validate service configuration (interface method for ValidationOperationsMixin).

        Args:
            config: Service configuration to validate

        Returns:
            Validation result
        """
        return self._validate_service_rules(config)

    def _validate_service_rules(self, service: Any) -> ValidationResult:
        """Validate service-specific business rules.

        Args:
            service: Service configuration

        Returns:
            Validation result
        """
        result = ValidationResult()

        # Validate timeout ranges
        if hasattr(service, "timeout"):
            if service.timeout < 10:
                result.add_warning("timeout", "Very short timeout may cause issues")
            elif service.timeout > 3600:
                result.add_warning("timeout", "Very long timeout may waste resources")

        return result

    def _validate_test_rules(self, test: Any) -> ValidationResult:
        """Validate test-specific business rules, those of its services included.

        Args:
            test: Test configuration

        Returns:
            Validation result
        """
        from panther.config.core.models.service import ImplementationType, ProtocolRole

        result = ValidationResult()

        # Check timeout vs wait time
        if hasattr(test, "timeout") and hasattr(test, "steps"):
            if test.timeout and test.steps.wait > test.timeout:
                result.add_error(
                    "steps.wait",
                    f"Wait time ({test.steps.wait}s) exceeds test timeout ({test.timeout}s)",
                )

        # Validate services
        if hasattr(test, "services"):
            services = test.services

            # Rule 1: At least 2 services (ERROR)
            if len(services) < 2:
                result.add_error(
                    "services",
                    f"At least 2 services must be defined (found {len(services)}). "
                    "A test typically requires an IUT and a tester/counterpart service.",
                )

            # Collect implementation types and protocol roles
            impl_types = set()
            roles = set()
            for svc in services.values():
                impl_type = getattr(getattr(svc, "implementation", None), "type", None)
                if impl_type:
                    impl_types.add(impl_type)
                role = getattr(getattr(svc, "protocol", None), "role", None)
                if role:
                    roles.add(role)

            # Rule 2: No tester service (WARNING)
            if ImplementationType.TESTERS.value not in impl_types:
                result.add_warning(
                    "services",
                    "No tester service defined. Consider adding a service with "
                    "implementation.type='testers' for formal verification.",
                )

            # Rule 5: No IUT service (WARNING)
            if ImplementationType.IUT.value not in impl_types:
                result.add_warning(
                    "services",
                    "No IUT service defined. Consider adding a service with "
                    "implementation.type='iut' as the implementation under test.",
                )

            # Rule 3: Missing role counterpart (WARNING)
            has_client = ProtocolRole.CLIENT.value in roles
            has_server = ProtocolRole.SERVER.value in roles
            if has_client and not has_server:
                result.add_warning(
                    "services",
                    "Client service(s) defined but no server service. "
                    "Client-server tests need at least one service with role='server'.",
                )
            if has_server and not has_client:
                result.add_warning(
                    "services",
                    "Server service(s) defined but no client service. "
                    "Client-server tests need at least one service with role='client'.",
                )

            # Validate service dependencies and targets
            for service_name, service in services.items():
                if hasattr(service.protocol, "target") and service.protocol.target:
                    if service.protocol.target not in services:
                        result.add_error(
                            f"services.{service_name}.protocol.target",
                            f"Target service '{service.protocol.target}' not found",
                        )
                    else:
                        # Rule 4: Client targeting non-server (WARNING)
                        target_role = getattr(
                            getattr(
                                services[service.protocol.target], "protocol", None
                            ),
                            "role",
                            None,
                        )
                        role = getattr(getattr(service, "protocol", None), "role", None)
                        if (
                            role == ProtocolRole.CLIENT.value
                            and target_role != ProtocolRole.SERVER.value
                        ):
                            result.add_warning(
                                f"services.{service_name}.protocol.target",
                                f"Client '{service_name}' targets '{service.protocol.target}' "
                                f"which has role='{target_role}', expected role='server'.",
                            )
                else:
                    # Rule 4: Client without target (WARNING)
                    role = getattr(getattr(service, "protocol", None), "role", None)
                    if role == ProtocolRole.CLIENT.value:
                        result.add_warning(
                            f"services.{service_name}.protocol.target",
                            f"Client service '{service_name}' has no target specified.",
                        )

            # Each service's own rules, which do not know the service's name
            for service_name, service in services.items():
                service_result = self._validate_service_rules(service)
                for finding in (*service_result.errors, *service_result.warnings):
                    finding.field = f"services.{service_name}.{finding.field}"
                    finding.message = f"service {service_name!r}: {finding.message}"
                result.merge(service_result)

        return result

    def _validate_experiment_rules(self, experiment: Any) -> ValidationResult:
        """Validate experiment-specific business rules.

        Args:
            experiment: Experiment configuration

        Returns:
            Validation result
        """
        result = ValidationResult()

        # Check for duplicate test names
        if hasattr(experiment, "tests"):
            test_names = [test.name for test in experiment.tests]
            if len(test_names) != len(set(test_names)):
                result.add_error("tests", "Test names must be unique")

        # Validate within-test port conflicts only (cross-test conflicts are allowed)
        # Different tests run in isolation and can use the same ports

        if hasattr(experiment, "tests"):
            from ..models.service import host_port_and_protocol

            for test in experiment.tests:
                if hasattr(test, "services"):
                    # Check within-test port conflicts only, keyed on the host
                    # port and its protocol: Docker Compose publishes one host
                    # port on both UDP and TCP. Every mapping is read before
                    # a conflict is reported, so no suggested port is one that a
                    # later mapping publishes.
                    published = [
                        (service_name, *host_port_and_protocol(port_mapping))
                        for service_name, service in test.services.items()
                        if hasattr(service, "ports")
                        for port_mapping in service.ports
                    ]
                    test_ports = {}
                    test_used_ports = {host_port for _, host_port, _ in published}

                    for service_name, host_port, protocol in published:
                        if (host_port, protocol) in test_ports:
                            # Enhanced error message with suggested alternatives
                            suggested_port = suggest_free_port(
                                host_port, test_used_ports
                            )
                            if suggested_port is None:
                                suggestion = "No free port is near it"
                            else:
                                suggestion = f"Suggested alternative: {suggested_port}"
                                test_used_ports.add(suggested_port)
                            first_service = test_ports[host_port, protocol]
                            result.add_error(
                                f"tests.{test.name}.services.{service_name}.ports",
                                f"Port {host_port}/{protocol} already used by service "
                                f"{first_service} in the same test. {suggestion}",
                            )
                        else:
                            test_ports[host_port, protocol] = service_name

        # Cascade to test-level business rules
        if hasattr(experiment, "tests"):
            for test in experiment.tests:
                test_result = self._validate_test_rules(test)
                for finding in (*test_result.errors, *test_result.warnings):
                    finding.test = test.name
                result.merge(test_result)

        return result

    def _validate_global_rules(
        self, global_config: Any, base_dir: Optional[Union[str, Path]] = None
    ) -> ValidationResult:
        """Validate global configuration rules.

        Args:
            global_config: Global configuration
            base_dir: Directory a relative ``paths.plugin_dir`` is resolved
                against; the working directory when omitted

        Returns:
            Validation result
        """
        result = ValidationResult()

        # Validate log levels
        if hasattr(global_config, "logging") and hasattr(
            global_config.logging, "level"
        ):
            from panther.config.core.models.global_config import LoggingLevel

            valid_levels = [member.value for member in LoggingLevel]
            level = global_config.logging.level
            if not isinstance(level, str) or level.upper() not in valid_levels:
                result.add_error("logging.level", f"Invalid log level: {level}")

        # Validate paths exist
        if hasattr(global_config, "paths"):
            paths = global_config.paths
            if hasattr(paths, "plugin_dir"):
                plugin_dir = Path(paths.plugin_dir)
                if base_dir is not None:
                    plugin_dir = Path(base_dir) / plugin_dir
                if not plugin_dir.exists():
                    result.add_warning(
                        "paths.plugin_dir",
                        f"Plugin directory not found: {plugin_dir}",
                    )

        return result


def suggest_free_port(conflicting_port: int, used_ports: Set[int]) -> Optional[int]:
    """Find a host port to suggest in place of one a test publishes twice.

    The early port check and the business rule both suggest the port it finds.
    It tries the 99 ports above the conflicting one, up to 65535, then those
    below it, nearest first, down to 1025, then 50000 to 65535.

    Args:
        conflicting_port: The host port two mappings of the test publish.
        used_ports: The ports not to suggest: the host ports the calling
            check counts for the test, and those already suggested for it.

    Returns:
        The first port tried that is not in used_ports, or None when all are.
    """
    candidates = chain(
        range(conflicting_port + 1, min(conflicting_port + 99, 65535) + 1),
        range(conflicting_port - 1, 1024, -1),
        range(50000, 65536),
    )
    return next((port for port in candidates if port not in used_ports), None)


def find_unknown_sections(config: Mapping) -> Tuple[List[str], str]:
    """Find the top-level text keys that no config model declares.

    The loaders log the warning, and the config editor's check reports it. A
    key that is not text is left out: what refuses or drops it is the caller's
    to say.

    Args:
        config: The configuration's top-level mapping.

    Returns:
        The unknown keys, in the mapping's order, and the warning that names
        them and the valid ones, to use when there is an unknown key.
    """
    from ..models.experiment import ExperimentConfig
    from ..models.global_config import GlobalConfig

    valid = {*GlobalConfig.model_fields, *ExperimentConfig.model_fields}
    unknown = [key for key in config if isinstance(key, str) and key not in valid]
    # Worded as warn_extra_fields words the unknown keys of one model
    return unknown, (
        f"Unknown field(s) in experiment config: {unknown}. Check for typos. "
        f"Valid fields: {sorted(valid)}"
    )


def _named_parts(tests: Any, location: Tuple[Any, ...]) -> List[str]:
    """Name the test, and the service, that a location in the config is in.

    Args:
        tests: The config's ``tests`` value, as given.
        location: The place, as a model error's location gives it.

    Returns:
        ``"Test 't'"`` and, inside a service, ``"service 's'"``, as the
        experiment builder's refusals name them, a test with no name as
        ``'?'``; empty for a place in no test.
    """
    if len(location) < 2 or location[0] != "tests" or not isinstance(tests, Sequence):
        return []
    test = tests[location[1]]
    if not isinstance(test, Mapping):
        return []
    parts = [f"Test {test.get('name', '?')!r}"]
    if len(location) > 3 and location[2] == "services":
        parts.append(f"service {location[3]!r}")
    return parts


def _holds(node: Any, path: Tuple[Any, ...], value: Any) -> bool:
    """Say whether a part of the config has this value at this path.

    Args:
        node: The part of the config, as given.
        path: The keys and positions that lead to the value.
        value: The value to find there.

    Returns:
        True when the path exists and the same value stands at its end.
    """
    for part in path:
        try:
            node = node[part]
        except (KeyError, IndexError, TypeError):
            return False
    return repr(node) == repr(value)


def _as_written(tests: Any, location: Tuple[Any, ...], value: Any) -> Tuple[Any, ...]:
    """Find where the config gives a value that a built service was refused for.

    The service builder moves a plugin's fields, and a protocol, from a
    service's implementation up to the service, where each takes the place of
    the service's own. When the plugin has a version file for the protocol, it
    also merges ``implementation.version_config`` into the service's
    ``version``; which of the two a refused setting comes from is told by its
    value.

    Args:
        tests: The config's ``tests`` value, as given.
        location: A location inside a built service.
        value: The refused value.

    Returns:
        The location under ``implementation`` for a value that comes from
        there, else the location given.
    """
    from ..models.service import ImplementationConfig
    from ..utils.field_partition import partition_fields

    service = tests[location[1]]["services"][location[3]]
    implementation = service.get("implementation")
    if len(location) < 5 or not isinstance(implementation, Mapping):
        return location
    if location[4] == "version" and len(location) > 5:
        setting = location[5:]
        if _holds(service.get("version"), setting, value):
            return location
        if _holds(implementation.get("version_config"), setting, value):
            return (*location[:4], "implementation", "version_config", *setting)
        return location
    _, moved = partition_fields(implementation, ImplementationConfig)
    if location[4] not in moved:
        return location
    return (*location[:4], "implementation", *location[4:])


def _add_refusal(
    result: ValidationResult,
    tests: Any,
    place: Tuple[Any, ...],
    error: Union[str, Exception],
    section: str = "config",
) -> None:
    """Add what refused a part of the config, one error per model error.

    Each error stands at its location in the config, and its message names the
    test and the service it is in, unless the message already names the test.
    A model error's message ends with the error's type and the refused value, cut
    in the middle when it is longer than 50 characters.

    Args:
        result: The result the errors are added to.
        tests: The config's ``tests`` value, as given.
        place: The part that was refused; empty for the whole config, or when
            the error's own location says which part it is.
        error: The error that refused it, or its text.
        section: The location of an error that has none.
    """
    # The builders raise a ValueError in place of the model's own error
    cause = getattr(error, "__context__", None)
    refused = error if isinstance(error, PydanticValidationError) else cause
    if isinstance(refused, PydanticValidationError):
        found = []
        for entry in refused.errors():
            value = repr(entry["input"])
            if len(value) > 50:
                value = f"{value[:25]}...{value[-24:]}"
            detail = (
                f" [type={entry['type']}, input_value={value}, "
                f"input_type={type(entry['input']).__name__}]"
            )
            location = (*place, *entry["loc"])
            found.append((location, entry["msg"], detail, entry["input"]))
    else:
        found = [(place, str(error).strip() or type(error).__name__, "", None)]
    for location, message, detail, value in found:
        parts = _named_parts(tests, location)
        if parts:
            if place[2:3] == ("services",):
                location = _as_written(tests, location, value)
            # A model's own text puts the name between plain quotes, whatever
            # the name holds
            plain = f"Test '{tests[location[1]].get('name', '?')}'"
            if parts[0] not in message and plain not in message:
                message = ": ".join([*parts, message])
        result.add_error(
            ".".join(str(part) for part in location) or section, message + detail
        )


def _without_empty_ports(data: Any) -> Any:
    """Leave out each service's empty ``ports`` key, as the service builder does.

    Args:
        data: The config, as given. It is not modified.

    Returns:
        A copy of the config whose services hold no ``ports`` key with None;
        what holds no list of tests, as given.
    """
    tests = data.get("tests") if isinstance(data, Mapping) else None
    if not isinstance(tests, list):
        return data
    kept_tests = []
    for test in tests:
        services = test.get("services") if isinstance(test, Mapping) else None
        if isinstance(services, Mapping):
            kept_services = dict(services)
            for name, service in services.items():
                if isinstance(service, Mapping) and service.get("ports", "") is None:
                    kept_services[name] = {
                        key: value for key, value in service.items() if key != "ports"
                    }
            test = {**test, "services": kept_services}
        kept_tests.append(test)
    return {**data, "tests": kept_tests}


def _find_unusable_service_plugins(
    config: BaseConfig, tests: Any
) -> List[Tuple[Tuple[Any, ...], str]]:
    """Find the services that no plugin serves.

    The plugin registry holds what the process has imported so far. When it
    lacks a service's plugin, the plugin folders are scanned once more, so one
    added since is found, and registered for the build. A scan that fails is
    logged, and what it registered before is looked up. While another thread
    imports a plugin, its half-made module is taken as imported: a check at that
    moment can miss that plugin, and a second one finds it.

    Args:
        config: The raw ExperimentConfig.
        tests: The config's ``tests`` value, as given.

    Returns:
        The place of the implementation of each such service, and why no plugin
        serves it, in the words that ``panther config validate`` refuses it in.
    """
    from panther.plugins.core.plugin_catalog import explain_unusable_service_plugin
    from panther.plugins.core.plugin_decorators import get_decorated_plugins
    from panther.plugins.core.plugin_discovery import (
        PluginDiscovery,
        home_plugin_directories,
    )

    def look_up() -> List[Tuple[Tuple[Any, ...], str]]:
        registered = get_decorated_plugins()
        found = []
        for position, test in enumerate(config.tests):
            for service_name, service in test.services.items():
                place = ("tests", position, "services", service_name)
                problem = explain_unusable_service_plugin(
                    ": ".join(_named_parts(tests, place)),
                    service.implementation,
                    registered,
                )
                if problem is not None:
                    found.append(((*place, "implementation"), problem))
        return found

    if not look_up():
        return []
    try:
        discovery = PluginDiscovery()
        discovery.plugin_directories += home_plugin_directories()
        discovery.discover_plugins()
    except Exception as error:
        logger.warning(
            "The scan for a service's plugin failed: %s", error, exc_info=True
        )
    return look_up()


def validate_config_dict(data: dict) -> ValidationResult:
    """Validate a raw config dict, such as the YAML editor's, as panther run builds it.

    The raw sections are first checked against the ExperimentConfig model, so
    a test with no name or network_environment stays an error although the
    build fills them in, and a service with no implementation or protocol,
    which the build refuses too, is one at its location. An empty ``ports:``
    key of a service is left out before that check, as the build leaves it out.
    The experiment sections are then built through ExperimentBuilder, which
    leaves the dict given unchanged, as load_full_config builds them, so each
    plugin's config class checks its section. The business rules then run on
    the built config, and the build's warnings follow their findings. One
    warning, ahead of every other, names the top-level keys that are no
    section, as the loaders' does, also when tests is missing or the config is
    refused. When the build refuses it, the business rules run on the raw
    model instead, and what the build refused follows their errors; when the
    raw model refuses it, they do not run. The logging section, when there is
    one, is checked last, whatever refused the rest; it is not checked when
    tests is missing. Global sections other than logging are not built.

    A service whose implementation names no plugin of its implementation type
    is an error at its implementation, in the words that ``panther config
    validate`` refuses it in; these errors follow the business rules' errors.
    Before one is given, the plugin folders are scanned for a plugin added
    since the last scan. An environment's plugin is not looked for: the build
    warns that its type has no config schema.

    Each error of a config model is one error of the result, at its location
    in the config (``config`` or ``logging`` when it has none). A finding of
    one test names the test in its message, as the build's refusals do; a
    port conflict names it in its location.

    A network environment's config class, which says whether it applies
    execution environments at all, is found only in the plugin registry, and a
    protocol's class (its default port and transport), default version and
    parameter schema only in the protocol registry, so a caller runs plugin
    discovery first, as the webapp's config service does; this function runs it
    only when a service's plugin is not registered. Without it, of the
    network environment's fields only those every network environment shares are
    checked and an unknown one is not warned about, a protocol parameter of the
    wrong type is not refused, neither is an execution environment the network
    environment cannot apply, a server with no ports gets no default port, and
    a service with no protocol.version gets no default version; a build that
    succeeds warns that no config schema is registered for the environment
    type. Execution environment config classes are checked either way. So is a
    service's config class, whatever the letter case of its implementation type
    and protocol name, for an implementation name spelled as registered; a
    service that no plugin serves is built as a plain service config, whose
    plugin fields go unchecked. A refused build, with or without discovery,
    reports none of the build's warnings.

    Args:
        data: A parsed config dict. It is not modified.

    Returns:
        The errors and warnings found.
    """
    from ..models.experiment import ExperimentConfig
    from ..models.global_config import GlobalConfig

    result = ValidationResult()
    validator = ConfigValidator()

    # Before the first return, so that a misspelt 'tests' is named too. The
    # editor's text can also parse to a list or a plain text
    if isinstance(data, Mapping):
        unknown, warning = find_unknown_sections(data)
        if unknown:
            result.add_warning("config", warning)

    # 1. Check for required 'tests' section
    if "tests" not in data:
        result.add_error("tests", "'tests' section is required")
        return result

    # 2. Check the raw model, then build it as panther run does
    raw_config = None
    tests = data["tests"] if isinstance(data, Mapping) else None
    build_warnings: List[str] = []
    refusals: List[Tuple[Tuple[Any, ...], Union[str, Exception]]] = []
    unusable_plugins: List[Tuple[Tuple[Any, ...], str]] = []
    config = None
    try:
        from .builders import ExperimentBuilder

        builder = ExperimentBuilder()
        raw_config = ExperimentConfig(**_without_empty_ports(data))

        global_field_names = set(GlobalConfig.model_fields)
        experiment_sections = {
            key: value for key, value in data.items() if key not in global_field_names
        }
        # Before the build, which reads the class of a plugin this registers
        unusable_plugins = _find_unusable_service_plugins(raw_config, tests)
        config = builder.build(experiment_sections, auto_fix=True)
        build_warnings = builder.context.warnings
    except Exception as e:
        if raw_config is None:
            refusals = [((), e)]
        else:
            # The build refused the config: the business rules check the raw model
            config = raw_config
            refusals = builder.context.refusals or [((), e)]

    # 3. Run full validation (Pydantic + business rules + compat); a config that
    # the raw model refused has nothing to run it on
    if config is not None:
        checked = validator.validate(config)
        for finding in (*checked.errors, *checked.warnings):
            if finding.test is not None:
                finding.message = f"Test {finding.test!r}: {finding.message}"
        result.merge(checked)

    # After the business rules' errors, which the config builder's toasts would
    # otherwise leave out behind a long list
    for place, error in (*unusable_plugins, *refusals):
        _add_refusal(result, tests, place, error)

    # Among the warnings, the unknown sections' and then the business rules'
    # come first in the config builder's toasts, after the errors
    for warning in build_warnings:
        result.add_warning("config", warning)

    # 4. Validate GlobalConfig if logging section present. The editor's text can
    # parse to a list that holds the words 'tests' and 'logging'
    if isinstance(data, Mapping) and isinstance(data.get("logging"), dict):
        try:
            global_config = GlobalConfig(logging=data["logging"])
            result.merge(validator.validate(global_config))
        except Exception as e:
            _add_refusal(result, tests, (), e, section="logging")

    return result
