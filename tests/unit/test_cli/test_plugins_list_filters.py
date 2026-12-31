"""``panther plugins list`` filters by capability and protocol, and names classes.

Every case runs the real click command through CliRunner, so plugin discovery
reads the real plugin registry. The plugin manager and Docker builder are
singletons: each case resets both before and after, so a manager built by
another test (with its class cache off) is never the one the command reads.
Docker is pointed at a socket that does not exist, so the builder runs in its
cache-only mode. Each case runs under a temporary HOME, and the build variables
the builder sets in os.environ are put back after it.

The filters ignore case (case-folded, so ``STRASSE`` matches ``Straße``), and a
listing they leave empty stays visible: JSON prints an empty array, and the
table and simple formats print one line naming the filters, each value quoted
for a shell and spelt as the user typed it. That line goes through
``click.echo``, so it is in the runner's output whatever the console log level.

``--type protocol`` lists the protocols registered with ``@register_protocol``.
"""

import json
import logging
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from panther.cli.core.main import cli
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.utils.logger_factory import LoggerFactory
from panther.plugins.core.plugin_factory import PluginFactory
from panther.plugins.core.structures.plugin_metadata import PluginMetadata
from panther.plugins.plugin_manager import PluginManager

DEVELOPER_HOME = Path.home()
#: The build variables a Docker builder sets in os.environ when it is built. It
#: can also set DOCKER_HOST, but only when DOCKER_HOST is unset: the fixture sets
#: it to a dead socket through a MonkeyPatch of its own, which gives DOCKER_HOST
#: its value back after the case.
BUILD_VARIABLES = ("DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE")
DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"


@pytest.fixture(autouse=True)
def fresh_plugin_manager(tmp_path_factory):
    """Give each case its own plugin manager, with no Docker daemon to reach.

    The case runs under a temporary HOME, so the Docker builder's ``~/.panther``
    is made there, and the build variables the builder sets in os.environ get
    back the values they had before the case, even if a reset raises.

    HOME and DOCKER_HOST are set through a MonkeyPatch of their own, not the
    ``monkeypatch`` fixture, which this fixture does not request. A case's
    ``monkeypatch.undo()`` therefore leaves both as this fixture set them, and a
    case's own ``monkeypatch`` patches are undone before this fixture puts HOME
    and DOCKER_HOST back.
    """
    before = {name: os.environ.get(name) for name in BUILD_VARIABLES}
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)
        patcher.setenv("HOME", str(tmp_path_factory.mktemp("home")))
        PluginManager.reset_singleton()
        DockerBuilder.reset_singleton()
        yield
        try:
            try:
                PluginManager.reset_singleton()
            finally:
                DockerBuilder.reset_singleton()
        finally:
            for name, value in before.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value


def run_list(*options):
    """Run ``panther plugins list`` with the options and return its output lines."""
    result = CliRunner().invoke(cli, ["plugins", "list", *options])
    assert result.exit_code == 0, result.output
    return result.output.splitlines()


def list_plugins(*options):
    """Run ``panther plugins list --format json`` and return the listed plugins."""
    lines = run_list("--format", "json", *options)
    if "[]" in lines:
        return []
    start = lines.index("[")
    end = lines.index("]", start)
    return json.loads("\n".join(lines[start : end + 1]))


def names(plugins):
    """Return the set of plugin names in a listing."""
    return {plugin["name"] for plugin in plugins}


def test_capability_option_keeps_only_plugins_declaring_it():
    """--capability keeps the plugins whose metadata declares it, after --type."""
    assert names(list_plugins("--capability", "asyncio")) == {"aioquic"}

    assert names(list_plugins("--type", "iut", "--capability", "0rtt")) == {
        "aioquic",
        "lsquic",
        "mvfst",
        "picoquic",
        "picoquic_shadow",
        "quant",
        "quic_go",
        "quiche",
        "quinn",
    }

    assert names(
        list_plugins(
            "--type", "network_environment", "--capability", "container_orchestration"
        )
    ) == {"docker_compose"}


def test_a_filter_that_matches_nothing_prints_an_empty_json_array():
    """A filter that leaves no plugin gives JSON an empty array, and no other line."""
    lines = run_list("--format", "json", "--type", "iut", "--capability", "0-rtt")

    assert "[]" in lines
    assert not any("No plugins" in line for line in lines)


@pytest.mark.parametrize("output_format", ["table", "simple"])
@pytest.mark.parametrize(
    ("options", "message"),
    [
        (
            ("--type", "iut", "--capability", "0-rtt"),
            "No plugins match --type iut --capability 0-rtt",
        ),
        (
            ("--type", "iut", "--protocol", "no_such_protocol"),
            "No plugins match --type iut --protocol no_such_protocol",
        ),
        (
            ("--capability", "no_such_capability"),
            "No plugins match --capability no_such_capability",
        ),
    ],
)
def test_a_filter_that_matches_nothing_is_named_in_table_and_simple(
    output_format, options, message
):
    """Table and simple print one line naming the filters applied."""
    lines = run_list("--format", output_format, *options)

    assert message in lines
    assert "Found 0 plugin(s)" not in "\n".join(lines)


@pytest.mark.parametrize("output_format", ["table", "simple"])
def test_a_type_with_no_plugins_takes_the_same_path(output_format):
    """A type no plugin has prints the same line, and JSON an empty array."""
    assert "No plugins match --type observer" in run_list(
        "--format", output_format, "--type", "observer"
    )
    assert list_plugins("--type", "observer") == []


def test_protocol_option_drops_plugins_of_other_protocols():
    """--protocol drops other protocols' plugins and keeps protocol-agnostic ones."""
    quic = names(list_plugins("--protocol", "quic"))
    assert {"picoquic", "aioquic", "docker_compose", "strace"} <= quic
    assert not {"frr_bgp", "ping_pong"} & quic

    assert names(list_plugins("--type", "iut", "--protocol", "bgp")) == {"frr_bgp"}


def test_protocol_option_ignores_case():
    """--protocol QUIC lists the same QUIC IUTs as --protocol quic."""
    upper = names(list_plugins("--type", "iut", "--protocol", "QUIC"))

    assert {"picoquic", "aioquic", "quiche", "quinn"} <= upper
    assert upper == names(list_plugins("--type", "iut", "--protocol", "quic"))


def test_capability_option_ignores_case():
    """--capability 0RTT matches the plugins that declare 0rtt."""
    upper = names(list_plugins("--type", "iut", "--capability", "0RTT"))

    assert {"picoquic", "aioquic", "quiche", "quinn"} <= upper
    assert upper == names(list_plugins("--type", "iut", "--capability", "0rtt"))


def list_with_one_mixed_case_plugin(
    *options, protocols=("QUIC",), capabilities=("ZeroRTT",)
):
    """List IUTs when discovery holds one plugin that declares mixed-case names."""
    home = PluginMetadata(
        name="home_quic",
        type="iut",
        supported_protocols=list(protocols),
        capabilities=list(capabilities),
    )

    def by_type(manager, plugin_type):
        return [home] if plugin_type == "iut" else []

    with (
        patch.object(
            PluginManager, "discover_plugins", return_value={"home_quic": home}
        ),
        patch.object(PluginManager, "get_plugins_by_type", by_type),
    ):
        return names(list_plugins("--type", "iut", *options))


@pytest.mark.parametrize(
    "options",
    [
        ("--protocol", "QUIC"),
        ("--protocol", "quic"),
        ("--capability", "ZeroRTT"),
        ("--capability", "zerortt"),
    ],
)
def test_a_mixed_case_declared_name_matches_every_spelling(options):
    """A plugin declaring 'QUIC' or 'ZeroRTT' is found by any spelling of it."""
    assert list_with_one_mixed_case_plugin(*options) == {"home_quic"}


def test_json_names_each_plugins_loaded_class():
    """The JSON listing names the class discovery loaded for each plugin."""
    listed = {plugin["name"]: plugin for plugin in list_plugins()}

    assert listed["picoquic"]["class"] == (
        "panther.plugins.services.iut.quic.picoquic.picoquic.PicoquicServiceManager"
    )
    assert listed["docker_compose"]["class"] == (
        "panther.plugins.environments.network_environment.docker_compose."
        "docker_compose.DockerComposeEnvironment"
    )


def test_json_class_is_null_when_no_class_was_loaded():
    """A plugin whose class was never loaded lists its class as null."""
    with patch.object(PluginFactory, "preload_plugins"):
        listed = list_plugins()

    assert listed
    assert all(plugin["class"] is None for plugin in listed)


@pytest.mark.parametrize(
    "options", [("--protocol", "STRASSE"), ("--capability", "STRASSE")]
)
def test_a_declared_name_matches_its_case_folded_spelling(options):
    """A plugin declaring 'Straße' is found by STRASSE, which lower() misses."""
    assert list_with_one_mixed_case_plugin(
        *options, protocols=("Straße",), capabilities=("Straße",)
    ) == {"home_quic"}


@pytest.mark.parametrize(
    ("value", "shown"),
    [("zero rtt", "'zero rtt'"), ("0rtt;ls", "'0rtt;ls'"), ("0-rtt", "0-rtt")],
)
def test_the_no_match_line_quotes_each_value_for_a_shell(value, shown):
    """A value with a space or a shell character is quoted in the line."""
    assert f"No plugins match --capability {shown}" in run_list(
        "--format", "simple", "--capability", value
    )


def test_the_no_match_line_keeps_the_users_spelling():
    """The line names the values as typed, not case-folded."""
    assert "No plugins match --capability ZeroRTT-None --protocol QUIC-None" in (
        run_list(
            "--format",
            "table",
            "--capability",
            "ZeroRTT-None",
            "--protocol",
            "QUIC-None",
        )
    )


@pytest.mark.parametrize("output_format", ["table", "simple"])
def test_an_empty_registry_with_no_filter_prints_no_plugins_found(output_format):
    """With nothing discovered and no filter, the line is 'No plugins found'."""
    with patch.object(PluginManager, "get_plugins_by_type", return_value=[]):
        lines = run_list("--format", output_format)

    assert "No plugins found" in lines
    assert not any(line.startswith("No plugins match") for line in lines)


class MessageRecorder(logging.Handler):
    """Keep every message logged to the logger it is attached to."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def cli_messages_of(*options):
    """Run ``panther plugins list`` and return its lines and its CLI log messages."""
    recorder = MessageRecorder()
    cli_logger = LoggerFactory.get_logger("cli")
    cli_logger.addHandler(recorder)
    try:
        lines = run_list(*options)
    finally:
        cli_logger.removeHandler(recorder)
    return lines, recorder.messages


def test_an_empty_json_listing_still_logs_its_success_line():
    """An empty JSON listing prints [] and logs 'Plugin discovery completed'."""
    lines, messages = cli_messages_of(
        "--format", "json", "--type", "iut", "--capability", "0-rtt"
    )

    assert "[]" in lines
    assert "✅ Plugin discovery completed" in messages


def test_an_empty_table_listing_returns_before_the_success_line():
    """The table and simple formats stop at their no-match line."""
    lines, messages = cli_messages_of(
        "--format", "table", "--type", "iut", "--capability", "0-rtt"
    )

    assert "No plugins match --type iut --capability 0-rtt" in lines
    assert "✅ Plugin discovery completed" not in messages


REGISTERED_PROTOCOLS = {"quic", "bgp", "minip"}


def test_type_protocol_lists_each_registered_protocol():
    """--type protocol lists the @register_protocol registry, with its classes."""
    listed = {plugin["name"]: plugin for plugin in list_plugins("--type", "protocol")}

    assert REGISTERED_PROTOCOLS <= set(listed)
    assert {plugin["type"] for plugin in listed.values()} == {"protocol"}
    assert listed["quic"]["version"] == "rfc9000"
    assert listed["minip"]["version"] == "0.1.0"
    assert listed["quic"]["description"].startswith("QUIC transport protocol")
    assert listed["quic"]["class"] == (
        "panther.plugins.protocols.client_server.quic.quic.QUICProtocol"
    )


@pytest.mark.parametrize("output_format", ["table", "simple"])
def test_type_protocol_lists_the_protocols_in_table_and_simple(output_format):
    """The table and simple formats list the registered protocols too."""
    lines = run_list("--format", output_format, "--type", "protocol")

    for name in REGISTERED_PROTOCOLS:
        assert any(
            line.split()[:2] in ([name, "protocol"], [name, "(protocol)"])
            for line in lines
        ), name


def test_the_default_listing_still_lists_no_protocol():
    """The default listing (--type all) is unchanged: it holds no protocol."""
    listed = list_plugins()

    assert listed
    assert not REGISTERED_PROTOCOLS & names(listed)
    assert "protocol" not in {plugin["type"] for plugin in listed}


def test_filters_with_type_protocol_read_the_protocols_declarations():
    """--capability reads a protocol's capabilities; --protocol keeps its name."""
    assert names(list_plugins("--type", "protocol", "--capability", "0-RTT")) == {
        "quic"
    }
    assert names(list_plugins("--type", "protocol", "--protocol", "BGP")) == {"bgp"}


def test_the_listing_builds_under_a_temporary_home():
    """The listing's Docker builder keeps its image cache in the temporary HOME."""
    run_list("--format", "json")

    assert (Path.home() / ".panther").is_dir()
    cache_file = DockerBuilder.get_instance().image_cache.cache_file
    assert cache_file.parent == Path.home() / ".panther"
    assert not cache_file.is_relative_to(DEVELOPER_HOME / ".panther")


def test_a_cases_monkeypatch_undo_keeps_the_temporary_home_and_dead_docker(
    monkeypatch,
):
    """Undoing the case's own patches keeps the fixture's HOME and DOCKER_HOST."""
    home = Path.home()

    monkeypatch.undo()

    assert Path.home() == home != DEVELOPER_HOME
    assert os.environ.get("DOCKER_HOST") == DEAD_DOCKER_HOST


class TestACaseThatSetsItsOwnHomeLeavesHomeAsItFoundIt:
    """A case's own ``monkeypatch`` of HOME and DOCKER_HOST leaves both as found.

    The class fixture reads HOME and DOCKER_HOST before the case and its
    fixtures, and reads them again once the case is over: the case's own
    patches are undone first, then the fixture's, so neither keeps the
    temporary value of the case or of the fixture.
    """

    @pytest.fixture(scope="class", autouse=True)
    def home_and_docker_host_read_around_the_case(self):
        """Check HOME and DOCKER_HOST read as before the case once it is over."""
        names = ("HOME", "DOCKER_HOST")
        saved = {name: os.environ.get(name) for name in names}
        yield
        left = {name: os.environ.get(name) for name in names}
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        assert left == saved

    def test_a_case_points_home_and_docker_host_elsewhere(self, monkeypatch, tmp_path):
        """The case's own HOME and DOCKER_HOST hold while it runs."""
        monkeypatch.setenv("HOME", str(tmp_path / "case-home"))
        monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-case.sock")

        assert Path.home() == tmp_path / "case-home"


class TestACaseLeavesTheBuildVariablesAsItFoundThem:
    """A listing's Docker builder sets the build variables; the fixture puts them back.

    The class fixture unsets them first, so they are unset again after the case.
    It is set up before the case's own fixtures and torn down after them, so it
    reads the variables once the case is over.
    """

    @pytest.fixture(scope="class", autouse=True)
    def build_variables_unset(self):
        """Unset the build variables, and check they are unset after the case."""
        saved = {name: os.environ.pop(name, None) for name in BUILD_VARIABLES}
        yield
        left = {name: os.environ.get(name) for name in BUILD_VARIABLES}
        for name, value in saved.items():
            if value is not None:
                os.environ[name] = value
        assert left == dict.fromkeys(BUILD_VARIABLES)

    def test_a_listing_sets_the_build_variables_while_the_case_runs(self):
        """The listing builds a Docker builder, which sets all three."""
        run_list("--format", "json")

        assert {name: os.environ.get(name) for name in BUILD_VARIABLES} == {
            name: "1" for name in BUILD_VARIABLES
        }


class TestACasePutsBackTheBuildVariablesItFoundSet:
    """A build variable set before the case has its value again after it.

    The class fixture sets each build variable to "0" before the case and its
    fixtures, and reads them once the case is over.
    """

    @pytest.fixture(scope="class", autouse=True)
    def build_variables_set_to_zero(self):
        """Set the build variables to "0", and check they are "0" after the case."""
        saved = {name: os.environ.get(name) for name in BUILD_VARIABLES}
        os.environ.update(dict.fromkeys(BUILD_VARIABLES, "0"))
        yield
        left = {name: os.environ.get(name) for name in BUILD_VARIABLES}
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        assert left == dict.fromkeys(BUILD_VARIABLES, "0")

    def test_a_listing_sets_the_build_variables_over_the_values_found(self):
        """The listing's Docker builder sets all three to "1" while the case runs."""
        run_list("--format", "json")

        assert {name: os.environ.get(name) for name in BUILD_VARIABLES} == {
            name: "1" for name in BUILD_VARIABLES
        }
