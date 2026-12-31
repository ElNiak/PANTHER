"""A run is set up whatever values its configuration file holds.

A load reads the file as plain YAML and keeps the user's own keys as they are, so
a configuration can hold a date, a set, a null key, or a text with a ``${`` that
OmegaConf cannot read. The run saves its configuration as
``experiment_config.yaml`` before its first test. No such value ends it there, and
the saved file loads again: a date as text, a text as it was typed.
"""

import asyncio
import functools
from datetime import date
from unittest import mock

import pytest
import yaml
from omegaconf import OmegaConf

from panther.config import ConfigurationManager
from panther.config.core.models import GlobalConfig
from panther.core import experiment_manager as manager_module
from panther.core.exceptions.experiment_exceptions import ExperimentInitializationError
from panther.webapp.services.experiment_service import ExperimentService

IMPLEMENTATION = {"name": "picoquic", "type": "iut"}
PROTOCOL = {"name": "quic", "version": "rfc9000"}
#: More of them, one inside the other, than OmegaConf's reader goes down
NESTED = "${a:" * 400


def _file_text(description="A pair", **top_level):
    """Return an experiment file with one test and the given top-level keys."""
    test = {
        "name": "Pair",
        "description": description,
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": {
                "implementation": IMPLEMENTATION,
                "protocol": {**PROTOCOL, "role": "server"},
            },
            "client": {
                "implementation": IMPLEMENTATION,
                "protocol": {**PROTOCOL, "role": "client", "target": "server"},
            },
        },
    }
    return yaml.safe_dump({**top_level, "tests": [test]}, sort_keys=False)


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
    """Run with a fresh HOME and no Docker."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")


@pytest.fixture
def manager(real_experiment_manager, no_handler_left):
    """Return the fixture's dry-run manager, cleaned up after the test."""
    yield real_experiment_manager
    real_experiment_manager.cleanup()


@pytest.fixture
def save(manager, tmp_path):
    """Return a function that sets a run up from a file's text.

    It gives the path of the run's saved file.
    """

    def _save(text, load=_load):
        given = tmp_path / "given.yaml"
        given.write_text(text, encoding="utf-8")
        manager.global_config, experiment = load(given)
        manager.initialize_experiments(experiment)
        return manager.experiment_dir / "experiment_config.yaml"

    return _save


#: What the file holds, where, and what a load of the saved file gives there
ROWS = {
    "own-key-date": ({"mine": date(2026, 1, 2)}, ("mine",), "2026-01-02"),
    "own-key-text": ({"mine": "costs ${"}, ("mine",), "costs ${"),
    "docker-date": (
        {"docker": {"mine": date(2026, 1, 2)}},
        ("docker", "mine"),
        "2026-01-02",
    ),
    "description-text": (
        {"description": "costs ${ x"},
        ("tests", 0, "description"),
        "costs ${ x",
    ),
}


def _at(data, place):
    """Return what stands at a place of a loaded file."""
    for step in place:
        data = data[step]
    return data


@pytest.mark.parametrize("load", [_load, _load_as_the_web_app_does])
@pytest.mark.parametrize(("held", "place", "saved_as"), ROWS.values(), ids=ROWS)
def test_the_run_is_set_up_and_its_file_loads(
    save, manager, held, place, saved_as, load
):
    saved = save(_file_text(**held), load)

    assert [case.test_config.name for case in manager.test_cases] == ["Pair"]
    assert _at(yaml.safe_load(saved.read_text(encoding="utf-8")), place) == saved_as
    again_global, again = _load(saved)
    dump = {**again_global.model_dump(), **again.model_dump()}
    assert _at(dump, place) == saved_as
    assert again.tests == manager.experiment_config.tests


@pytest.mark.parametrize("held", [row[0] for row in ROWS.values()], ids=ROWS)
def test_a_web_run_completes(held, tmp_path, no_handler_left):
    """The web app's own service, with a manager that starts no container."""
    given = tmp_path / "given.yaml"
    paths = {"output_dir": str(tmp_path / "runs")}
    given.write_text(_file_text(paths=paths, **held), encoding="utf-8")
    service, states = ExperimentService(), []
    dry_run = functools.partial(manager_module.ExperimentManager, dry_run=True)

    with (
        mock.patch.object(service, "_save_observer_state"),
        mock.patch.object(service, "_emit_status", states.append),
        mock.patch.object(manager_module, "ExperimentManager", dry_run),
        mock.patch("nicegui.app.timer"),
    ):
        asyncio.run(service.run_experiment(str(given)))

    assert states[-1] == "Completed"
    [saved] = (tmp_path / "runs").glob("*/experiment_config.yaml")
    assert [test.name for test in _load(saved)[1].tests] == ["Pair"]


@pytest.mark.parametrize(
    ("typed", "saved_as"),
    [
        ("2026-01-02 10:11:12", "2026-01-02 10:11:12"),
        ("[1, {a: [2026-01-02]}]", [1, {"a": ["2026-01-02"]}]),
        ("!!set {b, a}", ["a", "b"]),
        ("{null: x}", {None: "x"}),
        ("{2026-01-02: x}", {"2026-01-02": "x"}),
        (
            "{2026-01-02: x, '2026-01-02': y}",
            {date(2026, 1, 2): "x", "2026-01-02": "y"},
        ),
        ("{2: ['${'], true: !!binary aGk=}", {2: ["${"], True: b"hi"}),
        (f"'{NESTED}'", NESTED),
        ("[" * 120 + "]" * 120, functools.reduce(lambda x, _: [x], range(119), [])),
    ],
    ids=[
        "time",
        "deep-inside",
        "set",
        "null-key",
        "date-as-key",
        "date-and-its-text-as-keys",
        "other-keys-and-values-stay",
        "nested-text",
        "nested-lists",
    ],
)
def test_no_other_value_is_lost(save, typed, saved_as):
    saved = save(f"mine: {typed}\n{_file_text()}")

    assert yaml.safe_load(saved.read_text(encoding="utf-8"))["mine"] == saved_as


def test_the_rest_of_the_file_is_what_it_is_without_the_value(save):
    """The settings beside the odd value are the ones of a file without it.

    A service's restart policy is an enum member, which the file names as ever.
    """
    texts = [
        save(_file_text("Une clé", **held, metadata={"name": "n"})).read_text(
            encoding="utf-8"
        )
        for held in ({}, {"docker": {"mine": date(2026, 1, 2)}, "mine": "${"})
    ]
    assert ["description: Une clé\n" in text for text in texts] == [True, True]
    plain, odd = (yaml.safe_load(text) for text in texts)

    assert odd["docker"].pop("mine") == "2026-01-02"
    assert odd.pop("mine") == "${"
    for data in (plain, odd):
        del data["metadata"]["created_at"], data["metadata"]["modified_at"]
    # As texts: a run sets the services up in the order the file names them
    assert yaml.safe_dump(odd, sort_keys=False) == yaml.safe_dump(
        plain, sort_keys=False
    )
    assert odd["tests"][0]["services"]["server"]["restart_policy"] == "NO"


def test_a_value_omegaconf_takes_is_written_by_omegaconf(save, manager):
    """The file of a run that worked before is the same text."""
    saved = save(_file_text(mine={"a": "${b}", "c": "1e5", 1: None}))

    text = saved.read_text(encoding="utf-8")
    first, second = text.split("\n# Experiment Configuration\n")
    assert first == "# Global Configuration\n" + OmegaConf.to_yaml(
        manager.global_config.model_dump()
    )
    assert "mine:\n  a: ${b}\n  c: '1e5'\n  1: null\n" in second


@pytest.mark.parametrize("text", ["costs ${", NESTED], ids=["short", "nested"])
def test_a_plugins_own_setting_is_still_left_out_and_named(save, text):
    """``alpn`` is a setting that picoquic's own class adds."""
    given = yaml.safe_load(_file_text())
    given["tests"][0]["services"]["server"]["alpn"] = text

    saved = save(yaml.safe_dump(given, sort_keys=False)).read_text(encoding="utf-8")

    path = "tests[0].services.server.alpn"
    assert f"#   '{path}': OmegaConf cannot read a '${{' in it\n" in saved
    [test] = yaml.safe_load(saved)["tests"]
    assert "alpn" not in test["services"]["server"]


@pytest.mark.parametrize(
    "typed", ["&me [*me]", "0x" + "f" * 5000], ids=["holds-itself", "too-long-number"]
)
def test_a_configuration_no_text_can_hold_gets_a_warning(save, manager, typed):
    """The run goes on without the file, and none is left half written."""
    with mock.patch.object(manager.logger, "warning") as warning:
        saved = save(f"mine: {typed}\n{_file_text()}")

    assert not saved.exists()
    assert len(manager.test_cases) == 1
    lines = [call.args[0] % call.args[1:] for call in warning.call_args_list]
    named = f"Failed to save experiment config to {saved}: "
    assert len([line for line in lines if line.startswith(named)]) == 1


def test_a_disk_that_takes_no_file_still_ends_the_run(save, manager):
    (manager.experiment_dir / "experiment_config.yaml").mkdir(parents=True)

    with pytest.raises(ExperimentInitializationError, match="Failed to save"):
        save(_file_text(mine=date(2026, 1, 2)))

    assert manager.test_cases == []


@pytest.mark.parametrize("error", [ValueError, TypeError])
def test_an_error_while_the_configuration_is_dumped_ends_the_run(save, error):
    """No value of the file causes it: it is a fault of the program."""

    class FaultyConfig(GlobalConfig):
        def model_dump(self, **kwargs):
            raise error("a fault")

    def load(path):
        global_config, experiment = _load(path)
        return FaultyConfig(paths=global_config.paths), experiment

    with pytest.raises(ExperimentInitializationError, match="a fault"):
        save(_file_text(), load)


@pytest.mark.parametrize("key", ["alpn", "tests"])
def test_an_error_omegaconf_does_not_raise_for_a_value_ends_the_run(save, key):
    """OmegaConf writes a plugin's own setting alone first, then the whole half."""
    given = yaml.safe_load(_file_text())
    given["tests"][0]["services"]["server"]["alpn"] = "hq"
    write = OmegaConf.to_yaml

    def fail_on_the_key(data):
        if key in data:
            raise TypeError("a fault")
        return write(data)

    with (
        mock.patch.object(OmegaConf, "to_yaml", side_effect=fail_on_the_key),
        pytest.raises(ExperimentInitializationError, match="a fault"),
    ):
        save(yaml.safe_dump(given, sort_keys=False))
