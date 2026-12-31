"""HighlightLabel — a label that highlights matching substrings.

Renders text as HTML in which every case-insensitive occurrence of a query
is wrapped in a ``<span class="panther-highlight">`` (styled by the page
layout), making it useful for search result highlighting in cards, tables
and detail views.

Example::

    from panther.webapp.components.display.highlight_label import highlight_label

    highlight_label("Hello World", "world", "my-class")
    # Renders: Hello <span class="panther-highlight">World</span>
"""

import html
import re

from nicegui import ui


def highlight_html(text: object, query: str = "") -> str:
    """Return escaped HTML with every query match wrapped in a highlight span.

    The query is matched case-insensitively against the raw text, before it is
    escaped, so a match never falls inside an entity the escaping adds (a query
    of ``amp`` does not match the ``&amp;`` that stands for ``&``) and a query
    holding ``<`` or ``&`` matches those characters.

    Args:
        text: The text to render; it is converted with ``str``.
        query: The substring to highlight; an empty query highlights nothing.

    Returns:
        The escaped text, with each match wrapped in
        ``<span class="panther-highlight">``.
    """
    raw = str(text)
    if not query:
        return html.escape(raw)

    pattern = re.compile(re.escape(query), re.IGNORECASE)
    parts = []
    end = 0
    for match in pattern.finditer(raw):
        parts.append(html.escape(raw[end : match.start()]))
        parts.append(
            f'<span class="panther-highlight">{html.escape(match.group(0))}</span>'
        )
        end = match.end()
    parts.append(html.escape(raw[end:]))
    return "".join(parts)


def live_status(text: str = "") -> ui.label:
    """Render an inline status message suitable for dynamic filter feedback."""
    return (
        ui.label(text)
        .classes("panther-inline-status text-caption text-grey-7")
        .props("role=status aria-live=polite")
    )


def highlight_label(text: str, query: str = "", extra_classes: str = "") -> ui.html:
    """Render *text* with each match of *query* highlighted.

    The search is case-insensitive. Each occurrence of *query* inside *text*
    is wrapped in a highlight span by ``highlight_html``. If *query* is empty,
    the text is rendered as-is.

    Args:
        text: The full text string to display.
        query: The search term to highlight.
        extra_classes: Additional CSS classes to apply to the element
            (e.g., ``"text-body2"``).

    Returns:
        The ``ui.html`` element holding the highlighted text.
    """
    # highlight_html escapes the whole text and adds only its own spans, so the
    # browser-side sanitizer has nothing to remove.
    label = ui.html(highlight_html(text, query), sanitize=False)
    if extra_classes:
        label.classes(extra_classes)
    return label


class HighlightLabel:
    """Component wrapper for ``highlight_label``, for class-style callers."""

    @staticmethod
    def render(text: str, query: str = "", extra_classes: str = "") -> ui.html:
        """Render a highlighted label (alias for the module-level function)."""
        return highlight_label(text, query, extra_classes)
