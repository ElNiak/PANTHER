"""The Localhost Dockerfile copies Ivy's Python only for formal-verification testers.

The template asks each service manager whether it is a formal-verification tester,
instead of looking for "ivy" in the service's YAML key.
"""

import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape

from panther.plugins.environments.network_environment import (
    localhost_single_container as localhost_package,
)
from panther.plugins.environments.network_environment.tester_build_sources import (
    tester_build_sources,
)
from panther.plugins.services.iut.quic.picoquic.picoquic import PicoquicServiceManager
from panther.plugins.services.testers.tester_service_manager_mixin import (
    TesterServiceManagerMixin,
)

TEMPLATES_DIR = Path(localhost_package.__file__).resolve().parent / "templates"
FORMAL_CHECK = "is_formal_verification_tester"
PYTHON_COPY = (
    "COPY --from={name}_stage /usr/local/lib/python3.10 /usr/local/lib/python3.10"
)
OPT_COPY = "COPY --from={name}_stage /opt /opt"
OPT_COPY_PER_SERVICE = "COPY --from={name}_stage /opt /opt/{name}"
LOADER_COPY = "COPY --from={name}_stage /etc/ld.so.conf.d /etc/ld.so.conf.d"


class _ManagerStub:
    """The attributes of a service manager that the Dockerfile template reads."""

    def __init__(self, service_name, implementation_name):
        self.service_name = service_name
        self.implementation_name = implementation_name
        self.docker_image_tag = f"{service_name}-image:latest"
        self.service_config_to_test = SimpleNamespace(ports=[])
        self.role = SimpleNamespace(name="client")
        self.environments = {}
        self.run_cmd = {
            "run_cmd": {"working_dir": "/opt"},
            "pre_compile_cmds": [],
            "compile_cmds": [],
            "post_compile_cmds": [],
            "post_run_cmds": [],
        }


class _TesterStub(_ManagerStub):
    """A tester manager stub that carries the tester mixin's own check."""

    is_formal_verification_tester = (
        TesterServiceManagerMixin.is_formal_verification_tester
    )


class _TesterSayingYes(_TesterStub):
    """A tester whose own check says yes, although its name holds neither word."""

    def is_formal_verification_tester(self):
        return True


class _TesterSayingNo(_TesterStub):
    """A tester whose own check says no, although its name holds "ivy"."""

    def is_formal_verification_tester(self):
        return False


class _IutStub(_ManagerStub):
    """An IUT manager stub: like every IUT manager, it has no formal-tester check."""


def _render(*managers_and_types):
    """Render the Dockerfile the way the Localhost environment renders it."""
    jinja_env = Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        autoescape=select_autoescape(["html", "xml", "yml", "yaml"]),
        enable_async=False,
        auto_reload=False,
        cache_size=0,
    )
    jinja_env.globals["tester_build_sources"] = tester_build_sources
    managers = [manager for manager, _ in managers_and_types]
    test_config = SimpleNamespace(
        services={
            manager.service_name: SimpleNamespace(
                implementation=SimpleNamespace(type=SimpleNamespace(name=kind))
            )
            for manager, kind in managers_and_types
        }
    )
    rendered = jinja_env.get_template("Dockerfile.experience.jinja").render(
        services=managers,
        test_config=test_config,
        paths={},
        timestamp="t",
        additional_param={
            "base_image": "base:latest",
            "services": managers,
            "service_images": {},
        },
        structured_commands=None,
    )
    return rendered.splitlines()


def test_the_iut_stub_matches_real_iut_managers_and_the_tester_stub_the_mixin():
    assert hasattr(TesterServiceManagerMixin, FORMAL_CHECK)
    assert hasattr(_TesterStub, FORMAL_CHECK)
    assert not hasattr(PicoquicServiceManager, FORMAL_CHECK)
    assert not hasattr(_IutStub, FORMAL_CHECK)


def test_an_ivy_tester_whose_key_lacks_ivy_gets_the_python_copy():
    tester = _TesterStub("formal_client", "panther_ivy")
    server = _IutStub("picoquic_server", "picoquic")

    lines = _render((server, "iut"), (tester, "testers"))

    assert PYTHON_COPY.format(name="formal_client") in lines
    assert OPT_COPY.format(name="formal_client") in lines
    assert OPT_COPY_PER_SERVICE.format(name="formal_client") not in lines
    assert PYTHON_COPY.format(name="picoquic_server") not in lines
    assert OPT_COPY_PER_SERVICE.format(name="picoquic_server") in lines


def test_a_tester_that_is_not_a_formal_verifier_gets_no_python_copy():
    # Being a tester is not enough: the template must call the check, whose answer
    # here is False, rather than test that it exists or look at the service's type.
    tester = _TesterStub("other_tester", "tlsfuzzer")
    server = _IutStub("picoquic_server", "picoquic")
    assert tester.is_formal_verification_tester() is False

    lines = _render((server, "iut"), (tester, "testers"))

    assert PYTHON_COPY.format(name="other_tester") not in lines
    assert OPT_COPY.format(name="other_tester") not in lines
    assert OPT_COPY_PER_SERVICE.format(name="other_tester") in lines


def test_the_copy_follows_the_testers_own_answer_rather_than_its_name():
    # The stubs above answer as the mixin's name test does, so they cannot tell a
    # call to the check from a copy of that name test inlined in the template.
    # These two testers answer against their names.
    says_yes = _TesterSayingYes("yes_tester", "tlsfuzzer")
    says_no = _TesterSayingNo("no_tester", "panther_ivy")
    server = _IutStub("picoquic_server", "picoquic")

    lines = _render((server, "iut"), (says_yes, "testers"), (says_no, "testers"))

    assert PYTHON_COPY.format(name="yes_tester") in lines
    assert OPT_COPY.format(name="yes_tester") in lines
    assert OPT_COPY_PER_SERVICE.format(name="yes_tester") not in lines
    assert PYTHON_COPY.format(name="no_tester") not in lines
    assert OPT_COPY.format(name="no_tester") not in lines
    assert OPT_COPY_PER_SERVICE.format(name="no_tester") in lines


def test_an_iut_whose_key_contains_ivy_gets_no_python_copy():
    server = _IutStub("ivy_like_server", "picoquic")
    client = _IutStub("quinn_client", "quinn")

    lines = _render((server, "iut"), (client, "iut"))

    assert PYTHON_COPY.format(name="ivy_like_server") not in lines
    assert OPT_COPY.format(name="ivy_like_server") not in lines
    assert OPT_COPY_PER_SERVICE.format(name="ivy_like_server") in lines


def test_a_plain_iut_pair_gets_no_python_copy():
    server = _IutStub("picoquic_server", "picoquic")
    client = _IutStub("quinn_client", "quinn")

    lines = _render((server, "iut"), (client, "iut"))

    assert not any("/usr/local/lib/python3.10" in line for line in lines)
    assert OPT_COPY_PER_SERVICE.format(name="picoquic_server") in lines
    assert OPT_COPY_PER_SERVICE.format(name="quinn_client") in lines


def _final_stage(lines):
    """Return the lines of the last stage, which alone make the test's image."""
    last = max(number for number, line in enumerate(lines) if line.startswith("FROM "))
    return lines[last:]


@pytest.mark.parametrize("tester_first", [True, False])
@pytest.mark.parametrize("folder", ["opt/panther_ivy/ivy/lib", "opt/panther_ivy/lib"])
def test_the_final_image_finds_the_testers_z3_where_the_testers_image_does(
    tmp_path, folder, tester_first
):
    """The program is linked to libz3, which only the tester's image was told of.

    Pip's Z3 and the one built from source lie in different folders, and the tester's
    image names its own in the dynamic loader's configuration. For pip's, PANTHER
    sets no LD_LIBRARY_PATH, and the path in the program is one of the tester's image.
    """
    image, final = tmp_path / "image", tmp_path / "final"
    for path, text in {
        f"{folder}/libz3.so.4.13": "z3",
        "etc/ld.so.conf.d/panther-z3.conf": f"/{folder}\n",
        "usr/local/lib/python3.10/a.py": "",
        "app/logs/compile/ivy_compile.log": "",
    }.items():
        (image / path).parent.mkdir(parents=True, exist_ok=True)
        (image / path).write_text(text)
    (final / "etc/ld.so.conf.d").mkdir(parents=True)
    (final / "etc/ld.so.conf.d/libc.conf").write_text("/usr/local/lib\n")
    pair = [
        (_IutStub("picoquic_server", "picoquic"), "iut"),
        (_TesterStub("ivy_client", "panther_ivy"), "testers"),
    ]

    lines = _final_stage(_render(*(reversed(pair) if tester_first else pair)))

    copies = [
        (number, *found.groups())
        for number, line in enumerate(lines)
        if (found := re.fullmatch(r"COPY --from=ivy_client_stage (\S+) (\S+)", line))
    ]
    for _, source, target in copies:
        shutil.copytree(image / source[1:], final / target[1:], dirs_exist_ok=True)
    configured = final / "etc/ld.so.conf.d"
    named = [path.read_text().strip() for path in configured.glob("*.conf")]
    assert sorted(named) == sorted(["/usr/local/lib", f"/{folder}"])
    assert (final / folder / "libz3.so.4.13").is_file()
    # The loader reads its cache, which holds what was there when ldconfig last ran.
    # Only root can write the cache
    (refresh,) = [number for number, line in enumerate(lines) if "ldconfig" in line]
    assert lines[refresh] == "RUN ldconfig"
    assert refresh > max(
        number for number, _, target in copies if target.startswith(("/opt", "/etc"))
    )
    users = [line for line in lines[:refresh] if line.startswith("USER ")]
    assert users[-1:] == ["USER root"]


@pytest.mark.parametrize("tester_first", [True, False])
def test_only_a_formal_testers_libraries_are_made_known_to_the_loader(tester_first):
    """An implementation's folder moves to /opt/<service>: its paths would not hold."""
    others = [
        (_IutStub("picoquic_server", "picoquic"), "iut"),
        (_TesterStub("other_tester", "tlsfuzzer"), "testers"),
    ]
    tester = [(_TesterStub("formal_client", "panther_ivy"), "testers")]

    without = _render(*others)
    lines = _render(*(tester + others if tester_first else others + tester))

    assert not any("ld.so.conf.d" in line or "ldconfig" in line for line in without)
    named = [line for line in lines if "ld.so.conf.d" in line or "ldconfig" in line]
    assert named == [LOADER_COPY.format(name="formal_client"), "RUN ldconfig"]
    assert [line for line in _final_stage(lines) if line in named] == named
