"""A test whose environment could not be prepared ends at its set-up.

Under Docker Compose, Localhost and Shadow the preparation's own error leaves
setup_environment, so nothing is rendered or built and no container is started.
The environment logs that error once, under its own name, and sends it with its
setup failed event.
"""

import re
from collections import UserList
from unittest.mock import patch

import pytest
from omegaconf import OmegaConf

from panther.core.exceptions.fast_fail import (
    ConfigurationException,
    PantherException,
    PortConflictException,
    ResourceExhaustionException,
)
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.localhost_single_container import (  # noqa: E501
    localhost_single_container,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.shadow_ns import shadow_ns
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    ShadowNSConfig,
)

COMPOSE, LOCALHOST = "docker_compose", "localhost_single_container"
CLASSES = {
    COMPOSE: (DockerComposeEnvironment, DockerComposeConfig),
    LOCALHOST: (
        localhost_single_container.LocalhostSingleContainerEnvironment,
        LocalhostSingleContainerConfig,
    ),
    "shadow_ns": (shadow_ns.ShadowNsEnvironment, ShadowNSConfig),
}
# What each environment renders for the containers it starts
RENDERED = {
    COMPOSE: "docker_compose.yml",
    LOCALHOST: "run.sh",
    "shadow_ns": "shadow.yml",
}
# An error of each kind: its class and what it is made with
KINDS = {
    "port": (PortConflictException, ("a port is taken", 4443, "server")),
    "resource": (ResourceExhaustionException, ("no room", "disk", 1.0, 2.0)),
    "configuration": (ConfigurationException, ("a value", "", "role", "bad")),
    "plugin": (LookupError, ("the plugin's own error",)),
}
SERVICE = """      {name}:
        timeout: 60
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: {role}
        ports: []
"""
SERVICES = SERVICE.format(name="server", role="server") + SERVICE.format(
    name="client", role="client\n          target: server"
)
under_each_environment = pytest.mark.parametrize("environment", list(CLASSES))


class SetUp:
    """One pair's environment on the stand-in Docker, not set up yet.

    Attributes:
        name: The environment's type.
        env: The environment.
        logs: The folder that holds the services' log folders.
        managers: The service managers, by their names.
        daemon: The stand-in Docker.
        errors: What the environment logged as ERROR.
        failures: The error message of each setup failed event it sent.
        launched: One entry for each time the containers were started.
        refused_by_host: What Docker Compose's check of the ports and of the disk
            raises, by the error's kind.
    """

    def __init__(self, stand_in, tmp_path, environment):
        """Load the test and make its environment."""
        self.name = environment
        environment_class, config_class = CLASSES[environment]
        loaded = stand_in.load_test(tmp_path, environment, SERVICES)
        self.env = environment_class(
            config_class(**loaded.test.network_environment.model_dump()),
            str(loaded.out),
            "network_environment",
            environment,
            loaded.events,
        )
        self.env.initialize(
            loaded.test, loaded.out, loaded.events, loaded.setup["global_config"]
        )
        self.logs = loaded.out / "logs"
        self.logs.mkdir(exist_ok=True)
        self.managers, self.setup = loaded.managers, loaded.setup
        self.daemon = stand_in.LocalhostDocker(*stand_in.service_images(loaded))
        self.errors, self.failures, self.launched = [], [], []
        self.refused_by_host = {}
        self._standing_in = lambda: stand_in.standing_in(self.daemon)

    def start(self):
        """Set the environment up and start its containers, as a test case does."""
        env = self.env
        patches = [
            patch.object(env.logger, "error", self.errors.append),
            patch.object(
                env.event_emitter,
                "emit_environment_setup_failed",
                lambda **event: self.failures.append(event["error_message"]),
            ),
            patch.object(
                env, "launch_environment_services", lambda: self.launched.append(env)
            ),
        ]
        if isinstance(env, DockerComposeEnvironment):
            patches += [
                patch.object(
                    env.port_manager,
                    "check_port_availability",
                    side_effect=self.refused_by_host.get("port"),
                ),
                patch.object(
                    env.output_manager,
                    "check_disk_space",
                    side_effect=self.refused_by_host.get("resource"),
                ),
            ]
        with self._standing_in():
            for item in patches:
                item.start()
            try:
                env.setup_environment(**self.setup)
                env.run()
            finally:
                for item in patches:
                    item.stop()

    def made(self):
        """Return what the set-up rendered for the containers and the images built."""
        rendered = self.env.output_dir / RENDERED[self.name]
        return [rendered.name] * rendered.exists() + self.daemon.built

    def assert_ended_with(self, text, *earlier):
        """Assert that nothing was made or started and that the text is told once.

        Args:
            text: The error's text.
            earlier: What the environment logged as ERROR before it.
        """
        assert self.launched == []
        assert self.made() == []
        assert self.errors == [
            *earlier,
            f"Environment setup failed for {self.name} environment: {text}",
        ]
        assert self.failures == [text]


@under_each_environment
def test_a_sound_pair_is_set_up_and_started(stand_in, tmp_path, environment):
    """The control: the file and the start that the other tests find missing."""
    pair = SetUp(stand_in, tmp_path, environment)

    pair.start()

    assert len(pair.launched) == 1
    assert RENDERED[environment] in pair.made()
    assert (pair.errors, pair.failures) == ([], [])
    for name in pair.managers:
        assert (pair.logs / name).is_dir()


@under_each_environment
@pytest.mark.parametrize("name", ["server", "client"])
def test_a_log_folder_that_cannot_be_made_ends_the_set_up(
    stand_in, tmp_path, environment, name
):
    """A link to nowhere is in the folder's place, which stops root as well."""
    pair = SetUp(stand_in, tmp_path, environment)
    folder = pair.logs / name
    folder.symlink_to(tmp_path / "nowhere" / "at-all")

    with pytest.raises(FileExistsError, match=re.escape(str(folder))) as raised:
        pair.start()

    pair.assert_ended_with(str(raised.value))


@under_each_environment
@pytest.mark.parametrize("kind", list(KINDS))
def test_an_error_of_any_kind_leaves_the_preparation_as_it_was_raised(
    stand_in, tmp_path, environment, kind
):
    """A run decides by the error's kind whether it goes on with its next test."""
    pair = SetUp(stand_in, tmp_path, environment)
    error_class, arguments = KINDS[kind]
    error = error_class(*arguments)

    with patch.object(pair.managers["client"], "is_client", side_effect=error):
        with pytest.raises(error_class) as raised:
            pair.start()

    assert raised.value is error
    pair.assert_ended_with(str(error))


@pytest.mark.parametrize("kind", ["port", "resource"])
def test_a_refused_host_check_is_named_as_one(stand_in, tmp_path, kind):
    """Docker Compose alone checks the ports and the disk before it prepares."""
    pair = SetUp(stand_in, tmp_path, COMPOSE)
    error_class, arguments = KINDS[kind]
    error = pair.refused_by_host[kind] = error_class(*arguments)

    with pytest.raises(error_class) as raised:
        pair.start()

    assert raised.value is error
    pair.assert_ended_with(str(error), f"Pre-deployment check failed: {error}")


@under_each_environment
def test_an_interrupt_leaves_the_preparation_without_a_failure(
    stand_in, tmp_path, environment
):
    """The user stopped the run: no environment failed."""
    pair = SetUp(stand_in, tmp_path, environment)
    is_client = patch.object(pair.managers["client"], "is_client")

    with is_client as asked, pytest.raises(KeyboardInterrupt):
        asked.side_effect = KeyboardInterrupt
        pair.start()

    assert (pair.launched, pair.made()) == ([], [])
    assert (pair.errors, pair.failures) == ([], [])


@under_each_environment
@pytest.mark.parametrize("commands", [(), {}], ids=["tuple", "mapping"])
def test_a_phase_that_is_no_list_is_named_with_its_service(
    stand_in, tmp_path, environment, commands
):
    """The client's waits cannot be added to such a post-compile phase."""
    pair = SetUp(stand_in, tmp_path, environment)
    client = pair.managers["client"]

    with patch.object(client, "generate_post_compile_commands", return_value=commands):
        with pytest.raises(PantherException) as raised:
            pair.start()

    assert raised.value.context["service_name"] == "client"
    shape = type(commands).__name__
    pair.assert_ended_with(
        "Service 'client': Command 'post_compile_cmds' must be list, string, or "
        f"ShellCommand, got {shape}",
        # The packet capture passes over a service that it cannot be added to
        "Failed to add packet capture for service client: Expected list at "
        f"'root.post_compile_cmds', got {shape}.",
    )


@pytest.mark.parametrize("environment", [LOCALHOST, "shadow_ns"])
@pytest.mark.parametrize(
    "list_like", [UserList, OmegaConf.create], ids=["UserList", "ListConfig"]
)
def test_a_phase_that_is_like_a_list_is_set_up(
    stand_in, tmp_path, environment, list_like
):
    """The waits can be added to it. Docker Compose refuses it when it renders."""
    pair = SetUp(stand_in, tmp_path, environment)
    client = pair.managers["client"]
    step = "echo a step of the plugin"
    client.run_cmd = {**client.run_cmd, "post_compile_cmds": list_like([step])}

    pair.start()

    assert len(pair.launched) == 1
    assert RENDERED[environment] in pair.made()
    assert (pair.errors, pair.failures) == ([], [])
    first, wait = client.run_cmd["post_compile_cmds"]
    assert first == step
    assert "/app/coordination/server_ready_" in wait
