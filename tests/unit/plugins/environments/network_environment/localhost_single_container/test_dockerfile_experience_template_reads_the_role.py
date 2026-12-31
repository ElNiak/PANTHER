"""The Localhost Dockerfile writes each service's role, lowercased, as ROLE.

A loaded config's role is a lowercase str, which the service manager copies; a
stand-in manager may hold a ProtocolRole member or None instead. Each service's
build stage sets ROLE from the role before the service's own environment
variables. A None role reads as client, as the manager's role property reads
it; any other value that is neither a str nor has a name reads as an empty
role. The image runs only run.sh, which runs each service's post-run commands,
whether a service's type is a str or carries a name.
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


class _ManagerStub:
    """The attributes of a service manager that the Dockerfile template reads."""

    def __init__(self, service_name, role, post_run_cmds):
        self.service_name = service_name
        self.role = role
        self.docker_image_tag = f"{service_name}-image:latest"
        self.service_config_to_test = SimpleNamespace(ports=[])
        self.environments = {}
        self.run_cmd = {
            "run_cmd": {"working_dir": "/opt"},
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "post_run_cmds": list(post_run_cmds),
        }


def render_dockerfile(tmp_path, role, implementation_type="iut", post_run_cmds=()):
    """Render the Localhost Dockerfile for one service with ``role``.

    Args:
        tmp_path: The environment's output directory.
        role: The service manager's role: a str, a ProtocolRole member, None
            or another value a stand-in may hold.
        implementation_type: The service's configured implementation type; a
            loaded config holds a str.
        post_run_cmds: The commands the service runs after its run.

    Returns:
        The rendered Dockerfile's lines, stripped.
    """
    manager = _ManagerStub("picoquic_client", role, post_run_cmds)
    test_config = SimpleNamespace(
        services={
            "picoquic_client": SimpleNamespace(
                implementation=SimpleNamespace(type=implementation_type)
            )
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
        text = env.jinja_env.get_template("Dockerfile.experience.jinja").render(
            services=[manager],
            test_config=test_config,
            additional_param={"base_image": "base:latest"},
        )
    finally:
        EventManager.reset_instance()
    return [line.strip() for line in text.splitlines()]


@pytest.mark.parametrize(
    "role, written",
    [
        pytest.param("client", "client", id="str-client"),
        pytest.param("server", "server", id="str-server"),
        pytest.param("Client", "client", id="mixed-case-client"),
        pytest.param(ProtocolRole.CLIENT, "client", id="enum-client"),
        pytest.param(ProtocolRole.PEER, "peer", id="enum-peer"),
        pytest.param(None, "client", id="none"),
        pytest.param(False, "", id="false"),
        pytest.param(0, "", id="zero"),
        pytest.param(True, "", id="true"),
        pytest.param(1, "", id="one"),
    ],
)
def test_a_role_is_written_lowercase_as_role(tmp_path, role, written):
    lines = render_dockerfile(tmp_path, role)

    role_lines = [line for line in lines if line.startswith("ENV ROLE=")]
    assert role_lines[0] == f'ENV ROLE="{written}"'


@pytest.mark.parametrize(
    "implementation_type",
    [
        pytest.param("iut", id="str-type"),
        pytest.param(SimpleNamespace(name="iut"), id="type-with-a-name"),
    ],
)
def test_the_image_leaves_the_post_run_commands_to_run_sh(
    tmp_path, implementation_type
):
    # A loaded config's type is a str; a stand-in's may carry a name.
    lines = render_dockerfile(
        tmp_path,
        "server",
        implementation_type,
        ["cp /opt/picoquic/out.log /app/logs/;"],
    )

    entrypoints = [line for line in lines if line.startswith("ENTRYPOINT")]
    assert len(entrypoints) == 1
    assert "./run.sh" in entrypoints[0]
    assert not [line for line in lines if "/out.log" in line]
    assert "COPY --from=picoquic_client_stage /opt /opt/picoquic_client" in lines
