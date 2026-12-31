"""PANTHER_* environment variables override the global configuration.

Each variable lands at its path when ``GlobalConfigBuilder`` builds the global
config, as ``load_full_config`` does for ``panther run``. The colours and
metrics switches are also followed to a reader that acts on them.
"""

import logging

import pytest
from colorlog import ColoredFormatter

from panther.config.core.components.builders import GlobalConfigBuilder
from panther.config.core.models import experiment as experiment_models
from panther.config.core.models.global_config import LoggingLevel
from panther.core import experiment_observer
from panther.core.test_cases.base import test_case_base

ENV_VARS = (
    "PANTHER_LOG_LEVEL",
    "PANTHER_OUTPUT_DIR",
    "PANTHER_PLUGIN_DIR",
    "PANTHER_BUILD_IMAGES",
    "PANTHER_FAST_FAIL",
    "PANTHER_LOG_COLORS",
    "PANTHER_METRICS_ENABLED",
)


@pytest.fixture(autouse=True)
def no_panther_env(monkeypatch):
    """Start every test with none of the PANTHER_* variables set."""
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def build_global_config():
    """Build the global config from an empty YAML section, as a run does."""
    return GlobalConfigBuilder().build({}, resolve_env=True)


OVERRIDES = [
    ("PANTHER_LOG_LEVEL", "debug", lambda g: g.logging.level, LoggingLevel.DEBUG),
    ("PANTHER_OUTPUT_DIR", "/env/out", lambda g: g.paths.output_dir, "/env/out"),
    ("PANTHER_PLUGIN_DIR", "/env/plug", lambda g: g.paths.plugin_dir, "/env/plug"),
    (
        "PANTHER_BUILD_IMAGES",
        "false",
        lambda g: g.docker.force_build_docker_image,
        False,
    ),
    ("PANTHER_FAST_FAIL", "false", lambda g: g.fast_fail.enabled, False),
    ("PANTHER_LOG_COLORS", "false", lambda g: g.logging.enable_colors, False),
    ("PANTHER_METRICS_ENABLED", "0", lambda g: g.observers.metrics.enabled, False),
]


@pytest.mark.parametrize(
    "env_var, value, read, expected",
    OVERRIDES,
    ids=[case[0] for case in OVERRIDES],
)
def test_each_variable_lands_at_its_path(monkeypatch, env_var, value, read, expected):
    """A set variable overrides the model default at its config path."""
    assert read(build_global_config()) != expected
    monkeypatch.setenv(env_var, value)
    assert read(build_global_config()) == expected


class MetricsProbe(experiment_observer.ExperimentObserverMixin):
    """The experiment observer setup, with observer creation recorded."""

    def __init__(self, global_config, logs_dir):
        """Hold what setup_observer reads, at INFO level."""
        self.global_config = global_config
        self.log_level = logging.INFO
        self.logger = logging.getLogger("test_env_overrides.metrics")
        self.logs_dir = logs_dir
        self.experiment_name = "env_overrides"
        self.metric_registrations = 0

    def register_state_event_observer(self):
        """Register nothing."""

    def create_logger_observer(self):
        """Create nothing."""

    def register_command_audit_observer(self):
        """Register nothing."""

    def register_storage_observer(self):
        """Register nothing."""

    def register_metric(self):
        """Count the metrics observer registration instead of creating it."""
        self.metric_registrations += 1


@pytest.mark.parametrize("env_value, registrations", [(None, 1), ("0", 0)])
def test_metrics_enabled_gates_the_metrics_observer(
    monkeypatch, tmp_path, env_value, registrations
):
    """PANTHER_METRICS_ENABLED=0 stops setup_observer registering metrics."""
    monkeypatch.setattr(
        experiment_observer, "create_experiment_observer", lambda **kwargs: None
    )
    if env_value is not None:
        monkeypatch.setenv("PANTHER_METRICS_ENABLED", env_value)
    probe = MetricsProbe(build_global_config(), tmp_path)

    probe.setup_observer()

    assert probe.metric_registrations == registrations
    # Every other observer is stubbed, so nothing was built in the logs folder
    assert list(tmp_path.iterdir()) == []


class ColoursProbe(test_case_base.TestCaseBase):
    """A test case that does nothing, to read the logging setup."""

    def run(self):
        """Run nothing."""

    def deploy_services(self):
        """Deploy nothing."""

    def execute_steps(self):
        """Execute nothing."""

    def validate_assertions(self):
        """Validate nothing."""


@pytest.mark.parametrize(
    "env_value, coloured", [(None, True), ("false", False)], ids=["unset", "false"]
)
def test_log_colors_sets_the_test_case_formatter(
    monkeypatch, tmp_path, env_value, coloured
):
    """PANTHER_LOG_COLORS=false gives a test case's console a plain formatter.

    Its log file's is plain either way.
    """
    if env_value is not None:
        monkeypatch.setenv("PANTHER_LOG_COLORS", env_value)
    test_config = experiment_models.TestConfig(
        name=f"env_colours_{coloured}",
        network_environment={"type": "docker_compose"},
        services={
            "server": {
                "name": "server",
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "role": "server"},
            }
        },
    )
    case = ColoursProbe(test_config, build_global_config(), None, tmp_path)
    try:
        handlers = list(case.logger.handlers)
        assert handlers
        for handler in handlers:
            on_console = not isinstance(handler, logging.FileHandler)
            assert isinstance(handler.formatter, ColoredFormatter) is (
                coloured and on_console
            )
    finally:
        for handler in list(case.logger.handlers):
            case.logger.removeHandler(handler)
            handler.close()
