"""The Localhost run.sh reads each service's role, a str or a ProtocolRole member.

A loaded config's role is a lowercase str, which the service manager copies; a
stand-in manager may hold a ProtocolRole member or None instead. The script
exports the role, lowercased, as ROLE and delays a client's start so that its
server is up first. A None role reads as client, as the manager's role property
reads it; any other value that is neither a str nor has a name reads as an
empty role, which is not delayed. A service that is not a tester starts from
its own folder under /opt/, whether its type is a str or carries a name.
"""

from types import SimpleNamespace

import pytest

from panther.config.core.models.service import ProtocolRole
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.localhost_single_container.localhost_single_container import (  # noqa: E501
    LocalhostSingleContainerEnvironment,
)

CLIENT_DELAY = "sleep 5;  # Delay to ensure server is ready"


def render_run_sh_for(tmp_path, roles, implementation_type="iut"):
    """Render run.sh for services with the given roles, in order.

    The environment's own template engine renders the template with the
    service list the script loops over, so that a stand-in manager can hold a
    role a loaded config cannot.

    Args:
        tmp_path: The environment's output directory.
        roles: Each service manager's role by service name: a str, a
            ProtocolRole member, None or another value a stand-in may hold.
        implementation_type: Every service's configured implementation type;
            a loaded config holds a str.

    Returns:
        The rendered script's lines, stripped.
    """
    managers = [
        SimpleNamespace(
            service_name=name,
            role=role,
            environments={},
            run_cmd={
                "run_cmd": {
                    "working_dir": "/opt/picoquic",
                    "command_binary": "picoquicdemo",
                    "command_args": "localhost 4443",
                    "timeout": 10,
                    "environment": {},
                },
                "pre_run_cmds": [],
            },
        )
        for name, role in roles.items()
    ]
    test_config = SimpleNamespace(
        services={
            name: SimpleNamespace(
                implementation=SimpleNamespace(type=implementation_type)
            )
            for name in roles
        }
    )
    events = EventManager()
    try:
        env = LocalhostSingleContainerEnvironment(
            LocalhostSingleContainerConfig(),
            str(tmp_path),
            "network_environment",
            "localhost_single_container",
            events,
        )
        text = env.jinja_env.get_template("run.sh.jinja").render(
            services_with_outputs=[
                {
                    "service": manager,
                    "output_file_paths": {},
                    "output_redirections": {},
                }
                for manager in managers
            ],
            test_config=test_config,
        )
    finally:
        EventManager.reset_instance()
    return [line.strip() for line in text.splitlines()]


def render_run_sh(tmp_path, role):
    """Render run.sh for one service, ``picoquic_client``, with ``role``.

    Args:
        tmp_path: The environment's output directory.
        role: The service manager's role: a str, a ProtocolRole member, None
            or another value a stand-in may hold.

    Returns:
        The rendered script's lines, stripped.
    """
    return render_run_sh_for(tmp_path, {"picoquic_client": role})


@pytest.mark.parametrize(
    "role, delayed",
    [
        pytest.param("client", True, id="str-client"),
        pytest.param(ProtocolRole.CLIENT, True, id="enum-client"),
        pytest.param("server", False, id="str-server"),
        pytest.param(ProtocolRole.SERVER, False, id="enum-server"),
        pytest.param("Client", True, id="mixed-case-client"),
        pytest.param("peer", False, id="str-peer"),
        pytest.param(ProtocolRole.PEER, False, id="enum-peer"),
        pytest.param(None, True, id="none"),
        pytest.param(False, False, id="false"),
        pytest.param(0, False, id="zero"),
        pytest.param(True, False, id="true"),
        pytest.param(1, False, id="one"),
    ],
)
def test_a_client_starts_after_a_delay_whatever_the_kind_of_role(
    tmp_path, role, delayed
):
    lines = render_run_sh(tmp_path, role)

    assert (CLIENT_DELAY in lines) is delayed


@pytest.mark.parametrize(
    "role, exported",
    [
        pytest.param("client", "client", id="str-client"),
        pytest.param("Client", "client", id="mixed-case-client"),
        pytest.param("CLIENT", "client", id="upper-case-client"),
        pytest.param(ProtocolRole.CLIENT, "client", id="enum-client"),
        pytest.param(ProtocolRole.PEER, "peer", id="enum-peer"),
        pytest.param("server", "server", id="str-server"),
        pytest.param("peer", "peer", id="str-peer"),
        pytest.param(False, "", id="false"),
        pytest.param(0, "", id="zero"),
        pytest.param(True, "", id="true"),
        pytest.param(1, "", id="one"),
    ],
)
def test_a_role_is_exported_lowercase(tmp_path, role, exported):
    lines = render_run_sh(tmp_path, role)

    assert f'export ROLE="{exported}"' in lines


def test_no_role_is_exported_as_client(tmp_path):
    lines = render_run_sh(tmp_path, None)

    assert 'export ROLE="client"' in lines


@pytest.mark.parametrize(
    "implementation_type",
    [
        pytest.param("iut", id="str-type"),
        pytest.param(SimpleNamespace(name="iut"), id="type-with-a-name"),
    ],
)
def test_a_service_that_is_not_a_tester_starts_in_its_own_folder(
    tmp_path, implementation_type
):
    # A loaded config's type is a str; a stand-in's may carry a name.
    lines = render_run_sh_for(
        tmp_path, {"picoquic_client": "client"}, implementation_type
    )

    assert 'cd "/opt/picoquic_client/picoquic" || {' in lines


def test_a_server_and_a_client_in_one_render_each_read_their_own_role(tmp_path):
    # Each loop iteration reads its own service's role, whatever the others'.
    lines = render_run_sh_for(
        tmp_path, {"picoquic_server": "server", "picoquic_client": "client"}
    )

    for name, role in (("picoquic_server", "server"), ("picoquic_client", "client")):
        setting = lines.index(f'log "Setting environment for {name}..."')
        assert lines[setting + 1] == f'export ROLE="{role}"'
    assert lines.count(CLIENT_DELAY) == 1
    client_start = lines.index('log "Starting picoquic_client..."')
    server_start = lines.index('log "Starting picoquic_server..."')
    delay = lines.index(CLIENT_DELAY)
    assert server_start < client_start < delay
