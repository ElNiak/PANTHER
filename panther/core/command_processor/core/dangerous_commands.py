r"""Find the dangerous commands that a shell would run for a command's text.

``find_dangers`` judges the commands that ``read_shell`` found: what ``eval``,
``mkfs``, ``format``, ``dd if=/dev/zero``, a fork bomb, a delete of the whole
disk or a write to a system file would run is a danger, at any place that a
shell runs, such as a ``$( )`` in double quotes, ``bash -c`` or a here-document
given to a shell. A text that is only printed, a comment and a file's name are
none.

One rule keeps a danger from being missed: a text that holds a danger's name
passes only when it is known that no shell runs it. As soon as a word that may
be a program, or a script's file, is not known letter by letter, the whole
command is searched as plain text, which errs on the side of a refusal.
``_Judge._doubts`` is that rule; whatever cannot be followed sets it.
"""

import posixpath
import re
from typing import Dict, List, Optional, Sequence, Set, Tuple

from panther.core.command_processor.core.shell_reader import (
    UNKNOWN,
    Budget,
    Command,
    Redirection,
    ShellReading,
    TooMuch,
    Word,
    read_shell,
)

DELETES_THE_DISK = "rm -rf /"
ZEROES = "dd if=/dev/zero"
MAKES_A_FILE_SYSTEM = "mkfs"
FORMATS = "format"
FORK_BOMB = ":(){ :|:& };:"
EVALUATES = "eval"
# Files that no command may write to.
SYSTEM_FILES = ("/etc/passwd", "/etc/shadow", "/etc/hosts", ".bashrc", ".profile")

# The dangers as plain text, for a text that may be run in an unknown way.
# What each expression finds holds the danger's own name.
_AS_TEXT = {
    DELETES_THE_DISK: re.compile(r"rm -rf /(?=$|[\s*;&|()<>])"),
    ZEROES: re.compile(re.escape(ZEROES)),
    MAKES_A_FILE_SYSTEM: re.compile(MAKES_A_FILE_SYSTEM),
    FORMATS: re.compile(r"\bformat\s+[A-Za-z]:"),
    FORK_BOMB: re.compile(re.escape(FORK_BOMB)),
    EVALUATES: re.compile(r"\beval\b"),
    **{name: re.compile(rf">>? {re.escape(name)}(?![\w.-])") for name in SYSTEM_FILES},
}
# The delete in other spellings: its options, before a root that ends there. The
# root may be missing, so that no 'rm' in the options is searched from again.
_DELETE_AS_TEXT = re.compile(
    r"\brm((?:[ \t]+-\S+)+)([ \t]+[\"']?/[\"']?(?=$|[\s*;&|()<>]))?"
)
# Only at the start of the whole command: a text may well begin with 'format '.
_STARTS_WITH_FORMAT = re.compile(r"format\s")
_RECURSIVE = re.compile(r"\s-(?:\w*[rR]|-r)")
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*(?:\[[^]]*\])?\+?=")
# An argument that is one name, path or option, not a text to run.
_NAME = re.compile(r"[\w./:@%+,=~*?{}\[\]-]*")
# The files that hold text to read, not a script or a program's settings.
_TEXT_FILE = re.compile(r".*\.(?:log|txt|md|csv|xml|html?|out|err)", re.DOTALL)
_NO_FILE = re.compile(r"/dev/(?:null|stdout|stderr|tty)")
# An argument that names mkfs, not a file about it.
_MKFS = re.compile(
    r"mkfs(?!.*\.(?:log|txt|md|json|ya?ml|csv|xml|html?|out|err|py|conf)$)"
)
_DRIVE = re.compile(r"[A-Za-z]:.*")
# A first folder that matches every entry of the root.
_EVERY_ENTRY = re.compile(r"\*+|\?\*|\[(?:\[:\w+:\]|[^]])*\]\*")
_BRACES = re.compile(r"\{([^{},]*(?:,[^{},]*)+)\}")
# A word whose braces give more words than this is not followed.
_MAX_WORDS = 64
# Texts nested deeper in one another are not followed.
_MAX_DEPTH = 5

# The programs that run none of their arguments.
_INERT = frozenset(
    ("echo", "printf", ":", "true", "false", "cat", "ls", "stat", "file", "which")
    + ("grep", "egrep", "fgrep", "head", "tail", "wc", "type", "pgrep", "pkill")
    + ("tee", "sort", "cut", "tr", "nl", "column", "fold", "rev", "find")
    + ("cd", "mkdir", "test", "[", "touch", "less", "rm", "gcc", "cc")
)
# The argument with which one of them runs, sets or writes something after all.
_ACTS = {
    # ksh computes a number that it prints, with the index of an array in it.
    "printf": re.compile(r"(?s)-v|.*(?:\$\(|`)"),
    "sort": re.compile(r"-\w*o|--[co]"),
    "less": re.compile(r"\+|-\w*[oO]|--(?:log|LOG)"),
    "gcc": re.compile(r"-(?:wrapper|x|D|\Z)|@"),
    "cc": re.compile(r"-(?:wrapper|x|D|\Z)|@"),
    "find": re.compile(r"-(?:exec|ok|fprint|fls)"),
    # A file's name with a blank is a command in a list of the files.
    "touch": re.compile(r"(?s).*\s"),
    "mkdir": re.compile(r"(?s).*\s"),
    # An array's index is read a second time.
    "test": re.compile(r"(?s).*(?:\$\(|`)"),
    "[": re.compile(r"(?s).*(?:\$\(|`)"),
}
# With this argument first a 'command' only looks a program up.
_LOOKS_UP = re.compile(r"-p?[vV]")
# The commands that keep a text in a variable; 'printf' does with '-v'.
_KEEPS = frozenset(
    ("export", "declare", "typeset", "readonly", "read", "mapfile", "readarray")
    + ("getopts", "set", "printf", "for", "select")
)
# What changes the program that another name runs.
_RENAMES = frozenset(("alias", "hash", "enable", ".", "source"))
_SETS_A_NAME = re.compile(r"PATH\+?=|BASH_ALIASES\b")
_SYSTEM_FOLDER = re.compile(r"\A(?:/usr(?:/local)?)?/s?bin/(?=[^/]+\Z)")
_SHELLS = frozenset(
    ("sh", "bash", "dash", "ash", "zsh", "ksh", "mksh", "rbash", "csh", "tcsh", "fish")
    + (".", "source")
)
# The options of a shell without a value; '-o', '-O' and two long ones take one.
_SHELL_OPTION = re.compile(
    r"[-+][abcefhiklmnprstuvxBEHPToO]*|--(?:noprofile|norc|login|posix|restricted"
    r"|verbose|debugger|rcfile|init-file)?"
)
_SHELL_FILE_OPTIONS = ("--rcfile", "--init-file")
# The programs that run the command after them; an option may take a value.
_PREFIXES = frozenset(
    ("env", "sudo", "doas", "nohup", "timeout", "nice", "ionice", "time", "exec")
    + ("command", "builtin", "setsid", "stdbuf", "busybox")
)
# The programs that run a command or a shell's text somewhere after them.
_WRAPPERS = _PREFIXES | frozenset(
    ("xargs", "chroot", "unshare", "su", "nsenter", "runuser", "flock", "watch")
    + ("strace", "ltrace", "valgrind", "parallel", "script", "ssh", "docker")
    + ("podman", "kubectl", "taskset", "numactl", "chrt", "tini", "gosu", "trap")
    + ("find", "ip", "sshpass", "setpriv", "systemd-run", "fakeroot", "rsh", "adb")
    + ("gdb", "perf", "rr", "tmux", "screen", "setarch", "prlimit", "dumb-init")
    + ("docker-compose", "nerdctl", "lxc", "lxc-attach", "singularity", "autossh")
    + ("mosh",)
)
# The variables from which a program takes a command to run.
_SETS_A_COMMAND = re.compile(
    r"(?:\w*(?:PAGER|EDITOR|VISUAL|SHELL|COMMAND|CMD|ASKPASS|BROWSER|SSH|RSH|DIFF"
    r"|PROGRAM|RUNNER|WRAPPER|LESSOPEN|LESSCLOSE|MAKEFLAGS)|CC|CXX|CPP|LD|AR|AS|NM"
    r"|RM|MAKE|RANLIB|STRIP)\+?="
)
# The programs that take one in a way of their own, by the argument that gives it.
_PROGRAM_TEXT = re.compile(r"-\w*[cerERB]|--(?:eval|exec|print|run)")
_TAKES_A_COMMAND = {
    **dict.fromkeys(("make", "gmake"), re.compile(r"[\w.]+[:+?!]*=|--eval")),
    **dict.fromkeys(("python", "perl", "ruby", "php", "lua"), _PROGRAM_TEXT),
    "node": re.compile(r"-\w*p|" + _PROGRAM_TEXT.pattern),
    **dict.fromkeys(
        ("awk", "gawk", "mawk", "nawk"), re.compile(r"(?s).*(?:system|getline|\|)")
    ),
    **dict.fromkeys(("scp", "sftp"), re.compile(r"-\w*[SoF]")),
    "rsync": re.compile(r"-\w*e|--rs"),
    "socat": re.compile(r"(?i).*(?:exec|system|shell):"),
    **dict.fromkeys(
        ("at", "batch", "crontab", "entr", "hyperfine", "pssh", "parallel-ssh")
        + ("distrobox", "toolbox", "wsl", "gcloud", "ansible"),
        re.compile(""),
    ),
}
# The subcommands of git that run no program named in their arguments, and the
# arguments with which one of them does.
_GIT_COMMANDS = frozenset(
    ("add", "apply", "branch", "checkout", "cherry-pick", "clean", "clone", "commit")
    + ("describe", "diff", "fetch", "init", "log", "ls-files", "merge", "mv", "pull")
    + ("push", "reset", "restore", "rev-parse", "rm", "show", "status", "submodule")
    + ("switch", "tag")
)
_GIT_ACTS = re.compile(r"foreach\Z|ext::|-[cu]|--(?:conf|ex|op|rece|up)")
# What a prefix may have before its program: a time, or a variable for it.
_BEFORE_A_PROGRAM = re.compile(r"[\d.]+[smhd]?|[A-Za-z_]\w*=.*", re.DOTALL)
# The option before a program's text, or with the text joined to it.
_TAKES_A_PROGRAM = re.compile(r"-\w*[cCeErx]|--(?:eval|exec|command|print)")
_JOINED_OPTION = re.compile(r"-[A-Za-z]\w")


def find_dangers(command: str, reading: ShellReading) -> Set[str]:
    """Find what a command would run that no command may.

    Args:
        command: The command text.
        reading: What ``read_shell`` found in it.

    Returns:
        Set[str]: The dangers: DELETES_THE_DISK, ZEROES, MAKES_A_FILE_SYSTEM, FORMATS,
        FORK_BOMB, EVALUATES, and each of SYSTEM_FILES that it writes to.
    """
    if reading.open_quote or reading.missing_word:
        return _dangers_of_a_command(command)
    return _Judge(command).judge(reading)


def find_dangers_together(commands: Sequence[str], run_command: str) -> Dict[str, str]:
    """Find what the commands of one container would run together, not alone.

    A command can run what another one keeps in a file, a variable or a function.
    So a name counts only in a command that keeps something, or that calls a
    function or an alias of another command. A file that a command sources and a
    new PATH are not followed: one of them may put another program in the place
    of an 'echo'.

    Args:
        commands: The commands, each of which was accepted alone.
        run_command: The service's own program with its arguments. Nobody checks
            what it names, but it can run what the commands keep.

    Returns:
        Each danger that they run, with the first command that names it.
    """
    kept: Dict[str, str] = {}
    named = [(c, dangers) for c in commands if (dangers := _dangers_of_a_command(c))]
    if not named:
        return kept
    # After an escaped line break at a command's end the next one is still its own
    text = "\n\n".join((*commands, run_command))
    together = _Judge(text)
    found = together.judge(read_shell(text))
    for command, dangers in named:
        if together.may_run_what_is_named_in(command):
            for danger in dangers & found:
                kept.setdefault(danger, command)
    return kept


def _dangers_as_text(text: str) -> Set[str]:
    """Search a text for each danger, wherever it stands in it."""
    return {
        danger
        for danger, sign in _AS_TEXT.items()
        if danger in text and sign.search(text)
    }


def _dangers_of_a_command(command: str) -> Set[str]:
    """Search a whole command for each danger; 'format' may begin it."""
    dangers = _dangers_as_text(command)
    if _STARTS_WITH_FORMAT.match(command):
        dangers.add(FORMATS)
    return dangers


def _dangers_in_a_script(text: str) -> Set[str]:
    """Search a text that a shell may run for each danger, in more spellings."""
    dangers = _dangers_as_text(text)
    for options, root in _DELETE_AS_TEXT.findall(text):
        if root and _RECURSIVE.search(options):
            dangers.add(DELETES_THE_DISK)
    return dangers


def _is_inert(words: Sequence[Word]) -> bool:
    """Tell whether a program runs none of its arguments; it is the first word."""
    # The same name in a folder that is not the system's may be any program.
    name, arguments = _SYSTEM_FOLDER.sub("", words[0].plain), words[1:]
    if name == "command":
        return bool(arguments and _LOOKS_UP.fullmatch(arguments[0].text))
    acts = _ACTS.get(name)
    return name in _INERT and not (acts and any(acts.match(w.plain) for w in arguments))


def _takes_a_command(words: Sequence[Word]) -> bool:
    """Tell whether a program may take a command from its arguments in its own way."""
    name = posixpath.basename(words[0].plain)
    if name == "git":
        return _git_may_run_a_program(words[1:])
    # Such as python3.11
    sign = _TAKES_A_COMMAND.get(name.rstrip("0123456789."))
    return sign is not None and any(sign.match(word.plain) for word in words[1:])


def _git_may_run_a_program(arguments: Sequence[Word]) -> bool:
    """Tell whether git may run a program that these arguments name."""
    rest = list(arguments)
    while rest and rest[0].text in ("-C", "--no-pager"):
        rest = rest[2 if rest[0].text == "-C" else 1 :]
    return (
        not rest
        or rest[0].plain not in _GIT_COMMANDS
        or any(_GIT_ACTS.match(word.plain) for word in arguments)
    )


def _is_known(word: Word) -> bool:
    """Tell whether a program's or script's name is known letter by letter."""
    return word.pattern == "[" or (
        word.pattern[:1] not in ("", "-")
        and not any(char in word.pattern for char in UNKNOWN + "*?[{")
    )


def _inside_expansions(text: str) -> str:
    """Return what stands inside the '${ }' of a text, such as a default value."""
    depth = 0
    inside = []
    for piece in re.split(r"(\$\{|\})", text):
        if piece == "${":
            depth += 1
        elif piece == "}":
            depth = max(depth - 1, 0)
        elif depth:
            inside.append(piece)
    return " ".join(inside)


def _expand_braces(word: Word) -> List[Word]:
    """Return the words that a word's braces give, or the word if not followed."""
    if UNKNOWN in word.pattern or word.pattern.count(",") > _MAX_WORDS:
        return [word]
    done = [word.pattern]
    while len(done) <= _MAX_WORDS:
        at, braces = next(
            ((i, m) for i, p in enumerate(done) if (m := _BRACES.search(p))), (0, None)
        )
        if braces is None:
            expanded = [Word("", pattern, word.source) for pattern in done if pattern]
            for each in expanded:
                each.text = each.plain
            return expanded if len(done) > 1 else [word]
        start, end = done[at][: braces.start()], done[at][braces.end() :]
        done[at : at + 1] = [start + p + end for p in braces.group(1).split(",")]
    return [word]


class _Judge:
    """Judge a command with every text in it that a shell runs."""

    def __init__(self, command: str):
        """Take the whole command."""
        self._command = command
        self._budget = Budget(command)
        self._dangers: Set[str] = set()
        # Whether something may run that is not known: see the module's text.
        self._doubts = False
        # Whether a program is there that takes a command in a way of its own.
        self._takes = False
        # Whether a program that may run a text is there, or a file for one is
        # written, and whether what every command prints may reach it.
        self._runs = False
        self._flows = False
        self._inert: List[Tuple[str, Command, List[Word]]] = []
        self._functions: Set[str] = set()
        # For the commands beside it: whether it keeps a text in a file, a
        # variable or a function, whether it renames a program, and its words.
        self._keeps = False
        self._renames = False
        self._names: Set[str] = set()

    def may_run_what_is_named_in(self, command: str) -> bool:
        """Tell whether the judged commands may run a word of this one of them."""
        alone = _Judge(command)
        alone.judge(read_shell(command))
        return alone._keeps or self._renames or bool(self._functions & alone._names)

    def judge(self, reading: ShellReading) -> Set[str]:
        """Return the dangers of the command with this reading."""
        try:
            self._judge_reading(self._command, reading, depth=0)
        except TooMuch:
            self._doubts = True
        if any(name in self._functions for name, _, _ in self._inert):
            self._doubts = True
        if self._runs:
            for name, command, words in self._inert:
                if self._flows or command.scope or self._writes(command):
                    self._judge_output(name, command, words)
        if self._takes or self._doubts:
            self._dangers |= _dangers_of_a_command(self._command)
        if self._doubts:
            self._dangers |= _dangers_in_a_script(self._command)
        return self._dangers

    def _judge_script(self, text: str, depth: int) -> None:
        """Judge a text that a shell runs, at this depth of texts in texts."""
        if depth > _MAX_DEPTH:
            self._doubts = True
            return
        self._judge_reading(text, read_shell(text, self._budget), depth)

    def _judge_reading(self, text: str, reading: ShellReading, depth: int) -> None:
        """Judge the commands of a text that a shell runs."""
        self._doubts |= bool(
            reading.uncertain or reading.open_quote or reading.missing_word
        )
        self._functions |= reading.functions
        self._keeps |= bool(reading.functions)
        if ":" in reading.functions and FORK_BOMB in text:
            self._dangers.add(FORK_BOMB)
        # A 'cd' in a function's body or in an arm may not hold for a later rm.
        is_plain = not any(command.compound for command in reading.commands)
        # The folder of each '( )' and '$( )', when a 'cd' tells it.
        folders: Dict[Tuple[int, ...], Optional[str]] = {(): None}
        for command in reading.commands:
            outer = command.scope
            while outer not in folders:
                outer = outer[:-1]
            folder = folders.setdefault(command.scope, folders[outer])
            words = self._judge_command(command, depth, folder)
            if is_plain and words and words[0].plain == "cd":
                folders[command.scope] = _changed_folder(folder, words[1:])

    def _judge_command(
        self, command: Command, depth: int, folder: Optional[str]
    ) -> List[Word]:
        """Judge one command and return its words, from the program on."""
        for redirection in command.redirections:
            self._judge_redirection(redirection)
        writes = self._writes(command)
        self._flows |= command.piped or (command.compound and writes)
        # What a group or a loop is given goes to the commands inside it.
        self._doubts |= command.compound and bool(command.bodies)
        words: List[Word] = []
        is_told = False
        for word in command.words:
            self._doubts |= _SETS_A_NAME.match(word.pattern) is not None
            self._renames |= word.pattern.startswith("BASH_ALIASES")
            assigned = None if words else _ASSIGNMENT.match(word.pattern)
            sets_a_command = _SETS_A_COMMAND.match(word.pattern) is not None
            self._takes |= sets_a_command and assigned is not None
            is_told |= sets_a_command
            if assigned is None:
                words.extend(_expand_braces(word))
                continue
            # An array's index is read a second time.
            self._doubts |= "$(" in assigned.group() or "`" in assigned.group()
            # A later command may run the value.
            self._keeps = True
            end = assigned.end()
            value = Word(word.text[end:], word.pattern[end:], "", word.items)
            self._judge_argument("", value)
            self._runs |= "$(" in value.text or "`" in value.text
        self._names.update(posixpath.basename(word.plain) for word in words)
        if words:
            self._takes |= is_told and not _is_inert(words)
            self._judge_program(command, words, depth, folder)
        return words

    def _writes(self, command: Command) -> bool:
        """Tell whether a command writes to a file, and note one that may be run."""
        targets = []
        for redirection in command.redirections:
            is_copy = redirection.operator[-1] == "&"
            if ">" in redirection.operator and not (
                _NO_FILE.fullmatch(redirection.target.pattern)
                or (is_copy and redirection.target.text in ("1", "2", "-"))
            ):
                targets.append(redirection.target)
        return self._writes_to(targets)

    def _writes_to(self, files: List[Word]) -> bool:
        """Note whether one of these files may be run, and tell if there is any."""
        self._runs |= not all(_TEXT_FILE.fullmatch(file.pattern) for file in files)
        self._keeps |= bool(files)
        return bool(files)

    def _judge_redirection(self, redirection: Redirection) -> None:
        """Judge the file that a redirection writes to.

        Only a target that stands after one blank, without quotes, counts:
        neither '>/etc/hosts' nor '> "/etc/hosts"' is refused.
        """
        self._doubts |= ">" in redirection.operator and not _is_known(
            redirection.target
        )
        if ">" in redirection.operator and re.search(r"\s", redirection.target.plain):
            # The name is a command in a list of the files.
            self._dangers |= _dangers_as_text(redirection.target.text)
        if redirection.operator.endswith(">") and redirection.gap == " ":
            file = redirection.target.plain
            if file in SYSTEM_FILES and redirection.target.source.startswith(file):
                self._dangers.add(file)

    def _judge_output(self, name: str, command: Command, words: List[Word]) -> None:
        """Judge what a command prints as a text that a shell may run."""
        texts = list(command.bodies)
        # What an expansion prints is not known.
        self._doubts |= any("$" in body or "`" in body for body in texts)
        if name in ("echo", "printf", "grep", "egrep", "fgrep"):
            texts.append(" ".join(word.text for word in words))
            # A script that is written so may run its arguments.
            self._doubts |= any(
                char in word.pattern for word in words for char in UNKNOWN + "$`"
            )
        for word in words:
            self._judge_argument("", word)
        for text in texts:
            self._dangers |= _dangers_in_a_script(text)

    def _judge_argument(self, before: str, word: Word) -> None:
        """Judge an argument of a program that may run it.

        Args:
            before: The argument before it.
            word: The argument.
        """
        if word.items:
            self._dangers |= _dangers_as_text(" ".join(i.text for i in word.items))
        if UNKNOWN in word.pattern:
            self._dangers |= _dangers_as_text(_inside_expansions(word.text))
        if not _NAME.fullmatch(word.plain):
            self._dangers |= _dangers_as_text(word.text)
            self._doubts |= UNKNOWN in word.pattern
        elif _MKFS.match(posixpath.basename(word.plain.rpartition("=")[2])):
            self._dangers.add(MAKES_A_FILE_SYSTEM)
        elif word.plain[:1] not in ("/", ".") and (
            _TAKES_A_PROGRAM.fullmatch(before) or _JOINED_OPTION.match(word.text)
        ):
            self._dangers |= _dangers_as_text(word.text)

    def _judge_program(
        self, command: Command, words: List[Word], depth: int, folder: Optional[str]
    ) -> None:
        """Judge a program with its arguments.

        Args:
            command: The command that it stands in.
            words: The program and its arguments.
            depth: How many texts the command is nested in.
            folder: The folder it runs in, None if not known.
        """
        is_kept = False
        while True:
            if not words or not _is_known(words[0]):
                self._doubts = self._runs = True
                return
            self._judge_call(words, folder)
            name, arguments = posixpath.basename(words[0].plain), words[1:]
            # It writes what its program prints to a file.
            is_kept |= name == "nohup"
            at = 0
            while at < len(arguments) and _BEFORE_A_PROGRAM.fullmatch(
                arguments[at].pattern
            ):
                at += 1
            if (
                name not in _PREFIXES
                or _is_inert(words)
                or (at < len(arguments) and arguments[at].text[:1] == "-")
            ):
                break
            for word in arguments[:at]:
                self._judge_argument("", word)
            self._budget.spend(len(words))
            words = arguments[at:]
        self._doubts |= name in _RENAMES
        self._renames |= name in _RENAMES and name not in _SHELLS
        if _is_inert(words):
            self._inert.append((name, command, arguments))
            self._flows |= is_kept
            self._keeps |= is_kept
            if name == "tee":
                files = [word for word in arguments if word.text[:1] != "-"]
                self._flows |= self._writes_to(files)
            return
        self._keeps |= name in _KEEPS
        self._runs |= name not in ("for", "select")
        # A function, or a text for a shell, writes what its commands print.
        self._flows |= self._writes(command) and any(
            posixpath.basename(word.plain) in _SHELLS | _WRAPPERS | self._functions
            for word in words
        )
        if name in _SHELLS:
            script = self._judge_shell(command, arguments, depth)
            # A script, or a text, may run its arguments and what it is given
            self._judge_arguments(script, depth, folder, False)
            for body in command.bodies if script else ():
                self._dangers |= _dangers_as_text(body)
            return
        for body in command.bodies:
            self._dangers |= _dangers_as_text(body)
            self._judge_script(body, depth + 1)
        runs_one = name in _WRAPPERS or (name == "git" and _takes_a_command(words))
        self._judge_arguments(words, depth, folder, runs_one)

    def _judge_arguments(
        self, words: List[Word], depth: int, folder: Optional[str], runs_one: bool
    ) -> None:
        """Judge each argument as a program, a shell's text and a plain one.

        Args:
            words: The program and its arguments.
            depth: How many texts the command is nested in.
            folder: The folder it runs in, None if not known.
            runs_one: Whether the program is one that runs its arguments.
        """
        if runs_one:
            # Its last word may take the command from somewhere else.
            last = posixpath.basename(words[-1].plain)
            self._doubts |= last in _WRAPPERS or last in _SHELLS
        for at in range(1, len(words)):
            word = words[at]
            self._budget.spend(len(words) - at)
            if _is_known(word):
                self._judge_call(words[at:], folder, may_evaluate=runs_one)
                if posixpath.basename(word.plain) in _SHELLS:
                    self._judge_shell(None, words[at + 1 :], depth)
            elif word.text[:1] != "-" or UNKNOWN in word.pattern:
                self._doubts |= runs_one
            if runs_one and not _NAME.fullmatch(word.plain):
                self._judge_script(word.text, depth + 1)
            # An argument of sed is a program without an option before it
            before = "-e" if words[0].plain == "sed" else words[at - 1].text
            self._judge_argument(before, word)

    def _judge_shell(
        self, command: Optional[Command], words: List[Word], depth: int
    ) -> List[Word]:
        """Judge what a shell is given to run: a text, a script or its input.

        Args:
            command: The shell's command, None when another program starts it.
            words: The shell's arguments.
            depth: How many texts the command is nested in.

        Returns:
            The script or the text with its arguments, which are not judged here.
        """
        has_text = reads_input = options_end = False
        script = None
        rest: List[Word] = []
        # How many of the next words are values of the options before them.
        skips = 0
        for at, word in enumerate(words):
            option = word.text
            if skips:
                skips -= 1
            elif option == "--" and not options_end:
                options_end = True
            elif option[:1] in ("-", "+") and len(option) > 1 and not options_end:
                # Another shell's option may take a value or run it.
                self._doubts |= not _SHELL_OPTION.fullmatch(option)
                is_short = option[1] != "-"
                has_text |= is_short and "c" in option
                reads_input |= is_short and "s" in option
                skips = option.lower().count("o") if is_short else 0
                skips += option in _SHELL_FILE_OPTIONS
            else:
                script = word
                # After '-s' it is no script but the first argument of one
                rest = words[at - 1 if reads_input and not has_text else at :]
                break
        if has_text and script is not None:
            self._judge_script(script.text, depth + 1)
            return rest
        bodies = command.bodies if command else []
        for body in bodies:
            self._judge_script(body, depth + 1)
        if script is None and command:
            script = next(
                (r.target for r in command.redirections if r.operator == "<"), None
            )
        if script is None:
            # Without a here-document its commands come from somewhere else.
            self._doubts |= not bodies
        elif reads_input and rest:
            # Its input is a script that is not known, as './run' is
            pass
        elif not _is_known(script) or (script.plain == "/dev/stdin" and not bodies):
            self._doubts = True
        elif posixpath.basename(script.plain).startswith(MAKES_A_FILE_SYSTEM):
            self._dangers.add(MAKES_A_FILE_SYSTEM)
        return rest

    def _judge_call(
        self, words: List[Word], folder: Optional[str], may_evaluate: bool = True
    ) -> None:
        """Judge a program that is run with these arguments.

        Args:
            words: The program and its arguments.
            folder: The folder it runs in, None if not known.
            may_evaluate: Whether a shell looks the program up, so that it may
                be its own 'eval'.
        """
        name = posixpath.basename(words[0].plain)
        arguments = words[1:]
        first = arguments[0].text if arguments else ""
        self._takes |= may_evaluate and _takes_a_command(words)
        if may_evaluate and _SYSTEM_FOLDER.sub("", words[0].plain) == EVALUATES:
            self._dangers.add(EVALUATES)
        elif may_evaluate and name.startswith(MAKES_A_FILE_SYSTEM):
            self._dangers.add(MAKES_A_FILE_SYSTEM)
        elif name == "dd" and first.startswith("if=/dev/zero"):
            self._dangers.add(ZEROES)
        elif name == FORMATS and arguments:
            # Anywhere else it is more often a word or a function of its own, and
            # only a drive right after it counts
            is_first = _STARTS_WITH_FORMAT.match(self._command)
            drives = arguments if is_first else arguments[:1]
            if any(_DRIVE.fullmatch(word.text) for word in drives) or (
                is_first
                and any(
                    not (_is_known(word) or word.text[:2] == "--")
                    or first[:2] != "--"
                    or word.text.startswith("/dev/")
                    for word in arguments
                )
            ):
                self._dangers.add(FORMATS)
        elif name == "rm" and _deletes_the_disk(arguments, folder):
            self._dangers.add(DELETES_THE_DISK)


def _changed_folder(folder: Optional[str], words: Sequence[Word]) -> Optional[str]:
    """Return the folder after a 'cd' with these arguments, None if not known."""
    target = next((word for word in words if word.text[:1] != "-"), None)
    if target is None or UNKNOWN in target.pattern:
        return None
    if target.text.startswith("/"):
        return target.text
    return None if folder is None else f"{folder}/{target.text}"


def _deletes_the_disk(words: Sequence[Word], folder: Optional[str]) -> bool:
    """Tell whether an rm with these arguments deletes the root itself.

    Args:
        words: The arguments: options in any order and spelling, and targets. A
            target that holds a variable is left alone.
        folder: The folder it runs in, None if not known.

    Returns:
        bool: Whether it deletes folders and one of its targets is the root, by
        any path, or every entry of it.
    """
    recursive = False
    targets = []
    options_end = False
    for word in words:
        option = word.text
        if options_end or option[:1] != "-" or option == "-":
            targets.append(word.pattern)
        elif option == "--":
            options_end = True
        elif option.startswith("--"):
            # GNU rm takes any start of a long option
            recursive |= "--recursive".startswith(option)
        else:
            recursive |= "r" in option or "R" in option
    if words and words[0].text == "-rf" and targets[:1]:
        # In this one spelling any pattern at the root counts, as '/*.log'
        if targets[0].startswith("/*"):
            return True
    return recursive and any(_is_the_root(target, folder) for target in targets)


def _is_the_root(target: str, folder: Optional[str]) -> bool:
    """Tell whether a target is the root folder or every entry of it.

    Args:
        target: The target's pattern.
        folder: The folder a relative target starts from, None if not known.
    """
    if not target.startswith("/"):
        if folder is None or not target:
            return False
        target = f"{folder}/{target}"
    if UNKNOWN in target:
        return False
    path: List[str] = []
    for part in target.split("/"):
        if part == "..":
            path = path[:-1]
        elif part not in ("", "."):
            path.append(part)
    return not path or _EVERY_ENTRY.fullmatch(path[0]) is not None
