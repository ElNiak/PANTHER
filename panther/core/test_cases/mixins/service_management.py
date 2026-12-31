"""Service management functionality for test cases."""

from pathlib import Path
from typing import Any, Dict

from panther.config.core.models.service import ImplementationType
from panther.core.exceptions.experiment_exceptions import PluginValidationError
from panther.plugins.core.plugin_catalog import (
    explain_service_plugin_mismatch,
    service_types_named,
)
from panther.plugins.services.services_interface import IServiceManager


class ServiceManagementMixin:
    """Mixin providing service management capabilities for test cases."""

    def setup_services(self) -> None:
        """Set up the test's tester and IUT services in its execution order.

        The order is ``TestConfig.get_execution_order()``: each client is set
        up after the service it targets. A service of another implementation
        type is skipped.

        Raises:
            PluginValidationError: When a service's manager cannot be created;
                the message names the service, so the test fails here, before
                any image is built.
        """
        self.logger.info("Setting up services")

        try:
            # Get service emitter from registry
            service_emitter = None
            if self.emitter_registry:
                service_emitter = self.emitter_registry.service_emitter

            service_names = list(self.services.keys())

            service_metadata = self.generate_service_metadata()

            service_emitter.emit_service_setup_started(
                test_case=self.test_name,
                service_count=len(self.services),
                service_names=service_names,
                service_metadata=service_metadata,
            )

            for service_name in self.test_config.get_execution_order():
                self._set_up_service(service_name, self.services[service_name])

            # Service setup completed

            self.logger.info(
                f"Successfully set up {len(self.service_managers)} services"
            )

        except Exception as e:
            self.logger.error(f"Failed to setup services: {e}")
            # Service setup failed
            raise

    def generate_service_metadata(self):
        """Generate metadata for all configured services."""
        service_metadata = []
        # Build metadata from service configurations
        for service_name, service_config in self.services.items():
            # Handle both enum and string types for implementation.type
            service_type = "unknown"
            if hasattr(service_config.implementation, "type"):
                impl_type = service_config.implementation.type
                if hasattr(impl_type, "value"):
                    # Enum type (old system)
                    service_type = impl_type.value
                else:
                    # String type (new system)
                    service_type = str(impl_type).lower()

            # Handle both enum and string types for protocol.role
            protocol_role = "unknown"
            if hasattr(service_config, "protocol") and hasattr(
                service_config.protocol, "role"
            ):
                role = service_config.protocol.role
                if hasattr(role, "value"):
                    # Enum type (old system)
                    protocol_role = role.value
                else:
                    # String type (new system)
                    protocol_role = str(role).lower()

            metadata = {
                "service_type": service_type,
                "implementation": (
                    service_config.implementation.name
                    if hasattr(service_config.implementation, "name")
                    else "unknown"
                ),
                "config": {
                    "test_case": self.test_name,
                    "protocol": (
                        service_config.protocol.name
                        if hasattr(service_config, "protocol")
                        else "unknown"
                    ),
                    "role": protocol_role,
                },
            }
            service_metadata.append(metadata)
        return service_metadata

    def _set_up_service(self, service_name: str, service_details: Any) -> None:
        """Create one tester or IUT service's manager and keep it.

        A service of another implementation type is skipped.

        Args:
            service_name: The service's name in the test configuration
            service_details: The service's configuration

        Raises:
            PluginValidationError: When the service's manager cannot be
                created, after it is logged.
            Exception: Whatever else creating the service manager raises,
                after it is logged.
        """
        impl_type = service_details.implementation.type

        if (
            impl_type == ImplementationType.TESTERS
            or impl_type == "TESTERS"
            or impl_type == "testers"
        ):
            kind = "tester"
        elif (
            impl_type == ImplementationType.IUT
            or impl_type == "IUT"
            or impl_type == "iut"
        ):
            kind = "implementation"
        else:
            return

        self.logger.info(f"Setting up {kind}: {service_name}")

        try:
            service_manager = self._create_service_manager(
                service_name, service_details
            )

            self.service_managers.append(service_manager)
            self.logger.info(
                f"{kind.capitalize()} {service_name} set up successfully "
                f"({service_manager})"
            )

        except Exception as e:
            self.logger.error(f"Failed to setup {kind} {service_name}: {e}")
            raise

    def prepare_services(self) -> None:
        """Prepare services (e.g., build Docker images).

        Each service manager's ``prepare()`` builds its service's image.

        Raises:
            PluginValidationError: When a service's manager has no callable
                ``prepare()``; the message names the service and the
                manager's class.
        """
        self.logger.info("Preparing services (building Docker images if required)")

        if not hasattr(self, "service_managers") or not self.service_managers:
            # Check if services are actually configured
            if hasattr(self, "services") and self.services:
                self.logger.warning(
                    "Services are configured but no service managers were created. Check plugin paths and service configurations."
                )
                self.logger.debug(
                    "Configured services: %s",
                    list(self.services.keys()) if self.services else "None",
                )
            else:
                self.logger.debug("No services configured for this test")
            return

        try:
            # Get service emitter if available
            service_emitter = None
            if self.emitter_registry:
                service_emitter = self.emitter_registry.service_emitter

            # Service preparation started

            # Prepare each service
            for service_manager in self.service_managers:
                service_name = (
                    service_manager.service_name
                    if hasattr(service_manager, "service_name")
                    else service_manager.get_implementation_name()
                )

                self.logger.debug("Preparing service manager: %s", service_name)

                # Call prepare method if it exists
                if hasattr(service_manager, "prepare") and callable(
                    getattr(service_manager, "prepare")
                ):
                    try:
                        service_manager.prepare(self.plugin_manager)
                        self.logger.debug(
                            "Successfully prepared service: %s", service_name
                        )
                    except Exception as e:
                        self.logger.error(
                            f"Failed to prepare service {service_name}: {e}"
                        )
                        raise
                else:
                    # Without prepare() no image is built for the service, and
                    # the environment would fail much later on the missing image.
                    raise PluginValidationError(
                        f"Service '{service_name}' cannot be prepared: its manager "
                        f"{type(service_manager).__name__} has no prepare() method, "
                        "so no Docker image would be built for it",
                        plugin_name=type(service_manager).__name__,
                        plugin_type="service",
                    )

        except Exception as e:
            self.logger.error(f"Service preparation failed: {e}")
            # Service preparation failed
            raise

    def teardown_services(self) -> None:
        """Stop every service manager, then report each stopped one destroyed.

        Each manager's ``stop()`` reports its own stop: one ``ServiceStoppedEvent``,
        and when it fails also a ``ServiceErrorEvent`` before it re-raises. A
        failing ``stop()`` is logged and skips that manager's destroyed event;
        the other managers still stop. The destroyed event carries the
        manager's own service id, the one its stopped event carries.
        """
        self.logger.info("Tearing down services")

        try:
            for service_manager in self.service_managers:
                service_name = getattr(service_manager, "service_name", "unknown")
                try:
                    self.logger.info(f"Stopping service: {service_name}")
                    service_manager.stop()

                    notify_service_event = getattr(
                        service_manager, "notify_service_event", None
                    )
                    if callable(notify_service_event):
                        notify_service_event(
                            "service_destroyed",
                            details={"test_case": self.test_name},
                        )

                except Exception as e:
                    self.logger.error(f"Failed to stop service {service_name}: {e}")
                    # Continue with other services

            self.logger.info("All services torn down")

        except Exception as e:
            self.logger.error(f"Service teardown failed: {e}")
            # Don't re-raise, allow cleanup to continue

    def _create_service_manager(
        self, service_name: str, service_details: Dict[str, Any]
    ) -> IServiceManager:
        """Create a service manager for the given service configuration.

        The plugin is looked up in the plugin catalog under
        ``"<type>:<name>"``, ``tester`` for a tester and ``iut`` for an IUT.

        Args:
            service_name: The service's name in the test configuration.
            service_details: The service's configuration.

        Returns:
            The service's manager, carrying its name, timeout, ports and
            protocol details.

        Raises:
            PluginValidationError: When the plugin is not in the catalog, has
                no implementation directory, or the plugin manager returns no
                manager; the message names the service and the plugin id. When
                the plugin's name is in the catalog under other types only, it
                also says what to write, in the start check's words
                (:func:`explain_service_plugin_mismatch`).
        """
        implementation = service_details.implementation
        impl_name = implementation.name
        impl_type = implementation.type
        protocol = service_details.protocol
        protocol_name = protocol.name

        self.logger.debug(
            f"Creating service manager for {service_name}: "
            f"impl={impl_name}, type={impl_type}, protocol={protocol_name}"
        )

        try:
            # Get the implementation directory from plugin catalog
            # Handle both enum and string types
            if hasattr(impl_type, "value"):
                type_str = impl_type.value
            else:
                type_str = str(impl_type).lower()

            # Map TESTERS to tester for plugin catalog lookup
            if type_str == "testers":
                type_str = "tester"
            elif type_str == "iut":
                type_str = "iut"  # Keep as is

            plugin_id = f"{type_str}:{impl_name}"
            catalog = self.plugin_manager.plugin_catalog.catalog
            plugin_manifest = catalog.get(plugin_id)

            if not plugin_manifest:
                refusal = (
                    f"Service '{service_name}' cannot be set up: no plugin "
                    f"{plugin_id} is in the plugin catalog"
                )
                reason = explain_service_plugin_mismatch(
                    impl_name, type_str, service_types_named(catalog, impl_name)
                )
                raise PluginValidationError(
                    f"{refusal}; it {reason}" if reason else refusal,
                    plugin_name=impl_name,
                    plugin_type=type_str,
                )

            implementation_dir = (
                Path(plugin_manifest.file_path) if plugin_manifest.file_path else None
            )

            if not implementation_dir:
                raise PluginValidationError(
                    f"Service '{service_name}' cannot be set up: plugin "
                    f"'{plugin_id}' has no implementation directory",
                    plugin_name=impl_name,
                    plugin_type=type_str,
                )

            self.logger.debug(f"Plugin manifest file_path: {plugin_manifest.file_path}")
            self.logger.debug(f"Implementation dir: {implementation_dir}")

            if service_manager := self.plugin_manager.create_service_manager(
                protocol=protocol,
                implementation=implementation,
                implementation_dir=implementation_dir,
                service_config_to_test=service_details,
                event_manager=self.event_manager,
                emitter_registry=self.emitter_registry,
                global_config=self.global_config,
                experiment_context=self,
            ):
                # Set service name and additional attributes
                service_manager.service_name = service_name
                service_manager.timeout = service_details.timeout
                service_manager.ports = (
                    service_details.ports if hasattr(service_details, "ports") else []
                )
                service_manager.secondary_endpoints = (
                    service_details.secondary_endpoints
                    if hasattr(service_details, "secondary_endpoints")
                    else {}
                )

                # Set protocol details
                service_manager.protocol_name = protocol_name
                service_manager.protocol_role = protocol.role
                service_manager.protocol_target = getattr(protocol, "target", None)

                # Set test context if the service manager supports it
                if hasattr(service_manager, "set_test_context"):
                    service_manager.set_test_context(self.test_name)

                return service_manager
            else:
                raise PluginValidationError(
                    f"Service '{service_name}' cannot be set up: the plugin "
                    f"manager returned no manager for plugin '{plugin_id}'",
                    plugin_name=impl_name,
                    plugin_type=type_str,
                )

        except Exception as e:
            self.logger.error(f"Error creating service manager for {service_name}: {e}")
            raise
