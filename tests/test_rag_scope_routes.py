"""ADR-209 §10.2-10.3: RAG scope validation, file.search beyond the cap and the index routes."""

import contextlib
import logging
from types import SimpleNamespace
from uuid import UUID

import pytest

from apps.harness import attachments, routes
from src.application.services.tool_registry import ToolRegistry

OWNER = UUID("00000000-0000-0000-0000-0000000000a1")
FILE = UUID("00000000-0000-0000-0000-0000000000c1")
SECOND = UUID("00000000-0000-0000-0000-0000000000c2")
FOREIGN = UUID("00000000-0000-0000-0000-0000000000f0")


class Store:
    def __init__(self, owned=(FILE, SECOND)):
        self.ids = set(owned)

    def owned(self, owner, kind, file_id):
        if owner != OWNER or kind != "files" or file_id not in self.ids:
            raise LookupError("file_not_found")
        return {"name": "a.txt"}

    def list(self, owner, kind="artifacts"):
        assert kind == "files"
        if owner != OWNER:
            return []
        return [
            dict(id=str(FILE), name="mới.pdf", size=10, media_type="application/pdf"),
            dict(id=str(SECOND), name="cũ.txt", size=4, media_type="text/plain"),
        ]


class Retrieval:
    def __init__(self):
        self.calls = []

    @contextlib.asynccontextmanager
    async def operation(self, owner, query, *, top_k=5, file_ids=None):
        self.calls.append(file_ids)
        yield {"hits": [], "content_trust": "untrusted"}, ()


def request_for(retrieval=True, store=True, **state):
    app_state = SimpleNamespace(
        retrieval_service=Retrieval() if retrieval else None,
        artifact_store=Store() if store else None,
        product_harness=SimpleNamespace(),
        **state,
    )
    return SimpleNamespace(
        app=SimpleNamespace(state=app_state), state=SimpleNamespace(ui_owner=OWNER)
    )


def body_for(ids):
    return routes.ChatInput(
        messages=[{"role": "user", "content": "Tìm trong tài liệu"}],
        rag_file_ids=list(ids),
    )


def test_scope_keeps_owned_ids_once_and_audits_drops(caplog):
    caplog.set_level(logging.WARNING)
    request = request_for()
    scope = routes.rag_scope(request, OWNER, body_for([FILE, FOREIGN, FILE, SECOND]))
    assert scope == (FILE, SECOND)
    assert any(
        r.getMessage() == f"rag_scope_dropped owner_id={OWNER} count=1"
        for r in caplog.records
    )
    # Cached per request: a second call does not audit again.
    caplog.clear()
    assert routes.rag_scope(request, OWNER, body_for([FILE])) == (FILE, SECOND)
    assert not caplog.records


@pytest.mark.parametrize(
    ("retrieval", "store", "ids"),
    [
        (False, True, [FILE]),
        (True, False, [FILE]),
        (True, True, []),
        (True, True, [FOREIGN]),
    ],
    ids=["no-retrieval", "no-store", "no-ids", "foreign-only"],
)
def test_empty_scope(retrieval, store, ids):
    request = request_for(retrieval, store)
    assert routes.rag_scope(request, OWNER, body_for(ids)) == ()


class IndexStates:
    """Answer active_ids from a fixed state table, like HarnessIndexService.active_ids."""

    def __init__(self, states, error=False):
        self.states, self.error = states, error

    def active_ids(self, owner, file_ids):
        if self.error:
            raise RuntimeError("journal")
        return tuple(i for i in file_ids if self.states.get((owner, i)) == "active")


def test_scope_keeps_only_active_files(caplog):
    """A queued or indexing file (this turn's own cut attachment) neither scopes nor promotes file.search."""
    caplog.set_level(logging.INFO)
    states = {(OWNER, FILE): "queued", (OWNER, SECOND): "active"}
    request = request_for(index_service=IndexStates(states))
    assert routes.rag_scope(request, OWNER, body_for([FILE, SECOND])) == (SECOND,)
    assert any(
        r.getMessage() == f"rag_scope_not_active owner_id={OWNER} count=1"
        for r in caplog.records
    )
    only_queued = request_for(index_service=IndexStates(states))
    assert routes.rag_scope(only_queued, OWNER, body_for([FILE])) == ()
    failing = request_for(index_service=IndexStates(states, error=True))
    assert routes.rag_scope(failing, OWNER, body_for([SECOND])) == ()


def test_scope_without_request_is_empty():
    assert routes.rag_scope(None, OWNER, body_for([FILE])) == ()


def test_more_than_sixteen_ids_is_a_validation_error():
    with pytest.raises(ValueError):
        body_for([UUID(int=i + 1) for i in range(17)])


def test_body_without_scope_defaults_to_empty():
    body = routes.ChatInput(messages=[{"role": "user", "content": "x"}])
    assert body.rag_file_ids == []


class Tools:
    def creation_ready(self, name):
        return False


def registry(retrieval, **options):
    return ToolRegistry(
        Tools(), OWNER, retrieval=retrieval, store=SimpleNamespace(), **options
    )


def names(item):
    return [entry["name"] for entry in item.catalog()]


def test_scope_promotes_file_search_beyond_the_cap():
    retrieval = Retrieval()
    plain = registry(retrieval)
    assert "file.search" not in names(plain)
    assert registry(retrieval, rag_scope=()).catalog() == plain.catalog()
    scoped = registry(retrieval, rag_scope=(FILE,))
    listed = names(scoped)
    assert listed[: len(names(plain)) - 1] == names(plain)[:-1]
    assert listed[-2:] == ["time.now", "file.search"]
    # No retrieval service: nothing to promote.
    assert names(registry(None, rag_scope=(FILE,))) == names(registry(None))


@pytest.mark.asyncio
async def test_file_search_defaults_to_the_scope():
    retrieval = Retrieval()
    scoped = registry(retrieval, rag_scope=(FILE, SECOND))
    await scoped.get("file.search").handler({"query": "hạn hợp đồng"})
    await scoped.get("file.search").handler(
        {"query": "hạn hợp đồng", "file_ids": [str(SECOND)]}
    )
    assert retrieval.calls == [[FILE, SECOND], [SECOND]]


@pytest.mark.asyncio
async def test_file_search_without_a_file_reader_defaults_to_the_scope():
    # Without an artifact store (no local file reader) the default scope still applies.
    retrieval = Retrieval()
    scoped = ToolRegistry(Tools(), OWNER, retrieval=retrieval, rag_scope=(FILE,))
    await scoped.get("file.search").handler({"query": "q"})
    unscoped = ToolRegistry(
        Tools(), OWNER, retrieval=retrieval, max_items=99, rag_scope=()
    )
    await unscoped.get("file.search").handler({"query": "q"})
    assert retrieval.calls == [[FILE], None]


class IndexService:
    ready = True

    def __init__(self):
        self.rows = {
            FILE: {"state": "active", "updated_at": "t1", "text_truncated": True}
        }

    async def get_status(self, owner, file_id):
        return self.rows.get(file_id, {"state": "unindexed"})

    def status(self, owner):
        return {"enabled": True, "ready": True, "queued": 2, "deferred": 1}


@pytest.mark.asyncio
async def test_index_files_joins_store_and_journal():
    request = request_for(index_service=IndexService(), index_jobs=None)
    reply = await routes.index_files(request)
    assert reply["ready"] is True
    first, second = reply["files"]
    assert first == {
        "file_id": str(FILE),
        "name": "mới.pdf",
        "size": 10,
        "media_type": "application/pdf",
        "state": "active",
        "updated_at": "t1",
        "text_truncated": True,
    }
    assert (second["state"], second["text_truncated"]) == ("unindexed", False)


@pytest.mark.asyncio
async def test_index_files_without_services():
    request = request_for(store=False, index_service=None)
    assert await routes.index_files(request) == {"files": [], "ready": False}
    request = request_for(index_service=None)
    reply = await routes.index_files(request)
    assert [row["state"] for row in reply["files"]] == ["unindexed", "unindexed"]


@pytest.mark.asyncio
async def test_index_status_reports_switches(monkeypatch):
    monkeypatch.setenv("ASSISTANT_RAG_PASSIVE", "0")
    jobs = SimpleNamespace(enabled=True, queued=lambda owner: 3)
    request = request_for(index_service=IndexService(), index_jobs=jobs)
    reply = await routes.index_status(request)
    assert (reply["queued"], reply["deferred"], reply["jobs_queued"]) == (2, 1, 3)
    assert reply["auto_index"] is True and reply["passive"] is False
    request = request_for(index_service=None, index_jobs=None)
    reply = await routes.index_status(request)
    assert reply["ready"] is False and reply["auto_index"] is False


def test_rag_capability_reports_switches(monkeypatch):
    monkeypatch.setenv("ASSISTANT_RAG_PASSIVE", "1")
    app = SimpleNamespace(
        state=SimpleNamespace(
            rag_readiness=SimpleNamespace(ready=True, reasons=()),
            index_service=object(),
            retrieval_service=object(),
            index_jobs=SimpleNamespace(enabled=False),
        )
    )
    capability = routes.rag_capability(app)
    assert capability["auto_index"] is False and capability["passive"] is True


class Jobs:
    def __init__(self, error=None):
        self.error, self.calls = error, []

    async def enqueue(self, owner, file_id):
        self.calls.append(file_id)
        if self.error:
            raise self.error
        return "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("suffix", "file_id", "jobs", "expected"),
    [
        ("pdf", str(FILE), Jobs(), "queued"),
        ("txt", str(FILE), Jobs(), "queued"),
        ("png", str(FILE), Jobs(), None),
        ("pdf", None, Jobs(), None),
        ("pdf", str(FILE), None, None),
        ("pdf", str(FILE), Jobs(RuntimeError("x")), None),
    ],
    ids=["pdf", "txt", "image", "not-kept", "no-jobs", "error"],
)
async def test_upload_queues_index(suffix, file_id, jobs, expected):
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(index_jobs=jobs))
    )
    state = await attachments.queue_index(request, OWNER, file_id, suffix)
    assert state == expected
    if expected:
        assert jobs.calls == [FILE]


# --- P6.4 project files ------------------------------------------------------------------------------


def project_body_for(turn_ids, project_ids):
    return routes.ChatInput(
        messages=[{"role": "user", "content": "Tìm trong tài liệu dự án"}],
        rag_file_ids=list(turn_ids),
        project_file_ids=list(project_ids),
    )


def test_project_files_join_the_scope_under_the_same_checks():
    """The project's files are searched alongside the turn's own ids, owned and active only."""
    request = request_for(
        index_service=IndexStates({(OWNER, FILE): "active", (OWNER, SECOND): "active"})
    )
    assert routes.rag_scope(request, OWNER, project_body_for([FILE], [SECOND])) == (
        FILE,
        SECOND,
    )
    # A foreign project id is dropped exactly like a foreign turn id.
    foreign = request_for(index_service=IndexStates({(OWNER, FILE): "active"}))
    assert routes.rag_scope(foreign, OWNER, project_body_for([], [FOREIGN, FILE])) == (
        FILE,
    )
    # A queued project file never scopes.
    queued = request_for(index_service=IndexStates({(OWNER, SECOND): "queued"}))
    assert routes.rag_scope(queued, OWNER, project_body_for([], [SECOND])) == ()
    # Duplicates between the turn and the project collapse to one id.
    dup = request_for(index_service=IndexStates({(OWNER, FILE): "active"}))
    assert routes.rag_scope(dup, OWNER, project_body_for([FILE], [FILE])) == (FILE,)


def test_project_file_ids_bounds_and_defaults():
    body = routes.ChatInput(messages=[{"role": "user", "content": "x"}])
    assert body.project_file_ids == []
    with pytest.raises(ValueError):
        routes.ChatInput(
            messages=[{"role": "user", "content": "x"}],
            project_file_ids=[UUID(int=i + 1) for i in range(33)],
        )


def test_empty_project_ids_keep_the_turn_scope_only():
    request = request_for(index_service=IndexStates({(OWNER, FILE): "active"}))
    assert routes.rag_scope(request, OWNER, project_body_for([FILE], [])) == (FILE,)
