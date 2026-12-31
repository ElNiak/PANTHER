"""Command processing utilities.

Aggregates utility functions and helper classes:

- ``CommandUtils``       -- static helpers for working-directory extraction from
  ``cd ... &&`` prefixes, certificate-generation commands and smart log
  summarization.
- ``CommandSummarizer``  -- pattern-based classification, sensitive-info masking,
  and compact summarization for log output.
- ``masked_command_text``, ``masked_commands``, ``masked_output``,
  ``shown_command`` -- the text a log shows for commands and their output, with
  the secrets that ``CommandSummarizer``'s patterns and the sensitive names find
  masked.
- Shell utilities        -- ``escape_shell_command``, ``normalize_command_ending``,
  ``parse_command_with_redirections``, ``split_complex_command``,
  ``combine_shell_constructs``, ``starts_function_definition``, and related
  helpers.
"""

from panther.core.command_processor.utils.command_utils import CommandUtils
from panther.core.command_processor.utils.shell_utils import *
from panther.core.command_processor.utils.summarizer import (
    CommandSummarizer,
    masked_command_text,
    masked_commands,
    masked_output,
    shown_command,
)

__all__ = [
    "CommandUtils",
    "CommandSummarizer",
    "masked_command_text",
    "masked_commands",
    "masked_output",
    "shown_command",
    # Shell utilities - exported from shell_utils
    "escape_shell_command",
    "escape_shell_command_without_redirections",
    "parse_command_with_redirections",
    "reconstruct_command_with_redirections",
    "normalize_command_ending",
    "split_complex_command",
    "combine_shell_constructs",
    "starts_function_definition",
]
