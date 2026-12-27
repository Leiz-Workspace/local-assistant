"""Exercise the document extraction route: auth, upload bounds, real sandboxed extraction and cancellation (ADR-201 S2)."""

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import tempfile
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
from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import pdf_extractor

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
    monkeypatch.delenv(attachments.ENABLED_ENV, raising=False)
    original = attachments.transcribe_image

    async def guarded(image_base64, *, transport=None, **options):
        """Fail the test before any network call that is not mocked."""
        assert transport is not None, "vision call without a mock transport"
        return await original(image_base64, transport=transport, **options)

    monkeypatch.setattr(attachments, "transcribe_image", guarded)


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
    assert not client.app.state.attachment_slot.locked()


@needs_bwrap
def test_body_of_exactly_the_limit_reaches_verification(harness, monkeypatch):
    """Exactly the limit is accepted by the size check and then judged by the real verifier."""
    client, _, settings = harness
    monkeypatch.setattr(attachments, "MAX_UPLOAD_BYTES", 4096)
    response = upload(client, settings, b"%PDF-1.4\n" + b"x" * (4096 - 9))
    assert response.status_code == 415
    assert code(response) == "invalid_file_content"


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
    assert not client.app.state.attachment_slot.locked()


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
        ("report.docm", "attachment_type_unsupported"),
        ("notes.rtf", "attachment_type_unsupported"),
        ("tool.exe", "attachment_type_unsupported"),
        ("noext", "attachment_type_unsupported"),
    ],
)
def test_unsafe_or_unsupported_names_are_refused(harness, name, expected):
    """An encoded %2F stays a refused character, never a path, and other formats are refused."""
    client, _, settings = harness
    response = upload(client, settings, b"%PDF-1.4", name=name)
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
    assert not client.app.state.product_harness.admission.locked()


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
        assert not app.state.product_harness.admission.locked()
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

    async def read(service, page, describing):
        """Return a sign with a long description."""
        return {**vision, "description": "m" * 2_700}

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
        assert not app.state.product_harness.admission.locked()
        assert not app.state.attachment_slot.locked()


# --- unrestricted (D3)------------------------------------------------------------------------


@pytest.fixture
def unrestricted(auth_settings, tmp_path, monkeypatch):
    """Compose the harness while the unrestricted profile is the deployment profile."""
    deployed(monkeypatch, "unrestricted")
    app, core = make_app(tmp_path)
    with TestClient(app, base_url=BASE, client=("127.0.0.1", 49001)) as client:
        yield client, core, auth_settings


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


def test_unrestricted_refuses_images_before_reading(unrestricted):
    """An image under unrestricted is vision_unavailable without reading the body."""
    client, core, settings = unrestricted
    response = upload(client, settings, b"\x89PNG", name="a.png", media="image/png")
    assert response.status_code == 503
    assert code(response) == "vision_unavailable"
    assert getattr(client.app.state, "attachment_slot", None) is None
    assert core.calls == []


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
        assert not app.state.product_harness.admission.locked()
        assert not app.state.attachment_slot.locked()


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
        assert not app.state.product_harness.admission.locked()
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
        await service.admission.acquire()
        try:
            async with await lifespan_client(app) as client:
                data = (FIXTURES / "ocr/table-vie.png").read_bytes()
                response = await client.post(
                    URL,
                    content=data,
                    headers=upload_headers(auth_settings, "t.png", "image/png"),
                )
        finally:
            service.admission.release()
        assert response.status_code == 503
        assert code(response) == "inference_busy"
        assert core.calls == []
        assert not app.state.attachment_slot.locked()


@needs_bwrap
@pytest.mark.asyncio
async def test_second_concurrent_extract_is_busy(auth_settings, tmp_path, monkeypatch):
    """While one extraction waits on the model, another is refused after a bounded wait."""
    monkeypatch.setattr(attachments, "SLOT_SECONDS", 0.05)
    core = MockCore(block=asyncio.Event())
    core.started = asyncio.Event()
    app, _ = make_app(tmp_path, core)
    async with app.router.lifespan_context(app):
        async with await lifespan_client(app) as client:
            data = (FIXTURES / "ocr/table-vie.png").read_bytes()
            headers = upload_headers(auth_settings, "t.png", "image/png")
            first = asyncio.create_task(client.post(URL, content=data, headers=headers))
            await asyncio.wait_for(core.started.wait(), 20)
            second = await client.post(URL, content=data, headers=headers)
            assert second.status_code == 429
            assert code(second) == "attachment_busy"
            core.block.set()
            response = await asyncio.wait_for(first, 20)
        assert response.status_code == 200
        assert not app.state.attachment_slot.locked()
        assert not app.state.product_harness.admission.locked()


@needs_bwrap
@pytest.mark.asyncio
async def test_an_upload_waits_for_the_indexing_before_it(auth_settings, tmp_path):
    """The file before it is still being indexed: the next upload waits instead of failing."""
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
async def test_disconnect_during_upload_releases_the_slot(
    auth_settings, tmp_path, monkeypatch
):
    """A client that leaves mid-upload frees the slot and starts no sandbox."""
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
        assert not app.state.attachment_slot.locked()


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
        assert not app.state.attachment_slot.locked()
        assert not app.state.product_harness.admission.locked()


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
            assert not app.state.attachment_slot.locked()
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
    assert status_of(client, settings)["attachments"] == {
        "pdf": True,
        "image": True,
        "office": True,
        "text": True,
        "extensions": [
            "avif",
            "bmp",
            "csv",
            "docx",
            "gif",
            "heic",
            "heif",
            "jpeg",
            "jpg",
            "md",
            "pdf",
            "png",
            "pptx",
            "tif",
            "tiff",
            "txt",
            "webp",
            "xlsx",
        ],
        "max_upload_bytes": 50 * 1024 * 1024,
        "max_vlm_pages": 4,
    }


def test_unrestricted_status_reports_image_false(unrestricted):
    """Under unrestricted native PDF text stays available and images are off (D3)."""
    client, _, settings = unrestricted
    assert status_of(client, settings)["attachments"] == {
        "pdf": True,
        "image": False,
        "office": True,
        "text": True,
        "extensions": ["csv", "docx", "md", "pdf", "pptx", "txt", "xlsx"],
        "max_upload_bytes": 50 * 1024 * 1024,
        "max_vlm_pages": 0,
    }


@pytest.mark.parametrize("value", ["0", "yes", ""])
def test_kill_switch_disables_status_and_route(harness, monkeypatch, value):
    """ASSISTANT_ATTACHMENTS_ENABLED=0 (or any value but 1) turns the feature off."""
    client, _, settings = harness
    monkeypatch.setenv(attachments.ENABLED_ENV, value)
    capability = status_of(client, settings)["attachments"]
    assert capability["pdf"] is False and capability["image"] is False
    assert capability["office"] is False and capability["extensions"] == []
    response = upload(client, settings, b"%PDF-1.4")
    assert response.status_code == 503
    assert code(response) == "attachments_unavailable"


def test_missing_sandbox_tools_make_the_route_unavailable(harness, monkeypatch):
    """Without bwrap or pdftoppm the route and /status report attachments as unavailable."""
    client, _, settings = harness
    monkeypatch.setattr(attachments, "SANDBOX_TOOLS", ("/nonexistent/bwrap",))
    assert status_of(client, settings)["attachments"]["pdf"] is False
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
    assert code(response) == "invalid_file_content"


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
    assert not client.app.state.attachment_slot.locked()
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
    assert not client.app.state.attachment_slot.locked()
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
    assert not client.app.state.attachment_slot.locked()
