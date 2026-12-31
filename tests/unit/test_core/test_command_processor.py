"""Unit tests for CommandProcessor - the core command generation component of PANTHER.

Tests cover command processing, shell command creation, property detection,
and error handling using real PANTHER classes (no fake fallbacks).
"""

import shutil
import subprocess

import pytest

from panther.core.command_processor import ShellCommand
from panther.core.command_processor.core.interfaces import ICommandProcessor
from panther.core.command_processor.utils.shell_utils import (
    combine_shell_constructs,
    starts_function_definition,
)

pytestmark = [pytest.mark.command_generation]

BASH = shutil.which("bash")


# ---------------------------------------------------------------------------
# CommandProcessor initialization
# ---------------------------------------------------------------------------


class TestCommandProcessorInitialization:
    """Test CommandProcessor initialization and basic setup."""

    def test_command_processor_creation(self, real_command_processor):
        """Test creating a CommandProcessor instance."""
        assert real_command_processor is not None
        assert hasattr(real_command_processor, "logger")

    def test_command_processor_implements_interface(self, real_command_processor):
        """Test CommandProcessor implements ICommandProcessor."""
        assert isinstance(real_command_processor, ICommandProcessor)

    def test_command_processor_has_required_methods(self, real_command_processor):
        """Test CommandProcessor exposes the three ICommandProcessor methods."""
        assert callable(getattr(real_command_processor, "process_commands", None))
        assert callable(getattr(real_command_processor, "process_command_list", None))
        assert callable(
            getattr(real_command_processor, "detect_command_properties", None)
        )


# ---------------------------------------------------------------------------
# process_commands -- the main entry point
# ---------------------------------------------------------------------------


class TestProcessCommands:
    """Test CommandProcessor.process_commands() with real implementation.

    The real _process_run_cmd returns keys:
        working_dir, command_binary, command_args, environment, timeout

    The real process_command_list returns a list of ShellCommand.to_dict() dicts
    with keys: command, raw_command, shell_safe_command, executable, arguments,
    redirections, metadata.
    """

    def test_process_run_cmd_structure(self, real_command_processor):
        """process_commands extracts run_cmd with real key names."""
        commands = {
            "run_cmd": {
                "command_binary": "echo",
                "command_args": "hello world",
                "working_dir": "/tmp",
                "timeout": 30,
            }
        }

        result = real_command_processor.process_commands(commands)

        assert "run_cmd" in result
        run_cmd = result["run_cmd"]
        # Real _process_run_cmd returns these keys
        assert "command_binary" in run_cmd
        assert "command_args" in run_cmd
        assert run_cmd["working_dir"] == "/tmp"
        assert run_cmd["timeout"] == 30

    def test_process_run_cmd_with_environment(self, real_command_processor):
        """Environment variables are preserved through processing."""
        commands = {
            "run_cmd": {
                "command_binary": "./app",
                "command_args": "--verbose",
                "working_dir": "/app",
                "timeout": 120,
                "environment": {"DEBUG": "1", "PATH": "/usr/local/bin"},
            }
        }

        result = real_command_processor.process_commands(commands)
        assert result["run_cmd"]["environment"]["DEBUG"] == "1"
        assert result["run_cmd"]["environment"]["PATH"] == "/usr/local/bin"

    def test_process_run_cmd_empty(self, real_command_processor):
        """Empty/None run_cmd returns default structure."""
        commands = {"run_cmd": None}
        result = real_command_processor.process_commands(commands)

        run_cmd = result["run_cmd"]
        assert run_cmd["working_dir"] == ""
        assert run_cmd["command_args"] == [] or run_cmd["command_args"] == ""
        assert run_cmd["environment"] == {}
        assert run_cmd["timeout"] == 60

    def test_process_run_cmd_with_command_args_list(self, real_command_processor):
        """command_args can be a list; real processor joins them."""
        commands = {
            "run_cmd": {
                "command_binary": "python",
                "command_args": ["-m", "pytest", "--verbose"],
                "working_dir": ".",
                "timeout": 60,
            }
        }

        result = real_command_processor.process_commands(commands)
        # Real processor joins list args into a space-separated string
        args = result["run_cmd"]["command_args"]
        assert "-m" in args
        assert "pytest" in args
        assert "--verbose" in args

    def test_process_command_lists(self, real_command_processor):
        """Non-run_cmd entries are processed through process_command_list."""
        commands = {
            "run_cmd": {"command_binary": "main", "timeout": 60},
            "pre_run_cmds": ["mkdir -p /tmp/test", "cd /tmp/test"],
            "post_run_cmds": ["cleanup.sh"],
        }

        result = real_command_processor.process_commands(commands)

        assert "pre_run_cmds" in result
        assert "post_run_cmds" in result
        # process_command_list returns list of ShellCommand.to_dict() dicts
        assert isinstance(result["pre_run_cmds"], list)
        assert isinstance(result["post_run_cmds"], list)

        # Each processed command is a dict with 'command' key
        for cmd_dict in result["pre_run_cmds"]:
            assert isinstance(cmd_dict, dict)
            assert "command" in cmd_dict

    def test_process_empty_command_list(self, real_command_processor):
        """Empty command lists return empty lists."""
        commands = {
            "run_cmd": {"command_binary": "test", "timeout": 60},
            "pre_run_cmds": [],
        }

        result = real_command_processor.process_commands(commands)
        assert result["pre_run_cmds"] == []

    def test_process_commands_preserves_all_keys(self, real_command_processor):
        """All command type keys are present in the output."""
        commands = {
            "pre_compile_cmds": ["./configure", "make clean"],
            "compile_cmds": ["make -j4"],
            "post_compile_cmds": ["make install"],
            "run_cmd": {
                "command_binary": "./test_suite",
                "command_args": "--verbose --output=xml",
                "working_dir": "/build",
                "timeout": 300,
                "environment": {"TEST_ENV": "ci"},
            },
            "post_run_cmds": ["collect_artifacts.sh", "cleanup_temp.sh"],
        }

        result = real_command_processor.process_commands(commands)
        assert set(result.keys()) == set(commands.keys())

    def test_process_commands_with_target_format(self, real_command_processor):
        """target_format parameter is accepted (forwarded, no crash)."""
        commands = {"run_cmd": {"command_binary": "test_cmd", "timeout": 60}}

        for fmt in ["generic", "docker", "shell"]:
            result = real_command_processor.process_commands(commands, fmt)
            assert "run_cmd" in result


# ---------------------------------------------------------------------------
# process_command_list
# ---------------------------------------------------------------------------


class TestProcessCommandList:
    """Test CommandProcessor.process_command_list() in isolation."""

    def test_process_string_commands(self, real_command_processor):
        """String commands are converted to ShellCommand dicts."""
        cmds = ["echo hello", "ls -la"]
        result = real_command_processor.process_command_list(cmds)

        assert len(result) >= 1
        for item in result:
            assert isinstance(item, dict)
            assert "command" in item

    def test_process_empty_list(self, real_command_processor):
        """Empty input returns empty output."""
        assert real_command_processor.process_command_list([]) == []
        assert real_command_processor.process_command_list(None) == []

    def test_process_filters_empty_strings(self, real_command_processor):
        """Empty/blank strings are filtered out."""
        cmds = ["echo hello", "", "   ", "ls"]
        result = real_command_processor.process_command_list(cmds)

        # Only non-blank commands should remain
        commands = [d["command"] for d in result]
        for cmd in commands:
            assert cmd.strip() != ""

    def test_process_shell_command_objects(self, real_command_processor):
        """ShellCommand objects are accepted and converted to dicts."""
        shell_cmd = ShellCommand("echo from_object", validate=False)
        result = real_command_processor.process_command_list([shell_cmd])

        assert len(result) >= 1
        assert any("echo from_object" in d["command"] for d in result)

    def test_process_dict_commands(self, real_command_processor):
        """Dict commands with 'command' key are accepted."""
        cmds = [{"command": "echo from_dict"}]
        result = real_command_processor.process_command_list(cmds)

        assert len(result) >= 1
        assert any("echo from_dict" in d["command"] for d in result)


# ---------------------------------------------------------------------------
# ShellCommand -- real model tests
# ---------------------------------------------------------------------------


class TestShellCommand:
    """Test ShellCommand model with the real implementation."""

    def test_creation_from_string(self):
        """ShellCommand.from_string creates a valid instance."""
        cmd = ShellCommand.from_string("echo test")
        assert cmd.command is not None
        assert "echo" in cmd.command

    def test_creation_with_metadata(self):
        """ShellCommand accepts metadata kwargs."""
        cmd = ShellCommand(
            "python script.py",
            is_critical=True,
            timeout=120,
            validate=False,
        )
        assert cmd.metadata.is_critical is True
        assert cmd.metadata.timeout == 120

    def test_to_dict_structure(self):
        """to_dict returns the expected key structure."""
        cmd = ShellCommand("ls -la", validate=False)
        d = cmd.to_dict()

        assert "command" in d
        assert "raw_command" in d
        assert "shell_safe_command" in d
        assert "executable" in d
        assert "arguments" in d
        assert "redirections" in d
        assert "metadata" in d
        assert isinstance(d["metadata"], dict)
        assert "is_critical" in d["metadata"]

    def test_from_dict_roundtrip(self):
        """from_dict + to_dict roundtrip preserves command text."""
        original = ShellCommand("echo roundtrip", validate=False)
        d = original.to_dict()
        restored = ShellCommand.from_dict(d)

        assert restored.command == original.command

    def test_str_contains_command(self):
        """String representation contains the command text."""
        cmd = ShellCommand("echo hello", validate=False)
        assert "echo hello" in str(cmd)

    def test_repr_contains_command(self):
        """Repr contains the command text."""
        cmd = ShellCommand("echo hello", validate=False)
        assert "echo hello" in repr(cmd)

    def test_shell_safe_command(self):
        """shell_safe_command property returns a string."""
        cmd = ShellCommand("echo test", validate=False)
        safe = cmd.shell_safe_command
        assert isinstance(safe, str)
        assert "echo" in safe


# ---------------------------------------------------------------------------
# detect_command_properties
# ---------------------------------------------------------------------------


class TestDetectCommandProperties:
    """Test CommandProcessor.detect_command_properties()."""

    def test_single_line_is_not_multiline(self, real_command_processor):
        """Single-line command is not detected as multiline."""
        props = real_command_processor.detect_command_properties("echo hello")
        assert props["is_multiline"] is False

    def test_multiline_detection(self, real_command_processor):
        """Commands containing newlines are detected as multiline."""
        multi = "line1\nline2"
        props = real_command_processor.detect_command_properties(multi)
        assert props["is_multiline"] is True

    def test_function_definition_detection(self, real_command_processor):
        """Function definitions are detected."""
        func = "my_func() {\n  echo hello\n}"
        props = real_command_processor.detect_command_properties(func)
        assert props["is_function_definition"] is True

    def test_control_structure_detection(self, real_command_processor):
        """Control structures (if/for/while/case) are detected."""
        if_block = "if true; then\n  echo yes\nfi"
        props = real_command_processor.detect_command_properties(if_block)
        assert props["is_control_structure"] is True

    def test_for_loop_detection(self, real_command_processor):
        """For loop is detected as control structure."""
        for_loop = "for i in 1 2 3; do\n  echo $i\ndone"
        props = real_command_processor.detect_command_properties(for_loop)
        assert props["is_control_structure"] is True

    def test_simple_command_has_no_special_properties(self, real_command_processor):
        """Simple command has all properties False."""
        props = real_command_processor.detect_command_properties("ls -la")
        assert props["is_multiline"] is False
        assert props["is_function_definition"] is False
        assert props["is_control_structure"] is False


# ---------------------------------------------------------------------------
# combine_shell_constructs -- the real function
# ---------------------------------------------------------------------------


# Element lists and the commands they combine into. Each combined command is a
# whole command for bash.
WHOLE_CONSTRUCTS = [
    pytest.param(
        ["f() { :; }; f", "echo b", "echo c"],
        ["f() { :; }; f", "echo b", "echo c"],
        id="one-line-function-then-a-call",
    ),
    pytest.param(
        ["f() { :; } > /dev/null", "echo b"],
        ["f() { :; } > /dev/null", "echo b"],
        id="one-line-function-with-a-redirection",
    ),
    pytest.param(
        ["function f { :; }; f", "echo b"],
        ["function f { :; }; f", "echo b"],
        id="one-line-keyword-function-then-a-call",
    ),
    pytest.param(
        ["f() {", "echo ${X}", "echo b", "}", "echo c"],
        ["f() {\necho ${X}\necho b\n}", "echo c"],
        id="body-line-ending-in-an-expansion",
    ),
    pytest.param(
        ["f() {", "  { echo a; }", "  echo b", "}", "echo c"],
        ["f() {\n  { echo a; }\n  echo b\n}", "echo c"],
        id="group-inside-a-function",
    ),
    pytest.param(
        ["f() {", "  echo '}'", "  # not here }", "  echo b", "}; f", "echo c"],
        ["f() {\n  echo '}'\n  # not here }\n  echo b\n}; f", "echo c"],
        id="quoted-and-commented-brace",
    ),
    pytest.param(
        ["f() {", "cat <<EOF", "}", "EOF", "} > /dev/null", "echo c"],
        ["f() {\ncat <<EOF\n}\nEOF\n} > /dev/null", "echo c"],
        id="brace-in-a-here-document-of-several-elements",
    ),
    pytest.param(
        ["f() {", "  echo 'two", "}", "lines'", "}", "echo c"],
        ["f() {\n  echo 'two\n}\nlines'\n}", "echo c"],
        id="brace-in-a-quote-of-several-elements",
    ),
    pytest.param(
        ["foo()", "{(cd /)", "}", "echo c"],
        ["foo()\n{(cd /)\n}", "echo c"],
        id="brace-word-ended-by-a-parenthesis",
    ),
    pytest.param(
        ["f() {", "for i in 1 2; do", "echo $i", "done", "}", "echo c"],
        ["f() {\nfor i in 1 2; do\necho $i\ndone\n}", "echo c"],
        id="loop-inside-a-function",
    ),
    pytest.param(
        ["f() {", "echo {", "echo b", "}", "echo c"],
        ["f() {\necho {\necho b\n}", "echo c"],
        id="opening-brace-as-an-argument",
    ),
    pytest.param(
        ["f() {", "echo }", "echo b", "}", "echo c"],
        ["f() {\necho }\necho b\n}", "echo c"],
        id="closing-brace-as-an-argument",
    ),
    pytest.param(
        ["while a; do", '"$BIN" done', '"$BIN" for b', "done", "echo c"],
        ['while a; do\n"$BIN" done\n"$BIN" for b\ndone', "echo c"],
        id="keyword-after-a-quoted-command-name",
    ),
    pytest.param(
        ["while a; do", "cat <<'EOF'", "done", "EOF", "b", "done", "echo c"],
        ["while a; do\ncat <<'EOF'\ndone\nEOF\nb\ndone", "echo c"],
        id="keyword-in-a-here-document-with-a-quoted-delimiter",
    ),
    pytest.param(
        ["while read x; do", "echo done", "echo $x", "done < f", "echo c"],
        ["while read x; do\necho done\necho $x\ndone < f", "echo c"],
        id="while-with-done-as-an-argument",
    ),
    pytest.param(
        ["for i in 1 2; do", "echo DONE", "echo $i", "done | sort", "echo c"],
        ["for i in 1 2; do\necho DONE\necho $i\ndone | sort", "echo c"],
        id="for-with-done-as-an-argument",
    ),
    pytest.param(
        ["if true; then", "echo fi", "echo b", "fi; echo d", "echo c"],
        ["if true; then\necho fi\necho b\nfi; echo d", "echo c"],
        id="if-with-fi-as-an-argument",
    ),
    pytest.param(
        ["case $x in", "a) echo esac a;;", "b) echo b;;", "esac", "echo c"],
        ["case $x in\na) echo esac a;;\nb) echo b;;\nesac", "echo c"],
        id="case-with-esac-as-an-argument",
    ),
    pytest.param(
        ["while a; do", "for i in 1; do b; done", "c", "done;", "echo c"],
        ["while a; do\nfor i in 1; do b; done\nc\ndone;", "echo c"],
        id="one-line-loop-inside-a-loop",
    ),
    pytest.param(
        ["for i in 1; do", "while a; do", "b", "done", "c", "done", "echo c"],
        ["for i in 1; do\nwhile a; do\nb\ndone\nc\ndone", "echo c"],
        id="split-loop-inside-a-loop",
    ),
    pytest.param(
        ["while a; do", "until b; do", "c", "done", "d", "done", "echo c"],
        ["while a; do\nuntil b; do\nc\ndone\nd\ndone", "echo c"],
        id="until-loop-inside-a-loop",
    ),
    pytest.param(
        ["while a; do if b; then", "c", "fi", "d", "done", "echo c"],
        ["while a; do if b; then\nc\nfi\nd\ndone", "echo c"],
        id="if-opened-on-the-loops-line",
    ),
    pytest.param(
        ["if a; then", "b", "else if c; then", "d", "fi fi", "echo c"],
        ["if a; then\nb\nelse if c; then\nd\nfi fi", "echo c"],
        id="if-opened-after-else",
    ),
    pytest.param(
        ["for i in 1; do", "a", "done; for i in 2; do", "b", "done", "echo c"],
        ["for i in 1; do\na\ndone; for i in 2; do\nb\ndone", "echo c"],
        id="loop-opened-on-the-line-that-ends-one",
    ),
    pytest.param(
        ["while a; do sleep 1 & done", "echo c"],
        ["while a; do sleep 1 & done", "echo c"],
        id="loop-ended-after-a-background-command",
    ),
    pytest.param(
        ["while a; do", "case $x in", "done) b;;", "if|fi) c;;", "esac", "done", "d"],
        ["while a; do\ncase $x in\ndone) b;;\nif|fi) c;;\nesac\ndone", "d"],
        id="keywords-as-case-patterns",
    ),
    pytest.param(
        ["if a; then", "(case $y in a) b;; esac; if c; then d; fi)", "fi", "e"],
        ["if a; then\n(case $y in a) b;; esac; if c; then d; fi)\nfi", "e"],
        id="case-inside-a-subshell",
    ),
]

# Element lists that are one command for bash, its end in the last element.
ONE_CONSTRUCT = [
    pytest.param(
        ["while a; do", "echo $(date) done", "b", "done"],
        id="argument-after-a-substitution",
    ),
    pytest.param(
        ["while a; do", "echo $((i <<", "1)) for you", "b", "done"],
        id="argument-after-an-arithmetic-expansion",
    ),
    pytest.param(
        ["if a; then", "cat <(b) fi", "b", "fi"],
        id="argument-after-a-process-substitution",
    ),
    pytest.param(
        [
            "while a; do",
            "case $(b) in",
            "done) for i in 1; do c; done;;",
            "esac",
            "done",
        ],
        id="case-on-a-substitution",
    ),
    pytest.param(
        ["f() {", "export IP=${IP:-$(hostname -i)}", "b", "}"],
        id="default-value-from-a-substitution",
    ),
    pytest.param(
        ["f() {", "x=${x%;} a", "b", "}"],
        id="expansion-with-a-semicolon-before-an-argument",
    ),
    pytest.param(
        ["f() {", "echo ${x:-'}; }'} }", "b", "}"],
        id="quoted-brace-in-an-expansion",
    ),
    pytest.param(
        ["while a; do", 'x="$(for i in $(ls "$d"); do b; done)"', "c", "done"],
        id="substitution-with-a-loop-of-its-own",
    ),
    pytest.param(
        ["f() {", 'x="$(echo "b; }")" }', "b", "}"],
        id="quote-in-a-substitution-in-a-quote",
    ),
    pytest.param(
        ["while a; do", "x=$(", "b; done=1", "(c) )", "d", "done"],
        id="substitution-over-several-elements",
    ),
    pytest.param(
        ["while a; do", "x=$(case $y in (b) c;; esac; d) done", "e", "done"],
        id="case-in-a-substitution",
    ),
    pytest.param(
        ["f() {", "echo $'it\\'s; }' }", "b", "}"],
        id="dollar-quote-with-an-escaped-quote",
    ),
    pytest.param(
        ["f() {", 'echo "a$" "b$\'" \'; }\'', "b", "}"],
        id="dollar-before-a-closing-quote",
    ),
    pytest.param(
        ["while a; do", "x=`b; for i in 1; do c; done`", "d", "done"],
        id="loop-opened-and-closed-in-backquotes",
    ),
    pytest.param(
        ["if a; then", "x=`if b; then c; fi; d`", "e", "fi"],
        id="closing-word-in-backquotes",
    ),
    pytest.param(["f() {", "x=`echo \\`b; }; c\\``", "d", "}"], id="escaped-backquote"),
    pytest.param(
        ["while a; do", "x=(done failed)", "b", "done"], id="closing-word-in-an-array"
    ),
    pytest.param(
        ["if a; then", "x=(if then)", "b", "fi"], id="opening-word-in-an-array"
    ),
    pytest.param(
        ["f() {", "x=(a # it's )", "})", "b", "}"],
        id="brace-in-an-array-of-several-elements",
    ),
    pytest.param(
        ["while a; do", "[[ $x =~ ^(done|failed)$ ]] && b", "c", "done"],
        id="closing-word-in-a-regular-expression",
    ),
    pytest.param(
        ["while a; do", "[[ $x =~ (for|while) ]] && b", "c", "done"],
        id="opening-word-in-a-regular-expression",
    ),
    pytest.param(
        ["case $x in", "a) [[ $y =~ (esac) ]];;", "b) c;;", "esac"],
        id="esac-in-a-regular-expression",
    ),
    pytest.param(
        ["while a; do", "((i <<= 1))", "b", "done"], id="shift-in-an-arithmetic-command"
    ),
    pytest.param(
        ["f() {", "for ((i = 1 << 3; i; i--)) do g; done", "b", "}"],
        id="shift-in-an-arithmetic-loop",
    ),
    pytest.param(
        ["while a; do", "echo x >|done", "b", "done"],
        id="closing-word-as-a-clobbering-redirections-target",
    ),
    pytest.param(
        ["while a; do", "b; > done", "c", "done"],
        id="closing-word-as-a-leading-redirections-target",
    ),
    pytest.param(
        ["f() {", 'cat <<"END MARK"', "}", "END MARK", "b", "}"],
        id="here-document-with-a-blank-in-its-delimiter",
    ),
    pytest.param(
        ["f() {", "cat <<-A - <<\\B", "\t}", "\tA", "A }", "it's", "B", "c", "}"],
        id="two-here-documents-on-one-line",
    ),
    pytest.param(
        ["while a; do", "b", "done <<EOF | (", "for x", "EOF", "c )"],
        id="here-document-after-the-end",
    ),
    pytest.param(
        [
            "while a; do",
            "if ! while b; do c; done; then",
            "time -p for i in 1; do",
            "d",
            "done",
            "fi",
            "done",
        ],
        id="negated-and-timed-loops",
    ),
    pytest.param(
        ["while a; do", "for i do for done in 1; do", "b", "done; done", "c", "done"],
        id="loop-after-a-loops-variable",
    ),
    pytest.param(
        ["if a; then", "b", "elif if c; then d; fi; then", "e", "fi"],
        id="condition-after-elif",
    ),
    pytest.param(
        ["while a; do", "select x in b; do", "c", "done", "d", "done"],
        id="select-inside-a-loop",
    ),
    pytest.param(
        ["function f {", "{ a; }", "b", "}"], id="group-after-a-functions-name"
    ),
    pytest.param(
        ["case $x in", "a|esac) case in in in) b;; esac;;", "(esac) c;;", "esac"],
        id="esac-as-a-later-pattern",
    ),
    pytest.param(
        ["while a; do", "echo \\", "done", "b; do\\", "ne"],
        id="reserved-word-split-by-an-escaped-newline",
    ),
    pytest.param(["f() { a; }; echo 'x", "y'"], id="open-quote-after-the-first-end"),
    pytest.param(
        ["f() { g() { a; }", "b", "}"], id="nested-definition-opened-on-the-first-line"
    ),
    pytest.param(
        ["if a; then", "b", "fi; for i in 1; do", "c", "done"],
        id="loop-opened-after-the-end",
    ),
    pytest.param(
        ["while a; do", "b", "done | {", "c; { d; }", "}"],
        id="group-opened-after-the-end",
    ),
    pytest.param(
        ["f() {", "a", "}; case $x in", "b) c;;", "esac"],
        id="case-opened-after-the-end",
    ),
    pytest.param(
        ["for i in 1; do", "a", "done | (", "b", ")"],
        id="subshell-opened-after-the-end",
    ),
    pytest.param(
        [
            "while a; do",
            "b",
            "done; if c; then",
            "while d; do",
            "if e; then f; fi",
            "done",
            "fi",
        ],
        id="own-kind-inside-what-opens-after-the-end",
    ),
    pytest.param(
        ["while a; do", "b", "done |", "# c", "sort"], id="pipe-at-the-end-of-a-line"
    ),
    pytest.param(
        ["if a; then", "b", "fi > f &&", "c ||", "d"], id="and-at-the-end-of-a-line"
    ),
    pytest.param(
        ["while a; do", "for ((;;)) do for i in 1; do b; done; done", "c", "done"],
        id="loop-after-an-arithmetic-loops-parentheses",
    ),
    pytest.param(
        ["while a; do", "select done do for i in 1; do b; done; done", "c", "done"],
        id="loop-after-a-selects-variable",
    ),
    pytest.param(
        ["while a; do", "b <<< done", "c", "done"], id="closing-word-as-a-here-string"
    ),
    pytest.param(
        ["f() {\n echo a }", "b", "}"],
        id="brace-argument-ending-a-first-element-of-two-lines",
    ),
    pytest.param(
        ["while a; do", "b; \\", " done"], id="closing-word-after-an-escaped-newline"
    ),
    pytest.param(["while a; do", "b", "done \\"], id="escaped-newline-after-the-end"),
    pytest.param(
        ["while a; do", "b", "done | (", "while c; do", "d; done", ")"],
        id="own-kind-in-a-subshell-opened-after-the-end",
    ),
    pytest.param(
        ["while read l; do", "[[ $l =~ ^(#|$) ]] && continue", "b", "done"],
        id="number-sign-first-in-a-regular-expressions-group",
    ),
    pytest.param(
        ["f() {", "[[ $l =~ ^(a|b)#(.*)$ ]] || b", "}"],
        id="number-sign-after-a-regular-expressions-group",
    ),
    pytest.param(
        ["if [[ $l =~ ^a(#.*)?$ ]]; then", "b", "fi"],
        id="number-sign-in-an-optional-group",
    ),
    pytest.param(
        ["while a; do", "[[ $l =~ a|# ]] && b", "done"],
        id="number-sign-after-a-regular-expressions-bar",
    ),
    pytest.param(
        ["while a; do", "[[ -n $x && # ]] it's", "-n $y ]]", "done"],
        id="comment-in-a-test",
    ),
    pytest.param(
        ["if a; then", "b", "fi && ((x++))"], id="arithmetic-command-after-and"
    ),
    pytest.param(
        ["while a; do", "b", "done || ((n--)) # c"], id="arithmetic-command-after-or"
    ),
    pytest.param(
        ["f() { a; }; g()", "# c", "{", "b", "}"],
        id="function-header-after-the-end",
    ),
    pytest.param(
        ["f() {", "a", "}; function g", "{", "b", "}"],
        id="keyword-function-header-after-the-end",
    ),
    pytest.param(
        ["f() {", "a", "}; function g ( )", "(b)"],
        id="header-with-a-subshell-body-after-the-end",
    ),
    pytest.param(
        ["f() {", "a[1<<2]=x", "a[b[1] << 2]+=c", "b", "}"],
        id="shift-in-an-arrays-subscript",
    ),
    pytest.param(
        ["while a; do", "echo a[1", "[[ b && c[1 ]]", "d", "done"],
        id="open-bracket-that-starts-no-subscript",
    ),
    pytest.param(
        ["case $x in", "a[1) b;;", "*) c;;", "esac"], id="open-bracket-in-a-pattern"
    ),
    pytest.param(
        ["while a; do", "(b)# it's", "done"], id="comment-that-touches-a-parenthesis"
    ),
    pytest.param(
        ["while a; do", "echo $[1 << 2] $[a[1] << 2]", "b", "done"],
        id="shift-in-an-old-arithmetic-expansion",
    ),
    pytest.param(
        ["while a; do", "Select 1", "Time for x", "DONE", "b", "done"],
        id="reserved-words-with-capitals",
    ),
    pytest.param(
        ["while a; do", "x=(a#b) done", "b", "done"],
        id="number-sign-inside-an-arrays-word",
    ),
    pytest.param(
        ["while a; do", "cat <<E", "\tE", "done", "E", "b", "done"],
        id="indented-delimiter-that-ends-nothing",
    ),
    pytest.param(
        ["if a; then", "b", "else if c; then d; fi", "e", "fi"],
        id="one-line-if-after-else",
    ),
    pytest.param(
        ["if a; then if b; then c; fi", "d", "fi"], id="one-line-if-after-then"
    ),
    pytest.param(
        ["while a; do", "x=$(a # it's", ")", "b", "done"],
        id="comment-in-a-substitution",
    ),
]
# The same, in words that bash knows from version 4 on or with an option set,
# so that not every bash can check them.
ONE_CONSTRUCT_IN_BASH_4 = [
    pytest.param(
        ["while a; do", "case $x in", "a) b;&", "done) c;;", "esac", "done"],
        id="fall-through-arm",
    ),
    pytest.param(["f() {", "coproc { a; }", "b", "}"], id="coprocess-group"),
    pytest.param(
        ["while a; do", "coproc N while b; do", "c", "done", "d", "done"],
        id="named-coprocess-loop",
    ),
    pytest.param(
        ["while a; do", "ls @(done|fi) c", "d", "done"], id="extended-pattern"
    ),
    pytest.param(["while a; do", "b &>> done", "c", "done"], id="append-both-outputs"),
    pytest.param(
        ["while a; do", "case $x in a) b;;& done) c;;& esac", "done"],
        id="arms-that-test-on",
    ),
    pytest.param(
        ["while a; do", "ls !(done|fi) c", "d", "done"], id="pattern-for-all-others"
    ),
    pytest.param(
        ["while a; do", "ls ?(done|fi) c", "d", "done"], id="pattern-for-one-at-most"
    ),
    pytest.param(
        ["while a; do", "ls *(done|fi) c", "d", "done"], id="pattern-for-any-number"
    ),
    pytest.param(
        ["while a; do", "ls +(done|fi) c", "d", "done"], id="pattern-for-one-or-more"
    ),
    pytest.param(
        ["while a; do", "b", "done |&", "c"], id="pipe-of-both-outputs-at-the-end"
    ),
    pytest.param(["f() {", "a", "[[ -n $x ]] }"], id="closing-brace-after-a-test"),
]


class TestCombineShellConstructs:
    """Test combine_shell_constructs with real implementation.

    The real function combines consecutive list elements that form a
    single shell construct (while/for/if blocks, function definitions).
    """

    def test_empty_input(self):
        """Empty list returns empty list."""
        assert combine_shell_constructs([]) == []

    def test_single_simple_command(self):
        """Single non-construct command passes through unchanged."""
        result = combine_shell_constructs(["echo hello"])
        assert len(result) == 1
        # Result may be a string or ShellCommand
        cmd_text = result[0] if isinstance(result[0], str) else result[0].command
        assert "echo hello" in cmd_text

    def test_combines_for_loop(self):
        """Split for-loop elements are combined into one multiline command."""
        cmds = ["for i in 1 2 3; do", "echo $i", "done"]
        result = combine_shell_constructs(cmds)

        # The three elements should be combined into one
        assert len(result) < len(cmds)
        combined = result[0] if isinstance(result[0], str) else result[0].command
        assert "for" in combined
        assert "done" in combined

    def test_combines_while_loop(self):
        """Split while-loop elements are combined."""
        cmds = ["while true; do", "echo running", "done"]
        result = combine_shell_constructs(cmds)

        assert len(result) < len(cmds)
        combined = result[0] if isinstance(result[0], str) else result[0].command
        assert "while" in combined
        assert "done" in combined

    def test_combines_if_block(self):
        """Split if/fi block is combined."""
        cmds = ["if true; then", "echo yes", "fi"]
        result = combine_shell_constructs(cmds)

        assert len(result) < len(cmds)
        combined = result[0] if isinstance(result[0], str) else result[0].command
        assert "if" in combined
        assert "fi" in combined

    def test_standalone_commands_not_combined(self):
        """Non-construct commands are kept as separate elements."""
        cmds = ["echo one", "echo two", "echo three"]
        result = combine_shell_constructs(cmds)

        assert len(result) == 3

    def test_invalid_input_returns_empty(self):
        """None or non-list input returns empty list."""
        assert combine_shell_constructs(None) == []
        assert combine_shell_constructs("not a list") == []

    def test_shell_command_objects_accepted(self):
        """ShellCommand objects are accepted as input."""
        cmds = [
            ShellCommand("echo standalone", validate=False),
        ]
        result = combine_shell_constructs(cmds)
        assert len(result) >= 1

    def test_the_word_function_inside_a_command_opens_no_function(self):
        """'function ' after a command's first word does not start a function."""
        result = combine_shell_constructs(["echo 'testing function x'", "echo b"])

        assert len(result) == 2

    def test_a_here_document_body_opens_no_function(self):
        """A here-document's lines are not read as a function's header."""
        write = "cat > /tmp/script << 'EOF'\nskip function foo\ng() {\nEOF"

        result = combine_shell_constructs([write, "echo b"])

        assert len(result) == 2

    def test_a_split_function_definition_is_still_combined(
        self, real_command_processor
    ):
        """A definition whose header opens the first element is one command."""
        cmds = ["ip_to_hex() {", '  echo "$1";', "}", "echo b"]

        result = combine_shell_constructs(cmds)
        processed = real_command_processor.process_command_list(cmds)

        assert len(result) == 2
        assert [entry["metadata"]["is_function_definition"] for entry in processed] == [
            True,
            False,
        ]

    def test_a_header_whose_brace_is_the_next_element_is_combined(self):
        """'name()' alone on a first line opens the function its '{' starts."""
        cmds = ["my_func()", "{", "  echo hi", "}", "my_func"]

        result = combine_shell_constructs(cmds)

        assert len(result) == 2

    def test_a_header_whose_brace_is_its_next_line_is_combined(self):
        """'name()' with '{' on the element's next line opens the function."""
        result = combine_shell_constructs(["foo()\n{", "  echo", "}", "echo c"])

        assert result == ["foo()\n{\n  echo\n}", "echo c"]

    @pytest.mark.parametrize(
        "cmds",
        [
            pytest.param(
                ["foo()", "# c", "{", "  echo", "}", "echo z"], id="comment-element"
            ),
            pytest.param(
                ["foo()\n# c\n{", "  echo", "}", "echo z"], id="comment-line-in-element"
            ),
            pytest.param(
                ["foo()\n\n  # c\n{", "  echo", "}", "echo z"],
                id="blank-and-comment-lines",
            ),
            pytest.param(
                ["foo()\n# c", "{", "  echo", "}", "echo z"],
                id="comment-line-then-brace-element",
            ),
            pytest.param(
                ["foo()", "\n# c\n", "  # d", "{", "  echo", "}", "echo z"],
                id="comment-elements",
            ),
        ],
    )
    def test_comment_and_blank_lines_before_the_brace_are_skipped(self, cmds):
        """Blank and comment lines between 'name()' and '{' stay in its definition."""
        result = combine_shell_constructs(cmds)

        assert result == ["\n".join(cmds[:-1]), "echo z"]

    def test_a_definition_split_by_a_comment_is_one_function(
        self, real_command_processor
    ):
        """The combined definition is processed as one function definition."""
        cmds = ["foo()", "# c", "{", "echo", "}", "echo z"]

        processed = real_command_processor.process_command_list(cmds)

        assert [entry["command"] for entry in processed] == [
            "foo()\n# c\n{\necho\n}",
            "echo z",
        ]
        assert processed[0]["metadata"]["is_function_definition"] is True

    @pytest.mark.parametrize(
        "cmds",
        [
            pytest.param(["foo()", "  {", "  echo", "}", "echo z"], id="next-element"),
            pytest.param(["foo()\n  {", "  echo", "}", "echo z"], id="next-line"),
            pytest.param(["foo()\n\n{", "  echo", "}", "echo z"], id="after-a-blank"),
            pytest.param(
                ["function foo", "{", "  echo", "}", "echo z"], id="keyword-header"
            ),
        ],
    )
    def test_an_indented_brace_after_a_bare_header_is_combined(self, cmds):
        """Blanks before the '{' do not keep it from opening the function."""
        result = combine_shell_constructs(cmds)

        assert result == ["\n".join(cmds[:-1]), "echo z"]

    @pytest.mark.parametrize(("cmds", "expected"), WHOLE_CONSTRUCTS)
    def test_a_construct_ends_where_bash_ends_it(self, cmds, expected):
        """Only its own closing brace or keyword ends a construct.

        The brace or keyword does not count in a quote, a comment, a
        here-document, an expansion or an argument, and an inner construct's
        does not end the outer one.
        """
        assert combine_shell_constructs(cmds) == expected

    @pytest.mark.parametrize("cmds", [*ONE_CONSTRUCT, *ONE_CONSTRUCT_IN_BASH_4])
    def test_what_is_inside_a_word_ends_and_opens_nothing(self, cmds):
        """The construct takes every element up to its end, and none after it.

        A word is read whole, with its quotes and expansions, and only where a
        command starts is it a reserved word.
        """
        assert combine_shell_constructs([*cmds, "z"]) == ["\n".join(cmds), "z"]

    @pytest.mark.skipif(BASH is None, reason="bash checks the combined commands")
    @pytest.mark.parametrize(
        "cmds",
        [pytest.param(case.values[0], id=case.id) for case in WHOLE_CONSTRUCTS]
        + ONE_CONSTRUCT,
    )
    def test_bash_accepts_each_combined_command(self, cmds):
        """Each command of the result parses on its own under 'bash -n'.

        Only the grammar is checked, with a newline after the command: without
        one, bash 4.4 and later refuse a text that ends in a backslash. A run
        gives no such newline, so there every bash refuses a construct whose last
        line ends in a lone backslash, also when it was written so.
        """
        for command in combine_shell_constructs(cmds):
            checked = subprocess.run(
                [BASH, "-n", "-c", f"{command}\n"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert checked.returncode == 0, (command, checked.stderr)

    @pytest.mark.parametrize(
        "cmds",
        [
            pytest.param(["f() {", "echo ${X}", "echo b"], id="function"),
            pytest.param(["while a; do", "echo done", "echo b"], id="while"),
            pytest.param(["if a; then", "if b; then", "c", "fi"], id="inner-if-only"),
        ],
    )
    def test_a_construct_that_never_ends_stays_one_command(self, cmds):
        """With its own end missing, every later element joins the construct."""
        assert combine_shell_constructs(cmds) == ["\n".join(cmds)]

    @pytest.mark.parametrize(
        "construct",
        [
            pytest.param(["f() { echo a }"], id="no-semicolon-before-the-brace"),
            pytest.param(["f() {echo a; }"], id="brace-in-a-word"),
            pytest.param(["f() {echo a", "b", "}"], id="split-with-a-brace-in-a-word"),
            pytest.param(["f() { echo a };"], id="a-semicolon-after-the-brace"),
            pytest.param(["f() {", "if a; then", "}"], id="if-left-open-inside"),
            pytest.param(["f() {", "(a", "}"], id="parenthesis-left-open-inside"),
            pytest.param(["while a; do", "b;;", "done"], id="arm-end-outside-a-case"),
            pytest.param(["while a; do", "b", "done; fi"], id="closing-word-too-many"),
            pytest.param(["f() { echo a}"], id="brace-at-the-end-of-an-argument"),
            pytest.param(["f() { echo $(echo {) }"], id="brace-in-a-substitution"),
            pytest.param(
                [" While a; do", "for i in 1; do", "b", "done", "c", "done"],
                id="capital-in-the-first-word",
            ),
        ],
    )
    def test_a_construct_bash_refuses_takes_no_other_command(self, construct):
        """A slip in a construct leaves the commands after it apart."""
        cmds = [*construct, "echo b", "echo c"]

        assert combine_shell_constructs(cmds) == [
            "\n".join(construct),
            "echo b",
            "echo c",
        ]

    @pytest.mark.parametrize(
        "cmds",
        [
            pytest.param(["f() {\n echo }\n echo b", "}", "echo c"], id="lines"),
            pytest.param(["f() { echo }; a", "b; }", "echo c"], id="one-line"),
        ],
    )
    def test_a_brace_argument_in_the_first_element_ends_nothing(self, cmds):
        """A '}' argument beside the opening '{' does not close the function."""
        assert combine_shell_constructs(cmds) == ["\n".join(cmds[:-1]), "echo c"]

    def test_the_function_description_keeps_the_names_case(self):
        """Bash function names are case sensitive, so the name is not lowercased."""
        parts = ["MyFunc() {", "  echo", "}"]

        result = combine_shell_constructs(
            [ShellCommand.from_string(part) for part in parts]
        )

        assert [command.metadata.description for command in result] == [
            "Function: MyFunc"
        ]

    def test_a_one_element_definition_keeps_its_function_description(self):
        """A whole definition whose '{' is on its second line is a function."""
        definition = ShellCommand.from_string("foo()\n{\n  echo\n}")

        result = combine_shell_constructs([definition, "echo c"])

        assert result[0].metadata.description == "Function: foo"
        assert result[1] == "echo c"

    @pytest.mark.parametrize(
        ("cmds", "count"),
        [
            pytest.param(["foo()", "echo b", "echo c"], 3, id="bare-header"),
            pytest.param(
                ["self._configure_profiling()", "echo b"], 2, id="dotted-call"
            ),
            pytest.param(["foo()\necho b", "echo c"], 2, id="next-line-no-brace"),
            pytest.param(["foo()", "# c", "echo b"], 3, id="comment-then-command"),
            pytest.param(["foo()\n# c", "echo b"], 2, id="comment-line-then-command"),
            pytest.param(["foo()", "# c"], 2, id="only-comments-after"),
            pytest.param(["function foo", "echo b"], 2, id="keyword-header"),
            pytest.param(
                ["function foo()", "echo b", "echo c"],
                3,
                id="keyword-header-parentheses",
            ),
            pytest.param(["foo()", "{echo a", "echo b"], 3, id="brace-in-a-word"),
            pytest.param(["foo()", "{a,b}", "echo b"], 3, id="brace-expansion"),
        ],
    )
    def test_a_bare_header_not_followed_by_a_brace_joins_nothing(self, cmds, count):
        """A header with no '{' word after it stays alone and joins nothing.

        bash reads a lone 'name()' or 'function name' as an incomplete
        definition, so it is not a command; keeping it apart keeps the commands
        after it apart too.
        """
        result = combine_shell_constructs(cmds)

        assert len(result) == count

    def test_a_bare_header_as_the_last_element_is_returned_as_given(self):
        """With nothing after it, 'name()' is not rebuilt as an open construct."""
        command = ShellCommand.from_string("foo()")

        result = combine_shell_constructs([command])

        assert len(result) == 1
        assert result[0] is command

    def test_a_name_with_a_leading_digit_is_not_combined(self):
        """The header pattern refuses a leading digit, which bash accepts.

        Such a split definition runs line by line; changing the accepted
        names must be deliberate.
        """
        result = combine_shell_constructs(["1f() {", "  echo", "}", "echo b"])

        assert len(result) == 4

    def test_an_upper_case_function_keyword_opens_no_function(self):
        """The header match is case sensitive, as bash's keyword is."""
        result = combine_shell_constructs(["FUNCTION x {", "echo b"])

        assert len(result) == 2

    def test_a_lone_function_keyword_line_is_not_a_definition(self):
        """'function NAME' with no '{' does not make a function definition."""
        assert ShellCommand("function foo").metadata.is_function_definition is False

    def test_a_header_after_a_comment_line_is_not_a_definition(self):
        """Only the first line is read, so a comment line first hides a header."""
        command = "# helper\nf() {\n  :\n}"

        assert starts_function_definition(command) is False
        assert ShellCommand(command).metadata.is_function_definition is False

    def test_the_function_description_names_a_keyword_function(self):
        """A tab after 'function' still gives the bare name."""
        parts = ["function\tfoo {", "  echo", "}"]

        result = combine_shell_constructs(
            [ShellCommand.from_string(part) for part in parts]
        )

        assert [command.metadata.description for command in result] == ["Function: foo"]

    def test_the_function_description_skips_leading_blank_lines(self):
        """An opener with leading blank lines keeps its function's name."""
        result = combine_shell_constructs(
            [
                "\n\nfoo() {",
                ShellCommand.from_string("  echo"),
                ShellCommand.from_string("}"),
            ]
        )

        assert [command.metadata.description for command in result] == ["Function: foo"]


# ---------------------------------------------------------------------------
# The critical flag of a combined construct
# ---------------------------------------------------------------------------


class TestACombinedConstructKeepsTheCriticalFlag:
    """A construct rebuilt from ShellCommands is critical when its first part is."""

    @pytest.mark.parametrize(
        "parts",
        [
            pytest.param(["ip_to_hex() {", '  echo "$1";', "}"], id="function"),
            pytest.param(["if true; then\n  echo a\nfi"], id="one-element-if"),
            pytest.param(["f() {", "  echo a"], id="unfinished-function"),
        ],
    )
    @pytest.mark.parametrize("is_critical", [False, True])
    def test_the_combined_command_has_its_parts_flag(
        self, real_command_processor, parts, is_critical
    ):
        cmds = [
            ShellCommand.from_string(part, is_critical=is_critical) for part in parts
        ]

        processed = real_command_processor.process_command_list(cmds)

        assert len(processed) == 1
        assert processed[0]["metadata"]["is_critical"] is is_critical


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestCommandProcessorErrorHandling:
    """Test error handling in command processing."""

    def test_non_dict_input_raises(self, real_command_processor):
        """process_commands raises on non-dict input."""
        with pytest.raises(Exception):
            real_command_processor.process_commands("not a dict")

    def test_non_dict_run_cmd_raises(self, real_command_processor):
        """run_cmd that is not a dict (and not None) raises."""
        with pytest.raises(Exception):
            real_command_processor.process_commands({"run_cmd": "bad"})

    def test_empty_dict_does_not_crash(self, real_command_processor):
        """Empty dict is accepted (warning logged, no crash)."""
        result = real_command_processor.process_commands({})
        assert isinstance(result, dict)
        assert len(result) == 0

    def test_none_command_list_entry_filtered(self, real_command_processor):
        """None entries in command lists are gracefully filtered."""
        cmds = ["echo good", None, "echo also_good"]
        result = real_command_processor.process_command_list(cmds)
        # None should be filtered; only real commands remain
        assert all(isinstance(d, dict) for d in result)


# ---------------------------------------------------------------------------
# Performance / scale
# ---------------------------------------------------------------------------


class TestCommandProcessorPerformance:
    """Test command processor with larger inputs."""

    def test_large_command_list_processing(self, real_command_processor):
        """Processing 100 commands completes without error."""
        commands = {
            "run_cmd": {"command_binary": "main_app", "timeout": 60},
            "pre_run_cmds": [f"setup_step_{i}" for i in range(100)],
            "post_run_cmds": [f"cleanup_step_{i}" for i in range(50)],
        }

        result = real_command_processor.process_commands(commands)

        # All pre_run and post_run commands should be processed
        assert len(result["pre_run_cmds"]) > 0
        assert len(result["post_run_cmds"]) > 0

    def test_repeated_processing_is_stable(self, real_command_processor):
        """Processing the same structure multiple times gives consistent results."""
        commands = {
            "run_cmd": {"command_binary": "test_cmd", "timeout": 60},
            "pre_run_cmds": ["echo step1", "echo step2"],
        }

        results = []
        for _ in range(5):
            results.append(real_command_processor.process_commands(commands))

        # All runs should produce the same structure
        for r in results:
            assert set(r.keys()) == {"run_cmd", "pre_run_cmds"}
            assert r["run_cmd"]["timeout"] == 60


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
