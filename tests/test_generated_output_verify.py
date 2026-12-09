"""Verify every output suffix of a code.run program before it may become an artifact (ADR-209 §6, §8.4)."""

import asyncio
import io
import json
import logging
import os
import time
import zipfile

import pytest
from openpyxl import Workbook
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from src.infrastructure import generated_output, office_create
from src.infrastructure.generated_output import (
    GeneratedOutputError,
    verify_generated_output,
)
from src.infrastructure.office_create import (
    OfficeWorker,
    OfficeWorkerError,
    parse_verify_result,
)
from tests.office_builders import docx_bytes, pptx_bytes

needs_sandbox = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap"
)
MARKER = "GENERATED-OUTPUT-MARKER-5521"
OFFICE_SUFFIXES = ("docx", "xlsx", "pptx", "pdf", "svg", "json")


def image(suffix):
    """Return a small real raster in the given format."""
    output = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 120, 200)).save(
        output, format="PNG" if suffix == "png" else "JPEG"
    )
    return output.getvalue()


def workbook(formula=None):
    """Return an openpyxl workbook (rooted relationship targets), optionally with a formula."""
    book = Workbook()
    book.active["A1"] = MARKER
    book.active["A2"] = 3
    if formula:
        book.active["A3"] = formula
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def pdf(javascript=False):
    """Return a one-page PDF, optionally carrying document JavaScript."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    if javascript:
        writer._root_object[NameObject("/OpenAction")] = DictionaryObject(
            {
                NameObject("/S"): NameObject("/JavaScript"),
                NameObject("/JS"): TextStringObject("app.alert('x');"),
            }
        )
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def with_member(data, name, value):
    """Return a copy of a ZIP package (or a new one for empty data) with one more member."""
    parts = {}
    if data:
        with zipfile.ZipFile(io.BytesIO(data)) as source:
            parts = {item: source.read(item) for item in source.namelist()}
    parts[name] = value
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as package:
        for item, content in parts.items():
            package.writestr(item, content)
    return output.getvalue()


SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20">'
    b'<rect x="1" y="1" width="5" height="5" fill="#336699"/></svg>'
)
VALID = {
    "png": lambda: image("png"),
    "jpg": lambda: image("jpg"),
    "jpeg": lambda: image("jpg"),
    "csv": lambda: f"name,value\n{MARKER},1\n".encode(),
    "txt": lambda: f"{MARKER}\nline two\n".encode(),
    "md": lambda: f"# Report\n\n{MARKER}\n".encode(),
    "docx": lambda: docx_bytes([MARKER, "second"]),
    "xlsx": lambda: workbook(),
    "pptx": lambda: pptx_bytes([[MARKER], ["two"]]),
    "pdf": lambda: pdf(),
    "svg": lambda: SVG,
    "json": lambda: json.dumps({"name": MARKER, "values": [1, 2]}).encode(),
}
MEDIA = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "csv": "text/csv",
    "md": "text/markdown",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "pdf": "application/pdf",
    "svg": "image/svg+xml",
    "json": "application/json",
}


class FakeOffice:
    """Stand in for OfficeWorker.verify: record calls, then answer, raise or block."""

    def __init__(self, checks=None, error=None, block=None):
        """Bind the answer."""
        self.checks, self.error, self.block = checks or {"parts": 1}, error, block
        self.calls = []

    async def verify(self, content, suffix):
        """Answer like OfficeWorker.verify."""
        self.calls.append(suffix)
        if self.block is not None:
            await self.block.wait()
        if self.error is not None:
            raise self.error
        return dict(self.checks)


async def code_of(content, suffix, office=None):
    """Return the refusal code of one verification."""
    with pytest.raises(GeneratedOutputError) as error:
        await verify_generated_output(content, suffix, office=office)
    return error.value.code


@pytest.fixture(scope="module")
def worker():
    """One real office worker shared by the sandbox tests of this module."""
    return OfficeWorker()


@needs_sandbox
@pytest.mark.parametrize("suffix", sorted(VALID))
@pytest.mark.asyncio
async def test_every_supported_suffix_is_verified_with_its_media_type(
    suffix, worker, caplog
):
    """Each row of the ADR-209 §6 table passes with its media type; content never reaches logs."""
    with caplog.at_level(logging.DEBUG):
        media_type, checks = await verify_generated_output(
            VALID[suffix](),
            suffix.upper() if suffix == "png" else suffix,
            office=worker,
        )
    if suffix in MEDIA:
        assert media_type == MEDIA[suffix]
    else:
        assert media_type.startswith("text/")
    assert isinstance(checks, dict)
    if suffix == "pptx":
        assert checks["slides"] == 2
    if suffix == "xlsx":
        assert checks["sheets"] == 1 and checks["formulas"] == 0
    assert MARKER not in caplog.text


@needs_sandbox
@pytest.mark.asyncio
async def test_active_or_external_office_outputs_are_refused(worker):
    """A docx with vbaProject, an xlsx with WEBSERVICE, a pdf with JavaScript and an svg script."""
    docx = with_member(docx_bytes(["x"]), "word/vbaProject.bin", b"\x00vba")
    assert await code_of(docx, "docx", worker) == "output_rejected"
    xlsx = workbook('=WEBSERVICE("http://example.com/")')
    assert await code_of(xlsx, "xlsx", worker) == "output_rejected"
    assert await code_of(pdf(javascript=True), "pdf", worker) == "output_rejected"
    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="5" height="5">'
        b"<script>alert(1)</script></svg>"
    )
    assert await code_of(svg, "svg", worker) == "output_rejected"
    pptx = pptx_bytes([["x"]], extra={"ppt/vbaProject.bin": b"\x00vba"})
    assert await code_of(pptx, "pptx", worker) == "output_rejected"
    assert await code_of(b"{not json", "json", worker) == "output_rejected"


def pdf_with_link_action(action_type):
    """Return a one-page PDF with one link annotation running the given action type."""
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    action = {NameObject("/S"): NameObject(action_type)}
    if action_type in ("/Launch", "/GoToR"):
        action[NameObject("/F")] = TextStringObject("x")
    writer.add_annotation(
        0,
        DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Link"),
                NameObject("/Rect"): ArrayObject(
                    [NumberObject(value) for value in (0, 0, 50, 50)]
                ),
                NameObject("/A"): DictionaryObject(action),
            }
        ),
    )
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@needs_sandbox
@pytest.mark.parametrize("action_type", ["/Launch", "/GoToR", "/SubmitForm"])
@pytest.mark.asyncio
async def test_pdf_link_actions_are_refused_by_the_worker(worker, action_type):
    """A code.run PDF whose link launches, opens a remote file or submits never becomes an artifact."""
    assert (
        await code_of(pdf_with_link_action(action_type), "pdf", worker)
        == "output_rejected"
    )


@needs_sandbox
@pytest.mark.asyncio
async def test_a_file_disguised_as_another_type_is_refused(worker):
    """A pptx named .docx, a png named .pdf and a zip named .xlsx never pass."""
    assert await code_of(pptx_bytes([["x"]]), "docx", worker) == "output_rejected"
    assert await code_of(image("png"), "pdf", worker) == "output_rejected"
    assert await code_of(with_member(b"", "a.txt", b"x"), "xlsx", worker) == (
        "output_rejected"
    )


@pytest.mark.parametrize(
    "suffix", ["html", "py", "sh", "exe", "zip", "", "svgz", "docm", "pptm"]
)
@pytest.mark.asyncio
async def test_other_suffixes_are_unsupported_without_running_anything(suffix):
    """Anything outside the table is refused before any verifier runs."""
    office = FakeOffice()
    assert await code_of(b"PK\x03\x04data", suffix, office) == "output_type_unsupported"
    assert office.calls == []


@pytest.mark.asyncio
async def test_office_types_need_an_office_worker():
    """Without a worker (or one without verify mode) the office types are unsupported."""
    for suffix in OFFICE_SUFFIXES:
        assert await code_of(b"PK\x03\x04data", suffix) == "output_type_unsupported"
        assert (
            await code_of(b"PK\x03\x04data", suffix, object())
            == "output_type_unsupported"
        )


@pytest.mark.asyncio
async def test_size_and_empty_bounds_come_before_any_verifier():
    """Empty, non-bytes and over-cap outputs are refused without reaching the worker."""
    office = FakeOffice()
    cap = generated_output.MAX_OUTPUT_FILE_BYTES
    assert await code_of(b"", "json", office) == "output_rejected"
    assert await code_of("text", "json", office) == "output_rejected"
    assert await code_of(b"{" * (cap + 1), "json", office) == "output_too_large"
    assert office.calls == []


@pytest.mark.parametrize(
    "worker_code, code",
    [
        ("output_limits_exceeded", "output_too_large"),
        ("create_timeout", "output_verify_timeout"),
        ("create_busy", "output_verify_unavailable"),
        ("create_unavailable", "output_verify_unavailable"),
        ("create_cleanup_uncertain", "output_verify_unavailable"),
        ("output_formula_refused", "output_rejected"),
        ("create_failed", "output_rejected"),
        ("output_rejected", "output_rejected"),
    ],
)
@pytest.mark.asyncio
async def test_worker_codes_become_finite_output_codes(worker_code, code):
    """Every worker failure maps to one of the five output codes."""
    office = FakeOffice(error=OfficeWorkerError(worker_code))
    assert await code_of(b'{"a": 1}', "json", office) == code
    assert office.calls == ["json"]


@pytest.mark.asyncio
async def test_json_and_svg_skip_the_upload_sniff(monkeypatch):
    """SVG and JSON have no upload media type, so only the worker verifies them."""

    def sniff(*_):
        raise AssertionError("svg and json are not sniffed")

    monkeypatch.setattr(generated_output, "sniff", sniff)
    office = FakeOffice({"bytes": 9})
    for suffix in ("json", "svg"):
        media, checks = await verify_generated_output(b"{}", suffix, office=office)
        assert checks == {"bytes": 9} and media == MEDIA[suffix]
    assert office.calls == ["json", "svg"]


@pytest.mark.asyncio
async def test_cancellation_propagates_from_the_worker_call():
    """A cancelled verification re-raises CancelledError; nothing is returned."""
    block = asyncio.Event()
    office = FakeOffice(block=block)
    task = asyncio.create_task(verify_generated_output(b"{}", "json", office=office))
    while not office.calls:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def verify_result(**changes):
    """Return a worker verify result body."""
    value = dict(
        verified="pptx",
        checks=dict(parts=5, slides=2, note="text"),
        uid=65534,
        gid=65534,
        effective_capabilities="0000000000000000",
        network_routes=0,
    )
    value.update(changes)
    return json.dumps(value).encode()


def test_parse_verify_result_binds_suffix_and_namespace():
    """The result must name the requested suffix and come from an unprivileged, networkless worker."""
    assert parse_verify_result(verify_result(), "pptx") == dict(parts=5, slides=2)
    for raw, suffix in (
        (verify_result(), "docx"),
        (verify_result(uid=0), "pptx"),
        (verify_result(network_routes=1), "pptx"),
        (verify_result(effective_capabilities="00000000a80425fb"), "pptx"),
        (verify_result(checks=[]), "pptx"),
        (verify_result(content="UEs="), "pptx"),
        (b"[]", "pptx"),
        (b"not json", "pptx"),
        (json.dumps({"error": 7}).encode(), "pptx"),
    ):
        with pytest.raises(OfficeWorkerError) as error:
            parse_verify_result(raw, suffix)
        assert error.value.code == "create_failed"
    with pytest.raises(OfficeWorkerError) as error:
        parse_verify_result(b'{"error":"output_limits_exceeded"}', "pptx")
    assert error.value.code == "output_limits_exceeded" and error.value.status == 413


@pytest.mark.asyncio
async def test_worker_verify_refuses_unknown_suffixes_and_oversize_without_a_sandbox():
    """The worker facade refuses an unlisted suffix, empty bytes and over-cap bytes at once."""

    def command(_):
        raise AssertionError("no sandbox for refused input")

    worker = OfficeWorker(command=command)
    for content, suffix, code in (
        (b"x", "html", "output_rejected"),
        (b"", "pptx", "output_rejected"),
        (
            b"x" * (office_create.MAX_OUTPUT_BYTES + 1),
            "pptx",
            "output_limits_exceeded",
        ),
    ):
        with pytest.raises(OfficeWorkerError) as error:
            await worker.verify(content, suffix)
        assert error.value.code == code


def sleeper(arguments):
    """Return a bwrap command that only sleeps, for bound and cancellation tests."""
    return [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--symlink",
        "usr/bin",
        "/bin",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "/usr/bin/sleep",
        "30",
    ]


@needs_sandbox
@pytest.mark.asyncio
async def test_verify_timeout_is_finite_and_the_namespace_is_joined(monkeypatch):
    """A verify run over its bound is stopped, joined and reported as output_verify_timeout."""
    monkeypatch.setattr(office_create, "VERIFY_SECONDS", 0.5)
    worker = OfficeWorker(command=sleeper)
    started = time.monotonic()
    assert await code_of(b"{}", "json", worker) == "output_verify_timeout"
    assert time.monotonic() - started < 6 and not worker.slot.locked()


@needs_sandbox
@pytest.mark.asyncio
async def test_verify_cancellation_joins_the_namespace_and_frees_the_slot(caplog):
    """Cancelling a verification stops the namespace, joins it, then re-raises."""
    worker = OfficeWorker(command=sleeper)
    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(
            verify_generated_output(b"{}", "json", office=worker)
        )
        await asyncio.sleep(0.3)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert time.monotonic() - started < 6 and not worker.slot.locked()
    assert "office_worker_cancelled_joined" in caplog.text
    assert "status=cancelled" in caplog.text
