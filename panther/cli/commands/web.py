"""Web Command.

Launch the PANTHER web dashboard (NiceGUI-based).
"""

import ipaddress
import os

import click

from panther.cli.core.base import (
    error_message,
    featured_example,
    handle_errors,
    info_message,
    pass_context_and_setup_logging,
    warning_message,
)

#: Set by ``panther web --reload`` before the server starts. NiceGUI's reloader
#: serves from a child process that re-imports the console script, which
#: imports ``panther.cli.core.main``; that module runs the CLI again when it
#: sees this variable, so the child registers the pages before serving.
#: Never export it in a shell: any process that then imports panther.cli or a
#: module under it runs the CLI on import, with that process's own argv, so
#: ``panther`` and ``python -m panther`` run it twice and
#: ``python -m panther.cli.core.main`` three times.
WEB_RELOAD_CHILD_ENV = "PANTHER_WEB_RELOAD_CHILD"


def _is_loopback(host: str) -> bool:
    """Return True when only this computer can reach a server on ``host``."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def _load_plugin_lists() -> None:
    """Load the plugin list, then run the configuration editor's own search.

    Loading imports every plugin and contacts Docker. All pages share one
    thread, so a page that loads a list holds every open page meanwhile; loaded
    here, both are ready before the first page opens. The one runs after the
    other, never beside it: a plugin that one search is importing while the
    other scans can be missing from the other's list. A load that fails is
    logged, and the start goes on.

    Docker may start later: the next run then contacts it again. The first
    contact sets DOCKER_HOST from the current docker context, which can be
    another one by then, so without a connection the variable is put back.
    """
    from panther.core.docker_builder import DockerBuilder
    from panther.webapp.components.forms.plugin_forms import ensure_plugins_discovered
    from panther.webapp.services.plugin_service import PluginService

    # Not info_message: at the CLI's default level the terminal does not show it
    click.echo(
        "Loading the plugin lists before the pages open. This takes a few "
        "seconds, or about a minute when Docker is running but does not answer."
    )
    docker_host = os.environ.get("DOCKER_HOST")
    for load in (PluginService().list_plugins, ensure_plugins_discovered):
        try:
            load()
        except SystemExit as error:
            # sys.exit() in a plugin is no Exception, so the loads let it through
            warning_message(
                "A plugin called sys.exit() as it was imported "
                f"(exit code {error.code})."
            )
    if not DockerBuilder.is_built() or DockerBuilder.get_instance().client is None:
        if docker_host is None:
            os.environ.pop("DOCKER_HOST", None)
        else:
            os.environ["DOCKER_HOST"] = docker_host


@featured_example("panther web --port 8080")
@click.command()
@click.option(
    "--host",
    default="127.0.0.1",
    help=(
        "Host to bind to (default: 127.0.0.1). There is no login: on another "
        "address, anyone who reaches it can start experiments."
    ),
)
@click.option(
    "--port", "-p", default=8080, type=int, help="Port to serve on (default: 8080)"
)
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True),
    default=None,
    help="Preload an experiment config YAML.",
)
@click.option(
    "--output-dir",
    "-o",
    default="outputs",
    type=click.Path(),
    help="Output directory for experiment results.",
)
@click.option("--reload", is_flag=True, help="Enable auto-reload for development.")
@handle_errors
@pass_context_and_setup_logging
def web(ctx, host, port, config, output_dir, reload):
    """Launch PANTHER web dashboard.

    Starts a NiceGUI-based web interface for experiment configuration,
    launching, monitoring, and result browsing.

    \b
    Examples:

    \b
        panther web                          # Start on localhost:8080
        panther web -p 3000                  # Custom port
        panther web -c experiment.yaml       # Preload config
        panther web --reload                 # Dev mode with hot reload
    """  # noqa: D301
    try:
        from nicegui import ui
    except ImportError:
        error_message(
            "Web dependencies not installed. " 'Install with: pip install -e ".[web]"'
        )
        raise click.Abort()

    from panther.webapp.app import create_app

    info_message(f"Starting PANTHER web dashboard at http://{host}:{port}")
    if not _is_loopback(host):
        warning_message(
            f"There is no login: anyone who reaches {host}:{port} can start "
            "experiments on this computer."
        )
    create_app(config_path=config, output_dir=output_dir)
    # With --reload this process only watches the files: its child serves the
    # pages. The child runs this command too, with the marker set
    if not reload or os.environ.get(WEB_RELOAD_CHILD_ENV):
        _load_plugin_lists()
    if reload:
        os.environ[WEB_RELOAD_CHILD_ENV] = "1"
    ui.run(
        host=host,
        port=port,
        reload=reload,
        title="PANTHER Dashboard",
        show=False,
    )
