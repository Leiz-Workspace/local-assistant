"""ADR-225 round r2: choice of real pages, ground truth and the paired rule; no model, no network."""

import hashlib
import io
import re
from pathlib import Path

import pytest
from PIL import Image

from benchmarks.ocr_eval import corpus, real_pages, real_score

ROOT = Path(__file__).resolve().parents[2]


def block(kind, text="", order=None, html=None):
    return dict(category_type=kind, text=text, order=order, html=html)


def page(name, blocks):
    return dict(page_info=dict(image_path=name), layout_dets=blocks)


def test_only_photographs_of_vietnamese_pages_without_formulas_are_chosen():
    plain, math = (
        [block("text_block", "chữ", 0)],
        [block("text_block", "$x$ và $y$", 0)],
    )
    pages = [page("vi_book_1.png", plain), page("vi_exam_2.png", math)]
    pages += [page(f"vi_book_1_photo{n}.jpg", plain) for n in range(3)]
    pages += [page(f"vi_exam_2_photo{n}.jpg", math) for n in range(3)]
    pages += [page("en_book_1_photo.jpg", plain)]
    names = [name for name, _ in real_pages.choose_photos(pages)]
    assert len(names) == 2 and all(n.startswith("vi_book_1_photo") for n in names)
    assert names == [name for name, _ in real_pages.choose_photos(pages[::-1])]


def test_the_truth_follows_the_reading_order_and_keeps_tables_apart():
    blocks = [
        block("footer", "chân trang"),
        block("text_block", "hai", 2),
        block("title", "một", 1),
        block("table", order=3, html="<table><tr><td>ô</td></tr></table>"),
        block("figure", "bỏ qua", 4),
    ]
    text, tables = real_pages.page_truth(blocks)
    assert text == "một\nhai\nchân trang" and len(tables) == 1


def test_pages_are_prepared_like_an_upload(tmp_path):
    exif = Image.Exif()
    exif[0x0112] = 6
    stream = io.BytesIO()
    Image.new("RGB", (3000, 1500), "white").save(stream, "JPEG", exif=exif)
    items = [("vi_a_1_x", "a", stream.getvalue(), "xin chào", [])]
    real_pages.write_corpus(tmp_path / "c", "photo", items)
    case = corpus.load(tmp_path / "c")["cases"][0]
    with Image.open(tmp_path / "c" / case["file"]) as image:
        assert image.size == (1000, 2000)
    with pytest.raises(FileExistsError):
        real_pages.write_corpus(tmp_path / "c", "photo", items)


def arm(name, replies, **extra):
    rows = [
        {"id": f"vi_a_{n}", "fmt": "plain", "raw": raw, "latency_s": 1.0, **extra}
        for n, raw in enumerate(replies)
    ]
    return dict(arm=name, results=rows, resources={})


@pytest.mark.parametrize(
    "part, replies, better",
    [
        ("hand", ["một hai ba bốn"] * 8, True),
        ("hand", ["một hai ba"] * 8, False),
        ("photo", ["một hai ba bốn"] * 8, True),
        ("photo", ["một hai ba bốn"] + ["một hai ba"] * 7, False),
        (
            "photo",
            ["một hai ba bốn"] * 7
            + ["một hai ba bốn năm sáu bảy tám chín mười mốt tư lăm"],
            False,
        ),
    ],
)
def test_better_needs_a_clear_gain_without_more_invention(part, replies, better):
    cases = [
        dict(id=f"vi_a_{n}", text="một hai ba bốn", tables_html=[]) for n in range(8)
    ]
    files = [arm(real_score.REFERENCE_ARM, ["một hai ba"] * 8), arm("new", replies)]
    report = real_score.evaluate(part, files, cases, str)
    assert report["comparisons"]["new"]["better"] is better


def test_an_error_leaves_the_comparison_open():
    cases = [dict(id="vi_a_0", text="một hai", tables_html=[])]
    files = [
        arm(real_score.REFERENCE_ARM, ["một"]),
        arm("new", ["một hai"], error="http_500"),
    ]
    report = real_score.evaluate("hand", files, cases, str)
    assert report["comparisons"]["new"]["better"] is None


def test_registered_r2_digests_match_the_adr():
    adr = next((ROOT / "docs/ADR").glob("225-*.md")).read_text(encoding="utf-8")
    part = adr.split("### 13.3", 1)[1].split("### 13.4", 1)[0]
    rows = re.findall(r"^- `([^`]+)`: `([0-9a-f]{64})`$", part, re.M)
    assert len(rows) == 3
    for name, digest in rows:
        assert hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == digest, name
