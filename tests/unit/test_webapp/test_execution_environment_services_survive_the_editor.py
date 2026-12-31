"""The webapp keeps an execution environment's services selection.

The Test editor edits each execution environment entry through a
PydanticForm of ExecutionEnvironmentConfig, which renders the base fields
(services among them) and a sub-form of the chosen plugin's own fields. Saving
an entry keeps the services list it was loaded with, and an empty Services box
saves no list, so the environment keeps its default selection. An opened entry
also keeps its plugin's own fields, and another plugin's sub-form takes none of
them. A key that neither the base model nor the plugin declares has no widget;
it is saved as loaded, under the type it was loaded with. The network
environment is edited through the same kind of form. A service name is saved
without its surrounding spaces.

What a loaded entry leaves out is saved with its plugin's own default, also when
nobody opens the entry and when a function builds the default. A field of a
nested section is kept even when a base field has its name. A type the page does
not list stays the entry's type. A gdb entry saved from its form loads, with its
variables as a mapping.

The topology overview shows an environment on a service only when the
environment wraps it: the services its list names, or without a list the IUTs
only, or every service for iterations. The overview is compared with the
selection of the environment itself, set up on the same test.
"""

import copy
from types import SimpleNamespace
from typing import Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
import yaml
from nicegui import ui
from pydantic import BaseModel, Field, ValidationError, computed_field

from panther.config.core.components.builders import ExperimentBuilder
from panther.config.core.manager import ConfigurationManager
from panther.config.core.models.environment import (
    ExecutionEnvironmentConfig,
    NetworkEnvironmentConfig,
)
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.core.plugin_decorators import get_plugin_by_name
from panther.plugins.environments.execution_environment.iterations import (
    config_schema as iterations_schema,
)
from panther.plugins.environments.execution_environment.iterations.iterations import (
    IterationsEnvironment,
)
from panther.plugins.environments.execution_environment.memcheck.config_schema import (
    MemcheckConfig,
)
from panther.plugins.environments.execution_environment.memcheck.memcheck import (
    MemcheckEnvironment,
)
from panther.webapp.components.forms.dict_list_widgets import ModelListEditor
from panther.webapp.components.forms.plugin_forms import (
    get_plugin_form_info,
    list_available_plugins,
)
from panther.webapp.components.forms.pydantic_form import FormConfig, PydanticForm
from panther.webapp.components.forms.test_list_editor import TestListEditor
from panther.webapp.services.topology_service import TopologyService

IUT = "picoquic_server"
TESTER = "ivy_client"


@pytest.fixture
def client(render_client):
    with render_client("/execution-environment-services") as rendered:
        yield rendered


def _plugin_names():
    return [
        plugin["name"]
        for plugin in list_available_plugins(plugin_type="execution_environment")
    ]


# ── The Test editor's form ───────────────────────────────────────────


@pytest.mark.parametrize(
    "env_type", ["memcheck", "strace", "iterations", "gdb"], ids=str
)
def test_an_entry_keeps_its_services_list_through_the_editor(client, env_type):
    assert env_type in _plugin_names()
    entry = ExecutionEnvironmentConfig(
        type=env_type, services=[TESTER], critical_services=[IUT]
    )

    value = PydanticForm(ExecutionEnvironmentConfig, instance=entry).get_value()

    assert value["services"] == [TESTER]
    assert value["critical_services"] == [IUT]


def test_a_new_gdb_entry_with_an_empty_services_box_saves_no_list(client):
    # The Add dialog opens an empty form and the user then picks gdb.
    assert "gdb" in _plugin_names()
    form = PydanticForm(ExecutionEnvironmentConfig)
    form.set_field_value("type", "gdb")

    value = form.get_value()

    assert value["type"] == "gdb"
    assert value["services"] is None


@pytest.mark.parametrize("env_type", ["memcheck", "helgrind", "strace", "gdb"], ids=str)
def test_a_new_entry_saves_the_plugins_default_for_a_field_it_redeclares(
    client, env_type
):
    # memcheck's output_format is "xml", helgrind's "text": what loading gives
    # an entry that omits the key, and what the plugin's own validator takes.
    config_model = get_plugin_form_info(env_type).config_model
    form = PydanticForm(ExecutionEnvironmentConfig)
    form.set_field_value("type", env_type)

    value = form.get_value()

    for field in ("output_format", "failure_threshold_count"):
        assert value[field] == config_model.model_fields[field].default
    # Loading reads the saved entry through this class.
    config_model(**value)


def test_a_new_entry_saved_with_its_preselected_type_saves_that_plugins_default(
    client,
):
    # The user keeps the type the Add dialog pre-selects and saves. memcheck
    # is listed first so the pre-selected default ("xml") is not the base's.
    plugins = list_available_plugins(plugin_type="execution_environment")
    first = sorted(plugins, key=lambda plugin: plugin["name"] != "memcheck")
    with patch(
        "panther.webapp.components.forms.plugin_forms.list_available_plugins",
        return_value=first,
    ):
        value = PydanticForm(ExecutionEnvironmentConfig).get_value()

    assert value["type"] == "memcheck"
    assert value["output_format"] == "xml"


def test_a_type_picked_after_another_gets_its_own_default(client):
    # memcheck sets output_format to "xml"; iterations' own default is the
    # base's "json", which must come back.
    form = PydanticForm(ExecutionEnvironmentConfig)
    form.set_field_value("type", "memcheck")
    form.set_field_value("type", "iterations")

    value = form.get_value()

    assert value["output_format"] == "json"


def test_a_new_gperf_cpu_entry_saves_the_base_output_format(client):
    # gperf_cpu declares no output_format of its own, so the form keeps the
    # base's default, as loading an entry that omits the key gives it.
    assert "gperf_cpu" in _plugin_names()
    form = PydanticForm(ExecutionEnvironmentConfig)
    form.set_field_value("type", "gperf_cpu")

    value = form.get_value()

    assert value["type"] == "gperf_cpu"
    assert value["output_format"] == (
        ExecutionEnvironmentConfig.model_fields["output_format"].default
    )


def test_an_opened_entry_keeps_a_redeclared_field_it_was_loaded_with(client):
    entry = ExecutionEnvironmentConfig(type="memcheck", output_format="text")

    value = PydanticForm(ExecutionEnvironmentConfig, instance=entry).get_value()

    assert value["output_format"] == "text"


def test_a_field_of_the_plugin_sub_form_is_still_saved(client):
    assert "memcheck" in _plugin_names()
    form = PydanticForm(ExecutionEnvironmentConfig)
    # Not memcheck's default leak_check, which is "summary".
    form.set_value({"type": "memcheck", "leak_check": "full"})

    value = form.get_value()

    assert value["type"] == "memcheck"
    assert value["leak_check"] == "full"


def test_opening_an_entry_keeps_a_field_of_the_plugin_sub_form(client):
    # The edit dialog opens an entry as PydanticForm(element_type, instance=item)
    # (ModelListEditor._open_edit_dialog); set_value above is not that path.
    assert "memcheck" in _plugin_names()
    # Not memcheck's default leak_check, which is "summary".
    entry = ExecutionEnvironmentConfig(type="memcheck", leak_check="full")

    value = PydanticForm(ExecutionEnvironmentConfig, instance=entry).get_value()

    assert value["leak_check"] == "full"


@pytest.mark.parametrize(
    "env_type, field, loaded",
    [
        ("iterations", "iterations", 5),
        ("strace", "excluded_syscalls", ["futex", "nanosleep"]),
        ("strace", "trace_children", False),
    ],
    ids=["number", "list", "switch"],
)
def test_opening_an_entry_keeps_each_kind_of_plugin_field(
    client, env_type, field, loaded
):
    assert env_type in _plugin_names()
    entry = ExecutionEnvironmentConfig(**{"type": env_type, field: loaded})
    default = get_plugin_form_info(env_type).config_model().model_dump()[field]

    value = PydanticForm(ExecutionEnvironmentConfig, instance=entry).get_value()

    assert loaded != default
    assert value[field] == loaded


def test_opening_a_network_environment_keeps_a_field_of_its_plugin(client):
    names = [
        plugin["name"]
        for plugin in list_available_plugins(plugin_type="network_environment")
    ]
    assert "docker_compose" in names
    # Not docker_compose's default deploy_timeout, which is 300.
    entry = NetworkEnvironmentConfig(type="docker_compose", deploy_timeout=900)

    value = PydanticForm(NetworkEnvironmentConfig, instance=entry).get_value()

    assert value["type"] == "docker_compose"
    assert value["deploy_timeout"] == 900


@pytest.mark.parametrize(
    "env_type, field, written, read",
    [
        ("iterations", "iterations", "5", 5),
        # The text states the default, 20000000.
        ("memcheck", "freelist_vol", "20000000", 20000000),
        # Off by default, then on by default.
        ("memcheck", "track_origins", "false", False),
        ("strace", "trace_children", "false", False),
    ],
    ids=["number", "default-number", "switch-off", "switch-on"],
)
def test_opening_an_entry_reads_a_field_written_as_text(
    client, env_type, field, written, read
):
    # The entry is a base model, which keeps the plugin's fields as written.
    assert env_type in _plugin_names()
    entry = ExecutionEnvironmentConfig(**{"type": env_type, field: written})

    form = PydanticForm(ExecutionEnvironmentConfig, instance=entry)

    label = field.replace("_", " ").title()
    [shown] = [
        element.value
        for element in client.layout.descendants()
        if (isinstance(element, ui.number) and element.props.get("label") == label)
        or (isinstance(element, ui.switch) and element.text == label)
    ]
    assert shown == read and type(shown) is type(read)
    # Saved as written, since the user changed nothing.
    assert form.get_value()[field] == written


def test_opening_an_entry_keeps_a_value_its_plugin_refuses(client):
    assert "iterations" in _plugin_names()
    config_model = get_plugin_form_info("iterations").config_model
    with pytest.raises(ValidationError):
        config_model(iterations="many")
    entry = ExecutionEnvironmentConfig(
        type="iterations", iterations="many", delay_between_iterations=3
    )

    value = PydanticForm(ExecutionEnvironmentConfig, instance=entry).get_value()

    assert value["iterations"] == "many"
    # The other field of the entry is kept.
    assert value["delay_between_iterations"] == 3


class TypeWithoutDefault(ExecutionEnvironmentConfig):
    """A plugin's config class that leaves type required, as its base does."""

    depth: int = Field(1)
    deep: bool = Field(True)


class OwnRequiredField(ExecutionEnvironmentConfig):
    """A plugin's config class with a required field of its own."""

    type: str = "mine"
    tool_path: str = Field(...)
    depth: int = Field(1)
    deep: bool = Field(True)


@pytest.mark.parametrize(
    "config_model", [TypeWithoutDefault, OwnRequiredField], ids=lambda c: c.__name__
)
def test_opening_an_entry_keeps_the_fields_of_a_class_with_a_required_one(
    client, config_model
):
    # The class refuses any field read without the required one.
    with pytest.raises(ValidationError):
        config_model(depth="7")
    entry = ExecutionEnvironmentConfig(
        type="mine", tool_path="/opt/tool", depth="7", deep="false"
    )
    forms = "panther.webapp.components.forms.plugin_forms"
    with (
        patch(f"{forms}.list_available_plugins", return_value=[{"name": "mine"}]),
        patch(
            f"{forms}.get_plugin_form_info",
            return_value=SimpleNamespace(config_model=config_model),
        ),
    ):
        form = PydanticForm(ExecutionEnvironmentConfig, instance=entry)

    value = form.get_value()

    assert value["type"] == "mine"
    assert (value["depth"], value["deep"]) == ("7", "false")
    numbers = _shown(client.layout, ui.number, label="Depth")
    assert [number.value for number in numbers] == [7]
    if "tool_path" in config_model.model_fields:
        assert value["tool_path"] == "/opt/tool"


def test_opening_a_network_environment_with_a_list_for_a_mapping_keeps_it(client):
    # Compose files may write environment as a list; docker_compose's own
    # field is a mapping and refuses one.
    entry = NetworkEnvironmentConfig(
        type="docker_compose", environment=["A=b"], deploy_timeout=900
    )

    value = PydanticForm(NetworkEnvironmentConfig, instance=entry).get_value()

    assert value["type"] == "docker_compose"
    assert value["environment"] == ["A=b"]
    assert value["deploy_timeout"] == 900


def _pick_type(client, env_type):
    """Change the type select as a user's pick does: through its value."""
    [select] = [
        element
        for element in client.elements.values()
        if isinstance(element, ui.select) and element.props.get("label") == "Type"
    ]
    select.set_value(env_type)


def test_a_type_picked_after_the_opened_one_shows_its_own_defaults(client):
    # memcheck and helgrind each declare a suppression_file, unset by default.
    assert {"memcheck", "helgrind"} <= set(_plugin_names())
    entry = ExecutionEnvironmentConfig(
        type="memcheck", leak_check="full", suppression_file="/memcheck.supp"
    )
    form = PydanticForm(ExecutionEnvironmentConfig, instance=entry)
    opened = form.get_value()

    _pick_type(client, "helgrind")
    picked = form.get_value()
    _pick_type(client, "memcheck")
    picked_again = form.get_value()

    assert opened["suppression_file"] == "/memcheck.supp"
    assert picked["type"] == "helgrind"
    assert not picked["suppression_file"]
    assert picked_again["type"] == "memcheck"
    assert picked_again["leak_check"] == "full"
    assert picked_again["suppression_file"] == "/memcheck.supp"


def test_a_type_picked_after_a_set_shows_that_types_fields(client):
    assert {"memcheck", "iterations"} <= set(_plugin_names())
    form = PydanticForm(ExecutionEnvironmentConfig)
    form.set_value({"type": "memcheck", "leak_check": "full"})

    _pick_type(client, "iterations")
    value = form.get_value()

    assert value["type"] == "iterations"
    assert value["iterations"] == 1
    assert "leak_check" not in value


def test_a_type_set_from_code_drops_the_values_the_form_was_opened_with(client):
    assert {"memcheck", "helgrind"} <= set(_plugin_names())
    entry = ExecutionEnvironmentConfig(type="memcheck", leak_check="full")
    form = PydanticForm(ExecutionEnvironmentConfig, instance=entry)
    form.set_field_value("type", "helgrind")

    _pick_type(client, "memcheck")
    value = form.get_value()

    assert value["type"] == "memcheck"
    assert value["leak_check"] == "summary"


def _type_select(client):
    """Return the form's one type select."""
    [select] = [
        element
        for element in client.layout.descendants()
        if isinstance(element, ui.select) and element.props.get("label") == "Type"
    ]
    return select


def test_an_opened_type_that_is_not_listed_gives_its_values_to_no_other(client):
    # memcheck and helgrind each declare a suppression_file; only helgrind is
    # listed.
    helgrind = [
        plugin
        for plugin in list_available_plugins(plugin_type="execution_environment")
        if plugin["name"] == "helgrind"
    ]
    entry = ExecutionEnvironmentConfig(
        type="memcheck", suppression_file="/memcheck.supp"
    )
    with patch(
        "panther.webapp.components.forms.plugin_forms.list_available_plugins",
        return_value=helgrind,
    ):
        form = PydanticForm(ExecutionEnvironmentConfig, instance=entry)

    opened = form.get_value()
    _pick_type(client, "helgrind")
    picked = form.get_value()

    assert opened["type"] == "memcheck"
    assert opened["suppression_file"] == "/memcheck.supp"
    assert picked["type"] == "helgrind"
    assert not picked["suppression_file"]


#: A new form, and one opened from an entry with a field that is not the default.
STARTS = [None, {"type": "memcheck", "leak_check": "full"}]
START_IDS = ["new", "opened"]


@pytest.mark.parametrize("start", STARTS, ids=START_IDS)
def test_a_second_set_shows_the_default_of_a_plugin_field_it_leaves_out(client, start):
    # The type stays memcheck, whose default leak_check is "summary".
    form = PydanticForm(ExecutionEnvironmentConfig, instance=start)
    form.set_value({"type": "memcheck", "leak_check": "yes"})
    first = form.get_value()

    form.set_value({"type": "memcheck"})
    second = form.get_value()

    assert first["leak_check"] == "yes"
    assert second["leak_check"] == "summary"


def _sub_forms_built(action):
    """Return the config class of each plugin sub-form the action builds."""
    with patch.object(
        PydanticForm, "__init__", autospec=True, side_effect=PydanticForm.__init__
    ) as build:
        action()
    # Each call's arguments start with the form and its model class.
    models = [call.args[1] for call in build.call_args_list]
    return [m.__name__ for m in models if m is not ExecutionEnvironmentConfig]


def test_opening_the_form_and_each_pick_build_the_plugin_sub_form_once(client):
    assert {"memcheck", "iterations"} <= set(_plugin_names())

    built = [
        _sub_forms_built(
            lambda: PydanticForm(
                ExecutionEnvironmentConfig, instance={"type": "memcheck"}
            )
        ),
        _sub_forms_built(lambda: _pick_type(client, "iterations")),
        _sub_forms_built(lambda: _pick_type(client, "memcheck")),
    ]

    assert built == [["MemcheckConfig"], ["IterationsConfig"], ["MemcheckConfig"]]


@pytest.mark.parametrize("start", STARTS, ids=START_IDS)
def test_each_set_of_the_type_builds_the_plugin_sub_form_once(client, start):
    form = PydanticForm(ExecutionEnvironmentConfig, instance=start)
    # The first set below keeps the type and still builds the sub-form, which
    # gives its fields their defaults back; the other two change the type.
    form.set_field_value("type", "memcheck")

    built = [
        _sub_forms_built(lambda: form.set_field_value("type", "memcheck")),
        _sub_forms_built(lambda: form.set_field_value("type", "iterations")),
        _sub_forms_built(lambda: form.set_field_value("type", "memcheck")),
    ]

    assert built == [["MemcheckConfig"], ["IterationsConfig"], ["MemcheckConfig"]]


def _opened(model, entry, config=None):
    """Return a form opened from the entry's model, as the edit dialog opens it."""
    return PydanticForm(model, instance=model(**entry), config=config)


def _opened_from_a_dict(model, entry, config=None):
    """Return a form opened from the entry as a dict, which the form also takes.

    No dialog does this. It is for an entry the model refuses: one without a
    type, or with a key that is no text.
    """
    return PydanticForm(model, instance=entry, config=config)


def _filled(model, entry, config=None):
    """Return a new form the entry is then loaded into, as a file's load does."""
    form = PydanticForm(model, config=config)
    form.set_value(entry)
    return form


#: The two ways a loaded entry reaches its form.
LOADS = [_opened, _filled]
LOAD_IDS = ["opened", "filled"]
#: The same for an entry the model refuses.
DICT_LOADS = [_opened_from_a_dict, _filled]
DICT_LOAD_IDS = ["opened-from-a-dict", "filled"]


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
@pytest.mark.parametrize(
    "loaded",
    ["x", 7, 1.5, False, None, ["a", 1, {"b": None}], {"a": {"b": [1, "2"]}}],
    ids=["text", "number", "fraction", "switch", "null", "list", "map"],
)
def test_an_entry_keeps_a_key_nothing_declares(client, load, loaded):
    assert "my_key" not in MemcheckConfig.model_fields
    form = load(ExecutionEnvironmentConfig, {"type": "memcheck", "my_key": loaded})

    value = form.get_value()

    assert value["type"] == "memcheck"
    assert "my_key" in value
    assert value["my_key"] == loaded
    assert type(value["my_key"]) is type(loaded)


def test_the_test_list_keeps_a_key_nothing_declares_in_each_environment(client):
    # The page loads a file this way: the network environment's form is built
    # empty and then filled.
    test = _test({"type": "memcheck", "my_key": "execution"})
    test["network_environment"]["my_key"] = "network"
    editor = TestListEditor()

    editor.set_value([test])
    [saved] = editor.get_value()

    assert saved["network_environment"]["type"] == "docker_compose"
    assert saved["network_environment"]["my_key"] == "network"
    assert saved["execution_environment"][0]["my_key"] == "execution"


def test_the_test_list_keeps_a_key_nothing_declares_of_the_test_itself(client):
    test = _test({"type": "memcheck"})
    test["my_key"] = "test"
    editor = TestListEditor()

    editor.set_value([test])
    [saved] = editor.get_value()

    assert saved["name"] == test["name"]
    assert saved["my_key"] == "test"


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
def test_a_key_nothing_declares_belongs_to_the_type_it_was_loaded_with(client, load):
    assert {"memcheck", "helgrind"} <= set(_plugin_names())
    form = load(ExecutionEnvironmentConfig, {"type": "memcheck", "my_key": "x"})

    _pick_type(client, "helgrind")
    picked = form.get_value()
    _pick_type(client, "memcheck")
    picked_again = form.get_value()

    assert picked["type"] == "helgrind"
    assert "my_key" not in picked
    assert picked_again["type"] == "memcheck"
    assert picked_again["my_key"] == "x"


@pytest.mark.parametrize("load", DICT_LOADS, ids=DICT_LOAD_IDS)
def test_an_entry_without_a_type_keeps_its_keys_under_the_type_shown(client, load):
    form = load(ExecutionEnvironmentConfig, {"my_key": "x"})
    shown = form.get_value()
    other = next(name for name in _plugin_names() if name != shown["type"])

    _pick_type(client, other)
    picked = form.get_value()

    assert shown["my_key"] == "x"
    assert picked["type"] == other
    assert "my_key" not in picked


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
def test_a_type_set_from_code_drops_the_keys_nothing_declares(client, load):
    form = load(ExecutionEnvironmentConfig, {"type": "memcheck", "my_key": "x"})

    form.set_field_value("type", "memcheck")
    value = form.get_value()

    assert value["type"] == "memcheck"
    assert "my_key" not in value


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
@pytest.mark.parametrize(
    "second",
    [{"type": "memcheck", "my_other_key": "y"}, {"my_other_key": "y"}],
    ids=["same-type", "no-type"],
)
def test_a_second_set_replaces_the_keys_nothing_declares(client, load, second):
    form = load(ExecutionEnvironmentConfig, {"type": "memcheck", "my_key": "x"})

    form.set_value(second)
    value = form.get_value()

    assert value["type"] == "memcheck"
    assert "my_key" not in value
    assert value["my_other_key"] == "y"


@pytest.mark.parametrize("load", DICT_LOADS, ids=DICT_LOAD_IDS)
def test_a_key_that_is_no_text_is_dropped(client, load):
    # YAML reads 2: as a number and yes: as true. The form builds its model
    # from keywords, which must be text.
    entry = {"type": "memcheck", 2: "a", True: "b", None: "c", "my_key": "x"}
    form = load(ExecutionEnvironmentConfig, entry)

    value = form.get_value()

    assert value["my_key"] == "x"
    assert all(isinstance(key, str) for key in value)


def _load_with_class(load, config_model, entry):
    """Load an entry of a plugin only this load knows, with the given class."""
    forms = "panther.webapp.components.forms.plugin_forms"
    info = config_model and SimpleNamespace(config_model=config_model)
    with (
        patch(f"{forms}.list_available_plugins", return_value=[{"name": "mine"}]),
        patch(f"{forms}.get_plugin_form_info", return_value=info),
    ):
        return load(ExecutionEnvironmentConfig, entry)


class AddsAKey(ExecutionEnvironmentConfig):
    """A plugin's config class whose dump adds a key it declares no field for."""

    type: str = "mine"

    @computed_field
    @property
    def summary(self) -> str:
        """The added key, as an earlier save wrote it into the file."""
        return "from the class"


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
def test_a_kept_key_never_replaces_a_value_the_plugins_fields_give(client, load):
    entry = {"type": "mine", "summary": "loaded", "my_key": "x"}
    form = _load_with_class(load, AddsAKey, entry)

    value = form.get_value()

    assert value["summary"] == "from the class"
    assert value["my_key"] == "x"


class LeavesAFieldOut(ExecutionEnvironmentConfig):
    """A plugin's config class that leaves a declared field out of its dump."""

    type: str = "mine"
    token: str = Field("", exclude=True)


def test_a_key_the_plugins_class_declares_is_not_kept_beside_its_fields(client):
    entry = {"type": "mine", "token": "t", "my_key": "x"}
    form = _load_with_class(_filled, LeavesAFieldOut, entry)

    # The registry knows no such plugin any more: the form goes by the class it
    # was built with.
    assert get_plugin_form_info("mine") is None
    value = form.get_value()

    assert "token" not in value
    assert value["my_key"] == "x"


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
def test_a_type_without_a_config_class_keeps_every_key_of_its_own(client, load):
    entry = {"type": "mine", "leak_check": "full", "services": [IUT]}
    form = _load_with_class(load, None, entry)

    value = form.get_value()

    assert value["type"] == "mine"
    assert value["leak_check"] == "full"
    assert value["services"] == [IUT]


def test_a_type_without_a_config_class_keeps_its_keys_when_picked_again(client):
    # memcheck's class declares leak_check; the entry's type has no class.
    plugins = [{"name": "mine"}, {"name": "memcheck"}]
    with patch(
        "panther.webapp.components.forms.plugin_forms.list_available_plugins",
        return_value=plugins,
    ):
        form = _opened(
            ExecutionEnvironmentConfig, {"type": "mine", "leak_check": "mine too"}
        )

    _pick_type(client, "memcheck")
    picked = form.get_value()
    _pick_type(client, "mine")
    picked_again = form.get_value()

    assert picked["leak_check"] == "summary"
    assert picked_again["type"] == "mine"
    assert picked_again["leak_check"] == "mine too"


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
def test_a_base_field_the_form_leaves_out_is_not_kept(client, load):
    # The base model declares services, so it is no undeclared key, even for a
    # type without a config class.
    without = FormConfig(exclude_fields=frozenset({"services"}))
    entry = {"type": "mine", "services": [IUT], "my_key": "x"}
    form = _load_with_class(lambda model, data: load(model, data, without), None, entry)

    value = form.get_value()

    assert value["services"] is None
    assert value["my_key"] == "x"


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
def test_another_type_takes_no_key_of_an_entry_whose_type_is_not_listed(client, load):
    assert "no_such_env" not in _plugin_names()
    form = load(ExecutionEnvironmentConfig, {"type": "no_such_env", "my_key": "x"})

    loaded = form.get_value()
    _pick_type(client, "memcheck")
    picked = form.get_value()
    _pick_type(client, "no_such_env")
    picked_again = form.get_value()

    assert (loaded["type"], loaded["my_key"]) == ("no_such_env", "x")
    assert picked["type"] == "memcheck"
    assert "my_key" not in picked
    assert (picked_again["type"], picked_again["my_key"]) == ("no_such_env", "x")


# ── A type that is not listed ────────────────────────────────────────


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
@pytest.mark.parametrize(
    "model, env_type, own_key, plugin_field",
    [
        (ExecutionEnvironmentConfig, "no_such_env", "my_key", "leak_check"),
        (NetworkEnvironmentConfig, "no_such_net", "my_key", "deploy_timeout"),
        # strace has a config class, as an execution environment.
        (NetworkEnvironmentConfig, "strace", "strace_binary", "trace_children"),
        # The file gives a type, though an empty one.
        (ExecutionEnvironmentConfig, "", "my_key", "leak_check"),
    ],
    ids=["execution", "network", "another-kind-of-plugin", "empty"],
)
def test_a_type_that_is_not_listed_stays_with_its_own_keys_only(
    client, load, model, env_type, own_key, plugin_field
):
    form = load(model, {"type": env_type, own_key: "x", "critical_services": [IUT]})

    value = form.get_value()

    assert _type_select(client).value == env_type
    assert value["type"] == env_type
    assert value["critical_services"] == [IUT]
    assert set(value) - set(model.model_fields) == {own_key}
    assert value[own_key] == "x"
    assert plugin_field not in value


def test_the_test_list_keeps_a_type_that_is_not_listed_in_each_environment(client):
    test = _test({"type": "no_such_env", "my_key": "execution"})
    test["network_environment"] = {"type": "no_such_net", "my_key": "network"}
    editor = TestListEditor()

    editor.set_value([test])
    [saved] = editor.get_value()

    network, [execution] = saved["network_environment"], saved["execution_environment"]
    assert (network["type"], network["my_key"]) == ("no_such_net", "network")
    assert (execution["type"], execution["my_key"]) == ("no_such_env", "execution")


def test_a_type_that_is_not_listed_is_an_option_until_another_is_set(client):
    form = PydanticForm(ExecutionEnvironmentConfig)
    listed = list(_type_select(client).options)

    form.set_value({"type": "no_such_env"})
    with_it = list(_type_select(client).options)
    form.set_value({"type": "memcheck"})
    without_it = list(_type_select(client).options)

    assert "no_such_env" not in listed
    assert with_it == [*listed, "no_such_env"]
    assert without_it == listed
    assert form.get_value()["type"] == "memcheck"


@pytest.mark.parametrize("env_type", [5, None, ["memcheck"]], ids=str)
def test_a_type_that_is_no_text_is_saved_as_loaded(client, env_type):
    form = PydanticForm(ExecutionEnvironmentConfig)

    form.set_value({"type": env_type})

    assert _type_select(client).value is None
    assert form.get_value()["type"] == env_type


def test_a_type_that_is_not_listed_takes_no_default_of_the_type_before_it(client):
    # memcheck sets output_format to "xml"; nothing gives no_such_env one, so
    # the base's comes back.
    form = PydanticForm(ExecutionEnvironmentConfig)
    form.set_field_value("type", "memcheck")
    before = form.get_value()["output_format"]

    form.set_field_value("type", "no_such_env")

    assert before == "xml"
    assert form.get_value()["output_format"] == "json"


# ── A loaded entry that leaves a field out ───────────────────────────


def _listed_at_once(entry):
    """Return the entry as an entry list opened with it saves it."""
    [saved] = ModelListEditor(
        "execution_environment", ExecutionEnvironmentConfig, initial=[entry]
    ).get_value()
    return saved


def _listed_by_a_load(entry):
    """Return the entry as the page saves it after loading a file with it."""
    editor = TestListEditor()
    editor.set_value([_test(entry)])
    [saved] = editor.get_value()
    [entry] = saved["execution_environment"]
    return entry


#: The two ways a file's entry reaches the list. Nobody opens it.
LISTS = [_listed_at_once, _listed_by_a_load]
LIST_IDS = ["at-once", "by-a-load"]
EXECUTION_TYPES = [
    "strace",
    "helgrind",
    "gdb",
    "memcheck",
    "gperf_cpu",
    "gperf_heap",
    "iterations",
]


@pytest.mark.parametrize("save", LISTS, ids=LIST_IDS)
@pytest.mark.parametrize("env_type", EXECUTION_TYPES)
def test_an_entry_nobody_opens_is_saved_with_its_plugins_defaults(
    client, save, env_type
):
    # Loading reads the entry through the plugin's class.
    read = get_plugin_form_info(env_type).config_model(type=env_type).model_dump()

    saved = save({"type": env_type})

    base_fields = list(ExecutionEnvironmentConfig.model_fields)
    assert {name: saved[name] for name in base_fields} == {
        name: read[name] for name in base_fields
    }


def test_the_list_of_types_is_every_execution_environment():
    assert sorted(EXECUTION_TYPES) == sorted(_plugin_names())


@pytest.mark.parametrize("save", LISTS, ids=LIST_IDS)
@pytest.mark.parametrize(
    "env_type, given",
    # helgrind refuses json, which is for loading to say.
    [("memcheck", "json"), ("memcheck", "text"), ("helgrind", "json")],
)
def test_an_entry_nobody_opens_keeps_a_value_it_gives(client, save, env_type, given):
    saved = save({"type": env_type, "output_format": given, "my_key": "x"})

    assert saved["output_format"] == given
    assert saved["my_key"] == "x"


@pytest.mark.parametrize("save", LISTS, ids=LIST_IDS)
def test_an_entry_of_no_known_plugin_is_saved_with_the_base_defaults(client, save):
    saved = save({"type": "no_such_env", "my_key": "x"})

    base = ExecutionEnvironmentConfig(type="no_such_env", my_key="x")
    assert saved == base.model_dump(mode="json")


def _loaded_from_a_file(tmp_path, tests):
    """Return the one test's one entry, loaded as ``panther run`` does."""
    path = tmp_path / "saved.yaml"
    path.write_text(yaml.safe_dump({"tests": tests}), encoding="utf-8")
    _, experiment = ConfigurationManager().load_full_config(str(path))
    [loaded] = experiment.tests[0].execution_environment
    return loaded


@pytest.mark.parametrize("env_type", EXECUTION_TYPES)
def test_a_file_saved_without_opening_its_entry_loads(client, tmp_path, env_type):
    # Its network environment gives no name either.
    editor = TestListEditor()
    editor.set_value([_test({"type": env_type})])

    loaded = _loaded_from_a_file(tmp_path, editor.get_value())

    config_model = get_plugin_form_info(env_type).config_model
    assert loaded.type == env_type
    assert loaded.output_format == config_model().output_format


def _opened_from_the_list(entry):
    """Return the form the edit dialog opens for a loaded entry."""
    return _opened(ExecutionEnvironmentConfig, _listed_at_once(entry))


def test_a_plugins_default_does_not_follow_an_entry_to_another_type(client):
    # The list wrote "xml" into the entry, which gave no output_format.
    form = _opened_from_the_list({"type": "memcheck"})
    opened = form.get_value()

    _pick_type(client, "iterations")

    assert opened["output_format"] == "xml"
    assert form.get_value()["output_format"] == "json"


def test_a_value_the_entry_gives_follows_it_to_another_type(client):
    form = _opened_from_the_list({"type": "memcheck", "output_format": "text"})

    _pick_type(client, "iterations")

    assert form.get_value()["output_format"] == "text"


#: The two ways an entry nobody edited reaches a form: the edit dialog, which
#: opens it from the list, and a load.
FORMS = [
    _opened_from_the_list,
    lambda entry: _filled(ExecutionEnvironmentConfig, entry),
]
FORM_IDS = ["dialog", "load"]


@pytest.mark.parametrize("form_of", FORMS, ids=FORM_IDS)
@pytest.mark.parametrize(
    "env_type, field, typed",
    [("memcheck", "output_format", "text"), ("strace", "failure_threshold_count", 7)],
    ids=["text", "number"],
)
def test_a_value_the_user_types_stays_when_another_type_is_picked(
    client, form_of, env_type, field, typed
):
    form = form_of({"type": env_type})
    form.set_field_value(field, typed)

    # It has no default of its own for either field.
    _pick_type(client, "iterations")

    assert form.get_value()[field] == typed


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
def test_a_given_value_that_is_the_plugins_default_goes_as_the_default_does(
    client, load
):
    # The list writes the default into an entry, so the two look the same.
    entry = {"type": "memcheck", "output_format": "xml"}
    form = load(ExecutionEnvironmentConfig, entry)

    _pick_type(client, "iterations")

    assert form.get_value()["output_format"] == "json"


def test_a_value_typed_after_a_type_is_picked_stays_when_another_is(client):
    form = PydanticForm(ExecutionEnvironmentConfig)
    _pick_type(client, "memcheck")
    form.set_field_value("output_format", "text")

    _pick_type(client, "iterations")

    assert form.get_value()["output_format"] == "text"


@pytest.mark.parametrize("form_of", FORMS, ids=FORM_IDS)
@pytest.mark.parametrize(
    "entry, before, field, typed",
    [
        ({"type": "strace"}, [7], "failure_threshold_count", 3),
        ({"type": "memcheck", "output_format": "json"}, [], "output_format", "xml"),
    ],
    ids=["edited-before", "given"],
)
def test_a_typed_value_that_an_earlier_type_had_as_its_default_stays(
    client, form_of, entry, before, field, typed
):
    # The loaded type's own default for the field is the value typed later.
    form = form_of(entry)
    for value in before:
        form.set_field_value(field, value)
    _pick_type(client, "iterations")
    form.set_field_value(field, typed)

    _pick_type(client, "gperf_cpu")

    assert form.get_value()[field] == typed


def test_a_plugins_own_default_replaces_a_typed_value(client):
    form = _opened_from_the_list({"type": "memcheck"})
    form.set_field_value("output_format", "text")

    _pick_type(client, "strace")

    assert form.get_value()["output_format"] == "normal"


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
@pytest.mark.parametrize(
    "model, entry, picks",
    [
        (
            ExecutionEnvironmentConfig,
            {"type": "no_such_env", "output_format": "text", "my_key": "x"},
            ["memcheck", "strace"],
        ),
        (
            ExecutionEnvironmentConfig,
            {"type": "no_such_env", "failure_threshold_count": 9},
            ["strace", "iterations"],
        ),
        (
            NetworkEnvironmentConfig,
            {"type": "no_such_net", "monitoring_interval_seconds": 7},
            ["docker_compose"],
        ),
        (
            ExecutionEnvironmentConfig,
            {"type": "memcheck", "output_format": "json"},
            ["strace"],
        ),
        (
            ExecutionEnvironmentConfig,
            {"type": "iterations", "output_format": "text"},
            ["memcheck", "gperf_cpu"],
        ),
        (
            NetworkEnvironmentConfig,
            {"type": "docker_compose", "monitoring_interval_seconds": 7},
            ["shadow_ns"],
        ),
    ],
    ids=[
        "not-listed-text",
        "not-listed-number",
        "not-listed-network",
        "listed-base-default",
        "listed",
        "listed-network",
    ],
)
def test_the_loaded_type_picked_again_brings_its_values_back(
    client, load, model, entry, picks
):
    form = load(model, entry)
    loaded = form.get_value()

    for env_type in [*picks, entry["type"]]:
        _pick_type(client, env_type)

    assert form.get_value() == loaded
    assert {name: loaded[name] for name in entry} == entry


@pytest.mark.parametrize("form_of", FORMS, ids=FORM_IDS)
def test_the_loaded_type_picked_again_gives_its_default_for_a_field_left_out(
    client, form_of
):
    form = form_of({"type": "memcheck"})

    _pick_type(client, "iterations")
    _pick_type(client, "memcheck")

    assert form.get_value()["output_format"] == "xml"


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
def test_a_value_brought_back_still_follows_the_entry_to_another_type(client, load):
    entry = {"type": "iterations", "output_format": "text"}
    form = load(ExecutionEnvironmentConfig, entry)

    for env_type in ["memcheck", "iterations", "gperf_cpu"]:
        _pick_type(client, env_type)

    assert form.get_value()["output_format"] == "text"


def test_a_value_typed_under_another_type_stays_when_the_loaded_one_returns(client):
    form = _opened_from_the_list({"type": "memcheck", "output_format": "json"})
    _pick_type(client, "iterations")
    form.set_field_value("output_format", "text")

    _pick_type(client, "memcheck")

    assert form.get_value()["output_format"] == "text"


def test_a_second_load_drops_the_value_typed_over_a_default(client):
    form = _filled(ExecutionEnvironmentConfig, {"type": "memcheck"})
    form.set_field_value("output_format", "text")

    form.set_value({"type": "iterations"})

    assert form.get_value()["output_format"] == "json"


def test_a_load_after_a_type_change_drops_the_value_typed_before_it(client):
    form = _filled(ExecutionEnvironmentConfig, {"type": "memcheck"})
    form.set_field_value("output_format", "text")
    _pick_type(client, "iterations")

    form.set_value({"type": "iterations"})

    assert form.get_value()["output_format"] == "json"


def test_a_form_that_leaves_a_redeclared_field_out_loads_twice(client):
    config = FormConfig(exclude_fields=frozenset({"output_format"}))
    form = _filled(ExecutionEnvironmentConfig, {"type": "memcheck"}, config)

    form.set_value({"type": "iterations"})

    assert form.get_value()["type"] == "iterations"


def test_a_loaded_network_environment_gets_its_plugins_default(client):
    # docker_compose checks its services every 10 seconds, the base every 5.
    base = NetworkEnvironmentConfig.model_fields["monitoring_interval_seconds"]
    editor = TestListEditor()

    editor.set_value([_test({"type": "memcheck"})])
    [saved] = editor.get_value()

    assert base.default == 5
    assert saved["network_environment"]["monitoring_interval_seconds"] == 10


# ── A nested section's fields ────────────────────────────────────────


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
@pytest.mark.parametrize(
    "env_type, path, given",
    [
        ("docker_compose", ("auxiliary_network", "subnet"), "10.9.0.0/24"),
        ("shadow_ns", ("network", "graph", "type"), "1_gbit_switch"),
        # No base field is named so.
        ("shadow_ns", ("hosts", "server", "ip_addr"), "11.0.0.9"),
    ],
    ids=["optional-section", "section", "another-name"],
)
def test_a_nested_field_with_a_base_fields_name_is_kept(
    client, load, env_type, path, given
):
    entry = given
    for name in reversed(path):
        entry = {name: entry}

    value = load(NetworkEnvironmentConfig, {"type": env_type, **entry}).get_value()

    for name in path:
        value = value[name]
    assert value == given


class Section(BaseModel):
    """A nested section with a field of its parent's name."""

    title: str = "inner"


class Page(BaseModel):
    """A model whose form leaves its own title out."""

    title: str = "outer"
    section: Section = Field(default_factory=Section)


@pytest.mark.parametrize("style", ["expansion", "card", "flat"])
def test_only_the_forms_own_fields_are_left_out(client, style):
    config = FormConfig(exclude_fields=frozenset({"title"}), section_style=style)

    form = PydanticForm(Page, config=config)
    form.set_value({"title": "mine", "section": {"title": "nested"}})

    assert form.get_value() == {"title": "outer", "section": {"title": "nested"}}


# ── A default a function builds ──────────────────────────────────────


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
@pytest.mark.parametrize(
    "model, env_type, field",
    [
        (ExecutionEnvironmentConfig, "gdb", "break_on_signals"),
        (ExecutionEnvironmentConfig, "gdb", "post_crash_commands"),
        (ExecutionEnvironmentConfig, "gdb", "asan_options"),
        (ExecutionEnvironmentConfig, "gdb", "debug_env_vars"),
        (NetworkEnvironmentConfig, "shadow_ns", "incompatibility"),
        (NetworkEnvironmentConfig, "shadow_ns", "hosts"),
    ],
)
def test_a_plugin_field_opens_with_the_default_a_function_builds(
    client, load, model, env_type, field
):
    config_model = get_plugin_form_info(env_type).config_model
    assert config_model.model_fields[field].default_factory is not None
    default = config_model().model_dump(mode="json")[field]

    value = load(model, {"type": env_type}).get_value()

    assert default
    assert value[field] == default


def _loaded_by_the_page(model, entry):
    """Return the network environment the page saves after loading a file."""
    editor = TestListEditor()
    editor.set_value([{"name": "t", "network_environment": entry, "services": {}}])
    [saved] = editor.get_value()
    return SimpleNamespace(get_value=lambda: saved["network_environment"])


@pytest.mark.parametrize(
    "load", [*LOADS, _loaded_by_the_page], ids=[*LOAD_IDS, "by-the-page"]
)
@pytest.mark.parametrize(
    "hosts",
    [
        {"client": {"ip_addr": "11.0.0.9"}},
        {"client": {"network_node_id": 2}},
        {"client": {}},
        {"server": {"start_time": "3s"}},
        {},
    ],
    ids=["address", "node", "empty-client", "server", "empty"],
)
def test_a_section_given_in_part_is_saved_as_it_loads(client, load, hosts):
    # shadow_ns builds a client at 11.0.0.2 that starts after 5s; a client the
    # file gives in part starts from its class's own 11.0.0.1 and 1s.
    config_model = get_plugin_form_info("shadow_ns").config_model
    entry = {"type": "shadow_ns", "hosts": hosts}

    saved = load(NetworkEnvironmentConfig, copy.deepcopy(entry)).get_value()

    assert config_model(**saved).model_dump() == config_model(**entry).model_dump()


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
def test_an_empty_list_the_entry_gives_stays_empty(client, load):
    form = load(ExecutionEnvironmentConfig, {"type": "gdb", "break_on_signals": []})

    assert form.get_value()["break_on_signals"] == []


class Tagged(BaseModel):
    """A nested section with a default a function builds."""

    tags: List[str] = Field(default_factory=lambda: ["a"])


class MayHaveTags(BaseModel):
    """A model whose nested section is off by default."""

    section: Optional[Tagged] = None


@pytest.mark.parametrize("asked, tags", [(True, ["a"]), (False, [])], ids=str)
def test_a_nested_section_builds_its_defaults_as_its_parent_does(client, asked, tags):
    form = PydanticForm(MayHaveTags, config=FormConfig(call_default_factory=asked))

    form.set_value({"section": {}})

    assert form.get_value() == {"section": {"tags": tags}}


class BuildsItsDefaults(ExecutionEnvironmentConfig):
    """A plugin's config class with defaults a function builds."""

    type: str = "mine"
    critical_services: List[str] = Field(default_factory=lambda: [IUT])
    variables: Dict[str, str] = Field(default_factory=lambda: {"LEVEL": "2"})
    labels: Dict[str, str] = Field(...)


@pytest.mark.parametrize(
    "entry, variables",
    [({}, {"LEVEL": "2"}), ({"variables": {"A": "b"}}, {"A": "b"})],
    ids=["left-out", "given"],
)
def test_a_mapping_and_a_base_field_take_the_default_a_function_builds(
    client, entry, variables
):
    form = _load_with_class(_filled, BuildsItsDefaults, {"type": "mine", **entry})

    value = form.get_value()

    assert value["critical_services"] == [IUT]
    assert value["variables"] == variables
    # Required, so there is no default to show.
    assert value["labels"] == {}


@pytest.mark.parametrize("variables", [{"A": "b"}, {}], ids=["full", "empty"])
def test_a_mapping_an_opened_entry_gives_is_kept(client, variables):
    entry = {"type": "mine", "variables": variables, "labels": {"c": "d"}}
    form = _load_with_class(_opened, BuildsItsDefaults, entry)

    value = form.get_value()

    assert value["variables"] == variables
    assert value["labels"] == {"c": "d"}


# ── A gdb entry saved from its form ──────────────────────────────────


#: The variables gdb's config class builds for an entry that gives none.
GDB_VARIABLES = {
    "MALLOC_CHECK_": "2",
    "LIBC_FATAL_STDERR_": "1",
    "SEGFAULT_SIGNALS": "all",
}


def _saved_and_loaded(form, tmp_path):
    """Return the entry a file loads after the entry's dialog saved it."""
    entry = ExecutionEnvironmentConfig(**form.get_value())
    tests = [_test(entry.model_dump(mode="json"))]
    return _loaded_from_a_file(tmp_path, tests)


def test_a_new_gdb_entry_loads_with_gdbs_own_defaults(client, tmp_path):
    form = PydanticForm(ExecutionEnvironmentConfig)
    _pick_type(client, "gdb")

    loaded = _saved_and_loaded(form, tmp_path)

    assert loaded.type == "gdb"
    assert loaded.debug_env_vars == GDB_VARIABLES
    assert loaded.optimization_level is None


@pytest.mark.parametrize(
    "given, variables",
    [
        ({}, GDB_VARIABLES),
        # The editor keeps the kind of each value.
        (
            {"debug_env_vars": {"DEPTH": 3, "ON": True}},
            {"DEPTH": 3, "ON": True},
        ),
        ({"debug_env_vars": {}}, {}),
    ],
    ids=["left-out", "given", "empty"],
)
def test_an_opened_gdb_entry_loads_with_its_variables(
    client, tmp_path, given, variables
):
    form = _opened_from_the_list({"type": "gdb", **given})

    loaded = _saved_and_loaded(form, tmp_path)

    assert loaded.type == "gdb"
    assert loaded.debug_env_vars == variables
    assert loaded.optimization_level is None


def _shown(within, kind, **props):
    """Return the elements of a kind with the given properties, in order."""
    return [
        element
        for element in within.descendants()
        if isinstance(element, kind)
        and all(element.props.get(key) == value for key, value in props.items())
    ]


def _click(button):
    """Click a button as a user would."""
    for listener in list(button._event_listeners.values()):
        if listener.type == "click":
            listener.handler({})


def _variable_row(client, name):
    """Return the row of the key-value editor whose key is the given name."""
    [key] = [
        key for key in _shown(client.layout, ui.input, label="Key") if key.value == name
    ]
    return key.parent_slot.parent


def test_a_gdb_entry_loads_with_the_variables_edited_in_its_form(client, tmp_path):
    form = _opened_from_the_list(
        {"type": "gdb", "debug_env_vars": {"DEPTH": "3", "OLD": "1", "MODE": "fast"}}
    )

    # One value changed, one row removed, one row added.
    [value] = _shown(_variable_row(client, "DEPTH"), ui.input, label="Value")
    value.value = "4"
    [remove] = _shown(_variable_row(client, "OLD"), ui.button, icon="close")
    _click(remove)
    [add] = _shown(client.layout, ui.button, label="Add row")
    _click(add)
    added = _variable_row(client, "")
    [value] = _shown(added, ui.input, label="Value")
    value.value = "on"
    [key] = _shown(added, ui.input, label="Key")
    key.value = "NEW"

    loaded = _saved_and_loaded(form, tmp_path)

    assert loaded.debug_env_vars == {"DEPTH": "4", "MODE": "fast", "NEW": "on"}


# ── The lists of service names ───────────────────────────────────────


@pytest.mark.parametrize("load", LOADS, ids=LOAD_IDS)
@pytest.mark.parametrize("field", ["services", "critical_services"])
def test_a_service_name_is_saved_without_its_surrounding_spaces(client, load, field):
    # Each line of the box is one name; a blank line is none.
    entry = {"type": "memcheck", field: [f"{IUT} ", "  ", f"\t{TESTER}"]}

    value = load(ExecutionEnvironmentConfig, entry).get_value()

    assert value[field] == [IUT, TESTER]


def test_a_line_of_another_list_keeps_its_surrounding_spaces(client):
    entry = {"type": "gdb", "init_commands": ["  silent ", "set pagination off"]}

    value = _opened(ExecutionEnvironmentConfig, entry).get_value()

    assert value["init_commands"] == ["  silent ", "set pagination off"]


def test_only_iterations_wraps_testers_without_a_services_list():
    # The overview and the load check decide by the type name iterations;
    # the environments decide by this class attribute.
    names = _plugin_names()
    assert {"iterations", "memcheck", "strace", "gdb"} <= set(names)

    wraps_testers = {
        name: get_plugin_by_name(name, "execution_environment")[
            0
        ].wraps_testers_by_default
        for name in names
    }

    assert wraps_testers == {name: name == "iterations" for name in names}


# ── The topology overview ────────────────────────────────────────────


def _test(entry, tester_type="TESTERS"):
    """Return one test, as a config file writes it, with one environment."""
    return {
        "name": "test1",
        "network_environment": {"type": "docker_compose"},
        "execution_environment": [entry],
        "services": {
            IUT: {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
            },
            TESTER: {
                # Written as the shipped configs write it, unless a test
                # passes another spelling.
                "implementation": {"name": "panther_ivy", "type": tester_type},
                "protocol": {
                    "name": "quic",
                    "version": "rfc9000",
                    "role": "client",
                    "target": IUT,
                },
            },
        },
    }


def _overview_services(entry, tester_type="TESTERS"):
    """Return the services the overview shows the entry's environment on."""
    plugins = SimpleNamespace(
        list_plugins=lambda: ["a plugin"], get_plugin_detail=lambda name: None
    )
    graph = TopologyService(plugin_service=plugins).parse_config_to_graph(
        {"tests": [_test(entry, tester_type)]}
    )
    return sorted(
        node["id"]
        for node in graph["aggregated"]["nodes"]
        if entry["type"] in node["execution_envs"]
    )


#: The three shapes of a selection: a list, the IUT default and iterations.
SELECTIONS = [
    ({"type": "memcheck", "services": [TESTER]}, [TESTER]),
    ({"type": "memcheck"}, [IUT]),
    ({"type": "iterations", "iterations": 2}, sorted([IUT, TESTER])),
]
SELECTION_IDS = ["list", "iut-default", "iterations"]


@pytest.mark.parametrize("entry, wrapped", SELECTIONS, ids=SELECTION_IDS)
def test_the_overview_shows_an_environment_only_on_the_services_it_wraps(
    entry, wrapped
):
    assert _overview_services(entry) == wrapped


ENVIRONMENTS = {
    "memcheck": (MemcheckEnvironment, MemcheckConfig),
    "iterations": (IterationsEnvironment, iterations_schema.IterationsConfig),
}


def _wrapped_by_the_environment(entry, tmp_path, tester_type="TESTERS"):
    """Return the services the entry's environment wraps once set up.

    The test is loaded as ``panther run`` loads it, and the environment is
    built from the loaded entry as the plugin factory builds it. A service is
    wrapped when a pre-run command writes its wrapper file.
    """
    test = ExperimentBuilder().build({"tests": [_test(entry, tester_type)]}).tests[0]
    [loaded] = test.execution_environment
    environment_class, config_class = ENVIRONMENTS[entry["type"]]
    env = environment_class(
        config_class(**loaded.model_dump()),
        str(tmp_path),
        "execution_environment",
        entry["type"],
        EventManager(),
    )
    services = [
        SimpleNamespace(
            service_name=name,
            role=None,
            run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
            environments={},
            service_config_to_test=test.services[name],
        )
        for name in (IUT, TESTER)
    ]
    env.setup_environment(
        services_managers=services,
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp="ts1",
        plugin_manager=MagicMock(),
    )
    return sorted(
        service.service_name
        for service in services
        if any(
            f"cat > /app/logs/{service.service_name}_exec_env_wrappers.txt" in command
            for command in service.run_cmd["pre_run_cmds"]
        )
    )


@pytest.mark.parametrize(
    "env_type, flag",
    [
        ("gdb", "debug_compatible"),
        ("gperf_cpu", "gperf_compatible"),
        ("gperf_heap", "gperf_compatible"),
    ],
)
@pytest.mark.parametrize("services", [None, [IUT, TESTER]], ids=["no-list", "list"])
def test_the_overview_leaves_out_a_service_whose_flag_turns_the_type_off(
    env_type, flag, services
):
    entry = {"type": env_type}
    if services is not None:
        entry["services"] = services
    config = _test(entry)
    config["services"][IUT]["implementation"][flag] = False
    plugins = SimpleNamespace(
        list_plugins=lambda: ["a plugin"], get_plugin_detail=lambda name: None
    )
    graph = TopologyService(plugin_service=plugins).parse_config_to_graph(
        {"tests": [config]}
    )
    shown = sorted(
        node["id"]
        for node in graph["aggregated"]["nodes"]
        if env_type in node["execution_envs"]
    )
    # Loading reads the same flags: listed after an iterations entry that runs
    # three times and wraps one service, the entry loads only if it wraps it.
    loads_after_iterations_on = []
    for name in sorted([IUT, TESTER]):
        looped = copy.deepcopy(config)
        looped["execution_environment"] = [
            {"type": "iterations", "iterations": 3, "services": [name]},
            entry,
        ]
        try:
            TestConfig(**looped)
        except ValidationError:
            continue
        loads_after_iterations_on.append(name)

    assert IUT not in shown
    assert shown == loads_after_iterations_on


@pytest.mark.parametrize("entry, wrapped", SELECTIONS, ids=SELECTION_IDS)
def test_the_overview_matches_what_the_environment_wraps(entry, wrapped, tmp_path):
    by_the_environment = _wrapped_by_the_environment(entry, tmp_path)

    assert by_the_environment == wrapped
    assert _overview_services(entry) == by_the_environment


@pytest.mark.parametrize(
    "tester_type", ["testers", "TESTERS", "Testers", "TesTers"], ids=str
)
def test_the_overview_reads_a_tester_type_in_any_case(tester_type, tmp_path):
    # Loading lowercases the type, so every spelling loads as a tester.
    entry = {"type": "memcheck"}
    by_the_environment = _wrapped_by_the_environment(entry, tmp_path, tester_type)

    assert by_the_environment == [IUT]
    assert _overview_services(entry, tester_type) == by_the_environment
