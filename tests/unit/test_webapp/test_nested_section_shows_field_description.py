"""A nested section of a PydanticForm shows its field description."""

import pytest
from nicegui import Client, ui
from pydantic import BaseModel, Field

from panther.webapp.components.forms.pydantic_form import FormConfig, PydanticForm

DESCRIPTION = "Settings of the inner section"


class Inner(BaseModel):
    """A small sub-model rendered as a nested section."""

    level: int = 0


class Described(BaseModel):
    """A model whose nested section carries a description, a default and a hint."""

    inner: Inner = Field(
        default=Inner(),
        description=DESCRIPTION,
        json_schema_extra={"hint": "Leave it as it is"},
    )


class Undescribed(BaseModel):
    """A model whose nested section carries no description."""

    inner: Inner = Field(default_factory=Inner)


BLANK_DESCRIPTIONS = ["   ", "\n\t "]


def _with_description(description: str) -> type[BaseModel]:
    """Return a model whose nested section carries the given description."""

    class WithDescription(BaseModel):
        """A model with one nested section."""

        inner: Inner = Field(default_factory=Inner, description=description)

    return WithDescription


@pytest.fixture
def client(render_client):
    """Yield a NiceGUI client to render into; ``render_client`` cleans it up."""
    with render_client("/nested-section-shows-field-description") as rendered:
        yield rendered


def _section(client: Client) -> ui.element:
    sections = [e for e in client.layout.descendants() if "pf-section" in e.classes]
    assert len(sections) == 1
    return sections[0]


def _labels(element: ui.element) -> list[ui.label]:
    return [e for e in element.descendants() if isinstance(e, ui.label)]


def test_expansion_section_shows_the_description_as_its_caption(client):
    PydanticForm(Described)

    section = _section(client)
    assert isinstance(section, ui.expansion)
    assert section.text == "Inner"
    assert section.props["caption"] == DESCRIPTION


def test_expansion_section_without_description_has_no_caption(client):
    PydanticForm(Undescribed)

    section = _section(client)
    assert isinstance(section, ui.expansion)
    assert "caption" not in section.props


@pytest.mark.parametrize("style", ["card", "flat"])
def test_card_and_flat_sections_show_the_description_under_the_title(client, style):
    PydanticForm(Described, config=FormConfig(section_style=style))

    labels = _labels(_section(client))
    assert [label.text for label in labels[:2]] == ["Inner", DESCRIPTION]
    assert "text-caption" in labels[1].classes


@pytest.mark.parametrize("style", ["card", "flat"])
def test_card_and_flat_sections_without_description_have_no_caption(client, style):
    PydanticForm(Undescribed, config=FormConfig(section_style=style))

    labels = _labels(_section(client))
    assert labels[0].text == "Inner"
    assert [label for label in labels if "text-caption" in label.classes] == []


@pytest.mark.parametrize("blank", BLANK_DESCRIPTIONS)
def test_expansion_section_with_blank_description_has_no_caption(client, blank):
    PydanticForm(_with_description(blank))

    section = _section(client)
    assert isinstance(section, ui.expansion)
    assert "caption" not in section.props


@pytest.mark.parametrize("blank", BLANK_DESCRIPTIONS)
@pytest.mark.parametrize("style", ["card", "flat"])
def test_card_and_flat_sections_with_blank_description_have_no_caption(
    client, style, blank
):
    PydanticForm(_with_description(blank), config=FormConfig(section_style=style))

    # Inner's one int field renders a number input, not a label, so the title
    # is the only label: any label for the blank description fails this.
    labels = _labels(_section(client))
    assert [label.text for label in labels] == ["Inner"]


def test_expansion_caption_is_the_stripped_description(client):
    PydanticForm(_with_description(f"  {DESCRIPTION}\n"))

    assert _section(client).props["caption"] == DESCRIPTION


@pytest.mark.parametrize("style", ["card", "flat"])
def test_card_and_flat_captions_are_the_stripped_description(client, style):
    PydanticForm(
        _with_description(f"  {DESCRIPTION}\n"),
        config=FormConfig(section_style=style),
    )

    labels = _labels(_section(client))
    assert [label.text for label in labels[:2]] == ["Inner", DESCRIPTION]
