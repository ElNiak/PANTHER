"""The entrypoint of an Ivy tester updates Ivy before it compiles the test.

A shipped example is loaded as ``panther run`` loads it. The Ivy tester's service
manager makes the commands, the Docker Compose environment writes them into the
container's entrypoint script, and this machine's bash runs the whole script. Its
``/app`` and ``/opt`` are folders of the test, and stand-ins replace the programs of
the image. No container starts.

The stand-in for the Ivy compiler notes what the update has put in place when it
starts: a step that is missing, or that comes after the compile, is not in the note.
"""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from panther.config import ConfigurationManager
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.plugin_manager import PluginManager

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = (
    ROOT / "experiment-config/examples/network_environment/docker/docker_no_build.yaml"
)
TESTER_DIR = ROOT / "panther/plugins/services/testers/panther_ivy"
SERVICE = "ivy_client"
TEST = "quic_server_test_stream"

STAND_INS = {
    "setsid": 'exec "$@"',
    "timeout": 'shift; exec "$@"',
    "ldd": "echo ldd",
    "hostname": "echo 10.0.0.2",
    "getent": "exit 2",
    "nslookup": "exit 1",
    "ping": "exit 1",
    # The entrypoint starts pip with it, in the folder of Ivy's sources
    "sudo": 'echo "$PWD: $*" > "$PYTHON_IVY_DIR/installed"',
    "ivyc": f"""
(cd "$PYTHON_IVY_DIR" && find . -type f | sort) > "$NOTE"
printf '#!/bin/sh\\necho the tester ran\\n' > {TEST}
chmod +x {TEST}
touch {TEST}.cpp {TEST}.h
""",
}


@pytest.fixture(autouse=True)
def fresh_event_manager():
    """Leave no environment subscribed to the process-wide event manager."""
    EventManager.reset_instance()
    yield
    EventManager.reset_instance()


def write_entrypoint(folder, installed_ivy):
    """Write the entrypoint script of the example's Ivy tester.

    Args:
        folder: An empty folder for the environment's output.
        installed_ivy: The folder that stands for the image's installed Ivy.

    Returns:
        The path of the script.
    """
    settings, experiment = ConfigurationManager().load_full_config(str(EXAMPLE))
    config = experiment.tests[0].services[SERVICE]
    events = EventManager()
    plugins = PluginManager(event_manager=events, global_config=settings)
    tester = plugins.create_service_manager(
        protocol=config.protocol,
        implementation=config.implementation,
        implementation_dir=TESTER_DIR,
        service_config_to_test=config,
        event_manager=events,
    )
    tester.initialize_commands()
    tester.environments["PYTHON_IVY_DIR"] = str(installed_ivy)
    compose = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(folder),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    compose.services_managers = [
        tester,
        SimpleNamespace(service_name="picoquic_server"),
    ]
    compose.initialize(None, folder, events, None)
    script = folder / "entrypoint.sh"
    compose.generate_entrypoint_with_structured_args(
        tester,
        {"output_dir": str(folder), "log_dir": str(folder / "logs")},
        "run_timestamp",
        script,
        folder / "entrypoint_template.sh",
    )
    return script


def test_the_compiler_starts_on_an_updated_ivy(tmp_path):
    """Ivy, the picotls headers and the QUIC model are in place for the compile."""
    ivy, opt, app, programs = (
        tmp_path / name for name in ("installed", "opt", "app", "programs")
    )
    model = opt / "panther_ivy" / "protocol-testing" / "quic"
    for path in (
        opt / "picotls" / "libpicotls-core.a",
        opt / "picotls" / "include" / "picotls.h",
        opt / "picotls" / "include" / "picotls" / "minicrypto.h",
        opt / "panther_ivy" / "ivy" / "include" / "1.7" / "collections.ivy",
        opt / "panther_ivy" / "ivy" / "lib" / "libz3.so",
        model / "quic_utils" / "quic_ser_deser.h",
        model / "quic_stack" / "quic_frame.ivy",
        model / "quic_tests" / "server_tests" / f"{TEST}.ivy",
        ivy / "ivy" / "include" / "1.7" / "order.ivy",
        app / "coordination" / ".cleanup_done",
        app / "logs" / "kept",
        tmp_path / ".bashrc",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name)
    (tmp_path / ".bashrc").write_text("")
    (app / "coordination" / "picoquic_server_ip.txt").write_text("10.0.0.9\n")
    programs.mkdir()
    for name, body in STAND_INS.items():
        (programs / name).write_text(f"#!/bin/sh\n{body}\n")
        (programs / name).chmod(0o755)
    (tmp_path / "render").mkdir()
    script = write_entrypoint(tmp_path / "render", ivy)
    script.write_text(
        script.read_text().replace("/app/", f"{app}/").replace("/opt/", f"{opt}/")
    )

    ran = subprocess.run(
        ["/bin/bash", str(script)],
        cwd=tmp_path,
        env={
            "PATH": f"{programs}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(tmp_path),
            "NOTE": str(tmp_path / "note"),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=120,
    )

    assert (tmp_path / "note").exists(), ran.stdout[-2000:]
    assert set((tmp_path / "note").read_text().split()) == {
        "./installed",
        "./ivy/include/picotls.h",
        "./ivy/include/picotls/minicrypto.h",
        "./ivy/lib/libpicotls-core.a",
        "./ivy/include/1.7/order.ivy",
        "./ivy/include/1.7/collections.ivy",
        "./ivy/include/1.7/quic_frame.ivy",
        "./ivy/include/1.7/quic_ser_deser.h",
        f"./ivy/include/1.7/{TEST}.ivy",
    }
    assert (ivy / "installed").read_text().startswith(f"{opt}/panther_ivy: ")
    assert "pip install ." in (ivy / "installed").read_text()
    assert ran.returncode == 0, ran.stdout[-2000:]
    assert "the tester ran\n" in (app / "logs" / "stdout.log").read_text()
