"""Unified Plugin Manager for Panther Framework.

Single source of truth for plugin management: discovery, lifecycle,
caching, Docker integration, and event coordination.
"""

import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

from panther.plugins.core.plugin_discovery import PluginDiscovery
from panther.plugins.core.structures.plugin_registration import PluginRegistration

if TYPE_CHECKING:
    from panther.config.core.models import ExperimentConfig, ServiceConfig, TestConfig

from panther.config.core.models import ProtocolConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.service import ImplementationConfig
from panther.core.docker_builder import DockerBuilder
from panther.core.exceptions.fast_fail import FastFailHandler
from panther.core.observer.impl.plugin_observer import PluginObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils.logging_mixin import LoggerMixin
from panther.plugins.core.plugin_catalog import PluginCatalog
from panther.plugins.core.plugin_factory import PluginFactory
from panther.plugins.core.structures.plugin_manifest import PluginManifest

# Import plugins core components
from panther.plugins.core.structures.plugin_metadata import PluginMetadata, PluginType
from panther.plugins.environments.environment_interface import IEnvironmentPlugin
from panther.plugins.services.services_interface import IServiceManager


class PluginManager(LoggerMixin):
    """Central orchestrator for PANTHER's plugin ecosystem.

    Singleton managing plugin discovery, lifecycle, dependency resolution,
    Docker integration, and multi-level caching with TTL.

    A later instantiation updates the parameters it is given on the one
    instance rather than creating another; a parameter it is not given stays
    as it is. When it changes the plugin folders, it checks the new list before
    it returns, and scans the folders when they hold a plugin main file that the
    last scan did not record.

    Construction is thread-safe: a caller that arrives during the first build
    waits for it to finish. A later instantiation scans its new folders after it
    has released the construction lock, so another caller may construct
    meanwhile and does not wait for that scan. ``discover_plugins`` runs one
    fresh discovery at a time: a caller that finds the cached list out of date
    while another thread discovers waits, and takes that thread's list when it
    is up to date. The other methods take no lock.

    A plugin module must not construct a manager as it is imported: the first
    build imports plugin modules under the construction lock, so it would wait
    for itself.

    Example:
        >>> manager = PluginManager()
        >>> plugins = manager.discover_plugins()
        >>> versions = manager.discover_protocol_versions("quic")
    """

    _instance = None
    _initialized = False
    _instance_lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        """Create or return the singleton instance (thread-safe).

        The instance is read into a local and returned from it, so a
        reset_singleton() that lands just before the return cannot make the
        call return None.
        """
        instance = cls._instance
        if instance is None:
            with cls._instance_lock:
                instance = cls._instance
                if instance is None:
                    instance = super().__new__(cls)
                    cls._instance = instance
        return instance

    def __init__(
        self,
        plugin_directories: Optional[List[str]] = None,
        event_manager: Optional[EventManager] = None,
        global_config: Optional[GlobalConfig] = None,
        fast_fail_handler: Optional[FastFailHandler] = None,
        enable_cache: Optional[bool] = None,
        cache_ttl: Optional[int] = None,
        experiment_context: Optional[Any] = None,
    ):
        """Initialize the unified plugin manager.

        Args:
            plugin_directories: Directories to scan for plugins
            event_manager: Event manager for plugin events
            global_config: Global configuration for Docker and other settings.
                Each one given moves the Docker connection to the server its
                docker.docker_host_override names, or back to the usual one.
            fast_fail_handler: Fast fail handler for critical error management
            enable_cache: Enable plugin metadata caching. None enables it when
                the instance is built and keeps the setting on a later call.
            cache_ttl: Cache time-to-live in seconds. None is 3600, one hour,
                when the instance is built and keeps the setting on a later
                call.
            experiment_context: Reference to the ExperimentManager instance for
                lifecycle coordination. Creates a circular reference by design.
                ``create_service_manager`` replaces it by the context it is
                given.

        Note: Configuration parameters can be updated on subsequent calls; one
        that is None then leaves the instance's value as it is.
        """
        directories_changed = False
        with self.__class__._instance_lock:
            # Allow parameter updates once this object's own build has
            # finished. The mark is the object's, not the class's: a caller
            # that got this object before a reset_singleton() dropped it, and
            # waited here for its build, then updates it as any later caller
            # does, instead of building it a second time.
            if getattr(self, "_built", False):
                # Update parameters on existing instance
                updated_params = []

                if (
                    plugin_directories is not None
                    and getattr(self, "plugin_directories", None) != plugin_directories
                ):
                    # Update plugin discovery with new directories first: a
                    # discovery another thread is making then never records the
                    # files of a folder it does not scan
                    self.plugin_discovery.plugin_directories = plugin_directories
                    self.plugin_directories = plugin_directories
                    directories_changed = True
                    updated_params.append(f"plugin_directories={plugin_directories}")

                if (
                    global_config is not None
                    and getattr(self, "global_config", None) != global_config
                ):
                    self.global_config = global_config
                    updated_params.append("global_config=<updated>")

                # Also for a configuration equal to the stored one: a named
                # Docker server that did not answer is tried again for each run
                if self.docker_builder:
                    self.docker_builder.follow_docker_host(global_config)

                if (
                    fast_fail_handler is not None
                    and getattr(self, "fast_fail_handler", None) != fast_fail_handler
                ):
                    self.fast_fail_handler = fast_fail_handler
                    updated_params.append("fast_fail_handler=<updated>")

                if enable_cache is not None and self.enable_cache != enable_cache:
                    self.enable_cache = enable_cache
                    # Update plugin discovery cache setting
                    if hasattr(self, "plugin_discovery"):
                        self.plugin_discovery.enable_cache = enable_cache
                    updated_params.append(f"enable_cache={enable_cache}")

                if cache_ttl is not None and self.cache_ttl != cache_ttl:
                    self.cache_ttl = cache_ttl
                    # Update plugin discovery cache TTL
                    if hasattr(self, "plugin_discovery"):
                        self.plugin_discovery.cache_ttl = cache_ttl
                    updated_params.append(f"cache_ttl={cache_ttl}")

                if (
                    event_manager is not None
                    and event_manager is not self.event_manager
                ):
                    self.event_manager = event_manager
                    self.plugin_factory.event_manager = event_manager
                    self._setup_event_system()
                    updated_params.append("event_manager=<updated>")

                if (
                    experiment_context is not None
                    and experiment_context is not self.experiment_context
                ):
                    self.set_experiment_context(experiment_context)
                    updated_params.append("experiment_context=<updated>")

                if updated_params:
                    self.logger.debug(
                        f"Updated PluginManager parameters: {', '.join(updated_params)}"
                    )
                else:
                    self.logger.debug("PluginManager parameters unchanged.")
            else:
                # First-time initialization
                super().__init__()
                self.logger.info("Initializing PluginManager singleton instance")

                # Configuration
                self.plugin_directories = (
                    plugin_directories or self._get_default_directories()
                )
                # Use provided event_manager or get the singleton instance
                self.event_manager = event_manager or EventManager.get_instance()
                self.global_config = global_config
                self.fast_fail_handler = fast_fail_handler
                self.enable_cache = True if enable_cache is None else enable_cache
                self.cache_ttl = 3600 if cache_ttl is None else cache_ttl
                self.experiment_context = experiment_context
                # Core components
                self.plugin_discovery = PluginDiscovery(
                    plugin_directories=self.plugin_directories,
                    enable_cache=self.enable_cache,
                    cache_ttl=self.cache_ttl,
                )  # Use PluginDiscovery for discovery
                self.plugin_catalog = PluginCatalog(self.plugin_directories)
                self.plugin_factory = PluginFactory(
                    plugin_manager=self,
                    event_manager=self.event_manager,
                    fast_fail_handler=fast_fail_handler,
                )

                # Plugin registry and metadata cache
                self.plugins: Dict[str, PluginMetadata] = {}
                self.registrations: Dict[str, PluginRegistration] = {}

                # Caches with TTL
                self._cache_timestamp = 0
                # Each plugin main file's modification time at the last fresh
                # discovery
                self._main_file_times: Dict[Path, int] = {}
                self._discovery_cache: Optional[Dict[str, PluginMetadata]] = None
                self._version_cache: Dict[str, List[str]] = {}
                # Held by the one thread that makes a fresh discovery. Reentrant:
                # the preload at its end asks for the plugins again.
                self._discovery_lock = threading.RLock()

                # Statistics
                self._discovery_count = 0
                self._last_discovery_time = 0

                # Event system setup
                self.plugin_observer = None
                self.plugin_event_emitter = None
                if self.event_manager:
                    self._setup_event_system()

                # Docker management - Initialize singleton with configuration
                try:
                    # PluginManager initializes DockerBuilder singleton with
                    # global config
                    build_log_file = (
                        global_config.docker.log_docker_image_build
                        if global_config and hasattr(global_config, "docker")
                        else False
                    )
                    builder_is_older = DockerBuilder.is_built()
                    self.docker_builder = DockerBuilder.get_instance(
                        build_log_file=build_log_file,
                        global_config=self.global_config,
                        experiment_context=self.experiment_context,
                    )
                    # One built just now has connected to the Docker server the
                    # configuration names
                    if builder_is_older:
                        self.docker_builder.follow_docker_host(self.global_config)
                except Exception as e:
                    self.logger.warning("Failed to initialize DockerBuilder: %s", e)
                    self.docker_builder = None
                    raise RuntimeError(
                        "DockerBuilder initialization failed. "
                        "Ensure Docker is configured correctly in global config."
                    ) from e

                # Auto-discover on initialization
                self.logger.info("Initializing unified plugin manager")
                self.discover_plugins()

                # Last: a caller that sees this object's mark sees every
                # attribute above. The class's flag says less: a
                # reset_singleton() that lands between the check below and the
                # flag write leaves the flag set beside no instance, or beside a
                # newer instance not yet built.
                self._built = True
                # While this build holds the lock no other instance can be
                # registered (__new__ registers under the lock), so the class's
                # instance is this object or None. None means a reset_singleton()
                # during this build has dropped this instance, so the class's flag
                # is left unset for the next instance.
                if self.__class__._instance is self:
                    self.__class__._initialized = True

        # Last, so that the discovery runs with this call's settings, and with
        # the lock released: a scan imports plugin modules, and one that
        # constructs a manager needs the lock
        if directories_changed:
            self.discover_plugins()

    def _get_default_directories(self) -> List[str]:
        """Get default plugin directories."""
        base_path = Path(__file__).parent
        return [
            str(
                base_path / "protocols"
            ),  # Add protocols directory for protocol plugin discovery
            str(base_path / "services" / "iut"),
            str(base_path / "services" / "testers"),
            str(base_path / "environments" / "network_environment"),
            str(base_path / "environments" / "execution_environment"),
        ]

    def set_experiment_context(self, context: Any) -> None:
        """Set the experiment context for this plugin manager.

        This allows service managers and environments to access the experiment context
        for Docker operations and other configurations.

        Args:
            context: Experiment context object
        """
        self.experiment_context = context
        self.logger.debug("Experiment context set for PluginManager")

        # Update DockerBuilder with new context if available
        if self.docker_builder:
            self.docker_builder.set_experiment_context(context)

    def _setup_event_system(self) -> None:
        """Set up the event system for plugin management."""
        try:
            from panther.core.events.plugin.emitter import PluginEventEmitter

            # Create plugin observer
            self.plugin_observer = PluginObserver(event_manager=self.event_manager)

            # Create plugin event emitter
            self.plugin_event_emitter = PluginEventEmitter(self.event_manager)

            self.logger.debug("Plugin event system initialized successfully")
        except Exception as e:
            self.logger.warning("Failed to initialize plugin event system: %s", e)

    def _is_cache_valid(self) -> bool:
        """Check if cache is still valid based on TTL and filesystem changes."""
        if not self.enable_cache or not self._discovery_cache:
            return False

        # Check TTL first (fastest check)
        if time.time() - self._cache_timestamp >= self.cache_ttl:
            self.logger.debug("Cache expired based on TTL: %ds", self.cache_ttl)
            return False

        # Check for filesystem changes (more expensive but necessary)
        if self._check_plugin_directories_changed():
            self.logger.info("Plugin directories modified, cache invalidated")
            return False

        return True

    def _read_main_file_times(self) -> Dict[Path, int]:
        """Read the modification time of each plugin's main file.

        Folder times are not read: an import that writes ``__pycache__`` into a
        plugin folder moves them. A main file whose time cannot be read, or
        whose folder cannot be listed, is left out.

        Returns:
            The time of each main file, in nanoseconds.
        """
        times: Dict[Path, int] = {}
        for directory in self.plugin_directories:
            try:
                main_files = self.plugin_discovery.list_plugin_main_files(directory)
            except OSError:
                continue
            for main_file in main_files:
                try:
                    times[main_file] = main_file.stat().st_mtime_ns
                except OSError:
                    # Gone since it was listed
                    continue
        return times

    def _check_plugin_directories_changed(self) -> bool:
        """Check for a plugin main file that is new or modified since last cache.

        A main file that is gone is not a change.
        """
        for main_file, modified in self._read_main_file_times().items():
            if self._main_file_times.get(main_file) != modified:
                self.logger.debug("Plugin file %s is new or modified", main_file)
                return True

        return False

    def discover_plugins(
        self, force_refresh: bool = False
    ) -> Dict[str, PluginMetadata]:
        """Discover all available plugins using PluginDiscovery.

        This method delegates to PluginDiscovery for actual discovery,
        following DRY and SOLID principles.

        The cached list is served while it is valid. Once it is not (the cache
        is off, its time-to-live has passed, or a plugin's main file is new or
        modified), the plugin folders are scanned again, by one thread for all
        that ask meanwhile. A scan imports the plugin modules the process has
        not imported yet: a plugin added since is listed, while an edited one
        keeps the metadata it was first imported with, and a removed one stays
        listed, until the process restarts. A scan also reads every plugin's
        version configuration files again; an edit to one starts no scan.

        Args:
            force_refresh: Scan the plugin folders even if the cache is valid.

        Returns:
            Dict mapping plugin names to metadata
        """
        # Each discovery that ends replaces this record, so another one under
        # the lock below means that a discovery has ended since this line
        record_before = self._main_file_times

        # Check cache
        if self._is_cache_valid() and not force_refresh:
            self.logger.info(
                "Using cached plugin discovery results (cache age: %.2fs)",
                time.time() - self._cache_timestamp,
            )
            return self._discovery_cache.copy()

        with self._discovery_lock:
            if (
                not force_refresh
                and self._main_file_times is not record_before
                and self._is_cache_valid()
            ):
                self.logger.debug("Using the discovery another thread just made")
                return self._discovery_cache.copy()
            return self._discover_afresh(force_refresh)

    def _discover_afresh(self, force_refresh: bool) -> Dict[str, PluginMetadata]:
        """Scan the plugin folders and replace the cached list by what is found.

        The caller holds ``_discovery_lock``.

        Args:
            force_refresh: Whether the caller of ``discover_plugins`` forced the
                refresh, for the loading event; the folders are scanned either
                way.

        Returns:
            Dict mapping plugin names to metadata
        """
        start_time = time.time()
        self.logger.info("Starting fresh plugin discovery")
        self._discovery_count += 1
        self.logger.debug(
            "This is plugin discovery #%d for this singleton instance",
            self._discovery_count,
        )

        # Emit plugin loading started event
        if self.plugin_event_emitter:
            self.plugin_event_emitter.emit_plugin_loading_started(
                plugin_id="discovery",
                plugin_name="plugin_discovery",
                plugin_type="system",
                loading_config={
                    "discovery_count": self._discovery_count,
                    "force_refresh": force_refresh,
                },
            )

        # Delegate discovery to PluginDiscovery (DRY principle)
        external_paths = (
            getattr(self.global_config, "external_plugin_paths", None)
            if self.global_config
            else None
        )
        # Read before the discovery, so that a file edited while it runs differs
        # from the record
        main_file_times = self._read_main_file_times()
        discovered_plugins = self.plugin_discovery.discover_plugins(
            force_refresh=True, external_plugin_paths=external_paths
        )
        self.plugins.update(discovered_plugins)

        # Update catalog discovery paths for external plugins
        if external_paths:
            for path in external_paths:
                self.plugin_catalog.add_discovery_path(path)

        # Also update the catalog for compatibility with validation
        for plugin_name, metadata in discovered_plugins.items():
            # Convert string dependencies to PluginDependency objects
            from panther.plugins.core.structures.plugin_dependency import (
                PluginDependency,
            )

            plugin_deps = []
            if metadata.dependencies:
                for dep in metadata.dependencies:
                    if isinstance(dep, str):
                        # Simple string dependency - create basic PluginDependency
                        plugin_deps.append(PluginDependency(name=dep, version_spec="*"))
                    elif isinstance(dep, dict):
                        # Dictionary with name and version_spec
                        plugin_deps.append(
                            PluginDependency(
                                name=dep.get("name", dep.get("dependency", "")),
                                version_spec=dep.get("version_spec", "*"),
                            )
                        )
                    else:
                        # Already a PluginDependency object
                        plugin_deps.append(dep)

            # Create a manifest from metadata for catalog compatibility
            manifest = PluginManifest(
                name=metadata.name,
                version=metadata.version,
                type=metadata.type,
                supported_protocols=metadata.supported_protocols,
                entry_point=getattr(metadata, "entry_point", ""),
                config_schema=getattr(metadata, "config_schema", {}),
                dependencies=plugin_deps,
                description=metadata.description,
                author=metadata.author,
                capabilities=metadata.capabilities,
                tags=getattr(metadata, "tags", []),
                file_path=str(metadata.path) if metadata.path else None,
                runtime_mode=metadata.runtime_mode,  # Fix: Include runtime_mode from metadata
            )
            plugin_id = f"{metadata.type}:{metadata.name}"
            self.plugin_catalog.catalog[plugin_id] = manifest

        # Update cache, before the preload below asks for the plugins again, and
        # after the catalog above: a caller that is served the cached list may
        # validate an experiment against the catalog next. The record goes last,
        # because discover_plugins takes a new one for a discovery that has ended.
        self._discovery_cache = discovered_plugins
        self._cache_timestamp = time.time()
        self._main_file_times = main_file_times

        # Preload plugin classes for faster first access
        # An empty result is never a valid cache (_is_cache_valid), and
        # preload_plugins asks discover_plugins again, so preloading nothing would
        # re-enter discovery until RecursionError.
        if self.enable_cache and discovered_plugins:
            try:
                self.plugin_factory.preload_plugins()
            except Exception as e:
                self.logger.debug("Plugin preloading skipped: %s", e)

        # Update statistics
        self._last_discovery_time = time.time() - start_time

        self.logger.info(
            "Discovered %d plugins in %.2fs",
            len(discovered_plugins),
            self._last_discovery_time,
        )

        # Emit plugin loading completed event
        if self.plugin_event_emitter:
            self.plugin_event_emitter.emit_plugin_loading_completed(
                plugin_id="discovery",
                plugin_name="plugin_discovery",
                plugin_type="system",
                duration=self._last_discovery_time,
                capabilities=[name for name in discovered_plugins.keys()],
            )

        return discovered_plugins.copy()

    def get_plugin(self, name: str) -> Optional[PluginMetadata]:
        """Get plugin metadata by name.

        Args:
            name: Plugin name

        Returns:
            Plugin metadata or None if not found
        """
        # Check cache first
        plugins = self.discover_plugins()
        return plugins.get(name)

    def validate_experiment_plugins(
        self, experiment_config: "ExperimentConfig"
    ) -> Tuple[bool, List[str]]:
        """Validate that all plugins required by an experiment are available.

        Delegates to PluginCatalog for actual validation implementation.

        Args:
            experiment_config: Experiment configuration

        Returns:
            Tuple of (is_valid, error_messages)
        """
        return self.plugin_catalog.validate_experiment_plugins(experiment_config)

    def get_plugins_by_type(
        self, plugin_type: Union[str, PluginType]
    ) -> List[PluginMetadata]:
        """Get all plugins of a specific type.

        Args:
            plugin_type: Plugin type to filter by

        Returns:
            List of matching plugins
        """
        plugins = self.discover_plugins()

        # Convert string to PluginType enum if needed
        if isinstance(plugin_type, str):
            try:
                plugin_type = PluginType(plugin_type)
            except ValueError:
                raise ValueError(
                    f"Invalid plugin type: '{plugin_type}'. "
                    f"Valid types are: {', '.join(pt.value for pt in PluginType)}"
                )

        # Get the string value for comparison
        type_str = plugin_type.value

        return [plugin for plugin in plugins.values() if plugin.type == type_str]

    def get_plugins_by_protocol(self, protocol: str) -> List[PluginMetadata]:
        """Get all plugins supporting a specific protocol.

        Args:
            protocol: Protocol name

        Returns:
            List of supporting plugins
        """
        plugins = self.discover_plugins()
        return [
            plugin
            for plugin in plugins.values()
            if plugin.is_compatible_with(protocol=protocol)
        ]

    def validate_plugin_dependencies(self, plugin_name: str) -> Tuple[bool, List[str]]:
        """Validate plugin dependencies.

        Delegates to PluginCatalog for actual dependency validation implementation.

        Args:
            plugin_name: Name of plugin to validate

        Returns:
            Tuple of (all_satisfied, missing_dependencies)
        """
        return self.plugin_catalog.validate_plugin_dependencies(plugin_name)

    def discover_protocol_versions(
        self, protocol: Optional[str] = None
    ) -> Dict[str, List[str]]:
        """Discover available protocol versions.

        Delegates to PluginDiscovery for actual discovery implementation.

        Args:
            protocol: Optional protocol to filter by

        Returns:
            Dictionary mapping protocols to version lists
        """
        return self.plugin_discovery.discover_protocol_versions(protocol)

    def refresh_plugins(self):
        """Force refresh of all plugin information."""
        self.logger.info("Force refreshing plugin cache")
        self._discovery_cache = None
        self._cache_timestamp = 0
        self._version_cache.clear()
        self.plugin_catalog.refresh()
        self.discover_plugins(force_refresh=True)

    def _validate_cached_plugin_images(
        self,
        plugin_metadata: PluginMetadata,
        version: str = None,
        build_mode: str = None,
        runtime_mode: str = "minimal",
        z3_source: str = "",
    ) -> bool:
        """Validate that Docker images referenced by plugin are still available.

        Args:
            plugin_metadata: Plugin metadata containing name and other info
            version: Optional version (e.g., 'rfc9000') to include in image name
            build_mode: Optional build mode (e.g., 'rel-lto') to include in image name
            runtime_mode: Optional runtime mode (e.g., 'debug', 'profile') to include in image name
            z3_source: Optional Z3 source ('local', 'pip') to include in image name
        """
        if not self.docker_builder:
            self.logger.debug("No Docker builder available, skipping image validation")
            return True

        # Use DockerBuilder's generate_image_tag method for consistent tag generation
        plugin_name = plugin_metadata.name

        # Get target platform from docker builder to match build-time tag generation
        target_platform = ""
        if hasattr(self.docker_builder, "get_target_platform"):
            target_platform = self.docker_builder.get_target_platform()

        # Generate expected image tag using the same logic as docker builds
        expected_image = self.docker_builder.generate_image_tag(
            impl_name=plugin_name,
            version=version or "",
            tag_version="latest",
            build_mode=build_mode or "",
            runtime_mode=runtime_mode,
            target_platform=target_platform,
            z3_source=z3_source,
        )

        try:
            if (
                hasattr(self.docker_builder, "image_cache")
                and self.docker_builder.image_cache
            ):
                exists = self.docker_builder.image_cache.image_exists(expected_image)
                if not exists:
                    self.logger.info(
                        f"Docker image {expected_image} not found for plugin {plugin_metadata.name} - will be built when needed"
                    )
                    # Don't return False here - let service manager handle image building when needed
                    return True
            else:
                # Fallback to direct Docker check if image cache not available
                self.logger.debug(
                    "No image cache available, skipping Docker image validation"
                )
        except Exception as e:
            self.logger.warning(
                f"Error checking Docker image for {plugin_metadata.name}: {e}"
            )
            # Don't fail validation on Docker errors - just log the issue
            return True

        return True

    def _validate_plugin_metadata_consistency(
        self, plugin_metadata: PluginMetadata
    ) -> bool:
        """Validate that cached plugin metadata is consistent with filesystem."""
        if not plugin_metadata.path or not Path(plugin_metadata.path).exists():
            self.logger.warning(f"Plugin file {plugin_metadata.path} no longer exists")
            return False

        # Check if plugin file has been modified since cache
        try:
            file_mtime = Path(plugin_metadata.path).stat().st_mtime
            if file_mtime > self._cache_timestamp:
                self.logger.debug(
                    f"Plugin file {plugin_metadata.path} modified since cache"
                )
                return False
        except (OSError, AttributeError):
            return True  # Don't fail on filesystem errors

        return True

    def _invalidate_stale_cache_for_plugin(
        self,
        plugin_name: str,
        version: str = None,
        build_mode: str = None,
        runtime_mode: str = "minimal",
    ) -> bool:
        """Check and invalidate cache if plugin metadata is stale."""
        plugin_metadata = self.plugins.get(plugin_name)
        if not plugin_metadata:
            return False

        # Validate Docker images with version, build_mode, and runtime_mode context
        if not self._validate_cached_plugin_images(
            plugin_metadata,
            version=version,
            build_mode=build_mode,
            runtime_mode=runtime_mode,
        ):
            self.logger.info(
                f"Invalidating cache due to missing Docker image for {plugin_name}"
            )
            self.refresh_plugins()
            return True

        if not self._validate_plugin_metadata_consistency(plugin_metadata):
            self.logger.info(
                f"Invalidating cache due to stale metadata for {plugin_name}"
            )
            self.refresh_plugins()
            return True

        return False

    # Plugin Factory Methods (Direct Integration)
    def create_service_manager(
        self,
        protocol: ProtocolConfig,
        implementation: ImplementationConfig,
        implementation_dir: Path,
        service_config_to_test: "ServiceConfig",
        event_manager: Optional[EventManager] = None,
        emitter_registry=None,
        global_config=None,
        experiment_context=None,
    ) -> IServiceManager:
        """Create a service manager instance with cache validation."""
        # Validate cache before creating service manager
        implementation_name = implementation.name

        # Extract version, build_mode, and runtime_mode from configuration for accurate image name validation
        version = protocol.version if protocol else None
        build_mode = None
        runtime_mode = "minimal"  # Default runtime mode

        # Extract build_mode from service config if available (for panther_ivy)
        build_mode = getattr(service_config_to_test, "build_mode", None)

        # Extract runtime_mode from service config if available
        runtime_mode = getattr(service_config_to_test, "runtime_mode", "minimal")

        cache_invalidated = self._invalidate_stale_cache_for_plugin(
            implementation_name,
            version=version,
            build_mode=build_mode,
            runtime_mode=runtime_mode,
        )

        if cache_invalidated:
            self.logger.info(
                f"Cache was invalidated for {implementation_name}, using fresh metadata"
            )

        # Use passed global_config or fall back to self.global_config
        config_to_use = (
            global_config if global_config is not None else self.global_config
        )

        # Update experiment_context for runtime_mode detection in downstream code
        # and for the folder of the build logs: it follows the test being set up
        if (
            experiment_context is not None
            and experiment_context is not self.experiment_context
        ):
            self.set_experiment_context(experiment_context)

        service_mgr = self.plugin_factory.create_service_manager(
            protocol=protocol,
            implementation=implementation,
            implementation_dir=implementation_dir,
            service_config_to_test=service_config_to_test,
            event_manager=event_manager or self.event_manager,
            emitter_registry=emitter_registry,
            global_config=config_to_use,
            experiment_context=experiment_context,
            test_case=experiment_context,
        )

        # Emit plugin service created event (after successful creation)
        if self.plugin_event_emitter and service_mgr:
            self.plugin_event_emitter.emit_plugin_service_created(
                plugin_id=f"service:{implementation_name}",
                plugin_name=implementation_name,
                plugin_type=str(implementation.type),
                service_id=implementation_name,
                service_name=implementation_name,
                service_type=str(implementation.type),
                service_config={
                    "protocol": str(protocol.name) if protocol else "unknown"
                },
            )

        # Emit plugin service started event
        if self.plugin_event_emitter and service_mgr:
            self.plugin_event_emitter.emit_plugin_service_started(
                plugin_id=f"service:{implementation_name}",
                plugin_name=implementation_name,
                plugin_type=str(implementation.type),
                service_id=implementation_name,
                service_name=implementation_name,
            )

        return service_mgr

    def create_environment_manager(
        self,
        environment: str,
        test_config: "TestConfig",
        environment_dir: Path,
        output_dir: Path,
        event_manager: EventManager,
    ) -> IEnvironmentPlugin:
        """Create an environment manager instance with cache validation."""
        # Validate cache before creating environment manager
        # Environment managers typically use default version/build_mode/runtime_mode
        cache_invalidated = self._invalidate_stale_cache_for_plugin(
            environment, version=None, build_mode=None, runtime_mode="minimal"
        )

        if cache_invalidated:
            self.logger.info(
                f"Cache was invalidated for environment {environment}, using fresh metadata"
            )

        return self.plugin_factory.create_environment_manager(
            environment=environment,
            test_config=test_config,
            environment_dir=environment_dir,
            output_dir=output_dir,
            event_manager=event_manager,
            target_platform=self.docker_builder.get_target_platform(),
        )

    def create_observer_plugin(self, plugin_name: str, *args, **kwargs):
        """Create an observer plugin instance."""
        return self.plugin_factory.create_observer_plugin(plugin_name, *args, **kwargs)

    def get_statistics(self) -> Dict[str, Any]:
        """Get plugin manager statistics.

        Returns:
            Dictionary containing statistics
        """
        plugins = self.discover_plugins()

        return {
            "total_plugins": len(plugins),
            "plugins_by_type": {
                ptype.value: len(self.get_plugins_by_type(ptype))
                for ptype in PluginType
            },
            "discovery_count": self._discovery_count,
            "last_discovery_time": self._last_discovery_time,
            "cache_enabled": self.enable_cache,
            "cache_valid": self._is_cache_valid(),
            "directories_scanned": len(self.plugin_directories),
            "event_system_enabled": self.plugin_event_emitter is not None,
            "docker_builder_available": self.docker_builder is not None,
        }

    @classmethod
    def reset_singleton(cls):
        """Reset the singleton instance.

        This method should only be used in testing scenarios where
        a fresh instance is needed.
        """
        cls._instance = None
        cls._initialized = False

    @classmethod
    def get_instance(cls, *args: Any, **kwargs: Any) -> "PluginManager":
        """Get the singleton instance of PluginManager.

        This method returns the singleton instance and allows updating
        configuration parameters even if the instance already exists.

        Args:
            *args: Positional arguments to pass to __init__.
            **kwargs: Keyword arguments to pass to __init__.

        Returns:
            The singleton PluginManager instance (with updated parameters if provided)
        """
        return cls(*args, **kwargs)
