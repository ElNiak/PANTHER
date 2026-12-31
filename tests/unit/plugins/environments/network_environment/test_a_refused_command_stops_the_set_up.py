"""A command that the command check refuses stops the set-up in each environment.

The first tests set a pair of services up under Localhost, Shadow and Docker
Compose, each on a stand-in Docker, with one more pre-run command. The others
ask a manager for its commands, as each environment does, and read the error.
"""

import copy
import logging
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

SECRET = "pa55-of-the-test"
OPEN_QUOTE = f'./login --password {SECRET} "hello'
OPEN_QUOTE_REASON = "Unbalanced double quotes"
FALLBACK_LINE = "Failed to process complete command structure"
UNCLOSED_LINE = "Incomplete shell construct detected"


class Lines(logging.Handler):
    """Keep the text of every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.texts = []

    def emit(self, record):
        self.texts.append(record.getMessage())


def set_up_localhost(stand_in, tmp_path, prepare, daemon):
    """Set a Localhost pair up and return the text of its run.sh."""
    from panther.plugins.environments.network_environment.localhost_single_container import (  # noqa: E501
        localhost_single_container as module,
    )
    from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
        LocalhostSingleContainerConfig,
    )

    loaded = stand_in.load_test(
        tmp_path, "localhost_single_container", "picoquic-pair", prepare=prepare
    )
    env = module.LocalhostSingleContainerEnvironment(
        LocalhostSingleContainerConfig(**loaded.test.network_environment.model_dump()),
        str(loaded.out),
        "network_environment",
        "localhost_single_container",
        loaded.events,
    )
    env.initialize(
        loaded.test, str(loaded.out), loaded.events, loaded.setup["global_config"]
    )
    images = [manager.docker_image_tag for manager in loaded.managers.values()]
    daemon.images.update(images)
    with stand_in.standing_in(daemon, module):
        env.setup_environment(**loaded.setup)
    return (loaded.out / "run.sh").read_text()


def set_up_shadow(stand_in, tmp_path, prepare, daemon):
    """Set a Shadow pair up and return the text of its shadow.yml."""
    with stand_in.standing_in(daemon):
        loaded = stand_in.set_up_shadow(tmp_path, "picoquic-pair", prepare=prepare)
    return (loaded.out / "shadow.yml").read_text()


def set_up_compose(stand_in, tmp_path, prepare, daemon):
    """Set a Docker Compose pair up and return the server's entrypoint."""
    from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
        DockerComposeConfig,
    )
    from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
        DockerComposeEnvironment,
    )

    real_run = subprocess.run

    def run_command(command, **options):
        # The certificates are made by openssl
        run = daemon.run if command[0] == "docker" else real_run
        return run(command, **options)

    # The pair is Localhost's: the environment set up here is the one below
    loaded = stand_in.load_test(
        tmp_path, "localhost_single_container", "picoquic-pair", prepare=prepare
    )
    env = DockerComposeEnvironment(
        DockerComposeConfig(),
        str(loaded.out),
        "network_environment",
        "docker_compose",
        loaded.events,
    )
    env.initialize(
        loaded.test, loaded.out, loaded.events, loaded.setup["global_config"]
    )
    with (
        patch.object(subprocess, "run", run_command),
        patch("panther.core.docker_builder.DockerBuilder") as builder,
        patch.object(env.port_manager, "check_port_availability"),
        patch.object(env.output_manager, "check_disk_space"),
    ):
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        env.setup_environment(**loaded.setup)
    return (loaded.out / "entrypoint_server.sh").read_text()


ENVIRONMENTS = pytest.mark.parametrize(
    "set_up, server",
    [
        pytest.param(set_up_localhost, "server", id="localhost"),
        pytest.param(set_up_shadow, "pico_server", id="shadow"),
        pytest.param(set_up_compose, "server", id="docker-compose"),
    ],
)


def written(folder):
    """Return the files in a folder that start the server in its container."""
    names = "run.sh", "shadow.yml", "entrypoint_server.sh"
    return [path for path in folder.rglob("*") if path.name in names]


def as_text(command):
    """Give a command as most managers do."""
    return command


def as_object(command):
    """Give a command as an object, which is checked where it is built."""
    from panther.core.command_processor.models import ShellCommand

    return ShellCommand(command)


def giving(server, make, *commands):
    """Return what makes the server's manager give these pre-run commands."""

    def prepare(managers):
        managers[server].generate_pre_run_commands = lambda: [
            make(command) for command in commands
        ]

    return prepare


@pytest.fixture
def manager():
    """Give a manager with the shared command generation, and its log lines."""
    from panther.plugins.services.service_manager_mixin import ServiceManagerMixin

    class Service(ServiceManagerMixin):
        """A service whose run command is complete."""

        def __init__(self):
            super().__init__()
            self.service_name = "server"
            self.service_config_to_test = SimpleNamespace(timeout=60, ports=[])
            self.environments = {}
            self.volumes = []

        def generate_pre_compile_commands(self):
            return []

        def generate_run_command(self):
            return {
                "working_dir": "/app",
                "command_binary": "server-binary",
                "command_args": "-p 4443",
                "timeout": 60,
                "environment": {},
            }

    service = Service()
    lines = Lines()
    loggers = [
        service.logger,
        logging.getLogger("panther.core.command_processor.core.processor"),
        logging.getLogger("panther.core.command_processor.utils.shell_utils"),
    ]
    levels = [logger.level for logger in loggers]
    for logger in loggers:
        logger.addHandler(lines)
        logger.setLevel(logging.INFO)
    service.lines = lines
    yield service
    for logger, level in zip(loggers, levels):
        logger.removeHandler(lines)
        logger.setLevel(level)


# The set-up of a whole environment.


@ENVIRONMENTS
@pytest.mark.parametrize(
    "make, named",
    [(as_text, "pre-run command 2 is"), (as_object, "a pre-run command is")],
    ids=["a-text", "an-object"],
)
def test_an_open_quote_stops_the_set_up(
    stand_in, tmp_path, set_up, server, make, named
):
    daemon = stand_in.LocalhostDocker()
    prepare = giving(server, make, "echo first", OPEN_QUOTE)

    with pytest.raises(ValueError) as stopped:
        set_up(stand_in, tmp_path, prepare, daemon)

    text = str(stopped.value)
    assert f"Service '{server}': {named} refused" in text
    assert OPEN_QUOTE_REASON in text
    assert "Refused: ./login" in text
    assert '"hello' in text
    assert SECRET not in text
    # It stops before it writes what the containers would run, and before the
    # test's own image is built. They start later, when the test is deployed
    assert not written(tmp_path)
    assert "build" not in daemon.verbs()


@ENVIRONMENTS
def test_an_accepted_command_leaves_the_set_up_alone(
    stand_in, tmp_path, set_up, server
):
    prepare = giving(server, as_text, 'echo "hello"')
    daemon = stand_in.LocalhostDocker()

    script = set_up(stand_in, tmp_path, prepare, daemon)

    assert len(written(tmp_path)) == 1
    # Shadow starts each program by itself, so it writes no pre-run command
    assert ('echo "hello"' in script) is (set_up is not set_up_shadow)
    # The others build the test's own image later, if they need one
    assert ("build" in daemon.verbs()) is (set_up is set_up_localhost)


# What the error names, and when there is none.

STAGES = {
    "generate_pre_compile_commands": "pre-compile",
    "generate_compile_commands": "compile",
    "generate_post_compile_commands": "post-compile",
    "generate_pre_run_commands": "pre-run",
    "generate_post_run_commands": "post-run",
}


@pytest.mark.parametrize("method, stage", STAGES.items())
def test_the_error_names_the_stage(manager, method, stage):
    setattr(manager, method, lambda: [OPEN_QUOTE])

    with pytest.raises(ValueError, match=f"'server': {stage} command 1 is refused"):
        manager.finalize_commands()


@pytest.mark.parametrize(
    "method, stage", [*STAGES.items(), ("generate_run_command", "run")]
)
def test_a_command_refused_where_it_is_built_is_named(manager, method, stage):
    setattr(manager, method, lambda: [as_object(OPEN_QUOTE)])

    with pytest.raises(ValueError) as stopped:
        manager.finalize_commands()

    text = str(stopped.value)
    assert f"Service 'server': a {stage} command is refused" in text
    assert OPEN_QUOTE_REASON in text
    assert "Refused: ./login" in text
    assert SECRET not in text


def test_a_text_is_shown_as_the_manager_gave_it(manager):
    command = 'cd /app && echo "hello'
    manager.generate_pre_run_commands = lambda: [command]

    with pytest.raises(ValueError) as stopped:
        manager.finalize_commands()

    assert str(stopped.value).endswith(f"Refused: {command}")


def test_an_empty_command_is_refused_without_a_command_to_show(manager):
    manager.generate_pre_run_commands = lambda: [as_object("")]

    with pytest.raises(ValueError, match="a pre-run command is refused") as stopped:
        manager.finalize_commands()

    assert "Refused:" not in str(stopped.value)


def test_another_error_of_a_manager_passes_unchanged(manager):
    own = ValueError("the port is not a number")

    def generate():
        raise own

    manager.generate_pre_run_commands = generate

    with pytest.raises(ValueError) as stopped:
        manager.finalize_commands()

    assert stopped.value is own


def test_each_read_of_the_commands_stops(manager):
    # The set-up reads the commands more than once, and goes on after the first
    # error; a second read must not find commands kept by the first.
    manager.generate_pre_run_commands = lambda: [OPEN_QUOTE]

    texts = []
    for read in (
        lambda: manager.run_cmd,
        manager.finalize_commands,
        manager.finalize_commands,
    ):
        with pytest.raises(ValueError) as stopped:
            read()
        texts.append(str(stopped.value))

    assert len(set(texts)) == 1


def test_a_refusal_logs_no_secret_and_no_fallback(manager):
    manager.generate_pre_run_commands = lambda: [OPEN_QUOTE]

    with pytest.raises(ValueError):
        manager.finalize_commands()

    assert not [text for text in manager.lines.texts if SECRET in text]
    assert not [text for text in manager.lines.texts if FALLBACK_LINE in text]


@pytest.mark.parametrize("make", [as_text, as_object])
def test_items_refused_only_together_are_all_shown(manager, make):
    # Each item passes; the loop they form runs a word of its own list.
    manager.generate_pre_run_commands = lambda: [
        make(command) for command in ("for i in eval", "do $i x", "done")
    ]

    with pytest.raises(ValueError) as stopped:
        manager.finalize_commands()

    text = str(stopped.value)
    assert "'server': pre-run commands, read together, are refused" in text
    shown = text.partition("Refused: ")[2]
    assert all(item in shown for item in ("for i in eval", "do $i x", "done"))


def test_commands_refused_only_with_those_of_another_phase_name_the_service(manager):
    keeps = f"API_TOKEN={SECRET}; echo 'eval x' > a.txt"
    manager.generate_pre_run_commands = lambda: ["echo a", keeps]
    manager.generate_post_run_commands = lambda: ["sh a.txt"]

    with pytest.raises(ValueError) as stopped:
        manager.finalize_commands()

    text = str(stopped.value)
    assert "'server': commands of the service, read together, are refused" in text
    assert text.partition("Refused: ")[2].endswith("echo 'eval x' > a.txt")
    assert SECRET not in text
    assert not [line for line in manager.lines.texts if SECRET in line]
    assert not [line for line in manager.lines.texts if FALLBACK_LINE in line]


def test_one_mapping_that_is_a_whole_construct_has_its_place(manager):
    construct = 'if true; then echo "hello; fi'
    manager.generate_pre_run_commands = lambda: ["echo a", {"command": construct}]

    with pytest.raises(ValueError) as stopped:
        manager.finalize_commands()

    text = str(stopped.value)
    assert "'server': pre-run command 2 is refused" in text
    assert text.endswith(f"Refused: {construct}")


class NotToBeCopied:
    """An item of a wrong type that refuses to be copied."""

    def __deepcopy__(self, memo):
        """Refuse."""
        raise RuntimeError("not to be copied")


@pytest.mark.parametrize(
    "wrong",
    [{"command": "a", "metadata": None}, NotToBeCopied()],
    ids=["a-mapping", "not-to-be-copied"],
)
def test_items_refused_only_together_are_found_behind_a_wrong_shape(manager, wrong):
    given = [wrong, "for i in eval", "do $i x", "done"]
    manager.generate_pre_run_commands = lambda: given

    with pytest.raises(ValueError, match="pre-run commands, read together, are"):
        manager.finalize_commands()


def test_an_item_that_cannot_be_copied_is_no_refusal(manager):
    manager.generate_pre_run_commands = lambda: ["echo a", NotToBeCopied()]

    commands = manager.initialize_commands()

    assert commands["pre_run_cmds"][0] == "echo a"
    assert [text for text in manager.lines.texts if FALLBACK_LINE in text]


def test_a_quote_that_the_next_mapping_closes_is_no_refusal(manager):
    # Alone, the first is an open construct with an open quote
    given = [{"command": 'if true; then echo "a'}, {"command": 'b"; fi'}, 5]
    manager.generate_pre_run_commands = lambda: given

    commands = manager.finalize_commands()

    assert commands["pre_run_cmds"] == given
    assert processed(given[:2])


def test_such_a_mapping_is_not_named_for_a_later_refusal(manager):
    given = [{"command": 'if true; then echo "a'}, {"command": 'b"; fi'}, OPEN_QUOTE]
    manager.generate_pre_run_commands = lambda: given

    with pytest.raises(ValueError, match="pre-run command 3 is refused"):
        manager.finalize_commands()


@pytest.mark.parametrize(
    "commands, place",
    [
        ([5, OPEN_QUOTE], 2),
        ([OPEN_QUOTE, 5], 1),
        ([{"command": 5}, OPEN_QUOTE], 2),
        ([OPEN_QUOTE, {"command": 5}], 1),
        (["", "  ", OPEN_QUOTE], 3),
        (("echo first", OPEN_QUOTE), 2),
    ],
    ids=[
        "after-a-number",
        "before-a-number",
        "after-a-mapping",
        "before-a-mapping",
        "after-blank-texts",
        "in-a-tuple",
    ],
)
def test_a_refused_command_is_found_beside_another_shape(manager, commands, place):
    manager.generate_pre_run_commands = lambda: commands

    with pytest.raises(ValueError) as stopped:
        manager.finalize_commands()

    text = str(stopped.value)
    assert f"pre-run command {place} is refused" in text
    assert OPEN_QUOTE_REASON in text


@pytest.mark.parametrize("wrong", [5, {"command": 5}], ids=["a-number", "a-mapping"])
@pytest.mark.parametrize(
    "method", ["generate_compile_commands", "generate_post_run_commands"]
)
def test_a_refused_command_is_found_beside_a_phase_of_a_wrong_shape(
    manager, method, wrong
):
    setattr(manager, method, lambda: [wrong])
    manager.generate_pre_run_commands = lambda: ["for i in eval", "do $i x", "done"]

    with pytest.raises(ValueError, match="pre-run commands, read together, are"):
        manager.finalize_commands()


def test_a_wrong_shape_alone_keeps_the_commands_as_given(manager):
    # It is no refusal: the warning stays, and so do the commands. Looking for a
    # refused one neither adds to a mapping nor warns of the open construct.
    [mapping] = processed(["./a | ./b"])
    given = [mapping, "if true; then", "echo hello", 5]
    before = copy.deepcopy(given)
    manager.generate_pre_run_commands = lambda: given

    commands = manager.finalize_commands()

    assert commands["pre_run_cmds"] == before
    assert [text for text in manager.lines.texts if FALLBACK_LINE in text]
    assert not [text for text in manager.lines.texts if UNCLOSED_LINE in text]


def test_a_phase_that_is_one_text_is_no_refusal(manager):
    # Read letter by letter, its quotes would look open
    manager.generate_pre_run_commands = lambda: 'echo "fine"'

    with pytest.raises(TypeError, match="Expected list at 'root.pre_run_cmds'"):
        manager.finalize_commands()


def processed(commands):
    """Return the commands as the processor gives them."""
    from panther.core.command_processor import CommandProcessor

    return CommandProcessor().process_command_list(commands)


def test_accepted_commands_are_processed_once(manager):
    # A second pass would warn twice, and add to the mapping twice
    given = [*processed(["./a | ./b"]), "if true; then", "echo hello"]
    once = processed(copy.deepcopy(given))
    manager.generate_pre_run_commands = lambda: given
    manager.lines.texts.clear()

    commands = manager.finalize_commands()

    assert commands["pre_run_cmds"] == once
    assert len([text for text in manager.lines.texts if UNCLOSED_LINE in text]) == 1


def test_the_processors_error_line_hides_the_commands_secrets(manager):
    # Such a mapping is no refusal: the processor's error shows every command.
    given = [f"./login --password {SECRET}", {"command": 5}]
    run_command = manager.generate_run_command() | {"environment": {"API_KEY": SECRET}}
    manager.generate_run_command = lambda: run_command
    manager.generate_pre_run_commands = lambda: given

    commands = manager.finalize_commands()

    assert [text for text in manager.lines.texts if "./login" in text]
    assert not [text for text in manager.lines.texts if SECRET in text]
    # Only the line is masked
    assert commands["pre_run_cmds"] == given


def test_an_open_quote_in_the_run_commands_arguments_is_no_refusal(manager):
    run_command = manager.generate_run_command() | {"command_args": '--name "hello'}
    manager.generate_run_command = lambda: run_command

    commands = manager.finalize_commands()

    assert commands["run_cmd"]["command_args"] == '--name "hello'


def test_a_run_command_given_as_a_list_is_a_wrong_shape(manager):
    # Its words are not read as a phase's commands
    manager.generate_run_command = lambda: ["server-binary", OPEN_QUOTE]

    with pytest.raises(TypeError, match="Expected a dictionary at 'root.run_cmd'"):
        manager.finalize_commands()
