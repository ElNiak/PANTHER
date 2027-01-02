"""``escape_autorefs`` leaves fenced code alone and keeps inline code as text.

The docs build runs it on every page of panther_ivy, whose brackets and inline
code mkdocs would otherwise take for references.
"""

import pytest

from panther.tools.docs_gen.link_rewriting import escape_autorefs

_CODE = "x = a[i]\ny = `b`"

# Each opens and closes a block around _CODE; what else each holds is code too.
_FENCED = {
    "backticks": f"```\n{_CODE}\n```",
    "tildes": f"~~~\n{_CODE}\n~~~",
    "tildes-with-a-language": f"~~~python\n{_CODE}\n~~~",
    "indented-tildes": f"- item\n\n  ~~~\n  {_CODE}\n  ~~~",
    "backticks-inside-tildes": f"~~~\n```\n{_CODE}\n~~~",
    "tildes-inside-backticks": f"```\n~~~\n{_CODE}\n```",
    "three-inside-four": f"````\n```\n{_CODE}\n````",
    "closed-by-a-longer-run": f"~~~\n{_CODE}\n~~~~",
}


@pytest.mark.parametrize("name", _FENCED)
def test_a_fenced_block_is_left_alone_and_the_text_after_it_is_not(name):
    """The block keeps its characters; the same text after its end is escaped."""
    escaped = escape_autorefs(f"{_FENCED[name]}\n{_CODE}\n")

    assert escaped == f"{_FENCED[name]}\nx = a\\[i\\]\ny = <code>b</code>\n"


@pytest.mark.parametrize(
    ("span", "expected"),
    [
        ("`a<b>`", "<code>a&lt;b&gt;</code>"),
        ("`x && y`", "<code>x &amp;&amp; y</code>"),
        ("`&lt;`", "<code>&amp;lt;</code>"),
        ("`'a' \"b\"`", "<code>'a' \"b\"</code>"),
    ],
)
def test_the_html_in_inline_code_is_escaped(span, expected):
    """A browser shows the characters the backticks held; quotes stay as they are."""
    assert escape_autorefs(f"see {span} here") == f"see {expected} here"


def test_html_outside_inline_code_is_left_alone():
    """Only a span that becomes a ``<code>`` element is escaped."""
    assert escape_autorefs("a <b>c</b> & d") == "a <b>c</b> & d"


def test_code_marked_by_indentation_is_left_alone():
    """Four spaces after an empty line are code, also after an empty line in it."""
    code = f"    {_CODE.splitlines()[0]}\n\n    `b`"

    assert escape_autorefs(f"a[i]:\n\n{code}\n\na[i]\n") == (
        f"a\\[i\\]:\n\n{code}\n\na\\[i\\]\n"
    )


@pytest.mark.parametrize("opener", ["- item", "1. item", "!!! note"])
def test_indented_text_of_an_item_or_a_note_is_escaped(opener):
    """Below a list item or an admonition the same four spaces are text."""
    assert escape_autorefs(f"{opener}\n\n    a[i]") == f"{opener}\n\n    a\\[i\\]"


def test_inline_code_can_end_on_the_next_line_of_its_paragraph():
    """Pairing the backticks line by line would take the text between for code."""
    assert escape_autorefs("is `a *\nb` and `c`") == (
        "is <code>a *\nb</code> and <code>c</code>"
    )
    assert escape_autorefs("a ` b\n\nc ` d") == "a ` b\n\nc ` d"


def test_a_term_with_brackets_and_parentheses_is_no_link():
    """Ivy's ``repr[m0](A1)`` would become a link to a page A1; a link stays one."""
    assert escape_autorefs("repr[m0](A1)") == "repr\\[m0\\](A1)"
    assert escape_autorefs("[m0](a.md)") == "[m0](a.md)"
