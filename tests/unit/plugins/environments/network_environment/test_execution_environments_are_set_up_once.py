"""A network environment sets up each declared execution environment once, or refuses.

Docker Compose sets each execution environment up on each service exactly
once, with that one service, and a failed setup raises. Localhost and Shadow
cannot apply one: a test that declares one stops with a ConfigurationException
naming it, before Localhost builds its environment image or Shadow adapts a
service.
"""

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.core.exceptions.fast_fail import ConfigurationException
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


def service(name, tester=False):
    """A service manager with the members the compose render reads."""
    return SimpleNamespace(
        service_name=name,
        implementation_name="picoquic",
        docker_image_tag="picoquic-rfc9000:latest",
        environments={},
        volumes=[],
        run_cmd={"run_cmd": {"working_dir": "/app"}},
        is_tester=lambda: tester,
        service_config_to_test=SimpleNamespace(
            secondary_endpoints={}, ports=[], generate_new_certificates=False
        ),
    )


def execution_environment(sub_type, side_effect=None):
    """A stand-in execution environment, named for its type, that records setups."""
    env = MagicMock(name=sub_type)
    env.env_sub_type = sub_type
    env.setup_environment.side_effect = side_effect
    return env


def compose_environment(tmp_path, services, execution_environments):
    """A Docker Compose environment holding the services and execution environments."""
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(tmp_path),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.initialize(None, tmp_path, events, None)
    env.update_environment(
        execution_environment=execution_environments,
        global_config=None,
        plugin_manager=MagicMock(),
        services_managers=services,
        test_config=None,
    )

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    env.generate_entrypoint_with_structured_args = write_entrypoint
    return env


def generate(env, tmp_path):
    """Run generate_environment_services as setup_environment does."""
    with patch("panther.core.docker_builder.DockerBuilder") as builder:
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        env.generate_environment_services(
            paths={
                "output_dir": str(tmp_path),
                "log_dir": str(tmp_path / "logs"),
                "template_dir": "t",
            },
            timestamp="run_timestamp",
        )


def test_compose_sets_each_environment_up_once_per_service_with_that_service(
    tmp_path,
):
    server, client = service("server"), service("client", tester=True)
    strace, gdb = execution_environment("strace"), execution_environment("gdb")
    env = compose_environment(tmp_path, [server, client], [strace, gdb])

    generate(env, tmp_path)

    for execution_env in (strace, gdb):
        calls = execution_env.setup_environment.call_args_list
        assert [call.kwargs["services_managers"] for call in calls] == [
            [server],
            [client],
        ]
        assert {call.kwargs["timestamp"] for call in calls} == {"run_timestamp"}
    assert Path(env.services_network_config_file_path).exists()


def test_compose_raises_the_failed_setup_and_renders_no_compose_file(tmp_path):
    failure = RuntimeError("strace setup failed")
    strace = execution_environment("strace", side_effect=failure)
    env = compose_environment(tmp_path, [service("server")], [strace])

    with pytest.raises(RuntimeError) as raised:
        generate(env, tmp_path)

    assert raised.value is failure
    assert strace.setup_environment.call_count == 1
    assert not Path(env.services_network_config_file_path).exists()


def test_compose_names_the_failing_environment_at_info(tmp_path, caplog):
    strace = execution_environment("strace", side_effect=RuntimeError("setup failed"))
    env = compose_environment(tmp_path, [service("server")], [strace])
    # The environment's logger does not propagate: capture it directly.
    env.logger.addHandler(caplog.handler)
    try:
        with pytest.raises(RuntimeError):
            generate(env, tmp_path)
    finally:
        env.logger.removeHandler(caplog.handler)

    assert any(
        "strace" in record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.INFO
    )


def test_setup_execution_plugins_with_nothing_declared_on_a_fresh_environment(
    tmp_path,
):
    env = DockerComposeEnvironment(
        DockerComposeConfig(),
        str(tmp_path),
        "network_environment",
        "docker_compose",
        EventManager(),
    )

    assert env.setup_execution_plugins("run_timestamp") is None


def test_setup_execution_plugins_defaults_to_every_service(tmp_path):
    server, client = service("server"), service("client", tester=True)
    strace = execution_environment("strace")
    env = compose_environment(tmp_path, [server, client], [strace])

    env.setup_execution_plugins("run_timestamp")

    strace.setup_environment.assert_called_once()
    assert strace.setup_environment.call_args.kwargs["services_managers"] == [
        server,
        client,
    ]


@pytest.mark.parametrize(
    "env_class, config_class, sub_type, declared",
    [
        (
            LocalhostSingleContainerEnvironment,
            LocalhostSingleContainerConfig,
            "localhost_single_container",
            ("strace", "gdb"),
        ),
        (ShadowNsEnvironment, ShadowNSConfig, "shadow_ns", ("gdb", "memcheck")),
    ],
    ids=["localhost_single_container", "shadow_ns"],
)
def test_localhost_and_shadow_refuse_a_declared_execution_environment(
    tmp_path, env_class, config_class, sub_type, declared, caplog
):
    env = env_class(
        config_class(),
        str(tmp_path),
        "network_environment",
        sub_type,
        EventManager(),
    )
    env.build_base_service_image = MagicMock()
    first, second = (execution_environment(name) for name in declared)
    server = service("server")
    server.adapt_environment_paths = MagicMock()
    # The members the base prepare reads, so it succeeds as it does in a real run.
    server.is_client = lambda: False
    server.is_server = lambda: True
    server.run_cmd["pre_run_cmds"] = []
    server.run_cmd["post_compile_cmds"] = []

    # The environment's logger does not propagate: capture it directly.
    env.logger.addHandler(caplog.handler)
    try:
        with pytest.raises(ConfigurationException) as raised:
            env.setup_environment(
                services_managers=[server],
                test_config=SimpleNamespace(name="declares two"),
                global_config=None,
                timestamp="run_timestamp",
                plugin_manager=MagicMock(),
                execution_environment=[first, second],
            )
    finally:
        env.logger.removeHandler(caplog.handler)

    logged = [record.getMessage() for record in caplog.records]
    assert "Environment prepared successfully" in logged
    message = str(raised.value)
    assert declared[0] in message and declared[1] in message
    assert sub_type in message
    assert raised.value.context["field"] == "execution_environment"
    first.setup_environment.assert_not_called()
    second.setup_environment.assert_not_called()
    server.adapt_environment_paths.assert_not_called()
    if sub_type == "localhost_single_container":
        env.build_base_service_image.assert_not_called()
    if sub_type == "shadow_ns":
        # Neither declared environment is on Shadow's incompatibility list, so
        # the generic refusal fires, not the incompatibility one.
        assert "cannot apply" in message
        assert "incompatib" not in message
