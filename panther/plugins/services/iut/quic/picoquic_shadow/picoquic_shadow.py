"""Refactored PicoQUIC Shadow service manager using base classes."""

import posixpath
import re
import shlex
from typing import Any, Dict, List, Tuple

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

# The binary of the rfc9000 version config's role blocks, which the image
# builds in /opt/picoquic.
_DEFAULT_BINARY: Dict[str, str] = {"dir": "/opt/picoquic", "name": "./picoquicdemo"}

_DEFAULT_CERTIFICATES: Dict[str, Dict[str, str]] = {
    "cert": {"param": "-c", "file": "/opt/certs/cert.pem"},
    "key": {"param": "-k", "file": "/opt/certs/key.pem"},
}

# The role blocks used when the service's version holds none for the role, and
# the pieces a role block leaves out: the binary, certificate, ALPN, port and
# (for the client) ticket file of the rfc9000 version config.
_DEFAULT_ROLE_PARAMS: Dict[str, Dict[str, Any]] = {
    "server": {
        "binary": _DEFAULT_BINARY,
        "certificates": _DEFAULT_CERTIFICATES,
        "protocol": {"alpn": {"param": "-a", "value": "hq-interop"}},
        "network": {"port": 4443},
    },
    "client": {
        "binary": _DEFAULT_BINARY,
        "certificates": _DEFAULT_CERTIFICATES,
        "protocol": {"alpn": {"param": "-a", "value": "hq-interop"}},
        "network": {"port": 4443},
        "ticket_file": {"param": "-T", "file": "/opt/ticket/ticket.key"},
    },
}

# A port picoquicdemo can listen on or connect to: a number in 1-65535. As text
# it has at most five digits, so int() never meets a string longer than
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


def _is_text(value: Any) -> bool:
    """Return whether a role block's option or file renders as an argument.

    Args:
        value: An option name or value, or a file path, read from a role block.

    Returns:
        True for text holding at least one character that is not whitespace;
        False for anything else (None, a number, a list, a mapping, an empty
        or blank string), which would render as a missing or literal argument.
    """
    return isinstance(value, str) and value.strip() != ""


def _is_option(value: Any) -> bool:
    """Return whether a role block's option is a mapping of text param and value.

    Args:
        value: The ``protocol.alpn`` read from a role block.

    Returns:
        True for a mapping whose ``param`` and ``value`` are both text that
        :func:`_is_text` accepts; False for anything else.
    """
    return (
        isinstance(value, dict)
        and _is_text(value.get("param"))
        and _is_text(value.get("value"))
    )


def _is_interface(value: Any) -> bool:
    """Return whether a role block's interface renders as a usable option.

    picoquicdemo reads the interface option's value as a decimal interface
    index (its config_atoi takes digits only, and reads any other text as
    -1), so a whole number, the form YAML loads ``value: 2`` in, is usable as
    well as text. A negative number renders as ``-<n>``, which it reads as -1
    whatever ``n`` is.

    Args:
        value: The ``network.interface`` read from a role block.

    Returns:
        True for a mapping whose ``param`` is text that :func:`_is_text`
        accepts and whose ``value`` is such text or an integer of 0 or more;
        False for anything else (a boolean or a negative value included).
    """
    if not isinstance(value, dict) or not _is_text(value.get("param")):
        return False
    index = value.get("value")
    if isinstance(index, int) and not isinstance(index, bool):
        return index >= 0
    return _is_text(index)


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


def _piece(block: Dict[str, Any], defaults: Dict[str, Any], key: str) -> Any:
    """Return a role block's piece, or the default piece when the block lacks it.

    Args:
        block: The role block read from the service's version.
        defaults: The rfc9000 role block for the same role.
        key: The piece's key, such as ``certificates`` or ``network``.

    Returns:
        The block's mapping for ``key`` when it is a mapping, else the default
        mapping for ``key`` (an empty mapping when the defaults have none).
    """
    value = block.get(key)
    return value if isinstance(value, dict) else defaults.get(key, {})


@register_plugin(
    plugin_type=PluginType.IUT,
    name="picoquic_shadow",
    version="2.0.0",
    description="PicoQUIC for Shadow Network Simulator",
    author="PANTHER Team",
    dependencies=["docker"],
    supported_protocols=["quic"],
    capabilities=["rfc9000", "0rtt", "migration", "shadow"],
)
class PicoquicShadowServiceManager(
    IUTServiceManagerMixin,
    ServiceManagerDockerMixin,
    IUTManagerEventMixin,
    BaseQUICServiceManager,
):
    """Refactored PicoQUIC Shadow service manager for network simulation."""

    def _get_implementation_name(self) -> str:
        return "picoquic_shadow"

    def _get_binary_name(self) -> str:
        return "picoquicdemo"

    def _get_server_specific_args(self, **kwargs) -> List[str]:
        """PicoQUIC Shadow server arguments with plugin config support."""
        args = []

        # Shadow-specific network interface binding - Check service config
        shadow_interface = kwargs.get("shadow_interface")
        if not shadow_interface:
            shadow_interface = getattr(
                self.service_config_to_test, "shadow_interface", None
            )

        if shadow_interface:
            args.extend(["-i", shadow_interface])

        # Shadow hostname binding - Check service config
        shadow_hostname = kwargs.get("shadow_hostname")
        if not shadow_hostname:
            shadow_hostname = getattr(
                self.service_config_to_test, "shadow_hostname", None
            )

        if shadow_hostname:
            args.extend(["-n", shadow_hostname])

        return args

    def _get_client_specific_args(self, **kwargs) -> List[str]:
        """PicoQUIC Shadow client arguments with plugin config support."""
        args = []

        # Shadow-specific target resolution - Check service config
        shadow_target = kwargs.get("shadow_target")
        if not shadow_target:
            shadow_target = getattr(self.service_config_to_test, "shadow_target", None)

        if shadow_target:
            # Replace localhost with shadow target
            return args

        # Multiple connection attempts for shadow timing - Check service config
        connection_attempts = kwargs.get("connection_attempts")
        if not connection_attempts:
            connection_attempts = getattr(
                self.service_config_to_test, "connection_attempts", None
            )

        if connection_attempts:
            args.extend(["-R", str(connection_attempts)])

        return args

    def _extract_common_params(self, **kwargs):
        """Extract Shadow-specific parameters."""
        params = super()._extract_common_params(**kwargs)

        # Shadow network simulation parameters
        params["shadow_interface"] = kwargs.get("shadow_interface")
        params["shadow_hostname"] = kwargs.get("shadow_hostname")
        params["shadow_target"] = kwargs.get("shadow_target")

        # Replace localhost with shadow hostname if specified
        if params.get("shadow_hostname") and params["host"] == "localhost":
            params["host"] = params["shadow_hostname"]

        return params

    def _text_piece(
        self, block_name: str, name: str, piece: Any, default: Dict[str, str]
    ) -> Dict[str, str]:
        """Return a certificate or ticket piece whose keys all render as arguments.

        Args:
            block_name: The role block read, ``server`` or ``client``.
            name: The piece's dotted name in the block, such as
                ``certificates.cert`` or ``ticket_file``.
            piece: The piece read from the block.
            default: The rfc9000 piece, holding ``param`` and ``file``.

        Returns:
            ``default``, with no warning, when ``piece`` is missing or null,
            and with a warning naming the service, the block and the piece
            when ``piece`` is present but is not a mapping. Otherwise a mapping
            of each of ``default``'s keys to the piece's value, or to the
            default's value, with a warning naming the service, the block and
            the key, when the piece's value is not text that :func:`_is_text`
            accepts.
        """
        if piece is None:
            return default
        if not isinstance(piece, dict):
            self.logger.warning(
                "%s: the version config's %s block has no usable %s (%r); "
                "the rfc9000 default %r applies",
                self.service_name,
                block_name,
                name,
                piece,
                default,
            )
            return default
        filled = {}
        for key, default_value in default.items():
            value = piece.get(key)
            if not _is_text(value):
                self.logger.warning(
                    "%s: the version config's %s block has no usable %s.%s "
                    "(%r); the rfc9000 default %r applies",
                    self.service_name,
                    block_name,
                    name,
                    key,
                    value,
                    default_value,
                )
                value = default_value
            filled[key] = value
        return filled

    def generate_run_command(self) -> Dict[str, Any]:
        """Render the run command of the configured role from the plugin's templates.

        Every role but ``server`` (``client``, or ``peer``) reads the client
        block of the service's version; the server reads the server block.
        The binary, working directory, certificate, ALPN, additional
        parameters, interface and port come from that block, and the client
        also takes its ticket file, its initial version and its target. A
        version with no block for the role runs the rfc9000 block's binary,
        certificate, ALPN, port and ticket file, with no warning. A block
        that leaves out its certificates, its cert or key, its ticket file,
        its ALPN or its network, or sets one of them to null, takes the
        rfc9000 piece with no warning; a block that leaves out its network or
        its interface renders no interface option. A block that leaves out
        its binary, or has a network but leaves out its port, takes the
        rfc9000 piece with a warning, as below.

        A block whose binary directory or name is missing or is not non-empty
        text free of whitespace, or whose binary is not a mapping, takes that
        key (or both) from the rfc9000 binary, with a warning naming each key.
        A certificates, cert, key or ticket file piece that is present but is
        not a mapping takes the rfc9000 piece, with a warning naming the
        service, the block and the piece. A certificate or ticket piece whose
        param or file is missing or is not text takes that key from the
        rfc9000 piece, and an ALPN that is not a mapping of text param and
        value takes the rfc9000 ALPN, each with a warning naming the service,
        the block and the key. An interface that is not a mapping of a text
        param and a value that is text or an integer of 0 or more (an
        interface index) renders no interface option, with such a warning. A
        port that is missing or not a number in 1-65535 (as text, one to five
        digits), or a network that is not a mapping, takes the rfc9000 port,
        with a warning naming ``network.port``.

        The client names its server with the ``@{<target>:ip}`` placeholder,
        which the network environment replaces with the server's address, or
        ``localhost`` when it has no target.

        Returns:
            Dictionary with ``working_dir``, ``command_binary`` (picoquicdemo's
            absolute path), ``command_args``, ``timeout`` and an empty
            ``environment``.

        Raises:
            ValueError: When the block's ``protocol`` is not a mapping, or its
                ``additional_parameters`` is not text (``0``, ``False`` and an
                empty list included) or cannot be split into shell words (an
                unbalanced quote), or when the rendered arguments cannot be
                split into shell words (a quote in one of the block's values),
                or when the client's ``protocol.target``, from the experiment
                config, holds an unbalanced quote.
        """
        block_name = "server" if self.role == "server" else "client"
        defaults = _DEFAULT_ROLE_PARAMS[block_name]
        block = getattr(
            getattr(self.service_config_to_test, "version", None), block_name, None
        )
        role_params = block if isinstance(block, dict) and block else defaults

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
                value = _DEFAULT_BINARY[key]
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
            protocol_params = {}
        if not isinstance(protocol_params, dict):
            raise ValueError(
                f"{self.service_name}: the version config's {block_name} "
                f"protocol {protocol_params!r} is not a mapping"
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

        raw_certificates = role_params.get("certificates")
        if raw_certificates is not None and not isinstance(raw_certificates, dict):
            self.logger.warning(
                "%s: the version config's %s block has no usable certificates "
                "(%r); the rfc9000 default %r applies",
                self.service_name,
                block_name,
                raw_certificates,
                defaults["certificates"],
            )
        certificates = _piece(role_params, defaults, "certificates")
        cert_piece = self._text_piece(
            block_name,
            "certificates.cert",
            certificates.get("cert"),
            _DEFAULT_CERTIFICATES["cert"],
        )
        key_piece = self._text_piece(
            block_name,
            "certificates.key",
            certificates.get("key"),
            _DEFAULT_CERTIFICATES["key"],
        )

        alpn = protocol_params.get("alpn")
        if alpn is None:
            alpn = defaults["protocol"]["alpn"]
        elif not _is_option(alpn):
            self.logger.warning(
                "%s: the version config's %s block has no usable protocol.alpn "
                "(%r); the rfc9000 default %r applies",
                self.service_name,
                block_name,
                alpn,
                defaults["protocol"]["alpn"],
            )
            alpn = defaults["protocol"]["alpn"]

        # A block that leaves its network out takes the rfc9000 port, silently.
        raw_network = role_params.get("network")
        network = raw_network if isinstance(raw_network, dict) else {}
        port = network.get("port")
        if raw_network is None:
            port = defaults["network"]["port"]
        elif not _is_port(port):
            if isinstance(raw_network, dict):
                found = repr(port)
            else:
                found = f"network {raw_network!r} is not a mapping"
            port = defaults["network"]["port"]
            self.logger.warning(
                "%s: the version config's block has no usable network.port "
                "(%s); the rfc9000 default %r applies",
                self.service_name,
                found,
                port,
            )

        # The rfc9000 defaults hold no interface, so an unusable one renders
        # no interface option.
        interface = network.get("interface")
        if interface is not None and not _is_interface(interface):
            self.logger.warning(
                "%s: the version config's %s block has no usable "
                "network.interface (%r); no interface option is rendered",
                self.service_name,
                block_name,
                interface,
            )
            interface = None

        template_params: Dict[str, Any] = {
            "certificates": {
                "cert_param": cert_piece["param"],
                "cert_file": cert_piece["file"],
                "key_param": key_piece["param"],
                "key_file": key_piece["file"],
            },
            "protocol": {
                "alpn": alpn,
                "additional_parameters": additional_parameters,
            },
            "network": {"port": port, "interface": interface},
        }

        target = None
        if block_name == "client":
            ticket_file = self._text_piece(
                block_name,
                "ticket_file",
                role_params.get("ticket_file"),
                defaults["ticket_file"],
            )
            protocol_target = self.service_config_to_test.protocol.target
            # The network environment replaces this placeholder with the
            # server's address. protocol.target is a service name and must hold
            # no whitespace, quote or backslash: the placeholder is left
            # unquoted below, since the environment's replacement would keep
            # any quotes around it.
            target = f"@{{{protocol_target}:ip}}" if protocol_target else "localhost"
            # The target comes from the experiment config, not the version
            # config, so a quote in it is named here rather than blamed on the
            # block when the rendered arguments are split below.
            try:
                shlex.split(target)
            except ValueError as error:
                raise ValueError(
                    f"{self.service_name}: the experiment config's "
                    f"protocol.target {protocol_target!r} cannot be split into "
                    f"shell words ({error})"
                ) from error
            template_params.update(
                {
                    "ticket_file": {
                        "param": ticket_file["param"],
                        "file": ticket_file["file"],
                    },
                    "initial_version": role_params.get("initial_version"),
                    "target": target,
                }
            )
            template_name = "client_command.jinja"
        else:
            template_name = "server_command.jinja"

        # The templates hold the arguments only. The version config's
        # additional_parameters holds several options and is split on its
        # spaces here by design; its other values are rendered as they stand
        # and must hold no whitespace, quote or backslash. shlex.split reads a
        # backslash as an escape and says nothing: one at a value's end joins
        # the next option to the value, and one inside a value is dropped.
        # Each part is shell-quoted below, except the client's target
        # placeholder.
        rendered = self.render_commands(
            params=template_params, template_name=template_name
        )
        try:
            command_parts = shlex.split(rendered)
        except ValueError as error:
            raise ValueError(
                f"{self.service_name}: the version config's {block_name} block "
                "renders arguments that cannot be split into shell words "
                f"({error})"
            ) from error
        self.working_dir = working_dir

        return {
            "working_dir": working_dir,
            "command_binary": posixpath.normpath(
                posixpath.join(working_dir, binary["name"])
            ),
            "command_args": " ".join(
                part if part == target else shlex.quote(part) for part in command_parts
            ),
            "timeout": self.service_config_to_test.timeout,
            "environment": {},
        }

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get phase-based output patterns for PicoQUIC Shadow service.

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
            ("picoquic_binary", "artifacts/picoquicdemo"),
            ("shadow_logs", "artifacts/shadow.*"),
            ("shadow_config", "artifacts/shadow.config.xml"),
            ("analysis", "artifacts/analysis_{service_name}.json"),
        ]

    def generate_post_run_commands(self) -> List[str]:
        """Shadow-specific post-run cleanup with phase-based output organization."""
        return [
            # Create artifacts directory
            "mkdir -p /app/logs/artifacts;",
            # Copy binary to artifacts (not root logs)
            "cp /opt/picoquic/picoquicdemo /app/logs/artifacts/picoquicdemo 2>/dev/null || true;",
            # Copy Shadow simulation files to artifacts
            'find /tmp -name "shadow.*" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
            # Copy any QUIC logs to artifacts
            'find /tmp -name "*.qlog" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
        ]

    def _do_prepare(self, plugin_manager=None):
        """Prepare the PicoQUIC Shadow service."""
        pass

    def get_supported_features(self) -> dict:
        """Get Shadow-specific supported features."""
        features = super().get_supported_features()
        # Shadow simulation features
        features.update(
            {
                "shadow": True,
                "network_simulation": True,
                "deterministic": True,
                "scalable": True,
            }
        )
        return features
