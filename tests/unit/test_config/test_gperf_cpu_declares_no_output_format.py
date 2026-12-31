"""gperf_cpu declares no output_format of its own.

Nothing reads a gperf_cpu entry's output_format: gperftools always writes the
CPU profile as a .prof file, and the PDF call graph is generate_pdf's choice.
GperfCpuConfig therefore inherits the field from ExecutionEnvironmentConfig,
with the base's default, and an entry that still sets the key loads without an
unknown-field warning.
"""

from panther.config.core.components.builders import ExperimentBuilder
from panther.config.core.models.environment import ExecutionEnvironmentConfig
from panther.plugins.environments.execution_environment.gperf_cpu.config_schema import (
    GperfCpuConfig,
)


def _experiment(entry):
    service = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000"},
    }
    return {
        "tests": [
            {
                "name": "gperf_cpu output format",
                "network_environment": {"type": "docker_compose"},
                "execution_environment": [entry],
                "services": {
                    "server": {
                        **service,
                        "protocol": {**service["protocol"], "role": "server"},
                    },
                    "client": {
                        **service,
                        "protocol": {
                            **service["protocol"],
                            "role": "client",
                            "target": "server",
                        },
                    },
                },
            }
        ]
    }


def test_the_output_format_is_the_base_field():
    field = GperfCpuConfig.model_fields["output_format"]
    base_field = ExecutionEnvironmentConfig.model_fields["output_format"]

    assert field.default == base_field.default
    assert field.description == base_field.description


def test_an_entry_without_the_key_loads_the_base_default():
    builder = ExperimentBuilder()

    experiment = builder.build(_experiment({"type": "gperf_cpu"}))

    [entry] = experiment.tests[0].execution_environment
    assert entry.type == "gperf_cpu"
    assert entry.output_format == (
        ExecutionEnvironmentConfig.model_fields["output_format"].default
    )


def test_an_entry_that_sets_the_key_loads_without_a_warning():
    builder = ExperimentBuilder()

    experiment = builder.build(
        _experiment({"type": "gperf_cpu", "output_format": "text"})
    )

    [entry] = experiment.tests[0].execution_environment
    assert entry.output_format == "text"
    assert [w for w in builder.context.warnings if "output_format" in w] == []
