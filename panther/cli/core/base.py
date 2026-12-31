"""Base utilities and decorators for CLI commands.

Provides common patterns used across all PANTHER CLI commands including
error handling, logging setup, shared options, and project-level helpers.
"""

import contextlib
import io
import logging
import os
import stat
import subprocess
import sys
from functools import wraps
from pathlib import Path
from typing import Callable, Iterator, TextIO, cast

import click
from packaging.utils import canonicalize_name
from termcolor import colored

FEATURED_EXAMPLE_ATTR = "_panther_featured_example"

# The project name in PANTHER's own pyproject.toml
PANTHER_PACKAGE = "panther-net"


def featured_example(example_text: str):
    """Attach a featured example to a command for top-level help."""

    def decorator(cmd):
        setattr(cmd, FEATURED_EXAMPLE_ATTR, example_text)
        return cmd

    return decorator


class PantherGroup(click.Group):
    """Custom Click Group that auto-generates an Examples section from commands."""

    def format_help(self, ctx, formatter):
        """Format help text with auto-generated Examples section."""
        super().format_help(ctx, formatter)
        examples = []
        for name in sorted(self.list_commands(ctx)):
            cmd = self.get_command(ctx, name)
            if cmd and hasattr(cmd, FEATURED_EXAMPLE_ATTR):
                examples.append(getattr(cmd, FEATURED_EXAMPLE_ATTR))
        if examples:
            formatter.write("\n")
            with formatter.section("Examples"):
                for ex in examples:
                    formatter.write(f"  {ex}\n")
            formatter.write("\n  Use 'panther COMMAND --help' for details.\n")


def common_options(func: Callable) -> Callable:
    """Decorator that adds common options to CLI commands.

    Adds frequently used options like --config, --verbose that are
    shared across multiple PANTHER commands.

    Args:
        func: CLI command function to decorate

    Returns:
        Decorated function with common options added
    """

    @click.option(
        "--config", "-c", type=click.Path(exists=True), help="Configuration file path"
    )
    @click.option("--verbose", "-v", is_flag=True, help="Enable verbose output")
    @click.option(
        "--dry-run", is_flag=True, help="Show what would be executed without running"
    )
    @wraps(func)
    def wrapper(*args, **kwargs):
        return func(*args, **kwargs)

    return wrapper


def handle_errors(func: Callable) -> Callable:
    """Decorator for consistent error handling across commands.

    Provides unified error handling for common exceptions like
    KeyboardInterrupt, subprocess errors, and unexpected exceptions.
    Preserves legacy CLI exit codes for shell script compatibility.
    The console lines go to stderr, the traceback that ``--debug`` adds
    included: stdout may carry a command's machine-readable result.

    Args:
        func: CLI command function to decorate

    Returns:
        Decorated function with error handling
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        import sys

        try:
            return func(*args, **kwargs)
        except KeyboardInterrupt:
            click.echo(colored("⚠️  Operation cancelled by user", "yellow"), err=True)
            sys.exit(130)
        except subprocess.CalledProcessError as e:
            click.echo(colored(f"❌ Command failed: {e}", "red"), err=True)
            sys.exit(1)
        except FileNotFoundError as e:
            click.echo(colored(f"❌ File not found: {e}", "red"), err=True)
            sys.exit(1)
        except PermissionError as e:
            click.echo(colored(f"❌ Permission denied: {e}", "red"), err=True)
            sys.exit(1)
        except click.exceptions.Abort as e:
            # Click's prompts turn Ctrl-C and end of input into an Abort raised
            # from None inside that exception's handler: end the prompt's line,
            # then say Aborted! as Click does (Click itself prints no line
            # ending first). Any other abort was told by the command, and has
            # no text of its own, an abort a command raises in its own handler
            # of either exception included
            if e.__suppress_context__ and isinstance(
                e.__context__, (KeyboardInterrupt, EOFError)
            ):
                click.echo(err=True)
                click.echo("Aborted!", err=True)
            sys.exit(1)
        except Exception as e:
            ctx = click.get_current_context(silent=True)
            debug = ctx.obj.get("debug", False) if ctx and ctx.obj else False

            if debug:
                with error_on_stderr():
                    logging.error(f"❌ Error: {e}", exc_info=True)
            else:
                click.echo(colored(f"❌ Error: {e}", "red"), err=True)
            sys.exit(1)

    return wrapper


def setup_logging(debug: bool = False, verbose: bool = False) -> None:
    """Configure logging based on debug and verbose flags.

    Uses LoggerFactory when available, falls back to basic logging. The level
    a flag sets is marked ``level_from_cli``, so a run's configured level does
    not replace it on the consoles; the log files take the run's level, but
    while ``debug_file_logging`` is on (its default) the files of PANTHER's
    own loggers take DEBUG, or the run's level when it is more verbose.
    Without a flag the level is WARNING until a run's
    configuration sets one, and the mark an earlier flagged call in the same
    process left is cleared.

    Args:
        debug: Enable debug-level logging
        verbose: Enable info-level logging
    """
    try:
        from panther.core.utils.logger_factory import LoggerFactory

        # Use LoggerFactory default configuration - format comes from factory defaults
        if debug:
            LoggerFactory.initialize(
                {
                    "level": "DEBUG",
                    "enable_colors": True,
                    "level_from_cli": True,
                }
            )
        elif verbose:
            LoggerFactory.initialize(
                {
                    "level": "INFO",
                    "enable_colors": True,
                    "level_from_cli": True,
                }
            )
        else:
            LoggerFactory.initialize(
                {
                    "level": "WARNING",
                    "enable_colors": True,
                    "level_from_cli": False,
                }
            )
    except ImportError:
        # Fallback to basic logging if LoggerFactory is not available
        # Use consistent format across all modes
        format_str = "%(asctime)s [%(levelname)s] - %(name)s - %(message)s"

        if debug:
            level = logging.DEBUG
        elif verbose:
            level = logging.INFO
        else:
            level = logging.WARNING

        logging.basicConfig(
            level=level, format=format_str, handlers=[logging.StreamHandler()]
        )


class DroppingStream(io.TextIOBase):
    """A text stream that drops what it is given, for a process with no stderr."""

    def write(self, text: str) -> int:
        """Drop ``text``.

        Args:
            text: The text to drop.

        Returns:
            The number of characters dropped.
        """
        return len(text)


@contextlib.contextmanager
def result_on_stdout(machine: bool) -> Iterator[None]:
    """Keep stdout for a command's machine-readable result while the block runs.

    When ``machine`` is true, PANTHER's console log lines go to stderr inside
    the block, those of loggers made while the command runs included, so the
    CLI messages (``info_message`` and the others) go there too. When there is
    no stderr (``sys.stderr`` is None, as under ``2>&-`` in a shell), those
    lines are dropped. When ``machine`` is false, nothing changes.

    Args:
        machine: Whether the command writes a machine-readable result to stdout.

    Yields:
        None.
    """
    if not machine:
        yield
        return

    from panther.core.utils.logger_factory import LoggerFactory

    # console_to takes None for "no block runs", which logs to stdout
    stderr = sys.stderr if sys.stderr is not None else cast(TextIO, DroppingStream())
    with LoggerFactory.console_to(stderr):
        yield


@contextlib.contextmanager
def error_on_stderr() -> Iterator[None]:
    """Send the console lines about a failed command to stderr while the block runs.

    stdout may carry a command's machine-readable result, whose own
    :func:`result_on_stdout` block has ended by now. When stdout cannot take the
    text it still holds (its reader has gone, or the disk is full), that text is
    given up and stdout is closed: a later flush, the one at Python's exit
    included, would fail again and hide the error or the exit code.

    Yields:
        None.
    """
    if sys.stdout is not None and not sys.stdout.closed:
        try:
            sys.stdout.flush()
        except OSError:
            # Closing flushes once more, and closes the stream all the same
            with contextlib.suppress(OSError):
                sys.stdout.close()
    with result_on_stdout(True):
        yield


def pass_context_and_setup_logging(func: Callable) -> Callable:
    """Decorator that passes context and sets up logging.

    Combines context passing with logging setup based on debug/verbose flags.

    Args:
        func: CLI command function to decorate

    Returns:
        Decorated function with context and logging setup
    """

    @click.pass_context
    @wraps(func)
    def wrapper(ctx, *args, **kwargs):
        # Setup logging based on context
        debug = ctx.obj.get("debug", False)
        verbose = kwargs.get("verbose", False) or ctx.obj.get("verbose", False)
        setup_logging(debug, verbose)

        return func(ctx, *args, **kwargs)

    return wrapper


_MESSAGE_STYLES = {
    "success": ("✅ ", "info"),
    "info": ("ℹ️  ", "info"),
    "warning": ("⚠️  ", "warning"),
    "error": ("❌ ", "error"),
}


def _cli_message(message: str, style: str) -> None:
    """Log a prefixed CLI message through LoggerFactory, or plain logging if absent."""
    prefix, log_level = _MESSAGE_STYLES[style]
    formatted = f"{prefix}{message}"
    try:
        from panther.core.utils.logger_factory import LoggerFactory

        logger = LoggerFactory.get_logger("cli")
        getattr(logger, log_level)(formatted)
    except ImportError:
        import logging

        getattr(logging, log_level)(formatted)


def success_message(message: str) -> None:
    """Display a success message."""
    _cli_message(message, "success")


def info_message(message: str) -> None:
    """Display an informational message."""
    _cli_message(message, "info")


def warning_message(message: str) -> None:
    """Display a warning message."""
    _cli_message(message, "warning")


def error_message(message: str) -> None:
    """Display an error message."""
    _cli_message(message, "error")


# ── Project-level helpers shared across CLI commands ─────────────────


def find_project_root() -> Path:
    """Find the project root directory (where pyproject.toml lives)."""
    current = Path.cwd()
    for parent in [current, *current.parents]:
        if (parent / "pyproject.toml").exists():
            return parent
    return current


def read_panther_project(project_root: Path) -> dict:
    """Read the project table of PANTHER's own pyproject.toml.

    Args:
        project_root: The directory that holds pyproject.toml.

    Returns:
        The table, whose name is PANTHER's in any spelling.

    Raises:
        ImportError: If this Python has no TOML reader.
        OSError: If pyproject.toml cannot be read.
        ValueError: If it is not valid TOML or is not PANTHER's.
    """
    try:  # Python 3.11 and later
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:  # pip brings its own copy
            from pip._vendor import tomli as tomllib

    text = (project_root / "pyproject.toml").read_text(encoding="utf-8")
    project = tomllib.loads(text).get("project", {})
    if not isinstance(project, dict):
        raise ValueError("its project is not a table")
    name = project.get("name")
    if not isinstance(name, str):
        raise ValueError("it gives no project name")
    if canonicalize_name(name) != PANTHER_PACKAGE:
        raise ValueError(f"it names the project {name!r}")
    return project


def find_panther_checkout() -> Path:
    """Find PANTHER's source folder, or stop the command.

    For a command that deletes, installs or writes in the folder it finds. The
    folder is the one ``find_project_root`` gives. When its pyproject.toml is
    missing, cannot be read or is another project's, the command ends here: an
    error names the folder and says where to start.

    Returns:
        The folder, whose pyproject.toml is PANTHER's.

    Raises:
        SystemExit: With code 1, if the folder is not PANTHER's, or if nothing
            can tell.
    """
    root = find_project_root()
    try:
        read_panther_project(root)
        return root
    except FileNotFoundError:
        reason = "neither it nor a folder above it has a pyproject.toml"
    except ImportError:
        reason = (
            "its pyproject.toml cannot be read, because this Python has no TOML "
            "reader: install tomli"
        )
    except OSError as exc:
        reason = f"its pyproject.toml cannot be read: {exc}"
    except ValueError as exc:
        reason = f"its pyproject.toml does not name {PANTHER_PACKAGE}: {exc}"
    error_message(
        f"Stopped, and nothing was changed: {root} cannot be taken for PANTHER's "
        f"source folder ({reason}). Start this command in a checkout of PANTHER's "
        f"source, where pyproject.toml names the project {PANTHER_PACKAGE}, or in a "
        "folder below it that belongs to no other project. An installed PANTHER "
        "alone does not have that folder."
    )
    sys.exit(1)


def rmtree_onerror(func, path, _exc_info):
    """Handle permission errors during shutil.rmtree."""
    try:
        os.chmod(path, stat.S_IRWXU)
        func(path)
    except PermissionError:
        subprocess.run(["xattr", "-c", path], capture_output=True)
        os.chmod(path, stat.S_IRWXU)
        func(path)


def run_command(cmd, cwd=None):
    """Run a command, echo it, and return the exit code."""
    if not cmd:
        click.echo("Error: Empty command provided", err=True)
        return 1
    click.echo(f"Running: {' '.join(str(c) for c in cmd)}")
    try:
        result = subprocess.run(cmd, cwd=cwd, check=True, capture_output=False)
        return result.returncode
    except subprocess.CalledProcessError as e:
        return e.returncode
    except FileNotFoundError:
        click.echo(f"Error: Command not found: {cmd[0]}", err=True)
        return 1
