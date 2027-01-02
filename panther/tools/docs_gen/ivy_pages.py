r"""Prepare Ivy sources for the converter that the panther_ivy submodule brings.

``ivy_to_md.py`` turns every line that opens with ``#`` into text and puts the
lines between in fenced blocks. It takes no account of C++ inside ``<<<`` and
``>>>``, of a comment that belongs to the code around it, or of what Markdown
makes of a fence without an empty line before it. The converter stays as the
submodule has it: the documentation build hands it a copy of each source, which
``prepare_ivy_source`` has changed so that the page comes out right, and
``finish_ivy_page`` takes the marks of that preparation out of the page.
"""

import re

#: Put before a line of code that opens with "#", so that the converter does
#: not take it for text. No source holds this control character.
_CODE_MARK = "\x01"

_FENCE = ("```", "~~~")
_NATIVE_QUOTE_RE = re.compile(r"<<<|>>>")
_INLINE_CODE_SPLIT_RE = re.compile(r"(`+[^`]*`+)")
# A "<" that Markdown would read as the start of a tag; an address in angle
# brackets is a link and stays one.
_TAG_START_RE = re.compile(r"<(?=[A-Za-z/!?])(?!https?:)")
# The settings that the sources of the Ivy manual bring for its own website,
# such as the page's title: "key: value" lines between two rulers of dashes, the
# first of them always the layout. One line of text may stand before them.
_FRONT_MATTER_RE = re.compile(
    r"\s*(\S.*\n\s*)?---[ \t]*\n(layout:.*\n(?:[A-Za-z][\w-]*:.*\n)*)---[ \t]*(?:\n|$)"
)


def _escape_tags(comment: str) -> str:
    """Write out each ``<`` of a comment that a browser would take for a tag.

    Args:
        comment: One line of text, without its ``#``.

    Returns:
        The line; what stands in backticks or is indented as code is unchanged.
    """
    if comment.startswith(("     ", "\t", " \t")) or comment.count("`") % 2:
        return comment
    parts = _INLINE_CODE_SPLIT_RE.split(comment)
    parts[::2] = [_TAG_START_RE.sub("&lt;", part) for part in parts[::2]]
    return "".join(parts)


def _is_native_after(line: str, native: bool) -> bool:
    """Say whether the line after this one is inside a native C++ quote.

    Args:
        line: A line of code.
        native: Whether this line begins inside one.

    Returns:
        True between ``<<<`` and ``>>>``.
    """
    if not native and line.lstrip().startswith("#"):
        return False
    for quote in _NATIVE_QUOTE_RE.findall(line):
        native = quote == "<<<"
    return native


def prepare_ivy_source(source: str) -> str:
    """Change an Ivy source so that ``ivy_to_md.py`` makes a readable page of it.

    Text is only what follows a ``#`` in the first column, outside a native C++
    quote; an indented comment stays in the code it describes. The first line,
    which the converter drops unread, is kept when it is not ``#lang``. Code
    and text are parted by an empty line, tabs in the code become spaces, and a
    ruler of ``#`` signs becomes an empty line, not an empty heading.

    Args:
        source: The source's text.

    Returns:
        The text to convert, or the empty string when the source holds nothing
        but its ``#lang`` line.
    """
    lines = source.split("\n")
    if lines[0].startswith("#lang"):
        lines = lines[1:]
    if not any(line.strip() for line in lines):
        return ""
    if not lines[-1]:
        lines.pop()

    prepared = ["#lang"]
    in_code = native = in_text_fence = False
    for line in lines:
        if not line.strip():
            prepared.append("")
        elif native or not line.startswith("#") or line.startswith("#-"):
            if not in_code:
                prepared.append("")
            in_code = True
            native = _is_native_after(line, native)
            mark = _CODE_MARK if line.lstrip().startswith("#") else ""
            prepared.append(mark + line.expandtabs(8))
        else:
            if in_code:
                prepared.append("#")  # an empty line of text, after the fence
            in_code = False
            comment = line[1:]
            if comment.strip().startswith(_FENCE):
                in_text_fence = not in_text_fence
            elif not in_text_fence:
                comment = "" if not comment.strip("# \t\r") else _escape_tags(comment)
            prepared.append(f"#{comment}")
    return "\n".join(prepared) + "\n"


def finish_ivy_page(page: str) -> str:
    """Take the marks of the preparation out of a converted page.

    The page is also kept out of the search: the many models would fill the
    first results of most searches, before the written documentation. Settings
    that the source brings, such as ``title``, join this one in the page's front
    matter; only there are they settings, and not text of the page. A line of
    text before them stays in the page.

    Args:
        page: What the converter wrote.

    Returns:
        The page's Markdown, with its front matter.
    """
    page = page.replace(_CODE_MARK, "")
    settings = ""
    if own := _FRONT_MATTER_RE.match(page):
        settings = own[2]
        page = (own[1] or "") + page[own.end() :]
    return f"---\n{settings}search:\n  exclude: true\n---\n\n{page}"
