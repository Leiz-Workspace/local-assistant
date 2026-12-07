import os
from uuid import uuid4

import pytest

from src.application.services.harness_file_tools import FileToolError, HarnessFileTools
from src.application.services.harness_memory import HarnessMemoryStore


class Store:
    def __init__(self, row, body):
        self.row, self.body = row, body

    def get(self, owner, identifier, kind):
        if str(identifier) != self.row["id"]:
            raise Exception("not found")
        return self.row

    def list(self, owner, kind):
        return [self.row] if kind == "files" else []

    def open(self, owner, identifier, kind):
        import io

        return None, io.BytesIO(self.body)


@pytest.fixture
def text_tools(monkeypatch):
    identifier, owner = uuid4(), uuid4()
    row = {"id": str(identifier), "name": "notes.txt", "sha256": "a" * 64}
    store = Store(row, b"alpha\nneedle value\nomega\n")
    monkeypatch.setattr(
        "src.application.services.harness_file_tools.chat_tools.read_stored",
        lambda *args: {
            "body": "[1] alpha\n[2] needle value\n[3] omega",
            "truncated": False,
        },
    )
    # grep scans the whole stored text itself; the bubblewrap verifier is not needed here.
    monkeypatch.setattr(
        "src.infrastructure.file_verifier.verify_file", lambda *args, **kwargs: None
    )
    return HarnessFileTools(store, owner), identifier


@pytest.mark.asyncio
async def test_file_tools_scope_ranges_and_literal_grep(text_tools):
    tools, identifier = text_tools
    result = tools.read_range(identifier, unit="line", start=1, end=2)
    assert result.citations[0].file_id == identifier
    matches = tools.grep(identifier, "needle")
    assert "needle value" in matches.text


def test_file_tools_rejects_regex_like_unbounded_input(text_tools):
    tools, identifier = text_tools
    with pytest.raises(FileToolError, match="grep_pattern_invalid"):
        tools.grep(identifier, "x" * 1025)


def test_memory_is_owner_scoped_and_requires_approval(tmp_path):
    owner = uuid4()
    other = uuid4()
    store = HarnessMemoryStore(tmp_path)
    with pytest.raises(Exception) as error:
        store.remember(owner, "do not write", approved=False)
    assert error.value.code == "approval_required"
    store.remember(owner, "a note", approved=True)
    assert store.load(owner) == "a note"
    assert store.load(other) == ""
    assert oct(os.stat(tmp_path / "memory" / f"{owner}.md").st_mode & 0o777) == "0o600"
