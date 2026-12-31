"""A program's command template is named after its role, and has no twin.

``client_command.jinja`` and ``server_command.jinja`` are the names PANTHER's
programs give the templates of their commands. A file such as
``client_command_other.jinja`` beside them looks like the one to edit, and an
edit of it has no effect when no code names it.

Only names are checked: the ``.jinja`` files directly in a plugin's
``templates`` folder with ``_command`` in their name. The test does not tell
whether a run reads a file, nor whether a role has one. A plugin whose code
reads a command template of another name adds that name to ``ROLE_TEMPLATES``.
"""

from pathlib import Path

import panther

IUT_PLUGINS = Path(panther.__file__).parent / "plugins" / "services" / "iut"
ROLE_TEMPLATES = {"client_command.jinja", "server_command.jinja"}


def test_a_programs_command_templates_have_no_other_name_than_their_roles():
    shipped = sorted(IUT_PLUGINS.rglob("templates/*_command*.jinja"))

    assert shipped, f"no command template found under {IUT_PLUGINS}"
    otherwise_named = [
        str(path.relative_to(IUT_PLUGINS))
        for path in shipped
        if path.name not in ROLE_TEMPLATES
    ]
    assert otherwise_named == []
