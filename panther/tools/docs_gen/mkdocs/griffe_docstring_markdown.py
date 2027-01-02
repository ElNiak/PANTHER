"""Griffe extension that hands each docstring to Markdown as Markdown.

The docstrings are written for readers of the source, and those of the click
commands for ``--help``. ``docstring_to_markdown`` says what it changes.
"""

from typing import Any

import griffe

from panther.tools.docs_gen.docstring_markdown import docstring_to_markdown


class DocstringMarkdownExtension(griffe.Extension):
    """Rewrite every docstring of the loaded package for Markdown.

    Listed after griffe_pydantic in mkdocs.yml, which makes the docstrings of
    a model's fields from their descriptions once the package is loaded.
    """

    def on_package(self, *, pkg: griffe.Module, **kwargs: Any) -> None:
        """Rewrite the docstrings of the package and of all it holds.

        Args:
            pkg: The package griffe just finished loading.
            **kwargs: The hook's other arguments, which this hook does not read.
        """
        self._rewrite(pkg)

    def _rewrite(self, obj: griffe.Object) -> None:
        if obj.docstring is not None:
            obj.docstring.value = docstring_to_markdown(obj.docstring.value)
        for member in obj.members.values():
            # An alias shows the docstring of its target, which is rewritten
            # where it stands
            if not member.is_alias:
                self._rewrite(member)
