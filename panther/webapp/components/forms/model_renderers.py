"""ModelRenderersMixin — nested model and plugin-aware renderers for PydanticForm.

Extracted from ``pydantic_form.py`` to separate the complex rendering
logic (plugin dropdowns with sub-forms, recursive nested models,
optional model toggles) from the core form engine and scalar renderers.

All methods access ``self._prefix``, ``self._config``,
``self._field_bindings``, ``self._plugin_sub_forms``, ``self._undeclared``,
and ``self._model_cls`` through MRO from the composing ``PydanticForm`` class.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from nicegui import ui
from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)


class ModelRenderersMixin:
    """Mixin providing nested-model and plugin-aware renderers for PydanticForm."""

    def _render_protocol_select(self, name, field_info, default):
        """Render a dropdown of available protocol names from the registry."""
        from panther.webapp.components.forms.pydantic_form import FieldBinding

        label = name.replace("_", " ").title()
        from panther.webapp.components.forms.plugin_forms import get_protocol_choices

        options = get_protocol_choices()
        val = default if default in options else (options[0] if options else "")
        with ui.row().classes(f"w-full items-center {self._prefix}-field"):
            sel = ui.select(options, value=val, label=label).classes(
                f"flex-grow {self._prefix}-field-enum"
            )
            if field_info.description:
                sel.tooltip(field_info.description)
        self._field_bindings[name] = FieldBinding(
            getter=lambda s=sel: s.value,
            setter=lambda v, s=sel: setattr(s, "value", v),
            field_type="scalar",
        )

    def _render_implementation_select(self, name, field_info, default):
        """Render a dropdown of available implementation names from the registry."""
        from panther.webapp.components.forms.pydantic_form import FieldBinding

        label = name.replace("_", " ").title()
        from panther.webapp.components.forms.plugin_forms import (
            get_implementation_choices,
        )

        options = get_implementation_choices()
        val = default if default in options else (options[0] if options else "")
        with ui.row().classes(f"w-full items-center {self._prefix}-field"):
            sel = ui.select(options, value=val, label=label).classes(
                f"flex-grow {self._prefix}-field-enum"
            )
            if field_info.description:
                sel.tooltip(field_info.description)
        self._field_bindings[name] = FieldBinding(
            getter=lambda s=sel: s.value,
            setter=lambda v, s=sel: setattr(s, "value", v),
            field_type="scalar",
        )

    def _render_plugin_select(self, name, field_info, default, extra):
        """Render a dropdown populated from the plugin registry.

        When the user selects a plugin, a sub-form is rendered below the
        dropdown showing the plugin-specific config fields (excluding
        fields already present on the parent model). A parent field the
        plugin redeclares with another default takes the plugin's default.
        The sub-form shows the values the form was opened with, as the
        plugin's config class reads them, when the form opens and when the
        user picks the opened type again. A value that class refuses goes to
        its field's widget, which shows it or keeps and names it. Any other type
        starts from its defaults, and so does every type once the
        field's setter has set one without an entry. A type set with its entry
        shows the entry's values, when it is set and when the user picks it
        again. A section that entry gives in part shows its own class's defaults
        for the rest, as loading reads it.

        A value the user typed in a parent field stays when the user picks a
        type that brings no default of its own for it. The type the entry was
        loaded with brings back the values the entry gave for the parent
        fields.

        A type given as text that is not listed, such as a plugin that is not
        installed, joins the options and stays selected. It gets no sub-form,
        even when the registry has a plugin of another kind by that name. It
        leaves the options when the field's setter sets another type.

        A type given as binary data shows as the text the model reads. For any
        other type that is no text the dropdown is empty and a line below it
        names the value and why the model refuses it. Both are given back as
        loaded until the user picks a type.
        """
        from panther.webapp.components.forms.pydantic_form import (
            FieldBinding,
            FormConfig,
            PydanticForm,
        )

        label = name.replace("_", " ").title()
        plugin_type = extra.get("plugin_type", "")

        from panther.webapp.components.forms.plugin_forms import (
            get_plugin_form_info,
            list_available_plugins,
        )

        plugins = list_available_plugins(plugin_type=plugin_type)
        listed = [p["name"] for p in plugins]

        def _options_with(plugin_name):
            # The listed types, and the entry's own type when it is not listed.
            if isinstance(plugin_name, str) and plugin_name not in listed:
                return [*listed, plugin_name]
            return list(listed)

        def _shown_type(given):
            # A type that is no text is none, unless the model reads a text.
            read = given if isinstance(given, str) else self._read_value(name, given)[0]
            return read if isinstance(read, str) else None

        is_given = name in self._initial
        options = _options_with(_shown_type(default))
        val = _shown_type(default) if is_given else default
        if val not in options and not is_given:
            val = options[0] if options else ""

        # Track the plugin sub-form, its plugin's config class, and how to apply
        # that plugin's defaults
        sub_form_ref: dict[str, Any] = {
            "form": None,
            "config_model": None,
            "apply_defaults": None,
            # Per parent field a default has set, the value its widget then
            # showed (_apply_plugin_defaults).
            "applied": {},
        }
        parent_fields = set(self._model_cls.model_fields.keys())

        # True while _type_setter sets the select, so that the select's change
        # event builds no sub-form of its own.
        setting_type = False

        # Stands in "applied" for a field the user has edited; no value equals it.
        edited = object()

        # The values this form was opened with; _type_setter drops them.
        opened = self._initial
        # The entry this form was last loaded with, opened or set.
        loaded = self._initial

        def _opened_values(plugin_name, config_model):
            # The values the class accepts, as the entry gives them, and those it
            # refuses. Only for the type they belong to: two plugins may share a
            # field's name.
            if plugin_name != _shown_type(opened.get(name)):
                return {}, {}
            # The parent model keeps a plugin's own field as it was written, so
            # a number or a switch may still be text. Each field is read with
            # only the fields the class requires beside it: the class may refuse
            # another one, such as a base default. Every field counts as refused
            # when the class refuses a required field, or the entry does not give
            # one.
            required = {
                field_name: opened[field_name]
                for field_name, field in config_model.model_fields.items()
                if field.is_required() and field_name in opened
            }
            values = {}
            refused = {}
            for field_name in config_model.model_fields:
                if field_name in parent_fields or field_name not in opened:
                    continue
                try:
                    config_model(**{**required, field_name: opened[field_name]})
                except ValidationError:
                    refused[field_name] = opened[field_name]
                    continue
                values[field_name] = opened[field_name]
            return values, refused

        def _load_plugin_form(plugin_name, sections=None):
            sub_container.clear()
            sub_form_ref["form"] = None
            sub_form_ref["config_model"] = None
            sub_form_ref["apply_defaults"] = None
            is_loaded = plugin_name == _shown_type(loaded.get(name))
            entry = loaded if is_loaded else {}
            info = get_plugin_form_info(plugin_name) if plugin_name in listed else None
            if info is None or info.config_model is None:
                # No class redeclares a parent field: what an earlier type's
                # defaults set goes back to the parent's own.
                _apply_plugin_defaults(self._model_cls, entry)
                return
            sub_config = FormConfig(
                exclude_fields=frozenset(parent_fields),
                css_prefix=self._prefix,
                call_default_factory=True,
            )
            values, refused = _opened_values(plugin_name, info.config_model)
            with sub_container:
                sub_form = PydanticForm(
                    info.config_model, instance=values or sections, config=sub_config
                )
            for field_name, value in refused.items():
                # Any other widget shows what it shows when the entry does not
                # set the field.
                binding = sub_form._field_bindings.get(field_name)
                if binding is not None and binding.shows_refused(value):
                    binding.setter(value)
            sub_form_ref["form"] = sub_form
            # get_value asks this class what the plugin declares: a look-up made
            # later may find another registry.
            sub_form_ref["config_model"] = info.config_model
            sub_form_ref["apply_defaults"] = lambda: _apply_plugin_defaults(
                info.config_model, {}
            )
            _apply_plugin_defaults(info.config_model, entry)

        def _read_from(field_name):
            # What the model reads from a field: the file may give a number as text.
            shown = self._field_bindings[field_name].getter()
            return self._read_value(field_name, shown)[0]

        def _apply_plugin_defaults(config_model, entry):
            # A field the plugin redeclares with its own default (memcheck's
            # output_format "xml") takes that default when the type is picked,
            # as loading gives it. Only fields already rendered are set, so an
            # entry opened from its instance keeps its loaded values. A field
            # an earlier type set this way goes back to the new type's value,
            # and so does one the entry was opened with at its plugin's default:
            # the list editor writes that default into an entry that leaves the
            # field out. A field the user edited since shows another value than
            # the one set, and keeps it unless the plugin has its own default.
            # "entry" is the loaded entry when its type is picked again: a field
            # it gives goes back to what it gives, and the user's edit stays.
            applied = sub_form_ref["applied"]
            for field_name in parent_fields - {name}:
                parent_default = self._model_cls.model_fields[field_name].get_default(
                    call_default_factory=True
                )
                plugin_field = config_model.model_fields.get(field_name)
                if plugin_field is not None and not plugin_field.is_required():
                    default = plugin_field.get_default(call_default_factory=True)
                else:
                    default = parent_default
                binding = self._field_bindings.get(field_name)
                if binding is None:
                    # Not rendered yet. If it opens with another value, that
                    # counts as an edit below. An excluded field never is.
                    if (
                        default != parent_default
                        and field_name not in self._config.exclude_fields
                    ):
                        applied[field_name] = self._read_value(field_name, default)[0]
                    continue
                value = entry.get(field_name, default)
                unedited = (
                    field_name in applied
                    and _read_from(field_name) == applied[field_name]
                )
                if field_name in applied and not unedited:
                    # A value typed later that equals the default is an edit too.
                    applied[field_name] = edited
                if unedited or (field_name not in entry and default != parent_default):
                    binding.setter(value)
                    # Both as this model reads them: a plugin may declare a
                    # default of another kind, such as a tuple for a list.
                    if (
                        field_name not in entry
                        or self._read_value(field_name, value)[0]
                        == self._read_value(field_name, default)[0]
                    ):
                        applied[field_name] = _read_from(field_name)
                    else:
                        # The entry's own value follows it to another type.
                        applied.pop(field_name, None)

        def _sections(entry):
            # A section the entry gives opens with it, so that what it leaves out
            # shows the section's own defaults, not those the plugin's class
            # builds for a section that is left out as a whole.
            return {
                key: value for key, value in entry.items() if isinstance(value, dict)
            }

        def _on_type_change(e):
            if setting_type:
                return
            if loaded is opened or e.value != _shown_type(loaded.get(name)):
                _load_plugin_form(e.value)
                return
            # The type set with its entry: as set_value fills the sub-form.
            _load_plugin_form(e.value, sections=_sections(loaded))
            if sub_form_ref["form"] is not None:
                sub_form_ref["form"].set_value(loaded)

        with ui.column().classes(f"w-full {self._prefix}-field"):
            with ui.row().classes("w-full items-center") as row:
                sel = ui.select(
                    options,
                    value=val,
                    label=label,
                    on_change=_on_type_change,
                ).classes(f"flex-grow {self._prefix}-field-enum")
                if field_info.description:
                    sel.tooltip(field_info.description)
            sub_container = ui.column().classes("w-full q-pl-md")
        held = self._held_in(row)

        def _hold_type(given):
            if not isinstance(given, str):
                refusal = self._read_value(name, given)[1]
                held.hold(given, refusal, is_named=sel.value is None)

        sel.on_value_change(held.drop)
        if is_given:
            _hold_type(default)

        if val:
            _load_plugin_form(val)

        def _type_setter(v):
            # Build here, once, whether or not the type changes: the select
            # fires no event for the type it already shows, and the sub-form
            # must still drop the values an earlier set gave it.
            nonlocal opened, loaded, setting_type
            # What is set replaces what the form was opened with, the undeclared
            # keys of what was loaded, which set_value then keeps anew, and what
            # the user typed over a default.
            opened = loaded = {}
            self._undeclared.pop(name, None)
            for field_name in sub_form_ref["applied"]:
                sub_form_ref["applied"][field_name] = _read_from(field_name)
            entry = sub_form_ref.pop("entry", {})
            shown = _shown_type(v)
            held.drop()
            setting_type = True
            try:
                sel.set_options(_options_with(shown), value=shown)
            finally:
                setting_type = False
            _hold_type(v)
            _load_plugin_form(shown, sections=_sections(entry))
            # Only now: set_value sets the fields the entry gives after the type.
            loaded = entry

        self._field_bindings[name] = FieldBinding(
            getter=lambda: held.or_shown(sel.value),
            setter=_type_setter,
            field_type="scalar",
            is_as_loaded=held.is_holding,
        )
        self._plugin_sub_forms[name] = sub_form_ref

    # ── Nested model renderers ───────────────────────────────────────

    def _nested_config(self):
        """Return this form's configuration for the form of a nested section.

        The excluded names are this form's own fields. A nested field of the
        same name is another field, so it is not left out.
        """
        return replace(self._config, exclude_fields=frozenset())

    def _render_nested_model(self, name, model_cls, field_info, default):
        """Render a required nested BaseModel as a recursive sub-form.

        For a value that is no mapping, None included, the sub-form keeps what
        it showed, a line below the section names the value and why the model
        refuses it, and the value is given back until a field of the section
        has changed.
        """
        from panther.webapp.components.forms.pydantic_form import (
            FieldBinding,
            PydanticForm,
        )

        label = name.replace("_", " ").title()
        # A description of only whitespace shows nothing.
        description = (field_info.description or "").strip()
        initial = (
            default
            if isinstance(default, dict)
            else (default.model_dump() if isinstance(default, BaseModel) else None)
        )
        style = self._config.section_style
        config = self._nested_config()

        # Around the section, so that a line about its value shows while the
        # section is closed
        with ui.column().classes("w-full gap-0") as column:
            if style == "card":
                with ui.card().classes(f"w-full q-pa-sm {self._prefix}-section"):
                    ui.label(label).classes("text-subtitle2")
                    if description:
                        ui.label(description).classes("text-caption text-grey-7")
                    sub = PydanticForm(model_cls, instance=initial, config=config)
            elif style == "flat":
                with ui.column().classes(f"w-full q-pl-md {self._prefix}-section"):
                    ui.label(label).classes("text-subtitle2 text-grey-8")
                    if description:
                        ui.label(description).classes("text-caption text-grey-7")
                    ui.separator().classes("q-my-xs")
                    sub = PydanticForm(model_cls, instance=initial, config=config)
            else:  # expansion (default)
                with ui.expansion(
                    label, icon="settings", caption=description or None
                ).classes(f"w-full {self._prefix}-section"):
                    sub = PydanticForm(model_cls, instance=initial, config=config)
        held = self._held_in(column)
        # What the sub-form gave when the value was held: it has no event of its
        # own that says a field changed.
        untouched: dict | None = None

        def _get_section():
            value = sub.get_value()
            if untouched is not None and value != untouched:
                _release()
            return held.or_shown(value)

        def _release():
            nonlocal untouched
            untouched = None
            held.drop()

        def _set_section(v):
            nonlocal untouched
            _release()
            if isinstance(v, dict):
                sub.set_value(v)
            else:
                untouched = sub.get_value()
                held.hold(v, self._read_value(name, v)[1])

        if name in self._initial and initial is None:
            _set_section(default)
        self._field_bindings[name] = FieldBinding(
            getter=_get_section,
            setter=_set_section,
            field_type="nested",
            shows_refused=lambda value: True,
            is_as_loaded=lambda: True,
            sub_form=lambda: sub,
        )

    def _render_optional_model(self, name, model_cls, field_info, default):
        """Render an Optional[BaseModel] field with an enable/disable toggle.

        For a value that is no mapping the toggle is off, and the value is given
        back until the user switches the section on. A line below the toggle
        names it and why the model refuses it, but for a null the model accepts.
        """
        from panther.webapp.components.forms.pydantic_form import (
            FieldBinding,
            PydanticForm,
        )

        label = name.replace("_", " ").title()
        # A description of only whitespace shows no tooltip and no caption.
        description = (field_info.description or "").strip()
        initial = (
            default
            if isinstance(default, dict)
            else (default.model_dump() if isinstance(default, BaseModel) else None)
        )

        has_value = initial is not None
        sub_form_ref: dict[str, PydanticForm | None] = {"form": None}
        _pending_value: list[dict] = []

        with ui.column().classes(f"w-full {self._prefix}-section"):
            # Toggle FIRST — correct DOM order (above sub-container)
            toggle = ui.switch(
                f"Enable {label}",
                value=has_value,
            ).classes(f"{self._prefix}-field-bool")
            if description:
                toggle.tooltip(description)
                ui.label(description).classes("text-caption text-grey-7")
            held = self._held_in(ui.column().classes("w-full"))

            # Sub-container AFTER toggle
            sub_container = ui.column().classes("w-full")

            def _create_sub_form():
                """Create sub-form, clearing any previous one."""
                for child in list(sub_container):
                    child.delete()
                sub_container.clear()
                sub_form_ref["form"] = None
                sub_container.set_visibility(True)
                with sub_container:
                    sub_form_ref["form"] = PydanticForm(
                        model_cls, instance=initial, config=self._nested_config()
                    )
                # Apply any pending value stored by _setter
                if _pending_value:
                    sub_form_ref["form"].set_value(_pending_value.pop())

            def _destroy_sub_form():
                """Remove sub-form and hide container."""
                for child in list(sub_container):
                    child.delete()
                sub_container.clear()
                sub_form_ref["form"] = None
                sub_container.set_visibility(False)

            def _on_toggle(e):
                if e.value:
                    _create_sub_form()
                else:
                    _destroy_sub_form()

            # Initial state — go through the same path that the toggle uses
            if has_value:
                _create_sub_form()
            else:
                sub_container.set_visibility(False)

            # Register toggle handler AFTER initial rendering to avoid double-fire
            toggle.on_value_change(_on_toggle)
            toggle.on_value_change(held.drop)

        def _hold(v):
            refusal = self._read_value(name, v)[1]
            held.hold(v, refusal, is_named=refusal is not None)

        if name in self._initial and initial is None:
            _hold(default)

        def _getter():
            f = sub_form_ref["form"]
            return held.or_shown(f.get_value() if f is not None else None)

        def _setter(v):
            held.drop()
            if isinstance(v, dict):
                _pending_value.clear()
                _pending_value.append(v)
                toggle.value = True
                # If toggle callback fired synchronously, _pending_value was
                # consumed by _create_sub_form. If form already existed and
                # callback didn't fire, apply directly.
                f = sub_form_ref["form"]
                if f is not None and _pending_value:
                    f.set_value(_pending_value.pop())
            else:
                _pending_value.clear()
                toggle.value = False
                _hold(v)

        self._field_bindings[name] = FieldBinding(
            getter=_getter,
            setter=_setter,
            field_type="nested",
            shows_refused=lambda value: True,
            # A section nobody gave is saved as the model writes it.
            is_as_loaded=lambda: held.is_holding() or sub_form_ref["form"] is not None,
            sub_form=lambda: sub_form_ref["form"],
        )
