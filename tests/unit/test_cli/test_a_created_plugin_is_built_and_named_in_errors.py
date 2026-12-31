"""An experiment can name a plugin that ``panther create plugin`` writes.

A service or an environment of each kind is written, each under three names: a
plain one, one with an underscore and one with a digit inside a word. Plugin
discovery finds each, and the plugin manager builds its class from an experiment
file that names it, with what PANTHER gives it. A service has the role that file
gives, and an IUT its version too; a tester finds the version in its protocol.
Every method that is left for the plugin's author raises an error that names the
class, the method and the file, and ``panther run`` fails the test with the first
of these errors it meets.

The plugins are written under a temporary HOME, as an installed PANTHER writes
them. Each step runs in a child Python, so what it imports, registers and caches
stays there; no child calls the real ``docker``, and the runs build no image.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import panther

# argv[1] is the step, argv[2] its JSON argument. The last line printed is
# "RESULT " and the step's answer, in JSON.
CHILD = r"""
import importlib
import inspect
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


def raised(call):
    "Return the type and the text of what a call raises, or None."
    try:
        call()
    except Exception as error:
        return f"{type(error).__name__}: {error}"
    return None


def create(plugins):
    "Write each plugin with the command."
    answer = {}
    for name, (plugin_type, *options) in plugins.items():
        result = CliRunner().invoke(
            cli,
            ["create", "plugin", plugin_type, name, *options, "--production-mode"],
        )
        answer[name] = {"exit": result.exit_code, "output": result.output}
    return answer


def build(experiments):
    "Build each plugin as a test does, then call what its author has to write."
    from panther.config.core.manager import ConfigurationManager
    from panther.core.events.service.events import ServiceStartedEvent
    from panther.core.observer.management.event_manager import EventManager
    from panther.plugins.environments.execution_environment import (
        execution_environment_interface,
    )
    from panther.plugins.environments.network_environment import (
        network_environment_interface,
    )

    interfaces = {
        "network_environment": network_environment_interface.INetworkEnvironment,
        "execution_environment": (
            execution_environment_interface.IExecutionEnvironment
        ),
    }
    service_methods = {
        "iut": ["generate_run_command"],
        "tester": [
            "generate_run_command",
            "analyze_outputs",
            "get_test_results",
            "_do_run_tests",
        ],
    }
    config = ConfigurationManager()
    plugins = config.plugin_discovery
    found = plugins.discover_plugins(force_refresh=True)
    events = EventManager()

    def build_one(name, kind, path):
        meta = found.get(name)
        answer = {
            "found": meta and str(getattr(meta.type, "value", meta.type)),
            "registered": meta and meta.description,
        }
        global_config, experiment = config.load_full_config(path)
        [test] = experiment.tests
        test_case = SimpleNamespace(name="one")
        try:
            if kind in service_methods:
                service = test.services["named"]
                built = plugins.create_service_manager(
                    protocol=service.protocol,
                    implementation=service.implementation,
                    implementation_dir=None,
                    service_config_to_test=service,
                    event_manager=events,
                    global_config=global_config,
                    experiment_context=test_case,
                )
            else:
                built = plugins.create_environment_manager(
                    environment=name,
                    test_config=test,
                    environment_dir=Path.cwd(),
                    output_dir=Path.cwd() / "env_output",
                    event_manager=events,
                )
        except Exception as error:
            return {**answer, "error": f"{type(error).__name__}: {error}"}
        event = ServiceStartedEvent(service_id="a_service", service_name="a_service")
        answer.update(
            {
                "class": type(built).__name__,
                "name": built.name,
                "events": built.event_manager is events,
                "file": inspect.getfile(type(built)),
                "description": built.description,
                "docs": [type(built).__doc__, type(built).__init__.__doc__],
                "event": raised(lambda: built.handle_event(event)),
            }
        )
        if kind in service_methods:
            answer.update(
                implementation=built.implementation_name,
                role=built.role,
                server=built.is_server(),
                version=[built.service_protocol.version, built.protocol_version],
                command=raised(built.initialize_commands),
                given=[
                    built.global_config is global_config,
                    built.test_case is test_case,
                ],
            )
            calls = {method: {} for method in service_methods[kind]}
        else:
            answer.update(
                output_dir=str(built.output_dir),
                types=[
                    built.env_type,
                    built.env_sub_type,
                    getattr(built.env_config_to_test, "type", None),
                ],
                platform=[
                    built.target_platform,
                    plugins.docker_builder.get_target_platform(),
                ],
            )
            interface = interfaces[kind]
            calls = {
                method: {
                    parameter: None
                    for parameter in inspect.signature(
                        getattr(interface, method)
                    ).parameters
                    if parameter != "self"
                }
                for method in interface.__abstractmethods__ - {"handle_event"}
            }
        if kind == "tester":
            outputs = {"trace": {"strace": "/logs/trace.out"}}
            built.set_collected_outputs(outputs)
            answer["kept"] = built.collected_outputs == outputs
        answer["unwritten"] = {
            method: raised(lambda: getattr(built, method)(**arguments))
            for method, arguments in calls.items()
        }
        return answer

    return {label: build_one(*given) for label, given in experiments.items()}


def run(path):
    "Run an experiment without building the images of its services."
    from panther.core.docker_builder.plugin_mixin import service_manager_docker_mixin

    with mock.patch.object(
        service_manager_docker_mixin.ServiceManagerDockerMixin, "prepare"
    ):
        result = CliRunner().invoke(cli, ["run", "--config", path])
    return {"exit": result.exit_code, "output": result.output[-4000:]}


answer = {"create": create, "build": build, "run": run}[STEP](ARGUMENT)
print("RESULT " + json.dumps({"panther": panther.__file__, "answer": answer}))
"""

#: The arguments of ``panther create plugin`` for each kind, without the name,
#: and the folder its plugins land in under the plugin root.
KINDS = {
    "iut": (
        ["service", "--kind", "iut", "--protocol", "quic"],
        "services/iut/quic",
    ),
    "tester": (["service", "--kind", "tester"], "services/testers"),
    "network_environment": (
        ["environment", "--kind", "network_environment"],
        "environments/network_environment",
    ),
    "execution_environment": (
        ["environment", "--kind", "execution_environment"],
        "environments/execution_environment",
    ),
}

#: Each plugin's name, its kind and the class PANTHER looks for. A digit starts
#: a new capital in a service's class, and not in an environment's.
PLUGINS = [
    ("madeiut", "iut", "MadeiutServiceManager"),
    ("made_iut", "iut", "MadeIutServiceManager"),
    ("h3xiut", "iut", "H3XiutServiceManager"),
    ("madetester", "tester", "MadetesterServiceManager"),
    ("made_tester", "tester", "MadeTesterServiceManager"),
    ("h3xtester", "tester", "H3XtesterServiceManager"),
    ("madenet", "network_environment", "MadenetEnvironment"),
    ("made_net", "network_environment", "MadeNetEnvironment"),
    ("h3xnet", "network_environment", "H3xnetEnvironment"),
    ("madeexec", "execution_environment", "MadeexecEnvironment"),
    ("made_exec", "execution_environment", "MadeExecEnvironment"),
    ("h3xexec", "execution_environment", "H3xexecEnvironment"),
]

KIND_OF = {name: kind for name, kind, _ in PLUGINS}

#: What the class's docstring says a test calls, and what the constructor's
#: says of the type it is given, for each kind. The other kinds' texts are not
#: there.
TEXTS = {
    "iut": (
        "A test calls generate_run_command, the one method left to write.",
        'Type of the service ("iut")',
    ),
    "tester": (
        "A test calls generate_run_command, set_collected_outputs and\n"
        "    analyze_outputs, which decides whether it passed.",
        'Type of the service ("testers")',
    ),
    "network_environment": (
        "A test calls initialize, setup_environment, run and teardown_environment",
        'Type of the environment ("network_environment")',
    ),
    "execution_environment": (
        "The test's network environment calls setup_environment",
        'Type of the environment ("execution_environment")',
    ),
}

#: What the file of each kind tells its author, whatever the line breaks. A text
#: is in the files of the kinds that list it, and of no other.
ADVICE = {
    "tester": (
        "for get_test_results and _do_run_tests too, but no test calls them.",
        "experiment names is self.service_protocol.version",
        'self.protocol_version is always "default".',
    ),
    "network_environment": (
        "bool: True, which PANTHER does not read",
        "First give its arguments by name, all but timestamp, to "
        "self.update_environment. Then call self.setup_execution_plugins(timestamp)",
        "or, when this environment cannot apply them, "
        "self.refuse_execution_environments(), which stops a test that declares one.",
    ),
    "execution_environment": (
        "bool: True, which PANTHER does not read",
        "A test calls teardown_environment at its end; PANTHER's default does "
        "nothing: override it to release what setup_environment set up.",
        "but no run calls initialize, update_environment, _do_deploy_services or "
        "_do_teardown_environment.",
        "docker_compose calls this method once for each service, with that one",
    ),
}

#: The second experiment file of a tester, which names no version.
WITHOUT_A_VERSION = "made_tester_without_a_version"

#: The first method ``panther run`` calls that the plugin's author has to write.
FIRST_CALLED = [
    ("made_iut", "MadeIutServiceManager.generate_run_command"),
    ("made_tester", "MadeTesterServiceManager.generate_run_command"),
    ("made_net", "MadeNetEnvironment.initialize"),
    ("made_exec", "MadeExecEnvironment.setup_environment"),
]


def experiment_naming(name, kind, version="rfc9000"):
    """Return an experiment whose one test names a plugin.

    An environment is named in the entry of its own kind. An IUT and a tester
    are each named as the server. A plugin that ships no version file runs any
    version, or none.

    Args:
        name: The plugin's name.
        kind: The plugin's kind.
        version: The version of the server's protocol; None names none.

    Returns:
        The experiment, as PANTHER reads it from a file.
    """
    server = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {"name": "quic", "version": version, "role": "server"},
    }
    if version is None:
        del server["protocol"]["version"]
    if kind == "iut":
        server["implementation"]["name"] = name
    elif kind == "tester":
        server["implementation"] = {"name": name, "type": "testers"}
    client = {
        "implementation": {"name": "picoquic", "type": "iut"},
        "protocol": {
            "name": "quic",
            "version": "rfc9000",
            "role": "client",
            "target": "named",
        },
    }
    test = {
        "name": "one",
        "network_environment": {"type": "docker_compose"},
        "services": {"named": server, "client": client},
    }
    if kind == "network_environment":
        test["network_environment"] = {"type": name}
    elif kind == "execution_environment":
        test["execution_environment"] = [{"type": name}]
    return {"tests": [test]}


def step_in_child(folder, step, argument, cwd=None):
    """Run one step in a child Python that has its own HOME and no Docker.

    Args:
        folder: The folder that holds the child's ``home`` and its ``bin``,
            whose ``docker`` comes first on the PATH.
        step: ``"create"``, ``"build"`` or ``"run"``.
        argument: The step's argument, which JSON can hold.
        cwd: The folder the child runs in, where a run writes its outputs;
            ``folder`` when not given.

    Returns:
        The step's answer.
    """
    tree = Path(panther.__file__).resolve().parents[1]
    path = [str(folder / "bin"), os.environ.get("PATH", os.defpath)]
    completed = subprocess.run(
        [sys.executable, "-c", CHILD, step, json.dumps(argument)],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "HOME": str(folder / "home"),
            # The child must import this same PANTHER tree
            "PYTHONPATH": str(tree),
            "PATH": os.pathsep.join(path),
            "DOCKER_HOST": "unix:///nonexistent.sock",
        },
        cwd=cwd or folder,
        timeout=180,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    line = completed.stdout.splitlines()[-1]
    assert line.startswith("RESULT "), completed.stdout[-4000:]
    result = json.loads(line[len("RESULT ") :])
    assert Path(result["panther"]).resolve().parents[1] == tree
    return result["answer"]


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    """Write every plugin with the command, and an experiment file for each.

    A run that is not stopped by an unwritten method goes on to call the
    ``docker`` program, so one that only fails stands in for it.

    Returns:
        The folder that holds the HOME, and an experiment ``<name>.yaml`` for
        each plugin, with a second one for a tester (``WITHOUT_A_VERSION``).
    """
    folder = tmp_path_factory.mktemp("made")
    (folder / "home").mkdir()
    docker = folder / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text("#!/bin/sh\nexit 1\n")
    docker.chmod(0o755)
    created = step_in_child(
        folder, "create", {name: KINDS[kind][0] for name, kind, _ in PLUGINS}
    )
    failed = {name: did for name, did in created.items() if did["exit"] != 0}
    assert failed == {}
    experiments = {name: experiment_naming(name, kind) for name, kind, _ in PLUGINS}
    experiments[WITHOUT_A_VERSION] = experiment_naming("made_tester", "tester", None)
    for label, experiment in experiments.items():
        # JSON is YAML too
        (folder / f"{label}.yaml").write_text(json.dumps(experiment))
    return folder


@pytest.fixture(scope="module")
def built(made):
    """Build every plugin from its experiment file, in one child.

    Returns:
        What the child saw of each plugin, by its file's name.
    """
    experiments = {
        name: [name, kind, str(made / f"{name}.yaml")] for name, kind, _ in PLUGINS
    }
    without = str(made / f"{WITHOUT_A_VERSION}.yaml")
    experiments[WITHOUT_A_VERSION] = ["made_tester", "tester", without]
    return step_in_child(made, "build", experiments)


@pytest.mark.parametrize(
    ("name", "kind", "class_name"), PLUGINS, ids=[name for name, _, _ in PLUGINS]
)
def test_an_experiment_builds_a_created_plugin(made, built, name, kind, class_name):
    """The plugin manager builds the class the command wrote, and it says so."""
    seen = built[name]

    assert seen["found"] == kind
    assert seen.get("error") is None
    assert (seen["class"], seen["name"]) == (class_name, name)
    assert seen["events"] is True
    folder = made / "home" / ".panther" / "plugins" / KINDS[kind][1] / name
    assert Path(seen["file"]).resolve() == (folder / f"{name}.py").resolve()
    # No event is an error: the plugin's author may leave handle_event as it is
    assert seen["event"] is None
    assert seen["unwritten"]
    assert seen["unwritten"] == {
        method: f"NotImplementedError: {class_name}.{method} is not implemented "
        f"yet: write it in {name}.py"
        for method in seen["unwritten"]
    }


@pytest.mark.parametrize("name", ["made_net", "made_exec"])
def test_a_created_environment_has_what_the_plugin_manager_gives_it(made, built, name):
    """Its output folder, both of its types, its configuration and its platform."""
    seen = built[name]

    assert seen.get("error") is None
    assert Path(seen["output_dir"]).resolve() == (made / "env_output").resolve()
    assert seen["types"] == [KIND_OF[name], name, name]
    given, wanted = seen["platform"]
    assert wanted
    assert given == wanted


@pytest.mark.parametrize("name", ["made_iut", "made_tester", "made_net", "made_exec"])
def test_a_created_class_describes_its_own_kind(built, name):
    """The texts that differ by kind are the ones of the plugin's kind."""
    seen = built[name]
    kind = KIND_OF[name]

    assert seen.get("error") is None
    of_class, of_constructor = seen["docs"]
    assert [each for each, texts in TEXTS.items() if texts[0] in of_class] == [kind]
    assert [each for each, texts in TEXTS.items() if texts[1] in of_constructor] == [
        kind
    ]
    source = " ".join(Path(seen["file"]).read_text().split())
    advised = {text for texts in ADVICE.values() for text in texts if text in source}
    assert advised == set(ADVICE.get(kind, ()))
    noun = "environment" if kind.endswith("_environment") else "service"
    description = f"{name} {noun} plugin"
    assert (seen["registered"], seen["description"]) == (description, description)


@pytest.mark.parametrize(
    ("label", "name", "version"),
    [
        ("made_iut", "made_iut", ["rfc9000", "rfc9000"]),
        ("made_tester", "made_tester", ["rfc9000", "default"]),
        (WITHOUT_A_VERSION, "made_tester", [None, "default"]),
    ],
    ids=["iut", "tester", "tester-without-a-version"],
)
def test_a_created_service_has_its_role_and_an_iut_its_version_too(
    built, label, name, version
):
    """The service is the server the experiment names, not the default client.

    The version is read in the service's protocol, which has the experiment's,
    then in the manager's ``protocol_version``, which only an IUT sets. The
    service also holds the global configuration and the test it was given.
    """
    seen = built[label]

    assert seen.get("error") is None
    assert seen["implementation"] == name
    assert (seen["role"], seen["server"]) == ("server", True)
    assert seen["version"] == version
    assert seen["given"] == [True, True]
    assert "generate_run_command is not implemented" in seen["command"]


def test_a_created_tester_keeps_the_outputs_it_is_given(built):
    """The outputs PANTHER collected are there for ``analyze_outputs`` to read."""
    seen = built["made_tester"]

    assert seen.get("error") is None
    assert seen["kept"] is True


@pytest.mark.parametrize(
    ("name", "method"), FIRST_CALLED, ids=[name for name, _ in FIRST_CALLED]
)
def test_a_run_fails_with_the_method_still_to_write(made, name, method):
    """``panther run`` exits 1, and the test's failure reason names the method."""
    folder = made / f"run_{name}"
    folder.mkdir()

    ran = step_in_child(made, "run", str(made / f"{name}.yaml"), cwd=folder)

    assert ran["exit"] == 1, ran["output"]
    [results] = folder.glob("outputs/*/test_results_*.json")
    reasons = [
        test["data"]["failure_reason"]
        for test in json.loads(results.read_text())["results"]
    ]
    assert len(reasons) == 1
    assert f"{method} is not implemented yet: write it in {name}.py" in reasons[0]
