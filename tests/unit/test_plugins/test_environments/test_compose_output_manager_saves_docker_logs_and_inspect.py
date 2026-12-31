"""The compose output manager saves a container's docker logs and inspect JSON.

After a run, the output manager copies what each container's ``docker logs``
prints on its standard output to ``logs/<service>/<service>.log`` and its
``docker inspect`` output to ``logs/<service>/<service>_inspect.json``. A
container's entrypoint may already have created ``<service>.log`` on the bind
mount as root, which the host user cannot write, and the container may leave a
file or a link at either name. Each save therefore creates a new temporary file
in the same folder and renames it over its file, so it never writes through
what it finds there. It never writes through an entry it finds at the temporary
name either, and it tries to remove the temporary file when the save fails; a
temporary file it cannot remove is named in a WARNING of its own. The two saves
are independent: one failing does not stop the other, and each failure logs a
WARNING that names the service. Both files are written as UTF-8 whatever the
host's encoding, and show placeholders for the container's secrets.
"""

import json
import logging
import os
import pathlib
import stat
from types import SimpleNamespace

import pytest

from panther.plugins.environments.network_environment.docker_compose.docker_compose_output_manager import (  # noqa: E501
    DockerComposeOutputManager,
)

SERVICE = "ivy_client"
LOGS_TEXT = "tester trace line 1\ntester trace line 2\n"
INSPECT_TEXT = json.dumps([{"State": {"ExitCode": 124}, "RestartCount": 0}])

# Each save: the word its WARNINGs use and the file it saves.
SAVES = [
    pytest.param("logs", f"{SERVICE}.log", id="logs"),
    pytest.param("inspect", f"{SERVICE}_inspect.json", id="inspect"),
]


class FakeDockerExecutor:
    """Answer the docker commands the output manager runs, without Docker."""

    def __init__(self, failing_verbs=()):
        """Record which docker verbs raise instead of answering.

        Args:
            failing_verbs: Docker subcommands (such as ``"logs"``) that raise.
        """
        self.failing_verbs = tuple(failing_verbs)

    def execute_docker_command(
        self, docker_args, timeout=300, check=True, log_prefix=None
    ):
        """Return a canned result for the docker subcommand in ``docker_args``.

        Args:
            docker_args: The docker command's arguments; the first is the verb.
            timeout: Ignored.
            check: Ignored.
            log_prefix: Ignored.

        Returns:
            An object with ``stdout`` and ``returncode``, as the executor returns.

        Raises:
            OSError: When the verb is one of ``failing_verbs``.
        """
        verb = docker_args[0]
        if verb in self.failing_verbs:
            raise OSError("the docker daemon went away")
        if verb == "ps":
            return SimpleNamespace(stdout=f"{SERVICE}\n", returncode=0)
        if verb == "logs":
            return SimpleNamespace(stdout=LOGS_TEXT, returncode=0)
        if verb == "inspect":
            return SimpleNamespace(stdout=INSPECT_TEXT, returncode=0)
        return SimpleNamespace(stdout="", returncode=1)


class CheckMarkDockerExecutor(FakeDockerExecutor):
    """Answer ``docker logs`` with characters Latin-1 cannot hold."""

    LOGS_TEXT = "handshake \u2713\nbad byte \ufffd\n"

    def execute_docker_command(self, docker_args, **options):
        """Return the text for ``logs``, and the canned results otherwise.

        Args:
            docker_args: The docker command's arguments; the first is the verb.
            **options: Passed on for the other subcommands.

        Returns:
            An object with ``stdout`` and ``returncode``, as the executor returns.
        """
        if docker_args[0] == "logs":
            return SimpleNamespace(stdout=self.LOGS_TEXT, returncode=0)
        return super().execute_docker_command(docker_args, **options)


class SecretsDockerExecutor(FakeDockerExecutor):
    """Answer ``docker logs`` and ``docker inspect`` with a container's secrets."""

    LOGS_TEXT = (
        "+ export API_TOKEN=pa55-hidden\n+ srv --password pa55-hidden -p 4443\nready\n"
    )
    INSPECT_TEXT = json.dumps(
        [
            {
                "State": {"Status": "API_TOKEN=pa55-hidden", "ExitCode": 3},
                "RestartCount": 0,
                "Config": {
                    "Env": ['API_TOKEN=pa55 "hidden" one', "PORT=4443"],
                    "Cmd": ["log a key update"],
                },
            }
        ],
        indent=4,
    )

    def execute_docker_command(self, docker_args, **options):
        """Return a text with secrets for the two verbs, else the canned results.

        Args:
            docker_args: The docker command's arguments; the first is the verb.
            **options: Passed on for the other subcommands.

        Returns:
            An object with ``stdout`` and ``returncode``, as the executor returns.
        """
        texts = {"logs": self.LOGS_TEXT, "inspect": self.INSPECT_TEXT}
        if docker_args[0] in texts:
            return SimpleNamespace(stdout=texts[docker_args[0]], returncode=0)
        return super().execute_docker_command(docker_args, **options)


class ListHandler(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        """Start with no records."""
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Keep the record.

        Args:
            record: The record the logger emitted.
        """
        self.records.append(record)


def collect(tmp_path, executor, service=None, secret_bearing=()):
    """Run the output collection for one service and return its WARNINGs.

    Args:
        tmp_path: The run's output folder.
        executor: The fake docker executor.
        service: The service, if not one with a name only.
        secret_bearing: The variables the environment says take in a secret.

    Returns:
        The messages of the WARNING records the manager logged.
    """
    logger = logging.getLogger("compose-output-test")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = ListHandler()
    logger.addHandler(handler)
    try:
        manager = DockerComposeOutputManager(
            tmp_path, logger=logger, docker_executor=executor
        )
        manager.secret_bearing = frozenset(secret_bearing)
        manager.copy_container_outputs_to_host(
            [service or SimpleNamespace(service_name=SERVICE)]
        )
    finally:
        logger.removeHandler(handler)
    return [
        record.getMessage()
        for record in handler.records
        if record.levelno == logging.WARNING
    ]


def the_other_save(file_name):
    """Return the file and text of the save that does not save ``file_name``.

    Args:
        file_name: The file one save writes.

    Returns:
        The other save's file name and the text it holds.
    """
    if file_name == f"{SERVICE}.log":
        return f"{SERVICE}_inspect.json", INSPECT_TEXT
    return f"{SERVICE}.log", LOGS_TEXT


def refuse_the_rename_onto(file_name, before_refusing=None):
    """Make an ``os.replace`` that refuses only a rename onto ``file_name``.

    A rename onto any other name is made, so the other save is untouched.

    Args:
        file_name: The name whose rename is refused.
        before_refusing: Called with the source before the refusal, if given.

    Returns:
        A function to patch in for ``os.replace``.
    """
    real_replace = os.replace

    def replace(source, destination):
        if pathlib.Path(destination).name != file_name:
            return real_replace(source, destination)
        if before_refusing is not None:
            before_refusing(source)
        raise OSError("the rename was refused")

    return replace


def test_the_docker_logs_copy_replaces_the_entrypoints_file_and_inspect_is_saved(
    tmp_path,
):
    service_dir = tmp_path / "logs" / SERVICE
    service_dir.mkdir(parents=True)
    entrypoint_file = service_dir / f"{SERVICE}.log"
    entrypoint_file.touch()
    entrypoint_file.chmod(0o444)

    warnings = collect(tmp_path, FakeDockerExecutor())

    assert warnings == []
    assert (service_dir / f"{SERVICE}_inspect.json").read_text() == INSPECT_TEXT
    assert entrypoint_file.read_text() == LOGS_TEXT
    assert stat.S_IMODE(entrypoint_file.stat().st_mode) != 0o444
    assert sorted(path.name for path in service_dir.iterdir()) == [
        f"{SERVICE}.log",
        f"{SERVICE}_inspect.json",
    ]


def test_the_docker_logs_copy_is_utf8_on_a_host_with_another_encoding(
    tmp_path, monkeypatch
):
    # A file is written in the host's encoding when it is given none; the
    # stand-in makes that encoding Latin-1
    real_fdopen = os.fdopen

    def fdopen_on_a_latin1_host(fd, mode="r", **options):
        return real_fdopen(fd, mode, **{"encoding": "latin-1", **options})

    monkeypatch.setattr(os, "fdopen", fdopen_on_a_latin1_host)

    warnings = collect(tmp_path, CheckMarkDockerExecutor())

    saved_file = tmp_path / "logs" / SERVICE / f"{SERVICE}.log"
    assert warnings == []
    assert saved_file.read_bytes() == CheckMarkDockerExecutor.LOGS_TEXT.encode("utf-8")


def test_both_copies_show_placeholders_and_the_service_gets_the_state_as_it_is(
    tmp_path,
):
    states = []
    service = SimpleNamespace(
        service_name=SERVICE,
        record_container_state=lambda *state, **named: states.append((state, named)),
    )

    warnings = collect(tmp_path, SecretsDockerExecutor(), service)

    service_dir = tmp_path / "logs" / SERVICE
    assert warnings == []
    assert (service_dir / f"{SERVICE}.log").read_text() == (
        "+ export API_TOKEN=<TOKEN>\n+ srv --password=<MASKED> -p 4443\nready\n"
    )
    (saved,) = json.loads((service_dir / f"{SERVICE}_inspect.json").read_text())
    assert saved["Config"] == {
        "Env": ["API_TOKEN=<TOKEN>", "PORT=4443"],
        "Cmd": ["log a key update"],
    }
    # The state is read from what docker printed, not from the masked copy
    assert "API_TOKEN=pa55-hidden" in str(states[-1])


class TakenInDockerExecutor(FakeDockerExecutor):
    """Answer with the values of variables that take in a secret, and an address."""

    TEXT = (
        "+ export DSN=pa55-hidden/x\n+ export 'LOGIN=a pa55-hidden'\n"
        "+ srv pg://admin:pa55-hidden@db/x\n+ export PLAIN=v\nmail a@b.example\n"
    )

    def execute_docker_command(self, docker_args, **options):
        """Return the text as the log, or its lines as an inspected environment.

        Args:
            docker_args: The docker command's arguments; the first is the verb.
            options: Those of the canned executor.

        Returns:
            An object with ``stdout`` and ``returncode``, as the executor returns.
        """
        if docker_args[0] == "logs":
            return SimpleNamespace(stdout=self.TEXT, returncode=0)
        if docker_args[0] == "inspect":
            entries = ["DSN=pa55-hidden/x", "LOGIN=a pa55-hidden", "PLAIN=v"]
            entries.append("URL=pg://admin:pa55-hidden@db/x")
            text = json.dumps([{"State": {}, "Config": {"Env": entries}}])
            return SimpleNamespace(stdout=text, returncode=0)
        return super().execute_docker_command(docker_args, **options)


def test_both_copies_hide_a_variable_that_takes_in_a_secret_and_an_address(tmp_path):
    service = SimpleNamespace(service_name=SERVICE)

    warnings = collect(
        tmp_path, TakenInDockerExecutor(), service, secret_bearing={"DSN", "LOGIN"}
    )

    service_dir = tmp_path / "logs" / SERVICE
    assert warnings == []
    assert (service_dir / f"{SERVICE}.log").read_text() == (
        "+ export DSN=<REDACTED>\n+ export 'LOGIN=<REDACTED>'\n"
        "+ srv pg://<REDACTED>@db/x\n+ export PLAIN=v\nmail a@b.example\n"
    )
    (saved,) = json.loads((service_dir / f"{SERVICE}_inspect.json").read_text())
    assert saved["Config"]["Env"] == [
        "DSN=<REDACTED>",
        "LOGIN=<REDACTED>",
        "PLAIN=v",
        "URL=pg://<REDACTED>@db/x",
    ]


@pytest.mark.parametrize("found_kind", ["read-only", "a-symlink", "a-hard-link"])
def test_the_inspect_save_replaces_what_it_finds_instead_of_writing_through_it(
    tmp_path, found_kind
):
    # A read-only file stands for one the container created as root
    service_dir = tmp_path / "logs" / SERVICE
    service_dir.mkdir(parents=True)
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("left alone\n")
    inspect_file = service_dir / f"{SERVICE}_inspect.json"
    if found_kind == "read-only":
        inspect_file.write_text("left by the container\n")
        inspect_file.chmod(0o444)
    elif found_kind == "a-symlink":
        inspect_file.symlink_to(outside_file)
    else:
        os.link(outside_file, inspect_file)

    warnings = collect(tmp_path, FakeDockerExecutor())

    assert warnings == []
    assert outside_file.read_text() == "left alone\n"
    assert not inspect_file.is_symlink()
    assert inspect_file.stat().st_nlink == 1
    assert inspect_file.read_text() == INSPECT_TEXT
    assert sorted(path.name for path in service_dir.iterdir()) == [
        f"{SERVICE}.log",
        f"{SERVICE}_inspect.json",
    ]


def test_a_failed_docker_logs_save_still_saves_inspect_and_warns(tmp_path):
    warnings = collect(tmp_path, FakeDockerExecutor(failing_verbs=("logs",)))

    service_dir = tmp_path / "logs" / SERVICE
    assert (service_dir / f"{SERVICE}_inspect.json").read_text() == INSPECT_TEXT
    assert not (service_dir / f"{SERVICE}.log").exists()
    assert len(warnings) == 1
    assert "docker logs" in warnings[0]
    assert SERVICE in warnings[0]


def test_a_failed_inspect_save_warns(tmp_path):
    warnings = collect(tmp_path, FakeDockerExecutor(failing_verbs=("inspect",)))

    service_dir = tmp_path / "logs" / SERVICE
    assert (service_dir / f"{SERVICE}.log").read_text() == LOGS_TEXT
    assert not (service_dir / f"{SERVICE}_inspect.json").exists()
    assert len(warnings) == 1
    assert "docker inspect" in warnings[0]
    assert SERVICE in warnings[0]


@pytest.mark.parametrize(("verb", "file_name"), SAVES)
def test_a_failed_rename_leaves_no_temporary_file_and_warns(
    tmp_path, monkeypatch, verb, file_name
):
    # Only the rename fails, so a save that writes straight into its file
    # does not pass
    monkeypatch.setattr(os, "replace", refuse_the_rename_onto(file_name))

    warnings = collect(tmp_path, FakeDockerExecutor())

    service_dir = tmp_path / "logs" / SERVICE
    other_name, other_text = the_other_save(file_name)
    assert len(warnings) == 1
    assert f"docker {verb}" in warnings[0]
    assert SERVICE in warnings[0]
    assert "the rename was refused" in warnings[0]
    assert not os.path.lexists(service_dir / file_name)
    assert (service_dir / other_name).read_text() == other_text
    assert list(service_dir.glob(f".{file_name}.*.tmp")) == []


@pytest.mark.parametrize(("verb", "file_name"), SAVES)
def test_a_folder_at_the_files_name_fails_only_that_save(tmp_path, verb, file_name):
    service_dir = tmp_path / "logs" / SERVICE
    (service_dir / file_name).mkdir(parents=True)

    warnings = collect(tmp_path, FakeDockerExecutor())

    other_name, other_text = the_other_save(file_name)
    assert len(warnings) == 1
    assert f"docker {verb}" in warnings[0]
    assert SERVICE in warnings[0]
    assert (service_dir / other_name).read_text() == other_text
    assert list(service_dir.glob(f".{file_name}.*.tmp")) == []


@pytest.mark.parametrize(("verb", "file_name"), SAVES)
def test_an_entry_planted_at_the_temporary_name_is_not_written_through(
    tmp_path, verb, file_name
):
    service_dir = tmp_path / "logs" / SERVICE
    service_dir.mkdir(parents=True)
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("left alone\n")
    planted = service_dir / f".{file_name}.{os.getpid()}.tmp"
    planted.symlink_to(outside_file)

    warnings = collect(tmp_path, FakeDockerExecutor())

    other_name, other_text = the_other_save(file_name)
    assert outside_file.read_text() == "left alone\n"
    assert planted.is_symlink()
    assert os.readlink(planted) == str(outside_file)
    assert not os.path.lexists(service_dir / file_name)
    assert len(warnings) == 1
    assert f"docker {verb}" in warnings[0]
    assert SERVICE in warnings[0]
    assert (service_dir / other_name).read_text() == other_text


@pytest.mark.parametrize(("verb", "file_name"), SAVES)
@pytest.mark.parametrize("planted_kind", ["a-file", "a-hard-link"])
def test_a_file_planted_at_the_temporary_name_is_not_written_through(
    tmp_path, planted_kind, verb, file_name
):
    service_dir = tmp_path / "logs" / SERVICE
    service_dir.mkdir(parents=True)
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("left alone\n")
    planted = service_dir / f".{file_name}.{os.getpid()}.tmp"
    if planted_kind == "a-file":
        planted.write_text("left alone\n")
    else:
        os.link(outside_file, planted)

    warnings = collect(tmp_path, FakeDockerExecutor())

    other_name, other_text = the_other_save(file_name)
    assert planted.read_text() == "left alone\n"
    assert outside_file.read_text() == "left alone\n"
    assert not os.path.lexists(service_dir / file_name)
    assert len(warnings) == 1
    assert f"docker {verb}" in warnings[0]
    assert SERVICE in warnings[0]
    assert (service_dir / other_name).read_text() == other_text


@pytest.mark.parametrize(
    ("file_name", "text"),
    [
        pytest.param(f"{SERVICE}.log", LOGS_TEXT, id="logs"),
        pytest.param(f"{SERVICE}_inspect.json", INSPECT_TEXT, id="inspect"),
    ],
)
def test_a_replaced_file_takes_its_mode_from_the_umask(tmp_path, file_name, text):
    saved_file = tmp_path / "logs" / SERVICE / file_name
    saved_file.parent.mkdir(parents=True)
    saved_file.touch()
    saved_file.chmod(0o600)

    previous = os.umask(0o027)
    try:
        collect(tmp_path, FakeDockerExecutor())
    finally:
        os.umask(previous)

    assert saved_file.read_text() == text
    assert stat.S_IMODE(saved_file.stat().st_mode) == 0o640


@pytest.mark.parametrize(("verb", "file_name"), SAVES)
def test_a_failed_cleanup_does_not_hide_why_the_save_failed(
    tmp_path, monkeypatch, verb, file_name
):
    removals = []

    def refuse_removal(path, *args, **kwargs):
        removals.append(str(path))
        raise PermissionError("the removal was refused")

    monkeypatch.setattr(os, "replace", refuse_the_rename_onto(file_name))
    # Both removal calls are refused, so the test holds whichever one the
    # save uses.
    monkeypatch.setattr(os, "unlink", refuse_removal)
    monkeypatch.setattr(pathlib.Path, "unlink", refuse_removal)

    warnings = collect(tmp_path, FakeDockerExecutor())

    save_warnings = [w for w in warnings if f"Could not save docker {verb}" in w]
    assert len(removals) == 1
    assert len(save_warnings) == 1
    assert SERVICE in save_warnings[0]
    assert "the rename was refused" in save_warnings[0]
    assert "the removal was refused" not in save_warnings[0]


@pytest.mark.parametrize(("verb", "file_name"), SAVES)
def test_a_temporary_file_that_cannot_be_removed_is_named_in_a_warning(
    tmp_path, monkeypatch, verb, file_name
):
    removals = []

    def refuse_removal(path, *args, **kwargs):
        removals.append(str(path))
        raise PermissionError("the removal was refused")

    monkeypatch.setattr(os, "replace", refuse_the_rename_onto(file_name))
    monkeypatch.setattr(os, "unlink", refuse_removal)
    monkeypatch.setattr(pathlib.Path, "unlink", refuse_removal)

    warnings = collect(tmp_path, FakeDockerExecutor())

    removal_warnings = [w for w in warnings if f"temporary {verb} file" in w]
    assert len(warnings) == 2
    assert len(removal_warnings) == 1
    assert removals[0] in removal_warnings[0]
    assert SERVICE in removal_warnings[0]
    assert "the removal was refused" in removal_warnings[0]


@pytest.mark.parametrize(("verb", "file_name"), SAVES)
def test_a_temporary_file_already_gone_adds_no_removal_warning(
    tmp_path, monkeypatch, verb, file_name
):
    monkeypatch.setattr(
        os, "replace", refuse_the_rename_onto(file_name, before_refusing=os.remove)
    )

    warnings = collect(tmp_path, FakeDockerExecutor())

    service_dir = tmp_path / "logs" / SERVICE
    assert len(warnings) == 1
    assert f"Could not save docker {verb}" in warnings[0]
    assert "the rename was refused" in warnings[0]
    assert list(service_dir.glob(f".{file_name}.*.tmp")) == []
