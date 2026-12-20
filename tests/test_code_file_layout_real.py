"""ADR-222 on the real sandbox: the user's files read-only in the working directory.

The model is stubbed: these cases check the host path (mounting, verification, artifacts,
loop budget, cancellation), not whether the local model writes such programs.
"""

import asyncio
import hashlib
import io
import os
from uuid import UUID, uuid4

import pytest
from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

from src.application.services.agent_loop import AgentLoop
from src.application.services.code_intent import file_code_inputs
from src.application.services.tool_registry import ToolRegistry
from src.infrastructure.artifact_store import ArtifactStore
from src.infrastructure.code_sandbox import DEFAULT_VENV, CodeRunner, readiness
from src.infrastructure.office_create import OfficeWorker
from tests.code_run_support import requires_sandbox
from tests.file_code_support import (
    CHECK_PROGRAM,
    EDIT_PROGRAM,
    INSPECT_PROGRAM,
    MEMBERS,
    members_report,
    plain_deck,
    sales_book,
)
from tests.test_agent_create_tools import ReadyTools, Retrieval

pytestmark = requires_sandbox


@pytest.fixture(scope="module")
def venv():
    """The real pinned venv; these cases skip cleanly where it is not built."""
    venv = os.environ.get("ASSISTANT_CODE_VENV") or str(DEFAULT_VENV)
    ready, reason = readiness(venv)
    if not ready:
        pytest.skip(f"real code venv not ready ({reason})")
    return venv


@pytest.fixture
def store(tmp_path):
    opened = ArtifactStore(tmp_path / "state", free_reserve_bytes=0)
    yield opened
    opened.close()


class OfficeTools(ReadyTools):
    """Chat tools stub with the real office worker, which verifies office outputs."""

    def __init__(self):
        super().__init__()
        self.office = OfficeWorker()


async def ready_runner(venv):
    runner = CodeRunner(venv)
    assert await runner.probe(), runner.reason
    return runner


def kept_of(store, owner):
    def kept(file_id):
        try:
            row = store.get(owner, file_id, "files")
        except Exception:
            return None
        return row["name"], row["size"]

    return kept


async def file_registry(venv, store, owner, uploads, tools=None, user_texts=()):
    """A files-layout registry over kept uploads (name, bytes), newest last."""
    rows = [
        store.put(owner, content, name=name, kind="files", source="upload")
        for name, content in uploads
    ]
    inputs = file_code_inputs(
        [], [UUID(row["id"]) for row in reversed(rows)], kept_of(store, owner)
    ).inputs
    registry = ToolRegistry(
        tools or OfficeTools(),
        owner,
        retrieval=Retrieval(),
        store=store,
        code_runner=await ready_runner(venv),
        code_inputs=inputs,
        file_code=True,
        file_user_texts=user_texts,
    )
    return registry, rows


def stored_bytes(store, owner, identifier, kind):
    _, stream = store.open(owner, UUID(identifier), kind)
    with stream:
        return stream.read()


@pytest.mark.asyncio
async def test_inputs_keep_their_names_and_stay_read_only(venv, store):
    owner = uuid4()
    original = b"noi dung goc\n"
    registry, (row,) = await file_registry(
        venv, store, owner, [("Báo cáo nhóm.txt", original)]
    )
    code = (
        "import os\n"
        "print(os.getcwd(), sorted(os.listdir('.')))\n"
        "for op in ('write', 'unlink', 'rename'):\n"
        "    try:\n"
        "        if op == 'write': open('Báo cáo nhóm.txt', 'a').write('x')\n"
        "        elif op == 'unlink': os.unlink('Báo cáo nhóm.txt')\n"
        "        else:\n"
        "            open('t.txt', 'w').write('y'); os.rename('t.txt', 'Báo cáo nhóm.txt')\n"
        "        print(op, 'allowed')\n"
        "    except OSError as error:\n"
        "        print(op, error.errno)\n"
        "    if os.path.exists('t.txt'): os.unlink('t.txt')\n"
        "text = open('Báo cáo nhóm.txt').read()\n"
        "open('Báo cáo nhóm - bản sửa.txt', 'w').write(text + 'dong moi\\n')\n"
    )
    result = await registry.execute("code.run", {"code": code})
    assert result.display["status"] == "completed", result.display["stderr"]
    lines = result.display["stdout"].splitlines()
    assert lines[0] == "/work/out ['Báo cáo nhóm.txt']"
    assert lines[1:] == ["write 30", "unlink 16", "rename 16"]
    (made,) = result.artifacts
    assert made["name"] == "Báo cáo nhóm - bản sửa.txt"
    assert (
        stored_bytes(store, owner, made["id"], "artifacts") == original + b"dong moi\n"
    )
    assert stored_bytes(store, owner, row["id"], "files") == original
    # The input was neither kept as an output nor counted as a skipped entry.
    assert "not kept" not in result.text and "other entries" not in result.text


@pytest.mark.asyncio
async def test_a_bracketed_output_is_reopened_read_only_by_its_shown_name(venv, store):
    owner = uuid4()
    long = (
        "Báo cáo đánh giá kết quả hoạt động của các thành viên câu lạc bộ nghiên cứu "
        "khoa học học kỳ một.txt"
    )
    # ADR-222 §12.2: the user typed the output name, so the host keeps it.
    registry, _ = await file_registry(
        venv,
        store,
        owner,
        [(long, b"dong 1\n")],
        user_texts=("Lưu thành Thành viên [18] #1 & co.txt",),
    )
    (listed,) = registry.code_inputs
    assert listed.name.endswith(".txt") and len(listed.name.encode("utf-8")) <= 120
    write = (
        f"text = open({listed.name!r}).read()\n"
        "open('Thành viên [18] #1 & co.txt', 'w').write(text + 'dong 2\\n')\n"
    )
    first = await registry.execute("code.run", {"code": write})
    assert first.display["status"] == "completed", first.display["stderr"]
    (made,) = first.artifacts
    assert made["name"] == "Thành viên [18] #1 & co.txt"
    assert '"Thành viên [18] #1 & co.txt"' in first.text
    check = (
        "import os\n"
        "print(open('Thành viên [18] #1 & co.txt').read().count('dong'))\n"
        "try:\n"
        "    open('Thành viên [18] #1 & co.txt', 'a').write('x')\n"
        "except OSError as error:\n"
        "    print('write', error.errno)\n"
    )
    second = await registry.execute("code.run", {"code": check})
    assert second.display["status"] == "completed", second.display["stderr"]
    assert second.display["stdout"].splitlines() == ["2", "write 30"]
    # The check stored nothing new, so no same-named second artifact exists.
    assert [row["name"] for row in store.list(owner, "artifacts")] == [made["name"]]


class O3Model:
    """A stubbed O3 model: scripted (text, calls) replies; it records each step's tools."""

    def __init__(self, replies):
        self.replies, self.tools = list(replies), []

    async def agent_call(self, conversation, *, tools, thinking, **options):
        self.tools.append([entry["function"]["name"] for entry in tools])
        self.last_tools = tools
        text, calls = self.replies.pop(0)
        return text, calls, {}


def code_call(code):
    return {"name": "code.run", "arguments": {"code": code}}


@pytest.mark.asyncio
async def test_o3_inspect_edit_check_adds_member_18_as_a_new_file(venv, store):
    owner = uuid4()
    report = members_report()
    registry, (row,) = await file_registry(
        venv, store, owner, [("members.docx", report)]
    )
    model = O3Model(
        [
            ("", [code_call(INSPECT_PROGRAM)]),
            ("", [code_call(EDIT_PROGRAM)]),
            # A later run finds the copy under the host's name only (ADR-222 §12.2).
            (
                "",
                [
                    code_call(
                        CHECK_PROGRAM.replace(
                            "members-18.docx", "members - bản sửa.docx"
                        )
                    )
                ],
            ),
            ("Đã thêm thành viên 18 vào tệp mới members-18.docx.", []),
        ]
    )
    loop = AgentLoop(model, registry, mode="auto", engine="o3", decision_only=True)
    result = await loop.run(
        [
            {
                "role": "user",
                "content": "add member 18 at the end in the form of member 1",
            }
        ]
    )
    assert result.answer.startswith("Đã thêm thành viên 18")
    assert [item.state for item in result.observations] == ["completed"] * 3
    # code.run stays offered for every step of inspect -> edit -> check.
    assert all("code.run" in names for names in model.tools)
    inspect, edit, check = (item.text for item in result.observations)
    assert "tables 34" in inspect and "'0F766E'" in inspect and "'C8D6D3'" in inspect
    # ADR-222 §12.2: the host names the copy and the program's name is scrubbed.
    assert "saved members - bản sửa.docx" in edit and "members-18" not in edit
    assert "tables 36" in check and "last Thành viên 18" in check
    assert "sectPr last True" in check
    (made,) = result.artifacts
    assert made["name"] == "members - bản sửa.docx"
    assert made["media_type"].endswith("wordprocessingml.document")
    copy = Document(io.BytesIO(stored_bytes(store, owner, made["id"], "artifacts")))
    assert len(copy.tables) == 2 * (MEMBERS + 1)
    assert copy.tables[-2].cell(0, 1).text == "Thành viên 18"
    assert copy.element.body[-1].tag.endswith("sectPr")
    # The upload is untouched and still the only kept file.
    kept = stored_bytes(store, owner, row["id"], "files")
    assert hashlib.sha256(kept).hexdigest() == hashlib.sha256(report).hexdigest()
    assert [item["id"] for item in store.list(owner, "files")] == [row["id"]]


@pytest.mark.asyncio
async def test_xlsx_edit_keeps_cell_styles_in_a_new_file(venv, store):
    owner = uuid4()
    registry, _ = await file_registry(
        venv, store, owner, [("doanh thu.xlsx", sales_book())]
    )
    code = (
        "import copy, openpyxl\n"
        "book = openpyxl.load_workbook('doanh thu.xlsx')\n"
        "sheet = book['Doanh thu']\n"
        "sheet.append(['4', 165])\n"
        "for old, new in zip(sheet[4], sheet[5]):\n"
        "    new._style = copy.copy(old._style)\n"
        "sheet['C1'] = 'Ghi chú'\n"
        "sheet['C1']._style = copy.copy(sheet['B1']._style)\n"
        "book.save('doanh thu 4 thang.xlsx')\n"
        "check = openpyxl.load_workbook('doanh thu 4 thang.xlsx').active\n"
        "print(check.max_row, check['C1'].font.b)\n"
    )
    result = await registry.execute("code.run", {"code": code})
    assert result.display["stdout"] == "5 True\n", result.display["stderr"]
    (made,) = result.artifacts
    book = load_workbook(
        io.BytesIO(stored_bytes(store, owner, made["id"], "artifacts"))
    )
    assert book.active["C1"].font.b is True and book.active["A5"].value == "4"


@pytest.mark.asyncio
async def test_pptx_edit_duplicates_a_slide_in_a_new_file(venv, store):
    owner = uuid4()
    registry, _ = await file_registry(
        venv, store, owner, [("trinh bay.pptx", plain_deck())]
    )
    code = (
        "import copy\n"
        "from pptx import Presentation\n"
        "deck = Presentation('trinh bay.pptx')\n"
        "source = deck.slides[1]\n"
        "slide = deck.slides.add_slide(source.slide_layout)\n"
        "for shape in list(slide.shapes):\n"
        "    shape._element.getparent().remove(shape._element)\n"
        "for shape in source.shapes:\n"
        "    slide.shapes._spTree.append(copy.deepcopy(shape._element))\n"
        "slide.shapes.title.text_frame.paragraphs[0].runs[0].text = 'Trang 3'\n"
        "deck.save('trinh bay 3 trang.pptx')\n"
        "print(len(Presentation('trinh bay 3 trang.pptx').slides))\n"
    )
    result = await registry.execute("code.run", {"code": code})
    assert result.display["stdout"] == "3\n", result.display["stderr"]
    (made,) = result.artifacts
    deck = Presentation(io.BytesIO(stored_bytes(store, owner, made["id"], "artifacts")))
    assert [slide.shapes.title.text for slide in deck.slides] == [
        "Trang 1",
        "Trang 2",
        "Trang 3",
    ]


@pytest.mark.asyncio
async def test_an_output_with_a_macro_part_is_refused(venv, store):
    owner = uuid4()
    registry, _ = await file_registry(
        venv, store, owner, [("members.docx", members_report(1))]
    )
    code = (
        "import shutil, zipfile\n"
        "shutil.copy('members.docx', 'macro.docx')\n"
        "with zipfile.ZipFile('macro.docx', 'a') as package:\n"
        "    package.writestr('word/vbaProject.bin', b'\\x00vba')\n"
    )
    result = await registry.execute("code.run", {"code": code})
    assert result.artifacts == ()
    # ADR-222 §12.2: the refused output carries the host's name too.
    assert '"members - bản sửa.docx" not kept: output_rejected' in result.text
    assert "macro.docx" not in result.text
    assert store.list(owner, "artifacts") == []


@pytest.mark.asyncio
async def test_cancelling_mid_code_run_joins_the_sandbox_and_keeps_nothing(venv, store):
    owner = uuid4()
    registry, _ = await file_registry(
        venv, store, owner, [("ghi chu.txt", b"a\n")], tools=ReadyTools()
    )
    model = O3Model(
        [
            (
                "",
                [
                    code_call(
                        "import time\nopen('ra.txt', 'w').write('x')\ntime.sleep(25)\n"
                    )
                ],
            )
        ]
    )
    loop = AgentLoop(model, registry, mode="auto", engine="o3", decision_only=True)
    task = asyncio.create_task(
        loop.run([{"role": "user", "content": "Sửa ghi chu.txt"}])
    )
    await asyncio.sleep(2)
    started = asyncio.get_running_loop().time()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert asyncio.get_running_loop().time() - started < 10
    assert store.list(owner, "artifacts") == []
    # The runner's single slot is free again.
    runner = registry.code_runner
    again = await runner.run("print('ok')")
    assert again.stdout == b"ok\n"


@pytest.mark.asyncio
async def test_an_unchanged_or_unreadable_copy_is_not_kept(venv, store):
    """ADR-222 §12.9: S5b no_change and H7 unreadable, on the real sandbox and worker."""
    owner = uuid4()
    registry, _ = await file_registry(
        venv,
        store,
        owner,
        [("members.docx", members_report(1)), ("doanh thu.xlsx", sales_book())],
    )
    code = (
        "import io, shutil, zipfile\n"
        "from docx import Document\n"
        "shutil.copy('members.docx', 'copy.docx')\n"
        "Document('members.docx').save('resaved.docx')\n"
        "out = io.BytesIO()\n"
        "with zipfile.ZipFile('doanh thu.xlsx') as src, "
        "zipfile.ZipFile('broken.xlsx', 'w') as dst:\n"
        "    for item in src.infolist():\n"
        "        raw = src.read(item)\n"
        "        if item.filename == 'xl/worksheets/sheet1.xml':\n"
        "            raw = raw.replace(b'<v>120</v>', b'<v>abc</v>')\n"
        "        dst.writestr(item, raw)\n"
    )
    result = await registry.execute("code.run", {"code": code})
    assert result.display["status"] == "completed", result.display["stderr"]
    assert result.artifacts == () and store.list(owner, "artifacts") == []
    reasons = sorted(item["reason"] for item in result.display["files"])
    assert reasons == ["no_change", "no_change", "unreadable"]
    assert "(no_change)" in result.text and "(unreadable)" in result.text
