"""The interface of a service manager that runs an implementation under test."""

from abc import ABC
from typing import Optional

from panther.config.core.models import ProtocolConfig, ServiceConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.services.services_interface import IServiceManager


class IImplementationManager(IServiceManager, ABC):
    """An abstract base class that inherits from IServiceManager and ABC.

    Attributes:
        service_config_to_test (ServiceConfig): The configuration of the service to be tested.
        service_type (str): The type of the service.
        protocol (ProtocolConfig): The protocol configuration.
        implementation_name (str): The name of the implementation.
        event_manager (Optional[EventManager]): Manager for handling events.
        test_case: Reference to parent test case for execution environment access.

    Methods:
        __init__(service_config_to_test, service_type, protocol, implementation_name, event_manager, test_case):
            Initializes the IImplementationManager with the given parameters.

        is_tester():
            Returns False indicating that this implementation is not a tester.
    """

    def __init__(
        self,
        service_config_to_test: ServiceConfig,
        service_type: str,
        protocol: ProtocolConfig,
        implementation_name: str,
        event_manager: Optional[EventManager] = None,
        test_case=None,  # Reference to parent test case for execution environment access
        **kwargs,
    ):
        """Pass every argument on to the service manager interface.

        Args:
            service_config_to_test: The service's configuration in the test.
            service_type: The service type.
            protocol: The protocol configuration the service runs.
            implementation_name: The name of the implementation.
            event_manager: The event manager the service's events go to.
            test_case (Any): The test case the service belongs to.
            **kwargs (Any): Further arguments of the service manager interface.
        """
        super().__init__(
            service_config_to_test,
            service_type,
            protocol,
            implementation_name,
            event_manager,
            test_case=test_case,
            **kwargs,
        )

    def is_tester(self):
        """Say that this service is not a tester: always False."""
        return False
