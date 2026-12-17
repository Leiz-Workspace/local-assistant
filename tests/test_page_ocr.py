"""Validate real native/raster OCR, per-page mapping, uncertainty and kernel-bounded parser behavior."""

import base64
import io
import logging
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image
from process_probe import reap_survivors, watch_teardown

from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.ocr_contract import validate_page, validate_vision
from src.infrastructure import page_ocr as module
from src.infrastructure.ocr_languages import resolve_languages
from src.infrastructure.page_ocr import prepare_page

logger = logging.getLogger(__name__)
ROOT = Path(__file__).parent / "fixtures/ocr"
CLEAN_TEXT = "LOCAL OCR GOLDEN\nInvoice 2048\nTotal 42 USD"


def recognize_file(name="clean.png", page=1, mode="auto"):
    """Exercise the actual namespace worker using a trusted fixture's retained read-only FD."""
    with (ROOT / name).open("rb") as source:
        return prepare_page(source, name.rsplit(".", 1)[1], page, mode)


def edit_distance(expected, actual):
    """Measure exact Levenshtein edits on characters or word sequences for golden evaluation."""
    previous = list(range(len(actual) + 1))
    for index, left in enumerate(expected, 1):
        current = [index]
        for column, right in enumerate(actual, 1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[column] + 1,
                    previous[column - 1] + (left != right),
                )
            )
        previous = current
    return previous[-1]


@pytest.mark.parametrize("name,page", [("clean.png", 1), ("scanned.pdf", 1)])
def test_golden_ocr_quality_and_pixel_mapping(name, page):
    """Require measured clean/scan transcription quality and bounded real engine pixel boxes."""
    result = recognize_file(name, page)
    assert result["method"] == "tesseract"
    assert edit_distance(CLEAN_TEXT, result["text"]) / len(CLEAN_TEXT) <= 0.02
    assert edit_distance(CLEAN_TEXT.split(), result["text"].split()) == 0
    assert result["page_number"] == page
    assert result["page_count"] == (2 if name.endswith("pdf") else 1)
    languages = resolve_languages()
    assert result["engine"].startswith("tesseract 5.5.0:" + languages)
    assert 85 <= result["confidence_score"] <= 100 and not result["review_required"]
    assert (
        result["confidence_basis"] == "character_weighted_engine_score_not_probability"
    )
    assert ("english_only" in result["uncertainties"]) == (languages == "eng")
    assert result["table_structure_status"] == "not_inferred"
    assert result["coordinate_space"] == "rendered_pixels"
    assert result["words"]
    for word in result["words"]:
        assert word["left"] + word["width"] <= result["width"]
        assert word["top"] + word["height"] <= result["height"]
    logger.info(
        "ocr_golden_quality_verified fixture=%s character_errors=%d",
        name,
        edit_distance(CLEAN_TEXT, result["text"]),
    )


@pytest.mark.parametrize(
    "name,page", [("blank.png", 1), ("unclear.png", 1), ("scanned.pdf", 2)]
)
def test_blank_or_unclear_is_not_confident(name, page):
    """Expose absent text and uncertainty rather than inventing confident output for unreadable pages."""
    result = recognize_file(name, page)
    assert result["text"] == "" and result["confidence_score"] is None
    assert result["review_required"]
    assert "no_text_detected_not_proof_of_blank" in result["uncertainties"]


def test_native_pdf_fallback_and_page_errors():
    """Prefer native text while retaining source page numbers and rejecting nonexistent pages."""
    path = ROOT.parent / "pdf/native-pages.pdf"
    with path.open("rb") as source:
        result = prepare_page(source, "pdf", 1, "auto")
    assert result["method"] == "native_pdf" and result["page_count"] == 3
    assert result["text"] == "Page one: Alpha 123\nSecond line."
    assert result["confidence_score"] is None and result["words"] == []
    for filename, page in [("clean.png", 2), ("scanned.pdf", 3)]:
        with pytest.raises(StoragePolicyError, match="ocr_page_not_found"):
            recognize_file(filename, page)


def test_sanitized_vision_raster_and_orientation():
    """Strip source metadata, apply orientation and expose only a bounded re-encoded PNG to vision."""
    image = Image.new("RGB", (400, 200), "white")
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "private-metadata-marker"
    output = io.BytesIO()
    image.save(output, "JPEG", exif=exif, icc_profile=b"private-icc-marker")
    with tempfile.TemporaryFile() as source:
        source.write(output.getvalue())
        source.seek(0)
        result = prepare_page(source, "jpg", 1, "vlm")
    assert (result["width"], result["height"]) == (200, 400)
    data = base64.b64decode(result["image_base64"])
    assert b"private-metadata-marker" not in data
    with Image.open(io.BytesIO(data)) as normalized:
        assert not normalized.getexif() and normalized.format == "PNG"
        assert "icc_profile" not in normalized.info
    assert result["review_required"] and result["confidence_score"] is None


@pytest.mark.parametrize(
    "kind", ["box", "nan", "page", "low_confidence", "untrusted_image", "text"]
)
def test_parent_page_protocol_rejects_invalid_data(kind):
    """Reject forged provenance, pixel bounds, nonfinite scores and missing uncertainty requirements."""
    result = recognize_file()
    if kind == "box":
        result["words"][0]["left"] = 99999
    elif kind == "nan":
        result["confidence_score"] = float("nan")
    elif kind == "page":
        result["page_number"] = 3
    elif kind == "low_confidence":
        result.update(confidence_score=20.0, review_required=False)
    elif kind == "untrusted_image":
        result["image_base64"] = "not-an-image"
    else:
        result["text"] = "x" * 65537
    with pytest.raises(StoragePolicyError, match="ocr_processing_unavailable"):
        validate_page(result)


@pytest.mark.parametrize(
    "kind", ["extra", "confidence", "wide_table", "large_text", "invalid_type"]
)
def test_vision_schema_rejects_actions_or_unbounded_payloads(kind):
    """Accept transcription data only and forbid model-reported certainty or arbitrary actions."""
    payload = {"text": "sample", "tables": [], "uncertain_regions": []}
    if kind == "extra":
        payload["tool_call"] = "execute"
    elif kind == "confidence":
        payload["confidence"] = 0.99
    elif kind == "wide_table":
        payload["tables"] = [{"rows": [["x"] * 21]}]
    elif kind == "large_text":
        payload["text"] = "x" * 65537
    else:
        payload["tables"] = None
    with pytest.raises(StoragePolicyError, match="vision_invalid_result"):
        validate_vision(payload)


@pytest.mark.parametrize(
    "mode", ["timeout", "os_error", "crash", "json", "oversized", "error_type"]
)
def test_parent_worker_failures_sanitized(monkeypatch, mode):
    """Bound malformed worker replies, keep credentials out and rewind the caller's source FD."""

    def failed(command, **kwargs):
        """Inject controlled parser boundary failures without revealing source or exception diagnostics."""
        assert kwargs["env"] == {} and kwargs["close_fds"]
        if mode == "timeout":
            raise subprocess.TimeoutExpired(command, 25)
        if mode == "os_error":
            raise OSError("private-detail")
        kwargs["stdout"].write(
            b"x" * (module.MAX_WORKER_BYTES + 1)
            if mode == "oversized"
            else b'{"error":[]}'
            if mode == "error_type"
            else b"broken"
        )
        return SimpleNamespace(returncode=1 if mode == "crash" else 0)

    monkeypatch.setattr(module, "run_sandbox", failed)
    with pytest.raises(StoragePolicyError) as error:
        recognize_file()
    assert error.value.code in ("ocr_processing_unavailable", "ocr_processing_timeout")


def test_worker_kernel_limits_and_private_namespace(monkeypatch):
    """Inspect actual resource limits and read-only private-path isolation at the production entrypoint."""
    sandbox = module.sandbox_command
    probe = '''
"""Inspect the production page worker before any source parsing."""
import os,resource
from src.infrastructure import ocr_worker
original=ocr_worker.process
def inspect(*args):
    """Assert kernel budgets and cleared host state then call the actual OCR parser."""
    assert resource.getrlimit(resource.RLIMIT_AS)==(512*1024**2,512*1024**2)
    assert resource.getrlimit(resource.RLIMIT_CPU)==(8,9)
    assert resource.getrlimit(resource.RLIMIT_FSIZE)==(8*1024**2,8*1024**2)
    assert resource.getrlimit(resource.RLIMIT_NOFILE)==(32,32)
    assert resource.getrlimit(resource.RLIMIT_CORE)==(0,0)
    assert not os.path.exists('/app/data') and not os.path.exists('/home/korosaki-ryukai')
    assert not any('DATABASE' in key or 'VAULT' in key for key in os.environ)
    try: fd=os.open('/tmp/probe',os.O_CREAT|os.O_WRONLY,0o600)
    except OSError: pass
    else:
        os.close(fd)
        raise AssertionError('writable parser tmp')
    return original(*args)
ocr_worker.process=inspect
raise SystemExit(ocr_worker.main())
'''

    def command(arguments):
        """Retain production mounts while replacing the entrypoint with a kernel-inspection wrapper."""
        return sandbox(["/venv/bin/python", "-c", probe, "png", "1", "ocr", "eng"])

    monkeypatch.setattr(module, "sandbox_command", command)
    assert recognize_file()["text"] == CLEAN_TEXT


def test_timeout_reaps_worker_and_descendant(monkeypatch):
    """Kill a real stalled namespace and verify neither it nor a nested parser retains source descriptors."""
    marker = "page-ocr-timeout-" + uuid4().hex
    sandbox = module.sandbox_command

    def stalled(arguments):
        """Create a real nested stalled parser under the same production PID namespace."""
        code = 'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)",sys.argv[1]]); time.sleep(30)'
        return sandbox(["/venv/bin/python", "-c", code, marker])

    monkeypatch.setattr(module, "sandbox_command", stalled)
    monkeypatch.setattr(module, "OCR_WALL_SECONDS", 2.5)
    try:
        # The namespace processes are seen alive before the timeout fires and must all
        # have exited at the moment the call returns.
        report = watch_teardown(lambda: recognize_file(), marker, 3)
        assert isinstance(report.error, StoragePolicyError)
        assert report.error.code == "ocr_processing_timeout"
        assert report.held == 3 and report.exited_at_return is True
    finally:
        reap_survivors(marker, timeout=0)


def test_ocr_logs_keep_source_text_private(caplog):
    """Audit method/page identifiers while keeping recognized words out of runtime logs."""
    with caplog.at_level(logging.INFO):
        recognize_file()
    assert "ocr_page_prepared" in caplog.text and "Invoice 2048" not in caplog.text


def test_ocr_text_budget_includes_line_separators(monkeypatch):
    """Reject OCR output whose joined transcription exceeds the combined text/word budget."""
    from src.application.services import ocr_contract
    from src.infrastructure import ocr_worker

    def output(command, **kwargs):
        """Provide a small valid TSV where the join separator crosses the total text limit."""
        if "--version" in command:
            return b"tesseract synthetic\n"
        return b"level\tblock_num\tpar_num\tline_num\tleft\ttop\twidth\theight\tconf\ttext\n5\t1\t1\t1\t0\t0\t1\t1\t90\tab\n5\t1\t1\t1\t1\t0\t1\t1\t90\txyz\n"

    monkeypatch.setattr(ocr_worker, "child_output", output)
    monkeypatch.setattr(ocr_contract, "MAX_TEXT_BYTES", 10)
    with pytest.raises(StoragePolicyError, match="ocr_limits_exceeded"):
        ocr_worker.recognize(b"not-decoded-in-this-boundary-test", {})


# --- raised source bound for the harness attachment route (QW5) ---------------------------------

FIFTY_MIB = 50 * 1024 * 1024


def padded_scan(size):
    """Pad the scanned fixture past size with an unreferenced stream the verifier never decodes."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject

    writer = PdfWriter(clone_from=ROOT / "scanned.pdf")
    stream = DecodedStreamObject()
    stream.set_data(b"\0" * size)
    writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def test_raised_source_bound_prepares_a_page_over_the_shared_policy():
    """A 30 MiB scan is refused under the shared 25 MiB policy and prepared when the bound is raised."""
    data = padded_scan(30 * 1024 * 1024)
    assert 25 * 1024 * 1024 < len(data) <= FIFTY_MIB
    with tempfile.TemporaryFile() as source:
        source.write(data)
        with pytest.raises(StoragePolicyError, match="invalid_ocr_content"):
            prepare_page(source, "pdf", 1, "vlm")
        assert source.tell() == 0
        page = prepare_page(source, "pdf", 1, "vlm", FIFTY_MIB)
        assert source.tell() == 0
    assert page["method"] == "vlm_pending" and page["page_count"] == 2
    assert base64.b64decode(page["image_base64"]).startswith(b"\x89PNG")


def test_raised_source_bound_keeps_the_native_result_identical():
    """Raising the bound changes nothing for a source that already fits the shared policy."""
    path = ROOT.parent / "pdf/native-pages.pdf"
    with path.open("rb") as source:
        shared = prepare_page(source, "pdf", 1, "auto")
        raised = prepare_page(source, "pdf", 1, "auto", FIFTY_MIB)
    assert raised == shared


@pytest.mark.parametrize(
    "size",
    [True, 1.5, "52428800", 0, 64 * 1024 - 1, module.MAX_WORKER_SOURCE_BYTES + 1],
)
def test_raised_source_bound_is_checked_before_any_sandbox(monkeypatch, size):
    """A mistyped or out-of-range bound never reaches the worker."""

    def never(*args, **kwargs):
        """Fail if a sandbox would start."""
        raise AssertionError("sandbox started")

    monkeypatch.setattr(module, "run_sandbox", never)
    with (ROOT / "clean.png").open("rb") as source:
        with pytest.raises(StoragePolicyError, match="invalid_ocr_request"):
            prepare_page(source, "png", 1, "auto", size)


@pytest.mark.parametrize(
    "options",
    [["1024"], ["52428800", "1"], ["abc"], ["-1"], ["9999999999"], ["١٢"]],
)
def test_worker_refuses_malformed_source_bounds(monkeypatch, options):
    """The real worker answers invalid_ocr_request for options the parent would never send."""
    sandbox = module.sandbox_command

    def command(arguments):
        """Keep the production worker and mounts but append the malformed options."""
        return sandbox([*arguments, *options])

    monkeypatch.setattr(module, "sandbox_command", command)
    with pytest.raises(StoragePolicyError, match="invalid_ocr_request"):
        recognize_file()


def test_worker_accepts_the_edges_of_the_source_bound():
    """The smallest and largest raised bounds are valid for a small source."""
    for size in (64 * 1024, module.MAX_WORKER_SOURCE_BYTES):
        with (ROOT / "clean.png").open("rb") as source:
            assert prepare_page(source, "png", 1, "auto", size)["text"] == CLEAN_TEXT


# --- detailed photos fit the page cap by bounded downscaling ----------------------------------


def noise_image(width, height, seed=3):
    """A deterministic noise RGB image: the worst case for PNG size."""
    import random

    rng = random.Random(seed)
    return Image.frombytes(
        "RGB",
        (width, height),
        bytes(rng.getrandbits(8) for _ in range(width * height * 3)),
    )


def test_fit_png_keeps_a_page_that_already_fits():
    from src.infrastructure.ocr_worker import fit_png

    image = Image.new("RGB", (1200, 800), "white")
    png, size = fit_png(image, 4 * 1024 * 1024)
    assert size == (1200, 800)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")


def test_fit_png_downscales_a_noisy_page_under_the_cap():
    from src.infrastructure.ocr_worker import fit_png

    cap = 1024 * 1024
    png, size = fit_png(noise_image(1000, 750), cap)
    assert len(png) <= cap
    assert size[0] < 1000 and size[0] / size[1] == pytest.approx(1000 / 750, rel=0.02)
    with Image.open(io.BytesIO(png)) as decoded:
        assert decoded.size == size


def test_fit_png_stops_at_the_minimum_side_and_the_caller_refuses(monkeypatch):
    from src.application.services import ocr_contract
    from src.infrastructure import ocr_worker

    png, size = ocr_worker.fit_png(noise_image(400, 400), 1000)
    assert len(png) > 1000 and min(size) >= ocr_worker.FIT_MIN_SIDE
    monkeypatch.setattr(ocr_contract, "MAX_IMAGE_BYTES", 1000)
    with tempfile.TemporaryFile() as source:
        noise_image(400, 400).save(source, "PNG")
        source.seek(0)
        with pytest.raises(StoragePolicyError, match="ocr_limits_exceeded"):
            ocr_worker.process(source, "png", 1, "vlm")


def test_a_detailed_12_mp_photo_is_prepared_for_vision():
    """A 4000x3000 noisy photo used to fail with ocr_limits_exceeded (live 2026-12-17)."""
    from src.application.services.ocr_contract import MAX_IMAGE_BYTES
    from src.infrastructure import ocr_worker

    with tempfile.TemporaryFile() as source:
        noise_image(4000, 3000).save(source, "JPEG", quality=90)
        source.seek(0)
        page = ocr_worker.process(source, "jpg", 1, "vlm")
    png = base64.b64decode(page["image_base64"])
    assert len(png) <= MAX_IMAGE_BYTES
    assert page["width"] * page["height"] <= 4_000_000
    assert page["width"] / page["height"] == pytest.approx(4 / 3, rel=0.02)


# --- detailed scanned PDF pages render as JPEG when the PNG is too large ----------------------


def noise_pdf(path, width=2000, height=2000):
    """One PDF page holding a deterministic noise photo (the worst case for the PNG render)."""
    import random

    rng = random.Random(5)
    image = Image.frombytes(
        "RGB",
        (width, height),
        bytes(rng.getrandbits(8) for _ in range(width * height * 3)),
    )
    image.save(path, "PDF", resolution=150)


def test_a_detailed_scanned_pdf_page_is_prepared_for_vision(tmp_path):
    """The PNG render of this page passes 8 MiB and used to end in 503 ocr_processing_unavailable."""
    from src.application.services.ocr_contract import MAX_IMAGE_BYTES

    path = tmp_path / "scan.pdf"
    noise_pdf(path)
    with path.open("rb") as source:
        page = prepare_page(source, "pdf", 1, "vlm", max_file_bytes=50 * 1024 * 1024)
    png = base64.b64decode(page["image_base64"])
    assert len(png) <= MAX_IMAGE_BYTES
    assert page["width"] * page["height"] <= 4_000_000


def test_render_falls_back_to_jpeg_only_for_size_failures(monkeypatch):
    from src.infrastructure import ocr_worker

    calls = []

    def output(command, **kwargs):
        calls.append(command[-2] if command[-2] != "quality=92" else "-jpeg")
        if "-png" in command:
            raise StoragePolicyError("ocr_processing_unavailable", 503)
        return b"jpeg"

    monkeypatch.setattr(ocr_worker, "child_output", output)
    assert ocr_worker.render_pdf_page(io.BytesIO(b""), 1) == b"jpeg"
    assert calls == ["-png", "-jpeg"]

    def timeout(command, **kwargs):
        raise StoragePolicyError("ocr_processing_timeout", 413)

    monkeypatch.setattr(ocr_worker, "child_output", timeout)
    with pytest.raises(StoragePolicyError, match="ocr_processing_timeout"):
        ocr_worker.render_pdf_page(io.BytesIO(b""), 1)


def test_an_ordinary_scanned_pdf_keeps_its_png_render(monkeypatch):
    from src.infrastructure import ocr_worker

    commands = []
    real = ocr_worker.child_output

    def spy(command, **kwargs):
        commands.append(command)
        return real(command, **kwargs)

    monkeypatch.setattr(ocr_worker, "child_output", spy)
    with tempfile.TemporaryFile() as source:
        source.write((ROOT / "scanned.pdf").read_bytes())
        source.seek(0)
        ocr_worker.process(source, "pdf", 1, "vlm")
    renders = [command for command in commands if command[0] == "/usr/bin/pdftoppm"]
    assert len(renders) == 1 and "-png" in renders[0]
