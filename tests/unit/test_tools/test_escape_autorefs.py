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
