"""ADR-221 §4.3 (PR 2): a turn's project files are queued for indexing only with auto-index on."""

import inspect
import logging
from types import SimpleNamespace
from uuid import UUID

import pytest

from apps.harness import routes

OWNER = UUID("00000000-0000-0000-0000-0000000000a1")
TEXT = UUID("00000000-0000-0000-0000-0000000000c1")
PDF = UUID("00000000-0000-0000-0000-0000000000c2")
IMAGE = UUID("00000000-0000-0000-0000-0000000000c3")
BARE = UUID("00000000-0000-0000-0000-0000000000c4")
FOREIGN = UUID("00000000-0000-0000-0000-0000000000f0")


class Store:
    names = {TEXT: "ghi chú.txt", PDF: "BÁO CÁO.PDF", IMAGE: "ảnh.png", BARE: "README"}

    def __init__(self, touched=None):
        self.touched = touched

    def owned(self, owner, kind, file_id):
        if self.touched is not None:
            self.touched.append(file_id)
        if owner != OWNER or kind != "files" or file_id not in self.names:
            raise LookupError("file_not_found")
        return {"name": self.names[file_id]}


class Jobs:
    def __init__(self, enabled=True, error=None):
        self.enabled, self.error = enabled, error
        self.calls = []

    async def enqueue_scope(self, owner, file_ids, *, indexable=None):
        if self.error:
            raise self.error
        kept = [
            file_id for file_id in file_ids if indexable is None or indexable(file_id)
        ]
        self.calls.append((owner, kept))
        return len(kept)


def request_for(**state):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(**state)))


def body_for(project_ids, turn_ids=()):
    return routes.ChatInput(
        messages=[{"role": "user", "content": "Tóm tắt tài liệu dự án"}],
        rag_file_ids=list(turn_ids),
        project_file_ids=list(project_ids),
    )


@pytest.mark.asyncio
async def test_flag_off_touches_nothing():
    touched = []
    jobs = Jobs(enabled=False)
    request = request_for(index_jobs=jobs, artifact_store=Store(touched))
    assert await routes.queue_project_index(request, OWNER, body_for([TEXT, PDF])) == 0
    assert jobs.calls == [] and touched == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["no-request", "no-jobs", "no-store", "no-ids"])
async def test_missing_parts_are_a_no_op(case):
    jobs = Jobs()
    state = dict(index_jobs=jobs, artifact_store=Store())
    if case == "no-jobs":
        state["index_jobs"] = None
    if case == "no-store":
        state["artifact_store"] = None
    request = None if case == "no-request" else request_for(**state)
    body = body_for([] if case == "no-ids" else [TEXT], turn_ids=[PDF])
    assert await routes.queue_project_index(request, OWNER, body) == 0
    assert jobs.calls == []


@pytest.mark.asyncio
async def test_only_owned_indexable_project_files_are_queued():
    jobs = Jobs()
    request = request_for(index_jobs=jobs, artifact_store=Store())
    body = body_for([TEXT, FOREIGN, IMAGE, PDF, BARE], turn_ids=[IMAGE])
    assert await routes.queue_project_index(request, OWNER, body) == 2
    # The turn's own ids were queued at upload; only the project ids are considered here.
    assert jobs.calls == [(OWNER, [TEXT, PDF])]


@pytest.mark.asyncio
async def test_another_owner_queues_nothing():
    jobs = Jobs()
    request = request_for(index_jobs=jobs, artifact_store=Store())
    other = UUID("00000000-0000-0000-0000-0000000000a2")
    assert await routes.queue_project_index(request, other, body_for([TEXT, PDF])) == 0
    assert jobs.calls == [(other, [])]


@pytest.mark.asyncio
async def test_a_queue_error_never_fails_the_turn_and_logs_no_names(caplog):
    caplog.set_level(logging.WARNING)
    jobs = Jobs(error=RuntimeError("ghi chú.txt"))
    request = request_for(index_jobs=jobs, artifact_store=Store())
    assert await routes.queue_project_index(request, OWNER, body_for([TEXT])) == 0
    lines = [r.getMessage() for r in caplog.records]
    assert lines == [
        f"product_project_index_queue_failed owner_id={OWNER} error=RuntimeError"
    ]


def test_indexable_file_reads_the_stored_name_only():
    store = Store()
    assert routes.indexable_file(store, OWNER, TEXT) is True
    assert routes.indexable_file(store, OWNER, PDF) is True  # upper-case suffix
    assert routes.indexable_file(store, OWNER, IMAGE) is False
    assert routes.indexable_file(store, OWNER, BARE) is False
    assert routes.indexable_file(store, OWNER, FOREIGN) is False


def test_both_chat_routes_queue_project_files_before_the_turn():
    # The frames of a streamed turn begin only after its request was validated.
    streamed = inspect.getsource(routes.turn_frames) + inspect.getsource(
        routes.turn_events
    )
    for source in (inspect.getsource(routes.chat), streamed):
        assert source.count("await queue_project_index(request, owner, body)") == 1
        # After the request is validated and before the answer runs.
        assert source.index("chat_options(") < source.index("queue_project_index")


@pytest.mark.asyncio
async def test_the_turn_scope_is_unchanged_by_queueing():
    """A file queued this turn is not active, so rag_scope drops it exactly as before."""

    class IndexStates:
        def active_ids(self, owner, file_ids):
            return ()

    jobs = Jobs()
    request = request_for(
        index_jobs=jobs,
        artifact_store=Store(),
        retrieval_service=object(),
        index_service=IndexStates(),
    )
    request.state = SimpleNamespace()
    body = body_for([TEXT])
    await routes.queue_project_index(request, OWNER, body)
    assert routes.rag_scope(request, OWNER, body) == ()


def test_chat_stream_queues_project_files_while_the_turn_holds_the_core_slot(
    auth_settings, tmp_path, monkeypatch
):
    """End to end: /chat/stream queues only after acquire(), so no job races the turn."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.harness.main import compose
    from tests.test_harness_chat_stream import STREAM, frames
    from tests.test_product_harness import FixtureInference, bearer, fixture_assets

    seen = []

    async def record(request, owner, body):
        admission = request.app.state.product_harness.admission
        seen.append((admission.in_use(), list(body.project_file_ids)))
        return 0

    monkeypatch.setattr(routes, "queue_project_index", record)
    inference = FixtureInference()
    app = compose(FastAPI(), inference=inference, asset_root=fixture_assets(tmp_path))
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        response = client.post(
            STREAM,
            headers=bearer(auth_settings),
            json={
                "messages": [{"role": "user", "content": "Tóm tắt tài liệu dự án"}],
                "project_file_ids": [str(TEXT)],
            },
        )
        assert client.app.state.product_harness.admission.in_use() is False
    assert response.status_code == 200
    assert frames(response.text)[-1] == ("message", "[DONE]")
    assert seen == [(True, [TEXT])]


def test_chat_stream_that_never_gets_the_slot_queues_nothing(
    auth_settings, tmp_path, monkeypatch
):
    """A busy turn (inference_busy) never reaches the project-file queue."""
    import asyncio

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.harness.main import compose
    from tests.test_harness_chat_stream import STREAM, frames
    from tests.test_product_harness import FixtureInference, bearer, fixture_assets

    seen = []

    async def record(request, owner, body):
        seen.append(body.project_file_ids)
        return 0

    monkeypatch.setattr(routes, "queue_project_index", record)
    monkeypatch.setattr(routes, "ADMISSION_SECONDS", 0.05)
    app = compose(
        FastAPI(), inference=FixtureInference(), asset_root=fixture_assets(tmp_path)
    )
    with TestClient(
        app, base_url="http://127.0.0.1:7090", client=("127.0.0.1", 49001)
    ) as client:
        lock = client.app.state.product_harness.admission

        async def hold():
            await lock.acquire(whole=True)

        client.portal.call(hold)
        try:
            response = client.post(
                STREAM,
                headers=bearer(auth_settings),
                json={
                    "messages": [{"role": "user", "content": "Hi"}],
                    "project_file_ids": [str(TEXT)],
                },
            )
        finally:
            client.portal.call(lambda: asyncio.sleep(0))
            lock.release(whole=True)
    kind, data = frames(response.text)[-1]
    assert kind == "error" and '"inference_busy"' in data
    assert seen == []
