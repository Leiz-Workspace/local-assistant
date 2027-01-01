"""Test the picture cover and marks of PDF pages, measured in the real sandbox, and its fail-closed reply."""

import asyncio
import io
import json
import logging
import subprocess
import tempfile
from types import SimpleNamespace

import pytest
from process_probe import reap_survivors, watch_teardown
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    RectangleObject,
)

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import page_probe as module
from src.infrastructure.page_probe import probe_pages, validate_probe
from src.infrastructure.page_probe_worker import PageWalk

LIMIT = 50 * 1024 * 1024
WIDTH, HEIGHT = 200, 300
FULL = b"q 200 0 0 300 0 0 cm /Im Do Q"
INLINE = b"q 200 0 0 300 0 0 cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x80 EI Q"
CURVES = b"10 10 m 20 40 30 40 40 10 c h f"


def names(**values):
    """Build a PDF dictionary from plain Python names."""
    return DictionaryObject({NameObject("/" + key): values[key] for key in values})


def stream(writer, data, **values):
    """Store one stream object and return its reference."""
    item = DecodedStreamObject()
    item.set_data(data)
    item.update(names(**values))
    return writer._add_object(item)


def add_page(writer, content, *, form=None, matrix=None, bare=False, form_owns=True):
    """Add one page with a font, a grey picture /Im and an optional form /Fm; ``bare`` has none."""
    page = writer.add_blank_page(WIDTH, HEIGHT)
    page[NameObject("/Contents")] = stream(writer, content)
    if bare:
        page.pop("/Resources", None)
        return page
    picture = stream(
        writer,
        b"\x80",
        Type=NameObject("/XObject"),
        Subtype=NameObject("/Image"),
        Width=NumberObject(1),
        Height=NumberObject(1),
        BitsPerComponent=NumberObject(8),
        ColorSpace=NameObject("/DeviceGray"),
    )
    pictures = names(Im=picture)
    font = names(
        Type=NameObject("/Font"),
        Subtype=NameObject("/Type1"),
        BaseFont=NameObject("/Helvetica"),
    )
    if form is not None:
        values = dict(
            Subtype=NameObject("/Form"),
            BBox=RectangleObject((0, 0, WIDTH, HEIGHT)),
        )
        if form_owns:
            values["Resources"] = names(XObject=names(Im=picture))
        if matrix:
            values["Matrix"] = ArrayObject(FloatObject(value) for value in matrix)
        pictures[NameObject("/Fm")] = stream(writer, form, **values)
    page[NameObject("/Resources")] = names(Font=names(F1=font), XObject=pictures)
    return page


def words(text, mode=0, top=280):
    """Show each line of ASCII text; mode 3 is the invisible layer of a searchable scan."""
    shown = b" ".join(b"(" + line.encode() + b") Tj T*" for line in text.split("\n"))
    return b"\nBT /F1 8 Tf 9 TL %d Tr 5 %d Td " % (mode, top) + shown + b" ET"


def saved(writer):
    """Serialize the document."""
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def probe(data, numbers=(1,)):
    """Run the production probe on a real descriptor."""
    with tempfile.TemporaryFile() as source:
        source.write(data)
        pages = probe_pages(source, list(numbers), max_file_bytes=LIMIT)
        assert source.tell() == 0
    return pages


def probe_one(content, change=None, **options):
    """Measure one page and return its cover and marks."""
    writer = PdfWriter()
    page = add_page(writer, content, **options)
    if change:
        change(writer, page)
    found = probe(saved(writer))[1]
    return found["images"], found["marks"]


def strips(count):
    """Paint a full-page scan as horizontal strips."""
    height = HEIGHT / count
    return b"\n".join(
        b"q 200 0 0 %f 0 %f cm /Im Do Q" % (height, height * index)
        for index in range(count)
    )


@pytest.mark.parametrize(
    "content,expected",
    [
        (FULL, (1, "some")),
        (strips(10), (1, "some")),
        # The strips meet exactly on the sampled cell centres, or are thinner than a cell.
        (strips(40), (1, "some")),
        (strips(130), (1, "some")),
        (FULL + b"\n" + FULL, (1, "some")),
        (b"q 100 0 0 300 0 0 cm /Im Do Q", (0.5, "some")),
        (b"q 20 0 0 30 10 260 cm /Im Do Q", (0.01, "some")),
        # Turned pictures and pictures drawn upside down have negative or swapped axes.
        (b"q 0 300 -200 0 200 0 cm /Im Do Q", (1, "some")),
        (b"q 200 0 0 -300 0 300 cm /Im Do Q", (1, "some")),
        # Q brings the page's own matrix back.
        (b"q 2 0 0 2 0 0 cm Q 100 0 0 150 0 0 cm /Im Do", (0.25, "some")),
        (b"q 200 0 0 300 900 900 cm /Im Do Q", (0, "some")),
        (b"q 0 0 0 0 0 0 cm /Im Do Q", (0, "some")),
        (INLINE, (1, "some")),
        (CURVES, (0, "some")),
        (b"", (0, "none")),
        (b"q 1 0 0 1 0 0 cm 0 0 200 300 re W n Q", (0, "none")),
        (words(" "), (0, "text")),
        (words("Page one"), (0, "text")),
        (words("Page one") + CURVES, (0, "some")),
    ],
)
def test_cover_and_marks(content, expected):
    """Report the share of the page under pictures and the kind of marks on it."""
    images, marks = probe_one(content)
    assert (images, marks) == (pytest.approx(expected[0]), expected[1])


def test_scan_inside_a_form():
    """Place a picture inside a form with the page matrix and the form's own matrix."""
    whole = b"200 0 0 300 0 0 cm /Im Do"
    assert probe_one(b"/Fm Do", form=whole) == (1, "some")
    assert probe_one(b"/Fm Do", form=whole, form_owns=False) == (1, "some")
    # A unit picture is a scan only through both matrices together: 20 x 10 and 30 x 10.
    small = b"/Im Do"
    scaled = dict(form=small, matrix=(10, 0, 0, 10, 0, 0))
    assert probe_one(b"q 20 0 0 30 0 0 cm /Fm Do Q", **scaled) == (1, "some")
    assert probe_one(b"/Fm Do", form=whole, matrix=(0.5, 0, 0, 0.5, 0, 0)) == (
        0.25,
        "some",
    )
    assert probe_one(b"/Fm Do", form=b"q Q") == (0, "none")
    # The page goes on with its own matrix after the form.
    after = b"/Fm Do 200 0 0 300 0 0 cm /Im Do"
    assert probe_one(after, form=b"9 0 0 9 0 0 cm") == (1, "some")


def test_page_without_resources():
    """See an inline picture on a page that has no resources, which pypdf's text visitor skips."""
    assert probe_one(INLINE, bare=True) == (1, "some")
    assert probe_one(b"", bare=True) == (0, "none")


def test_inherited_resources_and_split_contents():
    """Find a picture named in the page tree and drawn across two content streams."""

    def split(writer, page):
        """Move the resources to the tree node and cut the content in two."""
        page["/Parent"].get_object()[NameObject("/Resources")] = page.pop("/Resources")
        page[NameObject("/Contents")] = ArrayObject(
            [stream(writer, b"q 200 0 0 300"), stream(writer, b"0 0 cm /Im Do Q")]
        )

    assert probe_one(b"", split) == (1, "some")


def test_rotated_and_cropped_pages():
    """Measure the visible part of the page, whatever way it is turned."""

    def turned(_, page):
        """Show the page on its side."""
        page[NameObject("/Rotate")] = NumberObject(90)

    def cropped(_, page):
        """Show only the lower left quarter, given with swapped corners."""
        page[NameObject("/CropBox")] = ArrayObject(
            NumberObject(value) for value in (100, 150, 0, 0)
        )

    def outside(_, page):
        """Ask for more than the paper holds; the paper still counts as the page."""
        page[NameObject("/CropBox")] = RectangleObject((-400, -400, 900, 900))

    quarter = b"q 100 0 0 150 0 0 cm /Im Do Q"
    assert probe_one(FULL, turned) == (1, "some")
    assert probe_one(quarter, turned) == (0.25, "some")
    assert probe_one(quarter, cropped) == (1, "some")
    assert probe_one(FULL, outside) == (1, "some")


def test_stamp_is_a_mark_but_a_link_is_not():
    """Do not call a page empty when a stamp or filled field is drawn on it."""

    def note(**values):
        """Return a change that puts one annotation on the page."""

        def change(writer, page):
            """Add the annotation, with an appearance when asked."""
            item = names(
                Type=NameObject("/Annot"),
                Rect=RectangleObject((0, 0, 50, 50)),
                Subtype=NameObject(values["kind"]),
            )
            if values["drawn"]:
                item[NameObject("/AP")] = names(
                    N=stream(writer, CURVES, Subtype=NameObject("/Form"))
                )
            page[NameObject("/Annots")] = ArrayObject([writer._add_object(item)])

        return change

    assert probe_one(b"", note(kind="/Stamp", drawn=True)) == (0, "some")
    assert probe_one(b"", note(kind="/Link", drawn=False)) == (0, "none")


@pytest.mark.parametrize(
    "content,options",
    [
        (b"/Missing Do", {}),
        (b"1 0 cm", {}),
        (b"/Fm Do", dict(form=b"1 0 cm")),
        (b"q 1 0 0 1 0 0 cm\n" * 50_001, {}),
    ],
    ids=["missing_name", "short_matrix", "broken_form", "too_many_operations"],
)
def test_page_that_cannot_be_followed(content, options):
    """Report unknown, never none, when a page could not be followed to its end."""
    assert probe_one(content, **options) == (0, "unknown")


def test_forms_that_repeat_each_other_end():
    """End a form that contains itself, and one that doubles at every level."""

    def circle(_, page):
        """Let the form draw itself."""
        form = page["/Resources"]["/XObject"].raw_get("/Fm")
        form.get_object()["/Resources"][NameObject("/XObject")] = names(Fm=form)

    def doubling(writer, page):
        """Chain 40 forms that each draw the next one twice."""
        pictures = page["/Resources"]["/XObject"]
        for _ in range(40):
            pictures[NameObject("/Fm")] = stream(
                writer,
                b"/Fm Do /Fm Do",
                Subtype=NameObject("/Form"),
                Resources=names(XObject=names(Fm=pictures.raw_get("/Fm"))),
            )

    assert probe_one(b"/Fm Do", circle, form=b"/Fm Do") == (0, "unknown")
    assert probe_one(b"/Fm Do", doubling, form=b"") == (0, "unknown")


def test_one_bad_page_leaves_the_others():
    """Answer for the asked pages only, and keep a broken page from hiding the next one."""
    writer = PdfWriter()
    for content in (CURVES, b"1 0 cm", b"", FULL):
        add_page(writer, content)
    assert probe(saved(writer), (2, 3, 4)) == {
        2: {"images": 0, "marks": "unknown"},
        3: {"images": 0, "marks": "none"},
        4: {"images": 1, "marks": "some"},
    }


def test_page_out_of_memory_ends_the_worker():
    """Do not take a memory limit for a page that cannot be followed; the limit is the worker's."""

    class Full:
        """A page whose first lookup finds no memory left."""

        def get(self, key):
            """Fail like an allocation past the address space limit."""
            raise MemoryError

    with pytest.raises(MemoryError):
        PageWalk(Full()).run()


def test_worker_refusals():
    """Refuse a page past the end and a file that is not a PDF with a finite code."""
    writer = PdfWriter()
    add_page(writer, FULL)
    for data, numbers in ((saved(writer), (1, 2)), (b"%PDF-malformed", (1,))):
        with pytest.raises(StoragePolicyError, match="invalid_pdf_content"):
            probe(data, numbers)


@pytest.mark.parametrize(
    "numbers", [[], [0], [2, 1], [1, 1], [1001], [True], ["1"], (1,), None]
)
def test_bad_page_numbers_start_no_worker(monkeypatch, numbers):
    """Refuse page numbers that are empty, unordered, repeated or out of range."""
    monkeypatch.setattr(module, "run_sandbox", None)
    with pytest.raises(StoragePolicyError, match="page_probe_unavailable"):
        probe_pages(io.BytesIO(), numbers, max_file_bytes=LIMIT)


@pytest.mark.parametrize("size", [0, True, 65 * 1024 * 1024, "1"])
def test_bad_size_bound_starts_no_worker(monkeypatch, size):
    """Refuse a source bound outside the range every document worker shares."""
    monkeypatch.setattr(module, "run_sandbox", None)
    with pytest.raises(StoragePolicyError, match="page_probe_unavailable"):
        probe_pages(io.BytesIO(), [1], max_file_bytes=size)


GOOD = {"page_number": 1, "images": 0.5, "marks": "some"}


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"pages": []},
        {"pages": [GOOD, GOOD]},
        {"pages": [GOOD], "extra": 1},
        {"pages": [None]},
        {"pages": [GOOD | {"page_number": 2}]},
        {"pages": [GOOD | {"page_number": True}]},
        {"pages": [GOOD | {"extra": 1}]},
        {"pages": [GOOD | {"images": 1.01}]},
        {"pages": [GOOD | {"images": -0.01}]},
        {"pages": [GOOD | {"images": float("nan")}]},
        {"pages": [GOOD | {"images": float("inf")}]},
        {"pages": [GOOD | {"images": True}]},
        {"pages": [GOOD | {"images": "1"}]},
        {"pages": [GOOD | {"marks": "blank"}]},
        {"pages": [GOOD | {"marks": []}]},
        {"pages": [GOOD | {"marks": "none"}]},
    ],
)
def test_reply_with_a_wrong_shape_is_refused(payload):
    """Accept only one finite answer for each requested page."""
    assert validate_probe({"pages": [GOOD]}, [1]) == {
        1: {"images": 0.5, "marks": "some"}
    }
    with pytest.raises(StoragePolicyError, match="page_probe_unavailable"):
        validate_probe(payload, [1])


@pytest.mark.parametrize(
    "mode,code",
    [
        ("timeout", "page_probe_timeout"),
        ("os_error", "page_probe_unavailable"),
        ("crash", "page_probe_unavailable"),
        ("json", "page_probe_unavailable"),
        ("deep", "page_probe_unavailable"),
        ("large", "page_probe_unavailable"),
        ("unknown_error", "page_probe_unavailable"),
        ("unhashable_error", "page_probe_unavailable"),
        ("known_error", "extraction_limits_exceeded"),
    ],
)
def test_worker_failures_are_finite_and_rewind_the_source(monkeypatch, mode, code):
    """Hide process errors behind finite codes and leave the source at its start."""
    good = json.dumps({"pages": [GOOD]}).encode()

    def worker(command, **kwargs):
        """Stand in for the sandbox and fail in one way."""
        assert kwargs["env"] == {} and kwargs["close_fds"]
        kwargs["stdin"].read(3)
        if mode == "timeout":
            raise subprocess.TimeoutExpired(command, 10)
        if mode == "os_error":
            raise OSError("private-parser-detail")
        kwargs["stdout"].write(
            {
                "json": b"broken",
                "deep": b"[" * 100_000,
                "large": good + b" " * module.MAX_PROBE_OUTPUT_BYTES,
                "unknown_error": b'{"error":"private-parser-detail"}',
                "unhashable_error": b'{"error":[]}',
                "known_error": b'{"error":"extraction_limits_exceeded"}',
            }.get(mode, good)
        )
        return SimpleNamespace(returncode=1 if mode == "crash" else 0)

    monkeypatch.setattr(module, "run_sandbox", worker)
    with tempfile.TemporaryFile() as source:
        source.write(b"abcdef")
        with pytest.raises(StoragePolicyError) as error:
            probe_pages(source, [1], max_file_bytes=LIMIT)
        assert error.value.code == code
        assert source.tell() == 0


def test_cancellation_is_not_turned_into_a_failure(monkeypatch):
    """Let a cancellation through unchanged and still rewind the borrowed source."""

    def cancelled(command, **kwargs):
        """Stop while the worker holds the source."""
        kwargs["stdin"].read(3)
        raise asyncio.CancelledError

    monkeypatch.setattr(module, "run_sandbox", cancelled)
    with tempfile.TemporaryFile() as source:
        source.write(b"abcdef")
        with pytest.raises(asyncio.CancelledError):
            probe_pages(source, [1], max_file_bytes=LIMIT)
        assert source.tell() == 0


def test_worker_kernel_limits():
    """Inspect the real kernel limits at the point where the parser starts."""
    check = '''
"""Check worker resource limits without reading private host state."""
import resource
import sys
from src.infrastructure import file_content_verifier, page_probe_worker
original = file_content_verifier.verify_pdf
def inspect_limits(*args):
    """Check limits before the parser reads the file."""
    assert resource.getrlimit(resource.RLIMIT_AS) == (512 * 1024**2,) * 2
    assert resource.getrlimit(resource.RLIMIT_CPU) == (5, 6)
    assert resource.getrlimit(resource.RLIMIT_FSIZE) == (8 * 1024**2,) * 2
    assert resource.getrlimit(resource.RLIMIT_NOFILE) == (32, 32)
    assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
    return original(*args)
file_content_verifier.verify_pdf = inspect_limits
sys.argv[1:] = ["52428800", "1"]
raise SystemExit(page_probe_worker.main())
'''
    writer = PdfWriter()
    add_page(writer, FULL)
    with tempfile.TemporaryFile() as source:
        source.write(saved(writer))
        source.seek(0)
        result = subprocess.run(
            module.sandbox_command(["/venv/bin/python", "-c", check]),
            stdin=source,
            capture_output=True,
            timeout=10,
            check=False,
        )
    assert result.returncode == 0
    assert validate_probe(json.loads(result.stdout), [1])[1]["images"] == 1


def test_real_timeout_reaps_worker(monkeypatch):
    """Kill a real stalled sandbox and leave no process with the borrowed source."""
    from uuid import uuid4

    marker = "page-probe-timeout-" + uuid4().hex
    sandbox = module.sandbox_command

    def stalled(arguments):
        """Keep the production isolation around a worker that never answers."""
        return sandbox(
            ["/venv/bin/python", "-c", "import time; time.sleep(30)", marker]
        )

    monkeypatch.setattr(module, "sandbox_command", stalled)
    monkeypatch.setattr(module, "PROBE_WALL_SECONDS", 2.5)
    try:
        report = watch_teardown(lambda: probe(b"%PDF-"), marker, 2)
        assert isinstance(report.error, StoragePolicyError)
        assert report.error.code == "page_probe_timeout"
        assert report.held == 2 and report.exited_at_return is True
    finally:
        reap_survivors(marker, timeout=0)


def test_logs_carry_counts_only(caplog):
    """Record how many pages were probed and nothing the pages say."""
    writer = PdfWriter()
    add_page(writer, words("Private words"))
    with caplog.at_level(logging.INFO):
        probe(saved(writer))
    assert "page_probe_completed pages=1" in caplog.text
    assert "Private" not in caplog.text
