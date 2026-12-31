"""Tests that the shell helpers keep a command as its author wrote it.

The escaper keeps each redirection with its own command. A redirection belongs to
the simple command before it. Moving
``2>/dev/null`` past ``||``, ``&&`` or ``|`` changes what it applies to: in
``cp X 2>/dev/null || true`` it silences ``cp``, while in
``cp X || true 2>/dev/null`` it silences only ``true`` and the copy's error
reaches the log. The escaper also keeps the quotes of a command whose first and
last words are quoted, and the ';;' of a case written over several list elements
reaches the combined command.
"""

import importlib
import shlex
import subprocess

import pytest

from panther.core.command_processor import CommandProcessor, ShellCommand
from panther.core.command_processor.utils.shell_utils import (
    combine_shell_constructs,
    escape_shell_command,
    normalize_command_ending,
)

# Every IUT service manager that emits post-run commands, as
# (module path, class name).
IUT_MANAGERS = [
    ("panther.plugins.services.iut.quic.quant.quant", "QuantServiceManager"),
    ("panther.plugins.services.iut.quic.mvfst.mvfst", "MvfstServiceManager"),
    ("panther.plugins.services.iut.quic.picoquic.picoquic", "PicoquicServiceManager"),
    (
        "panther.plugins.services.iut.quic.picoquic_shadow.picoquic_shadow",
        "PicoquicShadowServiceManager",
    ),
    ("panther.plugins.services.iut.quic.aioquic.aioquic", "AioquicServiceManager"),
    ("panther.plugins.services.iut.quic.quinn.quinn", "QuinnServiceManager"),
    ("panther.plugins.services.iut.quic.lsquic.lsquic", "LsquicServiceManager"),
    ("panther.plugins.services.iut.quic.quic_go.quic_go", "QuicGoServiceManager"),
    ("panther.plugins.services.iut.quic.quiche.quiche", "QuicheServiceManager"),
    ("panther.plugins.services.iut.bgp.frr_bgp.frr_bgp", "FrrBgpServiceManager"),
    (
        "panther.plugins.services.iut.minip.ping_pong.ping_pong",
        "PingPongServiceManager",
    ),
]


def test_quant_post_run_copy_keeps_its_redirection_before_the_or():
    """The quant post-run binary copy silences cp, not the trailing true."""
    # A copy of the post-run line in plugins/services/iut/quic/quant/quant.py.
    raw = "cp /opt/quant/Debug/bin/* /app/logs/artifacts/ 2>/dev/null || true;"

    safe = ShellCommand(raw, validate=False).shell_safe_command

    assert safe == "cp /opt/quant/Debug/bin/* /app/logs/artifacts/ 2>/dev/null || true"


def test_mvfst_post_run_copy_keeps_its_redirection_before_the_or():
    """The mvfst post-run binary copy silences cp, not the trailing true."""
    # A copy of the post-run line in plugins/services/iut/quic/mvfst/mvfst.py.
    raw = (
        "cp /opt/mvfst/build/quic/samples/quic_sample "
        "/app/logs/artifacts/quic_sample 2>/dev/null || true;"
    )

    safe = ShellCommand(raw, validate=False).shell_safe_command

    assert safe == (
        "cp /opt/mvfst/build/quic/samples/quic_sample "
        "/app/logs/artifacts/quic_sample 2>/dev/null || true"
    )


def test_find_exec_post_run_copy_keeps_its_redirection_before_the_or():
    r"""A find with an escaped ``\;`` keeps its redirection before the or."""
    # A copy of the qlog post-run line in the quant and mvfst service managers.
    raw = (
        'find /tmp -name "*.qlog" -exec cp {} /app/logs/artifacts/ \\; '
        "2>/dev/null || true;"
    )

    safe = ShellCommand(raw, validate=False).shell_safe_command

    assert safe == (
        'find /tmp -name "*.qlog" -exec cp {} /app/logs/artifacts/ \\; '
        "2>/dev/null || true"
    )


def test_ivy_pre_compile_cleanup_keeps_its_redirection_before_the_or():
    """An ``&&`` chain keeps its redirection with the find it belongs to."""
    # The shape of the pre-compile cleanup line in the Ivy tester's
    # panther_ivy/ivy_command_mixin.py, with a short protocol path.
    raw = (
        "mkdir -p '/opt/p/build/' && find '/opt/p/build/' -maxdepth 1 -type f "
        "-delete 2>/dev/null || true"
    )

    safe = ShellCommand(raw, validate=False).shell_safe_command

    assert safe == raw


def test_stderr_merge_stays_before_the_pipe():
    """``2>&1 |`` keeps stderr flowing into the pipe."""
    assert escape_shell_command("ls /nonexistent 2>&1 | cat") == (
        "ls /nonexistent 2>&1 | cat"
    )


def test_quoted_greater_than_is_not_read_as_a_redirection():
    """A ``>`` inside quotes is an argument, and the command comes back whole."""
    raw = "printf '%s\\n' 'a > b' && true"

    assert escape_shell_command(raw) == raw


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("'/usr/bin/printf' x && printf 'ok'", id="single-quotes"),
        pytest.param('"/usr/bin/printf" x && printf "ok"', id="double-quotes"),
        pytest.param("'a' 'b'", id="two-words"),
        pytest.param("'a'b'c'", id="one-word-of-two-quotes"),
        pytest.param("'it'\\''s'", id="quoted-apostrophe"),
    ],
)
def test_quotes_of_different_words_are_kept(command):
    """The first and the last quote are removed only when they are one pair."""
    assert escape_shell_command(command) == command


@pytest.mark.parametrize(
    ("command", "inside"),
    [
        pytest.param("'ls -la'", "ls -la", id="single-quotes"),
        pytest.param('"ls -la"', "ls -la", id="double-quotes"),
        pytest.param('"echo \\"a\\" b"', 'echo \\"a\\" b', id="escaped-quotes"),
        pytest.param("''", "", id="empty"),
    ],
)
def test_a_command_that_is_one_quoted_word_loses_its_quotes(command, inside):
    """A pair of quotes around the whole command is no part of it."""
    assert escape_shell_command(command) == inside


@pytest.mark.parametrize(
    ("commands", "printed"),
    [
        pytest.param(
            ["case b in", "a) echo one;;", "b) echo two;;", "esac"],
            "two",
            id="arms",
        ),
        pytest.param(
            ["case b in", "b)", "echo two", ";;", "*) echo rest;;", "esac"],
            "two",
            id="arm-end-alone",
        ),
        pytest.param(
            ["f() {", "case $1 in b) echo two;;", "*) echo rest;;", "esac", "}; f b"],
            "two",
            id="case-in-a-function",
        ),
        pytest.param(
            ["case b in", "b) echo two &", ";;", "esac; wait"],
            "two",
            id="background-command-in-an-arm",
        ),
    ],
)
def test_a_case_over_several_elements_runs(commands, printed):
    """Each arm keeps its ';;', also when the result is processed again."""
    processor = CommandProcessor()
    once = processor.process_command_list(commands)
    twice = processor.process_command_list(once)

    assert [item["command"] for item in twice] == ["\n".join(commands)]
    result = subprocess.run(
        ["bash", "-c", twice[0]["command"]],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (result.returncode, result.stdout) == (0, printed + "\n"), result.stderr


@pytest.mark.parametrize("ending", [";;", ";&", ";;&"])
@pytest.mark.parametrize(
    "arm",
    [
        pytest.param(["b) echo two{}"], id="attached"),
        pytest.param(["b) echo two", "{}"], id="alone"),
    ],
)
def test_an_arm_keeps_each_ending(arm, ending):
    """All three endings of an arm stay; bash before 4 lacks the last two."""
    arm = [text.format(ending) for text in arm]
    commands = ["case b in", *arm, "*) echo rest;;", "esac"]

    processor = CommandProcessor()
    once = processor.process_command_list(commands)
    twice = processor.process_command_list(once)

    assert [item["command"] for item in twice] == ["\n".join(commands)]


@pytest.mark.parametrize("ending", [";;", ";&", ";;&"])
def test_an_arm_end_alone_outside_a_case_is_a_semicolon(ending):
    """All three become the same text, which bash refuses when it runs."""
    processed = CommandProcessor().process_command_list(["echo a", ending])

    assert [item["command"] for item in processed] == ["echo a", ";"]


def test_a_changed_command_of_an_arm_is_not_undone():
    """The text that a plugin wrote into a ShellCommand reaches the case."""
    arm = ShellCommand("(a) echo secret;;")
    arm.command = "(a) echo masked"

    combined = combine_shell_constructs(["case a in", arm, ";;", "esac"])

    assert [item.command for item in combined] == [
        "case a in\n(a) echo masked\n;;\nesac"
    ]


@pytest.mark.parametrize(
    "commands",
    [
        pytest.param(["for i in 1; do &", "echo two", "done"], id="do"),
        pytest.param(["for i in 1 2 &", "do", "echo two; break", "done"], id="for"),
        pytest.param(["if true; then &", "echo two", "fi"], id="then"),
        pytest.param(["if false; then", "a", "else &", "echo two", "fi"], id="else"),
        pytest.param(["case b in &", "(b) echo two;;", "esac"], id="in"),
        pytest.param(["case b", "in &", "(b) echo two;;", "esac"], id="in-alone"),
        pytest.param(["case b in", "(b) &", "echo two;;", "esac"], id="pattern"),
        pytest.param(["case b in", "b) &", "echo two;;", "esac"], id="open-pattern"),
        pytest.param(["f() { &", "echo two", "}; f"], id="function-and-brace"),
        pytest.param(["f() &", "{ echo two; }; f"], id="function"),
    ],
)
def test_a_construct_runs_without_a_stray_ampersand(commands):
    """A '&' that no command stands before is removed, and the construct runs."""
    processed = CommandProcessor().process_command_list(commands)

    assert [item["command"] for item in processed] == [
        "\n".join(commands).replace(" &", "")
    ]
    result = subprocess.run(
        ["bash", "-c", processed[0]["command"]],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (result.returncode, result.stdout) == (0, "two\n"), result.stderr


def test_a_stray_ampersand_before_a_comment_stays():
    """Only a '&' at an element's end is removed; the comment stays whole."""
    commands = ["for i in 1; do & # note", "echo two", "done"]

    processed = CommandProcessor().process_command_list(commands)

    assert [item["command"] for item in processed] == ["\n".join(commands)]


@pytest.mark.parametrize(
    ("commands", "kept"),
    [
        pytest.param(["echo a;;"], ["echo a;"], id="alone"),
        pytest.param(
            ["for i in 1; do", "echo a;;", "done"],
            ["for i in 1; do\necho a;\ndone"],
            id="in-a-loop",
        ),
        pytest.param(
            ["for i in 1; do", "case a in a) b;; esac", "echo in case a;;", "done"],
            ["for i in 1; do\ncase a in a) b;; esac\necho in case a;\ndone"],
            id="after-a-case-in-a-loop",
        ),
    ],
)
def test_an_arm_end_outside_a_case_loses_a_semicolon(commands, kept):
    """Bash refuses a ';;' there and runs the text that is left."""
    processed = CommandProcessor().process_command_list(commands)

    assert [item["command"] for item in processed] == kept


@pytest.mark.parametrize(
    "definition",
    [
        pytest.param("f() { echo a; } &", id="function"),
        pytest.param("f() { echo a } &", id="no-semicolon-before-the-brace"),
        pytest.param("f() {echo a; } &", id="brace-in-a-word"),
    ],
)
def test_a_background_function_definition_takes_no_other_command(definition):
    """The kept '&' leaves the commands after a one-line function apart."""
    processed = CommandProcessor().process_command_list([definition, "echo b"])

    assert [item["command"] for item in processed] == [definition, "echo b"]


@pytest.mark.parametrize(("module_path", "class_name"), IUT_MANAGERS)
def test_every_iut_post_run_command_renders_with_its_redirections_in_place(
    module_path, class_name
):
    """Every IUT post-run command reaches the template with its tokens in order."""
    cls = getattr(importlib.import_module(module_path), class_name)
    manager = cls.__new__(cls)

    commands = manager.generate_post_run_commands()

    assert commands
    for raw in commands:
        safe = ShellCommand(raw, validate=False).shell_safe_command
        assert shlex.split(safe) == shlex.split(normalize_command_ending(raw)), raw
