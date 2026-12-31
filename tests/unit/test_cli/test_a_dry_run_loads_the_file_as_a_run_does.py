"""``panther run --dry-run`` loads and checks the file as ``panther run`` does.

A file a run refuses while it loads it, or for a plugin it names, ends the dry
run on the run's own error line with exit code 1. A plugin refusal's line
lacks only the run's pointer to an experiment report, since a dry run writes
none, and an ImportError keeps the plain failure line. ``--test``, the
configuration's output directory and ``--output-dir`` count as in a run, and the
loader's warnings are shown. A dry run builds no image and no experiment
manager, and leaves the output directory empty.

Each file goes through both commands. The run's experiment manager is mocked,
except where a plugin is refused, which only a real manager does.
"""

import contextlib
import importlib
import io
from unittest import mock

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.commands.run import run
from panther.config.core.manager import ConfigurationManager
from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.observer.factory import get_observer_factory
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.plugin_manager import PluginManager

# ``panther run`` imports ExperimentManager from experiment_manager during the run,
# so a test that replaces the class patches that module.
EXPERIMENT_MANAGER_MODULE = importlib.import_module("panther.core.experiment_manager")
RUN_MODULE = importlib.import_module("panther.cli.commands.run")

READY = "✓ Experiment ready to execute"

# What a DockerBuilder sets in os.environ when it is built
BUILD_VARIABLES = ("DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE")


def reset_managers():
    """Drop the process's plugin manager and Docker builder."""
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()


@pytest.fixture(autouse=True)
def own_process_state(tmp_path, monkeypatch):
    """Run in tmp_path, with its own HOME and no Docker, and leave no manager."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    for name in BUILD_VARIABLES:
        monkeypatch.setenv(name, "1")
    yield
    reset_managers()


@pytest.fixture
def real_manager():
    """Let a test build a real experiment manager, and give its singletons back."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()
    # The factory is the process's one: give it back a default configuration
    get_observer_factory(GlobalConfig())


def service(role, plugin="picoquic", implementation_type="iut", **keys):
    """Return one raw QUIC service.

    Args:
        role: The protocol role; a client targets the service named server.
        plugin: The implementation's name.
        implementation_type: The implementation's type.
        **keys: Further keys of the service.
    """
    protocol = {"name": "quic", "role": role}
    if role == "client":
        protocol["target"] = "server"
    implementation = {"name": plugin, "type": implementation_type}
    return {"implementation": implementation, "protocol": protocol, **keys}


def quic_test(name="handshake", **keys):
    """Return one raw test: a picoquic server and client, unless keys say other."""
    services = {"server": service("server"), "client": service("client")}
    network = {"type": "docker_compose"}
    return {"name": name, "network_environment": network, "services": services, **keys}


def document(*tests, **sections):
    """Return a configuration's text: the tests, or one valid test, and sections."""
    raw = {"tests": list(tests) or [quic_test()], **sections}
    return yaml.safe_dump(raw, sort_keys=False)


def invoke(tmp_path, text, *flags, mocked=True):
    """Run ``panther run`` on a configuration.

    Args:
        tmp_path: Directory for the configuration file.
        text: The configuration's text.
        *flags: Further command-line arguments.
        mocked: Replace the experiment manager by one whose tests all pass.

    Returns:
        The click result, the text of each error message, and what PANTHER
        logged on the console.
    """
    reset_managers()
    config_file = tmp_path / "experiment.yaml"
    config_file.write_text(text, encoding="utf-8")
    real = EXPERIMENT_MANAGER_MODULE.ExperimentManager
    manager = mock.MagicMock() if mocked else real
    if mocked:
        experiment_manager = manager.return_value.__enter__.return_value
        experiment_manager.run_tests.return_value = True
        experiment_manager.passed_test_count = 1
        experiment_manager.failed_test_count = 0
    console = io.StringIO()
    with (
        # console_to leaves the loggers this run makes on the stdout of its end:
        # a stream closed right after it, so that they follow a later test's
        contextlib.closing(io.StringIO()) as gone,
        contextlib.redirect_stdout(gone),
        mock.patch.object(EXPERIMENT_MANAGER_MODULE, "ExperimentManager", manager),
        mock.patch.object(RUN_MODULE, "error_message") as errors,
        LoggerFactory.console_to(console),
    ):
        result = CliRunner().invoke(run, ["-c", str(config_file), *flags], obj={})
    told = [call.args[0] for call in errors.call_args_list]
    return result, told, console.getvalue()


def lines_of(result):
    """Return the command's output lines, stripped."""
    return [line.strip() for line in result.output.splitlines()]


def assert_no_check_line(dry):
    """Assert a dry run called nothing checked: not the file, not the experiment."""
    checks = [line for line in lines_of(dry) if line.startswith("✓")]
    assert checks == [], dry.output


def assert_refused_alike(tmp_path, text, *flags):
    """Assert a run and a dry run refuse a file in the same words, with exit 1.

    The dry run prints no check line.

    Returns:
        The one error line both gave.
    """
    ran, run_errors, _ = invoke(tmp_path, text, *flags)
    dry, dry_errors, _ = invoke(tmp_path, text, *flags, "--dry-run")

    assert ran.exit_code == 1, ran.output
    assert len(run_errors) == 1, run_errors
    assert dry_errors == run_errors, dry.output
    assert dry.exit_code == 1, dry.output
    assert_no_check_line(dry)
    return dry_errors[0]


@pytest.mark.parametrize(
    "text, phrase",
    [
        pytest.param("", "file is empty", id="empty-file"),
        pytest.param("# later\n", "file is empty", id="only-a-comment"),
        pytest.param("- tests\n", "must be a mapping of sections", id="list"),
        pytest.param("contests\n", "must be a mapping of sections", id="text"),
        pytest.param("tests: [\n", "Invalid YAML syntax", id="broken-yaml"),
        pytest.param("tests:\n", "At least one test", id="null-tests"),
        pytest.param("tests: []\n", "At least one test", id="no-test"),
        pytest.param("logging: {}\n", "At least one test", id="no-tests-section"),
        pytest.param(
            document(quic_test(services=None)),
            "Services dictionary cannot be empty",
            id="bare-services",
        ),
        pytest.param(
            document(logging={"level": "BOGUS"}),
            "Invalid LoggingLevel value 'BOGUS'",
            id="unknown-level",
        ),
        pytest.param(
            document(paths=None),
            "Failed to build global configuration",
            id="null-paths",
        ),
    ],
)
def test_a_file_a_run_refuses_fails_the_dry_run_in_the_same_words(
    tmp_path, text, phrase
):
    assert phrase in assert_refused_alike(tmp_path, text)


@pytest.mark.parametrize("entry", ["null", "foo", "rename"])
def test_a_test_entry_that_is_no_mapping_ends_both_alike(tmp_path, entry):
    """The words are the loader's raw error today; only their equality counts."""
    assert_refused_alike(tmp_path, f"tests: [{entry}]\n")


def assert_plugin_refused_alike(tmp_path, text):
    """Assert a real run and a dry run refuse a plugin in the same words.

    The dry run prints no check line.

    Returns:
        The dry run's error line, which is the run's without its report.
    """
    ran, run_errors, _ = invoke(tmp_path, text, mocked=False)
    dry, dry_errors, _ = invoke(tmp_path, text, "--dry-run")

    [report] = (tmp_path / "outputs").glob("*/EXPERIMENT_REPORT.md")
    assert ran.exit_code == 1, ran.output
    [refusal] = dry_errors
    assert run_errors == [f"{refusal}; see {report.relative_to(tmp_path)}"]
    assert dry.exit_code == 1, dry.output
    assert_no_check_line(dry)
    return refusal


@pytest.mark.usefixtures("real_manager")
def test_a_missing_plugin_fails_the_dry_run(tmp_path):
    services = {
        "server": service("server", plugin="no_such_iut"),
        "client": service(
            "client", plugin="no_such_tester", implementation_type="testers"
        ),
    }

    refusal = assert_plugin_refused_alike(
        tmp_path, document(quic_test(services=services))
    )

    assert refusal == (
        "Experiment execution failed: Plugin validation failed:\n"
        "  - Required IUT implementation plugin 'no_such_iut' not found\n"
        "  - Required tester plugin 'no_such_tester' not found"
    )


MISTYPED = quic_test(
    "mistyped",
    services={
        "server": service("server"),
        "client": service("client", implementation_type="testers"),
    },
)


@pytest.mark.usefixtures("real_manager")
def test_a_plugin_of_the_wrong_type_fails_the_dry_run(tmp_path):
    refusal = assert_plugin_refused_alike(tmp_path, document(quic_test(), MISTYPED))

    assert "'mistyped/client' names 'picoquic' as a tester" in refusal


def test_an_import_error_names_the_repair_in_a_run_only(tmp_path):
    missing = ImportError("No module named 'zz'")

    with mock.patch.object(
        ConfigurationManager, "load_full_config", side_effect=missing
    ):
        ran, run_errors, _ = invoke(tmp_path, document())
        dry, dry_errors, _ = invoke(tmp_path, document(), "--dry-run")

    [told] = run_errors
    assert told.startswith("PANTHER installation is incomplete: ")
    assert "No module named 'zz'" in told
    assert "panther build dev" in told
    assert dry_errors == ["Experiment execution failed: No module named 'zz'"]
    assert (ran.exit_code, dry.exit_code) == (1, 1), dry.output
    assert_no_check_line(dry)


def test_the_plugins_of_a_test_left_out_are_not_checked(tmp_path):
    text = document(quic_test(), MISTYPED)

    result, errors, _ = invoke(tmp_path, text, "--dry-run", "--test", "handshake")

    assert (result.exit_code, errors) == (0, []), result.output
    assert READY in lines_of(result)


def test_a_dry_run_lists_the_one_test_the_option_names(tmp_path):
    lone = quic_test("second", services={"server": service("server")})

    result, errors, _ = invoke(
        tmp_path, document(quic_test("first"), lone), "--dry-run", "--test", "second"
    )

    assert (result.exit_code, errors) == (0, []), result.output
    lines = lines_of(result)
    assert "✓ Found 1 test configuration(s)" in lines
    assert "✓ Test 1: second" in lines
    assert "- 1 service(s) configured" in lines
    assert "first" not in result.output


def test_a_dry_run_says_how_often_a_test_is_replayed(tmp_path):
    """A test that runs once gets no such line; a run makes one case per replay."""
    text = document(quic_test("once"), quic_test("often", iterations=1000))

    result, errors, _ = invoke(tmp_path, text, "--dry-run")

    assert (result.exit_code, errors) == (0, []), result.output
    lines = lines_of(result)
    assert "✓ Found 2 test configuration(s)" in lines
    second = lines.index("✓ Test 2: often")
    assert lines[second + 1 : second + 3] == [
        "- 2 service(s) configured",
        "- runs 1000 times, one run after the other",
    ]
    assert result.output.count("one run after the other") == 1


def test_the_test_option_keeps_the_replays(tmp_path):
    """The option names the test, and all its replays run."""
    text = document(quic_test("first"), quic_test("HTTP/3 over QUIC", iterations=3))
    options = ("--test", "HTTP/3 over QUIC")

    dry, errors, _ = invoke(tmp_path, text, "--dry-run", *options)
    assert (dry.exit_code, errors) == (0, []), dry.output
    assert "- runs 3 times, one run after the other" in lines_of(dry)

    given = []
    initialize = mock.MagicMock(
        side_effect=lambda config, *_, **__: given.append(config)
    )
    manager = mock.MagicMock()
    opened = manager.return_value.__enter__.return_value
    opened.initialize_experiments = initialize
    opened.run_tests.return_value = True
    opened.passed_test_count, opened.failed_test_count = 3, 0
    with mock.patch.object(EXPERIMENT_MANAGER_MODULE, "ExperimentManager", manager):
        config_file = tmp_path / "experiment.yaml"
        ran = CliRunner().invoke(run, ["-c", str(config_file), *options], obj={})

    assert ran.exit_code == 0, ran.output
    [config] = given
    assert [replay.name for test in config.tests for replay in test.replays()] == [
        "HTTP/3 over QUIC replay 1 of 3",
        "HTTP/3 over QUIC replay 2 of 3",
        "HTTP/3 over QUIC replay 3 of 3",
    ]


def test_an_unknown_test_name_fails_the_dry_run(tmp_path):
    text = document(quic_test("first"), quic_test("second"))

    refusal = assert_refused_alike(tmp_path, text, "--test", "third")

    assert "No test named 'third'" in refusal
    assert "Its tests: 'first', 'second'" in refusal


@pytest.mark.parametrize(
    "flags, folder",
    [((), "from_file"), (("-o", "given"), "given"), (("-o", "outputs"), "outputs")],
    ids=["file", "option", "option-naming-its-default"],
)
def test_the_dry_run_names_the_folder_a_run_writes_to(tmp_path, flags, folder):
    text = document(paths={"output_dir": "from_file"})

    result, errors, _ = invoke(tmp_path, text, "--dry-run", *flags)

    assert (result.exit_code, errors) == (0, []), result.output
    assert f"✓ Output directory: {folder}" in lines_of(result)


@pytest.mark.parametrize(
    "sections, named",
    [
        ({"loging": {"level": "INFO"}}, "'loging'"),
        ({"logging": {"feature_levels": {"docker_build": "DEBUG"}}}, "'docker_build'"),
    ],
    ids=["unknown-section", "unknown-feature"],
)
def test_a_dry_run_shows_the_loaders_warning_once(tmp_path, sections, named):
    """The warning is shown though the file's logging level is ERROR."""
    logging = {"level": "ERROR", **sections.get("logging", {})}
    text = document(**{**sections, "logging": logging})

    result, errors, console = invoke(tmp_path, text, "--dry-run")

    assert (result.exit_code, errors) == (0, []), result.output
    warnings = [
        line for line in console.splitlines() if "WARNING" in line and named in line
    ]
    assert len(warnings) == 1, console


def test_a_dry_run_builds_nothing_and_leaves_its_folder_empty(tmp_path):
    folder = tmp_path / "new"

    with (
        mock.patch.object(DockerBuilder, "build_image") as build_image,
        mock.patch.object(EXPERIMENT_MANAGER_MODULE, "ExperimentManager") as manager,
    ):
        result, errors, _ = invoke(
            tmp_path, document(), "--dry-run", "-o", str(folder), mocked=False
        )

    assert (result.exit_code, errors) == (0, []), result.output
    build_image.assert_not_called()
    manager.assert_not_called()
    assert list(folder.iterdir()) == []


def test_two_services_on_one_host_port_pass_both(tmp_path):
    """``panther config validate`` refuses this file; a run does not."""
    services = {
        role: service(role, ports=["4443:4443"]) for role in ("server", "client")
    }
    text = document(quic_test(services=services))

    for flags in ((), ("--dry-run",)):
        result, errors, _ = invoke(tmp_path, text, *flags)
        assert (result.exit_code, errors) == (0, []), result.output


def test_an_output_folder_that_cannot_be_made_fails_both(tmp_path):
    (tmp_path / "file").write_text("")
    flags = ("-o", str(tmp_path / "file" / "below"))

    ran, _, _ = invoke(tmp_path, document(), *flags)
    dry, _, _ = invoke(tmp_path, document(), *flags, "--dry-run")

    assert ran.exit_code == 1, ran.output
    assert (dry.exit_code, dry.output) == (ran.exit_code, ran.output)
