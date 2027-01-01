"""Verify the file OCR route never sends a scanned page to a non-vision profile (ADR-201 D3)."""

import json

import httpx
import pytest

from apps.api.core import deployment
from apps.api.services import files as module
from apps.api.services import vision_ocr
from src.application.services.file_storage_policy import StoragePolicyError


class Journal:
    """Report one ready PNG file for every lookup."""

    async def get(self, owner_id, file_id):
        """Return a ready image row."""
        return {"state": "ready", "detected_media_type": "image/png"}


class Reader:
    """Stand in for the locked blob reader and record its cleanup."""

    def __init__(self):
        """Start open."""
        self.closed = False

    def verify_integrity(self, size, digest):
        """Accept the unchanged source."""

    def close(self):
        """Record that the borrowed reader was released."""
        self.closed = True


def file_service(reader):
    """Build a FileService around in-memory fakes without a database or blob root."""
    service = object.__new__(module.FileService)
    service.journal = Journal()
    service.active = set()
    service._active_depth = {}
    service.closing = False
    service._ocr_operations = 0

    async def open_download(owner_id, file_id):
        """Lend the fake reader with the row identity."""
        return {"actual_size_bytes": 1, "actual_sha256": "0" * 64}, reader

    service.open_download = open_download
    return service


def forbid_model(monkeypatch):
    """Fail on any HTTP client construction so the refusal provably precedes network I/O."""

    def forbidden(*arguments, **options):
        """Fail if the scanned page reaches the model client."""
        pytest.fail("vision HTTP client constructed under a non-vision profile")

    monkeypatch.setattr(vision_ocr.httpx, "AsyncClient", forbidden)


@pytest.mark.usefixtures("text_only_unrestricted")
@pytest.mark.asyncio
async def test_file_ocr_under_unrestricted_makes_no_http_call(monkeypatch):
    """A page that needs vision answers vision_unavailable 503, frees the slot and closes the reader."""
    monkeypatch.setenv("AEVRA_PROFILE", "unrestricted")
    deployment.reset_for_tests()
    forbid_model(monkeypatch)
    monkeypatch.setattr(
        module,
        "prepare_ocr_reader",
        lambda reader, suffix, number, mode: {
            "method": "vlm_pending",
            "image_base64": "sanitized",
            "uncertainties": [],
        },
    )
    reader = Reader()
    service = file_service(reader)
    with pytest.raises(StoragePolicyError) as error:
        async with service.ocr_operation("owner", "file"):
            pytest.fail("a page was delivered without vision")
    assert (error.value.code, error.value.status_code) == ("vision_unavailable", 503)
    assert reader.closed
    assert service._ocr_operations == 0 and not service.active


@pytest.mark.usefixtures("text_only_unrestricted")
@pytest.mark.asyncio
async def test_owned_page_transcription_under_unrestricted_makes_no_http_call(
    monkeypatch,
):
    """The owned-page helper used by the route refuses before any model request."""
    monkeypatch.setenv("AEVRA_PROFILE", "unrestricted")
    deployment.reset_for_tests()
    forbid_model(monkeypatch)
    with pytest.raises(StoragePolicyError) as error:
        await module.transcribe_owned_page("sanitized")
    assert error.value.code == "vision_unavailable"


@pytest.mark.asyncio
async def test_owned_page_transcription_under_core_still_reaches_the_model(
    monkeypatch,
):
    """The default core profile keeps reading scanned pages through the loopback model."""
    seen = []

    def handler(request):
        """Answer the identity probe and one valid transcription."""
        seen.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3.5-9b-core"}]})
        assert json.loads(request.content)["max_tokens"] == vision_ocr.PAGE_MAX_TOKENS
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": '{"text": "t", "tables": [], "uncertain_regions": []}'
                        },
                    }
                ]
            },
        )

    original = vision_ocr.transcribe_image

    async def with_transport(image_base64, **options):
        """Route the real transcription to the mock model."""
        return await original(
            image_base64, transport=httpx.MockTransport(handler), **options
        )

    monkeypatch.setattr(module, "transcribe_image", with_transport)
    result = await module.transcribe_owned_page("sanitized")
    assert result["engine"] == "qwen3.5-9b-core"
    assert seen == ["/v1/models", "/v1/chat/completions"]
