"""Shadow's stop_time takes integer seconds and is checked by a v2 validator."""

import pytest
from pydantic import ValidationError

from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    GeneralConfig,
    ShadowNSConfig,
)


def test_integer_seconds_become_a_seconds_string():
    assert GeneralConfig(stop_time=300).stop_time == "300s"


def test_integer_seconds_in_a_shadow_config_become_a_seconds_string():
    config = ShadowNSConfig(general={"stop_time": 45})
    assert config.general.stop_time == "45s"


def test_a_string_with_a_unit_is_kept():
    assert GeneralConfig(stop_time="120s").stop_time == "120s"


def test_the_default_is_unchanged():
    assert GeneralConfig().stop_time == "300s"


@pytest.mark.parametrize(
    "stop_time, typed",
    [
        pytest.param(100, "100s", id="integer"),
        pytest.param("100", "100s", id="digit-string"),
        pytest.param("100s", "100s", id="seconds"),
        pytest.param("45s", "45s", id="other-seconds"),
        pytest.param(0, "0s", id="zero"),
    ],
)
def test_a_well_formed_stop_time_is_accepted(stop_time, typed):
    assert GeneralConfig(stop_time=stop_time).stop_time == typed


@pytest.mark.parametrize("stop_time", [100, "100", "100s", 0])
def test_an_accepted_stop_time_validates_again_unchanged(stop_time):
    typed = GeneralConfig(stop_time=stop_time).stop_time

    assert GeneralConfig(stop_time=typed).stop_time == typed


@pytest.mark.parametrize(
    "stop_time",
    [
        pytest.param(True, id="bool-true"),
        pytest.param(False, id="bool-false"),
        pytest.param(-5, id="negative-int"),
        pytest.param(-1, id="minus-one"),
        pytest.param(1.5, id="float"),
        pytest.param(None, id="none"),
        pytest.param("1m", id="minutes"),
        pytest.param("500ms", id="milliseconds"),
        pytest.param("1.5s", id="decimal-seconds"),
        pytest.param("1h", id="hours"),
        pytest.param("1d", id="days"),
        pytest.param("#s", id="yaml-comment"),
        pytest.param("fives", id="word"),
        pytest.param("abc: xs", id="yaml-mapping"),
        pytest.param("10 s", id="inner-space"),
        pytest.param("5s\nexperimental: {}", id="embedded-newline"),
        pytest.param("5s\n", id="trailing-newline"),
        pytest.param("١٠٠", id="arabic-indic-digits"),
        pytest.param("１００s", id="fullwidth-digits"),
    ],
)
def test_a_stop_time_that_is_not_whole_seconds_is_refused(stop_time):
    with pytest.raises(ValidationError, match="general.stop_time must be"):
        GeneralConfig(stop_time=stop_time)


def test_stop_time_has_a_before_mode_field_validator():
    decorators = GeneralConfig.__pydantic_decorators__
    assert decorators.validators == {}
    stop_time_validators = [
        d.info.mode
        for d in decorators.field_validators.values()
        if "stop_time" in d.info.fields
    ]
    assert stop_time_validators == ["before"]
