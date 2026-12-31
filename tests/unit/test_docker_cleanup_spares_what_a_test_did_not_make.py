"""The suite's Docker cleanup removes only what is new and recognisably its own.

The root conftest is copied beside a few inner tests, which an inner pytest runs
with a fake ``docker`` package: no test here contacts Docker. The fake keeps one
machine for each ``DOCKER_HOST`` and notes every connection. A person's own
containers and images are on it from the start, under names with "test" (so also
":latest") and "panther". What another program makes while a marked test runs stays
too: it has neither PANTHER's label nor one of these words, whole, in its name.

Nor does a Python file of the suite call ``docker ... prune``, in the forms that
``prunes`` names. It would take what anybody left unused on the machine.
"""

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from panther.core.docker_builder.caching.docker_image_cache import PANTHER_BUILT_LABEL

ROOT = Path(__file__).resolve().parents[2]
CONFTEST = ROOT / "tests" / "conftest.py"

#: The machine's own containers and images, which must survive every test.
OWN_CONTAINERS = {
    "c-own": {"name": "my-test-db", "labels": {}},
    "c-panther": {"name": "panther-notes", "labels": {}},
    "c-stopped": {"name": "old-test-db", "labels": {}, "stopped": True},
}
OWN_IMAGES = {
    "i-own": {"tags": ["postgres:latest"], "labels": {}, "parent": ""},
    "i-layer": {"tags": [], "labels": {PANTHER_BUILT_LABEL: "true"}, "parent": ""},
    "i-panther": {"tags": ["panther-test:latest"], "labels": {}, "parent": "i-layer"},
}

OWN = json.dumps({"containers": OWN_CONTAINERS, "images": OWN_IMAGES})

#: Beside the machines it can note, on ``FAKE_DOCKER_CALLS``, which process lists and
#: which one answers the first ping of a test.
FAKE_DOCKER = f"""\
import atexit
import json
import os
from types import SimpleNamespace

from . import errors

hosts = []
machines = {{}}


def note(what):
    if "FAKE_DOCKER_CALLS" in os.environ:
        with open(os.environ["FAKE_DOCKER_CALLS"], "a") as calls:
            calls.write(f"{{os.getpid()}} {{what}}\\n")


class Machine:
    def __init__(self):
        self.found = json.loads({OWN!r})
        self.listings = 0
        self.pings = 0
        self.api = SimpleNamespace(
            containers=self.list_containers,
            images=self.list_images,
            remove_container=self.remove_container,
            remove_image=self.remove_image,
            tag=self.tag,
        )

    def ping(self):
        self.pings += 1
        note(f"ping {{self.pings}}")
        if os.environ.get("FAKE_DOCKER") == f"ping {{self.pings}} fails":
            raise errors.DockerException("no daemon")

    def _listed(self, kind):
        self.listings += 1
        note(f"listing {{self.listings}}")
        if os.environ.get("FAKE_DOCKER") == f"listing {{self.listings}} fails":
            raise RuntimeError("the listing fails")
        return self.found[kind].items()

    def _removal(self):
        if os.environ.get("FAKE_DOCKER") == "removals fail":
            raise RuntimeError("the removal fails")

    def list_containers(self, all=False):
        return [
            dict(Id=key, Names=["/" + item["name"]], Labels=item["labels"])
            for key, item in self._listed("containers")
            if all or not item.get("stopped")
        ]

    def list_images(self, all=False):
        # Docker gives an image without a label None
        return [
            dict(
                Id=key,
                RepoTags=item["tags"] or ["<none>:<none>"],
                Labels=item["labels"] or None,
            )
            for key, item in self._listed("images")
            # A nameless image is a hidden layer while another one is built on it
            if all or item["tags"] or not self._children(key)
        ]

    def remove_container(self, key, force):
        self._removal()
        del self.found["containers"][key]

    def _children(self, key):
        return [i for i in self.found["images"].values() if i["parent"] == key]

    def remove_image(self, key, force, noprune=False):
        self._removal()
        if self._children(key):
            raise RuntimeError("another image is built on it")
        parent = self.found["images"].pop(key)["parent"]
        # As Docker does without noprune: the untagged parents go too
        while not noprune and parent:
            item = self.found["images"][parent]
            if item["tags"] or self._children(parent):
                break
            del self.found["images"][parent]
            parent = item["parent"]

    def tag(self, key, repository, name):
        if os.environ.get("FAKE_DOCKER") == "tagging fails":
            raise RuntimeError("the tagging fails")
        tag = f"{{repository}}:{{name}}"
        for item in self.found["images"].values():
            if tag in item["tags"]:
                item["tags"].remove(tag)
        self.found["images"][key]["tags"].append(tag)


def from_env():
    host = os.environ.get("DOCKER_HOST", "")
    hosts.append(host)
    return machines.setdefault(host, Machine())


@atexit.register
def write_the_end():
    with open(os.environ["FAKE_DOCKER_REPORT"], "w") as report:
        found = {{host: machine.found for host, machine in machines.items()}}
        json.dump({{"hosts": hosts, "found": found}}, report)
"""

FAKE_ERRORS = """\
class DockerException(Exception):
    pass
"""

MARKED = """\
import docker
import pytest


@pytest.mark.requires_docker
def test_uses_docker(monkeypatch):
    machine = docker.machines[""]
    containers, images = machine.found["containers"], machine.found["images"]

    def image(*tags, parent="", **labels):
        return {"tags": list(tags), "labels": labels, "parent": parent}

"""

A_MARKED_TEST = (
    MARKED
    + """\
    containers["c-new"] = {"name": "panther-server", "labels": {}}
    images["i-new"] = image("made-by-a-test:1")
    # The cleanup must not follow the test to another daemon
    monkeypatch.setenv("DOCKER_HOST", "unix:///other.sock")
    docker.from_env()
"""
)

AN_UNMARKED_TEST = """\
import docker


def test_needs_no_docker():
    docker.machines[""] = docker.Machine()
    docker.machines[""].found["containers"]["c-new"] = {"name": "made-by-a-test"}
"""


def prepare_inner(tmp_path: Path, test: str) -> tuple[list[str], dict[str, str]]:
    """Write an inner test beside a copy of the root conftest and the fake Docker.

    Args:
        tmp_path: The folder of the inner run.
        test: The source of the inner test file, which holds one test.

    Returns:
        The command that runs it, and its environment.
    """
    # Outside tmp_path, pytest would read the repository's own configuration
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers = requires_docker: needs Docker\n", encoding="utf-8"
    )
    (tmp_path / "conftest.py").write_text(
        CONFTEST.read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tmp_path / "test_inner.py").write_text(test, encoding="utf-8")
    package = tmp_path / "docker"
    package.mkdir()
    (package / "__init__.py").write_text(FAKE_DOCKER, encoding="utf-8")
    (package / "errors.py").write_text(FAKE_ERRORS, encoding="utf-8")

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTEST_") and key != "DOCKER_HOST"
    }
    env["PYTHONPATH"] = os.pathsep.join((str(tmp_path), str(ROOT)))
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    # The lock of the marked tests lies there: not the one of a real run
    env["TMPDIR"] = str(tmp_path)
    env["FAKE_DOCKER_REPORT"] = str(tmp_path / "report.json")
    command = [
        *(sys.executable, "-m", "pytest", "--color=no"),
        *("-p", "no:cacheprovider", "-p", "no:xdist", "-p", "no:panther_metrics"),
        str(tmp_path / "test_inner.py"),
    ]
    return command, env


def run_inner(tmp_path: Path, test: str, behaviour: str = "") -> tuple[dict, str]:
    """Run one inner test under a copy of the root conftest and the fake Docker.

    Args:
        tmp_path: The folder of the inner run.
        test: The source of the inner test file, which holds one test.
        behaviour: What the fake does wrong, "" for nothing.

    Returns:
        What the fake noted (``hosts``: the ``DOCKER_HOST`` of each connection;
        ``found``: each machine's containers and images at the end) and the
        output of the inner run.
    """
    command, env = prepare_inner(tmp_path, test)
    done = subprocess.run(
        command,
        cwd=tmp_path,
        env={**env, "FAKE_DOCKER": behaviour},
        capture_output=True,
        text=True,
        timeout=120,
    )
    output = done.stdout + done.stderr
    assert done.returncode == 0, output
    report = (tmp_path / "report.json").read_text(encoding="utf-8")
    return json.loads(report), output


def test_a_marked_test_loses_what_it_made_and_nothing_else(tmp_path):
    """One new container and one new image go; what was there before stays."""
    end, output = run_inner(tmp_path, A_MARKED_TEST)

    assert re.search(r"\b1 passed\b", output), output
    assert end["found"][""] == {"containers": OWN_CONTAINERS, "images": OWN_IMAGES}
    # The marker's check, the cleanup before the test, then the test itself
    assert end["hosts"] == ["", "", "unix:///other.sock"]
    assert "RuntimeWarning" not in output


def test_a_new_object_goes_by_its_label_or_by_its_name(tmp_path):
    """PANTHER's label counts, or a word in the name, but no word in the tag."""
    label = {PANTHER_BUILT_LABEL: "true"}
    test = (
        MARKED
        + f"""\
    containers["c-label"] = {{"name": "server", "labels": {label}}}
    containers["c-name"] = {{"name": "My-Test-Client", "labels": {{}}}}
    containers["c-foreign"] = {{"name": "shop-db", "labels": {{"a": "b"}}}}
    containers["c-latest"] = {{"name": "shop-latest", "labels": {{}}}}
    containers["c-contest"] = {{"name": "contest-db", "labels": {{}}}}
    images["i-label"] = image(**{label})
    images["i-name"] = image("localhost:5000/Panther_quant:1")
    images["i-foreign"] = image("other:latest", "other:test", "localhost:5000/other:1")
    images["i-nameless"] = image()
    images["i-attest"] = image("ghcr.io/acme/attestation:1", "testimonials:1")
"""
    )
    end, output = run_inner(tmp_path, test)

    found = end["found"][""]
    foreign = {"c-foreign", "c-latest", "c-contest"}
    assert set(found["containers"]) == {*OWN_CONTAINERS, *foreign}
    foreign = {"i-foreign", "i-nameless", "i-attest"}
    assert set(found["images"]) == {*OWN_IMAGES, *foreign}
    assert found["images"]["i-foreign"]["tags"] == [
        *("other:latest", "other:test", "localhost:5000/other:1")
    ]
    [warning] = [line for line in output.splitlines() if "RuntimeWarning:" in line]
    assert warning.endswith(
        ": container contest-db c-contest, "
        "container shop-db c-foreign, "
        "container shop-latest c-latest, "
        "image ghcr.io/acme/attestation:1 testimonials:1 i-attest, "
        "image i-nameless, "
        "image other:latest other:test localhost:5000/other:1 i-foreign"
    )


def test_what_was_hidden_before_the_test_is_not_new(tmp_path):
    """A stopped container is started, and a layer loses the image built on it."""
    test = (
        MARKED
        + """\
    del containers["c-stopped"]["stopped"]
    del images["i-panther"]
"""
    )
    end, output = run_inner(tmp_path, test)

    assert set(end["found"][""]["containers"]) == set(OWN_CONTAINERS)
    assert set(end["found"][""]["images"]) == {"i-own", "i-layer"}
    assert "RuntimeWarning" not in output


def test_an_image_gets_back_a_tag_that_nothing_else_has(tmp_path):
    """The test's own image had taken one, and the other one is just gone."""
    test = (
        MARKED
        + """\
    images["i-own"]["tags"].clear()
    images["i-built"] = image()
    machine.tag("i-built", "panther-test", "latest")
"""
    )
    end, output = run_inner(tmp_path, test)

    assert end["found"][""]["images"] == OWN_IMAGES
    for tag, image in (("postgres", "i-own"), ("panther-test", "i-panther")):
        assert f"Gave the tag {tag}:latest back to Docker image {image}," in output
    assert "New in Docker" not in output


def test_a_tag_stays_on_an_image_that_the_cleanup_leaves(tmp_path):
    """A person may have built or tagged that image, which is new or an old one."""
    test = (
        MARKED
        + """\
    images["i-pulled"] = image("alpine:3")
    machine.tag("i-pulled", "postgres", "latest")
    machine.tag("i-own", "panther-test", "latest")
"""
    )
    end, output = run_inner(tmp_path, test)

    found = end["found"][""]["images"]
    assert {key: item["tags"] for key, item in found.items()} == {
        "i-own": ["panther-test:latest"],
        "i-layer": [],
        "i-panther": [],
        "i-pulled": ["alpine:3", "postgres:latest"],
    }
    for tag, old, new in (
        ("postgres", "i-own", "i-pulled"),
        ("panther-test", "i-panther", "i-own"),
    ):
        moved = (
            f"tag {tag}:latest went from Docker image {old} to {new} during the test"
        )
        assert f"RuntimeWarning: The {moved}, and was left there" in output
    assert ": image alpine:3 postgres:latest i-pulled" in output
    assert "Gave the tag" not in output


def test_a_tag_stays_on_a_new_image_that_cannot_be_removed(tmp_path):
    """That image still has it, so there is no tag to give back."""
    test = (
        MARKED
        + """\
    images["i-built"] = image()
    machine.tag("i-built", "panther-test", "latest")
"""
    )
    end, output = run_inner(tmp_path, test, "removals fail")

    found = end["found"][""]["images"]
    assert found["i-built"]["tags"] == ["panther-test:latest"]
    assert "Could not remove Docker image i-built:" in output
    assert "panther-test:latest went from Docker image i-panther to i-built" in output
    assert "New in Docker" not in output


def test_a_tag_that_cannot_be_given_back_gives_a_warning(tmp_path):
    """The marked test itself still passes, and its image has no tag."""
    test = MARKED + '    images["i-own"]["tags"].clear()\n'
    end, output = run_inner(tmp_path, test, "tagging fails")

    assert end["found"][""]["images"]["i-own"]["tags"] == []
    assert (
        "RuntimeWarning: Could not give the tag postgres:latest back to Docker image "
        "i-own: RuntimeError('the tagging fails')"
    ) in output
    assert "Gave the tag" not in output


def test_a_tag_whose_image_is_gone_stays_where_it_is(tmp_path):
    """There is nothing to give it back to, and that is no error."""
    test = (
        MARKED
        + """\
    images["i-pulled"] = image("postgres:latest")
    del images["i-own"]
"""
    )
    end, output = run_inner(tmp_path, test)

    assert end["found"][""]["images"]["i-pulled"]["tags"] == ["postgres:latest"]
    assert "Could not" not in output


def test_the_layers_of_an_image_go_by_their_own_label_only(tmp_path):
    """The new ones go before what they are built on, an old one never does."""
    label = f"**{ {PANTHER_BUILT_LABEL: 'true'} }"
    test = (
        MARKED
        + f"""\
    images["i-new-1"] = image(parent="i-layer", {label})
    images["i-new-2"] = image(parent="i-new-1", {label})
    images["i-new-3"] = image("panther-new:latest", parent="i-new-2", {label})
    del images["i-panther"]
"""
    )
    end, output = run_inner(tmp_path, test)

    assert set(end["found"][""]["images"]) == {"i-own", "i-layer"}
    assert "RuntimeWarning" not in output


def test_the_marked_tests_of_two_processes_never_overlap(tmp_path):
    """The second one lists only after the first one has removed what it made."""
    calls = tmp_path / "calls"
    test = (
        MARKED
        + f"""\
    import os
    import time

    # Until the other process has come to its own cleanup, and could list
    for _ in range(600):
        with open({str(calls)!r}) as noted:
            lines = noted.read().splitlines()
        if any(
            line.endswith(" ping 2") and line != f"{{os.getpid()}} ping 2"
            for line in lines
        ):
            break
        time.sleep(0.1)
    time.sleep(1)
"""
    )
    runs = []
    for name in ("one", "two"):
        folder = tmp_path / name
        folder.mkdir()
        command, env = prepare_inner(folder, test)
        env = {**env, "FAKE_DOCKER_CALLS": str(calls), "TMPDIR": str(tmp_path)}
        runs.append(
            subprocess.Popen(
                command,
                cwd=folder,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
        )
    outputs = [run.communicate(timeout=120)[0] for run in runs]

    assert [run.returncode for run in runs] == [0, 0], "\n".join(outputs)
    listings = [
        line.partition(" ")[0]
        for line in calls.read_text(encoding="utf-8").splitlines()
        if " listing " in line
    ]
    first, second = listings[0], listings[-1]
    assert first != second
    assert listings == [first] * 4 + [second] * 4


@pytest.mark.parametrize("trouble", ["a link", "a folder", "no fcntl"])
def test_without_the_lock_the_test_runs_and_nothing_is_removed(tmp_path, trouble):
    """The file that a link in the lock's place names keeps its text."""
    lock = tmp_path / f"panther-docker-tests-{os.getuid()}.lock"
    precious = tmp_path / "precious"
    precious.write_text("precious", encoding="utf-8")
    if trouble == "a link":
        lock.symlink_to(precious)
    elif trouble == "a folder":
        lock.mkdir()
    test = A_MARKED_TEST
    if trouble == "no fcntl":
        # As on Windows, where the import fails too. A file of that name would not
        # do: some builds of Python have the module inside the interpreter
        test = 'import sys\n\nsys.modules["fcntl"] = None\n' + test
    end, output = run_inner(tmp_path, test)

    assert re.search(r"\b1 passed\b", output), output
    assert set(end["found"][""]["containers"]) == {*OWN_CONTAINERS, "c-new"}
    assert set(end["found"][""]["images"]) == {*OWN_IMAGES, "i-new"}
    assert "RuntimeWarning: Could not take the lock of the tests that use" in output
    assert precious.read_text(encoding="utf-8") == "precious"


def test_the_lock_file_keeps_what_is_in_it(tmp_path):
    """Somebody else may have put a file there under this name."""
    lock = tmp_path / f"panther-docker-tests-{os.getuid()}.lock"
    lock.write_text("precious", encoding="utf-8")
    end, _ = run_inner(tmp_path, A_MARKED_TEST)

    assert set(end["found"][""]["containers"]) == set(OWN_CONTAINERS)
    assert lock.read_text(encoding="utf-8") == "precious"


def test_a_test_without_the_marker_never_contacts_docker(tmp_path):
    """No connection is made for it, so nothing can be removed."""
    end, output = run_inner(tmp_path, AN_UNMARKED_TEST)

    assert re.search(r"\b1 passed\b", output), output
    assert end["hosts"] == []
    assert end["found"][""]["containers"] == {
        **OWN_CONTAINERS,
        "c-new": {"name": "made-by-a-test"},
    }


@pytest.mark.parametrize(
    ("behaviour", "left", "warning"),
    [
        pytest.param(
            "listing 1 fails",
            {"containers": {"c-new"}, "images": {"i-new"}},
            "Could not list Docker containers and images before the test",
            id="the containers before the test",
        ),
        pytest.param(
            "listing 2 fails",
            {"containers": {"c-new"}, "images": {"i-new"}},
            "Could not list Docker containers and images before the test",
            id="the images before the test",
        ),
        pytest.param(
            "listing 3 fails",
            {"containers": {"c-new"}, "images": set()},
            "Could not list Docker containers:",
            id="the containers after the test",
        ),
        pytest.param(
            "listing 4 fails",
            {"containers": set(), "images": {"i-new"}},
            "Could not list Docker images:",
            id="the images after the test",
        ),
        pytest.param(
            "removals fail",
            {"containers": {"c-new"}, "images": {"i-new"}},
            "Could not remove Docker container panther-server c-new:",
            id="the removals",
        ),
    ],
)
def test_a_failed_listing_or_removal_warns_and_removes_nothing_old(
    tmp_path, behaviour, left, warning
):
    """It gives a RuntimeWarning, and an object that was there before stays."""
    end, output = run_inner(tmp_path, A_MARKED_TEST, behaviour)

    found = end["found"][""]
    assert OWN_CONTAINERS.items() <= found["containers"].items()
    assert OWN_IMAGES.items() <= found["images"].items()
    assert set(found["containers"]) - set(OWN_CONTAINERS) == left["containers"]
    assert set(found["images"]) - set(OWN_IMAGES) == left["images"]
    assert f"RuntimeWarning: {warning}" in output, output


def test_without_a_daemon_that_answers_nothing_is_removed_or_said(tmp_path):
    """The daemon answers the marker's check, and is gone for the cleanup."""
    end, output = run_inner(tmp_path, A_MARKED_TEST, "ping 2 fails")

    assert re.search(r"\b1 passed\b", output), output
    assert set(end["found"][""]["containers"]) == {*OWN_CONTAINERS, "c-new"}
    assert set(end["found"][""]["images"]) == {*OWN_IMAGES, "i-new"}
    assert "RuntimeWarning" not in output


def prunes(source: str) -> list[int]:
    """Return the lines of a source that prune Docker.

    That is a list or a tuple with the words "docker" and "prune", a string with a
    ``docker ... prune`` command that is no docstring, or a call of a ``prune``
    method. A command that is put together from pieces is not seen.
    """
    tree = ast.parse(source)
    docstrings = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)):
            words = [word.value for word in node.elts if isinstance(word, ast.Constant)]
            hit = "docker" in words and "prune" in words
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            command = re.search(r"\bdocker\s.*\bprune\b", node.value)
            hit = command is not None and id(node) not in docstrings
        else:
            hit = (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "prune"
            )
        if hit:
            found.add(node.lineno)
    return sorted(found)


@pytest.mark.parametrize(
    ("command", "found"),
    [
        ("run(['docker', 'system', 'prune', '-f'])", [1]),
        ("run(('docker', 'image', 'prune'))", [1]),
        ("run('{} system prune -f', shell=True)", [1]),
        ("client.containers.prune()", [1]),
        ('"""No test runs {} image prune."""', []),
        ("run(['docker', 'ps'])", []),
    ],
    ids=["list", "tuple", "string", "method", "docstring", "another command"],
)
def test_each_way_to_prune_is_seen(command, found):
    """The word docker is filled in here, for the next test reads this file too."""
    assert prunes(command.replace("{}", "docker")) == found


def test_no_file_of_the_suite_prunes_the_machine():
    """It would take what anybody left unused on it."""
    found = {
        str(path.relative_to(ROOT)): lines
        for path in (ROOT / "tests").rglob("*.py")
        if (lines := prunes(path.read_text(encoding="utf-8")))
    }

    assert found == {}
