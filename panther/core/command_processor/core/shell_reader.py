r"""Read a shell command's text the way bash reads it, without running it.

``read_shell`` tells which quote or redirection operator a command leaves open,
and which commands, with their words, redirections and here-documents, a shell
would run. ``CommandValidator`` refuses a command from the first, and
``dangerous_commands`` judges the second.

The reader follows quotes, ``$'...'``, ``${ }``, ``$( )``, ``$(( ))``,
backquotes, process substitutions, arrays, comments, here-documents, ``[[ ]]``,
``(( ))`` and the patterns of a ``case``, each also inside another. It refuses
nothing else that bash refuses: a missing ``fi`` or ``)`` only makes the
reading ``uncertain``.
"""

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

# The characters after which an unquoted '#' starts a comment, because a new
# word starts there.
_WORD_BREAKS = frozenset(" \t\n;&|()<>")
# Blanks and escaped newlines, which bash drops between words.
_BLANKS = re.compile(r"(?:[ \t]|\\\n)+")
# A run of a word's plain characters.
_PLAIN = re.compile(r"[^ \t\n;&|()<>'\"\\`$]+")
# The next character to act on inside double quotes and in a here-document.
_IN_QUOTES = re.compile(r'["\\$`]')
_IN_BODY = re.compile(r"[\\$`]")
# The next character to act on inside '${ }', and inside parentheses or '$[ ]'.
_IN_BRACES = re.compile(r"""[}'"\\$`]""")
_IN_SPAN = re.compile(r"""[][()'"\\$`]""")
# A parameter's name in '${ }', up to its operator.
_PARAMETER = re.compile(r"[!#]?(?:\w+|[@*#?$!-])?(?:\[[^]]*\])?")
_VARIABLE = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")
_SPECIAL_PARAMETER = re.compile(r"\$[0-9@*#?$!-]")
# The start of a process substitution. bash drops an escaped newline here and
# inside an operator too.
_PROCESS = re.compile(r"[<>](?:\\\n)*\(")
# The operators of a redirection, unless a '<' or '>' starts a word.
_REDIRECTION = re.compile(
    "|".join(
        r"(?:\\\n)*".join(re.escape(char) for char in operator)
        for operator in ("&>>", "&>", "<<<", "<<-", "<<", "<>", "<&", ">>", ">|", ">&")
    )
    + r"|(?!"
    + _PROCESS.pattern
    + r")[<>]"
)
_CONTROL = re.compile(r";;&|;;|;&|&&|\|\||\|&|[;&|]")
_FUNCTION_PARENS = re.compile(r"\([ \t]*\)")
# What may stand before an array's '('.
_ARRAY_NAME = re.compile(r"[A-Za-z_]\w*(?:\[[^]]*\])?\+?=")
_FILE_DESCRIPTOR = re.compile(r"[0-9]+|\{[A-Za-z_]\w*\}")
# The words after which bash still reads a reserved word, and those that end a
# compound command.
_BEFORE_A_COMMAND = frozenset(
    ("if", "then", "elif", "else", "while", "until", "do", "{", "!", "time", "coproc")
)
_AFTER_A_COMPOUND = frozenset(("fi", "done", "}"))
_TIME_OPTION = re.compile(r"-p(?=\s)")
_ANSI_ESCAPE = re.compile(
    r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})"
    r"|([0-7]{1,3})|c(.)|(.))",
    re.DOTALL,
)
_ANSI_LETTERS = dict(zip("abeEfnrtv", "\a\b\x1b\x1b\f\n\r\t\v"))
# Deeper nesting than any script holds; the reading is given up there.
_MAX_DEPTH = 40

# In a word's pattern: what stands for an expansion, whose value is not known,
# and for each quoted character that would be special without its quotes.
UNKNOWN = "\uf8ff"
_HELD = {ord(char): chr(0xE000 + ord(char)) for char in "*?[]{},"}
_RELEASED = {ord(held): chr(char) for char, held in _HELD.items()}


@dataclass
class Word:
    """One word of a command.

    Attributes:
        text: The word without its quotes; an expansion stands as written.
        pattern: The same with UNKNOWN for each expansion and with the quoted
            glob and brace characters replaced, so that they match no other.
        source: The word as written.
        items: The words of the array that the word assigns.
    """

    text: str
    pattern: str
    source: str
    items: Tuple["Word", ...] = ()

    @property
    def plain(self) -> str:
        """The text without its expansions."""
        if self.pattern.isascii():
            return self.pattern
        return self.pattern.replace(UNKNOWN, "").translate(_RELEASED)


@dataclass
class Redirection:
    """One redirection of a command.

    Attributes:
        operator: The operator, such as '>>'.
        target: The word after it.
        gap: The text between the two.
    """

    operator: str
    target: Word
    gap: str


@dataclass
class Command:
    """One simple command, or the redirections of a compound one.

    Attributes:
        words: The command's words, assignments before it included.
        redirections: Its redirections, here-documents left out.
        bodies: The texts of its here-documents and here-strings.
        piped: Whether a '|' gives it its input.
        compound: Whether it is a group, a loop or the like, which has no words.
        scope: The '( )' and '$( )' it stands in, outermost first.
    """

    words: List[Word] = field(default_factory=list)
    redirections: List[Redirection] = field(default_factory=list)
    bodies: List[str] = field(default_factory=list)
    piped: bool = False
    compound: bool = False
    scope: Tuple[int, ...] = ()


@dataclass
class ShellReading:
    """What the reader found in a command.

    Attributes:
        open_quote: "'" or '"' when the command ends inside that quote, else
            None; the reading stops there.
        missing_word: The redirection operator that no word follows, as bash
            refuses it, else None; the reading stops there.
        variables: Each '$NAME' outside quotes, comments and here-documents.
        here_documents: The index of each '<<' or '<<-' operator that stands
            in the text itself, not in a backquote or a here-document.
        commands: The commands a shell would run, inner ones first.
        functions: The names of the functions the command defines.
        uncertain: Whether the reader met something it cannot follow, such as
            a parenthesis left open, so that ``commands`` may lack one.
    """

    open_quote: Optional[str] = None
    missing_word: Optional[str] = None
    variables: List[str] = field(default_factory=list)
    here_documents: List[int] = field(default_factory=list)
    commands: List[Command] = field(default_factory=list)
    functions: Set[str] = field(default_factory=set)
    uncertain: bool = False


@dataclass
class _HereDocument:
    """A here-document whose body has not been read yet."""

    delimiter: str
    strips_tabs: bool
    is_quoted: bool
    command: Command


class _Unfinished(Exception):
    """The text leaves a quote or a redirection operator open."""

    def __init__(self, open_quote=None, missing_word=None):
        """Keep what was left open."""
        super().__init__(open_quote or missing_word)
        self.open_quote = open_quote
        self.missing_word = missing_word


class TooMuch(Exception):
    """The text nests deeper, or takes more work, than is followed."""


class Budget:
    """The work left for a command, shared by the readings of all its texts."""

    def __init__(self, command: str):
        """Allow for the command and for the texts that are nested in it."""
        self._left = 100_000 + 4 * len(command)

    def spend(self, work: int) -> None:
        """Take work, in characters read, from what is left.

        Args:
            work: The characters.

        Raises:
            TooMuch: Nothing is left.
        """
        self._left -= work
        if self._left < 0:
            raise TooMuch


def read_shell(command: str, budget: Optional[Budget] = None) -> ShellReading:
    """Read a command's quotes, redirections and commands as bash reads them.

    ``shell_utils`` has a second, older reader, which finds where a construct
    ends that several commands of a plugin form together.

    Args:
        command: The command text.
        budget: What is left for the command that holds the text, None for a
            command of its own.

    Returns:
        ShellReading: What was found, up to the first quote or operator left
        open, if there is one.
    """
    return _ShellReader(command, budget or Budget(command)).read()


def read_delimiter(command: str, start: int) -> Tuple[str, int, Optional[str]]:
    """Read a here-document's delimiter word, removing its quotes.

    Args:
        command: The command text.
        start: The index after the '<<' or '<<-' operator.

    Returns:
        The delimiter (empty when no word follows), the index after it, and
        the quote character left open inside the word, or None.
    """
    end = len(command)
    index = start
    while index < end and command[index] in " \t":
        index += 1
    word = []
    while index < end:
        char = command[index]
        if char in "'\"":
            close = command.find(char, index + 1)
            if close < 0:
                return "".join(word), end, char
            word.append(command[index + 1 : close])
            index = close + 1
        elif char == "\\" and index + 1 < end:
            word.append(command[index + 1])
            index += 2
        elif char in _WORD_BREAKS:
            break
        else:
            word.append(char)
            index += 1
    return "".join(word), index, None


def _ansi_text(quoted: str) -> str:
    """Return the text that the inside of a "$'...'" stands for."""

    def replace(match):
        for group, base in ((1, 16), (2, 16), (3, 16), (4, 8)):
            if match.group(group):
                code = int(match.group(group), base)
                return chr(code) if code < 0x110000 else ""
        if match.group(5):
            return chr(ord(match.group(5)) & 0x1F)
        letter = match.group(6)
        if letter in _ANSI_LETTERS:
            return _ANSI_LETTERS[letter]
        return letter if letter in "\\'\"?" else "\\" + letter

    return _ANSI_ESCAPE.sub(replace, quoted)


class _ShellReader:
    """Read one text; a backquote's and a here-document's get a reader each."""

    def __init__(self, text: str, budget: Budget, depth: int = 0):
        """Start before the text.

        Args:
            text: The text to read.
            budget: The work left for the whole command.
            depth: How deep the text is nested in others.
        """
        budget.spend(len(text))
        self._budget = budget
        self._text = text
        self._end = len(text)
        self._index = 0
        self._is_nested = depth > 0
        self._depth = depth
        # How many double quotes the reader stands in.
        self._quotes = 0
        self._scope: Tuple[int, ...] = ()
        self._scopes = 0
        self._pending: List[_HereDocument] = []
        # For each '((' tried so far: whether it is arithmetic.
        self._arithmetic: Dict[int, bool] = {}
        # No shell is given a NUL as it stands here
        self._reading = ShellReading(uncertain="\0" in text)

    def read(self) -> ShellReading:
        """Read the text as a list of commands."""
        return self._finish(lambda: self._read_commands(in_parentheses=False))

    def read_body(self) -> Tuple[str, ShellReading]:
        """Read the text as the body of a here-document that expands.

        Returns:
            The body as the command receives it, each expansion as written, and
            the reading of its expansions.
        """
        parts: List[str] = []
        reading = self._finish(lambda: parts.append(self._read_quoted(_IN_BODY)[0]))
        return "".join(parts), reading

    def _finish(self, read) -> ShellReading:
        try:
            read()
        except _Unfinished as unfinished:
            self._reading.open_quote = unfinished.open_quote
            self._reading.missing_word = unfinished.missing_word
        except TooMuch:
            if self._is_nested:
                raise
            self._reading.uncertain = True
        return self._reading

    def _nested(self, text: str) -> "_ShellReader":
        """Return a reader for a text that this one takes out of its own."""
        reader = _ShellReader(text, self._budget, self._depth)
        self._scopes += 1
        reader._scope = (*self._scope, self._scopes)
        return reader

    def _enter(self) -> None:
        self._depth += 1
        if self._depth > _MAX_DEPTH:
            raise TooMuch

    def _starts(self, text: str) -> bool:
        return self._text.startswith(text, self._index)

    def _skip_blanks(self) -> None:
        blanks = _BLANKS.match(self._text, self._index)
        if blanks is not None:
            self._index = blanks.end()

    def _skip_comment(self) -> None:
        line_end = self._text.find("\n", self._index)
        self._index = self._end if line_end < 0 else line_end

    def _keep(self, command: Command, piped: bool = False) -> Command:
        """Store a command that has ended and return the next one, still empty."""
        if command.words or command.redirections or command.bodies or command.compound:
            self._reading.commands.append(command)
        elif command.piped and not piped:
            # A newline after a '|'
            return command
        return Command(piped=piped, scope=self._scope)

    def _read_commands(self, in_parentheses: bool) -> None:
        """Read a list of commands.

        Args:
            in_parentheses: Whether a ')' ends the list, as in '( )' and '$( )'.
        """
        self._enter()
        command = Command(scope=self._scope)
        # Whether a reserved word may stand here.
        at_start = True
        previous = ""
        # For each open 'case': what is read next, its 'word', 'patterns' or
        # 'commands'.
        cases: List[str] = []
        while True:
            self._skip_blanks()
            if self._index >= self._end:
                self._reading.uncertain |= in_parentheses or bool(cases)
                break
            char = self._text[self._index]
            in_patterns = cases[-1:] == ["patterns"]
            if char == "#":
                self._skip_comment()
                continue
            if char == "\n":
                self._index += 1
                self._read_bodies()
                if not in_patterns:
                    command = self._keep(command)
                    at_start = True
                continue
            if in_patterns and char in "(|<>&;":
                self._index += 1
                continue
            if char == ")":
                self._index += 1
                command = self._keep(command)
                at_start = True
                if in_patterns:
                    cases[-1] = "commands"
                    continue
                self._reading.uncertain |= bool(cases) or not in_parentheses
                if in_parentheses:
                    break
                continue
            if char == "(":
                command, at_start = self._read_parenthesis(command, at_start, previous)
                previous = ""
                continue
            redirection = _REDIRECTION.match(self._text, self._index)
            if redirection is not None:
                self._read_redirection(command, redirection.group())
                continue
            control = _CONTROL.match(self._text, self._index)
            if control is not None:
                self._index = control.end()
                command = self._keep(command, piped=control.group() in ("|", "|&"))
                at_start = True
                if control.group() in (";;", ";&", ";;&") and cases:
                    cases[-1] = "patterns"
                continue
            word = self._read_word(at_start)
            name = word.text if word.source == word.text else ""
            if self._index < self._end and self._text[self._index] in "<>":
                if _FILE_DESCRIPTOR.fullmatch(word.source):
                    continue
            if in_patterns:
                if name == "esac":
                    cases.pop()
                    command.compound = at_start = True
                continue
            if cases[-1:] == ["word"]:
                if name == "in" and previous != "case":
                    cases[-1] = "patterns"
                previous = ""
                continue
            if previous == "function":
                self._reading.functions.add(word.text)
                parentheses = _FUNCTION_PARENS.match(self._text, self._index)
                if parentheses is not None:
                    self._index = parentheses.end()
                at_start, previous = True, ""
                continue
            previous = name if at_start else ""
            if not at_start:
                is_loop = name == "do" and len(command.words) == 2
                if is_loop and command.words[0].source in ("for", "select"):
                    command = self._keep(command)
                    at_start = True
                else:
                    command.words.append(word)
            elif name == "case":
                cases.append("word")
                self._reading.uncertain |= command.piped
            elif name == "function":
                continue
            elif name == "[[":
                self._read_test()
                command.compound = True
            elif name in _BEFORE_A_COMMAND:
                # What a '|' gives a compound command reaches those inside it.
                self._reading.uncertain |= command.piped or name == "coproc"
                if name == "time":
                    self._skip_blanks()
                    if _TIME_OPTION.match(self._text, self._index):
                        self._index += 2
            elif name in _AFTER_A_COMPOUND:
                command.compound = True
            elif name == "esac":
                command.compound = True
                self._reading.uncertain |= not cases
                cases = cases[:-1]
            else:
                command.words.append(word)
                at_start = False
        self._keep(command)
        self._depth -= 1

    def _read_parenthesis(self, command, at_start, previous) -> Tuple[Command, bool]:
        """Read what a '(' between words opens.

        Args:
            command: The command read so far.
            at_start: Whether it is still empty.
            previous: The reserved word or program just before.

        Returns:
            The command to go on with, and whether it is still empty.
        """
        if self._starts("((") and (at_start or previous == "for"):
            if self._skip_arithmetic(self._index + 2):
                # A shell other than bash reads two subshells here.
                self._reading.uncertain = True
                return Command(compound=True, scope=self._scope), True
        parentheses = _FUNCTION_PARENS.match(self._text, self._index)
        if parentheses is not None and len(command.words) == 1:
            self._reading.functions.add(command.words[0].text)
            self._index = parentheses.end()
            return Command(scope=self._scope), True
        self._reading.uncertain |= command.piped or not at_start
        self._index += 1
        self._read_subshell()
        command.compound = True
        return command, True

    def _read_subshell(self) -> None:
        """Read the commands of a '( )', '$( )' or '<( )' and its ')'."""
        outer = self._scope
        self._scopes += 1
        self._scope = (*outer, self._scopes)
        self._read_commands(in_parentheses=True)
        self._scope = outer

    def _read_test(self) -> None:
        """Read a '[[ ]]', in which '<', '>', '(' and '&&' are its own."""
        while True:
            self._skip_blanks()
            if self._index >= self._end:
                self._reading.uncertain = True
                return
            char = self._text[self._index]
            if char == "#" and self._text[self._index - 1] in " \t\n":
                self._skip_comment()
            elif char in "\n;&|()<>":
                # A shell without '[[' ends its command there and runs the next,
                # or writes to a file
                self._reading.uncertain = True
                self._index += 1
            else:
                word = self._read_word(False)
                if word.source == "]]":
                    return
                # '=~' sets a variable to a text that a later command may run
                self._reading.uncertain |= word.source == "=~"
                self._doubt_an_index(word.pattern)

    def _doubt_an_index(self, quoted: str) -> None:
        """Take note of a quoted '$( )' where bash reads a number.

        bash reads the text a second time there, and runs what an array's index
        in it holds.
        """
        self._reading.uncertain |= "$(" in quoted or "`" in quoted

    def _read_redirection(self, command: Command, operator: str) -> None:
        """Read a redirection and its word.

        Args:
            command: The command it belongs to.
            operator: The operator at the index.

        Raises:
            _Unfinished: No word follows, or a quote in it is left open.
        """
        start = self._index
        self._index += len(operator)
        operator = operator.replace("\\\n", "")
        operator_end = self._index
        self._skip_blanks()
        gap = self._text[operator_end : self._index]
        follower = self._text[self._index : self._index + 1]
        if (
            not follower
            or follower in "\n;&|()#"
            or (follower in "<>" and not _PROCESS.match(self._text, self._index))
        ):
            raise _Unfinished(missing_word=operator)
        if operator in ("<<", "<<-"):
            self._reading.here_documents.append(start)
            word_start = self._index
            delimiter, self._index, open_quote = read_delimiter(self._text, word_start)
            if open_quote is not None:
                raise _Unfinished(open_quote=open_quote)
            source = self._text[word_start : self._index]
            is_quoted = any(char in source for char in "'\"\\")
            self._pending.append(
                _HereDocument(delimiter, operator == "<<-", is_quoted, command)
            )
            return
        word = self._read_word(False)
        if operator == "<<<":
            command.bodies.append(word.text)
            return
        command.redirections.append(Redirection(operator, word, gap))

    def _read_bodies(self) -> None:
        """Read the bodies of the here-documents opened on the line just read.

        Each body runs up to a line that is its delimiter (after leading tabs
        are removed, for '<<-'); a body bash reaches the end in is ended there,
        as bash ends it with a warning.
        """
        pending, self._pending = self._pending, []
        for document in pending:
            lines = []
            ended = False
            while self._index < self._end and not ended:
                line_end = self._text.find("\n", self._index)
                line_end = self._end if line_end < 0 else line_end
                line = self._text[self._index : line_end]
                while (
                    not document.is_quoted
                    and line_end < self._end
                    and (len(line) - len(line.rstrip("\\"))) % 2
                ):
                    # bash joins the lines before it looks for the delimiter
                    begin = line_end + 1
                    line_end = self._text.find("\n", begin)
                    line_end = self._end if line_end < 0 else line_end
                    line = line[:-1] + self._text[begin:line_end]
                if document.strips_tabs:
                    line = line.lstrip("\t")
                ended = line == document.delimiter
                if ended:
                    self._index = min(line_end + 1, self._end)
                elif self._scope and line.startswith(document.delimiter + ")"):
                    # bash ends the body here, with a warning
                    self._index = self._text.index(")", self._index)
                    break
                else:
                    self._index = min(line_end + 1, self._end)
                    lines.append(line + "\n")
            self._reading.uncertain |= not ended
            body = "".join(lines)
            if not document.is_quoted:
                reader = self._nested(body)
                body, reading = reader.read_body()
                self._add(reading, in_quotes=True)
            document.command.bodies.append(body)

    def _add(self, inner: ShellReading, in_quotes: bool) -> None:
        """Take over what the reading of a nested text found.

        Args:
            inner: The nested text's reading.
            in_quotes: Whether the text stands in double quotes or in a
                here-document, where a fault in it is no fault of this text.

        Raises:
            _Unfinished: The nested text leaves a quote or an operator open.
        """
        self._reading.commands.extend(inner.commands)
        self._reading.functions |= inner.functions
        stopped = inner.open_quote or inner.missing_word
        self._reading.uncertain |= inner.uncertain or bool(stopped)
        if in_quotes:
            return
        self._reading.variables.extend(inner.variables)
        if stopped:
            raise _Unfinished(inner.open_quote, inner.missing_word)

    def _read_word(self, at_start: bool) -> Word:
        """Read one word, with every quote and expansion in it.

        Args:
            at_start: Whether the word may be a reserved one, as '!' may.

        Returns:
            Word: The word, empty when the index is at none.

        Raises:
            _Unfinished: A quote in it is left open.
        """
        start = self._index
        texts: List[str] = []
        patterns: List[str] = []
        items: List[Word] = []

        def add(text: str, pattern: str) -> None:
            texts.append(text)
            patterns.append(pattern)

        while self._index < self._end:
            position = self._index
            char = self._text[position]
            plain = _PLAIN.match(self._text, position)
            if plain is not None:
                self._index = plain.end()
                add(plain.group(), plain.group())
            elif char == "\\":
                self._index = min(position + 2, self._end)
                escaped = self._text[position + 1 : self._index]
                if escaped != "\n":
                    add(escaped or char, (escaped or char).translate(_HELD))
            elif char == "'":
                text = self._read_single_quotes()
                add(text, text.translate(_HELD))
            elif char == '"':
                self._index += 1
                add(*self._read_double_quotes())
            elif char in "$`":
                add(*self._read_expansion(in_quotes=False))
            elif char in "<>" and (process := _PROCESS.match(self._text, position)):
                self._index = process.end()
                self._read_subshell()
                add(self._text[position : self._index], UNKNOWN)
            elif char == "(" and _ARRAY_NAME.fullmatch("".join(patterns)):
                self._index += 1
                self._enter()
                items.extend(self._read_array())
                self._depth -= 1
            elif char == "(" and self._opens_a_pattern("".join(patterns), at_start):
                self._index += 1
                self._read_span(")")
                source = self._text[position : self._index]
                add(source, source)
            else:
                break
        return Word(
            "".join(texts),
            "".join(patterns),
            self._text[start : self._index],
            tuple(items),
        )

    @staticmethod
    def _opens_a_pattern(before: str, at_start: bool) -> bool:
        """Tell whether the '(' after this text opens a pattern such as '@(a|b)'."""
        return before[-1:] in ("@", "?", "*", "+", "!") and not (
            at_start and before == "!"
        )

    def _read_array(self) -> List[Word]:
        """Read the words of an array and its ')'."""
        items = []
        while True:
            self._skip_blanks()
            if self._index >= self._end:
                self._reading.uncertain = True
                return items
            char = self._text[self._index]
            if char == "#":
                self._skip_comment()
            elif char == ")":
                self._index += 1
                return items
            else:
                before = self._index
                word = self._read_word(False)
                if self._index > before:
                    items.append(word)
                else:
                    # A newline, or an operator that bash refuses here
                    self._index += 1

    def _read_single_quotes(self) -> str:
        """Read a "'...'" and return its inside."""
        close = self._text.find("'", self._index + 1)
        if close < 0:
            raise _Unfinished(open_quote="'")
        text = self._text[self._index + 1 : close]
        self._index = close + 1
        return text

    def _read_double_quotes(self) -> Tuple[str, str]:
        """Read up to the '"' that closes the quote opened before the index.

        Returns:
            The inside as a word's text and as its pattern.

        Raises:
            _Unfinished: Nothing closes the quote.
        """
        self._enter()
        self._quotes += 1
        text, pattern = self._read_quoted(_IN_QUOTES)
        if self._index >= self._end:
            raise _Unfinished(open_quote='"')
        self._index += 1
        self._quotes -= 1
        self._depth -= 1
        return text, pattern

    def _read_quoted(self, stops) -> Tuple[str, str]:
        """Read text in which only a backslash and expansions are special.

        Args:
            stops: The pattern of the characters to stop at; a '"' among them
                ends the text.

        Returns:
            The text and its pattern, up to the '"' or the end.
        """
        texts: List[str] = []
        patterns: List[str] = []
        while True:
            stop = stops.search(self._text, self._index)
            position = self._end if stop is None else stop.start()
            text = self._text[self._index : position]
            texts.append(text)
            patterns.append(text.translate(_HELD))
            self._index = position
            if stop is None or stop.group() == '"':
                return "".join(texts), "".join(patterns)
            if stop.group() == "\\":
                self._index = min(position + 2, self._end)
                text = self._text[position : self._index]
                if text == "\\\n":
                    continue
                if stops.match(text[1:]):
                    text = text[1:]
                pattern = text.translate(_HELD)
            else:
                text, pattern = self._read_expansion(in_quotes=True)
            texts.append(text)
            patterns.append(pattern)

    def _read_expansion(self, in_quotes: bool) -> Tuple[str, str]:
        """Read what a '$' or a backquote at the index opens.

        Args:
            in_quotes: Whether it stands in double quotes or a here-document,
                where "$'" and '$"' are text.

        Returns:
            Its text and its pattern: UNKNOWN for an expansion, the quoted
            text for a "$'...'" or '$"..."'.

        Raises:
            _Unfinished: A quote or an operator in it is left open.
        """
        start = self._index
        if self._text[start] == "`":
            if not self._read_backquotes(in_quotes):
                return "`", UNKNOWN
        elif self._starts("$'") and not in_quotes:
            text = self._read_ansi_quotes()
            return text, text.translate(_HELD)
        elif self._starts('$"') and not in_quotes:
            self._index += 2
            return self._read_double_quotes()
        elif self._starts("$(("):
            if not self._skip_arithmetic(start + 3):
                self._index = start + 2
                self._read_subshell()
        elif self._starts("$("):
            self._index += 2
            self._read_subshell()
        elif self._starts("${"):
            self._index += 2
            self._read_braces(in_quotes)
        elif self._starts("$["):
            self._index += 2
            self._read_span("]")
        else:
            name = _VARIABLE.match(self._text, start)
            if name is not None and not self._quotes:
                self._reading.variables.append(name.group())
            name = name or _SPECIAL_PARAMETER.match(self._text, start)
            if name is None:
                self._index += 1
                # bash drops an escaped newline between a '$' and what it opens
                self._reading.uncertain |= self._starts("\\\n")
                return "$", "$"
            self._index = name.end()
        return self._text[start : self._index], UNKNOWN

    def _read_ansi_quotes(self) -> str:
        """Read a "$'...'", in which a backslash escapes, and return its text."""
        start = self._index + 2
        position = start
        while True:
            close = self._text.find("'", position)
            escape = self._text.find("\\", position)
            if close < 0:
                raise _Unfinished(open_quote="'")
            if escape < 0 or escape > close:
                break
            # A shell without this quote ends it at the escaped "'"
            self._reading.uncertain |= self._text.startswith("'", escape + 1)
            position = escape + 2
        self._index = close + 1
        return _ansi_text(self._text[start:close])

    def _read_backquotes(self, in_quotes: bool) -> bool:
        """Read a backquote's command.

        Args:
            in_quotes: Whether it stands in double quotes.

        Returns:
            bool: False when no backquote closes it, so that it is passed over.
        """
        position = self._index + 1
        while position < self._end and self._text[position] != "`":
            position += 2 if self._text[position] == "\\" else 1
        if position >= self._end:
            self._reading.uncertain = True
            self._index += 1
            return False
        inner = self._text[self._index + 1 : position]
        escaped = r'\\([\\`$"])' if in_quotes else r"\\([\\`$])"
        self._enter()
        reading = self._nested(re.sub(escaped, r"\1", inner)).read()
        self._depth -= 1
        self._index = position + 1
        self._add(reading, in_quotes or bool(self._quotes))
        return True

    def _read_braces(self, in_quotes: bool) -> None:
        """Read the rest of a '${ }', in which only quotes and expansions count.

        Args:
            in_quotes: Whether it stands in double quotes, where a "'" is text
                unless a pattern's operator comes before it.
        """
        self._enter()
        start = self._index
        if self._text[self._index : self._index + 1] in tuple(" \t\n|"):
            # A newer bash runs the commands inside
            self._reading.uncertain = True
        operator = _PARAMETER.match(self._text, self._index).end()
        takes_a_pattern = self._text[operator : operator + 1] in tuple("#%/^,")
        # It sets the variable
        self._reading.uncertain |= self._text.startswith(("=", ":="), operator)
        while True:
            stop = _IN_BRACES.search(self._text, self._index)
            if stop is None:
                self._reading.uncertain = True
                self._index = self._end
                break
            self._index = stop.start()
            char = stop.group()
            if char == "}":
                self._index += 1
                break
            if char == "'" and in_quotes:
                close = self._text.find("'", self._index + 1)
                is_quote = takes_a_pattern and close >= 0
                self._index = close + 1 if is_quote else self._index + 1
            else:
                self._read_unit(in_quotes)
        # bash runs a '<( )' in it
        self._reading.uncertain |= not in_quotes and any(
            self._text.find(sign, start, self._index) >= 0 for sign in ("<(", ">(")
        )
        self._depth -= 1

    def _read_unit(self, in_quotes: bool = False) -> None:
        """Read the escape, the quote or the expansion at the index."""
        char = self._text[self._index]
        if char == "\\":
            self._index = min(self._index + 2, self._end)
        elif char == "'":
            self._doubt_an_index(self._read_single_quotes())
        elif char == '"':
            self._index += 1
            self._doubt_an_index(self._read_double_quotes()[1])
        else:
            self._read_expansion(in_quotes)

    def _read_span(self, closer: str) -> None:
        """Read up to the ')' or ']' that closes what was opened before the index."""
        self._enter()
        opener = "(" if closer == ")" else "["
        depth = 1
        while depth:
            stop = _IN_SPAN.search(self._text, self._index)
            if stop is None:
                self._reading.uncertain = True
                self._index = self._end
                break
            self._index = stop.start()
            if stop.group() in "()[]":
                self._index += 1
                depth += (stop.group() == opener) - (stop.group() == closer)
            else:
                self._read_unit()
        self._depth -= 1

    def _skip_arithmetic(self, start: int) -> bool:
        """Go past the arithmetic of a '(( ))' or '$(( ))', if it is one.

        Args:
            start: The index after its '(('.

        Returns:
            bool: False, with the index where it was, when no '))' closes it:
            bash then reads two parentheses, as in '$((echo a); echo b)'.
        """
        if self._arithmetic.get(start) is False:
            return False
        reading = self._reading
        before = self._index, self._depth, self._quotes, self._scope
        pending = list(self._pending)
        self._reading = ShellReading()
        self._enter()
        self._index = start
        depth = 2
        try:
            while depth:
                stop = _IN_SPAN.search(self._text, self._index)
                if stop is None:
                    break
                self._index = stop.start()
                if stop.group() not in "()[]":
                    self._read_unit()
                    continue
                self._index += 1
                depth += (stop.group() == "(") - (stop.group() == ")")
                if depth == 1 and stop.group() == ")" and not self._starts(")"):
                    break
        except _Unfinished:
            depth = 2
        inner, self._reading = self._reading, reading
        self._arithmetic[start] = depth == 0
        end = self._index
        self._index, self._depth, self._quotes, self._scope = before
        if depth:
            self._budget.spend(end - start)
            self._pending = pending
            return False
        self._index = end
        reading.variables.extend(inner.variables)
        reading.here_documents.extend(inner.here_documents)
        self._add(inner, in_quotes=True)
        return True
