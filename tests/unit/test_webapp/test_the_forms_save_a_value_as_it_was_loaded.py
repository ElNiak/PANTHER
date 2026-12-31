"""The Config Builder saves each value as the file gives it, until the user changes it.

A run reads ``level: debug`` as DEBUG: the dropdown shows DEBUG and the file keeps
debug. A value the model refuses stays in the file, a line on the page names it, and
a run gives the model's own reason; Validate does for the logging section. The
key-value editor keeps the kind of each value, shows no other value than the loaded
one, and says which row is not saved. A key no model declares stays. No value stops
the page's load.
"""

import copy
import datetime
import math
import sys
from dataclasses import replace
from typing import Any, Dict, List, Literal, Optional, Tuple
from unittest.mock import MagicMock

import pytest
import yaml
from nicegui import ui
from pydantic import BaseModel, Field, create_model, field_validator

from panther.config.core.manager import ConfigurationManager
from panther.config.core.models.environment import NetworkEnvironmentConfig
from panther.config.core.models.global_config import LoggingConfig
from panther.webapp.components.forms import plugin_forms
from panther.webapp.components.forms.dict_list_widgets import (
    KeyValueEditor,
    dump_as_loaded,
)
from panther.webapp.components.forms.plugin_forms import (
    get_plugin_form_info,
    list_available_plugins,
)
from panther.webapp.components.forms.pydantic_form import FormConfig, PydanticForm
from panther.webapp.components.forms.test_list_editor import TestListEditor
from panther.webapp.pages import config_builder
from panther.webapp.services.config_service import ConfigService

#: No text in any encoding YAML would guess, so YAML writes it as binary.
BINARY = b"\xff\xfe\x00"
DAY = datetime.date(2026, 1, 2)
TEXT = "Input should be a valid string"
MAPPING = "Input should be a valid dictionary"
SERVER = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
}
#: Each required choice: where it is, a value a run reads as a choice, that choice,
#: and a value a run refuses.
CHOICES = [
    ("logging.level", "debug", "DEBUG", "loud"),
    ("docker.network_mode", "HOST", "host", "lan"),
    ("metrics.export_format", "CSV", "csv", "xml"),
    ("observers.logger.importance_threshold", "HIGH", "high", "loud"),
    ("observers.storage.storage_format", "CSV", "csv", "xml"),
    ("observers.experiment.report_format", "JSON", "json", "html"),
]
ENVIRONMENTS = "tests.0.execution_environment"
#: Each mapping of text that the page itself draws.
MAPPINGS = {
    "build_args": ("docker.build_args", {}),
    "docker_compose": (
        "tests.0.network_environment.environment",
        {"tests.0.network_environment.type": "docker_compose"},
    ),
    "localhost": (
        "tests.0.network_environment.environment",
        {"tests.0.network_environment.type": "localhost_single_container"},
    ),
}
IN_EACH_MAPPING = pytest.mark.parametrize(
    ("where", "beside"), MAPPINGS.values(), ids=MAPPINGS
)


@pytest.fixture
def client(render_client):
    with render_client("/a-value-as-loaded") as rendered:
        yield rendered


@pytest.fixture
def page(client, monkeypatch):
    """Return a function that loads a config file and gives what the page makes of it.

    Without a config it gives what the page holds now. The page writes its forms
    into its YAML tab each second, which here is each call. With stops, the load is
    one that an error ends midway.
    """
    ticks, files = [], {}
    log = MagicMock()

    class _Service(ConfigService):
        """The page's service, with its files in memory."""

        def load_config(self, path):
            return yaml.safe_load(files[path])

    monkeypatch.setattr(config_builder, "ConfigService", _Service)
    monkeypatch.setattr(ui, "timer", lambda _, callback, **__: ticks.append(callback))
    monkeypatch.setattr(config_builder, "logger", log)
    config_builder.content()
    [sync] = ticks
    [text] = _elements(client.layout, ui.codemirror)

    def _save(config=None, stops=False):
        if config is not None:
            files["a.yaml"] = yaml.dump(config, sort_keys=False)
            _press(_elements(client.layout, ui.button, label="Load Config File")[0])
            path = _elements(client.layout, ui.input, label="Or enter file path")[-1]
            path.value = "a.yaml"
            _press(_elements(client.layout, ui.button, label="Load")[-1])
            # The page leaves the loaded text alone once.
            sync()
            assert ("created_at" in text.value) == stops
        sync()
        # It logs a refused load and a failed sync, and goes on.
        assert log.warning.mock_calls == log.error.mock_calls == []
        return yaml.safe_load(text.value)

    return _save


def _config(values, is_named=True):
    """Return a config of one test with each value at its dotted place.

    With is_named false the test gives neither a name nor a description, which
    are optional.
    """
    config = {
        "tests": [
            {
                "name": "handshake",
                "description": "One handshake.",
                "network_environment": {"type": "docker_compose"},
                "services": {"server": copy.deepcopy(SERVER)},
            }
        ]
    }
    for where, value in values.items():
        *path, last = [int(key) if key.isdigit() else key for key in where.split(".")]
        section = config
        for key in path:
            section = (
                section[key] if isinstance(key, int) else section.setdefault(key, {})
            )
        section[last] = copy.deepcopy(value)
    if not is_named:
        del config["tests"][0]["name"], config["tests"][0]["description"]
    return config


def _at(config, where):
    for key in where.split("."):
        config = config[int(key) if key.isdigit() else key]
    return config


def _run_reads(config, tmp_path):
    """Return what a run reads from a config, global and tests."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.dump(config))
    read_global, experiment = ConfigurationManager().load_full_config(str(path))
    return {
        **read_global.model_dump(mode="json"),
        "tests": [test.model_dump(mode="json") for test in experiment.tests],
    }


def _notes(client):
    """Return the lines on the page about a value it keeps."""
    return [
        element.text
        for element in client.elements.values()
        if isinstance(element, ui.label)
        and element.visible
        and "text-orange-9" in element.classes
    ]


def _elements(within, kind, **props):
    return [
        element
        for element in within.descendants()
        if isinstance(element, kind)
        and all(element.props.get(key) == value for key, value in props.items())
    ]


def _dropdown(client, label):
    """Return the one dropdown of a label."""
    [select] = [
        each
        for each in _elements(client.layout, ui.select)
        if each.props.get("label") == label
    ]
    return select


def _sections_around(element):
    return [each for each in element.ancestors() if isinstance(each, ui.expansion)]


def _press(button):
    for listener in list(button._event_listeners.values()):
        if listener.type == "click":
            listener.handler({})


def _open_window(client, section, index=0):
    """Press an entry's edit button, in the services or the environments."""
    edits = [
        button
        for button in _elements(client.layout, ui.button, icon="edit")
        if ("panther-entry-edit-button" in button.classes) == (section == "services")
    ]
    _press(edits[index])


def _save_window(client):
    """Press Save in the window opened last."""
    _press(_elements(client.layout, ui.button, label="Save")[-1])


def _is(kept, given):
    """Tell whether a value was kept, with its kind and those of what it holds."""
    if isinstance(given, dict) and isinstance(kept, dict):
        return [(type(key), key) for key in kept] == [
            (type(key), key) for key in given
        ] and all(_is(kept[key], item) for key, item in given.items())
    if isinstance(given, list) and isinstance(kept, list):
        return len(kept) == len(given) and all(map(_is, kept, given))
    return type(kept) is type(given) and kept == given


# ── A choice ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("where", "typed", "read"),
    [choice[:3] for choice in CHOICES],
    ids=[choice[0] for choice in CHOICES],
)
def test_a_choice_a_run_reads_is_shown_as_read_and_saved_as_typed(
    client, page, tmp_path, where, typed, read
):
    config = _config({where: typed})

    saved = page(config)

    label = where.split(".")[-1].replace("_", " ").title()
    assert _at(saved, where) == typed
    assert _dropdown(client, label).value == read
    assert _at(_run_reads(saved, tmp_path), where) == read
    assert _notes(client) == []


@pytest.mark.parametrize("given", ["refused", None], ids=["text", "null"])
@pytest.mark.parametrize(
    ("where", "refused"),
    [(choice[0], choice[3]) for choice in CHOICES],
    ids=[choice[0] for choice in CHOICES],
)
def test_a_choice_a_run_refuses_is_kept_and_named_with_the_runs_reason(
    client, page, tmp_path, where, refused, given
):
    value = refused if given else None

    saved = page(_config({where: value}))

    [note] = _notes(client)
    named, reason = note.split(" is refused: ", 1)
    with pytest.raises(ValueError) as refusal:
        _run_reads(saved, tmp_path)
    assert _at(saved, where) == value
    assert named == ("null" if value is None else repr(value))
    assert where in str(refusal.value) and reason in str(refusal.value)


def test_validate_gives_the_reason_the_page_names(client, page):
    # Of the global sections Validate checks this one alone.
    saved = page(_config({"logging.level": "loud"}))

    [note] = _notes(client)
    findings = ConfigService().validate_config_detailed(saved)
    # The field may be in a finding's path or have a finding of its own.
    refusal = [
        f"{each.path}: {each.message}"
        for each in findings
        if each.path.startswith("logging")
    ]
    assert any("logging.level" in line for line in refusal)
    assert any(note.split(" is refused: ", 1)[1] in line for line in refusal)


class _Choices(BaseModel):
    """A required choice given as a Literal."""

    speed: Literal["fast", "slow"] = "fast"


def test_a_picked_choice_replaces_the_typed_one(client):
    form = PydanticForm(LoggingConfig)
    form.set_value({"level": "debug"})
    [select] = [
        each
        for each in _elements(client.layout, ui.select)
        if each.props.get("label") == "Level"
    ]
    loaded = form.get_value()["level"]

    select.set_value("INFO")
    picked = form.get_value()["level"]
    select.set_value("DEBUG")

    assert (loaded, picked, form.get_value()["level"]) == ("debug", "INFO", "DEBUG")


def test_a_kept_choice_is_not_put_to_its_model_at_each_sync(client):
    asked = []

    class _Asked(_Choices):
        """A model that notes each value it is asked about, as a log line would."""

        @field_validator("speed", mode="before")
        @classmethod
        def _note(cls, value):
            asked.append(value)
            return value

    form = PydanticForm(_Asked)
    asked.clear()
    form.set_value({"speed": "medium"})
    at_load = list(asked)
    first = form.get_value()
    at_first_save = asked[len(at_load) :]
    asked.clear()

    later = [form.get_value() for _ in range(3)]
    [select] = _elements(client.layout, ui.select)
    select.value = "slow"

    assert at_load == at_first_save == ["medium"]
    assert later == [first] * 3 and first == {"speed": "medium"}
    assert asked == []
    assert form.get_value() == {"speed": "slow"}
    assert asked == ["slow"]


@pytest.mark.parametrize("value", ["medium", ["fast"], {"a": 1}, 5], ids=repr)
@pytest.mark.parametrize("load", ["opened", "set"])
def test_a_refused_literal_is_kept_until_another_is_picked(client, load, value):
    if load == "opened":
        form = PydanticForm(_Choices, instance={"speed": value})
    else:
        form = PydanticForm(_Choices)
        form.set_value({"speed": value})
    [select] = _elements(client.layout, ui.select)
    kept, notes = form.get_value()["speed"], _notes(client)

    select.set_value("slow")

    assert _is(kept, value)
    assert len(notes) == 1 and notes[0].startswith(f"{value!r} is refused: ")
    assert form.get_value() == {"speed": "slow"}
    assert _notes(client) == []


def test_a_refused_choice_picked_again_is_named_again(client):
    form = PydanticForm(_Choices)
    form.set_value({"speed": "medium"})
    [select] = _elements(client.layout, ui.select)
    refused, notes = select.value, _notes(client)

    select.value = "slow"
    picked = form.get_value(), _notes(client)
    select.value = refused

    assert len(notes) == 1
    assert picked == ({"speed": "slow"}, [])
    assert form.get_value() == {"speed": "medium"}
    assert _notes(client) == notes


def test_a_listed_choice_its_model_refuses_is_shown_and_named(client, page):
    # The enum has the format, and the section says that no exporter writes it.
    saved = page(_config({"metrics.export_format": "prometheus"}))

    [note] = _notes(client)
    assert saved["metrics"]["export_format"] == "prometheus"
    assert note.startswith("'prometheus' is refused: ")
    [select] = [
        each
        for each in _elements(client.layout, ui.select)
        if each.props.get("label") == "Export Format"
    ]
    assert select.value == "prometheus"


# ── A mapping of text ────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "text", [1], 5, BINARY], ids=repr)
@IN_EACH_MAPPING
def test_a_value_that_is_no_mapping_loads_and_is_kept_and_named(
    client, page, where, beside, value
):
    saved = page(_config({**beside, where: value}))

    assert _is(_at(saved, where), value)
    named = "null" if value is None else repr(value)
    assert _notes(client) == [f"{named} is refused: {MAPPING}"]


@pytest.mark.parametrize("value", [1, None, True, 1.5, [1], BINARY], ids=repr)
@IN_EACH_MAPPING
def test_a_value_in_a_mapping_keeps_its_kind_and_is_named(
    client, page, where, beside, value
):
    saved = page(_config({**beside, where: {"A": value, "B": "b"}}))

    assert _is(_at(saved, where), {"A": value, "B": "b"})
    [note] = _notes(client)
    named = "null" if value is None else repr(value)
    assert note.startswith(f"{named} is refused: {TEXT}")


@IN_EACH_MAPPING
def test_a_value_a_run_reads_as_text_is_saved_as_loaded(
    client, page, tmp_path, where, beside
):
    saved = page(_config({**beside, where: {"A": b"text"}}))

    assert _is(_at(saved, where), {"A": b"text"})
    assert _at(_run_reads(saved, tmp_path), where) == {"A": "text"}
    assert _notes(client) == ["b'text', as loaded"]


@pytest.mark.parametrize("given", [{"": "x"}, {"A": "a", "": ""}], ids=repr)
@IN_EACH_MAPPING
def test_an_entry_with_an_empty_name_is_kept_and_named(
    client, page, where, beside, given
):
    saved = page(_config({**beside, where: given}))

    assert _at(saved, where) == given
    assert _notes(client) == [f"{{'': {given['']!r}}}, as loaded"]


def test_a_name_that_is_no_text_is_kept_and_named(client, page):
    saved = page(_config({"docker.build_args": {1: "x", "1": "y"}}))

    assert _is(saved["docker"]["build_args"], {1: "x", "1": "y"})
    assert _notes(client) == [f"{{1: 'x'}} is refused: {TEXT}"]


@pytest.mark.parametrize("value", [1, None, True, b"text", ["a"]], ids=repr)
def test_gdbs_variables_keep_their_kind_through_the_window(client, page, value):
    given = {"DEPTH": value, "MODE": "fast"}
    saved = page(_config({ENVIRONMENTS: [{"type": "gdb", "debug_env_vars": given}]}))

    _open_window(client, "environments")
    named = "null" if value is None else repr(value)
    in_window = _notes(client)
    _save_window(client)

    for kept in (saved, page()):
        assert _is(_at(kept, ENVIRONMENTS)[0]["debug_env_vars"], given)
    # gdb's class takes any value, so none of them is refused.
    assert in_window == [f"{named}, as loaded"]


@pytest.mark.parametrize(
    ("env_type", "field", "value"),
    [
        ("gdb", "debug_env_vars", None),
        ("gdb", "debug_env_vars", "DEPTH=3"),
        ("strace", "strace_binary", None),
        ("strace", "strace_binary", 5),
    ],
    ids=str,
)
def test_a_refused_value_of_a_plugin_is_named_and_kept_by_its_window(
    client, page, env_type, field, value
):
    page(_config({ENVIRONMENTS: [{"type": env_type, field: value}]}))
    [before] = _notes(client)

    _open_window(client, "environments")
    [in_window] = [note for note in _notes(client) if note != before]
    _save_window(client)

    named = "null" if value is None else repr(value)
    assert _is(_at(page(), ENVIRONMENTS)[0][field], value)
    assert in_window.startswith(f"{named} is refused: ")
    assert _notes(client).count(before) == 1


class _Editor:
    """A key-value editor and what a user sees of its rows."""

    def __init__(self, client, given=None, **options):
        self.client = client
        self.editor = KeyValueEditor("variables", initial=given, **options)

    def inputs(self, label):
        return _elements(self.client.layout, ui.input, label=label)

    def shown(self):
        return [
            (key.value, value.value)
            for key, value in zip(self.inputs("Key"), self.inputs("Value"))
        ]

    def add(self, key="", value=""):
        _press(_elements(self.client.layout, ui.button, label="Add row")[0])
        self.inputs("Key")[-1].value = key
        self.inputs("Value")[-1].value = value

    def remove(self, index):
        _press(_elements(self.client.layout, ui.button, icon="close")[index])


def test_a_row_shows_a_value_that_is_no_text(client):
    given = {"A": 3, "B": True, "C": None, "D": [1], "E": 1.5, "F": "text"}

    rows = _Editor(client, given)

    assert rows.shown() == [
        ("A", "3"),
        ("B", "True"),
        ("C", ""),
        ("D", ""),
        ("E", "1.5"),
        ("F", "text"),
    ]
    assert _notes(client) == [
        "3, as loaded",
        "True, as loaded",
        "null, as loaded",
        "[1], as loaded",
        "1.5, as loaded",
    ]
    assert _is(rows.editor.get_value(), given)


def test_an_edited_value_is_text_also_when_the_old_one_is_typed_again(client):
    rows = _Editor(client, {"A": 3, "B": 3})
    [first, _] = rows.inputs("Value")

    first.value = "4"
    edited = rows.editor.get_value()
    first.value = "3"

    assert _is(edited, {"A": "4", "B": 3})
    assert _is(rows.editor.get_value(), {"A": "3", "B": 3})
    assert _notes(client) == ["3, as loaded"]


def test_a_renamed_entry_keeps_the_kind_of_its_value(client):
    rows = _Editor(client, {"A": 3})

    rows.inputs("Key")[0].value = "B"

    assert _is(rows.editor.get_value(), {"B": 3})


def test_a_row_without_a_name_says_it_is_not_saved(client):
    rows = _Editor(client, {"A": "a"})

    rows.add(value="b")
    nameless, notes = rows.editor.get_value(), _notes(client)
    rows.inputs("Key")[-1].value = "B"

    assert nameless == {"A": "a"}
    assert len(notes) == 1 and "no name" in notes[0] and "not saved" in notes[0]
    assert rows.editor.get_value() == {"A": "a", "B": "b"}
    assert _notes(client) == []


def test_two_rows_of_one_name_say_which_is_saved(client):
    rows = _Editor(client, {"A": 1, "B": "b"})

    rows.inputs("Key")[1].value = "A"
    saved, notes = rows.editor.get_value(), _notes(client)
    _press(_elements(client.layout, ui.button, icon="close")[1])

    # The last one, as before; the line stands in the row that loses.
    assert saved == {"A": "b"}
    assert len(notes) == 1 and "same name" in notes[0] and "not saved" in notes[0]
    [first, _] = [
        element
        for element in client.layout.descendants()
        if isinstance(element, ui.input)
    ]
    assert first.value == "A"
    assert _is(rows.editor.get_value(), {"A": 1})
    assert _notes(client) == ["1, as loaded"]


def test_typing_a_name_leaves_the_inputs_in_place(client):
    # A redrawn input would lose the cursor at each letter.
    rows = _Editor(client, {"A": 1, "B": "b"})
    inputs = [*rows.inputs("Key"), *rows.inputs("Value")]

    rows.inputs("Key")[1].value = "A"
    rows.inputs("Value")[0].value = "2"

    assert [*rows.inputs("Key"), *rows.inputs("Value")] == inputs


@pytest.mark.parametrize("given", [None, "text", [1]], ids=repr)
def test_an_added_row_takes_the_place_of_a_value_that_was_no_mapping(client, given):
    rows = _Editor(client)
    rows.editor.set_value(given)
    kept = rows.editor.get_value()

    rows.add("A", "a")
    added = rows.editor.get_value()
    rows.remove(0)

    assert _is(kept, given)
    assert added == {"A": "a"}
    assert rows.editor.get_value() == {}
    assert _notes(client) == []


@pytest.mark.parametrize("given", [None, {"A": [1]}], ids=repr)
def test_a_second_load_replaces_what_a_mapping_kept(client, given):
    rows = _Editor(client)
    rows.editor.set_value(given)

    rows.editor.set_value({"B": "b"})

    assert rows.editor.get_value() == {"B": "b"}
    assert _notes(client) == []


def test_a_kept_value_is_given_back_as_a_copy(client):
    rows = _Editor(client, {"A": [1]})

    rows.editor.get_value()["A"].append(2)

    assert rows.editor.get_value() == {"A": [1]}


@pytest.mark.parametrize("build_args", [None, {}, {"A": "1"}], ids=repr)
def test_a_services_window_leaves_its_build_args_as_they_were(client, build_args):
    docker = {"no_docker_cache": True, "build_args": build_args}
    editor = TestListEditor()
    editor.set_value(_config({"tests.0.services.server.docker": docker})["tests"])

    _open_window(client, "services")
    _save_window(client)

    saved = editor.get_value()[0]["services"]["server"]["docker"]
    assert _is(saved["build_args"], build_args)
    assert saved["no_docker_cache"] is True


# ── A key no model declares ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("where", "value"),
    [
        ("logging.statistics", {"enabled": True, "since": DAY}),
        ("logging.own", None),
        ("observers.metrics.export_format", "json"),
        ("observers.own", [1]),
        ("docker.user_mapping.own", BINARY),
        ("metadata.own", {"a": 1}),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_an_undeclared_key_of_a_section_is_kept(client, page, where, value):
    saved = page(_config({where: value}))

    assert _is(_at(saved, where), value)
    assert _is(_at(page(), where), value)


def test_the_undeclared_keys_of_an_earlier_load_leave_with_it(client, page):
    page(_config({"logging.statistics": {"enabled": True}}))

    saved = page(_config({"logging.level": "INFO"}))

    assert "statistics" not in saved["logging"]


UNDECLARED = {
    "logging.statistics": {"enabled": True},
    "docker.own": 1,
    "docker.user_mapping.own": 1,
    "paths.own": 1,
    "metrics.own": 1,
    "observers.own": 1,
    "observers.metrics.export_format": "json",
    "metadata.own": 7,
}


@pytest.mark.parametrize(
    ("first", "then"),
    [
        (UNDECLARED, {}),
        (
            {"observers.metrics.export_format": "json"},
            {"observers.logger.enabled": True},
        ),
        ({"docker.user_mapping.own": 1}, {"docker.network_mode": "host"}),
    ],
    ids=["no-section-in-common", "optional-section-left-out", "section-left-out"],
)
def test_the_next_file_gets_no_undeclared_key_of_the_last(page, first, then):
    following = _config(then, is_named=False)
    alone = page(following)
    earlier = page(_config(first))

    assert all(_at(earlier, where) == value for where, value in first.items())
    assert page(following) == alone


def test_a_load_that_stops_leaves_the_sections_it_did_not_reach_their_keys(
    page, monkeypatch
):
    page(_config({"metadata.own": 7}))
    stop = MagicMock(side_effect=RuntimeError("the load stops at the tests"))
    monkeypatch.setattr(TestListEditor, "set_value", stop)

    saved = page(_config({"logging.level": "ERROR"}), stops=True)

    stop.assert_called_once()
    assert saved["logging"]["level"] == "ERROR"
    assert saved["metadata"]["own"] == 7


def test_a_form_forgets_the_undeclared_keys_of_its_entry_when_asked(client):
    form = PydanticForm(NetworkEnvironmentConfig)
    form.set_value({"type": "docker_compose", "own": 1, "subnet": "10.0.0.0/8"})
    kept = form.get_value()

    form.forget_undeclared()

    assert kept.pop("own") == 1
    assert form.get_value() == kept


# ── A section, a text, a list and a type ─────────────────────────────


@pytest.mark.parametrize("value", ["x", [1], 5, True, BINARY], ids=repr)
@pytest.mark.parametrize(
    "where", ["observers.logger", "observers.command_audit", "logging.feature_levels"]
)
def test_an_optional_section_given_as_no_mapping_is_kept_and_named(
    client, page, where, value
):
    saved = page(_config({where: value}))

    [note] = _notes(client)
    assert _is(_at(saved, where), value)
    assert note.startswith(f"{value!r} is refused: ")


@pytest.mark.parametrize("load", ["opened", "set"])
def test_a_switched_section_replaces_the_kept_value(client, load):
    given = {"feature_levels": "x"}
    if load == "opened":
        form = PydanticForm(LoggingConfig, instance=given)
    else:
        form = PydanticForm(LoggingConfig)
        form.set_value(given)
    [switch] = [
        each
        for each in _elements(client.layout, ui.switch)
        if each.text == "Enable Feature Levels"
    ]
    kept, notes = form.get_value()["feature_levels"], len(_notes(client))

    switch.set_value(True)
    on = form.get_value()["feature_levels"]
    switch.set_value(False)

    assert (kept, notes) == ("x", 1)
    assert isinstance(on, dict)
    assert form.get_field_value("feature_levels") is None
    assert _notes(client) == []


def test_a_null_section_a_run_accepts_stays_null_without_a_word(client, page):
    saved = page(_config({"logging.feature_levels": None, "observers.logger": None}))

    assert saved["logging"]["feature_levels"] is None
    assert saved["observers"]["logger"] is None
    assert _notes(client) == []


@pytest.mark.parametrize(
    "where", ["paths.output_dir", "docker.buildx_builder", "logging.format"]
)
@pytest.mark.parametrize("value", [None, 5, ["a"], {"a": 1}, BINARY], ids=repr)
def test_a_text_given_as_no_text_is_kept_and_named(client, page, where, value):
    saved = page(_config({where: value}))

    [note] = _notes(client)
    assert _is(_at(saved, where), value)
    named = "null" if value is None else repr(value)
    assert note.startswith(f"{named} is refused: {TEXT}")


@pytest.mark.parametrize(
    ("where", "value"),
    [
        ("paths.output_dir", b"out"),
        ("observers.logger.max_file_size", 1048576),
    ],
    ids=["binary", "number"],
)
def test_a_value_a_text_field_reads_is_shown_and_saved_as_loaded(
    client, page, tmp_path, where, value
):
    config = _config({where: value})

    saved = page(config)

    read = _at(_run_reads(config, tmp_path), where)
    shown = [each.value for each in _elements(client.layout, ui.input)]
    assert _is(_at(saved, where), value)
    assert _at(_run_reads(saved, tmp_path), where) == read
    assert str(read) in shown
    assert _notes(client) == []


class _Text(BaseModel):
    """An optional text and a required one."""

    title: Optional[str] = None
    name: str = "untitled"


@pytest.mark.parametrize("name", ["title", "name"])
def test_a_typed_text_replaces_the_kept_value(client, name):
    form = PydanticForm(_Text)
    form.set_value({name: 5})
    [text] = _elements(client.layout, ui.input, label=name.title())
    kept, notes, shown = form.get_value()[name], len(_notes(client)), text.value

    text.value = "a"

    assert (kept, notes, shown) == (5, 1, "")
    assert form.get_value()[name] == "a"
    assert _notes(client) == []


def test_an_empty_optional_text_is_told_from_null(client):
    form = PydanticForm(_Text)

    form.set_value({"title": ""})
    empty, notes = form.get_value()["title"], _notes(client)
    form.set_value({"title": None})

    assert empty == ""
    assert notes == ["'', as loaded"]
    assert form.get_value()["title"] is None
    assert _notes(client) == []


@pytest.mark.parametrize(
    "value",
    [["a\nb"], ["a", "", "b"], ["a\n"], ["  "], [b"a"], [b"a", "b"]],
    ids=repr,
)
def test_a_list_of_text_is_saved_as_loaded(client, page, tmp_path, value):
    where = "tests.0.steps.pre_commands"
    config = _config({where: value})

    saved = page(config)

    assert _is(_at(saved, where), value)
    assert _at(_run_reads(saved, tmp_path), where) == _at(
        _run_reads(config, tmp_path), where
    )
    # The box cannot show where an item with a line break, or a blank one, ends.
    is_shown = all(isinstance(item, bytes) or item == "b" for item in value)
    assert _notes(client) == ([] if is_shown else [f"{value!r}, as loaded"])


def test_a_typed_line_replaces_the_loaded_list(client, page):
    page(_config({"tests.0.steps.pre_commands": ["a\nb"]}))
    [label] = [
        each
        for each in _elements(client.layout, ui.label)
        if each.text == "Pre Commands"
    ]
    [box] = _elements(label.parent_slot.parent, ui.textarea)
    shown = box.value

    box.value = "a\nb\nc"

    assert shown == "a\nb"
    assert page()["tests"][0]["steps"]["pre_commands"] == ["a", "b", "c"]
    assert _notes(client) == []


@pytest.mark.parametrize("value", [5, ["shadow_ns"], {"a": 1}, None, BINARY], ids=repr)
def test_a_type_that_is_no_text_is_kept_and_named(client, page, value):
    network = {"type": value, "subnet": "10.0.0.0/8"}

    saved = page(_config({"tests.0.network_environment": network}))

    [note] = _notes(client)
    kept = saved["tests"][0]["network_environment"]
    named = "null" if value is None else repr(value)
    assert _is({key: kept[key] for key in network}, network)
    assert note.startswith(f"{named} is refused: ")


def test_a_type_a_run_reads_from_binary_shows_its_plugin(client, page, tmp_path):
    network = {"type": b"docker_compose", "network_driver": "bridge"}

    saved = page(_config({"tests.0.network_environment": network}))

    kept = saved["tests"][0]["network_environment"]
    assert _is({key: kept[key] for key in network}, network)
    read = _run_reads(saved, tmp_path)["tests"][0]["network_environment"]
    assert read["type"] == "docker_compose"
    assert _notes(client) == []


@pytest.mark.parametrize(
    "where",
    [
        "tests.0.network_environment.type",
        "tests.0.network_environment",
        "tests.0.execution_environment",
        "tests.0.services",
        "tests.0.services.server",
        "tests.0.services.server.implementation",
        "tests.0.services.server.implementation.name",
        "tests.0.services.server.protocol",
        "tests.0.services.server.protocol.name",
        "tests.0.services.server.protocol.role",
    ],
)
@pytest.mark.parametrize("value", [5, None, b"docker_compose", [{"type": 5}]], ids=repr)
def test_an_edit_is_saved_whatever_a_test_without_a_name_holds(
    client, page, where, value
):
    page(_config({where: value}, is_named=False))

    _dropdown(client, "Level").value = "WARNING"

    assert page()["logging"]["level"] == "WARNING"


@pytest.mark.parametrize("value", [5, ["shadow_ns"], {"a": 1}, b"shadow_ns"], ids=repr)
def test_a_type_that_is_no_text_names_no_test(page, value):
    given = {"tests.0.network_environment.type": value}

    [test] = page(_config(given, is_named=False))["tests"]

    assert _is(test["network_environment"]["type"], value)
    assert test["name"] == "QUIC Server Communication Test"
    assert test["description"] == "Verify communication between picoquic (server)."


@pytest.mark.parametrize("value", [10, "10"], ids=repr)
def test_a_loaded_default_leaves_with_its_type(client, page, value):
    # 10 is what docker_compose sets, shadow_ns has 5.
    where = "tests.0.network_environment.monitoring_interval_seconds"
    saved = [_at(page(_config({where: value})), where)]

    for picked in ("shadow_ns", "docker_compose", "shadow_ns"):
        _dropdown(client, "Type").value = picked
        saved.append(_at(page(), where))

    assert _is(saved, [value, 5, value, 5])


def test_a_quoted_default_leaves_with_its_entry(client):
    form = PydanticForm(NetworkEnvironmentConfig)
    form.set_value({"type": "docker_compose", "monitoring_interval_seconds": "10"})

    form.set_value({"type": "shadow_ns"})

    assert form.get_value()["monitoring_interval_seconds"] == 5


#: Two defaults of a plugin of the user's own for fields that the base model has as
#: a list and as a whole number: the field, the plugin's type and default, what is
#: saved of it, and what another type has.
REDECLARED = pytest.mark.parametrize(
    ("field", "kind", "default", "saved", "without"),
    [
        ("critical_services", Tuple[str, ...], ("server",), ["server"], []),
        ("failure_threshold_count", str, "7", "7", 1),
    ],
    ids=["tuple", "quoted-number"],
)


def _redeclare(monkeypatch, field, kind, default):
    """Let shadow_ns declare a field of the base model with a default of its own."""
    info = get_plugin_form_info("shadow_ns")
    config_model = create_model(
        "Redeclares", __base__=info.config_model, **{field: (kind, default)}
    )
    stand_in = replace(info, config_model=config_model)
    monkeypatch.setattr(
        plugin_forms,
        "get_plugin_form_info",
        lambda name: stand_in if name == "shadow_ns" else get_plugin_form_info(name),
    )


@pytest.mark.parametrize("way", ["left-out", "given", "picked"])
@REDECLARED
def test_a_plugins_default_the_base_model_reads_otherwise_comes_and_leaves(
    client, page, monkeypatch, way, field, kind, default, saved, without
):
    _redeclare(monkeypatch, field, kind, default)
    where = f"tests.0.network_environment.{field}"
    of_type = "tests.0.network_environment.type"

    if way == "picked":
        page(_config({}))
        _dropdown(client, "Type").value = "shadow_ns"
    else:
        given = {where: saved} if way == "given" else {}
        page(_config({of_type: "shadow_ns", **given}))
    kept = [_at(page(), where)]
    for picked in ("docker_compose", "shadow_ns", "docker_compose"):
        _dropdown(client, "Type").value = picked
        kept.append(_at(page(), where))

    assert _is(kept, [saved, without, saved, without])


@REDECLARED
def test_a_form_opened_at_such_a_default_lets_it_leave_with_its_type(
    client, monkeypatch, field, kind, default, saved, without
):
    _redeclare(monkeypatch, field, kind, default)
    entry = {"type": "shadow_ns", field: default}
    form = PydanticForm(NetworkEnvironmentConfig, instance=entry)
    opened = form.get_value()

    _dropdown(client, "Type").value = "docker_compose"

    assert _is(opened[field], saved)
    assert _is(form.get_value()[field], without)


@pytest.mark.parametrize("load", ["opened", "set"])
def test_a_type_read_from_binary_brings_its_values_back(client, load):
    given = {
        "type": b"docker_compose",
        "deploy_timeout": 77,
        "monitoring_interval_seconds": 44,
        "own": 1,
    }
    if load == "opened":
        form = PydanticForm(NetworkEnvironmentConfig, instance=given)
    else:
        form = PydanticForm(NetworkEnvironmentConfig)
        form.set_value(given)
    saved = [form.get_value()]

    for picked in ("shadow_ns", "docker_compose"):
        _dropdown(client, "Type").value = picked
        saved.append(form.get_value())

    assert [each["type"] for each in saved] == [
        b"docker_compose",
        "shadow_ns",
        "docker_compose",
    ]
    for each in (saved[0], saved[2]):
        assert {key: each[key] for key in given if key != "type"} == {
            key: value for key, value in given.items() if key != "type"
        }
    assert "deploy_timeout" not in saved[1] and "own" not in saved[1]


@pytest.mark.parametrize("load", ["opened", "set"])
def test_a_picked_type_replaces_the_kept_one(client, load):
    given = {"type": 5}
    if load == "opened":
        form = PydanticForm(NetworkEnvironmentConfig, instance=given)
    else:
        form = PydanticForm(NetworkEnvironmentConfig)
        form.set_value(given)
    [select] = [
        each
        for each in _elements(client.layout, ui.select)
        if each.props.get("label") == "Type"
    ]
    kept, shown, notes = form.get_value()["type"], select.value, len(_notes(client))

    select.set_value("shadow_ns")

    assert (kept, shown, notes) == (5, None, 1)
    assert form.get_value()["type"] == "shadow_ns"
    assert _notes(client) == []


# ── A value the model reads as another one ───────────────────────────


@pytest.mark.parametrize(
    ("where", "typed", "read"),
    [
        ("tests.0.collect_artifacts", "false", False),
        ("tests.0.fast_fail_enabled", "false", False),
        ("tests.0.timeout", "30", 30),
        ("tests.0.steps.wait", "7", 7),
        ("logging.enable_colors", "no", False),
        ("logging.feature_levels.docker_operations", "debug", "DEBUG"),
        ("tests.0.services.server.timeout", "60", 60),
        ("tests.0.services.server.environment", {"A": b"a"}, {"A": "a"}),
        ("tests.0.execution_environment", [{"type": "gdb", "enabled": "on"}], None),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_a_value_is_saved_as_typed_when_a_run_reads_it_alike(
    client, page, tmp_path, where, typed, read
):
    config = _config({where: typed})

    saved = page(config)

    kept = _at(saved, where)
    if read is None:
        kept = [{key: kept[0][key] for key in typed[0]}]
    else:
        assert _at(_run_reads(saved, tmp_path), where) == read
    assert _is(kept, typed)
    assert _notes(client) == []


@pytest.mark.parametrize(
    "button", [{"label": "Add Test"}, {"icon": "content_copy"}], ids=["add", "copy"]
)
def test_a_rebuilt_page_keeps_each_value_as_typed(client, page, button):
    given = {
        "tests.0.collect_artifacts": "false",
        "tests.0.timeout": "30",
        "tests.0.steps.pre_commands": ["a\nb"],
        "tests.0.network_environment.environment": {"A": 1, "": "x"},
        "tests.0.services.server.timeout": "60",
    }
    page(_config(given))

    [pressed] = _elements(client.layout, ui.button, **button)
    _press(pressed)

    saved = page()
    assert len(saved["tests"]) == 2
    for test in ("0",) if "label" in button else ("0", "1"):
        for where, value in given.items():
            assert _is(_at(saved, where.replace("tests.0", f"tests.{test}")), value)


def test_a_service_saved_in_its_window_no_longer_follows_the_file(client, page):
    page(_config({"tests.0.services.server.timeout": "60"}))
    _open_window(client, "services")

    _elements(client.layout, ui.number, label="Timeout")[-1].value = 90
    _save_window(client)

    assert page()["tests"][0]["services"]["server"]["timeout"] == 90


@pytest.mark.parametrize(
    "value",
    [
        {"s": {"a", "b"}},
        {"s": {b"a"}},
        {"d": DAY},
        {"n": {2: "a", True: "b", None: "c", DAY: "d"}},
        {"n": {1: "a", "1": "b"}},
        {b"k": 1},
    ],
    ids=["set", "binary-set", "date", "keys", "two-keys-of-one-text", "binary-key"],
)
def test_a_versions_settings_keep_their_kinds(client, page, value):
    where = "tests.0.services.server.implementation.version_config"

    saved = _at(page(_config({where: value})), where)

    assert {key: saved[key] for key in value} == value
    # 1 and True are equal, but not the same key to a run.
    assert list(map(repr, saved.get("n", []))) == list(map(repr, value.get("n", [])))


class _FreeForm(BaseModel):
    """A declared mapping of anything, and one of numbers."""

    values: Dict[str, Any] = Field(default_factory=dict)
    since: Optional[datetime.date] = None


def test_a_declared_date_is_still_written_as_text():
    saved = dump_as_loaded(_FreeForm(values={"since": DAY}, since=DAY))

    assert saved == {"values": {"since": DAY}, "since": "2026-01-02"}


# ── Where the user meets a kept value ────────────────────────────────


@pytest.mark.parametrize(
    ("where", "value"),
    [
        ("logging.level", "loud"),
        ("docker.build_args", {"A": 1}),
        ("docker.build_args", [1]),
        ("observers.logger.importance_threshold", "loud"),
        ("observers.logger", "x"),
        ("metadata.tags", "x"),
        ("tests.0.steps.wait", "x"),
        ("tests.0.network_environment.environment", {"A": 1}),
        # Three controls: only the test's own panel, open anyway, is around them.
        (ENVIRONMENTS, ["x"]),
        (ENVIRONMENTS, "x"),
        (ENVIRONMENTS, [{"type": "gdb", "debug_env_vars": 5}]),
    ],
    ids=lambda value: value if isinstance(value, str) else repr(value),
)
def test_the_sections_around_a_line_are_open_after_a_load(client, page, where, value):
    page(_config({}))
    before = [each for each in _elements(client.layout, ui.expansion) if each.value]

    page(_config({where: value}))

    [line] = [
        each
        for each in _elements(client.layout, ui.label)
        if "text-orange-9" in each.classes
    ]
    around = _sections_around(line)
    is_open = [each for each in _elements(client.layout, ui.expansion) if each.value]
    assert around and all(each.value for each in around)
    # The one open test, beside them.
    assert len(before) == 1 and before[0].props["group"] == "test-configs"
    assert all(each in around or "group" in each.props for each in is_open)


def test_a_line_in_another_test_leaves_the_open_test_open(client, page):
    config = _config({"tests.0.name": "first"})
    config["tests"].append(_config({"tests.0.steps.wait": "x"})["tests"][0])

    page(config)

    tests = _elements(client.layout, ui.expansion, group="test-configs")
    assert [each.value for each in tests] == [True, False]


@pytest.mark.parametrize(
    "place",
    [
        "docker.build_args.API_TOKEN",
        "tests.0.network_environment.environment.API_TOKEN",
        "logging.format",
        "paths.output_dir",
    ],
)
def test_the_log_names_a_kept_value_by_its_place_alone(page, monkeypatch, place):
    log = MagicMock()
    monkeypatch.setattr(sys.modules[PydanticForm.__module__], "logger", log)

    page(_config({place: 987654321}))

    logged = [call.args[0] % call.args[1:] for call in log.warning.mock_calls]
    # Each form names the place from its own section on.
    within = place.split(".", 1)[1].replace("0.network_environment.", "")
    assert any(f"{within}: {TEXT}" in line for line in logged)
    assert not any("987654321" in line for line in logged)


def test_a_second_refused_value_at_a_place_is_logged_too(page, monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(sys.modules[PydanticForm.__module__], "logger", log)
    counts = []

    for value in (5, 6):
        page(_config({"paths.output_dir": value}))
        page()
        counts.append(log.warning.call_count)

    # Once for each value, not each second, and with the same text.
    assert counts == [1, 2]
    first, second = log.warning.mock_calls
    assert first == second


# ── What must not change ─────────────────────────────────────────────


def test_a_page_nobody_loaded_names_nothing(client, page):
    first = page()

    assert _notes(client) == []
    assert page() == first


@pytest.mark.parametrize("env_type", ["docker_compose", "localhost_single_container"])
def test_an_untouched_network_names_nothing(client, page, env_type):
    page(_config({"tests.0.network_environment.type": env_type}))

    assert _notes(client) == []


def test_every_environments_window_opens_and_saves_without_a_line(client, page):
    types = [
        plugin["name"]
        for plugin in list_available_plugins(plugin_type="execution_environment")
        if get_plugin_form_info(plugin["name"]) is not None
    ]
    loaded = page(_config({ENVIRONMENTS: [{"type": each} for each in types]}))

    for index in range(len(types)):
        _open_window(client, "environments", index)
        _save_window(client)

    assert "gdb" in types
    assert _notes(client) == []
    for before, after in zip(_at(loaded, ENVIRONMENTS), _at(page(), ENVIRONMENTS)):
        assert before == {key: after[key] for key in before}


class _Numbers(BaseModel):
    """Numbers a form shows as they are."""

    whole: int = 1
    fraction: float = 0.5
    many: List[float] = Field(default_factory=list)


def test_a_whole_number_for_a_fraction_is_saved_as_before(client):
    form = PydanticForm(_Numbers, config=FormConfig(keep_undeclared=True))

    form.set_value({"whole": 2, "fraction": 5, "many": [1, 2.5]})

    # As text, which tells 5 from 5.0.
    assert repr(form.get_value()) == (
        "{'whole': 2, 'fraction': 5.0, 'many': [1.0, 2.5]}"
    )
    form.set_value({"fraction": math.inf})
    assert form.get_value()["fraction"] == math.inf
    assert _notes(client) == ["inf, as loaded"]
