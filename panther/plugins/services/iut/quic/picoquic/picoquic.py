"""Refactored PicoQUIC service manager using base classes."""

import posixpath
import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from panther.config.core.models import ProtocolConfig, ProtocolRole
from panther.config.core.models.service import ServiceConfig
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.core.exceptions.error_handler_mixin import ErrorHandlerMixin
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.services.base.quic_service_base import BaseQUICServiceManager
from panther.plugins.services.iut.iut_event_mixin import IUTManagerEventMixin
from panther.plugins.services.iut.iut_service_manager_mixin import (
    IUTServiceManagerMixin,
)

if TYPE_CHECKING:
    from panther.core.test_cases.test_interface_impl import ITestCase
    from panther.plugins.plugin_manager import PluginManager

# The binary of the rfc9000 version config's server and client blocks, which
# the image builds in /opt/picoquic.
_DEFAULT_BINARY: Dict[str, str] = {"dir": "/opt/picoquic", "name": "./picoquicdemo"}

# The ALPN of the rfc9000 version config's server and client blocks.
_DEFAULT_ALPN = "hq-interop"

# The ticket file option of the rfc9000 version config's client block.
_DEFAULT_TICKET_FILE: Dict[str, str] = {"param": "-T", "file": "/opt/ticket/ticket.key"}

# The shell characters a binary directory or name, or an ALPN, may not hold
# (see _is_path_text): quotes, the backslash, the dollar sign and the backquote.
_SHELL_CHARACTERS = frozenset("'\"\\$`")


def _is_path_text(value: Any) -> bool:
    """Return whether a role block's binary directory or name, or an ALPN, is usable.

    The run command is split into shell words with shlex, so a space, a tab,
    a carriage return or a line feed in the binary's path would split it into
    a path and arguments, and an ALPN into several arguments. Any other
    whitespace (str.isspace, such as U+00A0) is no word boundary for shlex,
    but the path or the ALPN may not hold it either. A single or double quote
    or a backslash would be read by shlex, and the entrypoint puts the working
    directory inside a double-quoted cd, where a double quote ends the word
    and a dollar sign or a backquote expands. The ALPN never enters that cd:
    it goes into the entrypoint's double-quoted FULL_CMD assignment, which
    escapes a backslash, a double quote and a backquote but still expands a
    dollar sign, even inside single quotes.

    Args:
        value: The ``binary.dir`` or ``binary.name`` read from a role block,
            or an ALPN read from the service's ``alpn`` or a role block.

    Returns:
        True for non-empty text holding no whitespace, quote, backslash,
        dollar sign or backquote; False for anything else (a number, a
        boolean, a list, a mapping, an empty string, text holding any
        whitespace, such as a space, a tab, a newline or U+00A0, or one of
        those shell characters).
    """
    return (
        isinstance(value, str)
        and value != ""
        and not any(char.isspace() or char in _SHELL_CHARACTERS for char in value)
    )


def _split_additional_parameters(
    service_name: str, block_name: str, block: Any
) -> List[str]:
    """Return the shell words of a role block's ``protocol.additional_parameters``.

    A block or a ``protocol`` that is not a mapping, a missing key and a null
    value give no word.

    Args:
        service_name: The service's name, for the error message.
        block_name: ``server`` or ``client``, the version config block read.
        block: The role block read from the version config.

    Returns:
        The value split into shell words with shlex.

    Raises:
        ValueError: When the value is not text, or is text that cannot be
            split into shell words (an unbalanced quote); the message names
            the service, the block and the value.
    """
    protocol = block.get("protocol") if isinstance(block, dict) else None
    value = (
        protocol.get("additional_parameters") if isinstance(protocol, dict) else None
    )
    if value is None:
        return []
    try:
        if not isinstance(value, str):
            raise ValueError("not text")
        return shlex.split(value)
    except ValueError as error:
        raise ValueError(
            f"{service_name}: the version config's {block_name} "
            f"additional_parameters {value!r} cannot be split into shell words "
            f"({error})"
        ) from error


def _qlog_arguments(block: Any) -> List[str]:
    """Return the qlog option and directory of a server block's ``logging.qlog``.

    picoquic's -q takes the directory its server writes qlogs into. The rule
    is the one quant's ``_usable_qlog`` applies to its server block: the
    block's ``param`` and ``dir`` are used only when both are text that is
    not empty or whitespace-only, and are passed as written. A block, a
    ``logging`` or a ``qlog`` that is not a mapping, a missing or unusable
    ``param`` or ``dir``, and a qlog that names a file ``path`` instead of a
    directory give no word, silently: no default qlog is taken in its place.

    Args:
        block: The server block read from the version config.

    Returns:
        The option and the directory, or an empty list.
    """
    logging_block = block.get("logging") if isinstance(block, dict) else None
    qlog = logging_block.get("qlog") if isinstance(logging_block, dict) else None
    if not isinstance(qlog, dict):
        return []
    param, directory = qlog.get("param"), qlog.get("dir")
    if (
        isinstance(param, str)
        and isinstance(directory, str)
        and param.strip()
        and directory.strip()
    ):
        return [param, directory]
    return []


@register_plugin(
    plugin_type=PluginType.IUT,
    name="picoquic",
    version="1.0.0",  # Plugin version, not protocol version
    author="PANTHER Team",
    description="PicoQUIC - Minimalist implementation of the QUIC protocol",
    license="MIT",
    homepage="https://github.com/private-octopus/picoquic",
    min_panther_version="1.0.0",
    dependencies=[
        {"name": "quic_protocol", "version_spec": ">=1.0.0", "plugin_type": "protocol"}
    ],
    supported_protocols=["quic"],
    capabilities=[
        "tls13",
        "0rtt",
        "connection_migration",
        "multipath",
        "datagram",
        "version_negotiation",
    ],
    tags=["quic", "implementation", "c", "minimalist", "research"],
    external_dependencies=[
        "docker",
        "picotls",
    ],  # TODO: ARM: https://github.com/h2o/picotls/wiki/Using-picotls
)
class PicoquicServiceManager(
    IUTServiceManagerMixin,
    ServiceManagerDockerMixin,
    IUTManagerEventMixin,
    BaseQUICServiceManager,
    ErrorHandlerMixin,
):
    """PicoQUIC service manager with auto-discovered version configurations.

    Version configurations are automatically loaded from the version_configs/
    directory based on the QUIC protocol plugin's defined versions.

    This implementation reduces code duplication by:
    - Inheriting common QUIC functionality from BaseQUICServiceManager
    - Auto-discovering version configurations from YAML files
    - Using protocol-defined version validation
    """

    def __init__(
        self,
        service_config_to_test: ServiceConfig,
        service_type: Any,
        protocol: ProtocolConfig,
        implementation_name: str,
        event_manager: Optional[EventManager] = None,
        test_case: Optional["ITestCase"] = None,
        **kwargs: Any,
    ):
        """Initialize the PicoQUIC service manager.

        Args:
            service_config_to_test: Service configuration
            service_type: Type of service (iut)
            protocol: Protocol configuration
            implementation_name: Implementation name (picoquic)
            event_manager: Event manager for monitoring
            test_case: Reference to parent test case
            **kwargs: Additional keyword arguments
        """
        self._original_service_config = service_config_to_test

        super().__init__(
            service_config_to_test=service_config_to_test,
            service_type=service_type,
            protocol=protocol,
            implementation_name=implementation_name,
            event_manager=event_manager,
            test_case=test_case,
            **kwargs,
        )

        # Store plugin directory (parent class handles other attributes)
        self.plugin_dir = Path(__file__).parent

        # Initialize working directory
        self.working_dir = "/opt/picoquic"

        self.standard_iut_initialization(
            service_config_to_test,
            service_type,
            protocol,
            implementation_name,
            event_manager,
            plugin_dir=Path(__file__).parent,
        )

    def _get_implementation_name(self) -> str:
        """Return the implementation name."""
        return "picoquic"

    def _get_binary_name(self) -> str:
        """Return the binary name for PicoQUIC."""
        return "picoquicdemo"

    def _get_server_specific_args(self, **kwargs) -> List[str]:
        """Return the server's role arguments, which the run command renders.

        They come in this order from the server block: the
        ``protocol.additional_parameters`` split into shell words (see
        :func:`_split_additional_parameters`), then the ``logging.qlog``
        option and directory when both are set (see :func:`_qlog_arguments`).
        An ``initial_version`` in the block is not passed.

        Args:
            **kwargs: Unused.

        Returns:
            The server's role arguments.

        Raises:
            ValueError: When the block's ``additional_parameters`` is not text
                or cannot be split into shell words.
        """
        block = getattr(
            getattr(self.service_config_to_test, "version", None), "server", None
        )
        return _split_additional_parameters(
            self.service_name, "server", block
        ) + _qlog_arguments(block)

    def _get_client_specific_args(self, **kwargs) -> List[str]:
        """Return the client's role arguments, which the run command renders.

        They come in this order from the client block: the ticket file's
        option and path, the ``protocol.additional_parameters`` split into
        shell words (see :func:`_split_additional_parameters`), and ``-v``
        with the ``initial_version``. A ``ticket_file`` mapping that lacks
        ``param`` or ``file`` takes ``-T`` or ``/opt/ticket/ticket.key`` for
        it; a block, or a ``ticket_file``, that is missing or not a mapping
        gives that whole default pair. A missing, null or empty
        ``initial_version`` gives no ``-v``.

        Args:
            **kwargs: Unused.

        Returns:
            The client's role arguments.

        Raises:
            ValueError: When the block's ``additional_parameters`` is not text
                or cannot be split into shell words.
        """
        block = getattr(
            getattr(self.service_config_to_test, "version", None), "client", None
        )
        ticket_file = block.get("ticket_file") if isinstance(block, dict) else None
        if not isinstance(ticket_file, dict):
            ticket_file = {}
        args = [
            ticket_file.get("param", _DEFAULT_TICKET_FILE["param"]),
            ticket_file.get("file", _DEFAULT_TICKET_FILE["file"]),
        ]
        args.extend(_split_additional_parameters(self.service_name, "client", block))
        initial_version = (
            block.get("initial_version") if isinstance(block, dict) else None
        )
        if initial_version:
            args.extend(["-v", str(initial_version)])
        return args

    def _extract_common_params(self, **kwargs) -> Dict[str, Any]:
        """Extract common parameters from configuration.

        Returns:
            Dictionary of common parameters
        """
        # Get base parameters
        params = super()._extract_common_params(**kwargs)

        # Override with config values if available
        if hasattr(self.service_config_to_test, "protocol"):
            protocol_cfg = self.service_config_to_test.protocol

            if hasattr(protocol_cfg, "target"):
                params["host"] = protocol_cfg.target

            if hasattr(protocol_cfg, "version"):
                # Convert enum to string if necessary
                version = protocol_cfg.version
                if hasattr(version, "name"):
                    params["version"] = version.name
                elif hasattr(version, "value"):
                    params["version"] = str(version.value)
                else:
                    params["version"] = str(version)

        # Get role-specific parameters
        role_params = self._get_role_params()
        if role_params:
            # Update network parameters
            if "network" in role_params:
                params["port"] = role_params["network"].get("port", params["port"])
                # Always pass network configuration to template (including interface if present)
                params["network"] = role_params["network"]

            # Update certificate parameters
            if "certificate" in role_params:
                cert = role_params["certificate"]
                params["cert_dir"] = cert.get("dir", params["cert_dir"])
                params["cert_file"] = (
                    f"{params['cert_dir']}/{cert.get('cert', 'cert.pem')}"
                )
                params["key_file"] = (
                    f"{params['cert_dir']}/{cert.get('key', 'key.pem')}"
                )

        return params

    def _get_role_params(self) -> Optional[Dict[str, Any]]:
        """Get role-specific parameters from configuration.

        Returns:
            Role parameters or None
        """
        # Try to get version from service config
        if hasattr(self.service_config_to_test, "version"):
            version = self.service_config_to_test.version
            role = self.service_config_to_test.protocol.role

            if role == ProtocolRole.SERVER and hasattr(version, "server"):
                return version.server
            elif role == ProtocolRole.CLIENT and hasattr(version, "client"):
                return version.client

        return None

    def _role_binary(self) -> Tuple[str, str]:
        """Return the working directory and binary path of the role's block.

        Each of the block's ``binary.dir`` and ``binary.name`` that is not
        usable text (see :func:`_is_path_text`), or that sits in a ``binary``
        that is not a mapping, takes the rfc9000 default with a warning naming
        the service and the key. A name of ``.`` is not usable either, as the
        binary would be the directory itself. A role with no block, or a block
        that is empty or not a mapping, takes both defaults without a warning.
        Both paths are normalised with POSIX rules, as they are paths inside
        the Linux container, and a working directory that starts with exactly
        two slashes, which those rules keep, starts with one.

        Returns:
            The binary's directory, and the binary's path inside it.
        """
        block = self._get_role_params()
        binary = dict(_DEFAULT_BINARY)
        if isinstance(block, dict) and block:
            raw_binary = block.get("binary")
            block_binary = raw_binary if isinstance(raw_binary, dict) else {}
            for key in ("dir", "name"):
                value = block_binary.get(key)
                if not _is_path_text(value) or (key == "name" and value == "."):
                    if raw_binary is None or isinstance(raw_binary, dict):
                        found = repr(value)
                    else:
                        found = f"binary {raw_binary!r} is not a mapping"
                    self.logger.warning(
                        "%s: the version config's block has no usable binary.%s "
                        "(%s); the rfc9000 default %r applies",
                        self.service_name,
                        key,
                        found,
                        binary[key],
                    )
                    continue
                binary[key] = value
        working_dir = posixpath.normpath(binary["dir"])
        # normpath keeps exactly two leading slashes, whose meaning POSIX
        # leaves to the system; Linux reads them as one.
        if working_dir.startswith("//"):
            working_dir = working_dir[1:]
        return working_dir, posixpath.normpath(
            posixpath.join(working_dir, binary["name"])
        )

    def _role_alpn(self) -> str:
        """Return the ALPN the run command passes with ``-a``.

        The service's ``alpn`` comes first, then the role block's
        ``protocol.alpn.value``, then the rfc9000 ALPN ``hq-interop``. A
        service ``alpn`` that is set but not usable text (see
        :func:`_is_path_text`) is passed over with a warning naming the
        service, the value and the ALPN used instead. So is a role block's
        ``protocol.alpn`` that is set but is not a mapping or has no usable
        ``value``; the block is read only when the service's ``alpn`` is not
        usable. An unset source, or a block or ``protocol`` that is not a
        mapping, is passed over without a warning.

        Returns:
            The ALPN identifier.
        """
        configured = getattr(self.service_config_to_test, "alpn", None)
        if _is_path_text(configured):
            return configured
        block = self._get_role_params()
        protocol = block.get("protocol") if isinstance(block, dict) else None
        raw_alpn = protocol.get("alpn") if isinstance(protocol, dict) else None
        value = raw_alpn.get("value") if isinstance(raw_alpn, dict) else None
        block_usable = _is_path_text(value)
        if configured is not None:
            self.logger.warning(
                "%s: the service config has no usable alpn (%r); the %s %r applies",
                self.service_name,
                configured,
                "version config's ALPN" if block_usable else "rfc9000 default",
                value if block_usable else _DEFAULT_ALPN,
            )
        if block_usable:
            return value
        if raw_alpn is not None:
            if isinstance(raw_alpn, dict):
                found = repr(value)
            else:
                found = f"protocol.alpn {raw_alpn!r} is not a mapping"
            self.logger.warning(
                "%s: the version config's block has no usable protocol.alpn.value "
                "(%s); the rfc9000 default %r applies",
                self.service_name,
                found,
                _DEFAULT_ALPN,
            )
        return _DEFAULT_ALPN

    def _get_docker_image_name(self, implementation_name: str = None) -> str:
        """Get the Docker image name for PicoQUIC.

        Args:
            implementation_name: Implementation name (unused)

        Returns:
            Docker image name with version tag
        """
        version_str = "latest"

        # First try to get version from service config
        if hasattr(self.service_config_to_test, "version") and hasattr(
            self.service_config_to_test.version, "version"
        ):
            version_str = self.service_config_to_test.version.version
        # Fallback to implementation version if available
        elif hasattr(self.service_config_to_test.implementation, "version"):
            version_obj = self.service_config_to_test.implementation.version
            if isinstance(version_obj, str):
                version_str = version_obj

        return f"picoquic:{version_str}"

    def generate_pre_compile_commands(self) -> List[str]:
        """Generate pre-compile commands."""
        # PicoQUIC doesn't need pre-compile commands
        return []

    def generate_compile_commands(self) -> List[str]:
        """Generate compile commands."""
        # PicoQUIC is pre-compiled in Docker image
        return []

    def generate_pre_run_commands(self) -> List[str]:
        """Generate pre-run commands."""
        # No specific pre-run commands for PicoQUIC
        return []

    def generate_run_command(self) -> Dict[str, Any]:
        """Generate the run command structure using templates for correct ordering.

        The binary and its working directory come from the role's version
        config block on every call, each key taking the rfc9000 default when
        the block gives no usable value (see :meth:`_role_binary`). The ALPN
        passed with ``-a`` is the service's ``alpn``, else the role block's,
        else ``hq-interop``, with a warning for a source that is set but not
        usable (see :meth:`_role_alpn`). The role's other arguments come from
        :meth:`_get_server_specific_args` or :meth:`_get_client_specific_args`,
        and the templates pass each of them as one shell word. The client
        connects to its block's ``network.destination`` when it holds one (see
        :meth:`_client_destination`), else to ``protocol.target``.

        Returns:
            Dictionary with run command configuration

        Raises:
            ValueError: When the role block's ``additional_parameters`` is not
                text or cannot be split into shell words, or the client's
                destination is not usable.
        """
        # Extract parameters for template rendering
        params = self._extract_common_params()

        # Get role from protocol configuration
        role = "client"  # default
        if hasattr(self.service_config_to_test, "protocol") and hasattr(
            self.service_config_to_test.protocol, "role"
        ):
            role_obj = self.service_config_to_test.protocol.role
            # Convert role enum to string if needed
            if hasattr(role_obj, "name"):
                role = (
                    role_obj.name.lower()
                )  # 'CLIENT' -> 'client', 'SERVER' -> 'server'
            elif hasattr(role_obj, "value"):
                role = role_obj.value.lower()
            else:
                role = str(role_obj).lower()

        working_dir, binary_path = self._role_binary()
        self.working_dir = working_dir

        # Prepare template parameters
        template_params = {
            "binary_path": binary_path,
            "certificates": {
                "cert_param": "-c",
                "cert_file": params.get("cert_file", "/opt/certs/cert.pem"),
                "key_param": "-k",
                "key_file": params.get("key_file", "/opt/certs/key.pem"),
            },
            "logging": {
                "log_path": params.get("log_file", "-"),  # "-" for stdout
                "err_path": params.get("err_file", "-"),  # "-" for stderr
            },
            "network": {
                "port": params.get("port", 4443),
                "interface": (
                    params.get("network", {}).get("interface")
                    if params.get("network")
                    else None
                ),
            },
            "protocol": {
                "alpn": {"param": "-a", "value": self._role_alpn()},
            },
        }

        # Add role-specific parameters
        if role == "client":
            network = params.get("network") or {}
            destination = self._client_destination(network.get("destination"))
            template_params["target"] = destination or params.get("host", "localhost")
            template_params["role_args"] = self._get_client_specific_args()

            # Render using client template - this ensures correct argument order
            command_str = self.render_commands(
                params=template_params, template_name="client_command.jinja"
            )
        else:
            template_params["role_args"] = self._get_server_specific_args()

            # Render using server template
            command_str = self.render_commands(
                params=template_params, template_name="server_command.jinja"
            )

        # Parse the rendered command to extract binary and args
        command_parts = shlex.split(command_str)
        if command_parts:
            command_binary = command_parts[0]
            command_args = " ".join(shlex.quote(part) for part in command_parts[1:])
        else:
            command_binary = binary_path
            command_args = ""

        return {
            "working_dir": working_dir,
            "command_binary": command_binary,
            "command_args": command_args,
            "timeout": self.service_config_to_test.timeout,
            "environment": {},
        }

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get phase-based output patterns for PicoQUIC service.

        Returns:
            List of (output_type, filename_pattern) tuples organized by execution phases
        """
        return [
            # Pre-compile phase outputs
            ("pre_compile_stdout", "pre-compile/stdout.log"),
            ("pre_compile_stderr", "pre-compile/stderr.log"),
            # Compile phase outputs
            ("compile_stdout", "compile/stdout.log"),
            ("compile_stderr", "compile/stderr.log"),
            # Post-compile phase outputs
            ("post_compile_stdout", "post-compile/stdout.log"),
            ("post_compile_stderr", "post-compile/stderr.log"),
            # Pre-run phase outputs
            ("pre_run_stdout", "pre-run/stdout.log"),
            ("pre_run_stderr", "pre-run/stderr.log"),
            # Runtime phase outputs (main execution)
            ("runtime_stdout", "runtime/stdout.log"),
            ("runtime_stderr", "runtime/stderr.log"),
            # Post-run phase outputs
            ("post_run_stdout", "post-run/stdout.log"),
            ("post_run_stderr", "post-run/stderr.log"),
            # Test phase outputs
            ("test_stdout", "test/stdout.log"),
            ("test_stderr", "test/stderr.log"),
            # Artifacts - protocol-specific files organized by type
            ("qlog", "artifacts/*.qlog"),
            ("sslkeylog", "artifacts/sslkeylogfile.txt"),
            ("keys", "artifacts/*keys.log"),
            ("pcap", "artifacts/{service_name}.pcap"),
            ("congestion", "artifacts/*congestion*.log"),
            ("binary", "artifacts/picoquicdemo"),
            ("analysis", "artifacts/analysis_{service_name}.json"),
        ]

    def generate_post_run_commands(self) -> List[str]:
        """Generate post-run commands with phase-based output organization."""
        return [
            # Create artifacts directory
            "mkdir -p /app/logs/artifacts;",
            # Copy binary to artifacts (not root logs)
            "cp /opt/picoquic/picoquicdemo /app/logs/artifacts/picoquicdemo 2>/dev/null || true;",
            # Copy any QUIC logs to artifacts
            'find /tmp -name "*.qlog" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
            # Copy SSL key logs to artifacts
            'find /tmp -name "*keys.log" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
        ]

    def _do_prepare(self, plugin_manager: Optional["PluginManager"] = None):
        """Prepare the service manager.

        Args:
            plugin_manager: Plugin manager for Docker operations
        """
        # Delegate to Docker mixin for image building
        if hasattr(super(), "prepare"):
            super().prepare(plugin_manager)
