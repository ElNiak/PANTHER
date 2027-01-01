"""Base execution environment class that eliminates code duplication across execution environment plugins.

This module provides a standardized base class that combines all common mixins and interfaces,
implements boilerplate methods, and defines the template for execution environment plugins.
"""

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, ClassVar, Dict, List, Tuple

from panther.config.core.models.environment import EnvironmentConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.service import ImplementationType
from panther.core.command_processor.mixins import CommandModificationMixin
from panther.core.events.base.event_base import BaseEvent
from panther.core.observer.management.event_manager import EventManager
from panther.core.outputs.output_environment_mixins import StandardOutputCollectorMixin
from panther.core.utils import log_omega_config_summary
from panther.core.utils.string_representation_mixin import StringRepresentationMixin
from panther.plugins.environments.execution_environment.execution_environment_interface import (
    IExecutionEnvironment,
)
from panther.plugins.environments.execution_environment_mixin import (
    ExecutionEnvironmentMixin,
)
from panther.plugins.services.services_interface import IServiceManager

if TYPE_CHECKING:
    from panther.config.core.models.experiment import TestConfig
    from panther.plugins.plugin_manager import PluginManager


class BaseExecutionEnvironment(
    ExecutionEnvironmentMixin,
    StandardOutputCollectorMixin,
    CommandModificationMixin,
    IExecutionEnvironment,
    StringRepresentationMixin,
    ABC,
):
    """Base class for all execution environment plugins.

    This class eliminates code duplication by providing common implementations
    of boilerplate methods and standardizing the plugin structure.

    Attributes:
        env_config_to_test: Configuration specific to the environment being tested
        output_dir: Directory where output files will be stored
        env_type: Type of the environment
        env_sub_type: Sub-type of the environment
        event_manager: Manager for handling events
        global_config: Global configuration settings
        services_managers: List of service managers
        test_config: Configuration for the test
        plugin_manager: Plugin manager instance
        logger: Logger for logging information
        wraps_testers_by_default: Whether the environment wraps testers when
            its config sets no services list (a class attribute)
    """

    # Without a services list, a debugging or profiling environment wraps the
    # IUTs only, so the tester's own run is not slowed or stopped by it.
    wraps_testers_by_default: ClassVar[bool] = False

    def __init__(
        self,
        env_config_to_test: EnvironmentConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
    ):
        """Initialize the base execution environment.

        Args:
            env_config_to_test: Configuration specific to the environment
            output_dir: Directory where output files will be stored
            env_type: Type of the environment
            env_sub_type: Sub-type of the environment
            event_manager: Manager for handling events
        """
        super().__init__(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )
        # Use standardized environment initialization from mixin
        self.standardized_environment_initialization(
            env_config_to_test, output_dir, env_type, env_sub_type, event_manager
        )

    def initialize(
        self,
        test_config: "TestConfig",
        output_dir: str,
        event_manager: EventManager,
        global_config: GlobalConfig,
    ) -> bool:
        """Initialize the execution environment with configuration settings.

        Args:
            test_config: Test configuration to use for this environment
            output_dir: Directory to write environment files
            event_manager: Shared event manager instance for emitting events
            global_config: Global configuration settings

        Returns:
            bool: True if initialization succeeded, False otherwise
        """
        raise NotImplementedError(
            "Each plugin must implement its own initialization logic"
        )

    # --- Plugin config helpers ---

    def _get_config_value(self, field_name: str, default: Any = None) -> Any:
        """Get a config value directly from env_config_to_test."""
        return getattr(self.env_config_to_test, field_name, default)

    def is_service_compatible(self, service: IServiceManager) -> bool:
        """Say whether this environment can wrap a service it selected.

        setup_environment calls it on each service the selection keeps and
        passes on only the services for which it returns True. The default
        accepts every service; an environment whose tool cannot run some
        services overrides it, and the override may log why it skips one.

        Args:
            service: A service manager the environment's services selection
                kept.

        Returns:
            bool: True if the environment can wrap the service.
        """
        return True

    def _selected_services(
        self, services_managers: List[IServiceManager]
    ) -> List[IServiceManager]:
        """Return the services this environment wraps, in their given order.

        A services list in the environment's config keeps the services it
        names. Without one, a tester (a service whose implementation type is
        testers) is kept only when the class sets wraps_testers_by_default.
        Each service left out gets an INFO line naming it. A listed name with
        no service here is not an error: the network environment can set the
        environment up for one service at a time, and loading refuses a name
        the test does not have.

        Args:
            services_managers: The service managers the setup was given.

        Returns:
            List[IServiceManager]: The selected service managers.
        """
        names = getattr(self.env_config_to_test, "services", None)
        if not isinstance(names, (list, tuple)):
            names = None
        selected = []
        for service in services_managers:
            service_name = getattr(service, "service_name", service.__class__.__name__)
            if names is not None:
                if service_name not in names:
                    self.logger.info(
                        "The %s environment does not wrap service %s: its "
                        "services list does not name it",
                        self.env_sub_type,
                        service_name,
                    )
                    continue
            elif not self.wraps_testers_by_default and self._is_tester(service):
                self.logger.info(
                    "The %s environment does not wrap tester %s: without a "
                    "services list it wraps IUTs only; list it, with the IUTs "
                    "to keep, in its services list to wrap it",
                    self.env_sub_type,
                    service_name,
                )
                continue
            selected.append(service)
        return selected

    @staticmethod
    def _is_tester(service: IServiceManager) -> bool:
        """Say whether a service's config gives its implementation type as testers.

        The type is compared case-insensitively: a loaded config holds the
        validated lowercase value, but an object built without validation
        keeps the spelling it was given, such as ``TESTERS``.

        Args:
            service: A service manager.

        Returns:
            bool: True if the service's implementation type is testers.
        """
        implementation = getattr(
            getattr(service, "service_config_to_test", None), "implementation", None
        )
        kind = getattr(implementation, "type", None)
        return str(getattr(kind, "value", kind)).lower() == (
            ImplementationType.TESTERS.value
        )

    def _do_deploy_services(self):
        """Implementation of service deployment.

        For execution environments, deployment is typically handled
        by the network environment, so this is usually a no-op.
        """
        self.logger.debug(
            f"{self.__class__.__name__} deployment: no specific deployment needed"
        )

    def _do_teardown_environment(self):
        """Implementation of environment teardown."""
        self.logger.debug(f"{self.__class__.__name__} teardown: cleaning up resources")

    def handle_event(self, event: BaseEvent):
        """Handle events sent to this execution environment.

        Args:
            event: The event to handle
        """
        event_type = type(event).__name__
        self.logger.debug(f"{self.__class__.__name__} received event: %s", event_type)

        # Handle common environment-specific events
        if event_type == "ServiceStartedEvent":
            self.logger.debug(
                "Service started, environment monitoring should be active"
            )
        elif event_type == "ServiceStoppedEvent":
            self.logger.debug("Service stopped, environment collection complete")
        else:
            self.logger.debug("Unhandled event type: %s", event_type)

    def setup_environment(
        self,
        services_managers: List[IServiceManager],
        test_config: "TestConfig",
        global_config: GlobalConfig,
        timestamp: str,
        plugin_manager: "PluginManager",
    ):
        """Default implementation of environment setup.

        This method provides common setup patterns and can be extended by
        subclasses. The plugin-specific setup receives only the services the
        environment selects (``_selected_services``) and accepts
        (``is_service_compatible``). After it, when that list is not empty,
        the environment's update_environment runs once with the same list and
        the references this setup stored. The list holds what the environment
        selected and accepted, not what it wrapped: update_environment is
        skipped when no given service is both selected and accepted, and still
        runs when the plugin-specific setup writes no wrapper for an accepted
        service (iterations with one iteration). It runs after the
        plugin-specific setup has run, so an exception from update_environment
        ends the setup with that setup's commands left in place, and an
        exception from the plugin-specific setup (or from the shared setup
        before it) ends the setup before update_environment is reached.
        It runs in PANTHER's own process, so whatever it changes, such as a
        resource limit, changes PANTHER and the commands PANTHER starts, never
        a container.

        Args:
            services_managers: List of service managers
            test_config: Test configuration
            global_config: Global configuration
            timestamp: Timestamp for this execution
            plugin_manager: Plugin manager instance
        """
        self.logger.debug(f"Services managers count: {len(services_managers)}")
        self.logger.debug(
            f"Service names: {[getattr(s, 'service_name', s.__class__.__name__) for s in services_managers]}"
        )

        # Use standardized setup from mixin
        self.setup_execution_environment(
            services_managers, test_config, global_config, timestamp, plugin_manager
        )

        # Log configuration for debugging using summarizer
        log_omega_config_summary(self.logger, "Test Config", self.test_config)
        log_omega_config_summary(self.logger, "Global Config", self.global_config)

        # Call plugin-specific setup
        self.logger.debug(
            f"About to call _setup_plugin_specific_environment for {self.__class__.__name__}"
        )
        wrapped_services = [
            service
            for service in self._selected_services(services_managers)
            if self.is_service_compatible(service)
        ]
        self._setup_plugin_specific_environment(wrapped_services, timestamp)
        self.logger.debug(
            f"Completed _setup_plugin_specific_environment for {self.__class__.__name__}"
        )
        # update_environment runs here, in PANTHER's own process, never in a
        # container, after the plugin-specific setup's commands are in place.
        # It is skipped when the environment selects and accepts no given
        # service, and still runs for an accepted service the plugin-specific
        # setup writes no wrapper for (iterations with one iteration).
        if wrapped_services:
            self.update_environment(
                execution_environment=[self],
                global_config=self.global_config,
                plugin_manager=self.plugin_manager,
                services_managers=wrapped_services,
                test_config=self.test_config,
            )
        self.logger.debug("Execution environment set up: %s", self.get_verbose_string())

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get output patterns specific to this execution environment.

        Override this method in subclasses to provide custom patterns.

        Returns:
            List of (output_type, filename_pattern) tuples
        """
        # Default patterns for execution environments
        return [
            ("profile", f"{self.env_sub_type}_{{service_name}}.log"),
            ("summary", f"{self.env_sub_type}_summary_{{service_name}}.txt"),
            ("raw", f"{self.env_sub_type}_raw_{{service_name}}.dat"),
        ]

    def get_additional_output_discovery_patterns(self) -> Dict[str, List[str]]:
        """Get additional patterns for discovering outputs.

        Override this in subclasses to provide custom discovery patterns.

        Returns:
            Dict mapping output types to lists of glob patterns
        """
        return {}

    @abstractmethod
    def _setup_plugin_specific_environment(
        self, services_managers: List[IServiceManager], timestamp: str
    ):
        """Plugin-specific environment setup logic.

        This method must be implemented by each plugin to provide its specific
        environment configuration and service modifications.

        Args:
            services_managers: The service managers setup_environment passes:
                the ones the environment selected and is_service_compatible
                accepts
            timestamp: Timestamp for this execution (useful for file naming)
        """
        raise NotImplementedError(
            "Each plugin must implement its specific environment setup"
        )

    @abstractmethod
    def to_command(self, *args, **kwargs) -> str:
        """Generate the prefix that wraps the service's main command.

        This method must be implemented by each plugin to provide its specific
        command generation logic. The prefix does not end in "$@":
        ExecutionEnvironmentCommandBuilder.add_wrapper_command appends ' "$@"'
        and writes the wrapper to the service's wrapper file, and the
        entrypoint replaces "$@" with the service's command.

        Returns:
            str: Wrapper prefix for this environment, without "$@"
        """
        raise NotImplementedError(
            "Each plugin must implement its command generation logic"
        )

    def _get_key_attributes(self) -> Dict[str, Any]:
        """Get key attributes for string representation."""
        attrs = super()._get_key_attributes()

        # Show service count instead of full list
        # An empty list omits services=; a loaded test always has a service
        # (TestConfig.validate_services).
        if hasattr(self, "services_managers") and self.services_managers:
            attrs["services"] = len(self.services_managers)

        return attrs
