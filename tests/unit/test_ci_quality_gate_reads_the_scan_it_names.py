"""The quality gate of ci.yml fails for a high finding and for a scan that is missing.

The script runs here as the workflow runs it, on files written in Trivy's format. The
scan itself is not run; its settings are read.
"""

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
STEPS = {
    step["name"]: step
    for step in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"][
        "quality-gates"
    ]["steps"]
    if "name" in step
}
SCAN = STEPS["Security Scan with Trivy"]["with"]
GATE = shlex.split(STEPS["Quality Gate Validation"]["run"])


def _sarif(*levels):
    """Return the text of a SARIF file of one run, with a result of each level."""
    results = [
        {
            "ruleId": f"CVE-2026-{n}",
            "level": level,
            "locations": [
                {"physicalLocation": {"artifactLocation": {"uri": "a/Cargo.lock"}}}
            ],
        }
        for n, level in enumerate(levels)
    ]
    run = {"tool": {"driver": {"name": "Trivy"}}, "results": results}
    return json.dumps({"version": "2.1.0", "runs": [run]})


@pytest.fixture
def run_gate(tmp_path):
    """Return a function that runs the gate on a text, or on no file for None."""

    def run(text):
        file = tmp_path / "results.sarif"
        if text is not None:
            file.write_text(text, encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(ROOT / GATE[1]), str(file)],
            capture_output=True,
            text=True,
            timeout=60,
        )

    return run


@pytest.mark.parametrize("levels", [[], ["warning", "note"], ["warning"] * 50])
def test_a_scan_without_a_high_finding_passes(run_gate, levels):
    done = run_gate(_sarif(*levels))

    assert done.returncode == 0, done.stdout + done.stderr
    assert f"Total issues found: {len(levels)}\n" in done.stdout


def test_one_high_finding_fails_and_is_named(run_gate):
    done = run_gate(_sarif("warning", "error", "note"))

    assert done.returncode == 1
    assert "CVE-2026-1 in a/Cargo.lock" in done.stdout


def test_more_than_50_findings_fail(run_gate):
    assert run_gate(_sarif(*["note"] * 51)).returncode == 1


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "{}",
        "[]",
        "null",
        '{"runs": []}',
        '{"runs": null}',
        '{"runs": [{}]}',
        '{"runs": [{"results": null}]}',
        '{"runs": [{"results": [{"ruleId": "CVE-2026-1"}]}]}',
    ],
)
def test_a_file_without_the_results_of_a_scan_fails(run_gate, text):
    done = run_gate(text)

    assert done.returncode == 1
    assert "Quality gate failed" in done.stdout
    assert "Traceback" not in done.stderr


def test_the_gate_reads_the_file_that_the_scan_of_the_whole_repository_writes():
    assert SCAN["scan-ref"] == "."
    assert SCAN["format"] == "sarif"
    assert GATE == ["python", "scripts/validate_quality_gates.py", SCAN["output"]]
    # Nothing that lets the job pass whatever the gate says
    for name in ("Security Scan with Trivy", "Quality Gate Validation"):
        assert not {"if", "continue-on-error"} & set(STEPS[name])
