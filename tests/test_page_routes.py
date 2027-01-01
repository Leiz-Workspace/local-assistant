"""Test the route that counts read pages, and how the app opens, sweeps and closes the page store."""

import logging
import time
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_harness_api_keys import TUNNEL, enable, key_file, mint
from test_harness_artifacts import (
    BASE,
    PREFIX,
    bearer,
    client_for,
    code,
    fixture_assets,
    principal,
    state_dir,
)
from test_harness_attachments import (
    URL,
    MockCore,
    VisionInference,
    isolated_model,
    needs_bwrap,
    upload_headers,
)
from test_page_probe import FULL, add_page, saved
from pypdf import PdfWriter

from apps.api.core import deployment
from apps.harness import api_keys, gpu_broker, page_jobs
from apps.harness.main import compose, open_page_store
from src.infrastructure.page_store import PageStore

__all__ = ["isolated_model", "key_file"]
SECRET = "Hợp đồng riêng tư"


@pytest.fixture(autouse=True)
def held(monkeypatch):
    """Keep the worker from reading: a measurement runs."""
    monkeypatch.setattr(
        gpu_broker, "measurement_refusal", lambda root: "measurement_lock_held"
    )


def keep(client, owner, pages=3, content=b"%PDF-1.4 scan", record=True):
    """Keep a file and open a record of scans for it."""
    store = client.app.state.artifact_store
    row = store.put(owner, content, name="Mật.pdf", kind="files", source="upload")
    if record:
        items = [dict(n=n, why="no_text") for n in range(1, pages + 1)]
        store.pages.open_record(owner, row["sha256"], "pdf", pages, pages, items, [])
    return row


def ask(client, settings, identifier, index=0):
    """Ask for the pages of one file as one principal."""
    return client.get(
        f"{PREFIX}/files/{identifier}/pages", headers=bearer(settings, index)
    )


def test_the_route_counts_pages_and_shows_no_text(auth_settings, tmp_path):
    """The owner sees the counts and the state, and nothing of what was read."""
    with client_for(tmp_path) as client:
        owner = principal(auth_settings)
        row = keep(client, owner)
        client.app.state.artifact_store.pages.save_page(
            owner, row["sha256"], dict(n=1, state="read", text=SECRET)
        )
        response = ask(client, auth_settings, row["id"])
        assert response.status_code == 200
        assert response.json() == dict(
            total=3, scanned=3, read=1, unreadable=0, over_limit=0, state="waiting"
        )
        assert response.headers["cache-control"] == "private, no-store"


def test_foreign_unknown_and_deleted_files_look_the_same(auth_settings, tmp_path):
    """Nobody learns whether another owner has a file."""
    with client_for(tmp_path) as client:
        row = keep(client, principal(auth_settings))
        foreign = ask(client, auth_settings, row["id"], index=1)
        unknown = ask(client, auth_settings, uuid4(), index=1)
        shown = client.get(
            f"{PREFIX}/files/{uuid4()}", headers=bearer(auth_settings, 1)
        )
        assert {r.status_code for r in (foreign, unknown, shown)} == {404}
        assert foreign.json() == unknown.json() == shown.json()
        path = f"{PREFIX}/files/{row['id']}"
        assert client.delete(path, headers=bearer(auth_settings)).status_code == 200
        assert ask(client, auth_settings, row["id"]).json() == unknown.json()
        assert client.get(path + "/pages").status_code == 401


def test_a_file_without_a_record_has_no_pages(auth_settings, tmp_path):
    """A poller stops at a 404."""
    with client_for(tmp_path) as client:
        row = keep(client, principal(auth_settings), record=False)
        response = ask(client, auth_settings, row["id"])
        assert (response.status_code, code(response)) == (404, "file_pages_not_found")


def test_a_file_waiting_for_its_first_examination_is_not_a_404(auth_settings, tmp_path):
    """A poller goes on asking until the worker has looked at a file from before it."""
    with client_for(tmp_path) as client:
        jobs = client.app.state.page_jobs
        row = keep(client, principal(auth_settings), record=False)
        other = keep(client, principal(auth_settings), content=b"b", record=False)
        jobs.want(principal(auth_settings), row["id"])
        response = ask(client, auth_settings, row["id"])
        assert response.status_code == 200
        assert response.json() == dict(
            total=0, scanned=0, read=0, unreadable=0, over_limit=0, state="waiting"
        )
        assert ask(client, auth_settings, other["id"]).status_code == 404
        # Nobody learns that another owner's file waits.
        assert ask(client, auth_settings, row["id"], index=1).status_code == 404


def test_a_key_reaches_only_its_own_files(tmp_path, monkeypatch, key_file):
    """The route is open to apps with a key, each for its own files."""
    key, record = mint(key_file)
    other, _ = mint(key_file, name="other")
    enable(monkeypatch, key_file)
    path = f"{api_keys.API}/files/{api_keys.SAMPLE_ID}/pages"
    assert api_keys.allowed("GET", path)
    assert not api_keys.allowed("DELETE", path)
    with client_for(tmp_path) as client:
        row = keep(client, record.principal)
        path = f"{PREFIX}/files/{row['id']}/pages"
        mine = client.get(path, headers={**TUNNEL, "X-API-Key": key})
        assert mine.status_code == 200 and mine.json()["scanned"] == 3
        theirs = client.get(path, headers={**TUNNEL, "X-API-Key": other})
        assert theirs.status_code == 404


def test_the_app_reads_on_after_a_restart_and_closes_in_order(
    auth_settings, tmp_path, monkeypatch, caplog
):
    """The worker runs only between start and stop, and the stores close after it."""
    caplog.set_level(logging.INFO)
    order = []
    for kind in (page_jobs.PageJobs, PageStore):

        def noted(self, close=kind.close, label=kind.__name__):
            """Note the order."""
            order.append(label)
            return close(self)

        monkeypatch.setattr(kind, "close", noted)
    with client_for(tmp_path) as client:
        app = client.app
        row = keep(client, principal(auth_settings))
        jobs = app.state.page_jobs
        assert jobs.store is app.state.artifact_store.pages
        assert jobs.slot is app.state.attachment_slot
        assert not jobs._worker.done()
    assert jobs._worker.done() and app.state.page_jobs is None
    assert order == ["PageJobs", "PageStore"]
    with client_for(tmp_path) as client:
        assert ask(client, auth_settings, row["id"]).json()["scanned"] == 3
        assert (tmp_path / "state-pages").stat().st_mode & 0o777 == 0o700


def test_records_of_files_no_longer_kept_are_swept_at_the_start(
    auth_settings, tmp_path
):
    """Both kinds of kept item count; a damaged entry in the file store stops the sweep."""
    owner = principal(auth_settings)
    with client_for(tmp_path) as client:
        store = client.app.state.artifact_store
        row = keep(client, owner)
        made = store.put(owner, b"%PDF made", name="b.pdf")
        for digest in (made["sha256"], "c" * 64):
            store.pages.open_record(owner, digest, "pdf", 1, 1, [], [])
    damaged = tmp_path / "state" / "files" / str(owner) / f"{uuid4()}.json"
    damaged.write_text("{}")
    with client_for(tmp_path) as client:
        assert len(client.app.state.artifact_store.pages.records()) == 3
    damaged.unlink()
    with client_for(tmp_path) as client:
        left = client.app.state.artifact_store.pages.records()
        assert {item["sha256"] for item in left} == {row["sha256"], made["sha256"]}


def test_a_page_store_that_cannot_be_opened_does_not_stop_the_app(
    auth_settings, tmp_path, caplog
):
    """The app runs as before, without saved pages."""
    (tmp_path / "state-pages").write_text("in the way")
    with client_for(tmp_path) as client:
        assert client.app.state.page_jobs is None
        assert client.app.state.artifact_store.pages is None
        row = keep(client, principal(auth_settings), record=False)
        assert ask(client, auth_settings, row["id"]).status_code == 404
        listed = client.get(PREFIX + "/files", headers=bearer(auth_settings))
        assert listed.status_code == 200
    assert "product_page_store_disabled code=page_store_unavailable" in caplog.text
    assert str(tmp_path) not in caplog.text


def test_a_failed_sweep_leaves_the_store_open(tmp_path, monkeypatch, caplog):
    """Old records may stay; the pages are still served."""
    with client_for(tmp_path) as client:
        artifacts = client.app.state.artifact_store

        def fail(self, kept):
            """The disk fails."""
            raise OSError("private")

        monkeypatch.setattr(PageStore, "sweep", fail)
        pages = open_page_store(artifacts, tmp_path / "other", "core")
        assert artifacts.pages is pages
        pages.close()
    assert "product_page_sweep_failed error=OSError" in caplog.text


@pytest.mark.usefixtures("text_only_unrestricted")
def test_without_vision_saved_pages_are_served_but_none_is_read(
    auth_settings, tmp_path, monkeypatch
):
    """A profile that may not read pictures has the store and no worker."""
    monkeypatch.setenv("AEVRA_PROFILE", "unrestricted")
    monkeypatch.setenv("AEVRA_ALLOW_TESTING_PROFILE", "1")
    deployment.reset_for_tests()
    with client_for(tmp_path) as client:
        assert client.app.state.page_jobs is None
        row = keep(client, principal(auth_settings))
        assert ask(client, auth_settings, row["id"]).json()["state"] == "done"


def test_without_a_state_directory_there_is_no_store(auth_settings, tmp_path):
    """Nothing is kept, so nothing is read later."""
    with client_for(tmp_path, state=False) as client:
        assert client.app.state.page_jobs is None
        assert ask(client, auth_settings, uuid4()).status_code == 503
    assert not list(tmp_path.glob("*-pages"))


def test_the_reader_is_named_after_all_that_shapes_a_page(tmp_path):
    """The parts are those the page store's test pins."""
    from apps.api.services.vision_ocr import PAGE_MAX_TOKENS, PROMPT
    from apps.harness.picture_description import QUESTION
    from src.application.services.ocr_contract import vision_response_schema
    from src.infrastructure.page_store import reader_version

    with client_for(tmp_path) as client:
        reader = client.app.state.artifact_store.pages.reader
    parts = (PROMPT, vision_response_schema(), PAGE_MAX_TOKENS, QUESTION)
    assert reader == reader_version(*parts, "150dpi-2000px", "qwen3.5-9b-core")


@needs_bwrap
def test_an_upload_is_read_in_the_background_from_end_to_end(
    auth_settings, tmp_path, monkeypatch
):
    """The real route, sandboxes, worker and stores; only the model is a mock."""
    monkeypatch.setattr(gpu_broker, "measurement_refusal", lambda root: None)
    core = MockCore(
        reply={"text": SECRET, "tables": [], "uncertain_regions": []},
    )
    app = compose(
        FastAPI(),
        inference=VisionInference(core),
        asset_root=fixture_assets(tmp_path),
        history_dir=state_dir(tmp_path),
    )
    writer = PdfWriter()
    for _ in range(6):
        add_page(writer, FULL)
    headers = upload_headers(auth_settings, "scan.pdf")
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        sent = client.post(
            URL,
            content=saved(writer),
            headers={**headers, "X-Aevra-Pages": "background"},
        )
        assert sent.status_code == 200 and sent.json()["vlm_pages"] == []
        file_id = sent.json()["file_id"]
        limit = time.monotonic() + 60
        view = ask(client, auth_settings, file_id).json()
        while view["state"] != "done" and time.monotonic() < limit:
            time.sleep(0.05)
            view = ask(client, auth_settings, file_id).json()
        assert view == dict(
            total=6, scanned=6, read=6, unreadable=0, over_limit=0, state="done"
        )
        assert len(core.calls) == len(core.described) == 6
        store = app.state.artifact_store
        owner = principal(auth_settings)
        row = store.get(owner, UUID(file_id), "files")
        texts = store.pages.texts(owner, row["sha256"])
        assert all(SECRET in page["text"] for page in texts.values())
        assert all(core.description in page["text"] for page in texts.values())
