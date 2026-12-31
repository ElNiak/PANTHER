"""The iterations example config loads through load_full_config.

It needs no Docker daemon: ConfigurationManager still opens a Docker client,
and a missing daemon is only logged.
"""

import re
from pathlib import Path

import pytest
import yaml

from panther.config import ConfigurationManager
from panther.plugins.core.plugin_config_resolver import PluginConfigResolver
from panther.plugins.environments.execution_environment.iterations import (
    config_schema as iterations_schema,
)

IterationsConfig = iterations_schema.IterationsConfig

ITERATIONS_EXAMPLE = (
    Path(__file__).resolve().parents[3]
    / "experiment-config"
    / "examples"
    / "execution_environment"
    / "iterations.yaml"
)

ENTRYPOINT_TEMPLATE = (
    Path(__file__).resolve().parents[3]
    / "panther"
    / "plugins"
    / "environments"
    / "network_environment"
    / "docker_compose"
    / "templates"
    / "entrypoint.sh.jinja"
)

# The floors pin the budget's agreed terms, not a measurement: at least 60
# seconds per iteration, and at least 30 seconds of headroom.
PER_ITERATION_FLOOR_SECONDS = 60
HEADROOM_FLOOR_SECONDS = 30


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _readiness_poll() -> tuple[int, float]:
    """Return the number of checks and the interval of the entrypoint's poll.

    The docker_compose entrypoint polls a server-role service after the timed
    command has started, for a TCP socket listening on the port or an
    unconnected UDP socket bound to it, on an address other than loopback:
    ``while [ $READY_WAIT -lt <count> ]``, with one
    ``sleep <interval>`` and one ``READY_WAIT=$((READY_WAIT + <step>))`` in the
    loop's body, and ``[ $READY_WAIT -ge <count> ]`` after it to tell a wait
    that ran its full length. The loop checks ``count / step`` times (rounded
    up).
    """
    text = ENTRYPOINT_TEMPLATE.read_text()
    loop = re.search(
        r"while \[ \$READY_WAIT -lt (\d+) \]; do\n(.*?)\n\s*done\b", text, re.S
    )
    assert loop, f"{ENTRYPOINT_TEMPLATE.name} polls the server in a READY_WAIT loop"
    count = int(loop.group(1))
    sleeps = re.findall(r"\bsleep\s+([0-9.]+)", loop.group(2))
    assert len(sleeps) == 1, (
        f"{ENTRYPOINT_TEMPLATE.name}'s READY_WAIT loop sleeps once per check",
        sleeps,
    )
    steps = re.findall(
        r"\bREADY_WAIT=\$\(\(\s*READY_WAIT\s*\+\s*(\d+)\s*\)\)", loop.group(2)
    )
    assert len(steps) == 1, (
        f"{ENTRYPOINT_TEMPLATE.name}'s READY_WAIT loop counts up once per check",
        steps,
    )
    step = int(steps[0])
    assert step > 0, (ENTRYPOINT_TEMPLATE.name, step)
    guard = re.search(r"\[ \$READY_WAIT -ge (\d+) \]", text[loop.end() :])
    assert guard, f"{ENTRYPOINT_TEMPLATE.name} tells a wait that ran its full length"
    assert int(guard.group(1)) == count, (ENTRYPOINT_TEMPLATE.name, guard.group(1))
    return -(-count // step), float(sleeps[0])


def _server_readiness_wait_seconds() -> int:
    """Return the longest readiness wait, in seconds, which the budget counts."""
    checks, interval = _readiness_poll()
    seconds = checks * interval
    assert seconds == int(seconds), (ENTRYPOINT_TEMPLATE.name, checks, interval)
    logged = re.search(
        r"readiness check timed out after (\d+)s", ENTRYPOINT_TEMPLATE.read_text()
    )
    assert logged, f"{ENTRYPOINT_TEMPLATE.name} logs the wait's length when it ends"
    assert int(logged.group(1)) == seconds, (ENTRYPOINT_TEMPLATE.name, seconds)
    return int(seconds)


def _example_comment() -> str:
    """Return the example's text with each comment line's '#' prefix removed."""
    return re.sub(r"(?m)^\s*#\s?", "", ITERATIONS_EXAMPLE.read_text())


def _load_the_example():
    _, experiment = ConfigurationManager().load_full_config(str(ITERATIONS_EXAMPLE))
    [test] = experiment.tests
    return test


def _stated_per_iteration_seconds() -> int:
    match = re.search(
        r"per-iteration duration of\s+(\d+) seconds",
        ITERATIONS_EXAMPLE.read_text(),
    )
    assert match, "the example states the per-iteration duration it assumes"
    return int(match.group(1))


def _stated_budget_arithmetic() -> tuple[int, ...]:
    # The line "= <readiness> + <iterations> x <duration> + <gaps> x <delay>
    # + <headroom> = <total> seconds" of the example's comment.
    match = re.search(
        r"=\s*(\d+)\s*\+\s*(\d+)\s*x\s*(\d+)\s*\+\s*(\d+)\s*x\s*(\d+)"
        r"\s*\+\s*(\d+)\s*=\s*(\d+)\s+seconds",
        ITERATIONS_EXAMPLE.read_text(),
    )
    assert match, "the example states its timeout arithmetic term by term"
    return tuple(int(group) for group in match.groups())


def _the_plugins_config(test) -> IterationsConfig:
    # The plugin factory builds the environment's config this way: it resolves the
    # plugin's schema and fills it from the loaded entry.
    [entry] = test.execution_environment
    config_class = PluginConfigResolver().resolve_environment_config_class(
        entry.type, "execution_environment"
    )
    assert config_class is IterationsConfig
    return config_class(**entry.model_dump())


def test_the_iterations_entry_repeats_the_run_at_least_twice():
    test = _load_the_example()
    config = _the_plugins_config(test)

    assert config.type == "iterations"
    assert config.iterations >= 2
    assert config.parallel is False
    assert config.aggregate_results is True
    assert config.delay_between_iterations > 0

    # The values sit at the entry's own top level of the file, and the plugin's
    # config holds each of them as the plugin's schema reads it from the file,
    # not a default it falls back to. The loader fills the defaults in before
    # the plugin's config is built, so its model_fields_set holds every field.
    data = yaml.safe_load(ITERATIONS_EXAMPLE.read_text())
    raw = data["tests"][0]["execution_environment"][0]
    settings = (
        "iterations",
        "parallel",
        "aggregate_results",
        "delay_between_iterations",
    )
    missing = [key for key in settings if key not in raw]
    assert not missing, f"the example's iterations entry does not set {missing}"
    from_the_file = IterationsConfig(**raw)
    for key in settings:
        assert getattr(config, key) == getattr(from_the_file, key), key


def test_each_service_timeout_outlasts_the_readiness_wait_iterations_and_delays():
    test = _load_the_example()
    config = _the_plugins_config(test)
    per_iteration = _stated_per_iteration_seconds()

    # The service's run timeout is one budget for the whole iterations script,
    # and a server's budget is already running during the readiness poll.
    needed = (
        _server_readiness_wait_seconds()
        + config.iterations * per_iteration
        + (config.iterations - 1) * config.delay_between_iterations
    )
    # The environment wraps every service of the test. A timeout equal to the
    # sum leaves no time for process start or exit, so it must be larger.
    assert test.services
    for name, service in test.services.items():
        assert service.timeout > needed, (name, service.timeout, needed)


def test_the_stated_timeout_arithmetic_matches_the_files_values():
    test = _load_the_example()
    config = _the_plugins_config(test)
    readiness, iterations, per_iteration, gaps, delay, headroom, total = (
        _stated_budget_arithmetic()
    )

    assert readiness == _server_readiness_wait_seconds()
    assert iterations == config.iterations
    assert per_iteration == _stated_per_iteration_seconds()
    assert gaps == config.iterations - 1
    assert delay == config.delay_between_iterations
    assert per_iteration >= PER_ITERATION_FLOOR_SECONDS
    assert headroom >= HEADROOM_FLOOR_SECONDS
    assert readiness + iterations * per_iteration + gaps * delay + headroom == total
    assert test.services
    for name, service in test.services.items():
        assert service.timeout == total, (name, service.timeout, total)


def test_the_comments_figures_match_its_arithmetic_and_the_entrypoint():
    readiness, _, per_iteration, _, _, headroom, _ = _stated_budget_arithmetic()
    comment = _example_comment()
    checks_made, interval = _readiness_poll()

    symbolic = re.search(r"iterations\s+x\s+(\d+)", comment)
    assert symbolic, "the example states its timeout arithmetic symbolically"
    assert int(symbolic.group(1)) == per_iteration
    wait = re.search(r"readiness wait,\s+up to\s+(\d+)\s+seconds", comment)
    assert wait, "the example's readiness bullet states the wait's length"
    assert int(wait.group(1)) == readiness == _server_readiness_wait_seconds()
    counted = re.search(r"budget counts its full\s+(\d+)\s+seconds", comment)
    assert counted, "the example's readiness bullet states the wait the budget counts"
    assert int(counted.group(1)) == readiness
    checks = re.search(r"up to\s+(\d+)\s+times,\s+([0-9.]+)\s+s apart", comment)
    assert checks, "the example's readiness bullet states the checks it makes"
    assert (int(checks.group(1)), float(checks.group(2))) == (checks_made, interval)
    bullet = re.search(r"-\s+headroom for\b[^.]*?(\d+)\s+seconds", comment)
    assert bullet, "the example's headroom bullet states its figure"
    assert int(bullet.group(1)) == headroom


def test_the_wait_step_outlasts_every_service_run():
    # Checks the run only: the tester's compile allowance (wait minus the
    # largest timeout) is unmeasured.
    test = _load_the_example()

    assert test.steps.wait > max(s.timeout for s in test.services.values())


def test_the_example_pairs_an_ivy_server_with_a_picoquic_client():
    test = _load_the_example()

    assert sorted(test.services) == ["ivy_server", "picoquic_client"]
    server = test.services["ivy_server"]
    client = test.services["picoquic_client"]
    assert server.implementation.name == "panther_ivy"
    assert server.test == "quic_client_test_max"
    assert server.protocol.role == "server"
    assert client.implementation.name == "picoquic"
    assert client.protocol.role == "client"
    assert client.protocol.target == "ivy_server"
    assert test.network_environment.type == "docker_compose"
