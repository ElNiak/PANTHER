"""A run's log names the version PANTHER chose for a service that names none.

The service builder logs that line while the configuration loads, before the run
has a log of its own and while the console shows warnings and errors only. The
experiment manager logs it again when it sets the service's test up: once per
service and test, however often the test is replayed. A console that showed the
line during the load, as under ``-v``, does not show it twice.

Each test loads a file as ``panther run`` does and sets a real experiment
manager up from it. Nothing is built and no test case runs.
"""

import io
import logging
import re
from pathlib import Path

import pytest
import yaml

import panther
from panther.cli.core.base import setup_logging
from panther.config import ConfigurationManager
from panther.config.core.components.builders import ServiceBuilder
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.experiment_manager import ExperimentManager
from panther.core.utils.logger_factory import LoggerFactory

pytestmark = pytest.mark.usefixtures("no_handler_left")

TESTERS = Path(panther.__file__).resolve().parent / "plugins/services/testers"
needs_ivy_tester = pytest.mark.skipif(
    not (TESTERS / "panther_ivy/config_schema.py").is_file(),
    reason="the panther_ivy submodule is not checked out",
)
#: What a DockerBuilder sets in os.environ when it is built
BUILD_VARIABLES = ("DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE")
CHOSEN = " names no protocol.version: "
INITIALIZING = "Initializing test case: "


def set_console_level(level):
    """Set the factory's level, for the loggers already made too."""
    LoggerFactory.initialize(
        {"level": level, "enable_colors": False, "level_from_cli": False}
    )


@pytest.fixture(autouse=True)
def own_process_state(tmp_path, monkeypatch):
    """Run with a HOME of its own, no Docker, and the loggers' levels put back.

    The logger factory moves its loggers only when its level changes, so its
    stored level and its loggers' levels are put back together. A logger the
    test made has no earlier level and takes the stored one. Each test starts at
    CRITICAL, which none asks for: an earlier test may have put back the stored
    level alone, and the level of a run would then be no change.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-test.sock")
    for name in BUILD_VARIABLES:
        monkeypatch.setenv(name, "1")
    DockerBuilder.reset_singleton()
    before = dict(LoggerFactory._config)
    monkeypatch.setattr(LoggerFactory, "_config", dict(before))
    levels = {}
    loggers = [logging.root, *logging.root.manager.loggerDict.values()]
    for logger in loggers:
        if isinstance(logger, logging.Logger) and logger.handlers:
            for leveled in (logger, *logger.handlers):
                levels[leveled] = leveled.level
    set_console_level("CRITICAL")
    yield
    set_console_level(before.get("level", "ERROR"))
    for leveled, level in levels.items():
        leveled.setLevel(level)


def service(name="picoquic", protocol="quic", version=None, kind="iut"):
    """Return the configuration of one server."""
    return {
        "implementation": {"name": name, "type": kind},
        "protocol": {
            "name": protocol,
            "role": "server",
            **({"version": version} if version else {}),
        },
    }


def configured(name, services, **keys):
    """Return the configuration of one test."""
    return {
        "name": name,
        "network_environment": {"type": "docker_compose"},
        "services": services,
        "steps": {"wait": 500},
        **keys,
    }


def chosen(name, version, protocol="quic", service_name="server"):
    """Return the line that names the default version of a protocol."""
    return (
        f"Service '{service_name}'{CHOSEN}{name} runs {version}, "
        f"the default version of protocol {protocol}"
    )


def set_up(folder, *tests, verbose=False, **logging_section):
    """Load a file and set its experiment up, as ``panther run`` does.

    Args:
        folder: Folder for the file and the run's output.
        *tests: The configured tests.
        verbose: Whether ``-v`` is given.
        **logging_section: The file's logging section.

    Returns:
        The lines of the console and those of ``experiment.log``, without their
        colours, and the text of the configuration the run saved.
    """
    folder.mkdir(exist_ok=True)
    file = folder / "experiment.yaml"
    sections = {
        "logging": logging_section,
        "paths": {"output_dir": str(folder / "outputs")},
        "tests": list(tests),
    }
    file.write_text(yaml.safe_dump(sections, sort_keys=False), encoding="utf-8")
    console = io.StringIO()
    with LoggerFactory.console_to(console):
        setup_logging(verbose=verbose)
        global_config, experiment = ConfigurationManager().load_full_config(str(file))
        with ExperimentManager(global_config=global_config) as manager:
            manager.initialize_experiments(experiment)
    written = [
        re.sub(r"\x1b\[\d*m", "", text).splitlines()
        for text in (
            console.getvalue(),
            (manager.experiment_dir / "experiment.log").read_text(encoding="utf-8"),
        )
    ]
    saved = (manager.experiment_dir / "experiment_config.yaml").read_text("utf-8")
    return *written, saved


def told_in(lines):
    """Return the lines that name a chosen version or a test that is set up.

    What stands before a line's text is left out. It is not always the time and
    the module: a console handler keeps the format it was made with, such as that
    of an earlier test's run.
    """
    text = re.compile(rf"(?:^| - )(Service '[^']*'{CHOSEN}.*|{INITIALIZING}.*)$")
    return [found[1] for found in map(text.search, lines) if found]


def chosen_in(lines):
    """Return the lines that name a chosen version, without what precedes them."""
    return [line for line in told_in(lines) if CHOSEN in line]


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
@pytest.mark.parametrize(
    ("name", "kind", "protocol", "version"),
    [
        ("picoquic", "iut", "quic", "rfc9000"),
        ("frr_bgp", "iut", "bgp", "rfc4271"),
        ("ping_pong", "iut", "minip", "functional"),
        *(
            pytest.param("panther_ivy", "testers", *default, marks=needs_ivy_tester)
            for default in (
                ("quic", "rfc9000"),
                ("bgp", "rfc4271"),
                ("minip", "functional"),
            )
        ),
    ],
)
def test_the_console_and_the_log_name_the_chosen_version_once(
    tmp_path, name, kind, protocol, version, level
):
    test = configured("one", {"server": service(name, protocol, kind=kind)})

    console, log, _ = set_up(tmp_path, test, level=level)

    expected = [chosen(name, version, protocol)]
    assert chosen_in(console) == expected
    assert chosen_in(log) == expected


def test_each_test_names_its_own_services_that_name_no_version(tmp_path):
    first = {
        "server": service(),
        "named": service("aioquic", version="rfc9000"),
        "other": service("aioquic"),
    }
    tests = (
        configured("first", first),
        configured("second", {"server": service()}),
        configured("third", {"server": service(version="rfc9000")}),
    )

    console, log, _ = set_up(tmp_path, *tests, level="INFO")

    for lines in (console, log):
        assert told_in(lines) == [
            "Initializing test case: first",
            chosen("picoquic", "rfc9000"),
            chosen("aioquic", "rfc9000", service_name="other"),
            "Initializing test case: second",
            chosen("picoquic", "rfc9000"),
            "Initializing test case: third",
        ]


def test_a_replayed_test_names_the_version_with_its_first_replay(tmp_path):
    test = configured("again", {"server": service()}, iterations=3)

    console, log, _ = set_up(tmp_path, test, level="INFO")

    for lines in (console, log):
        assert told_in(lines) == [
            "Initializing test case: again replay 1 of 3",
            chosen("picoquic", "rfc9000"),
            "Initializing test case: again replay 2 of 3",
            "Initializing test case: again replay 3 of 3",
        ]


@pytest.mark.parametrize("level", ["INFO", "WARNING"])
def test_a_console_that_showed_the_line_during_the_load_shows_it_once(tmp_path, level):
    test = configured("one", {"server": service()})

    console, log, _ = set_up(tmp_path, test, verbose=True, level=level)

    assert chosen_in(console) == chosen_in(log) == [chosen("picoquic", "rfc9000")]
    # Only that line is kept off the console
    assert any("Initializing test case: one" in line for line in console)
    assert any("Initialized 1 test cases." in line for line in console)


def test_a_second_run_of_the_process_shows_the_line_once_too(tmp_path):
    # The first run's INFO level still holds while the second file loads
    test = configured("one", {"server": service()})
    set_up(tmp_path / "first", test, level="INFO")
    file = tmp_path / "first/experiment.yaml"
    console = io.StringIO()
    LoggerFactory.initialize({"level": "INFO", "enable_colors": False})
    with LoggerFactory.console_to(console):
        global_config, experiment = ConfigurationManager().load_full_config(str(file))
        with ExperimentManager(global_config, experiment_name="second") as manager:
            manager.initialize_experiments(experiment)
    log = (manager.experiment_dir / "experiment.log").read_text(encoding="utf-8")

    assert len(chosen_in(console.getvalue().splitlines())) == 1
    assert log.count(CHOSEN) == 1


def test_a_run_at_warning_shows_no_line(tmp_path):
    test = configured("one", {"server": service()})

    console, log, _ = set_up(tmp_path, test, level="WARNING", debug_file_logging=False)

    assert chosen_in(console) == []
    assert chosen_in(log) == []


def test_a_log_file_that_keeps_every_line_at_warning_keeps_this_one(tmp_path):
    # debug_file_logging is on by default: the file has the other INFO lines too
    test = configured("one", {"server": service()})

    console, log, _ = set_up(tmp_path, test, level="WARNING")

    assert chosen_in(console) == []
    assert any("Initializing test case: one" in line for line in log)
    assert chosen_in(log) == [chosen("picoquic", "rfc9000")]


def test_the_saved_configuration_names_the_version_and_runs_without_the_line(tmp_path):
    test = configured("one", {"server": service()})
    *_, saved = set_up(tmp_path / "first", test, level="INFO")

    assert "note" not in saved
    [again] = yaml.safe_load(saved)["tests"]
    assert again["services"]["server"]["protocol"]["version"] == "rfc9000"
    console, log, _ = set_up(tmp_path / "again", again, level="INFO")
    assert chosen_in(console) == chosen_in(log) == []


@pytest.mark.parametrize("build", ["build", "build_with_port_registry"])
def test_a_built_service_keeps_the_line_unless_it_names_its_version(build):
    ConfigurationManager()  # registers the protocols
    unnamed = {"name": "server", **service()}
    named = {"name": "server", **service(version="rfc9000")}

    built = getattr(ServiceBuilder(), build)(unnamed)
    built_named = getattr(ServiceBuilder(), build)(named)

    assert built.default_version_note.text == chosen("picoquic", "rfc9000")
    assert built_named.default_version_note.text == ""


@pytest.mark.parametrize(
    ("logger_level", "handler_level", "to_file", "shown"),
    [
        pytest.param("DEBUG", "INFO", False, True, id="console-at-the-level"),
        pytest.param("DEBUG", "WARNING", False, False, id="console-above-it"),
        pytest.param("ERROR", "INFO", False, False, id="logger-above-it"),
        pytest.param("DEBUG", "INFO", True, False, id="log-file-only"),
    ],
)
def test_a_console_shows_what_its_logger_and_its_handler_take(
    tmp_path, logger_level, handler_level, to_file, shown
):
    # Made directly, so that no other test finds it by its name
    logger = logging.Logger("own", logger_level)
    handler = (
        logging.FileHandler(tmp_path / "own.log")
        if to_file
        else logging.StreamHandler(io.StringIO())
    )
    handler.setLevel(handler_level)
    logger.addHandler(handler)

    assert LoggerFactory.shows_on_console(logger, logging.INFO) is shown
    handler.close()
