"""Mixin for standardized error handling and recovery."""

import re
import shlex
import subprocess
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Type

from panther.core.command_processor import masked_output
from panther.core.exceptions.fast_fail import (
    CertificateException,
    ConfigurationException,
    DependencyException,
    DockerComposeException,
    ErrorCategory,
    ErrorSeverity,
    IvyCompilationException,
    NetworkSetupException,
    PantherException,
    PortConflictException,
    ResourceExhaustionException,
    ServiceStartException,
    TimeoutCascadeException,
)
from panther.plugins.environments.network_environment.utils import first_error_line

# What docker says, in lower case, of a container that is not there
_NO_CONTAINER = "no such container"


class ContainerRemoval:
    """What is known of the removal of an environment's one container.

    An environment without a lifecycle manager gets one of these in its place
    when Docker does not remove its container. The environment's teardown and the
    test case then find the error, and the command that removes what is left,
    where they find those of a Docker Compose environment.
    """

    def __init__(self, container_name: str):
        """Start with no error.

        Args:
            container_name: The name of the environment's container.
        """
        self.container_name = container_name
        self.teardown_error: Optional[str] = None

    def removal_command(self) -> str:
        """Return the shell command that removes the container.

        Returns:
            The command, quoted for a shell.
        """
        return shlex.join(["docker", "rm", "-f", self.container_name])


class ErrorHandlerMixin:
    """Mixin providing standardized error handling and recovery mechanisms.

    This mixin eliminates duplicated error handling patterns across network environments.
    """

    def safe_docker_cleanup(self, container_name: Optional[str]) -> None:
        """Stop and remove an environment's container, and remove its image.

        All three commands are tried, whatever becomes of the one before, and
        nothing is raised. A container that Docker did not remove, because it
        refused or gave no answer in time, is a WARNING and is kept as the
        ``teardown_error`` of the environment's lifecycle manager, so that the
        teardown is told as failed. A container that was not stopped but then
        was removed is a WARNING only. A container that is not there is
        neither, and an image that was not removed is a DEBUG line, since
        another container may use it.

        Args:
            container_name: Name of the container to clean up; without one,
                nothing was started and nothing is run
        """
        # What an earlier clean-up kept says nothing about this one
        if isinstance(getattr(self, "lifecycle_manager", None), ContainerRemoval):
            self.lifecycle_manager = None
        if not container_name:
            self.logger.debug("No container to clean up: it was given no name")
            return

        cleanup_commands = [
            (["docker", "stop", container_name], "stop container"),
            (["docker", "rm", "--force", container_name], "remove container"),
            (["docker", "rmi", "--force", f"{container_name}:latest"], "remove image"),
        ]

        for command, description in cleanup_commands:
            self.logger.debug(f"Attempting to {description}: {container_name}")
            refusal = self._docker_refusal(command)
            if refusal is None:
                self.logger.debug(f"Successfully {description}")
            elif command[1] == "rmi" or _NO_CONTAINER in refusal.lower():
                self.logger.debug(f"docker did not {description}: {refusal}")
            else:
                verb = description.split()[0]
                error = (
                    f"docker did not {verb} the container '{container_name}': {refusal}"
                )
                self.logger.warning(error)
                if command[1] == "rm":
                    self._keep_removal_error(container_name, error)

    def _docker_refusal(self, command: List[str]) -> Optional[str]:
        """Run one docker command of a clean-up and say why it did not work.

        Args:
            command: The command and its arguments.

        Returns:
            None when the command worked; else one line, with no secret in it:
            docker's own error, or what kept docker from answering.
        """
        try:
            if hasattr(self, "execute_command"):
                result = self.execute_command(command, check=False, timeout=30)
            else:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                )
            if result.returncode == 0:
                return None
            # Masked before it is cut to a line: a secret may run over several
            said = masked_output(result.stderr or "")
            return first_error_line(
                SimpleNamespace(stderr=said, returncode=result.returncode)
            )
        except subprocess.TimeoutExpired as e:
            # Its own text prints the command
            return f"no answer within {e.timeout} s"
        except Exception as e:
            self.logger.debug(f"No answer of docker {command[1]}: {type(e).__name__}")
            lines = masked_output(str(e)).strip().splitlines()
            return lines[0] if lines else type(e).__name__

    def _keep_removal_error(self, container_name: str, error: str) -> None:
        """Keep the error of a removal where a teardown's error is looked for.

        Args:
            container_name: Name of the container that was not removed.
            error: What to tell of it.
        """
        manager = getattr(self, "lifecycle_manager", None)
        if manager is None:
            manager = self.lifecycle_manager = ContainerRemoval(container_name)
        known = getattr(manager, "teardown_error", None)
        manager.teardown_error = f"{known}; {error}" if known else error

    def ensure_cleanup_on_exit(self, cleanup_func: Callable) -> None:
        """Register a cleanup function to be called on exit.

        Args:
            cleanup_func: Function to call on exit
        """
        import atexit

        def wrapped_cleanup():
            try:
                cleanup_func()
            except Exception as e:
                self.logger.error(f"Exit cleanup failed: {e}")

        atexit.register(wrapped_cleanup)


class ErrorClassifier:
    """Classify subprocess errors and map them to appropriate PantherException types."""

    # Error patterns mapping to exception types and context extractors
    ERROR_PATTERNS = {
        # Port conflicts
        r".*address already in use.*": (
            PortConflictException,
            {"port": r":(\d+)", "service": r"service[_=](\w+)"},
        ),
        r".*bind.*failed.*port.*": (
            PortConflictException,
            {"port": r"port[_= ](\d+)", "service": None},
        ),
        # Disk space issues
        r".*no space left on device.*": (
            ResourceExhaustionException,
            {
                "resource_type": lambda m: "disk_space",
                "current_value": None,
                "threshold": None,
            },
        ),
        r".*insufficient disk space.*": (
            ResourceExhaustionException,
            {
                "resource_type": lambda m: "disk_space",
                "current_value": r"(\d+\.?\d*)\s*[GM]B",
                "threshold": None,
            },
        ),
        # Certificate issues
        r".*certificate.*failed.*": (
            CertificateException,
            {"cert_path": r"(?:cert|certificate)[_= ]([\/\w\-\.]+)", "error": None},
        ),
        r".*certificate.*expired.*": (
            CertificateException,
            {
                "cert_path": r"(?:cert|certificate)[_= ]([\/\w\-\.]+)",
                "error": lambda m: "Certificate expired",
            },
        ),
        r".*certificate.*not found.*": (
            CertificateException,
            {
                "cert_path": r"(?:cert|certificate)[_= ]([\/\w\-\.]+)",
                "error": lambda m: "Certificate not found",
            },
        ),
        # Ivy compilation
        r".*ivy.*compilation failed.*": (
            IvyCompilationException,
            {
                "test_name": r"test[_=](\w+)",
                "output": None,
                "exit_code": r"exit[_= ]code[_= ](\d+)",
            },
        ),
        r".*ivyc.*error.*": (
            IvyCompilationException,
            {"test_name": r"compiling[_= ](\w+)", "output": None, "exit_code": None},
        ),
        # Timeout issues
        r".*timeout.*exceeded.*": (
            TimeoutCascadeException,
            {"count": lambda m: 1, "services": r"service[_=](\w+)"},
        ),
        r".*operation timed out.*": (
            TimeoutCascadeException,
            {"count": lambda m: 1, "services": None},
        ),
        # Docker/container issues
        r".*docker.*daemon.*not.*running.*": (
            DockerComposeException,
            {
                "command": None,
                "returncode": lambda m: -1,
                "stdout": None,
                "stderr": lambda m: "Docker daemon not running",
            },
        ),
        r".*docker-compose.*failed.*": (
            DockerComposeException,
            {
                "command": r"command[_= ](.+)",
                "returncode": r"code[_= ](\d+)",
                "stdout": None,
                "stderr": None,
            },
        ),
        # Network setup issues
        r".*network.*setup.*failed.*": (
            NetworkSetupException,
            {"network_type": r"network[_= ]type[_= ](\w+)", "details": None},
        ),
        r".*failed to create network.*": (
            NetworkSetupException,
            {"network_type": lambda m: "docker", "details": None},
        ),
        # Service start issues
        r".*service.*failed to start.*": (
            ServiceStartException,
            {"service_name": r"service[_= ](\w+)"},
        ),
        r".*container.*failed to start.*": (
            ServiceStartException,
            {"service_name": r"container[_= ](\w+)"},
        ),
        # Configuration issues
        r".*invalid configuration.*": (
            ConfigurationException,
            {
                "config_file": r"file[_= ]([\/\w\-\.]+)",
                "field": r"field[_= ](\w+)",
                "validation_error": None,
            },
        ),
        r".*configuration.*not found.*": (
            ConfigurationException,
            {
                "config_file": r"file[_= ]([\/\w\-\.]+)",
                "field": None,
                "validation_error": lambda m: "Configuration file not found",
            },
        ),
        # Dependency issues
        r".*dependency.*not found.*": (
            DependencyException,
            {
                "dependency": r"dependency[_= ](\w+)",
                "required_version": r"version[_= ]([\d\.]+)",
                "found_version": lambda m: None,
            },
        ),
        r".*version.*mismatch.*": (
            DependencyException,
            {
                "dependency": r"package[_= ](\w+)",
                "required_version": r"required[_= ]([\d\.]+)",
                "found_version": r"found[_= ]([\d\.]+)",
            },
        ),
    }

    @classmethod
    def classify_error(
        cls,
        error_message: str,
        context: Optional[Dict[str, Any]] = None,
        command: Optional[str] = None,
        returncode: Optional[int] = None,
    ) -> Optional[PantherException]:
        """Classify an error message and return appropriate PantherException.

        Args:
            error_message: The error message to classify
            context: Additional context information
            command: The command that failed (if applicable)
            returncode: The return code (if applicable)

        Returns:
            Appropriate PantherException or None if no match found
        """
        context = context or {}

        # Normalize error message
        error_lower = error_message.lower()

        # Try to match against patterns
        for pattern, (exc_class, extractors) in cls.ERROR_PATTERNS.items():
            match = re.search(pattern, error_lower, re.IGNORECASE | re.DOTALL)
            if match:
                # Extract context from error message
                extracted = cls._extract_context(error_message, extractors, match)

                # Merge with provided context
                full_context = {**context, **extracted}

                # Add command and returncode if available
                if command:
                    full_context["command"] = command
                if returncode is not None:
                    full_context["returncode"] = returncode

                # Create appropriate exception
                return cls._create_exception(exc_class, error_message, full_context)

        return None

    @classmethod
    def _extract_context(
        cls, error_message: str, extractors: Dict[str, Any], match: re.Match
    ) -> Dict[str, Any]:
        """Extract context from error message using patterns or functions."""
        extracted = {}

        for key, extractor in extractors.items():
            if extractor is None:
                continue

            if callable(extractor):
                # Extractor is a function
                value = extractor(match)
                if value is not None:
                    extracted[key] = value
            else:
                # Extractor is a regex pattern
                pattern_match = re.search(extractor, error_message, re.IGNORECASE)
                if pattern_match:
                    extracted[key] = pattern_match.group(1)

        return extracted

    @classmethod
    def _create_exception(
        cls, exc_class: Type[PantherException], message: str, context: Dict[str, Any]
    ) -> PantherException:
        """Create the appropriate exception instance."""
        # Map exception classes to their required parameters
        if exc_class == DockerComposeException:
            return exc_class(
                message,
                context.get("command", ""),
                context.get("returncode", -1),
                context.get("stdout", ""),
                context.get("stderr", ""),
            )

        elif exc_class == PortConflictException:
            return exc_class(
                message, int(context.get("port", 0)), context.get("service", "unknown")
            )

        elif exc_class == ResourceExhaustionException:
            return exc_class(
                message,
                context.get("resource_type", "unknown"),
                float(context.get("current_value", 0)),
                float(context.get("threshold", 0)),
            )

        elif exc_class == CertificateException:
            return exc_class(
                message,
                context.get("cert_path", ""),
                context.get("error", "Unknown certificate error"),
            )

        elif exc_class == IvyCompilationException:
            return exc_class(
                message,
                context.get("test_name", ""),
                context.get("output", ""),
                int(context.get("exit_code", -1)),
            )

        elif exc_class == TimeoutCascadeException:
            services = context.get("services", "")
            if isinstance(services, str):
                services = [services] if services else []
            return exc_class(message, int(context.get("count", 1)), services)

        elif exc_class == NetworkSetupException:
            return exc_class(
                message,
                context.get("network_type", "unknown"),
                context.get("details", ""),
            )

        elif exc_class == ServiceStartException:
            return exc_class(message, context.get("service_name", "unknown"))

        elif exc_class == ConfigurationException:
            return exc_class(
                message,
                context.get("config_file", ""),
                context.get("field", ""),
                context.get("validation_error", ""),
            )

        elif exc_class == DependencyException:
            return exc_class(
                message,
                context.get("dependency", ""),
                context.get("required_version", ""),
                context.get("found_version"),
            )

        else:
            # Fallback for any other PantherException subclass
            return exc_class(
                message, ErrorSeverity.MEDIUM, ErrorCategory.COMMAND_EXECUTION, context
            )

    @classmethod
    def classify_subprocess_error(
        cls,
        error: subprocess.CalledProcessError,
        context: Optional[Dict[str, Any]] = None,
    ) -> PantherException:
        """Classify a subprocess.CalledProcessError into appropriate PantherException.

        Args:
            error: The subprocess error
            context: Additional context

        Returns:
            Appropriate PantherException
        """
        # Try stderr first, then stdout
        error_message = error.stderr or error.stdout or str(error)

        # Try to classify the error
        classified = cls.classify_error(
            error_message,
            context,
            " ".join(error.cmd) if isinstance(error.cmd, list) else str(error.cmd),
            error.returncode,
        )

        if classified:
            return classified

        # Default to DockerComposeException for docker-related commands
        cmd_str = " ".join(error.cmd) if isinstance(error.cmd, list) else str(error.cmd)
        if "docker" in cmd_str.lower():
            return DockerComposeException(
                f"Docker command failed: {error_message}",
                cmd_str,
                error.returncode,
                error.stdout or "",
                error.stderr or "",
            )

        # Generic service start exception for other failures
        return ServiceStartException(
            f"Command failed: {error_message}", context.get("service_name", "unknown")
        )
