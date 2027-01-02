"""A Docker Compose service's variables are worked out from its own names.

A variable that names itself, as ``P=$P:/mine``, starts from the value the image
gives it and adds its own part once. A chain written backwards, as ``A=$B`` before
``B=mine``, ends with the service's own value, whatever another service or the
host sets under the same names, and a circle of names ends. The variables are
those of the service's ``environments`` and of nothing else.

Each case renders the two files as a run does and takes the environment that
PANTHER gives ``docker compose up`` from the real launch, whose docker calls are
recorded and not made. The container then starts with the image's variables, over
which lie those of the compose file, each read by Docker Compose's own dollar rule
(as this file writes it down: Docker Compose does not run). The whole entrypoint
runs in the host's bash with /app under the test's folder and stand-ins for the
commands the host may lack, and each phase writes down what its programs see.
"""

import json
import logging
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

from panther.config.core.utils.sensitive_keys import mask_json_strings
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.environments.network_environment.docker_compose.config_schema import (  # noqa: E501
    DockerComposeConfig,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_lifecycle_manager import (  # noqa: E501
    DockerComposeLifecycleManager,
)

BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="the entrypoint runs in bash")

SERVICE, OTHER = "picoquic_client", "picoquic_server"
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
PHASES = ("pre-run", "nested", "main", "post-run")
STAND_INS = {
    "hostname": "echo 10.0.0.9\n",
    "getent": "exit 2\n",
    "nslookup": "exit 1\n",
    "ping": "exit 1\n",
    "ldd": "exit 0\n",
    "setsid": 'exec "$@"\n',
    # Write each variable that is set to a file of the phase $1.
    "dump": 'phase="$1"\nfor name in $NAMES; do\n'
    '  if [ -n "${!name+set}" ]; then printf %s "${!name}" > "$OUT/$phase.$name"; fi\n'
    "done\n",
}


@pytest.fixture(autouse=True)
def isolated_host(tmp_path, monkeypatch):
    """Keep the user-level state under tmp_path and Docker unreachable."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-panther-test.sock")


class Service(SimpleNamespace):
    """A stand-in service manager, which prints as its name, as a real one."""

    def __repr__(self):
        """Return the service's name."""
        return f"<{self.service_name}>"


def manager_of(name, environments, run_environment=None):
    """Return a stand-in service manager whose programs write down variables."""
    return Service(
        service_name=name,
        implementation_name="picoquic",
        docker_image_tag="picoquic-rfc9000:latest",
        environments=environments,
        volumes=[],
        is_tester=lambda: False,
        service_config_to_test=SimpleNamespace(
            ports=[], generate_new_certificates=False, secondary_endpoints={}
        ),
        run_cmd={
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "pre_run_cmds": ["dump pre-run", "bash -c 'dump nested'"],
            "post_run_cmds": ["dump post-run"],
            "run_cmd": {
                "working_dir": "",
                "command_binary": "dump",
                "command_args": "main",
                "timeout": None,
                "environment": dict(run_environment or {}),
            },
        },
    )


def compose_reads(value, variables):
    """Return a compose file's value as Docker Compose reads it.

    Args:
        value: The value as the file holds it.
        variables: The environment of the docker compose command.

    Raises:
        ValueError: Docker Compose refuses the file, for a ``${`` it cannot
            read or a ``:?`` or ``?`` whose name has no value.
    """
    read, at = "", 0
    while at < len(value):
        found = re.compile(r"\$(?:(\$)|(\{?)([A-Za-z_][A-Za-z0-9_]*))").match(value, at)
        if not found:
            if value.startswith("${", at):
                raise ValueError(f"Docker Compose refuses {value}")
            read, at = read + value[at], at + 1
            continue
        at = found.end()
        if found[1]:
            read += "$"
            continue
        known = variables.get(found[3])
        if not found[2]:
            read += known or ""
            continue
        end, depth = at, 1
        while depth and end < len(value):
            depth += {"{": 1, "}": -1}.get(value[end], 0)
            end += 1
        rest = re.fullmatch(r"(?:(:?)([-+?])(.*))?\}", value[at:end])
        if depth or not rest:
            raise ValueError(f"Docker Compose refuses {value}")
        at = end
        given = known if rest[1] else known is not None
        if rest[2] == "+":
            read += compose_reads(rest[3], variables) if given else ""
        elif rest[2] == "-" and not given:
            read += compose_reads(rest[3], variables)
        elif rest[2] == "?" and not given:
            said = compose_reads(rest[3], variables)
            raise ValueError(f"Docker Compose stops: {said}")
        else:
            read += known or ""
    return read


@contextmanager
def lines_of(logger):
    """Give the list that takes each (level, message) the logger writes."""
    lines = []
    handler = logging.Handler(logging.DEBUG)
    handler.emit = lambda record: lines.append((record.levelname, record.getMessage()))
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield lines
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)


class Run:
    """One rendered and launched test, with what one service's programs see."""

    def __init__(self, tmp_path, services, image=None, running=SERVICE):
        """Render the files and record the launch.

        Args:
            tmp_path: The folder of the run.
            services: The service managers, in the test's order.
            image: The variables the image of the service that runs sets.
            running: The name of the service whose programs run.
        """
        self.tmp_path = tmp_path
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
        env.services_managers = services
        env.initialize(None, out, events, None)
        env.execute_docker_command = MagicMock()
        env.execute_with_logging = MagicMock()
        with lines_of(env.logger) as self.lines:
            with patch("panther.core.docker_builder.DockerBuilder") as builder:
                builder.get_instance.return_value.get_target_platform.return_value = (
                    "linux/amd64"
                )
                env.generate_environment_services(
                    paths={"output_dir": str(out), "log_dir": str(out / "logs")},
                    timestamp="run_timestamp",
                )
            env.lifecycle_manager.launch_services()
        self.env = env
        self.up = env.execute_with_logging.call_args.kwargs["env"]
        self.compose_text = Path(env.services_network_config_file_path).read_text()
        self.script = (out / f"entrypoint_{running}.sh").read_text()
        services_written = yaml.safe_load(self.compose_text)["services"]
        self.written = services_written[running]["environment"]
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name, body in STAND_INS.items():
            (bin_dir / name).write_text("#!/bin/bash\n" + body)
            (bin_dir / name).chmod(0o755)
        self.image = {"PATH": f"{bin_dir}:{SYSTEM_PATH}", **(image or {})}
        self.container = {
            **self.image,
            **{name: compose_reads(v, self.up) for name, v in self.written.items()},
        }

    def programs_see(self, *names, folder="written"):
        """Run the whole entrypoint and return the variables of each phase.

        Args:
            names: The variables to look at.
            folder: Where the programs write them, a new folder of the run.

        Returns:
            The variables every phase sees alike; one that is unset is left out.
        """
        out, app = self.tmp_path / folder, self.tmp_path / "container"
        out.mkdir()
        (app / "logs").mkdir(parents=True, exist_ok=True)
        script = self.tmp_path / "entrypoint.sh"
        script.write_text(self.script.replace("/app", str(app)))
        self.result = subprocess.run(
            [BASH, str(script)],
            capture_output=True,
            text=True,
            cwd=self.tmp_path,
            env={
                **self.container,
                "HOME": str(self.tmp_path),
                "OUT": str(out),
                "NAMES": " ".join(names),
                "LC_ALL": "C",
            },
            timeout=60,
            check=False,
        )
        said = self.result.stdout + self.result.stderr
        assert self.result.returncode == 0, said
        seen = {phase: {} for phase in PHASES}
        for path in out.iterdir():
            phase, name = path.name.split(".")
            seen[phase][name] = path.read_text()
        assert seen["nested"] == seen["pre-run"], said
        assert seen["post-run"] == seen["main"], said
        self.before_the_run = seen["pre-run"]
        return seen["main"]


def run_of(tmp_path, environments, *others, image=None, run_environment=None):
    """Return the run of a service with these variables beside other services."""
    services = [manager_of(SERVICE, environments, run_environment)]
    services += [
        manager_of(f"{OTHER}{at or ''}", other) for at, other in enumerate(others)
    ]
    return Run(tmp_path, services, image)


@needs_bash
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$P:/mine", "/image:/mine"),
        ("${P}:/mine", "/image:/mine"),
        ("/mine:$P", "/mine:/image"),
        ("$P:/mine:$P", "/image:/mine:/image"),
        ("${P:-none}:/mine", "/image:/mine"),
        ("${P:+$P:}/mine", "/image:/mine"),
        ("$$P=$P a 'b' \"c\" \\d;\ne", "$P=/image a 'b' \"c\" \\d;\ne"),
        ("$(printf %s $P):/mine", "/image:/mine"),
    ],
)
def test_a_variable_that_names_itself_adds_to_the_images_value_once(
    tmp_path, monkeypatch, value, expected
):
    monkeypatch.setenv("P", "/host")
    run = run_of(tmp_path, {"P": value}, {"P": "/theirs"}, image={"P": "/image"})

    assert run.programs_see("P") == {"P": expected}
    assert run.before_the_run == {"P": expected}
    assert run.container["P"] == "/image"


@needs_bash
@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ({}, {"A": ":/mine", "B": "unset", "C": "blank"}),
        (dict.fromkeys("ABC", ""), {"A": ":/mine", "B": "", "C": "blank"}),
        (dict.fromkeys("ABC", "x"), {"A": "x:/mine", "B": "x", "C": "x"}),
    ],
    ids=["unset", "empty", "set"],
)
def test_an_image_without_a_value_differs_from_an_empty_one(tmp_path, image, expected):
    environments = {"A": "$A:/mine", "B": "${B-unset}", "C": "${C:-blank}"}

    run = run_of(tmp_path, environments, image=image)

    assert run.programs_see("A", "B", "C") == expected


@needs_bash
def test_a_service_can_add_to_path_and_docker_is_still_found(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/host/bin:" + os.environ["PATH"])
    run = run_of(tmp_path, {"PATH": "$PATH:/my/tools"})

    assert run.programs_see("PATH") == {"PATH": run.image["PATH"] + ":/my/tools"}
    assert run.up["PATH"] == os.environ["PATH"]


@pytest.mark.parametrize(
    ("environments", "expected"),
    [
        ({"PATH": "/custom/bin:/usr/bin"}, "/custom/bin:/usr/bin"),
        ({"PATH": "$TOOLS:/usr/bin", "TOOLS": "/tools"}, "/tools:/usr/bin"),
        ({"PATH": "$PATH:/my/tools"}, None),
        ({"PATH": "${PATH}"}, None),
        ({"PATH": "$TOOLS:/x", "TOOLS": "$PATH:/tools"}, None),
    ],
    ids=["whole", "names-another", "adds", "itself", "leads-back"],
)
def test_docker_is_looked_up_in_a_whole_path_or_the_hosts(
    tmp_path, environments, expected
):
    run = run_of(tmp_path, environments)

    assert run.up["PATH"] == (expected or os.environ["PATH"])


def test_a_path_that_adds_leaves_another_services_whole_path(tmp_path):
    run = run_of(tmp_path, {"PATH": "/whole"}, {"PATH": "$PATH:/my/tools"})

    assert run.up["PATH"] == "/whole"


@needs_bash
def test_a_restarted_container_adds_the_part_once_again(tmp_path):
    run = run_of(tmp_path, {"P": "$P:/mine"}, image={"P": "/image"})

    first = run.programs_see("P")

    assert run.programs_see("P", folder="again") == first == {"P": "/image:/mine"}


@needs_bash
@pytest.mark.parametrize(
    ("run_value", "expected"),
    [("$P:/mine", "/image:/mine"), ("$P:/run", "/image:/mine:/run"), ("/x", "/x")],
    ids=["the-same-text", "another-part", "a-value-of-its-own"],
)
def test_the_run_commands_own_environment_adds_to_the_services(
    tmp_path, run_value, expected
):
    run = run_of(
        tmp_path,
        {"P": "$P:/mine"},
        image={"P": "/image"},
        run_environment={"P": run_value},
    )

    assert run.programs_see("P") == {"P": expected}
    assert run.before_the_run == {"P": "/image:/mine"}


@needs_bash
def test_the_run_command_adds_to_a_variable_the_entrypoint_does_not_export(tmp_path):
    name = "SSLKEYLOGFILE"
    value = {name: f"${name}.x"}
    run = run_of(tmp_path, value, run_environment=value)

    seen = run.programs_see(name)[name]

    assert seen.endswith("/logs/artifacts/sslkeylogfile.txt.x")


@needs_bash
def test_the_run_commands_own_chain_can_be_written_backwards(tmp_path):
    run = run_of(tmp_path, {}, run_environment={"A": "$B/a", "B": "mine"})

    assert run.programs_see("A", "B") == {"A": "mine/a", "B": "mine"}


CHAIN = {"A": "$B/a", "B": "${C}/b", "D": "${C:-x}$$C", "C": "mine"}


@needs_bash
@pytest.mark.parametrize("own", [CHAIN, dict(reversed(CHAIN.items()))])
@pytest.mark.parametrize("theirs", [{"C": "theirs"}, {"B": "theirs", "A": "theirs"}])
@pytest.mark.parametrize("listed", ["before", "after"])
def test_a_chain_takes_the_services_own_values(
    tmp_path, monkeypatch, own, theirs, listed
):
    monkeypatch.setenv("C", "host")
    services = [manager_of(SERVICE, dict(own)), manager_of(OTHER, theirs)]
    run = Run(tmp_path, services[::-1] if listed == "before" else services)

    seen = run.programs_see(*own)

    names = re.findall(r"container_name: (\S+)", run.compose_text)
    assert names.index(OTHER) == (0 if listed == "before" else 1)

    assert seen == {"A": "mine/b/a", "B": "mine/b", "C": "mine", "D": "mine$C"}
    assert "theirs" not in str({name: run.container.get(name) for name in own})


@needs_bash
def test_a_longer_chain_is_exported_from_its_end(tmp_path):
    own = {"A": "$B/a", "B": "$C/b", "C": "$D/c", "D": "mine"}
    run = run_of(tmp_path, own, {"D": "theirs"})

    seen = run.programs_see(*own)

    assert seen == {"A": "mine/c/b/a", "B": "mine/c/b", "C": "mine/c", "D": "mine"}


@needs_bash
def test_a_name_only_the_other_service_sets_is_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("DB_PASSWORD", "host-canary")
    run = run_of(
        tmp_path, {"DSN": "pg://$DB_PASSWORD@h"}, {"DB_PASSWORD": "tester-canary"}
    )

    assert run.programs_see("DSN", "DB_PASSWORD") == {"DSN": "pg://@h"}
    assert "canary" not in str(run.container)


@needs_bash
def test_a_name_only_the_image_sets_keeps_the_images_value(tmp_path, monkeypatch):
    monkeypatch.setenv("LANGUAGE", "host")
    run = run_of(tmp_path, {"X": "$LANGUAGE/x"}, image={"LANGUAGE": "image"})

    assert run.programs_see("X") == {"X": "image/x"}


@needs_bash
def test_a_circle_of_names_ends(tmp_path):
    # The first of the circle reads the image's value of the second. X, listed
    # before them, is worked out after them.
    environments = {"X": "$A", "A": "$B:/a", "B": "$A:/b"}
    run = run_of(tmp_path, environments, image={"A": "/ia", "B": "/ib"})

    assert run.programs_see("X", "A", "B") == {
        "X": "/ib:/a",
        "A": "/ib:/a",
        "B": "/ib:/a:/b",
    }


@needs_bash
def test_the_ivy_testers_paths_start_from_its_images(tmp_path):
    run = run_of(
        tmp_path,
        {
            "SOURCE_DIR": "/opt/",
            "IVY_DIR": "$SOURCE_DIR/panther_ivy",
            "PYTHONPATH": "$PYTHONPATH:/opt/aioquic/src/",
            "LD_LIBRARY_PATH": "$LD_LIBRARY_PATH:$IVY_DIR/lib",
        },
        {"ROLE": "server"},
        image={"PYTHONPATH": "/opt/panther_ivy"},
    )

    assert run.programs_see("PYTHONPATH", "LD_LIBRARY_PATH") == {
        "PYTHONPATH": "/opt/panther_ivy:/opt/aioquic/src/",
        "LD_LIBRARY_PATH": ":/opt//panther_ivy/lib",
    }


def test_the_compose_file_leaves_out_only_what_docker_compose_cannot_work_out(tmp_path):
    environments = {
        "PLAIN": "plain",
        "SELF": "$SELF:/mine",
        "LEADS": "$TO_SELF",
        "TO_SELF": "$SELF/x",
        "ALONE": "$PLAIN/$NOWHERE",
        "SHARED": "$SAME",
        "SAME": "same",
        "SPLIT": "$SHARED/$MINE",
        "MINE": "mine",
        "my.key": "$MINE",
        "my.other": "$PLAIN",
        "OUTPUT_DIR": "/out",
        "OUT_FILE": "$OUTPUT_DIR/f",
        "GID": "7",
        "GROUP": "$GID",
    }
    run = run_of(tmp_path, environments, {"SAME": "same", "MINE": "theirs"})

    kept = {name: run.written.get(name) for name in environments}

    left_out = ("SELF", "LEADS", "TO_SELF", "SPLIT", "OUT_FILE", "GROUP")
    worked_out = {"my.key": "mine", "my.other": "plain", "GID": "${GID}"}
    assert kept == environments | dict.fromkeys(left_out) | worked_out


def test_only_a_needed_variable_moves_before_the_one_that_needs_it(tmp_path):
    environments = {"B": "b", "A": "$B", "Z": "$Y", "M": "m", "Y": "$M", "K": "k"}

    script = run_of(tmp_path, environments).script

    exports = re.findall(r'^  export (\w+)="', script, re.M)
    assert exports == ["B", "A", "M", "Y", "Z", "K"]


def test_the_executor_knows_the_names_that_are_a_part_of_a_secret(tmp_path):
    # Docker Compose warns that no variable er2 is set
    run = run_of(
        tmp_path, {"DB_PASSWORD": "hunt$er2", "A": "$HOST"}, {"API_TOKEN": "a$b"}
    )

    assert run.env.cut_from_secrets == {"er2", "b"}


@needs_bash
def test_a_secret_in_a_worked_out_value_stays_masked(tmp_path):
    run = run_of(
        tmp_path,
        {
            "ACCESS_TOKEN": "$ACCESS_TOKEN-$DB_PASSWORD",
            "DSN": "pg://$DB_PASSWORD@$NOWHERE",
            "DB_PASSWORD": "planted-canary",
        },
        {"DB_PASSWORD": "other-canary", "LOGIN": "$DB_PASSWORD", "PLAIN": "v"},
        image={"ACCESS_TOKEN": "image-canary"},
        run_environment={"RUN": "$DSN"},
    )

    seen = run.programs_see("ACCESS_TOKEN", "DSN")

    assert seen["ACCESS_TOKEN"] == "image-canary-planted-canary"
    assert seen["DSN"] == "pg://planted-canary@"
    assert [line for line in run.lines if "canary" in line[1]] == []
    inspected = json.dumps([f"{name}={v}" for name, v in run.container.items()])
    assert "canary" in inspected
    assert "canary" not in mask_json_strings(inspected)
    # The copies of what docker prints are told which variables take in a secret
    assert run.env.secret_bearing == {"ACCESS_TOKEN", "DSN", "LOGIN", "RUN"}
    assert run.env.output_manager.secret_bearing == run.env.secret_bearing
    dumps = list((tmp_path / "container" / "logs").rglob("cmd-*-env.env"))
    assert dumps
    for dump in dumps:
        lines = dump.read_text().splitlines()
        assert "DSN=<REDACTED>" in lines
        assert [line for line in lines if "canary" in line] == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$MINE", "mine"),
        ("a${MINE}b$MINE", "amineb" + "mine"),
        ("$FAR/x", "mine/b\\1/x"),
        ("${MINE:-x}${MINE-x}", "minemine"),
        ("${BLANK:-x}|${BLANK-x}", "x|"),
        ("${THEIRS:-x}${THEIRS-y}$THEIRS", "xy"),
        ("${THEIRS:-$MINE}", "mine"),
        ("$$MINE $$$MINE $MINES $", "$MINE $mine  $"),
        ("$MINE\n", "mine\n"),
        ("$MINE$NOBODY", "minehost"),
    ],
)
def test_a_name_no_shell_can_export_takes_the_services_own_values(
    tmp_path, monkeypatch, value, expected
):
    monkeypatch.setenv("BLANK", "host")
    monkeypatch.setenv("NOBODY", "host")
    run = run_of(
        tmp_path,
        {"my.key": value, "FAR": "$NEAR\\1", "NEAR": "$MINE/b", "MINE": "mine"}
        | {"BLANK": ""},
        dict.fromkeys(("MINE", "NEAR", "FAR", "BLANK", "THEIRS"), "theirs"),
    )

    assert run.container["my.key"] == expected


@pytest.mark.parametrize("beside", [True, False], ids=["beside-another", "alone"])
@pytest.mark.parametrize(
    ("value", "own", "expected"),
    [
        ("${HOST}_x", {"HOST": "$NAME", "NAME": "n1"}, "n1_x"),
        ("${DIR}lib", {"DIR": "$SRC", "SRC": "/opt/"}, "/opt/lib"),
        ("${M}$B", {"M": "5$", "B": "bee"}, "5$bee"),
        ("${M}{B}", {"M": "5$$", "B": "bee"}, "5${B}"),
        ("$M", {"M": "a$$b$$$$B", "B": "bee"}, "a$b$$B"),
        ("${M:-x}|${M-x}", {"M": "$E", "E": ""}, "x|"),
        ("${M:+x}${M+y}${M?z}", {"M": "m"}, "xym"),
        ("${E:+x}|${E+y}|${THEIRS+z}", {"E": ""}, "|y|"),
        ("${THEIRS:-<${M}{a}>}", {"M": "m"}, "<m{a}>"),
        ("$M", {"M": "${N:-<${B}>}", "B": "bee"}, "<bee>"),
        ("$M", {"M": "$THEIRS/m"}, "/m"),
        ("$P|${P}x", {"P": "$P:/m"}, ":/m|:/mx"),
        ("${P:-x}|${P-x}", {"P": "$P"}, "x|"),
        ("$A $B", {"A": "$B:/a", "B": "$A:/b"}, ":/a :/a:/b"),
        ("$OUTPUT_DIR", {"OUTPUT_DIR": "/mine"}, "/mine"),
        ("${E:-$}B", {"E": "", "B": "bee"}, "$B"),
        ("${E:-a$}{B}$", {"E": "", "B": "bee"}, "a${B}$"),
        ("${NOHOST:-$}B", {"B": "bee"}, "$B"),
        ("${NOHOST:-$P}", {"P": "$P:/m"}, ":/m"),
        ("${NOHOST:-$M}", {"M": "$NOHOST/m"}, "/m"),
        ("${NOHOST:-$M}", {"M": "a$$b"}, "a$b"),
        ("${PATH:?need}|${NOHOST:-${PATH?need}}", {"PATH": "$PATH"}, "|"),
    ],
)
def test_a_name_no_shell_can_export_reads_nothing_of_another_service(
    tmp_path, value, own, expected, beside
):
    theirs = dict.fromkeys([*own, "THEIRS"], "theirs")

    run = run_of(tmp_path, {"my.key": value, **own}, *[theirs][:beside])

    assert run.container["my.key"] == expected


@pytest.mark.parametrize("beside", [True, False], ids=["beside-another", "alone"])
@pytest.mark.parametrize(
    ("value", "own"),
    [
        ("${M%/*} $M", {"M": "a/b"}),
        ("${$M}", {"M": "B", "B": "bee"}),
        ("${B$M}", {"M": ":-x", "B": "bee"}),
        ("${B:-$M", {"M": "}", "B": "bee"}),
    ],
)
def test_a_brace_docker_compose_refuses_stays_refused(tmp_path, value, own, beside):
    theirs = dict.fromkeys(own, "theirs")

    with pytest.raises(ValueError, match="refuses"):
        run_of(tmp_path, {"my.key": value, **own}, *[theirs][:beside])


@pytest.mark.parametrize("beside", [True, False], ids=["beside-the-same", "alone"])
@pytest.mark.parametrize("host", [None, "/host"], ids=["no-host-value", "host-value"])
@pytest.mark.parametrize("value", ["a}b", "a{b", '{"a":1}', "a\nb"])
@pytest.mark.parametrize("own", [{"M": ""}, {"M": "${N}", "N": ""}], ids=["M", "M-N"])
def test_a_brace_or_line_break_reaches_the_default_of_a_host_name(
    tmp_path, monkeypatch, own, value, host, beside
):
    if host:
        monkeypatch.setenv("NOHOST", host)
    environments = {name: text or value for name, text in own.items()}
    theirs = {"M": environments["M"]}
    environments |= {"my.key": "<${NOHOST:-${E:-$M}}>", "E": ""}

    run = run_of(tmp_path, environments, *[theirs][:beside])

    assert run.container["my.key"] == f"<{host or value}>"


@pytest.mark.parametrize("value", ["a$$}b", "$M}", "$NOWHERE{\n"])
@pytest.mark.parametrize("host", [None, "/host"], ids=["no-host-value", "host-value"])
def test_a_brace_beside_a_dollar_leaves_the_file_readable(
    tmp_path, monkeypatch, value, host
):
    # Docker Compose reads such a value with its dollars as they are written.
    if host:
        monkeypatch.setenv("NOHOST", host)

    run = run_of(tmp_path, {"my.key": "${NOHOST:-$M}", "M": value}, {"X": "x"})

    assert run.container["my.key"] == (host or value)


@pytest.mark.parametrize(
    ("value", "own"),
    [
        ("${E:?need $M}", {"E": ""}),
        ("${E:?need $M}", {"E": "$F", "F": ""}),
        ("${NOHOST?need $M}", {}),
        ("${NOHOST:-${E:?need $M}}", {"E": ""}),
    ],
    ids=["empty", "leads-to-an-empty-one", "missing", "in-a-default"],
)
def test_docker_compose_still_stops_for_a_required_name(tmp_path, value, own):
    with pytest.raises(ValueError, match="stops: need a}b"):
        run_of(tmp_path, {"my.key": value, "M": "a}b", **own})


def test_a_required_name_that_has_a_value_is_put_in(tmp_path):
    environments = {"my.key": "${E?need}|${M:?need}", "E": "", "M": "m"}

    run = run_of(tmp_path, environments, {"E": "theirs", "M": "theirs"})

    assert run.container["my.key"] == "|m"


def test_a_name_no_shell_can_export_reads_what_panther_sets(tmp_path):
    run = run_of(tmp_path, {"my.key": "$OUTPUT_DIR/x"}, {"OUTPUT_DIR": "/theirs"})

    assert run.container["my.key"] == f"{tmp_path / 'out'}/x"


def lifecycle_manager_of(*services):
    """Return the lifecycle manager of some services."""
    return DockerComposeLifecycleManager(
        services_managers=list(services),
        network_name="panther-test",
        config_file_path=Path("docker-compose.yml"),
        output_dir=Path("outputs"),
        timeout=1,
    )


def adapting(**attributes):
    """Return a service that adapts a path and adds a variable."""

    def adapt(variables, use_system_models):
        variables["MODEL"] = variables.get("MODEL", "none") + "/adapted"
        variables["MODE"] = str(use_system_models)

    return SimpleNamespace(
        service_name=SERVICE, adapt_environment_paths=adapt, **attributes
    )


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        ({"environments": {"MODEL": "m"}}, {"MODEL": "m/adapted", "MODE": "False"}),
        ({"environments": {}}, {"MODEL": "none/adapted", "MODE": "False"}),
        ({"environments": None}, {"MODEL": "none/adapted", "MODE": "False"}),
        ({}, {"MODEL": "none/adapted", "MODE": "False"}),
        (
            {"environments": {"MODEL": "apt_protocols"}},
            {"MODEL": "apt_protocols/adapted", "MODE": "True"},
        ),
    ],
    ids=["set", "empty", "none", "missing", "system-models"],
)
def test_the_adapted_variables_are_written_back(attributes, expected):
    service = adapting(**attributes)
    manager = lifecycle_manager_of(service)

    with lines_of(manager.logger) as lines:
        found = manager.collect_service_environment_variables({}, service, SERVICE)

    assert found == expected
    assert service.environments == expected
    assert lines
    assert [line for line in lines if line[0] == "WARNING"] == []


def test_the_adapted_variables_stay_in_the_services_own_mapping():
    environments = {"MODEL": "m"}
    service = adapting(environments=environments)

    lifecycle_manager_of(service).extract_service_environment_variables()

    assert service.environments is environments


def test_an_adaptation_that_fails_changes_nothing():
    def fail(variables, use_system_models):
        variables["MODEL"] = "half"
        raise ValueError("no such model")

    service = SimpleNamespace(
        service_name=SERVICE, environments={"MODEL": "m"}, adapt_environment_paths=fail
    )
    manager = lifecycle_manager_of(service)

    with lines_of(manager.logger) as lines:
        found = manager.collect_service_environment_variables({}, service, SERVICE)

    assert found == service.environments == {"MODEL": "m"}
    warnings = [message for level, message in lines if level == "WARNING"]
    assert len(warnings) == 1 and "no such model" in warnings[0]


@pytest.mark.parametrize("environments", [{}, None])
def test_variables_of_another_attribute_are_not_read(environments):
    older = {"OLD": "apt_protocols"}
    service = adapting(environments=environments, environment_variables=older)
    plain = SimpleNamespace(
        service_name=OTHER, environments=environments, environment_variables=older
    )

    found = lifecycle_manager_of(service, plain).extract_service_environment_variables()

    assert "OLD" not in found
    assert found["MODE"] == "False"
    assert older == {"OLD": "apt_protocols"}
