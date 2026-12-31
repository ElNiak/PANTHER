"""A role's command comes from its one template, and a missing one is reported.

``render_structured_command`` renders ``<role>_command.jinja``, whatever other
file of the role stands beside it. When that template is missing, it raises
``jinja2.TemplateNotFound``, and its message names the templates the role does
have and every template in the directory, so a misnamed role or template file
shows in the error itself.
"""

import jinja2
import pytest

from panther.core.template.template_renderer import ServiceTemplateRenderer


def _renderer(tmp_path, names):
    """Build a service renderer over a templates directory holding ``names``.

    Args:
        tmp_path: Directory used as the service directory.
        names: Template file names written into ``templates/``.

    Returns:
        The renderer.
    """
    templates = tmp_path / "templates"
    templates.mkdir()
    for name in names:
        (templates / name).write_text("run {{ command_args_string }}\n")
    return ServiceTemplateRenderer(tmp_path)


def test_a_missing_role_template_names_the_templates_present(tmp_path):
    renderer = _renderer(tmp_path, ["client_command.jinja"])

    with pytest.raises(jinja2.TemplateNotFound) as raised:
        renderer.render_structured_command("server", {}, ["--port", "4443"])

    assert raised.value.name == "server_command.jinja"
    message = str(raised.value)
    assert "server_command.jinja" in message
    assert "Templates for role 'server': none" in message
    assert "Templates in the directory: client_command.jinja" in message


def test_the_message_names_the_roles_own_templates(tmp_path):
    renderer = _renderer(tmp_path, ["server_config.jinja", "client_command.jinja"])

    with pytest.raises(jinja2.TemplateNotFound) as raised:
        renderer.render_structured_command("server", {}, [])

    assert "Templates for role 'server': server_config.jinja" in str(raised.value)


def test_a_present_role_template_still_renders(tmp_path):
    renderer = _renderer(tmp_path, ["server_command.jinja"])

    command = renderer.render_structured_command("server", {}, ["--port", "4443"])

    assert command.command == "run --port 4443"


def test_another_command_file_of_the_role_is_not_rendered(tmp_path):
    renderer = _renderer(tmp_path, ["server_command.jinja"])
    beside = tmp_path / "templates" / "server_command_structured.jinja"
    beside.write_text("other {{ command_args_string }}\n")

    command = renderer.render_structured_command("server", {}, ["--port", "4443"])

    assert command.command == "run --port 4443"
