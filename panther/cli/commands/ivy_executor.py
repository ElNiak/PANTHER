"""Execution layer for panther ivy CLI commands.

Manages Docker, host, and Docker Compose execution of ivy compilation
and test commands.
"""

import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from contextlib import nullcontext
from dataclasses import replace
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import IO, Dict, List, Optional, Sequence, Set, Tuple

import click

from panther.cli.core.base import result_on_stdout
from panther.core.utils.file_utils import spell_as_listed
from panther.plugins.services.testers import panther_ivy
from panther.plugins.services.testers.panther_ivy.api.types import (
    CommandResult,
    CompileResult,
    ExecutionResult,
    TestRunResult,
)
from panther.plugins.services.testers.panther_ivy.config_schema import (
    DEFAULT_ENVIRONMENT_VARIABLES,
)

DOCKER_IMAGE_BASE = "panther_ivy"
CONTAINER_BASE_PATH = "/opt/panther_ivy/protocol-testing"
PROTOCOL_TESTING_DIR = "protocol-testing"

# Ivy's library for language version 1.7, that of every shipped model, below the
# folder of the ivy package. The tester's image is built without it. A compile in
# Docker mounts this computer's copy at a place of its own, where Ivy does not look.
LIBRARY_DIR = "include/1.7"
CONTAINER_LIBRARY_PATH = "/opt/library-of-this-computer"

# The first line of a model for which Ivy can take that library: Ivy takes the one of
# the model's own language version, or of the next version that it has.
_LANGUAGE_UP_TO_1_7 = re.compile(r"#lang ivy\s*1\.([0-7])")

# The model's C++ includes its header by this name, for which ivyc gives the C++
# compiler the value of the environment variable.
MODEL_FOLDER_VARIABLE = "PANTHER_IVY_BASE_DIR"

# Shell command that makes a folder in a container for one compile and goes there.
# The trap removes the folder when the shell ends, also after a failure, SIGTERM,
# SIGHUP or SIGINT; SIGQUIT and SIGKILL leave it.
_ENTER_TEMPORARY_FOLDER = (
    'model=$(mktemp -d) && trap \'rm -rf "$model"\' EXIT && cd "$model"'
)

# Shell command that asks the container's Python for the folder of its Ivy.
_ASK_PYTHON_FOR_IVY = "ivy_dir=\"$(python -c 'import ivy; print(ivy.__path__[0])')\""

# Shell command that goes to the folder in which ivyc runs in Docker. An image that
# has the library compiles in it, as an experiment does. Its place, which the host
# cannot know, is the folder below PYTHON_IVY_DIR, which PANTHER sets for its Ivy
# testers, when it is there; else the one in the ivy package that the image's Python
# imports. An image without the library compiles in a temporary folder. The command
# fails when Python finds no Ivy.
_ENTER_COMPILE_FOLDER_OF_THE_IMAGE = (
    'ivy_dir="$PYTHON_IVY_DIR/ivy"; '
    f'if [ ! -d "$ivy_dir/{LIBRARY_DIR}" ]; then {_ASK_PYTHON_FOR_IVY}; fi && '
    f'if [ -d "$ivy_dir/{LIBRARY_DIR}" ]; then cd "$ivy_dir/{LIBRARY_DIR}"; '
    f"else {_ENTER_TEMPORARY_FOLDER}; fi"
)

# Shell command that also unpacks this computer's model there, from the standard
# input, in a Compose service.
# The model's C++ includes its header by the path PANTHER_IVY_BASE_DIR, which here
# is set for the compile alone; PWD holds no "//", which C++ reads as a comment.
_ENTER_MODEL_OF_THIS_COMPUTER = (
    f'{_ENTER_TEMPORARY_FOLDER} && export {MODEL_FOLDER_VARIABLE}="$PWD" && tar -xf -'
)

# The folder of the archive that holds this computer's copy of the library.
_LIBRARY_IN_ARCHIVE = "library-of-this-computer"


def _join_commands(commands: List[str]) -> str:
    """Join shell commands into one line that stops at the first that fails.

    Each of several commands is a group of its own, so an ``|| true`` in one
    does not hide the failure of another. The group is closed on a new line, so
    a command may end in a comment or an ``&``. A command must not be empty,
    hold only a comment, or end in a backslash: the shell then refuses the whole
    line.

    The only command of a list is returned as it is. Most shells then give it
    their own place, and the exit status is its own. In a group, a shell stays
    its parent and reports on stderr the signal it dies by; the sh of Debian and
    Ubuntu does so for a single command too.

    Args:
        commands: The commands, in the order they must run.

    Returns:
        The shell line; its exit status is that of the command that failed, or
        of the last one.
    """
    if len(commands) == 1:
        return commands[0]
    return " && ".join(f"{{ {command}\n}}" for command in commands)


def _container_command(commands: List[str]) -> List[str]:
    """Return the program and arguments that run shell commands in a container.

    The tester's image keeps ivyc in a folder that its PATH does not name. An
    experiment's script adds ADDITIONAL_PATH behind PATH, and so does this, with
    the value that the container has, else the one PANTHER gives its Ivy testers.

    The commands run in a second shell that takes the place of the first, so a
    single command still has no shell as its parent; see ``_join_commands``.

    Args:
        commands: The commands, in the order they must run.

    Returns:
        The words that follow the image or the service.
    """
    path = DEFAULT_ENVIRONMENT_VARIABLES["ADDITIONAL_PATH"]
    script = f'export PATH="$PATH:${{ADDITIONAL_PATH:-{path}}}"; exec bash -c "$1"'
    return ["bash", "-c", script, "bash", _join_commands(commands)]


def _copy_ivy_files_command(selection: str, include_dir: str) -> str:
    """Return the command that copies the ``.ivy`` files of a folder.

    find ends with 0 when a command of its ``-exec ... ';'`` fails, so it prints
    the name of each file that cp could not copy, and a name printed is a
    failure. This holds for every find.

    Args:
        selection: The folder to look in, and what find leaves out there.
        include_dir: The folder to copy to, as the shell sees it.

    Returns:
        The command. It fails when a copy fails, whose message cp writes, or when
        find does.
    """
    return (
        f"failed=$(find {selection} -type f -name '*.ivy' "
        f'! -exec cp -f {{}} "{include_dir}/" \';\' -print) && [ -z "$failed" ]'
    )


def _keep_source_of_failed_compile(commands: List[str]) -> List[str]:
    """Let the source that ivyc generated reach ``build/`` when ivyc fails.

    ivyc writes the C++ files before it calls the C++ compiler, whose errors
    point into them. The binary is not copied then: one that is there is older.

    Args:
        commands: The commands of the compile phase, as
            ``generate_compile_commands`` orders them: ivyc, the copy of the
            binary, then the copies of the generated source.

    Returns:
        The commands. After a failed ivyc, the first one now runs the copies of
        the source and ends the shell with ivyc's exit status.
    """
    source_copies = commands[2:]
    if not source_copies:
        return commands
    on_failure = "\n".join(["ivyc_status=$?", *source_copies, "exit $ivyc_status"])
    return [f"{{ {commands[0]}\n}} || {{ {on_failure}\n}}", *commands[1:]]


def _protocol_testing_root(path: Path) -> Optional[Path]:
    """Return the folder of ``path`` that holds the protocol models.

    It is the first folder named ``protocol-testing``; when there is none, the
    first whose name ends with it, as in ``my-protocol-testing``. A name that
    only starts with it or holds it, as ``protocol-testing-v2``, is no match.

    Args:
        path: The path to look in, relative or absolute.

    Returns:
        The path down to that folder, or None when no part of it matches.
    """
    parts = path.parts
    exact = [part == PROTOCOL_TESTING_DIR for part in parts]
    ending = [part.endswith(PROTOCOL_TESTING_DIR) for part in parts]
    for matches in (exact, ending):
        if any(matches):
            return Path(*parts[: matches.index(True) + 1])
    return None


def protocol_of_the_models(
    protocol: Optional[str], ivy_file: Optional[Path] = None
) -> Optional[str]:
    """Spell a protocol's name as the folder of its model does.

    Args:
        protocol: The name that ``--protocol`` gives, in any letter case, or None.
        ivy_file: The test's file; the models lie beside its own. Without one, or
            when it lies in no folder of models, they are the submodule's.

    Returns:
        The folder's name, or ``protocol`` itself when no folder has that name.
    """
    if not protocol:
        return protocol
    root = _protocol_testing_root(ivy_file.absolute()) if ivy_file else None
    if root is None:
        root = Path(panther_ivy.__file__).resolve().parent / PROTOCOL_TESTING_DIR
    try:
        return spell_as_listed(protocol, sorted(path.name for path in root.iterdir()))
    except OSError:
        return protocol


def _model_roots(tests: Path) -> List[Path]:
    """Return the folders whose files a test's model is made of.

    Args:
        tests: The ``<protocol>_tests`` folder that holds the test.

    Returns:
        The model's root. For a protocol of the attack model, below
        ``apt_protocols``, whose modules it includes, the root of the attack model
        comes before it.
    """
    model = tests.parent
    if model.parent.name == "apt_protocols":
        return [model.parent.parent, model]
    return [model]


def _library_folders(ivy_file: Path) -> Optional[str]:
    """Return which folders of an Ivy serve a model that 1.7's library serves too.

    Args:
        ivy_file: The model's test, whose first line names its language version.

    Returns:
        A shell pattern for the folders of the model's own version up to 1.7, below
        the folder of the ivy package; None when the model is written for a later
        version or names none, or when the file cannot be read.
    """
    try:
        with ivy_file.open(encoding="utf-8", errors="replace") as text:
            version = _LANGUAGE_UP_TO_1_7.fullmatch(text.readline().strip())
    except OSError:
        return None
    return f"include/1.[{version[1]}-7]" if version else None


def _add_library_command(library: str, folders: str) -> str:
    """Return the command that puts Ivy's library beside the model, if it is missing.

    Without it, Ivy would read the library of a later language version.

    Args:
        library: Where this computer's copy lies, as the container's shell sees it.
        folders: The pattern that ``_library_folders`` gives.

    Returns:
        The command. It copies nothing when the Ivy in ``$ivy_dir`` has a library
        for the model, when ``$ivy_dir`` is empty, so that this is not known, or when
        there is no copy, as when the model holds every name of it.
    """
    return (
        f'[ ! -d {library} ] || [ -z "$ivy_dir" ] || '
        f'ls -d "$ivy_dir"/{folders} >/dev/null 2>&1 || cp {library}/* .'
    )


def _tester_dockerfile() -> Path:
    """Return the Dockerfile of the panther_ivy submodule.

    Returns:
        The first of the places it may lie in that holds one, else the first place.
    """
    submodule_dir = Path(panther_ivy.__file__).parent
    dockerfile = submodule_dir / "Dockerfile"
    if not dockerfile.exists():
        for candidate in [
            submodule_dir / "docker" / "Dockerfile",
            submodule_dir.parent / "Dockerfile",
        ]:
            if candidate.exists():
                return candidate
    return dockerfile


def _library_of_this_computer() -> Optional[Path]:
    """Return this computer's copy of Ivy's library for language version 1.7.

    Returns:
        The folder in the panther_ivy submodule, which an experiment mounts too, or
        None when it is not there.
    """
    library = Path(panther_ivy.__file__).resolve().parent / "ivy" / LIBRARY_DIR
    return library if library.is_dir() else None


def _files_below(folder: Path) -> List[Path]:
    """Return the files below a folder at any depth, in the order of their paths.

    Args:
        folder: The folder to look in.

    Returns:
        The files. A link is left out, and no link to a folder is followed, as
        ``find -type f`` does it.

    Raises:
        OSError: If a folder cannot be read, which ``Path.rglob`` would hide.
    """

    def refuse(error: OSError) -> None:
        raise error

    files = [
        Path(parent, name)
        for parent, _, names in os.walk(folder, onerror=refuse)
        for name in names
    ]
    return sorted(file for file in files if file.is_file() and not file.is_symlink())


def _tests_folder(ivy_file: Path) -> Optional[Path]:
    """Return the ``<protocol>_tests`` folder that holds ``ivy_file``.

    Args:
        ivy_file: The Ivy file's absolute path.

    Returns:
        The nearest such folder below a folder named ``<protocol>``, which is the
        model's root, or None when there is none.
    """
    for folder in ivy_file.parents:
        if folder.name and folder.name == f"{folder.parent.name}_tests":
            return folder
    return None


def _compose_ps_entries(stdout: str) -> Tuple[List[dict], List[str]]:
    """Parse the output of ``docker compose ps --format json``.

    Both forms are accepted: one JSON array of services, or one JSON object
    per service, each on its own line. The whole text is read as JSON first,
    so an array spread over several lines still parses; one object becomes a
    list of one. A byte order mark before the text is passed over. Only a
    newline ends a line, and a line that is itself a JSON array is read as its
    entries.

    When the text cannot be read as a whole, each line is read on its own. A
    line that cannot be read is skipped as one entry: it is not JSON, it is
    nested too deeply, or it holds an integer too long for Python to convert.
    Every other line is still read. An array on one line that holds such a
    value is lost whole, and one spread over several lines is read only where a
    line is JSON by itself.

    An entry that is not a JSON object, or whose ``Service`` is not text, is
    skipped too. An object with no ``Service`` is kept.

    Args:
        stdout: The command's standard output.

    Returns:
        The entries kept, in the order Compose printed them, and one
        description per entry or line skipped, in the same order.

    Raises:
        ValueError: If the text is empty or holds only blank lines, or if it
            is a bare JSON ``null``.
        TypeError: If ``stdout`` is not a ``str`` (for example None).
    """
    if not isinstance(stdout, str):
        raise TypeError(f"the output is {type(stdout).__name__}, not text")
    text = stdout.removeprefix("\ufeff")
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        lines = [
            (number, line)
            for number, line in enumerate(text.split("\n"), start=1)
            if line.strip()
        ]
        if not lines:
            raise
        candidates = []
        for number, line in lines:
            try:
                value = json.loads(line)
            except (ValueError, RecursionError) as exc:
                candidates.append((f"line {number}", None, exc))
                continue
            if isinstance(value, list):
                candidates.extend(
                    (f"line {number}, entry {position}", item, None)
                    for position, item in enumerate(value, start=1)
                )
            else:
                candidates.append((f"line {number}", value, None))
    else:
        if parsed is None:
            raise ValueError("the output is a bare null")
        items = parsed if isinstance(parsed, list) else [parsed]
        candidates = [
            (f"entry {number}", item, None)
            for number, item in enumerate(items, start=1)
        ]

    entries: List[dict] = []
    skipped: List[str] = []
    for where, entry, error in candidates:
        if isinstance(error, RecursionError):
            skipped.append(f"{where} is nested too deeply: {error}")
        elif error is not None:
            skipped.append(f"{where} is not JSON: {error}")
        elif not isinstance(entry, dict):
            skipped.append(f"{where} is {type(entry).__name__}, not an object")
        elif not isinstance(name := entry.get("Service", ""), str):
            skipped.append(f"{where} has a {type(name).__name__} Service, not text")
        else:
            entries.append(entry)
    return entries, skipped


class ExecutionTarget(Enum):
    """Supported execution targets for Ivy commands."""

    DOCKER = "docker"
    HOST = "host"
    COMPOSE = "compose"


class IvyExecutor:
    """Executes CommandResult objects in Docker, Compose, or on host."""

    def __init__(self, target: str = "auto"):
        """Initialize executor with the given target preference."""
        self._target_preference = target
        self._resolved_target: Optional[ExecutionTarget] = None
        self._ivy_file: Optional[Path] = None
        self._docker_image: Optional[str] = None
        self._docker_answers = True
        #: What the docker command is started with; None for this process's own.
        self._docker_environment: Optional[Dict[str, str]] = None
        self._compose_service: Optional[str] = None
        self._missing_folders: Set[str] = set()
        #: The phase at which ``execute_compile`` last failed: "setup" or
        #: "compile", or None when both ended with 0.
        self.failed_phase: Optional[str] = None

    def resolve_target(self) -> ExecutionTarget:
        """Resolve execution target based on preference and availability.

        With the ``auto`` preference, a Compose service that was asked for is
        tried first, and used when it is running; when it is not, one warning
        on stderr names it and it is dropped. Then come the Docker image
        ``panther_ivy:latest``, a Compose service with "ivy" in its name, ivyc on
        the host, and the image that ``panther ivy build`` made.
        The Compose service found is kept, so every phase runs in it, and once
        a target is found ``docker compose ps`` is not run again.

        Returns:
            The target, which later calls return again.

        Raises:
            RuntimeError: If ``auto`` finds none of them.
        """
        if self._resolved_target:
            return self._resolved_target

        if self._target_preference == "docker":
            self._resolved_target = ExecutionTarget.DOCKER
            return self._resolved_target

        if self._target_preference == "host":
            self._resolved_target = ExecutionTarget.HOST
            return self._resolved_target

        if self._target_preference == "compose":
            self._resolved_target = ExecutionTarget.COMPOSE
            return self._resolved_target

        # Auto-detect: check a Compose service asked for by name first, then the
        # Docker image that a user has named, then a Compose service with "ivy" in
        # its name, then host. The image of 'panther ivy build' comes last, so that
        # it takes the place of no target that is found without it.
        services = None
        if self._compose_service:
            services, _ = self._list_compose_services()
            if self._is_running(self._compose_service, services):
                self._resolved_target = ExecutionTarget.COMPOSE
                return self._resolved_target
            # stderr, not a logger: with --output raw, the console log handler
            # writes to stdout, where the result of `panther ivy` goes.
            click.echo(
                "warning: found no running Compose service named "
                f"'{self._compose_service}'; ignoring --compose-service",
                err=True,
            )
            self._compose_service = None

        if self._docker_image_exists():
            self._docker_image = f"{DOCKER_IMAGE_BASE}:latest"
            self._resolved_target = ExecutionTarget.DOCKER
            return self._resolved_target

        if services is None:
            services, _ = self._list_compose_services()
        self._compose_service = self._first_ivy_service(services)
        if self._compose_service:
            self._resolved_target = ExecutionTarget.COMPOSE
            return self._resolved_target

        if shutil.which("ivyc"):
            self._resolved_target = ExecutionTarget.HOST
            return self._resolved_target

        if self._docker_answers and self._docker_image_exists(
            built := self._name_of_built_image()
        ):
            self._docker_image = built
            self._resolved_target = ExecutionTarget.DOCKER
            return self._resolved_target

        raise RuntimeError(
            "No execution target available. "
            "Either build the panther_ivy Docker image with 'panther ivy build', "
            "start a Docker Compose stack with an ivy service, "
            "or install ivyc locally."
        )

    def _docker_image_exists(self, image: Optional[str] = None) -> bool:
        """Check if a Docker image exists locally."""
        img = image or f"{DOCKER_IMAGE_BASE}:latest"
        try:
            from panther.core.docker_builder import DockerBuilder

            builder = DockerBuilder.get_instance()
            return builder.image_exists(img)
        except Exception as exc:
            # stderr, not a logger: with --output raw, the console log handler
            # writes to stdout, where the result of `panther ivy` goes.
            click.echo(f"warning: could not check Docker image {img}: {exc}", err=True)
            self._docker_answers = False
            return False

    @staticmethod
    def _name_of_built_image() -> str:
        """Return the name that ``panther ivy build`` gives its image.

        It ends in the platform that PANTHER's builder builds for, as in
        ``panther_ivy:latest-linux-amd64``, so the builder is asked for it.
        """
        from panther.core.docker_builder import DockerBuilder

        builder = DockerBuilder.get_instance()
        return builder.generate_image_tag(
            impl_name=DOCKER_IMAGE_BASE,
            version="",
            tag_version="latest",
            target_platform=builder.get_effective_build_platform(_tester_dockerfile()),
        )

    def _find_image_of_the_users_docker(self) -> str:
        """Return the image in which ``--target docker`` runs.

        The docker command looks for it, as the user has set it up. PANTHER's builder
        gives a name and no more: once it is made, DOCKER_HOST names a server, and
        the docker command would then pass over the user's context. So the commands
        after it are started with what was there before.

        Returns:
            The image that a user has named ``panther_ivy:latest``, else the one that
            ``panther ivy build`` made. With neither it is the first name, and Docker
            then says that it is missing.
        """
        named = f"{DOCKER_IMAGE_BASE}:latest"
        if self._docker_has(named):
            return named
        self._docker_environment = os.environ.copy()
        built = self._name_of_built_image()
        return built if self._docker_has(built) else named

    def _docker_has(self, image: str) -> bool:
        """Tell whether the docker command finds an image of this name."""
        look = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", image],
            capture_output=True,
            text=True,
            env=self._docker_environment,
        )
        return look.returncode == 0

    def ensure_docker_image(self, build_mode: str = "", force: bool = False) -> str:
        """Build or find existing panther_ivy Docker image.

        Returns:
            str: The image's name and tag: the ones asked for when it is there, else the
            name that the builder gave the image it built.
        """
        tag = build_mode if build_mode else "latest"
        image = f"{DOCKER_IMAGE_BASE}:{tag}"

        if not force and self._docker_image_exists(image):
            self._docker_image = image
            return image

        dockerfile = _tester_dockerfile()

        # Use DockerBuilder instead of raw subprocess
        from panther.core.docker_builder import DockerBuilder

        builder = DockerBuilder.get_instance()

        build_args_config = {}
        if build_mode:
            build_args_config["BUILD_MODE"] = build_mode

        # The build's log lines go to stderr: with --output raw, the console log
        # handler writes to stdout, where the result of `panther ivy` goes.
        with result_on_stdout(True):
            result_tag = builder.build_image(
                impl_name="panther_ivy",
                version="",
                dockerfile_path=dockerfile,
                context_path=Path(panther_ivy.__file__).parent,
                config={"dependencies": build_args_config, "commit": "master"},
                tag_version=tag,
            )

        if not result_tag:
            raise RuntimeError("Docker build failed for panther_ivy")

        self._docker_image = result_tag
        return result_tag

    def _compute_volume_mounts(self, ivy_file: Path) -> Dict[str, str]:
        """Compute Docker volume mounts to map host paths into container.

        Returns:
            Dict mapping host_path -> container_path.
        """
        # Docker takes a relative path for the name of a volume, or refuses it
        ivy_path = ivy_file.resolve()

        # Find protocol-testing root in path
        host_root = _protocol_testing_root(ivy_path)
        if host_root is not None:
            return {str(host_root): CONTAINER_BASE_PATH}

        # Fallback: mount the ivy file's grandparent
        return {str(ivy_path.parent.parent): CONTAINER_BASE_PATH}

    def _host_to_container_path(self, host_path: Path) -> str:
        """Translate a host path to its path inside the container.

        The path maps through the mount ``_compute_volume_mounts`` gives the
        current Ivy file. With no Ivy file, it maps below its own
        ``protocol-testing`` folder. A path no mount holds is returned
        unchanged.
        """
        mounts = {}
        if self._ivy_file is not None:
            mounts = self._compute_volume_mounts(self._ivy_file.resolve())
        elif (own_root := _protocol_testing_root(host_path)) is not None:
            mounts = {str(own_root): CONTAINER_BASE_PATH}
        for host_root, container_root in mounts.items():
            try:
                relative_path = Path(host_path).relative_to(host_root)
            except ValueError:
                continue
            return str(PurePosixPath(container_root) / relative_path)
        return str(host_path)

    def _model_copy_commands(self, include_dir: str) -> List[str]:
        """Return the commands that copy the mounted model into ``include_dir``.

        They mirror the PANTHER pipeline's two copy steps: every ``.ivy`` file
        of the model outside its ``<protocol>_tests/`` folder, then every
        ``.ivy`` file of the Ivy file's own folder. The model root is the
        folder that holds ``<protocol>_tests/`` above the Ivy file; when there
        is none, or the mount does not hold it, only the second step runs. The
        rest of the attack model is copied before a protocol of it.

        A command before them names the model root for the compiler, which looks for
        the model's C++ header there. A value that the user's image has stays.

        Args:
            include_dir: The folder ivyc runs from, as the container's shell sees it.

        Returns:
            The shell commands, in the order they must run.
        """
        ivy_file = self._ivy_file.resolve()
        commands = []
        if (folder := _tests_folder(ivy_file)) is not None:
            *attack_model, model_root = [
                self._host_to_container_path(root) for root in _model_roots(folder)
            ]
            tests_dir = self._host_to_container_path(folder)
            # An unmapped path comes back as the host path, which is not
            # under the container's base path.
            if model_root.startswith(CONTAINER_BASE_PATH):
                commands.append(
                    f'[ -n "${MODEL_FOLDER_VARIABLE}" ] || '
                    f"export {MODEL_FOLDER_VARIABLE}='{model_root}'"
                )
                commands += [
                    _copy_ivy_files_command(
                        f"'{root}' -type d \\( -name build -o -name '*_tests' \\) "
                        "-prune -o",
                        include_dir,
                    )
                    for root in attack_model
                    if root.startswith(CONTAINER_BASE_PATH)
                ]
                commands.append(
                    _copy_ivy_files_command(
                        f"'{model_root}' -path '{tests_dir}' -prune -o", include_dir
                    )
                )
        test_subdir = self._host_to_container_path(ivy_file.parent)
        commands.append(_copy_ivy_files_command(f"'{test_subdir}'", include_dir))
        return commands

    def _model_archive(self, library: Optional[Path]) -> IO[bytes]:
        """Pack this computer's model, for one ``tar -xf -`` in a Compose service.

        A Compose service does not see this computer's files, so they go to it
        with the command. The ``.ivy`` files lie side by side in the archive: the
        model without its tests, and the test's own folder, whose file is taken
        when both hold a name. A C++ header keeps the name of its folder, as in
        ``quic_utils/quic_ser_deser.h``, because the model includes it so. A
        protocol of the attack model, below ``apt_protocols``, also gets the rest
        of the attack model, whose modules it includes.

        Ivy's library is packed too, in a folder of its own, for a service whose Ivy
        has none. A name that the model holds is left out there: ivyc looks beside
        the model before it looks in its library.

        Args:
            library: This computer's copy of the library, or None to pack none.

        Returns:
            The archive, open for reading; closing it deletes it.

        Raises:
            OSError: If a file or a folder cannot be read.
        """
        ivy_file = self._ivy_file.resolve()
        packed: Dict[str, Path] = {}
        if (tests := _tests_folder(ivy_file)) is not None:
            for root in _model_roots(tests):
                for file in _files_below(root):
                    folders = file.relative_to(root).parts[:-1]
                    # build/ holds what a compile made, and ivyc would write there
                    if any(
                        name == "build" or name.endswith("_tests") for name in folders
                    ):
                        continue
                    if file.suffix == ".ivy":
                        packed[file.name] = file
                    elif file.suffix == ".h":
                        packed[f"{file.parent.name}/{file.name}"] = file
        for file in _files_below(ivy_file.parent):
            if file.suffix == ".ivy":
                packed[file.name] = file
        if library is not None:
            for file in _files_below(library):
                if file.name not in packed:
                    packed[f"{_LIBRARY_IN_ARCHIVE}/{file.name}"] = file

        archive = tempfile.TemporaryFile()
        try:
            with tarfile.open(fileobj=archive, mode="w") as tar:
                for name, file in packed.items():
                    with file.open("rb") as content:
                        # No owner of this computer: the container has its own
                        entry = tarfile.TarInfo(name)
                        status = os.fstat(content.fileno())
                        entry.size = status.st_size
                        entry.mtime = int(status.st_mtime)
                        tar.addfile(entry, content)
        except OSError:
            archive.close()
            raise
        archive.seek(0)
        return archive

    def get_base_path(self) -> str:
        """Return the correct protocol-testing base path for the resolved target.

        - Docker/Compose: container path /opt/panther_ivy/protocol-testing
        - Host: auto-detect from panther_ivy submodule location
        """
        target = self.resolve_target()

        if target == ExecutionTarget.HOST:
            submodule_root = Path(panther_ivy.__file__).resolve().parent
            host_path = submodule_root / "protocol-testing"
            return str(host_path)

        # Docker and Compose both run inside the container
        return CONTAINER_BASE_PATH

    def execute(
        self,
        cmd: CommandResult,
        stdin: Optional[IO[bytes]] = None,
        volumes: Sequence[str] = (),
    ) -> ExecutionResult:
        """Execute a CommandResult in the resolved target environment.

        Args:
            cmd: The commands, their environment and their working folder.
            stdin: A file that a Compose service's commands read as their
                standard input. The other targets do not take one.
            volumes: What Docker mounts besides the model, in the form of its
                ``-v`` option. The other targets mount nothing.

        Returns:
            The commands' exit status and output.
        """
        target = self.resolve_target()

        if target == ExecutionTarget.HOST:
            return self._execute_host(cmd)
        if target == ExecutionTarget.COMPOSE:
            return self._execute_compose(cmd, stdin)
        return self._execute_docker(cmd, volumes)

    def _execute_host(self, cmd: CommandResult) -> ExecutionResult:
        """Execute commands directly on host.

        When there is no folder at the command's working path, the command runs
        in the current folder. If the folder is still missing afterwards, one
        line on stderr names it, once for each folder; a command that makes the
        folder itself, as the setup phase does, gets no warning. The line comes
        too when the command is interrupted or its output cannot be decoded.
        """
        env = os.environ.copy()
        env.update(cmd.environment)

        working_dir = cmd.working_dir if os.path.isdir(cmd.working_dir) else None
        full_cmd = _join_commands(cmd.commands)
        try:
            result = subprocess.run(
                full_cmd,
                shell=True,
                capture_output=True,
                text=True,
                cwd=working_dir,
                env=env,
            )
        finally:
            if (
                working_dir is None
                and cmd.working_dir not in self._missing_folders
                and not os.path.isdir(cmd.working_dir)
            ):
                self._missing_folders.add(cmd.working_dir)
                # stderr, not the result: `panther ivy` parses the result's stderr.
                click.echo(
                    f"warning: there is no folder '{cmd.working_dir}' to run in; "
                    "ran in the current folder",
                    err=True,
                )
        return ExecutionResult(
            exit_code=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            target="host",
        )

    def _execute_docker(
        self, cmd: CommandResult, volumes: Sequence[str] = ()
    ) -> ExecutionResult:
        """Execute commands inside a Docker container.

        ``_find_image_of_the_users_docker`` names the image, unless ``auto`` or a
        build has done so.
        """
        if self._docker_image is None:
            self._docker_image = self._find_image_of_the_users_docker()

        # Build docker run command
        docker_cmd = ["docker", "run", "--rm"]

        # Add volume mounts
        if self._ivy_file:
            mounts = self._compute_volume_mounts(self._ivy_file)
            for host_path, container_path in mounts.items():
                docker_cmd.extend(["-v", f"{host_path}:{container_path}"])
        for volume in volumes:
            docker_cmd.extend(["-v", volume])

        # Add environment variables
        for key, value in cmd.environment.items():
            docker_cmd.extend(["-e", f"{key}={value}"])

        # Set working directory; the compile phase names none and finds its own
        if cmd.working_dir:
            docker_cmd.extend(["-w", cmd.working_dir])

        # Image and command
        docker_cmd.extend([self._docker_image, *_container_command(cmd.commands)])

        result = subprocess.run(
            docker_cmd,
            capture_output=True,
            text=True,
            env=self._docker_environment,
        )
        return ExecutionResult(
            exit_code=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            target="docker",
        )

    def _execute_compose(
        self, cmd: CommandResult, stdin: Optional[IO[bytes]] = None
    ) -> ExecutionResult:
        """Execute commands inside a running Docker Compose service."""
        if not self._compose_service:
            self._compose_service = self._find_compose_service()
        service = self._compose_service

        docker_cmd = ["docker", "compose", "exec", "-T"]

        # Add environment variables
        for key, value in cmd.environment.items():
            docker_cmd.extend(["-e", f"{key}={value}"])

        # Set working directory; the compile phase names none and finds its own
        if cmd.working_dir:
            docker_cmd.extend(["-w", cmd.working_dir])

        # Service name and command
        docker_cmd.extend([service, *_container_command(cmd.commands)])

        result = subprocess.run(
            docker_cmd,
            stdin=stdin,
            capture_output=True,
            text=True,
        )
        return ExecutionResult(
            exit_code=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            target="compose",
        )

    def _find_compose_service(self) -> str:
        """Find a Docker Compose service with 'ivy' in its name.

        Returns:
            The name of the first such service, in the order Compose printed
            them.

        Raises:
            RuntimeError: If no ivy service is found: the error
                ``_list_compose_services`` gives with the services.
        """
        services, error = self._list_compose_services()
        found = self._first_ivy_service(services)
        if found is None:
            raise error
        return found

    @staticmethod
    def _first_ivy_service(services: List[dict]) -> Optional[str]:
        """Return the first service name that holds "ivy", or None.

        The service's ``State`` is not looked at.
        """
        names = [service.get("Service", "") for service in services]
        return next((name for name in names if "ivy" in name.lower()), None)

    @staticmethod
    def _is_running(name: str, services: List[dict]) -> bool:
        """Tell whether one of ``services`` is named ``name`` and is running.

        An entry with no ``State`` counts as running; one whose ``State`` is
        anything but "running" does not.
        """
        return any(
            service.get("Service") == name
            and service.get("State", "running") == "running"
            for service in services
        )

    def _list_compose_services(self) -> Tuple[List[dict], RuntimeError]:
        """Run ``docker compose ps`` once and read the services it lists.

        Its output is read in either form that ``_compose_ps_entries`` accepts.
        An entry or a line it skips does not end the lookup: the others are still
        read. An array that cannot be read whole can lose its entries, as that
        function says. Bytes the host's encoding cannot decode are replaced
        with U+FFFD, and the output is read with them.

        Each of these writes one warning line on stderr: a command that cannot
        be run or that times out; entries skipped, with how many and what was
        wrong with the first; and U+FFFD in the output. A command that exits
        with an error is silent, and so is output that is empty, blank or a
        bare ``null``.

        Returns:
            The services' entries, in the order Compose printed them, and the
            error to raise when none of them is the one looked for. When the
            command could not be run, or entries were skipped, the error names
            the cause; when the output was read, it ends with the
            ``--compose-service`` hint.
        """
        no_service = "No running ivy service found in Docker Compose"
        try:
            result = subprocess.run(
                ["docker", "compose", "ps", "--format", "json"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            cause = f"could not run 'docker compose ps': {exc}"
            # stderr, not a logger: with --output raw, the console log handler
            # writes to stdout, where the result of `panther ivy` goes.
            click.echo(f"warning: {cause}", err=True)
            error = RuntimeError(f"{no_service} ({cause})")
            error.__cause__ = exc
            return [], error
        if result.returncode != 0:
            return [], RuntimeError(no_service)

        try:
            entries, skipped = _compose_ps_entries(result.stdout)
        except (ValueError, TypeError) as exc:
            # Blank output, a bare null, or output that is no text: no service.
            error = RuntimeError(no_service)
            error.__cause__ = exc
            return [], error

        cause = ""
        if skipped:
            noun = "entry" if len(skipped) == 1 else "entries"
            cause = (
                f"skipped {len(skipped)} unreadable {noun} of the "
                f"'docker compose ps' output; first: {skipped[0]}"
            )
            # stderr, not a logger: with --output raw, the console log handler
            # writes to stdout, where the result of `panther ivy` goes.
            click.echo(f"warning: {cause}", err=True)
        if "\ufffd" in result.stdout:
            click.echo(
                "warning: the 'docker compose ps' output holds U+FFFD, which "
                "stands for bytes that could not be decoded",
                err=True,
            )

        details = f" ({cause})" if cause else ""
        return entries, RuntimeError(
            f"{no_service}{details}. "
            "Use --compose-service to specify the service name."
        )

    def execute_compile(self, compile_result: CompileResult) -> ExecutionResult:
        """Execute setup + compile phases sequentially.

        In Docker and Compose, ivyc compiles the model files of the host, and not
        those that the container holds. The compile phase puts them into a folder of
        the container and runs there; the directory in ``compile_result`` was looked
        for on the host. In Docker, it copies the mounted files. In a Compose service,
        which goes on after the command, it unpacks them from its standard input into
        a temporary folder, which is removed when the phase ends, so the service keeps
        its own model.

        ivyc looks for a module in the folder it runs in first, and then in the
        include directory of its own package. In Docker, that directory is where it
        runs, when the image has the library for language 1.7. A container whose Ivy
        has none gets this computer's copy beside the model, which Docker then also
        compiles in a temporary folder. A model of a later language gets no copy.

        The compiler is told the model's folder, where its C++ header lies, unless
        the user has set PANTHER_IVY_BASE_DIR on the host or in the image. In a
        Compose service it is told the temporary folder in any case.

        ``failed_phase`` then names the phase that failed, if one did.

        Args:
            compile_result: The setup and compile commands to run.

        Returns:
            The setup phase's result if it failed, else the compile phase's.
        """
        # Run setup
        self.failed_phase = None
        setup_result = self.execute(compile_result.setup_commands)
        if setup_result.exit_code != 0:
            self.failed_phase = "setup"
            return setup_result

        # Run compilation
        compile_commands = compile_result.compile_commands
        commands = _keep_source_of_failed_compile(compile_commands.commands)
        working_dir = compile_commands.working_dir
        environment = compile_commands.environment
        volumes = []
        target = self.resolve_target()
        archive = None
        if target != ExecutionTarget.HOST:
            # Same command list: each execute() is its own `docker run --rm`.
            before = [_ENTER_COMPILE_FOLDER_OF_THE_IMAGE]
            folders = self._ivy_file and _library_folders(self._ivy_file)
            library = _library_of_this_computer() if folders else None
            if self._ivy_file is not None and target == ExecutionTarget.DOCKER:
                if library is not None:
                    volumes = [f"{library}:{CONTAINER_LIBRARY_PATH}:ro"]
                    before.append(_add_library_command(CONTAINER_LIBRARY_PATH, folders))
                before += self._model_copy_commands(".")
            elif self._ivy_file is not None:
                before = [_ENTER_MODEL_OF_THIS_COMPUTER]
                if library is not None:
                    before += [
                        # What Python says of a missing Ivy would look like the
                        # compiler's text.
                        f"{{ {_ASK_PYTHON_FOR_IVY}; }} 2>/dev/null || true",
                        _add_library_command(_LIBRARY_IN_ARCHIVE, folders),
                        f"rm -rf {_LIBRARY_IN_ARCHIVE}",
                    ]
                try:
                    archive = self._model_archive(library)
                except OSError as exc:
                    self.failed_phase = "compile"
                    return ExecutionResult(
                        exit_code=1,
                        stdout="",
                        stderr=f"could not read this computer's model: {exc}\n",
                        target=target.value,
                    )
            commands = before + commands
            working_dir = ""
        elif self._ivy_file is not None and not os.environ.get(MODEL_FOLDER_VARIABLE):
            if (tests := _tests_folder(self._ivy_file.resolve())) is not None:
                model = {MODEL_FOLDER_VARIABLE: str(tests.parent)}
                environment = {**model, **environment}
        with archive or nullcontext():
            result = self.execute(
                replace(
                    compile_commands,
                    commands=commands,
                    environment=environment,
                    working_dir=working_dir,
                ),
                stdin=archive,
                volumes=volumes,
            )
        if result.exit_code != 0:
            self.failed_phase = "compile"
        return result

    def execute_test(self, test_result: TestRunResult) -> ExecutionResult:
        """Execute compile + run phases sequentially.

        Args:
            test_result: The compile and run commands.

        Returns:
            The result of the setup or compile phase that failed, and then
            ``failed_phase`` names it and the test was not run; else the run
            phase's.
        """
        compile_exec = self.execute_compile(test_result.compile)
        if self.failed_phase is not None:
            return compile_exec

        return self.execute(test_result.run_commands)
