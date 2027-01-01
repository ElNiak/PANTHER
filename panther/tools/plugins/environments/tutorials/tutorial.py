#!/usr/bin/env python3
"""Interactive Environment Plugin Tutorial for PANTHER.

This tutorial guides you through creating environment plugins for PANTHER,
including both network and execution environment types. Its menus and
``--create`` write the plugin that ``panther create plugin environment``
writes: ``plugin_creator.create_plugin`` renders its importable, registered
base file into the folder plugin discovery scans.

Author: PANTHER Development Team
License: MIT
"""

import argparse
import ast
import os
import shlex
import sys
from pathlib import Path

from panther.plugins.core.plugin_discovery import is_skipped_plugin_folder
from panther.tools.plugins import plugin_creator

#: The files the integration step writes into its ``integration_example`` folder.
INTEGRATION_EXAMPLE_FILES = (
    "communication_example.py",
    "multi_environment_example.yaml",
)


class EnvironmentPluginTutorial:
    """Interactive tutorial for creating PANTHER environment plugins."""

    def __init__(self, output_dir: str | Path | None = None):
        """Keep the folder that receives the tutorial's plugins and examples.

        Args:
            output_dir: The folder that receives a new plugin's folder and the
                integration step's ``integration_example`` folder. When None,
                a plugin is written where ``panther create plugin environment``
                writes it, ``get_plugin_root()/environments/<kind>/<name>``,
                and the examples go beside the kind folders, into
                ``get_plugin_root()/environments/integration_example``.
        """
        # Absolute: a README names its folder, and is read from any other one
        self.output_dir = Path(output_dir).absolute() if output_dir else None

    def run(self, args: argparse.Namespace | None = None) -> int:
        """Run the interactive tutorial, or create a plugin directly.

        Args:
            args: Parsed arguments; ``create`` names a plugin to create
                directly, as the ``kind``.

        Returns:
            int: 0 when the tutorial ends or the plugin is created, 1 when
            the plugin is not created or a file cannot be written.
        """
        try:
            if args and args.create:
                return 0 if self.create_new_plugin(args.create, args.kind) else 1
            self.run_menu()
        except OSError as e:
            print(f"\n❌ Tutorial error: {e}")
            return 1
        return 0

    def run_menu(self):
        """Show the menu and run what is chosen, until the user exits."""
        self.display_header()

        # Tutorial menu
        while True:
            choice = self.display_menu()

            if choice == "1":
                self.network_environment_tutorial()
            elif choice == "2":
                self.execution_environment_tutorial()
            elif choice == "3":
                self.integration_tutorial()
            elif choice == "4":
                self.show_examples()
            elif choice == "5":
                print("\n✅ Tutorial completed! Happy coding!")
                break
            else:
                print("❌ Invalid choice. Please try again.")

    def display_header(self):
        """Display tutorial header."""
        print("=" * 80)
        print("🌐 PANTHER Environment Plugin Development Tutorial")
        print("=" * 80)
        print()
        print("Welcome to the interactive environment plugin tutorial!")
        print("This tutorial will guide you through creating:")
        print("• Network Environment Plugins (docker_compose, shadow_ns, etc.)")
        print("• Execution Environment Plugins (memcheck, strace, profiling, etc.)")
        print("• Integration patterns and best practices")
        print()

    def display_menu(self):
        """Display main menu and get user choice."""
        print("\n" + "─" * 60)
        print("📋 TUTORIAL MENU")
        print("─" * 60)
        print("1. 🌐 Network Environment Plugin Tutorial")
        print("2. ⚙️  Execution Environment Plugin Tutorial")
        print("3. 🔗 Integration & Best Practices")
        print("4. 📚 Show Real Examples")
        print("5. 🚪 Exit Tutorial")
        print("─" * 60)

        return input("\nSelect option (1-5): ").strip()

    def network_environment_tutorial(self):
        """Tutorial for network environment plugins."""
        print("\n" + "🌐" * 30)
        print("NETWORK ENVIRONMENT PLUGIN TUTORIAL")
        print("🌐" * 30)

        # Get plugin details
        plugin_name = self.get_input(
            "Enter network environment plugin name",
            "my_network_env",
            "Plugin name (e.g., 'kubernetes', 'mininet', 'custom_docker')",
        )

        plugin_description = self.get_input(
            "Enter plugin description",
            "Custom network environment for testing",
            "Brief description of the environment",
        )

        self._generate_plugin(plugin_name, plugin_description, "network_environment")

    def execution_environment_tutorial(self):
        """Tutorial for execution environment plugins."""
        print("\n" + "⚙️" * 30)
        print("EXECUTION ENVIRONMENT PLUGIN TUTORIAL")
        print("⚙️" * 30)

        # Get plugin details
        plugin_name = self.get_input(
            "Enter execution environment plugin name",
            "my_exec_env",
            "Plugin name (e.g., 'custom_profiler', 'security_scanner', 'monitor')",
        )

        plugin_description = self.get_input(
            "Enter plugin description",
            "Custom execution environment for analysis",
            "Brief description of the execution environment",
        )

        self._generate_plugin(plugin_name, plugin_description, "execution_environment")

    def _generate_plugin(self, name: str, description: str, kind: str) -> bool:
        """Write a plugin of a kind with the plugin creator, then its README.

        Args:
            name: The plugin's name.
            description: The plugin's description, for its README.
            kind: network_environment or execution_environment.

        Returns:
            bool: True if the plugin was written, False if the plugin creator
            refused or failed.
        """
        if not plugin_creator.create_plugin(
            "environment", name, kind=kind, output_dir=self.output_dir
        ):
            return False
        plugin_dir = plugin_creator.get_plugin_destination(
            "environment", name, kind=kind, output_dir=self.output_dir
        )
        self._create_environment_readme(
            plugin_dir, name, description, kind.split("_")[0]
        )

        print(f"\n✅ {kind.replace('_', ' ').capitalize()} plugin '{name}' generated!")
        print(f"📁 Location: {plugin_dir}")
        self.show_next_steps(plugin_dir)
        return True

    @staticmethod
    def _read_plugin_class(plugin_dir: Path, name: str):
        """Read the class the plugin creator wrote into ``<name>.py``.

        Without Jinja2 the creator copies its template as it is and writes no
        ``<name>.py``; then, as when the file defines no class, the class
        name is the one the creator gives (``get_plugin_class_name``).

        Args:
            plugin_dir: The plugin's folder.
            name: The plugin's name.

        Returns:
            tuple: The class's name, and each of its methods but the
            constructor with the first line of its docstring; None for the
            methods when there is no class to read.
        """
        base_file = plugin_dir / f"{name}.py"
        classes = (
            [
                node
                for node in ast.parse(base_file.read_text()).body
                if isinstance(node, ast.ClassDef)
            ]
            if base_file.is_file()
            else []
        )
        if not classes:
            # Both kinds of environment are named by one rule
            kind = plugin_creator.PLUGIN_KINDS["environment"][0]
            return plugin_creator.get_plugin_class_name(name, kind), None
        class_node = classes[0]
        methods = [
            (node.name, (ast.get_docstring(node) or "").partition("\n")[0])
            for node in class_node.body
            if isinstance(node, ast.FunctionDef) and node.name != "__init__"
        ]
        return class_node.name, methods

    def _create_environment_readme(
        self,
        plugin_dir: Path,
        name: str,
        description: str,
        env_type: str,
    ):
        """Create a comprehensive README for the environment plugin.

        The README describes the files the plugin creator wrote and the
        class in the rendered ``<name>.py``, with its methods; without such a
        class it says that the class has to be written. It says that
        PANTHER registers the class with nothing to install only when there
        is one and the plugin's folder is one plugin discovery scans.

        Args:
            plugin_dir: The plugin's folder, which receives ``README.md``.
            name: The plugin's name.
            description: The plugin's description.
            env_type: network or execution.
        """
        kind = f"{env_type}_environment"
        class_name, methods = self._read_plugin_class(plugin_dir, name)
        quoted_dir = shlex.quote(str(plugin_dir))
        scanned = plugin_creator.is_scanned_folder(plugin_dir.parent)
        if scanned and methods is None:
            registration = (
                f"Plugin discovery scans `{plugin_dir.parent}`: once\n"
                f"`{name}.py` holds the class, PANTHER registers it from there."
            )
        elif scanned:
            registration = (
                f"Plugin discovery scans `{plugin_dir.parent}`: PANTHER imports\n"
                f"`{name}.py` from there and registers the class, so there is\n"
                "nothing to install or build."
            )
        else:
            registration = plugin_creator.unscanned_folder_message(
                plugin_dir, "environment", kind
            )
        if methods is None:
            overview = (
                f"This **{env_type} environment plugin** for the PANTHER testing "
                f"framework has\nno `{class_name}` class yet: write it in\n"
                f"`{name}.py`, registered as `{kind}:{name}`."
            )
            class_file = ""
            origin = ""
            features = f"None until `{class_name}` is written.\n"
            usage = (
                f"Once `{class_name}` is written, a test that names the plugin, as\n"
                "the next example does, builds it."
            )
            extending = (
                f"write the\n`{class_name}` class in `{name}.py`, with the methods\n"
                "PANTHER's environment interface asks for.\n"
            )
        else:
            overview = (
                f"The `{class_name}` class in `{name}.py` is this **{env_type} "
                "environment\nplugin** for the PANTHER testing framework, registered "
                f"as `{kind}:{name}`.\nIts methods are listed under Features. Each one "
                "you have to write raises an\nerror that names it until you do."
            )
            class_file = (
                f"- `{name}.py`: the `{class_name}` class, registered as "
                f"`{kind}:{name}`\n"
            )
            origin = ", as the plugin creator wrote them"
            features = f"`{class_name}` has these methods:\n\n" + "".join(
                f"- `{method}`: {summary}\n" for method, summary in methods
            )
            called = (
                " and calls its `initialize`, `setup_environment`, `run` and\n"
                "`teardown_environment` methods, in that order."
                if env_type == "network"
                else ", and the test's network environment calls its\n"
                "`setup_environment` method when it applies execution environments, "
                "as\n`docker_compose` does. The test calls its "
                "`teardown_environment` method at its\nend: PANTHER's default does "
                "nothing, so override it to release what\n`setup_environment` set up."
            )
            usage = (
                "A test that names the plugin, as the next example does, builds\n"
                f"`{class_name}`{called}"
            )
            extending = (
                f"edit `{name}.py`: write\nthe methods of `{class_name}` that raise "
                "an error, listed under\nFeatures, and add the methods the "
                "environment needs.\n"
            )
        readme_content = f"""# {name.title().replace("_", " ")} Environment Plugin

{description}

## Overview

{overview}

## Features

{features}
## Installation

### Prerequisites

- Python 3.10+ with PANTHER

### Setup

The plugin creator wrote the plugin into `{plugin_dir}`:

- `__init__.py`: the plugin's package
{class_file}
The environment plugin tutorial added `README.md`, this file.

{registration}

## Configuration

### Basic Configuration

```yaml
# The plugin's name, kind and class{origin}
name: "{name}"
type: "{kind}"
plugin_class: "{class_name}"
```

## Usage Examples

### Basic Usage

{usage}

### Integration with PANTHER

```yaml
# experiment.yaml
tests:
  - name: "test_with_{name}"
"""

        if env_type == "network":
            readme_content += f"""    # The test's network environment: this plugin
    network_environment:
      type: {name}
"""
        else:
            readme_content += f"""    network_environment:
      type: docker_compose
    # Execution environments: a list of entries, each naming its plugin by type
    execution_environment:
      - type: {name}
"""

        readme_content += """    services:
      quic_server:
        implementation: { name: picoquic, type: iut }
        protocol: { name: quic, version: rfc9000, role: server }
      quic_client:
        implementation: { name: picoquic, type: iut }
        protocol: { name: quic, version: rfc9000, role: client, target: quic_server }
```
"""

        readme_content += f"""
## Output and Reports

The plugin registers no output yet. A test collects an environment's outputs
from its `collect_outputs` method, which returns the path of each output by its
type, and its `get_output_metadata` method: write both in `{name}.py` to have
yours collected.

## Troubleshooting

### Common Issues

1. **Plugin Not Found**:
   ```bash
   # Verify plugin location
   ls {quoted_dir}

   # Check plugin registration
   panther plugins list --type {kind}
   ```
"""

        if env_type == "execution":
            readme_content += f"""
2. **Execution Failures**:
   ```bash
   # Find the plugin's lines in the experiments' logs
   grep {name} "${{PANTHER_OUTPUT_DIR:-outputs}}"/*/experiment.log
   ```
"""

        readme_content += """
### Debug Mode

Enable debug logging for detailed troubleshooting:

```bash
# Run with debug output
PANTHER_LOG_LEVEL=DEBUG panther run --config experiment.yaml
```

## Development

### Extending the Plugin

"""

        readme_content += f"To extend the {name} {env_type} environment, {extending}"

        readme_content += f"""
### Testing

Check the plugin:

```bash
panther plugins validate {quoted_dir}
```

## Contributing

1. **Fork the repository**
2. **Create a feature branch**
3. **Make your changes**
4. **Add tests**
5. **Submit a pull request**

## License

This plugin is licensed under the MIT License.

## Support

For support and questions:

- **Documentation**: [PANTHER Documentation](https://elniak.github.io/PANTHER/)
- **Issues**: [GitHub Issues](https://github.com/ElNiak/PANTHER/issues)

---

*Generated by PANTHER Environment Plugin Tutorial*
"""

        (plugin_dir / "README.md").write_text(readme_content)

    def integration_tutorial(self):
        """Tutorial for integration patterns and best practices."""
        print("\n" + "🔗" * 30)
        print("INTEGRATION & BEST PRACTICES TUTORIAL")
        print("🔗" * 30)

        topics = [
            "1. Multi-Environment Integration",
            "2. Plugin Communication Patterns",
            "3. Configuration Management",
            "4. Error Handling & Recovery",
            "5. Performance Optimization",
            "6. Testing Strategies",
            "7. Documentation Standards",
        ]

        print("\n📋 Available Integration Topics:")
        for topic in topics:
            print(f"   {topic}")

        print("\n💡 Integration Best Practices:")
        print("   • Design plugins to be composable and reusable")
        print("   • Use consistent configuration schemas")
        print("   • Implement proper error handling and cleanup")
        print("   • Follow PANTHER naming conventions")
        print("   • Document all public interfaces")
        print("   • Include comprehensive tests")
        print("   • Optimize for performance and resource usage")

        # Create integration example where the menus write plugins
        examples_root = (
            Path(self.output_dir)
            if self.output_dir
            else plugin_creator.get_plugin_root() / "environments"
        )
        integration_dir = examples_root / "integration_example"
        # A file, or a link to nothing, where the folder goes is no folder to
        # write into; lexists sees a dangling link, which exists() does not.
        if os.path.lexists(integration_dir) and not integration_dir.is_dir():
            print(f"\n❌ {integration_dir} is not a folder: nothing is written there")
            return
        # Write only into a folder that holds nothing but earlier examples: a
        # plugin named integration_example lives in a folder of that name.
        earlier = (
            sorted(entry.name for entry in integration_dir.iterdir())
            if integration_dir.is_dir()
            else []
        )
        if any(entry not in INTEGRATION_EXAMPLE_FILES for entry in earlier):
            print(
                f"\n❌ {integration_dir} holds files other than the integration "
                "examples: nothing is written there"
            )
            return
        if earlier:
            print(
                "\n⚠️  Replacing the earlier integration examples in "
                f"{integration_dir}: {', '.join(earlier)}"
            )
        integration_dir.mkdir(parents=True, exist_ok=True)

        example_path = (integration_dir / "multi_environment_example.yaml").resolve()
        multi_env_example = (
            "# Multi-Environment Integration Example\n"
            "#\n"
            "# This experiment config uses multiple environment plugins together in a\n"
            "# single PANTHER test. Run it from the root of the PANTHER checkout\n"
            "# with:\n"
            "#\n"
            f"#   panther run --config {shlex.quote(str(example_path))}\n"
        )
        multi_env_example += """\
tests:
  - name: "integrated_test"
    description: "Testing with a network and an execution environment"
    # The test's network environment
    network_environment:
      type: docker_compose
    # Execution environments: a list of entries, each naming its plugin by type
    execution_environment:
      - type: gperf_cpu
        sampling_frequency: 1000
    services:
      quic_server:
        implementation: { name: picoquic, type: iut }
        protocol: { name: quic, version: rfc9000, role: server }
      quic_client:
        implementation: { name: picoquic, type: iut }
        protocol: { name: quic, version: rfc9000, role: client, target: quic_server }
"""

        example_path.write_text(multi_env_example)

        # Plugin communication example
        communication_example = '''"""Plugin communication example.

Two environment plugins share data through PANTHER's event manager. Each one
registers an observer for the events it wants, and sends its own events with
notify. Run this file to see it.
"""

from typing import Any, Dict

from panther.config.core.models import EnvironmentConfig
from panther.core.events.base.event_base import BaseEvent, EventType
from panther.core.events.service.events import ServiceDeploymentCompletedEvent
from panther.core.observer.base.observer_interface import IObserver
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments import environment_interface


class EnvironmentObserver(IObserver):
    """Hand each event of the event manager to an environment plugin."""

    def __init__(self, environment: environment_interface.IEnvironmentPlugin):
        """Keep the plugin that handles the events."""
        super().__init__()
        self.environment = environment

    def on_event(self, event: BaseEvent) -> None:
        """Give an event to the plugin."""
        self.environment.handle_event(event)


class CommunicatingEnvironment(environment_interface.IEnvironmentPlugin):
    """Example environment plugin that communicates with other plugins."""

    def __init__(
        self,
        env_config_to_test: EnvironmentConfig,
        output_dir: str,
        env_type: str,
        env_sub_type: str,
        event_manager: EventManager,
    ):
        """Register for the events of the services and of other plugins."""
        super().__init__(
            env_config_to_test,
            output_dir,
            env_type,
            env_sub_type,
            event_manager,
        )
        self.shared_data: Dict[str, Any] = {}
        self.observer = EnvironmentObserver(self)
        event_manager.register_observer(
            self.observer,
            ["service.deployment_completed", "environment.data_shared"],
        )

    def share_data(self, key: str, value: Any) -> None:
        """Send data to every plugin that listens, this one included."""
        self.event_manager.notify(
            BaseEvent(
                "data_shared",
                EventType.ENVIRONMENT,
                self.env_sub_type,
                {"key": key, "value": value},
            )
        )

    def handle_event(self, event: BaseEvent) -> None:
        """Keep shared data, and share what a deployed service is."""
        if event.get_type() == "environment.data_shared":
            self.shared_data[event.data["key"]] = event.data["value"]
        elif self.is_network_environment():
            # Only the network environment shares it, so it is sent once
            name = event.data["service_name"]
            self.share_data(f"service_{name}", event.data)

    def is_network_environment(self) -> bool:
        """Tell a network environment from an execution environment."""
        return self.env_type == "network_environment"

    def initialize(
        self,
        test_config,
        output_dir,
        event_manager,
        global_config,
    ) -> bool:
        """Prepare the environment; this example has nothing to prepare."""
        return True

    def update_environment(
        self,
        execution_environment,
        global_config,
        plugin_manager,
        services_managers,
        test_config,
    ) -> None:
        """Share this plugin's kind: setup_environment calls this method."""
        self.share_data(f"kind_of_{self.env_sub_type}", self.env_type)

    def _do_deploy_services(self) -> None:
        """Deploy the services; this example has none."""

    def teardown_environment(self) -> None:
        """Release what the environment holds."""
        self._do_teardown_environment()

    def _do_teardown_environment(self) -> None:
        """Stop listening: the event manager outlives the environment."""
        self.event_manager.unregister_observer(self.observer)


def demonstrate_plugin_communication() -> Dict[str, Dict[str, Any]]:
    """Let two environments share data, and return what each one holds."""
    event_manager = EventManager.get_instance()
    # An exact copy of an event already sent is dropped. PANTHER forgets the
    # events sent so far when an experiment starts, and so does this demo.
    event_manager.clear_signature_cache()
    network_env, exec_env = (
        CommunicatingEnvironment(
            env_config_to_test=EnvironmentConfig(type=name),
            output_dir="outputs",
            env_type=env_type,
            env_sub_type=name,
            event_manager=event_manager,
        )
        for env_type, name in (
            ("network_environment", "example_network"),
            ("execution_environment", "example_profiler"),
        )
    )

    try:
        # PANTHER's own setup_environment calls update_environment
        for environment in (network_env, exec_env):
            environment.setup_environment(
                services_managers=[],
                test_config=None,
                global_config=None,
                timestamp="example",
                plugin_manager=None,
                execution_environment=[],
            )

        # A test sends this event for each service that it deploys
        event_manager.notify(
            ServiceDeploymentCompletedEvent(
                service_id="test_service",
                service_name="test_service",
                environment="example_network",
                ports=["80:8080", "443:8443"],
            )
        )

        # The execution environment shares what it measured
        measured = {"cpu_usage": 85.3, "memory_usage": 512}
        exec_env.share_data("latest_analysis", measured)
    finally:
        network_env.teardown_environment()
        exec_env.teardown_environment()

    return {
        environment.env_sub_type: environment.shared_data
        for environment in (network_env, exec_env)
    }


if __name__ == "__main__":
    for plugin, shared in demonstrate_plugin_communication().items():
        print(f"{plugin} holds:")
        for key, value in shared.items():
            print(f"  {key}: {value}")
'''

        (integration_dir / "communication_example.py").write_text(communication_example)

        print(f"\n✅ Integration examples created at: {integration_dir}")
        print("\n📖 Review the examples to understand:")
        print("   • Multi-environment coordination")
        print("   • Inter-plugin communication patterns")
        print("   • Event-driven architecture")
        print("   • Data sharing mechanisms")

    def show_examples(self):
        """Show real examples from the codebase."""
        print("\n" + "📚" * 30)
        print("REAL PLUGIN EXAMPLES")
        print("📚" * 30)

        examples = [
            {
                "name": "Docker Compose Network Environment",
                "path": "plugins/environments/network_environment/docker_compose/",
                "description": "Production network environment using Docker Compose",
            },
            {
                "name": "Memcheck Execution Environment",
                "path": "plugins/environments/execution_environment/memcheck/",
                "description": "Memory analysis using Valgrind Memcheck",
            },
            {
                "name": "Shadow Network Simulator",
                "path": "plugins/environments/network_environment/shadow_ns/",
                "description": "Large-scale network simulation environment",
            },
            {
                "name": "QUIC Protocol Plugin",
                "path": "plugins/protocols/client_server/quic/",
                "description": "QUIC protocol implementation and testing",
            },
        ]

        print("\n🔍 Available Real Examples:")
        for i, example in enumerate(examples, 1):
            print(f"\n{i}. **{example['name']}**")
            print(f"   📁 Path: {example['path']}")
            print(f"   📄 Description: {example['description']}")

        print("\n💡 To explore these examples:")
        print("   1. Navigate to the plugin directory")
        print(
            "   2. Read the plugin module's docstring"
            " (plugins keep their docs in code)"
        )
        print("   3. Examine the implementation files")
        print("   4. Study the configuration schemas")
        print("   5. Review the Docker integration")

        # Show the plugin folders that ship, read from the plugin package
        print("\n📂 Plugins that ship with PANTHER (read from panther/plugins):")
        print("   plugins/")
        for line in self.shipped_plugin_tree():
            print(f"   {line}")

    def shipped_plugin_tree(self) -> list[str]:
        """List the plugins that ship with PANTHER as a folder tree.

        The tree is read from ``plugin_creator.CHECKOUT_PLUGIN_ROOT``, the
        ``panther/plugins`` package folder in a checkout and in an installed
        package alike, by the rule plugin discovery applies: under each kind
        folder of ``plugin_creator.PLUGIN_KINDS`` (for an IUT, under each of
        its protocol folders), a plugin is a folder ``<name>`` that holds
        ``<name>.py`` and whose name discovery does not skip. A protocol folder
        of IUTs that holds no plugin is left out, as is a missing kind folder;
        a kind folder that holds no plugin shows ``(no plugin ships yet)``.
        Every plugin type keeps its line, even when its folder is missing.

        Returns:
            list[str]: One line per folder below the ``plugins/`` folder, each
            ending in ``/``, indented two spaces per level: the plugin types,
            their kind folders, an IUT's protocol folders and the plugins. A
            kind folder that holds no plugin is followed by the line
            ``(no plugin ships yet)`` instead.

        Raises:
            OSError: A plugin-type, kind, protocol or plugin folder cannot be
                searched, or a kind or protocol folder cannot be listed, for
                example for lack of permission.
        """
        root = plugin_creator.CHECKOUT_PLUGIN_ROOT
        lines = []
        for plugin_type in sorted(plugin_creator.PLUGIN_KINDS):
            lines.append(f"  {plugin_type}s/")
            for kind in plugin_creator.PLUGIN_KINDS[plugin_type]:
                kind_folder = plugin_creator.KIND_FOLDERS.get(kind, kind)
                kind_dir = root / f"{plugin_type}s" / kind_folder
                if not kind_dir.is_dir():
                    continue
                lines.append(f"    {kind_folder}/")
                if kind == "iut":
                    kind_lines = [
                        line
                        for protocol_dir in self._unskipped_folders(kind_dir)
                        for line in self._plugin_lines(protocol_dir, "      ")
                    ]
                else:
                    kind_lines = [
                        f"      {plugin_dir.name}/"
                        for plugin_dir in self._plugin_folders(kind_dir)
                    ]
                lines.extend(kind_lines or ["      (no plugin ships yet)"])
        return lines

    @classmethod
    def _plugin_lines(cls, protocol_dir: Path, indent: str) -> list[str]:
        """List an IUT protocol folder and its plugins, or nothing.

        Args:
            protocol_dir: A protocol folder under ``services/iut``.
            indent: The protocol folder's indentation.

        Returns:
            list[str]: The protocol folder's line, then a line for each of its
            plugins, two spaces deeper; empty when it holds no plugin.
        """
        plugins = cls._plugin_folders(protocol_dir)
        if not plugins:
            return []
        return [f"{indent}{protocol_dir.name}/"] + [
            f"{indent}  {plugin_dir.name}/" for plugin_dir in plugins
        ]

    @classmethod
    def _plugin_folders(cls, folder: Path) -> list[Path]:
        """List the plugin folders in a folder that plugin discovery scans.

        Args:
            folder: A kind folder, or an IUT's protocol folder.

        Returns:
            list[Path]: Each child folder ``<name>`` that holds ``<name>.py``
            and whose name discovery does not skip, sorted by name.
        """
        return [
            child
            for child in cls._unskipped_folders(folder)
            if (child / f"{child.name}.py").is_file()
        ]

    @staticmethod
    def _unskipped_folders(folder: Path) -> list[Path]:
        """List the child folders of a folder that plugin discovery does not skip.

        Args:
            folder: The folder to list.

        Returns:
            list[Path]: The child folders, sorted by name.
        """
        return sorted(
            (
                child
                for child in folder.iterdir()
                if child.is_dir() and not is_skipped_plugin_folder(child.name)
            ),
            key=lambda child: child.name,
        )

    def get_input(self, prompt: str, default: str, help_text: str = "") -> str:
        """Get user input with default value and help."""
        if help_text:
            print(f"\n💭 {help_text}")

        response = input(f"{prompt} [{default}]: ").strip()
        return response if response else default

    def show_next_steps(self, plugin_dir: Path):
        """Show next steps after plugin generation.

        The documentation steps name ``README.md`` and the configuration
        options it documents only when the plugin's folder holds a README:
        ``--create`` writes none.

        Args:
            plugin_dir: The plugin's folder.
        """
        print("\n📋 Next Steps:")
        quoted_dir = shlex.quote(str(plugin_dir))
        print("1. **Review Generated Files**:")
        print(f"   cd {quoted_dir}")
        print("   ls -la")

        print("\n2. **Customize Implementation**:")
        print("   • Edit the main plugin file")

        print("\n3. **Test the Plugin**:")
        print(f"   panther plugins validate {quoted_dir}")

        print("\n4. **Integration Testing**:")
        print("   • Create a test experiment configuration")
        print("   • Run with PANTHER framework")
        print("   • Verify functionality")

        print("\n5. **Documentation**:")
        has_readme = (plugin_dir / "README.md").is_file()
        if has_readme:
            print("   • Review and update README.md")
        print("   • Add usage examples")
        if has_readme:
            print("   • Document configuration options")

    def create_new_plugin(
        self, plugin_name: str, kind: str = "network_environment"
    ) -> bool:
        """Create a new environment plugin with the specified name.

        Args:
            plugin_name: The name of the plugin to create
            kind: network_environment or execution_environment

        Returns:
            bool: True if the plugin was created, False otherwise.
        """
        print(f"Creating new environment plugin: {plugin_name}")

        if not plugin_creator.create_plugin(
            "environment", plugin_name, kind=kind, output_dir=self.output_dir
        ):
            return False

        self.show_next_steps(
            plugin_creator.get_plugin_destination(
                "environment", plugin_name, kind=kind, output_dir=self.output_dir
            )
        )
        return True


if __name__ == "__main__":
    # Set up argument parsing
    parser = argparse.ArgumentParser(description="PANTHER Environment Plugin Tutorial")
    parser.add_argument(
        "--create",
        metavar="NAME",
        help="Create a new environment plugin with the specified name",
    )
    parser.add_argument(
        "--kind",
        choices=plugin_creator.PLUGIN_KINDS["environment"],
        default="network_environment",
        help="With --create: the environment kind (default: network_environment)",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Folder that receives the files (default: PANTHER's plugin folder)",
    )
    args = parser.parse_args()

    tutorial = EnvironmentPluginTutorial(output_dir=args.output_dir)
    sys.exit(tutorial.run(args))
