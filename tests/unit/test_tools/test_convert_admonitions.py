"""GitHub callouts become MkDocs admonitions, except where they are an example."""

import pytest

from panther.tools.docs_gen.convert_admonitions import github_to_mkdocs


def test_a_callout_becomes_an_admonition():
    """Its second line, in quotes, is the title."""
    assert (
        github_to_mkdocs('> [!NOTE]\n> "Title"\n> Text.\n')
        == '!!! note "Title"\n    Text.\n'
    )


@pytest.mark.parametrize("fence", ["```", "~~~", "````"])
def test_a_callout_in_a_code_block_stays(fence):
    """The contribution guide shows the syntax that an author has to write."""
    example = f"{fence}markdown\n> [!NOTE]\n> Text.\n{fence}\n"

    assert github_to_mkdocs(f"{example}> [!TIP]\n> Real.\n") == (
        f"{example}!!! tip\n    Real.\n"
    )
