"""A loaded config's top-level keys that no form panel models survive the form sync.

The Config Builder rebuilds its YAML tab from the form panels every second.
A top-level key no panel models (``features:``, say) used to leave the YAML
one tick after a load, and a later Save wrote the file without it.  Each of
the three loaders (Import YAML, Load Config File and the load after a
topology click) now keeps the parsed dict, and the sync merges that dict's
unmodelled keys under the forms' config through ``keep_unmodelled_keys``.
A load whose form population fails writes neither the failed file into the
YAML tab nor its keys into the kept keys; the next tick syncs the forms as the
failed load left them.  A failed Import toasts its error and keeps its dialog
open, and the topology load writes the YAML tab and the kept keys before it
opens the test's panel.

Save checks the YAML tab with Import's check (``validate_yaml``) and writes
nothing that check refuses: a config whose test list was emptied, replaced
by a load without tests or typed as an empty list, a test entry that is not
a mapping, a YAML tab that is not a mapping or not valid YAML, or a bad log
level, gives an error toast and keeps the Save dialog open; so does a YAML
tab emptied after the dialog opened, even to None.
A null metadata is saved with its ``modified_at`` stamp; any other metadata
that is not a mapping, a falsy one included, is refused with a toast and
keeps the dialog open too.  Import refuses such a metadata and such a test
entry the same way, and changes neither the forms nor the YAML tab.  A
loaded test whose name is not a string keeps the sync going.

Export YAML stamps the same way: a null or absent metadata goes out as a
mapping holding only ``modified_at``, and any other metadata that is not a
mapping goes out as written, unstamped, with two warnings: one for the
missing stamp and one because Import would refuse it.  Export and Save
replace a ``modified_at`` stamp the metadata already holds.  A config
Import's check refuses is downloaded all the same, with a warning naming
the reason; YAML that does not parse goes out as written with one warning.

A value the YAML parser raises a plain ``ValueError`` for, such as a date
that does not exist, counts as invalid YAML: Save, Import and Validate give
an error toast, Export its warning, and the check on every edit only logs it.

A page whose Metadata panel or Test editor fails to build keeps working and
shows the panel's error card.  A loaded metadata or test list then stays in
the YAML tab and in Save, whichever of the three loaders loaded it: with no
panel built for it, it counts as a key no panel models.

A page that finds no default template for its YAML tab shows an error card
there; its forms and buttons are built, and a load still fills the forms.

The helper is tested with the real ``ConfigService``; the page tests render
the real page with NiceGUI's ``ui`` replaced by mocks, stand-in form panels
that keep real dicts, and the real ``YamlEditor`` over a stand-in CodeMirror
widget, then tick the real one-second sync.
"""

import copy
import importlib
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, create_autospec

import pytest
import yaml
from pydantic import BaseModel

CONFIG_PATH = "experiment-config/base/loaded.yaml"
SAVE_PATH = "experiment-config/base/saved.yaml"
OLD_STAMP = "2020-01-01T00:00:00+00:00"
LOADED = {
    "logging": {"level": "DEBUG"},
    "tests": [
        {
            "name": "picoquic pair",
            "description": "a server and a client",
            "network_environment": {"type": "docker_compose"},
        }
    ],
    "features": {"user_mapping": {"enabled": True, "uid": 1000}},
}
OTHER = {
    "logging": {"level": "INFO"},
    "tests": [
        {
            "name": "quic pair",
            "description": "another server and client",
            "network_environment": {"type": "docker_compose"},
        }
    ],
    "metadata": {"name": "other"},
    "extra": {"kept": True},
}
MODELLED = {"logging", "docker", "tests", "metadata"}


@pytest.fixture
def svc():
    """Return a real ConfigService, imported after any test that reloads panther."""
    module = importlib.import_module("panther.webapp.services.config_service")
    return module.ConfigService()


@pytest.fixture
def keep():
    """Return the page's keep_unmodelled_keys from the module now in sys.modules."""
    return importlib.import_module(
        "panther.webapp.pages.config_builder"
    ).keep_unmodelled_keys


def test_a_key_no_panel_models_is_kept(svc, keep):
    """An unmodelled top-level key of the loaded config joins the forms' config."""
    forms = {"logging": {"level": "INFO"}, "tests": [{"name": "t"}]}

    result = keep(svc, LOADED, forms, MODELLED)

    assert result["features"] == LOADED["features"]
    assert result["logging"] == {"level": "INFO"}
    assert result["tests"] == [{"name": "t"}]


def test_a_section_cleared_in_a_form_stays_gone(svc, keep):
    """A modelled section the forms no longer produce is not taken from the load."""
    forms = {"tests": [{"name": "t"}]}

    result = keep(svc, LOADED, forms, MODELLED)

    assert "logging" not in result
    assert set(result) == {"features", "tests"}


def test_the_merge_never_reaches_into_a_modelled_section(svc, keep):
    """A modelled section comes from the forms whole, never merged with the load."""
    loaded = {"logging": {"level": "DEBUG", "file_logging": True}}
    forms = {"logging": {"level": "INFO"}}

    result = keep(svc, loaded, forms, MODELLED)

    assert result == {"logging": {"level": "INFO"}}


def test_nothing_loaded_gives_the_forms_config_unchanged(svc, keep):
    """With nothing loaded, the sync's YAML is the forms' YAML, byte for byte."""
    forms = {"logging": {"level": "INFO"}, "tests": [{"name": "t"}], "metadata": {}}

    result = keep(svc, None, forms, MODELLED)

    assert yaml.dump(result, sort_keys=False) == yaml.dump(forms, sort_keys=False)


def test_unmodelled_keys_come_first_and_no_input_changes(svc, keep):
    """The loaded keys lead the result, and neither input dict is changed."""
    loaded = copy.deepcopy(LOADED)
    forms = {"logging": {"level": "INFO"}, "metadata": {"name": "m"}}
    forms_before = copy.deepcopy(forms)

    result = keep(svc, loaded, forms, MODELLED)
    result["features"]["user_mapping"]["uid"] = 0

    assert list(result) == ["features", "logging", "metadata"]
    assert loaded == LOADED
    assert forms == forms_before


def test_a_form_section_missing_from_the_modelled_keys_is_never_merged(svc, keep):
    """A section the forms produce comes from the forms whole, whatever the set says.

    A loaded sub-key the user removed in the form does not come back, even
    when the caller's modelled keys leave that section out.
    """
    loaded = {"logging": {"level": "DEBUG", "file_logging": True}, "extra": 1}
    forms = {"logging": {"level": "INFO"}}

    result = keep(svc, loaded, forms, {"tests", "metadata"})

    assert result == {"extra": 1, "logging": {"level": "INFO"}}


class _Form:
    """Stand-in for a panel's ``PydanticForm``: keeps the dict a user sees."""

    def __init__(self):
        self.value = {}
        self.refuse = False

    def set_value(self, value):
        if self.refuse:
            raise ValueError("the panel refused the value")
        self.value = copy.deepcopy(value)

    def get_value(self):
        return copy.deepcopy(self.value)

    def forget_undeclared(self):
        """Nothing here is hidden from the user."""

    def open_to_notes(self):
        """No value here has a line about it."""


class _TestList:
    """Stand-in for ``TestListEditor``: keeps the list of test dicts."""

    def __init__(self):
        self.value = []
        self.refuse_open = False

    def set_value(self, tests, open_index=None):
        self.value = copy.deepcopy(tests)

    def get_value(self):
        return copy.deepcopy(self.value)

    def update_form_field(self, index, name, value):
        self.value[index][name] = value

    def open_test(self, index):
        if self.refuse_open:
            raise RuntimeError("the test panel did not open")


class _CodeMirror:
    """Stand-in for ``ui.codemirror``: keeps the text and the change callback."""

    def __init__(self, value="", **_kwargs):
        self.value = value
        self.changed = None

    def classes(self, *_args):
        return self

    def style(self, *_args):
        return self

    def on_value_change(self, callback):
        self.changed = callback
        return self


def _on_click(page_ui, label):
    """Return the click handler of the last button labelled *label*.

    Each Load Config File, Import YAML or Save Config File click opens a new
    dialog with its own Load, Import or Save button, so the last one is the
    open dialog's.
    """
    for call in reversed(page_ui.button.call_args_list):
        if call.args and call.args[0] == label:
            return call.kwargs["on_click"]
    raise AssertionError(f"no {label!r} button")


@pytest.fixture
def builder(monkeypatch, connect_browser):
    """Render the Config Builder over stand-in panels and a recording service."""
    # Imported here, not at file top, so the page and its editor are the
    # modules now in sys.modules even after a test that reloads panther.
    page = importlib.import_module("panther.webapp.pages.config_builder")
    editor_module = importlib.import_module(
        "panther.webapp.components.forms.yaml_editor"
    )
    service_module = importlib.import_module("panther.webapp.services.config_service")
    boundary_module = importlib.import_module(
        "panther.webapp.components.status.error_boundary"
    )
    # Kept before the mock replaces it, for a page whose panel fails to build.
    real_boundary = boundary_module.error_boundary
    saved = []
    panels = {}
    editors = []
    test_lists = []
    to_load = {"config": LOADED}
    failing = {"metadata": False, "test_editor": False, "default_yaml": False}

    class _Service(service_module.ConfigService):
        """The real service, with its file I/O replaced."""

        def get_default_yaml(self):
            if failing["default_yaml"]:
                raise FileNotFoundError("No default config found")
            return "tests: []\n"

        def list_configs(self, directory=None):
            return []

        def load_config(self, path):
            return copy.deepcopy(to_load["config"])

        def save_config(self, path, data):
            saved.append((path, copy.deepcopy(data)))

    def make_panel(_model, *, title, **_kwargs):
        if title == "Experiment Metadata" and failing["metadata"]:
            raise RuntimeError("the Metadata panel failed to build")
        panels[title] = SimpleNamespace(form=_Form())
        return panels[title]

    def make_codemirror(value="", **kwargs):
        editors.append(_CodeMirror(value, **kwargs))
        return editors[-1]

    def make_test_list():
        if failing["test_editor"]:
            raise RuntimeError("the Test editor failed to build")
        test_lists.append(_TestList())
        return test_lists[-1]

    page_ui = MagicMock()
    editor_ui = MagicMock()
    editor_ui.codemirror = make_codemirror
    storage = {}
    notify_error = MagicMock()
    notify_warning = MagicMock()
    # The page of the address that a click opens; its browser connects at once.
    client = page_ui.context.client
    client.request.query_params = {"source": "topology"}
    client.on_connect = lambda handler: connect_browser(client, handler)
    monkeypatch.setattr(page, "ui", page_ui)
    # The real helpers call NiceGUI's ui.notify, which can raise outside a page,
    # depending on the tests that ran before this one.  No test here reads the
    # success toasts, so their stand-in at least keeps the helper's signature.
    monkeypatch.setattr(page, "notify_success", create_autospec(page.notify_success))
    monkeypatch.setattr(page, "notify_error", notify_error)
    monkeypatch.setattr(page, "notify_warning", notify_warning)
    monkeypatch.setattr(page, "ConfigService", _Service)
    monkeypatch.setattr(editor_module, "ui", editor_ui)
    monkeypatch.setattr(
        "nicegui.app", SimpleNamespace(storage=SimpleNamespace(tab=storage))
    )
    # Patched on their defining modules: each package re-exports a function
    # named like its module, so a dotted target would resolve to the function.
    monkeypatch.setattr(
        importlib.import_module("panther.webapp.components.forms.config_form_panel"),
        "config_form_panel",
        make_panel,
    )
    monkeypatch.setattr(
        importlib.import_module("panther.webapp.components.forms.test_list_editor"),
        "TestListEditor",
        make_test_list,
    )
    monkeypatch.setattr(boundary_module, "error_boundary", MagicMock())

    def fail_to_build(*, metadata=False, test_editor=False, default_yaml=False):
        """Make a panel or the YAML editor's default text raise as the page is built.

        The real ``error_boundary`` replaces the mock, which does not swallow
        an exception, and draws its error card through the page's ``ui`` mock.
        Call it before ``content()``.
        """
        failing.update(
            metadata=metadata, test_editor=test_editor, default_yaml=default_yaml
        )
        monkeypatch.setattr(boundary_module, "error_boundary", real_boundary)
        monkeypatch.setattr(boundary_module, "ui", page_ui)

    def downloads():
        """Return the text of each file the page pushed to the browser."""
        files = []
        for call in page_ui.download.call_args_list:
            content, filename = call.args
            assert filename == "panther_config.yaml"
            files.append(content.decode())
        return files

    def sync():
        ticks = [
            call.args[1]
            for call in page_ui.timer.call_args_list
            if call.args and call.args[0] == 1.0 and not call.kwargs.get("once")
        ]
        assert len(ticks) == 1
        ticks[0]()

    def yaml_tab():
        return yaml.safe_load(editors[-1].value)

    return SimpleNamespace(
        page=page,
        ui=page_ui,
        storage=storage,
        panels=panels,
        test_lists=test_lists,
        to_load=to_load,
        saved=saved,
        sync=sync,
        yaml_tab=yaml_tab,
        editor=lambda: editors[-1],
        notify_error=notify_error,
        notify_warning=notify_warning,
        fail_to_build=fail_to_build,
        downloads=downloads,
        dialog=page_ui.dialog.return_value.__enter__.return_value,
    )


def _load_config_file(builder, config=LOADED):
    builder.to_load["config"] = config
    _on_click(builder.ui, "Load Config File")()
    builder.ui.input.return_value.classes.return_value.value = CONFIG_PATH
    _on_click(builder.ui, "Load")()


def _import_text(builder, text):
    _on_click(builder.ui, "Import YAML")()
    textarea = builder.ui.textarea.return_value.classes.return_value.props.return_value
    textarea.value = text
    _on_click(builder.ui, "Import")()


def _import_yaml(builder, config=LOADED):
    _import_text(builder, yaml.dump(config, sort_keys=False))


def _topology_click(builder, config=LOADED):
    builder.to_load["config"] = config
    deferred = [
        call.args[1]
        for call in builder.ui.timer.call_args_list
        if call.kwargs.get("once")
    ]
    assert len(deferred) == 1
    deferred[0]()


def _click_save(builder):
    _on_click(builder.ui, "Save Config File")()
    builder.ui.input.return_value.classes.return_value.value = SAVE_PATH
    _on_click(builder.ui, "Save")()


def _save(builder):
    """Click Save, then check that one file was written and the dialog closed."""
    closed = builder.dialog.close.call_count
    _click_save(builder)
    assert len(builder.saved) == 1
    assert builder.dialog.close.call_count == closed + 1
    return builder.saved[0][1]


def _refused_save(builder):
    """Click Save, then check that nothing was written and the dialog stayed open.

    The fixture's dialog mock is one object shared by every dialog, and a
    Load closes it: only the closes during this Save count.
    """
    closed = builder.dialog.close.call_count
    _click_save(builder)
    assert builder.saved == []
    assert builder.dialog.close.call_count == closed


def _click_export(builder):
    """Click Export YAML and return the text of each file it downloaded."""
    _on_click(builder.ui, "Export YAML")()
    return builder.downloads()


def _labels(builder):
    """Return the text of every label the page drew."""
    return [args[0] for args, _kwargs in builder.ui.label.call_args_list if args]


LOADERS = pytest.mark.parametrize(
    "load", [_load_config_file, _import_yaml], ids=["load-config-file", "import-yaml"]
)


@LOADERS
def test_an_unmodelled_key_survives_the_sync(builder, load):
    """After Load or Import, ticks of the sync keep features: in the YAML tab."""
    builder.page.content()
    load(builder)
    builder.sync()  # the tick right after a load is skipped
    builder.sync()

    assert builder.yaml_tab()["features"] == LOADED["features"]
    assert builder.yaml_tab()["logging"] == {"level": "DEBUG"}


@LOADERS
def test_a_save_after_the_sync_writes_the_unmodelled_key(builder, load):
    """After Load or Import and ticks of the sync, Save writes features: to the file."""
    builder.page.content()
    load(builder)
    builder.sync()
    builder.sync()

    saved = _save(builder)

    assert saved["features"] == LOADED["features"]
    assert saved["logging"] == {"level": "DEBUG"}


def test_the_success_toasts_of_these_tests_never_reach_nicegui(builder, monkeypatch):
    """Load, Import and Save toast through stand-ins, whatever test ran before.

    The real toast needs a NiceGUI client, and whether it finds one depends on
    the tests that ran earlier in the same process.
    """
    nicegui_ui = MagicMock()
    monkeypatch.setattr(
        importlib.import_module("panther.webapp.components.status.notifications"),
        "ui",
        nicegui_ui,
    )
    builder.page.content()
    _load_config_file(builder)
    _import_yaml(builder)
    _save(builder)

    builder.notify_error.assert_not_called()
    assert nicegui_ui.mock_calls == []


def test_an_unmodelled_key_survives_a_topology_load(builder):
    """The load after a topology click also keeps features: through the sync."""
    builder.storage["topology_nav"] = {
        "timestamp": time.time(),
        "source": "topology",
        "config_path": CONFIG_PATH,
        "test_index": "0",
        "service_id": "server",
        "service_name": "server",
    }
    builder.page.content()
    _topology_click(builder)
    builder.sync()
    builder.sync()

    assert builder.yaml_tab()["features"] == LOADED["features"]


def test_a_section_cleared_in_its_panel_leaves_the_yaml(builder):
    """Clearing the Logging panel after a load drops logging:, keeps features:.

    The panel is cleared through the stand-in form, which a real
    ``PydanticForm`` cannot do: it always yields its section.  The section a
    user can really clear is an emptied test list.
    """
    builder.page.content()
    _load_config_file(builder)
    builder.sync()
    builder.panels["Logging"].form.set_value({})
    builder.sync()

    assert "logging" not in builder.yaml_tab()
    assert builder.yaml_tab()["features"] == LOADED["features"]


@pytest.mark.parametrize(
    "first, second",
    [(_load_config_file, _import_yaml), (_import_yaml, _load_config_file)],
    ids=["load-then-import", "import-then-load"],
)
def test_a_second_load_replaces_the_first_loads_keys(builder, first, second):
    """After a second Load or Import, only the second config's keys are kept."""
    builder.page.content()
    first(builder, OTHER)
    builder.sync()
    builder.sync()
    assert builder.yaml_tab()["extra"] == OTHER["extra"]

    second(builder, LOADED)
    builder.sync()
    builder.sync()

    assert builder.yaml_tab()["features"] == LOADED["features"]
    assert "extra" not in builder.yaml_tab()
    assert "extra" not in _save(builder)


def _fail_by_import(builder, config):
    closed = builder.dialog.close.call_count
    _import_yaml(builder, config)
    builder.notify_error.assert_called_with("Error: the panel refused the value")
    assert builder.dialog.close.call_count == closed


@pytest.mark.parametrize(
    "failing_load",
    [_load_config_file, _fail_by_import, _topology_click],
    ids=["load-config-file", "import-yaml", "topology"],
)
def test_a_load_that_fails_keeps_the_previous_loads_keys(builder, failing_load):
    """A load whose form population raises leaves the last good load's keys kept.

    The Metadata panel, populated last, refuses the second config; a form
    change afterwards rebuilds the YAML, which keeps features: from the first
    load and takes nothing unmodelled from the failed one.
    """
    builder.storage["topology_nav"] = {
        "timestamp": time.time(),
        "source": "topology",
        "config_path": CONFIG_PATH,
        "test_index": "0",
        "service_id": "server",
        "service_name": "server",
    }
    builder.page.content()
    _load_config_file(builder, LOADED)
    builder.sync()
    builder.sync()

    builder.panels["Experiment Metadata"].form.refuse = True
    failing_load(builder, OTHER)
    builder.panels["Logging"].form.set_value({"level": "WARNING"})
    builder.sync()
    builder.sync()

    assert builder.yaml_tab()["features"] == LOADED["features"]
    assert "extra" not in builder.yaml_tab()
    saved = _save(builder)
    assert saved["features"] == LOADED["features"]
    assert "extra" not in saved


@pytest.mark.parametrize(
    "failing_load",
    [_load_config_file, _fail_by_import, _topology_click],
    ids=["load-config-file", "import-yaml", "topology"],
)
def test_a_load_that_fails_does_not_write_the_yaml_tab_until_the_next_tick(
    builder, failing_load
):
    """A load whose form population raises does not write the YAML editor.

    Right after the failed load, before any tick of the sync, the YAML tab and
    Save still hold the last good load, not the refused file's text.  The next
    tick syncs the forms as the failed load left them: the panels filled
    before the refusal hold the refused file's values, the refusing panel its
    old ones, and the kept keys are still the last good load's.
    """
    builder.storage["topology_nav"] = {
        "timestamp": time.time(),
        "source": "topology",
        "config_path": CONFIG_PATH,
        "test_index": "0",
        "service_id": "server",
        "service_name": "server",
    }
    builder.page.content()
    _load_config_file(builder, LOADED)
    builder.sync()
    before = builder.yaml_tab()

    builder.panels["Experiment Metadata"].form.refuse = True
    failing_load(builder, OTHER)

    assert builder.yaml_tab() == before
    # Save stamps metadata.modified_at; everything else is the YAML tab's.
    saved = _save(builder)
    assert {k: v for k, v in saved.items() if k != "metadata"} == {
        k: v for k, v in before.items() if k != "metadata"
    }

    builder.sync()

    after_tick = builder.yaml_tab()
    assert after_tick["logging"] == OTHER["logging"]
    assert after_tick["tests"] == OTHER["tests"]
    # The Metadata panel refused the file: it still holds the page's prefill.
    assert after_tick["metadata"] == builder.panels["Experiment Metadata"].form.value
    assert after_tick["metadata"] != OTHER["metadata"]
    assert after_tick["features"] == LOADED["features"]
    assert "extra" not in after_tick


def test_a_failed_import_toasts_its_error_and_keeps_the_dialog_open(builder):
    """A pasted config a panel refuses gives an error toast; the dialog stays."""
    builder.page.content()
    builder.panels["Experiment Metadata"].form.refuse = True

    _fail_by_import(builder, OTHER)

    builder.notify_error.assert_called_once_with("Error: the panel refused the value")
    builder.dialog.close.assert_not_called()


def test_a_topology_load_whose_test_panel_fails_to_open_mixes_no_two_files(builder):
    """The YAML tab and the kept keys are written before the test panel opens.

    When opening the test's panel raises after the forms took the new file,
    the YAML tab, the kept keys and the forms all hold that file: no tick
    writes the new forms with the previous load's unmodelled keys.
    """
    builder.storage["topology_nav"] = {
        "timestamp": time.time(),
        "source": "topology",
        "config_path": CONFIG_PATH,
        "test_index": "0",
        "service_id": "server",
        "service_name": "server",
    }
    builder.page.content()
    _load_config_file(builder, LOADED)
    builder.sync()
    builder.sync()
    (test_list,) = builder.test_lists
    test_list.refuse_open = True

    _topology_click(builder, OTHER)

    builder.notify_error.assert_called_once_with(
        "Navigation error: the test panel did not open"
    )
    for _tick in range(2):
        builder.sync()
        assert builder.yaml_tab()["extra"] == OTHER["extra"]
        assert "features" not in builder.yaml_tab()
        assert builder.yaml_tab()["logging"] == OTHER["logging"]


def test_every_section_a_form_takes_leaves_the_yaml_when_its_form_is_cleared(
    builder,
):
    """The kept keys are exactly the loaded keys that no form took.

    The loaded config holds every ``GlobalConfig`` field, tests, metadata and
    one key nothing models, each marked with its own name.  Every section a
    form took from the load is cleared in its form; none of them comes back
    from the load, and every other loaded key is kept as loaded.
    """
    global_config = importlib.import_module("panther.config.core.models.global_config")
    loaded = {
        name: {"loaded_as": name} for name in global_config.GlobalConfig.model_fields
    }
    loaded["tests"] = [dict(OTHER["tests"][0], loaded_as="tests")]
    loaded["metadata"] = {"loaded_as": "metadata"}
    loaded["extra"] = {"loaded_as": "extra"}
    builder.page.content()
    _load_config_file(builder, loaded)
    builder.sync()

    (test_list,) = builder.test_lists
    taken = {panel.form.value.get("loaded_as") for panel in builder.panels.values()}
    taken |= {test.get("loaded_as") for test in test_list.value}
    taken.discard(None)
    # Every section the model defines as a sub-model has a panel that took it.
    assert taken == {
        name
        for name, field in global_config.GlobalConfig.model_fields.items()
        if isinstance(field.annotation, type)
        and issubclass(field.annotation, BaseModel)
    } | {"tests", "metadata"}
    for panel in builder.panels.values():
        panel.form.set_value({})
    test_list.set_value([])
    builder.sync()

    assert builder.yaml_tab() == {
        key: value for key, value in loaded.items() if key not in taken
    }
    assert "extra" in builder.yaml_tab()


def test_save_refuses_a_config_whose_test_list_was_emptied(builder):
    """Save refuses a config with every test removed, as Import would.

    Nothing is written, the error toast names Import's reason, and the Save
    dialog stays open.
    """
    builder.page.content()
    _load_config_file(builder)
    builder.sync()
    builder.sync()
    (test_list,) = builder.test_lists
    test_list.set_value([])
    builder.sync()

    _refused_save(builder)

    builder.notify_error.assert_called_once_with(
        "Not saved: Config must contain a 'tests' section"
    )


@pytest.mark.parametrize(
    "second",
    [
        {"logging": {"level": "INFO"}},
        {"tests": []},
        {"tests": {"a": {"name": "x"}}},
    ],
    ids=["no-tests-key", "empty-test-list", "tests-not-a-list"],
)
def test_save_after_a_load_without_tests_refuses(builder, second):
    """A second Load of a config without a test list leaves Save nothing to write.

    The second load empties the test editor, the sync drops ``tests``, and
    Save refuses the result instead of writing a file Import would refuse.
    """
    builder.page.content()
    _load_config_file(builder, LOADED)
    builder.sync()
    builder.sync()
    _load_config_file(builder, second)
    builder.sync()
    builder.sync()

    _refused_save(builder)

    builder.notify_error.assert_called_once_with(
        "Not saved: Config must contain a 'tests' section"
    )


def test_save_refuses_an_empty_test_list_typed_before_any_sync(builder):
    """An empty test list typed into the YAML tab is refused before any tick.

    No sync has run, so the YAML tab still holds ``tests: []`` and the toast
    names Import's reason for it.
    """
    builder.page.content()
    builder.editor().value = "logging:\n  level: INFO\ntests: []\n"

    _refused_save(builder)

    builder.notify_error.assert_called_once_with(
        "Not saved: 'tests' must be a non-empty list"
    )


@pytest.mark.parametrize(
    "text",
    ["just a string", "- name: t\n- name: u\n"],
    ids=["a-scalar", "a-list"],
)
def test_save_refuses_a_yaml_tab_that_is_not_a_mapping(builder, text):
    """A YAML tab that holds a scalar or a list gives Import's toast, not a crash."""
    builder.page.content()
    builder.editor().value = text

    _refused_save(builder)

    builder.notify_error.assert_called_once_with(
        "Not saved: Config must be a YAML mapping (dict)"
    )


@pytest.mark.parametrize(
    "text, reason",
    [
        ("tests: [a, b\n", "Not saved: YAML syntax error: "),
        (
            "logging:\n  level: NOT_A_LEVEL\ntests:\n- name: t\n",
            "Not saved: Config validation error: ",
        ),
    ],
    ids=["a-yaml-syntax-error", "a-bad-log-level"],
)
def test_save_refuses_a_yaml_tab_import_refuses_and_names_why(builder, text, reason):
    """Invalid YAML or a bad log level gives a toast that starts with the reason."""
    builder.page.content()
    builder.editor().value = text

    _refused_save(builder)

    builder.notify_error.assert_called_once()
    (message,) = builder.notify_error.call_args.args
    assert message.startswith(reason)


def test_save_names_the_field_a_bad_log_level_is_refused_for(builder):
    """A bad log level's toast names the field the config model refuses."""
    builder.page.content()
    builder.editor().value = "logging:\n  level: NOT_A_LEVEL\ntests:\n- name: t\n"

    _refused_save(builder)

    builder.notify_error.assert_called_once()
    (message,) = builder.notify_error.call_args.args
    assert message.startswith("Not saved: Config validation error: ")
    assert "logging.level" in message


def test_save_stamps_a_null_metadata(builder):
    """A config whose metadata is null saves, with a fresh modified_at stamp."""
    builder.page.content()
    _load_config_file(builder, dict(LOADED, metadata=None))

    saved = _save(builder)

    assert list(saved["metadata"]) == ["modified_at"]
    datetime.fromisoformat(saved["metadata"]["modified_at"])
    assert saved["tests"] == LOADED["tests"]
    builder.notify_error.assert_not_called()


def test_save_replaces_an_existing_modified_at_stamp(builder):
    """A metadata that already holds modified_at is saved with a fresh stamp."""
    builder.page.content()
    builder.editor().value = (
        f"tests:\n- name: t\nmetadata:\n  name: kept\n  modified_at: '{OLD_STAMP}'\n"
    )

    saved = _save(builder)

    assert saved["metadata"]["name"] == "kept"
    stamp = saved["metadata"]["modified_at"]
    assert stamp != OLD_STAMP
    assert datetime.fromisoformat(stamp) > datetime.fromisoformat(OLD_STAMP)
    builder.notify_error.assert_not_called()


@pytest.mark.parametrize(
    "metadata",
    ["foo", "[a, b]", "''", "false", "[]", "0"],
    ids=["a-string", "a-list", "an-empty-string", "false", "an-empty-list", "zero"],
)
def test_save_refuses_a_metadata_that_is_not_a_mapping(builder, metadata):
    """A metadata that is neither a mapping nor null gives a toast, not a crash.

    A falsy one is refused too: only a null or absent metadata is stamped as a
    new mapping.
    """
    builder.page.content()
    builder.editor().value = f"tests:\n- name: t\nmetadata: {metadata}\n"

    _refused_save(builder)

    builder.notify_error.assert_called_once_with(
        "Not saved: 'metadata' must be a mapping"
    )


def test_save_refuses_a_test_entry_that_is_not_a_mapping(builder):
    """A test entry that is not a mapping is not written; the toast names its index."""
    builder.page.content()
    builder.editor().value = "tests:\n- name: t\n- just a string\n"

    _refused_save(builder)

    builder.notify_error.assert_called_once_with(
        "Not saved: tests[1] must be a mapping"
    )


@pytest.mark.parametrize(
    "config, reason",
    [
        ({"tests": [None]}, "tests[0] must be a mapping"),
        (dict(LOADED, metadata="foo"), "'metadata' must be a mapping"),
    ],
    ids=["a-null-test-entry", "a-string-metadata"],
)
def test_import_refuses_an_entry_or_a_metadata_that_is_not_a_mapping(
    builder, config, reason
):
    """A refused Import toasts the reason, keeps its dialog and changes nothing.

    The forms, the YAML tab and the kept keys all stay the previous load's.
    """
    builder.page.content()
    _load_config_file(builder, OTHER)
    builder.sync()
    builder.sync()
    before = builder.yaml_tab()
    closed = builder.dialog.close.call_count

    _import_yaml(builder, config)

    builder.notify_error.assert_called_once_with(f"Invalid config: {reason}")
    assert builder.dialog.close.call_count == closed
    assert builder.yaml_tab() == before
    builder.sync()
    assert builder.yaml_tab() == before


def test_save_checks_and_writes_the_editor_text_at_the_save_click(builder):
    """Save reads the YAML tab when Save is clicked, not when its dialog opened.

    The text in the tab when the dialog opens is one Save refuses; it is
    replaced before the Save click, so only a Save that checks and writes the
    later text writes it.
    """
    builder.page.content()
    builder.editor().value = "tests: []\n"
    _on_click(builder.ui, "Save Config File")()
    builder.ui.input.return_value.classes.return_value.value = SAVE_PATH
    builder.editor().value = "tests:\n- name: after\n"

    _on_click(builder.ui, "Save")()

    assert len(builder.saved) == 1
    assert builder.saved[0][1]["tests"] == [{"name": "after"}]
    builder.notify_error.assert_not_called()


@pytest.mark.parametrize("value", [None, "", "  \n"], ids=["none", "empty", "blank"])
def test_save_of_a_yaml_tab_emptied_after_its_dialog_opened_writes_nothing(
    builder, value
):
    """An editor emptied before the Save click, even to None, fails Import's check."""
    builder.page.content()
    builder.editor().value = "tests:\n- name: t\n"
    _on_click(builder.ui, "Save Config File")()
    builder.ui.input.return_value.classes.return_value.value = SAVE_PATH
    closed = builder.dialog.close.call_count
    builder.editor().value = value

    _on_click(builder.ui, "Save")()

    assert builder.saved == []
    assert builder.dialog.close.call_count == closed
    builder.notify_error.assert_called_once_with(
        "Not saved: Config must be a YAML mapping (dict)"
    )


@pytest.mark.parametrize("name", [7, None], ids=["a-number", "null"])
def test_a_loaded_test_whose_name_is_not_a_string_keeps_the_sync_going(builder, name):
    """A later form change still reaches the YAML tab after such a load."""
    builder.page.content()
    _load_config_file(
        builder,
        {"tests": [{"name": name, "network_environment": {"type": "docker_compose"}}]},
    )
    builder.sync()
    builder.panels["Logging"].form.set_value({"level": "WARNING"})
    builder.sync()

    assert builder.yaml_tab()["logging"] == {"level": "WARNING"}


@pytest.mark.parametrize(
    "metadata", ["metadata: null\n", ""], ids=["a-null-metadata", "no-metadata"]
)
def test_export_stamps_a_null_metadata(builder, metadata):
    """A null or absent metadata is exported as a mapping holding only the stamp."""
    builder.page.content()
    builder.editor().value = f"tests:\n- name: t\n{metadata}"

    (text,) = _click_export(builder)

    exported = yaml.safe_load(text)
    assert list(exported["metadata"]) == ["modified_at"]
    datetime.fromisoformat(exported["metadata"]["modified_at"])
    assert exported["tests"] == [{"name": "t"}]
    builder.notify_warning.assert_not_called()
    builder.notify_error.assert_not_called()


def test_export_replaces_an_existing_modified_at_stamp(builder):
    """A metadata that already holds modified_at is exported with a fresh stamp."""
    builder.page.content()
    builder.editor().value = (
        f"tests:\n- name: t\nmetadata:\n  name: kept\n  modified_at: '{OLD_STAMP}'\n"
    )

    (text,) = _click_export(builder)

    exported = yaml.safe_load(text)
    assert exported["metadata"]["name"] == "kept"
    stamp = exported["metadata"]["modified_at"]
    assert stamp != OLD_STAMP
    assert datetime.fromisoformat(stamp) > datetime.fromisoformat(OLD_STAMP)
    builder.notify_warning.assert_not_called()


@pytest.mark.parametrize(
    "metadata",
    ["foo", "[a, b]", "''", "false", "[]", "0"],
    ids=["a-string", "a-list", "an-empty-string", "false", "an-empty-list", "zero"],
)
def test_export_of_a_metadata_that_is_not_a_mapping(builder, metadata):
    """A metadata neither a mapping nor null goes out as written, with two warnings.

    The YAML tab's text is downloaded unchanged, with no ``modified_at``
    stamp: one warning says why, and a second that Import would refuse the
    file for the same reason.  A falsy metadata is not stamped either.  The
    text's comment and flow-style test list are ones a re-serialised
    config would lose, so only the text as written passes.
    """
    builder.page.content()
    text = f"# written by hand\ntests: [{{name: t}}]\nmetadata: {metadata}\n"
    builder.editor().value = text

    assert _click_export(builder) == [text]
    assert [call.args for call in builder.notify_warning.call_args_list] == [
        ("Exported without a modified_at stamp: 'metadata' must be a mapping",),
        ("Exported, but Import would refuse it: 'metadata' must be a mapping",),
    ]
    builder.notify_error.assert_not_called()


@pytest.mark.parametrize(
    "text, reason",
    [
        ("logging:\n  level: INFO\n", "Config must contain a 'tests' section"),
        ("tests: []\n", "'tests' must be a non-empty list"),
        ("tests:\n- name: t\n- null\n", "tests[1] must be a mapping"),
        (
            "logging:\n  level: NOT_A_LEVEL\ntests:\n- name: t\n",
            "Config validation error: ",
        ),
    ],
    ids=["no-tests", "an-empty-test-list", "a-null-test-entry", "a-bad-log-level"],
)
def test_export_of_a_config_import_would_refuse_downloads_with_a_warning(
    builder, text, reason
):
    """Export still downloads a config Import would refuse, stamped, and names why."""
    builder.page.content()
    builder.editor().value = text

    (exported,) = _click_export(builder)

    assert "modified_at" in yaml.safe_load(exported)["metadata"]
    builder.notify_warning.assert_called_once()
    (message,) = builder.notify_warning.call_args.args
    assert message.startswith(f"Exported, but Import would refuse it: {reason}")
    builder.notify_error.assert_not_called()


@pytest.mark.parametrize(
    "text", ["just a string", "- name: t\n- name: u\n"], ids=["a-scalar", "a-list"]
)
def test_export_of_a_yaml_tab_that_is_not_a_mapping_goes_out_as_written(builder, text):
    """A scalar or list document is downloaded unchanged, with Import's reason."""
    builder.page.content()
    builder.editor().value = text

    assert _click_export(builder) == [text]
    builder.notify_warning.assert_called_once_with(
        "Exported, but Import would refuse it: Config must be a YAML mapping (dict)"
    )
    builder.notify_error.assert_not_called()


def test_export_of_unparsable_yaml_downloads_the_text_with_one_warning(builder):
    """YAML that does not parse is downloaded as written, with a single warning."""
    builder.page.content()
    text = "tests: [a, b\n"
    builder.editor().value = text

    assert _click_export(builder) == [text]
    builder.notify_warning.assert_called_once()
    (message,) = builder.notify_warning.call_args.args
    assert message.startswith("Invalid YAML — exporting raw content: ")
    builder.notify_error.assert_not_called()


@pytest.mark.parametrize("value", [None, "", "  \n"], ids=["none", "empty", "blank"])
def test_export_of_an_empty_yaml_tab_downloads_nothing_with_a_warning(builder, value):
    """An editor holding no text, None included, warns and downloads nothing."""
    builder.page.content()
    builder.editor().value = value

    assert _click_export(builder) == []
    builder.notify_warning.assert_called_once_with("Nothing to export")


# PyYAML raises a plain ValueError, not a YAMLError, for each of these.
UNBUILDABLE = pytest.mark.parametrize(
    "value",
    ["2024-02-30", "!!int ten"],
    ids=["a-date-that-does-not-exist", "a-tagged-integer-that-is-a-word"],
)


def _text_holding(value):
    """Return a config Import would take but for *value*, which cannot be built."""
    return f"tests:\n- name: t\nmetadata:\n  created_at: {value}\n"


def _only_message(notify):
    """Return the text of the one toast *notify* sent."""
    notify.assert_called_once()
    (message,) = notify.call_args.args
    return message


@UNBUILDABLE
def test_save_refuses_a_value_the_yaml_parser_cannot_build(builder, value):
    """Save toasts a YAML error, writes nothing and keeps its dialog open."""
    builder.page.content()
    builder.editor().value = _text_holding(value)

    _refused_save(builder)

    message = _only_message(builder.notify_error)
    assert message.startswith("Not saved: YAML syntax error: ")


@UNBUILDABLE
def test_import_refuses_a_value_the_yaml_parser_cannot_build(builder, value):
    """Import toasts a YAML error, keeps its dialog and leaves the page as it was."""
    builder.page.content()
    before = builder.editor().value
    tests_before = builder.test_lists[-1].get_value()

    _import_text(builder, _text_holding(value))

    message = _only_message(builder.notify_error)
    assert message.startswith("Invalid config: YAML syntax error: ")
    builder.dialog.close.assert_not_called()
    assert builder.editor().value == before
    assert builder.test_lists[-1].get_value() == tests_before


@UNBUILDABLE
def test_an_edit_to_a_value_the_yaml_parser_cannot_build_is_only_logged(
    builder, monkeypatch, value
):
    """The check on every edit logs the YAML error and sends no toast."""
    log = MagicMock()
    monkeypatch.setattr(builder.page, "logger", log)
    builder.page.content()
    log.reset_mock()

    builder.editor().changed(SimpleNamespace(value=_text_holding(value)))

    log.debug.assert_called_once()
    assert log.debug.call_args.args[1].startswith("YAML syntax error: ")
    builder.notify_error.assert_not_called()
    builder.notify_warning.assert_not_called()


@UNBUILDABLE
def test_validate_names_a_value_the_yaml_parser_cannot_build(builder, value):
    """The Validate button toasts the value as invalid YAML syntax."""
    builder.page.content()
    builder.editor().value = _text_holding(value)

    _on_click(builder.ui, "Validate")()

    message = _only_message(builder.notify_error)
    assert message.startswith("Invalid YAML syntax: ")


@UNBUILDABLE
def test_export_of_a_value_the_yaml_parser_cannot_build_downloads_the_text(
    builder, value
):
    """Export sends the text as written, with the one warning for invalid YAML."""
    builder.page.content()
    text = _text_holding(value)
    builder.editor().value = text

    assert _click_export(builder) == [text]
    message = _only_message(builder.notify_warning)
    assert message.startswith("Invalid YAML — exporting raw content: ")
    builder.notify_error.assert_not_called()


def test_a_fresh_page_exports_after_one_sync_with_no_toast(builder):
    """The forms' own config, once synced, exports stamped and with no toast."""
    builder.page.content()
    builder.sync()

    (text,) = _click_export(builder)

    exported = yaml.safe_load(text)
    assert exported["tests"]
    datetime.fromisoformat(exported["metadata"]["modified_at"])
    builder.notify_warning.assert_not_called()
    builder.notify_error.assert_not_called()


def test_a_metadata_panel_that_fails_to_build_keeps_the_page(builder):
    """A Metadata panel that raises shows its error card; the page goes on.

    The sync writes the YAML tab without a metadata section, and Export
    stamps the absent metadata as a new mapping.
    """
    builder.fail_to_build(metadata=True)

    builder.page.content()
    builder.sync()

    assert "Experiment Metadata: Error" in _labels(builder)
    assert "metadata" not in builder.yaml_tab()
    assert builder.yaml_tab()["tests"]
    (text,) = _click_export(builder)
    assert list(yaml.safe_load(text)["metadata"]) == ["modified_at"]


EVERY_LOADER = pytest.mark.parametrize(
    "load",
    [_load_config_file, _import_yaml, _topology_click],
    ids=["load-config-file", "import-yaml", "topology"],
)
TOPOLOGY_NAV = {
    "source": "topology",
    "config_path": CONFIG_PATH,
    "test_index": "0",
    "service_id": "server",
    "service_name": "server",
}


def _hand_off_for(builder, load):
    """Leave the topology page's hand-off for the topology load only.

    The other two loaders then run on a page rendered without one, as a page
    opened from the menu is.
    """
    if load is _topology_click:
        builder.storage["topology_nav"] = {
            **TOPOLOGY_NAV,
            "timestamp": time.time(),
        }


@EVERY_LOADER
def test_a_loaded_metadata_survives_the_sync_without_a_metadata_panel(builder, load):
    """With no Metadata panel, a loaded metadata stays in the YAML tab and in Save.

    No panel models the section, so it is kept from the load like any key
    no panel models.
    """
    _hand_off_for(builder, load)
    builder.fail_to_build(metadata=True)
    builder.page.content()
    load(builder, OTHER)
    builder.sync()
    builder.sync()

    assert builder.yaml_tab()["metadata"] == OTHER["metadata"]
    saved = _save(builder)
    assert saved["metadata"]["name"] == OTHER["metadata"]["name"]
    datetime.fromisoformat(saved["metadata"]["modified_at"])


@EVERY_LOADER
def test_a_loaded_test_list_survives_the_sync_without_a_test_editor(builder, load):
    """With no Test editor, a loaded test list stays in the YAML tab and in Save."""
    _hand_off_for(builder, load)
    builder.fail_to_build(test_editor=True)
    builder.page.content()
    load(builder, LOADED)
    builder.sync()
    builder.sync()

    assert "Test Config: Error" in _labels(builder)
    assert builder.test_lists == []
    assert builder.yaml_tab()["tests"] == LOADED["tests"]
    assert _save(builder)["tests"] == LOADED["tests"]


def test_a_missing_default_template_leaves_the_forms_and_the_buttons(builder):
    """The YAML tab shows an error card; the rest of the page is built and works."""
    builder.fail_to_build(default_yaml=True)

    builder.page.content()

    assert "YAML Editor: Error" in _labels(builder)
    assert "No default config found" in _labels(builder)
    assert {"Logging", "Experiment Metadata"} <= set(builder.panels)
    assert len(builder.test_lists) == 1

    _load_config_file(builder, OTHER)
    builder.sync()

    builder.notify_error.assert_not_called()
    assert builder.panels["Logging"].form.get_value() == OTHER["logging"]
    assert builder.test_lists[0].get_value() == OTHER["tests"]


@pytest.mark.parametrize("label", ["Validate", "Export YAML", "Save Config File"])
def test_a_button_that_needs_the_missing_yaml_editor_only_warns(builder, label):
    builder.fail_to_build(default_yaml=True)
    builder.page.content()

    _on_click(builder.ui, label)()

    builder.notify_warning.assert_called_once_with("Switch to YAML tab first")
    assert builder.downloads() == []
    assert builder.saved == []
