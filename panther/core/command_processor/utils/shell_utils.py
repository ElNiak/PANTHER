r"""Shell command utility functions.

Low-level functions for escaping, parsing, normalizing, splitting, and
combining shell command strings.  These are used internally by
``ShellCommand`` and ``CommandProcessor`` but are also exported from the
package for direct use.

Functions:
    escape_shell_command:
        Keep the quotes, operators and redirections of a command that ``shlex``
        can parse, and quote one that it cannot parse.
    parse_command_with_redirections:
        Split a command into its base part and a list of ``(operator, target)``
        redirection tuples.
    reconstruct_command_with_redirections:
        Rejoin a base command with its redirection tuples using conventional
        shell formatting (e.g., ``2>/dev/null`` without spaces).
    validate_redirection_syntax:
        Detect malformed redirections like ``2/dev/null`` (missing ``>``).
    normalize_command_ending:
        Strip a trailing ``&&`` or ``;`` from a command string, and keep the
        ``&`` that runs a command in the background.
    without_background_sign:
        Take that ``&`` off a normalized command.
    split_complex_command:
        Split a compound command on ``&&``, ``||``, and ``;`` respecting quotes.
    combine_shell_constructs:
        Merge consecutive list elements that form a single multiline shell
        construct (for/done, if/fi, while/done, case/esac, function/{/}).

Example:
    ::

        from panther.core.command_processor.utils.shell_utils import (
            combine_shell_constructs,
        )

        fragments = ["for f in *.pcap", "do", "  tshark -r $f", "done"]
        combined = combine_shell_constructs(fragments)
        # combined == ["for f in *.pcap\ndo\n  tshark -r $f\ndone"]
"""

import itertools
import logging
import re
import shlex
from typing import TYPE_CHECKING, List, Tuple, Union

from panther.core.command_processor.utils.summarizer import masked_command_text

if TYPE_CHECKING:
    from panther.core.command_processor.models.shell_command import ShellCommand

# A text that is one quoted word: the quote that opens it closes at its end.
_QUOTED_WORD = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*\"""", re.DOTALL)


def escape_shell_command(cmd: str) -> str:
    """Return a command as text for a shell script, quoted only if need be.

    A command that ``shlex`` can parse keeps its quotes, operators and
    redirections, since the shell that runs the script reads them:

    - A command that is one quoted word, such as ``'ls -la'``, loses that pair
      of quotes. Quotes that belong to different words stay, and so do those
      of a word with double quotes nested in it, such as ``"$(echo "a b")"``.
    - Each line of a multi-line command is read on its own, without the blanks
      around it; an empty line is dropped.
    - A line that starts with a control structure, a variable assignment or a
      builtin such as ``export`` is returned as it is.
    - Any other line whose quotes are paired is cut at each ``;`` outside
      quotes. Its parts are joined with `` ; ``, so a ``;`` at its end is
      dropped. A ``&&`` or ``&`` at its end stays.
    - Only a part that ``shlex`` cannot parse, such as one with an open quote, is
      quoted, as one word and with its redirections after it. One that holds a
      shell variable or a command substitution, or that starts with ``(`` or
      ``{``, is not quoted even then.

    Args:
        cmd: The shell command to escape

    Returns:
        The command's text for a shell script
    """
    cmd = cmd.strip()
    if _QUOTED_WORD.fullmatch(cmd):
        cmd = cmd[1:-1]

    # Handle multiline commands
    if "\n" in cmd:
        lines = cmd.split("\n")
        escaped_lines = []
        for line in lines:
            line = line.strip()
            if line:
                # Process each line separately
                escaped_line = _escape_single_line(line)
                escaped_lines.append(escaped_line)
        return "\n".join(escaped_lines)

    # Handle single line commands
    return _escape_single_line(cmd)


def _escape_single_line(cmd: str) -> str:
    """Escape a single line command."""
    # Check for shell control structures
    control_structures = ["if ", "while ", "for ", "until ", "case ", "function "]
    if any(cmd.startswith(struct) for struct in control_structures):
        return cmd

    # Check for variable assignments
    if "=" in cmd and not cmd.startswith("(") and not " " in cmd.split("=")[0]:
        parts = cmd.split(" ", 1)
        if "=" in parts[0] and not parts[0].startswith("-"):
            # This is a variable assignment
            return cmd

    # Check for shell built-ins
    shell_builtins = ["export", "set", "unset", "source", ".", "eval", "exec"]
    first_word = cmd.split()[0] if cmd.split() else ""
    if first_word in shell_builtins:
        return cmd

    # Handle commands with semicolons
    if ";" in cmd and not cmd.count('"') % 2 and not cmd.count("'") % 2:
        # Split by semicolon, but not within quotes and not escaped semicolons (\;)
        parts = []
        current = []
        in_single_quote = False
        in_double_quote = False
        prev_char = ""

        for char in cmd:
            if char == "'" and not in_double_quote:
                in_single_quote = not in_single_quote
            elif char == '"' and not in_single_quote:
                in_double_quote = not in_double_quote
            elif (
                char == ";"
                and not in_single_quote
                and not in_double_quote
                and prev_char != "\\"
            ):
                parts.append("".join(current).strip())
                current = []
                prev_char = char
                continue
            current.append(char)
            prev_char = char

        if current:
            parts.append("".join(current).strip())

        # If only one part after splitting, the semicolons were all escaped - treat as simple command
        if len(parts) <= 1:
            return _escape_simple_command(parts[0] if parts else cmd)

        escaped_parts = [_escape_simple_command(part) for part in parts if part]
        return " ; ".join(escaped_parts)

    # Handle simple commands
    return _escape_simple_command(cmd)


def _escape_simple_command(cmd: str) -> str:
    """Escape a simple command without complex shell constructs.

    A command that ``shlex`` can parse is returned unchanged. A redirection
    belongs to the simple command before it, and moving it past ``||``,
    ``&&`` or ``|`` changes what it applies to: ``cp X 2>/dev/null || true``
    silences ``cp``, but ``cp X || true 2>/dev/null`` silences only ``true``.
    Only a command that ``shlex`` cannot parse has its redirections taken out,
    the rest escaped, and the redirections appended again.
    """
    try:
        shlex.split(cmd)
    except ValueError:
        pass
    else:
        return cmd

    # Handle redirections
    cmd_without_redir, redirections = parse_command_with_redirections(cmd)

    # Escape the command part
    escaped_cmd = escape_shell_command_without_redirections(cmd_without_redir)

    # Reconstruct with redirections
    if redirections:
        return reconstruct_command_with_redirections(escaped_cmd, redirections)

    return escaped_cmd


def escape_shell_command_without_redirections(cmd: str) -> str:
    """Escape a shell command after redirections have been removed.

    Args:
        cmd: Command string without redirections

    Returns:
        Escaped command string
    """
    import re

    # Check if this is a shell control structure that should not be escaped
    control_structure_patterns = [
        r"^\s*\(",  # Commands starting with parentheses (subshells)
        r"^\s*if\s+",  # Conditional statements
        r"^\s*for\s+",  # For loops
        r"^\s*while\s+",  # While loops
        r"^\s*case\s+",  # Case statements
        r"^\s*\{",  # Brace-grouped commands
    ]

    # If this is a control structure, don't escape it (trust it's properly formed)
    for pattern in control_structure_patterns:
        if re.match(pattern, cmd):
            return cmd

    # Use shlex.quote for proper escaping of regular commands
    try:
        # Try to parse the command to see if it's already properly quoted
        shlex.split(cmd)
        # If parsing succeeds, the command is already properly formatted
        return cmd
    except ValueError:
        # If parsing fails, we need to escape it
        # Check for legitimate shell variables/expansions that should NOT be escaped
        import re

        # Patterns for legitimate shell constructs that should be preserved
        shell_variable_patterns = [
            r"\$\?",  # Exit status variable
            r"\$\w+",  # Shell variables like $HOME, $PWD
            r"\$\{\w+\}",  # Shell variables in braces like ${HOME}
            r"\$\(\s*\w+.*?\)",  # Command substitution like $(command)
            r"\$\d+",  # Positional parameters like $1, $2
            r"\$\*",  # All positional parameters
            r"\$@",  # All positional parameters quoted
        ]

        # If the command contains legitimate shell constructs, don't escape the whole thing
        has_shell_constructs = any(
            re.search(pattern, cmd) for pattern in shell_variable_patterns
        )

        if has_shell_constructs:
            # This command contains shell variables/expansions, don't escape it
            return cmd

        # Quote the entire command if it contains special characters but no shell constructs
        if any(char in cmd for char in ["`", "\\", '"', "'"]):
            return shlex.quote(cmd)
        return cmd


def parse_command_with_redirections(cmd: str) -> Tuple[str, List[Tuple[str, str]]]:
    """Parse a command and extract redirection operators.

    Args:
        cmd: Command string potentially containing redirections

    Returns:
        Tuple of (command_without_redirections, list_of_redirections)
        Each redirection is a tuple of (operator, target)
    """
    # Regex to match redirection operators
    # Matches: >, >>, <, <<, 2>, 2>>, &>, &>>
    redirection_pattern = r"(\d*[<>]+&?|\d*&[<>]+)\s*(\S+)"

    redirections = []

    # Find all redirections
    for match in re.finditer(redirection_pattern, cmd):
        operator = match.group(1)
        target = match.group(2)
        redirections.append((operator, target))

    # Remove redirections from command
    cmd_without_redirections = re.sub(redirection_pattern, "", cmd).strip()

    return cmd_without_redirections, redirections


def reconstruct_command_with_redirections(
    cmd: str, redirections: List[Tuple[str, str]]
) -> str:
    """Reconstruct a command with its redirections.

    Args:
        cmd: Base command without redirections
        redirections: List of (operator, target) tuples

    Returns:
        Complete command with redirections
    """
    if not redirections:
        return cmd

    result = cmd
    for operator, target in redirections:
        # Preserve conventional shell redirection formatting
        # Common patterns like 2>/dev/null, 2>&1 should not have spaces
        if operator in ("2>", "1>", "2>>", "1>>", "2>&", "1>&") and target in (
            "/dev/null",
            "1",
            "2",
        ):
            result += f" {operator}{target}"
        elif operator.endswith(">&") and target.isdigit():
            # Handle patterns like 2>&1, 1>&2 without spaces
            result += f" {operator}{target}"
        elif operator.endswith(">") and target == "/dev/null":
            # Handle any redirection to /dev/null without spaces
            result += f" {operator}{target}"
        else:
            # Default case with space (for readability in other cases)
            result += f" {operator} {target}"

    return result


def validate_redirection_syntax(cmd: str) -> bool:
    """Validate that redirection syntax in a command is correct.

    Common issues this catches:
    - Missing > in redirections (e.g., "2/dev/null" should be "2>/dev/null")
    - Malformed redirection operators

    A digit run before '/dev/null' counts at the start of a word or right
    after '>', ';', '&', '|' or '=', so 'cmd >2/dev/null' and 'x=2/dev/null'
    are reported and 'x2/dev/null' is not. Before any other path a digit run
    counts only at the start of a word, so a version directory such as
    '1.7/quic' passes; a word that starts with digits and a slash, such as the
    relative path '2024/logs', is still reported. A lone digit and a path are
    reported only for a path under /dev, so 'timeout 300 /usr' and
    'cmd 2 /tmp/x' pass.

    Args:
        cmd: Command string to validate

    Returns:
        True if redirection syntax is valid, False otherwise
    """
    import re

    # Check for patterns that look like malformed redirections
    malformed_patterns = [
        r"(?:^|[\s>;&|=])\d+/dev/null",  # Missing > before /dev/null
        r"(?:^|\s)\d+/\w+",  # Missing > before path-like strings
        r"\s[0-9]\s+/dev/",  # Space-separated digit and device (should be 2>/dev/..)
    ]

    for pattern in malformed_patterns:
        if re.search(pattern, cmd):
            return False

    return True


def _ends_escaped(text: str) -> bool:
    """Tell whether a backslash escapes the last character of a text."""
    before = text[:-1]
    return (len(before) - len(before.rstrip("\\"))) % 2 == 1


def _ends_in_a_command(text: str) -> bool:
    """Tell whether a '&' after a text would run a command in the background.

    It would not after an operator, an open parenthesis or a newline, nor after
    a word that awaits a command, such as 'do', or a construct's open header, such
    as 'for i in 1' or 'f()': bash refuses a '&' there.
    """
    text = text.rstrip(" \t")
    while text.endswith("\\\n") and _ends_escaped(text):
        text = text[:-2].rstrip(" \t")
    if not text or (text[-1] in ";&|<>(\n" and not _ends_escaped(text)):
        return False
    reader = _ConstructReader("function")
    reader.reaches_the_end(f"{text} &")
    return reader.final_sign != "stray"


def normalize_command_ending(cmd: str) -> str:
    r"""Remove a separator at a command's end, and keep a background sign.

    - A final ``&&`` or ``;`` is removed.
    - A final ``&`` stays, so the command runs in the background, as in a shell.
      One with no command before it, as in ``ls; &`` or ``then &``, is removed:
      bash refuses it. A condition that ends in one always succeeds, so a loop
      such as ``while read -r line &`` never ends.
    - An escaped ``\;``, as ``find -exec`` needs it, or ``\&`` is an argument and
      stays.
    - The end of a case arm that stands alone, ``;;``, ``;&`` or ``;;&``, becomes
      ``;``. combine_shell_constructs restores it in a case.

    Args:
        cmd: The command to normalize

    Returns:
        Command with normalized ending
    """
    cmd = cmd.strip()
    if cmd in _ARM_ENDS:
        return ";"
    if cmd.endswith("&&") and not _ends_escaped(cmd[:-1]):
        cmd = cmd[:-2].strip()
    if cmd.endswith("&") and not (_ends_escaped(cmd) or _ends_in_a_command(cmd[:-1])):
        cmd = cmd[:-1].strip()
    if cmd.endswith(";") and not _ends_escaped(cmd):
        cmd = cmd[:-1].strip()
    return cmd


def without_background_sign(command: str) -> str:
    r"""Return a normalized command without the ``&`` that ends it.

    Args:
        command: The command, as normalize_command_ending returns it

    Returns:
        The command as it would run in the foreground; the command itself when it
        ends in no such ``&``, as in ``echo \&`` or in a comment's last ``&``
    """
    if not command.endswith("&"):
        return command
    reader = _ConstructReader("function")
    reader.reaches_the_end(command)
    return command[:-1].rstrip() if reader.final_sign == "background" else command


def split_complex_command(cmd: str) -> List[str]:
    """Split a complex command into individual commands.

    Handles:
    - Commands separated by &&
    - Commands separated by ;
    - Commands separated by ||

    Args:
        cmd: Complex command string

    Returns:
        List of individual commands
    """
    # First, handle quoted sections
    parts = []
    current = []
    in_single_quote = False
    in_double_quote = False
    i = 0

    while i < len(cmd):
        char = cmd[i]

        if char == "'" and not in_double_quote:
            in_single_quote = not in_single_quote
        elif char == '"' and not in_single_quote:
            in_double_quote = not in_double_quote
        elif not in_single_quote and not in_double_quote:
            # Check for operators
            if i + 1 < len(cmd):
                two_char = cmd[i : i + 2]
                if two_char in ["&&", "||"]:
                    parts.append("".join(current).strip())
                    current = []
                    i += 2
                    continue
            if char == ";":
                # Skip escaped semicolons (\;) used by find -exec
                prev_char = cmd[i - 1] if i > 0 else ""
                if prev_char != "\\":
                    parts.append("".join(current).strip())
                    current = []
                    i += 1
                    continue

        current.append(char)
        i += 1

    if current:
        parts.append("".join(current).strip())

    return [part for part in parts if part]


# 'function NAME', 'function NAME()' or 'NAME()', then optionally the body's
# opening brace and anything after it. The name is the group 'keyword_name' in
# the 'function NAME' style and 'name' in the 'NAME()' style.
#
# A name is an ASCII letter or '_', then any number of word characters
# (Python's Unicode \w, so non-ASCII letters and digits pass after the first
# character), '.', ':' or '-'. bash accepts other names too, for example ones
# with a leading digit, '@', '/', '+' or '%'; a definition with such a name
# that is split across elements is not combined, so each of its lines runs on
# its own. The compose entrypoint reads a function's name back with a grep
# that reads only the 'NAME()' style, with nothing but blanks between the name
# and '()', and a name of [[:alnum:]_] characters. It reads an empty name for
# a 'function NAME' header, for 'foo ( )', and for a name holding '.', ':' or
# '-'.
_FUNCTION_HEADER = re.compile(
    r"^(?:function\s+(?P<keyword_name>[A-Za-z_][\w.:-]*)(?:\s*\(\s*\))?"
    r"|(?P<name>[A-Za-z_][\w.:-]*)\s*\(\s*\))"
    r"(?:\s*\{.*)?$"
)


def _function_header(command):
    """Match a command's first line against the function header pattern.

    Args:
        command: The command text; leading blank lines and the first line's
            surrounding blanks are ignored.

    Returns:
        The match of _FUNCTION_HEADER on the first line, or None.
    """
    first_line = command.strip().split("\n", 1)[0].strip()
    return _FUNCTION_HEADER.match(first_line)


def _function_name(header) -> str:
    """Return the function name a header match holds.

    Args:
        header: A match of _FUNCTION_HEADER.

    Returns:
        str: The name, in either header style.
    """
    return header.group("keyword_name") or header.group("name")


def starts_function_definition(command: str) -> bool:
    """Tell whether a command opens a shell function definition.

    Only the command's first line is read, a simplification of bash, which
    also defines a function after a comment line or later in a multi-line
    command: the line must be a function header, 'function NAME',
    'function NAME()' or 'NAME()', optionally followed by the opening brace and
    the start of the body. The match is case sensitive. 'function ' or '() {'
    anywhere else, in an argument, a quoted string or a here-document's body,
    does not open a function.

    Args:
        command: The command text; leading and trailing blanks are ignored.

    Returns:
        bool: True when the command's first line is a function header.
    """
    return _function_header(command) is not None


# A run of a word's plain characters.
_PLAIN = re.compile(r"[^ \t\n;&|()<>'\"\\`$]+")
# A character or a run of them that ends a command or a word: a case arm's end,
# a redirection, a function header's '()', a newline or a control operator.
_OPERATOR = re.compile(
    r";;&|;;|;&|&&|\|[|&]|<<<|<<-?|<>|>>|>\||[<>]&?|\([ \t]*\)|[\n;&|()]"
)
# The operators that end an arm of a case, and all that may end a command.
_ARM_ENDS = (";;", ";&", ";;&")
_COMMAND_ENDS = ("\n", ";", "&", *_ARM_ENDS)
# An array's name and the '[' of its subscript, where an assignment may stand.
_SUBSCRIPT = re.compile(r"[A-Za-z_]\w*\[")
# For each text that opens a quote, an expansion or parentheses: what ends it, and
# where to stop on the way there. A '#' comment is read in an array only.
_SPANS = {
    "'": ("'", re.compile(r"'")),
    "$'": ("'", re.compile(r"['\\]")),
    '"': ('"', re.compile(r'["\\$`]')),
    "`": ("`", re.compile(r"[`\\]")),
    "${": ("}", re.compile(r"""[}'"\\$`]""")),
    "[": ("]", re.compile(r"""[]['"\\$`]""")),
    "$[": ("]", re.compile(r"""[]['"\\$`]""")),
    "(": (")", re.compile(r"""[()'"\\$`]""")),
    "=(": (")", re.compile(r"""[()'"\\$`]|(?<![^\s;&|()<>])#""")),
}
# The reserved words after which bash still reads a reserved word.
_BEFORE_A_COMMAND = frozenset(
    ("if", "then", "elif", "else", "while", "until", "do", "{", "!", "time")
    + ("coproc", "fi", "done", "esac", "}")
)
_LOOP_WORDS = (frozenset({"while", "until", "for", "select"}), "done")
# For each construct: the words that open one, and the word that closes it.
_CONSTRUCT_WORDS = {
    "while": _LOOP_WORDS,
    "for": _LOOP_WORDS,
    "if": (frozenset({"if"}), "fi"),
    "case": (frozenset({"case"}), "esac"),
    "function": (frozenset({"{"}), "}"),
}
# The words that open a loop, an if or a group, and the words that close one. An
# open case is known by the reader's nesting.
_OPENING_WORDS = _LOOP_WORDS[0] | {"if", "{"}
_CLOSING_WORDS = frozenset({"done", "fi", "}"})
# The reserved words that a command must follow.
_AWAITING_WORDS = _BEFORE_A_COMMAND - _CLOSING_WORDS - {"esac"}


class _ConstructReader:
    """Read a construct, element by element, up to its own end.

    The end is the closing word, 'done', 'fi', 'esac' or '}', that balances the
    words that opened a construct of this kind. Only a whole word that stands
    where bash reads a reserved word counts, never an argument, a redirection's
    target or a case pattern. Quotes, '${ }', '$( )', '$(( ))', '<( )',
    backquotes and the parentheses of an array or a pattern belong to the word
    they stand in, so nothing inside them counts; nor does anything in a comment,
    a here-document, '[[ ]]' or '(( ))'. As in bash, 'Done' is no closing word;
    only the construct's own first word may have capitals, because
    combine_shell_constructs opens a construct for 'While' too. Text after the
    end, such as a redirection or a call of the function, belongs to the same
    command, with all that it opens in turn. So does the command that a '|', '||'
    or '&&' at the end of an element waits for, and the body that a function's
    header waits for.

    Two forms end a function although bash would read on for another '}', so that
    a slip fails alone and does not take the commands after it along: a one-line
    definition whose last word only ends in a '}' or is a '}' argument, as in
    'f() { echo a}' and 'f() { echo a }', and a '{' that touches the next word, as
    in 'f() {echo a'.

    The methods that read are generators: at the end of an element each waits
    there for the next one, so every element is read once. What they yield tells
    whether the construct is whole.

    ``shell_reader`` in ``core`` has the newer reader, which finds what runs.

    Attributes:
        construct: The construct's kind, a key of _CONSTRUCT_WORDS.
        awaits_a_pattern: Whether the element read last ends where a case's next
            patterns may start, as after a ';;' in a case.
        final_sign: What the '&' is in which it ends: 'background' after a
            command, 'stray' where no command precedes it, as after 'do', after a
            construct's open header or a case's pattern; empty when it ends in no
            such operator, as in a comment or a here-document.
    """

    def __init__(self, construct):
        """Start before the construct's first element.

        Args:
            construct: The construct's kind, a key of _CONSTRUCT_WORDS.
        """
        self.construct = construct
        self.awaits_a_pattern = False
        self.final_sign = ""
        self._text = ""
        self._index = 0
        # The words and operators of the first element, if it is a function's only
        # line.
        self._line = None
        self._reading = self._read_commands()

    def reaches_the_end(self, element, first=False) -> bool:
        """Read the construct's next element.

        Args:
            element: The element's command.
            first: Whether it is the element that opens the construct.

        Returns:
            bool: False while the construct, or a quote or a here-document in
            it, is still open after this element.
        """
        one_line = first and "\n" not in element.strip()
        self._line = [] if one_line and self.construct == "function" else None
        if first and self.construct != "function":
            # The construct's name is this element's first word, in any case.
            element = self.construct + element.lstrip()[len(self.construct) :]
        self._text = element + "\n"
        self._index = 0
        self.awaits_a_pattern = False
        self.final_sign = ""
        return next(self._reading)

    def _is_a_closed_line(self) -> bool:
        """Tell whether a function's only line ends in a '}' that may close it."""
        words = list(self._line or ())
        while words and words[-1] in _COMMAND_ENDS:
            words.pop()
        line = "".join(words)
        return line.endswith("}") and line.count("{") <= line.count("}")

    def _read_commands(self, closer=""):
        """Read a list of commands.

        Args:
            closer: ')' for the list of a '$( )' or '<( )', which ends there;
                empty for the construct itself, which is read on and on.

        Yields:
            bool: At the end of each element, whether the construct is whole.
        """
        # Lazy import to avoid circular dependency
        from panther.core.command_processor.core.shell_reader import read_delimiter

        openers, closing_word = _CONSTRUCT_WORDS[self.construct]
        opened = False
        depth = 0
        # Each open '(' or 'case', innermost last. A 'case' becomes 'in' once its
        # patterns start.
        nesting = []
        # How long nesting was at the construct's end, and what opened since.
        nested_at_end = None
        opened_since = 0
        awaits_a_command = False
        bodies = []
        in_pattern = in_test = False
        # Whether a 'for', 'select' or 'case' still awaits its 'do' or 'in'
        in_header = False
        # final_sign for the text read so far
        sign = ""
        starts_command = True
        # The word before, if bash read it as a reserved word.
        previous = ""
        while True:
            if self._index >= len(self._text):
                ended = (
                    opened
                    and depth == opened_since == 0
                    and len(nesting) <= nested_at_end
                    and not awaits_a_command
                )
                self.awaits_a_pattern = in_pattern
                self.final_sign = sign
                yield not closer and (ended or depth < 0 or self._is_a_closed_line())
                sign = ""
                continue
            text, index = self._text, self._index
            if text[index] in " \t":
                self._index += 1
                continue
            if text.startswith("\\\n", index):
                self._index += 2
                sign = ""
                continue
            in_expression = in_test and text[index - 1] in "()|"
            if text[index] == "#" and not in_expression:
                self._index = text.index("\n", index)
                sign = ""
                continue
            arithmetic = starts_command or previous == "for"
            if arithmetic and text.startswith("((", index):
                yield from self._read_unit()
                awaits_a_command, sign = False, ""
                starts_command, previous = True, ""
                continue
            operator = _OPERATOR.match(text, index)
            if operator is None or text.startswith(("<(", ">("), index):
                word = yield from self._read_word(
                    may_assign=starts_command and not (in_pattern or in_test)
                )
                awaits_a_command, sign = False, ""
                if self._line is not None and not closer:
                    self._line.append(word)
                if in_test:
                    in_test = word != "]]"
                    starts_command, previous = not in_test, ""
                elif in_pattern and word != "esac":
                    starts_command = False
                elif previous in ("function", "for", "select"):
                    # A name, after which the body may start
                    awaits_a_command = previous == "function"
                    starts_command, previous = True, ""
                elif word == "in" and nesting[-1:] == ["case"]:
                    nesting[-1] = word
                    in_pattern = starts_command = True
                    in_header = False
                elif starts_command:
                    in_pattern = False
                    if word in ("for", "select", "case"):
                        in_header = True
                    elif word in ("do", "{"):
                        in_header = False
                    if word == "case":
                        nesting.append(word)
                    elif word == "esac" and nesting[-1:] == ["in"]:
                        nesting.pop()
                    if word in openers or word == closing_word:
                        opened = True if word in openers else opened
                        depth += 1 if word in openers else -1
                        if depth == 0 and nested_at_end is None:
                            nested_at_end = len(nesting)
                    elif opened and depth == 0:
                        opened_since += word in _OPENING_WORDS
                        opened_since -= opened_since > 0 and word in _CLOSING_WORDS
                    in_test = word == "[["
                    starts_command = (
                        word in _BEFORE_A_COMMAND
                        or previous == "coproc"
                        or (previous, word) == ("time", "-p")
                    )
                    previous = word
                continue
            token = operator.group()
            self._index = operator.end()
            if token != "\n":
                sign = ""
                if token == "&":
                    follows_no_command = (
                        in_pattern
                        or in_header
                        or awaits_a_command
                        or (starts_command and previous in _AWAITING_WORDS)
                    )
                    sign = "stray" if follows_no_command else "background"
                is_header = token[0] == "(" and token[-1] == ")"
                awaits_a_command = is_header or token in ("|", "|&", "||", "&&")
            if self._line is not None and not closer:
                self._line.append(token)
            if token == "\n":
                starts_command = True
                yield from self._skip_bodies(bodies)
                bodies = []
            elif in_pattern:
                in_pattern = token != ")"
                awaits_a_command = starts_command = not in_pattern
            elif token in ("<<", "<<-"):
                delimiter, self._index, _ = read_delimiter(text, self._index)
                bodies.append((delimiter, token == "<<-"))
                starts_command = False
            elif token[0] in "<>":
                starts_command = False
            else:
                starts_command = True
                if token == "(":
                    nesting.append(token)
                elif token == ")" and nesting[-1:] == ["("]:
                    nesting.pop()
                elif token == closer:
                    return
                elif token in _ARM_ENDS:
                    in_pattern = nesting[-1:] == ["in"]

    def _skip_bodies(self, bodies):
        """Go past the bodies of the here-documents opened on the line just read.

        Args:
            bodies: Each body's delimiter and whether leading tabs are removed.

        Yields:
            bool: False, at the end of each element inside a body.
        """
        for delimiter, strip_tabs in bodies:
            line = None
            while line != delimiter:
                while self._index >= len(self._text):
                    yield False
                line_end = self._text.index("\n", self._index)
                line = self._text[self._index : line_end]
                line = line.lstrip("\t") if strip_tabs else line
                self._index = line_end + 1

    def _read_word(self, may_assign=False):
        r"""Read a word, each quote or expansion in it as one unit.

        Args:
            may_assign: Whether bash reads 'name[' as the start of an assignment
                here, with all up to the ']' as its subscript.

        Yields:
            bool: False, at the end of each element inside the word.

        Returns:
            str: The word, with a '"' for each unit. An escaped newline is
            dropped, as bash drops it.
        """
        word = ""
        name = _SUBSCRIPT.match(self._text, self._index) if may_assign else None
        if name is not None:
            word = name.group()
            self._index = name.end()
            yield from self._read_span("[")
        while True:
            while self._index >= len(self._text):
                yield False
            text, index = self._text, self._index
            plain = _PLAIN.match(text, index)
            if plain is not None:
                word += plain.group()
                self._index = plain.end()
                continue
            if text.startswith("\\\n", index):
                self._index += 2
                continue
            if text[index] == "(" and word[-1:] in tuple("=@?*+!"):
                # An array, or an extended pattern such as '@(a|b)'
                self._index += 1
                yield from self._read_span("=(" if word[-1] == "=" else "(")
            elif text.startswith(("<(", ">("), index):
                self._index += 2
                yield from self._read_commands(")")
            elif text[index] in " \t\n;&|()<>":
                return word
            else:
                yield from self._read_unit()
            word += '"'

    def _read_unit(self, in_quotes=False):
        """Read an escape, a quote, an expansion or a pair of parentheses.

        Args:
            in_quotes: Whether it stands in double quotes, where "$'" is text.

        Yields:
            bool: False, at the end of each element inside the unit.
        """
        text, index = self._text, self._index
        char = text[index]
        self._index += 1
        if char == "\\":
            self._index += 1
        elif char != "$":
            yield from self._read_span(char)
        elif text.startswith("$((", index):
            self._index += 1
            yield from self._read_span("(")
        elif text.startswith("$(", index):
            self._index += 1
            yield from self._read_commands(")")
        elif text.startswith(("${", "$["), index) or (
            text.startswith("$'", index) and not in_quotes
        ):
            self._index += 1
            yield from self._read_span(text[index : index + 2])

    def _read_span(self, opener):
        """Go past the end of what was just opened, unit by unit.

        Args:
            opener: The text that opened it, a key of _SPANS.

        Yields:
            bool: False, at the end of each element inside it.
        """
        end, stops = _SPANS[opener]
        while True:
            stop = stops.search(self._text, self._index)
            if stop is None:
                self._index = len(self._text)
                yield False
                continue
            self._index = stop.start()
            if stop.group() == end:
                self._index += 1
                return
            if stop.group() == "#":
                self._index = self._text.index("\n", self._index)
            else:
                yield from self._read_unit(in_quotes=opener == '"')


# The word '{', not a longer word such as '{a,b}'.
_OPENING_BRACE = re.compile(r"\{(?![^\s;&|()<>])")


def _opens_function_construct(command, following):
    """Tell whether a command opens a function construct for the combiner.

    A header with no '{' on its line opens one only when the first line after
    it that is neither blank nor a comment (a line whose first non-blank
    character is '#') starts with the word '{', not with a longer word such as
    '{a,b}'. Like bash, the look-ahead skips such lines, first in the rest of
    the command, then in the following elements. Otherwise the element is left
    on its own, so that it does not join the commands after it: bash reads a
    lone 'NAME()' or 'function NAME' as an incomplete definition and waits for
    its body, so it is not a command.

    Args:
        command: The command text.
        following: The commands of the elements after this one, in order;
            empty for the last element.

    Returns:
        bool: True when the command starts a function construct.
    """
    header = _function_header(command)
    if header is None:
        return False
    if "{" in header.group(0):
        return True
    rest = command.strip().split("\n", 1)[1:]
    for text in itertools.chain(rest, following):
        for line in text.split("\n"):
            line = line.strip()
            if line and not line.startswith("#"):
                return _OPENING_BRACE.match(line) is not None
    return False


def _is_critical(template) -> bool:
    """Return the critical flag of the command a combined construct copies.

    ShellCommand.is_critical is a method, so its value is called for; any other
    template's attribute is read as a flag.

    Args:
        template: The first ShellCommand-like object of the construct.

    Returns:
        bool: Whether the combined command is critical.
    """
    is_critical = getattr(template, "is_critical", False)
    if callable(is_critical):
        is_critical = is_critical()
    return bool(is_critical)


def combine_shell_constructs(
    command_list: List[Union[str, "ShellCommand"]],
) -> List[Union[str, "ShellCommand"]]:
    r"""Combine consecutive list elements that form a single shell construct.

    This function detects shell constructs like loops, functions, and conditional blocks
    that are split across multiple list elements and combines them into a single
    multiline command string. This is necessary because shell constructs that span
    multiple lines need to be treated as a single command unit rather than individual
    commands.

    Supported shell constructs:
    - while/done loops
    - for/done loops
    - if/fi conditionals
    - case/esac statements
    - function definitions, opened only by a header on a command's first line
      (see starts_function_definition) and closed by the '}' that balances its
      '{'; a bare 'NAME()' or 'function NAME' opens one only when the first
      line after it that is neither blank nor a comment starts with the word '{'

    Example:
        Input: ['for i in 1 2 3; do', 'echo $i', 'done']
        Output: ['for i in 1 2 3; do\necho $i\ndone']

    Args:
        command_list: List of command strings or ShellCommand objects to process

    Returns:
        A new list with combined shell constructs as multiline strings or ShellCommand objects.
        Returns an empty list if the input is empty or invalid.
    """
    # Lazy import to avoid circular dependency
    from panther.core.command_processor.models.shell_command import ShellCommand

    logger = logging.getLogger(__name__)

    # Input validation
    if not command_list:
        logger.debug("Empty command list provided to combine_shell_constructs")
        return []

    if not isinstance(command_list, list):
        logger.warning(
            "Invalid command_list type provided to combine_shell_constructs: %s",
            type(command_list),
        )
        return []

    # Filter out empty entries and process both string and ShellCommand objects
    filtered_commands = []
    original_objects = []  # Keep track of original objects

    for cmd in command_list:
        if not cmd:
            continue

        if isinstance(cmd, str):
            if cmd.strip():
                filtered_commands.append(cmd)
                original_objects.append(None)  # No original object for strings
        else:
            # Handle objects that have a command attribute (like ShellCommand)
            if hasattr(cmd, "command") and cmd.command and cmd.command.strip():
                filtered_commands.append(cmd.command)
                original_objects.append(cmd)  # Store the original object

    if not filtered_commands:
        logger.debug("No valid commands found in command_list after filtering")
        return []

    # Use filtered commands for processing
    logger.debug(
        "Processing %d commands in shell construct combination", len(filtered_commands)
    )
    debug = logger.isEnabledFor(logging.DEBUG)

    # Track shell constructs we're looking for. Each pattern takes the command
    # and the commands of the elements after it (empty for the last element).
    construct_patterns = {
        "while": {
            "start": ["while"],
            "patterns": [
                # while condition; do
                lambda s, _following: s.strip()
                .lower()
                .startswith("while "),
            ],
        },
        "for": {
            "start": ["for"],
            "patterns": [
                # for var in list; do
                lambda s, _following: s.strip()
                .lower()
                .startswith("for "),
            ],
        },
        "if": {
            "start": ["if"],
            "patterns": [
                # if condition; then
                lambda s, _following: s.strip()
                .lower()
                .startswith("if "),
            ],
        },
        "case": {
            "start": ["case"],
            "patterns": [
                # case var in
                lambda s, _following: s.strip()
                .lower()
                .startswith("case "),
            ],
        },
        "function": {
            # A function is recognised from its header on the command's first
            # line only, never from a keyword elsewhere in the command.
            "start": [],
            "patterns": [_opens_function_construct],
        },
    }

    result = []
    construct_buffer = []
    construct_buffer_originals = []  # Track original objects for buffered commands
    # The reader of the open construct, None outside one. A construct opened
    # inside it belongs to it, so only this one decides where to cut.
    reader = None

    for i, cmd in enumerate(filtered_commands):
        # Skip empty commands (should not happen after filtering)
        if not cmd or not cmd.strip():
            continue

        cmd_lower = cmd.lower().strip()
        first_word = cmd_lower.split()[0] if cmd_lower.split() else ""
        following = filtered_commands[i + 1 :]

        # Check if this line starts a new construct, which it cannot inside one
        starts_construct = False
        candidates = construct_patterns.items() if reader is None else ()
        for construct, patterns in candidates:
            # First check for explicit patterns if defined
            if "patterns" in patterns:
                for pattern_func in patterns["patterns"]:
                    if pattern_func(cmd, following):
                        starts_construct = True
                        reader = _ConstructReader(construct)
                        if debug:
                            logger.debug(
                                "Starting %s construct (pattern match): %s",
                                construct,
                                masked_command_text(cmd.strip())[:40],
                            )
                        break
                if starts_construct:
                    break

            # Then check for a start keyword as the command's first word
            if not starts_construct and first_word in patterns["start"]:
                starts_construct = True
                reader = _ConstructReader(construct)
                if debug:
                    logger.debug(
                        "Starting %s construct (first word match): %s",
                        construct,
                        masked_command_text(cmd.strip())[:40],
                    )
                break

        # Check if this line ends the open construct
        ends_construct = False
        if reader is not None:
            # A ShellCommand's text has lost a ';' or a '&' of a case arm's end,
            # which its raw text still holds, unless the text was changed since.
            # Outside a case bash refuses such an end, so there the element stays
            # without it.
            raw = (getattr(original_objects[i], "raw_command", None) or "").strip()
            lost_its_end = (
                raw.endswith(_ARM_ENDS) and normalize_command_ending(raw) == cmd
            )
            whole = raw if lost_its_end else cmd
            ends_construct = reader.reaches_the_end(whole, first=starts_construct)
            if reader.awaits_a_pattern:
                cmd = whole
            if reader.final_sign == "stray":
                # Only here is a '&' known to follow a case's 'in' or pattern
                cmd = cmd.rstrip()[:-1].rstrip()
        if ends_construct:
            if debug:
                logger.debug(
                    "Ending %s construct: %s",
                    reader.construct,
                    masked_command_text(cmd.strip())[:40],
                )
            reader = None

        # Buffer the current command and its original object
        construct_buffer.append(cmd)
        construct_buffer_originals.append(original_objects[i])

        # If we've ended the open construct or encountered a standalone command
        if reader is None:
            # If we have only one command in buffer and it's not part of a construct, add it as is
            if (
                len(construct_buffer) == 1
                and not starts_construct
                and not ends_construct
            ):
                # If the original command was a ShellCommand, return the original object
                original_obj = construct_buffer_originals[0]
                if original_obj is not None:
                    result.append(original_obj)
                else:
                    result.append(construct_buffer[0])
            else:
                # Join the buffered commands into a single multiline command
                multiline_cmd = "\n".join(construct_buffer)

                # Check if any of the original commands were ShellCommand objects
                has_shell_command = any(
                    obj is not None for obj in construct_buffer_originals
                )

                if has_shell_command:
                    # Find the first ShellCommand object to use as a template
                    shell_cmd_template = None
                    for obj in construct_buffer_originals:
                        if obj is not None:
                            shell_cmd_template = obj
                            break

                    if shell_cmd_template and hasattr(shell_cmd_template, "command"):
                        # Create a new ShellCommand object based on the template
                        # Check if this is a function definition and adjust the description accordingly
                        description = getattr(
                            shell_cmd_template,
                            "description",
                            "Combined shell construct",
                        )
                        header = (
                            _function_header(multiline_cmd)
                            if "\n" in multiline_cmd
                            else None
                        )
                        if header is not None:
                            # Extract function name for better description
                            fn_name = _function_name(header)

                            # Use plain function name without special characters in description
                            description = f"Function: {fn_name}"
                            logger.debug(
                                f"Setting safer function description for combined construct: {fn_name}"
                            )

                        new_shell_cmd = ShellCommand(
                            command=multiline_cmd,
                            description=description,
                            is_critical=_is_critical(shell_cmd_template),
                            is_multiline=True,
                            is_function_definition=getattr(
                                shell_cmd_template, "is_function_definition", False
                            ),
                            is_function_call=getattr(
                                shell_cmd_template, "is_function_call", False
                            ),
                        )
                        result.append(new_shell_cmd)
                    else:
                        result.append(multiline_cmd)
                else:
                    result.append(multiline_cmd)

                # Identify the type of construct for better logging
                construct_type = "unknown"
                if construct_buffer and construct_buffer[0]:
                    first_line = construct_buffer[0].strip().lower()
                    if starts_function_definition(construct_buffer[0]):
                        construct_type = "function definition"
                    elif first_line.startswith("if "):
                        construct_type = "if block"
                    elif first_line.startswith("for "):
                        construct_type = "for loop"
                    elif first_line.startswith("while "):
                        construct_type = "while loop"
                    elif first_line.startswith("case "):
                        construct_type = "case statement"

                if debug:
                    first = masked_command_text(multiline_cmd.split("\n")[0].strip())
                    logger.debug(
                        "Combined %s into multiline command: %s",
                        construct_type,
                        first[:40] + "...",
                    )
            construct_buffer = []
            construct_buffer_originals = []

    # Handle any remaining commands in the buffer
    if construct_buffer:
        # If the construct is incomplete (its reader is still open), log a warning
        if reader is not None:
            logger.warning(
                "Incomplete shell construct detected: %s. Commands: %s",
                [reader.construct],
                [
                    (
                        masked_command_text(cmd.strip())[:40] + "..."
                        if len(cmd) > 40
                        else masked_command_text(cmd)
                    )
                    for cmd in construct_buffer
                ],
            )

        # Still combine the remaining commands to avoid losing them
        multiline_cmd = "\n".join(construct_buffer)

        # Check if any of the original commands were ShellCommand objects
        has_shell_command = any(obj is not None for obj in construct_buffer_originals)

        if has_shell_command:
            # Find the first ShellCommand object to use as a template
            shell_cmd_template = None
            for obj in construct_buffer_originals:
                if obj is not None:
                    shell_cmd_template = obj
                    break

            if shell_cmd_template and hasattr(shell_cmd_template, "command"):
                # Create a new ShellCommand object from the template
                new_shell_cmd = ShellCommand(
                    command=multiline_cmd,
                    description=getattr(
                        shell_cmd_template, "description", "Combined shell construct"
                    ),
                    is_critical=_is_critical(shell_cmd_template),
                    is_multiline=True,
                    is_function_definition=getattr(
                        shell_cmd_template, "is_function_definition", False
                    ),
                    is_function_call=getattr(
                        shell_cmd_template, "is_function_call", False
                    ),
                )
                result.append(new_shell_cmd)
            else:
                result.append(multiline_cmd)
        else:
            result.append(multiline_cmd)

        if debug:
            first = masked_command_text(multiline_cmd.split("\n")[0].strip())
            logger.debug(
                "Combined remaining commands into multiline command: %s",
                first[:40] + "...",
            )

    # Final validation - make sure we don't return empty result
    if not result:
        logger.warning(
            "Shell construct combination resulted in empty list. Original commands: %s",
            [
                (
                    masked_command_text(cmd)[:40] + "..."
                    if len(str(cmd)) > 40
                    else masked_command_text(cmd)
                )
                for cmd in command_list[:5]
            ],
        )

        # If we have original ShellCommand objects, return those
        if any(obj is not None for obj in original_objects):
            return [
                obj if obj is not None else cmd
                for cmd, obj in zip(filtered_commands, original_objects)
            ]

        # Otherwise return filtered string commands
        return filtered_commands

    return result
