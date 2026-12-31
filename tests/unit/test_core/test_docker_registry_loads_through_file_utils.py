"""PANTHER's Docker registry reads its JSON file through ``FileUtils``.

``DockerRegistry`` loads ``docker_registry.json`` with
``FileUtils.read_json_file``, so it is read as UTF-8 whatever the locale. A file
that cannot be parsed still loads as an empty registry. A
``docker_build_cache.json`` that an earlier version left beside it is not read.
"""

import json
from unittest.mock import patch

from panther.core.docker_builder.caching.docker_registry import (
    DockerRegistry,
    DockerResource,
    DockerResourceType,
)
from panther.core.utils.file_utils import FileUtils


def write_registry(directory):
    """Write a registry with one image.

    Args:
        directory: The folder the file is written to.

    Returns:
        The registry file's path.
    """
    resource = DockerResource(
        resource_id="sha256:abc",
        resource_type=DockerResourceType.IMAGE,
        name="picoquic_panther:latest",
        created_at="2026-01-01T00:00:00",
        tags={"panther": "true"},
        metadata={},
    )
    registry_file = directory / "docker_registry.json"
    registry_file.write_text(
        json.dumps({"resources": {"sha256:abc": resource.to_dict()}, "metadata": {}}),
        encoding="utf-8",
    )
    return registry_file


def test_only_the_registry_file_is_read_and_through_read_json_file(tmp_path):
    """The registry's entries load; the old records beside it are not opened."""
    registry_file = write_registry(tmp_path)
    (tmp_path / "docker_build_cache.json").write_text("{}", encoding="utf-8")

    with patch.object(
        FileUtils, "read_json_file", wraps=FileUtils.read_json_file
    ) as read:
        registry = DockerRegistry(registry_file)

    read_paths = {str(call.args[0]) for call in read.call_args_list}
    assert read_paths == {str(registry_file)}
    assert set(registry.registry["resources"]) == {"sha256:abc"}


def test_corrupt_registry_file_loads_as_an_empty_registry(tmp_path):
    """An unparsable registry file is logged and replaced by an empty registry."""
    registry_file = tmp_path / "docker_registry.json"
    registry_file.write_text("{not json", encoding="utf-8")

    registry = DockerRegistry(registry_file)

    assert registry.registry["resources"] == {}
    assert registry.registry["metadata"]["version"] == "1.0"


def test_non_ascii_registry_entry_loads(tmp_path):
    """A registry entry whose name is not ASCII loads unchanged."""
    registry_file = write_registry(tmp_path)
    data = json.loads(registry_file.read_text(encoding="utf-8"))
    data["resources"]["sha256:abc"]["name"] = "panther-é:latest"
    registry_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    registry = DockerRegistry(registry_file)

    assert registry.registry["resources"]["sha256:abc"].name == "panther-é:latest"
