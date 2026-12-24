"""Keep the lint exemption list limited to the frozen files it was created for."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXEMPTIONS = ROOT / ".github/ci/lint-exemptions.txt"
INITIAL_COUNT = 56


def exempt_paths():
    """Return the listed paths without comments and blank lines."""
    lines = EXEMPTIONS.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line and not line.startswith("#")]


def test_the_list_only_shrinks():
    assert len(exempt_paths()) <= INITIAL_COUNT


def test_entries_are_sorted_and_unique():
    paths = exempt_paths()
    assert paths == sorted(set(paths))


def test_every_entry_is_an_existing_python_file():
    missing = [path for path in exempt_paths() if not (ROOT / path).is_file()]
    assert missing == []
    assert all(path.endswith(".py") for path in exempt_paths())


def test_the_lint_job_reads_the_list():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "grep -vxFf .github/ci/lint-exemptions.txt" in workflow
