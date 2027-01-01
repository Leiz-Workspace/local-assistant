"""Every kind of file opens through the app's own routes, and what is kept can be read again."""

import asyncio
import io
import json
import shutil
import zipfile

import pytest
from docx import Document
from openpyxl import Workbook
from PIL import Image

from apps.harness import attachments, uploads
from src.application.services.harness_file_tools import HarnessFileTools
from tests.test_file_formats import libreoffice, windows_1258
from tests.test_harness_attachments import (
    BACKGROUND,
    BASE,
    PREFIX,
    code,
    isolated_model,  # noqa: F401
    keeping,  # noqa: F401
    lifespan_client,
    make_app,
    needs_bwrap,
    open_stores,
    send,
    upload_headers,
)

needs_office = pytest.mark.skipif(
    not (shutil.which("bwrap") and shutil.which("libreoffice")),
    reason="bubblewrap or LibreOffice is not installed",
)
WORDS = "Điều 1. Người thuê trả tiền trước ngày 5"


def workbook(rows):
    """A workbook of ten numbers a row."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Đơn hàng"
    for row in range(1, rows + 1):
        sheet.append([row * column for column in range(1, 11)])
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    """One real file of each kind by its suffix."""
    folder = tmp_path_factory.mktemp("kinds")
    document = Document()
    document.add_paragraph(WORDS)
    document.save(folder / "a.docx")
    (folder / "b.xlsx").write_bytes(workbook(3))
    found = {
        target: libreoffice(folder, folder / source, target).read_bytes()
        for source, target in (
            ("a.docx", "doc"),
            ("a.docx", "odt"),
            ("a.docx", "rtf"),
            ("a.docx", "pdf"),
            ("b.xlsx", "xls"),
        )
    }
    found["csv"] = windows_1258("Họ tên,Tiền\nLê Thị Hoà,12500\nĐỗ Văn Tuấn,900\n")
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as package:
        package.writestr("ghi chu.txt", WORDS)
        package.writestr("anh.png", b"\x89PNG")
    found["zip"] = packed.getvalue()
    pages = [Image.new("RGB", (300, 400), (200, 10 * n, 30)) for n in range(3)]
    tiff = io.BytesIO()
    pages[0].save(tiff, "TIFF", save_all=True, append_images=pages[1:])
    found["tiff"] = tiff.getvalue()
    found["xlsx"] = workbook(6000)
    return found


def in_parts(kept, name, data):
    """Send one file by /uploads and return the outcome."""
    client, headers = kept.client, kept.settings["headers"][0]
    start = client.post(
        PREFIX + "/uploads", json=dict(name=name, size=len(data)), headers=headers
    )
    assert start.status_code == 200, start.text
    path = f"{PREFIX}/uploads/{start.json()['id']}"
    assert client.post(path + "/0", content=data, headers=headers).status_code == 200
    while True:
        done = client.post(path + "/finish", headers={**headers, **BACKGROUND})
        if done.status_code != 202:
            return done


@needs_office
@pytest.mark.parametrize("way", ["old", "parts"])
def test_every_kind_opens_and_the_kept_file_opens_again(keeping, files, tmp_path, way):  # noqa: F811
    """The kept file is the converted one, the text says so, and the file tools read it."""
    keeping.app.state.uploads = uploads.open_uploads(tmp_path / "state")
    expected = {
        "doc": ("docx", "Điều 1", ".doc đã được chuyển sang .docx"),
        "odt": ("docx", "Điều 1", ".odt đã được chuyển sang .docx"),
        "rtf": ("docx", "Điều 1", ".rtf đã được chuyển sang .docx"),
        "xls": ("xlsx", "C2: 6", ".xls đã được chuyển sang .xlsx"),
        # Made by LibreOffice: it opens at a page, which the strict check refuses.
        "pdf": ("pdf", "Điều 1", None),
        "csv": ("csv", "Lê Thị Hoà,12500", "Windows-1258"),
        "zip": ("txt", "Điều 1", "Aevra đọc danh sách tệp trong tệp nén"),
        "tiff": ("pdf", None, "nhiều trang nên đã được chuyển sang PDF"),
        "xlsx": ("xlsx", "B7: 14", "đến dòng"),
    }
    tools = HarnessFileTools(keeping.store, keeping.owner)
    for suffix, (target, text, note) in expected.items():
        name = f"Tệp của tôi.{suffix}"
        if way == "parts":
            response = in_parts(keeping, name, files[suffix])
        else:
            media = "application/octet-stream"
            if suffix == "doc":
                media = "application/msword"
            response = send(keeping, files[suffix], name, media, **BACKGROUND)
        assert response.status_code == 200, (suffix, response.text)
        body = response.json()
        assert body["name"].endswith("." + target), suffix
        row = keeping.store.list(keeping.owner, "files")[0]
        assert (row["id"], row["name"]) == (body["file_id"], body["name"])
        head = body["content"].partition("\n\n")[0]
        if note is None:
            assert body["note"] is None
        else:
            # The part of a long file is the only note that is not about a new file.
            assert note in head and (body["note"] is None or body["note"] in head)
            assert body["note"], suffix
        if text is None:
            assert body["omitted_pages"] == [1, 2, 3] and body["unit"] == "page"
            continue
        assert text in body["content"], suffix
        words = text.partition(":")[0]
        assert words in tools.read_range(body["file_id"]).text, suffix
        if suffix == "xlsx":
            assert body["truncated"] and "trên 6000" in head
            found = tools.grep(body["file_id"], "không có trong tệp")
            assert "chưa được quét hết" in found.text and found.truncated
            read = tools.read_range(body["file_id"], unit="sheet", start=1, end=1)
            assert read.covered is None and "trên 6000" in read.text
            assert "trên 6000" in tools.outline(body["file_id"]).text


@needs_bwrap
def test_what_nobody_can_open_is_refused_with_its_reason(keeping):  # noqa: F811
    """A program, a locked file and a broken one leave nothing behind and say why."""
    locked = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(504)
    locked += "EncryptedPackage".encode("utf-16-le")
    for name, data, wanted in (
        ("chay.exe", b"MZ\x90\x00\x03\x00\x00\x00" * 40, "attachment_type_unsupported"),
        ("khoa.docx", locked, "file_password_needed"),
        ("hong.pdf", b"%PDF-1.4 nothing here", "file_damaged"),
        ("../x.doc", b"x", "invalid_filename"),
        ("x.doc ", b"x", "invalid_filename"),
        ("ả" * 130 + ".doc", b"x", "invalid_filename"),
    ):
        response = send(keeping, data, name, "application/octet-stream")
        assert response.status_code in (415, 422) and code(response) == wanted, name
    assert keeping.store.list(keeping.owner, "files") == []
    # Text is text whatever it is called.
    for name in ("Makefile", "phu de.srt", "x.con", "x." + "a" * 240):
        response = send(keeping, "xin chào".encode(), name, "text/x-something")
        assert response.status_code == 200, (name, response.text)
        assert "xin chào" in response.json()["content"]


@needs_bwrap
def test_a_workbook_the_check_calls_too_large_is_read_and_stays_readable(
    keeping,  # noqa: F811
):
    """A sheet of more than 32 MiB gives its first rows, at the upload and in the tools."""
    small = workbook(2)
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(small)) as source:
        with zipfile.ZipFile(output, "w", 8) as target:
            for name in source.namelist():
                data = source.read(name)
                if name == "xl/worksheets/sheet1.xml":
                    rows = "".join(
                        f'<row r="{number}">'
                        + "".join(
                            f'<c r="{letter}{number}"><v>{number}{place}</v></c>'
                            for place, letter in enumerate("ABCDEFGHIJ")
                        )
                        + "</row>"
                        for number in range(1, 125_001)
                    )
                    head, _, rest = data.decode().partition("<sheetData>")
                    data = (
                        f"{head}<sheetData>{rows}</sheetData>"
                        + rest.partition("</sheetData>")[2]
                    )
                    assert len(data) > 32 * 1024**2
                target.writestr(name, data)
    response = send(keeping, output.getvalue(), "lon.xlsx", "application/octet-stream")
    assert response.status_code == 200, response.text
    body = response.json()
    # The file itself says that it has two rows.
    assert "đến dòng 2000." in body["note"] and body["truncated"] and body["file_id"]
    tools = HarnessFileTools(keeping.store, keeping.owner)
    assert "C7: 72" in tools.read_range(body["file_id"]).text
    assert tools.grep(body["file_id"], "C9: 92").total_matches == 1


@needs_bwrap
@pytest.mark.asyncio
async def test_a_picture_gives_the_reading_slot_back_while_core_reads_it(
    auth_settings, tmp_path
):
    """Another person's file is read while CORE still looks at a photo, also when that is cancelled."""
    app, core = make_app(tmp_path)
    core.block, core.started = asyncio.Event(), asyncio.Event()
    core.reply = {"text": "x" * 400, "tables": [], "uncertain_regions": []}
    picture = io.BytesIO()
    Image.new("RGB", (300, 200), "white").save(picture, "PNG")
    async with app.router.lifespan_context(app), await lifespan_client(app) as client:
        app.state.artifact_store = store = open_stores(tmp_path)

        def photo():
            """Send the photo."""
            headers = upload_headers(auth_settings, "anh.png", "image/png")
            return asyncio.create_task(
                client.post(
                    PREFIX + "/attachments/extract",
                    content=picture.getvalue(),
                    headers=headers,
                )
            )

        first = photo()
        await core.started.wait()
        assert attachments.upload_slot(app)._value == attachments.EXTRACTIONS
        headers = upload_headers(auth_settings, "a.txt", "text/plain")
        headers.update(auth_settings["headers"][1])
        other = await client.post(
            PREFIX + "/attachments/extract", content=b"hello", headers=headers
        )
        assert other.status_code == 200 and not first.done()
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        core.block.set()
        assert (await photo()).status_code == 200
        # Given back once each time: as many places as before.
        assert attachments.upload_slot(app)._value == attachments.EXTRACTIONS
        app.state.artifact_store = None
        store.pages.close()
        store.close()


def test_the_status_names_every_kind(auth_settings, tmp_path):
    """What the page may offer to send is what the server converts or reads."""
    from src.infrastructure.file_formats import CONVERTED_SUFFIXES

    app, _ = make_app(tmp_path)
    told = attachments.capabilities("core", app)["extensions"]
    assert CONVERTED_SUFFIXES < set(told) and {"docx", "py"} < set(told)
    assert json.dumps(told) and BASE
