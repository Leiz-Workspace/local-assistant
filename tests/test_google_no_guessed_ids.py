"""No guessed Google ids (live TPE-2 round 2, 2026-12-17).

In vi-gi-003 the model filtered a Drive search to Google Docs, missed the .txt note and
then read two invented file ids. The search now looks across every kind when a kind
filter finds nothing, an empty search says there is no id to read, and a read that
Google cannot find tells the model not to guess.
"""

from types import SimpleNamespace
from urllib.parse import parse_qsl
from uuid import uuid4

import pytest

from src.application.services.agent_loop import (
    FAILED_ACTION,
    FAILED_NOT_FOUND,
    AgentLoop,
    failed_text,
)
from src.application.services.tool_registry import ToolRegistry
from src.infrastructure.google_connectors.runtime import NO_MATCH
from tests.test_agent_create_tools import ReadyTools, Scripted, answer, call
from tests.test_connector_registry import FakeTurn, manifest
from tests.test_google_tools import FakeGoogle, ok, run, runtime_for

TEXT_NOTE = {
    "id": "1GhiChuHop_txt_0099ab",
    "name": "Ghi chú họp 01-12.txt",
    "mimeType": "text/plain",
    "modifiedTime": "2026-12-01T12:00:00Z",
}


def query_of(request):
    return dict(parse_qsl(request.url.raw_path.decode("ascii").partition("?")[2]))["q"]


@pytest.mark.asyncio
async def test_an_empty_kind_search_lists_the_same_words_in_other_kinds():
    google = FakeGoogle().on(
        "GET", "/drive/v3/files", ok({"files": []}), ok({"files": [TEXT_NOTE]})
    )
    result = await run(
        runtime_for(google),
        "google.drive.search",
        {"query": "ghi chú họp", "kind": "document"},
    )
    first, second = google.requests
    assert "mimeType = 'application/vnd.google-apps.document'" in query_of(first)
    assert query_of(second) == "fullText contains 'ghi chú họp' and trashed = false"
    assert "0 file(s) of kind document matched." in result.text
    assert "1 file(s) of other kinds match the same words:" in result.text
    assert "file_id: 1GhiChuHop_txt_0099ab" in result.text
    assert NO_MATCH["drive"] not in result.text


@pytest.mark.asyncio
async def test_an_empty_search_says_there_is_no_id_to_read():
    google = FakeGoogle().on("GET", "/drive/v3/files", ok({"files": []}))
    result = await run(
        runtime_for(google),
        "google.drive.search",
        {"query": "không có", "kind": "document"},
    )
    assert len(google.requests) == 2
    assert result.text.endswith(NO_MATCH["drive"])
    assert "Do not guess or invent a file_id" in NO_MATCH["drive"]


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{"query": "không có"}, {"kind": "pdf"}])
async def test_no_second_search_for_any_kind_or_without_words(args):
    google = FakeGoogle().on("GET", "/drive/v3/files", ok({"files": []}))
    result = await run(runtime_for(google), "google.drive.search", args)
    assert len(google.requests) == 1
    assert result.text.endswith(NO_MATCH["drive"])


@pytest.mark.asyncio
async def test_a_kind_search_that_finds_something_makes_one_request():
    google = FakeGoogle().on("GET", "/drive/v3/files", ok({"files": [TEXT_NOTE]}))
    result = await run(
        runtime_for(google), "google.drive.search", {"query": "ghi chú", "kind": "any"}
    )
    assert len(google.requests) == 1
    assert "1 file(s) matched." in result.text and NO_MATCH["drive"] not in result.text


@pytest.mark.asyncio
async def test_an_empty_gmail_search_says_there_is_no_id_to_read():
    google = FakeGoogle().on("GET", "/gmail/v1/users/me/messages", ok({}))
    result = await run(runtime_for(google), "google.gmail.search", {"query": "x"})
    assert result.text.endswith(NO_MATCH["gmail"])


def test_only_a_google_read_not_found_changes_the_failed_text():
    read = SimpleNamespace(
        effect="R", slot="connector", name="google.drive.read_export"
    )
    assert failed_text(read, "google_not_found") == FAILED_NOT_FOUND
    assert failed_text(read, "google_forbidden") == "Tool failed."
    assert failed_text(read) == "Tool failed."
    mcp = SimpleNamespace(effect="R", slot="connector", name="mcp.git.log")
    assert failed_text(mcp, "google_not_found") == "Tool failed."
    assert (
        failed_text(SimpleNamespace(effect="R"), "google_not_found") == "Tool failed."
    )
    action = SimpleNamespace(effect="A", slot="connector", name="google.docs.create")
    assert failed_text(action, "google_not_found") == FAILED_ACTION
    assert "never guess" in FAILED_NOT_FOUND


@pytest.mark.asyncio
async def test_the_model_reads_the_not_found_guidance_after_a_bad_id():
    owner = uuid4()
    turn = FakeTurn(manifest(owner), fail="google_not_found")
    registry = ToolRegistry(
        ReadyTools(), owner, connectors=turn, connector_names=("google.sheets.read",)
    )
    inference = Scripted(
        [call("google.sheets.read", {"file_id": "1A2B3C4D5E6F7G8H9I0J"}), answer("x")]
    )
    result = await AgentLoop(inference, registry, mode="auto").run(
        [{"role": "user", "content": "đọc google sheets"}]
    )
    observation = result.observations[-1]
    assert observation.state == "failed" and observation.code == "google_not_found"
    assert FAILED_NOT_FOUND in observation.text
