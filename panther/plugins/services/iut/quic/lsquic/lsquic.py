"""Refactored LSQUIC service manager using base classes."""

import os
import re
import shlex
from typing import Any, Dict, List, Optional, Tuple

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

# lsquic's log level names, in syslog's order (lsquic_str_to_log_level in
# src/liblsquic/lsquic_logger.c): the configuration's debug_level indexes them.
_LOG_LEVELS = ("emerg", "alert", "crit", "error", "warn", "notice", "info", "debug")

# The certificate domain of the server's -c option when the version config
# names none: the SNI the Ivy QUIC tester and the lsquic client send.
_DEFAULT_DOMAIN = "servername"

# The role blocks used when the implementation has no version config, such as a
# service not built from a loaded configuration, or its version config has no
# block for the role: the binary, port, ALPN, SNI and certificate domain of the
# rfc9000 version config.
_DEFAULT_ROLE_PARAMS: Dict[str, Dict[str, Any]] = {
    "server": {
        "binary": {"dir": "/opt/lsquic", "name": "./bin/http_server"},
        "network": {"port": 4443},
        "protocol": {"alpn": {"param": "-Q", "value": "hq-interop"}},
        "certificates": {"domain": _DEFAULT_DOMAIN},
    },
    "client": {
        "binary": {"dir": "/opt/lsquic", "name": "./bin/http_client"},
        "network": {"port": 4443},
        "protocol": {
            "alpn": {"param": "-Q", "value": "hq-interop"},
            "server_name": _DEFAULT_DOMAIN,
        },
    },
}

# Configuration fields passed as lsquic engine settings (test_common.c
# set_engine_option) only when the configuration sets them.
_OPTIONAL_ENGINE_SETTINGS = (
    ("idle_timeout", "idle_timeout"),
    ("initial_max_data", "init_max_data"),
    ("max_packet_size", "max_udp_payload_size_rx"),
)

# The smallest max_udp_payload_size transport parameter RFC 9000 (section
# 18.2) allows; lsquic sends max_packet_size to its peer as that parameter.
_MIN_UDP_PAYLOAD_SIZE = 1200

# A port lsquic can listen on or connect to: a number in 1-65535. As text it
# has at most five digits, so int() never meets a string longer than Python's
# digit limit; a zero-padded port longer than five characters is not usable
# either.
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

    The run command is split into shell words with shlex, so a space, a tab,
    a carriage return or a line feed in the binary's path would split it into
    a path and arguments. Any other whitespace (str.isspace, such as U+00A0)
    is no word boundary for shlex, but the path may not hold it either.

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
    name="lsquic",
    version="2.0.0",
    description="LSQUIC - LiteSpeed's QUIC and HTTP/3 implementation ",
    author="PANTHER Team",
    dependencies=["docker"],
    supported_protocols=["quic"],
    capabilities=["rfc9000", "0rtt", "migration", "push"],
)
class LsquicServiceManager(
    IUTServiceManagerMixin,
    ServiceManagerDockerMixin,
    IUTManagerEventMixin,
    BaseQUICServiceManager,
):
    """Refactored LSQUIC service manager with minimal code."""

    def _get_implementation_name(self) -> str:
        return "lsquic"

    def _get_binary_name(self) -> str:
        # LSQUIC uses different binaries for client and server
        return "http_server" if self.role == "server" else "http_client"

    def _get_server_specific_args(self, **kwargs) -> List[str]:
        """Return the server options that the configuration's fields set.

        Args:
            **kwargs: Unused.

        Returns:
            ``-r <doc_root>`` (lsquic's document root) when a document root is
            set, else no option.
        """
        # The run command shell-quotes these options, and PANTHER's entrypoint
        # keeps that quoting for bash -c, so a doc_root holding a space reaches
        # lsquic as one argument. The entrypoint still expands a $ in it when it
        # assigns the command, even inside the quotes.
        doc_root = getattr(self.service_config_to_test, "doc_root", None)
        return ["-r", doc_root] if doc_root else []

    def _get_client_specific_args(self, **kwargs) -> List[str]:
        """Return the client options that the configuration's fields set.

        Args:
            **kwargs: Unused.

        Returns:
            ``-p <path>`` (the path to request, with a leading slash) and
            ``-M <method>`` (the HTTP method).
        """
        # The run command shell-quotes these options, and PANTHER's entrypoint
        # keeps that quoting for bash -c, so a request_path holding a space
        # reaches lsquic as one argument. The entrypoint still expands a $ in it
        # when it assigns the command, even inside the quotes.
        request_path = getattr(self.service_config_to_test, "request_path", "/")
        method = getattr(self.service_config_to_test, "method", "GET")

        path = request_path
        if not path.startswith("/"):
            path = "/" + path

        # HTTP method
        return ["-p", path, "-M", method]

    def _get_engine_settings(self) -> List[str]:
        """Return the lsquic engine settings the configuration's fields set.

        ``initial_max_stream_data`` and ``handshake_timeout`` pass whenever
        they are not None. ``idle_timeout``, ``initial_max_data``,
        ``max_packet_size`` and ``enable_push`` pass only when they are in
        ``model_fields_set`` (the first three also only when not None); a
        config rebuilt from a full ``model_dump`` marks every field set, so
        ``enable_push`` then always passes ``support_push`` (1 by default,
        lsquic's own default). The version config's ``additional_parameters``
        render after these settings, so an ``-o`` there for the same name
        overrides the configured value. A ``max_packet_size`` from 1 to 1199
        passes as it stands, after a warning: RFC 9000 (section 18.2) makes a
        max_udp_payload_size below 1200 invalid.

        Returns:
            One ``name=value`` string per setting, each passed after ``-o``:
            the three initial stream flow-control limits when
            ``initial_max_stream_data`` is set, ``handshake_to`` (in
            microseconds) when ``handshake_timeout`` (in seconds) is set, then
            ``idle_timeout``, ``init_max_data``, ``max_udp_payload_size_rx``
            and ``support_push`` (1 or 0) when the configuration sets
            ``idle_timeout``, ``initial_max_data``, ``max_packet_size`` and
            ``enable_push``. A field left at its default passes nothing.
        """
        config = self.service_config_to_test
        fields_set = getattr(config, "model_fields_set", set())
        settings = []
        stream_data = getattr(
            self.service_config_to_test, "initial_max_stream_data", None
        )
        if stream_data is not None:
            settings.extend(
                f"{name}={stream_data}"
                for name in (
                    "init_max_stream_data_bidi_local",
                    "init_max_stream_data_bidi_remote",
                    "init_max_stream_data_uni",
                )
            )
        handshake_timeout = getattr(
            self.service_config_to_test, "handshake_timeout", None
        )
        if handshake_timeout is not None:
            settings.append(f"handshake_to={handshake_timeout * 1_000_000}")
        for field, name in _OPTIONAL_ENGINE_SETTINGS:
            value = getattr(config, field, None)
            if field in fields_set and value is not None:
                settings.append(f"{name}={value}")
                if field == "max_packet_size" and 0 < value < _MIN_UDP_PAYLOAD_SIZE:
                    self.logger.warning(
                        "%s: max_packet_size %d is below %d, the smallest "
                        "max_udp_payload_size RFC 9000 (section 18.2) allows; "
                        "lsquic sends it to its peer as it stands",
                        self.service_name,
                        value,
                        _MIN_UDP_PAYLOAD_SIZE,
                    )
        if "enable_push" in fields_set:
            settings.append(f"support_push={int(bool(config.enable_push))}")
        return settings

    def _apply_log_level(self, additional_parameters: str) -> str:
        """Put the configured log level in place of the version config's ``-L``.

        Args:
            additional_parameters: The version config's additional parameters
                for the role.

        Returns:
            The parameters unchanged when ``debug_level`` is unset. Otherwise
            the parameters with every ``-L`` option removed and one
            ``-L <name>`` (lsquic's level name for ``debug_level``) at the
            first removed option's place, or first when there was none.
        """
        level = getattr(self.service_config_to_test, "debug_level", None)
        if level is None:
            return additional_parameters
        tokens = shlex.split(additional_parameters or "")
        kept: List[str] = []
        position = None
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token.startswith("-L"):
                if position is None:
                    position = len(kept)
                # "-L level" spans two tokens; "-Llevel" is one.
                index += 2 if token == "-L" else 1
                continue
            kept.append(token)
            index += 1
        position = 0 if position is None else position
        kept[position:position] = ["-L", _LOG_LEVELS[level]]
        return shlex.join(kept)

    def _get_role_params(self, role: str) -> Optional[Dict[str, Any]]:
        """Return the version config's block for a role.

        Args:
            role: ``"server"`` or ``"client"``.

        Returns:
            The role's block of the version config that the plugin factory
            attaches to the implementation, or None when there is none.
        """
        version_config = (
            getattr(self.service_config_to_test.implementation, "version_config", None)
            or {}
        )
        block = version_config.get(role)
        return block if isinstance(block, dict) else None

    def _extract_common_params(self, **kwargs):
        """Extract LSQUIC-specific parameters."""
        params = super()._extract_common_params(**kwargs)

        # Get plugin config values
        library_path = "/opt/lsquic/lib"
        logs_dir = "/app/logs/artifacts"

        # Use direct attribute access on service_config_to_test
        library_path = getattr(
            self.service_config_to_test, "library_path", library_path
        )
        logs_dir = getattr(self.service_config_to_test, "logs_dir", logs_dir)

        # LSQUIC uses different environment variables
        params["library_path"] = library_path
        params["logs_dir"] = logs_dir

        return params

    def generate_run_command(self) -> Dict[str, Any]:
        """Render the run command of the configured role from lsquic's templates.

        The role comes from the configuration's ``protocol.role``. lsquic has
        only a server and a client program, so every role but ``server``
        (``client``, or ``peer``) runs the client program and reads the
        version config's client block. The binary, working directory, port
        and ALPN come from that block; the configuration's fields add the
        role's options, the engine settings and the log level. Without a
        version config for the role (such as a service not built from a loaded
        configuration, or a version config without the role's block), the
        rfc9000 version config's binary, port, ALPN, SNI and certificate
        domain are used. A role block whose binary lacks its
        directory or its name, whose binary directory or name is not
        non-empty text free of whitespace, or whose binary is not a mapping,
        takes that key (or both) from the rfc9000 binary, with a warning
        naming each key. A block whose port is missing or not a number in
        1-65535 (as text, one to five digits), or whose network is not a
        mapping, takes the rfc9000 port, with a warning naming
        ``network.port``. A block whose protocol is missing or null takes the
        rfc9000 protocol (its ALPN and, for the client, its SNI, with no
        additional parameters), with a warning naming ``protocol``; a protocol
        whose ALPN is missing or null takes the rfc9000 ALPN, with a warning
        naming ``protocol.alpn``. A server block without certificates, or
        without a certificate domain, uses ``servername``. The client connects
        to its block's ``network.destination`` when it holds one (see
        :meth:`_client_destination`), else to ``protocol.target``.

        Returns:
            Dictionary with ``working_dir``, ``command_binary``,
            ``command_args``, ``timeout`` and ``environment`` (the library path
            and the logs directory lsquic reads).

        Raises:
            ValueError: When the block's ``protocol``, its ``protocol.alpn``
                or the server block's ``certificates`` is not a mapping
                (``0`` and an empty string included), or the block's
                ``additional_parameters`` is not text (``0``, ``False`` and an
                empty list included) or cannot be split into shell words (an
                unbalanced quote), or the client's destination is not usable.
        """
        params = self._extract_common_params()

        # Get role from protocol configuration
        role_obj = self.service_config_to_test.protocol.role
        if hasattr(role_obj, "name"):
            role = role_obj.name.lower()
        elif hasattr(role_obj, "value"):
            role = role_obj.value.lower()
        else:
            role = str(role_obj).lower()

        block_name = "server" if role == "server" else "client"
        defaults = _DEFAULT_ROLE_PARAMS[block_name]
        # No version config for the role: the rfc9000 role blocks above apply,
        # without the version config's additional parameters. Loading a
        # configuration refuses a protocol.version with no version file, and
        # gives a QUIC service that names none rfc9000's.
        role_params = self._get_role_params(block_name) or defaults
        raw_binary = role_params.get("binary")
        block_binary = raw_binary if isinstance(raw_binary, dict) else {}
        binary = {}
        for key in ("dir", "name"):
            value = block_binary.get(key)
            if not _is_path_text(value):
                if raw_binary is None or isinstance(raw_binary, dict):
                    found = repr(value)
                else:
                    found = f"binary {raw_binary!r} is not a mapping"
                value = defaults["binary"][key]
                self.logger.warning(
                    "%s: the version config's block has no usable binary.%s "
                    "(%s); the rfc9000 default %r applies",
                    self.service_name,
                    key,
                    found,
                    value,
                )
            binary[key] = value
        working_dir = binary["dir"]

        protocol_params = role_params.get("protocol")
        if protocol_params is None:
            protocol_params = defaults["protocol"]
            self.logger.warning(
                "%s: the version config's block has no usable protocol (None); "
                "the rfc9000 default %r applies",
                self.service_name,
                protocol_params,
            )
        if not isinstance(protocol_params, dict):
            raise ValueError(
                f"{self.service_name}: the version config's {block_name} "
                f"protocol {protocol_params!r} is not a mapping"
            )
        alpn = protocol_params.get("alpn")
        if alpn is None:
            alpn = defaults["protocol"]["alpn"]
            self.logger.warning(
                "%s: the version config's block has no usable protocol.alpn "
                "(None); the rfc9000 default %r applies",
                self.service_name,
                alpn,
            )
        if not isinstance(alpn, dict):
            raise ValueError(
                f"{self.service_name}: the version config's {block_name} "
                f"protocol.alpn {alpn!r} is not a mapping"
            )
        additional_parameters = protocol_params.get("additional_parameters")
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

        network = role_params.get("network")
        port = network.get("port") if isinstance(network, dict) else None
        if not _is_port(port):
            if network is None or isinstance(network, dict):
                found = repr(port)
            else:
                found = f"network {network!r} is not a mapping"
            port = defaults["network"]["port"]
            self.logger.warning(
                "%s: the version config's block has no usable network.port "
                "(%s); the rfc9000 default %r applies",
                self.service_name,
                found,
                port,
            )

        template_params = {
            # The entrypoint's hostname-to-IP rewrite leaves this path alone: it
            # rewrites only the experiment's service names that stand as a host,
            # such as a client's -s target that names the server's service, to
            # that service's address when it resolves.
            "binary_path": os.path.normpath(os.path.join(working_dir, binary["name"])),
            "port": port,
            "alpn": alpn,
            "engine_settings": self._get_engine_settings(),
            "additional_parameters": self._apply_log_level(additional_parameters),
        }
        if role == "server":
            certificates = role_params.get("certificates")
            if certificates is None:
                certificates = {}
            if not isinstance(certificates, dict):
                raise ValueError(
                    f"{self.service_name}: the version config's {block_name} "
                    f"certificates {certificates!r} is not a mapping"
                )
            template_params.update(
                {
                    "host": "0.0.0.0",
                    "domain": certificates.get("domain") or _DEFAULT_DOMAIN,
                    "cert_file": params["cert_file"],
                    "key_file": params["key_file"],
                    "role_args": self._get_server_specific_args(),
                }
            )
            template_name = "server_command.jinja"
        else:
            destination = self._client_destination(
                network.get("destination") if isinstance(network, dict) else None
            )
            template_params.update(
                {
                    "target": destination
                    or self.service_config_to_test.protocol.target
                    or params["host"],
                    "server_name": protocol_params.get("server_name"),
                    "role_args": self._get_client_specific_args(),
                }
            )
            template_name = "client_command.jinja"

        # Only role_args and engine_settings are quoted. The version config's
        # additional_parameters holds several options and is split on its
        # spaces here by design; its other values and protocol.target are
        # rendered as they stand and must hold no space or quote. Each part is
        # shell-quoted again below, and the entrypoint keeps that quoting for
        # bash -c (see _get_server_specific_args).
        command_parts = shlex.split(
            self.render_commands(params=template_params, template_name=template_name)
        )
        self.working_dir = working_dir

        return {
            "working_dir": working_dir,
            "command_binary": command_parts[0],
            "command_args": " ".join(shlex.quote(part) for part in command_parts[1:]),
            "timeout": self.service_config_to_test.timeout,
            "environment": {
                "LD_LIBRARY_PATH": params["library_path"],
                "LSQUIC_LOGS_DIR": params["logs_dir"],
            },
        }

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get phase-based output patterns for LSQUIC service.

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
            ("lsquic_logs", "artifacts/lsquic/"),
            ("http_binaries", "artifacts/http_server"),
            ("http_client", "artifacts/http_client"),
            ("analysis", "artifacts/analysis_{service_name}.json"),
        ]

    def generate_post_run_commands(self) -> List[str]:
        """LSQUIC post-run cleanup with phase-based output organization."""
        return [
            # Create artifacts directory
            "mkdir -p /app/logs/artifacts;",
            # Copy binaries to artifacts (not root logs)
            "cp /opt/lsquic/bin/* /app/logs/artifacts/ 2>/dev/null || true;",
            # Copy LSQUIC logs to artifacts
            "cp -r /app/logs/artifacts/* /app/logs/artifacts/ 2>/dev/null || true;",
            # Copy any QUIC logs to artifacts
            'find /tmp -name "*.qlog" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
        ]

    def _do_prepare(self, plugin_manager=None):
        """Prepare the LSQUIC service."""
        pass

    def get_supported_features(self) -> dict:
        """Get LSQUIC-specific supported features."""
        features = super().get_supported_features()

        # Default feature flags
        http3 = True
        push = True
        priority = True
        multipath = False  # Not yet supported

        # LSQUIC has excellent HTTP/3 support
        features.update(
            {
                "http3": http3,
                "push": push,
                "priority": priority,
                "multipath": multipath,
            }
        )
        return features
