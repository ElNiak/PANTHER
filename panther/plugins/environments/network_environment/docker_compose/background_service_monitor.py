"""Background health monitoring of the services of a Docker Compose environment."""

import time
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional

from ..base_environment_monitor import BaseEnvironmentMonitor, ServiceHealthState

if TYPE_CHECKING:
    from panther.config.core.models.environment import EnvironmentConfig

    from .docker_compose import DockerComposeEnvironment


class BackgroundServiceMonitor(BaseEnvironmentMonitor):
    """Background service health monitor for non-blocking Docker Compose deployments.

    Continuously monitors service health in a background daemon thread. The check
    that brings a service to ``failure_threshold_count`` failures in a row marks it
    failed and, when ``_should_terminate`` agrees, ends the experiment early.
    A tester whose container has exited ends the wait at the next check that reads
    it: that is the end of the test, not a failure. Any other container that exits
    with a code in ``PLANNED_EXIT_CODES`` (0, a normal end; 124, a timeout) has
    ended as planned, not failed: while a tester runs it is marked completed and
    the tester's exit ends the wait; with no tester, the first planned exit ends
    the wait, unless a failure read in the same check has already ended it. Every
    other exit code is a service failure.

    After three ``docker ps`` in a row raise, and none of the same check answers
    after them, checks pause for up to 30 seconds. Until a ``ps`` answers again, a
    service whose ``ps`` raised, unless it is already completed, is counted as
    failed without reading its exit code.
    """

    HEALTH_LOCK_TIMEOUT_SECONDS = 5.0
    PLANNED_EXIT_CODES = (0, 124)

    def __init__(
        self,
        docker_compose_env: "DockerComposeEnvironment",
        services: List[str],
        config: "EnvironmentConfig",
        testers: Iterable[str] = (),
    ):
        """Set up the monitor; monitoring starts with ``start_monitoring``.

        Args:
            docker_compose_env: The Docker Compose environment being monitored.
            services: Names of the services to check.
            config: Monitoring configuration (interval, failure threshold,
                partial-deployment policy, critical services).
            testers: Names of the services whose container exit ends the test.
                With none, the first planned exit of another service ends it.
        """
        # Initialize base monitor
        super().__init__(docker_compose_env, config, docker_compose_env.logger)

        # Docker Compose specific attributes
        self.docker_compose_env = docker_compose_env
        self.services = services  # list of service names
        self.testers = set(testers)  # services whose exit ends the test
        # Service state tracking (specific to multi-service monitoring)
        self._reset_service_tracking()

        # Circuit breaker for Docker daemon health
        self.docker_failure_count = 0
        self.docker_circuit_open = False
        self.docker_circuit_opened_at = None
        self.docker_circuit_timeout = 30.0  # 30 seconds before retry

    def _reset_service_tracking(self):
        """Give every service the starting state and a failure count of zero.

        The dicts are new ones: details already sent keep the counts they hold.
        """
        self.service_states = {
            service: ServiceHealthState.STARTING for service in self.services
        }
        self.failure_counts = {service: 0 for service in self.services}

    def _pre_start_setup(self, *args, **kwargs):
        """Forget the services' states and counts of an earlier session."""
        self._reset_service_tracking()

    def _check_health(self):
        """Check health of all Docker Compose services and handle failures."""
        start_time = time.time()
        self.logger.debug("Checking health of Docker Compose services")

        # Check circuit breaker state
        if self._is_docker_circuit_open():
            self.logger.debug("Docker circuit breaker is open, skipping health checks")
            return

        # Collect service health status outside of lock to minimize critical section
        service_health_status = {}
        unread_services = set()  # services whose docker ps raised in this check
        for service_name in self.services:
            self.logger.debug(f"Checking health of service: {service_name}")
            try:
                # Add timeout protection to service readiness check
                is_healthy = self._is_service_ready_with_timeout(
                    service_name, timeout=10.0
                )
                service_health_status[service_name] = is_healthy
                self._reset_docker_circuit()  # Reset circuit breaker on success
            except Exception as e:
                self.logger.warning(f"Error checking service {service_name}: {e}")
                service_health_status[service_name] = False
                unread_services.add(service_name)
                self._handle_docker_failure(e)

        # With the breaker open, an inspect of a service whose ps raised would
        # most likely fail too. Its failure is still counted below, so a Docker
        # that hangs still ends the test.
        not_inspected = unread_services if self.docker_circuit_open else set()

        for service_name in self.testers:
            if (
                service_health_status.get(service_name, True)
                or service_name in not_inspected
            ):
                continue
            exit_code = self._tester_exit_code(service_name)
            if exit_code is not None:
                self._end_on_tester_exit(service_name, exit_code)
                return

        # A completed service's exit code is not read again. A failed one's is:
        # a service whose read failed once still ends as planned when it exits.
        planned_exits = {}
        for service_name, is_healthy in service_health_status.items():
            if (
                is_healthy
                or service_name in self.testers
                or service_name in not_inspected
                or self.service_states[service_name] == ServiceHealthState.COMPLETED
            ):
                continue
            exit_code = self._tester_exit_code(service_name)
            if exit_code in self.PLANNED_EXIT_CODES:
                planned_exits[service_name] = exit_code

        # Update state in critical section with minimal lock time
        if not self.lock.acquire(timeout=self.HEALTH_LOCK_TIMEOUT_SECONDS):
            self.logger.warning(
                "Could not acquire lock for health check, skipping this cycle"
            )
            return
        try:
            for service_name, is_healthy in service_health_status.items():
                current_state = self.service_states[service_name]
                self.logger.debug(
                    f"Service {service_name} is healthy: {is_healthy} and current state: {current_state}"
                )
                if is_healthy:
                    if current_state != ServiceHealthState.READY:
                        self.service_states[service_name] = ServiceHealthState.READY
                        self.failure_counts[service_name] = 0  # Reset failure count
                        self.logger.info(f"✓ Service {service_name} is now ready")
                elif current_state == ServiceHealthState.COMPLETED:
                    continue
                elif service_name in planned_exits:
                    self.service_states[service_name] = ServiceHealthState.COMPLETED
                    self.failure_counts[service_name] = 0
                    if self.testers:
                        self.logger.info(
                            f"Service {service_name} exited (code "
                            f"{planned_exits[service_name]}): its run is over; the "
                            "wait goes on until the tester exits or the step ends"
                        )
                else:
                    self._handle_service_failure(service_name, current_state)
                    # A failure that ended the test ends the check: a later one
                    # would send a second request and replace the first reason.
                    if not self.monitoring_active:
                        break
        finally:
            self.lock.release()

        # With no tester, the first planned exit ends the wait, once this check's
        # failures are handled and unless one of them has already ended it.
        if planned_exits and not self.testers and self.monitoring_active:
            service_name, exit_code = next(iter(planned_exits.items()))
            self._end_on_tester_exit(service_name, exit_code, role="Service")
            return

        # Log health check duration for deadlock diagnosis
        duration = time.time() - start_time
        if duration > 5.0:
            self.logger.warning(
                f"Health check took {duration:.2f}s (longer than expected)"
            )
        else:
            self.logger.debug(f"Health check completed in {duration:.2f}s")

    def _is_service_ready_with_timeout(
        self, service_name: str, timeout: float = 10.0
    ) -> bool:
        """Check if a specific service is ready with timeout protection.

        Args:
            service_name: The service's name.
            timeout: Seconds the ``docker ps`` reads may take together.

        Returns:
            Whether the service's container runs; False when the time ran out
            before the legacy container name could be read.

        Raises:
            Exception: Whatever a ``docker ps`` call raised, such as its
                timeout; the health check counts it for the circuit breaker.
        """
        start_time = time.time()

        try:
            # First try the service name directly (for modern Docker Compose with container_name)
            result = self.docker_compose_env.execute_docker_command(
                docker_args=["ps", "-q", "-f", f"name=^{service_name}$"],
                check=False,
                timeout=timeout,  # Add timeout to Docker command
            )

            self.logger.debug(
                f"Checking if service '{service_name}' is ready: {result.stdout.strip()}"
            )

            if result.stdout.strip():
                return True

            # Check if we have time for fallback check
            elapsed = time.time() - start_time
            if elapsed >= timeout:
                self.logger.warning(
                    f"Service check for {service_name} timed out after {elapsed:.2f}s"
                )
                return False

            # Fallback to legacy naming convention for backward compatibility
            container_name = f"{self.docker_compose_env.network_name}_{service_name}_1"
            remaining_timeout = timeout - elapsed
            result = self.docker_compose_env.execute_docker_command(
                docker_args=["ps", "-q", "-f", f"name={container_name}"],
                check=False,
                timeout=remaining_timeout,
            )
            return bool(result.stdout.strip())

        except Exception as e:
            elapsed = time.time() - start_time
            self.logger.warning(
                f"Service readiness check for {service_name} failed after {elapsed:.2f}s: {e}"
            )
            raise

    def _tester_exit_code(self, service_name: str) -> Optional[int]:
        """Read a service container's exit code, if the container has exited.

        Args:
            service_name: The service's name (a tester's or another's).

        Returns:
            The exit code when Docker reports the container as ``exited``, else
            None (still running, restarting, never started, or unreadable).
        """
        legacy_name = f"{self.docker_compose_env.network_name}_{service_name}_1"
        for container_name in (service_name, legacy_name):
            try:
                result = self.docker_compose_env.execute_docker_command(
                    docker_args=[
                        "inspect",
                        "--type",
                        "container",
                        "-f",
                        "{{.State.Status}} {{.State.ExitCode}}",
                        container_name,
                    ],
                    check=False,
                    timeout=10.0,
                )
            except Exception as e:
                self.logger.debug(f"Could not inspect {container_name}: {e}")
                continue
            fields = result.stdout.split()
            if len(fields) == 2 and fields[0] == "exited":
                try:
                    return int(fields[1])
                except ValueError:
                    return None
            if fields:
                return None
        return None

    def _end_on_tester_exit(
        self, service_name: str, exit_code: int, role: str = "Tester"
    ) -> None:
        """End the wait because the service finished: a completion, not a failure.

        No environment error is sent: the environment ends the wait through
        ``end_wait_on_completion``, not ``request_early_termination``.

        Args:
            service_name: The name of the service whose container exited.
            exit_code: The container's exit code.
            role: How the reason names the service: "Tester" for a tester, or
                "Service" for a planned exit in a test with no tester.
        """
        reason = f"{role} '{service_name}' exited (code {exit_code})"
        self.logger.info(f"{reason}: ending the wait")
        self.environment.end_wait_on_completion(reason)
        self.monitoring_active = False

    def _handle_service_failure(self, service_name, current_state):
        """Handle individual service failure using base class logic."""
        self.failure_counts[service_name] += 1
        failure_count = self.failure_counts[service_name]

        if failure_count >= self.config.failure_threshold_count:
            # Service has failed beyond threshold
            self.service_states[service_name] = ServiceHealthState.FAILED
            # The services' counts decide, not a second count of the monitor's:
            # its count is that of a critical service, which ends the test alone,
            # or the highest one among the failed services.
            highest = failure_count
            if service_name not in getattr(self.config, "critical_services", []):
                highest = max(
                    self.failure_counts[s]
                    for s, state in self.service_states.items()
                    if state == ServiceHealthState.FAILED
                )
            self.failure_count = highest - 1  # _handle_failure adds one
            # Use base class failure handling
            self._handle_failure(
                f"Service '{service_name}' failed {failure_count} times"
            )
        else:
            # Service is failing but hasn't exceeded threshold yet
            self.service_states[service_name] = ServiceHealthState.FAILING
            self.logger.warning(
                f"⚠ Service {service_name} failing (failures: {failure_count}/{self.config.failure_threshold_count})"
            )

    def _get_monitor_name(self) -> str:
        """Get unique monitor name for Docker Compose environment."""
        return f"DockerCompose-{self.docker_compose_env.env_name}"

    def _should_terminate(self) -> bool:
        """Docker Compose specific termination conditions, checked in order.

        1. A failed service named in ``critical_services`` ends the test, under
           any policy.
        2. Otherwise a test whose ``continue_on_failure`` is true keeps running
           through service failures.
        3. Otherwise, without ``allow_partial_deployment``, any failure ends it.
        4. Otherwise it ends when more than half of the services have failed.

        A completed service is not a failed one.
        """
        failed_services = [
            s
            for s, state in self.service_states.items()
            if state == ServiceHealthState.FAILED
        ]

        # Check for critical service failures
        if hasattr(self.config, "critical_services"):
            for service_name in failed_services:
                if service_name in self.config.critical_services:
                    return True

        test_config = self.docker_compose_env.test_config
        if test_config is not None and test_config.continue_on_failure:
            return False

        if (
            not hasattr(self.config, "allow_partial_deployment")
            or not self.config.allow_partial_deployment
        ):
            return True  # Any service failure should terminate

        # Check if too many services have failed
        return len(failed_services) > len(self.services) // 2  # More than half failed

    def _get_termination_details(self) -> Dict[str, Any]:
        """Get Docker Compose specific termination details."""
        failed_services = [
            s
            for s, state in self.service_states.items()
            if state == ServiceHealthState.FAILED
        ]

        return {
            "monitor_type": "docker_compose",
            "services": self.services,
            "failed_services": failed_services,
            "service_states": {
                s: state.value for s, state in self.service_states.items()
            },
            "service_failure_counts": self.failure_counts,
            "config": {
                "critical_services": getattr(self.config, "critical_services", []),
                "allow_partial_deployment": getattr(
                    self.config, "allow_partial_deployment", False
                ),
            },
        }

    def _is_docker_circuit_open(self) -> bool:
        """Check if Docker circuit breaker is currently open."""
        if not self.docker_circuit_open:
            return False

        # Check if circuit should be reset
        if (
            self.docker_circuit_opened_at
            and (time.time() - self.docker_circuit_opened_at)
            > self.docker_circuit_timeout
        ):
            self.logger.info(
                "Docker circuit breaker timeout expired, attempting to reset"
            )
            self.docker_circuit_open = False
            self.docker_circuit_opened_at = None
            return False

        return True

    def _handle_docker_failure(self, exception: Exception):
        """Handle Docker daemon failure and manage circuit breaker."""
        self.docker_failure_count += 1
        self.logger.warning(
            f"Docker operation failed (count: {self.docker_failure_count}): {exception}"
        )

        # Open circuit breaker after 3 consecutive failures
        if self.docker_failure_count >= 3 and not self.docker_circuit_open:
            self.docker_circuit_open = True
            self.docker_circuit_opened_at = time.time()
            self.logger.error("Docker circuit breaker opened due to repeated failures")

    def _reset_docker_circuit(self):
        """Reset Docker circuit breaker on successful operation."""
        if self.docker_failure_count > 0:
            self.docker_failure_count = 0
            if self.docker_circuit_open:
                self.docker_circuit_open = False
                self.docker_circuit_opened_at = None
                self.logger.info(
                    "Docker circuit breaker reset after successful operation"
                )
