"""Refactored aioquic service manager using base classes."""

import os
import re
import shlex
from typing import Any, Callable, Dict, List, Optional, Tuple

from panther.config.core.models.service import (
    normalised_container_path,
    volume_mount_target,
)
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType
from panther.plugins.services.base.python_quic_base import PythonQUICServiceManager
from panther.plugins.services.iut.iut_event_mixin import IUTManagerEventMixin
from panther.plugins.services.iut.iut_service_manager_mixin import (
    IUTServiceManagerMixin,
)

# The role blocks used when the service has no version config for its role:
# the rfc9000 version config's blocks. The interpreter is the image's link to
# its Python's own executable (the python3 on the image's PATH is a pyenv shim,
# a bash script the entrypoint's ldd check refuses); it runs the example
# program binary.dir and binary.name name. --legacy-http makes both programs
# offer the ALPN hq-interop, the one the Ivy QUIC tester offers, in place of h3;
# on the client, the configuration's client_legacy_http decides it whatever the
# block says. A role block that lacks a piece of the binary, the port or (for
# the server) the address takes that piece from here; its additional
# parameters are its own.
_DEFAULT_ROLE_PARAMS: Dict[str, Dict[str, Any]] = {
    "server": {
        "protocol": {"additional_parameters": "--legacy-http"},
        "binary": {
            "interpreter": "/usr/local/bin/aioquic-python",
            "dir": "/opt/aioquic/examples",
            "name": "http3_server.py",
        },
        "network": {"host": "0.0.0.0", "port": 4443},
    },
    "client": {
        "protocol": {"additional_parameters": "--legacy-http"},
        "binary": {
            "interpreter": "/usr/local/bin/aioquic-python",
            "dir": "/opt/aioquic/examples",
            "name": "http3_client.py",
        },
        "network": {"port": 4443},
    },
}

# The directory the client writes each response into: the entrypoint creates
# it before the run, and the example client requires it to exist.
_DEFAULT_OUTPUT_DIR = "/app/logs/artifacts"

# The PYTHONPATH the interpreter runs with: the clone pip installed aioquic
# from.
_DEFAULT_PYTHON_PATH = "/opt/aioquic"

# The characters a configured PYTHONPATH may not hold besides whitespace: quotes
# and characters a shell reads.
_SHELL_CHARACTERS = frozenset("'\"$`;&|<>()")

# The option of both programs that offers the ALPN hq-interop in place of h3.
_LEGACY_HTTP = "--legacy-http"

# What parts the run command's arguments into words when http3 is read from
# them: whitespace, quotes and the shell's operators. A command_override need
# not split as shell words.
_ARGUMENT_BREAKS = re.compile(r"""[\s'"`;&|()<>]+""")

# The configuration's switches that no example program has an option for.
_UNAPPLIED_SWITCHES = (
    "enable_http3",
    "enable_websockets",
    "enable_priority",
    "enable_push",
    "enable_datagram",
)

# The pair a configuration saved by an older PANTHER names: aioquic's former
# defaults, in a folder nothing mounts unless a volume of the service does.
_FORMER_CERTIFICATE_FOLDER = "/certs"
_FORMER_PAIR = (
    f"{_FORMER_CERTIFICATE_FOLDER}/cert.pem",
    f"{_FORMER_CERTIFICATE_FOLDER}/key.pem",
)

# A port the example programs can listen on or connect to: a number in
# 1-65535. As text it has at most five digits, so int() never meets a string
# longer than Python's digit limit; a zero-padded port longer than five
# characters is not usable either.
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
    """Return whether a role block's binary piece or server address is usable.

    The templates render the interpreter and the program's path unquoted and
    the run command is split into shell words with shlex, so a space, a tab, a
    carriage return or a line feed in them would split them into a path and
    arguments. Any other whitespace (str.isspace, such as U+00A0) is no word
    boundary for shlex, but the path may not hold it either. The server's
    address is one word as well.

    Args:
        value: The ``binary.interpreter``, ``binary.dir``, ``binary.name`` or
            ``network.host`` read from a role block.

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


def _is_absolute_path_text(value: Any) -> bool:
    """Return whether a role block's interpreter is usable.

    The interpreter is the command's binary, which the entrypoint checks with
    ldd before the run, and ldd needs a path to the file.

    Args:
        value: The ``binary.interpreter`` read from a role block.

    Returns:
        True for text that :func:`_is_path_text` accepts and that starts with
        ``/``; False for anything else (a bare name such as ``python3``, or a
        relative path).
    """
    return _is_path_text(value) and value.startswith("/")


def _is_environment_path(value: str) -> bool:
    """Return whether a configured PYTHONPATH is a plain list of paths.

    A plain one holds no whitespace, no quote and none of the characters below,
    which a shell reads.

    Args:
        value: The ``python_path`` read from the configuration, holding a
            character other than whitespace.

    Returns:
        True when the value holds no whitespace and none of ``'``, ``"``,
        ``$``, a backquote, ``;``, ``&``, ``|``, ``<``, ``>``, ``(`` or ``)``;
        False otherwise.
    """
    return not any(char.isspace() or char in _SHELL_CHARACTERS for char in value)


def _filled(value: Any) -> Optional[str]:
    """Return a configured path, or None when it is not text with something in it.

    Args:
        value: A path field read from the configuration.

    Returns:
        The value when it is text holding a character other than whitespace;
        None for None, an empty or blank string, or anything that is not text.
    """
    return value if isinstance(value, str) and value.strip() else None


@register_plugin(
    plugin_type=PluginType.IUT,
    name="aioquic",
    version="2.0.0",
    description="aioquic - Python QUIC implementation with asyncio ",
    author="PANTHER Team",
    dependencies=["docker"],
    supported_protocols=["quic"],
    capabilities=["rfc9000", "0rtt", "migration", "asyncio"],
)
class AioquicServiceManager(
    IUTServiceManagerMixin,
    ServiceManagerDockerMixin,
    IUTManagerEventMixin,
    PythonQUICServiceManager,
):
    """Refactored aioquic service manager with minimal code."""

    # Whether the last run command built offers h3; None before the first one.
    _http3: Optional[bool] = None

    def _get_implementation_name(self) -> str:
        return "aioquic"

    def _get_python_module(self) -> str:
        # aioquic uses different examples for client and server
        return (
            "aioquic.http3.server" if self.role == "server" else "aioquic.http3.client"
        )

    def _get_binary_name(self) -> str:
        """Aioquic uses example scripts."""
        if self.role == "server":
            return "python /opt/aioquic/examples/http3_server.py"
        else:
            return "python /opt/aioquic/examples/http3_client.py"

    def _get_server_specific_args(self, **kwargs) -> List[str]:
        """Return the server options that the configuration's fields set.

        The server has no field for ``--legacy-http``: the version config's
        server block passes it in its additional parameters, or does not.

        Args:
            **kwargs: Unused.

        Returns:
            ``--verbose`` when ``verbose`` is set, and ``--secrets-log <file>``
            when ``secrets_log`` names a file.
        """
        config = self.service_config_to_test
        args = []
        if getattr(config, "verbose", False):
            args.append("--verbose")
        secrets_log = _filled(getattr(config, "secrets_log", None))
        if secrets_log:
            args.extend(["--secrets-log", secrets_log])
        return args

    def _get_client_specific_args(self, **kwargs) -> List[str]:
        """Return the client options that the configuration's fields set.

        Args:
            **kwargs: Unused.

        Returns:
            ``--output-dir <dir>`` (``client_output_dir``, or
            ``/app/logs/artifacts`` when it holds no path), ``--verbose`` when
            ``verbose`` is set, ``--secrets-log <file>`` when ``secrets_log``
            names a file, ``--insecure`` when ``client_insecure`` is set and
            ``--legacy-http`` when ``client_legacy_http`` is set (it is by
            default).
        """
        config = self.service_config_to_test
        output_dir = (
            _filled(getattr(config, "client_output_dir", None)) or _DEFAULT_OUTPUT_DIR
        )
        args = ["--output-dir", output_dir]
        if getattr(config, "verbose", False):
            args.append("--verbose")
        secrets_log = _filled(getattr(config, "secrets_log", None))
        if secrets_log:
            args.extend(["--secrets-log", secrets_log])
        if getattr(config, "client_insecure", True):
            args.append("--insecure")
        if getattr(config, "client_legacy_http", True):
            args.append(_LEGACY_HTTP)
        return args

    def _server_credentials(self, params: Dict[str, Any]) -> Tuple[str, str]:
        """Return the certificate and private key files the server loads.

        When exactly one of the two differs from its default, a warning names
        both: the server may load a certificate and a key from different
        folders, which are not a pair. Another warning names both when they
        are ``/certs/cert.pem`` and ``/certs/key.pem``, aioquic's former
        defaults, and no volume of the service mounts on /certs, above it, or
        on either file. Each path is compared once normalised, so another
        spelling of a path (such as ``/opt/certs/./cert.pem`` or
        ``//opt/certs/cert.pem``) counts as that path. Nothing is refused, and
        each path is returned as configured.

        Args:
            params: The common parameters, whose ``cert_file`` and
                ``key_file`` name the files the compose environment mounts.

        Returns:
            The ``server_certificate`` and ``server_private_key`` of the
            configuration, each when it holds a path; otherwise the mounted
            certificate or key.
        """
        config = self.service_config_to_test
        certificate = (
            _filled(getattr(config, "server_certificate", None)) or params["cert_file"]
        )
        private_key = (
            _filled(getattr(config, "server_private_key", None)) or params["key_file"]
        )
        pair = (
            normalised_container_path(certificate),
            normalised_container_path(private_key),
        )
        certificate_is_default = pair[0] == normalised_container_path(
            params["cert_file"]
        )
        private_key_is_default = pair[1] == normalised_container_path(
            params["key_file"]
        )
        if certificate_is_default != private_key_is_default:
            self.logger.warning(
                "%s: only one of server_certificate (%r) and server_private_key "
                "(%r) differs from its default; the server may load a "
                "certificate and a key that are not a pair",
                self.service_name,
                certificate,
                private_key,
            )
        elif pair == _FORMER_PAIR and not self._mounts_the_former_pair():
            self.logger.warning(
                "%s: server_certificate (%r) and server_private_key (%r) name "
                "files that no volume of the service mounts; remove both settings "
                "to load the pair PANTHER mounts at /opt/certs under Docker Compose",
                self.service_name,
                certificate,
                private_key,
            )
        return certificate, private_key

    def _mounts_the_former_pair(self) -> bool:
        """Return whether a volume mounts on /certs, above it, or on either file.

        Docker Compose expands a variable in the container path at deploy, so a
        path holding one counts when the text before it could lead to a file of
        the pair.
        """
        targets = {"/", _FORMER_CERTIFICATE_FOLDER, *_FORMER_PAIR}
        for volume in self.volumes:
            target = volume_mount_target(volume)
            literal, variable, _ = target.partition("$")
            if target in targets or (
                variable and any(path.startswith(literal) for path in _FORMER_PAIR)
            ):
                return True
        return False

    def _warn_unapplied_switches(self) -> None:
        """Name the enable_* switches the configuration sets, in one warning.

        When enable_http3 is among them, the warning also names what decides
        HTTP/3.
        """
        fields_set = getattr(self.service_config_to_test, "model_fields_set", set())
        switches = [name for name in _UNAPPLIED_SWITCHES if name in fields_set]
        if switches:
            decides = (
                "; --legacy-http in the run command decides HTTP/3 "
                "(client_legacy_http for the client)"
                if "enable_http3" in switches
                else ""
            )
            self.logger.warning(
                "%s: the configuration sets %s, not applied: aioquic's example "
                "programs have no such option%s",
                self.service_name,
                ", ".join(switches),
                decides,
            )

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

    def _extract_common_params(self, **kwargs):
        """Extract aioquic-specific parameters.

        An empty or blank ``python_path`` takes the default ``/opt/aioquic``;
        one holding whitespace, a quote or a shell character takes it too,
        with a warning naming the key.

        Args:
            **kwargs: Passed to the base class's parameters.

        Returns:
            The base class's parameters with ``python_path`` and
            ``examples_dir``.
        """
        params = super()._extract_common_params(**kwargs)

        # Get plugin config values
        examples_dir = "/opt/aioquic/examples"

        python_path = _filled(getattr(self.service_config_to_test, "python_path", None))
        if python_path is None:
            python_path = _DEFAULT_PYTHON_PATH
        elif not _is_environment_path(python_path):
            self.logger.warning(
                "%s: the configuration's python_path %r holds whitespace, a "
                "quote or a shell character; the default %r applies",
                self.service_name,
                python_path,
                _DEFAULT_PYTHON_PATH,
            )
            python_path = _DEFAULT_PYTHON_PATH

        # Use direct attribute access on service_config_to_test
        examples_dir = getattr(
            self.service_config_to_test, "examples_dir", examples_dir
        )

        # aioquic-specific paths
        params["python_path"] = python_path
        params["examples_dir"] = examples_dir

        return params

    def generate_run_command(self) -> Dict[str, Any]:
        """Render the run command of the configured role from aioquic's templates.

        The role comes from the configuration's ``protocol.role``. aioquic has
        an example server and an example client; every role but ``server``
        (``client``, or ``peer``) runs the client and reads the version
        config's client block. That block names the interpreter, which is the
        command's binary, and the example program it runs (``binary.dir``,
        also the working directory, and ``binary.name``), the port, the
        server's listening address and the additional parameters. The server
        loads the configuration's ``server_certificate`` and
        ``server_private_key``, whose defaults are the files the compose
        environment mounts; the client requests ``/`` from
        ``protocol.target``. The configuration's fields add the role's
        options; on the client, ``client_legacy_http`` alone decides
        ``--legacy-http``, which is dropped from the block's additional
        parameters, while the server's block decides its own. Without a block
        for the role, the rfc9000 version config's blocks are used. A block
        that lacks the interpreter, the binary's directory or name, the port
        or (for the server) the address, whose interpreter is not an absolute
        path, whose interpreter, binary directory, name or address is not
        non-empty text free of whitespace, or whose port is not a number in
        1-65535 (as text, one to five digits), takes that piece from them,
        with a warning naming the key. One warning names the ``enable_*``
        switches the configuration sets, which no command reads.

        Returns:
            Dictionary with ``working_dir``, ``command_binary``,
            ``command_args``, ``timeout`` and ``environment`` (the Python path
            and unbuffered output the interpreter reads).

        Raises:
            ValueError: When the block's ``protocol`` is not a mapping, or its
                ``additional_parameters`` is not text (``0``, ``False`` and an
                empty list included) or cannot be split into shell words (an
                unbalanced quote).
        """
        params = self._extract_common_params()
        self._warn_unapplied_switches()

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
        interpreter = self._role_piece(
            role_params, defaults, "binary.interpreter", _is_absolute_path_text
        )
        working_dir = self._role_piece(
            role_params, defaults, "binary.dir", _is_path_text
        )
        program = self._role_piece(role_params, defaults, "binary.name", _is_path_text)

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
        if block_name == "client":
            # client_legacy_http decides the client's --legacy-http.
            additional_parameters = " ".join(
                shlex.quote(word)
                for word in shlex.split(additional_parameters)
                if word != _LEGACY_HTTP
            )

        port = int(self._role_piece(role_params, defaults, "network.port", _is_port))
        template_params = {
            "interpreter": interpreter,
            "program": os.path.normpath(os.path.join(working_dir, program)),
            "port": port,
            "additional_parameters": additional_parameters,
        }
        if role == "server":
            cert_file, key_file = self._server_credentials(params)
            template_params.update(
                {
                    "host": self._role_piece(
                        role_params, defaults, "network.host", _is_path_text
                    ),
                    "cert_file": cert_file,
                    "key_file": key_file,
                    "role_args": self._get_server_specific_args(),
                }
            )
            template_name = "server_command.jinja"
        else:
            target = self.service_config_to_test.protocol.target or params["host"]
            template_params.update(
                {
                    "url": f"https://{target}:{port}/",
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
            "environment": self._build_python_env_vars(params),
        }

    def apply_command_override(self, run_cmd: Dict[str, Any]) -> Dict[str, Any]:
        """Apply the service's command_override, and note whether h3 is offered.

        The answer is kept for :meth:`get_supported_features`, since Shadow later
        replaces the run command the manager holds.

        Args:
            run_cmd: The run command dict that generate_run_command returned.

        Returns:
            The run command dict of the base class, unchanged.
        """
        final = super().apply_command_override(run_cmd)
        self._http3 = _LEGACY_HTTP not in _ARGUMENT_BREAKS.split(final["command_args"])
        return final

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get phase-based output patterns for aioquic service.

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
            ("http3_logs", "artifacts/*http3*.log"),
            ("examples", "artifacts/examples/"),
            ("python_logs", "artifacts/*.log"),
            ("analysis", "artifacts/analysis_{service_name}.json"),
        ]

    def generate_post_run_commands(self) -> List[str]:
        """Aioquic post-run cleanup with phase-based output organization."""
        return [
            # Create artifacts directory
            "mkdir -p /app/logs/artifacts;",
            # Copy any QUIC logs to artifacts (not root logs)
            'find /tmp -name "*.qlog" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
            # Copy general logs to artifacts
            'find /tmp -name "*.log" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
            # Copy examples directory to artifacts
            "cp -r /opt/aioquic/examples /app/logs/artifacts/ 2>/dev/null || true;",
        ]

    def _do_prepare(self, plugin_manager=None):
        """Prepare the aioquic service."""
        pass

    def get_supported_features(self) -> dict:
        """Return the Python base class's features and ``http3``.

        Returns:
            The features, with ``http3`` true unless ``--legacy-http`` is a word
            of the run command's final arguments (a command_override's when the
            service sets one). Before the service's commands are built, the run
            command is generated once to read them.
        """
        features = super().get_supported_features()
        if self._http3 is None:
            self.apply_command_override(self.generate_run_command())
        features["http3"] = self._http3
        return features
