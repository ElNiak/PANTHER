"""A PydanticForm field with widget_type 'port' renders as a port number input.

The input's bounds follow the field's own constraints, or those inside its
Optional[Annotated[...]] type when it declares none, 1-65535 where neither
gives one, and an empty input gives no port rather than 0.
"""

from typing import Annotated

import annotated_types
import pytest
from nicegui import Client, ui
from pydantic import BaseModel, Field, create_model

from panther.config.core.models.service import NetworkConfig
from panther.webapp.components.forms.pydantic_form import PydanticForm


class Endpoint(BaseModel):
    """A model with one port field and no bounds of its own."""

    port: int = Field(
        default=8080,
        description="Port to listen on",
        json_schema_extra={"widget_type": "port"},
    )


class OptionalEndpoint(BaseModel):
    """A model whose port may be left unset."""

    port: int | None = Field(
        default=None,
        description="Port to listen on, if any",
        json_schema_extra={"widget_type": "port"},
    )


@pytest.fixture
def client(render_client):
    """Yield a NiceGUI client to render into; ``render_client`` cleans it up."""
    with render_client("/port-widget-renders") as rendered:
        yield rendered


def _number_input(client: Client, label: str) -> ui.number:
    inputs = [
        e
        for e in client.layout.descendants()
        if isinstance(e, ui.number) and e.props.get("label") == label
    ]
    assert len(inputs) == 1
    return inputs[0]


def _port_input(client: Client) -> ui.number:
    return _number_input(client, "Port")


def _text_input(client: Client, label: str) -> ui.input:
    inputs = [
        e
        for e in client.layout.descendants()
        if isinstance(e, ui.input) and e.props.get("label") == label
    ]
    assert len(inputs) == 1
    return inputs[0]


def test_port_field_renders_a_whole_number_input_up_to_65535(client):
    PydanticForm(Endpoint)

    port = _port_input(client)
    assert port.value == 8080
    assert port.props["max"] == 65535
    assert port.props["step"] == 1


def test_port_field_without_bounds_spans_1_to_65535(client):
    PydanticForm(Endpoint)

    port = _port_input(client)
    assert (port.props["min"], port.props["max"]) == (1, 65535)


def test_port_input_reads_and_writes_the_port(client):
    form = PydanticForm(Endpoint)

    assert form.get_value() == {"port": 8080}
    form.set_value({"port": 9443})
    assert _port_input(client).value == 9443
    assert form.get_value() == {"port": 9443}


def test_network_config_port_renders_through_the_port_widget(client):
    form = PydanticForm(NetworkConfig)
    default = NetworkConfig.model_fields["port"].default

    port = _port_input(client)
    assert port.value == default
    assert (port.props["min"], port.props["max"]) == (1, 65535)
    assert form.get_value()["port"] == default

    # A browser sends a number as a float. With the form invalid, get_value
    # returns the raw values, so the port seen here is the widget's own
    # reading, which is a whole number.
    port.value = 9443.0
    _text_input(client, "Interface").value = None
    raw = form.get_value()
    assert form.last_validation_error is not None
    assert raw["port"] == 9443
    assert type(raw["port"]) is int


@pytest.mark.parametrize(
    ("bounds", "expected"),
    [
        ({"ge": 1024, "le": 49151}, (1024, 49151)),
        ({"gt": 1023, "lt": 49152}, (1024, 49151)),
        ({"ge": 1024}, (1024, 65535)),
    ],
)
def test_port_input_takes_the_fields_own_bounds(client, bounds, expected):
    model = create_model(
        "BoundedEndpoint",
        port=(
            int,
            Field(default=8080, json_schema_extra={"widget_type": "port"}, **bounds),
        ),
    )
    PydanticForm(model)

    port = _port_input(client)
    assert (port.props["min"], port.props["max"]) == expected


def test_emptied_port_input_saves_no_port(client):
    form = PydanticForm(NetworkConfig)

    _port_input(client).value = None
    raw = form.get_value()

    assert raw["port"] is None
    assert form.last_validation_error is not None
    assert ("port",) in [e["loc"] for e in form.last_validation_error.errors()]


@pytest.mark.parametrize(
    ("bounds", "expected"),
    [
        ({"ge": 3, "gt": 5}, (6, 65535)),
        ({"le": 20, "lt": 10}, (1, 9)),
        ({"gt": 5, "ge": 7}, (7, 65535)),
        ({"ge": 0}, (0, 65535)),
        ({"ge": 0, "le": 0}, (0, 0)),
    ],
)
def test_port_input_takes_the_tighter_bound_and_a_bound_of_0(client, bounds, expected):
    model = create_model(
        "TwiceBoundedEndpoint",
        port=(
            int,
            Field(default=8080, json_schema_extra={"widget_type": "port"}, **bounds),
        ),
    )
    PydanticForm(model)

    port = _port_input(client)
    assert (port.props["min"], port.props["max"]) == expected


class NestedBoundsEndpoint(BaseModel):
    """A model whose optional port declares its bounds inside its type."""

    port: Annotated[int, Field(ge=1024, le=2048)] | None = Field(
        default=None, json_schema_extra={"widget_type": "port"}
    )


class NestedBoundsStepEndpoint(BaseModel):
    """A model whose port's own constraint is a step, its bounds in its type."""

    port: Annotated[int, Field(ge=1024, le=2048)] | None = Field(
        default=None, multiple_of=2, json_schema_extra={"widget_type": "port"}
    )


class NestedBareBoundsEndpoint(BaseModel):
    """A model whose port's type holds bare constraints, not a Field."""

    port: Annotated[int, annotated_types.Ge(1024), annotated_types.Le(2048)] | None = (
        Field(default=None, json_schema_extra={"widget_type": "port"})
    )


class OuterAndNestedBoundsEndpoint(BaseModel):
    """A model whose port declares bounds both on its Field and in its type.

    The model takes the outer bounds: it accepts 100 and 4000.
    """

    port: Annotated[int, Field(ge=1024, le=2048)] | None = Field(
        default=None, ge=1, le=65535, json_schema_extra={"widget_type": "port"}
    )


class OuterExclusiveAndNestedBoundsEndpoint(BaseModel):
    """A model whose port's Field declares only exclusive bounds, over its type's.

    The keys differ, so the model applies both levels: it refuses 100.
    """

    port: Annotated[int, Field(ge=1024, le=2048)] | None = Field(
        default=None, gt=0, lt=65536, json_schema_extra={"widget_type": "port"}
    )


class OuterZeroAndNestedBoundsEndpoint(BaseModel):
    """A model whose port's Field declares a lower bound of 0 over its type's.

    The outer ge replaces the inner one: the model accepts 0 and 100.
    """

    port: Annotated[int, Field(ge=1024, le=2048)] | None = Field(
        default=None, ge=0, json_schema_extra={"widget_type": "port"}
    )


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (NestedBoundsEndpoint, (1024, 2048)),
        (NestedBoundsStepEndpoint, (1024, 2048)),
        (NestedBareBoundsEndpoint, (1024, 2048)),
        (OuterAndNestedBoundsEndpoint, (1, 65535)),
        (OuterExclusiveAndNestedBoundsEndpoint, (1, 65535)),
        (OuterZeroAndNestedBoundsEndpoint, (0, 65535)),
    ],
)
def test_port_input_takes_bounds_declared_inside_an_optional_type(
    client, model, expected
):
    # The type's bounds are read only when the field's own give none, however
    # the field's own are declared (exclusive, or a bound of 0). The model
    # replaces an inner bound with an outer one of the same key, but applies
    # both when the keys differ, which the input does not follow
    PydanticForm(model)

    port = _port_input(client)
    assert (port.props["min"], port.props["max"]) == expected


def test_port_tooltip_names_bounds_declared_inside_an_optional_type(client):
    PydanticForm(NestedBoundsEndpoint)

    port = _port_input(client)
    (tooltip,) = [
        e
        for e in client.layout.descendants()
        if isinstance(e, ui.tooltip) and e.props.get("target") == f"#{port.html_id}"
    ]
    assert "Constraints: ≥1024, ≤2048" in tooltip.text


class _MarkerWithAScalarMetadata:
    """An Annotated extra whose 'metadata' attribute is not a list."""

    metadata = 1


class MarkedNameEndpoint(BaseModel):
    """A model whose optional name carries an extra in its Annotated type."""

    name: Annotated[str, _MarkerWithAScalarMetadata()] | None = Field(
        default=None, description="the endpoint's name"
    )


def test_a_field_whose_annotated_extra_has_a_scalar_metadata_renders(client):
    PydanticForm(MarkedNameEndpoint)

    tooltips = [e for e in client.layout.descendants() if isinstance(e, ui.tooltip)]
    assert [tooltip.text for tooltip in tooltips] == ["the endpoint's name"]


def test_port_input_set_to_0_reads_back_0(client):
    model = create_model(
        "ZeroPortEndpoint",
        port=(
            int | None,
            Field(default=None, ge=0, json_schema_extra={"widget_type": "port"}),
        ),
    )
    form = PydanticForm(model)

    form.set_value({"port": 0})

    assert _port_input(client).value == 0
    assert form.get_value() == {"port": 0}


@pytest.mark.parametrize("initial", [None, "4443", True, 4443.0])
def test_port_input_opened_with_a_non_integer_port_is_empty(client, initial):
    form = PydanticForm(Endpoint, instance={"port": initial})

    assert _port_input(client).value is None
    assert form.get_value()["port"] is None


@pytest.mark.parametrize("value", [None, "4443", True, 4443.0])
def test_port_input_set_to_a_non_integer_port_is_empty(client, value):
    form = PydanticForm(Endpoint)

    form.set_value({"port": value})

    assert _port_input(client).value is None
    assert form.get_value()["port"] is None


def test_port_input_keeps_a_typed_fraction_for_the_model_to_refuse(client):
    form = PydanticForm(Endpoint)

    _port_input(client).value = 4443.7
    raw = form.get_value()

    assert raw["port"] == 4443.7
    assert form.last_validation_error is not None
    assert ("port",) in [e["loc"] for e in form.last_validation_error.errors()]


def test_optional_port_left_empty_saves_none(client):
    form = PydanticForm(OptionalEndpoint)

    assert _port_input(client).value is None
    assert form.get_value() == {"port": None}
    assert form.last_validation_error is None


def test_port_tooltip_holds_the_field_description(client):
    PydanticForm(NetworkConfig)

    port = _port_input(client)
    tooltips = [
        e
        for e in client.layout.descendants()
        if isinstance(e, ui.tooltip) and e.props.get("target") == f"#{port.html_id}"
    ]
    assert len(tooltips) == 1
    assert NetworkConfig.model_fields["port"].description in tooltips[0].text


@pytest.mark.parametrize(
    ("annotation", "bounds", "default", "expected"),
    [
        (int, {"ge": 2, "le": 9}, 5, (2, 9)),
        (int, {"gt": 2, "lt": 9}, 5, (3, 8)),
        (float, {"gt": 0.5, "lt": 2.0}, 1.0, (0.6, 1.9)),
        (int, {}, 5, (None, None)),
        (int, {"ge": 3, "gt": 5}, 8, (6, None)),
        (int, {"le": 20, "lt": 10}, 8, (None, 9)),
        (int, {"ge": 0}, 5, (0, None)),
        (int, {"le": 0}, -5, (None, 0)),
        # The tighter declared value wins; on a tie the exclusive bound does
        (float, {"ge": 5.05, "gt": 5.0}, 7.0, (5.05, None)),
        (float, {"le": 9.95, "lt": 10.0}, 7.0, (None, 9.95)),
        (int, {"ge": 5, "gt": 5}, 8, (6, None)),
        (int, {"le": 9, "lt": 9}, 5, (None, 8)),
    ],
)
def test_number_input_takes_the_fields_bounds(
    client, annotation, bounds, default, expected
):
    model = create_model(
        "Counted", count=(annotation, Field(default=default, **bounds))
    )
    PydanticForm(model)

    count = _number_input(client, "Count")
    low, high = expected
    assert count.props.get("min") == (low if low is None else pytest.approx(low))
    assert count.props.get("max") == (high if high is None else pytest.approx(high))


def test_number_input_without_a_default_opens_at_its_lower_bound(client):
    model = create_model("Required", count=(int, Field(ge=5)))
    PydanticForm(model)

    assert _number_input(client, "Count").value == 5
