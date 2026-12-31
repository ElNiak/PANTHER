"""Base Network Resolver for PANTHER Network Environments.

This module provides the common network resolution functionality shared across all network
environment types (Docker Compose, Localhost, Shadow NS), eliminating 95% code duplication.

Key Features:
- Common placeholder parsing and resolution workflow
- Standardized exception handling with environment-specific context
- Abstract interface for environment-specific resolution strategies
- Shared imports and logging infrastructure
- Consistent network resolution result formatting
"""

import logging
from abc import ABC, abstractmethod
from typing import List, Optional

from panther.config.core.models.network_resolution import (
    NetworkAttribute,
    NetworkFormat,
    NetworkResolutionContext,
    NetworkResolutionResult,
    NetworkServiceInfo,
    PlaceholderInfo,
)
from panther.core.exceptions import (
    EnvironmentResolutionException,
    PlaceholderValidationException,
)
from panther.plugins.environments.network_environment.network_resolution_interface import (
    INetworkResolver,
)
from panther.plugins.environments.network_environment.placeholder_parser import (
    PlaceholderParser,
)


class BaseNetworkResolver(INetworkResolver, ABC):
    """Base class for network resolution providing common functionality.

    This class eliminates duplication across DockerComposeNetworkResolver,
    LocalhostNetworkResolver, and ShadowNetworkResolver by providing:

    1. Common placeholder parsing workflow (95% identical code)
    2. Standardized exception handling with environment context
    3. Shared initialization patterns (logger, parser setup)
    4. Abstract interface for environment-specific resolution strategies
    5. Consistent result formatting and validation

    Subclasses only need to implement environment-specific methods:
    - _get_environment_name(): Environment identifier for exceptions
    - _generate_resolved_value(): Environment-specific value generation
    - _get_resolution_method(): Environment-specific resolution strategy name
    - _create_default_service_info(): Environment-specific default service info

    They also provide supports_runtime_resolution() and
    get_resolution_capabilities(), which validate_resolution_support() reads;
    _resolve_single_placeholder() reads the capabilities too, for a
    placeholder naming a secondary endpoint.

    The _resolve_single_placeholder() method is now a concrete template method
    that orchestrates the common 4-step resolution pattern. Override it only if
    the entire resolution pattern differs from the standard flow.
    """

    def __init__(self):
        """Initialize base network resolver with common components.

        Sets up logging and placeholder parser that all environments need.
        Subclasses can extend this to add environment-specific initialization.
        """
        self.logger = logging.getLogger(self.__class__.__name__)
        self.parser = PlaceholderParser()

        # Allow subclasses to add environment-specific initialization
        self._initialize_environment_specific()

    def resolve_network_placeholders(
        self, command_template: str, context: NetworkResolutionContext
    ) -> List[NetworkResolutionResult]:
        """Resolve network placeholders in command template.

        Common implementation across all network resolver types with 95% identical code.
        The only difference is the environment name in exception handling.

        Every placeholder is checked against this resolver's capabilities
        (validate_resolution_support) before any is resolved, so a template
        holding one this resolver cannot resolve resolves nothing.

        Args:
            command_template: Command template with placeholders like {{host client decimal}}
            context: Network resolution context with service information

        Returns:
            List of resolution results for each placeholder found

        Raises:
            PlaceholderValidationException: If this resolver cannot resolve a
                placeholder; the exception names that placeholder.
            EnvironmentResolutionException: If placeholder resolution fails
        """
        results = []

        try:
            # Parse all placeholders from template (common logic)
            placeholders = self.parser.parse_placeholders(command_template)

            self.logger.debug(
                f"Found {len(placeholders)} placeholders in template for {self._get_environment_name()}"
            )

            # Refuse a placeholder this resolver cannot resolve, before resolving any
            for placeholder in placeholders:
                errors = self.validate_resolution_support([placeholder])
                if errors:
                    # Only an IP placeholder has a format to expect, no
                    # format resolves a secondary endpoint this resolver
                    # cannot resolve, and none resolves an IP without runtime
                    # or static IP resolution
                    capabilities = self.get_resolution_capabilities()
                    expected_format = ""
                    if (
                        placeholder.attribute == NetworkAttribute.IP
                        and (
                            placeholder.secondary_name is None
                            or capabilities.get("secondary_endpoint_resolution", False)
                        )
                        and (
                            self.supports_runtime_resolution()
                            or capabilities.get("static_ip_resolution", False)
                        )
                    ):
                        expected_format = ", ".join(
                            fmt.value
                            for fmt in NetworkFormat
                            if capabilities.get(f"{fmt.value}_ip_format", False)
                        )
                    raise PlaceholderValidationException(
                        "; ".join(errors),
                        placeholder.raw_placeholder,
                        "resolution_support",
                        expected_format,
                    )

            # Resolve each placeholder using environment-specific logic
            for placeholder in placeholders:
                result = self._resolve_single_placeholder(placeholder, context)
                results.append(result)

                self.logger.debug(
                    f"Resolved {placeholder.raw_placeholder} -> {result.resolved_value}"
                )

        except PlaceholderValidationException:
            raise
        except Exception as e:
            # Standardized exception handling with environment context
            raise EnvironmentResolutionException(
                f"Failed to resolve placeholders in template: {str(e)}",
                self._get_environment_name(),
                "resolve_network_placeholders",
                str(e),
            )

        return results

    def validate_resolution_support(
        self, placeholders: List[PlaceholderInfo]
    ) -> List[str]:
        """Say why this resolver cannot resolve each placeholder it refuses.

        An IP placeholder needs runtime resolution or static IP assignment,
        and a true ``<format>_ip_format`` key in get_resolution_capabilities();
        any other attribute needs a true ``<attribute>_resolution`` key. A
        missing key means unsupported.

        A placeholder naming a secondary endpoint (``@{service:ip[name]}``)
        needs a true ``secondary_endpoint_resolution`` key, whatever its
        attribute. A secondary endpoint carries only an IP, so a resolver
        with that key still takes one only on ip: any other attribute naming
        one is refused. Each refused placeholder gets one message.

        Args:
            placeholders: Placeholders to check

        Returns:
            One message per refused placeholder; empty when all are supported
        """
        errors = super().validate_resolution_support(placeholders)
        capabilities = self.get_resolution_capabilities()
        environment = self._get_environment_name()

        for placeholder in placeholders:
            raw = placeholder.raw_placeholder
            if placeholder.secondary_name is not None:
                refusal = self._secondary_endpoint_refusal(placeholder)
                if refusal is not None:
                    errors.append(refusal)
                    continue
                if placeholder.attribute != NetworkAttribute.IP:
                    errors.append(
                        f"{environment} takes a secondary endpoint only on ip, "
                        f"not {placeholder.attribute.value}, for {raw}"
                    )
                    continue
            if placeholder.attribute == NetworkAttribute.IP:
                ip_format = placeholder.format_type.value
                if not (
                    self.supports_runtime_resolution()
                    or capabilities.get("static_ip_resolution", False)
                ):
                    errors.append(f"{environment} cannot resolve an IP for {raw}")
                elif not capabilities.get(f"{ip_format}_ip_format", False):
                    errors.append(
                        f"{environment} cannot resolve the {ip_format} IP format "
                        f"for {raw}"
                    )
            elif not capabilities.get(
                f"{placeholder.attribute.value}_resolution", False
            ):
                errors.append(
                    f"{environment} cannot resolve {placeholder.attribute.value} "
                    f"for {raw}"
                )

        return errors

    def _secondary_endpoint_refusal(
        self, placeholder: PlaceholderInfo
    ) -> Optional[str]:
        """Say why this resolver cannot resolve a placeholder's secondary endpoint.

        Args:
            placeholder: Placeholder to check

        Returns:
            The message when the placeholder names a secondary endpoint and
            get_resolution_capabilities() has no true
            ``secondary_endpoint_resolution`` key; None otherwise
        """
        if placeholder.secondary_name is None:
            return None
        if self.get_resolution_capabilities().get(
            "secondary_endpoint_resolution", False
        ):
            return None
        return (
            f"{self._get_environment_name()} cannot resolve a secondary endpoint "
            f"for {placeholder.raw_placeholder}"
        )

    def _create_resolution_result(
        self,
        placeholder: PlaceholderInfo,
        resolved_value: str,
    ) -> NetworkResolutionResult:
        """Create standardized resolution result.

        Common result creation logic with environment-specific method and type.

        Args:
            placeholder: Original placeholder information
            resolved_value: Environment-specific resolved value

        Returns:
            Standardized network resolution result
        """
        return NetworkResolutionResult(
            original_placeholder=placeholder.raw_placeholder,
            resolved_value=resolved_value,
            resolution_method=self._get_resolution_method(),
            environment_type=self._get_environment_name(),
        )

    def _ensure_service_info(
        self, placeholder: PlaceholderInfo, context: NetworkResolutionContext
    ) -> NetworkServiceInfo:
        """Ensure service info exists in context, creating if necessary.

        Common service info handling with environment-specific defaults. When
        the context declares services and none is the placeholder's, a WARNING
        names the declared services, since the name may be mistyped; the
        default service info is created all the same. The context records a
        service info this method created by default as a default, not a
        declared service, so it never makes an empty context look populated
        and no later WARNING lists it: whichever resolver reads the context,
        and after the context is copied with copy.deepcopy, model_copy or a
        pickle round trip, as long as no shallow copy is given other
        services; NetworkResolutionContext says what such a copy shares with
        its original. A service info added with the context's add_service
        is declared, and so is an entry a resolver's public get_service_info
        adds.

        Args:
            placeholder: Placeholder containing service reference
            context: Resolution context to check/update

        Returns:
            Service info for the placeholder's service
        """
        service_info = context.get_service_info(placeholder.service)
        if not service_info:
            known_services = context.list_declared_service_names()
            if known_services:
                self.logger.warning(
                    "Placeholder %s names service '%s', which is not among the "
                    "known services %s; using %s default service info for it",
                    placeholder.raw_placeholder,
                    placeholder.service,
                    known_services,
                    self._get_environment_name(),
                )

            # Create environment-specific default service info
            service_info = self._create_default_service_info(placeholder)
            context.add_default_service(service_info)

            self.logger.debug(
                f"Created default service info for {placeholder.service} in {self._get_environment_name()}"
            )

        return service_info

    def _validate_placeholder(self, placeholder: PlaceholderInfo):
        """Validate placeholder format and requirements.

        Common validation logic that can be extended by subclasses.

        Args:
            placeholder: Placeholder to validate

        Raises:
            EnvironmentResolutionException: If placeholder is invalid
        """
        if not placeholder.service:
            raise EnvironmentResolutionException(
                f"Placeholder missing service name: {placeholder.raw_placeholder}",
                self._get_environment_name(),
                "validate_placeholder",
                "Missing service name",
            )

        if not placeholder.attribute:
            raise EnvironmentResolutionException(
                f"Placeholder missing attribute: {placeholder.raw_placeholder}",
                self._get_environment_name(),
                "validate_placeholder",
                "Missing attribute",
            )

    # Template method for the standard resolution pattern

    def _resolve_single_placeholder(
        self, placeholder: PlaceholderInfo, context: NetworkResolutionContext
    ) -> NetworkResolutionResult:
        """Resolve a single placeholder using the standard 4-step pattern.

        This template method calls environment-specific hooks:
        1. _validate_placeholder() - Validate format (common, overridable)
        2. _ensure_service_info() - Get/create service info (common, overridable)
        3. _generate_resolved_value() - Generate value (abstract, environment-specific)
        4. _create_resolution_result() - Create result (common)

        Subclasses should override _generate_resolved_value() for custom resolution.
        Override this method only if the entire resolution pattern differs.

        Between steps 1 and 2 it refuses a placeholder naming a secondary
        endpoint when get_resolution_capabilities() has no true
        ``secondary_endpoint_resolution`` key, so a caller that skipped
        validate_resolution_support() does not get the primary address for it.
        It repeats no other check of validate_resolution_support().

        Args:
            placeholder: Placeholder to resolve
            context: Network resolution context with service information

        Returns:
            Resolution result for the placeholder

        Raises:
            PlaceholderValidationException: If the placeholder names a secondary
                endpoint and this resolver resolves none
            EnvironmentResolutionException: If the placeholder has no service
                name or no attribute
        """
        self._validate_placeholder(placeholder)
        refusal = self._secondary_endpoint_refusal(placeholder)
        if refusal is not None:
            # No format resolves it, so the expected format is empty
            raise PlaceholderValidationException(
                refusal, placeholder.raw_placeholder, "resolution_support", ""
            )
        service_info = self._ensure_service_info(placeholder, context)
        resolved_value = self._generate_resolved_value(placeholder, service_info)
        return self._create_resolution_result(placeholder, resolved_value)

    # Abstract methods that subclasses must implement

    @abstractmethod
    def _get_environment_name(self) -> str:
        """Get environment name for exception handling and logging.

        Examples:
        - "docker_compose"
        - "localhost_single_container"
        - "shadow_ns"

        Returns:
            Environment identifier string
        """
        pass

    @abstractmethod
    def _generate_resolved_value(
        self, placeholder: PlaceholderInfo, service_info: NetworkServiceInfo
    ) -> str:
        """Generate environment-specific resolved value.

        This contains the core environment differences:
        - Docker Compose: Returns "$(resolve_hostname service decimal)"
        - Localhost: Returns "127.0.0.1" or calculated port
        - Shadow NS: Returns "11.0.0.1" or "11.0.0.2" or "4433"

        Args:
            placeholder: Placeholder information
            service_info: Service information for resolution

        Returns:
            Environment-specific resolved value
        """
        pass

    @abstractmethod
    def _get_resolution_method(self) -> str:
        """Get environment-specific resolution method name.

        Examples:
        - "docker_compose_runtime"
        - "localhost_calculated"
        - "shadow_static"

        Returns:
            Resolution method identifier
        """
        pass

    @abstractmethod
    def _create_default_service_info(
        self, placeholder: PlaceholderInfo
    ) -> NetworkServiceInfo:
        """Create environment-specific default service info.

        Different environments have different default assumptions:
        - Docker Compose: service name = hostname
        - Localhost: localhost IP with calculated ports
        - Shadow NS: server/client IP assignment based on role

        Args:
            placeholder: Placeholder requiring service info

        Returns:
            Environment-specific default service info
        """
        pass

    # Optional hook methods with default implementations

    def _initialize_environment_specific(self):
        """Optional environment-specific initialization (hook for subclasses)."""
        pass
