#!/usr/bin/env python3
"""Plugin creation tools: scaffold new PANTHER plugins and run the plugin tutorials."""

import ast
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from panther.plugins.core.plugin_discovery import (
    SKIPPED_PLUGIN_FOLDERS,
    is_skipped_plugin_folder,
)

"""
PANTHER Plugin Creation Utilities

This module provides functionality to create new plugins in both development
and production environments. It supports both top-level plugins and subplugins
using Jinja2 templates for dynamic code generation.
"""

import shutil
import site
import subprocess
import sys
import unicodedata
from pathlib import Path

# Try to import Jinja2 for template rendering
try:
    import jinja2

    JINJA_AVAILABLE = True
except ImportError:
    JINJA_AVAILABLE = False

# Plugin hierarchy definition
PLUGIN_HIERARCHY = {
    "services": ["iut", "tester"],
    "environments": ["network_environment", "execution_environment"],
    "protocols": ["client", "server", "peer_to_peer"],
}

#: The kinds of plugin of each plugin type. A new plugin of a kind is written
#: into the folder that plugin discovery scans for that kind.
PLUGIN_KINDS = {
    "service": ["iut", "tester"],
    "environment": ["network_environment", "execution_environment"],
    "protocol": ["client_server", "peer_to_peer"],
}

#: A kind whose folder under ``<type>s/`` is not named after it.
KIND_FOLDERS = {"tester": "testers"}

#: The ``PluginType`` member a new plugin of each kind registers as.
KIND_REGISTRY_TYPES = {
    "iut": "IUT",
    "tester": "TESTER",
    "network_environment": "NETWORK_ENVIRONMENT",
    "execution_environment": "EXECUTION_ENVIRONMENT",
    "client_server": "PROTOCOL",
    "peer_to_peer": "PROTOCOL",
}

#: The folder that holds a checkout's plugins: the ``panther/plugins`` package.
CHECKOUT_PLUGIN_ROOT = Path(__file__).resolve().parents[2] / "plugins"


def skipped_folder_message(name: str) -> str:
    """Say that a plugin in a folder of this name would never be registered.

    Args:
        name: A plugin name, or an IUT's protocol, that plugin discovery skips
            as a folder name (``is_skipped_plugin_folder``).

    Returns:
        str: The reason, naming the patterns discovery skips.
    """
    return (
        f"plugin discovery skips a folder named {name!r} (it skips "
        f"{', '.join(SKIPPED_PLUGIN_FOLDERS)}), so a plugin there would never "
        "be registered"
    )


def get_plugin_class_name(plugin_name: str, kind: str) -> str:
    """Return the name of the class in a new plugin's base file.

    For a service and an environment it is the name ``PluginFactory`` looks
    for. The two rules differ for a digit inside a word: ``h3x`` gives
    ``H3XServiceManager`` and ``H3xEnvironment``.

    Args:
        plugin_name: The plugin's name.
        kind: One of the kinds in ``PLUGIN_KINDS``.

    Returns:
        str: The class name.
    """
    words = plugin_name.split("_")
    if kind in PLUGIN_KINDS["service"]:
        return "".join(word.title() for word in words) + "ServiceManager"
    if kind in PLUGIN_KINDS["environment"]:
        return "".join(word.capitalize() for word in words) + "Environment"
    return f"{plugin_name.title()}Protocol"


def renamed_class_message(plugin_name: str, kind: str) -> Optional[str]:
    """Say that PANTHER would not find the class of a plugin of this name.

    Python normalizes the identifiers it reads, so it stores some class names
    in another form than the one ``PluginFactory`` looks for.

    Args:
        plugin_name: The plugin's name.
        kind: One of the kinds in ``PLUGIN_KINDS``.

    Returns:
        Optional[str]: The reason, with both forms and what to type instead;
        None when Python keeps the class name, and for a protocol, whose class
        is not looked up by name.
    """
    class_name = get_plugin_class_name(plugin_name, kind)
    stored_name = unicodedata.normalize("NFKC", class_name)
    if kind in PLUGIN_KINDS["protocol"] or stored_name == class_name:
        return None
    return (
        f"The name {plugin_name!r} gives the class {class_name}, which Python "
        f"stores as {stored_name}, so PANTHER would not find it: use plain "
        "letters, digits and _, for example my_plugin"
    )


def missing_dockerfile_message(plugin_type: str, plugin_dir: Path) -> Optional[str]:
    """Say that a created service plugin still needs a Dockerfile.

    Args:
        plugin_type: The type of plugin (service, environment, protocol).
        plugin_dir: The plugin's folder.

    Returns:
        Optional[str]: The message, or None for a plugin that needs none or
        whose folder has one.
    """
    dockerfile = plugin_dir / "Dockerfile"
    if plugin_type != "service" or dockerfile.is_file():
        return None
    return (
        "A service plugin needs a Dockerfile, and this command writes none: "
        f"write {dockerfile}"
    )


def is_development_mode() -> bool:
    """Determine whether PANTHER runs from a clone or from an installed package.

    Development mode is a GitHub clone; production mode is an installed package.

    Returns:
        bool: True if in development mode, False if in production mode
    """
    # Check if this file is in a writeable directory (dev mode)
    # or in a system site-packages directory (production mode)
    panther_dir = Path(__file__).parent.resolve()

    # Check if we're in a Python package directory (site-packages)
    site_packages = []
    for path in site.getsitepackages():
        site_packages.append(Path(path))

    # Check if we're in a virtual environment
    if hasattr(sys, "real_prefix") or (
        hasattr(sys, "base_prefix") and sys.base_prefix != sys.prefix
    ):
        site_packages.append(
            Path(sys.prefix)
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )

    # Check if panther_dir is in any site-packages directory
    for site_pkg in site_packages:
        if str(panther_dir).startswith(str(site_pkg)):
            return False  # We're in production mode (installed package)

    # If we made it here, we're in development mode
    return True


def get_plugin_root(in_development_mode: Optional[bool] = None) -> Path:
    """Return the folder that holds the plugin folder of every plugin type.

    Plugin discovery scans the same folders: a checkout's source tree, and,
    when PANTHER is installed, the user's own plugin folder.

    Args:
        in_development_mode: True for a checkout, False for an installed
            package; None detects the mode.

    Returns:
        Path: ``CHECKOUT_PLUGIN_ROOT`` (``panther/plugins``) in a checkout,
        ``~/.panther/plugins`` when installed.
    """
    if in_development_mode is None:
        in_development_mode = is_development_mode()
    if in_development_mode:
        return CHECKOUT_PLUGIN_ROOT
    return Path.home() / ".panther" / "plugins"


def _scanned_plugin_roots(in_development_mode: Optional[bool] = None) -> List[Path]:
    """Return each plugin root whose plugins a new plugin is registered beside.

    Args:
        in_development_mode: True for a checkout, False for an installed
            package; None detects the mode.

    Returns:
        List[Path]: ``CHECKOUT_PLUGIN_ROOT``, which holds the shipped plugins,
        then, when PANTHER is installed or the new plugin is written there,
        the user's own plugin folder. A root may not exist; the user's is left
        out when no home folder can be found.
    """
    roots = [CHECKOUT_PLUGIN_ROOT]
    for mode in (in_development_mode, None):
        try:
            roots.append(get_plugin_root(mode))
        except RuntimeError:
            # No home folder can be found, so the user has no plugin folder there.
            continue
    return list(dict.fromkeys(roots))


def _real_folder_name(folder: Path) -> str:
    """Return the name a folder has on the disk, whatever case it is typed in.

    Plugin discovery reads the names the disk lists. On a disk that ignores
    case, ``Tests`` opens an existing ``tests``, and discovery sees ``tests``.

    Args:
        folder: The folder as it was typed; it may not exist.

    Returns:
        str: The name its parent lists it under, or the typed name when the
        parent does not list it or cannot be read.
    """
    try:
        names = [entry.name for entry in folder.parent.iterdir()]
        if folder.name in names:
            return folder.name
        for name in names:
            if name.casefold() == folder.name.casefold() and folder.samefile(
                folder.with_name(name)
            ):
                return name
    except OSError:
        # The folder does not exist yet: it will get the name that was typed.
        pass
    return folder.name


def _skipped_folder_holding(
    output_dir: str, in_development_mode: Optional[bool] = None
) -> Optional[Path]:
    """Find the folder that hides an output folder from plugin discovery.

    Only the folders below a plugin root count: the user's own root lies under
    ``~/.panther``, whose own name starts with a dot. Discovery reads a link's
    own name, so links are followed only when the path as given lies under no
    root, or holds a ``..``, which goes up from a link's target. The root itself
    is matched as typed, even on a disk that ignores case.

    Args:
        output_dir: The folder that receives a new plugin's folder.
        in_development_mode: True for a checkout, False for an installed
            package; None detects the mode.

    Returns:
        Optional[Path]: The first folder from the plugin root down to
        ``output_dir`` that discovery skips; None when there is none, or when
        ``output_dir`` lies outside every plugin root.
    """
    roots = _scanned_plugin_roots(in_development_mode)
    forms = [(Path(output_dir).resolve(), [root.resolve() for root in roots])]
    if ".." not in Path(output_dir).parts:
        forms.insert(0, (Path(os.path.abspath(output_dir)), roots))
    for target, folders in forms:
        for folder in folders:
            if not target.is_relative_to(folder):
                continue
            for part in target.relative_to(folder).parts:
                folder = folder / part
                name = _real_folder_name(folder)
                if is_skipped_plugin_folder(name):
                    return folder.with_name(name)
            return None
    return None


def _folders_discovery_enters(folder: Path) -> List[Path]:
    """List the folders inside ``folder`` that plugin discovery looks into.

    Args:
        folder: A type's folder, a kind folder, or an IUT protocol's folder.

    Returns:
        List[Path]: The folders in name order, without those discovery skips
        and any entry that cannot be checked; empty when ``folder`` does not
        exist or cannot be read.
    """
    folders = []
    try:
        for entry in folder.iterdir():
            try:
                if entry.is_dir() and not is_skipped_plugin_folder(entry.name):
                    folders.append(entry)
            except OSError:
                continue
    except OSError:
        return []
    return sorted(folders)


def _holds_base_file(folder: Path) -> bool:
    """Say whether a plugin's folder holds the ``<name>.py`` discovery imports.

    Args:
        folder: The plugin's folder; it may not exist.

    Returns:
        bool: True when the file is there; False when it is not, or when it
        cannot be checked, since discovery could not import it either.
    """
    try:
        return (folder / f"{folder.name}.py").exists()
    except OSError:
        return False


def _registers_as_plugin(base_file: Path) -> bool:
    """Say whether a base file decorates a class with ``register_plugin``.

    Args:
        base_file: A plugin's ``<name>.py``.

    Returns:
        bool: True when a class in the file has the decorator, by its bare name
        or as an attribute; False when none has, or when the file cannot be
        read or parsed.
    """
    try:
        tree = ast.parse(base_file.read_bytes())
    except (OSError, SyntaxError, ValueError, RecursionError, MemoryError):
        # Discovery could not import the file either, so it registers nothing. The
        # last two are how the parser refuses code nested too deeply.
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for decorator in node.decorator_list:
            if isinstance(decorator, ast.Call):
                decorator = decorator.func
            if "register_plugin" in (
                getattr(decorator, "id", None),
                getattr(decorator, "attr", None),
            ):
                return True
    return False


def _kind_folders_discovery_enters(root: Path) -> List[Tuple[str, Path]]:
    """List the folders of a plugin root whose own folders are plugins.

    Args:
        root: The folder that holds the plugin folder of every plugin type.

    Returns:
        List[Tuple[str, Path]]: Each folder after the kind of its plugins: an
        IUT protocol's folder, the testers' folder, and every folder under
        ``environments`` and ``protocols`` that discovery does not skip. The
        kind of those is the folder's name, one in ``PLUGIN_KINDS`` or not.
    """
    services = root / "services"
    folders = [("iut", path) for path in _folders_discovery_enters(services / "iut")]
    folders.append(("tester", services / KIND_FOLDERS["tester"]))
    for type_folder in ("environments", "protocols"):
        for path in _folders_discovery_enters(root / type_folder):
            folders.append((path.name, path))
    return folders


def _find_plugin_named(
    plugin_name: str, in_development_mode: Optional[bool] = None
) -> Optional[Tuple[str, Path]]:
    """Find the plugin, of any kind, that already has a name.

    A plugin takes its name as soon as its folder holds its base file. The
    exception is a protocol under ``CHECKOUT_PLUGIN_ROOT``, which takes it only
    when its base file registers it with ``register_plugin``, as the ones
    ``create_plugin`` writes do. The shipped protocols use ``register_protocol``,
    whose registry is their own, so another plugin may have their name. The
    exception holds too where the user's own root reaches the same kind folder
    through a link. Elsewhere in that root a protocol takes its name whatever
    its decorator, even one that is itself a link: no folder above it is a
    package, so two plugins of one name can be one module there. Names are
    compared as the disk lists them, as discovery does.

    Args:
        plugin_name: The name to look for.
        in_development_mode: True for a checkout, False for an installed
            package; None detects the mode.

    Returns:
        Optional[Tuple[str, Path]]: The kind and the folder of the first plugin
        found, in the scanned roots' order; None when no plugin has the name.
    """
    protocols = CHECKOUT_PLUGIN_ROOT / "protocols"
    for root in _scanned_plugin_roots(in_development_mode):
        for kind, kind_folder in _kind_folders_discovery_enters(root):
            for folder in _folders_discovery_enters(kind_folder):
                if folder.name != plugin_name or not _holds_base_file(folder):
                    continue
                if (
                    kind_folder.is_relative_to(protocols)
                    or kind_folder.resolve().is_relative_to(protocols.resolve())
                ) and not _registers_as_plugin(folder / f"{plugin_name}.py"):
                    continue
                return kind, folder
    return None


def is_scanned_folder(folder: Path) -> bool:
    """Say whether plugin discovery looks for plugins in a folder.

    The folders are compared as the disk holds them, whatever link or case the
    path is typed in.

    Args:
        folder: The folder that holds a plugin's folder.

    Returns:
        bool: True when it is one ``_kind_folders_discovery_enters`` lists
        under a scanned root; False otherwise, or when it cannot be checked.
    """
    for root in _scanned_plugin_roots():
        for _, scanned in _kind_folders_discovery_enters(root):
            try:
                if scanned.samefile(folder):
                    return True
            except OSError:
                continue
    return False


def unscanned_folder_message(
    plugin_dir: Path, plugin_type: str, kind: str, protocol: Optional[str] = None
) -> str:
    """Say that discovery does not find a plugin, and where to move its folder.

    Args:
        plugin_dir: The plugin's folder, in a folder discovery does not scan.
        plugin_type: The type of plugin (service, environment, protocol).
        kind: One of the type's kinds in ``PLUGIN_KINDS``.
        protocol: The protocol an IUT implements, if it has one.

    Returns:
        str: The sentences, in Markdown. They name the folder that
        ``create_plugin`` writes such a plugin into, with ``<protocol>`` for an
        IUT whose protocol gives none; they name no folder when no home folder
        can be found.
    """
    message = (
        f"Plugin discovery does not scan `{plugin_dir.parent}`, so PANTHER\n"
        "does not find the plugin there."
    )
    try:
        try:
            target = get_plugin_directory(plugin_type, kind=kind, protocol=protocol)
        except ValueError:
            # The IUT has no protocol, or one whose folder discovery skips: the
            # user has to choose one
            target = get_plugin_root() / "services" / "iut" / "<protocol>"
    except RuntimeError:
        # No home folder can be found, so the user has no plugin folder there
        return message
    return (
        f"{message} Move the plugin's folder into\n"
        f"`{target}`, where `panther create plugin {plugin_type}`\n"
        "writes it and discovery looks. If PANTHER already has a plugin of this\n"
        f"name, first rename the folder, its `{plugin_dir.name}.py`, and the name "
        "and the\nclass in that file."
    )


def _taken_name_message(
    plugin_name: str, kind: str, taken_kind: str, folder: Path
) -> str:
    """Say which plugin has a new plugin's name, and why the two cannot share it.

    Args:
        plugin_name: The name both would have.
        kind: The new plugin's kind.
        taken_kind: The kind of the plugin that has the name.
        folder: The folder of the plugin that has the name.

    Returns:
        str: The refusal, worded by the registry type of the two kinds
        (``KIND_REGISTRY_TYPES``), or by the kind that has none.
    """
    new_type, taken_type = (
        KIND_REGISTRY_TYPES.get(name, name).lower() for name in (kind, taken_kind)
    )
    if new_type == taken_type:
        reason = (
            f"PANTHER tells {new_type} plugins apart by their name alone, so one "
            "would replace the other"
        )
    else:
        reason = (
            f"PANTHER does not yet keep plugins of two types ({taken_type} and "
            f"{new_type}) apart when they share a name, so only one would be used"
        )
    return (
        f"The name {plugin_name!r} is taken by the {taken_kind} plugin at {folder}: "
        f"{reason}; choose another name"
    )


def resolve_plugin_kind(
    plugin_type: str, kind: Optional[str] = None, protocol: Optional[str] = None
) -> str:
    """Check a plugin kind, and an IUT's protocol, against a plugin type.

    Args:
        plugin_type: The type of plugin (service, environment, protocol)
        kind: One of the type's kinds in ``PLUGIN_KINDS``; None picks the
            type's first kind
        protocol: The protocol an IUT implements; only an IUT takes one

    Returns:
        str: The kind.

    Raises:
        ValueError: If the type is unknown, the kind belongs to another type,
            a kind other than iut is given a protocol, or the protocol is not
            a single folder name.
    """
    plugin_type = plugin_type.lower()
    kinds = PLUGIN_KINDS.get(plugin_type)
    if kinds is None:
        raise ValueError(f"Invalid plugin type: {plugin_type}")
    kind = kind or kinds[0]
    if kind not in kinds:
        raise ValueError(
            f"{kind} is not a {plugin_type} plugin kind "
            f"(choose from {', '.join(kinds)})"
        )
    if protocol is not None:
        if kind != "iut":
            raise ValueError(f"A {kind} plugin takes no protocol; only an iut does")
        if protocol in ("", ".", "..") or Path(protocol).name != protocol:
            raise ValueError(f"Invalid protocol name: {protocol!r}")
    return kind


def get_plugin_directory(
    plugin_type: str,
    in_development_mode: Optional[bool] = None,
    kind: Optional[str] = None,
    protocol: Optional[str] = None,
) -> Path:
    """Return the folder that receives a new plugin of this type and kind.

    The folder is ``<root>/<type>s/<kind>/`` and, for an IUT,
    ``<root>/<type>s/iut/<protocol>/``, where plugin discovery looks for
    ``<name>/<name>.py``. A tester's kind folder is ``testers``.

    Args:
        plugin_type: The type of plugin (service, environment, protocol)
        in_development_mode: True for a checkout, False for an installed
            package; None detects the mode
        kind: One of the type's kinds; None picks the type's first kind
        protocol: The protocol an IUT implements

    Returns:
        Path: The folder; it may not exist yet.

    Raises:
        ValueError: If ``resolve_plugin_kind`` refuses the kind or protocol,
            an IUT is given no protocol, or discovery skips a folder of the
            protocol's name (``is_skipped_plugin_folder``) or of the name an
            existing folder it opens has on the disk.
    """
    kind = resolve_plugin_kind(plugin_type, kind, protocol)
    if kind == "iut" and not protocol:
        raise ValueError(
            "An iut plugin needs a protocol: it is written under "
            "services/iut/<protocol>/"
        )
    folder = (
        get_plugin_root(in_development_mode)
        / f"{plugin_type.lower()}s"
        / KIND_FOLDERS.get(kind, kind)
    )
    if not protocol:
        return folder
    if is_skipped_plugin_folder(protocol):
        raise ValueError(f"Invalid protocol name: {skipped_folder_message(protocol)}")
    real_name = _real_folder_name(folder / protocol)
    if is_skipped_plugin_folder(real_name):
        raise ValueError(
            f"Invalid protocol name: {protocol!r} opens the existing folder "
            f"{real_name!r}; {skipped_folder_message(real_name)}"
        )
    return folder / protocol


def get_plugin_destination(
    plugin_type: str,
    plugin_name: str,
    in_development_mode: Optional[bool] = None,
    kind: Optional[str] = None,
    protocol: Optional[str] = None,
    output_dir: Optional[str] = None,
) -> Path:
    """Return the folder that ``create_plugin`` writes a plugin into.

    Args:
        plugin_type: The type of plugin (service, environment, protocol)
        plugin_name: The name of the new plugin
        in_development_mode: True for a checkout, False for an installed
            package; None detects the mode
        kind: One of the type's kinds; None picks the type's first kind
        protocol: The protocol an IUT implements
        output_dir: The folder that receives the plugin's folder; when None,
            ``get_plugin_directory`` gives it

    Returns:
        Path: ``<output_dir>/<name>``, or ``get_plugin_directory(...)/<name>``.

    Raises:
        ValueError: If the kind or protocol is refused (see
            ``get_plugin_directory``), or another plugin, of this kind or of
            any other, already has the name (see ``_find_plugin_named``). Two
            plugins of one registry type replace each other. Two of different
            types are refused only until PANTHER can tell them apart: today it
            finds a plugin, and loads its file, by its name alone. With
            ``output_dir`` an IUT needs no protocol, its protocol may be a name
            discovery skips, and the name is not looked up.
    """
    kind = resolve_plugin_kind(plugin_type, kind, protocol)
    if output_dir:
        return Path(output_dir) / plugin_name
    destination = (
        get_plugin_directory(plugin_type, in_development_mode, kind, protocol)
        / plugin_name
    )
    # A folder that holds its base file is the plugin's own: create_plugin
    # refuses it or, with force_overwrite, writes into it.
    if not _holds_base_file(destination):
        taken = _find_plugin_named(plugin_name, in_development_mode)
        if taken:
            raise ValueError(_taken_name_message(plugin_name, kind, *taken))
    return destination


def find_plugin_folder(
    plugin_type: str,
    plugin_name: str,
    in_development_mode: Optional[bool] = None,
    output_dir: Optional[str] = None,
) -> Path:
    """Find the folder of an existing plugin.

    Without ``output_dir``, the plugin is looked for in every kind folder of
    its type under ``get_plugin_root``: ``<type>s/<kind>/<name>/<name>.py``
    and ``<type>s/<kind>/<protocol>/<name>/<name>.py``.

    Args:
        plugin_type: The type of plugin (service, environment, protocol)
        plugin_name: The name of the plugin
        in_development_mode: True for a checkout, False for an installed
            package; None detects the mode
        output_dir: The folder that holds the plugin's folder

    Returns:
        Path: The plugin's folder.

    Raises:
        LookupError: If the plugin's folder does not exist, or, without
            ``output_dir``, more than one kind folder holds a plugin of that
            name.
    """
    if output_dir:
        plugin_path = Path(output_dir) / plugin_name
        if not plugin_path.exists():
            raise LookupError(f"Plugin {plugin_name} does not exist at {plugin_path}")
        return plugin_path
    type_root = get_plugin_root(in_development_mode) / f"{plugin_type.lower()}s"
    base_file = f"{plugin_name}/{plugin_name}.py"
    found = sorted(
        path.parent
        for pattern in (f"*/{base_file}", f"*/*/{base_file}")
        for path in type_root.glob(pattern)
        if path.is_file()
    )
    if not found:
        raise LookupError(
            f"Plugin {plugin_name} does not exist under {type_root} "
            f"(no <kind>/[<protocol>/]{plugin_name}/{plugin_name}.py)"
        )
    if len(found) > 1:
        places = ", ".join(str(folder) for folder in found)
        raise LookupError(
            f"More than one {plugin_type} plugin is named {plugin_name}: {places}; "
            "name the folder that holds the right one with --output-dir"
        )
    return found[0]


def get_template_directory(plugin_type: str) -> Path:
    """Get the template directory for the specified plugin type.

    Args:
        plugin_type: The type of plugin (service, environment, protocol)

    Returns:
        Path: The directory containing the plugin templates

    Raises:
        ValueError: The plugin type is not service, environment or protocol.
        FileNotFoundError: The template directory is missing.
    """
    plugin_type = plugin_type.lower()

    # Map plugin type to directory name
    if plugin_type == "service":
        plugin_dir = "services"
    elif plugin_type == "environment":
        plugin_dir = "environments"
    elif plugin_type == "protocol":
        plugin_dir = "protocols"
    else:
        raise ValueError(f"Invalid plugin type: {plugin_type}")

    # The templates ship beside this module, in a checkout and installed.
    template_dir = Path(__file__).parent / plugin_dir / "tutorials" / "template"

    if not template_dir.exists():
        raise FileNotFoundError(f"Template directory not found: {template_dir}")

    return template_dir


#: Byte-code that Python or pip compiled beside the template files. It is
#: never part of a template, so it is never copied into a new plugin.
_IGNORE_COMPILED = shutil.ignore_patterns("__pycache__", "*.pyc")


def _is_compiled(name: str) -> bool:
    """Tell whether a template entry's name is compiled byte-code.

    Args:
        name: The file or directory name.

    Returns:
        True for a ``__pycache__`` directory or a ``.pyc`` file.
    """
    return bool(_IGNORE_COMPILED("", [name]))


def render_jinja_template(
    template_path: Path, output_path: Path, context: Dict[str, Any]
) -> bool:
    """Render a Jinja2 template to the output path.

    Args:
        template_path: Path to the template file (.j2 extension)
        output_path: Path where the rendered file should be saved
        context: Dictionary of context variables for the template

    Returns:
        bool: True if successful, False otherwise
    """
    if not JINJA_AVAILABLE:
        print("⚠️  Jinja2 not available. Using static templates only.")
        return False

    try:
        # Create Jinja environment with the template directory as the loader
        template_dir = template_path.parent
        template_name = template_path.name
        env = jinja2.Environment(  # type: ignore
            loader=jinja2.FileSystemLoader(str(template_dir)),
            keep_trailing_newline=True,
        )

        # Load and render the template
        template = env.get_template(template_name)
        rendered = template.render(**context)

        # Write the rendered content to the output file
        with open(output_path, "w") as f:
            f.write(rendered)

        return True
    except Exception as e:
        print(f"❌ Error rendering template: {e}")
        return False


def create_subplugin(
    plugin_type: str,
    plugin_name: str,
    subplugin_type: str,
    in_development_mode: Optional[bool] = None,
    force_overwrite: bool = False,
    output_dir: Optional[str] = None,
) -> bool:
    """Create a new subplugin within an existing plugin.

    Args:
        plugin_type: The type of plugin (service, environment, protocol)
        plugin_name: The name of the existing plugin
        subplugin_type: The type of subplugin to create
        in_development_mode: Force development mode if True, production mode if False
                           If None, auto-detect mode
        force_overwrite: Write the template files into an existing subplugin
            folder, replacing the files of the same name and keeping the others
        output_dir: The folder that holds the parent plugin's folder; when
            None, ``find_plugin_folder`` looks for the plugin in its type's
            kind folders

    Returns:
        bool: True if subplugin creation was successful, False otherwise
    """
    plugin_type = plugin_type.lower()

    # Map plugin type to directory name
    if plugin_type == "service":
        dir_name = "services"
    elif plugin_type == "environment":
        dir_name = "environments"
    elif plugin_type == "protocol":
        dir_name = "protocols"
    else:
        print(f"❌ Invalid plugin type: {plugin_type}")
        print("Valid types: service, environment, protocol")
        return False

    # Verify that the subplugin type is valid for this plugin type
    if subplugin_type not in PLUGIN_HIERARCHY.get(dir_name, []):
        valid_types = ", ".join(PLUGIN_HIERARCHY.get(dir_name, []))
        print(f"❌ Invalid subplugin type: {subplugin_type} for {plugin_type} plugin")
        print(f"Valid types: {valid_types}")
        return False

    # Determine if we're in development mode
    if in_development_mode is None:
        in_development_mode = is_development_mode()

    try:
        plugin_path = find_plugin_folder(
            plugin_type, plugin_name, in_development_mode, output_dir
        )
    except LookupError as e:
        print(f"❌ {e}")
        return False

    # Create the subplugin directory
    subplugin_dir = plugin_path / subplugin_type
    created_here = not subplugin_dir.exists()
    if not created_here:
        if not force_overwrite:
            print(f"❌ Subplugin already exists at {subplugin_dir}")
            return False
        print(f"⚠️  Overwriting template files in {subplugin_dir}")

    subplugin_dir.mkdir(parents=True, exist_ok=True)

    # Get the template directory
    try:
        template_dir = get_template_directory(plugin_type)
        subplugin_template_dir = template_dir / subplugin_type

        # Check if subplugin template exists
        if not subplugin_template_dir.exists():
            print(
                f"⚠️  No specific template found for {subplugin_type}. Using generic template."
            )
            # Use generic template instead
            subplugin_template_dir = template_dir
    except FileNotFoundError as e:
        print(f"❌ Error: {e}")
        return False

    # Context for template rendering
    context = {
        "plugin_name": plugin_name,
        "plugin_type": plugin_type,
        "subplugin_type": subplugin_type,
        # my_impl's peer_to_peer subplugin is class MyImplPeerToPeer
        "class_name": (
            f"{plugin_name.title()}{subplugin_type.title()}".replace("_", "")
        ),
    }

    # Copy template files
    try:
        # Copy regular files and render Jinja templates
        for item in subplugin_template_dir.glob("*"):
            # Skip directories that don't match our subplugin type
            if item.is_dir() and item.name not in [
                subplugin_type,
                subplugin_type.replace("_", ""),
            ]:
                continue

            if item.is_file() and not _is_compiled(item.name):
                # Check if it's a Jinja template
                if JINJA_AVAILABLE and item.suffix == ".j2":
                    output_path = subplugin_dir / item.stem
                    if not render_jinja_template(item, output_path, context):
                        print(f"❌ Could not render {item.name} into {output_path}")
                        if created_here:
                            shutil.rmtree(subplugin_dir, ignore_errors=True)
                        return False
                else:
                    shutil.copy2(item, subplugin_dir / item.name)

        # Create __init__.py if it doesn't exist
        init_file = subplugin_dir / "__init__.py"
        if not init_file.exists():
            with open(init_file, "w") as f:
                f.write(
                    f'"""\n{subplugin_type.title()} implementation for the {plugin_name} plugin.\n"""\n'
                )

        print(f"✅ Created new {subplugin_type} subplugin in {plugin_name}")
        print(f"Subplugin location: {subplugin_dir}")
        return True

    except Exception as e:
        print(f"❌ Error creating subplugin: {e}")
        if created_here:
            shutil.rmtree(subplugin_dir, ignore_errors=True)
        return False


def create_plugin(
    plugin_type: str,
    plugin_name: str,
    in_development_mode: Optional[bool] = None,
    create_subplugins: bool = False,
    force_overwrite: bool = False,
    output_dir: Optional[str] = None,
    kind: Optional[str] = None,
    protocol: Optional[str] = None,
) -> bool:
    """Create a new plugin with the specified name and type.

    The plugin's folder is ``get_plugin_destination``'s. Its base file,
    rendered from the type's ``<type>_plugin.py.j2``, is ``<name>.py``: the
    file plugin discovery imports, holding a class registered as the kind.
    The name becomes that module's name and part of its class name, so a
    name that is not a Python identifier is refused before anything is
    written. So is a service's or an environment's name whose class Python
    would store under another name, as it normalizes some letters: PANTHER
    looks the class up by the name it derives. So is a name that discovery
    skips as a folder name (``is_skipped_plugin_folder``), since that plugin
    would never be registered. Without ``output_dir``, an IUT's protocol that
    names such a folder is refused too, and so is a name that another plugin
    has, of any kind; a name that only a shipped protocol has is free. An
    ``output_dir`` inside a folder of the plugin tree that discovery skips
    gives a warning, and the plugin is created.

    Args:
        plugin_type: The type of plugin (service, environment, protocol)
        plugin_name: The name of the new plugin
        in_development_mode: Force development mode if True, production mode if False
                           If None, auto-detect mode
        create_subplugins: Whether to also create the default subplugins
        force_overwrite: Write the template files into an existing plugin folder,
            replacing the files of the same name and keeping the others
        output_dir: The folder that receives the plugin's folder; when None,
            the kind's folder under ``get_plugin_root`` is used
        kind: One of the type's kinds in ``PLUGIN_KINDS``; None picks the
            type's first kind
        protocol: The protocol an IUT implements; an IUT needs one unless
            ``output_dir`` is given

    Returns:
        bool: True if the plugin, and with ``create_subplugins`` each default
        subplugin, was created; False otherwise, a refused name or protocol
        included
    """
    plugin_type = plugin_type.lower()
    if plugin_type not in ["service", "environment", "protocol"]:
        print(f"❌ Invalid plugin type: {plugin_type}")
        print("Valid types: service, environment, protocol")
        return False

    if not plugin_name.isidentifier():
        print(
            f"❌ {plugin_name!r} is not a Python identifier: its module, "
            f"{plugin_name}.py, would not compile (use letters, digits and "
            "underscores, not starting with a digit, for example my_plugin)"
        )
        return False
    if is_skipped_plugin_folder(plugin_name):
        print(f"❌ {skipped_folder_message(plugin_name)}")
        return False

    # Determine if we're in development mode
    if in_development_mode is None:
        in_development_mode = is_development_mode()

    try:
        kind = resolve_plugin_kind(plugin_type, kind, protocol)
        destination_dir = get_plugin_destination(
            plugin_type, plugin_name, in_development_mode, kind, protocol, output_dir
        )
    except ValueError as e:
        print(f"❌ {e}")
        return False

    renamed = renamed_class_message(plugin_name, kind)
    if renamed:
        print(f"❌ {renamed}")
        return False

    # Get the template directory
    try:
        template_dir = get_template_directory(plugin_type)
    except FileNotFoundError as e:
        print(f"❌ Error: {e}")
        return False

    # Create the plugin directory
    if destination_dir.exists():
        if not force_overwrite:
            print(f"❌ Plugin already exists at {destination_dir}")
            return False
        print(f"⚠️  Overwriting template files in {destination_dir}")

    if output_dir:
        skipped = _skipped_folder_holding(output_dir, in_development_mode)
        if skipped:
            print(
                f"⚠️  --output-dir {output_dir} lies in {skipped}: "
                f"{skipped_folder_message(skipped.name)}"
            )

    destination_dir.mkdir(parents=True, exist_ok=True)

    # Map plugin type to directory name for PLUGIN_HIERARCHY lookup
    dir_name = ""
    if plugin_type == "service":
        dir_name = "services"
    elif plugin_type == "environment":
        dir_name = "environments"
    elif plugin_type == "protocol":
        dir_name = "protocols"

    # Context for template rendering
    context = {
        "plugin_name": plugin_name,
        "plugin_type": plugin_type,
        "class_name": get_plugin_class_name(plugin_name, kind),
        "kind": kind,
        # A JSON string is also a Python string literal, quotes and backslashes
        # included; an empty text leaves the template's protocol list empty.
        "protocol_literal": (
            json.dumps(protocol, ensure_ascii=False) if protocol else ""
        ),
        "registry_type": KIND_REGISTRY_TYPES[kind],
    }
    base_template = f"{plugin_type}_plugin.py.j2"

    # Copy template files
    try:
        # Copy/render only top-level plugin files (excluding subplugin directories)
        for item in template_dir.glob("*"):
            # Skip subplugin directories
            if item.is_dir() and item.name in PLUGIN_HIERARCHY.get(dir_name, []):
                continue
            if _is_compiled(item.name):
                continue

            if item.is_file():
                # Check if it's a Jinja template
                if JINJA_AVAILABLE and item.suffix == ".j2":
                    if item.name == base_template:
                        output_path = destination_dir / f"{plugin_name}.py"
                    else:
                        output_path = destination_dir / item.stem
                    if not render_jinja_template(item, output_path, context):
                        print(f"❌ Could not render {item.name} into {output_path}")
                        return False
                else:
                    shutil.copy2(item, destination_dir / item.name)
            else:
                # Copy non-subplugin directories
                shutil.copytree(
                    item,
                    destination_dir / item.name,
                    ignore=_IGNORE_COMPILED,
                    dirs_exist_ok=True,
                )

        print(f"✅ Created new {plugin_type} plugin: {plugin_name}")
        print(f"Plugin location: {destination_dir}")

        # If requested, create default subplugins
        if create_subplugins:
            for subplugin_type in PLUGIN_HIERARCHY.get(dir_name, []):
                print(f"Creating {subplugin_type} subplugin...")
                if not create_subplugin(
                    plugin_type,
                    plugin_name,
                    subplugin_type,
                    in_development_mode,
                    force_overwrite=force_overwrite,
                    output_dir=str(destination_dir.parent),
                ):
                    print(f"❌ Could not create the default {subplugin_type} subplugin")
                    return False

        return True
    except Exception as e:
        print(f"❌ Error creating plugin: {e}")
        return False


def run_tutorial(plugin_type: str, output_dir: Optional[str] = None) -> int:
    """Run the interactive tutorial for the specified plugin type.

    Args:
        plugin_type: The type of plugin (service, environment, protocol)
        output_dir: The folder that receives the files the tutorial writes;
            when not given, they go where ``create_plugin`` writes a plugin.

    Returns:
        int: Return code (0 for success, non-zero for failure)
    """
    plugin_type = plugin_type.lower()
    if plugin_type not in ["service", "environment", "protocol"]:
        print(f"❌ Invalid plugin type: {plugin_type}")
        print("Valid types: service, environment, protocol")
        return 1

    # Map plugin type to directory name
    if plugin_type == "service":
        plugin_dir = "services"
    elif plugin_type == "environment":
        plugin_dir = "environments"
    elif plugin_type == "protocol":
        plugin_dir = "protocols"
    else:
        # This should never happen due to the check above, but adding for safety
        print(f"❌ Invalid plugin type: {plugin_type}")
        return 1

    # The tutorials ship beside this module, in a checkout and installed.
    tutorial_script = Path(__file__).parent / plugin_dir / "tutorials" / "tutorial.py"
    if not tutorial_script.exists():
        print(f"❌ Tutorial script not found: {tutorial_script}")
        return 1

    print(f"\nStarting {plugin_type.title()} Plugin Tutorial...")
    command = [sys.executable, str(tutorial_script)]
    if output_dir:
        command.append(f"--output-dir={output_dir}")
    result = subprocess.call(command)
    return result


def launch_interactive_tutorials():
    """Launch the interactive menu for plugin tutorials.

    It lets users select which type of plugin tutorial to run.
    """
    print("🌟 PANTHER Interactive Plugin Tutorials")
    print("=" * 50)
    print()
    print("Welcome to the PANTHER plugin development tutorials!")
    print("These interactive tutorials will guide you through creating")
    print("complete plugin implementations for the PANTHER framework.")
    print()

    while True:
        print("Available tutorials:")
        print("1. 🔧 Service Plugin Tutorial")
        print("   Create IUT (Implementation Under Test) and Tester plugins")
        print()
        print("2. 🌐 Environment Plugin Tutorial")
        print("   Create Network and Execution environment plugins")
        print()
        print("3. 📡 Protocol Plugin Tutorial")
        print("   Create Client-Server and Peer-to-Peer protocol plugins")
        print()
        print("4. 📚 View all tutorial documentation")
        print("5. 🚪 Exit")
        print()

        choice = input("Select a tutorial (1-5): ").strip()

        if choice == "1":
            print("\n🔧 Starting Service Plugin Tutorial...")
            run_tutorial("service")

        elif choice == "2":
            print("\n🌐 Starting Environment Plugin Tutorial...")
            run_tutorial("environment")

        elif choice == "3":
            print("\n📡 Starting Protocol Plugin Tutorial...")
            run_tutorial("protocol")

        elif choice == "4":
            print("\n📚 Tutorial Documentation:")

            # The tutorials ship beside this module, in a checkout and installed.
            tutorials = Path(__file__).parent
            print(f"• Service Plugin Tutorial: {tutorials / 'services' / 'tutorials'}")
            print(
                "• Environment Plugin Tutorial: "
                f"{tutorials / 'environments' / 'tutorials'}"
            )
            print(
                f"• Protocol Plugin Tutorial: {tutorials / 'protocols' / 'tutorials'}"
            )
            print(f"• New plugins are written under: {get_plugin_root()}")
            print()
            input("Press Enter to continue...")

        elif choice == "5":
            print("\n👋 Happy plugin development with PANTHER!")
            break

        else:
            print("❌ Invalid choice. Please select 1-5.")

        print("\n" + "-" * 50 + "\n")


def main(argv: Optional[List[str]] = None) -> int:
    """Run the module's direct-execution interface.

    ``--create TYPE NAME`` creates a plugin, as ``create_plugin`` does; a
    service (an iut) also takes ``--protocol``. ``--tutorial TYPE`` runs one
    tutorial; with neither, the interactive tutorial menu starts.

    Args:
        argv: The arguments after the program name; None reads ``sys.argv``.

    Returns:
        int: 0 on success, 1 when the plugin is not created or the tutorial
        fails.
    """
    import argparse

    parser = argparse.ArgumentParser(description="PANTHER Plugin Development Tools")
    parser.add_argument(
        "--create",
        nargs=2,
        metavar=("TYPE", "NAME"),
        help="Create a new plugin. TYPE can be service, environment, or protocol. NAME is the plugin name.",
    )
    parser.add_argument(
        "--protocol",
        default=None,
        help="With --create service: the protocol the iut implements.",
    )
    parser.add_argument(
        "--tutorial",
        choices=["service", "environment", "protocol"],
        help="Run a specific plugin tutorial directly.",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Launch the interactive tutorial menu.",
    )
    args = parser.parse_args(argv)

    if args.create:
        plugin_type, plugin_name = args.create
        if not create_plugin(plugin_type, plugin_name, protocol=args.protocol):
            return 1
        plugin_type = plugin_type.lower()
        needs_dockerfile = missing_dockerfile_message(
            plugin_type,
            get_plugin_destination(plugin_type, plugin_name, protocol=args.protocol),
        )
        if needs_dockerfile:
            print(f"⚠️  {needs_dockerfile}")
        return 0
    if args.tutorial:
        return 1 if run_tutorial(args.tutorial) else 0
    # Default to interactive mode
    launch_interactive_tutorials()
    return 0


if __name__ == "__main__":
    # Allow direct execution of this script for tutorial access
    sys.exit(main())
