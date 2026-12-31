"""An optional text field with an empty input saves None, not empty text.

A form draws an ``Optional[str]`` field as a text input. Left empty, or emptied
again, it saves None, which a file holds as null: a config class may refuse
empty text, as the network environment's does for its name. Any text typed is
saved as typed. A field that is not optional saves empty text. An empty text that
the file gives stays one until the user types.
"""

from typing import Optional

import pytest
from nicegui import ui
from pydantic import BaseModel, Field, ValidationError

from panther.config.core.models.environment import NetworkEnvironmentConfig
from panther.webapp.components.forms.pydantic_form import PydanticForm


class Unset(BaseModel):
    """An optional text, unset by default."""

    title: Optional[str] = Field(None)


class WithoutDefault(BaseModel):
    """An optional text that must be given, if only as None."""

    title: Optional[str] = Field(...)


class DefaultsToText(BaseModel):
    """An optional text whose default is a text."""

    title: Optional[str] = Field("untitled")


class Plain(BaseModel):
    """A text that is not optional."""

    title: str = Field("untitled")


OPTIONAL_MODELS = [Unset, WithoutDefault, DefaultsToText]


@pytest.fixture
def client(render_client):
    with render_client("/optional-text") as rendered:
        yield rendered


def _input(client, label="Title"):
    """Return the one text input with the given label."""
    [found] = [
        element
        for element in client.layout.descendants()
        if isinstance(element, ui.input) and element.props.get("label") == label
    ]
    return found


@pytest.mark.parametrize("model", [Unset, WithoutDefault], ids=lambda m: m.__name__)
def test_an_optional_text_without_a_value_opens_empty_and_saves_none(client, model):
    form = PydanticForm(model)

    assert _input(client).value == ""
    assert form.get_value() == {"title": None}


def test_an_optional_text_with_a_default_opens_at_it(client):
    form = PydanticForm(DefaultsToText)

    assert form.get_value() == {"title": "untitled"}


@pytest.mark.parametrize("opened", [None, ""], ids=["null", "empty"])
@pytest.mark.parametrize("model", OPTIONAL_MODELS, ids=lambda m: m.__name__)
def test_an_optional_text_opened_or_set_with_nothing_keeps_it(client, model, opened):
    form = PydanticForm(model, instance=model(title=opened))
    first = form.get_value()
    form.set_value({"title": "typed"})

    form.set_value({"title": opened})
    second = form.get_value()
    _input(client).value = "typed"
    _input(client).value = ""

    assert first == second == {"title": opened}
    assert form.get_value() == {"title": None}


@pytest.mark.parametrize("model", OPTIONAL_MODELS, ids=lambda m: m.__name__)
def test_an_optional_text_saves_what_is_typed_until_it_is_emptied(client, model):
    form = PydanticForm(model)

    _input(client).value = "typed"
    typed = form.get_value()
    _input(client).value = ""

    assert typed == {"title": "typed"}
    assert form.get_value() == {"title": None}


@pytest.mark.parametrize("text", [" ", "0", "None"], ids=repr)
def test_an_optional_text_is_saved_as_typed(client, text):
    form = PydanticForm(Unset)

    _input(client).value = text

    assert form.get_value() == {"title": text}


def test_a_plain_text_that_is_emptied_saves_empty_text(client):
    form = PydanticForm(Plain)

    _input(client).value = ""

    assert form.get_value() == {"title": ""}


def test_a_network_name_that_is_typed_and_emptied_is_unset_again(client):
    with pytest.raises(ValidationError):
        NetworkEnvironmentConfig(type="docker_compose", network_name="")
    form = PydanticForm(NetworkEnvironmentConfig)
    form.set_field_value("type", "docker_compose")

    _input(client, "Network Name").value = "handshake"
    typed = form.get_value()["network_name"]
    _input(client, "Network Name").value = ""

    assert typed == "handshake"
    assert form.get_value()["network_name"] is None
    assert form.last_validation_error is None
