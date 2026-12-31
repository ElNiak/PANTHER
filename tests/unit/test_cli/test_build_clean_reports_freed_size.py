"""``panther build clean`` reports how much each build directory held.

Each build directory's size is printed before it is removed, followed by the
total freed. The sizes come from the builder metrics' measurement helper,
which only measures; the clean itself still removes the same trees, and it
creates nothing new, neither a metrics store nor any other entry.

The project root is pinned to a temporary directory, so the command can never
resolve the real checkout and delete its trees.
"""

from click.testing import CliRunner

from panther.cli.commands import build as build_commands

MB = 1024 * 1024


def _fill(directory, size_bytes):
    """Create a directory holding one file of exactly ``size_bytes`` bytes.

    Args:
        directory: Directory to create; missing parents are created too.
        size_bytes: Size of the file written into it.
    """
    directory.mkdir(parents=True)
    (directory / "payload.bin").write_bytes(b"\0" * size_bytes)


def run_clean(project_root, monkeypatch):
    """Run ``panther build clean`` with its project root pinned.

    Args:
        project_root: Directory the command treats as the project root.
        monkeypatch: The pytest fixture used to pin the root.

    Returns:
        The click result.
    """
    monkeypatch.setattr(build_commands, "find_panther_checkout", lambda: project_root)
    return CliRunner().invoke(build_commands.build, ["clean"], obj={})


def test_clean_prints_each_directory_size_and_the_total(tmp_path, monkeypatch):
    root = tmp_path / "project"
    _fill(root / "build", MB)
    _fill(root / "dist", MB // 2)
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    result = run_clean(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert f"Removing {root / 'build'} (1.00 MB)" in result.output
    assert f"Removing {root / 'dist'} (0.50 MB)" in result.output
    assert "Freed 1.50 MB from the build directories." in result.output
    assert not (root / "build").exists()
    assert not (root / "dist").exists()


def test_clean_creates_nothing_new(tmp_path, monkeypatch):
    root = tmp_path / "project"
    _fill(root / "build", 1024)
    (root / "docs").mkdir()
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    result = run_clean(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert sorted(p.name for p in root.iterdir()) == ["docs"]
    assert list(workdir.iterdir()) == []


def test_a_root_without_build_directories_frees_nothing(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()

    result = run_clean(root, monkeypatch)

    assert result.exit_code == 0, result.output
    assert "Removing" not in result.output
    assert "Freed 0.00 MB from the build directories." in result.output
