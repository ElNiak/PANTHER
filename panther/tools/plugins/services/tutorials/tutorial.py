#!/usr/bin/env python3
"""Interactive service plugin tutorial for creating PANTHER service plugins.

The tutorial writes the plugin that ``panther create plugin service`` writes:
``plugin_creator.create_plugin`` renders its importable, registered base file
into the folder plugin discovery scans, and the tutorial adds a Dockerfile, a
README and an example test configuration beside it.
"""
import argparse
import shlex
import sys
from pathlib import Path

import yaml

from panther.plugins.core.plugin_discovery import is_skipped_plugin_folder
from panther.tools.plugins import plugin_creator

#: For a protocol, the shipped implementation that is the client of a new
#: server in the sample test, the protocol version both name, and what the
#: sample says of the client. An implementation counts when its version config
#: has a client block; of several, the one whose config class states the
#: shortest build time is taken.
SHIPPED_CLIENTS = {
    "quic": (
        "aioquic",
        "rfc9000",
        """      # The client connects to port 4443 and offers the ALPN hq-interop;
      # client_legacy_http: false in this service makes it offer h3 instead.
""",
    ),
    "minip": ("ping_pong", "functional", ""),
}

#: For a protocol that no shipped implementation has client settings for, the
#: shipped tester that is a client: its name, its test and other settings, the
#: protocol version, and the shipped experiment that has them, with the wait, in
#: seconds, that it gives that test. The key is the protocol's name to the
#: tester, whose folders have it.
SHIPPED_TESTERS = {
    "bgp": (
        "panther_ivy",
        "test: bgp_speaker_test_update, z3_source: pip",
        "rfc4271",
        "experiment-config/protocols/bgp/experiment_config_bgp.yaml",
        480,
    ),
}


def _quoted(text):
    """Return the text in quotes, on one line, so that YAML reads it as typed.

    YAML would read a bare on, true or null as no text. In quotes it needs an
    escape for a quote, a backslash and its own line ends, such as U+2028.
    """
    quoted = yaml.safe_dump(
        text, default_style='"', allow_unicode=True, width=float("inf")
    )
    return quoted.rstrip("\n")


class ServicePluginTutorial:
    """Interactive tutorial for creating PANTHER service plugins."""

    def __init__(self, output_dir: str | Path | None = None):
        """Initialize ServicePluginTutorial.

        Args:
            output_dir: The folder that receives the plugin's folder; when
                None, the plugin is written where ``panther create plugin``
                writes it.
        """
        self.tutorial_dir = Path(__file__).parent
        # Absolute: the README names its folder, and is read from any other one
        self.output_dir = Path(output_dir).absolute() if output_dir else None
        self.plugin_name = None
        self.plugin_type = None
        self.protocol = None
        self.plugin_dir = None

    def welcome(self):
        """Display the tutorial welcome message."""
        print("=" * 60)
        print("🚀 PANTHER Service Plugin Development Tutorial")
        print("=" * 60)
        print("\nThis interactive tutorial will guide you through:")
        print("• Understanding service plugin architecture")
        print("• Creating plugin structure and configuration")
        print("• Implementing core plugin functionality")
        print("• Adding testing and documentation")
        print("• Integration with PANTHER framework")
        print("\nLet's get started!\n")

    def create_new_plugin(
        self, plugin_name: str, kind: str = "iut", protocol: str | None = None
    ) -> bool:
        """Create a new service plugin with the specified name.

        Args:
            plugin_name: The name of the plugin to create
            kind: The service kind, iut or tester
            protocol: The protocol an IUT implements

        Returns:
            bool: True if the plugin was created, False otherwise.
        """
        print(f"Creating new service plugin: {plugin_name}")

        self.plugin_name = plugin_name
        self.plugin_type = kind
        self.protocol = protocol
        return self.create_plugin_structure()

    def choose_plugin_type(self):
        """Prompt the user to select a plugin type.

        The protocol an earlier IUT run chose is cleared: only an IUT takes
        one, and ``get_plugin_details`` asks it again for an IUT.
        """
        self.protocol = None
        print("📋 Step 1: Choose Your Plugin Type")
        print("-" * 40)
        print("Service plugins can be:")
        print("1. IUT (Implementation Under Test)")
        print("2. Tester (Testing/Validation Tool)")

        while True:
            choice = input("\nSelect plugin type (1 or 2): ").strip()
            if choice == "1":
                self.plugin_type = "iut"
                print("✅ You selected: IUT Plugin")
                break
            elif choice == "2":
                self.plugin_type = "tester"
                print("✅ You selected: Tester Plugin")
                break
            else:
                print("❌ Invalid choice. Please enter 1 or 2.")

    def get_plugin_details(self):
        """Prompt the user to enter plugin configuration details."""
        print("\n📝 Step 2: Plugin Configuration")
        print("-" * 40)

        while True:
            name = input("Enter plugin name (lowercase, no spaces): ").strip()
            # The plugin creator refuses a name that is not a Python identifier,
            # one that plugin discovery skips as a folder name, and one whose
            # class Python stores under another name.
            renamed = plugin_creator.renamed_class_message(name, self.plugin_type)
            if not (name.isidentifier() and name.islower()):
                print(
                    "❌ Plugin name must be a lowercase Python identifier: "
                    "letters, digits and underscores, not starting with a digit"
                )
            elif is_skipped_plugin_folder(name):
                print(f"❌ {plugin_creator.skipped_folder_message(name)}")
            elif renamed:
                print(f"❌ {renamed}")
            else:
                self.plugin_name = name
                break

        print(f"✅ Plugin name: {self.plugin_name}")

        if self.plugin_type == "iut":
            while True:
                protocol = input("Enter the protocol the IUT implements: ").strip()
                # The protocol names the folder that holds the IUT's folder.
                if not (protocol.isidentifier() and protocol.islower()):
                    print("❌ Protocol name must be a lowercase folder name, e.g. quic")
                elif is_skipped_plugin_folder(protocol):
                    print(f"❌ {plugin_creator.skipped_folder_message(protocol)}")
                else:
                    self.protocol = protocol
                    break
            print(f"✅ Protocol: {self.protocol}")

    def create_plugin_structure(self) -> bool:
        """Create the plugin with the plugin creator, then add its extras.

        Returns:
            bool: True if the plugin and its extras were written, False if
            the plugin creator refused or failed.
        """
        print("\n🏗️  Step 3: Creating Plugin Structure")
        print("-" * 40)

        if not plugin_creator.create_plugin(
            "service",
            self.plugin_name,
            kind=self.plugin_type,
            protocol=self.protocol,
            output_dir=self.output_dir,
        ):
            return False

        self.plugin_dir = plugin_creator.get_plugin_destination(
            "service",
            self.plugin_name,
            kind=self.plugin_type,
            protocol=self.protocol,
            output_dir=self.output_dir,
        )
        for file_name, content in (
            ("Dockerfile", self.generate_dockerfile()),
            ("README.md", self.generate_readme()),
        ):
            file_path = self.plugin_dir / file_name
            file_path.write_text(content)
            print(f"✅ Created: {file_path}")
        return True

    def generate_dockerfile(self):
        """Generate a Dockerfile for the plugin."""
        return f"""# Dockerfile for {self.plugin_name} {self.plugin_type} plugin

FROM --platform=linux/amd64 panther_base_service:latest

ENV DEBIAN_FRONTEND=noninteractive

# Define build arguments for version-specific configurations
ARG VERSION=main
ARG DEPENDENCIES="[]"
# Define USER_N with default value
ARG USER_N=root
ENV VERSION=${{VERSION}}
ENV DEPENDENCIES=${{DEPENDENCIES}}

# Install plugin-specific dependencies
RUN apt-get update && apt-get install -y \\
    # Add your dependencies here
    # build-essential \\
    # git \\
    # cmake \\
    && rm -rf /var/lib/apt/lists/*

USER ${{USER_N}}

# Set working directory
WORKDIR /opt/{self.plugin_name}

# Copy plugin files
COPY . .

# Build the plugin
RUN echo "Building {self.plugin_name}..." && \\
    # Add your build commands here
    echo "Build completed"

# Set the entrypoint: a login shell that runs the command it is given
ENTRYPOINT [ "/bin/bash", "-l", "-c" ]
"""

    def generate_test_config(self) -> str:
        """Generate an experiment config with one test that names the plugin.

        An IUT is the test's server, and the protocol's implementation in
        ``SHIPPED_CLIENTS`` is its client. For another protocol the config
        holds the server alone, which ``panther config validate`` refuses, and
        a comment that says so and shows the client to add: the tester in
        ``SHIPPED_TESTERS``, which may not be installed, or a plugin to write.
        Without a protocol its name is ``my_protocol``. A tester is a client of
        a picoquic QUIC server, its target.

        Returns:
            str: The config, with its services keyed by name.
        """
        name = self.plugin_name
        if self.plugin_type == "iut":
            protocol = f"name: {_quoted(self.protocol or 'my_protocol')}"
            to_complete = """\
      # To complete: panther config validate refuses a test with one service, and no
      # implementation (type iut) that PANTHER ships has settings for a client of
      # this protocol.
"""
            # The protocol given with --create may be in capitals, as in QUIC
            known = (self.protocol or "").lower()
            if known in SHIPPED_CLIENTS:
                client, version, note = SHIPPED_CLIENTS[known]
                protocol += f", version: {version}"
                partner = f"""{note}      {client}_client:
        implementation: {{ name: {client}, type: iut }}
        protocol: {{ {protocol}, role: client, target: {name}_server }}
"""
            elif known in SHIPPED_TESTERS:
                tester, settings, version, shipped, wait = SHIPPED_TESTERS[known]
                protocol += f", version: {version}"
                spoken = f"name: {known}, version: {version}"
                partner = f"""{to_complete}\
      # The tester {tester} can be that client. It is an optional part of
      # PANTHER and may not be installed. More of its settings, and the time that
      # it needs, steps: {{ wait: {wait} }} beside services, are in PANTHER's
      # {shipped}
      # To add the tester, take these lines out of the comment:
      # {tester}_tester:
      #   implementation: {{ name: {tester}, type: testers, {settings} }}
      #   protocol: {{ {spoken}, role: client, target: {name}_server }}
"""
            else:
                partner = f"""{to_complete}\
      # Add a client of this server, for example:
      # my_client:
      #   implementation: {{ name: my_client_plugin, type: iut }}
      #   protocol: {{ {protocol}, role: client, target: {name}_server }}
"""
            services = f"""      {name}_server:
        implementation: {{ name: {_quoted(name)}, type: iut }}
        protocol: {{ {protocol}, role: server }}
{partner}"""
        else:
            services = f"""      quic_server:
        implementation: {{ name: picoquic, type: iut }}
        protocol: {{ name: quic, version: rfc9000, role: server }}
      {name}_tester:
        implementation: {{ name: {name}, type: testers }}
        protocol: {{ name: quic, version: rfc9000, role: client, target: quic_server }}
"""
        return f"""# Test configuration for {name}
tests:
  - name: "{name}_test"
    network_environment:
      type: docker_compose
    services:
{services}"""

    def _where_discovery_looks(self):
        """Say whether plugin discovery scans the folder that holds the plugin.

        Returns:
            str: The README's sentence, or, for a folder that discovery does
            not scan, ``plugin_creator.unscanned_folder_message``.
        """
        holder = self.plugin_dir.parent
        if plugin_creator.is_scanned_folder(holder):
            return (
                f"Plugin discovery scans `{holder}`, which holds the plugin's folder."
            )
        return plugin_creator.unscanned_folder_message(
            self.plugin_dir, "service", self.plugin_type, self.protocol
        )

    def generate_readme(self) -> str:
        """Generate a README for the plugin.

        Its file table names ``test_config.yaml`` when the plugin's folder
        holds one, and says that ``<name>.py`` is to be written when it does
        not: without Jinja2 the creator writes none.

        Returns:
            str: The README's text.
        """
        base_file = f"{self.plugin_name}.py"
        registered = f"registered as `{self.plugin_type}:{self.plugin_name}`"
        plugin_row = (
            f"| `{base_file}` | The plugin class, {registered}; each method you "
            "have to write raises an error that names it |"
            if (self.plugin_dir / base_file).is_file()
            else f"| `{base_file}` | To be written: the plugin class, {registered} |"
        )
        test_config_row = (
            "| `test_config.yaml` | An experiment config with one test that "
            "names the plugin |\n"
            if (self.plugin_dir / "test_config.yaml").is_file()
            else ""
        )
        return f"""# {self.plugin_name.title()} Plugin

> **Plugin Type**: Service ({self.plugin_type.upper()})
> **Verified Source Location**: `{self.plugin_dir}`

## Purpose and Overview

The {self.plugin_name.title()} plugin provides [describe the plugin's purpose and functionality].

This {self.plugin_type} plugin is valuable for:
- **Feature 1**: Description of first key feature
- **Feature 2**: Description of second key feature
- **Feature 3**: Description of third key feature

## Requirements and Dependencies

### System Requirements
- **Operating System**: Linux (Ubuntu 20.04+ recommended)
- **Runtime**: Python 3.10+
- **Memory**: 512MB minimum

### Python Dependencies
```bash
# Core dependencies
omegaconf>=2.3.0,<3.0
dataclasses-json
```

## Plugin Files

| File | Description |
|------|-------------|
| `__init__.py` | The plugin's package |
{plugin_row}
| `Dockerfile` | The image the service runs in |
| `README.md` | This file |
{test_config_row}
## Usage Examples

```yaml
{self.generate_test_config()}```

## Integration with Testing Framework

This plugin integrates with PANTHER's testing infrastructure through:
- **Service Management**: Automatic lifecycle management
- **Configuration Validation**: Schema-based configuration validation
- **Logging Integration**: Structured logging with PANTHER framework
- **Resource Management**: Automatic resource cleanup

## Development

### Building from Source

```bash
# Build the plugin's image
cd {shlex.quote(str(self.plugin_dir))}
docker build -t panther_{self.plugin_name} .
```

### Testing

```bash
# Check the plugin's structure
panther plugins validate {shlex.quote(str(self.plugin_dir))}
```

{self._where_discovery_looks()}

```bash
# Check that PANTHER finds the plugin
panther plugins list --type {self.plugin_type}
```

To test it in an experiment, save the example under Usage Examples as a file and
give that file to `panther run --config`.

## Related Documentation

- Plugin Development Guide: `python -m pydoc panther.plugins`
- Configuration Schema Documentation:
  `python -m pydoc panther.config.core.models.service`
- [PANTHER Documentation](https://elniak.github.io/PANTHER/)

---

*This plugin was generated using the PANTHER Plugin Development Tutorial.*
"""

    def demonstrate_integration(self):
        """Demonstrate plugin integration with a test configuration."""
        print("\n🔗 Step 4: Testing Plugin Integration")
        print("-" * 40)

        config_file = self.plugin_dir / "test_config.yaml"
        config_file.write_text(self.generate_test_config())
        print(f"✅ Created test configuration: {config_file}")
        # The README is written again, so that its file table names the config.
        (self.plugin_dir / "README.md").write_text(self.generate_readme())

        # Show how to validate the plugin
        print("\n📋 Plugin Validation Steps:")
        print("1. Validate configuration schema")
        print("2. Test plugin loading")
        print("3. Verify service lifecycle")
        print("4. Run integration tests")

    def show_next_steps(self):
        """Display next steps and additional resources."""
        print("\n🎉 Tutorial Complete!")
        print("=" * 60)
        print(f"Your {self.plugin_name} plugin has been created at:")
        print(f"📁 {self.plugin_dir}")
        print("\n📚 Next Steps:")
        print("1. Customize the plugin implementation")
        print("2. Add your specific business logic")
        print("3. Update configuration parameters")
        print("4. Add comprehensive tests")
        print("5. Document any special requirements")
        print("6. Integrate with your protocol")

        print("\n🔧 Development Commands:")
        print(f"cd {shlex.quote(str(self.plugin_dir))}")
        print(f"# Edit {self.plugin_name}.py to add your implementation")
        print("# Modify Dockerfile for your build requirements")

        print("\n📖 Additional Resources:")
        print("• PANTHER Plugin Development Guide")
        print("• Service Plugin Examples")
        print("• Configuration Schema Documentation")
        print("• Testing Framework Integration")

    def run(self, args: argparse.Namespace | None = None) -> int:
        """Run the interactive tutorial, or create a plugin directly.

        Args:
            args: Parsed arguments; ``create`` names a plugin to create
                directly, as the ``kind`` (default iut) with ``protocol``.

        Returns:
            int: 0 when the tutorial ends or the plugin is created, 1 when
            the plugin is not created or the tutorial fails.
        """
        try:
            # Check if we're creating a new plugin directly
            if args and args.create:
                created = self.create_new_plugin(
                    args.create,
                    kind=getattr(args, "kind", None) or "iut",
                    protocol=getattr(args, "protocol", None),
                )
                return 0 if created else 1

            # Otherwise, run the interactive tutorial
            self.welcome()
            self.choose_plugin_type()
            self.get_plugin_details()
            if not self.create_plugin_structure():
                return 1
            self.demonstrate_integration()
            self.show_next_steps()

        except KeyboardInterrupt:
            print("\n\n👋 Tutorial cancelled by user.")
        except Exception as e:
            print(f"\n❌ Tutorial error: {e}")
            return 1

        return 0


if __name__ == "__main__":
    # Set up argument parsing
    parser = argparse.ArgumentParser(description="PANTHER Service Plugin Tutorial")
    parser.add_argument(
        "--create",
        metavar="NAME",
        help="Create a new service plugin with the specified name",
    )
    parser.add_argument(
        "--kind",
        choices=plugin_creator.PLUGIN_KINDS["service"],
        default="iut",
        help="With --create: the service kind (default: iut)",
    )
    parser.add_argument(
        "--protocol",
        default=None,
        help="With --create and an iut: the protocol the iut implements",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Folder that receives the files (default: PANTHER's plugin folder)",
    )
    args = parser.parse_args()

    tutorial = ServicePluginTutorial(output_dir=args.output_dir)
    sys.exit(tutorial.run(args))
