"""Plugins Command - Plugin discovery and management."""

import inspect
import json
import shlex
import traceback
import types
import typing
from pathlib import Path
from typing import (
    Annotated,
    Literal,
    NewType,
    Optional,
    ParamSpec,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

import click
from termcolor import colored

from panther.cli.core.base import (
    DroppingStream,
    error_message,
    featured_example,
    handle_errors,
    info_message,
    pass_context_and_setup_logging,
    result_on_stdout,
    success_message,
    warning_message,
)
from panther.plugins.core.structures.plugin_type import PluginType

# Get valid plugin type choices from enum
plugin_type_choices = [pt.value for pt in PluginType] + ["all"]


@featured_example("panther plugins list")
@click.group()
def plugins():
    r"""Plugin discovery and management.

    Comprehensive plugin management tools for discovering, validating,
    and managing PANTHER's extensive plugin ecosystem.

    \b
    Key Features:
    🔍 Plugin discovery and scanning
    📋 Plugin listing with filtering options
    🔧 Parameter inspection and documentation
    ✅ Plugin validation and dependency checking
    📊 Multiple output formats (table, JSON, simple)

    \b
    Plugin Types:
    🔌 IUT (Implementation Under Test): QUIC, HTTP, and other protocol implementations
    🧪 Testers: Formal verification and testing tools
    🌐 Network Environment: Docker Compose, localhost, Shadow simulation
    ⚡ Execution Environment: Profiling, debugging, and monitoring tools

    \b
    Common Workflows:
      # List all plugins
      panther plugins list

      # List plugins by type
      panther plugins list --type iut

      # Get plugin parameters
      panther plugins params picoquic --type iut

      # Validate plugin structure
      panther plugins validate /path/to/plugin

      # Scan for new plugins
      panther plugins scan --directory custom/plugins

    Use 'panther plugins COMMAND --help' for detailed information on each command.
    """
    pass


def _registered_protocols():
    """Return the protocols registered with ``@register_protocol``, as list entries.

    Each entry is a ``PluginMetadata`` of type ``protocol`` named as its
    registration names it (``quic``, not the registry id ``client_server:quic``).
    Its version is the registration's ``version`` when it declares one, else its
    default protocol version. It lists its own name as its only protocol, so
    ``--protocol`` keeps it, and its declared capabilities, so ``--capability``
    reads them.

    Returns:
        The entries, sorted by name, and each protocol's class keyed
        ``"<name>:protocol"``, as the JSON listing looks classes up.
    """
    from panther.plugins.core.plugin_decorators import get_protocol_plugins
    from panther.plugins.core.structures.plugin_metadata import PluginMetadata

    entries = []
    classes = {}
    for protocol_class, registration in get_protocol_plugins().values():
        name = registration["name"]
        entries.append(
            PluginMetadata(
                name=name,
                type=PluginType.PROTOCOL.value,
                path=Path(inspect.getfile(protocol_class)),
                version=(
                    registration.get("version")
                    or registration.get("default_version")
                    or ""
                ),
                description=registration.get("description", ""),
                author=registration.get("author", ""),
                supported_protocols=[name],
                capabilities=list(registration.get("capabilities", [])),
                tags=list(registration.get("tags", [])),
            )
        )
        # Keyed by bare name: two categories registering one name would share a
        # class here (none do).
        classes[f"{name}:{PluginType.PROTOCOL.value}"] = protocol_class
    entries.sort(key=lambda entry: entry.name)
    return entries, classes


@plugins.command("list")
@click.option(
    "--type",
    type=click.Choice(plugin_type_choices),
    default="all",
    help="Filter plugins by type",
)
@click.option(
    "--format",
    type=click.Choice(["table", "json", "simple"]),
    default="table",
    help="Output format",
)
@click.option("--show-path", is_flag=True, help="Include plugin file paths in output")
@click.option(
    "--capability",
    metavar="NAME",
    default=None,
    help="Keep only plugins that declare this capability, ignoring case (e.g. 0rtt)",
)
@click.option(
    "--protocol",
    metavar="NAME",
    default=None,
    help=(
        "Keep only plugins that support this protocol, ignoring case (e.g. "
        "quic); plugins that declare no protocol, such as environments, are kept"
    ),
)
@handle_errors
@pass_context_and_setup_logging
def list_plugins(
    ctx,
    type: str,
    format: str,
    show_path: bool,
    capability: Optional[str],
    protocol: Optional[str],
):
    """List available plugins by type.

    Discovers and displays all available plugins in the PANTHER ecosystem
    with filtering options and multiple output formats.

    \b
    Plugin Types:
    📦 iut: Implementation Under Test plugins (picoquic, aioquic, etc.)
    🧪 tester: Testing and verification tools (panther_ivy)
    🌐 network_environment: Network simulation environments
    ⚡ execution_environment: Profiling and debugging tools
    📜 protocol: Protocols registered with @register_protocol (quic, bgp, ...)
    🔌 all: Show plugins from all categories

    \b
    Output Formats:
    📋 table: Formatted table with name, type, version, description
    📄 json: JSON format for programmatic processing, with each plugin's
       loaded class ("class", or null when it was not loaded)
    📝 simple: Simple name (type) listing

    \b
    Filters (combined with --type; --capability and --protocol ignore case):
    🧩 --capability NAME: plugins that declare the capability.
    🔗 --protocol NAME: plugins that support the protocol, plus the
       plugins that declare no protocol.
    With --type protocol, --capability reads each protocol's declared
    capabilities and --protocol keeps the protocol of that name.
    When nothing matches, json prints [] and the other formats print a
    line naming the filters applied.

    \b
    Examples:

    \b
        # List all plugins in table format
        panther plugins list

    \b
        # List only IUT plugins
        panther plugins list --type iut

    \b
        # IUTs that support 0-RTT
        panther plugins list --type iut --capability 0rtt

    \b
        # Plugins that can run a QUIC test
        panther plugins list --protocol quic

    \b
        # Registered protocols
        panther plugins list --type protocol

    \b
        # JSON output for scripting
        panther plugins list --format json

    \b
        # Simple listing with paths
        panther plugins list --format simple --show-path
    """  # noqa: D301
    machine = format in ("json", "simple")
    with result_on_stdout(machine):
        verbose = ctx.obj.get("verbose", False)

        if verbose:
            info_message(f"Listing plugins: type={type}, format={format}")

        # Enhanced display header; on stderr when stdout carries the result
        click.echo(
            colored("🔍 PANTHER Plugin Discovery", "blue", attrs=["bold"]), err=machine
        )
        if type != "all":
            click.echo(
                f"📦 Type: {colored(type.upper(), 'yellow', attrs=['bold'])}",
                err=machine,
            )
        click.echo(f"📊 Format: {format}", err=machine)
        click.echo(err=machine)

        try:
            # Initialize plugin discovery
            from panther.plugins.plugin_manager import PluginManager

            # Show progress for plugin discovery; the bar takes no file for
            # stdout, so with no stderr a machine format gives it one that drops
            progress_file = None
            if machine:
                progress_file = click.get_text_stream("stderr") or DroppingStream()
            with click.progressbar(
                length=3,
                label="Discovering plugins",
                show_eta=False,
                show_percent=False,
                file=progress_file,
            ) as bar:
                bar.update(1)  # Initialize plugin manager

                discovery = PluginManager()
                base_plugin_dir = (
                    Path(__file__).parent.parent.parent.parent / "panther" / "plugins"
                )

                if verbose:
                    click.echo(
                        f"🔍 Scanning for plugins in: {base_plugin_dir}", err=machine
                    )

                # Discover plugins first
                discovery.discover_plugins()
                bar.update(1)  # Scan plugins

                # Get plugins based on filter
                protocol_classes = {}
                if type == "all":
                    plugins = []
                    for plugin_type in PluginType:
                        plugins.extend(discovery.get_plugins_by_type(plugin_type.value))
                elif type == PluginType.PROTOCOL.value:
                    plugins, protocol_classes = _registered_protocols()
                else:
                    plugins = discovery.get_plugins_by_type(type)

                # Both filters ignore case: the case-folded argument goes through the
                # metadata's own checks (every shipped plugin declares lower-case
                # names), and a plugin that declares a name in another case is
                # matched by comparing that name case-folded.
                if capability:
                    wanted = capability.casefold()
                    plugins = [
                        p
                        for p in plugins
                        if p.has_capability(wanted)
                        or any(c.casefold() == wanted for c in p.capabilities)
                    ]

                if protocol:
                    wanted = protocol.casefold()
                    supporting = {
                        p.name for p in discovery.get_plugins_by_protocol(wanted)
                    }
                    plugins = [
                        p
                        for p in plugins
                        if p.name in supporting
                        or any(n.casefold() == wanted for n in p.supported_protocols)
                    ]

                bar.update(1)  # Format output

            # An empty result stays visible: JSON prints an empty array below, and
            # the other formats print one line (through click.echo, which the
            # console log level cannot hide) naming the filters applied. Under
            # simple that line goes to stderr, so stdout holds only rows.
            if not plugins and format != "json":
                applied = [
                    f"--{option} {shlex.quote(value)}"
                    for option, value in (
                        ("type", None if type == "all" else type),
                        ("capability", capability),
                        ("protocol", protocol),
                    )
                    if value
                ]
                if applied:
                    click.echo(f"No plugins match {' '.join(applied)}", err=machine)
                else:
                    click.echo("No plugins found", err=machine)
                return

            # Display plugins
            if format == "json":
                loaded_classes = {
                    **discovery.plugin_factory.get_cached_classes(),
                    **protocol_classes,
                }
                plugin_data = []
                for plugin in plugins:
                    plugin_type = getattr(plugin.type, "value", plugin.type)
                    # The same "<name>:<type>" key PluginFactory caches classes under
                    # (PluginFactory._load_plugin_class).
                    plugin_class = loaded_classes.get(f"{plugin.name}:{plugin_type}")
                    plugin_info = {
                        "name": plugin.name,
                        "type": plugin.type,
                        "version": plugin.version,
                        "description": plugin.description,
                        "class": (
                            f"{plugin_class.__module__}.{plugin_class.__qualname__}"
                            if plugin_class is not None
                            else None
                        ),
                    }
                    if show_path:
                        plugin_info["path"] = str(plugin.path)
                    plugin_data.append(plugin_info)
                click.echo(json.dumps(plugin_data, indent=2))

            elif format == "simple":
                for plugin in plugins:
                    if show_path:
                        click.echo(f"{plugin.name} ({plugin.type}) - {plugin.path}")
                    else:
                        click.echo(f"{plugin.name} ({plugin.type})")

            else:  # table format
                click.echo(f"\n📦 Found {len(plugins)} plugin(s):")
                click.echo("-" * 80)

                if show_path:
                    click.echo(
                        f"{'Name':<20} {'Type':<20} {'Version':<10} {'Path':<25}"
                    )
                else:
                    click.echo(
                        f"{'Name':<20} {'Type':<20} {'Version':<10} {'Description':<25}"
                    )
                click.echo("-" * 80)

                for plugin in plugins:
                    if show_path:
                        path_str = str(plugin.path)
                        path_display = (
                            path_str[-22:] + "..." if len(path_str) > 25 else path_str
                        )
                        click.echo(
                            f"{plugin.name:<20} {plugin.type:<20} {plugin.version:<10} {path_display:<25}"
                        )
                    else:
                        description = (
                            plugin.description[:22] + "..."
                            if len(plugin.description) > 25
                            else plugin.description
                        )
                        click.echo(
                            f"{plugin.name:<20} {plugin.type:<20} {plugin.version:<10} {description:<25}"
                        )

                click.echo("-" * 80)

            success_message("Plugin discovery completed")

        except Exception as e:
            error_message(f"Plugin listing failed: {e}")
            if ctx.obj.get("debug", False):
                click.echo(traceback.format_exc(), err=True)
            raise click.Abort()


@plugins.command()
@click.argument("plugin_name")
@click.option(
    "--type",
    type=click.Choice([pt for pt in plugin_type_choices if pt != "all"]),
    help="Plugin type (taken from discovery; when given, it must match)",
)
@click.option(
    "--protocol",
    help="Protocol name, shown in the header and the JSON output (it filters nothing)",
)
@click.option(
    "--format",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Output format for parameters",
)
@handle_errors
@pass_context_and_setup_logging
def params(
    ctx, plugin_name: str, type: Optional[str], protocol: Optional[str], format: str
):
    """Display configuration parameters for a specific plugin.

    Shows detailed parameter information including types, default values,
    and descriptions for configuring plugin behavior.

    \b
    Parameter Information:
    🔧 Parameter name and type (string, int, bool, etc.)
    📋 Default values and valid ranges
    📝 Detailed descriptions and usage notes

    \b
    Examples:

    \b
        # Show all picoquic parameters
        panther plugins params picoquic

    \b
        # Show parameters for specific type
        panther plugins params aioquic --type iut

    \b
        # JSON output for automation
        panther plugins params mvfst --format json

    \b
    Plugin Type:
    The plugin's type comes from plugin discovery. When --type is given
    and differs from it, the command stops and names the plugin's type.
    An unknown plugin name lists the known plugins, or, when plugin
    discovery found no plugins, says so instead.
    """  # noqa: D301
    machine = format == "json"
    with result_on_stdout(machine):
        verbose = ctx.obj.get("verbose", False)

        if verbose:
            info_message(f"Getting parameters for plugin: {plugin_name}")

        # The header, the notices and the stop lines go to stderr under json
        click.echo(
            colored(f"🔧 Plugin Parameters: {plugin_name}", "blue", attrs=["bold"]),
            err=machine,
        )
        if type:
            click.echo(f"📦 Type: {type}", err=machine)
        if protocol:
            click.echo(f"🌐 Protocol: {protocol}", err=machine)
        click.echo(f"📊 Format: {format}", err=machine)
        click.echo(err=machine)

        try:
            from panther.config import ConfigurationManager

            config_loader = ConfigurationManager(
                debug_override=ctx.obj.get("debug", False)
            )

            # The plugin's type comes from discovery, which also imports every plugin
            # module, so each plugin's config model is in the schema registry.
            metadata = config_loader.get_plugin_metadata(plugin_name)
            if metadata is None:
                discovered = config_loader.discover_plugins()
                if not discovered:
                    click.echo(
                        "Plugin discovery found no plugins, "
                        f"so '{plugin_name}' cannot be looked up",
                        err=machine,
                    )
                    raise click.Abort()
                known = ", ".join(sorted(discovered))
                click.echo(
                    f"Unknown plugin '{plugin_name}'. Known plugins: {known}",
                    err=machine,
                )
                raise click.Abort()

            plugin_type = metadata["type"]
            if type and type != plugin_type:
                click.echo(
                    f"Plugin '{plugin_name}' has type {plugin_type}, not {type}",
                    err=machine,
                )
                raise click.Abort()

            click.echo(
                f"📋 Parameters for plugin: {plugin_name} ({plugin_type})", err=machine
            )

            config_model = config_loader.get_plugin_schemas().get(plugin_name)
            params = _model_parameters(config_model) if config_model else {}

            if format == "json":
                click.echo(
                    json.dumps(
                        {
                            "plugin": plugin_name,
                            "type": plugin_type,
                            "protocol": protocol,
                            "parameters": params,
                        },
                        indent=2,
                    )
                )
            elif params:
                click.echo("\n🔧 Available Parameters:")
                click.echo("-" * 50)
                for param_name, param_info in params.items():
                    default = (
                        "(required)"
                        if param_info["required"]
                        else param_info["default"]
                    )
                    click.echo(f"  {param_name} ({param_info['type']})")
                    click.echo(f"    Default: {default}")
                    click.echo(f"    Description: {param_info['description']}")
                    click.echo()
            else:
                click.echo("No configuration parameters are registered for this plugin")

            success_message(f"Parameter information displayed for {plugin_name}")

        except click.Abort:
            raise
        except Exception as e:
            error_message(f"Parameter lookup failed: {e}")
            if ctx.obj.get("debug", False):
                click.echo(traceback.format_exc(), err=True)
            raise click.Abort()


def _model_parameters(config_model) -> dict:
    """Describe each field of a plugin's pydantic config model.

    Args:
        config_model: The plugin's config model class.

    Returns:
        For each field name, its type name, whether it is required, its default
        (as JSON-ready data, or None when required) and its description.
    """
    from pydantic_core import to_jsonable_python

    params = {}
    for field_name, field in config_model.model_fields.items():
        type_name = _type_name(field.annotation)
        required = field.is_required()
        default = (
            None
            if required
            else to_jsonable_python(
                field.get_default(call_default_factory=True), fallback=str
            )
        )
        params[field_name] = {
            "type": type_name,
            "required": required,
            "default": default,
            "description": field.description or "No description",
        }
    return params


def _type_name(annotation) -> str:
    """Spell a field's type without module paths.

    ``Optional[<module path>.AuxiliaryNetworkConfig]`` reads
    ``Optional[AuxiliaryNetworkConfig]`` and a ``NewType`` reads by its own
    name. A builtin generic such as ``list[str]`` or ``tuple[()]`` keeps its
    arguments, and one from a module reads by its bare name:
    ``collections.deque[()]`` reads ``deque[()]``. An argument list written as
    a list, for a ``Callable`` or a ``ParamSpec`` generic, reads in brackets:
    ``Hook[[]]``, ``Hook[[int, str]]``, and the shorthand ``Hook[int]`` reads
    ``Hook[[int]]``. ``None`` reads ``None``, a type variable of any kind reads
    by its name with no ``~``, and an unpacked type, written with a star or with
    ``typing.Unpack``, reads with a star: ``*deque[int]``, ``*Ts``.
    ``Annotated`` metadata and ``Literal`` values read as their ``repr``, so a
    class used as ``Annotated`` metadata keeps its module path. A pydantic
    generic model is a class of its own for each argument and keeps the name
    pydantic gives it: ``Box[NoneType]``.

    Args:
        annotation: The field's type annotation, or one of its arguments.

    Returns:
        The type's name, with each argument spelt the same way.
    """
    if isinstance(annotation, (list, tuple)):
        return f"[{', '.join(_type_name(arg) for arg in annotation)}]"
    if annotation is Ellipsis:
        return "..."
    if annotation is type(None):
        return "None"
    # typing has TypeVarTuple from Python 3.11 on; its repr is ~Ts on Python 3.15.
    named = (type, NewType, TypeVar, ParamSpec, getattr(typing, "TypeVarTuple", type))
    # type() and not isinstance(): on Python 3.10 the alias tuple[()] passes as
    # a type, and typing_extensions' Unpack[X] as a TypeVar.
    if issubclass(type(annotation), named):
        return annotation.__name__
    origin = get_origin(annotation)
    args = get_args(annotation)
    if isinstance(annotation, types.GenericAlias) and getattr(
        annotation, "__unpacked__", False
    ):
        # *deque[int], Python 3.11 and later: spell the alias without its star.
        return f"*{_type_name(types.GenericAlias(origin, annotation.__args__))}"
    if not args:
        # A generic alias written with an empty argument list, such as
        # tuple[()] or collections.deque[()] (a builtin, standard-library or
        # user class subscripted with ()), keeps no argument: its text ends in
        # its bare name and the brackets. An alias of an origin with no name,
        # or a string argument, keeps its whole text.
        text = str(annotation)
        if hasattr(origin, "__name__") and text.endswith("[()]"):
            return text.rsplit(".", 1)[-1]
        return text.replace("typing.", "")
    if origin is getattr(typing, "Unpack", None):
        # Python 3.11 and later. Unpack[X] means what *X means: read both with
        # the star.
        return f"*{_type_name(args[0])}"
    if origin is Annotated:
        metadata = ", ".join(repr(arg) for arg in args[1:])
        return f"Annotated[{_type_name(args[0])}, {metadata}]"
    if origin is Literal:
        return f"Literal[{', '.join(repr(arg) for arg in args)}]"
    if origin is types.UnionType:
        return " | ".join(_type_name(arg) for arg in args)
    if origin is Union:
        members = [arg for arg in args if arg is not type(None)]
        if len(args) == 2 and len(members) == 1:
            return f"Optional[{_type_name(members[0])}]"
        return f"Union[{', '.join(_type_name(arg) for arg in args)}]"
    head = str(annotation).split("[", 1)[0].rsplit(".", 1)[-1]
    if origin is tuple and args == ((),):
        # Python 3.10 gives Tuple[()] the single argument (), its empty marker.
        # Python 3.10 only: later versions give Tuple[()] no argument at all.
        return f"{head}[()]"
    return f"{head}[{', '.join(_type_name(arg) for arg in args)}]"


@plugins.command()
@click.option(
    "--directory",
    type=click.Path(exists=True, file_okay=False),
    help="Custom directory to scan for plugins",
)
@click.option("--recursive", is_flag=True, help="Scan directories recursively")
@handle_errors
@pass_context_and_setup_logging
def scan(ctx, directory: Optional[Path], recursive: bool):
    """Scan directories for available plugins.

    Performs a comprehensive scan of plugin directories to discover
    new or updated plugins and their metadata.

    \b
    Scan Features:
    🔍 Automatic plugin discovery and metadata extraction
    📁 Custom directory scanning support
    🔄 Recursive directory traversal
    📊 Plugin count and type statistics
    ✅ Plugin validation during discovery

    \b
    Examples:

    \b
        # Scan default plugin directories
        panther plugins scan

    \b
        # Scan custom directory
        panther plugins scan --directory /path/to/custom/plugins

    \b
        # Recursive scan
        panther plugins scan --recursive

    \b
        # Scan external plugin repository
        panther plugins scan --directory ~/my-panther-plugins --recursive

    \b
    Discovery Process:
    1. Scan specified directories for Python files
    2. Parse plugin metadata and structure
    3. Validate plugin syntax and dependencies
    4. Categorize plugins by type and functionality
    5. Report discovered plugins with version information
    """  # noqa: D301
    verbose = ctx.obj.get("verbose", False)

    if directory:
        scan_path = directory
    else:
        scan_path = Path(__file__).parent.parent.parent.parent / "panther" / "plugins"

    if verbose:
        info_message(f"Scanning for plugins in: {scan_path}")

    click.echo(colored("🔍 PANTHER Plugin Scanner", "blue", attrs=["bold"]))
    click.echo(f"📁 Scan Path: {scan_path}")
    click.echo(f"🔄 Recursive: {'Yes' if recursive else 'No'}")
    click.echo()

    try:
        from panther.plugins.core.plugin_discovery import PluginDiscovery
        from panther.plugins.core.structures.plugin_metadata import PluginMetadata

        # Show progress for scanning
        with click.progressbar(
            length=4, label="Scanning for plugins", show_eta=False, show_percent=False
        ) as bar:
            bar.update(1)  # Initialize scanner

            discovery = PluginDiscovery([str(scan_path)])
            plugins_dict = discovery.discover_plugins()

            bar.update(1)  # Scan directories
            bar.update(1)  # Parse metadata
            bar.update(1)  # Complete

        total_plugins = sum(len(plugins) for plugins in plugins_dict.values())
        click.echo(f"✅ Scan complete. Found {total_plugins} plugin(s):")

        for plugin_type, plugin_names in plugins_dict.items():
            if plugin_names:
                click.echo(f"\n📦 {plugin_type.upper()} Plugins ({len(plugin_names)}):")
                for plugin_name in plugin_names:
                    plugin_info: PluginMetadata = discovery.get_plugin(plugin_name)
                    version = (
                        plugin_info.get("version", "unknown")
                        if plugin_info
                        else "unknown"
                    )
                    click.echo(f"  - {plugin_name} (v{version})")

        success_message("Plugin scanning completed")

    except Exception as e:
        error_message(f"Plugin scanning failed: {e}")
        if ctx.obj.get("debug", False):
            click.echo(traceback.format_exc(), err=True)
        raise click.Abort()


@plugins.command()
@click.argument("plugin_path", type=click.Path(exists=True))
@click.option("--strict", is_flag=True, help="Enable strict validation mode")
@click.option("--check-imports", is_flag=True, help="Validate all import statements")
@handle_errors
@pass_context_and_setup_logging
def validate(ctx, plugin_path: Path, strict: bool, check_imports: bool):
    """Validate plugin structure and configuration.

    Performs comprehensive validation of plugin files including
    syntax checking, structure verification, and dependency analysis.

    \b
    Validation Checks:
    ✅ Python syntax validation
    📁 Plugin directory structure
    🔧 Configuration schema validation
    📋 Metadata completeness
    🔗 Import statement verification

    \b
    Examples:

    \b
        # Basic plugin validation
        panther plugins validate /path/to/plugin

    \b
        # Strict validation with all checks
        panther plugins validate /path/to/plugin --strict

    \b
        # Check import dependencies
        panther plugins validate /path/to/plugin --check-imports

    \b
        # Validate plugin directory
        panther plugins validate ./my-plugin --strict --check-imports

    \b
    Validation Levels:
    📋 Basic: Syntax and structure validation
    🔍 Strict: Additional metadata and configuration checks
    🔗 Import Check: Verify all dependencies are available
    """  # noqa: D301
    plugin_path = Path(plugin_path)  # click.Path() returns str, convert to Path
    verbose = ctx.obj.get("verbose", False)

    if verbose:
        info_message(f"Validating plugin: {plugin_path}")

    click.echo(colored("✅ PANTHER Plugin Validator", "blue", attrs=["bold"]))
    click.echo(f"📁 Plugin Path: {plugin_path}")
    click.echo(f"🔍 Mode: {'Strict' if strict else 'Basic'}")
    if check_imports:
        click.echo(f"🔗 Import Check: Enabled")
    click.echo()

    try:
        # Show progress for validation
        with click.progressbar(
            length=4, label="Validating plugin", show_eta=False, show_percent=False
        ) as bar:
            bar.update(1)  # Syntax check

            # Basic structure validation
            if plugin_path.is_dir():
                # Check for main plugin file
                plugin_file = plugin_path / f"{plugin_path.name}.py"
                if not plugin_file.exists():
                    error_message(f"Main plugin file not found: {plugin_file}")
                    raise click.Abort()

                # Check for config schema
                config_file = plugin_path / "config_schema.py"
                if not config_file.exists() and strict:
                    click.echo(
                        colored(
                            f"⚠️  Warning: No config schema found: {config_file}",
                            "yellow",
                        )
                    )

                # Enhanced validation: syntax check
                try:
                    with open(plugin_file, "r") as f:
                        import ast

                        ast.parse(f.read())
                    click.echo("✅ Plugin syntax is valid")
                except SyntaxError as e:
                    error_message(f"Syntax error in plugin: {e}")
                    raise click.Abort()

                bar.update(1)  # Structure check
                click.echo("✅ Plugin structure is valid")

            else:
                # For single file plugins, check syntax
                try:
                    with open(plugin_path, "r") as f:
                        import ast

                        ast.parse(f.read())
                    click.echo("✅ Plugin file exists and has valid syntax")
                except SyntaxError as e:
                    error_message(f"Syntax error in plugin: {e}")
                    raise click.Abort()

                bar.update(1)  # Structure check

            bar.update(1)  # Schema check

            # Import checking if requested
            if check_imports:
                missing_deps = set()
                files_to_check = (
                    [plugin_path]
                    if plugin_path.is_file()
                    else list(plugin_path.glob("**/*.py"))
                )

                for py_file in files_to_check:
                    try:
                        with open(py_file, "r") as f:
                            import ast

                            tree = ast.parse(f.read())

                        for node in ast.walk(tree):
                            if isinstance(node, ast.Import):
                                for alias in node.names:
                                    try:
                                        __import__(alias.name)
                                    except ImportError:
                                        missing_deps.add(alias.name)
                            elif isinstance(node, ast.ImportFrom) and node.module:
                                try:
                                    __import__(node.module)
                                except ImportError:
                                    missing_deps.add(node.module)
                    except Exception as exc:
                        warning_message(
                            f"Could not check the imports of {py_file}: {exc}"
                        )
                        continue

                if missing_deps:
                    click.echo(
                        colored(
                            f"⚠️  Missing dependencies: {', '.join(sorted(missing_deps))}",
                            "yellow",
                        )
                    )
                else:
                    click.echo("✅ All imports are available")

            bar.update(1)  # Complete

        success_message("Plugin validation passed")

    except click.Abort:
        raise
    except Exception as e:
        error_message(f"Plugin validation failed: {e}")
        if ctx.obj.get("debug", False):
            click.echo(traceback.format_exc(), err=True)
        raise click.Abort()


@plugins.command("check-deps")
@click.argument("plugin_path", type=click.Path(exists=True))
@click.option("--fix", is_flag=True, help="Attempt to install missing dependencies")
@click.option(
    "--requirements-file",
    type=click.Path(),
    help="Output missing dependencies to requirements file",
)
@handle_errors
@pass_context_and_setup_logging
def check_deps(ctx, plugin_path: Path, fix: bool, requirements_file: Optional[Path]):
    """Check plugin dependencies and availability.

    Analyzes plugin files to identify required dependencies and verifies
    their availability in the current Python environment.

    \b
    Dependency Analysis:
    🔍 Import statement parsing and analysis
    📦 Package availability verification
    🔗 Transitive dependency checking
    ⚠️  Missing dependency identification
    🛠️  Optional dependency installation

    \b
    Examples:

    \b
        # Check plugin dependencies
        panther plugins check-deps /path/to/plugin

    \b
        # Generate requirements file for missing deps
        panther plugins check-deps ./plugin --requirements-file missing.txt

    \b
        # Check and attempt to fix dependencies
        panther plugins check-deps ./plugin --fix

    \b
        # Analyze entire plugin directory
        panther plugins check-deps ./my-plugin-dir

    \b
    Output Information:
    ✅ Available dependencies (already installed)
    ❌ Missing dependencies (need installation)
    ⚠️  Optional dependencies (recommended but not required)
    📦 Suggested installation commands
    """  # noqa: D301
    plugin_path = Path(plugin_path)  # click.Path() returns str, convert to Path
    verbose = ctx.obj.get("verbose", False)

    if verbose:
        info_message(f"Checking dependencies for: {plugin_path}")

    click.echo(colored("🔗 PANTHER Plugin Dependency Checker", "blue", attrs=["bold"]))
    click.echo(f"📁 Plugin Path: {plugin_path}")
    if fix:
        click.echo(f"🛠️  Auto-fix: Enabled")
    if requirements_file:
        click.echo(f"📄 Requirements File: {requirements_file}")
    click.echo()

    try:
        # Show progress for dependency checking
        with click.progressbar(
            length=3, label="Checking dependencies", show_eta=False, show_percent=False
        ) as bar:
            bar.update(1)  # Parse imports

            # Basic import checking
            if plugin_path.is_file():
                files_to_check = [plugin_path]
            else:
                files_to_check = list(plugin_path.glob("**/*.py"))

            missing_deps = set()
            available_deps = set()

            for py_file in files_to_check:
                try:
                    with open(py_file, "r") as f:
                        import ast

                        tree = ast.parse(f.read())

                    for node in ast.walk(tree):
                        if isinstance(node, ast.Import):
                            for alias in node.names:
                                try:
                                    __import__(alias.name)
                                    available_deps.add(alias.name)
                                except ImportError:
                                    missing_deps.add(alias.name)
                        elif isinstance(node, ast.ImportFrom) and node.module:
                            try:
                                __import__(node.module)
                                available_deps.add(node.module)
                            except ImportError:
                                missing_deps.add(node.module)
                except Exception as exc:
                    warning_message(f"Could not check the imports of {py_file}: {exc}")
                    continue

            bar.update(1)  # Check availability

            # Filter out standard library modules
            stdlib_modules = {
                "os",
                "sys",
                "pathlib",
                "json",
                "ast",
                "traceback",
                "logging",
            }
            missing_deps = missing_deps - stdlib_modules
            available_deps = available_deps - stdlib_modules

            bar.update(1)  # Generate report

        # Display results
        if available_deps:
            click.echo(colored("✅ Available Dependencies:", "green"))
            for dep in sorted(available_deps):
                click.echo(f"  - {dep}")
            click.echo()

        if missing_deps:
            click.echo(colored("❌ Missing Dependencies:", "red"))
            for dep in sorted(missing_deps):
                click.echo(f"  - {dep}")
            click.echo()

            # Save to requirements file if requested
            if requirements_file:
                with open(requirements_file, "w") as f:
                    for dep in sorted(missing_deps):
                        f.write(f"{dep}\n")
                success_message(f"Missing dependencies saved to: {requirements_file}")

            # Attempt to fix if requested
            if fix:
                click.echo("🛠️  Attempting to install missing dependencies...")
                import subprocess

                for dep in sorted(missing_deps):
                    try:
                        subprocess.check_call(["pip", "install", dep])
                        click.echo(f"✅ Installed: {dep}")
                    except subprocess.CalledProcessError:
                        click.echo(f"❌ Failed to install: {dep}")

            error_message("Missing dependencies found")
            return  # Don't abort - this is expected behavior
        else:
            success_message("All dependencies are available")

    except Exception as e:
        error_message(f"Dependency checking failed: {e}")
        if ctx.obj.get("debug", False):
            click.echo(traceback.format_exc(), err=True)
        raise click.Abort()


if __name__ == "__main__":
    plugins()
