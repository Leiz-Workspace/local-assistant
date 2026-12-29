"""The CI lists of excluded and quarantined tests name tests that exist."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
CI = ROOT / ".github" / "ci"


@pytest.mark.parametrize(
    "name", ["hosted-runner-exclusions.txt", "hosted-runner-quarantine.txt"]
)
def test_every_listed_test_exists(name):
    """A renamed test drops out of its list unnoticed, and a flaky one then blocks CI."""
    missing = []
    for line in (CI / name).read_text(encoding="utf-8").splitlines():
        entry = line.partition("#")[0].strip()
        if not entry:
            continue
        path, _, node = entry.partition("::")
        source = ROOT / path
        test = node.rpartition("::")[2].partition("[")[0]
        if not source.is_file() or (
            test and not re.search(rf"def {re.escape(test)}\(", source.read_text())
        ):
            missing.append(entry)
    assert missing == []
