"""The text of a file's newest edited copy stands for the file in later messages (ADR-252 §2.1)."""

import asyncio
import datetime
import importlib.util
import io
import re
import zipfile
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import openpyxl
import pytest

from apps.harness import attachments, code_tool, context_routes, edit_plan_tool, routes
from src.application.services import earlier_files as files_block
from src.application.services.code_intent import CodeInput
from src.application.services.created_files import newest_versions
from src.application.services.tool_registry import ToolRegistry
from tests.test_agent_file_code import store, upload  # noqa: F401
from tests.test_earlier_files import body
from tests.test_file_turn_faults import request_with

OLD = "ma,tien\nA,10\nB,20\n"
NEW = "ma,tien\nA,15\nB,20\nC,30\n"


@pytest.fixture(autouse=True)
def nothing_remembered(monkeypatch):
    monkeypatch.setattr(attachments, "COPY_TEXTS", {})


def copied(held, owner, name, content, source=None):
    """An edited copy as ``file.edit_plan`` stores it; without ``source`` an older record."""
    edited_from = UUID(source["id"]) if source else None
    return held.put(
        owner,
        content,
        name=name,
        tool="code.run",
        run_id=uuid4(),
        edited_from=edited_from,
    )


def chat_of(rows, copies, said="Tổng bây giờ là bao nhiêu?"):
    """A later message about files, (row, text) each, with these created files."""
    return body(
        said,
        earlier_files=[
            {"name": row["name"], "content": text, "file_id": row["id"]}
            for row, text in rows
        ],
        conversation_artifact_ids=[row["id"] for row in copies],
    )


def ready(held, owner, chat):
    """The files of the block once the host completed the request."""
    asyncio.run(routes.ready_files(request_with(held), owner, chat))
    (block,) = routes.turn_evidence(chat)
    return block.decode(), files_block.parse(block)


def test_the_copy_stands_for_the_file(store):  # noqa: F811
    """excel-7: 7.165.000 was right, and 2.500.000 was added once more to it."""
    owner = uuid4()
    first = upload(store, owner, "chi.csv", OLD.encode())
    older = copied(store, owner, "chi - bản sửa.csv", b"ma,tien\nA,15\nB,20\n")
    newest = copied(store, owner, "chi - bản sửa 2.csv", NEW.encode())
    text, (item,) = ready(store, owner, chat_of([(first, OLD)], [older, newest]))
    assert "C,30" in text and "A,10" not in text and item.whole
    assert files_block.label_name(item.label) == "chi - bản sửa 2.csv"
    assert files_block.label_id(item.label) == newest["id"]
    # The original is named once with its id, for a question about what changed.
    assert text.count(first["id"]) == 1 and "edited version of" in text
    assert "newer edited copy" not in text and older["id"] not in text
    assert "3 dòng dữ liệu" in text and "tổng 65" in text


def test_the_text_of_an_edited_workbook_is_read(store):  # noqa: F811
    owner, book = uuid4(), openpyxl.Workbook()
    book.active.append(["Bảo vệ", 2500000])
    data = io.BytesIO()
    book.save(data)
    first = upload(store, owner, "chi.xlsx")
    copy = copied(store, owner, "chi - bản sửa.xlsx", data.getvalue())
    text, _ = ready(store, owner, chat_of([(first, "A1: Điện")], [copy]))
    assert "A1: Bảo vệ | B1: 2500000" in text and "Điện" not in text


def test_a_copy_is_read_once_for_its_owner(store, monkeypatch):  # noqa: F811
    owner, reads, real = uuid4(), [], attachments.stored_text

    async def counted(*args):
        reads.append(args)
        await asyncio.sleep(0)
        return await real(*args)

    monkeypatch.setattr(attachments, "stored_text", counted)
    first = upload(store, owner, "chi.csv", OLD.encode())
    copy = copied(store, owner, "chi - bản sửa.csv", NEW.encode())
    chats = [chat_of([(first, OLD)], [copy]) for _ in range(3)]

    async def together():
        """The context meter and the message at one time, then the next message."""
        request = request_with(store)
        await asyncio.gather(
            *(routes.ready_files(request, owner, chat) for chat in chats[:2])
        )
        await routes.ready_files(request, owner, chats[2])

    asyncio.run(together())
    assert len(reads) == 1
    assert all("C,30" in routes.turn_evidence(chat)[0].decode() for chat in chats)
    # Another owner neither finds the copy nor what was remembered of it.
    other = chat_of([(first, OLD)], [copy])
    assert "C,30" not in ready(store, uuid4(), other)[0]


def test_todays_note_stays_when_the_copy_can_not_be_read(store):  # noqa: F811
    owner = uuid4()
    first = upload(store, owner, "chi.xlsx")
    copy = copied(store, owner, "chi - bản sửa.xlsx", b"no workbook")
    text, (item,) = ready(store, owner, chat_of([(first, "A1: Điện")], [copy]))
    assert "newer edited copy" in text and copy["id"] in text and "A1: Điện" in text
    assert files_block.label_id(item.label) == first["id"]
    assert not attachments.COPY_TEXTS


def test_a_busy_extraction_leaves_the_note(store, monkeypatch):  # noqa: F811
    monkeypatch.setattr(attachments, "SLOT_SECONDS", 0.01)
    owner = uuid4()
    first = upload(store, owner, "chi.csv", OLD.encode())
    copy = copied(store, owner, "chi - bản sửa.csv", NEW.encode())
    chat, request = chat_of([(first, OLD)], [copy]), request_with(store)

    async def busy():
        slot = attachments.upload_slot(request.app)
        async with slot:
            await routes.ready_files(request, owner, chat)
        assert not slot.locked()

    asyncio.run(busy())
    assert b"newer edited copy" in routes.turn_evidence(chat)[0]


def test_an_older_upload_of_the_name_keeps_its_own_text(store):  # noqa: F811
    owner = uuid4()
    rows = [upload(store, owner, "chi.csv", text) for text in (b"a,1\n", b"b,2\n")]
    copy = copied(store, owner, "chi - bản sửa.csv", NEW.encode())
    chat = chat_of([(rows[1], "b,2"), (rows[0], "a,1")], [copy])
    text, (new, old) = ready(store, owner, chat)
    assert text.count("C,30") == 1 and "C,30" in new.text and "a,1" in old.text
    assert "says now" in new.label and "sent another one" not in new.label
    # The copy was made from the later one, so it is no newer version of this one.
    assert "edited" not in old.label and "sent another one" in old.label


# --- which file a copy was made from ---------------------------------------------------------------


@pytest.mark.parametrize("recorded", [True, False])
def test_accents_tell_two_files_apart(store, recorded):  # noqa: F811
    """The user asked about "Hà" and got the figures of "Hạ" as the content of her file."""
    owner = uuid4()
    low = upload(store, owner, "luong Hạ.csv", b"thang,tien\n1,10\n")
    other = upload(store, owner, "luong Hà.csv", b"thang,tien\n1,777\n")
    said = "Tính tổng tiền của Hà"
    fields = dict(conversation_file_ids=[other["id"], low["id"]])
    listed = routes.turn_code_inputs(request_with(store), owner, body(said, **fields))
    assert [item.name for item in listed] == ["luong Hà.csv", "luong Hạ.csv"]
    source = low if recorded else None
    copy = copied(store, owner, "luong Hạ - bản sửa.csv", b"thang,tien\n1,15\n", source)
    rows = [(other, "thang,tien\n1,777\n"), (low, "thang,tien\n1,10\n")]
    text, (first, second) = ready(store, owner, chat_of(rows, [copy], said))
    assert "1,777" in first.text and "edited" not in first.label
    assert "1,15" in second.text and "1,10\n" not in text
    fields["conversation_artifact_ids"] = [copy["id"]]
    listed = routes.turn_code_inputs(request_with(store), owner, body(said, **fields))
    assert {item.name for item in listed} == {"luong Hà.csv", "luong Hạ - bản sửa.csv"}


def test_a_copy_belongs_to_the_file_it_was_made_from(store):  # noqa: F811
    """Two files with one name: the text of the other one was gone from the block."""
    owner = uuid4()
    north = upload(store, owner, "data.csv", b"ma,tien\nHN,10\n")
    south = upload(store, owner, "data.csv", b"ma,tien\nHCM,999\n")
    copy = copied(store, owner, "data - bản sửa.csv", b"ma,tien\nHN,15\n", north)
    rows = [(south, "ma,tien\nHCM,999\n"), (north, "ma,tien\nHN,10\n")]
    text, (first, second) = ready(store, owner, chat_of(rows, [copy]))
    assert "HCM,999" in first.text and "HN,15" in second.text and "HN,10" not in text
    chat = body(
        "Tính tổng",
        conversation_file_ids=[south["id"], north["id"]],
        conversation_artifact_ids=[copy["id"]],
    )
    listed = routes.turn_code_inputs(request_with(store), owner, chat)
    assert {str(item.file_id) for item in listed} == {copy["id"], south["id"]}
    # The next edit of the file starts from its copy, whatever the copy is called.
    third = copied(store, owner, "data-2 - bản sửa 2.csv", b"ma,tien\nHN,20\n", copy)
    assert store.get(owner, UUID(third["id"]))["edited_from"] == north["id"]
    text, _ = ready(store, owner, chat_of(rows, [copy, third]))
    assert "HN,20" in text and "HCM,999" in text and "HN,15" not in text


def test_the_versions_of_one_file_give_way_to_the_newest():
    first, second = (1, "files", "a.csv"), (3, "files", "a.csv")
    copy = (2, "artifacts", "a - bản sửa.csv", 1)
    assert newest_versions([second, copy, first], "Tính tổng") == [second]
    copy = (4, "artifacts", "a - bản sửa.csv", 3)
    assert newest_versions([copy, second, first], "Tính tổng") == [copy]
    # What it was made from is not here: it says nothing of another file with the name.
    copy = (4, "artifacts", "a - bản sửa.csv", 9)
    assert newest_versions([copy, second], "Tính tổng") == [copy, second]


@pytest.mark.parametrize(
    ("program", "place"),
    [("b - bản sửa.docx", 1), ("moi.docx", None), ("moi.xlsx", 2), ("x.pptx", None)],
)
def test_a_program_names_the_file_it_changed(program, place):
    inputs = [
        CodeInput(name, name, 1, uuid4()) for name in ("a.docx", "b.docx", "c.xlsx")
    ]
    expected = None if place is None else inputs[place].file_id
    assert code_tool.edited_input(program, inputs) == expected


# --- the same file sent once more ------------------------------------------------------------------


@pytest.mark.parametrize("recorded", [True, False])
def test_the_original_sent_again_counts_as_the_newest(store, recorded):  # noqa: F811
    """The user dropped an edit by sending the original, and later answers still used it."""
    owner = uuid4()

    def send():
        """Attach the same bytes."""
        source = io.BytesIO(OLD.encode())
        return attachments.keep_upload(store, owner, source, "chi.csv", "csv")

    kept = send()
    assert send() == kept
    first = store.get(owner, UUID(kept), "files")
    copy = copied(
        store, owner, "chi - bản sửa.csv", NEW.encode(), first if recorded else None
    )
    again = send()
    assert again != kept and send() == again
    chat = chat_of([(store.get(owner, UUID(again), "files"), OLD)], [copy])
    text, _ = ready(store, owner, chat)
    assert "A,10" in text and "tổng 30" in text and "C,30" not in text
    chat = body(
        "Tính tổng",
        conversation_file_ids=[again, kept],
        conversation_artifact_ids=[copy["id"]],
    )
    listed = routes.turn_code_inputs(request_with(store), owner, chat)
    assert [str(item.file_id) for item in listed] == [again]


def test_an_older_version_sent_again_is_the_newest(store):  # noqa: F811
    owner = uuid4()

    def send(text):
        """Attach a version of one file."""
        source = io.BytesIO(text.encode())
        return attachments.keep_upload(store, owner, source, "chi.csv", "csv")

    first, second, again = send(OLD), send(NEW), send(OLD)
    assert len({first, second, again}) == 3 and send(OLD) == again
    chat = body("Tính tổng", conversation_file_ids=[again, second, first])
    listed = routes.turn_code_inputs(request_with(store), owner, chat)
    assert [str(item.file_id) for item in listed] == [again]


@pytest.mark.parametrize("attached", [False, True])
def test_the_copy_of_an_older_upload_is_not_what_the_file_says_now(
    store,  # noqa: F811
    attached,
):
    owner = uuid4()
    first = upload(store, owner, "chi.csv", OLD.encode())
    copy = copied(store, owner, "chi - bản sửa.csv", NEW.encode(), first)
    later = upload(store, owner, "chi.csv", b"ma,tien\nZ,1\n")
    row = {"name": "chi.csv", "content": "ma,tien\nZ,1\n", "file_id": later["id"]}
    chat = chat_of([(first, OLD)], [copy]).model_dump()
    chat["attachments" if attached else "earlier_files"].insert(0, row)
    asyncio.run(
        routes.ready_files(
            request_with(store), owner, chat := routes.ChatInput.model_validate(chat)
        )
    )
    *_, old = files_block.parse(routes.turn_evidence(chat)[-1])
    assert "C,30" in old.text and "edited version of" in old.label
    assert "says now" not in old.label and "sent another one" in old.label
    assert files_block.label_id(old.label) == copy["id"]


# --- formulas of a copy ----------------------------------------------------------------------------


def saved_by_excel():
    """A workbook with results beside its formulas, as Excel saves it."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Chi"
    for row in (
        ["Khoản", "Tiền", "Tỷ lệ", "Mức"],
        ["Điện", 1850000, "=B2/B$4", '=IF(B2>1000000,"cao","thấp")'],
        ["Nước", 420000, "=B3/B$4", '=IF(B3>1000000,"cao","thấp")'],
        ["Tổng", "=SUM(B2:B3)", "=SUM(C2:C3)"],
        ["Hạn", datetime.date(2026, 12, 1), "=B5+30", "=TODAY()", "=D5+1"],
        ["Tra", "=VLOOKUP(A2,A2:B3,2)"],
    ):
        sheet.append(row)
    for cell in ("C2", "C3", "C4"):
        sheet[cell].number_format = "0.0%"
    for cell in ("C5", "D5", "E5"):
        sheet[cell].number_format = "yyyy-mm-dd"
    data, out = io.BytesIO(), io.BytesIO()
    book.save(data)
    with zipfile.ZipFile(data) as old, zipfile.ZipFile(out, "w") as new:
        for name in old.namelist():
            part = old.read(name)
            if name.endswith("sheet1.xml"):
                pattern = rb"(<f>SUM\(B2:B3\)</f>)<v\s*/?>(</v>)?"
                part = re.sub(pattern, rb"\1<v>2270000</v>", part)
                assert b"<v>2270000</v>" in part
            new.writestr(name, part)
    return out.getvalue()


def test_the_results_of_an_edited_workbook_are_told(
    store,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    """One renamed label, and no formula of the sheet had a result any more."""
    path = Path(edit_plan_tool.LIBRARY) / "aevra_office.py"
    spec = importlib.util.spec_from_file_location("aevra_office_saving", path)
    library = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(library)
    monkeypatch.chdir(tmp_path)
    Path("chi.xlsx").write_bytes(saved_by_excel())
    book = library.load("chi.xlsx")
    book["Chi"]["A2"].value = "Điện lực"
    data = Path(library.save(book)).read_bytes()
    owner = uuid4()
    first = upload(store, owner, "chi.xlsx", saved_by_excel())
    copy = copied(store, owner, "chi - bản sửa.xlsx", data, first)
    text, _ = ready(store, owner, chat_of([(first, "cũ")], [copy]))
    assert "A2: Điện lực" in text
    assert "B4: =SUM(B2:B3) (Aevra tính: 2270000)" in text
    assert "C2: =B2/B$4 (Aevra tính: 81,5%)" in text
    assert "(Aevra tính: thấp)" in text and "(Aevra tính: 2026-12-31 (thứ Năm))" in text
    assert "giá trị in kèm do Aevra tính" in text and "giá trị lưu:" not in text
    # The text is remembered, so nothing may rest on today; an unknown function has no result.
    for bare in ("=TODAY()", "=D5+1", "=VLOOKUP(A2,A2:B3,2)"):
        assert bare in text and f"{bare} (" not in text


def test_a_workbook_too_large_to_work_out_keeps_its_formulas(monkeypatch):
    monkeypatch.setattr(edit_plan_tool, "COPY_CELLS", 10)
    book = openpyxl.Workbook()
    book.active.append([1, "=A1+1"])
    large = book.create_sheet("Lớn")
    large["F9"] = "=1+1"
    small = book.create_sheet("Nhỏ")
    small.append(["='Lớn'!F9+1", "=Sheet!B1+1"])
    data = io.BytesIO()
    book.save(data)
    found = edit_plan_tool.copy_results(data)
    assert found == {"Sheet": {"B1": "2"}, "Nhỏ": {"B1": "3"}}


def test_a_long_copy_is_cut_as_any_file(store):  # noqa: F811
    owner = uuid4()
    first = upload(store, owner, "so.txt", b"x")
    small = upload(store, owner, "nho.txt", b"y")
    long = "".join(f"dòng {n}\n" for n in range(30000))
    copy = copied(store, owner, "so - bản sửa.txt", long.encode())
    chat = chat_of([(first, "x"), (small, "ghi chú nhỏ")], [copy])
    text, (item, other) = ready(store, owner, chat)
    assert len(text.encode()) <= routes.EARLIER_FILES_BYTES + 4096
    assert not item.whole and "dòng 500\n" in item.text and other.whole
    # The file is told by its own name; a search of the copy answers for the whole of it.
    (row,) = routes.unread_earlier(
        body("so.txt ghi gì?", earlier_files=chat.model_dump()["earlier_files"]),
        ["part", "all"],
    )
    assert row["named"]
    agent = SimpleNamespace(searched_files={copy["id"]}, opened_files={copy["id"]})
    assert routes.unread_earlier(chat, ["part", "all"], agent) == []
    # The upload may be gone while its copy is kept: nothing has to be attached again.
    chat.earlier_files[0]._kept = False
    chat.earlier_files[0].name = "tong bay gio.txt"
    assert routes.unread_earlier(chat, ["part", "all"])[0]["kept"] is True


def test_the_line_over_several_tables_uses_the_copy(store):  # noqa: F811
    owner = uuid4()
    rows = [upload(store, owner, f"t{n}.csv", f"{OLD}#{n}".encode()) for n in (1, 2)]
    copy = copied(store, owner, "t1 - bản sửa.csv", NEW.encode())
    text, _ = ready(store, owner, chat_of([(row, OLD) for row in rows], [copy]))
    assert "cao nhất “t1 - bản sửa.csv” (65)" in text and "tổng các tệp 95" in text


def test_the_context_meter_counts_the_copy(store):  # noqa: F811
    owner, seen = uuid4(), []
    first = upload(store, owner, "chi.csv", OLD.encode())
    copy = copied(store, owner, "chi - bản sửa.csv", NEW.encode())
    chat = chat_of([(first, OLD)], [copy])
    draft = context_routes.UsageInput(**chat.model_dump())

    async def usage(messages, **options):
        seen.extend(options["evidence"])
        return {}, 1

    service = SimpleNamespace(inference=SimpleNamespace(usage=usage), profile="core")
    request = request_with(store)
    asyncio.run(context_routes.account(draft, owner, service, request))
    assert b"C,30" in seen[0] and b"A,10" not in seen[0]


@pytest.mark.parametrize("said", ["Tóm tắt luong.csv", "Tóm tắt luong - bản sửa.csv"])
def test_a_request_may_name_the_file_or_its_copy(store, said):  # noqa: F811
    owner = uuid4()
    first = upload(store, owner, "luong.csv", OLD.encode())
    copy = copied(store, owner, "luong - bản sửa.csv", NEW.encode())
    chat = chat_of([(first, OLD)], [copy], said)
    ready(store, owner, chat)
    registry = ToolRegistry(
        SimpleNamespace(), owner, store=store, evidence=routes.turn_evidence(chat)
    )
    assert registry.named_places(said) == {0: copy["id"]}
    # The tools open the copy and the original by the ids in the block.
    for identifier in (copy["id"], first["id"]):
        found = registry.file_tools.grep(UUID(identifier), "ma,tien")
        assert found.total_matches == 1
