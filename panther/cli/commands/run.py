"""Run Command.

Execute PANTHER experiments with enhanced user experience and error handling.
"""

import contextlib
import datetime
import logging
import signal
import sys
import threading
from pathlib import Path
from typing import Any, Iterator, List, Optional, Tuple

import click
import yaml
from click.core import ParameterSource
from click.utils import PacifyFlushWrapper
from termcolor import colored

from panther.cli.core.base import (
    error_message,
    featured_example,
    handle_errors,
    info_message,
    pass_context_and_setup_logging,
    success_message,
    warning_message,
)


@contextlib.contextmanager
def _signals_stop_the_run() -> Iterator[None]:
    """Let a SIGTERM or a SIGHUP stop the block as Ctrl-C does.

    The first one raises ``SystemExit`` with 128 plus the signal's number, so
    that the run unwinds and cleans up. Once a stop has begun, by either signal
    or by Ctrl-C, a later one does nothing until the block exits. Ctrl-C raises
    ``KeyboardInterrupt`` every time, as it does without this, so that one
    pressed during the clean-up ends it.

    A signal is taken only where its handler is Python's default one, so one
    that was ignored when PANTHER started, as ``nohup`` ignores SIGHUP, stays
    ignored; the handlers go back when the block exits, and a signal that
    arrives meanwhile, while its handler is still this one, is raised once
    they are back. On a thread other than the main one, where Python sets no
    handler, nothing is taken.

    Yields:
        None.
    """
    stopping = going_back = False
    held_back: List[int] = []

    def exit_for(signum: int) -> BaseException:
        if signum == signal.SIGINT:
            return KeyboardInterrupt()
        return SystemExit(128 + signum)

    def stop(signum: int, _frame: Any) -> None:
        # It writes nothing: the terminal may be gone, and a failed write
        # would be raised in place of the stop
        nonlocal stopping
        first, stopping = not stopping, True
        if signum != signal.SIGINT and not first:
            return
        if not going_back:
            raise exit_for(signum)
        held_back.append(signum)

    replaced = {}
    try:
        try:
            if threading.current_thread() is threading.main_thread():
                for name, default in (
                    ("SIGINT", signal.default_int_handler),
                    ("SIGTERM", signal.SIG_DFL),
                    ("SIGHUP", signal.SIG_DFL),
                ):
                    # Windows has no SIGHUP
                    signum = getattr(signal, name, None)
                    if signum is None or signal.getsignal(signum) != default:
                        continue
                    # Noted first, for a signal that arrives in between. A
                    # function, never SIG_IGN, which the docker commands of the
                    # clean-up would inherit
                    replaced[signum] = default
                    signal.signal(signum, stop)
            yield
        finally:
            # Inside the outer block, so that a signal that is raised just
            # before this is set does not keep the handlers from going back
            going_back = True
    finally:
        # Again, for a signal that was raised just before the line above
        going_back = True
        # SIGINT, taken first, goes back last: its own handler raises, which
        # would leave the others behind
        for signum, handler in reversed(list(replaced.items())):
            signal.signal(signum, handler)
        if held_back:
            raise exit_for(held_back[0])


def _written_report(experiment_manager: Optional[Any]) -> Optional[Path]:
    """Return the experiment report a manager's cleanup wrote, if there is one.

    Args:
        experiment_manager: The run's ``ExperimentManager``, or None when none
            was built.

    Returns:
        The path of the experiment directory's EXPERIMENT_REPORT.md when that
        file exists, otherwise None (the Markdown report can be switched off).
    """
    if experiment_manager is None:
        return None
    report = experiment_manager.experiment_dir / "EXPERIMENT_REPORT.md"
    return report if report.is_file() else None


@contextlib.contextmanager
def _without_file_handlers(logger: logging.Logger) -> Iterator[None]:
    """Keep a logger's file handlers off it while the block runs.

    A run's last line is for the console: experiment.log got its copy before
    cleanup. Cleanup releases that file last, but a release that fails
    part-way, such as a close that raises on a full disk, leaves the file on
    some loggers, and the line would reach the log a second time or end in a
    logging error. The handlers go back on the logger when the block exits.

    Args:
        logger: The logger whose file handlers stay off.

    Yields:
        None.
    """
    files = [
        handler
        for handler in logger.handlers
        if isinstance(handler, logging.FileHandler)
    ]
    for handler in files:
        logger.removeHandler(handler)
    try:
        yield
    finally:
        for handler in files:
            logger.addHandler(handler)


def _tell_failed_teardowns(experiment_manager: Optional[Any]) -> None:
    """Print one line per failed teardown: test, environment, error, way out.

    The lines are printed, not logged: a configuration whose logging level is
    ERROR would hide a warning, and nothing else on the console says that a
    test which passed may have left containers behind.

    Args:
        experiment_manager: The run's ``ExperimentManager``, or None when none
            was built.
    """
    if experiment_manager is None:
        return
    for failure in experiment_manager.failed_teardowns():
        told = (
            f"Teardown of test '{failure['test']}' ({failure['environment']}) "
            f"failed: {failure['error']}"
        )
        if failure["command"]:
            told += f". Remove what is left with: {failure['command']}"
        click.echo(colored(f"⚠️  {told}", "yellow"))


def _metrics_section_with_flags(
    ctx: click.Context, metrics_config: Any, enable_metrics: bool, metrics_interval: int
) -> Any:
    """Return the metrics section with the metrics flags given on the command line.

    A flag left at its default leaves the section's value; one given on the
    command line replaces it.

    Args:
        ctx: The run command's click context.
        metrics_config: The loaded global config's metrics section.
        enable_metrics: The --enable-metrics/--disable-metrics value.
        metrics_interval: The --metrics-interval value.

    Returns:
        A copy of the section, with the given flags' values.
    """
    updates = {}
    if ctx.get_parameter_source("enable_metrics") == ParameterSource.COMMANDLINE:
        updates["enabled"] = enable_metrics
    if ctx.get_parameter_source("metrics_interval") == ParameterSource.COMMANDLINE:
        updates["collection_interval"] = metrics_interval
    return metrics_config.model_copy(update=updates)


def _names_a_docker_host(config: str) -> bool:
    """Return whether a configuration file names the Docker server to use.

    Read before the configuration is loaded, and never an error: what is wrong
    with the file is for the loader to say. Only a regular file is read, since
    a pipe can be read once only; its position is put back, which the loader
    shares when the path is /dev/stdin on some systems. A file that does not
    hold the key's name is not parsed, since a large one takes seconds.

    Args:
        config: The configuration file's path.

    Returns:
        True if its docker section has a docker_host_override that names one.
    """
    from panther.core.docker_builder.docker_builder import usable_docker_host

    try:
        if not Path(config).is_file():
            return False
        with open(config, encoding="utf-8") as file:
            start = file.tell()
            try:
                text = file.read()
            finally:
                file.seek(start)
        if "docker_host_override" not in text:
            return False
        section = (yaml.safe_load(text) or {}).get("docker") or {}
        return usable_docker_host(section.get("docker_host_override")) is not None
    except Exception as e:
        logging.getLogger(__name__).debug(
            "Could not read a Docker server from %s: %s", config, e
        )
        return False


def _load_configuration(
    ctx: click.Context, config: str, test_name: Optional[str]
) -> Tuple[Any, Any, List[float]]:
    """Load the configuration for a run or a dry run.

    The command-line options that override the file are applied, and with a
    test name the experiment keeps only that test.

    Args:
        ctx: The run command's click context.
        config: The configuration file's path.
        test_name: The --test value, or None to keep every test.

    Returns:
        The global config, the experiment config, and the seconds each
        configuration load took.

    Raises:
        click.Abort: If the configuration has no test of that name; an error
            line has named the tests it has.
        Exception: Any error of ConfigurationManager.load_full_config, such as
            its ValueError for a section it refuses.
    """
    from panther.config import ConfigurationManager
    from panther.config.core.utils import extract_cli_overrides
    from panther.core.docker_builder.docker_builder import DockerBuilder

    # Build CLI overrides (CLI > YAML > Pydantic defaults)
    cli_overrides = extract_cli_overrides(ctx)

    # The manager contacts Docker before it reads the file. When the file names
    # another server, the one contacted now is not the one the run uses
    names_a_host = _names_a_docker_host(config)
    with DockerBuilder.quiet_contact() if names_a_host else contextlib.nullcontext():
        manager = ConfigurationManager()
    global_config, experiment_config = manager.load_full_config(
        config, cli_overrides=cli_overrides
    )

    if test_name:
        selected = experiment_config.get_test_by_name(test_name)
        if selected is None:
            names = ", ".join(f"'{test.name}'" for test in experiment_config.tests)
            error_message(
                f"No test named '{test_name}' in {config}. Its tests: {names}"
            )
            raise click.Abort()
        experiment_config.tests = [selected]

    return global_config, experiment_config, manager.config_load_durations


def _check_plugins(global_config: Any, experiment_config: Any) -> None:
    """Check the experiment's plugins as an experiment manager does at its start.

    Args:
        global_config: The loaded global config.
        experiment_config: The loaded experiment config.

    Raises:
        PluginValidationError: If a plugin is missing or of the wrong type, in
            the words the experiment manager refuses it in.
    """
    from panther.core.exceptions.experiment_exceptions import PluginValidationError
    from panther.plugins.plugin_manager import PluginManager

    is_valid, errors = PluginManager(
        global_config=global_config
    ).validate_experiment_plugins(experiment_config)
    if not is_valid:
        raise PluginValidationError(
            "Plugin validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
        )


def _record_config_loads(metrics_collector: Any, durations: List[float]) -> None:
    """Record the configuration loads on the run's metrics collector.

    Each load becomes a config_load_duration timing, and their number the
    config_loads_total counter, both in the config_loading phase.

    Args:
        metrics_collector: The run's MetricsCollector.
        durations: Seconds each configuration load took.
    """
    from panther.core.metrics import MetricType, Phase

    for duration in durations:
        metrics_collector.record_metric(
            "config_load_duration",
            MetricType.TIMING,
            duration,
            phase=Phase.CONFIG_LOADING,
            component="ConfigurationManager",
        )
    metrics_collector.increment_counter(
        "config_loads_total",
        value=len(durations),
        phase=Phase.CONFIG_LOADING,
        component="ConfigurationManager",
    )


@featured_example("panther run --config experiment.yaml")
@click.command()
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True),
    required=True,
    help="Path to experiment configuration file",
)
@click.option(
    "--output-dir",
    "-o",
    type=click.Path(),
    default="outputs",
    help="Output directory for experiment results (default: outputs)",
)
@click.option("--experiment-name", help="Override experiment name from configuration")
@click.option(
    "--test",
    "test_name",
    metavar="NAME",
    help="Run only the test with this name from the configuration",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Load and check the configuration as a run does, without running it",
)
@click.option("--verbose", "-v", is_flag=True, help="Enable verbose output")
# Plugin directories group
@click.option(
    "--exec-env-dir",
    type=click.Path(exists=True, file_okay=False),
    help="Custom execution environment plugin directory",
)
@click.option(
    "--net-env-dir",
    type=click.Path(exists=True, file_okay=False),
    help="Custom network environment plugin directory",
)
@click.option(
    "--iut-dir",
    type=click.Path(exists=True, file_okay=False),
    help="Custom IUT plugin directory",
)
@click.option(
    "--tester-dir",
    type=click.Path(exists=True, file_okay=False),
    help="Custom tester plugin directory",
)
# Metrics options group
@click.option(
    "--enable-metrics/--disable-metrics",
    default=False,
    help=(
        "Turn metrics collection on or off, for the experiment's collector and "
        "the metrics observer alike. Given, it wins over the configuration; "
        "without it, a top-level 'metrics: {enabled: true}' in the "
        "configuration turns the collector on. The export lands in the "
        "experiment folder's metrics/"
    ),
)
@click.option(
    "--metrics-output-dir",
    type=click.Path(),
    default="outputs",
    help=(
        "Base directory of the metrics collector's working state, when "
        "--enable-metrics or a top-level 'metrics: {enabled: true}' turns "
        "metrics on; the final export lands in the experiment folder's "
        "metrics/ during cleanup (default: outputs)"
    ),
)
@click.option(
    "--metrics-interval",
    type=click.IntRange(1, 3600),
    default=1,
    help="Metrics collection interval in seconds (default: 1)",
)
@click.option(
    "--metrics-disable-resource-monitoring",
    is_flag=True,
    help=(
        "Disable resource monitoring in metrics collection; this also leaves "
        "out each test's CPU and memory figures"
    ),
)
# Docker user mapping options
@click.option(
    "--docker-run-as-host",
    is_flag=True,
    help="Run containers with host user ID for volume mount compatibility",
)
@click.option("--docker-user-id", type=int, help="Custom user ID to use in containers")
@click.option(
    "--docker-group-id", type=int, help="Custom group ID to use in containers"
)
@click.option(
    "--docker-user-name",
    default="panther",
    help="Username for custom user creation (default: panther)",
)
@click.option(
    "--force-build/--no-force-build",
    default=None,
    help="Force rebuild Docker images without cache (overrides YAML force_build_docker_image)",
)
@click.option(
    "--no-docker-cache",
    is_flag=True,
    default=False,
    help="Force rebuild AND skip Docker layer cache entirely (implies --force-build)",
)
@_signals_stop_the_run()
@handle_errors
@pass_context_and_setup_logging
def run(
    ctx,
    config,
    output_dir,
    experiment_name,
    test_name,
    dry_run,
    verbose,
    exec_env_dir,
    net_env_dir,
    iut_dir,
    tester_dir,
    enable_metrics,
    metrics_output_dir,
    metrics_interval,
    metrics_disable_resource_monitoring,
    docker_run_as_host,
    docker_user_id,
    docker_group_id,
    docker_user_name,
    force_build,
    no_docker_cache,
):
    """Execute PANTHER experiments with specified configuration.

    Runs protocol analysis and testing experiments using Docker-based
    environments. Supports multiple network configurations, plugin
    systems, and comprehensive metrics collection.

    \b
    Key Features:
    🚀 Experiment execution with comprehensive logging
    🐋 Docker-based isolated testing environments
    📊 Optional metrics collection and reporting
    🔧 Plugin system for custom implementations
    ⚙️  Flexible configuration management

    \b
    Configuration:
    The experiment configuration file defines:
    • Network environment (localhost, docker-compose, shadow-ns)
    • Protocol implementations to test
    • Test scenarios and parameters
    • Plugin configurations
    • Output settings

    \b
    Examples:

    \b
        # Basic experiment execution
        panther run --config experiment.yaml

    \b
        # With custom output directory
        panther run --config tests/quic.yaml --output-dir results/

    \b
        # Dry run to validate configuration
        panther run --config experiment.yaml --dry-run

    \b
        # With metrics collection (or set 'metrics: {enabled: true}'
        # at the configuration's top level)
        panther run --config experiment.yaml --enable-metrics

    \b
        # Custom Docker user mapping
        panther run --config experiment.yaml --docker-run-as-host

    \b
        # Override experiment name
        panther run --config experiment.yaml --experiment-name "custom-test"

    \b
        # Run one test of the configuration
        panther run --config experiment.yaml --test "QUIC handshake"

    \b
    Plugin Directories:
    Use custom plugin directories to extend PANTHER functionality:
    • --exec-env-dir: Execution environment plugins
    • --net-env-dir: Network environment plugins
    • --iut-dir: Implementation Under Test plugins
    • --tester-dir: Protocol tester plugins

    \b
    Stopping a run:
    While a test runs, Ctrl-C, a kill (SIGTERM) or a closed terminal
    (SIGHUP) ends the run: the test's logs are saved, its containers,
    volumes and network are removed, and the report is written. That
    can take longer than the time limit of the program that sent the
    signal. During that clean-up, SIGKILL or a Ctrl-C (a second one,
    if Ctrl-C began it) ends it and leaves what was not yet removed;
    another kill (SIGTERM or SIGHUP) of PANTHER changes nothing;
    closing the terminal then can still cut the docker command of
    that moment.

    \b
    Metrics Collection:
    The experiment's collector, and with it the export, is on when
    --enable-metrics is given or the configuration sets a top-level
    'metrics: {enabled: true}'; a --enable-metrics or
    --disable-metrics given on the command line wins over the
    configuration. The export lands in the experiment folder's
    metrics/. When on, collects comprehensive metrics including:
    • Resource usage (CPU, memory, network)
    • Test execution timing
    • Protocol-specific measurements
    • Docker container statistics
    """  # noqa: D301
    # Enhanced logging setup
    verbose = verbose or ctx.obj.get("verbose", False)

    if verbose:
        info_message(f"Starting PANTHER experiment with config: {config}")

    # Validate output directory
    output_dir = Path(output_dir)
    if not output_dir.exists():
        output_dir.mkdir(parents=True, exist_ok=True)
        if verbose:
            info_message(f"Created output directory: {output_dir}")

    # Show configuration summary
    if verbose:
        click.echo(colored("📋 Experiment Configuration:", "blue", attrs=["bold"]))
        click.echo(f"   📄 Config file: {config}")
        click.echo(f"   📁 Output directory: {output_dir}")
        if experiment_name:
            click.echo(f"   🏷️  Experiment name: {experiment_name}")
        if dry_run:
            click.echo(f"   🔍 Mode: {colored('DRY RUN', 'yellow', attrs=['bold'])}")
        click.echo()

    # Dry run mode information
    if dry_run:
        info_message(
            "DRY-RUN MODE: Analyzing experiment configuration without execution"
        )
        click.echo()

    # Bound once the manager is built: a failure line names its report
    experiment_manager = None
    try:
        if dry_run:
            click.echo(colored("🔍 DRY RUN - Configuration Analysis:", "yellow"))

            # A refusal ends in the handlers below, in the run's words, with two
            # exceptions: a refused plugin's line names no report, and an
            # ImportError keeps the plain "Experiment execution failed"
            global_config, experiment_config, _ = _load_configuration(
                ctx, config, test_name
            )
            _check_plugins(global_config, experiment_config)

            click.echo(f"   ✓ Config file: {config} (valid YAML)")
            tests = experiment_config.tests
            click.echo(f"   ✓ Found {len(tests)} test configuration(s)")
            for i, test in enumerate(tests):
                click.echo(f"   ✓ Test {i+1}: {test.name}")
                click.echo(f"      - {len(test.services)} service(s) configured")
                if test.iterations > 1:
                    click.echo(
                        f"      - runs {test.iterations} times, one run "
                        "after the other"
                    )

            click.echo(f"   ✓ Output directory: {global_config.paths.output_dir}")
            metrics_config = _metrics_section_with_flags(
                ctx, global_config.metrics, enable_metrics, metrics_interval
            )
            if metrics_config.enabled:
                click.echo(
                    "   ✓ Metrics: on; the export lands in the experiment "
                    "folder's metrics/"
                )
            click.echo("   ✓ Experiment ready to execute")

            info_message("Dry run completed - configuration is valid")
            return

        else:
            click.echo(colored("🚀 Executing PANTHER experiment...", "green"))

            try:
                from panther.core.experiment_manager import ExperimentManager
                from panther.core.utils.logger_factory import LoggerFactory

                info_message("Loading configuration...")

                global_config, experiment_config, config_load_durations = (
                    _load_configuration(ctx, config, test_name)
                )

                # The metrics observer samples the machine by a setting of its
                # own, so the option switches that off too. A null section has
                # no observer and stays null
                observer_metrics = global_config.observers.metrics
                if metrics_disable_resource_monitoring and observer_metrics is not None:
                    observer_metrics.collect_system_metrics = False

                # The metrics section starts the experiment's collector; a
                # metrics flag given on the command line wins over it
                metrics_config = _metrics_section_with_flags(
                    ctx, global_config.metrics, enable_metrics, metrics_interval
                )
                metrics_collector = metrics_config.start_collector(
                    experiment_name or Path(config).stem,
                    metrics_output_dir,
                    resource_monitoring=not metrics_disable_resource_monitoring,
                )
                # The manager's cleanup finalizes the collector; until a
                # manager is built to take it over, the finally below does
                try:
                    if metrics_collector is not None:
                        _record_config_loads(metrics_collector, config_load_durations)
                        # Known only now: the loaded section may turn metrics on
                        if verbose:
                            enabled = colored("ENABLED", "green", attrs=["bold"])
                            click.echo(f"   📊 Metrics: {enabled}")
                            click.echo(
                                "   📈 Metrics export: the experiment folder's "
                                "metrics/"
                            )

                    info_message("Initializing experiment manager...")

                    # Initialize experiment manager with context manager so
                    # cleanup() (including metrics export) always runs.
                    with ExperimentManager(
                        global_config=global_config,
                        experiment_name=experiment_name,
                        metrics_collector=metrics_collector,
                        dry_run=False,
                    ) as experiment_manager:
                        # Initialize experiments with experiment config
                        info_message("🔧 Initializing experiment...")
                        experiment_manager.initialize_experiments(experiment_config)

                        # Execute the experiment
                        info_message("🚀 Running tests...")
                        success = experiment_manager.run_tests()
                        # Any failed test fails the run, though another passed
                        failed = experiment_manager.failed_test_count
                        total = experiment_manager.passed_test_count + failed
                        # A run that counted failed tests says how many
                        verdict = (
                            f"Experiment execution finished: {failed} of {total} "
                            "tests failed"
                            if failed > 0
                            else "Experiment execution encountered errors"
                        )

                        if success and failed == 0:
                            success_message("All experiments completed successfully")
                        else:
                            # Into experiment.log only, before cleanup
                            # releases it; the console line follows once
                            # cleanup is done
                            with LoggerFactory.quiet_console(logging.CRITICAL + 1):
                                if success:
                                    warning_message(verdict)
                                else:
                                    error_message(verdict)
                finally:
                    if metrics_collector is not None and experiment_manager is None:
                        metrics_collector.finalize()

                # A failure is told once the cleanup has written the report
                if not success or failed > 0:
                    report = _written_report(experiment_manager)
                    told = verdict if report is None else f"{verdict}; see {report}"
                    if success:
                        # Some tests passed: the run still exits 1. The line
                        # is the console's, also when cleanup could not take
                        # experiment.log off the "cli" logger, the one
                        # warning_message writes through
                        with _without_file_handlers(LoggerFactory.get_logger("cli")):
                            warning_message(told)
                    else:
                        error_message(told)
                    raise click.Abort()

            except ImportError as e:
                error_message(
                    f"PANTHER installation is incomplete: ExperimentManager could not "
                    f"be imported ({e}). Please run 'panther build dev' "
                    f"(or 'python panther_builder.py package-dev') to install all dependencies."
                )
                raise click.Abort()

    except click.Abort:
        # Each abort above was already told; it carries no message of its own
        raise
    except Exception as e:
        # The manager's cleanup has run by now, so its report is written
        report = _written_report(experiment_manager)
        if report is not None:
            error_message(f"Experiment execution failed: {e}; see {report}")
        else:
            error_message(f"Experiment execution failed: {e}")
        if ctx.obj.get("debug", False):
            import traceback

            click.echo(traceback.format_exc(), err=True)
        raise click.Abort()
    finally:
        # The run's last lines, however it ended; after a Ctrl-C the cancel
        # line of the command's error handler follows. No exit code changes,
        # not even when they cannot be printed
        try:
            _tell_failed_teardowns(experiment_manager)
        except Exception as e:
            logging.getLogger("cli").debug("Could not name the failed teardowns: %s", e)
            if isinstance(e, BrokenPipeError):
                # The lines stay in the buffer: Python's flush at exit would
                # fail on them too, and end the run with exit code 120
                sys.stdout = PacifyFlushWrapper(sys.stdout)


# Make run the main command, not a group
# The main experiment execution command


# Separate status command (can be added to main CLI if needed)
@click.command("status")
@click.option("--experiment-name", help="Show status for specific experiment")
@click.option(
    "--output-dir",
    "-o",
    type=click.Path(exists=True),
    default="outputs",
    help="Output directory to check (default: outputs)",
)
@handle_errors
@pass_context_and_setup_logging
def status(ctx, experiment_name, output_dir):
    """Show status of running or completed experiments.

    Displays information about experiment execution status,
    progress, and results location.
    """
    output_dir = Path(output_dir)

    click.echo(colored("📊 Experiment Status", "blue", attrs=["bold"]))
    click.echo()

    if experiment_name:
        click.echo(f"🔍 Checking status for experiment: {experiment_name}")
    else:
        click.echo("🔍 Checking all experiments")

    # Check for experiment directories
    if output_dir.exists():
        experiment_dirs = [d for d in output_dir.iterdir() if d.is_dir()]

        if experiment_dirs:
            click.echo(
                f"📁 Found {len(experiment_dirs)} experiment(s) in {output_dir}:"
            )
            click.echo()

            for exp_dir in experiment_dirs:
                # Check for completion indicators
                log_file = exp_dir / "experiment.log"
                config_file = exp_dir / "experiment_config.yaml"

                if log_file.exists():
                    status_icon = "✅"
                    status_text = colored("Completed", "green")
                else:
                    status_icon = "🔄"
                    status_text = colored("In Progress", "yellow")

                click.echo(f"  {status_icon} {exp_dir.name}: {status_text}")

                if config_file.exists():
                    click.echo(f"     📄 Config: {config_file}")
                if log_file.exists():
                    click.echo(f"     📝 Log: {log_file}")
                click.echo()
        else:
            info_message(f"No experiments found in {output_dir}")
    else:
        error_message(f"Output directory not found: {output_dir}")


@click.command("list-experiments")
@click.option(
    "--output-dir",
    "-o",
    type=click.Path(),
    default="outputs",
    help="Output directory to list (default: outputs)",
)
@click.option("--verbose", "-v", is_flag=True, help="Show detailed information")
@handle_errors
def list_experiments(output_dir, verbose):
    """List all experiments in output directory.

    Shows comprehensive list of all experiment runs with
    timestamps, status, and result information.
    """
    output_dir = Path(output_dir)

    click.echo(colored("📋 Experiment History", "blue", attrs=["bold"]))
    click.echo()

    if not output_dir.exists():
        info_message(f"Output directory does not exist: {output_dir}")
        return

    experiment_dirs = sorted(
        [d for d in output_dir.iterdir() if d.is_dir()],
        key=lambda x: x.stat().st_mtime,
        reverse=True,
    )

    if not experiment_dirs:
        info_message(f"No experiments found in {output_dir}")
        return

    click.echo(f"📁 Found {len(experiment_dirs)} experiment(s):")
    click.echo()

    for exp_dir in experiment_dirs:
        # Get experiment info
        config_file = exp_dir / "experiment_config.yaml"
        log_file = exp_dir / "experiment.log"

        # Determine status
        if log_file.exists():
            status_icon = "✅"
            status_text = colored("Completed", "green")
        else:
            status_icon = "🔄"
            status_text = colored("In Progress", "yellow")

        # Get timestamp
        timestamp = exp_dir.stat().st_mtime
        dt = datetime.datetime.fromtimestamp(timestamp)
        time_str = dt.strftime("%Y-%m-%d %H:%M:%S")

        click.echo(f"{status_icon} {colored(exp_dir.name, 'cyan', attrs=['bold'])}")
        click.echo(f"   Status: {status_text}")
        click.echo(f"   Created: {time_str}")

        if verbose:
            if config_file.exists():
                click.echo(f"   Config: {config_file}")
            if log_file.exists():
                click.echo(f"   Log: {log_file}")

            # Show file count
            files = list(exp_dir.rglob("*"))
            file_count = len([f for f in files if f.is_file()])
            click.echo(f"   Files: {file_count}")

        click.echo()
