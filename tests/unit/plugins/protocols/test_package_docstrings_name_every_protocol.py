"""The protocol package docstrings list every protocol PANTHER registers.

Three docstrings enumerate PANTHER's protocols: the ``**Protocols**`` bullet of
``panther.plugins``, the ``Protocol Categories`` bullets of
``panther.plugins.protocols``, and the bullet list of each category package
(``client_server``, ``peer_to_peer``). A registered protocol must be named in
all three and never called an empty placeholder there. A protocol directory
that registers no protocol must be called an empty placeholder there, in its
own clause, so a reader never takes it for a working protocol.

The protocols are found the way PANTHER's plugin discovery finds them: every
``<category>/<name>/<name>.py`` under ``panther/plugins/protocols``, whether
or not ``<name>`` holds an ``__init__.py``. Each protocol's name and type are
read from the metadata ``@register_protocol()`` attaches to the classes those
modules define, not from the shared registry, so a registration another test
made in the same process changes nothing.
"""

import importlib
import inspect
import re
import sys
from pathlib import Path

import pytest

from panther.plugins.core.plugin_decorators import get_protocol_plugins

PROTOCOLS = "panther.plugins.protocols"
CATEGORIES = ("client_server", "peer_to_peer")
FLAG = "empty placeholder"
# Directory names PANTHER's plugin discovery never reads as a plugin, besides
# the names that start with "_" or ".".
NOT_PLUGINS = ("mixins", "utils", "__pycache__", "tests", "base")


def _collapse(text):
    """Collapse every run of whitespace to one space."""
    return re.sub(r"\s+", " ", text).strip()


def _bullets(doc):
    """Split a docstring into its bullets, each with its continuation lines.

    A bullet starts at a line whose text begins with ``- `` and takes each
    following line indented deeper than its dash, up to a blank line.
    """
    bullets = []
    current = None
    dash = 0
    for line in doc.splitlines():
        text = line.strip()
        indent = len(line) - len(line.lstrip())
        if text.startswith("- "):
            current = [text[2:]]
            dash = indent
            bullets.append(current)
        elif text and current is not None and indent > dash:
            current.append(text)
        else:
            current = None
    return [_collapse(" ".join(parts)) for parts in bullets]


def _block_bullets(doc, heading):
    """Return the bullets of the block that ``heading`` opens in ``doc``."""
    lines = doc.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == heading]
    assert starts, f"no {heading!r} block in the docstring"
    block = []
    for line in lines[starts[0] + 1 :]:
        if not line.strip():
            break
        block.append(line)
    return _bullets("\n".join(block))


def _root():
    """Return the directory of PANTHER's protocol plugins."""
    return Path(importlib.import_module(PROTOCOLS).__file__).parent


def _is_plugin_directory(path):
    """Tell whether plugin discovery reads ``path`` as a category or protocol."""
    return (
        path.is_dir()
        and not path.name.startswith(("_", "."))
        and path.name not in NOT_PLUGINS
    )


def _holds_a_file(directory):
    """Tell whether ``directory`` holds a file at any depth.

    Dot-entries and ``__pycache__`` directories, and everything under them,
    are not counted.
    """
    for path in directory.iterdir():
        if path.name.startswith(".") or path.name == "__pycache__":
            continue
        if path.is_file() or (path.is_dir() and _holds_a_file(path)):
            return True
    return False


def _directories(root):
    """Return (category, name) for every protocol directory under ``root``.

    A protocol directory is a sub-directory of a category directory that holds
    a file at any depth, with or without an ``__init__.py``. A directory left
    holding only a bytecode cache, as a deleted protocol's directory can be,
    is not one.
    """
    found = []
    for category in sorted(root.iterdir()):
        if not _is_plugin_directory(category):
            continue
        for directory in sorted(category.iterdir()):
            if _is_plugin_directory(directory) and _holds_a_file(directory):
                found.append((category.name, directory.name))
    return found


def _metadata(member):
    """Return the protocol metadata registered for class ``member``, or None.

    A subclass inherits its parent's metadata, so only a class whose metadata
    names the class itself counts.
    """
    if not inspect.isclass(member) or not hasattr(member, "get_protocol_metadata"):
        return None
    metadata = member.get_protocol_metadata()
    if metadata.get("class_name") != f"{member.__module__}.{member.__name__}":
        return None
    return metadata


def _protocols(root, package):
    """Return (name, type, category, directory) for each protocol under ``root``.

    ``root`` is importable as ``package``. Plugin discovery imports
    ``<name>.py`` alone, and importing it runs the directory's
    ``__init__.py`` first: so a directory without ``<name>.py`` registers
    nothing, whatever its ``__init__.py`` defines, and for the others both
    modules are imported by their dotted names and the protocol classes are
    read from them. A module that fails to import fails the test, naming it,
    and so does a protocol registered under a type that is not one of
    ``CATEGORIES`` or is not the category folder holding it.
    """
    found = set()
    failed = []
    for category, name in _directories(root):
        if not (root / category / name / f"{name}.py").is_file():
            continue
        prefix = f"{package}.{category}.{name}"
        modules = [f"{prefix}.{name}"]
        if (root / category / name / "__init__.py").is_file():
            modules.insert(0, prefix)
        for module_name in modules:
            try:
                module = importlib.import_module(module_name)
            except Exception as error:
                failed.append((module_name, repr(error)))
                continue
            for member in vars(module).values():
                metadata = _metadata(member)
                if metadata and metadata["class_name"].startswith(f"{prefix}."):
                    found.add((metadata["name"], metadata["type"], category, name))
    assert not failed, f"protocol modules that fail to import: {failed}"
    outside = sorted(
        (name, protocol_type)
        for name, protocol_type, _category, _directory in found
        if protocol_type not in CATEGORIES
    )
    assert not outside, f"protocols registered outside {CATEGORIES}: {outside}"
    # The texts are chosen by type; a protocol whose folder is another
    # category would leave that category's texts unchecked
    misplaced = sorted(
        (name, protocol_type, category)
        for name, protocol_type, category, _directory in found
        if protocol_type != category
    )
    assert not misplaced, f"protocols registered under another category: {misplaced}"
    return sorted(found)


def _placeholders(protocols, directories):
    """Return (name, category) for each protocol directory registering nothing."""
    registering = {(category, directory) for *_, category, directory in protocols}
    found = [
        (name, category)
        for category, name in directories
        if (category, name) not in registering
    ]
    outside = [entry for entry in found if entry[1] not in CATEGORIES]
    assert not outside, f"protocol directories outside {CATEGORIES}: {outside}"
    return found


def _texts(category):
    """Return the three enumerating texts for a protocol of ``category``."""
    plugins_doc = importlib.import_module("panther.plugins").__doc__
    protocols_doc = importlib.import_module(PROTOCOLS).__doc__
    category_doc = importlib.import_module(f"{PROTOCOLS}.{category}").__doc__

    protocols_bullet = [
        b for b in _bullets(plugins_doc) if b.startswith("**Protocols**")
    ]
    assert len(protocols_bullet) == 1, protocols_bullet
    category_bullet = [
        b
        for b in _block_bullets(protocols_doc, "Protocol Categories:")
        if b.startswith(f"**{category}**")
    ]
    assert len(category_bullet) == 1, (category, category_bullet)
    category_bullets = _bullets(category_doc)
    assert category_bullets, f"the {category} package docstring lists no bullet"
    return {
        "panther.plugins": [protocols_bullet[0]],
        PROTOCOLS: [category_bullet[0]],
        f"{PROTOCOLS}.{category}": category_bullets,
    }


def _word(name):
    """Match ``name`` as a whole word, ignoring case."""
    return re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])", re.IGNORECASE)


def _clause(bullet, start):
    """Return the clause of ``bullet`` that begins at ``start``.

    The clause ends at the bullet's end, at a ``;`` or a sentence break
    (``. ``) outside parentheses, or at a ``)`` that closes a parenthesis
    opened before ``start``; a parenthesis opened inside the clause does not
    end it. A ``,`` does not end it, so in "HTTP, BitTorrent: empty
    placeholders" each name's clause holds the flag.

    The rule refuses two correct wordings, so write the flag in the
    placeholder's own clause instead ("HTTP is an empty placeholder"). An
    abbreviation's ``. `` is a sentence break, so in "HTTP, i.e. an empty
    placeholder" HTTP's clause stops before the flag. A parenthesis after a
    list falls into every listed name's clause, so in "QUIC, MiniP and HTTP
    (an empty placeholder)" QUIC and MiniP are called placeholders too.
    """
    depth = 0
    for index in range(start, len(bullet)):
        char = bullet[index]
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return bullet[start:index]
            depth -= 1
        elif depth == 0 and (
            char == ";" or (char == "." and bullet[index + 1 : index + 2] == " ")
        ):
            return bullet[start:index]
    return bullet[start:]


def _clauses(name, bullets):
    """Return the clause at each place ``name`` appears in ``bullets``."""
    return [
        _clause(bullet, match.start())
        for bullet in bullets
        for match in _word(name).finditer(bullet)
    ]


def _misnamed(root, package, texts):
    """Return (name, text, problem) for each protocol a text misnames.

    A registered protocol is misnamed where a text omits it, or where a
    clause that begins at its name calls it an empty placeholder.
    """
    protocols = _protocols(root, package)
    assert protocols, f"no protocol registered under {package}"
    problems = []
    for name, protocol_type, _category, _directory in protocols:
        for where, bullets in texts(protocol_type).items():
            clauses = _clauses(name, bullets)
            if not clauses:
                problems.append((name, where, "not named"))
            elif any(FLAG in clause.lower() for clause in clauses):
                problems.append((name, where, "called an empty placeholder"))
    return problems


def _unflagged(root, package, texts):
    """Return (name, text) for each placeholder a text does not flag.

    A placeholder is flagged in a text when the text names it and every clause
    that begins at its name calls it an empty placeholder. A tree with no
    placeholder left has nothing to flag, but a tree with no protocol
    directory at all fails, so the check never passes on an empty walk.
    """
    directories = _directories(root)
    assert directories, f"no protocol directory found under {root}"
    placeholders = _placeholders(_protocols(root, package), directories)
    unflagged = []
    for name, category in placeholders:
        for where, bullets in texts(category).items():
            clauses = _clauses(name, bullets)
            if not clauses or any(FLAG not in clause.lower() for clause in clauses):
                unflagged.append((name, where))
    return unflagged


def test_every_registered_protocol_is_named_and_never_called_a_placeholder():
    """Each registered protocol is named in its three texts, never as a placeholder."""
    problems = _misnamed(_root(), PROTOCOLS, _texts)
    assert not problems, problems


def test_every_protocol_directory_without_a_protocol_is_flagged_a_placeholder():
    """A protocol directory registering nothing is an empty placeholder in each text."""
    unflagged = _unflagged(_root(), PROTOCOLS, _texts)
    assert not unflagged, unflagged


# The checks above, run on fixture trees and on literal texts.

FIXTURE = "protocol_tree_fixture"
MANAGER = '''"""A protocol manager for a fixture tree."""


class {cls}:
    """Carries the metadata ``@register_protocol()`` would attach."""

    @classmethod
    def get_protocol_metadata(cls):
        """Return the registration metadata."""
        return {{"name": "{name}", "type": "{type}", "class_name": __name__ + ".{cls}"}}
'''
SUPPRESSING_INIT = """import contextlib

with contextlib.suppress(ImportError):
    from .{name} import {cls}
"""


def _write(root, relative, text=""):
    """Write ``text`` to the file ``relative`` under ``root``."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _manager(cls, name, protocol_type):
    """Return a module defining a protocol class registered as ``name``."""
    return MANAGER.format(cls=cls, name=name, type=protocol_type)


def _same_texts(*bullets):
    """Return a texts function that gives ``bullets`` for every category."""

    def texts(_category):
        return {"text": list(bullets)}

    return texts


@pytest.fixture
def protocol_tree(tmp_path, monkeypatch):
    """Give an empty protocol tree under ``tmp_path``, importable as ``FIXTURE``.

    The tree's modules leave ``sys.modules`` afterwards. Its protocol classes
    are never registered, and the shared registry must be unchanged.
    """
    root = tmp_path / FIXTURE
    _write(root, "__init__.py")
    _write(root, "client_server/__init__.py")
    monkeypatch.syspath_prepend(str(tmp_path))
    before = get_protocol_plugins()
    yield root
    for module_name in [name for name in sys.modules if name.split(".")[0] == FIXTURE]:
        del sys.modules[module_name]
    assert get_protocol_plugins() == before


def test_a_protocol_directory_without_an_init_is_found(protocol_tree):
    """A ``<name>/<name>.py`` without ``__init__.py`` is checked: discovery finds it."""
    _write(
        protocol_tree,
        "client_server/coap/coap.py",
        _manager("CoAPProtocol", "coap", "client_server"),
    )
    assert _protocols(protocol_tree, FIXTURE) == [
        ("coap", "client_server", "client_server", "coap")
    ]
    texts = _same_texts("QUIC, MiniP, BGP (traditional client-server)")
    assert _misnamed(protocol_tree, FIXTURE, texts) == [("coap", "text", "not named")]


def test_a_placeholder_directory_without_an_init_must_be_flagged(protocol_tree):
    """A directory registering nothing is a placeholder, package or not."""
    _write(protocol_tree, "client_server/mqtt/README.md", "Not written yet.")
    (protocol_tree / "client_server/gone/__pycache__").mkdir(parents=True)
    assert _directories(protocol_tree) == [("client_server", "mqtt")]
    texts = _same_texts("QUIC (client-server); HTTP is an empty placeholder")
    assert _unflagged(protocol_tree, FIXTURE, texts) == [("mqtt", "text")]


def test_a_protocol_registered_only_in_its_init_is_a_placeholder(protocol_tree):
    """Without ``<name>.py`` discovery imports nothing, so nothing is registered."""
    _write(
        protocol_tree,
        "client_server/bgp/__init__.py",
        _manager("BGPProtocol", "bgp", "client_server"),
    )
    assert _protocols(protocol_tree, FIXTURE) == []
    texts = _same_texts("QUIC, MiniP, BGP (traditional client-server)")
    assert _unflagged(protocol_tree, FIXTURE, texts) == [("bgp", "text")]


def test_a_directory_holding_only_a_sub_directory_must_be_flagged(protocol_tree):
    """A file deeper down makes a protocol directory; a cache or dot-file does not."""
    _write(protocol_tree, "client_server/http/docs/README.md", "Planned.")
    _write(protocol_tree, "client_server/gone/__pycache__/gone.cpython-310.pyc")
    _write(protocol_tree, "client_server/hidden/.notes/todo.md", "Later.")
    assert _directories(protocol_tree) == [("client_server", "http")]
    texts = _same_texts("QUIC (client-server)")
    assert _unflagged(protocol_tree, FIXTURE, texts) == [("http", "text")]


def test_a_tree_with_no_placeholder_left_passes(protocol_tree):
    """Once every directory registers a protocol, there is nothing to flag."""
    _write(
        protocol_tree,
        "client_server/coap/coap.py",
        _manager("CoAPProtocol", "coap", "client_server"),
    )
    texts = _same_texts("CoAP (constrained client-server)")
    assert _misnamed(protocol_tree, FIXTURE, texts) == []
    assert _unflagged(protocol_tree, FIXTURE, texts) == []


def test_a_tree_with_no_protocol_directory_fails(protocol_tree):
    """An empty walk fails instead of passing with nothing checked."""
    with pytest.raises(AssertionError, match="no protocol directory found"):
        _unflagged(protocol_tree, FIXTURE, _same_texts())


def test_a_protocol_registered_outside_the_categories_is_named(protocol_tree):
    """A type that is not a category fails with the protocol's name."""
    _write(
        protocol_tree,
        "client_server/gossip/gossip.py",
        _manager("GossipProtocol", "gossip", "hybrid"),
    )
    with pytest.raises(AssertionError, match=r"\('gossip', 'hybrid'\)"):
        _protocols(protocol_tree, FIXTURE)


@pytest.mark.parametrize("folder", ["peer_to_peer", "hybrid"])
def test_a_protocol_in_another_category_folder_is_named(protocol_tree, folder):
    """A protocol's registered type must be the category folder that holds it."""
    _write(
        protocol_tree,
        f"{folder}/bgp/bgp.py",
        _manager("BGPProtocol", "bgp", "client_server"),
    )
    with pytest.raises(
        AssertionError, match=rf"\('bgp', 'client_server', '{folder}'\)"
    ):
        _protocols(protocol_tree, FIXTURE)


def test_a_protocol_module_that_fails_to_import_is_named(protocol_tree):
    """A module failing to import fails the check instead of reading as a placeholder.

    The package's ``__init__.py`` suppresses the ImportError, as quic's and
    minip's do, so only importing ``<name>.py`` itself shows the failure.
    """
    _write(
        protocol_tree,
        "client_server/broken/__init__.py",
        SUPPRESSING_INIT.format(name="broken", cls="BrokenProtocol"),
    )
    _write(protocol_tree, "client_server/broken/broken.py", "import not_a_module\n")
    with pytest.raises(AssertionError, match=rf"{FIXTURE}\.client_server\.broken"):
        _protocols(protocol_tree, FIXTURE)


def test_a_registered_protocol_called_a_placeholder_is_misnamed(protocol_tree):
    """Naming a registered protocol is not enough when its clause flags it."""
    _write(
        protocol_tree,
        "client_server/bgp/bgp.py",
        _manager("BGPProtocol", "bgp", "client_server"),
    )
    texts = _same_texts("Client-Server (QUIC, MiniP; BGP is an empty placeholder)")
    assert _misnamed(protocol_tree, FIXTURE, texts) == [
        ("bgp", "text", "called an empty placeholder")
    ]


def test_a_later_sentence_does_not_flag_a_placeholder(protocol_tree):
    """A sentence break ends a clause, so a later sentence's flag is not its own."""
    _write(protocol_tree, "client_server/http/__init__.py", '"""Empty."""\n')
    texts = _same_texts(
        "QUIC, MiniP, BGP, HTTP (traditional client-server). A new sub-package"
        " starts as an empty placeholder"
    )
    assert _unflagged(protocol_tree, FIXTURE, texts) == [("http", "text")]


def test_a_list_before_its_flag_flags_every_name(protocol_tree):
    """A comma does not end a clause, so a list shares the flag after it."""
    _write(protocol_tree, "client_server/http/__init__.py", '"""Empty."""\n')
    _write(protocol_tree, "client_server/ftp/__init__.py", '"""Empty."""\n')
    texts = _same_texts("FTP, HTTP: empty placeholders")
    assert _unflagged(protocol_tree, FIXTURE, texts) == []
