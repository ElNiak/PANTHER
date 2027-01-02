"""Strace's wrapper follows its timeout, output_format and stack-trace fields.

Each case sets strace up for one service through setup_environment with the
real command builder and reads the wrapper the pre-run commands write to the
service's wrapper file, split as a shell would:

- timeout set to a number of seconds runs strace under ``timeout N``; None
  (the default) and 0 run strace directly. A negative or boolean timeout is
  refused.
- output_format picks strace's ``-v`` (verbose) or ``-e raw=all`` (raw), or no
  flag (normal, the default); any other value is refused.
- ``-k`` follows the image's platform, not the machine PANTHER runs on: it is
  passed when include_kernel_stack or stack_traces is set and the platform is
  x86. Without a platform the image is read as linux/amd64.

The lines that show the wrapper at DEBUG hide the secrets among its words.

buffer_size and output_file are not fields: an entry that sets one loads with
an unknown-field line that names it, as ``panther run`` loads it.
"""

import logging
import platform
import re
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml
from pydantic import ValidationError

from panther.config import ConfigurationManager
from panther.config.core.models import ProtocolRole
from panther.config.core.models.experiment import TestConfig
from panther.config.core.models.global_config import GlobalConfig
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)

SERVICE = "server"
TIMESTAMP = "ts1"
LOG_FILE = f"/app/logs/{SERVICE}_strace_log_{TIMESTAMP}.log"
WRAPPER_WRITE = re.compile(
    r"cat > /app/logs/" + SERVICE + r"_exec_env_wrappers\.txt << 'EOF'\n(.*?)\nEOF",
    re.S,
)
# The options a default entry passes after the output file.
DEFAULT_OPTIONS = ["-tt", "-yy", "-f", "-e", "trace=all"]
STRACE_EXAMPLE = (
    Path(__file__).resolve().parents[6]
    / "experiment-config"
    / "examples"
    / "execution_environment"
    / "strace.yaml"
)
CONFIG_LOGGER = "panther.config"


def _wrapper_argv(config, tmp_path, target_platform="linux/arm64"):
    """Set strace up for one service; return its wrapper, split as a shell would.

    Args:
        config: The StraceConfig the environment is built with.
        tmp_path: The environment's output directory.
        target_platform: The image's platform. The default is not x86, so the
            wrapper passes no -k.

    Returns:
        list: The wrapper's words, the trailing "--" and "$@" included.
    """
    env = StraceEnvironment(
        config,
        str(tmp_path),
        "execution_environment",
        "strace",
        EventManager(),
        target_platform=target_platform,
    )
    service = SimpleNamespace(
        service_name=SERVICE,
        role=ProtocolRole.SERVER,
        run_cmd={"pre_run_cmds": [], "post_run_cmds": []},
        environments={},
        service_config_to_test=SimpleNamespace(implementation=SimpleNamespace()),
    )
    env.setup_environment(
        services_managers=[service],
        test_config=MagicMock(spec=TestConfig),
        global_config=GlobalConfig(),
        timestamp=TIMESTAMP,
        plugin_manager=MagicMock(),
    )
    [wrapper] = [
        match.group(1)
        for command in service.run_cmd["pre_run_cmds"]
        for match in WRAPPER_WRITE.finditer(command)
    ]
    argv = shlex.split(wrapper)
    assert argv[-2:] == ["--", "$@"]
    return argv


class _LineCollector(logging.Handler):
    """Keep every message a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def config_lines(monkeypatch, tmp_path):
    """Return the list of the lines the 'panther.config' logger emits.

    Loading reads a fresh HOME and a DOCKER_HOST nothing listens on, so it
    reads no user file and reaches no Docker daemon. The factory configures
    the logger first, since its first configuration clears the handlers a test
    attached before it.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    logger = LoggerFactory.get_logger(CONFIG_LOGGER)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    collector = _LineCollector()
    logger.addHandler(collector)
    yield collector.lines
    logger.removeHandler(collector)
    logger.setLevel(level)


def _load_a_strace_entry(entry, tmp_path):
    """Load the strace example, its one entry replaced, as `panther run` loads it.

    Args:
        entry: The keys the strace entry sets besides its type.
        tmp_path: The folder the experiment file is written in.

    Returns:
        The loaded execution environment entry.
    """
    data = yaml.safe_load(STRACE_EXAMPLE.read_text())
    data["tests"][0]["execution_environment"] = [{"type": "strace", **entry}]
    tmp_path.mkdir(parents=True, exist_ok=True)
    config_file = tmp_path / "strace.yaml"
    config_file.write_text(yaml.safe_dump(data))
    _, experiment = ConfigurationManager().load_full_config(str(config_file))
    [test] = experiment.tests
    [loaded] = test.execution_environment
    return loaded


# -- timeout --


def test_a_timeout_runs_strace_under_timeout(tmp_path):
    argv = _wrapper_argv(StraceConfig(timeout=30), tmp_path)

    assert argv[:5] == ["timeout", "30", "/usr/bin/strace", "-o", LOG_FILE]
    assert argv[5:-2] == DEFAULT_OPTIONS


@pytest.mark.parametrize("fields", [{}, {"timeout": None}, {"timeout": 0}])
def test_without_a_timeout_strace_runs_directly(tmp_path, fields):
    argv = _wrapper_argv(StraceConfig(**fields), tmp_path)

    assert argv[:3] == ["/usr/bin/strace", "-o", LOG_FILE]
    assert argv[3:-2] == DEFAULT_OPTIONS


def test_the_default_timeout_is_none():
    assert StraceConfig().timeout is None


@pytest.mark.parametrize("timeout", [-1, "-5", -0.5], ids=["int", "str", "float"])
def test_a_negative_timeout_is_refused(timeout):
    with pytest.raises(ValidationError, match="timeout must be 0 or more"):
        StraceConfig(timeout=timeout)


@pytest.mark.parametrize("flag", [True, False])
def test_a_boolean_timeout_is_refused(flag):
    with pytest.raises(ValidationError, match=f"timeout must be a number, got {flag}"):
        StraceConfig(timeout=flag)


@pytest.mark.parametrize(
    "timeout, loaded", [(None, None), (0, 0), ("45", 45), (30, 30)]
)
def test_a_timeout_of_none_or_zero_or_more_loads(
    tmp_path, config_lines, timeout, loaded
):
    entry = _load_a_strace_entry({"timeout": timeout}, tmp_path)

    assert entry.timeout == loaded


def test_a_negative_timeout_is_refused_at_load(tmp_path, config_lines):
    with pytest.raises(ValidationError, match="timeout must be 0 or more"):
        _load_a_strace_entry({"timeout": -5}, tmp_path)


# -- output_format --


@pytest.mark.parametrize(
    "output_format, flags",
    [("normal", []), ("raw", ["-e", "raw=all"]), ("verbose", ["-v"])],
)
def test_output_format_picks_the_strace_flag(tmp_path, output_format, flags):
    argv = _wrapper_argv(StraceConfig(output_format=output_format), tmp_path)

    assert argv[:3] == ["/usr/bin/strace", "-o", LOG_FILE]
    assert argv[3:-2] == flags + DEFAULT_OPTIONS


def test_the_default_output_format_is_normal():
    assert StraceConfig().output_format == "normal"


@pytest.mark.parametrize("output_format", ["JSON", "basic", "VERBOSE", ""])
def test_another_output_format_is_refused(output_format):
    with pytest.raises(ValidationError, match="output_format must be one of"):
        StraceConfig(output_format=output_format)


def test_another_output_format_is_refused_at_load(tmp_path, config_lines):
    with pytest.raises(ValidationError, match="output_format must be one of"):
        _load_a_strace_entry({"output_format": "detailed"}, tmp_path)


def test_a_loaded_entry_without_an_output_format_passes_no_format_flag(
    tmp_path, config_lines
):
    entry = _load_a_strace_entry({}, tmp_path / "load")

    argv = _wrapper_argv(entry, tmp_path / "setup")

    assert entry.output_format == "normal"
    assert argv[3:-2] == DEFAULT_OPTIONS


# -- stack traces (-k) --


@pytest.mark.parametrize(
    "target_platform, host, fields, stack_flag",
    [
        ("linux/amd64", "arm64", {}, ["-k"]),
        ("linux/amd64", "arm64", {"include_kernel_stack": False}, []),
        (
            "linux/amd64",
            "arm64",
            {"include_kernel_stack": False, "stack_traces": True},
            ["-k"],
        ),
        ("linux/amd64", "arm64", {"stack_traces": True}, ["-k"]),
        ("linux/386", "arm64", {}, ["-k"]),
        ("linux/arm64", "x86_64", {}, []),
        ("linux/arm64", "x86_64", {"stack_traces": True}, []),
        ("linux/arm/v7", "x86_64", {}, []),
        (None, "arm64", {}, ["-k"]),
        ("", "arm64", {}, ["-k"]),
    ],
    ids=[
        "amd64-image-on-an-arm-host",
        "amd64-both-off",
        "amd64-stack-traces-alone",
        "amd64-both-on",
        "386-image",
        "arm64-image-on-an-x86-host",
        "arm64-stack-traces",
        "arm-v7-image",
        "no-platform",
        "empty-platform",
    ],
)
def test_the_stack_trace_flag_follows_the_images_platform(
    tmp_path, monkeypatch, target_platform, host, fields, stack_flag
):
    # The machine PANTHER runs on is the other kind, so it cannot decide -k.
    monkeypatch.setattr(platform, "machine", lambda: host)

    argv = _wrapper_argv(StraceConfig(**fields), tmp_path, target_platform)

    assert argv[:3] == ["/usr/bin/strace", "-o", LOG_FILE]
    assert argv[3:-2] == stack_flag + DEFAULT_OPTIONS


# -- the options' order --


def test_every_new_option_together_keeps_strace_s_option_order(tmp_path):
    config = StraceConfig(
        timeout=30,
        output_format="verbose",
        stack_traces=True,
        string_limit=64,
        inject_errors="connect:error=EIO",
        additional_parameters=["-i"],
    )

    argv = _wrapper_argv(config, tmp_path, "linux/amd64")

    assert argv == [
        "timeout",
        "30",
        "/usr/bin/strace",
        "-o",
        LOG_FILE,
        "-k",
        "-v",
        "-tt",
        "-yy",
        "-f",
        "-s",
        "64",
        "-e",
        "trace=all",
        "-e",
        "inject=connect:error=EIO",
        "-i",
        "--",
        "$@",
    ]


# -- buffer_size and output_file are not fields --


@pytest.mark.parametrize(
    "key, value", [("buffer_size", 8192), ("output_file", "/app/logs/my.log")]
)
def test_a_removed_key_is_an_unknown_field(key, value):
    assert key not in StraceConfig.model_fields
    assert StraceConfig.check_extra_fields({"type": "strace", key: value}) == [key]


@pytest.mark.parametrize(
    "key, value", [("buffer_size", 8192), ("output_file", "/app/logs/my.log")]
)
def test_a_removed_key_loads_with_an_unknown_field_line(
    tmp_path, config_lines, key, value
):
    entry = _load_a_strace_entry({key: value}, tmp_path / "load")

    # Each line names the unknown keys first, then lists the valid fields.
    named = [
        line.split("Valid fields:")[0]
        for line in config_lines
        if line.startswith("Unknown field")
    ]
    assert [line for line in named if key in line] != []
    # The log path stays the service's own registered one.
    argv = _wrapper_argv(entry, tmp_path / "setup")
    assert argv[:3] == ["/usr/bin/strace", "-o", LOG_FILE]


def test_the_logged_wrapper_hides_a_secret_and_the_written_one_keeps_it(
    tmp_path, monkeypatch
):
    collector = _LineCollector()
    logger = logging.Logger("strace-wrapper-lines")
    logger.addHandler(collector)
    monkeypatch.setattr(StraceEnvironment, "logger", logger, raising=False)
    words = ["-E", "API_TOKEN=pa55-hidden", "-E", "DB_PASS=pa55-hidden"]
    words += ["-E", "MY_PASS=it's pa55-hidden"]
    # The wrapper takes the words as they are, so its user quotes them for a shell
    quoted = [shlex.quote(word) for word in words]

    argv = _wrapper_argv(StraceConfig(additional_parameters=quoted), tmp_path)

    assert [word for word in argv if "pa55-hidden" in word] == words[1::2]
    assert [line for line in collector.lines if "pa55-hidden" in line] == []
    for start in ("Built strace command for", "Main wrapper for"):
        [line] = [line for line in collector.lines if line.startswith(start)]
        assert "-e trace=all" in line
        assert "-E DB_PASS=<REDACTED>" in line
        assert "-E 'MY_PASS=<REDACTED>'" in line
    for start in ("Processing commands for", "Applying commands for"):
        assert [line for line in collector.lines if line.startswith(start)]
