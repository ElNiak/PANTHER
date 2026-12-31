"""Tests for the IvyExecutor Docker/host/compose execution layer."""

import pytest

pytest.importorskip("panther_ivy.api", reason="panther_ivy package not installed")

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Dict, List, Optional
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from panther.cli.commands import ivy_executor
from panther.cli.commands.ivy import ivy
from panther.cli.commands.ivy_executor import (
    CONTAINER_BASE_PATH,
    ExecutionTarget,
    IvyExecutor,
)
from panther.core.docker_builder.tag_generator import generate_image_tag
from panther.plugins.services.testers import panther_ivy
from panther.plugins.services.testers.panther_ivy.api.types import (
    CommandResult,
    CompileResult,
    ExecutionResult,
)
from panther.plugins.services.testers.panther_ivy.config_schema import (
    DEFAULT_ENVIRONMENT_VARIABLES,
)

#: The names that a user gives an image by hand and that ``panther ivy build`` gives.
_NAMED_IMAGE = "panther_ivy:latest"
_BUILT_IMAGE = "panther_ivy:latest-linux-amd64"


@pytest.fixture(autouse=True)
def docker_images():
    """Return the names of the images that the Docker daemon has: none at first.

    A stand-in for PANTHER's builder looks there, so no test asks a real daemon.
    Like the builder, it names another platform when it is not told the Dockerfile.
    """

    def platform(dockerfile_path=None):
        return "linux/amd64" if dockerfile_path else "linux/arm64"

    images = []
    with patch("panther.core.docker_builder.DockerBuilder.get_instance") as get:
        get.return_value.image_exists.side_effect = lambda name: name in images
        get.return_value.generate_image_tag.side_effect = generate_image_tag
        get.return_value.get_effective_build_platform.side_effect = platform
        yield images


class TestExecutionTargetResolution:
    @patch("panther.core.docker_builder.DockerBuilder.get_instance")
    @patch("panther.cli.commands.ivy_executor.shutil.which")
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_resolve_docker_when_image_exists(
        self, mock_run, mock_which, mock_get_instance
    ):
        mock_get_instance.return_value.image_exists.return_value = True
        mock_run.return_value = MagicMock(returncode=0)
        executor = IvyExecutor(target="auto")
        assert executor.resolve_target() == ExecutionTarget.DOCKER

    @patch("panther.core.docker_builder.DockerBuilder.get_instance")
    @patch("panther.cli.commands.ivy_executor.shutil.which")
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_resolve_host_when_no_docker_but_ivyc(
        self, mock_run, mock_which, mock_get_instance
    ):
        mock_get_instance.return_value.image_exists.return_value = False
        mock_run.return_value = MagicMock(returncode=1)  # docker compose ps fails
        mock_which.return_value = "/usr/bin/ivyc"
        executor = IvyExecutor(target="auto")
        assert executor.resolve_target() == ExecutionTarget.HOST

    @patch("panther.core.docker_builder.DockerBuilder.get_instance")
    @patch("panther.cli.commands.ivy_executor.shutil.which")
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_resolve_raises_when_nothing_available(
        self, mock_run, mock_which, mock_get_instance
    ):
        mock_get_instance.return_value.image_exists.return_value = False
        mock_run.return_value = MagicMock(returncode=1)
        mock_which.return_value = None
        executor = IvyExecutor(target="auto")
        with pytest.raises(RuntimeError, match="No execution target"):
            executor.resolve_target()

    def test_explicit_docker_target(self):
        executor = IvyExecutor(target="docker")
        assert executor.resolve_target() == ExecutionTarget.DOCKER

    def test_explicit_host_target(self):
        executor = IvyExecutor(target="host")
        assert executor.resolve_target() == ExecutionTarget.HOST

    @patch("panther.cli.commands.ivy_executor.shutil.which")
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    @patch("panther.core.docker_builder.DockerBuilder.get_instance")
    def test_a_failed_image_check_is_reported_on_stderr(
        self, mock_get_instance, mock_run, mock_which, capsys
    ):
        """The image check names the image and the error, then falls back."""
        mock_get_instance.side_effect = RuntimeError("no daemon")
        mock_run.return_value = MagicMock(returncode=1)
        mock_which.return_value = "/usr/bin/ivyc"
        executor = IvyExecutor(target="auto")
        assert executor.resolve_target() == ExecutionTarget.HOST
        captured = capsys.readouterr()
        assert "panther_ivy:latest" in captured.err
        assert "no daemon" in captured.err
        assert "no daemon" not in captured.out


class TestVolumeMappingComputation:
    def test_compute_volume_mounts_standard_path(self):
        executor = IvyExecutor(target="docker")
        ivy_file = Path(
            "/home/user/panther_ivy/protocol-testing/quic/" "quic_tests/test.ivy"
        )
        mounts = executor._compute_volume_mounts(ivy_file)
        assert any("/opt/panther_ivy/protocol-testing" in v for v in mounts.values())

    def test_compute_host_to_container_path(self):
        executor = IvyExecutor(target="docker")
        host_path = Path(
            "/home/user/panther_ivy/protocol-testing/quic/" "quic_tests/test.ivy"
        )
        container_path = executor._host_to_container_path(host_path)
        assert container_path.startswith("/opt/panther_ivy/protocol-testing")
        assert "quic" in container_path

    def test_a_folder_whose_name_only_starts_like_the_root_is_not_the_root(
        self, tmp_path
    ):
        """``protocol-testing-v2`` is another folder: the grandparent is mounted."""
        executor = IvyExecutor(target="docker")
        ivy_file = _ivy_file(tmp_path, "protocol-testing-v2/quic/quic_tests/t.ivy")
        executor._ivy_file = ivy_file
        model = ivy_file.resolve().parent.parent
        assert executor._compute_volume_mounts(ivy_file) == {
            str(model): CONTAINER_BASE_PATH
        }
        assert (
            executor._host_to_container_path(ivy_file.resolve())
            == f"{CONTAINER_BASE_PATH}/quic_tests/t.ivy"
        )

    def test_a_folder_whose_name_ends_like_the_root_is_the_root(self, tmp_path):
        """A checkout named ``my-protocol-testing`` is mounted whole."""
        executor = IvyExecutor(target="docker")
        ivy_file = _ivy_file(tmp_path, "my-protocol-testing/quic/quic_tests/t.ivy")
        executor._ivy_file = ivy_file
        root = tmp_path.resolve() / "my-protocol-testing"
        assert executor._compute_volume_mounts(ivy_file) == {
            str(root): CONTAINER_BASE_PATH
        }
        assert (
            executor._host_to_container_path(ivy_file.resolve())
            == f"{CONTAINER_BASE_PATH}/quic/quic_tests/t.ivy"
        )

    def test_the_folder_with_the_exact_name_wins_over_one_that_ends_like_it(
        self, tmp_path
    ):
        """The exact name is the root wherever the other folder sits above it."""
        executor = IvyExecutor(target="docker")
        ivy_file = _ivy_file(
            tmp_path, "my-protocol-testing/protocol-testing/quic/quic_tests/t.ivy"
        )
        executor._ivy_file = ivy_file
        root = tmp_path.resolve() / "my-protocol-testing" / "protocol-testing"
        assert executor._compute_volume_mounts(ivy_file) == {
            str(root): CONTAINER_BASE_PATH
        }
        assert (
            executor._host_to_container_path(ivy_file.resolve())
            == f"{CONTAINER_BASE_PATH}/quic/quic_tests/t.ivy"
        )

    def test_the_outer_of_two_folders_with_the_exact_name_is_the_root(self, tmp_path):
        """The first folder named ``protocol-testing`` is mounted, not the last."""
        executor = IvyExecutor(target="docker")
        ivy_file = _ivy_file(
            tmp_path, "protocol-testing/a/protocol-testing/quic/quic_tests/t.ivy"
        )
        executor._ivy_file = ivy_file
        root = tmp_path.resolve() / "protocol-testing"
        assert executor._compute_volume_mounts(ivy_file) == {
            str(root): CONTAINER_BASE_PATH
        }
        assert (
            executor._host_to_container_path(ivy_file.resolve())
            == f"{CONTAINER_BASE_PATH}/a/protocol-testing/quic/quic_tests/t.ivy"
        )

    def test_a_folder_above_the_mount_has_no_container_path(self, tmp_path):
        """A folder the mount does not hold keeps its host path."""
        executor = IvyExecutor(target="docker")
        executor._ivy_file = _ivy_file(
            tmp_path, "my-protocol-testing/quic/quic_tests/protocol-testing/a/t.ivy"
        )
        above = tmp_path.resolve() / "my-protocol-testing" / "quic"
        assert executor._host_to_container_path(above) == str(above)

    @pytest.mark.parametrize(
        ("ivy_file", "root"),
        [
            ("protocol-testing/quic/quic_tests/t.ivy", "protocol-testing"),
            ("/w/protocol-testing/quic/quic_tests/t.ivy", "/w/protocol-testing"),
        ],
        ids=["relative", "absolute"],
    )
    def test_the_root_itself_maps_to_the_container_base_path(self, ivy_file, root):
        """The mount is absolute: Docker takes a bare name for that of a volume."""
        executor = IvyExecutor(target="docker")
        assert executor._compute_volume_mounts(Path(ivy_file)) == {
            str(Path(root).resolve()): CONTAINER_BASE_PATH
        }
        assert executor._host_to_container_path(Path(root)) == CONTAINER_BASE_PATH


class TestCommandExecution:
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_execute_on_host(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="ok\n", stderr="")
        executor = IvyExecutor(target="host")
        cmd = CommandResult(
            commands=["echo hello"],
            environment={"FOO": "bar"},
            working_dir="/tmp",
        )
        result = executor.execute(cmd)
        assert isinstance(result, ExecutionResult)
        assert result.exit_code == 0
        assert result.target == "host"

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_execute_on_docker(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="compiled\n", stderr="")
        executor = IvyExecutor(target="docker")
        executor._ivy_file = Path("protocol-testing/quic/quic_tests/test.ivy")
        cmd = CommandResult(
            commands=["ivyc target=test test.ivy"],
            environment={},
            working_dir="/opt/panther_ivy/protocol-testing/quic/quic_tests",
        )
        result = executor.execute(cmd)
        assert result.exit_code == 0
        assert result.target == "docker"

    @pytest.mark.parametrize("status", [0, 3])
    def test_a_missing_working_folder_is_named_and_the_command_still_runs(
        self, tmp_path, monkeypatch, status, capsys
    ):
        """The command runs in the current folder, and one line on stderr says so.

        The result's own stderr stays the command's: the CLI parses it.
        """
        monkeypatch.chdir(tmp_path)
        missing = tmp_path / "missing"
        cmd = CommandResult(
            commands=[f"pwd -P; exit {status}"],
            environment={},
            working_dir=str(missing),
        )
        result = IvyExecutor(target="host").execute(cmd)
        assert result.exit_code == status
        assert result.stdout.strip() == str(tmp_path.resolve())
        assert result.stderr == ""
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.count("\n") == 1
        assert captured.err.startswith("warning: ")
        assert str(missing) in captured.err

    def test_a_missing_working_folder_is_named_when_the_command_is_interrupted(
        self, tmp_path, capsys
    ):
        """The run raises, and the line on stderr still names the folder."""
        missing = tmp_path / "missing"
        cmd = CommandResult(commands=["true"], environment={}, working_dir=str(missing))
        with patch(
            "panther.cli.commands.ivy_executor.subprocess.run",
            side_effect=KeyboardInterrupt,
        ):
            with pytest.raises(KeyboardInterrupt):
                IvyExecutor(target="host").execute(cmd)
        assert str(missing) in capsys.readouterr().err

    def test_a_missing_working_folder_is_named_once_in_a_run(
        self, tmp_path, monkeypatch, capsys
    ):
        """Three commands and two missing folders: one line for each folder."""
        monkeypatch.chdir(tmp_path)
        executor = IvyExecutor(target="host")
        for name in ("first", "second", "first"):
            executor.execute(
                CommandResult(
                    commands=["true"], environment={}, working_dir=str(tmp_path / name)
                )
            )
        first, second = capsys.readouterr().err.splitlines()
        assert str(tmp_path / "first") in first
        assert str(tmp_path / "second") in second

    def test_a_working_folder_the_command_makes_is_not_named(self, tmp_path, capsys):
        """The setup phase makes the protocol's folder, so nothing is said."""
        protocol = tmp_path / "brandnew"
        cmd = CommandResult(
            commands=[f"mkdir -p '{protocol}/build'"],
            environment={},
            working_dir=str(protocol),
        )
        assert IvyExecutor(target="host").execute(cmd).exit_code == 0
        assert (protocol / "build").is_dir()
        assert capsys.readouterr() == ("", "")

    def test_an_existing_working_folder_is_used_and_nothing_is_said(
        self, tmp_path, capsys
    ):
        """The command runs in the folder it names, with nothing on stderr."""
        cmd = CommandResult(
            commands=["pwd -P"], environment={}, working_dir=str(tmp_path)
        )
        result = IvyExecutor(target="host").execute(cmd)
        assert result.stdout.strip() == str(tmp_path.resolve())
        assert capsys.readouterr() == ("", "")


INCLUDE_DIR = "$PYTHON_IVY_DIR/ivy/include/1.7"
IVYC = "ivyc target=test x.ivy"


def _compile_result():
    return CompileResult(
        setup_commands=CommandResult(
            commands=["mkdir -p build"], environment={}, working_dir="/tmp"
        ),
        compile_commands=CommandResult(
            commands=[IVYC], environment={}, working_dir=INCLUDE_DIR
        ),
    )


def _ivy_file(root: Path, relative: str) -> Path:
    ivy_file = root / relative
    ivy_file.parent.mkdir(parents=True)
    ivy_file.write_text("#lang ivy1.7\n")
    return ivy_file


def _compile_script(mock_run) -> str:
    """Return the script of the compile phase's docker run."""
    calls = [call[0][0] for call in mock_run.call_args_list]
    _, docker_cmd = [words for words in calls if words[:2] == ["docker", "run"]]
    assert docker_cmd[-5:-3] == ["bash", "-c"]
    return docker_cmd[-1]


def _after_the_library(script: str) -> str:
    """Return the commands that follow the one that adds Ivy's library."""
    _, following = script.split("/* .\n} && ")
    return following


def _joined(*commands: str) -> str:
    """Return the shell line in which each command is a group of its own."""
    return " && ".join(f"{{ {command}\n}}" for command in commands)


def _copy_files(selection: str) -> str:
    """Return the copy that fails when find prints a file cp could not copy."""
    return (
        f"failed=$(find {selection} -type f -name '*.ivy' "
        '! -exec cp -f {} "./" \';\' -print) && [ -z "$failed" ]'
    )


def _name_model(model_root: str) -> str:
    """Return the command that tells the compiler where the model lies."""
    return (
        '[ -n "$PANTHER_IVY_BASE_DIR" ] || '
        f"export PANTHER_IVY_BASE_DIR='{model_root}'"
    )


def _copy_model(model_root: str, tests_dir: str) -> str:
    return _copy_files(f"'{model_root}' -path '{tests_dir}' -prune -o")


def _copy_folder(folder: str) -> str:
    return _copy_files(f"'{folder}'")


class TestDockerCompileCopiesTheMountedModel:
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_the_model_and_the_test_folder_are_copied_before_ivyc(
        self, mock_run, tmp_path
    ):
        """Both copy steps run, in order, in the same container as ivyc."""
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        executor = IvyExecutor(target="docker")
        executor._ivy_file = _ivy_file(
            tmp_path, "panther_ivy/protocol-testing/quic/quic_tests/server_tests/x.ivy"
        )
        result = executor.execute_compile(_compile_result())
        assert result.exit_code == 0
        copies_and_ivyc = _after_the_library(_compile_script(mock_run))
        assert copies_and_ivyc == _joined(
            _name_model(f"{CONTAINER_BASE_PATH}/quic"),
            _copy_model(
                f"{CONTAINER_BASE_PATH}/quic",
                f"{CONTAINER_BASE_PATH}/quic/quic_tests",
            ),
            _copy_folder(f"{CONTAINER_BASE_PATH}/quic/quic_tests/server_tests"),
            IVYC,
        )

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_outside_protocol_testing_paths_map_through_the_grandparent_mount(
        self, mock_run, tmp_path
    ):
        """The grandparent folder is the mount, so the model root maps to its top."""
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        executor = IvyExecutor(target="docker")
        executor._ivy_file = _ivy_file(tmp_path, "models/quic/quic_tests/x.ivy")
        executor.execute_compile(_compile_result())
        copies_and_ivyc = _after_the_library(_compile_script(mock_run))
        assert copies_and_ivyc == _joined(
            _name_model(CONTAINER_BASE_PATH),
            _copy_model(CONTAINER_BASE_PATH, f"{CONTAINER_BASE_PATH}/quic_tests"),
            _copy_folder(f"{CONTAINER_BASE_PATH}/quic_tests"),
            IVYC,
        )

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_a_model_root_outside_the_mount_is_not_copied(self, mock_run, tmp_path):
        """Only the test folder is copied when the mount does not hold the model."""
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        executor = IvyExecutor(target="docker")
        executor._ivy_file = _ivy_file(
            tmp_path, "models/quic/quic_tests/server_tests/x.ivy"
        )
        executor.execute_compile(_compile_result())
        copies_and_ivyc = _after_the_library(_compile_script(mock_run))
        assert copies_and_ivyc == _joined(
            _copy_folder(f"{CONTAINER_BASE_PATH}/server_tests"), IVYC
        )

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_an_attack_model_outside_the_mount_is_not_copied(self, mock_run, tmp_path):
        """A protocol of it still compiles with its own model."""
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        executor = IvyExecutor(target="docker")
        executor._ivy_file = _ivy_file(tmp_path, "apt_protocols/quic/quic_tests/x.ivy")
        executor.execute_compile(_compile_result())
        copies_and_ivyc = _after_the_library(_compile_script(mock_run))
        assert copies_and_ivyc == _joined(
            _name_model(CONTAINER_BASE_PATH),
            _copy_model(CONTAINER_BASE_PATH, f"{CONTAINER_BASE_PATH}/quic_tests"),
            _copy_folder(f"{CONTAINER_BASE_PATH}/quic_tests"),
            IVYC,
        )


class TestAHostCompile:
    """On this computer, ivyc runs with what the user has there."""

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_a_host_compile_copies_nothing(self, mock_run, tmp_path):
        """On the host, ivyc reads the model where it is."""
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        executor = IvyExecutor(target="host")
        executor._ivy_file = _ivy_file(
            tmp_path, "panther_ivy/protocol-testing/quic/quic_tests/server_tests/x.ivy"
        )
        executor.execute_compile(_compile_result())
        assert mock_run.call_args_list[1][0][0] == IVYC

    @pytest.mark.parametrize(
        "of_the_user, relative",
        [(None, False), (None, True), ("", False), ("/the/users/own", False)],
    )
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_the_compiler_is_told_the_folder_of_the_model(
        self, mock_run, tmp_path, monkeypatch, of_the_user, relative
    ):
        """It looks for the model's C++ header there; a value of the user stays.

        It runs in another folder than the user, so the path is absolute.
        """
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        monkeypatch.delenv("PANTHER_IVY_BASE_DIR", raising=False)
        if of_the_user is not None:
            monkeypatch.setenv("PANTHER_IVY_BASE_DIR", of_the_user)
        executor = IvyExecutor(target="host")
        executor._ivy_file = _ivy_file(
            tmp_path, "protocol-testing/quic/quic_tests/server_tests/x.ivy"
        )
        if relative:
            monkeypatch.chdir(tmp_path)
            executor._ivy_file = executor._ivy_file.relative_to(tmp_path)
        executor.execute_compile(_compile_result())
        told = [
            call[1]["env"].get("PANTHER_IVY_BASE_DIR")
            for call in mock_run.call_args_list
        ]
        model = str(tmp_path.resolve() / "protocol-testing/quic")
        assert told == [of_the_user, of_the_user or model]

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_a_file_outside_a_tests_folder_names_no_model(
        self, mock_run, tmp_path, monkeypatch
    ):
        """Which folder is its model's cannot be told from its path."""
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        monkeypatch.delenv("PANTHER_IVY_BASE_DIR", raising=False)
        executor = IvyExecutor(target="host")
        executor._ivy_file = _ivy_file(tmp_path, "protocol-testing/quic/x.ivy")
        executor.execute_compile(_compile_result())
        assert "PANTHER_IVY_BASE_DIR" not in mock_run.call_args[1]["env"]


#: The Ivy test file of the runs below, and the name of its test binary.
_TEST_NAME = "quic_server_test_x"

#: An ``ivyc`` that needs its file in its folder, and writes a binary that passes
#: and a .cpp file, but no .h file.
_GOOD_IVYC = f"""[ -f {_TEST_NAME}.ivy ] || {{ echo "no model here"; exit 4; }}
printf '#!/bin/sh\\necho test_completed\\n' > {_TEST_NAME}
chmod +x {_TEST_NAME}
echo code > {_TEST_NAME}.cpp"""

#: An ``ivyc`` that looks for a library module as Ivy does: in its folder first, then
#: in the library of its own ``ivy`` package, which is the one for language 1.7, else
#: the one of the next version, whose text a 1.7 model cannot use.
_IVYC_THAT_READS_THE_LIBRARY = f"""if [ -f order.ivy ]; then order=order.ivy; else
    include="$(python -c 'import ivy; print(ivy.__path__[0])')/include"
    order="$include/1.7/order.ivy"
    [ -d "$include/1.7" ] || order="$include/1.8/order.ivy"
fi
if grep -q 1.8 "$order"; then
    echo "$order(435): error: token 'global': syntax error"; exit 1
fi
{_GOOD_IVYC}
cat "$order" > {_TEST_NAME}.h"""

#: An ``ivyc`` that writes its source files, and whose C++ compiler refuses them.
_IVYC_WITH_A_CPP_ERROR = f"""echo code > {_TEST_NAME}.cpp
echo head > {_TEST_NAME}.h
echo '{_TEST_NAME}.cpp:12:3: error: no member' >&2
exit 1"""


def _ivyc_of_a_binary(*lines: str) -> str:
    """Return an ``ivyc`` whose test binary runs these lines of sh."""
    script = "\n".join(["#!/bin/sh", "ulimit -c 0", *lines])
    return f"cat > {_TEST_NAME} <<'END'\n{script}\nEND\nchmod +x {_TEST_NAME}"


class _Machine:
    """Stand-ins for ``docker``, ``python`` and ``ivyc``, run by real shells.

    The ``docker`` stand-in runs the ``bash`` command it is given on this machine,
    in the folder ``-w`` names or in ``workdir``, with the variables that ``-e``
    sets and its own standard input. As in the tester's image, ``ivyc`` lies in a
    folder that its PATH does not name; that is the plugin's ADDITIONAL_PATH here.
    It refuses a ``-w`` that is not an absolute path. Its ``python`` imports the
    ``ivy`` package in ``image``, its ``mktemp`` makes a folder in ``container_tmp``,
    and its PANTHER_IVY_BASE_DIR is ``base_dir``: "of the service" at first.
    ``library`` is where this computer's copy of Ivy's library lies when a test makes
    one. The command sees what ``-v`` mounts read-only by the path it is mounted at,
    and the models where they are. ``images`` lists the images that Docker has.
    """

    def __init__(self, folder: Path):
        self._bin = folder / "bin"
        self.ivyc_bin = folder / "ivyc-bin"
        self.container_path = f"{self._bin}:/usr/bin:/bin"
        self.workdir = folder / "workdir"
        self.models = folder / "protocol-testing"
        self.build = self.models / "quic" / "build"
        self.host_include = folder / "host/ivy/include/1.7"
        self.image_include = folder / "image/ivy/include/1.7"
        self.service_include = folder / "service/ivy/include/1.7"
        self.container_tmp = folder / "container-tmp"
        self.library = folder / "ivy/include/1.7"
        self.images = folder / "images.txt"
        self.base_dir = "of the service"
        self.seen = folder / "seen-by-ivyc"
        self._folders = folder / "docker-folders.txt"
        self._words = folder / "docker-words.txt"
        self._ivyc_folder = folder / "ivyc-folder.txt"
        self.old_binary_ran = folder / "old-binary-ran"
        self.binary_call = folder / "binary-call.txt"
        for made in (
            self._bin,
            self.ivyc_bin,
            self.workdir,
            self.build,
            self.host_include,
            self.image_include,
            self.service_include,
            self.container_tmp,
        ):
            made.mkdir(parents=True)
        (folder / "image/ivy/__init__.py").write_text("")
        self.images.write_text("")
        self.ivy_file = _ivy_file(
            self.models, f"quic/quic_tests/server_tests/{_TEST_NAME}.ivy"
        )
        self.add(
            "python", f"PYTHONPATH='{folder}/image' exec '{sys.executable}' \"$@\""
        )
        self.add("mktemp", f"exec /usr/bin/mktemp -d '{self.container_tmp}/tmp.XXXXXX'")
        self.set_container_ivy_dir(None)
        self.add_ivyc(_GOOD_IVYC)

    def add(self, name: str, script: str, folder: Optional[Path] = None) -> None:
        """Put a command on ``PATH``, or in ``folder``, in place of an earlier one."""
        command = (folder or self._bin) / name
        command.write_text(f"#!/bin/sh\n{script}\n")
        command.chmod(0o755)

    def add_ivyc(self, script: str) -> None:
        """Put an ``ivyc`` in its folder that notes the folder it runs in."""
        self.add("ivyc", f"pwd -P > '{self._ivyc_folder}'\n{script}", self.ivyc_bin)

    def keep_what_ivyc_sees(self) -> None:
        """Put a good ``ivyc`` on ``PATH`` that copies its folder to ``seen``."""
        self.add_ivyc(f"cp -R . '{self.seen}'\n{_GOOD_IVYC}")

    def add_model(self, files: Dict[str, str]) -> None:
        """Write files of the model on this computer, by their paths below it."""
        for name, content in files.items():
            file = self.models / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content)

    def add_library(self, folder: Path, version: str, name: str = "order") -> None:
        """Write a module of Ivy's library that says for which version it is."""
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.ivy").write_text(f"{name} for {version}\n")

    def leave_out_the_containers_library(self) -> None:
        """Give the container's Ivy the library for 1.8 alone, as the image has it."""
        self.image_include.rmdir()
        self.add_library(self.image_include.with_name("1.8"), "1.8")

    def set_container_ivy_dir(self, value, additional_path: str = "") -> None:
        """Set ``PYTHON_IVY_DIR`` inside the container, or leave it out.

        ``additional_path`` is the ADDITIONAL_PATH of the container.
        """
        setting = (
            "unset PYTHON_IVY_DIR"
            if value is None
            else f"export PYTHON_IVY_DIR='{value}'"
        )
        self.add(
            "docker",
            f"""if [ "$1 $2" = "image inspect" ]; then
    for name; do :; done
    grep -qxF "$name" '{self.images}' || exit 1
    echo sha256:0
    exit
fi
folder=none
before=
from= to=
while [ "$1" != bash ]; do
    if [ "$1" = -w ]; then folder=$2; fi
    if [ "$1" = -e ]; then export "$2"; fi
    case "$1 $2" in "-v "*:ro) from=${{2%%:*}} to=${{2#*:}} to=${{to%:ro}} ;; esac
    before="$before $1"
    shift
done
command=$5
if [ "$to" ]; then command=$(printf '%s' "$5" | sed "s|$to|$from|g"); fi
echo "$before" >> '{self._words}'
echo "$folder" >> '{self._folders}'
case "$folder" in
    none) cd '{self.workdir}' ;;
    /*) cd "$folder" || exit 126 ;;
    *) echo "the working directory '$folder' is invalid" >&2; exit 125 ;;
esac
{setting}
export PANTHER_IVY_BASE_DIR='{self.base_dir}'
export ADDITIONAL_PATH='{additional_path}'
export PATH='{self.container_path}'
exec "$1" "$2" "$3" "$4" "$command\"""",
        )

    def put_model_beside_ivyc(self) -> None:
        """Copy the Ivy file to each folder that ``ivyc`` may run in.

        On a host without Ivy that is the current folder.
        """
        for folder in (
            self.host_include,
            self.image_include,
            self.service_include,
            self.workdir,
        ):
            (folder / self.ivy_file.name).write_text("#lang ivy1.7\n")

    def add_old_binary(self) -> None:
        """Leave a test binary of an earlier compile in ``build/``; it passes."""
        binary = self.build / _TEST_NAME
        binary.write_text(
            f"#!/bin/sh\necho ran > '{self.old_binary_ran}'\necho test_completed\n"
        )
        binary.chmod(0o755)

    def add_old_binary_where_ivyc_writes(self) -> None:
        """Leave the one of ``add_old_binary`` in each folder ivyc may run in."""
        self.add_old_binary()
        for folder in (self.host_include, self.image_include, self.workdir):
            shutil.copy(self.build / _TEST_NAME, folder)

    def lock_build(self) -> None:
        """Let nothing be written to ``build/`` or over the binary in it."""
        for path in (*self.build.iterdir(), self.build):
            path.chmod(0o555)

    def docker_folders(self) -> List[str]:
        """Return what each docker call got as ``-w``, or "none"."""
        return self._folders.read_text().splitlines()

    def docker_words(self) -> List[List[str]]:
        """Return the words of each docker call that come before its ``bash``."""
        return [line.split() for line in self._words.read_text().splitlines()]

    def ivyc_folder(self) -> Optional[Path]:
        """Return the folder ``ivyc`` last ran in, or None when it never ran."""
        if not self._ivyc_folder.exists():
            return None
        return Path(self._ivyc_folder.read_text().strip())

    def built(self) -> List[str]:
        """Return the names of the files in ``build/``."""
        return sorted(path.name for path in self.build.iterdir())

    def invoke(self, command: str, target: str, output: str, *more: str):
        """Run ``panther ivy <command>``, which ends with 0, and return its result."""
        arguments = [command, str(self.ivy_file), "--target", target]
        arguments += ["--output", output]
        if command != "compile":
            # Without a seed, a QUIC test names the one it draws on stderr.
            arguments += ["--seed", "7"]
        if target == "compose":
            arguments += ["--compose-service", "ivy_server"]
        result = CliRunner().invoke(ivy, [*arguments, *more])
        assert result.exit_code == 0, result.output
        return result

    def run(self, command: str, target: str, *more: str) -> dict:
        """Run ``panther ivy <command>`` and return the JSON it prints."""
        return json.loads(self.invoke(command, target, "json", *more).stdout)


@pytest.fixture(params=[True, False], ids=["ivy-on-host", "no-ivy-on-host"])
def machine(request, tmp_path, monkeypatch):
    """Return the stand-ins, on a host where ``ivy`` can be imported or not."""
    made = _Machine(tmp_path.resolve())
    monkeypatch.setenv("PATH", f"{made.container_path}:{made.ivyc_bin}")
    monkeypatch.setitem(
        DEFAULT_ENVIRONMENT_VARIABLES, "ADDITIONAL_PATH", str(made.ivyc_bin)
    )
    for name in (
        "PYTHON_IVY_DIR",
        "INITIAL_VERSION",
        "TEST_ALPN",
        "PANTHER_IVY_BASE_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(made.workdir)
    # The container sees the models where they are on this machine.
    monkeypatch.setattr(ivy_executor, "CONTAINER_BASE_PATH", str(made.models))
    # The host target looks for the models beside the submodule's __init__.py.
    monkeypatch.setattr(panther_ivy, "__file__", str(made.models / "../__init__.py"))
    package = utils = None
    if request.param:
        package, utils = ModuleType("ivy"), ModuleType("ivy.ivy_utils")
        utils.__file__ = str(made.host_include.parents[1] / "ivy_utils.py")
        package.ivy_utils = utils
    monkeypatch.setitem(sys.modules, "ivy", package)
    monkeypatch.setitem(sys.modules, "ivy.ivy_utils", utils)
    yield made
    # A test may have locked it, and pytest removes the folder later
    if made.build.is_dir():
        made.build.chmod(0o755)


_TARGETS = ["host", "docker", "compose"]
_CONTAINER_TARGETS = ["docker", "compose"]

#: What ``test`` says when it stops before the test, with the exit status.
_SETUP_FAILED = (
    "The command that prepares the build folder ended with exit status {}, "
    "so the test was not run"
)
_COMPILE_FAILED = (
    "The command that compiles the test ended with exit status {}, "
    "so the test was not run"
)


def _texts(folder: Path) -> Dict[str, str]:
    """Return the path below a folder and the text of each file in it."""
    return {
        str(file.relative_to(folder)): file.read_text()
        for file in folder.rglob("*")
        if file.is_file()
    }


def _check_the_source_is_left(machine: _Machine, target: str, command: str) -> None:
    """Check ``build/`` and the report after a C++ error in ``command``."""
    machine.put_model_beside_ivyc()
    for include in (machine.host_include, machine.image_include):
        (include / _TEST_NAME).write_text("an older binary")
    machine.add_ivyc(_IVYC_WITH_A_CPP_ERROR)
    report = machine.run(command, target)
    assert machine.built() == [f"{_TEST_NAME}.cpp", f"{_TEST_NAME}.h"]
    if command == "compile":
        assert report["status"] == "error"
    else:
        assert report["details"] == _COMPILE_FAILED.format(1)


@pytest.mark.parametrize("machine", [False], indirect=True, ids=["no-ivy-on-host"])
class TestJoinedCommands:
    """The commands of one phase run in one shell, up to the first that fails."""

    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize(
        ("commands", "status", "printed"),
        [
            (["sh -c 'echo odd; exit 3'", "false || true", "false || true"], 3, "odd"),
            (["false", "echo ivyc", "false || true"], 1, ""),
            (["echo built", "false || true", "echo end"], 0, "built end"),
            (["true; false", "echo no"], 1, ""),
            (["echo one # a note", "echo two"], 0, "one two"),
            (["true &", "echo two"], 0, "two"),
            (["cd /", "pwd"], 0, "/"),
            ([], 0, ""),
            (["echo odd; exit 3 # a note"], 3, "odd"),
            (["echo odd & wait; exit 3"], 3, "odd"),
            (["true &"], 0, ""),
        ],
        ids=[
            "the-first-fails",
            "one-before-ivyc-fails",
            "a-copy-fails",
            "a-list-that-fails",
            "a-comment-at-the-end",
            "an-ampersand-at-the-end",
            "a-cd-lasts",
            "no-command",
            "one-command-with-a-comment",
            "one-command-with-an-ampersand",
            "one-command-in-the-background",
        ],
    )
    def test_the_line_ends_with_the_status_of_the_command_that_failed(
        self, machine, target, commands, status, printed
    ):
        """``|| true`` hides the failure of its own command only."""
        executor = IvyExecutor(target=target)
        executor._compose_service = "ivy_server"
        result = executor.execute(
            CommandResult(
                commands=commands, environment={}, working_dir=str(machine.workdir)
            )
        )
        assert (result.exit_code, result.stdout.split()) == (status, printed.split())

    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize("phase", ["setup", "compile"])
    @pytest.mark.parametrize(
        "end", ["", " # a note", " & wait $!"], ids=["plain", "comment", "ampersand"]
    )
    def test_a_phase_of_one_command_that_fails_is_named(
        self, machine, target, phase, end
    ):
        """Its exit status is the command's, whatever the command ends in."""
        commands = {"setup": ["true"], "compile": ["true"], phase: [f"(exit 3){end}"]}
        executor = IvyExecutor(target=target)
        executor._compose_service = "ivy_server"
        result = executor.execute_compile(
            CompileResult(
                *(
                    CommandResult(
                        commands=commands[name],
                        environment={},
                        working_dir=str(machine.workdir),
                    )
                    for name in ("setup", "compile")
                )
            )
        )
        assert (result.exit_code, executor.failed_phase) == (3, phase)

    def test_an_ivyc_command_that_ends_in_a_comment_keeps_its_source(self, machine):
        """The copies after a failed ivyc are not read as part of the comment."""
        result = IvyExecutor(target="host").execute_compile(
            CompileResult(
                CommandResult(commands=["true"], environment={}, working_dir="/"),
                CommandResult(
                    commands=["(exit 3) # a note", "echo binary", "echo source"],
                    environment={},
                    working_dir=str(machine.workdir),
                ),
            )
        )
        assert (result.exit_code, result.stdout) == (3, "source\n")


class TestCompileReportsTheCompilersFailure:
    """``panther ivy compile`` and ``test`` with an ``ivyc`` that fails or works."""

    @pytest.mark.parametrize("target", _TARGETS)
    def test_a_failure_with_an_unknown_text_is_an_error(self, machine, target):
        """The parser knows no error in the output; the exit status is enough."""
        machine.put_model_beside_ivyc()
        machine.add_ivyc("echo something odd; exit 3")
        report = machine.run("compile", target)
        assert machine.ivyc_folder() is not None
        assert (report["status"], report["diagnostics"]) == ("error", [])
        assert report["last_output"] == "something odd"

    def test_a_good_compile_on_the_host_is_a_success(self, machine):
        """It writes no .h file, which stays unreported."""
        machine.put_model_beside_ivyc()
        report = machine.run("compile", "host")
        assert (report["status"], report["diagnostics"]) == ("success", [])
        assert "last_output" not in report

    @pytest.mark.parametrize("command", ["compile", "test"])
    @pytest.mark.parametrize("target", _TARGETS)
    def test_the_diagnostics_of_an_ordinary_ivy_error_are_shown(
        self, machine, target, command
    ):
        """An error line of ivyc is a diagnostic in both reports."""
        machine.put_model_beside_ivyc()
        machine.add_ivyc("echo 'error: x.ivy: line 10: oops' >&2; exit 1")
        report = machine.run(command, target)
        assert report["status"] == ("error" if command == "compile" else "failure")
        key = "diagnostics" if command == "compile" else "compile_diagnostics"
        (diagnostic,) = report[key]
        assert (diagnostic["line"], diagnostic["message"]) == (10, "oops")
        assert "last_output" not in report

    @pytest.mark.parametrize("command", ["compile", "test"])
    @pytest.mark.parametrize("target", _TARGETS)
    def test_the_end_of_an_unknown_failure_is_shown(self, machine, target, command):
        """Ten lines of each stream at most, and 1000 characters of them.

        The warning is known to the parser, and does not say why ivyc failed.
        """
        machine.put_model_beside_ivyc()
        lines = [f"line {number}" for number in range(30)]
        written = machine.workdir / "written.txt"
        written.write_text("\n".join(lines) + "\n\n")
        long = "warning: x.ivy: line 5: unused " + "y" * 3000 + "end"
        machine.add_ivyc(f"cat '{written}'; echo '{long}' >&2; exit 3")
        report = machine.run(command, target)
        assert report["last_output"] == "\n".join([*lines[-10:], long[-1000:]])
        key = "diagnostics" if command == "compile" else "compile_diagnostics"
        assert [found["severity"] for found in report[key]] == ["warning"]

    def test_the_end_of_a_failed_setup_is_shown(self, machine):
        """The text is that of the command that starts the container."""
        machine.add("docker", "echo 'no such image' >&2; exit 125")
        for command in ("compile", "test"):
            assert machine.run(command, "docker")["last_output"] == "no such image"

    @pytest.mark.parametrize("command", ["compile", "test"])
    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize("shell_quotes_it", [False, True])
    @pytest.mark.parametrize(
        "value",
        ['s3cret\ntwo " s3cret', 'a "\ns3cret', 'a \\"\ns3cret'],
        ids=["quote-in-the-last-line", "quote-in-the-first", "backslash-and-quote"],
    )
    def test_no_value_of_a_variable_is_shown(
        self, machine, target, command, shell_quotes_it, value
    ):
        """The compiler puts each PANTHER_* variable into its C++ command line.

        A value may span lines and hold quotes. A shell that cannot read the
        command writes it to standard error.
        """
        machine.put_model_beside_ivyc()
        start, end = ("sh: -c: line 0: `", "'") if shell_quotes_it else ("", "")
        printed = machine.workdir / "printed.txt"
        in_the_command = value.replace('"', '\\"')
        printed.write_text(
            f'before\n{start}g++ -I x -o y y.cpp -lz3 -DPANTHER_A="{in_the_command}"'
            f' -DPANTHER_B="s3cret" -pthread{end}\nafter\n'
        )
        stream = 2 if shell_quotes_it else 1
        machine.add_ivyc(f"cat '{printed}' >&{stream}; echo 'ld: no z3' >&2; exit 1")
        report = machine.run(command, target)
        assert report["last_output"] == "before\nafter\nld: no z3"

    def test_a_failure_that_prints_nothing_shows_that(self, machine):
        """The key is there, so its reader need not look for another cause."""
        machine.add_ivyc("exit 3")
        assert machine.run("compile", "docker")["last_output"] == ""

    def test_a_test_that_ran_shows_no_last_output(self, machine):
        """Its output is the test's, and the details say what it found."""
        machine.add_old_binary()
        assert "last_output" not in machine.run("run-test", "host")
        assert "last_output" not in machine.run("test", "docker")

    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize(
        "said", ["something odd", "test_completed", "Segmentation fault"]
    )
    def test_a_failed_compile_ends_the_test_and_is_named(self, machine, target, said):
        """The older binary does not run, and ivyc's output gives no verdict."""
        machine.put_model_beside_ivyc()
        machine.add_old_binary()
        machine.add_ivyc(f"echo '{said}'; exit 3")
        report = machine.run("test", target)
        assert not machine.old_binary_ran.exists()
        assert (report["status"], report["verdict"]) == ("failure", "INCONCLUSIVE")
        assert report["details"] == _COMPILE_FAILED.format(3)

    def test_a_setup_that_fails_ends_the_test_and_is_named(self, machine):
        """No ``build/`` folder can be made: neither ivyc nor the test runs."""
        machine.build.rmdir()
        machine.build.write_text("a file")
        report = machine.run("test", "docker")
        assert machine.ivyc_folder() is None
        assert (report["status"], report["verdict"]) == ("failure", "INCONCLUSIVE")
        assert report["details"] == _SETUP_FAILED.format(1)

    def test_a_container_that_cannot_start_is_no_failed_compile(self, machine):
        """The setup is the first to need it, so the report names the setup."""
        machine.add("docker", "echo 'no such image' >&2; exit 125")
        report = machine.run("test", "docker")
        assert report["details"] == _SETUP_FAILED.format(125)

    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize("said", ["something odd", ""])
    def test_raw_output_names_a_failed_compile_on_stderr(self, machine, target, said):
        """Standard output holds the compiler's text alone, or a blank line."""
        machine.put_model_beside_ivyc()
        machine.add_old_binary()
        machine.add_ivyc(f"printf '%s' '{said}'; exit 3")
        result = machine.invoke("test", target, "raw")
        assert not machine.old_binary_ran.exists()
        assert result.stdout == f"{said}\n"
        assert result.stderr.splitlines()[-1] == _COMPILE_FAILED.format(3)

    def test_raw_output_names_a_failed_setup_on_stderr(self, machine):
        """The command's own error text stays on standard output."""
        machine.add("docker", "echo 'no such image' >&2; exit 125")
        result = machine.invoke("test", "docker", "raw")
        assert result.stdout.split("\n") == ["", "no such image", "", ""]
        assert result.stderr == _SETUP_FAILED.format(125) + "\n"

    def test_raw_output_of_a_test_that_ran_says_nothing_more(self, machine):
        """Standard error is empty after a good compile."""
        result = machine.invoke("test", "docker", "raw")
        assert (result.stdout, result.stderr) == ("test_completed\n\n", "")

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    @pytest.mark.parametrize("command", ["compile", "test"])
    def test_a_failed_compile_leaves_its_source_in_build(
        self, machine, target, command
    ):
        """The C++ errors point into it; an older binary beside it is not taken."""
        _check_the_source_is_left(machine, target, command)

    @pytest.mark.parametrize("machine", [True], indirect=True, ids=["ivy-on-host"])
    @pytest.mark.parametrize("command", ["compile", "test"])
    def test_a_failed_compile_on_the_host_leaves_its_source_in_build(
        self, machine, command
    ):
        """It does so where the include folder is found."""
        _check_the_source_is_left(machine, "host", command)

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    def test_an_ivyc_that_never_ran_copies_nothing(self, machine, target):
        """Source of an earlier compile stays where it is without a folder."""
        machine.add("mktemp", "echo 'no space' >&2; exit 1")
        machine.image_include.rename(machine.image_include.with_name("1.8"))
        for suffix in (".cpp", ".h"):
            (machine.workdir / f"{_TEST_NAME}{suffix}").write_text("older")
        assert machine.run("compile", target)["status"] == "error"
        assert machine.built() == []

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_the_failed_phase_is_that_of_the_last_compile(self, mock_run):
        """Setup fails, then ivyc does, then both work."""
        executor = IvyExecutor(target="host")
        named = []
        for statuses in ([1], [0, 3], [0, 0]):
            mock_run.side_effect = [
                MagicMock(returncode=status, stdout="", stderr="")
                for status in statuses
            ]
            executor.execute_compile(_compile_result())
            named.append(executor.failed_phase)
        assert named == ["setup", "compile", None]

    @pytest.mark.parametrize("command", ["compile", "test"])
    def test_the_help_says_how_a_failed_compile_ends(self, command):
        """The exit status does not tell it, so the help says where to look."""
        shown = " ".join(CliRunner().invoke(ivy, [command, "--help"]).output.split())
        assert "the exit status is 0" in shown
        assert ('"status"' if command == "compile" else '"details"') in shown
        assert ("the test is not run" in shown) == (command == "test")
        assert '"last_output" in the JSON output holds the last 10 lines' in shown
        assert "at most 1000 characters of each" in shown
        assert "In a Compose service, this computer's model is compiled in a" in shown
        assert "temporary folder, which is then removed, and the service keeps" in shown
        if command == "compile":
            assert "the text of the command that failed, if it printed any" in shown
        else:
            assert "When the setup or the compile fails" in shown

    @pytest.mark.parametrize("target", _TARGETS)
    def test_run_test_still_runs_the_binary_it_finds(self, machine, target):
        """``run-test`` compiles nothing, so an older binary is what it runs."""
        machine.add_old_binary()
        machine.add_ivyc("exit 3")
        report = machine.run("run-test", target)
        assert machine.old_binary_ran.exists()
        assert (report["status"], report["verdict"]) == (
            "success",
            "NO_VIOLATION_FOUND",
        )
        assert machine.ivyc_folder() is None

    @pytest.mark.parametrize("machine", [True], indirect=True, ids=["ivy-on-host"])
    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize("command", ["run-test", "test"])
    @pytest.mark.parametrize(
        "end, named",
        [
            ("kill -SEGV $$", "139 (signal 11)"),
            ("exit 128", "128"),
            ("exit 255", "255"),
        ],
        ids=["signal", "lowest-status", "fatal-error"],
    )
    def test_a_test_binary_that_dies_after_its_test_is_a_crash(
        self, machine, target, command, end, named
    ):
        """On every computer, whether or not its shell has a line for the signal."""
        machine.put_model_beside_ivyc()
        machine.add_ivyc(_ivyc_of_a_binary("echo test_completed", end))
        assert machine.run("compile", target)["status"] == "success"
        crash = f"The test program ended with exit status {named}"
        report = machine.run(command, target)
        assert (report["status"], report["verdict"], report["details"]) == (
            "failure",
            "CRASH",
            crash,
        )
        raw = machine.invoke(command, target, "raw")
        assert raw.stderr == f"{crash}\n"
        completed = "test_completed\n\n"
        assert raw.stdout.startswith(completed)
        more = raw.stdout[len(completed) :]
        if "signal" in named:
            # A shell that stays the binary's parent adds its own line about it
            more = re.sub(r"\A.*Segmentation fault.*\n\n\Z", "", more)
        assert more == ""

    @pytest.mark.parametrize("machine", [True], indirect=True, ids=["ivy-on-host"])
    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize("command", ["run-test", "test"])
    def test_a_crash_keeps_the_reason_that_the_test_binary_gave(
        self, machine, target, command
    ):
        """Why the test was inconclusive stands behind the exit status."""
        reason = "test_inconclusive(link_lost(reason=0x08))"
        verdicts = []
        machine.put_model_beside_ivyc()
        for end in ("exit 0", "exit 134"):
            machine.add_ivyc(_ivyc_of_a_binary(f"echo '{reason}'", end))
            machine.run("compile", target)
            report = machine.run(command, target)
            verdicts.append((report["verdict"], report["details"]))
        [(plain, said), crash] = verdicts
        assert plain == "INCONCLUSIVE"
        assert "link_lost(reason=0x08)" in said
        assert crash == (
            "CRASH",
            f"The test program ended with exit status 134 (signal 6); {said}",
        )

    @pytest.mark.parametrize("machine", [True], indirect=True, ids=["ivy-on-host"])
    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize("command", ["run-test", "test"])
    def test_a_violation_counts_though_the_test_binary_dies_after_it(
        self, machine, target, command
    ):
        """The binary saw it before it died."""
        machine.put_model_beside_ivyc()
        machine.add_ivyc(
            _ivyc_of_a_binary("echo 'assertion_failed(x.ivy: line 3)'", "kill -SEGV $$")
        )
        machine.run("compile", target)
        assert machine.run(command, target)["verdict"] == "NON_COMPLIANT"

    @pytest.mark.parametrize("machine", [True], indirect=True, ids=["ivy-on-host"])
    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize("command", ["run-test", "test"])
    def test_an_ordinary_end_after_the_test_is_no_crash(self, machine, target, command):
        """The highest status that is not a signal's leaves the verdict as it is."""
        machine.put_model_beside_ivyc()
        machine.add_ivyc(_ivyc_of_a_binary("echo test_completed", "exit 127"))
        machine.run("compile", target)
        assert machine.run(command, target)["verdict"] == "NO_VIOLATION_FOUND"
        raw = machine.invoke(command, target, "raw")
        assert (raw.stdout, raw.stderr) == ("test_completed\n\n", "")

    @pytest.mark.parametrize("command", ["run-test", "test"])
    def test_the_help_says_which_exit_status_is_a_crash(self, command):
        """It names both sides of the limit."""
        shown = " ".join(CliRunner().invoke(ivy, [command, "--help"]).output.split())
        assert "exits with status 128 or above, gets the verdict CRASH" in shown
        assert "from 1 to 127 after test_completed does not change the verdict" in shown


class TestContainerCompileFolder:
    """In Docker, ivyc runs in the include folder of the image's Ivy, if it has one."""

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    @pytest.mark.parametrize("command", ["compile", "test"])
    def test_a_good_compile_leaves_its_files_in_build(self, machine, target, command):
        """It is a success with no .h file, and the test then runs and passes."""
        report = machine.run(command, target)
        assert report["status"] == "success"
        if target == "docker":
            assert machine.ivyc_folder() == machine.image_include
        else:
            assert machine.ivyc_folder().parent == machine.container_tmp
        assert machine.built() == [_TEST_NAME, f"{_TEST_NAME}.cpp"]
        if command == "test":
            assert report["verdict"] == "NO_VIOLATION_FOUND"

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    def test_only_the_compile_leaves_out_the_working_folder(self, machine, target):
        """Setup and run name a folder of the mount; the compile finds its own."""
        machine.put_model_beside_ivyc()
        machine.run("test", target)
        assert machine.docker_folders() == [
            str(machine.models / "quic"),
            "none",
            str(machine.build),
        ]

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    @pytest.mark.parametrize("command", ["run-test", "test"])
    def test_a_protocol_in_capitals_names_the_models_folder(
        self, machine, target, command
    ):
        """In the container ``quic`` and ``QUIC`` are two folders."""
        machine.run("compile", target, "--protocol", "Quic")
        report = machine.run(command, target, "--protocol", "QUIC")
        assert report["verdict"] == "NO_VIOLATION_FOUND"
        folders = [str(machine.models / "quic"), "none", str(machine.build)]
        assert set(machine.docker_folders()) == set(folders)

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    def test_the_model_of_this_computer_is_compiled(self, machine, target):
        """Both targets put the same files beside ivyc.

        They are the model without its tests, then the folder of the test: a name
        that both hold is the test folder's. In Docker they lie over the image's
        own files; in a Compose service nothing else is there.
        """
        image = {"frame.ivy": "from the image", "order.ivy": "of Ivy itself"}
        for name, content in image.items():
            (machine.image_include / name).write_text(content)
        machine.add_model(
            {
                "quic/quic_stack/frame.ivy": "from here",
                "quic/quic_stack/deep/deeper.ivy": "deep",
                "quic/quic_stack/twice.ivy": "of the model",
                "quic/quic_stack/notes.md": "no model",
                "quic/quic_tests/client_tests/other.ivy": "another test's",
                "quic/quic_tests/server_tests/twice.ivy": "of the test",
                "quic/quic_tests/server_tests/helpers/helper.ivy": "helper",
                "bgp/bgp_stack/bgp.ivy": "another protocol's",
            }
        )
        machine.keep_what_ivyc_sees()
        assert machine.run("compile", target)["status"] == "success"
        kept = {"order.ivy": "of Ivy itself"} if target == "docker" else {}
        assert _texts(machine.seen) == {
            **kept,
            "frame.ivy": "from here",
            "deeper.ivy": "deep",
            "twice.ivy": "of the test",
            "helper.ivy": "helper",
            machine.ivy_file.name: "#lang ivy1.7\n",
        }

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    def test_a_protocol_of_the_attack_model_gets_the_rest_of_it(self, machine, target):
        """Its files include modules that lie beside ``apt_protocols``.

        Docker mounts the C++ header, and copies none.
        """
        quic = "apt/apt_protocols/quic"
        header = "quic_utils/quic_ser_deser.h"
        machine.ivy_file = _ivy_file(
            machine.models, f"{quic}/quic_tests/server_tests/{_TEST_NAME}.ivy"
        )
        machine.add_model(
            {
                "apt/apt_stack/apt_packet.ivy": "of all",
                "apt/apt_stack/twice.ivy": "of all",
                "apt/apt_tests/attack.ivy": "a test",
                "apt/apt_stack/build/made.ivy": "made by a compile",
                "apt/apt_protocols/minip/minip_stack/ping.ivy": "of minip",
                "apt/apt_protocols/minip/minip_tests/ping_test.ivy": "a test",
                f"{quic}/quic_stack/twice.ivy": "of quic",
                f"{quic}/{header}": "of quic",
                "quic/quic_stack/plain.ivy": "not of the attack model",
            }
        )
        machine.keep_what_ivyc_sees()
        assert machine.run("compile", target)["status"] == "success"
        assert _texts(machine.seen) == {
            "apt_packet.ivy": "of all",
            "ping.ivy": "of minip",
            "twice.ivy": "of quic",
            **({} if target == "docker" else {header: "of quic"}),
            machine.ivy_file.name: "#lang ivy1.7\n",
        }

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    @pytest.mark.parametrize("command", ["compile", "test"])
    def test_a_model_file_that_cannot_be_copied_ends_the_compile(
        self, machine, target, command
    ):
        """The compiler would take an older file, or miss one: it does not run."""
        machine.add_old_binary()
        machine.add("tar", "echo 'tar: frame.ivy: Cannot open' >&2; exit 2")
        blocked = machine.image_include / "frame.ivy"
        blocked.mkdir()
        (blocked / "file").write_text("so that no program takes the folder away")
        for name in ("frame.ivy", "later.ivy"):
            file = machine.models / "quic/quic_stack" / name
            file.parent.mkdir(exist_ok=True)
            file.write_text("from here")
        report = machine.run(command, target)
        assert report["status"] == ("error" if command == "compile" else "failure")
        assert "frame.ivy" in report["last_output"]
        assert machine.ivyc_folder() is None
        assert not machine.old_binary_ran.exists()

    def test_the_folder_below_python_ivy_dir_comes_first(self, machine):
        """A container that PANTHER starts sets it."""
        machine.put_model_beside_ivyc()
        machine.set_container_ivy_dir(machine.service_include.parents[2])
        assert machine.run("compile", "docker")["status"] == "success"
        assert machine.ivyc_folder() == machine.service_include

    def test_a_python_ivy_dir_without_the_folder_is_passed_over(self, machine):
        """The folder of the ``ivy`` package is used, as when the name is unset."""
        machine.put_model_beside_ivyc()
        machine.set_container_ivy_dir(machine.workdir)
        assert machine.run("compile", "docker")["status"] == "success"
        assert machine.ivyc_folder() == machine.image_include

    def test_without_an_ivy_package_ivyc_does_not_run(self, machine):
        """The compile is an error; it does not go on in another folder."""
        machine.put_model_beside_ivyc()
        # A real Python that sees neither PYTHONPATH nor site-packages.
        machine.add("python", f"exec '{sys.executable}' -S -E \"$@\"")
        assert machine.run("compile", "docker")["status"] == "error"
        assert machine.ivyc_folder() is None

    def test_a_relative_path_mounts_this_computers_folder(self, machine, monkeypatch):
        """Docker would make a volume of its own from the name, and fill it once."""
        monkeypatch.chdir(machine.models.parent)
        machine.ivy_file = machine.ivy_file.relative_to(machine.models.parent)
        assert machine.run("test", "docker")["status"] == "success"
        for words in machine.docker_words():
            assert f"{machine.models}:{machine.models}" in words

    @pytest.mark.parametrize("of_the_user", ["", "/of/the image"])
    def test_docker_tells_the_compiler_the_folder_of_the_model(
        self, machine, of_the_user
    ):
        """The C++ header lies below it; a value that the user's image has stays.

        The test then runs without it, as before.
        """
        machine.base_dir = of_the_user
        machine.set_container_ivy_dir(None)
        note = f'echo "$PANTHER_IVY_BASE_DIR" >> "{machine.binary_call}"'
        program = f"printf '%s\\n' '#!/bin/sh' '{note}' 'echo test_completed'"
        machine.add_ivyc(f"{note}\n{program} > {_TEST_NAME}\nchmod +x {_TEST_NAME}")
        assert machine.run("test", "docker")["status"] == "success"
        told = machine.binary_call.read_text().splitlines()
        assert told == [of_the_user or str(machine.models / "quic"), of_the_user]


class TestIvysLibraryGoesWithTheModel:
    """The tester's image has no library for language 1.7, that of every model."""

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    @pytest.mark.parametrize("command", ["compile", "test"])
    def test_a_container_without_the_library_gets_this_computers(
        self, machine, target, command
    ):
        """Without it, Ivy takes that of 1.8, whose text a 1.7 model cannot use."""
        machine.leave_out_the_containers_library()
        machine.add_library(machine.library, "1.7, of this computer")
        machine.add_ivyc(_IVYC_THAT_READS_THE_LIBRARY)
        report = machine.run(command, target)
        assert report["status"] == "success", report
        header = machine.build / f"{_TEST_NAME}.h"
        assert header.read_text() == "order for 1.7, of this computer\n"
        assert list(machine.container_tmp.iterdir()) == []

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    @pytest.mark.parametrize("where", ["package", "python-ivy-dir"])
    def test_a_container_that_has_the_library_reads_its_own(
        self, machine, target, where
    ):
        """A user's image or service may hold other modules, or other text in them."""
        include = machine.image_include
        if where == "python-ivy-dir" and target == "docker":
            machine.leave_out_the_containers_library()
            include = machine.service_include
            machine.set_container_ivy_dir(include.parents[2])
        machine.add_library(include, "1.7, of the user")
        machine.add_library(include, "1.7, of the user", "helper")
        machine.add_library(machine.library, "1.7, of this computer")
        machine.add_library(machine.library, "1.7, of this computer", "more")
        machine.keep_what_ivyc_sees()
        assert machine.run("compile", target)["status"] == "success"
        own = {"order.ivy", "helper.ivy"} if target == "docker" else set()
        assert set(_texts(machine.seen)) == {machine.ivy_file.name, *own}
        machine.add_ivyc(_IVYC_THAT_READS_THE_LIBRARY)
        assert machine.run("compile", target)["status"] == "success"
        header = machine.build / f"{_TEST_NAME}.h"
        assert header.read_text() == "order for 1.7, of the user\n"

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    @pytest.mark.parametrize(
        "line, own, given",
        [
            ("#lang ivy1.8", "1.8", False),
            ("#lang ivy", "1.8", False),
            ("#lang ivy1.7 ", "1.8", True),
            ("#lang ivy1.6", "1.8", True),
            ("#lang ivy1.6", "1.6", False),
            ("#lang ivy1.6", "1.7", False),
            ("#lang ivy1.7", "1.6", True),
        ],
    )
    def test_the_library_is_for_a_model_that_ivy_would_read_with_it(
        self, machine, target, line, own, given
    ):
        """Ivy takes the library of the model's version, or of the next it has.

        A model that names no version is one of the latest that the container's Ivy
        reads, which is not known here.
        """
        machine.image_include.rename(machine.image_include.with_name(own))
        machine.add_library(machine.library, "1.7")
        machine.ivy_file.write_text(f"{line}\n")
        machine.keep_what_ivyc_sees()
        assert machine.run("compile", target)["status"] == "success"
        assert ("order.ivy" in _texts(machine.seen)) == given
        if (target, own) == ("docker", "1.7"):
            assert machine.ivyc_folder() == machine.image_include
        else:
            assert machine.ivyc_folder().parent == machine.container_tmp

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    def test_a_file_of_the_model_goes_before_one_of_the_library(self, machine, target):
        """As ivyc looks in its folder before it looks in its library."""
        machine.leave_out_the_containers_library()
        machine.add_library(machine.library, "1.7")
        machine.add_model({"quic/quic_stack/order.ivy": "of the model\n"})
        machine.add_ivyc(_IVYC_THAT_READS_THE_LIBRARY)
        assert machine.run("compile", target)["status"] == "success"
        assert (machine.build / f"{_TEST_NAME}.h").read_text() == "of the model\n"

    def test_only_the_compile_mounts_the_library(self, machine):
        """The other phases need none, and mount the model alone."""
        machine.add_library(machine.library, "1.7")
        machine.leave_out_the_containers_library()
        assert machine.run("test", "docker")["status"] == "success"
        calls = machine.docker_words()
        assert [words.count("-v") for words in calls] == [1, 2, 1]
        assert calls[1][calls[1].index("-v", calls[1].index("-v") + 1) + 1] == (
            f"{machine.library}:/opt/library-of-this-computer:ro"
        )

    def test_a_service_whose_python_does_not_answer_is_as_before(self, machine):
        """Whether its Ivy has the library is not known then, and nothing is said."""
        machine.add_library(machine.library, "1.7")
        machine.add("python", "echo 'python: broken' >&2; exit 127")
        machine.keep_what_ivyc_sees()
        report = machine.run("compile", "compose")
        assert (report["status"], report["diagnostics"]) == ("success", [])
        assert list(_texts(machine.seen)) == [machine.ivy_file.name]
        raw = machine.invoke("compile", "compose", "raw")
        assert "broken" not in raw.stdout + raw.stderr

    def test_without_a_library_here_the_compilers_message_is_shown(self, machine):
        """The container then has to have one of its own."""
        machine.leave_out_the_containers_library()
        machine.add_ivyc(_IVYC_THAT_READS_THE_LIBRARY)
        for target in _CONTAINER_TARGETS:
            report = machine.run("compile", target)
            assert report["status"] == "error"
            assert "token 'global'" in report["last_output"], report


#: ``panther ivy build`` and then a compile, with PANTHER's own builder. Only the
#: Docker daemon and the programs that PANTHER starts are replaced. It prints the name
#: that the build gave the image, the one it reported and the one of each docker run.
_BUILD_AND_THEN_COMPILE = """
import io, json, subprocess, sys
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch
from docker.errors import ImageNotFound
from panther.cli.core.main import main

images, used, client = [], [], MagicMock()

def get(name):
    if name not in images:
        raise ImageNotFound(name)
    return MagicMock()

def standard_build(tag, **settings):
    images.append(tag)
    return MagicMock(), []

def buildx_build(command, *args, **settings):
    images.append(command[command.index("--tag") + 1])
    ended = {"wait.return_value": 0, "poll.return_value": 0}
    return MagicMock(stdout=io.StringIO(), stderr=io.StringIO(), **ended)

def run(command, *args, **settings):
    if command[:2] == ["docker", "run"]:
        used.append(command[command.index("bash") - 1])
    fails = {
        "buildx": sys.argv[2] == "standard",
        "image": command[-1] not in images,
    }.get(command[1], False)
    return subprocess.CompletedProcess(command, int(fails), "default", "")

def panther(*words):
    with patch("sys.argv", ["panther", "ivy", *words]), redirect_stdout(io.StringIO()):
        try:
            main()
        except SystemExit as end:
            assert not end.code, end.code
        return json.loads(sys.stdout.getvalue())

client.images.get.side_effect = get
client.images.build.side_effect = standard_build
builder = "panther.core.docker_builder.docker_builder"
with (
    patch(f"{builder}.docker.from_env", return_value=client),
    patch("subprocess.run", run),
    patch("subprocess.Popen", buildx_build),
):
    reported = panther("build")["image"]
    panther("compile", sys.argv[1], "--target", "docker")
print(json.dumps([images, reported, used]))
"""


class TestTheImageThatIsUsed:
    """The one that a user has named, else the one that ``panther ivy build`` made."""

    @pytest.mark.parametrize(
        "there, used",
        [
            ([_BUILT_IMAGE], _BUILT_IMAGE),
            ([_NAMED_IMAGE], _NAMED_IMAGE),
            ([_BUILT_IMAGE, _NAMED_IMAGE], _NAMED_IMAGE),
            ([], _NAMED_IMAGE),
        ],
        ids=["built", "named", "both", "none"],
    )
    def test_each_phase_runs_in_it(self, machine, there, used):
        """With none of them, Docker says that the one named by hand is missing."""
        machine.images.write_text("\n".join(there))
        machine.run("test", "docker")
        assert [words[-1] for words in machine.docker_words()] == [used] * 3

    @pytest.mark.parametrize("build", ["standard", "buildx"])
    def test_the_builders_own_name_is_found(self, tmp_path, build):
        """A build and a compile after it, for either way to build."""
        ivy_file = _ivy_file(tmp_path, "protocol-testing/quic/quic_tests/x.ivy")
        done = subprocess.run(
            [sys.executable, "-c", _BUILD_AND_THEN_COMPILE, str(ivy_file), build],
            cwd=tmp_path,
            env={
                **os.environ,
                "HOME": str(tmp_path),
                "PYTHONPATH": str(Path(__file__).parents[3]),
            },
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert done.returncode == 0, done.stderr
        images, reported, used = json.loads(done.stdout.splitlines()[-1])
        assert len(images) == 1
        assert images[0].startswith("panther_ivy:latest-linux-")
        assert (reported, used) == (images[0], images * 2)

    @pytest.mark.parametrize("server", [None, "unix:///the/users/own.sock"])
    @pytest.mark.parametrize("there", ["latest", "latest-linux-*", "none"])
    def test_docker_is_asked_as_the_user_has_set_it_up(self, tmp_path, there, server):
        """PANTHER's own builder names the server of the user's context by itself.

        The docker command would then not use the context, nor its certificates.
        What the builder says goes to stderr, and stdout holds the result alone.
        """
        ivy_file = _ivy_file(tmp_path, "protocol-testing/quic/quic_tests/x.ivy")
        docker = tmp_path / "docker"
        context = '{"Endpoints": {"docker": {"Host": "tcp://127.0.0.1:1"}}}'
        docker.write_text(
            f"""#!/bin/sh
for name; do :; done
case "$1 $2" in
    "context inspect") echo '{context}' ;;
    "image inspect") echo "${{DOCKER_HOST-unset}}" >> '{tmp_path}/servers'
        case "$name" in panther_ivy:{there}) echo sha256:0 ;; *) exit 1 ;; esac ;;
    "run --rm") echo "${{DOCKER_HOST-unset}}" >> '{tmp_path}/servers' ;;
esac
"""
        )
        docker.chmod(0o755)
        environment = {
            name: value for name, value in os.environ.items() if name != "DOCKER_HOST"
        }
        if server:
            environment["DOCKER_HOST"] = server
        words = ["ivy", "compile", str(ivy_file), "--target", "docker"]
        done = subprocess.run(
            [sys.executable, "-m", "panther", *words],
            cwd=tmp_path,
            env={
                **environment,
                "HOME": str(tmp_path),
                "PATH": f"{tmp_path}:/usr/bin:/bin",
                "PYTHONPATH": str(Path(__file__).parents[3]),
            },
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert json.loads(done.stdout)["status"] == "success", done.stderr
        looks = 1 if there == "latest" else 2
        servers = (tmp_path / "servers").read_text().splitlines()
        assert servers == [server or "unset"] * (looks + 2)
        # A working command does not wait for the builder, nor for what it says
        assert ("Docker daemon" in done.stderr) == (there != "latest")

    @pytest.mark.parametrize(
        "other, target",
        [("compose", "compose"), ("host", "host"), (None, "docker")],
        ids=["a-service", "ivyc-here", "nothing-else"],
    )
    @patch("panther.cli.commands.ivy_executor.shutil.which")
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_auto_takes_the_built_image_when_nothing_else_is_there(
        self, mock_run, mock_which, docker_images, other, target
    ):
        """A command that works in a service or on this computer goes on there."""
        docker_images.append(_BUILT_IMAGE)
        services = '{"Service": "ivy_server"}' if other == "compose" else ""
        mock_run.return_value = MagicMock(returncode=0, stdout=services, stderr="")
        mock_which.return_value = "/usr/bin/ivyc" if other == "host" else None
        executor = IvyExecutor(target="auto")
        assert executor.resolve_target().value == target

    @patch("panther.core.docker_builder.DockerBuilder.get_instance")
    @patch("panther.cli.commands.ivy_executor.shutil.which", return_value=None)
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_a_daemon_that_does_not_answer_is_asked_once(
        self, mock_run, mock_which, mock_get_instance, capsys
    ):
        """Its error is said once, and the second image is not looked for."""
        mock_get_instance.side_effect = RuntimeError("no daemon")
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="")
        with pytest.raises(RuntimeError, match="No execution target"):
            IvyExecutor(target="auto").resolve_target()
        assert capsys.readouterr().err.count("no daemon") == 1
        assert mock_get_instance.call_count == 1


@pytest.mark.parametrize("target", _TARGETS)
class TestOnlyTheProgramJustCompiledIsRun:
    """An older program in ``build/`` never runs in the place of a new one."""

    @pytest.mark.skipif(os.geteuid() == 0, reason="root writes to a locked folder")
    def test_an_older_program_that_cannot_be_deleted_ends_the_test(
        self, machine, target
    ):
        """The setup has failed then, with the message of ``rm``."""
        machine.put_model_beside_ivyc()
        machine.add_old_binary()
        machine.lock_build()
        report = machine.run("test", target)
        assert machine.ivyc_folder() is None
        assert not machine.old_binary_ran.exists()
        assert (report["status"], report["verdict"]) == ("failure", "INCONCLUSIVE")
        assert report["details"] == _SETUP_FAILED.format(1)
        assert "Permission denied" in report["last_output"]

    @pytest.mark.skipif(os.geteuid() == 0, reason="root writes to a locked folder")
    def test_a_program_that_cannot_be_copied_ends_the_test(self, machine, target):
        """The compile has failed then, with the message of ``cp``."""
        machine.put_model_beside_ivyc()
        machine.lock_build()
        report = machine.run("test", target)
        assert machine.ivyc_folder() is not None
        assert not machine.old_binary_ran.exists()
        assert (report["status"], report["verdict"]) == ("failure", "INCONCLUSIVE")
        assert report["details"] == _COMPILE_FAILED.format(1)
        assert "Permission denied" in report["last_output"]
        assert f"build/{_TEST_NAME}" in report["last_output"]

    @pytest.mark.skipif(os.geteuid() == 0, reason="root writes to a locked folder")
    def test_a_program_that_cannot_be_copied_is_a_compile_error(self, machine, target):
        """``compile`` alone says it too."""
        machine.put_model_beside_ivyc()
        machine.lock_build()
        report = machine.run("compile", target)
        assert (report["status"], report["diagnostics"]) == ("error", [])
        assert "Permission denied" in report["last_output"]

    def test_a_source_file_that_cannot_be_copied_ends_the_test(self, machine, target):
        """A C++ error would point into the source of an earlier compile."""
        machine.put_model_beside_ivyc()
        (machine.build / f"{_TEST_NAME}.cpp").mkdir()
        report = machine.run("test", target)
        assert report["details"] == _COMPILE_FAILED.format(1)
        assert f"{_TEST_NAME}.cpp" in report["last_output"]

    def test_a_compile_without_a_program_ends_the_test(self, machine, target):
        """The compiler says that all went well and left nothing to run.

        An older program lies in ``build/`` and where the compiler writes.
        """
        machine.put_model_beside_ivyc()
        machine.add_old_binary_where_ivyc_writes()
        machine.add_ivyc("exit 0")
        report = machine.run("test", target)
        assert not machine.old_binary_ran.exists()
        assert report["details"] == _COMPILE_FAILED.format(1)
        assert _TEST_NAME in report["last_output"]

    def test_after_a_failed_compile_run_test_has_nothing_to_run(self, machine, target):
        """The compile took the older program out of ``build/`` before it failed."""
        machine.put_model_beside_ivyc()
        machine.add_old_binary()
        machine.add_ivyc("exit 3")
        assert machine.run("compile", target)["status"] == "error"
        report = machine.run("run-test", target)
        assert not machine.old_binary_ran.exists()
        assert (report["status"], report["verdict"]) == ("failure", "INCONCLUSIVE")

    @pytest.mark.parametrize("older_elsewhere", [False, True])
    def test_the_new_program_replaces_the_older_one(
        self, machine, target, older_elsewhere, monkeypatch
    ):
        """Also where Ivy cannot be imported, and the program is made elsewhere.

        ``PYTHON_IVY_DIR`` can name a folder that holds a program of its own.
        """
        machine.put_model_beside_ivyc()
        machine.add_old_binary()
        if older_elsewhere:
            old = machine.build / _TEST_NAME
            (machine.service_include / _TEST_NAME).write_text(old.read_text())
            monkeypatch.setenv(
                "PYTHON_IVY_DIR", str(machine.service_include.parents[2])
            )
        report = machine.run("test", target)
        assert (report["status"], report["verdict"]) == (
            "success",
            "NO_VIOLATION_FOUND",
        )
        assert not machine.old_binary_ran.exists()

    def test_a_program_that_ivyc_puts_in_its_own_build_folder_is_found(
        self, machine, target
    ):
        """The compiler writes to ``build`` where it runs, when there is one."""
        machine.put_model_beside_ivyc()
        machine.add_old_binary()
        for folder in (machine.host_include, machine.image_include, machine.workdir):
            (folder / "build").mkdir()
            old = folder / _TEST_NAME
            old.write_text((machine.build / _TEST_NAME).read_text())
            old.chmod(0o755)
        machine.add_ivyc(_GOOD_IVYC.replace("\n", "\nmkdir -p build; cd build\n", 1))
        report = machine.run("test", target)
        assert (report["status"], report["verdict"]) == (
            "success",
            "NO_VIOLATION_FOUND",
        )
        assert not machine.old_binary_ran.exists()
        assert machine.built() == [_TEST_NAME, f"{_TEST_NAME}.cpp"]

    def test_a_test_in_a_nested_folder_is_compiled_and_run(self, machine, target):
        """``list-tests`` names such a test, so the other commands take it."""
        machine.put_model_beside_ivyc()
        name = machine.ivy_file.name
        machine.ivy_file = _ivy_file(
            machine.models, f"quic/quic_tests/server_tests/multiple_client/{name}"
        )
        assert machine.run("compile", target)["status"] == "success"
        assert machine.run("test", target)["verdict"] == "NO_VIOLATION_FOUND"


class TestAComposeServiceKeepsItsOwnModel:
    """This computer's model is compiled in a temporary folder of the service."""

    _HEADER = "quic_utils/quic_ser_deser.h"

    @pytest.mark.parametrize("command", ["compile", "test"])
    @pytest.mark.parametrize(
        "ivyc",
        [
            _GOOD_IVYC,
            "echo odd; exit 3",
            _IVYC_WITH_A_CPP_ERROR,
            "exit 0",
            "kill -TERM $PPID; exec sleep 1",
        ],
        ids=["good", "fails", "cpp-error", "no-program", "interrupted"],
    )
    def test_nothing_of_the_service_changes(self, machine, command, ivyc):
        """The folder is gone however the compile ends, and before the test runs."""
        machine.add_model({"quic/quic_stack/frame.ivy": "from here"})
        for include in (machine.image_include, machine.service_include):
            (include / "frame.ivy").write_text("of the service")
        machine.set_container_ivy_dir(machine.service_include.parents[2])
        service = [machine.image_include, machine.service_include, machine.workdir]
        before = [_texts(folder) for folder in service]
        machine.add_ivyc(ivyc)
        report = machine.run(command, "compose")
        assert (report["status"] == "success") == (ivyc == _GOOD_IVYC)
        assert machine.ivyc_folder().parent == machine.container_tmp
        assert list(machine.container_tmp.iterdir()) == []
        assert [_texts(folder) for folder in service] == before

    def test_the_test_runs_when_the_folder_is_gone(self, machine):
        """The program is in ``build/`` then, and needs nothing of the folder."""
        noting = f'ls "{machine.container_tmp}" > "{machine.binary_call}"'
        script = f"printf '%s\\n' '#!/bin/sh' '{noting}' 'echo test_completed'"
        machine.add_ivyc(f"{script} > {_TEST_NAME}\nchmod +x {_TEST_NAME}")
        assert machine.run("test", "compose")["verdict"] == "NO_VIOLATION_FOUND"
        assert machine.binary_call.read_text() == ""

    def test_the_models_header_is_this_computers(self, machine):
        """The C++ includes it by PANTHER_IVY_BASE_DIR, for the compile alone.

        The test runs with the variable that the service has.
        """
        machine.add_model(
            {
                f"quic/{self._HEADER}": "from here",
                "quic/build/older.h": "made by a compile",
                "quic/quic_tests/server_tests/older.h": "made by a compile",
            }
        )
        note = f'echo "$PANTHER_IVY_BASE_DIR" > "{machine.binary_call}"'
        machine.add_ivyc(
            f"cp -R \"$PANTHER_IVY_BASE_DIR\" '{machine.seen}'\n"
            f"printf '%s\\n' '#!/bin/sh' '{note}' 'echo test_completed' "
            f"> {_TEST_NAME}\nchmod +x {_TEST_NAME}"
        )
        assert machine.run("test", "compose")["status"] == "success"
        assert _texts(machine.seen) == {
            self._HEADER: "from here",
            machine.ivy_file.name: "#lang ivy1.7\n",
        }
        assert machine.binary_call.read_text() == "of the service\n"

    def test_the_path_of_the_header_holds_no_comment(self, machine):
        """C++ reads ``//`` as one, and a TMPDIR that ends in ``/`` gives it."""
        machine.put_model_beside_ivyc()
        folder = f"{machine.container_tmp}//tmp.XXXXXX"
        machine.add("mktemp", f"exec /usr/bin/mktemp -d '{folder}'")
        note = f'echo "$PANTHER_IVY_BASE_DIR" > "{machine.seen}"'
        machine.add_ivyc(f"{note}\n{_GOOD_IVYC}")
        assert machine.run("compile", "compose")["status"] == "success"
        path = Path(machine.seen.read_text().strip())
        assert path.parent.samefile(machine.container_tmp)
        assert "//" not in machine.seen.read_text()

    def test_a_link_is_left_out(self, machine):
        """As ``find -type f`` does it for Docker, with or without a target."""
        machine.add_model({"quic/quic_stack/frame.ivy": "from here"})
        stack = machine.models / "quic/quic_stack"
        (stack / "link.ivy").symlink_to(stack / "frame.ivy")
        (stack / "broken.ivy").symlink_to(stack / "nowhere.ivy")
        (stack / "folder").symlink_to(machine.models / "quic/quic_tests")
        machine.keep_what_ivyc_sees()
        assert machine.run("compile", "compose")["status"] == "success"
        assert sorted(_texts(machine.seen)) == ["frame.ivy", machine.ivy_file.name]

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
    @pytest.mark.parametrize("command", ["compile", "test"])
    @pytest.mark.parametrize("locked", ["quic_stack/frame.ivy", "quic_stack"])
    def test_a_model_that_cannot_be_read_is_a_failed_compile(
        self, machine, command, locked
    ):
        """The JSON names the file or the folder, and nothing is compiled."""
        machine.add_old_binary()
        machine.add_model({"quic/quic_stack/frame.ivy": "from here"})
        path = machine.models / "quic" / locked
        path.chmod(0)
        try:
            report = machine.run(command, "compose")
        finally:
            path.chmod(0o755)
        assert report["status"] == ("error" if command == "compile" else "failure")
        if command == "test":
            assert report["details"] == _COMPILE_FAILED.format(1)
        assert report["last_output"].startswith("could not read this computer's model")
        assert str(path) in report["last_output"]
        assert machine.ivyc_folder() is None
        assert not machine.old_binary_ran.exists()

    def test_a_service_without_room_for_the_folder_is_a_failed_compile(self, machine):
        """The compiler does not run in the folder that the service starts in."""
        machine.put_model_beside_ivyc()
        machine.add("mktemp", "echo 'mktemp: no space' >&2; exit 1")
        report = machine.run("compile", "compose")
        assert (report["status"], report["last_output"]) == (
            "error",
            "mktemp: no space",
        )
        assert machine.ivyc_folder() is None


#: A test binary that writes its options and the two version variables to a file.
_BINARY_THAT_NOTES_ITS_CALL = (
    'echo "$*,$INITIAL_VERSION,$TEST_ALPN" > "{}"; echo test_completed'
)


class TestTheToolsOfTheImageAreFound:
    """The tester's image keeps ivyc in a folder that its PATH does not name."""

    @pytest.mark.parametrize("target", _CONTAINER_TARGETS)
    @pytest.mark.parametrize("own", [False, True], ids=["default", "of-the-service"])
    def test_the_additional_path_goes_behind_the_containers(
        self, machine, target, own, tmp_path
    ):
        """For the compile and for the test; the container's own value wins."""
        machine.put_model_beside_ivyc()
        added = machine.ivyc_bin
        if own:
            machine.add_ivyc("echo 'not this one'; exit 5")
            added = tmp_path / "bin of the service"
            added.mkdir()
            machine.set_container_ivy_dir(None, str(added))
        noting = f'echo "$PATH" >> "{machine.binary_call}"'
        script = f"printf '%s\\n' '#!/bin/sh' '{noting}' 'echo test_completed'"
        machine.add(
            "ivyc", f"{noting}\n{script} > {_TEST_NAME}\nchmod +x {_TEST_NAME}", added
        )
        assert machine.run("test", target)["verdict"] == "NO_VIOLATION_FOUND"
        paths = machine.binary_call.read_text().splitlines()
        assert paths == [f"{machine.container_path}:{added}"] * 2

    def test_the_hosts_path_is_as_it_is(self, machine, monkeypatch):
        """Where ivyc lies on this computer, only its user knows."""
        monkeypatch.setenv("PATH", machine.container_path)
        report = machine.run("compile", "host")
        assert report["status"] == "error"
        assert "ivyc" in report["last_output"]
        assert machine.ivyc_folder() is None


class TestTheVersionThatATestNames:
    """``--version`` reaches the test program, or nothing is started."""

    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize("command", ["run-test", "test"])
    @pytest.mark.parametrize(
        ("more", "call"),
        [
            (["--version", "draft29"], "iversion=29 seed=7,29,hq-29"),
            (["--version", "rfc9000"], "iversion=1 seed=7,1,hq-interop"),
            ([], "seed=7,,"),
        ],
        ids=["draft29", "rfc9000", "none"],
    )
    def test_the_program_gets_the_options_and_the_variables(
        self, machine, target, command, more, call
    ):
        """In each target: a container gets the variables as options of docker."""
        machine.put_model_beside_ivyc()
        noting = _BINARY_THAT_NOTES_ITS_CALL.format(machine.binary_call)
        made = f"printf '%s\\n' '#!/bin/sh' '{noting}' > {_TEST_NAME}"
        machine.add_ivyc(f"{made}\nchmod +x {_TEST_NAME}")
        assert machine.run("compile", target)["status"] == "success"
        report = machine.run(command, target, *more)
        assert report["verdict"] == "NO_VIOLATION_FOUND"
        assert machine.binary_call.read_text() == f"{call}\n"

    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize("command", ["run-test", "test"])
    def test_a_version_without_a_file_starts_nothing(self, machine, target, command):
        """The message is on stderr, and the exit status is not 0."""
        machine.put_model_beside_ivyc()
        machine.add_old_binary()
        arguments = [command, str(machine.ivy_file), "--target", target]
        result = CliRunner().invoke(ivy, [*arguments, "--version", "draft28"])
        assert (result.exit_code, result.stdout) == (1, "")
        assert result.stderr == (
            "Error: version 'draft28': panther_ivy has no version file of that name "
            "for protocol quic; it has: draft29, rfc9000\n"
        )
        assert machine.ivyc_folder() is None
        assert not machine.old_binary_ran.exists()

    @pytest.mark.parametrize("target", _TARGETS)
    @pytest.mark.parametrize("command", ["run-test", "test"])
    def test_a_version_that_changes_nothing_is_named_in_the_result(
        self, machine, target, command
    ):
        """A MiniP test takes nothing from its version: JSON and stderr say so."""
        name = "ping_client_test"
        file = f"minip/minip_tests/client_tests/{name}.ivy"
        machine.ivy_file = _ivy_file(machine.models, file)
        (machine.models / "minip/build").mkdir()
        machine.add_ivyc(_GOOD_IVYC.replace(_TEST_NAME, name))
        for folder in (machine.host_include, machine.image_include, machine.workdir):
            (folder / f"{name}.ivy").write_text("#lang ivy1.7\n")
        assert machine.run("compile", target)["status"] == "success"
        plain = machine.invoke(command, target, "json")
        named = machine.invoke(command, target, "json", "--version", "vulnerable")
        note = json.loads(named.stdout)["version_note"]
        assert note == (
            f"{name} runs as it does without a version: a test of minip that runs "
            "alone takes nothing from the version vulnerable"
        )
        assert named.stderr == f"{note}\n{plain.stderr}"
        assert json.loads(named.stdout) == {
            **json.loads(plain.stdout),
            "version_note": note,
        }

    def test_a_version_that_a_quic_test_speaks_has_no_note(self, machine):
        """There is nothing to say of it."""
        machine.add_old_binary()
        report = machine.run("run-test", "docker", "--version", "draft29")
        assert "version_note" not in report

    @pytest.mark.parametrize("command", ["compile", "run-test", "test"])
    def test_a_file_whose_protocol_is_unknown_is_named(self, tmp_path, command):
        """The refusal is one line, and not a traceback."""
        file = tmp_path / "x.ivy"
        file.write_text("#lang ivy1.7\n")
        result = CliRunner().invoke(ivy, [command, str(file), "--target", "host"])
        assert (result.exit_code, result.stdout) == (1, "")
        assert result.stderr.startswith(
            f"Error: Cannot detect protocol from path: {file}."
        )
        assert result.stderr.count("\n") == 1

    def test_the_compile_names_the_version_and_does_the_same(self, machine):
        """Its help says so: a version without a file is no error there."""
        report = machine.run("compile", "docker", "--version", "draft28")
        assert (report["status"], report["version"]) == ("success", "draft28")
        shown = " ".join(CliRunner().invoke(ivy, ["compile", "--help"]).output.split())
        assert "Version named in the JSON output; the compile is the same for" in shown

    @pytest.mark.parametrize("command", ["run-test", "test"])
    def test_the_help_says_what_the_version_sets(self, command):
        """It names the three values, and what holds without the option."""
        shown = " ".join(CliRunner().invoke(ivy, [command, "--help"]).output.split())
        assert "iversion, INITIAL_VERSION and TEST_ALPN come from its version" in shown
        assert "Without it, the tester speaks version 1, its own default." in shown


class TestComposeExecution:
    def test_explicit_compose_target(self):
        executor = IvyExecutor(target="compose")
        assert executor.resolve_target() == ExecutionTarget.COMPOSE

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_compose_uses_docker_compose_exec(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="ok\n", stderr="")
        executor = IvyExecutor(target="compose")
        executor._compose_service = "ivy_server"
        cmd = CommandResult(
            commands=["echo hello"],
            environment={"FOO": "bar"},
            working_dir="/opt/panther_ivy/protocol-testing",
        )
        result = executor.execute(cmd)
        assert result.exit_code == 0
        assert result.target == "compose"
        # Verify docker compose exec was called
        call_args = mock_run.call_args
        docker_cmd = call_args[0][0]
        assert "docker" in docker_cmd
        assert "compose" in docker_cmd
        assert "exec" in docker_cmd

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_compose_resolves_service_name(self, mock_run):
        """Auto-detect should find service with 'ivy' in name."""
        # First call: docker compose ps
        ps_output = json.dumps(
            [
                {"Name": "project-ivy_server-1", "Service": "ivy_server"},
            ]
        )
        # Second call: actual exec
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=ps_output, stderr=""),
            MagicMock(returncode=0, stdout="ok\n", stderr=""),
        ]
        executor = IvyExecutor(target="compose")
        # No explicit service set, should auto-detect
        cmd = CommandResult(
            commands=["echo hello"],
            environment={},
            working_dir="/tmp",
        )
        result = executor.execute(cmd)
        assert result.exit_code == 0

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_compose_with_explicit_service_name(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="ok\n", stderr="")
        executor = IvyExecutor(target="compose")
        executor._compose_service = "my_custom_ivy"
        cmd = CommandResult(
            commands=["echo hello"],
            environment={},
            working_dir="/tmp",
        )
        executor.execute(cmd)
        call_args = mock_run.call_args
        docker_cmd = call_args[0][0]
        assert "my_custom_ivy" in docker_cmd

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_compose_auto_detect_finds_running_service(self, mock_run):
        ps_output = json.dumps(
            [
                {"Name": "project-ivy_server-1", "Service": "ivy_server"},
                {"Name": "project-picoquic-1", "Service": "picoquic"},
            ]
        )
        mock_run.return_value = MagicMock(returncode=0, stdout=ps_output, stderr="")
        executor = IvyExecutor(target="compose")
        service = executor._find_compose_service()
        assert service == "ivy_server"

    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_compose_auto_detect_raises_when_no_service(self, mock_run):
        ps_output = json.dumps(
            [
                {"Name": "project-picoquic-1", "Service": "picoquic"},
            ]
        )
        mock_run.return_value = MagicMock(returncode=0, stdout=ps_output, stderr="")
        executor = IvyExecutor(target="compose")
        with pytest.raises(RuntimeError, match="No.*ivy.*service"):
            executor._find_compose_service()

    def test_compose_get_base_path_returns_container_path(self):
        executor = IvyExecutor(target="compose")
        assert executor.get_base_path() == CONTAINER_BASE_PATH


_IVY_SERVICE = {"Name": "project-ivy_server-1", "Service": "ivy_server"}
_OTHER_SERVICE = {"Name": "project-picoquic-1", "Service": "picoquic"}

#: ``docker compose ps --format json`` output that names the ivy service: one
#: JSON array (on one line, or spread over several), or one object per line.
_COMPOSE_OUTPUTS_WITH_THE_IVY_SERVICE = [
    pytest.param(json.dumps([_OTHER_SERVICE, _IVY_SERVICE]) + "\n", id="array"),
    pytest.param(
        json.dumps([_OTHER_SERVICE, _IVY_SERVICE], indent=2) + "\n",
        id="indented-array",
    ),
    pytest.param(json.dumps(_IVY_SERVICE) + "\n", id="one-object-on-one-line"),
    pytest.param(
        json.dumps(_OTHER_SERVICE) + "\n" + json.dumps(_IVY_SERVICE) + "\n",
        id="one-object-per-line",
    ),
]

#: Output that is not a list of services, each a JSON object with a name.
_UNREADABLE_COMPOSE_OUTPUTS = [
    pytest.param("[1]\n", id="array-of-numbers"),
    pytest.param('[{"Service": null}]\n', id="service-name-null"),
    pytest.param(None, id="no-text"),
]


class TestComposeOutputForms:
    """The ivy service is found in either form Compose prints.

    The ``array`` and ``indented-array`` cases are guards: a parser that takes
    the whole output as one JSON array passes them too. ``indented-array`` pins
    that the whole text is read before its lines. The two one-object cases are
    the ones such a parser fails.
    """

    @pytest.mark.parametrize("ps_output", _COMPOSE_OUTPUTS_WITH_THE_IVY_SERVICE)
    @patch("panther.core.docker_builder.DockerBuilder.get_instance")
    @patch("panther.cli.commands.ivy_executor.shutil.which", return_value=None)
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_auto_target_finds_the_compose_service_in_either_form(
        self, mock_run, mock_which, mock_get_instance, ps_output
    ):
        """Auto-detection picks Compose whichever JSON form ``ps`` prints."""
        mock_get_instance.return_value.image_exists.return_value = False
        mock_run.return_value = MagicMock(returncode=0, stdout=ps_output, stderr="")
        executor = IvyExecutor(target="auto")
        assert executor.resolve_target() == ExecutionTarget.COMPOSE

    @pytest.mark.parametrize("ps_output", _COMPOSE_OUTPUTS_WITH_THE_IVY_SERVICE)
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_compose_exec_runs_in_the_service_found_in_either_form(
        self, mock_run, ps_output
    ):
        """The command runs in the ivy service ``ps`` names, in either form."""
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=ps_output, stderr=""),
            MagicMock(returncode=0, stdout="ok\n", stderr=""),
        ]
        executor = IvyExecutor(target="compose")
        cmd = CommandResult(commands=["echo hello"], environment={}, working_dir="/tmp")
        result = executor.execute(cmd)
        assert result.exit_code == 0
        docker_cmd = mock_run.call_args_list[1][0][0]
        assert docker_cmd[:4] == ["docker", "compose", "exec", "-T"]
        assert docker_cmd[-6] == "ivy_server"

    @pytest.mark.parametrize("ps_output", _UNREADABLE_COMPOSE_OUTPUTS)
    @patch("panther.core.docker_builder.DockerBuilder.get_instance")
    @patch("panther.cli.commands.ivy_executor.shutil.which")
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_auto_target_moves_past_unreadable_compose_output(
        self, mock_run, mock_which, mock_get_instance, ps_output
    ):
        """Output the scan cannot read means no Compose service, not a crash."""
        mock_get_instance.return_value.image_exists.return_value = False
        mock_run.return_value = MagicMock(returncode=0, stdout=ps_output, stderr="")
        mock_which.return_value = "/usr/bin/ivyc"
        executor = IvyExecutor(target="auto")
        assert executor.resolve_target() == ExecutionTarget.HOST


_NO_SERVICE = "No running ivy service found in Docker Compose"
_HINT = "Use --compose-service to specify the service name."

#: Output with no text on any line: no container runs.
_BLANK_COMPOSE_OUTPUTS = [
    pytest.param("", id="empty"),
    pytest.param("\n", id="one-newline"),
    pytest.param(" \n\t\n", id="whitespace-only"),
]

#: Output that names the ivy service beside entries or lines that cannot be
#: read, with how many of them there are.
_COMPOSE_OUTPUTS_WITH_THE_IVY_SERVICE_AND_BAD_ENTRIES = [
    pytest.param(
        json.dumps([{"Service": None}, _IVY_SERVICE]) + "\n",
        1,
        id="array-null-name-first",
    ),
    pytest.param(
        json.dumps([{"Service": 5}, _IVY_SERVICE]) + "\n",
        1,
        id="array-number-name-first",
    ),
    pytest.param(json.dumps([1, _IVY_SERVICE]) + "\n", 1, id="array-non-object-first"),
    pytest.param(
        json.dumps(_IVY_SERVICE) + "\nnot json\n", 1, id="lines-ivy-then-garbage"
    ),
    pytest.param(
        "not json\n" + json.dumps(_IVY_SERVICE) + "\n", 1, id="lines-garbage-then-ivy"
    ),
    pytest.param(
        "not json\n" + json.dumps(_IVY_SERVICE) + "\n{\n",
        2,
        id="lines-ivy-between-two-garbage-lines",
    ),
    pytest.param(
        json.dumps([_IVY_SERVICE]) + "\nnot json\n", 1, id="array-line-then-garbage"
    ),
]

#: Output in which nothing can be read, with the text that names its first
#: unreadable entry or line.
_COMPOSE_OUTPUTS_WITH_NOTHING_READABLE = [
    pytest.param("not json\n", "line 1 is not JSON", id="one-garbage-line"),
    pytest.param("[1]\n", "entry 1 is int, not an object", id="array-of-numbers"),
    pytest.param(
        '[{"Service": null}]\n', "entry 1 has a NoneType Service", id="null-name"
    ),
]


def _compose_command() -> CommandResult:
    return CommandResult(commands=["echo hello"], environment={}, working_dir="/tmp")


class TestComposeOutputThatCannotBeRead:
    @pytest.mark.parametrize("ps_output", _BLANK_COMPOSE_OUTPUTS)
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_blank_output_is_no_service_and_says_nothing(
        self, mock_run, ps_output, capsys
    ):
        """Blank output keeps the short message, chained to the decode error."""
        mock_run.return_value = MagicMock(returncode=0, stdout=ps_output, stderr="")
        executor = IvyExecutor(target="compose")
        with pytest.raises(RuntimeError) as excinfo:
            executor.execute(_compose_command())
        assert str(excinfo.value) == _NO_SERVICE
        assert isinstance(excinfo.value.__cause__, ValueError)
        assert capsys.readouterr() == ("", "")

    @pytest.mark.parametrize("ps_output", _BLANK_COMPOSE_OUTPUTS)
    @patch("panther.core.docker_builder.DockerBuilder.get_instance")
    @patch("panther.cli.commands.ivy_executor.shutil.which")
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_auto_target_moves_past_blank_output_silently(
        self, mock_run, mock_which, mock_get_instance, ps_output, capsys
    ):
        """Blank output moves auto-detection on to the host with no warning."""
        mock_get_instance.return_value.image_exists.return_value = False
        mock_run.return_value = MagicMock(returncode=0, stdout=ps_output, stderr="")
        mock_which.return_value = "/usr/bin/ivyc"
        executor = IvyExecutor(target="auto")
        assert executor.resolve_target() == ExecutionTarget.HOST
        assert capsys.readouterr() == ("", "")

    @pytest.mark.parametrize(
        ("ps_output", "skipped"), _COMPOSE_OUTPUTS_WITH_THE_IVY_SERVICE_AND_BAD_ENTRIES
    )
    @patch("panther.core.docker_builder.DockerBuilder.get_instance")
    @patch("panther.cli.commands.ivy_executor.shutil.which", return_value=None)
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_auto_target_finds_the_service_past_bad_entries_and_warns_once(
        self, mock_run, mock_which, mock_get_instance, ps_output, skipped, capsys
    ):
        """A bad entry is skipped wherever it sits, and one stderr line says so."""
        mock_get_instance.return_value.image_exists.return_value = False
        mock_run.return_value = MagicMock(returncode=0, stdout=ps_output, stderr="")
        executor = IvyExecutor(target="auto")
        assert executor.resolve_target() == ExecutionTarget.COMPOSE
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.count("\n") == 1
        assert captured.err.startswith("warning: ")
        assert f"skipped {skipped} unreadable" in captured.err

    @pytest.mark.parametrize(
        ("ps_output", "first_error"), _COMPOSE_OUTPUTS_WITH_NOTHING_READABLE
    )
    @patch("panther.core.docker_builder.DockerBuilder.get_instance")
    @patch("panther.cli.commands.ivy_executor.shutil.which")
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_auto_target_names_unreadable_output_on_stderr(
        self, mock_run, mock_which, mock_get_instance, ps_output, first_error, capsys
    ):
        """Auto-detection moves on to the host after one line naming the error."""
        mock_get_instance.return_value.image_exists.return_value = False
        mock_run.return_value = MagicMock(returncode=0, stdout=ps_output, stderr="")
        mock_which.return_value = "/usr/bin/ivyc"
        executor = IvyExecutor(target="auto")
        assert executor.resolve_target() == ExecutionTarget.HOST
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.count("\n") == 1
        assert "skipped 1 unreadable" in captured.err
        assert first_error in captured.err

    @pytest.mark.parametrize(
        ("ps_output", "first_error"), _COMPOSE_OUTPUTS_WITH_NOTHING_READABLE
    )
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_compose_target_names_why_no_service_was_found(
        self, mock_run, ps_output, first_error, capsys
    ):
        """The error names what was skipped and keeps the --compose-service hint."""
        mock_run.return_value = MagicMock(returncode=0, stdout=ps_output, stderr="")
        executor = IvyExecutor(target="compose")
        with pytest.raises(RuntimeError) as excinfo:
            executor.execute(_compose_command())
        message = str(excinfo.value)
        assert message.startswith(_NO_SERVICE)
        assert "skipped 1 unreadable" in message
        assert first_error in message
        assert message.endswith(_HINT)
        assert mock_run.call_count == 1
        assert capsys.readouterr().err.count("\n") == 1

    @pytest.mark.parametrize(
        ("ps_output", "skipped"), _COMPOSE_OUTPUTS_WITH_THE_IVY_SERVICE_AND_BAD_ENTRIES
    )
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_compose_target_finds_the_service_past_bad_entries_and_warns_once(
        self, mock_run, ps_output, skipped, capsys
    ):
        """The command runs in the service found, after one line on the skips."""
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout=ps_output, stderr=""),
            MagicMock(returncode=0, stdout="ok\n", stderr=""),
        ]
        executor = IvyExecutor(target="compose")
        assert executor.execute(_compose_command()).exit_code == 0
        assert mock_run.call_args_list[1][0][0][-6] == "ivy_server"
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.count("\n") == 1
        assert f"skipped {skipped} unreadable" in captured.err


class _StandIns:
    """Stand-ins for ``docker`` and ``ivyc``, the only commands on ``PATH``."""

    def __init__(self, folder: Path):
        self._bin = folder / "bin"
        self._bin.mkdir()
        self._calls = folder / "docker-calls.txt"
        self._output = folder / "ps-output.txt"

    def _add(self, name: str, script: str) -> None:
        command = self._bin / name
        command.write_text(f"#!/bin/sh\n{script}\n")
        command.chmod(0o755)

    def add_ivyc(self) -> None:
        """Put an ``ivyc`` that does nothing on ``PATH``."""
        self._add("ivyc", "exit 0")

    def add_docker(self, ps_output: bytes, ps_exit_code: int = 0) -> None:
        """Put a ``docker`` on ``PATH`` whose ``compose ps`` prints ``ps_output``.

        Every other ``docker`` command succeeds and prints nothing.
        """
        self._output.write_bytes(ps_output)
        self._add(
            "docker",
            f"""echo "$*" >> '{self._calls}'
if [ "$1 $2" = "compose ps" ]; then
    /bin/cat '{self._output}'
    exit {ps_exit_code}
fi""",
        )

    def docker_calls(self, start: str) -> List[str]:
        """Return the arguments of each ``docker`` call that begins with ``start``."""
        if not self._calls.exists():
            return []
        lines = self._calls.read_text().splitlines()
        return [line for line in lines if line.startswith(start)]


@pytest.fixture
def stand_ins(tmp_path, monkeypatch):
    """Leave only the stand-ins on ``PATH``: no real docker and no real ivyc."""
    made = _StandIns(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    return made


@pytest.fixture
def image_exists():
    """Return the image check's mock; it answers that no image exists."""
    with patch("panther.core.docker_builder.DockerBuilder.get_instance") as get:
        get.return_value.image_exists.return_value = False
        yield get.return_value.image_exists


def _lines(*services) -> bytes:
    """Return ``ps`` output in the one-object-per-line form."""
    return "".join(json.dumps(service) + "\n" for service in services).encode()


_MY_SERVICE = {"Name": "project-my_svc-1", "Service": "my_svc"}


class TestComposePsThatDoesNotRun:
    """A ``docker compose ps`` that cannot run is no Compose service, and is named."""

    def test_auto_target_moves_past_a_missing_docker(
        self, stand_ins, image_exists, capsys
    ):
        """With no docker on ``PATH``, the host's ivyc is used."""
        stand_ins.add_ivyc()
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.HOST
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.count("\n") == 1
        assert captured.err.startswith("warning: could not run 'docker compose ps': ")
        assert "No such file or directory: 'docker'" in captured.err

    @patch("panther.cli.commands.ivy_executor.shutil.which")
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_auto_target_moves_past_a_hung_docker(
        self, mock_run, mock_which, image_exists, capsys
    ):
        """A ``ps`` that times out is named, and the host's ivyc is used."""
        mock_run.side_effect = subprocess.TimeoutExpired(["docker"], 10)
        mock_which.return_value = "/usr/bin/ivyc"
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.HOST
        assert mock_run.call_args.kwargs["timeout"] == 10
        captured = capsys.readouterr()
        assert captured.err.count("\n") == 1
        assert captured.err.startswith("warning: could not run 'docker compose ps': ")
        assert "timed out after 10 seconds" in captured.err

    @patch("panther.cli.commands.ivy_executor.shutil.which")
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_a_hung_docker_is_waited_for_once_when_a_service_is_named(
        self, mock_run, mock_which, image_exists, capsys
    ):
        """The scan for an ivy service reuses the failed ``ps``."""
        mock_run.side_effect = subprocess.TimeoutExpired(["docker"], 10)
        mock_which.return_value = "/usr/bin/ivyc"
        executor = IvyExecutor(target="auto")
        executor._compose_service = "my_svc"
        assert executor.resolve_target() == ExecutionTarget.HOST
        assert mock_run.call_count == 1
        failure, unused = capsys.readouterr().err.splitlines()
        assert "timed out" in failure
        assert "'my_svc'" in unused

    def test_compose_target_names_why_ps_did_not_run(self, stand_ins, capsys):
        """The error carries the cause, in its text and as its ``__cause__``."""
        with pytest.raises(RuntimeError) as excinfo:
            IvyExecutor(target="compose").execute(_compose_command())
        message = str(excinfo.value)
        assert message.startswith(_NO_SERVICE)
        assert "could not run 'docker compose ps'" in message
        assert "No such file or directory: 'docker'" in message
        assert isinstance(excinfo.value.__cause__, FileNotFoundError)
        assert capsys.readouterr().err.count("\n") == 1

    def test_a_ps_that_fails_is_silent(self, stand_ins, image_exists, capsys):
        """A non-zero exit means no Compose project here: nothing is said."""
        stand_ins.add_ivyc()
        stand_ins.add_docker(b"", ps_exit_code=1)
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.HOST
        assert capsys.readouterr() == ("", "")


class TestComposePsBytesThatAreNotText:
    """Bytes the host's encoding cannot decode are replaced, and one line says so."""

    def test_a_bad_byte_in_a_label_leaves_the_service_found(
        self, stand_ins, image_exists, capsys
    ):
        """The object still parses, so its service is found."""
        stand_ins.add_docker(b'{"Service": "ivy_server", "Labels": "a=\377"}\n')
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.COMPOSE
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.count("\n") == 1
        assert captured.err.startswith("warning: ")
        assert "U+FFFD" in captured.err

    def test_bad_bytes_alone_move_auto_on_to_the_host(
        self, stand_ins, image_exists, capsys
    ):
        """One line names the unreadable line, and one the replaced bytes."""
        stand_ins.add_ivyc()
        stand_ins.add_docker(b"\377\n")
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.HOST
        skipped, replaced = capsys.readouterr().err.splitlines()
        assert "line 1 is not JSON" in skipped
        assert "U+FFFD" in replaced


class TestComposePsRunsOnce:
    """The service found is kept, so every phase runs in it after one ``ps``."""

    def test_the_image_is_used_without_a_ps_when_no_service_is_named(
        self, stand_ins, image_exists
    ):
        """With the image built, auto-detection never waits for Compose."""
        image_exists.return_value = True
        stand_ins.add_docker(_lines(_IVY_SERVICE))
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.DOCKER
        assert stand_ins.docker_calls("compose ps") == []

    @pytest.mark.parametrize("target", ["auto", "compose"])
    def test_one_ps_and_one_warning_across_a_compile(
        self, stand_ins, image_exists, target, capsys
    ):
        """Setup and compile share one lookup, and its warning prints once."""
        stand_ins.add_docker(_lines(_IVY_SERVICE) + b"not json\n")
        executor = IvyExecutor(target=target)
        result = executor.execute_compile(_compile_result())
        assert (result.exit_code, result.target) == (0, "compose")
        assert len(stand_ins.docker_calls("compose ps")) == 1
        phases = stand_ins.docker_calls("compose exec")
        assert len(phases) == 2
        assert all(" ivy_server bash -c " in phase for phase in phases)
        assert capsys.readouterr().err.count("\n") == 1


class TestAutoTargetWithANamedComposeService:
    """``--target auto --compose-service NAME`` tries NAME before anything else."""

    def test_a_running_service_wins_over_the_image_and_an_ivy_service(
        self, stand_ins, image_exists, capsys
    ):
        """NAME is used when ``ps`` lists it, and the image is not looked for."""
        image_exists.return_value = True
        stand_ins.add_docker(_lines(_IVY_SERVICE, _MY_SERVICE))
        executor = IvyExecutor(target="auto")
        executor._compose_service = "my_svc"
        assert executor.execute(_compose_command()).target == "compose"
        assert " my_svc bash -c " in stand_ins.docker_calls("compose exec")[0]
        assert len(stand_ins.docker_calls("compose ps")) == 1
        image_exists.assert_not_called()
        assert capsys.readouterr() == ("", "")

    @pytest.mark.parametrize(
        "listed",
        [
            [_MY_SERVICE],
            [{**_MY_SERVICE, "State": "running"}],
            [{**_MY_SERVICE, "State": "exited"}, {**_MY_SERVICE, "State": "running"}],
            [{**_MY_SERVICE, "State": "running"}, {**_MY_SERVICE, "State": "exited"}],
        ],
        ids=["no-state", "running", "the-second-of-two", "the-first-of-two"],
    )
    def test_a_service_counts_as_running_unless_its_state_says_otherwise(
        self, stand_ins, image_exists, listed, capsys
    ):
        """One container that runs, or that has no ``State``, is enough."""
        image_exists.return_value = True
        stand_ins.add_docker(_lines(*listed))
        executor = IvyExecutor(target="auto")
        executor._compose_service = "my_svc"
        assert executor.resolve_target() == ExecutionTarget.COMPOSE
        assert capsys.readouterr() == ("", "")

    @pytest.mark.parametrize(
        ("has_image", "running", "expected"),
        [
            (True, [_IVY_SERVICE], ExecutionTarget.DOCKER),
            (False, [_IVY_SERVICE], ExecutionTarget.COMPOSE),
            (False, [_OTHER_SERVICE], ExecutionTarget.HOST),
            (False, [{"Service": "my_svc_2"}], ExecutionTarget.HOST),
            (False, [{"Service": "MY_SVC"}], ExecutionTarget.HOST),
            (True, [{**_MY_SERVICE, "State": "exited"}], ExecutionTarget.DOCKER),
            (True, [{**_MY_SERVICE, "State": "paused"}], ExecutionTarget.DOCKER),
            (True, [{**_MY_SERVICE, "State": "Running"}], ExecutionTarget.DOCKER),
            (True, [{**_MY_SERVICE, "State": None}], ExecutionTarget.DOCKER),
        ],
        ids=[
            "image",
            "ivy-service",
            "host",
            "a-longer-name",
            "a-different-case",
            "exited",
            "paused",
            "a-state-in-another-case",
            "a-null-state",
        ],
    )
    def test_a_service_that_is_not_running_is_named_and_dropped(
        self, stand_ins, image_exists, has_image, running, expected, capsys
    ):
        """After one warning, the order is the image, an ivy service, the host."""
        image_exists.return_value = has_image
        stand_ins.add_ivyc()
        stand_ins.add_docker(_lines(*running))
        executor = IvyExecutor(target="auto")
        executor._compose_service = "my_svc"
        assert executor.resolve_target() == expected
        assert len(stand_ins.docker_calls("compose ps")) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.count("\n") == 1
        assert captured.err.startswith("warning: ")
        assert "'my_svc'" in captured.err

    @pytest.mark.parametrize("target", ["auto", "compose"])
    def test_the_scan_for_an_ivy_service_does_not_look_at_its_state(
        self, stand_ins, image_exists, target
    ):
        """Only a service asked for by name has to be running."""
        stand_ins.add_docker(_lines({**_IVY_SERVICE, "State": "exited"}))
        assert IvyExecutor(target=target).execute(_compose_command()).exit_code == 0
        assert " ivy_server bash -c " in stand_ins.docker_calls("compose exec")[0]

    def test_the_ivy_service_is_used_once_the_name_is_dropped(
        self, stand_ins, image_exists
    ):
        """The command runs in the service found, not in the one dropped."""
        stand_ins.add_docker(_lines(_IVY_SERVICE))
        executor = IvyExecutor(target="auto")
        executor._compose_service = "my_svc"
        executor.execute(_compose_command())
        assert " ivy_server bash -c " in stand_ins.docker_calls("compose exec")[0]

    @pytest.mark.parametrize(
        ("command", "phase_count"), [("compile", 2), ("run-test", 1), ("test", 3)]
    )
    def test_each_command_runs_in_the_service_named_on_the_command_line(
        self, stand_ins, image_exists, tmp_path, command, phase_count
    ):
        """The option reaches the executor, and stdout holds the JSON alone."""
        stand_ins.add_docker(_lines(_MY_SERVICE))
        ivy_file = _ivy_file(tmp_path, "protocol-testing/quic/quic_tests/t.ivy")
        result = CliRunner().invoke(
            ivy, [command, str(ivy_file), "--compose-service", "my_svc"]
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["target"] == "compose"
        phases = stand_ins.docker_calls("compose exec")
        assert len(phases) == phase_count
        assert all(" my_svc bash -c " in phase for phase in phases)

    @pytest.mark.parametrize("command", ["compile", "run-test", "test"])
    def test_the_help_says_what_auto_does_with_the_option(self, command):
        """Each command that takes the option says when auto reads it."""
        result = CliRunner().invoke(ivy, [command, "--help"])
        shown = " ".join(result.output.split())
        assert "with --target auto, it is tried first if it is running" in shown


#: Valid JSON that Python refuses, with how the warning names it: nested past
#: the recursion limit, or an integer past the limit on digits.
_LINES_PYTHON_CANNOT_READ = [
    pytest.param("[" * 200_000 + "]" * 200_000, "is nested too deeply", id="deep"),
    pytest.param("1" * 5_000, "is not JSON", id="long"),
]


class TestComposeOutputReading:
    """What the lookup reads out of one ``docker compose ps`` output."""

    @pytest.mark.parametrize("ps_output", [b"null\n", b"\xef\xbb\xbfnull\n"])
    def test_a_bare_null_is_no_service_and_says_nothing(
        self, stand_ins, image_exists, ps_output, capsys
    ):
        """JSON ``null`` reads as empty output does, under either target."""
        stand_ins.add_ivyc()
        stand_ins.add_docker(ps_output)
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.HOST
        with pytest.raises(RuntimeError) as excinfo:
            IvyExecutor(target="compose").execute(_compose_command())
        assert str(excinfo.value) == _NO_SERVICE
        assert capsys.readouterr() == ("", "")

    @pytest.mark.parametrize(
        ("ps_output", "first_error"),
        [
            (b"5\n", "entry 1 is int, not an object"),
            (b'"ivy_server"\n', "entry 1 is str, not an object"),
            (b"null\nnull\n", "line 1 is NoneType, not an object"),
        ],
        ids=["number", "string", "null-lines"],
    )
    def test_any_other_bare_value_is_still_named(
        self, stand_ins, image_exists, ps_output, first_error, capsys
    ):
        """Only a ``null`` that is the whole output is silent."""
        stand_ins.add_ivyc()
        stand_ins.add_docker(ps_output)
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.HOST
        captured = capsys.readouterr()
        assert captured.err.count("\n") == 1
        assert first_error in captured.err

    @pytest.mark.parametrize("ps_output", [None, b'[{"Service": "ivy_server"}]'])
    @patch("panther.cli.commands.ivy_executor.subprocess.run")
    def test_output_that_is_not_a_str_is_no_service(self, mock_run, ps_output, capsys):
        """The short message is chained to the parser's refusal."""
        mock_run.return_value = MagicMock(returncode=0, stdout=ps_output, stderr="")
        with pytest.raises(RuntimeError) as excinfo:
            IvyExecutor(target="compose").execute(_compose_command())
        assert str(excinfo.value) == _NO_SERVICE
        assert isinstance(excinfo.value.__cause__, TypeError)
        assert capsys.readouterr() == ("", "")

    @pytest.mark.parametrize(("value", "reason"), _LINES_PYTHON_CANNOT_READ)
    @pytest.mark.parametrize(
        "form",
        ["{value}\n", "[{value}]\n", "[{value}, {ivy}]\n", "[{ivy}, {value}]\n"],
        ids=["alone", "alone-in-array", "first-in-array", "last-in-array"],
    )
    def test_a_line_that_python_cannot_read_is_named(
        self, stand_ins, image_exists, form, value, reason, capsys
    ):
        """Too deep, or an integer too long: one skip, named under both targets.

        An array on one line is read whole or not at all, so its ivy service is
        lost with it.
        """
        stand_ins.add_ivyc()
        output = form.format(value=value, ivy=json.dumps(_IVY_SERVICE))
        stand_ins.add_docker(output.encode())
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.HOST
        warning = capsys.readouterr().err
        assert warning.count("\n") == 1
        assert "skipped 1 unreadable entry of" in warning
        assert f"first: line 1 {reason}: " in warning
        with pytest.raises(RuntimeError) as excinfo:
            IvyExecutor(target="compose").execute(_compose_command())
        message = str(excinfo.value)
        assert message.startswith(_NO_SERVICE)
        assert f"first: line 1 {reason}: " in message
        assert message.endswith(_HINT)

    @pytest.mark.parametrize(("value", "reason"), _LINES_PYTHON_CANNOT_READ)
    @pytest.mark.parametrize("position", [1, 2], ids=["first", "last"])
    def test_the_service_on_another_line_is_found_past_one_python_cannot_read(
        self, stand_ins, image_exists, position, value, reason, capsys
    ):
        """NAME and the ivy scan both find the service on the other line."""
        lines = [json.dumps(_IVY_SERVICE)]
        lines.insert(position - 1, value)
        stand_ins.add_docker("\n".join(lines).encode())
        named = IvyExecutor(target="auto")
        named._compose_service = "ivy_server"
        for executor in (named, IvyExecutor(target="auto")):
            assert executor.resolve_target() == ExecutionTarget.COMPOSE
            warning = capsys.readouterr().err
            assert warning.count("\n") == 1
            assert "skipped 1 unreadable entry of" in warning
            assert f"first: line {position} {reason}: " in warning

    @pytest.mark.parametrize(
        "ps_output",
        [
            json.dumps([_IVY_SERVICE, {"Service": "ivy_client"}]).encode(),
            _lines(_IVY_SERVICE, {"Service": "ivy_client"}),
        ],
        ids=["array", "one-object-per-line"],
    )
    def test_the_first_ivy_service_printed_is_the_one_used(self, stand_ins, ps_output):
        """With two ivy services running, the command runs in the first."""
        stand_ins.add_docker(ps_output)
        IvyExecutor(target="compose").execute(_compose_command())
        assert " ivy_server bash -c " in stand_ins.docker_calls("compose exec")[0]

    def test_an_entry_with_no_service_is_passed_over_silently(
        self, stand_ins, image_exists, capsys
    ):
        """An entry that names no service does not match, and is not unreadable."""
        stand_ins.add_docker(json.dumps([{"Name": "x"}, _IVY_SERVICE]).encode())
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.COMPOSE
        assert capsys.readouterr() == ("", "")

    def test_the_warning_counts_the_skips_and_names_the_first(
        self, stand_ins, image_exists, capsys
    ):
        """Two skips with different errors: the plural, and the first one's text."""
        stand_ins.add_docker(b"not json\n" + _lines(_IVY_SERVICE) + b"5\n")
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.COMPOSE
        warning = capsys.readouterr().err
        assert "skipped 2 unreadable entries of" in warning
        assert "first: line 1 is not JSON" in warning
        assert "line 3" not in warning

    def test_a_single_skip_is_counted_in_the_singular(
        self, stand_ins, image_exists, capsys
    ):
        """One skip is an entry, not entries."""
        stand_ins.add_docker(_lines(_IVY_SERVICE) + b"5\n")
        IvyExecutor(target="auto").resolve_target()
        assert "skipped 1 unreadable entry of" in capsys.readouterr().err

    def test_a_bad_entry_of_an_array_line_is_named_by_line_and_entry(
        self, stand_ins, image_exists, capsys
    ):
        """An array on a line of its own is read as its entries."""
        stand_ins.add_docker(json.dumps([_IVY_SERVICE, 1]).encode() + b"\nnot json\n")
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.COMPOSE
        warning = capsys.readouterr().err
        assert "skipped 2 unreadable entries of" in warning
        assert "first: line 1, entry 2 is int, not an object" in warning

    def test_an_array_line_is_read_one_level_deep(
        self, stand_ins, image_exists, capsys
    ):
        """An array inside an array line is no entry, whatever it holds."""
        stand_ins.add_ivyc()
        stand_ins.add_docker(json.dumps([[_IVY_SERVICE]]).encode() + b"\nnot json\n")
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.HOST
        warning = capsys.readouterr().err
        assert "skipped 2 unreadable entries of" in warning
        assert "first: line 1, entry 1 is list, not an object" in warning

    def test_a_line_break_character_inside_an_entry_does_not_cut_it(
        self, stand_ins, image_exists, capsys
    ):
        """Lines end at a newline only, so U+0085 in a label is read as text."""
        labelled = {**_IVY_SERVICE, "Labels": "a=\u0085b"}
        output = json.dumps(labelled, ensure_ascii=False) + "\nnot json\n"
        stand_ins.add_docker(output.encode())
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.COMPOSE
        warning = capsys.readouterr().err
        assert "skipped 1 unreadable entry of" in warning
        assert "first: line 2 is not JSON" in warning

    @pytest.mark.parametrize(
        "ps_output",
        [json.dumps([_IVY_SERVICE]).encode(), _lines(_IVY_SERVICE, _OTHER_SERVICE)],
        ids=["array", "one-object-per-line"],
    )
    def test_a_byte_order_mark_before_the_output_is_passed_over(
        self, stand_ins, image_exists, ps_output, capsys
    ):
        """A leading UTF-8 byte order mark hides no service."""
        stand_ins.add_docker(b"\xef\xbb\xbf" + ps_output)
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.COMPOSE
        assert capsys.readouterr() == ("", "")

    def test_only_one_byte_order_mark_is_passed_over(
        self, stand_ins, image_exists, capsys
    ):
        """A second mark is part of the text, so its line is skipped and named."""
        stand_ins.add_ivyc()
        stand_ins.add_docker(b"\xef\xbb\xbf" * 2 + _lines(_IVY_SERVICE))
        assert IvyExecutor(target="auto").resolve_target() == ExecutionTarget.HOST
        warning = capsys.readouterr().err
        assert "skipped 1 unreadable entry of" in warning
        assert "first: line 1 is not JSON" in warning
