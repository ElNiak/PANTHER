"""PANTHER documentation mkdocs tools.

This module contains mkdocs-related documentation tools. The ``gen_*``
modules are mkdocs-gen-files scripts that do their work when they are
loaded, so the package does not import them; mkdocs.yml runs them by path.
The two tools, ``fix_encoding`` and ``fix_markdown_links``, load on first
access as attributes of the package, so ``python -m`` runs either one without
the package having imported it first.
"""

from importlib import import_module

# Define the public API
__all__ = [
    "fix_encoding",
    "fix_markdown_links",
]


def __getattr__(name):
    """Load one of the two tools when it is first read from the package.

    Args:
        name: The attribute read from the package.

    Returns:
        The tool's module.

    Raises:
        AttributeError: If ``name`` is not one of the two tools.
    """
    if name in __all__:
        return import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    """List the package's names, the two tools included before either loads.

    ``dir()`` and introspection that builds on it, such as
    ``inspect.getmembers``, then find both tools even while neither is loaded.

    Returns:
        The sorted names of the package's globals and of ``__all__``.
    """
    return sorted(set(globals()) | set(__all__))
