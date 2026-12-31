"""The entrypoint's resolve_hostname resolves a peer to its IPv4 address.

When the peer's coordination file is absent, resolve_hostname asks getent,
then nslookup, then ping. With enable_ipv6 these also answer the peer's IPv6
address, which the function rejects, so each answer keeps only its IPv4
addresses. glibc's ``getent hosts`` can answer the IPv6 address alone, so
``getent ahostsv4`` is asked first; musl's getent (Alpine images) may not know
ahostsv4, so ``getent hosts`` comes next.

Docker Compose renders the entrypoint; the rendered helper functions are run in
bash with stand-ins for ``getent``, ``nslookup`` and ``ping`` on PATH, since no
container starts and no lookup may reach the network.
"""

import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from panther.core.command_processor import ShellCommand
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None, reason="the entrypoint's functions run in bash"
)

PEER = "picoquic_server"
PEER_IPV4 = "172.18.0.3"
# 172.18.0.3 as one number in network byte order.
PEER_DECIMAL = "2886860803"
# The entrypoint's helper functions sit between these two lines.
HELPERS_AFTER = "export -f log"
HELPERS_END = "export -f resolve_hostname"

# getent as glibc answers it: ahostsv4 lists the IPv4 address once per socket
# type, and hosts lists the IPv6 address alone.
GLIBC_GETENT = {
    "ahostsv4": (
        f"{PEER_IPV4}      STREAM {PEER}\n"
        f"{PEER_IPV4}      DGRAM  \n"
        f"{PEER_IPV4}      RAW    \n"
    ),
    "hosts": f"fd00:1::3       {PEER}\n",
}
# getent as musl may answer it: no ahostsv4 database, and hosts lists the IPv6
# address before the IPv4 one.
MUSL_GETENT = {"hosts": f"fd00:1::3 {PEER}\n{PEER_IPV4} {PEER}\n"}
MUSL_GETENT_IPV4_ONLY = {"hosts": f"{PEER_IPV4} {PEER}\n"}
# nslookup listing the A record, then the AAAA record.
NSLOOKUP_A_THEN_AAAA = (
    "Server:\t\t127.0.0.11\n"
    "Address:\t127.0.0.11#53\n"
    "\n"
    "Non-authoritative answer:\n"
    f"Name:\t{PEER}\n"
    f"Address: {PEER_IPV4}\n"
    f"Name:\t{PEER}\n"
    "Address: fd00:1::3\n"
)


class Service:
    """A client service manager with the members the entrypoint render reads."""

    def __init__(self):
        self.service_name = "client"
        self.implementation_name = "picoquic"
        self.environments = {}
        self.volumes = []
        self.service_config_to_test = SimpleNamespace(ports=[])
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [ShellCommand("echo 'pre-run'", is_critical=True)],
            "post_run_cmds": [],
            "run_cmd": {
                "working_dir": "/app",
                "command_binary": "picoquicdemo",
                "command_args": f"{PEER} 4443",
                "timeout": 60,
                "command_env": {},
            },
        }

    def is_tester(self):
        return False


@pytest.fixture
def rendered(tmp_path):
    """Render a client's entrypoint the way the compose environment does."""
    render = tmp_path / "render"
    render.mkdir()
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(render),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    service = Service()
    env.services_managers = [service]
    env.initialize(None, render, events, None)
    script = render / "entrypoint_client.sh"
    env.generate_entrypoint_with_structured_args(
        service,
        {"output_dir": str(render), "log_dir": str(render / "logs")},
        "run_timestamp",
        script,
        render / "entrypoint_template.sh",
    )
    return script.read_text()


def helper_functions(script_text):
    """Cut the rendered helper functions, up to resolve_hostname's export."""
    lines = script_text.splitlines()
    start = lines.index(HELPERS_AFTER) + 1
    end = lines.index(HELPERS_END)
    return "\n".join(lines[start : end + 1])


def write_stand_ins(bin_dir, getent=None, nslookup=None):
    """Write stand-ins for the three lookups; each fails unless given an answer.

    Args:
        bin_dir: The directory the stand-ins go in.
        getent: The answer of each getent database, by name; a database that
            is not in it is unknown, as getent says on stderr.
        nslookup: What nslookup prints, or None for a failed lookup.
    """
    bin_dir.mkdir(parents=True)
    answers = getent or {}
    getent_body = 'case "$1" in\n'
    for database, answer in answers.items():
        answer_file = bin_dir.parent / f"getent_{database}.txt"
        answer_file.write_text(answer)
        getent_body += f'  {database}) cat "{answer_file}"; exit 0 ;;\n'
    getent_body += '  *) echo "Unknown database: $1" >&2; exit 1 ;;\nesac\n'
    if nslookup is None:
        nslookup_body = "exit 1\n"
    else:
        nslookup_file = bin_dir.parent / "nslookup.txt"
        nslookup_file.write_text(nslookup)
        nslookup_body = f'cat "{nslookup_file}"\n'
    stand_ins = {"getent": getent_body, "nslookup": nslookup_body, "ping": "exit 1\n"}
    for name, body in stand_ins.items():
        stand_in = bin_dir / name
        stand_in.write_text("#!/bin/bash\n" + body)
        stand_in.chmod(0o755)


def resolve(tmp_path, script_text, call, getent=None, nslookup=None):
    """Run ``call`` after the rendered helper functions, with lookup stand-ins.

    The coordination directory moves under tmp_path and holds no file, so the
    lookups run.

    Args:
        tmp_path: A directory for the stand-ins and the script.
        script_text: The rendered entrypoint.
        call: The shell line that calls resolve_hostname.
        getent: The stand-in getent's answers (see write_stand_ins).
        nslookup: What the stand-in nslookup prints, or None for a failure.

    Returns:
        The bash result; its stdout is what the call printed.
    """
    bin_dir = tmp_path / "bin"
    write_stand_ins(bin_dir, getent=getent, nslookup=nslookup)
    coordination = tmp_path / "coordination"
    coordination.mkdir()
    functions = helper_functions(script_text).replace(
        "/app/coordination", str(coordination)
    )
    script = tmp_path / "resolve.sh"
    script.write_text(
        'log() { echo "$*"; }\nexport -f log\n' + functions + "\n" + call + "\n"
    )
    return subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        check=False,
    )


@pytest.mark.parametrize(
    ("getent", "nslookup"),
    [
        pytest.param(GLIBC_GETENT, None, id="glibc-getent-hosts-answers-ipv6"),
        pytest.param(MUSL_GETENT, None, id="musl-getent-without-ahostsv4"),
        pytest.param(None, NSLOOKUP_A_THEN_AAAA, id="nslookup-a-then-aaaa"),
        pytest.param(MUSL_GETENT_IPV4_ONLY, None, id="musl-getent-ipv4-only"),
    ],
)
def test_a_peer_resolves_to_its_ipv4_address(tmp_path, rendered, getent, nslookup):
    result = resolve(
        tmp_path, rendered, f"resolve_hostname {PEER}", getent=getent, nslookup=nslookup
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [PEER_IPV4]


def test_a_child_bash_resolves_a_peer_in_decimal(tmp_path, rendered):
    # A $(resolve_hostname ...) in a phase command runs in a child bash, which
    # sees only the exported functions.
    result = resolve(
        tmp_path,
        rendered,
        f"bash -c 'resolve_hostname {PEER} decimal'",
        getent=GLIBC_GETENT,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [PEER_DECIMAL]
    assert "command not found" not in result.stderr
