"""The switch of an optional PydanticForm section shows the field description."""

from typing import Optional

import pytest
from nicegui import Client, ui
from pydantic import BaseModel, Field

from panther.webapp.components.forms.pydantic_form import PydanticForm

DESCRIPTION = "Extra settings, used only when enabled"


class Extra(BaseModel):
    """A sub-model behind an enable switch."""

    level: int = Field(default=1, description="Level inside the section")


class Described(BaseModel):
    """A model whose optional section carries a description and tooltip extras."""

    extra: Optional[Extra] = Field(
        default=None,
        description=DESCRIPTION,
        json_schema_extra={"example": {"level": 2}, "hint": "Turn it on to tune"},
    )


class Undescribed(BaseModel):
    """A model whose optional section carries no description."""

    extra: Optional[Extra] = None


BLANK_DESCRIPTIONS = ["   ", "\n\t "]


def _with_description(description: str) -> type[BaseModel]:
    """Return a model whose optional section carries the given description."""

    class WithDescription(BaseModel):
        """A model with one optional section."""

        extra: Optional[Extra] = Field(default=None, description=description)

    return WithDescription


@pytest.fixture
def client(render_client):
    """Yield a NiceGUI client to render into; ``render_client`` cleans it up."""
    with render_client("/optional-section-switch-shows-description") as rendered:
        yield rendered


def _switch(client: Client) -> ui.switch:
    switches = [
        e
        for e in client.layout.descendants()
        if isinstance(e, ui.switch) and e.text == "Enable Extra"
    ]
    assert len(switches) == 1
    return switches[0]


def _tooltips(client: Client, switch: ui.switch) -> list[str]:
    """Return the texts of the tooltips that target the switch."""
    target = f"#{switch.html_id}"
    return [
        e.text
        for e in client.layout.descendants()
        if isinstance(e, ui.tooltip) and e.props.get("target") == target
    ]


def _section_children(switch: ui.switch) -> list[ui.element]:
    """Return the elements beside the switch in its section, tooltips left out."""
    return [e for e in switch.parent_slot.children if not isinstance(e, ui.tooltip)]


def test_switch_tooltip_is_the_plain_description(client):
    PydanticForm(Described)

    switch = _switch(client)
    assert _tooltips(client, switch) == [DESCRIPTION]


def test_caption_sits_between_the_switch_and_the_sub_form(client):
    PydanticForm(Described)

    switch = _switch(client)
    children = _section_children(switch)
    position = children.index(switch)
    caption, sub_container = children[position + 1 : position + 3]
    assert isinstance(caption, ui.label)
    assert caption.text == DESCRIPTION
    assert "text-caption" in caption.classes
    assert isinstance(sub_container, ui.column)


def test_caption_survives_enabling_the_section(client):
    form = PydanticForm(Described)

    form.set_value({"extra": {"level": 3}})

    switch = _switch(client)
    assert switch.value is True
    captions = [
        e
        for e in _section_children(switch)
        if isinstance(e, ui.label) and e.text == DESCRIPTION
    ]
    assert len(captions) == 1
    assert _tooltips(client, switch) == [DESCRIPTION]


def test_switch_without_description_has_no_tooltip_or_caption(client):
    PydanticForm(Undescribed)

    switch = _switch(client)
    assert _tooltips(client, switch) == []
    assert [e for e in _section_children(switch) if isinstance(e, ui.label)] == []


@pytest.mark.parametrize("blank", BLANK_DESCRIPTIONS)
def test_switch_with_blank_description_has_no_tooltip_or_caption(client, blank):
    PydanticForm(_with_description(blank))

    switch = _switch(client)
    assert _tooltips(client, switch) == []
    assert [e for e in _section_children(switch) if isinstance(e, ui.label)] == []


def test_switch_tooltip_and_caption_are_the_stripped_description(client):
    PydanticForm(_with_description(f"  {DESCRIPTION}\n"))

    switch = _switch(client)
    assert _tooltips(client, switch) == [DESCRIPTION]
    captions = [e for e in _section_children(switch) if isinstance(e, ui.label)]
    assert [caption.text for caption in captions] == [DESCRIPTION]
