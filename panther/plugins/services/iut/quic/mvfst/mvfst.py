"""Refactored MVFST service manager using base classes."""

import os
import re
import shlex
from typing import Any, Callable, Dict, List, Optional, Tuple

from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.services.base.quic_service_base import BaseQUICServiceManager
from panther.plugins.services.iut.iut_event_mixin import IUTManagerEventMixin
from panther.plugins.services.iut.iut_service_manager_mixin import (
    IUTServiceManagerMixin,
)

# The role blocks used when the service has no version config for its role:
# the rfc9000 version config's blocks (the echo sample's binary, the server's
# listening address, the port and the additional parameters). mvfst's echo
# server listens on ::1 unless -host names another address. A role block that
# lacks the binary's directory or name, the port or (for the server) the
# address takes that piece from here; its additional parameters are its own.
_DEFAULT_ROLE_PARAMS: Dict[str, Dict[str, Any]] = {
    "server": {
        "protocol": {"additional_parameters": "-v=10"},
        "binary": {"dir": "/opt/mvfst/_build/build/quic/samples", "name": "./echo"},
        "network": {"host": "0.0.0.0", "port": 4443},
    },
    "client": {
        "protocol": {"additional_parameters": "-v=10 -stop_logging_if_full_disk"},
        "binary": {"dir": "/opt/mvfst/_build/build/quic/samples", "name": "./echo"},
        "network": {"port": 4443},
    },
}

# A port the echo sample can listen on or connect to: a number in 1-65535. As
# text it has at most five digits, so int() never meets a string longer than
# Python's digit limit; a zero-padded port longer than five characters is not
# usable either.
_DECIMAL = re.compile(r"[0-9]{1,5}")


def _is_port(value: Any) -> bool:
    """Return whether a role block's port is a number in 1-65535.

    Args:
        value: The ``network.port`` read from a role block.

    Returns:
        True for an integer, or a string of one to five decimal digits, in
        1-65535; False for anything else (0, a negative number, a word, a
        boolean, a longer digit string).
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return 1 <= value <= 65535
    if isinstance(value, str) and _DECIMAL.fullmatch(value):
        return 1 <= int(value) <= 65535
    return False


def _is_path_text(value: Any) -> bool:
    """Return whether a role block's binary directory or name is usable.

    The templates render the binary's path unquoted and the run command is
    split into shell words with shlex, so a space, a tab, a carriage return or
    a line feed in it would split it into a path and arguments. Any other
    whitespace (str.isspace, such as U+00A0) is no word boundary for shlex,
    but the path may not hold it either.

    Args:
        value: The ``binary.dir`` or ``binary.name`` read from a role block.

    Returns:
        True for non-empty text holding no whitespace; False for anything
        else (a number, a boolean, a list, a mapping, an empty string, text
        holding any whitespace, such as a space, a tab, a newline or U+00A0).
    """
    return (
        isinstance(value, str)
        and value != ""
        and not any(char.isspace() for char in value)
    )


@register_plugin(
    plugin_type=PluginType.IUT,
    name="mvfst",
    version="2.0.0",
    description="MVFST - Meta's implementation of QUIC transport protocol ",
    author="PANTHER Team",
    dependencies=["docker"],
    supported_protocols=["quic"],
    capabilities=["rfc9000", "0rtt", "migration", "congestion_control"],
)
class MvfstServiceManager(
    IUTServiceManagerMixin,
    ServiceManagerDockerMixin,
    IUTManagerEventMixin,
    BaseQUICServiceManager,
):
    """Refactored MVFST service manager with minimal code."""

    def _get_implementation_name(self) -> str:
        return "mvfst"

    def _get_binary_name(self) -> str:
        # The echo sample runs both roles; -mode picks one
        return "echo"

    def _get_server_specific_args(self, **kwargs) -> List[str]:
        """Return the echo sample's server options.

        Args:
            **kwargs: Unused.

        Returns:
            ``-mode=server``.
        """
        return ["-mode=server"]

    def _get_client_specific_args(self, **kwargs) -> List[str]:
        """Return the echo sample's client options.

        Args:
            **kwargs: Unused.

        Returns:
            ``-mode=client``: without it the echo sample runs a server.
        """
        return ["-mode=client"]

    def _get_role_params(self, role: str) -> Optional[Dict[str, Any]]:
        """Return the version config's block for a role.

        Args:
            role: ``"server"`` or ``"client"``.

        Returns:
            The role's block of the version config that the plugin factory
            attaches to the implementation, or None when there is none or the
            block is empty.
        """
        version_config = (
            getattr(self.service_config_to_test.implementation, "version_config", None)
            or {}
        )
        block = version_config.get(role) if isinstance(version_config, dict) else None
        return block if isinstance(block, dict) and block else None

    def _role_piece(
        self,
        block: Dict[str, Any],
        defaults: Dict[str, Any],
        key: str,
        check: Optional[Callable[[Any], bool]] = None,
    ) -> Any:
        """Return one piece of a role block, else the rfc9000 default's piece.

        Args:
            block: The version config's block for the role.
            defaults: The rfc9000 default block for the role.
            key: The piece's dotted path in the block, such as
                ``network.port``.
            check: For a piece with a narrower set of usable values, a test
                the value must pass, such as :func:`_is_port` or
                :func:`_is_path_text`.

        Returns:
            The block's piece when it is set, not empty and passes ``check``;
            otherwise the default block's piece, after a warning that names
            the key and the value found, or the first parent piece that is
            set but is not a mapping (such as a ``binary`` given as text).
        """
        value: Any = block
        default: Any = defaults
        not_a_mapping = None
        walked: List[str] = []
        for part in key.split("."):
            if isinstance(value, dict):
                value = value.get(part)
            else:
                if value is not None:
                    not_a_mapping = f"{'.'.join(walked)} {value!r} is not a mapping"
                value = None
            walked.append(part)
            default = default[part]
        usable = value not in (None, "") and (check is None or check(value))
        if usable:
            return value
        self.logger.warning(
            "%s: the version config's block has no usable %s (%s); "
            "the rfc9000 default %r applies",
            self.service_name,
            key,
            not_a_mapping or repr(value),
            default,
        )
        return default

    def generate_run_command(self) -> Dict[str, Any]:
        """Render the run command of the configured role from mvfst's templates.

        The role comes from the configuration's ``protocol.role``. mvfst's echo
        sample runs both roles, picked by ``-mode``; every role but ``server``
        (``client``, or ``peer``) runs the client and reads the version
        config's client block. The binary, working directory, port, the
        server's listening address and the additional parameters come from
        that block; the client connects to ``protocol.target``. Without a
        block for the role, the rfc9000 version config's blocks are used:
        binary, address, port and additional parameters. A block that lacks
        the binary's directory or name, the port or (for the server) the
        address, whose binary directory or name is not non-empty text free of
        whitespace, or whose port is not a number in 1-65535 (as text, one to
        five digits), takes that piece from them, with a warning naming the
        key.

        Returns:
            Dictionary with ``working_dir``, ``command_binary``,
            ``command_args``, ``timeout`` and ``environment``.

        Raises:
            ValueError: When the block's ``protocol`` is not a mapping, or its
                ``additional_parameters`` is not text (``0``, ``False`` and an
                empty list included) or cannot be split into shell words (an
                unbalanced quote).
        """
        params = self._extract_common_params()

        role_obj = self.service_config_to_test.protocol.role
        if hasattr(role_obj, "name"):
            role = role_obj.name.lower()
        elif hasattr(role_obj, "value"):
            role = role_obj.value.lower()
        else:
            role = str(role_obj).lower()

        block_name = "server" if role == "server" else "client"
        defaults = _DEFAULT_ROLE_PARAMS[block_name]
        role_params = self._get_role_params(block_name) or defaults
        working_dir = self._role_piece(
            role_params, defaults, "binary.dir", _is_path_text
        )
        binary_name = self._role_piece(
            role_params, defaults, "binary.name", _is_path_text
        )

        protocol = role_params.get("protocol")
        if protocol is None:
            protocol = {}
        if not isinstance(protocol, dict):
            raise ValueError(
                f"{self.service_name}: the version config's {block_name} "
                f"protocol {protocol!r} is not a mapping"
            )
        additional_parameters = protocol.get("additional_parameters")
        if additional_parameters is None:
            additional_parameters = ""
        try:
            if not isinstance(additional_parameters, str):
                raise ValueError("not text")
            shlex.split(additional_parameters)
        except ValueError as error:
            raise ValueError(
                f"{self.service_name}: the version config's {block_name} "
                f"additional_parameters {additional_parameters!r} cannot be "
                f"split into shell words ({error})"
            ) from error

        if role == "server":
            host = self._role_piece(role_params, defaults, "network.host")
            role_args = self._get_server_specific_args()
            template_name = "server_command.jinja"
        else:
            host = self.service_config_to_test.protocol.target or params["host"]
            role_args = self._get_client_specific_args()
            template_name = "client_command.jinja"

        template_params = {
            "binary_path": os.path.normpath(os.path.join(working_dir, binary_name)),
            "host": host,
            "port": int(
                self._role_piece(role_params, defaults, "network.port", _is_port)
            ),
            "role_args": role_args,
            "additional_parameters": additional_parameters,
        }
        command_parts = shlex.split(
            self.render_commands(params=template_params, template_name=template_name)
        )
        self.working_dir = working_dir

        return {
            "working_dir": working_dir,
            "command_binary": command_parts[0],
            "command_args": " ".join(shlex.quote(part) for part in command_parts[1:]),
            "timeout": self.service_config_to_test.timeout,
            "environment": {},
        }

    def _extract_common_params(self, **kwargs):
        """Extract MVFST-specific parameters."""
        params = super()._extract_common_params(**kwargs)

        # MVFST specific defaults
        params["congestion_control"] = kwargs.get("congestion_control", "cubic")
        params["transport_params"] = kwargs.get("transport_params", {})

        return params

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get phase-based output patterns for MVFST service.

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
            ("binary", "artifacts/quic_sample"),
            ("mvfst_logs", "artifacts/*mvfst*.log"),
            ("analysis", "artifacts/analysis_{service_name}.json"),
        ]

    def generate_post_run_commands(self) -> List[str]:
        """MVFST post-run cleanup with phase-based output organization."""
        return [
            # Create artifacts directory
            "mkdir -p /app/logs/artifacts;",
            # Copy binary to artifacts (not root logs)
            "cp /opt/mvfst/build/quic/samples/quic_sample /app/logs/artifacts/quic_sample 2>/dev/null || true;",
            # Copy any QUIC logs to artifacts
            'find /tmp -name "*.qlog" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
            # Copy MVFST-specific logs to artifacts
            'find /tmp -name "*mvfst*.log" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
            # Copy SSL key logs to artifacts
            'find /tmp -name "*keys.log" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
        ]

    def _do_prepare(self, plugin_manager=None):
        """Prepare the MVFST service."""
        pass

    def get_supported_features(self) -> dict:
        """Get MVFST-specific supported features."""
        features = super().get_supported_features()
        # MVFST has advanced congestion control
        features.update(
            {
                "congestion_control": True,
                "bbr": True,
                "cubic": True,
                "copa": True,
                "flow_control": True,
                "happy_eyeballs": True,
            }
        )
        return features
