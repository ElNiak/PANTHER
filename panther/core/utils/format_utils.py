"""Generic formatting utilities used across PANTHER."""

import json
import re
from datetime import datetime
from typing import Any


def format_json(data: Any) -> str:
    """Format data as indented JSON string, falling back to str()."""
    try:
        return json.dumps(data, indent=2, default=str)
    except (TypeError, ValueError):
        return str(data)


def compute_duration(ts1: str, ts2: str) -> str:
    """Compute human-readable duration between two ISO timestamps.

    Returns strings like "<1s", "5s", "2.3m", "1.2h", or "" on parse failure.
    """
    try:
        fmt = "%Y-%m-%dT%H:%M:%S"
        t1 = datetime.strptime(ts1[:19], fmt)
        t2 = datetime.strptime(ts2[:19], fmt)
        delta = abs((t2 - t1).total_seconds())
        if delta < 1:
            return "<1s"
        if delta < 60:
            return f"{delta:.0f}s"
        if delta < 3600:
            return f"{delta / 60:.1f}m"
        return f"{delta / 3600:.1f}h"
    except (ValueError, TypeError):
        return ""


def markdown_text(value: Any) -> str:
    """Return a value's text as Markdown outside a table shows it.

    Args:
        value: The value to show, such as an error's message.

    Returns:
        str: The text on one line: ``&`` and ``<`` are written as entities,
        since not every Markdown reader takes a backslash before them as an
        escape; a backslash is written twice; a line break is written as
        ``<br>``. Markdown's other marks stay as they are, a backquote among
        them, so a code span in the text shows the escapes inside it as they are
        written.
    """
    text = f"{value}".replace("&", "&amp;").replace("<", "&lt;")
    return re.sub(r"\r\n|\r|\n", "<br>", text.replace("\\", "\\\\"))


def markdown_cell(value: Any) -> str:
    """Return a value's text as a cell of a Markdown table shows it.

    Args:
        value: The value the cell holds.

    Returns:
        str: The text of ``markdown_text``, with a backslash before each ``|``.
        Outside a table some readers show that backslash.
    """
    return markdown_text(value).replace("|", "\\|")
