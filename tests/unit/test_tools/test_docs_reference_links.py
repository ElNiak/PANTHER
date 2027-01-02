"""The docs build writes reference links as inline links, which its helpers know."""

import pytest

from panther.tools.docs_gen.link_rewriting import (
    copy_md_rewriting_links,
    inline_reference_links,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[a][k]\n\n[k]: https://x.org\n", "[a](https://x.org)\n\n"),
        ("[a\nb][K]\n\n  [k]: b.md", "[a\nb](b.md)\n\n"),
        ("[k][]\n\n[k]: b.md\n", "[k](b.md)\n\n"),
        (
            "[C][k]\n\n[k]: https://x.org/C_(language)\n",
            "[C](https://x.org/C_(language))\n\n",
        ),
    ],
    ids=["one-line", "two-lines", "own-key", "parentheses"],
)
def test_a_link_gets_the_target_of_its_key(text, expected):
    """The definition goes: with its brackets escaped it would be text."""
    assert inline_reference_links(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "the bits bfe[3][0] of x\n",
        "[a][k]\n",
        "[k]: https://x.org\n",
        "a note[^1]\n\n[^1]: text\n",
    ],
    ids=["ivy-term", "no-definition", "unused", "footnote"],
)
def test_other_brackets_stay_as_they_are(text):
    """Only a link whose key is defined on the page is one."""
    assert inline_reference_links(text) == text


def test_a_copy_reads_an_inlined_link_as_it_reads_any_other(tmp_path):
    """A link to a page of the manual's old website leads to the page of this one."""
    source = tmp_path / "a.md"
    source.write_text("[b][k] and [c][l]\n\n[k]: b.html\n[l]: gone.html\n")
    (tmp_path / "b.md").write_text("# B\n")

    copy_md_rewriting_links(source, tmp_path / "copy.md")

    assert (tmp_path / "copy.md").read_text() == "[b](b.md) and c\n\n"
