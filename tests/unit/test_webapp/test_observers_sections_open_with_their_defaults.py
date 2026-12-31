"""The config builder opens each Observers section with its model's default.

A file that names no observers runs with logger, metrics, storage and experiment
on and command_audit off. The page shows and saves the same for every section
the loaded file does not name. A section the file names keeps what the file
says, and one it sets to null stays off. The other panels do not open with the
defaults a function builds, so the logging section saves no level per feature.

The tests render the real page, load a config with its Load Config File dialog
and read what the page's own form sync then writes into the YAML tab.
"""

from unittest.mock import MagicMock

import pytest
import yaml
from nicegui import ui

from panther.config.core.models.observer import ObserversConfig
from panther.webapp.components.forms.pydantic_form import PydanticForm
from panther.webapp.pages import config_builder
from panther.webapp.services.config_service import ConfigService

SECTIONS = ["logger", "metrics", "storage", "experiment", "command_audit"]
#: The sections of a file that names none.
ON_BY_DEFAULT = ["logger", "metrics", "storage", "experiment"]


@pytest.fixture
def client(render_client):
    with render_client("/observers-sections") as rendered:
        yield rendered


@pytest.fixture
def load(client, monkeypatch):
    """Return a function that loads a config into a new page and saves the page.

    The function returns the config of the page's YAML tab.  Without a config
    it loads none.
    """
    button = MagicMock(wraps=ui.button)
    timer = MagicMock()
    monkeypatch.setattr(ui, "button", button)
    monkeypatch.setattr(ui, "timer", timer)

    def click(label):
        for call in reversed(button.call_args_list):
            if call.args and call.args[0] == label:
                return call.kwargs["on_click"]()
        raise AssertionError(f"no {label!r} button")

    def load_into_a_new_page(config=None):
        monkeypatch.setattr(ConfigService, "load_config", lambda self, path: config)
        config_builder.content()
        [sync] = [c.args[1] for c in timer.call_args_list if not c.kwargs]
        if config is not None:
            click("Load Config File")
            [path] = [
                element
                for element in client.elements.values()
                if isinstance(element, ui.input)
                and element.props.get("label") == "Or enter file path"
            ]
            path.value = "loaded.yaml"
            click("Load")
            # The first sync after a load leaves the loaded text as it is.
            sync()
        sync()
        [editor] = [
            element
            for element in client.elements.values()
            if isinstance(element, ui.codemirror)
        ]
        return yaml.safe_load(editor.value)

    return load_into_a_new_page


def _enabled(observers):
    """Return the names of the observers a run of the saved section starts."""
    return list(ObserversConfig(**observers).get_enabled_observers())


def _switched_on(client):
    """Return the sections whose switch the page shows on."""
    switches = {
        element.text: element.value
        for element in client.layout.descendants()
        if isinstance(element, ui.switch)
    }
    return [
        name
        for name in SECTIONS
        if switches[f"Enable {name.replace('_', ' ').title()}"]
    ]


def test_the_sections_on_by_default_are_the_models():
    assert list(ObserversConfig().get_enabled_observers()) == ON_BY_DEFAULT


@pytest.mark.parametrize(
    "config",
    [None, {"observers": {}}, {"observers": None}, {"logging": {"level": "DEBUG"}}],
    ids=["new-page", "empty", "null", "another-section"],
)
def test_a_file_that_names_no_observer_keeps_the_default_ones(client, load, config):
    observers = load(config)["observers"]

    assert _enabled(observers) == ON_BY_DEFAULT
    assert observers["command_audit"] is None
    assert _switched_on(client) == ON_BY_DEFAULT


@pytest.mark.parametrize("name", ON_BY_DEFAULT)
def test_a_section_the_file_does_not_name_is_saved_with_its_defaults(load, name):
    default = ObserversConfig().model_dump(mode="json")[name]

    saved = load()["observers"][name]

    assert saved == default


def test_a_file_that_names_one_observer_keeps_the_others(client, load):
    config = {"observers": {"logger": {"log_level": "DEBUG"}}}

    observers = load(config)["observers"]

    assert observers["logger"]["log_level"] == "DEBUG"
    assert _enabled(observers) == ON_BY_DEFAULT
    assert _switched_on(client) == ON_BY_DEFAULT


@pytest.mark.parametrize("name", SECTIONS)
def test_a_section_saved_as_null_stays_off(client, load, name):
    observers = load({"observers": {name: None}})["observers"]

    others = [section for section in ON_BY_DEFAULT if section != name]
    assert observers[name] is None
    assert _enabled(observers) == others
    assert _switched_on(client) == others


def test_a_file_saved_with_every_section_null_keeps_them_off(client, load):
    config = {"observers": dict.fromkeys(SECTIONS)}

    observers = load(config)["observers"]

    assert observers == dict.fromkeys(SECTIONS)
    assert _switched_on(client) == []


def test_a_file_that_turns_the_command_audit_on_keeps_it_on(client, load):
    config = {"observers": {"command_audit": {"enabled": True}}}

    observers = load(config)["observers"]

    assert observers["command_audit"] == {"enabled": True}
    assert _switched_on(client) == SECTIONS


def test_a_section_the_file_disables_stays_disabled(load):
    config = {"observers": {"storage": {"enabled": False}}}

    observers = load(config)["observers"]

    assert observers["storage"]["enabled"] is False
    assert _enabled(observers) == ["logger", "metrics", "experiment"]


def test_the_logging_section_saves_no_level_per_feature(load):
    logging = load()["logging"]

    assert set(logging["feature_levels"].values()) == {None}


def test_a_form_that_does_not_ask_for_built_defaults_opens_without_them(client):
    form = PydanticForm(ObserversConfig)

    assert form.get_value() == dict.fromkeys(SECTIONS)
