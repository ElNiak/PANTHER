"""Aioquic QUIC plugin configuration schema."""

from typing import ClassVar, Optional, Tuple

from pydantic import Field

from panther.config.core.models.service import (
    ImplementationConfig,
    ProtocolConfig,
    ServiceConfig,
)


class AioquicConfig(ServiceConfig):
    """Aioquic QUIC implementation configuration.

    Aioquic is a pure-Python QUIC and HTTP/3 implementation built on
    asyncio. It provides a complete QUIC stack without native dependencies,
    making it highly portable and easy to debug. Aioquic supports HTTP/3,
    WebSockets over HTTP/3, server push, datagrams, and stream priority.

    Language: Python (asyncio) | Source: https://github.com/aiortc/aioquic
    Build time: ~2 min | Docker image: ~150MB

    Example YAML::

        services:
          client:
            implementation:
              name: aioquic
              type: iut
            protocol:
              name: quic
              version: rfc9000
              role: client
    """

    # The start command is rendered from the templates of the service's protocol
    RENDERS_PROTOCOL_TEMPLATES: ClassVar[bool] = True

    # The aioquic project's repository does not have the commits these version
    # files name, so no image can be built from it for them, and loading a
    # configuration refuses them
    UNBUILDABLE_VERSIONS: ClassVar[Tuple[str, ...]] = (
        "draft29",
        "draft27-vuln1",
        "draft27-vuln2",
    )

    # Override required fields with plugin-specific defaults
    implementation: ImplementationConfig = Field(
        default_factory=lambda: ImplementationConfig(name="aioquic", type="iut"),
        description="Implementation configuration",
    )
    protocol: ProtocolConfig = Field(
        default_factory=lambda: ProtocolConfig(name="quic", role="server"),
        description="Protocol configuration",
    )

    # Server-specific options
    server_root: str = Field(
        default="/var/www", description="Document root for serving files"
    )
    server_certificate: Optional[str] = Field(
        default="/opt/certs/cert.pem",
        description=(
            "Server certificate path (the default is where Docker Compose "
            "mounts the generated certificate; Localhost and Shadow mount it at "
            "/opt/<service>/certs and move this path in the command)"
        ),
    )
    server_private_key: Optional[str] = Field(
        default="/opt/certs/key.pem",
        description=(
            "Server private key path (the default is where Docker Compose "
            "mounts the generated key; Localhost and Shadow mount it at "
            "/opt/<service>/certs and move this path in the command)"
        ),
    )
    session_ticket_store: Optional[str] = Field(
        default=None, description="Session ticket store path"
    )

    # Client-specific options
    client_output_dir: str = Field(
        default="/app/logs/artifacts", description="Client output directory"
    )
    client_insecure: bool = Field(
        default=True, description="Skip certificate verification"
    )
    client_legacy_http: bool = Field(
        default=True,
        description=(
            "Pass --legacy-http to the client: the ALPN hq-interop, which the "
            "Ivy QUIC tester offers, in place of h3"
        ),
    )

    # Common options
    verbose: bool = Field(default=False, description="Enable verbose logging")
    secrets_log: Optional[str] = Field(
        default=None, description="Path to secrets log file"
    )

    # Python-specific paths
    python_path: str = Field(
        default="/opt/aioquic", description="Python path for aioquic"
    )
    examples_dir: str = Field(
        default="/opt/aioquic/examples", description="Examples directory"
    )

    # HTTP/3 specific options. The example programs PANTHER runs take no option
    # for them: --legacy-http alone decides between h3 and hq-interop.
    enable_http3: bool = Field(
        default=True,
        description=(
            "Not applied: --legacy-http in the run command decides. The client "
            "passes it unless client_legacy_http is false, and the server when "
            "its version config does"
        ),
    )
    enable_websockets: bool = Field(
        default=True,
        description="Not applied: aioquic's example programs have no such option",
    )
    enable_priority: bool = Field(
        default=True,
        description="Not applied: aioquic's example programs have no such option",
    )
    enable_push: bool = Field(
        default=True,
        description="Not applied: aioquic's example programs have no such option",
    )
    enable_datagram: bool = Field(
        default=True,
        description="Not applied: aioquic's example programs have no such option",
    )
