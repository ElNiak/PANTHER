"""The check of a command does a limited amount of work.

A few characters can be nested so that a reader reads them again and again. All that
is read for one command, with the texts in it, counts against one budget.
"""

import pytest

from panther.core.command_processor.core import validator
from panther.core.command_processor.core.dangerous_commands import find_dangers
from panther.core.command_processor.core.shell_reader import Budget, TooMuch, read_shell


def test_the_texts_in_a_command_share_one_budget():
    budget = Budget("")

    with pytest.raises(TooMuch):
        for _ in range(100):
            read_shell("echo " + "a" * 2000, budget)


def test_what_is_read_twice_is_counted_twice():
    budget = Budget("")

    # Each '((' is read as arithmetic first and then as two parentheses.
    read_shell("((" * 2000, budget)

    with pytest.raises(TooMuch):
        read_shell("ls", budget)


class SearchedText(str):
    """A text that counts how often a danger's name is looked for in it."""

    searches = 0

    def __contains__(self, name):
        """Count the search."""
        self.searches += 1
        return super().__contains__(name)


@pytest.mark.parametrize(
    "command",
    [
        "PAGER=a; ",
        "make A=1; ",
        "git gc; ",
        "awk '{print | x}'; ",
        "ls | x PAGER=a; ",
        "$X; ",
    ],
)
def test_a_command_is_searched_no_more_often_for_more_programs_in_it(command):
    one, many = SearchedText(command), SearchedText(command * 50)

    for text in (one, many):
        find_dangers(text, read_shell(text))

    assert many.searches == one.searches > 0


def test_the_same_command_is_read_once(monkeypatch):
    read = []

    def count(command):
        read.append(command)
        return read_shell(command)

    monkeypatch.setattr(validator, "read_shell", count)

    for _ in range(3):
        validator.CommandValidator().validate_command("echo only this test")

    assert len(read) == 1
