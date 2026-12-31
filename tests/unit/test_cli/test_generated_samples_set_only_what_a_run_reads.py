"""The samples ``panther config generate`` writes set only what a run reads.

Loading a sample, as ``panther config validate`` and ``panther run`` do, logs no
"Unknown field" line. Nothing is logged for an unknown key of ``steps``, nor for
a declared setting that nothing reads. So the steps are compared with the model
here, and three such settings the samples once held are checked by name.

The performance sample waits for the time its comment names, its services may
run longer than that, and its two metric intervals reach what takes the samples.
"""

import logging

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli
from panther.config import ConfigurationManager
from panther.config.core.models.experiment import StepsConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.factory import create_metrics, get_observer_factory
from panther.core.utils.logger_factory import LoggerFactory

TEMPLATES = ["minimal", "basic", "advanced", "performance", "security"]


class _LineCollector(logging.Handler):
    """Keep every message a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    """Load with a HOME of the test's own and a DOCKER_HOST nothing listens on."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")


@pytest.fixture
def config_lines():
    """Return the list of the lines the 'panther.config' logger emits.

    The factory configures the logger first, since its first configuration
    clears the handlers a test attached before it.
    """
    logger = LoggerFactory.get_logger("panther.config")
    level = logger.level
    logger.setLevel(logging.DEBUG)
    collector = _LineCollector()
    logger.addHandler(collector)
    yield collector.lines
    logger.removeHandler(collector)
    logger.setLevel(level)


@pytest.fixture
def generate(tmp_path):
    """Return a function that writes a sample with the command, for its path."""

    def write(template):
        path = tmp_path / f"{template}.yaml"
        command = ["config", "generate", "--template", template, "-o", str(path)]
        result = CliRunner().invoke(cli, command)
        assert result.exit_code == 0, result.output
        return path

    return write


def _load_as_validate_does(path):
    manager = ConfigurationManager(experiment_file=str(path))
    manager.load_and_validate_experiment_config()
    manager.load_global_config(str(path))


def _load_as_a_run_does(path):
    return ConfigurationManager().load_full_config(str(path))


LOADS = [
    pytest.param(_load_as_validate_does, id="validate"),
    pytest.param(_load_as_a_run_does, id="run"),
]


def _unknown(lines):
    return [line for line in lines if line.startswith("Unknown field")]


@pytest.mark.parametrize("load", LOADS)
@pytest.mark.parametrize("template", TEMPLATES)
def test_a_sample_loads_with_no_unknown_field(generate, config_lines, load, template):
    load(generate(template))

    assert _unknown(config_lines) == []


def _levels(node, place="the top level"):
    """Yield the place and the mapping of each level that names its fields.

    ``services`` is no such level, as its keys are the services' own names.
    ``steps`` is left out: nothing is logged for an unknown key there, which is
    why the test of the steps below compares them with the model.
    """
    if isinstance(node, list):
        for item in node:
            yield from _levels(item, place)
    elif isinstance(node, dict):
        if place != "services":
            yield place, node
        for key, value in node.items():
            if key != "steps":
                yield from _levels(value, key)


@pytest.mark.parametrize("load", LOADS)
@pytest.mark.parametrize("template", ["advanced", "performance"])
def test_an_unknown_field_at_any_level_of_a_sample_is_reported(
    generate, config_lines, load, template
):
    """The check above would see one wherever it stands, but in ``steps``."""
    path = generate(template)
    config = yaml.safe_load(path.read_text())
    levels = list(_levels(config))
    assert {
        "the top level",
        "tests",
        "logging",
        "paths",
        "observers",
        "metrics",
        "network_environment",
        "client",
        "implementation",
        "protocol",
    } <= {place for place, _ in levels}
    placed = {}
    for number, (place, mapping) in enumerate(levels):
        placed[f"made_up_{number:02}"] = place
        mapping[f"made_up_{number:02}"] = 1
    path.write_text(yaml.safe_dump(config))

    load(path)

    reported = " ".join(_unknown(config_lines))
    assert [place for key, place in placed.items() if key not in reported] == []


@pytest.mark.parametrize("template", TEMPLATES)
def test_a_samples_steps_are_all_declared(generate, template):
    [test] = yaml.safe_load(generate(template).read_text())["tests"]

    assert set(test.get("steps", {})) <= set(StepsConfig.model_fields)


@pytest.mark.parametrize("template", TEMPLATES)
def test_a_sample_leaves_out_three_settings_a_run_ignores(generate, template):
    """These are declared, but a run reads neither path and replaces the third."""
    config = yaml.safe_load(generate(template).read_text())

    assert not {"log_dir", "plugin_dir"} & set(config.get("paths", {}))
    assert "storage_path" not in config.get("observers", {}).get("storage", {})


def test_the_performance_sample_waits_for_the_time_its_comment_names(generate):
    path = generate("performance")
    _, experiment = _load_as_a_run_does(path)
    [test] = experiment.tests

    lines = [line.strip() for line in path.read_text().splitlines()]
    comment = lines[lines.index("steps:") + 1]
    assert comment.startswith("# Five minutes at most")
    assert test.steps.wait == 5 * 60
    # A service stopped at its own timeout would end the wait before that
    assert min(service.timeout for service in test.services.values()) > test.steps.wait


def test_the_performance_sample_profiles_the_client(generate):
    _, experiment = _load_as_a_run_does(generate("performance"))
    [test] = experiment.tests

    [profiler] = test.execution_environment
    assert (profiler.type, profiler.services) == ("gperf_cpu", ["client"])


def test_the_performance_samples_intervals_reach_what_samples(generate, tmp_path):
    """The observer takes its samples, and the machine's, at the sample's pace."""
    global_config, _ = _load_as_a_run_does(generate("performance"))
    collector = global_config.metrics.start_collector(
        "performance", tmp_path / "metrics", resource_monitoring=False
    )
    assert collector is not None

    try:
        observer = create_metrics(
            global_config=global_config,
            output_dir=str(tmp_path),
            metrics_collector=collector,
            enable_real_time_monitoring=False,
        )
        observer.close()
    finally:
        # The process's one observer factory keeps the last configuration given
        get_observer_factory(GlobalConfig())

    assert observer.metric_collection_interval == 1
    assert observer.resource_monitor.interval == 1
