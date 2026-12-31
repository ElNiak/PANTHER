"""The plugin manager holds the event manager and the experiment of its last caller.

The manager is one per process and outlives a run, so the next run hands it an
event manager and an experiment of its own. The Docker builder writes its build
logs into the folder of the experiment, or of the test, that the manager holds:
each test's logs must lie in that test's own folder, in the first run of a
process and in the next one.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import panther
import panther.plugins.plugin_manager as plugin_manager_module
from panther.plugins.plugin_manager import PluginManager

CONFIG = """logging:
  level: INFO
paths:
  output_dir: {output}
tests:
"""
TEST = """  - name: {name}
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
"""

# argv[1] is the experiment configuration. Two runs in one process set up and
# prepare the services of each test; the image build only records its log's path.
CHILD = """
import json
import sys
from pathlib import Path

import panther
from panther.config import ConfigurationManager
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.experiment_manager import ExperimentManager

logs = []


def record_build(self, impl_name, *args, **kwargs):
    logs.append(self._get_build_log_path(f"{impl_name}:latest"))
    return f"{impl_name}:latest"


DockerBuilder.build_image = record_build
DockerBuilder.is_docker_available = lambda self: True
DockerBuilder.image_exists = lambda self, tag: False

cases = []
global_config, experiment = ConfigurationManager().load_full_config(sys.argv[1])
for run_name in ("first", "second"):
    run = ExperimentManager(global_config, experiment_name=run_name)
    run.initialize_experiments(experiment)
    for case in run.test_cases:
        logs.clear()
        case.setup_services()
        case.prepare_services()
        cases.append(
            {
                "test_folder": str(case.test_experiment_dir),
                "log_folders": sorted({str(Path(log).parent) for log in logs}),
            }
        )
    run.cleanup()
print("RESULT " + json.dumps({"panther": panther.__file__, "cases": cases}))
"""


@pytest.fixture
def fresh_plugin_manager(monkeypatch):
    """Give the case a plugin manager of its own, with no Docker daemon to reach."""
    monkeypatch.setattr(plugin_manager_module, "DockerBuilder", MagicMock())
    PluginManager.reset_singleton()
    yield
    PluginManager.reset_singleton()


def test_a_later_callers_event_manager_and_experiment_are_held(
    fresh_plugin_manager, tmp_path
):
    """The manager and the parts it built both take the later caller's two."""
    first_events, second_events = MagicMock(), MagicMock()
    first_run, second_run = MagicMock(), MagicMock()
    manager = PluginManager(
        plugin_directories=[str(tmp_path)],
        event_manager=first_events,
        experiment_context=first_run,
    )

    PluginManager(event_manager=second_events, experiment_context=second_run)

    assert manager.event_manager is second_events
    assert manager.plugin_factory.event_manager is second_events
    assert manager.plugin_event_emitter.event_manager is second_events
    assert manager.experiment_context is second_run
    manager.docker_builder.set_experiment_context.assert_called_once_with(second_run)


def test_a_caller_that_names_neither_changes_neither(fresh_plugin_manager, tmp_path):
    """A construction with no arguments keeps the event manager and experiment."""
    events, run = MagicMock(), MagicMock()
    manager = PluginManager(
        plugin_directories=[str(tmp_path)],
        event_manager=events,
        experiment_context=run,
    )

    PluginManager()

    assert manager.event_manager is events
    assert manager.plugin_factory.event_manager is events
    assert manager.experiment_context is run


def test_each_tests_build_logs_lie_in_its_own_folder(tmp_path):
    """Two runs of two tests in one process write four folders of build logs.

    The runs are made in a child Python, so the singletons they build and the
    logging they set up stay in it.
    """
    config = tmp_path / "experiment.yaml"
    config.write_text(
        CONFIG.format(output=tmp_path / "outputs")
        + TEST.format(name="one")
        + TEST.format(name="two")
    )
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["DOCKER_HOST"] = "unix:///nonexistent-panther-test.sock"
    # The child must import this same PANTHER tree, not an editable install.
    env["PYTHONPATH"] = str(Path(panther.__file__).resolve().parents[1])

    completed = subprocess.run(
        [sys.executable, "-c", CHILD, str(config)],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=180,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr[-4000:]
    (line,) = [
        out for out in completed.stdout.splitlines() if out.startswith("RESULT ")
    ]
    result = json.loads(line[len("RESULT ") :])
    assert Path(result["panther"]).resolve() == Path(panther.__file__).resolve()
    cases = result["cases"]
    assert len({case["test_folder"] for case in cases}) == 4
    assert [case["log_folders"] for case in cases] == [
        [str(Path(case["test_folder"]) / "docker_builds")] for case in cases
    ]
