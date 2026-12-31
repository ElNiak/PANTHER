"""Find the compiler's error in what a failed ``panther ivy compile`` printed.

ivyc translates a model to C++, prints the command line of the C++ compiler and runs
it. After an error the compiler goes on, so warnings may follow the error, and the end
of the output need not show it. An error that Ivy's parser finds in the model has a
form that the diagnostics do not know.
"""

import re
from typing import Dict, List, Optional, Union

#: The command line of the C++ compiler, which ivyc prints, and a shell too when it
#: cannot read it. It holds the value of each environment variable named PANTHER_*,
#: in quotes that may span lines. ivyc puts a backslash before each quote of a value,
#: so a quote behind a backslash is taken as part of the value. One that ends in a
#: backslash of its own hides where the next value starts.
CXX_COMMAND_LINE = re.compile(
    r'^.*\bg\+\+ -(?:[^"\n]|"(?:[^"]|(?<=\\)")*")*.*\n?', re.MULTILINE
)

#: One of those variables in that command line, with its value.
_VARIABLE = re.compile(r'-D(PANTHER_[^=\s]*)="((?:[^"]|(?<=\\)")*)"')

#: The characters before which a backslash in quotes means nothing to the shell.
_ESCAPED = re.compile(r'\\([\\"$`])')

#: What a compiler writes to colour its text and to link an option to its page.
_TERMINAL_CODES = re.compile(
    r"\x1b(?:\[[0-9;:]*[A-Za-z]|\][^\x07\x1b]*(?:\x07|\x1b\\))"
)

#: A message with its place: ``<file>:<line>:<column>: error: ...``. The file is all
#: that stands before the first place in the line. So a warning that quotes an error is
#: a warning, and a path may hold spaces, colons and the word "error". GNU's assembler
#: writes "Error" with a capital.
_PLACED = re.compile(
    r"(?=\S)(?P<file>(?:(?!:\d+(?::\d+)?: |\bg\+\+ -).)+)"
    r":(?P<line>\d{1,9})(?::(?P<column>\d{1,9}))?: "
    r"(?P<kind>(?i:(?:fatal |internal compiler )?error|sorry, unimplemented"
    r"|warning|note)): (?P<message>.*)"
)

#: The form of Ivy's parser, for example for a name that is defined twice.
_IN_A_MODEL = re.compile(
    r"(?=\S)(?P<file>(?:(?!:\d+(?::\d+)?: ).)+?\.ivy)\((?P<line>\d{1,9})\): "
    r"error: (?P<message>.*)"
)

#: gcc's form for an error in the text of a macro that its command line defines. The
#: place where the source uses the macro is in the note after it. clang gives that
#: place itself.
_IN_COMMAND_LINE = re.compile(
    r"<command[- ]line>(?::\d+){0,2}: (?:fatal )?error: (?P<message>.*)"
)

#: What a note says when a macro of such a variable is the source of the text above it.
_VARIABLE_USED = re.compile(r"\bmacro ['‘](PANTHER_\w*)['’]")

#: A line of source that a compiler quotes behind a margin: ``   12 | int a;``. gcc puts
#: no blank before a number of five digits.
_BEHIND_A_MARGIN = re.compile(r"\s*\d+\s+\|")

#: The line below a quoted line of source without a margin, which marks a place in it.
_MARKS = re.compile(r"\s*[~^][~^\s]*")

#: A text in quotes: a compiler quotes the source this way. Without a second quote it
#: goes on to the end, which also keeps the search fast.
_QUOTED = re.compile(r"(?<!\w)(?:'.*?(?:'(?!\w)|$)|\".*?(?:\"(?!\w)|$))|‘.*?(?:’|$)")

#: Such a text that holds a word and not yet the name of a variable for its value.
_WITHOUT_NAME = re.compile(r"(?!.*\$\{?PANTHER_)(?=.*\w).*")

#: The linker's messages that say what is missing or defined twice. A line of Ivy's
#: form for a diagnostic is none of them.
_LINKER_CAUSE = re.compile(
    r"(?=\S)(?!.*(?:\b(?:warning|note): |\.ivy: line \d+: ))(?:"
    r".*\b(?:undefined reference to|multiple definition of) .*"
    r"|(?:Undefined symbols for architecture|duplicate symbol) .*"
    r"|(?:\S*/)?(?:[\w.]+-)*ld(?:\.\w+)?: "
    r".*(?:\bcannot find |\bnot found\b|\bundefined symbol\b).*)"
)

#: The form of such a message when the linker knows the line of source.
_LINKER_PLACED = re.compile(
    r"(?:\S*ld: )?(?:\S+\.o:)?(?P<file>[^:]+):(?P<line>\d{1,9}): "
    r"(?P<message>(?:undefined reference to|multiple definition of) .*)"
)

#: Any other line of the linker that is no warning. The last one before the compiler
#: says that the linker failed gives the reason.
_LINKER_LINE = re.compile(r"(?:\S*/)?(?:[\w.]+-)*ld(?:\.\w+)?: (?!warning: |note: ).*")

#: An error of the compiler, the assembler or the linker as a program: an option or
#: a file it cannot take, a lack of memory, or that the linker failed.
_PROGRAM_ERROR = re.compile(
    r"(?:\S*/)?(?:[\w.]+-)*"
    r"(?:[gc]\+\+|gcc|clang(?:\+\+)?|cc1plus|collect2|lto1|lto-wrapper|as|ld(?:\.\w+)?)"
    r"(?:-[\d.]+)?: (?:fatal |internal compiler )?error: .*"
)

#: A value that says nothing, and that a message often holds for another reason: one
#: of at most two characters or without a letter or digit, "true" and "false".
_COMMON_VALUE = re.compile(r".{0,2}|\W*|true|false", re.IGNORECASE)

#: At most this many characters of an error's text are kept, from its start.
_MESSAGE_CHARACTERS = 1000


def _without_command_lines(text: str) -> str:
    """Return the text without the command lines of the C++ compiler.

    Args:
        text: What a command wrote on one stream, without terminal codes.

    Returns:
        The text. An error whose own message advises such a command stays.
    """
    return CXX_COMMAND_LINE.sub(
        lambda found: found[0] if _PLACED.match(found[0]) else "", text
    )


def _variables(text: str) -> Dict[str, str]:
    """Return the values of PANTHER_* variables that the text may repeat.

    Args:
        text: Both streams of the command, with the compiler's command line.

    Returns:
        The variable's name for each value, as the compiler gets it, with one blank for
        each run of white space. A value of more than one line is there once for each
        line, because a message is one line. The quotes around a value are left out: a
        message shows a string without them. "true", "false", values of one or two
        characters and values without a letter or digit are not there.
    """
    names = {}
    for command_line in CXX_COMMAND_LINE.finditer(text):
        for name, value in _VARIABLE.findall(command_line[0]):
            for line in _ESCAPED.sub(r"\1", value).splitlines():
                shown = " ".join(line.strip("\"' \t").split())
                if not _COMMON_VALUE.fullmatch(shown):
                    names.setdefault(shown, name)
    return names


def _without_values(text: str, names: Dict[str, str]) -> str:
    """Return the text with ``$NAME`` for each value of a PANTHER_* variable.

    Args:
        text: A path or a message.
        names: The name for each value.

    Returns:
        The text. A value inside a longer word stays: it is not the variable's. The
        name is in braces where a letter or digit follows it.
    """
    if not names:
        return text
    # The preprocessor makes one blank of a run of white space in a string
    values = "|".join(
        r"\s+".join(map(re.escape, value.split()))
        for value in sorted(names, key=len)[::-1]
    )
    return re.sub(
        rf"(?:(?<!\w)|(?=\W))(?:{values})(?:(?!\w)|(?<=\W))(?=(\w)?)",
        lambda found: ("${%s}" if found[1] else "$%s")
        % names[" ".join(found[0].split())],
        text,
    )


def _error(
    lines: List[str], number: int, found: re.Match, names: Dict[str, str]
) -> Dict[str, Union[str, int, None]]:
    """Return what the JSON output says of the error in one line.

    Args:
        lines: The lines of the output.
        number: Which of them holds the error.
        found: The match of that line, which has a ``message`` and may have a place.
        names: The name for each value of a PANTHER_* variable.

    Returns:
        ``file``, ``line``, ``column`` and ``message``. A place that the compiler
        does not give is None.
    """
    place = found.groupdict()
    variable = None
    for line in lines[number + 1 :]:
        note = _PLACED.match(line)
        if _IN_COMMAND_LINE.match(line) or (note and note["kind"].lower() != "note"):
            break
        if used := _VARIABLE_USED.search(line):
            variable = variable or used[1]
            if note and "file" not in place and note["file"][0] != "<":
                place = note.groupdict()
    message = _without_values(found["message"], names)
    if variable:
        # The compiler quotes parts of the value, which are not known as values
        message = _QUOTED.sub(
            lambda quoted: (
                f"'${variable}'" if _WITHOUT_NAME.fullmatch(quoted[0]) else quoted[0]
            ),
            message,
        )
    file, line_number, column = (place.get(key) for key in ("file", "line", "column"))
    return {
        "file": file and _without_values(file, names),
        "line": line_number and int(line_number),
        "column": column and int(column),
        "message": message[:_MESSAGE_CHARACTERS],
    }


def first_compiler_error(
    stdout: str, stderr: str
) -> Optional[Dict[str, Union[str, int, None]]]:
    """Return the first error that a failed compile printed and no diagnostic shows.

    It is one of the C++ step, or one of Ivy's parser in the form ``<file>(<line>):``.
    Ivy's other form, ``<file>: line <line>:``, is a diagnostic and is not looked for.

    An error with a place in a file comes first, then what the linker lacks, then an
    error of the compiler or the linker as a program. In each, standard error comes
    before standard output.

    Not each value of a PANTHER_* variable is known or found. These stay in the text,
    for example: "true", "false", a value of one or two characters or without a letter
    or digit; a part inside a longer word, outside quotes or in the same quotes as a
    ``$NAME``; a value that ends in a backslash and the one after it; and a value that
    the compiler writes in another way, as with a backslash before a quote.

    Args:
        stdout: What the command wrote on standard output.
        stderr: What it wrote on standard error.

    Returns:
        ``file``, ``line``, ``column`` and ``message``, or None when there is no such
        error. The first three are None for an error that has no place, such as the
        linker's as a rule. An error in a macro is where the compiler says that it is.
        In a C++ error, ``$NAME`` stands for the value of a PANTHER_* variable where
        the value stands whole. For an error of Ivy's parser no value is known.
    """
    streams = [_TERMINAL_CODES.sub("", stream) for stream in (stderr, stdout)]
    names = _variables("\n".join(streams))
    lines = [
        line.rstrip("\r")
        for stream in streams
        for line in _without_command_lines(stream).split("\n")
        if not _BEHIND_A_MARGIN.match(line)
    ]
    for number, line in enumerate(lines):
        found = (
            _IN_COMMAND_LINE.match(line)
            or _PLACED.match(line)
            or _IN_A_MODEL.match(line)
        )
        if found and found.groupdict().get("kind", "").lower() in ("warning", "note"):
            continue
        # A line of source that the compiler quotes has the marks right below it
        if found and not _MARKS.fullmatch("".join(lines[number + 1 : number + 2])):
            return _error(lines, number, found, names)
    for pattern in (_LINKER_CAUSE, _PROGRAM_ERROR):
        for number, line in enumerate(lines):
            if pattern.fullmatch(line):
                before = lines[number - 1] if number else ""
                if pattern is _PROGRAM_ERROR and _LINKER_LINE.fullmatch(before):
                    line = before
                elif line.endswith(":"):
                    # Apple's linker names the symbol in the next line
                    line = " ".join([line, *map(str.strip, lines[number + 1 :][:1])])
                found = _LINKER_PLACED.fullmatch(line)
                found = found or re.match("(?P<message>.*)", line)
                return _error([line], 0, found, names)
    return None
