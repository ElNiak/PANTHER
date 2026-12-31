"""Reads a Dockerfile as the list of its instructions.

For the tests that check what PANTHER's Dockerfiles say. It reads text only: it
expands no variable, and it takes a heredoc or an ``escape`` directive for
ordinary lines.
"""

from __future__ import annotations

from pathlib import Path


def dockerfile_instructions(path: Path) -> list[str]:
    """Return a Dockerfile's instructions, each as one line of text.

    Comment lines and empty lines go, also between the lines of a continued
    instruction, which they do not end. Continued lines are joined by a space
    in place of the backslash. The blanks at both ends of an instruction go;
    those inside it stay.

    Args:
        path: The Dockerfile to read, as UTF-8.

    Returns:
        The instructions in file order, keyword first and as it is written.
    """
    found, pending = [], ""
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.rstrip()
        if not text or text.lstrip().startswith("#"):
            continue
        if text.endswith("\\"):
            pending += text[:-1] + " "
            continue
        found.append((pending + text).strip())
        pending = ""
    if pending.strip():
        found.append(pending.strip())
    return found
