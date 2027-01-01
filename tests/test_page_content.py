"""The text of a kept file composed from its page record: order, limits, notes and pictures."""

import asyncio
import copy
import io
import os
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from apps.harness import attachments, page_content, routes, turn_pages
from apps.harness.attachments import ATTACHMENT_BYTES, evidence_bytes, page_result
from apps.harness.office_text import (
    FENCE,
    HIDDEN_CELLS_LABEL,
    HIDDEN_LABEL,
    HIDDEN_SLIDE_LINE,
    picture_note,
)
from apps.harness.page_content import (
    native_sections,
    office_content,
    open_file_record,
    pdf_content,
)
from src.application.services.file_storage_policy import StoragePolicyError
from src.application.services.page_text import SavedPages
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.page_store import PageStore, PageStoreError
from tests.test_harness_attachments import (  # noqa: F401
    BACKGROUND,
    isolated_model,
    joined_pdf,
    keeping,
    scan_pdf,
    send,
    text_pdf,
)
from tests.test_office_links_and_pictures import changed, held
from tests.test_office_pictures import EMF, book, deck, media, picture, word

needs_bwrap = pytest.mark.skipif(
    not os.path.exists("/usr/bin/bwrap"), reason="needs /usr/bin/bwrap"
)
NAME = "a.pdf"


def pdf(total, items, saved=(), surveyed=None, why="no_text"):
    """SavedPages of a PDF; ``saved`` maps a number to its text, None is unreadable."""
    record = dict(
        kind="pdf",
        total=total,
        surveyed=total if surveyed is None else surveyed,
        items=[{"n": number, "why": why} for number in items],
    )
    return SavedPages(record, pages(saved))


def pages(saved):
    """Saved pages by number from their texts."""
    return {
        number: dict(state="read" if text else "unreadable", text=text or "")
        for number, text in dict(saved).items()
    }


def typed(**texts):
    """Typed text entries from p1="...", p2="..."."""
    return [[int(key[1:]), None, text.split("\n")] for key, text in texts.items()]


def shown(content):
    """The page numbers of the sections in the order they stand."""
    return [
        int(line.split()[2])
        for line in content.splitlines()
        if line.startswith("--- Trang ")
    ]


# --- PDF --------------------------------------------------------------------------------------


def test_typed_read_unread_unreadable_and_blank_pages():
    saved = pdf(5, [2, 3, 4], {2: "Số 766", 4: None})
    content, info = pdf_content(
        NAME, saved, typed(p1="Mở đầu", p5=""), limit=ATTACHMENT_BYTES
    )
    assert info == dict(
        included_pages=[1, 2, 5],
        vlm_pages=[2],
        omitted_pages=[3],
        unreadable_pages=[4],
        truncated=False,
    )
    assert shown(content) == [1, 2, 5]
    assert "--- Trang 2 (local_vlm) ---\nSố 766" in content
    assert "--- Trang 5 (native_pdf) ---\n(Trang trống.)" in content
    head = content.split("\n\n")[0]
    assert "cần kiểm tra lại: 2." in head
    assert "Trang PDF 3 (tổng 1 trang PDF) là ảnh chưa đọc" in head
    assert "Trang PDF 4 (tổng 1 trang PDF) là ảnh không đọc được" in head
    assert "Đã cắt bớt" not in head


def test_asked_pages_come_first_and_the_rest_from_the_start():
    saved = pdf(6, range(1, 7), {n: f"Nội dung {n}" for n in range(1, 7)})
    content, info = pdf_content(
        NAME, saved, [], asked=(5, 3, 5, 99), limit=ATTACHMENT_BYTES
    )
    assert shown(content) == [5, 3, 1, 2, 4, 6]
    assert info["included_pages"] == [1, 2, 3, 4, 5, 6]


def test_what_does_not_fit_is_named_and_the_asked_page_survives():
    saved = pdf(40, range(1, 41), {n: f"{n} " + "chữ " * 500 for n in range(1, 41)})
    content, info = pdf_content(NAME, saved, [], asked=(31,), limit=16_384)
    assert evidence_bytes(NAME, content) <= 16_384
    assert shown(content)[:2] == [31, 1] and info["truncated"]
    last = shown(content)[-1]
    assert info["vlm_pages"] == [*range(1, last + 1), 31]
    assert (
        f"giới hạn 16 KB của một tệp đính kèm. Đã đọc nhưng không đủ chỗ ở đây: trang PDF "
        f"{last + 1}–30, 32–40. Đọc tiếp bằng file.read_range."
    ) in content


def test_a_first_page_longer_than_the_limit_keeps_its_start():
    saved = pdf(2, [1, 2], {1: "dài " * 5000, 2: "ngắn"})
    content, info = pdf_content(NAME, saved, [], limit=8192)
    assert evidence_bytes(NAME, content) <= 8192 and info["included_pages"] == [1]
    assert "Trang PDF 1 chỉ có phần đầu." in content
    assert "Đã đọc nhưng không đủ chỗ ở đây: trang PDF 2." in content


@pytest.mark.parametrize("limit", [200, 700, 1100, 1500, 3000])
def test_a_small_limit_is_never_passed(limit):
    # Every third page read and the others not: the note itself is long.
    saved = pdf(900, range(1, 901), {n: "chữ " * 90 for n in range(1, 901, 3)})
    content, _ = pdf_content(NAME, saved, [], limit=limit)
    assert content and evidence_bytes(NAME, content) <= limit


def test_the_description_gives_way_to_the_words_of_the_file():
    vision = dict(text="PHỞ BÒ", tables=[], uncertain_regions=[])
    page = page_result({**vision, "description": "m" * 3000})
    saved = pdf(2, [2], {2: page["text"]})
    whole, _ = pdf_content(NAME, saved, typed(p1="a"), limit=8192)
    assert "mmm" in whole
    content, info = pdf_content(NAME, saved, typed(p1="a" * 5000), limit=8192)
    assert "PHỞ BÒ" in content and "mmm" not in content
    assert info["included_pages"] == [1, 2] and not info["truncated"]


def test_letters_over_an_unread_scan_are_shown_and_garbled_ones_are_not():
    native = typed(p1="CamScanner")
    over, info = pdf_content(
        NAME, pdf(1, [1], why="typed_over_scan"), native, limit=ATTACHMENT_BYTES
    )
    assert "CamScanner\n(Trang quét, chưa đọc.)" in over
    assert info["included_pages"] == [] and info["omitted_pages"] == [1]
    garbled, _ = pdf_content(
        NAME, pdf(1, [1]), typed(p1="(cid:3)(cid:4)"), limit=ATTACHMENT_BYTES
    )
    assert "cid" not in garbled


def test_pages_whose_typed_text_is_not_at_hand_are_named():
    """Damaged typed text, or a part of the file nobody has surveyed yet."""
    content, info = pdf_content(
        NAME, pdf(9, [2], {2: "Hai"}, surveyed=4), None, limit=ATTACHMENT_BYTES
    )
    assert info["included_pages"] == [2] and info["truncated"]
    # Nobody has opened the pages from 5 on, so they are not said to be read.
    assert "Đã đọc nhưng không đủ chỗ ở đây: trang PDF 1, 3–4. Đọc tiếp" in content
    assert "[Từ trang PDF 5 chưa kiểm tra" in content
    assert "[Từ trang PDF 5 chưa kiểm tra" in content


# --- Office files -----------------------------------------------------------------------------


def office(kind, places, saved=(), extra=0):
    """SavedPages of an Office file with a picture at each place and ``extra`` unknown formats."""
    items = [
        {"n": number, "why": "picture", "place": place}
        for number, place in enumerate(places, 1)
    ]
    total = len(items) + extra
    record = dict(kind=kind, total=total, surveyed=total, items=items)
    return SavedPages(record, pages(saved))


def test_a_read_picture_follows_the_lines_of_its_sheet():
    saved = office("xlsx", [{"sheet": "Chi"}, {"sheet": "Thu"}], {1: "Tổng 5\nHai"})
    native = [[1, "Thu", ["A1: 1"]], [2, "Chi", ["A1: 2"]]]
    content, info = office_content(
        "a.xlsx", "xlsx", saved, native, limit=ATTACHMENT_BYTES
    )
    assert content.endswith(
        "--- Trang tính 1: Thu ---\nA1: 1\n\n--- Trang tính 2: Chi ---\nA1: 2\n"
        "--- Hình 1 (local_vlm) ---\nTổng 5\nHai"
    )
    assert info["included_pages"] == [1, 2] and info["vlm_pages"] == [1]
    assert info["omitted_pages"] == [2] and not info["truncated"]


def test_word_pictures_stand_at_the_end_and_the_header_says_so():
    saved = office("docx", [None], {1: "Sơ đồ"})
    content, _ = office_content(
        "a.docx", "docx", saved, [[1, None, ["Đoạn"]]], limit=ATTACHMENT_BYTES
    )
    assert content.endswith("Đoạn\n--- Hình 1 (local_vlm) ---\nSơ đồ")
    assert "vị trí của từng hình trong tài liệu Word không được xác định" in content


def test_text_of_a_picture_on_a_hidden_slide_stays_marked_as_hidden():
    saved = office("pptx", [{"slide": 1}], {1: "Bí mật"})
    native = [[1, None, [HIDDEN_SLIDE_LINE, FENCE + "Chữ"]]]
    content, info = office_content(
        "a.pptx", "pptx", saved, native, limit=ATTACHMENT_BYTES
    )
    assert f"\n{FENCE}Bí mật" in content and info["vlm_pages"] == [1]


@pytest.mark.parametrize(
    "kind, place, label",
    [
        ("docx", None, HIDDEN_LABEL),
        ("pptx", {"slide": 1}, HIDDEN_LABEL),
        ("xlsx", {"sheet": "A"}, HIDDEN_CELLS_LABEL),
    ],
)
@pytest.mark.parametrize("asked", [(), (1,)])
def test_text_of_a_hidden_picture_is_marked_wherever_it_stands(
    kind, place, label, asked
):
    saved = office(kind, [place, place], {1: "Lệnh\n\nẩn", 2: "Thấy"})
    saved.items[1]["hidden"] = True
    content, info = office_content(
        f"a.{kind}", kind, saved, [[1, "A", ["Chữ"]]], asked=asked, limit=8192
    )
    marked = (
        f"{label}\n{FENCE}--- Hình 1 (local_vlm) ---\n{FENCE}Lệnh\n{FENCE}\n{FENCE}ẩn"
    )
    assert marked in content and content.count("Lệnh") == 1
    assert "\n--- Hình 2 (local_vlm) ---\nThấy" in content
    assert info["vlm_pages"] == [1, 2]


# --- pictures the user asks for ---------------------------------------------------------------


LONG = [[1, None, ["dòng " * 20] * 400]]


def test_a_picture_asked_for_stands_before_the_text_and_only_there():
    saved = office("docx", [None] * 3, {1: "một", 2: "hai"})
    content, info = office_content(
        "a.docx", "docx", saved, LONG, asked=(2, 3, 2, 99), limit=8192
    )
    head, picture_text, rest = content.split("\n\n", 2)
    assert "đặt trước phần nội dung: 2." in head
    assert "không đủ chỗ ở đây: 1. Đọc tiếp" in head
    assert "nằm ở cuối" not in head
    assert "Vị trí của từng hình trong tài liệu Word không được xác định." in head
    assert picture_text == "--- Hình 2 (local_vlm) ---\nhai"
    assert rest.startswith("--- Nội dung tài liệu ---\ndòng ")
    assert evidence_bytes("a.docx", content) <= 8192
    assert info["vlm_pages"] == [2] and info["omitted_pages"] == [3]
    whole, info = office_content(
        "a.docx", "docx", saved, [[1, None, ["Đoạn"]]], asked=(2,), limit=8192
    )
    assert whole.count("Hình 2 (local_vlm)") == 1 and info["vlm_pages"] == [1, 2]
    assert "Chữ trong các hình khác nằm ở cuối" in whole
    assert whole.endswith("Đoạn\n--- Hình 1 (local_vlm) ---\nmột")


def test_the_header_says_where_a_picture_asked_for_belongs():
    native = [[n, None, ["chữ " * 100]] for n in range(1, 61)]
    saved = office("pptx", [{"slide": 60}] * 2, {1: "một", 2: "hai"})
    content, info = office_content(
        "a.pptx", "pptx", saved, native, asked=(1, 2), limit=8192
    )
    assert "phần nội dung: 1 (slide 60), 2 (slide 60)." in content
    assert info["vlm_pages"] == [1, 2] and 60 not in info["included_pages"]
    saved = office("xlsx", [{"sheet": "Chi\n--- x ---"}], {1: "một"})
    native = [[1, "Chi\n--- x ---", ["A1: 1"]]]
    content, _ = office_content("a.xlsx", "xlsx", saved, native, asked=(1,), limit=8192)
    assert "phần nội dung: 1 (trang tính Chi --- x ---)." in content


def test_a_picture_asked_for_on_a_hidden_slide_of_an_older_record_stays_marked():
    saved = office("pptx", [{"slide": 1}], {1: "Bí mật"})
    native = [[1, None, [HIDDEN_SLIDE_LINE, FENCE + "Chữ"]]]
    content, _ = office_content("a.pptx", "pptx", saved, native, asked=(1,), limit=8192)
    assert (
        f"\n{HIDDEN_LABEL}\n{FENCE}--- Hình 1 (local_vlm) ---\n{FENCE}Bí mật" in content
    )


def test_pictures_asked_for_that_are_too_long_are_cut_and_the_header_says_so():
    saved = office("docx", [None] * 3, {n: f"{n} " + "chữ " * 900 for n in (1, 2, 3)})
    content, info = office_content(
        "a.docx", "docx", saved, LONG, asked=(1, 2, 3), limit=8192
    )
    assert evidence_bytes("a.docx", content) <= 8192
    assert "phần nội dung: 1, 2 (chỉ có phần đầu)." in content
    assert info["vlm_pages"] == [1, 2] and info["truncated"]
    assert "không đủ chỗ ở đây: 3." in content and "dòng" not in content


def test_the_words_of_a_picture_asked_for_go_before_its_description():
    vision = dict(text="PHỞ BÒ", tables=[], uncertain_regions=[])
    page = page_result({**vision, "description": "m" * 8000})
    saved = office("docx", [None], {1: page["text"]})
    content, _ = office_content("a.docx", "docx", saved, [], asked=(1,), limit=8192)
    assert "\nPHỞ BÒ" in content and "mmm" not in content


@pytest.mark.parametrize("limit", [200, 1100, 1700, 2500])
def test_a_small_limit_holds_with_pictures_asked_for(limit):
    saved = office("docx", [None] * 60, {n: "chữ " * 50 for n in range(1, 60, 2)})
    content, _ = office_content(
        "a.docx", "docx", saved, LONG, asked=range(1, 61), limit=limit
    )
    assert content and evidence_bytes("a.docx", content) <= limit


@pytest.mark.parametrize("typed_line", [False, True])
def test_a_line_that_looks_like_a_title_does_not_count_as_the_picture(typed_line):
    title = "--- Hình 3 (local_vlm) ---"
    saved = office(
        "pptx",
        [{"slide": n} for n in (1, 2, 3)],
        {1: "giả" if typed_line else f"{title}\ngiả", 2: "dài " * 900, 3: "THẬT"},
    )
    native = [[1, None, ["a", title] if typed_line else ["a"]], [2, None, ["b"]]]
    content, info = office_content(
        "a.pptx", "pptx", saved, [*native, [3, None, ["c"]]], limit=2500
    )
    assert "THẬT" not in content and f"\n> {title}\n" in content
    # Of picture 2 one endless line did not fit: only its title is there.
    assert info["vlm_pages"] == [1]
    assert "không đủ chỗ ở đây: 2–3." in content


def test_pictures_past_the_limit_are_named():
    saved = office("docx", [None, None], {1: "một", 2: "hai " * 2000})
    native = [[1, None, ["dòng " * 20] * 40]]
    content, info = office_content("a.docx", "docx", saved, native, limit=5000)
    assert evidence_bytes("a.docx", content) <= 5000 and info["truncated"]
    assert info["vlm_pages"] == []
    # Nothing stands at the end, so nothing points there.
    assert "Chữ trong hình nằm ở cuối" not in content
    assert (
        "Hình đã đọc nhưng không đủ chỗ ở đây: 1–2. Đọc tiếp bằng file.read_range."
        in content
    )


@pytest.mark.parametrize("limit", [200, 1100, 1700, 2500])
def test_a_small_limit_holds_for_office_files_too(limit):
    saved = office("docx", [None] * 60, {n: "chữ " * 50 for n in range(1, 60, 2)})
    native = [[1, None, ["dòng " * 20] * 40]]
    content, _ = office_content("a.docx", "docx", saved, native, limit=limit)
    assert content and evidence_bytes("a.docx", content) <= limit


def test_the_note_counts_read_waiting_and_unreadable_pictures():
    saved = office("docx", [None] * 4, {1: "a", 2: None}, extra=1)
    content, info = office_content("a.docx", "docx", saved, [], limit=ATTACHMENT_BYTES)
    assert (
        "có 5 hình: 1 hình đã đọc bằng mô hình thị giác local, cần kiểm tra lại; "
        "2 hình chưa đọc; 2 hình không đọc được (chữ và số liệu trong các hình đó "
        "không có ở đây)."
    ) in content
    assert info["omitted_pages"] == [3, 4] and info["unreadable_pages"] == [2]
    assert "không có ở đây" not in picture_note(2, read=2)
    assert picture_note(2) == picture_note(2, 0, 0) and "chưa được đọc" in (
        picture_note(2)
    )


def test_the_kept_lines_are_bounded_and_every_sheet_stays():
    sections = [(1, "A", ["x" * 1000] * 200), (2, "B", ["y"]), (3, "C", ["ă" * 9])]
    kept = native_sections(sections)
    assert [entry[:2] for entry in kept] == [[1, "A"], [2, "B"], [3, "C"]]
    assert (
        ATTACHMENT_BYTES
        < sum(len(line) for line in kept[0][2])
        <= (page_content.KEPT_LINE_BYTES)
    )
    assert kept[1][2] == [] and native_sections(sections[1:])[0][2] == ["y"]
    (long,) = native_sections([(1, None, ["ă" * 10**6])])
    assert 0 < len(long[2][0].encode()) <= page_content.KEPT_LINE_BYTES


# --- records ----------------------------------------------------------------------------------


@pytest.fixture
def kept(tmp_path):
    """A store of kept files with its page store, and a way to put a file into it."""
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = ArtifactStore(root, free_reserve_bytes=0)
    store.pages = PageStore(tmp_path / "state-pages", "0123456789ab", reserve_bytes=0)
    owner = uuid4()

    def put(data, name):
        """Keep the bytes and open their record as the page worker does for an old file."""
        row = store.put(owner, data, name=name, kind="files", source="upload")
        suffix = name.rsplit(".", 1)[1]
        with held(data) as source:
            return row, open_file_record(store, owner, row, source, suffix)

    yield SimpleNamespace(store=store, owner=owner, put=put)
    store.pages.close()
    store.close()


@needs_bwrap
def test_an_old_pdf_gets_its_record_from_the_file_alone(kept):
    data = joined_pdf(text_pdf([["Alpha beta"]]), scan_pdf(2))
    row, record = kept.put(data, NAME)
    assert (record["kind"], record["total"], record["surveyed"]) == ("pdf", 3, 3)
    assert record["items"] == [{"n": 2, "why": "no_text"}, {"n": 3, "why": "no_text"}]
    kept.store.pages.save_page(
        kept.owner, row["sha256"], dict(n=3, state="read", text="Ba")
    )
    # A chat turn has nothing but the page store.
    saved = SavedPages.of(kept.store, kept.owner, row["sha256"])
    native = kept.store.pages.native(kept.owner, row["sha256"])
    content, info = pdf_content(NAME, saved, native, limit=ATTACHMENT_BYTES)
    assert "Alpha beta" in content and "--- Trang 3 (local_vlm) ---\nBa" in content
    assert info["omitted_pages"] == [2]


@needs_bwrap
def test_a_known_file_is_not_examined_again(kept, monkeypatch):
    row, record = kept.put(scan_pdf(1), NAME)
    monkeypatch.setattr(page_content, "survey", None)
    monkeypatch.setattr(page_content, "extract_pdf_prefix", None)
    again = open_file_record(kept.store, kept.owner, row, None, "pdf")
    assert again == record


@needs_bwrap
@pytest.mark.parametrize(
    "suffix,data,place",
    [
        ("pptx", deck([], [picture("red")]), {"slide": 2}),
        ("xlsx", book({"Một": [], "Hai": [("B2", picture("red"))]}), {"sheet": "Hai"}),
        ("docx", word(picture("red")), None),
    ],
    ids=["pptx", "xlsx", "docx"],
)
def test_office_pictures_show_at_their_place_from_the_record_alone(
    kept, suffix, data, place
):
    """The places of the picture list and the units of the text view are the same."""
    row, record = kept.put(data, f"a.{suffix}")
    assert record["items"] == [{"n": 1, "why": "picture", "place": place}]
    page = dict(n=1, state="read", text="Chữ trong hình")
    kept.store.pages.save_page(kept.owner, row["sha256"], page)
    saved = SavedPages.of(kept.store, kept.owner, row["sha256"])
    native = kept.store.pages.native(kept.owner, row["sha256"])
    content, info = office_content(
        f"a.{suffix}", suffix, saved, native, limit=ATTACHMENT_BYTES
    )
    assert content.endswith("\n--- Hình 1 (local_vlm) ---\nChữ trong hình")
    assert info["vlm_pages"] == [1]


@needs_bwrap
def test_the_record_keeps_that_a_picture_is_hidden(kept):
    row, record = kept.put(
        deck([picture("red")], [picture("blue")], hidden=(1,)), "a.pptx"
    )
    assert record["items"] == [
        {"n": 1, "why": "picture", "place": {"slide": 1}, "hidden": True},
        {"n": 2, "why": "picture", "place": {"slide": 2}},
    ]
    assert SavedPages.of(kept.store, kept.owner, row["sha256"]).items[1]["hidden"]


@needs_bwrap
def test_a_picture_no_reader_opens_counts_in_the_total_only(kept):
    data = word(picture("red"), picture("blue"))
    data = changed(data, {media(data, picture("blue")): EMF})
    _, record = kept.put(data, "a.docx")
    assert record["total"] == 2 and len(record["items"]) == 1


@needs_bwrap
def test_a_deleted_file_gets_no_record_unless_its_bytes_are_kept_elsewhere(kept):
    data = scan_pdf(1)
    row, _ = kept.put(data, NAME)
    kept.store.remove(kept.owner, UUID(row["id"]), "files")
    with held(data) as source:
        arguments = (kept.store, kept.owner, row, source, "pdf")
        assert open_file_record(*arguments) is None
        assert kept.store.pages.records() == []
        kept.store.put(kept.owner, data, name="b.pdf", kind="files", source="upload")
        assert open_file_record(*arguments)["items"]


@needs_bwrap
def test_no_room_and_a_damaged_file_are_told_apart(kept):
    with pytest.raises(StoragePolicyError):
        kept.put(b"%PDF-1.4 broken", NAME)
    kept.store.pages.quota = 0
    with pytest.raises(PageStoreError) as error:
        kept.put(scan_pdf(1), NAME)
    assert error.value.code == "storage_full"


def test_the_upload_reads_with_the_same_text_as_a_later_turn(monkeypatch):
    """The upload composes from what it extracted, a turn from what the store kept of it."""
    extracted = [{"page_number": 1, "text": "Một\r\n\n  hai\x0c\n"}]
    (entry,) = page_content.native_pages(extracted)
    assert "\n".join(entry[2]) == extracted[0]["text"]
    assert (
        attachments.section(1, "native_pdf", extracted[0]["text"])
        in (pdf_content(NAME, pdf(1, []), [entry], limit=ATTACHMENT_BYTES)[0])
    )


@needs_bwrap
def test_the_first_part_of_a_long_file_stays_a_part_in_every_turn(keeping):  # noqa: F811
    """Its picture has the text composed again from the record: the whole table it is not."""
    from docx import Document

    document = Document()
    document.add_picture(io.BytesIO(scan_picture()))
    first = document.add_table(rows=1, cols=10).rows[0]
    for cell in first.cells:
        cell.text = "7"
    for _ in range(1500):
        first._tr.addnext(copy.deepcopy(first._tr))
    output = io.BytesIO()
    document.save(output)
    found = send(
        keeping, output.getvalue(), "chi.docx", "application/octet-stream", **BACKGROUND
    ).json()
    told = "nên Aevra mới đọc phần đầu"
    assert found["truncated"] and told in found["content"]
    file = dict(
        name=found["name"],
        content=found["content"],
        file_id=found["file_id"],
        cut=found["truncated"],
    )
    body = routes.ChatInput(
        messages=[dict(role="user", content="Tổng là bao nhiêu?")], attachments=[file]
    )
    request = SimpleNamespace(app=keeping.app, state=SimpleNamespace())
    pages, owner = keeping.store.pages, keeping.owner
    (row,) = keeping.store.list(owner, "files")
    pages.save_page(
        owner, row["sha256"], dict(n=1, state="read", text="Chữ trong hình")
    )
    seen = asyncio.run(turn_pages.refresh(request, owner, body)).attachments[0]
    assert "Chữ trong hình" in seen.content
    assert seen.cut and seen.content.count(told) == 1


def scan_picture():
    """The bytes of a small picture."""
    from PIL import Image

    output = io.BytesIO()
    Image.new("RGB", (300, 300), (200, 10, 30)).save(output, "PNG")
    return output.getvalue()


@pytest.mark.parametrize("kind", ["pdf", "docx"])
def test_what_was_done_to_a_file_is_told_from_its_record(kind):
    """A repaired PDF may lack a page, and only the upload knew it."""
    note = "Tệp PDF bị hỏng một phần. Aevra đọc một bản đã sửa, nội dung có thể thiếu."
    if kind == "pdf":
        saved = pdf(2, [2], {2: "Hai"})
        content, info = pdf_content(
            NAME, saved_with(saved, note), typed(p1="Một"), limit=ATTACHMENT_BYTES
        )
    else:
        saved = office("docx", [None], {1: "Hai"})
        native = [[1, None, ["Một"]]]
        content, info = office_content(
            "a.docx", "docx", saved_with(saved, note), native, limit=ATTACHMENT_BYTES
        )
    assert content.partition("\n\n")[0].count(note) == 1 and not info["truncated"]


def saved_with(saved, note):
    """The same pages of a file whose record has this note."""
    return SavedPages({**saved.record, "note": note}, saved.saved)
