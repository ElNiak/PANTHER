"""The ``panther`` command as the CLI reference page reads it.

mkdocs-click hands each command's help text to Markdown as it is. The page names
this module, whose copy of the command has its texts turned into Markdown
first; ``panther`` itself keeps the texts that its ``--help`` prints.
"""

import copy
import inspect

import click

from panther.cli.core.main import cli as _cli
from panther.tools.docs_gen.docstring_markdown import docstring_to_markdown

__all__ = ["cli"]


def _copy_for_page(command: click.Command) -> click.Command:
    """Copy a command and all below it, each help text as Markdown.

    Args:
        command: The command; it is not changed.

    Returns:
        The copy, which shares all but its texts and its commands with it.
    """
    copied = copy.copy(command)
    if copied.help:
        copied.help = docstring_to_markdown(inspect.cleandoc(copied.help))
    if isinstance(copied, click.Group):
        copied.commands = {
            name: _copy_for_page(below) for name, below in copied.commands.items()
        }
    return copied


cli = _copy_for_page(_cli)
