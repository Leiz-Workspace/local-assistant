"""Test the rough reading of scanned pages in the real sandbox, and its fail-closed reply."""

import io
import json
import logging
import subprocess
import tempfile
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw, ImageFont

from src.application.services.file_storage_policy import StoragePolicyError
from src.infrastructure import page_draft as module
from src.infrastructure import page_draft_worker as worker
from src.infrastructure.page_draft import draft_pages, validate_draft

LIMIT = 50 * 1024 * 1024
A4 = (1240, 1754)


def scan(*pages, size=A4):
    """A PDF with one gray picture for each page and no text; None is a blank page."""
    images = []
    for text in pages:
        image = Image.new("L", size, 250)
        if text:
            font = ImageFont.load_default(size=40)
            ImageDraw.Draw(image).multiline_text((150, 200), text, 20, font, spacing=30)
        images.append(image)
    output = io.BytesIO()
    images[0].save(
        output, "PDF", save_all=True, append_images=images[1:], resolution=150
    )
    return output.getvalue()


def draft(data, numbers):
    """Run the production reader on a real descriptor."""
    with tempfile.TemporaryFile() as source:
        source.write(data)
        pages = draft_pages(source, numbers, max_file_bytes=LIMIT)
        assert source.tell() == 0
    return pages


def test_each_page_gives_its_own_words():
    data = scan("Quyet dinh\n968/CV-UBND", None, "Phieu PN-3688\n63.500.000 dong")
    pages = draft(data, [1, 2, 3])
    assert list(pages) == [1, 2, 3] and pages[2] == ""
    assert "968/CV-UBND" in pages[1] and "PN-3688" not in pages[1]
    assert "PN-3688 63.500.000" in pages[3]
    # Only the pages asked for, by their own numbers.
    assert list(draft(data, [3])) == [3]


def test_a_page_that_is_not_there_costs_only_itself():
    assert draft(scan("So 968/CV"), [1, 7])[7] == ""
    assert "968/CV" in draft(scan("So 968/CV"), [1, 7])[1]


def test_a_very_large_page_stays_within_the_limits():
    """A plan of several square metres is drawn as small as an A4 page."""
    data = scan("So 968/CV").replace(b"595.2 841.92", b"14400 14400")
    assert b"14400 14400" in data
    assert list(draft(data, [1])) == [1]


def test_a_file_that_is_no_pdf_gives_no_words():
    assert draft(b"not a PDF at all", [1, 2]) == {1: "", 2: ""}


def test_a_slow_run_gives_the_pages_it_had_time_for(monkeypatch, tmp_path):
    """The first page always comes, so that the next run goes on behind it."""
    clock = iter([0.0, 30.0, 41.0])
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(worker, "resource", SimpleNamespace(**LIMITLESS))
    monkeypatch.setattr(worker.os, "nice", lambda value: None)
    monkeypatch.setattr(worker.os, "umask", lambda value: None)
    monkeypatch.setattr(
        worker, "draft_text", lambda source, number, langs: f"t{number}"
    )
    arguments = ["worker", str(LIMIT), "eng", "4,5,6,7"]
    monkeypatch.setattr(worker.sys, "argv", arguments)
    (tmp_path / "in").write_bytes(b"x")
    monkeypatch.setattr(worker.os, "dup", files(tmp_path))
    assert worker.main() == 0
    assert json.loads((tmp_path / "out").read_bytes()) == {
        "pages": [[4, "t4"], [5, "t5"]]
    }


LIMITLESS = dict.fromkeys(
    ("RLIMIT_AS", "RLIMIT_CPU", "RLIMIT_FSIZE", "RLIMIT_NOFILE", "RLIMIT_CORE"), 0
) | {"setrlimit": lambda kind, value: None}


def files(root):
    """Stand in for ``os.dup``: descriptor 0 is the file "in", descriptor 1 the file "out"."""
    import os

    def dup(number):
        """Open the file of this descriptor."""
        if number == 0:
            return os.open(root / "in", os.O_RDONLY)
        return os.open(root / "out", os.O_RDWR | os.O_CREAT)

    return dup


@pytest.mark.parametrize(
    "numbers, size",
    [
        ([], LIMIT),
        ([2, 1], LIMIT),
        ([0], LIMIT),
        (list(range(1, 12)), LIMIT),
        ([1], 0),
        ([1], 65 * 1024 * 1024),
        ([1], "1"),
    ],
)
def test_a_bad_request_starts_no_worker(monkeypatch, numbers, size):
    monkeypatch.setattr(module, "run_sandbox", None)
    with pytest.raises(StoragePolicyError, match="page_draft_unavailable"):
        draft_pages(io.BytesIO(), numbers, max_file_bytes=size)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"pages": []},
        {"pages": "x"},
        {"pages": [[2, "sai trang"]]},
        {"pages": [[1, "a"], [3, "b"]]},
        {"pages": [[True, "a"]]},
        {"pages": [[1, None]]},
        {"pages": [[1, "a", "b"]]},
        {"pages": [[1, "a"], [2, "b"], [3, "c"]]},
        {"pages": [[1, "x" * (module.MAX_DRAFT_TEXT_BYTES + 1)]]},
    ],
)
def test_only_the_pages_asked_for_are_accepted(payload):
    with pytest.raises(StoragePolicyError, match="page_draft_unavailable"):
        validate_draft(payload, [1, 2])


def test_the_first_pages_of_a_run_are_accepted():
    assert validate_draft({"pages": [[1, "a"]]}, [1, 2]) == {1: "a"}


@pytest.mark.parametrize(
    "mode, code",
    [
        ("crash", "page_draft_unavailable"),
        ("garbage", "page_draft_unavailable"),
        ("long", "page_draft_unavailable"),
        ("timeout", "page_draft_timeout"),
        ("missing", "page_draft_unavailable"),
    ],
)
def test_a_worker_that_fails_is_refused_and_the_source_rewound(monkeypatch, mode, code):
    def run(command, *, stdin, stdout, **options):
        """Fail in one way after reading some of the source."""
        stdin.read(3)
        if mode == "timeout":
            raise subprocess.TimeoutExpired(command, 1)
        if mode == "missing":
            raise FileNotFoundError("bwrap")
        text = b"{" if mode == "garbage" else b'{"pages":[[1,"a"]]}'
        stdout.write(text + b" " * (module.MAX_DRAFT_OUTPUT_BYTES * (mode == "long")))
        return SimpleNamespace(returncode=int(mode == "crash"))

    monkeypatch.setattr(module, "run_sandbox", run)
    with tempfile.TemporaryFile() as source:
        source.write(b"abcdef")
        with pytest.raises(StoragePolicyError) as error:
            draft_pages(source, [1], max_file_bytes=LIMIT)
        assert error.value.code == code and source.tell() == 0


def test_logs_carry_counts_only(caplog):
    with caplog.at_level(logging.INFO):
        draft(scan("BI MAT 968/CV"), [1])
    assert "page_draft_completed pages=1 asked=1" in caplog.text
    assert "MAT" not in caplog.text and "968" not in caplog.text
