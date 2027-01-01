#!/usr/bin/env python3
"""Interactive Protocol Plugin Tutorial for PANTHER.

This tutorial guides you through creating protocol plugins for PANTHER,
covering protocol specification, test case generation, and validation rules.

Status: Under active development. Currently provides an overview and
references to existing protocol plugin examples.
"""

import argparse
import sys
from pathlib import Path

from panther.plugins.core.plugin_discovery import is_skipped_plugin_folder
from panther.tools.plugins import plugin_creator


class ProtocolPluginTutorial:
    """Interactive tutorial for creating PANTHER protocol plugins."""

    def __init__(self, output_dir: str | Path | None = None):
        """Initialize ProtocolPluginTutorial.

        Args:
            output_dir: The folder asked for the tutorial's files. The tutorial
                writes none, so it only says that the folder stays unused.
        """
        self.output_dir = output_dir
        self.tutorial_dir = Path(__file__).parent
        self.plugins_dir = plugin_creator.CHECKOUT_PLUGIN_ROOT

    def run(self):
        """Run the protocol plugin tutorial."""
        self.display_header()
        if self.output_dir:
            print()
            print("This tutorial writes no file, so it leaves this folder unused:")
            print(f"  {self.output_dir}")
        self.display_overview()
        self.display_existing_examples()
        self.display_next_steps()
        return 0

    def display_header(self):
        """Display tutorial header."""
        print("=" * 70)
        print("  PANTHER Protocol Plugin Development Tutorial")
        print("=" * 70)

    def display_overview(self):
        """Display protocol plugin overview."""
        print()
        print("Protocol plugins define how PANTHER understands and tests")
        print("network protocols. They provide:")
        print()
        print("  - Protocol specification and version definitions")
        print("  - Test case generation rules")
        print("  - Validation and coverage analysis")
        print("  - Optionally, a configuration schema for the protocol's parameters")
        print()
        print("Note: This tutorial is under active development.")
        print("      The interactive walkthrough will be added in a future release.")

    def display_existing_examples(self):
        """List the protocol plugins under ``plugins_dir`` and their files.

        A protocol plugin is a folder ``<name>`` that holds ``<name>.py`` and
        whose name plugin discovery does not skip, so a placeholder folder
        without that file is left out.
        """
        print()
        print("-" * 50)
        print("  Existing Protocol Plugins (for reference)")
        print("-" * 50)
        print()

        protocols_dir = self.plugins_dir / "protocols"
        if protocols_dir.exists():
            found = False
            for kind in plugin_creator.PLUGIN_KINDS["protocol"]:
                kind_dir = protocols_dir / kind
                if not kind_dir.is_dir():
                    continue
                for item in sorted(kind_dir.iterdir()):
                    if (
                        item.is_dir()
                        and not is_skipped_plugin_folder(item.name)
                        and (item / f"{item.name}.py").is_file()
                    ):
                        print(f"  - {kind}/{item.name}/")
                        found = True
            if not found:
                print("  (no protocol plugins found in the plugins directory)")
        else:
            print("  Protocols directory: panther/plugins/protocols/")
            print("  (directory not found - check your installation)")

        print()
        print("  To examine a protocol plugin's structure:")
        print("    ls panther/plugins/protocols/<kind>/<protocol_name>/")
        print()
        print("  Key files in each protocol plugin:")
        print("    - <name>.py    : The protocol's class and its registration")
        print("    - __init__.py  : The plugin's package")

    def display_next_steps(self):
        """Display next steps for the user."""
        print()
        print("-" * 50)
        print("  Next Steps")
        print("-" * 50)
        print()
        print("  1. Browse existing protocol plugins for reference")
        print("  2. Read the plugin development guide:")
        print("     panther/plugins/__init__.py  (module docstring)")
        print("  3. Try creating a service plugin first (more mature tutorial):")
        print("     panther tutorial run service")
        print("  4. Check back for updates to this tutorial")
        print()
        print("=" * 70)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="PANTHER Protocol Plugin Tutorial")
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Accepted as by the other tutorials; this one writes no file",
    )
    args = parser.parse_args()

    tutorial = ProtocolPluginTutorial(output_dir=args.output_dir)
    sys.exit(tutorial.run())
