"""The Quick Start guide shows the shipped example and the files its run writes.

QUICK_START.md prints a configuration, tells the reader to run
quic_demo_quickstart.yaml, and draws the output tree. The printed configuration
holds the values of that file. In the tree, each test's folder has the name the
test case gives it, and holds, per service, the main command's output and the
files of one execution environment, and nothing else. Docker Compose mounts
each service's folder under the test's logs folder at that container's
/app/logs.

Three parts are assumed here, not read from the code: the number before a test's
name is its position in the file, from 0; the folder that holds the service
folders is called logs; and a service without output redirections of its own
gets stdout.log and stderr.log in the entrypoint's runtime folder.
"""

import re
from pathlib import Path, PurePosixPath
from unittest.mock import MagicMock

import pytest
import yaml
from jinja2 import Environment

from panther.config import ConfigurationManager
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.base.test_case_base import TestCaseBase
from panther.plugins.environments.execution_environment.gperf_cpu.config_schema import (
    GperfCpuConfig,
)
from panther.plugins.environments.execution_environment.gperf_cpu.gperf_cpu import (
    GperfCpuEnvironment,
)
from panther.plugins.environments.execution_environment.strace.config_schema import (
    StraceConfig,
)
from panther.plugins.environments.execution_environment.strace.strace import (
    StraceEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose import (
    docker_compose,
)
from panther.plugins.services.iut.quic.picoquic.picoquic import PicoquicServiceManager

REPOSITORY = Path(__file__).resolve().parents[3]
SHIPPED_EXAMPLE = (
    REPOSITORY
    / "experiment-config"
    / "protocols"
    / "quic"
    / "quic_demo_quickstart.yaml"
)
TEMPLATES = Path(docker_compose.__file__).parent / "templates"
COMPOSE_TEMPLATE = TEMPLATES / "docker-compose.yml.jinja"
ENTRYPOINT_TEMPLATE = TEMPLATES / "entrypoint.sh.jinja"
IVY_TESTER = REPOSITORY / "panther" / "plugins" / "services" / "testers" / "panther_ivy"
needs_ivy_tester = pytest.mark.skipif(
    not (IVY_TESTER / "panther_ivy.py").is_file(),
    reason="the panther_ivy submodule is not checked out",
)
TREE_ENTRY = re.compile(r"([│ ]*)[├└]── (\S+)")


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Give the test its own home, where loading a configuration makes ~/.panther."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


class _NoOpCase(TestCaseBase):
    """A test case that does nothing, built only for its folder's name."""

    def run(self):
        """Run nothing."""

    def deploy_services(self):
        """Deploy nothing."""

    def execute_steps(self):
        """Execute nothing."""

    def validate_assertions(self):
        """Validate nothing."""


def _guide_block(language):
    """Return the text of the guide's first unindented fenced block.

    Args:
        language: The word after the opening fence, such as "yaml".

    Returns:
        The block's text, without its fences.
    """
    guide = (REPOSITORY / "QUICK_START.md").read_text(encoding="utf-8")
    return re.search(rf"^```{language}\n(.*?)^```", guide, re.S | re.M).group(1)


def _tree_paths():
    """Return each entry of the guide's output tree as its path in the run's folder."""
    paths, parents = [], []
    for line in _guide_block("text").splitlines():
        entry = TREE_ENTRY.match(line)
        if entry is None:
            continue
        depth = len(entry.group(1)) // 4
        parents[depth:] = [entry.group(2).rstrip("/")]
        if depth:
            paths.append("/".join(parents[1:]))
    return paths


def _test_folder(test, settings, run_folder, index):
    """Return the name of a test's folder, and leave no log handler open."""
    case = _NoOpCase(test, settings, None, run_folder, test_index=index)
    for handler in list(case.logger.handlers):
        case.logger.removeHandler(handler)
        handler.close()
    return case.test_name


def _manager_class(implementation):
    """Return an implementation's manager class.

    The Ivy tester's is imported here, as its submodule may be absent.
    """
    if implementation == "picoquic":
        return PicoquicServiceManager
    assert implementation == "panther_ivy"
    from panther.plugins.services.testers.panther_ivy.panther_ivy import (
        PantherIvyServiceManager,
    )

    return PantherIvyServiceManager


def _build_manager(service):
    """Build a service's manager with the arguments the plugin factory passes."""
    manager = _manager_class(service.implementation.name)(
        service_config_to_test=service,
        service_type=service.implementation.type,
        protocol=service.protocol,
        implementation_name=service.implementation.name,
        event_manager=None,
        emitter_registry=None,
        global_config=None,
        test_case=None,
    )
    manager.run_cmd = {"pre_run_cmds": [], "post_run_cmds": []}
    return manager


def _mounted_folder(manager):
    """Return where in the test's folder Compose keeps a service's /app/logs.

    The template gives the service's folder; the name logs above it is assumed.
    """
    [mount] = [
        line
        for line in COMPOSE_TEMPLATE.read_text(encoding="utf-8").splitlines()
        if line.endswith(":/app/logs/")
    ]
    jinja = Environment()
    jinja.filters["realpath"] = str
    host = jinja.from_string(mount).render(log_dir="logs", service=manager)
    return host.strip(" -").removesuffix(":/app/logs/")


def _output_files(manager):
    """Return the container paths of the main command's output.

    Without redirections of the service's own, the entrypoint writes it to the
    folder its template calls RUNTIME_DIR; the two file names there are assumed.
    """
    entrypoint = ENTRYPOINT_TEMPLATE.read_text(encoding="utf-8")
    runtime = re.search(r'^RUNTIME_DIR="(.+)"$', entrypoint, re.M).group(1)
    redirections = manager.get_standard_redirections()
    return [
        redirections.get(stream, f"{runtime}/{stream}.log")
        for stream in ("stdout", "stderr")
    ]


def test_the_printed_config_holds_the_shipped_examples_values():
    """The guide's YAML and quic_demo_quickstart.yaml load to the same values."""
    shipped = yaml.safe_load(SHIPPED_EXAMPLE.read_text(encoding="utf-8"))

    assert yaml.safe_load(_guide_block("yaml")) == shipped


@pytest.mark.parametrize(
    ("index", "configured", "environment_class", "config"),
    [
        # The first test has no environment; the tree shows gperf_cpu's profile
        # for "if the test uses gperf_cpu", not the PDF drawn from it by default
        pytest.param(
            0,
            [],
            GperfCpuEnvironment,
            GperfCpuConfig(generate_pdf=False),
            id="first-test-gperf_cpu",
        ),
        pytest.param(
            1,
            ["strace"],
            StraceEnvironment,
            StraceConfig(),
            id="second-test-strace",
            marks=needs_ivy_tester,
        ),
    ],
)
def test_the_tree_shows_what_a_test_writes(
    tmp_path, index, configured, environment_class, config
):
    """A test's folder in the tree holds its services' files, where they land."""
    settings, experiment = ConfigurationManager().load_full_config(str(SHIPPED_EXAMPLE))
    test = experiment.tests[index]
    assert [entry.type for entry in test.execution_environment] == configured

    folder = _test_folder(test, settings, tmp_path, index)
    managers = {
        name: _build_manager(service) for name, service in test.services.items()
    }
    environment = environment_class(
        config, str(tmp_path), "execution_environment", "tool", EventManager()
    )
    environment.setup_environment(
        services_managers=list(managers.values()),
        test_config=test,
        global_config=settings,
        timestamp="<timestamp>",
        plugin_manager=MagicMock(),
    )

    files = [
        (name, path) for name in managers for path in _output_files(managers[name])
    ]
    files += [
        (info["service"], info["path"]) for info in environment.output_files.values()
    ]
    written = {
        PurePosixPath(
            folder,
            _mounted_folder(managers[name]),
            PurePosixPath(path).relative_to("/app/logs"),
        )
        for name, path in files
    }
    folders = {parent for path in written for parent in path.parents}
    prefix = f"{index}_"
    shown = [path for path in _tree_paths() if path.startswith(prefix)]

    assert sorted(shown) == sorted(
        str(path) for path in written | folders - {PurePosixPath(".")}
    )
