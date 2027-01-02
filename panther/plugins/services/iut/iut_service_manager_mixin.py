"""Shared role and initialization helpers for IUT service managers."""

from typing import Any

from panther.plugins.services.iut.implementation_interface import IImplementationManager
from panther.plugins.services.plugin_directory_mixin import PluginDirectoryMixin
from panther.plugins.services.service_manager_mixin import ServiceManagerMixin


class IUTServiceManagerMixin(
    PluginDirectoryMixin, ServiceManagerMixin, IImplementationManager
):
    """Specialized mixin for IUT (Implementation Under Test) service managers.

    Provides IUT-specific patterns and utilities including role management
    (client/server semantics), protocol version tracking, and a permissive
    template renderer setup that does not require a protocol to be specified.

    Plugin directory detection, Docker image naming, and Docker attribute
    setup are inherited from PluginDirectoryMixin.

    MRO: IUTServiceManagerMixin -> PluginDirectoryMixin -> ServiceManagerMixin
    -> IImplementationManager -> IServiceManager -> IPlugin -> LoggerMixin
    -> FeatureLoggerMixin -> ABC -> CommandEventMixin -> object
    """

    def __init__(self, *args: Any, **kwargs: Any):
        """Keep the configured role and start the protocol version at None.

        ``IServiceManager.__init__``, reached through ``super().__init__``,
        sets the role from the configuration's ``protocol.role``, and this
        method keeps it: a manager that never calls
        ``standard_iut_initialization`` reads the role its configuration sets,
        as one that calls it does. ``IServiceManager.__init__`` never sets the
        protocol version (it stores the configured version as
        ``service_version``), so this method starts it at None.
        ``setup_iut_specific_attributes``, which
        ``standard_iut_initialization`` calls, sets the role again and sets the
        protocol version for the first time. A manager that never calls it
        keeps the version None, so ``protocol_version`` reads "default"
        whatever the configuration says.

        Args:
            *args: Positional arguments for the next class in the MRO.
            **kwargs: Keyword arguments for the next class in the MRO.
        """
        super().__init__(*args, **kwargs)

        self._protocol_version = None

    def setup_iut_specific_attributes(
        self, protocol: Any, service_config_to_test: Any
    ) -> None:
        """Set up IUT-specific attributes.

        Args:
            protocol: Protocol configuration
            service_config_to_test: Service configuration
        """
        # Set role from protocol configuration
        if hasattr(service_config_to_test, "protocol") and hasattr(
            service_config_to_test.protocol, "role"
        ):
            self._role = service_config_to_test.protocol.role
        elif hasattr(protocol, "role"):
            self._role = protocol.role
        else:
            self._role = "client"  # Default role

        # Set protocol version
        if hasattr(service_config_to_test, "protocol") and hasattr(
            service_config_to_test.protocol, "version"
        ):
            self._protocol_version = service_config_to_test.protocol.version
        elif hasattr(protocol, "version"):
            self._protocol_version = protocol.version
        else:
            self._protocol_version = "default"

    @property
    def role(self) -> str:
        """Get the service role as a lowercase str.

        The configured role may be a ``ProtocolRole`` member or a str; either
        reads as its lowercase value ("client", "server" or "peer").

        Returns:
            str: The lowercase role, or "client" when no role is configured.
        """
        role = getattr(self, "_role", None)
        if not role:
            return "client"
        return str(getattr(role, "value", role)).lower()

    @role.setter
    def role(self, value) -> None:
        """Set the service role."""
        self._role = value

    @property
    def protocol_version(self) -> str:
        """Get the protocol version."""
        return self._protocol_version or "default"

    def is_client(self) -> bool:
        """Check if this service is a client."""
        return self.role == "client"

    def is_server(self) -> bool:
        """Check if this service is a server."""
        return self.role == "server"

    def standard_iut_initialization(
        self,
        service_config_to_test: Any = None,
        service_type: str = None,
        protocol: Any = None,
        implementation_name: str = None,
        event_manager: Any = None,
        plugin_dir: Any = None,
    ) -> None:
        """Template method for standard IUT service initialization.

        This method encapsulates the initialization pattern of the IUT
        managers that call it (picoquic, frr_bgp and ping_pong; lsquic, mvfst,
        picoquic_shadow, quant and quic_go carry this mixin without calling it,
        so they keep the configured role but no protocol version):
        1. Call standardized_initialization from ServiceManagerMixin
        2. Set up IUT-specific attributes
        3. Initialize template renderer
        4. Set up Docker attributes

        Services can override the hook methods to customize specific steps.

        Args:
            service_config_to_test: Service configuration (defaults to self.service_config_to_test)
            service_type: Service type (defaults to self.service_type)
            protocol: Protocol config (defaults to self.service_protocol)
            implementation_name: Implementation name (defaults to self.implementation_name)
            event_manager: Event manager (defaults to self.event_manager)
            plugin_dir: Plugin directory path (required for template setup)
        """
        # Use provided parameters or fall back to instance attributes
        service_config_to_test = service_config_to_test or getattr(
            self, "service_config_to_test", None
        )
        service_type = service_type or getattr(self, "service_type", None)
        protocol = protocol or getattr(self, "service_protocol", None)
        implementation_name = implementation_name or getattr(
            self, "implementation_name", None
        )
        event_manager = event_manager or getattr(self, "event_manager", None)

        # Store plugin_dir for hook methods
        self._plugin_dir = plugin_dir

        # Step 1: Standardized initialization from ServiceManagerMixin
        self.standardized_initialization(
            service_config_to_test,
            service_type,
            protocol,
            implementation_name,
            event_manager,
        )

        # Step 2: Set up IUT-specific attributes
        self.setup_iut_specific_attributes(protocol, service_config_to_test)

        # Step 3: Initialize template renderer (hook method for customization)
        self._setup_template_renderer()

        # Step 4: Set up Docker attributes (hook method for customization)
        self._setup_docker_attributes()

    def _setup_template_renderer(self) -> None:
        """Hook method: Set up the template renderer.

        Override this method to customize template renderer setup.
        Default implementation creates a ServiceTemplateRenderer with plugin directory.
        """
        from panther.core.template.template_renderer import ServiceTemplateRenderer

        plugin_dir = self._plugin_dir or self._get_plugin_dir()
        self.template_renderer = ServiceTemplateRenderer(plugin_dir)
