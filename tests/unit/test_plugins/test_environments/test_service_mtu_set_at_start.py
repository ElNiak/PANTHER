"""A service's network.mtu is set at container start, on the interface of its address.

Docker Compose renders the MTU step into the service's entrypoint; shadow_ns and
localhost_single_container warn that they ignore the setting. The rendered step
is also run in bash with a stand-in ``ip`` command, since no container starts,
and so is the service discovery before it, with a stand-in ``hostname``. The
discovery registers an IPv4 address only, and its log says when it registers
none or when ``hostname -i`` fails.
"""

import logging
import os
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from panther.config.core.models.service import NetworkConfig
from panther.core.command_processor import ShellCommand
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_single_container import (  # noqa: E501
    LocalhostSingleContainerEnvironment,
)
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    ShadowNSConfig,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_ns import (
    ShadowNsEnvironment,
)

BASE_PREPARE = (
    "panther.plugins.environments.network_environment.base_network_environment."
    "BaseNetworkEnvironment.prepare"
)
STEP_START = "# The service's network.mtu goes on"
STEP_END = "# Ensure SSL keylog file exists"
DISCOVERY_START = "SERVICE_NAME="
# The entrypoint's helper functions sit between these two lines; every helper the
# discovery calls (ipv4_only and ip_in_subnet) must sit between them, besides
# log, which the tests stub.
HELPERS_AFTER = "export -f log"
HELPERS_END = "export -f resolve_hostname"

# Two interfaces, the service's address on the second one, so a fixed eth0 is wrong.
IP_ADDR_OUTPUT = (
    "1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever\n"
    "7: eth0    inet 10.0.0.2/24 brd 10.0.0.255 scope global eth0\\       valid\n"
    "9: eth1    inet 172.18.0.5/16 brd 172.18.255.255 scope global eth1\\  valid\n"
)
# The same, with the veth peer suffix a container's ``ip -o addr`` prints.
IP_ADDR_OUTPUT_WITH_PEER = IP_ADDR_OUTPUT.replace("9: eth1 ", "9: eth1@if12 ")


class RecordingHandler(logging.Handler):
    """Keeps every record a PANTHER logger emits (they do not propagate)."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def warnings(self):
        return [r.getMessage() for r in self.records if r.levelno == logging.WARNING]


class Service:
    """A service manager with the members the entrypoint render reads."""

    def __init__(self, service_config):
        self.service_name = "server"
        self.implementation_name = "picoquic"
        self.environments = {}
        self.volumes = []
        self.service_config_to_test = service_config
        self.run_cmd = {
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": [ShellCommand("echo 'pre-run'", is_critical=True)],
            "post_run_cmds": [],
            "run_cmd": {
                "working_dir": "/app",
                "command_binary": "/usr/bin/picoquicdemo",
                "command_args": "-p 4443",
                "timeout": 60,
                "command_env": {},
            },
        }

    def is_tester(self):
        return False


def render_entrypoint(tmp_path, service_config):
    """Render the service's entrypoint the way the compose environment does."""
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    service = Service(service_config)
    env.services_managers = [service]
    env.initialize(None, tmp_path, events, None)
    script = tmp_path / "entrypoint_server.sh"
    env.generate_entrypoint_with_structured_args(
        service,
        {"output_dir": str(tmp_path), "log_dir": str(tmp_path / "logs")},
        "run_timestamp",
        script,
        tmp_path / "entrypoint_template.sh",
    )
    return script.read_text()


def mtu_step(script_text, start_marker=STEP_START):
    """Cut the rendered MTU step out of an entrypoint script.

    With ``start_marker=DISCOVERY_START`` the cut starts at the service
    discovery that picks SERVICE_IP, before the MTU step.
    """
    lines = script_text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(start_marker))
    end = next(i for i, line in enumerate(lines) if line.startswith(STEP_END))
    return "\n".join(lines[start:end])


def write_fake_ip(bin_dir, calls, addr_text, link_fails=False):
    """Write a stand-in ``ip`` that logs its calls and lists ``addr_text``."""
    addr_output = bin_dir.parent / "ip_addr.txt"
    addr_output.write_text(addr_text)
    fake_ip = bin_dir / "ip"
    fake_ip.write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> "{calls}"\n'
        f'if [ "$1" = "-o" ]; then cat "{addr_output}"; exit 0; fi\n'
        + (
            'echo "RTNETLINK answers: Operation not permitted" >&2; exit 2\n'
            if link_fails
            else "exit 0\n"
        )
    )
    fake_ip.chmod(0o755)


def run_step(tmp_path, step, service_ip, link_fails=False, addr_text=IP_ADDR_OUTPUT):
    """Run the MTU step in bash with a stand-in ``ip``; return its log and ip calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    calls = tmp_path / "ip_calls.txt"
    write_fake_ip(bin_dir, calls, addr_text, link_fails)
    script = tmp_path / "step.sh"
    script.write_text(
        'log() { echo "$*"; }\n'
        f'SERVICE_IP="{service_ip}"\n'
        f"{step}\n"
        'echo "after the MTU step"\n'
    )
    result = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        check=False,
    )
    ip_calls = calls.read_text().splitlines() if calls.exists() else []
    return result, ip_calls


def run_step_without_ip(tmp_path, step, service_ip):
    """Run the MTU step in a bash whose PATH holds only ``awk``: no ``ip`` at all."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "awk").symlink_to(shutil.which("awk"))
    script = tmp_path / "step.sh"
    script.write_text(
        'log() { echo "$*"; }\n'
        f'SERVICE_IP="{service_ip}"\n'
        f"{step}\n"
        'echo "after the MTU step"\n'
    )
    return subprocess.run(
        [shutil.which("bash"), str(script)],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": str(bin_dir)},
        check=False,
    )


def helper_functions(script_text):
    """Cut the rendered helper functions, up to resolve_hostname's export."""
    lines = script_text.splitlines()
    start = lines.index(HELPERS_AFTER) + 1
    end = lines.index(HELPERS_END)
    return "\n".join(lines[start : end + 1])


def run_discovery(
    tmp_path, script_text, hostname_output="", aux_subnet=None, hostname_body=None
):
    """Run service discovery and the MTU step with stand-in ``hostname`` and ``ip``.

    The discovery runs after the rendered helper functions it calls. The
    coordination and log directories move under tmp_path.

    Args:
        tmp_path: A directory for the stand-ins, the script and its files.
        script_text: The rendered entrypoint.
        hostname_output: The line the stand-in ``hostname`` prints.
        aux_subnet: The AUX_NETWORK_SUBNET the run sees, or None for none.
        hostname_body: The stand-in ``hostname``'s shell body, which replaces
            printing ``hostname_output`` when given.

    Returns:
        The run, the ip calls and the address the coordination file holds
        (None if none was written).
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    calls = tmp_path / "ip_calls.txt"
    write_fake_ip(bin_dir, calls, IP_ADDR_OUTPUT)
    fake_hostname = bin_dir / "hostname"
    body = hostname_body or f'echo "{hostname_output}"\n'
    fake_hostname.write_text(f"#!/bin/bash\n{body}")
    fake_hostname.chmod(0o755)
    coordination = tmp_path / "coordination"
    coordination.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    block = (
        mtu_step(script_text, DISCOVERY_START)
        .replace("/app/coordination", str(coordination))
        .replace("/app/logs", str(logs))
    )
    script = tmp_path / "discovery.sh"
    script.write_text(
        f'log() {{ echo "$*"; }}\n{helper_functions(script_text)}\n{block}\n'
    )
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    env.pop("AUX_NETWORK_SUBNET", None)
    if aux_subnet:
        env["AUX_NETWORK_SUBNET"] = aux_subnet
    result = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, env=env, check=False
    )
    ip_calls = calls.read_text().splitlines() if calls.exists() else []
    ip_file = coordination / "server_ip.txt"
    registered = ip_file.read_text().strip() if ip_file.exists() else None
    return result, ip_calls, registered


@pytest.fixture
def rendered_with_mtu(tmp_path):
    return render_entrypoint(
        tmp_path, SimpleNamespace(ports=[], network=NetworkConfig(mtu=1400))
    )


@pytest.fixture
def rendered_without_mtu(tmp_path):
    return render_entrypoint(tmp_path, SimpleNamespace(ports=[]))


def warning_lines(result):
    """Return the lines of a discovery run's log that hold a warning."""
    return [line for line in result.stdout.splitlines() if "WARNING" in line]


def test_an_mtu_renders_a_step_that_is_valid_bash(tmp_path, rendered_with_mtu):
    step = mtu_step(rendered_with_mtu)

    assert 'ip link set dev "$MTU_IFACE" mtu 1400' in step
    script = tmp_path / "entrypoint_server.sh"
    syntax = subprocess.run(
        ["bash", "-n", str(script)], capture_output=True, text=True, check=False
    )
    assert syntax.returncode == 0, syntax.stderr


def test_the_mtu_goes_on_the_interface_that_holds_the_service_address(
    tmp_path, rendered_with_mtu
):
    result, ip_calls = run_step(
        tmp_path / "run", mtu_step(rendered_with_mtu), "172.18.0.5"
    )

    assert result.returncode == 0, result.stderr
    assert "link set dev eth1 mtu 1400" in ip_calls
    assert not any("dev eth0" in call for call in ip_calls)
    assert "Set MTU 1400 on eth1 (172.18.0.5)" in result.stdout
    assert result.stdout.rstrip().endswith("after the MTU step")


def test_a_failed_ip_link_logs_a_warning_and_the_start_goes_on(
    tmp_path, rendered_with_mtu
):
    result, ip_calls = run_step(
        tmp_path / "run", mtu_step(rendered_with_mtu), "172.18.0.5", link_fails=True
    )

    assert result.returncode == 0, result.stderr
    assert "link set dev eth1 mtu 1400" in ip_calls
    assert (
        "WARNING: Could not set MTU 1400 on eth1 "
        "(RTNETLINK answers: Operation not permitted); continuing"
    ) in result.stdout
    assert result.stdout.rstrip().endswith("after the MTU step")


def test_no_interface_with_the_address_logs_a_warning_and_sets_nothing(
    tmp_path, rendered_with_mtu
):
    result, ip_calls = run_step(
        tmp_path / "run", mtu_step(rendered_with_mtu), "192.168.9.9"
    )

    assert result.returncode == 0, result.stderr
    assert not any(call.startswith("link") for call in ip_calls)
    assert "WARNING: No interface holds the service address '192.168.9.9'" in (
        result.stdout
    )
    assert result.stdout.rstrip().endswith("after the MTU step")


def test_an_interface_with_a_peer_suffix_gets_the_mtu_under_its_own_name(
    tmp_path, rendered_with_mtu
):
    result, ip_calls = run_step(
        tmp_path / "run",
        mtu_step(rendered_with_mtu),
        "172.18.0.5",
        addr_text=IP_ADDR_OUTPUT_WITH_PEER,
    )

    assert result.returncode == 0, result.stderr
    assert "link set dev eth1 mtu 1400" in ip_calls
    assert "Set MTU 1400 on eth1 (172.18.0.5)" in result.stdout


def test_no_service_address_logs_its_own_warning_and_runs_no_ip(
    tmp_path, rendered_with_mtu
):
    result, ip_calls = run_step(tmp_path / "run", mtu_step(rendered_with_mtu), "")

    assert result.returncode == 0, result.stderr
    assert ip_calls == []
    assert (
        "WARNING: No service address was registered; MTU 1400 not set, continuing"
    ) in result.stdout
    assert "No interface holds" not in result.stdout
    assert result.stdout.rstrip().endswith("after the MTU step")


def test_a_missing_ip_binary_logs_its_own_warning(tmp_path, rendered_with_mtu):
    result = run_step_without_ip(
        tmp_path / "run", mtu_step(rendered_with_mtu), "172.18.0.5"
    )

    assert result.returncode == 0, result.stderr
    assert (
        "WARNING: ip (iproute2) not found; MTU 1400 not set, continuing"
    ) in result.stdout
    assert "No interface holds" not in result.stdout
    assert result.stdout.rstrip().endswith("after the MTU step")


def test_with_an_auxiliary_network_the_mtu_goes_on_the_primary_address(
    tmp_path, rendered_with_mtu
):
    # The auxiliary address comes first, so only the AUX preference picks eth1.
    result, ip_calls, registered = run_discovery(
        tmp_path / "run",
        rendered_with_mtu,
        "10.0.0.2 172.18.0.5",
        aux_subnet="10.0.0.0/24",
    )

    assert result.returncode == 0, result.stderr
    assert registered == "172.18.0.5"
    assert "link set dev eth1 mtu 1400" in ip_calls
    assert "Set MTU 1400 on eth1 (172.18.0.5)" in result.stdout


def test_an_ipv6_address_listed_first_is_not_the_service_address(
    tmp_path, rendered_with_mtu
):
    result, ip_calls, registered = run_discovery(
        tmp_path / "run", rendered_with_mtu, "fd00:1::2 172.18.0.5"
    )

    assert result.returncode == 0, result.stderr
    assert "hostname -i: fd00:1::2 172.18.0.5" in result.stdout
    assert registered == "172.18.0.5"
    assert "Registered service IP: 172.18.0.5" in result.stdout
    assert "link set dev eth1 mtu 1400" in ip_calls


def test_with_an_auxiliary_network_an_ipv6_address_is_not_the_primary_address(
    tmp_path, rendered_with_mtu
):
    # The AUX preference reads the same IPv4 addresses as the discovery.
    result, ip_calls, registered = run_discovery(
        tmp_path / "run",
        rendered_with_mtu,
        "fd00:1::2 10.0.0.2 172.18.0.5",
        aux_subnet="10.0.0.0/24",
    )

    assert result.returncode == 0, result.stderr
    assert registered == "172.18.0.5"
    assert "Registered service IP: 172.18.0.5" in result.stdout
    assert "link set dev eth1 mtu 1400" in ip_calls


def test_the_auxiliary_subnet_keeps_an_address_outside_it_that_holds_its_digits(
    tmp_path, rendered_without_mtu
):
    # 110.0.0.5 holds the text 10.0.0. but lies outside 10.0.0.0/24.
    result, _, registered = run_discovery(
        tmp_path / "run",
        rendered_without_mtu,
        "10.0.0.2 110.0.0.5",
        aux_subnet="10.0.0.0/24",
    )

    assert result.returncode == 0, result.stderr
    assert registered == "110.0.0.5"


@pytest.mark.parametrize(
    ("aux_subnet", "hostname_output", "primary"),
    [
        ("10.0.0.0/16", "10.0.1.2 172.18.0.5", "172.18.0.5"),
        ("10.0.16.0/20", "10.0.31.2 10.0.32.5", "10.0.32.5"),
        ("10.0.0.0/8", "10.200.3.4 172.18.0.5", "172.18.0.5"),
        ("10.0.0.0/28", "10.0.0.2 10.0.0.200", "10.0.0.200"),
        ("10.0.0.0/24 ", "10.0.0.2 172.18.0.5", "172.18.0.5"),
    ],
    ids=["slash-16", "slash-20", "slash-8", "slash-28", "slash-24-trailing-space"],
)
def test_the_auxiliary_subnet_drops_the_addresses_its_mask_holds(
    tmp_path, rendered_without_mtu, aux_subnet, hostname_output, primary
):
    # In every row but the last, the aux address comes first and lies outside
    # the subnet's first /24, or, for /28, the other address lies inside that
    # /24 but outside the subnet. The last row's subnet is a /24 whose text
    # carries a trailing space: a config's subnet keeps it up to the
    # container's variable, while Docker reads the subnet without it.
    result, _, registered = run_discovery(
        tmp_path / "run", rendered_without_mtu, hostname_output, aux_subnet=aux_subnet
    )

    assert result.returncode == 0, result.stderr
    assert registered == primary
    assert f"Registered service IP: {primary}" in result.stdout


@pytest.mark.parametrize(
    ("aux_subnet", "registered_address"),
    [
        ("10.0.0.0/33", "10.0.0.2"),
        ("not-a-cidr", "10.0.0.2"),
        ("10.0.0.0", "10.0.0.2"),
        ("10.0.0.0/0", "10.0.0.2"),
    ],
    ids=["length-above-32", "not-an-address", "no-length", "slash-0"],
)
def test_an_auxiliary_subnet_that_drops_nothing_or_everything_keeps_the_first_address(
    tmp_path, rendered_without_mtu, aux_subnet, registered_address
):
    # A subnet it cannot read holds no address, and /0 holds every address,
    # so the first IPv4 address outside loopback stays the service address.
    # The not-an-address and no-length rows also pass with a filter that drops
    # nothing, as a text-prefix compare did; the direct ip_in_subnet rows below
    # are what pin the function.
    result, _, registered = run_discovery(
        tmp_path / "run",
        rendered_without_mtu,
        "10.0.0.2 172.18.0.5",
        aux_subnet=aux_subnet,
    )

    assert result.returncode == 0, result.stderr
    assert registered == registered_address


@pytest.mark.parametrize(
    ("address", "subnet", "inside"),
    [
        ("10.0.255.254", "10.0.0.0/16", True),
        ("10.1.0.1", "10.0.0.0/16", False),
        ("10.0.0.15", "10.0.0.0/28", True),
        ("10.0.0.16", "10.0.0.0/28", False),
        ("10.0.0.2", "10.0.0.2/32", True),
        ("10.0.0.3", "10.0.0.2/32", False),
        ("192.168.1.1", "10.0.0.0/0", True),
        ("10.0.0.08", "10.0.0.0/28", True),
        ("10.010.0.1", "10.10.0.0/16", True),
        ("10.0.010.1", "10.0.10.0/24", True),
        ("10.0.0.1", "010.0.0.0/8", True),
        ("10.0.10.1", "10.0.010.0/24", True),
        ("10.8.0.1", "10.08.0.0/16", True),
        ("010.0.0.1", "10.0.0.0/8", True),
        ("10.0.0.10", "10.0.0.010/31", True),
        ("10.200.0.1", "10.0.0.0/08", True),
        ("10.0.0.2", "10.0.0.0/024", True),
        ("10.0.0.2", "10.0.0.0/0024", True),
        ("10.0.0.2", "10.0.0.0/24 ", True),
        ("10.0.0.2", " 10.0.0.0/24", True),
        ("10.0.0.2", "\t10.0.0.0/24\n", True),
        ("10.0.0.2", "10.0.0.0/24\r", True),
        (" 10.0.0.2\t", "10.0.0.0/24", True),
        ("10.0.0.255", "10.0.0.0/24", True),
        ("10.0.0.2", "10.0.0.255/24", True),
        ("10.0.0.300", "10.0.1.0/24", False),
        ("10.0.0.256", "10.0.1.0/24", False),
        ("10.0.1.44", "10.0.0.300/24", False),
        ("10.0.1.0", "10.0.0.256/24", False),
        ("300.0.0.1", "44.0.0.0/8", False),
        ("44.0.0.1", "300.0.0.0/8", False),
        ("0010.0.0.1", "10.0.0.0/8", False),
        ("10.0.0.2", "10.0.0.0/33", False),
        ("10.0.0.2", "10.0.0.0/18446744073709551640", False),
        ("10.0.0.2", "10.0.0.0/", False),
        ("10.0.0.2", "10.0.0.0", False),
        ("10.0.0.2", "10.0.0/24", False),
        ("fd00:1::2", "10.0.0.0/24", False),
    ],
)
def test_ip_in_subnet_reads_every_prefix_length_and_nothing_else(
    tmp_path, rendered_without_mtu, address, subnet, inside
):
    # A leading zero is decimal (08 is eight, 010 is ten), in any octet of up to
    # three characters and in the length, whitespace is dropped and a /0 holds
    # every address. An octet above 255 or of more than three characters, a
    # length above 32 or of more than two digits after its leading zeros (so a
    # length long enough to wrap bash's 64-bit arithmetic is never computed), a
    # subnet without a length and a word that is not an IPv4 address are outside.
    script = tmp_path / "in_subnet.sh"
    script.write_text(
        f'log() {{ echo "$*"; }}\n{helper_functions(rendered_without_mtu)}\n'
        'ip_in_subnet "$1" "$2"\n'
    )
    result = subprocess.run(
        ["bash", str(script), address, subnet],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.stderr == ""
    assert result.returncode == (0 if inside else 1)


def test_without_an_ipv4_address_the_discovery_warns_and_registers_nothing(
    tmp_path, rendered_without_mtu
):
    result, ip_calls, registered = run_discovery(
        tmp_path / "run", rendered_without_mtu, "fd00:1::2"
    )

    assert result.returncode == 0, result.stderr
    assert registered is None
    assert ip_calls == []
    assert "hostname -i: fd00:1::2" in result.stdout.splitlines()
    assert warning_lines(result) == [
        "WARNING: No IPv4 address was registered: hostname -i listed none outside "
        "loopback, so server_ip.txt was not written"
    ]


def test_a_failed_hostname_logs_one_warning_with_its_exit_status_and_message(
    tmp_path, rendered_without_mtu
):
    result, _, registered = run_discovery(
        tmp_path / "run",
        rendered_without_mtu,
        hostname_body='echo "hostname: Name or service not known" >&2\nexit 1\n',
    )

    assert result.returncode == 0, result.stderr
    assert registered is None
    assert warning_lines(result) == [
        "WARNING: hostname -i failed (exit 1): hostname: Name or service not known"
    ]
    assert not any(
        line.startswith("hostname -i:") for line in result.stdout.splitlines()
    )


def test_hostname_errors_stay_out_of_the_logged_addresses(
    tmp_path, rendered_without_mtu
):
    result, _, registered = run_discovery(
        tmp_path / "run",
        rendered_without_mtu,
        hostname_body='echo "warn: x" >&2\necho "172.18.0.5"\n',
    )

    assert result.returncode == 0, result.stderr
    assert registered == "172.18.0.5"
    log_lines = result.stdout.splitlines()
    assert [line for line in log_lines if line.startswith("hostname -i:")] == [
        "hostname -i: 172.18.0.5"
    ]
    assert warning_lines(result) == []
    assert "warn: x" in result.stderr


@pytest.mark.parametrize(
    "hostname_output",
    [
        "127.0.1.1 172.18.0.5",
        "::ffff:172.18.0.5 172.18.0.5",
        "1.2.3.4.5 172.18.0.5",
    ],
    ids=["loopback", "ipv4-mapped-ipv6", "five-part-word"],
)
def test_only_a_whole_ipv4_address_outside_loopback_is_the_service_address(
    tmp_path, rendered_with_mtu, hostname_output
):
    result, _, registered = run_discovery(
        tmp_path / "run", rendered_with_mtu, hostname_output
    )

    assert result.returncode == 0, result.stderr
    assert registered == "172.18.0.5"


@pytest.mark.parametrize(
    "service_config",
    [
        SimpleNamespace(ports=[]),
        SimpleNamespace(ports=[], network=NetworkConfig()),
    ],
    ids=["no-network-section", "network-without-mtu"],
)
def test_without_an_mtu_the_entrypoint_has_no_mtu_step(tmp_path, service_config):
    text = render_entrypoint(tmp_path, service_config)

    assert "MTU" not in text
    assert "ip link" not in text


@pytest.mark.parametrize(
    "env_class, config_class, sub_type",
    [
        (ShadowNsEnvironment, ShadowNSConfig, "shadow_ns"),
        (
            LocalhostSingleContainerEnvironment,
            LocalhostSingleContainerConfig,
            "localhost_single_container",
        ),
    ],
    ids=["shadow_ns", "localhost_single_container"],
)
def test_other_environments_warn_that_they_ignore_a_service_mtu(
    tmp_path, env_class, config_class, sub_type
):
    env = env_class(
        config_class(), str(tmp_path), "network_environment", sub_type, EventManager()
    )
    env.services_managers = [
        SimpleNamespace(
            service_name="server",
            service_config_to_test=SimpleNamespace(network=NetworkConfig(mtu=1400)),
        ),
        SimpleNamespace(
            service_name="client",
            service_config_to_test=SimpleNamespace(network=NetworkConfig()),
        ),
        SimpleNamespace(
            service_name="tester", service_config_to_test=SimpleNamespace()
        ),
    ]
    # As setup_environment leaves it before it calls prepare_environment
    env.output_dir = tmp_path
    handler = RecordingHandler()
    env.logger.addHandler(handler)
    try:
        with patch(BASE_PREPARE):
            env.prepare_environment()
    finally:
        env.logger.removeHandler(handler)

    assert [w for w in handler.warnings() if "mtu" in w] == [
        f"network.mtu (1400) of service server is ignored by the {sub_type} "
        "environment: only docker_compose sets a service MTU"
    ]
