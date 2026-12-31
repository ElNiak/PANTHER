"""Plugin Discovery Module.

This module provides plugin discovery functionality for the PANTHER framework,
using the decorator registry to identify available plugins.
"""

import fnmatch
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from panther.core.utils.logging_mixin import LoggerMixin
from panther.plugins.core.structures.plugin_manifest import PluginManifest
from panther.plugins.core.structures.plugin_metadata import PluginMetadata

#: The plugin folder names discovery skips, as ``fnmatch`` patterns: a name
#: that starts with ``_`` or ``.``, and the folders that hold shared code
#: rather than a plugin. Discovery never looks inside such a folder, so a
#: plugin written into one is never imported and never registered.
SKIPPED_PLUGIN_FOLDERS = ("_*", ".*", "mixins", "utils", "tests", "base")


def is_skipped_plugin_folder(name: str) -> bool:
    """Return whether plugin discovery skips a folder of this name.

    Args:
        name: The folder's name.

    Returns:
        bool: True when the name matches one of ``SKIPPED_PLUGIN_FOLDERS``.
    """
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in SKIPPED_PLUGIN_FOLDERS)


def home_plugin_directories() -> List[str]:
    """Return the per-user plugin folders that an installed PANTHER also scans.

    Run from an installed package, ``panther create plugin`` writes a new
    plugin under ``~/.panther/plugins/<type>s/``, so discovery reads those
    folders too. A checkout keeps its plugins in the source tree.

    Returns:
        The ``protocols``, ``environments`` and ``services`` folders under
        ``~/.panther/plugins/``, whether or not they exist: a scan passes over
        a missing one, and a plugin in one made later is found. An empty list
        in a checkout.
    """
    from panther.tools.plugins.plugin_creator import is_development_mode

    if is_development_mode():
        return []
    home_plugins = Path.home() / ".panther" / "plugins"
    return [
        str(home_plugins / type_dir)
        for type_dir in ("protocols", "environments", "services")
    ]


class PluginDiscovery(LoggerMixin):
    """Discovers plugins in the PANTHER framework using the decorator registry.

    This class provides a clean interface for plugin discovery, following
    the Single Responsibility Principle by focusing only on discovery logic.
    """

    def __init__(
        self,
        plugin_directories: Optional[List[str]] = None,
        enable_cache: bool = True,
        cache_ttl: int = 3600,
    ):
        """Initialize the plugin discovery system.

        Args:
            plugin_directories: Optional list of directories to scan for plugins
            enable_cache: Enable version and schema caching
            cache_ttl: Cache time-to-live in seconds
        """
        super().__init__()
        self.discovered_plugins: Dict[str, PluginMetadata] = {}
        self.plugin_directories = plugin_directories or self._get_default_directories()

        # Cache configuration
        self.enable_cache = enable_cache
        self.cache_ttl = cache_ttl
        self._cache_timestamp = 0
        self._version_cache: Dict[str, List[str]] = {}

    def discover_plugins(
        self,
        force_refresh: bool = False,
        external_plugin_paths: Optional[List[str]] = None,
    ) -> Dict[str, PluginMetadata]:
        """Discover all plugins from the decorator registry.

        Args:
            force_refresh: If True, refresh the plugin list
            external_plugin_paths: Additional paths to scan for external plugins

        Returns:
            Dictionary mapping plugin IDs to metadata
        """
        from panther.plugins.core.plugin_decorators import get_decorated_plugins

        if force_refresh or not self.discovered_plugins:
            self.clear_cache()

            # First, scan and import core plugin modules
            self.logger.debug("Starting core plugin discovery")
            self.scan_and_import_plugins()

            # Then scan external plugin directories if provided
            if external_plugin_paths:
                self.logger.debug(
                    f"Scanning external plugin paths: {external_plugin_paths}"
                )
                self.scan_external_plugins(external_plugin_paths)

            # Get all plugins from decorator registry
            decorated_plugins = get_decorated_plugins()
            self.logger.debug(
                f"Found {len(decorated_plugins)} plugins in decorator registry"
            )

            # A list of its own, stored once it is whole: a clear_cache or
            # another thread's discovery meanwhile takes nothing out of it
            found: Dict[str, PluginMetadata] = {}
            for plugin_id, (plugin_class, manifest) in decorated_plugins.items():
                self.logger.debug(f"Processing plugin {plugin_id}")

                # Check compatibility with current PANTHER version
                try:
                    from panther import __version__ as panther_version

                    if not manifest.is_compatible_with_panther(panther_version):
                        self.logger.warning(
                            "Plugin '%s' may be incompatible with PANTHER %s",
                            manifest.name,
                            panther_version,
                        )
                except ImportError:
                    pass

                # Use automatic conversion to ensure all fields including runtime_mode are preserved
                try:
                    from panther.plugins.core.conversion.structure_converter import (
                        auto_convert_manifest_to_metadata,
                    )

                    metadata = auto_convert_manifest_to_metadata(manifest)
                except ImportError:
                    # Fallback to manual conversion if auto-converter not available
                    metadata = self._convert_manifest_to_metadata(manifest)
                if metadata:
                    found[metadata.name] = metadata
                    self.logger.debug(
                        f"Discovered plugin: {metadata.name} " f"({metadata.type})"
                    )

                    # Discover and register version configurations for this plugin
                    self._discover_plugin_versions(metadata)
                else:
                    self.logger.warning(f"Failed to convert manifest for {plugin_id}")

            # Validate all registered plugins
            from panther.plugins.core.plugin_decorators import (
                validate_decorated_plugins,
            )

            validation_errors = validate_decorated_plugins()
            if validation_errors:
                for pname, errors in validation_errors.items():
                    self.logger.warning(
                        "Plugin '%s' has validation issues: %s", pname, errors
                    )

            self.logger.info(f"Discovered {len(found)} plugins from decorator registry")
            self.discovered_plugins = found.copy()
            return found

        return self.discovered_plugins.copy()

    def _convert_manifest_to_metadata(
        self, manifest: PluginManifest
    ) -> Optional[PluginMetadata]:
        """Convert PluginManifest from decorator to PluginMetadata."""
        try:
            # Convert dependencies to list of strings
            deps = []
            if manifest.dependencies:
                for dep in manifest.dependencies:
                    if hasattr(dep, "name"):
                        deps.append(dep.name)
                    else:
                        deps.append(str(dep))

            return PluginMetadata(
                name=manifest.name,
                version=manifest.version,
                type=(
                    manifest.type.value
                    if hasattr(manifest.type, "value")
                    else str(manifest.type)
                ),
                supported_protocols=manifest.supported_protocols or [],
                path=Path(manifest.file_path) if manifest.file_path else None,
                dependencies=deps,
                description=manifest.description or "",
                author=manifest.author or "",
                capabilities=manifest.capabilities or [],
                runtime_mode=getattr(manifest, "runtime_mode", None),
                external_dependencies=manifest.external_dependencies or [],
                tags=manifest.tags or [],
            )
        except Exception as e:
            self.logger.error(f"Failed to convert manifest to metadata: {e}")
            return None

    def get_plugins_by_type(self, plugin_type: str) -> List[PluginMetadata]:
        """Get all discovered plugins of a specific type."""
        return [
            metadata
            for metadata in self.discovered_plugins.values()
            if metadata.type == plugin_type
        ]

    def get_plugin(self, plugin_name: str) -> Optional[PluginMetadata]:
        """Get metadata for a specific plugin by name."""
        return self.discovered_plugins.get(plugin_name)

    def clear_cache(self) -> None:
        """Clear the discovery cache."""
        self.discovered_plugins.clear()
        self.logger.debug("Cleared plugin discovery cache")

    def _get_default_directories(self) -> List[str]:
        """Get default plugin directories."""
        base_path = Path(__file__).parent.parent
        return [
            str(
                base_path / "protocols"
            ),  # Add protocols directory for protocol plugin discovery
            str(base_path / "services" / "iut"),
            str(base_path / "services" / "testers"),
            str(base_path / "environments" / "network_environment"),
            str(base_path / "environments" / "execution_environment"),
        ]

    def scan_and_import_plugins(self) -> None:
        """Optimized plugin scanning using naming conventions.

        Instead of walking all files, directly check for expected plugin patterns:
        plugin_directory/plugin_name/plugin_name.py

        This method is much faster as it only checks expected locations rather
        than scanning hundreds of files.

        A directory the system refuses to enter is named with the error in a
        WARNING line, and the next one is scanned.
        """
        self.logger.debug(f"Scanning of plugin directories: {self.plugin_directories}")
        for directory in self.plugin_directories:
            try:
                directory_path = Path(directory)
                if not directory_path.exists():
                    self.logger.debug(f"Directory does not exist: {directory_path}")
                    continue
                self.logger.debug(f"Scanning directory: {directory_path}")

                for plugin_file in self.list_plugin_main_files(
                    directory, on_error=self.logger.debug
                ):
                    self._import_module_file(plugin_file)

                if directory_path.name == "services":
                    testers_dir = directory_path / "testers"
                    if not testers_dir.exists():
                        self.logger.warning(
                            f"Testers directory not found: {testers_dir}"
                        )
            except OSError as e:
                self.logger.warning(f"Error scanning plugin directory {directory}: {e}")

    def list_plugin_main_files(
        self, directory: str, on_error: Optional[Callable[[str], None]] = None
    ) -> List[Path]:
        """List the main file of each plugin a scan of ``directory`` imports.

        A plugin's main file is ``plugin_name/plugin_name.py``. Where the plugin
        folders sit below ``directory`` depends on its name. The plugin manager
        calls this on each lookup, so it logs nothing itself.

        Args:
            directory: One of the plugin directories. One that does not exist
                holds no plugin.
            on_error: Called with a line that names the folder and the error for
                each listing that ends early because a folder cannot be read.

        Returns:
            The main files, in the order a scan imports them.

        Raises:
            OSError: If the system refuses to say whether a folder that holds
                plugin folders exists.
        """
        root = Path(directory)
        flat = self._list_type_directory
        nested = self._list_nested_directory

        if root.name in ("testers", "network_environment", "execution_environment"):
            # These are already plugin type directories
            folders = [(root, flat)]
        elif root.name in ("iut", "protocols", "environments"):
            # These hold one directory per protocol, or per plugin type
            folders = [(root, nested)]
        elif root.name == "services":
            folders = [(root / "iut", nested), (root / "testers", flat)]
        else:
            # This is a base plugins directory
            folders = [
                (root / "protocols", flat),
                (root / "services" / "iut", nested),
                (root / "services" / "testers", flat),
                (root / "environments", nested),
            ]

        main_files: List[Path] = []
        for folder, list_folder in folders:
            if folder.exists():
                main_files.extend(list_folder(folder, on_error))
        return main_files

    def scan_external_plugins(self, external_plugin_paths: List[str]) -> None:
        """Scan external plugin directories.

        External plugins should follow the same naming convention as core plugins:
        plugin_directory/plugin_name/plugin_name.py

        Args:
            external_plugin_paths: List of external plugin directory paths
        """
        self.logger.debug(f"Scanning external plugin paths: {external_plugin_paths}")
        for external_path in external_plugin_paths:
            external_path_obj = Path(external_path)
            if not external_path_obj.exists():
                self.logger.warning(
                    f"External plugin path does not exist: {external_path}"
                )
                continue

            self.logger.debug(f"Scanning external plugin directory: {external_path}")
            if external_path_obj.is_file() and external_path_obj.suffix == ".py":
                # Direct Python file
                self._import_module_file(external_path_obj)
            elif external_path_obj.is_dir():
                # Check if it's a plugin directory (contains plugin_name.py)
                plugin_file = external_path_obj / f"{external_path_obj.name}.py"
                if plugin_file.exists():
                    # This is a plugin directory
                    self._import_module_file(plugin_file)
                else:
                    # This is a directory containing plugins
                    for main_file in self._list_type_directory(
                        external_path_obj, on_error=self.logger.debug
                    ):
                        self._import_module_file(main_file)

    def _list_type_directory(
        self, directory: Path, on_error: Optional[Callable[[str], None]] = None
    ) -> List[Path]:
        """List the main files of the plugins in a plugin type directory.

        Directly checks for the plugin_name/plugin_name.py pattern instead of
        walking all files.

        Args:
            directory: Plugin type directory to list
            on_error: Called with a line that names the directory and the error
                when a folder cannot be read

        Returns:
            The main files; those listed before a folder that cannot be read,
            when there is one.
        """
        main_files: List[Path] = []
        try:
            for plugin_dir in directory.iterdir():
                if not plugin_dir.is_dir() or is_skipped_plugin_folder(plugin_dir.name):
                    continue

                # Check for plugin_name.py file
                plugin_file = plugin_dir / f"{plugin_dir.name}.py"
                if plugin_file.exists():
                    main_files.append(plugin_file)
        except OSError as e:
            # The rest of this directory is left out; the others are still listed
            if on_error:
                on_error(f"Error scanning plugin type directory {directory}: {e}")
        return main_files

    def _list_nested_directory(
        self, directory: Path, on_error: Optional[Callable[[str], None]] = None
    ) -> List[Path]:
        """List the main files in nested plugin directories (e.g., services/iut/quic/*).

        Args:
            directory: Directory containing nested plugin structures
            on_error: Called with a line that names the directory and the error
                when a folder cannot be read

        Returns:
            The main files; those listed before a folder that cannot be read,
            when there is one.
        """
        main_files: List[Path] = []
        try:
            for protocol_or_type_dir in directory.iterdir():
                if not protocol_or_type_dir.is_dir() or is_skipped_plugin_folder(
                    protocol_or_type_dir.name
                ):
                    continue

                # This could be a protocol directory (like 'quic') or direct plugin directory
                main_files.extend(
                    self._list_type_directory(protocol_or_type_dir, on_error)
                )
        except OSError as e:
            # The rest of this directory is left out; the others are still listed
            if on_error:
                on_error(f"Error scanning nested directory {directory}: {e}")
        return main_files

    def _import_module_file(self, file_path: Path):
        """Import a single Python module file.

        Args:
            file_path: Path to the Python file
        """
        try:
            # Generate a unique module name based on the file path
            # Convert to relative path from panther module
            try:
                relative_path = file_path.relative_to(
                    Path(__file__).parent.parent.parent
                )
                module_name = "panther." + str(relative_path).replace("/", ".").replace(
                    "\\", "."
                ).replace(".py", "")
            except ValueError:
                # If not under panther, use absolute path but remove leading slash
                module_name = (
                    str(file_path)
                    .replace("/", ".")
                    .replace("\\", ".")
                    .replace(".py", "")
                    .lstrip(".")
                )

            # Use the plugin loader utils to import the module
            from panther.plugins.core.plugin_loader_utils import PluginManagerUtils

            PluginManagerUtils.load_module_from_file(file_path, module_name)
            self.logger.info(f"Imported plugin module: {file_path}")

        except Exception as e:
            # Don't fail on import errors - some files may not be plugins
            self.logger.warning(f"Could not import {file_path}: {e}")
            import traceback

            self.logger.debug(f"Traceback: {traceback.format_exc()}")

    def _discover_plugin_versions(self, metadata: PluginMetadata):
        """Discover and register version configurations for a plugin."""
        if not metadata.path or not metadata.supported_protocols:
            return

        from pathlib import Path

        from panther.plugins.core.version_loader import VersionLoader

        plugin_path = Path(metadata.path)
        if plugin_path.is_file():
            plugin_path = plugin_path.parent

        version_loader = VersionLoader()

        for protocol in metadata.supported_protocols:
            try:
                versions = version_loader.discover_and_load_versions(
                    metadata.name, plugin_path, protocol
                )
                if versions:
                    self.logger.debug(
                        f"Loaded {len(versions)} version configs for {metadata.name}: "
                        f"{list(versions.keys())}"
                    )
            except Exception as e:
                self.logger.warning(
                    f"Failed to load versions for {metadata.name}:{protocol}: {e}"
                )

    def _is_cache_valid(self) -> bool:
        """Check if cache is still valid."""
        if not self.enable_cache:
            return False
        return time.time() - self._cache_timestamp < self.cache_ttl

    def discover_protocol_versions(
        self, protocol: Optional[str] = None
    ) -> Dict[str, List[str]]:
        """Discover available protocol versions.

        Args:
            protocol: Optional protocol to filter by

        Returns:
            Dictionary mapping protocols to version lists
        """
        cache_key = protocol or "all"

        if cache_key in self._version_cache and self._is_cache_valid():
            return (
                {protocol: self._version_cache[cache_key]}
                if protocol
                else self._version_cache.copy()
            )

        self.logger.info(f"Discovering versions for protocol: {protocol or 'all'}")

        versions = {}

        # Scan protocol directories and service implementations
        for directory in self.plugin_directories:
            directory_path = Path(directory)

            # Check protocols directory
            protocols_dir = directory_path / "protocols"
            if protocols_dir.exists():
                for category in ["client_server", "peer_to_peer"]:
                    category_dir = protocols_dir / category
                    if category_dir.exists():
                        for proto_dir in category_dir.iterdir():
                            if not proto_dir.is_dir():
                                continue

                            proto_name = proto_dir.name
                            if protocol and proto_name != protocol:
                                continue

                            proto_versions = self._discover_versions_in_directory(
                                proto_dir
                            )
                            if proto_versions:
                                versions[proto_name] = proto_versions

            # Check service implementations
            services_dir = directory_path / "services"
            if services_dir.exists():
                for impl_type in ["iut", "testers"]:
                    type_dir = services_dir / impl_type
                    if type_dir.exists():
                        for proto_dir in type_dir.iterdir():
                            if not proto_dir.is_dir():
                                continue

                            proto_name = proto_dir.name
                            if protocol and proto_name != protocol:
                                continue

                            # Check each implementation
                            for impl_dir in proto_dir.iterdir():
                                if impl_dir.is_dir():
                                    impl_versions = (
                                        self._discover_versions_in_directory(impl_dir)
                                    )
                                    if impl_versions:
                                        if proto_name not in versions:
                                            versions[proto_name] = []
                                        versions[proto_name].extend(impl_versions)

        # Deduplicate and sort
        for proto in versions:
            versions[proto] = sorted(list(set(versions[proto])))
            self._version_cache[proto] = versions[proto]

        if not protocol:
            self._version_cache["all"] = versions

        return versions

    def _discover_versions_in_directory(self, directory: Path) -> List[str]:
        """Discover version files in a directory."""
        versions = []

        # Look for versions directory
        versions_dir = directory / "versions"
        if versions_dir.exists():
            for item in versions_dir.iterdir():
                if item.is_file() and item.suffix in [".yaml", ".yml", ".json"]:
                    versions.append(item.stem)
                elif item.is_dir():
                    versions.append(item.name)

        # Look for version files in config directory
        config_dir = directory / "config"
        if config_dir.exists():
            for item in config_dir.glob("version_*.y*ml"):
                version = item.stem.replace("version_", "")
                versions.append(version)

        # Check for hardcoded versions in config_schema.py
        config_schema = directory / "config_schema.py"
        if config_schema.exists() and "quic" in str(directory):
            # Add common QUIC versions if not found
            default_versions = ["rfc9000", "draft-29"]
            for v in default_versions:
                if v not in versions:
                    versions.append(v)

        return versions
