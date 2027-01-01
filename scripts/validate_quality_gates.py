"""Say whether the results of a scan pass the quality gate of ci.yml.

The file is Trivy's SARIF, in which each result has a level and a place. The gate
fails for one result of level "error" (Trivy gives that level to severity high and
critical), for more than 50 results in all, and for a file that it cannot read or
that holds no run of a tool: a scan that did not happen is not a scan that found
nothing.
"""

import json
import sys

MAX_TOTAL = 50


def validate_results(results_file):
    """Print what a SARIF file holds and say whether it passes.

    Args:
        results_file: The path of the SARIF file.

    Returns:
        True if the results pass the quality gate.
    """
    try:
        with open(results_file, encoding="utf-8") as f:
            runs = json.load(f)["runs"]
        issues = [
            (
                issue["level"].lower(),
                issue["ruleId"],
                issue["locations"][0]["physicalLocation"]["artifactLocation"]["uri"],
            )
            for run in runs
            for issue in run["results"]
        ]
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as e:
        print(f"Quality gate failed: no readable results in {results_file}: {e!r}")
        return False

    if not runs:
        print(f"Quality gate failed: {results_file} holds no run of a tool")
        return False

    critical = [issue for issue in issues if issue[0] in ("error", "critical")]

    print(f"Total issues found: {len(issues)}")
    print(f"Critical issues found: {len(critical)}")
    for _, rule, place in critical:
        print(f"  {rule} in {place}")

    if critical:
        print("Quality gate failed: Critical issues found")
        return False

    if len(issues) > MAX_TOTAL:
        print(f"Quality gate failed: More than {MAX_TOTAL} issues")
        return False

    print("Quality gate passed")
    return True


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python validate_quality_gates.py <results_file>")
        sys.exit(1)

    sys.exit(0 if validate_results(sys.argv[1]) else 1)
