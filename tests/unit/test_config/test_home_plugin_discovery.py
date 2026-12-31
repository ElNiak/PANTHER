"""An installed PANTHER discovers the plugins created under ``~/.panther/plugins``.

Run from an installed package, ``panther create plugin`` writes the new plugin
under ``~/.panther/plugins/<type>s/``; a checkout writes it into its source tree.
Discovery follows the same rule, so it scans the home folders only when
installed.

Each case runs discovery in a child Python with a temporary ``HOME``, so the
plugin it registers, the plugin manager singleton and the imported module all
stay in that child.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import panther

PLUGIN_NAME = "home_demo_iut"

PLUGIN_SOURCE = f'''
from panther.plugins.core.plugin_decorators import register_plugin
from panther.plugins.core.structures.plugin_type import PluginType


@register_plugin(PluginType.IUT, name="{PLUGIN_NAME}", supported_protocols=["quic"])
class HomeDemoIUT:
    """An IUT written under the user's home folder."""
'''

# argv[1] is "installed" or "checkout": the mode is_development_mode reports.
CHILD = """
import importlib
import json
import sys
from unittest import mock

import panther

plugin_creator = importlib.import_module("panther.tools.plugins.plugin_creator")
manager_module = importlib.import_module("panther.config.core.manager")

checkout = sys.argv[1] == "checkout"
with mock.patch.object(plugin_creator, "is_development_mode", return_value=checkout):
    manager = manager_module.ConfigurationManager()
plugins = manager.plugin_discovery.discover_plugins(force_refresh=True)
print("RESULT " + json.dumps({"panther": panther.__file__, "plugins": sorted(plugins)}))
"""


@pytest.fixture
def home_with_plugin(tmp_path):
    """Return a HOME whose ``~/.panther/plugins`` holds one IUT for QUIC.

    The layout is the one ``panther create plugin`` writes:
    ``services/iut/<protocol>/<name>/<name>.py``.
    """
    plugin_dir = (
        tmp_path / ".panther" / "plugins" / "services" / "iut" / "quic" / PLUGIN_NAME
    )
    plugin_dir.mkdir(parents=True)
    (plugin_dir / f"{PLUGIN_NAME}.py").write_text(PLUGIN_SOURCE)
    return tmp_path


def discover_in_child(home: Path, mode: str) -> dict:
    """Run discovery in a child Python whose HOME is ``home``.

    Args:
        home: The child's home folder.
        mode: ``"installed"`` or ``"checkout"``.

    Returns:
        The child's ``panther.__file__`` and the names of the plugins it found.
    """
    env = dict(os.environ)
    env["HOME"] = str(home)
    # The child must import this same PANTHER tree, not an editable install.
    env["PYTHONPATH"] = str(Path(panther.__file__).resolve().parents[1])
    completed = subprocess.run(
        [sys.executable, "-c", CHILD, mode],
        capture_output=True,
        text=True,
        env=env,
        cwd=home,
        timeout=180,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    (line,) = [
        out for out in completed.stdout.splitlines() if out.startswith("RESULT ")
    ]
    return json.loads(line[len("RESULT ") :])


def test_installed_panther_discovers_a_home_plugin(home_with_plugin):
    """Installed, discovery finds the plugin under ``~/.panther/plugins``."""
    found = discover_in_child(home_with_plugin, "installed")

    assert Path(found["panther"]).resolve() == Path(panther.__file__).resolve()
    assert PLUGIN_NAME in found["plugins"]
    assert "picoquic" in found["plugins"]


def test_a_checkout_ignores_the_home_plugin_folder(home_with_plugin):
    """In a checkout, discovery reads only the source tree."""
    found = discover_in_child(home_with_plugin, "checkout")

    assert PLUGIN_NAME not in found["plugins"]
    assert "picoquic" in found["plugins"]
