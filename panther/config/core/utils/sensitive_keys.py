"""Decide which configuration keys hold secrets, and mask their values.

A key is split into segments on ``_``, ``-``, ``.`` and camelCase boundaries
(``APIKey`` gives ``API`` and ``Key``; an all-capitals name such as
``SSLKEYLOGFILE`` stays one segment), and the segments are compared in lower
case. A key of several segments whose last names a file or folder (file,
files, filename, path, paths, dir, dirs, directory, log or logs) holds a path,
so it is not sensitive (``RETRY_TOKEN_FILE``, ``secrets_log``). Any other key is
sensitive when:

- a segment contains one of the words password, passwd, passphrase, secret,
  token, credential or apikey (``DB_PASSWORD``, ``API_TOKEN``, ``tokens``,
  ``authtoken``, ``secretkey``); or
- it has several segments and the last is ``key``, ``keys`` or ``pem``
  (``PRIVATE_KEY``, ``api_keys``, ``PRIVATE_KEY_PEM``); or
- its last segment ends in ``pass`` or ``pwd`` (``DB_PASS``, ``MYSQL_PWD``,
  ``SSHPASS``), but for an ordinary word such as ``bypass``, the program that an
  ``ASKPASS`` names, and a name of which each other word tells of a count or a
  working folder (``NUM_TESTS_PASS``, ``PWD``, ``SAVED_PWD``, ``BUILD_PWD``). So
  ``DB_HOST_PWD`` is sensitive, and so is ``ROOT_PWD``, which may be a folder or
  the password of root. The word ``pass`` alone, as in the ``pass=3 fail=0`` of a
  test's result, is sensitive in capitals only.

So ``key``, ``key_file``, ``keylog_enabled``, ``SSLKEYLOGFILE``, ``PWD`` and
``certificate`` are not sensitive. A sensitive value, whatever its type, is
replaced by the placeholder of the first word found, ``<KEY>`` for the rule of
``key``, or ``<REDACTED>`` for that of ``pass`` and ``pwd``.

``mask_sensitive`` walks mappings (an OmegaConf ``DictConfig`` unresolved),
lists, tuples, sets, frozensets and plain pydantic models (a ``BaseConfig``
masks its own text, so it is left as it is). A plain model whose class defines
its own ``repr`` or ``str`` keeps that text, unmasked. In a string only the
addresses are read, by ``mask_addresses``, and a value of any other type is shown
as it is, so another secret inside it, such as a password in a command string, is
not masked.

``mask_assignments`` and ``mask_json_strings`` apply the same rule to the name of
each ``NAME=value`` in a text, such as a container's log, and
``environment_dump_command`` to the variables an ``env`` command prints.

A secret also shows where a variable with another name takes it in, as in
``DSN=pg://$DB_PASSWORD@host``. ``secret_bearing_names`` finds these variables
from their values as written, those ``assigned_values`` finds in a command among
them, and the three functions above hide the whole value of each name it gives
them. ``mask_addresses`` hides what stands between ``://`` and ``@``, such as a
password typed there. A variable with another name that repeats a secret's text
outside an address is not found.
"""

import json
import re
import shlex
from collections.abc import Mapping
from functools import lru_cache
from typing import Any, Collection, Iterable, List, Optional, Set, Tuple

from pydantic import BaseModel

#: Words that mark a segment as sensitive, each with its placeholder, in the
#: order they are tried.
SENSITIVE_WORDS = (
    ("password", "<REDACTED>"),
    ("passwd", "<REDACTED>"),
    ("passphrase", "<REDACTED>"),
    ("secret", "<SECRET>"),
    ("token", "<TOKEN>"),
    ("credential", "<REDACTED>"),
    ("apikey", "<KEY>"),
)

#: Last segments that mark a key of several segments as sensitive.
SENSITIVE_LAST_SEGMENTS = ("key", "keys", "pem")

#: Ends of a last segment that mark a key as sensitive, and the last segments
#: with such an end that do not.
SENSITIVE_ENDINGS = ("pass", "pwd")
_HARMLESS_ENDINGS = frozenset(
    (
        "oldpwd",
        "askpass",
        "bypass",
        "compass",
        "encompass",
        "multipass",
        "surpass",
        "trespass",
        "xpass",
    )
)

#: The words that may stand before a last segment pass or pwd in the name of a
#: count or of a working folder. One other word makes the key sensitive.
HARMLESS_WORDS_BEFORE = {
    "pass": ("first", "second", "single", "multi", "num", "tests"),
    "pwd": (
        "old",
        "saved",
        "prev",
        "previous",
        "orig",
        "original",
        "start",
        "current",
        "work",
        "host",
        "build",
        "script",
    ),
}

#: Last segments that mark a key of several segments as a path, never sensitive.
PATH_LAST_SEGMENTS = (
    "file",
    "files",
    "filename",
    "path",
    "paths",
    "dir",
    "dirs",
    "directory",
    "log",
    "logs",
)

#: A value that a mask has already replaced; ``<MASKED>`` is the placeholder of
#: the command summarizer's patterns.
PLACEHOLDER = re.compile(r"<(?:MASKED|REDACTED|SECRET|TOKEN|KEY)>")

# One that is the whole value: a blank, a quote, the end of a command or the end
# of the text follows it, a closing bracket or a comma before that included. A
# quote may be written with a backslash, as in a JSON text.
WHOLE_PLACEHOLDER = re.compile(
    PLACEHOLDER.pattern + r"""(?=[,)\]}]*(?:[\s;&|'"`]|\\['"]|\Z))"""
)

#: What replaces the value of a variable that takes in a secret, and the user
#: name and password of an address.
TAKEN_IN_PLACEHOLDER = "<REDACTED>"

_SEGMENT_SEPARATORS = re.compile(r"[_\-.]+")
_LOWER_TO_UPPER = re.compile(r"([a-z0-9])([A-Z])")
_CAPITALS_TO_WORD = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")


def _segments(key: str) -> List[str]:
    """Split a key into its lower-case segments."""
    spaced = _CAPITALS_TO_WORD.sub("_", _LOWER_TO_UPPER.sub(r"\1_\2", key))
    return [part.lower() for part in _SEGMENT_SEPARATORS.split(spaced) if part]


def sensitive_placeholder(key: Any) -> Optional[str]:
    """Return the placeholder that replaces a sensitive key's value.

    Args:
        key: The key; a key that is not a string is read as its text.

    Returns:
        The placeholder, such as ``<TOKEN>``, or None when the key is not
        sensitive.
    """
    return _placeholder_of(str(key))


@lru_cache(maxsize=4096)
def _placeholder_of(key: str) -> Optional[str]:
    """Apply the rule to a key's text; cached, since a config repeats its keys."""
    segments = _segments(key)
    if len(segments) > 1 and segments[-1] in PATH_LAST_SEGMENTS:
        return None
    for segment in segments:
        for word, placeholder in SENSITIVE_WORDS:
            if word in segment:
                return placeholder
    if len(segments) > 1 and segments[-1] in SENSITIVE_LAST_SEGMENTS:
        return "<KEY>"
    if segments and _ends_as_a_password(key, segments):
        return "<REDACTED>"
    return None


def _ends_as_a_password(key: str, segments: List[str]) -> bool:
    """Tell whether a key's last segment is a short word for a password."""
    before, last = segments[:-1], segments[-1]
    if last == "pass" and not before:
        return key.isupper()
    if last in HARMLESS_WORDS_BEFORE:
        return not set(before).issubset(HARMLESS_WORDS_BEFORE[last])
    return last.endswith(SENSITIVE_ENDINGS) and last not in _HARMLESS_ENDINGS


def is_sensitive_key(key: Any) -> bool:
    """Tell whether a key's value is a secret.

    Args:
        key: The key; a key that is not a string is read as its text.

    Returns:
        True when the key is sensitive under the module's rule.
    """
    return sensitive_placeholder(key) is not None


def _variable_placeholder(name: str, secret_bearing: Collection[str]) -> Optional[str]:
    """Return what replaces a variable's value, or None when it holds no secret."""
    taken_in = TAKEN_IN_PLACEHOLDER if name in secret_bearing else None
    return sensitive_placeholder(name) or taken_in


# A variable that a value or a command expands: $NAME or ${NAME...}, also inside a
# $(...) or another ${...}. $$ is one dollar in a value and a number in a command,
# and ${NAME+word} gives the word and never the value.
_EXPANDED_NAME = re.compile(
    r"\$(?:\$|(?P<bare>[A-Za-z_]\w*)|\{[#!]?(?P<braced>[A-Za-z_]\w*)(?!\w|:?\+))",
    re.ASCII,
)


def expands_a_secret(text: str, secret_bearing: Collection[str] = ()) -> bool:
    """Tell whether a text expands a variable that holds a secret.

    Args:
        text: A variable's value or a command, as written.
        secret_bearing: The names of variables that take in a secret.

    Returns:
        True when it holds the ``$NAME`` or ``${NAME...}`` of a variable whose
        name is sensitive or among those given.
    """
    names = (
        match["bare"] or match["braced"] for match in _EXPANDED_NAME.finditer(text)
    )
    return any(name and _variable_placeholder(name, secret_bearing) for name in names)


def secret_bearing_names(
    variables: Iterable[Tuple[str, Any]], *, addresses: bool = False
) -> Set[str]:
    """Return the variables whose value takes in a secret from another variable.

    A value does so when it expands a variable with a sensitive name, or one that
    does so itself, through any number of variables.

    Args:
        variables: The names and values as written, before a shell or Docker
            Compose reads them. A name may stand there more than once.
        addresses: Whether a value in which ``mask_addresses`` masks something
            holds a secret too. A command that expands such a variable shows it,
            while a dump of the variable has its address masked.

    Returns:
        The names, those with a sensitive name of their own among them.
    """
    texts = [(name, str(value)) for name, value in variables]
    typed = {name for name, text in texts if addresses and mask_addresses(text) != text}
    bearing: Set[str] = set()
    while True:
        found = typed | {
            name for name, text in texts if expands_a_secret(text, bearing)
        }
        if found == bearing:
            return bearing
        bearing = found


# The user name and password of an address: up to the last @ before a slash or a
# blank. sed reads the same in _ADDRESSES_BY_SED.
_ADDRESS_USER = re.compile(r"://[^/ \t-\r]+@")
_ADDRESSES_BY_SED = (
    "LC_ALL=C sed " f"'s|://[^/[:space:]][^/[:space:]]*@|://{TAKEN_IN_PLACEHOLDER}@|g'"
)


# A value that is one ${NAME} and nothing more, which names another variable
_WHOLE_REFERENCE = re.compile(r"\$\{[A-Za-z_]\w*\}", re.ASCII)


def names_cut_from_secrets(variables: Iterable[Tuple[str, Any]]) -> Set[str]:
    """Return the names that a secret's own text seems to expand.

    Docker Compose reads the password ``hunt$er2`` as ``hunt`` and a variable
    ``er2``, and says that this one is not set: the name is a part of the secret.

    Args:
        variables: The names and values as written.

    Returns:
        The names that the values of sensitive names, and the user names and
        passwords of addresses, expand. A sensitive name, that of a variable
        given and one that is a whole value, as in ``${NAME}``, are left out.
    """
    texts = [(name, str(value)) for name, value in variables]
    secrets = [
        text if is_sensitive_key(name) else " ".join(_ADDRESS_USER.findall(text))
        for name, text in texts
    ]
    found = {
        match["bare"] or match["braced"]
        for secret in secrets
        if not _WHOLE_REFERENCE.fullmatch(secret)
        for match in _EXPANDED_NAME.finditer(secret)
    }
    given = {name for name, _ in texts}
    return {name for name in found - given if name and not is_sensitive_key(name)}


def mask_addresses(text: str) -> str:
    """Mask what stands between ``://`` and ``@`` in each address of a text.

    A user name without a password is masked too. A slash or a blank ends the
    part that is read, so the ``@`` of a path, such as a version's in
    ``https://host/project@v1``, masks nothing, and neither does a password in
    which a slash or a blank is not written as ``%2F`` or ``%20``. Where no slash
    or blank follows the host, a later ``@`` counts as the address's own, and the
    host is masked too: ``https://host?mail=a@b`` gives ``https://<REDACTED>@b``.

    Args:
        text: The text.

    Returns:
        The text with each such part replaced, or the same text without one.
    """
    if "://" not in text:
        return text
    return _ADDRESS_USER.sub(f"://{TAKEN_IN_PLACEHOLDER}@", text)


class _Shown:
    """A value shown by fixed text: a masked plain model, or a container met again.

    It hashes by its text, so a rebuilt set of them keeps one order from call
    to call, and it equals only itself, so two members of a set that show the
    same text stay two members.
    """

    __slots__ = ("_repr", "_str")

    def __init__(self, repr_text: str, str_text: Optional[str] = None) -> None:
        self._repr = repr_text
        self._str = repr_text if str_text is None else str_text

    def __repr__(self) -> str:
        return self._repr

    def __str__(self) -> str:
        return self._str

    def __hash__(self) -> int:
        return hash(self._repr)


def _masks_itself(model: BaseModel) -> bool:
    """Tell whether a model is a ``BaseConfig``, whose own text is masked."""
    # Imported here: panther.config.core.base imports this module.
    from ..base import BaseConfig

    return isinstance(model, BaseConfig)


def mask_sensitive(obj: Any) -> Any:
    """Return a copy of a value with every sensitive key's value masked.

    Mappings, lists, tuples, sets, frozensets and plain pydantic models are
    walked recursively; the value given is never changed. A list, tuple, set or
    frozenset is rebuilt as that built-in type, and any other mapping as a
    dict; an OmegaConf ``DictConfig`` gives its unresolved content, as its own
    text shows it. A member of a set that had to be rebuilt is shown by its
    text, since the rebuilt value may not hash. A plain model becomes a
    stand-in whose ``repr`` and ``str`` are the text pydantic gives the model,
    with its fields masked, or the model's own where its class defines one,
    unmasked. A ``BaseConfig`` masks its own text and is returned
    as is, as is a value of any other type. Under a sensitive key or field
    name, the whole value is replaced by the name's placeholder, whatever its
    type. A list, tuple or mapping met again inside itself is shown as
    ``[...]``, ``(...)`` or ``{...}``, as Python shows a self-reference, and a
    set or plain model met again as ``{...}``. A cycle through a ``BaseConfig``
    is not tracked, since each config masks its own text: ``str()`` of a config
    that holds itself raises RecursionError. In a string ``mask_addresses`` masks
    the addresses.

    Args:
        obj: The value to mask, such as a configuration dict.

    Returns:
        The masked copy.
    """
    return _masked(obj, set())


def _dict_config_content(mapping: Mapping) -> Any:
    """Return an OmegaConf DictConfig's unresolved content, else the mapping."""
    # Imported here, for a mapping that is not a dict only, so that importing
    # the configs does not import omegaconf.
    from omegaconf import DictConfig, OmegaConf

    if isinstance(mapping, DictConfig):
        # As its own text shows it: reading its items resolves interpolations
        # and raises on a missing value.
        return OmegaConf.to_container(mapping, resolve=False)
    return mapping


def _masked(obj: Any, path: Set[int]) -> Any:
    """Mask a value, given the ids of the containers it sits in."""
    if isinstance(obj, str):
        return mask_addresses(obj)
    if isinstance(obj, Mapping) and not isinstance(obj, dict):
        content = _dict_config_content(obj)
        if content is not obj:
            return _masked(content, path) if isinstance(content, dict) else obj
    model = isinstance(obj, BaseModel) and not _masks_itself(obj)
    if not (model or isinstance(obj, (Mapping, list, tuple, set, frozenset))):
        return obj
    if id(obj) in path:
        if isinstance(obj, list):
            return _Shown("[...]")
        if isinstance(obj, tuple):
            return _Shown("(...)")
        return _Shown("{...}")
    path.add(id(obj))
    try:
        if model:
            return _masked_model(obj, path)
        if isinstance(obj, Mapping):
            masked = {}
            for key, value in obj.items():
                placeholder = sensitive_placeholder(key)
                masked[key] = placeholder if placeholder else _masked(value, path)
            return masked
        if isinstance(obj, (set, frozenset)):
            members = [_set_member(item, path) for item in obj]
            return frozenset(members) if isinstance(obj, frozenset) else set(members)
        items = [_masked(item, path) for item in obj]
        return items if isinstance(obj, list) else tuple(items)
    finally:
        path.discard(id(obj))


def _set_member(item: Any, path: Set[int]) -> Any:
    """Mask a set's member; a rebuilt one, which may not hash, is shown by its text."""
    masked = _masked(item, path)
    if masked is item or isinstance(masked, _Shown):
        return masked
    return _Shown(repr(masked))


def _masked_model(model: BaseModel, path: Set[int]) -> _Shown:
    """Show a plain pydantic model as pydantic does, its fields masked.

    A ``repr`` or ``str`` the model's class defines itself is kept, unmasked.
    """
    shown = []
    for name, value in model.__repr_args__():
        placeholder = sensitive_placeholder(name) if name is not None else None
        value = placeholder if placeholder else _masked(value, path)
        shown.append(repr(value) if name is None else f"{name}={value!r}")
    cls = type(model)
    if cls.__repr__ is not BaseModel.__repr__:
        repr_text = repr(model)
    else:
        repr_text = f"{model.__repr_name__()}({', '.join(shown)})"
    if cls.__str__ is not BaseModel.__str__:
        str_text = str(model)
    else:
        str_text = " ".join(shown)
    return _Shown(repr_text, str_text)


# The quote that opens the whole word, if any, and the name of a NAME=value, a
# NAME+=value or a NAME[0]=value. The character before a name is looked at so that
# a long word is read once.
_ASSIGNMENT = re.compile(
    r"""(?<![\w.$-])(?P<quote>\$?'|"|)(?P<name>[A-Za-z_][\w.-]*)"""
    r"""(?:\[[^\]\r\n]{0,200}\])?\+?="""
)
_LINE_END = re.compile(r"[\r\n]|\Z")

# What opens a part of a shell's word that may hold blanks, or a comment, and what
# closes it.
_CLOSES = {
    "'": "'",
    "$'": "'",
    '"': '"',
    "`": "`",
    "$(": ")",
    "(": ")",
    "${": "}",
    "#": "\n",
}

# The marks to look at inside each such part, and outside all of them, in a
# command and in another text. In that one a # starts no comment.
_IN_A_WORD = r"""\\.|\$?'|"|`|\$\(|\$\{"""
_COMMENT = r"(?<![^\s;&|()])#"
_MARKS = {
    opens: re.compile(marks, re.DOTALL)
    for opens, marks in {
        "": _IN_A_WORD,
        "a command": rf"{_IN_A_WORD}|{_COMMENT}",
        "#": r"\n",
        "'": "'",
        "$'": r"\\.|'",
        '"': r"""\\.|"|`|\$\(|\$\{""",
        "`": r"\\.|`",
        "$(": rf"{_IN_A_WORD}|\(|\)|{_COMMENT}",
        "(": rf"{_IN_A_WORD}|\(|\)|{_COMMENT}",
        "${": rf"{_IN_A_WORD}|\}}",
    }.items()
}

# The next part of an unquoted value; no part is a blank.
_NEXT_PART = re.compile(
    r"""(?P<opens>\$?'|"|`|\$\(|\$\{)|(?P<ends>[;&|])"""
    r"""|\\.|[^\s\\'"`$;&|]+|[\\$]""",
    re.DOTALL,
)


def _read_on(text: str, at: int, limit: int, opened: List[str]) -> int:
    """Read a text on from inside some quotes or parentheses.

    Args:
        text: The text.
        at: Where to read on.
        limit: Where to stop.
        opened: What opened the parts that ``at`` is in, the innermost last. It is
            left with those still open.

    Returns:
        The position after the outermost part, or -1 when it does not close.
    """
    while opened:
        mark = _MARKS[opened[-1]].search(text, at, limit)
        if mark is None:
            return -1
        at = mark.end()
        if mark[0] == _CLOSES.get(opened[-1]):
            opened.pop()
        elif mark[0] in _CLOSES:
            opened.append(mark[0])
    return at


# What stands between the two parts of a word in single quotes with a ' in it; the
# double quotes may be written with a backslash, as in a text that is quoted itself
_QUOTED_APOSTROPHE = re.compile(r"""(?:\\'|\\?"'\\?")'""")


def _quoted_value_end(text: str, start: int, limit: int, quote: str) -> int:
    """Return where the quote before the name closes, or -1 when it does not."""
    end = _read_on(text, start, limit, [quote])
    # A shell writes the ' in a quoted word as '\'' and Python's shlex as '"'"'
    while quote == "'" and end >= 0:
        again = _QUOTED_APOSTROPHE.match(text, end)
        if again is None:
            break
        end = _read_on(text, again.end(), limit, [quote])
    return end - 1 if end >= 0 else -1


def _unquoted_value_end(text: str, start: int, limit: int, in_a_shell: bool) -> int:
    """Return where a value's word ends, or -1 when a part of it does not close."""
    at = start
    if text.startswith("(", start):
        at = _read_on(text, start + 1, limit, ["("])
    while 0 <= at < limit:
        part = _NEXT_PART.match(text, at, limit)
        if part is None or (part["ends"] and in_a_shell):
            break
        at = part.end()
        if part["opens"]:
            at = _read_on(text, at, limit, [part["opens"]])
    return at


def _value_end(text: str, match: re.Match, limit: int, in_a_shell: bool) -> int:
    """Return where the value of an assignment ends.

    Args:
        text: The text.
        match: The name and what stands before the value.
        limit: Where the value ends at the latest.
        in_a_shell: Whether a ``;``, ``&`` or ``|`` ends an unquoted value.

    Returns:
        The position after the value, or -1 when a part of it does not close.
    """
    if match["quote"]:
        return _quoted_value_end(text, match.end(), limit, match["quote"])
    return _unquoted_value_end(text, match.end(), limit, in_a_shell)


# A text is read on over its lines for no more than this many values that turn out
# not to close, so that a long log full of them takes no long time.
_MOST_OPEN_VALUES = 20


def mask_assignments(
    text: str, *, command: bool = False, secret_bearing: Collection[str] = ()
) -> str:
    """Mask the value of each sensitive ``NAME=value`` in a text.

    ``NAME+=value``, ``NAME[0]=value`` and an array's ``NAME=(a b)`` are read too.
    A value runs to the end of its shell word: quotes, a ``$(...)``, a pair of
    backquotes and a ``${...}`` belong to it, with the blanks in them and what is
    nested in them. A ``;``, ``&`` or ``|`` outside quotes ends a value in a
    command, and in a line that starts with ``+``, as bash writes a trace; in any
    other text it may belong to the value. When a quote stands before the name,
    the value ends where that quote closes.

    A value ends at the latest with its line, so when a part of it does not
    close, the rest of the line is hidden. It runs on over more lines only in a
    command that does not hold it in quotes, and where the value or its name
    starts with a quote, in a trace as well: a log may hold a lone quote. After
    20 values of a text that do not close, every other one ends with its line. A
    ``$(...)`` is read by its parentheses, so the ``)`` of a ``case`` in it ends
    it. A value that is empty, or already a placeholder and nothing more, stays
    as it is.

    A comment in a command holds no quote that opens, and a value in it ends with
    its line. A here-document is not known as one: a lone quote in its body counts
    as one that opens, so a value after it may end with its line too.

    A word that starts with a dash is an option and not an assignment, and a
    value with no ``=`` before it is not read at all: the command summarizer's
    patterns are for those.

    Args:
        text: The text, such as a command or a container's log.
        command: Whether the text is a command, and not a log.
        secret_bearing: The names whose value is masked as a sensitive one's is,
            such as those ``secret_bearing_names`` finds.

    Returns:
        The text with each such value replaced by its name's placeholder.
    """
    shown, end, line_end, open_values = [], 0, -1, 0
    in_a_shell, opened, read_to = command, ["a command"], 0
    for match in _ASSIGNMENT.finditer(text):
        placeholder = _variable_placeholder(match["name"], secret_bearing)
        start = match.end()
        if match.start() < end or placeholder is None:
            continue
        if WHOLE_PLACEHOLDER.match(text, start):
            continue
        if start > line_end:
            before, line_end = max(line_end, 0), _LINE_END.search(text, start).start()
            if not command:
                line_start = 1 + max(text.rfind(at, before, start) for at in "\r\n")
                in_a_shell = text.startswith("+", line_start)
                opened, read_to = [""], line_start
        if in_a_shell:
            _read_on(text, read_to, match.start(), opened)
            read_to = match.start()
        in_quotes = opened[-1] in ("'", "$'", '"')
        starts_quoted = match["quote"] or text.startswith(("'", '"', "$'"), start)
        many_lines = in_a_shell if starts_quoted else command and not in_quotes
        ends_there = in_a_shell and not in_quotes
        if opened[-1] == "#":
            many_lines = ends_there = False
        value_end = -1
        if many_lines and open_values < _MOST_OPEN_VALUES:
            value_end = _value_end(text, match, len(text), ends_there)
            open_values += value_end < 0
        if value_end < 0:
            value_end = _value_end(text, match, line_end, ends_there)
        if value_end < 0:
            value_end = line_end
        if value_end > start:
            shown += [text[end:start], placeholder]
            end = value_end
    return "".join(shown) + text[end:]


# The words after an export or a read, up to the end of the command, and the
# variable of a printf -v.
_SHELL_NAME = re.compile(r"[A-Za-z_]\w*", re.ASCII)
_SHELL_WORD = r"""(?:"[^"\n]*"|'[^'\n]*'|[^\s;&|<>()"'])+"""
_SETS_BY_NAME = re.compile(
    rf"""(?<![\w.$/-])(?:(?:export|read)(?P<words>(?:[ \t]+{_SHELL_WORD})+)"""
    r"""|printf[ \t]+-v[ \t]*\$?['"]?(?P<name>\w+))"""
)


def assigned_values(command: str) -> List[Tuple[str, str]]:
    """Return the variables that a command's text sets, with what each is set to.

    They are those of each assignment ``mask_assignments`` reads, and the words
    of ``export NAME``, ``read NAME`` and ``printf -v NAME``. A variable set in
    another way, such as by ``mapfile``, ``${NAME:=word}`` or a file the command
    sources, is not found.

    Args:
        command: The command as written.

    Returns:
        Each name with its value as written, once for each time it is set. For
        ``read`` and ``printf`` the value is the line that sets it, which holds
        what they read or write, and for an ``export`` it is empty.
    """
    values = []
    for match in _ASSIGNMENT.finditer(command):
        start, line_end = match.end(), _LINE_END.search(command, match.end()).start()
        value_end = _value_end(command, match, len(command), True)
        values.append(
            (match["name"], command[start : line_end if value_end < 0 else value_end])
        )
    for match in _SETS_BY_NAME.finditer(command):
        line_start = command.rfind("\n", 0, match.start()) + 1
        line = command[line_start : _LINE_END.search(command, match.end()).start()]
        value = "" if match[0].startswith("export") else line
        words = re.findall(_SHELL_WORD, match["words"] or match["name"])
        values += [(word.strip("\"'"), value) for word in words]
    return [(name, value) for name, value in values if _SHELL_NAME.fullmatch(name)]


# A string of a JSON text. The last one of a text that was cut has no end quote.
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*(?:"|\Z)', re.DOTALL)
_WHOLE_ASSIGNMENT = re.compile(r"(?P<name>[A-Za-z_][\w.-]*)=.", re.DOTALL)


def mask_json_strings(text: str, *, secret_bearing: Collection[str] = ()) -> str:
    """Mask the sensitive assignments in the strings of a JSON text.

    A string that starts with a sensitive ``NAME=``, as ``docker inspect`` lists
    a container's environment, loses everything after the equals sign. In any
    other string, ``mask_assignments`` and then ``mask_addresses`` read the text.
    A name and its value that are two strings, such as a label or ``--password``
    and its word, are not read together. Whatever holds nothing sensitive stays as
    it is, byte for byte, and valid JSON stays valid.

    Args:
        text: The JSON text.
        secret_bearing: The names whose value is masked as a sensitive one's is.

    Returns:
        The text with each such value replaced by its name's placeholder.
    """

    def masked_text(string: str) -> str:
        return mask_addresses(mask_assignments(string, secret_bearing=secret_bearing))

    def masked(match: re.Match) -> str:
        try:
            string = json.loads(match[0], strict=False)
        except ValueError:
            return masked_text(match[0])
        whole = _WHOLE_ASSIGNMENT.match(string)
        placeholder = (
            _variable_placeholder(whole["name"], secret_bearing) if whole else None
        )
        shown = f"{whole['name']}={placeholder}" if placeholder else masked_text(string)
        return match[0] if shown == string else json.dumps(shown)

    return _JSON_STRING.sub(masked, text)


def environment_dump_command(
    names: Iterable[str], secret_bearing: Collection[str] = ()
) -> str:
    """Return a shell command that prints the environment without its secrets.

    A first ``env`` gives each sensitive variable its placeholder in what a second
    one prints, and ``sed`` then masks the addresses as ``mask_addresses`` does.
    The shell that runs it, which may be ``sh``, keeps every value. A variable is
    given a placeholder only where it is set. A name the shell cannot test, such
    as ``my.token``, is given one always.

    Args:
        names: The names of the variables that may be set.
        secret_bearing: Those among them that take in a secret.

    Returns:
        The command, to be followed by a redirection.
    """
    words = []
    for name in dict.fromkeys(names):
        placeholder = _variable_placeholder(name, secret_bearing)
        if placeholder is None:
            continue
        if _SHELL_NAME.fullmatch(name):
            words.append(f'${{{name}+"{name}={placeholder}"}}')
        else:
            words.append(shlex.quote(f"{name}={placeholder}"))
    masked_first = ["env", *words] if words else []
    return " ".join([*masked_first, "env", "|", _ADDRESSES_BY_SED])
