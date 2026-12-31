"""The port check's stale-container cleanup removes only this experiment's containers.

Before it checks ports, the Docker Compose port manager lists every container
once and removes two kinds. Each container of the Compose project this test
runs as is force-removed, whatever its state. A container whose name is one
this test's services need is removed, without force, only when its state is
exited or dead, it carries PANTHER's project label and no container of its
project is running, paused, restarting, created or removing: a crashed
earlier test leaves such a container behind, and its fixed name would block
compose up. Every other container named like a service is left in place, with
one WARNING naming it, its project and why. For a created one, and for one
kept by created containers alone that all carry the label, the WARNING gives
the docker rm that removes what is created if no compose up is starting it;
any other container that keeps it is named without a command. A container
named like no service is never touched, whatever its name contains. Each
removal is logged
at INFO with its reason and names the container by the id the listing gave,
so a container that started again, or was made under the same name, since the
listing is not removed; a failed removal is logged at WARNING. The listing
renders each field as a JSON string and only a newline ends a row, so no
label can forge a row. A listing that fails, times out or cannot run docker, or
none of whose lines parses, removes nothing and logs one WARNING. A listing
some line of which does not parse may miss the container that keeps a project
live, so no container is removed by name: one WARNING says so, and this
project's containers are still removed. A removal that times out or cannot run
docker logs a WARNING naming the container and the error, and the next row is
still handled. Each removal gets 30 seconds. After two timeouts in a row no
further removal is tried, and if any is left, one WARNING names the two
containers that timed out and those not tried.

The compose file gives each service that label, under the key the cleanup
reads, set to the project name, and the environment passes the same name to
the port check.

Docker is never called. The manager's execute_command is replaced by a fake
daemon that answers ``docker ps`` from a table, honouring the name, label and
status filters and the format fields the manager may ask for, rendering a
``json`` field as Docker's template function does, and that answers
``docker rm`` as Docker does: by id, id prefix or name, refusing without
``-f`` a container that is running, paused or restarting. It can raise, as
execute_command does on a timeout or when docker cannot be run. The services
publish no port, so no socket is opened. The compose file is rendered from
the real template with the Docker builder patched and DOCKER_HOST pointing at
a dead socket.
"""

import json
import logging
import re
import subprocess
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import List, Optional, Tuple
from unittest.mock import patch

import pytest
import yaml

from panther.core.exceptions.fast_fail import PortConflictException
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_port_manager import (  # noqa: E501
    COMPOSE_PROJECT_LABEL,
    PANTHER_PROJECT_LABEL,
    DockerComposePortManager,
)

DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
LOGGER_NAME = f"{__name__}.port_manager"
THIS_PROJECT = "0-this-test"

#: The daemon's containers: name, Compose project, state, PANTHER's label.
CONTAINERS = [
    ("my-ivy-notebook", "", "running", ""),
    ("home-quiche-proxy", "", "running", ""),
    ("0-this-test-stale", THIS_PROJECT, "exited", THIS_PROJECT),
    ("0-this-test-live", THIS_PROJECT, "running", THIS_PROJECT),
    ("picoquic_server", "0-previous-test", "exited", "0-previous-test"),
    ("server", "", "exited", ""),
    ("ivy_server", "users-other-app", "exited", ""),
    ("picoquic_client", "1-peer-test", "exited", "1-peer-test"),
    ("ivy_client", "1-peer-test", "running", "1-peer-test"),
    ("picoquic_server_old", "2-old-test", "exited", "2-old-test"),
    ("aioquic_server", "3-paused-test", "paused", "3-paused-test"),
    ("lsquic_server", "4-restarting-test", "restarting", "4-restarting-test"),
    ("quiche_server", "5-starting-test", "created", "5-starting-test"),
    ("mvfst_server", "6-crashed-test", "dead", "6-crashed-test"),
    ("quant_client", "7-starting-test", "exited", "7-starting-test"),
    ("quant_server", "7-starting-test", "created", "7-starting-test"),
    # Labelled by hand, outside any Compose project, and paused.
    ("ivy_tester", "", "paused", "8-hand-made"),
]
SERVICE_NAMES = [
    "picoquic_server",
    "server",
    "ivy_server",
    "picoquic_client",
    "ivy_client",
    "aioquic_server",
    "lsquic_server",
    "quiche_server",
    "mvfst_server",
    "quant_client",
    "ivy_tester",
]
#: The containers the check removes for this test's project, in name order.
REMOVED = ["0-this-test-live", "0-this-test-stale", "mvfst_server", "picoquic_server"]
#: Each container named like a service and left in place: its project and why.
KEPT = [
    ("server", "(none)", f"it carries no {PANTHER_PROJECT_LABEL} label"),
    ("ivy_server", "users-other-app", f"it carries no {PANTHER_PROJECT_LABEL} label"),
    (
        "picoquic_client",
        "1-peer-test",
        "its project still has the running container 'ivy_client'",
    ),
    ("ivy_client", "1-peer-test", "its state is 'running'"),
    ("aioquic_server", "3-paused-test", "its state is 'paused'"),
    ("lsquic_server", "4-restarting-test", "its state is 'restarting'"),
    (
        "quiche_server",
        "5-starting-test",
        "its state is 'created', as a compose up that is starting leaves it, or"
        " one that was stopped leaves it for good: if no compose up is starting"
        # 00000000000d: the fake daemon's id of the table's 13th container
        " it, remove it with 'docker rm 00000000000d'",
    ),
    (
        "quant_client",
        "7-starting-test",
        "its project still has the created container 'quant_server'; if no"
        # 000000000010: the id of the table's 16th container, quant_server,
        # which no service of this test is named like
        " compose up is starting it, 'docker rm 000000000010' removes it, and"
        " the next run then removes 'quant_client'",
    ),
    ("ivy_tester", "(none)", "its state is 'paused'"),
]
#: The states in which Docker refuses ``docker rm`` without ``-f``.
REFUSED_WITHOUT_FORCE = ("running", "paused", "restarting")


def container_id(index):
    """The fake daemon's id of the container at ``index`` of a table."""
    return f"{index + 1:012x}"


def go_json(value):
    """Render ``value`` as Docker's ``json`` template function does.

    Go's encoder escapes the control characters, quotes, backslashes, U+2028
    and U+2029, and leaves every other character as it is.
    """
    text = json.dumps(value, ensure_ascii=False)
    return text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


class FakeDaemon:
    """Answer the docker commands the port manager runs, from a table."""

    def __init__(
        self,
        containers,
        on_listed=None,
        listing_returncode=0,
        listing_stderr="",
        listing_stdout=None,
        listing_raises=None,
        rm_raises=(),
    ):
        self.containers = [
            {
                "id": container_id(index),
                "name": name,
                "state": state,
                "labels": {
                    key: value
                    for key, value in (
                        (COMPOSE_PROJECT_LABEL, project),
                        (PANTHER_PROJECT_LABEL, panther_label),
                    )
                    if value
                },
            }
            for index, (name, project, state, panther_label) in enumerate(containers)
        ]
        self.on_listed = on_listed
        self.listing_returncode = listing_returncode
        self.listing_stderr = listing_stderr
        self.listing_stdout = listing_stdout
        # An error the listing raises, and those the first docker rm calls
        # raise in turn, in place of an answer; None lets that call answer
        self.listing_raises = listing_raises
        self.rm_raises = list(rm_raises)
        self.commands: List[List[str]] = []
        self.removals: List[List[str]] = []
        self.removal_timeouts: List[Optional[int]] = []
        self.removed: List[str] = []
        self.errors: List[str] = []

    def execute_command(self, command, timeout=None, check=True, **kwargs):
        self.commands.append(list(command))
        if command[:2] == ["docker", "rm"]:
            self.removal_timeouts.append(timeout)
        try:
            return self._answer(list(command))
        except AssertionError as error:
            self.errors.append(str(error))
            raise

    def _answer(self, command):
        if command[:2] == ["docker", "ps"]:
            if self.listing_raises is not None:
                raise self.listing_raises
            stdout = self._ps(command[2:])
            if self.listing_stdout is not None:
                stdout = self.listing_stdout
            if self.on_listed is not None:
                self.on_listed(self)
            return SimpleNamespace(
                returncode=self.listing_returncode,
                stdout=stdout,
                stderr=self.listing_stderr,
            )
        if command[:2] == ["docker", "rm"]:
            self.removals.append(command)
            error = self.rm_raises.pop(0) if self.rm_raises else None
            if error is not None:
                raise error
            return self._rm(command[2:])
        raise AssertionError(f"the fake daemon cannot run {command!r}")

    def _rm(self, args):
        force = "-f" in args
        errors = []
        for target in [arg for arg in args if not arg.startswith("-")]:
            container = self._find(target)
            if container is None:
                errors.append(
                    f"Error response from daemon: No such container: {target}"
                )
            elif container["state"] in REFUSED_WITHOUT_FORCE and not force:
                errors.append(
                    "Error response from daemon: cannot remove container "
                    f'"/{container["name"]}": container is '
                    f"{container['state']}: stop the container before removing "
                    "or force remove"
                )
            else:
                self.removed.append(container["name"])
                self.containers.remove(container)
        return SimpleNamespace(
            returncode=1 if errors else 0,
            stdout="",
            stderr="".join(f"{error}\n" for error in errors),
        )

    def _find(self, target):
        for container in self.containers:
            if target in (container["id"], container["name"]):
                return container
        for container in self.containers:
            if container["id"].startswith(target):
                return container
        return None

    def _ps(self, args):
        listing_all = "-a" in args
        template = "{{.ID}}"
        filters = []
        position = 0
        while position < len(args):
            if args[position] == "--format":
                template = args[position + 1]
                position += 2
            elif args[position] == "--filter":
                filters.append(args[position + 1])
                position += 2
            else:
                position += 1
        rows = []
        for container in self.containers:
            if not listing_all and container["state"] != "running":
                continue
            if all(self._matches(container, f) for f in filters):
                rows.append(self._render(container, template))
        return "".join(f"{row}\n" for row in rows)

    @staticmethod
    def _matches(container, docker_filter):
        key, _, value = docker_filter.partition("=")
        if key == "name":
            # Docker matches a name filter anywhere in the name.
            return re.search(value, container["name"]) is not None
        if key == "status":
            return container["state"] == value
        if key == "label":
            label, has_value, wanted = value.partition("=")
            if label not in container["labels"]:
                return False
            return not has_value or container["labels"][label] == wanted
        raise AssertionError(f"the fake daemon has no filter {key!r}")

    @staticmethod
    def _render(container, template):
        fields = {
            "ID": container["id"],
            "Names": container["name"],
            "State": container["state"],
        }

        def label(match):
            return container["labels"].get(match.group(1), "")

        def json_label(match):
            return go_json(container["labels"].get(match.group(1), ""))

        def json_field(match):
            return go_json(fields[match.group(1)])

        def field(match):
            return fields[match.group(1)]

        text = re.sub(
            r'\{\{\s*json\s+\(\s*\.Label\s+"([^"]+)"\s*\)\s*\}\}', json_label, template
        )
        text = re.sub(r"\{\{\s*json\s+\.(ID|Names|State)\s*\}\}", json_field, text)
        text = re.sub(r'\{\{\s*\.Label\s+"([^"]+)"\s*\}\}', label, text)
        text = re.sub(r"\{\{\s*\.(ID|Names|State)\s*\}\}", field, text)
        if "{{" in text:
            raise AssertionError(f"the fake daemon cannot render {template!r}")
        return text


class RecordCollector(logging.Handler):
    """Keep the level name and message of every record a logger emits."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: List[Tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.levelname, record.getMessage()))

    def messages(self, level):
        return [message for name, message in self.records if name == level]


@pytest.fixture
def collector():
    """Collect the records of the port manager's logger."""
    logger = logging.getLogger(LOGGER_NAME)
    handler = RecordCollector()
    level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(level)


def run_the_check(project_name, containers=CONTAINERS, **daemon_options):
    """Run the port check over a table; return the fake daemon."""
    daemon = FakeDaemon(containers, **daemon_options)
    run_the_check_on(daemon, project_name)
    return daemon


def run_the_check_on(daemon, project_name):
    """Run the port check on a fake daemon, as it stands."""
    manager = DockerComposePortManager(logging.getLogger(LOGGER_NAME))
    manager.execute_command = daemon.execute_command
    services = [
        SimpleNamespace(
            service_name=name, service_config_to_test=SimpleNamespace(ports=[])
        )
        for name in SERVICE_NAMES
    ]
    manager.check_port_availability(services, project_name=project_name)
    assert daemon.errors == []


def leaving(name, project, reason):
    """The whole WARNING for a container left in place."""
    return (
        f"Leaving container '{name}' (Compose project '{project}') in place:"
        f" {reason}; compose up cannot create this test's '{name}' while a"
        " container of that name exists"
    )


def kept_names(warnings):
    """The container named by each 'Leaving container' WARNING, in order."""
    names = []
    for message in warnings:
        match = re.match(r"Leaving container '([^']*)'", message)
        if match:
            names.append(match.group(1))
    return names


def test_the_cleanup_removes_this_projects_containers_and_panthers_leftovers(
    collector,
):
    daemon = run_the_check(THIS_PROJECT)

    assert sorted(daemon.removed) == REMOVED
    info = collector.messages("INFO")
    for name in daemon.removed:
        assert any(f"'{name}'" in message for message in info), name


def test_the_cleanup_keeps_and_names_every_other_container_named_like_a_service(
    collector,
):
    daemon = run_the_check(THIS_PROJECT)

    for name, _, _, _ in CONTAINERS:
        if name not in REMOVED:
            assert name not in daemon.removed
    warnings = collector.messages("WARNING")
    assert Counter(kept_names(warnings)) == Counter(name for name, _, _ in KEPT)
    assert len(warnings) == len(KEPT)
    for name, project, reason in KEPT:
        [message] = [m for m in warnings if m.startswith(f"Leaving container '{name}'")]
        assert message == leaving(name, project, reason)


@pytest.mark.parametrize("project_name", [None, ""])
def test_without_a_project_only_panthers_stopped_leftovers_are_removed(
    collector, project_name
):
    daemon = run_the_check(project_name)

    assert sorted(daemon.removed) == ["mvfst_server", "picoquic_server"]
    assert [command[:3] for command in daemon.commands].count(
        ["docker", "ps", "-a"]
    ) == 1


def test_each_removal_names_the_listed_id_and_forces_only_this_projects(collector):
    daemon = run_the_check(THIS_PROJECT)

    ids = {name: container_id(index) for index, (name, *_) in enumerate(CONTAINERS)}
    assert sorted(daemon.removals) == sorted(
        [
            ["docker", "rm", "-f", ids["0-this-test-stale"]],
            ["docker", "rm", "-f", ids["0-this-test-live"]],
            ["docker", "rm", ids["picoquic_server"]],
            ["docker", "rm", ids["mvfst_server"]],
        ]
    )


def restart_picoquic_server(daemon):
    """Start the listed leftover picoquic_server again."""
    for container in daemon.containers:
        if container["name"] == "picoquic_server":
            container["state"] = "running"


def replace_picoquic_server(daemon):
    """Remove the listed picoquic_server and make a running one of that name."""
    daemon.containers = [
        container
        for container in daemon.containers
        if container["name"] != "picoquic_server"
    ]
    daemon.containers.append(
        {
            "id": "feedfeedfeed",
            "name": "picoquic_server",
            "state": "running",
            "labels": {
                COMPOSE_PROJECT_LABEL: "8-next-run",
                PANTHER_PROJECT_LABEL: "8-next-run",
            },
        }
    )


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (restart_picoquic_server, "container is running"),
        (replace_picoquic_server, "No such container"),
    ],
)
def test_a_container_changed_since_the_listing_is_not_removed(collector, change, error):
    daemon = run_the_check(THIS_PROJECT, on_listed=change)

    assert "picoquic_server" not in daemon.removed
    assert [
        container["state"]
        for container in daemon.containers
        if container["name"] == "picoquic_server"
    ] == ["running"]
    failures = [
        message
        for message in collector.messages("WARNING")
        if message.startswith("Could not remove container 'picoquic_server'")
    ]
    assert len(failures) == 1
    assert "docker rm returned 1" in failures[0]
    assert error in failures[0]


def test_a_failed_listing_removes_nothing_and_says_why(collector):
    daemon = run_the_check(
        THIS_PROJECT,
        listing_returncode=1,
        listing_stderr="permission denied while trying to connect\n",
    )

    assert daemon.removed == []
    assert daemon.removals == []
    warnings = collector.messages("WARNING")
    assert len(warnings) == 1
    assert "return code 1" in warnings[0]
    assert "permission denied while trying to connect" in warnings[0]


def test_a_listing_no_line_of_which_parses_removes_nothing_and_says_so(collector):
    # Rows in a format other than the one asked for: plain tab-separated
    # fields, as a daemon that ignored the json function would print.
    listing = "".join(
        f"{container_id(index)}\t{name}\t{project}\t{state}\t{label}\n"
        for index, (name, project, state, label) in enumerate(CONTAINERS)
    )
    daemon = run_the_check(THIS_PROJECT, listing_stdout=listing)

    assert daemon.removed == []
    assert daemon.removals == []
    assert len(collector.messages("WARNING")) == 1
    skipped = [
        message
        for message in collector.messages("DEBUG")
        if message.startswith("Skipping a container listing line")
    ]
    assert len(skipped) == len(CONTAINERS)


#: The characters str.splitlines() also breaks a line on, and a newline.
LINE_BREAKS = ["\n", "\r", "\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"]


@pytest.mark.parametrize("line_break", LINE_BREAKS)
def test_a_label_holding_a_line_break_forges_no_row(collector, line_break):
    # A foreign container whose label holds a line break and, after it, a
    # row naming the live ivy_client as an exited PANTHER leftover, in both
    # the plain and the JSON form.
    forged_plain = "ivy_client\t9-gone\texited\t9-gone"
    forged_json = "\t".join(
        go_json(value)
        for value in ("ffffffffffff", "ivy_client", "9-gone", "exited", "9-gone")
    )
    label = f"app{line_break}{forged_plain}{line_break}{forged_json}"
    containers = CONTAINERS + [("users-box", label, "running", "")]

    daemon = run_the_check(THIS_PROJECT, containers=containers)

    assert not_removed_by_name(collector) == []
    assert "ivy_client" not in daemon.removed
    assert sorted(daemon.removed) == REMOVED


def test_a_line_break_in_a_live_containers_label_keeps_its_project_live(collector):
    # ivy_client keeps 1-peer-test live, so its stopped sibling
    # picoquic_client stays, even when one of ivy_client's labels holds
    # U+0085, which Docker's json function leaves as it is and
    # str.splitlines() would break the row on. The label is the row's last
    # field: a row cut there no longer parses, and no container would be
    # removed by name. That every row parses pins the split on '\n' alone.
    containers = [
        (
            (name, project, state, "1-peer\x85test")
            if name == "ivy_client"
            else (name, project, state, label)
        )
        for name, project, state, label in CONTAINERS
    ]

    daemon = run_the_check(THIS_PROJECT, containers=containers)

    assert not_removed_by_name(collector) == []
    assert "picoquic_client" not in daemon.removed
    assert sorted(daemon.removed) == REMOVED


@pytest.mark.parametrize("live_state", ["paused", "restarting", "removing"])
def test_each_live_state_of_a_sibling_keeps_its_project_live(collector, live_state):
    """A stopped leftover stays while its project has a container in a live state."""
    containers = [
        ("picoquic_server", "9-peer-test", "exited", "9-peer-test"),
        ("ivy_client", "9-peer-test", live_state, "9-peer-test"),
    ]

    daemon = run_the_check(THIS_PROJECT, containers=containers)

    assert daemon.removals == []
    assert (
        "Leaving container 'picoquic_server' (Compose project '9-peer-test') in"
        f" place: its project still has the {live_state} container 'ivy_client';"
    ) in "\n".join(collector.messages("WARNING"))


def leftover_with(*states):
    """A table: an exited quant_client, then a_side, b_side in ``states``."""
    return [
        (name, "9-peer-test", state, "9-peer-test")
        for name, state in zip(
            ("quant_client", "a_side", "b_side"), ("exited", *states)
        )
    ]


@pytest.mark.parametrize(
    ("states", "reason"),
    [
        (("created", "running"), "the running container 'b_side'"),
        (("running", "created"), "the running container 'a_side'"),
        (
            ("running", "paused"),
            "the running container 'a_side' and the paused container 'b_side'",
        ),
        (
            ("created", "created"),
            "the created container 'a_side' and the created container 'b_side';"
            " if no compose up is starting them, 'docker rm 000000000002"
            " 000000000003' removes them, and the next run then removes"
            " 'quant_client'",
        ),
    ],
    ids=["created-running", "running-created", "running-paused", "two-created"],
)
def test_a_leftover_with_two_live_siblings_names_those_that_block_it(
    collector, states, reason
):
    """A docker rm is given only when every live sibling is created.

    When one is not, removing the created one would not free the leftover, so
    only what is not created is named.
    """
    daemon = run_the_check(THIS_PROJECT, containers=leftover_with(*states))

    assert daemon.removals == []
    assert collector.messages("WARNING") == [
        leaving("quant_client", "9-peer-test", f"its project still has {reason}")
    ]


@pytest.mark.parametrize(
    ("labels", "siblings"),
    [
        ([""], "the created container 'a_side' ({no_label})"),
        (
            ["9-peer-test", ""],
            "the created container 'a_side' and the created container 'b_side'"
            " ({no_label})",
        ),
    ],
    ids=["one", "one-of-two"],
)
def test_no_command_is_given_for_a_created_sibling_without_panthers_label(
    collector, labels, siblings
):
    """PANTHER did not make it: the WARNING says so and names each sibling."""
    leftover, *live = leftover_with(*["created"] * len(labels))
    live = [(*row[:3], label) for row, label in zip(live, labels)]
    daemon = run_the_check(THIS_PROJECT, containers=[leftover, *live])

    assert daemon.removals == []
    named = siblings.format(no_label=f"it carries no {PANTHER_PROJECT_LABEL} label")
    assert collector.messages("WARNING") == [
        leaving("quant_client", "9-peer-test", f"its project still has {named}")
    ]


def test_the_command_given_for_created_siblings_frees_the_leftover(collector):
    """Run as printed, it lets the next run remove the leftover by itself."""
    daemon = run_the_check(THIS_PROJECT, leftover_with("created", "created"))
    [warning] = collector.messages("WARNING")
    [command] = re.findall(r"'(docker rm [^']+)'", warning)

    assert daemon.execute_command(command.split()).returncode == 0
    run_the_check_on(daemon, THIS_PROJECT)

    assert daemon.removed == ["a_side", "b_side", "quant_client"]


def test_a_host_with_no_container_logs_no_warning(collector):
    """An empty listing that succeeded is no fault: nothing is said or removed."""
    daemon = run_the_check(THIS_PROJECT, containers=[])

    assert daemon.removals == []
    assert collector.messages("WARNING") == []


def listing_line(containers, index):
    """The listing's line for the container at ``index`` of a table."""
    name, project, state, label = containers[index]
    return "\t".join(
        go_json(value) for value in (container_id(index), name, project, state, label)
    )


#: A daemon with PANTHER's dead leftover mvfst_server and a stopped container
#: of this test's project.
LEFTOVER_AND_OWN = [
    ("mvfst_server", "6-crashed-test", "dead", "6-crashed-test"),
    ("0-this-test-stale", THIS_PROJECT, "exited", THIS_PROJECT),
]
#: The start of the WARNING that says no container is removed by name.
NO_REMOVAL_BY_NAME = "Stale container cleanup removes no container by name"


def not_removed_by_name(collector):
    """Each WARNING that says no container is removed by name."""
    return [
        message
        for message in collector.messages("WARNING")
        if message.startswith(NO_REMOVAL_BY_NAME)
    ]


@pytest.mark.parametrize(
    "line",
    [
        "\t".join(["1", "2", "3", "4", "5"]),
        "\t".join(
            go_json(value) for value in ("", "picoquic_server", "9-x", "exited", "9-x")
        ),
        "\t".join(
            go_json(value) for value in ("abcdefabcdef", "", "9-x", "exited", "9-x")
        ),
    ],
    ids=["numbers", "empty-id", "empty-name"],
)
def test_a_row_of_non_strings_or_without_id_or_name_is_skipped(collector, line):
    """Such a row is skipped at DEBUG, and no container is removed by name.

    The skipped row may be the container that keeps a project live, so only
    this project's rows are still acted on, and one WARNING says so.
    """
    good = [listing_line(LEFTOVER_AND_OWN, index) for index in range(2)]
    daemon = run_the_check(
        THIS_PROJECT,
        containers=LEFTOVER_AND_OWN,
        listing_stdout="".join(f"{row}\n" for row in [line] + good),
    )

    assert daemon.removals == [["docker", "rm", "-f", container_id(1)]]
    assert daemon.removed == ["0-this-test-stale"]
    skipped = [
        message
        for message in collector.messages("DEBUG")
        if message.startswith("Skipping a container listing line")
    ]
    assert len(skipped) == 1
    assert repr(line) in skipped[0]
    warnings = collector.messages("WARNING")
    assert len(warnings) == 1
    assert warnings[0].startswith(NO_REMOVAL_BY_NAME)


#: A stopped PANTHER leftover named like a service, the running container of
#: its project, and a stopped container of this test's project.
PEER_AND_OWN = [
    ("picoquic_client", "1-peer-test", "exited", "1-peer-test"),
    ("ivy_client", "1-peer-test", "running", "1-peer-test"),
    ("0-this-test-stale", THIS_PROJECT, "exited", THIS_PROJECT),
]


def test_a_cut_short_live_row_stops_removal_by_name(collector):
    """A leftover whose live sibling's row is cut short stays in place.

    Read without that row, the listing shows the leftover's project with
    nothing running. The leftover and every other container named like a
    service stay, with one WARNING and no 'Leaving container' line; this
    project's container is still removed.
    """
    lines = [listing_line(PEER_AND_OWN, index) for index in range(len(PEER_AND_OWN))]
    lines[1] = lines[1][: len(lines[1]) // 2]

    daemon = run_the_check(
        THIS_PROJECT,
        containers=PEER_AND_OWN,
        listing_stdout="".join(f"{line}\n" for line in lines),
    )

    assert "picoquic_client" not in daemon.removed
    assert daemon.removals == [["docker", "rm", "-f", container_id(2)]]
    assert daemon.removed == ["0-this-test-stale"]
    warnings = collector.messages("WARNING")
    assert len(warnings) == 1
    assert warnings[0].startswith(
        f"{NO_REMOVAL_BY_NAME}: 1 of the container listing's 3 lines could not"
        " be parsed, so"
    )


def test_two_lines_that_do_not_parse_give_one_warning_that_counts_them(collector):
    """The WARNING counts the bad lines, wherever they stand in the listing."""
    lines = [listing_line(PEER_AND_OWN, index) for index in range(len(PEER_AND_OWN))]
    lines.insert(1, "not a row")
    lines.append(lines[0][: len(lines[0]) // 2])

    daemon = run_the_check(
        THIS_PROJECT,
        containers=PEER_AND_OWN,
        listing_stdout="".join(f"{line}\n" for line in lines),
    )

    assert daemon.removed == ["0-this-test-stale"]
    [warning] = collector.messages("WARNING")
    assert warning.startswith(
        f"{NO_REMOVAL_BY_NAME}: 2 of the container listing's 5 lines could not"
        " be parsed, so"
    )


#: Each error execute_command raises for a docker call: a timeout, and docker
#: that cannot be run. A factory, so each test raises its own instance.
RAISED = [
    lambda: subprocess.TimeoutExpired(["docker"], 30),
    lambda: FileNotFoundError(2, "No such file or directory", "docker"),
]
RAISED_IDS = ["timeout", "no-docker"]


@pytest.mark.parametrize("make_error", RAISED, ids=RAISED_IDS)
def test_a_removal_that_raises_skips_only_its_own_row(collector, make_error):
    """The rows after it are still handled; a WARNING names it and the error."""
    error = make_error()

    daemon = run_the_check(THIS_PROJECT, rm_raises=[error])

    # The listing's first row to remove: this project's 0-this-test-stale
    assert daemon.removals[0] == ["docker", "rm", "-f", container_id(2)]
    assert sorted(daemon.removed) == [
        name for name in REMOVED if name != "0-this-test-stale"
    ]
    failures = [
        message
        for message in collector.messages("WARNING")
        if message.startswith("Could not remove container '0-this-test-stale'")
    ]
    assert len(failures) == 1
    assert container_id(2) in failures[0]
    assert str(error) in failures[0]


#: Four containers the check removes, and two of a live peer project that it
#: keeps: one between the first and the second removal, one after the second.
FOUR_TO_REMOVE = [
    ("0-this-test-stale", THIS_PROJECT, "exited", THIS_PROJECT),
    ("ivy_client", "1-peer-test", "running", "1-peer-test"),
    ("0-this-test-live", THIS_PROJECT, "running", THIS_PROJECT),
    ("picoquic_client", "1-peer-test", "exited", "1-peer-test"),
    ("mvfst_server", "6-crashed-test", "dead", "6-crashed-test"),
    ("0-this-test-new", THIS_PROJECT, "created", THIS_PROJECT),
]


def stopped(timed_out, not_tried):
    """The whole WARNING of the stop, for rows of FOUR_TO_REMOVE by index."""
    first, second, *rest = (
        f"'{FOUR_TO_REMOVE[index][0]}' ({container_id(index)})"
        for index in (*timed_out, *not_tried)
    )
    return (
        "Stale container cleanup stopped: docker rm timed out twice in a row, for"
        f" {first} and {second}, which may still be there; not tried:"
        f" {', '.join(rest)}"
    )


def test_two_timeouts_in_a_row_stop_the_removals(collector):
    """One WARNING names what is left; a container kept in place is still named."""
    timeout = RAISED[0]()

    daemon = run_the_check(THIS_PROJECT, FOUR_TO_REMOVE, rm_raises=[timeout, timeout])

    assert daemon.removals == [
        ["docker", "rm", "-f", container_id(0)],
        ["docker", "rm", "-f", container_id(2)],
    ]
    # Without a limit a docker rm that hangs would never time out
    assert daemon.removal_timeouts == [30, 30]
    failed = f"docker rm raised TimeoutExpired: {timeout}"
    assert collector.messages("WARNING") == [
        f"Could not remove container '0-this-test-stale' ({container_id(0)}): {failed}",
        leaving("ivy_client", "1-peer-test", "its state is 'running'"),
        f"Could not remove container '0-this-test-live' ({container_id(2)}): {failed}",
        leaving(
            "picoquic_client",
            "1-peer-test",
            "its project still has the running container 'ivy_client'",
        ),
        stopped(timed_out=(0, 2), not_tried=(4, 5)),
    ]
    info = "\n".join(collector.messages("INFO"))
    assert "Removing stale container '0-this-test-live'" in info
    assert "mvfst_server" not in info
    assert "0-this-test-new" not in info


def test_two_timeouts_after_a_removal_stop_the_rest(collector):
    timeout = RAISED[0]()

    daemon = run_the_check(
        THIS_PROJECT, FOUR_TO_REMOVE, rm_raises=[None, timeout, timeout]
    )

    assert daemon.removed == ["0-this-test-stale"]
    assert len(daemon.removals) == 3
    assert [m for m in collector.messages("WARNING") if m.startswith("Stale")] == [
        stopped(timed_out=(2, 4), not_tried=(5,))
    ]


def lose_the_live_container(daemon):
    """Remove the listed 0-this-test-live, so that its docker rm is refused."""
    daemon.containers = [
        container
        for container in daemon.containers
        if container["name"] != "0-this-test-live"
    ]


@pytest.mark.parametrize(
    ("raises", "on_listed"),
    [
        (("timeout", None, "timeout"), None),
        (("timeout", None, "timeout"), lose_the_live_container),
        (("timeout", "no-docker", "timeout"), None),
        (("no-docker", "no-docker", "no-docker"), None),
        ((None, None, "timeout", "timeout"), None),
    ],
    ids=[
        "a-removal-between",
        "a-refusal-between",
        "no-docker-between",
        "no-docker-each-time",
        "the-last-two",
    ],
)
def test_every_removal_is_tried_without_two_timeouts_before_it(
    collector, raises, on_listed
):
    """Only timeouts in a row count, and none left means nothing more to say."""
    errors = dict(zip(RAISED_IDS, RAISED))

    daemon = run_the_check(
        THIS_PROJECT,
        FOUR_TO_REMOVE,
        on_listed=on_listed,
        rm_raises=[name and errors[name]() for name in raises],
    )

    assert [command[-1] for command in daemon.removals] == [
        container_id(index) for index in (0, 2, 4, 5)
    ]
    assert [m for m in collector.messages("WARNING") if m.startswith("Stale")] == []


@pytest.mark.parametrize("make_error", RAISED, ids=RAISED_IDS)
def test_a_listing_that_raises_removes_nothing_and_says_why(collector, make_error):
    """Nothing is removed, and one WARNING names the listing and the error."""
    error = make_error()

    daemon = run_the_check(THIS_PROJECT, listing_raises=error)

    assert daemon.removals == []
    warnings = collector.messages("WARNING")
    assert len(warnings) == 1
    assert warnings[0].startswith("Stale container cleanup skipped: the container")
    assert str(error) in warnings[0]


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state under tmp_path and Docker unreachable."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)


def reset_singletons():
    """Drop the event manager, plugin manager and Docker builder instances.

    The imports run at call time, so they reach the classes loaded now, even
    after another test re-imported panther.
    """
    from panther.core.docker_builder.docker_builder import DockerBuilder
    from panther.plugins.plugin_manager import PluginManager

    EventManager.reset_instance()
    PluginManager.reset_singleton()
    DockerBuilder.reset_singleton()


@pytest.fixture
def fresh_singletons():
    """Start and end a test with no shared manager, so no observer stays behind."""
    reset_singletons()
    yield
    reset_singletons()


def service_manager(name):
    """An IUT service manager carrying the members the render reads."""
    return SimpleNamespace(
        service_name=name,
        implementation_name="picoquic",
        docker_image_tag="picoquic-rfc9000:latest",
        environments={},
        volumes=[],
        run_cmd={"run_cmd": {"working_dir": "/app"}},
        is_tester=lambda: False,
        service_config_to_test=SimpleNamespace(
            ports=[], generate_new_certificates=False, secondary_endpoints={}
        ),
    )


def initialized_environment(tmp_path, config):
    """A real environment for ``config`` with two services, initialized."""
    events = EventManager()
    out_dir = tmp_path / "0_label-test"
    out_dir.mkdir()
    env = DockerComposeEnvironment(
        env_config_to_test=config,
        output_dir=str(out_dir),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = [service_manager("server"), service_manager("client")]
    env.initialize(None, out_dir, events, None)
    return env, out_dir


#: Each config, with the Compose project its test runs as.
CONFIGS = [
    (DockerComposeConfig(), "0-label-test"),
    (DockerComposeConfig(network_name="shared-lab"), "shared-lab"),
]


@pytest.mark.usefixtures("isolated_home", "fresh_singletons")
@pytest.mark.parametrize(("config", "project"), CONFIGS)
def test_the_compose_file_labels_each_service_with_its_project(
    tmp_path, config, project
):
    env, out_dir = initialized_environment(tmp_path, config)

    def write_entrypoint(service, paths, timestamp, script_path, template_path):
        Path(script_path).touch()

    env.generate_entrypoint_with_structured_args = write_entrypoint
    with patch("panther.core.docker_builder.DockerBuilder") as builder:
        builder.get_instance.return_value.get_target_platform.return_value = (
            "linux/amd64"
        )
        env.generate_environment_services(
            paths={
                "output_dir": str(out_dir),
                "log_dir": str(out_dir / "logs"),
                "template_dir": "t",
            },
            timestamp="run_timestamp",
        )
    compose = yaml.safe_load(Path(env.services_network_config_file_path).read_text())

    assert env.network_name == project
    for name in ("server", "client"):
        # The key is the one the cleanup reads.
        assert compose["services"][name]["labels"] == {PANTHER_PROJECT_LABEL: project}


@pytest.mark.usefixtures("isolated_home", "fresh_singletons")
@pytest.mark.parametrize(("config", "project"), CONFIGS)
def test_the_environment_checks_ports_with_its_project(tmp_path, config, project):
    env, _ = initialized_environment(tmp_path, config)
    checked = []

    def check_port_availability(services_managers, project_name=None):
        checked.append(project_name)
        raise PortConflictException("stop after the check", 0, "server")

    env.output_manager.check_disk_space = lambda *args, **kwargs: None
    env.port_manager.check_port_availability = check_port_availability
    with pytest.raises(PortConflictException):
        env.prepare_environment()

    assert checked == [project]
