"""Base configuration class using pure Pydantic v2."""

import json
import types
from pathlib import Path
from typing import (
    Annotated,
    Any,
    Dict,
    List,
    Optional,
    Set,
    Type,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

import yaml
from pydantic import BaseModel, ConfigDict, ValidationInfo, field_validator

from .components.field_coercion import refuse_boolean
from .utils.merge import deep_merge
from .utils.sensitive_keys import mask_sensitive, sensitive_placeholder

T = TypeVar("T", bound="BaseConfig")


def _is_integer_annotation(annotation: Any) -> bool:
    """Tell whether a field annotation is int, or int or None.

    Args:
        annotation: A field's annotation.

    Returns:
        True for int and for a union whose members other than None are all
        int, a member wrapped in ``Annotated`` (such as ``PositiveInt`` or
        ``conint(ge=0)`` in an ``Optional``) being read as the type it
        wraps; False for bool, float, a union with another type, and
        anything else.
    """
    if annotation is int:
        return True
    if get_origin(annotation) in (Union, types.UnionType):
        members = [
            get_args(arg)[0] if get_origin(arg) is Annotated else arg
            for arg in get_args(annotation)
            if arg is not type(None)
        ]
        return bool(members) and all(member is int for member in members)
    return False


class BaseConfig(BaseModel):
    """Base for all PANTHER configuration models (pure Pydantic v2).

    Hierarchy::

        BaseConfig
        ├── GlobalConfig, LoggingConfig, PathsConfig, DockerConfig, ...
        ├── ExperimentConfig, TestConfig, StepsConfig, ExperimentMetadata
        ├── ServiceConfig, ProtocolConfig, NetworkConfig, ImplementationConfig
        ├── EnvironmentConfig
        │   ├── NetworkEnvironmentConfig
        │   └── ExecutionEnvironmentConfig
        └── ObserversConfig, BaseObserverConfig, ...

    model_config settings:
        - ``extra="allow"`` — plugins add custom fields without schema changes
        - ``validate_assignment=True`` — mutations are validated
        - ``use_enum_values=True`` — enums serialize as values
        - ``arbitrary_types_allowed=True`` — accepts non-standard types

    An integer field refuses true and false, which would otherwise load as 1
    and 0.

    Methods:
        Serialization: to_dict, to_yaml, to_json, save, load
        Merging: merge
        Introspection: validate_config, check_extra_fields, clone

    The text of a config (``str``, ``repr``, f-strings, ``%s``) masks the value
    of every sensitive field and key (``panther.config.core.utils.sensitive_keys``)
    in its fields and in the mappings, lists, tuples, sets, frozensets and plain
    pydantic models they hold, at any depth; a config it holds masks its own
    text. A secret inside a value of another type, such as a command string,
    is not masked. ``model_dump``, ``to_dict``, ``to_yaml`` and ``to_json`` keep
    the values.
    """

    model_config = ConfigDict(
        extra="allow",
        validate_assignment=True,
        use_enum_values=True,
        arbitrary_types_allowed=True,
    )

    @field_validator("*", mode="before")
    @classmethod
    def refuse_boolean_in_integer_fields(cls, value: Any, info: ValidationInfo) -> Any:
        """Refuse true or false in an integer field, before it is read as 1 or 0.

        Args:
            value: The configured value, as given.
            info: The field being validated.

        Returns:
            The value, unchanged.

        Raises:
            ValueError: If the field is int, or int or None, and the value is
                True or False.
        """
        field = cls.model_fields.get(info.field_name)
        if field is not None and _is_integer_annotation(field.annotation):
            return refuse_boolean(value, info.field_name)
        return value

    def __repr_args__(self):
        """Yield the fields pydantic's text shows, sensitive values masked."""
        for name, value in super().__repr_args__():
            placeholder = sensitive_placeholder(name) if name is not None else None
            yield name, placeholder if placeholder else mask_sensitive(value)

    def validate_config(self) -> "BaseConfig":
        """Perform full validation with context."""
        return self

    def to_dict(
        self, exclude_none: bool = True, exclude_defaults: bool = False
    ) -> Dict[str, Any]:
        """Convert to standard dictionary."""
        excluded_fields = {"model_fields", "model_config", "model_fields_set"}
        return self.model_dump(
            mode="json",
            exclude_none=exclude_none,
            exclude_defaults=exclude_defaults,
            exclude=excluded_fields,
        )

    def to_yaml(self) -> str:
        """Convert to YAML string."""
        return yaml.dump(self.to_dict(), default_flow_style=False, sort_keys=False)

    def to_json(self, indent: Optional[int] = 2) -> str:
        """Convert to JSON string."""
        return json.dumps(self.to_dict(), indent=indent)

    def merge(self, other: Union["BaseConfig", Dict[str, Any]]) -> "BaseConfig":
        """Deep merge with another configuration."""
        self_dict = self.to_dict(exclude_none=False)
        if isinstance(other, BaseConfig):
            other_dict = other.to_dict(exclude_none=False)
        else:
            other_dict = other
        merged = deep_merge(self_dict, other_dict)
        return self.__class__(**merged)

    def save(self, path: Union[str, Path], format: Optional[str] = None) -> None:
        """Save configuration to file."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if format is None:
            format = "json" if path.suffix == ".json" else "yaml"
        if format == "yaml":
            content = self.to_yaml()
        elif format == "json":
            content = self.to_json()
        else:
            raise ValueError(f"Unsupported format: {format}")
        path.write_text(content)

    @classmethod
    def load(cls: Type[T], path: Union[str, Path]) -> T:
        """Load configuration from file."""
        path = Path(path)
        if path.suffix in {".yaml", ".yml"}:
            with open(path) as f:
                data = yaml.safe_load(f)
        elif path.suffix == ".json":
            with open(path) as f:
                data = json.load(f)
        else:
            raise ValueError(f"Unsupported file type: {path.suffix}")
        return cls(**data)

    def clone(self) -> "BaseConfig":
        """Create a deep copy of the model."""
        return self.__class__(**self.to_dict(exclude_none=False))

    @classmethod
    def check_extra_fields(
        cls,
        data: Dict[str, Any],
        context_label: str = "",
        exclude: Optional[Set[str]] = None,
    ) -> List[str]:
        """Check for undeclared fields and log warnings.

        Args:
            data: Raw dictionary from YAML or user input.
            context_label: Label for log messages; defaults to class name.
            exclude: Field names to skip (e.g. builder-injected fields).

        Returns:
            List of extra field names found.
        """
        from .utils.field_partition import warn_extra_fields

        return warn_extra_fields(
            data, cls, context_label=context_label or cls.__name__, exclude=exclude
        )
