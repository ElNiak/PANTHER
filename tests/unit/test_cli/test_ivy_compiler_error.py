"""The JSON of a failed ``panther ivy compile`` or ``test`` names the error."""

import json
import time
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from panther.cli.commands.ivy import ivy
from panther.cli.commands.ivy_compiler_error import first_compiler_error
from panther.plugins.services.testers.panther_ivy.api.types import ExecutionResult

#: What a C++ compiler goes on to say after an error: 14 warnings, with their source.
_WARNINGS = "".join(
    f"t.cpp:{line}:5: warning: unused variable 'v{line}' [-Wunused-variable]\n"
    f"   {line} |     int v{line};\n"
    "      |         ^~~\n"
    for line in range(100, 114)
)

#: The compiler's command line as ivyc prints it, before what the variables add.
_COMMAND = "g++ -Wno-parentheses-equality -std=c++11 -I /ivy -o t t.cpp -lz3 -pthread"

_CLANG_IN_A_HEADER = """\
In file included from t.cpp:12:
/model/quic_ser_deser.h:4:2: error: planted in a header
    4 | #error planted in a header
      |  ^
"""
_GCC_IN_A_HEADER = """\
In file included from /model/first.h:3,
                 from t.cpp:12:
/model/quic_ser_deser.h:4:2: error: #error planted in a header
    4 | #error planted in a header
      |  ^~~~~
"""
_CLANG_IN_A_MACRO = """\
t.cpp:4:30: error: no member named 'nope' in 'S'
    4 | int main(){ S s; BAD(s); }
      |                  ^~~~~~
t.cpp:2:20: note: expanded from macro 'BAD'
    2 | #define BAD(x) (x).nope()
      |                ~~~ ^
"""
_GCC_IN_A_TEMPLATE = """\
t.cpp: In instantiation of 'int len(T) [with T = int]':
t.cpp:4:48:   required from here
    4 | int main(){ return len(3); }
      |                    ~~~^~~
t.cpp:1:42: error: request for member 'size' in 't', which is of type 'int'
    1 | template<class T> int len(T t){ return t.size(); }
      |                                        ~~^~~~
"""
_CLANG_IN_COLOUR = (
    "\x1b[1m/a b/h.h:4:2: \x1b[0m\x1b[0;1;31merror: \x1b[0m\x1b[1mplanted\x1b[0m\n"
)
_GCC_IN_COLOUR = (
    "\x1b[01m\x1b[Kh.h:4:2:\x1b[m\x1b[K \x1b[01;31m\x1b[Kerror: \x1b[m\x1b[K"
    "'\x1b[01m\x1b[Kx\x1b[m\x1b[K' is odd"
    " [\x1b]8;;https://gcc.gnu.org/x\x07-Wodd\x1b]8;;\x07]\r\n"
)
_APPLE_UNDEFINED = """\
Undefined symbols for architecture arm64:
  "bar()", referenced from:
      _main in t-4c5f15.o
ld: symbol(s) not found for architecture arm64
clang++: error: linker command failed with exit code 1 (use -v to see invocation)
"""
_GNU_UNDEFINED = """\
/usr/bin/ld: warning: x.o: missing .note.GNU-stack section, not found in t.o
/usr/bin/ld: /tmp/ccX1.o: in function `main':
t.cpp:(.text+0x9): undefined reference to `bar()'
t.cpp:(.text+0x12): undefined reference to `foo()'
collect2: error: ld returned 1 exit status
"""
_GNU_NO_LIBRARY = """\
/usr/bin/ld: skipping incompatible /lib/libz3.so when searching for -lz3
/usr/bin/ld: cannot find -lz3: No such file or directory
collect2: error: ld returned 1 exit status
"""


def _report(stderr, stdout="", command="compile", exit_code=1):
    """Return the JSON of a command whose compile phase ends as told."""
    with patch("panther.cli.commands.ivy.IvyExecutor") as executor_class:
        executor = executor_class.return_value
        executor.get_base_path.return_value = "/models"
        executor.failed_phase = "compile" if exit_code else None
        ended = ExecutionResult(exit_code, stdout, stderr, "host")
        executor.execute_compile.return_value = ended
        executor.execute_test.return_value = ended
        runner = CliRunner()
        with runner.isolated_filesystem():
            with open("t.ivy", "w") as model:
                model.write("#lang ivy1.7\n")
            result = runner.invoke(ivy, [command, "t.ivy", "--protocol", "quic"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _place(error):
    """Return the file, the line and the column of an error."""
    return error["file"], error["line"], error["column"]


@pytest.mark.parametrize("command", ["compile", "test"])
class TestTheKey:
    """``compiler_error`` is there when a C++ error is, beside the keys of before."""

    def test_warnings_after_the_error_do_not_hide_it(self, command):
        """The last lines of the output do not show it."""
        report = _report(_CLANG_IN_A_HEADER + _WARNINGS, _COMMAND, command)
        assert "planted" not in report["last_output"]
        assert report["compiler_error"] == {
            "file": "/model/quic_ser_deser.h",
            "line": 4,
            "column": 2,
            "message": "planted in a header",
        }

    def test_the_other_keys_say_what_they_said(self, command):
        """A C++ error is no diagnostic, so ``last_output`` stays."""
        report = _report(_CLANG_IN_A_HEADER, _COMMAND, command)
        key = "diagnostics" if command == "compile" else "compile_diagnostics"
        assert report[key] == []
        assert report["last_output"] == _CLANG_IN_A_HEADER.rstrip()
        assert report["status"] == ("error" if command == "compile" else "failure")

    def test_a_line_that_is_read_as_a_diagnostic_does_not_hide_it(self, command):
        """Some lines that ivyc prints name a place in the model and are no errors."""
        said = "x.ivy: line 5: something about it\n"
        report = _report(_CLANG_IN_A_HEADER, said, command)
        assert "last_output" not in report
        assert report["compiler_error"]["line"] == 4

    def test_a_compile_that_works_has_no_such_key(self, command):
        """What the compiler or the test printed then is no reason for a failure."""
        report = _report(_CLANG_IN_A_HEADER, "test_completed", command, exit_code=0)
        assert "compiler_error" not in report

    def test_an_error_of_ivys_parser_is_named(self, command):
        """It is no diagnostic, and ``last_output`` stays as it was."""
        said = "x.ivy(435): error: redefining byte (from /m/y.ivy: line 3)\n"
        after = "".join(f"line {number}\n" for number in range(20))
        report = _report("", said + after, command)
        key = "diagnostics" if command == "compile" else "compile_diagnostics"
        assert report[key] == []
        assert report["last_output"] == "\n".join(after.splitlines()[-10:])
        assert report["compiler_error"] == {
            "file": "x.ivy",
            "line": 435,
            "column": None,
            "message": "redefining byte (from /m/y.ivy: line 3)",
        }

    @pytest.mark.parametrize(
        "said",
        [
            "error: x.ivy: line 10: oops",
            "x.ivy: line 10: error: oops",
            "x.ivy(435): warning: odd",
            "reading x.ivy(435)",
            "x.ivy: error: oops",
            "error: oops",
            "sh: g++: command not found",
            "docker: Error response from daemon: no such image",
            "",
        ],
    )
    def test_a_failure_of_another_kind_has_no_such_key(self, command, said):
        """An error of Ivy, the shell or Docker is not the C++ compiler's."""
        assert "compiler_error" not in _report(said, said, command)


class TestWhichErrorIsNamed:
    """The first error with its place, in the forms of clang and gcc."""

    @pytest.mark.parametrize(
        ("printed", "place", "message"),
        [
            (_CLANG_IN_A_HEADER, ("/model/quic_ser_deser.h", 4, 2), "planted in a"),
            (_GCC_IN_A_HEADER, ("/model/quic_ser_deser.h", 4, 2), "#error planted"),
            (_CLANG_IN_A_MACRO, ("t.cpp", 4, 30), "no member named 'nope' in 'S'"),
            (_GCC_IN_A_TEMPLATE, ("t.cpp", 1, 42), "request for member 'size'"),
            (_CLANG_IN_COLOUR, ("/a b/h.h", 4, 2), "planted"),
            (_GCC_IN_COLOUR, ("h.h", 4, 2), "'x' is odd [-Wodd]"),
            ("t.cpp:7: error: no column", ("t.cpp", 7, None), "no column"),
            (
                "t.cpp:123456789:13948: error: far down",
                ("t.cpp", 123456789, 13948),
                "far down",
            ),
            (
                "/tmp/c.s: Assembler messages:\n"
                "/tmp/c.s:9: Warning: odd\n"
                "/tmp/c.s:12: Error: no such instruction: `vx'",
                ("/tmp/c.s", 12, None),
                "no such instruction: `vx'",
            ),
            (
                "t.cpp:3:10: fatal error: 'no.h' file not found",
                ("t.cpp", 3, 10),
                "'no.h' file not found",
            ),
            (
                "t.cpp:3:1: internal compiler error: Segmentation fault",
                ("t.cpp", 3, 1),
                "Segmentation fault",
            ),
            (
                "t.cpp:3:1: sorry, unimplemented: such a list",
                ("t.cpp", 3, 1),
                "such a list",
            ),
            (
                "/a b/order.ivy(12): error: token 'global': syntax error",
                ("/a b/order.ivy", 12, None),
                "token 'global': syntax error",
            ),
            (
                "/a: error: b:c/t.cpp:3:1: error: odd folder",
                ("/a: error: b:c/t.cpp", 3, 1),
                "odd folder",
            ),
            (
                "t.cpp:3:2: error: compile this with g++ -std=c++20",
                ("t.cpp", 3, 2),
                "compile this with g++ -std=c++20",
            ),
        ],
        ids=[
            "clang-header",
            "gcc-header",
            "clang-macro",
            "gcc-template",
            "clang-colour",
            "gcc-colour",
            "no-column",
            "long-numbers",
            "gnu-assembler",
            "missing-header",
            "compiler-crash",
            "unimplemented",
            "ivys-parser",
            "odd-folder",
            "names-a-command",
        ],
    )
    def test_the_place_and_the_text(self, printed, place, message):
        """Warnings before and after it change nothing."""
        error = _report(_WARNINGS + printed + "\n" + _WARNINGS)["compiler_error"]
        assert _place(error) == place
        assert error["message"].startswith(message)

    def test_the_first_of_several(self):
        """The later ones often follow from it."""
        later = "u.cpp:1:1: error: later\nclang++: error: unable to go on\n"
        error = _report(_CLANG_IN_A_MACRO + later, "o.cpp:1:1: error: out")[
            "compiler_error"
        ]
        assert _place(error) == ("t.cpp", 4, 30)

    def test_an_error_on_standard_output_is_found(self):
        """Docker with a terminal sends both streams there."""
        printed = f"{_COMMAND}\n{_CLANG_IN_A_HEADER}".replace("\n", "\r\n")
        error = _report("", printed)["compiler_error"]
        assert (error["line"], error["message"]) == (4, "planted in a header")

    def test_an_error_with_a_place_comes_before_one_without(self):
        """A program's own complaint may stand above the reason."""
        printed = "cc1plus: error: odd option\n" + _GCC_IN_A_HEADER
        assert _report(printed)["compiler_error"]["line"] == 4

    @pytest.mark.parametrize(
        "printed",
        [
            't.cpp:1:2: warning: "h.h:3:4: error: old text" [-W#warnings]\n',
            "t.cpp:1:2: note: h.h:3:4: error: old text\n",
            "t.cpp:1:2: remark: h.h:3:4: error: old text\n",
            "/a/x: error: y.cpp:3:4: warning: odd folder\n",
            "t.cpp:1:2: remark: x.ivy(4): error: old text\n",
            "    4 | // x.ivy(4): error: old text\n",
            "13948 | int a; // h.h:3:4: error: old text\n      |     ^\n",
            "13948 | // x.ivy(4): error: old text\n      | ^~\n",
            "13948 | // undefined reference to `old'\n      | ^~\n",
            "x.ivy: line 5: error: multiple definition of old\n",
            "    h.h:3:4: error: the text of a message goes on\n",
            "    x.ivy(4): error: the text of a message goes on\n",
            "   12 | // h.h:3:4: error: old text\n      | ^~~\n",
            "h.h:3:4: error: old text\n^~~\n",
        ],
        ids=[
            "warning",
            "note",
            "remark",
            "path",
            "ivy-in-a-remark",
            "ivy-in-source",
            "five-digits",
            "ivy-five-digits",
            "linker-five-digits",
            "ivys-diagnostic",
            "indented",
            "ivy-indented",
            "source",
            "source-without-a-margin",
        ],
    )
    def test_a_text_that_only_reads_like_an_error_is_passed_over(self, printed):
        """A warning may quote it, a path hold it and a comment repeat it."""
        assert "compiler_error" not in _report(printed)
        assert _report(printed + _CLANG_IN_A_HEADER)["compiler_error"]["line"] == 4

    @pytest.mark.parametrize(
        "printed",
        [
            "t.cpp:{}:1: error: odd",
            "t.cpp:1:{}: error: odd",
            "x.ivy({}): error: odd",
        ],
    )
    def test_a_number_that_is_no_line_is_no_place(self, printed):
        """Python refuses to read so long a number, and the report must stay."""
        report = _report(printed.format("7" * 5000))
        assert "compiler_error" not in report
        assert report["last_output"].endswith("error: odd")

    @pytest.mark.parametrize(
        "after",
        [" " * 100_000, "note: " * 40_000, "t.cpp:2:1: note: " + "macro '" * 40_000],
        ids=["blanks", "notes", "macros"],
    )
    def test_a_strange_long_line_takes_no_time(self, after):
        """The limit is far above what a busy computer needs."""
        started = time.process_time()
        error = first_compiler_error("", f"t.cpp:1:1: error: odd\n{after}\n")
        assert first_compiler_error("", after) is None
        assert time.process_time() - started < 15
        assert error["line"] == 1

    def test_a_very_long_output(self):
        """The error is found in it, and its text is cut at its end."""
        long = "t.cpp:4:2: error: begins " + "and goes on " * 20_000 + "\n"
        error = _report(_WARNINGS * 1000 + long + _WARNINGS * 1000)["compiler_error"]
        assert error["line"] == 4
        assert len(error["message"]) == 1000
        assert error["message"].startswith("begins and goes on and")


class TestAnErrorWithoutAPlace:
    """The linker's errors, and those of a compiler that cannot start its work."""

    @pytest.mark.parametrize(
        ("printed", "message"),
        [
            (
                _APPLE_UNDEFINED,
                "Undefined symbols for architecture arm64: "
                '"bar()", referenced from:',
            ),
            (_GNU_UNDEFINED, "t.cpp:(.text+0x9): undefined reference to `bar()'"),
            (
                _GNU_NO_LIBRARY,
                "/usr/bin/ld: cannot find -lz3: No such file or directory",
            ),
            (
                "ld: library 'z3' not found\n"
                "clang++: error: linker command failed with exit code 1\n",
                "ld: library 'z3' not found",
            ),
            (
                "/usr/bin/ld: warning: odd\n/usr/bin/ld: final link failed: no space\n"
                "collect2: error: ld returned 1 exit status\n",
                "/usr/bin/ld: final link failed: no space",
            ),
            (
                "ld: warning: odd\ncollect2: error: ld returned 1 exit status\n",
                "collect2: error: ld returned 1 exit status",
            ),
            (
                "/usr/bin/ld: b.o:(.bss+0x0): multiple definition of `x'; a.o: first\n"
                "collect2: error: ld returned 1 exit status\n",
                "/usr/bin/ld: b.o:(.bss+0x0): multiple definition of `x'; a.o: first",
            ),
            (
                "duplicate symbol '_x' in:\n    /tmp/a.o\n    /tmp/b.o\n"
                "clang++: error: linker command failed with exit code 1\n",
                "duplicate symbol '_x' in: /tmp/a.o",
            ),
            (
                "lto1: fatal error: bytecode stream is odd\ncompilation terminated.\n",
                "lto1: fatal error: bytecode stream is odd",
            ),
            (
                "lto-wrapper: fatal error: g++ returned 1 exit status\n",
                "lto-wrapper: fatal error: g++ returned 1 exit status",
            ),
            ("as: error: odd option\n", "as: error: odd option"),
            (
                "ld.lld: error: undefined symbol: foo()\nld.lld: error: later\n",
                "ld.lld: error: undefined symbol: foo()",
            ),
            (
                "ld: error: odd\nld: framework 'z3' not found\n",
                "ld: framework 'z3' not found",
            ),
            (
                "ld: error: odd\nld: undefined symbol: _x\n",
                "ld: undefined symbol: _x",
            ),
            (
                "ld: note: odd\ncollect2: error: ld returned 1 exit status\n",
                "collect2: error: ld returned 1 exit status",
            ),
            (
                "/usr/bin/ld: b.o: in function `f': b.c:9: multiple definition of `f\n",
                "/usr/bin/ld: b.o: in function `f': b.c:9: multiple definition of `f",
            ),
            (
                "g++: fatal error: Killed signal terminated program cc1plus\n"
                "compilation terminated.\n",
                "g++: fatal error: Killed signal terminated program cc1plus",
            ),
            (
                "/usr/bin/x86_64-linux-gnu-g++-9: error: t.cpp: No such file\n",
                "/usr/bin/x86_64-linux-gnu-g++-9: error: t.cpp: No such file",
            ),
        ],
        ids=[
            "apple",
            "gnu",
            "library",
            "apple-library",
            "last-line",
            "no-reason",
            "twice",
            "apple-twice",
            "lto",
            "lto-wrapper",
            "assembler",
            "lld",
            "not-found",
            "undefined-symbol",
            "note",
            "place-inside",
            "memory",
            "file",
        ],
    )
    def test_the_line_that_says_what_is_missing(self, printed, message):
        """The whole line is the message, and the place is null."""
        assert _report(_WARNINGS + printed, _COMMAND)["compiler_error"] == {
            "file": None,
            "line": None,
            "column": None,
            "message": message,
        }

    @pytest.mark.parametrize("before", ["", "/usr/bin/ld: ", "/usr/bin/ld: /tmp/c.o:"])
    @pytest.mark.parametrize(
        "said", ["undefined reference to", "multiple definition of"]
    )
    def test_a_place_that_the_linker_knows(self, before, said):
        """It knows one when the program holds the lines of its source."""
        error = _report(f"{before}/m/t.cpp:12: {said} `x'\n")["compiler_error"]
        assert _place(error) == ("/m/t.cpp", 12, None)
        assert error["message"] == f"{said} `x'"

    def test_a_number_that_is_no_line_is_no_place_for_the_linker(self):
        """The line says what is missing all the same, up to where a text is cut."""
        printed = "/m/t.cpp:" + "7" * 5000 + ": undefined reference to `x'"
        assert _report(printed)["compiler_error"] == {
            "file": None,
            "line": None,
            "column": None,
            "message": printed[:1000],
        }


class TestNoValueOfAVariableIsShown:
    """ivyc gives the compiler each PANTHER_* variable, whose value may be secret."""

    @staticmethod
    def _error(printed, on_stdout=False, **variables):
        """Return the error after a command line that defines the variables."""
        defined = "".join(
            f' -DPANTHER_{name}="' + value.replace('"', '\\"') + '"'
            for name, value in variables.items()
        )
        command = f"{_COMMAND}{defined}\n"
        if on_stdout:
            return _report("", command + printed)["compiler_error"]
        return _report(printed, command)["compiler_error"]

    @pytest.mark.parametrize("on_stdout", [False, True])
    def test_a_path_and_a_message_that_repeat_a_value(self, on_stdout):
        """The name stands for it, so the path can still be followed."""
        error = self._error(
            "/s3/model/x.h:3:10: fatal error: '/s3/model/no.h' file not found\n",
            on_stdout,
            IVY_BASE_DIR="/s3/model",
        )
        assert error["file"] == "$PANTHER_IVY_BASE_DIR/x.h"
        assert error["message"] == "'$PANTHER_IVY_BASE_DIR/no.h' file not found"

    @pytest.mark.parametrize(
        ("value", "shown"),
        [
            ('"two s3cret words"', "two s3cret words"),
            ("first line\ns3cret line", "s3cret line"),
            ("a s3cret \\$ sign", "a s3cret $ sign"),
            ("two  s3cret \t blanks", "two s3cret blanks"),
            ("two  s3cret blanks", "two  s3cret blanks"),
            (' "s3cret words" ', "s3cret words"),
            ("k3y", "k3y"),
        ],
        ids=[
            "a-string",
            "two-lines",
            "escaped",
            "blanks-made-one",
            "blanks-kept",
            "blanks-around",
            "short",
        ],
    )
    def test_a_value_as_the_compiler_shows_it(self, value, shown):
        """The shell and the compiler take marks away from it."""
        error = self._error(f"t.cpp:1:1: error: static: {shown}\n", TEXT=value)
        assert error["message"] == "static: $PANTHER_TEXT"

    def test_the_longer_of_two_values_is_taken(self):
        """Else the rest of the longer one would be left."""
        error = self._error(
            "t.cpp:1:1: error: no key-s3cret here\n", A="key", B="key-s3cret"
        )
        assert error["message"] == "no $PANTHER_B here"

    def test_a_value_inside_another_word_stays(self):
        """``quic`` is not the value in ``quic_time``."""
        error = self._error("t.cpp:1:1: error: no 'quic_time'\n", NAME="quic")
        assert error["message"] == "no 'quic_time'"

    @pytest.mark.parametrize(
        "value", ["1", "ab", "true", "False", "/", "../", "!@#%^&"]
    )
    def test_a_common_value_stays(self, value):
        """It says nothing, and the error could not be read without it."""
        error = self._error(f"../a/b.h:1:1: error: {value} is odd\n", FLAG=value)
        assert (error["file"], error["message"]) == ("../a/b.h", f"{value} is odd")

    @pytest.mark.parametrize(
        ("printed", "place", "message"),
        [
            (
                "t.cpp:1:11: error: use of undeclared identifier 's3cret'; isn't it\n"
                "    1 | int tok = PANTHER_KEY;\n"
                "      |           ^~~~~~~~~~~\n"
                "<command line>:1:19: note: expanded from macro 'PANTHER_KEY'\n"
                "    1 | #define PANTHER_KEY s3cret-key\n",
                ("t.cpp", 1, 11),
                "use of undeclared identifier '$PANTHER_KEY'; isn't it",
            ),
            (
                "<command-line>: error: ‘s3cret’ was not declared in this scope\n"
                "t.cpp:1:11: note: in expansion of macro ‘PANTHER_KEY’\n",
                ("t.cpp", 1, 11),
                "'$PANTHER_KEY' was not declared in this scope",
            ),
            (
                "<command-line>:0:3: error: no 'operator\"\"s3cret'\n"
                "t.cpp:1:11: note: in expansion of macro 'PANTHER_KEY'\n",
                ("t.cpp", 1, 11),
                "no '$PANTHER_KEY'",
            ),
            (
                "<command-line>: error: 's3cret-key' is odd\n",
                (None, None, None),
                "'$PANTHER_KEY' is odd",
            ),
        ],
        ids=["clang", "gcc", "older-gcc", "gcc-without-a-note"],
    )
    def test_a_part_of_a_value(self, printed, place, message):
        """The compiler quotes one word of it and says which macro it is from."""
        error = self._error(printed + _WARNINGS, KEY="s3cret-key")
        assert (_place(error), error["message"]) == (place, message)

    def test_a_linker_error_that_repeats_a_value(self):
        """Its place and its text are read in another form."""
        error = self._error(
            "/s3/model/t.cpp:12: undefined reference to `s3cret'\n",
            DIR="/s3/model",
            KEY="s3cret",
        )
        assert _place(error) == ("$PANTHER_DIR/t.cpp", 12, None)
        assert error["message"] == "undefined reference to `$PANTHER_KEY'"
        error = self._error("ld: library '/s3/model/z' not found\n", DIR="/s3/model")
        assert error["message"] == "ld: library '$PANTHER_DIR/z' not found"

    def test_a_name_before_a_letter_is_in_braces(self):
        """Else it reads as the name of another variable."""
        error = self._error(
            "/s3/x.h:1:1: error: no '/s3/y.h'\n"
            "<command line>:1:9: note: expanded from macro 'PANTHER_DIR'\n",
            DIR="/s3/",
        )
        assert error["file"] == "${PANTHER_DIR}x.h"
        assert error["message"] == "no '${PANTHER_DIR}y.h'"

    @pytest.mark.parametrize(
        ("said", "message"),
        [
            ("expected ';' after 's3cret'", "expected ';' after '$PANTHER_KEY'"),
            ("expected ';' after it", "expected ';' after it"),
            ("odd 's3cret, not closed", "odd '$PANTHER_KEY'"),
            ('odd "s3cret, not closed', "odd '$PANTHER_KEY'"),
            ("odd ‘s3cret, not closed", "odd '$PANTHER_KEY'"),
            ('odd "s3cret" text', "odd '$PANTHER_KEY' text"),
        ],
    )
    def test_which_quotes_are_replaced(self, said, message):
        """A sign alone is no part of a value, and a quote may not be closed."""
        note = "<command line>:1:19: note: expanded from macro 'PANTHER_KEY'\n"
        error = self._error(f"t.cpp:1:1: error: {said}\n{note}", KEY="s3cret-key")
        assert error["message"] == message

    def test_quotes_that_do_not_close_take_no_time(self):
        """The limit is far above what a busy computer needs."""
        note = "<command line>:1:19: note: expanded from macro 'PANTHER_KEY'\n"
        started = time.process_time()
        first_compiler_error("", "t.cpp:1:1: error: " + "'a'a" * 25_000 + "\n" + note)
        first_compiler_error("", "t.cpp:1:1: error: " + " 'a'a" * 20_000 + "\n" + note)
        assert time.process_time() - started < 15

    def test_the_first_of_two_variables_is_named(self):
        """For clang, it is the macro that the line of source holds."""
        error = self._error(
            "t.cpp:1:1: error: no 's3cret'\n"
            "<command line>:2:19: note: expanded from macro 'PANTHER_ALL'\n"
            "<command line>:1:19: note: expanded from macro 'PANTHER_KEY'\n",
            KEY="s3cret-key",
            ALL="PANTHER_KEY + 1",
        )
        assert error["message"] == "no '$PANTHER_ALL'"

    @pytest.mark.parametrize("later", ["error", "Error", "warning", "Warning"])
    def test_a_macro_of_a_later_error_does_not_count(self, later):
        """The first error keeps its own words."""
        error = self._error(
            "t.cpp:1:1: error: no 'good'\n"
            f"t.cpp:2:1: {later}: no 's3cret'\n"
            "<command line>:1:19: note: expanded from macro 'PANTHER_KEY'\n",
            KEY="s3cret-key",
        )
        assert error["message"] == "no 'good'"

    def test_a_path_in_the_text_of_a_macro_keeps_its_end(self):
        """The part that the variable gives has its name already."""
        error = self._error(
            "t.cpp:3:10: fatal error: '/s3/model/no.h' file not found\n"
            "<command line>:1:9: note: expanded from macro 'PANTHER_DIR'\n",
            DIR="/s3/model",
        )
        assert error["message"] == "'$PANTHER_DIR/no.h' file not found"

    @pytest.mark.parametrize("before", ["", "x\n"], ids=["first-line", "later-line"])
    def test_a_value_that_reads_like_an_error_is_none(self, before):
        """It is part of the command line, which is left out before the search."""
        value = before + 't.cpp:1:1: error: "s3cret'
        error = self._error(_GCC_IN_A_HEADER, on_stdout=True, KEY=value)
        assert _place(error) == ("/model/quic_ser_deser.h", 4, 2)

    def test_a_value_is_hidden_before_the_text_is_cut(self):
        """A half of it at the cut would not be known as the value."""
        printed = "t.cpp:1:1: error: " + "y" * 990 + " s3cret-s3cret\n"
        assert "s3cret" not in self._error(printed, KEY="s3cret-s3cret")["message"]


@pytest.mark.parametrize("command", ["compile", "test"])
def test_the_help_names_the_key(command):
    """A reader of the JSON learns there what it holds."""
    shown = " ".join(CliRunner().invoke(ivy, [command, "--help"]).output.split())
    assert '"compiler_error"' in shown
    if command == "compile":
        assert 'the "file", "line", "column" and "message" of the first one' in shown
        assert "has null for the first three" in shown
