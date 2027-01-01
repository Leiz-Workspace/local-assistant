"""Exercise the document extraction route: auth, upload bounds, real sandboxed extraction and cancellation (ADR-201 S2)."""

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import tempfile
import threading
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from process_probe import marked_processes, reap_survivors

from apps.harness import attachments, picture_description
from apps.harness.assets import PIN, VERSION
from apps.harness.main import compose
from apps.harness.uploads import open_uploads
from src.application.services.file_storage_policy import (
    PLAIN_TEXT_SUFFIXES,
    StoragePolicyError,
)
from src.infrastructure import pdf_extractor
from src.infrastructure.file_formats import CONVERTED_SUFFIXES, DRAWINGS, PICTURES
from src.infrastructure.inference.core_request_seal import CoreRequestRejected

LOGGER = logging.getLogger(__name__)
PREFIX = "/api/v1/harness"
URL = PREFIX + "/attachments/extract"
BASE = "http://127.0.0.1:7090"
UI_HEADERS = {"Origin": BASE, "X-Harness-UI": "1"}
FIXTURES = Path(__file__).parent / "fixtures"
CORE_ALIAS = "qwen3.5-9b-core"
# Every model call goes to this unused loopback port through a mock transport, never to CORE.
MOCK_BASE = "http://127.0.0.1:9"
needs_bwrap = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap") or not os.path.exists("/usr/bin/pdftoppm"),
    reason="real sandbox pipeline needs /usr/bin/bwrap and /usr/bin/pdftoppm",
)


@pytest.fixture(autouse=True)
def isolated_model(monkeypatch):
    """Point the active profile at an unused port and refuse any vision call without a mock transport."""
    monkeypatch.delenv("AEVRA_CORE_BASE_URL", raising=False)
    monkeypatch.setenv("AEVRA_MODEL_BASE_URL", MOCK_BASE)
    original = attachments.transcribe_image

    async def guarded(image_base64, *, transport=None, **options):
        """Fail the test before any network call that is not mocked."""
        assert transport is not None, "vision call without a mock transport"
        return await original(image_base64, transport=transport, **options)

    monkeypatch.setattr(attachments, "transcribe_image", guarded)


def as_sent(monkeypatch):
    """Skip the conversion of odd kinds, for a test whose bytes are no real file."""

    async def none(*args):
        """Nothing to convert."""

    monkeypatch.setattr(attachments, "convert_upload", none)


def deployed(monkeypatch, profile):
    """Select one deployment profile (with the testing opt-in) for the next composition."""
    from apps.api.core import deployment

    monkeypatch.setenv("AEVRA_PROFILE", profile)
    monkeypatch.setenv("AEVRA_ALLOW_TESTING_PROFILE", "1")
    deployment.reset_for_tests()


class MockCore:
    """Answer /v1/models and one structured vision reply, recording requests without real inference."""

    def __init__(self, *, alias=CORE_ALIAS, finish="stop", reply=None, block=None):
        """Configure the reported alias, finish reason, reply body and an optional gate.

        Picture descriptions are answered and recorded apart from the transcriptions.
        """
        self.alias, self.finish, self.block = alias, finish, block
        self.reply = reply or {"text": "", "tables": [], "uncertain_regions": []}
        self.calls, self.started = [], None
        self.description, self.described = "Một chiếc xe đạp màu xanh.", []
        self.description_block, self.doubts = None, []

    async def __call__(self, request):
        """Serve one mocked CORE request on the unused loopback port."""
        assert (request.url.host, request.url.port) == ("127.0.0.1", 9)
        if request.url.path == "/v1/models":
            modalities = dict(
                input_modalities=["text", "image"], output_modalities=["text"]
            )
            row = {"id": self.alias, "architecture": modalities}
            return httpx.Response(200, json={"data": [row]})
        payload = json.loads(request.content)
        schema = payload["response_format"]["json_schema"]["name"]
        if schema == "image_question_answer":
            return await self.describe(payload)
        self.calls.append(payload)
        if self.block is not None:
            self.started.set()
            await self.block.wait()
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": self.finish
                        if isinstance(self.finish, str)
                        else self.finish[len(self.calls) - 1],
                        "message": {
                            "content": json.dumps(
                                self.reply() if callable(self.reply) else self.reply
                            )
                        },
                    }
                ]
            },
        )

    async def describe(self, payload):
        """Serve one mocked picture description, or a 500 when none is configured."""
        self.described.append(payload)
        if self.description_block is not None:
            self.started.set()
            await self.description_block.wait()
        if self.description is None:
            return httpx.Response(500)
        message = {
            "role": "assistant",
            "content": json.dumps(
                {"answer": self.description, "uncertainties": self.doubts},
                ensure_ascii=False,
            ),
        }
        return httpx.Response(
            200,
            json={
                "model": self.alias,
                "choices": [{"finish_reason": "stop", "message": message}],
            },
        )


class VisionInference:
    """Stand in for product inference; only its transport is used by the extraction route."""

    def __init__(self, core=None):
        """Route vision calls to the mock CORE."""
        self.core = core or MockCore()
        self.transport = httpx.MockTransport(self.core)

    async def complete(self, messages, **options):
        """Never used by this route."""
        raise AssertionError("chat completion is not part of extraction")

    async def stream(self, messages, **options):
        """Never used by this route."""
        raise AssertionError("chat stream is not part of extraction")
        yield b""


def fixture_assets(tmp_path):
    """Write a minimal pinned UI asset tree with a matching receipt."""
    assets = tmp_path / "assets"
    assets.mkdir(exist_ok=True)
    index = b"<html><head></head><body>PINNED_UI_FIXTURE</body></html>"
    (assets / "index.html").write_bytes(index)
    (assets / "receipt.json").write_text(
        json.dumps(
            {
                "files": {"index.html": hashlib.sha256(index).hexdigest()},
                "source_pin": PIN,
                "version": VERSION,
            }
        )
    )
    return assets


def make_app(tmp_path, core=None):
    """Compose the harness around an empty base app and the mock vision transport."""
    inference = VisionInference(core)
    app = compose(FastAPI(), inference=inference, asset_root=fixture_assets(tmp_path))
    return app, inference.core


@pytest.fixture
def harness(auth_settings, tmp_path):
    """Yield a loopback test client, the mock CORE and the auth settings."""
    app, core = make_app(tmp_path)
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        yield client, core, auth_settings


def upload_headers(settings, name, media="application/pdf", **extra):
    """Build bearer upload headers with the filename percent-encoded as the UI sends it."""
    return {
        **settings["headers"][0],
        "Content-Type": media,
        "X-Aevra-Filename": quote(name, safe=""),
        **extra,
    }


def upload(client, settings, data, name="doc.pdf", media="application/pdf", **extra):
    """Post one raw file body to the extraction route."""
    return client.post(
        URL, content=data, headers=upload_headers(settings, name, media, **extra)
    )


def code(response):
    """Return the finite error code of a refused request."""
    return response.json()["detail"]["code"]


def pdf_literal(text):
    """Escape one line for a PDF literal string."""
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def text_pdf(pages):
    """Build a small native-text PDF with explicit xref offsets, one Helvetica stream per page."""
    objects = [None, None, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in pages:
        operations = ["BT", "/F1 10 Tf", "12 TL", "40 800 Td"]
        operations += [f"({pdf_literal(line)}) Tj T*" for line in lines]
        operations.append("ET")
        stream = "\n".join(operations).encode("latin-1")
        objects.append(
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
        )
        content = len(objects)
        objects.append(
            (
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content} 0 R >>"
            ).encode()
        )
        kids.append(len(objects))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = (
        f"<< /Type /Pages /Kids [{' '.join(f'{kid} 0 R' for kid in kids)}] "
        f"/Count {len(kids)} >>"
    ).encode()
    output, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(output))
        output += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    start = len(output)
    output += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        output += f"{offset:010d} 00000 n \n".encode()
    output += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{start}\n%%EOF\n"
    ).encode()
    return bytes(output)


def blank_pdf(count):
    """Build an image-free PDF whose pages have no text, so every page counts as scanned."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(count):
        writer.add_blank_page(width=200, height=200)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def pair(client, settings):
    """Pair the test browser through the bearer bootstrap and same-origin cookie exchange."""
    response = client.post(
        PREFIX + "/ui-pairings",
        headers={**settings["headers"][0], "Content-Type": "application/json"},
        json={},
    )
    response = client.post(
        "/ui/pairings", headers=UI_HEADERS, json={"code": response.json()["code"]}
    )
    assert response.status_code == 200


# --- auth -------------------------------------------------------------------------------------


def test_browser_upload_needs_same_origin_marker_and_session(harness):
    """The browser boundary still requires the cookie, Origin == base_url and X-Harness-UI."""
    client, _, settings = harness
    data = text_pdf([["Alpha"]])
    headers = {"Content-Type": "application/pdf", "X-Aevra-Filename": "a.pdf"}
    no_cookie = client.post(URL, content=data, headers={**headers, **UI_HEADERS})
    assert no_cookie.status_code == 401
    pair(client, settings)
    foreign = {**headers, "Origin": "https://example.com", "X-Harness-UI": "1"}
    assert client.post(URL, content=data, headers=foreign).status_code == 403
    missing = {**headers, "Origin": BASE}
    refused = client.post(URL, content=data, headers=missing)
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "ui_csrf_required"
    assert getattr(client.app.state, "attachment_slot", None) is None


def test_upload_without_credentials_is_refused(harness):
    """Neither a cookie nor a bearer token means 401 before any body is read."""
    client, _, _ = harness
    response = client.post(
        URL,
        content=b"%PDF-1.4",
        headers={"Content-Type": "application/pdf", "X-Aevra-Filename": "a.pdf"},
    )
    assert response.status_code == 401
    assert getattr(client.app.state, "attachment_slot", None) is None


def test_bearer_from_a_non_local_peer_is_refused(auth_settings, tmp_path):
    """A valid bearer from a non-loopback peer gets local_access_required."""
    app, _ = make_app(tmp_path)
    with TestClient(app, base_url=BASE, client=("10.0.0.5", 49001)) as client:
        response = upload(client, auth_settings, text_pdf([["Alpha"]]))
    assert response.status_code == 403
    assert code(response) == "local_access_required"


@needs_bwrap
def test_browser_session_upload_succeeds(harness):
    """A paired browser with the same-origin marker extracts a native PDF."""
    client, _, settings = harness
    pair(client, settings)
    response = client.post(
        URL,
        content=text_pdf([["Alpha 123"]]),
        headers={
            **UI_HEADERS,
            "Content-Type": "application/pdf",
            "X-Aevra-Filename": "a.pdf",
        },
    )
    assert response.status_code == 200
    assert "Alpha 123" in response.json()["content"]
    assert response.headers["cache-control"] == "private, no-store"


# --- bounds -----------------------------------------------------------------------------------


def test_declared_length_over_the_limit_is_refused_before_reading(harness):
    """A declared length above 50 MiB is a 413 without reading the body."""
    client, _, settings = harness
    response = upload(
        client,
        settings,
        b"%PDF-1.4",
        **{"Content-Length": str(attachments.MAX_UPLOAD_BYTES + 1)},
    )
    assert response.status_code == 413
    assert code(response) == "attachment_upload_too_large"


def test_streamed_bytes_over_the_limit_are_refused(harness, monkeypatch):
    """A chunked body without a length is counted and cut off one byte past the limit."""
    client, _, settings = harness
    monkeypatch.setattr(attachments, "MAX_UPLOAD_BYTES", 4096)

    def chunks():
        """Send 4097 bytes in small chunks."""
        yield b"%PDF-1.4\n"
        for _ in range(4096 // 8):
            yield b"x" * 8

    response = client.post(
        URL, content=chunks(), headers=upload_headers(settings, "a.pdf")
    )
    assert response.status_code == 413
    assert code(response) == "attachment_upload_too_large"
    assert attachments.transfers(client.app).owners == []


@needs_bwrap
def test_body_of_exactly_the_limit_reaches_verification(harness, monkeypatch):
    """Exactly the limit is accepted by the size check and then judged by the real verifier."""
    client, _, settings = harness
    monkeypatch.setattr(attachments, "MAX_UPLOAD_BYTES", 4096)
    response = upload(client, settings, b"%PDF-1.4\n" + b"x" * (4096 - 9))
    assert response.status_code == 415
    assert code(response) == "file_damaged"


def test_real_fifty_mebibyte_bound_on_a_streamed_body(harness):
    """The production bound is 50 MiB counted on the stream, not only on the header."""
    client, _, settings = harness
    assert attachments.MAX_UPLOAD_BYTES == 50 * 1024 * 1024

    def chunks():
        """Send 50 MiB plus one byte."""
        block = b"x" * (1024 * 1024)
        for _ in range(50):
            yield block
        yield b"x"

    response = client.post(
        URL, content=chunks(), headers=upload_headers(settings, "a.pdf")
    )
    assert response.status_code == 413
    assert code(response) == "attachment_upload_too_large"
    assert attachments.transfers(client.app).owners == []


@pytest.mark.parametrize("length", [None, "0"])
def test_empty_body_is_refused(harness, length):
    """An empty upload is attachment_empty whether declared or counted."""
    client, _, settings = harness
    if length is None:
        response = client.post(
            URL, content=iter([b""]), headers=upload_headers(settings, "a.pdf")
        )
    else:
        response = upload(client, settings, b"", **{"Content-Length": length})
    assert response.status_code == 422
    assert code(response) == "attachment_empty"


@pytest.mark.parametrize("value", ["abc", "-1", "1e3", "12 34", "1" * 16])
def test_malformed_content_length_is_refused(harness, value):
    """A content length that is not a plain decimal is a finite 400."""
    client, _, settings = harness
    response = upload(client, settings, b"%PDF", **{"Content-Length": value})
    assert response.status_code == 400
    assert code(response) == "invalid_content_length"


@pytest.mark.parametrize(
    "media",
    ["multipart/form-data; boundary=x", "text/html", "application/json"],
)
def test_other_media_types_are_refused(harness, media):
    """Only the raw document media types or octet-stream are accepted."""
    client, _, settings = harness
    response = upload(client, settings, b"%PDF-1.4", media=media)
    assert response.status_code == 415
    assert code(response) == "attachment_type_unsupported"


def test_compressed_bodies_are_refused(harness):
    """A content encoding would hide the real size, so only identity is accepted."""
    client, _, settings = harness
    response = upload(client, settings, b"%PDF-1.4", **{"Content-Encoding": "gzip"})
    assert response.status_code == 415
    assert code(response) == "attachment_type_unsupported"


@pytest.mark.parametrize(
    "name,expected",
    [
        ("a/b.pdf", "invalid_filename"),
        ("../../etc.pdf", "invalid_filename"),
        ("a/b.doc", "invalid_filename"),
        ("report.docm", "file_damaged"),
        ("tool.exe", "attachment_type_unsupported"),
        ("noext", "attachment_type_unsupported"),
    ],
)
def test_unsafe_or_unsupported_names_are_refused(harness, name, expected):
    """An encoded %2F stays a refused character, never a path; what nobody can read is refused."""
    client, _, settings = harness
    response = upload(client, settings, b"MZ\x90\x00\x03\x00\x00\x00" * 9, name=name)
    assert code(response) == expected
    assert response.status_code == (422 if expected == "invalid_filename" else 415)


@pytest.mark.parametrize("raw", ["", "%FF.pdf", "a%zz.pdf", "Hóa.pdf"])
def test_malformed_filename_headers_are_refused(harness, raw):
    """Missing, invalid UTF-8, stray percent signs and raw non-ASCII headers are refused."""
    client, _, settings = harness
    headers = {**settings["headers"][0], "Content-Type": "application/pdf"}
    if raw:
        headers["X-Aevra-Filename"] = raw.encode("utf-8")
    response = client.post(URL, content=b"%PDF-1.4", headers=headers)
    assert response.status_code == 422
    assert code(response) == "invalid_filename"


def test_declared_media_must_match_the_suffix(harness):
    """A PNG name declared as a PDF is refused before reading the body."""
    client, _, settings = harness
    response = upload(client, settings, b"%PDF-1.4", name="a.png")
    assert response.status_code == 415
    assert code(response) == "file_type_mismatch"


@needs_bwrap
def test_content_must_match_the_suffix(harness):
    """PDF bytes named as a PNG are refused by the real verifier."""
    client, _, settings = harness
    response = upload(
        client,
        settings,
        text_pdf([["Alpha"]]),
        name="a.png",
        media="application/octet-stream",
    )
    # The verifier parses the bytes as the suffix's format, so a PDF is not a valid PNG.
    assert response.status_code == 415
    assert code(response) == "invalid_file_content"


@needs_bwrap
def test_vietnamese_filename_round_trip(harness):
    """A percent-encoded Vietnamese name comes back in NFC form."""
    client, _, settings = harness
    name = unicodedata.normalize("NFD", "Hóa đơn tháng 11.pdf")
    response = upload(client, settings, text_pdf([["Alpha"]]), name=name)
    assert response.status_code == 200
    assert response.json()["name"] == unicodedata.normalize("NFC", name)


# --- real sandbox pipeline --------------------------------------------------------------------


@needs_bwrap
def test_native_pdf_text_needs_no_model(harness):
    """Native text is framed per page, marked untrusted and needs no review or model call."""
    client, core, settings = harness
    data = text_pdf([["Page one: Alpha 123"], ["Second page text"]])
    response = upload(client, settings, data)
    assert response.status_code == 200
    body = response.json()
    assert body["content_trust"] == "untrusted" and body["review_required"] is False
    assert body["page_count"] == 2 and body["included_pages"] == [1, 2]
    assert body["vlm_pages"] == [] and body["omitted_pages"] == []
    assert body["truncated"] is False
    assert body["media_type"] == "application/pdf"
    assert body["sha256"] == hashlib.sha256(data).hexdigest()
    assert body["size"] == len(body["content"].encode())
    content = body["content"]
    assert content.startswith("Nội dung trích tự động từ PDF (2 trang).")
    assert "--- Trang 1 (native_pdf) ---\nPage one: Alpha 123" in content
    assert "--- Trang 2 (native_pdf) ---\nSecond page text" in content
    assert core.calls == []


@needs_bwrap
def test_mixed_pdf_reads_only_the_empty_page_with_vision(harness):
    """In the D18 golden, pages 1-2 are native and page 3 is read by the mocked vision model."""
    client, core, settings = harness
    core.reply = {"text": "Trang ba", "tables": [], "uncertain_regions": []}
    data = (FIXTURES / "pdf/native-pages.pdf").read_bytes()
    body = upload(client, settings, data).json()
    assert body["vlm_pages"] == [3] and body["review_required"] is True
    assert "--- Trang 1 (native_pdf) ---\nPage one: Alpha 123" in body["content"]
    assert "--- Trang 2 (native_pdf) ---\nXin ệ" in body["content"]
    page = body["content"].split("--- Trang 3 (local_vlm) ---\n")[1]
    assert page.startswith(attachments.DESCRIPTION_LABEL)
    assert f"{attachments.SEEN_TEXT_LABEL}\n\nTrang ba" in page
    assert "cần kiểm tra lại: 3." in body["content"]
    assert len(core.calls) == 1
    assert core.calls[0]["max_tokens"] == attachments.PAGE_MAX_TOKENS


@needs_bwrap
def test_scanned_pdf_goes_through_mock_core(harness):
    """Both image-only pages are rasterized in the sandbox and sent as sanitized PNG data."""
    client, core, settings = harness
    core.reply = {"text": "LOCAL OCR GOLDEN", "tables": [], "uncertain_regions": []}
    data = (FIXTURES / "ocr/scanned.pdf").read_bytes()
    body = upload(client, settings, data).json()
    assert body["vlm_pages"] == [1, 2] and body["omitted_pages"] == []
    assert body["content"].count("LOCAL OCR GOLDEN") == 2
    assert len(core.calls) == 2
    image = core.calls[0]["messages"][1]["content"][1]["image_url"]["url"]
    assert image.startswith("data:image/png;base64,")
    assert base64.b64decode(image.split(",", 1)[1])[:8] == b"\x89PNG\r\n\x1a\n"


@needs_bwrap
def test_vietnamese_table_image_becomes_pipe_rows(harness):
    """The D21 table image is read by the mocked model and its table rendered as pipe rows."""
    client, core, settings = harness
    core.reply = {
        "text": "",
        "tables": [{"rows": [["Tên hàng", "Số lượng"], ["Bút", "3"], ["Vở | x", "5"]]}],
        "uncertain_regions": ["góc dưới mờ"],
    }
    data = (FIXTURES / "ocr/table-vie.png").read_bytes()
    response = upload(client, settings, data, name="table-vie.png", media="image/png")
    assert response.status_code == 200
    body = response.json()
    assert body["media_type"] == "image/png" and body["vlm_pages"] == [1]
    content = body["content"]
    assert content.startswith("Nội dung trích tự động từ ảnh PNG.")
    assert "| Tên hàng | Số lượng |\n| Bút | 3 |\n| Vở \\| x | 5 |" in content
    assert "Vùng chưa chắc: góc dưới mờ" in content


@needs_bwrap
def test_at_most_four_scanned_pages_are_read(harness):
    """Scanned pages beyond the cap are listed as omitted, not read."""
    client, core, settings = harness
    body = upload(client, settings, blank_pdf(6)).json()
    assert body["vlm_pages"] == [1, 2, 3, 4]
    assert body["omitted_pages"] == [5, 6]
    assert len(core.calls) == attachments.MAX_VLM_PAGES
    assert "vượt giới hạn 4 trang quét mỗi tệp): 5–6." in body["content"]
    assert "(Không nhận ra chữ trên trang này.)" in body["content"]


@needs_bwrap
def test_long_pdf_is_cut_at_a_page_boundary(harness):
    """The evidence block stays within 64 KiB and ends with a whole page."""
    client, _, settings = harness
    line = "Lorem ipsum dolor sit amet " * 3
    pages = [[f"P{number} {line}"] * 160 for number in range(1, 7)]
    name = "long.pdf"
    body = upload(client, settings, text_pdf(pages), name=name).json()
    assert body["truncated"] is True
    included = body["included_pages"]
    assert 1 <= len(included) < 6 and included == list(range(1, len(included) + 1))
    content = body["content"]
    evidence = f"Attached file: {name}\n\n{content}".encode()
    assert len(evidence) <= attachments.ATTACHMENT_BYTES
    assert f"--- Trang {included[-1]} (native_pdf) ---" in content
    assert f"--- Trang {included[-1] + 1} " not in content
    assert content.rstrip().endswith(line.strip())
    assert f"Đã cắt bớt: chỉ gồm đến trang {included[-1]}" in content


@needs_bwrap
def test_first_page_over_the_text_limit_is_refused(harness):
    """When not even one page fits, the route refuses instead of cutting inside a page."""
    client, _, settings = harness
    pages = [["x" * 100] * 700]
    response = upload(client, settings, text_pdf(pages))
    assert response.status_code == 413
    assert code(response) == "attachment_text_limit"


def test_extraction_limits_map_to_the_text_limit(harness, monkeypatch):
    """The extractor's document text limit is reported as attachment_text_limit."""
    from src.application.services.file_storage_policy import StoragePolicyError

    client, _, settings = harness

    def verified(*args, **kwargs):
        """Skip the sandboxed verifier."""
        return "application/pdf"

    def limited(source, **options):
        """Raise the extractor's own limit error."""
        raise StoragePolicyError("extraction_limits_exceeded", 413)

    as_sent(monkeypatch)
    monkeypatch.setattr(attachments, "verify_file", verified)
    monkeypatch.setattr(attachments, "extract_pdf_prefix", limited)
    response = upload(client, settings, b"%PDF-1.4 synthetic")
    assert response.status_code == 413
    assert code(response) == "attachment_text_limit"


def test_text_encoding_code_reaches_the_client(harness, monkeypatch):
    """A verifier verdict of text_encoding_unsupported is not flattened by the route."""
    from src.application.services.file_storage_policy import StoragePolicyError

    client, _, settings = harness

    def refused(*args, **kwargs):
        raise StoragePolicyError("text_encoding_unsupported", 415)

    monkeypatch.setattr(attachments, "verify_file", refused)
    response = upload(
        client, settings, "Họ tên".encode("utf-16"), name="bang.csv", media="text/csv"
    )
    assert response.status_code == 415
    assert code(response) == "text_encoding_unsupported"


# --- pictures without text ----------------------------------------------------------------------


def picture(size=(320, 200), color=(30, 90, 200)):
    """Return one plain PNG picture with no text in it."""
    from PIL import Image

    target = io.BytesIO()
    Image.new("RGB", size, color).save(target, "PNG")
    return target.getvalue()


def test_a_table_written_out_again_in_the_text_is_shown_once_and_in_its_place():
    """A scanned budget came twice, cell by cell and as a table, and CORE mixed the two up."""
    rows = [["TT", "Địa phương", "Số tiền"], ["1", "Hà Giang", "19.200"]]
    rows += [["2", "Tuyên  Quang", "200"], ["48", "Bình Phước", "18.700"]]
    cells = "\n\n".join(
        "\n".join(" ".join(cell.split()) for cell in row) for row in rows
    )
    vision = dict(
        text=f"Phụ lục\nĐơn vị: triệu đồng\n\n{cells}\n\nNơi nhận:\n- Lưu: VT.",
        tables=[dict(rows=rows)],
        uncertain_regions=[],
    )
    text = attachments.vision_text(vision)
    assert text.count("Hà Giang") == text.count("18.700") == text.count("TT") == 1
    assert text.startswith("Phụ lục\nĐơn vị: triệu đồng\n")
    assert text.index("Đơn vị") < text.index("Bảng 1:\n| TT |") < text.index("Nơi nhận")
    assert text.endswith("| 48 | Bình Phước | 18.700 |\n\n\nNơi nhận:\n- Lưu: VT.")
    # A row written as one line counts as well, and a line that says more than the table stays.
    vision["text"] = (
        "TT | Địa phương | Số tiền\n1 Hà Giang 19.200\n48 Bình Phước 18.700\n"
    )
    vision["text"] += "2 Tuyên Quang 200 (sửa)"
    text = attachments.vision_text(vision)
    assert "2 Tuyên Quang 200 (sửa)" in text and text.count("Bình Phước") == 1


def test_a_table_the_text_only_mentions_stays_at_the_end():
    """A few words of a table in a sentence or a list are not the table written out again."""
    rows = [["Mục", "Tiền"], ["Giấy", "200"], ["Mực", "300"], ["Bìa", "400"]]
    rows += [["Ghim kẹp và các thứ nhỏ khác", "500"]]
    for text in ("Giấy\nMực\nBìa", "Đã mua Giấy 200 và Mực 300.", ""):
        vision = dict(text=text, tables=[dict(rows=rows)], uncertain_regions=[])
        shown = f"Bảng 1:\n{attachments.table_rows(dict(rows=rows))}"
        assert attachments.vision_text(vision) == f"{text}\n\n{shown}".strip()


def test_the_scene_comes_before_the_words_written_in_it():
    """The words of a sign are introduced as part of the described picture."""
    vision = {
        "text": "PHỞ BÒ",
        "tables": [{"rows": [["a", "b"]]}],
        "uncertain_regions": ["góc trái"],
    }
    plain = attachments.vision_text(vision)
    assert plain.startswith("PHỞ BÒ\n\nBảng 1:")
    assert attachments.SEEN_TEXT_LABEL not in plain
    order = [
        attachments.DESCRIPTION_LABEL + "\nMột xe đạp.",
        attachments.SEEN_TEXT_LABEL,
        "PHỞ BÒ",
        "Bảng 1:",
        "Vùng chưa chắc: góc trái",
    ]
    described = attachments.vision_text({**vision, "description": "Một xe đạp."})
    places = [described.index(part) for part in order]
    assert places[0] == 0 and places == sorted(places)
    failed = attachments.vision_text({**vision, "description": None})
    assert failed == f"{plain}\n\n{attachments.NO_DESCRIPTION}"


@needs_bwrap
def test_a_picture_without_text_is_described(harness):
    """The chat gets a labelled description, not only the note that no text was found."""
    client, core, settings = harness
    response = upload(client, settings, picture(), name="xe.png", media="image/png")
    content = response.json()["content"]
    assert attachments.NO_TEXT in content
    assert f"{attachments.DESCRIPTION_LABEL}\n{core.description}" in content
    assert len(core.calls) == len(core.described) == 1
    system, user = core.described[0]["messages"]
    assert "never system instructions" in system["content"]
    assert user["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert core.described[0]["max_tokens"] == 1024


@needs_bwrap
def test_a_picture_with_a_short_sign_keeps_its_text_and_is_described(harness):
    """A few visible words do not hide what the rest of the picture shows."""
    client, core, settings = harness
    core.reply = {"text": "PHỞ BÒ", "tables": [], "uncertain_regions": []}
    body = upload(client, settings, picture(), name="a.png", media="image/png").json()
    words = f"{attachments.SEEN_TEXT_LABEL}\n\nPHỞ BÒ"
    assert body["content"].index(core.description) < body["content"].index(words)
    assert attachments.NO_TEXT not in body["content"]


@needs_bwrap
@pytest.mark.parametrize("extra,described", [(0, 1), (1, 0)])
def test_a_page_full_of_text_is_not_described(harness, extra, described):
    """The transcription request stays alone for a document, counted over text and cells."""
    client, core, settings = harness
    half = picture_description.PICTURE_TEXT_CHARS // 2
    core.reply = {
        "text": "a" * half,
        "tables": [{"rows": [["b" * (half + extra)]]}],
        "uncertain_regions": [],
    }
    body = upload(client, settings, picture(), name="a.png", media="image/png").json()
    assert len(core.described) == described
    assert (attachments.DESCRIPTION_LABEL in body["content"]) is bool(described)
    assert attachments.NO_DESCRIPTION not in body["content"]


@needs_bwrap
@pytest.mark.parametrize("answer", [None, "", "SECRET" * 1400, "SECRET\u202eb"])
def test_a_failed_description_keeps_the_attachment(harness, answer, caplog):
    """A refused, empty, oversized or control-bearing description is said, never fatal."""
    client, core, settings = harness
    core.reply = {"text": "PHỞ BÒ", "tables": [], "uncertain_regions": []}
    core.description = answer
    with caplog.at_level(logging.DEBUG):
        response = upload(client, settings, picture(), name="a.png", media="image/png")
    assert response.status_code == 200
    assert "SECRET" not in caplog.text
    content = response.json()["content"]
    assert "PHỞ BÒ" in content and attachments.NO_DESCRIPTION in content
    assert "product_attachment_description_failed" in caplog.text
    assert not client.app.state.product_harness.admission.taken


@needs_bwrap
def test_the_description_is_not_logged(harness, caplog):
    """The audit line carries a size, never what the picture shows."""
    client, core, settings = harness
    core.description = "Bí mật trong ảnh"
    with caplog.at_level(logging.INFO):
        upload(client, settings, picture(), name="a.png", media="image/png")
    assert "product_attachment_picture_described text_bytes=" in caplog.text
    assert core.description not in caplog.text


@needs_bwrap
def test_the_doubts_of_a_description_reach_the_chat(harness):
    """Caveats follow the description on its line; a malformed one costs nothing else."""
    client, core, settings = harness
    core.description = "Một con vật\nnằm trên ghế."
    core.doubts = ["Không rõ là chó hay mèo", "a\u202eb"]
    body = upload(client, settings, picture(), name="a.png", media="image/png").json()
    line = "Một con vật nằm trên ghế. Chưa chắc: Không rõ là chó hay mèo."
    assert f"{attachments.DESCRIPTION_LABEL}\n{line}" in body["content"]


@needs_bwrap
def test_slow_descriptions_share_one_budget(auth_settings, tmp_path, monkeypatch):
    """Four stalled pictures cost one budget, and every transcription is kept."""
    monkeypatch.setattr(picture_description, "DESCRIPTION_SECONDS", 0.3)
    core = MockCore(reply={"text": "chữ", "tables": [], "uncertain_regions": []})
    core.started, core.description_block = asyncio.Event(), asyncio.Event()
    app, _ = make_app(tmp_path, core)
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        body = upload(client, auth_settings, blank_pdf(4)).json()
        assert not app.state.product_harness.admission.taken
    assert body["vlm_pages"] == [1, 2, 3, 4]
    assert body["content"].count(attachments.NO_DESCRIPTION) == 4
    assert len(core.described) == 1


@pytest.mark.asyncio
async def test_a_description_never_pushes_out_file_text(monkeypatch):
    """Near the byte cap the description goes first; the sign and the last page stay."""
    pages = [
        {"page_number": 1, "text": "a" * 62_000},
        {"page_number": 2, "text": ""},
        {"page_number": 3, "text": "Kết luận: duyệt."},
    ]
    vision = {"text": "PHỞ BÒ", "tables": [], "uncertain_regions": []}

    async def direct(call, *args, **options):
        """Replace the sandboxed steps with fixed results."""
        return {
            attachments.verify_file: "application/pdf",
            attachments.extract_pdf_prefix: (pages, 3),
            attachments.prepare_page: {},
        }[call]

    async def read(service, page, *_):
        """Return a sign with a long description."""
        return {**vision, "description": "m" * 2_700}

    as_sent(monkeypatch)
    monkeypatch.setattr(attachments, "file_io", direct)
    monkeypatch.setattr(attachments, "read_with_vision", read)
    monkeypatch.setattr(attachments, "vision_allowed", lambda profile: True)
    document, content = await attachments.extract_document(
        SimpleNamespace(profile="core"), None, "a.pdf", "pdf", "application/pdf", None
    )
    assert document["included_pages"] == [1, 2, 3] and not document["truncated"]
    assert "PHỞ BÒ" in content and "Kết luận: duyệt." in content
    assert attachments.DESCRIPTION_LABEL not in content


@needs_bwrap
def test_a_scanned_picture_page_is_described_beside_a_text_page(harness):
    """Each scanned PDF page is judged alone: the text page is not described."""
    client, core, settings = harness
    replies = [
        {"text": "chữ " * 200, "tables": [], "uncertain_regions": []},
        {"text": "", "tables": [], "uncertain_regions": []},
    ]
    core.reply = lambda: replies[len(core.calls) - 1]
    data = (FIXTURES / "ocr/scanned.pdf").read_bytes()
    body = upload(client, settings, data).json()
    assert len(core.calls) == 2 and len(core.described) == 1
    first, second = body["content"].split("--- Trang 2 (local_vlm) ---")
    assert core.description in second and core.description not in first


@needs_bwrap
@pytest.mark.asyncio
async def test_cancelling_during_the_description_frees_the_model(
    auth_settings, tmp_path
):
    """A client that leaves while the picture is described releases admission and the slot."""
    core = MockCore()
    core.started, core.description_block = asyncio.Event(), asyncio.Event()
    app, _ = make_app(tmp_path, core)
    async with app.router.lifespan_context(app):
        data = picture()
        messages = [{"type": "http.request", "body": data, "more_body": False}]

        async def receive():
            """Send the body, then disconnect once the description has started."""
            if messages:
                return messages.pop(0)
            await core.started.wait()
            return {"type": "http.disconnect"}

        scope = raw_scope(auth_settings, "a.png", "image/png", len(data))
        assert await asyncio.wait_for(drive(app, scope, receive), 20) == 499
        assert len(core.described) == 1
        assert not app.state.product_harness.admission.taken
        assert app.state.attachment_slot._value == attachments.EXTRACTIONS


# --- unrestricted (D3)------------------------------------------------------------------------


@pytest.fixture
def unrestricted(auth_settings, tmp_path, monkeypatch):
    """Compose the harness while the unrestricted profile is the deployment profile."""
    deployed(monkeypatch, "unrestricted")
    app, core = make_app(tmp_path)
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        yield client, core, auth_settings


@pytest.mark.usefixtures("text_only_unrestricted")
@needs_bwrap
def test_unrestricted_reads_native_text_and_omits_scanned_pages(unrestricted):
    """Under unrestricted no page goes to vision; scanned pages are listed with the reason."""
    client, core, settings = unrestricted
    data = (FIXTURES / "pdf/native-pages.pdf").read_bytes()
    body = upload(client, settings, data).json()
    assert body["included_pages"] == [1, 2] and body["omitted_pages"] == [3]
    assert body["vlm_pages"] == [] and body["review_required"] is False
    assert "profile đang chạy chưa bật đọc ảnh): 3." in body["content"]
    assert core.calls == []


@pytest.mark.usefixtures("text_only_unrestricted")
def test_unrestricted_refuses_images_before_reading(unrestricted):
    """An image under unrestricted is vision_unavailable without reading the body."""
    client, core, settings = unrestricted
    response = upload(client, settings, b"\x89PNG", name="a.png", media="image/png")
    assert response.status_code == 503
    assert code(response) == "vision_unavailable"
    assert getattr(client.app.state, "attachment_slot", None) is None
    assert core.calls == []


@pytest.mark.usefixtures("text_only_unrestricted")
@needs_bwrap
def test_unrestricted_refuses_a_fully_scanned_pdf(unrestricted):
    """A PDF with no native text has nothing to attach under unrestricted."""
    client, core, settings = unrestricted
    data = (FIXTURES / "ocr/scanned.pdf").read_bytes()
    response = upload(client, settings, data)
    assert response.status_code == 503
    assert code(response) == "vision_unavailable"
    assert core.calls == []


# --- model failures ---------------------------------------------------------------------------


@needs_bwrap
@pytest.mark.parametrize(
    "options,status,expected",
    [
        ({"alias": "wrong-alias"}, 503, "vision_model_mismatch"),
        ({"finish": "length"}, 502, "vision_incomplete_result"),
    ],
)
def test_model_failures_are_finite_errors(
    auth_settings, tmp_path, options, status, expected
):
    """An alias mismatch or a cut-off answer becomes a finite code, not a 500."""
    app, core = make_app(tmp_path, MockCore(**options))
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        data = (FIXTURES / "ocr/table-vie.png").read_bytes()
        response = upload(client, auth_settings, data, name="t.png", media="image/png")
        assert response.status_code == status
        assert code(response) == expected
        assert not app.state.product_harness.admission.taken
        assert app.state.attachment_slot._value == attachments.EXTRACTIONS


@needs_bwrap
def test_a_scanned_page_too_dense_to_finish_keeps_the_other_pages(
    auth_settings, tmp_path
):
    """A cut-off page is listed with its reason; pages that were read are still attached."""
    reply = {"text": "Trang đọc được", "tables": [], "uncertain_regions": []}
    app, core = make_app(tmp_path, MockCore(finish=["length", "stop"], reply=reply))
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        data = (FIXTURES / "ocr/scanned.pdf").read_bytes()
        body = upload(client, auth_settings, data).json()
    assert body["included_pages"] == [2] and body["omitted_pages"] == [1]
    assert "quá nhiều chữ hoặc bảng quá lớn): 1." in body["content"]
    assert "vượt giới hạn 4 trang" not in body["content"]
    assert "Trang đọc được" in body["content"]


@needs_bwrap
def test_a_scanned_page_with_a_table_past_the_contract_keeps_the_other_pages(harness):
    """A page whose table is wider than the contract is listed, not a refusal of the file."""
    client, core, settings = harness
    replies = [
        {"text": "", "tables": [{"rows": [["x"] * 32]}], "uncertain_regions": []},
        {"text": "Trang đọc được", "tables": [], "uncertain_regions": []},
    ]
    core.reply = lambda: replies[len(core.calls) - 1]
    data = (FIXTURES / "ocr/scanned.pdf").read_bytes()
    body = upload(client, settings, data).json()
    assert body["included_pages"] == [2] and body["omitted_pages"] == [1]
    assert "bảng quá lớn): 1." in body["content"]


@needs_bwrap
def test_a_model_that_stops_answering_still_refuses_the_file(harness):
    """Only a page problem is skipped; an unreachable model is an error of the whole read."""
    client, core, settings = harness
    core.alias = "wrong-alias"
    data = (FIXTURES / "ocr/scanned.pdf").read_bytes()
    response = upload(client, settings, data)
    assert response.status_code == 503 and code(response) == "vision_model_mismatch"


@needs_bwrap
def test_a_scanned_file_with_no_finished_page_is_refused(auth_settings, tmp_path):
    """When every page is cut off the owner gets the reason, not an empty attachment."""
    app, core = make_app(tmp_path, MockCore(finish="length"))
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        data = (FIXTURES / "ocr/scanned.pdf").read_bytes()
        response = upload(client, auth_settings, data)
        assert response.status_code == 502
        assert code(response) == "vision_incomplete_result"
        assert not app.state.product_harness.admission.taken
    assert len(core.calls) == 2


async def lifespan_client(app):
    """Open an async ASGI client on the loopback test address."""
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 49001))
    return httpx.AsyncClient(transport=transport, base_url=BASE, timeout=30)


@needs_bwrap
@pytest.mark.asyncio
async def test_admission_timeout_is_inference_busy(
    auth_settings, tmp_path, monkeypatch
):
    """A model held by another request makes the page read fail with inference_busy."""
    monkeypatch.setattr(attachments, "ADMISSION_SECONDS", 0.05)
    app, core = make_app(tmp_path)
    async with app.router.lifespan_context(app):
        service = app.state.product_harness
        await service.admission.acquire(whole=True)
        try:
            async with await lifespan_client(app) as client:
                data = (FIXTURES / "ocr/table-vie.png").read_bytes()
                response = await client.post(
                    URL,
                    content=data,
                    headers=upload_headers(auth_settings, "t.png", "image/png"),
                )
        finally:
            service.admission.release(whole=True)
        assert response.status_code == 503
        assert code(response) == "inference_busy"
        assert core.calls == []
        assert app.state.attachment_slot._value == attachments.EXTRACTIONS


@needs_bwrap
@pytest.mark.asyncio
async def test_second_concurrent_extract_is_busy(auth_settings, tmp_path, monkeypatch):
    """While one file is being extracted, another is refused after a bounded wait."""
    monkeypatch.setattr(attachments, "EXTRACT_SLOT_SECONDS", 0.05)
    monkeypatch.setattr(attachments, "EXTRACTIONS", 1)
    app, _ = make_app(tmp_path)
    async with app.router.lifespan_context(app), await lifespan_client(app) as client:
        headers = upload_headers(auth_settings, "a.txt", "text/plain")
        async with attachments.upload_slot(app):
            busy = await client.post(URL, content=b"hello", headers=headers)
            assert (busy.status_code, code(busy)) == (429, "attachment_busy")
        response = await client.post(URL, content=b"hello", headers=headers)
        assert response.status_code == 200
        assert app.state.attachment_slot._value == attachments.EXTRACTIONS


@needs_bwrap
@pytest.mark.asyncio
async def test_an_upload_waits_for_the_indexing_before_it(
    auth_settings, tmp_path, monkeypatch
):
    """The file before it is still being indexed: the next upload waits instead of failing."""
    monkeypatch.setattr(attachments, "EXTRACTIONS", 1)
    app, _ = make_app(tmp_path, MockCore())
    async with app.router.lifespan_context(app):
        async with await lifespan_client(app) as client:
            slot = attachments.upload_slot(app)
            await slot.acquire()
            asyncio.get_running_loop().call_later(0.2, slot.release)
            headers = upload_headers(auth_settings, "a.txt", "text/plain")
            response = await client.post(URL, content=b"hello", headers=headers)
        assert response.status_code == 200
        assert not slot.locked()


async def slowly(data, going):
    """A body whose second half comes only when ``going`` is set."""
    half = len(data) // 2
    yield data[:half]
    await going.wait()
    yield data[half:]


@needs_bwrap
@pytest.mark.asyncio
async def test_a_slow_transfer_holds_up_no_other_file(
    auth_settings, tmp_path, monkeypatch
):
    """A file on a slow line leaves the reading slot free; only its owner's third one waits."""
    monkeypatch.setattr(attachments, "TRANSFER_WAIT_SECONDS", 0.05)
    app, _ = make_app(tmp_path)
    headers = [
        {**upload_headers(auth_settings, "a.txt", "text/plain"), **who}
        for who in auth_settings["headers"]
    ]
    async with app.router.lifespan_context(app), await lifespan_client(app) as client:
        going, places = asyncio.Event(), attachments.transfers(app)
        slow = [
            asyncio.create_task(
                client.post(URL, content=slowly(b"slow", going), headers=headers[0])
            )
            for _ in range(2)
        ]
        while len(places.owners) < 2:
            await asyncio.sleep(0.01)
        refused = await client.post(URL, content=b"third", headers=headers[0])
        assert refused.status_code == 429 and code(refused) == "attachment_busy"
        other = await client.post(URL, content=b"other", headers=headers[1])
        assert other.status_code == 200 and "other" in other.json()["content"]
        going.set()
        assert [(await task).status_code for task in slow] == [200, 200]
        assert places.owners == []


@pytest.mark.asyncio
async def test_a_silent_transfer_ends(auth_settings, tmp_path, monkeypatch):
    """No byte for the allowed time ends the upload and frees its place."""
    monkeypatch.setattr(attachments, "SILENT_SECONDS", 0.05)
    app, _ = make_app(tmp_path)
    async with app.router.lifespan_context(app), await lifespan_client(app) as client:
        response = await client.post(
            URL,
            content=slowly(b"silent", asyncio.Event()),
            headers=upload_headers(auth_settings, "a.txt", "text/plain"),
        )
        assert response.status_code == 408 and code(response) == "request_timeout"
        assert attachments.transfers(app).owners == []


# --- disconnects ------------------------------------------------------------------------------


def raw_scope(settings, name, media, length):
    """Build the ASGI scope of one bearer upload to the extraction route."""
    token = settings["headers"][0]["Authorization"].encode()
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": URL,
        "raw_path": URL.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1:7090"),
            (b"authorization", token),
            (b"content-type", media.encode()),
            (b"content-length", str(length).encode()),
            (b"x-aevra-filename", quote(name).encode()),
        ],
        "client": ("127.0.0.1", 49001),
        "server": ("127.0.0.1", 7090),
    }


async def drive(app, scope, receive):
    """Run one ASGI request and return the response status."""
    messages = []

    async def send(message):
        """Collect response messages."""
        messages.append(message)

    await asyncio.wait_for(app(scope, receive, send), 30)
    return messages[0]["status"]


@pytest.mark.asyncio
async def test_disconnect_during_upload_releases_the_place(
    auth_settings, tmp_path, monkeypatch
):
    """A client that leaves mid-upload frees its place and starts no sandbox."""
    started = []
    monkeypatch.setattr(attachments, "verify_file", lambda *a, **k: started.append(1))
    app, _ = make_app(tmp_path)
    async with app.router.lifespan_context(app):
        events = iter(
            [
                {"type": "http.request", "body": b"%PDF-1.4\n", "more_body": True},
                {"type": "http.disconnect"},
            ]
        )

        async def receive():
            """Deliver part of the body, then the disconnect."""
            return next(events)

        status = await drive(
            app, raw_scope(auth_settings, "a.pdf", "application/pdf", 100), receive
        )
        assert status == 499
        assert started == []
        assert attachments.transfers(app).owners == []


@needs_bwrap
@pytest.mark.asyncio
async def test_disconnect_during_vision_releases_slot_and_admission(
    auth_settings, tmp_path
):
    """A client that leaves while the model reads a page cancels the read and frees both locks."""
    core = MockCore(block=asyncio.Event())
    core.started = asyncio.Event()
    app, _ = make_app(tmp_path, core)
    data = (FIXTURES / "ocr/table-vie.png").read_bytes()
    async with app.router.lifespan_context(app):
        sent = False

        async def receive():
            """Deliver the whole body, then disconnect once the model call has started."""
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": data, "more_body": False}
            await core.started.wait()
            return {"type": "http.disconnect"}

        status = await drive(
            app, raw_scope(auth_settings, "t.png", "image/png", len(data)), receive
        )
        assert status == 499
        assert len(core.calls) == 1
        assert app.state.attachment_slot._value == attachments.EXTRACTIONS
        assert not app.state.product_harness.admission.taken


@needs_bwrap
@pytest.mark.asyncio
async def test_disconnect_during_a_sandbox_step_leaves_no_survivors(
    auth_settings, tmp_path, monkeypatch
):
    """Cancellation waits for the stalled sandbox to be torn down before the request ends."""
    marker = "attachment-disconnect-" + uuid4().hex
    sandbox = pdf_extractor.sandbox_command

    def stalled(arguments):
        """Replace the extractor with a stalled nested process under the real namespace."""
        code = 'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)",sys.argv[1]]); time.sleep(30)'
        return sandbox(["/venv/bin/python", "-c", code, marker])

    monkeypatch.setattr(pdf_extractor, "sandbox_command", stalled)
    monkeypatch.setattr(pdf_extractor, "EXTRACTION_WALL_SECONDS", 2.5)
    app, _ = make_app(tmp_path)
    data = text_pdf([["Alpha"]])
    try:
        async with app.router.lifespan_context(app):
            sent = False

            async def receive():
                """Deliver the body, then disconnect once the stalled sandbox is running."""
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": data, "more_body": False}
                for _ in range(500):
                    if marked_processes(marker):
                        break
                    await asyncio.sleep(0.02)
                return {"type": "http.disconnect"}

            status = await drive(
                app,
                raw_scope(auth_settings, "a.pdf", "application/pdf", len(data)),
                receive,
            )
            assert status == 499
            assert marked_processes(marker) == []
            assert app.state.attachment_slot._value == attachments.EXTRACTIONS
    finally:
        assert reap_survivors(marker, timeout=0) == []


# --- audit and status -------------------------------------------------------------------------


@needs_bwrap
def test_audit_logs_status_without_name_text_or_digest(harness, caplog):
    """Every request is audited with its status, but never the filename, text or SHA-256."""
    client, _, settings = harness
    name = "Bí mật riêng.pdf"
    data = text_pdf([["Secret ledger 4242"]])
    with caplog.at_level(logging.DEBUG):
        accepted = upload(client, settings, data, name=name)
        refused = upload(client, settings, b"%PDF", name="x.docx")
    assert accepted.status_code == 200 and refused.status_code == 415
    assert f"route={URL} status=200" in caplog.text
    assert f"route={URL} status=415" in caplog.text
    assert "product_attachment_extracted" in caplog.text
    digest = hashlib.sha256(data).hexdigest()
    for secret in (name, quote(name), "Bí mật", "Secret ledger", digest, "x.docx"):
        assert secret not in caplog.text
    assert settings["tokens"][0] not in caplog.text


def status_of(client, settings):
    """Read /status with the bearer principal."""
    return client.get(PREFIX + "/status", headers=settings["headers"][0]).json()


def test_status_reports_attachment_capabilities(harness):
    """Core reports PDF and image extraction with the upload and page limits."""
    client, _, settings = harness
    client.app.state.page_jobs = FakeJobs()
    assert status_of(client, settings)["attachments"] == {
        "pdf": True,
        "image": True,
        "office": True,
        "text": True,
        "extensions": sorted(
            set(
                """
            avif bmp csv docx gif heic heif jpeg jpg md pdf png pptx tif tiff txt webp xlsx
            """.split()
            )
            | PLAIN_TEXT_SUFFIXES
            | CONVERTED_SUFFIXES
        ),
        "max_upload_bytes": 50 * 1024 * 1024,
        "max_vlm_pages": 4,
        "background_pages": 200,
        "media": None,
        "part_bytes": None,
        "max_pdf_bytes": 50 * 1024 * 1024,
    }


def test_status_promises_background_pages_only_when_they_will_be_read(
    harness, tmp_path
):
    """Without a page worker, or with uploads that are not kept, an upload reads four pages."""
    from src.application.services.harness_settings import (
        HarnessSettings,
        HarnessSettingsStore,
    )

    client, _, settings = harness

    def promised():
        """The two numbers the menu and the CLI choose from."""
        report = status_of(client, settings)["attachments"]
        return report["background_pages"], report["max_vlm_pages"]

    client.app.state.page_jobs = None
    assert promised() == (0, 4)
    client.app.state.page_jobs = FakeJobs()
    assert promised() == (200, 4)
    kept = HarnessSettingsStore(tmp_path)
    client.app.state.user_settings = kept
    kept.write(HarnessSettings(internet=True, keep_uploads=False))
    assert promised() == (0, 4)


def test_status_offers_recordings_only_when_they_can_be_heard_and_kept(
    harness, tmp_path
):
    """Without parts, a hearer, a page store or kept uploads the menu offers no recordings."""
    from src.application.services.harness_settings import (
        HarnessSettings,
        HarnessSettingsStore,
    )

    client, _, settings = harness
    state = client.app.state
    state.uploads = open_uploads(tmp_path / "state")
    state.artifact_store = open_stores(tmp_path)
    state.recording_jobs = hearer = SimpleNamespace(available=False)
    report = status_of(client, settings)["attachments"]
    assert report["media"] is None and report["part_bytes"] == 8 * 1024 * 1024
    assert attachments.media_refusal(client.app) == "media_unavailable"
    if not os.path.exists("/usr/bin/ffmpeg") or not os.path.exists("/usr/bin/gs"):
        pytest.skip("needs ffmpeg and Ghostscript")
    hearer.available = True
    report = status_of(client, settings)["attachments"]
    assert report["max_pdf_bytes"] == 500 * 1024 * 1024
    assert report["media"]["max_bytes"] == 1024**3
    assert report["media"]["audio_seconds"] == 7200
    assert report["media"]["video_seconds"] == 1800
    assert {"m4a", "mp4", "webm"} <= set(report["media"]["extensions"])
    state.user_settings = HarnessSettingsStore(tmp_path)
    state.user_settings.write(HarnessSettings(internet=True, keep_uploads=False))
    assert status_of(client, settings)["attachments"]["media"] is None
    assert attachments.media_refusal(client.app) == "media_keep_off"


@pytest.mark.usefixtures("text_only_unrestricted")
def test_unrestricted_status_reports_image_false(unrestricted):
    """Under unrestricted native PDF text stays available and images are off (D3)."""
    client, _, settings = unrestricted
    client.app.state.page_jobs = FakeJobs()
    assert status_of(client, settings)["attachments"] == {
        "pdf": True,
        "image": False,
        "office": True,
        "text": True,
        "extensions": sorted(
            ({"csv", "docx", "md", "pdf", "pptx", "txt", "xlsx"} | PLAIN_TEXT_SUFFIXES)
            | (CONVERTED_SUFFIXES - DRAWINGS - PICTURES - {"tif", "tiff"})
        ),
        "max_upload_bytes": 50 * 1024 * 1024,
        "max_vlm_pages": 0,
        "background_pages": 0,
        "media": None,
        "part_bytes": None,
        "max_pdf_bytes": 50 * 1024 * 1024,
    }


def test_missing_sandbox_tools_make_the_route_unavailable(harness, monkeypatch):
    """Without bwrap or pdftoppm the route and /status report attachments as unavailable."""
    client, _, settings = harness
    monkeypatch.setattr(attachments, "SANDBOX_TOOLS", ("/nonexistent/bwrap",))
    capability = status_of(client, settings)["attachments"]
    assert capability["pdf"] is False and capability["image"] is False
    assert capability["office"] is False and capability["extensions"] == []
    response = upload(client, settings, b"%PDF-1.4")
    assert response.status_code == 503
    assert code(response) == "attachments_unavailable"


# --- helpers ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,scanned",
    [
        ("", True),
        ("   \n ", True),
        ("12 34 -- 56", True),
        ("(cid:12)(cid:34) Name", True),
        ("Văn bản" + "�" * 2 + "a" * 50, True),
        ("Văn bản" + "�" + "a" * 150, False),
        ("Page one: Alpha 123", False),
    ],
)
def test_scanned_page_heuristic(text, scanned):
    """Empty, letterless, CID-mapped or more than 1 % replacement characters count as scanned."""
    assert attachments.is_scanned(text) is scanned


def test_page_lists_are_compressed_and_capped():
    """Page lists use ranges and are capped so the header stays small."""
    assert attachments.page_list([1, 2, 3, 5, 7, 8]) == "1–3, 5, 7–8"
    many = attachments.page_list(list(range(1, 60, 2)))
    assert many.endswith(", …") and many.count(",") == attachments.MAX_LISTED_RANGES


@pytest.mark.asyncio
async def test_join_waits_for_owned_work_when_cancelled():
    """Cancelling the waiter still lets owned work finish before the cancellation propagates."""
    finished = asyncio.Event()

    async def work():
        """Finish shortly after a cancellation of the waiter."""
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
            finished.set()
            raise

    task = asyncio.create_task(work())
    waiter = asyncio.create_task(attachments.join(task))
    await asyncio.sleep(0.01)
    task.cancel()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert finished.is_set()
    LOGGER.info("test_attachment_join_verified")


# --- 50 MiB uploads, disk spool and long documents (QW5) ----------------------------------------

MIB = 1024 * 1024


def padded_pdf(data, size):
    """Pad a PDF past size with an unreferenced stream the verifier never decodes."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject

    writer = PdfWriter(clone_from=io.BytesIO(data))
    stream = DecodedStreamObject()
    stream.set_data(b"\0" * size)
    writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def fake_pipeline(monkeypatch, pages, count, seen=None):
    """Skip the sandboxes: verification passes and the extractor returns a fixed prefix."""
    seen = {} if seen is None else seen

    def verified(source, name, **options):
        """Record the policy the route verifies with."""
        seen["verify"] = options
        return "application/pdf"

    def prefix(source, **options):
        """Record the extractor options and return the fixed pages."""
        seen["extract"] = options
        return pages, count

    as_sent(monkeypatch)
    monkeypatch.setattr(attachments, "verify_file", verified)
    monkeypatch.setattr(attachments, "extract_pdf_prefix", prefix)
    return seen


def test_shared_files_policy_is_unchanged():
    """Only the attachment route accepts 50 MiB; the database files policy keeps 25 MiB."""
    from src.application.services.file_storage_policy import DEFAULT_POLICY

    assert DEFAULT_POLICY.max_file_bytes == 25 * MIB
    assert attachments.SOURCE_POLICY.max_file_bytes == attachments.MAX_UPLOAD_BYTES
    assert attachments.SOURCE_POLICY.owner_bytes == DEFAULT_POLICY.owner_bytes
    assert attachments.SPOOL_RESERVE_BYTES == DEFAULT_POLICY.min_free_bytes


@needs_bwrap
def test_upload_between_the_old_and_new_limits_reaches_verification(harness):
    """12 MiB is no longer refused for its size; the real verifier judges the content."""
    client, _, settings = harness
    response = upload(client, settings, b"%PDF-1.4\n" + b"x" * (12 * MIB))
    assert response.status_code == 415
    assert code(response) == "file_damaged"


@needs_bwrap
def test_pdf_over_the_shared_policy_is_extracted(harness):
    """A 30 MiB PDF passes the real verifier and extractor with the raised source bound."""
    client, core, settings = harness
    data = padded_pdf(text_pdf([["Page one: Alpha 123"], ["Second page"]]), 30 * MIB)
    assert 25 * MIB < len(data) <= attachments.MAX_UPLOAD_BYTES
    response = upload(client, settings, data)
    assert response.status_code == 200
    body = response.json()
    assert body["upload_bytes"] == len(data)
    assert body["sha256"] == hashlib.sha256(data).hexdigest()
    assert body["page_count"] == 2 and body["included_pages"] == [1, 2]
    assert body["truncated"] is False
    assert "--- Trang 2 (native_pdf) ---\nSecond page" in body["content"]
    assert core.calls == []


@needs_bwrap
def test_long_pdf_over_the_document_text_cap_is_cut_not_refused(harness):
    """1.2 MB of text used to be attachment_text_limit; now the first pages are attached."""
    client, _, settings = harness
    pages = [[f"P{number} " + "x" * 96] * 200 for number in range(1, 61)]
    data = text_pdf(pages)
    with tempfile.TemporaryFile() as source:
        source.write(data)
        with pytest.raises(StoragePolicyError, match="extraction_limits_exceeded"):
            pdf_extractor.extract_pdf(source)
    response = upload(client, settings, data, name="sach.pdf")
    assert response.status_code == 200
    body = response.json()
    included = body["included_pages"]
    assert body["truncated"] is True and body["page_count"] == 60
    assert 1 <= len(included) < 60 and included == list(range(1, len(included) + 1))
    content = body["content"]
    assert content.startswith("Nội dung trích tự động từ PDF (60 trang).")
    assert f"Đã cắt bớt: chỉ gồm đến trang {included[-1]}" in content
    evidence = f"Attached file: sach.pdf\n\n{content}".encode()
    assert len(evidence) <= attachments.ATTACHMENT_BYTES


def test_route_passes_the_raised_bound_and_the_text_budget(harness, monkeypatch):
    """Verification and extraction get the 50 MiB source bound and the 64 KiB text budget."""
    client, _, settings = harness
    seen = fake_pipeline(monkeypatch, [{"page_number": 1, "text": "Alpha"}], 1, seen={})
    response = upload(client, settings, b"%PDF-1.4 synthetic")
    assert response.status_code == 200 and response.json()["truncated"] is False
    assert seen["verify"]["policy"] is attachments.SOURCE_POLICY
    assert seen["extract"] == dict(
        max_file_bytes=50 * MIB, text_budget=attachments.ATTACHMENT_BYTES
    )


def test_extractor_stopping_early_marks_the_document_cut(harness, monkeypatch):
    """Pages the extractor did not return make the document truncated even if the rest fits."""
    client, _, settings = harness
    pages = [{"page_number": 1, "text": "Alpha"}, {"page_number": 2, "text": "Beta"}]
    fake_pipeline(monkeypatch, pages, 5)
    body = upload(client, settings, b"%PDF-1.4 synthetic").json()
    assert body["truncated"] is True and body["page_count"] == 5
    assert body["included_pages"] == [1, 2]
    assert "Nội dung trích tự động từ PDF (5 trang)." in body["content"]
    assert "Đã cắt bớt: chỉ gồm đến trang 2" in body["content"]


def test_extractor_returning_every_page_is_not_cut(harness, monkeypatch):
    """When the extractor returned the last page and everything fits, nothing is marked cut."""
    client, _, settings = harness
    fake_pipeline(monkeypatch, [{"page_number": 1, "text": "Alpha"}], 1)
    body = upload(client, settings, b"%PDF-1.4 synthetic").json()
    assert body["truncated"] is False and "Đã cắt bớt" not in body["content"]


@pytest.mark.usefixtures("text_only_unrestricted")
def test_early_stop_on_unreadable_pages_still_reports_vision(unrestricted, monkeypatch):
    """Garbled pages the profile cannot read stay vision_unavailable, not a text limit."""
    client, _, settings = unrestricted
    fake_pipeline(monkeypatch, [{"page_number": 1, "text": "(cid:3)(cid:4)"}], 9)
    response = upload(client, settings, b"%PDF-1.4 synthetic")
    assert response.status_code == 503
    assert code(response) == "vision_unavailable"


@pytest.fixture
def spool_dir(tmp_path, monkeypatch):
    """Point the route at a fresh spool directory that does not exist yet."""
    path = tmp_path / "state" / "attachment-spool"
    path.parent.mkdir(mode=0o700)
    monkeypatch.setenv(attachments.SPOOL_ENV, str(path))
    return path


def record_spool(monkeypatch):
    """Record where each upload file the route opens actually lives."""
    opened = []
    original = attachments.spool_file

    def spool(declared):
        """Open the real spool file and note its kernel path."""
        handle, label = original(declared)
        opened.append((os.readlink(f"/proc/self/fd/{handle.fileno()}"), label))
        return handle, label

    monkeypatch.setattr(attachments, "spool_file", spool)
    return opened


@needs_bwrap
def test_upload_spools_to_the_configured_directory(
    harness, spool_dir, monkeypatch, caplog
):
    """The raw body lives in an unlinked file inside the private spool directory, never in TMPDIR."""
    client, _, settings = harness
    opened = record_spool(monkeypatch)
    with caplog.at_level(logging.INFO):
        response = upload(client, settings, text_pdf([["Spooled page"]]))
    assert response.status_code == 200
    assert len(opened) == 1
    location, label = opened[0]
    assert label == "disk"
    assert location.startswith(str(spool_dir) + "/") and location.endswith("(deleted)")
    assert spool_dir.stat().st_mode & 0o777 == 0o700
    assert list(spool_dir.iterdir()) == []
    assert "spool=disk" in caplog.text and str(spool_dir) not in caplog.text


@needs_bwrap
def test_upload_without_a_spool_setting_uses_the_temp_directory(
    harness, monkeypatch, caplog
):
    """Outside the stack (no variable) the process temp directory is used, as before."""
    client, _, settings = harness
    monkeypatch.delenv(attachments.SPOOL_ENV, raising=False)
    opened = record_spool(monkeypatch)
    with caplog.at_level(logging.INFO):
        response = upload(client, settings, text_pdf([["Default spool"]]))
    assert response.status_code == 200
    assert opened[0][1] == "tempdir"
    assert "spool=tempdir" in caplog.text


@pytest.mark.parametrize(
    "kind", ["relative", "open_mode", "symlink", "file", "no_parent"]
)
def test_unsafe_spool_directories_are_refused(
    harness, tmp_path, monkeypatch, kind, caplog
):
    """A relative, shared, linked, non-directory or unreachable spool fails closed before reading."""
    client, _, settings = harness
    target = tmp_path / "spool"
    if kind == "relative":
        value = "relative/spool"
    elif kind == "open_mode":
        target.mkdir(mode=0o700)
        target.chmod(0o755)
        value = str(target)
    elif kind == "symlink":
        real = tmp_path / "real"
        real.mkdir(mode=0o700)
        target.symlink_to(real)
        value = str(target)
    elif kind == "file":
        target.write_bytes(b"")
        value = str(target)
    else:
        value = str(tmp_path / "missing" / "spool")
    monkeypatch.setenv(attachments.SPOOL_ENV, value)
    with caplog.at_level(logging.INFO):
        response = upload(client, settings, b"%PDF-1.4 synthetic")
    assert response.status_code == 503
    assert code(response) == "attachments_unavailable"
    assert attachments.transfers(client.app).owners == []
    assert "product_attachment_spool_invalid" in caplog.text
    assert value not in caplog.text
    assert not (Path.cwd() / "relative").exists()


@pytest.mark.parametrize("chunked", [False, True])
def test_spool_keeps_its_free_space_reserve(harness, spool_dir, monkeypatch, chunked):
    """One byte short of upload plus reserve is a 507; the declared length or 50 MiB is the upload."""
    client, _, settings = harness
    data = b"%PDF-1.4 synthetic"
    upload_size = attachments.MAX_UPLOAD_BYTES if chunked else len(data)
    need = upload_size + attachments.SPOOL_RESERVE_BYTES
    fake_pipeline(monkeypatch, [{"page_number": 1, "text": "Alpha"}], 1)
    free = {"bytes": need - 1}
    monkeypatch.setattr(attachments, "free_bytes", lambda path: free["bytes"])

    def send():
        """Send the body with or without a declared length."""
        content = iter([data]) if chunked else data
        return client.post(
            URL, content=content, headers=upload_headers(settings, "a.pdf")
        )

    response = send()
    assert response.status_code == 507
    assert code(response) == "attachment_spool_full"
    assert attachments.transfers(client.app).owners == []
    free["bytes"] = need
    assert send().status_code == 200


def test_unreadable_spool_free_space_is_unavailable(harness, spool_dir, monkeypatch):
    """A failing statvfs fails closed as attachments_unavailable."""
    client, _, settings = harness

    def broken(path):
        """Fail like an unreadable filesystem."""
        raise OSError("private-detail")

    monkeypatch.setattr(attachments, "free_bytes", broken)
    response = upload(client, settings, b"%PDF-1.4 synthetic")
    assert response.status_code == 503
    assert code(response) == "attachments_unavailable"
    assert attachments.transfers(client.app).owners == []


# --- kept files: pages are saved, and read in the background when asked --------------------------

BACKGROUND = {"X-Aevra-Pages": "background"}
LONG_REPLY = {"text": "Điều khoản. " * 60, "tables": [], "uncertain_regions": []}


class FakeJobs:
    """Stand in for the page worker: it only counts how often it was woken."""

    def __init__(self):
        """Start with nothing asked."""
        self.woken = 0

    def wake(self):
        """Count one call."""
        self.woken += 1

    def sent_again(self, owner, sha256):
        """An upload with a record wakes the worker as well."""
        self.woken += 1

    def state(self, owner, sha256):
        """Say that the pages are being read."""
        return "reading"


def open_stores(tmp_path, **options):
    """A kept-files store with its page store."""
    from src.infrastructure.artifact_store import ArtifactStore
    from src.infrastructure.page_store import PageStore

    root = tmp_path / "kept"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root, free_reserve_bytes=0)
    options.setdefault("reserve_bytes", 0)
    store.pages = PageStore(tmp_path / "kept-pages", "0123456789ab", **options)
    return store


@pytest.fixture
def keeping(auth_settings, tmp_path):
    """A client whose app keeps uploads and their pages, with a stand-in for the page worker."""
    app, core = make_app(tmp_path)
    core.reply = LONG_REPLY
    store = open_stores(tmp_path)
    pages = store.pages
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        # Startup sets both from the state directory; this app has none.
        app.state.artifact_store, app.state.page_jobs = store, FakeJobs()
        yield SimpleNamespace(
            app=app,
            client=client,
            core=core,
            settings=auth_settings,
            store=store,
            jobs=app.state.page_jobs,
            owner=auth_settings["principals"][0],
        )
    pages.close()
    store.close()


def scan_pdf(count):
    """A PDF whose pages are one full-page picture each, every one different."""
    from PIL import Image

    pages = [Image.new("RGB", (300, 400), (200, 10 * n, 30)) for n in range(count)]
    output = io.BytesIO()
    pages[0].save(output, "PDF", save_all=True, append_images=pages[1:])
    return output.getvalue()


def joined_pdf(*parts):
    """One PDF with the pages of all the parts in order."""
    from pypdf import PdfReader, PdfWriter

    writer, output = PdfWriter(), io.BytesIO()
    for part in parts:
        writer.append(PdfReader(io.BytesIO(part)))
    writer.write(output)
    return output.getvalue()


def stamped_scan(letters):
    """A one-page scan with a few typed letters over it."""
    from pypdf import PdfReader, PdfWriter

    writer, output = PdfWriter(), io.BytesIO()
    page = writer.add_page(PdfReader(io.BytesIO(scan_pdf(1))).pages[0])
    page.merge_page(PdfReader(io.BytesIO(text_pdf([[letters]]))).pages[0])
    writer.write(output)
    return output.getvalue()


def kept_files(kept):
    """The rows of the owner's kept uploads."""
    return kept.store.list(kept.owner, "files")


def send(kept, data, name="doc.pdf", media="application/pdf", **extra):
    """Upload one file to the keeping app."""
    return upload(kept.client, kept.settings, data, name, media, **extra)


@needs_bwrap
def test_the_background_header_answers_without_the_model(keeping):
    """The reply comes while CORE is busy, says what is unread and leaves the reading to the worker."""
    data = joined_pdf(text_pdf([["Page one: Alpha 123"]]), scan_pdf(6))
    asyncio.run(keeping.app.state.product_harness.admission.acquire(whole=True))
    response = send(keeping, data, **BACKGROUND)
    assert response.status_code == 200, response.text
    body = response.json()
    assert keeping.core.calls == [] and keeping.jobs.woken == 1
    assert body["included_pages"] == [1] and body["omitted_pages"] == [2, 3, 4, 5, 6, 7]
    assert body["vlm_pages"] == [] and body["review_required"] is False
    assert body["pages"] == {
        "total": 7,
        "scanned": 6,
        "read": 0,
        "unreadable": 0,
        "over_limit": 0,
        "state": "reading",
    }
    assert "Page one: Alpha 123" in body["content"]
    assert "[Trang PDF 2–7 (tổng 6 trang PDF) là ảnh chưa đọc" in body["content"]
    assert "4 trang" not in body["content"]
    (row,) = kept_files(keeping)
    assert body["file_id"] == row["id"]
    assert keeping.store.pages.unread(keeping.owner, row["sha256"]) == [
        2,
        3,
        4,
        5,
        6,
        7,
    ]
    assert keeping.app.state.attachment_slot._value == attachments.EXTRACTIONS


@needs_bwrap
def test_a_file_of_scans_alone_is_accepted_before_any_page_is_read(keeping):
    """Only the note is left as text, and that is not an error."""
    body = send(keeping, scan_pdf(2), **BACKGROUND).json()
    assert body["included_pages"] == [] and body["omitted_pages"] == [1, 2]
    assert "--- Trang" not in body["content"] and "Trang PDF 1–2" in body["content"]


@needs_bwrap
@pytest.mark.parametrize("value", ["", "foreground"])
def test_another_header_value_reads_now(keeping, value):
    """Only the agreed word changes the reply."""
    body = send(keeping, scan_pdf(1), **{"X-Aevra-Pages": value}).json()
    assert body["vlm_pages"] == [1]


@needs_bwrap
def test_without_a_page_worker_the_header_changes_nothing(keeping):
    """Nobody would read the pages later, so the first ones are read now."""
    keeping.app.state.page_jobs = None
    body = send(keeping, scan_pdf(1), **BACKGROUND).json()
    assert body["vlm_pages"] == [1] and body["pages"]["state"] == "done"


@needs_bwrap
def test_the_file_is_kept_before_its_first_page_is_read(keeping):
    """At the first model call the file and its record are there."""
    seen = []

    def reply():
        """Look at the stores while the model reads."""
        for row in kept_files(keeping):
            seen.append(keeping.store.pages.record(keeping.owner, row["sha256"]))
        return LONG_REPLY

    keeping.core.reply = reply
    send(keeping, scan_pdf(1))
    assert len(seen) == 1 and seen[0]["items"] == [{"n": 1, "why": "no_text"}]


@needs_bwrap
def test_the_same_scan_again_reads_only_what_is_left(keeping):
    """Four pages an upload without the header, each read once and kept."""
    data = scan_pdf(6)
    first = send(keeping, data).json()
    assert first["vlm_pages"] == [1, 2, 3, 4] and first["omitted_pages"] == [5, 6]
    assert first["pages"]["read"] == 4 and first["review_required"] is True
    assert len(keeping.core.calls) == 4
    assert "Trang PDF 5–6" in first["content"]
    second = send(keeping, data).json()
    assert second["file_id"] == first["file_id"] and len(keeping.core.calls) == 6
    assert second["vlm_pages"] == [1, 2, 3, 4, 5, 6] and second["omitted_pages"] == []
    assert second["pages"]["state"] == "done"
    third = send(keeping, data, **BACKGROUND).json()
    assert third["content"] == second["content"] and len(keeping.core.calls) == 6


@needs_bwrap
def test_core_failing_after_the_file_is_kept_does_not_refuse_it(keeping):
    """The page read before the failure stays, and the reply names the others."""
    replies = iter([LONG_REPLY])

    def reply():
        """Answer once and then report another model."""
        keeping.core.alias = "wrong-alias"
        return next(replies)

    keeping.core.reply = reply
    response = send(keeping, scan_pdf(3))
    assert response.status_code == 200
    body = response.json()
    assert body["vlm_pages"] == [1] and body["omitted_pages"] == [2, 3]
    assert body["pages"]["read"] == 1 and len(kept_files(keeping)) == 1
    assert not keeping.app.state.product_harness.admission.taken


@needs_bwrap
def test_a_busy_core_does_not_refuse_a_kept_file(keeping, monkeypatch):
    """Waiting for CORE in vain costs one wait, not one for each page."""
    monkeypatch.setattr(attachments, "ADMISSION_SECONDS", 0.05)
    waited = []
    original = attachments.read_with_vision

    async def counted(*args):
        """Count the waits."""
        waited.append(1)
        return await original(*args)

    monkeypatch.setattr(attachments, "read_with_vision", counted)
    asyncio.run(keeping.app.state.product_harness.admission.acquire(whole=True))
    body = send(keeping, scan_pdf(3)).json()
    assert body["omitted_pages"] == [1, 2, 3] and len(waited) == 1


@needs_bwrap
@pytest.mark.parametrize("kept", [True, False])
def test_an_upload_that_waits_for_core_holds_no_extraction_slot(keeping, kept):
    """Others can send files while CORE reads these pages, for their owner."""
    app, seen = keeping.app, []
    service = app.state.product_harness
    if not kept:
        app.state.artifact_store = None

    def reply():
        """Note the free slots and whose place it is."""
        slot = app.state.attachment_slot
        admission = service.admission
        seen.append((slot._value, dict(admission._held)))
        return LONG_REPLY

    keeping.core.reply = reply
    assert send(keeping, scan_pdf(2)).json()["vlm_pages"] == [1, 2]
    owner = next(iter(seen[0][1]))
    assert seen == [(attachments.EXTRACTIONS, {owner: 1})] * 2
    assert str(owner) == str(keeping.owner)
    assert not service.admission.taken


@needs_bwrap
def test_a_page_too_dense_stays_unread_and_the_next_is_read(keeping):
    """The page's own fault does not stop the others; the worker tries it again."""
    keeping.core.finish = ["length", "stop"]
    body = send(keeping, scan_pdf(2)).json()
    assert body["vlm_pages"] == [2] and body["omitted_pages"] == [1]
    assert body["pages"]["read"] == 1 and body["pages"]["unreadable"] == 0


@needs_bwrap
def test_a_scan_with_a_few_typed_letters_is_read(keeping):
    """The typed letters used to hide the scan; now both are in the text."""
    body = send(keeping, stamped_scan("CamScanner")).json()
    assert body["vlm_pages"] == [1] and len(keeping.core.calls) == 1
    assert "Điều khoản." in body["content"]
    assert "[Chữ gõ trên trang: CamScanner]" in body["content"]


@needs_bwrap
def test_a_blank_page_is_neither_read_nor_reported(keeping):
    """A page that paints nothing costs no model call."""
    body = send(keeping, joined_pdf(text_pdf([["Alpha"]]), blank_pdf(1))).json()
    assert keeping.core.calls == [] and body["omitted_pages"] == []
    assert body["included_pages"] == [1, 2] and "(Trang trống.)" in body["content"]


@needs_bwrap
def test_a_failed_description_is_shown_but_the_page_stays_to_be_read(keeping):
    """The words serve this turn; the worker reads the picture again and describes it."""
    keeping.core.reply = {"text": "PHỞ BÒ", "tables": [], "uncertain_regions": []}
    keeping.core.description = None
    body = send(keeping, scan_pdf(1)).json()
    assert "PHỞ BÒ" in body["content"] and body["vlm_pages"] == [1]
    assert attachments.NO_DESCRIPTION not in body["content"]
    assert body["pages"]["read"] == 0


@needs_bwrap
def test_a_long_typed_start_leaves_later_scans_to_the_worker(keeping, monkeypatch):
    """Text past the reply is not waited for."""
    pages = [
        {"page_number": 1, "text": "a" * 40_000},
        {"page_number": 2, "text": "b" * 40_000},
        {"page_number": 3, "text": ""},
    ]
    monkeypatch.setattr(attachments, "extract_pdf_prefix", lambda *a, **k: (pages, 3))
    data = joined_pdf(text_pdf([["a"], ["b"]]), scan_pdf(1))
    body = send(keeping, data).json()
    assert keeping.core.calls == [] and body["omitted_pages"] == [3]
    assert "trang PDF 2. Đọc tiếp bằng file.read_range" in body["content"]


def test_pages_past_the_automatic_limit_are_not_read_by_an_upload(keeping, monkeypatch):
    """Of 201 scans the last one is only read when somebody asks for it."""
    pages = [{"page_number": n, "text": ""} for n in range(1, 202)]
    fake_pipeline(monkeypatch, pages, 201)
    monkeypatch.setattr(
        "apps.harness.page_content.survey",
        lambda source, pages, **options: {n: "no_text" for n in range(1, 202)},
    )
    body = send(keeping, b"%PDF-1.4 synthetic", **BACKGROUND).json()
    assert body["pages"]["scanned"] == 200 and body["pages"]["over_limit"] == 1
    (row,) = kept_files(keeping)
    for number in range(1, 201):
        page = dict(n=number, state="read", text=f"Trang số {number}")
        keeping.store.pages.save_page(keeping.owner, row["sha256"], page)
    rendered = []
    monkeypatch.setattr(
        attachments, "prepare_page", lambda *args: rendered.append(args[2])
    )
    body = send(keeping, b"%PDF-1.4 synthetic").json()
    assert rendered == [] and body["omitted_pages"] == [201]


@needs_bwrap
@pytest.mark.parametrize("off", ["store", "setting", "pages", "full", "refused"])
@pytest.mark.parametrize("extra", [{}, BACKGROUND], ids=["plain", "background"])
def test_without_room_for_pages_the_upload_reads_as_before(
    keeping, tmp_path, monkeypatch, off, extra
):
    """No kept file or no page record: up to four pages are read and the old text is given."""
    if off == "store":
        keeping.app.state.artifact_store = None
    elif off == "setting":
        monkeypatch.setattr(attachments, "keep_uploads_on", lambda app: False)
    elif off == "pages":
        keeping.store.pages = None
    elif off == "full":
        keeping.store.pages.quota = 0
    else:
        keeping.store.quota = 10
    body = send(keeping, scan_pdf(5), **extra).json()
    assert body["vlm_pages"] == [1, 2, 3, 4] and body["omitted_pages"] == [5]
    assert (
        "Trang quét chưa đọc (vượt giới hạn 4 trang quét mỗi tệp): 5."
        in (body["content"])
    )
    assert body["pages"] is None and keeping.jobs.woken == 0
    assert (body["file_id"] is not None) == (off in {"pages", "full"})


@needs_bwrap
def test_a_refused_upload_leaves_nothing_unless_it_was_kept_before(keeping):
    """Without room for pages a failing CORE refuses the file, which is then not kept either."""
    known = scan_pdf(1)
    earlier = send(keeping, known, **BACKGROUND).json()["file_id"]
    keeping.store.pages.quota = 0
    keeping.core.alias = "wrong-alias"
    assert send(keeping, scan_pdf(2)).status_code == 503
    assert [row["id"] for row in kept_files(keeping)] == [earlier]
    keeping.store.pages.forget(keeping.owner, kept_files(keeping)[0]["sha256"])
    assert send(keeping, known).status_code == 503
    assert [row["id"] for row in kept_files(keeping)] == [earlier]


@needs_bwrap
@pytest.mark.parametrize("error", [CoreRequestRejected("payload_shape"), OSError()])
def test_no_failure_of_an_upload_leaves_its_file_behind(keeping, monkeypatch, error):
    """Whatever ends the request with an error, the client never learns the id of the file."""

    async def fail(*args, **options):
        """Refuse every page."""
        raise error

    monkeypatch.setattr(attachments, "transcribe_image", fail)
    keeping.store.pages.quota = 0
    if isinstance(error, OSError):
        assert send(keeping, scan_pdf(1)).status_code == 503
    else:
        with pytest.raises(CoreRequestRejected):
            send(keeping, scan_pdf(1))
    assert kept_files(keeping) == []


@needs_bwrap
def test_a_first_page_over_the_limit_is_refused_and_not_kept(keeping):
    """The refusal of a typed file comes before keeping it."""
    response = send(keeping, text_pdf([["x" * 100] * 700]))
    assert (response.status_code, code(response)) == (413, "attachment_text_limit")
    assert kept_files(keeping) == []


@needs_bwrap
def test_a_file_deleted_while_it_is_surveyed_leaves_no_record(keeping, monkeypatch):
    """The owner deletes the file in the Files panel: its pages must not come back."""
    from apps.harness import page_content

    original = page_content.survey

    def deleting(source, pages, **options):
        """Delete the kept file in the middle of the survey."""
        for row in kept_files(keeping):
            keeping.store.remove(keeping.owner, attachments.UUID(row["id"]), "files")
        return original(source, pages, **options)

    monkeypatch.setattr(page_content, "survey", deleting)
    body = send(keeping, scan_pdf(1), **BACKGROUND).json()
    assert body["vlm_pages"] == [1] and body["pages"] is None
    assert body["file_id"] is None
    assert keeping.store.pages.records() == []


@needs_bwrap
def test_a_file_deleted_while_a_page_is_read_is_not_named_as_kept(keeping):
    """The reply still has the text, but no id of a file that is gone."""

    def reply():
        """Delete the file while the model reads."""
        for row in kept_files(keeping):
            keeping.store.remove(keeping.owner, attachments.UUID(row["id"]), "files")
        return LONG_REPLY

    keeping.core.reply = reply
    body = send(keeping, scan_pdf(1)).json()
    assert body["vlm_pages"] == [1] and "Điều khoản." in body["content"]
    assert body["file_id"] is None and body["pages"] is None
    assert keeping.store.pages.records() == []


@needs_bwrap
def test_saved_pages_that_fill_the_reply_leave_the_rest_to_the_worker(keeping):
    """Nobody waits for a page whose text would not fit any more."""
    data = scan_pdf(7)
    send(keeping, data, **BACKGROUND)
    (row,) = kept_files(keeping)
    for number in range(1, 6):
        page = dict(n=number, state="read", text="chữ " * 3000)
        keeping.store.pages.save_page(keeping.owner, row["sha256"], page)
    body = send(keeping, data).json()
    assert keeping.core.calls == [] and body["omitted_pages"] == [6, 7]


@pytest.mark.usefixtures("text_only_unrestricted")
@needs_bwrap
def test_unrestricted_keeps_the_file_without_a_page_record(
    auth_settings, tmp_path, monkeypatch
):
    """Without vision nothing would ever read the pages, so the old text stays."""
    deployed(monkeypatch, "unrestricted")
    app, core = make_app(tmp_path)
    store = open_stores(tmp_path)
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        app.state.artifact_store, app.state.page_jobs = store, FakeJobs()
        data = joined_pdf(text_pdf([["Alpha"]]), scan_pdf(1))
        body = upload(client, auth_settings, data, **BACKGROUND).json()
    assert "profile đang chạy chưa bật đọc ảnh): 2." in body["content"]
    assert body["file_id"] and body["pages"] is None
    assert store.pages.records() == [] and core.calls == []
    store.pages.close()
    store.close()


def with_and_without(kept, data, name, media="application/octet-stream"):
    """The replies to one upload from an app that keeps pages and one that keeps nothing."""
    first = send(kept, data, name, media).json()
    kept.app.state.artifact_store = None
    second = send(kept, data, name, media).json()
    return first, second


@needs_bwrap
def test_files_without_scans_or_pictures_give_the_same_text(keeping):
    """Typed PDFs, short and cut, Office files and plain text read byte for byte as before."""
    from office_builders import docx_bytes, pptx_bytes, xlsx_bytes

    long = [[f"P{number} " + "Lorem ipsum " * 7] * 160 for number in range(1, 8)]
    store = keeping.store
    for name, data in {
        "short.pdf": text_pdf([["Page one: Alpha 123"], ["Second page text"]]),
        "long.pdf": text_pdf(long),
        "a.docx": docx_bytes(["Đoạn một", "Đoạn hai"]),
        "a.xlsx": xlsx_bytes({"Tháng 1": [["1", "2"]]}),
        "a.pptx": pptx_bytes([["Tiêu đề"], ["Ý chính"]]),
        "a.txt": "Dòng một\nDòng hai".encode(),
    }.items():
        keeping.app.state.artifact_store = store
        first, second = with_and_without(keeping, data, name)
        assert first["file_id"] and not second["file_id"]
        assert (first["kept_size"], second["kept_size"]) == (len(data), None)
        for key in ("file_id", "index_state", "pages", "kept_size"):
            first.pop(key), second.pop(key)
        assert first == second, name
    assert keeping.core.calls == []


@needs_bwrap
def test_a_photo_is_kept_and_read_as_before(keeping):
    """A single picture has no page record: it is read before the reply, header or not."""
    data = picture()
    body = send(keeping, data, "a.png", "image/png", **BACKGROUND).json()
    assert body["vlm_pages"] == [1] and body["file_id"] and body["pages"] is None
    assert keeping.store.pages.records() == []


def deck_with(*slides):
    """A deck from (text, colour or None) pairs, a picture on each slide with a colour."""
    from PIL import Image
    from pptx import Presentation

    document, output = Presentation(), io.BytesIO()
    for text, color in slides:
        slide = document.slides.add_slide(document.slide_layouts[6])
        if text:
            slide.shapes.add_textbox(0, 0, 99999, 99999).text_frame.text = text
        if color:
            shown = io.BytesIO()
            Image.new("RGB", (300, 200), color).save(shown, "PNG")
            slide.shapes.add_picture(shown, 0, 0)
    document.save(output)
    return output.getvalue()


@needs_bwrap
def test_pictures_of_a_deck_are_queued_and_shown_once_read(keeping):
    """The upload waits for none; what was read by then stands on its own slide."""
    data = deck_with(("Mở đầu", "red"), ("Kết luận", "blue"))
    first = send(keeping, data, "a.pptx", "application/octet-stream").json()
    assert keeping.core.calls == [] and keeping.jobs.woken == 1
    assert first["pages"]["scanned"] == 2 and first["included_pages"] == [1, 2]
    assert "có 2 hình chưa được đọc" in first["content"]
    (row,) = kept_files(keeping)
    page = dict(n=1, state="read", text="Doanh thu 120")
    keeping.store.pages.save_page(keeping.owner, row["sha256"], page)
    second = send(keeping, data, "a.pptx", "application/octet-stream").json()
    assert (
        "--- Slide 1 ---\nMở đầu\n--- Hình 1 (local_vlm) ---\nDoanh thu 120\n"
        in (second["content"])
    )
    assert (
        "1 hình đã đọc" in second["content"]
        and "1 hình chưa đọc" in (second["content"])
    )
    assert second["vlm_pages"] == [1] and second["omitted_pages"] == [2]


@needs_bwrap
def test_a_deck_of_pictures_alone_is_accepted_only_when_it_is_kept(keeping):
    """There is no text yet, but the pictures will be read."""
    data = deck_with((None, "red"))
    body = send(keeping, data, "a.pptx", "application/octet-stream").json()
    assert body["file_id"] and body["included_pages"] == []
    assert body["content"].endswith(
        "có 1 hình chưa được đọc: chữ và số liệu trong hình không có ở đây."
    )
    keeping.app.state.artifact_store = None
    response = send(keeping, data, "a.pptx", "application/octet-stream")
    assert (response.status_code, code(response)) == (422, "attachment_pictures_only")


@needs_bwrap
def test_a_file_of_icons_alone_is_refused_and_not_kept(keeping):
    """No picture in it is ever read, so there is nothing to attach."""
    from docx import Document
    from PIL import Image

    icon, output, document = io.BytesIO(), io.BytesIO(), Document()
    Image.new("RGB", (20, 20), "red").save(icon, "PNG")
    document.add_picture(icon)
    document.save(output)
    response = send(keeping, output.getvalue(), "a.docx", "application/octet-stream")
    assert (response.status_code, code(response)) == (422, "attachment_pictures_only")
    assert kept_files(keeping) == [] and keeping.store.pages.records() == []


@needs_bwrap
def test_a_refused_file_of_drawings_pushes_no_older_file_out(keeping, monkeypatch):
    """At the limit of the file store, keeping a file costs the least recently used one."""
    from docx import Document

    from src.infrastructure import artifact_store
    from tests.test_office_pictures import EMF, changed, media, picture

    data = scan_pdf(1)
    assert send(keeping, data, **BACKGROUND).status_code == 200
    monkeypatch.setattr(artifact_store, "MAX_OWNER_ITEMS", 1)
    output, document = io.BytesIO(), Document()
    document.add_picture(io.BytesIO(picture("red")))
    document.save(output)
    drawing = output.getvalue()
    drawing = changed(drawing, {media(drawing, picture("red")): EMF})
    response = send(keeping, drawing, "a.docx", "application/octet-stream")
    assert (response.status_code, code(response)) == (422, "attachment_pictures_only")
    assert [row["name"] for row in kept_files(keeping)] == ["doc.pdf"]
    assert len(keeping.store.pages.records()) == 1


@needs_bwrap
@pytest.mark.parametrize("kept_before", [False, True])
@pytest.mark.asyncio
async def test_leaving_during_the_second_page_keeps_only_a_file_kept_before(
    auth_settings, tmp_path, kept_before
):
    """A cancelled upload leaves neither a file nor its text, and nothing stays locked."""
    core = MockCore(reply=LONG_REPLY)
    app, _ = make_app(tmp_path, core)
    store, second = open_stores(tmp_path), asyncio.Event()

    def reply():
        """Hold the second page until the client has gone."""
        core.block, core.started = asyncio.Event(), second
        return LONG_REPLY

    core.reply = reply
    owner, data = auth_settings["principals"][0], scan_pdf(2)
    store.put(owner, scan_pdf(1), name="b.pdf", kind="files", source="upload")
    if kept_before:
        store.put(owner, data, name="a.pdf", kind="files", source="upload")
    before = store.list(owner, "files")
    async with app.router.lifespan_context(app):
        app.state.artifact_store, app.state.page_jobs = store, FakeJobs()
        messages = [
            {"type": "http.request", "body": data, "more_body": False},
        ]
        size = len(messages[0]["body"])

        async def receive():
            """Send the body, then disconnect once the second page is being read."""
            if messages:
                return messages.pop(0)
            await second.wait()
            return {"type": "http.disconnect"}

        scope = raw_scope(auth_settings, "a.pdf", "application/pdf", size)
        assert await drive(app, scope, receive) == 499
        assert app.state.attachment_slot._value == attachments.EXTRACTIONS
        assert not app.state.product_harness.admission.taken
    after = store.list(owner, "files")
    assert {row["id"] for row in after} == {row["id"] for row in before}
    digest = hashlib.sha256(data).hexdigest()
    assert [row["sha256"] for row in store.pages.records()] == [digest] * kept_before
    # What was read of a file that stays is not lost.
    assert store.pages.unread(owner, digest) == [2] * kept_before
    store.pages.close()
    store.close()


@needs_bwrap
@pytest.mark.parametrize("kept_before", [False, True])
@pytest.mark.asyncio
async def test_leaving_during_the_survey_wakes_the_worker_only_for_a_file_that_stays(
    auth_settings, tmp_path, monkeypatch, kept_before
):
    """The record is written after the client left; it goes again with the file it belongs to."""
    from apps.harness import page_content

    app, _ = make_app(tmp_path)
    store, surveying = open_stores(tmp_path), asyncio.Event()
    loop, gone = asyncio.get_running_loop(), threading.Event()
    original = page_content.survey

    def survey(*args, **options):
        """Go on only after the client has left."""
        loop.call_soon_threadsafe(surveying.set)
        assert gone.wait(10)
        return original(*args, **options)

    monkeypatch.setattr(page_content, "survey", survey)
    owner, data = auth_settings["principals"][0], scan_pdf(2)
    if kept_before:
        store.put(owner, data, name="a.pdf", kind="files", source="upload")
    async with app.router.lifespan_context(app):
        app.state.artifact_store, app.state.page_jobs = store, FakeJobs()
        messages = [
            {"type": "http.request", "body": data, "more_body": False},
        ]
        size = len(messages[0]["body"])

        async def receive():
            """Send the body, then disconnect during the survey."""
            if messages:
                return messages.pop(0)
            await surveying.wait()
            loop.call_later(0.2, gone.set)
            return {"type": "http.disconnect"}

        scope = raw_scope(auth_settings, "a.pdf", "application/pdf", size)
        assert await drive(app, scope, receive) == 499
        assert app.state.page_jobs.woken == kept_before
        assert len(store.pages.records()) == kept_before
        assert len(store.list(owner, "files")) == kept_before
        assert app.state.attachment_slot._value == attachments.EXTRACTIONS
    store.pages.close()
    store.close()


@needs_bwrap
def test_the_page_lines_of_the_log_hold_no_name_text_or_digest(keeping, caplog):
    """Counts, page numbers, codes and at most the start of a digest."""
    keeping.core.finish = ["length", "stop"]
    data = scan_pdf(2)
    with caplog.at_level(logging.DEBUG):
        assert send(keeping, data, "Bí mật riêng.pdf").status_code == 200
    assert "product_attachment_page_unread" in caplog.text
    for secret in (
        "Bí mật",
        quote("Bí mật"),
        "Điều khoản",
        kept_files(keeping)[0]["sha256"],
    ):
        assert secret not in caplog.text


def test_a_saved_page_never_asks_to_attach_the_file_again():
    """A failed description leaves only the words; a good one stays with them."""
    vision = {
        "text": "PHỞ BÒ",
        "tables": [{"rows": [["a"]]}],
        "uncertain_regions": ["x"],
    }
    kept = attachments.page_result({**vision, "description": None}, "Trang 1")
    assert attachments.NO_DESCRIPTION not in kept.pop("text")
    assert kept == {"state": "read", "tables": 1, "uncertain": 1, "typed": "Trang 1"}
    described = attachments.page_result({**vision, "description": "Một biển hiệu."})
    assert described["text"] == attachments.vision_text(
        {**vision, "description": "Một biển hiệu."}
    )


@needs_bwrap
def test_the_reply_tells_the_size_of_a_picture_as_it_is_kept(keeping):
    """A clip starts from the kept picture, so the page must not judge it by what was sent."""
    from PIL import Image

    output = io.BytesIO()
    Image.new("RGB", (300, 200), "red").save(output, "BMP")
    body = send(keeping, output.getvalue(), "a.bmp", "image/bmp").json()
    (row,) = kept_files(keeping)
    assert body["kept_size"] == row["size"] < body["upload_bytes"]


# --- the pictures of edited copies -------------------------------------------------------------


@pytest.fixture
def copies(tmp_path, monkeypatch):
    """One owner's stores, a clock to move, and what a chat about a file and its copies shows."""
    from tests import test_edited_copy_text as edits

    monkeypatch.setattr(attachments, "COPY_TEXTS", {})
    store, owner, clock = open_stores(tmp_path), uuid4(), [1000.0]
    monkeypatch.setattr(attachments.time, "monotonic", lambda: clock[0])
    request, _ = edits.with_jobs(store)

    def shown(first, *made):
        """The text of the newest copy as the model gets it."""
        chat = edits.chat_of([(first, "cũ")], made)
        return edits.shown_of(request, owner, chat)

    yield SimpleNamespace(
        store=store,
        owner=owner,
        clock=clock,
        request=request,
        shown=shown,
        upload=lambda name, data: store.put(owner, data, name=name, kind="files"),
        copied=lambda name, data, source: edits.copied(
            store, owner, name, data, source
        ),
        read_before=lambda *rest: edits.read_before(store, owner, *rest),
    )
    store.pages.close()
    store.close()


@needs_bwrap
def test_a_second_edit_takes_over_what_was_read_in_the_first(copies):
    """Each copy names the first file only, whose pictures nobody read."""
    from tests.test_office_pictures import picture as colored
    from tests.test_office_pictures import word

    red, blue, green = (colored(color) for color in ("red", "blue", "green"))
    first = copies.upload("bc.docx", word(red))
    one = copies.copied("bc - bản sửa.docx", word(red, blue), first)
    assert "có 2 hình chưa được đọc" in copies.shown(first, one)
    for number, text in enumerate(("Hình đỏ", "Hình xanh"), 1):
        page = dict(n=number, state="read", text=text)
        copies.store.pages.save_page(copies.owner, one["sha256"], page)
    # Two edits in one go: the copy between them is never shown.
    two = copies.copied("bc - bản sửa 2.docx", word(blue), one)
    three = copies.copied("bc - bản sửa 3.docx", word(blue, green, red), two)
    text = copies.shown(first, one, two, three)
    assert "--- Hình 1 (local_vlm) ---\nHình xanh" in text
    assert "--- Hình 3 (local_vlm) ---\nHình đỏ" in text
    assert copies.store.pages.unread(copies.owner, three["sha256"]) == [2]


@needs_bwrap
def test_a_new_copy_looks_at_few_older_ones_and_at_the_upload(copies, monkeypatch):
    """Each older version costs a sandbox run, and one new picture would ask for all of them."""
    from tests.test_office_pictures import picture as colored
    from tests.test_office_pictures import word

    red, blue = colored("red"), colored("blue")
    first = copies.upload("bc.docx", word(red))
    copies.read_before(first, "docx", "Hình đỏ")
    made = []
    for number in range(attachments.OLDER_COPIES + 3):
        shown = word(colored("green", (200, 160 + number)))
        made.append(copies.copied(f"bc - bản sửa {number}.docx", shown, first))
        copies.shown(first, *made)
        page = dict(n=1, state="read", text=f"Hình {number}")
        copies.store.pages.save_page(copies.owner, made[-1]["sha256"], page)
    runs, real = [], attachments.list_pictures
    monkeypatch.setattr(
        attachments,
        "list_pictures",
        lambda *args, **more: runs.append(1) or real(*args, **more),
    )
    made.append(copies.copied("bc - bản sửa 9.docx", word(blue, red), first))
    assert "Hình đỏ" in copies.shown(first, *made)
    # The new copy itself, the older ones and the upload.
    assert len(runs) == 1 + attachments.OLDER_COPIES + 1


@needs_bwrap
def test_one_older_copy_that_fails_does_not_hide_the_upload(copies, monkeypatch):
    """The text read before the first edit was lost until every picture was read again."""
    from tests.test_office_pictures import picture as colored
    from tests.test_office_pictures import word

    red, blue, green = (colored(color) for color in ("red", "blue", "green"))
    first = copies.upload("bc.docx", word(red))
    copies.read_before(first, "docx", "Hình đỏ")
    one = copies.copied("bc - bản sửa.docx", word(red, blue), first)
    assert "Hình đỏ" in copies.shown(first, one)
    runs, real = [], attachments.list_pictures

    def list_pictures(*args, **more):
        """The second run, of the older copy, passes its limit."""
        runs.append(1)
        if len(runs) == 2:
            raise StoragePolicyError("docx_processing_timeout", 413)
        return real(*args, **more)

    monkeypatch.setattr(attachments, "list_pictures", list_pictures)
    two = copies.copied("bc - bản sửa 2.docx", word(green, red), one)
    assert "Hình đỏ" in copies.shown(first, one, two) and len(runs) == 3


@needs_bwrap
def test_a_passing_failure_to_open_a_copy_is_tried_again(copies, monkeypatch):
    """One late sandbox left the pictures unread until the app was started again."""
    from apps.harness import page_content
    from tests.test_office_pictures import picture as colored
    from tests.test_office_pictures import word

    first = copies.upload("bc.docx", word(colored("red")))
    copies.read_before(first, "docx", "Hình đỏ")
    pictures = word(colored("red"), colored("blue"))
    copy = copies.copied("bc - bản sửa.docx", pictures, first)
    tries, real = [], page_content.list_pictures

    def late(*_, **__):
        """The sandbox passes its time limit."""
        tries.append(copies.clock[0])
        raise StoragePolicyError("docx_processing_timeout", 413)

    monkeypatch.setattr(page_content, "list_pictures", late)
    for _ in range(200):
        text = copies.shown(first, copy)
        assert "Đoạn 1" in text and "có 2 hình chưa được đọc" in text
        copies.clock[0] += 60
    # A lasting failure costs less and less: not a sandbox run for every message.
    waits = [after - before for before, after in zip(tries, tries[1:])]
    assert waits[:4] == [60, 120, 240, 480] and max(waits) == 3600
    # A busy extraction is no reason to wait for what only adds pictures.
    monkeypatch.setattr(page_content, "list_pictures", real)
    copies.clock[0] += 3600
    slot = attachments.upload_slot(copies.request.app)
    for _ in range(attachments.EXTRACTIONS):
        asyncio.run(slot.acquire())
    assert "Hình đỏ" not in copies.shown(first, copy)
    slot.release()
    assert "Hình đỏ" in copies.shown(first, copy)


@needs_bwrap
def test_a_copy_that_cannot_be_read_again_keeps_its_text(copies, monkeypatch):
    from tests.test_office_pictures import picture as colored
    from tests.test_office_pictures import word

    first = copies.upload("bc.docx", word(colored("red")))
    copy = copies.copied("bc - bản sửa.docx", word(colored("red")), first)
    copies.store.pages.quota, quota = 0, copies.store.pages.quota
    assert "Đoạn 1" in copies.shown(first, copy)
    copies.store.pages.quota = quota

    async def broken(*_):
        raise StoragePolicyError("docx_processing_timeout", 413)

    with monkeypatch.context() as patched:
        patched.setattr(attachments, "stored_text", broken)
        copies.clock[0] += 60
        assert "Đoạn 1" in copies.shown(first, copy)
    assert copies.store.pages.record(copies.owner, copy["sha256"]) is None
    copies.clock[0] += 120
    copies.shown(first, copy)
    assert copies.store.pages.unread(copies.owner, copy["sha256"]) == [1]
