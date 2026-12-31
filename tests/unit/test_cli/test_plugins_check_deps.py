"""`plugins check-deps` and `validate --check-imports` read a plugin directory.

Both commands walk the directory's Python files with the builtin ``list`` and
``Path.glob``. Each case runs the real click command through CliRunner on a
shipped plugin directory, which it only reads.
"""

from pathlib import Path

from click.testing import CliRunner

import panther
from panther.cli.core.main import cli

PING_PONG = Path(panther.__file__).parent / "plugins/services/iut/minip/ping_pong"


def run_plugins(*arguments):
    """Run ``panther plugins`` with the arguments; return exit code and lines."""
    result = CliRunner().invoke(cli, ["plugins", *arguments])
    return result.exit_code, result.output.splitlines()


def test_check_deps_on_a_plugin_directory_lists_its_imports():
    """check-deps on ping_pong's directory succeeds and lists what it imports."""
    exit_code, lines = run_plugins("check-deps", str(PING_PONG))

    assert exit_code == 0, lines
    assert "✅ Available Dependencies:" in lines
    assert "  - pydantic" in lines


def test_validate_with_check_imports_on_a_plugin_directory_succeeds():
    """The validate command with --check-imports checks every import of ping_pong."""
    exit_code, lines = run_plugins("validate", str(PING_PONG), "--check-imports")

    assert exit_code == 0, lines
    assert "✅ Plugin structure is valid" in lines
    assert "✅ All imports are available" in lines


def test_the_listing_command_is_still_called_list():
    """``plugins --help`` still names the listing command ``list``."""
    exit_code, lines = run_plugins("--help")

    assert exit_code == 0, lines
    assert any(line.split()[:1] == ["list"] for line in lines)
