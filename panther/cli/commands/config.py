"""Config Command.

Configuration management and validation with enhanced user experience.
"""

import contextlib
import difflib
import errno
import logging
import os
import textwrap
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import click
from pydantic import ValidationError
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
from panther.config import ConfigurationManager
from panther.core.metrics.data_loader import printable_path


def _explain_validation_error(error: Exception) -> str:
    """Return a human-readable explanation of a validation error."""
    msg = str(error)
    lines = [f"  Validation error: {msg}"]
    # Pydantic errors often contain nested details
    if hasattr(error, "errors"):
        for err in error.errors():
            loc = " -> ".join(str(l) for l in err.get("loc", []))
            lines.append(f"  - {loc}: {err.get('msg', '')}")
    return "\n".join(lines)


@contextlib.contextmanager
def _load_warnings_shown(settings: Optional[Dict[str, Any]]) -> Iterator[None]:
    """Show the warnings logged in the block when the file's level hides them.

    A level above WARNING is lowered to WARNING inside the block and set again
    after it, also when the block raises. Any other level stays, and so does
    the factory's own when the settings hold none. LoggerFactory keeps a level
    that -v or --debug set on the console all along.

    Args:
        settings: The settings LoggerFactory was given from the file's logging
            section, without a level when the schema refuses the file's, or
            None when that section is missing or is no mapping.

    Yields:
        None.
    """
    from panther.core.utils.logger_factory import LoggerFactory, level_number

    level = settings.get("level") if settings else None
    if (
        settings is None
        or not isinstance(level, str)
        or level_number(level, default=logging.NOTSET) <= logging.WARNING
    ):
        yield
        return

    # The file's other settings go along: LoggerFactory ignores a call that
    # gives no enable_colors
    LoggerFactory.initialize({**settings, "level": "WARNING"})
    try:
        yield
    finally:
        LoggerFactory.initialize(settings)


def _top_level_fields() -> List[str]:
    """Return the section names a configuration file may set at its top level."""
    from panther.config.core.models import ExperimentConfig, GlobalConfig

    return sorted(set(GlobalConfig.model_fields) | set(ExperimentConfig.model_fields))


def _edit_distance(a: str, b: str) -> int:
    """Return the edit distance of a and b; swapping two neighbours costs one."""
    rows = [list(range(len(b) + 1))]
    for i in range(1, len(a) + 1):
        row = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            row[j] = min(
                rows[i - 1][j] + 1,
                row[j - 1] + 1,
                rows[i - 1][j - 1] + (a[i - 1] != b[j - 1]),
            )
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                row[j] = min(row[j], rows[i - 2][j - 2] + 1)
        rows.append(row)
    return rows[-1][-1]


def _closest_field(key: str, known: List[str]) -> Optional[str]:
    """Return the known field name key most likely misspells, or None."""
    close = difflib.get_close_matches(key, known, n=1)
    if close:
        return close[0]
    limit = 2 if len(key) >= 4 else 1
    distance, name = min((_edit_distance(key, name), name) for name in known)
    return name if distance <= limit else None


def _value_at(config_data: Any, loc: Tuple[Any, ...]) -> Tuple[bool, Any]:
    """Return (True, value) when loc names a value inside config_data."""
    node = config_data
    for part in loc:
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and isinstance(part, int) and 0 <= part < len(node):
            node = node[part]
        else:
            return False, None
    return True, node


def _schema_errors(error: BaseException) -> List[Dict[str, Any]]:
    """Return the errors of the first pydantic ValidationError in error's chain."""
    seen = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ValidationError):
            return list(current.errors())
        current = current.__cause__ or current.__context__
    return []


def _suggest_fixes(config_data: Any, error: Exception) -> List[str]:
    """Return suggested fixes for a validation error, tailored to the loaded file.

    Args:
        config_data: The configuration file's parsed YAML.
        error: The exception raised while loading and validating it.

    Returns:
        The suggestions: unknown top-level keys, a missing tests list, each schema
        error with the value found at its location, and the error list an
        exception carries in its context; generic hints when none of these apply.
    """
    suggestions = []
    if not isinstance(config_data, dict):
        suggestions.append("The file is empty or is not a YAML mapping of sections")
    else:
        known = _top_level_fields()
        for key in config_data:
            if key in known:
                continue
            close = _closest_field(str(key), known)
            hint = f"; did you mean '{close}'?" if close else ""
            suggestions.append(f"Unknown top-level key '{key}'{hint}")
        if not config_data.get("tests"):
            suggestions.append("Add a top-level tests: list with at least one test")

    for err in _schema_errors(error):
        loc = tuple(err.get("loc", ()))
        found, value = _value_at(config_data, loc) if loc else (False, None)
        if not found and isinstance(err.get("input"), (str, int, float)):
            found, value = True, err["input"]
        quoted = f" (found {value!r})" if found else ""
        where = " -> ".join(str(part) for part in loc) or "(top level)"
        suggestions.append(f"Fix {where}: {err.get('msg', '')}{quoted}")

    context = getattr(error, "context", None)
    if isinstance(context, dict):
        for item in context.get("errors") or []:
            suggestions.append(f"Fix: {item}")

    if suggestions:
        return suggestions

    msg = str(error).lower()
    if "required" in msg:
        suggestions.append("Add missing required fields to the configuration")
    if "type" in msg or "invalid" in msg:
        suggestions.append("Check that field values have the correct type")
    if "yaml" in msg or "syntax" in msg:
        suggestions.append("Check YAML indentation and syntax")
    if not suggestions:
        suggestions.append("Check configuration syntax and field values")
        suggestions.append(
            "Run: panther config schema --format text  (to see expected fields)"
        )
    return suggestions


def _render_schema_text(schema: Dict[str, Any], indent: int = 0) -> None:
    """Render a JSON schema dict as a human-readable property table."""
    prefix = "  " * indent
    properties = schema.get("properties", {})
    required_fields = set(schema.get("required", []))
    defs = schema.get("$defs", schema.get("definitions", {}))

    if not properties and indent == 0:
        click.echo(f"{prefix}(empty schema)")
        return

    for name, prop in properties.items():
        # Resolve $ref if present
        if "$ref" in prop:
            ref_name = prop["$ref"].rsplit("/", 1)[-1]
            prop = defs.get(ref_name, prop)

        field_type = prop.get("type", "object")
        # Handle anyOf / oneOf (Pydantic Optional fields)
        if "anyOf" in prop:
            types = []
            for option in prop["anyOf"]:
                if "$ref" in option:
                    types.append(option["$ref"].rsplit("/", 1)[-1])
                elif option.get("type") == "null":
                    continue
                else:
                    types.append(option.get("type", "any"))
            field_type = " | ".join(types) if types else field_type
        if "allOf" in prop:
            refs = [o["$ref"].rsplit("/", 1)[-1] for o in prop["allOf"] if "$ref" in o]
            field_type = refs[0] if refs else field_type

        description = prop.get("description", "")
        default = prop.get("default", "")
        req_marker = " (required)" if name in required_fields else ""

        default_str = f"  [default: {default}]" if default != "" else ""
        desc_str = f"  - {description}" if description else ""

        click.echo(f"{prefix}  {name}: {field_type}{req_marker}{default_str}{desc_str}")

        # Recurse into nested object properties
        nested_props = prop.get("properties")
        if nested_props:
            _render_schema_text(prop, indent=indent + 1)


@featured_example("panther config validate --config config.yaml")
@click.group()
def config():
    """Configuration management and validation.

    Powerful tools for managing PANTHER configuration files including
    validation, template generation, schema inspection, and interactive design.

    \b
    Key Features:
    🔍 Configuration validation with detailed error reporting
    📋 Schema inspection and documentation
    🎯 Template generation for common scenarios
    🎨 Interactive configuration designer
    ⚡ Fast syntax checking and validation

    \b
    Common Workflows:

    \b
        # Validate existing configuration
        panther config validate --config experiment.yaml

    \b
        # Generate a basic template
        panther config generate --template basic --output my-config.yaml

    \b
        # Interactive configuration design
        panther config design --output new-experiment.yaml

    \b
        # View configuration schema
        panther config schema --format text

    Use 'panther config COMMAND --help' for detailed information on each command.
    """  # noqa: D301
    pass


@config.command()
@click.option(
    "--config",
    "-c",
    type=click.Path(exists=True),
    required=True,
    help="Path to configuration file to validate",
)
@click.option(
    "--strict", is_flag=True, help="Enable strict validation mode with enhanced checks"
)
@click.option(
    "--show-schema",
    is_flag=True,
    help="Show configuration schema information and summary",
)
@click.option(
    "--explain", is_flag=True, help="Show detailed explanations for validation errors"
)
@click.option(
    "--format",
    type=click.Choice(["text", "json", "yaml"]),
    default="text",
    help="Output format for validation results (default: text)",
)
@handle_errors
@pass_context_and_setup_logging
def validate(ctx, config, strict, show_schema, explain, format):
    r"""Validate configuration file syntax and structure.

    Performs comprehensive validation of PANTHER configuration files
    including YAML syntax, schema compliance, and logical consistency.

    \b
    Validation Checks:
    🔍 YAML syntax validation
    📋 Schema structure validation
    🔗 Service dependency validation
    ⚙️  Implementation compatibility
    🐋 Docker configuration validation

    \b
    Examples:
      # Basic validation
      panther config validate --config experiment.yaml

      # Strict validation with explanations
      panther config validate --config test.yaml --strict --explain

      # Show schema summary
      panther config validate --config config.yaml --show-schema

      # JSON format output
      panther config validate --config exp.yaml --format json

    \b
    Exit Codes:
      0  Configuration is valid
      1  Validation errors found
      2  File not found or access error
    """
    verbose = ctx.obj.get("verbose", False)

    if verbose:
        info_message(f"Validating configuration: {config}")

    # Enhanced validation display
    click.echo(colored("🔍 PANTHER Configuration Validation", "blue", attrs=["bold"]))
    click.echo(f"📄 File: {config}")
    if strict:
        click.echo(f"⚡ Mode: {colored('STRICT VALIDATION', 'yellow', attrs=['bold'])}")
    click.echo()

    try:
        import yaml

        from panther.config.core.models.global_config import LoggingLevel
        from panther.core.utils.logger_factory import LoggerFactory

        click.echo(colored("📋 Running validation checks:", "blue"))

        # YAML syntax validation (basic check first)
        config_path = Path(config)
        if not config_path.exists():
            error_message(f"Configuration file not found: {config_path}")
            raise click.Abort()

        with click.progressbar(range(4), label="Validating configuration") as bar:
            try:
                with open(config_path, "r") as f:
                    config_data = yaml.safe_load(f)
                click.echo("  ✅ YAML syntax is valid")
                bar.update(1)
            except yaml.YAMLError as e:
                click.echo(f"  ❌ YAML syntax error: {e}")
                if explain:
                    click.echo(f"\n{_explain_validation_error(e)}")
                if ctx.obj.get("debug", False):
                    import traceback

                    click.echo(traceback.format_exc(), err=True)
                raise click.Abort()

            # Initialize LoggerFactory with colors if specified in config. A
            # section that is no mapping, and a level the schema does not know,
            # are left to the load below, which refuses them by name unless
            # PANTHER_LOG_LEVEL replaces them. PANTHER_LOG_COLORS replaces such
            # a section too
            file_logging = None
            logging_config = (
                config_data.get("logging") if isinstance(config_data, dict) else None
            )
            if isinstance(logging_config, dict):
                file_logging = {
                    "format": logging_config.get(
                        "format",
                        "%(asctime)s [%(levelname)s] - %(module)s - %(message)s",
                    ),
                    "enable_colors": logging_config.get("enable_colors", True),
                }
                level = logging_config.get("level", "INFO")
                if isinstance(level, str) and level.upper() in {
                    known.value for known in LoggingLevel
                }:
                    file_logging["level"] = level
                LoggerFactory.initialize(file_logging)
            bar.update(1)

            try:
                config_loader = ConfigurationManager(
                    experiment_file=str(config_path),
                    debug_override=ctx.obj.get("debug", False),
                )

                # Load and validate configuration
                with _load_warnings_shown(file_logging):
                    experiment_config = (
                        config_loader.load_and_validate_experiment_config()
                    )
                    config_loader.load_global_config(str(config_path))
                click.echo("  ✅ Configuration schema is valid")
                bar.update(1)

                # Show configuration summary
                if experiment_config and hasattr(experiment_config, "tests"):
                    test_count = (
                        len(experiment_config.tests) if experiment_config.tests else 0
                    )
                    found = f"Found {test_count} test(s) in configuration"
                    runs = sum(test.iterations for test in experiment_config.tests)
                    if runs > test_count:
                        found += f", {runs} runs with replays"
                    click.echo(f"  ✅ {found}")

                    if show_schema:
                        click.echo("\n📖 Configuration Summary:")
                        if experiment_config.tests:
                            for i, test in enumerate(experiment_config.tests, 1):
                                replays = (
                                    f" ({test.iterations} runs)"
                                    if test.iterations > 1
                                    else ""
                                )
                                click.echo(f"  Test {i}: {test.name}{replays}")
                                if hasattr(test, "services") and test.services:
                                    service_count = len(test.services)
                                    click.echo(f"    Services: {service_count}")
                bar.update(1)

            except Exception as e:
                click.echo(f"  ❌ Configuration validation failed: {e}")

                if explain:
                    click.echo(f"\n{_explain_validation_error(e)}")

                    suggestions = _suggest_fixes(config_data, e)
                    if suggestions:
                        click.echo("\n💡 Suggestions:")
                        for suggestion in suggestions:
                            click.echo(f"   {suggestion}")

                if ctx.obj.get("debug", False):
                    import traceback

                    click.echo(traceback.format_exc(), err=True)
                raise click.Abort()

        if explain:
            click.echo("\n📋 Detailed Validation Report:")
            click.echo("   All validation checks passed")

        success_message("Configuration validation completed successfully")

    except (click.Abort, click.ClickException):
        # Each abort above was already told and has no text of its own;
        # handle_errors tells a click error
        raise
    except Exception as e:
        error_message(f"Validation error: {e}")
        if ctx.obj.get("debug", False):
            import traceback

            click.echo(traceback.format_exc(), err=True)
        raise click.Abort()


@config.command()
@click.option(
    "--format",
    type=click.Choice(["json", "yaml", "text"]),
    default="text",
    help="Output format for schema (default: text)",
)
@click.option(
    "--section", help="Show specific schema section (e.g., tests, logging, docker)"
)
@click.option(
    "--examples", is_flag=True, help="Include configuration examples in output"
)
@handle_errors
def schema(format, section, examples):
    """Display configuration schema and documentation.

    Shows the complete PANTHER configuration schema with detailed
    documentation for all sections and configuration options.

    \b
    Schema Sections:
    📝 Global configuration (logging, observers, paths)
    🧪 Test configuration (name, description, number of runs)
    🌐 Network environment configuration
    🔧 Service configuration (implementations, protocols)
    🐋 Docker configuration (images, user mapping)

    \b
    Examples:

    \b
        # Show complete schema
        panther config schema

    \b
        # JSON schema format
        panther config schema --format json

    \b
        # Specific section only
        panther config schema --section tests

    \b
        # Include examples
        panther config schema --examples
    """  # noqa: D301
    import json

    import yaml as pyyaml

    from panther.config.core.models import ExperimentConfig, GlobalConfig

    machine = format in ("json", "yaml")
    with result_on_stdout(machine):
        # Under json and yaml the banner and the examples go to stderr
        click.echo(
            colored("📖 PANTHER Configuration Schema", "blue", attrs=["bold"]),
            err=machine,
        )
        click.echo("=" * 50, err=machine)
        click.echo(err=machine)

        # Build the full schema from Pydantic models
        experiment_schema = ExperimentConfig.model_json_schema()
        global_schema = GlobalConfig.model_json_schema()

        # Combine into a single top-level schema
        full_schema = {
            "title": "PANTHER Configuration",
            "type": "object",
            "properties": {},
            "$defs": {},
        }
        # Add global config properties (logging, docker, paths, etc.)
        for key, prop in global_schema.get("properties", {}).items():
            full_schema["properties"][key] = prop
        # Add experiment config properties (tests, metadata)
        for key, prop in experiment_schema.get("properties", {}).items():
            full_schema["properties"][key] = prop
        # Merge $defs from both schemas
        for defs_key in ("$defs", "definitions"):
            full_schema.setdefault("$defs", {}).update(global_schema.get(defs_key, {}))
            full_schema["$defs"].update(experiment_schema.get(defs_key, {}))

        # Filter to section if requested
        schema_to_show = full_schema
        if section:
            if section in full_schema["properties"]:
                schema_to_show = {
                    "title": f"PANTHER Configuration - {section}",
                    "type": "object",
                    "properties": {section: full_schema["properties"][section]},
                    "$defs": full_schema.get("$defs", {}),
                }
            else:
                available = ", ".join(sorted(full_schema["properties"].keys()))
                error_message(f"Unknown section '{section}'. Available: {available}")
                raise click.Abort()

        if format == "json":
            click.echo(json.dumps(schema_to_show, indent=2))
        elif format == "yaml":
            click.echo("# PANTHER Configuration Schema (YAML)")
            click.echo(
                pyyaml.dump(schema_to_show, default_flow_style=False, sort_keys=False)
            )
        else:  # text
            _render_schema_text(schema_to_show)

        if examples:
            click.echo(
                colored("\n💡 Example Configuration (from model defaults):", "yellow"),
                err=machine,
            )
            try:
                example_config = {
                    "logging": {"level": "INFO", "enable_colors": True},
                    "tests": [
                        {
                            "name": "Example Test",
                            "description": "Generated from model defaults",
                            "network_environment": {"type": "docker_compose"},
                            "services": {
                                "server": {
                                    "implementation": {
                                        "name": "picoquic",
                                        "type": "iut",
                                    },
                                    "protocol": {"name": "quic", "role": "server"},
                                },
                                "client": {
                                    "implementation": {
                                        "name": "picoquic",
                                        "type": "iut",
                                    },
                                    "protocol": {
                                        "name": "quic",
                                        "role": "client",
                                        "target": "server",
                                    },
                                },
                            },
                        }
                    ],
                }
                click.echo(
                    pyyaml.dump(
                        example_config, default_flow_style=False, sort_keys=False
                    ),
                    err=machine,
                )
            except Exception as e:
                click.echo(f"  (Could not generate example: {e})", err=machine)


@config.command("list")
@click.option(
    "--directory",
    "-d",
    type=click.Path(exists=True),
    help="Root directory to scan (defaults to experiment-config/)",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["text", "json"]),
    default="text",
    help="Output format (default: text)",
)
@handle_errors
def list_cmd(directory, output_format):
    """List available experiment configurations.

    Recursively scans experiment-config/ (or a custom directory) and displays
    all YAML configuration files with metadata and summaries.

    \b
    Examples:

    \b
        # List all configs
        panther config list

    \b
        # List configs in a specific directory
        panther config list -d experiment-config/advanced

    \b
        # JSON output for scripting
        panther config list --format json
    """  # noqa: D301
    import json as json_mod

    from panther.core.utils.file_utils import ConfigurationLoader, FileUtils

    if directory is None:
        root = FileUtils.find_project_root() / "experiment-config"
    else:
        root = Path(directory)

    with result_on_stdout(output_format == "json"):
        configs = ConfigurationLoader.list_configs_recursive(root)

        if not configs:
            info_message(f"No configuration files found under {root}")
            if output_format == "json":
                # An empty JSON result still parses
                click.echo("[]")
            return

        if output_format == "json":
            # Convert datetime objects for JSON serialization
            for c in configs:
                if hasattr(c.get("modified"), "isoformat"):
                    c["modified"] = c["modified"].isoformat()
            click.echo(json_mod.dumps(configs, indent=2))
            return

        click.echo(
            colored(
                f"Found {len(configs)} configuration(s) under {root}",
                "blue",
                attrs=["bold"],
            )
        )
        click.echo()

        for c in configs:
            category = c.get("category", "")
            prefix = f"[{category}] " if category else ""
            click.echo(f"  {prefix}{colored(c['name'], 'cyan')}")

            summary = c.get("summary", {})
            if summary.get("test_count"):
                tests_str = ", ".join(summary.get("test_names", []))
                click.echo(f"    Tests: {summary['test_count']} ({tests_str})")
            if summary.get("protocols"):
                click.echo(f"    Protocols: {', '.join(summary['protocols'])}")
            if summary.get("services"):
                click.echo(f"    Services: {', '.join(summary['services'])}")
            if summary.get("environment"):
                click.echo(f"    Environment: {summary['environment']}")
            click.echo()

        success_message(f"Listed {len(configs)} configuration(s)")


@config.command()
@click.option(
    "--template",
    type=click.Choice(["minimal", "basic", "advanced", "performance", "security"]),
    default="basic",
    help="Configuration template type (default: basic)",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    help="Output file path (writes to stdout if not specified)",
)
@click.option(
    "--overwrite", is_flag=True, help="Overwrite existing file without confirmation"
)
@handle_errors
def generate(template, output, overwrite):
    """Generate configuration templates for common scenarios.

    Creates ready-to-use configuration templates for different testing
    scenarios, saving time.

    \b
    Available Templates:
    📝 minimal: Bare minimum configuration for quick testing
    🎯 basic: Standard configuration with common options
    ⚡ advanced: More settings than basic: log format, observers, timeouts
    📊 performance: Metrics of this machine and a CPU profile of the client
    🔒 security: Detailed logs, and notes on what PANTHER does not secure

    \b
    Examples:

    \b
        # Generate basic template to stdout
        panther config generate --template basic

    \b
        # Save minimal template to file
        panther config generate --template minimal --output test.yaml

    \b
        # Generate performance template
        panther config generate --template performance --output perf-test.yaml

    \b
        # Overwrite existing file
        panther config generate --template advanced -o config.yaml --overwrite

    \b
    Template Features:
    • Minimal: Essential configuration for basic testing
    • Basic: Logging, output folder and wait
    • Advanced: Log format, observers, image builds, timeouts and wait
    • Performance: Profiling and resource monitoring enabled
    • Security: Debug logs; no scan, attack or formal verification
    """  # noqa: D301
    # Without --output, stdout carries only the template
    click.echo(
        colored(
            f"📄 Generating {template} configuration template", "blue", attrs=["bold"]
        ),
        err=not output,
    )

    # Check for file conflicts
    if output:
        output = Path(output)  # Ensure output is a Path object
        if output.exists() and not overwrite:
            if not click.confirm(f"File {output} already exists. Overwrite?"):
                info_message("Generation cancelled")
                return

    template_content = _generate_template_content(template)

    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        with open(output, "w") as f:
            f.write(template_content)
        success_message(f"Template generated: {output}")
        info_message(f"Validate with: panther config validate --config {output}")
    else:
        with result_on_stdout(not output):
            click.echo(template_content)
            success_message("Template generated successfully")


def _generate_template_content(template: str) -> str:
    """Generate template content based on template type."""
    base_config = {
        "minimal": """# Minimal PANTHER Configuration Template
logging:
  level: INFO

tests:
  - name: "Basic Test"
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: server
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: client
          target: server
""",
        "basic": """# Basic PANTHER Configuration Template
logging:
  level: INFO
  enable_colors: true

observers:
  logger:
    enabled: true

paths:
  output_dir: "outputs"

tests:
  - name: "Basic Test"
    description: "Standard configuration template"
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: server
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: client
          target: server
    steps:
      wait: 30
""",
        "advanced": """# Advanced PANTHER Configuration Template
logging:
  level: INFO
  format: "%(asctime)s [%(levelname)s] - %(module)s - %(message)s"
  enable_colors: true

observers:
  logger:
    enabled: true
    log_level: "INFO"
  metrics:
    enabled: true
    collect_system_metrics: true
  storage:
    enabled: true

paths:
  output_dir: "outputs"

docker:
  force_build_docker_image: false

tests:
  - name: "Advanced Test"
    description: "More settings than the basic configuration template"
    # How often the whole test runs. 10 would run it ten times, one run after
    # the other, each with new services and a result of its own.
    iterations: 1
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: server
        timeout: 120
        # PANTHER generates the certificate pair. To use your own cert.pem and
        # key.pem, mount their folder: volumes: ["./certs:/opt/certs"]
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          version: rfc9000
          role: client
          target: server
        timeout: 120
        # PANTHER has no setting of its own for picoquic's certificate check. For
        # aioquic it has client_insecure, which is true (no check) by default.
    steps:
      wait: 60
""",
        "performance": """# Performance Testing PANTHER Configuration Template
logging:
  level: INFO
  enable_colors: true

observers:
  logger:
    enabled: true
  metrics:
    enabled: true
    collect_system_metrics: true
    # Seconds between two samples of the machine and of PANTHER's own process.
    # metrics.json keeps their last values and each test's statistics.
    metric_collection_interval: 1
    # Seconds between two samples of the machine. metrics.json keeps them all.
    resource_collection_interval: 1

# Writes metrics/metrics.json in the experiment's folder. Its figures are of the
# machine PANTHER runs on and of PANTHER's own process, not of each container.
metrics:
  enabled: true

paths:
  output_dir: "outputs/performance"

tests:
  - name: "Performance Test"
    description: "Resource metrics of this machine and a CPU profile of the client"
    # How often the whole test runs. 10 would run it ten times, one run after
    # the other, each with new services and a result of its own.
    iterations: 1
    network_environment:
      type: docker_compose
    # A CPU profile is written when the program ends by itself, as the client
    # does. On ARM, add profiler_library: /usr/local/lib/libprofiler.so to the
    # entry: without it the client runs, but no profile is written.
    execution_environment:
      - type: gperf_cpu
        services: ["client"]
    # PANTHER sets no CPU or memory limit on a service. Each timeout is longer
    # than the wait below: a service stopped at its timeout ends the wait.
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: server
        timeout: 360
      # PANTHER has no load generator: this client opens one connection.
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: client
          target: server
        timeout: 360
    steps:
      # Five minutes at most: the wait ends sooner when a service's program
      # ends, as the client's does. There is no warm-up or cool-down.
      wait: 300
""",
        "security": """# Security Testing PANTHER Configuration Template
# PANTHER has no setting for security monitoring, a vulnerability scan or a
# generic penetration-test tool: run such a tool yourself. Formal verification
# needs a tester service: implementation name panther_ivy, type testers and
# test, the name of an Ivy test. Set steps.wait above that service's timeout
# plus the time its compile takes.
logging:
  level: DEBUG
  enable_colors: true

observers:
  logger:
    enabled: true

paths:
  output_dir: "outputs/security"

tests:
  - name: "Security Test"
    description: "Two QUIC endpoints with detailed logs"
    # The containers are neither isolated nor hardened: they reach other
    # networks, the server's port (UDP 4443) is open on every network interface
    # of this machine, and they run with added capabilities and no seccomp
    # filter. PANTHER has no setting for it: test only software you trust, on a
    # spare machine.
    network_environment:
      type: docker_compose
    # Nor has it one of its own for picoquic's TLS version, cipher suites or
    # certificate check: picoquic's defaults hold. Any options picoquic has for
    # them go in version.client.protocol.additional_parameters on the client
    # (version.server on the server), which replaces PANTHER's own extra
    # options, or in command_override, which replaces the whole command line.
    # PANTHER runs some other clients (aioquic, quiche, quinn) with the
    # certificate check off; for aioquic, client_insecure: false on the client
    # turns it on.
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: server
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: client
          target: server
    steps:
      wait: 60
""",
    }

    return base_config.get(template, base_config["basic"])


def _read_design_base(from_file):
    """Read a --from-file configuration that design adds its test to.

    Args:
        from_file: Path of the existing configuration.

    Returns:
        The loaded configuration (None for an empty file).

    Raises:
        click.Abort: The file cannot be read as YAML (the error is logged).
        click.ClickException: The file is not a mapping whose tests section,
            if present, is a list.
    """
    import yaml

    info_message(f"Starting from existing configuration: {from_file}")
    try:
        with open(from_file, "r") as f:
            base_config = yaml.safe_load(f)
    except Exception as e:
        error_message(f"Error loading base configuration: {e}")
        raise click.Abort()
    # The new test is appended to the file's tests list, so refuse a
    # file that has no such list before asking any question
    if base_config is not None and not (
        isinstance(base_config, dict) and isinstance(base_config.get("tests", []), list)
    ):
        # Raised, not logged, so design's handler reports it once
        raise click.ClickException(
            f"Error loading base configuration: {from_file} must be a "
            "mapping whose tests section, if present, is a list"
        )
    return base_config


def _add_design_tests(base_config, content):
    """Return base_config as YAML with content's tests after its own.

    Args:
        base_config: The --from-file configuration, a non-empty mapping.
        content: The YAML text design generated.

    Returns:
        The merged configuration as YAML text.
    """
    import yaml

    new_config = yaml.safe_load(content)
    base_config.setdefault("tests", []).extend(new_config["tests"])
    return yaml.dump(base_config, default_flow_style=False)


def _check_design_output(output: Path) -> bool:
    """Refuse a place where design could not write its file.

    A file that is there is written over in place, so only the file itself has
    to be writable. For a new file it is the folder, or the closest one above
    it that exists: design makes the folders that are missing.

    Args:
        output: The --output path.

    Returns:
        True when a file is there, which writing would replace.

    Raises:
        click.ClickException: The file could not be written. The message names
            the path and the reason.
    """

    def refuse(reason: str) -> click.ClickException:
        return click.ClickException(f"Cannot write {printable_path(output)}: {reason}")

    try:
        os.stat(output)
    except OSError as e:
        if e.errno not in (errno.ENOENT, errno.ENOTDIR):
            raise refuse(e.strerror) from e
    else:
        if output.is_dir():
            raise refuse("it is a folder")
        if not os.access(output, os.W_OK):
            raise refuse("you may not write to this file")
        return True

    if output.is_symlink():
        # Writing makes the file the link names, but not that file's folder
        folder = Path(os.path.realpath(output)).parent
    else:
        folder = output.parent
        while not os.path.lexists(folder) and folder != folder.parent:
            folder = folder.parent
    if not folder.is_dir():
        raise refuse(f"{printable_path(folder)} is not a folder")
    if not os.access(folder, os.W_OK | os.X_OK):
        raise refuse(f"you may not write to the folder {printable_path(folder)}")
    return False


def _registered_protocols() -> Dict[str, Dict[str, Any]]:
    """Return the metadata of each protocol a plugin registers, by its name."""
    import panther.plugins.protocols as protocols_package
    from panther.plugins.core.plugin_decorators import get_protocol_plugins
    from panther.plugins.core.plugin_discovery import PluginDiscovery

    PluginDiscovery(
        plugin_directories=[str(Path(protocols_package.__file__).parent)]
    ).scan_and_import_plugins()
    return {meta["name"]: meta for _cls, meta in get_protocol_plugins().values()}


def _default_implementation(protocol: str, env_type: str) -> Optional[str]:
    """Return the implementation design proposes for a protocol.

    Under shadow_ns one that registers the capability ``shadow`` comes first,
    and elsewhere one that does not. Then picoquic comes before the others,
    which follow by name.

    Args:
        protocol: The name of the test's protocol.
        env_type: The name of the test's network environment.

    Returns:
        The name of a registered implementation that supports the protocol, or
        None when there is none.
    """
    import panther.plugins.services.iut as iut_package
    from panther.plugins.core.plugin_decorators import list_all_decorated_plugins
    from panther.plugins.core.plugin_discovery import PluginDiscovery

    PluginDiscovery(
        plugin_directories=[str(Path(iut_package.__file__).parent)]
    ).scan_and_import_plugins()
    fitting = [
        manifest
        for manifest in list_all_decorated_plugins()
        if manifest.type.value == "iut" and protocol in manifest.supported_protocols
    ]
    under_shadow = env_type == "shadow_ns"
    fitting.sort(
        key=lambda manifest: (
            ("shadow" in manifest.capabilities) != under_shadow,
            manifest.name != "picoquic",
            manifest.name,
        )
    )
    return fitting[0].name if fitting else None


@config.command()
@click.option(
    "--output",
    "-o",
    type=click.Path(),
    required=True,
    help="Output file path for the generated configuration",
)
@click.option(
    "--from-file",
    type=click.Path(exists=True),
    help="Start from an existing configuration file",
)
@click.option(
    "--quick",
    is_flag=True,
    help="Quick mode - use defaults and skip optional configurations",
)
@click.option(
    "--non-interactive",
    is_flag=True,
    help="Non-interactive mode for automated usage; needs --overwrite when the "
    "output file exists",
)
@click.option(
    "--overwrite", is_flag=True, help="Overwrite existing file without confirmation"
)
@handle_errors
@pass_context_and_setup_logging
def design(ctx, output, from_file, quick, non_interactive, overwrite):
    """Interactive configuration designer.

    Create an experiment configuration by answering guided prompts. The
    designer does not validate what it writes: check the file with
    'panther config validate' before running it.

    \b
    Design Features:
    🎨 Interactive step-by-step configuration
    💡 A default answer for every prompt, if an implementation fits the protocol
    📋 Start from an existing configuration with --from-file

    \b
    Examples:

    \b
        # Start fresh interactive design
        panther config design --output my-experiment.yaml

    \b
        # Quick mode with defaults
        panther config design --output test.yaml --quick

    \b
        # Start from existing configuration
        panther config design --output modified.yaml --from-file existing.yaml

    \b
        # Non-interactive for automation (writes a fixed test, after any
        # --from-file tests)
        panther config design --output auto.yaml --non-interactive

    \b
        # Replace the output file if it exists, without being asked
        panther config design --output auto.yaml --non-interactive --overwrite

    \b
    Design Process:
    1. Load the --from-file configuration, if one is given
    2. Configure test parameters (name, description; number of runs
       and timeout unless --quick)
    3. Set up network environment (docker_compose,
       localhost_single_container or shadow_ns)
    4. Choose the protocol and its version (unless --quick)
    5. Choose the server and client implementations (unless --quick)
    6. Preview the configuration and confirm it (unless --quick)
    7. Save to output file, the new test after any --from-file tests
    """  # noqa: D301
    click.echo(
        colored("🎨 PANTHER Interactive Configuration Designer", "blue", attrs=["bold"])
    )
    click.echo("=" * 60)
    click.echo()

    output = Path(output)  # click.Path() returns str, convert to Path

    # Check for file conflicts before any question is asked
    if _check_design_output(output) and not overwrite:
        if non_interactive:
            raise click.ClickException(
                f"File {printable_path(output)} already exists. "
                "Use --overwrite to replace it"
            )
        if not click.confirm(f"File {output} already exists. Overwrite?"):
            info_message("Design session cancelled")
            return

    if non_interactive:
        info_message("Running in non-interactive mode")

        # Generate a basic configuration automatically
        template_content = """# Auto-generated PANTHER Configuration
logging:
  level: INFO
  enable_colors: true

observers:
  logger:
    enabled: true

paths:
  output_dir: "outputs"

tests:
  - name: "Auto-generated Test"
    description: "Configuration created in non-interactive mode"
    network_environment:
      type: docker_compose
    iterations: 1
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: server
        timeout: 60
      client:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: client
          target: server
        timeout: 60
    steps:
      wait: 30
"""

        # Add the fixed test to a --from-file configuration, as the
        # interactive designer adds its test
        base_config = _read_design_base(from_file) if from_file else None
        if base_config:
            template_content = _add_design_tests(base_config, template_content)

        output.parent.mkdir(parents=True, exist_ok=True)
        with open(output, "w") as f:
            f.write(template_content)

        success_message(f"Configuration created: {output}")
        info_message(f"Validate with: panther config validate --config {output}")
        return

    try:
        import yaml

        # Load base configuration if starting from an existing file
        base_config = _read_design_base(from_file) if from_file else None

        info_message("Starting interactive configuration designer...")

        # Basic interactive prompts
        name = click.prompt("Test name", default="Interactive Test")
        description = click.prompt(
            "Test description", default="Created with interactive designer"
        )

        # Environment selection
        env_choices = ["docker_compose", "localhost_single_container", "shadow_ns"]
        env_type = click.prompt(
            "Network environment type",
            type=click.Choice(env_choices),
            default="docker_compose",
        )

        if not quick:
            iterations = click.prompt(
                "How many times the whole test runs (1 = once)", type=int, default=1
            )
            timeout = click.prompt("Service timeout (seconds)", type=int, default=60)

            # Protocol selection: the protocols a plugin registers
            protocols = _registered_protocols()
            protocol_choices = sorted(protocols)
            if not protocol_choices:
                raise click.ClickException(
                    "No protocol plugin is registered under panther/plugins/protocols"
                )
            protocol = click.prompt(
                "Protocol",
                type=click.Choice(protocol_choices),
                default="quic" if "quic" in protocol_choices else protocol_choices[0],
            )
            version = None
            versions = protocols[protocol].get("versions")
            if versions:
                version = click.prompt(
                    "Protocol version",
                    type=click.Choice(versions),
                    default=protocols[protocol].get("default_version"),
                )

            # Implementation selection: any name is taken, and the default is
            # one that is registered for the protocol
            proposed = _default_implementation(protocol, env_type)
            server_impl = click.prompt("Server implementation", default=proposed)
            client_impl = click.prompt("Client implementation", default=proposed)
        else:
            iterations = 1
            timeout = 60
            protocol = "quic"
            version = None
            server_impl = _default_implementation(protocol, env_type) or "picoquic"
            client_impl = server_impl

        # Without a version in the file, a run takes the protocol's default
        protocol_entry = {"name": protocol}
        if version is not None:
            protocol_entry["version"] = version

        # Generate configuration based on prompts. YAML's own writer quotes
        # an answer that would not be read back as it was typed
        designed_test = {
            "name": name,
            "description": description,
            "network_environment": {"type": env_type},
            "iterations": iterations,
            "services": {
                "server": {
                    "implementation": {"name": server_impl, "type": "iut"},
                    "protocol": {**protocol_entry, "role": "server"},
                    "timeout": timeout,
                },
                "client": {
                    "implementation": {"name": client_impl, "type": "iut"},
                    "protocol": {
                        **protocol_entry,
                        "role": "client",
                        "target": "server",
                    },
                    "timeout": timeout,
                },
            },
            "steps": {"wait": timeout // 2},
        }
        # Letters stay readable, unless an answer holds U+0085: written as it
        # is, that one is read back as a line break
        answers = (name, description, server_impl, client_impl)
        test_content = textwrap.indent(
            yaml.safe_dump(
                [designed_test],
                allow_unicode=not any("\x85" in answer for answer in answers),
                sort_keys=False,
                width=float("inf"),
            ),
            "  ",
        )
        config_content = f"""# Interactive PANTHER Configuration
# Created with panther config design

logging:
  level: INFO
  enable_colors: true

observers:
  logger:
    enabled: true
    log_level: INFO

paths:
  output_dir: "outputs"

tests:
{test_content}"""

        # Merge with base configuration if provided
        if base_config:
            config_content = _add_design_tests(base_config, config_content)

        # Preview configuration
        if not quick:
            click.echo(colored("\n📋 Preview of generated configuration:", "yellow"))
            if base_config:
                # The merged file starts with what the user already has
                click.echo(
                    f"{test_content}This test is added after any tests in {from_file}"
                )
            else:
                preview = (
                    config_content[:400] + "..."
                    if len(config_content) > 400
                    else config_content
                )
                click.echo(preview)

            if not click.confirm("\nSave this configuration?"):
                info_message("Configuration design cancelled")
                return

        # Save configuration
        output.parent.mkdir(parents=True, exist_ok=True)
        with open(output, "w") as f:
            f.write(config_content)

        success_message(f"Configuration successfully created: {output}")
        info_message(f"Validate with: panther config validate --config {output}")

    except KeyboardInterrupt:
        info_message("\nDesign session cancelled by user")
        raise click.Abort()
    except click.exceptions.Abort:
        # Ctrl-C or the end of the input at a prompt, which handle_errors
        # tells, or a --from-file that was already said to be unreadable
        raise
    except Exception as e:
        error_message(f"Design session failed: {e}")
        if ctx.obj.get("debug", False):
            import traceback

            click.echo(traceback.format_exc(), err=True)
        raise click.Abort()


if __name__ == "__main__":
    config()
