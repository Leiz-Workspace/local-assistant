"""Download a stored file in another format: every sheet of a workbook as CSV, the rest as PDF."""

import io
import zipfile

import pytest
from openpyxl import Workbook

from src.application.services.office_plan_contract import (
    CONVERT_PAIRS,
    OfficePlanError,
    convert_pair,
)
from src.application.services.transform_intent import convert_targets
from src.infrastructure import office_create
from src.infrastructure.office_create import OfficeWorker

pytestmark = pytest.mark.skipif(
    not office_create.ready("convert"), reason="needs bwrap and LibreOffice"
)


def workbook(*sheets, hidden=()):
    """A workbook of small sheets as an open file."""
    book = Workbook()
    book.remove(book.active)
    for name, rows in sheets:
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
        if name in hidden:
            sheet.sheet_state = "hidden"
    stream = io.BytesIO()
    book.save(stream)
    return stream.getvalue()


async def tables(tmp_path, content):
    """Convert a workbook to its sheets and return the bytes and the checks."""
    path = tmp_path / "a.xlsx"
    path.write_bytes(content)
    with path.open("rb") as stream:
        return await OfficeWorker().convert(stream, "xlsx", "sheets")


@pytest.mark.asyncio
async def test_every_sheet_becomes_a_csv_with_its_own_name(tmp_path):
    """Until 2026-12-29 a CSV held the first sheet only."""
    content, checks = await tables(
        tmp_path,
        workbook(
            ("Bán hàng", [["Ngày", "Tiền"], ["2/12", 1200000]]),
            ("Tổng hợp", [["Tổng", "=SUM('Bán hàng'!B2:B2)"], ["=1+1 là chữ", 2]]),
        ),
    )
    with zipfile.ZipFile(io.BytesIO(content)) as package:
        found = {
            name: package.read(name).decode("utf-8-sig") for name in package.namelist()
        }
    assert list(found) == ["Bán hàng.csv", "Tổng hợp.csv"]
    assert found["Bán hàng.csv"] == "Ngày,Tiền\r\n2/12,1200000\r\n"
    assert "Tổng,1200000" in found["Tổng hợp.csv"]
    assert checks["sheets"] == 2


@pytest.mark.asyncio
async def test_one_visible_sheet_stays_a_plain_csv(tmp_path):
    """A hidden sheet is not handed out, and one sheet needs no ZIP."""
    content, checks = await tables(
        tmp_path,
        workbook(("Thu", [["a", 1]]), ("Ẩn", [["mật", 2]]), hidden=("Ẩn",)),
    )
    assert content.decode("utf-8-sig") == "a,1\r\n" and checks["sheets"] == 1


def test_the_chat_tool_does_not_offer_the_download_pair():
    """/convert and the intent reader keep their own list."""
    assert convert_pair("xlsx", "sheets")
    assert ("xlsx", "sheets") not in CONVERT_PAIRS
    assert convert_targets("xlsx") == {"pdf", "csv"}
    with pytest.raises(OfficePlanError):
        convert_pair("docx", "sheets")
