"""Generate Config Schema reference page from Pydantic models.

Lists the models of the general sections, which every configuration uses, then
discovers all config_schema.py files under panther/plugins/, and generates
mkdocstrings directives for each. griffe-pydantic renders Field descriptions
as schema tables automatically.

Every model on this page also has its page in the Code Reference
(gen_ref_pages.py), and a name can have one address only. The directives
therefore set ``skip_local_inventory``: cross-references and the inventory
other sites read lead to the Code Reference page. They set no ``members``
either: ``members: true`` also renders every model that a plugin only imports,
such as ``ServiceConfig``, in full and once for each plugin. The fields that a
plugin's model inherits are left out for the same reason: the general sections
have them.
"""

from pathlib import Path

import mkdocs_gen_files

root = Path.cwd()
plugins_dir = root / "panther" / "plugins"
config_files = sorted(plugins_dir.rglob("config_schema.py"))

# The module of each general section, in the order of a configuration file
GENERAL_SECTIONS = {
    "Global Settings: logging, paths, docker, metrics": "global_config",
    "Observers": "observer",
    "Tests and Steps": "experiment",
    "Services": "service",
    "Environments": "environment",
}


def directive(module: str) -> list[str]:
    """Write the directive that renders the models of a module.

    Args:
        module: The module's dotted name.

    Returns:
        The directive's lines.
    """
    return [
        f"::: {module}\n",
        "    options:\n",
        "      show_source: false\n",
        "      skip_local_inventory: true\n",
        "      inherited_members: false\n",
        "      show_root_heading: false\n\n",
    ]


lines = [
    "# Configuration Schema Reference\n\n",
    (
        "This page is auto-generated from PANTHER's Pydantic models. First come the "
        "general sections of a configuration file, then the options of each plugin, "
        "from its `config_schema.py`. A plugin's model also takes the fields of the "
        "general model it is based on: those of `ServiceConfig` for a service, and "
        "of `NetworkEnvironmentConfig` or `ExecutionEnvironmentConfig` for an "
        "environment. The options of the Ivy tester are on "
        "[its own page](../panther/plugins/services/testers/panther_ivy/README.md)."
        "\n\n"
    ),
]

for section, module in GENERAL_SECTIONS.items():
    lines.append(f"## {section}\n\n")
    lines += directive(f"panther.config.core.models.{module}")

for config_file in config_files:
    # Skip __pycache__, panther_ivy submodule, venvs, build dirs
    if "__pycache__" in config_file.parts:
        continue
    if ".venv" in config_file.parts or "build" in config_file.parts:
        continue
    if "panther_ivy" in config_file.parts:
        continue

    # Convert file path to module path
    rel = config_file.relative_to(root)
    module = rel.with_suffix("").as_posix().replace("/", ".")

    # Derive a readable section title from the path
    parts = list(rel.parts)
    # e.g. panther/plugins/environments/network_environment/docker_compose/config_schema.py
    # -> "Docker Compose (Network Environment)"
    if len(parts) >= 4:
        plugin_name = parts[-2].replace("_", " ").title()
        category = parts[-3].replace("_", " ").title() if len(parts) >= 5 else ""
        title = f"{plugin_name}" + (f" ({category})" if category else "")
    else:
        title = module

    lines.append(f"## {title}\n\n")
    lines += directive(module)

with mkdocs_gen_files.open("reference/config_schema.md", "w") as f:
    f.writelines(lines)
