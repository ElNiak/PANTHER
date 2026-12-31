"""Create Command - Plugin and component creation."""

import contextlib
import json
import sys
import traceback
from pathlib import Path
from typing import NoReturn, Optional

import click
from termcolor import colored

from panther.cli.core.base import (
    error_message,
    featured_example,
    handle_errors,
    info_message,
    pass_context_and_setup_logging,
    result_on_stdout,
    success_message,
)
from panther.plugins.core.plugin_discovery import is_skipped_plugin_folder
from panther.tools.plugins.plugin_creator import (
    PLUGIN_HIERARCHY,
    PLUGIN_KINDS,
    find_plugin_folder,
    get_plugin_destination,
    missing_dockerfile_message,
    skipped_folder_message,
)

# Every subplugin type of every plugin type; the argument's callback checks the pair.
SUBPLUGIN_TYPES = [kind for kinds in PLUGIN_HIERARCHY.values() for kind in kinds]

# Each plugin type with its subplugin types, for the help of --with-subplugins.
_SUBPLUGINS_OF_EACH_TYPE = "; ".join(
    f"{folder[:-1]}: {', '.join(kinds)}" for folder, kinds in PLUGIN_HIERARCHY.items()
)

# Every plugin kind of every plugin type; the command checks the pair.
PLUGIN_KIND_CHOICES = [kind for kinds in PLUGIN_KINDS.values() for kind in kinds]


def _check_plugin_name(ctx, param, value):
    """Refuse a plugin name that is not a Python identifier or that discovery skips.

    The name becomes the plugin's base file, ``<name>.py``, and its class
    name, so a name such as ``my-svc`` would give a module that does not
    compile. It also names the plugin's folder, and plugin discovery never
    looks inside a folder named, for example, ``_probe`` or ``tests``
    (``is_skipped_plugin_folder``), so that plugin would never be
    registered. The check runs while Click parses the arguments, so a
    refused name exits 2 before anything is written.
    """
    if not value.isidentifier():
        raise click.BadParameter(
            f"{value!r} is not a Python identifier: use letters, digits and "
            "underscores, not starting with a digit (for example my_plugin)"
        )
    if is_skipped_plugin_folder(value):
        raise click.BadParameter(skipped_folder_message(value))
    return value


def _check_subplugin_type(ctx, param, value):
    """Refuse a subplugin type that belongs to another plugin type.

    Click processes the positional arguments in order, so ``plugin_type`` is
    already in ``ctx.params`` here.
    """
    plugin_type = ctx.params.get("plugin_type")
    kinds = PLUGIN_HIERARCHY.get(f"{plugin_type}s", [])
    if plugin_type and value not in kinds:
        raise click.BadParameter(
            f"{value} is not a {plugin_type} subplugin type "
            f"(choose from {', '.join(kinds)})"
        )
    return value


def _refuse_usage(ctx, message: str) -> NoReturn:
    """Print ``message`` as Click prints a usage error, then exit 2.

    The command body runs inside ``handle_errors``, which turns any exception,
    a ``click.UsageError`` included, into exit 1; ``sys.exit`` passes through.
    """
    click.UsageError(message, ctx).show()
    sys.exit(2)


@featured_example("panther create plugin service my_service --protocol quic")
@click.group()
def create():
    """Create new plugins and components.

    Powerful plugin and component creation tools for PANTHER development.
    Supports multiple plugin types with intelligent templating and development mode detection.

    \b
    Key Features:
    🔧 Plugin creation with intelligent scaffolding
    📦 Subplugin support for modular development
    📋 Configuration template generation
    🎯 Development and production mode support
    ⚡ Smart dependency detection and setup

    \b
    Plugin Types:
    🔌 Service: IUT implementations (QUIC, MiniP, BGP, etc.)
    🌐 Environment: Network and execution environments
    🏗️ Protocol: Protocol-specific testing components

    \b
    Template Types:
    📊 Experiment: Complete experiment configurations
    🔧 Service: Service plugin configurations
    🌍 Environment: Environment plugin configurations

    \b
    Examples:

    \b
        panther create plugin service my_quic_impl --protocol quic
        panther create subplugin service my_quic_impl tester
        panther create template experiment --output config.yaml
    """  # noqa: D301
    pass


@create.command()
@click.argument(
    "plugin_type", type=click.Choice(["service", "environment", "protocol"])
)
@click.argument("plugin_name", callback=_check_plugin_name)
@click.option(
    "--dev-mode",
    is_flag=True,
    help="Create plugin in development mode (editable install)",
)
@click.option(
    "--production-mode",
    is_flag=True,
    help="Create plugin in production mode (standard install)",
)
@click.option(
    "--with-subplugins",
    is_flag=True,
    help=f"Also create the subplugins of the type ({_SUBPLUGINS_OF_EACH_TYPE})",
)
@click.option(
    "--output-dir",
    type=click.Path(exists=False),
    help="Folder that receives the plugin's folder (default: the plugin directory)",
)
@click.option(
    "--template",
    type=click.Choice(["standard", "advanced"]),
    default="standard",
    help="Plugin template level (advanced also creates the default subplugins)",
)
@click.option(
    "--force",
    is_flag=True,
    help="Write the template files into an existing plugin folder",
)
@click.option(
    "--kind",
    type=click.Choice(PLUGIN_KIND_CHOICES),
    default=None,
    help="Kind of plugin, one of its type's kinds (default: the type's first)",
)
@click.option(
    "--protocol",
    default=None,
    help="Protocol an iut implements (needed unless --output-dir is given)",
)
@pass_context_and_setup_logging
@handle_errors
def plugin(
    ctx,
    plugin_type: str,
    plugin_name: str,
    dev_mode: bool,
    production_mode: bool,
    with_subplugins: bool,
    output_dir: Optional[str],
    template: str,
    force: bool,
    kind: Optional[str],
    protocol: Optional[str],
):
    """Create a new plugin.

    Creates a new plugin with the specified type and name. The plugin will be
    scaffolded with appropriate templates, configuration files, and directory structure.

    \b
    PLUGIN_TYPE: Type of plugin to create
    ├── service     - Implementation Under Test (IUT) services
    ├── environment - Network or execution environments
    └── protocol    - Protocol-specific components

    \b
    PLUGIN_NAME: Name of the plugin to create, a Python identifier (my_plugin)

    \b
    Kinds (--kind; the first is the default):
      service      - iut (with --protocol), tester
      environment  - network_environment, execution_environment
      protocol     - client_server, peer_to_peer

    \b
    Destination: <type>s/<kind>/[<protocol>/]<name>/, whose <name>.py
    plugin discovery imports, under panther/plugins in a checkout and
    under ~/.panther/plugins when installed (a tester's folder is testers).
    --output-dir PARENT writes PARENT/<name>/ instead.

    \b
    Development Modes:
    🔧 --dev-mode: Editable installation for active development
    📦 --production-mode: Standard installation for stable plugins
    🤖 Auto-detect: Automatically choose based on environment

    \b
    Template Levels:
    🏗️ standard - The plugin's own template files
    🚀 advanced - Also creates the default subplugins (as --with-subplugins)

    \b
    --force writes the template files into an existing plugin folder,
    replacing the files of the same name and keeping every other file.

    \b
    Examples:

    \b
        # Create a standard QUIC IUT plugin
        panther create plugin service my_quic_impl --protocol quic

    \b
        # Create a tester plugin with subplugin support
        panther create plugin service my_tester --kind tester --with-subplugins

    \b
        # Create advanced environment plugin
        panther create plugin environment k8s_env --template advanced
    """  # noqa: D301
    info_message(
        f"🔧 Creating {plugin_type} plugin: {colored(plugin_name, 'cyan', attrs=['bold'])}"
    )

    # Validate mode conflicts
    if dev_mode and production_mode:
        error_message("❌ Cannot specify both --dev-mode and --production-mode")
        ctx.exit(1)

    # Determine development mode
    development_mode = None
    if dev_mode:
        development_mode = True
        info_message("🔧 Development mode: Editable installation")
    elif production_mode:
        development_mode = False
        info_message("📦 Production mode: Standard installation")
    else:
        info_message("🤖 Auto-detecting development mode based on environment")

    # Show creation parameters
    if with_subplugins:
        info_message("📦 Subplugin support: Enabled")

    info_message(f"🎯 Template level: {colored(template, 'yellow')}")

    if output_dir:
        info_message(f"📁 Output directory: {colored(output_dir, 'blue')}")

    try:
        destination = get_plugin_destination(
            plugin_type, plugin_name, development_mode, kind, protocol, output_dir
        )
    except ValueError as e:
        _refuse_usage(ctx, str(e))

    try:
        from panther.tools.plugins.plugin_creator import create_plugin

        # Display progress
        with click.progressbar(length=100, label="Creating plugin") as bar:
            bar.update(20)

            success = create_plugin(
                plugin_type,
                plugin_name,
                in_development_mode=development_mode,
                create_subplugins=with_subplugins or template == "advanced",
                force_overwrite=force,
                output_dir=output_dir,
                kind=kind,
                protocol=protocol,
            )

            bar.update(80)

            if success:
                bar.update(100)
                success_message(
                    f"✅ Plugin '{colored(plugin_name, 'green', attrs=['bold'])}' created successfully!"
                )
                needs_dockerfile = missing_dockerfile_message(plugin_type, destination)
                if needs_dockerfile:
                    # Printed: an info message is only logged
                    click.echo(f"⚠️  {needs_dockerfile}")

                # Provide next steps
                info_message("\n📝 Next steps:")
                info_message(f"  1. Navigate to plugin directory: cd {destination}")
                info_message("  2. Review generated files and customize as needed")
                info_message("  3. Run tests: pytest tests/")
                if development_mode:
                    info_message("  4. Install in dev mode: pip install -e .")

                return 0
            else:
                bar.update(100)
                error_message(
                    f"❌ Failed to create plugin '{colored(plugin_name, 'red')}'"
                )
                sys.exit(1)

    except ImportError as e:
        error_message(f"❌ Plugin creator not available: {e}")
        error_message("💡 Make sure PANTHER plugin tools are properly installed")
        sys.exit(1)
    except Exception as e:
        error_message(f"❌ Error creating plugin: {e}")
        if ctx.obj.get("debug", False):
            error_message("\n🔍 Full traceback:")
            traceback.print_exc()
        sys.exit(1)


@create.command()
@click.argument(
    "plugin_type", type=click.Choice(["service", "environment", "protocol"])
)
@click.argument("plugin_name", callback=_check_plugin_name)
@click.argument(
    "subplugin_type",
    type=click.Choice(SUBPLUGIN_TYPES),
    callback=_check_subplugin_type,
)
@click.option("--dev-mode", is_flag=True, help="Create subplugin in development mode")
@click.option(
    "--production-mode", is_flag=True, help="Create subplugin in production mode"
)
@click.option(
    "--output-dir",
    type=click.Path(exists=False),
    help="Folder that holds the parent plugin's folder (default: plugin directory)",
)
@click.option(
    "--force",
    is_flag=True,
    help="Write the template files into an existing subplugin folder",
)
@pass_context_and_setup_logging
@handle_errors
def subplugin(
    ctx,
    plugin_type: str,
    plugin_name: str,
    subplugin_type: str,
    dev_mode: bool,
    production_mode: bool,
    output_dir: Optional[str],
    force: bool,
):
    """Create a new subplugin.

    Creates a new subplugin for an existing parent plugin. Subplugins allow
    modular extension of existing plugins with specialized functionality.

    \b
    PLUGIN_TYPE: Type of parent plugin
    PLUGIN_NAME: Name of the existing parent plugin, a Python identifier
    SUBPLUGIN_TYPE: Type of the subplugin to create, one of the parent type's
      subplugin types:
      service      - iut, tester
      environment  - network_environment, execution_environment
      protocol     - client, server, peer_to_peer

    \b
    Without --output-dir, the parent plugin is looked for in its type's
    kind folders, where `panther create plugin` writes it.

    \b
    Subplugin Benefits:
    🧩 Modular architecture for complex plugins
    🔄 Inherit base functionality from parent
    ⚡ Specialized implementations for specific use cases
    🏗️ Organized code structure for maintainability

    \b
    Examples:

    \b
        # Add a tester subplugin to the my_quic_impl service plugin
        panther create subplugin service my_quic_impl tester

    \b
        # Add a network environment subplugin to a plugin created in ./plugins
        panther create subplugin environment k8s network_environment --output-dir plugins
    """  # noqa: D301
    info_message(
        f"🔧 Creating subplugin '{colored(subplugin_type, 'cyan', attrs=['bold'])}' "
        f"for {plugin_type} plugin '{colored(plugin_name, 'yellow')}'"
    )

    # Validate mode conflicts
    if dev_mode and production_mode:
        error_message("❌ Cannot specify both --dev-mode and --production-mode")
        ctx.exit(1)

    # Determine development mode
    development_mode = None
    if dev_mode:
        development_mode = True
        info_message("🔧 Development mode: Editable installation")
    elif production_mode:
        development_mode = False
        info_message("📦 Production mode: Standard installation")
    else:
        info_message("🤖 Auto-detecting development mode based on environment")

    if output_dir:
        info_message(f"📁 Output directory: {colored(output_dir, 'blue')}")

    try:
        from panther.tools.plugins.plugin_creator import create_subplugin

        # Display progress
        with click.progressbar(length=100, label="Creating subplugin") as bar:
            bar.update(20)

            success = create_subplugin(
                plugin_type,
                plugin_name,
                subplugin_type,
                in_development_mode=development_mode,
                force_overwrite=force,
                output_dir=output_dir,
            )

            bar.update(80)

            if success:
                bar.update(100)
                success_message(
                    f"✅ Subplugin '{colored(subplugin_type, 'green', attrs=['bold'])}' created successfully!"
                )

                subplugin_dir = (
                    find_plugin_folder(
                        plugin_type, plugin_name, development_mode, output_dir
                    )
                    / subplugin_type
                )

                # Provide next steps
                info_message("\n📝 Next steps:")
                info_message(
                    f"  1. Navigate to subplugin directory: cd {subplugin_dir}"
                )
                info_message("  2. Customize subplugin implementation")
                info_message("  3. Update parent plugin to register subplugin")
                info_message("  4. Test integration with parent plugin")

                return 0
            else:
                bar.update(100)
                error_message(
                    f"❌ Failed to create subplugin '{colored(subplugin_type, 'red')}'"
                )
                sys.exit(1)

    except ImportError as e:
        error_message(f"❌ Subplugin creator not available: {e}")
        sys.exit(1)
    except Exception as e:
        error_message(f"❌ Error creating subplugin: {e}")
        if ctx.obj.get("debug", False):
            error_message("\n🔍 Full traceback:")
            traceback.print_exc()
        sys.exit(1)


@create.command()
@click.argument(
    "template_type", type=click.Choice(["experiment", "service", "environment"])
)
@click.option(
    "--output",
    type=click.Path(),
    help="Output file path (prints to stdout if not specified)",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["yaml", "json"]),
    default="yaml",
    help="Output format for template",
)
@click.option(
    "--minimal",
    is_flag=True,
    help="Generate minimal template with essential fields only",
)
@click.option(
    "--interactive", is_flag=True, help="Interactive template creation with prompts"
)
@pass_context_and_setup_logging
@handle_errors
def template(
    ctx,
    template_type: str,
    output: Optional[str],
    output_format: str,
    minimal: bool,
    interactive: bool,
):
    """Create configuration templates.

    Generates configuration file templates for experiments, services, or environments.
    Templates provide starting points with best practices and common configurations.

    \b
    TEMPLATE_TYPE: Type of template to create
    ├── experiment  - Complete experiment configuration
    ├── service     - Service plugin configuration
    └── environment - Environment plugin configuration

    \b
    Template Features:
    📋 Best practice configurations
    💡 Inline documentation and comments
    🎯 Sensible defaults for quick start
    🔧 Customizable for specific needs

    \b
    Examples:

    \b
        # Generate experiment template to file
        panther create template experiment --output my_experiment.yaml

    \b
        # Print minimal service template to stdout
        panther create template service --minimal

    \b
        # Interactive experiment creation
        panther create template experiment --interactive
    """  # noqa: D301
    with result_on_stdout(not output):
        info_message(f"🔧 Creating {colored(template_type, 'cyan')} template")

        if minimal:
            info_message("📋 Minimal template: Essential fields only")

        if interactive:
            info_message("🤖 Interactive mode: Guided template creation")

        try:
            # Without --output the prompts go to stderr, as stdout carries the
            # template. click.prompt's err=True would leave the last character
            # of each prompt on stdout
            with contextlib.redirect_stdout(sys.stdout if output else sys.stderr):
                template_content = _generate_template_content(
                    template_type, output_format, minimal, interactive
                )

            if output:
                # Write to file
                output_path = Path(output)
                output_path.parent.mkdir(parents=True, exist_ok=True)

                with open(output_path, "w") as f:
                    f.write(template_content)

                success_message(
                    f"✅ Template created: {colored(str(output_path), 'green')}"
                )

                # Show file info
                file_size = output_path.stat().st_size
                info_message(f"📊 File size: {file_size} bytes")
                info_message(f"📁 Location: {output_path.absolute()}")

            else:
                # Print to stdout
                info_message("📄 Template content:\n")
                click.echo(template_content)

            return 0

        except click.exceptions.Abort:
            # Ctrl-C or the end of the input at a prompt: handle_errors tells it
            raise
        except Exception as e:
            error_message(f"Error creating template: {e}")
            if ctx.obj.get("debug", False):
                error_message("\n🔍 Full traceback:")
                # print_exc would write to stdout when there is no stderr
                click.echo(traceback.format_exc(), err=True)
            sys.exit(1)


def _generate_template_content(
    template_type: str, output_format: str, minimal: bool, interactive: bool
) -> str:
    """Generate template content based on type and options."""
    if template_type == "experiment":
        return _get_experiment_template(output_format, minimal, interactive)
    elif template_type == "service":
        return _get_service_template(output_format, minimal, interactive)
    elif template_type == "environment":
        return _get_environment_template(output_format, minimal, interactive)
    else:
        raise ValueError(f"Unknown template type: {template_type}")


def _get_experiment_template(
    output_format: str, minimal: bool, interactive: bool
) -> str:
    """Generate experiment configuration template."""
    if interactive:
        # Interactive prompts for key values
        experiment_name = click.prompt("Experiment name", default="my_experiment")
        protocol_name = click.prompt("Protocol", default="quic")
        server_impl = click.prompt("Server implementation", default="picoquic")
        client_impl = click.prompt("Client implementation", default="picoquic")
    else:
        experiment_name = "my_experiment"
        protocol_name = "quic"
        server_impl = "picoquic"
        client_impl = "picoquic"

    if minimal:
        template = f"""# PANTHER Experiment Configuration
tests:
  - name: "{experiment_name}"
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: {server_impl}
          type: iut
        protocol:
          name: {protocol_name}
          role: server
      client:
        implementation:
          name: {client_impl}
          type: iut
        protocol:
          name: {protocol_name}
          role: client
          target: server
"""
    else:
        template = f"""# PANTHER Experiment Configuration Template
# Generated with PANTHER CLI

logging:
  level: INFO
  format: "%(asctime)s [%(levelname)s] - %(module)s - %(message)s"

observers:
  logger:
    enabled: true
    log_level: "INFO"
    enable_colors: true
  metrics:
    enabled: true
    collect_system_metrics: true
  storage:
    enabled: true
    storage_path: "outputs/storage"

paths:
  output_dir: "outputs"
  log_dir: "outputs/logs"
  plugin_dir: "panther/plugins"

docker:
  force_build_docker_image: false

tests:
  - name: "{experiment_name}"
    description: "Protocol testing experiment"
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: {server_impl}
          type: iut
        protocol:
          name: {protocol_name}
          version: rfc9000
          role: server
        timeout: 100
      client:
        implementation:
          name: {client_impl}
          type: iut
        protocol:
          name: {protocol_name}
          version: rfc9000
          role: client
          target: server
        timeout: 100
    steps:
      wait: 60
"""

    if output_format == "json":
        import yaml

        data = yaml.safe_load(template)
        return json.dumps(data, indent=2)

    return template


def _get_service_template(output_format: str, minimal: bool, interactive: bool) -> str:
    """Generate service plugin configuration template.

    With ``interactive``, the name, the type and, unless ``minimal``, the
    description are prompted for; the defaults are the template's own values.
    """
    service_name = "my_service"
    service_type = "iut"
    description = "Custom service implementation"
    if interactive:
        service_name = click.prompt("Service name", default=service_name)
        service_type = click.prompt(
            "Service type",
            default=service_type,
            type=click.Choice(["iut", "tester"]),
        )
        if not minimal:
            description = click.prompt("Description", default=description)

    if minimal:
        template = f"""# Service Plugin Configuration
name: {service_name}
type: {service_type}
"""
    else:
        template = f"""# Service Plugin Configuration Template
name: {service_name}
type: {service_type}
description: {json.dumps(description, ensure_ascii=False)}

# Plugin metadata
metadata:
  version: "1.0.0"
  author: "Your Name"
  license: "MIT"

# Configuration options
config:
  enabled: true
  parameters:
    # Add service-specific parameters here

# Dependencies
dependencies:
  - panther-core
"""

    if output_format == "json":
        import yaml

        data = yaml.safe_load(template)
        return json.dumps(data, indent=2)

    return template


def _get_environment_template(
    output_format: str, minimal: bool, interactive: bool
) -> str:
    """Generate environment plugin configuration template.

    With ``interactive``, the name, the type and, unless ``minimal``, the
    description are prompted for; the defaults are the template's own values.
    """
    environment_name = "my_environment"
    environment_type = "network_environment"
    description = "Custom environment setup"
    if interactive:
        environment_name = click.prompt("Environment name", default=environment_name)
        environment_type = click.prompt(
            "Environment type",
            default=environment_type,
            type=click.Choice(["network_environment", "execution_environment"]),
        )
        if not minimal:
            description = click.prompt("Description", default=description)

    if minimal:
        template = f"""# Environment Plugin Configuration
name: {environment_name}
type: {environment_type}
"""
    else:
        template = f"""# Environment Plugin Configuration Template
name: {environment_name}
type: {environment_type}
description: {json.dumps(description, ensure_ascii=False)}

# Plugin metadata
metadata:
  version: "1.0.0"
  author: "Your Name"
  license: "MIT"

# Environment configuration
config:
  enabled: true
  settings:
    # Add environment-specific settings here

# Resource requirements
resources:
  cpu: "1"
  memory: "512Mi"
"""

    if output_format == "json":
        import yaml

        data = yaml.safe_load(template)
        return json.dumps(data, indent=2)

    return template


# Register the command group
if __name__ == "__main__":
    create()
