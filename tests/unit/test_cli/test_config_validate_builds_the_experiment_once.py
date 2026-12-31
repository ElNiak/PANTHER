"""`panther config validate` builds the experiment once and prints its warnings.

validate checks the tests section with the experiment loader and the global
sections with the global loader. Only the first builds the experiment, so each
load-time warning the build logs is printed once. A file whose own
``logging.level`` is above WARNING hides none of them: the command loads it at
WARNING, and sets the file's level again after the load. A level the config
model does not know sets nothing: the load refuses it by name, as it does a
logging section, or a whole file, that is no mapping.
"""

import logging
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from panther.cli.core.main import cli
from panther.config.core.components.builders import ExperimentBuilder

REPO_ROOT = Path(__file__).resolve().parents[3]

CONFIG = """tests:
  - name: t1
    bogus_test_field: 1
    network_environment:
      type: docker_compose
      bogus_env_field: 1
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: server
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: client
          target: server
"""


class _RecordList(logging.Handler):
    """Keep every record it is handed."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def config_messages():
    """Collect the messages logged on panther.config during the test.

    PANTHER's logger factory can turn the logger's propagation off, so the
    records are read from a handler of its own; the logger's level and disabled
    flag are restored afterwards.

    Yields:
        A function that returns the messages logged so far.
    """
    logger = logging.getLogger("panther.config")
    handler = _RecordList()
    saved_level, saved_disabled = logger.level, logger.disabled
    logger.setLevel(logging.DEBUG)
    logger.disabled = False
    logger.addHandler(handler)
    try:
        yield lambda: [record.getMessage() for record in handler.records]
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved_level)
        logger.disabled = saved_disabled


def test_validate_builds_once_and_warns_once(tmp_path, monkeypatch, config_messages):
    # A PANTHER_* variable of the machine would replace a value of the file
    for variable in [name for name in os.environ if name.startswith("PANTHER_")]:
        monkeypatch.delenv(variable)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    path = tmp_path / "experiment.yaml"
    path.write_text(CONFIG)

    with patch.object(
        ExperimentBuilder,
        "build",
        autospec=True,
        side_effect=ExperimentBuilder.build,
    ) as build:
        result = CliRunner().invoke(cli, ["config", "validate", "--config", str(path)])

    assert result.exit_code == 0, result.output
    messages = config_messages()
    env_warnings = [
        m
        for m in messages
        if m.startswith("Unknown field(s) in network environment 'docker_compose'")
    ]
    test_warnings = [
        m for m in messages if m.startswith("Unknown field(s) in test 't1'")
    ]
    assert len(env_warnings) == 1, env_warnings
    assert len(test_warnings) == 1, test_warnings
    assert build.call_count == 1


#: Runs the command in one process and prints its output, its exit code and the
#: level it leaves on a logger's console.
VALIDATE_THEN_PRINT_LEVELS = """
import logging, sys
from click.testing import CliRunner
from panther.cli.core.main import cli
result = CliRunner().invoke(cli, ["config", "validate", "--config", sys.argv[1]])
handlers = logging.getLogger("panther.config").handlers
print(result.output)
print(result.exit_code, [logging.getLevelName(h.level) for h in handlers])
"""

#: Loads the file as ``panther run`` does, and prints the level it gets.
LOAD_AS_A_RUN_DOES = """
import sys
from panther.config import ConfigurationManager
manager = ConfigurationManager(experiment_file=sys.argv[1])
global_config, _experiment_config = manager.load_full_config(sys.argv[1])
print("level", global_config.logging.level)
"""

MISSPELT_SECTION = "Unknown field(s) in experiment config: ['observerz']"
MISSPELT_TEST_KEYS = "Unknown field(s) in test 't1': ['bogus_test_field']"
#: Logged by the global load, the second of the command's two loads.
MISSPELT_GLOBAL_KEY = "Unknown field(s) in global config section 'paths': ['outputdir']"
#: Logged before the file is loaded, as the command sets up its Docker builder.
BEFORE_THE_LOAD = "Docker daemon unavailable"
#: An INFO line of the load, and the one that ends the command.
LOADING, SUCCESS = "Loading experiment configuration", "completed successfully"


def _misspelt_config(tmp_path, level):
    """Write a config at ``level`` with unknown keys at the top, in paths and in t1."""
    path = tmp_path / "misspelt.yaml"
    path.write_text(
        f"logging: {{level: {level}}}\nobserverz: {{}}\n"
        f"paths: {{outputdir: x}}\n{CONFIG}"
    )
    return path


def _python(tmp_path, *args, **variables):
    """Run Python in a process of its own, whose console holds every log line.

    A PANTHER_* variable replaces a value of the file, so the process gets only
    those among ``variables``, none of the machine's.
    """
    machine = {k: v for k, v in os.environ.items() if not k.startswith("PANTHER_")}
    return subprocess.run(
        [sys.executable, *args],
        cwd=REPO_ROOT,
        env={
            **machine,
            "HOME": str(tmp_path / "home"),
            "DOCKER_HOST": "unix:///nonexistent.sock",
            **variables,
        },
        capture_output=True,
        text=True,
        timeout=120,
    )


def _validate(tmp_path, level, *flags):
    """Return what ``panther config validate`` prints for a file at ``level``."""
    path = _misspelt_config(tmp_path, level)
    done = _python(
        tmp_path, "-m", "panther", *flags, "config", "validate", "--config", str(path)
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Configuration schema is valid" in done.stdout
    return done.stdout


@pytest.mark.parametrize("level", ["ERROR", "error", "CRITICAL"])
def test_the_loads_warnings_are_printed_at_a_level_above_warning(tmp_path, level):
    printed = _validate(tmp_path, level)

    assert printed.count(MISSPELT_SECTION) == 1, printed
    assert printed.count(MISSPELT_TEST_KEYS) == 1, printed
    assert printed.count(MISSPELT_GLOBAL_KEY) == 1, printed
    # Only the load is shown at WARNING, and its INFO lines stay hidden
    assert BEFORE_THE_LOAD not in printed
    assert LOADING not in printed
    assert SUCCESS not in printed


@pytest.mark.parametrize(
    ("level", "flags"), [("INFO", []), ("ERROR", ["-v"])], ids=["file", "flag"]
)
def test_every_line_is_printed_at_info(tmp_path, level, flags):
    printed = _validate(tmp_path, level, *flags)

    assert printed.count(MISSPELT_SECTION) == 1, printed
    assert printed.count(MISSPELT_TEST_KEYS) == 1, printed
    assert printed.count(MISSPELT_GLOBAL_KEY) == 1, printed
    assert BEFORE_THE_LOAD in printed
    assert LOADING in printed
    assert SUCCESS in printed


def test_a_logging_section_without_a_level_is_loaded_at_info(tmp_path):
    path = tmp_path / "experiment.yaml"
    path.write_text(f"logging: {{enable_colors: false}}\n{CONFIG}")

    done = _python(tmp_path, "-m", "panther", "config", "validate", "--config", path)

    assert done.returncode == 0, done.stdout + done.stderr
    assert LOADING in done.stdout, done.stdout
    assert "DEBUG]" not in done.stdout, done.stdout


# The -v cases pin what held before the command checked the level: under a
# flag, the console does not take the file's
@pytest.mark.parametrize("flags", [[], ["-v"]], ids=["no-flag", "flag"])
@pytest.mark.parametrize("level", ["40", "LOUD", "NOTSET", ""])
def test_a_value_that_names_no_level_is_refused_by_the_config_model(
    tmp_path, level, flags
):
    path = _misspelt_config(tmp_path, level)

    done = _python(
        tmp_path, "-m", "panther", *flags, "config", "validate", "--config", str(path)
    )

    printed = done.stdout + done.stderr
    assert done.returncode == 1, printed
    assert "logging.level" in printed, printed
    # NOTSET, taken as a level, would print every line of the load
    assert "DEBUG]" not in printed


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (f"logging:\n{CONFIG}", "logging\n  Input should be a valid dictionary"),
        (f"logging: 5\n{CONFIG}", "logging\n  Input should be a valid dictionary"),
        ("5\n", "top level must be a mapping of sections, not int"),
        ("- logging\n", "top level must be a mapping of sections, not list"),
    ],
    ids=["empty-section", "number-section", "number-file", "list-file"],
)
def test_logging_read_from_no_mapping_is_refused_by_the_load(tmp_path, text, reason):
    path = tmp_path / "experiment.yaml"
    path.write_text(text)

    done = _python(tmp_path, "-m", "panther", "config", "validate", "--config", path)

    assert done.returncode == 1, done.stdout + done.stderr
    assert reason in done.stdout, done.stdout


def test_a_level_the_environment_replaces_is_accepted_as_a_run_accepts_it(tmp_path):
    path = tmp_path / "experiment.yaml"
    path.write_text(f"logging: {{level: LOUD}}\n{CONFIG}")
    replaced = {"PANTHER_LOG_LEVEL": "INFO"}

    run = _python(tmp_path, "-c", LOAD_AS_A_RUN_DOES, path, **replaced)
    done = _python(
        tmp_path, "-m", "panther", "config", "validate", "--config", path, **replaced
    )

    assert run.returncode == 0, run.stdout + run.stderr
    assert run.stdout.splitlines()[-1] == "level INFO"
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Configuration schema is valid" in done.stdout


@pytest.mark.parametrize(
    ("implementation", "exit_code"), [("picoquic", 0), ("no_such_plugin", 1)]
)
def test_the_files_level_is_back_in_force_after_the_load(
    tmp_path, implementation, exit_code
):
    path = _misspelt_config(tmp_path, "ERROR")
    path.write_text(path.read_text().replace("picoquic", implementation))

    done = _python(tmp_path, "-c", VALIDATE_THEN_PRINT_LEVELS, str(path))

    # The load's warning, printed first, shows that the level was lowered
    assert MISSPELT_SECTION in done.stdout, done.stdout + done.stderr
    assert done.stdout.splitlines()[-1] == f"{exit_code} ['ERROR']"
