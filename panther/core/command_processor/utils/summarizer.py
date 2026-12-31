"""Command Summarizer.

Provides ``CommandSummarizer`` for compact, high-entropy log output instead of
dumping full command text.  Features include:

- Pattern-based classification (setup, build, install, network, cleanup, test,
  docker, ivy, other).
- Sensitive-information masking (passwords, tokens, keys, secrets).
- Configurable detail level: show all commands for small lists, show type
  summary + sample for large lists.
- Template-context summarization for logging render parameters.
- Command statistics (counts, top patterns, average length).

``masked_command_text`` and ``masked_commands`` mask a value that holds commands
for a log line, and ``masked_output`` a text such as a container's log.
``shown_command`` gives the text a container's own log lines show for a command.

A mask is a help against a slip, not a wall. The patterns read ``--name value``,
``name value`` and ``NAME=value`` where the name ends in password, token, key or
secret. They do not read ``--passwd X``, ``Authorization: Bearer X`` or
``password: X``, and of a quoted value or a ``$(...)`` with spaces they hide the
first word only. Before them, ``mask_addresses`` hides the ``user:X`` of
``https://user:X@host``.

This is part of the high-entropy logging strategy described in the command
processor architecture: log *what kind* of commands were generated rather
than their full text, with detailed output only at DEBUG level.
"""

import re
from collections import Counter
from typing import Any, Collection, Dict, List, Optional, Sequence, Set, Tuple

from panther.config.core.utils.sensitive_keys import (
    PLACEHOLDER,
    SENSITIVE_LAST_SEGMENTS,
    SENSITIVE_WORDS,
    WHOLE_PLACEHOLDER,
    expands_a_secret,
    is_sensitive_key,
    mask_addresses,
    mask_assignments,
    mask_sensitive,
    sensitive_placeholder,
)

_SECRET_WORDS = ("password", "token", "key", "secret")
_SECRET_WORD = rf"(?:{'|'.join(_SECRET_WORDS)})"

# The words of which a text must hold one for a mask to find a name in it: those
# of the patterns, and those that mark a quoted pair's name as sensitive. A
# pattern for another word needs that word here too.
_NAMING_WORDS = tuple(
    dict.fromkeys(
        (
            *_SECRET_WORDS,
            *(word for word, _ in SENSITIVE_WORDS),
            *SENSITIVE_LAST_SEGMENTS,
        )
    )
)
# Their first letters are tried before them, which takes less time
ANY_SECRET_WORD = re.compile(
    rf"(?=[{''.join({word[0]: None for word in _NAMING_WORDS})}])"
    rf"(?:{'|'.join(_NAMING_WORDS)})",
    re.IGNORECASE,
)

# A word that no other word takes as its value: an option with two dashes, or a
# variable in capitals, whose name ends in a secret word and that has a value of
# its own, and an option such as -key that is one dash and a secret word. Any other
# word may be a secret that only looks so, such as S3key=abc or -S3key, and so may
# a word that an earlier pattern masked with the word after it.
_NAMED_WORD = (
    rf"(?:(?:--[\w.-]*|-){_SECRET_WORD}[=\s]+[^\s]"
    r"|(?-i:(?!\d)[A-Z\d_]*(?:PASSWORD|TOKEN|KEY|SECRET)=(?!<MASKED>)[^=\s]))"
)

# A value: any word but one that is a placeholder already, such as the '<KEY>', of
# a model's text.
_WORD = rf"""(?!(?-i:['"]?{PLACEHOLDER.pattern}['"]?[,)\]}}]*(?:\s|\Z)))[^\s]+"""


def _secret_patterns(word: str, configuration: bool = False) -> List[Tuple[str, str]]:
    """Return the patterns that hide the value after a secret's name.

    Args:
        word: The pattern of a value.
        configuration: Whether they read a configuration's text, in which the
            word ``key`` before a blank is ordinary text and ``key: X`` names X.

    Returns:
        Each pattern with its replacement, in the order they are tried.
    """
    # What stands between a name and its value, and the value: after a space any
    # word but a named one, and right after an equals sign any word
    value = rf"(?:[=\s]*\s(?!{_NAMED_WORD})|[=\s]*=){word}"
    keys = [(rf"(?<!\.)key{value}", "key=<MASKED>")]
    if configuration:
        keys = [
            (rf"(?<=[\w-])key{value}", "key=<MASKED>"),
            (rf"(?<!\.)key[=\s]*=[=\s]*{word}", "key=<MASKED>"),
            (rf"key(\s*:\s+){word}", r"key\1<MASKED>"),
        ]
    return [
        (rf"password{value}", "password=<MASKED>"),
        (rf"token{value}", "token=<MASKED>"),
        # A bare word that ends in .key is a file's name, so the word after it
        # shows; app.key=X and --tls.key X are a variable and an option. They
        # come before the other keys: X itself may end in key.
        (rf"(?<=\.)key[=\s]*=[=\s]*{word}", "key=<MASKED>"),
        (rf"(?<![\w./-])(-[\w.-]*\.)key{value}", r"\1key=<MASKED>"),
        *keys,
        (rf"secret{value}", "secret=<MASKED>"),
    ]


class CommandSummarizer:
    """Smart command summarization for logging.

    All methods are ``@staticmethod``; the class serves as a namespace with
    shared class-level pattern tables (``COMMAND_PATTERNS`` for classification
    and ``SENSITIVE_PATTERNS`` for masking).

    Example:
        ::

            cmds = ["export FOO=bar", "mkdir -p /out", "echo done"]
            summary = CommandSummarizer.summarize_command_list(cmds)
            # "3 commands: export FOO=bar; mkdir -p /out; echo done"

            stats = CommandSummarizer.get_command_stats(cmds)
            # {"total": 3, "types": {"setup": 3}, ...}
    """

    # Common command patterns to recognize
    COMMAND_PATTERNS = {
        "setup": ["export", "mkdir", "cd", "cp", "mv", "chmod", "chown"],
        "build": ["make", "cmake", "gcc", "g++", "cargo", "npm", "python setup.py"],
        "install": ["apt-get", "yum", "pip", "npm install", "cargo install"],
        "network": ["wget", "curl", "git clone", "rsync", "scp"],
        "cleanup": ["rm", "rmdir", "clean", "purge", "uninstall"],
        "test": ["test", "pytest", "unittest", "check", "verify"],
        "docker": ["docker", "docker-compose"],
        "ivy": ["ivy_check", "ivy", "ivy compile"],
    }

    # Sensitive patterns to mask
    SENSITIVE_PATTERNS = _secret_patterns(_WORD)

    @staticmethod
    def summarize_command_list(commands: List[str], max_commands: int = 3) -> str:
        """Summarize a list of commands for logging.

        Args:
            commands: List of command strings
            max_commands: Maximum number of commands to show in detail

        Returns:
            Summary string suitable for logging
        """
        if not commands:
            return "No commands"

        total_count = len(commands)

        command_types = CommandSummarizer._classify_commands(commands)

        # Build summary
        if total_count <= max_commands:
            # Show all commands (masked for security)
            masked_commands = [
                CommandSummarizer._mask_sensitive(cmd) for cmd in commands
            ]
            commands_str = "; ".join(masked_commands)
            return f"{total_count} commands: {commands_str}"
        else:
            # Show summary with types and sample
            type_summary = CommandSummarizer._format_command_types(command_types)
            sample_commands = commands[:max_commands]
            masked_sample = [
                CommandSummarizer._mask_sensitive(cmd) for cmd in sample_commands
            ]
            sample_str = "; ".join(masked_sample)

            return f"{total_count} commands ({type_summary}). Sample: {sample_str}..."

    @staticmethod
    def summarize_template_context(context: Dict[str, Any], max_keys: int = 5) -> str:
        """Summarize template rendering context.

        Args:
            context: Template context dictionary
            max_keys: Maximum number of keys to show

        Returns:
            Summary string suitable for logging
        """
        if not context:
            return "Empty context"

        total_keys = len(context)

        # Identify important vs. verbose keys
        important_keys = []
        verbose_keys = []

        for key, value in context.items():
            if CommandSummarizer._is_important_context_key(key, value):
                important_keys.append(key)
            else:
                verbose_keys.append(key)

        # Build summary
        summary_parts = [f"{total_keys} parameters"]

        if important_keys:
            if len(important_keys) <= max_keys:
                key_summary = CommandSummarizer._format_context_keys(
                    context, important_keys
                )
                summary_parts.append(f"key params: {key_summary}")
            else:
                sample_keys = important_keys[:max_keys]
                key_summary = CommandSummarizer._format_context_keys(
                    context, sample_keys
                )
                summary_parts.append(
                    f"key params: {key_summary}... (+{len(important_keys) - max_keys} more)"
                )

        if verbose_keys:
            summary_parts.append(f"{len(verbose_keys)} verbose params")

        return " | ".join(summary_parts)

    @staticmethod
    def get_command_stats(commands: List[str]) -> Dict[str, Any]:
        """Get command statistics for logging.

        Args:
            commands: List of command strings

        Returns:
            Dictionary with command statistics
        """
        if not commands:
            return {"total": 0, "types": {}, "patterns": []}

        command_types = CommandSummarizer._classify_commands(commands)

        # Analyze command patterns
        patterns = []
        for cmd in commands:
            first_word = cmd.strip().split()[0] if cmd.strip() else ""
            if first_word:
                patterns.append(first_word)

        pattern_counts = Counter(patterns)
        top_patterns = [
            f"{cmd}({count})" for cmd, count in pattern_counts.most_common(3)
        ]

        return {
            "total": len(commands),
            "types": dict(command_types),
            "top_patterns": top_patterns,
            "avg_length": (
                sum(len(cmd) for cmd in commands) // len(commands) if commands else 0
            ),
        }

    @staticmethod
    def summarize_single_command(command: str, max_length: int = 100) -> str:
        """Summarize a single command for logging.

        Args:
            command: Command string
            max_length: Maximum length for summary

        Returns:
            Summarized command string
        """
        if not command:
            return "Empty command"

        # Mask sensitive information
        masked_cmd = CommandSummarizer._mask_sensitive(command)

        # Truncate if too long
        if len(masked_cmd) <= max_length:
            return masked_cmd
        else:
            return masked_cmd[: max_length - 3] + "..."

    @staticmethod
    def _classify_commands(commands: List[str]) -> Counter:
        """Classify commands by type based on patterns."""
        types = Counter()

        for cmd in commands:
            cmd_lower = cmd.lower().strip()
            classified = False

            for cmd_type, patterns in CommandSummarizer.COMMAND_PATTERNS.items():
                for pattern in patterns:
                    if pattern in cmd_lower:
                        types[cmd_type] += 1
                        classified = True
                        break
                if classified:
                    break

            if not classified:
                types["other"] += 1

        return types

    @staticmethod
    def _format_command_types(command_types: Counter) -> str:
        """Format command type summary."""
        if not command_types:
            return "no types"

        # Sort by count, show top 3
        sorted_types = command_types.most_common(3)
        type_strs = [f"{cmd_type}: {count}" for cmd_type, count in sorted_types]

        total_types = len(command_types)
        if total_types > 3:
            type_strs.append(f"+{total_types - 3} more")

        return ", ".join(type_strs)

    @staticmethod
    def _is_important_context_key(key: str, value: Any) -> bool:
        """Determine if a context key is important for logging."""
        # Important keys are typically short, non-verbose values
        key_lower = key.lower()

        # Always important
        important_keys = {
            "name",
            "type",
            "role",
            "protocol",
            "implementation",
            "port",
            "host",
            "timeout",
            "version",
            "env",
            "mode",
        }

        if key_lower in important_keys:
            return True

        # Verbose keys to skip
        verbose_indicators = {
            "config",
            "template",
            "content",
            "data",
            "params",
            "arguments",
            "full_",
            "detailed_",
            "raw_",
        }

        if any(indicator in key_lower for indicator in verbose_indicators):
            return False

        # Check value type and size
        if isinstance(value, (dict, list)) and len(str(value)) > 50:
            return False

        if isinstance(value, str) and len(value) > 100:
            return False

        return True

    @staticmethod
    def _format_context_keys(context: Dict[str, Any], keys: List[str]) -> str:
        """Format context keys for summary, with the secrets masked."""
        key_strs = []
        # Masked as a whole, since a program's name can tell that its arguments
        # are secret, and before a long text is cut, which may cut a name off
        masked = masked_commands(context)

        for key in keys:
            value = context[key]
            if isinstance(value, (dict, list)):
                value_str = f"{type(value).__name__}({len(value)})"
            elif value is None or isinstance(value, bool):
                value_str = str(value)
            else:
                value_str = str(masked[key])
                if isinstance(value, str) and len(value_str) > 20:
                    value_str = f'"{value_str[:17]}..."'

            key_strs.append(f"{key}={value_str}")

        return ", ".join(key_strs)

    @staticmethod
    def _mask_sensitive(
        command: str, patterns: Sequence[Tuple[str, str]] = SENSITIVE_PATTERNS
    ) -> str:
        """Mask sensitive information in commands.

        The patterns are tried after the ``'NAME': 'value'`` pairs of a dict's
        or a JSON object's text, whose names are read by the rule of
        ``panther.config.core.utils.sensitive_keys``. Most texts hold no word
        of either, and are given back at once, but for their addresses.
        """
        command = mask_addresses(command)
        if not ANY_SECRET_WORD.search(command):
            return command
        masked = _mask_quoted_pairs(command)

        for pattern, replacement in patterns:
            masked = re.sub(pattern, replacement, masked, flags=re.IGNORECASE)

        return masked


# The name of a quoted pair up to the quote that opens its value, and the value,
# by that quote. A text that was cut may end before the closing quote.
_QUOTED_NAME = re.compile(
    r"""(?P<quote>['"])(?P<name>[A-Za-z_][\w.-]*)(?P=quote)\s*:\s*(?P<opens>['"])"""
)
_QUOTED_VALUE = {
    "'": re.compile(r"""(?:\\.|[^'\\])*""", re.DOTALL),
    '"': re.compile(r"""(?:\\.|[^"\\])*""", re.DOTALL),
}


def _mask_quoted_pairs(text: str) -> str:
    """Mask the value of each ``'NAME': 'value'`` whose name is sensitive."""
    shown, end = [], 0
    for match in _QUOTED_NAME.finditer(text):
        placeholder = sensitive_placeholder(match["name"])
        start = match.end()
        if match.start() < end or placeholder is None:
            continue
        value_end = _QUOTED_VALUE[match["opens"]].match(text, start).end()
        if value_end > start:
            shown += [text[end:start], placeholder]
            end = value_end
    return "".join(shown) + text[end:]


# The patterns for the text of a configuration.
CONFIGURATION_PATTERNS = _secret_patterns(_WORD, configuration=True)

# The entries in which a command holds its program and its arguments.
_PROGRAM_AND_ARGUMENTS = (
    ("executable", "arguments"),
    ("command_binary", "command_args"),
)


def masked_command_text(value: Any, *, configuration: bool = False) -> str:
    """Return the text a log line shows for a value that holds commands.

    Args:
        value: A command, a list of commands or words, or a mapping that holds
            some, such as a manager's ``run_cmd`` or a template's parameters.
        configuration: Whether the value is a configuration, as in
            ``masked_commands``.

    Returns:
        The text of ``masked_commands``, which is ``str(value)`` when nothing in
        a value built of dicts, lists, tuples and scalars is masked.
    """
    return str(masked_commands(value, configuration=configuration))


def masked_commands(value: Any, *, configuration: bool = False) -> Any:
    """Copy a value that holds commands with the secrets in it masked.

    Two masks apply. ``mask_sensitive`` first replaces the value of every
    sensitive key, such as an environment's ``API_TOKEN``. The patterns of
    ``CommandSummarizer`` then mask each text left, such as the word after
    ``--password``, as far as they reach and without cutting the text. They
    read an option and its value in one text, so a list or tuple that holds no
    dict, list or tuple is also read joined by spaces, and is shown that way
    when only the joined text matches a pattern. The arguments of a program are
    read after its name in the same way, so the argument of ``set-password`` is
    masked. Sets and models are not read joined. The patterns also mask the
    word after a bare word that ends in key, token, password or secret, even
    when it is no secret; only a name that ends in ``.key`` is a file's.
    In a configuration, whose descriptions and lists of words are ordinary text,
    the word ``key`` alone names a value only in ``key=X`` and ``key: X``.

    Args:
        value: A command, a list of commands or words, or a mapping that holds
            some.
        configuration: Whether the value is a configuration.

    Returns:
        A masked copy of a dict, list or tuple, and the masked text of any other
        value. The value itself is never changed.
    """
    patterns = (
        CONFIGURATION_PATTERNS
        if configuration
        else CommandSummarizer.SENSITIVE_PATTERNS
    )
    shown = mask_sensitive(value)
    if isinstance(shown, (dict, list, tuple)):
        return _mask_texts(shown, patterns)
    return CommandSummarizer._mask_sensitive(str(shown), patterns)


def _mask_texts(value: Any, patterns: Sequence[Tuple[str, str]]) -> Any:
    """Copy nested dicts, lists and tuples with each text in them masked.

    Any other value, such as a ShellCommand, stays as it is unless its ``repr``
    shows a secret; the masked ``repr`` then takes its place.
    """
    if isinstance(value, dict):
        masked = {key: _mask_texts(item, patterns) for key, item in value.items()}
        for program, arguments in _PROGRAM_AND_ARGUMENTS:
            if isinstance(value.get(program), str) and arguments in value:
                masked[arguments] = _mask_arguments(
                    value[program], masked[arguments], patterns
                )
        return masked
    if isinstance(value, (list, tuple)):
        items = [_mask_texts(item, patterns) for item in value]
        if not any(isinstance(item, (dict, list, tuple)) for item in items):
            words = " ".join(str(item) for item in items)
            masked_words = CommandSummarizer._mask_sensitive(words, patterns)
            if masked_words != words:
                return masked_words
        return items if isinstance(value, list) else tuple(items)
    text = value if isinstance(value, str) else repr(value)
    masked_text = CommandSummarizer._mask_sensitive(text, patterns)
    return value if masked_text == text else masked_text


def _mask_arguments(
    program: str, arguments: Any, patterns: Sequence[Tuple[str, str]]
) -> Any:
    """Mask a program's arguments, a text or words, as they read after its name.

    Only the program's last word matters, and the first argument, which is that
    word's value when the word names a secret.
    """
    if isinstance(arguments, str):
        words = arguments
    elif isinstance(arguments, (list, tuple)):
        words = " ".join(str(word) for word in arguments)
    else:
        return arguments
    last_word = program.split()[-1] if program.split() else ""
    alone = CommandSummarizer._mask_sensitive(f"{last_word}\n", patterns)
    joined = CommandSummarizer._mask_sensitive(f"{last_word} {words}", patterns)
    if not last_word or joined == f"{last_word} {words}":
        return arguments
    # A pattern keeps a name's length and puts one equals sign after it.
    return joined[len(alone) :]


# A NAME=<placeholder>, which the patterns must not read again.
_PLACED = re.compile(rf"((?<![\w.-])[\w.-]+={WHOLE_PLACEHOLDER.pattern})")

# The patterns for a line that holds one. They leave a value that is a
# placeholder, and hide one that holds it further on, as in --password a_token=X.
AROUND_PLACEHOLDERS = _secret_patterns(
    rf"""(?!(?-i:['"]?{WHOLE_PLACEHOLDER.pattern}))[^\s]+"""
)

# The variable that a printf -v writes
_WRITTEN_NAME = re.compile(
    r"(?<![\w./-])printf[ \t]+-v[ \t]*\$?['\"]?(?P<name>[A-Za-z_]\w*)"
)


def masked_output(
    text: str, *, command: bool = False, secret_bearing: Collection[str] = ()
) -> str:
    """Return a text of many lines with the secrets in it masked.

    ``mask_assignments`` reads the whole text first. The patterns of
    ``CommandSummarizer`` then read each line. They leave each ``NAME=`` with
    its placeholder as it is, unless it is part of an option's value.

    Args:
        text: The text, such as the log of a container.
        command: Whether the text is a command, and not a log.
        secret_bearing: The names of the variables that take in a secret, whose
            ``NAME=value`` is masked as a sensitive one's is.

    Returns:
        The masked text, with the same lines when it is a log without traces of
        a value that runs over several.
    """
    lines = []
    assignments_masked = mask_assignments(
        text, command=command, secret_bearing=secret_bearing
    )
    for line in assignments_masked.split("\n"):
        if "=<" in line:
            line = CommandSummarizer._mask_sensitive(line, AROUND_PLACEHOLDERS)
        parts = _PLACED.split(line)
        parts[::2] = map(CommandSummarizer._mask_sensitive, parts[::2])
        lines.append("".join(parts))
    return "\n".join(lines)


def _names_a_secret(command: str, secret_bearing: Collection[str]) -> bool:
    """Tell whether a sensitive variable's value is a word of a command that runs.

    Args:
        command: The command as written, before the shell reads it.
        secret_bearing: The names of the variables that take in a secret.

    Returns:
        True when it expands a variable with a sensitive name, such as
        ``$API_TOKEN``, or one that takes in a secret, or writes one of these with
        ``printf -v``.
    """
    return expands_a_secret(command, secret_bearing) or any(
        is_sensitive_key(match["name"]) or match["name"] in secret_bearing
        for match in _WRITTEN_NAME.finditer(command)
    )


def shown_command(command: str, secret_bearing: Collection[str] = ()) -> str:
    """Return the text a container's log shows for a command that hides a secret.

    The text is the masked command as written, so a variable or a ``$(...)`` in
    it shows by name and never by value.

    Args:
        command: The command as written, before the shell reads it.
        secret_bearing: The names of the variables that take in a secret: a command
            that expands one hides a secret too.

    Returns:
        The text, or an empty string for a command that carries no secret a mask
        finds and neither expands a variable that holds one nor writes one with
        ``printf -v``: its log shows it as it runs.
    """
    shown = masked_output(command, command=True)
    hides = shown != command or _names_a_secret(command, secret_bearing)
    return shown if hides else ""
