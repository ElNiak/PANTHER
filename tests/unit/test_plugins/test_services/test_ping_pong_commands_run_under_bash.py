"""ping_pong's commands run: both programs start with a port and an IPv4 address.

Each manager is built as an experiment builds it, from the shipped MiniP
Docker Compose configuration, and its whole entrypoint is rendered as the
compose environment renders it. The script then runs under the host's bash with
stand-ins for getent, hostname, ldd, setsid, timeout, sleep and the two miniP
programs, which write down the arguments they receive. No Docker is needed. The
waits that the environment adds to the post-compile commands in a run are not
rendered here.

The pre-compile command looks up the peer's address and the service's own, IPv4
only, in the entrypoint's own shell, where the run command reads TARGET_IP. A
service without a target, such as the server, looks up no peer. A name without
an IPv4 address is logged as not resolved, and the program still starts.

The last tests read the version configs and the C sources: the server listens on
every address, each version's build files copy its own programs and every header
they include, and gcc writes the programs the version configs name. Compiled
with an unsigned char, as on ARM Linux, each client and each server still
starts, and each threaded server reads its options.
"""

import copy
import logging
import posixpath
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest
import yaml

import panther
from panther.config import ConfigurationManager
from panther.core.events.emitter_registry import EmitterRegistry
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.mixins.environment_management import (
    EnvironmentManagementMixin,
)
from panther.core.test_cases.mixins.service_management import ServiceManagementMixin
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.plugin_manager import PluginManager
from panther.plugins.services.iut.minip.ping_pong.config_schema import PingPongConfig

BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="the entrypoint runs in bash")

ROOT = Path(panther.__file__).parent.parent
PLUGIN = ROOT / "panther/plugins/services/iut/minip/ping_pong"
CONFIG = (
    ROOT / "experiment-config/protocols/minip/experiment_config_docker_compose_minip"
    ".yaml"
)
VERSIONS = ["fail", "flaky", "functional", "random", "vulnerable"]
BUILD_FILES = ["Dockerfile", "Dockerfile.buildkit"]

SERVER = "ping_pong_server"
CLIENT = "ping_pong_client"
# Every octet differs, so a lost awk field changes the number.
PEER_IPV4 = "172.18.5.3"
PEER_DECIMAL = "2886862083"
OWN_IPV4 = "172.18.6.4"
OWN_DECIMAL = "2886862340"
# The IPv6 address comes first, as it can with enable_ipv6.
OWN_ADDRESSES = f"fd00:18::4 {OWN_IPV4} "

# The programs' stand-in: each argument on its own line, in brackets.
PROGRAM = """\
#!/bin/bash
for arg in "$@"; do printf '[%s]\\n' "$arg"; done > "$STUB_DIR/$PROGRAM_NAME.args"
"""
STAND_INS = {
    "hostname": 'echo "$OWN_ADDRESSES"\n',
    "ldd": "exit 0\n",
    "setsid": 'exec "$@"\n',
    "timeout": 'shift\nexec "$@"\n',
    "sleep": 'echo "$1" >> "$STUB_DIR/sleep.log"\n',
    # Each call is logged; the first GETENT_MISSES calls find nothing, and a
    # database missing from GETENT_KNOWS is refused, as musl's getent does.
    "getent": f"""\
echo "$*" >> "$STUB_DIR/getent.log"
calls=$(wc -l < "$STUB_DIR/getent.log")
[ "$calls" -gt "$GETENT_MISSES" ] || exit 2
case " $GETENT_KNOWS " in
  *" $1 "*) ;;
  *) echo "Unknown database: $1" >&2; exit 1 ;;
esac
[ "$2" = {SERVER} ] || exit 2
if [ "$1" = hosts ]; then echo "fd00:18::3      $2 $2.net"; fi
echo "{PEER_IPV4}      STREAM $2"
echo "10.9.9.9      DGRAM"
""",
}


class CaseHost(EnvironmentManagementMixin, ServiceManagementMixin):
    """The two real test-case mixins, with the attributes setup_services reads."""


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


@pytest.fixture(autouse=True)
def fresh_singletons():
    EventManager.reset_instance()
    PluginManager.reset_singleton()
    yield
    EventManager.reset_instance()
    PluginManager.reset_singleton()


def managers_of(tmp_path, version="random"):
    """Return the managers built from the shipped MiniP config, by service name.

    Args:
        tmp_path: A directory for the configuration and the outputs.
        version: Both services' protocol.version, or None to leave it out.
    """
    data = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    data["logging"]["level"] = "ERROR"
    data["paths"] = {"output_dir": str(tmp_path / "outputs")}
    for service in data["tests"][0]["services"].values():
        del service["protocol"]["version"]
        if version is not None:
            service["protocol"]["version"] = version
    config = tmp_path / "minip.yaml"
    config.write_text(yaml.safe_dump(data), encoding="utf-8")

    global_config, experiment = ConfigurationManager().load_full_config(str(config))
    [test] = experiment.tests
    event_manager = EventManager()
    host = CaseHost()
    host.logger = logging.getLogger("ping-pong-commands-test")
    host.test_name = test.name
    host.test_config = test
    host.services = test.services
    host.global_config = global_config
    host.event_manager = event_manager
    host.emitter_registry = EmitterRegistry(event_manager)
    host.plugin_manager = PluginManager(
        plugin_directories=None,
        event_manager=event_manager,
        global_config=global_config,
    )
    host.service_managers = []
    host.environment_plugin_manager = []
    host.execution_environment_plugins = []
    host.test_experiment_dir = str(tmp_path / "experiment")
    host.setup_services()
    return {manager.service_name: manager for manager in host.service_managers}


def render_entrypoint(tmp_path, managers, name):
    """Render one service's entrypoint the way the compose environment does."""
    out = tmp_path / "render"
    out.mkdir()
    events = EventManager()
    environment = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    environment.services_managers = list(managers.values())
    environment.initialize(None, out, events, None)
    script = out / "entrypoint.sh"
    environment.generate_entrypoint_with_structured_args(
        managers[name],
        {"output_dir": str(out), "log_dir": str(out / "logs")},
        "run_timestamp",
        script,
        out / "entrypoint_template.sh",
    )
    return script.read_text(encoding="utf-8")


class Run:
    """What one run of a rendered entrypoint left behind."""

    def __init__(self, root, stubs, result):
        self.root = root
        self.stubs = stubs
        self.result = result

    def _lines(self, path):
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else None

    @property
    def program_args(self):
        """The arguments the one started program received, by program name."""
        return {
            path.name.removesuffix(".args"): self._lines(path)
            for path in self.stubs.glob("*.args")
        }

    @property
    def setup_log(self):
        """The text the pre-compile command logs, byte for byte."""
        return (self.root / "app/logs/ivy_setup.log").read_bytes().decode()

    @property
    def lookups(self):
        """The arguments of each getent call, in order."""
        return self._lines(self.stubs / "getent.log") or []

    @property
    def one_second_sleeps(self):
        """How many times the script slept one second."""
        return (self._lines(self.stubs / "sleep.log") or []).count("1")


def run_entrypoint(
    tmp_path,
    managers,
    name,
    misses=0,
    databases="ahostsv4 hosts",
    own_addresses=OWN_ADDRESSES,
):
    """Run one service's whole entrypoint, its container paths moved to tmp_path.

    Args:
        tmp_path: A directory for the script, the stand-ins and the paths.
        managers: The experiment's managers, by service name.
        name: The service whose entrypoint runs.
        misses: How many getent calls find nothing before one answers.
        databases: The databases the getent stand-in knows.
        own_addresses: What hostname -I prints.

    Returns:
        Run: What the run left behind.
    """
    root = tmp_path / "root"
    stubs = tmp_path / "stand-ins"
    programs = root / "opt/ping-pong"
    for folder in (root / "app/logs", root / "tmp", stubs, programs, tmp_path / "home"):
        folder.mkdir(parents=True, exist_ok=True)
    text = render_entrypoint(tmp_path, managers, name)
    text = re.sub(r"(?<![\w./])/(app|opt|tmp)(?![\w.-])", rf"{root}/\1", text)
    script = tmp_path / "entrypoint.sh"
    script.write_text(text, encoding="utf-8")
    for stub, body in STAND_INS.items():
        (stubs / stub).write_text("#!/bin/bash\n" + body, encoding="utf-8")
        (stubs / stub).chmod(0o755)
    for program in ("miniP_client", "miniP_server"):
        (programs / program).write_text(
            PROGRAM.replace("$PROGRAM_NAME", program), encoding="utf-8"
        )
        (programs / program).chmod(0o755)
    result = subprocess.run(
        [BASH, str(script)],
        cwd=root,
        env={
            "PATH": f"{stubs}:/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(tmp_path / "home"),
            "STUB_DIR": str(stubs),
            "GETENT_MISSES": str(misses),
            "GETENT_KNOWS": databases,
            "OWN_ADDRESSES": own_addresses,
            "ROLE": managers[name].environments["ROLE"],
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    return Run(root, stubs, result)


CLIENT_ARGS = {"miniP_client": ["[-p]", "[4443]", "[-i]", f"[{PEER_IPV4}]"]}
SERVER_ARGS = {"miniP_server": ["[-p]", "[4443]", "[-i]", "[0.0.0.0]"]}


@needs_bash
def test_the_client_starts_with_its_peers_ipv4_address(tmp_path):
    run = run_entrypoint(tmp_path, managers_of(tmp_path), CLIENT)

    assert run.program_args == CLIENT_ARGS, run.result.stderr[-3000:]
    assert run.lookups == [f"ahostsv4 {SERVER}"]


@needs_bash
def test_the_setup_log_holds_both_addresses_and_their_numbers(tmp_path):
    run = run_entrypoint(tmp_path, managers_of(tmp_path), CLIENT)

    assert run.setup_log == (
        f"Resolved {SERVER} IP - {PEER_IPV4}\n"
        f"Resolved {CLIENT} IP - {OWN_IPV4}\n"
        f"Resolved {SERVER} IP in hex - {PEER_DECIMAL}\n"
        f"Resolved {CLIENT} IP in hex - {OWN_DECIMAL}\n"
    )


@needs_bash
def test_the_server_listens_on_every_address_and_looks_up_no_peer(tmp_path):
    run = run_entrypoint(tmp_path, managers_of(tmp_path), SERVER)

    assert run.program_args == SERVER_ARGS, run.result.stderr[-3000:]
    assert run.lookups == []
    assert run.setup_log == (
        f"Resolved {SERVER} IP - {OWN_IPV4}\n"
        f"Resolved {SERVER} IP in hex - {OWN_DECIMAL}\n"
    )


@needs_bash
def test_a_getent_without_ahostsv4_answers_from_hosts(tmp_path):
    run = run_entrypoint(tmp_path, managers_of(tmp_path), CLIENT, databases="hosts")

    # hosts lists the IPv6 address first.
    assert run.program_args == CLIENT_ARGS, run.result.stderr[-3000:]
    assert run.lookups == [f"ahostsv4 {SERVER}", f"hosts {SERVER}"]


@needs_bash
def test_a_lookup_that_misses_first_is_repeated_until_one_answers(tmp_path):
    # Three rounds of both databases find nothing: the peer starts late.
    run = run_entrypoint(tmp_path, managers_of(tmp_path), CLIENT, misses=6)

    assert run.program_args == CLIENT_ARGS, run.result.stderr[-3000:]
    assert run.lookups == [f"ahostsv4 {SERVER}", f"hosts {SERVER}"] * 3 + [
        f"ahostsv4 {SERVER}"
    ]
    assert run.one_second_sleeps == 3


@needs_bash
def test_a_peer_that_never_answers_is_looked_up_in_thirty_rounds(tmp_path):
    run = run_entrypoint(tmp_path, managers_of(tmp_path), CLIENT, misses=1000)

    # The client then starts without an address and prints its own usage.
    assert run.program_args == {"miniP_client": ["[-p]", "[4443]", "[-i]"]}
    assert run.lookups == [f"ahostsv4 {SERVER}", f"hosts {SERVER}"] * 30
    assert run.one_second_sleeps == 29
    assert run.setup_log == (
        f"Could not resolve {SERVER}: no IPv4 address\n"
        f"Resolved {CLIENT} IP - {OWN_IPV4}\n"
        f"Resolved {CLIENT} IP in hex - {OWN_DECIMAL}\n"
    )


@needs_bash
@pytest.mark.parametrize("own_addresses", ["", "fd00:18::4 "], ids=["none", "ipv6"])
def test_a_service_without_an_ipv4_address_is_not_logged_as_resolved(
    tmp_path, own_addresses
):
    run = run_entrypoint(
        tmp_path, managers_of(tmp_path), CLIENT, own_addresses=own_addresses
    )

    assert run.program_args == CLIENT_ARGS, run.result.stderr[-3000:]
    assert run.setup_log == (
        f"Resolved {SERVER} IP - {PEER_IPV4}\n"
        f"Could not resolve {CLIENT}: no IPv4 address\n"
        f"Resolved {SERVER} IP in hex - {PEER_DECIMAL}\n"
    )


@needs_bash
@pytest.mark.parametrize(
    "name, expected", [(CLIENT, CLIENT_ARGS), (SERVER, SERVER_ARGS)]
)
def test_without_a_version_file_the_typed_version_gives_the_command(
    tmp_path, name, expected
):
    managers = managers_of(tmp_path)
    # The plugin factory gave ping_pong a version config
    managers[name].service_config_to_test.implementation.version_config = None

    run = run_entrypoint(tmp_path, managers, name)

    assert run.program_args == expected, run.result.stderr[-3000:]


def test_without_a_version_both_services_run_the_functional_version(tmp_path):
    managers = managers_of(tmp_path, version=None)

    for manager in managers.values():
        config = manager.service_config_to_test
        assert config.protocol.version == "functional"
        assert config.version.version == "functional"
        assert config.implementation.version_config["version"] == "functional"


@pytest.mark.parametrize("target", [None, ""], ids=["none", "empty"])
def test_a_service_without_a_target_renders_no_lookup(tmp_path, target):
    manager = managers_of(tmp_path)[CLIENT]
    manager.service_targets = target

    text = manager.generate_pre_compile_commands()[-1].command

    assert text.startswith("IVY_IP=")
    assert "TARGET" not in text
    assert "getent" not in text


def test_the_setup_is_one_command_the_builder_finds_no_fault_with(tmp_path, capsys):
    managers = managers_of(tmp_path)
    capsys.readouterr()

    for manager in managers.values():
        commands = manager.generate_pre_compile_commands()

        # The five commands every service starts with, then this one.
        assert [command.metadata.is_multiline for command in commands] == (
            [False] * 5 + [True]
        )
        assert not commands[-1].metadata.is_function_definition
    assert "SHELL SYNTAX ERROR" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "name, program", [(CLIENT, "./miniP_client"), (SERVER, "./miniP_server")]
)
def test_the_run_command_takes_its_program_from_the_version_config(
    tmp_path, name, program
):
    manager = managers_of(tmp_path)[name]
    implementation = manager.service_config_to_test.implementation
    before = copy.deepcopy(implementation.version_config)

    commands = [manager.generate_run_command() for _ in range(2)]

    assert commands[0] == commands[1]
    assert commands[0]["command_binary"] == program
    assert commands[0]["working_dir"] == "/opt/ping-pong/"
    # The block the command is rendered from is a copy.
    assert implementation.version_config == before


# --- the version configs and the sources ----------------------------------------


@pytest.mark.parametrize("version", VERSIONS)
def test_every_version_configs_server_listens_on_every_address(version):
    # On 127.0.0.1 no other container reaches it, and PANTHER's readiness check
    # does not count it.
    server = PingPongConfig.load_version(version=version).server

    assert server["network"] == {"port": 4443, "source": "0.0.0.0"}


def stages_of(build_file):
    """Return the instructions of each stage, one line each, comments left out."""
    text = (PLUGIN / build_file).read_text(encoding="utf-8")
    text = re.sub(r"^\s*#.*\n", "", text, flags=re.MULTILINE)
    text = re.sub(r"\\\n\s*", "", text)
    return [
        [line for line in stage.splitlines() if line.strip()]
        for stage in re.split(r"^(?=FROM )", text, flags=re.MULTILINE)
        if stage.startswith("FROM ")
    ]


def copying_stage(build_file):
    """Return the instructions of the stage that copies the sources."""
    [stage] = [
        stage
        for stage in stages_of(build_file)
        if any(line.startswith(("ADD src/", "COPY src/")) for line in stage)
    ]
    return stage


def copied_sources(build_file):
    """Return each source a build file copies, as written, by image path."""
    copies = [
        line.split()[1:]
        for line in copying_stage(build_file)
        if line.startswith(("ADD src/", "COPY src/"))
    ]
    return {target: posixpath.normpath(source) for source, target in copies}


@pytest.mark.parametrize("build_file", BUILD_FILES)
def test_a_build_file_copies_the_sources_of_the_version_it_builds(build_file):
    stage = copying_stage(build_file)
    first_copy = next(i for i, line in enumerate(stage) if " src/" in line)

    for source in copied_sources(build_file).values():
        assert source.startswith("src/${VERSION}/"), source
    # An ARG above FROM is not visible inside the stage.
    assert [line for line in stage[:first_copy] if re.match(r"ARG VERSION\b", line)]


@pytest.mark.parametrize("build_file", BUILD_FILES)
def test_the_image_that_runs_holds_what_the_copying_stage_built(build_file):
    copying, last = copying_stage(build_file), stages_of(build_file)[-1]

    if last != copying:
        image = re.match(r"FROM (?:--\S+ )*(\S+)", last[0]).group(1)
        assert copying[0].endswith(f" AS {image}"), last[0]


@pytest.mark.parametrize("build_file", BUILD_FILES)
@pytest.mark.parametrize("version", VERSIONS)
def test_gcc_writes_the_programs_the_version_config_names(build_file, version):
    stage = copying_stage(build_file)
    [run] = [line for line in stage if re.match(r"RUN .*\bgcc \$", line)]
    folder = "/"
    for line in stage[: stage.index(run)]:
        if line.startswith("WORKDIR "):
            folder = posixpath.join(folder, line.split()[1])
    folder = posixpath.join(folder, re.match(r"RUN cd ([^\s;]+)", run).group(1))
    written = {
        source: posixpath.normpath(posixpath.join(folder, program))
        for source, program in re.findall(r"(\S+\.c) -o (\S+)", run)
    }

    config = PingPongConfig.load_version(version=version)
    assert written == {
        f"miniP_{role}.c": posixpath.normpath(
            posixpath.join(block["binary"]["dir"], block["binary"]["name"])
        )
        for role, block in (("client", config.client), ("server", config.server))
    }


@pytest.mark.parametrize("build_file", BUILD_FILES)
@pytest.mark.parametrize("version", VERSIONS)
def test_a_build_file_copies_both_programs_and_every_header_they_include(
    build_file, version
):
    # The builder passes the version file's commit as VERSION.
    commit = PingPongConfig.load_version(version=version).commit
    sources = {
        target: PLUGIN / source.replace("${VERSION}", commit)
        for target, source in copied_sources(build_file).items()
    }

    for program in ("miniP_client.c", "miniP_server.c"):
        source = sources[f"/opt/ping-pong/{program}"]
        included = re.findall(r'^#include "(.+)"', source.read_text(), re.MULTILINE)
        assert included, program
        for header in included:
            assert sources[f"/opt/ping-pong/{header}"].is_file(), (program, header)


# The vulnerable version's miniP.h hands strcpy a pointer to the whole field. gcc 14
# and later refuse that by default, and -w does not change it.
ALLOW_POINTER_TYPES = "-Wno-incompatible-pointer-types"


@pytest.fixture(scope="module")
def compiler():
    """The host's cc, where it finds the headers the programs need."""
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("the check needs a C compiler")
    probe = subprocess.run(
        [cc, "-fsyntax-only", "-x", "c", "-"],
        input="#include <arpa/inet.h>\n#include <pthread.h>\n",
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip(f"the host's cc compiles nothing: {probe.stderr[-200:]}")
    return cc


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("program", ["miniP_client.c", "miniP_server.c"])
def test_the_compiler_accepts_each_program(compiler, version, program):
    result = subprocess.run(
        [compiler, "-fsyntax-only", "-w", ALLOW_POINTER_TYPES, program],
        cwd=PLUGIN / "src" / version,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


# Linked into each program under test, which never flushes what it prints.
UNBUFFERED = """\
#include <stdio.h>
__attribute__((constructor)) static void unbuffered(void) {
    setvbuf(stdout, NULL, _IONBF, 0);
}
"""


def build_with_unsigned_char(compiler, folder, version, program):
    """Compile one source as on ARM Linux, where a plain char is unsigned.

    getopt ends with -1, which an unsigned char never equals: a program that
    keeps the result in a char then prints its usage and ends with 1.

    Args:
        compiler: The host's cc.
        folder: Where the program goes.
        version: The source's folder.
        program: The source's file name.

    Returns:
        Path: The program.
    """
    (folder / "unbuffered.c").write_text(UNBUFFERED, encoding="utf-8")
    # The build files ask for no fortified string functions; macOS's cc adds them,
    # and they stop the vulnerable version's overflow.
    flags = ["-funsigned-char", "-U_FORTIFY_SOURCE", "-D_FORTIFY_SOURCE=0"]
    built = subprocess.run(
        [compiler, *flags, "-w", ALLOW_POINTER_TYPES, "-pthread", program]
        + [str(folder / "unbuffered.c"), "-o", str(folder / "program")],
        cwd=PLUGIN / "src" / version,
        capture_output=True,
        text=True,
        check=False,
    )
    assert built.returncode == 0, built.stderr
    return folder / "program"


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("program", ["miniP_client.c", "miniP_server.c"])
def test_each_program_starts_where_char_is_unsigned(
    compiler, tmp_path, version, program
):
    binary = build_with_unsigned_char(compiler, tmp_path, version, program)
    output = tmp_path / "output.txt"
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer.settimeout(0.02)
    address = peer.getsockname()
    if program == "miniP_server.c":
        # The server takes the port that was free; the peer sends from another.
        other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        other.bind(("127.0.0.1", 0))
        peer.close()
        peer = other

    def answers():
        """Whether the client's ping arrived, or the server read a message."""
        if program == "miniP_server.c":
            peer.sendto(bytes(64), address)
            time.sleep(0.02)
            return b"Received message" in output.read_bytes()
        try:
            return b"ping" in peer.recv(64)
        except TimeoutError:
            return False

    with peer, output.open("wb") as out:
        process = subprocess.Popen(
            [str(binary), "-p", str(address[1]), "-i", address[0]],
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 10
            started = over = False
            while not (started or over):
                # Read before the last look, so a program that answers and ends counts.
                over = process.poll() is not None or time.monotonic() > deadline
                started = answers()
        finally:
            process.kill()
            process.wait()

    assert started, f"ended with {process.returncode}: {output.read_text()}"


@pytest.mark.parametrize("version", VERSIONS)
def test_the_threaded_server_reads_its_options_where_char_is_unsigned(
    compiler, tmp_path, version
):
    # No build file compiles it. The port is taken, so it ends at its bind.
    binary = build_with_unsigned_char(compiler, tmp_path, version, "miniP_server_mt.c")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as holder:
        holder.bind(("127.0.0.1", 0))
        result = subprocess.run(
            [str(binary), "-p", str(holder.getsockname()[1]), "-i", "127.0.0.1"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )

    assert result.stderr.startswith("bind to addr 127.0.0.1: "), result.stderr
