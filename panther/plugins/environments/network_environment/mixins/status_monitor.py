"""Mixin for consistent status monitoring and logging."""

import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, Optional


class ServiceStatus(Enum):
    """Service status enumeration."""

    UNKNOWN = "unknown"
    STARTING = "starting"
    RUNNING = "running"
    READY = "ready"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass
class ServiceHealthCheck:
    """Health check result for a service."""

    status: ServiceStatus
    is_healthy: bool
    message: str
    check_time: float
    details: Optional[Dict[str, Any]] = None


class StatusMonitorMixin:
    """Mixin providing consistent status monitoring and logging functionality.

    This mixin eliminates duplicated monitoring patterns across network environments.
    """

    def monitor_service_status(
        self,
        service_name: str,
        check_interval: int = 5,
        timeout: int = 60,
        ready_check: Optional[Callable[[], bool]] = None,
    ) -> ServiceHealthCheck:
        """Monitor service status until ready or timeout.

        Args:
            service_name: Name of the service to monitor
            check_interval: Seconds between status checks
            timeout: Maximum seconds to wait for service
            ready_check: Optional custom readiness check function

        Returns:
            ServiceHealthCheck with final status
        """
        start_time = time.time()

        self.logger.info(
            f"Monitoring service '{service_name}' status (timeout: {timeout}s)"
        )

        while time.time() - start_time < timeout:
            elapsed = time.time() - start_time

            # Perform health check
            health = self._check_service_health(service_name, ready_check)

            if health.is_healthy and health.status == ServiceStatus.READY:
                self.logger.info(
                    f"Service '{service_name}' is ready after {elapsed:.1f}s"
                )
                return health

            # Log progress
            self.logger.debug(
                f"Service '{service_name}' status: {health.status.value} "
                f"({elapsed:.1f}s elapsed)"
            )

            # Check for failure
            if health.status == ServiceStatus.FAILED:
                self.logger.error(f"Service '{service_name}' failed: {health.message}")
                return health

            # Wait before next check
            time.sleep(check_interval)

        # Timeout reached
        return ServiceHealthCheck(
            status=ServiceStatus.FAILED,
            is_healthy=False,
            message=f"Service did not become ready within {timeout}s",
            check_time=time.time() - start_time,
        )

    def _check_service_health(
        self,
        service_name: str,
        custom_check: Optional[Callable[[], bool]] = None,
    ) -> ServiceHealthCheck:
        """Perform a health check on a service.

        Args:
            service_name: Name of the service
            custom_check: Optional custom health check function

        Returns:
            ServiceHealthCheck result
        """
        check_start = time.time()

        try:
            # Use custom check if provided
            if custom_check:
                is_ready = custom_check()
                return ServiceHealthCheck(
                    status=ServiceStatus.READY if is_ready else ServiceStatus.STARTING,
                    is_healthy=is_ready,
                    message="Custom check " + ("passed" if is_ready else "not ready"),
                    check_time=time.time() - check_start,
                )

            # Default: check if service process exists
            if hasattr(self, "check_process_status"):
                status = self.check_process_status(service_name)
                return ServiceHealthCheck(
                    status=status,
                    is_healthy=status in [ServiceStatus.RUNNING, ServiceStatus.READY],
                    message=f"Process status: {status.value}",
                    check_time=time.time() - check_start,
                )

            # Fallback to unknown
            return ServiceHealthCheck(
                status=ServiceStatus.UNKNOWN,
                is_healthy=False,
                message="No health check available",
                check_time=time.time() - check_start,
            )

        except Exception as e:
            return ServiceHealthCheck(
                status=ServiceStatus.FAILED,
                is_healthy=False,
                message=f"Health check error: {e}",
                check_time=time.time() - check_start,
            )
