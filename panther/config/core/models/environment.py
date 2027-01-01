"""Environment configuration models."""

import re
from typing import ClassVar, Dict, List, Optional, Type

from pydantic import Field, ValidationInfo, field_validator

from ..base import BaseConfig

#: The names a set network_name may take in a docker_compose network
#: environment: the ones its project-name sanitizer leaves unchanged.
_NETWORK_NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_NETWORK_NAME_MAX_LENGTH = 64
#: Docker's own network names, which the sanitizer prefixes.
_RESERVED_NETWORK_NAMES = ("default", "host", "bridge", "none")
#: The default network_name of earlier versions. Their runs wrote it into every
#: saved configuration, and docker_compose did not use it.
_FORMER_DEFAULT_NETWORK_NAME = "panther_network"
#: The base default of output_format, saved in the same way for every execution
#: environment, also for a type that has no such format.
_BASE_OUTPUT_FORMAT = "json"


class EnvironmentConfig(BaseConfig):
    """Base environment configuration."""

    type: str = Field(
        ...,
        description="Environment type",
        json_schema_extra={
            "widget_type": "plugin_select",
            "plugin_type": "network_environment",
        },
    )
    enabled: bool = Field(
        True,
        description=(
            "An execution environment with false is left out of its test when "
            "the experiment's YAML is loaded (a TestConfig built directly in "
            "Python keeps it); a network environment cannot be disabled (false "
            "is refused at load)"
        ),
    )

    # Background monitoring configuration
    enable_background_monitoring: bool = Field(
        True, description="Enable background monitoring"
    )
    monitoring_interval_seconds: int = Field(
        5,
        ge=1,
        le=3600,
        description="Monitoring interval in seconds",
        examples=[5, 10, 30],
        json_schema_extra={"unit": "seconds"},
    )
    failure_threshold_count: int = Field(
        1,
        ge=1,
        le=100,
        description=(
            "Failure threshold count. In a docker_compose network environment, "
            "a service has failed when this many checks in a row count a "
            "failure of it. A tester's exit, or an exit with code 0 or 124, is "
            "no failure. The check that reaches this count ends the test, "
            "unless continue_on_failure or allow_partial_deployment keeps it "
            "running. A failed service named in critical_services ends the "
            "test whatever those two say."
        ),
        examples=[1, 3, 5],
    )
    allow_partial_deployment: bool = Field(
        False, description="Allow partial deployment"
    )
    critical_services: List[str] = Field(
        default_factory=list, description="Critical services list"
    )


class NetworkEnvironmentConfig(EnvironmentConfig):
    """Network infrastructure for a test, shared across all its services.

    Available types: ``docker_compose`` (default -- Docker bridge network),
    ``shadow_ns`` (Shadow network simulator), ``localhost_single_container``
    (all services in one Docker container, talking over its loopback).
    """

    # Whether the type's run applies a test's execution environments; a class
    # attribute, not a config field. The config builder refuses a test that
    # declares one under a type whose config class sets it to False.
    applies_execution_environments: ClassVar[bool] = True

    # Fields merged from former NetworkEnvironmentPluginConfig
    network_name: Optional[str] = Field(
        None,
        description=(
            "Docker Compose project name. Only docker_compose reads it: the "
            "project is this name and its network is "
            "'<network_name>_panther_network'. Unset, the project is named "
            "after the test's output folder. PANTHER runs 'docker compose down "
            "-v --remove-orphans' on the project before and after each test, so "
            "a set name must not be another Compose project's on the host. For "
            "docker_compose, PANTHER accepts lowercase letters and digits in "
            "groups joined by single hyphens, at most "
            f"{_NETWORK_NAME_MAX_LENGTH} characters, and not one of "
            f"{', '.join(_RESERVED_NETWORK_NAMES)}. It reads "
            f"'{_FORMER_DEFAULT_NETWORK_NAME}', the default that earlier versions "
            "saved, as unset."
        ),
    )
    subnet: Optional[str] = Field(None, description="Network subnet")
    enable_ipv6: bool = Field(False, description="Enable IPv6 support")
    ivy_compile_wait_seconds: int = Field(
        300,
        ge=1,
        description=(
            "How long each service that is not a tester waits for the Ivy "
            "tester to finish its compilation, in a test that has a tester. A "
            "service whose wait ends without it exits with status 1. "
            "Only a docker_compose test has a wait that can last: under "
            "localhost_single_container it ends at once, and shadow_ns has no "
            "such wait"
        ),
        examples=[300, 900],
        json_schema_extra={"unit": "seconds"},
    )

    @field_validator("enabled")
    @classmethod
    def refuse_a_disabled_network_environment(cls, value: bool) -> bool:
        """Refuse ``enabled: false``: a test runs in its network environment.

        Args:
            value: The enabled flag being validated.

        Returns:
            The flag, unchanged.

        Raises:
            ValueError: If the flag is false.
        """
        if not value:
            raise ValueError(
                "a network environment cannot be disabled: a test runs in its "
                "network environment; remove enabled: false"
            )
        return value

    @field_validator("network_name")
    @classmethod
    def network_name_is_a_name_panther_keeps(
        cls, value: Optional[str], info: ValidationInfo
    ) -> Optional[str]:
        """Refuse a docker_compose network_name that PANTHER would change.

        The default of earlier versions stands in every configuration their runs
        saved, although nobody chose it, so it counts as unset.

        The check is PANTHER's project-name rule. The other network environment
        types ignore network_name, so any string loads for them. It reads the
        type from the fields validated before network_name, so its error sits at
        network_name, is reported beside other fields' errors, and runs on an
        assignment to network_name only.

        Args:
            value: The network_name being validated.
            info: The validation context; its data holds the type.

        Returns:
            The name, unchanged; None for docker_compose with the former default.

        Raises:
            ValueError: If the type is docker_compose and the name is not
                lowercase letters and digits in groups joined by single hyphens,
                is longer than the limit, or is a name Docker reserves for its
                own networks.
        """
        if value is None or info.data.get("type") != "docker_compose":
            return value
        if value == _FORMER_DEFAULT_NETWORK_NAME:
            return None
        if (
            not _NETWORK_NAME_PATTERN.fullmatch(value)
            or len(value) > _NETWORK_NAME_MAX_LENGTH
            or value in _RESERVED_NETWORK_NAMES
        ):
            raise ValueError(
                f"network_name {value!r} is not a name PANTHER uses unchanged: "
                "use lowercase letters and digits in groups joined by single "
                f"hyphens, at most {_NETWORK_NAME_MAX_LENGTH} characters, and "
                f"not one of {', '.join(_RESERVED_NETWORK_NAMES)}"
            )
        return value


class ExecutionEnvironmentConfig(EnvironmentConfig):
    """Optional execution wrappers applied to services in a test.

    Available types: ``strace`` (syscall tracing), ``gdb`` (debugging),
    ``gperf_cpu`` and ``gperf_heap`` (CPU and heap profiling), ``memcheck``
    and ``helgrind`` (Valgrind), ``iterations`` (repeats a service's command in
    its container).

    A test may list several, one enabled entry per type: loading refuses a
    second enabled entry of a type. They are set up in list order. Each
    service has one wrapper, so on each service only the last listed
    environment that wraps it runs. An environment's ``services`` list names
    the services it wraps, testers included; loading refuses a name that is
    not a service of the test. Without a list, ``iterations`` wraps every
    service and every other type wraps the IUTs only: it skips each service
    whose implementation type is ``testers``. An environment listed after
    ``iterations`` must wrap every service ``iterations`` wraps. Loading
    checks this for an ``iterations`` that runs more than once, in a test with
    an IUT: an ``iterations`` that runs once wraps nothing, and a test with no
    IUT has no IUT run to pair. Setup logs an INFO line naming each
    service an environment does not select. Of the services selected,
    ``iterations`` wraps only when it runs more than once, ``gdb`` skips a
    service whose implementation sets ``debug_compatible`` to false, and
    ``gperf_cpu`` and ``gperf_heap`` skip a service whose implementation sets
    ``gperf_compatible`` to false; loading reads these flags too when it
    checks what an environment listed after ``iterations`` wraps. The replaced
    environments' setup and post-run steps still run, and setup logs a WARNING
    naming each wrapper that is replaced. When the program of the wrapper that
    runs is missing from the service's image, the container logs a WARNING
    naming it and the service runs with no wrapper: a replaced one does not
    come back. The missing wrapper's own time limit is dropped too. Behind such
    a limit, only a program written without shell characters is looked up:
    another one that is missing ends the run. Only the ``docker_compose`` network
    environment applies execution environments. Loading a configuration
    through ConfigurationManager (``panther run``, ``panther config
    validate``) refuses a ``localhost_single_container`` or ``shadow_ns`` test
    that lists any, before any image is built, whether or not the listed
    environment's plugin could be created; an ExperimentBuilder used before any
    plugin module is imported refuses nothing. A test built without that check
    is refused later by the network environment, after the service images are
    built, for each listed environment that was created: a listed environment
    that fails to be created is dropped there with an ERROR or WARNING line. It
    is not set up and causes no refusal, but, when its plugin is known, it still
    counts among the environments that choose the runtime mode (minimal, debug
    or profile) of the images of the services it would wrap.
    """

    #: The implementation flag each type's is_service_compatible reads: the
    #: type does not wrap a service whose implementation sets it to false. A
    #: class attribute, not a config field; a test pins it to the plugins.
    compatibility_flags: ClassVar[Dict[str, str]] = {
        "gdb": "debug_compatible",
        "gperf_cpu": "gperf_compatible",
        "gperf_heap": "gperf_compatible",
    }

    type: str = Field(
        ...,
        description="Execution environment type",
        json_schema_extra={
            "widget_type": "plugin_select",
            "plugin_type": "execution_environment",
        },
    )
    services: Optional[List[str]] = Field(
        None,
        description=(
            "Names of the test's services this environment wraps, as keys of "
            "the test's services map; a tester may be named. Unset, iterations "
            "wraps every service and every other environment wraps the IUTs "
            "only. An empty list is refused: leave the field out for the "
            "default, or name the services. Loading refuses a name that is not "
            "a service of the test."
        ),
    )

    @field_validator("services")
    @classmethod
    def refuse_an_empty_services_list(
        cls, value: Optional[List[str]]
    ) -> Optional[List[str]]:
        """Refuse an empty services list.

        An empty list would wrap no service, which the editor's empty box
        cannot write: it saves an empty box as no list (the default).

        Args:
            value: The services list, or None.

        Returns:
            The value, unchanged.

        Raises:
            ValueError: If the list is empty; the message says to leave the
                field out or name the services.
        """
        if value is not None and not value:
            raise ValueError(
                "An empty services list wraps no service; leave services out "
                "for the default, or name the services to wrap"
            )
        return value

    # Fields merged from former ExecutionEnvironmentPluginConfig
    output_format: str = Field(
        _BASE_OUTPUT_FORMAT,
        description=(
            "Output format for results. No plugin reads this base copy: a "
            "plugin that shapes its output by format declares its own "
            "output_format, with its own values and default (memcheck, "
            "helgrind, gdb and strace do; these four read "
            f"'{_BASE_OUTPUT_FORMAT}', which earlier versions saved for every "
            "type, as unset). On any other plugin the value loads and changes "
            "nothing."
        ),
    )


def base_output_format_counts_as_unset(
    cls: Type[ExecutionEnvironmentConfig], value: object
) -> object:
    """Read the base default of output_format as the type's own default.

    Earlier versions wrote the base default into each configuration that a run
    saved, although nobody chose it. strace, gdb, helgrind and memcheck, which have
    no format of this name, use this as a ``field_validator`` in mode ``before``.

    Args:
        cls: The type's configuration class.
        value: The output_format being validated.

    Returns:
        The type's own default for the base default, else the value, unchanged.
    """
    if value == _BASE_OUTPUT_FORMAT:
        return cls.model_fields["output_format"].default
    return value
