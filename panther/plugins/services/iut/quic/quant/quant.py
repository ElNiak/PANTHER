"""Refactored Quant service manager using base classes."""

import os
import re
import shlex
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from panther.config.core.models.service import (
    _refuse_a_volume_onto_a_mounted_path,
    normalised_container_path,
    volume_mount_target,
)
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

# The role blocks used when the service's version config has no block for its
# role: the rfc9000 version config's binary, interface and port, the server's
# certificates and qlog directory, and the client's QUIC version and root
# certificate. quant binds
# the loopback interface unless -i names another. A role block that lacks the
# binary, the interface, the port or (for the server) the certificate or key,
# or holds an empty or blank one, takes that piece from here, with a warning.
# The QUIC version, the root certificate and the qlog are not taken per piece: a
# client block without initial_version passes no -e, and quant's client then
# offers its own draft version; one without certificates.root_cert passes no -c,
# and the client then checks the server's certificate with the system's list; a
# server block without a usable logging.qlog passes no -q.
_DEFAULT_ROLE_PARAMS: Dict[str, Dict[str, Any]] = {
    "server": {
        "binary": {"dir": "/opt/quant/", "name": "bin/server"},
        "network": {"interface": {"param": "-i", "value": "eth0"}, "port": 4443},
        "certificates": {
            "cert": {"param": "-c", "file": "/opt/certs/cert.pem"},
            "key": {"param": "-k", "file": "/opt/certs/key.pem"},
        },
        "logging": {"qlog": {"param": "-q", "dir": "/app/logs/artifacts"}},
    },
    "client": {
        "initial_version": "0x00000001",
        "binary": {"dir": "/opt/quant/", "name": "bin/client"},
        "network": {"interface": {"param": "-i", "value": "eth0"}, "port": 4443},
        "certificates": {"root_cert": {"param": "-c", "file": "false"}},
    },
}

# What the version file held as the local_file of the server's certificate and
# key while nothing read it. PANTHER has no such files, and a configuration may
# hold a copy of the two values.
_FORMER_LOCAL_FILES = {
    "cert": "config/certs/cert.pem",
    "key": "config/certs/key.pem",
}

# The path the client requests when the configuration sets no request_path.
_DEFAULT_REQUEST_PATH = "/index.html"

# The server's root directory when the configuration sets no server_root, or
# an empty or whitespace-only one.
_DEFAULT_SERVER_ROOT = "/var/www"

# The characters of an RFC 3986 path that quote() would encode but a path
# keeps: '/' and pchar's sub-delims, ':' and '@'. quote() always keeps the
# unreserved letters, digits and "-._~". A request path holding one of the
# shell-significant characters below is refused before it is encoded.
_PATH_SAFE = "/:@!$&'()*+,;="

# The characters a shell reads as syntax in a run command argument, whitespace
# aside. Each argument of quant's run command is shell-quoted, and PANTHER's
# entrypoint keeps that quoting for bash -c, but it still expands a $ when it
# assigns the command, even inside the quotes. The server's root and the
# request path are refused at render when they hold one of these characters.
_SHELL_SIGNIFICANT = frozenset("'\"`$()&;|<>\\*")

# The glob and brace characters PANTHER also refuses in the server's root and in
# the client's ticket file and root certificate, which are passed as they stand
# (the request path percent-encodes them). Their quoting keeps bash -c from
# expanding them; the refusal is a check at render.
_ROOT_EXPANSIONS = frozenset("?[]{}")

# A percent-encoded octet already in a path, kept as it stands.
_PERCENT_ENCODED = re.compile(r"%[0-9A-Fa-f]{2}")


def _is_filled(value: Any) -> bool:
    """Return whether a role block's value is set.

    Args:
        value: A value read from a role block.

    Returns:
        False for None and for an empty or whitespace-only string; True
        otherwise.
    """
    if isinstance(value, str):
        return bool(value.strip())
    return value is not None


def _usable_qlog(block: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Return a server block's qlog option and directory, when both are set.

    quant's -q takes the directory its server writes qlogs into.

    Args:
        block: The version config's server block, or the rfc9000 default.

    Returns:
        A new mapping holding only the option (``param``) and the directory
        (``dir``) of the block's ``logging.qlog``, when both are text that is
        not empty or whitespace-only; any other key of the block's qlog is
        left out. Otherwise None, and the server passes no -q. The default's
        qlog is not taken in its place.
    """
    logging_block = block.get("logging")
    qlog = logging_block.get("qlog") if isinstance(logging_block, dict) else None
    if not isinstance(qlog, dict):
        return None
    param, directory = qlog.get("param"), qlog.get("dir")
    if (
        isinstance(param, str)
        and isinstance(directory, str)
        and param.strip()
        and directory.strip()
    ):
        return {"param": param, "dir": directory}
    return None


@register_plugin(
    plugin_type=PluginType.IUT,
    name="quant",
    version="2.0.0",
    description="Quant - Minimal QUIC implementation ",
    author="PANTHER Team",
    dependencies=["docker"],
    supported_protocols=["quic"],
    capabilities=["rfc9000", "0rtt", "migration"],
)
class QuantServiceManager(
    IUTServiceManagerMixin,
    ServiceManagerDockerMixin,
    IUTManagerEventMixin,
    BaseQUICServiceManager,
):
    """Refactored Quant service manager with minimal code."""

    #: The volumes among this server's that hold its own certificate and key; None
    #: until its command is made. An environment without volumes names them.
    own_certificate_mounts: Optional[List[str]] = None

    def _get_implementation_name(self) -> str:
        return "quant"

    def _get_binary_name(self) -> str:
        # Quant uses different binaries
        return "server" if self.role == "server" else "client"

    def _refuse_shell_characters(self, key: str, value: str) -> None:
        """Refuse a value holding whitespace or a character a shell reads as syntax.

        Args:
            key: The configuration key the value comes from, for the message.
            value: The value the run command carries as one argument.

        Raises:
            ValueError: When the value holds whitespace, a backslash or one
                of ``' " ` $ ( ) & ; | < > *``; the message names the service,
                the key, the value and the character.
        """
        # isspace() also refuses Unicode spaces (U+00A0 and others), which bash
        # does not split on; the refusal is kept, and the message says only
        # what PANTHER refuses.
        for char in value:
            if char in _SHELL_SIGNIFICANT or char.isspace():
                raise ValueError(
                    f"{self.service_name}: {key} {value!r} holds {char!r}; "
                    "PANTHER refuses whitespace and any of "
                    f"' \" ` $ ( ) & ; | < > * \\ in {key}"
                )

    def _get_server_specific_args(self, **kwargs) -> List[str]:
        """Return the server options that the configuration sets.

        Args:
            **kwargs: Unused.

        Returns:
            ``-d <root>``, quant's server root directory: the configuration's
            ``server_root``, else ``/var/www``. A root that is None, empty or
            whitespace-only counts as unset. quant's server exits when the
            directory does not exist.

        Raises:
            ValueError: When the root holds whitespace, a shell-significant
                character (see :meth:`_refuse_shell_characters`) or one of
                ``? [ ] { }``, or is not an absolute path (does not start
                with ``/``).
        """
        root = getattr(self.service_config_to_test, "server_root", None)
        if not _is_filled(root):
            root = _DEFAULT_SERVER_ROOT
        root_text = str(root)
        self._refuse_shell_characters("server_root", root_text)
        # The root is not percent-encoded, so a glob or brace character in it
        # is refused too, though its quoting keeps bash -c from expanding one
        # (the request path is encoded and starts with '/', so it needs no such
        # check).
        for char in root_text:
            if char in _ROOT_EXPANSIONS:
                raise ValueError(
                    f"{self.service_name}: server_root {root_text!r} holds "
                    f"{char!r}; PANTHER refuses a glob or brace character "
                    "(? [ ] { }) in quant's server root"
                )
        # The root reaches bash -c shell-quoted and holds no $ (refused above),
        # so the shell expands nothing in it. A leading '/' keeps out a relative
        # root and one that looks like one of quant's options (starting with
        # '-').
        if not root_text.startswith("/"):
            raise ValueError(
                f"{self.service_name}: server_root {root_text!r} is not an "
                "absolute path; quant's -d needs one that starts with '/'"
            )
        return ["-d", root]

    def _get_client_specific_args(self, **kwargs) -> List[str]:
        """Return the client options that the version config's block sets.

        quant's client takes the URLs it requests as positional arguments, not
        as options; the run command renders the URL from the host, the port
        and :meth:`_get_request_path`.

        Args:
            **kwargs: Unused.

        Returns:
            In this order: ``-3`` when ``protocol.alpn.value`` is ``h3``;
            ``-s <file>`` when ``ticket_file.file`` is set; ``-c <file>`` when
            ``certificates.root_cert.file`` is set, where ``false`` switches
            the check of the server's certificate off. A block's own ``param``
            takes the place of ``-s`` or ``-c``.

        Raises:
            ValueError: When one of the three entries is not a mapping, or a
                value in it is not text or holds whitespace, a shell-significant
                character (see :meth:`_refuse_shell_characters`) or one of
                ``? [ ] { }``; when a file is not an absolute path; or when the
                ALPN is neither ``h3`` nor ``hq-interop``.
        """
        block = self._get_role_params("client") or _DEFAULT_ROLE_PARAMS["client"]
        args = []
        alpn = self._client_argument(block, "protocol.alpn", "value")
        if alpn == "h3":
            args.append("-3")
        elif alpn not in (None, "hq-interop"):
            raise ValueError(
                f"{self.service_name}: the version config's client "
                f"protocol.alpn.value {alpn!r} is no ALPN quant can offer: "
                "write 'h3' or 'hq-interop'"
            )
        ticket = self._client_argument(block, "ticket_file", "file")
        if ticket:
            self._refuse_a_relative_file("ticket_file", ticket)
            args += [self._client_argument(block, "ticket_file", "param") or "-s"]
            args += [ticket]
        root_cert = "certificates.root_cert"
        if self._client_entry(block, root_cert).get("file") is False:
            # A false without quotes in the YAML file
            root_file = "false"
        else:
            root_file = self._client_argument(block, root_cert, "file")
        if root_file:
            if root_file != "false":
                self._refuse_a_relative_file(root_cert, root_file)
            args += [self._client_argument(block, root_cert, "param") or "-c"]
            args += [root_file]
        return args

    def _refuse_a_relative_file(self, entry: str, file: str) -> None:
        """Refuse a client's file that is not an absolute container path.

        Args:
            entry: The entry's dotted path in the client block.
            file: The entry's file.

        Raises:
            ValueError: When the file does not start with ``/``. quant would
                read ``~`` as it stands, and any name that starts with
                ``false`` as the switch.
        """
        if not file.startswith("/"):
            raise ValueError(
                f"{self.service_name}: the version config's client {entry}.file "
                f"{file!r} is not an absolute path in the container"
            )

    def _client_entry(self, block: Dict[str, Any], entry: str) -> Dict[str, Any]:
        """Return one entry of the client block.

        Args:
            block: The version config's client block, or the rfc9000 default.
            entry: The entry's dotted path in the block, such as
                ``certificates.root_cert``.

        Returns:
            The entry; an empty mapping when it is missing, None or blank.

        Raises:
            ValueError: When the entry is set but is not a mapping.
        """
        value: Any = block
        for part in entry.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if not _is_filled(value):
            return {}
        if not isinstance(value, dict):
            raise ValueError(
                f"{self.service_name}: the version config's client {entry} "
                f"{value!r} is not a mapping"
            )
        return value

    def _client_argument(
        self, block: Dict[str, Any], entry: str, field: str
    ) -> Optional[str]:
        """Return a field of one entry of the client block, checked as an argument.

        Args:
            block: The version config's client block, or the rfc9000 default.
            entry: The entry's dotted path in the block.
            field: The field of the entry to read.

        Returns:
            The field's text; None when the entry or the field is missing, None
            or blank.

        Raises:
            ValueError: When the entry is set but is not a mapping, or the field
                is not text, or holds whitespace, a shell-significant character
                (see :meth:`_refuse_shell_characters`) or one of
                ``? [ ] { }``.
        """
        text = self._client_entry(block, entry).get(field)
        if not _is_filled(text):
            return None
        key = f"the version config's client {entry}.{field}"
        if not isinstance(text, str):
            raise ValueError(f"{self.service_name}: {key} {text!r} is not text")
        self._refuse_shell_characters(key, text)
        for char in text:
            if char in _ROOT_EXPANSIONS:
                raise ValueError(
                    f"{self.service_name}: {key} {text!r} holds {char!r}; PANTHER "
                    f"refuses a glob or brace character (? [ ] {{ }}) in {key}"
                )
        return text

    def _mount_own_certificate(self, block: Dict[str, Any], files: List[str]) -> None:
        """Mount the user's own certificate and key for this server.

        Docker Compose mounts the two over the pair PANTHER makes, when it
        mounts that one too. Localhost and Shadow ignore a service's volumes,
        and name those in ``own_certificate_mounts`` in a warning.

        Args:
            block: The version config's server block.
            files: The container paths of the certificate and of the key.

        Raises:
            ValueError: When only one ``local_file`` is set, or one is not text,
                is no file of this computer, holds a ``:`` or a ``$`` (which
                Docker Compose reads), or belongs to a container path that is
                not absolute, holds one of the two or whitespace, or is mounted
                already, by PANTHER or by a volume of the service.
        """
        certificates = block.get("certificates")
        own = {}
        for piece, former in _FORMER_LOCAL_FILES.items():
            entry = certificates.get(piece) if isinstance(certificates, dict) else None
            local = entry.get("local_file") if isinstance(entry, dict) else None
            if local == former:
                self.logger.warning(
                    "%s: the version config's server certificates.%s.local_file %r "
                    "is ignored: it is a value the version file held while nothing "
                    "read it; for a file of that name write './%s'",
                    self.service_name,
                    piece,
                    local,
                    local,
                )
            elif _is_filled(local):
                own[piece] = local
        self.own_certificate_mounts = []
        if not own:
            return
        if len(own) == 1:
            [piece] = own
            raise ValueError(
                f"{self.service_name}: the version config's server sets "
                f"certificates.{piece}.local_file {own[piece]!r} alone: the "
                "certificate and its key belong together, so set both or neither"
            )
        for (piece, local), target in zip(own.items(), files):
            key = f"the version config's server certificates.{piece}"
            if not isinstance(local, str):
                raise ValueError(
                    f"{self.service_name}: {key}.local_file {local!r} is not text"
                )
            source = os.path.abspath(os.path.expanduser(local))
            if not os.path.isfile(source):
                raise ValueError(
                    f"{self.service_name}: {key}.local_file {local!r} is no file on "
                    f"this computer ({source})"
                )
            for field, path in (("local_file", source), ("file", str(target))):
                if ":" in path or "$" in path or not path.startswith("/"):
                    raise ValueError(
                        f"{self.service_name}: {key}.{field} {path!r} cannot be "
                        "mounted: it must be an absolute path without ':' and '$'"
                    )
            if any(char.isspace() for char in target):
                raise ValueError(
                    f"{self.service_name}: {key}.file {target!r} holds whitespace, "
                    "which would split it in the server's command"
                )
            mount = f"{source}:{target}:ro"
            self.own_certificate_mounts.append(mount)
            if mount in self.volumes:
                continue
            path = normalised_container_path(target)
            clashing = [v for v in self.volumes if volume_mount_target(v) == path]
            try:
                _refuse_a_volume_onto_a_mounted_path(
                    [*clashing, mount],
                    self.service_config_to_test.generate_new_certificates,
                )
            except ValueError as error:
                raise ValueError(
                    f"{self.service_name}: {key}.local_file {local!r} cannot be "
                    f"mounted: {error}"
                ) from error
            self.volumes.append(mount)

    def _get_request_path(self) -> str:
        """Return the path the client requests, with a leading slash.

        A path holding whitespace or a shell-significant character is
        refused. Of the rest, only the characters that an RFC 3986 path
        cannot hold are percent-encoded ('?', '#', a '%' that does not start
        an encoded octet, a non-ASCII character), so that quant's client does
        not reject the URL. '/', the unreserved characters, ``:@!+,=`` and
        an existing ``%XX`` stay as they are; '*' is refused with the
        shell-significant characters.

        Returns:
            The configuration's ``request_path``, else ``/index.html``.

        Raises:
            ValueError: When the configured path holds whitespace or a
                shell-significant character (see
                :meth:`_refuse_shell_characters`).
        """
        path = str(
            getattr(self.service_config_to_test, "request_path", None)
            or _DEFAULT_REQUEST_PATH
        )
        self._refuse_shell_characters("request_path", path)
        path = path if path.startswith("/") else "/" + path
        pieces = _PERCENT_ENCODED.split(path)
        octets = _PERCENT_ENCODED.findall(path)
        return quote(pieces[0], safe=_PATH_SAFE) + "".join(
            octet + quote(piece, safe=_PATH_SAFE)
            for octet, piece in zip(octets, pieces[1:])
        )

    def _get_role_params(self, role: str) -> Optional[Dict[str, Any]]:
        """Return the version config's block for a role.

        Args:
            role: ``"server"`` or ``"client"``.

        Returns:
            The role's block of the service's version config, or None when the
            block is missing or empty.
        """
        version = getattr(self.service_config_to_test, "version", None)
        block = getattr(version, role, None)
        return block if isinstance(block, dict) and block else None

    def _role_piece(
        self,
        block: Dict[str, Any],
        defaults: Dict[str, Any],
        key: str,
        fields: Tuple[str, ...] = (),
    ) -> Any:
        """Return one piece of a role block, else the rfc9000 default's piece.

        Args:
            block: The version config's block for the role.
            defaults: The rfc9000 default block for the role.
            key: The piece's dotted path in the block, such as
                ``network.port``.
            fields: For a piece that is a mapping, the fields it needs; a
                piece that lacks one, or holds an empty or whitespace-only
                one, is incomplete.

        Returns:
            The block's piece when it is set, not an empty or
            whitespace-only string, and holds every field of ``fields``;
            otherwise the default block's piece, after a warning that names
            the key.
        """
        value: Any = block
        default: Any = defaults
        for part in key.split("."):
            value = value.get(part) if isinstance(value, dict) else None
            default = default[part]
        usable = _is_filled(value) and (
            not fields
            or (
                isinstance(value, dict)
                and all(value.get(f) and _is_filled(value.get(f)) for f in fields)
            )
        )
        if usable:
            return value
        self.logger.warning(
            "%s: the version config's block has no usable %s (%r); "
            "the rfc9000 default %r applies",
            self.service_name,
            key,
            value,
            default,
        )
        return default

    def _refuse_split_characters(
        self,
        block_name: str,
        binary: Dict[str, Any],
        template_params: Dict[str, Any],
    ) -> None:
        """Refuse whitespace in a binary piece and a value the command would change.

        The templates write these values unquoted, and the rendered command
        is split into shell words, so a quote would end in a split error or
        silently change the value, and a space, a tab, a carriage return or a
        line feed in the binary's directory or name would split its path into
        a path and arguments; any other whitespace is refused with them.
        ``additional_parameters`` (shell words themselves) is not checked
        here; the server's root, the client's request path and its options
        from the version config are refused earlier, with every
        shell-significant character
        (:meth:`_refuse_shell_characters`).

        Args:
            block_name: ``"server"`` or ``"client"``, the version config's
                block the values come from.
            binary: The binary piece, with its ``dir`` and ``name``.
            template_params: The parameters the role's template renders.

        Raises:
            ValueError: When the binary's directory or name holds whitespace,
                or a value holds a single or double quote; the message names
                the service, the value's key and the value, and for
                whitespace the character.
        """
        block = f"the version config's {block_name}"
        # isspace() also refuses whitespace that shlex does not split on
        # (U+00A0, \x0b, \x0c, \x1c-\x1f and others). The refusal is kept; the
        # message says only that the path may not hold the character, which is
        # true of them all.
        for field in ("dir", "name"):
            text = str(binary[field])
            for char in text:
                if char.isspace():
                    raise ValueError(
                        f"{self.service_name}: {block} binary.{field} {text!r} "
                        f"holds {char!r}, a whitespace character quant's binary "
                        "path may not hold"
                    )
        interface = template_params["interface"]
        rendered = {
            f"{block} binary.dir": binary["dir"],
            f"{block} binary.name": binary["name"],
            f"{block} network.interface.param": interface.get("param"),
            f"{block} network.interface.value": interface.get("value"),
            f"{block} network.port": template_params["port"],
        }
        if "cert" in template_params:
            for piece in ("cert", "key"):
                for field in ("param", "file"):
                    key = f"{block} certificates.{piece}.{field}"
                    rendered[key] = template_params[piece].get(field)
            if template_params.get("qlog"):
                for field in ("param", "dir"):
                    key = f"{block} logging.qlog.{field}"
                    rendered[key] = template_params["qlog"][field]
        else:
            rendered[f"{block} initial_version"] = template_params["initial_version"]
            rendered["protocol.target"] = template_params["target"]
        for key, value in rendered.items():
            if value is not None and ("'" in str(value) or '"' in str(value)):
                raise ValueError(
                    f"{self.service_name}: {key} {value!r} holds a quote, "
                    "which quant's run command cannot carry"
                )

    def generate_run_command(self) -> Dict[str, Any]:
        """Render the run command of the configured role from quant's templates.

        The role comes from the configuration's ``protocol.role``. quant has
        only a server and a client program, so every role but ``server``
        (``client``, or ``peer``) runs the client program and reads the
        version config's client block. The binary, working directory,
        interface, port, certificates, server qlog directory, QUIC version and
        additional parameters come from that block. Without a block for the
        role, the rfc9000 version config's binary, interface, port,
        certificates, qlog directory and QUIC version are used; a block that
        lacks the binary, the interface, the port or (for the server) a
        certificate or key, or holds an empty or whitespace-only one, takes
        that piece from them, with a warning naming the key. A block's missing
        QUIC version or root certificate or unusable qlog (see
        :func:`_usable_qlog`) is not taken from them: the client then passes no
        ``-e`` or no ``-c``, and the server no ``-q``.

        The client connects to the block's ``network.destination.value`` when
        it holds one (see :meth:`_client_destination`), else to
        ``protocol.target``. A server whose block names a certificate and key of
        this computer gets them as volumes (see :meth:`_mount_own_certificate`).

        Returns:
            Dictionary with ``working_dir``, ``command_binary``,
            ``command_args``, ``timeout`` and ``environment``.

        Raises:
            ValueError: When the block's ``protocol`` is not a mapping (``0``,
                an empty string and an empty list included; a missing or null
                one passes no additional parameters); when the binary's
                directory or name is set but is not text (``0`` and ``False``
                included); when the block's ``additional_parameters`` is not
                text (``0``, ``False`` and an empty list included) or cannot be
                split into shell words (an unbalanced quote); when the
                binary's directory or name holds whitespace (one that is
                whitespace only takes the default instead); when a quote is
                in any other value the command renders as it stands: the
                binary's directory or name, the interface, the port, the
                server's certificate, key or qlog option and directory, the
                client's QUIC version or ``protocol.target``; or when the
                server's root is refused (see
                :meth:`_get_server_specific_args`) or the client's request
                path holds whitespace or a shell-significant character; or when
                the client's options, its destination or the server's own
                certificate are refused (see
                :meth:`_get_client_specific_args`, :meth:`_client_destination`
                and :meth:`_mount_own_certificate`).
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
        # A missing, empty or whitespace-only binary piece takes the default
        # below; one that is set but is not text is refused here, before the
        # binary's path is joined.
        block_binary = role_params.get("binary")
        if isinstance(block_binary, dict):
            for field in ("dir", "name"):
                value = block_binary.get(field)
                if value is not None and not isinstance(value, str):
                    raise ValueError(
                        f"{self.service_name}: the version config's {block_name} "
                        f"binary.{field} {value!r} is not text"
                    )
        binary = self._role_piece(role_params, defaults, "binary", ("dir", "name"))
        working_dir = binary["dir"]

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

        template_params = {
            "binary_path": os.path.normpath(os.path.join(working_dir, binary["name"])),
            "interface": self._role_piece(
                role_params, defaults, "network.interface", ("param", "value")
            ),
            "port": self._role_piece(role_params, defaults, "network.port"),
            "additional_parameters": additional_parameters,
        }
        if role == "server":
            template_params.update(
                {
                    "cert": self._role_piece(
                        role_params, defaults, "certificates.cert", ("param", "file")
                    ),
                    "key": self._role_piece(
                        role_params, defaults, "certificates.key", ("param", "file")
                    ),
                    "role_args": self._get_server_specific_args(),
                    "qlog": _usable_qlog(role_params),
                }
            )
            self._mount_own_certificate(
                role_params,
                [template_params[piece]["file"] for piece in ("cert", "key")],
            )
            template_name = "server_command.jinja"
        else:
            destination = self._client_destination(
                self._client_entry(role_params, "network.destination").get("value")
            )
            if destination and ":" in destination:
                # An IPv6 address in a URL
                destination = f"[{destination}]"
            template_params.update(
                {
                    "initial_version": role_params.get("initial_version"),
                    "target": destination
                    or self.service_config_to_test.protocol.target
                    or params["host"],
                    "role_args": self._get_client_specific_args(),
                    "request_path": self._get_request_path(),
                }
            )
            template_name = "client_command.jinja"

        self._refuse_split_characters(block_name, binary, template_params)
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

    def get_output_patterns(self) -> List[Tuple[str, str]]:
        """Get phase-based output patterns for Quant service.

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
            ("quant_binaries", "artifacts/server"),
            ("quant_client", "artifacts/client"),
            ("debug_bins", "artifacts/Debug/bin/"),
            ("analysis", "artifacts/analysis_{service_name}.json"),
        ]

    def generate_post_run_commands(self) -> List[str]:
        """Quant post-run cleanup with phase-based output organization."""
        return [
            # Create artifacts directory
            "mkdir -p /app/logs/artifacts;",
            # Copy binaries to artifacts (not root logs)
            "cp /opt/quant/Debug/bin/* /app/logs/artifacts/ 2>/dev/null || true;",
            # Copy any QUIC logs to artifacts
            'find /tmp -name "*.qlog" -exec cp {} /app/logs/artifacts/ \\; 2>/dev/null || true;',
        ]

    def _do_prepare(self, plugin_manager=None):
        """Prepare the Quant service."""
        pass
