"""Base class for all QUIC service implementations."""

import logging
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from panther.core.utils.string_representation_mixin import StringRepresentationMixin
from panther.plugins.services.base.rust_quic_host_checks import is_target_host
from panther.plugins.services.iut.implementation_interface import IImplementationManager

if TYPE_CHECKING:
    from panther.config.core.models import GlobalConfig
    from panther.core.test_cases.test_interface_impl import ITestCase

# The client's network.destination that the version files held while nothing read
# it, and a configuration may hold a copy of. Under Shadow it is also the server's
# address, and stays ignored: there the server's host name is the dotted one.
_FORMER_DESTINATION = "11.0.0.1"


class BaseQUICServiceManager(IImplementationManager, StringRepresentationMixin, ABC):
    """Common functionality for QUIC protocol implementations.

    Reduces code duplication across different service managers.
    """

    def __init__(
        self,
        service_config_to_test: Any,
        service_type: Any,  # Can be string or ImplementationType enum
        protocol: Any,
        implementation_name: str,
        event_manager: Any = None,
        emitter_registry: Any = None,
        global_config: Optional["GlobalConfig"] = None,
        test_case: Optional[
            "ITestCase"
        ] = None,  # Reference to parent test case for execution environment access
        **kwargs: Any,
    ):
        """Initialize the base QUIC service manager.

        Args:
            service_config_to_test: Service configuration
            service_type: Type of service (IUT/tester) - string or ImplementationType enum
            protocol: Protocol configuration
            implementation_name: Name of the implementation
            event_manager: Event manager instance
            emitter_registry: Emitter registry (optional)
            global_config: Global configuration
            test_case: Reference to parent test case for execution environment access
            **kwargs: Additional configuration
        """
        # Convert string service_type to ImplementationType enum if needed
        from panther.config.core.models.service import ImplementationType

        if isinstance(service_type, str):
            # Map string to enum
            if service_type.lower() in ["iut"]:
                service_type = ImplementationType.IUT
            elif service_type.lower() in ["testers", "tester"]:
                service_type = ImplementationType.TESTERS
            else:
                # Try to create enum from string value
                try:
                    service_type = ImplementationType(service_type.lower())
                except ValueError:
                    raise ValueError(
                        f"Invalid service type: {service_type}. Must be 'iut' or 'testers'"
                    )

        super().__init__(
            service_config_to_test,
            service_type,
            protocol,
            implementation_name,
            event_manager,
            emitter_registry=emitter_registry,
            global_config=global_config,
            test_case=test_case,
            **kwargs,
        )
        self.protocol_name = "quic"
        self.implementation_name = self._get_implementation_name()

        # Handle logger property conflict by using a different attribute name
        # DON'T set self.logger - use _quic_logger instead to avoid conflicts
        self._quic_logger = logging.getLogger(f"{__name__}.{self.implementation_name}")

    @abstractmethod
    def _get_implementation_name(self) -> str:
        """Return the implementation name (e.g., 'picoquic', 'aioquic')."""
        pass

    @abstractmethod
    def _get_binary_name(self) -> str:
        """Return the binary name for this implementation.

        ``_get_binary_path`` joins it to the manager's working_dir when one
        is set.
        """
        pass

    def _get_binary_path(self) -> str:
        """Return the binary name, joined to working_dir when one is set.

        This method can be overridden by implementations that need custom paths.
        By default, it joins the binary name to the working directory when one
        is set. A manager without a ``generate_run_command`` of its own gets
        ServiceManagerMixin's placeholder run command when ServiceManagerMixin
        comes before IServiceManager in its MRO, as it does under the IUT or
        tester mixins, and that run starts this path with no arguments; a
        manager that renders its own run command names its binary there. The
        placeholder puts the result in command_binary as it is, so a method
        overriding this one returns a str: unless the service sets a
        command_override that is text with something in it, which replaces the
        run command's binary and arguments, any other type fails validation.

        Returns:
            The binary name, or working_dir joined to it when one is set.
        """
        binary_name = self._get_binary_name()

        # Check if the implementation has a working_dir attribute
        if hasattr(self, "working_dir") and self.working_dir:
            import os

            return os.path.join(self.working_dir, binary_name)

        # Fallback to just the binary name if no working directory
        return binary_name

    @abstractmethod
    def _get_server_specific_args(self, **kwargs) -> List[str]:
        """Get implementation-specific server arguments.

        The base builds no run command: a manager's own
        ``generate_run_command`` may call this hook for the server role's
        options. A manager whose run command does not call it gets nothing
        from it, and ServiceManagerMixin's placeholder run command does not
        call it.

        Args:
            **kwargs: Configuration parameters

        Returns:
            List of server-specific command arguments
        """
        pass

    @abstractmethod
    def _get_client_specific_args(self, **kwargs) -> List[str]:
        """Get implementation-specific client arguments.

        The base builds no run command: a manager's own
        ``generate_run_command`` may call this hook for the client role's
        options. A manager whose run command does not call it gets nothing
        from it, and ServiceManagerMixin's placeholder run command does not
        call it.

        Args:
            **kwargs: Configuration parameters

        Returns:
            List of client-specific command arguments
        """
        pass

    def _extract_common_params(self, **kwargs) -> Dict[str, Any]:
        """Extract common parameters used by all implementations.

        Args:
            **kwargs: Raw parameters

        Returns:
            Dictionary of normalized common parameters
        """
        return {
            "host": kwargs.get("host", "localhost"),
            "port": kwargs.get("port", 4443),
            "cert_dir": kwargs.get("cert_dir", "/opt/certs"),
            "key_file": kwargs.get("key_file", "/opt/certs/key.pem"),
            "cert_file": kwargs.get("cert_file", "/opt/certs/cert.pem"),
            "version": kwargs.get("version", "rfc9000"),
            "log_level": kwargs.get("log_level", "info"),
            "log_file": kwargs.get("log_file"),
            "output_dir": kwargs.get("output_dir", "/logs"),
        }

    def _client_destination(self, written: Any) -> Optional[str]:
        """Return the host a client connects to in the place of its target.

        ``protocol.target`` still names the service the client waits for.

        Args:
            written: The destination of the version config's client block.

        Returns:
            The host, an IPv6 address without brackets. None, and
            ``protocol.target`` then applies, when the destination is None or
            blank, or, after a warning, when it is ``11.0.0.1``, which the
            version files held while nothing read it. A host that is not the
            target is named with it in a warning.

        Raises:
            ValueError: When the destination is not a host name, an IPv4
                address or an IPv6 address without a zone id, or starts with
                ``-``.
        """
        if written is None or (isinstance(written, str) and not written.strip()):
            return None
        target = self.service_config_to_test.protocol.target
        if written == _FORMER_DESTINATION:
            self.logger.warning(
                "%s: the version config's client network.destination %r is ignored: "
                "it is a value the version files held while nothing read it; the "
                "client connects to protocol.target %r",
                self.service_name,
                written,
                target,
            )
            return None
        if not is_target_host(written) or written.startswith("-"):
            raise ValueError(
                f"{self.service_name}: the version config's client "
                f"network.destination {written!r} is not a host name, an IPv4 "
                "address or an IPv6 address without a zone id"
            )
        if target and written != target:
            self.logger.warning(
                "%s: the client connects to the version config's "
                "network.destination %r, not to protocol.target %r, the service "
                "it still waits for",
                self.service_name,
                written,
                target,
            )
        return written.strip("[]")

    def get_supported_features(self) -> Dict[str, bool]:
        """Get supported features for this implementation.

        Returns:
            Dictionary of feature support flags
        """
        # Default features - implementations can override
        return {
            "client": True,
            "server": True,
            "0rtt": True,
            "migration": True,
            "multipath": False,
            "qlog": True,
        }
