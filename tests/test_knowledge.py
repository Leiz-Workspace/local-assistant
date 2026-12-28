"""Facts looked up before a file is written, and corrected after (ADR-243)."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.harness import document_tools, knowledge
from apps.harness.chat_tools import ToolCall

NOW = datetime(2026, 12, 29, 9)
PAGE = (
    "Phong trào Cần Vương bùng nổ sau khi vua Hàm Nghi ra Chiếu Cần Vương ngày 13/7/1885. "
    "Khởi nghĩa Hương Khê do Phan Đình Phùng lãnh đạo (1885 - 1896)."
)
TEXT = (
    "Phong trào bùng nổ năm 1887. Hoàng Hoa Thám lãnh đạo khởi nghĩa Hương Khê. "
    "Nhân dân cả nước hưởng ứng."
)


def needs(queries=(), articles=(), needed=True):
    """The answer of the closed question."""
    return dict(needed=needed, articles=list(articles), queries=list(queries))


class Core:
    """Give the prepared answers in turn and keep what was asked."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    async def plan(self, messages, **options):
        """Return the next answer as the model would."""
        self.asked.append((messages[-1]["content"], options))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer, ensure_ascii=False), {}


class Tools:
    """A tool host whose search returns one page."""

    def __init__(self, page=PAGE, service=True):
        self.page, self.queries = page, []
        state = SimpleNamespace(web_search_service=object() if service else None)
        self.app = SimpleNamespace(state=state)

    async def tool_search(self, owner, call, run_id):
        """One hit, or the failure of a search engine that is down."""
        self.queries.append(call.argument)
        if self.page is None:
            raise RuntimeError("down")
        rows = [dict(id="S1", title="Cần Vương", url="https://example.org/cv")]
        return f"[S1] Cần Vương\n{self.page}", {"sources": rows}, []


def request(text="soạn bài về phong trào Cần Vương", **options):
    """A file request in the user's own words."""
    return ToolCall("docx", text, owner_text=text, **options)


@pytest.mark.asyncio
async def test_a_file_on_history_gets_pages_as_evidence():
    """The pages join the evidence and the links are told."""
    call, tools = request(), Tools()
    core = Core(needs(["phong trào Cần Vương", "Hương Khê"]))
    found = await knowledge.gathered(tools, "o", call, core, NOW)
    assert tools.queries == ["phong trào Cần Vương", "Hương Khê"]
    assert PAGE in call.pages[0].decode()
    from apps.harness.document_tools import read_data

    assert read_data(call) == call.pages
    assert "https://example.org/cv" in knowledge.notes(found)[0]


@pytest.mark.parametrize(
    ("answer", "options", "service"),
    [
        (needs([], needed=False), {}, True),
        (needs(["liên hệ 0912 345 678"]), {}, True),
        (needs(["Cần Vương"]), {"read": True}, True),
        (needs(["Cần Vương"]), {"sources": ("trang",)}, True),
        (needs(["Cần Vương"]), {}, False),
        (ValueError("no answer"), {}, True),
    ],
)
@pytest.mark.asyncio
async def test_no_search_without_need(answer, options, service):
    """A private paper, a turn that read a source, a phone number: nothing leaves the machine."""
    call, tools = request(**options), Tools(service=service)
    assert await knowledge.gathered(tools, "o", call, Core(answer), NOW) is None
    assert not tools.queries and not call.pages


@pytest.mark.asyncio
async def test_a_search_that_fails_leaves_the_file_as_before():
    """The file is written from memory when the engine is down."""
    core = Core(needs(["Cần Vương"]))
    call = request()
    assert await knowledge.gathered(Tools(page=None), "o", call, core, NOW) is None
    assert not call.pages


@pytest.mark.asyncio
async def test_only_corrections_that_a_page_holds_up_are_made():
    """An invented proof, an invented figure and a quote that is not there are refused."""
    items = [
        dict(
            quote="Phong trào bùng nổ năm 1887.",
            evidence="ra Chiếu Cần Vương ngày 13/7/1885",
            fix="Phong trào bùng nổ năm 1885.",
        ),
        dict(
            quote="Hoàng Hoa Thám lãnh đạo khởi nghĩa Hương Khê.",
            evidence="Khởi nghĩa Hương Khê do Phan Đình Phùng lãnh đạo",
            fix="Phan Đình Phùng lãnh đạo khởi nghĩa Hương Khê.",
        ),
        dict(
            quote="Nhân dân cả nước hưởng ứng.",
            evidence="nhân dân ba tỉnh hưởng ứng",
            fix="Nhân dân ba tỉnh hưởng ứng.",
        ),
        dict(quote="Câu không có trong bài.", evidence="", fix=""),
    ]
    found = knowledge.Found(text=PAGE)
    changes = await knowledge.checked(
        request(), Core({"wrong": items}), found, TEXT, NOW
    )
    assert len(changes) == 2
    fixed = knowledge.corrected({"a": [TEXT], "n": 3}, changes)
    assert fixed["a"][0].startswith("Phong trào bùng nổ năm 1885.") and fixed["n"] == 3
    assert "Phan Đình Phùng lãnh đạo khởi nghĩa" in fixed["a"][0]
    assert "sửa 2 chỗ" in " ".join(knowledge.notes(found))


@pytest.mark.asyncio
async def test_a_check_that_fails_is_told():
    """The user hears that nobody compared the finished text."""
    found = knowledge.Found(text=PAGE)
    assert not await knowledge.checked(
        request(), Core(ValueError("x")), found, TEXT, NOW
    )
    assert "Chưa đối chiếu" in " ".join(knowledge.notes(found))


@pytest.mark.parametrize(
    ("quote", "fix"),
    [
        # Both were true; the page only did not repeat them (measured on a Hạ Long deck).
        ("Bao gồm 1969 hòn đảo lớn nhỏ, phần lớn là đảo đá vôi.", ""),
        ("Vùng lõi có diện tích 434 km vuông với 775 hòn đảo.", "434 km vuông"),
    ],
)
def test_a_correction_mends_a_sentence_and_never_takes_it_away(quote, fix):
    """An empty answer or a scrap of the quote is no correction."""
    item = dict(quote=quote, evidence="", fix=fix)
    assert not knowledge.sound(item, f"- {quote}\n", "")


def test_a_correction_fits_the_sentence_around_it():
    """No second full stop, and no mark of the evidence, stands in the file."""
    value = [{"items": ["Vợ lão mất sớm [S1], con đi lính. Lão buồn [S2].", ""]}]
    changes = [("con đi lính", "con đi đồn điền cao su.")]
    assert knowledge.corrected(value, changes) == [
        {"items": ["Vợ lão mất sớm, con đi đồn điền cao su. Lão buồn.", ""]}
    ]


@pytest.mark.asyncio
async def test_a_long_work_is_read_in_pieces():
    """Every piece is read, and a reading that stops part way says how far it got."""
    line = "Đoạn văn dài về lịch sử. " * 100
    text = "\n".join([line] * 8)
    found = knowledge.Found(text=PAGE)
    pieces = knowledge.split(text)
    assert len(pieces) == 3 and "".join(pieces) == text + "\n"
    answers = [{"wrong": []}, {"wrong": []}, ValueError("x")]
    await knowledge.checked(request(), Core(*answers), found, text, NOW)
    assert found.read == 2 and not found.checked
    assert "2/3 phần" in " ".join(knowledge.notes(found))


class Encyclopedia:
    """A fetcher with one article, reached under two names."""

    def __init__(self):
        self.asked = []

    async def fetch(self, url):
        """Give the article, or fail as a missing page does."""
        self.asked.append(url)
        if "V%C6%B0%C6%A1ng" not in url:
            raise RuntimeError("404")
        text = "العربية 日本語 Bách khoa toàn thư mở Wikipedia " + PAGE
        final = knowledge.ARTICLE + "Phong_tr%C3%A0o"
        return SimpleNamespace(title="Phong trào Cần Vương", final_url=final, text=text)


@pytest.mark.asyncio
async def test_the_article_of_the_subject_comes_first():
    """One article under two names counts once; the languages before the text are cut."""
    call, tools = request(), Tools()
    tools.fetcher = Encyclopedia()
    names = ["Phong trào Cần Vương", "Cần Vương"]
    core = Core(needs(["Hương Khê"], names))
    found = await knowledge.gathered(tools, "o", call, core, NOW)
    assert len(tools.fetcher.asked) == 2 and len(found.articles) == 1
    assert "日本語" not in found.text and found.text.count(PAGE) == 2
    assert [row["title"] for row in found.sources][0] == "Phong trào Cần Vương"


@pytest.mark.asyncio
async def test_an_article_that_is_not_there_leaves_the_search():
    """A wrong title costs nothing; without any page the file is written as before."""
    call, tools = request(), Tools(page=None)
    tools.fetcher = Encyclopedia()
    core = Core(needs(["Cần Vương"], ["Không có"]))
    assert await knowledge.gathered(tools, "o", call, core, NOW) is None
    assert not call.pages


def test_a_fact_of_a_page_is_not_made_up():
    """The size of Hạ Long came from its page and was reported as CORE's own."""
    call = request()
    assert "434" not in document_tools.review_source(call)
    call.pages = ("Vùng lõi 434 km vuông".encode(),)
    assert "434 km vuông" in document_tools.review_source(call)
    assert "Vùng lõi 434 km vuông" in document_tools.known_texts(call)
