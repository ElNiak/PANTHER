"""The ``test_config.yaml`` of a run's test is an experiment file with that test.

A run saves each test's configuration in the test's folder. The file has the
form of any experiment file: the global sections, the experiment's metadata and
``tests`` with the one test. So ``panther config validate`` and ``panther run``
take it, and it gives the test that ran. The file of one replay of a repeated
test runs that replay once.

The files here are saved by a real manager's dry run, and read by the loader and
the commands that a user's file goes through.
"""

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.core.main import cli
from panther.config import ConfigurationManager


def _service(name, role, **protocol):
    return {
        "implementation": {"name": name, "type": "iut"},
        "protocol": {"name": "quic", "version": "rfc9000", "role": role, **protocol},
    }


def _test(name, **settings):
    """Return a test whose services are not in the order of their names."""
    return {
        "name": name,
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": _service("picoquic", "server"),
            "client": _service("lsquic", "client", target="server"),
        },
        **settings,
    }


def _load(path):
    return ConfigurationManager().load_full_config(str(path))


def _load_as_the_web_app_does(path):
    """Load the experiment whole, then the global settings, on one manager.

    The experiment then keeps the file's global sections as they were typed,
    beside its own.
    """
    loader = ConfigurationManager()
    experiment = loader.load_experiment_config(str(path))
    return loader.load_global_config(str(path)), experiment


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch, tmp_path):
    """Run with a fresh HOME and a DOCKER_HOST nothing listens on."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")


@pytest.fixture
def manager(real_experiment_manager, no_handler_left):
    """Return the fixture's dry-run manager, cleaned up after the test."""
    yield real_experiment_manager
    real_experiment_manager.cleanup()


@pytest.fixture
def ran(manager, tmp_path):
    """Return a function that runs tests dry, from a file as a user gives it.

    It gives what the file loads as, and the path of each test case's own file.
    """

    def _ran(*tests, load=_load, **sections):
        path = tmp_path / "given.yaml"
        given = {
            "paths": {"output_dir": str(tmp_path / "outputs")},
            **sections,
            "tests": list(tests),
        }
        path.write_text(yaml.safe_dump(given, sort_keys=False), encoding="utf-8")
        global_config, experiment = load(path)
        manager.global_config = global_config
        manager.initialize_experiments(experiment)
        assert manager.run_tests() is True
        return (global_config, experiment), [
            case.test_experiment_dir / "test_config.yaml" for case in manager.test_cases
        ]

    return _ran


def test_each_tests_file_loads_as_the_test_that_ran_and_no_other(ran):
    (global_config, experiment), files = ran(
        _test("First", steps={"wait": 7}),
        _test("Second", execution_environment=[{"type": "strace"}]),
        logging={"level": "WARNING"},
        docker={"build_timeout": 77},
    )

    assert len(files) == 2
    for test, file in zip(experiment.tests, files):
        again_global, again = _load(file)
        assert again.tests == [test]
        assert again_global == global_config


def test_the_services_keep_their_order(ran):
    """The order of a test's services is the order they are set up in."""
    _, [file] = ran(_test("Pair"))

    assert list(_load(file)[1].tests[0].services) == ["server", "client"]


def test_the_file_of_a_runs_only_test_says_what_the_runs_own_file_says(ran, manager):
    """It has the same sections, the experiment's metadata among them."""
    _, [file] = ran(_test("Once"), metadata={"name": "mine", "tags": ["a"]})

    whole = manager.experiment_dir / "experiment_config.yaml"
    sections = [
        list(yaml.safe_load(path.read_text(encoding="utf-8"))) for path in (file, whole)
    ]
    assert sections[0] == sections[1]
    assert _load(file) == _load(whole)
    assert _load(file)[1].metadata.name == "mine"


def test_the_file_of_a_web_run_holds_the_global_settings_that_ran(ran, monkeypatch):
    """Those win over the sections as typed: defaults and the environment's values."""
    monkeypatch.setenv("PANTHER_LOG_LEVEL", "DEBUG")
    (global_config, experiment), [file] = ran(
        _test("Once"),
        load=_load_as_the_web_app_does,
        logging={"level": "INFO"},
        docker={"remove_images_after": False},
    )
    assert experiment.model_extra["docker"] == {"remove_images_after": False}
    assert global_config.logging.level == "DEBUG"
    monkeypatch.delenv("PANTHER_LOG_LEVEL")

    saved = yaml.safe_load(file.read_text(encoding="utf-8"))
    assert saved["docker"] == global_config.docker.model_dump(mode="json")
    again_global, again = _load(file)
    assert again_global == global_config
    assert again.tests == experiment.tests


@pytest.mark.parametrize("load", [_load, _load_as_the_web_app_does])
def test_an_undeclared_top_level_key_stays(ran, load):
    (_, experiment), [file] = ran(_test("Once"), load=load, mine={"a": [1, "b"]})

    assert experiment.model_extra["mine"] == {"a": [1, "b"]}
    assert _load(file)[1].model_extra == {"mine": {"a": [1, "b"]}}


def test_the_file_names_the_run_that_saved_it(ran, manager):
    _, [file] = ran(_test("Once"))

    first, second = file.read_text(encoding="utf-8").splitlines()[:2]
    assert first.startswith("# ") and "panther run --config" in first
    assert second.startswith(f"# Saved by the run {manager.experiment_name} at ")


def test_a_replays_file_runs_that_replay_once(ran):
    (_, experiment), files = ran(_test("Often", iterations=3))

    assert experiment.tests[0].iterations == 3
    for number, file in enumerate(files, start=1):
        [test] = _load(file)[1].tests
        assert test.name == f"Often replay {number} of 3"
        assert test.replays() == [test]
        assert test.services == experiment.tests[0].services
    assert len(files) == 3


@pytest.mark.parametrize(
    ("command", "says"),
    [
        (["config", "validate", "--config"], ""),
        (["run", "--dry-run", "--config"], "Test 1: Often replay 2 of 2"),
    ],
    ids=["validate", "dry-run"],
)
def test_the_commands_take_the_file(ran, tmp_path, monkeypatch, command, says):
    _, files = ran(_test("Often", iterations=2))
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, [*command, str(files[1])], obj={})

    assert result.exit_code == 0, result.output
    assert says in result.output
    assert "Unknown field" not in result.output
