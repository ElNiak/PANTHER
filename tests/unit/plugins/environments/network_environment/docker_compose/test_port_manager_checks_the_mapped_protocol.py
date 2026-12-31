"""The docker_compose port manager checks a mapping's host port on its protocol.

A ``HOST:CONTAINER/udp`` mapping publishes a UDP port, so its host port is
checked with a UDP socket; a ``/tcp`` mapping, or one without a protocol, is
checked with a TCP socket. Only the mapping whose host port and protocol
conflict is moved, and every conflict of a service is moved; a moved mapping
is moved in the service manager's ports as well. One allocation pass never
hands out a host port twice on one protocol, nor one that a mapping of the
pass already names on that protocol, so a TCP and a UDP mapping of one busy
host port move together when the alternative is free on both protocols and
no other mapping names it on either; otherwise the two may get different
ports. A mapping whose host side does not parse is skipped by every check.
The release check's debug line names each port still in use with its
protocol, in sorted order, and so does the probe's line for each port, in the
same order; a conflict that no alternative port is found for is the one the
error names, and then no mapping moves, though alternatives were found for
the conflicts before it. A conflict is logged as assigned an alternative port
only once the new mappings are applied, and the error names the first
conflict when they cannot be. Every per-port line names the protocol, and the
error's context holds it beside the port and the service.
Docker is never called: every docker command fails
at once, so the stale-container cleanup lists no container and the network
prune does nothing, and the retry waits are skipped.

Most tests hold a real socket on a port the manager checks. The manager binds
the IPv4 wildcard address, where Docker publishes. Most holders bind
127.0.0.1, which a wildcard bind also meets; one holds 0.0.0.0. An [::] holder
is not covered. The tests of the probe's sockets and options and of the
allocation pass use fake sockets over a made-up host instead, so they read the
same on every platform: the pre-check makes an IPv4 socket of the mapping's
kind and sets no option, so a TCP port in TIME_WAIT is a conflict there, while
the release check after teardown binds a TCP port once, with SO_REUSEADDR, and
so allows it.
"""

import contextlib
import errno
import logging
import socket
import subprocess
import time
from types import SimpleNamespace

import pytest

from panther.core.exceptions.fast_fail import PortConflictException
from panther.plugins.environments.network_environment.docker_compose.docker_compose_port_manager import (  # noqa: E501
    DockerComposePortManager,
)


@pytest.fixture
def manager(monkeypatch):
    """A port manager that runs no docker command and does not wait."""
    port_manager = DockerComposePortManager()
    monkeypatch.setattr(
        port_manager,
        "execute_command",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stdout="", stderr="docker: not reachable"
        ),
    )
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    return port_manager


def _kind(protocol):
    return socket.SOCK_DGRAM if protocol == "udp" else socket.SOCK_STREAM


def _free_on(protocol, port):
    """Return whether ``port`` binds on ``protocol`` now, as the manager binds it."""
    probe = socket.socket(socket.AF_INET, _kind(protocol))
    try:
        probe.bind(("0.0.0.0", port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


@pytest.fixture
def held():
    """Return a function that holds a port on a protocol until the end.

    The holder binds ``address``, the loopback address unless a test names
    another. The port it picks is free on the other protocol, so a test that
    expects no conflict there does not depend on what else the machine holds.
    """
    sockets = []

    def hold(protocol, address="127.0.0.1"):
        other = "tcp" if protocol == "udp" else "udp"
        for _ in range(50):
            sock = socket.socket(socket.AF_INET, _kind(protocol))
            sock.bind((address, 0))
            port = sock.getsockname()[1]
            if _free_on(other, port):
                if protocol == "tcp":
                    sock.listen()
                sockets.append(sock)
                return port
            sock.close()
        raise AssertionError(f"no loopback port free on {other} as well")

    yield hold
    for sock in sockets:
        sock.close()


def _service(*ports, name="quic_server"):
    """Return a service manager stand-in named ``name`` that publishes ``ports``."""
    return SimpleNamespace(
        service_name=name,
        service_config_to_test=SimpleNamespace(ports=list(ports)),
    )


@pytest.fixture
def fake_host(monkeypatch):
    """Replace sockets with fakes over a made-up host, and return the host.

    A bind fails on a port in ``host.busy``, on either protocol, and on a
    port in ``host.time_wait`` unless the socket set SO_REUSEADDR; on a port in
    ``host.broken`` it raises an error that is not an OSError. Every
    socket made is recorded in ``host.sockets`` as ``(family, kind)``, every
    option set in ``host.options`` as ``(level, option, value)``, and every
    bind in ``host.binds`` as ``(address, reuse_address)``.
    """
    host = SimpleNamespace(
        busy=set(), time_wait=set(), broken=set(), binds=[], sockets=[], options=[]
    )

    class FakeSocket:
        """A socket stand-in that binds on the made-up host."""

        def __init__(
            self, family=socket.AF_INET, type=socket.SOCK_STREAM, *args, **kwargs
        ):
            # The parameter is named as socket.socket names it, so a keyword
            # call records the kind it asks for
            host.sockets.append((family, type))
            self.reuse_address = False

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            self.close()

        def setsockopt(self, level, option, value):
            host.options.append((level, option, value))
            if (level, option) == (socket.SOL_SOCKET, socket.SO_REUSEADDR):
                self.reuse_address = bool(value)

        def settimeout(self, *args):
            pass

        def bind(self, address):
            host.binds.append((address, self.reuse_address))
            port = address[1]
            if port in host.broken:
                raise ValueError("broken")
            if port in host.busy or (port in host.time_wait and not self.reuse_address):
                raise OSError(errno.EADDRINUSE, "Address already in use")

        def close(self):
            pass

    monkeypatch.setattr(socket, "socket", FakeSocket)
    return host


def _host_ports(*services):
    """Return the host port of every mapping of ``services``, in order."""
    return [
        int(mapping.split(":")[0])
        for service in services
        for mapping in service.service_config_to_test.ports
    ]


def test_a_held_udp_port_is_a_conflict_for_a_udp_mapping(manager, held):
    port = held("udp")
    service = _service(f"{port}:4443/udp")

    manager.check_port_availability([service])

    # The conflict is resolved by moving the mapping to a free host port.
    [mapping] = service.service_config_to_test.ports
    host_port, container_side = mapping.split(":")
    assert container_side == "4443/udp"
    assert int(host_port) != port


def test_a_held_tcp_port_is_no_conflict_for_a_udp_mapping(manager, held):
    port = held("tcp")
    service = _service(f"{port}:4443/udp")

    manager.check_port_availability([service])

    assert service.service_config_to_test.ports == [f"{port}:4443/udp"]


@pytest.mark.parametrize("suffix", ["", "/tcp"])
def test_a_held_tcp_port_is_a_conflict_for_a_tcp_mapping(manager, held, suffix):
    port = held("tcp")
    service = _service(f"{port}:4443{suffix}")

    manager.check_port_availability([service])

    [mapping] = service.service_config_to_test.ports
    assert int(mapping.split(":")[0]) != port
    assert mapping.endswith(f":4443{suffix}")


def test_a_held_udp_port_is_no_conflict_for_a_tcp_mapping(manager, held):
    port = held("udp")
    service = _service(f"{port}:4443")

    manager.check_port_availability([service])

    assert service.service_config_to_test.ports == [f"{port}:4443"]


def test_a_moved_mapping_is_the_one_the_service_manager_reports(manager, held):
    port = held("tcp")
    service = _service(f"{port}:4443")
    # A service manager's ports are its config's list, the same object.
    service.ports = service.service_config_to_test.ports

    manager.check_port_availability([service])

    [mapping] = service.service_config_to_test.ports
    assert int(mapping.split(":")[0]) != port
    assert service.ports == [mapping]


def test_a_udp_mapping_is_released_only_when_its_udp_port_is_free(manager, held):
    udp_port = held("udp")
    tcp_port = held("tcp")

    assert manager.verify_ports_released([_service(f"{udp_port}:4443/udp")]) is False
    assert manager.verify_ports_released([_service(f"{tcp_port}:4443/udp")]) is True


def test_a_tcp_port_held_on_the_wildcard_address_is_in_use(manager, held):
    # Docker publishes on 0.0.0.0, so a listener there takes the port from it.
    port = held("tcp", "0.0.0.0")

    assert manager.verify_ports_released([_service(f"{port}:4443")]) is False


def test_a_udp_conflict_moves_only_the_udp_mapping_of_its_host_port(manager, held):
    port = held("udp")
    service = _service(f"{port}:4443/udp", f"{port}:8443/tcp")

    manager.check_port_availability([service])

    udp_mapping, tcp_mapping = service.service_config_to_test.ports
    assert int(udp_mapping.split(":")[0]) != port
    assert udp_mapping.endswith(":4443/udp")
    assert tcp_mapping == f"{port}:8443/tcp"


def test_every_conflict_of_a_service_is_moved(manager, held):
    udp_port = held("udp")
    tcp_port = held("tcp")
    service = _service(f"{udp_port}:4443/udp", f"{tcp_port}:8443/tcp")

    manager.check_port_availability([service])

    udp_mapping, tcp_mapping = service.service_config_to_test.ports
    assert int(udp_mapping.split(":")[0]) != udp_port
    assert udp_mapping.endswith(":4443/udp")
    assert int(tcp_mapping.split(":")[0]) != tcp_port
    assert tcp_mapping.endswith(":8443/tcp")


def test_a_held_port_written_as_a_decimal_is_moved(manager, held):
    # A decimal host side reaches the manager only from a hand-built service:
    # the service model writes "4443.0:4443" back as "4443:4443".
    port = held("tcp")
    service = _service(f"{port}.0:4443")

    manager.check_port_availability([service])

    [mapping] = service.service_config_to_test.ports
    assert int(mapping.split(":")[0]) != port
    assert mapping.endswith(":4443")


def test_an_unresolved_udp_conflict_names_its_protocol(manager, held, monkeypatch):
    port = held("udp")
    monkeypatch.setattr(manager, "_find_available_port", lambda *a, **kw: None)
    commands = []

    def run(argv, **kwargs):
        commands.append(argv)
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(PortConflictException, match=f"port {port}/udp "):
        manager.check_port_availability([_service(f"{port}:4443/udp")])

    assert any(f"publish={port}/udp" in argv for argv in commands)


def test_a_port_check_closes_its_socket_when_the_bind_fails(manager, monkeypatch):
    made = []

    class UnbindableSocket:
        """A socket stand-in whose bind fails; it records its close."""

        def __init__(self, *args, **kwargs):
            self.closed = False
            made.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            self.close()

        def setsockopt(self, *args):
            pass

        def settimeout(self, *args):
            pass

        def bind(self, address):
            raise OSError(48, "Address already in use")

        def close(self):
            self.closed = True

    monkeypatch.setattr(socket, "socket", UnbindableSocket)

    assert manager.verify_ports_released([_service("4443:4443/udp")]) is False
    assert made
    assert all(sock.closed for sock in made)


def test_the_pre_check_binds_the_wildcard_address_without_so_reuseaddr(
    manager, fake_host
):
    manager.check_port_availability([_service("20000:4443", "20001:4444/udp")])

    assert fake_host.binds == [(("0.0.0.0", 20000), False), (("0.0.0.0", 20001), False)]


def test_the_pre_check_makes_an_ipv4_socket_of_each_mappings_kind_and_sets_no_option(
    manager, fake_host
):
    manager.check_port_availability([_service("20000:4443", "20001:4444/udp")])

    assert fake_host.sockets == [
        (socket.AF_INET, socket.SOCK_STREAM),
        (socket.AF_INET, socket.SOCK_DGRAM),
    ]
    assert fake_host.options == []


def test_a_tcp_port_in_time_wait_is_a_conflict_for_the_pre_check(manager, fake_host):
    fake_host.time_wait.add(20000)
    service = _service("20000:4443")

    manager.check_port_availability([service])

    assert _host_ports(service) != [20000]
    assert all(not reuse_address for _, reuse_address in fake_host.binds)


def test_a_tcp_port_in_time_wait_is_released_after_teardown(manager, fake_host):
    # A listener with SO_REUSEADDR binds over TIME_WAIT: teardown need not wait.
    fake_host.time_wait.add(20000)

    assert manager.verify_ports_released([_service("20000:4443")]) is True
    assert fake_host.binds[-1] == (("0.0.0.0", 20000), True)
    assert fake_host.options == [(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)]


def test_a_udp_release_check_never_sets_so_reuseaddr(manager, fake_host):
    fake_host.time_wait.add(20000)

    assert manager.verify_ports_released([_service("20000:4443/udp")]) is False
    assert all(not reuse_address for _, reuse_address in fake_host.binds)


def test_a_busy_tcp_port_is_not_released_after_teardown(manager, fake_host):
    fake_host.busy.add(20000)

    assert manager.verify_ports_released([_service("20000:4443")]) is False


def test_the_release_check_binds_a_busy_tcp_port_once_with_so_reuseaddr(
    manager, fake_host
):
    fake_host.busy.add(20000)

    manager.verify_ports_released([_service("20000:4443")])

    assert fake_host.binds == [(("0.0.0.0", 20000), True)]


def test_two_conflicts_of_a_service_get_different_alternative_ports(manager, fake_host):
    # Both searches would start on a busy 21000 and stop on 21001.
    fake_host.busy.update({20000, 20001, 21000})
    service = _service("20000:4443", "20001:8443")

    manager.check_port_availability([service])

    first, second = _host_ports(service)
    assert first != second
    assert not {first, second} & fake_host.busy


def test_two_services_on_one_busy_port_get_different_alternative_ports(
    manager, fake_host
):
    fake_host.busy.add(20000)
    client = _service("20000:4443/udp", name="quic_client")
    server = _service("20000:4444/udp", name="quic_server")

    manager.check_port_availability([client, server])

    [client_port] = _host_ports(client)
    [server_port] = _host_ports(server)
    assert client_port != server_port
    assert not {client_port, server_port} & fake_host.busy


def test_two_services_get_different_ports_from_the_high_range(manager, fake_host):
    # Every port from 21000 to 21999 is busy, so both searches go on at 50000.
    fake_host.busy.update({20000, *range(21000, 22000)})
    client = _service("20000:4443", name="quic_client")
    server = _service("20000:4444", name="quic_server")

    manager.check_port_availability([client, server])

    [client_port] = _host_ports(client)
    [server_port] = _host_ports(server)
    assert client_port != server_port
    assert {client_port, server_port} <= set(range(50000, 60000))


def test_a_moved_mapping_avoids_a_host_port_its_service_already_maps(
    manager, fake_host
):
    fake_host.busy.add(20000)
    service = _service("20000:4443", "21000:8443")

    manager.check_port_availability([service])

    moved, sibling = _host_ports(service)
    assert moved not in {20000, 21000}
    assert sibling == 21000


def test_a_moved_mapping_avoids_a_host_port_another_service_maps(manager, fake_host):
    fake_host.busy.add(20000)
    client = _service("20000:4443", name="quic_client")
    server = _service("21000:4444", name="quic_server")

    manager.check_port_availability([client, server])

    [moved] = _host_ports(client)
    assert moved not in {20000, 21000}
    assert _host_ports(server) == [21000]


def test_a_moved_udp_mapping_avoids_a_udp_host_port_another_service_maps(
    manager, fake_host
):
    fake_host.busy.add(20000)
    client = _service("20000:4443/udp", name="quic_client")
    server = _service("21000:4444/udp", name="quic_server")

    manager.check_port_availability([client, server])

    [moved] = _host_ports(client)
    assert moved not in {20000, 21000}
    assert _host_ports(server) == [21000]


def test_a_tcp_and_udp_mapping_of_one_busy_host_port_move_together(manager, fake_host):
    # Docker publishes a host port once per protocol, so one port may be mapped
    # on TCP and on UDP, as HTTP/3 maps 443/tcp and 443/udp; the moved pair
    # shares its new host port too.
    fake_host.busy.add(20000)
    service = _service("20000:443/tcp", "20000:443/udp")

    manager.check_port_availability([service])

    tcp_port, udp_port = _host_ports(service)
    assert tcp_port == udp_port
    assert tcp_port != 20000
    assert service.service_config_to_test.ports == [
        f"{tcp_port}:443/tcp",
        f"{udp_port}:443/udp",
    ]


def test_the_pre_check_skips_a_mapping_whose_host_side_does_not_parse(
    manager, fake_host
):
    # The service model refuses an address in a mapping, so only a hand-built
    # service reaches the manager with one.
    fake_host.busy.add(20000)
    service = _service("127.0.0.1:8080:80", "20000:4443")

    manager.check_port_availability([service])

    unparsed, moved = service.service_config_to_test.ports
    assert unparsed == "127.0.0.1:8080:80"
    assert int(moved.split(":")[0]) != 20000
    assert manager.verify_ports_released([service]) is True


class _RecordedLines(logging.Handler):
    """A handler that keeps the message of every record it is given."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@contextlib.contextmanager
def _recorded_lines(manager):
    """Record every line the manager logs, at every level, while in the block."""
    recorder = _RecordedLines()
    logger = manager.logger
    level, disabled = logger.level, logger.disabled
    logger.addHandler(recorder)
    logger.setLevel(logging.DEBUG)
    logger.disabled = False
    try:
        yield recorder.lines
    finally:
        logger.removeHandler(recorder)
        logger.setLevel(level)
        logger.disabled = disabled


def test_the_release_check_names_each_port_still_in_use_with_its_protocol(
    manager, fake_host
):
    # Ten held (port, protocol) pairs, mapped in reverse: the line must list
    # them sorted, an order the set the check walks is unlikely to give by
    # chance with this many pairs
    ports = (20000, 20001, 20002, 30000, 30001)
    fake_host.busy.update(ports)
    held_pairs = [(port, protocol) for port in ports for protocol in ("tcp", "udp")]
    with _recorded_lines(manager) as lines:
        released = manager.verify_ports_released(
            [
                _service(
                    *[f"{port}:443/{protocol}" for port, protocol in held_pairs[::-1]]
                )
            ]
        )

    assert released is False
    in_use = ", ".join(f"{port}/{protocol}" for port, protocol in held_pairs)
    assert f"Ports still in use: {in_use}" in lines
    # The probe's own line names the protocol too, so the TCP and the UDP line
    # of one port differ, and the probes run in the same sorted order
    assert [line.split(":")[0] for line in lines if "is not available" in line] == [
        f"Port {port}/{protocol} is not available" for port, protocol in held_pairs
    ]


def test_an_unresolved_conflict_names_the_port_no_alternative_was_found_for(
    manager, fake_host, monkeypatch
):
    # 20000/tcp finds 21000; 30000/udp finds no free port in either range it
    # searches, so the search stops there: that conflict is the one reported,
    # and the one whose users are listed. 40000/tcp, after it, is never
    # searched, and no mapping moves: 21000 is found, never assigned
    commands = []

    def run(argv, **kwargs):
        commands.append(argv)
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    fake_host.busy.update({20000, 30000, 40000})
    fake_host.busy.update(range(31000, 32000))
    fake_host.busy.update(range(50000, 60000))
    services = [
        _service("20000:4443/tcp", name="a"),
        _service("30000:4443/udp", name="b"),
        _service("40000:4443/tcp", name="c"),
    ]

    with _recorded_lines(manager) as lines:
        with pytest.raises(PortConflictException) as caught:
            manager.check_port_availability(services)

    assert "port 30000/udp is already in use" in str(caught.value)
    assert caught.value.context == {
        "port": 30000,
        "service": "b",
        "protocol": "udp",
    }
    assert any("publish=30000/udp" in argv for argv in commands)
    assert not any("publish=20000/tcp" in argv for argv in commands)
    assert not any("publish=40000/tcp" in argv for argv in commands)
    assert ["lsof", "-i", "udp:30000"] in commands
    assert "No lsof output for port 30000/udp" in lines
    assert _host_ports(*services) == [20000, 30000, 40000]
    assert any(
        line.startswith("Port 30000/udp check attempt 1 failed: ") for line in lines
    )
    assert "Found alternative port 21000/tcp for a (original: 20000/tcp)" in lines
    assert "Could not find alternative port for b (original: 30000/udp)" in lines
    assert not any("for c (original" in line for line in lines)
    assert not any(line.startswith("Assigned alternative port") for line in lines)


@pytest.mark.parametrize(
    ("lsof_found", "lsof_line"),
    [
        (True, "Port 30000/udp is being used by:"),
        (False, "Could not determine what is using port 30000/udp"),
    ],
    ids=["lsof-lists-holders", "lsof-not-installed"],
)
def test_the_lines_on_what_holds_an_unresolved_port_name_its_protocol(
    manager, fake_host, monkeypatch, lsof_found, lsof_line
):
    # 30000/udp finds no free port, so what holds it is listed: by lsof when
    # it is installed, and by the containers that publish it
    def run(argv, **kwargs):
        if argv[0] == "lsof":
            if not lsof_found:
                raise FileNotFoundError("lsof")
            return SimpleNamespace(
                returncode=0, stdout="COMMAND PID\nholder 1\n", stderr=""
            )
        return SimpleNamespace(
            returncode=0, stdout="peer 0.0.0.0:30000->4443/udp\n", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", run)
    fake_host.busy.add(30000)
    fake_host.busy.update(range(31000, 32000))
    fake_host.busy.update(range(50000, 60000))

    with _recorded_lines(manager) as lines:
        with pytest.raises(PortConflictException):
            manager.check_port_availability([_service("30000:4443/udp", name="b")])

    assert lsof_line in lines
    assert "Docker containers using port 30000/udp:" in lines


def test_each_moved_conflicts_lines_name_the_protocol(manager, fake_host):
    # 20000/tcp stays busy and moves; 20001/udp fails its check with an error
    # that is not an OSError, and moves; 20002/udp is freed by the network
    # prune, so it is resolved without moving
    fake_host.busy.update({20000, 20002})
    fake_host.broken.add(20001)

    def execute_command(argv, **kwargs):
        if "prune" in argv:
            fake_host.busy.discard(20002)
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    manager.execute_command = execute_command
    service = _service("20000:4443/tcp", "20001:4444/udp", "20002:4445/udp", name="a")

    with _recorded_lines(manager) as lines:
        manager.check_port_availability([service])

    assert _host_ports(service) == [21000, 21001, 20002]
    assert "Unexpected error checking port 20001/udp: broken" in lines
    assert "Port 20002/udp conflict resolved for a" in lines
    assert "Assigned alternative port 21000/tcp to a (original: 20000/tcp)" in lines
    assert "Assigned alternative port 21001/udp to a (original: 20001/udp)" in lines


class _ServiceWhosePortsCannotBeSet:
    """A service manager stand-in whose ``ports`` attribute cannot be assigned."""

    def __init__(self, *ports, name):
        self.service_name = name
        self.service_config_to_test = SimpleNamespace(ports=list(ports))

    @property
    def ports(self):
        return self.service_config_to_test.ports


def test_mappings_that_cannot_be_applied_name_the_first_conflict(
    manager, fake_host, monkeypatch
):
    # Both conflicts find an alternative, but writing b's new mappings raises,
    # so the moves are not applied and the first conflict is the one named
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr=""),
    )
    fake_host.busy.update({20000, 30000})
    services = [
        _service("20000:4443/tcp", name="a"),
        _ServiceWhosePortsCannotBeSet("30000:4443/udp", name="b"),
    ]

    with _recorded_lines(manager) as lines:
        with pytest.raises(PortConflictException) as caught:
            manager.check_port_availability(services)

    assert "port 20000/tcp is already in use" in str(caught.value)
    assert caught.value.context == {
        "port": 20000,
        "service": "a",
        "protocol": "tcp",
    }
    assert "Failed to apply dynamic port mappings" in lines
    assert not any(line.startswith("Assigned alternative port") for line in lines)
