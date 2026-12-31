"""A formal tester's mounts reach the build of a Localhost or Shadow test's image.

Docker Compose mounts Ivy's library, the model and ``ivy_to_cpp.py`` of this computer
in the tester's container. Localhost and Shadow compile the test while they build an
image, where nothing is mounted, so the build is given the folders by name. Docker is
stood in: the test reads the build's command and Dockerfile, and does by itself, on a
folder that stands for the tester's image, what the tester's stage does with them.
"""

import importlib
import logging
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import panther

MODEL = "/opt/panther_ivy/protocol-testing/quic"
LIBRARY = "/opt/panther_ivy/ivy/include/1.7"
TO_CPP = "/opt/panther_ivy/ivy/ivy_to_cpp.py"
MOUNT = "/run/panther_tester_model"
ENVIRONMENTS = ("localhost_single_container", "shadow_ns")
IVY_PLUGIN = (
    Path(panther.__file__).parent
    / "plugins/services/testers/panther_ivy/panther_ivy.py"
)
needs_ivy = pytest.mark.skipif(
    not IVY_PLUGIN.is_file(), reason="the panther_ivy submodule is not checked out"
)


def build_the_test_image(stand_in, tmp_path, environment, services, prepare=None):
    """Set a test up and return its Dockerfile and the contexts its build is given.

    Args:
        stand_in: The fixture that stands in for Docker.
        tmp_path: The folder the test's files are written in.
        environment: The type of the test's network environment.
        services: The name of a set of services, or the services' own YAML.
        prepare: Called with the managers by name before the set-up.

    Returns:
        A namespace of the Dockerfile's text, the folders of the named contexts and
        the managers by name.
    """
    if environment == "shadow_ns":
        daemon = stand_in.Docker()
        loaded = stand_in.set_up_shadow(tmp_path, services, prepare=prepare)
        daemon.images.update(stand_in.service_images(loaded))
        stand_in.launch(loaded, daemon)
    else:
        from panther.plugins.environments.network_environment.localhost_single_container import (  # noqa: E501
            config_schema,
            localhost_single_container,
        )

        daemon = stand_in.LocalhostDocker()
        loaded = stand_in.load_test(tmp_path, environment, services, prepare=prepare)
        daemon.images.update(stand_in.service_images(loaded))
        env = localhost_single_container.LocalhostSingleContainerEnvironment(
            config_schema.LocalhostSingleContainerConfig(),
            str(loaded.out),
            "network_environment",
            environment,
            loaded.events,
        )
        config = loaded.setup["global_config"]
        env.initialize(loaded.test, str(loaded.out), loaded.events, config)
        with stand_in.standing_in(daemon, localhost_single_container):
            assert env.setup_environment(**loaded.setup)
    (command,) = [words for words in daemon.commands if words[1] == "build"]
    given = [
        after.split("=", 1)
        for word, after in zip(command, command[1:])
        if word == "--build-context"
    ]
    assert command[-1] == str(Path(command[command.index("-f") + 1]).parent)
    return SimpleNamespace(
        dockerfile=Path(command[command.index("-f") + 1]).read_text(),
        contexts=dict(given),
        managers=loaded.managers,
    )


def files_below(folder, *names):
    """Return the relative paths of a folder's files with one of the name patterns."""
    return {
        str(path.relative_to(folder))
        for name in names or ("*",)
        for path in Path(folder).rglob(name)
        if path.is_file()
    }


def do_what_the_stage_takes(built, stage, image, programs=None):
    """Do the steps of a stage that read a named build context, in ``image``.

    Args:
        built: What build_the_test_image returned.
        stage: The name of the stage's service.
        image: The folder that stands for the image of the stage.
        programs: A folder whose programs the stage's script finds first.

    Raises:
        subprocess.CalledProcessError: A step fails, which ends the build.
    """
    environment = dict(os.environ)
    if programs:
        environment["PATH"] = f"{programs}{os.pathsep}{environment['PATH']}"
    text = built.dockerfile.split(f" AS {stage}_stage\n", 1)[1].split("\nFROM ")[0]
    taken, compiled = text.split("RUN <<'END_OF_THE_SERVICE_BUILD'\n")
    assert "panther-tester" not in compiled, "the folders are there before the compile"
    for context, path, target in re.findall(
        r"^COPY --from=(\S+) (.+) (.+)$", taken, re.M
    ):
        folder = Path(built.contexts[context])
        assert not (folder / ".dockerignore").exists(), "Docker would leave files out"
        place = image / target.lstrip("/")
        place.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["cp", "-R", str(folder / path), str(place)], check=True)
    for context, end, script in re.findall(
        rf"^RUN --mount=type=bind,from=(\S+),target={MOUNT} <<'(\w+)'\n(.*?)\n\2$",
        taken,
        re.M | re.S,
    ):
        folder = built.contexts[context]
        assert not Path(
            folder, ".dockerignore"
        ).exists(), "Docker would leave files out"
        script = script.replace("'/opt/", f"'{image}/opt/")
        script = script.replace(f"cd {MOUNT}\n", f"cd {shlex.quote(folder)}\n")
        subprocess.run(["sh"], input=script, text=True, check=True, env=environment)


@pytest.mark.parametrize("folder", ["models", """a b='c":/d"""])
@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_the_testers_stage_compiles_from_this_computers_files(
    stand_in, tmp_path, monkeypatch, environment, folder
):
    """The stage has the library, the model's sources and ivy_to_cpp.py of today."""
    model = tmp_path / folder / "quic"
    sources = {"quic_stack/a.ivy", "quic_utils/a b.h", "top.ivy"}
    for name in sources | {"leaf_cert.key", "captured.pcap", "build/a_test"}:
        (model / name).parent.mkdir(parents=True, exist_ok=True)
        (model / name).write_text(f"{name} of this computer\n")
    # The tester's own commands pass over a link to an .ivy file and follow one to a
    # header, so a link has to stay one
    links = {"linked.ivy": "top.ivy", "linked.h": "quic_utils/a b.h"}
    for name, to in links.items():
        (model / name).symlink_to(to)
    monkeypatch.setenv("PANTHER_IVY_LOCAL_BASE_PATH", str(model.parent))
    image = tmp_path / "image"
    for name in ("top.ivy", "gone.ivy", "gone.h", "leaf_cert.key"):
        (image / MODEL[1:]).mkdir(parents=True, exist_ok=True)
        (image / MODEL[1:] / name).write_text(f"{name} of the image\n")

    built = build_the_test_image(stand_in, tmp_path, environment, "ivy-pair")
    do_what_the_stage_takes(built, "ivy_client", image)

    from panther.plugins.services.testers.panther_ivy import panther_ivy

    ivy = Path(panther_ivy.__file__).parent / "ivy"
    library = files_below(ivy / "include" / "1.7", "*.ivy")
    assert library
    assert files_below(image / LIBRARY[1:], "*.ivy") == library
    copied = (image / TO_CPP[1:]).read_bytes()
    assert copied == (ivy / "ivy_to_cpp.py").read_bytes()
    assert files_below(image / MODEL[1:]) == sources | {"leaf_cert.key", *links}
    for name, to in links.items():
        assert os.readlink(image / MODEL[1:] / name) == to
    for name in sources:
        text = (image / MODEL[1:] / name).read_text()
        assert text == f"{name} of this computer\n"
    key = (image / MODEL[1:] / "leaf_cert.key").read_text()
    assert key == "leaf_cert.key of the image\n", "no key of this computer goes in"


@pytest.mark.parametrize("program", ["find", "cp"])
@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_a_step_that_fails_once_ends_the_build(
    stand_in, tmp_path, monkeypatch, environment, program
):
    """No test is compiled from a model of which a part is missing or left over."""
    model = tmp_path / "models" / "quic"
    model.mkdir(parents=True)
    for name in ("one.ivy", "two.ivy", "three.h"):
        (model / name).write_text(name)
    monkeypatch.setenv("PANTHER_IVY_LOCAL_BASE_PATH", str(model.parent))
    built = build_the_test_image(stand_in, tmp_path, environment, "ivy-pair")
    # The first call fails, and each later one does what it is asked
    called = tmp_path / "called"
    failing = tmp_path / "failing" / program
    failing.parent.mkdir()
    failing.write_text(
        f"#!/bin/sh\n[ -e '{called}' ] || {{ : > '{called}'; exit 1; }}\n"
        f'exec {shutil.which(program)} "$@"\n'
    )
    failing.chmod(0o755)

    with pytest.raises(subprocess.CalledProcessError) as raised:
        do_what_the_stage_takes(
            built, "ivy_client", tmp_path / "image", programs=failing.parent
        )

    assert raised.value.cmd == ["sh"], "the model's script ends, not another step"
    assert called.exists()


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_a_step_for_a_services_own_stage_reads_only_the_testers_folders(
    stand_in, tmp_path, environment
):
    """The build is given what the tester's stage reads, and no other stage reads it."""
    built = build_the_test_image(stand_in, tmp_path, environment, "ivy-pair")

    stage = built.dockerfile.split(" AS ivy_client_stage\n", 1)[1].split("\nFROM ")[0]
    read = re.findall(r"from=(panther-tester-\S+?)[, ]", stage)
    assert sorted(read) == sorted(built.contexts)
    assert len(read) == 3
    assert built.dockerfile.count("panther-tester-") == len(read)
    assert all(os.path.isabs(folder) for folder in built.contexts.values())


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_a_test_without_a_tester_gives_its_build_no_folder(
    stand_in, tmp_path, environment
):
    """An implementation's volumes are ignored there, as its configuration says."""

    def add_volume(managers):
        for manager in managers.values():
            manager.volumes.append(f"{tmp_path}:/opt/data:ro")

    built = build_the_test_image(
        stand_in, tmp_path, environment, "picoquic-pair", add_volume
    )

    assert built.contexts == {}
    assert "panther" not in built.dockerfile.replace(str(tmp_path), "")


def tester(*volumes, configured=()):
    """Return a formal tester with these volumes, the configured ones first."""
    return SimpleNamespace(
        service_name="Tester_One",
        is_formal_verification_tester=lambda: True,
        volumes=["shared_logs:/app/sync_logs", *configured, *volumes],
        _config_volumes=lambda: list(configured),
    )


def test_the_configured_volumes_of_a_tester_are_left_out():
    """Localhost and Shadow ignore a service's volumes: only its own mounts count."""
    from panther.plugins.environments.network_environment.tester_build_sources import (
        tester_build_sources,
    )

    own = "/home/me/lib:/opt/lib:ro"
    services = [
        SimpleNamespace(service_name="server", volumes=["/a:/b"]),
        tester(own, "coordination:/app/coordination", configured=["/data:/data", own]),
    ]

    sources = tester_build_sources(services)

    assert list(sources) == ["Tester_One"]
    (source,) = sources["Tester_One"]
    assert (source.folder, source.path) == ("/home/me", "lib")
    assert source.target == "/opt/lib"


@pytest.mark.parametrize(
    "mode, read_only",
    [("", False), (":rw", False), (":z", False), (":ro", True), (":z,ro", True)],
)
def test_only_a_read_only_volume_is_taken_whole(mode, read_only):
    """A folder the tester writes in may hold results and keys."""
    from panther.plugins.environments.network_environment.tester_build_sources import (
        tester_build_sources,
    )

    (source,) = tester_build_sources([tester(f"/a/b:/c{mode}")])["Tester_One"]

    assert source.read_only is read_only
    assert (source.folder, source.path) == (("/a", "b") if read_only else ("/a/b", "."))
    # Docker reads a context's name as an image's, which has no capital
    assert re.fullmatch(r"[a-z0-9-]+", source.context)


@pytest.mark.parametrize(
    "host, folder",
    [
        ("models/quic", "{here}/models/quic"),
        ("./quic", "{here}/quic"),
        ("../quic", "{above}/quic"),
        ("~/models/quic", "{home}/models/quic"),
        (".", "{here}"),
        ("models", None),
    ],
)
def test_a_path_that_is_not_absolute_is_made_absolute(
    tmp_path, monkeypatch, host, folder
):
    """A name without a slash is a Docker volume's, which a build cannot read."""
    from panther.plugins.environments.network_environment.tester_build_sources import (
        tester_build_sources,
    )

    here = tmp_path / "here"
    here.mkdir()
    monkeypatch.chdir(here)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    sources = tester_build_sources([tester(f"{host}:{MODEL}")])["Tester_One"]

    places = {"here": here, "above": tmp_path, "home": tmp_path / "home"}
    expected = [folder.format(**places)] if folder else []
    assert [source.folder for source in sources] == expected


@pytest.mark.parametrize("missing", ["library", "program", "model"])
@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_a_mount_that_is_not_on_this_computer_ends_the_build_before_it_starts(
    stand_in, tmp_path, monkeypatch, environment, missing
):
    """The error names the service and the path, also when only its end is missing."""
    from panther.core.docker_builder.plugin_mixin import (
        environment_manager_docker_mixin as mixin,
    )
    from panther.core.exceptions.fast_fail import DockerComposeException

    target = {"library": LIBRARY, "program": TO_CPP, "model": MODEL}[missing]
    gone = tmp_path / "here" / Path(target).name
    gone.parent.mkdir()

    def move(managers):
        volumes = managers["ivy_client"].volumes
        (place,) = [n for n, v in enumerate(volumes) if target in v.split(":")]
        mode = volumes[place].partition(f":{target}")[2]
        volumes[place] = f"{gone}:{target}{mode}"

    started = MagicMock()
    monkeypatch.setattr(mixin.StagedDockerMixin, "emit_docker_build_started", started)

    with pytest.raises(DockerComposeException) as raised:
        build_the_test_image(stand_in, tmp_path, environment, "ivy-pair", move)

    assert f"service ivy_client mounts at {target} is not on" in str(raised.value)
    assert f": {gone}. " in str(raised.value)
    assert raised.value.context["returncode"] == -1, "no command has run"
    # Localhost has built its base image before: only the test's own counts
    begun = [call.args[0] for call in started.call_args_list]
    assert not [dockerfile for dockerfile in begun if str(tmp_path) in dockerfile]


@pytest.fixture
def close_log_files(tmp_path):
    """Close the files that an experiment's loggers write, at the test's end."""
    yield
    for logger in [logging.root, *logging.root.manager.loggerDict.values()]:
        for handler in list(getattr(logger, "handlers", ())):
            if str(getattr(handler, "baseFilename", "")).startswith(str(tmp_path)):
                logger.removeHandler(handler)
                handler.close()


@needs_ivy
@pytest.mark.parametrize("fast_fail", [True, False])
@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_a_missing_model_ends_the_run_as_a_failed_build_does(
    stand_in, tmp_path, monkeypatch, close_log_files, environment, fast_fail
):
    """Under fast-fail no later test runs, and the log and the report name the path."""
    from panther.config import ConfigurationManager
    from panther.core.exceptions.experiment_exceptions import TestExecutionError
    from panther.core.experiment_manager import ExperimentManager

    kind = f"panther.plugins.environments.network_environment.{environment}"
    module = importlib.import_module(f"{kind}.{environment}")
    monkeypatch.setenv("PANTHER_IVY_LOCAL_BASE_PATH", f"{tmp_path}/gone")
    server = {**SERVER, "plugin": "picoquic"}
    if environment == "shadow_ns":
        server["plugin"] = "picoquic_shadow"
    services = SERVICE.format(name="server", **server)
    services += SERVICE.format(name="ivy_client", **TESTER)
    # A run that went on to its container would end at once
    services = services.replace("timeout: 60", "timeout: 1")
    config = tmp_path / "run.yaml"
    config.write_text(
        f"paths: {{output_dir: '{tmp_path}/outputs'}}\n"
        "docker: {force_build_docker_image: false}\n"
        "progress: {enable_progress_bar: false}\n"
        f"fast_fail: {{enabled: {str(fast_fail).lower()}}}\n"
        "tests:\n"
        + "".join(
            f"  - name: {name}\n"
            f"    network_environment: {{type: {environment}}}\n"
            "    steps: {wait: 1}\n"
            f"    services:\n{services}"
            for name in ("first", "second")
        )
    )
    global_config, experiment = ConfigurationManager().load_full_config(str(config))
    local = environment != "shadow_ns"
    daemon = stand_in.LocalhostDocker() if local else stand_in.Docker()
    daemon.ends = (0, 0)

    with stand_in.standing_in(daemon, module):
        manager = ExperimentManager(global_config, "missing-model")
        manager.initialize_experiments(experiment)
        if fast_fail:
            with pytest.raises(TestExecutionError, match=f"{tmp_path}/gone/quic"):
                manager.run_tests()
        else:
            assert manager.run_tests() is False
        manager.cleanup()

    folder = manager.experiment_dir
    log = (folder / "experiment.log").read_text()
    report = (folder / "EXPERIMENT_REPORT.md").read_text()
    assert f": {tmp_path}/gone/quic. " in log
    assert "Unexpected error type" not in log
    # The report gives the error of each failed test and the reason of a run's end
    # whole, and the path stands late in both
    assert f"mounts at {MODEL} is not on this computer" in report
    errors = re.findall(r"^  - Error: .*", report, re.MULTILINE)
    reasons = re.findall(r"^- \*\*Termination Reason\*\*: .*", report, re.MULTILINE)
    assert (len(errors), len(reasons)) == ((1, 1) if fast_fail else (2, 0))
    assert all(f": {tmp_path}/gone/quic. " in line for line in errors + reasons)
    logs = [path.read_text() for path in folder.glob("*/test.log")]
    ran = re.findall(r"Starting Test: (\w+)", "".join(logs))
    assert sorted(ran) == (["first"] if fast_fail else ["first", "second"])


SERVICE = """      {name}:
        timeout: 60
        implementation: {{name: {plugin}, type: {kind}{test}}}
        protocol: {{name: quic, version: rfc9000, role: {role}}}
        ports: []
"""
TESTER = {
    "plugin": "panther_ivy",
    "kind": "testers",
    "test": ", test: quic_server_test_stream",
    "role": "client, target: server",
}
SERVER = {"plugin": "picoquic", "kind": "iut", "test": "", "role": "server"}


@needs_ivy
@pytest.mark.parametrize(
    "order", [("server", "one", "two"), ("one", "server", "two")], ids="-".join
)
@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_each_of_two_testers_gets_its_own_folders(
    stand_in, tmp_path, environment, order
):
    """The template and the build's command count the same services alike."""
    services = "".join(
        SERVICE.format(name=name, **(SERVER if name == "server" else TESTER))
        for name in order
    )

    def give_each_a_model(managers):
        # The environment gets the managers in this order; the set-up puts servers first
        for name in order:
            managers[name] = managers.pop(name)
        for name in ("one", "two"):
            model = tmp_path / f"model_{name}"
            model.mkdir()
            (model / "top.ivy").write_text(name)
            volumes = managers[name].volumes
            (place,) = [n for n, v in enumerate(volumes) if v.endswith(f":{MODEL}")]
            volumes[place] = f"{model}:{MODEL}"

    built = build_the_test_image(
        stand_in, tmp_path, environment, services, give_each_a_model
    )

    assert len(built.contexts) == 6
    for name in ("one", "two"):
        image = tmp_path / f"image_{name}"
        do_what_the_stage_takes(built, name, image)
        assert (image / MODEL[1:] / "top.ivy").read_text() == name
        assert files_below(image / LIBRARY[1:], "*.ivy")
        assert (image / TO_CPP[1:]).is_file()
