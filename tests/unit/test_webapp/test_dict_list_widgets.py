"""Tests for Dict/List custom widget utilities and type classification."""

from typing import Any, Dict, List, Optional

import pytest
from nicegui import ui
from pydantic import BaseModel, Field

from panther.webapp.components.forms.form_models import (
    ComplexFieldInfo,
    classify_complex_field,
    get_complex_fields,
)


class TestComplexFieldInfo:
    def test_namedtuple_fields(self):
        info = ComplexFieldInfo(
            category="dict_str",
            annotation=Dict[str, str],
            value_type=str,
            description="test",
        )
        assert info.category == "dict_str"
        assert info.value_type is str
        assert info.description == "test"


class TestClassifyComplexFieldDetailed:
    def test_dict_str_int(self):
        assert classify_complex_field(Dict[str, int]) == "dict_str"

    def test_dict_str_any(self):
        assert classify_complex_field(Dict[str, Any]) == "dict_str"

    def test_dict_str_basemodel(self):
        class MyModel(BaseModel):
            x: int = 0

        assert classify_complex_field(Dict[str, MyModel]) == "dict_model"

    def test_list_basemodel(self):
        class MyModel(BaseModel):
            x: int = 0

        assert classify_complex_field(List[MyModel]) == "list_model"

    def test_optional_dict_str_str(self):
        assert classify_complex_field(Optional[Dict[str, str]]) == "dict_str"

    def test_optional_dict_str_basemodel(self):
        class MyModel(BaseModel):
            x: int = 0

        assert classify_complex_field(Optional[Dict[str, MyModel]]) == "dict_model"

    def test_list_str_returns_none(self):
        assert classify_complex_field(list[str]) is None

    def test_scalar_returns_none(self):
        assert classify_complex_field(str) is None
        assert classify_complex_field(int) is None
        assert classify_complex_field(bool) is None

    def test_basemodel_returns_none(self):
        class MyModel(BaseModel):
            x: int = 0

        assert classify_complex_field(MyModel) is None


class TestGetComplexFieldsDetailed:
    def test_docker_config(self):
        from panther.config.core.models.global_config import DockerConfig

        fields = get_complex_fields(DockerConfig)
        assert "build_args" in fields
        assert fields["build_args"].category == "dict_str"
        assert fields["build_args"].value_type is str

    def test_test_config(self):
        from panther.config.core.models.experiment import TestConfig

        fields = get_complex_fields(TestConfig)
        assert "services" in fields
        assert fields["services"].category == "dict_model"
        assert "execution_environment" in fields
        assert fields["execution_environment"].category == "list_model"

    def test_paths_config_empty(self):
        from panther.config.core.models.global_config import PathsConfig

        assert get_complex_fields(PathsConfig) == {}

    def test_logging_config_empty(self):
        from panther.config.core.models.global_config import LoggingConfig

        assert get_complex_fields(LoggingConfig) == {}

    def test_model_with_mixed_fields(self):
        """Model with both normal and complex fields."""

        class MixedModel(BaseModel):
            name: str = "test"
            tags: Dict[str, str] = Field(default_factory=dict)
            count: int = 0

        fields = get_complex_fields(MixedModel)
        assert "tags" in fields
        assert "name" not in fields
        assert "count" not in fields


class TestServiceDialog:
    """The dialog a service of a test is edited in."""

    @pytest.fixture
    def client(self, render_client):
        with render_client("/service-dialog") as rendered:
            yield rendered

    @staticmethod
    def _open(client, service):
        """Return the services widget, with the edit dialog of its service open."""
        from panther.config.core.models.experiment import TestConfig
        from panther.webapp.components.forms.dict_list_widgets import (
            create_widget_for_field,
        )

        widget = create_widget_for_field(
            "services",
            get_complex_fields(TestConfig)["services"],
            initial_value={"server": service},
        )
        TestServiceDialog._click(client, icon="edit")
        return widget

    @staticmethod
    def _click(client, **props):
        """Click the one button that has the given properties, as a user would."""
        [button] = [
            element
            for element in client.elements.values()
            if isinstance(element, ui.button)
            and all(element.props.get(key) == value for key, value in props.items())
        ]
        for listener in list(button._event_listeners.values()):
            if listener.type == "click":
                listener.handler({})

    @staticmethod
    def _pick(client, label, value):
        """Pick a value in the select with the given label."""
        [select] = [
            element
            for element in client.elements.values()
            if isinstance(element, ui.select) and element.props.get("label") == label
        ]
        assert value in select.options
        select.set_value(value)

    def test_a_service_saves_the_implementation_and_role_picked_for_it(self, client):
        # The dialog's other fields are a form opened from the same service,
        # which still holds the old implementation and role. That form keeps the
        # service's keys that nothing declares.
        widget = self._open(
            client,
            {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
                "timeout": 99,
                "my_key": "x",
            },
        )

        self._pick(client, "Implementation", "quic_go")
        self._pick(client, "Role", "peer")
        self._click(client, label="Save")
        saved = widget.get_value()["server"]

        assert saved["implementation"]["name"] == "quic_go"
        assert saved["protocol"]["role"] == "peer"
        assert saved["timeout"] == 99
        assert saved["my_key"] == "x"

    def test_depends_on_saves_each_name_without_its_surrounding_spaces(self, client):
        widget = self._open(
            client,
            {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
                "depends_on": ["first ", " second"],
            },
        )

        self._click(client, label="Save")
        saved = widget.get_value()["server"]

        assert saved["depends_on"] == ["first", "second"]


class TestWidgetImports:
    def test_key_value_editor_importable(self):
        from panther.webapp.components.forms.dict_list_widgets import KeyValueEditor

        assert KeyValueEditor is not None

    def test_keyed_model_editor_importable(self):
        from panther.webapp.components.forms.dict_list_widgets import KeyedModelEditor

        assert KeyedModelEditor is not None

    def test_model_list_editor_importable(self):
        from panther.webapp.components.forms.dict_list_widgets import ModelListEditor

        assert ModelListEditor is not None

    def test_create_widget_for_field_importable(self):
        from panther.webapp.components.forms.dict_list_widgets import (
            create_widget_for_field,
        )

        assert callable(create_widget_for_field)
