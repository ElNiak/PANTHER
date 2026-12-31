"""Placeholder parser for network-aware command resolution.

This module provides functionality to parse and validate network placeholders
in command templates using the format: @{service:attribute[secondary_name]:format}
The bracketed [secondary_name] segment and the trailing :format are both optional.
The bracket names a secondary endpoint, which carries only an IP: a resolver
takes it on the ip attribute only, and only a resolver whose capabilities set
secondary_endpoint_resolution true resolves one. A bracket that is empty or
holds only whitespace names no endpoint, and its placeholder is refused.
"""

import re
from typing import List, Optional

from panther.config.core.models.network_resolution import (
    NetworkAttribute,
    NetworkFormat,
    PlaceholderInfo,
)
from panther.core.exceptions import PlaceholderParsingException


class PlaceholderParser:
    """Parser for network placeholders in command templates."""

    # Regex pattern for matching placeholders: @{service:attribute[secondary_name]:format}
    # ([secondary_name] and :format are optional)
    PLACEHOLDER_PATTERN = re.compile(
        r"@\{([^:]+):([^:\[}]+)(?:\[([^\]]+)\])?(?::([^}]+))?\}"
    )
    # Group 1: service token
    # Group 2: attribute token (excluding [ and })
    # Group 3: optional secondary endpoint name (between [] after attribute)
    # Group 4: optional format suffix

    # A placeholder whose bracket is empty or holds only whitespace.
    # PLACEHOLDER_PATTERN does not match the empty one and takes the blank one.
    # The service token is a name PlaceholderInfo accepts and the attribute is
    # one word, so that other text, such as Perl's @{$r ? $r : []}, is left alone.
    # The format stops at a brace, so that a search over many unclosed @{ is fast.
    _NAMELESS_BRACKET_PATTERN = re.compile(
        r"@\{\s*[a-zA-Z][a-zA-Z0-9_-]*\s*:\s*\w+\s*\[\s*\](?::[^{}]+)?\}"
    )

    def __init__(self):
        """Initialize the placeholder parser."""
        self._valid_attributes = {attr.value for attr in NetworkAttribute}
        self._valid_formats = {fmt.value for fmt in NetworkFormat}

    def parse_placeholders(self, command_template: str) -> List[PlaceholderInfo]:
        """Parse all placeholders from a command template.

        Args:
            command_template: Command template containing placeholders

        Returns:
            List of parsed placeholder information

        Raises:
            PlaceholderParsingException: If parsing fails, or if a placeholder's
                bracket holds no secondary endpoint name; that refusal names
                the placeholder.
        """
        placeholders = []

        try:
            matches = self.PLACEHOLDER_PATTERN.finditer(command_template)

            for match in matches:
                service = match.group(1).strip()
                attribute = match.group(2).strip()
                secondary_name = match.group(3).strip() if match.group(3) else None
                format_type = match.group(4).strip() if match.group(4) else None
                raw_placeholder = match.group(0)

                placeholder_info = self._create_placeholder_info(
                    service,
                    attribute,
                    secondary_name,
                    format_type,
                    raw_placeholder,
                    command_template,
                )
                placeholders.append(placeholder_info)

        except Exception as e:
            raise PlaceholderParsingException(
                f"Failed to parse command template: {str(e)}",
                "unknown",
                command_template,
                str(e),
            )

        nameless = self._NAMELESS_BRACKET_PATTERN.search(command_template)
        if nameless:
            raise PlaceholderParsingException(
                "Empty secondary endpoint name. Remove the brackets, or name an "
                "endpoint (on ip only, where the environment resolves one)",
                nameless.group(0),
                command_template,
            )

        return placeholders

    def _create_placeholder_info(
        self,
        service: str,
        attribute: str,
        secondary_name: Optional[str],
        format_type: Optional[str],
        raw_placeholder: str,
        command_template: str,
    ) -> PlaceholderInfo:
        """Create PlaceholderInfo from parsed components.

        Args:
            service: Service name
            attribute: Network attribute
            secondary_name: Optional secondary endpoint name (from grammar's [name] capture)
            format_type: Format type (optional)
            raw_placeholder: Original placeholder string
            command_template: Full command template

        Returns:
            PlaceholderInfo instance

        Raises:
            PlaceholderParsingException: If validation fails
        """
        try:
            if attribute not in self._valid_attributes:
                raise PlaceholderParsingException(
                    f"Invalid attribute '{attribute}'. Valid attributes: {', '.join(self._valid_attributes)}",
                    raw_placeholder,
                    command_template,
                )

            # Validate format if provided
            if format_type and format_type not in self._valid_formats:
                raise PlaceholderParsingException(
                    f"Invalid format '{format_type}'. Valid formats: {', '.join(self._valid_formats)}",
                    raw_placeholder,
                    command_template,
                )

            # Create PlaceholderInfo (this will validate service name)
            return PlaceholderInfo(
                service=service,
                attribute=NetworkAttribute(attribute),
                format_type=(
                    NetworkFormat(format_type) if format_type else NetworkFormat.STRING
                ),
                secondary_name=secondary_name,
                raw_placeholder=raw_placeholder,
            )

        except ValueError as e:
            raise PlaceholderParsingException(
                str(e), raw_placeholder, command_template, str(e)
            )

    def has_placeholders(self, command_template: str) -> bool:
        """Check if command template contains any placeholders.

        A placeholder whose bracket holds no secondary endpoint name counts as
        one, so that a caller goes on to parse_placeholders, which refuses it.

        Args:
            command_template: Command template to check

        Returns:
            True if placeholders found, False otherwise
        """
        return bool(
            self.PLACEHOLDER_PATTERN.search(command_template)
            or self._NAMELESS_BRACKET_PATTERN.search(command_template)
        )
