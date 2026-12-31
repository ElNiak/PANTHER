"""Every Docker cleanup removes only what PANTHER made, whatever else is named like it.

The end of an experiment, a test's own sweep, the busy-port network prune and
``panther admin`` each run over one stand-in daemon that applies the filters it
is given, as Docker does. It holds a user's own container, volume, network and
images, all with 'panther' in the name, beside what several runs of PANTHER made:
finished ones whose names contain each other (``0-test``, ``10-test`` and
``0-test-2``), one that is running and one about to start. What is finished has
been so for 30 days unless a test says otherwise. The clock of the code that
compares Docker's times stands still, at ``NOW``.

docker-py's own collections run over the stand-in, and so do the docker commands
PANTHER runs. No other command is run: ``subprocess.run`` is the stand-in's, and
a command or a filter it does not know is an error of the test.

What the stand-in takes from Docker without a daemon having been asked: that a
volume prune refuses the ``until`` filter; that a volume an existing container
uses cannot be removed; that a container started again keeps its earlier
``FinishedAt``; that one that never stopped has the year 1 there; that each
listed volume has a ``CreatedAt``; and that ``docker images <name>`` matches a
repository's bare name.
"""

import errno
import fnmatch
import glob
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from docker.errors import APIError, NotFound
from docker.models.containers import ContainerCollection
from docker.models.images import ImageCollection
from docker.models.volumes import VolumeCollection

from panther.cli.commands.admin import admin
from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder import DockerBuilder
from panther.core.docker_builder.caching import docker_image_cache
from panther.core.docker_builder.plugin_mixin.environment_manager_docker_mixin import (
    StagedDockerMixin,
)
from panther.core.experiment_manager import ExperimentManager
from panther.plugins.environments.network_environment.docker_compose.docker_compose_port_manager import (  # noqa: E501
    DockerComposePortManager,
)
from panther.plugins.environments.network_environment.utils import (
    NetworkEnvironmentUtils,
)

pytestmark = pytest.mark.usefixtures("no_handler_left")

# Written out, as they are on the user's objects: a cleanup that reads another
# label finds nothing here.
PROJECT = "org.panther.project"
BUILT = {"panther.built": "true"}

UP = ("running", "paused", "restarting")
KINDS = ("containers", "volumes", "networks", "images")
#: The user's own objects, by kind.
THEIRS = {
    "containers": {"my_panther_db"},
    "volumes": {"my_panther_db_data", "panther_scratch"},
    "networks": {"their-net", "my_panther_net"},
    "images": {"panther_notes:latest", "acme_panther:1", "nginx:latest", "<theirs>"},
}
#: The projects of finished runs, and those a cleanup must know to be live.
FINISHED = {"0-test", "10-test", "0-test-2"}
LIVE = {"live", "starting"}
SERVICE_IMAGES = {"picoquic-rfc9000:latest", "aioquic-rfc9000:latest-debug"}
BASE_IMAGE = "panther_base_service:latest-debug"


NOW = datetime.now(timezone.utc).replace(microsecond=0)
#: What Docker writes for a container that has not stopped yet.
NEVER = "0001-01-01T00:00:00Z"


class StoppedClock(datetime):
    """A ``datetime`` for which it is always ``NOW``."""

    @classmethod
    def now(cls, tz=None):
        """Return the one time there is."""
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def ago(days=0, form="%Y-%m-%dT%H:%M:%SZ", minutes=0):
    """Return the time ``days`` and ``minutes`` before ``NOW``, as Docker writes it."""
    return (NOW - timedelta(days=days, minutes=minutes)).strftime(form)


#: Times that do not tell how long ago it was.
UNSURE = [
    pytest.param(None, id="missing"),
    pytest.param("", id="empty"),
    pytest.param(NEVER, id="zero"),
    pytest.param("last month", id="unreadable"),
    pytest.param(0, id="a_number"),
    pytest.param(ago(minutes=-125), id="to_come"),
]


class Daemon:
    """What a Docker daemon holds, behind docker-py's low-level API and the CLI.

    ``things`` maps each kind to its objects by name. ``refused`` holds names
    whose removal the daemon refuses, ``unlistable`` kinds it cannot list,
    ``vanishing`` names that go right after a listing showed them and
    ``restarted`` containers that run again by the time their removal is asked
    for. ``unknown`` collects every command and filter the stand-in does not
    know, which fails the test, and ``commands`` every docker command.
    """

    def __init__(self):
        """Fill the daemon with the user's objects and PANTHER's."""
        self.things = {kind: {} for kind in KINDS}
        self.refused = set()
        self.unlistable = set()
        self.vanishing = set()
        self.restarted = set()
        self.unknown = []
        self.commands = []
        self.listed = []

        mine = {"panther": "mine"}
        self.add("volumes", "my_panther_db_data", None)
        self.add("volumes", "panther_scratch", None)
        self.add("networks", "their-net", None)
        self.add("networks", "my_panther_net", mine)
        self.add("containers", "my_panther_db", mine, uses=["my_panther_db_data"])
        for name in THEIRS["images"] - {"<theirs>"}:
            self.add("images", name, None, tags=[name])
        self.add("images", "<theirs>", None)
        for project in sorted(FINISHED):
            self.add_project(project, "exited")
        self.add_project("live", "running")
        self.add("containers", "live_done", {PROJECT: "live"})
        self.add_project("starting", "created")
        for name in sorted(SERVICE_IMAGES | {BASE_IMAGE}):
            self.add("images", name, BUILT, tags=[name])
        self.add("images", "<ours>", BUILT)

    def add(self, kind, name, labels, state="exited", uses=(), tags=(), created=None):
        """Put one object on the daemon."""
        self.things[kind][name] = SimpleNamespace(
            id=f"{kind}-{name}" if kind != "volumes" else name,
            name=name,
            labels=labels,
            state=state,
            uses=list(uses),
            tags=list(tags),
            created=created or ago(30),
            finished=ago(30) if state in ("exited", "dead") else NEVER,
        )

    def add_project(self, project, state):
        """Put what one compose test makes on the daemon, its container last."""
        labels = {PROJECT: project}
        self.add("volumes", f"{project}_logs", labels)
        self.add("networks", f"{project}_panther_network", labels)
        self.add(
            "containers", f"{project}_server", labels, state, uses=[f"{project}_logs"]
        )

    def names(self, kind):
        """Return the names of what the daemon still holds of one kind."""
        return set(self.things[kind])

    # -- what the API and the CLI share --

    def select(self, kind, filters):
        """Return the objects that pass ``filters``, each a value or a list."""
        self.listed.append((kind, filters))
        if kind in self.unlistable:
            raise APIError(f"cannot list {kind}")
        found = list(self.things[kind].values())
        for key, wanted in filters.items():
            wanted = wanted if isinstance(wanted, list) else [wanted]
            if key == "label":
                for label in wanted:
                    name, _, value = label.partition("=")
                    found = [
                        x
                        for x in found
                        if name in (x.labels or {})
                        and (not value or x.labels[name] == value)
                    ]
            elif key == "name":
                found = [x for x in found if any(part in x.name for part in wanted)]
            elif key == "status" and kind == "containers":
                found = [x for x in found if x.state in wanted]
            elif key == "dangling" and kind == "images":
                found = [x for x in found if not x.tags]
            elif key == "until" and kind != "volumes":
                (age,) = wanted
                limit = ago(int(age.rstrip("h")) / 24)
                found = [x for x in found if x.created < limit]
            else:
                self.unknown.append((kind, key))
                raise APIError(f"invalid filter '{key}'")
        return found

    def show(self, kind, found):
        """Return the objects a listing shows; the vanishing ones then go."""
        for name in self.vanishing & {x.name for x in found}:
            del self.things[kind][name]
        return found

    def remove(self, kind, ref, force=False):
        """Remove one object, or refuse as Docker does."""
        found = [x for x in self.things[kind].values() if ref in (x.id, x.name)]
        if not found:
            raise NotFound(f"no such object: {ref}")
        (thing,) = found
        if thing.name in self.restarted:
            thing.state = "running"
        users = [
            x
            for x in self.things["containers"].values()
            if thing.name in x.uses
            or (
                kind == "networks"
                and x.state in UP
                and (x.labels or {}).get(PROJECT)
                == (thing.labels or {}).get(PROJECT, "none")
            )
        ]
        if (
            thing.name in self.refused
            or (kind == "containers" and thing.state in UP and not force)
            or (kind in ("volumes", "networks") and users)
        ):
            raise APIError(f"conflict: {thing.name} is in use")
        del self.things[kind][thing.name]

    # -- docker-py's low-level API --

    def client(self):
        """Return a client whose collections are docker-py's own."""
        client = SimpleNamespace(api=self, ping=lambda: True)
        client.containers = ContainerCollection(client=client)
        client.images = ImageCollection(client=client)
        client.volumes = VolumeCollection(client=client)
        return client

    def containers(self, all=False, filters=None, **_kwargs):
        """List containers, the running ones only unless ``all``."""
        found = self.select("containers", filters or {})
        found = [x for x in found if all or x.state in UP]
        return [{"Id": x.id} for x in self.show("containers", found)]

    def inspect_container(self, ref):
        """Return one container, null labels included."""
        for x in self.things["containers"].values():
            if x.id == ref:
                state = {"Status": x.state, "FinishedAt": x.finished}
                if x.finished is None:
                    del state["FinishedAt"]
                return {
                    "Id": x.id,
                    "Name": f"/{x.name}",
                    "State": state,
                    "Config": {"Labels": x.labels},
                }
        raise NotFound(f"no such container: {ref}")

    def remove_container(self, ref, force=False, **_kwargs):
        """Remove a container."""
        self.remove("containers", ref, force)

    def prune_containers(self, filters=None):
        """Remove the containers that are not up and pass ``filters``."""
        for x in self.select("containers", filters or {}):
            if x.state not in UP:
                self.remove("containers", x.id)
        return {}

    def volumes(self, filters=None):
        """List volumes, null labels included."""
        return {
            "Volumes": [
                {"Name": x.name, "Labels": x.labels, "CreatedAt": x.created}
                for x in self.select("volumes", filters or {})
            ]
        }

    def remove_volume(self, name, force=False):
        """Remove a volume no container uses."""
        self.remove("volumes", name)

    def prune_volumes(self, filters=None):
        """Remove the unused volumes that pass ``filters``."""
        for x in self.select("volumes", filters or {}):
            self.remove("volumes", x.name)
        return {}

    def images(self, name=None, quiet=False, all=False, filters=None):
        """List images, only their ids when ``quiet``."""
        found = self.select("images", filters or {})
        return [x.id if quiet else {"Id": x.id} for x in found]

    def inspect_image(self, ref):
        """Return one image."""
        for x in self.things["images"].values():
            if x.id == ref:
                return {
                    "Id": x.id,
                    "RepoTags": x.tags,
                    "Size": 1024 * 1024,
                    "Config": {"Labels": x.labels},
                }
        raise NotFound(f"no such image: {ref}")

    def remove_image(self, ref, force=False, noprune=False):
        """Remove an image."""
        self.remove("images", ref, force)

    def prune_images(self, filters=None):
        """Remove the dangling images that pass ``filters``."""
        for x in self.select("images", {"dangling": True, **(filters or {})}):
            self.remove("images", x.id)
        return {}

    # -- the command line --

    def run(self, argv, **_kwargs):
        """Answer a command as ``subprocess.run`` would; start nothing."""
        if argv[0] != "docker" or argv[1] in ("buildx", "context", "--version"):
            # df, ping and what the builder asks of the client: nothing done
            if argv[0] not in ("docker", "df", "ping"):
                self.unknown.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        self.commands.append(argv)
        words = argv[1:]
        try:
            return subprocess.CompletedProcess(argv, *self.answer(words))
        except (APIError, NotFound) as error:
            return subprocess.CompletedProcess(argv, 1, "", f"Error: {error}\n")

    def answer(self, words):
        """Return a docker command's exit status, output and error output."""
        nouns = {"network": "networks", "volume": "volumes"}
        kind = nouns.get(words[0])
        verb, rest = (words[1], words[2:]) if kind else (words[0], words[1:])
        filters, plain, flags, form = {}, [], set(), None
        rest = iter(rest)
        for word in rest:
            if word == "--filter":
                key, _, value = next(rest).partition("=")
                filters.setdefault(key, []).append(value)
            elif word == "--format":
                form = next(rest)
            elif word.startswith("-"):
                flags.add(word)
            else:
                plain.append(word)

        if verb in ("ps", "images", "ls"):
            kind = {"ps": "containers", "images": "images"}.get(verb, kind)
            found = self.select(kind, filters)
            if verb == "ps" and "-a" not in flags:
                found = [x for x in found if x.state in UP]
            if verb == "images" and plain:
                # A name without a tag, or a pattern, names a repository
                found = [
                    x
                    for x in found
                    if any(fnmatch.fnmatch(t.split(":")[0], plain[0]) for t in x.tags)
                ]
            found = self.show(kind, found)
            lines = [self.shown(x, form) if form else x.id for x in found]
            if form and form.startswith("table "):
                lines.insert(0, "NAMES STATUS")
            return 0, "".join(f"{line}\n" for line in lines), ""
        if (kind, verb) == ("networks", "prune"):
            for x in self.select("networks", filters):
                try:
                    self.remove("networks", x.id)
                except APIError:
                    pass  # A prune passes over a network in use
            return 0, "", ""
        if verb in ("rm", "rmi", "stop") and plain:
            kind = kind or ("images" if verb == "rmi" else "containers")
            done, errors = "", ""
            for ref in plain:
                try:
                    if verb == "stop":
                        self.stop(ref)
                    else:
                        self.remove(kind, ref, force="-f" in flags)
                    done += f"{ref}\n"
                except (APIError, NotFound) as error:
                    errors += f"Error: {error}\n"
            return int(bool(errors)), done, errors
        self.unknown.append(words)
        return 125, "", "unknown command"

    def stop(self, ref):
        """Stop one container, or refuse."""
        found = [x for x in self.things["containers"].values() if x.id == ref]
        if not found:
            raise NotFound(f"no such container: {ref}")
        (thing,) = found
        if thing.name in self.refused:
            raise APIError(f"cannot stop {ref}")
        thing.state = "exited"
        thing.finished = ago()

    @staticmethod
    def shown(thing, form):
        """Fill a ``docker ps`` format with one container's fields."""
        fields = {".ID": thing.id, ".Names": thing.name, ".State": thing.state}
        fields[".Status"] = thing.state

        def field(match):
            as_json, label, name = match.groups()
            value = (thing.labels or {}).get(label, "") if label else fields[name]
            return json.dumps(value) if as_json else value

        return re.sub(
            r'\{\{(json )?(?:\(\.Label "([^"]+)"\)|(\.\w+))\}\}',
            field,
            form.removeprefix("table "),
        )


@pytest.fixture
def daemon(home, monkeypatch):
    """Put the stand-in behind docker-py's client and behind every command.

    A request the stand-in does not know fails the test, also when the code
    under test passes over the error it gets.
    """
    stand_in = Daemon()
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent.sock")
    monkeypatch.setattr(subprocess, "run", stand_in.run)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(docker_image_cache, "datetime", StoppedClock)
    DockerBuilder.reset_singleton()
    with patch("panther.core.docker_builder.docker_builder.docker") as docker_module:
        docker_module.from_env.return_value = stand_in.client()
        yield stand_in
    DockerBuilder.reset_singleton()
    assert stand_in.unknown == []


def before():
    """Return the names a daemon holds before any cleanup, by kind."""
    fresh = Daemon()
    return {kind: fresh.names(kind) for kind in KINDS}


def assert_theirs_stay(daemon):
    """Fail when a cleanup removed one of the user's own objects."""
    for kind in KINDS:
        assert THEIRS[kind] <= daemon.names(kind), kind


def assert_only_these_went(daemon, **gone):
    """Compare what went with ``gone``, by kind."""
    assert_theirs_stay(daemon)
    went = {kind: before()[kind] - daemon.names(kind) for kind in KINDS}
    assert went == {kind: set(gone.get(kind, ())) for kind in KINDS}


def of(projects, suffix):
    """Return the name each project gives one of its objects."""
    return {f"{project}_{suffix}" for project in projects}


# -- the end of an experiment ------------------------------------------------


def run_experiment(tmp_path, **docker_settings):
    """Run an experiment with no test through to its cleanup."""
    config = GlobalConfig()
    config.paths.output_dir = str(tmp_path / "outputs")
    for key, value in docker_settings.items():
        setattr(config.docker, key, value)
    with ExperimentManager(global_config=config, experiment_name="cleanup"):
        pass


def test_the_end_of_a_run_removes_what_finished_runs_left(tmp_path, daemon):
    """The exited containers and their volumes go, but nothing of a live project."""
    run_experiment(tmp_path)

    assert_only_these_went(
        daemon,
        containers=of(FINISHED, "server"),
        volumes=of(FINISHED, "logs"),
        images={"<ours>"},
    )


def test_the_end_of_a_run_says_how_much_it_removed(tmp_path, daemon):
    """One INFO line counts what went, and not what is spared."""
    daemon.add_project("just-done", "exited")
    daemon.things["containers"]["just-done_server"].finished = ago(minutes=1)
    with patch.object(logging.getLogger("ExperimentManager"), "info") as info:
        run_experiment(tmp_path)

    calls = [call.args for call in info.call_args_list]
    assert [x[0] % x[1:] for x in calls if x[0].startswith("Docker cleanup: ")] == [
        "Docker cleanup: removed dangling images, 3 exited containers, "
        "3 orphaned volumes"
    ]


def test_one_listing_of_the_containers_serves_both_steps(tmp_path, daemon):
    """Containers and volumes are judged by the same view of what is live.

    The volumes are listed first: a container made between the two listings
    still spares its project's volumes.
    """
    run_experiment(tmp_path)

    kinds = [kind for kind, _ in daemon.listed if kind != "images"]
    assert kinds == ["volumes", "containers"]


def test_a_run_that_keeps_containers_removes_only_unused_volumes(tmp_path, daemon):
    """Nothing uses the volume of a project without a container.

    A project that is live or has just stopped keeps the volumes nothing uses.
    """
    daemon.add("volumes", "older_logs", {PROJECT: "older"})
    daemon.things["containers"]["0-test_server"].finished = ago(minutes=5)
    for project in ("live", "0-test"):
        daemon.add("volumes", f"{project}_certs", {PROJECT: project})

    run_experiment(tmp_path, remove_containers_after=False)

    assert "older_logs" not in daemon.names("volumes")
    assert {"live_certs", "0-test_certs"} <= daemon.names("volumes")
    assert_only_these_went(daemon, images={"<ours>"})


def test_a_run_that_keeps_volumes_removes_only_containers(tmp_path, daemon):
    """The volume switch keeps the volumes of finished runs."""
    run_experiment(tmp_path, remove_docker_volume=False)

    assert_only_these_went(daemon, containers=of(FINISHED, "server"), images={"<ours>"})


def test_a_run_that_keeps_both_lists_neither(tmp_path, daemon):
    """No container or volume is asked for when both steps are off."""
    run_experiment(tmp_path, remove_containers_after=False, remove_docker_volume=False)

    assert {kind for kind, _ in daemon.listed} == {"images"}
    assert_only_these_went(daemon, images={"<ours>"})


def test_nothing_is_removed_when_the_containers_cannot_be_listed(tmp_path, daemon):
    """Which projects are live is then not known, so no volume goes either."""
    daemon.add("volumes", "older_logs", {PROJECT: "older"})
    daemon.unlistable.add("containers")

    run_experiment(tmp_path)

    assert "older_logs" in daemon.names("volumes")
    assert_only_these_went(daemon, images={"<ours>"})


def test_a_refused_removal_does_not_stop_the_others(tmp_path, daemon):
    """The container Docker keeps also keeps its volume; the others go."""
    daemon.refused.add("0-test_server")

    run_experiment(tmp_path)

    others = FINISHED - {"0-test"}
    assert_only_these_went(
        daemon,
        containers=of(others, "server"),
        volumes=of(others, "logs"),
        images={"<ours>"},
    )


def test_a_container_that_goes_during_the_listing_does_not_stop_the_cleanup(
    tmp_path, daemon
):
    """Another process may remove one between its listing and its inspection."""
    daemon.vanishing.add("0-test_server")

    run_experiment(tmp_path)

    assert_only_these_went(
        daemon,
        containers=of(FINISHED, "server"),
        volumes=of(FINISHED, "logs"),
        images={"<ours>"},
    )


def test_a_container_started_again_since_the_listing_stays(tmp_path, daemon):
    """No removal is forced, so Docker refuses it."""
    daemon.restarted.add("0-test_server")

    run_experiment(tmp_path)

    assert "0-test_server" in daemon.names("containers")
    assert "0-test_logs" in daemon.names("volumes")
    assert "10-test_server" not in daemon.names("containers")


@pytest.mark.parametrize("state", ["running", "paused", "restarting", "created"])
def test_a_project_with_a_container_in_a_live_state_is_spared(tmp_path, daemon, state):
    """Its exited containers and its volumes stay, used by a container or not."""
    daemon.add("containers", "0-test_client", {PROJECT: "0-test"}, state)
    # One that was started again still has the time it stopped before
    daemon.things["containers"]["0-test_client"].finished = ago(30)
    daemon.add("volumes", "0-test_certs", {PROJECT: "0-test"})

    run_experiment(tmp_path)

    assert {"0-test_server", "0-test_client"} <= daemon.names("containers")
    assert {"0-test_logs", "0-test_certs"} <= daemon.names("volumes")
    assert "10-test_server" not in daemon.names("containers")


def test_a_dead_container_stays_and_keeps_no_other(tmp_path, daemon):
    """Only exited containers go; a dead one does not make its project live."""
    daemon.add("containers", "0-test_client", {PROJECT: "0-test"}, "dead")

    run_experiment(tmp_path)

    assert "0-test_client" in daemon.names("containers")
    assert "0-test_server" not in daemon.names("containers")


@pytest.mark.parametrize(
    "minutes, goes", [(0, False), (59, False), (60, False), (61, True)]
)
def test_a_project_is_spared_for_an_hour_after_it_stopped(
    tmp_path, daemon, minutes, goes
):
    """Another run may still have to save what its containers wrote."""
    daemon.things["containers"]["0-test_server"].finished = ago(minutes=minutes)
    daemon.add("volumes", "0-test_certs", {PROJECT: "0-test"})

    run_experiment(tmp_path)

    assert ("0-test_server" not in daemon.names("containers")) is goes
    assert ("0-test_certs" not in daemon.names("volumes")) is goes
    assert "10-test_server" not in daemon.names("containers")


@pytest.mark.parametrize(
    "state, minutes, goes",
    [("exited", 0, False), ("dead", 0, False), ("exited", 61, True)],
)
def test_the_last_container_to_stop_decides_for_its_project(
    tmp_path, daemon, state, minutes, goes
):
    """A client that stopped long before its server stays as long as the server."""
    ours = {PROJECT: "0-test"}
    daemon.things["containers"]["0-test_server"].finished = ago(minutes=61)
    for name in ("0-test_a", "0-test_z"):
        daemon.add("containers", name, ours, "exited")
    # Neither the first nor the last of the listing
    daemon.add("containers", "0-test_last", ours, state)
    daemon.things["containers"]["0-test_last"].finished = ago(minutes=minutes)
    daemon.add("containers", "0-test_after", ours, "exited")
    daemon.add("volumes", "0-test_certs", ours)

    run_experiment(tmp_path)

    of_project = {x for x in daemon.names("containers") if x.startswith("0-test_")}
    assert len(of_project) == (0 if goes else 5)
    assert ("0-test_certs" not in daemon.names("volumes")) is goes


@pytest.mark.parametrize("finished", UNSURE)
def test_a_project_is_spared_when_its_end_is_not_known(tmp_path, daemon, finished):
    """No time, or one that says nothing, may be a moment ago."""
    daemon.things["containers"]["0-test_server"].finished = finished
    daemon.add("volumes", "0-test_certs", {PROJECT: "0-test"})

    run_experiment(tmp_path)

    assert "0-test_server" in daemon.names("containers")
    assert "0-test_certs" in daemon.names("volumes")
    assert "10-test_server" not in daemon.names("containers")


@pytest.mark.parametrize(
    "minutes, goes", [(0, False), (59, False), (60, False), (61, True)]
)
def test_a_volume_without_a_container_goes_when_it_is_an_hour_old(
    tmp_path, daemon, minutes, goes
):
    """A young one may be of a run that is about to make its containers."""
    daemon.add("volumes", "coming-up_logs", {PROJECT: "coming-up"})
    daemon.things["volumes"]["coming-up_logs"].created = ago(minutes=minutes)

    run_experiment(tmp_path)

    assert ("coming-up_logs" not in daemon.names("volumes")) is goes


@pytest.mark.parametrize("created", UNSURE)
def test_a_volume_without_a_container_or_a_known_age_stays(tmp_path, daemon, created):
    """It may be young; the volumes of the finished runs go all the same."""
    daemon.add("volumes", "coming-up_logs", {PROJECT: "coming-up"})
    daemon.things["volumes"]["coming-up_logs"].created = created

    run_experiment(tmp_path)

    assert "coming-up_logs" in daemon.names("volumes")
    assert "0-test_logs" not in daemon.names("volumes")


def test_a_volume_follows_its_projects_containers_whatever_its_age(tmp_path, daemon):
    """Its own age counts only when its project has no container."""
    daemon.things["volumes"]["0-test_logs"].created = ago(minutes=1)

    run_experiment(tmp_path)

    assert "0-test_logs" not in daemon.names("volumes")


@pytest.mark.parametrize("hours, minutes, goes", [(-8, 1, False), (2, 61, True)])
def test_the_hour_is_counted_from_a_time_with_an_offset(
    tmp_path, daemon, hours, minutes, goes
):
    """A daemon may write its host's local time, with the offset behind it."""
    there = timezone(timedelta(hours=hours))
    written = (NOW - timedelta(minutes=minutes)).astimezone(there).isoformat()
    daemon.things["containers"]["0-test_server"].finished = written
    daemon.add("volumes", "coming-up_logs", {PROJECT: "coming-up"}, created=written)

    run_experiment(tmp_path)

    assert ("0-test_server" not in daemon.names("containers")) is goes
    assert ("coming-up_logs" not in daemon.names("volumes")) is goes


def test_a_doubt_within_the_second_spares(tmp_path, daemon, monkeypatch):
    """0.4 seconds short of the hour is not an hour, whatever the fractions."""
    monkeypatch.setattr(
        StoppedClock, "now", lambda _tz=None: NOW + timedelta(seconds=0.5)
    )
    written = ago(minutes=60, form="%Y-%m-%dT%H:%M:%S.900000000Z")
    daemon.things["containers"]["0-test_server"].finished = written

    run_experiment(tmp_path)

    assert "0-test_server" in daemon.names("containers")
    assert "10-test_server" not in daemon.names("containers")


def test_the_end_of_a_run_names_the_projects_it_leaves_alone(tmp_path, daemon):
    """One DEBUG line says which and why; there is none when there is no such one."""

    def lines(folder):
        with patch.object(logging.getLogger("ExperimentManager"), "debug") as debug:
            run_experiment(folder)
        calls = [call.args for call in debug.call_args_list]
        return [x[0] % x[1:] for x in calls if "left alone" in x[0]]

    daemon.things["containers"]["0-test_server"].finished = ago(minutes=5)
    assert lines(tmp_path / "first") == [
        "Docker cleanup: left alone, as live or not known to have stopped more than "
        "an hour ago: 0-test, live, starting"
    ]

    for name in ("0-test_server", "live_server", "live_done", "starting_server"):
        del daemon.things["containers"][name]
    assert lines(tmp_path / "second") == []


def test_nothing_is_removed_when_the_times_cannot_be_judged(
    tmp_path, daemon, monkeypatch
):
    """An error after the listing leaves no container to remove unjudged."""

    def broken(_written, _age):
        raise RuntimeError("no clock")

    monkeypatch.setattr(docker_image_cache, "is_older_than", broken)

    run_experiment(tmp_path)

    assert_only_these_went(daemon, images={"<ours>"})


def test_only_the_end_of_a_run_waits_an_hour(daemon):
    """A test's own sweep and ``panther admin`` take what has just stopped."""
    for name in ("0-test_server", "10-test_server"):
        daemon.things["containers"][name].finished = ago()

    NetworkEnvironmentUtils.cleanup_docker_resources("0-test")
    assert "0-test_server" not in daemon.names("containers")

    run_admin("docker", "--containers")
    assert "10-test_server" not in daemon.names("containers")


# -- a test's own sweep ------------------------------------------------------


def test_a_tests_sweep_removes_only_its_own_project(daemon):
    """A project whose name only contains this one's keeps everything."""
    daemon.add("images", "0-test:latest", BUILT, tags=["0-test:latest"])
    daemon.add("images", "0-test-2:latest", BUILT, tags=["0-test-2:latest"])

    removed = NetworkEnvironmentUtils.cleanup_docker_resources("0-test")

    assert dict(removed) == {kind: 1 for kind in KINDS}
    assert "0-test:latest" not in daemon.names("images")
    assert "0-test-2:latest" in daemon.names("images")
    assert_only_these_went(
        daemon,
        containers={"0-test_server"},
        volumes={"0-test_logs"},
        networks={"0-test_panther_network"},
    )


def test_a_tests_sweep_leaves_a_users_image_with_the_projects_name(daemon):
    """An image PANTHER did not build stays, even with the very name."""
    daemon.add("images", "0-test:latest", None, tags=["0-test:latest"])

    NetworkEnvironmentUtils.cleanup_docker_resources("0-test")

    assert "0-test:latest" in daemon.names("images")


# -- a busy port -------------------------------------------------------------


def test_a_busy_port_prunes_only_panthers_networks(daemon, monkeypatch):
    """The user's unused networks stay; so does the network of a live run."""

    class BusySocket:
        """A socket on a host where port 20000 is taken."""

        def __init__(self, *_args, **_kwargs):
            """Take what socket.socket takes."""

        def __enter__(self):
            return self

        def __exit__(self, *_exc_info):
            return None

        def bind(self, address):
            """Refuse the one port."""
            if address[1] == 20000:
                raise OSError(errno.EADDRINUSE, "Address already in use")

        def __getattr__(self, _name):
            return lambda *_args: None

    monkeypatch.setattr(socket, "socket", BusySocket)
    service = SimpleNamespace(
        service_name="server",
        ports=["20000:4443/udp"],
        service_config_to_test=SimpleNamespace(ports=["20000:4443/udp"]),
    )

    DockerComposePortManager().check_port_availability([service], "0-test-3")

    # The network of the run about to start has nothing up on it yet
    assert_only_these_went(
        daemon, networks=of(FINISHED | {"starting"}, "panther_network")
    )


# -- panther admin -----------------------------------------------------------


def run_admin(*args):
    """Run ``panther admin`` with ``args`` and return its output."""
    result = CliRunner().invoke(admin, list(args), obj={})
    assert result.exit_code == 0, result.output
    return result.output


def closing_line(output):
    """Return the last line a command printed."""
    return output.strip().splitlines()[-1]


def test_admin_teardown_stops_and_removes_everything_panther_made(daemon):
    """A live run goes too, and the user's objects stay."""
    output = run_admin("teardown", "--force")

    every = FINISHED | LIVE
    assert_only_these_went(
        daemon,
        containers=of(every, "server") | {"live_done"},
        volumes=of(every, "logs"),
        networks=of(every, "panther_network"),
    )
    assert closing_line(output) == (
        "Teardown completed successfully. containers stopped: 1, "
        "containers removed: 6, networks removed: 5, volumes removed: 5"
    )


def test_admin_teardown_names_the_steps_it_could_not_finish(daemon):
    """It goes on past a refusal, and does not say that it completed."""
    daemon.refused.add("0-test_panther_network")

    output = run_admin("teardown", "--force")

    assert daemon.names("networks") == THEIRS["networks"] | {"0-test_panther_network"}
    assert daemon.names("volumes") == THEIRS["volumes"]
    assert closing_line(output) == (
        "Teardown not finished (Removing networks). containers stopped: 1, "
        "containers removed: 6, networks removed: 4, volumes removed: 5"
    )
    assert "completed successfully" not in output


@pytest.mark.parametrize(
    "kind, name, step, counts",
    [
        ("containers", "0-test_server", "Removing containers", (1, 5, 5, 5)),
        ("containers", "live_server", "Stopping containers", (0, 5, 5, 5)),
        ("networks", "0-test_panther_network", "Removing networks", (1, 6, 4, 5)),
        ("volumes", "0-test_logs", "Cleaning volumes", (1, 6, 5, 4)),
    ],
)
def test_admin_teardown_passes_over_what_went_since_the_listing(
    daemon, kind, name, step, counts
):
    """A run that teardown stops may remove its own objects at the same time."""
    daemon.vanishing.add(name)

    output = run_admin("teardown", "--force")

    for each in KINDS[:3]:
        assert daemon.names(each) == THEIRS[each], each
    assert f"{step} completed" in output
    assert "not finished" not in output
    assert closing_line(output) == (
        "Teardown completed successfully. containers stopped: {}, "
        "containers removed: {}, networks removed: {}, volumes removed: {}"
    ).format(*counts)


def test_admin_teardown_gives_the_reason_of_what_is_still_there(daemon):
    """The refusal of a container that went meanwhile is not the one told."""
    daemon.vanishing.add("0-test_server")
    daemon.refused.add("10-test_server")

    output = run_admin("teardown", "--force")

    assert daemon.names("containers") == THEIRS["containers"] | {"10-test_server"}
    assert (
        "Removing containers not finished: Error: conflict: 10-test_server is in use"
        in output
    )
    assert closing_line(output).startswith(
        "Teardown not finished (Removing containers, Cleaning volumes). "
    )


def test_admin_teardown_believes_a_refusal_it_cannot_check(daemon, monkeypatch):
    """The daemon may be gone by the second listing: the step is not finished."""

    def then_gone(argv, **kwargs):
        result = daemon.run(argv, **kwargs)
        if argv[1:3] == ["network", "rm"] and result.returncode:
            daemon.unlistable.add("networks")
        return result

    daemon.refused.add("0-test_panther_network")
    monkeypatch.setattr(subprocess, "run", then_gone)

    assert closing_line(run_admin("teardown", "--force")).startswith(
        "Teardown not finished (Removing networks). "
    )


@pytest.mark.parametrize(
    "kind, steps",
    [
        ("containers", "Stopping containers, Removing containers"),
        ("networks", "Removing networks"),
        ("volumes", "Cleaning volumes"),
    ],
)
def test_admin_teardown_is_not_finished_when_a_kind_cannot_be_listed(
    daemon, kind, steps
):
    """What Docker does not list may still be there."""
    daemon.unlistable.add(kind)

    output = run_admin("teardown", "--force")

    assert f"not finished: Error: cannot list {kind}" in output
    assert f"Teardown not finished ({steps}" in closing_line(output)


def test_admin_teardown_starts_no_program_but_docker(daemon, monkeypatch):
    """It asks for docker alone, and neither looks for a file nor deletes one."""
    programs = []
    refused = []

    def noted(argv, **kwargs):
        programs.append(argv[0])
        return daemon.run(argv, **kwargs)

    def refusal(name):
        def refuse(*args, **_kwargs):
            refused.append((name, args))
            raise PermissionError(f"teardown called {name}")

        return refuse

    # subprocess.check_output goes through run, subprocess.call through Popen. On
    # Python 3.10 a Path does not look the functions of os up again.
    others = [
        (subprocess, "Popen"),
        *((os, name) for name in ("system", "listdir", "scandir", "walk")),
        *((os, name) for name in ("remove", "unlink", "rmdir")),
        *((Path, name) for name in ("glob", "rglob", "iterdir", "unlink", "rmdir")),
        (glob, "glob"),
        (shutil, "rmtree"),
    ]
    # Given back as soon as teardown is over: pytest needs them itself.
    with monkeypatch.context() as during:
        during.setattr(subprocess, "run", noted)
        for owner, name in others:
            during.setattr(owner, name, refusal(f"{owner.__name__}.{name}"))
        run_admin("teardown", "--force")

    assert set(programs) == {"docker"}
    assert refused == []


def test_admin_teardown_counts_what_a_partly_refused_stop_stopped(daemon):
    """One stop is given both; what does not stop stays, with its volume."""
    daemon.add_project("stuck", "running")
    daemon.refused.add("stuck_server")

    output = run_admin("teardown", "--force")

    assert len([c for c in daemon.commands if c[1] == "stop"]) == 1
    assert "stuck_server" in daemon.names("containers")
    assert "stuck_logs" in daemon.names("volumes")
    assert "Stopping containers, Removing containers" in closing_line(output)
    assert "containers stopped: 1," in closing_line(output)
    assert_theirs_stay(daemon)


def test_admin_teardown_runs_no_removal_with_nothing_to_remove(daemon):
    """Docker refuses a stop or a removal that names nothing."""
    for kind in KINDS:
        for name in before()[kind] - THEIRS[kind]:
            del daemon.things[kind][name]

    output = run_admin("teardown", "--force")

    assert [c for c in daemon.commands if "ps" not in c and "ls" not in c] == []
    assert closing_line(output) == (
        "Teardown completed successfully. containers stopped: 0, "
        "containers removed: 0, networks removed: 0, volumes removed: 0"
    )


def test_admin_teardown_without_docker_is_not_finished(daemon, monkeypatch):
    """Each docker step is named when docker is not installed."""

    def no_docker(_argv, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory", "docker")

    monkeypatch.setattr(subprocess, "run", no_docker)

    assert closing_line(run_admin("teardown", "--force")).startswith(
        "Teardown not finished (Stopping containers, Removing containers, "
        "Removing networks, Cleaning volumes). "
    )


def test_admin_teardown_says_what_goes_before_it_asks(daemon):
    """The question names the running containers and the volumes, and no file."""
    result = CliRunner().invoke(admin, ["teardown"], input="n\n", obj={})

    assert "stop PANTHER's running Docker containers" in result.output
    assert "volumes" in result.output
    assert "/tmp" not in result.output
    assert "files" not in result.output
    assert daemon.commands == []


def test_admin_teardown_help_speaks_of_docker_only():
    """Its help names no file; the group's example promises Docker's objects only."""
    output = run_admin("teardown", "--help")

    assert "Clean up PANTHER's Docker resources." in output
    assert "/tmp" not in output
    assert "files" not in output

    of_the_group = run_admin("--help")

    [example] = [
        line for line in of_the_group.splitlines() if "admin teardown --force" in line
    ]
    assert example.endswith("# Clean up PANTHER's Docker resources")
    assert "Clean up everything" not in of_the_group


def test_admin_status_counts_only_panthers_running_containers(daemon, monkeypatch):
    """The user's running container with a ``panther`` label is not counted."""
    daemon.add("containers", "my_panther_web", {"panther": "mine"}, "running")

    output = run_admin("status")

    assert "PANTHER Containers: 1 running" in output
    assert "live_server" in output
    assert "my_panther_web" not in output


def test_admin_containers_removes_only_stopped_ones(daemon):
    """A dead one goes; one that runs, runs again or is about to start stays."""
    daemon.add("containers", "0-test_client", {PROJECT: "0-test"}, "dead")
    daemon.restarted.add("0-test_server")

    output = run_admin("docker", "--containers")

    assert "0-test_client" not in daemon.names("containers")
    assert_only_these_went(
        daemon, containers={"10-test_server", "0-test-2_server", "live_done"}
    )
    assert "Removing PANTHER containers: 4 items processed" in output


def test_admin_containers_passes_over_one_that_goes_during_the_listing(daemon):
    """Another process may remove one between its listing and its inspection."""
    daemon.vanishing.add("0-test_server")

    output = run_admin("docker", "--containers")

    assert_only_these_went(daemon, containers=of(FINISHED, "server") | {"live_done"})
    assert "Removing PANTHER containers: 3 items processed" in output


def test_admin_volumes_removes_only_panthers_unused_volumes(daemon):
    """A volume that a container still uses stays, as Docker refuses it."""
    daemon.add("volumes", "older_logs", {PROJECT: "older"})

    output = run_admin("docker", "--volumes")

    assert "older_logs" not in daemon.names("volumes")
    assert_only_these_went(daemon)
    assert "Removing PANTHER volumes: 1 items processed" in output


def test_admin_images_all_removes_what_panther_built(daemon):
    """Every image with PANTHER's label goes, tagged or not."""
    run_admin("docker", "--images-all")

    assert_only_these_went(daemon, images=SERVICE_IMAGES | {BASE_IMAGE, "<ours>"})


def test_admin_images_services_keeps_the_base_image(daemon):
    """The base image is kept in each runtime mode, and an untagged image too."""
    run_admin("docker", "--images-services")

    assert_only_these_went(daemon, images=SERVICE_IMAGES)


@pytest.mark.parametrize(
    "option, images",
    [
        ("--system-all", SERVICE_IMAGES | {BASE_IMAGE, "<ours>"}),
        ("--system-services", SERVICE_IMAGES),
    ],
)
def test_admin_system_cleanups_touch_only_what_panther_made(daemon, option, images):
    """No running container goes, whatever its images."""
    run_admin("docker", option)

    assert_only_these_went(
        daemon,
        containers=of(FINISHED, "server") | {"live_done"},
        volumes=of(FINISHED, "logs"),
        images=images,
    )


def test_admin_show_registry_counts_only_what_panther_built(daemon):
    """The user's images count in the total alone."""
    output = run_admin("docker", "--show-registry")

    assert "Total images: 8" in output
    assert "PANTHER images: 4" in output
    assert "PANTHER image size: 4.0 MB" in output


def test_admin_prune_cache_removes_only_panthers_old_data(daemon):
    """What is younger than --cache-max-age stays, and so does the user's."""
    young = ago(1)
    daemon.things["containers"]["10-test_server"].created = young
    daemon.things["volumes"]["0-test_logs"].created = young
    daemon.add("images", "<ours, young>", BUILT, created=young)

    run_admin("docker", "--prune-cache", "--cache-max-age", "7")

    assert "<ours, young>" in daemon.names("images")
    # Docker's own container prune takes a created container too
    assert_only_these_went(
        daemon,
        containers={"0-test_server", "0-test-2_server", "live_done"}
        | {"starting_server"},
        volumes={"0-test-2_logs", "starting_logs"},
        images={"<ours>"},
    )


@pytest.mark.parametrize(
    "days, form, goes",
    [
        (30, "%Y-%m-%dT%H:%M:%SZ", True),
        (30, "%Y-%m-%dT%H:%M:%S.123456789Z", True),
        (30, "%Y-%m-%dT%H:%M:%S+02:00", True),
        (6, "%Y-%m-%dT%H:%M:%SZ", False),
        (6, "%Y-%m-%dT%H:%M:%S.123456789-05:00", False),
        (30, None, False),
        (30, "", False),
        (30, "last month", False),
        (30, "2020-13-45T00:00:00Z", False),
        (30, NEVER, False),
    ],
)
def test_admin_prune_cache_reads_a_volumes_age(daemon, days, form, goes):
    """A volume whose age cannot be read stays, and stops no other."""
    # The time is made here: a test's name may not change from run to run
    created = ago(days, form) if form else form
    daemon.add("volumes", "older_logs", {PROJECT: "older"})
    daemon.things["volumes"]["older_logs"].created = created
    daemon.add("volumes", "oldest_logs", {PROJECT: "oldest"})

    run_admin("docker", "--prune-cache")

    assert ("older_logs" not in daemon.names("volumes")) is goes
    assert "oldest_logs" not in daemon.names("volumes")


def test_admin_prune_cache_takes_the_age_it_is_given(daemon):
    """At 60 days, all that is 30 days old stays, an unused volume too."""
    daemon.add("volumes", "older_logs", {PROJECT: "older"}, created=ago(30))
    daemon.add("volumes", "oldest_logs", {PROJECT: "oldest"}, created=ago(61))

    run_admin("docker", "--prune-cache", "--cache-max-age", "60")

    assert "oldest_logs" not in daemon.names("volumes")
    assert "older_logs" in daemon.names("volumes")
    assert_only_these_went(daemon)


@pytest.mark.parametrize("kind", ["containers", "volumes", "images"])
def test_admin_prune_cache_goes_on_when_one_kind_fails(daemon, kind):
    """The other two kinds are pruned, and the failure is told, not counted."""
    daemon.add("volumes", "older_logs", {PROJECT: "older"})
    daemon.unlistable.add(kind)

    output = run_admin("docker", "--prune-cache")

    assert f"Could not prune {kind}" in output
    assert "Pruning build cache: 0 items processed" in output
    left = {
        "containers": "0-test_server" in daemon.names("containers"),
        "volumes": "older_logs" in daemon.names("volumes"),
        "images": "<ours>" in daemon.names("images"),
    }
    assert left == {k: k == kind for k in left}
    assert_theirs_stay(daemon)


# -- the label itself --------------------------------------------------------


def test_docker_run_labels_the_environments_container_with_its_name():
    """The cleanups then find the localhost environment's container."""
    command = StagedDockerMixin.get_environment_docker_run_command(
        SimpleNamespace(), image_name="picoquic:latest", container_name="localhost_a"
    )

    assert f"--label {PROJECT}=localhost_a" in " ".join(command)
    assert command.index("--label") < command.index("picoquic:latest")
