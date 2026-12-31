"""Refactored quic-go service manager using base classes."""

import ipaddress
import posixpath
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
# the rfc9000 version config's blocks. The image builds PANTHER's server main
# inside the quic-go tree, into server/server. It copies the client main beside
# it but does not build it, so client/client is not in the image (the build file
# says why). A role block that lacks the binary's directory or name or the port
# takes that piece from here; its additional parameters are its own, and a block
# without them passes none, with a warning.
_DEFAULT_ROLE_PARAMS: Dict[str, Dict[str, Any]] = {
    "server": {
        "protocol": {"additional_parameters": ""},
        "binary": {"dir": "/opt/quic-go", "name": "server/server"},
        "network": {"port": 4443},
    },
    "client": {
        "protocol": {"additional_parameters": ""},
        "binary": {"dir": "/opt/quic-go", "name": "client/client"},
        "network": {"port": 4443},
    },
}

# The certificate and private key the image copies in, which the server
# loads when the service does not generate new certificates.
_IMAGE_CERTIFICATE = "/certs/cert.pem"
_IMAGE_PRIVATE_KEY = "/certs/priv.key"

# The characters a binary path may not hold besides whitespace: quotes, the
# backslash, the dollar sign and the backquote.
_SHELL_CHARACTERS = frozenset("'\"\\$`")

# A port quic-go can listen on or connect to: a number in 1-65535. As text it
# has at most five digits, so int() never meets a string longer than Python's
# digit limit.
_DECIMAL = re.compile(r"[0-9]{1,5}")

# A host name the client may connect to: the characters of a Compose service
# name (ASCII letters and digits, '.', '_' and '-'), not starting with '-' or
# '.' and with no empty part between two dots. The client puts its address
# after https:// in the URL it requests, where any other character would end
# the host or change what it names, and Go's flag parsing would read an
# address starting with '-' as a flag. '.', '..' and 'a..b' name no host.
_HOST_NAME = re.compile(r"(?!.*\.\.)[A-Za-z0-9_][A-Za-z0-9._-]*")

# A dotted number, such as 999.1.1.1 or 1.2.3, that ipaddress did not accept as
# an IPv4 address is read as a mistyped address, not a host name, though
# Compose's schema accepts it as a service name. A name of digits alone, such
# as 123, stays a host name.
_DOTTED_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)+")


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
    """Return whether a role block's binary directory or name is usable text.

    The template renders the binary's path unquoted and the run command is
    split into shell words with shlex, so whitespace in it would split it into
    a path and arguments, and a quote or a backslash would be read by shlex.
    The entrypoint puts the working directory inside a double-quoted cd,
    where a double quote ends the word and a dollar sign or a backquote
    expands.

    Args:
        value: The ``binary.dir`` or ``binary.name`` read from a role block.

    Returns:
        True for non-empty text holding no whitespace, quote, backslash,
        dollar sign or backquote; False for anything else (a number, a
        boolean, a list, a mapping, an empty string, or text holding any of
        those characters).
    """
    return (
        isinstance(value, str)
        and value != ""
        and not any(char.isspace() or char in _SHELL_CHARACTERS for char in value)
    )


def _is_binary_dir(value: Any) -> bool:
    """Return whether a role block's binary directory is usable.

    The binary is the command's, which the entrypoint checks with ldd before
    the run, and ldd needs a path to the file: an absolute directory keeps
    the binary's path absolute whatever its name.

    Args:
        value: The ``binary.dir`` read from a role block.

    Returns:
        True for text that :func:`_is_path_text` accepts and that starts with
        ``/``; False for anything else (a relative directory such as
        ``opt/quic-go`` or ``.``).
    """
    return _is_path_text(value) and value.startswith("/")


def _is_binary_name(value: Any, directory: str) -> bool:
    """Return whether a role block's binary name is usable in a directory.

    Args:
        value: The ``binary.name`` read from a role block.
        directory: The binary's directory, normalised and absolute.

    Returns:
        True for relative text that :func:`_is_path_text` accepts and whose
        normalised join with ``directory`` is neither the directory nor a
        directory above it (a path beside the directory, such as ``../x``,
        is kept); False otherwise: an absolute name, which would leave the
        directory out, or a name such as ``.``, ``..`` or ``server/..``,
        which would make the binary the directory itself or a directory
        above it.
    """
    if not _is_path_text(value) or value.startswith("/"):
        return False
    path = posixpath.normpath(posixpath.join(directory, value))
    return posixpath.commonpath([path, directory]) != path


def _target_address(value: Any) -> Optional[str]:
    """Return the client's target as the address argument its main takes.

    PANTHER's client main writes its address argument into the URL
    ``https://<address>:<port>/index.html`` as it stands, so an IPv6 address
    goes in brackets, and Go's URL parser refuses a zone id there.

    Args:
        value: The service's ``protocol.target``.

    Returns:
        A host name (ASCII letters, digits, ``.``, ``_`` and ``-``, as a
        Compose service name holds, not starting with ``-`` or ``.``, with no
        empty part between two dots, and not a dotted number) or an IPv4
        address as it stands; an IPv6 address without a zone id, bare or
        in brackets, in brackets. None for anything else, such as ``.``,
        ``a..b``, a dotted number that is no IPv4 address (``999.1.1.1``,
        ``1.2.3``), a host given with its port (``name:4443``), an IPv6
        address with a zone id (``fe80::1%eth0``), unbalanced brackets, a
        dollar sign, or text holding ``@``, ``/``, ``?``, ``#`` or whitespace.
    """
    if not isinstance(value, str):
        return None
    bracketed = value.startswith("[") and value.endswith("]")
    try:
        address = ipaddress.ip_address(value[1:-1] if bracketed else value)
    except ValueError:
        if (
            bracketed
            or _HOST_NAME.fullmatch(value) is None
            or _DOTTED_NUMBER.fullmatch(value) is not None
        ):
            return None
        return value
    if isinstance(address, ipaddress.IPv4Address):
        return None if bracketed else value
    if address.scope_id is not None:
        return None
    return value if bracketed else f"[{value}]"


@register_plugin(
    plugin_type=PluginType.IUT,
    name="quic_go",
    version="2.0.0",
    description="quic-go - Go implementation of QUIC ",
    author="PANTHER Team",
    dependencies=["docker"],
    supported_protocols=["quic"],
    capabilities=["rfc9000", "0rtt", "migration"],
)
class QuicGoServiceManager(
    IUTServiceManagerMixin,
    ServiceManagerDockerMixin,
    IUTManagerEventMixin,
    BaseQUICServiceManager,
):
    """Refactored quic-go service manager with minimal code."""

    def _get_implementation_name(self) -> str:
        return "quic_go"

    def _get_binary_name(self) -> str:
        # PANTHER's server and client mains; the image builds only the server's
        return "server" if self.role == "server" else "client"

    def _get_server_specific_args(self, **kwargs) -> List[str]:
        """Return the server's certificate options.

        Args:
            **kwargs: Unused.

        Returns:
            ``-c <certificate> -k <private key>``: the files the network
            environment mounts in /opt/certs when the service generates new
            certificates, otherwise the pair the image copies to /certs.
            Localhost and Shadow move the /opt/certs paths to where they
            mount that pair. Of this service's image they take only /opt and
            /app/logs, so the container they start does not hold the /certs
            pair.
        """
        if getattr(self.service_config_to_test, "generate_new_certificates", False):
            params = self._extract_common_params()
            return ["-c", params["cert_file"], "-k", params["key_file"]]
        return ["-c", _IMAGE_CERTIFICATE, "-k", _IMAGE_PRIVATE_KEY]

    def _get_client_specific_args(self, **kwargs) -> List[str]:
        """Return the client options that the configuration's fields set.

        Args:
            **kwargs: Unused.

        Returns:
            An empty list: the client's options come from the version
            config's ``additional_parameters``, and its address from the
            service's ``protocol.target``.
        """
        return []

    def _get_role_params(self, role: str) -> Optional[Dict[str, Any]]:
        """Return the version config's block for a role.

        Args:
            role: ``"server"`` or ``"client"``.

        Returns:
            The role's block of the version config that the plugin factory
            attaches to the implementation, or None when there is none or the
            block is not a non-empty mapping. A block that is there but is
            null, empty or not a mapping (such as a text) is named in a
            warning, with the role.
        """
        version_config = (
            getattr(self.service_config_to_test.implementation, "version_config", None)
            or {}
        )
        if not isinstance(version_config, dict) or role not in version_config:
            return None
        block = version_config[role]
        if isinstance(block, dict) and block:
            return block
        self.logger.warning(
            "%s: the version config's %s block (%r) is not a non-empty "
            "mapping; the rfc9000 %s block applies",
            self.service_name,
            role,
            block,
            role,
        )
        return None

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
                the value must pass, such as :func:`_is_port`.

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
        """Render the run command of the configured role from quic-go's templates.

        The role comes from the configuration's ``protocol.role``. The image
        builds PANTHER's server main; it copies the client main but does not
        build it, so a client's command names a binary the image does not
        hold. Every role but ``server``
        (``client``, or ``peer``) runs the client and reads the version
        config's client block. That block names the binary (``binary.dir``,
        also the working directory, and ``binary.name``), the port and the
        additional parameters. The server listens on that port on every
        address, with the certificate and key the compose environment mounts
        in /opt/certs when the service generates new certificates and the
        image's /certs pair otherwise. The client requests ``/index.html``
        from ``protocol.target`` (``localhost`` when unset) on that port, its
        additional parameters before the address and the port, as Go's flag
        parsing stops at the first argument that is not a flag. A bare IPv6
        target is put in brackets and a bracketed one kept; a target that is
        not a host name (ASCII letters, digits, ``.``, ``_`` and ``-``, not
        starting with ``-`` or ``.``, with no empty part between two dots, and
        not a dotted number such as ``1.2.3``), an IPv4 address or an IPv6
        address without a zone id is not passed, with a warning, and
        ``localhost`` is requested
        instead. Without a block for the role, the rfc9000 version config's
        blocks are used; a block for the role that is null, empty or not a
        mapping is used the same way, with a warning naming the role and the
        value. A block that lacks the binary's directory or name or the port,
        whose binary directory is not absolute, whose binary name is absolute
        or joins the directory into the directory itself or a directory above
        it, whose binary directory or name is not non-empty text free of
        whitespace, quotes, backslashes, dollar signs and backquotes, or whose
        port is not a number in 1-65535 (as text, one to five digits), takes
        that piece from them, with a warning naming the key. A block without
        ``protocol.additional_parameters`` (or with a null one) passes none,
        with a warning. The additional parameters are passed as written. The
        working directory and the binary's path are normalised with POSIX
        rules, as they are paths inside the Linux container, and a working
        directory that starts with exactly two slashes, which those rules
        keep, starts with one.

        Returns:
            Dictionary with ``working_dir``, ``command_binary``,
            ``command_args``, ``timeout`` and ``environment`` (empty).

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
        working_dir = posixpath.normpath(
            self._role_piece(role_params, defaults, "binary.dir", _is_binary_dir)
        )
        # normpath keeps exactly two leading slashes, whose meaning POSIX
        # leaves to the system; Linux reads them as one.
        if working_dir.startswith("//"):
            working_dir = working_dir[1:]
        binary_name = self._role_piece(
            role_params,
            defaults,
            "binary.name",
            lambda value: _is_binary_name(value, working_dir),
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
            self.logger.warning(
                "%s: the version config's %s block has no "
                "protocol.additional_parameters; the command passes none "
                "(the rfc9000 block passes %r)",
                self.service_name,
                block_name,
                defaults["protocol"]["additional_parameters"],
            )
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

        port = int(self._role_piece(role_params, defaults, "network.port", _is_port))
        template_params = {
            "binary_path": posixpath.normpath(posixpath.join(working_dir, binary_name)),
            "additional_parameters": additional_parameters,
            "port": port,
        }
        if role == "server":
            template_params["role_args"] = self._get_server_specific_args()
            template_name = "server_command.jinja"
        else:
            target = self.service_config_to_test.protocol.target or params["host"]
            address = _target_address(target)
            if address is None:
                self.logger.warning(
                    "%s: the configuration's protocol.target %r is not a host "
                    "name, an IPv4 address or an IPv6 address without a zone "
                    "id; the default %r applies",
                    self.service_name,
                    target,
                    params["host"],
                )
                address = params["host"]
            template_params.update(
                {
                    "address": address,
                    "role_args": self._get_client_specific_args(),
                }
            )
            template_name = "client_command.jinja"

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
        """Extract Go-specific parameters."""
        params = super()._extract_common_params(**kwargs)

        # Go-specific environment
        params["go_path"] = kwargs.get("go_path", "/opt/quic-go")
        params["go_env"] = kwargs.get("go_env", {})

        return params

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get phase-based output patterns for quic-go service.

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
            ("go_binaries", "artifacts/server"),
            ("go_client", "artifacts/client"),
            ("go_modules", "artifacts/go.mod"),
            ("analysis", "artifacts/analysis_{service_name}.json"),
        ]

    def generate_post_run_commands(self) -> List[str]:
        """quic-go post-run cleanup with phase-based output organization."""
        return [
            # Create artifacts directory
            "mkdir -p /app/logs/artifacts;",
            # Copy binaries to artifacts (not root logs)
            "cp /opt/quic-go/server /app/logs/artifacts/ 2>/dev/null || true;",
            "cp /opt/quic-go/client /app/logs/artifacts/ 2>/dev/null || true;",
            # Copy Go module files to artifacts
            "cp /opt/quic-go/go.mod /app/logs/artifacts/ 2>/dev/null || true;",
            # Copy any QUIC logs to artifacts
            'find /tmp -name "*.qlog" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
        ]

    def _do_prepare(self, plugin_manager=None):
        """Prepare the quic-go service."""
        pass

    def get_supported_features(self) -> dict:
        """Get quic-go specific supported features."""
        features = super().get_supported_features()
        # PANTHER's mains serve and request HTTP/0.9 only, and neither writes
        # a qlog. The client's 0-RTT round always connects to port 4444.
        features.update(
            {
                "http3": False,
                "qlog": False,
                "golang": True,
                "performance": True,
                "memory_efficient": True,
                "concurrent": True,
            }
        )
        return features
