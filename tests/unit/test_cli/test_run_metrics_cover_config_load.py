"""``panther run``'s metrics collector records the configuration load.

Whether the collector comes from --enable-metrics or from the configuration's
metrics section, it holds one config_load_duration timing and a
config_loads_total of 1, both in the config_loading phase. A refused load
starts no collector, and the run says metrics are on whichever of the two
turned them on. The dry run reads the section as a run does: a quoted "true"
turns metrics on, a missing section does not, and a section a run refuses, or a
YAML list that names metrics, fails the dry run in the run's own words. Where
metrics are on, the dry run prints one metrics line between its output directory
and ready lines; where they are off, it prints there only what it prints with
metrics on, that line and any log record aside. A manager whose construction
raises leaves no collector thread running, and the run's error line names that
error. --metrics-disable-resource-monitoring switches the metrics observer's
system samples off for the run, so no ResourceMonitor runs, while the memory and
CPU of PANTHER's own process go on being recorded. The experiment manager is
mocked, so nothing is built or started.
"""

import importlib
import re
from unittest import mock

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.commands.run import run
from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.metrics import MetricsCollector, MetricType, Phase
from panther.core.observer.factory import create_metrics, get_observer_factory
from panther.plugins.plugin_manager import PluginManager

# ``panther run`` imports ExperimentManager from experiment_manager during the run,
# so a test that replaces the class patches that module.
EXPERIMENT_MANAGER_MODULE = importlib.import_module("panther.core.experiment_manager")
RUN_MODULE = importlib.import_module("panther.cli.commands.run")

# The start of the dry run's line for metrics that are on
METRICS_ON = "✓ Metrics: on"

# The start of a log record that reaches the output: its time, then a bracket,
# which a colour code may separate from the level
LOG_RECORD = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[")

QUIC_TEST = {
    "name": "handshake",
    "network_environment": {"type": "docker_compose"},
    "services": {
        "server": {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "role": "server"},
        },
        "client": {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "role": "client", "target": "server"},
        },
    },
}


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture(autouse=True)
def fresh_singletons():
    """Leave no process-wide PluginManager or DockerBuilder behind this file."""
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()
    yield
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()


def invoke_run(tmp_path, sections, *flags, resource_monitoring=False):
    """Run ``panther run`` on a one-test configuration, the manager mocked.

    Args:
        tmp_path: Directory for the configuration, outputs and metrics state.
        sections: Top-level sections added to the configuration.
        *flags: Further command-line arguments.
        resource_monitoring: Leave --metrics-disable-resource-monitoring out;
            by default the run is given it.

    Returns:
        The click result and the mocked ExperimentManager class.
    """
    raw = {"paths": {"output_dir": str(tmp_path / "outputs")}, "tests": [QUIC_TEST]}
    raw.update(sections)
    config_file = tmp_path / "experiment.yaml"
    config_file.write_text(yaml.safe_dump(raw))
    if not resource_monitoring:
        flags = ("--metrics-disable-resource-monitoring", *flags)
    with mock.patch.object(EXPERIMENT_MANAGER_MODULE, "ExperimentManager") as manager:
        experiment_manager = manager.return_value.__enter__.return_value
        experiment_manager.run_tests.return_value = True
        experiment_manager.passed_test_count = 1
        experiment_manager.failed_test_count = 0
        result = CliRunner().invoke(
            run,
            [
                "--config",
                str(config_file),
                "--output-dir",
                str(tmp_path / "out"),
                "--metrics-output-dir",
                str(tmp_path / "metrics_state"),
                *flags,
            ],
            obj={},
        )
    return result, manager


def run_collector(tmp_path, sections, *flags):
    """Run ``panther run`` and return the collector it gave the manager.

    Args:
        tmp_path: Directory for the configuration, outputs and metrics state.
        sections: Top-level sections added to the configuration.
        *flags: Further command-line arguments.

    Returns:
        The MetricsCollector the mocked experiment manager received.
    """
    result, manager = invoke_run(tmp_path, sections, *flags)
    assert result.exit_code == 0, result.output
    collector = manager.call_args.kwargs["metrics_collector"]
    collector.finalize()
    return collector


def load_timings(collector):
    return [
        metric.name
        for metric in collector.get_metrics(
            metric_type=MetricType.TIMING, phase=Phase.CONFIG_LOADING
        )
    ]


def test_enable_metrics_records_the_config_load(tmp_path):
    collector = run_collector(tmp_path, {}, "--enable-metrics")

    assert collector.get_counter("config_loads_total") == 1
    assert load_timings(collector) == ["config_load_duration"]


def test_the_metrics_section_records_the_config_load(tmp_path):
    collector = run_collector(tmp_path, {"metrics": {"enabled": True}})

    assert collector.get_counter("config_loads_total") == 1
    assert load_timings(collector) == ["config_load_duration"]


def test_the_option_keeps_the_resource_monitor_off(tmp_path):
    """The observer a run builds takes no sample of the machine; it does time.

    The observer is built from what the manager received, as an experiment
    builds it. The configuration asks for the system metrics, and the option
    given on the command line wins.
    """
    result, manager = invoke_run(
        tmp_path,
        {"observers": {"metrics": {"collect_system_metrics": True}}},
        "--enable-metrics",
    )
    assert result.exit_code == 0, result.output
    given = manager.call_args.kwargs
    collector = given["metrics_collector"]
    # Without a name: the process's one factory would keep a named observer
    observer = create_metrics(
        global_config=given["global_config"],
        output_dir=str(tmp_path / "observer"),
        metrics_collector=collector,
    )
    try:
        assert observer.monitoring_active is True
        assert observer.resource_monitor is None
        assert collector.get_metrics(component="resource_monitor") == []
        assert [c.get_name() for c in observer.collectors] == ["test"]
        assert collector.collection_thread.is_alive()
        assert load_timings(collector) == ["config_load_duration"]
    finally:
        observer.close()
        collector.finalize()
        # The factory is the process's one: give it back a default configuration
        get_observer_factory(GlobalConfig())


def test_without_the_option_the_system_metrics_setting_stays(tmp_path):
    result, manager = invoke_run(
        tmp_path, {}, "--enable-metrics", resource_monitoring=True
    )

    assert result.exit_code == 0, result.output
    given = manager.call_args.kwargs
    given["metrics_collector"].finalize()
    assert given["global_config"].observers.metrics.collect_system_metrics is True


def test_the_option_leaves_a_null_metrics_observer_section_null(tmp_path):
    """A null section has no metrics observer; a section would bring one.

    The metrics section turns the collector on here: --enable-metrics also
    turns the observer on, and so replaces a null section.
    """
    result, manager = invoke_run(
        tmp_path, {"observers": {"metrics": None}, "metrics": {"enabled": True}}
    )

    assert result.exit_code == 0, result.output
    given = manager.call_args.kwargs
    given["metrics_collector"].finalize()
    assert given["global_config"].observers.metrics is None


def test_a_refused_load_starts_no_collector(tmp_path, monkeypatch):
    built = []
    build = MetricsCollector.__init__

    def recording_init(self, *args, **kwargs):
        built.append(self)
        build(self, *args, **kwargs)

    monkeypatch.setattr(MetricsCollector, "__init__", recording_init)

    result, manager = invoke_run(
        tmp_path, {"logging": {"level": "BOGUS"}}, "--enable-metrics"
    )

    assert result.exit_code != 0
    manager.assert_not_called()
    assert built == []
    assert not (tmp_path / "metrics_state").exists()


def test_a_manager_that_fails_to_start_stops_the_metrics_collector(
    tmp_path, monkeypatch
):
    """The collector's thread is stopped, and the run names the manager's error."""
    built = []
    build = MetricsCollector.__init__

    def recording_init(self, *args, **kwargs):
        built.append(self)
        build(self, *args, **kwargs)

    monkeypatch.setattr(MetricsCollector, "__init__", recording_init)
    raw = {"paths": {"output_dir": str(tmp_path / "outputs")}, "tests": [QUIC_TEST]}
    config_file = tmp_path / "experiment.yaml"
    config_file.write_text(yaml.safe_dump(raw))
    error = RuntimeError("Docker is not running")

    try:
        with (
            mock.patch.object(
                EXPERIMENT_MANAGER_MODULE, "ExperimentManager", side_effect=error
            ),
            mock.patch.object(RUN_MODULE, "error_message") as errors,
        ):
            result = CliRunner().invoke(
                run,
                [
                    "--config",
                    str(config_file),
                    "--output-dir",
                    str(tmp_path / "out"),
                    "--metrics-output-dir",
                    str(tmp_path / "metrics_state"),
                    "--enable-metrics",
                ],
                obj={},
            )

        assert result.exit_code == 1, result.output
        assert [call.args[0] for call in errors.call_args_list] == [
            f"Experiment execution failed: {error}"
        ]
        assert len(built) == 1
        thread = built[0].collection_thread
        assert thread is not None
        assert not thread.is_alive()
    finally:
        for collector in built:
            collector.stop_collection_thread()


def test_a_verbose_run_says_the_metrics_section_turned_metrics_on(tmp_path):
    result, _ = invoke_run(tmp_path, {"metrics": {"enabled": True}}, "--verbose")

    assert result.exit_code == 0, result.output
    assert any(
        "Metrics:" in line and "ENABLED" in line for line in result.output.splitlines()
    ), result.output


def _lines_before_ready(output):
    """Return the dry run's lines between its output directory and ready lines.

    Each line is stripped. The ready line must follow the output directory
    line, so a dry run that stops between them fails here, showing its output.
    """
    lines = [line.strip() for line in output.splitlines()]
    starts = [
        i for i, line in enumerate(lines) if line.startswith("✓ Output directory:")
    ]
    assert starts, output
    ready = "✓ Experiment ready to execute"
    assert ready in lines[starts[0] :], output
    return lines[starts[0] + 1 : lines.index(ready, starts[0])]


def _the_one_metrics_on_line(output):
    """Assert the dry run prints exactly one line, starting METRICS_ON, in its block.

    Returns:
        The block's lines.
    """
    block = _lines_before_ready(output)
    on_lines = [line for line in block if line.startswith(METRICS_ON)]
    assert len(on_lines) == 1, output
    return block


def _checks(lines):
    """Return the dry run's own lines: all but the log records.

    A log record reaches the output when an earlier test has routed PANTHER's
    logs there. It is known by its timestamp and the bracket after it.
    """
    return [line for line in lines if not LOG_RECORD.match(line)]


def _expected_off_block(tmp_path):
    """Return the lines a dry run prints in its block with metrics on, but its line.

    A dry run with metrics off must print exactly these there, so the off
    cases do not depend on the metrics line's wording. How often that line is
    printed is the on cases' to check. The reference runs in a folder of its
    own, after the case's own run, and its failures say so.
    """
    folder = tmp_path / "reference"
    folder.mkdir()
    result, _ = invoke_run(folder, {}, "--dry-run", "--enable-metrics")
    assert (
        result.exit_code == 0
    ), f"reference dry run with --enable-metrics: {result.output}"
    block = _lines_before_ready(
        f"reference dry run with --enable-metrics:\n{result.output}"
    )
    return [line for line in _checks(block) if not line.startswith(METRICS_ON)]


def test_a_dry_run_says_the_metrics_section_turns_metrics_on(tmp_path):
    result, _ = invoke_run(tmp_path, {"metrics": {"enabled": True}}, "--dry-run")

    assert result.exit_code == 0, result.output
    _the_one_metrics_on_line(result.output)


@pytest.mark.parametrize("enabled", ["true", "yes", 1])
def test_a_dry_run_reads_the_metrics_section_as_a_run_does(tmp_path, enabled):
    result, _ = invoke_run(tmp_path, {"metrics": {"enabled": enabled}}, "--dry-run")

    assert result.exit_code == 0, result.output
    _the_one_metrics_on_line(result.output)


@pytest.mark.parametrize(
    "section",
    [
        {"enabled": True, "export_format": "prometheus"},
        {"enabled": True, "export_format": "bogus"},
        {"enabled": "maybe"},
        None,
    ],
    ids=[
        "refused-export-format",
        "refused-unknown-export-format",
        "refused-enabled",
        "null",
    ],
)
def test_a_dry_run_refuses_a_metrics_section_a_run_refuses(tmp_path, section):
    refusals = []
    for flags in ((), ("--dry-run",)):
        with mock.patch.object(RUN_MODULE, "error_message") as errors:
            result, _ = invoke_run(tmp_path, {"metrics": section}, *flags)
        assert result.exit_code == 1, result.output
        refusals.append([call.args[0] for call in errors.call_args_list])

    ran, dry = refusals
    assert dry == ran
    assert len(dry) == 1
    assert "Failed to build global configuration" in dry[0]
    assert "\nmetrics" in dry[0]


def test_a_dry_run_without_a_metrics_section_or_flag_says_nothing_of_metrics(tmp_path):
    result, _ = invoke_run(tmp_path, {}, "--dry-run")

    assert result.exit_code == 0, result.output
    checks = _checks(_lines_before_ready(result.output))
    assert checks == _expected_off_block(tmp_path), result.output


def test_a_dry_run_refuses_a_yaml_list_naming_metrics(tmp_path):
    # A list document holds no metrics section, even when one of its items is
    # the word.
    config_file = tmp_path / "experiment.yaml"
    config_file.write_text("- metrics\n")

    with mock.patch.object(RUN_MODULE, "error_message") as errors:
        result = CliRunner().invoke(
            run,
            [
                "--config",
                str(config_file),
                "--output-dir",
                str(tmp_path / "out"),
                "--dry-run",
            ],
            obj={},
        )

    assert result.exit_code == 1, result.output
    assert [call.args[0] for call in errors.call_args_list] == [
        "Experiment execution failed: Configuration file's top level must be a "
        f"mapping of sections, not list: {config_file}"
    ]
    assert METRICS_ON not in result.output


def test_a_dry_run_lets_disable_metrics_win_over_the_section(tmp_path):
    result, _ = invoke_run(
        tmp_path, {"metrics": {"enabled": True}}, "--dry-run", "--disable-metrics"
    )

    assert result.exit_code == 0, result.output
    checks = _checks(_lines_before_ready(result.output))
    assert checks == _expected_off_block(tmp_path), result.output


@pytest.mark.parametrize(
    "sections",
    [{}, {"metrics": {"enabled": False}}],
    ids=["no-section", "section-off"],
)
def test_a_dry_run_lets_enable_metrics_win_over_the_section(tmp_path, sections):
    result, _ = invoke_run(tmp_path, sections, "--dry-run", "--enable-metrics")

    assert result.exit_code == 0, result.output
    _the_one_metrics_on_line(result.output)
