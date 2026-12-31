"""A service's image is named after the build arguments its build file takes.

``docker.build_args``, the global ones and the service's own, reach the build of
the service's image. The image's name holds a short hash of those that the build
file declares with ``ARG``. So two services of one program that differ in them
have an image each, also within one test, and an argument changed between two runs
gives another image. Without such an argument a name is what it always was.

The service manager looks an image up before the builder builds it: both must
give the same name. The Docker daemon and the ``docker`` command are replaced;
the builder and the service manager's part are real, on an ARM machine.
"""

import io
import logging
import platform
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import ImageNotFound

from panther.config.core.models.global_config import (
    DockerConfig,
    GlobalConfig,
    ServiceDockerOverrideConfig,
)
from panther.config.core.models.service import ServiceConfig
from panther.core.docker_builder import docker_builder, tag_generator
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.docker_builder.plugin_mixin.service_manager_docker_mixin import (
    ServiceManagerDockerMixin,
)

BUILDER_MODULE = "panther.core.docker_builder.docker_builder"
TAKES_FLAVOUR = "FROM panther_base_service\nARG FLAVOUR=plain\n"
TAKES_NOTHING = "FROM panther_base_service\n"
#: The first 8 hex digits of the SHA-256 of [["FLAVOUR", "one"]]
CODE_OF_ONE = "17095442"
FORK = "https://example.org/fork.git"


class Service(ServiceManagerDockerMixin):
    """The attributes prepare() reads from a service manager."""

    def __init__(self, name, global_config, **fields):
        super().__init__()
        self.implementation_name = self.service_name = name
        self.global_config = global_config
        self.service_config_to_test = ServiceConfig(
            implementation={"name": "picoquic", "type": "iut"},
            protocol={"name": "quic", "role": "server"},
            **fields,
        )

    def get_test_context(self):
        return None

    def notify_service_event(self, event, **kwargs):
        """Drop the event: these tests read the images only."""


class Daemon:
    """A Docker daemon that keeps its images, and the ``docker`` command."""

    def __init__(self):
        self.images = {}  # name -> the build arguments it was built with
        self.builds = []  # (name, build file's name) of each build
        self.client = MagicMock()
        self.client.images.get.side_effect = self.get
        self.client.images.build.side_effect = self.build

    def get(self, name):
        if name not in self.images:
            raise ImageNotFound(name)
        return MagicMock(id=f"sha256:{name}")

    def build(self, tag, dockerfile, buildargs, **kwargs):
        self.builds.append((tag, dockerfile))
        self.images[tag] = dict(buildargs)
        return MagicMock(id=f"sha256:{tag}"), []

    def run(self, command, *args, **kwargs):
        return subprocess.CompletedProcess(command, 0, "default\n", "")

    def popen(self, command, *args, **kwargs):
        """The Buildx build, which prints nothing and exits 0."""
        given = [b for a, b in zip(command, command[1:]) if a == "--build-arg"]
        self.build(
            command[command.index("--tag") + 1],
            command[command.index("--file") + 1],
            dict(one.split("=", 1) for one in given),
        )
        return SimpleNamespace(
            stdout=io.StringIO(),
            stderr=io.StringIO(),
            wait=lambda timeout=None: 0,
            poll=lambda: 0,
            kill=lambda: None,
        )

    def service_builds(self):
        """Return the name of each image built that is not a base image."""
        return [name for name, _ in self.builds if "base_service" not in name]


@pytest.fixture
def daemon(home, monkeypatch, tmp_path):
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    monkeypatch.chdir(tmp_path)
    fake = Daemon()
    DockerBuilder.reset_singleton()
    with (
        patch(f"{BUILDER_MODULE}.docker.from_env", return_value=fake.client),
        patch(f"{BUILDER_MODULE}.subprocess.run", side_effect=fake.run),
        patch(f"{BUILDER_MODULE}.subprocess.Popen", side_effect=fake.popen),
    ):
        yield fake
    DockerBuilder.reset_singleton()


@pytest.fixture(
    params=[(True, "linux/amd64"), (False, "linux/amd64"), (False, "linux/arm64")],
    ids=["buildx", "plain-for-another-platform", "plain"],
)
def way(request):
    """The ways to build, as docker settings."""
    use_buildx, target = request.param
    return {"use_buildx": use_buildx, "target_platform": target}


@pytest.fixture
def prepare(daemon, tmp_path):
    """Return a function that prepares one service and returns it.

    ``files`` gives the text of each build file by program; a program is
    ``picoquic`` unless ``name`` says otherwise.
    """
    files = {"picoquic": {"Dockerfile": TAKES_FLAVOUR}}

    def folder_of(name):
        folder = tmp_path / name
        folder.mkdir(exist_ok=True)
        for file_name, text in files[name].items():
            (folder / file_name).write_text(text)
        return SimpleNamespace(path=str(folder))

    def make(settings, build_args=None, name="picoquic", own=None, **fields):
        config = GlobalConfig(
            docker=DockerConfig(
                **{
                    "force_build_docker_image": False,
                    "log_docker_image_build": False,
                    **settings,
                }
            )
        )
        own = ServiceDockerOverrideConfig(build_args=build_args, **(own or {}))
        service = Service(name, config, docker=own, **fields)
        service.prepare(SimpleNamespace(get_plugin=folder_of, experiment_context=None))
        return service

    make.files = files
    return make


# --- each service runs its own image -------------------------------------------


@pytest.mark.parametrize("forced", [False, True], ids=["not-forced", "forced"])
def test_two_services_of_one_test_run_an_image_each(daemon, prepare, way, forced):
    """Both images are there when the test starts, after both are prepared."""
    way["force_build_docker_image"] = forced
    services = [prepare(way, {"FLAVOUR": flavour}) for flavour in ("one", "two")]

    tags = [service.docker_image_tag for service in services]
    assert [daemon.images[tag]["FLAVOUR"] for tag in tags] == ["one", "two"]
    assert daemon.service_builds() == tags


@pytest.mark.parametrize("forced", [False, True], ids=["not-forced", "forced"])
def test_each_test_of_a_run_gets_its_own_arguments(daemon, prepare, way, forced):
    """A set of arguments is built once in a run, and used by each later test."""
    way["force_build_docker_image"] = forced
    ran = []
    for flavour in ("one", "two", "one", None):
        service = prepare(way, flavour and {"FLAVOUR": flavour})
        ran.append(daemon.images[service.docker_image_tag].get("FLAVOUR"))

    assert ran == ["one", "two", "one", None]
    assert len(daemon.service_builds()) == 3


def test_an_argument_changed_between_two_runs_gives_another_image(daemon, prepare, way):
    """Builds are not forced: an image is used unchecked under its name."""
    tags = []
    for flavour in ("one", "two", "one"):
        DockerBuilder.reset_singleton()
        tags.append(prepare(way, {"FLAVOUR": flavour}).docker_image_tag)

    assert [daemon.images[tag]["FLAVOUR"] for tag in tags] == ["one", "two", "one"]
    assert daemon.service_builds() == tags[:2]


# --- the name --------------------------------------------------------------------


def test_the_name_ends_in_a_code_that_is_the_same_on_each_machine(prepare, way):
    platform_name = way["target_platform"].replace("/", "-")
    if not way["use_buildx"]:
        platform_name = "linux-arm64"
    plain = f"picoquic-latest:latest-{platform_name}"

    assert prepare(way).docker_image_tag == plain
    assert (
        prepare(way, {"FLAVOUR": "one"}).docker_image_tag
        == f"{plain}-args{CODE_OF_ONE}"
    )


def test_the_order_of_the_arguments_does_not_matter(daemon, prepare, way):
    prepare.files["picoquic"]["Dockerfile"] += "ARG COLOUR\n"
    given = {"FLAVOUR": "one", "COLOUR": "red"}

    first = prepare(way, given)
    second = prepare(way, dict(reversed(given.items())))
    other = prepare(way, {"FLAVOUR": "red", "COLOUR": "one"})

    assert first.docker_image_tag == second.docker_image_tag
    assert daemon.service_builds() == [first.docker_image_tag, other.docker_image_tag]


@pytest.mark.parametrize("own", [False, True], ids=["global", "service"])
def test_an_argument_the_build_file_does_not_take_changes_no_name(
    daemon, prepare, way, own
):
    """Docker still receives it, as before."""
    prepare.files["other"] = {"Dockerfile": TAKES_NOTHING}
    given = {"FLAVOUR": "one"}
    plain = prepare(way, name="other").docker_image_tag
    if not own:
        way["build_args"] = given
    daemon.images.clear()

    other = prepare(way, own and given or None, name="other")
    picoquic = prepare(way, own and given or None)

    assert other.docker_image_tag == plain
    assert daemon.images[plain]["FLAVOUR"] == "one"
    assert picoquic.docker_image_tag.endswith(f"-args{CODE_OF_ONE}")


def test_a_services_argument_wins_over_the_global_one_in_the_name_too(
    daemon, prepare, way
):
    way["build_args"] = {"FLAVOUR": "two"}

    service = prepare(way, {"FLAVOUR": "one"})

    assert service.docker_image_tag.endswith(f"-args{CODE_OF_ONE}")
    assert daemon.images[service.docker_image_tag]["FLAVOUR"] == "one"


def test_a_base_image_takes_no_argument_and_keeps_its_name(daemon, prepare, way):
    """And a service's build starts from it."""
    prepare(way)
    plain = [name for name in daemon.images if "base_service" in name]
    daemon.images.clear()
    way["build_args"] = {"FLAVOUR": "one", "RUNTIME_MODE": "debug"}

    service = prepare(way)

    bases = [name for name in daemon.images if "base_service" in name]
    assert bases == plain
    assert "FLAVOUR" not in daemon.images[bases[0]]
    assert daemon.images[service.docker_image_tag]["BASE_IMAGE"] in bases


def test_what_panther_sets_itself_is_no_part_of_the_code(daemon, prepare, way):
    """The build takes none of the user's values, so the image is the same one."""
    names = sorted(docker_builder.FRAMEWORK_BUILD_ARGS - {"SOURCE_REPOSITORY"})
    text = TAKES_NOTHING + "".join(
        # One that needs BuildKit would decide how the image is built
        f"ARG {name}\n"
        for name in names
        if not name.startswith(("TARGET", "BUILDP", "BUILDA", "BUILDO"))
    )
    prepare.files["picoquic"]["Dockerfile"] = text
    plain = prepare(way).docker_image_tag
    set_by_panther = daemon.images.pop(plain)

    tag = prepare(way, {name: "the-users" for name in names}).docker_image_tag

    assert tag == plain
    assert daemon.images[tag] == set_by_panther
    assert set(set_by_panther) == set(names) - {"DEBUG_CFLAGS"}


def test_a_fork_is_not_counted_twice(prepare, way):
    prepare.files["picoquic"]["Dockerfile"] += "ARG SOURCE_REPOSITORY\n"

    by_field = prepare(way, source_repository=FORK).docker_image_tag
    by_argument = prepare(way, {"SOURCE_REPOSITORY": FORK}).docker_image_tag
    both = prepare(way, {"SOURCE_REPOSITORY": FORK, "FLAVOUR": "one"}).docker_image_tag

    assert by_argument == by_field
    assert "-args" not in by_field
    plain, source, code = by_field.rpartition("-src")
    assert both == f"{plain}-args{CODE_OF_ONE}{source}{code}"


def test_a_long_name_is_cut_before_the_code():
    tags = [
        tag_generator.generate_image_tag(
            "p" * 90 + end,
            "rfc9000",
            "latest",
            target_platform="linux/amd64",
            source_repository=repository,
            build_args={"FLAVOUR": "one"},
        )
        for end in "ab"
        for repository in (None, FORK)
    ]

    assert len(set(tags)) == 4
    for tag in tags:
        assert len(tag) <= tag_generator.MAX_TAG_LENGTH
        assert f"-linux-amd64-args{CODE_OF_ONE}" in tag


# --- a secret --------------------------------------------------------------------


def test_a_value_is_in_no_name_and_no_line(daemon, prepare, way):
    prepare.files["picoquic"]["Dockerfile"] += "ARG GITHUB_TOKEN\n"
    lines = []

    def keep(logger, level, message, args, **kwargs):
        lines.append(str(message) % args if args else str(message))

    with patch.object(logging.Logger, "_log", keep):
        service = prepare(way, {"GITHUB_TOKEN": "canary-value"})

    assert daemon.images[service.docker_image_tag]["GITHUB_TOKEN"] == "canary-value"
    assert "canary-value" not in "\n".join([*daemon.images, *lines])
    said = [line for line in lines if "named after its build arguments" in line]
    assert said == [
        "The image of picoquic is named after its build arguments: GITHUB_TOKEN"
    ]


# --- the build file --------------------------------------------------------------


@pytest.mark.parametrize(
    "settings, own, dockerfile, used",
    [
        ({"use_buildx": True}, {}, TAKES_NOTHING, "Dockerfile.buildkit"),
        ({"use_buildx": False}, {}, TAKES_NOTHING, "Dockerfile"),
        (
            {"use_buildx": False},
            {},
            TAKES_NOTHING + "ARG TARGETARCH\n",
            "Dockerfile.buildkit",
        ),
        (
            {"use_buildx": True},
            {"use_buildx": False},
            TAKES_NOTHING,
            "Dockerfile.buildkit",
        ),
        (
            {"use_buildx": True, "target_platform": "linux/arm64"},
            {"use_buildx": False},
            TAKES_NOTHING,
            "Dockerfile",
        ),
    ],
    ids=["buildx", "plain", "needs-buildkit", "own-no-but-cross", "own-no"],
)
def test_the_arguments_of_the_file_that_the_build_uses_count(
    daemon, prepare, settings, own, dockerfile, used
):
    """A build can take the BuildKit file also when Buildx is not asked for."""
    prepare.files["picoquic"] = {
        "Dockerfile": dockerfile + "ARG OF_THE_PLAIN\n",
        "Dockerfile.buildkit": TAKES_NOTHING + "ARG OF_BUILDKIT\n",
    }
    settings = {"target_platform": "linux/amd64", **settings}
    taken = "OF_THE_PLAIN" if used == "Dockerfile" else "OF_BUILDKIT"
    names = {}

    for given in ("", "OF_THE_PLAIN", "OF_BUILDKIT"):
        service = prepare(settings, {given: "x"} if given else None, own=own)
        names[given] = service.docker_image_tag
        assert service.docker_image_tag in daemon.images

    assert {given for given in names if names[given] != names[""]} == {taken}
    assert {file for name, file in daemon.builds if "base" not in name} == {used}


@pytest.mark.parametrize(
    "text, names",
    [
        ("ARG A\nARG B=1\n", {"A", "B"}),
        ("arg A\n  ARG\tb=1\n", {"A", "b"}),
        ("ARG A=\"x B y\" C='z D' E\n", {"A", "C", "E"}),
        ("ARG A=1 \\\n  # a comment\n  B=2 \\\r\n  C\r\n", {"A", "B", "C"}),
        ("# ARG A\n#ARG B\nENV ARG=1\nRUN echo ARG C\n", set()),
        ("RUN echo \\\n  ARG A\n", set()),
        ('ARG A="open\nARG B', {"A", "B"}),
        ("", set()),
    ],
)
def test_the_names_a_build_file_declares(text, names):
    assert tag_generator.declared_build_args(text) == names


# --- a prebuilt image ------------------------------------------------------------


@pytest.mark.parametrize(
    "there, used, lost",
    [
        (["full", "plain"], "full", []),
        (["no-flags", "no-arguments", "plain"], "no-flags", ["flags"]),
        (["no-arguments", "plain"], "no-arguments", ["FLAVOUR"]),
        (["plain"], "plain", ["flags", "FLAVOUR"]),
    ],
    ids=["full", "without-flags", "without-arguments", "plain"],
)
def test_a_prebuilt_image_without_the_arguments_serves_with_a_warning(
    daemon, prepare, way, there, used, lost
):
    """As one without gdb's compile flags does. Nothing is built."""
    machine = way["target_platform"].replace("/", "-")
    code = f"-args{CODE_OF_ONE}"
    names = {
        "full": f"picoquic-latest:latest-g-{machine}{code}",
        "no-flags": f"picoquic-latest:latest-{machine}{code}",
        "no-arguments": f"picoquic-latest:latest-g-{machine}",
        "plain": f"picoquic-latest:latest-{machine}",
    }
    daemon.images.update({names[one]: {} for one in there})
    lines = []

    def keep(logger, level, message, args, **kwargs):
        if level == logging.WARNING and "do not apply" in str(message):
            lines.append(str(message) % args)

    with (
        patch.object(Service, "_gdb_compile_flags", return_value="-g"),
        patch.object(logging.Logger, "_log", keep),
    ):
        service = prepare(way, {"FLAVOUR": "one"}, build_from_source=False)

    assert service.docker_image_tag == names[used]
    assert daemon.builds == []
    assert len(lines) == bool(lost)
    for line in lines:
        assert names["full"] in line
        assert ("compile flags" in line, "FLAVOUR" in line) == (
            "flags" in lost,
            "FLAVOUR" in lost,
        )
