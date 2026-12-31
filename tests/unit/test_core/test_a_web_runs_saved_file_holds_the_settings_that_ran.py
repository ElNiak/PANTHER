"""The ``experiment_config.yaml`` of a web run holds the global settings that ran.

The web app loads a file's experiment whole, so the experiment keeps the global
sections as the user typed them. The run uses the global settings that were
built from them: the defaults filled in, and the values of ``PANTHER_*``
variables in place of the typed ones. The saved file holds each section once, as
it ran, so whoever reads the file or runs it again gets the settings of the run.

A run from the command line has no typed section left in its experiment, and its
file is the two dumps one after the other.
"""

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.config.core.models import GlobalConfig
from panther.core.reporting.status_collector import StatusCollector

#: Every environment variable that overrides a global setting
OVERRIDES = (
    "PANTHER_LOG_LEVEL",
    "PANTHER_OUTPUT_DIR",
    "PANTHER_PLUGIN_DIR",
    "PANTHER_BUILD_IMAGES",
    "PANTHER_FAST_FAIL",
    "PANTHER_LOG_COLORS",
    "PANTHER_METRICS_ENABLED",
)
TEST = {
    "name": "Pair",
    "network_environment": {"type": "docker_compose"},
    "services": {
        "server": {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
        },
        "client": {
            "implementation": {"name": "picoquic", "type": "iut"},
            "protocol": {
                "name": "quic",
                "version": "rfc9000",
                "role": "client",
                "target": "server",
            },
        },
    },
}


def _load(path):
    """Load a file as ``panther run`` does."""
    return ConfigurationManager().load_full_config(str(path))


def _load_as_the_web_app_does(path):
    """Load the experiment whole, then the global settings, on one manager."""
    loader = ConfigurationManager()
    experiment = loader.load_experiment_config(str(path))
    return loader.load_global_config(str(path)), experiment


@pytest.fixture(autouse=True)
def own_environment(monkeypatch, tmp_path):
    """Run with a fresh HOME, no Docker and no variable that overrides a setting."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    for name in OVERRIDES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def manager(real_experiment_manager, no_handler_left):
    """Return the fixture's dry-run manager, cleaned up after the test."""
    yield real_experiment_manager
    real_experiment_manager.cleanup()


@pytest.fixture
def save(manager, tmp_path):
    """Return a function that loads a file and lets the manager set its run up.

    It gives what the file loads as and the path of the run's saved file.
    """

    def _save(load, **sections):
        given = tmp_path / "given.yaml"
        text = yaml.safe_dump({**sections, "tests": [TEST]}, sort_keys=False)
        given.write_text(text, encoding="utf-8")
        manager.global_config, experiment = load(given)
        manager.initialize_experiments(experiment)
        return (
            (manager.global_config, experiment),
            manager.experiment_dir / "experiment_config.yaml",
        )

    return _save


def _top_level_keys(path):
    """Return each top-level key of a file as often as it stands there."""
    return _keys_of(path.read_text(encoding="utf-8"))


def _keys_of(text):
    document = yaml.compose(text)
    return [key.value for key, _ in document.value]


def test_a_second_run_gets_the_settings_that_ran(save, monkeypatch):
    """A value that an environment variable set is not lost with the variable."""
    with monkeypatch.context() as environment:
        environment.setenv("PANTHER_LOG_LEVEL", "DEBUG")
        (global_config, experiment), saved = save(
            _load_as_the_web_app_does, logging={"level": "INFO"}
        )
    assert experiment.model_extra["logging"] == {"level": "INFO"}
    assert global_config.logging.level == "DEBUG"

    again_global, again = _load(saved)
    assert again_global == global_config
    assert again.tests == experiment.tests
    assert again.model_extra == {}


def test_each_section_stands_once_and_holds_the_defaults(save):
    """All eight are typed here: none is left as it was typed.

    They stand under the first heading, the experiment's own keys under the
    second.
    """
    typed = {
        "version": "1.1",
        "logging": {"level": "INFO"},
        "paths": {"output_dir": "elsewhere"},
        "docker": {"build_timeout": 77},
        "progress": {"enabled": True},
        "fast_fail": {"max_errors_before_fail": 3},
        "metrics": {"enabled": False},
        "observers": {"metrics": {"enabled": False}},
    }
    assert set(typed) == set(GlobalConfig.model_fields)
    (global_config, _), saved = save(_load_as_the_web_app_does, **typed)

    keys = _top_level_keys(saved)
    assert sorted(keys) == sorted({*typed, "metadata", "tests"})
    text = saved.read_text(encoding="utf-8")
    first, second = text.split("\n# Experiment Configuration\n")
    assert first.startswith("# Global Configuration\n")
    assert set(_keys_of(first)) == set(typed)
    assert set(_keys_of(second)) == {"metadata", "tests"}
    data = yaml.safe_load(text)
    assert {name: data[name] for name in typed} == global_config.model_dump(mode="json")
    assert data["docker"]["build_timeout"] == 77


@pytest.mark.parametrize("load", [_load, _load_as_the_web_app_does])
def test_what_no_model_declares_stays(save, load):
    """A key PANTHER does not know stays, at the top level and in a section."""
    _, saved = save(
        load,
        mine={"a": [1, "b"]},
        docker={"remove_images_after": False, "my_key": "x"},
        observers={"mine": {"enabled": True}},
    )

    data = yaml.safe_load(saved.read_text(encoding="utf-8"))
    assert _top_level_keys(saved).count("mine") == 1
    assert data["mine"] == {"a": [1, "b"]}
    assert data["docker"]["my_key"] == "x"
    assert data["docker"]["remove_images_after"] is False
    assert data["observers"]["mine"] == {"enabled": True}


@pytest.mark.parametrize(
    ("variable", "typed", "enabled"),
    [
        (None, {"max_errors_before_fail": 3}, True),
        ("false", {"enabled": True}, False),
    ],
    ids=["default", "variable"],
)
def test_the_report_names_the_fast_fail_setting_that_ran(
    save, monkeypatch, variable, typed, enabled
):
    if variable:
        monkeypatch.setenv("PANTHER_FAST_FAIL", variable)
    (global_config, _), saved = save(_load_as_the_web_app_does, fast_fail=typed)
    assert global_config.fast_fail.enabled is enabled

    summary = StatusCollector(saved.parent).collect_experiment_summary()

    assert summary.fast_fail.enabled is enabled


def test_a_global_configuration_read_from_the_whole_file_adds_no_key(save, manager):
    """``GlobalConfig.load`` keeps the file's ``tests``; the run's own ones stay.

    So a replay's own file holds that replay, not the test as it was typed. An
    undeclared key that only the global configuration has stays too.
    """

    def load(path):
        experiment = _load(path)[1]
        experiment.tests[0].iterations = 2
        global_config = GlobalConfig.load(path)
        global_config.only_here = {"a": 1}
        return global_config, experiment

    (global_config, experiment), saved = save(load, logging={"level": "WARNING"})
    assert global_config.model_extra["tests"] == [TEST]
    assert manager.run_tests() is True

    keys = _top_level_keys(saved)
    assert (keys.count("tests"), keys.count("only_here")) == (1, 1)
    assert yaml.safe_load(saved.read_text(encoding="utf-8"))["only_here"] == {"a": 1}
    again_global, again = _load(saved)
    assert again_global.logging.level == "WARNING"
    assert again.tests == experiment.tests
    names = [
        [test.name for test in _load(path)[1].tests]
        for path in sorted(saved.parent.glob("*/test_config.yaml"))
    ]
    assert names == [["Pair replay 1 of 2"], ["Pair replay 2 of 2"]]
