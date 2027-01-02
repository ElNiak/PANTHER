"""Checks on the hosts and text the Rust QUIC IUTs (quiche, quinn) pass on.

Both managers render a server's ``--listen`` and a client's URL from the
configuration. These functions say which host each may hold, write a host with
its port, and keep out of the command the text the entrypoint's shell expands.
The base class of all QUIC managers checks a client's destination with
is_target_host too.
"""

import ipaddress
import logging
import re
from typing import Any

# The characters a binary path or the server's address may not hold besides
# whitespace: quotes, the backslash, the dollar sign and the backquote.
_SHELL_CHARACTERS = frozenset("'\"\\$`")

# The characters a configuration field the command passes may not hold: the
# dollar sign. The entrypoint writes the command inside a double-quoted
# FULL_CMD, where a dollar sign expands although the command quotes each
# field. It escapes a backslash, a double quote and a backquote before it
# writes the command there, so those reach the program as written.
_EXPANDING_CHARACTERS = frozenset("$")

# A host name the client may request: the characters of a Compose service
# name (ASCII letters and digits, '.', '_' and '-'). The client puts its
# target after https:// in the URL it requests, where any other character
# would end the host or change what it names.
_HOST_NAME = re.compile(r"[A-Za-z0-9._-]+")


def is_path_text(value: Any) -> bool:
    """Return whether a role block's binary name or server address is usable.

    The template renders the binary's path unquoted and the run command is
    split into shell words with shlex, so a space, a tab, a carriage return or
    a line feed in it would split it into a path and arguments. Any other
    whitespace (str.isspace, such as U+00A0) is no word boundary for shlex,
    but the path may not hold it either. A single or double quote or a
    backslash would be read by shlex, and the entrypoint puts the working
    directory inside a double-quoted cd, where a double quote ends the word
    and a dollar sign or a backquote expands. The server's address is one
    word as well.

    Args:
        value: The ``binary.dir``, ``binary.name`` or ``network.host`` read
            from a role block.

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


def is_passable(
    logger: logging.Logger, service_name: str, field: str, value: str, instead: str
) -> bool:
    """Return whether a configuration field's text may reach the command.

    Args:
        logger: The manager's logger, which takes the warning.
        service_name: The service's name, for the warning.
        field: The field's name, for the warning.
        value: The field's text.
        instead: What happens instead, for the warning.

    Returns:
        False, after a warning naming the field, when the text holds a
        dollar sign (see ``_EXPANDING_CHARACTERS``); True otherwise.
    """
    if not any(char in _EXPANDING_CHARACTERS for char in value):
        return True
    logger.warning(
        "%s: the configuration's %s %r holds a dollar sign, which the run "
        "command does not pass to the entrypoint's shell; %s",
        service_name,
        field,
        value,
        instead,
    )
    return False


def is_listen_host(value: Any) -> bool:
    """Return whether a role block's server address is usable for ``--listen``.

    quiche-server and quinn's example server each parse ``--listen`` as one
    socket address, an IP address and a port, with an IPv6 address in
    brackets, and stop at start on any other text (quiche-server panics,
    quinn's exits): neither resolves a name, and neither takes a named zone
    id (``%eth0``).

    Args:
        value: The ``network.host`` read from the server's block.

    Returns:
        bool: True for text that :func:`is_path_text` accepts and that is an IPv4
        address, or an IPv6 address without a zone id, bare or in brackets (as
        ``ipaddress.ip_address`` reads each); False for anything else, such as a name
        (``localhost`` or a service name), a host given with its port
        (``0.0.0.0:4443``), a network (``0.0.0.0/8``), an IPv4 address in brackets or an
        IPv6 address with a zone id, named or numeric (``fe80::1%eth0``, ``fe80::1%2``).
    """
    if not is_path_text(value):
        return False
    bracketed = value.startswith("[") and value.endswith("]")
    try:
        address = ipaddress.ip_address(value[1:-1] if bracketed else value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return not bracketed
    return address.scope_id is None


def is_target_host(value: Any) -> bool:
    """Return whether the client's target is usable as its URL's host.

    The client parses its URL with Rust's url crate, which reads a bracketed
    host as an IPv6 address and refuses a zone id there, written ``%`` or
    ``%25``.

    Args:
        value: The service's ``protocol.target``.

    Returns:
        True for a host name (ASCII letters, digits, ``.``, ``_`` and ``-``,
        as a Compose service name holds) or for an address that
        :func:`is_listen_host` accepts: an IPv4 address, or an IPv6 address
        without a zone id, bare or in brackets. False for anything else, such
        as a host given with its port (``name:4443``), an IPv6 address with a
        zone id (``fe80::1%eth0``), unbalanced brackets (``[fd00::5``) or
        text holding ``@``, ``/``, ``?``, ``#`` or whitespace, which would
        change the host or the path the client requests.
    """
    return is_listen_host(value) or (
        isinstance(value, str) and _HOST_NAME.fullmatch(value) is not None
    )


def usable_target(
    logger: logging.Logger, service_name: str, target: str, default: str
) -> str:
    """Return the host the client's URL names.

    Args:
        logger: The manager's logger, which takes the warning.
        service_name: The service's name, for the warning.
        target: The service's ``protocol.target``, or the default when it is
            unset.
        default: The host requested when the target is not usable.

    Returns:
        str: The target when it holds no dollar sign (see :func:`is_passable`) and
        :func:`is_target_host` accepts it; otherwise the default, after one warning that
        names the target and says which of the two it fails.
    """
    if not is_passable(
        logger,
        service_name,
        "protocol.target",
        target,
        f"the default {default!r} applies",
    ):
        return default
    if not is_target_host(target):
        logger.warning(
            "%s: the configuration's protocol.target %r is not a host "
            "name, an IPv4 address or an IPv6 address without a zone "
            "id; the default %r applies",
            service_name,
            target,
            default,
        )
        return default
    return target


def host_and_port(host: str, port: int) -> str:
    """Return a host and a port as one socket address's text.

    The server's ``--listen`` parses this text, and the client's URL holds
    it after ``https://``. The host is one that :func:`is_listen_host` or
    :func:`is_target_host` accepts, so the only host holding a colon is an
    IPv6 address, bare or already in brackets.

    Args:
        host: The address the server listens on, or the host the client
            connects to.
        port: The port.

    Returns:
        str: ``<host>:<port>``, with a host that holds a colon and does not start with
        ``[`` (a bare IPv6 address) put in brackets; a host that starts with ``[`` is
        written as it stands.
    """
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"
