"""Experiment configuration models."""

import functools
import os
import subprocess
from datetime import datetime
from typing import Dict, List, Optional, Union

from pydantic import Field, PrivateAttr, ValidationInfo, field_validator

from ..base import BaseConfig
from .environment import ExecutionEnvironmentConfig, NetworkEnvironmentConfig
from .service import ImplementationType, ServiceConfig

# Service ids the run keeps for its own events, each kept as a guard:
# "experiment" is the test case's id for the run's own command-generation and
# Docker-build events, which a service's command and build events, sent under
# its name, would share; "tester_analysis" is the output analyzer's id for its
# events, which a service's own tester-analysis events would share once they
# carry the service's name. StateEventObserver acts on the same two ids
# (RUN_MARKER_SERVICE_ID and ANALYSIS_MARKER_SERVICE_ID).
RESERVED_SERVICE_NAMES = ("experiment", "tester_analysis")

# The most bytes a file system takes for the name of one file or folder
_LONGEST_FOLDER_NAME = 255


@functools.lru_cache(maxsize=1)
def _detect_author() -> Optional[str]:
    """Try git user.name, fall back to OS username."""
    try:
        result = subprocess.run(
            ["git", "config", "user.name"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass
    try:
        return os.getlogin()
    except OSError:
        return None


class StepsConfig(BaseConfig):
    """Test steps configuration."""

    pre_commands: List[str] = Field(
        default_factory=list, description="Commands to run before test"
    )
    wait: int = Field(
        60,
        ge=1,
        le=86400,
        description=(
            "Ceiling in seconds on the test's wait step, counted from deployment. "
            "It counts seconds spent waiting, not clock time: each check between "
            "waits adds a little, and a machine stall or host sleep adds its whole "
            "length. "
            "A tester's in-container compile and its run must both fit, so set it "
            "above the tester service's timeout plus the compile. Under Docker "
            "Compose the step ends as soon as the tester container exits. Under "
            "shadow_ns it ends as soon as the simulation completes, or when a check "
            "of the monitor finds that it failed (its container exited with another "
            "code or is gone) and failure_threshold_count failures are counted by "
            "then; ERROR lines in its log are counted too, but alone do not end the "
            "step. With enable_background_monitoring off, and under "
            "localhost_single_container, it lasts this long whatever the container "
            "does."
        ),
        examples=[30, 60, 120, 300],
        json_schema_extra={"unit": "seconds"},
    )
    wait_overrun_warning: int = Field(
        10,
        ge=1,
        le=86400,
        description=(
            "Seconds the wait step may run past its ceiling before it logs a "
            "warning; a machine stall or host sleep is the usual cause."
        ),
        json_schema_extra={"unit": "seconds"},
    )
    post_commands: List[str] = Field(
        default_factory=list, description="Commands to run after test"
    )


class ExperimentMetadata(BaseConfig):
    """Experiment metadata."""

    name: Optional[str] = Field("new_experiment", description="Experiment name")
    description: Optional[str] = Field(None, description="Experiment description")
    author: Optional[str] = Field(
        default_factory=_detect_author, description="Experiment author"
    )
    version: Optional[str] = Field("1.0.0", description="Experiment version")
    tags: List[str] = Field(default_factory=list, description="Experiment tags")
    created_at: Optional[str] = Field(
        default_factory=lambda: datetime.now().isoformat(),
        description="Creation timestamp",
    )
    modified_at: Optional[str] = Field(
        default_factory=lambda: datetime.now().isoformat(),
        description="Last modification timestamp",
    )


class TestConfig(BaseConfig):
    """One test scenario: a set of services deployed together in a network environment.

    The ``services`` dict keys are service names -- used as Docker container names
    AND as the values referenced by ``ProtocolConfig.target``.  Services form a
    directed graph via those ``target`` references (client -> server edges).

    Example YAML::

        tests:
          - name: quic-handshake
            network_environment:
              type: docker_compose
            services:
              server:
                implementation: { name: picoquic, type: iut }
                protocol: { name: quic, version: rfc9000, role: server }
              client:
                implementation: { name: aioquic, type: iut }
                protocol: { name: quic, role: client, target: server }
    """

    name: str = Field(
        ...,
        min_length=1,
        description="Test name",
        examples=["quic-handshake", "http3-transfer"],
    )
    description: Optional[str] = Field(None, description="Test description")
    network_environment: NetworkEnvironmentConfig = Field(
        ..., description="Network environment configuration"
    )
    execution_environment: List[ExecutionEnvironmentConfig] = Field(
        default_factory=list, description="Execution environment configurations"
    )
    services: Dict[str, ServiceConfig] = Field(
        ...,
        description="Service configurations",
        json_schema_extra={"key_generator": "service_name"},
    )
    steps: StepsConfig = Field(default_factory=StepsConfig, description="Test steps")
    iterations: int = Field(
        1,
        ge=1,
        le=1000,
        description=(
            "How many times the whole test runs (1 = once), one run after the "
            "other: each run has its own services, folder and result. To repeat a "
            "service's command inside its container instead, use the iterations "
            "execution environment. An Ivy tester draws from another seed in each "
            "replay: the seed that is set and then the next numbers, or a new one "
            "each time when it is 0 or not set. The replay's test_config.yaml holds "
            "its seed"
        ),
        examples=[1, 5, 10],
    )
    timeout: Optional[int] = Field(
        None,
        ge=1,
        le=86400,
        description="Test timeout in seconds",
        examples=[60, 120, 300],
        json_schema_extra={"unit": "seconds"},
    )
    fast_fail_enabled: Optional[bool] = Field(
        None, description="Override fast-fail for this test"
    )
    continue_on_failure: bool = Field(
        False,
        description=(
            "Continue test on service failures, except a failure of a service "
            "in critical_services; only docker_compose reads this setting"
        ),
    )
    collect_artifacts: bool = Field(True, description="Collect test artifacts")
    # Set by replays() on its copies, and never written to a saved configuration
    _replay_ending: str = PrivateAttr(default="")

    @property
    def replay_ending(self) -> str:
        """What ``replays`` added to the test's name, such as " replay 2 of 3".

        Empty for a configuration that is no replay, whatever its name.
        """
        return self._replay_ending

    def replay_names(self) -> List[str]:
        """Return the name of each run of the test, in the order they run.

        Returns:
            The test's own name when it runs once. Otherwise one name per run,
            "<name> replay <number> of <iterations>", its number padded with
            zeros so that the names sort in the order the replays run.
        """
        if self.iterations == 1:
            return [self.name]
        width = len(str(self.iterations))
        return [
            f"{self.name} replay {number:0{width}d} of {self.iterations}"
            for number in range(1, self.iterations + 1)
        ]

    def replays(self) -> List["TestConfig"]:
        """Return the configuration of each run of the test, in order.

        Returns:
            The test itself when it runs once. Otherwise one copy per run, with
            the replay's name and ``iterations`` 1: the copy describes one run,
            and in a configuration's ``tests`` it is not replayed again. The
            copies share nothing, and each of their services has prepared itself
            for its replay.
        """
        if self.iterations == 1:
            return [self]
        runs = []
        for number, name in enumerate(self.replay_names(), start=1):
            run = self.model_copy(update={"name": name, "iterations": 1}, deep=True)
            run._replay_ending = name[len(self.name) :]
            for service in run.services.values():
                service.prepare_replay(number)
            runs.append(run)
        return runs

    @classmethod
    def generate_default_name(cls, test_data: dict) -> str:
        """Generate a descriptive test name from services, protocol, and environment info.

        Follows project naming conventions, e.g.:
        ``"QUIC Client-Server Communication Test"``
        ``"Strace - Shadow QUIC Client-Server Communication Test"``

        The data need not validate: a service whose role is no text counts as
        one of unknown role, and services that are no mapping give no name.
        """
        services = test_data.get("services", {})
        if not services or not isinstance(services, dict):
            return ""

        protocols: set = set()
        role_parts: list = []
        for svc_data in services.values():
            svc = svc_data if isinstance(svc_data, dict) else {}
            proto = svc.get("protocol", {})
            proto_name = proto.get("name", "") if isinstance(proto, dict) else ""
            if proto_name:
                protocols.add(str(proto_name).upper())
            role = (
                proto.get("role", "unknown") if isinstance(proto, dict) else "unknown"
            )
            role_parts.append(role.title() if isinstance(role, str) else "Unknown")

        proto_str = "-".join(sorted(protocols)) if protocols else "Protocol"
        role_str = "-".join(role_parts) if role_parts else ""

        exec_envs = test_data.get("execution_environment", [])
        exec_prefix = ""
        if isinstance(exec_envs, list) and exec_envs:
            exec_types = [
                e["type"]
                for e in exec_envs
                if isinstance(e, dict) and isinstance(e.get("type"), str) and e["type"]
            ]
            if exec_types:
                exec_prefix = " ".join(t.title() for t in exec_types) + " - "

        net_env = test_data.get("network_environment", {})
        net_type = net_env.get("type", "") if isinstance(net_env, dict) else ""
        net_prefix = ""
        if isinstance(net_type, str) and net_type not in ("docker_compose", ""):
            net_prefix = net_type.replace("_", " ").title() + " "

        return f"{exec_prefix}{net_prefix}{proto_str} {role_str} Communication Test".strip()

    @classmethod
    def generate_default_description(cls, test_data: dict) -> str:
        """Generate a test description from services and environment info.

        The data need not validate: a service without an implementation name is
        named by its key, and services that are no mapping give no description.
        """
        services = test_data.get("services", {})
        if not services or not isinstance(services, dict):
            return ""

        svc_parts: list = []
        for svc_name, svc_data in services.items():
            svc = svc_data if isinstance(svc_data, dict) else {}
            impl = svc.get("implementation", {})
            proto = svc.get("protocol", {})
            impl_name = str(
                (impl.get("name") if isinstance(impl, dict) else None) or svc_name
            )
            role = proto.get("role", "") if isinstance(proto, dict) else ""
            svc_parts.append(f"{impl_name} ({role})" if role else impl_name)

        svc_str = " and ".join(svc_parts)

        net_env = test_data.get("network_environment", {})
        net_type = net_env.get("type") if isinstance(net_env, dict) else None
        over = ""
        if isinstance(net_type, str) and net_type:
            over = f" over {net_type.replace('_', ' ')} network"

        return f"Verify communication between {svc_str}{over}."

    @field_validator("services")
    @classmethod
    def validate_services(cls, v: Dict[str, ServiceConfig]) -> Dict[str, ServiceConfig]:
        """Check the services' names, protocol targets and ``depends_on``; name each.

        No service's key or ``name`` may be one the run keeps for its own
        events (``RESERVED_SERVICE_NAMES``). Each service's protocol target
        must be a service of this test. Every name a service's ``depends_on``
        lists must be another service of this test, listed once and not empty.
        The listed names and the names each service's protocol role adds at
        render (``ServiceConfig.role_dependencies``) together must form no
        cycle. ``depends_on`` itself is left as declared.

        Once the checks pass, a service with no ``name`` takes its key as its
        name, as the config loader gives it, so a test built directly from a
        dict names its services too; a name already given is kept. The name
        is set on the service itself, so a ``ServiceConfig`` passed in is
        named in place.

        The checks and the naming run when the services are set: at load, or
        when ``services`` is assigned whole. A later in-place edit of one
        service, such as adding a service to the dict or setting a service's
        ``name``, is not checked.

        Args:
            v: The test's services, by name.

        Returns:
            The services, each with a name.

        Raises:
            ValueError: If there are no services; if a service's key or name
                is "experiment" or "tester_analysis", the service ids of
                the run's own markers; if a protocol target names a
                service the test does not have; if a ``depends_on`` entry is
                empty, names the service itself or a service the test does not
                have, or is listed twice; or if the listed and role-added names
                form a cycle, as a client targeting itself or two clients
                targeting each other do with no entry listed. A reserved-name,
                target or entry message names the service, and the target or
                entry when it has a name ("itself" for an entry that names the
                service). A cycle message names one edge of the
                cycle (a service and the name it depends on), marked "(its
                protocol target)" when only the role adds that name, and the
                whole cycle; the edge's service can differ from the one whose
                entry closes the cycle.
        """
        if not v:
            raise ValueError("Services dictionary cannot be empty")

        # No service may take an id the run keeps for its own events. The key
        # and the name: are compared, not hashed: name: is an untyped extra
        # field, and a list or a mapping there equals no reserved name
        for service_name, service in v.items():
            given_name = getattr(service, "name", None)
            for reserved in RESERVED_SERVICE_NAMES:
                if service_name == reserved or given_name == reserved:
                    raise ValueError(
                        f"Service '{service_name}' is named '{reserved}', "
                        "a name PANTHER keeps for its own run events: "
                        "rename it"
                    )

        # Check for service targets
        for service_name, service in v.items():
            if hasattr(service.protocol, "target") and service.protocol.target:
                if service.protocol.target not in v:
                    raise ValueError(
                        f"Service '{service_name}' targets unknown service '{service.protocol.target}'"
                    )

        cls._check_depends_on(v)

        # The loader copies each key into its service's name: a service built
        # here, not through the loader, takes its key too. name: is an untyped
        # extra field, so a service has one only when it was given
        for service_name, service in v.items():
            if not hasattr(service, "name"):
                service.name = service_name

        return v

    @staticmethod
    def _check_depends_on(services: Dict[str, ServiceConfig]) -> None:
        """Check each service's ``depends_on`` and the graph its role adds.

        Args:
            services: The test's services, by name, whose protocol targets
                are services of the test.

        Raises:
            ValueError: If a ``depends_on`` entry is empty, names the service
                itself or a service the test does not have, or is listed twice;
                the message names the service, and the entry unless it is empty
                ("itself" when the entry names the service).
                Or if the listed and role-added names form a cycle, with entries
                or none; the message names one edge of the cycle, marked "(its
                protocol target)" when only the role adds that name, and the
                whole cycle.
        """
        for service_name, service in services.items():
            seen = set()
            for dependency in service.depends_on:
                if not dependency:
                    raise ValueError(
                        f"Service '{service_name}' has an empty depends_on entry"
                    )
                if dependency == service_name:
                    raise ValueError(f"Service '{service_name}' depends on itself")
                if dependency not in services:
                    raise ValueError(
                        f"Service '{service_name}' depends on unknown service "
                        f"'{dependency}'"
                    )
                if dependency in seen:
                    raise ValueError(
                        f"Service '{service_name}' lists '{dependency}' in "
                        "depends_on more than once"
                    )
                seen.add(dependency)

        added = {
            service_name: [
                name
                for name in service.role_dependencies()
                if name not in service.depends_on
            ]
            for service_name, service in services.items()
        }
        graph = {
            service_name: [*service.depends_on, *added[service_name]]
            for service_name, service in services.items()
        }

        finished = set()
        for start in graph:
            path = [start]
            stack = [(start, iter(graph[start]))]
            while stack:
                service_name, dependencies = stack[-1]
                dependency = next(dependencies, None)
                if dependency is None:
                    stack.pop()
                    path.pop()
                    finished.add(service_name)
                elif dependency in path:
                    cycle = path[path.index(dependency) :] + [dependency]
                    origin = (
                        " (its protocol target)"
                        if dependency in added[service_name]
                        else ""
                    )
                    raise ValueError(
                        f"Service '{service_name}' depends on '{dependency}'"
                        f"{origin}, which closes a cycle: {' -> '.join(cycle)}"
                    )
                elif dependency not in finished:
                    stack.append((dependency, iter(graph[dependency])))
                    path.append(dependency)

    @field_validator("execution_environment")
    @classmethod
    def validate_execution_environment_types(
        cls, value: List[ExecutionEnvironmentConfig], info: ValidationInfo
    ) -> List[ExecutionEnvironmentConfig]:
        """Refuse two enabled execution environments of one type.

        A run gives every entry of a type the settings of the first one, so a
        second entry's own settings would never be read. A disabled entry is
        not counted, nor given a position: loading a YAML file leaves it out
        before the test is built, while a test built directly keeps it, and
        both then name the same positions. The check runs when
        execution_environment is set, at a build or by assignment; a list
        changed in place is not checked until the test is rebuilt.

        Args:
            value: The test's execution environments.
            info: The validation context; its data holds the test's name when
                the name is valid.

        Returns:
            The value, unchanged.

        Raises:
            ValueError: If two enabled entries have one type; the message
                names the test, each repeated type and the positions of its
                entries among the enabled ones, counted from 1.
        """
        positions: Dict[str, List[str]] = {}
        enabled = [environment for environment in value if environment.enabled]
        for position, environment in enumerate(enabled, start=1):
            positions.setdefault(environment.type, []).append(str(position))
        repeated = [
            f"'{env_type}' at positions {', '.join(found[:-1])} and {found[-1]}"
            for env_type, found in positions.items()
            if len(found) > 1
        ]
        if repeated:
            raise ValueError(
                f"Test '{info.data.get('name', '?')}' lists a type more than once "
                f"in its execution_environment: {'; '.join(repeated)} (counting "
                "enabled entries only). A run gives every entry of a type the "
                "first one's settings: keep one enabled entry of each type"
            )
        return value

    @field_validator("execution_environment", "services")
    @classmethod
    def validate_execution_environment_services(
        cls,
        value: Union[List[ExecutionEnvironmentConfig], Dict[str, ServiceConfig]],
        info: ValidationInfo,
    ) -> Union[List[ExecutionEnvironmentConfig], Dict[str, ServiceConfig]]:
        """Check the execution environments against the services they wrap.

        It reads the other field from the fields already validated. When a
        test is built, services is validated after execution_environment, so
        the check runs once, at services. On an assignment it runs only when
        execution_environment or services is assigned, and a refusal leaves
        the test as it was. A change made in place to a nested value is not
        checked until the test is rebuilt from its data
        (``TestConfig(**test.model_dump())``, ``clone`` or ``merge``); passing
        the instance on, as ``TestConfig.model_validate(test)`` or
        ``ExperimentConfig(tests=[test])``, does not check it.

        Each services list must name services of the test. An environment
        listed after ``iterations`` must wrap every service ``iterations``
        wraps: otherwise the services it leaves out keep the ``iterations``
        loop while the ones it wraps run once, so an IUT run is no longer
        paired with a tester run. The check skips an ``iterations`` entry that
        runs once (its count is 1, the default; it writes no wrapper) and a
        test with no IUT (there is no IUT run to pair). A services list gives
        the services an environment wraps; without one, ``iterations`` wraps
        every service and any other type wraps each service whose
        implementation type is not testers. Either way, ``gdb``, ``gperf_cpu``
        and ``gperf_heap`` do not wrap a service whose implementation sets the
        flag they read (``debug_compatible`` or ``gperf_compatible``) to false.

        Args:
            value: The execution environments or the services being validated.
            info: The validation context; its data holds the other field when
                that field is validated and valid.

        Returns:
            The value, unchanged.

        Raises:
            ValueError: If an execution environment's services list names a
                service the test does not have (the message names the
                environment, the name and the test's services), or if, in a
                test with an IUT, an environment listed after an
                ``iterations`` that runs more than once does not wrap every
                service that ``iterations`` wraps (the message names every
                such later environment and the services it leaves out, states
                the rule, and names the changes that, made together, make
                them all wrap those services; a services list to give is
                named whole, with the services the environment already
                selects).
        """
        if info.field_name == "services":
            environments, services = info.data.get("execution_environment"), value
        else:
            environments, services = value, info.data.get("services")
        if environments is None or services is None:
            return value
        for environment in environments:
            for name in environment.services or []:
                if name not in services:
                    raise ValueError(
                        f"Execution environment '{environment.type}' lists "
                        f"unknown service '{name}' in its services; the test's "
                        f"services are {', '.join(services)}"
                    )
        if not cls._iut_names(services):
            # No IUT: no IUT run is left unpaired with a tester run.
            return value
        for index, environment in enumerate(environments):
            # An iterations entry that runs once writes no wrapper
            # (IterationsEnvironment, whose count defaults to 1). A count that
            # is not an int is left to the plugin's config and still checked.
            count = getattr(environment, "iterations", 1)
            count_is_int = isinstance(count, int) and not isinstance(count, bool)
            if environment.type != "iterations" or (count_is_int and count <= 1):
                continue
            refusal = cls._iterations_order_refusal(
                cls._wrapped_services(environment, services),
                environments[index + 1 :],
                services,
            )
            if refusal:
                raise ValueError(refusal)
        return value

    @classmethod
    def _iterations_order_refusal(
        cls,
        looped: List[str],
        later_environments: List[ExecutionEnvironmentConfig],
        services: Dict[str, ServiceConfig],
    ) -> Optional[str]:
        """Say which environments listed after ``iterations`` leave out its services.

        Args:
            looped: The names of the services the ``iterations`` entry wraps.
            later_environments: The execution environments listed after it.
            services: The test's services, by name.

        Returns:
            One message naming every later environment that does not wrap each
            looped service, the services it leaves out, the rule, and the
            changes that, made together, make them all wrap those services; or
            None when each of them wraps every looped service.
        """
        left_out = []
        turned_off_by_flag: Dict[str, List[str]] = {}
        list_fixes = []
        named_iterations = False
        for later in later_environments:
            wrapped = cls._wrapped_services(later, services)
            left = [name for name in looped if name not in wrapped]
            if not left:
                continue
            skipped = cls._skipped_by_flag(later, services)
            turned_off = [name for name in left if name in skipped]
            reason = ""
            if turned_off:
                flag = ExecutionEnvironmentConfig.compatibility_flags[later.type]
                reason = (
                    f" ({', '.join(turned_off)}: its implementation sets "
                    f"{flag} to false)"
                )
                # Two types can read one flag: both leave out the same looped
                # services, those it turns off, so it is named once.
                turned_off_by_flag[flag] = turned_off
            left_out.append(
                f"'{later.type}' is listed after 'iterations' and does not wrap "
                f"{', '.join(left)}{reason}, which 'iterations' wraps"
            )
            named_iterations = named_iterations or later.type == "iterations"
            # No services list wraps a service its flag turns off. With the
            # flag set to true, a service the environment still does not
            # select needs the services list as well. The list named is the
            # whole one to write, so no service it already selects is dropped.
            selected = cls._selected_services(later, services)
            if any(name not in selected for name in left):
                whole = [name for name in services if name in {*selected, *looped}]
                list_fix = (
                    f"give '{later.type}' a services list naming {', '.join(whole)}"
                )
                # A disabled entry can share its type with an enabled one.
                if list_fix not in list_fixes:
                    list_fixes.append(list_fix)
        if not left_out:
            return None
        fix = " and ".join(
            [
                *(
                    f"set {flag} to true for {', '.join(names)}"
                    for flag, names in turned_off_by_flag.items()
                ),
                *list_fixes,
            ]
        )
        # Listing iterations last does not help an entry that is iterations.
        if named_iterations:
            fix = fix[0].upper() + fix[1:]
        else:
            fix = f"List 'iterations' last, or {fix}"
        return (
            f"Execution environment {', and '.join(left_out)}: an environment "
            "listed after 'iterations' must wrap every service 'iterations' "
            f"wraps. {fix}"
        )

    def environment_wrapping(
        self, service_name: str
    ) -> Optional[ExecutionEnvironmentConfig]:
        """Return the execution environment whose wrapper runs on a service.

        Of the wrappers written for one service, only the last runs, so this
        is the last entry of ``environments_wrapping``.

        Args:
            service_name: The service's name in this test.

        Returns:
            The first entry of the type whose wrapper runs on the service, or
            None when no execution environment wraps it.
        """
        wrapping = self.environments_wrapping(service_name)
        return wrapping[-1] if wrapping else None

    def environments_wrapping(
        self, service_name: str
    ) -> List[ExecutionEnvironmentConfig]:
        """Return each execution environment that wraps a service.

        Every entry of ``execution_environment`` sets up a plugin, in the
        list's order, and each plugin takes the settings of the first entry
        of its type. So the list is walked in order, each entry read as the
        first entry of its type; an ``iterations`` entry that runs once (its
        count is 1, the default) writes no wrapper and is skipped; and each
        other entry that wraps the service (``_wrapped_services``) is kept.
        Without a ``services`` list, only ``iterations`` is read as wrapping
        testers: a plugin's ``wraps_testers_by_default`` is not read here.

        Args:
            service_name: The service's name in this test.

        Returns:
            The entries, in the list's order, each as the first entry of its
            type; empty when no execution environment wraps the service.
        """
        first_of_type: Dict[str, ExecutionEnvironmentConfig] = {}
        for environment in self.execution_environment:
            first_of_type.setdefault(environment.type, environment)
        wrapping = []
        for environment in self.execution_environment:
            settings = first_of_type[environment.type]
            count = getattr(settings, "iterations", 1)
            count_is_int = isinstance(count, int) and not isinstance(count, bool)
            if settings.type == "iterations" and count_is_int and count <= 1:
                continue
            if service_name in self._wrapped_services(settings, self.services):
                wrapping.append(settings)
        return wrapping

    @staticmethod
    def _skipped_by_flag(
        environment: ExecutionEnvironmentConfig, services: Dict[str, ServiceConfig]
    ) -> List[str]:
        """Return the services an environment's compatibility flag turns off.

        Args:
            environment: One of the test's execution environments.
            services: The test's services, by name.

        Returns:
            The names of the services whose implementation sets the flag the
            environment's type reads (``compatibility_flags``) to false, in
            the services' order; none for a type that reads no flag.
        """
        flag = ExecutionEnvironmentConfig.compatibility_flags.get(environment.type)
        if flag is None:
            return []
        return [
            name
            for name, service in services.items()
            if not getattr(service.implementation, flag, True)
        ]

    @staticmethod
    def _wrapped_services(
        environment: ExecutionEnvironmentConfig, services: Dict[str, ServiceConfig]
    ) -> List[str]:
        """Return the names of the services an execution environment wraps.

        Args:
            environment: One of the test's execution environments.
            services: The test's services, by name.

        Returns:
            The names of the services the environment selects
            (``_selected_services``), in that order, less each service whose
            implementation turns the environment's type off
            (``_skipped_by_flag``).
        """
        skipped = TestConfig._skipped_by_flag(environment, services)
        return [
            name
            for name in TestConfig._selected_services(environment, services)
            if name not in skipped
        ]

    @staticmethod
    def _selected_services(
        environment: ExecutionEnvironmentConfig, services: Dict[str, ServiceConfig]
    ) -> List[str]:
        """Return the names of the services an execution environment selects.

        These are the services it wraps once every implementation sets the
        flag its type reads to true: the flag is not read here.

        Args:
            environment: One of the test's execution environments.
            services: The test's services, by name.

        Returns:
            The names in the environment's services list; without one, every
            service's name for ``iterations`` and, for any other type, the
            name of each service whose implementation type is not testers, in
            the services' order.
        """
        if environment.services is not None:
            return list(environment.services)
        if environment.type == "iterations":
            return list(services)
        return TestConfig._iut_names(services)

    @staticmethod
    def _iut_names(services: Dict[str, ServiceConfig]) -> List[str]:
        """Return the names of the services whose implementation type is not testers.

        Args:
            services: The test's services, by name.

        Returns:
            The names, in the services' order.
        """
        iuts = []
        for name, service in services.items():
            # A configured type is stored as its string; a default may stay
            # an enum member.
            implementation_type = service.implementation.type
            if (
                getattr(implementation_type, "value", implementation_type)
                != ImplementationType.TESTERS.value
            ):
                iuts.append(name)
        return iuts

    def get_service_dependencies(self) -> Dict[str, List[str]]:
        """Get the services each service's protocol role makes it depend on.

        A client depends on its protocol target. A server or a peer depends on
        none here: a target it sets names only its peer
        (``ServiceConfig.role_dependencies``).

        Returns:
            Dictionary mapping service names to their dependencies
        """
        return {
            service_name: service.role_dependencies()
            for service_name, service in self.services.items()
        }

    def get_execution_order(self) -> List[str]:
        """Get service execution order based on dependencies.

        Each client comes after the service it targets
        (``get_service_dependencies``); otherwise services keep their
        configured order. A declared ``depends_on`` orders only Docker
        Compose's start, not setup.

        Returns:
            List of service names in execution order
        """
        # Simple topological sort
        dependencies = self.get_service_dependencies()
        ordered = []
        visited = set()

        def visit(service: str):
            if service in visited:
                return
            visited.add(service)

            for dep in dependencies.get(service, []):
                visit(dep)

            ordered.append(service)

        for service in self.services:
            visit(service)

        return ordered


class ExperimentConfig(BaseConfig):
    """Top-level configuration containing one or more independent tests.

    Each test runs in isolation with its own network environment and services.
    """

    tests: List[TestConfig] = Field(..., description="List of test configurations")
    metadata: Optional[ExperimentMetadata] = Field(
        None, description="Experiment metadata"
    )

    @field_validator("tests")
    @classmethod
    def validate_tests(cls, v):
        """Validate tests list."""
        if not v:
            raise ValueError("At least one test must be defined")

        # Check for unique test names
        names = [test.name for test in v]
        if len(names) != len(set(names)):
            raise ValueError("Test names must be unique")

        # A replay runs under a name of its own, which no other run may have
        runs: Dict[str, str] = {}
        for index, test in enumerate(v):
            for name in test.replay_names():
                if name in runs:
                    raise ValueError(
                        f"Test names must be unique: '{name}' names a run of "
                        f"both test '{runs[name]}' and test '{test.name}'"
                    )
                runs[name] = test.name

            # A run's folder is "<place in the file>_<name>", each character
            # that is no ASCII letter or digit replaced by one "_"
            length = len(f"{index}_{name.strip()}")
            if test.iterations > 1 and length > _LONGEST_FOLDER_NAME:
                raise ValueError(
                    f"Test name too long to replay: a replay of '{test.name}' "
                    f"would have a folder name of {length} bytes, and at most "
                    f"{_LONGEST_FOLDER_NAME} fit; shorten the test's name by "
                    f"{length - _LONGEST_FOLDER_NAME}"
                )

        return v

    def get_test_by_name(self, name: str) -> Optional[TestConfig]:
        """Get test configuration by name.

        Args:
            name: Test name

        Returns:
            Test configuration or None
        """
        for test in self.tests:
            if test.name == name:
                return test
        return None

    def get_all_services(self) -> Dict[str, ServiceConfig]:
        """Get the services of all tests, one per "<test>/<service>" key.

        Keys are "<test>/<service>": a "/" inside a test or service name, or a
        same-named test appended in place, can make two services share a key,
        and only the later is kept.

        Returns:
            Dictionary of service configurations
        """
        all_services = {}

        for test in self.tests:
            for service_name, service in test.services.items():
                key = f"{test.name}/{service_name}"
                all_services[key] = service

        return all_services
