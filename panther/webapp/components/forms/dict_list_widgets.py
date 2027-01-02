"""DictListWidgets — custom NiceGUI widgets for Dict and List[BaseModel] fields.

Provides three widget classes for complex Pydantic field types that cannot
be rendered as simple scalar inputs by ``PydanticForm``.  These widgets
are used throughout the PANTHER (Protocol ANalysis and Testing Harness for
Extensible Research) config builder to edit structured configuration data:

* ``KeyValueEditor`` — edits ``Dict[str, str]`` / ``Dict[str, Any]`` fields,
  and a bare ``dict`` field whose default is a non-empty mapping of text to
  text, as a dynamic list of key-value input rows.  A loaded value keeps its
  kind until it is edited.
* ``KeyedModelEditor`` — edits ``Dict[str, BaseModel]`` fields as a table
  of named entries with add/edit/delete dialogs.
* ``ModelListEditor`` — edits ``List[BaseModel]`` fields as an indexed list
  with add/edit/delete dialogs.

All three widgets expose a common interface:

- ``.get_value()`` — returns current data for YAML serialization.
- ``.set_value(data)`` — loads data (e.g. from parsed YAML or form sync).

The module also contains ``create_widget_for_field()``, the factory
function that ``PydanticForm`` calls to instantiate the correct widget
based on the ``ComplexFieldInfo.category`` classification.
"""

from __future__ import annotations

import copy
import datetime
import logging
import re
import reprlib
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any

from nicegui import ui
from pydantic import BaseModel, ValidationError

from panther.webapp.components.forms.form_models import ComplexFieldInfo

logger = logging.getLogger(__name__)

#: Stands for "no value given" where None is a value a file can give.
_NOTHING = object()

#: The CSS class of each line about a loaded value. A load opens the sections
#: around such a line (``PydanticForm.open_to_notes``).
NOTE_COLOUR = "text-orange-9"

#: The kinds of value YAML reads and writes besides lists, sets and mappings.
_YAML_LEAVES = (str, int, float, bytes, datetime.date, type(None))


def _dom_token(value: Any) -> str:
    """Return a stable CSS-class-safe token for generated form anchors."""
    token = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(value or "").strip()).strip("-")
    return token.lower() or "unnamed"


def copy_for_yaml(value: Any) -> Any:
    """Build a loaded value anew, so that YAML writes text it can load again.

    YAML reads ``!!pairs`` and ``!!omap`` as tuples in a list, writes a tuple
    with a tag of Python's own, and its safe loader refuses that tag. A value
    the file repeats by an anchor is one object in several places; a copy for
    each place keeps generated anchors out of the text.

    Args:
        value: The value as loaded.

    Returns:
        A copy that shares nothing with it, with each tuple written as a list
        and each Enum member, such as a model's default, as its value.
    """
    if isinstance(value, dict):
        return {copy.deepcopy(key): copy_for_yaml(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [copy_for_yaml(item) for item in value]
    if isinstance(value, Enum):
        return value.value
    return copy.deepcopy(value)


def held_text(value: Any, refusal: str | None) -> str:
    """Say in one line that a loaded value is kept, and why a model refuses it.

    Args:
        value: The value as loaded.
        refusal: Why the model refuses the value, or None when it does not.

    Returns:
        The line, which names the value as Python writes it, and None as null.
    """
    named = "null" if value is None else repr(value)
    if refusal is None:
        return f"{named}, as loaded"
    return f"{named} is refused: {refusal}"


def note_in(container: Any, css_prefix: str = "pf") -> Callable[[str | None], None]:
    """Return what shows a line about a loaded value in an element.

    The line exists only while there is something to say. It replaces the one
    shown before, and None takes that one away.

    Args:
        container: The element that takes the line.
        css_prefix: The prefix of the line's own CSS class.

    Returns:
        A function that takes the text to show, or None for no line.
    """
    shown: list[ui.label] = []

    def _show(text: str | None) -> None:
        if shown and shown[0].text == text:
            return
        while shown:
            shown.pop().delete()
        if text:
            with container:
                shown.append(
                    ui.label(text).classes(
                        f"w-full text-caption {NOTE_COLOUR} {css_prefix}-field-note"
                    )
                )

    return _show


def _is_plain(value: Any) -> bool:
    """Tell whether a value is one YAML can give, with all that it holds."""
    if isinstance(value, Enum):
        return False
    if isinstance(value, dict):
        return all(_is_plain(key) and _is_plain(own) for key, own in value.items())
    if isinstance(value, (list, tuple, set)):
        return all(map(_is_plain, value))
    return isinstance(value, _YAML_LEAVES)


def with_given_values(dumped: Any, given: Any) -> Any:
    """Put the values a model was given in place of those it made from them.

    Args:
        dumped: The value as the model dumps it.
        given: The value as it was given to the model.

    Returns:
        A copy of the given value. A mapping also has what the model added to
        it, such as the default of each field left out, and the order of the
        dump. One with a key the model read as another, such as binary data read
        as text, is a copy of the given mapping alone.
    """
    if (
        not isinstance(dumped, dict)
        or not isinstance(given, dict)
        or any(key not in dumped for key in given)
    ):
        return copy_for_yaml(given)
    return {
        key: with_given_values(item, given[key]) if key in given else item
        for key, item in dumped.items()
    }


def dump_as_loaded(model: BaseModel) -> dict[str, Any]:
    """Dump a model to plain values for YAML; infinity and NaN stay numbers.

    A form keeps a plugin's own fields as undeclared keys of the base model.
    Pydantic's JSON mode would write None for an infinity, text for a date or a
    number used as a key, and a list for a set. YAML can write each of them, so
    an undeclared key is given back as it was loaded, but for a tuple, which
    becomes a list. So is a declared mapping of values YAML can give, such as an
    implementation's ``version_config``.

    Args:
        model: The model to dump.

    Returns:
        The declared fields of the model's ``model_dump(mode="json")``, with each
        infinity and NaN in its place, and a copy of the undeclared keys, those
        of a nested model included. A model that holds binary data JSON has no
        form for gives its declared fields as Python values instead.
    """

    def keep(dumped: Any, value: Any) -> Any:
        if dumped is None and isinstance(value, float):
            return value
        if isinstance(value, bytes):
            # JSON mode gives text for binary data that can be read as text
            return value
        if isinstance(value, BaseModel) and isinstance(dumped, dict):
            fields = type(value).model_fields
            return {
                **{
                    key: keep(item, getattr(value, key)) if key in fields else item
                    for key, item in dumped.items()
                },
                **copy_for_yaml(value.model_extra or {}),
            }
        if isinstance(value, dict) and _is_plain(value):
            return copy_for_yaml(value)
        # Two keys may become one text in the dump; then none can be paired
        if (
            isinstance(dumped, dict)
            and isinstance(value, dict)
            and len(dumped) == len(value)
        ):
            return {
                key: keep(item, own)
                for (key, item), own in zip(dumped.items(), value.values())
            }
        if isinstance(dumped, list) and isinstance(value, (list, tuple)):
            return [keep(item, own) for item, own in zip(dumped, value)]
        return dumped

    try:
        dumped = model.model_dump(mode="json")
    except ValueError:
        # Binary data that is no text has no form in JSON, but one in YAML
        dumped = copy_for_yaml(model.model_dump())
    return keep(dumped, model)


def _plugin_config_class(
    element_type: type[BaseModel], item: dict
) -> type[BaseModel] | None:
    """Return the config class of the plugin a loaded entry names.

    An execution environment names its plugin in the field that has a plugin
    select, a service in its ``implementation`` section.

    Args:
        element_type: The entry's model.
        item: The loaded entry.

    Returns:
        The class a run reads the entry with, or None when the entry names no
        plugin that has one, or is of a model without plugins.
    """
    from panther.config.core.models.service import ServiceConfig
    from panther.plugins.core.plugin_config_resolver import get_plugin_config_resolver

    resolver = get_plugin_config_resolver()
    if issubclass(element_type, ServiceConfig):
        implementation = item.get("implementation")
        protocol = item.get("protocol")
        if not isinstance(implementation, dict) or not isinstance(protocol, dict):
            return None
        return resolver.resolve_service_config_class(
            implementation.get("type"), protocol.get("name"), implementation.get("name")
        )
    for name, field in element_type.model_fields.items():
        extra = field.json_schema_extra
        if isinstance(extra, dict) and extra.get("widget_type") == "plugin_select":
            plugin_name = item.get(name)
            if not isinstance(plugin_name, str):
                return None
            return resolver.resolve_environment_config_class(
                plugin_name, extra.get("plugin_type", "")
            )
    return None


def _plugin_defaults(
    element_type: type[BaseModel], item: dict
) -> tuple[dict[str, Any], dict[str, str]]:
    """Return its plugin's defaults for the fields a loaded entry leaves out.

    A plugin's config class may give a field of the element type another
    default (memcheck's ``output_format`` is ``"xml"``, the base's ``"json"``;
    panther_ivy's ``timeout`` is 120, a service's 60). Loading a file reads the
    entry through that class, so an editor that built the entry from the
    element type alone would save the base's default instead.

    Args:
        element_type: The entry's model; only an execution environment or a
            service has plugin defaults.
        item: The loaded entry.

    Returns:
        The default of each field that both models declare and the entry does
        not give, none when the entry names no plugin with a config class; and
        why each default that cannot be made is missing, by field name.
    """
    try:
        config_class = _plugin_config_class(element_type, item)
    except Exception as exc:
        logger.debug("The lookup of a config class raised", exc_info=True)
        return {}, {"its config class": str(exc)}
    defaults: dict[str, Any] = {}
    failed: dict[str, str] = {}
    if config_class is None:
        return defaults, failed
    for field_name, field in config_class.model_fields.items():
        if (
            field_name not in element_type.model_fields
            or field_name in item
            or field.is_required()
        ):
            continue
        try:
            defaults[field_name] = field.get_default(call_default_factory=True)
        except Exception as exc:
            logger.debug("The default of %s raised", field_name, exc_info=True)
            failed[field_name] = str(exc)
    return defaults, failed


def _build_with_defaults(
    element_type: type[BaseModel], item: dict
) -> tuple[BaseModel, dict[str, str]]:
    """Build an entry, with its plugin's defaults where it is silent.

    Args:
        element_type: The entry's model.
        item: The entry.

    Returns:
        The entry; and why each default that cannot be made, or that the
        element type refuses for this entry, is left out, by field name.

    Raises:
        ValidationError: The model refuses the entry without any default.
    """
    defaults, failed = _plugin_defaults(element_type, item)
    try:
        model = element_type(**item, **defaults)
    except ValidationError:
        model = element_type(**item)
        used: dict[str, Any] = {}
        for name, default in defaults.items():
            try:
                model = element_type(**item, **used, **{name: default})
                used[name] = default
            except ValidationError as exc:
                failed[name] = refusal_text(exc)
    return model, failed


def _build_loaded_entry(element_type: type[BaseModel], item: dict) -> BaseModel:
    """Build a loaded entry, with its plugin's defaults where it is silent.

    A default that cannot be made, or that the element type refuses for this
    entry, is left out, and one warning names the plugin and each such default.

    Args:
        element_type: The entry's model.
        item: The loaded entry.

    Returns:
        The entry. Its ``model_fields_set`` holds the fields the entry gives,
        without those a plugin's default filled in.

    Raises:
        ValidationError: The model refuses the entry without any default.
    """
    model, failed = _build_with_defaults(element_type, item)
    if failed:
        implementation = item.get("implementation")
        plugin = implementation if isinstance(implementation, dict) else item
        logger.warning(
            "Plugin %s: left out each default that cannot be used: %s",
            plugin.get("name") or plugin.get("type"),
            "; ".join(f"{name} ({reason})" for name, reason in failed.items()),
        )
    _mark_given(model, set(item))
    return model


def _mark_given(model: BaseModel, given: set[str]) -> None:
    """Leave in a model's ``model_fields_set`` only the declared fields given."""
    model.model_fields_set.difference_update(set(type(model).model_fields) - given)


def refusal_text(exc: Exception) -> str:
    """Say in one line why a loaded entry was refused.

    Args:
        exc: What the model or the page raised.

    Returns:
        The place and the reason of each refused value, without the value, or
        the text of another error.
    """
    if not isinstance(exc, ValidationError):
        return str(exc)
    return "; ".join(
        ": ".join(filter(None, [".".join(map(str, error["loc"])), error["msg"]]))
        for error in exc.errors()
    )


@dataclass(frozen=True)
class _LoadedEntry:
    """An entry an editor holds, with the mapping it was loaded from.

    A window that saves the entry puts a new model in its place, which has none.

    Attributes:
        model: The entry as its model built it.
        given: The entry as loaded.
    """

    model: BaseModel
    given: dict


def _dump_entry(entry: BaseModel, loaded: list[_LoadedEntry]) -> dict[str, Any]:
    """Dump an entry, with each value it was loaded with as the file gives it.

    Args:
        entry: The entry.
        loaded: The entries an editor built since its last load.
    """
    dumped = dump_as_loaded(entry)
    for each in loaded:
        if each.model is entry:
            return with_given_values(dumped, each.given)
    return dumped


def _tell_kept_whole(value: Any, kind: str) -> None:
    """Show a loaded value that holds no entries; null and none show nothing.

    Args:
        value: The loaded value, or ``_NOTHING``.
        kind: What the value should be, such as "mapping".
    """
    if value is _NOTHING or value is None:
        return
    ui.label(
        f"The loaded value is no {kind}. It is saved as loaded "
        f"until an entry is added: {value!r}"
    ).classes(f"text-caption {NOTE_COLOUR}")


def _tell_refused(refusal: str) -> None:
    """Show, in an entry's row, why the page cannot build the entry."""
    ui.label(
        f"This page cannot build this entry, so it is saved as loaded: {refusal}"
    ).classes(f"text-caption {NOTE_COLOUR} flex-grow panther-entry-refused")


def _entry_name(loaded: Any) -> str:
    """Name a refused entry in its row: by its type, or by a short form of it."""
    entry_type = loaded.get("type") if isinstance(loaded, dict) else None
    if isinstance(entry_type, str) and entry_type:
        return entry_type
    return "null" if loaded is None else reprlib.repr(loaded)


def _plugin_refusal(element_type: type[BaseModel], entry: BaseModel) -> str | None:
    """Say why its plugin's config class refuses an entry the element type accepts.

    The element type keeps a plugin's own field as it was written. A run reads
    the entry with the plugin's class.

    Args:
        element_type: The entry's model.
        entry: The entry.

    Returns:
        The reason, or None when the class accepts the entry, or when the entry
        names no plugin that has one.
    """
    item = entry.model_dump()
    try:
        config_class = _plugin_config_class(element_type, item)
        if config_class is not None:
            config_class(**item)
    except ValidationError as exc:
        return refusal_text(exc)
    except Exception:
        # The warning at the load named it
        logger.debug("No config class to read an entry with", exc_info=True)
    return None


def _cell_text(value: Any) -> str:
    """Return what a cell of a row shows: a text, a number, a switch, or nothing."""
    if isinstance(value, str):
        return value
    return str(value) if isinstance(value, (int, float)) else ""


@dataclass(eq=False)
class _Row:
    """A row of a key-value editor.

    Attributes:
        key: The name as loaded, or the text typed for it.
        value: The value as loaded, or the text typed for it.
        has_loaded_key: Whether the name is still the loaded one. Then an empty
            name counts as one.
        show_note: Shows a line in the row, or none for None.
    """

    key: Any = ""
    value: Any = ""
    has_loaded_key: bool = False
    show_note: Callable[[str | None], None] = lambda text: None

    def has_name(self) -> bool:
        """Tell whether the row has a name to save its value by."""
        return self.has_loaded_key or self.key != ""


class KeyValueEditor:
    """Editor for ``Dict[str, str]`` and ``Dict[str, Any]`` fields.

    A bare ``dict`` field whose default is a non-empty mapping of text to text
    gets this editor too.

    Renders as a list of key-value input rows with add/delete controls.

    An input holds text only. A row shows a loaded number or switch as text and
    any other loaded value that is no text, such as null or a list, as an empty
    input; a line in the row names the value, and says why the model refuses it
    when the model does. The value keeps its kind until the user edits it, and
    then it is the text typed, also when that is the text shown before. A name
    follows the same rule, and a loaded name that is empty is kept.

    A row without a name, and one whose name a later row has too, is not saved,
    and says so. A loaded value that is no mapping, null included, is given back
    until a row is added. A line names it, but for a null the model accepts.
    """

    def __init__(
        self,
        field_name: str,
        description: str = "",
        initial: dict | None = None,
        read: Callable[[Any], tuple[Any, str | None]] | None = None,
    ) -> None:
        """Render the editor.

        Args:
            field_name: The name of the field, shown as the editor's label.
            description: A text shown below the label.
            initial: The mapping to open with. None opens without a row; a null
                that a file gives is set with :meth:`set_value`.
            read: Reads a value of the field as its model does, and gives the
                value and None, or the value as given and why the model refuses
                it. Without it no value counts as refused.
        """
        self.field_name = field_name
        self._read = read or (lambda value: (value, None))
        self._load({} if initial is None else initial)

        with ui.column().classes("w-full"):
            ui.label(field_name.replace("_", " ").title()).classes(
                "text-subtitle2 text-grey-8"
            )
            if description:
                ui.label(description).classes("text-caption text-grey-6 q-mb-xs")
            self._container = ui.column().classes("w-full gap-1")
            ui.button("Add row", icon="add", on_click=self._add_row).props(
                "flat dense size=sm"
            )
        self._refresh()

    def _load(self, data: Any) -> None:
        """Take over a loaded value, normally a mapping."""
        is_mapping = isinstance(data, dict)
        self._rows = (
            [_Row(key, value, has_loaded_key=True) for key, value in data.items()]
            if is_mapping
            else []
        )
        # The loaded value when it is no mapping.
        self._loaded_other: Any = _NOTHING if is_mapping else data

    def _refresh(self) -> None:
        self._container.clear()
        with self._container:
            if self._loaded_other is not _NOTHING:
                _, refusal = self._read(self._loaded_other)
                if self._loaded_other is not None or refusal is not None:
                    note_in(self._container)(held_text(self._loaded_other, refusal))
            for idx, row in enumerate(self._rows):
                with ui.row().classes("w-full items-center gap-1") as element:
                    ui.input(
                        "Key",
                        value=_cell_text(row.key),
                        on_change=lambda e, i=idx: self._update_key(i, e.value),
                    ).classes("w-1/3")
                    ui.input(
                        "Value",
                        value=_cell_text(row.value),
                        on_change=lambda e, i=idx: self._update_value(i, e.value),
                    ).classes("w-1/2")
                    ui.button(
                        icon="close",
                        on_click=lambda _, i=idx: self._remove_row(i),
                    ).props("flat dense round size=sm color=negative")
                row.show_note = note_in(element)
        self._tell_rows()

    def _tell_rows(self) -> None:
        """Show in each row what its inputs do not say, and leave the inputs alone."""
        for idx, row in enumerate(self._rows):
            row.show_note(self._note_of(row, self._rows[idx + 1 :]))

    def _note_of(self, row: _Row, later: list[_Row]) -> str | None:
        """Return the line of a row, or None when its inputs say all of it."""
        if not row.has_name():
            return "This row has no name, so it is not saved."
        if any(other.has_name() and other.key == row.key for other in later):
            return "A later row has the same name, so this row is not saved."
        if isinstance(row.key, str) and row.key and isinstance(row.value, str):
            return None
        pair = {row.key: row.value}
        _, refusal = self._read(pair)
        if isinstance(row.key, str) and row.key:
            return held_text(row.value, refusal)
        return held_text(pair, refusal)

    def _update_key(self, idx: int, value: str) -> None:
        if idx < len(self._rows):
            self._rows[idx].key = value or ""
            self._rows[idx].has_loaded_key = False
            self._tell_rows()

    def _update_value(self, idx: int, value: str) -> None:
        if idx < len(self._rows):
            self._rows[idx].value = value or ""
            self._tell_rows()

    def _add_row(self) -> None:
        # An added row takes the place of a loaded value that had none.
        self._loaded_other = _NOTHING
        self._rows.append(_Row())
        self._refresh()

    def _remove_row(self, idx: int) -> None:
        if idx < len(self._rows):
            self._rows.pop(idx)
            self._refresh()

    def get_value(self) -> Any:
        """Return the rows that have a name as a dict.

        Of two rows with one name the last one counts. A loaded value that was
        no mapping is given back while there is no row.
        """
        if self._loaded_other is not _NOTHING:
            return copy_for_yaml(self._loaded_other)
        return copy_for_yaml(
            {row.key: row.value for row in self._rows if row.has_name()}
        )

    def set_value(self, data: Any) -> None:
        """Load data from a dict, or keep another value."""
        self._load(data)
        self._refresh()


class KeyedModelEditor:
    """Editor for ``Dict[str, BaseModel]`` fields.

    Renders as a table of entries with key, summary, and edit/delete controls.
    An "Add entry" button opens a dialog for the key + model fields.

    A loaded entry the model refuses stays in the table under its key, with the
    reason and without an edit button, and is given back as it was loaded. So is
    a loaded value that is no mapping of entries, null included, while the table
    has no entry.
    """

    def __init__(  # noqa: D107
        self,
        field_name: str,
        value_type: type[BaseModel],
        description: str = "",
        initial: dict | None = None,
        key_generator: Callable[[dict], str] | None = None,
        dialog_factory: Callable | None = None,
        edit_dialog_factory: Callable | None = None,
    ):
        self.field_name = field_name
        self.value_type = value_type
        self._key_generator = key_generator
        self._dialog_factory = dialog_factory
        self._edit_dialog_factory = edit_dialog_factory
        self._load({} if initial is None else initial)

        with ui.column().classes("w-full"):
            ui.label(field_name.replace("_", " ").title()).classes(
                "text-subtitle2 text-grey-8"
            )
            if description:
                ui.label(description).classes("text-caption text-grey-6 q-mb-xs")
            self._container = ui.column().classes("w-full gap-1")
            ui.button("Add entry", icon="add", on_click=self._open_add_dialog).props(
                "flat dense size=sm"
            )
        self._refresh()

    def _load(self, data: Any) -> None:
        """Take over loaded entries, keeping what the model refuses as it is.

        Args:
            data: The loaded value, normally a mapping of keys to entries, each
                a mapping or an instance of the model.
        """
        # Each entry: an instance of the model, or what was loaded when the model
        # refuses it, and then the reason under its key in _refusals.
        self._entries: dict[Any, Any] = {}
        self._refusals: dict[Any, str] = {}
        self._loaded: list[_LoadedEntry] = []
        # The loaded value when it is no mapping of entries.
        self._loaded_other: Any = _NOTHING
        if not isinstance(data, dict):
            self._loaded_other = data
            return
        for key, value in data.items():
            try:
                self._entries[key] = self._build_entry(value)
            except Exception as exc:
                logger.warning(
                    "Failed to parse %s entry %s; it is kept as loaded",
                    self.field_name,
                    key,
                    exc_info=True,
                )
                self._entries[key] = value
                self._refusals[key] = refusal_text(exc)

    def _build_entry(self, value: Any) -> BaseModel:
        """Build a loaded entry, with its plugin's defaults where it is silent."""
        if isinstance(value, _LoadedEntry):
            self._loaded.append(value)
            return value.model
        if isinstance(value, BaseModel):
            return value
        if not isinstance(value, dict):
            raise TypeError("it is not a mapping")
        given = copy.deepcopy(value)
        model = _build_loaded_entry(self.value_type, value)
        self._loaded.append(_LoadedEntry(model, given))
        return model

    def _refresh(self):
        self._container.clear()
        with self._container:
            if not self._entries:
                ui.label("No entries").classes("text-caption text-grey-5 q-py-xs")
                _tell_kept_whole(self._loaded_other, "mapping")
                return
            # An added entry takes the place of a loaded value that had none.
            self._loaded_other = _NOTHING
            for key in list(self._entries.keys()):
                model = self._entries[key]
                refusal = self._refusals.get(key)
                with ui.row().classes(
                    "w-full items-center gap-2 q-py-xs "
                    f"panther-field-{_dom_token(self.field_name)}-entry "
                    f"panther-field-{_dom_token(self.field_name)}-entry-{_dom_token(key)}"
                ):
                    ui.label(str(key)).classes("text-weight-medium").style(
                        "min-width: 100px"
                    )
                    if refusal is None:
                        ui.label(self._summarize(model)).classes(
                            "text-caption text-grey-6 flex-grow"
                        )
                        ui.button(
                            icon="edit",
                            on_click=lambda _, k=key: self._open_edit_dialog(k),
                        ).props("flat dense round size=sm").classes(
                            "panther-entry-edit-button"
                        )
                    else:
                        _tell_refused(refusal)
                    ui.button(
                        icon="close",
                        on_click=lambda _, k=key: self._remove_entry(k),
                    ).props("flat dense round size=sm color=negative")

    def _summarize(self, model: BaseModel) -> str:
        """Generate a short summary of model fields."""
        data = model.model_dump()
        parts = []
        for k, v in list(data.items())[:3]:
            if v is not None and v != "" and v != [] and v != {}:
                parts.append(f"{k}={v}")
        return ", ".join(parts) if parts else "(empty)"

    def _open_add_dialog(self):
        if self._dialog_factory:
            self._dialog_factory(
                value_type=self.value_type,
                entries=self._entries,
                key_generator=self._key_generator,
                on_add=self._refresh,
            )
            return

        from panther.webapp.components.forms.pydantic_form import PydanticForm

        with ui.dialog() as dialog, ui.card().classes("w-[600px]"):
            ui.label("Add entry").classes("text-h6")
            if self._key_generator is None:
                key_input = ui.input("Key").classes("w-full")
            else:
                key_input = None
                ui.label("Key auto-generated from implementation + role").classes(
                    "text-caption text-grey-6"
                )
            form = PydanticForm(self.value_type)

            def _save():
                data = form.get_value()
                if self._key_generator:
                    key = self._key_generator(data)
                else:
                    key = key_input.value
                if not key:
                    ui.notify("Key is required", type="warning")
                    return
                if key in self._entries:
                    ui.notify(f"Key '{key}' already exists", type="warning")
                    return
                try:
                    self._entries[key] = self.value_type(**data)
                except Exception:
                    logger.warning("Failed to create entry", exc_info=True)
                    ui.notify("Failed to create entry", type="negative")
                    return
                dialog.close()
                self._refresh()

            with ui.row().classes("justify-end w-full q-mt-sm"):
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Add", on_click=_save).props("color=primary")
        dialog.open()

    def _open_edit_dialog(self, key: str):
        if key in self._refusals:
            return
        if self._edit_dialog_factory:
            self._edit_dialog_factory(
                value_type=self.value_type,
                entries=self._entries,
                key_generator=self._key_generator,
                on_save=self._refresh,
                edit_key=key,
            )
            return

        from panther.webapp.components.forms.pydantic_form import PydanticForm

        model = self._entries.get(key)
        if model is None:
            return
        with ui.dialog() as dialog, ui.card().classes("w-[600px]"):
            ui.label(f"Edit: {key}").classes("text-h6")
            form = PydanticForm(self.value_type, instance=model)

            def _save():
                try:
                    data = form.get_value()
                    self._entries[key] = self.value_type(**data)
                except Exception:
                    logger.warning("Failed to update entry %s", key, exc_info=True)
                    ui.notify(f"Failed to update entry '{key}'", type="negative")
                    return
                dialog.close()
                self._refresh()

            with ui.row().classes("justify-end w-full q-mt-sm"):
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Save", on_click=_save).props("color=primary")
        dialog.open()

    def _remove_entry(self, key: str):
        self._entries.pop(key, None)
        self._refusals.pop(key, None)
        self._refresh()

    def get_value(self) -> Any:
        """Return current data as {key: model_dump()}.

        An entry gives each value it was loaded with as the file gives it, until
        its window saves it. An entry the model refuses is given back as it was
        loaded, and so is a loaded value that was no mapping while there is no
        entry.
        """
        if not self._entries and self._loaded_other is not _NOTHING:
            return copy_for_yaml(self._loaded_other)
        return {
            key: (
                copy_for_yaml(entry)
                if key in self._refusals
                else _dump_entry(entry, self._loaded)
            )
            for key, entry in self._entries.items()
        }

    def get_state(self) -> Any:
        """Return a copy of the entries as held, to load into another editor.

        Returns:
            Any: The entries by key. Unlike the dicts of :meth:`get_value`, an entry
            here still says in its ``model_fields_set`` which settings it gives.
        """
        if not self._entries:
            return self.get_value()
        given = {id(each.model): each for each in self._loaded}
        return copy.deepcopy(
            {key: given.get(id(entry), entry) for key, entry in self._entries.items()}
        )

    def set_value(self, data: Any):
        """Load data from a dict of {key: dict_data}, or keep another value."""
        self._load(data)
        self._refresh()


@dataclass(frozen=True)
class _RefusedEntry:
    """An entry of a loaded list that the model refuses.

    Attributes:
        loaded: The entry as loaded.
        refusal: Why the model refuses it.
    """

    loaded: Any
    refusal: str


class ModelListEditor:
    """Editor for ``List[BaseModel]`` fields.

    Renders as summary rows with edit/delete buttons and an "Add" button.

    A loaded entry the model refuses stays at its place in the list, with the
    reason and without an edit button, and is given back as it was loaded. So is
    a loaded value that is no list, null included, while the list has no entry.
    An entry that only its plugin refuses can be edited, and its row says why it
    is refused.
    """

    def __init__(  # noqa: D107
        self,
        field_name: str,
        element_type: type[BaseModel],
        description: str = "",
        initial: list | None = None,
    ):
        self.field_name = field_name
        self.element_type = element_type
        self._load([] if initial is None else initial)

        with ui.column().classes("w-full"):
            ui.label(field_name.replace("_", " ").title()).classes(
                "text-subtitle2 text-grey-8"
            )
            if description:
                ui.label(description).classes("text-caption text-grey-6 q-mb-xs")
            self._container = ui.column().classes("w-full gap-1")
            ui.button("Add", icon="add", on_click=self._open_add_dialog).props(
                "flat dense size=sm"
            )
        self._refresh()

    def _load(self, data: Any) -> None:
        """Take over loaded entries, keeping what the model refuses as it is.

        Args:
            data: The loaded value, normally a list of entries, each a mapping
                or an instance of the model.
        """
        self._entries: list[BaseModel | _RefusedEntry] = []
        # Each entry put to its plugin since this load, with the answer.
        self._plugin_answers: list[tuple[BaseModel, str | None]] = []
        self._loaded: list[_LoadedEntry] = []
        # The loaded value when it is no list of entries.
        self._loaded_other: Any = _NOTHING
        if not isinstance(data, list):
            self._loaded_other = data
            return
        for item in data:
            try:
                self._entries.append(self._build_entry(item))
            except Exception as exc:
                logger.warning(
                    "Failed to parse %s list item; it is kept as loaded",
                    self.field_name,
                    exc_info=True,
                )
                self._entries.append(_RefusedEntry(item, refusal_text(exc)))

    def _build_entry(self, item: Any) -> BaseModel:
        """Build a loaded entry, with its plugin's defaults where it is silent.

        A key that is no text (YAML's ``1:`` or ``yes:``) is left out, since the
        model is built from keywords, and a warning names it.
        """
        if isinstance(item, BaseModel):
            return item
        if not isinstance(item, dict):
            raise TypeError("it is not a mapping")
        unread = [key for key in item if not isinstance(key, str)]
        if unread:
            logger.warning(
                "Left out of an entry of %s each key that is not text: %s",
                self.field_name,
                ", ".join(map(repr, unread)),
            )
            item = {key: value for key, value in item.items() if key not in unread}
        given = copy.deepcopy(item)
        model = _build_loaded_entry(self.element_type, item)
        self._loaded.append(_LoadedEntry(model, given))
        return model

    def _refresh(self):
        self._container.clear()
        with self._container:
            if not self._entries:
                ui.label("No entries").classes("text-caption text-grey-5 q-py-xs")
                _tell_kept_whole(self._loaded_other, "list")
                return
            # An added entry takes the place of a loaded value that had none.
            self._loaded_other = _NOTHING
            for idx, item in enumerate(self._entries):
                with ui.row().classes("w-full items-center gap-2 q-py-xs"):
                    ui.label(f"[{idx}]").classes("text-weight-medium").style(
                        "min-width: 40px"
                    )
                    if isinstance(item, _RefusedEntry):
                        ui.label(_entry_name(item.loaded)).classes("text-caption")
                        _tell_refused(item.refusal)
                    else:
                        ui.label(self._summarize(item)).classes(
                            "text-caption text-grey-6 flex-grow"
                        )
                        ui.button(
                            icon="edit",
                            on_click=lambda _, i=idx: self._open_edit_dialog(i),
                        ).props("flat dense round size=sm")
                    ui.button(
                        icon="close",
                        on_click=lambda _, i=idx: self._remove_entry(i),
                    ).props("flat dense round size=sm color=negative")
                    if isinstance(item, BaseModel):
                        refusal = self._refused_by_plugin(item)
                        if refusal is not None:
                            ui.label(
                                "Its plugin refuses this entry, which is saved as "
                                f"it is: {refusal}"
                            ).classes(f"w-full text-caption {NOTE_COLOUR}")

    def _refused_by_plugin(self, entry: BaseModel) -> str | None:
        """Say why an entry's plugin refuses it, asking its class once.

        The class logs an error for a number it refuses, and the list is drawn
        again whenever an entry is added, saved or removed.
        """
        for known, refusal in self._plugin_answers:
            if known is entry:
                return refusal
        refusal = _plugin_refusal(self.element_type, entry)
        self._plugin_answers.append((entry, refusal))
        return refusal

    def _summarize(self, model: BaseModel) -> str:
        data = model.model_dump()
        parts = []
        for k, v in list(data.items())[:3]:
            if v is not None and v != "" and v != [] and v != {}:
                parts.append(f"{k}={v}")
        return ", ".join(parts) if parts else "(empty)"

    def _open_add_dialog(self):
        from panther.webapp.components.forms.pydantic_form import PydanticForm

        with ui.dialog() as dialog, ui.card().classes("w-[600px]"):
            ui.label("Add entry").classes("text-h6")
            form = PydanticForm(self.element_type)

            def _save():
                try:
                    data = form.get_value()
                    self._entries.append(self.element_type(**data))
                except Exception:
                    logger.warning("Failed to add list entry", exc_info=True)
                    ui.notify("Failed to add entry", type="negative")
                    return
                dialog.close()
                self._refresh()

            with ui.row().classes("justify-end w-full q-mt-sm"):
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Add", on_click=_save).props("color=primary")
        dialog.open()

    def _open_edit_dialog(self, idx: int):
        from panther.webapp.components.forms.pydantic_form import PydanticForm

        if idx >= len(self._entries):
            return
        item = self._entries[idx]
        if isinstance(item, _RefusedEntry):
            return
        with ui.dialog() as dialog, ui.card().classes("w-[600px]"):
            ui.label(f"Edit [{idx}]").classes("text-h6")
            form = PydanticForm(self.element_type, instance=item)

            def _save():
                try:
                    data = form.get_value()
                    self._entries[idx] = self.element_type(**data)
                except Exception:
                    logger.warning("Failed to update list entry %d", idx, exc_info=True)
                    ui.notify("Failed to update entry", type="negative")
                    return
                dialog.close()
                self._refresh()

            with ui.row().classes("justify-end w-full q-mt-sm"):
                ui.button("Cancel", on_click=dialog.close).props("flat")
                ui.button("Save", on_click=_save).props("color=primary")
        dialog.open()

    def _remove_entry(self, idx: int):
        if idx < len(self._entries):
            self._entries.pop(idx)
            self._refresh()

    def get_value(self) -> Any:
        """Return current data as a list of dicts.

        An entry gives each value it was loaded with as the file gives it, until
        its window saves it. An entry the model refuses is given back as it was
        loaded, and so is a loaded value that was no list while there is no
        entry.
        """
        if not self._entries and self._loaded_other is not _NOTHING:
            return copy_for_yaml(self._loaded_other)
        return [
            (
                copy_for_yaml(item.loaded)
                if isinstance(item, _RefusedEntry)
                else _dump_entry(item, self._loaded)
            )
            for item in self._entries
        ]

    def set_value(self, data: Any):
        """Load data from a list of dicts, or keep another value."""
        self._load(data)
        self._refresh()


def _as_a_run_reads(service: BaseModel) -> tuple[BaseModel, dict[str, Any]]:
    """Read a service entry with what its implementation section sets for it.

    A run moves the keys an implementation section does not declare up to the
    service, over the service's own, and a protocol written there takes the
    place of the service's.

    Args:
        service: The service entry.

    Returns:
        The entry as a run reads it, or the entry itself when it is refused so;
        and the declared fields of a service its implementation section sets,
        without the protocol.
    """
    extra = service.implementation.model_extra or {}
    lifted = {
        name: value
        for name, value in extra.items()
        if name in type(service).model_fields
        and name not in ("implementation", "protocol")
    }
    over = dict(lifted)
    if "protocol" in extra:
        over["protocol"] = extra["protocol"]
    if not over:
        return service, lifted
    try:
        return type(service)(**{**service.model_dump(), **over}), lifted
    except ValidationError:
        return service, lifted


def _plugin_own_keys(
    element_type: type[BaseModel], service: BaseModel, picked: dict
) -> set[str]:
    """Return the keys of a service that do not go with it to another plugin.

    Args:
        element_type: The service's model.
        service: The service entry as loaded.
        picked: The implementation and protocol sections now picked.

    Returns:
        ``version``, and each field that the loaded plugin's config class
        declares and the service's model does not. A field that the picked
        plugin's class declares too is among them. When one class reads the
        service before and after, as panther_ivy's does for each protocol,
        ``version`` alone.
    """

    def config_class(item):
        try:
            return _plugin_config_class(element_type, item)
        except Exception as exc:
            # The warning at the load, or at the pick, named it
            logger.debug("No config class to read a plugin's own keys from: %s", exc)
            return None

    loaded = config_class(service.model_dump())
    declared = set()
    if loaded is not None and loaded is not config_class(picked):
        declared = set(loaded.model_fields)
    return (declared | {"version"}) - set(element_type.model_fields)


def _build_service_dialog(
    value_type: type[BaseModel],
    entries: dict,
    key_generator: Callable | None,
    on_add: Callable | None = None,
    on_save: Callable | None = None,
    edit_key: str | None = None,
) -> None:
    """Custom reactive dialog for adding or editing a service entry.

    Provides protocol-filtered implementation/version dropdowns and
    IUT/tester type selection instead of the generic PydanticForm.

    When *edit_key* is provided the dialog opens in edit mode: dropdowns
    are pre-populated from the existing entry and saving updates in-place.
    The implementation keeps every key the entry gives while its name and type
    are the entry's, and the protocol while its name is; the picked values are
    written over them. Another implementation or protocol starts its section
    anew and leaves out the entry's ``version:`` block. The keys beside it that
    the entry's plugin declares leave when another config class reads the
    service; another protocol of the same plugin keeps them, and keeps the
    implementation section. Picking the entry's protocol or type again brings
    back its version and its implementation.

    A run lets a service field written in the implementation section, or a
    protocol there, win over the service's own. The window shows that value;
    changing it takes it out of the section, and leaving it alone keeps both
    as they were loaded. With another implementation it goes to the service,
    since the old section leaves.

    A setting that the entry does not give, and whose value the user did not
    change, takes the default of the implementation now picked: panther_ivy's
    timeout and environment differ from the other implementations'. In a mapping
    that the entry does not give, such as the environment, this holds for each
    key: one that the user added or changed goes along, one that the user
    removed stays out while the window is open, and the others are the picked
    implementation's.
    """
    from panther.webapp.components.forms.plugin_forms import (
        get_implementation_choices,
        get_protocol_choices,
        get_version_choices,
    )
    from panther.webapp.components.forms.pydantic_form import FormConfig, PydanticForm

    # Accept both on_add (add-mode) and on_save (edit-mode) callbacks
    _callback = on_save or on_add

    # ── Resolve initial values from existing entry ───────────────
    existing = entries.get(edit_key) if edit_key is not None else None
    is_edit = existing is not None
    # The entry as a run reads it, and its service fields that the
    # implementation section sets
    shown, lifted = _as_a_run_reads(existing) if is_edit else (None, {})
    if is_edit:
        loaded_impl = existing.implementation.model_dump()
        loaded_proto = shown.protocol.model_dump()
        init_proto = loaded_proto.get("name")
        init_ver = loaded_proto.get("version")
        init_type = loaded_impl.get("type", "iut")
        init_role = loaded_proto.get("role", "server")
        init_impl = loaded_impl.get("name")
        init_target = loaded_proto.get("target", "")
    else:
        loaded_impl = {}
        loaded_proto = {}
        init_proto = None
        init_ver = None
        init_type = "iut"
        init_role = "server"
        init_impl = None
        init_target = ""

    title = f"Edit Service: {edit_key}" if is_edit else "Add Service"

    def _with_loaded(choices, loaded):
        # What the entry gives stays selectable when the registry does not list it.
        return [*choices, loaded] if loaded and loaded not in choices else choices

    with ui.dialog() as dialog, ui.card().classes("w-[700px]"):
        ui.label(title).classes("text-h6")

        # ── Key dropdowns ────────────────────────────────────────────
        with ui.row().classes("w-full gap-4"):
            proto_select = ui.select(
                _with_loaded(get_protocol_choices(), init_proto),
                value=init_proto,
                label="Protocol",
            ).classes("flex-grow")
            ver_select = ui.select([], label="Version").classes("flex-grow")

        with ui.row().classes("w-full gap-4"):
            type_select = ui.select(
                {"iut": "IUT", "testers": "Tester"},
                value=init_type,
                label="Service Type",
            ).classes("flex-grow")
            role_select = ui.select(
                {"server": "Server", "client": "Client", "peer": "Peer"},
                value=init_role,
                label="Role",
            ).classes("flex-grow")

        impl_select = ui.select([], label="Implementation").classes("w-full")

        # Build target choices from sibling services (excluding self in edit mode)
        _target_choices = _with_loaded(
            [k for k in entries.keys() if k != edit_key], init_target
        )
        target_select = ui.select(
            _target_choices,
            value=init_target or None,
            label="Target service (type a name or select existing)",
            with_input=True,
            new_value_mode="add-unique",
        ).classes("w-full")
        target_select.set_visibility(init_role == "client")
        if not _target_choices:
            target_hint = ui.label(
                "No other services yet — type a target name and add the server later."
            ).classes("text-caption text-orange-7")
            target_hint.set_visibility(init_role == "client")
        else:
            target_hint = None

        # ── Reactive handlers ────────────────────────────────────────
        def _update_versions():
            proto = proto_select.value
            choices = get_version_choices(proto) if proto else []
            if proto == init_proto:
                choices = _with_loaded(choices, init_ver)
            ver_select.options = choices
            ver_select.update()
            if proto == init_proto and ver_select.value is None:
                ver_select.value = init_ver

        def _update_implementations():
            choices = get_implementation_choices(
                protocol=proto_select.value or None,
                service_type=type_select.value or None,
            )
            is_loaded = (proto_select.value, type_select.value) == (
                init_proto,
                init_type,
            )
            if is_loaded:
                choices = _with_loaded(choices, init_impl)
            impl_select.options = choices
            impl_select.update()
            if is_loaded and impl_select.value is None:
                impl_select.value = init_impl

        def _on_protocol_change(_e):
            _update_versions()
            _update_implementations()

        def _on_type_change(_e):
            _update_implementations()

        def _on_role_change(e):
            is_client = e.value == "client"
            target_select.set_visibility(is_client)
            if target_hint is not None:
                target_hint.set_visibility(is_client)

        proto_select.on_value_change(_on_protocol_change)
        type_select.on_value_change(_on_type_change)
        role_select.on_value_change(_on_role_change)

        # Populate version/implementation options, which sets initial values
        _update_versions()
        _update_implementations()

        # ── Remaining fields (timeout, network, etc.) ────────────────
        handled = frozenset({"implementation", "protocol"})
        remaining_config = FormConfig(
            exclude_fields=handled,
            show_advanced=False,
            keep_undeclared=True,
        )
        with ui.expansion("Additional Settings", icon="tune").classes("w-full"):
            remaining_form = PydanticForm(
                value_type,
                instance=shown,
                config=remaining_config,
            )

        # ── Settings of the picked implementation ────────────────────
        settings = [name for name in value_type.model_fields if name not in handled]
        given = (existing.model_fields_set | set(lifted)) if is_edit else set()
        # What the window itself put in each setting, and which the user changed
        placed = {name: remaining_form.get_field_value(name) for name in settings}
        changed: set[str] = set()

        def _picked_plugin():
            return proto_select.value, type_select.value, impl_select.value

        def _sections(plugin):
            return {
                "implementation": {"name": plugin[2], "type": plugin[1]},
                "protocol": {"name": plugin[0], "role": "server"},
            }

        loaded_plugin = (init_proto, init_type, init_impl)
        shown_plugin = loaded_plugin

        # The mappings the entry does not give: what the shown plugin sets in
        # each, and the keys of it that the user removed
        mappings = {
            name
            for name in settings
            if name not in given
            and isinstance(
                value_type.model_fields[name].get_default(call_default_factory=True),
                dict,
            )
        }

        def _plugin_part(model):
            return {
                name: {key: str(value) for key, value in getattr(model, name).items()}
                for name in mappings
            }

        if is_edit:
            # The load told which of its defaults cannot be used
            model, _ = _build_with_defaults(value_type, _sections(loaded_plugin))
            plugin_part = _plugin_part(model)
        else:
            plugin_part = {name: placed[name] for name in mappings}
        removed: dict[str, set[str]] = {name: set() for name in mappings}

        def _with_the_users_keys(name, picked_part):
            now = remaining_form.get_field_value(name)
            before = set(plugin_part[name]) | set(placed[name])
            removed[name] = (removed[name] | before) - set(now)
            own = {
                key: value
                for key, value in now.items()
                if plugin_part[name].get(key) != value
            }
            return {
                key: value
                for key, value in {**picked_part, **own}.items()
                if key not in removed[name]
            }

        def _note_changes():
            changed.update(
                name
                for name in settings
                if remaining_form.get_field_value(name) != placed[name]
            )

        def _on_plugin_change(_e):
            nonlocal shown_plugin, plugin_part
            picked = _picked_plugin()
            if not (picked[0] and picked[2]) or picked == shown_plugin:
                return
            shown_plugin = picked
            _note_changes()
            if is_edit and picked == loaded_plugin:
                model, _ = _build_with_defaults(value_type, _sections(picked))
                values = dump_as_loaded(shown)
            else:
                model = _build_loaded_entry(value_type, _sections(picked))
                values = dump_as_loaded(model)
            picked_part = _plugin_part(model)
            for name in mappings:
                values[name] = _with_the_users_keys(name, picked_part[name])
            plugin_part = picked_part
            for name in settings:
                if name in mappings or name not in given | changed:
                    remaining_form.set_field_value(name, values[name])
                    placed[name] = remaining_form.get_field_value(name)

        for select in (proto_select, type_select, impl_select):
            select.on_value_change(_on_plugin_change)

        def _picked_protocol():
            is_client = role_select.value == "client"
            return (
                proto_select.value,
                ver_select.value,
                role_select.value,
                target_select.value if is_client else None,
            )

        shown_protocol = _picked_protocol()

        # ── Save ─────────────────────────────────────────────────────
        def _save():
            if not impl_select.value:
                ui.notify("Select an implementation", type="warning")
                return
            if not proto_select.value:
                ui.notify("Select a protocol", type="warning")
                return

            implementation_data: dict[str, Any] = {
                "name": impl_select.value,
                "type": type_select.value,
            }
            same_implementation = is_edit and (
                (impl_select.value, type_select.value) == (init_impl, init_type)
            )
            if same_implementation:
                implementation_data = {**loaded_impl, **implementation_data}

            protocol_data: dict[str, Any] = {
                "name": proto_select.value,
                "role": role_select.value,
            }
            if proto_select.value == init_proto:
                protocol_data = {**loaded_proto, **protocol_data}
                if "client" in (init_role, role_select.value):
                    # The target select says it, and a former client has none
                    protocol_data.pop("target", None)
            if ver_select.value:
                protocol_data["version"] = ver_select.value
            if role_select.value == "client" and target_select.value:
                protocol_data["target"] = target_select.value

            _note_changes()
            service_data = remaining_form.get_value()
            if is_edit and _picked_plugin() != loaded_plugin:
                own_keys = _plugin_own_keys(
                    value_type,
                    existing,
                    {"implementation": implementation_data, "protocol": protocol_data},
                )
                service_data = {
                    key: value
                    for key, value in service_data.items()
                    if key not in own_keys
                }
            if same_implementation:
                # What the user left alone stays where the file has it
                for name in lifted:
                    if name in changed:
                        del implementation_data[name]
                    else:
                        service_data[name] = getattr(existing, name)
                if "protocol" in implementation_data:
                    if _picked_protocol() == shown_protocol:
                        protocol_data = existing.protocol.model_dump()
                    else:
                        del implementation_data["protocol"]

            data: dict[str, Any] = {
                "implementation": implementation_data,
                "protocol": protocol_data,
                **service_data,
            }

            if is_edit:
                # Edit mode: update existing entry in-place
                try:
                    model = value_type(**data)
                except Exception:
                    logger.warning("Failed to update service entry", exc_info=True)
                    ui.notify("Invalid configuration", type="negative")
                    return
            else:
                # Add mode: generate key & check uniqueness
                key = key_generator(data) if key_generator else impl_select.value
                if not key:
                    ui.notify("Key is required", type="warning")
                    return
                if key in entries:
                    ui.notify(f"Key '{key}' already exists", type="warning")
                    return
                try:
                    model = value_type(**data)
                except Exception:
                    logger.warning("Failed to create service entry", exc_info=True)
                    ui.notify("Invalid configuration", type="negative")
                    return

            # A mapping's own part is told from the plugin's by its keys
            _mark_given(model, given | (changed - mappings) | handled)
            entries[edit_key if is_edit else key] = model
            dialog.close()
            if _callback:
                _callback()

        with ui.row().classes("justify-end w-full q-mt-sm"):
            ui.button("Cancel", on_click=dialog.close).props("flat")
            ui.button(
                "Save" if is_edit else "Add",
                on_click=_save,
            ).props("color=primary")

    dialog.open()


def create_widget_for_field(
    field_name: str,
    info: ComplexFieldInfo,
    initial_value: Any = None,
    read: Callable[[Any], tuple[Any, str | None]] | None = None,
) -> KeyValueEditor | KeyedModelEditor | ModelListEditor:
    """Factory: instantiate the appropriate widget for a complex field.

    Dispatches on ``info.category`` to create the right editor widget:
    ``"dict_str"`` -> ``KeyValueEditor``, ``"dict_model"`` ->
    ``KeyedModelEditor``, ``"list_model"`` -> ``ModelListEditor``.

    For ``dict_model`` fields whose ``json_schema_extra`` contains
    ``key_generator="service_name"``, the specialised
    ``_build_service_dialog`` is wired as the add/edit dialog factory
    to provide protocol-filtered dropdowns.

    Args:
        field_name: The Pydantic field name (used as widget label).
        info: Classification metadata from ``classify_complex_field()``.
        initial_value: Optional pre-existing data to populate the widget.
        read: Reads a value of the field as its model does, for a
            ``KeyValueEditor`` to say why the model refuses one.

    Returns:
        A widget instance with ``.get_value()`` / ``.set_value()`` API.

    Raises:
        ValueError: If ``info.category`` is not recognised.
    """
    if info.category == "dict_str":
        return KeyValueEditor(
            field_name=field_name,
            description=info.description,
            initial=initial_value,
            read=read,
        )
    elif info.category == "dict_model":
        key_gen = None
        dialog_factory = None
        edit_dialog_factory = None
        extra = info.json_schema_extra or {}
        if extra.get("key_generator") == "service_name":
            key_gen = lambda data: (
                f"{data.get('implementation', {}).get('name', 'svc')}"
                f"_{data.get('protocol', {}).get('role', 'unknown')}"
            )
            dialog_factory = _build_service_dialog
            edit_dialog_factory = _build_service_dialog
        return KeyedModelEditor(
            field_name=field_name,
            value_type=info.value_type,
            description=info.description,
            initial=initial_value,
            key_generator=key_gen,
            dialog_factory=dialog_factory,
            edit_dialog_factory=edit_dialog_factory,
        )
    elif info.category == "list_model":
        return ModelListEditor(
            field_name=field_name,
            element_type=info.value_type,
            description=info.description,
            initial=initial_value,
        )
    else:
        raise ValueError(f"Unknown complex field category: {info.category}")
