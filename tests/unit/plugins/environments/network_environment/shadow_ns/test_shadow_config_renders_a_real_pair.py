"""Shadow's configuration names each program as the test's image holds it.

Each pair is loaded with load_full_config, its managers are built by the real
test-case mixins, and the files are rendered by the environment's set-up and
launch, with Docker stood in. The programs' paths, arguments and variables are
read from the YAML the simulator is given.
"""

import ipaddress
import re
from pathlib import Path

import pytest
import yaml

import panther.plugins.environments.network_environment as network_environments


def hosts_of(shadow):
    """Return the simulated hosts of a test's rendered configuration."""
    return yaml.safe_load((shadow.out / "shadow.yml").read_text())["hosts"]


def program_of(shadow, name):
    """Return the one program of a service's host."""
    (program,) = hosts_of(shadow)[name.replace("_", ".").replace("-", ".")]["processes"]
    return program


@pytest.mark.parametrize(
    "services",
    ["picoquic-pair", "ivy-pair"],
)
def test_each_program_is_where_the_image_copies_its_service(
    stand_in, tmp_path, services
):
    """The path read by the simulator is the build's, moved by the image's COPY."""
    shadow = stand_in.set_up_shadow(tmp_path, services)
    daemon = stand_in.Docker(*stand_in.service_images(shadow))
    stand_in.launch(shadow, daemon)
    dockerfile = daemon.dockerfiles[daemon.container["image"]]

    assert len(hosts_of(shadow)) == len(shadow.managers) == 2
    for name, manager in shadow.managers.items():
        ((source, copied),) = re.findall(
            rf"^COPY --from={name}_stage (/opt) (\S+)$", dockerfile, re.M
        )
        run = manager.run_cmd["run_cmd"]
        binary = run["command_binary"]
        built = binary if binary.startswith("/") else f"{run['working_dir']}/{binary}"
        program = program_of(shadow, name)
        assert program["path"] == copied + built.removeprefix(source)
        assert "/opt/" not in program["args"].replace(f"{copied}/", "")
        assert "@{" not in program["args"]


def test_the_client_is_given_the_servers_simulated_address(stand_in, tmp_path):
    """The address in the client's command is the one the server's host has."""
    shadow = stand_in.set_up_shadow(tmp_path, "picoquic-pair")

    server = hosts_of(shadow)["pico.server"]["ip_addr"]
    assert server in program_of(shadow, "pico-client")["args"].split()


def test_an_ivy_tester_is_given_the_hosts_simulated_addresses(stand_in, tmp_path):
    """The two numbers in its command are the two hosts' addresses."""
    shadow = stand_in.set_up_shadow(tmp_path, "ivy-pair")

    hosts = hosts_of(shadow)
    given = dict(
        word.split("=", 1) for word in program_of(shadow, "ivy_client")["args"].split()
    )
    for key, host in (("server_addr", "pico.server"), ("client_addr", "ivy.client")):
        address = ipaddress.IPv4Address(hosts[host]["ip_addr"])
        assert given[key] == str(int(address))


MINIP_SERVICE = """      {name}:
        timeout: 60
        implementation: {implementation}
        protocol: {protocol}
        ports: []
"""


@pytest.mark.parametrize(
    ("role", "tester", "program", "test"),
    [
        ("client", "ivy-client-1", "my-iut", "ping_server_test"),
        ("server", "ivy-server-1", "my-iut", "ping_client_test"),
    ],
    ids=["client", "server"],
)
def test_a_minip_tester_is_given_the_addresses_of_hosts_with_hyphens(
    stand_in, tmp_path, role, tester, program, test
):
    """Each number is the address of the host that the option names."""
    (folder,) = network_environments.__path__
    ivy = Path(folder).parents[1] / "services/testers/panther_ivy"
    if not (ivy / "panther_ivy.py").is_file():
        pytest.skip("the panther_ivy submodule is not checked out")
    server, client = (tester, program) if role == "server" else (program, tester)
    plugins = {tester: "{name: panther_ivy, type: testers, test: %s}" % test}
    text = "".join(
        MINIP_SERVICE.format(
            name=name,
            implementation=plugins.get(name, "{name: ping_pong, type: iut}"),
            protocol="{name: minip, version: functional, %s}" % protocol,
        )
        for name, protocol in (
            (server, "role: server"),
            (client, f"role: client, target: {server}"),
        )
    )
    shadow = stand_in.set_up_shadow(tmp_path, text)

    hosts = hosts_of(shadow)
    given = dict(
        word.split("=", 1) for word in program_of(shadow, tester)["args"].split()
    )
    named = {"server_addr": server}
    if role == "client":
        named["client_addr"] = client
    assert {key for key in given if key.endswith("_addr")} == set(named)
    for key, name in named.items():
        host = hosts[name.replace("-", ".")]
        address = ipaddress.IPv4Address(host["ip_addr"])
        assert given[key] == str(int(address))


def test_a_variable_that_names_another_is_expanded(stand_in, tmp_path):
    """No value names a variable set before it; one naming itself is kept."""
    shadow = stand_in.set_up_shadow(tmp_path, "ivy-pair")

    environment = program_of(shadow, "ivy_client")["environment"]
    written = shadow.managers["ivy_client"].environments
    assert "$" in written["PROTOCOL_PATH"], "the service writes it with variables"
    assert environment["PROTOCOL_PATH"].endswith("/panther_ivy/protocol-testing/quic")
    left = {key for key, value in environment.items() if "$" in value}
    assert all(f"${key}" in environment[key] for key in left)


def with_run(name, **changes):
    """Return a preparation that changes one service's run command."""

    def prepare(managers):
        managers[name].run_cmd["run_cmd"].update(changes)

    return prepare


@pytest.mark.parametrize(
    ("changes", "path", "args"),
    [
        (
            {"command_binary": "bin/server", "working_dir": "/opt/work/"},
            "/opt/pico_server/work/bin/server",
            None,
        ),
        (
            {"command_binary": "/usr/bin/server", "working_dir": "/opt/work"},
            "/usr/bin/server",
            None,
        ),
        ({"command_binary": "server", "working_dir": None}, "server", None),
        (
            {"command_args": "-q /app/logs/qlog -x /opt/a:/opt > /app/logs/o 2>&1"},
            None,
            "-q /app/logs/pico_server/qlog -x /opt/pico_server/a:/opt",
        ),
        ({"command_args": ["-p", "4443"]}, None, "-p 4443"),
        (
            {"command_args": "-n 'a \"b\" & c: #d' <in\\\\put"},
            None,
            "-n 'a \"b\" & c: #d' <in\\\\put",
        ),
        ({"command_args": "--peer @{pico_server:ip:dotted}"}, None, "--peer 11.0.0.1"),
        (
            {"command_binary": "/x/\U0001f600", "command_args": "-n \U0001f600"},
            "/x/\U0001f600",
            "-n \U0001f600",
        ),
    ],
    ids=[
        "relative-binary",
        "absolute-binary",
        "no-working-folder",
        "moved-paths",
        "list",
        "quotes",
        "placeholder",
        "beyond-the-basic-plane",
    ],
)
def test_a_run_command_is_read_back_as_the_program_needs_it(
    stand_in, tmp_path, changes, path, args
):
    """Paths are moved, a redirection is dropped, and any other text is kept."""
    shadow = stand_in.set_up_shadow(
        tmp_path, "server", prepare=with_run("pico_server", **changes)
    )

    program = program_of(shadow, "pico_server")
    if path is not None:
        assert program["path"] == path
    if args is not None:
        assert program["args"] == args


def test_the_run_commands_own_variables_reach_the_program(stand_in, tmp_path):
    """They win over the service's, and each value is the text of what is set."""

    def prepare(managers):
        server = managers["pico_server"]
        server.environments.update(
            {"BOTH": "service", "HOME_DIR": "/opt", "NUMBER": 7, "QUOTED": 'a "b": #c'}
        )
        server.environments["LIST"] = "$HOME_DIR:/usr"
        server.environments["SMILE"] = "caf\u00e9 \U0001f600"
        server.environments["\U0001f600"] = "a name"
        server.run_cmd["run_cmd"]["environment"] = {
            "BOTH": "run",
            "LOG": "/app/logs/x.log",
            "PEER": "@{pico_server:ip:dotted}",
            "BELOW": "$HOME_DIR/etc",
            "ON": True,
        }

    shadow = stand_in.set_up_shadow(tmp_path, "server", prepare=prepare)

    environment = program_of(shadow, "pico_server")["environment"]
    expected = {
        "BOTH": "run",
        "HOME_DIR": "/opt/pico_server",
        "LIST": "/opt/pico_server:/usr",
        "SMILE": "caf\u00e9 \U0001f600",
        "\U0001f600": "a name",
        "NUMBER": "7",
        "QUOTED": 'a "b": #c',
        "LOG": "/app/logs/pico_server/x.log",
        "PEER": "11.0.0.1",
        "BELOW": "/opt/pico_server/etc",
        "ON": "True",
    }
    assert {key: environment[key] for key in expected} == expected


@pytest.mark.parametrize(
    ("own", "run", "expected"),
    [
        (
            {"OUT": "/x", "DIR": "/opt/d"},
            {"OUT": "$DIR/o"},
            {"OUT": "/opt/pico_server/d/o", "DIR": "/opt/pico_server/d"},
        ),
        (
            {"LIBS": "/opt/a", "ALL": "$LIBS"},
            {"LIBS": "$LIBS:/opt/b", "MORE": "${LIBS}:/c"},
            {
                "LIBS": "/opt/pico_server/a:/opt/pico_server/b",
                "ALL": "/opt/pico_server/a",
                "MORE": "/opt/pico_server/a:/opt/pico_server/b:/c",
            },
        ),
        (
            {"EARLY": "$LATE/x"},
            {"LATE": "late", "SELF": "$SELF:/x", "NOPE": "$UNSET_NAME/x"},
            {"EARLY": "$LATE/x", "SELF": "$SELF:/x", "NOPE": "$UNSET_NAME/x"},
        ),
        (
            {"DIR": "/x", "low": "/y"},
            {
                "A": "$low/f",
                "B": "${DIR:-z}",
                "C": "5$$",
                "D": "$(id)",
                "E": "${low}/f",
                "F": "$Abc",
                "G": "$DIRname/f",
                "H": "$$A",
                "I": "\\$A",
                "J": "$${DIR}",
                "K": "\\${DIR}",
                "L": "$DIR$DIR.f",
            },
            {
                "A": "$low/f",
                "B": "${DIR:-z}",
                "C": "5$$",
                "D": "$(id)",
                "E": "/y/f",
                "F": "$Abc",
                "G": "$DIRname/f",
                "H": "$$A",
                "I": "\\$A",
                "J": "$${DIR}",
                "K": "\\${DIR}",
                "L": "/x/x.f",
            },
        ),
    ],
    ids=["names-a-later-one", "extends-itself", "not-set-before", "other-dollars"],
)
def test_variables_are_set_in_the_order_a_shell_sets_them(
    stand_in, tmp_path, own, run, expected
):
    """The service's come first, and the run command's see what is set by then."""

    def prepare(managers):
        managers["pico_server"].environments.update(own)
        managers["pico_server"].run_cmd["run_cmd"]["environment"] = run

    shadow = stand_in.set_up_shadow(tmp_path, "server", prepare=prepare)

    environment = program_of(shadow, "pico_server")["environment"]
    assert {key: environment[key] for key in expected} == expected


@pytest.mark.parametrize(
    ("own", "run", "expected"),
    [
        (
            {"LIBS": "$LIBS:/a"},
            {"LIBS": "${LIBS}:/b"},
            {"LIBS": "$LIBS:/a:/b"},
        ),
        ({"A": "a", "B": "b"}, {"BOTH": "${A}/$B"}, {"BOTH": "a/b"}),
        ({"A": "a"}, {"SPARE": "${NOPE:-$A}"}, {"SPARE": "${NOPE:-$A}"}),
    ],
    ids=["a-dollar-in-the-value", "both-forms", "inside-another-form"],
)
def test_a_value_put_in_is_not_read_again(stand_in, tmp_path, own, run, expected):
    """Both forms are read in one pass, so each dollar is read once."""

    def prepare(managers):
        managers["pico_server"].environments.update(own)
        managers["pico_server"].run_cmd["run_cmd"]["environment"] = run

    shadow = stand_in.set_up_shadow(tmp_path, "server", prepare=prepare)

    environment = program_of(shadow, "pico_server")["environment"]
    assert {key: environment[key] for key in expected} == expected


def test_the_variables_already_known_are_read_but_not_given_back(stand_in, tmp_path):
    """A caller adds what it gets to what it had."""
    resolve = stand_in.set_up_shadow(tmp_path).env.resolve_environment_variables

    known = {"A": "1", "B": "2"}
    assert resolve({"A": "$B/$A"}, known) == {"A": "2/1"}
    assert known == {"A": "1", "B": "2"}


@pytest.mark.parametrize(
    ("own", "role"), [({}, "client"), ({"ROLE": "observer"}, "observer")]
)
def test_a_program_is_given_its_role_once(stand_in, tmp_path, own, role):
    """A service that sets ROLE itself gives its value to the one key."""

    def prepare(managers):
        managers["pico-client"].environments.pop("ROLE", None)
        managers["pico-client"].environments.update(own)

    shadow = stand_in.set_up_shadow(tmp_path, "picoquic-pair", prepare=prepare)

    text = (shadow.out / "shadow.yml").read_text().split("  pico.client:\n", 1)[1]
    assert len(re.findall(r'^ +"?ROLE"?:', text, re.M)) == 1
    assert program_of(shadow, "pico-client")["environment"]["ROLE"] == role


def test_paths_are_moved_by_the_rule_the_single_container_uses():
    """Shadow's template and Localhost's run.sh hold the same macro."""
    (folder,) = network_environments.__path__
    macros = []
    for template in (
        "localhost_single_container/templates/run.sh.jinja",
        "shadow_ns/templates/shadow-template.jinja",
    ):
        with open(f"{folder}/{template}") as text:
            macros += re.findall(
                r"{% macro in_place.*?{%- endmacro %}", text.read(), re.S
            )

    assert len(macros) == 2
    assert macros[0] == macros[1]
