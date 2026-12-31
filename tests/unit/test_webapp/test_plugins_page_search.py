"""The plugins page's search filters the cards and highlights each match.

The page is rendered with real NiceGUI elements in a bare client; only the
plugin service is replaced, by one that lists three fake plugins.  Without a
query every card comes from ``plugin_card``; with one, from the page's
``_search_match_card``, which must show what ``plugin_card`` shows (the
80-character cut, the ``+N`` badges) and open the same detail drawer.
"""

import html
import importlib
import re
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from nicegui import Client, ui

from panther.webapp.components.display.highlight_label import (
    HighlightLabel,
    highlight_html,
)

HIGHLIGHT = '<span class="panther-highlight">{}</span>'
TAG = re.compile(r"<[^>]+>")

PLUGINS = [
    SimpleNamespace(
        name="picoquic",
        type="iut",
        status="active",
        description="Fast QUIC implementation",
        supported_protocols=["quic", "http3"],
        capabilities=["retry"],
    ),
    SimpleNamespace(
        name="docker_compose",
        type="network_environment",
        status="loaded",
        description="Docker-based environment",
        supported_protocols=[],
        capabilities=["tls"],
    ),
    SimpleNamespace(
        name="ivy",
        type="tester",
        status="discovered",
        description="Formal tester with TLS checks",
        supported_protocols=["quic"],
        capabilities=[],
    ),
]


@pytest.fixture
def client(render_client):
    """Yield a NiceGUI client to render into; ``render_client`` cleans it up."""
    with render_client("/plugins-page-search") as rendered:
        yield rendered


@pytest.fixture
def plugins_module():
    """Return the plugins page module now in sys.modules."""
    return importlib.import_module("panther.webapp.pages.plugins")


@pytest.fixture
def service():
    """Return the stand-in plugin service, which lists three fake plugins."""
    service = MagicMock()
    service.list_plugins.return_value = PLUGINS
    service.get_plugin_manifest.return_value = None
    return service


@pytest.fixture
def card_calls(monkeypatch, plugins_module):
    """Record which card function renders each plugin, by plugin name.

    Both functions still render their card; the record only names them.
    """
    calls = []
    plugin_card = plugins_module.plugin_card
    search_match_card = plugins_module._search_match_card

    def recorded_plugin_card(plugin, on_click):
        calls.append(("plugin_card", plugin.name))
        return plugin_card(plugin, on_click=on_click)

    def recorded_search_match_card(plugin, query, on_click):
        calls.append(("_search_match_card", plugin.name))
        return search_match_card(plugin, query, on_click=on_click)

    monkeypatch.setattr(plugins_module, "plugin_card", recorded_plugin_card)
    monkeypatch.setattr(
        plugins_module, "_search_match_card", recorded_search_match_card
    )
    return calls


@pytest.fixture
def plugins_page(monkeypatch, client, plugins_module, service):
    """Render the plugins page with three fake plugins; return the client."""
    monkeypatch.setattr(plugins_module, "PluginService", lambda: service)
    plugins_module.content()
    return client


def _search(client: Client, query: str) -> None:
    """Type *query* into the page's one search input."""
    (search_input,) = [
        e for e in client.layout.descendants() if isinstance(e, ui.input)
    ]
    search_input.value = query


def _cards(client: Client) -> list[ui.card]:
    """Return the plugin cards the grid shows."""
    return [
        e
        for e in client.layout.descendants()
        if isinstance(e, ui.card) and "plugin-card" in e.classes
    ]


def _texts(card: ui.card) -> list[str]:
    """Return the visible texts of *card*, with highlight markup removed."""
    texts = []
    for e in card.descendants():
        if isinstance(e, ui.html):
            texts.append(html.unescape(TAG.sub("", e.content)))
        elif isinstance(e, (ui.label, ui.badge)) and e.text:
            texts.append(e.text)
    return texts


def _highlighted(card: ui.card) -> list[str]:
    """Return the HTML of every element of *card* that holds a highlight."""
    return [
        e.content
        for e in card.descendants()
        if isinstance(e, ui.html) and "panther-highlight" in e.content
    ]


def _names(client: Client) -> list[str]:
    return [_texts(card)[0] for card in _cards(client)]


def test_search_keeps_only_the_matching_cards(plugins_page):
    _search(plugins_page, "tls")

    assert _names(plugins_page) == ["docker_compose", "ivy"]


def test_search_highlights_each_match_on_the_card(plugins_page):
    _search(plugins_page, "QUIC")

    assert _names(plugins_page) == ["picoquic", "ivy"]
    picoquic, ivy = _cards(plugins_page)
    assert _highlighted(picoquic) == [
        "pico" + HIGHLIGHT.format("quic"),
        "Fast " + HIGHLIGHT.format("QUIC") + " implementation",
        HIGHLIGHT.format("quic"),
    ]
    assert _highlighted(ivy) == [HIGHLIGHT.format("quic")]
    assert "Active" in _texts(picoquic)


def test_search_highlights_a_capability_match(plugins_page):
    _search(plugins_page, "retr")

    (picoquic,) = _cards(plugins_page)
    assert _highlighted(picoquic) == [HIGHLIGHT.format("retr") + "y"]


def test_empty_search_shows_every_card_without_highlight(plugins_page):
    _search(plugins_page, "quic")
    _search(plugins_page, "")

    assert _names(plugins_page) == ["picoquic", "docker_compose", "ivy"]
    assert all(_highlighted(card) == [] for card in _cards(plugins_page))


def test_an_empty_query_renders_every_card_through_plugin_card(
    card_calls, plugins_page
):
    """Clearing the search renders each plugin with ``plugin_card`` again."""
    _search(plugins_page, "quic")
    assert card_calls[-2:] == [
        ("_search_match_card", "picoquic"),
        ("_search_match_card", "ivy"),
    ]
    card_calls.clear()

    _search(plugins_page, "")

    assert card_calls == [
        ("plugin_card", "picoquic"),
        ("plugin_card", "docker_compose"),
        ("plugin_card", "ivy"),
    ]


def _click(card: ui.card) -> None:
    """Fire every click handler NiceGUI holds for *card*."""
    handlers = [
        listener.handler
        for listener in card._event_listeners.values()
        if listener.type == "click"
    ]
    assert handlers, "the card has no click handler"
    for handler in handlers:
        handler()


def test_clicking_a_searched_card_opens_that_plugins_details(
    monkeypatch, plugins_module, service, plugins_page
):
    """A card shown for a query opens the detail drawer for its own plugin."""
    shown = []
    monkeypatch.setattr(
        plugins_module,
        "render_plugin_detail",
        lambda _container, plugin, on_close, manifest: shown.append(plugin.name),
    )
    _search(plugins_page, "tls")
    docker_compose, ivy = _cards(plugins_page)

    _click(ivy)
    _click(docker_compose)

    assert shown == ["ivy", "docker_compose"]
    assert [c.args for c in service.get_plugin_manifest.call_args_list] == [
        ("ivy",),
        ("docker_compose",),
    ]


LONG_PLUGIN = SimpleNamespace(
    name="quant",
    type="iut",
    status="active",
    description="A QUIC implementation, " + "and more " * 10,
    supported_protocols=["quic", "http3", "hq", "h3-29", "quic-v2"],
    capabilities=["retry", "migration", "0rtt", "ecn"],
)


def _shown(card: ui.card) -> list[tuple]:
    """Return what *card* shows, element by element, without highlight markup.

    A text is a label in ``plugin_card`` and a ``ui.html`` in the searched
    card, and a searched badge holds its text in a ``ui.html`` child, so each
    text is read as shown, whichever element holds it.
    """

    def text(element):
        if isinstance(element, ui.html):
            return html.unescape(TAG.sub("", element.content))
        inner = [e for e in element.descendants() if isinstance(e, ui.html)]
        return element.text or "".join(text(e) for e in inner)

    shown = []
    for element in card.descendants():
        if isinstance(element, ui.badge):
            shown.append(
                (
                    "badge",
                    text(element),
                    element.props.get("color"),
                    "outline" in element.props,
                )
            )
        elif isinstance(element, (ui.label, ui.html)):
            parent = element.parent_slot.parent
            if not isinstance(parent, ui.badge):
                shown.append(("text", text(element), tuple(element.classes)))
        elif isinstance(element, ui.row):
            shown.append(("row", tuple(element.classes)))
    return shown


@pytest.mark.parametrize("query", ["quic", "a", "zzz"])
def test_a_searched_card_shows_what_plugin_card_shows(plugins_module, client, query):
    """The copied card keeps plugin_card's texts, cut, badges and classes.

    The plugin has a description past the 80-character cut and more than
    three protocols and capabilities, so the ``...`` and both ``+N`` badges
    are compared too.
    """
    original = plugins_module.plugin_card(LONG_PLUGIN, on_click=lambda _: None)
    searched = plugins_module._search_match_card(
        LONG_PLUGIN, query, on_click=lambda _: None
    )

    assert _shown(searched) == _shown(original)
    assert ("badge", "+2", "indigo", True) in _shown(original)
    assert ("badge", "+1", "blue-grey", True) in _shown(original)


def test_a_dot_query_does_not_highlight_the_dots_the_cut_appends(
    plugins_module, client
):
    """Only the description's own dot is highlighted, not the cut's ``...``."""
    plugin = SimpleNamespace(name="v1", status="active", description="v1.0 " + "z" * 90)

    card = plugins_module._search_match_card(plugin, ".", on_click=lambda _: None)

    assert _highlighted(card) == [
        "v1" + HIGHLIGHT.format(".") + "0 " + "z" * 75 + "..."
    ]


def test_highlight_label_renders_its_match_with_the_given_classes(client):
    element = HighlightLabel.render("QUIC over quic", "quic", "text-body2")

    assert element.content == (
        HIGHLIGHT.format("QUIC") + " over " + HIGHLIGHT.format("quic")
    )
    assert "text-body2" in element.classes


def test_highlight_label_escapes_its_text(client):
    element = HighlightLabel.render("<b>quic</b>", "quic")

    assert element.content == "&lt;b&gt;" + HIGHLIGHT.format("quic") + "&lt;/b&gt;"


def test_highlight_never_matches_inside_an_escaped_entity():
    assert highlight_html("Q & A", "amp") == "Q &amp; A"


def test_highlight_matches_a_character_the_escaping_rewrites():
    assert highlight_html("Q & A", "&") == "Q " + HIGHLIGHT.format("&amp;") + " A"
