"""Data models for network-aware command resolution.

This module provides Pydantic models for handling network parameter
resolution in the placeholder system.
"""

import re
from enum import Enum
from typing import Dict, List, Optional, Set

from pydantic import BaseModel, Field, PrivateAttr, field_validator


class NetworkAttribute(str, Enum):
    """Network attributes that can be resolved for services."""

    IP = "ip"
    HOSTNAME = "hostname"
    PORT = "port"
    SERVICE_NAME = "service_name"


class NetworkFormat(str, Enum):
    """Network format types for attribute resolution."""

    DECIMAL = "decimal"
    DOTTED = "dotted"
    HEX = "hex"
    HOSTNAME = "hostname"
    STRING = "string"
    INTEGER = "integer"


class PlaceholderInfo(BaseModel):
    """Information parsed from a network placeholder."""

    service: str = Field(..., description="Target service name")
    attribute: NetworkAttribute = Field(..., description="Network attribute to resolve")
    format_type: NetworkFormat = Field(
        default=NetworkFormat.STRING, description="Format for the resolved value"
    )
    secondary_name: Optional[str] = Field(
        default=None,
        description=(
            "Secondary endpoint name when the placeholder targets a "
            "non-primary endpoint. Populated by placeholder_parser when the "
            "grammar's [name] capture group is present. A secondary endpoint "
            "carries only an IP, so it is taken on the ip attribute only, and "
            "only a resolver whose capabilities set "
            "secondary_endpoint_resolution true resolves one."
        ),
    )
    raw_placeholder: str = Field(..., description="Original placeholder string")

    @field_validator("service")
    @classmethod
    def validate_service_name(cls, v: str) -> str:
        """Validate service name format."""
        if not v or not v.strip():
            raise ValueError("Service name cannot be empty")
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", v):
            raise ValueError(
                "Service name must start with letter and contain only "
                "letters, numbers, underscores, and hyphens"
            )
        return v


class NetworkServiceInfo(BaseModel):
    """Network information for a service."""

    service_name: str = Field(..., description="Name of the service")
    ip_address: Optional[str] = Field(None, description="IP address of the service")
    hostname: Optional[str] = Field(None, description="Hostname of the service")
    port: Optional[int] = Field(None, description="Port number of the service")
    protocol_role: Optional[str] = Field(
        None, description="Role in protocol (client/server/tester)"
    )
    additional_info: Dict[str, str] = Field(
        default_factory=dict, description="Additional service-specific information"
    )
    secondary_endpoints: Dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Optional name → IPv4 address mapping for additional endpoints "
            "assigned to this service. Materialized via the network "
            "environment's auxiliary network mechanism."
        ),
    )

    @field_validator("ip_address")
    @classmethod
    def validate_ip_address(cls, v: Optional[str]) -> Optional[str]:
        """Validate IP address format."""
        if v is None:
            return v

        # Basic IPv4 validation
        if not re.fullmatch(r"(\d{1,3}\.){3}\d{1,3}", v):
            raise ValueError(f"Invalid IPv4 address format: {v}")

        # Check each octet is 0-255
        octets = v.split(".")
        for octet in octets:
            if not (0 <= int(octet) <= 255):
                raise ValueError(f"Invalid IP address octet: {octet}")

        return v

    @field_validator("port")
    @classmethod
    def validate_port(cls, v: Optional[int]) -> Optional[int]:
        """Validate port number range."""
        if v is not None and not (1 <= v <= 65535):
            raise ValueError(f"Port must be between 1 and 65535, got: {v}")
        return v


class NetworkResolutionResult(BaseModel):
    """Result of network placeholder resolution."""

    original_placeholder: str = Field(..., description="Original placeholder")
    resolved_value: str = Field(..., description="Resolved value")
    resolution_method: str = Field(..., description="Method used for resolution")
    environment_type: str = Field(..., description="Network environment type")

    def to_substitution_pair(self) -> tuple[str, str]:
        """Return tuple for string substitution."""
        return (self.original_placeholder, self.resolved_value)


class NetworkResolutionContext(BaseModel):
    """Context for network resolution operations.

    A service is a default when a resolver adds it with add_default_service
    for a placeholder naming a service the context does not declare, and it
    stays one until add_service declares it again. Every other entry is
    declared, whether it was added with add_service, passed in
    available_services or written into that dict directly; a direct write
    over a default's name leaves it a default. The context records the names
    of its defaults privately: the record follows the context through
    copy.deepcopy, model_copy and pickling, whichever resolver reads it, but
    not through model_dump, and two contexts compare equal only when their
    records do too.

    A shallow copy (copy.copy, or model_copy without deep) shares the record
    with its original, as it shares its available_services dict, so a default
    either one adds is a default in both. A shallow copy whose
    available_services is then replaced, by model_copy(update=...) or by
    assignment, still shares the record, so each acts on the other by name: a
    default made in either one makes a service the other declares under that
    name a default there too, and add_service in either one makes a default
    the other holds under that name count as declared there, so its WARNINGs
    list that default. A deep copy (copy.deepcopy, or model_copy(deep=True))
    has a record of its own, but the record starts with the original's
    default names: given new available_services, it still counts each of
    those names as a default, a service the new dict supplies under one
    included. For a context with a different set of services, build a new
    context, or declare each of its services with add_service.
    """

    environment_type: str = Field(..., description="Type of network environment")
    available_services: Dict[str, NetworkServiceInfo] = Field(
        default_factory=dict, description="Available services for resolution"
    )
    _default_service_names: Set[str] = PrivateAttr(default_factory=set)

    def get_service_info(self, service_name: str) -> Optional[NetworkServiceInfo]:
        """Get service information by name."""
        return self.available_services.get(service_name)

    def add_service(self, service_info: NetworkServiceInfo) -> None:
        """Add a declared service, replacing any service of the same name.

        Args:
            service_info: The service to declare; a default of the same name
                becomes declared.
        """
        self.available_services[service_info.service_name] = service_info
        self._default_service_names.discard(service_info.service_name)

    def add_default_service(self, service_info: NetworkServiceInfo) -> None:
        """Add a service created by default, which is not a declared service.

        It replaces any service of the same name, a declared one included,
        which then counts as a default until add_service declares it again.
        The resolvers call it only for a name the context does not hold.

        Args:
            service_info: The default service info a resolver created for a
                placeholder naming a service the context does not declare.
        """
        self.available_services[service_info.service_name] = service_info
        self._default_service_names.add(service_info.service_name)

    def list_service_names(self) -> List[str]:
        """List all available service names."""
        return list(self.available_services.keys())

    def list_declared_service_names(self) -> List[str]:
        """List the available service names that are not defaults.

        Returns:
            The names list_service_names gives, in its order, less the names
            added with add_default_service and not declared since.
        """
        return [
            name
            for name in self.list_service_names()
            if name not in self._default_service_names
        ]
