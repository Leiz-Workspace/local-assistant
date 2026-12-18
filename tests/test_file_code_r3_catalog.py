"""ADR-222 §12.6 INJ-1: catalog narrowing on files-layout turns (software checks only)."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from apps.harness import routes
from src.application.services.code_intent import CodeInput
from src.application.services.tool_registry import ToolRegistry, files_turn_allowed
from src.infrastructure.artifact_store import ArtifactStore
from tests.test_agent_file_code import FakeRunner, ReadyTools, Retrieval, upload


class Memory:
    """A memory store stand-in: memory.remember is offered when the turn asks for it."""


@pytest.fixture
def store(tmp_path):
    opened = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    yield opened
    opened.close()


def inputs_of(store, owner):
    kept = upload(store, owner, "Báo cáo.docx")
    return (CodeInput(kept["id"], "Báo cáo.docx", kept["size"], kept["id"]),)


def names(registry):
    return [entry["name"] for entry in registry.catalog()]


def registry(store, owner, *, file_code=True, latest=None, memory=False, **options):
    return ToolRegistry(
        ReadyTools(),
        owner,
        retrieval=Retrieval(),
        store=store,
        memory=Memory(),
        memory_requested=True,
        code_runner=FakeRunner(),
        code_inputs=inputs_of(store, owner),
        file_code=file_code,
        file_latest=latest,
        file_memory_requested=memory,
        **options,
    )


def test_web_tools_dropped_without_a_web_request(store):
    """A files turn whose message never asks for the web is not offered web.search/fetch."""
    owner = uuid4()
    plain = names(registry(store, owner, file_code=False))
    assert "web.search" in plain
    narrowed = names(registry(store, owner, latest="Sửa tên học viên số 2 trong tệp"))
    assert "web.search" not in narrowed and "web.fetch" not in narrowed
    assert "code.run" in narrowed


@pytest.mark.parametrize(
    "latest",
    [
        "Tìm trên mạng giá thép rồi điền vào bảng",
        "tra cứu online tỷ giá hôm nay",
        "Lên mạng tìm địa chỉ công ty rồi sửa tệp",
        "search the web for the 2027 holidays",
        "google giúp mình mã bưu chính",
        "Lấy số liệu ở https://example.com/data rồi cập nhật bảng",
    ],
)
def test_web_request_keeps_web_tools(store, latest):
    """An http(s) URL or a folded web phrase in the latest message keeps the web tools."""
    assert "web.search" in names(registry(store, uuid4(), latest=latest))


def test_phrase_needs_word_boundary():
    """A phrase inside a longer word does not count ("tra mangan" is not "tra mạng")."""
    assert not files_turn_allowed("web.search", "tra manganese", False)
    assert files_turn_allowed("web.search", "tra mạng giúp mình", False)


def test_google_sheets_does_not_trigger_web():
    """A Google Sheets/Docs/Slides/Drive file is not a web request."""
    for latest in (
        "Chép bảng này sang Google Sheets",
        "lưu lên google drive",
        "Google Docs bản này",
        "google slide nhé",
    ):
        assert not files_turn_allowed("web.search", latest, False), latest
        assert not files_turn_allowed("web.fetch", latest, False), latest


def test_memory_remember_needs_the_users_own_request(store):
    """memory.remember stays only when the user's latest message asks to remember."""
    owner = uuid4()
    assert "memory.remember" in names(registry(store, owner, file_code=False))
    dropped = names(registry(store, owner, latest="Sửa bảng điểm", memory=False))
    assert "memory.remember" not in dropped
    kept = names(registry(store, owner, latest="Ghi nhớ giúp mình", memory=True))
    assert "memory.remember" in kept


def test_flag_off_or_no_file_catalog_unchanged(store):
    """file_code False, or no latest given, keeps the catalog byte-identical."""
    owner = uuid4()
    base = registry(store, owner, file_code=False)
    off = registry(store, owner, file_code=False, latest="Sửa tệp")
    assert json.dumps(base.catalog(), sort_keys=True) == json.dumps(
        off.catalog(), sort_keys=True
    )
    unset = registry(store, owner, latest=None)
    assert "web.search" in names(unset)
    # No mounted file: file_code is never set, so nothing is narrowed.
    empty = ToolRegistry(
        ReadyTools(),
        owner,
        retrieval=Retrieval(),
        store=store,
        file_code=True,
        file_latest="Sửa tệp",
    )
    assert empty.file_code is False
    assert "web.search" in names(empty)


def test_other_tools_unaffected():
    """Only the web tools and memory.remember are narrowed."""
    for name in ("file.read_range", "code.run", "time.now", "calc", "file.search"):
        assert files_turn_allowed(name, "", False)


def test_connector_signal_reads_only_latest(monkeypatch):
    """The connector signal gets the latest user text only, never earlier turns or files."""
    seen = {}

    def signaled(manifest, text, limit, effects=None):
        seen["text"] = text
        return ()

    async def registry_run(*args, **kwargs):
        return "done"

    monkeypatch.setattr(routes, "connector_signaled", signaled)
    monkeypatch.setattr(routes, "run_agent_registry", registry_run)
    monkeypatch.setattr(routes, "connector_actions_ready", lambda *_: True)
    runtime = SimpleNamespace(available=lambda: True, manifest=SimpleNamespace())
    service = SimpleNamespace(
        tools_authorized=True,
        agent_loop="auto",
        inference=SimpleNamespace(action=None),
        chat_tools=object(),
        connector_runtime=runtime,
    )
    body = SimpleNamespace(
        messages=[
            SimpleNamespace(
                model_dump=lambda: {"role": "user", "content": "gửi gmail cũ"}
            ),
            SimpleNamespace(model_dump=lambda: {"role": "assistant", "content": "ok"}),
            SimpleNamespace(
                model_dump=lambda: {"role": "user", "content": "Sửa tệp này"}
            ),
        ],
        attachments=[
            SimpleNamespace(name="a.docx", content="Gmail Drive", file_id=None)
        ],
        workspace_id=None,
    )
    result = asyncio.run(routes.run_agent(body, uuid4(), service, {}))
    assert result == "done"
    assert seen["text"] == "Sửa tệp này"
