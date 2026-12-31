"""Each shipped tester's test waits longer than the tester's own timeout.

A test's wait step lasts at most steps.wait seconds. Under Docker Compose it
ends earlier when the tester container exits. Under shadow_ns and
localhost_single_container it runs to its end unless the environment's monitor
ends it. The Shadow monitor ends it once the simulation's container exited 0,
or once it has counted failure_threshold_count failures: one per check that
finds the container exited with another code or gone, and one per ERROR line of
Shadow's log, though ERROR lines alone do not end the wait. The localhost
monitor would end it once it has counted that many failures, one per check that
finds the container exited, missing, or unhealthy, but no test's run starts that
monitor. A wait at or below the tester's timeout can grade the test before the
tester's compile and run finish.

Every Docker Compose tester in experiment-config/ is held to wait > timeout,
and so is every tester of the configs listed in FULL_WAIT_CONFIGS. A test
without a network_environment type runs under Docker Compose, as the
experiment builder reads it. Each shadow_ns tester of a listed config is also
held to a simulation stop_time at or above the tester's timeout.

A value a config leaves out is read as the experiment builder reads it:
steps.wait from StepsConfig, stop_time through the shadow_ns GeneralConfig, and
the timeout from the config class the tester's implementation registers. A
tester that sets no timeout is skipped when it names the Ivy tester and the
panther_ivy submodule is not checked out; it fails when no config class is
registered for any other implementation. A config that does not parse or is
not UTF-8 text is one failing row naming the file. A test without a name, a
test whose network_environment, steps or services is not a mapping or whose
type is not a string, and a shadow_ns test whose general section is not a
mapping, is one failing row naming the test, whatever the value (0, an empty
list, false); only a value left out or written as null reads as absent. A
stop_time or wait that is a list or mapping fails the test's rows, and so does
a tester's timeout or implementation name that is one. A service entry or
implementation block that is not a mapping stops the walk with an error. A
wait or timeout the config refuses fails its row with a message naming the
file and the test.
"""

import importlib.util
from pathlib import Path
from typing import NamedTuple, Optional

import pytest
import yaml
from pydantic import TypeAdapter, ValidationError

from panther.config import ConfigurationManager
from panther.config.core.models.experiment import StepsConfig
from panther.plugins.core.plugin_decorators import get_config_model
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    GeneralConfig,
)

REPOSITORY = Path(__file__).resolve().parents[3]
CONFIG_ROOT = REPOSITORY / "experiment-config"

# Configs whose testers are held to the rule in every network environment. Under
# shadow_ns and localhost_single_container the wait runs to its end unless the
# environment's monitor ends it (see the module docstring). The e2e resources
# lie outside experiment-config/, which the Docker Compose walk reads.
FULL_WAIT_CONFIGS = [
    "experiment-config/base/experiment_config_localhost.yaml",
    "experiment-config/base/experiment_config_shadow_ns.yaml",
    "experiment-config/protocols/quic/experiment_config_quic.yaml",
    "experiment-config/protocols/quic/experiment_config_quic_apt.yaml",
    "tests/tests_ressources/quic_e2e_config_docker_compose.yaml",
    "tests/tests_ressources/quic_e2e_config_localhost.yaml",
    "tests/tests_ressources/quic_e2e_config_shadow_ns.yaml",
    "tests/tests_ressources/quic_e2e_config_shadow_ns_invalid_impl.yaml",
]

KNOWN_DOCKER_COMPOSE_TESTER = (
    "experiment-config/examples/execution_environment/gdb.yaml",
    "GDB Test - Picoquic Server Ivy Client Communication",
    "ivy_client",
)

# The tester whose plugin lives in a submodule a checkout may leave out
IVY_TESTER = "panther_ivy"
IVY_TESTER_PACKAGE = "panther.plugins.services.testers.panther_ivy"
# find_spec imports the parent package first, and raises when the submodule's
# folder does not exist at all; a module missing anywhere else still raises
try:
    IVY_TESTER_MISSING = (
        importlib.util.find_spec(f"{IVY_TESTER_PACKAGE}.panther_ivy") is None
    )
except ModuleNotFoundError as error:
    if error.name != IVY_TESTER_PACKAGE:
        raise
    IVY_TESTER_MISSING = True


class Row(NamedTuple):
    """One tester of a walked config, or one config entry the walk cannot read.

    A value the config leaves out is None, and every value is None, a str, an
    int or a float, so the row hashes. A row with a problem names the file and,
    for a test without a name, the test's position. A row for a file or a
    test the walk cannot read has "-" as its service; a problem in a stop_time,
    a wait or a tester's own values sits in each tester row it concerns, which
    names the tester. Its other values are placeholders.
    """

    relative: str
    test_name: str
    service_name: str
    implementation: Optional[str] = None
    environment: str = ""
    stop_time: object = None
    wait: object = None
    timeout: object = None
    problem: Optional[str] = None


def _testers(path, docker_compose_only, root=REPOSITORY):
    """Return one row per tester service of the config file at ``path``.

    Args:
        path: A YAML config file.
        docker_compose_only: Keep only the tests run under docker_compose.
        root: The folder the rows name the file from.

    Returns:
        A list of Row tuples. A file that holds no tests list gives an empty
        list; a file that does not parse, or is not UTF-8 text, gives one row
        with a problem, and so does each test without a name, each test whose
        network_environment, steps or services is not a mapping or whose type
        is not a string, and each shadow_ns test whose general section is not a
        mapping; a value left out or written as null reads as absent, and any
        other value (0, an empty list, false) is checked. A stop_time or wait
        that is a list or mapping puts a problem in each of the test's rows,
        and a timeout or implementation name that is one puts a problem in its
        tester's row.

    Raises:
        AttributeError: A service entry or implementation block is not a
            mapping.
    """
    relative = path.relative_to(root).as_posix()
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        return [Row(relative, "(unreadable)", "-", problem="is not UTF-8 text")]
    except yaml.YAMLError as error:
        problem = f"does not parse as YAML ({type(error).__name__})"
        return [Row(relative, "(unreadable)", "-", problem=problem)]
    if not isinstance(data, dict) or not isinstance(data.get("tests"), list):
        return []
    rows = []
    for index, test in enumerate(data["tests"]):
        if not isinstance(test, dict) or not test.get("name"):
            position = f"tests[{index}]"
            problem = f"{position} has no name"
            rows.append(Row(relative, position, "-", problem=problem))
            continue
        test_name = str(test["name"])
        network_environment = _absent_as_empty(test.get("network_environment"))
        if not isinstance(network_environment, dict):
            problem = "network_environment is not a mapping"
            rows.append(Row(relative, test_name, "-", problem=problem))
            continue
        # The experiment builder runs a test that names no type under docker_compose
        environment = network_environment.get("type")
        if environment is None:
            environment = "docker_compose"
        if not isinstance(environment, str):
            problem = "network_environment's type is not a string"
            rows.append(Row(relative, test_name, "-", problem=problem))
            continue
        if docker_compose_only and environment != "docker_compose":
            continue
        # Only the shadow_ns schema reads a general section
        stop_time = None
        if environment == "shadow_ns":
            general = _absent_as_empty(network_environment.get("general"))
            if not isinstance(general, dict):
                problem = "network_environment's general section is not a mapping"
                rows.append(Row(relative, test_name, "-", problem=problem))
                continue
            stop_time = general.get("stop_time")
        steps = _absent_as_empty(test.get("steps"))
        services = _absent_as_empty(test.get("services"))
        if not isinstance(steps, dict) or not isinstance(services, dict):
            problem = "steps or services is not a mapping"
            rows.append(Row(relative, test_name, "-", problem=problem))
            continue
        wait = steps.get("wait")
        test_problem = _not_a_value("general.stop_time", stop_time) or _not_a_value(
            "steps.wait", wait
        )
        for service_name, service in services.items():
            implementation = _absent_as_empty(service.get("implementation"))
            # gdb.yaml, strace.yaml and iterations.yaml write the type in capitals
            if str(implementation.get("type", "")).lower() != "testers":
                continue
            # A key the implementation block adds overrides the service's own
            timeout = implementation.get("timeout", service.get("timeout"))
            name = implementation.get("name")
            problem = (
                test_problem
                or _not_a_value("timeout", timeout)
                or _not_a_value("implementation name", name)
            )
            if problem:
                rows.append(
                    Row(relative, test_name, str(service_name), problem=problem)
                )
                continue
            rows.append(
                Row(
                    relative,
                    test_name,
                    str(service_name),
                    name,
                    environment,
                    stop_time,
                    wait,
                    timeout,
                )
            )
    return rows


def _absent_as_empty(value):
    """Read a section the config leaves out, or writes as null, as an empty one.

    Args:
        value: The section as the YAML loader read it.

    Returns:
        An empty mapping for None, else the value itself, for the caller to
        check.
    """
    return {} if value is None else value


def _not_a_value(label, value):
    """Name a config value a row cannot hold: a list, mapping or other container.

    Args:
        label: The value's name in the config.
        value: The value as the YAML loader read it.

    Returns:
        A problem naming the value and its type, or None when the value is
        None, a str, an int or a float.
    """
    if value is None or isinstance(value, (str, int, float)):
        return None
    return f"{label} is a {type(value).__name__}, not a single value"


def _shipped_rows():
    rows = []
    for path in sorted(CONFIG_ROOT.rglob("*.yaml")):
        rows.extend(_testers(path, docker_compose_only=True))
    for relative in FULL_WAIT_CONFIGS:
        rows.extend(_testers(REPOSITORY / relative, docker_compose_only=False))
    # A listed config under experiment-config/ is walked twice; keep one copy
    return sorted(dict.fromkeys(rows), key=lambda row: row[:3])


SHIPPED_ROWS = _shipped_rows()

SHADOW_ROWS = [
    row
    for row in SHIPPED_ROWS
    if row.relative in FULL_WAIT_CONFIGS and row.environment == "shadow_ns"
]


def _params(rows):
    return [pytest.param(row, id="::".join(map(str, row[:3]))) for row in rows]


def _wait(row):
    """Return the test's wait as StepsConfig reads it.

    Args:
        row: A tester row.

    Returns:
        The wait in seconds.

    Raises:
        pytest.fail.Exception: StepsConfig refuses the wait.
    """
    if row.wait is None:
        return int(StepsConfig.model_fields["wait"].default)
    try:
        return StepsConfig(wait=row.wait).wait
    except ValidationError as error:
        pytest.fail(
            f"{row.relative}: test {row.test_name!r} sets steps.wait "
            f"{row.wait!r}, which StepsConfig refuses: {error}"
        )


def _timeout(row):
    """Return the timeout the tester sets, or its config class's default.

    Args:
        row: A tester row.

    Returns:
        The timeout in seconds.

    Raises:
        pytest.skip.Exception: The tester sets no timeout, names the Ivy tester,
            and the panther_ivy submodule is not checked out.
        pytest.fail.Exception: The tester's timeout is not a whole number, or
            it sets none and no config class is registered for its
            implementation otherwise.
    """
    if row.timeout is not None:
        # Read with pydantic's plain int rules, which refuse 60.5 and .inf (int()
        # would truncate one and raise OverflowError on the other). A timeout
        # set on the service is loaded by ServiceConfig's own validator and its
        # 1 to 86400 bounds instead, which also accept "1.5e3" and refuse
        # "1_000", 0 and -5; this read does not apply those rules
        try:
            return TypeAdapter(int).validate_python(row.timeout)
        except ValidationError:
            pytest.fail(
                f"{row.relative}: tester {row.service_name!r} of test "
                f"{row.test_name!r} sets timeout {row.timeout!r}, not a whole number"
            )
    config_class = get_config_model(row.implementation)
    if config_class is None:
        if row.implementation == IVY_TESTER and IVY_TESTER_MISSING:
            pytest.skip(
                f"tester {row.service_name!r} sets no timeout, and the "
                f"{IVY_TESTER} submodule, whose config class holds the "
                f"default, is not checked out"
            )
        pytest.fail(
            f"{row.relative}: tester {row.service_name!r} sets no timeout, and "
            f"no config class is registered for {row.implementation!r}"
        )
    return int(config_class.model_fields["timeout"].default)


@pytest.fixture(scope="module")
def registered_plugins(tmp_path_factory):
    """Register the plugins' config classes, as `panther run` does at load.

    ConfigurationManager's constructor imports the plugin modules; it runs with
    a fresh HOME and a DOCKER_HOST nothing listens on.
    """
    home = tmp_path_factory.mktemp("home")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(home))
        patch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
        ConfigurationManager()
        yield


def test_the_walk_finds_the_shipped_testers():
    """The rows hold a known Docker Compose tester and every listed config."""
    assert KNOWN_DOCKER_COMPOSE_TESTER in [row[:3] for row in SHIPPED_ROWS]
    assert {row.relative for row in SHIPPED_ROWS} >= set(FULL_WAIT_CONFIGS)
    assert SHADOW_ROWS


@pytest.mark.usefixtures("registered_plugins")
@pytest.mark.parametrize("row", _params(SHIPPED_ROWS))
def test_the_wait_outlasts_the_testers_timeout(row):
    """The test's steps.wait is above its tester's timeout."""
    assert row.problem is None, f"{row.relative}: {row.problem}"
    wait = _wait(row)
    timeout = _timeout(row)

    assert wait > timeout, (
        f"{row.relative}: test {row.test_name!r} waits {wait} s, not above "
        f"tester {row.service_name!r}'s timeout of {timeout} s"
    )


@pytest.mark.usefixtures("registered_plugins")
@pytest.mark.parametrize("row", _params(SHADOW_ROWS))
def test_the_shadow_simulation_outlasts_the_tester(row):
    """The stop_time, as the shadow_ns schema reads it, is not below the timeout."""
    try:
        if row.stop_time is None:
            stop_time = GeneralConfig().stop_time
        else:
            stop_time = GeneralConfig(stop_time=row.stop_time).stop_time
    except ValidationError as error:
        pytest.fail(
            f"{row.relative}: test {row.test_name!r} sets stop_time "
            f"{row.stop_time!r}, which the shadow_ns schema refuses: {error}"
        )
    seconds = int(stop_time.removesuffix("s"))
    timeout = _timeout(row)

    assert seconds >= timeout, (
        f"{row.relative}: test {row.test_name!r} stops its simulation at "
        f"{seconds} s, before tester {row.service_name!r}'s timeout of "
        f"{timeout} s"
    )


def _tester_config(environment="", steps="", tester=""):
    """Return the YAML text of one test with one tester service.

    Each argument is a line of flow-style YAML placed under the test, or under
    the tester's implementation for ``tester``; an empty one is left out.
    """
    lines = ["tests:", "  - name: t"]
    lines += [f"    {line}" for line in (environment, steps) if line]
    lines += ["    services:", "      client:", "        implementation:"]
    lines += ["          name: picoquic", "          type: testers"]
    lines += [f"          {tester}"] if tester else []
    return "\n".join(lines) + "\n"


SHADOW = "network_environment: {type: shadow_ns, general: {stop_time: 420s}}"

MALFORMED_CONFIGS = [
    ("not-utf8", "caf\xe9".encode("latin-1"), True, "is not UTF-8 text"),
    ("not-yaml", b"tests: [\n", True, "does not parse as YAML"),
    ("no-name", b"tests:\n  - steps: {wait: 30}\n", True, "tests[0] has no name"),
    (
        "string-environment",
        _tester_config(environment="network_environment: fast"),
        True,
        "network_environment is not a mapping",
    ),
    (
        "false-environment",
        _tester_config(environment="network_environment: false"),
        True,
        "network_environment is not a mapping",
    ),
    (
        "list-type",
        _tester_config(environment="network_environment: {type: [shadow_ns]}"),
        False,
        "network_environment's type is not a string",
    ),
    # The type is checked before the Docker Compose walk filters on it
    (
        "list-type-compose-walk",
        _tester_config(environment="network_environment: {type: [docker_compose]}"),
        True,
        "network_environment's type is not a string",
    ),
    (
        "zero-type-compose-walk",
        _tester_config(environment="network_environment: {type: 0}"),
        True,
        "network_environment's type is not a string",
    ),
    (
        "string-general",
        _tester_config(
            environment="network_environment: {type: shadow_ns, general: x}"
        ),
        False,
        "network_environment's general section is not a mapping",
    ),
    (
        "zero-general",
        _tester_config(
            environment="network_environment: {type: shadow_ns, general: 0}"
        ),
        False,
        "network_environment's general section is not a mapping",
    ),
    ("int-steps", _tester_config(steps="steps: 30"), True, "steps or services"),
    ("zero-steps", _tester_config(steps="steps: 0"), True, "steps or services"),
    (
        "list-services",
        b"tests:\n  - name: t\n    services: [client]\n",
        True,
        "steps or services is not a mapping",
    ),
    (
        "empty-list-services",
        b"tests:\n  - name: t\n    services: []\n",
        True,
        "steps or services is not a mapping",
    ),
    (
        "list-stop-time",
        _tester_config(SHADOW.replace("420s", "[420]")),
        False,
        "general.stop_time is a list",
    ),
    ("list-wait", _tester_config(steps="steps: {wait: [630]}"), True, "steps.wait"),
    ("list-timeout", _tester_config(tester="timeout: [60]"), True, "timeout is a list"),
    (
        "list-name",
        _tester_config().replace("name: picoquic", "name: [picoquic]"),
        True,
        "implementation name is a list",
    ),
]


@pytest.mark.parametrize(
    ("content", "docker_compose_only", "problem"),
    [pytest.param(*case[1:], id=case[0]) for case in MALFORMED_CONFIGS],
)
def test_the_walk_turns_each_malformed_entry_into_one_row(
    tmp_path, content, docker_compose_only, problem
):
    """A config the walk cannot read gives one row whose problem names the entry."""
    config = tmp_path / "config.yaml"
    if isinstance(content, str):
        content = content.encode("utf-8")
    config.write_bytes(content)

    rows = _testers(config, docker_compose_only, root=tmp_path)

    assert [row.relative for row in rows] == ["config.yaml"]
    assert problem in rows[0].problem


def test_the_walk_reads_a_general_section_only_for_shadow_ns(tmp_path):
    """A general section that is not a mapping fails only a shadow_ns test."""
    config = tmp_path / "config.yaml"
    config.write_text(
        _tester_config(environment="network_environment: {type: shadow_ns, general: x}")
        + _tester_config(
            environment="network_environment: {type: localhost_single_container, "
            "general: x}"
        )
        .replace("tests:\n", "")
        .replace("name: t", "name: u")
    )

    compose_rows = _testers(config, docker_compose_only=True, root=tmp_path)
    all_rows = _testers(config, docker_compose_only=False, root=tmp_path)

    assert compose_rows == []
    assert [(row.test_name, row.problem is None) for row in all_rows] == [
        ("t", False),
        ("u", True),
    ]


@pytest.mark.parametrize(
    "implementation",
    ["implementation: []", "implementation: [picoquic]", "implementation: 0"],
)
def test_an_implementation_block_that_is_not_a_mapping_stops_the_walk(
    tmp_path, implementation
):
    """An implementation block that is not a mapping raises; no tester vanishes."""
    config = tmp_path / "config.yaml"
    config.write_text(
        _tester_config()
        .replace("          name: picoquic\n          type: testers\n", "")
        .replace("implementation:", implementation)
    )

    with pytest.raises(AttributeError):
        _testers(config, docker_compose_only=True, root=tmp_path)


@pytest.mark.parametrize(
    ("steps", "tester", "read", "message"),
    [
        pytest.param(
            "steps: {wait: abc}",
            "",
            _wait,
            "test 't' sets steps.wait 'abc', which StepsConfig refuses",
            id="text-wait",
        ),
        # A whole number below StepsConfig's lower bound of 1
        pytest.param(
            "steps: {wait: 0}",
            "",
            _wait,
            "test 't' sets steps.wait 0, which StepsConfig refuses",
            id="zero-wait",
        ),
        pytest.param(
            "",
            "timeout: 60.5",
            _timeout,
            "tester 'client' of test 't' sets timeout 60.5, not a whole number",
            id="fractional-timeout",
        ),
        pytest.param(
            "",
            "timeout: .inf",
            _timeout,
            "tester 'client' of test 't' sets timeout inf, not a whole number",
            id="infinite-timeout",
        ),
    ],
)
def test_a_wait_or_timeout_the_config_refuses_fails_naming_the_test(
    tmp_path, steps, tester, read, message
):
    """A wait or timeout the config refuses fails its row naming the file and test."""
    config = tmp_path / "config.yaml"
    config.write_text(_tester_config(steps=steps, tester=tester))
    (row,) = _testers(config, docker_compose_only=True, root=tmp_path)

    with pytest.raises(pytest.fail.Exception) as failure:
        read(row)

    assert str(failure.value).startswith(f"config.yaml: {message}")
