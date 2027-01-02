"""The docs build prepares each Ivy source for the submodule's converter.

The converter is not part of this repository, so ``_convert`` stands for it: it
follows the same three rules, and the pages are checked by what it makes of the
prepared source.
"""

import pytest

from panther.tools.docs_gen.ivy_pages import finish_ivy_page, prepare_ivy_source


def _convert(source: str) -> str:
    """Make a page as the submodule's ``ivy_to_md.py`` does.

    Args:
        source: The prepared source.

    Returns:
        The page, with the marks of the preparation taken out.
    """
    page, in_text = [], True
    for line in source.splitlines()[1:]:
        if not line.strip():
            page.append("")
            continue
        is_text = line.strip().startswith("#") and not line.strip().startswith("#-")
        if is_text != in_text:
            page.append("```")
        page.append(line.strip()[1:].removeprefix(" ") if is_text else line)
        in_text = is_text
    if not in_text:
        page.append("```")
    return finish_ivy_page("\n".join(page)).partition("\n---\n\n")[2]


def _page(*lines: str) -> list[str]:
    """Prepare and convert a source.

    Args:
        *lines: The source's lines below ``#lang``.

    Returns:
        The lines of its page.
    """
    return _convert(prepare_ivy_source("\n".join(["#lang ivy1.7", *lines]))).split("\n")


def test_empty_lines_part_text_and_code():
    """Without them, Markdown joins a fence to an indented line of the text."""
    assert _page("# text", "type t", "# more") == [
        "text",
        "",
        "```",
        "type t",
        "```",
        "",
        "more",
    ]


def test_an_indented_comment_stays_in_its_code():
    """Only a comment in the first column is text."""
    lines = ["action a = {", "    # why", "    x := 1;", "}"]

    assert _page(*lines) == ["", "```", *lines, "```"]


def test_native_code_keeps_its_preprocessor_lines():
    """Inside <<< and >>> a "#" opens no comment, also in the first column."""
    lines = ["<<< header", "#include <netinet/tcp.h>", "#ifdef A", ">>>"]

    assert _page(*lines, "# text") == ["", "```", *lines, "```", "", "text"]


@pytest.mark.parametrize("quote", ["    # not <<< a quote", "# nor <<< this"])
def test_a_comment_opens_no_native_code(quote):
    """What looks like the quote's start in a comment leaves the rest text."""
    assert _page(quote, "# text")[-1] == "text"


def test_a_first_line_of_content_is_kept():
    """The converter drops the first line unread, whatever it holds."""
    assert "why" in _convert(prepare_ivy_source("# why\ntype t"))


def test_a_last_line_without_an_end_gets_one():
    """Otherwise the closing fence stands at the end of the last code line."""
    assert prepare_ivy_source("#lang ivy1.7\ntype t").endswith("type t\n")


def test_rulers_and_tabs():
    """A line of "#" is no heading, and a tab stands for eight columns."""
    assert _page("#########", "# text", "\tx", "####")[:5] == [
        "",
        "text",
        "",
        "```",
        "        x",
    ]


@pytest.mark.parametrize(
    ("comment", "text"),
    [
        ("a <scenario> b", "a &lt;scenario> b"),
        ("a `<b>` c", "a `<b>` c"),
        ("1 < 2 <= 3", "1 < 2 <= 3"),
        ("<https://x.org>", "<https://x.org>"),
        ("    <code>", "    <code>"),
    ],
)
def test_a_word_in_angle_brackets_stays_visible(comment, text):
    """A browser would take it for a tag and show nothing."""
    assert _page(f"# {comment}") == [text]


@pytest.mark.parametrize("source", ["", "#lang ivy1.7", "#lang ivy1.7\n\n  \n"])
def test_a_source_without_content_has_no_page(source):
    """Its page would be empty."""
    assert prepare_ivy_source(source) == ""


@pytest.mark.parametrize("before", ["", "\n\n"])
def test_the_settings_of_a_source_stay_settings(before):
    """The Ivy manual's sources name their page's title between two rulers."""
    page = f"{before}---\nlayout: page\ntitle: A title\n---\n\nText\n"

    assert finish_ivy_page(page) == (
        "---\nlayout: page\ntitle: A title\nsearch:\n  exclude: true\n---\n\n\nText\n"
    )


def test_a_line_before_the_settings_stays_text():
    """Three sources open with a comment, which their pages show as a line."""
    page = "\n\nA note\n\n\n---\nlayout: page\ntitle: A title\n---\n\nText\n"

    assert finish_ivy_page(page) == (
        "---\nlayout: page\ntitle: A title\nsearch:\n  exclude: true\n---\n\n"
        "A note\n\n\n\nText\n"
    )


@pytest.mark.parametrize(
    "page",
    [
        "Text\n\n---\nkey: value\n---\n",
        "---\n\nkey: value\n\n---\n",
        "Text\n\nMore\n\n---\nlayout: page\n---\n",
    ],
)
def test_a_ruler_opens_no_settings(page):
    """Rulers further down, or around other text, are part of the page."""
    assert finish_ivy_page(page).endswith(f"\n---\n\n{page}")


def test_the_page_is_left_out_of_the_search():
    """The front matter is the one that the theme's search plugin reads."""
    assert finish_ivy_page("text").startswith("---\nsearch:\n  exclude: true\n---\n")
