"""Four execution environments read ``output_format: json`` as their own default.

Earlier versions wrote that value, a default of the base class, into each saved
configuration, whatever the type. strace, gdb, helgrind and memcheck have no format of
this name, and the first three refuse every value that is not one of theirs. A plugin
of one's own may have one.
"""

import pytest
import yaml
from pydantic import Field, ValidationError

from panther.config.core.manager import ConfigurationManager
from panther.config.core.models.environment import ExecutionEnvironmentConfig


def load(tmp_path, environment):
    """Load an experiment file with one test and return its execution environment."""
    picoquic = {"name": "picoquic", "type": "iut"}
    quic = {"name": "quic", "version": "rfc9000"}
    test = {
        "name": "saved by an earlier run",
        "network_environment": {"type": "docker_compose"},
        "execution_environment": [environment],
        "services": {
            "server": {
                "implementation": picoquic,
                "protocol": {**quic, "role": "server"},
            },
            "client": {
                "implementation": picoquic,
                "protocol": {**quic, "role": "client", "target": "server"},
            },
        },
    }
    saved = tmp_path / "experiment_config.yaml"
    saved.write_text(yaml.safe_dump({"tests": [test]}), encoding="utf-8")
    [loaded] = ConfigurationManager().load_experiment_config(saved).tests
    [found] = loaded.execution_environment
    return found


@pytest.mark.parametrize(
    ("kind", "default"),
    [
        ("strace", "normal"),
        ("gdb", "detailed"),
        ("helgrind", "text"),
        ("memcheck", "xml"),
    ],
)
def test_the_saved_base_default_becomes_the_types_own(tmp_path, kind, default):
    """The file loads, and the environment works as if the line were not there."""
    found = load(tmp_path, {"type": kind, "output_format": "json"})

    assert found.output_format == default


def test_a_plugin_of_ones_own_keeps_its_json_format():
    """The rule is for the shipped types that have no format of this name."""

    class TracerConfig(ExecutionEnvironmentConfig):
        output_format: str = Field("text", description="text or json")

    found = TracerConfig(type="tracer", output_format="json")

    assert found.output_format == "json"


@pytest.mark.parametrize("kind", ["strace", "gdb", "helgrind"])
def test_another_unknown_format_is_still_refused(tmp_path, kind):
    """Only the exact word that earlier versions wrote is taken."""
    with pytest.raises(ValidationError, match="(?i)output.format must be one of"):
        load(tmp_path, {"type": kind, "output_format": "Json"})
