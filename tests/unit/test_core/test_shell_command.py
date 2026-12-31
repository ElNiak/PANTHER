#!/usr/bin/env python3
"""Test script for the ShellCommand class with trailing control operators."""

import pytest

from panther.core.command_processor import ShellCommand
from panther.core.command_processor.utils.shell_utils import normalize_command_ending


def test_normalize_command_ending():
    """Test the normalize_command_ending function."""
    # Test regular commands
    assert normalize_command_ending("ls -la") == "ls -la"
    assert normalize_command_ending("echo 'hello'") == "echo 'hello'"

    # Test commands with trailing operators
    assert normalize_command_ending("ls -la;") == "ls -la"
    assert normalize_command_ending("echo 'hello' &&") == "echo 'hello'"
    # Pipe is a valid operator, not stripped by normalize_command_ending
    assert (
        normalize_command_ending("grep 'pattern' file.txt |")
        == "grep 'pattern' file.txt |"
    )

    # Test commands with trailing whitespace and operators
    assert normalize_command_ending("ls -la; ") == "ls -la"
    assert normalize_command_ending("echo 'hello' && ") == "echo 'hello'"


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("tcpdump -w /tmp/x.pcap &", id="after-a-blank"),
        pytest.param("tcpdump&", id="after-the-word"),
        pytest.param("make 2>&1 &", id="after-a-redirection"),
        pytest.param("(a; b) &", id="after-a-subshell"),
        pytest.param("a && b &", id="after-a-list"),
        pytest.param("tcpdump \\\n  -i lo \\\n  &", id="on-a-continued-line"),
        pytest.param("find . -exec cat {} \\; &", id="after-an-escaped-semicolon"),
        pytest.param("echo a \\& &", id="after-an-escaped-ampersand"),
        pytest.param("echo a \\&&", id="touching-an-escaped-ampersand"),
        pytest.param("echo a \\&", id="escaped"),
        pytest.param("echo do &", id="after-a-word-as-an-argument"),
        pytest.param("grep in &", id="after-in-as-an-argument"),
        pytest.param("./then &", id="after-a-path-that-ends-in-a-word"),
        pytest.param("'do' &", id="after-a-quoted-word"),
        pytest.param("do echo a &", id="after-a-word-and-a-command"),
        pytest.param("do >got &", id="after-a-word-and-a-redirection"),
        pytest.param("done &", id="after-the-end-of-a-loop"),
        pytest.param("esac &", id="after-the-end-of-a-case"),
        pytest.param("} &", id="after-the-end-of-a-group"),
        pytest.param("for i in 1; do a; done &", id="after-a-loop"),
        pytest.param("echo $(for i in 1; do a; done) &", id="after-a-substitution"),
        pytest.param("for i in 1; { sleep 1 &", id="after-the-brace-of-a-for"),
    ],
)
def test_a_final_ampersand_stays(command):
    """A command written to run in the background, or a '&' argument, is kept."""
    assert normalize_command_ending(command) == command
    assert ShellCommand(command).command == command


@pytest.mark.parametrize(
    ("command", "words", "in_background"),
    [
        pytest.param("tcpdump&", ["tcpdump"], True, id="touching-the-word"),
        pytest.param("tcpdump -i lo &", ["tcpdump", "-i", "lo"], True, id="after-it"),
        pytest.param("ls 2>&1 &", ["ls"], True, id="after-a-redirection"),
        pytest.param("ls 2>&1", ["ls"], False, id="in-a-redirection"),
        pytest.param("echo \\&", ["echo", "&"], False, id="escaped"),
        pytest.param("echo \\& &", ["echo", "&"], True, id="after-an-escaped-one"),
    ],
)
def test_the_parsed_fields_leave_out_the_background_sign(command, words, in_background):
    """The '&' is no part of the program's name and no argument."""
    parsed = ShellCommand(command)
    record = parsed.to_dict()

    assert [parsed.get_executable_path(), *parsed.get_arguments()] == words
    assert [record["executable"], *record["arguments"]] == words
    assert record["metadata"]["runs_in_background"] is in_background
    assert record["command"] == command


def test_the_parts_of_a_list_leave_out_the_background_sign():
    """The last part is the command that the '&' runs."""
    parsed = ShellCommand("cd sub && tcpdump -i lo &")

    assert parsed.command_parts == ["cd sub", "tcpdump -i lo"]


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("tcpdump # see x &", id="comment"),
        pytest.param("cat <<E\ntcpdump &", id="body-of-a-here-document"),
    ],
)
def test_an_ampersand_that_bash_only_reads_as_text_is_no_background_sign(command):
    """The command is kept as written, and its record says it is waited for."""
    record = ShellCommand(command).to_dict()

    assert record["command"] == command
    assert record["metadata"]["runs_in_background"] is False


def test_a_name_with_other_signs_than_letters_may_be_a_function_in_the_background():
    """The entrypoint looks for a function of that name, as without the '&'."""
    record = ShellCommand("re-load.all &").to_dict()

    assert record["metadata"]["is_function_call"] is True


def test_a_changed_command_tells_anew_whether_it_runs_in_the_background():
    """The entrypoint cuts the last character off a command recorded so."""
    parsed = ShellCommand("tcpdump &")

    parsed.command = "tcpdump"

    assert parsed.to_dict()["metadata"]["runs_in_background"] is False


@pytest.mark.parametrize(
    ("command", "kept"),
    [
        pytest.param("a & ;", "a &", id="semicolon-after-it"),
        pytest.param("a & &&", "a &", id="and-after-it"),
        pytest.param("a & &", "a &", id="second-ampersand"),
        pytest.param("a; &", "a", id="after-a-semicolon"),
        pytest.param("a;&", "a", id="case-arm-end"),
        pytest.param("a;;&", "a;", id="second-case-arm-end"),
        pytest.param("a\n&", "a", id="on-a-line-of-its-own"),
        pytest.param("a |&", "a |", id="pipe-of-both-outputs"),
        pytest.param("a >&", "a >", id="open-redirection"),
        pytest.param("&", "", id="alone"),
        pytest.param("do &", "do", id="after-do"),
        pytest.param("do&", "do", id="touching-do"),
        pytest.param("for i in 1; do &", "for i in 1; do", id="after-a-loop-and-do"),
        pytest.param("if a; then &", "if a; then", id="after-then"),
        pytest.param("else &", "else", id="after-else"),
        pytest.param("elif &", "elif", id="after-elif"),
        pytest.param("if &", "if", id="after-if"),
        pytest.param("while &", "while", id="after-while"),
        pytest.param("until &", "until", id="after-until"),
        pytest.param("{ &", "{", id="after-a-brace"),
        pytest.param("! &", "!", id="after-an-exclamation-mark"),
        pytest.param("case b in &", "case b in", id="after-in"),
        pytest.param("case b &", "case b", id="after-the-word-of-a-case"),
        pytest.param("for i in 1 2 &", "for i in 1 2", id="after-the-words-of-a-for"),
        pytest.param("for i in do &", "for i in do", id="after-do-as-a-word-of-a-for"),
        pytest.param("for ((;;)) &", "for ((;;))", id="after-an-arithmetic-for"),
        pytest.param("f() &", "f()", id="after-a-function-header"),
        pytest.param("f() { &", "f() {", id="after-a-function-header-and-brace"),
        pytest.param("function f &", "function f", id="after-a-function-keyword"),
    ],
)
def test_an_ampersand_with_no_command_before_it_goes(command, kept):
    """Bash refuses each of these texts, so the stray operator is removed."""
    assert normalize_command_ending(command) == kept


@pytest.mark.parametrize(
    ("command", "kept"),
    [
        pytest.param("find . -exec cat {} \\;", "find . -exec cat {} \\;", id="alone"),
        pytest.param(
            "find . -exec cat {} \\;;", "find . -exec cat {} \\;", id="then-a-separator"
        ),
        pytest.param(
            "find . -exec cat {} \\; &&", "find . -exec cat {} \\;", id="then-an-and"
        ),
        pytest.param("echo a\\\\;", "echo a\\\\", id="after-an-escaped-backslash"),
    ],
)
def test_an_escaped_semicolon_stays(command, kept):
    """The ';' that ends find's -exec is an argument; reading twice keeps it."""
    assert normalize_command_ending(command) == kept
    assert ShellCommand(ShellCommand(command).command).command == kept


def test_shell_command():
    """Test the ShellCommand class with various commands."""
    # Regular command
    cmd1 = ShellCommand("ls -la")
    cmd1.get_shell_safe_command()

    # Command with trailing semicolon
    cmd2 = ShellCommand("ls -la;")
    cmd2.get_shell_safe_command()

    # Command with trailing &&
    cmd3 = ShellCommand("echo 'test' &&")
    cmd3.get_shell_safe_command()

    # Command with trailing &
    cmd4 = ShellCommand("find . -name '*.py' &")
    cmd4.get_shell_safe_command()

    # Command with trailing pipe
    cmd5 = ShellCommand("grep 'pattern' file.txt |")
    cmd5.get_shell_safe_command()

    print("All commands after make_safe():")
    print(f"1. Regular command: {cmd1.command}")
    print(f"2. Command with trailing semicolon: {cmd2.command}")
    print(f"3. Command with trailing &&: {cmd3.command}")
    print(f"4. Command with trailing &: {cmd4.command}")
    print(f"5. Command with trailing pipe: {cmd5.command}")


if __name__ == "__main__":
    print("Testing normalize_command_ending function:")
    test_normalize_command_ending()
    print("\nAll normalize_command_ending tests passed!")

    print("\nTesting ShellCommand with trailing control operators:")
    test_shell_command()
