"""LSQUIC QUIC plugin configuration schema."""

from typing import ClassVar, Optional

from pydantic import Field

from panther.config.core.models.service import (
    ImplementationConfig,
    ProtocolConfig,
    ServiceConfig,
)


class LsquicConfig(ServiceConfig):
    """LSQUIC QUIC implementation configuration.

    LSQUIC (LiteSpeed QUIC) is a high-performance C implementation of
    QUIC and HTTP/3 developed by LiteSpeed Technologies. It powers the
    LiteSpeed Web Server and is optimized for production workloads with
    fine-grained control over connection limits, packet sizes, and
    protocol timeouts.

    Language: C | Source: https://github.com/litespeedtech/lsquic
    Build time: ~8 min | Docker image: ~250MB

    Example YAML::

        services:
          server:
            implementation:
              name: lsquic
              type: iut
            protocol:
              name: quic
              version: rfc9000
              role: server
    """

    # The start command is rendered from the templates of the service's protocol
    RENDERS_PROTOCOL_TEMPLATES: ClassVar[bool] = True

    # Override required fields with plugin-specific defaults
    implementation: ImplementationConfig = Field(
        default_factory=lambda: ImplementationConfig(name="lsquic", type="iut"),
        description="Implementation configuration",
    )
    protocol: ProtocolConfig = Field(
        default_factory=lambda: ProtocolConfig(name="quic", role="server"),
        description="Protocol configuration",
    )

    # Server-specific options
    doc_root: str = Field(
        default="/var/www", description="Document root for serving files"
    )
    enable_push: bool = Field(
        default=True,
        description=(
            "Enable HTTP/3 server push: lsquic's support_push engine setting"
            " (-o support_push=1 or 0). Passed only when the configuration sets"
            " it; lsquic's own default is on"
        ),
    )

    # Client-specific options
    request_path: str = Field(default="/", description="Request path")
    method: str = Field(default="GET", description="HTTP method")

    # Environment paths
    library_path: str = Field(
        default="/opt/lsquic/lib", description="LSQUIC library path"
    )
    logs_dir: str = Field(default="/app/logs/artifacts", description="Logs directory")

    # Performance options
    max_packet_size: Optional[int] = Field(
        default=None,
        ge=0,
        le=65535,
        description=(
            "Largest UDP payload, in bytes, that lsquic tells its peer it will"
            " receive: its max_udp_payload_size_rx engine setting (-o name=value),"
            " from 0 to 65535. lsquic sends it to the peer in its transport"
            " parameters and does not enforce it on incoming packets; 0 sets no"
            " limit (lsquic.h). lsquic's programs read the value with atoi"
            " (test_common.c) into an unsigned short (lsquic.h), so a larger value"
            " would wrap: 65536 would become 0, no limit. RFC 9000 (section 18.2)"
            " makes a max_udp_payload_size below 1200 invalid, so the run command"
            " logs a warning for a value from 1 to 1199; the value still passes,"
            " so a test can send it. Not passed when unset"
        ),
    )
    initial_max_data: Optional[int] = Field(
        default=None,
        ge=0,
        le=2147483647,
        description=(
            "Initial connection flow-control limit, in bytes: lsquic's"
            " init_max_data engine setting (-o name=value), from 0 to 2147483647."
            " lsquic's programs read the value with atoi (test_common.c), whose"
            " behaviour is undefined above INT_MAX (2147483647). Not passed when"
            " unset"
        ),
    )
    initial_max_stream_data: Optional[int] = Field(
        default=None,
        ge=0,
        le=2147483647,
        description=(
            "Initial flow-control limit, in bytes, of every stream: sets lsquic's"
            " three engine settings init_max_stream_data_bidi_local,"
            " init_max_stream_data_bidi_remote and init_max_stream_data_uni"
            " (-o name=value), from 0 to 2147483647. lsquic's programs read each"
            " value with atoi (test_common.c), whose behaviour is undefined above"
            " INT_MAX (2147483647). Not passed when unset"
        ),
    )

    # QUIC protocol options
    handshake_timeout: Optional[int] = Field(
        default=None,
        ge=1,
        le=2147,
        description=(
            "Handshake timeout in seconds, from 1 to 2147, passed as lsquic's"
            " handshake_to engine setting in microseconds (-o handshake_to=seconds"
            " x 1000000). lsquic's programs read the microseconds with atoi"
            " (test_common.c), whose behaviour is undefined above INT_MAX"
            " (2147483647). lsquic limits a server's handshake timeout to about"
            " 16 seconds (lsquic_engine.c). Not passed when unset"
        ),
    )
    idle_timeout: Optional[int] = Field(
        default=None,
        ge=0,
        le=600,
        description=(
            "Idle timeout in seconds: lsquic's idle_timeout engine setting"
            " (-o name=value), from 0 to 600. lsquic's engine refuses a value"
            " above 600 seconds when it starts (lsquic_engine.c). Not passed when"
            " unset"
        ),
    )

    # Debugging options
    debug_level: Optional[int] = Field(
        default=None,
        ge=0,
        le=7,
        description=(
            "lsquic's log level for all modules, from 0 to 7 in syslog's order:"
            " passed as -L with the level's name (emerg, alert, crit, error, warn,"
            " notice, info, debug), in place of the version config's own -L. Not"
            " passed when unset"
        ),
    )
