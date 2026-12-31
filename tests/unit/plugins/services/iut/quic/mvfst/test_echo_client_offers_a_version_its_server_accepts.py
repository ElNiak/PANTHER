"""mvfst's echo client offers a QUIC version its echo server accepts.

Both mvfst Dockerfiles copy PANTHER's version of the echo sample
(file_to_change/rfc9000/echo/) whatever the version. The server accepts the
versions its constructor sets; a client that sets none offers mvfst's own
version, which that server refuses.

The two headers are read as text, without their comments and with each string
emptied. Nothing is compiled and no connection is made, so these tests do not
show that a pair connects. One form of the call is read, a list of names in the
call itself: ``quicClient_->setSupportedVersions({QuicVersion::QUIC_V1});``.
Correct code in another form fails here, such as versions passed through a
variable, a server made in its constructor's body, or a ``return`` that cannot
skip the call. A transport that is replaced after the call is not seen.
"""

import inspect
import re
from pathlib import Path
from typing import NamedTuple

from panther.plugins.services.iut.quic.mvfst import mvfst as mvfst_module

ECHO_DIR = (
    Path(inspect.getfile(mvfst_module)).parent / "file_to_change" / "rfc9000" / "echo"
)
#: A backslash at the end of a line, which joins the next line to it. It is read
#: before the comments, so a ``//`` comment can run over several lines.
LINE_JOIN = re.compile(r"\\[ \t]*\n")
#: A raw string, a string or a character (the literals), or a comment. A quote
#: right after a digit or a letter from a to f is taken for a digit separator, so
#: ``u8'x'`` and ``case'x'`` are not read as characters.
LITERAL_OR_COMMENT = re.compile(
    r'(?P<literal>\b(?:u8|[uUL])?R"(?P<mark>[^()\\\s]*)\(.*?\)(?P=mark)"'
    r'|"(?:\\.|[^"\\\n])*"'
    r"|(?<![0-9a-fA-F])'(?:\\.|[^'\\\n])+')"
    r"|//[^\n]*|/\*.*?\*/",
    re.DOTALL,
)


class Side(NamedTuple):
    """One side of the echo sample: where it creates, sets and starts its transport."""

    header: str
    pointer: str
    setter: str
    #: Matches the end of the creation, in the block the call must stand in.
    created: str


CLIENT = Side(
    header="EchoClient.h",
    pointer="quicClient_",
    setter="setSupportedVersions",
    created=r"\bmake_shared\s*<\s*(?:quic::)?QuicClientTransport\s*>",
)
SERVER = Side(
    header="EchoServer.h",
    pointer="server_",
    setter="setSupportedVersion",
    created=r"\bQuicServer::createQuicServer\s*\(\s*\)[^;{]*\{",
)


def code_of(header):
    """Return a header's code, each comment a space and each literal ``""``."""
    text = LINE_JOIN.sub("", (ECHO_DIR / header).read_text(encoding="utf-8"))
    return LITERAL_OR_COMMENT.sub(
        lambda match: '""' if match.group("literal") else " ", text
    )


def only_match(pattern, code, what):
    """Return the pattern's one match in the code; fail when it has none or more."""
    matches = list(re.finditer(pattern, code))
    assert len(matches) == 1, f"{what}: expected once, found {len(matches)} times"
    return matches[0]


def ends_in_the_block_it_starts_in(code):
    """Return whether every block the code opens is closed, and no other one."""
    depth = 0
    for character in code:
        depth += {"{": 1, "}": -1}.get(character, 0)
        if depth < 0:
            return False
    return depth == 0


def versions_set(side):
    """Return the names of the versions a side sets before it starts.

    Fails unless the setter's name occurs once in the header, between the one
    creation written as ``side.created`` and the one ``->start(``, in a
    statement of its own that no condition guards.
    """
    code = code_of(side.header)
    name = f"{side.header}: {side.setter}"
    only_match(side.setter, code, name)
    created = only_match(side.created, code, f"{side.header}: the creation")
    started = only_match(r"->\s*start\s*\(", code, f"{side.header}: the start")
    between = code[created.end() : started.start()]
    # A statement of its own follows the end of another statement or block, so
    # it does not follow an "if (...)", an "else" or a "&&".
    call = re.search(
        rf"(?:\A|(?<=[;}}]))\s*{side.pointer}\s*->\s*{side.setter}\s*"
        r"\(\s*\{([^{}]*)\}\s*\)\s*;",
        between,
    )
    assert call, (
        f"{name} is not a statement of its own that lists its versions, "
        "between the creation and the start"
    )
    before = between[: call.start()]
    assert ends_in_the_block_it_starts_in(before), f"{name} stands in another block"
    assert "#" not in before, f"{name} follows a preprocessor line"
    jump = re.search(r"\b(?:goto|return)\b", before)
    assert jump is None, f"{name} follows a {jump.group()} that can skip it"
    versions = [version.strip() for version in call.group(1).split(",")]
    return [version.rpartition("::")[2] for version in versions if version]


def test_the_client_sets_its_versions_once_and_always_before_it_starts():
    assert versions_set(CLIENT), "the client's list of versions is empty"


def test_the_server_sets_its_versions_once_and_always_before_it_starts():
    assert versions_set(SERVER), "the server's list of versions is empty"


def test_the_client_offers_quic_v1_and_no_version_its_server_refuses():
    offered = versions_set(CLIENT)
    accepted = versions_set(SERVER)

    assert "QUIC_V1" in offered
    assert [version for version in offered if version not in accepted] == []
