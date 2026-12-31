"""The Localhost run.sh and Dockerfile carry every service's whole run.

Each pair is loaded with load_full_config, its managers are built by the real
test-case mixins through a real PluginManager, and the two files are rendered
by the environment's setup_environment. The Docker builder and the build of the
test's image are patched and DOCKER_HOST points at a dead socket, so nothing is
built and no container starts. A stand-in openssl writes the certificate pair of
a server that reads one. The tests that run the rendered script do it on
stand-in programs, with the container's /app, /opt, /tmp and /etc/hosts moved
under a temporary folder.
"""

import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import panther
from panther.config import ConfigurationManager
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.observer.management.event_manager import EventManager
from panther.core.outputs.service_health_analyzer import ServiceHealthAnalyzer
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.environments.execution_environment.memcheck.config_schema import (
    MemcheckConfig,
)
from panther.plugins.environments.execution_environment.memcheck.memcheck import (
    MemcheckEnvironment,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_single_container import (  # noqa: E501
    LocalhostSingleContainerEnvironment,
)
from panther.plugins.environments.network_environment.localhost_single_container.single_container_monitor import (  # noqa: E501
    SingleContainerMonitor,
)
from panther.plugins.plugin_manager import PluginManager

DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
ENVIRONMENT_BUILDER = (
    "panther.core.docker_builder.plugin_mixin.environment_manager_docker_mixin."
    "DockerBuilder"
)
BASE_TAG = "localhost-base-v1:latest-linux-amd64"
IVY_PLUGIN = (
    Path(panther.__file__).resolve().parent
    / "plugins/services/testers/panther_ivy/panther_ivy.py"
)
needs_ivy = pytest.mark.skipif(
    not IVY_PLUGIN.is_file(), reason="the panther_ivy submodule is not checked out"
)

HEAD = """logging:
  level: ERROR
paths:
  output_dir: "{output_dir}"
docker:
  force_build_docker_image: false
tests:
  - name: "localhost pair"
    network_environment:
      type: localhost_single_container
    services:
"""
SERVICE = """      {name}:
        timeout: {timeout}
        implementation:
          name: {plugin}
          type: {kind}{test}
        protocol:
          name: quic
          version: rfc9000
          role: {role}{target}
        ports: {ports}
"""


def service(name, role, timeout, ports, target=None, ivy_test=None):
    """Return one service's YAML: a picoquic, or an Ivy tester with a test."""
    return SERVICE.format(
        name=name,
        role=role,
        timeout=timeout,
        ports=ports,
        plugin="panther_ivy" if ivy_test else "picoquic",
        kind="testers" if ivy_test else "iut",
        test=f"\n          test: {ivy_test}" if ivy_test else "",
        target=f"\n          target: {target}" if target else "",
    )


SERVER = service("server", "server", 61, '["8443:4443/udp", "8080:8081"]')
CLIENT = service("client", "client", 62, '["9000:9001"]', target="server")
IVY_CLIENT = service(
    "ivy_client", "client", 63, "[]", "server", "quic_server_test_stream"
)
PAIR = SERVER + CLIENT
IVY_PAIR = SERVER + IVY_CLIENT
# Writes the two files PANTHER asks openssl for
OPENSSL = """while [ $# -gt 0 ]; do
  case "$1" in
    -keyout|-out) echo made > "$2"; shift ;;
  esac
  shift
done
"""
# A server whose program ends at once, for the tests that read its script's log
IDLE_SERVER = {"/opt/server/picoquic/picoquicdemo": "exit 0\n"}


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


@pytest.fixture(autouse=True)
def isolated_run(tmp_path, monkeypatch):
    """Keep HOME and the working folder under tmp_path, Docker and openssl out."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)
    write_program(tmp_path / "host-bin" / "openssl", OPENSSL)
    monkeypatch.setenv(
        "PATH", f"{tmp_path / 'host-bin'}{os.pathsep}{os.environ['PATH']}"
    )
    monkeypatch.chdir(tmp_path)
    for name in ("DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE"):
        monkeypatch.setenv(name, "1")


@pytest.fixture(autouse=True)
def fresh_singletons():
    """Start and end each test with no event manager, plugin manager or builder."""
    for reset in (
        EventManager.reset_instance,
        PluginManager.reset_singleton,
        DockerBuilder.reset_singleton,
    ):
        reset()
    yield
    EventManager.reset_instance()
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()


def render(tmp_path, services, prepare=None, memcheck=False):
    """Render a test's run.sh and Dockerfile through setup_environment.

    Args:
        tmp_path: The folder the files are written in.
        services: The YAML of the test's services.
        prepare: Called with the managers by name before the render.
        memcheck: Whether Memcheck wraps the managers' commands first.

    Returns:
        A namespace of the script and the Dockerfile as text, the script's
        path, the environment, the managers by name and the environment's
        warnings.
    """
    config_file = tmp_path / "pair.yaml"
    config_file.write_text(HEAD.format(output_dir=tmp_path / "outputs") + services)
    global_config, experiment = ConfigurationManager().load_full_config(
        str(config_file)
    )
    test = experiment.tests[0]
    events = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("localhost-run-sh-test")
    host.test_name = test.name
    host.test_config = test
    host.services = test.services
    host.global_config = global_config
    host.event_manager = events
    host.emitter_registry = EmitterRegistry(events)
    host.plugin_manager = PluginManager(
        plugin_directories=None, event_manager=events, global_config=global_config
    )
    host.service_managers = []
    host.environment_plugin_manager = []
    host.execution_environment_plugins = []
    host.test_experiment_dir = str(tmp_path / "experiment")
    host.setup_services()
    managers = {manager.service_name: manager for manager in host.service_managers}
    for name, manager in managers.items():
        manager.docker_image_tag = f"{name}-image:latest"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    setup = {
        "services_managers": list(managers.values()),
        "test_config": test,
        "global_config": global_config,
        "timestamp": "now",
        "plugin_manager": host.plugin_manager,
    }
    if memcheck:
        MemcheckEnvironment(
            env_config_to_test=MemcheckConfig(),
            output_dir=str(out_dir),
            env_type="execution",
            env_sub_type="memcheck",
            event_manager=events,
        ).setup_environment(**setup)
    if prepare is not None:
        prepare(managers)
    env = LocalhostSingleContainerEnvironment(
        LocalhostSingleContainerConfig(),
        str(out_dir),
        "network_environment",
        "localhost_single_container",
        events,
    )
    env.initialize(test, str(out_dir), events, global_config)
    env.ensure_service_images_available = lambda services: {
        manager.service_name: manager.docker_image_tag for manager in services
    }
    with (
        patch(ENVIRONMENT_BUILDER) as builder,
        patch.object(env, "build_environment_image"),
        patch.object(env.logger, "warning") as warning,
    ):
        builder.get_instance.return_value.build_image.return_value = BASE_TAG
        env.setup_environment(execution_environment=[], **setup)
    return SimpleNamespace(
        script=(out_dir / "run.sh").read_text(),
        script_path=out_dir / "run.sh",
        dockerfile=(out_dir / "Dockerfile").read_text(),
        env=env,
        managers=managers,
        warnings=[call.args[0] % call.args[1:] for call in warning.call_args_list],
    )


def build_scripts(dockerfile):
    """Return the script each service's build stage runs, in order."""
    return re.findall(
        r"^RUN <<'END_OF_THE_SERVICE_BUILD'\n(.*?)\nEND_OF_THE_SERVICE_BUILD$",
        dockerfile,
        re.M | re.S,
    )


def assert_bash_reads(path):
    """Fail unless bash parses the whole script."""
    read = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
    assert read.returncode == 0, read.stderr


def block_of(script, name):
    """Return the stripped lines of one service's subshell."""
    after = script.split(f'log "Starting {name}..."\n(\n', 1)[1]
    return [line.strip() for line in after.split("\n) &\n", 1)[0].splitlines()]


@pytest.mark.parametrize("memcheck", [False, True], ids=["plain", "memcheck"])
@pytest.mark.parametrize(
    "services",
    [
        pytest.param(PAIR, id="picoquic-pair"),
        pytest.param(IVY_PAIR, id="ivy-pair", marks=needs_ivy),
    ],
)
def test_every_service_starts_once_and_its_run_steps_are_whole(
    tmp_path, services, memcheck
):
    rendered = render(tmp_path, services, memcheck=memcheck)

    assert_bash_reads(rendered.script_path)
    long_steps = 0
    for name, manager in rendered.managers.items():
        run_cmd = manager.run_cmd["run_cmd"]
        starts = [
            line
            for line in block_of(rendered.script, name)
            if line.startswith("timeout ")
        ]
        assert len(starts) == 1
        assert starts[0].startswith(f"timeout {run_cmd['timeout']} bash -c ")
        assert Path(run_cmd["command_binary"]).name in starts[0]
        assert starts[0].endswith('" >> "$STDOUT_FILE" 2>> "$STDERR_FILE"')
        for phase in ("post_compile_cmds", "pre_run_cmds", "post_run_cmds"):
            for step in manager.run_cmd[phase]:
                text = step if isinstance(step, str) else step["command"]
                text = text.replace("/app/logs/", f"/app/logs/{name}/")
                if not name.startswith("ivy_"):
                    text = text.replace("/opt/", f"/opt/{name}/")
                assert f"\n{text}\n" in rendered.script
                long_steps += phase == "post_run_cmds" and "\n" in text
    # Memcheck writes its report in one step of many lines.
    assert bool(long_steps) is memcheck
    assert "@{" not in rendered.script


def test_a_service_runs_its_phases_in_order(tmp_path):
    def add_steps(managers):
        client = managers["client"]
        client.run_cmd["post_compile_cmds"].append("echo post-compile")
        client.run_cmd["pre_run_cmds"].append("echo pre-run")
        client.run_cmd["run_cmd"]["environment"] = {"RUN_ONLY": "two words"}
        client.run_cmd["post_run_cmds"].append("echo post-run")

    block = block_of(render(tmp_path, PAIR, add_steps).script, "client")

    order = [
        'log "Setting environment for client..."',
        'export ROLE="client"',
        "echo post-compile",
        "echo pre-run",
        "sleep 5;  # Delay to ensure server is ready",
        'cd "/opt/client/picoquic" || {',
        'export RUN_ONLY="two words"',
        next(line for line in block if line.startswith("timeout 62 ")),
        "run_status=$?",
        "echo post-run",
        'exit "$run_status"',
    ]
    places = [block.index(line) for line in order]
    assert places == sorted(places)
    # The status is the command's own: nothing runs between the two.
    assert places[8] == places[7] + 1


def test_a_step_of_several_lines_is_written_whole(tmp_path):
    step = "if true; then\n  cat <<'X' > /app/logs/report.txt\n  a; b\nX\nfi"

    def add_steps(managers):
        run_cmd = managers["server"].run_cmd
        run_cmd["pre_run_cmds"].append(step)
        run_cmd["post_run_cmds"].append(
            {"command": step.replace("report", "last"), "metadata": {}}
        )

    rendered = render(tmp_path, PAIR, add_steps)

    assert_bash_reads(rendered.script_path)
    for name in ("report", "last"):
        placed = step.replace("/app/logs/report", f"/app/logs/server/{name}")
        assert f"\n{placed}\n" in rendered.script


@needs_ivy
def test_each_services_paths_follow_where_the_image_holds_its_files(tmp_path):
    def add_steps(managers):
        for manager in managers.values():
            manager.run_cmd["pre_run_cmds"].append("cp /opt/a/b /app/logs/b")
            manager.environments["A_PATH"] = "/opt/a:/app/logs/a"
            manager.environments["A_ROOT"] = "/opt"
            manager.environments["A_LIST"] = "/opt:/usr"
            manager.run_cmd["run_cmd"]["environment"] = {"RUN_PATH": "/opt/c"}

    rendered = render(tmp_path, IVY_PAIR, add_steps)

    server = block_of(rendered.script, "server")
    assert "cp /opt/server/a/b /app/logs/server/b" in server
    assert 'export A_PATH="/opt/server/a:/app/logs/server/a"' in server
    assert 'export A_ROOT="/opt/server"' in server
    assert 'export A_LIST="/opt:/usr"' in server
    assert 'export RUN_PATH="/opt/server/c"' in server
    assert 'STDOUT_FILE="/app/logs/server/runtime/stdout.log"' in server
    assert 'STDERR_FILE="/app/logs/server/runtime/stderr.log"' in server
    tester = block_of(rendered.script, "ivy_client")
    assert "cp /opt/a/b /app/logs/ivy_client/b" in tester
    assert 'export A_PATH="/opt/a:/app/logs/ivy_client/a"' in tester
    assert 'export A_ROOT="/opt"' in tester
    assert 'export RUN_PATH="/opt/c"' in tester
    assert 'STDOUT_FILE="/app/logs/ivy_client/stdout.log"' in tester
    assert 'STDERR_FILE="/app/logs/ivy_client/stderr.log"' in tester
    final_stage = rendered.dockerfile.rpartition("\nFROM ")[2]
    copies = [line for line in final_stage.splitlines() if line.startswith("COPY --")]
    assert copies == [
        "COPY --from=server_stage /opt /opt/server",
        "COPY --from=server_stage /app/logs /app/logs/server",
        "COPY --from=ivy_client_stage /usr/local/lib/python3.10 "
        "/usr/local/lib/python3.10",
        "COPY --from=ivy_client_stage /opt /opt",
        "COPY --from=ivy_client_stage /etc/ld.so.conf.d /etc/ld.so.conf.d",
        "COPY --from=ivy_client_stage /app/logs /app/logs/ivy_client",
    ]


def test_each_file_a_service_may_write_exists_before_it_starts(tmp_path):
    rendered = render(tmp_path, PAIR)

    before = rendered.script.split('log "Starting all services..."', 1)[0].splitlines()
    for name, manager in rendered.managers.items():
        files = manager.get_output_file_paths(log_base_path=f"/app/logs/{name}")
        assert files
        for path in files.values():
            assert f'touch "{path}"' in before


@pytest.mark.parametrize("role, ready", [("peer", True), ("client", False)])
def test_every_role_but_client_says_it_is_about_to_start(tmp_path, role, ready):
    def set_role(managers):
        managers["server"].role = role

    block = block_of(render(tmp_path, SERVER, set_role).script, "server")

    start = next(i for i, line in enumerate(block) if line.startswith("timeout "))
    assert (block[start - 1] == "touch /app/coordination/server_ready_server") is ready


@needs_ivy
def test_a_service_is_prepared_and_compiled_in_one_bash_script(tmp_path):
    # A step's own heredoc does not end the script it stands in.
    heredoc = "cat > /opt/made <<EOF\nmade\nEOF"

    def add_step(managers):
        managers["server"].run_cmd["compile_cmds"] = [heredoc, "echo built"]

    dockerfile = render(tmp_path, IVY_PAIR, add_step).dockerfile

    scripts = build_scripts(dockerfile)
    assert len(scripts) == dockerfile.count("RUN <<") == 2
    folders = "mkdir -p /app/logs/pre-compile /app/logs/compile /app/coordination"
    for text in scripts:
        assert text.startswith("#!/bin/bash\n")
        assert text.count(f"\n{folders}\n") == 1
        script = tmp_path / "build.sh"
        script.write_text(text)
        assert_bash_reads(script)
    server, tester = scripts
    assert server.endswith(f"\n{heredoc}\necho built")
    exported = tester.index("export PATH=$PATH:$ADDITIONAL_PATH\n")
    assert exported < tester.index("ivyc ")
    assert "mkdir -p /usr/local/lib/python3.10\n" in tester
    assert "/usr/local/lib/python3.10" not in server
    # The waits for the other services belong to the run, not to the build.
    assert "waiting for" not in dockerfile


def test_the_image_starts_from_the_built_base_and_runs_only_the_script(tmp_path):
    lines = render(tmp_path, PAIR).dockerfile.splitlines()

    stages = [line for line in lines if line.startswith("FROM ")]
    assert stages[0] == f"FROM --platform=linux/amd64 {BASE_TAG} AS shadow_base"
    assert stages[-1] == f"FROM --platform=linux/amd64 {BASE_TAG}"
    assert lines[-1] == (
        'ENTRYPOINT [ "/bin/bash", "-x" , "-c", "./run.sh '
        "> /app/logs/localhost_stdout.log 2> /app/logs/localhost_stderr.log"
        '" ]'
    )


def test_the_final_image_exposes_each_service_port_once(tmp_path):
    second = service("second", "server", 61, '["8444:4443/udp", "8445:4443"]')

    dockerfile = render(tmp_path, SERVER + second + CLIENT).dockerfile

    built, final = dockerfile.split("\n# Final stage\n")
    assert "\nFROM " not in final.removeprefix("FROM ")
    assert "EXPOSE" not in built
    assert re.findall(r"^EXPOSE .*$", final, re.M) == [
        "EXPOSE 4443/udp",
        "EXPOSE 8081",
        "EXPOSE 4443",
        "EXPOSE 9001",
    ]


def test_the_containers_logs_are_copied_once(tmp_path):
    rendered = render(tmp_path, PAIR)
    copies = []

    def record(command, **kwargs):
        copies.append(command)
        return SimpleNamespace(returncode=0)

    rendered.env.execute_command = record
    rendered.env.initialize(
        rendered.env.test_config,
        str(tmp_path / "out"),
        rendered.env.event_manager,
        rendered.env.global_config,
    )
    with patch("time.sleep"):
        rendered.env._perform_final_output_registration()

    # Docker writes beside the run's folder, which the container can write to
    ((*command, destination),) = copies
    assert command == ["docker", "cp", f"{rendered.env.docker_name}:/app/logs/."]
    assert Path(destination).parent == tmp_path.resolve()


def write_program(path, body):
    """Write an executable bash script at ``path``, with its folders."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/bash\n{body}")
    path.chmod(0o755)


def below(root, text):
    """Return ``text`` with the container's folders moved below ``root``.

    One pass moves them all: ``root`` may itself lie below /tmp.
    """
    return re.sub(
        r"(?<![\w.-])(/app\b|/opt\b|/etc/hosts\b|/tmp\b)",
        lambda match: f"{root}{match[0]}",
        text,
    )


def run_script(rendered, tmp_path, programs, hosts=None, tshark="exit 0\n"):
    """Run a rendered run.sh on stand-in programs, below ``tmp_path``.

    Args:
        rendered: What render returned.
        tmp_path: The test's folder.
        programs: The body of each program by its path in the container.
        hosts: What the container's hosts file holds first; None for no file.
        tshark: The body of the program that records the packets.

    Returns:
        A namespace of the container's folder, the combined log as text, stderr
        as text, and its lines that are not bash's trace.
    """
    root = tmp_path / "container"
    for folder in ("etc", "tmp"):
        (root / folder).mkdir(parents=True)
    if hosts is not None:
        (root / "etc/hosts").write_text(hosts)
    script = root / "run.sh"
    script.write_text(below(root, rendered.script))
    for path, body in programs.items():
        write_program(Path(f"{root}{path}"), body)
    stand_ins = root / "bin"
    write_program(stand_ins / "timeout", 'shift\nexec "$@"\n')
    write_program(stand_ins / "tshark", tshark)
    write_program(stand_ins / "sleep", "exec /bin/sleep 0.01\n")

    ran = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": f"{stand_ins}:/usr/bin:/bin", "HOME": str(root)},
    )

    assert ran.returncode == 0, ran.stderr
    return SimpleNamespace(
        root=root,
        log=(root / "app/logs/combined.log").read_text(),
        console=ran.stderr,
        errors=[line for line in ran.stderr.splitlines() if not line.startswith("+")],
    )


def output_of(ran, name, stream="stdout"):
    """Return what a picoquic's command wrote, without the entrypoint's first line."""
    text = (ran.root / f"app/logs/{name}/runtime/{stream}.log").read_text()
    first, _, output = text.partition("\n")
    assert first.endswith("] === Starting RUNTIME phase ===")
    return output


SAY = 'echo "$ROLE in $PWD"\necho problem >&2\nexit {status}\n'


def test_the_script_runs_both_services_to_their_post_run_commands(tmp_path):
    ran = run_script(
        render(tmp_path, PAIR),
        tmp_path,
        {
            "/opt/server/picoquic/picoquicdemo": SAY.format(status=3),
            "/opt/client/picoquic/picoquicdemo": SAY.format(status=0),
        },
    )

    assert ran.errors == []
    hosts = (ran.root / "etc/hosts").read_text().splitlines()
    for name, status in (("server", 3), ("client", 0)):
        assert output_of(ran, name) == f"{name} in {ran.root}/opt/{name}/picoquic\n"
        assert output_of(ran, name, "stderr") == "problem\n"
        assert f"The command of {name} ended with exit status {status}\n" in ran.log
        assert f"] {name} ended with exit status {status}\n" in ran.log
        # The last phase ran: it copies the binary among the artifacts.
        artifact = ran.root / f"app/logs/{name}/artifacts/picoquicdemo"
        assert artifact.stat().st_size > 0
        assert f"127.0.0.1 {name}" in hosts
    waited = (ran.root / "app/logs/client/coordination.log").read_text()
    assert "Server services ready - client client can proceed" in waited


@pytest.mark.parametrize(
    "hosts",
    [
        # A last line without its end
        pytest.param("127.0.0.1 localhost\nff02::2 ip6-allrouters", id="open-line"),
        pytest.param("127.0.0.1 localhost\nff02::2 ip6-allrouters\n", id="ended"),
        pytest.param("", id="empty"),
        pytest.param("10.0.0.7 client\n127.0.0.1 server", id="names-there"),
    ],
)
def test_each_name_goes_on_a_hosts_line_of_its_own(tmp_path, hosts):
    """What the file held is kept as it was, a last line without its end too."""
    rendered = render(tmp_path, PAIR)
    programs = {
        f"/opt/{name}/picoquic/picoquicdemo": "exit 0\n" for name in rendered.managers
    }

    ran = run_script(rendered, tmp_path, programs, hosts)

    lines = (ran.root / "etc/hosts").read_text().split("\n")
    held = hosts.splitlines()
    assert lines[: len(held)] == held
    added = [line for line in lines[len(held) :] if line]
    assert added == ["127.0.0.1 server", "127.0.0.1 client"]


@needs_ivy
def test_the_script_runs_an_ivy_tester_against_a_server(tmp_path):
    model = "/opt/panther_ivy/protocol-testing/quic"
    ran = run_script(
        render(tmp_path, IVY_PAIR),
        tmp_path,
        {
            "/opt/server/picoquic/picoquicdemo": SAY.format(status=0),
            f"{model}/build/quic_server_test_stream": SAY.format(status=4),
        },
    )

    # The tester was compiled in the image: the server goes on at once.
    waited = (ran.root / "app/logs/server/coordination.log").read_text()
    assert "Ivy compilation complete for server" in waited
    assert output_of(ran, "server") == f"server in {ran.root}/opt/server/picoquic\n"
    tested = (ran.root / "app/logs/ivy_client/stdout.log").read_text().splitlines()
    assert tested[1:] == [f"client in {ran.root}{model}"]
    assert "] server ended with exit status 0\n" in ran.log
    assert "] ivy_client ended with exit status 4\n" in ran.log
    artifacts = ran.root / "app/logs/ivy_client/artifacts"
    assert (artifacts / "quic_server_test_stream").is_file()


# Records as tshark does: the last word is the file
RECORDS = """echo "$*" >> "$HOME/recordings"
echo packets > "${@: -1}"
"""
PICOQUICS = {
    f"/opt/{name}/picoquic/picoquicdemo": "exit 0\n" for name in ("server", "client")
}


def test_each_service_is_recorded_once_and_on_lo(tmp_path):
    """The capture is the file that PANTHER collects.

    It ends with its service's time limit.
    """
    rendered = render(tmp_path, PAIR)

    ran = run_script(rendered, tmp_path, PICOQUICS, tshark=RECORDS)

    captures = sorted(
        ran.root / f"app/logs/{name}/artifacts/{name}.pcap"
        for name in ("server", "client")
    )
    started = (ran.root / "recordings").read_text().splitlines()
    assert sorted(line.split()[-1] for line in started) == list(map(str, captures))
    assert all(" -i lo " in line for line in started)
    limits = {Path(line.split()[-1]).stem: line for line in started}
    assert "-a duration:61 " in limits["server"]
    assert "-a duration:62 " in limits["client"]
    assert [x.read_text() for x in captures] == ["packets\n"] * 2
    assert sorted((ran.root / "app/logs").rglob("*.pcap")) == captures
    # The captures end with the container: the last packets get a second before
    assert rendered.script.splitlines()[-1] == "sleep 1"


@needs_ivy
def test_an_ivy_testers_capture_is_where_its_patterns_look(tmp_path):
    rendered = render(tmp_path, IVY_PAIR)
    programs = {
        "/opt/server/picoquic/picoquicdemo": "exit 0\n",
        "/opt/panther_ivy/protocol-testing/quic/build/quic_server_test_stream": "exit 0\n",
    }

    ran = run_script(rendered, tmp_path, programs, tshark=RECORDS)

    capture = ran.root / "app/logs/ivy_client/ivy_client.pcap"
    assert capture.read_text() == "packets\n"
    tester = rendered.managers["ivy_client"]
    assert tester.get_additional_output_discovery_patterns()["pcap"] == [capture.name]


def test_a_recording_that_cannot_start_leaves_its_reason_and_an_empty_file(tmp_path):
    """Also for a service whose general patterns name no capture, as the client's."""
    refused = "tshark: Couldn't run dumpcap: Operation not permitted"

    def prepare(managers):
        client = managers["client"]
        named = [x for x in client.get_output_patterns() if x[0] != "pcap"]
        client.get_output_patterns = lambda: named

    ran = run_script(
        render(tmp_path, PAIR, prepare),
        tmp_path,
        PICOQUICS,
        tshark=f'echo "{refused}" >&2\nexit 2\n',
    )

    for name, capture in (
        ("server", "artifacts/server.pcap"),
        ("client", "client.pcap"),
    ):
        logs = ran.root / f"app/logs/{name}"
        assert (logs / capture).stat().st_size == 0
        assert refused in (logs / "packet_capture.log").read_text().splitlines()
        assert f"] {name} ended with exit status 0\n" in ran.log


def test_the_image_lets_dumpcap_ask_only_for_the_right_docker_gives(tmp_path):
    """A failure to set it does not end the build: the packets alone are lost."""
    dockerfile = render(tmp_path, PAIR).dockerfile

    built, final = dockerfile.split("\n# Final stage\n")
    assert "setcap" not in built
    [step] = [line for line in final.splitlines() if "setcap" in line]
    assert step.startswith("RUN setcap cap_net_raw=ep /usr/bin/dumpcap || ")
    write_program(tmp_path / "bin/setcap", "exit 1\n")
    ended = subprocess.run(
        ["/bin/bash", "-c", step.removeprefix("RUN ")],
        env={"PATH": str(tmp_path / "bin")},
        capture_output=True,
        check=False,
    )
    assert ended.returncode == 0


# Each value as a config holds it, and as the service's program reads it.
VALUES = {
    "LONE_QUOTE": ('say "hi', 'say "hi'),
    "INNER_QUOTES": ('say "two words"', 'say "two words"'),
    "BACKQUOTES": ("a `echo RAN` b", "a `echo RAN` b"),
    "BACKSLASH": ("a\\\\b", "a\\\\b"),
    "TWO_DOLLARS": ("cost $$ 5", "cost $ 5"),
    "NO_NAME": ("cost ${my.key}", "cost ${my.key}"),
    "LINES": ("one\ntwo", "one\ntwo"),
    "NAME": ("is $ROLE", "is server"),
}
READ_VALUES = "".join(f'printf "%s\\0" "${name}"\n' for name in VALUES)


@pytest.mark.parametrize("site", ["service", "run command"])
def test_a_program_reads_each_environment_value_as_written(tmp_path, site):
    def set_values(managers):
        written = {name: value for name, (value, _) in VALUES.items()}
        server = managers["server"]
        if site == "service":
            server.environments.update(written)
        else:
            server.run_cmd["run_cmd"]["environment"] = written

    rendered = render(tmp_path, SERVER, set_values)

    assert_bash_reads(rendered.script_path)
    ran = run_script(
        rendered, tmp_path, {"/opt/server/picoquic/picoquicdemo": READ_VALUES}
    )
    read = output_of(ran, "server").split("\0")
    assert read == [*(value for _, value in VALUES.values()), ""]


def test_the_build_reads_each_environment_value_as_the_run_does(tmp_path):
    def set_values(managers):
        managers["server"].environments.update(
            {name: value for name, (value, _) in VALUES.items()}
        )

    dockerfile = render(tmp_path, SERVER, set_values).dockerfile

    (text,) = build_scripts(dockerfile)
    exports = text.split("\nmkdir -p /app/logs/pre-compile", 1)[0]
    script = tmp_path / "exports.sh"
    script.write_text(f"{exports}\n{READ_VALUES}")
    assert_bash_reads(script)
    ran = subprocess.run(["bash", str(script)], capture_output=True, text=True)
    assert (ran.returncode, ran.stderr) == (0, "")
    assert ran.stdout.split("\0") == [*(value for _, value in VALUES.values()), ""]
    # No value stands where the Dockerfile's own syntax reads it.
    stage = dockerfile.split("\n# Final stage\n", 1)[0].replace(text, "")
    names = re.findall(r"^ENV ([^=]+)=", stage, re.M)
    assert names == ["ROLE", "UID", "GID"]


def test_a_name_no_shell_can_export_is_left_out_with_one_warning(tmp_path):
    def set_names(managers):
        server = managers["server"]
        server.environments["my.key"] = "own"
        server.run_cmd["run_cmd"]["environment"] = {"2ND": "run", "SECOND": "kept"}

    rendered = render(tmp_path, SERVER, set_names)

    for text in (rendered.script, rendered.dockerfile):
        assert "my.key" not in text
        assert "2ND" not in text
    assert 'export SECOND="kept"' in block_of(rendered.script, "server")
    assert [line for line in rendered.warnings if "a shell can export" in line] == [
        "Service server sets 'my.key' in its environment, which is not a name a "
        "shell can export: run.sh leaves it out, and so does the build of the image",
        "The run command of service server sets '2ND' in its environment, which is "
        "not a name a shell can export: run.sh leaves it out",
    ]


def test_the_copies_of_the_containers_log_hide_a_secret_in_another_variable(
    tmp_path, monkeypatch
):
    """The log of docker logs and the monitor's lines hide it; run.sh does not.

    The service with the variables is not the last one.
    """

    def set_values(managers):
        server = managers["server"]
        server.environments.update(
            DB_PASSWORD="pa55-canary",
            LOGIN="--user me $DB_PASSWORD",
            TYPED="pg://me:pa55-canary@db/x",
            GREETING="hello $ROLE",
        )
        server.run_cmd["run_cmd"]["environment"] = {"THIRD": "again $LOGIN"}
        server.run_cmd["pre_run_cmds"] = ["export STEP=$DB_PASSWORD/x", "true $TYPED"]

    rendered = render(tmp_path, PAIR, set_values)
    assert list(rendered.managers) == ["server", "client"]
    programs = {f"/opt/{name}/picoquic/picoquicdemo": "" for name in rendered.managers}
    ran = run_script(rendered, tmp_path, programs)
    for name in ("DB_PASSWORD", "LOGIN", "THIRD", "STEP", "TYPED"):
        assert re.search(rf"^\++ {name}=.*pa55-canary", ran.console, re.M), name
    console = tmp_path / "console"
    console.write_text(ran.console)
    docker = tmp_path / "docker-stand-in/docker"
    write_program(docker, f"cat '{console}'\ncat '{console}' >&2\n")
    monkeypatch.setenv("PATH", f"{docker.parent}{os.pathsep}{os.environ['PATH']}")
    env = rendered.env
    monitor = SingleContainerMonitor(env, env.docker_name, env.env_config_to_test)

    with patch.object(env.logger, "error") as error:
        monitor._log_container_debug_info()

    lines = "\n".join(call.args[0] for call in error.call_args_list)
    copies = [path.read_text() for path in (tmp_path / "out/logs").glob("*.log")]
    assert len(copies) == 2
    for text in (lines, *copies):
        assert "pa55-canary" not in text
        assert all(f" {name}=" in text for name in ("LOGIN", "THIRD", "STEP"))
        assert "+ true pg://<REDACTED>@db/x" in text
        assert "GREETING='hello server'" in text


@pytest.mark.parametrize(
    "command, output",
    [
        pytest.param("/bin/echo one; /bin/echo two", "one\ntwo\n", id="two-commands"),
        pytest.param("/bin/echo one # a note", "one\n", id="comment"),
        pytest.param(
            """/bin/echo 'a  "b"' "c  'd'\"""", "a  \"b\" c  'd'\n", id="quotes"
        ),
        pytest.param("/bin/echo 'a\\\\b'", "a\\\\b\n", id="backslashes"),
        pytest.param("/bin/echo '`echo RAN`'", "`echo RAN`\n", id="backquotes"),
        # Expanded before the command's own quotes are read, as under Compose.
        pytest.param("/bin/echo '$ROLE'", "server\n", id="dollar"),
    ],
)
def test_a_command_override_runs_whole_as_docker_compose_reads_it(
    tmp_path, command, output
):
    override = f"        command_override: {json.dumps(command)}\n"

    ran = run_script(render(tmp_path, SERVER + override), tmp_path, IDLE_SERVER)

    assert output_of(ran, "server") == output
    assert output_of(ran, "server", "stderr") == ""
    assert "] server ended with exit status 0\n" in ran.log


def test_a_line_break_in_the_command_is_a_space(tmp_path):
    def set_command(managers):
        managers["server"].run_cmd["run_cmd"].update(
            {"command_binary": "echo", "command_args": ["one", "two\nthree"]}
        )

    ran = run_script(render(tmp_path, SERVER, set_command), tmp_path, IDLE_SERVER)

    assert output_of(ran, "server") == "one two three\n"


@pytest.mark.parametrize(
    "binary, arguments, folder",
    [
        pytest.param("", "", "/app", id="blank"),
        pytest.param(" ", "", "/opt/missing", id="blank-in-a-missing-folder"),
        # What a manager that renders no run command answers with.
        pytest.param("echo", "No run command implemented", "/app", id="stand-in"),
    ],
)
def test_a_service_with_no_command_says_so(tmp_path, binary, arguments, folder):
    def set_command(managers):
        managers["server"].run_cmd["run_cmd"].update(
            {
                "command_binary": binary,
                "command_args": arguments,
                "working_dir": folder,
            }
        )
        managers["server"].run_cmd["post_run_cmds"] = ["touch /app/logs/after"]

    ran = run_script(render(tmp_path, SERVER, set_command), tmp_path, IDLE_SERVER)

    assert output_of(ran, "server") == ""
    assert "] server has no command to run\n" in ran.log
    assert (ran.root / "app/logs/server/after").exists()
    assert "] server ended with exit status 102\n" in ran.log


def critical(command, **metadata):
    """Return a step as a dict, as a manager holds one."""
    return {"command": command, "metadata": metadata}


@pytest.mark.parametrize("phase", ["pre_run_cmds", "post_run_cmds"])
@pytest.mark.parametrize("as_step", [critical, str])
def test_a_failing_critical_step_ends_its_service_and_is_named(
    tmp_path, as_step, phase
):
    def add_steps(managers):
        managers["server"].run_cmd[phase] = [
            "echo first",
            as_step("(exit 7) # it's\nfalse || exit_with() { :; }\n(exit 7)"),
            "touch /app/logs/later",
        ]

    ran = run_script(render(tmp_path, SERVER, add_steps), tmp_path, IDLE_SERVER)

    name = phase.removesuffix("_cmds").replace("_", "-")
    assert f"] server: critical {name} step 2 failed: (exit 7) # it's\n[" in ran.log
    assert "] server ended with exit status 7\n" in ran.log
    assert not (ran.root / "app/logs/server/later").exists()
    started = phase == "post_run_cmds"
    assert ("The command of server ended" in ran.log) is started


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param([critical("false", is_critical=False)], id="not-critical"),
        pytest.param(
            [critical("A=$(false)", is_environment_variable_assignment=True)],
            id="assignment",
        ),
        pytest.param([critical("false", is_critical=False), ""], id="empty"),
        pytest.param([critical("false", is_critical=False), "# a note"], id="comment"),
    ],
)
def test_a_service_goes_on_after_a_step_that_is_not_critical(tmp_path, steps):
    def add_steps(managers):
        managers["server"].run_cmd["pre_run_cmds"] = steps

    ran = run_script(render(tmp_path, SERVER, add_steps), tmp_path, IDLE_SERVER)

    assert "The command of server ended with exit status 0\n" in ran.log


def test_a_step_that_ends_in_a_backslash_takes_no_line_after_it(tmp_path):
    def add_steps(managers):
        managers["server"].run_cmd["pre_run_cmds"] = [
            critical("echo one >> /app/logs/steps \\", is_critical=False),
            "echo two >> /app/logs/steps \\",
            "cat <<'X' >> /app/logs/steps\nthree\nX",
            "false \\",
            "echo four >> /app/logs/steps",
        ]

    ran = run_script(render(tmp_path, SERVER, add_steps), tmp_path, IDLE_SERVER)

    steps = (ran.root / "app/logs/server/steps").read_text()
    assert steps == "one\ntwo\nthree\n"
    assert "] server: critical pre-run step 4 failed: false \\\n" in ran.log
    assert "] server ended with exit status 1\n" in ran.log


def test_a_step_that_exits_leaves_the_services_end_in_the_log(tmp_path):
    def add_step(managers):
        managers["server"].run_cmd["pre_run_cmds"].append("exit 9")

    ran = run_script(render(tmp_path, SERVER, add_step), tmp_path, IDLE_SERVER)

    assert "] server ended with exit status 9\n" in ran.log
    assert "The command of server ended" not in ran.log


@pytest.mark.parametrize(
    "folder, started_in",
    [
        pytest.param("/opt/with a space", "/opt/server/with a space", id="space"),
        pytest.param('/opt/a "b`c\\d', '/opt/server/a "b`c\\d', id="quotes"),
        pytest.param("/opt/$ROLE", "/opt/server/server", id="dollar"),
        pytest.param("", None, id="none"),
        pytest.param('/opt/missing "it"', None, id="missing"),
    ],
)
def test_a_service_starts_only_in_its_working_folder(tmp_path, folder, started_in):
    def set_folder(managers):
        managers["server"].run_cmd["run_cmd"].update(
            {
                "working_dir": folder,
                "command_binary": "/bin/pwd",
                "command_args": "",
            }
        )

    rendered = render(tmp_path, SERVER, set_folder)
    programs = {f"{started_in}/any": "exit 0\n"} if started_in else {}
    ran = run_script(rendered, tmp_path, programs)

    if "missing" in folder:
        missing = f'{ran.root}/opt/server/missing "it"'
        assert f"server: its working folder {missing} cannot be entered\n" in ran.log
        assert "] server ended with exit status 1\n" in ran.log
        assert "The command of server ended" not in ran.log
    else:
        # With no folder set, the script's own is kept: the one it was started in.
        where = f"{ran.root}{started_in}" if started_in else str(tmp_path)
        assert Path(output_of(ran, "server").strip()).samefile(where)
        lines = block_of(rendered.script, "server")
        assert any(line.startswith("cd ") for line in lines) is bool(folder)


def graded(logs, name):
    """Return the grade of a service from the logs PANTHER copied.

    Args:
        logs: The copy of the container's log folder.
        name: The service's name.

    Returns:
        The status, exit code, note and error summary, as its record holds them.
    """
    health = ServiceHealthAnalyzer().analyze_service(name, "iut", logs / name)
    names = ("status", "exit_code", "exit_note", "error_summary")
    return tuple(health.to_dict().get(name) for name in names)


def test_each_service_is_graded_by_its_own_programs_exit_code(tmp_path):
    rendered = render(tmp_path, PAIR)
    ran = run_script(
        rendered,
        tmp_path,
        {
            "/opt/server/picoquic/picoquicdemo": "echo status: 0\nexit 3\n",
            "/opt/client/picoquic/picoquicdemo": "echo status: 200\nexit 0\n",
        },
    )

    # The collection that comes before the grading, with a copy for docker cp
    def copy(command, **kwargs):
        shutil.copytree(ran.root / "app/logs", command[-1], dirs_exist_ok=True)
        return SimpleNamespace(returncode=0)

    env = rendered.env
    env.execute_command = copy
    env.initialize(
        env.test_config, str(tmp_path / "out"), env.event_manager, env.global_config
    )
    with patch("time.sleep"):
        env._perform_final_output_registration()

    logs = env._get_service_log_directory("server").parent
    failed = "The run command ended with exit code 3"
    assert graded(logs, "server") == ("failed", 3, None, failed)
    assert graded(logs, "client") == ("healthy", 0, None, None)


def test_a_server_that_still_runs_when_the_client_has_ended_keeps_its_grade(tmp_path):
    """Nothing in the script ends it, and PANTHER stops the container later."""
    # The server copies the logs as PANTHER does, once the client has ended
    waits = (
        "for _ in {1..2000}; do\n"
        "  if grep -q '] client ended with' ../../../app/logs/combined.log; then\n"
        "    cp -R ../../../app/logs ../../../copied\n"
        "    exit 0\n"
        "  fi\n"
        "  /bin/sleep 0.01\n"
        "done\n"
        "exit 9\n"
    )
    ran = run_script(
        render(tmp_path, PAIR),
        tmp_path,
        {
            "/opt/server/picoquic/picoquicdemo": f"echo status: 200\n{waits}",
            "/opt/client/picoquic/picoquicdemo": "exit 1\n",
        },
    )

    copied = ran.root / "copied"
    log = (copied / "combined.log").read_text()
    assert "] Starting server...\n" in log
    assert "server ended with" not in log
    assert graded(copied, "server") == ("healthy", None, None, None)
    assert graded(copied, "client")[:2] == ("failed", 1)
    assert graded(ran.root / "app/logs", "server")[:2] == ("healthy", 0)


@pytest.mark.parametrize(
    "phase, step, grade",
    [
        pytest.param(
            "pre_run_cmds",
            "(exit 7) # a secret",
            ("failed", 7, None, "Critical pre-run step 1 failed with exit status 7"),
            id="a-failed-pre-run-step",
        ),
        pytest.param(
            "pre_run_cmds",
            "exit 9",
            (
                "failed",
                9,
                None,
                "The start script ended with exit status 9 before the command ended",
            ),
            id="an-exit-in-a-pre-run-step",
        ),
        pytest.param(
            "post_run_cmds",
            "(exit 7)",
            ("healthy", 0, "a post-run command ended with 7", None),
            id="a-failed-post-run-step",
        ),
    ],
)
def test_a_step_that_ends_its_service_is_told_from_the_program(
    tmp_path, phase, step, grade
):
    def add_step(managers):
        managers["server"].run_cmd[phase] = [step]

    ran = run_script(render(tmp_path, SERVER, add_step), tmp_path, IDLE_SERVER)

    assert graded(ran.root / "app/logs", "server") == grade


@pytest.mark.parametrize(
    "command, code, reason",
    [
        pytest.param(
            {"command_binary": ""}, 102, "The service has no command to run", id="none"
        ),
        pytest.param(
            {"working_dir": "/missing"},
            1,
            "Its working folder /missing cannot be entered",
            id="no-folder",
        ),
        pytest.param(
            {"command_binary": "/opt/picoquic/missing"},
            *[127, "Command not found"],
            id="no-program",
        ),
        # A folder is found, but nothing can execute it
        pytest.param(
            {"command_binary": "/opt/picoquic"},
            *[126, "Command invoked cannot execute"],
            id="no-executable",
        ),
    ],
)
def test_a_service_whose_command_never_ran_is_failed(tmp_path, command, code, reason):
    def set_command(managers):
        managers["server"].run_cmd["run_cmd"].update(command)

    ran = run_script(render(tmp_path, SERVER, set_command), tmp_path, IDLE_SERVER)

    logs = ran.root / "app/logs"
    *grade, summary = graded(logs, "server")
    assert grade == ["failed", code, None]
    # What bash printed may follow
    assert summary.split("; ")[0] == reason
    health = ServiceHealthAnalyzer().analyze_service("server", "iut", logs / "server")
    assert health.phases_completed["runtime"] is False
