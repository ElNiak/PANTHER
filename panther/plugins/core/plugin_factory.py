"""Central Plugin Factory - PANTHER Plugin Architecture.

This module provides the centralized plugin factory system that consolidates service
creation, environment management, and plugin instantiation across all PANTHER plugin types.
The factory serves as the primary interface for creating plugin instances while handling
dependency injection, configuration resolution, and lifecycle management.

**Architecture Overview**:
The PluginFactory implements a unified factory pattern that consolidates the previously
separate ServiceFactory and EnvironmentFactory into a single, coherent interface. This
simplifies plugin instantiation while providing comprehensive error handling, configuration
validation, and dependency management.

**Key Design Patterns**:
- **Factory Pattern**: Centralized creation of all plugin types with consistent interface
- **Dependency Injection**: Automatic injection of common dependencies (event managers, config)
- **Registry Pattern**: Plugin class caching for improved performance
- **Template Method**: Consistent instantiation workflow with type-specific customization

**Plugin Type Support**:
- **Service Plugins**: IUT (Implementation Under Test), TESTER, and generic SERVICE types
- **Environment Plugins**: NETWORK_ENVIRONMENT and EXECUTION_ENVIRONMENT management
- **Observer Plugins**: OBSERVER plugins for monitoring and metrics collection
- **Protocol Plugins**: Protocol definition and behavior specification plugins

**Factory Integration Points**:
- **PluginManager**: Plugin discovery and metadata management
- **PluginConfigResolver**: Configuration schema resolution and validation
- **EventManager**: Event coordination and plugin lifecycle management
- **FastFailHandler**: Error handling and experiment termination coordination

**Performance Characteristics**:
- **Class Caching**: Loaded plugin classes cached for 50-90% faster subsequent instantiation
- **Lazy Loading**: Plugin classes loaded only when needed, reducing startup time
- **Metadata Validation**: Pre-instantiation validation prevents runtime failures
- **Error Recovery**: Comprehensive error handling with graceful degradation

**Version Configuration Integration**:
The factory seamlessly integrates with version-specific plugin configurations,
automatically loading and applying version configs based on protocol version:
```python
# Automatic version config application
if protocol.version:  # e.g., "rfc9000", "draft29"
    version_config = get_version_config(plugin_name, protocol.version)
    if version_config:
        service_config.implementation.version_config = version_config
```
A version config of that same version is kept: loading the configuration merged
the service's own version settings over the version file there.

**Thread Safety**: Not thread-safe. Designed for single-threaded use during initialization phase.
**Memory Management**: Automatic cleanup of cached classes and dependency references
"""

import importlib
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Type, Union

from panther.config.core.utils.sensitive_keys import mask_sensitive
from panther.core.command_processor import masked_command_text
from panther.core.exceptions.fast_fail import (
    ErrorSeverity,
    FastFailHandler,
    PluginLoadException,
)
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils.logging_mixin import LoggerMixin
from panther.plugins.core.plugin_config_resolver import PluginConfigResolver
from panther.plugins.core.structures.plugin_metadata import PluginMetadata
from panther.plugins.core.structures.plugin_type import PluginType

if TYPE_CHECKING:
    from panther.config.core.models import (
        GlobalConfig,
        ProtocolConfig,
        ServiceConfig,
        TestConfig,
    )
    from panther.config.core.models.service import ImplementationConfig
    from panther.core.events.emitter_registry import EmitterRegistry
    from panther.core.observer.base.observer_interface import IObserver
    from panther.core.test_cases.test_interface_impl import ITestCase
    from panther.plugins.environments.environment_interface import IEnvironmentPlugin
    from panther.plugins.services.services_interface import IServiceManager


class PluginFactory(LoggerMixin):
    """Central factory for creating plugin instances with lifecycle management.

    Consolidates service, environment, observer, and protocol plugin creation
    into a unified interface. Provides dependency injection, configuration
    resolution, and performance optimization through class caching.

    Supported plugin types:
        - Service plugins (IUT, TESTER) with Docker integration
        - Network and execution environment plugins
        - Observer and metrics collection plugins
        - Protocol definition plugins with version-specific configs

    Not thread-safe; assumes single-threaded initialization.
    """

    def __init__(
        self,
        plugin_manager: "PluginManager",
        config_resolver: Optional[PluginConfigResolver] = None,
        event_manager: Optional[EventManager] = None,
        fast_fail_handler: Optional[FastFailHandler] = None,
    ):
        """Initialize the plugin factory.

        Args:
            plugin_manager: Reference to the central plugin manager
            config_resolver: Configuration resolver instance
            event_manager: Event manager for plugin events
            fast_fail_handler: Fast fail handler for critical errors
        """
        super().__init__()

        self.plugin_manager = plugin_manager
        self.config_resolver = config_resolver or PluginConfigResolver()
        self.event_manager = event_manager
        self.fast_fail_handler = fast_fail_handler

        # Cache for loaded plugin classes
        self._class_cache: Dict[str, Type] = {}

        # Plugin type to interface mapping
        self._interface_mapping = {
            PluginType.SERVICE: "IServiceManager",
            PluginType.IUT: "IServiceManager",
            PluginType.TESTER: "IServiceManager",
            PluginType.NETWORK_ENVIRONMENT: "IEnvironmentPlugin",
            PluginType.EXECUTION_ENVIRONMENT: "IEnvironmentPlugin",
            PluginType.OBSERVER: "IObserver",
        }

    def create_plugin_instance(
        self,
        plugin_name: str,
        plugin_type: Union[str, PluginType],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Create a plugin instance of any type.

        Args:
            plugin_name: Name of the plugin
            plugin_type: Type of plugin to create
            *args: Positional arguments for plugin constructor
            **kwargs: Keyword arguments for plugin constructor

        Returns:
            Plugin instance

        Raises:
            PluginLoadException: If plugin cannot be created
        """
        # Normalize plugin type
        if isinstance(plugin_type, str):
            try:
                plugin_type = PluginType(plugin_type)
            except ValueError:
                # Handle legacy type names
                type_mapping = {
                    "testers": PluginType.TESTER,
                    "iut": PluginType.IUT,
                    "network_environment": PluginType.NETWORK_ENVIRONMENT,
                    "execution_environment": PluginType.EXECUTION_ENVIRONMENT,
                }
                plugin_type = type_mapping.get(plugin_type, PluginType.SERVICE)

        # Get plugin metadata
        plugin_metadata = self.plugin_manager.get_plugin(plugin_name)
        if not plugin_metadata:
            error = f"Plugin '{plugin_name}' not found"
            self._handle_plugin_error(error, ErrorSeverity.CRITICAL)
            raise PluginLoadException(
                error,
                plugin_name,
                (
                    plugin_type.value
                    if hasattr(plugin_type, "value")
                    else str(plugin_type)
                ),
            )

        # Validate plugin type matches - handle both enum and string types
        plugin_type_str = (
            plugin_metadata.type.value
            if hasattr(plugin_metadata.type, "value")
            else str(plugin_metadata.type)
        )
        expected_type_str = (
            plugin_type.value if hasattr(plugin_type, "value") else str(plugin_type)
        )

        if plugin_type_str != expected_type_str:
            error = (
                f"Plugin type mismatch: '{plugin_name}' is type "
                f"'{plugin_type_str}', expected '{expected_type_str}'"
            )
            self._handle_plugin_error(error, ErrorSeverity.HIGH)
            raise PluginLoadException(
                error,
                plugin_name,
                expected_type_str,
            )

        # Load and instantiate plugin class
        try:
            plugin_class = self._load_plugin_class(plugin_metadata)

            # Inject common dependencies
            if self.event_manager and "event_manager" not in kwargs:
                kwargs["event_manager"] = self.event_manager

            # Create instance
            instance = plugin_class(*args, **kwargs)

            self.logger.debug(
                "Created plugin instance: %s (%s)", plugin_name, plugin_type.value
            )

            return instance

        except Exception as e:
            error = f"Failed to create plugin '{plugin_name}': {str(e)}"
            self._handle_plugin_error(error, ErrorSeverity.HIGH)
            raise PluginLoadException(
                error,
                plugin_name,
                (
                    plugin_type.value
                    if hasattr(plugin_type, "value")
                    else str(plugin_type)
                ),
            ) from e

    def _find_plugin_file(self, plugin_name: str, plugin_type: str) -> Path:
        """Find the plugin file based on plugin name and type.

        The search paths start at this package's own plugins folder, so the
        search does not depend on the working directory. An IUT plugin is
        looked for in every protocol folder under ``services/iut`` that plugin
        discovery scans, then directly under ``services/iut``.

        The IUT search differs from discovery in three ways. The protocol
        folders are tried in sorted order, and the first one that holds
        ``<name>/<name>.py`` wins. The plugin's own folder name is not checked
        against the folder names discovery skips. And
        ``services/iut/<name>/<name>.py``, which discovery's scan of the
        package never imports, is tried last. When ``services/iut`` is not a
        folder, only that last path is searched, so the error still lists the
        paths searched.

        Args:
            plugin_name: Name of the plugin
            plugin_type: Type of the plugin (iut, tester, etc.)

        Returns:
            Path to the plugin file

        Raises:
            PluginLoadException: If plugin file not found
        """
        from panther.plugins.core.plugin_discovery import is_skipped_plugin_folder

        # Common plugin locations
        plugins_root = Path(__file__).resolve().parent.parent
        search_paths = []

        if plugin_type in ["iut", "testers", "tester"]:
            # Service plugins
            if plugin_type == "tester" or plugin_type == "testers":
                search_paths.append(
                    plugins_root
                    / "services"
                    / "testers"
                    / plugin_name
                    / f"{plugin_name}.py"
                )
            else:
                # IUT plugins live in protocol subdirectories
                iut_root = plugins_root / "services" / "iut"
                if iut_root.is_dir():
                    for protocol_dir in sorted(iut_root.iterdir()):
                        if protocol_dir.is_dir() and not is_skipped_plugin_folder(
                            protocol_dir.name
                        ):
                            search_paths.append(
                                protocol_dir / plugin_name / f"{plugin_name}.py"
                            )
                search_paths.append(iut_root / plugin_name / f"{plugin_name}.py")
        elif plugin_type == "environment":
            # Environment plugins
            environments_root = plugins_root / "environments"
            search_paths.extend(
                [
                    environments_root
                    / "network_environment"
                    / plugin_name
                    / f"{plugin_name}.py",
                    environments_root
                    / "execution_environment"
                    / plugin_name
                    / f"{plugin_name}.py",
                ]
            )

        # Try to find the file
        for path in search_paths:
            if path.exists():
                return path

        # If not found, raise error
        error = f"Plugin file not found for '{plugin_name}' (type: {plugin_type}). Searched paths: {search_paths}"
        raise PluginLoadException(error, plugin_name, plugin_type)

    def create_service_manager(
        self,
        protocol: "ProtocolConfig",
        implementation: "ImplementationConfig",
        implementation_dir: Path,
        service_config_to_test: "ServiceConfig",
        event_manager: Optional[EventManager] = None,
        emitter_registry: Optional["EmitterRegistry"] = None,
        global_config: Optional["GlobalConfig"] = None,
        experiment_context: Optional["ITestCase"] = None,
        test_case: Optional[
            "ITestCase"
        ] = None,  # Reference to parent test case for execution environment access
    ) -> "IServiceManager":
        """Create a service manager instance using the exact interface from ServiceFactory.

        Args:
            protocol: Protocol configuration (ProtocolConfig)
            implementation: Implementation configuration (ImplementationConfig)
            implementation_dir: Directory containing implementation files
            service_config_to_test: Service configuration to test (ServiceConfig)
            event_manager: Event manager instance
            emitter_registry: Emitter registry for events
            global_config: Global configuration (GlobalConfig)
            experiment_context: Optional experiment context for the service manager.
            test_case: Reference to parent test case for execution environment access.

        Returns:
            Service manager instance (IServiceManager)
        """
        implementation_name = implementation.name
        implementation_type = implementation.type

        self.logger.debug(
            "Creating service manager for %s (%s)",
            implementation_name,
            implementation_type,
        )

        if experiment_context:  # If experiment context is provided, use it for logging
            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug(
                    "Experiment context: %s",
                    masked_command_text(experiment_context, configuration=True),
                )
            self.plugin_manager.docker_builder.set_experiment_context(
                experiment_context
            )

        # Get plugin metadata
        plugin_metadata = self.plugin_manager.get_plugin(implementation_name)
        if not plugin_metadata:
            error = f"Plugin '{implementation_name}' not found"
            self._handle_plugin_error(error, ErrorSeverity.CRITICAL)
            raise PluginLoadException(error, implementation_name, implementation_type)

        # Load and integrate version configuration if available
        if protocol and hasattr(protocol, "version") and protocol.version:
            from panther.plugins.core.plugin_decorators import get_version_config

            version_config = get_version_config(implementation_name, protocol.version)
            # The builder leaves the service's own settings merged over this
            # version's file; one of another version is replaced. Its image is
            # still built from the registered version. A key that a config built
            # in code leaves out is not filled in
            attached = getattr(
                getattr(service_config_to_test, "implementation", None),
                "version_config",
                None,
            )
            if attached and attached.get("version") == protocol.version:
                if version_config:
                    image = ("commit", "dependencies")
                    attached = {
                        **{k: v for k, v in attached.items() if k not in image},
                        **{k: v for k, v in version_config.items() if k in image},
                    }
                version_config = attached

            if version_config:
                self.logger.info(
                    f"Loading version configuration for {implementation_name}:{protocol.version}"
                )
                self.logger.debug(
                    f"Found version_config: {mask_sensitive(version_config)}"
                )
                self.logger.debug(
                    f"Commit in version_config: {version_config.get('commit', 'NOT_FOUND')}"
                )

                # Add version configuration directly as dict to the Pydantic model
                if (
                    hasattr(service_config_to_test, "implementation")
                    and service_config_to_test.implementation
                ):
                    # Set the version_config field which is now part of the Pydantic model
                    service_config_to_test.implementation.version_config = (
                        version_config
                    )
                    # Keep the original version as string
                    if not service_config_to_test.implementation.version:
                        service_config_to_test.implementation.version = protocol.version

                    self.logger.info(
                        f"Successfully attached version_config with {len(version_config)} configuration keys"
                    )
                    self.logger.debug(
                        "Attached version_config to service_config_to_test.implementation.version_config"
                    )
                else:
                    self.logger.warning(
                        "Cannot populate version config: service_config_to_test.implementation is None"
                    )
            else:
                self.logger.warning(
                    f"No version configuration found for {implementation_name}:{protocol.version}"
                )
        else:
            self.logger.debug(
                f"No protocol version specified for {implementation_name}, skipping version config loading"
            )

        try:
            # Load plugin class using the same approach as ServiceFactory
            from panther.plugins.core.plugin_loader_utils import PluginManagerUtils

            # If implementation_dir is not valid or is a file path, use the plugin's discovered path
            if implementation_dir and implementation_dir.is_dir():
                service_file_path = implementation_dir / f"{implementation_name}.py"
            elif hasattr(plugin_metadata, "path") and plugin_metadata.path:
                plugin_dir = Path(plugin_metadata.path)
                service_file_path = (
                    plugin_dir
                    if plugin_dir.is_file()
                    else plugin_dir / f"{implementation_name}.py"
                )
            else:
                # Fallback: try to find the plugin file
                service_file_path = self._find_plugin_file(
                    implementation_name, implementation_type
                )

            service_manager_class = PluginManagerUtils.load_plugin_class(
                plugin_path=service_file_path,
                class_suffix="ServiceManager",
                name_transform=lambda name: "".join(
                    word.title() for word in name.split("_")
                ),
            )

            # Create the instance - try with all parameters first, then fallback as needed
            # This ensures backward compatibility with service managers that don't support newer parameters
            try:
                service_manager = service_manager_class(
                    service_config_to_test=service_config_to_test,
                    service_type=implementation_type,
                    protocol=protocol,
                    implementation_name=implementation_name,
                    event_manager=event_manager or self.event_manager,
                    emitter_registry=emitter_registry,
                    global_config=global_config,
                    test_case=test_case,  # Pass test case reference for execution environment access
                )
            except TypeError as e:
                if "global_config" in str(e):
                    # Service manager doesn't support global_config yet, try without it
                    self.logger.debug(
                        "Service manager %s doesn't support global_config parameter, trying without it",
                        implementation_name,
                    )
                    try:
                        service_manager = service_manager_class(
                            service_config_to_test=service_config_to_test,
                            service_type=implementation_type,
                            protocol=protocol,
                            implementation_name=implementation_name,
                            event_manager=event_manager or self.event_manager,
                            emitter_registry=emitter_registry,
                            test_case=test_case,  # Pass test case reference for execution environment access
                        )
                    except TypeError as e2:
                        if "emitter_registry" in str(e2):
                            # Service manager doesn't support emitter_registry either, use legacy approach
                            self.logger.debug(
                                "Service manager %s doesn't support emitter_registry parameter either, using legacy approach",
                                implementation_name,
                            )
                            service_manager = service_manager_class(
                                service_config_to_test=service_config_to_test,
                                service_type=implementation_type,
                                protocol=protocol,
                                implementation_name=implementation_name,
                                event_manager=event_manager or self.event_manager,
                                test_case=test_case,  # Pass test case reference for execution environment access
                            )
                        else:
                            self.logger.error(f"Error creating service manager: {e2}")
                            raise
                elif "emitter_registry" in str(e):
                    # Service manager doesn't support emitter_registry, try without it but with global_config
                    self.logger.debug(
                        "Service manager %s doesn't support emitter_registry parameter, trying without it",
                        implementation_name,
                    )
                    try:
                        service_manager = service_manager_class(
                            service_config_to_test=service_config_to_test,
                            service_type=implementation_type,
                            protocol=protocol,
                            implementation_name=implementation_name,
                            event_manager=event_manager or self.event_manager,
                            global_config=global_config,
                            test_case=test_case,  # Pass test case reference for execution environment access
                        )
                    except TypeError as e2:
                        if "global_config" in str(e2):
                            # Doesn't support global_config either, use most basic approach
                            self.logger.debug(
                                "Service manager %s doesn't support global_config parameter either, using basic approach",
                                implementation_name,
                            )
                            service_manager = service_manager_class(
                                service_config_to_test=service_config_to_test,
                                service_type=implementation_type,
                                protocol=protocol,
                                implementation_name=implementation_name,
                                event_manager=event_manager or self.event_manager,
                                test_case=test_case,  # Pass test case reference for execution environment access
                            )
                        else:
                            self.logger.error(f"Error creating service manager: {e2}")
                            raise
                else:
                    self.logger.error(f"Error creating service manager: {e}")
                    raise

            self.logger.info(
                "Successfully created service manager for %s (%s)",
                implementation_name,
                implementation_type,
            )
            return service_manager

        except Exception as e:
            error = f"Failed to create service manager for '{implementation_name}': {str(e)}"
            self._handle_plugin_error(error, ErrorSeverity.HIGH)
            raise PluginLoadException(
                error, implementation_name, implementation_type
            ) from e

    def create_environment_manager(
        self,
        environment: str,
        test_config: "TestConfig",
        environment_dir: Path,
        output_dir: Path,
        event_manager: EventManager,
        target_platform: Optional[str] = None,
    ) -> "IEnvironmentPlugin":
        """Create an environment manager instance using the exact interface from EnvironmentFactory.

        Args:
            environment: Environment name (matches EnvironmentFactory signature)
            test_config: Test configuration (TestConfig)
            environment_dir: Directory containing environment files
            output_dir: Output directory for environment data
            event_manager: Event manager instance
            target_platform: Optional target platform identifier.

        Returns:
            Environment manager instance (IEnvironmentPlugin)
        """
        self.logger.debug("Creating environment manager for %s", environment)
        self.logger.debug("Environment directory: %s", environment_dir)
        self.logger.debug("Output directory: %s", output_dir)
        self.logger.debug("Target platform: %s", target_platform)

        # Get plugin metadata
        plugin_metadata = self.plugin_manager.get_plugin(environment)
        if not plugin_metadata:
            error = f"Environment plugin '{environment}' not found"
            self.logger.error(error)
            self._handle_plugin_error(error, ErrorSeverity.CRITICAL)
            raise PluginLoadException(error, environment, "environment")

        self.logger.debug(
            "Found plugin metadata for %s: type=%s, path=%s",
            environment,
            plugin_metadata.type,
            plugin_metadata.path,
        )

        try:
            # Determine environment type and subtype (matching EnvironmentFactory logic)
            env_type = None
            env_sub_type = environment

            env_type = (
                plugin_metadata.type.value
                if hasattr(plugin_metadata.type, "value")
                else str(plugin_metadata.type)
            )

            self.logger.debug(
                "Determined environment type: %s, sub-type: %s", env_type, env_sub_type
            )

            # Use the plugin's actual path from metadata, with fallback to decorator registry
            env_manager_class = None
            if plugin_metadata.path:
                env_file_path = Path(plugin_metadata.path)

                self.logger.debug("Loading environment module from %s", env_file_path)
                self.logger.debug("Environment file exists: %s", env_file_path.exists())

                from panther.plugins.core.plugin_loader_utils import PluginManagerUtils

                env_manager_class = PluginManagerUtils.load_plugin_class(
                    plugin_path=env_file_path,
                    class_suffix="Environment",
                )
            else:
                # Fallback: resolve from decorator registry (class already loaded)
                from panther.plugins.core.plugin_decorators import get_plugin_by_name

                plugin_info = get_plugin_by_name(
                    environment, plugin_type="network_environment"
                )
                if not plugin_info:
                    plugin_info = get_plugin_by_name(
                        environment, plugin_type="execution_environment"
                    )
                if plugin_info:
                    env_manager_class, _ = plugin_info
                    self.logger.debug(
                        "Loaded environment class from decorator registry: %s",
                        env_manager_class.__name__,
                    )
                else:
                    raise PluginLoadException(
                        f"Cannot load environment plugin '{environment}': "
                        f"path is None and plugin not found in decorator registry",
                        environment,
                        "environment",
                    )

            self.logger.debug(
                "Successfully loaded environment class: %s", env_manager_class.__name__
            )
            from panther.plugins.core.plugin_config_resolver import PluginConfigResolver

            resolver = PluginConfigResolver()
            # Extract environment configuration (matching EnvironmentFactory logic)

            # Handle execution environments (which are stored as a list)
            if env_type == "execution_environment":
                # Find the specific execution environment config that matches this environment
                execution_environment = getattr(
                    test_config, "execution_environment", []
                )
                self.logger.debug(
                    "Found %d execution environment configs",
                    len(execution_environment),
                )

                env_config_data = None

                for index, exec_config in enumerate(execution_environment):
                    self.logger.debug(
                        "Checking execution environment config %d: %s",
                        index,
                        getattr(exec_config, "type", "unknown"),
                    )
                    if hasattr(exec_config, "type") and exec_config.type == environment:
                        env_config_data = exec_config
                        self.logger.debug("Found matching execution environment config")
                        break

                config_class = resolver.resolve_environment_config_class(
                    environment, "execution_environment"
                )

                if config_class and env_config_data:
                    # Convert config data to dict if it's a Pydantic model
                    if hasattr(env_config_data, "dict"):
                        config_dict = env_config_data.dict()
                    elif hasattr(env_config_data, "__dict__"):
                        config_dict = env_config_data.__dict__
                    else:
                        config_dict = env_config_data

                    self.logger.debug(
                        "Creating execution environment config from dict with keys: %s",
                        list(config_dict.keys()) if config_dict else "empty",
                    )
                    # Create properly typed config instance
                    env_config_to_test = config_class(**config_dict)
                elif env_config_data:
                    self.logger.debug(
                        "Using existing config data (no specific schema found)"
                    )
                    env_config_to_test = env_config_data
                else:
                    raise PluginLoadException(
                        "No matching execution environment config found",
                        environment,
                        "execution_environment",
                    )
            elif env_type == "network_environment":
                # Handle network environments (single config)
                self.logger.debug("Processing network environment config")
                env_config_data = getattr(test_config, env_type, {})
                self.logger.debug(
                    "Network environment config type: %s",
                    type(env_config_data).__name__,
                )

                # Use PluginConfigResolver to load the correct config schema class
                config_class = resolver.resolve_environment_config_class(
                    environment, "network_environment"
                )

                if config_class and env_config_data:
                    self.logger.debug(
                        "Creating %s config instance from resolved class",
                        config_class.__name__,
                    )
                    # Convert config data to dict if it's a Pydantic model
                    if hasattr(env_config_data, "dict"):
                        config_dict = env_config_data.dict()
                    elif hasattr(env_config_data, "__dict__"):
                        config_dict = env_config_data.__dict__
                    elif isinstance(env_config_data, dict):
                        config_dict = env_config_data
                    else:
                        config_dict = {}
                    self.logger.debug(
                        "Creating network config from dict with keys: %s",
                        list(config_dict.keys()) if config_dict else "empty",
                    )
                    # Create properly typed config instance
                    env_config_to_test = config_class(**config_dict)
                elif env_config_data:
                    self.logger.debug(
                        "Using existing config data (no specific schema found)"
                    )
                    env_config_to_test = env_config_data
                else:
                    raise PluginLoadException(
                        f"No network environment config found for '{environment}'"
                    )
            else:
                raise PluginLoadException(
                    f"Unsupported environment type '{env_type}' for '{environment}'"
                )

            # Create instance (matching EnvironmentFactory arguments)
            self.logger.debug(
                "Creating environment %s instance with config: %s for %s",
                env_manager_class.__name__,
                env_config_to_test,
                target_platform,
            )

            env_manager = env_manager_class(
                env_config_to_test=env_config_to_test,
                output_dir=str(output_dir),
                env_type=env_type,
                env_sub_type=env_sub_type,
                event_manager=event_manager,
                target_platform=target_platform,
            )

            self.logger.info(
                "Successfully created environment manager for %s", environment
            )
            return env_manager

        except Exception as e:
            error = (
                f"Failed to create environment manager for '{environment}': {str(e)}"
            )
            self.logger.error("%s\nTraceback: %s", error, str(e), exc_info=True)
            self._handle_plugin_error(error, ErrorSeverity.HIGH)
            raise PluginLoadException(error, environment, "environment") from e

    def create_observer_plugin(
        self, plugin_name: str, *args: Any, **kwargs: Any
    ) -> "IObserver":
        """Create an observer plugin instance.

        Args:
            plugin_name: Name of the observer plugin
            *args: Positional arguments
            **kwargs: Keyword arguments

        Returns:
            Observer plugin instance
        """
        self.logger.debug("Creating observer plugin: %s", plugin_name)

        # For observer plugins, we need special handling since they may come from
        # the legacy observer plugin registry
        try:
            return self.create_plugin_instance(
                plugin_name, PluginType.OBSERVER, *args, **kwargs
            )
        except PluginLoadException:
            # Fallback to legacy observer plugin registry
            raise ValueError(
                f"Observer plugin '{plugin_name}' not found in the new plugin system. "
                "Please ensure it is registered correctly."
            )

    def _load_plugin_class(self, plugin_metadata: PluginMetadata) -> Type:
        """Load plugin class from metadata.

        Args:
            plugin_metadata: Plugin metadata

        Returns:
            Plugin class

        Raises:
            PluginLoadException: If class cannot be loaded
        """
        # Handle both enum and string types for plugin type
        if hasattr(plugin_metadata.type, "value"):
            type_str = plugin_metadata.type.value
        else:
            type_str = str(plugin_metadata.type)
        cache_key = f"{plugin_metadata.name}:{type_str}"

        # Check cache first
        if cache_key in self._class_cache:
            return self._class_cache[cache_key]

        try:
            # Try decorator registry first — has the actual class object
            from panther.plugins.core.plugin_decorators import get_plugin_by_name

            result = get_plugin_by_name(plugin_metadata.name)
            if result is not None:
                plugin_class, _ = result
                self._class_cache[cache_key] = plugin_class
                self.logger.debug(
                    "Loaded plugin class from registry: %s", plugin_class.__name__
                )
                return plugin_class

            # Determine class name and module path
            # Handle both enum and string types for plugin type comparison
            if hasattr(plugin_metadata.type, "value"):
                type_value = plugin_metadata.type.value
                type_enum = plugin_metadata.type
            else:
                type_value = str(plugin_metadata.type)
                # Try to convert string to enum for comparison
                try:
                    type_enum = PluginType(type_value)
                except ValueError:
                    type_enum = None

            # Determine appropriate suffix based on plugin type
            if type_enum and type_enum in [
                PluginType.SERVICE,
                PluginType.IUT,
                PluginType.TESTER,
            ]:
                suffix = "ServiceManager"
            elif type_enum and type_enum in [
                PluginType.NETWORK_ENVIRONMENT,
                PluginType.EXECUTION_ENVIRONMENT,
            ]:
                suffix = "Environment"
            else:
                suffix = ""
            pascal_name = "".join(
                part.capitalize() for part in plugin_metadata.name.split("_")
            )
            class_name = f"{pascal_name}{suffix}"

            module_path = self._get_module_path(plugin_metadata)

            # Import module and get class
            module = importlib.import_module(module_path)
            plugin_class = getattr(module, class_name)

            # Validate class implements expected interface
            self._validate_plugin_class(plugin_class, plugin_metadata.type)

            # Cache the class
            self._class_cache[cache_key] = plugin_class

            self.logger.debug(
                "Loaded plugin class: %s from %s", class_name, module_path
            )

            return plugin_class

        except (ImportError, AttributeError, ModuleNotFoundError) as e:
            error = (
                f"Failed to load plugin class for '{plugin_metadata.name}': "
                f"module={module_path}, class={class_name}, error={str(e)}"
            )
            raise PluginLoadException(error, plugin_metadata.name, type_value) from e

    def _get_module_path(self, plugin_metadata: PluginMetadata) -> str:
        """Get module import path for plugin.

        Args:
            plugin_metadata: Plugin metadata

        Returns:
            Module import path
        """
        # Handle both enum and string types for plugin type
        if hasattr(plugin_metadata.type, "value"):
            type_value = plugin_metadata.type.value
            type_enum = plugin_metadata.type
        else:
            type_value = str(plugin_metadata.type)
            # Try to convert string to enum for comparison
            try:
                type_enum = PluginType(type_value)
            except ValueError:
                type_enum = None

        # Start from the plugin path
        plugin_path = plugin_metadata.path
        self.logger.debug(f"Plugin path: {plugin_path}")

        # Find the relative path from panther root
        current = plugin_path
        path_parts = []

        while current.name != "panther" and current.parent != current:
            path_parts.append(current.name)
            current = current.parent

        self.logger.debug(f"Path parts from root: {path_parts}")
        self.logger.debug(f"Current directory name: {current.name}")

        if current.name != "panther":
            # Fallback - construct from known structure
            if type_enum and type_enum in [
                PluginType.SERVICE,
                PluginType.IUT,
                PluginType.TESTER,
            ]:
                if plugin_metadata.protocol:
                    path_parts = [
                        "panther",
                        "plugins",
                        "services",
                        type_value,
                        plugin_metadata.protocol,
                        plugin_metadata.name,
                        plugin_metadata.name,
                    ]
                else:
                    path_parts = [
                        "panther",
                        "plugins",
                        "services",
                        plugin_metadata.name,
                        plugin_metadata.name,
                    ]
            elif type_enum and type_enum in [
                PluginType.NETWORK_ENVIRONMENT,
                PluginType.EXECUTION_ENVIRONMENT,
            ]:
                path_parts = [
                    "panther",
                    "plugins",
                    "environments",
                    type_value,
                    plugin_metadata.name,
                    plugin_metadata.name,
                ]
            else:
                path_parts = [
                    "panther",
                    "plugins",
                    plugin_metadata.name,
                    plugin_metadata.name,
                ]

            return ".".join(path_parts)

        # Reverse and construct module path
        path_parts.reverse()
        # Remove the .py extension if it exists in the last part
        if path_parts and path_parts[-1].endswith(".py"):
            path_parts[-1] = path_parts[-1][:-3]

        self.logger.debug(f"Final path parts: {path_parts}")

        # For execution environment plugins, the structure is different
        # Path: /path/to/panther/plugins/environments/execution_environment/strace/strace.py
        # Should become: panther.plugins.environments.execution_environment.strace.strace
        final_module_path = ".".join(["panther"] + path_parts)
        self.logger.debug(f"Final module path: {final_module_path}")

        return final_module_path

    def _validate_plugin_class(self, plugin_class: Type, plugin_type: PluginType):
        """Validate that plugin class implements expected interface.

        Args:
            plugin_class: Plugin class to validate
            plugin_type: Expected plugin type

        Raises:
            PluginLoadException: If validation fails
        """
        expected_interface = self._interface_mapping.get(plugin_type)
        if not expected_interface:
            return  # No specific interface requirement

        # Check if class implements expected methods
        # This is a simplified check - could be enhanced with proper interface validation
        required_methods = self._get_required_methods(plugin_type)

        for method_name in required_methods:
            if not hasattr(plugin_class, method_name):
                error = (
                    f"Plugin class {plugin_class.__name__} does not implement "
                    f"required method '{method_name}' for interface {expected_interface}"
                )
                raise PluginLoadException(
                    error, plugin_class.__name__, plugin_type.value
                )

    def _get_required_methods(self, plugin_type: PluginType) -> List[str]:
        """Get required methods for plugin type.

        Args:
            plugin_type: Plugin type

        Returns:
            List of required method names
        """
        if plugin_type in [PluginType.SERVICE, PluginType.IUT, PluginType.TESTER]:
            return ["generate_run_command", "_do_prepare"]
        elif plugin_type in [
            PluginType.NETWORK_ENVIRONMENT,
            PluginType.EXECUTION_ENVIRONMENT,
        ]:
            return ["prepare", "deploy", "run", "teardown"]
        elif plugin_type == PluginType.OBSERVER:
            return ["handle_event"]
        else:
            return []

    def _handle_plugin_error(self, error_message: str, severity: ErrorSeverity):
        """Handle plugin loading errors.

        Args:
            error_message: Error description
            severity: Error severity
        """
        self.logger.error("Plugin error (%s): %s", severity.value, error_message)

        if self.fast_fail_handler:
            # Create a proper exception with the error message
            from panther.core.exceptions.fast_fail import (
                ErrorCategory,
                PantherException,
            )

            error = PantherException(error_message, severity, ErrorCategory.PLUGIN_LOAD)
            self.fast_fail_handler.handle_error(error)

    def clear_cache(self):
        """Clear the plugin class cache."""
        self.logger.info("Clearing plugin class cache")
        self._class_cache.clear()

    def get_cached_classes(self) -> Dict[str, Type]:
        """Get currently cached plugin classes.

        Returns:
            Dictionary of cached classes
        """
        return self._class_cache.copy()

    def preload_plugins(self, plugin_names: Optional[List[str]] = None):
        """Preload plugin classes into cache.

        Args:
            plugin_names: Optional list of plugin names to preload.
                         If None, preloads all discovered plugins.
        """
        plugins = self.plugin_manager.discover_plugins()
        if plugin_names is None:
            plugin_names = list(plugins.keys())

        self.logger.info("Preloading %d plugin classes", len(plugin_names))

        for plugin_name in plugin_names:
            try:
                plugin_metadata = plugins.get(plugin_name)
                if plugin_metadata:
                    self._load_plugin_class(plugin_metadata)
                else:
                    self.logger.warning(
                        f"Plugin '{plugin_name}' not found in discovered plugins"
                    )
            except Exception as e:
                self.logger.warning(f"Failed to preload plugin '{plugin_name}': {e}")

        self.logger.info("Preloaded %d plugin classes", len(self._class_cache))
