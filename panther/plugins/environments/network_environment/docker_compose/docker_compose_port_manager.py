"""Docker Compose Port Manager for PANTHER Framework.

This module handles all port-related operations for Docker Compose environments,
including port availability checking, conflict resolution, and dynamic port allocation.

Extracted from the Docker Compose god class to improve maintainability and
follow single responsibility principle.
"""

import json
import logging
import socket
import subprocess
from typing import Dict, List, Optional, Set, Tuple

from panther.config.core.models.service import host_port_and_protocol
from panther.core.docker_builder.caching.docker_image_cache import PANTHER_PROJECT_LABEL
from panther.core.exceptions.fast_fail import PortConflictException
from panther.plugins.environments.network_environment.mixins import (
    SubprocessExecutorMixin,
)

#: The label Docker Compose gives each container of a project.
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"

# The fields of one container in the stale-container cleanup's listing: id,
# names, Compose project, state and PANTHER's label. Docker renders each field
# as a JSON string, so no field holds a raw newline or tab, and an absent label
# renders as "".
_LISTING_FIELDS = (
    "{{json .ID}}",
    "{{json .Names}}",
    f'{{{{json (.Label "{COMPOSE_PROJECT_LABEL}")}}}}',
    "{{json .State}}",
    f'{{{{json (.Label "{PANTHER_PROJECT_LABEL}")}}}}',
)
# The states of a container that is stopped for good: only such a container is
# removed for its name.
_STOPPED_STATES = ("exited", "dead")
# The states of a container that is, or may soon be, running: a project with
# such a container is live.
_LIVE_STATES = ("running", "paused", "restarting", "created", "removing")


class DockerComposePortManager(SubprocessExecutorMixin):
    """Manages port allocation and conflict resolution for Docker Compose environments.

    This class handles:
    - Port availability checking with retry logic
    - Port conflict detection and resolution
    - Dynamic port allocation when conflicts occur
    - Stale container cleanup to free ports
    - Detailed port usage logging for troubleshooting
    """

    def __init__(self, logger: Optional[logging.Logger] = None):
        """Initialize the port manager.

        Args:
            logger: Logger instance for port management operations
        """
        self.logger = logger or logging.getLogger(self.__class__.__name__)

        # Initialize the mixin for subprocess execution
        super().__init__()

    def check_port_availability(
        self, services_managers: List, project_name: Optional[str] = None
    ) -> None:
        """Check if required ports are available before starting containers.

        This is the main entry point for port validation. It performs:
        1. Stale container cleanup: this test's project, and PANTHER's stopped
           leftovers with a container name this test needs
        2. Port availability checking for all services
        3. Conflict resolution attempts
        4. Dynamic port allocation as last resort

        A mapping whose host side does not parse as a port, such as
        ``IP:HOST:CONTAINER`` (which the service model refuses, so only a
        hand-built service has one), is skipped: its host port is neither
        checked nor reserved, so a moved mapping may be given that port.

        Args:
            services_managers: List of service manager instances
            project_name: The Docker Compose project this test runs as: the
                sanitized network_name the lifecycle manager gives compose as
                -p (the configured network_name, else the test's output folder
                name, lower-cased and reduced to [a-z0-9-], a Docker-reserved
                name prefixed with 'panther-', at most 64 characters), or
                'docker_compose_network' when the name sanitizes to nothing.
                None or empty removes nothing by project.

        Raises:
            PortConflictException: If unresolvable port conflicts exist
        """
        self.logger.info("Checking port availability for all services...")

        # First, clean up stale containers that might hold ports or the
        # container names this test's services need
        container_names = []
        for service in services_managers:
            name = getattr(service, "service_name", None)
            if isinstance(name, str) and name:
                container_names.append(name)
        self._cleanup_stale_containers(project_name, container_names)

        conflicts = []
        for service in services_managers:
            if (
                hasattr(service, "service_config_to_test")
                and service.service_config_to_test.ports
            ):
                service_name = service.service_name
                for port_mapping in service.service_config_to_test.ports:
                    if ":" in port_mapping:
                        # A host side that does not parse is skipped, as the
                        # release check and the allocation pass skip it
                        try:
                            host_port, protocol = host_port_and_protocol(port_mapping)
                        except ValueError:
                            continue

                        # Check if port is available using bind() for more accurate
                        # detection, on the protocol the mapping publishes
                        if not self._is_port_available(host_port, protocol=protocol):
                            conflicts.append((host_port, service_name, protocol))
                            self.logger.error(
                                f"Port {host_port}/{protocol} is already in use (needed by {service_name})"
                            )
                        else:
                            self.logger.debug(
                                f"Port {host_port}/{protocol} is available for {service_name}"
                            )

        if conflicts:
            # Try to resolve conflicts with retry and cleanup
            resolved_conflicts = self._attempt_port_conflict_resolution(conflicts)

            if resolved_conflicts:
                # Try dynamic port allocation as last resort
                unresolved = self._attempt_dynamic_port_allocation(
                    resolved_conflicts, services_managers
                )
                if not unresolved:
                    self.logger.info(
                        "All port conflicts resolved using dynamic allocation"
                    )
                else:
                    # Name the conflict that no alternative port was found for,
                    # or the first conflict when the moves could not be applied
                    port, service, protocol = unresolved[0]
                    # Provide more detailed error information
                    self._log_port_usage_details(port, protocol)
                    raise PortConflictException(
                        f"Cannot start Docker Compose: port {port}/{protocol} "
                        "is already in use",
                        port,
                        service,
                        protocol,
                    )
            else:
                self.logger.info("All port conflicts resolved successfully")

    def verify_ports_released(self, services_managers: List) -> bool:
        """Verify that all ports used by services are no longer in use.

        A TCP host port counts as released when a wildcard bind with
        SO_REUSEADDR succeeds on it. On macOS that covers a port left only in
        TIME_WAIT, and a port held only by a leftover ESTABLISHED or FIN_WAIT_2
        connection, or by a holder bound to one IPv4 address; there the
        pre-check before compose up reads all of these as taken. On Linux
        neither this check's verdict nor any of the cases above has been
        read. There a strict bind as the pre-check makes it (the IPv4
        wildcard address, no SO_REUSEADDR), run outside PANTHER, found a
        published TCP port free 1 s after the run ended and 26 s after a host
        connection to it; which process had held the port, and on which
        address, was not read, nor was whether that connection left the port
        in TIME_WAIT.

        Args:
            services_managers: List of service manager instances

        Returns:
            bool: True if all ports are released, False otherwise
        """
        # Collect all ports used by services, with the protocol each publishes
        used_ports = set()
        for service in services_managers:
            if (
                hasattr(service, "service_config_to_test")
                and service.service_config_to_test.ports
            ):
                for port_mapping in service.service_config_to_test.ports:
                    # Port mappings are in format "host_port:container_port",
                    # the container port optionally followed by /udp or /tcp
                    if ":" in port_mapping:
                        try:
                            used_ports.add(host_port_and_protocol(port_mapping))
                        except ValueError:
                            continue

        # Check if any ports are still in use using the improved method. A TCP
        # port is probed with SO_REUSEADDR, so on macOS one the containers left
        # only in TIME_WAIT reads as released; on Linux a TIME_WAIT port has
        # not been read. Go's net package sets SO_REUSEADDR on every listener,
        # so a Go listener binds over TIME_WAIT. Docker's host-side listener
        # has not been read on either platform: neither which process holds a
        # published host port (docker-proxy, the daemon itself, or Docker
        # Desktop's backend on macOS) nor which socket options it sets, nor
        # whether compose up binds over a port in TIME_WAIT. The probe never
        # sets SO_REUSEADDR on a UDP socket.
        ports_in_use = []
        for port, protocol in sorted(used_ports):
            if not self._is_port_available(
                port, max_retries=1, protocol=protocol, allow_time_wait=True
            ):
                ports_in_use.append(f"{port}/{protocol}")

        if ports_in_use:
            self.logger.debug(f"Ports still in use: {', '.join(ports_in_use)}")
            return False

        return True

    def _is_port_available(
        self,
        port: int,
        max_retries: int = 3,
        protocol: str = "tcp",
        *,
        allow_time_wait: bool = False,
    ) -> bool:
        """Check if a port is available using bind() method with retry logic.

        Args:
            port: Port number to check
            max_retries: Maximum number of retry attempts
            protocol: ``"udp"`` to bind a UDP socket, else ``"tcp"`` (a TCP
                socket)
            allow_time_wait: Set SO_REUSEADDR on a TCP socket, never on a UDP
                socket. On macOS a TCP port left only in TIME_WAIT then reads
                as available, and so does a port held only by a leftover
                ESTABLISHED or FIN_WAIT_2 connection, or by a holder bound to
                one IPv4 address. On Linux none of these cases has been read.
                Only the release check after teardown sets it.

        Returns:
            bool: True if port is available, False otherwise
        """
        import time

        udp = protocol == "udp"
        for attempt in range(max_retries):
            try:
                # Use bind() which is more accurate than connect_ex(). The
                # socket binds the IPv4 wildcard address. A mapping names no
                # host address, and docker inspect shows each published
                # mapping's HostConfig.PortBindings HostIp empty and lists the
                # mapping on both 0.0.0.0 and :: (both read on a Linux Docker
                # Engine host and on Docker Desktop on macOS; the host-side
                # listener itself was read on neither), so this bind checks
                # only the IPv4 half. On macOS the pre-check sees a holder on
                # 0.0.0.0, on one IPv4 address or on a dual-stack [::]; it
                # misses a holder on [::] with IPV6_V6ONLY set and a holder on
                # ::1. Whether compose up then fails on such a holder has not
                # been observed, and no run has looked for such a holder. The
                # pre-check sets no SO_REUSEADDR, for TCP either: on macOS a
                # wildcard bind with it is still refused beside a 0.0.0.0
                # listener but succeeds beside a listener on one IPv4 address
                # such as 127.0.0.1, so that holder would be missed. A TCP port
                # in TIME_WAIT therefore fails the pre-check's bind too, as
                # read on macOS, and the short retries below rarely outlast it.
                # The release check sets allow_time_wait; on macOS it then
                # reads a TIME_WAIT port as released and also misses a
                # one-address holder. A daemon whose default bind ip is one
                # address publishes there, so on macOS the release check ends
                # teardown's wait early, and the next pre-check still sees the
                # holder. Where the release check reads TIME_WAIT as released,
                # teardown does not wait it out, so the next test's pre-check
                # may move a TCP mapping whose port is still in TIME_WAIT. On
                # Linux none of the holder cases above has been read, nor
                # whether the release check reads a TIME_WAIT port as released.
                with socket.socket(
                    socket.AF_INET, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM
                ) as sock:
                    if allow_time_wait and not udp:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.settimeout(1)
                    sock.bind(("0.0.0.0", port))
                return True
            except OSError as e:
                if attempt < max_retries - 1:
                    # Port might be in TIME_WAIT state, wait briefly and retry
                    self.logger.debug(
                        f"Port {port}/{protocol} check attempt {attempt + 1} "
                        f"failed: {e}, retrying..."
                    )
                    time.sleep(0.5)
                else:
                    self.logger.debug(f"Port {port}/{protocol} is not available: {e}")
                    return False
            except Exception as e:
                self.logger.debug(
                    f"Unexpected error checking port {port}/{protocol}: {e}"
                )
                return False

        return False

    def _cleanup_stale_containers(
        self, project_name: Optional[str], container_names: List[str]
    ) -> None:
        """Remove this test's stale containers, which might hold ports or names.

        One listing of every container decides, and each removal names the
        container by the id the listing gave, so a container created under the
        same name since is never the one removed. A container of the Compose
        project ``project_name`` is force-removed whatever its state, as the
        compose down before up would remove it. A container whose name is one
        of ``container_names`` is removed, without force, only when its state
        is exited or dead, it carries PANTHER's ``org.panther.project`` label
        and no container of its project is running, paused, restarting,
        created or removing: an earlier test that crashed left it, and its
        fixed name would block compose up. Docker refuses the removal if the
        container has started again since the listing. Its project's liveness
        is read from the listing alone: when a compose up, a peer test's,
        say, starts that project after the listing, the leftover itself is
        still stopped and is removed, for Docker has no conditional removal. Any
        other container with one of those names is left in place with a
        WARNING naming its project and why, and compose up then fails on the
        name; no other container is touched. For a created one, and for one
        kept by created containers of its project alone, the WARNING gives the
        docker rm that removes what is created if no compose up is starting
        it; when other containers keep it, it names those without a command.
        No command names a container without the label. A listing that fails,
        times out or cannot run docker, or none of whose lines parses, logs a
        WARNING and removes nothing. When some line of the listing does not
        parse, the container that keeps a project live may be the one missing,
        so no container is removed by name and none is named as left in place:
        one WARNING says so, and this project's containers are still removed.
        A removal that fails, times out or cannot run docker logs a WARNING
        with the error, and the next one is tried. Each may take 30 seconds,
        so after two timeouts in a row, as when Docker hangs, no more are
        tried. If that leaves any untried, one WARNING names the two that
        timed out, which may still be there, and those not tried.

        Args:
            project_name: The Docker Compose project this test runs as; None
                or empty removes nothing by project.
            container_names: The container names this test's services need.
        """
        try:
            try:
                result = self.execute_command(
                    ["docker", "ps", "-a", "--format", "\t".join(_LISTING_FIELDS)],
                    timeout=10,
                    check=False,
                )
            except (subprocess.TimeoutExpired, OSError) as e:
                self.logger.warning(
                    "Stale container cleanup skipped: the container listing "
                    f"raised {type(e).__name__}: {e}"
                )
                return
            if result.returncode != 0:
                self.logger.warning(
                    "Stale container cleanup skipped: the container listing "
                    f"failed with return code {result.returncode}: "
                    f"{result.stderr.strip()}"
                )
                return

            # One row per container: id, name, Compose project, state and
            # PANTHER's label. Only '\n' ends a line: a label may hold any
            # other line break, and Docker's JSON rendering escapes a newline.
            lines = [line for line in result.stdout.split("\n") if line.strip()]
            rows = []
            for line in lines:
                row = self._listing_row(line)
                if row is None:
                    self.logger.debug(
                        f"Skipping a container listing line that does not parse: "
                        f"{line!r}"
                    )
                else:
                    rows.append(row)
            if lines and not rows:
                stderr = result.stderr.strip()
                self.logger.warning(
                    "Stale container cleanup skipped: no line of the container "
                    "listing parses" + (f": {stderr}" if stderr else "")
                )
                return
            # A line that does not parse may be the container that keeps a
            # project live, so no container is removed by name
            by_name = len(rows) == len(lines)
            if not by_name:
                self.logger.warning(
                    "Stale container cleanup removes no container by name: "
                    f"{len(lines) - len(rows)} of the container listing's "
                    f"{len(lines)} lines could not be parsed, so a container that "
                    "keeps its project live may be missing from it"
                )

            # Each project with containers that are or may soon be running,
            # with the id, name, state and PANTHER's label of each of them
            live_projects: Dict[str, List[Tuple[str, str, str, str]]] = {}
            for container_id, name, project, state, panther_project in rows:
                if project and state in _LIVE_STATES:
                    live_projects.setdefault(project, []).append(
                        (container_id, name, state, panther_project)
                    )
            needed_names = set(container_names)

            timed_out_in_a_row: List[str] = []
            not_tried: List[str] = []
            for container_id, name, project, state, panther_project in rows:
                if project_name and project == project_name:
                    reason = f"it belongs to this test's Compose project '{project}'"
                    command = ["docker", "rm", "-f", container_id]
                elif not by_name or name not in needed_names:
                    continue
                elif (
                    panther_project
                    and state in _STOPPED_STATES
                    and project not in live_projects
                ):
                    reason = (
                        "it is a stopped PANTHER container whose project has "
                        "nothing running, and this test needs its name"
                    )
                    command = ["docker", "rm", container_id]
                else:
                    if not panther_project:
                        kept = f"it carries no {PANTHER_PROJECT_LABEL} label"
                    elif state == "created":
                        # Docker never starts a created container on its own:
                        # one left by a compose up that was stopped stays.
                        kept = (
                            "its state is 'created', as a compose up that is "
                            "starting leaves it, or one that was stopped leaves "
                            "it for good: if no compose up is starting it, "
                            f"remove it with 'docker rm {container_id}'"
                        )
                    elif state not in _STOPPED_STATES:
                        kept = f"its state is '{state}'"
                    else:
                        live = live_projects[project]
                        # Removing the created ones frees nothing while
                        # another one keeps the project live
                        blocking = [row for row in live if row[2] != "created"]
                        no_label = f" (it carries no {PANTHER_PROJECT_LABEL} label)"
                        kept = "its project still has " + " and ".join(
                            f"the {live_state} container '{live_name}'"
                            + ("" if label or blocking else no_label)
                            for _, live_name, live_state, label in blocking or live
                        )
                        # PANTHER did not make a container without its label
                        if not blocking and all(row[3] for row in live):
                            ids = " ".join(row[0] for row in live)
                            them = "it" if len(live) == 1 else "them"
                            kept += (
                                f"; if no compose up is starting {them}, "
                                f"'docker rm {ids}' removes {them}, and the "
                                f"next run then removes '{name}'"
                            )
                    self.logger.warning(
                        f"Leaving container '{name}' (Compose project "
                        f"'{project or '(none)'}') in place: {kept}; compose up "
                        f"cannot create this test's '{name}' while a container "
                        "of that name exists"
                    )
                    continue
                # One stuck container does not keep the others in place, but a
                # Docker that hangs would cost each of them the whole timeout
                if len(timed_out_in_a_row) == 2:
                    not_tried.append(f"'{name}' ({container_id})")
                    continue
                self.logger.info(f"Removing stale container '{name}': {reason}")
                try:
                    removal = self.execute_command(command, timeout=30, check=False)
                except (subprocess.TimeoutExpired, OSError) as e:
                    self.logger.warning(
                        f"Could not remove container '{name}' ({container_id}): "
                        f"docker rm raised {type(e).__name__}: {e}"
                    )
                    if isinstance(e, subprocess.TimeoutExpired):
                        timed_out_in_a_row.append(f"'{name}' ({container_id})")
                    else:
                        timed_out_in_a_row.clear()
                    continue
                timed_out_in_a_row.clear()
                if removal.returncode != 0:
                    self.logger.warning(
                        f"Could not remove container '{name}' ({container_id}): "
                        f"docker rm returned {removal.returncode}: "
                        f"{removal.stderr.strip()}"
                    )
            if not_tried:
                self.logger.warning(
                    "Stale container cleanup stopped: docker rm timed out twice "
                    f"in a row, for {' and '.join(timed_out_in_a_row)}, which may "
                    f"still be there; not tried: {', '.join(not_tried)}"
                )

        except Exception as e:
            self.logger.debug(f"Error during stale container cleanup: {e}")

    @staticmethod
    def _listing_row(line: str) -> Optional[Tuple[str, str, str, str, str]]:
        """Parse one line of the stale-container cleanup's listing.

        Args:
            line: One line of ``docker ps`` output in the ``_LISTING_FIELDS``
                format.

        Returns:
            The container's id, name, Compose project, state and PANTHER
            label, or None when the line does not hold one JSON string per
            field, or its id or name is empty.
        """
        fields = line.split("\t")
        if len(fields) != len(_LISTING_FIELDS):
            return None
        try:
            values = [json.loads(field) for field in fields]
        except ValueError:
            return None
        if not all(isinstance(value, str) for value in values):
            return None
        container_id, name, project, state, panther_project = values
        if not container_id or not name:
            return None
        return container_id, name, project, state, panther_project

    def _attempt_port_conflict_resolution(
        self, conflicts: List[Tuple[int, str, str]]
    ) -> List[Tuple[int, str, str]]:
        """Attempt to resolve port conflicts through cleanup and waiting.

        Args:
            conflicts: List of (port, service_name, protocol) tuples

        Returns:
            List of remaining unresolved conflicts
        """
        self.logger.info(f"Attempting to resolve {len(conflicts)} port conflicts...")

        # Wait a moment for any TIME_WAIT states to clear
        import time

        time.sleep(2)

        # Remove PANTHER's own unused networks, no other
        try:
            self.execute_command(
                ["docker", "network", "prune", "-f"]
                + ["--filter", f"label={PANTHER_PROJECT_LABEL}"],
                timeout=30,
                check=False,
            )
        except Exception as e:
            self.logger.debug(f"Docker network cleanup failed: {e}")

        # Re-check each conflicted port
        remaining_conflicts = []
        for port, service_name, protocol in conflicts:
            if not self._is_port_available(port, max_retries=2, protocol=protocol):
                remaining_conflicts.append((port, service_name, protocol))
            else:
                self.logger.info(
                    f"Port {port}/{protocol} conflict resolved for {service_name}"
                )

        return remaining_conflicts

    def _log_port_usage_details(self, port: int, protocol: str = "tcp") -> None:
        """Log detailed information about what is using a port.

        Args:
            port: The host port in use.
            protocol: The protocol the port is published on, ``"udp"`` or
                ``"tcp"``; the lsof and Docker container listings are filtered
                on it.
        """
        try:
            # Try to find what's using the port using lsof if available
            try:
                # Filtered on the protocol, so a UDP conflict does not list the
                # TCP holders of the same port number
                result = subprocess.run(
                    ["lsof", "-i", f"{protocol}:{port}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0 and result.stdout:
                    self.logger.error(f"Port {port}/{protocol} is being used by:")
                    for line in result.stdout.split("\n")[1:]:  # Skip header
                        if line.strip():
                            self.logger.error(f"  {line}")
                else:
                    self.logger.debug(f"No lsof output for port {port}/{protocol}")
            except (subprocess.TimeoutExpired, FileNotFoundError):
                # lsof not available or timed out
                self.logger.debug(
                    f"Could not determine what is using port {port}/{protocol}"
                )

            # Also check Docker containers
            try:
                result = subprocess.run(
                    [
                        "docker",
                        "ps",
                        "--format",
                        "{{.Names}} {{.Ports}}",
                        "--filter",
                        f"publish={port}/{protocol}",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if result.returncode == 0 and result.stdout.strip():
                    self.logger.error(
                        f"Docker containers using port {port}/{protocol}:"
                    )
                    for line in result.stdout.split("\n"):
                        if line.strip():
                            self.logger.error(f"  {line}")
            except subprocess.TimeoutExpired:
                pass

        except Exception as e:
            self.logger.debug(f"Error logging port usage details: {e}")

    def _attempt_dynamic_port_allocation(
        self, conflicts: List[Tuple[int, str, str]], services_managers: List
    ) -> List[Tuple[int, str, str]]:
        """Try to resolve port conflicts by allocating alternative ports dynamically.

        Args:
            conflicts: List of (port, service_name, protocol) tuples with
                unresolved conflicts
            services_managers: List of service manager instances

        Returns:
            The conflicts to report: empty when every conflict was moved; only
            the conflict no alternative port was found for, when the search
            stops there (no mapping is then moved, the alternatives found for
            earlier conflicts included); or every conflict when the new
            mappings could not be applied (the services written before the
            failure keep their new mappings)
        """
        self.logger.info(
            "Attempting dynamic port allocation for remaining conflicts..."
        )

        # The pass never hands out a host port twice on one protocol, nor one
        # that a mapping of any service in the pass already names on that
        # protocol: Docker publishes a host port once per protocol, so a second
        # mapping of a host port on the same protocol fails when its container
        # starts. A port is reserved on the protocol it is mapped or handed out
        # on, so a TCP and a UDP mapping of one busy host port move together
        # when the alternative is free on both and no other mapping names it
        # on either protocol, and a moved mapping may share its port number
        # with another service's mapping on the other protocol.
        reserved = self._published_ports(services_managers)
        port_mappings: Dict[str, List[Tuple[int, int, str]]] = {}
        for original_port, service_name, protocol in conflicts:
            alternative_port = self._find_available_port(
                original_port,
                protocol=protocol,
                reserved={port for port, taken_on in reserved if taken_on == protocol},
            )
            if alternative_port:
                reserved.add((alternative_port, protocol))
                port_mappings.setdefault(service_name, []).append(
                    (original_port, alternative_port, protocol)
                )
                # Found, not yet assigned: the mapping moves only once every
                # conflict has an alternative and the mappings are applied
                self.logger.debug(
                    f"Found alternative port {alternative_port}/{protocol} for "
                    f"{service_name} (original: {original_port}/{protocol})"
                )
            else:
                self.logger.error(
                    f"Could not find alternative port for {service_name} "
                    f"(original: {original_port}/{protocol})"
                )
                return [(original_port, service_name, protocol)]

        # Apply the new port mappings to the service configurations
        if self._apply_dynamic_port_mappings(port_mappings, services_managers):
            for service_name, moves in port_mappings.items():
                for original_port, alternative_port, protocol in moves:
                    self.logger.info(
                        f"Assigned alternative port {alternative_port}/{protocol} "
                        f"to {service_name} (original: {original_port}/{protocol})"
                    )
            self.logger.info("Successfully applied dynamic port mappings")
            return []
        else:
            self.logger.error("Failed to apply dynamic port mappings")
            return list(conflicts)

    def _find_available_port(
        self,
        original_port: int,
        port_range: int = 1000,
        protocol: str = "tcp",
        reserved: Optional[Set[int]] = None,
    ) -> Optional[int]:
        """Find an available port starting from original_port + 1000.

        Args:
            original_port: The original conflicted port
            port_range: Range of ports to search
            protocol: The protocol the port must be free for, ``"udp"`` or
                ``"tcp"``
            reserved: Host ports to skip on ``protocol`` although they are free
                now, such as ports already handed out or named by another
                mapping on that protocol

        Returns:
            int: Available port number, or None if none found
        """
        reserved = reserved or set()
        # Start searching from original_port + 1000 to avoid common port ranges
        start_port = original_port + 1000
        end_port = start_port + port_range

        for port in range(start_port, end_port):
            if port not in reserved and self._is_port_available(
                port, max_retries=1, protocol=protocol
            ):
                return port

        # If no port found in that range, try a different range
        start_port = 50000  # Use high port numbers that are typically available
        end_port = 60000

        for port in range(start_port, end_port):
            if port not in reserved and self._is_port_available(
                port, max_retries=1, protocol=protocol
            ):
                return port

        return None

    @staticmethod
    def _published_ports(services_managers: List) -> Set[Tuple[int, str]]:
        """Return the host port and protocol of every mapping the services publish.

        Args:
            services_managers: List of service manager instances

        Returns:
            One ``(host_port, protocol)`` pair per mapping, the protocol
            ``"udp"`` or ``"tcp"``
        """
        published: Set[Tuple[int, str]] = set()
        for service in services_managers:
            if (
                hasattr(service, "service_config_to_test")
                and service.service_config_to_test.ports
            ):
                for port_mapping in service.service_config_to_test.ports:
                    if ":" in port_mapping:
                        try:
                            published.add(host_port_and_protocol(port_mapping))
                        except ValueError:
                            continue
        return published

    def _apply_dynamic_port_mappings(
        self,
        port_mappings: Dict[str, List[Tuple[int, int, str]]],
        services_managers: List,
    ) -> bool:
        """Apply dynamic port mappings to service configurations.

        A mapping is moved only when its host port and protocol are those of
        one of its service's conflicts, so a TCP mapping on a host port whose
        UDP mapping conflicts stays where it is.

        Args:
            port_mappings: Dict mapping service_name to a list of
                (original_port, new_port, protocol) tuples, one per conflict
            services_managers: List of service manager instances

        Returns:
            bool: True if successfully applied, False otherwise; the services
            written before the one that failed keep their new mappings, as
            nothing is undone
        """
        try:
            for service in services_managers:
                service_name = service.service_name
                if service_name in port_mappings:
                    # Every mapping is looked up against the original ports
                    # in one pass, so a moved mapping is never moved again.
                    new_ports = {
                        (original_port, protocol): new_port
                        for original_port, new_port, protocol in port_mappings[
                            service_name
                        ]
                    }

                    # Update service configuration ports
                    if (
                        hasattr(service, "service_config_to_test")
                        and service.service_config_to_test.ports
                    ):
                        updated_ports = []
                        for port_mapping in service.service_config_to_test.ports:
                            if ":" in port_mapping:
                                container_port = port_mapping.split(":", 1)[1]
                                # A host side that does not parse never
                                # conflicted, so it is kept as it is
                                try:
                                    new_port = new_ports.get(
                                        host_port_and_protocol(port_mapping)
                                    )
                                except ValueError:
                                    new_port = None
                                if new_port is not None:
                                    updated_ports.append(f"{new_port}:{container_port}")
                                    self.logger.debug(
                                        f"Updated port mapping for {service_name}: {port_mapping} -> {new_port}:{container_port}"
                                    )
                                else:
                                    updated_ports.append(port_mapping)
                            else:
                                updated_ports.append(port_mapping)

                        service.service_config_to_test.ports = updated_ports
                        service.ports = updated_ports
                        self.logger.info(
                            f"Updated port configuration for service {service_name}"
                        )

            return True

        except Exception as e:
            self.logger.error(f"Error applying dynamic port mappings: {e}")
            return False
