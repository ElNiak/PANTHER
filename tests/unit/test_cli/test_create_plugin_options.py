"""`panther create` honours its options and exits 1 when it creates nothing.

`plugin` and `subplugin` honour --output-dir, --force, --template and --kind;
an option that does not fit the plugin type, a plugin name that is not a
Python identifier, or one plugin discovery skips as a folder name, is a usage
error (exit 2). A template that does not render fails the create. The module's
own ``--create`` takes a protocol, and exits 1, writing nothing, for a name
that is not an identifier, a protocol whose folder discovery skips or a name
another plugin has, of any kind. The base file names any protocol as a Python
literal. A service or an environment whose class Python would store under
another name is refused. The command and the creator's own ``--create`` say that
a new service needs a Dockerfile, which they do not write.
"""

import ast

import click
import pytest
from click.testing import CliRunner

from panther.cli.commands.create import plugin as plugin_command
from panther.cli.core.main import cli
from panther.tools.plugins import plugin_creator

#: What the output says of a new service, before the Dockerfile's path.
NEEDS_DOCKERFILE = (
    "A service plugin needs a Dockerfile, and this command writes none: write "
)


@pytest.fixture(autouse=True)
def isolated_plugin_roots(tmp_path, monkeypatch):
    """Point HOME and the checkout's plugin folder into ``tmp_path``.

    Every case passes --output-dir; this keeps a case that would fall back to
    the default destination from writing into the source tree or ``~``.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        plugin_creator, "CHECKOUT_PLUGIN_ROOT", tmp_path / "checkout" / "plugins"
    )


@pytest.fixture
def runner():
    return CliRunner()


def _create_plugin(runner, out, *extra):
    return runner.invoke(
        cli, ["create", "plugin", "service", "my_svc", "--output-dir", str(out), *extra]
    )


def _create_subplugin(runner, out, *extra):
    return runner.invoke(
        cli,
        ["create", "subplugin", "service", "my_svc", "iut", "--output-dir", str(out)]
        + list(extra),
    )


def test_a_plugin_is_created_in_the_output_dir(runner, tmp_path):
    result = _create_plugin(runner, tmp_path)

    assert result.exit_code == 0, result.output
    assert "unexpected keyword argument" not in result.output
    assert (tmp_path / "my_svc" / "__init__.py").is_file()


def test_an_existing_plugin_is_left_alone_without_force(runner, tmp_path):
    _create_plugin(runner, tmp_path)
    init = tmp_path / "my_svc" / "__init__.py"
    init.write_text("# edited by hand\n")

    result = _create_plugin(runner, tmp_path)

    assert result.exit_code == 1, result.output
    assert "already exists" in result.output
    assert init.read_text() == "# edited by hand\n"


def test_force_rewrites_the_template_files_in_place(runner, tmp_path):
    fresh = tmp_path / "fresh"
    _create_plugin(runner, fresh)
    out = tmp_path / "out"
    _create_plugin(runner, out)
    (out / "my_svc" / "__init__.py").write_text("# edited by hand\n")
    (out / "my_svc" / "notes.txt").write_text("mine\n")

    result = _create_plugin(runner, out, "--force")

    assert result.exit_code == 0, result.output
    assert (out / "my_svc" / "__init__.py").read_text() == (
        fresh / "my_svc" / "__init__.py"
    ).read_text()
    assert (out / "my_svc" / "notes.txt").read_text() == "mine\n"


def test_the_advanced_template_also_creates_the_default_subplugins(runner, tmp_path):
    result = _create_plugin(runner, tmp_path, "--template", "advanced")

    assert result.exit_code == 0, result.output
    assert (tmp_path / "my_svc" / "iut" / "__init__.py").is_file()
    assert (tmp_path / "my_svc" / "tester" / "__init__.py").is_file()


def test_the_with_subplugins_help_names_each_types_subplugins():
    """Every subplugin of the type is written, whatever the plugin's kind.

    The option's own help is read: the command's text names the option too.
    """
    (option,) = [p for p in plugin_command.params if "--with-subplugins" in p.opts]

    for folder, subplugins in plugin_creator.PLUGIN_HIERARCHY.items():
        assert f"{folder[:-1]}: {', '.join(subplugins)}" in option.help


def test_the_standard_template_creates_no_subplugins(runner, tmp_path):
    result = _create_plugin(runner, tmp_path, "--template", "standard")

    assert result.exit_code == 0, result.output
    assert (tmp_path / "my_svc" / "__init__.py").is_file()
    assert not (tmp_path / "my_svc" / "iut").exists()


def test_the_minimal_template_level_is_gone(runner, tmp_path):
    result = _create_plugin(runner, tmp_path, "--template", "minimal")

    assert result.exit_code == 2
    assert not (tmp_path / "my_svc").exists()


def test_a_subplugin_is_created_in_the_plugin_under_the_output_dir(runner, tmp_path):
    _create_plugin(runner, tmp_path)

    result = _create_subplugin(runner, tmp_path)

    assert result.exit_code == 0, result.output
    assert (tmp_path / "my_svc" / "iut" / "__init__.py").is_file()


def test_an_existing_subplugin_is_rewritten_only_with_force(runner, tmp_path):
    _create_plugin(runner, tmp_path)
    _create_subplugin(runner, tmp_path)
    iut = tmp_path / "my_svc" / "iut"
    (iut / "notes.txt").write_text("mine\n")

    again = _create_subplugin(runner, tmp_path)
    forced = _create_subplugin(runner, tmp_path, "--force")

    assert again.exit_code == 1, again.output
    assert "already exists" in again.output
    assert forced.exit_code == 0, forced.output
    assert "Created new iut subplugin" in forced.output
    assert (iut / "notes.txt").read_text() == "mine\n"


def test_the_subplugin_argument_is_a_subplugin_type(runner, tmp_path):
    _create_plugin(runner, tmp_path)

    result = runner.invoke(
        cli,
        ["create", "subplugin", "service", "my_svc", "my_variant"]
        + ["--output-dir", str(tmp_path)],
    )

    assert result.exit_code == 2
    assert "my_variant" in result.output


def test_a_subplugin_type_of_another_plugin_type_is_refused(runner, tmp_path):
    _create_plugin(runner, tmp_path)

    result = runner.invoke(
        cli,
        ["create", "subplugin", "service", "my_svc", "network_environment"]
        + ["--output-dir", str(tmp_path)],
    )

    assert result.exit_code == 2, result.output
    assert "network_environment is not a service subplugin type" in result.output
    assert not (tmp_path / "my_svc" / "network_environment").exists()


def test_a_subplugin_of_a_missing_plugin_exits_1(runner, tmp_path):
    result = _create_subplugin(runner, tmp_path)

    assert result.exit_code == 1, result.output
    assert "does not exist" in result.output


def test_a_template_that_cannot_be_written_exits_1(runner, tmp_path):
    blocker = tmp_path / "a_file"
    blocker.write_text("not a folder\n")

    result = runner.invoke(
        cli,
        ["create", "template", "experiment", "--output", str(blocker / "x.yaml")],
    )

    assert result.exit_code == 1, result.output
    assert "Error creating template" in result.output


def test_a_kind_of_another_plugin_type_is_refused(runner, tmp_path):
    result = _create_plugin(runner, tmp_path, "--kind", "network_environment")

    assert result.exit_code == 2, result.output
    assert "network_environment is not a service plugin kind" in result.output
    assert not (tmp_path / "my_svc").exists()


def test_only_an_iut_takes_a_protocol(runner, tmp_path):
    result = _create_plugin(runner, tmp_path, "--kind", "tester", "--protocol", "quic")

    assert result.exit_code == 2, result.output
    assert "only an iut does" in result.output
    assert not (tmp_path / "my_svc").exists()


def test_the_base_file_is_named_after_the_plugin(runner, tmp_path):
    result = _create_plugin(runner, tmp_path, "--kind", "tester")

    assert result.exit_code == 0, result.output
    base = (tmp_path / "my_svc" / "my_svc.py").read_text()
    classes = [node for node in ast.parse(base).body if isinstance(node, ast.ClassDef)]
    assert [node.name for node in classes] == ["MySvcServiceManager"]
    assert 'name="my_svc"' in base
    assert "PluginType.TESTER" in base
    assert not (tmp_path / "my_svc" / "service_plugin.py").exists()
    compile(base, "my_svc.py", "exec")


@pytest.mark.parametrize("kind", ["iut", "tester"])
def test_a_created_service_is_said_to_need_a_dockerfile(runner, tmp_path, kind):
    """The command prints where the Dockerfile goes until the folder has one."""
    dockerfile = tmp_path / "my_svc" / "Dockerfile"
    needed = f"{NEEDS_DOCKERFILE}{dockerfile}\n"

    first = _create_plugin(runner, tmp_path, "--kind", kind)
    without = _create_plugin(runner, tmp_path, "--kind", kind, "--force")
    dockerfile.write_text("FROM scratch\n")
    with_one = _create_plugin(runner, tmp_path, "--kind", kind, "--force")

    for result in (first, without, with_one):
        assert result.exit_code == 0, result.output
    assert needed in first.output
    assert needed in without.output
    assert "Dockerfile" not in with_one.output


@pytest.mark.parametrize("plugin_type", ["environment", "protocol"])
def test_only_a_service_is_said_to_need_a_dockerfile(runner, tmp_path, plugin_type):
    result = runner.invoke(
        cli,
        ["create", "plugin", plugin_type, "my_plugin", "--output-dir", str(tmp_path)],
    )

    assert result.exit_code == 0, result.output
    assert "Dockerfile" not in result.output


def test_a_service_that_is_not_created_is_not_said_to_need_a_dockerfile(
    runner, tmp_path
):
    _create_plugin(runner, tmp_path)

    again = _create_plugin(runner, tmp_path)

    assert again.exit_code == 1, again.output
    assert "Dockerfile" not in again.output


@pytest.mark.parametrize("protocol", ['qu"ic', "qu\\nic", "quic\\", '"\U0001f600'])
def test_the_base_file_names_a_protocol_as_a_python_literal(runner, tmp_path, protocol):
    """A quote, a backslash or a character beyond ASCII is read back as given."""
    result = _create_plugin(runner, tmp_path, "--protocol", protocol)

    assert result.exit_code == 0, result.output
    tree = ast.parse((tmp_path / "my_svc" / "my_svc.py").read_text())
    named = [
        ast.literal_eval(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword) and node.arg == "supported_protocols"
    ]
    assert named == [[protocol]]


def test_create_subplugin_has_no_template_option(runner, tmp_path):
    _create_plugin(runner, tmp_path)

    result = _create_subplugin(runner, tmp_path, "--template", "advanced")

    assert result.exit_code == 2
    # Click words the refusal, in its own way in each release
    assert click.NoSuchOption("--template").format_message() in result.output
    assert not (tmp_path / "my_svc" / "iut").exists()


@pytest.mark.parametrize(
    "command",
    [
        ["create", "plugin", "service", "my-svc", "--protocol", "quic"],
        ["create", "plugin", "environment", "1env"],
        ["create", "subplugin", "service", "my-svc", "iut"],
    ],
)
def test_a_name_that_is_not_an_identifier_is_refused(runner, tmp_path, command):
    out = tmp_path / "out"

    result = runner.invoke(cli, [*command, "--output-dir", str(out)])

    assert result.exit_code == 2, result.output
    assert "is not a Python identifier" in result.output
    assert not out.exists()


@pytest.mark.parametrize(
    "command",
    [
        ["create", "plugin", "service", "_probe", "--protocol", "quic"],
        ["create", "plugin", "environment", "tests"],
        ["create", "subplugin", "service", "_probe", "iut"],
        ["create", "subplugin", "service", "tests", "tester"],
    ],
)
def test_a_name_discovery_skips_is_refused(runner, tmp_path, command):
    """Discovery never looks inside such a folder, so the plugin would not register."""
    out = tmp_path / "out"

    result = runner.invoke(cli, [*command, "--output-dir", str(out)])

    assert result.exit_code == 2, result.output
    assert "would never be registered" in result.output
    assert not out.exists()


#: A name whose class Python stores under another name: a letter that is an
#: ``a`` once normalized, a letter whose capital is changed, and a letter with
#: an accent of its own character, whose two class names look the same.
RENAMED_CLASSES = [
    ("\u00aab_iu", "abIu"),
    ("\u0390x", "\u03aa\u0301x"),
    ("te\u0301", "T\u00e9"),
]


@pytest.mark.parametrize(
    ("name", "stored"), RENAMED_CLASSES, ids=["name", "capital", "accent"]
)
@pytest.mark.parametrize(
    ("plugin_type", "suffix"),
    [("service", "ServiceManager"), ("environment", "Environment")],
)
def test_a_name_whose_class_python_renames_is_refused(
    runner, tmp_path, plugin_type, suffix, name, stored
):
    """PANTHER looks a class up by the name it derives, so it would not find it.

    The refusal ends with what to type instead.
    """
    out = tmp_path / "out"

    result = runner.invoke(
        cli, ["create", "plugin", plugin_type, name, "--output-dir", str(out)]
    )

    assert result.exit_code == 1, result.output
    assert (
        f"as {stored}{suffix}, so PANTHER would not find it: use plain letters, "
        "digits and _, for example my_plugin\n"
    ) in result.output
    assert not out.exists()


@pytest.mark.parametrize("name", ["\u00e9t\u00e9_iu", "\u00b5x"])
def test_a_name_whose_class_python_keeps_is_accepted(runner, tmp_path, name):
    """A letter with an accent, and one only the plugin's own name would change."""
    result = runner.invoke(
        cli, ["create", "plugin", "service", name, "--output-dir", str(tmp_path)]
    )

    assert result.exit_code == 0, result.output
    names = compile((tmp_path / name / f"{name}.py").read_text(), "", "exec").co_names
    assert plugin_creator.get_plugin_class_name(name, "iut") in names


def test_a_protocol_whose_class_python_renames_is_accepted(runner, tmp_path):
    """PANTHER does not look a protocol's class up by a derived name."""
    result = runner.invoke(
        cli,
        ["create", "plugin", "protocol", "\u00aab", "--output-dir", str(tmp_path)],
    )

    assert result.exit_code == 0, result.output


def test_a_keyword_is_an_identifier_and_compiles(runner, tmp_path):
    result = runner.invoke(
        cli, ["create", "plugin", "service", "class", "--output-dir", str(tmp_path)]
    )

    assert result.exit_code == 0, result.output
    base = (tmp_path / "class" / "class.py").read_text()
    compile(base, "class.py", "exec")


def test_a_subplugin_whose_template_does_not_render_exits_1(
    runner, tmp_path, monkeypatch
):
    _create_plugin(runner, tmp_path)
    monkeypatch.setattr(plugin_creator, "render_jinja_template", lambda *a: False)

    result = runner.invoke(
        cli,
        ["create", "subplugin", "service", "my_svc", "tester"]
        + ["--output-dir", str(tmp_path)],
    )

    assert result.exit_code == 1, result.output
    assert "Could not render" in result.output
    assert not (tmp_path / "my_svc" / "tester").exists()


def test_a_plugin_whose_default_subplugin_fails_exits_1(runner, tmp_path, monkeypatch):
    render = plugin_creator.render_jinja_template

    def render_but_not_the_subplugins(template_path, output_path, context):
        if "subplugin_type" in context:
            return False
        return render(template_path, output_path, context)

    monkeypatch.setattr(
        plugin_creator, "render_jinja_template", render_but_not_the_subplugins
    )

    result = _create_plugin(runner, tmp_path, "--with-subplugins")

    assert result.exit_code == 1, result.output
    assert "Could not create the default iut subplugin" in result.output
    assert (tmp_path / "my_svc" / "my_svc.py").is_file()
    assert not (tmp_path / "my_svc" / "iut").exists()


@pytest.fixture
def checkout_root(tmp_path, monkeypatch):
    """Make the direct-execution interface write into the isolated checkout."""
    monkeypatch.setattr(plugin_creator, "is_development_mode", lambda: True)
    return plugin_creator.CHECKOUT_PLUGIN_ROOT


def test_direct_create_passes_the_protocol(checkout_root):
    code = plugin_creator.main(["--create", "service", "direct", "--protocol", "quic"])

    assert code == 0
    assert (checkout_root / "services/iut/quic/direct/direct.py").is_file()


@pytest.mark.parametrize("plugin_type", ["service", "Service"])
def test_direct_create_says_a_service_needs_a_dockerfile(
    checkout_root, capsys, plugin_type
):
    """The type is read in any case, as ``create_plugin`` reads it."""
    code = plugin_creator.main(["--create", plugin_type, "direct", "--protocol", "p"])

    assert code == 0
    dockerfile = checkout_root / "services/iut/p/direct/Dockerfile"
    assert f"{NEEDS_DOCKERFILE}{dockerfile}\n" in capsys.readouterr().out


def test_direct_create_of_an_environment_names_no_dockerfile(checkout_root, capsys):
    assert plugin_creator.main(["--create", "environment", "direct"]) == 0

    assert "Dockerfile" not in capsys.readouterr().out


def test_direct_create_of_a_service_without_a_protocol_exits_1(checkout_root):
    code = plugin_creator.main(["--create", "service", "direct"])

    assert code == 1
    assert not (checkout_root / "services").exists()


def test_direct_create_with_a_protocol_discovery_skips_exits_1(checkout_root, capsys):
    code = plugin_creator.main(["--create", "service", "direct", "--protocol", "tests"])

    assert code == 1
    assert "Invalid protocol name: plugin discovery skips" in capsys.readouterr().out
    assert not checkout_root.exists()


def test_direct_create_of_a_name_another_iut_has_exits_1(checkout_root, capsys):
    create = ["--create", "service", "direct", "--protocol"]
    assert plugin_creator.main([*create, "quic"]) == 0

    code = plugin_creator.main([*create, "minip"])

    assert code == 1
    taken = checkout_root / "services/iut/quic/direct"
    assert f"is taken by the iut plugin at {taken}" in capsys.readouterr().out
    assert not (checkout_root / "services/iut/minip").exists()


def test_direct_create_of_a_name_a_plugin_of_another_type_has_exits_1(
    checkout_root, capsys
):
    assert plugin_creator.main(["--create", "environment", "direct"]) == 0

    code = plugin_creator.main(["--create", "protocol", "direct"])

    taken = checkout_root / "environments/network_environment/direct"
    assert code == 1
    assert f"by the network_environment plugin at {taken}" in capsys.readouterr().out
    assert not (checkout_root / "protocols").exists()


def test_direct_create_of_an_environment_needs_no_protocol(checkout_root):
    code = plugin_creator.main(["--create", "environment", "direct"])

    assert code == 0
    assert (checkout_root / "environments/network_environment/direct").is_dir()


def test_direct_create_of_a_name_that_is_not_an_identifier_exits_1(
    checkout_root, capsys
):
    code = plugin_creator.main(["--create", "environment", "my-env"])

    assert code == 1
    assert "is not a Python identifier" in capsys.readouterr().out
    assert not checkout_root.exists()


def test_direct_create_of_a_protocol_needs_no_protocol(checkout_root):
    code = plugin_creator.main(["--create", "protocol", "direct"])

    assert code == 0
    assert (checkout_root / "protocols/client_server/direct/direct.py").is_file()
