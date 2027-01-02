"""PydanticForm — recursive Pydantic-to-NiceGUI form renderer.

Renders any ``pydantic.BaseModel`` as editable NiceGUI widgets within the
PANTHER (Protocol ANalysis and Testing Harness for Extensible Research) web
dashboard.  Designed to be **embeddable**: it renders into whatever NiceGUI
container is currently active (expansion panel, sidebar, dialog card, etc.).

Three-layer architecture:

1. **PydanticForm** — type-dispatch logic that inspects model field annotations
   and renders the appropriate widget (string input, number input, enum select,
   nested sub-form, etc.).
2. **FormConfig** — structural layout options (field grouping by category,
   advanced-field toggle, section rendering style).
3. **CSS classes** — every widget receives ``.{prefix}-*`` classes so that
   page-level or theme-level CSS can style forms without touching Python code.

Example::

    from panther.webapp.components.forms.pydantic_form import PydanticForm, FormConfig

    with ui.card():
        form = PydanticForm(MyModel, config=FormConfig(show_advanced=True))

    # A dict of plain values for YAML; infinity and NaN stay numbers
    data = form.get_value()
    form.set_value(data)      # re-populate from dict
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from enum import Enum
from functools import partial
from typing import Annotated, Any, Callable, Literal, Union, get_args, get_origin

from nicegui import ui
from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticUndefined

from panther.webapp.components.forms.dict_list_widgets import (
    NOTE_COLOUR,
    KeyedModelEditor,
    copy_for_yaml,
    create_widget_for_field,
    dump_as_loaded,
    held_text,
    note_in,
    refusal_text,
    with_given_values,
)
from panther.webapp.components.forms.form_models import get_complex_fields
from panther.webapp.components.forms.model_renderers import ModelRenderersMixin

logger = logging.getLogger(__name__)

#: The list fields whose items are names of the test's services. Their lines
#: are saved without surrounding spaces, so that a name typed with one still
#: names its service. The lines of any other list, such as gdb's init_commands,
#: keep their spaces, which may matter there.
_SERVICE_NAME_LISTS = frozenset({"services", "critical_services", "depends_on"})

#: What the dropdown of an optional field shows while nobody has set it.
_NOT_SET = "not set"


class _RefusedValue:
    """A value the model refuses, as an option of its field's dropdown.

    The dropdown finds its options by equality and keeps them in a dict: the
    value itself could equal another option or have no hash.
    """

    def __init__(self, value: Any, refusal: str) -> None:
        """Hold the value as it was given, and why the model refuses it."""
        self.value = value
        self.refusal = refusal


class _HeldValue:
    """A loaded value that a field gives back until its widget changes.

    The widget cannot show it, or shows what the model reads from it. In the
    first case a line beside the widget names it, and says why the model refuses
    it when the model does.
    """

    def __init__(self, show_note: Callable[[str | None], None]) -> None:
        """Hold nothing yet.

        Args:
            show_note: Shows a line beside the widget, or none for None.
        """
        self._show_note = show_note
        self._held: list[Any] = []

    def hold(
        self, value: Any, refusal: str | None = None, is_named: bool = True
    ) -> None:
        """Give a loaded value back from now on.

        Args:
            value: The value as loaded.
            refusal: Why the model refuses the value, or None when it does not.
            is_named: Whether a line names it. False for one that the widget
                shows as the model reads it.
        """
        self._held = [value]
        self._show_note(held_text(value, refusal) if is_named else None)

    def drop(self, _event: Any = None) -> None:
        """Forget the value, since the widget was set or changed."""
        self._held = []
        self._show_note(None)

    def is_holding(self) -> bool:
        """Tell whether there is a value to give back."""
        return bool(self._held)

    def or_shown(self, shown: Any) -> Any:
        """Return the held value, or without one what the widget shows."""
        return self._held[0] if self._held else shown


def _is_same(read: Any, given: Any) -> bool:
    """Tell whether the model read a value as the one given.

    5 and 5.0 are one number, but 1 and True are two values.
    """
    if isinstance(read, list) and isinstance(given, list):
        return len(read) == len(given) and all(map(_is_same, read, given))
    return read == given and isinstance(read, bool) == isinstance(given, bool)


# ── Configuration ────────────────────────────────────────────────────


@dataclass
class FormConfig:
    """Layout configuration for PydanticForm rendering.

    Change these values to adjust form structure without touching
    renderer code.  Visual styling is done via CSS classes.
    """

    show_advanced: bool = False
    """Show fields marked ``json_schema_extra["advanced"] = True``."""

    group_by_category: bool = True
    """Group fields by ``json_schema_extra["category"]``."""

    section_style: Literal["expansion", "card", "flat"] = "expansion"
    """How nested BaseModel sections render."""

    css_prefix: str = "pf"
    """CSS class prefix — all elements get ``{prefix}-*`` classes."""

    exclude_fields: frozenset[str] = frozenset()
    """Field names to skip when rendering (used for plugin sub-forms).

    The forms of nested sections do not inherit them: a field there is another
    field, even when it has the same name."""

    call_default_factory: bool = False
    """Open a field the instance does not give with the default its
    ``default_factory`` builds (used for plugin sub-forms and the Observers
    panel).  Off, such a field opens as one without a default."""

    keep_undeclared: bool = False
    """Give back the loaded keys a model with ``extra="allow"`` does not declare
    (used by the config builder's panels of the global sections and the metadata,
    by the Test editor for each test, and by a service's window).  The forms of
    nested sections inherit it, a plugin's sub-form does not: its entry's
    undeclared keys are kept beside its type."""


# ── Internal binding ─────────────────────────────────────────────────


@dataclass
class FieldBinding:
    """Stores getter/setter for a single form field."""

    getter: Callable[[], Any]
    setter: Callable[[Any], None]
    field_type: Literal["scalar", "nested", "complex"]
    widget: Any | None = None
    shows_refused: Callable[[Any], bool] = lambda value: False
    """Whether the widget shows, or keeps and names, a value the model refuses."""
    is_as_loaded: Callable[[], bool] = lambda: False
    """Whether the getter gives what the file gives, which then is saved in place
    of what the model reads from it."""
    sub_form: Callable[[], Any | None] = lambda: None
    """The form of a nested section, or None while it shows none."""


# ── Main component ───────────────────────────────────────────────────


class PydanticForm(ModelRenderersMixin):
    """Render a Pydantic BaseModel as NiceGUI form elements.

    Walks the model's field annotations at construction time and creates one
    NiceGUI widget per field.  Nested ``BaseModel`` fields produce recursive
    sub-forms; ``Enum`` / ``Literal`` fields become dropdowns; ``Dict`` and
    ``List[BaseModel]`` fields are delegated to specialised widgets in
    ``dict_list_widgets``.

    The form does **not** own a container — it renders into whichever NiceGUI
    container is currently active (``ui.card``, ``ui.expansion``, ``ui.column``,
    etc.), making it composable with any layout.

    Args:
        model_cls: The Pydantic model class whose fields are rendered.
        instance: Optional initial data — a model instance or plain dict.
        config: Layout configuration (advanced toggle, grouping, CSS prefix).

    Example::

        with ui.card():
            form = PydanticForm(LoggingConfig)

        # A dict of plain values for YAML; infinity and NaN stay numbers
        data = form.get_value()
        form.set_value(data)      # populate from dict
    """

    def __init__(
        self,
        model_cls: type[BaseModel],
        instance: BaseModel | dict | None = None,
        config: FormConfig | None = None,
    ) -> None:
        """Initialise the form for the given Pydantic model class."""
        self._model_cls = model_cls
        self._config = config or FormConfig()
        self._field_bindings: dict[str, FieldBinding] = {}
        # Per plugin select: its sub-form ("form"), the config class it was built
        # from ("config_model") and a callable that sets the parent fields the
        # plugin redeclares to its defaults ("apply_defaults").
        self._plugin_sub_forms: dict[str, dict[str, Any]] = {}
        # Per plugin select: the type the entry was loaded with, and the entry's
        # keys the base model does not declare (_keep_undeclared).
        self._undeclared: dict[str, tuple[Any, dict[str, Any]]] = {}
        # The loaded keys the model does not declare, in a form without a plugin
        # select whose configuration keeps them (_keep_undeclared).
        self._undeclared_here: dict[str, Any] = {}
        self._prefix = self._config.css_prefix
        self.last_validation_error: ValidationError | None = None
        self._logged_refusal: str | None = None
        # The values the model refused last, as text, and its refusal.
        self._last_refusal: tuple[str, ValueError] | None = None

        # Resolve initial data
        initial: dict[str, Any] = {}
        if isinstance(instance, BaseModel):
            initial = instance.model_dump()
        elif isinstance(instance, dict):
            initial = instance
        self._initial = initial

        # Render
        self._render()
        self._keep_undeclared(initial)
        if not initial:
            # A new form keeps its pre-selected plugin: give the fields that
            # plugin redeclares its defaults, as picking it would.
            for ref in self._plugin_sub_forms.values():
                if ref.get("apply_defaults") is not None:
                    ref["apply_defaults"]()

    # ── Public API ───────────────────────────────────────────────────

    @property
    def model_cls(self) -> type[BaseModel]:
        """The Pydantic model class this form renders."""
        return self._model_cls

    def get_value(self) -> dict:
        """Collect current form values as a dict of plain values for YAML.

        Infinity and NaN stay numbers.  A loaded value that the user has not
        changed is given back as the file gives it, also when the model reads
        another one from it (DEBUG from debug), but for a tuple, which becomes
        a list.  So is the value of an undeclared key.

        Attempts to validate through the model class for clean
        serialisation.  Falls back to raw dict on validation failure, with
        each list as the model reads it, and logs the refusal when it, or a
        value it refuses, differs from the last one logged, or when the form was
        valid in between.  The log gets each refused value's place and the
        reason, not the value, which may be a secret.

        A plugin sub-form adds the plugin's own fields.  For a field this
        form renders, its own value is kept: the sub-form does not render
        that field, and its values give it the plugin model's default (None
        for an unset optional field), which would replace what was loaded or
        typed here.

        A form with a plugin select also gives back the loaded entry's keys
        that neither its model nor the selected plugin's config class
        declares, while the type is the one the entry was loaded with. They
        have no widget, and never replace a value of the form or its
        sub-form.  A form without a plugin select gives back the undeclared
        keys it was loaded with when its configuration keeps them.
        """
        raw: dict[str, Any] = {
            name: binding.getter() for name, binding in self._field_bindings.items()
        }

        # Merge plugin sub-form values into raw dict, keeping this form's own
        for _field_name, ref in self._plugin_sub_forms.items():
            sub = ref.get("form")
            if sub is not None:
                for key, value in sub.get_value().items():
                    if key not in self._field_bindings:
                        raw[key] = value

        for field_name, (loaded_type, keys) in self._undeclared.items():
            # Another plugin's keys mean nothing to this one. The file may give
            # as binary data a type that is picked again as text.
            if self._read_value(field_name, raw[field_name]) != self._read_value(
                field_name, loaded_type
            ):
                continue
            config_model = self._plugin_sub_forms[field_name]["config_model"]
            declared = config_model.model_fields if config_model else {}
            for key, value in keys.items():
                if key not in declared:
                    raw.setdefault(key, value)
        for key, value in self._undeclared_here.items():
            raw.setdefault(key, value)

        try:
            validated = self._build_model(raw)
            self.last_validation_error = None
            self._logged_refusal = None
            saved = dump_as_loaded(validated)
            for name, binding in self._field_bindings.items():
                if name in saved and binding.is_as_loaded():
                    saved[name] = with_given_values(saved[name], raw[name])
            return saved
        except (ValidationError, ValueError) as exc:
            self.last_validation_error = (
                exc if isinstance(exc, ValidationError) else None
            )
            # The page reads its forms every second. The text compared has the
            # refused values, the one logged does not.
            refusal = str(exc)
            if refusal != self._logged_refusal:
                self._logged_refusal = refusal
                logger.warning(
                    "Validation failed for %s, returning raw values: %s",
                    self._model_cls.__name__,
                    refusal_text(exc),
                )
            for name, binding in self._field_bindings.items():
                # The textarea of a list of numbers gives text.
                if (
                    binding.field_type == "scalar"
                    and isinstance(raw[name], list)
                    and not binding.is_as_loaded()
                ):
                    raw[name] = self._read_value(name, raw[name])[0]
            return copy_for_yaml(raw)

    def _build_model(self, raw: dict[str, Any]) -> BaseModel:
        """Build the model, without asking it twice in a row about refused values.

        The page reads its forms every second, and a validator may log each value
        it refuses.

        Args:
            raw: The form's values.

        Returns:
            The model.

        Raises:
            ValueError: The model refuses the values, now or the last time.
        """
        values = repr(raw)
        if self._last_refusal is not None and self._last_refusal[0] == values:
            # Without its traceback, which each raise would make longer
            raise self._last_refusal[1].with_traceback(None)
        self._last_refusal = None
        try:
            return self._model_cls(**raw)
        except ValueError as exc:
            self._last_refusal = (values, exc)
            raise

    def get_state(self) -> dict:
        """Return what :meth:`set_value` needs to fill another form like this one.

        Returns:
            dict: What :meth:`get_value` returns, with the entries of a mapping of
            models, such as a test's services, as their editor holds them: a dict of an
            entry would give every setting, and the editor would no longer know which of
            them the file gave.
        """
        state = self.get_value()
        for name, binding in self._field_bindings.items():
            if isinstance(binding.widget, KeyedModelEditor):
                state[name] = binding.widget.get_state()
        return state

    def set_field_value(self, field_name: str, value: Any) -> None:
        """Set a single field's value by name."""
        binding = self._field_bindings.get(field_name)
        if binding:
            binding.setter(value)

    def get_field_value(self, field_name: str) -> Any:
        """Return a single field's current value, before the model reads it.

        Args:
            field_name: The name of a field this form renders.

        Returns:
            The value its widget gives.

        Raises:
            KeyError: The form renders no field of that name.
        """
        return self._field_bindings[field_name].getter()

    def set_value(self, data: dict) -> None:
        """Populate form widgets from a dict.

        In a form that keeps undeclared keys, those of the dict replace those
        of an earlier load.
        """
        if not isinstance(data, dict):
            return
        for name, ref in self._plugin_sub_forms.items():
            if name in data:
                # For the select's setter, which is given the type alone.
                ref["entry"] = data
        for name, binding in self._field_bindings.items():
            if name in data:
                binding.setter(data[name])

        # Propagate to plugin sub-forms (they pick their own fields)
        for _field_name, ref in self._plugin_sub_forms.items():
            sub = ref.get("form")
            if sub is not None:
                sub.set_value(data)

        self._keep_undeclared(data)

    def forget_undeclared(self) -> None:
        """Forget the loaded keys no widget shows, those of nested sections too.

        The next entry may leave out a section, and then set_value does not reach
        the keys this form remembers for it.
        """
        self._undeclared.clear()
        self._undeclared_here = {}
        for binding in self._field_bindings.values():
            sub_form = binding.sub_form()
            if sub_form is not None:
                sub_form.forget_undeclared()

    def open_to_notes(self) -> None:
        """Open each section and panel around a line about a loaded value.

        A panel of a group, such as a test's, stays as it is: one of them is open
        at a time.
        """
        for element in self._column.descendants():
            if NOTE_COLOUR not in element.classes:
                continue
            for around in element.ancestors():
                if isinstance(around, ui.expansion) and "group" not in around.props:
                    around.open()

    def _keep_undeclared(self, data: dict) -> None:
        """Remember a loaded entry's keys that no widget of this form shows.

        A form with a plugin select remembers them with the type they belong
        to: the entry's, or the one the select shows when the entry gives
        none. Any other form remembers them only when its configuration keeps
        undeclared keys and its model accepts them. A key that is no text
        (YAML's ``1:`` or ``yes:``) is left out, since the model is built from
        keywords.

        Args:
            data: The loaded entry.
        """
        keys = {
            key: value
            for key, value in data.items()
            if isinstance(key, str) and key not in self._model_cls.model_fields
        }
        for field_name in self._plugin_sub_forms:
            loaded_type = data.get(field_name)
            if loaded_type is None:
                loaded_type = self._field_bindings[field_name].getter()
            self._undeclared[field_name] = (loaded_type, keys)
        if (
            self._config.keep_undeclared
            and not self._plugin_sub_forms
            and self._model_cls.model_config.get("extra") == "allow"
        ):
            self._undeclared_here = keys

    def _read_value(self, name: str, value: Any) -> tuple[Any, str | None]:
        """Read a value for one field as the model reads it at load.

        Args:
            name: The field's name.
            value: The value as given, such as a level in lower case or a
                switch written as quoted text.

        Returns:
            The value the model keeps and None, or the value as given and why
            the model refuses it.
        """
        target = self._model_cls.model_construct()
        try:
            self._model_cls.__pydantic_validator__.validate_assignment(
                target, name, value
            )
        except ValidationError as exc:
            return value, "; ".join(error["msg"] for error in exc.errors())
        return getattr(target, name), None

    # ── Tooltip builder (contextual tooltips) ────────────────────────

    def _build_tooltip(self, name: str, field_info) -> str:
        """Build a rich contextual tooltip from field metadata.

        Combines the field description, example values from
        ``json_schema_extra``, and domain-specific hints into a single
        tooltip string.  Returns an empty string if no information is
        available, allowing callers to skip adding a tooltip.
        """
        parts: list[str] = []
        extra = field_info.json_schema_extra or {}
        if not isinstance(extra, dict):
            extra = {}

        # Description (the primary source of guidance)
        desc = field_info.description
        if desc:
            parts.append(desc)

        # Example from json_schema_extra
        example = extra.get("example")
        if example is not None:
            parts.append(f"Example: {example}")

        # Default value hint
        default = field_info.default
        if default is not None and default is not PydanticUndefined:
            parts.append(f"Default: {default}")

        # Allowed values hint (for constrained types), read as the number and
        # port inputs read their bounds, so their tooltips name the bounds
        # they enforce; another input names them too but does not enforce them
        metadata = self._bound_constraints(field_info)
        if metadata:
            constraints = []
            for m in metadata:
                if hasattr(m, "ge") and m.ge is not None:
                    constraints.append(f"≥{m.ge}")
                if hasattr(m, "gt") and m.gt is not None:
                    constraints.append(f"＞{m.gt}")
                if hasattr(m, "le") and m.le is not None:
                    constraints.append(f"≤{m.le}")
                if hasattr(m, "lt") and m.lt is not None:
                    constraints.append(f"＜{m.lt}")
            if constraints:
                parts.append(f"Constraints: {', '.join(constraints)}")

        # Domain-specific hints from json_schema_extra
        hint = extra.get("hint")
        if hint:
            parts.append(f"💡 {hint}")

        return "\n".join(parts)

    # ── Rendering ────────────────────────────────────────────────────

    def _render(self) -> None:
        """Render all fields into the currently active NiceGUI container."""
        model_fields = self._model_cls.model_fields
        complex_fields = get_complex_fields(self._model_cls)

        # Separate fields into categories
        categorised: dict[str, list[str]] = {}
        advanced_names: list[str] = []
        regular_names: list[str] = []

        for name, finfo in model_fields.items():
            if name in self._config.exclude_fields:
                continue
            extra = finfo.json_schema_extra or {}
            if (
                isinstance(extra, dict)
                and extra.get("advanced")
                and not self._config.show_advanced
            ):
                advanced_names.append(name)
                continue
            if (
                self._config.group_by_category
                and isinstance(extra, dict)
                and "category" in extra
            ):
                cat = extra["category"]
                categorised.setdefault(cat, []).append(name)
            else:
                regular_names.append(name)

        with ui.column().classes(f"w-full {self._prefix}-form") as self._column:
            self._render_field_list(regular_names, model_fields, complex_fields)

            # Render categorised groups
            for cat, names in categorised.items():
                with ui.expansion(
                    cat.replace("_", " ").title(), icon="category"
                ).classes(f"w-full {self._prefix}-category-{cat}"):
                    self._render_field_list(names, model_fields, complex_fields)

            # Render advanced fields behind toggle
            if advanced_names:
                with ui.expansion("Advanced", icon="tune").classes(
                    f"w-full {self._prefix}-advanced"
                ):
                    self._render_field_list(
                        advanced_names, model_fields, complex_fields
                    )

    def _render_field_list(self, names, model_fields, complex_fields):
        """Render a list of field names."""
        for name in names:
            if name in complex_fields:
                info = complex_fields[name]
                initial_val = self._initial.get(name)
                if name not in self._initial and self._config.call_default_factory:
                    initial_val = self._opening_default(model_fields[name])
                widget = create_widget_for_field(
                    name,
                    info,
                    initial_value=initial_val,
                    read=partial(self._read_value, name),
                )
                if name in self._initial and initial_val is None:
                    # A null the instance gives is not a field it leaves out.
                    widget.set_value(None)
                self._field_bindings[name] = FieldBinding(
                    getter=widget.get_value,
                    setter=widget.set_value,
                    field_type="complex",
                    widget=widget,
                    shows_refused=lambda value: True,
                    is_as_loaded=lambda: True,
                )
            else:
                finfo = model_fields[name]
                self._render_field(name, finfo)

    def _opening_default(self, field_info) -> Any:
        """Return what a field opens with when the instance does not give it.

        That is the class's default.  One a ``default_factory`` builds counts
        only when the form's configuration asks for it, and then an optional
        section whose built default is not enabled opens switched off, so that
        its switch does not show it as enabled.

        Args:
            field_info: The pydantic ``FieldInfo`` of the field.

        Returns:
            The default, or None when there is none to open with.
        """
        default = field_info.get_default(
            call_default_factory=self._config.call_default_factory
        )
        if default is PydanticUndefined:
            return None
        if field_info.default_factory is not None and isinstance(default, BaseModel):
            _, optional = self._unwrap_optional(field_info.annotation)
            if optional and getattr(default, "enabled", True) is False:
                return None
        return default

    def _render_field(self, name: str, field_info) -> None:
        """Dispatch to the appropriate renderer based on type annotation."""
        annotation = field_info.annotation
        if name in self._initial:
            default = self._initial[name]
        else:
            default = self._opening_default(field_info)
        extra = field_info.json_schema_extra or {}

        # Specialized widget_type overrides (checked before type-based dispatch)
        if isinstance(extra, dict) and extra.get("widget_type") == "protocol_select":
            self._render_protocol_select(name, field_info, default)
            return

        if (
            isinstance(extra, dict)
            and extra.get("widget_type") == "implementation_select"
        ):
            self._render_implementation_select(name, field_info, default)
            return

        if isinstance(extra, dict) and extra.get("widget_type") == "plugin_select":
            self._render_plugin_select(name, field_info, default, extra)
            return

        if isinstance(extra, dict) and extra.get("widget_type") == "port":
            self._render_port(name, field_info, default)
            return

        inner, is_optional = self._unwrap_optional(annotation)

        # Enum and Literal
        enum_cls = self._find_enum(inner)
        if enum_cls is not None or get_origin(inner) is Literal:
            choices = [e.value for e in enum_cls] if enum_cls else list(get_args(inner))
            if is_optional:
                choices = {None: _NOT_SET, **{each: str(each) for each in choices}}
            self._render_choice(name, field_info, default, choices)
            return

        # Nested BaseModel
        if isinstance(inner, type) and issubclass(inner, BaseModel):
            if is_optional:
                self._render_optional_model(name, inner, field_info, default)
            else:
                self._render_nested_model(name, inner, field_info, default)
            return

        # list[str] / list[int] / bare list
        if inner is list or get_origin(inner) is list:
            args = get_args(inner)
            elem = args[0] if args else str
            if not (isinstance(elem, type) and issubclass(elem, BaseModel)):
                self._render_list_scalar(name, field_info, default)
                return

        # Scalars
        if inner is bool or inner == bool:
            if is_optional:
                choices = {None: _NOT_SET, True: "on", False: "off"}
                self._render_choice(name, field_info, default, choices)
            else:
                self._render_bool(name, field_info, default)
        elif inner is int or inner == int:
            self._render_number(name, field_info, default, step=1)
        elif inner is float or inner == float:
            self._render_number(name, field_info, default, step=0.1)
        else:
            self._render_str(name, field_info, default)

    # ── Scalar renderers ─────────────────────────────────────────────

    def _render_str(self, name, field_info, default):
        """Render a text input field.

        An input left empty, or emptied, gives None for an ``Optional`` field,
        which is saved as null; for any other field it gives empty text.

        A loaded value that is no text shows as the text the model reads. One the
        model refuses, None included, leaves the input empty, and a line below it
        names the value and why; so does an empty text of an ``Optional`` field,
        which the input could not tell from null. Each is given back as loaded
        until the user types.
        """
        label = name.replace("_", " ").title()
        _, optional = self._unwrap_optional(field_info.annotation)
        with ui.row().classes(f"w-full items-center {self._prefix}-field") as row:
            inp = ui.input(label, value="").classes(
                f"flex-grow {self._prefix}-field-str"
            )
            tooltip_text = self._build_tooltip(name, field_info)
            if tooltip_text:
                inp.tooltip(tooltip_text)
        held = self._held_in(row)

        def _set_text(v):
            held.drop()
            read, refusal = self._read_value(name, v)
            if isinstance(v, str):
                inp.value = v
                if optional and v == "":
                    held.hold(v, refusal)
                elif refusal is None and not _is_same(read, v):
                    held.hold(v, is_named=False)
                return
            is_shown = refusal is None
            inp.value = str(read) if is_shown and read is not None else ""
            if v is not None or not is_shown:
                held.hold(v, refusal, is_named=not is_shown)

        inp.on_value_change(held.drop)
        if name in self._initial or default is not None:
            _set_text(default)
        self._field_bindings[name] = FieldBinding(
            getter=lambda: held.or_shown(
                None if optional and inp.value == "" else inp.value
            ),
            setter=_set_text,
            field_type="scalar",
            shows_refused=lambda value: True,
            is_as_loaded=held.is_holding,
        )

    def _render_number(self, name, field_info, default, step: int | float = 1):
        """Render a numeric input with optional min/max from Pydantic metadata.

        An empty input gives None. A field that is not given and has no default
        opens empty when it is optional, else at its lower bound, or at 0
        without one.

        A number written as text shows as the number the model reads, and is
        given back as text until the user types another. The input cannot show
        any other value but a number, nor infinity or NaN: it stays empty, a line
        below it names the value, and why the model refuses it when it does, and
        the value is given back until the user types a number. A bool counts as
        no number, and so does None, but for an optional field.
        """
        label = name.replace("_", " ").title()
        extra = field_info.json_schema_extra or {}
        _, optional = self._unwrap_optional(field_info.annotation)

        # Bounds from the field's ge/gt/le/lt constraints
        kwargs: dict[str, Any] = {"step": step}
        min_val, max_val = self._numeric_bounds(field_info, step)
        if min_val is not None:
            kwargs["min"] = min_val
        if max_val is not None:
            kwargs["max"] = max_val

        with ui.row().classes(f"w-full items-center {self._prefix}-field") as row:
            inp = ui.number(label, value=None, **kwargs).classes(
                f"flex-grow {self._prefix}-field-number"
            )
            if isinstance(extra, dict) and "unit" in extra:
                ui.label(extra["unit"]).classes("text-caption text-grey-6")
            tooltip_text = self._build_tooltip(name, field_info)
            if tooltip_text:
                inp.tooltip(tooltip_text)
        held = self._held_in(row)

        def _set_number(v):
            held.drop()
            shown, refusal = v, None
            if not self._is_shown_number(v):
                read, refusal = self._read_value(name, v)
                shown = read if isinstance(v, str) else v
            if self._is_shown_number(shown) or (shown is None and optional):
                inp.value = shown
                if isinstance(v, str):
                    held.hold(v, is_named=False)
            else:
                inp.value = None
                held.hold(v, refusal)

        inp.on_value_change(held.drop)
        if name in self._initial or default is not None:
            _set_number(default)
        elif not optional:
            inp.value = 0 if min_val is None else min_val

        self._field_bindings[name] = FieldBinding(
            getter=lambda: held.or_shown(inp.value),
            setter=_set_number,
            field_type="scalar",
            shows_refused=lambda value: True,
            is_as_loaded=held.is_holding,
        )

    @staticmethod
    def _is_shown_number(value: Any) -> bool:
        """Tell whether a number input can show a value: no bool, infinity or NaN."""
        if isinstance(value, float):
            return math.isfinite(value)
        return isinstance(value, int) and not isinstance(value, bool)

    def _held_in(self, container) -> _HeldValue:
        """Return what keeps a loaded value of a field until its widget changes.

        Args:
            container: The element that takes the line about the value.
        """
        return _HeldValue(note_in(container, self._prefix))

    def _render_choice(self, name, field_info, default, choices):
        """Render an enum or Literal, or an optional switch, as a dropdown.

        The first option of an optional field, "not set", gives None, which is
        saved as null, and can be picked again. A given value is read as the
        model reads it, so a level in lower case or a quoted switch shows as the
        choice it loads as; it is given back as it was given until the user picks
        another option. One the model refuses is an option of its own, unless it
        is one of the choices, with a line that names it and why, also when the
        user picks it again after another.

        A field that is not given and has no default opens at its first option.

        Args:
            name: The field's name.
            field_info: The pydantic ``FieldInfo`` of the field.
            default: The value the field opens with.
            choices: The values of the field, or the label of each.
        """
        label = name.replace("_", " ").title()
        with ui.row().classes(f"w-full items-center {self._prefix}-field") as row:
            sel = ui.select(choices, label=label, value=next(iter(choices))).classes(
                f"flex-grow {self._prefix}-field-enum"
            )
            tooltip_text = self._build_tooltip(name, field_info)
            if tooltip_text:
                sel.tooltip(tooltip_text)
        held = self._held_in(row)

        def _set_choice(v):
            held.drop()
            v = v.value if isinstance(v, Enum) else v
            read, refusal = self._read_value(name, v)
            options = choices
            if refusal is None:
                shown = read.value if isinstance(read, Enum) else read
            elif any(_is_same(each, v) for each in choices):
                shown = v
            else:
                shown = _RefusedValue(v, refusal)
                labels = (
                    choices
                    if isinstance(choices, dict)
                    else {each: str(each) for each in choices}
                )
                named = "null" if v is None else repr(v)
                options = {**labels, shown: f"{named} (refused)"}
            sel.set_options(options, value=shown)
            if refusal is not None or not _is_same(shown, v):
                held.hold(v, refusal, is_named=refusal is not None)

        def _take_pick(_event):
            held.drop()
            if isinstance(sel.value, _RefusedValue):
                held.hold(sel.value.value, sel.value.refusal)

        sel.on_value_change(_take_pick)
        if name in self._initial or default is not None:
            _set_choice(default)
        self._field_bindings[name] = FieldBinding(
            getter=lambda: held.or_shown(sel.value),
            setter=_set_choice,
            field_type="scalar",
            shows_refused=lambda value: True,
            is_as_loaded=held.is_holding,
        )

    def _render_bool(self, name, field_info, default):
        """Render a boolean toggle switch.

        A value the model accepts shows as the model reads it, so a quoted
        "false" is off, and is given back as it was given until the user
        switches. For any other value but true and false the switch stands
        in the middle, neither on nor off, a line below it names the value and
        why the model refuses it, and the value is given back until the user
        switches. The first click switches on.
        """
        label = name.replace("_", " ").title()
        with ui.row().classes(f"w-full items-center {self._prefix}-field") as row:
            sw = ui.switch(label).classes(f"{self._prefix}-field-bool")
            tooltip_text = self._build_tooltip(name, field_info)
            if tooltip_text:
                sw.tooltip(tooltip_text)
        held = self._held_in(row)

        def _set_switch(v):
            held.drop()
            shown, refusal = (
                (v, None) if isinstance(v, bool) else self._read_value(name, v)
            )
            if isinstance(shown, bool):
                sw.value = shown
                if not _is_same(shown, v):
                    held.hold(v, is_named=False)
            else:
                sw.value = None
                held.hold(v, refusal)

        sw.on_value_change(held.drop)
        if name in self._initial or default is not None:
            _set_switch(default)
        self._field_bindings[name] = FieldBinding(
            getter=lambda: held.or_shown(sw.value),
            setter=_set_switch,
            field_type="scalar",
            shows_refused=lambda value: True,
            is_as_loaded=held.is_holding,
        )

    def _render_list_scalar(self, name, field_info, default):
        """Render a list-of-scalars field as a multi-line textarea.

        One line is one item, kept as typed except in a list of service
        names, whose lines lose their surrounding spaces.  An empty
        textarea gives an empty list, or None for an optional field, so the
        field stays unset rather than set to a list of nothing.

        For a value that is no list, and for a list the model refuses because an
        item is no text, the textarea is empty, a line below it names the value
        and why the model refuses it, and the value is given back until the user
        types.  So it is for None, but for an optional field.

        A loaded list whose lines would give another one is given back until the
        user types too: one with an item that is blank or holds a line break,
        which a line below the textarea names, but for a list of service names,
        and one with binary data, which shows as the text the model reads.
        """
        label = name.replace("_", " ").title()
        _, optional = self._unwrap_optional(field_info.annotation)
        with ui.column().classes(f"w-full {self._prefix}-field") as column:
            ui.label(label).classes(
                f"text-subtitle2 text-grey-8 {self._prefix}-field-label"
            )
            ta = (
                ui.textarea()
                .classes(f"w-full {self._prefix}-field-list")
                .props("rows=3")
            )
            tooltip_text = self._build_tooltip(name, field_info)
            if tooltip_text:
                ta.tooltip(tooltip_text)
        held = self._held_in(column)

        def _set_items(v):
            held.drop()
            is_text = isinstance(v, list) and all(isinstance(x, str) for x in v)
            items, refusal = (v, None) if is_text else self._read_value(name, v)
            if not isinstance(v, list) or refusal is not None:
                # An item that is no text, such as a number, shows only in a list
                # the model accepts with it.
                items = None
            ta.value = "" if items is None else "\n".join(map(str, items))
            if items is None:
                if v is not None or not optional:
                    held.hold(v, refusal)
            elif name not in _SERVICE_NAME_LISTS and _lines() != list(map(str, items)):
                held.hold(v, self._read_value(name, v)[1])
            elif not is_text and not _is_same(items, v):
                held.hold(v, is_named=False)

        def _lines():
            return [line for line in ta.value.split("\n") if line.strip()]

        def _get_items():
            items = _lines()
            if name in _SERVICE_NAME_LISTS:
                items = [line.strip() for line in items]
            return held.or_shown(items if items or not optional else None)

        ta.on_value_change(held.drop)
        if name in self._initial or isinstance(default, list):
            _set_items(default)
        self._field_bindings[name] = FieldBinding(
            getter=_get_items,
            setter=_set_items,
            field_type="scalar",
            shows_refused=lambda value: True,
            is_as_loaded=held.is_holding,
        )

    def _render_port(self, name, field_info, default):
        """Render a port number input whose bounds follow the field.

        The minimum and maximum come from the field's ``ge``/``gt`` and
        ``le``/``lt`` constraints: its own, or, when it declares none, those
        inside its ``Optional[Annotated[...]]`` type; a bound neither gives is
        1 for the minimum and 65535 for the maximum.  A port missing from the
        instance shows the field's default value; a field with no default
        value opens empty, and so does one whose default comes from a
        ``default_factory``, unless the form's configuration sets
        ``call_default_factory``.  A value that is not an int
        (None, a string, a float or a bool), whether it is the initial value
        or one set later, shows an empty input, and an empty input gives
        None, so the model's own validation decides whether the port may be
        left unset.  A whole number typed in reads back as an int; a number
        with a fraction reads back as it is, so the model refuses it.
        """
        label = name.replace("_", " ").title()
        low, high = self._numeric_bounds(field_info, step=1)
        low = 1 if low is None else low
        high = 65535 if high is None else high
        with ui.row().classes(f"w-full items-center {self._prefix}-field"):
            inp = ui.number(
                label, value=self._port_shown(default), min=low, max=high, step=1
            ).classes(f"flex-grow {self._prefix}-field-number")
            tooltip_text = self._build_tooltip(name, field_info)
            if tooltip_text:
                inp.tooltip(tooltip_text)
        self._field_bindings[name] = FieldBinding(
            getter=lambda i=inp: self._port_read(i.value),
            setter=lambda v, i=inp: setattr(i, "value", self._port_shown(v)),
            field_type="scalar",
        )

    @staticmethod
    def _port_shown(value: Any) -> int | None:
        """Return the value a port input shows: an int, never a bool, else None."""
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return None

    @staticmethod
    def _port_read(value: Any) -> Any:
        """Read a port input's value: None when empty, an int when whole.

        A number with a fraction is returned as it is, so the model refuses it
        rather than the form dropping the fraction.
        """
        if value is None:
            return None
        if isinstance(value, float) and not value.is_integer():
            return value
        return int(value)

    # ── Type introspection helpers ───────────────────────────────────

    @staticmethod
    def _numeric_bounds(
        field_info, step: int | float
    ) -> tuple[float | None, float | None]:
        """Read a numeric field's lowest and highest allowed input value.

        ``ge`` and ``le`` give a bound as it is.  ``gt`` and ``lt`` exclude
        their value, so they give the value one ``step`` inside it.  When a
        field declares more than one bound on a side, the tighter one wins,
        compared by the declared values before the step is applied: the
        highest lower bound and the lowest upper bound, an exclusive bound
        winning over an inclusive one of the same value.  The bounds are read
        from the constraints ``_bound_constraints`` returns.

        Args:
            field_info: The pydantic ``FieldInfo`` of the field.
            step: The input's step, added to ``gt`` and taken from ``lt``.

        Returns:
            ``(low, high)``, each None when no bound on that side was read:
            the constraints inside an ``Annotated`` type are read only when
            the field's own metadata gives no bound at all, so with an outer
            ``ge`` and an inner ``le`` the high side is None.
        """
        # Each bound as (declared value, exclusive)
        lows: list[tuple[float, bool]] = []
        highs: list[tuple[float, bool]] = []
        for m in PydanticForm._bound_constraints(field_info):
            if getattr(m, "ge", None) is not None:
                lows.append((m.ge, False))
            if getattr(m, "gt", None) is not None:
                lows.append((m.gt, True))
            if getattr(m, "le", None) is not None:
                highs.append((m.le, False))
            if getattr(m, "lt", None) is not None:
                highs.append((m.lt, True))
        low = high = None
        if lows:
            value, exclusive = max(lows)
            low = value + step if exclusive else value
        if highs:
            value, exclusive = min(highs, key=lambda bound: (bound[0], not bound[1]))
            high = value - step if exclusive else value
        return low, high

    @staticmethod
    def _bound_constraints(field_info) -> list:
        """Return the items a numeric field's bounds are read from.

        That is the field's own metadata when it declares a ``ge``, ``gt``,
        ``le`` or ``lt``, or when its unwrapped type is not ``Annotated``.
        Otherwise, as for ``Optional[Annotated[int, Field(ge=...)]]``, it is
        what the ``Annotated`` type of the unwrapped Optional declares: each
        item's ``metadata`` items when that is a non-empty list or tuple (as a
        ``FieldInfo`` with constraints has), and any other item as it is (a
        bare ``annotated_types`` bound, but also a doc string, a validator or
        None).  The nested level is read only when the field's own metadata
        gives no bound, so the two levels are never merged.  pydantic replaces
        an inner bound with an outer one of the same key but applies both when
        the keys differ, so bounds split across the two levels are read only
        in part: the input then follows the field's own bounds alone.

        Args:
            field_info: The pydantic ``FieldInfo`` of the field.

        Returns:
            The items, possibly empty; not all of them are constraints, and
            callers read only their ``ge``, ``gt``, ``le`` and ``lt``.
        """
        keys = ("ge", "gt", "le", "lt")
        metadata = list(field_info.metadata or [])
        if any(getattr(m, key, None) is not None for m in metadata for key in keys):
            return metadata
        inner, _ = PydanticForm._unwrap_optional(field_info.annotation)
        if get_origin(inner) is not Annotated:
            return metadata
        nested: list = []
        for item in get_args(inner)[1:]:
            # Only a non-empty list or tuple of metadata (as a FieldInfo with
            # constraints has) is spread; an item whose 'metadata' attribute
            # is anything else stays whole
            inner_metadata = getattr(item, "metadata", None)
            if isinstance(inner_metadata, (list, tuple)) and inner_metadata:
                nested.extend(inner_metadata)
            else:
                nested.append(item)
        return nested

    @staticmethod
    def _unwrap_optional(annotation) -> tuple[Any, bool]:
        """Unwrap ``Optional[T]`` → ``(T, True)``.

        A non-optional annotation gives ``(annotation, False)``.
        """
        origin = get_origin(annotation)
        if origin is Union:
            args = get_args(annotation)
            non_none = [a for a in args if a is not type(None)]
            if len(non_none) == 1 and type(None) in args:
                return non_none[0], True
        return annotation, False

    @staticmethod
    def _find_enum(annotation) -> type[Enum] | None:
        """Return the Enum class if *annotation* is an Enum type, else None."""
        if isinstance(annotation, type) and issubclass(annotation, Enum):
            return annotation
        return None
