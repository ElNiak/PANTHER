"""The Config Builder keeps and names a loaded value that no widget can show.

A list entry the page cannot build stays at its place, with the reason, and is
saved as loaded. A list given as null opens with no entry and is saved as null,
which is not an empty list. A switch, a number, a list of text and a section
keep a value they cannot show, and a line on the page names it, until the user
changes that field. Binary data in a service does not stop the page.
"""

import copy
import logging
import math
from typing import Any, Dict, List
from unittest.mock import MagicMock

import pytest
import yaml
from nicegui import ui
from pydantic import BaseModel, Field

from panther.config.core.manager import ConfigurationManager
from panther.config.core.models.environment import ExecutionEnvironmentConfig
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import ObserversConfig
from panther.config.core.models.service import ServiceConfig
from panther.webapp.components.forms import dict_list_widgets
from panther.webapp.components.forms.dict_list_widgets import dump_as_loaded
from panther.webapp.components.forms.plugin_forms import (
    get_plugin_form_info,
    list_available_plugins,
)
from panther.webapp.components.forms.pydantic_form import FormConfig, PydanticForm
from panther.webapp.components.forms.test_list_editor import TestListEditor

ENVIRONMENTS = "execution_environment"
MULTIPLIER = "deploy_timeout_debug_multiplier"
#: No text in any encoding YAML would guess, so YAML writes it as binary.
BINARY = b"\xff\xfe\x00"
SERVER = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
}
REFUSED = {
    "number": {"type": "strace", "failure_threshold_count": 0},
    "no-type": {"failure_threshold_count": 2},
    "number-type": {"type": 5},
    "text": "strace",
    "null": None,
    "list": ["strace"],
}


@pytest.fixture
def client(render_client):
    with render_client("/a-value-no-widget-shows") as rendered:
        yield rendered


def _test(**given):
    """Return a named test as a config file writes it."""
    return copy.deepcopy(
        {
            "name": "handshake",
            "network_environment": {"type": "docker_compose"},
            "services": {"server": SERVER},
            **given,
        }
    )


def _loaded(**given):
    """Return the Test editor with one test loaded into it."""
    editor = TestListEditor()
    editor.set_value([_test(**given)])
    return editor


def _saved(editor, name, test=0):
    """Return a field of a test as the YAML text the page writes gives it back."""
    return yaml.safe_load(yaml.dump(editor.get_value()))[test][name]


def _environments(editor, test=0):
    """Return the editor of a test's execution environments."""
    return editor._forms[test]._field_bindings[ENVIRONMENTS].widget


def _notes(client):
    """Return the lines on the page about a value it cannot show."""
    return [
        element.text
        for element in client.elements.values()
        if isinstance(element, ui.label)
        and element.visible
        and "text-orange-9" in element.classes
    ]


def _row_notes(editor):
    """Return the lines in the rows of a test's execution environments."""
    return [
        element.text
        for element in _environments(editor)._container.descendants()
        if isinstance(element, ui.label) and "text-orange-9" in element.classes
    ]


def _elements(client, kind, **props):
    return [
        element
        for element in client.elements.values()
        if isinstance(element, kind)
        and all(element.props.get(key) == value for key, value in props.items())
    ]


def _widget(client, name):
    """Return the widget of a switch or number field, whichever draws it."""
    label = name.replace("_", " ").title()
    [found] = [
        element
        for element in client.elements.values()
        if (isinstance(element, ui.switch) and element.text == label)
        or (isinstance(element, ui.number) and element.props.get("label") == label)
    ]
    return found


def _text_area(client, label):
    """Return the text area below a label."""
    [label] = [each for each in _elements(client, ui.label) if each.text == label]
    [found] = [
        element
        for element in label.parent_slot.parent.descendants()
        if isinstance(element, ui.textarea)
    ]
    return found


# ── A list of entries ────────────────────────────────────────────────


@pytest.mark.parametrize("given", [None, []], ids=["null", "empty"])
def test_a_null_list_and_an_empty_one_are_saved_as_they_were(client, given):
    editor = _loaded(**{ENVIRONMENTS: given})

    assert _environments(editor)._entries == []
    assert _saved(editor, ENVIRONMENTS) == given
    assert _notes(client) == []


@pytest.mark.parametrize("given", ["strace", {"type": "strace"}, 5], ids=repr)
def test_a_value_that_is_no_list_is_saved_as_loaded_and_named(client, given):
    editor = _loaded(**{ENVIRONMENTS: given})

    assert _saved(editor, ENVIRONMENTS) == given
    [note] = _notes(client)
    assert "The loaded value is no list." in note
    assert note.endswith(repr(given))


@pytest.mark.parametrize("given", [None, "strace"], ids=repr)
def test_an_added_entry_takes_the_place_of_a_value_that_was_no_list(client, given):
    editor = _loaded(**{ENVIRONMENTS: given})
    widget = _environments(editor)

    widget._entries.append(ExecutionEnvironmentConfig(type="gdb"))
    widget._refresh()
    added = _saved(editor, ENVIRONMENTS)
    widget._remove_entry(0)

    assert [entry["type"] for entry in added] == ["gdb"]
    assert _saved(editor, ENVIRONMENTS) == []
    assert _notes(client) == []


@pytest.mark.parametrize("entry", REFUSED.values(), ids=REFUSED)
def test_an_entry_the_page_cannot_build_is_saved_as_loaded_and_named(client, entry):
    editor = _loaded(**{ENVIRONMENTS: [{"type": "gdb"}, entry, {"type": "strace"}]})

    first, kept, last = _saved(editor, ENVIRONMENTS)
    [note] = _notes(client)

    assert (first["type"], last["type"]) == ("gdb", "strace")
    assert kept == entry
    assert note.startswith("This page cannot build this entry, so it is saved as ")


def test_the_reason_names_the_field_the_model_refuses(client):
    _loaded(**{ENVIRONMENTS: [REFUSED["number"]]})

    [note] = _notes(client)

    assert "failure_threshold_count: " in note
    assert "greater than or equal to 1" in note


@pytest.mark.parametrize(
    ("entry", "named"),
    [
        (REFUSED["number"], "strace"),
        (REFUSED["no-type"], "{'failure_threshold_count': 2}"),
        (REFUSED["number-type"], "{'type': 5}"),
        ("strace", "'strace'"),
        (None, "null"),
    ],
    ids=["type", "no-type", "number-type", "text", "null"],
)
def test_the_row_of_a_kept_entry_says_which_one_it_is(client, entry, named):
    editor = _loaded(**{ENVIRONMENTS: [entry]})

    texts = [
        element.text
        for element in _environments(editor)._container.descendants()
        if isinstance(element, ui.label)
    ]

    assert texts[:2] == ["[0]", named]


def test_the_row_of_a_long_entry_shows_a_short_form(client):
    editor = _loaded(**{ENVIRONMENTS: [["x" * 500] * 50]})

    texts = [
        element.text
        for element in _environments(editor)._container.descendants()
        if isinstance(element, ui.label)
    ]

    assert texts[1].startswith("['xxx")
    assert len(texts[1]) < 300


def test_a_run_refuses_a_kept_entry_as_it_refuses_the_file(client, tmp_path):
    test = _test(**{ENVIRONMENTS: [REFUSED["number"]]})
    editor = TestListEditor()
    editor.set_value([test])

    messages = []
    for tests in ([test], editor.get_value()):
        path = tmp_path / "config.yaml"
        path.write_text(yaml.dump({"tests": tests}))
        with pytest.raises(ValueError, match="failure_threshold_count") as refused:
            ConfigurationManager().load_full_config(str(path))
        messages.append(str(refused.value))

    assert messages[0] == messages[1]


def test_only_an_entry_the_page_can_build_has_an_edit_button(client):
    editor = _loaded(**{ENVIRONMENTS: [REFUSED["number"], {"type": "gdb"}]})
    widget = _environments(editor)
    before = len(_elements(client, ui.dialog))

    edits = [
        element
        for element in widget._container.descendants()
        if isinstance(element, ui.button) and element.props.get("icon") == "edit"
    ]
    widget._open_edit_dialog(0)

    assert len(edits) == 1
    assert len(_elements(client, ui.dialog)) == before


@pytest.mark.parametrize("removed", [0, 1, 2])
def test_removing_an_entry_leaves_each_other_as_it_was(client, removed):
    entries = [REFUSED["number"], {"type": "gdb"}, REFUSED["no-type"]]
    editor = _loaded(**{ENVIRONMENTS: entries})
    loaded = _saved(editor, ENVIRONMENTS)

    _environments(editor)._remove_entry(removed)

    assert _saved(editor, ENVIRONMENTS) == loaded[:removed] + loaded[removed + 1 :]
    assert len(_notes(client)) == (2 if removed == 1 else 1)


@pytest.mark.parametrize("button", ["Add Test", "Duplicate"])
def test_a_rebuilt_page_keeps_what_it_cannot_show(client, button):
    given = {
        ENVIRONMENTS: [REFUSED["number"]],
        "collect_artifacts": "maybe",
        "timeout": "many",
        "steps": "wait 5",
    }
    editor = _loaded(**given)

    if button == "Duplicate":
        editor._duplicate_test(0)
    else:
        editor._add_test()

    tests = range(2 if button == "Duplicate" else 1)
    for test in tests:
        assert {name: _saved(editor, name, test) for name in given} == given
    assert len(_notes(client)) == len(given) * len(tests)


def test_a_null_list_stays_null_when_the_page_is_rebuilt(client):
    editor = _loaded(**{ENVIRONMENTS: None})

    editor._add_test()

    assert _saved(editor, ENVIRONMENTS) is None
    assert _saved(editor, ENVIRONMENTS, test=1) == []


def test_a_kept_entry_is_given_back_as_a_copy(client):
    editor = _loaded(**{ENVIRONMENTS: [{**REFUSED["number"], "own": {"a": [1]}}]})
    # Asked directly, since the form around it copies what it gives back too.
    entries = _environments(editor)

    entries.get_value()[0]["own"]["a"].append(2)

    assert entries.get_value()[0]["own"] == {"a": [1]}


@pytest.mark.parametrize("given", [5, ["strace"], BINARY], ids=repr)
def test_a_kept_entry_whose_type_is_no_text_leaves_the_test_a_name(client, given):
    # The page names a test that has no name from the values it saves.
    editor = _loaded(name=None, **{ENVIRONMENTS: [{"type": given}]})
    [saved] = editor.get_value()

    name = TestConfig.generate_default_name(saved)

    assert saved[ENVIRONMENTS] == [{"type": given}]
    assert name == "QUIC Server Communication Test"


def test_a_second_load_replaces_what_the_first_kept(client):
    editor = _loaded(**{ENVIRONMENTS: [REFUSED["number"]]})
    form = editor._forms[0]

    form.set_value(_test(**{ENVIRONMENTS: [{"type": "gdb"}]}))

    assert [entry["type"] for entry in _saved(editor, ENVIRONMENTS)] == ["gdb"]
    assert _notes(client) == []


def test_a_kept_entry_is_logged_as_kept(client, monkeypatch):
    texts = []
    logger = MagicMock()
    logger.warning = lambda text, *args, **_: texts.append(text % args)
    monkeypatch.setattr(dict_list_widgets, "logger", logger)

    _loaded(**{ENVIRONMENTS: ["strace"]})

    assert texts == [
        "Failed to parse execution_environment list item; it is kept as loaded"
    ]


# ── A switch, a number and a list of text ────────────────────────────

#: A test's own switch, its optional number and one that is not optional, each
#: with values its widget cannot show.
UNSHOWN = [
    ("collect_artifacts", "maybe"),
    ("collect_artifacts", 2),
    ("collect_artifacts", None),
    ("collect_artifacts", [True]),
    ("timeout", "inf"),
    ("timeout", "many"),
    ("timeout", True),
    ("timeout", [1]),
    ("timeout", {"a": 1}),
    ("iterations", "inf"),
    ("iterations", "many"),
    ("iterations", None),
    ("iterations", False),
]


def _opened_with(name, value):
    return PydanticForm(
        TestConfig, instance=_test(**{name: value}), config=FormConfig()
    )


def _set_to(name, value):
    form = PydanticForm(TestConfig)
    form.set_value(_test(**{name: value}))
    return form


BOTH_LOADS = pytest.mark.parametrize(
    "load", [_opened_with, _set_to], ids=["opened", "set"]
)


@BOTH_LOADS
@pytest.mark.parametrize(
    ("name", "value"), UNSHOWN, ids=[f"{k}-{v!r}" for k, v in UNSHOWN]
)
def test_a_value_the_widget_cannot_show_is_named_and_kept(client, load, name, value):
    form = load(name, value)

    [note] = _notes(client)
    kept = form.get_value()[name]
    assert _widget(client, name).value is None
    assert kept == value and type(kept) is type(value)
    assert note.startswith(f"{'null' if value is None else repr(value)} is refused: ")


@BOTH_LOADS
@pytest.mark.parametrize(
    ("name", "value", "read"),
    [
        ("collect_artifacts", "false", False),
        ("collect_artifacts", "on", True),
        ("collect_artifacts", 0, False),
        ("timeout", "30", 30),
        ("timeout", None, None),
        ("iterations", "3", 3),
    ],
    ids=str,
)
def test_a_value_the_model_reads_is_shown_as_it_reads_it(
    client, load, name, value, read
):
    form = load(name, value)

    kept = form.get_value()[name]
    assert _widget(client, name).value == read
    assert kept == value and type(kept) is type(value)
    assert _notes(client) == []


@pytest.mark.parametrize("picked", [True, False])
def test_a_picked_side_of_the_switch_replaces_the_kept_value(client, picked):
    form = _set_to("collect_artifacts", "maybe")
    switch = _widget(client, "collect_artifacts")

    switch.set_value(picked)
    first = form.get_value()["collect_artifacts"]
    switch.set_value(not picked)

    assert first is picked
    assert form.get_value()["collect_artifacts"] is (not picked)
    assert _notes(client) == []


@pytest.mark.parametrize("name", ["timeout", "iterations"])
def test_a_typed_number_replaces_the_kept_value(client, name):
    form = _set_to(name, "many")
    number = _widget(client, name)

    number.set_value(5)
    typed = form.get_field_value(name)
    number.set_value(None)

    assert typed == 5
    assert form.get_field_value(name) is None
    assert _notes(client) == []


@pytest.mark.parametrize(
    ("name", "value"),
    [("collect_artifacts", False), ("timeout", 7), ("iterations", 7)],
)
def test_a_second_value_replaces_the_kept_one(client, name, value):
    form = _set_to(name, "many")

    form.set_value({name: value})

    assert form.get_value()[name] == value
    assert _notes(client) == []


def test_an_infinity_written_as_text_loads_and_is_kept(client, tmp_path):
    # A run reads the text as an infinity for a number with a fraction.
    given = {"type": "docker_compose", MULTIPLIER: "inf"}

    saved = _loaded(network_environment=given).get_value()

    path = tmp_path / "config.yaml"
    path.write_text(yaml.dump({"tests": saved}))
    _, experiment = ConfigurationManager().load_full_config(str(path))
    network = experiment.tests[0].network_environment.model_dump()
    assert network[MULTIPLIER] == math.inf
    assert _notes(client) == ["'inf', as loaded"]


@pytest.mark.parametrize("given", [None, "true", ["true", None, 3]], ids=repr)
def test_commands_that_are_no_list_of_text_are_kept_until_the_user_types(client, given):
    editor = _loaded(steps={"pre_commands": given, "wait": 5})
    before, notes = _saved(editor, "steps"), _notes(client)

    _text_area(client, "Pre Commands").set_value("echo a")
    typed = _saved(editor, "steps")

    assert (before["pre_commands"], before["wait"]) == (given, 5)
    assert len(notes) == 1
    assert typed["pre_commands"] == ["echo a"]
    assert _notes(client) == []


@pytest.mark.parametrize("beside", [{}, {"enabled": None}, {"enabled": "maybe"}])
def test_a_kept_value_leaves_a_list_of_numbers_beside_it_as_it_was(client, beside):
    form = PydanticForm(ObserversConfig)
    form.set_value({"metrics": {"percentiles": [50, 95.5], **beside}})

    saved = form.get_value()["metrics"]

    # As text, which tells 50 from 50.0 and '50'.
    assert repr(saved["percentiles"]) == "[50, 95.5]"
    assert saved["enabled"] == beside.get("enabled", saved["enabled"])
    assert len(_notes(client)) == len(beside)
    assert _text_area(client, "Percentiles").value == "50\n95.5"


class _WithoutDefaults(BaseModel):
    """Fields a form opens without any value to show."""

    switch: bool
    number: int = Field(ge=4)
    names: List[str]


def test_a_field_that_is_not_given_opens_as_before(client):
    form = PydanticForm(_WithoutDefaults)

    assert form.get_value() == {"switch": False, "number": 4, "names": []}
    assert _notes(client) == []


# ── A value that only the plugin of an environment refuses ───────────


def _press(button):
    for listener in list(button._event_listeners.values()):
        if listener.type == "click":
            listener.handler({})


def _save_window(client):
    """Press Save in the window opened last."""
    _press(_elements(client, ui.button, label="Save")[-1])


#: One field of each kind whose widget keeps or shows a value its class refuses.
PLUGIN_VALUES = [
    ("iterations", "iterations", "many"),
    ("iterations", "iterations", None),
    ("helgrind", "verbosity", 7),
    ("strace", "timeout", "inf"),
    ("strace", "timeout", True),
    ("strace", "trace_children", "maybe"),
    ("strace", "excluded_syscalls", None),
    ("strace", "excluded_syscalls", "read"),
    ("strace", "excluded_syscalls", ["read", None]),
    ("helgrind", "history_level", "some"),
]


@pytest.mark.parametrize(
    ("env_type", "field", "value"),
    PLUGIN_VALUES,
    ids=[f"{field}-{value!r}" for _, field, value in PLUGIN_VALUES],
)
def test_a_value_the_plugin_refuses_is_named_and_kept_by_its_window(
    client, env_type, field, value
):
    editor = _loaded(**{ENVIRONMENTS: [{"type": env_type, field: value}]})
    [before] = _row_notes(editor)

    _environments(editor)._open_edit_dialog(0)
    in_window = [note for note in _notes(client) if note != before]
    _save_window(client)

    kept = _saved(editor, ENVIRONMENTS)[0][field]
    assert kept == value and type(kept) is type(value)
    # The reason names the field, and the item of a list.
    assert f"{field}: " in before or f"{field}.1: " in before
    assert [before] == _row_notes(editor)
    # A number out of its bounds and a text are shown as they are.
    if value not in (7, "some"):
        [note] = in_window
        named = "null" if value is None else repr(value)
        assert note.startswith(f"{named} is refused: ")


def test_a_redrawn_list_puts_no_entry_to_its_plugin_again(client, monkeypatch):
    # The class writes an error to the log for the number it refuses.
    errors = []
    logger = logging.getLogger("panther.config.core.components.field_coercion")
    monkeypatch.setattr(logger, "error", errors.append)
    entries = [{"type": "strace", "timeout": "many"}, {"type": "gdb"}]

    editor = _loaded(**{ENVIRONMENTS: entries})
    loaded = len(errors)
    _environments(editor)._remove_entry(1)

    assert loaded == 1
    assert len(errors) == loaded
    assert len(_row_notes(editor)) == 1


def test_a_value_changed_in_the_window_replaces_the_refused_one(client):
    editor = _loaded(**{ENVIRONMENTS: [{"type": "iterations", "iterations": "many"}]})
    _environments(editor)._open_edit_dialog(0)

    [number] = _elements(client, ui.number, label="Iterations")[-1:]
    number.set_value(4)
    _save_window(client)

    assert _saved(editor, ENVIRONMENTS)[0]["iterations"] == 4
    assert _row_notes(editor) == []


@pytest.mark.parametrize(
    ("env_type", "field"),
    [("gdb", "debug_env_vars"), ("strace", "strace_binary")],
    ids=["mapping", "text"],
)
def test_a_null_no_widget_keeps_is_named_in_the_row(client, env_type, field):
    editor = _loaded(**{ENVIRONMENTS: [{"type": env_type, field: None}]})
    [note] = _row_notes(editor)
    loaded = _saved(editor, ENVIRONMENTS)[0][field]

    _environments(editor)._open_edit_dialog(0)
    in_window = [each for each in _notes(client) if each != note]
    _save_window(client)

    default = get_plugin_form_info(env_type).config_model().model_dump()[field]
    assert default is not None and loaded is None
    assert f"{field}: " in note
    assert len(in_window) == 1 and in_window[0].startswith("null is refused: ")
    assert _saved(editor, ENVIRONMENTS)[0][field] is None
    assert _row_notes(editor) == [note]


def test_an_entry_its_plugin_accepts_has_no_line(client):
    types = [
        plugin["name"]
        for plugin in list_available_plugins(plugin_type="execution_environment")
    ]
    editor = _loaded(**{ENVIRONMENTS: [{"type": each} for each in types]})
    loaded = _notes(client)

    for index in range(len(types)):
        _environments(editor)._open_edit_dialog(index)
        _save_window(client)

    assert {"iterations", "strace", "gdb"} <= set(types)
    assert loaded == []
    assert _notes(client) == []


@pytest.mark.parametrize(
    ("env_type", "field"),
    [
        ("gdb", "execution_timeout"),
        ("gperf_cpu", "generate_pdf"),
        ("gperf_heap", "generate_pdf"),
        ("helgrind", "track_fds"),
        ("iterations", "iterations"),
        ("memcheck", "freelist_vol"),
        ("strace", "trace_children"),
    ],
)
def test_a_refused_value_changes_nothing_else_its_window_saves(client, env_type, field):
    # The plugin's form gives back what its widgets show when its class refuses it.
    entries = [{"type": env_type}, {"type": env_type, field: "many"}]
    editor = _loaded(**{ENVIRONMENTS: entries})
    for index in range(2):
        _environments(editor)._open_edit_dialog(index)
        _save_window(client)

    plain, refused = _saved(editor, ENVIRONMENTS)

    assert refused.pop(field) == "many"
    del plain[field]
    # As text, which tells 1 from True and 1.0.
    assert yaml.dump(refused) == yaml.dump(plain)


# ── A section ────────────────────────────────────────────────────────


@pytest.mark.parametrize("given", [None, "wait 5", [1]], ids=repr)
def test_steps_that_are_no_mapping_are_named_and_kept(client, given):
    editor = _loaded(steps=given)

    [note] = _notes(client)

    assert _saved(editor, "steps") == given
    assert _saved(editor, "steps") == given
    assert note.startswith(f"{'null' if given is None else repr(given)} is refused: ")


def test_the_line_about_a_section_stands_outside_it(client):
    # A section is closed when the page opens, and hides what is in it.
    _loaded(steps=None)

    [note] = [
        element
        for element in client.elements.values()
        if isinstance(element, ui.label) and "text-orange-9" in element.classes
    ]
    around = [
        element.props.get("label")
        for element in note.ancestors()
        if isinstance(element, ui.expansion)
    ]

    assert len(_elements(client, ui.expansion, label="Steps")) == 1
    assert "Steps" not in around


def test_a_changed_step_replaces_the_kept_steps(client):
    editor = _loaded(steps=None)
    wait = _widget(client, "wait")
    opened = wait.value
    editor.get_value()

    wait.set_value(7)
    changed = _saved(editor, "steps")
    notes = _notes(client)
    wait.set_value(opened)

    # The user's own steps by now, whatever the wait.
    assert changed["wait"] == 7
    assert notes == []
    assert _saved(editor, "steps")["wait"] == opened


def test_loaded_steps_replace_the_kept_ones(client):
    form = _set_to("steps", "wait 5")

    form.set_value({"steps": {"wait": 9}})

    assert form.get_value()["steps"]["wait"] == 9
    assert _notes(client) == []


def test_a_network_environment_given_as_text_is_named_and_kept(client):
    editor = _loaded(network_environment="docker_compose")

    [note] = _notes(client)

    assert _saved(editor, "network_environment") == "docker_compose"
    assert note.startswith("'docker_compose' is refused: ")


@pytest.mark.parametrize(
    "network",
    [None, "shadow_ns", {"type": None}, {"type": 5}, {"type": ""}],
    ids=repr,
)
def test_a_description_leaves_out_a_network_of_no_known_type(client, network):
    # The page describes a test that has no description from the values it saves.
    [saved] = _loaded(network_environment=network).get_value()

    description = TestConfig.generate_default_description(saved)

    assert description == "Verify communication between picoquic (server)."


# ── Binary data ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "service",
    [
        {**SERVER, "own": BINARY},
        {**SERVER, "own": {"deep": [BINARY, math.inf]}},
        {**SERVER, "implementation": {**SERVER["implementation"], "own": BINARY}},
        {
            **SERVER,
            "implementation": {
                **SERVER["implementation"],
                "version_config": {"own": BINARY, "text": "a"},
            },
        },
    ],
    ids=["service", "deep", "implementation", "declared"],
)
def test_binary_data_in_a_service_is_saved(client, service):
    editor = _loaded(services={"server": service})

    saved = _saved(editor, "services")["server"]

    for key, value in service.items():
        if key in SERVER:
            assert {name: saved[key][name] for name in value} == value
        else:
            assert saved[key] == value


@pytest.mark.parametrize("where", ["test", "steps", "environment"])
def test_binary_data_elsewhere_in_a_test_is_saved(client, where):
    given = {
        "test": {"own": BINARY},
        "steps": {"steps": {"wait": 5, "own": BINARY}},
        "environment": {ENVIRONMENTS: [{"type": "strace", "own": BINARY}]},
    }[where]
    editor = _loaded(**given)

    saved = {
        "test": lambda: _saved(editor, "own"),
        "steps": lambda: _saved(editor, "steps")["own"],
        "environment": lambda: _saved(editor, ENVIRONMENTS)[0]["own"],
    }[where]()

    assert saved == BINARY


def test_binary_data_changes_nothing_else_a_service_saves():
    plain = ServiceConfig(**copy.deepcopy(SERVER))
    binary = ServiceConfig(**copy.deepcopy(SERVER), own=BINARY)

    saved, expected = (
        yaml.safe_load(yaml.dump(dump_as_loaded(model))) for model in (binary, plain)
    )

    assert saved.pop("own") == BINARY
    assert saved == expected


@pytest.mark.parametrize(
    "given",
    [{"collect_artifacts": "maybe"}, {"steps": None}, {"name": None}],
    ids=["switch", "steps", "no-name"],
)
def test_binary_data_in_an_unlisted_service_of_a_refused_test_loads(client, given):
    # The page then writes the service as its editor holds it, defaults included.
    implementation = {"name": "not_installed", "type": "iut"}
    service = {**SERVER, "implementation": implementation, "own": BINARY}
    editor = _loaded(services={"server": service}, **given)

    saved = _saved(editor, "services")["server"]

    assert saved["own"] == BINARY
    assert saved["restart_policy"] == "no"


@pytest.mark.parametrize("beside", [{}, {"other": BINARY}], ids=["alone", "beside"])
def test_binary_data_that_is_text_too_stays_binary(client, beside):
    own = {"own": b"text", "deep": [b"text", {"key": b"text"}], **beside}
    implementation = {**SERVER["implementation"], "version_config": own}
    service = {**SERVER, "implementation": implementation}

    saved = _saved(_loaded(services={"server": service}), "services")

    assert saved["server"]["implementation"]["version_config"] == own


class _FreeForm(BaseModel):
    """A declared mapping of anything."""

    values: Dict[str, Any] = Field(default_factory=dict)


def test_binary_data_in_a_declared_mapping_leaves_text_that_loads():
    values = {"own": BINARY, "pair": ("a", 1), "limit": math.inf}

    saved = dump_as_loaded(_FreeForm(values=values))

    assert yaml.safe_load(yaml.dump(saved)) == {
        "values": {"own": BINARY, "pair": ["a", 1], "limit": math.inf}
    }
