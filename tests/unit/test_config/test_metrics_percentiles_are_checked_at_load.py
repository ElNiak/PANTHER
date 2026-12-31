"""The metrics observer's percentiles are checked when the config loads.

``observers.metrics.percentiles`` is a list of numbers, each from 0 to 100. A
value outside that range, or one that is not a number, fails the config's load,
through ``MetricsObserverConfig`` and through the YAML file ``panther run``
loads, instead of breaking each test's metrics summary later.
"""

import pytest
import yaml
from pydantic import ValidationError

from panther.config import ConfigurationManager
from panther.config.core.models.observer import MetricsObserverConfig

REFUSED = [[150], [-5], ["high"], [50, None]]


def _write_config(tmp_path, percentiles):
    """Write a minimal experiment YAML whose metrics observer has these percentiles."""
    config = {
        "observers": {"metrics": {"percentiles": percentiles}},
        "tests": [
            {
                "name": "test1",
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "server",
                        },
                    }
                },
            }
        ],
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.dump(config))
    return str(path)


@pytest.mark.parametrize("percentiles", REFUSED)
def test_a_bad_percentile_is_refused_by_the_model(percentiles):
    """The model raises pydantic's ValidationError."""
    with pytest.raises(ValidationError, match="percentiles"):
        MetricsObserverConfig(percentiles=percentiles)


@pytest.mark.parametrize("percentiles", REFUSED)
def test_a_bad_percentile_fails_the_config_load(tmp_path, percentiles):
    """Loading the YAML file fails, naming the field."""
    with pytest.raises(ValueError, match="percentiles"):
        ConfigurationManager().load_full_config(_write_config(tmp_path, percentiles))


def test_a_bad_percentile_is_refused_on_assignment():
    """Setting the field on a loaded config is checked too."""
    config = MetricsObserverConfig()
    with pytest.raises(ValidationError, match="percentiles"):
        config.percentiles = [101]


@pytest.mark.parametrize("percentiles", [[50, 90, 95, 99], [0, 100], [99.5]])
def test_percentiles_from_0_to_100_load(tmp_path, percentiles):
    """The default list, both ends of the range and a fraction load unchanged."""
    global_config, _ = ConfigurationManager().load_full_config(
        _write_config(tmp_path, percentiles)
    )

    assert global_config.observers.metrics.percentiles == percentiles


def test_the_default_percentiles_are_accepted():
    """The model's own default passes its check."""
    assert MetricsObserverConfig().percentiles == [50, 90, 95, 99]


def test_numbers_typed_as_text_load_as_numbers():
    """Numbers written as text load as numbers."""
    assert MetricsObserverConfig(percentiles=["50", "99.5"]).percentiles == [50, 99.5]


@pytest.mark.parametrize("percentiles", [[True], [50, False]])
def test_a_boolean_percentile_is_refused(percentiles):
    """A YAML true or false is refused, not read as percentile 1 or 0."""
    with pytest.raises(ValidationError, match="percentiles"):
        MetricsObserverConfig(percentiles=percentiles)
