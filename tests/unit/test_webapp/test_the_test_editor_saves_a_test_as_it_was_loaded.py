"""The Test editor saves a test, its services and its environments as loaded.

A test is loaded into the editor as the Config Builder loads it, saved with or
without opening a service's window, and what a run reads from the saved file is
compared with what it reads from the loaded one.

A value the file gives is kept, an undeclared key of the test, its steps or a
service included. A setting the file leaves out keeps the default of the
service's own plugin. A service the page cannot build is saved as it was loaded
and named on the page. Picking another implementation, protocol or network type
starts that section anew, and picking the loaded one again brings it back.
"""

import copy
import dataclasses
import datetime
import math
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import MagicMock, patch

import pytest
import yaml
from nicegui import ui
from pydantic import BaseModel, Field

import panther
from panther.config.core.manager import ConfigurationManager
from panther.config.core.models.environment import ExecutionEnvironmentConfig
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import LoggingConfig
from panther.config.core.models.service import NetworkConfig, ServiceConfig
from panther.plugins.core.plugin_config_resolver import get_plugin_config_resolver
from panther.webapp.components.forms import dict_list_widgets, pydantic_form
from panther.webapp.components.forms.plugin_forms import get_plugin_form_info
from panther.webapp.components.forms.pydantic_form import FormConfig, PydanticForm
from panther.webapp.components.forms.test_list_editor import TestListEditor

IVY_CONFIG = (
    Path(panther.__file__).parent
    / "plugins/services/testers/panther_ivy/config_schema.py"
)
needs_ivy = pytest.mark.skipif(
    not IVY_CONFIG.is_file(), reason="the panther_ivy submodule is not checked out"
)
IVY_TIMEOUT = 120
SERVER = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
}
IVY = {
    "implementation": {
        "name": "panther_ivy",
        "type": "testers",
        "test": "quic_client_test_max",
        "build_mode": "debug-asan",
        "internal_iterations_per_test": 3,
        "shadow_compatible": True,
        "gperf_compatible": False,
    },
    "protocol": {
        "name": "quic",
        "version": "rfc9000",
        "role": "client",
        "target": "server",
    },
}


@pytest.fixture
def client(render_client):
    with render_client("/the-test-editor") as rendered:
        yield rendered


@pytest.fixture
def warnings(monkeypatch):
    """Return the list the editors' warnings are added to, as text."""
    # Not caplog: PANTHER's logging, once set up, keeps its records from it.
    texts = []
    logger = MagicMock()
    logger.warning = lambda text, *args, **_: texts.append(text % args)
    monkeypatch.setattr(dict_list_widgets, "logger", logger)
    return texts


def _test(services=None, **given):
    """Return a test as a config file writes it, sharing nothing with another."""
    return copy.deepcopy(
        {
            "name": "handshake",
            "network_environment": {"type": "docker_compose"},
            "services": {"server": SERVER} if services is None else services,
            **given,
        }
    )


def _loaded(test):
    """Return the Test editor with one test loaded into it."""
    editor = TestListEditor()
    editor.set_value([copy.deepcopy(test)])
    return editor


def _run_reads(tmp_path, *tests):
    """Return the first test as a run reads it, and its services by name."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.dump({"tests": list(tests)}, sort_keys=False))
    _, experiment = ConfigurationManager().load_full_config(str(path))
    test = experiment.tests[0]
    services = {name: service.model_dump() for name, service in test.services.items()}
    return {**test.model_dump(), "services": services}


def _elements(client, kind, **props):
    """Return the elements of a kind with the given properties, oldest first."""
    return [
        element
        for element in client.elements.values()
        if isinstance(element, kind)
        and all(element.props.get(key) == value for key, value in props.items())
    ]


def _click(button):
    for listener in list(button._event_listeners.values()):
        if listener.type == "click":
            listener.handler({})


def _open_window(client, index=0):
    """Open the window of the service in the given row."""
    [*edits] = [
        button
        for button in _elements(client, ui.button, icon="edit")
        if "panther-entry-edit-button" in button.classes
    ]
    _click(edits[index])


def _pick(client, label, value):
    """Pick an option in the newest select with the given label."""
    select = _elements(client, ui.select, label=label)[-1]
    assert value in select.options
    select.set_value(value)


def _save_window(client):
    _click(_elements(client, ui.button, label="Save")[-1])


def _texts(client):
    """Return the text of every visible label."""
    return [label.text for label in _elements(client, ui.label) if label.visible]


# ── A plain load and save ────────────────────────────────────────────


@needs_ivy
def test_a_tester_without_a_timeout_keeps_its_plugins_defaults(client, tmp_path):
    test = _test({"server": SERVER, "ivy": IVY})
    read = _run_reads(tmp_path, test)["services"]["ivy"]

    [saved] = _loaded(test).get_value()
    again = _run_reads(tmp_path, saved)["services"]["ivy"]

    assert (
        read["timeout"] == IVY_TIMEOUT != ServiceConfig.model_fields["timeout"].default
    )
    assert len(read["environment"]) > 1
    assert again["timeout"] == read["timeout"]
    assert again["environment"] == read["environment"]


def test_a_setting_the_file_gives_is_no_default(client, tmp_path):
    # The base's own default, and a mapping the plugin's default would replace.
    given = {"timeout": 60, "environment": {"MINE": "1"}}
    test = _test({"server": SERVER, "ivy": {**IVY, **given}})

    [saved] = _loaded(test).get_value()
    read = _run_reads(tmp_path, saved)["services"]["ivy"]

    assert {key: read[key] for key in given} == given


def test_undeclared_keys_of_a_test_and_its_steps_are_saved(client, tmp_path):
    test = _test(owner={"team": "a"}, steps={"wait": 90, "reason": "slow"})

    [saved] = _loaded(test).get_value()
    read = _run_reads(tmp_path, saved)

    assert saved["owner"] == {"team": "a"}
    assert saved["steps"]["reason"] == "slow"
    assert saved["steps"]["wait"] == 90
    assert read["owner"] == {"team": "a"}
    assert read["steps"]["reason"] == "slow"


def test_a_second_load_replaces_the_undeclared_keys(client):
    editor = _loaded(_test(owner="a", steps={"reason": "slow"}))

    editor.set_value([_test(steps={"wait": 5})])
    [saved] = editor.get_value()

    assert "owner" not in saved
    assert "reason" not in saved["steps"]


def test_one_form_set_twice_forgets_the_first_undeclared_keys(client):
    form = PydanticForm(TestConfig, config=FormConfig(keep_undeclared=True))
    form.set_value(_test(owner="a", steps={"reason": "slow"}))
    first = form.get_value()

    form.set_value(_test(steps={"wait": 5}))
    second = form.get_value()

    assert (first["owner"], first["steps"]["reason"]) == ("a", "slow")
    assert "owner" not in second
    assert "reason" not in second["steps"]


def test_undeclared_values_are_given_back_as_they_were_loaded(client):
    own = {
        "day": datetime.date(2024, 1, 2),
        "at": datetime.datetime(2024, 1, 2, 3, 4, 5),
        "names": {"a", "b"},
        "numbers": {1: 5, "1": math.inf, "z": math.inf},
    }
    test = _test({"server": {**SERVER, "own": own}}, own=own, steps={"own": own})
    test["execution_environment"] = [{"type": "strace", "own": own}]
    editor = _loaded(test)

    [plain] = editor.get_value()
    _open_window(client)
    _save_window(client)
    [windowed] = editor.get_value()
    for given_back in (windowed, windowed["services"]["server"]):
        given_back["own"]["numbers"][1] = "changed"
    [again] = editor.get_value()

    for saved in (plain, again):
        assert saved["own"] == own
        assert saved["steps"]["own"] == own
        assert saved["services"]["server"]["own"] == own
        assert saved["execution_environment"][0]["own"] == own


def _saved_with(client, own, *, built):
    """Load a value under an undeclared key of each place, and save it.

    Returns:
        The saved text, and the value it gives back in each place.
    """
    service = SERVER if built else READ_BY_A_RUN["no-role"]
    test = _test({"server": {**service, "own": own}}, own=own, steps={"own": own})
    test["execution_environment"] = [{"type": "strace", "own": own}]
    editor = _loaded(test)
    if built:
        _open_window(client)
        _save_window(client)
    text = yaml.dump(editor.get_value())
    [saved] = yaml.safe_load(text)
    places = [
        saved,
        saved["steps"],
        saved["services"]["server"],
        saved["execution_environment"][0],
    ]
    return text, [place["own"] for place in places]


@pytest.mark.parametrize("built", [True, False], ids=["built", "unbuilt"])
@pytest.mark.parametrize("tag", ["pairs", "omap"])
def test_a_list_of_pairs_is_saved_as_text_that_loads(client, tag, built):
    # YAML's loader makes tuples of them, and refuses the tag a tuple is given.
    own = yaml.safe_load(f"{{deep: [!!{tag} [a: 1, b: 2]]}}")

    _, given_back = _saved_with(client, own, built=built)

    assert own == {"deep": [[("a", 1), ("b", 2)]]}
    assert given_back == [{"deep": [[["a", 1], ["b", 2]]]}] * 4


@pytest.mark.parametrize(
    ("services", "read"),
    [
        ("!!pairs [a: 1, b: 2]", [["a", 1], ["b", 2]]),
        ("{odd: {own: !!pairs [a: 1]}}", {"odd": {"own": [["a", 1]]}}),
    ],
    ids=["no-mapping", "refused-service"],
)
def test_the_services_editor_alone_gives_text_that_loads(client, services, read):
    editor = dict_list_widgets.KeyedModelEditor(
        "services", ServiceConfig, initial=yaml.safe_load(services)
    )

    assert yaml.safe_load(yaml.dump(editor.get_value())) == read


@pytest.mark.parametrize("built", [True, False], ids=["built", "unbuilt"])
def test_a_value_the_file_repeats_by_an_anchor_is_written_out(client, built):
    own = yaml.safe_load(
        "[&map {k: 1}, *map, &day 2024-01-02, *day, &set !!set {a}, *set]"
    )

    text, given_back = _saved_with(client, own, built=built)

    assert "&" not in text
    assert given_back == [own] * 4


@pytest.mark.parametrize(
    ("model", "refused"),
    [
        (TestConfig, {"fast_fail_enabled": "maybe"}),
        (ExecutionEnvironmentConfig, {"type": "strace", "failure_threshold_count": 0}),
    ],
    ids=["test", "environment"],
)
def test_a_form_its_model_refuses_gives_back_copies_too(client, model, refused):
    form = PydanticForm(model, config=FormConfig(keep_undeclared=True))
    form.set_value({**refused, "own": {"a": [1]}})

    first = form.get_value()
    error = form.last_validation_error
    first["own"]["a"].append(2)

    assert error is not None
    assert form.get_value()["own"] == {"a": [1]}


def test_a_form_keeps_undeclared_keys_only_when_it_is_asked_to(client):
    # The page's global sections are such forms.
    form = PydanticForm(LoggingConfig, instance={"level": "DEBUG", "mine": 1})

    assert form.get_value()["level"] == "DEBUG"
    assert "mine" not in form.get_value()


@pytest.mark.parametrize("given", [{}, {"network_name": "lab"}], ids=["unset", "typed"])
def test_a_network_name_is_saved_only_when_the_file_has_one(client, tmp_path, given):
    test = _test(network_environment={"type": "docker_compose", **given})

    [saved] = _loaded(test).get_value()
    read = _run_reads(tmp_path, saved)

    assert saved["network_environment"]["network_name"] == given.get("network_name")
    assert read["network_environment"]["network_name"] == given.get("network_name")


# ── A service saved from its window ──────────────────────────────────


@pytest.mark.parametrize("times", [1, 2])
def test_a_window_saved_with_no_edit_changes_nothing_a_run_reads(
    client, tmp_path, times
):
    ivy = {**copy.deepcopy(IVY), "note": {"by": "me"}, "network": {"port": 4443}}
    test = _test({"server": SERVER, "ivy": ivy})
    read = _run_reads(tmp_path, test)["services"]
    editor = _loaded(test)

    for _ in range(times):
        _open_window(client, 1)
        _save_window(client)
    [saved] = editor.get_value()
    again = _run_reads(tmp_path, saved)["services"]

    assert read["ivy"]["test"] == "quic_client_test_max"
    assert read["ivy"]["implementation"]["gperf_compatible"] is False
    assert read["ivy"]["note"] == {"by": "me"}
    assert again == read


def test_undeclared_keys_of_a_services_sections_are_kept(client, tmp_path):
    sections = ("implementation", "protocol", "network", "docker")
    server = {**copy.deepcopy(SERVER), "docker": {"build_args": {"MINE": "1"}}}
    for section in sections:
        server.setdefault(section, {})["own"] = section
    test = _test({"server": server})
    read = _run_reads(tmp_path, test)["services"]
    editor = _loaded(test)

    [plain] = editor.get_value()
    _open_window(client)
    _save_window(client)
    [windowed] = editor.get_value()

    # A run moves the implementation's own key up to the service, so the saved
    # text is looked at too.
    assert read["server"]["own"] == "implementation"
    assert read["server"]["network"]["own"] == "network"
    for saved in (plain, windowed):
        written = saved["services"]["server"]
        assert [written[section]["own"] for section in sections] == list(sections)
        assert _run_reads(tmp_path, saved)["services"] == read


def test_a_window_keeps_a_parameter_of_the_protocol(client, tmp_path):
    speaker = {
        "implementation": {"name": "frr_bgp", "type": "iut"},
        "protocol": {
            "name": "bgp",
            "version": "rfc4271",
            "role": "server",
            "hold_time": 30,
        },
    }
    test = _test({"speaker": speaker})
    editor = _loaded(test)

    _open_window(client)
    _save_window(client)
    [saved] = editor.get_value()

    assert saved["services"]["speaker"]["protocol"]["hold_time"] == 30
    assert _run_reads(tmp_path, saved)["services"] == (
        _run_reads(tmp_path, test)["services"]
    )


def test_another_implementation_starts_its_section_anew(client):
    server = copy.deepcopy(SERVER)
    server["implementation"].update(shadow_compatible=True, own="x")
    server["protocol"]["mine"] = "y"
    editor = _loaded(_test({"server": {**server, "note": "z"}}))

    _open_window(client)
    _pick(client, "Implementation", "quic_go")
    _save_window(client)
    saved = editor.get_value()[0]["services"]["server"]

    assert saved["implementation"]["name"] == "quic_go"
    assert saved["implementation"]["shadow_compatible"] is False
    assert "own" not in saved["implementation"]
    assert saved["protocol"]["mine"] == "y"
    assert saved["note"] == "z"


@needs_ivy
def test_another_protocol_starts_its_section_anew(client):
    ivy = copy.deepcopy(IVY)
    ivy["protocol"].update(mine="y", role="server", target=None)
    editor = _loaded(_test({"ivy": ivy}))

    _open_window(client)
    _pick(client, "Protocol", "bgp")
    _pick(client, "Implementation", "panther_ivy")
    _save_window(client)
    saved = editor.get_value()[0]["services"]["ivy"]

    assert saved["protocol"]["name"] == "bgp"
    assert "mine" not in saved["protocol"]
    assert saved["implementation"]["test"] == "quic_client_test_max"


@pytest.mark.parametrize(
    ("label", "other"),
    [("Protocol", "bgp"), ("Service Type", "iut")],
    ids=["protocol", "type"],
)
def test_the_loaded_choice_picked_again_brings_the_service_back(
    client, tmp_path, label, other
):
    test = _test({"server": SERVER, "ivy": IVY})
    editor = _loaded(test)
    loaded = {"Protocol": "quic", "Service Type": "testers"}[label]

    _open_window(client, 1)
    version = _elements(client, ui.select, label="Version")[-1]
    opened = version.value
    _pick(client, label, other)
    left = _elements(client, ui.select, label="Implementation")[-1].value
    _pick(client, label, loaded)
    again = version.value
    _save_window(client)
    [saved] = editor.get_value()

    assert opened == again == "rfc9000"
    if label == "Service Type":
        assert left is None
    assert _run_reads(tmp_path, saved)["services"] == (
        _run_reads(tmp_path, test)["services"]
    )


@needs_ivy
def test_a_plugins_defaults_do_not_follow_a_service_to_another_plugin(client):
    editor = _loaded(_test({"server": SERVER, "ivy": IVY}))
    before = editor.get_value()[0]["services"]["ivy"]

    _open_window(client, 1)
    _pick(client, "Service Type", "iut")
    _pick(client, "Implementation", "picoquic")
    _save_window(client)
    moved = editor.get_value()[0]["services"]["ivy"]
    _open_window(client, 1)
    _pick(client, "Service Type", "testers")
    _pick(client, "Implementation", "panther_ivy")
    _save_window(client)
    back = editor.get_value()[0]["services"]["ivy"]

    assert before["timeout"] == IVY_TIMEOUT
    assert (moved["timeout"], moved["environment"]) == (60, {})
    assert back["timeout"] == IVY_TIMEOUT
    assert back["environment"] == before["environment"] != {}


@pytest.mark.parametrize("typed", [False, True], ids=["loaded", "typed"])
def test_a_given_setting_follows_a_service_to_another_plugin(client, typed):
    given = {"timeout": 90, "environment": {"MINE": "1"}}
    editor = _loaded(_test({"server": SERVER, "ivy": {**IVY, **given}}))

    _open_window(client, 1)
    if typed:
        _elements(client, ui.number, label="Timeout")[-1].set_value(75)
    _pick(client, "Service Type", "iut")
    _pick(client, "Implementation", "picoquic")
    _save_window(client)
    moved = editor.get_value()[0]["services"]["ivy"]

    assert moved["implementation"]["name"] == "picoquic"
    assert moved["timeout"] == (75 if typed else 90)
    assert moved["environment"] == {"MINE": "1"}


def _pick_implementation(client, service_type, name):
    _pick(client, "Service Type", service_type)
    _pick(client, "Implementation", name)


def _timeout(client):
    """Return the time limit's input in the newest window."""
    return _elements(client, ui.number, label="Timeout")[-1]


TESTER, IUT = ("testers", "panther_ivy"), ("iut", "picoquic")


@needs_ivy
@pytest.mark.parametrize(
    ("service", "typed", "loaded", "other", "kept"),
    [
        ({**IVY, "timeout": 60}, None, TESTER, IUT, 60),
        ({**IVY, "timeout": 120}, None, TESTER, IUT, 120),
        ({**SERVER, "timeout": 120}, None, IUT, TESTER, 120),
        ({**SERVER, "timeout": 60}, None, IUT, TESTER, 60),
        (IVY, 60, TESTER, IUT, 60),
        ({**IVY, "timeout": 60}, 75, TESTER, IUT, 75),
    ],
    ids=[
        "tester-60",
        "tester-120",
        "iut-120",
        "iut-60",
        "typed-60",
        "typed-over-60",
    ],
)
@pytest.mark.parametrize("back", [False, True], ids=["away", "and-back"])
def test_a_given_or_typed_time_limit_stays_whatever_is_picked(
    client, service, typed, loaded, other, kept, back
):
    # Each of 60 and 120 is one plugin's own default.
    editor = _loaded(_test({"server": SERVER, "it": service}))

    _open_window(client, 1)
    if typed is not None:
        _timeout(client).set_value(typed)
    _pick_implementation(client, *other)
    if back:
        _pick_implementation(client, *loaded)
    _save_window(client)
    saved = editor.get_value()[0]["services"]["it"]

    plugin = loaded if back else other
    assert saved["implementation"]["name"] == plugin[1]
    assert saved["timeout"] == kept
    # The file gives no variable, so these are the picked plugin's own.
    assert bool(saved["environment"]) is (plugin == TESTER)


@needs_ivy
def test_a_time_limit_typed_in_an_earlier_window_stays_too(client):
    editor = _loaded(_test({"server": SERVER, "ivy": IVY}))

    _open_window(client, 1)
    _timeout(client).set_value(75)
    _save_window(client)
    [first] = editor.get_value()
    _open_window(client, 1)
    _pick_implementation(client, *IUT)
    _save_window(client)
    saved = editor.get_value()[0]["services"]["ivy"]

    assert len(first["services"]["ivy"]["environment"]) > 1
    # The variables were the first plugin's defaults, the time limit was typed.
    assert (saved["timeout"], saved["environment"]) == (75, {})


def _add_variable(client):
    """Add a variable to the newest window's environment."""
    adds = [
        button
        for button in _elements(client, ui.button, label="Add row")
        if any(
            isinstance(element, ui.label) and element.text == "Environment"
            for element in button.parent_slot.children
        )
    ]
    _click(adds[-1])
    _elements(client, ui.input, label="Key")[-1].set_value("MINE")
    _elements(client, ui.input, label="Value")[-1].set_value("1")


def _row_of_rust_log(client):
    """Return the inputs and the button of a variable panther_ivy sets."""
    keys = _elements(client, ui.input, label="Key")
    [*_, key] = [key for key in keys if key.value == "RUST_LOG"]
    return key.parent_slot.children


def _edit_variable(client):
    _row_of_rust_log(client)[1].set_value("mine")


@needs_ivy
@pytest.mark.parametrize("windows", [1, 2], ids=["one-window", "two-windows"])
@pytest.mark.parametrize(
    ("change", "own"),
    [(_add_variable, {"MINE": "1"}), (_edit_variable, {"RUST_LOG": "mine"})],
    ids=["added", "edited"],
)
def test_only_the_users_own_variables_go_to_another_plugin(
    client, change, own, windows
):
    editor = _loaded(_test({"server": SERVER, "ivy": IVY}))
    defaults = editor.get_value()[0]["services"]["ivy"]["environment"]
    environments = []

    _open_window(client, 1)
    change(client)
    if windows == 2:
        _save_window(client)
        _open_window(client, 1)
    for plugin in (IUT, TESTER):
        _pick_implementation(client, *plugin)
        _save_window(client)
        environments.append(editor.get_value()[0]["services"]["ivy"]["environment"])
        _open_window(client, 1)

    assert environments == [own, {**defaults, **own}]


@needs_ivy
@pytest.mark.parametrize("windows", [1, 2], ids=["one-window", "two-windows"])
@pytest.mark.parametrize(
    "picks",
    [
        [
            ("Service Type", "iut"),
            ("Implementation", "picoquic"),
            ("Service Type", "testers"),
            ("Implementation", "panther_ivy"),
        ],
        [("Protocol", "bgp"), ("Implementation", "panther_ivy")],
    ],
    ids=["and-back", "protocol"],
)
def test_a_variable_the_user_removed_does_not_come_back(client, picks, windows):
    ivy = {**IVY, "protocol": {**IVY["protocol"], "role": "server", "target": None}}
    editor = _loaded(_test({"server": SERVER, "ivy": ivy}))
    defaults = editor.get_value()[0]["services"]["ivy"]["environment"]

    _open_window(client, 1)
    _click(_row_of_rust_log(client)[2])
    if windows == 2:
        _save_window(client)
        _open_window(client, 1)
    for label, value in picks:
        _pick(client, label, value)
    _save_window(client)
    saved = editor.get_value()[0]["services"]["ivy"]

    assert saved["protocol"]["name"] == dict(picks).get("Protocol", "quic")
    assert saved["environment"] == {
        name: value for name, value in defaults.items() if name != "RUST_LOG"
    }


@needs_ivy
@pytest.mark.parametrize(
    "button",
    [{"label": "Add Test"}, {"icon": "content_copy"}, {"icon": "delete"}],
    ids=["add", "duplicate", "delete"],
)
def test_an_own_variable_stays_when_the_page_is_rebuilt(client, button):
    editor = TestListEditor()
    editor.set_value([_test({"server": SERVER, "ivy": IVY}), _test(name="second")])
    _open_window(client, 1)
    _add_variable(client)
    _save_window(client)
    before = editor.get_value()[0]["services"]["ivy"]

    _click(_elements(client, ui.button, **button)[-1])
    again = editor.get_value()[0]["services"]["ivy"]
    _open_window(client, 1)
    _pick_implementation(client, *IUT)
    _save_window(client)
    moved = editor.get_value()[0]["services"]["ivy"]

    assert again == before
    assert before["environment"]["MINE"] == "1"
    assert len(before["environment"]) > 2
    assert moved["environment"] == {"MINE": "1"}


@needs_ivy
def test_a_variable_added_after_a_pick_joins_the_picked_plugins(client):
    editor = _loaded(_test({"server": SERVER, "it": SERVER, "ivy": IVY}))
    defaults = editor.get_value()[0]["services"]["ivy"]["environment"]

    _open_window(client, 1)
    _pick_implementation(client, *TESTER)
    _add_variable(client)
    _save_window(client)
    saved = editor.get_value()[0]["services"]["it"]["environment"]

    assert saved == {**defaults, "MINE": "1"}


def test_an_own_variable_removed_after_a_pick_does_not_come_back(client):
    editor = _loaded(_test({"server": SERVER, "ivy": IVY}))
    defaults = editor.get_value()[0]["services"]["ivy"]["environment"]

    _open_window(client, 1)
    _add_variable(client)
    _save_window(client)
    _open_window(client, 1)
    _pick_implementation(client, *IUT)
    [*_, mine] = [
        key for key in _elements(client, ui.input, label="Key") if key.value == "MINE"
    ]
    _click(mine.parent_slot.children[2])
    _pick_implementation(client, *TESTER)
    _save_window(client)
    saved = editor.get_value()[0]["services"]["ivy"]["environment"]

    assert saved == defaults


@needs_ivy
def test_variables_the_file_gives_stay_whole(client):
    silent = _loaded(_test({"ivy": IVY})).get_value()[0]["services"]["ivy"]
    # Two of them are the plugin's defaults, and still the file's.
    given = {name: silent["environment"][name] for name in ("RUST_LOG", "SOURCE_DIR")}
    editor = _loaded(_test({"server": SERVER, "ivy": {**IVY, "environment": given}}))

    _open_window(client, -1)
    _add_variable(client)
    _pick_implementation(client, *IUT)
    _save_window(client)
    saved = editor.get_value()[0]["services"]["ivy"]

    assert saved["implementation"]["name"] == "picoquic"
    assert saved["environment"] == {**given, "MINE": "1"}


@pytest.mark.parametrize(
    "button",
    [{"label": "Add Test"}, {"icon": "content_copy"}, {"icon": "delete"}],
    ids=["add", "duplicate", "delete"],
)
def test_a_rebuilt_page_still_knows_what_the_file_gave(client, button):
    services = {
        "silent": {**IVY, "note": "z"},
        "given": {**IVY, "timeout": 120, "environment": {"MINE": "1"}},
        "odd": READ_BY_A_RUN["no-role"],
    }
    editor = TestListEditor()
    editor.set_value([_test(services), _test(name="second")])
    [before, _] = editor.get_value()

    _click(_elements(client, ui.button, **button)[-1])
    [again, *_] = editor.get_value()
    for index in (0, 1):
        _open_window(client, index)
        _pick_implementation(client, *IUT)
        _save_window(client)
    moved = editor.get_value()[0]["services"]

    assert again == before
    assert (moved["silent"]["timeout"], moved["silent"]["environment"]) == (60, {})
    assert (moved["given"]["timeout"], moved["given"]["environment"]) == (
        120,
        {"MINE": "1"},
    )
    assert moved["odd"] == services["odd"]


def test_a_forms_state_does_not_change_with_the_form(client):
    form = PydanticForm(TestConfig, config=FormConfig(keep_undeclared=True))
    form.set_value(_test())

    state = form.get_state()
    [remove] = _elements(client, ui.button, icon="close")
    _click(remove)

    assert form.get_value()["services"] == {}
    assert list(state["services"]) == ["server"]


@needs_ivy
def test_a_duplicated_test_shares_nothing_with_the_first(client):
    editor = _loaded(_test({"ivy": {**IVY, "own": {"a": [1]}}}))

    _click(_elements(client, ui.button, icon="content_copy")[-1])
    _open_window(client, 1)
    _timeout(client).set_value(75)
    _save_window(client)
    [first, second] = editor.get_value()

    assert (first["name"], second["name"]) == ("handshake", "handshake (copy)")
    assert first["services"]["ivy"]["timeout"] == IVY_TIMEOUT
    assert second["services"]["ivy"]["timeout"] == 75
    assert second["services"]["ivy"]["own"] == {"a": [1]}


def _with_implementation(service, **keys):
    return {**service, "implementation": {**service["implementation"], **keys}}


NESTED = {"name": "quic", "version": "rfc9000", "role": "server", "mine": "y"}


@pytest.mark.parametrize(
    "keys",
    [{"timeout": 90, "environment": {"MINE": "1"}}, {"protocol": NESTED}],
    ids=["settings", "protocol"],
)
def test_a_window_shows_and_keeps_what_the_implementation_section_sets(
    client, tmp_path, keys
):
    # A run lets such a key win over the service's own.
    test = _test({"server": SERVER, "ivy": _with_implementation(IVY, **keys)})
    read = _run_reads(tmp_path, test)["services"]["ivy"]
    editor = _loaded(test)
    plain = editor.get_value()[0]["services"]["ivy"]

    _open_window(client, 1)
    shown = _timeout(client).value
    role = _elements(client, ui.select, label="Role")[-1].value
    _save_window(client)
    [saved] = editor.get_value()

    assert (shown, role) == (read["timeout"], read["protocol"]["role"])
    assert saved["services"]["ivy"] == plain
    assert _run_reads(tmp_path, saved)["services"]["ivy"] == read


def test_a_typed_setting_wins_over_the_implementation_sections(client, tmp_path):
    keys = {
        "timeout": 90,
        "environment": {"MINE": "1"},
        "internal_iterations_per_test": 7,
    }
    test = _test({"server": SERVER, "ivy": _with_implementation(IVY, **keys)})
    editor = _loaded(test)

    _open_window(client, 1)
    _timeout(client).set_value(75)
    _save_window(client)
    [saved] = editor.get_value()
    read = _run_reads(tmp_path, saved)["services"]["ivy"]

    assert "timeout" not in saved["services"]["ivy"]["implementation"]
    assert saved["services"]["ivy"]["implementation"]["environment"] == {"MINE": "1"}
    assert read["timeout"] == 75
    assert read["environment"] == {"MINE": "1"}
    assert read["internal_iterations_per_test"] == 7


def test_a_picked_role_wins_over_the_implementation_sections(client, tmp_path):
    test = _test({"server": SERVER, "ivy": _with_implementation(IVY, protocol=NESTED)})
    editor = _loaded(test)

    _open_window(client, 1)
    _pick(client, "Role", "peer")
    _save_window(client)
    [saved] = editor.get_value()
    read = _run_reads(tmp_path, saved)["services"]["ivy"]

    assert "protocol" not in saved["services"]["ivy"]["implementation"]
    assert read["protocol"]["role"] == "peer"
    assert read["protocol"]["mine"] == "y"


def test_a_setting_of_the_implementation_section_follows_the_service(client, tmp_path):
    keys = {"timeout": 90, "protocol": NESTED}
    test = _test({"server": SERVER, "ivy": _with_implementation(IVY, **keys)})
    editor = _loaded(test)

    _open_window(client, 1)
    _pick_implementation(client, *IUT)
    _save_window(client)
    [saved] = editor.get_value()
    read = _run_reads(tmp_path, saved)["services"]["ivy"]

    assert not {"timeout", "protocol"} & set(saved["services"]["ivy"]["implementation"])
    assert (read["timeout"], read["protocol"]["role"]) == (90, "server")


def test_a_setting_a_run_refuses_leaves_the_implementation_section_too(
    client, tmp_path
):
    editor = _loaded(_test({"server": _with_implementation(SERVER, timeout=0)}))

    _open_window(client)
    _timeout(client).set_value(75)
    _save_window(client)
    [saved] = editor.get_value()

    assert "timeout" not in saved["services"]["server"]["implementation"]
    assert _run_reads(tmp_path, saved)["services"]["server"]["timeout"] == 75


OWN_KEYS = {
    "internal_iterations_per_test": 3,
    "build_mode": "rel-lto",
    "z3_source": "pip",
}


@needs_ivy
@pytest.mark.parametrize(
    ("picks", "version", "own"),
    [
        ([("Service Type", "iut"), ("Implementation", "quic_go")], None, {}),
        # The same class reads the service for each of its protocols.
        ([("Protocol", "bgp"), ("Implementation", "panther_ivy")], None, OWN_KEYS),
        ([], {"commit": "abc123"}, OWN_KEYS),
    ],
    ids=["implementation", "protocol", "nothing"],
)
def test_the_loaded_plugins_own_keys_stay_with_its_class(client, picks, version, own):
    ivy = copy.deepcopy(IVY)
    ivy.update(OWN_KEYS, version={"commit": "abc123"}, note="z")
    ivy["protocol"].update(role="server", target=None)
    editor = _loaded(_test({"ivy": ivy}))

    _open_window(client)
    for label, value in picks:
        _pick(client, label, value)
    _save_window(client)
    saved = editor.get_value()[0]["services"]["ivy"]

    assert saved["note"] == "z"
    assert saved.get("version") == version
    assert {key: saved[key] for key in OWN_KEYS if key in saved} == own


def test_a_key_both_plugins_declare_leaves_with_the_loaded_one(client):
    service = _with_implementation(SERVER, name="lsquic")
    service.update(request_path="/mine", server_root="/srv", note="z")
    editor = _loaded(_test({"server": service}))

    _open_window(client)
    _pick(client, "Implementation", "quant")
    _save_window(client)
    saved = editor.get_value()[0]["services"]["server"]

    assert saved["implementation"]["name"] == "quant"
    assert "request_path" not in saved
    # lsquic does not declare these.
    assert (saved["server_root"], saved["note"]) == ("/srv", "z")


def test_a_version_block_does_not_reach_another_plugin(client, tmp_path):
    binary = {"dir": "/opt/mine", "name": "./mine"}
    service = {**SERVER, "version": {"server": {"binary": binary}}}
    plain = _test({"server": _with_implementation(SERVER, name="quic_go")})
    editor = _loaded(_test({"server": service}))

    _open_window(client)
    _pick(client, "Implementation", "quic_go")
    _save_window(client)
    [saved] = editor.get_value()

    assert _run_reads(tmp_path, saved)["services"]["server"].get("version") == (
        _run_reads(tmp_path, plain)["services"]["server"].get("version")
    )


def test_a_service_with_an_empty_name_opens_its_own_window(client):
    editor = _loaded(_test({"": {**SERVER, "timeout": 33}}))

    _open_window(client)
    shown = _timeout(client).value
    _save_window(client)
    saved = editor.get_value()[0]["services"]

    assert shown == 33
    assert list(saved) == [""]


@needs_ivy
def test_a_new_service_takes_the_defaults_of_the_plugin_picked_for_it(client):
    editor = _loaded(_test())

    _click(_elements(client, ui.button, label="Add entry")[-1])
    _pick(client, "Protocol", "quic")
    _pick(client, "Service Type", "testers")
    _pick(client, "Implementation", "panther_ivy")
    shown = _elements(client, ui.number, label="Timeout")[-1].value
    # "Add" also adds an execution environment; the window's is the newest.
    _click(_elements(client, ui.button, label="Add")[-1])
    added = editor.get_value()[0]["services"]["panther_ivy_server"]

    assert shown == IVY_TIMEOUT
    assert added["timeout"] == IVY_TIMEOUT
    assert added["environment"]


@pytest.mark.parametrize(
    ("loaded_role", "role", "target"),
    [
        ("client", "server", None),
        ("client", "client", "server"),
        ("peer", "peer", "server"),
        ("peer", "client", "server"),
    ],
)
def test_a_target_is_dropped_only_when_the_service_is_no_client_any_more(
    client, loaded_role, role, target
):
    ivy = copy.deepcopy(IVY)
    ivy["protocol"]["role"] = loaded_role
    editor = _loaded(_test({"server": SERVER, "ivy": ivy}))

    _open_window(client, 1)
    _pick(client, "Role", role)
    _save_window(client)
    protocol = editor.get_value()[0]["services"]["ivy"]["protocol"]

    assert (protocol["role"], protocol.get("target")) == (role, target)


def test_a_window_opens_for_a_service_of_names_the_registry_does_not_list(client):
    service = {
        "implementation": {"name": "my_iut", "type": "iut", "own": 1},
        "protocol": {
            "name": "my_protocol",
            "version": "v0",
            "role": "client",
            "target": "elsewhere",
        },
    }
    editor = _loaded(_test({"mine": service}))
    before = editor.get_value()[0]["services"]

    _open_window(client)
    _save_window(client)

    assert before["mine"]["protocol"]["target"] == "elsewhere"
    assert editor.get_value()[0]["services"] == before


# ── A service the page cannot build ──────────────────────────────────


def _without(service, section, key):
    service = copy.deepcopy(service)
    del service[section][key]
    return service


READ_BY_A_RUN = {
    "no-role": _without(SERVER, "protocol", "role"),
    "no-type": _without(SERVER, "implementation", "type"),
    "null-ports": {**SERVER, "ports": None},
}
REFUSED_BY_A_RUN = {
    "no-protocol": {"implementation": SERVER["implementation"]},
    "null-role": {**SERVER, "protocol": {"name": "quic", "role": None}},
    "bad-timeout": {**SERVER, "timeout": 0},
    "infinite-timeout": {**SERVER, "timeout": math.inf},
    "number-key": {**SERVER, 1: "one"},
    "text": "picoquic",
    "null": None,
}


@pytest.mark.parametrize(
    "service",
    [*READ_BY_A_RUN.values(), *REFUSED_BY_A_RUN.values()],
    ids=[*READ_BY_A_RUN, *REFUSED_BY_A_RUN],
)
def test_a_service_the_page_cannot_build_is_saved_as_loaded_and_named(client, service):
    test = _test({"first": SERVER, "odd": service, "last": SERVER})
    editor = _loaded(test)

    [saved] = editor.get_value()
    named = [text for text in _texts(client) if "cannot build this entry" in text]
    edits = [
        button
        for button in _elements(client, ui.button, icon="edit")
        if "panther-entry-edit-button" in button.classes
    ]

    assert list(saved["services"]) == ["first", "odd", "last"]
    assert saved["services"]["odd"] == service
    assert "odd" in _texts(client)
    assert len(named) == 1
    assert len(edits) == 2


@pytest.mark.parametrize("service", READ_BY_A_RUN.values(), ids=READ_BY_A_RUN)
def test_a_run_reads_an_unbuilt_service_as_it_did(client, tmp_path, service):
    test = _test({"odd": service, "ivy": _without(IVY, "protocol", "target")})
    test["services"]["ivy"]["protocol"]["role"] = "server"
    read = _run_reads(tmp_path, test)

    editor = _loaded(test)
    _open_window(client)
    _save_window(client)
    [saved] = editor.get_value()

    assert _run_reads(tmp_path, saved) == read


def test_a_reason_names_the_field(client):
    _loaded(_test({"odd": READ_BY_A_RUN["no-role"]}))

    [named] = [text for text in _texts(client) if "cannot build this entry" in text]

    assert "protocol.role: Field required" in named


def test_a_kept_service_is_given_back_as_a_copy(client):
    editor = _loaded(_test({"odd": READ_BY_A_RUN["no-role"]}))

    editor.get_value()[0]["services"]["odd"]["protocol"]["name"] = "changed"

    assert editor.get_value()[0]["services"]["odd"] == READ_BY_A_RUN["no-role"]


def test_a_service_added_under_a_removed_ones_name_is_built(client):
    editor = _loaded(_test({"picoquic_server": None}))
    widget = editor._forms[0]._field_bindings["services"].widget

    widget._remove_entry("picoquic_server")
    _click(_elements(client, ui.button, label="Add entry")[-1])
    _pick(client, "Protocol", "quic")
    _pick(client, "Implementation", "picoquic")
    _click(_elements(client, ui.button, label="Add")[-1])
    added = editor.get_value()[0]["services"]["picoquic_server"]

    assert added["implementation"]["name"] == "picoquic"
    assert not any("cannot build" in text for text in _texts(client))


def test_an_unbuilt_service_can_be_removed_and_replaced(client):
    editor = _loaded(_test({"odd": None, "server": SERVER}))
    widget = editor._forms[0]._field_bindings["services"].widget

    widget._open_edit_dialog("odd")
    windows = _elements(client, ui.dialog)
    widget._remove_entry("odd")
    removed = editor.get_value()[0]["services"]
    editor.set_value([_test({"odd": SERVER})])
    reloaded = editor.get_value()[0]["services"]

    assert windows == []
    assert list(removed) == ["server"]
    assert reloaded["odd"]["implementation"]["name"] == "picoquic"
    assert not any("cannot build" in text for text in _texts(client))


@pytest.mark.parametrize(
    ("services", "name", "named"),
    [
        (
            {"odd": {**SERVER, "protocol": {"name": "quic", "role": None}}},
            "QUIC Unknown Communication Test",
            "between picoquic over",
        ),
        (
            {"odd": {**SERVER, "protocol": {"name": "quic", "role": 1}}},
            "QUIC Unknown Communication Test",
            "between picoquic (1) over",
        ),
        (
            {"odd": {**SERVER, "protocol": {"name": 7, "role": "server"}}},
            "7 Server Communication Test",
            "between picoquic (server) over",
        ),
        (
            {"odd": {**SERVER, "implementation": {"name": None, "type": "iut"}}},
            "QUIC Server Communication Test",
            "between odd (server) over",
        ),
        ({1: None}, "Protocol Unknown Communication Test", "between 1 over"),
        (["server"], "", ""),
        ("server", "", ""),
    ],
    ids=[
        "null-role",
        "number-role",
        "number-protocol",
        "null-implementation",
        "number-key",
        "list",
        "text",
    ],
)
def test_the_page_can_name_a_test_of_unbuilt_services(client, services, name, named):
    # The page's sync asks for both texts of a test without them, and a raise
    # there leaves the YAML tab as it was.
    [saved] = _loaded(_test(services, name=None)).get_value()

    description = TestConfig.generate_default_description(saved)

    assert saved["services"] == services
    assert TestConfig.generate_default_name(saved) == name
    assert named in description
    assert bool(description) is bool(named)


@pytest.mark.parametrize("services", [None, ["server"], "server"], ids=str)
def test_services_that_are_no_mapping_stay_as_loaded(client, services):
    test = _test()
    test["services"] = services
    editor = _loaded(test)

    [saved] = editor.get_value()
    named = [text for text in _texts(client) if "no mapping" in text]

    assert saved["services"] == services
    assert len(named) == (0 if services is None else 1)


def test_an_added_service_takes_the_place_of_null_services(client):
    test = _test()
    test["services"] = None
    editor = _loaded(test)
    widget = editor._forms[0]._field_bindings["services"].widget

    widget._entries["server"] = ServiceConfig(**copy.deepcopy(SERVER))
    widget._refresh()
    added = editor.get_value()[0]["services"]
    widget._remove_entry("server")

    assert list(added) == ["server"]
    assert editor.get_value()[0]["services"] == {}


# ── A plugin whose defaults cannot be used ───────────────────────────


@pytest.fixture
def quic_go_class(monkeypatch):
    """Return a function that gives quic_go another config class, or an error."""
    resolver = get_plugin_config_resolver()
    real = resolver.resolve_service_config_class

    def use(config_class):
        def resolve(service_type, protocol, name):
            if name != "quic_go":
                return real(service_type, protocol, name)
            if isinstance(config_class, Exception):
                raise config_class
            return config_class

        monkeypatch.setattr(resolver, "resolve_service_config_class", resolve)

    return use


def _no_file():
    raise RuntimeError("no file")


class RefusedDefault(ServiceConfig):
    """A plugin with a default a service refuses, and one it takes."""

    timeout: Optional[int] = Field(None)
    docker_image: Optional[str] = Field("mine")


class RaisingDefault(ServiceConfig):
    """A plugin with a default that cannot be made, and one that can."""

    environment: Dict[str, str] = Field(default_factory=_no_file)
    docker_image: Optional[str] = Field("mine")


QUIC_GO = {**SERVER, "implementation": {"name": "quic_go", "type": "iut"}}


@pytest.mark.parametrize(
    ("config_class", "image", "told"),
    [
        (RefusedDefault, "mine", "timeout"),
        (RaisingDefault, "mine", "no file"),
        (RuntimeError("no class"), None, "no class"),
    ],
    ids=["refused", "raising", "no-class"],
)
def test_a_service_is_built_without_the_plugin_defaults_that_fail(
    client, warnings, quic_go_class, config_class, image, told
):
    quic_go_class(config_class)

    editor = _loaded(_test({"it": QUIC_GO}))
    told_at_load = list(warnings)
    saved = editor.get_value()[0]["services"]["it"]
    _open_window(client)

    assert not any("cannot build" in text for text in _texts(client))
    assert (saved["timeout"], saved["docker_image"]) == (60, image)
    assert _timeout(client).value == 60
    [warning] = told_at_load
    assert "quic_go" in warning
    assert told in warning


def test_a_service_leaves_a_plugin_whose_class_cannot_be_found(client, quic_go_class):
    quic_go_class(RuntimeError("no class"))
    service = {**QUIC_GO, "version": {"commit": "abc123"}, "note": "z"}
    editor = _loaded(_test({"it": service}))

    _open_window(client)
    _pick(client, "Implementation", "picoquic")
    _save_window(client)
    saved = editor.get_value()[0]["services"]["it"]

    assert (saved["implementation"]["name"], saved["note"]) == ("picoquic", "z")
    assert "version" not in saved


class RefusedVariables(ServiceConfig):
    """A config class whose variables a service refuses."""

    environment: Any = {"RUST_LOG": 5}


@needs_ivy
def test_a_refused_default_does_not_count_as_a_removed_variable(client, quic_go_class):
    quic_go_class(RefusedVariables)
    editor = _loaded(_test({"it": QUIC_GO, "ivy": IVY}))

    _open_window(client)
    _pick_implementation(client, *TESTER)
    _save_window(client)
    saved = editor.get_value()[0]["services"]

    assert saved["it"]["implementation"]["name"] == "panther_ivy"
    assert saved["it"]["environment"] == saved["ivy"]["environment"] != {}


class MountsCertificates(ServiceConfig):
    """A plugin whose default does not go with a volume on /opt/certs."""

    generate_new_certificates: bool = Field(True)


def test_a_service_its_plugins_defaults_do_not_go_with_is_built(
    client, warnings, quic_go_class
):
    quic_go_class(MountsCertificates)
    volumes = ["/tmp/mine:/opt/certs"]

    editor = _loaded(_test({"it": {**QUIC_GO, "volumes": volumes}}))
    saved = editor.get_value()[0]["services"]["it"]

    assert saved["volumes"] == volumes
    assert saved["generate_new_certificates"] is False
    [warning] = warnings
    assert "quic_go" in warning


def test_the_loaded_plugin_picked_again_sets_no_default_that_failed(
    client, quic_go_class
):
    quic_go_class(MountsCertificates)
    volumes = ["/tmp/mine:/opt/certs"]
    editor = _loaded(_test({"it": {**QUIC_GO, "volumes": volumes}}))

    _open_window(client)
    _timeout(client).set_value(45)
    _pick(client, "Implementation", "picoquic")
    _pick(client, "Implementation", "quic_go")
    _save_window(client)
    saved = editor.get_value()[0]["services"]["it"]

    # The typed time limit says that the window's save was not refused.
    assert (saved["implementation"]["name"], saved["timeout"]) == ("quic_go", 45)
    assert saved["generate_new_certificates"] is False


def test_a_version_block_stays_with_a_plugin_that_does_not_declare_it(
    client, quic_go_class
):
    quic_go_class(RefusedDefault)
    editor = _loaded(_test({"it": {**QUIC_GO, "version": {"commit": "abc123"}}}))

    _open_window(client)
    _pick(client, "Implementation", "picoquic")
    _save_window(client)
    saved = editor.get_value()[0]["services"]["it"]

    assert saved["implementation"]["name"] == "picoquic"
    assert "version" not in saved


class OwnNetwork(ServiceConfig):
    """A plugin whose default for a section is a model."""

    network: Optional[NetworkConfig] = Field(
        default_factory=lambda: NetworkConfig(port=5555)
    )


def test_a_section_a_plugin_sets_follows_the_picked_implementation(
    client, quic_go_class
):
    quic_go_class(OwnNetwork)
    editor = _loaded(_test({"it": SERVER}))
    networks = []

    for name in ("quic_go", "picoquic"):
        _open_window(client)
        _pick(client, "Implementation", name)
        _save_window(client)
        networks.append(editor.get_value()[0]["services"]["it"]["network"])

    assert networks[0]["port"] == 5555
    assert networks[1] is None


class FreeForm(BaseModel):
    """A model with a declared field that takes any mapping."""

    free: Dict[Any, Any]


@pytest.mark.parametrize(
    "free",
    [
        {"a": math.inf, "b": [1, math.inf]},
        {1: 5, "1": 6, "z": math.inf, "y": None},
    ],
    ids=["text-keys", "keys-of-one-text"],
)
def test_no_number_of_a_declared_mapping_lands_under_another_key(free):
    assert dict_list_widgets.dump_as_loaded(FreeForm(free=free)) == {"free": free}


# ── What the page logs while it is open ──────────────────────────────


@pytest.fixture
def refusals(monkeypatch):
    """Return the list the forms' refusals are added to, as text."""
    texts = []
    logger = MagicMock()
    logger.warning = lambda text, *args, **_: texts.append(text % args)
    monkeypatch.setattr(pydantic_form, "logger", logger)
    return texts


def test_a_refusal_that_comes_back_is_logged_again(client, refusals):
    editor = _loaded(_test())

    for value in (0, 0, 5, 5, 0):
        editor.update_form_field(0, "timeout", value)
        editor.get_value()

    [first, second] = refusals
    assert first == second
    assert "timeout" in first


def test_a_refusal_is_logged_once_until_its_text_changes(client, refusals):
    editor = _loaded(_test({"odd": READ_BY_A_RUN["no-role"], "server": SERVER}))

    for _ in range(3):
        editor.get_value()
    first = list(refusals)
    editor.update_form_field(0, "timeout", 0)
    for _ in range(3):
        editor.get_value()

    assert len(first) == 1
    assert "role" in first[0]
    assert len(refusals) == 2


# ── Execution environments ───────────────────────────────────────────


def test_only_the_key_that_is_no_text_leaves_an_entry(client, warnings):
    entry = {"type": "memcheck", "leak_check": "full", True: "b", 1.5: "c"}

    editor = _loaded(_test(execution_environment=[entry]))
    [saved] = editor.get_value()[0]["execution_environment"]

    assert saved["type"] == "memcheck"
    assert saved["leak_check"] == "full"
    assert all(isinstance(key, str) for key in saved)
    assert warnings == [
        "Left out of an entry of execution_environment each key that is not text: "
        "True, 1.5"
    ]


def test_an_entry_that_is_no_mapping_is_kept_with_a_warning(client, warnings):
    entries = ["memcheck", {"type": "strace"}]

    editor = _loaded(_test(execution_environment=entries))
    first, second = editor.get_value()[0]["execution_environment"]

    assert first == "memcheck"
    assert second["type"] == "strace"
    assert warnings == [
        "Failed to parse execution_environment list item; it is kept as loaded"
    ]


class HidesAField(ExecutionEnvironmentConfig):
    """An execution environment with a field its dump leaves out."""

    type: str = Field("memcheck")
    hidden: str = Field("default", exclude=True)
    shown: Optional[int] = Field(None)


def test_an_entry_that_gives_a_field_left_out_of_dumps_opens(client):
    info = get_plugin_form_info("memcheck")
    with patch(
        "panther.webapp.components.forms.plugin_forms.get_plugin_form_info",
        return_value=dataclasses.replace(info, config_model=HidesAField),
    ):
        PydanticForm(
            ExecutionEnvironmentConfig,
            instance={"type": "memcheck", "hidden": "mine", "shown": 4},
        )

    assert _elements(client, ui.input, label="Hidden")[-1].value == "mine"
    assert _elements(client, ui.number, label="Shown")[-1].value == 4


# ── Infinity ─────────────────────────────────────────────────────────

MULTIPLIER = "deploy_timeout_debug_multiplier"


def test_an_infinity_a_run_loads_is_kept(client, tmp_path):
    test = _test(network_environment={"type": "docker_compose", MULTIPLIER: math.inf})
    read = _run_reads(tmp_path, test)["network_environment"]

    [saved] = _loaded(test).get_value()
    again = _run_reads(tmp_path, saved)["network_environment"]

    assert read[MULTIPLIER] == math.inf
    assert again == read
    assert "inf, as loaded" in _texts(client)
    assert not any("refused" in text for text in _texts(client))


def test_an_infinity_in_an_undeclared_key_is_kept(client):
    # JSON mode writes None for it, at any depth.
    own = {"limits": [1, math.inf], "name": None}
    test = _test({"server": {**SERVER, "own": own}}, own=own)
    test["execution_environment"] = [{"type": "strace", "own": own}]
    editor = _loaded(test)

    [plain] = editor.get_value()
    _open_window(client)
    _save_window(client)
    [windowed] = editor.get_value()

    for saved in (plain, windowed):
        assert saved["own"] == own
        assert saved["services"]["server"]["own"] == own
        assert saved["execution_environment"][0]["own"] == own


@pytest.mark.parametrize("value", [math.inf, -math.inf, math.nan], ids=str)
def test_a_wait_a_run_refuses_is_kept_and_named(client, tmp_path, value):
    test = _test(steps={"wait": value, "post_commands": ["true"]})

    [saved] = _loaded(test).get_value()
    named = [text for text in _texts(client) if "is refused" in text]

    assert str(saved["steps"]["wait"]) == str(value)
    assert saved["steps"]["post_commands"] == ["true"]
    assert len(named) == 1
    assert named[0].startswith(f"{value} is refused: ")
    with pytest.raises(ValueError, match="wait"):
        _run_reads(tmp_path, saved)


@pytest.mark.parametrize("load", ["opened", "set"])
def test_a_number_typed_over_infinity_is_saved(client, load):
    if load == "opened":
        form = PydanticForm(TestConfig, instance={"timeout": math.inf})
    else:
        form = PydanticForm(TestConfig)
        form.set_value({"timeout": math.inf})
    timeout = _elements(client, ui.number, label="Timeout")[-1]
    before, shown = form.get_field_value("timeout"), timeout.value

    timeout.set_value(5)
    typed = form.get_field_value("timeout")
    noted = [text for text in _texts(client) if "refused" in text]
    timeout.set_value(None)

    assert (before, shown) == (math.inf, None)
    assert typed == 5
    assert noted == []
    assert form.get_field_value("timeout") is None


def test_a_second_load_replaces_infinity(client):
    form = PydanticForm(TestConfig)
    form.set_value({"timeout": math.inf})

    form.set_value({"timeout": None})

    assert form.get_field_value("timeout") is None
    assert not any("inf" in text for text in _texts(client))


# ── The network type picked again ────────────────────────────────────


@pytest.mark.parametrize("typed", [False, True], ids=["untouched", "typed-over"])
def test_the_loaded_network_type_picked_again_brings_its_fields_back(
    client, tmp_path, typed
):
    network = {
        "type": "shadow_ns",
        "network": {"latency": 25},
        "hosts": {"client": {"start_time": "9s"}},
        "experimental": {"strace_logging_mode": "detailed"},
    }
    test = _test(network_environment=network)
    read = _run_reads(tmp_path, test)["network_environment"]
    editor = _loaded(test)
    if typed:
        _elements(client, ui.number, label="Latency")[-1].set_value(77)

    _pick(client, "Type", "docker_compose")
    other = editor.get_value()[0]["network_environment"]
    _pick(client, "Type", "shadow_ns")
    [saved] = editor.get_value()

    assert other["type"] == "docker_compose"
    assert "hosts" not in other
    assert read["network"]["latency"] == 25
    assert _run_reads(tmp_path, saved)["network_environment"] == read
