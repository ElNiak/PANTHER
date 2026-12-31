"""The configuration checker script reads the folder that its caller names.

Without a name it reads ``experiment-config`` in the current folder. Its report
goes to the current folder.
"""

import sys

import pytest

from panther.tools.config import panther_config_validator

CONFIGURATION = "tests:\n  - name: one\n    services: {}\n"


@pytest.mark.parametrize("arguments", [[], ["other"]], ids=["default", "named"])
def test_the_named_folder_is_checked(tmp_path, monkeypatch, capsys, arguments):
    """One file is found there, and the report stands beside the folder."""
    folder = tmp_path / (arguments[0] if arguments else "experiment-config")
    folder.mkdir()
    (folder / "a.yaml").write_text(CONFIGURATION, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["panther_config_validator.py", *arguments])

    panther_config_validator.main()

    assert "Found 1 YAML files to validate" in capsys.readouterr().out
    report = tmp_path / "panther_config_validation_report.txt"
    assert '"a.yaml"' in report.read_text(encoding="utf-8")
