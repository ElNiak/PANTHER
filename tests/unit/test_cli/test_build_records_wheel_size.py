"""``panther build package`` records the built wheel's size.

After a wheel build that exits 0, the newest ``panther_net-*.whl`` in
``dist/`` is measured and one ``builder`` record carrying ``artifact.dist_mb``
is written to the builder metrics store, ``.panther-metrics/`` in the current
working directory. A failed build records nothing, and a store that cannot be
written gives a warning while the build goes on to install.

The project root is pinned to a temporary directory and every command the
build would run is replaced by a fake that creates the wheel when the wheel
build runs, so no pip or build process ever starts.
"""

import json
import sys

import pytest
from click.testing import CliRunner

from panther.cli.commands import build as build_commands

MB = 1024 * 1024
WHEEL = "panther_net-1.2.1-py3-none-any.whl"


class FakeCommands:
    """Stand in for ``run_command``: answer each known command, refuse others."""

    def __init__(self, project_root, build_exit=0):
        """Remember where the wheel goes and what the wheel build returns.

        Args:
            project_root: The pinned project root.
            build_exit: The exit code the wheel build returns.
        """
        self.project_root = project_root
        self.build_exit = build_exit
        self.calls = []

    def __call__(self, cmd, cwd=None, **kwargs):
        """Answer one command as the real one would, without running it.

        Args:
            cmd: The command, as ``run_command`` receives it.
            cwd: The command's working directory.
            **kwargs: Any other ``run_command`` argument.

        Returns:
            The command's exit code.
        """
        self.calls.append(list(cmd))
        assert cmd[0] == sys.executable, cmd
        args = list(cmd[1:])
        if args[:2] == ["-m", "build"]:
            if self.build_exit == 0:
                dist = self.project_root / "dist"
                dist.mkdir(exist_ok=True)
                (dist / WHEEL).write_bytes(b"\0" * (MB // 4))
            return self.build_exit
        if args[:2] == ["-m", "pip"] and args[2] in ("install", "uninstall"):
            return 0
        pytest.fail(f"unexpected command: {cmd}")


def run_package(project_root, monkeypatch, fake):
    """Run ``panther build package`` with its root pinned and its commands faked.

    Args:
        project_root: Directory the command treats as the project root.
        monkeypatch: The pytest fixture used to pin the root and the commands.
        fake: The stand-in for ``run_command``.

    Returns:
        The click result.
    """
    monkeypatch.setattr(build_commands, "find_panther_checkout", lambda: project_root)
    monkeypatch.setattr(build_commands, "run_command", fake)
    return CliRunner().invoke(build_commands.build, ["package"], obj={})


def read_records(store):
    """Return every record of every JSON Lines file in ``store``.

    Args:
        store: The builder metrics store directory.

    Returns:
        The records, in file order.
    """
    records = []
    for path in sorted(store.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            records.append(json.loads(line))
    return records


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    """Run in an empty working directory, where the metrics store goes."""
    path = tmp_path / "cwd"
    path.mkdir()
    monkeypatch.chdir(path)
    return path


def test_a_built_wheel_gives_one_builder_record(tmp_path, monkeypatch, workdir):
    root = tmp_path / "project"
    root.mkdir()
    fake = FakeCommands(root)

    result = run_package(root, monkeypatch, fake)

    assert result.exit_code == 0, result.output
    records = read_records(workdir / ".panther-metrics")
    assert len(records) == 1, records
    record = records[0]
    assert record["type"] == "builder"
    assert record["metrics"] == {"artifact.dist_mb": 0.25}
    assert record["tags"] == {"artifact.dist_mb": {"wheel": WHEEL}}


def test_an_unwritable_store_warns_and_the_build_goes_on(
    tmp_path, monkeypatch, workdir
):
    root = tmp_path / "project"
    root.mkdir()
    fake = FakeCommands(root)
    warnings = []
    monkeypatch.setattr(
        build_commands,
        "warning_message",
        lambda message, *a, **k: warnings.append(message),
    )
    workdir.chmod(0o555)
    try:
        result = run_package(root, monkeypatch, fake)
    finally:
        workdir.chmod(0o755)

    assert result.exit_code == 0, result.output
    assert ["-m", "pip", "install"] in [call[1:4] for call in fake.calls]
    assert any(
        "could not record the wheel size" in w.lower() for w in warnings
    ), warnings
    assert list(workdir.iterdir()) == []


def test_a_failed_build_records_nothing(tmp_path, monkeypatch, workdir):
    root = tmp_path / "project"
    root.mkdir()
    fake = FakeCommands(root, build_exit=1)

    result = run_package(root, monkeypatch, fake)

    assert result.exit_code == 1, result.output
    assert ["-m", "build"] in [call[1:3] for call in fake.calls]
    assert list(workdir.iterdir()) == []
