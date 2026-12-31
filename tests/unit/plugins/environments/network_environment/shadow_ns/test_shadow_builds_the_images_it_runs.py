"""Shadow starts an image it built, and that image holds the test's programs.

The simulator has an image of its own, kept between tests and built when it is
absent, or once in an experiment that forces builds. Each test then builds the
image its container starts: the simulator, with every service's compiled files.
Docker is stood in.
"""

import json
import platform
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from panther.core.docker_builder.caching.docker_image_cache import PANTHER_PROJECT_LABEL
from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.exceptions.fast_fail import DockerComposeException


def last_base(dockerfile):
    """Return the image a Dockerfile's last stage starts from."""
    return re.findall(r"^FROM (?:--platform=\S+ )?(\S+)", dockerfile, re.M)[-1]


@pytest.mark.parametrize("force", [False, True], ids=["reuse", "force"])
def test_a_test_on_a_host_with_no_shadow_image_builds_and_starts_one(
    stand_in, tmp_path, force
):
    """The image started is the last one built, on the simulator built first."""
    shadow = stand_in.set_up_shadow(tmp_path, force=force)
    daemon = stand_in.Docker()

    stand_in.launch(shadow, daemon)

    simulator, test_image = daemon.built
    assert daemon.container["image"] == stand_in.tagged(test_image)
    assert last_base(daemon.dockerfiles[stand_in.tagged(test_image)]) == simulator
    assert simulator != test_image


@pytest.mark.parametrize("force", [False, True], ids=["reuse", "force"])
def test_the_simulators_image_outlives_the_test_and_is_not_built_again(
    stand_in, tmp_path, force
):
    """A second test finds the first one's simulator image, not its test image."""
    daemon = stand_in.Docker()
    built = []
    # One Docker builder for both, as the tests of an experiment have
    with stand_in.standing_in(daemon):
        for number in ("first", "second"):
            (tmp_path / number).mkdir()
            shadow = stand_in.set_up_shadow(tmp_path / number, force=force)
            shadow.env.env_config_to_test.enable_background_monitoring = False
            shadow.env.run()
            simulator = last_base(daemon.dockerfiles[daemon.container["image"]])
            test_image = daemon.container["image"]
            built.append(daemon.built.count(simulator))
            shadow.env.teardown_environment()
            assert daemon.container is None
            assert simulator in daemon.images
            assert test_image not in daemon.images

    assert built == [1, 1]
    assert daemon.built.count(test_image.removesuffix(":latest")) + daemon.built.count(
        test_image
    ) == len(built), "each test builds its own image"


def test_a_failed_build_of_the_test_image_starts_nothing(stand_in, tmp_path):
    """A service whose image is missing stops the launch at the build."""
    shadow = stand_in.set_up_shadow(tmp_path, "picoquic-pair")
    daemon = stand_in.Docker()

    with pytest.raises(DockerComposeException):
        stand_in.launch(shadow, daemon)

    assert "build" in daemon.verbs()
    assert "run" not in daemon.verbs()


def test_a_failed_build_of_the_simulator_starts_nothing(stand_in, tmp_path):
    """The launch stops there: no image of the test is built, nothing is run."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = stand_in.Docker()
    daemon.fails = True

    with pytest.raises(RuntimeError, match="Shadow NS Docker image build failed"):
        stand_in.launch(shadow, daemon)

    assert daemon.built == []
    assert not {"build", "run"} & set(daemon.verbs())


@pytest.mark.parametrize("force", [False, True], ids=["reuse", "force"])
@pytest.mark.parametrize("first", [0, 1], ids=["needs-buildkit-first", "plain-first"])
def test_the_simulator_has_one_name_whatever_was_built_before(
    stand_in, tmp_path, first, force
):
    """On a host of another platform, the last service's Dockerfile names nothing."""
    texts = ["FROM a\nRUN --mount=type=cache,target=/c true\n", "FROM a\n"]
    daemon = stand_in.Docker()
    daemon.buildx = True
    with (
        patch.object(platform, "machine", lambda: "arm64"),
        stand_in.standing_in(daemon),
    ):
        for number in (first, 1 - first):
            folder = tmp_path / str(number)
            folder.mkdir()
            last = folder / "Dockerfile"
            last.write_text(texts[number])
            shadow = stand_in.set_up_shadow(folder, force=force)
            docker = shadow.env.global_config.docker
            docker.use_buildx, docker.target_platform = False, "linux/amd64"
            # A service's image is built before
            builder = DockerBuilder.get_instance(global_config=shadow.env.global_config)
            with patch.object(builder, "_build_with_buildx"):
                builder.build_image("service", "", last, folder, config={})
            shadow.env.env_config_to_test.enable_background_monitoring = False
            shadow.env.run()
            shadow.env.teardown_environment()

    ((simulator, given),) = (
        (name, given)
        for name, given in daemon.platforms.items()
        if not name.startswith("service:")
    )
    assert daemon.built.count(simulator) == 1
    assert simulator.endswith(given.replace("/", "-")), "named by what it is built for"


def stage_script(dockerfile, name):
    """Return the script that prepares and compiles one service."""
    stage = dockerfile.split(f" AS {name}_stage\n", 1)[1]
    return re.search(r"^RUN <<'(\w+)'\n(.*?)\n\1$", stage, re.M | re.S).group(2)


@pytest.mark.parametrize(
    "services",
    ["picoquic-pair", "ivy-pair"],
)
def test_the_test_image_holds_every_services_compiled_files(
    stand_in, tmp_path, services
):
    """Each service is compiled on its own image, and its files are copied."""

    def add_steps(managers):
        for name, manager in managers.items():
            manager.run_cmd["pre_compile_cmds"].append(f"export WHO='{name}'")
            manager.run_cmd["compile_cmds"].append(
                {"command": f"make {name}\necho done", "metadata": {}}
            )
            manager.environments["QUOTED"] = 'a "b" \\ `c`'

    shadow = stand_in.set_up_shadow(tmp_path, services, prepare=add_steps)
    daemon = stand_in.Docker(*stand_in.service_images(shadow))

    stand_in.launch(shadow, daemon)

    dockerfile = daemon.dockerfiles[daemon.container["image"]]
    for name, manager in shadow.managers.items():
        assert (
            f"FROM --platform=linux/amd64 {manager.docker_image_tag} AS {name}_stage"
            in dockerfile
        )
        script = stage_script(dockerfile, name)
        steps = manager.run_cmd["pre_compile_cmds"] + manager.run_cmd["compile_cmds"]
        places = [
            script.index(f"\n{step if isinstance(step, str) else step['command']}")
            for step in steps
        ]
        assert places == sorted(places)
        assert 'export QUOTED="a \\"b\\" \\\\ \\`c\\`"' in script
        made = {
            word
            for line in re.findall(r"^mkdir -p (.*)$", script, re.M)
            for word in line.split()
        }
        kinds = ("pre-compile", "compile", "artifacts", "runtime")
        assert {f"/app/logs/{kind}" for kind in kinds} <= made
        assert "/app/coordination" in made
        stage = dockerfile.split(f" AS {name}_stage\n", 1)[1].split("\nFROM ")[0]
        role = "server" if name == "pico_server" else "client"
        assert f'\nENV ROLE="{role}"\n' in stage
        read = subprocess.run(["bash", "-n"], input=script, text=True, check=False)
        assert read.returncode == 0
        tester = name.startswith("ivy_")
        target = "/opt" if tester else f"/opt/{name}"
        copies = dockerfile.split("\nFROM ")[-1].splitlines()
        assert f"COPY --from={name}_stage /opt {target}" in copies
        assert f"COPY --from={name}_stage /app/logs /app/logs/{name}" in copies
        python = "/usr/local/lib/python3.10"
        assert (f"COPY --from={name}_stage {python} {python}" in copies) is tester
        assert (python in made) is tester
        # The simulator's image is as it was, but for the files copied in
        assert copies[0].startswith("--platform=linux/amd64 ")
        others = [line for line in copies[1:] if line and line[0] != "#"]
        assert all(line.startswith("COPY --from=") for line in others)


def test_a_name_no_shell_can_export_is_left_out_with_a_warning(stand_in, tmp_path):
    """The build's shell cannot read such a name; the warning gives no value."""

    def add_name(managers):
        managers["pico_server"].environments["my.name"] = "a-value"

    shadow = stand_in.set_up_shadow(tmp_path, "server", prepare=add_name)
    daemon = stand_in.Docker(*stand_in.service_images(shadow))
    with patch.object(shadow.env.logger, "warning") as warning:
        stand_in.launch(shadow, daemon)

    said = [call.args[0] % call.args[1:] for call in warning.call_args_list]
    assert len(said) == 1
    assert "pico_server" in said[0] and "'my.name'" in said[0]
    assert "a-value" not in said[0]
    assert "my.name" not in daemon.dockerfiles[daemon.container["image"]]


def test_the_container_reads_its_configuration_and_writes_where_the_host_looks(
    stand_in, tmp_path, monkeypatch
):
    """Every mount is absolute, and what the simulator writes is on the host."""
    monkeypatch.chdir(tmp_path)
    shadow = stand_in.set_up_shadow(tmp_path, "server")
    shadow.env.output_dir = Path("out")
    shadow.env.log_dirs = Path("out/logs")
    daemon = stand_in.Docker(*stand_in.service_images(shadow))
    daemon.log = "starting simulation\nits last line\n"

    stand_in.launch(shadow, daemon)

    assert all(Path(host).is_absolute() for host in daemon.container["mounts"].values())
    assert daemon.container["code"] is None, "the configuration was found"
    results = shadow.out / "shadow-results"
    assert (results / "shadow.log").read_text() == daemon.log
    assert (results / "shadow.data" / "hosts" / "pico.server").is_dir()
    script = daemon.container["command"][2]
    assert script.startswith("exec "), "the container exits with the simulator's code"
    assert script.endswith(" 2>&1")


def test_the_container_carries_the_label_the_cleanups_select_by(stand_in, tmp_path):
    """The label's value is the container's name, so each is a project of its own."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = stand_in.Docker()

    stand_in.launch(shadow, daemon)

    name = daemon.container["name"]
    assert daemon.container["labels"] == [f"{PANTHER_PROJECT_LABEL}={name}"]


def test_the_state_is_asked_of_the_container_that_was_started(stand_in, tmp_path):
    """The state read is the container's, and says when there is none."""
    shadow = stand_in.set_up_shadow(tmp_path)
    daemon = stand_in.Docker()
    stand_in.launch(shadow, daemon)

    with stand_in.standing_in(daemon):
        assert shadow.env.container_state() == ("running", 0)
        daemon.ends = (3, 0)
        assert shadow.env.container_state() == ("exited", 3)
        shadow.env.teardown_environment()
        assert shadow.env.container_state() == ("missing", 0)


def test_the_rendered_dockerfile_is_kept_beside_the_tests_outputs(stand_in, tmp_path):
    """The Dockerfile a test's image was built from can be read afterwards."""
    shadow = stand_in.set_up_shadow(tmp_path, "server")
    daemon = stand_in.Docker(*stand_in.service_images(shadow))

    stand_in.launch(shadow, daemon)

    build = next(words for words in daemon.commands if words[1] == "build")
    dockerfile = Path(build[build.index("-f") + 1])
    assert dockerfile.parent == shadow.out
    assert dockerfile.read_text() == daemon.dockerfiles[daemon.container["image"]]
    assert json.dumps(build).count("panther.built=true") == 1


def test_a_docker_command_no_test_expects_is_kept_for_the_tests_end(stand_in):
    """PANTHER's handlers may swallow the refusal, so the fixture asks at its end."""
    daemon = stand_in.Docker()

    with pytest.raises(AssertionError):
        daemon.run(["docker", "exec", "shadow_ns", "true"])

    (kept,) = stand_in.unexpected
    assert "'exec'" in kept
    stand_in.unexpected.clear()


def test_the_stand_in_imports_nothing_of_panther_until_a_test_asks_for_it():
    """The folder's other tests see the loggers and the singletons they made."""
    conftest = Path(__file__).parents[1] / "conftest.py"
    script = (
        "import runpy, sys; runpy.run_path(sys.argv[1]); "
        "print([name for name in sys.modules if name.split('.')[0] == 'panther'])"
    )

    read = subprocess.run(
        [sys.executable, "-c", script, str(conftest)],
        capture_output=True,
        text=True,
        check=True,
    )

    assert read.stdout == "[]\n"
