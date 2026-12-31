"""An integer config field refuses a YAML true or false instead of reading 1 or 0.

pydantic's lax mode reads True as 1 and False as 0 in an int field, so
``timeout: true`` would load as a one-second timeout. Every integer field of a
configuration model refuses a boolean with a message that names the field;
numeric text and the boolean fields themselves load as before.
"""

import types
import typing
from typing import Optional, Union

import pytest
from pydantic import PositiveInt, ValidationError, conint

from panther.config.core.base import BaseConfig
from panther.config.core.components.field_coercion import validate_integer_field
from panther.config.core.models.environment import EnvironmentConfig
from panther.config.core.models.experiment import StepsConfig, TestConfig
from panther.config.core.models.global_config import (
    DockerUserMappingConfig,
    FastFailConfig,
    MetricsConfig,
)
from panther.config.core.models.observer import (
    BaseObserverConfig,
    LoggerObserverConfig,
    MetricsObserverConfig,
    StorageObserverConfig,
)
from panther.config.core.models.service import NetworkConfig, ServiceConfig
from panther.plugins.environments.execution_environment.gdb import (
    config_schema as gdb_schema,
)
from panther.plugins.environments.execution_environment.gperf_cpu import (
    config_schema as gperf_cpu_schema,
)
from panther.plugins.environments.execution_environment.gperf_heap import (
    config_schema as gperf_heap_schema,
)
from panther.plugins.environments.execution_environment.helgrind import (
    config_schema as helgrind_schema,
)
from panther.plugins.environments.execution_environment.iterations import (
    config_schema as iterations_schema,
)
from panther.plugins.environments.execution_environment.memcheck import (
    config_schema as memcheck_schema,
)
from panther.plugins.environments.execution_environment.strace import (
    config_schema as strace_schema,
)
from panther.plugins.environments.network_environment.docker_compose import (
    config_schema as docker_compose_schema,
)
from panther.plugins.services.iut.quic.lsquic.config_schema import LsquicConfig

MODELS = [
    EnvironmentConfig,
    StepsConfig,
    TestConfig,
    DockerUserMappingConfig,
    FastFailConfig,
    MetricsConfig,
    BaseObserverConfig,
    LoggerObserverConfig,
    MetricsObserverConfig,
    StorageObserverConfig,
    NetworkConfig,
    ServiceConfig,
    gdb_schema.GdbConfig,
    gperf_cpu_schema.GperfCpuConfig,
    gperf_heap_schema.GperfHeapConfig,
    helgrind_schema.HelgrindConfig,
    iterations_schema.IterationsConfig,
    memcheck_schema.MemcheckConfig,
    strace_schema.StraceConfig,
    docker_compose_schema.DockerComposeConfig,
    LsquicConfig,
]

# Fields whose own validator refuses a boolean first, with its own message.
OWN_MESSAGE = [
    (gdb_schema.GdbConfig, "execution_timeout"),
    (strace_schema.StraceConfig, "string_limit"),
]


def integer_fields(model):
    """Return the names of a model's int and int-or-None fields, sorted.

    Args:
        model: A configuration model class.

    Returns:
        The sorted field names whose annotation is int, or a union whose
        members other than None are all int. A bool field is not one.
    """
    names = []
    for name, field in model.model_fields.items():
        annotation = field.annotation
        if annotation is int:
            names.append(name)
            continue
        origin = typing.get_origin(annotation)
        if origin is typing.Union or origin is types.UnionType:
            members = [
                member
                for member in typing.get_args(annotation)
                if member is not type(None)
            ]
            if members and all(member is int for member in members):
                names.append(name)
    return sorted(names)


@pytest.mark.parametrize("flag", [True, False])
def test_validate_integer_field_refuses_a_boolean(flag):
    with pytest.raises(ValueError, match=f"port must be a number, got {flag}"):
        validate_integer_field(flag, "port")


def assert_integer_fields_refuse(model, flag):
    """Assert that each integer field of a model refuses a boolean.

    Args:
        model: A configuration model class.
        flag: True or False.

    Returns:
        The number of fields checked.
    """
    fields = integer_fields(model)
    assert fields, f"{model.__name__} declares no integer field"
    for field in fields:
        config = model.model_construct()
        if (model, field) in OWN_MESSAGE:
            with pytest.raises(ValidationError):
                setattr(config, field, flag)
        else:
            with pytest.raises(
                ValidationError, match=f"{field} must be a number, got {flag}"
            ):
                setattr(config, field, flag)
    return len(fields)


@pytest.mark.parametrize("flag", [True, False])
def test_every_integer_config_field_refuses_a_boolean(flag):
    checked = sum(assert_integer_fields_refuse(model, flag) for model in MODELS)
    assert checked >= len(MODELS)


@pytest.mark.parametrize("flag", [True, False])
def test_the_ivy_tester_configs_integer_fields_refuse_a_boolean(flag):
    # Imported here, so that a checkout without the Ivy submodule still runs
    # every other test of this file.
    from panther.plugins.services.testers.panther_ivy.config_schema import (
        PantherIvyConfig,
    )

    assert assert_integer_fields_refuse(PantherIvyConfig, flag)


class FieldsAddedLater(BaseConfig):
    """Integer fields in the forms a later model may declare them."""

    optional_text_int: int | None = None
    optional_positive: Optional[PositiveInt] = None
    optional_bounded: Optional[conint(ge=0)] = None
    int_or_text: Union[int, str] = 0


@pytest.mark.parametrize(
    "field", ["optional_text_int", "optional_positive", "optional_bounded"]
)
def test_an_optional_constrained_integer_field_refuses_a_boolean(field):
    with pytest.raises(ValidationError, match=f"{field} must be a number, got True"):
        FieldsAddedLater(**{field: True})


def test_an_int_or_text_field_still_loads_a_boolean():
    assert FieldsAddedLater(int_or_text=True).int_or_text == 1


def test_a_boolean_is_refused_at_construction_too():
    with pytest.raises(ValidationError, match="custom_uid must be a number, got False"):
        DockerUserMappingConfig(custom_uid=False)
    with pytest.raises(ValidationError, match="iterations must be a number, got True"):
        TestConfig(name="t", iterations=True)


def test_numeric_text_and_booleans_elsewhere_still_load():
    assert FastFailConfig(timeout_cascade_threshold="3").timeout_cascade_threshold == 3
    assert LsquicConfig(idle_timeout="30").idle_timeout == 30
    assert FastFailConfig(enabled=False).enabled is False
    assert DockerUserMappingConfig(custom_uid=0).custom_uid == 0
