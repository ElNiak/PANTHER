"""Config builder page -- dual-mode experiment configuration editor.

Provides synchronized PydanticForm-based forms and a raw YAML preview.

This page enables users to build PANTHER (Protocol ANalysis and Testing
Harness for Extensible Research) experiment configurations through two
complementary interfaces:

**Dual-tab architecture:**

1. **Form Editor tab** -- auto-generated forms derived from Pydantic
   models (``GlobalConfig``, ``TestConfig``, ``ExperimentMetadata``).
   Each ``GlobalConfig`` field that is itself a ``BaseModel`` gets its
   own ``config_form_panel`` card.  The test section uses a
   ``TestListEditor`` supporting add / remove / duplicate operations.

2. **YAML Preview tab** -- a ``YamlEditor`` (CodeMirror-based) showing
   the live YAML representation.  Edits are validated periodically
   (1-second timer) and on explicit actions via
   ``ConfigService.validate_yaml()``.

**Form-to-YAML synchronisation:**
A ``ui.timer`` fires every 1 second and serialises the current form
state into YAML, writing it into the editor.  The top-level keys of the
last imported or loaded config that no form panel models are merged in
(``keep_unmodelled_keys``), so they survive the sync and a later Save.
Hand edits in the YAML tab, a kept key's included, last only until a form
next changes; a kept key leaves the YAML through another load, or when the
page is rendered again (a reload, or leaving the page and coming back):
each render starts from fresh forms with nothing loaded, unless the
topology page hands it a config to load.
A load whose form population fails writes neither the failed file into
the YAML editor nor its keys into the kept keys, which stay the previous
load's; the next tick then syncs the forms as the failed load left them,
which may be partly filled from the failed file.
A ``skip_sync`` flag
prevents feedback loops when the user imports or loads YAML (those
paths populate forms and set the flag so the next timer tick is a
no-op).  A ``_sync_failures`` counter prevents log-spam on repeated
errors.

**YAML-to-form synchronisation (import / load):**
``_populate_forms_from_dict()`` walks the parsed config dict and calls
``panel.form.set_value()`` for each section.  Test data goes through
``TestListEditor.set_value()``.  A panel that then holds a line about a
value it keeps is opened.

**Action buttons:**
    * *Validate* -- runs ``ConfigService.validate_config_detailed()``
      and shows per-field notifications.
    * *Export YAML* -- triggers a browser download, stamping
      ``metadata.modified_at`` (a metadata that is neither a mapping
      nor null goes out unstamped, with a warning).  A config that
      Import's check (``ConfigService.validate_yaml()``) refuses is
      downloaded all the same, with a warning naming the reason; a value
      only a form panel would refuse on Import is not checked.
    * *Import YAML* -- opens a paste dialog, validates, then populates
      both forms and the YAML editor.
    * *Load Config File* -- lists configs from disk (via
      ``ConfigService.list_configs()``), loads one, and populates.
    * *Save Config File* -- first checks the current YAML with Import's
      check (``ConfigService.validate_yaml()``) and refuses what it
      refuses; a value only a form panel would refuse on Import is not
      checked.  It then writes the YAML to disk via
      ``ConfigService.save_config()``, stamping ``metadata.modified_at``.

NiceGUI patterns used:
    * ``ui.tabs`` / ``ui.tab_panels`` for the dual-tab layout.
    * ``ui.timer(1.0, ...)`` for periodic form-to-YAML sync.
    * ``ui.dialog`` for modal import / load / save workflows.
    * ``ui.download`` for client-side file export.
"""

import logging
import re
import time
from collections.abc import Collection
from datetime import datetime, timezone
from typing import Any

from nicegui import ui

from panther.config.core.models.experiment import TestConfig
from panther.webapp.components.forms.form_models import extract_section_data
from panther.webapp.components.forms.yaml_editor import YamlEditor
from panther.webapp.components.status.notifications import (
    notify_error,
    notify_success,
    notify_warning,
)
from panther.webapp.services.config_service import ConfigService

logger = logging.getLogger(__name__)

# How long a click on the topology page stays valid, in seconds.  The page that
# the click opens takes it as soon as its browser connects, and NiceGUI drops a
# page whose browser has not connected within a minute.  An older one is from a
# click whose page never opened, or was left before its browser had connected.
_TOPOLOGY_NAV_MAX_AGE = 120.0


def _dom_token(value: Any) -> str:
    """Return the CSS-class-safe token used by generated form anchors."""
    token = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(value or "").strip()).strip("-")
    return token.lower() or "unnamed"


def _text_of(value: Any) -> str:
    """Return a loaded value as text: ``""`` for None, ``str(value)`` otherwise."""
    return "" if value is None else str(value)


def _service_row_position(services: Any, service_id: Any) -> int:
    """Return where a service stands among the form rows that share its class.

    A row's class is its key's ``_dom_token``, which several keys can share:
    the integer 1 and the text "1", or "srv.a" and "srv-a".  The form shows
    the services in the config's order, so counting tells their rows apart.

    Args:
        services: The test's ``services``, as the config holds them.
        service_id: The key of the service to find, as the config holds it:
            the integer 1 is not the text "1".

    Returns:
        How many earlier services share the class; 0 when the services do not
        hold the key, which leaves the first row of that class.
    """
    keys = services if isinstance(services, dict) else ()
    sharing = [key for key in keys if _dom_token(key) == _dom_token(service_id)]
    for position, key in enumerate(sharing):
        if key == service_id:
            return position
    return 0


def _populate_forms_from_dict(
    panels: dict[str, Any], config_dict: dict, open_test_index: int | None = None
) -> None:
    """Populate all form panels from a parsed config dict.

    Walks the three panel groups (``global``, ``tests``, ``metadata``)
    stored in *panels* and pushes values from *config_dict* into each
    panel's underlying ``PydanticForm``.  The global sections and the
    metadata are an overlay: a section that is missing, empty or not a
    dict leaves its panel's previous values, but for the keys its model does
    not declare: no widget shows them, so each panel forgets those of an
    earlier config.  ``tests`` is the only section that an absent key
    resets: the test editor always takes the dict entries of a ``tests``
    list, and is emptied when the key is missing, the list is empty or holds
    no dict, or the value is not a list.

    Args:
        panels: A dict with keys ``"global"`` (mapping field names to
            form panels), ``"tests"`` (a ``TestListEditor``, when it was
            built), and ``"metadata"`` (a single form panel, when it was
            built).
        config_dict: A parsed experiment configuration dictionary,
            typically the output of ``yaml.safe_load()`` or
            ``ConfigService.yaml_to_dict()``.
        open_test_index: Optional test panel to open while rebuilding
            the test editor.
    """
    # Global sections. Each panel forgets just before it is set, so a load that
    # stops leaves the panels it did not reach as they were.
    for field_name, panel in panels.get("global", {}).items():
        panel.form.forget_undeclared()
        section_data = config_dict.get(field_name)
        if section_data and isinstance(section_data, dict):
            panel.form.set_value(section_data)

    # Tests — load all tests (not just the first); a config with none empties
    # the editor, so the previous config's tests do not stay behind.
    tests = config_dict.get("tests")
    test_editor = panels.get("tests")
    if test_editor:
        test_editor.set_value(
            (
                [t for t in tests if isinstance(t, dict)]
                if isinstance(tests, list)
                else []
            ),
            open_index=open_test_index,
        )

    # Metadata
    meta = config_dict.get("metadata")
    meta_panel = panels.get("metadata")
    if meta_panel:
        meta_panel.form.forget_undeclared()
        if meta and isinstance(meta, dict):
            meta_panel.form.set_value(meta)

    for panel in [*panels.get("global", {}).values(), meta_panel]:
        if panel:
            panel.form.open_to_notes()


def keep_unmodelled_keys(
    config_svc: ConfigService,
    loaded: dict | None,
    form_config: dict,
    modelled_keys: Collection[str],
) -> dict:
    """Return the forms' config plus the loaded config's unmodelled top-level keys.

    The form-to-YAML sync rebuilds the YAML from the form panels alone, so a
    top-level key that no panel models would leave the YAML a second after
    a load, and a later Save would write the file without it.  *loaded* is
    cut to the keys that are neither in *modelled_keys* nor in *form_config*
    and merged under *form_config*, so a modelled section always comes from
    the forms, never from the load.  A ``PydanticForm`` panel always yields
    its section (``get_value`` returns the model's dump, or, when validation
    fails, the raw values: a key for every bound field, plus any keys its
    plugin sub-forms add and the loaded keys its model does not declare), so
    only the test list can be emptied, and then ``tests`` stays gone.
    Because every key *form_config* holds is left out of *loaded*, the two
    dicts share no top-level key and the merge never recurses, whatever
    *modelled_keys* holds: a section the forms produce is never merged with
    its loaded value.

    Args:
        config_svc: The configuration service whose ``merge_configs`` merges.
        loaded: The config dict the last Import, Load or topology load
            parsed, or ``None`` when nothing has been loaded.
        form_config: The config dict the form panels produce.
        modelled_keys: The top-level keys a form panel models, including
            those whose panel produces nothing now.  The page counts
            ``tests`` and ``metadata`` only when their panel was built.

    Returns:
        A new dict holding *loaded*'s other top-level keys first, then
        *form_config*'s.  Neither input is mutated.
    """
    unmodelled = {
        key: value
        for key, value in (loaded or {}).items()
        if key not in modelled_keys and key not in form_config
    }
    return config_svc.merge_configs(unmodelled, form_config)


def _take_topology_nav() -> dict[str, Any]:
    """Take what a click on the topology page left for this browser tab, once.

    ``TopologyRenderer._on_node_click`` leaves it in ``app.storage.tab``, the
    store of the one browser tab, just before that tab opens this page.  The
    tab is known only while the browser is connected, so this is called on
    its connect and not while the page is built.

    Returns:
        The navigation data; empty when no click left any, when it is older
        than ``_TOPOLOGY_NAV_MAX_AGE``, or when the connection is down again
        already, which leaves the data for the next connect.
    """
    from nicegui import app as nicegui_app

    try:
        nav_data = nicegui_app.storage.tab.pop("topology_nav", {})
    except RuntimeError as exc:
        logger.debug("The topology page's navigation data was not read: %s", exc)
        return {}
    if nav_data and time.time() - nav_data["timestamp"] > _TOPOLOGY_NAV_MAX_AGE:
        logger.info("Ignored old navigation data of the topology page: %s", nav_data)
        return {}
    return nav_data


def content():
    """Render the config builder page content.

    Called by the NiceGUI router when the user navigates to ``/config``.
    The layout is built in three layers:

    1. **Tab bar** -- ``ui.tabs`` with *Form Editor* and *YAML Preview*.
    2. **Tab panels** -- *Form Editor* delegates to
       ``_render_config_forms()``; *YAML Preview* instantiates a
       ``YamlEditor`` seeded with default YAML from
       ``ConfigService.get_default_yaml()``.  When that fails, as it does
       where no default template exists, the tab shows an error card, and
       the forms and the buttons are there all the same; without an editor,
       Validate, Export and Save only ask to switch to the YAML tab.
    3. **Action bar** -- Validate, Export, Import, Load, and Save
       buttons, each dispatching to a private helper.

    A mutable ``_yaml_editor_ref`` dict is shared between the form
    panel builder and the YAML editor so that the timer-based sync
    and the action helpers can access both.

    When a click on the topology page opened this page, which its address
    says, the click is taken as soon as the browser connects
    (``_take_topology_nav``), and its config is loaded half a second later.
    """
    from panther.webapp.components.status.error_boundary import error_boundary

    logger.info("Loading config builder page")
    config_svc = ConfigService()

    ui.label("Experiment Configuration Builder").classes("text-h5 q-mb-md")

    _yaml_editor_ref = {}  # Shared reference between tabs

    with ui.tabs().classes("w-full") as tabs:
        form_tab = ui.tab("Form Editor", icon="edit")
        yaml_tab = ui.tab("YAML Preview", icon="code")

    with ui.tab_panels(tabs, value=form_tab).classes("w-full"):
        with ui.tab_panel(form_tab):
            ui.label("Configure your experiment using the form below.").classes(
                "text-body2 text-grey-7 q-mb-md"
            )
            _render_config_forms(_yaml_editor_ref, config_svc)

        with ui.tab_panel(yaml_tab):
            ui.label("YAML preview of the current configuration.").classes(
                "text-body2 text-grey-7 q-mb-md"
            )
            with error_boundary("YAML Editor"):
                _yaml_editor_ref["editor"] = YamlEditor(
                    initial_value=config_svc.get_default_yaml(),
                    on_change=lambda val: _on_yaml_change(val, config_svc),
                )

    ui.separator().classes("q-my-md")

    with ui.row().classes("gap-3"):
        ui.button(
            "Validate",
            icon="check_circle",
            on_click=lambda: _validate(config_svc, _yaml_editor_ref.get("editor")),
        )
        ui.button(
            "Export YAML",
            icon="download",
            on_click=lambda: _export(config_svc, _yaml_editor_ref.get("editor")),
        )
        ui.button(
            "Import YAML",
            icon="upload",
            on_click=lambda: _import_yaml_dialog(config_svc, _yaml_editor_ref),
        )
        ui.button(
            "Load Config File",
            icon="folder_open",
            on_click=lambda: _load_config_dialog(config_svc, _yaml_editor_ref),
        )
        ui.button(
            "Save Config File",
            icon="save",
            on_click=lambda: _save_config_dialog(
                config_svc, _yaml_editor_ref.get("editor")
            ),
        )

    async def _open_topology_nav():
        """Take the click that opened this page and load its config, once.

        It runs on every connect of the browser, so a connection lost before
        the click was taken only delays it.  It is a coroutine because
        NiceGUI makes a new tab's store after it has called the handlers.
        """
        nav_data = _take_topology_nav()
        if nav_data.get("source") != "topology" or not nav_data.get("config_path"):
            return
        # Deferred until the UI has rendered
        ui.timer(
            0.5,
            lambda: _auto_navigate_from_topology(
                config_svc=config_svc,
                _yaml_editor_ref=_yaml_editor_ref,
                config_path=nav_data["config_path"],
                test_index_str=nav_data.get("test_index", ""),
                service_id=nav_data.get("service_id", ""),
                service_name=nav_data.get("service_name", ""),
            ),
            once=True,
        )

    # The address that a click opens names the topology page.  A page opened from
    # the menu stays fresh, even when an earlier click's page was left before it
    # took its click.
    client = ui.context.client
    if client.request.query_params.get("source") == "topology":
        client.on_connect(_open_topology_nav)


def _render_config_forms(yaml_editor_ref: dict, config_svc: ConfigService):
    """Render PydanticForm panels for all config models with auto-sync to YAML.

    Dynamically walks ``GlobalConfig.model_fields`` to discover Pydantic
    sub-models and creates a ``config_form_panel`` for each.  The
    Observers panel opens each section with its model's default, as a file
    that does not name the section loads: logger, metrics, storage and
    experiment on, command_audit off.  The test
    section uses a ``TestListEditor`` (multi-item accordion), and
    ``ExperimentMetadata`` gets a standalone panel pre-filled with
    defaults.  Each panel is built inside ``error_boundary``: a panel that
    fails to build shows an error card in its place and leaves its entry
    out of ``panels``, and the rest of the page is built all the same.
    A Metadata panel that builds but whose prefill fails stays in
    ``panels``, holding the defaults the prefill set before it failed (none,
    or only some), with the error card drawn below it.

    Registers a 1-second ``ui.timer`` that serialises the current form
    state to YAML and writes it into the YAML editor (if one exists),
    keeping the top-level keys of the last loaded config that no panel
    models (``keep_unmodelled_keys``); a section whose panel failed to
    build counts as one no panel models, so a loaded one is kept.
    Auto-generates ``TestConfig.name`` and ``TestConfig.description`` for
    tests that lack them.

    Args:
        yaml_editor_ref: Shared mutable dict used to exchange references
            between the form builder, the YAML editor, and the action
            buttons.  Populated keys: ``"panels"``, ``"_last_yaml"``,
            ``"_sync_failures"``, and (later) ``"editor"`` and the loaders'
            ``"loaded_config"``.
        config_svc: The configuration service the sync merges with.
    """
    from pydantic import BaseModel

    from panther.config.core.models.experiment import ExperimentMetadata
    from panther.config.core.models.global_config import GlobalConfig
    from panther.webapp.components.forms.config_form_panel import config_form_panel
    from panther.webapp.components.forms.form_models import GLOBAL_SECTION_META
    from panther.webapp.components.forms.pydantic_form import FormConfig
    from panther.webapp.components.status.error_boundary import error_boundary

    panels: dict[str, Any] = {"global": {}}

    # === Auto-walk GlobalConfig fields ===
    for field_name, field_info in GlobalConfig.model_fields.items():
        if field_name == "version":
            continue
        annotation = field_info.annotation
        if not (isinstance(annotation, type) and issubclass(annotation, BaseModel)):
            continue

        icon, desc = GLOBAL_SECTION_META.get(
            field_name, ("settings", field_info.description or "")
        )
        title = field_name.replace("_", " ").title()

        with ui.card().classes("w-full q-mb-md"):
            with error_boundary(f"{title} Config"):
                panels["global"][field_name] = config_form_panel(
                    annotation,
                    title=title,
                    icon=icon,
                    description=desc,
                    # Only here: elsewhere a built default would be saved as a
                    # choice of the user's (a level for each logging feature).
                    form_config=FormConfig(
                        call_default_factory=field_name == "observers",
                        keep_undeclared=True,
                    ),
                )

    # === TestConfig (multi-test accordion) ===
    with ui.card().classes("w-full q-mb-md"):
        ui.label("Test Configuration").classes("text-h6")
        ui.label(
            "Configure tests. Expand a panel to edit, use buttons to add/remove/duplicate."
        ).classes("text-caption text-grey-7 q-mb-sm")
        with error_boundary("Test Config"):
            from panther.webapp.components.forms.test_list_editor import TestListEditor

            test_editor = TestListEditor()
            test_editor.set_value([{}])  # Start with one empty test
            panels["tests"] = test_editor

    # === ExperimentMetadata ===
    with ui.card().classes("w-full q-mb-md"):
        with error_boundary("Experiment Metadata"):
            panels["metadata"] = config_form_panel(
                ExperimentMetadata,
                title="Experiment Metadata",
                icon="info",
                description="Optional experiment metadata (name, author, tags).",
                form_config=FormConfig(keep_undeclared=True),
            )
            # Prefill metadata form with sensible defaults (name, author, timestamps)
            panels["metadata"].form.set_value(ExperimentMetadata().model_dump())

    yaml_editor_ref["panels"] = panels
    yaml_editor_ref["_last_yaml"] = None
    yaml_editor_ref["_sync_failures"] = 0
    # A section whose panel failed to build is kept from the load, as is any
    # key no panel models.
    modelled_keys = {
        *panels["global"],
        *(key for key in ("tests", "metadata") if key in panels),
    }

    def _sync_forms_to_yaml():
        """Serialise form state to YAML and push it into the editor."""
        import yaml

        # Skip sync when YAML tab is active (user may be editing)
        if yaml_editor_ref.pop("skip_sync", False):
            return
        editor = yaml_editor_ref.get("editor")
        if editor is None:
            return
        try:
            config: dict[str, Any] = {}

            for section_name, panel in panels.get("global", {}).items():
                data = panel.form.get_value()
                if data:
                    config[section_name] = data

            test_editor = panels.get("tests")
            if test_editor:
                tests_data = test_editor.get_value()
                if tests_data:
                    for i, td in enumerate(tests_data):
                        # A loaded name or description need not be a string
                        # (YAML ``name: 7``); it counts as given when its text
                        # is not blank.
                        if not _text_of(td.get("name")).strip():
                            generated = TestConfig.generate_default_name(td)
                            if generated:
                                td["name"] = generated
                                test_editor.update_form_field(i, "name", generated)
                        if not _text_of(td.get("description")).strip():
                            generated = TestConfig.generate_default_description(td)
                            if generated:
                                td["description"] = generated
                                test_editor.update_form_field(
                                    i, "description", generated
                                )
                    config["tests"] = tests_data

            meta_panel = panels.get("metadata")
            if meta_panel:
                data = meta_panel.form.get_value()
                if data:
                    config["metadata"] = data

            config = keep_unmodelled_keys(
                config_svc, yaml_editor_ref.get("loaded_config"), config, modelled_keys
            )
            if config:
                yaml_str = yaml.dump(config, default_flow_style=False, sort_keys=False)
                if yaml_str == yaml_editor_ref.get("_last_yaml"):
                    return
                yaml_editor_ref["_last_yaml"] = yaml_str
                editor.value = yaml_str
            yaml_editor_ref["_sync_failures"] = 0
        except (yaml.YAMLError, AttributeError, KeyError, TypeError) as exc:
            yaml_editor_ref["_sync_failures"] = (
                yaml_editor_ref.get("_sync_failures", 0) + 1
            )
            if yaml_editor_ref["_sync_failures"] <= 3:
                logger.warning("Form-to-YAML sync error: %s", exc)
        except Exception:
            # Unexpected error — log once, stop retrying
            yaml_editor_ref["_sync_failures"] = (
                yaml_editor_ref.get("_sync_failures", 0) + 1
            )
            if yaml_editor_ref["_sync_failures"] <= 1:
                logger.error("Unexpected form-to-YAML sync error", exc_info=True)

    ui.timer(1.0, _sync_forms_to_yaml)


def _on_yaml_change(value: str, config_svc: ConfigService):
    """Handle YAML editor keystroke changes by running lightweight validation.

    Called on every ``on_change`` event from the ``YamlEditor``.
    Validation errors are logged at DEBUG level (not surfaced to the
    user) to avoid notification spam while typing.

    Args:
        value: The current raw YAML string from the editor.
        config_svc: The configuration service used for validation.
    """
    errors = config_svc.validate_yaml(value)
    if errors:
        logger.debug("YAML validation errors: %s", errors)


def _validate(config_svc: ConfigService, yaml_editor):
    """Validate the current YAML config and display per-field notifications.

    Performs a two-stage validation:

    1. **Syntax check** -- ``yaml_editor.validate()`` to catch YAML
       parse errors.
    2. **Schema check** -- ``config_svc.validate_config_detailed()``
       which runs Pydantic validation against the full config model
       tree and returns structured ``FieldError`` objects.

    The first 10 findings, errors before warnings, are shown as NiceGUI
    toast notifications; when there are more, one more toast says how many
    are not shown.

    Args:
        config_svc: The configuration service with validation logic.
        yaml_editor: The ``YamlEditor`` instance (may be ``None`` if
            the YAML tab has not been visited yet).
    """
    if yaml_editor is None:
        notify_warning("Switch to YAML tab first")
        return
    error = yaml_editor.validate()
    if error:
        notify_error(f"Invalid YAML syntax: {error}")
        return

    data = yaml_editor.get_as_dict()
    if data is None:
        notify_warning("Empty configuration")
        return

    field_errors = config_svc.validate_config_detailed(data)
    if field_errors:
        logger.info("Configuration validation found %d issues", len(field_errors))
        for err in field_errors[:10]:
            if err.severity == "error":
                notify_error(f"{err.path}: {err.message}")
            else:
                notify_warning(f"{err.path}: {err.message}")
        left_out = len(field_errors) - 10
        if left_out > 0:
            notify_warning(f"Not shown: {left_out} of {len(field_errors)} findings")
    else:
        logger.info("Configuration validated successfully")
        notify_success("Configuration is valid")


def _stamp_modified_at(data: dict) -> str | None:
    """Stamp ``metadata.modified_at`` in a parsed config, in place.

    A null or absent metadata becomes a mapping holding only the stamp.
    Any other metadata that is not a mapping, a falsy one included, is
    left as it is.

    Args:
        data: The parsed config mapping to stamp.

    Returns:
        ``None`` once the stamp is set, or the reason it was not set.
    """
    meta = data.get("metadata")
    if meta is None:
        meta = data["metadata"] = {}
    elif not isinstance(meta, dict):
        return "'metadata' must be a mapping"
    meta["modified_at"] = datetime.now(tz=timezone.utc).isoformat()
    return None


def _export(config_svc: ConfigService, yaml_editor):
    """Export the current YAML content as a downloadable file.

    Before exporting, the ``metadata.modified_at`` timestamp is updated
    to the current ISO-8601 datetime; a null metadata becomes a mapping
    holding only the stamp.  A metadata that is neither a mapping nor
    null goes out as written, unstamped, with a warning.  A config that
    Import's check (``ConfigService.validate_yaml()``) refuses is
    downloaded all the same, with a warning naming the reason; a value
    only a form panel would refuse on Import is not checked.  YAML that
    does not parse goes out as written, with a warning.  Uses
    ``ui.download()`` to push the file to the browser as
    ``panther_config.yaml``.

    Args:
        config_svc: The configuration service that runs Import's check.
        yaml_editor: The ``YamlEditor`` instance (may be ``None``).
    """
    if yaml_editor is None:
        notify_warning("Switch to YAML tab first")
        return
    yaml_content = yaml_editor.value
    if not yaml_content or not yaml_content.strip():
        notify_warning("Nothing to export")
        return
    # Stamp modified_at before exporting
    import yaml as _yaml

    refusal = None
    try:
        data = _yaml.safe_load(yaml_content)
    except (_yaml.YAMLError, ValueError) as exc:
        # PyYAML raises a plain ValueError, not a YAMLError, for some
        # values, such as a date that does not exist.
        notify_warning(f"Invalid YAML — exporting raw content: {exc}")
        data = None
    else:
        refusal = config_svc.validate_yaml(yaml_content)
    if isinstance(data, dict):
        reason = _stamp_modified_at(data)
        if reason:
            notify_warning(f"Exported without a modified_at stamp: {reason}")
        else:
            yaml_content = _yaml.dump(data, default_flow_style=False, sort_keys=False)
    ui.download(yaml_content.encode(), "panther_config.yaml")
    logger.info("Configuration exported as panther_config.yaml")
    if refusal:
        notify_warning(f"Exported, but Import would refuse it: {refusal}")


def _import_yaml_dialog(config_svc: ConfigService, yaml_editor_ref: dict):
    """Open a modal dialog for pasting raw YAML to import into forms.

    The dialog contains a multi-line textarea and an *Import* button.
    On import the YAML is validated, then pushed into the YAML editor
    and the form panels via ``_populate_forms_from_dict()``.  The
    ``skip_sync`` flag is set to prevent the timer from overwriting the
    freshly imported YAML on the next tick.  If a form panel refuses the
    pasted config (``ValueError``), an error toast says so and the dialog
    stays open.

    Args:
        config_svc: The configuration service (used for validation and
            YAML-to-dict conversion).
        yaml_editor_ref: Shared mutable reference dict containing the
            YAML editor and form panels.
    """
    with ui.dialog() as dialog, ui.card().classes("w-[700px]"):
        ui.label("Import YAML Configuration").classes("text-h6")
        ui.label("Paste your YAML config below to populate the form fields.").classes(
            "text-caption text-grey-7"
        )
        textarea = ui.textarea("YAML content").classes("w-full").props("rows=16")

        def _do_import():
            text = textarea.value
            if not text or not text.strip():
                notify_warning("No YAML content provided")
                return
            error = config_svc.validate_yaml(text)
            if error:
                notify_error(f"Invalid config: {error}")
                return
            # Populate forms from the imported YAML
            data = config_svc.yaml_to_dict(text)
            panels = yaml_editor_ref.get("panels")
            try:
                if data and panels:
                    _populate_forms_from_dict(panels, data)
            except ValueError as e:
                logger.warning("Failed to import pasted config: %s", e)
                notify_error(f"Error: {e}")
                return
            # The editor and the kept keys change only once the forms took the
            # config: an import that fails writes neither the pasted text into
            # the YAML tab nor its keys into the kept keys, and the next tick
            # syncs the forms as the failed import left them.
            editor = yaml_editor_ref.get("editor")
            if editor:
                editor.value = text
            yaml_editor_ref["loaded_config"] = data
            yaml_editor_ref["skip_sync"] = True
            dialog.close()
            logger.info("YAML configuration imported from paste")
            notify_success("Configuration imported into forms")

        with ui.row().classes("justify-end w-full q-mt-sm"):
            ui.button("Cancel", on_click=dialog.close).props("flat")
            ui.button("Import", icon="upload", on_click=_do_import).props(
                "color=primary"
            )
    dialog.open()


def _load_config_dialog(config_svc: ConfigService, yaml_editor_ref: dict):
    """Open a modal dialog listing on-disk config files to load.

    Presents a ``ui.select`` dropdown populated by
    ``ConfigService.list_configs()`` and an optional manual path input.
    On load the file is parsed, serialised back to YAML, and pushed
    into both the editor and the form panels.

    Args:
        config_svc: The configuration service (used for listing and
            loading config files).
        yaml_editor_ref: Shared mutable reference dict containing the
            YAML editor and form panels.
    """
    with ui.dialog() as dialog, ui.card().classes("w-[500px]"):
        ui.label("Load Config File").classes("text-h6")

        # Show available configs
        configs = config_svc.list_configs()
        if configs:
            ui.label("Available configs:").classes("text-subtitle2 q-mt-sm")
            config_select = ui.select(
                options={c["path"]: c["name"] for c in configs},
                label="Select a config file",
            ).classes("w-full")
        else:
            config_select = None
            ui.label("No configs found in default directory.").classes(
                "text-caption text-grey-6"
            )

        path_input = ui.input("Or enter file path").classes("w-full q-mt-sm")

        def _do_load():
            path = path_input.value or (config_select.value if config_select else "")
            if not path:
                notify_warning("No file path specified")
                return
            try:
                data = config_svc.load_config(path)
                # Populate forms from loaded data
                panels = yaml_editor_ref.get("panels")
                if panels:
                    _populate_forms_from_dict(panels, data)
                # The editor and the kept keys change only once the forms took
                # the config: a load that fails writes neither the file into the
                # YAML tab nor its keys into the kept keys, and the next tick
                # syncs the forms as the failed load left them.
                editor = yaml_editor_ref.get("editor")
                if editor:
                    editor.set_from_dict(data)
                yaml_editor_ref["loaded_config"] = data
                yaml_editor_ref["skip_sync"] = True
                dialog.close()
                logger.info("Configuration loaded from file: %s", path)
                notify_success(f"Loaded: {path}")
            except FileNotFoundError as e:
                logger.warning("Failed to load config from %s: %s", path, e)
                notify_error(f"File not found: {path}")
            except ValueError as e:
                logger.warning("Failed to load config from %s: %s", path, e)
                notify_error(f"Error: {e}")

        with ui.row().classes("justify-end w-full q-mt-sm"):
            ui.button("Cancel", on_click=dialog.close).props("flat")
            ui.button("Load", icon="folder_open", on_click=_do_load).props(
                "color=primary"
            )
    dialog.open()


def _save_config_dialog(config_svc: ConfigService, yaml_editor):
    """Open a modal dialog to write the current configuration to disk.

    Re-parses the YAML content at save time (not from a stale closure)
    and first checks it with Import's check,
    ``ConfigService.validate_yaml()``: a config that check refuses, such
    as one without tests, one that is not a mapping or an editor emptied
    since the dialog opened (None included), is not written; its reason
    shows in an error toast and the dialog stays open.  A value only a
    form panel would refuse on Import is not checked.  A metadata that is
    neither a mapping nor null is refused the same way.  Otherwise
    ``metadata.modified_at`` is stamped (a null metadata becomes a mapping
    holding only the stamp) before writing via
    ``ConfigService.save_config()``.

    Args:
        config_svc: The configuration service (used for saving).
        yaml_editor: The ``YamlEditor`` instance (may be ``None``).
    """
    if yaml_editor is None:
        notify_warning("Switch to YAML tab first")
        return
    yaml_content = yaml_editor.value
    if not yaml_content or not yaml_content.strip():
        notify_warning("No configuration to save")
        return

    with ui.dialog() as dialog, ui.card().classes("w-[500px]"):
        ui.label("Save Config File").classes("text-h6")
        path_input = ui.input(
            "File path",
            value="experiment-config/base/my_config.yaml",
        ).classes("w-full")

        def _do_save():
            path = path_input.value
            if not path:
                notify_warning("No file path specified")
                return
            # Parse fresh YAML content at save time (not stale closure); an
            # editor holding None is checked as empty text
            content = yaml_editor.value or ""
            # Refuse what Import's check refuses: nothing is written and the
            # dialog stays open.
            error = config_svc.validate_yaml(content)
            if error:
                notify_error(f"Not saved: {error}")
                return
            data = config_svc.yaml_to_dict(content)
            if not isinstance(data, dict):
                notify_error("Invalid YAML — cannot save")
                return
            # Stamp modified_at before writing; a null metadata becomes a
            # mapping holding only the stamp.  Any other metadata that is not
            # a mapping never gets here: the check above refused it.
            _stamp_modified_at(data)
            try:
                config_svc.save_config(path, data)
                dialog.close()
                logger.info("Configuration saved to file: %s", path)
                notify_success(f"Saved to: {path}")
            except Exception as exc:
                notify_error(f"Error saving: {exc}")

        with ui.row().classes("justify-end w-full q-mt-sm"):
            ui.button("Cancel", on_click=dialog.close).props("flat")
            ui.button("Save", icon="save", on_click=_do_save).props("color=primary")
    dialog.open()


def _auto_navigate_from_topology(
    config_svc: ConfigService,
    _yaml_editor_ref: dict,
    config_path: str,
    test_index_str: str,
    service_id: Any,
    service_name: Any,
) -> None:
    """Auto-load config and navigate to the specified service after topology click.

    Called by a deferred ``ui.timer`` when the user navigates from the topology
    page by clicking on a node.  This function:

    1. Loads the config file from *config_path*
    2. Reads ``tests.<index>`` through ``extract_section_data`` from the
       tests the forms show: the dict entries of the config's ``tests``
       list, as ``_populate_forms_from_dict`` keeps them.  An index that
       names no test (out of range, negative or not a number) gives a
       warning toast, and the first test is used instead (the last one for
       an index past the end).  The warning is sent after the attempt to
       open that test's panel, whether or not a panel opened: with no form
       panels, form panels without a Test editor (its build failed and
       ``error_boundary`` kept the page), a test editor without
       ``open_test``, or an ``open_test`` that returns False, it is sent
       all the same.  Both toasts
       number tests from 1, as the test panels do ("Test #2" is the panel
       "Test 2"); a negative index or one that is not a number is quoted as
       given, and only the log line names the 0-based index the topology
       page sent.
    3. Populates all form panels and the YAML editor from the loaded
       config, then opens the test's accordion panel.  A config with no
       tests empties the test editor, gives one warning toast once the
       config went into the kept keys and into whichever of the forms and
       the YAML editor the page has, and stops there: no test panel opens,
       nothing scrolls and no success toast shows.  A load that fails
       before its warning is due shows only its error toast.
    4. Scrolls to the service within the test and opens its edit window.
       An integer key and a text one that reads alike are two services: when
       1 and "1" both stand in the test, each opens its own
       (``_service_row_position``)
    5. Shows a notification with navigation info; the service's name goes
       into it as text, so markup or a quote in the name shows as written

    Args:
        config_svc: The configuration service for loading config files.
        _yaml_editor_ref: Shared mutable reference dict containing form panels.
        config_path: Filesystem path of the config file to load.
        test_index_str: String representation of the test index to navigate to.
        service_id: The key of the service that was clicked, the integer or
            the text that the config has.
        service_name: The display name of the service node that was clicked;
            its id stands in for a null one.
    """
    import json as _json

    logger.info(
        "Auto-navigating from topology: config_path=%s, test_index=%s, service_id=%s, service_name=%s",
        config_path,
        test_index_str,
        service_id,
        service_name,
    )

    try:
        # Load the config file
        data = config_svc.load_config(config_path)
        logger.debug(f"Loaded config from {config_path} for auto-navigation")

        # Parse test index
        test_index = 0
        index_parsed = True
        try:
            test_index = int(test_index_str) if test_index_str else 0
        except (ValueError, TypeError):
            test_index = 0
            index_parsed = False
        # The test editor keeps only the dict entries of a ``tests`` list
        # (``_populate_forms_from_dict``), so the index is read from those.
        # The topology page sends an index over the raw list, but it cannot
        # render a config with a non-dict entry (parse_config_to_graph raises
        # on one), so the two indexes agree for every index it sends.
        raw_tests = data.get("tests")
        tests = (
            [t for t in raw_tests if isinstance(t, dict)]
            if isinstance(raw_tests, list)
            else []
        )
        requested_test = (
            extract_section_data({"tests": tests}, f"tests.{test_index}")
            if index_parsed and test_index >= 0
            else None
        )
        requested = test_index_str or "0"
        # Each warning is sent below, once the config went into the kept keys
        # and into whichever of the forms and the YAML editor the page has;
        # the missing-test one after the attempt to open the test's panel,
        # whether or not a panel opened.  A load that raises before its
        # warning is sent shows its error toast alone.
        missing_test_warning = None
        if not tests:
            logger.warning(
                "No test at index %s in %s: it has no tests", requested, config_path
            )
        elif requested_test is None:
            missing = (
                f"Test #{test_index + 1}"
                if index_parsed and test_index >= 0
                else f"test {requested!r}"
            )
            test_index = max(0, min(test_index, len(tests) - 1))
            logger.warning(
                "No test at index %s in %s: showing the test at index %d",
                requested,
                config_path,
                test_index,
            )
            missing_test_warning = (
                f"No {missing} in {config_path}: showing Test #{test_index + 1}"
            )

        # Populate forms from loaded data.  The editor and the kept keys change
        # only once the forms took the config: a load that fails writes neither
        # the file into the YAML tab nor its keys into the kept keys, and the
        # next tick syncs the forms as the failed load left them.  Both are
        # written before the target test panel opens, so a failure there
        # leaves the forms, the YAML tab and the kept keys on the same file.
        panels = _yaml_editor_ref.get("panels")
        if panels:
            _populate_forms_from_dict(
                panels, data, open_test_index=test_index if tests else None
            )
        editor = _yaml_editor_ref.get("editor")
        if editor:
            editor.set_from_dict(data)
        _yaml_editor_ref["loaded_config"] = data
        _yaml_editor_ref["skip_sync"] = True
        if not tests:
            notify_warning(f"No test to open in {config_path}: it has no tests")
            return
        if panels:
            test_editor = panels.get("tests")
            if test_editor and hasattr(test_editor, "open_test"):
                test_editor.open_test(test_index)
        if missing_test_warning:
            notify_warning(missing_test_warning)

        # Pre-compute values for safe injection into JavaScript template
        id_text = _text_of(service_id)
        name_text = id_text if service_name is None else str(service_name)
        js_config_path = _json.dumps(config_path)
        js_service_id = _json.dumps(id_text)
        js_service_name = _json.dumps(name_text)
        js_service_id_lower = _json.dumps(id_text.lower())
        js_service_name_lower = _json.dumps(name_text.lower())
        js_test_panel_selector = _json.dumps(f".panther-test-panel-{test_index}")
        js_service_selector = _json.dumps(
            f".panther-field-services-entry-{_dom_token(service_id)}"
        )
        row_position = _service_row_position(
            tests[test_index].get("services"), service_id
        )

        # Scroll to the correct test and service using JavaScript
        # This runs after a short delay to let the UI fully render
        # Quasar expansion panels have an aria-expanded attribute and use .q-expansion__container
        # For reliably opening, we use the value property or click the expansion header
        js_code = f"""
            console.log("=== PANTHER Config Builder Navigation ===");
            console.log("Navigated from topology node click");
            console.log("Config path:", {js_config_path});
            console.log("Test index:", {test_index});
            console.log("Service ID:", {js_service_id});
            console.log("Service Name:", {js_service_name});

            // Phase 1: the server has already opened the correct test panel.
            // The browser only scrolls/highlights after Vue/Quasar updates.
            setTimeout(function() {{
                var targetExp = document.querySelector({js_test_panel_selector});
                if (targetExp) {{
                    var rect = targetExp.getBoundingClientRect();
                    var scrollTarget = window.scrollY + rect.top - 100;
                    window.scrollTo({{top: scrollTarget, behavior: 'smooth'}});
                    console.log("Scrolled to test panel at y:", scrollTarget);

                    // Open nested form sections inside the target test so service rows are reachable.
                    var nestedHeaders = targetExp.querySelectorAll('.q-expansion__header');
                    nestedHeaders.forEach(function(header, idx) {{
                        if (idx === 0) return;  // skip the test panel header itself
                        var expanded = header.getAttribute('aria-expanded');
                        var item = header.closest('.q-expansion-item');
                        var isExpanded = expanded === 'true' ||
                            (item && item.classList.contains('q-expansion-item--expanded'));
                        if (!isExpanded) {{
                            header.click();
                        }}
                    }});

                    function expandNestedSections() {{
                        targetExp.querySelectorAll('.q-expansion__header').forEach(function(header, idx) {{
                            if (idx === 0) return;
                            var expanded = header.getAttribute('aria-expanded');
                            var item = header.closest('.q-expansion-item');
                            var isExpanded = expanded === 'true' ||
                                (item && item.classList.contains('q-expansion-item--expanded'));
                            if (!isExpanded) {{
                                header.click();
                            }}
                        }});
                    }}

                    function highlightTarget(target) {{
                        target.scrollIntoView({{behavior: 'smooth', block: 'center'}});
                        target.style.backgroundColor = '#fff3cd';
                        target.style.boxShadow = '0 0 0 2px #ffc107';
                        target.style.borderRadius = '4px';
                        target.style.transition = 'background-color 2s, box-shadow 2s';
                        setTimeout(function() {{
                            target.style.backgroundColor = '';
                            target.style.boxShadow = '';
                        }}, 4000);
                    }}

                    function findFallbackTarget() {{
                        if (!{js_service_id}) return null;
                        var allElements = targetExp.querySelectorAll('*:not(script):not(style)');
                        for (var i = 0; i < allElements.length; i++) {{
                            var el = allElements[i];
                            var text = (el.textContent || el.value || '').toLowerCase();
                            if (text.includes({js_service_id_lower}) || text.includes({js_service_name_lower})) {{
                                return el.closest('.panther-field-services-entry') ||
                                    el.closest('.q-field') ||
                                    el.closest('.q-item') ||
                                    el;
                            }}
                        }}
                        return null;
                    }}

                    // Phase 2: wait for nested sections and service rows to render, then exact-match the clicked service.
                    var attempts = 0;
                    var maxAttempts = 20;
                    var servicePoll = setInterval(function() {{
                        attempts += 1;
                        expandNestedSections();

                        var exactServiceRow = targetExp.querySelectorAll({js_service_selector})[{row_position}];
                        if (exactServiceRow) {{
                            clearInterval(servicePoll);
                            highlightTarget(exactServiceRow);
                            console.log("Highlighted exact service field:", {js_service_id});

                            var editButton = exactServiceRow.querySelector('.panther-entry-edit-button');
                            if (editButton) {{
                                setTimeout(function() {{
                                    editButton.click();
                                    console.log("Opened edit dialog for exact service:", {js_service_id});
                                }}, 150);
                            }} else {{
                                console.log("Exact service row found, but no edit button was available:", {js_service_id});
                            }}
                            return;
                        }}

                        if (attempts >= maxAttempts) {{
                            clearInterval(servicePoll);
                            var fallbackTarget = findFallbackTarget();
                            if (fallbackTarget) {{
                                highlightTarget(fallbackTarget);
                                console.log("Highlighted fallback service field:", {js_service_id});
                            }} else {{
                                var rect = targetExp.getBoundingClientRect();
                                var scrollTarget = window.scrollY + rect.top - 100;
                                window.scrollTo({{top: scrollTarget, behavior: 'smooth'}});
                                console.log("Could not find service field for:", {js_service_id_lower});
                            }}
                        }}
                    }}, 250);
                }} else {{
                    console.warn("Could not find test panel selector:", {js_test_panel_selector});
                    var testsContainer = document.querySelector('.panther-test-list');
                    if (testsContainer) {{
                        var rect = testsContainer.getBoundingClientRect();
                        var scrollTarget = window.scrollY + rect.top - 100;
                        window.scrollTo({{top: scrollTarget, behavior: 'smooth'}});
                    }}
                }}
            }}, 500);

            // Show floating notification in the browser.  The service name
            // goes into its slot as text, so markup in it shows as written.
            setTimeout(function() {{
                var navInfo = document.createElement('div');
                navInfo.id = 'panther-nav-notification';
                navInfo.style.cssText = 'position:fixed; top:20px; right:20px; z-index:9999; background:#4caf50; color:white; padding:15px 22px; border-radius:8px; box-shadow:0 4px 15px rgba(0,0,0,0.3); font-size:14px; max-width:420px; line-height:1.5;';
                navInfo.innerHTML = '✓ <b>Navigated from Topology</b><br>Service: <b class="panther-nav-service"></b><br>Test: <b>#{test_index + 1}</b><br><small style="opacity:0.8">Scroll to the highlighted field above</small>';
                navInfo.querySelector('.panther-nav-service').textContent = {js_service_name};
                document.body.appendChild(navInfo);
                setTimeout(function() {{
                    var el = document.getElementById('panther-nav-notification');
                    if (el) el.remove();
                }}, 8000);
            }}, 2000);
        """

        # Use ui.run_javascript for nicegui 1.x/2.x compatibility
        ui.run_javascript(js_code)

        # Show notification
        test_display_index = test_index + 1
        msg = f"Loaded config from topology: {name_text} → Test #{test_display_index}"
        if id_text:
            msg = f"Loaded config from topology: {name_text} ({id_text}) → Test #{test_display_index}"
        # Top, not the helpers' top right: the banner above holds that corner.
        ui.notify(msg, type="positive", position="top")
        logger.info("Auto-navigation complete: %s", msg)

    except FileNotFoundError as e:
        logger.error("Config file not found during auto-navigation: %s", e)
        notify_error(f"Config file not found: {config_path}")
    except ValueError as e:
        logger.error("Error loading config during auto-navigation: %s", e)
        notify_error(f"Error loading config: {e}")
    except Exception as e:
        logger.error("Auto-navigation error: %s", e, exc_info=True)
        notify_error(f"Navigation error: {e}")
