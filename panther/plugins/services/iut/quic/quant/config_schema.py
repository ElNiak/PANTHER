"""Quant QUIC plugin configuration schema."""

from typing import ClassVar, Optional

from pydantic import Field

from panther.config.core.models.service import (
    ImplementationConfig,
    ProtocolConfig,
    ServiceConfig,
    VersionBase,
)


class QuantVersion(VersionBase):
    """Version information for Quant."""

    client: Optional[dict] = Field(
        default_factory=dict, description="Client configuration"
    )
    server: Optional[dict] = Field(
        default_factory=dict, description="Server configuration"
    )


class QuantConfig(ServiceConfig):
    """Quant QUIC implementation configuration.

    Quant is a minimal, embeddable C implementation of QUIC developed by
    NTAP (NetApp Advanced Technology Group).

    Language: C | Source: https://github.com/larseggert/quant
    Build time: ~5 min | Docker image: ~150MB

    Example YAML::

        services:
          client:
            implementation:
              name: quant
              type: iut
            protocol:
              name: quic
              version: rfc9000
              role: client
    """

    # The start command is rendered from the templates of the service's protocol
    RENDERS_PROTOCOL_TEMPLATES: ClassVar[bool] = True

    VERSION_CLASS: ClassVar[Optional[type]] = QuantVersion

    implementation: ImplementationConfig = Field(
        default_factory=lambda: ImplementationConfig(name="quant", type="iut"),
        description="Implementation configuration",
    )
    protocol: ProtocolConfig = Field(
        default_factory=lambda: ProtocolConfig(name="quic", role="server"),
        description="Protocol configuration",
    )
    version: QuantVersion = Field(
        default_factory=lambda: QuantConfig.load_version(),
        description="Version configuration",
    )

    # Server-specific options
    server_root: Optional[str] = Field(
        default=None,
        description=(
            "Directory quant's server serves, passed as -d; it must be an"
            " absolute path. /var/www when unset, empty or whitespace-only"
        ),
    )

    # Client-specific options
    request_path: Optional[str] = Field(
        default=None,
        description=(
            "Path the client requests on the server, with a leading slash added"
            " when it has none. /index.html when unset or empty"
        ),
    )
