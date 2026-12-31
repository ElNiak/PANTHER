"""MiniP Protocol Manager.

This class manages the MiniP protocol configurations and its default
server and client ports.
"""

from panther.plugins.core.plugin_decorators import register_protocol
from panther.plugins.protocols.protocol_interface import IProtocolManager


@register_protocol(
    name="minip",
    description="MiniP Protocol Manager",
    version="0.1.0",
    author="PANTHER Team",
    license="MIT",
    tags=["transport", "secure", "multiplexed"],
    versions=["flaky", "fail", "functional", "random", "vulnerable"],
    default_version="functional",
)
class MiniPProtocol(IProtocolManager):
    """MiniP Protocol Manager.

    This class manages MiniP protocol configurations and provides the
    default server and client ports for MiniP implementations.
    """

    def __init__(self):
        """Initialize MiniP protocol manager."""
        # Skip parent init since we don't need the old YAML loading

    def validate_config(self):
        """Validate protocol configuration."""
        # Configuration is validated through the schema
        pass

    def load_config(self) -> dict:
        """Load protocol configuration."""
        # Return the default config from decorator
        return self.get_protocol_metadata().get("default_config", {})

    @classmethod
    def get_default_server_port(cls) -> int:
        """Get the default MiniP server port.

        Returns:
            int: Default MiniP server port (4443), the port the ping_pong
            version configs listen on.
        """
        return 4443

    @classmethod
    def get_default_client_port(cls) -> int:
        """Get the default MiniP client port.

        Returns:
            int: Ephemeral port (0), assigned by the OS.
        """
        return 0  # Ephemeral port

    @classmethod
    def get_transport(cls) -> str:
        """Get the transport MiniP runs over.

        Returns:
            str: ``"udp"``, the datagram sockets the MiniP implementations
            open, so a MiniP service's default port mapping ends in ``/udp``.
        """
        return "udp"
