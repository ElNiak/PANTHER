"""Docker Compose Lifecycle Management Module for PANTHER framework.

This module provides lifecycle management functionality for Docker Compose environments,
including service deployment, monitoring, and cleanup operations.
"""

import logging
import os
import re
import shlex
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Collection, Dict, List, Optional, Tuple

import yaml

from panther.config.core.utils.sensitive_keys import (
    is_sensitive_key,
    secret_bearing_names,
)
from panther.core.command_processor import masked_command_text
from panther.plugins.environments.network_environment.mixins import (
    StatusMonitorMixin,
    SubprocessExecutorMixin,
)
from panther.plugins.environments.network_environment.mixins.subprocess_executor import (  # noqa: E501
    CommandResult,
)
from panther.plugins.environments.network_environment.root_containers import (
    HandBack,
    short_error,
)
from panther.plugins.environments.network_environment.utils import (
    NetworkEnvironmentUtils,
    RemovedResourceCounts,
    first_error_line,
)
from panther.plugins.services.services_interface import IServiceManager

# Shown in a log line in place of a secret's value, as the services' own
# environment lines show it.
_MASKED_VALUE = "<masked>"

# The most seconds one container check of the teardown's wait may take
_CONTAINER_CHECK_SECONDS = 10
# The seconds between two passes of that wait
_CLEANUP_POLL_SECONDS = 2


# A name that a variable's value refers to, as service_environment.jinja reads
# it: $NAME or ${NAME...}, where $$ is one dollar and refers to nothing
_NAMED = re.compile(r"\$\$|\$(?:\{[#!]?)?([A-Za-z_][A-Za-z0-9_]*)")


# What chooses the Docker server a docker command talks to, and how it connects
_DOCKER_SERVER_VARIABLES = (
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
)


def _launch_environment(service_env_vars: Dict[str, Any]) -> Dict[str, Any]:
    """Return the environment that ``docker compose up`` runs with.

    It is the host's with the services' variables over it, from which Docker
    Compose reads the $NAME references of its file. The docker program itself
    keeps the host's settings and server: a service's variables that would
    change these do not count here. HOME does, for a $HOME in the file: docker
    reads DOCKER_CONFIG first, so that one names the host's settings folder.

    Args:
        service_env_vars: The variables worked out from all services.

    Returns:
        A new mapping; ``os.environ`` is only read.
    """
    environment = {**os.environ, **service_env_vars}
    for name in _DOCKER_SERVER_VARIABLES:
        if name in os.environ:
            environment[name] = os.environ[name]
        else:
            environment.pop(name, None)
    if "HOME" in service_env_vars or "DOCKER_CONFIG" in service_env_vars:
        home = os.path.expanduser("~")
        if os.environ.get("HOME") == "":
            # docker takes an empty HOME for none, and then asks for the account's
            with suppress(ImportError, KeyError):
                import pwd

                home = pwd.getpwuid(os.getuid()).pw_dir
        environment["DOCKER_CONFIG"] = os.environ.get("DOCKER_CONFIG") or (
            os.path.join(home, ".docker")
        )
    return environment


def _leads_back_to_itself(name: str, environment: Dict[str, Any]) -> bool:
    """Return whether a variable's value leads to its own name again."""
    behind = [name]
    # The list grows while the loop reads it, by names it does not hold yet
    for other in behind:
        for further in _NAMED.findall(str(environment.get(other, ""))):
            if further == name:
                return True
            if further and further not in behind:
                behind.append(further)
    return False


def _loggable_value(key: Any, value: Any, derived: Collection[str] = ()) -> Any:
    """Return a variable's value as a log line shows it: masked when secret.

    A sensitive or derived variable's value is hidden whole. In any other, such
    as a command's options, only the secrets that a command's mask finds are.
    """
    if is_sensitive_key(key) or key in derived:
        return _MASKED_VALUE
    return masked_command_text(value)


class DockerComposeLifecycleManager:
    """Manages the complete lifecycle of Docker Compose services.

    This class handles:
    - Service deployment and startup
    - Health monitoring and readiness checks
    - Background monitoring processes
    - Service teardown and cleanup
    """

    def __init__(
        self,
        services_managers: List[IServiceManager],
        network_name: str,
        config_file_path: Path,
        output_dir: Path,
        timeout: int,
        docker_executor: Optional[SubprocessExecutorMixin] = None,
        status_monitor: Optional[StatusMonitorMixin] = None,
        port_manager: Optional[Any] = None,
        output_manager: Optional[Any] = None,
        logger: Optional[logging.Logger] = None,
        sweep_by_prefix: bool = True,
    ):
        """Initialize the lifecycle manager.

        Args:
            services_managers: List of service managers to manage
            network_name: Docker network name for service communication
            config_file_path: Path to Docker Compose configuration file
            output_dir: Base output directory for logs and files
            timeout: Timeout for service operations in seconds
            docker_executor: Docker command executor for container operations
            status_monitor: Status monitoring mixin for health checks
            port_manager: Port management for cleanup verification
            output_manager: Output management for service registration
            logger: Logger instance for lifecycle operations
            sweep_by_prefix: Whether teardown also removes the containers,
                volumes and networks whose project label is ``network_name``,
                and the images PANTHER built under exactly that name. False
                when the name is one the user chose, which another run or one
                of PANTHER's images may have too.
        """
        self.services_managers = services_managers
        self.network_name = network_name
        self.sweep_by_prefix = sweep_by_prefix
        self.config_file_path = config_file_path
        self.output_dir = output_dir
        self.timeout = timeout
        self.docker_executor = docker_executor
        self.status_monitor = status_monitor
        self.port_manager = port_manager
        self.output_manager = output_manager
        self.logger = logger or logging.getLogger(self.__class__.__name__)

        # Background monitoring state
        self.background_monitor = None

        # Why the last teardown failed, on one line; None when it did not
        self.teardown_error: Optional[str] = None
        # Kept for the test: it knows the container a cut hand-back left
        self._hand_back = HandBack(self.logger)
        # The environment of the last docker compose up, None before the first
        self._up_environment: Optional[Dict[str, Any]] = None

    def extract_service_environment_variables(self) -> Dict[str, Any]:
        """Extract and process environment variables from all service managers.

        Returns:
            Dictionary of environment variables processed from all services
        """
        self.logger.debug("Extracting environment variables from all services")

        all_env_vars = {}

        # First, collect all raw environment variables that need to be resolved
        raw_env_vars = {}

        for service in self.services_managers:
            service_name = service.service_name
            # Get environment variables from service.environments (set by _load_version_environment_variables)
            raw_env_vars = self.collect_service_environment_variables(
                raw_env_vars, service, service_name
            )

        # Now resolve variable references in the collected environment variables
        # This handles cases like IVY_DIR=$SOURCE_DIR/panther_ivy
        resolved_env_vars = self._resolve_environment_variables(raw_env_vars)

        # Add to final environment variables
        all_env_vars |= resolved_env_vars

        # Add common environment variables
        all_env_vars.update(
            {
                "COMPOSE_PROJECT_NAME": self.network_name,
                "COMPOSE_FILE": str(self.config_file_path),
                "OUTPUT_DIR": str(self.output_dir),
                # For the UID and GID entries of the Compose file; they map no user
                "UID": str(os.getuid()) if hasattr(os, "getuid") else "0",
                "GID": str(os.getgid()) if hasattr(os, "getgid") else "0",
            }
        )
        self.logger.info(
            f"Extracted and resolved {len(all_env_vars)} total environment variables"
        )
        return all_env_vars

    def collect_service_environment_variables(
        self,
        raw_env_vars: Dict[str, str],
        service: IServiceManager,
        service_name: str,
    ) -> Dict[str, str]:
        """Add one service's environment variables to ``raw_env_vars``.

        The variables are those of the service's ``environments``. A service
        that has ``adapt_environment_paths`` first gets a copy of them to adapt,
        whose names and values are then merged into ``environments``. When the
        adaptation raises, a WARNING says so and ``environments`` stays as it
        was.

        A PATH that leads back to itself, such as ``$PATH:/my/tools``, is not
        added: only its container has the value it starts from, and the docker
        command, which gets the collected variables, keeps the host's PATH.

        Args:
            raw_env_vars: The variables collected so far, updated in place.
            service: The service manager whose variables are read.
            service_name: The service's name, for the log lines.

        Returns:
            ``raw_env_vars``, with the service's variables as strings.
        """
        # CRITICAL: Call adapt_environment_paths before collecting variables
        # This ensures template variables like IS_APT_PATH are properly set
        if hasattr(service, "adapt_environment_paths"):
            # Determine architecture mode from service configuration
            use_system_models = self._determine_architecture_mode(service)
            self.logger.debug(
                f"Calling adapt_environment_paths for {service_name} with use_system_models={use_system_models}"
            )

            # Get current environment variables to pass to adaptation
            service_env_vars = {}
            if getattr(service, "environments", None):
                service_env_vars.update(service.environments)

            # Call the service's path adaptation method
            try:
                service.adapt_environment_paths(service_env_vars, use_system_models)
                self.logger.debug(
                    f"Successfully adapted environment paths for {service_name}"
                )

                # Update the service's environment variables with adapted values
                if getattr(service, "environments", None) is None:
                    service.environments = service_env_vars
                else:
                    service.environments.update(service_env_vars)

            except Exception as e:
                self.logger.warning(
                    f"Failed to adapt environment paths for {service_name}: {e}"
                )

        # Now collect the environment variables (potentially adapted)
        if getattr(service, "environments", None):
            service_env = service.environments
            self.logger.debug(
                f"Service {service_name} has {len(service_env)} environment variables from environments"
            )
            # Collect all environment variables from this service
            for key, value in service_env.items():
                if key == "PATH" and _leads_back_to_itself(key, service_env):
                    continue
                # Convert all values to strings (subprocess requires string env vars)
                raw_env_vars[key] = str(value)
                self.logger.debug(
                    f"Collected env var {key}={_loggable_value(key, value)} "
                    f"from service {service_name}"
                )

        else:
            self.logger.debug(f"Service {service_name} has no environment variables")
        return raw_env_vars

    def _determine_architecture_mode(self, service) -> bool:
        """Determine whether to use system models (APT architecture).

        The answer comes from the service's configuration.

        Args:
            service: Service manager instance

        Returns:
            bool: True for APT architecture, False for individual protocol architecture
        """
        # Check if service has explicit configuration for architecture mode
        if hasattr(service, "use_system_models"):
            return service.use_system_models

        # Check service configuration for APT indicators
        if hasattr(service, "service_config_to_test"):
            config = service.service_config_to_test

            # Look for APT-related configuration keys
            if hasattr(config, "use_apt_protocols") and config.use_apt_protocols:
                return True
            if hasattr(config, "protocol_path") and "apt/apt_protocols" in str(
                config.protocol_path
            ):
                return True

        # Check environment variables for APT indicators
        env_vars = getattr(service, "environments", None) or {}

        # Look for APT path indicators in environment
        for key, value in env_vars.items():
            if isinstance(value, str):
                if "apt/apt_protocols" in value or "apt_protocols" in value:
                    return True

        # Default to individual protocol architecture (non-APT)
        self.logger.debug(
            f"No APT indicators found for {service.service_name}, using individual protocol architecture"
        )
        return False

    def _resolve_environment_variables(
        self, env_vars: Dict[str, str]
    ) -> Dict[str, str]:
        """Resolve variable references in environment variables.

        Args:
            env_vars: Dictionary of environment variables with potential references

        Returns:
            Dictionary with resolved environment variables
        """
        resolved = {}
        max_iterations = 10  # Prevent infinite loops

        # Start with a copy of the input
        working_vars = env_vars.copy()

        # Add some base variables that don't have references - these are defaults
        base_vars = {
            "SOURCE_DIR": "/opt",
            "ROOTPATH": "/opt",
            "MODEL_TYPE": "protocol",
            # TODO: This version should be resolved dynamically rather than hardcoded
            "PYTHON_IVY_DIR": "/root/.pyenv/versions/3.10.12/lib/python3.10/site-packages/panther_ms_ivy-1.10.1-py3.10-linux-x86_64.egg/ivy/",
        }

        # Update working vars with base values if not already set
        for key, value in base_vars.items():
            if key not in working_vars:
                working_vars[key] = value

        # Handle self-referencing variables by replacing them with defaults
        for key, value in working_vars.items():
            if isinstance(value, str) and value in [f"${key}", f"${{{key}}}"]:
                if key in base_vars:
                    working_vars[key] = base_vars[key]
                    self.logger.debug(
                        f"Resolved self-referencing variable {key}: {value} -> {base_vars[key]}"
                    )

        # Keys whose value takes in a secret, from a sensitive key or from another
        # such key: the log lines mask their values too.
        secret_bearing = secret_bearing_names(working_vars.items())

        # Resolve standard variables iteratively
        for iteration in range(max_iterations):
            changed = False

            for key, value in working_vars.items():
                if isinstance(value, str) and "$" in value:
                    # Skip Docker-specific variables that should be preserved
                    if (
                        value in ["${UID}", "${GID}"]
                        or value.startswith("$LD_LIBRARY_PATH:")
                        or value.startswith("$IVY_INCLUDE_PATH:")
                        or value.startswith("$PATH:")
                        or value.startswith("$PYTHONPATH:")
                    ):
                        continue

                    # Try to resolve variable references
                    new_value = value

                    # Replace known variables using both working_vars and base_vars
                    all_vars = {**base_vars, **working_vars}
                    for var_name, var_value in all_vars.items():
                        if isinstance(var_value, str) and "$" not in var_value:
                            # Only use resolved values for substitution
                            replaced = new_value.replace(f"${var_name}", var_value)
                            replaced = replaced.replace(f"${{{var_name}}}", var_value)
                            # A name that starts a longer one is replaced there
                            # too, as $DSN is in $DSN_HOST
                            if replaced != new_value and (
                                is_sensitive_key(var_name) or var_name in secret_bearing
                            ):
                                secret_bearing.add(key)
                            new_value = replaced

                    if new_value != value:
                        working_vars[key] = new_value
                        changed = True
                        self.logger.debug(
                            f"Resolved {key}: "
                            f"{_loggable_value(key, value, secret_bearing)} -> "
                            f"{_loggable_value(key, new_value, secret_bearing)}"
                        )

            if not changed:
                # No more changes, we're done
                break

        # Copy all resolved variables to output
        resolved |= working_vars

        # Log any remaining unresolved variables (except special cases)
        unresolved_count = 0
        for key, value in resolved.items():
            if isinstance(value, str) and "$" in value:
                # Check if it's a special case that should be preserved
                if (
                    value.startswith("$LD_LIBRARY_PATH:")
                    or value.startswith("$IVY_INCLUDE_PATH:")
                    or value.startswith("$PYTHONPATH:")
                    or value.startswith("$PATH:")
                    or value in ["${UID}", "${GID}"]
                ):
                    # These are variables that Docker should handle
                    self.logger.debug(
                        "Preserving Docker/system variable "
                        f"{key}={_loggable_value(key, value, secret_bearing)}"
                    )
                else:
                    self.logger.warning(
                        "Could not fully resolve environment variable "
                        f"{key}={_loggable_value(key, value, secret_bearing)}"
                    )
                    unresolved_count += 1

        if unresolved_count > 0:
            self.logger.warning(
                f"Failed to resolve {unresolved_count} environment variables"
            )
        else:
            self.logger.debug("All environment variables resolved successfully")

        return resolved

    def _pre_launch_cleanup(self) -> None:
        """Clean up stale Docker resources before launching new services.

        Runs ``docker compose down -v --remove-orphans`` to remove leftover
        containers, networks, and volumes from a previous crashed run; the
        volumes stay when only ``_take_down``'s second try succeeds under a
        ``network_name`` the user set.  Failures
        are expected when there is nothing to clean up and are logged at debug
        level only.
        """
        self.logger.info("Pre-launch cleanup: removing stale Docker resources")
        try:
            self._take_down(timeout=30)
            self.logger.info("Pre-launch cleanup completed")
        except Exception as e:
            error_str = str(e).lower()
            if "not found" in error_str or "no such" in error_str:
                self.logger.debug("Pre-launch cleanup (no previous run): %s", e)
            else:
                self.logger.warning(
                    "Pre-launch cleanup error (may cause resource conflicts): %s",
                    e,
                )

    def launch_services(self) -> None:
        """Launch Docker Compose services with extracted environment variables."""
        self.logger.info("Launching Docker Compose services")

        if not self.docker_executor:
            raise RuntimeError("Docker executor not available for service launch")

        # Clean up stale resources from any previous crashed run
        self._pre_launch_cleanup()

        # Extract environment variables for the Docker Compose execution
        # Start with current environment to preserve PATH and other system variables,
        # and add service-specific environment variables
        env_vars = _launch_environment(self.extract_service_environment_variables())
        self._up_environment = env_vars

        compose_args = [
            "docker",
            "compose",
            "-f",
            str(self.config_file_path),
            "up",
            "-d",
        ]
        self.logger.info(f"Docker Compose config file path: {self.config_file_path}")
        self.logger.info(f"Docker Compose args: {compose_args}")
        try:
            self.launch_docker_compose(compose_args, env_vars)
        except Exception as e:
            self.logger.error(f"Error launching Docker Compose services: {e}")
            raise

    def launch_docker_compose(self, compose_args: List[str], env_vars: Dict[str, str]):
        """Run the Docker Compose command, logging to the output directory.

        Args:
            compose_args: The Docker Compose command, as a list of arguments.
            env_vars: The environment the command runs with.
        """
        # Debug log output_dir
        self.logger.debug(
            f"output_dir type: {type(self.output_dir)}, value: {self.output_dir}"
        )
        # Ensure output_dir is a Path object
        if not isinstance(self.output_dir, Path):
            self.logger.error(
                f"output_dir is not a Path object: {type(self.output_dir)}"
            )
            self.output_dir = Path(str(self.output_dir))

        # Prepare log file paths
        stdout_file = str(self.output_dir / "logs" / "docker_compose_up.stdout.log")
        stderr_file = str(self.output_dir / "logs" / "docker_compose_up.stderr.log")

        self.logger.debug(f"stdout_file: {stdout_file}")
        self.logger.debug(f"stderr_file: {stderr_file}")

        # Build complete command as list

        self.logger.info(f"Executing Docker Compose command: {' '.join(compose_args)}")
        self.logger.info(f"With environment variables: {list(env_vars.keys())}")
        self.logger.info(f"Current working directory: {os.getcwd()}")

        # Start Docker Compose
        self.docker_executor.execute_with_logging(
            command=compose_args,
            stdout_file=stdout_file,
            stderr_file=stderr_file,
            timeout=self.timeout,
            env=env_vars,
        )

    def teardown_services(self) -> None:
        """Tear down Docker Compose services and clean up resources.

        Once ``docker compose down`` has run, or has failed, the files the
        containers wrote are handed to the user who runs PANTHER (see
        ``hand_files_back``); a ``down`` that Ctrl-C ends starts no container
        for that. ``teardown_error`` then says why the teardown failed: a step
        raised, or containers remained, or could not be checked, when the wait
        for them ended. It is None when none of these happened.
        """
        self.teardown_error = None
        self.logger.info("Tearing down Docker Compose services")

        if not self.docker_executor:
            self.logger.warning("No docker executor available for teardown")
            return

        try:
            # Stop and remove containers, networks, and volumes
            try:
                self.stop_docker_services()
            except Exception as e:
                # Kept first: an interrupt may end the hand-back
                self._add_teardown_error(short_error(e))
                self.hand_files_back()
                raise
            # Before the sweep, which removes images: this one runs one
            self.hand_files_back()

            # Clean up any remaining Docker resources
            if self.sweep_by_prefix:
                try:
                    removed = NetworkEnvironmentUtils.cleanup_docker_resources(
                        prefix=self.network_name,
                        remove_volumes=True,
                        remove_networks=True,
                    )
                    # The sweep logs each kind it could not clean at WARNING.
                    if (
                        isinstance(removed, RemovedResourceCounts)
                        and removed.failed_kinds
                    ):
                        self.logger.debug(
                            "Docker resource cleanup failed for: %s",
                            ", ".join(removed.failed_kinds),
                        )
                    else:
                        self.logger.info("Docker resources cleaned up")
                except Exception as e:
                    self._add_teardown_error(short_error(e))
                    self.logger.warning(f"Error during Docker resource cleanup: {e}")
            else:
                self.logger.info(
                    "Skipping the Docker resource sweep: project '%s' "
                    "is a configured network_name; compose down removes its "
                    "containers and networks",
                    self.network_name,
                )

            # Wait for complete cleanup
            self.wait_for_cleanup()

        except Exception as e:
            error = short_error(e)
            # The error of a failed down is kept already
            if error != self.teardown_error:
                self._add_teardown_error(error)
            self.logger.error(f"Error during service teardown: {e}")
            raise

    def _add_teardown_error(self, error: str) -> None:
        """Add an error to those the running teardown already met."""
        known = self.teardown_error
        self.teardown_error = f"{known}; {error}" if known else error

    def _down_args(self) -> List[str]:
        """Return the docker arguments that take the whole project down."""
        return [
            "compose",
            "-f",
            str(self.config_file_path),
            "-p",
            self.network_name,
            "down",
            "-v",
            "--remove-orphans",
        ]

    def _down_environment(self) -> Dict[str, Any]:
        """Return the environment of the commands that read the file to take it down.

        Docker Compose reads the $NAME references of its file for these too, so
        they get what ``docker compose up`` got: without it a mount $DATA:/z has
        no host part, and Docker Compose refuses the file. Some versions then go
        on by COMPOSE_PROJECT_NAME, also with ``-p``: an empty one stops them,
        and what follows is ``_take_down``'s to say. docker is looked up in the
        host's PATH, also after a launch that failed for a service's.
        """
        environment = {**(self._up_environment or os.environ)}
        environment["COMPOSE_PROJECT_NAME"] = ""
        if "PATH" in os.environ:
            environment["PATH"] = os.environ["PATH"]
        return environment

    def _down_by_name_args(self) -> List[str]:
        """Return the docker arguments that take the project down without its file.

        Docker Compose then goes by the labels of the project's containers,
        networks and volumes. A compose file or ``.env`` of the user's in the
        working folder, or in one above it, must not count: the project folder
        is the root, which has none above it.

        ``-v`` then takes every volume of the project, not only the file's, so
        it is left out for a name the user chose: a project of their own may
        have it too.
        """
        volumes = ["-v"] if self.sweep_by_prefix else []
        return [
            "compose",
            "--project-directory",
            os.path.abspath(os.sep),
            "-p",
            self.network_name,
            "down",
            *volumes,
            "--remove-orphans",
        ]

    def _down_by_name_variables(self) -> Dict[str, str]:
        """Return what a down without the file needs besides the host's variables.

        An empty COMPOSE_FILE names no file, and unlike a missing one it also
        keeps a ``.env`` from naming one.
        """
        return {"COMPOSE_PROJECT_NAME": self.network_name, "COMPOSE_FILE": ""}

    def _take_down(self, timeout: float) -> CommandResult:
        """Take the project down, by its name alone when that fails with its file.

        Docker Compose can refuse the file, as before a launch, when a mount
        needs a service's variable, and docker can refuse such a variable. The
        second try needs neither.

        Args:
            timeout: The seconds each of the two tries may take.

        Returns:
            The result of the try that succeeded.

        Raises:
            DockerComposeException: If the second try fails too.
            OSError: If docker cannot be started for the second try either.
            subprocess.TimeoutExpired: If a try takes too long; the first is
                then not followed by a second.
        """
        try:
            result = self.docker_executor.execute_docker_command(
                docker_args=self._down_args(),
                timeout=timeout,
                check=False,
                env=self._down_environment(),
            )
            if result.returncode == 0:
                return result
            where = ", see logs/docker_compose.stderr.log"
        except (ValueError, OSError):
            # docker did not start, as with a variable no program can be given or
            # one too large; the executor logged why, and there is no output
            where = ""
        # Without the reason: it can hold the value of a service's variable
        self.logger.info(
            "docker compose down failed with the test's file%s; trying again by "
            "the project's name%s",
            where,
            "" if self.sweep_by_prefix else ", which leaves the project's volumes",
        )
        return self.docker_executor.execute_docker_command(
            docker_args=self._down_by_name_args(),
            timeout=timeout,
            env={**os.environ, **self._down_by_name_variables()},
        )

    def removal_command(self) -> str:
        """Return the shell command that removes what a failed teardown left.

        Returns:
            The teardown's own two ``docker compose down``, quoted for a shell:
            the second runs when the first fails, as it does when Docker Compose
            cannot read the file without the services' variables. They reach
            this project's resources only, not a container of another run that
            has a service's name.
        """
        by_name = [f"{k}={v}" for k, v in self._down_by_name_variables().items()]
        return " || ".join(
            shlex.join(words)
            for words in (
                ["env", "COMPOSE_PROJECT_NAME=", "docker", *self._down_args()],
                ["env", *by_name, "docker", *self._down_by_name_args()],
            )
        )

    def hand_files_back(self) -> None:
        """Give the files the containers wrote to the user who runs PANTHER.

        On native Linux a container's files under the mounted ``logs/`` and
        ``ticket/`` belong to root. A short container of the run's own image
        gives every entry of both folders to the owner of ``logs/``; it changes
        owners only, though Linux clears set-user-ID bits and file capabilities
        with them. It does not run when every entry is already the user's, as
        under Docker Desktop, nor when root runs PANTHER. A ``ticket/`` that is
        missing or a link is left out; when ``logs/`` is, or is another user's,
        no owner can be read from it and nothing is handed back. A hand-back
        that was needed and failed is one WARNING: it is neither raised nor
        kept as ``teardown_error``.
        """
        self._hand_back.run(
            f"{self.network_name}-hand-back",
            Path(self.output_dir),
            ("logs", "ticket"),
            self._image_to_run,
        )

    def _image_to_run(self) -> Tuple[str, Optional[str]]:
        """Return the first image that the rendered Compose file names.

        Returns:
            The image, and the platform its service gives it, None for none.

        Raises:
            RuntimeError: If the file names no service, or none with an image.
        """
        text = Path(self.config_file_path).read_text(encoding="utf-8")
        compose = yaml.safe_load(text)
        services = compose.get("services") if isinstance(compose, dict) else None
        for service in services.values() if isinstance(services, dict) else ():
            image = service.get("image") if isinstance(service, dict) else None
            if isinstance(image, str) and image:
                platform = service.get("platform")
                return image, platform if isinstance(platform, str) else None
        raise RuntimeError("the Compose file names no image to run")

    def stop_docker_services(self):
        """Kill the project's containers, then take the project down.

        ``compose down -v --remove-orphans`` removes the project's containers,
        networks and volumes. The volumes stay when it fails with the file and
        the user set the ``network_name`` (see ``_down_by_name_args``).
        """
        if hasattr(self.docker_executor, "execute_docker_command"):
            # Force-kill containers first to avoid hanging on graceful shutdown
            try:
                kill_args = [
                    "compose",
                    "-f",
                    str(self.config_file_path),
                    "-p",
                    self.network_name,
                    "kill",
                ]
                self.docker_executor.execute_docker_command(
                    docker_args=kill_args,
                    timeout=30,
                    env=self._down_environment(),
                )
                self.logger.debug("Docker Compose containers killed")
            except subprocess.CalledProcessError as e:
                self.logger.debug(
                    f"Docker Compose kill (expected if no containers running): {e}"
                )
            except Exception as e:
                self.logger.warning(f"Unexpected error during Docker Compose kill: {e}")

            # Then clean removal of containers, networks, and volumes
            result = self._take_down(timeout=self.timeout)
            self.logger.debug(f"Docker Compose services stopped - {result}")
        else:
            self.logger.warning("Cannot execute docker compose down command")

    def wait_for_cleanup(self, timeout: int = 30) -> None:
        """Wait for complete container cleanup and port release.

        The wait ends when the latest check of every service found no
        container and the ports are free. A check that fails or hangs does not
        count as no container: the service is checked again until the time
        runs out. Each ``docker ps`` may take 10 seconds, or the time left in
        whole seconds when that is less, but never less than one.

        A timed-out wait logs a warning. It names the containers still present
        when they were last seen, then the other services whose latest check
        failed, each with its error, and those it had no time to check. When
        it names any of these, ``teardown_error`` keeps the warning's text;
        ports that are still in use, alone, do not count as a failed teardown.

        Args:
            timeout: Maximum time to wait for cleanup in seconds
        """
        self.logger.info(f"Waiting for complete cleanup (timeout: {timeout}s)")

        if not self.docker_executor:
            self.logger.warning("No docker executor available for cleanup verification")
            return

        start_time = time.time()
        service_names = [service.service_name for service in self.services_managers]
        # Whether each service's container was there when it was last read
        present: Dict[str, bool] = {}
        # The error of each service whose latest check failed
        errors: Dict[str, str] = {}

        while time.time() - start_time < timeout:
            # Check if any containers from our services still exist
            for service_name in service_names:
                time_left = timeout - (time.time() - start_time)
                if time_left <= 0:
                    break
                try:
                    # Check for a container with this service name
                    present[service_name] = self.check_container_existence(
                        service_name,
                        timeout=max(1, min(_CONTAINER_CHECK_SECONDS, int(time_left))),
                    )
                    errors.pop(service_name, None)
                except Exception as e:
                    errors[service_name] = short_error(e)
                    self.logger.debug(
                        f"Error checking container cleanup for {service_name}: {e}"
                    )
            all_gone = not errors and all(
                present.get(name) is False for name in service_names
            )
            if all_gone and self.check_ports_status():
                self.logger.info("Cleanup completed successfully")
                return

            # Wait before the next check, but never past the timeout; a check
            # that overran it leaves less than no time
            time_left = timeout - (time.time() - start_time)
            time.sleep(max(0, min(_CLEANUP_POLL_SECONDS, time_left)))

        message = f"Cleanup verification timed out after {timeout} seconds"
        remaining = [name for name in service_names if present.get(name)]
        unchecked = [
            f"{name} ({errors[name]})"
            for name in service_names
            if name in errors and name not in remaining
        ]
        unreached = [
            name for name in service_names if name not in present and name not in errors
        ]
        if remaining:
            message += f"; containers still present: {', '.join(remaining)}"
        if unchecked:
            message += f"; could not check: {', '.join(unchecked)}"
        if unreached:
            message += f"; not checked in time: {', '.join(unreached)}"
        if remaining or unchecked or unreached:
            self._add_teardown_error(message)
        self.logger.warning(message)

    def check_ports_status(self) -> bool:
        """Check whether the services' ports are released.

        Returns:
            False if the port manager reports a port still in use, else True.
        """
        all_cleaned: bool = True
        self.logger.debug("Checking if all ports are released")
        if self.port_manager and hasattr(self.port_manager, "verify_ports_released"):
            try:
                if not self.port_manager.verify_ports_released(self.services_managers):
                    self.logger.debug("Some ports are still in use")
                    all_cleaned = False
            except Exception as e:
                self.logger.debug(f"Error checking port cleanup: {e}")
        self.logger.debug(f"Port cleanup status: {all_cleaned}")
        return all_cleaned

    def check_container_existence(
        self, service_name: str, timeout: int = _CONTAINER_CHECK_SECONDS
    ) -> bool:
        """Return whether a container named ``service_name`` still exists.

        The name is matched whole: a container whose name only contains
        ``service_name`` is not counted. The Compose file names each service's
        container after the service.

        Args:
            service_name: The service whose container is looked for.
            timeout: The most seconds ``docker ps`` may take.

        Returns:
            True if ``docker ps -a`` lists a container of that name, else False.

        Raises:
            RuntimeError: If ``docker ps`` exits with an error status; the text
                is docker's first error line, or that status when there is none.
            subprocess.TimeoutExpired: If ``docker ps`` takes longer than
                ``timeout``.
        """
        docker_args = [
            "ps",
            "-a",
            "--filter",
            f"name=^{service_name}$",
            "--format",
            "{{.Names}}",
        ]

        executor = self.docker_executor
        if executor is None or not hasattr(executor, "execute_docker_command"):
            return False
        result = executor.execute_docker_command(
            docker_args=docker_args, timeout=timeout, check=False
        )
        returncode = getattr(result, "returncode", None)
        if isinstance(returncode, int) and returncode != 0:
            raise RuntimeError(first_error_line(result))
        listed = result if isinstance(result, str) else getattr(result, "stdout", None)
        if isinstance(listed, str) and service_name in listed.split():
            self.logger.debug(f"Container {service_name} still exists")
            return True
        return False

    def _register_service_outputs(self) -> None:
        """Register service outputs with the output collection system."""
        if not self.output_manager:
            self.logger.debug(
                "No output manager available for service output registration"
            )
            return

        try:
            # Check if output manager has registration capability
            if hasattr(self.output_manager, "perform_final_output_registration"):
                # This will be handled by the output manager's registration process
                self.logger.debug(
                    "Output registration will be handled by output manager"
                )
            else:
                self.logger.debug(
                    "Output manager does not support service registration"
                )

        except Exception as e:
            self.logger.warning(f"Error during service output registration: {e}")

    def stop_background_monitoring(self) -> None:
        """Stop background monitoring if active."""
        if self.background_monitor:
            self.logger.info("Stopping background monitoring...")
            try:
                if hasattr(self.background_monitor, "stop_monitoring"):
                    self.background_monitor.stop_monitoring()
                self.background_monitor = None
                self.logger.info("Background monitoring stopped")
            except Exception as e:
                self.logger.warning(f"Error stopping background monitoring: {e}")

    def get_service_status(self) -> Dict[str, bool]:
        """Get the current status of all managed services.

        Returns:
            Dictionary mapping service names to their ready status
        """
        status = {}
        for service in self.services_managers:
            service_name = service.service_name
            status[service_name] = self.is_service_ready(service_name)
        return status
