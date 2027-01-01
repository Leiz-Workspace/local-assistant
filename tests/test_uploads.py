"""Send files in parts: broken parts, other people's ids, limits, cancelling, and reading them once."""

import asyncio
import hashlib
import io
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.harness import attachments, uploads
from apps.harness.service import HarnessError
from src.infrastructure import media_prepare
from tests.test_harness_attachments import (
    BASE,
    PREFIX,
    FakeJobs,
    code,
    drive,
    isolated_model,  # noqa: F401
    lifespan_client,
    make_app,
    needs_bwrap,
    open_stores,
    raw_scope,
    slowly,
    text_pdf,
)

URL = PREFIX + "/uploads"
GIB = 1024**3


class Hearer:
    """Stand in for the jobs that hear recordings: it keeps the stub and opens the record."""

    available = True

    def __init__(self, store):
        """Start with nothing accepted."""
        self.store, self.accepted, self.waiting = store, [], 0

    def queued_bytes(self, owner):
        """What this person already waits for."""
        return self.waiting

    def state(self, owner, sha256):
        """Say that it is being heard."""
        return "reading"

    def accept(self, owner, path, name, digest, found):
        """Take the file away and keep a small text in its place."""
        self.accepted.append((name, digest, found, path.stat().st_size))
        path.unlink()
        stub = f"SHA-256: {digest}\n".encode()
        row = self.store.put(
            owner, stub, name=name + ".txt", kind="files", source="upload", reuse=True
        )
        self.store.pages.open_record(
            owner, row["sha256"], found["kind"], 1, 0, [], [], found["seconds"]
        )
        return row


@pytest.fixture
def sending(auth_settings, tmp_path, monkeypatch):
    """An app that takes parts, and what its tests need; enter ``running`` for a client."""
    app, _ = make_app(tmp_path)
    monkeypatch.setattr(attachments, "free_bytes", lambda _: 100 * GIB)
    store = open_stores(tmp_path)

    class Running:
        """The app with its stores for the time of one test."""

        async def __aenter__(self):
            """Start the app and open a client."""
            self.context = app.router.lifespan_context(app)
            await self.context.__aenter__()
            app.state.artifact_store, app.state.page_jobs = store, FakeJobs()
            app.state.recording_jobs = Hearer(store)
            app.state.uploads = uploads.open_uploads(tmp_path / "state")
            self.client = await lifespan_client(app)
            return self

        async def __aexit__(self, *error):
            """Close all of it; no file may stay behind."""
            await self.client.aclose()
            await app.state.uploads.close()
            assert error[0] or list(self.folder.iterdir()) == []
            await self.context.__aexit__(None, None, None)

        folder = tmp_path / "state-media/uploads"
        settings, headers = auth_settings, auth_settings["headers"]

        async def post(self, path, *, who=0, **options):
            """One POST below /uploads."""
            options["headers"] = {**self.headers[who], **options.get("headers", {})}
            return await self.client.post(URL + path, **options)

        async def start(self, name, size, **options):
            """Announce a file and return the reply."""
            return await self.post("", json=dict(name=name, size=size), **options)

        async def sent(self, name, data, **options):
            """Announce and send a whole file; return the path of its id."""
            reply = await self.start(name, len(data), **options)
            assert reply.status_code == 200, reply.text
            path = "/" + reply.json()["id"]
            done = await self.post(path + "/0", content=data, **options)
            assert done.json() == {"received": len(data)}
            return path

        async def finish(self, path):
            """Ask for the outcome."""
            return await self.post(
                path + "/finish", headers={"X-Aevra-Pages": "background"}
            )

    running = Running()
    running.app, running.store = app, store
    yield running
    store.pages.close()
    store.close()


@needs_bwrap
@pytest.mark.asyncio
async def test_a_broken_part_goes_on_and_is_read_like_any_upload(sending):
    """What arrived counts, a wrong place is refused, and the answer is that of the old route."""
    data = text_pdf([["Alpha 123"], ["Beta"]])

    events = [
        {"type": "http.request", "body": data[:200], "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def broken():
        """Some of the file, then the line is cut."""
        return events.pop(0)

    async with sending as app:
        path = "/" + (await app.start("a.pdf", len(data))).json()["id"]
        scope = raw_scope(app.settings, "a.pdf", "application/pdf", len(data))
        scope.update(path=f"{URL}{path}/0", raw_path=f"{URL}{path}/0".encode())
        assert await drive(app.app, scope, broken) == 499
        early = await app.finish(path)
        assert (early.status_code, code(early)) == (409, "upload_offset_invalid")
        arrived = await app.client.get(URL + path, headers=app.headers[0])
        assert arrived.json() == {"received": 200}
        wrong = await app.post(path + "/0", content=data)
        assert (wrong.status_code, code(wrong)) == (409, "upload_offset_invalid")
        rest = await app.post(path + "/200", content=data[200:])
        assert rest.json() == {"received": len(data)}
        answer = (await app.finish(path)).json()
        assert "Alpha 123" in answer["content"] and answer["file_id"]
        assert answer["sha256"] == hashlib.sha256(data).hexdigest()
        # A lost answer can be asked for again, but the bytes are gone.
        assert list(app.folder.iterdir()) == []
        assert (await app.finish(path)).json() == answer
        plain = await app.client.post(
            PREFIX + "/attachments/extract",
            content=data,
            headers={
                **app.headers[0],
                "Content-Type": "application/pdf",
                "X-Aevra-Filename": "a.pdf",
                "X-Aevra-Pages": "background",
            },
        )
        assert plain.json() == {
            key: value for key, value in answer.items() if key != "shrunk_bytes"
        }


@pytest.mark.asyncio
async def test_a_hanging_part_gives_way_to_a_new_one(sending):
    """A connection that is gone without a word does not keep the client from going on."""
    async with sending as app:
        path = "/" + (await app.start("a.txt", 10)).json()["id"]
        hanging = asyncio.create_task(
            app.post(path + "/0", content=slowly(b"01234567", asyncio.Event()))
        )
        while (await app.client.get(URL + path, headers=app.headers[0])).json() != {
            "received": 4
        }:
            await asyncio.sleep(0.01)
        rest = await asyncio.wait_for(app.post(path + "/4", content=b"456789"), 5)
        assert rest.json() == {"received": 10}
        assert (await asyncio.wait_for(hanging, 5)).status_code == 499
        upload = app.app.state.uploads.items.popitem()[1]
        assert upload.digest.hexdigest() == hashlib.sha256(b"0123456789").hexdigest()
        app.app.state.uploads.remove(upload)


@pytest.mark.asyncio
async def test_foreign_and_oversized_parts_are_refused(sending, monkeypatch):
    """Nobody sees another person's upload, and no more is written than was declared."""
    async with sending as app:
        path = "/" + (await app.start("a.txt", 10)).json()["id"]
        for reply in (
            await app.post(path + "/0", content=b"x", who=1),
            await app.post(path + "/finish", who=1),
            await app.client.get(URL + path, headers=app.headers[1]),
            await app.client.delete(URL + path, headers=app.headers[1]),
            await app.post(f"/{uuid4()}/0", content=b"x"),
        ):
            assert (reply.status_code, code(reply)) == (404, "upload_not_found")
        over = await app.post(path + "/0", content=b"x" * 11)
        assert (over.status_code, code(over)) == (413, "attachment_upload_too_large")
        monkeypatch.setattr(attachments, "PART_BYTES", 5)
        over = await app.post(path + "/0", content=b"x" * 6)
        assert (over.status_code, code(over)) == (413, "attachment_upload_too_large")
        assert (app.folder / path[1:]).stat().st_mode & 0o777 == 0o600


@pytest.mark.asyncio
async def test_a_file_is_refused_before_a_byte_of_it(sending, monkeypatch):
    """Name, type, size, room and settings are judged at the start."""
    async with sending as app:
        app.app.state.recording_jobs.waiting = 3 * GIB
        for name, size, status, expected in (
            ("a/b.xyz", 5, 422, "invalid_filename"),
            ("a/b.mp3", 5, 422, "invalid_filename"),
            ("a.txt", 0, 422, "attachment_empty"),
            ("a.docx", 50 * 1024**2 + 1, 413, "attachment_upload_too_large"),
            ("a.pdf", 500 * 1024**2 + 1, 413, "attachment_upload_too_large"),
            ("a.mp4", GIB + 1, 413, "attachment_upload_too_large"),
        ):
            reply = await app.start(name, size)
            assert reply.status_code == status, (name, reply.text)
            assert code(reply) == expected
        odd = await app.post("", json=dict(name="Bí mật.mp3", size="5"))
        assert (odd.status_code, code(odd)) == (422, "upload_request_invalid")
        assert "Bí mật" not in odd.text
        assert list(app.folder.iterdir()) == []
        if media_prepare.tools_ready(media_prepare.MEDIA_TOOLS):
            assert (await app.start("a.mp4", GIB)).status_code == 200
            # Three waiting, one coming: the fifth GiB of this person is too much.
            assert code(await app.start("b.mp4", 1)) == "media_queue_full"
        app.app.state.recording_jobs.available = False
        assert code(await app.start("a.mp3", 5)) == "media_unavailable"


@pytest.mark.asyncio
async def test_the_disk_keeps_room_for_clips_after_all_open_uploads(
    sending, monkeypatch
):
    """The floor counts what everybody's open uploads will still bring."""
    if not media_prepare.tools_ready(media_prepare.PDF_TOOLS):
        pytest.skip("needs Ghostscript")
    monkeypatch.setattr(attachments, "free_bytes", lambda _: 45 * GIB + 700 * 1024**2)
    large = 400 * 1024**2
    async with sending as app:
        path = "/" + (await app.start("a.pdf", large)).json()["id"]
        full = await app.start("b.pdf", large, who=1)
        assert (full.status_code, code(full)) == (507, "media_disk_full")
        # An ordinary document may use the room it always could.
        assert (await app.start("c.docx", 1024**2, who=1)).status_code == 200
        await app.client.delete(URL + path, headers=app.headers[0])
        assert (await app.start("b.pdf", large, who=1)).status_code == 200


@pytest.mark.asyncio
async def test_a_person_has_three_places_and_old_leftovers_make_room(sending):
    """A fourth file waits, unless one of the others was left alone by a closed tab."""
    async with sending as app:
        paths = [(await app.start("a.txt", 5)).json()["id"] for _ in range(3)]
        busy = await app.start("a.txt", 5)
        assert (busy.status_code, code(busy)) == (429, "attachment_busy")
        assert (await app.start("a.txt", 5, who=1)).status_code == 200
        items = app.app.state.uploads.items
        left = next(row for row in items.values() if str(row.id) == paths[1])
        left.touched -= uploads.STALE_SECONDS
        assert (await app.start("a.txt", 5)).status_code == 200
        gone = await app.post(f"/{paths[1]}/0", content=b"01234")
        assert code(gone) == "upload_not_found" and not left.path.exists()


@pytest.mark.asyncio
async def test_slow_reading_answers_later_and_a_busy_server_reads_the_same_bytes(
    sending, monkeypatch
):
    """202 while it goes on, the refusal of a busy server, then the same file without sending it."""
    monkeypatch.setattr(uploads, "FINISH_SECONDS", 0.05)
    going, tries = asyncio.Event(), []

    async def extract(request, owner, service, source, name, *rest, **options):
        """Be busy at first, and slow after that."""
        tries.append((source.read(), request.headers["x-aevra-pages"]))
        if len(tries) == 1:
            raise HarnessError("attachment_busy", 429)
        await going.wait()
        return dict(name=name, content="xong", upload_bytes=5)

    monkeypatch.setattr(attachments, "extract_source", extract)
    async with sending as app:
        path = await app.sent("a.txt", b"01234")
        busy = await app.finish(path)
        assert (busy.status_code, code(busy)) == (429, "attachment_busy")
        for _ in range(2):
            working = await app.finish(path)
            assert working.status_code == 202
            assert working.json() == {"state": "working"}
        going.set()
        await asyncio.sleep(0.05)
        assert (await app.finish(path)).json()["content"] == "xong"
        assert tries == [(b"01234", "background")] * 2


@pytest.mark.asyncio
async def test_cancelling_ends_the_reading_and_removes_the_file(sending, monkeypatch):
    """DELETE while the file is read stops that work; an unexpected failure is finite."""
    ended, started = [], asyncio.Event()

    async def extract(*_, **__):
        """Work until somebody ends it."""
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(True)

    async def failing(*_, **__):
        """Fail in a way nobody expected."""
        raise RuntimeError("Bí mật")

    monkeypatch.setattr(attachments, "extract_source", extract)
    async with sending as app:
        path = await app.sent("a.txt", b"01234")
        finish = asyncio.create_task(app.finish(path))
        await started.wait()
        reply = await app.client.delete(URL + path, headers=app.headers[0])
        assert reply.status_code == 200 and ended == [True]
        assert code(await finish) == "upload_not_found"
        assert list(app.folder.iterdir()) == []
        monkeypatch.setattr(attachments, "extract_source", failing)
        path = await app.sent("a.txt", b"01234")
        for _ in range(2):
            reply = await app.finish(path)
            assert (reply.status_code, code(reply)) == (503, "attachments_unavailable")
        assert list(app.folder.iterdir()) == []


@needs_bwrap
@pytest.mark.asyncio
async def test_a_large_pdf_is_read_from_its_smaller_form(sending, monkeypatch):
    """The page learns both sizes, the smaller file is kept, and a second try shrinks no more."""
    if not media_prepare.tools_ready(media_prepare.PDF_TOOLS):
        pytest.skip("needs Ghostscript")
    from tests.test_media_prepare import picture_pdf

    source = picture_pdf(sending.folder.parent.parent / "in.pdf", 2, 400)
    data = source.read_bytes()
    monkeypatch.setattr(attachments, "MAX_UPLOAD_BYTES", len(data) - 1)
    shrink, calls = media_prepare.shrink_pdf, []

    async def counted(*arguments):
        """Count the runs of Ghostscript."""
        calls.append(arguments)
        return await shrink(*arguments)

    monkeypatch.setattr(media_prepare, "shrink_pdf", counted)
    monkeypatch.setattr(attachments, "EXTRACT_SLOT_SECONDS", 0.05)
    monkeypatch.setattr(attachments, "EXTRACTIONS", 1)
    async with sending as app:
        path = await app.sent("Bản quét.pdf", data)
        slot = attachments.upload_slot(app.app)
        await slot.acquire()
        assert code(await app.finish(path)) == "attachment_busy"
        slot.release()
        answer = (await app.finish(path)).json()
        assert len(calls) == 1
        assert answer["upload_bytes"] == len(data)
        assert answer["shrunk_bytes"] == answer["kept_size"] < len(data) / 2
        assert answer["pages"]["scanned"] == 2


@pytest.mark.asyncio
async def test_a_recording_is_handed_over_with_its_digest(sending):
    """The answer has the shape of every upload; the original goes to the one who hears it."""
    if not media_prepare.tools_ready(media_prepare.MEDIA_TOOLS):
        pytest.skip("needs ffmpeg")
    import wave

    sound = io.BytesIO()
    with wave.open(sound, "wb") as written:
        written.setnchannels(1)
        written.setsampwidth(2)
        written.setframerate(8000)
        written.writeframes(b"\0\0" * 8000 * 70)
    data = sound.getvalue()
    async with sending as app:
        path = await app.sent("Họp tổ.WAV", data)
        answer = (await app.finish(path)).json()
        [(name, digest, found, size)] = app.app.state.recording_jobs.accepted
        assert (name, size) == ("Họp tổ.wav", len(data))
        assert digest == answer["sha256"] == hashlib.sha256(data).hexdigest()
        assert found["kind"] == "audio" and found["seconds"] == 70
        assert answer["name"] == "Họp tổ.wav.txt" and answer["file_id"]
        assert "Aevra đang nghe tệp ghi âm" in answer["content"]
        assert answer["pages"]["state"] == "reading"
        assert answer["pages"]["recording"]["minutes"] == 1
        text = await app.sent("a.txt", b"hello")
        assert set((await app.finish(text)).json()) == set(answer)
        fake = await app.sent("a.mp3", "không phải nhạc".encode() * 99)
        reply = await app.finish(fake)
        assert (reply.status_code, code(reply)) == (415, "media_unreadable")
        assert list(app.folder.iterdir()) == []


def test_a_restart_empties_the_folder(tmp_path):
    """The owner of a file left there is not known any more."""
    folder = tmp_path / "state-media/uploads"
    folder.mkdir(parents=True, mode=0o700)
    folder.parent.chmod(0o700)
    folder.chmod(0o700)
    (folder / "left").write_bytes(b"x")
    (folder / "shrink-x").mkdir()
    assert uploads.open_uploads(tmp_path / "state") is not None
    assert list(folder.iterdir()) == []
    folder.chmod(0o755)
    assert uploads.open_uploads(tmp_path / "state") is None
    assert uploads.open_uploads(None) is None


def test_a_browser_behind_the_tunnel_may_use_every_route(
    auth_settings, tmp_path, monkeypatch
):
    """A tunnel session is refused PUT, so no route may need it; a key alone opens none."""
    from apps.harness import api_keys, tailnet
    from apps.harness.main import compose
    from tests.test_harness_tailnet import mint
    from tests.test_product_harness import FixtureInference, fixture_assets

    folder = tmp_path / "keys"
    folder.mkdir(mode=0o700)
    key, _ = mint(folder / "api-keys.json")
    monkeypatch.setenv(api_keys.ACCESS_ENV, "1")
    monkeypatch.setenv(api_keys.FILE_ENV, str(folder / "api-keys.json"))
    monkeypatch.setenv(api_keys.DOCS_ENV, "1")
    monkeypatch.delenv(tailnet.ACCESS_ENV, raising=False)
    monkeypatch.setattr(attachments, "sandbox_ready", lambda: True)
    monkeypatch.setattr(attachments, "free_bytes", lambda _: 100 * GIB)

    async def extract(*_, **__):
        """Answer without a sandbox."""
        return dict(content="xong")

    monkeypatch.setattr(attachments, "extract_source", extract)
    app = compose(
        FastAPI(), inference=FixtureInference(), asset_root=fixture_assets(tmp_path)
    )
    host = "random-words-here.trycloudflare.com"
    headers = {
        "Host": host,
        "X-Forwarded-For": "203.0.113.9",
        "X-Forwarded-Host": host,
        "X-Forwarded-Proto": "https",
        "Origin": "https://" + host,
        "X-Harness-UI": "1",
        "Sec-Fetch-Site": "same-origin",
    }
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49003)) as tunnel:
        app.state.uploads = uploads.open_uploads(tmp_path / "state")
        login = tunnel.post("/ui/session/key", headers=headers, json={"key": key})
        assert login.status_code == 200, login.text
        value = login.cookies["assistant_harness_session"]
        tunnel.cookies.clear()
        cookie = {**headers, "Cookie": f"assistant_harness_session={value}"}
        start = dict(name="a.txt", size=2)
        reply = tunnel.post(URL, headers=cookie, json=start)
        assert reply.status_code == 200, reply.text
        path = f"{URL}/{reply.json()['id']}"
        assert tunnel.post(path + "/0", headers=cookie, content=b"ab").is_success
        assert tunnel.get(path, headers=cookie).json() == {"received": 2}
        assert tunnel.post(path + "/finish", headers=cookie).is_success
        assert tunnel.delete(path, headers=cookie).is_success
        keyed = tunnel.post(URL, headers={"Authorization": f"Bearer {key}"}, json=start)
        assert keyed.status_code == 403
