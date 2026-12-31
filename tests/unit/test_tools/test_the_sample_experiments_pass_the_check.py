"""``panther config validate`` accepts the sample experiments PANTHER hands out.

The service tutorial writes a sample test beside the plugin it creates, and
``panther config schema --examples`` prints one. A new QUIC or MiniP
implementation gets a client that PANTHER ships; one of another protocol gets a
comment that says what to add, for BGP the Ivy tester, and passes once that is
there.

The plugins are written under a temporary HOME, as an installed PANTHER writes
them. Each step runs in a child Python, so what it imports, registers and caches
stays there; none has a Docker daemon to reach.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import panther

SERVICES = Path(panther.__file__).resolve().parent / "plugins" / "services"
IUT_ROOT = SERVICES / "iut"

needs_ivy_tester = pytest.mark.skipif(
    not (SERVICES / "testers" / "panther_ivy" / "config_schema.py").is_file(),
    reason="the panther_ivy submodule is not checked out",
)

#: The rule that refuses a test with one service.
TOO_FEW_SERVICES = "At least 2 services must be defined (found 1)"

#: The tutorial's answers for each new plugin: its kind, its name and, for an
#: implementation, its protocol. YAML reads a bare ``on`` as true and ``null``
#: as nothing.
ANSWERS = {
    "made_quic": ["1", "made_quic", "quic"],
    "made_minip": ["1", "made_minip", "minip"],
    "on": ["1", "on", "quic"],
    "made_bgp": ["1", "made_bgp", "bgp"],
    "made_own": ["1", "made_own", "null"],
    "made_tester": ["2", "made_tester"],
}

# argv[1] is the step, argv[2] its JSON argument. The last line printed is
# "RESULT " and the step's answer, in JSON.
CHILD = r"""
import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from click.testing import CliRunner

import panther
from panther.cli.core.main import cli

STEP, ARGUMENT = sys.argv[1], json.loads(sys.argv[2])

plugin_creator = importlib.import_module("panther.tools.plugins.plugin_creator")
mock.patch.object(plugin_creator, "is_development_mode", return_value=False).start()


def write(answers):
    "Run the service tutorial once for each plugin; return each plugin's folder."
    from panther.tools.plugins.services.tutorials.tutorial import (
        ServicePluginTutorial,
    )

    folders = {}
    for name, replies in answers.items():
        tutorial = ServicePluginTutorial()
        with mock.patch("builtins.input", side_effect=replies):
            assert tutorial.run() == 0
        folders[name] = str(tutorial.plugin_dir)
    return folders


def check(paths):
    "Run ``panther config validate`` on each file."
    answer = {}
    for name, path in paths.items():
        result = CliRunner().invoke(cli, ["config", "validate", "--config", path])
        answer[name] = {"exit": result.exit_code, "output": result.output}
    return answer


def example(_):
    "Return what ``panther config schema --examples`` prints."
    result = CliRunner().invoke(cli, ["config", "schema", "--examples"])
    assert result.exit_code == 0, result.output
    return result.output


def build(paths):
    "Build each service of each file as a test does; return the clients' commands."
    from panther.config.core.manager import ConfigurationManager
    from panther.core.observer.management.event_manager import EventManager

    config = ConfigurationManager()
    plugins = config.plugin_discovery
    plugins.discover_plugins(force_refresh=True)
    answer = {}
    for name, path in paths.items():
        global_config, experiment = config.load_full_config(path)
        [test] = experiment.tests
        built = {
            service_name: plugins.create_service_manager(
                protocol=service.protocol,
                implementation=service.implementation,
                implementation_dir=None,
                service_config_to_test=service,
                event_manager=EventManager(),
                global_config=global_config,
                experiment_context=SimpleNamespace(name="one"),
            )
            for service_name, service in test.services.items()
        }
        [client] = [service for service in built.values() if service.role == "client"]
        client.initialize_commands()
        answer[name] = {
            "services": {key: type(each).__name__ for key, each in built.items()},
            "commands": json.dumps(client.run_cmd, default=str),
        }
    return answer


def versions(protocols):
    "Return the default version that each shipped protocol registers."
    from panther.plugins.core.plugin_decorators import get_protocol_by_name

    for name in protocols:
        importlib.import_module(f"panther.plugins.protocols.client_server.{name}.{name}")
    return {name: get_protocol_by_name(name)["default_version"] for name in protocols}


steps = {
    "write": write,
    "check": check,
    "example": example,
    "build": build,
    "versions": versions,
}
answer = steps[STEP](ARGUMENT)
print("RESULT " + json.dumps({"panther": panther.__file__, "answer": answer}))
"""


def step_in_child(folder, step, argument):
    """Run one step in a child Python that has its own HOME and no Docker.

    Args:
        folder: The folder that holds the child's ``home``; the child runs in it.
        step: ``"write"``, ``"check"``, ``"example"``, ``"build"`` or
            ``"versions"``.
        argument: The step's argument, which JSON can hold.

    Returns:
        The step's answer.
    """
    tree = Path(panther.__file__).resolve().parents[1]
    completed = subprocess.run(
        [sys.executable, "-c", CHILD, step, json.dumps(argument)],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "HOME": str(folder / "home"),
            # The child must import this same PANTHER tree
            "PYTHONPATH": str(tree),
            "DOCKER_HOST": "unix:///nonexistent.sock",
        },
        cwd=folder,
        timeout=180,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    line = completed.stdout.splitlines()[-1]
    assert line.startswith("RESULT "), completed.stdout[-4000:]
    result = json.loads(line[len("RESULT ") :])
    assert Path(result["panther"]).resolve().parents[1] == tree
    return result["answer"]


def with_the_comment_added(text, service):
    """Take a sample's last commented service out of its comment.

    Args:
        text: The sample.
        service: The name of the service that the comment shows.

    Returns:
        The sample with that service in it.
    """
    head, lines = text.split(f"      # {service}:\n")
    return f"{head}      {service}:\n" + lines.replace("      # ", "      ")


@pytest.fixture(scope="module")
def samples(tmp_path_factory):
    """Write every plugin with the tutorial.

    Returns:
        The folder that holds the HOME, and the path of each plugin's sample.
    """
    folder = tmp_path_factory.mktemp("samples")
    (folder / "home").mkdir()
    folders = step_in_child(folder, "write", ANSWERS)
    plugins = (folder / "home" / ".panther" / "plugins").resolve()
    paths = {}
    for name, written in folders.items():
        assert plugins in Path(written).resolve().parents
        paths[name] = str(Path(written) / "test_config.yaml")
    return folder, paths


@pytest.fixture(scope="module")
def checked(samples):
    """Check every sample with ``panther config validate``, in one child."""
    folder, paths = samples
    return step_in_child(folder, "check", paths)


@pytest.mark.parametrize("name", ["made_quic", "made_minip", "on", "made_tester"])
def test_the_check_accepts_a_sample_with_a_shipped_partner(checked, name):
    """A new QUIC or MiniP implementation and a new tester have a partner."""
    assert checked[name]["exit"] == 0, checked[name]["output"]


def test_the_minip_sample_names_the_functional_version(samples):
    """Both services name it: ping_pong's other versions fail on purpose."""
    _, paths = samples

    [test] = yaml.safe_load(Path(paths["made_minip"]).read_text())["tests"]

    assert test["services"] == {
        "made_minip_server": {
            "implementation": {"name": "made_minip", "type": "iut"},
            "protocol": {"name": "minip", "version": "functional", "role": "server"},
        },
        "ping_pong_client": {
            "implementation": {"name": "ping_pong", "type": "iut"},
            "protocol": {
                "name": "minip",
                "version": "functional",
                "role": "client",
                "target": "made_minip_server",
            },
        },
    }


def test_the_services_of_an_implementations_sample_can_be_built(samples):
    """PANTHER builds the new server and its client, which names the server.

    The QUIC client does what the sample's comment says: it connects to port
    4443 and offers hq-interop, unless the service has the setting it names.
    """
    folder, paths = samples
    names = ["made_quic", "made_minip"]
    text = Path(paths["made_quic"]).read_text()
    assert "# The client connects to port 4443 and offers the ALPN hq-interop" in text
    [setting] = re.findall(
        r"# (\w+: \w+) in this service makes it offer h3 instead\.", text
    )
    h3 = folder / "made_quic_h3.yaml"
    h3.write_text(
        text.replace(
            "      aioquic_client:\n", f"      aioquic_client:\n        {setting}\n"
        )
    )

    built = step_in_child(
        folder, "build", {"h3": str(h3), **{name: paths[name] for name in names}}
    )

    assert "made_quic_server:4443" in built["made_quic"]["commands"]
    assert "--legacy-http" in built["made_quic"]["commands"]
    assert "--legacy-http" not in built["h3"]["commands"]

    assert built["made_quic"]["services"] == {
        "made_quic_server": "MadeQuicServiceManager",
        "aioquic_client": "AioquicServiceManager",
    }
    assert built["made_minip"]["services"] == {
        "made_minip_server": "MadeMinipServiceManager",
        "ping_pong_client": "PingPongServiceManager",
    }
    for name in names:
        assert f"{name}_server" in built[name]["commands"]


def test_a_protocol_in_capitals_gets_the_same_client(samples):
    """QUIC and MiniP, which the tutorial's ``--protocol`` takes, have a client."""
    from panther.tools.plugins.services.tutorials.tutorial import ServicePluginTutorial

    folder, _ = samples
    paths = {}
    for name, protocol in (("made_quic", "QUIC"), ("made_minip", "MiniP")):
        tutorial = ServicePluginTutorial()
        tutorial.plugin_name, tutorial.plugin_type = name, "iut"
        tutorial.protocol = protocol
        path = folder / f"{name}_capitals.yaml"
        path.write_text(tutorial.generate_test_config())
        paths[name] = str(path)

    checked = step_in_child(folder, "check", paths)
    for name in paths:
        assert checked[name]["exit"] == 0, checked[name]["output"]
    built = step_in_child(folder, "build", paths)
    assert "aioquic_client" in built["made_quic"]["services"]
    assert "ping_pong_client" in built["made_minip"]["services"]


def test_the_bgp_tester_gets_the_name_of_its_own_folder():
    """The Ivy tester looks for bgp, also where the new server's folder is BGP."""
    from panther.tools.plugins.services.tutorials.tutorial import ServicePluginTutorial

    tutorial = ServicePluginTutorial()
    tutorial.plugin_name, tutorial.plugin_type = "made_bgp", "iut"
    tutorial.protocol = "BGP"
    text = with_the_comment_added(tutorial.generate_test_config(), "panther_ivy_tester")

    [test] = yaml.safe_load(text)["tests"]

    assert {
        service: entry["protocol"]["name"]
        for service, entry in test["services"].items()
    } == {"made_bgp_server": "BGP", "panther_ivy_tester": "bgp"}


@pytest.mark.parametrize("name", ["made_bgp", "made_own"])
def test_a_sample_without_a_shipped_client_says_what_to_add(samples, checked, name):
    """The check refuses the server alone, and the sample's comment says so."""
    _, paths = samples
    text = Path(paths[name]).read_text()

    assert checked[name]["exit"] == 1
    assert TOO_FEW_SERVICES in checked[name]["output"]
    assert "panther config validate refuses a test with one service" in text
    assert "implementation (type iut) that PANTHER ships has settings for" in text


def test_a_sample_passes_with_the_client_its_comment_shows(samples):
    """For a protocol of the user's own: here the new plugin is its own client."""
    folder, paths = samples
    text = Path(paths["made_own"]).read_text()
    completed = folder / "made_own_completed.yaml"
    completed.write_text(
        with_the_comment_added(text, "my_client").replace(
            "my_client_plugin", "made_own"
        )
    )

    [test] = yaml.safe_load(completed.read_text())["tests"]
    assert test["services"]["made_own_server"]["protocol"] == {
        "name": "null",
        "role": "server",
    }
    assert test["services"]["my_client"]["protocol"] == {
        "name": "null",
        "role": "client",
        "target": "made_own_server",
    }
    again = step_in_child(folder, "check", {"made_own": str(completed)})
    assert again["made_own"]["exit"] == 0, again["made_own"]["output"]


def test_the_bgp_samples_comment_shows_the_shipped_tester(samples):
    """It is the tester of the experiment it names, with that test's wait."""
    _, paths = samples
    text = Path(paths["made_bgp"]).read_text()

    [test] = yaml.safe_load(with_the_comment_added(text, "panther_ivy_tester"))["tests"]
    server = test["services"]["made_bgp_server"]
    tester = test["services"]["panther_ivy_tester"]
    assert server["protocol"] == {"name": "bgp", "version": "rfc4271", "role": "server"}
    assert tester["protocol"].pop("target") == "made_bgp_server"

    [experiments] = re.findall(r"# (experiment-config/\S+\.yaml)\n", text)
    shipped = yaml.safe_load((SERVICES.parents[2] / experiments).read_text())
    [(wait, same)] = [
        (each["steps"]["wait"], service)
        for each in shipped["tests"]
        for service in each["services"].values()
        if service["implementation"].get("test") == tester["implementation"]["test"]
    ]
    assert tester["implementation"]["z3_source"] == "pip"
    assert tester["implementation"].items() <= same["implementation"].items()
    assert same["protocol"].pop("target")
    assert tester["protocol"] == same["protocol"]
    assert f"steps: {{ wait: {wait} }}" in text
    assert "may not be installed" in " ".join(text.replace("#", " ").split())


@needs_ivy_tester
def test_the_bgp_sample_passes_with_the_tester_its_comment_shows(samples):
    """The check accepts the new server and the Ivy tester."""
    folder, paths = samples
    text = Path(paths["made_bgp"]).read_text()
    completed = folder / "made_bgp_completed.yaml"
    completed.write_text(with_the_comment_added(text, "panther_ivy_tester"))

    again = step_in_child(folder, "check", {"made_bgp": str(completed)})

    assert again["made_bgp"]["exit"] == 0, again["made_bgp"]["output"]


def test_the_samples_name_each_protocols_default_version(tmp_path):
    """The version of each shipped client or tester is the registered default."""
    from panther.tools.plugins.services.tutorials.tutorial import (
        SHIPPED_CLIENTS,
        SHIPPED_TESTERS,
    )

    (tmp_path / "home").mkdir()
    named = {protocol: row[1] for protocol, row in SHIPPED_CLIENTS.items()}
    named.update({protocol: row[2] for protocol, row in SHIPPED_TESTERS.items()})

    assert step_in_child(tmp_path, "versions", sorted(named)) == named


def test_the_shipped_clients_are_the_protocols_with_client_settings():
    """The table names every protocol whose implementations have a client block.

    So the comment, which says that PANTHER ships none, is true of the others,
    and each client's version config for the version the sample names has one.
    """
    from panther.tools.plugins.services.tutorials.tutorial import SHIPPED_CLIENTS

    with_a_client = {
        path.relative_to(IUT_ROOT).parts[0]
        for path in IUT_ROOT.glob("*/*/version_configs/*.yaml")
        if yaml.safe_load(path.read_text()).get("client")
    }

    assert set(SHIPPED_CLIENTS) == with_a_client
    for protocol, (client, version, _) in SHIPPED_CLIENTS.items():
        config = IUT_ROOT / protocol / client / "version_configs" / f"{version}.yaml"
        assert yaml.safe_load(config.read_text())["client"]


def test_the_check_accepts_the_schema_commands_example(tmp_path):
    """The experiment ``panther config schema --examples`` prints passes."""
    (tmp_path / "home").mkdir()
    printed = step_in_child(tmp_path, "example", None)
    example = tmp_path / "example.yaml"
    # The example starts on the line after its heading, which may be coloured
    example.write_text(printed.split("(from model defaults):")[1].partition("\n")[2])

    checked = step_in_child(tmp_path, "check", {"example": str(example)})

    assert checked["example"]["exit"] == 0, checked["example"]["output"]
