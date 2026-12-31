"""PANTHER follows no link that a container left in the folder of its run.

Localhost and Shadow mount the whole output folder in the container, which can so
put a link in the place of any file or folder there, at any time. The logs of the
docker commands, the runtime logs of Shadow's services and the simulator's own log
are written or read by PANTHER in that folder once the container runs. Where a link
leads out of the run, what it leads to is neither changed nor read, and one WARNING
names the link; a named pipe, whose opening would wait, is refused alike.

Docker is stood in. Each link leads to a folder that the test made beside the run.
"""

import errno
import logging
import os
import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.plugins.environments.network_environment.localhost_single_container import (  # noqa: E501
    localhost_single_container,
)
from panther.plugins.environments.network_environment.localhost_single_container.config_schema import (  # noqa: E501
    LocalhostSingleContainerConfig,
)
from panther.plugins.environments.network_environment.mixins.subprocess_executor import (  # noqa: E501
    SubprocessExecutorMixin,
)
from panther.plugins.environments.network_environment.shadow_ns import shadow_ns
from panther.plugins.environments.network_environment.shadow_ns.config_schema import (
    ShadowNSConfig,
)
from panther.plugins.environments.network_environment.shadow_ns.shadow_simulation_monitor import (  # noqa: E501
    ShadowSimulationMonitor,
)

ENVIRONMENTS = {
    "localhost": (
        localhost_single_container.LocalhostSingleContainerEnvironment,
        LocalhostSingleContainerConfig,
    ),
    "shadow": (shadow_ns.ShadowNsEnvironment, ShadowNSConfig),
}
BANNER = "=== Starting RUNTIME phase ===\n"
HOSTS = "shadow-results/shadow.data/hosts"
SECRET = "ERROR the host's own text\n"

both_environments = pytest.mark.parametrize("kind", ["localhost", "shadow"])
needs_closed_folders = pytest.mark.skipif(
    os.geteuid() == 0, reason="root enters a closed folder"
)


@pytest.fixture(autouse=True)
def nothing_waits():
    """Fail a test that waits for the other end of a named pipe."""

    def give_up(*_args):
        pytest.fail("PANTHER waits for a named pipe")

    before = signal.signal(signal.SIGALRM, give_up)
    signal.alarm(8)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


class Messages(logging.Handler):
    """Keep the messages of the records a logger hands it, by level."""

    def __init__(self):
        """Start with no message."""
        super().__init__(logging.DEBUG)
        self.by_level = {}

    def emit(self, record):
        """Keep the record's message."""
        self.by_level.setdefault(record.levelname, []).append(record.getMessage())

    def at(self, level):
        """Return the messages logged at a level."""
        return self.by_level.get(level, [])


class Run:
    """A run's output folder, the environment that uses it, and what it logs.

    Attributes:
        env: The environment, with the services ``server`` and ``client``.
        out: The run's output folder.
        outside: A folder beside the run, which nothing may read or change.
        logged: The messages the environment logged.
    """

    def __init__(self, tmp_path, kind):
        """Build the environment, and the folders its container would fill."""
        self.out = tmp_path / "experiment" / "run"
        self.outside = tmp_path / "outside"
        for folder in (self.out / "logs", self.outside):
            folder.mkdir(parents=True, exist_ok=True)
        environment, config = ENVIRONMENTS[kind]
        self.env = environment(
            config(), str(self.out), "network_environment", kind, MagicMock()
        )
        self.env.initialize(
            SimpleNamespace(name="run"), self.out, MagicMock(), GlobalConfig()
        )
        self.env.services_managers = []
        for name in ("server", "client"):
            service = MagicMock(service_name=name)
            service.get_standard_redirections.return_value = {}
            self.env.services_managers.append(service)
            if kind == "shadow":
                host = self.out / HOSTS / name
                host.mkdir(parents=True, exist_ok=True)
                for stream in ("stdout", "stderr"):
                    (host / f"prog.1000.{stream}").write_text(f"{name} {stream}\n")
        self.logged = Messages()
        # A logger that no other test and no handler of the process shares
        self.env._logger = logging.Logger("a-runs-own-files", logging.DEBUG)
        self.env.logger.addHandler(self.logged)

    def link(self, place, target="kept", text=SECRET):
        """Put a link where the container can, in the place of what is there.

        Args:
            place: The link's path below the output folder.
            target: What it leads to in the folder outside the run.
            text: The text of the file it leads to; None to make none.

        Returns:
            The link's path.
        """
        path = self.move_away(place)
        if text is not None:
            leads_to = self.outside / target
            leads_to.parent.mkdir(parents=True, exist_ok=True)
            leads_to.write_text(text)
        path.symlink_to(self.outside / target)
        return path

    def move_away(self, place):
        """Return the path of a place in the run, where nothing stands any more."""
        path = self.out / place
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.rename(path.with_name(f"{path.name}.was-here"))
        return path

    def docker(self, *arguments):
        """Run a docker command that prints on both streams."""

        def answer(command, **_options):
            return subprocess.CompletedProcess(command, 0, "printed\n", "said\n")

        with patch.object(subprocess, "run", answer):
            return self.env.execute_docker_command(list(arguments), check=False)

    def collect(self):
        """Collect the container's outputs; its ``docker cp`` prints a line."""

        def answer(command, **_options):
            return subprocess.CompletedProcess(command, 0, "copied\n", "")

        with patch.object(subprocess, "run", answer):
            self.env._copy_container_outputs_to_host()

    def text(self, place):
        """Return the text of a file of the run."""
        return (self.out / place).read_text()


def tree(folder):
    """Return the text of each file below a folder, None for each folder."""
    return {
        str(path.relative_to(folder)): path.read_text() if path.is_file() else None
        for path in sorted(folder.rglob("*"))
    }


def swap_for_a_link_while_opened(run, place, put_link=True):
    """Return an ``os.open`` that finds a folder of the run gone, or a link.

    Args:
        run: The run.
        place: The folder's path below the output folder. It stands there again
            once the opening has failed.
        put_link: Whether a link to a folder outside the run is in its place.

    Returns:
        The function. Its ``done`` lists the paths it was given for the folder.
    """
    real_open, folder = os.open, run.out / place

    def swap_open_and_restore(path, flags, *args, **options):
        if path != folder.name:
            return real_open(path, flags, *args, **options)
        swap_open_and_restore.done.append(path)
        aside = folder.with_name(f"{folder.name}.aside")
        folder.rename(aside)
        if put_link:
            folder.symlink_to(run.outside / "folder")
        try:
            return real_open(path, flags, *args, **options)
        finally:
            if put_link:
                folder.unlink()
            aside.rename(folder)

    swap_open_and_restore.done = []
    return swap_open_and_restore


def open_descriptors():
    """Return the numbers of the descriptors that this process has open."""
    return set(os.listdir("/dev/fd"))


# The logs of the docker commands


@both_environments
@pytest.mark.parametrize("text", [SECRET, None], ids=["a-file", "nothing"])
def test_a_command_log_is_not_written_through_a_link(tmp_path, kind, text):
    """Every monitor's check comes back to it: the WARNING is said once."""
    run = Run(tmp_path, kind)
    place = run.link("logs/docker_ps.stdout.log", text=text)
    before = tree(run.outside)

    results = [run.docker("ps", "-q") for _ in range(3)]

    assert tree(run.outside) == before
    assert [result.stdout for result in results] == ["printed\n"] * 3
    assert run.logged.at("WARNING") == [
        f"Could not write the command log docker_ps in {run.out / 'logs'}: "
        f"{place} is a link. It is left alone, and this is said once"
    ]
    # The other stream has a place of its own
    assert run.text("logs/docker_ps.stderr.log").count("said\n") == 3


@both_environments
@pytest.mark.parametrize("there", [True, False], ids=["a-folder", "nothing"])
def test_no_command_log_is_written_where_the_logs_folder_is_a_link(
    tmp_path, kind, there
):
    """One WARNING stands for all the commands: they lack one folder."""
    run = Run(tmp_path, kind)
    place = run.link("logs", target="folder", text=None)
    if there:
        (run.outside / "folder").mkdir()
        (run.outside / "folder/docker_ps.stdout.log").write_text(SECRET)
    before = tree(run.outside)

    run.docker("ps", "-q")
    run.docker("inspect", "box")

    assert tree(run.outside) == before
    (warning,) = run.logged.at("WARNING")
    assert f"{place} is a link" in warning


@both_environments
def test_a_collections_command_log_is_not_written_through_a_link(tmp_path, kind):
    """The outputs are collected all the same."""
    run = Run(tmp_path, kind)
    place = run.link("logs/copy_outputs.stdout.log")

    run.collect()

    assert tree(run.outside) == {"kept": SECRET}
    (warning,) = run.logged.at("WARNING")
    assert warning.startswith("Could not write the command log copy_outputs in ")
    assert f"{place} is a link" in warning
    if kind == "shadow":
        assert run.text("logs/server/runtime/stdout.log") == f"{BANNER}server stdout\n"


@both_environments
def test_a_command_log_waits_for_no_named_pipe(tmp_path, kind):
    """No reader opens the pipe, and every later command would wait too."""
    run = Run(tmp_path, kind)
    place = run.out / "logs/docker_ps.stdout.log"
    os.mkfifo(place)

    with patch.object(os, "open", wraps=os.open) as opened:
        assert run.docker("ps", "-q").stdout == "printed\n"

    # What is seen to be no plain file is not opened at all: for a device, the
    # opening itself can do something
    names = [call.args[0] for call in opened.call_args_list]
    assert "docker_ps.stderr.log" in names
    assert place.name not in names
    (warning,) = run.logged.at("WARNING")
    assert f"{place} is not a plain file" in warning


def test_each_environment_names_a_refused_command_log(tmp_path):
    """What one environment has said is not kept from the user of the next."""
    first = Run(tmp_path, "localhost")
    place = first.link("logs/docker_ps.stdout.log")
    first.docker("ps", "-q")
    second = Run(tmp_path, "localhost")

    for _ in range(2):
        second.docker("ps", "-q")

    for run in (first, second):
        (warning,) = run.logged.at("WARNING")
        assert f"{place} is a link" in warning


def test_a_command_log_is_written_again_once_the_link_is_gone(tmp_path):
    """The WARNING says what was met, and closes no log for the rest of the run."""
    run = Run(tmp_path, "localhost")
    place = run.link("logs/docker_ps.stdout.log")
    run.docker("ps", "-q")
    run.move_away("logs/docker_ps.stdout.log")

    run.docker("ps", "-q")

    assert place.read_text().endswith("(exit 0) =====\nprinted\n")
    assert tree(run.outside) == {"kept": SECRET}


@pytest.mark.parametrize(
    ("swapped", "target"),
    [("logs", "folder"), ("logs/docker_ps.stdout.log", "kept")],
    ids=["the-folder", "the-file"],
)
def test_a_link_put_there_just_before_the_opening_is_not_followed(
    tmp_path, monkeypatch, swapped, target
):
    """A look at the place is not enough: the opening itself refuses the link."""
    run = Run(tmp_path, "localhost")
    run.docker("ps", "-q")
    (run.outside / "folder").mkdir()
    (run.outside / "folder/docker_ps.stdout.log").write_text(SECRET)
    (run.outside / "kept").write_text(SECRET)
    before = tree(run.outside)
    real_open, put = os.open, []

    def swap_and_open(path, flags, *args, **options):
        if not put and path == Path(swapped).name:
            put.append(run.link(swapped, target=target, text=None))
        return real_open(path, flags, *args, **options)

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", swap_and_open)
        run.docker("ps", "-q")

    assert put == [run.out / swapped]
    assert tree(run.outside) == before
    (warning,) = run.logged.at("WARNING")
    assert f"{run.out / swapped} is a link" in warning


def test_a_folder_swapped_after_its_opening_takes_the_file_no_elsewhere(
    tmp_path, monkeypatch
):
    """The file is opened from the open folder, not by its path again."""
    run = Run(tmp_path, "localhost")
    (run.outside / "folder").mkdir()
    real_open, put = os.open, []

    def swap_and_open(path, flags, *args, **options):
        if not put and path == "docker_ps.stdout.log":
            put.append(run.link("logs", target="folder", text=None))
        return real_open(path, flags, *args, **options)

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", swap_and_open)
        run.docker("ps", "-q")

    assert put == [run.out / "logs"]
    assert tree(run.outside) == {"folder": None}
    assert run.text("logs.was-here/docker_ps.stdout.log").endswith("printed\n")


def test_a_pipe_put_there_just_before_the_opening_makes_nothing_wait(
    tmp_path, monkeypatch
):
    """The look at the place saw a plain file, and the next call does again."""
    run = Run(tmp_path, "localhost")
    run.docker("ps", "-q")
    place = run.out / "logs/docker_ps.stdout.log"
    real_open, used = os.open, []

    def swap_and_open(path, flags, *args, **options):
        if path == place.name:
            used.append(flags)
            run.move_away(f"logs/{place.name}")
            os.mkfifo(place)
        return real_open(path, flags, *args, **options)

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", swap_and_open)
        for _ in range(2):
            assert run.docker("ps", "-q").stdout == "printed\n"
            run.move_away(f"logs/{place.name}")

    assert len(used) == 2
    # A terminal put there instead must not become PANTHER's own
    assert all(flags & os.O_NOCTTY for flags in used)
    (warning,) = run.logged.at("WARNING")
    assert warning.startswith("Could not write the command log docker_ps in ")
    assert f"{place} is not a plain file" in warning
    assert run.text("logs/docker_ps.stderr.log").count("said\n") == 3


@pytest.mark.parametrize("meanwhile", ["a-link", "a-pipe", "nothing"])
def test_a_place_swapped_only_during_the_opening_is_warned_of_once(
    tmp_path, monkeypatch, meanwhile
):
    """Nothing is wrong with it before or after: only the opening tells."""
    run = Run(tmp_path, "localhost")
    place = run.out / "logs/docker_ps.stdout.log"
    (run.outside / "kept").write_text(SECRET)
    real_open, put = os.open, []

    def swap_open_and_restore(path, flags, *args, **options):
        if path != place.name:
            return real_open(path, flags, *args, **options)
        put.append(path)
        if meanwhile == "nothing":
            # What the system says when the file is taken away just then
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)
        if meanwhile == "a-link":
            run.link(f"logs/{path}", text=None)
        else:
            os.mkfifo(place)
        try:
            return real_open(path, flags, *args, **options)
        finally:
            place.rename(place.with_name(f"swapped-{len(put)}"))

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", swap_open_and_restore)
        for _ in range(3):
            run.docker("ps", "-q")
    run.docker("ps", "-q")

    assert len(put) == 3
    assert tree(run.outside) == {"kept": SECRET}
    (warning,) = run.logged.at("WARNING")
    assert warning.startswith("Could not write the command log docker_ps in ")
    assert f"'{place}'" in warning
    assert run.text("logs/docker_ps.stdout.log").count("printed\n") == 1
    assert run.text("logs/docker_ps.stderr.log").count("said\n") == 4


def test_a_logs_folder_swapped_only_during_its_opening_is_warned_of_once_a_log(
    tmp_path, monkeypatch
):
    """The folder is a link just then, and a folder again at the second look."""
    run = Run(tmp_path, "localhost")
    (run.outside / "folder").mkdir()
    swap = swap_for_a_link_while_opened(run, "logs")

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", swap)
        for _ in range(3):
            run.docker("ps", "-q")
    run.docker("ps", "-q")

    # Each of the three commands opens the folder for each of its two logs
    assert len(swap.done) == 6
    assert tree(run.outside) == {"folder": None}
    reason = f"[Errno {errno.ENOTDIR}] {os.strerror(errno.ENOTDIR)}"
    assert run.logged.at("WARNING") == [
        f"Could not write the command log docker_ps in {run.out / 'logs'}: {reason}: "
        f"'{run.out / 'logs' / log}'. It is left alone, and this is said once"
        for log in ("docker_ps.stdout.log", "docker_ps.stderr.log")
    ]
    assert run.text("logs/docker_ps.stdout.log").count("printed\n") == 1


# The runtime logs of Shadow's services


@pytest.mark.parametrize(
    ("place", "target"),
    [
        ("logs/server/runtime/stdout.log", "kept"),
        ("logs/server/runtime", "folder"),
        ("logs/server", "folder"),
    ],
    ids=["the-file", "its-folder", "the-services-folder"],
)
def test_a_runtime_log_is_not_written_through_a_link(tmp_path, place, target):
    """The other service's logs are written."""
    run = Run(tmp_path, "shadow")
    for name in ("kept", "folder/stdout.log", "folder/runtime/stdout.log"):
        (run.outside / name).parent.mkdir(parents=True, exist_ok=True)
        (run.outside / name).write_text(SECRET)
    link = run.link(place, target=target, text=None)
    before = tree(run.outside)

    run.env._write_runtime_logs()

    assert tree(run.outside) == before
    assert run.logged.at("WARNING") == [
        f"{link} is a link: it is left alone, and the logs of these services lack "
        "output for it: server"
    ]
    assert run.text("logs/client/runtime/stdout.log") == f"{BANNER}client stdout\n"


def test_one_warning_names_a_link_that_all_services_meet(tmp_path):
    """The folder of all logs is one place, whatever the number of services."""
    run = Run(tmp_path, "shadow")
    link = run.link("logs", target="folder", text=None)
    (run.outside / "folder").mkdir()

    run.env._write_runtime_logs()

    assert tree(run.outside) == {"folder": None}
    (warning,) = run.logged.at("WARNING")
    assert warning.startswith(f"{link} is a link")
    assert warning.endswith(": client, server")


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("other.1001.stdout", "other.1001.stdout"),
        ("a\nERROR forged.stdout", "a\\nERROR forged.stdout"),
    ],
    ids=["a-plain-name", "a-name-of-two-lines"],
)
def test_a_programs_output_that_is_a_link_is_not_read(tmp_path, name, shown):
    """The container reads the service's logs: they would hand it the text.

    It chooses the file's name too, which gives PANTHER's log no line of its own.
    """
    run = Run(tmp_path, "shadow")
    link = run.link(f"{HOSTS}/server/{name}")

    run.env._write_runtime_logs()

    # What the service's other program printed stays
    assert run.text("logs/server/runtime/stdout.log") == f"{BANNER}server stdout\n"
    (warning,) = run.logged.at("WARNING")
    assert "\n" not in warning
    assert warning.startswith(f"{link.with_name(shown)} is a link")
    assert warning.endswith(": server")


@pytest.mark.parametrize(
    ("place", "below"),
    [
        (f"{HOSTS}/server", ""),
        (HOSTS, "server/"),
        ("shadow-results/shadow.data", "hosts/server/"),
        ("shadow-results", "shadow.data/hosts/server/"),
    ],
    ids=["the-host", "the-hosts", "the-data", "the-results"],
)
def test_no_output_is_read_below_a_link(tmp_path, place, below):
    """Neither the names nor the texts of the folder it leads to are used."""
    run = Run(tmp_path, "shadow")
    secret = run.outside / "folder" / below / "prog.1000.stdout"
    secret.parent.mkdir(parents=True)
    secret.write_text(SECRET)
    link = run.link(place, target="folder", text=None)

    run.env._write_runtime_logs()

    logs = [text for text in tree(run.out / "logs").values() if text]
    assert not [text for text in logs if SECRET in text]
    (warning,) = run.logged.at("WARNING")
    assert warning.startswith(f"{link} is a link")
    assert "server" in warning.rpartition(": ")[2]


@pytest.mark.parametrize("there", [True, False], ids=["an-empty-folder", "nothing"])
def test_a_link_in_a_hosts_place_is_named_whatever_it_leads_to(tmp_path, there):
    """Not taken for a program that printed nothing: the folder is not listed."""
    run = Run(tmp_path, "shadow")
    link = run.link(f"{HOSTS}/server", target="folder", text=None)
    if there:
        (run.outside / "folder").mkdir()

    run.env._write_runtime_logs()

    (warning,) = run.logged.at("WARNING")
    assert warning.startswith(f"{link} is a link")
    assert warning.endswith(": server")


def test_a_runtime_log_waits_for_no_named_pipe(tmp_path):
    """Neither one to write in nor one to read."""
    run = Run(tmp_path, "shadow")
    pipes = [
        run.out / "logs/server/runtime/stderr.log",
        run.out / HOSTS / "server/other.1001.stdout",
    ]
    for pipe in pipes:
        pipe.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(pipe)

    run.env._write_runtime_logs()

    assert run.text("logs/server/runtime/stdout.log") == f"{BANNER}server stdout\n"
    warnings = sorted(run.logged.at("WARNING"))
    assert len(warnings) == 2, warnings
    for pipe, warning in zip(pipes, warnings):
        assert warning.startswith(f"{pipe} is not a plain file")


def test_a_pipe_put_in_an_outputs_place_before_its_opening_is_refused(
    tmp_path, monkeypatch
):
    """Without a writer it would read as an empty output, and nobody be told."""
    run = Run(tmp_path, "shadow")
    place = run.out / HOSTS / "server/prog.1000.stdout"
    real_open, put = os.open, []

    def swap_and_open(path, flags, *args, **options):
        if not put and path == place.name:
            put.append(run.move_away(f"{HOSTS}/server/{place.name}"))
            os.mkfifo(place)
        return real_open(path, flags, *args, **options)

    before = open_descriptors()
    with monkeypatch.context() as patched:
        patched.setattr(os, "open", swap_and_open)
        run.env._write_runtime_logs()

    assert put == [place]
    (warning,) = run.logged.at("WARNING")
    assert warning.startswith(f"{place} is not a plain file")
    # The pipe was opened, and is closed again
    assert open_descriptors() == before


@needs_closed_folders
@pytest.mark.parametrize("deployed", [True, False], ids=["deployed", "not-deployed"])
@pytest.mark.parametrize(
    "closed", [HOSTS, "shadow-results/shadow.data"], ids=["the-hosts", "the-data"]
)
def test_an_output_below_a_closed_folder_is_not_called_missing(
    tmp_path, closed, deployed
):
    """The program printed it, and it is still there."""
    run = Run(tmp_path, "shadow")
    run.env.deployed = deployed

    (run.out / closed).chmod(0)
    try:
        run.env._write_runtime_logs()
    finally:
        (run.out / closed).chmod(0o755)

    assert run.logged.at("WARNING") == [
        f"The output of service {name} is not in its logs: it stays under {HOSTS}"
        for name in ("server", "client")
    ]
    assert run.logged.at("DEBUG") == [
        f"Could not write {name}'s logs: [Errno {errno.EACCES}] "
        f"{os.strerror(errno.EACCES)}: '{run.out / HOSTS / name}'"
        for name in ("server", "client")
    ]


@needs_closed_folders
@pytest.mark.parametrize("mode", [0o444, 0o644, 0o666], ids=oct)
def test_an_output_that_is_listed_and_not_read_is_not_called_missing(tmp_path, mode):
    """The host's folder shows its names, and cannot be entered."""
    run = Run(tmp_path, "shadow")
    run.env.deployed = True
    host = run.out / HOSTS / "server"

    host.chmod(mode)
    try:
        run.env._write_runtime_logs()
    finally:
        host.chmod(0o755)

    assert run.logged.at("WARNING") == [
        f"The output of service server is not in its logs: it stays under {HOSTS}"
    ]
    assert run.logged.at("DEBUG") == [
        f"Could not write server's logs: [Errno {errno.EACCES}] "
        f"{os.strerror(errno.EACCES)}: '{host / 'prog.1000.stdout'}'"
    ]
    assert run.text("logs/client/runtime/stdout.log") == f"{BANNER}client stdout\n"


@pytest.mark.parametrize("put_link", [True, False], ids=["a-link", "nothing"])
@pytest.mark.parametrize(
    "place", [f"{HOSTS}/server", HOSTS], ids=["the-host", "the-hosts"]
)
def test_an_output_whose_folder_is_swapped_while_opened_is_not_called_missing(
    tmp_path, monkeypatch, place, put_link
):
    """The folder stands there again, with what the program printed."""
    run = Run(tmp_path, "shadow")
    run.env.deployed = True
    run.env.services_managers = run.env.services_managers[:1]
    (run.outside / "folder").mkdir()
    swap = swap_for_a_link_while_opened(run, place, put_link)

    with monkeypatch.context() as patched:
        patched.setattr(os, "open", swap)
        run.env._write_runtime_logs()

    assert swap.done == [Path(place).name]
    assert run.logged.at("WARNING") == [
        f"The output of service server is not in its logs: it stays under {HOSTS}"
    ]
    assert run.text(f"{HOSTS}/server/prog.1000.stdout") == "server stdout\n"


@needs_closed_folders
@pytest.mark.parametrize("mode", [0, 0o311], ids=oct)
def test_a_closed_folder_of_one_host_counts_as_an_empty_one(tmp_path, mode):
    """The simulator made it for the program; the others' logs are written."""
    run = Run(tmp_path, "shadow")
    run.env.deployed = True

    (run.out / HOSTS / "server").chmod(mode)
    try:
        run.env._write_runtime_logs()
    finally:
        (run.out / HOSTS / "server").chmod(0o755)

    assert run.logged.at("WARNING") == ["The program of service server left no output"]
    assert run.text("logs/client/runtime/stdout.log") == f"{BANNER}client stdout\n"


def test_a_log_holds_the_outputs_of_several_programs_by_name(tmp_path):
    """Whatever the order in which the system lists them."""
    run = Run(tmp_path, "shadow")
    for name in ("prog.1002", "a.1003", "prog.1001"):
        (run.out / HOSTS / f"server/{name}.stdout").write_text(f"{name}\n")

    run.env._write_runtime_logs()

    assert run.text("logs/server/runtime/stdout.log") == (
        f"{BANNER}a.1003\nserver stdout\nprog.1001\nprog.1002\n"
    )


def test_writing_the_runtime_logs_leaves_nothing_open(tmp_path):
    """An experiment of many tests would run out of descriptors."""
    run = Run(tmp_path, "shadow")
    before = open_descriptors()

    run.env._write_runtime_logs()

    assert run.logged.at("WARNING") == []
    assert open_descriptors() == before


def test_looking_for_the_output_of_a_failed_launch_makes_no_folder(tmp_path):
    """Only what is written has its missing folders made."""
    run = Run(tmp_path, "shadow")
    run.move_away("shadow-results")

    run.env._write_runtime_logs()

    assert not (run.out / "shadow-results").exists()
    assert not (run.out / "logs/server").exists()
    assert run.logged.at("WARNING") == []


# The simulator's own log


def monitor_of(run):
    """Return Shadow's monitor of a run, before any check."""
    config = SimpleNamespace(monitoring_interval_seconds=1, failure_threshold_count=3)
    monitor = ShadowSimulationMonitor(run.env, config)
    monitor.logger = run.env.logger
    monitor.shadow_output_file = str(run.out / "shadow-results/shadow.log")
    return monitor


@pytest.mark.parametrize(
    ("place", "target"),
    [("shadow-results/shadow.log", "kept"), ("shadow-results", "folder")],
    ids=["the-file", "its-folder"],
)
def test_the_simulators_log_is_not_read_through_a_link(tmp_path, place, target):
    """Its lines with ERROR would be shown in PANTHER's log, and be failures."""
    run = Run(tmp_path, "shadow")
    (run.outside / "folder").mkdir()
    for name in ("kept", "folder/shadow.log"):
        (run.outside / name).write_text(SECRET)
    link = run.link(place, target=target, text=None)
    monitor = monitor_of(run)

    for _ in range(3):
        monitor._check_simulation_progress()

    assert run.logged.at("ERROR") == []
    assert monitor.failure_count == 0
    assert run.logged.at("WARNING") == [
        f"{link} is a link: it is left alone, and the errors that the simulator "
        "logs are not reported"
    ]


def test_the_simulators_log_is_waited_for_as_no_named_pipe(tmp_path):
    """The monitor holds its lock meanwhile, which the test's end needs."""
    run = Run(tmp_path, "shadow")
    place = run.out / "shadow-results/shadow.log"
    os.mkfifo(place)

    monitor_of(run)._check_simulation_progress()

    (warning,) = run.logged.at("WARNING")
    assert warning.startswith(f"{place} is not a plain file")


def test_a_simulators_log_that_is_not_there_yet_is_waited_for_in_silence(tmp_path):
    """The simulator makes it once it starts; its errors are then reported."""
    run = Run(tmp_path, "shadow")
    monitor = monitor_of(run)

    monitor._check_simulation_progress()
    said_before = dict(run.logged.by_level)
    (run.out / "shadow-results/shadow.log").write_text("ERROR a real one\n")
    for _ in range(2):
        monitor._check_simulation_progress()

    assert said_before == {}
    assert run.logged.at("ERROR") == ["Shadow error detected: ERROR a real one"]
    assert monitor.failure_count == 1


# What stays as it was


@both_environments
def test_a_run_whose_folder_is_reached_through_a_link_writes_its_logs(tmp_path, kind):
    """The user may keep the outputs elsewhere: that link is not the container's."""
    real = tmp_path / "another-disk"
    real.mkdir()
    (tmp_path / "experiment").symlink_to(real)
    run = Run(tmp_path, kind)

    run.docker("ps", "-q")
    run.collect()

    assert run.logged.at("WARNING") == []
    log = real / "run/logs/docker_ps.stdout.log"
    assert log.read_text().endswith("printed\n")
    # The modes any new file of the user gets
    (real / "new").touch()
    assert log.stat().st_mode == (real / "new").stat().st_mode
    if kind == "shadow":
        log = real / "run/logs/server/runtime/stdout.log"
        assert log.read_text() == f"{BANNER}server stdout\n"


def test_a_log_that_cannot_be_opened_is_named_by_its_whole_path(tmp_path):
    """Nobody put a link there: it is said at each call, as the system words it."""
    run = Run(tmp_path, "localhost")
    place = run.out / "logs/docker_ps.stdout.log"
    place.mkdir()

    for _ in range(2):
        run.docker("ps", "-q")

    reason = f"[Errno {errno.EISDIR}] {os.strerror(errno.EISDIR)}: '{place}'"
    assert (
        run.logged.at("WARNING")
        == [
            f"Could not write the command log docker_ps in {run.out / 'logs'}: {reason}"
        ]
        * 2
    )
    # The other stream has a place of its own
    assert run.text("logs/docker_ps.stderr.log").count("said\n") == 2


def test_a_full_disk_is_warned_of_once_for_a_command(tmp_path):
    """Neither log takes its text, and both give the same reason."""
    run = Run(tmp_path, "localhost")
    full = MagicMock()
    full.__enter__.return_value.write.side_effect = OSError(
        errno.ENOSPC, os.strerror(errno.ENOSPC)
    )

    with patch(f"{SubprocessExecutorMixin.__module__}.open", create=True) as opened:
        opened.return_value = full
        run.docker("ps", "-q")

    assert opened.call_count == 2
    (warning,) = run.logged.at("WARNING")
    assert warning.endswith(os.strerror(errno.ENOSPC))
