"""Shadow's general block renders from the environment's typed general config.

Each host's address and start time render from its service's role, which is a
lowercase str or a ProtocolRole member. A None role renders as the client, as
the manager's role property reads it; any other value that is neither a str nor
has a name reads as an empty role and renders with the server's address and
start time; the server's address is the one the network resolver assigns it.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from pydantic import ValidationError

from panther.config import ConfigurationManager
from panther.config.core.models.service import ProtocolRole
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    GeneralConfig,
    ShadowNSConfig,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_ns import (
    ShadowNsEnvironment,
)

SERVER_SERVICE = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {"name": "quic", "version": "rfc9000", "role": "server"},
}
CLIENT_SERVICE = {
    "implementation": {"name": "picoquic", "type": "iut"},
    "protocol": {
        "name": "quic",
        "version": "rfc9000",
        "role": "client",
        "target": "server",
    },
}


def write_config(tmp_path: Path, general: dict, services: dict | None = None) -> Path:
    """Write a one-test Shadow experiment config.

    Args:
        tmp_path: The directory the config and its outputs go to.
        general: The environment's ``general`` block; empty to leave it out.
        services: The test's services by name, or None for one server named
            ``server``.

    Returns:
        The config file's path.
    """
    environment = {"type": "shadow_ns"}
    if general:
        environment["general"] = general
    config = {
        "logging": {"level": "INFO"},
        "paths": {"output_dir": str(tmp_path / "outputs")},
        "docker": {"force_build_docker_image": False},
        "tests": [
            {
                "name": "shadow_general",
                "network_environment": environment,
                "services": services or {"server": SERVER_SERVICE},
                "steps": {"wait": 5},
            }
        ],
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


def render_shadow_config(tmp_path: Path, general: dict) -> str:
    """Load a config and render Shadow's config the way a test run does."""
    global_config, experiment = ConfigurationManager().load_full_config(
        str(write_config(tmp_path, general))
    )
    test = experiment.tests[0]
    # The plugin factory builds the environment's config from the loaded block.
    env_config = ShadowNSConfig(**test.network_environment.model_dump())
    events = EventManager()
    try:
        env = ShadowNsEnvironment(
            env_config,
            str(tmp_path / "run"),
            "network_environment",
            "shadow_ns",
            events,
        )
        env.initialize(test, str(tmp_path / "run"), events, global_config)
        env.setup_environment(
            services_managers=[],
            test_config=test,
            global_config=global_config,
            timestamp="t",
            plugin_manager=None,
            execution_environment=[],
        )
        return Path(env.services_network_config_file_path).read_text()
    finally:
        EventManager.reset_instance()


def general_lines(text: str) -> list:
    """Return the rendered config's lines from `general:` up to `experimental:`."""
    start = text.index("general:\n")
    return text[start : text.index("experimental:")].splitlines()


def value_of(lines: list, key: str) -> str:
    """Return the text after `<key>: ` on the one line that sets it."""
    found = [line for line in lines if line.strip().startswith(f"{key}:")]
    assert len(found) == 1, found
    return found[0].split(":", 1)[1].strip()


@pytest.mark.parametrize(
    "stop_time, rendered",
    [
        pytest.param(100, "100s", id="integer-seconds"),
        pytest.param("45s", "45s", id="seconds-string"),
    ],
)
def test_the_rendered_stop_time_is_the_configured_one(tmp_path, stop_time, rendered):
    lines = general_lines(render_shadow_config(tmp_path, {"stop_time": stop_time}))

    assert value_of(lines, "stop_time") == rendered


def test_an_omitted_stop_time_renders_the_default(tmp_path):
    lines = general_lines(render_shadow_config(tmp_path, {}))

    assert value_of(lines, "stop_time") == "300s"


def test_the_stop_comment_names_the_rendered_stop_time(tmp_path):
    lines = general_lines(render_shadow_config(tmp_path, {"stop_time": 100}))

    assert "  # stop after  100s of simulated time" in lines


@pytest.mark.parametrize(
    "general, rendered",
    [
        pytest.param({"model_unblocked_syscall_latency": True}, "true", id="true"),
        pytest.param({"model_unblocked_syscall_latency": False}, "false", id="false"),
        pytest.param({}, "false", id="omitted"),
    ],
)
def test_the_latency_option_renders_as_a_yaml_bool(tmp_path, general, rendered):
    lines = general_lines(render_shadow_config(tmp_path, general))

    assert value_of(lines, "model_unblocked_syscall_latency") == rendered


def test_the_rendered_general_block_reads_back_typed(tmp_path):
    text = render_shadow_config(
        tmp_path, {"stop_time": 120, "model_unblocked_syscall_latency": True}
    )
    general = yaml.safe_load("\n".join(general_lines(text)))["general"]

    assert general == {"stop_time": "120s", "model_unblocked_syscall_latency": True}


def test_a_latency_value_that_is_not_a_bool_is_refused():
    with pytest.raises(ValidationError, match="model_unblocked_syscall_latency"):
        GeneralConfig(model_unblocked_syscall_latency="sometimes")


def load_general(tmp_path: Path, general: dict) -> dict:
    """Load a config as `panther run` does; return the test's general block."""
    _, experiment = ConfigurationManager().load_full_config(
        str(write_config(tmp_path, general))
    )
    return experiment.tests[0].network_environment.general


def test_loading_a_latency_value_that_is_not_a_bool_is_refused(tmp_path):
    with pytest.raises(
        ValidationError, match="general.model_unblocked_syscall_latency"
    ):
        load_general(tmp_path, {"model_unblocked_syscall_latency": "sometimes"})


@pytest.mark.parametrize(
    "stop_time, typed",
    [
        pytest.param(100, "100s", id="integer"),
        pytest.param("100", "100s", id="digit-string"),
        pytest.param("100s", "100s", id="seconds"),
        pytest.param("45s", "45s", id="other-seconds"),
    ],
)
def test_loading_a_well_formed_stop_time_keeps_it(tmp_path, stop_time, typed):
    assert load_general(tmp_path, {"stop_time": stop_time})["stop_time"] == typed


@pytest.mark.parametrize(
    "general",
    [
        pytest.param({"stop_time": 100}, id="integer"),
        pytest.param({"stop_time": "100s"}, id="seconds"),
        pytest.param({}, id="omitted"),
    ],
)
def test_a_loaded_stop_time_survives_the_plugin_factorys_rebuild(tmp_path, general):
    _, experiment = ConfigurationManager().load_full_config(
        str(write_config(tmp_path, general))
    )
    block = experiment.tests[0].network_environment
    # The plugin factory builds the environment's config again from the
    # loaded block's dict, which runs the stop_time validator a second time.
    rebuilt = ShadowNSConfig(**block.model_dump())

    assert rebuilt.general.stop_time == block.general["stop_time"]


@pytest.mark.parametrize(
    "stop_time",
    [
        pytest.param(True, id="bool"),
        pytest.param(-5, id="negative-int"),
        pytest.param("1m", id="minutes"),
        pytest.param("500ms", id="milliseconds"),
        pytest.param("1.5s", id="decimal-seconds"),
        pytest.param("#s", id="yaml-comment"),
        pytest.param("fives", id="word"),
        pytest.param("abc: xs", id="yaml-mapping"),
        pytest.param("10 s", id="inner-space"),
    ],
)
def test_loading_a_stop_time_that_is_not_whole_seconds_is_refused(tmp_path, stop_time):
    with pytest.raises(ValidationError, match="general.stop_time must be"):
        load_general(tmp_path, {"stop_time": stop_time})


def test_the_latency_field_name_is_outside_pydantics_protected_namespaces():
    # Before pydantic 2.10 the default protected namespace was 'model_', and a
    # field named model_... warned at import.
    assert GeneralConfig.model_config.get("protected_namespaces") == ()


def render_hosts(tmp_path: Path, roles: dict) -> dict:
    """Render Shadow's config for services with the given roles.

    The environment's own template engine renders the template with service
    manager stand-ins, so a role can be any value, one no configuration gives
    included.

    Args:
        tmp_path: The directory the config and the render go to.
        roles: Each service manager's role by service name, in render order. A
            service named ``client`` is configured as a client of ``server``,
            any other as a server.

    Returns:
        The rendered ``hosts`` mapping, by host name.
    """
    services = {
        name: CLIENT_SERVICE if name == "client" else SERVER_SERVICE for name in roles
    }
    _, experiment = ConfigurationManager().load_full_config(
        str(write_config(tmp_path, {}, services))
    )
    test = experiment.tests[0]
    env_config = ShadowNSConfig(**test.network_environment.model_dump())
    managers = [
        SimpleNamespace(
            service_name=name,
            role=role,
            environments={},
            run_cmd={
                "run_cmd": {
                    "working_dir": "/opt/picoquic",
                    "command_binary": "picoquicdemo",
                    "command_args": "-p 4443",
                }
            },
        )
        for name, role in roles.items()
    ]
    events = EventManager()
    try:
        env = ShadowNsEnvironment(
            env_config,
            str(tmp_path / "run"),
            "network_environment",
            "shadow_ns",
            events,
        )
        text = env.jinja_env.get_template("shadow-template.jinja").render(
            services=managers,
            test_config=test,
            additional_param={
                "stop_time": env_config.general.stop_time,
                "model_unblocked_syscall_latency": (
                    env_config.general.model_unblocked_syscall_latency
                ),
                "network_graph_type": env_config.network.graph.type,
                "network_graph_gml": env_config.network.graph_gml(),
            },
            resolve_environment=env.resolve_environment_variables,
        )
    finally:
        EventManager.reset_instance()
    return yaml.safe_load(text)["hosts"]


@pytest.mark.parametrize(
    "role, ip_addr, start_time",
    [
        pytest.param("client", "11.0.0.2", "10s", id="str-client"),
        pytest.param(ProtocolRole.CLIENT, "11.0.0.2", "10s", id="enum-client"),
        pytest.param("server", "11.0.0.1", "1s", id="str-server"),
        pytest.param(ProtocolRole.SERVER, "11.0.0.1", "1s", id="enum-server"),
    ],
)
def test_a_host_renders_from_a_str_role_as_well_as_an_enum(
    tmp_path, role, ip_addr, start_time
):
    host = render_hosts(tmp_path, {"server": role})["server"]

    assert host["ip_addr"] == ip_addr
    assert host["processes"][0]["start_time"] == start_time


@pytest.mark.parametrize(
    "role, ip_addr, start_time",
    [
        pytest.param("Client", "11.0.0.2", "10s", id="mixed-case-client"),
        pytest.param(ProtocolRole.PEER, "11.0.0.1", "1s", id="enum-peer"),
        pytest.param("peer", "11.0.0.1", "1s", id="str-peer"),
        pytest.param(False, "11.0.0.1", "1s", id="false"),
        pytest.param(0, "11.0.0.1", "1s", id="zero"),
    ],
)
def test_only_a_client_role_in_any_case_renders_as_the_client(
    tmp_path, role, ip_addr, start_time
):
    host = render_hosts(tmp_path, {"server": role})["server"]

    assert host["ip_addr"] == ip_addr
    assert host["processes"][0]["start_time"] == start_time


def test_no_role_renders_as_the_client(tmp_path):
    host = render_hosts(tmp_path, {"server": None})["server"]

    assert host["ip_addr"] == "11.0.0.2"
    assert host["processes"][0]["start_time"] == "10s"


def test_a_client_and_a_server_in_one_render_each_get_their_own_host(tmp_path):
    # Each host reads its own service's role, whatever the other services'.
    hosts = render_hosts(tmp_path, {"client": "client", "server": ProtocolRole.SERVER})

    assert hosts["client"]["ip_addr"] == "11.0.0.2"
    assert hosts["client"]["processes"][0]["start_time"] == "10s"
    assert hosts["server"]["ip_addr"] == "11.0.0.1"
    assert hosts["server"]["processes"][0]["start_time"] == "1s"
