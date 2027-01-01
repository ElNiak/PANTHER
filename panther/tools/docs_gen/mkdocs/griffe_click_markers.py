"""Griffe extension that drops click's no-rewrap marker lines from docstrings.

Click prints a docstring paragraph that opens with a line holding only the
backspace character exactly as written, so each CLI example keeps a line of
its own in ``--help``. Griffe keeps that line, and Markdown reads it as text:
an indented example block below it is joined into one paragraph, and the
backspace reaches the API page. This extension removes every line that holds
only the marker, the rule mkdocs-click follows for the CLI reference, so the
example block below it renders as code.
"""

from typing import Any

import griffe

#: Click's no-rewrap marker: a line that holds only this character.
CLICK_NO_REWRAP_MARKER = "\b"


class ClickMarkerLinesExtension(griffe.Extension):
    """Remove click's marker lines from each function's docstring."""

    def on_function_instance(self, *, func: griffe.Function, **kwargs: Any) -> None:
        """Drop the docstring lines that hold only click's no-rewrap marker.

        Every other line is kept byte for byte, and a docstring without a
        marker line is left as it is.

        Args:
            func: The function griffe has just created.
            **kwargs: The hook's other arguments, which this hook does not read.
        """
        docstring = func.docstring
        if docstring is None:
            return
        lines = docstring.value.split("\n")
        kept = [line for line in lines if line.strip() != CLICK_NO_REWRAP_MARKER]
        if len(kept) != len(lines):
            docstring.value = "\n".join(kept)
