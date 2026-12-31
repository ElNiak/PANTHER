"""PANTHER's silent broad handlers are pinned or waiting.

A *silent broad handler* is a bare ``except:``, ``except Exception`` or
``except BaseException`` whose body neither logs at WARNING or above nor
re-raises; one that logs at DEBUG is not silent. The Ivy language server and its
plugin use the same definition. Under ``panther/``, every such handler is either
**pinned** (it reports another way, or it is exempt by purpose, and that way is
written beside it in ``PINNED``) or **waiting** (a later change will make it
report, narrow it or remove it, and that change is written beside it in
``WAITING``). Any other fails this suite.

How a handler moves between the sets:

- A handler that is narrowed, loses its ``try``, or now logs at WARNING or
  above or re-raises leaves ``WAITING``.
- A handler that ends up reporting on a channel this check cannot see (a
  printed CLI warning, ``warnings.warn``, a context warning) moves to
  ``PINNED``, with that channel written beside it.
- Every change that adds, removes or moves a broad handler in ``panther/``
  updates both sets in its own commit.

A handler is named by its file (relative to ``panther/``), its enclosing
function and its place among that function's broad handlers, never by line.
The files read are the ``*.py`` files git tracks under ``panther/``. The
panther_ivy submodule is another repository and is not read, and ``tests/`` is
out of scope.

Limits, the plugin's, kept here. Only ``except`` clauses are read, so
``contextlib.suppress(Exception)`` swallows as silently and is not seen. A
handler counts as reporting if its body holds a WARNING log or a raise anywhere,
even on a branch that never runs. ``sys.exit`` is a call, not a raise. The way
written beside an entry is prose that nothing checks.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests._silent_handlers import (
    broad_handler_sites_in_source,
    find_silent_broad_handlers_in_source,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PACKAGE = "panther"
#: The Ivy tester is a git submodule: its files are panther_ivy's, not PANTHER's.
_SUBMODULE = "panther/plugins/services/testers/panther_ivy/"
# A spawn gets no GIT_* variable: one inherited from a git hook would point git
# at another repository or index, and the listing must be of the tree this file
# is in (the plugin's reason, kept).
_GIT_ENV = {
    key: value for key, value in os.environ.items() if not key.startswith("GIT_")
}
_GIT_TIMEOUT_S = 60

#: The ways a pinned handler reports, shared by several entries.
_PRINTS = "prints the error to the console"
_STDERR = "prints the error to stderr"
_ECHOES = "shows the error on the CLI"
_CLI_ERROR = "shows the error as a CLI error message"
_CLI_WARNING_GOES_ON = "shows the error as a CLI warning, checks the next file"
_CONTEXT = "adds the error as a config-context warning"
_VALIDATION = "adds the error to the validation result"
_RETURNS = "returns the error text to its caller"
_RECORDS = "records the error in the result it returns"

#: Silent broad handlers that stay, by file and handler, each with its way of reporting.
PINNED: dict[str, dict[str, str]] = {
    "builder_metrics/cli.py": {
        "cmd_export#1": _STDERR,
        "cmd_export#2": _STDERR,
        "cmd_list#1": _STDERR,
        "cmd_show#1": _STDERR,
    },
    "cli/commands/admin.py": {
        "clean#1": _ECHOES,
        "docker#1": _ECHOES,
        "docker#2": _ECHOES,
        "teardown#1": _ECHOES,
    },
    "cli/commands/config.py": {
        "schema#1": _ECHOES,
    },
    "cli/commands/create.py": {
        "plugin#1": _CLI_ERROR,
        "subplugin#1": _CLI_ERROR,
        "template#1": _CLI_ERROR,
    },
    "cli/commands/ivy_executor.py": {
        "IvyExecutor._docker_image_exists#1": _STDERR,
    },
    "cli/commands/plugins.py": {
        "check_deps#1": _CLI_WARNING_GOES_ON,
        "validate#1": _CLI_WARNING_GOES_ON,
    },
    "cli/commands/tools.py": {
        "status#1": "shows the error as a CLI warning, keeps Not found",
    },
    "cli/commands/tutorial.py": {
        "interactive#1": _CLI_ERROR,
        "run#1": _CLI_ERROR,
    },
    "config/core/components/builders.py": {
        "GlobalConfigBuilder._resolve_environment_variables#1": _CONTEXT,
    },
    "config/core/components/validators.py": {
        "SchemaValidator.validate_against_schema#1": _VALIDATION,
        "validate_config_dict#1": _VALIDATION,
        "validate_config_dict#2": _VALIDATION,
    },
    "config/core/mixins/validation_ops.py": {
        "ValidationOperationsMixin.validate_experiment_config#1": _VALIDATION,
        "ValidationOperationsMixin.validate_experiment_config#2": _VALIDATION,
        "ValidationOperationsMixin.validate_global_config#1": _VALIDATION,
    },
    "core/docker_builder/docker_builder.py": {
        "DockerBuilder.build_image#1": (
            "handle_error, then log_and_raise_build_exception re-raises"
        ),
    },
    "core/exceptions/error_handler_mixin.py": {
        "ErrorHandlerMixin.handle_multiple_errors#1": (
            "handle_error logs it (ERROR by default), errors returns it; R118, 44"
        ),
    },
    "core/experiment_manager.py": {
        "ExperimentManager.initialize_experiments#1": (
            "log_and_reraise logs it at ERROR and re-raises it, wrapped as "
            "ExperimentInitializationError unless it already is one; R118, 44"
        ),
    },
    "core/metrics/metrics_collector.py": {
        "MetricsCollector.record_error#12": (
            "exempt: it guards self.logger.error itself"
        ),
    },
    "core/observer/base/observer_interface.py": {
        "IObserver._add_lazy_file_handler.LazyFileHandler.emit#1": (
            "hands the record to logging's handleError, which prints the error to "
            "stderr"
        ),
    },
    "core/utils/log_statistics_collector.py": {
        "LogStatisticsCollector.record_log_message#1": _PRINTS,
    },
    "core/utils/log_statistics_display.py": {
        "LogStatisticsDisplay._display_loop#1": _PRINTS,
        "LogStatisticsDisplay._print_final_summary#1": _PRINTS,
    },
    "core/utils/log_statistics_handler.py": {
        "BufferedLogStatisticsHandler._flush_buffer#1": _PRINTS,
        "LogStatisticsHandler._enhance_record#1": (
            "exempt: it runs inside Handler.emit"
        ),
        "LogStatisticsHandler.close#1": _PRINTS,
        "LogStatisticsHandler.emit#1": _PRINTS,
        "LogStatisticsHandler.flush#1": _PRINTS,
    },
    "core/utils/log_statistics_reporter.py": {
        "LogStatisticsReporter.export_to_file#1": _PRINTS,
        "LogStatisticsReporter.generate_csv_report#1": _RETURNS,
        "LogStatisticsReporter.generate_json_report#1": _RETURNS,
        "LogStatisticsReporter.generate_text_report#1": _RETURNS,
        "LogStatisticsReporter.print_real_time_stats#1": _PRINTS,
        "LogStatisticsReporter.save_real_time_snapshot#1": _PRINTS,
    },
    "core/utils/logger_factory.py": {
        "_LogFileHandler.emit#1": (
            "hands the record to logging's handleError, which prints the error to "
            "stderr"
        ),
    },
    "plugins/environments/network_environment/mixins/status_monitor.py": {
        "StatusMonitorMixin._check_service_health#1": (
            "returns a FAILED health check carrying the error"
        ),
    },
    "tools/config/panther_config_validator.py": {
        "PantherConfigValidationReport.analyze_file#1": _RECORDS,
        "PantherConfigValidationReport.analyze_file#2": _RECORDS,
    },
    "tools/docs_gen/mkdocs/fix_encoding.py": {
        "fix_tree_encoding#1": _PRINTS,
    },
    "tools/plugins/external_dependency_resolver.py": {
        "ExternalDependencyResolver._run_command#1": _RETURNS,
    },
    "tools/plugins/plugin_creator.py": {
        "create_plugin#1": _PRINTS,
        "create_subplugin#1": _PRINTS,
        "render_jinja_template#1": _PRINTS,
    },
    "tools/plugins/plugin_migration_tool.py": {
        "PluginMigrationTool.migrate_plugins#1": _RECORDS,
        "PluginMigrationTool.scan_plugins#1": _RECORDS,
        "create_cli#1": "prints the error, exits 1",
        "create_cli#2": "prints the error, exits 1",
    },
    "tools/plugins/services/tutorials/tutorial.py": {
        "ServicePluginTutorial.run#1": _PRINTS,
    },
    "webapp/pages/config_builder.py": {
        "_save_config_dialog._do_save#1": "notifies the web UI of the error",
    },
    "webapp/services/config_service.py": {
        "ConfigService.validate_yaml#1": _RETURNS,
    },
}

#: Silent broad handlers that a later change touches, each with that change.
WAITING: dict[str, dict[str, str]] = {
    "builder_metrics/resource_sampler.py": {
        "ResourceSampler._sample_loop#1": (
            "stays broad, since it is in a loop, and reports"
        ),
        "ResourceSampler.get_current_stats#1": "report, keep the {} fallback",
    },
    "core/metrics/metrics_collector.py": {
        "MetricsCollector.record_error#1": "goes with message=",
        "MetricsCollector.record_error#2": "goes with message=",
        "MetricsCollector.record_error#3": "the try goes (it cannot raise)",
        "MetricsCollector.record_error#4": "the try goes (it cannot raise)",
        "MetricsCollector.record_error#5": "report, keep the fallback",
        "MetricsCollector.record_error#6": "goes with details=",
        "MetricsCollector.record_error#7": "goes with details=",
        "MetricsCollector.record_error#8": "report, keep the fallback",
        "MetricsCollector.record_error#9": "report, keep the fallback",
    },
}


def _flatten(sets: dict[str, dict[str, str]]) -> dict[str, str]:
    """Key each entry as ``<file>::<function>#<ordinal>``.

    The file is relative to ``panther/``.
    """
    return {
        f"{path}::{handler}": text
        for path, handlers in sets.items()
        for handler, text in handlers.items()
    }


def _listed_python_files() -> list[str]:
    """Return the tracked ``panther/`` Python files outside the submodule.

    Returns:
        Paths relative to the repository root, sorted.
    """
    done = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--", _PACKAGE],
        cwd=_REPO_ROOT,
        env=_GIT_ENV,
        capture_output=True,
        timeout=_GIT_TIMEOUT_S,
        check=False,
    )
    assert done.returncode == 0, (
        f"git ls-files failed in {_REPO_ROOT}, so the handlers cannot be read: "
        + done.stderr.decode(errors="replace")
    )
    names = [os.fsdecode(name) for name in done.stdout.split(b"\0") if name]
    return sorted(
        name
        for name in names
        if name.endswith(".py")
        and not name.startswith(_SUBMODULE)
        and (_REPO_ROOT / name).is_file()
    )


@dataclass
class _Reading:
    """What one pass over the ``panther/`` files found."""

    files: list[str]
    #: Each silent broad handler's key, mapped to its line for messages.
    silent: dict[str, int]


@pytest.fixture(scope="module")
def reading() -> _Reading:
    """Read every tracked ``panther/`` Python file once for the module."""
    files = _listed_python_files()
    silent: dict[str, int] = {}
    for name in files:
        source = (_REPO_ROOT / name).read_text(encoding="utf-8")
        relative = name[len(_PACKAGE) + 1 :]
        for site in broad_handler_sites_in_source(source, filename=name):
            if site.silent:
                silent[f"{relative}::{site.function}#{site.ordinal}"] = site.line
    return _Reading(files=files, silent=silent)


# --- the definitions kept from ivy-lsp -----------------------------------------


@pytest.mark.parametrize(
    ("body", "silent"),
    [
        ("pass", True),
        ("print('x')", True),
        ("logger.info('x')", True),
        ("logger.debug('x')", False),
        ("logger.warning('x')", False),
        ("logger.error('x')", False),
        ("logger.exception('x')", False),
        ("logger.critical('x')", False),
        ("logging.log(logging.ERROR, 'x')", False),
        ("logging.log(30, 'x')", False),
        ("logging.log(20, 'x')", True),
        ("logging.log(logging.DEBUG, 'x')", False),
        ("raise", False),
    ],
)
def test_the_ivy_lsp_definitions_are_kept(body, silent):
    """Broad, silent and the DEBUG exemption read as in ivy-lsp."""
    source = f"try:\n    compute()\nexcept Exception:\n    {body}\n"
    assert bool(find_silent_broad_handlers_in_source(source)) is silent


def test_a_narrow_handler_is_out_of_scope():
    """A named, narrow exception type is not the rule's business."""
    source = "try:\n    compute()\nexcept OSError:\n    pass\n"
    assert find_silent_broad_handlers_in_source(source) == []


def test_a_tuple_containing_exception_is_broad():
    """``Exception`` inside a tuple of caught types still makes the handler broad."""
    source = "try:\n    compute()\nexcept (OSError, Exception):\n    pass\n"
    assert len(find_silent_broad_handlers_in_source(source)) == 1


# --- how a handler is named ------------------------------------------------------


def test_a_handler_is_named_by_its_innermost_function_and_its_place_in_it():
    """A method carries its class, a nested def its parent; order is source order."""
    source = (
        "try:\n"
        "    setup()\n"
        "except Exception:\n"
        "    pass\n"
        "class Recorder:\n"
        "    def end(self):\n"
        "        try:\n"
        "            write()\n"
        "        except Exception:\n"
        "            pass\n"
        "        try:\n"
        "            flush()\n"
        "        except BaseException:\n"
        "            pass\n"
        "def outer():\n"
        "    def inner():\n"
        "        try:\n"
        "            work()\n"
        "        except Exception:\n"
        "            pass\n"
    )
    sites = broad_handler_sites_in_source(source)
    assert [(site.function, site.ordinal, site.line) for site in sites] == [
        ("<module>", 1, 3),
        ("Recorder.end", 1, 9),
        ("Recorder.end", 2, 13),
        ("outer.inner", 1, 19),
    ]


def test_a_handler_that_reports_keeps_its_place_in_the_count():
    """A handler that warns is counted, so the silent one after it stays second."""
    source = (
        "def f():\n"
        "    try:\n"
        "        a()\n"
        "    except Exception as exc:\n"
        "        logger.warning(str(exc))\n"
        "    try:\n"
        "        b()\n"
        "    except Exception:\n"
        "        pass\n"
    )
    sites = broad_handler_sites_in_source(source)
    assert [(site.ordinal, site.silent) for site in sites] == [(1, False), (2, True)]


# --- the rule over panther/ ------------------------------------------------------


def test_the_reading_covers_panther_and_not_the_submodule(reading: _Reading) -> None:
    """The listing found PANTHER's own files and none of panther_ivy's."""
    assert "panther/core/experiment_manager.py" in reading.files
    assert not [name for name in reading.files if name.startswith(_SUBMODULE)]


def test_every_silent_broad_handler_is_pinned_or_waiting(reading: _Reading) -> None:
    """A silent broad handler that is in neither set fails, naming the ways out."""
    listed = {**_flatten(PINNED), **_flatten(WAITING)}
    unlisted = [
        f"panther/{key.split('::')[0]}:{line}, in {key.split('::')[1]}: a silent "
        + "broad handler. Make it log at WARNING or above, or re-raise; or, if it "
        + f"already reports another way, add {key!r} to PINNED with that way "
        + "written beside it; or, if a planned change will make it report, add it to "
        + "WAITING with that change written beside it."
        for key, line in sorted(reading.silent.items())
        if key not in listed
    ]
    assert not unlisted, "\n".join(unlisted)


def test_every_listed_handler_is_still_a_silent_broad_handler(
    reading: _Reading,
) -> None:
    """A listed key naming no silent broad handler fails: the sets cannot go stale."""
    stale = [
        f"{key}: listed in {name}, but no silent broad handler is there now (it "
        + "reports, it is gone, or it moved to another function or place); "
        + f"remove it from {name}, or rename it to where the handler now sits."
        for name, sets in (("PINNED", PINNED), ("WAITING", WAITING))
        for key in sorted(_flatten(sets))
        if key not in reading.silent
    ]
    assert not stale, "\n".join(stale)


def test_no_handler_is_both_pinned_and_waiting() -> None:
    """A handler either stays or is to change, never both."""
    assert not sorted(set(_flatten(PINNED)) & set(_flatten(WAITING)))


def test_every_entry_says_how_it_reports_or_what_changes_it() -> None:
    """The way or the change written beside an entry is never left blank."""
    blank = [
        key
        for sets in (PINNED, WAITING)
        for key, text in _flatten(sets).items()
        if not text.strip()
    ]
    assert not blank, "\n".join(blank)
