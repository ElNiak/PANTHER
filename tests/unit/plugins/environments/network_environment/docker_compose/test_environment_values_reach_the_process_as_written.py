"""Each environment value reaches a Docker Compose service's process as written.

PANTHER writes a service's environment twice: into docker-compose.yml, and into
the service's entrypoint script, which exports it again. The script also exports
the run command's own environment. In the script a ``$NAME``, a closed ``${...}``
that expands a variable and a closed ``$(...)`` expand, ``$$`` gives one dollar,
and everything else is the value's own text: a line break, a quote, a space, a
semicolon. In the compose file each name and value is a YAML string that reads
back as it. Docker Compose then applies its own ``$`` rule to the value: a test
here applies the pattern of that rule, and none runs Docker Compose.

A name the shell cannot export is left out of the script, with one WARNING that
PANTHER logs when it renders it; the compose file still sets it.

The environment renders both files from the real templates, with the Docker
builder patched, and the whole script runs in the host's bash: /app moves under
the test's directory, and stand-ins replace the commands the host may lack or
that would reach the network. No container starts.
"""

import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from panther.config.core.models.service import ServiceConfig
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)

BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="the entrypoint runs in bash")

DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
SERVICE = "picoquic_client"
PEER = "picoquic_server"
PEER_IPV4 = "10.0.0.5"
# 10.0.0.5 as one number in network byte order.
PEER_DECIMAL = "167772165"
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")

STAND_INS = {
    "hostname": "echo 10.0.0.9\n",
    # The peer's address; no other name resolves.
    "getent": f'[ "$2" = {PEER} ] || exit 2\necho "{PEER_IPV4} STREAM $2"\n',
    "nslookup": "exit 1\n",
    "ping": "exit 1\n",
    "ldd": "exit 0\n",
    "setsid": 'exec "$@"\n',
    # A command that a value must not run.
    "marker": 'echo ran >> "$OUT/marker"\n',
    # Write the variable $2 to the file $1; an unset variable writes no file.
    "dump": 'printenv "$2" > "$OUT/$1" || rm -f "$OUT/$1"\n',
}

# What Docker Compose does with a value's dollars: it keeps them, expands them (or
# reads $$ as one), which the script's export then replaces, or refuses the file.
KEEPS, EXPANDS, REFUSES = "keeps", "expands", "refuses"

# Each value with what the process reads and with what Docker Compose does with
# its dollars. OTHER is set to "here" before it; N and M are not set.
VALUES = [
    pytest.param("a\nmarker", "a\nmarker", KEEPS, id="line-break"),
    pytest.param("a\n", "a\n", KEEPS, id="trailing-line-break"),
    pytest.param("a b OTHER=c", "a b OTHER=c", KEEPS, id="spaces"),
    pytest.param(" a ", " a ", KEEPS, id="outer-spaces"),
    pytest.param("a;marker", "a;marker", KEEPS, id="semicolon"),
    pytest.param("a&marker|marker", "a&marker|marker", KEEPS, id="operators"),
    pytest.param("~/x", "~/x", KEEPS, id="tilde"),
    pytest.param("/*", "/*", KEEPS, id="glob"),
    pytest.param("/x{a,b}", "/x{a,b}", KEEPS, id="braces"),
    pytest.param("a #b !c", "a #b !c", KEEPS, id="hash-and-bang"),
    pytest.param("'q'", "'q'", KEEPS, id="typed-single-quotes"),
    pytest.param('"q"', '"q"', KEEPS, id="typed-double-quotes"),
    pytest.param('a"b', 'a"b', KEEPS, id="one-double-quote"),
    pytest.param("it's", "it's", KEEPS, id="one-single-quote"),
    pytest.param("`marker`", "`marker`", KEEPS, id="backquotes"),
    pytest.param("a\\tb\\", "a\\tb\\", KEEPS, id="backslashes"),
    pytest.param("<a & 'b'>", "<a & 'b'>", KEEPS, id="markup-characters"),
    pytest.param("", "", KEEPS, id="empty"),
    pytest.param(0, "0", KEEPS, id="zero"),
    pytest.param(True, "True", KEEPS, id="boolean"),
    pytest.param("$OTHER/x", "here/x", EXPANDS, id="name"),
    pytest.param("${OTHER}x", "herex", EXPANDS, id="braced-name"),
    pytest.param("'$OTHER'", "'here'", EXPANDS, id="name-in-typed-quotes"),
    pytest.param("\\$OTHER", "\\here", EXPANDS, id="backslash-before-a-name"),
    pytest.param("$$", "$", EXPANDS, id="two-dollars"),
    pytest.param("a$$b", "a$b", EXPANDS, id="two-dollars-inside"),
    pytest.param("$$OTHER", "$OTHER", EXPANDS, id="two-dollars-before-a-name"),
    pytest.param("$$$OTHER", "$here", EXPANDS, id="three-dollars-before-a-name"),
    pytest.param(
        "$$(marker)", "$(marker)", EXPANDS, id="two-dollars-before-parentheses"
    ),
    pytest.param("$(printf hi)", "hi", KEEPS, id="substitution"),
    pytest.param('$(printf %s "a b")', "a b", KEEPS, id="substitution-with-quotes"),
    pytest.param("$(printf %s ')')", ")", KEEPS, id="quoted-parenthesis"),
    pytest.param(
        '$(printf %s "$(printf %s ")")")', ")", KEEPS, id="nested-quoted-parenthesis"
    ),
    pytest.param("$(printf %s $((1 + 2)))", "3", KEEPS, id="arithmetic"),
    pytest.param("pa$(5", "pa$(5", KEEPS, id="unclosed-substitution"),
    pytest.param('$(printf "a)', '$(printf "a)', KEEPS, id="unclosed-quote"),
    pytest.param("${OTHER", "${OTHER", REFUSES, id="unclosed-brace"),
    pytest.param("cost $5 $? $", "cost $5 $? $", KEEPS, id="other-dollars"),
    pytest.param(
        "$(printf %s '$$')", "$$", EXPANDS, id="two-dollars-in-a-substitution"
    ),
    pytest.param('$(printf %s "${N:-"a)"}")', "a)", EXPANDS, id="quotes-in-a-brace"),
    pytest.param(
        '$(printf %s "${N:-")"}")', ")", EXPANDS, id="quoted-parenthesis-in-a-brace"
    ),
    pytest.param('$(printf %s "${N:-${M:-")"}}")', ")", EXPANDS, id="nested-braces"),
    pytest.param(
        '$(printf %s "${OTHER")',
        '$(printf %s "${OTHER")',
        REFUSES,
        id="unclosed-brace-in-quotes",
    ),
    pytest.param(
        "$(echo $(echo $(echo $(echo $(echo hi)))))",
        "hi",
        KEEPS,
        id="five-deep",
    ),
    # The outermost is text; the five inside it still expand.
    pytest.param(
        "$(echo $(echo $(echo $(echo $(echo $(echo hi))))))",
        "$(echo hi)",
        KEEPS,
        id="six-deep",
    ),
    pytest.param(
        "$(( (((((1+2))))) ))", "$(( (((((1+2))))) ))", KEEPS, id="deep-parentheses"
    ),
    pytest.param(
        "$(printf hi # it's\n)",
        "$(printf hi # it's\n)",
        KEEPS,
        id="lone-quote-in-a-comment",
    ),
    pytest.param(
        "$(printf %s $'a\\'b')",
        "$(printf %s $'a\\'b')",
        KEEPS,
        id="escaped-quote-in-ansi-c-quotes",
    ),
    pytest.param("${N:-a b}", "a b", EXPANDS, id="default"),
    pytest.param('${N:-"a b"}', '"a b"', EXPANDS, id="quotes-in-a-default"),
    pytest.param("${N:-a\nb}", "a\nb", REFUSES, id="line-break-in-a-default"),
    pytest.param("${N-a}", "a", EXPANDS, id="default-when-unset"),
    pytest.param("${OTHER+a}", "a", EXPANDS, id="other-value-when-set"),
    pytest.param("${OTHER?gone}", "here", EXPANDS, id="error-when-unset"),
    pytest.param("${N=a}", "a", REFUSES, id="default-that-is-kept"),
    pytest.param("${#OTHER}", "4", REFUSES, id="length"),
    pytest.param("${!OTHER:-x}", "x", REFUSES, id="indirect"),
    pytest.param("${OTHER[0]}", "here", REFUSES, id="array-element"),
    pytest.param("${OTHER%re}", "he", REFUSES, id="cut-end"),
    pytest.param("${OTHER#he}", "re", REFUSES, id="cut-start"),
    pytest.param("${OTHER/h/m}", "mere", REFUSES, id="replaced-text"),
    # The quotes are text, so they are looked for and not found.
    pytest.param('${OTHER%"re"}', "here", REFUSES, id="quotes-in-a-cut-end"),
    pytest.param("${my.key}", "${my.key}", REFUSES, id="brace-with-a-dot"),
    pytest.param("${ X}", "${ X}", REFUSES, id="brace-with-a-space"),
    pytest.param("${{ x }}", "${{ x }}", REFUSES, id="double-braces"),
    pytest.param("${}", "${}", REFUSES, id="empty-brace"),
    pytest.param("${$}", "${$}", REFUSES, id="braced-dollar"),
    pytest.param("${a b}", "${a b}", REFUSES, id="two-words-in-a-brace"),
    pytest.param("${1}", "${1}", REFUSES, id="braced-digit"),
    pytest.param("${#}", "${#}", REFUSES, id="braced-hash"),
]
PROCESS_READS = [pytest.param(*row.values[:2], id=row.id) for row in VALUES]

# Docker Compose's own $ rule: the interpolation pattern of compose-go v2.14.0, as
# read from the strings of an installed docker-compose, which was not run. Where
# the group "invalid" matches, Compose refuses the file with "invalid
# interpolation format"; its message says to write the $ as $$. The pattern is
# applied once here, and one match runs to the value's last }. Compose also reads
# what stands inside a default and after it: a bad ${ there is not seen here.
COMPOSE_DOLLAR = re.compile(
    r"\$(?i:(?P<escaped>\$)|(?P<named>[_a-z][_a-z0-9]*)"
    r"|{(?:(?P<braced>[_a-z][_a-z0-9]*(?::?[-+?](.*))?)}|(?P<invalid>)))"
)

# Names a shell cannot export.
ODD_NAMES = [
    pytest.param("X;touch marker", id="command"),
    pytest.param("my.key", id="dot"),
    pytest.param("my-key", id="dash"),
    pytest.param("1X", id="leading-digit"),
    pytest.param("X\n", id="trailing-line-break"),
    pytest.param("É", id="letter-outside-ascii"),
]


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state under tmp_path and Docker unreachable."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)


def render(tmp_path, service_environment=None, run_environment=None):
    """Render the service's two files as the environment does for a run.

    Its pre-run, main and post-run commands each write X to a file named after
    the phase; the post-run phase also writes PLAIN.

    Args:
        tmp_path: The directory the render is written under.
        service_environment: The service's environment.
        run_environment: The run command's own environment.

    Returns:
        The compose file's text, the entrypoint's text and the messages the
        environment logged at WARNING.
    """
    service = SimpleNamespace(
        service_name=SERVICE,
        implementation_name="picoquic",
        docker_image_tag="picoquic-rfc9000:latest",
        environments=dict(service_environment or {}),
        volumes=[],
        is_tester=lambda: False,
        service_config_to_test=SimpleNamespace(
            ports=[], generate_new_certificates=False, secondary_endpoints={}
        ),
        run_cmd={
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": ["dump pre-run X"],
            "post_run_cmds": ["dump post-run X", "dump plain PLAIN"],
            "run_cmd": {
                "working_dir": "",
                "command_binary": "dump",
                "command_args": "main X",
                "timeout": None,
                "environment": dict(run_environment or {}),
            },
        },
    )
    out = tmp_path / "out"
    out.mkdir()
    events = EventManager()
    env = DockerComposeEnvironment(
        env_config_to_test=DockerComposeConfig(),
        output_dir=str(out),
        env_type="network_environment",
        env_sub_type="docker_compose",
        event_manager=events,
    )
    env.services_managers = [service]
    env.initialize(None, out, events, None)
    warnings = []
    handler = logging.Handler(logging.WARNING)
    handler.emit = lambda record: warnings.append(record.getMessage())
    env.logger.addHandler(handler)
    try:
        with patch("panther.core.docker_builder.DockerBuilder") as builder:
            builder.get_instance.return_value.get_target_platform.return_value = (
                "linux/amd64"
            )
            env.generate_environment_services(
                paths={"output_dir": str(out), "log_dir": str(out / "logs")},
                timestamp="run_timestamp",
            )
    finally:
        env.logger.removeHandler(handler)
    compose = Path(env.services_network_config_file_path).read_bytes().decode()
    script = (out / f"entrypoint_{SERVICE}.sh").read_bytes().decode()
    return compose, script, warnings


def run_entrypoint(tmp_path, script_text):
    """Run a whole rendered entrypoint with /app moved under ``tmp_path``.

    Returns:
        The bash result and what the stand-ins wrote, by file name.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STAND_INS.items():
        stand_in = bin_dir / name
        stand_in.write_text("#!/bin/bash\n" + body)
        stand_in.chmod(0o755)
    out = tmp_path / "written"
    out.mkdir()
    # The script starts as root in a container, where /app/logs is mounted.
    app = tmp_path / "container"
    (app / "logs").mkdir(parents=True)
    script = tmp_path / "entrypoint.sh"
    script.write_bytes(script_text.replace("/app", str(app)).encode())
    result = subprocess.run(
        [BASH, str(script)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            "PATH": os.pathsep.join([str(bin_dir), *SYSTEM_PATH]),
            "HOME": str(tmp_path),
            "OUT": str(out),
            "LC_ALL": "C",
        },
        timeout=60,
        check=False,
    )
    written = {path.name: path.read_bytes().decode() for path in out.iterdir()}
    return result, written


def printed(value):
    """Return what printenv prints for a value: its text and a line break."""
    return f"{value}\n"


@needs_bash
@pytest.mark.parametrize(("value", "expected"), PROCESS_READS)
def test_a_service_value_reaches_every_phase(tmp_path, value, expected):
    _, script, _ = render(tmp_path, {"OTHER": "here", "X": value, "PLAIN": "plain"})

    result, written = run_entrypoint(tmp_path, script)

    assert written == {
        "pre-run": printed(expected),
        "main": printed(expected),
        "post-run": printed(expected),
        "plain": "plain\n",
    }, (
        result.stdout + result.stderr
    )
    assert result.returncode == 0


@needs_bash
@pytest.mark.parametrize(("value", "expected"), PROCESS_READS)
def test_a_run_command_value_reaches_the_main_and_post_run_commands(
    tmp_path, value, expected
):
    # The script exports the run command's environment after the pre-run phase.
    _, script, _ = render(
        tmp_path, None, {"OTHER": "here", "X": value, "PLAIN": "plain"}
    )

    result, written = run_entrypoint(tmp_path, script)

    assert written == {
        "main": printed(expected),
        "post-run": printed(expected),
        "plain": "plain\n",
    }, (
        result.stdout + result.stderr
    )
    assert result.returncode == 0


@pytest.mark.parametrize("value", ["${OTHER^^}", "${OTHER,}", "${OTHER@Q}"])
def test_an_operator_of_a_newer_bash_is_left_for_the_shell(tmp_path, value):
    # Bash 3.2, which this suite may run in, does not know these three.
    _, script, _ = render(tmp_path, {"X": value}, {"PLAIN": value})

    assert f'export X="{value}"' in script
    assert f'export PLAIN="{value}"' in script


@needs_bash
def test_a_hostname_lookup_expands_in_both_environments(tmp_path):
    lookup = f"$(resolve_hostname {PEER} decimal)"
    _, script, _ = render(
        tmp_path,
        {"X": lookup},
        {"PLAIN": lookup},
    )

    result, written = run_entrypoint(tmp_path, script)

    assert written["pre-run"] == printed(PEER_DECIMAL), result.stdout + result.stderr
    assert written["plain"] == printed(PEER_DECIMAL)


@needs_bash
@pytest.mark.parametrize("name", ODD_NAMES)
@pytest.mark.parametrize("where", ["service", "run command"])
def test_a_name_the_shell_cannot_export_is_left_out(tmp_path, name, where):
    # X would be exported by a name cut at its first odd character; the plain
    # key after the odd one is still exported.
    environment = {name: "secret", "PLAIN": "plain"}
    _, script, warnings = render(
        tmp_path,
        environment if where == "service" else None,
        environment if where == "run command" else None,
    )

    result, written = run_entrypoint(tmp_path, script)

    assert "secret" not in script
    assert written == {"plain": "plain\n"}, result.stdout + result.stderr
    assert "not a valid identifier" not in result.stderr
    # The script's folder, where a name that runs as a command would touch it.
    assert not list(tmp_path.glob("marker*"))
    assert result.returncode == 0
    assert len(warnings) == 1
    assert SERVICE in warnings[0]
    assert repr(name) in warnings[0]
    assert "secret" not in warnings[0]


def test_each_odd_name_gets_one_warning_and_a_shell_name_gets_none(tmp_path):
    _, _, warnings = render(
        tmp_path,
        {"my.key": "a", "_plain1": "b"},
        {"my.key": "c", "1X": "d", "PLAIN": "e"},
    )

    assert len(warnings) == 2
    assert [name for name in ("my.key", "1X") if name in warnings[0]] == ["my.key"]
    assert [name for name in ("my.key", "1X") if name in warnings[1]] == ["1X"]
    assert all("the entrypoint leaves it out" in warning for warning in warnings)
    # Only the service's own environment is in the compose file.
    assert warnings[0].startswith(f"Service {SERVICE} sets ")
    assert "Compose file still sets it" in warnings[0]
    assert warnings[1].startswith(f"The run command of service {SERVICE} sets ")
    assert "Compose file" not in warnings[1]


@pytest.mark.parametrize("name", ["X;touch marker", "my.key", "1X", "X\n", "#k"])
def test_the_compose_file_still_sets_a_name_the_shell_cannot_export(tmp_path, name):
    text, _, _ = render(tmp_path, {name: "a", "PLAIN": "plain"})

    environment = yaml.safe_load(text)["services"][SERVICE]["environment"]

    assert environment[name] == "a"
    assert environment["PLAIN"] == "plain"


@pytest.mark.parametrize(
    "value",
    [value.values[0] for value in VALUES]
    + [
        "a: b",
        "x" * 300 + " " + "y" * 300,
        "\N{GRINNING FACE} \N{LATIN SMALL LETTER E WITH ACUTE}",
        "a\tb\rc\N{LINE SEPARATOR}d",
        "null",
    ],
    ids=[value.id for value in VALUES]
    + ["colon", "long", "outside-ascii", "other-line-breaks", "null-text"],
)
def test_the_compose_file_reads_back_each_value(tmp_path, value):
    # The dollars stand as written, for Docker Compose to read.
    text, _, _ = render(tmp_path, {"X": value, "PLAIN": "plain"})

    environment = yaml.safe_load(text)["services"][SERVICE]["environment"]

    assert environment["X"] == str(value)
    assert environment["PLAIN"] == "plain"


def test_a_long_value_stands_on_one_line_of_the_compose_file(tmp_path):
    long_value = "x" * 300 + " " + "y" * 300

    text, _, _ = render(tmp_path, {"X": long_value})

    assert [line for line in text.splitlines() if long_value in line]


@pytest.mark.parametrize(
    ("value", "answer"),
    [pytest.param(row.values[0], row.values[2], id=row.id) for row in VALUES],
)
def test_docker_composes_dollar_rule_on_each_value(tmp_path, value, answer):
    text, _, _ = render(tmp_path, {"X": value})
    written = yaml.safe_load(text)["services"][SERVICE]["environment"]["X"]

    dollars = list(COMPOSE_DOLLAR.finditer(written))

    if any(dollar["invalid"] is not None for dollar in dollars):
        assert answer == REFUSES
    else:
        assert answer == (EXPANDS if dollars else KEEPS)


@needs_bash
def test_a_refused_brace_written_with_two_dollars_reaches_the_process(tmp_path):
    text, script, _ = render(tmp_path, {"X": "$${my.key}"})
    written = yaml.safe_load(text)["services"][SERVICE]["environment"]["X"]

    _, read = run_entrypoint(tmp_path, script)

    [dollar] = COMPOSE_DOLLAR.finditer(written)
    assert dollar["escaped"] == "$"
    assert read["main"] == printed("${my.key}")


def test_the_environment_description_says_what_a_dollar_does():
    description = ServiceConfig.model_fields["environment"].description

    parts = [part for part in description.split(". ") if "$$" in part]
    [rule, compose, shadow] = parts
    assert "Under Docker Compose" in rule
    for text in ("$NAME", "${NAME:-default}", "$(...)", "$$ is one dollar"):
        assert text in rule
    assert "a dollar inside $(...) is left for the command it runs" in rule
    assert "Docker Compose" in compose
    for text in ("refuses the file", "a closed ${NAME...}", "$${my.key}"):
        assert text in compose
    assert "Under Shadow" in shadow
    for text in ("only $NAME, in upper case, and ${NAME} expand", "$$NAME"):
        assert text in shadow
