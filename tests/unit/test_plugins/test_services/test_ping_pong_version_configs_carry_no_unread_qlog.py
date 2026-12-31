"""ping_pong's version configs carry no qlog block: miniP reads no qlog option.

Every miniP program parses only -i and -p and exits on any other option, so a
ping_pong role block names no qlog. The log_path and err_path keys stay,
though ping_pong.py does not read them: the entrypoint writes the program's
output to runtime/stdout.log and runtime/stderr.log.
"""

from pathlib import Path

import pytest
import yaml

import panther

PLUGINS = Path(panther.__file__).parent / "plugins"

# Sorted; a list, so the parametrization keeps one order between runs.
VERSION_CONFIGS = [
    "services/iut/minip/ping_pong/version_configs/fail.yaml",
    "services/iut/minip/ping_pong/version_configs/flaky.yaml",
    "services/iut/minip/ping_pong/version_configs/functional.yaml",
    "services/iut/minip/ping_pong/version_configs/random.yaml",
    "services/iut/minip/ping_pong/version_configs/vulnerable.yaml",
]


@pytest.mark.parametrize("relative_path", VERSION_CONFIGS)
def test_a_ping_pong_version_config_keeps_its_log_paths_and_carries_no_qlog(
    relative_path,
):
    config = yaml.safe_load((PLUGINS / relative_path).read_text(encoding="utf-8"))

    for role in ("server", "client"):
        logging_block = config[role]["logging"]
        # Presence, not truthiness: an empty path is a value the block sets.
        assert "log_path" in logging_block, role
        assert "err_path" in logging_block, role
        assert "qlog" not in logging_block, role
