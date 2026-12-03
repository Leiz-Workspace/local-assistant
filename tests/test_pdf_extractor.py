"""Test native PDF golden page mapping, resource bounds and fail-closed worker protocol."""

import io
import logging
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from process_probe import reap_survivors, watch_teardown
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    TextStringObject,
)

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import pdf_extractor as module
from src.infrastructure.pdf_extractor import (
    EXTRACTOR_VERSION,
    extract_pdf,
    validate_pages,
)

logger = logging.getLogger(__name__)
GOLDEN = Path(__file__).parent / "fixtures/pdf/native-pages.pdf"


def run_bytes(data):
    """Supply an actual regular descriptor to the production Bubblewrap extractor."""
    with tempfile.TemporaryFile() as source:
        source.write(data)
        source.seek(0)
        return extract_pdf(source)


def test_golden_pages_unicode_and_blank():
    """Assert exact independent golden text and retain original one-based blank-page mapping."""
    assert run_bytes(GOLDEN.read_bytes()) == [
        {"page_number": 1, "text": "Page one: Alpha 123\nSecond line."},
        {"page_number": 2, "text": "Xin ệ"},
        {"page_number": 3, "text": ""},
    ]
    logger.info("pdf_golden_verified pages=3 unicode=True blank=True")


@pytest.mark.parametrize(
    "kind", ["malformed", "encrypted", "active", "pages", "page_text", "total_text"]
)
def test_actual_invalid_and_bounded_pdfs(kind):
    """Reject malformed, encrypted, active and oversized real PDF inputs inside the sandbox."""
    writer = PdfWriter()
    writer.append(PdfReader(GOLDEN))
    if kind == "encrypted":
        writer.encrypt("test-only")
    elif kind == "active":
        writer._root_object[NameObject("/OpenAction")] = DictionaryObject(
            {
                NameObject("/S"): NameObject("/JavaScript"),
                NameObject("/JS"): TextStringObject("hostile-test"),
            }
        )
    elif kind == "pages":
        for _ in range(1000):
            writer.add_blank_page(width=100, height=100)
    elif kind in ("page_text", "total_text"):
        writer = PdfWriter()
        count = 1 if kind == "page_text" else 10
        length = 131073 if kind == "page_text" else 110000
        for _ in range(count):
            page = writer.add_page(PdfReader(GOLDEN).pages[0])
            stream = DecodedStreamObject()
            stream.set_data(b"BT /F1 12 Tf (" + b"A" * length + b") Tj ET")
            page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    with pytest.raises(StoragePolicyError) as error:
        run_bytes(b"%PDF-malformed" if kind == "malformed" else output.getvalue())
    assert error.value.status_code in (413, 415)
    assert error.value.code in (
        "invalid_pdf_content",
        "extraction_limits_exceeded",
        "extraction_timeout",
    )


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"extractor": "wrong", "pages": []},
        {"extractor": EXTRACTOR_VERSION, "pages": [{"page_number": True, "text": ""}]},
        {"extractor": EXTRACTOR_VERSION, "pages": [{"page_number": 2, "text": ""}]},
        {
            "extractor": EXTRACTOR_VERSION,
            "pages": [{"page_number": 1, "text": "\ud800"}],
        },
    ],
)
def test_protocol_rejects_invalid_schema(payload):
    """Reject invalid or incomplete worker replies before constructing source provenance."""
    with pytest.raises(StoragePolicyError, match="extraction_unavailable"):
        validate_pages(payload)


@pytest.mark.parametrize(
    "mode",
    [
        "timeout",
        "os_error",
        "crash",
        "json",
        "large",
        "unknown_error",
        "unhashable_error",
    ],
)
def test_worker_failures_sanitized_and_source_reset(monkeypatch, mode):
    """Bound output and hide process errors while rewinding the retained source FD."""

    def worker(command, **kwargs):
        """Emulate worker boundary failures without leaking parser text or credentials."""
        assert kwargs["env"] == {} and kwargs["close_fds"]
        kwargs["stdin"].read(3)
        if mode == "timeout":
            raise subprocess.TimeoutExpired(command, 10)
        if mode == "os_error":
            raise OSError("private-parser-detail")
        payload = {
            "unknown_error": b'{"error":"private-parser-detail"}',
            "unhashable_error": b'{"error":[]}',
            "json": b"broken",
            "large": b"x" * (module.MAX_EXTRACTION_OUTPUT_BYTES + 1),
        }.get(mode, b"{}")
        kwargs["stdout"].write(payload)
        return SimpleNamespace(returncode=1 if mode == "crash" else 0)

    monkeypatch.setattr(module, "run_sandbox", worker)
    with tempfile.TemporaryFile() as source:
        source.write(b"abcdef")
        with pytest.raises(StoragePolicyError) as error:
            extract_pdf(source)
        assert error.value.code in ("extraction_unavailable", "extraction_timeout")
        assert source.tell() == 0


def test_parent_rejects_text_overflow():
    """Enforce the document text budget independently of the isolated worker."""
    payload = {
        "extractor": EXTRACTOR_VERSION,
        "pages": [
            {"page_number": number, "text": "a" * 120000} for number in range(1, 11)
        ],
    }
    with pytest.raises(StoragePolicyError, match="extraction_limits_exceeded"):
        validate_pages(payload)


def test_worker_kernel_limits():
    """Inspect real kernel limits at the production extractor's parser entrypoint."""
    probe = '''
"""Audit worker resource limits without reading private host state."""
import resource
from src.infrastructure import file_content_verifier, pdf_extractor_worker
from src.infrastructure.file_verifier import VERIFIER_MEMORY_BYTES, VERIFIER_CPU_SECONDS
original = file_content_verifier.verify_pdf
def inspect_limits(*args):
    """Check limits before permitting the actual golden parser invocation."""
    assert resource.getrlimit(resource.RLIMIT_AS) == (VERIFIER_MEMORY_BYTES, VERIFIER_MEMORY_BYTES)
    assert resource.getrlimit(resource.RLIMIT_CPU) == (VERIFIER_CPU_SECONDS, VERIFIER_CPU_SECONDS + 1)
    assert resource.getrlimit(resource.RLIMIT_FSIZE) == (8*1024*1024,8*1024*1024)
    assert resource.getrlimit(resource.RLIMIT_NOFILE) == (32,32)
    assert resource.getrlimit(resource.RLIMIT_CORE) == (0,0)
    return original(*args)
file_content_verifier.verify_pdf = inspect_limits
raise SystemExit(pdf_extractor_worker.main())
'''
    with GOLDEN.open("rb") as source:
        result = subprocess.run(
            module.sandbox_command(["/venv/bin/python", "-c", probe]),
            stdin=source,
            capture_output=True,
            timeout=10,
            check=False,
        )
    assert result.returncode == 0
    import json

    assert len(validate_pages(json.loads(result.stdout))) == 3


def test_real_timeout_reaps_worker(monkeypatch):
    """Kill a real stalled sandbox and verify no process keeps its borrowed source descriptor."""
    from uuid import uuid4

    marker = "pdf-extraction-timeout-" + uuid4().hex
    sandbox = module.sandbox_command

    def stalled(arguments):
        """Keep production namespace isolation while replacing the worker with a stalled probe."""
        return sandbox(
            ["/venv/bin/python", "-c", "import time; time.sleep(30)", marker]
        )

    monkeypatch.setattr(module, "sandbox_command", stalled)
    monkeypatch.setattr(module, "EXTRACTION_WALL_SECONDS", 2.5)
    try:
        # The namespace processes are seen alive before the timeout fires and must all
        # have exited at the moment the call returns.
        report = watch_teardown(lambda: run_bytes(GOLDEN.read_bytes()), marker, 2)
        assert isinstance(report.error, StoragePolicyError)
        assert report.error.code == "extraction_timeout"
        assert report.held == 2 and report.exited_at_return is True
    finally:
        reap_survivors(marker, timeout=0)


def test_extraction_logs_keep_page_content_private(caplog):
    """Audit counts and versions without recording source text or parser diagnostics."""
    with caplog.at_level(logging.INFO):
        run_bytes(GOLDEN.read_bytes())
    assert "pdf_extraction_completed" in caplog.text
    assert "Alpha 123" not in caplog.text and "Xin ệ" not in caplog.text


# --- page prefix and raised source bound (QW5) --------------------------------------------------

FIFTY_MIB = 50 * 1024 * 1024


def text_pages_pdf(count, length):
    """Build a real PDF of count pages, each with one line of length ASCII letters."""
    writer = PdfWriter()
    for _ in range(count):
        page = writer.add_page(PdfReader(GOLDEN).pages[0])
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf (" + b"A" * length + b") Tj ET")
        page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def padded_golden(size):
    """Pad the golden PDF past size with an unreferenced stream the verifier never decodes."""
    writer = PdfWriter(clone_from=GOLDEN)
    stream = DecodedStreamObject()
    stream.set_data(b"\0" * size)
    writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def run_prefix(data, budget, size=FIFTY_MIB):
    """Run the production prefix extractor on a regular descriptor holding data."""
    with tempfile.TemporaryFile() as source:
        source.write(data)
        source.seek(0)
        result = module.extract_pdf_prefix(
            source, max_file_bytes=size, text_budget=budget
        )
        assert source.tell() == 0
        return result


def test_prefix_returns_every_page_when_the_budget_holds_them():
    """A budget above the document's text returns the same pages as the full extractor."""
    pages, count = run_prefix(GOLDEN.read_bytes(), 64 * 1024)
    assert count == 3 and pages == run_bytes(GOLDEN.read_bytes())


def test_prefix_stops_one_page_after_the_budget():
    """The worker includes the page that passes the budget and then stops, reporting the count."""
    first = len("Page one: Alpha 123\nSecond line.".encode())
    assert run_prefix(GOLDEN.read_bytes(), first - 1) == (
        run_bytes(GOLDEN.read_bytes())[:1],
        3,
    )
    pages, count = run_prefix(GOLDEN.read_bytes(), first)
    assert count == 3 and [page["page_number"] for page in pages] == [1, 2]


def test_prefix_reads_a_document_whose_whole_text_is_refused():
    """1.1 MB of text is refused by the full extractor but a 64 KiB prefix reads its first pages."""
    data = text_pages_pdf(10, 110000)
    with pytest.raises(StoragePolicyError, match="extraction_limits_exceeded"):
        run_bytes(data)
    pages, count = run_prefix(data, 64 * 1024)
    assert count == 10 and len(pages) == 1
    assert len(pages[0]["text"]) == 110000


def test_prefix_still_refuses_a_single_oversized_page():
    """The per-page cap holds in prefix mode: one page over 128 KiB is still refused."""
    with pytest.raises(StoragePolicyError, match="extraction_limits_exceeded"):
        run_prefix(text_pages_pdf(1, 131073), 64 * 1024)


def test_raised_source_bound_reads_a_source_over_the_shared_policy():
    """A 30 MiB source passes only when the caller raises the bound; the shared policy is unchanged."""
    data = padded_golden(30 * 1024 * 1024)
    assert 25 * 1024 * 1024 < len(data) <= FIFTY_MIB
    with pytest.raises(StoragePolicyError, match="extraction_limits_exceeded"):
        run_bytes(data)
    with pytest.raises(StoragePolicyError, match="extraction_limits_exceeded"):
        run_prefix(data, 64 * 1024, size=25 * 1024 * 1024)
    pages, count = run_prefix(data, 64 * 1024)
    assert count == 3 and pages == run_bytes(GOLDEN.read_bytes())


@pytest.mark.parametrize(
    ("size", "budget"),
    [
        (True, 1024),
        (64 * 1024 - 1, 1024),
        (module.MAX_WORKER_SOURCE_BYTES + 1, 1024),
        ("52428800", 1024),
        (FIFTY_MIB, 0),
        (FIFTY_MIB, module.MAX_PREFIX_TEXT_BYTES + 1),
        (FIFTY_MIB, 1.5),
        (FIFTY_MIB, False),
    ],
)
def test_prefix_options_are_checked_before_any_sandbox(monkeypatch, size, budget):
    """Out-of-range or mistyped options never reach the worker."""

    def never(*args, **kwargs):
        """Fail if a sandbox would start."""
        raise AssertionError("sandbox started")

    monkeypatch.setattr(module, "run_sandbox", never)
    with tempfile.TemporaryFile() as source:
        source.write(b"%PDF-1.4")
        with pytest.raises(StoragePolicyError, match="extraction_unavailable"):
            module.extract_pdf_prefix(source, max_file_bytes=size, text_budget=budget)


def test_prefix_budget_edges_are_accepted():
    """The smallest and largest budgets and both source bounds are valid options."""
    assert module.MAX_PREFIX_TEXT_BYTES == 1024 * 1024 - 128 * 1024
    assert run_prefix(GOLDEN.read_bytes(), 1)[1] == 3
    assert run_prefix(GOLDEN.read_bytes(), module.MAX_PREFIX_TEXT_BYTES)[1] == 3
    assert (
        run_prefix(GOLDEN.read_bytes(), 1, size=module.MAX_WORKER_SOURCE_BYTES)[1] == 3
    )
    assert run_prefix(GOLDEN.read_bytes(), 1, size=64 * 1024)[1] == 3


@pytest.mark.parametrize(
    "arguments",
    [
        ["52428800"],
        ["52428800", "65536", "1", "1"],
        ["52428800", "65536", "0"],
        ["52428800", "65536", "1001"],
        ["abc", "65536"],
        ["52428800", "-1"],
        ["52428800", "0"],
        ["1024", "65536"],
        ["9999999999", "65536"],
        ["52428800", "١٢"],
    ],
)
def test_worker_refuses_malformed_options(arguments):
    """The real worker fails closed on options the parent would never send."""
    with tempfile.TemporaryFile() as source:
        source.write(GOLDEN.read_bytes())
        source.seek(0)
        with pytest.raises(StoragePolicyError) as error:
            module.run_extractor(source, arguments)
    assert error.value.code == "invalid_pdf_content"


def prefix_payload(sizes, count):
    """Build a prefix reply with one page per entry of sizes."""
    return {
        "extractor": EXTRACTOR_VERSION,
        "pages": [
            {"page_number": number, "text": "a" * size}
            for number, size in enumerate(sizes, 1)
        ],
        "page_count": count,
    }


@pytest.mark.parametrize(
    ("payload", "budget"),
    [
        (
            {"extractor": EXTRACTOR_VERSION, "pages": [{"page_number": 1, "text": ""}]},
            10,
        ),
        (prefix_payload([1], True), 10),
        (prefix_payload([1], 1.0), 10),
        (prefix_payload([1, 1], 1), 10),
        (prefix_payload([1], 1001), 10),
        (prefix_payload([5, 5], 3), 10),
        (prefix_payload([6, 5, 1], 3), 10),
        ({**prefix_payload([1], 1), "extra": 1}, 10),
        ({**prefix_payload([1], 1), "extractor": "wrong"}, 10),
    ],
)
def test_prefix_protocol_rejects_inconsistent_replies(payload, budget):
    """A reply that stops early without passing the budget, or runs past it, is not trusted."""
    with pytest.raises(StoragePolicyError, match="extraction_unavailable"):
        module.validate_prefix(payload, budget)


def test_prefix_protocol_accepts_a_consistent_stop():
    """Stopping one page past the budget, or at the last page, is the expected reply."""
    assert module.validate_prefix(prefix_payload([5, 6], 9), 10)[1] == 9
    assert module.validate_prefix(prefix_payload([5, 5], 2), 10)[1] == 2
    assert module.validate_prefix(prefix_payload([20], 1), 10)[1] == 1


def run_range(data, first, budget, size=FIFTY_MIB):
    """Run the production range extractor on a regular descriptor holding data."""
    with tempfile.TemporaryFile() as source:
        source.write(data)
        source.seek(0)
        result = module.extract_pdf_range(
            source, max_file_bytes=size, first=first, text_budget=budget
        )
        assert source.tell() == 0
        return result


def test_range_starts_at_the_requested_page():
    """A range from page 2 returns pages 2 and 3 exactly as the full extractor reads them."""
    pages, count = run_range(GOLDEN.read_bytes(), 2, 64 * 1024)
    assert count == 3 and pages == run_bytes(GOLDEN.read_bytes())[1:]
    assert run_range(GOLDEN.read_bytes(), 1, 64 * 1024) == run_prefix(
        GOLDEN.read_bytes(), 64 * 1024
    )


def test_range_past_the_end_returns_no_pages_and_the_count():
    """A first page after the last one is not an error of the worker; the caller reports it."""
    assert run_range(GOLDEN.read_bytes(), 4, 1024) == ([], 3)


def test_range_reads_deep_pages_of_a_document_whose_whole_text_is_refused():
    """Pages before the range are not parsed for text, so page 9 of a 1.1 MB text PDF is readable."""
    data = text_pages_pdf(10, 110000)
    pages, count = run_range(data, 9, 64 * 1024)
    assert count == 10 and [page["page_number"] for page in pages] == [9]
    assert len(pages[0]["text"]) == 110000


@pytest.mark.parametrize("first", [0, -1, True, 1001, "2", 1.0])
def test_range_options_are_checked_before_any_sandbox(monkeypatch, first):
    """A mistyped or out-of-range first page never reaches the worker."""

    def never(*args, **kwargs):
        """Fail if a sandbox would start."""
        raise AssertionError("sandbox started")

    monkeypatch.setattr(module, "run_sandbox", never)
    with tempfile.TemporaryFile() as source:
        source.write(b"%PDF-1.4")
        with pytest.raises(StoragePolicyError, match="extraction_unavailable"):
            module.extract_pdf_range(
                source, max_file_bytes=FIFTY_MIB, first=first, text_budget=1024
            )


def range_payload(first, sizes, count):
    """Build a range reply with one page per entry of sizes, numbered from first."""
    return {
        "extractor": EXTRACTOR_VERSION,
        "pages": [
            {"page_number": first + offset, "text": "a" * size}
            for offset, size in enumerate(sizes)
        ],
        "page_count": count,
    }


@pytest.mark.parametrize(
    ("payload", "first", "budget"),
    [
        (range_payload(1, [1], 3), 2, 10),
        (range_payload(2, [], 3), 2, 10),
        (range_payload(4, [1], 3), 4, 10),
        (range_payload(2, [1, 1, 1], 3), 2, 10),
        (range_payload(2, [1], 3), 2, 10),
        (range_payload(2, [6, 6], 3), 2, 5),
        (range_payload(2, [1], 0), 2, 10),
        ({**range_payload(2, [1, 1], 3), "extra": 1}, 2, 10),
        ({**range_payload(2, [1, 1], 3), "extractor": "wrong"}, 2, 10),
    ],
)
def test_range_protocol_rejects_inconsistent_replies(payload, first, budget):
    """Wrong numbering, pages past the end, an early stop under budget or a run past it are refused."""
    with pytest.raises(StoragePolicyError, match="extraction_unavailable"):
        module.validate_range(payload, first, budget)


def test_range_protocol_accepts_a_consistent_stop():
    """Stopping one page past the budget, at the last page, or empty past the end is expected."""
    assert module.validate_range(range_payload(2, [5, 6], 9), 2, 10)[1] == 9
    assert module.validate_range(range_payload(2, [1, 1], 3), 2, 10)[1] == 3
    assert module.validate_range(range_payload(4, [], 3), 4, 10) == ([], 3)
