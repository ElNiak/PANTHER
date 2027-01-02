"""Where a service plugin keeps the templates of its start command.

A service manager renders its start command from a folder that has the name of the
service's protocol in its path. A plugin has such a folder for each protocol that
it runs, so a protocol's name can lead to a folder that does not exist.

A configuration may write that name in any letter case. macOS opens the folder
``quic`` as ``QUIC`` too and Linux does not, so the folder is looked for among the
names that the disk lists, and both find the same one.
"""

import os
from pathlib import Path
from typing import List

from panther.core.utils.file_utils import spell_as_listed

_SERVICES = os.path.dirname(__file__)


def command_template_folder(
    service_type: str, protocol_name: str, implementation_name: str
) -> str:
    """Name the folder a service's start command is rendered from.

    Args:
        service_type: ``"iut"`` or ``"testers"``, in any letter case.
        protocol_name: The name of the service's protocol, as configured.
        implementation_name: The name of the service's implementation.

    Returns:
        str: The folder's path, with a closing slash. The folder need not exist: a name
        that is not one of the plugin's, in any letter case, stays as it is.
    """
    protocol_name = protocol_folder_name(
        service_type, protocol_name, implementation_name
    )
    return _template_folder(service_type, protocol_name, implementation_name)


def protocol_folder_name(
    service_type: str, protocol_name: str, implementation_name: str
) -> str:
    """Spell a protocol's name as the plugin's folder of command templates does.

    Args:
        service_type: ``"iut"`` or ``"testers"``, in any letter case.
        protocol_name: The name of the service's protocol, as configured.
        implementation_name: The name of the service's implementation.

    Returns:
        The folder's own name when it differs in letter case alone. The name as
        configured when a folder has exactly this name, when none has it in any
        letter case, and when two folders differ from it in letter case alone.
    """
    return spell_as_listed(
        protocol_name,
        protocols_with_command_templates(service_type, implementation_name),
    )


def _template_folder(
    service_type: str, protocol_name: str, implementation_name: str
) -> str:
    """Build the path of a folder of command templates from the names given."""
    services = f"{_SERVICES}/{service_type.lower()}"
    if service_type.lower() == "testers":
        return f"{services}/{implementation_name}/templates/{protocol_name}/"
    return f"{services}/{protocol_name}/{implementation_name}/templates/"


def protocols_with_command_templates(
    service_type: str, implementation_name: str
) -> List[str]:
    """List the protocols an implementation has a folder of command templates for.

    Args:
        service_type: ``"iut"`` or ``"testers"``, in any letter case.
        implementation_name: The name of the implementation.

    Returns:
        The protocols' names, sorted; empty when there is no such folder.
    """
    service_type = service_type.lower()
    if service_type == "testers":
        parent = Path(_SERVICES, service_type, implementation_name, "templates")
    else:
        parent = Path(_SERVICES, service_type)
    if not parent.is_dir():
        return []
    return sorted(
        folder.name
        for folder in parent.iterdir()
        if os.path.isdir(
            _template_folder(service_type, folder.name, implementation_name)
        )
    )
