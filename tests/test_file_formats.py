"""Common files the readers refuse are turned into ones they open, inside the real sandbox."""

import asyncio
import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import zipfile
from email.message import EmailMessage

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    TextStringObject,
)

from src.application.services.file_storage_policy import (
    DEFAULT_POLICY,
    StoragePolicyError,
)
from src.infrastructure import file_formats
from src.infrastructure.docx_processor import process_docx
from src.infrastructure.file_content_verifier import detect_content
from src.infrastructure.file_formats import decode_text, to_known
from src.infrastructure.file_formats_worker import needs_password
from src.infrastructure.file_verifier import verify_file
from src.infrastructure.pdf_extractor import extract_pdf_prefix
from src.infrastructure.xlsx_processor import process_xlsx

sandbox = pytest.mark.skipif(
    not shutil.which("bwrap"), reason="bubblewrap is not installed"
)
office = pytest.mark.skipif(
    not (shutil.which("bwrap") and shutil.which("libreoffice")),
    reason="bubblewrap or LibreOffice is not installed",
)
ghostscript = pytest.mark.skipif(
    not (shutil.which("bwrap") and shutil.which("gs")),
    reason="bubblewrap or Ghostscript is not installed",
)
PAGE = (
    "<html><head><meta charset='utf-8'></head><body><h1>Báo cáo quý</h1>"
    "<table><tr><td>Lê Thị Hoà</td><td>12500</td></tr></table></body></html>"
)


def convert(content, name):
    """Run one conversion and pass the result through the check of every upload."""
    known = asyncio.run(to_known(content, name))
    if known is not None:
        with opened(known.content) as source:
            verify_file(source, known.name, reading=True)
    return known


def code_of(content, name):
    """The finite code of a refused file."""
    with pytest.raises(StoragePolicyError) as caught:
        asyncio.run(to_known(content, name))
    return caught.value.code


def opened(content):
    """The bytes as an open anonymous file."""
    source = tempfile.TemporaryFile()
    source.write(content)
    source.flush()
    source.seek(0)
    return source


def libreoffice(folder, source, target):
    """Write a real file of an old format with LibreOffice."""
    subprocess.run(
        [
            "libreoffice",
            f"-env:UserInstallation={(folder / 'profile').as_uri()}",
            "--headless",
            "--convert-to",
            target,
            "--outdir",
            str(folder),
            str(source),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return source.with_suffix("." + target.partition(":")[0])


def pdf_text(content):
    """The text the strict page reader takes from a PDF."""
    with opened(content) as source:
        pages, _ = extract_pdf_prefix(
            source, max_file_bytes=DEFAULT_POLICY.max_file_bytes, text_budget=60_000
        )
    return "\n".join(page["text"] for page in pages)


def small_pdf(text="Hoa don 125", pages=1):
    """A writer with pages of Helvetica text."""
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(300, 200)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    return writer


def saved(writer):
    """The bytes of a PDF writer."""
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


# --- Office files -----------------------------------------------------------------------------


@office
def test_old_office_files_open_as_word_and_excel(tmp_path):
    page = tmp_path / "bao-cao.html"
    page.write_text(PAGE)
    text = libreoffice(tmp_path, page, "odt")
    for target in ("doc:MS Word 97", "rtf"):
        old = libreoffice(tmp_path, text, target)
        known = convert(old.read_bytes(), old.name)
        assert known.name == "bao-cao.docx" and old.suffix in known.note
        with opened(known.content) as source:
            view = process_docx(source, reading=True)
        words = " ".join(item["text"] for item in view["paragraphs"])
        assert "Báo cáo quý" in words and "Lê Thị Hoà" in words
    # Many accounting programs save a web page under the name .xls.
    known = convert(PAGE.encode(), "so-lieu.xls")
    assert known.name == "so-lieu.xlsx"
    with opened(known.content) as source:
        cells = process_xlsx(source, reading=True)["sheets"][0]["cells"]
    assert {"Lê Thị Hoà", "12500"} <= {cell["value"] for cell in cells}


def sheet_page(*cells, head="<html><meta charset='utf-8'><body>"):
    """A web page with one row, as accounting programs save it under the name .xls."""
    row = "".join(f"<td>{cell}</td>" for cell in cells)
    return f"{head}<table><tr>{row}</tr></table>"


def cells_of(content):
    """The values of the first sheet as a program reads them."""
    from openpyxl import load_workbook

    sheet = load_workbook(io.BytesIO(content)).active
    return [cell.value for row in sheet.iter_rows() for cell in row]


# Each cell as the page shows it, and the value a program must get for it.
VIETNAMESE = {
    "12.500": 12500,
    "1.250.000": 1250000,
    "1.250.000,5": 1250000.5,
    "-12.500": -12500,
    "12,5": 12.5,
    "12500": 12500,
    "0912345678": "0912345678",
    "001": "001",
    "190312345678": "190312345678",
    "05/03/2026": "05/03/2026",
    "1.10": "1.10",
    "12E3": "12E3",
    "1,250": "1,250",
}
ENGLISH = {"1,250,000.50": 1250000.5, "1,250": 1250, "12.5": 12.5, "12.500": "12.500"}


@office
@pytest.mark.parametrize(
    "cells",
    [
        VIETNAMESE,
        ENGLISH,
        {"12.500": 12500, "007": "007"},
        # Nothing says whether this is a thousand or a fraction, so it stays as it is written.
        {"12.500": "12.500", "1.1": "1.1", "1250": 1250},
    ],
)
def test_a_web_page_named_xls_keeps_its_numbers(cells):
    known = convert(sheet_page(*cells).encode(), "so quy.xls")
    assert known.name == "so quy.xlsx"
    assert cells_of(known.content) == list(cells.values())


@office
def test_a_web_page_in_another_encoding_keeps_its_numbers():
    page = sheet_page("Lê Hoà", "12.500", "0912345678", head="")
    known = convert(page.encode("utf-16"), "so quy.xls")
    assert cells_of(known.content) == ["Lê Hoà", 12500, "0912345678"]


def test_a_text_table_named_xls_stays_text():
    row = "Lê Hoà{0}0912345678{0}12.500{0}1.250.000,5{0}001{0}05/03/2026\r\n"
    for mark, codec, suffix in (("\t", "utf-16", "tsv"), (";", "utf-8", "csv")):
        text = row.format(mark)
        known = convert(text.encode(codec), "so quy.xls")
        assert (known.name, known.content.decode()) == (f"so quy.{suffix}", text)
        assert "giữ nguyên" in known.note


@office
def test_real_sheets_keep_amounts_codes_and_dates(tmp_path):
    from datetime import date, datetime

    from openpyxl import Workbook

    book, made = Workbook(), tmp_path / "a.xlsx"
    book.active.append([12500, 1250000.5, "0912345678", "001", date(2026, 3, 5)])
    book.active["E1"].number_format = "dd/mm/yyyy"
    book.save(made)
    for target in ("xls:MS Excel 97", "ods"):
        old = libreoffice(tmp_path, made, target)
        known = convert(old.read_bytes(), old.name)
        assert cells_of(known.content) == [
            *(12500, 1250000.5, "0912345678", "001"),
            datetime(2026, 3, 5),
        ]


@office
def test_the_same_file_gives_the_same_bytes(tmp_path):
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from pptx import Presentation

    page, output = tmp_path / "a.html", io.BytesIO()
    page.write_text(PAGE)
    old = libreoffice(tmp_path, libreoffice(tmp_path, page, "odt"), "doc:MS Word 97")
    Presentation().save(output)
    book, chart, made = Workbook(), BarChart(), io.BytesIO()
    book.active.append([1, 2])
    chart.add_data(Reference(book.active, min_col=1, max_col=2, min_row=1))
    book.active.add_chart(chart, "D4")
    book.save(made)
    for name, content in (
        ("a.doc", old.read_bytes()),
        # Its layouts have slide numbers, which get a random id.
        ("a.potx", output.getvalue()),
        ("a.xlsm", made.getvalue()),
        ("a.pptm", embedded_deck()),
    ):
        first, second = (convert(content, name) for _ in range(2))
        assert first == second, name


def embedded_deck():
    """A presentation that holds a workbook."""
    from openpyxl import Workbook
    from pptx import Presentation
    from pptx.util import Inches

    book, output = io.BytesIO(), io.BytesIO()
    Workbook().save(book)
    book.seek(0)
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "Kế hoạch năm"
    slide.shapes.add_ole_object(book, "Excel.Sheet.12", Inches(1), Inches(2))
    deck.save(output)
    return output.getvalue()


@office
def test_a_deck_with_an_embedded_workbook_opens_as_a_pdf():
    known = convert(embedded_deck(), "ke hoach.pptm")
    assert known.name == "ke hoach.pdf" and "đối tượng nhúng" in known.note
    assert "Kế hoạch năm" in pdf_text(known.content)


@office
def test_a_drawing_becomes_a_picture():
    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="400" height="200">'
        b'<rect width="400" height="200" fill="red"/></svg>'
    )
    known = convert(svg, "so do.svg")
    assert known.name == "so do.png"
    with Image.open(io.BytesIO(known.content)) as image:
        assert max(image.size) == 2000
        assert image.convert("RGB").getpixel((1000, 500)) == (255, 0, 0)


@office
def test_a_cancelled_conversion_stops_the_sandbox(monkeypatch):
    joined = []
    retire = file_formats.Sandbox.retire

    def watched(self, reason):
        """Note that the namespace was confirmed gone."""
        joined.append(retire(self, reason))
        return joined[-1]

    monkeypatch.setattr(file_formats.Sandbox, "retire", watched)

    async def cancelled():
        """Cancel while LibreOffice starts."""
        task = asyncio.create_task(to_known(PAGE.encode(), "a.doc"))
        await asyncio.sleep(0.4)
        task.cancel()
        started = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - started

    assert asyncio.run(cancelled()) < 5
    assert joined == [True]


@sandbox
def test_a_damaged_or_locked_office_file_says_which():
    # What Word writes for a document with a password: an old container with this stream.
    locked = file_formats.OLE_MAGIC + bytes(504)
    locked += "EncryptedPackage".encode("utf-16-le").ljust(512, b"\0")
    assert code_of(locked, "luong.docx") == "file_password_needed"
    word = bytearray(1024)
    word[:8] = file_formats.OLE_MAGIC
    word[512:514], word[523] = b"\xec\xa5", 0x13
    assert needs_password(bytes(word))
    word[523] = 0x12
    assert not needs_password(bytes(word))
    sheet = b"\x09\x08\x10\x00".ljust(20, b"\0") + b"\x2f\x00\x36\x00"
    assert needs_password(bytes(word[:512]) + sheet.ljust(512, b"\0"))
    # LibreOffice would open these as pages of odd letters.
    for name in ("a.docm", "a.xls", "a.odp"):
        assert code_of(b"MZ\x90\x00\x03\x00\x00\x00" * 40, name) == "file_damaged"


# --- Pictures ---------------------------------------------------------------------------------


@sandbox
@pytest.mark.parametrize(
    ("suffix", "fmt"),
    [("ico", "ICO"), ("tga", "TGA"), ("ppm", "PPM"), ("pcx", "PCX"), ("dds", "DDS")],
)
def test_a_rare_picture_becomes_a_png(suffix, fmt):
    output = io.BytesIO()
    Image.new("RGB", (64, 64), (10, 200, 30)).save(output, fmt)
    known = convert(output.getvalue(), f"hinh.{suffix}")
    assert known.name == "hinh.png"
    with Image.open(io.BytesIO(known.content)) as image:
        assert image.convert("RGB").getpixel((20, 20)) == (10, 200, 30)


@sandbox
def test_a_tiff_of_several_pages_becomes_a_pdf_and_one_picture_stays():
    frames = [Image.new("1", (800, 1000), shade) for shade in (0, 1, 1)]
    output = io.BytesIO()
    frames[0].save(output, "TIFF", save_all=True, append_images=frames[1:])
    known = convert(output.getvalue(), "fax.tif")
    assert known.name == "fax.pdf"
    assert len(PdfReader(io.BytesIO(known.content), strict=True).pages) == 3
    output = io.BytesIO()
    frames[0].save(output, "TIFF")
    assert convert(output.getvalue(), "fax.tif") is None


# --- PDF --------------------------------------------------------------------------------------


@sandbox
def test_pdfs_with_actions_and_attachments_open_and_carry_none_of_them():
    writer = small_pdf()
    writer.add_attachment("hoadon.xml", b"<HDon/>")
    writer.add_js("app.alert('x')")
    writer._root_object[NameObject("/OpenAction")] = ArrayObject(
        [writer.pages[0].indirect_reference, NameObject("/Fit")]
    )
    content = saved(writer)
    with opened(content) as source, pytest.raises(StoragePolicyError):
        detect_content(source, "pdf", DEFAULT_POLICY)
    with opened(content) as source:
        assert detect_content(source, "pdf", DEFAULT_POLICY, reading=True)
    known = convert(content, "hoadon.pdf")
    assert known.name == "hoadon.pdf" and "đính kèm" in known.note
    assert "Hoa don 125" in pdf_text(known.content)
    assert b"alert" not in known.content and b"HDon" not in known.content
    assert convert(known.content, "hoadon.pdf") is None


@ghostscript
def test_a_pdf_that_only_forbids_changes_opens_and_a_password_is_named(tmp_path):
    for user, revision in (("", 3), ("mo", 3)):
        locked = tmp_path / f"{user or 'none'}.pdf"
        # AppArmor lets Ghostscript write under /tmp and nowhere near the files of CI.
        made = subprocess.run(
            ["gs", "-q", "-dBATCH", "-dNOPAUSE", "-sDEVICE=pdfwrite"]
            + ["-sOwnerPassword=chu", f"-sUserPassword={user}"]
            + [f"-dEncryptionR={revision}", "-dKeyLength=128", "-sOutputFile=-", "-"],
            input=saved(small_pdf()),
            stdout=subprocess.PIPE,
            env={**os.environ, "TMPDIR": "/tmp"},
            check=True,
        )
        locked.write_bytes(made.stdout)
        if user:
            assert code_of(locked.read_bytes(), "a.pdf") == "file_password_needed"
            with opened(locked.read_bytes()) as source:
                with pytest.raises(StoragePolicyError) as caught:
                    detect_content(source, "pdf", DEFAULT_POLICY, reading=True)
            assert caught.value.code == "file_password_needed"
        else:
            known = convert(locked.read_bytes(), "a.pdf")
            assert "Hoa don 125" in pdf_text(known.content)


def openssl(cipher, key, data, iv=None):
    """Encrypt whole blocks with the openssl program; pypdf has no AES here."""
    command = ["openssl", "enc", f"-{cipher}", "-e", "-nopad", "-K", key.hex()]
    command += ["-iv", iv.hex()] if iv else []
    return subprocess.run(command, input=data, check=True, capture_output=True).stdout


class Aes:
    """The stream cipher of an AES-encrypted PDF."""

    def __init__(self, key):
        """Keep the key."""
        self.key = key

    def encrypt(self, data):
        """A new vector, then the padded data."""
        fill = 16 - len(data) % 16
        iv, name = os.urandom(16), f"aes-{len(self.key) * 8}-cbc"
        return iv + openssl(name, self.key, data + bytes([fill]) * fill, iv)


@ghostscript
@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl is not installed")
@pytest.mark.parametrize("algorithm", ["AES-128", "AES-256"])
def test_an_aes_pdf_opens_unless_it_needs_a_password(monkeypatch, algorithm):
    from pypdf import _encryption

    monkeypatch.setattr(_encryption, "CryptAES", Aes)
    monkeypatch.setattr(
        _encryption,
        "aes_cbc_encrypt",
        lambda key, iv, data: openssl(f"aes-{len(key) * 8}-cbc", key, data, iv),
    )
    monkeypatch.setattr(
        _encryption,
        "aes_ecb_encrypt",
        lambda key, data: openssl(f"aes-{len(key) * 8}-ecb", key, data),
    )
    made = {}
    for user in ("", "mo"):
        writer = small_pdf()
        writer.encrypt(user, "chu", algorithm=algorithm)
        made[user] = saved(writer)
    monkeypatch.undo()
    with opened(made[""]) as source:
        assert detect_content(source, "pdf", DEFAULT_POLICY, reading=True)
    assert "Hoa don 125" in pdf_text(convert(made[""], "a.pdf").content)
    assert code_of(made["mo"], "a.pdf") == "file_password_needed"


@ghostscript
def test_a_slightly_damaged_pdf_is_repaired_and_a_broken_one_refused():
    content = saved(small_pdf(pages=3))
    known = convert(content[: content.rindex(b"xref")], "quet.pdf")
    assert "đã sửa" in known.note
    assert pdf_text(known.content).count("Hoa don 125") == 3
    assert code_of(b"%PDF-1.4\n" + bytes(4000), "quet.pdf") == "file_damaged"


@ghostscript
def test_the_answers_in_a_pdf_form_are_read():
    writer = small_pdf()
    look = DecodedStreamObject()
    look.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): ArrayObject(NumberObject(n) for n in (0, 0, 200, 20)),
            NameObject("/Resources"): writer.pages[0]["/Resources"],
        }
    )
    look.set_data(b"/Tx BMC BT /F1 12 Tf 2 5 Td (MST 0101243150) Tj ET EMC")
    field = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Widget"),
            NameObject("/FT"): NameObject("/Tx"),
            NameObject("/T"): TextStringObject("mst"),
            NameObject("/V"): TextStringObject("MST 0101243150"),
            NameObject("/F"): NumberObject(4),
            NameObject("/Rect"): ArrayObject(
                NumberObject(n) for n in (20, 40, 220, 60)
            ),
            NameObject("/AP"): DictionaryObject(
                {NameObject("/N"): writer._add_object(look)}
            ),
        }
    )
    reference = writer._add_object(field)
    writer.pages[0][NameObject("/Annots")] = ArrayObject([reference])
    writer._root_object[NameObject("/AcroForm")] = DictionaryObject(
        {NameObject("/Fields"): ArrayObject([reference])}
    )
    known = convert(saved(writer), "to-khai.pdf")
    text = pdf_text(known.content)
    assert "0101243150" in text and "Hoa don 125" in text


@ghostscript
def test_real_pdfs_of_this_machine_open():
    found = [
        path
        for path in (
            "/usr/share/doc/shared-mime-info/shared-mime-info-spec.pdf",
            *sorted(
                os.path.join(folder, name)
                for folder, _, names in os.walk("/usr/share/doc")
                for name in names
                if name.endswith(".pdf")
            )[:12],
        )
        if os.path.isfile(path) and os.path.getsize(path) < 4 * 1024**2
    ][:5]
    if not found:
        pytest.skip("no PDF under /usr/share/doc")
    for path in found:
        with open(path, "rb") as source:
            content = source.read()
        known = convert(content, "a.pdf")
        pdf_text(known.content if known else content)


# --- Text -------------------------------------------------------------------------------------

SENTENCE = "Cộng hoà xã hội chủ nghĩa Việt Nam; Độc lập, Tự do, Hạnh phúc; số tiền: 1.250.000 đồng"


def windows_1258(text):
    """Encode the way Vietnamese Windows does: letters with their hat, then the tone."""
    import unicodedata

    output = b""
    for letter in text:
        try:
            output += letter.encode("cp1258")
        except UnicodeEncodeError:
            parts = unicodedata.normalize("NFD", letter)
            tones = [c for c in parts if c in "\u0300\u0301\u0303\u0309\u0323"]
            base = unicodedata.normalize(
                "NFC", "".join(c for c in parts if c not in tones)
            )
            output += (base + "".join(tones)).encode("cp1258")
    return output


def tcvn3(text):
    """Encode with the ABC table; a capital with a tone has no byte of its own there."""
    back = {letter: byte for byte, letter in file_formats.TCVN3.items()}
    return bytes(back.get(c) or back.get(c.lower()) or ord(c) for c in text)


@pytest.mark.parametrize(
    ("raw", "text", "named"),
    [
        (SENTENCE.encode("utf-16"), SENTENCE, "UTF-16"),
        (SENTENCE.encode("utf-16-le"), SENTENCE, "UTF-16"),
        (windows_1258(SENTENCE), SENTENCE, "Windows-1258"),
        (tcvn3(SENTENCE.lower()), SENTENCE.lower(), "TCVN3"),
        ("Müller, über 20 € für café".encode("cp1252"), None, "Windows-1252"),
    ],
)
def test_older_encodings_are_read_and_named(raw, text, named):
    found, note = decode_text(raw)
    assert found == (text or "Müller, über 20 € für café")
    assert named in note
    known = asyncio.run(to_known(raw, "so lieu.csv"))
    assert (known.content.decode("utf-8"), known.name) == (found, "so lieu.csv")


def test_utf8_is_never_changed():
    decomposed = "Thuế đất\u0301".encode()
    for raw in (SENTENCE.encode(), decomposed, b"\xef\xbb\xbfa,b\n", b"plain"):
        assert asyncio.run(to_known(raw, "a.csv")) is None
        known = asyncio.run(to_known(raw, "phu de.srt"))
        assert known.content == raw and known.name == "phu de.srt.txt"
    # One broken byte in long UTF-8 text does not make it another encoding.
    text, note = decode_text(SENTENCE.encode() + b"\xe1" + SENTENCE.encode())
    assert text.count(SENTENCE) == 2 and "UTF-8" in note


@sandbox
def test_any_text_passes_the_check_and_a_binary_file_does_not():
    for name, raw, given in (
        ("README", b"Xin chao", "README.txt"),
        ("a.xhtml", b"<html><p>x</p></html>", "a.xhtml.html"),
        ("mau.ans", b"\x1b[31mloi\x1b[0m", "mau.ans.log"),
        ("ghi chu.txt", b"trang 1\x0ctrang 2", "ghi chu.txt.log"),
    ):
        known = convert(raw, name)
        assert (known.name, known.content) == (given, raw)
    assert code_of(b"\x7fELF" + bytes(range(256)), "app.bin") == "unsupported_file_type"
    assert code_of(b"", "a.txt") == "file_damaged"


def test_the_mark_dos_programs_end_a_text_with_is_no_binary_file():
    table = "họ tên;số tiền\r\nlê thị hoà;1.250.000\r\n"
    for raw in (tcvn3(table), table.encode()):
        known = convert(raw + b"\x1a", "dos.csv")
        assert (known.name, known.content.decode()) == ("dos.csv", table)
    assert code_of(b"\x1a", "a.txt") == "file_damaged"


# --- Containers -------------------------------------------------------------------------------


def zipped(members):
    """A ZIP of the named texts or bytes."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as package:
        for name, body in members:
            package.writestr(name, body)
    return output.getvalue()


@sandbox
def test_a_zip_is_listed_and_its_texts_are_read_within_bounds():
    known = convert(
        zipped(
            [
                ("thư mục/ghi chú.txt", "Giá thuê 5 triệu"),
                ("cu.csv", windows_1258(SENTENCE)),
                ("anh.png", b"\x89PNG\r\n\x1a\n" + bytes(50)),
                ("bom.txt", b"a" * (60 * 1024**2)),
            ]
        ),
        "ho so.zip",
    )
    text = known.content.decode()
    assert known.name == "ho so.zip.txt" and "phần đầu" in known.note
    assert "có 4 tệp" in text and "anh.png (58 byte)" in text
    assert "Giá thuê 5 triệu" in text and SENTENCE in text
    assert len(known.content) < 400 * 1024


@sandbox
def test_colours_and_control_characters_inside_do_not_refuse_the_file():
    shown = ["\x1b[1mloss\x1b[0m: 0.5\x08\x0c\n"]
    cell = {"cell_type": "code", "source": "fit()", "outputs": [{"text": shown}]}
    files = {
        "a.ipynb": json.dumps({"cells": [cell]}).encode(),
        "a.zip": zipped([("run.log", shown[0]), ("a.c", "int a;\x0c\n")]),
    }
    for name, content in files.items():
        assert "loss: 0.5\n" in convert(content, name).content.decode()


@sandbox
def test_books_mails_and_notebooks_give_their_text():
    book = zipped(
        [
            (
                "META-INF/container.xml",
                '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                '<rootfiles><rootfile full-path="OEBPS/b.opf"/></rootfiles></container>',
            ),
            (
                "OEBPS/b.opf",
                '<package xmlns="http://www.idpf.org/2007/opf"><manifest>'
                '<item id="b" href="hai.xhtml"/><item id="a" href="m%E1%BB%99t.xhtml"/>'
                '</manifest><spine><itemref idref="a"/><itemref idref="b"/></spine></package>',
            ),
            ("OEBPS/hai.xhtml", "<html><body><p>Chương hai</p></body></html>"),
            (
                "OEBPS/một.xhtml",
                "<html><head><title>x</title></head><body><p>Chương <b>một</b></p></body></html>",
            ),
        ]
    )
    text = convert(book, "sach.epub").content.decode()
    assert text.index("Chương một") < text.index("Chương hai")
    letter = EmailMessage()
    letter["From"], letter["Subject"] = "lan@example.com", "Họp thứ Hai"
    letter.set_content("<p>Mời họp lúc 9 giờ</p><script>x()</script>", subtype="html")
    letter.add_attachment(
        b"x", maintype="application", subtype="pdf", filename="lich.pdf"
    )
    text = convert(letter.as_bytes(), "thu.eml").content.decode()
    assert "Tiêu đề: Họp thứ Hai" in text and "Mời họp lúc 9 giờ" in text
    assert "- lich.pdf" in text and "x()" not in text
    cells = [
        {"cell_type": "markdown", "source": ["# Kết quả"]},
        {
            "cell_type": "code",
            "source": "print(1+1)",
            "outputs": [{"output_type": "stream", "text": ["2\n"]}],
        },
    ]
    text = convert(json.dumps({"cells": cells}).encode(), "a.ipynb").content.decode()
    assert "# Kết quả" in text and "print(1+1)" in text and "[Kết quả ô 2]\n2" in text
    assert code_of(b"PK\x03\x04 broken", "sach.epub") == "file_damaged"


def test_a_failing_sandbox_is_not_blamed_on_the_file(monkeypatch):
    monkeypatch.setattr(file_formats, "format_command", lambda _: ["/none/bwrap"])
    assert code_of(b"x", "a.doc") == "extraction_unavailable"
