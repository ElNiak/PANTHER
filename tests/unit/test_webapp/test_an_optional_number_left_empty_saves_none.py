"""An optional number field with no value opens empty and saves None.

A form draws an ``Optional[int]`` or ``Optional[float]`` field as a number
input. With no number to show, the input is empty and the form saves None, not
the field's lower bound or 0, which the user never typed. A field that is not
optional still opens at its lower bound, or at 0.

A value the input cannot show, such as True, a list or None for a field that is
not optional, leaves the input empty. The form keeps it, and names it on the
page. A number written as text is shown as the number.
"""

import re
from typing import Optional

import pytest
from nicegui import ui
from pydantic import BaseModel, Field

from panther.config.core.components.validators import BusinessRulesValidator
from panther.config.core.models.environment import ExecutionEnvironmentConfig
from panther.config.core.models.experiment import ExperimentConfig
from panther.plugins.environments.execution_environment.gperf_heap import (
    config_schema as gperf_heap_schema,
)
from panther.webapp.components.forms import test_list_editor as editor_module
from panther.webapp.components.forms.plugin_forms import list_available_plugins
from panther.webapp.components.forms.pydantic_form import PydanticForm


class Bounded(BaseModel):
    """An optional whole number, unset by default, of at least 5."""

    count: Optional[int] = Field(None, ge=5)


class Unbounded(BaseModel):
    """An optional whole number, unset by default, without a bound."""

    count: Optional[int] = Field(None)


class Fraction(BaseModel):
    """An optional number that may have a fraction, unset by default."""

    count: Optional[float] = Field(None, ge=0.5)


class WithoutDefault(BaseModel):
    """An optional number that must be given, if only as None."""

    count: Optional[int] = Field(..., ge=5)


class DefaultsToTen(BaseModel):
    """An optional number whose default is a number."""

    count: Optional[int] = Field(10)


class Plain(BaseModel):
    """A number that is not optional."""

    count: int = Field(3)


class PlainWithoutDefault(BaseModel):
    """A number that is not optional and has neither a default nor a bound."""

    count: int


OPTIONAL_MODELS = [Bounded, Unbounded, Fraction, WithoutDefault, DefaultsToTen]


@pytest.fixture
def client(render_client):
    with render_client("/optional-number") as rendered:
        yield rendered


def _input(client, label="Count"):
    """Return the one number input with the given label."""
    [found] = [
        element
        for element in client.layout.descendants()
        if isinstance(element, ui.number) and element.props.get("label") == label
    ]
    return found


def _named(client):
    """Return the values the page names as ones the input cannot show."""
    return [
        re.split(r" is refused: |, as loaded", element.text)[0]
        for element in client.layout.descendants()
        if isinstance(element, ui.label)
        and element.visible
        and "text-orange-9" in element.classes
    ]


# ── Opening ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model", [Bounded, Unbounded, Fraction, WithoutDefault], ids=lambda m: m.__name__
)
def test_an_optional_number_without_a_value_opens_empty_and_saves_none(client, model):
    form = PydanticForm(model)

    assert _input(client).value is None
    assert form.get_value() == {"count": None}
    assert form.last_validation_error is None


@pytest.mark.parametrize("opened", [None, True, False], ids=str)
@pytest.mark.parametrize("model", OPTIONAL_MODELS, ids=lambda m: m.__name__)
def test_an_optional_number_opened_with_no_number_is_empty(client, model, opened):
    # A dict, since a model would read True as 1.
    form = PydanticForm(model, instance={"count": opened})

    assert _input(client).value is None
    assert form.get_field_value("count") is opened
    assert _named(client) == ([] if opened is None else [str(opened)])


@pytest.mark.parametrize("model", OPTIONAL_MODELS, ids=lambda m: m.__name__)
def test_an_optional_number_opened_with_a_number_as_text_shows_it(client, model):
    form = PydanticForm(model, instance={"count": "30"})

    assert _input(client).value == 30
    assert form.get_value() == {"count": "30"}
    assert model(**form.get_value()).count == 30


@pytest.mark.parametrize(
    ("model", "opened"),
    [(Bounded, 7), (Unbounded, 0), (Fraction, 2.5), (DefaultsToTen, 0)],
    ids=["whole", "zero", "fraction", "zero-over-a-default"],
)
def test_an_optional_number_opens_at_its_number(client, model, opened):
    form = PydanticForm(model, instance=model(count=opened))

    assert _input(client).value == opened
    assert form.get_value() == {"count": opened}


def test_an_optional_number_with_a_default_opens_at_it(client):
    form = PydanticForm(DefaultsToTen)

    assert _input(client).value == 10
    assert form.get_value() == {"count": 10}


# ── Setting ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, True, False], ids=str)
@pytest.mark.parametrize("model", OPTIONAL_MODELS, ids=lambda m: m.__name__)
def test_an_optional_number_set_to_no_number_is_empty(client, model, value):
    form = PydanticForm(model)
    form.set_value({"count": 7})
    before = _input(client).value

    form.set_value({"count": value})

    assert before == 7
    assert _input(client).value is None
    assert form.get_field_value("count") is value
    assert _named(client) == ([] if value is None else [str(value)])


@pytest.mark.parametrize(
    ("model", "value", "shown"),
    [(Bounded, "30", 30), (Unbounded, 0, 0), (Fraction, 2.5, 2.5)],
    ids=["text", "zero", "fraction"],
)
def test_an_optional_number_keeps_the_number_it_is_set_to(client, model, value, shown):
    # A file may give a number as text, which the model reads.
    form = PydanticForm(model)

    form.set_value({"count": value})
    saved = form.get_value()

    assert saved == {"count": value}
    assert type(saved["count"]) is type(value)
    assert _input(client).value == shown


@pytest.mark.parametrize(
    "value", [[1], {"a": 1}, "many"], ids=["list", "mapping", "text"]
)
def test_an_optional_number_set_to_a_value_it_cannot_read_keeps_it(client, value):
    # Emptying the input alone would drop a wrong value of a file in silence.
    form = PydanticForm(Bounded)

    form.set_value({"count": value})

    assert _input(client).value is None
    assert form.get_value() == {"count": value}
    assert _named(client) == [repr(value)]


# ── A field that is not optional ─────────────────────────────────────


def test_a_plain_number_that_is_not_given_opens_at_0(client):
    form = PydanticForm(PlainWithoutDefault)

    assert _input(client).value == 0
    assert form.get_value() == {"count": 0}


def test_a_plain_number_opened_with_a_number_as_text_shows_it(client):
    form = PydanticForm(PlainWithoutDefault, instance={"count": "30"})

    assert _input(client).value == 30
    assert form.get_value() == {"count": "30"}


@pytest.mark.parametrize("value", [None, True], ids=str)
@pytest.mark.parametrize("load", ["opened", "set"])
def test_a_plain_number_with_no_number_keeps_the_value(client, load, value):
    if load == "opened":
        form = PydanticForm(Plain, instance={"count": value})
    else:
        form = PydanticForm(Plain)
        form.set_value({"count": value})

    # Not 1, which equals True.
    assert _input(client).value is None
    assert form.get_field_value("count") is value
    assert _named(client) == ["null" if value is None else "True"]


# ── The forms of the config builder ──────────────────────────────────


def _opened(entry):
    """Return the entry's form as the edit dialog opens it."""
    return PydanticForm(
        ExecutionEnvironmentConfig, instance=ExecutionEnvironmentConfig(**entry)
    )


def _filled(entry):
    """Return a new form the entry is then set into."""
    form = PydanticForm(ExecutionEnvironmentConfig)
    form.set_value(entry)
    return form


@pytest.mark.parametrize("load", [_opened, _filled], ids=["opened", "filled"])
def test_a_null_interval_of_a_plugin_stays_null(client, load):
    # The heap profiler reads a null interval as no time-based snapshots; its
    # default is a number.
    field = "heap_profile_time_interval"
    plugins = list_available_plugins(plugin_type="execution_environment")
    assert "gperf_heap" in [plugin["name"] for plugin in plugins]
    config_model = gperf_heap_schema.GperfHeapConfig
    assert config_model.model_fields[field].default == 10

    value = load({"type": "gperf_heap", field: None}).get_value()

    assert value["type"] == "gperf_heap"
    assert value[field] is None


def _test_entry(**extra):
    """Return a test of two services, as a config file writes it."""

    def service(name, kind, role, **protocol):
        return {
            "implementation": {"name": name, "type": kind},
            "protocol": {
                "name": "quic",
                "version": "rfc9000",
                "role": role,
                **protocol,
            },
        }

    return {
        "name": "handshake",
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": service("picoquic", "iut", "server"),
            "client": service("picoquic", "iut", "client", target="server"),
        },
        **extra,
    }


@pytest.mark.parametrize("extra", [{}, {"timeout": None}], ids=["left-out", "null"])
def test_a_test_without_a_timeout_gets_none_from_the_editor(client, extra):
    # A timeout of 1 second, the field's lower bound, would be shorter than the
    # 60 seconds a test waits by default.
    editor = editor_module.TestListEditor()
    editor.set_value([_test_entry(**extra)])

    saved = editor.get_value()
    config = ExperimentConfig(tests=saved)
    result = BusinessRulesValidator().validate(config)

    assert config.tests[0].steps.wait == 60
    assert "steps.wait" not in [error.field for error in result.errors]
    assert saved[0]["timeout"] is None
