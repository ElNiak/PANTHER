"""Plugin Catalog System.

This module provides plugin discovery, cataloging, and dependency lookup and
validation for the PANTHER plugin ecosystem.
"""

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Set, Tuple

from panther.plugins.core.structures.plugin_dependency import PluginDependency
from panther.plugins.core.structures.plugin_manifest import PluginManifest
from panther.plugins.core.structures.plugin_registration import PluginRegistration

if TYPE_CHECKING:
    from panther.config.core.models import ExperimentConfig

# How a message names a plugin of each catalog type.
_PLUGIN_KINDS = {
    "iut": "an IUT plugin",
    "tester": "a tester plugin",
    "service": "a legacy service plugin",
    "network_environment": "a network environment plugin",
    "execution_environment": "an execution environment plugin",
    "protocol": "a protocol plugin",
    "observer": "an observer plugin",
}

# For each service catalog type: the implementation.type a service writes for
# it, and the role the service then gives its plugin.
_SERVICE_ROLES = {"iut": ("iut", "an IUT"), "tester": ("testers", "a tester")}

# For each environment section of a test: how a message names the role its
# plugin has. The section's name is also the one catalog type it takes.
_ENVIRONMENT_ROLES = {
    "network_environment": "its network environment",
    "execution_environment": "an execution environment",
}


def service_types_named(catalog_ids: Iterable[str], plugin_name: str) -> Set[str]:
    """Return the types a plugin name is registered under in the catalog.

    Args:
        catalog_ids: The catalog's ids, each ``"<type>:<name>"``.
        plugin_name: The name a service's implementation.name gives.

    Returns:
        The type part of each id whose name part is ``plugin_name``.
    """
    types = set()
    for plugin_id in catalog_ids:
        plugin_type, _, name = plugin_id.partition(":")
        if name == plugin_name:
            types.add(plugin_type)
    return types


def _describe_types(plugin_types: Iterable[str]) -> str:
    """Name the catalog types a plugin is registered under, in words.

    Args:
        plugin_types: The catalog types, at least one.

    Returns:
        The types' kinds, sorted by type, in one phrase: ``"an IUT plugin and
        a tester plugin"``.
    """
    kinds = [
        _PLUGIN_KINDS.get(plugin_type, f"a plugin of type '{plugin_type}'")
        for plugin_type in sorted(plugin_types)
    ]
    return kinds[0] if len(kinds) == 1 else ", ".join(kinds[:-1]) + " and " + kinds[-1]


def explain_service_plugin_mismatch(
    plugin_name: str, wanted_type: str, registered_types: Iterable[str]
) -> Optional[str]:
    """Say why a service cannot use a plugin registered only under other types.

    Args:
        plugin_name: The plugin the service names.
        wanted_type: The catalog type the service's implementation.type looks
            the plugin up under: ``"iut"`` or ``"tester"``.
        registered_types: The types the plugin name is registered under (see
            :func:`service_types_named`), none of them ``wanted_type``.

    Returns:
        None when the name is registered under no type, or when
        ``wanted_type`` is no service type. Otherwise a clause to follow a
        service's name: ``"names 'picoquic' as a tester (implementation.type
        'testers'), but 'picoquic' is an IUT plugin: set implementation.type to
        'iut'"`` when the plugin is registered under the other service type,
        and, when it is registered only under types no service can use, one
        that names them, sorted, and asks for an IUT or tester plugin in
        implementation.name.
    """
    types = sorted(set(registered_types))
    if not types or wanted_type not in _SERVICE_ROLES:
        return None
    value, role = _SERVICE_ROLES[wanted_type]
    named = (
        f"names '{plugin_name}' as {role} (implementation.type '{value}'), "
        f"but '{plugin_name}'"
    )
    other_type = "tester" if wanted_type == "iut" else "iut"
    if other_type in types:
        return (
            f"{named} is {_PLUGIN_KINDS[other_type]}: set implementation.type to "
            f"'{_SERVICE_ROLES[other_type][0]}'"
        )
    return (
        f"{named} is not an IUT or tester plugin (it is registered as "
        f"{_describe_types(types)}): name an IUT or tester plugin in "
        "implementation.name"
    )


def explain_unusable_service_plugin(
    service: str, implementation: Any, catalog_ids: Iterable[str]
) -> Optional[str]:
    """Say why no plugin serves a service, in the words a run refuses it in.

    The plugin is looked up under its catalog id, ``"tester:<name>"`` for a
    tester and ``"iut:<name>"`` otherwise, the id service setup looks up.

    Args:
        service: How the message names the service, such as ``"Service 't/s'"``.
        implementation: The service's implementation: its ``name``, and its
            ``type``, text or an ImplementationType member, an IUT without one.
        catalog_ids: The catalog's ids, each ``"<type>:<name>"``.

    Returns:
        None when the plugin is registered under the service's type. A text
        that does not name the service when its name is registered under no
        type, and otherwise the service followed by the clause of
        :func:`explain_service_plugin_mismatch`.
    """
    written_type = getattr(implementation, "type", "iut")
    written_type = getattr(written_type, "value", written_type)
    wanted_type = "tester" if written_type.lower() == "testers" else "iut"
    registered_types = service_types_named(catalog_ids, implementation.name)
    if wanted_type in registered_types:
        return None
    reason = explain_service_plugin_mismatch(
        implementation.name, wanted_type, registered_types
    )
    if reason is None:
        kind = "tester" if wanted_type == "tester" else "IUT implementation"
        return f"Required {kind} plugin '{implementation.name}' not found"
    return f"{service} {reason}"


class PluginCatalog:
    """Central catalog for plugin discovery, validation, and dependency management.

    This class maintains a registry of all available plugins, handles discovery
    from various sources, and finds the plugin that satisfies a dependency.
    """

    CACHE_FILENAME = ".plugin_catalog_cache.json"

    def __init__(self, discovery_paths: Optional[List[str]] = None):
        """Initialize the plugin catalog.

        Args:
            discovery_paths: List of paths to search for plugins
        """
        self.logger = logging.getLogger("PluginCatalog")
        self.discovery_paths = discovery_paths or []
        self.catalog: Dict[str, PluginManifest] = {}
        self.registrations: Dict[str, PluginRegistration] = {}

    def add_discovery_path(self, path: str) -> None:
        """Add a new path for plugin discovery."""
        if path not in self.discovery_paths:
            self.discovery_paths.append(path)
            self.logger.debug("Added discovery path: %s", path)

    def scan_plugins(self, use_cache: bool = True) -> Dict[str, PluginManifest]:
        """Scan all discovery paths for plugins.

        Args:
            use_cache: Whether to use cached catalog if available

        Returns:
            Dictionary mapping plugin IDs to manifests
        """
        # Try to load from cache first
        from panther.plugins.core.plugin_decorators import get_decorated_plugins

        # Clear existing catalog
        self.catalog.clear()

        # Load all plugins from decorator registry
        decorated_plugins = get_decorated_plugins()
        for plugin_id, (plugin_class, manifest) in decorated_plugins.items():
            self.catalog[plugin_id] = manifest

        self.logger.info("Loaded %d plugins from decorator registry", len(self.catalog))
        return self.catalog

    def _find_dependency(self, dependency: PluginDependency) -> Optional[str]:
        """Find a plugin that satisfies the dependency."""
        for plugin_id, manifest in self.catalog.items():
            # Check name match
            if manifest.name == dependency.name:
                # Check type match if specified
                if dependency.plugin_type and manifest.type != dependency.plugin_type:
                    continue
                # Check version match
                if dependency.is_satisfied_by(manifest.version):
                    return plugin_id
        return None

    def get_plugin_info(self, plugin_id: str) -> Optional[Dict[str, Any]]:
        """Get detailed information about a plugin."""
        manifest = self.catalog.get(plugin_id)
        if not manifest:
            return None

        info = manifest.to_dict()

        # Add dependency information
        info["resolved_dependencies"] = []
        for dep in manifest.dependencies:
            dep_id = self._find_dependency(dep)
            if dep_id:
                dep_manifest = self.catalog[dep_id]
                info["resolved_dependencies"].append(
                    {
                        "name": dep.name,
                        "version_spec": dep.version_spec,
                        "resolved_to": f"{dep_manifest.name} v{dep_manifest.version}",
                    }
                )

        return info

    def _load_cache(self) -> bool:
        """Load catalog from cache file."""
        cache_path = Path(self.CACHE_FILENAME)
        if not cache_path.exists():
            return False

        try:
            with open(cache_path) as f:
                cache_data = json.load(f)

            # Check if cache is still valid (simple timestamp check could be added)
            self.catalog.clear()
            for plugin_id, manifest_data in cache_data.items():
                self.catalog[plugin_id] = PluginManifest.from_dict(manifest_data)

            return True
        except Exception as e:
            self.logger.warning("Failed to load cache: %s", e)
            return False

    def _save_cache(self) -> None:
        """Save catalog to cache file."""
        try:
            cache_data = {
                plugin_id: manifest.to_dict()
                for plugin_id, manifest in self.catalog.items()
            }

            with open(self.CACHE_FILENAME, "w") as f:
                json.dump(cache_data, f, indent=2)

        except Exception as e:
            self.logger.warning("Failed to save cache: %s", e)

    def validate_experiment_plugins(
        self, experiment_config: "ExperimentConfig"
    ) -> Tuple[bool, List[str]]:
        """Validate that all plugins required by an experiment are available.

        An environment plugin is matched by its manifest's name and by the
        catalog types that name is registered under, the type parts of its ids.
        A test's network environment must be a network environment plugin, and
        each execution_environment entry an execution environment plugin. A name
        missing from the catalog is reported once for each of the two sections
        that names it, and a name registered only under other types once for each
        test and section that names it, with the types it has.

        A service's plugin is looked up by
        :func:`explain_unusable_service_plugin`. A name missing from the catalog
        is reported once for each implementation type that names it. A name
        registered only under other types, the type parts of the catalog ids
        whose name part is the name, is reported for each service that names it,
        by the service's ``"<test>/<service>"`` key, in the words of
        :func:`explain_service_plugin_mismatch`: with the implementation type to
        write when the plugin is registered under the other service type, and
        otherwise with the types it has and a request for an IUT or tester
        plugin.

        Environment plugins are checked before services, each in the
        configuration's order.

        Args:
            experiment_config: an ExperimentConfig; its services are read through
                get_all_services().

        Returns:
            Tuple of (is_valid, error_messages)
        """
        errors = []
        # (test name, plugin name, test section) of each environment plugin, in
        # order
        required_environments: Dict[Tuple[str, str, str], None] = {}

        # Load plugins if not already in catalog
        if not self.catalog:
            self.scan_plugins()

        # A copy: a lookup in another thread may add a plugin to the catalog
        catalog = dict(self.catalog)

        # Extract required plugins from experiment config
        for test in experiment_config.tests:
            # Check network environment
            if hasattr(test, "network_environment") and test.network_environment:
                env_type = test.network_environment.type
                if env_type:
                    required_environments[
                        (test.name, env_type, "network_environment")
                    ] = None

            # Check execution environments
            if hasattr(test, "execution_environment") and test.execution_environment:
                for exec_env in test.execution_environment:
                    if hasattr(exec_env, "type") and exec_env.type:
                        required_environments[
                            (test.name, exec_env.type, "execution_environment")
                        ] = None

        # A catalog id is "<type>:<name>"; the type is read from the id
        # because a manifest's type may be a PluginType or a string. A
        # service's types are read from the ids whose name part is its plugin's
        # name, the name service setup looks up; an environment's types are read
        # from the ids whose manifest has its name.
        types_by_manifest_name: Dict[str, Set[str]] = {}
        for plugin_id, manifest in catalog.items():
            types_by_manifest_name.setdefault(manifest.name, set()).add(
                plugin_id.partition(":")[0]
            )

        # Validate each required plugin
        reported_missing = set()

        def report_missing(plugin_name: str, plugin_desc: str) -> None:
            if (plugin_name, plugin_desc) not in reported_missing:
                reported_missing.add((plugin_name, plugin_desc))
                errors.append(
                    f"Required {plugin_desc} plugin '{plugin_name}' not found"
                )

        for test_name, plugin_name, section in required_environments:
            registered_types = types_by_manifest_name.get(plugin_name)
            if not registered_types:
                report_missing(plugin_name, section.replace("_", " "))
                continue
            if section not in registered_types:
                role, kind = _ENVIRONMENT_ROLES[section], _PLUGIN_KINDS[section]
                errors.append(
                    f"Test '{test_name}' names '{plugin_name}' as {role} "
                    f"({section}.type), but '{plugin_name}' is not {kind} (it is "
                    f"registered as {_describe_types(registered_types)}): name "
                    f"{kind} in {section}.type"
                )

        # Check services
        for service_key, service_config in experiment_config.get_all_services().items():
            if hasattr(service_config, "implementation"):
                problem = explain_unusable_service_plugin(
                    f"Service '{service_key}'", service_config.implementation, catalog
                )
                # The text of a missing plugin is the same for every service
                if problem is not None and problem not in errors:
                    errors.append(problem)

        return len(errors) == 0, errors

    def validate_plugin_dependencies(self, plugin_name: str) -> Tuple[bool, List[str]]:
        """Validate plugin dependencies.

        Args:
            plugin_name: Name of plugin to validate

        Returns:
            Tuple of (all_satisfied, missing_dependencies)
        """
        # Find the plugin manifest
        target_manifest = None
        for plugin_id, manifest in self.catalog.items():
            if manifest.name == plugin_name:
                target_manifest = manifest
                break

        if not target_manifest:
            return False, [f"Plugin '{plugin_name}' not found"]

        # Check dependencies
        missing = []
        for dep in target_manifest.dependencies:
            # Find if dependency is satisfied
            dependency_satisfied = False
            for plugin_id, manifest in self.catalog.items():
                if manifest.name == dep.name:
                    # Check version compatibility if needed
                    if dep.is_satisfied_by(manifest.version):
                        dependency_satisfied = True
                        break

            if not dependency_satisfied:
                missing.append(f"Missing dependency: {dep.name} {dep.version_spec}")

        return len(missing) == 0, missing

    def refresh(self) -> None:
        """Refresh the plugin catalog."""
        self.logger.info("Refreshing plugin catalog")
        self.catalog.clear()
        self.scan_plugins(use_cache=False)
