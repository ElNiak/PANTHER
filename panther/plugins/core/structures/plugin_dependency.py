"""A plugin's dependency on another plugin, with an optional version spec and type."""

import logging
from dataclasses import dataclass
from typing import Optional

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from panther.plugins.core.structures.plugin_type import PluginType


@dataclass
class PluginDependency:
    """Represents a dependency requirement for a plugin."""

    name: str
    version_spec: str = "*"  # e.g., ">=1.0.0", "<2.0.0", "==1.2.3"
    plugin_type: Optional[PluginType] = None

    def __post_init__(self) -> None:
        """Turn a plugin type given as a string, such as "protocol", into a PluginType.

        A string that names no plugin type is kept as it is, with a warning, so a
        plugin that declares one still imports.
        """
        if isinstance(self.plugin_type, str):
            try:
                self.plugin_type = PluginType(self.plugin_type)
            except ValueError:
                logging.getLogger("PluginDependency").warning(
                    "Dependency '%s' names an unknown plugin type '%s'",
                    self.name,
                    self.plugin_type,
                )

    def is_satisfied_by(self, version_str: str) -> bool:
        """Check if a given version satisfies this dependency."""
        if self.version_spec == "*":
            return True

        try:
            # Parse version spec and check
            spec = SpecifierSet(self.version_spec)
            return Version(version_str) in spec
        except (InvalidSpecifier, InvalidVersion, TypeError):
            return False
