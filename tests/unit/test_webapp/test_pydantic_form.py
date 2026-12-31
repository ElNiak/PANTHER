"""Tests for PydanticForm component — type detection, FormConfig, enum extraction."""

from enum import Enum
from typing import Literal, Optional

import pytest
import yaml
from nicegui import ui
from pydantic import BaseModel, Field

from panther.config.core.manager import ConfigurationManager
from panther.config.core.models.global_config import (
    FeatureLogLevelsConfig,
    ServiceDockerOverrideConfig,
)
from panther.config.core.models.service import ServiceConfig


class TestFormConfig:
    def test_importable(self):
        from panther.webapp.components.forms.pydantic_form import FormConfig

        assert FormConfig is not None

    def test_defaults(self):
        from panther.webapp.components.forms.pydantic_form import FormConfig

        cfg = FormConfig()
        assert cfg.show_advanced is False
        assert cfg.group_by_category is True
        assert cfg.section_style == "expansion"
        assert cfg.css_prefix == "pf"

    def test_custom_values(self):
        from panther.webapp.components.forms.pydantic_form import FormConfig

        cfg = FormConfig(show_advanced=True, css_prefix="cr")
        assert cfg.show_advanced is True
        assert cfg.css_prefix == "cr"


class TestFieldBinding:
    def test_importable(self):
        from panther.webapp.components.forms.pydantic_form import FieldBinding

        assert FieldBinding is not None

    def test_scalar_binding(self):
        from panther.webapp.components.forms.pydantic_form import FieldBinding

        b = FieldBinding(
            getter=lambda: "hello",
            setter=lambda v: None,
            field_type="scalar",
        )
        assert b.getter() == "hello"
        assert b.field_type == "scalar"
        assert b.widget is None


class TestPydanticFormImport:
    def test_importable(self):
        from panther.webapp.components.forms.pydantic_form import PydanticForm

        assert PydanticForm is not None


class TestTypeDetection:
    def test_unwrap_optional_str(self):
        from panther.webapp.components.forms.pydantic_form import PydanticForm

        inner, is_opt = PydanticForm._unwrap_optional(Optional[str])
        assert inner is str
        assert is_opt is True

    def test_unwrap_non_optional(self):
        from panther.webapp.components.forms.pydantic_form import PydanticForm

        inner, is_opt = PydanticForm._unwrap_optional(str)
        assert inner is str
        assert is_opt is False

    def test_unwrap_optional_basemodel(self):
        from panther.webapp.components.forms.pydantic_form import PydanticForm

        class Inner(BaseModel):
            x: int = 0

        inner, is_opt = PydanticForm._unwrap_optional(Optional[Inner])
        assert inner is Inner
        assert is_opt is True

    def test_find_enum_with_enum(self):
        from panther.webapp.components.forms.pydantic_form import PydanticForm

        class Color(Enum):
            RED = "red"
            BLUE = "blue"

        assert PydanticForm._find_enum(Color) is Color

    def test_find_enum_with_non_enum(self):
        from panther.webapp.components.forms.pydantic_form import PydanticForm

        assert PydanticForm._find_enum(str) is None
        assert PydanticForm._find_enum(int) is None

    def test_find_enum_with_basemodel(self):
        from panther.webapp.components.forms.pydantic_form import PydanticForm

        class M(BaseModel):
            x: int = 0

        assert PydanticForm._find_enum(M) is None


class TestEnumChoicesExtraction:
    def test_logging_level_values(self):
        from panther.config.core.models.global_config import LoggingLevel

        values = [e.value for e in LoggingLevel]
        assert "INFO" in values
        assert "DEBUG" in values
        assert "ERROR" in values

    def test_docker_network_mode_values(self):
        from panther.config.core.models.global_config import DockerNetworkMode

        values = [e.value for e in DockerNetworkMode]
        assert len(values) > 0
        for v in values:
            assert isinstance(v, str)

    def test_export_format_values(self):
        from panther.config.core.models.global_config import ExportFormat

        values = [e.value for e in ExportFormat]
        assert len(values) > 0

    def test_all_config_enums_produce_string_values(self):
        """Every enum used in config models produces string values suitable for ui.select()."""
        from panther.config.core.models.global_config import (
            DockerNetworkMode,
            ExportFormat,
            LoggingLevel,
        )

        for enum_cls in [LoggingLevel, DockerNetworkMode, ExportFormat]:
            values = [e.value for e in enum_cls]
            assert len(values) > 0, f"{enum_cls.__name__} has no values"
            for v in values:
                assert isinstance(v, str), f"{enum_cls.__name__}.{v} is not a string"


class TestFieldLabelFormatting:
    def test_simple_name(self):
        assert "output_dir".replace("_", " ").title() == "Output Dir"

    def test_double_underscore(self):
        assert "build_docker_image".replace("_", " ").title() == "Build Docker Image"

    def test_single_word(self):
        assert "level".replace("_", " ").title() == "Level"


class TestJsonSchemaExtra:
    def test_advanced_field_detection(self):
        class MyModel(BaseModel):
            basic: str = Field(default="", json_schema_extra={"category": "general"})
            hidden: str = Field(default="", json_schema_extra={"advanced": True})

        finfo = MyModel.model_fields["hidden"]
        extra = finfo.json_schema_extra or {}
        assert isinstance(extra, dict)
        assert extra.get("advanced") is True

    def test_category_extraction(self):
        class MyModel(BaseModel):
            port: int = Field(default=443, json_schema_extra={"category": "network"})

        finfo = MyModel.model_fields["port"]
        extra = finfo.json_schema_extra or {}
        assert isinstance(extra, dict)
        assert extra.get("category") == "network"

    def test_widget_type_extraction(self):
        class MyModel(BaseModel):
            port: int = Field(default=443, json_schema_extra={"widget_type": "port"})

        finfo = MyModel.model_fields["port"]
        extra = finfo.json_schema_extra or {}
        assert isinstance(extra, dict)
        assert extra.get("widget_type") == "port"

    def test_unit_extraction(self):
        class MyModel(BaseModel):
            timeout: float = Field(default=30.0, json_schema_extra={"unit": "seconds"})

        finfo = MyModel.model_fields["timeout"]
        extra = finfo.json_schema_extra or {}
        assert isinstance(extra, dict)
        assert extra.get("unit") == "seconds"

    def test_missing_extra_is_none(self):
        class MyModel(BaseModel):
            name: str = ""

        finfo = MyModel.model_fields["name"]
        extra = finfo.json_schema_extra
        assert extra is None


class TestYamlEnumSafeOutput:
    def test_logging_config_no_python_tags(self):
        """Using original model (not create_model copy) preserves use_enum_values=True."""
        import yaml

        from panther.config.core.models.global_config import LoggingConfig

        data = LoggingConfig().model_dump(mode="json")
        s = yaml.dump(data, default_flow_style=False)
        assert "!!python" not in s


# ── An optional switch or choice nobody has set ──────────────────────


class _Level(Enum):
    LOW = "LOW"
    HIGH = "HIGH"


class _Choices(BaseModel):
    switch: Optional[bool] = Field(None)
    level: Optional[_Level] = Field(None)
    mode: Optional[Literal["fast", "slow"]] = Field(None)


class _Required(BaseModel):
    switch: bool = Field(True)
    level: _Level = Field(_Level.HIGH)
    mode: Literal["fast", "slow"] = Field("slow")


def _opened_with(model, data):
    from panther.webapp.components.forms.pydantic_form import PydanticForm

    return PydanticForm(model, instance=data)


def _set_to(model, data):
    from panther.webapp.components.forms.pydantic_form import PydanticForm

    form = PydanticForm(model)
    form.set_value(data)
    return form


both_loads = pytest.mark.parametrize(
    "load", [_opened_with, _set_to], ids=["opened", "set"]
)


@pytest.fixture
def client(render_client):
    with render_client("/pydantic-form") as rendered:
        yield rendered


def _select(client, label):
    [found] = [
        element
        for element in client.elements.values()
        if isinstance(element, ui.select) and element.props.get("label") == label
    ]
    return found


def _shown(select):
    """Return the label the browser shows, once the options are sent again."""
    select.update()
    shown = select.props["model-value"]
    return shown and shown["label"]


def _notes(client):
    return [
        element.text
        for element in client.elements.values()
        if isinstance(element, ui.label)
        and "pf-field-note" in element.classes
        and element.visible
    ]


CHOICE_LABELS = {
    "switch": ["not set", "on", "off"],
    "level": ["not set", "LOW", "HIGH"],
    "mode": ["not set", "fast", "slow"],
}


class TestOptionalSwitchOrChoice:
    @pytest.mark.parametrize("name", CHOICE_LABELS)
    def test_it_opens_not_set_and_saves_none(self, client, name):
        form = _opened_with(_Choices, None)
        select = _select(client, name.title())

        assert list(select.options.values()) == CHOICE_LABELS[name]
        assert _shown(select) == "not set"
        assert form.get_value()[name] is None
        assert form.last_validation_error is None
        assert _notes(client) == []

    @pytest.mark.parametrize(
        ("name", "value", "label"),
        [("switch", False, "off"), ("level", "LOW", "LOW"), ("mode", "fast", "fast")],
        ids=["switch", "enum", "literal"],
    )
    def test_a_pick_is_saved_and_can_be_taken_back(self, client, name, value, label):
        form = _opened_with(_Choices, None)
        select = _select(client, name.title())

        select.set_value(value)
        picked, shown = form.get_value(), _shown(select)
        select.set_value(None)

        assert picked[name] is value or picked[name] == value != 0
        assert shown == label
        assert form.get_value()[name] is None

    @both_loads
    @pytest.mark.parametrize(
        ("value", "read"),
        [
            (True, True),
            (False, False),
            ("true", True),
            ("false", False),
            (1, True),
            (0, False),
            (None, None),
        ],
        ids=repr,
    )
    def test_a_switch_shows_what_a_run_reads(self, client, load, value, read):
        form = load(ServiceDockerOverrideConfig, {"use_buildx": value})

        assert ServiceDockerOverrideConfig(use_buildx=value).use_buildx is read
        assert _shown(_select(client, "Use Buildx")) == (
            {True: "on", False: "off", None: "not set"}[read]
        )
        # Saved as the file gives it, 1 and "true" included.
        assert form.get_field_value("use_buildx") is value
        assert form.get_value()["use_buildx"] is value
        assert form.get_value()["no_docker_cache"] is None

    @both_loads
    @pytest.mark.parametrize("level", ["debug", "DEBUG"])
    def test_one_level_of_the_features_is_read_in_any_case(self, client, load, level):
        form = load(FeatureLogLevelsConfig, {"docker_operations": level})
        saved = form.get_value()

        assert _shown(_select(client, "Docker Operations")) == "DEBUG"
        assert saved.pop("docker_operations") == level
        assert len(saved) == len(FeatureLogLevelsConfig.model_fields) - 1
        assert set(saved.values()) == {None}

    @both_loads
    @pytest.mark.parametrize(
        ("model", "name", "value"),
        [
            (_Choices, "switch", "maybe"),
            (_Choices, "switch", 2),
            (_Choices, "switch", [1]),
            (_Choices, "level", "loud"),
            (_Choices, "mode", True),
            (FeatureLogLevelsConfig, "data_storage", "loud"),
        ],
        ids=lambda value: getattr(value, "__name__", repr(value)),
    )
    def test_a_refused_value_is_shown_named_and_saved_as_given(
        self, client, load, model, name, value
    ):
        form = load(model, {name: value})
        select = _select(client, name.replace("_", " ").title())
        given, shown, notes = form.get_value()[name], _shown(select), _notes(client)

        select.set_value(None)

        with pytest.raises(ValueError):
            model(**{name: value})
        assert given == value and type(given) is type(value)
        assert shown == f"{value!r} (refused)"
        assert len(notes) == 1
        assert notes[0].startswith(f"{value!r} is refused: ")
        assert form.get_value()[name] is None
        assert _notes(client) == []

    def test_a_second_load_replaces_a_refused_value(self, client):
        form = _set_to(_Choices, {"switch": "maybe"})

        form.set_value({"switch": "off"})

        assert form.get_value()["switch"] == "off"
        assert _shown(_select(client, "Switch")) == "off"
        assert list(_select(client, "Switch").options.values()) == (
            CHOICE_LABELS["switch"]
        )
        assert _notes(client) == []

    @pytest.mark.parametrize("given", [{}, {"fast_fail_enabled": False}], ids=str)
    def test_a_file_loads_the_same_after_a_save(self, client, tmp_path, given):
        # An override left unset follows fast_fail.test_level.
        from panther.webapp.components.forms.test_list_editor import TestListEditor

        test = {
            "name": "handshake",
            "network_environment": {"type": "docker_compose"},
            "services": {
                "server": {
                    "implementation": {"name": "picoquic", "type": "iut"},
                    "protocol": {"name": "quic", "role": "server"},
                }
            },
            **given,
        }
        editor = TestListEditor()
        editor.set_value([test])
        path = tmp_path / "config.yaml"
        config = {"fast_fail": {"test_level": True}, "tests": editor.get_value()}
        path.write_text(yaml.dump(config))

        _, experiment = ConfigurationManager().load_full_config(str(path))

        assert experiment.tests[0].fast_fail_enabled is given.get("fast_fail_enabled")

    def test_a_service_section_leaves_the_switches_it_does_not_give_unset(self, client):
        form = _opened_with(
            ServiceConfig, {"docker": {"build_args": {"A": "b"}, "use_buildx": "true"}}
        )

        assert form.get_value()["docker"] == {
            "force_build_docker_image": None,
            "no_docker_cache": None,
            "use_buildx": "true",
            "build_args": {"A": "b"},
            **{
                name: None
                for name in ServiceDockerOverrideConfig.model_fields
                if name
                not in (
                    "force_build_docker_image",
                    "no_docker_cache",
                    "use_buildx",
                    "build_args",
                )
            },
        }


class TestRequiredSwitchOrChoice:
    def test_it_keeps_its_widget_and_its_default(self, client):
        form = _opened_with(_Required, None)
        [switch] = [e for e in client.elements.values() if isinstance(e, ui.switch)]

        assert switch.value is True
        assert _select(client, "Level").options == ["LOW", "HIGH"]
        assert _select(client, "Mode").options == ["fast", "slow"]
        assert form.get_value() == {"switch": True, "level": "HIGH", "mode": "slow"}

    @both_loads
    @pytest.mark.parametrize(
        ("value", "read"),
        [("false", False), ("true", True), (0, False), (False, False)],
        ids=repr,
    )
    def test_a_switch_written_as_text_is_read(self, client, load, value, read):
        form = load(_Required, {"switch": value})
        [switch] = [e for e in client.elements.values() if isinstance(e, ui.switch)]

        assert switch.value is read
        assert form.get_value()["switch"] is value
