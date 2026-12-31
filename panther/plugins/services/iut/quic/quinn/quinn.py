"""Refactored Quinn service manager using base classes."""

import posixpath
import re
import shlex
from typing import Any, Callable, Dict, List, Optional, Tuple

from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.services.base.rust_quic_base import RustQUICServiceManager
from panther.plugins.services.base.rust_quic_host_checks import (
    host_and_port,
    is_listen_host,
    is_path_text,
    usable_target,
)
from panther.plugins.services.iut.iut_event_mixin import IUTManagerEventMixin
from panther.plugins.services.iut.iut_service_manager_mixin import (
    IUTServiceManagerMixin,
)

# The role blocks used when the service has no version config for its role:
# the rfc9000 version config's blocks. server and client are examples of
# quinn's quinn package, which the image builds into the workspace's
# target/debug/examples/. The client is PANTHER's copy of the example client,
# whose --insecure accepts any server certificate. A role block that lacks
# the binary's directory or name, the port or (for the server) the address
# takes that piece from here; its additional parameters are its own, and a
# block without them passes none, with a warning.
_DEFAULT_ROLE_PARAMS: Dict[str, Dict[str, Any]] = {
    "server": {
        "protocol": {"additional_parameters": ""},
        "binary": {"dir": "/opt/quinn", "name": "target/debug/examples/server"},
        "network": {"host": "0.0.0.0", "port": 4443},
    },
    "client": {
        "protocol": {"additional_parameters": "--insecure"},
        "binary": {"dir": "/opt/quinn", "name": "target/debug/examples/client"},
        "network": {"port": 4443},
    },
}

# The directory the server serves files from, which the image makes and
# writes index.html into.
_ROOT = "/var/www"

# The configuration fields the run command does not read, each with the
# reason a warning gives when one is set.
_UNREAD_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("max_concurrent_streams", "quinn's example server has no such option"),
    ("host", "the client connects to the service's protocol.target"),
    ("port", "the port comes from the version config's network.port"),
    (
        "path",
        "the client requests /index.html, the object the image writes",
    ),
    ("requests", "quinn's example client has no such option"),
    ("concurrent", "quinn's example client has no such option"),
    ("interval", "quinn's example client has no such option"),
)

# A port quinn can listen on or connect to: a number in 1-65535. As text it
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


def _is_binary_dir(value: Any) -> bool:
    """Return whether a role block's binary directory is usable.

    The binary is the command's, which the entrypoint checks with ldd before
    the run, and ldd needs a path to the file: an absolute directory keeps
    the binary's path absolute whatever its name.

    Args:
        value: The ``binary.dir`` read from a role block.

    Returns:
        True for text that :func:`is_path_text` accepts and that starts with
        ``/``; False for anything else (a relative directory such as
        ``opt/quinn`` or ``.``).
    """
    return is_path_text(value) and value.startswith("/")


def _is_binary_name(value: Any, directory: str) -> bool:
    """Return whether a role block's binary name is usable in a directory.

    Args:
        value: The ``binary.name`` read from a role block.
        directory: The binary's directory, normalised and absolute.

    Returns:
        True for relative text that :func:`is_path_text` accepts and whose
        normalised join with ``directory`` is a path below it; False
        otherwise: an absolute name, which would leave the directory out,
        or a name such as ``.``, ``..`` or ``target/..``, which would make
        the binary the directory itself or a directory above it.
    """
    if not is_path_text(value) or value.startswith("/"):
        return False
    path = posixpath.normpath(posixpath.join(directory, value))
    return posixpath.commonpath([path, directory]) != path


@register_plugin(
    plugin_type=PluginType.IUT,
    name="quinn",
    version="2.0.0",
    description="Quinn - Async-friendly QUIC implementation in Rust ",
    author="PANTHER Team",
    dependencies=["docker"],
    supported_protocols=["quic"],
    capabilities=["rfc9000", "0rtt", "migration", "async"],
)
class QuinnServiceManager(
    IUTServiceManagerMixin,
    ServiceManagerDockerMixin,
    IUTManagerEventMixin,
    RustQUICServiceManager,
):
    """Refactored Quinn service manager with minimal code."""

    def _get_implementation_name(self) -> str:
        return "quinn"

    def _get_cargo_bin_name(self) -> str:
        # Quinn uses different examples for client and server
        return "server" if self.role == "server" else "client"

    def _get_server_specific_args(self, **kwargs) -> List[str]:
        """Return the server's positional argument.

        Args:
            **kwargs: Unused.

        Returns:
            The directory the server serves, ``/var/www``, where the image
            writes the ``index.html`` the client requests.
        """
        return [_ROOT]

    def _get_client_specific_args(self, **kwargs) -> List[str]:
        """Return the client options that the configuration's fields set.

        Args:
            **kwargs: Unused.

        Returns:
            An empty list: the client's options come from the version
            config's ``additional_parameters``, and its URL from the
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
                the value must pass, such as :func:`_is_port` or
                :func:`is_path_text`.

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
        """Render the run command of the configured role from quinn's templates.

        The role comes from the configuration's ``protocol.role``. quinn has
        a server example and a client example; every role but ``server``
        (``client``, or ``peer``) runs the client and reads the version
        config's client block. That block names the binary (``binary.dir``,
        also the working directory, and ``binary.name``), the port, the
        server's listening address and the additional parameters. The server
        serves ``/var/www``, listens on that address and port, and loads the
        certificate and key the compose environment mounts; the client
        requests ``/index.html`` from ``protocol.target`` (``localhost``
        when unset), a bare IPv6 address put in brackets in the URL and a
        bracketed one kept as it stands. A ``protocol.target`` holding a
        dollar sign is not passed, with a warning that names the dollar sign;
        any other target that is not a host name (ASCII letters, digits,
        ``.``, ``_`` and ``-``), an IPv4 address or an IPv6 address without a
        zone id, bare or in brackets, is not passed either, with a warning
        that says so. In both cases ``localhost`` is requested instead. Without a
        block for the role, the rfc9000 version config's blocks are used; a
        block for the role that is null, empty or not a mapping is used the
        same way, with a warning naming the role and the value. A block
        that lacks the binary's directory or name, the port or (for the
        server) the address, whose binary directory is not absolute, whose
        binary name is absolute or joins the directory into the directory
        itself or a directory above it (``.``, ``..``, ``target/..``), whose
        binary directory, name or address is not non-empty text free of
        whitespace, quotes, backslashes, dollar signs and backquotes, whose
        address is not an IP address (an IPv4 one, or an IPv6 one without a
        zone id, bare or in brackets), or whose port is not a number in
        1-65535 (as text, one to five digits), takes that piece from them,
        with a warning naming the key. A block without
        ``protocol.additional_parameters`` (or with a null one) passes none,
        with a warning. The additional parameters are passed as written, a
        dollar sign included: the entrypoint escapes the command's
        backslashes, double quotes and backquotes but leaves each dollar
        sign live on purpose, so a dollar sign in the parameters expands in
        the container's shell, even inside the quotes the command puts
        around each word. The working directory and the binary's
        path are normalised with POSIX rules, as they are paths inside the
        Linux container, and a working directory that starts with exactly two
        slashes, which those rules keep, starts with one. Each configuration
        field the command does not read (``max_concurrent_streams``,
        ``host``, ``port``, ``path``, ``requests``, ``concurrent`` and
        ``interval``) that is set and not null is named in a warning.

        Returns:
            Dictionary with ``working_dir``, ``command_binary``,
            ``command_args``, ``timeout`` and ``environment`` (empty: the
            Rust variables reach the container through the manager's
            environments).

        Raises:
            ValueError: When the block's ``protocol`` is not a mapping, or its
                ``additional_parameters`` is not text (``0``, ``False`` and an
                empty list included) or cannot be split into shell words (an
                unbalanced quote).
        """
        params = self._extract_common_params()

        for field, reason in _UNREAD_FIELDS:
            value = getattr(self.service_config_to_test, field, None)
            if value is not None:
                self.logger.warning(
                    "%s: the configuration's %s (%r) is not read: %s",
                    self.service_name,
                    field,
                    value,
                    reason,
                )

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
        }
        if role == "server":
            host = self._role_piece(
                role_params, defaults, "network.host", is_listen_host
            )
            template_params.update(
                {
                    "listen": host_and_port(host, port),
                    "cert_file": params["cert_file"],
                    "key_file": params["key_file"],
                    "role_args": self._get_server_specific_args(),
                }
            )
            template_name = "server_command.jinja"
        else:
            target = usable_target(
                self.logger,
                self.service_name,
                self.service_config_to_test.protocol.target or params["host"],
                params["host"],
            )
            template_params.update(
                {
                    "url": f"https://{host_and_port(target, port)}/index.html",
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
        """Extract Quinn-specific parameters."""
        params = super()._extract_common_params(**kwargs)

        # Quinn-specific async runtime settings
        params["tokio_threads"] = kwargs.get("tokio_threads", "auto")
        params["async_runtime"] = kwargs.get("async_runtime", "tokio")

        return params

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get phase-based output patterns for Quinn service.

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
            ("keylog", "artifacts/*.keylog"),
            ("sslkeylog", "artifacts/sslkeylogfile.txt"),
            ("keys", "artifacts/*keys.log"),
            ("pcap", "artifacts/{service_name}.pcap"),
            ("rust_binaries", "artifacts/examples/"),
            ("cargo_target", "artifacts/target/"),
            ("analysis", "artifacts/analysis_{service_name}.json"),
        ]

    def generate_post_run_commands(self) -> List[str]:
        """Quinn post-run cleanup with phase-based output organization."""
        return [
            # Create artifacts directory
            "mkdir -p /app/logs/artifacts;",
            # Copy any QUIC logs to artifacts (not root logs)
            'find /tmp -name "*.qlog" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
            # Copy key logs to artifacts
            'find /tmp -name "*.keylog" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
            # Copy Rust binaries to artifacts
            "cp -r /opt/quinn/target/release/examples /app/logs/artifacts/ 2>/dev/null || true;",
        ]

    def _do_prepare(self, plugin_manager=None):
        """Prepare the Quinn service."""
        pass

    def get_supported_features(self) -> dict:
        """Get Quinn-specific supported features."""
        features = super().get_supported_features()
        # Quinn has excellent async support
        features.update(
            {
                "async": True,
                "tokio": True,
                "concurrent_streams": True,
                "connection_pooling": True,
                "performance": True,
            }
        )
        return features
