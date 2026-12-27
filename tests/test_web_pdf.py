"""PDF files from the web: labelled text, finite refusals, bounded cost, nothing left behind."""

import asyncio
import io
import zlib
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter

from apps.harness.chat_tools import ChatTools
from src.application.ports.web_fetch import PublicResponse
from src.application.services import web_fetch_policy as policy
from src.application.services.fetch_provenance import page_excerpt
from src.application.services.web_fetch_policy import WebFetchError, representation
from src.infrastructure import public_https, web_pdf
from src.infrastructure.static_web_text import MAX_TEXT_BYTES, TRUNCATED_MARKER
from src.infrastructure.web_fetch import BoundedWebFetcher
from tests.test_public_https import https_fixture, response_bytes

URL = "https://example.org/tai-lieu.pdf"
SAMPLE = (Path(__file__).parent / "fixtures/pdf/native-pages.pdf").read_bytes()
PDF = (("content-type", "application/pdf"),)


@pytest.fixture
def started(monkeypatch):
    """Record the readers started by one test."""
    processes, start = [], asyncio.create_subprocess_exec

    async def record(*args, **options):
        """Start the real process and keep its handle."""
        processes.append(await start(*args, **options))
        return processes[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    return processes


def gone(process):
    """True when the process has ended and was waited for."""
    return process.returncode is not None and not Path(f"/proc/{process.pid}").exists()


def one_page(content, compress=False):
    """A one-page PDF with this content stream; damaged offsets are repaired by the reader."""
    data = zlib.compress(content, 9) if compress else content
    extra = b"/Filter/FlateDecode" if compress else b""
    return (
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>endobj\n"
        b"4 0 obj<<"
        + extra
        + b"/Length %d>>stream\n" % len(data)
        + data
        + b"\nendstream endobj\n"
        b"5 0 obj<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>endobj\n"
        b"trailer<</Root 1 0 R/Size 6>>\nstartxref\n0\n%%EOF\n"
    )


def rewritten(change):
    """The sample file after one change made with pypdf's writer."""
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(SAMPLE)))
    change(writer)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


@pytest.mark.asyncio
async def test_each_page_with_text_is_labelled(started):
    text = await web_pdf.read_pdf(SAMPLE)
    assert text == "[Trang 1]\nPage one: Alpha 123\nSecond line.\n\n[Trang 2]\nXinệ"
    assert gone(started[0])


@pytest.mark.asyncio
async def test_a_file_with_a_script_is_read_and_one_with_a_password_is_not():
    active = rewritten(lambda writer: writer.add_js("app.alert(1);"))
    assert b"/JavaScript" in active
    assert "Page one" in await web_pdf.read_pdf(active)
    locked = rewritten(lambda writer: writer.encrypt("mat-khau", algorithm="RC4-128"))
    with pytest.raises(WebFetchError, match="web_fetch_pdf_invalid"):
        await web_pdf.read_pdf(locked)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,code",
    [
        (b"", "web_fetch_media_unsupported"),
        (b"PK\x03\x04 a zip sent as octet-stream", "web_fetch_media_unsupported"),
        (b"%PDF-1.4\n garbage", "web_fetch_pdf_invalid"),
        (one_page(b"0 0 100 100 re f"), "web_fetch_pdf_no_text"),
    ],
)
async def test_what_cannot_be_read_has_its_own_code(body, code):
    with pytest.raises(WebFetchError) as caught:
        await web_pdf.read_pdf(body)
    assert caught.value.code == code


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [False, True])
async def test_a_long_document_is_clipped(started, monkeypatch, stopped):
    """Clipped after a complete read, and when the reader is stopped before its end."""
    if stopped:
        monkeypatch.setattr(web_pdf, "MAX_RAW_BYTES", MAX_TEXT_BYTES)
    line = b"(" + b"many words in here " * 11 + b") Tj T*\n"
    page = PdfReader(
        io.BytesIO(one_page(b"BT /F1 1 Tf 9 TL 5 780 Td\n" + line * 80 + b"ET"))
    ).pages[0]
    writer, body = PdfWriter(), io.BytesIO()
    for _ in range(20):
        writer.add_page(page)
    writer.write(body)
    text = await web_pdf.read_pdf(body.getvalue())
    assert text.endswith(TRUNCATED_MARKER)
    assert MAX_TEXT_BYTES - 1024 < len(text.encode()) <= MAX_TEXT_BYTES
    assert gone(started[0])


@pytest.mark.asyncio
async def test_a_hostile_stream_ends_within_the_limits(started, monkeypatch):
    """300 MB of drawing operators behind 300 KB: stopped by time or read as having no text."""
    monkeypatch.setattr(web_pdf, "PDF_SECONDS", 1)
    body = one_page(b"q Q " * (75 << 20), compress=True)
    began = asyncio.get_running_loop().time()
    with pytest.raises(WebFetchError) as caught:
        await web_pdf.read_pdf(body)
    assert caught.value.code in {"web_fetch_timeout", "web_fetch_pdf_no_text"}
    assert asyncio.get_running_loop().time() - began < 5
    assert gone(started[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [152, 137])
async def test_a_reader_stopped_by_its_own_limit_is_a_timeout(monkeypatch, status):
    monkeypatch.setattr(
        web_pdf, "COMMAND", ("/bin/sh", "-c", f"cat >/dev/null; exit {status}")
    )
    with pytest.raises(WebFetchError, match="web_fetch_timeout"):
        await web_pdf.read_pdf(SAMPLE)


@pytest.mark.asyncio
async def test_cancelling_ends_the_reader(monkeypatch, started):
    monkeypatch.setattr(web_pdf, "COMMAND", ("/bin/sh", "-c", "exec sleep 60"))
    task = asyncio.create_task(web_pdf.read_pdf(SAMPLE))
    while not started:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gone(started[0])


@pytest.mark.asyncio
async def test_cancelling_at_any_moment_leaves_the_fetcher_usable(started):
    """Cancelled a few milliseconds in, the inner sandbox used to survive and hold the pipes."""

    class HTTP:
        """Answer with a file larger than the pipe, so that the reader waits for more input."""

        async def get(self, url):
            body = SAMPLE + b"\n" * (2 << 20)
            return PublicResponse(200, PDF, body, "8.8.8.8")

    fetcher = BoundedWebFetcher(client=HTTP(), pdf=True)
    for step in range(60):
        task = asyncio.create_task(fetcher.fetch(URL))
        await asyncio.sleep(step / 10000)
        task.cancel()
        async with asyncio.timeout(5):
            await asyncio.gather(task, return_exceptions=True)
    assert len(started) > 20 and all(map(gone, started))
    assert "Page one" in (await fetcher.fetch(URL)).text


def test_a_passage_from_a_long_pdf_keeps_its_page_number():
    pages = [f"[Trang {n}]\n" + "chữ khác nhau. " * 300 for n in range(1, 25)]
    pages[16] += "Thời hạn bảo hành là 36 tháng. " + "phần sau. " * 300
    text = "\n\n".join(pages)
    kept, cut = page_excerpt(text, 32000, (), ("bảo hành", "36 tháng"))
    assert cut and len(kept.encode()) <= 32000
    before = kept[: kept.index("bảo hành")]
    assert before.rindex("[Trang 17]") > before.rindex("[Trang 3]")
    # The agent loop cuts the same text again to its smaller slot.
    again, _ = page_excerpt(kept, 16000, (), ("bảo hành", "36 tháng"))
    assert before[before.rindex("[Trang") :][:10] == "[Trang 17]"
    assert again[: again.index("bảo hành")].rindex("[Trang 17]") > 0


@pytest.mark.parametrize(
    "declared", ["application/pdf", "Application/PDF; charset=x", "application/x-pdf"]
)
def test_a_pdf_is_accepted_only_where_asked_for(declared):
    headers = (("Content-Type", declared), ("Content-Length", str(6 << 20)))
    assert representation(headers, pdf=True) == ("application/pdf", None)
    with pytest.raises(WebFetchError):
        representation(headers)
    with pytest.raises(WebFetchError, match="web_fetch_body_limit"):
        representation(
            (PDF[0], ("content-length", str(policy.PDF_BODY_BYTES + 1))), pdf=True
        )
    # A page keeps its own smaller limit.
    with pytest.raises(WebFetchError, match="web_fetch_body_limit"):
        representation(
            (("content-type", "text/html"), ("content-length", str(6 << 20))),
            policy.FETCH_BODY_BYTES,
            pdf=True,
        )


@pytest.mark.asyncio
async def test_only_a_pdf_may_be_larger_than_a_page(monkeypatch):
    monkeypatch.setattr(public_https, "MAX_WIRE_BYTES", 9000)
    monkeypatch.setattr(public_https, "MAX_BODY_BYTES", 1000)
    monkeypatch.setattr(public_https, "PDF_BODY_BYTES", 30000)

    async def get(size, media):
        """One response of this size without a declared length."""
        client, *_ = https_fixture(
            response_bytes(b"x" * size, headers=[(b"Content-Type", media)])
        )
        client.pdf = True
        return len((await client.get(URL)).body)

    assert await get(30000, b"application/pdf") == 30000
    for size, media in ((30001, b"application/pdf"), (1001, b"text/html")):
        with pytest.raises(WebFetchError, match="web_fetch_body_limit"):
            await get(size, media)


@pytest.mark.asyncio
@pytest.mark.parametrize("media", [b"application/pdf", b"text/html"])
async def test_a_body_sent_in_tiny_chunks_is_refused_early(media):
    """One byte per chunk makes the event loop parse six bytes for each byte of the file."""
    head = b"HTTP/1.1 200 OK\r\nContent-Type: " + media
    raw = head + b"\r\nTransfer-Encoding: chunked\r\n\r\n" + b"1\r\nx\r\n" * 300000
    client, reader, *_ = https_fixture(raw + b"0\r\n\r\n")
    client.pdf = True
    began = asyncio.get_running_loop().time()
    with pytest.raises(WebFetchError, match="web_fetch_body_limit"):
        await client.get(URL)
    assert asyncio.get_running_loop().time() - began < 2


@pytest.mark.asyncio
async def test_chat_reads_a_pdf_and_the_evidence_fetcher_does_not():
    class HTTP:
        """Answer every address with the sample file."""

        async def get(self, url):
            return PublicResponse(200, PDF, SAMPLE, "8.8.8.8")

    page = await BoundedWebFetcher(client=HTTP(), pdf=True).fetch(URL)
    assert (page.media_type, page.title) == ("application/pdf", None)
    assert page.text.startswith("[Trang 1]\nPage one")
    with pytest.raises(WebFetchError, match="web_fetch_media_unsupported"):
        await BoundedWebFetcher(client=HTTP()).fetch(URL)
    assert not BoundedWebFetcher().client.pdf


def test_the_chat_tool_asks_for_pdfs():
    import inspect

    assert "BoundedWebFetcher(pdf=True)" in inspect.getsource(ChatTools.__init__)
