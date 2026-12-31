"""Primary configuration manager combining all functionality via mixins.

Implements a configuration management system using the Mixin pattern
to compose capabilities from specialized components.

**Mixin Composition** (order matters for MRO):
1. ConfigLoadingMixin: Core configuration file loading and parsing
2. ValidationOperationsMixin: Multi-stage validation with error enrichment
3. ErrorHandlerMixin: Centralized error handling and recovery

**Integration Points**:
- Plugin system integration for dynamic configuration discovery
- Context manager support for automatic cleanup and error handling
"""

import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Union

from panther.core.exceptions.error_handler_mixin import ErrorHandlerMixin

if TYPE_CHECKING:
    from .models import ExperimentConfig, GlobalConfig, ServiceConfig

from .mixins import ConfigLoadingMixin, ValidationOperationsMixin, validation_ops


class ConfigurationManager(
    ConfigLoadingMixin,
    ValidationOperationsMixin,
    ErrorHandlerMixin,
):
    """Primary configuration manager combining all functionality via mixins.

    Composed from 2 mixins + ErrorHandlerMixin:
    - ConfigLoadingMixin: YAML loading, with PANTHER_* environment overrides
    - ValidationOperationsMixin: Schema validation + business rules + auto-fix

    Usage::

        manager = ConfigurationManager()
        config = manager.load_experiment_config("experiment.yaml")

        plugins = manager.discover_plugins()
        versions = manager.discover_available_versions("quic")
    """

    def __init__(
        self,
        experiment_file: Optional[str] = None,
        output_dir: Optional[str] = None,
        exec_env_dir: Optional[str] = "",
        net_env_dir: Optional[str] = "",
        iut_dir: Optional[str] = "",
        testers_dir: Optional[str] = "",
        debug_override: bool = False,
        panther_dir: Optional[Path] = None,
        enable_cache: Optional[bool] = None,
        auto_fix_configs: bool = True,
    ):
        """Initialize the manager, its mixins, validators and plugin discovery.

        Args:
            experiment_file: Path to experiment configuration file
            output_dir: Output directory for experiment results
            exec_env_dir: Execution environment plugins directory
            net_env_dir: Network environment plugins directory
            iut_dir: IUT plugins directory
            testers_dir: Testers plugins directory
            debug_override: Override debug settings
            panther_dir: PANTHER installation directory
            enable_cache: Turn plugin-discovery caching on or off in the
                process-wide PluginManager, which every configuration manager
                shares. None keeps the setting it has, and turns caching on
                when this manager is the first to build it. The cache's
                time-to-live is never changed here. No configuration is cached.
            auto_fix_configs: Enable automatic configuration fixing
        """
        # Initialize all mixins
        super().__init__()

        # Store parameters
        self.experiment_file = experiment_file
        self.output_dir = output_dir
        self.exec_env_dir = exec_env_dir
        self.net_env_dir = net_env_dir
        self.iut_dir = iut_dir
        self.testers_dir = testers_dir
        self.debug_override = debug_override
        self.panther_dir = panther_dir or self._get_default_panther_dir()
        self.enable_cache = enable_cache
        self.auto_fix_configs = auto_fix_configs

        self._initialize_components()

        # State tracking
        self.current_experiment_config: Optional["ExperimentConfig"] = None
        self.current_global_config: Optional["GlobalConfig"] = None

        self.logger.info("ConfigurationManager initialized")

    def _initialize_components(self):
        """Initialize all components used by mixins."""
        # Initialize validators
        try:
            from .components.validators import BusinessRulesValidator, ConfigValidator

            self.validators = [
                BusinessRulesValidator(),
                # Add other validators as needed
            ]
            self.config_validator = ConfigValidator()

            self.logger.debug(f"Initialized {len(self.validators)} validators")

        except Exception as e:
            self.logger.error(
                "Failed to initialize validators: %s — configuration validation "
                "is disabled, all configs will be accepted without validation",
                e,
            )
            self.validators = []
            self.config_validator = None

        # Initialize plugin components using unified plugin manager
        try:
            from panther.plugins.core.plugin_discovery import home_plugin_directories
            from panther.plugins.plugin_manager import PluginManager

            # Set up plugin discovery
            plugin_dirs = []
            if self.exec_env_dir:
                plugin_dirs.append(self.exec_env_dir)
            if self.net_env_dir:
                plugin_dirs.append(self.net_env_dir)
            if not plugin_dirs:
                # Use default plugin directories
                plugin_base = self.panther_dir / "panther" / "plugins"
                plugin_dirs = [
                    str(plugin_base / "protocols"),  # Add protocols directory
                    str(plugin_base / "environments"),
                    str(plugin_base / "services"),
                ]
                plugin_dirs.extend(home_plugin_directories())

            self.plugin_discovery = PluginManager(
                plugin_directories=plugin_dirs,
                enable_cache=self.enable_cache,
            )
            self.add_custom_validator(self._check_required_plugins)

        except Exception as e:
            self.logger.error(
                "Failed to initialize plugin components: %s — plugin discovery "
                "is disabled, plugin lists will be empty",
                e,
            )
            self.plugin_discovery = None

    def _check_required_plugins(
        self, config: "ExperimentConfig"
    ) -> "validation_ops.ValidationResult":
        """Report each plugin the experiment names that discovery cannot find.

        ``panther run`` refuses such an experiment when it starts; this check
        gives every validation of the experiment the same verdict.

        Args:
            config: The experiment configuration being validated.

        Returns:
            One error per missing IUT, tester or environment plugin.
        """
        result = validation_ops.ValidationResult()
        self.plugin_discovery.discover_plugins()
        _, messages = self.plugin_discovery.validate_experiment_plugins(config)
        for message in messages:
            result.add_error("plugins", message)
        return result

    def _get_default_panther_dir(self) -> Path:
        """Get default PANTHER directory.

        Returns:
            Path to PANTHER installation
        """
        # Try to find PANTHER directory
        current = Path(__file__).resolve()

        # Go up until we find the panther directory
        while current.parent != current:
            if (current / "panther").exists():
                return current
            current = current.parent

        # Fallback to current working directory
        return Path.cwd()

    # Context manager support
    def __enter__(self):
        """Enter context manager."""
        self.logger.debug("Entering ConfigurationManager context")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Exit context manager."""
        self.logger.debug("Exiting ConfigurationManager context")

        # Log any exceptions
        if exc_type is not None:
            self.logger.error(f"Exception in context: {exc_type.__name__}: {exc_val}")

        # Return None to propagate exceptions normally
        return None

    def __repr__(self) -> str:
        """String representation.

        ``plugin_cache`` is the present setting of the shared PluginManager,
        which a later caller may have changed; without one it is disabled.
        """
        cache_on = self.plugin_discovery and self.plugin_discovery.enable_cache
        return (
            f"ConfigurationManager("
            f"plugin_cache={'enabled' if cache_on else 'disabled'}, "
            f"auto_fix={'enabled' if self.auto_fix_configs else 'disabled'}"
            f")"
        )

    # Plugin Discovery Delegation Methods
    def discover_plugins(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Discover all available plugins.

        Args:
            force_refresh: Force re-discovery even if cached

        Returns:
            Dictionary of plugin name to metadata
        """
        if self.plugin_discovery:
            plugins_dict = self.plugin_discovery.discover_plugins(force_refresh)
            return {name: plugin.to_dict() for name, plugin in plugins_dict.items()}
        return {}

    def get_plugin_metadata(self, plugin_name: str) -> Optional[Dict[str, Any]]:
        """Get metadata for a specific plugin.

        Args:
            plugin_name: Name of the plugin

        Returns:
            Plugin metadata or None if not found
        """
        if self.plugin_discovery:
            metadata = self.plugin_discovery.get_plugin(plugin_name)
            return metadata.to_dict() if metadata else None
        return None

    def discover_available_versions(
        self, protocol: Optional[str] = None
    ) -> Dict[str, List[str]]:
        """Discover available versions for protocols.

        Args:
            protocol: Optional protocol to filter by

        Returns:
            Dictionary mapping protocol names to version lists; empty when a
            plugin folder refuses entry, which a WARNING names
        """
        if self.plugin_discovery:
            try:
                return self.plugin_discovery.discover_protocol_versions(protocol)
            except OSError as error:
                self.logger.warning("Could not look for protocol versions: %s", error)
        return {}

    def get_plugin_schemas(self) -> Dict[str, type]:
        """Get all plugin config model classes from the schema registry.

        Returns:
            Dictionary mapping plugin names to config model classes
        """
        try:
            from panther.plugins.core.plugin_decorators import get_all_config_models

            return get_all_config_models()
        except ImportError:
            return {}


# Global instance management
_global_config_manager: Optional[ConfigurationManager] = None
_global_config_manager_lock = threading.Lock()


def get_config_manager() -> ConfigurationManager:
    """Get the global configuration manager instance (lazy initialization).

    Threads that call this first at the same time get the same instance. Each
    may build one, and the first that is finished is kept.

    Returns:
        Global ConfigurationManager instance
    """
    global _global_config_manager
    if _global_config_manager is None:
        # Built without the lock: a build can import plugin modules, and one
        # that asks for this manager as it is imported needs the lock
        built = ConfigurationManager()
        with _global_config_manager_lock:
            if _global_config_manager is None:
                _global_config_manager = built
    return _global_config_manager


# Convenience functions
def load_experiment(
    config_path: Union[str, Path], validate: bool = True, auto_fix: bool = True
) -> "ExperimentConfig":
    """Convenience function to load experiment configuration.

    Args:
        config_path: Path to configuration file
        validate: Whether to validate configuration
        auto_fix: Whether to auto-fix issues

    Returns:
        Loaded ExperimentConfig instance
    """
    return get_config_manager().load_experiment_config(
        config_path, validate=validate, auto_fix=auto_fix
    )


def validate_service(service_dict: Dict[str, Any]) -> "ServiceConfig":
    """Convenience function to validate service configuration.

    Args:
        service_dict: Service configuration dictionary

    Returns:
        Validated ServiceConfig instance
    """
    return get_config_manager().validate_service_configuration(service_dict)


def discover_versions(protocol: Optional[str] = None) -> Dict[str, List[str]]:
    """Convenience function to discover available protocol versions.

    Args:
        protocol: Optional protocol to filter by

    Returns:
        Dictionary of protocol to version lists
    """
    return get_config_manager().discover_available_versions(protocol)
