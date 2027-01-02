"""Turn a docstring's reST habits into the Markdown that the API pages read.

mkdocstrings hands the text of a docstring to Markdown. There a word in angle
brackets is an HTML tag, which a browser does not show; ``<script>`` even ends
the page. A name such as ``__init__`` is bold, without its underscores. A list
needs an empty line before it, and ``::`` and the roles of Sphinx are plain
characters. ``docstring_to_markdown`` rewrites these and leaves code as it is.

Click prints a paragraph that opens with a line holding only the backspace
character as it is written, line by line; such a paragraph keeps its lines.
"""

import re
import textwrap

#: Click's no-rewrap marker: a line that holds only this character.
CLICK_NO_REWRAP_MARKER = "\b"

# The Google sections made of items, whose text continues eight columns in.
_ITEM_SECTIONS = frozenset(
    {
        "args",
        "arguments",
        "attributes",
        "classes",
        "exceptions",
        "functions",
        "keyword args",
        "keyword arguments",
        "methods",
        "modules",
        "other parameters",
        "parameters",
        "params",
        "raises",
        "receives",
        "warns",
        "yields",
    }
)
# What griffe takes for the title of a section or an admonition.
_TITLE_RE = re.compile(r"(\w[\s\w-]*):(\s+\S.*)?\s*$")
_LIST_ITEM_RE = re.compile(r"\s*(?:[-*+•]|\d+[.)])\s+\S")
# A key of a YAML example, whose list has to stay where it is.
_YAML_KEY_RE = re.compile(r"\s*[a-z][\w.-]*:\s*$")
_FENCES = ("```", "~~~")
# A line of the first column that opens a section of a package's docstring.
_HEADING_RE = re.compile(r"([^\s:`-].*?)(::?)")

_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)", re.DOTALL)
_TAG_RE = re.compile(r"<(?=[A-Za-z/!?])(?!(?:https?|mailto):)")
# Two underscores on both sides would make a name bold.
_DUNDER_RE = re.compile(r"(?<![\w`.])__\w+__(?![\w`])")
_ROLE_RE = re.compile(
    r":(?:py:)?(?:attr|class|const|data|doc|exc|func|meth|mod|obj|ref):"
    r"`(?P<short>~)?(?P<text>[^`]+)`"
)
_ROLE_TITLE_RE = re.compile(r"(.*\S)\s*<[^<>]+>$", re.DOTALL)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _role_to_code(match: re.Match) -> str:
    """Write a Sphinx role as inline code: its title, or the name it points to."""
    text = match["text"]
    title = _ROLE_TITLE_RE.fullmatch(text)
    if title:
        text = title[1]
    elif match["short"]:
        text = text.rpartition(".")[2]
    return f"`{text}`"


def _escape_names(text: str) -> str:
    """Show ``<word>`` and ``__word__`` as they are written, outside inline code."""

    def escape(part: str) -> str:
        return _DUNDER_RE.sub(r"`\g<0>`", _TAG_RE.sub("&lt;", part))

    parts, end = [], 0
    for span in _CODE_SPAN_RE.finditer(text):
        parts += [escape(text[end : span.start()]), span.group()]
        end = span.end()
    parts.append(escape(text[end:]))
    return "".join(parts)


class _Converter:
    """One pass over a docstring's lines.

    Attributes:
        out: The Markdown written so far, in blocks.
        text: The lines of the paragraph that is being read.
        base: The column at which the running text of the current section
            stands; four columns further right, after an empty line, is code.
        items: Whether the current section is made of items.
        shift: How far the current list moves left.
        list_indent: The column of the current list's items; None outside one.
        keeps_lines: Whether click prints the paragraph line by line.
    """

    def __init__(self) -> None:
        self.out: list[str] = []
        self.text: list[str] = []
        self.base = 0
        self.items = False
        self.shift = 0
        self.list_indent: int | None = None
        self.keeps_lines = False

    def close_paragraph(self) -> None:
        """Write the paragraph, its roles and angle brackets made plain."""
        if self.text:
            if self.keeps_lines and self.list_indent is None:
                # Two spaces at its end keep a line apart from the next
                self.text = [f"{line}  " for line in self.text[:-1]] + self.text[-1:]
            text = _ROLE_RE.sub(_role_to_code, "\n".join(self.text))
            self.out.append(_escape_names(text))
            self.text = []

    def write_code(self, line: str) -> None:
        """Write a line of code as it is."""
        self.close_paragraph()
        self.out.append(line)

    def write_text(self, line: str, previous: str, after_blank: bool) -> None:
        """Add a line of text to the paragraph.

        Args:
            line: The line.
            previous: The line before it in the docstring.
            after_blank: Whether that line is empty.
        """
        indent = _indent(line)
        if _LIST_ITEM_RE.match(line):
            if self.list_indent is None or indent < self.list_indent:
                self._open_list(line, previous, after_blank)
            if line.lstrip().startswith("•"):
                line = line.replace("•", "-", 1)
        elif (
            after_blank and self.list_indent is not None and indent <= self.list_indent
        ):
            self.list_indent, self.shift = None, 0
        if line.endswith("::"):
            line = line[:-1]
        self.text.append(line[self.shift :])

    def _open_list(self, line: str, previous: str, after_blank: bool) -> None:
        """Part a list from the line that introduces it."""
        self.list_indent, self.shift = _indent(line), 0
        if after_blank or not previous or _YAML_KEY_RE.match(previous):
            return
        if self.base and _indent(previous) == 0:
            return  # below the title of its section, where a list may begin
        # The text before it can be the head of an item, whose text continues
        # further right
        column = _indent(previous)
        if self.items and column == 4:
            column = self.base
        self.shift = max(0, self.list_indent - column)
        self.text.append("")


def docstring_to_markdown(docstring: str) -> str:
    """Rewrite a Google-style docstring so that Markdown shows what it says.

    Click's marker lines go. Outside code, a ``<word>`` and a ``__word__`` stay
    visible, a list gets the empty line it needs, ``•`` becomes ``-``, a ``::``
    at the end of a line becomes ``:`` and a Sphinx role becomes inline code.
    Fenced and indented blocks, what follows a ``::``, and interpreter sessions
    are code and stay as they are.

    Args:
        docstring: The docstring, without the indentation of its source.

    Returns:
        The same docstring for Markdown.
    """
    lines = docstring.split("\n")
    marked = {
        # where the line after each marker is once the markers are gone
        number - before
        for before, number in enumerate(
            i for i, line in enumerate(lines) if line.strip() == CLICK_NO_REWRAP_MARKER
        )
    }
    lines = [line for line in lines if line.strip() != CLICK_NO_REWRAP_MARKER]
    converter = _Converter()
    fence = literal = None
    in_code = in_session = False
    previous = ""
    for number, line in enumerate(lines):
        stripped, indent = line.strip(), _indent(line)
        after_blank = not previous.strip()
        if number in marked:
            converter.close_paragraph()
            converter.keeps_lines = True
        if fence is not None:
            converter.write_code(line)
            if stripped.startswith(fence):
                fence = None
        elif not stripped:
            converter.close_paragraph()
            converter.out.append(line)
            converter.keeps_lines = in_session = False
        elif literal is not None and indent > literal:
            converter.write_code(line)
        elif stripped.startswith(_FENCES):
            converter.write_code(line)
            fence = stripped[:3]
        elif in_session or stripped.startswith(">>>"):
            in_session = True
            converter.write_code(line)
        else:
            literal = None
            following = lines[number + 1] if number + 1 < len(lines) else ""
            if indent == 0:
                title = _TITLE_RE.match(line)
                opens = bool(title and after_blank and following.startswith(" "))
                converter.items = opens and title[1].lower() in _ITEM_SECTIONS
                converter.base = (8 if converter.items else 4) if opens else 0
            in_code = (
                (after_blank or in_code)
                and indent >= converter.base + 4
                and converter.list_indent is None
            )
            if in_code:
                converter.write_code(line)
            else:
                if stripped.endswith("::"):
                    literal = indent
                converter.write_text(line, previous, after_blank)
        previous = line
    converter.close_paragraph()
    return "\n".join(converter.out)


def docstring_to_page(docstring: str) -> str:
    """Turn a package's docstring into a page, with a heading for each section.

    The first line becomes the page's title. A line in the first column that
    ends with ``:`` or ``::`` and has indented lines below it becomes a heading;
    what is below it becomes text, or a code block after ``::``.

    Args:
        docstring: The docstring, without the indentation of its source.

    Returns:
        The page's Markdown.
    """
    title, _, body = docstring.partition("\n")
    page = [f"# {title.rstrip('.')}", ""]
    lines = body.split("\n")
    while lines:
        line = lines.pop(0)
        heading = _HEADING_RE.fullmatch(line)
        block = []
        while heading and lines and (not lines[0].strip() or lines[0][0] == " "):
            block.append(lines.pop(0))
        if not any(part.strip() for part in block):
            page += [line, *block]
            continue
        text = textwrap.dedent("\n".join(block)).strip("\n")
        if heading[2] == "::":
            text = f"```text\n{text}\n```"
        page += [f"## {heading[1]}", "", text, ""]
    return docstring_to_markdown("\n".join(page))
