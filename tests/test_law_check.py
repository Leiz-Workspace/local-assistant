"""The laws a Word file cites are looked up on the web (ADR-253)."""

import io
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from apps.harness import law_check

OLD = "Nghị định số 110/2004/NĐ-CP"
PAGE = "Nghị định 110/2004/NĐ-CP hết hiệu lực, được thay bằng Nghị định 30/2020/NĐ-CP."
LINK = "https://example.vn/nd-110"


def word(*lines):
    from docx import Document

    made = Document()
    for line in lines:
        made.add_paragraph(line)
    out = io.BytesIO()
    made.save(out)
    return out.getvalue()


class Tools:
    """An app with a search that finds ``page`` and a CORE that gives ``answer``."""

    def __init__(self, page=PAGE, answer=None, web=True):
        self.page, self.answer, self.searched, self.asked = page, answer, [], []
        state = SimpleNamespace(
            web_search_service=object() if web else None,
            product_harness=SimpleNamespace(inference=self),
        )
        self.app = SimpleNamespace(state=state)

    def clock(self):
        return datetime(2026, 12, 30, tzinfo=UTC)

    async def tool_search(self, owner, call, run_id):
        self.searched.append(call.argument)
        if self.page is None:
            raise RuntimeError("down")
        return self.page, {"sources": [{"title": "NĐ 110/2004/NĐ-CP", "url": LINK}]}, []

    async def plan(self, messages, schema=None, **_):
        self.asked.append(messages[0]["content"])
        names = schema["properties"]
        return json.dumps(dict.fromkeys(names, self.answer)), {}


def verdict(status, by="", about=""):
    return {"status": status, "by": by, "about": about}


async def lines(tools, content, template=None):
    return await law_check.notes(tools, "owner", SimpleNamespace(), content, template)


@pytest.fixture(autouse=True)
def online(monkeypatch):
    monkeypatch.setattr(law_check, "internet_on", lambda app: True)
    monkeypatch.setattr(
        law_check.document_tools, "seconds_left", lambda call, most: most
    )


def test_which_laws_a_text_cites():
    text = (
        f"Căn cứ {OLD} ngày 08/4/2004;\nCăn cứ Luật Đất đai số 31/2024/QH15;\n"
        "Căn cứ Bộ luật Lao động năm 2019;\nCăn cứ Quyết định số 15/QĐ-UBND của phường;\n"
        f"Theo {OLD} nêu trên. Họp ngày 15/12/2026. Số: 07/TB-TDP"
    )
    assert law_check.cited(text) == [
        ("Nghị định số 110/2004/NĐ-CP", "110/2004/NĐ-CP"),
        ("Luật Đất đai số 31/2024/QH15", "31/2024/QH15"),
        ("Bộ luật Lao động năm 2019", "2019"),
    ]


@pytest.mark.asyncio
async def test_a_replaced_law_is_told_with_its_source():
    tools = Tools(answer=verdict("replaced", "30/2020/NĐ-CP"))
    (told,) = await lines(tools, word(f"Căn cứ {OLD};"))
    assert "CẢNH BÁO" in told and "30/2020/NĐ-CP" in told and LINK in told
    assert len(tools.searched) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        verdict("amended", "99/2099/NĐ-CP"),
        verdict("amended"),
        verdict("unknown"),
    ],
)
async def test_a_number_no_page_has_is_never_passed_on(answer):
    (told,) = await lines(Tools(answer=answer), word(f"Căn cứ {OLD};"))
    assert "chưa xác nhận được" in told and "99/2099" not in told


@pytest.mark.asyncio
async def test_a_law_in_force_is_said_to_be_looked_up():
    answer = verdict("in_force", about="công tác văn thư")
    (told,) = await lines(Tools(answer=answer), word(f"Căn cứ {OLD};"))
    assert "chưa thấy văn bản thay thế" in told and "công tác văn thư" in told


@pytest.mark.asyncio
async def test_the_basis_read_by_hand_is_not_searched_again():
    template = {"basis": [{"text": OLD, "checked": "2026-12-20"}]}
    tools, content = Tools(answer=verdict("in_force")), word(f"Căn cứ {OLD};")
    assert await lines(tools, content, template) == [] and tools.searched == []
    template["basis"][0]["checked"] = "2026-01-20"
    assert await lines(tools, content, template)


@pytest.mark.asyncio
async def test_only_some_laws_are_searched_and_the_rest_is_named():
    laws = [f"Căn cứ Nghị định số {n}/2020/NĐ-CP;" for n in range(1, 6)]
    tools = Tools(answer=verdict("unknown"))
    told = await lines(tools, word(*laws))
    assert len(tools.searched) == law_check.MOST_LAWS
    assert told[-1].startswith("Chưa tra:") and "5/2020/NĐ-CP" in told[-1]


@pytest.mark.asyncio
async def test_nothing_is_said_without_the_web_or_a_law():
    cites = word(f"Căn cứ {OLD};")
    assert await lines(Tools(web=False), cites) == []
    assert await lines(Tools(page=None), cites) == []
    assert await lines(Tools(), word("Giấy mời họp")) == []
    assert await lines(Tools(), b"broken") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["", "99/2099/NĐ-CP", "110/2004/NĐ-CP"])
async def test_a_law_out_of_force_is_told_without_what_replaced_it(by):
    """The pages said "Hết hiệu lực" and the user heard "amended in 2010" (2026-12-30)."""
    page = "Nghị định 110/2004/NĐ-CP. Tình trạng hiệu lực: Hết hiệu lực"
    tools = Tools(page=page, answer=verdict("replaced", by))
    (told,) = await lines(tools, word(f"Căn cứ {OLD};"))
    assert "đã hết hiệu lực" in told and "99/2099" not in told and LINK in told
    first, second = tools.searched
    assert first == "Nghị định 110/2004/NĐ-CP hết hiệu lực" and "mới thay thế" in second


@pytest.mark.asyncio
async def test_what_replaced_a_law_is_looked_up_once_more(monkeypatch):
    tools = Tools(answer=verdict("replaced", about="Quy định về công tác văn thư."))
    pages = iter(["Nghị định 110/2004/NĐ-CP: Hết hiệu lực", PAGE])
    search, ask = tools.tool_search, law_check.request_intent.ask

    async def searched(*args):
        tools.page = next(pages)
        return await search(*args)

    async def asked(core, kind, *rest):
        if kind == "law_successor":
            return {"by": "Nghị định 30/2020/NĐ-CP"}
        return await ask(core, kind, *rest)

    tools.tool_search = searched
    monkeypatch.setattr(law_check.request_intent, "ask", asked)
    (told,) = await lines(tools, word(f"Căn cứ {OLD};"))
    assert "đã được thay bằng văn bản số 30/2020/NĐ-CP" in told
    assert tools.searched[1] == "công tác văn thư nghị định mới thay thế 110/2004/NĐ-CP"


@pytest.mark.asyncio
async def test_an_end_no_result_speaks_of_is_not_told():
    tools = Tools(page="Nghị định 110/2004/NĐ-CP", answer=verdict("replaced"))
    (told,) = await lines(tools, word(f"Căn cứ {OLD};"))
    assert "chưa xác nhận được" in told


def test_a_document_that_only_amends_replaces_nothing():
    page = "Nghị định 09/2010/NĐ-CP sửa đổi, bổ sung Nghị định 110/2004/NĐ-CP. Hết hiệu lực."
    assert law_check.amends(page, "09/2010/NĐ-CP")
    assert not law_check.amends(PAGE, "30/2020/NĐ-CP")
    told = law_check.line(
        OLD, "110/2004/NĐ-CP", verdict("replaced", "09/2010/NĐ-CP"), page, []
    )
    assert "09/2010" not in told


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [True, False])
async def test_a_law_out_of_force_leaves_the_basis_unless_the_user_named_it(
    monkeypatch, named
):
    said = f"theo {OLD}" if named else "lập tổ công tác"
    monkeypatch.setattr(law_check.document_tools, "template_source", lambda call: said)
    tools = Tools(answer=verdict("replaced", "30/2020/NĐ-CP"))
    file = word(f"Căn cứ {OLD};", "Điều 1. Lập tổ công tác")
    content, told = await law_check.checked(tools, "owner", SimpleNamespace(), file)
    kept = law_check.text_of(content)
    assert "Điều 1" in kept and (OLD in kept) is named
    assert ("đã bỏ khỏi tệp" in " ".join(told)) is not named
