"""Facts looked up before a file is written, and corrected after (ADR-243)."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.harness.gpu_turn import in_turn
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


def verdict(kind="silent", page="", fix=""):
    """What CORE says of one statement."""
    return dict(page=page, verdict=kind, fix=fix)


@pytest.mark.asyncio
async def test_only_corrections_that_a_page_holds_up_are_made():
    """Every statement gets a verdict; an invented proof is refused, better wording is left."""
    answer = dict(
        s1=verdict(
            "wrong",
            "ra Chiếu Cần Vương ngày 13/7/1885",
            "Phong trào bùng nổ năm 1885.",
        ),
        s2=verdict(
            "wrong",
            "Khởi nghĩa Hương Khê do Phan Đình Phùng lãnh đạo",
            "Phan Đình Phùng lãnh đạo khởi nghĩa Hương Khê.",
        ),
        s3=verdict("same", "", "Nhân dân ba tỉnh hưởng ứng."),
    )
    found, core = knowledge.Found(text=PAGE), Core(answer)
    changes = await knowledge.checked(request(), core, found, TEXT, NOW)
    asked, options = core.asked[0]
    assert "s3: Nhân dân cả nước hưởng ứng." in asked
    assert list(options["schema"]["properties"]) == ["s1", "s2", "s3"]
    assert len(changes) == 2
    fixed = knowledge.corrected({"a": [TEXT], "n": 3}, changes)
    assert fixed["a"][0].startswith("Phong trào bùng nổ năm 1885.") and fixed["n"] == 3
    assert "Phan Đình Phùng lãnh đạo khởi nghĩa" in fixed["a"][0]
    assert "sửa 2 chỗ" in " ".join(knowledge.notes(found))


@pytest.mark.asyncio
async def test_what_the_pages_do_not_agree_on_is_told():
    """An area with two figures, and a wrong one without a sound correction, reach the user."""
    text = "Vùng lõi rộng 335 km vuông.\nVịnh cách Hà Nội 999 km đường bộ."
    answer = dict(
        s1=verdict("unclear"), s2=verdict("wrong", "bịa", "Vịnh ở xa Hà Nội.")
    )
    found = knowledge.Found(text=PAGE)
    again = dict(s1=verdict("wrong", "bịa", "Vịnh ở xa Hà Nội."))
    core = Core(answer, again)
    assert not await knowledge.checked(request(), core, found, text, NOW)
    note = " ".join(knowledge.notes(found))
    assert "xem lại" in note and "335" in note and "999" in note and "bịa" not in note


@pytest.mark.asyncio
async def test_a_wrong_statement_without_a_figure_is_settled_or_told():
    """The reverse of a page came back as its own correction, and nobody was told."""
    page = "Bỏ muối hoặc dầu vào bát nước kê chân chạn."
    said = "Không bỏ muối hoặc dầu vào bát nước kê chân chạn."
    first = dict(s1=verdict("wrong", page, said))
    found = knowledge.Found(text=page)
    core = Core(first, dict(s1=verdict("wrong", page, page)))
    assert await knowledge.checked(request(), core, found, said, NOW) == [(said, page)]
    assert page in core.asked[1][0]
    for second in (first, ValueError("x")):
        found = knowledge.Found(text=page)
        await knowledge.checked(request(), Core(first, second), found, said, NOW)
        note = " ".join(knowledge.notes(found))
        assert found.open == [said] and "trang ghi: “Bỏ muối" in note
    # Called right on a second look, it stays as it is.
    found = knowledge.Found(text=page)
    await knowledge.checked(
        request(), Core(first, dict(s1=verdict("same", page))), found, said, NOW
    )
    assert not found.open and not found.changed


def test_two_days_of_a_page_make_no_stretch_of_it():
    """The end of one attack and the days after the battle, each of them on the page."""
    known = (
        "Đợt 2 từ ngày 30 tháng 3 năm 1954 đến 30 tháng 4. Đợt 3 từ 1/5 đến 7/5/1954. "
        "Tù binh rời đi ngày 16/5."
    )
    assert knowledge.strangers("Đợt 2 (30/3 - 30/4/1954)", known) == []
    assert knowledge.strangers("Đợt 3 (1/5 - 7/5/1954)", known) == []
    assert knowledge.strangers("Đợt 2 (30/4 - 16/5/1954)", known) == ["30/4 - 16/5"]


@pytest.mark.asyncio
async def test_a_cell_is_read_with_its_row_and_column():
    """The strength of one army is compared as that army's."""
    table = [["Hạng mục", "Việt Nam", "Pháp"], ["Quân số", "~10.800 người", "đông hơn"]]
    tables = knowledge.cells({"slides": [{"title": "So sánh", "table": table}]})
    assert tables == {"~10.800 người": "Quân số | Việt Nam"}
    page = "Quân số 53.800 người"
    answer = dict(s1=verdict("wrong", page, "~53.800 người"))
    core, found = Core(answer), knowledge.Found(text=page)
    text = "~10.800 người\nđông hơn"
    changes = await knowledge.checked(request(), core, found, text, NOW, tables)
    assert knowledge.corrected(["1954", "Năm 1954"], [("1954", "1953")]) == [
        "1953",
        "Năm 1954",
    ]
    assert "s1: [Quân số | Việt Nam] ~10.800 người" in core.asked[0][0]
    assert changes == [("~10.800 người", "~53.800 người")]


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
    changes = [
        ("Vợ lão mất sớm [S1], con đi lính", "Vợ lão mất sớm, con đi đồn điền cao su.")
    ]
    assert knowledge.corrected(value, changes) == [
        {"items": ["Vợ lão mất sớm, con đi đồn điền cao su. Lão buồn.", ""]}
    ]


@pytest.mark.asyncio
async def test_a_long_work_is_read_in_pieces():
    """Every piece is read, and a reading that stops part way says how far it got."""
    text = " ".join(f"Đoạn văn thứ {n} về lịch sử." for n in range(50))
    found = knowledge.Found(text=PAGE)
    pieces = knowledge.pieces_of(knowledge.statements(text))
    assert [len(piece) for piece in pieces] == [20, 20, 10]
    full = {f"s{number}": verdict() for number in range(1, 21)}
    core = Core(full, full, ValueError("x"))
    await knowledge.checked(request(), core, found, text, NOW)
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


@pytest.mark.asyncio
async def test_a_fact_no_page_speaks_of_is_told_and_a_task_is_not():
    """A story that Kim Lân never wrote stood in an essay on Lão Hạc without a word."""
    text = "Người mẹ của Kim Lân cũng viết về nông dân.\nEm hãy viết một đoạn văn."
    answer = dict(s1=verdict("silent"), s2=verdict("no_fact"))
    core = Core(answer, dict(s1=verdict("silent")))
    found = knowledge.Found(text=PAGE)
    assert not await knowledge.checked(request(), core, found, text, NOW)
    note = " ".join(knowledge.notes(found))
    assert "Kim Lân" in note and "trí nhớ" in note and "đoạn văn" not in note


@pytest.mark.parametrize(
    "said,strange",
    [
        ("Người mẹ của Kim Lân cũng viết về nông dân.", True),
        ("Vua Hàm Nghi lên ngôi, vịnh có 1969 đảo.", False),
        ("Hàm Nghi có 2.500 quân.", True),
        ("Nhân dân cả nước hưởng ứng phong trào.", False),
        ("Theo lời của Đinh Công Tráng thì khác.", True),
        ("Nhân dân ở đây hưởng ứng.", False),
    ],
)
def test_the_host_looks_a_name_and_a_figure_up_itself(said, strange):
    known = "Năm 1885 vua Hàm Nghi ra Tân Sở. Vịnh có 1.969 hòn đảo."
    assert bool(knowledge.strangers(said, known)) is strange


def test_a_day_is_looked_up_as_a_day():
    """The second wave had two days no page has, made of numbers that each stand on it."""
    known = "Đợt 2 từ 30 tháng 3 đến 30 tháng 4 năm 1954; ngày 16/5 họp."
    assert knowledge.strangers("Đợt 2 (30/3 - 30/4/1954)", known) == []
    assert knowledge.strangers("Đợt 2 (30/4 - 1/5/1954)", known) == ["1/5"]


@pytest.mark.asyncio
async def test_what_no_page_has_is_asked_once_more_and_put_right():
    """The days of a battle passed as "same"; named to CORE, the page gave the right ones."""
    page = "Đợt tấn công thứ hai kéo dài từ 30/3 đến 30/4/1954."
    text = "Đợt tấn công thứ hai kéo dài từ 30/4 đến 16/5/1954."
    found = knowledge.Found(text=page)
    core = Core(
        dict(s1=verdict("same")),
        dict(s1=verdict("wrong", page, page)),
    )
    assert await knowledge.checked(request(), core, found, text, NOW) == [(text, page)]
    assert "16/5" in core.asked[1][0] and not found.unseen
    # A second answer that is no better leaves the statement to the user.
    found = knowledge.Found(text=page)
    core = Core(
        dict(s1=verdict("same")), dict(s1=verdict("wrong", page, text + " Rồi."))
    )
    assert not await knowledge.checked(request(), core, found, text, NOW)
    assert found.unseen == [text]


@pytest.mark.asyncio
async def test_a_second_look_that_fails_still_tells_the_user():
    text = "Người mẹ của Kim Lân cũng viết về nông dân."
    found = knowledge.Found(text=PAGE)
    core = Core(dict(s1=verdict("same")), ValueError("x"))
    await knowledge.checked(request(), core, found, text, NOW)
    assert found.unseen == [text] and found.checked


@pytest.mark.parametrize("mark", ["[S1]", "[1, 2]", "[Wikipedia]", "[Nguồn: báo]"])
def test_a_mark_of_a_source_never_reaches_the_file(mark):
    assert knowledge.corrected([f"Sốt cao 39 độ {mark}."], ()) == ["Sốt cao 39 độ."]
    assert knowledge.corrected("Ký tên [họ và tên]", ()) == "Ký tên [họ và tên]"


def test_a_point_of_a_comparison_is_read_with_its_side():
    """The strength of one army was put right with the figure of the other."""
    slide = dict(
        heads=["Pháp", "Việt Minh"], left=["Quân: 16.200"], right=["Quân: 53.800", "Bộ"]
    )
    assert knowledge.cells({"slides": [slide]}) == {
        "Quân: 16.200": "Pháp",
        "Quân: 53.800": "Việt Minh",
    }


def test_a_new_name_in_a_correction_stands_in_its_proof():
    said = "Huế nằm giữa sông Hương và sông Ô Lâu của miền Trung."
    item = dict(
        quote=said, fix=said.replace("Ô Lâu", "Kim Long"), evidence="sông Hương"
    )
    assert not knowledge.sound(item, said, "song huong")
    item["evidence"] = "sông Hương và sông Kim Long"
    assert knowledge.sound(item, said, "song huong va song kim long")


def test_a_place_in_a_table_is_read_with_its_row():
    table = [["Phân khu", "Vị trí", "Vai trò"], ["Bắc", "Đồi Độc Lập", "phòng thủ"]]
    assert knowledge.cells({"slides": [{"table": table}]}) == {
        "Đồi Độc Lập": "Bắc | Vị trí"
    }


@pytest.mark.asyncio
async def test_the_days_in_a_title_are_checked_too():
    """The days of an attack stood in the title of its slide, which nothing read."""
    said, right = "Đợt 2 (30/4 - 16/5/1954) của ta", "Đợt 2 (30/3 - 30/4/1954) của ta"
    deck = {
        "slides": [{"title": said}, {"title": "Ghi nhớ"}, {"bullets": ["Năm 1954"]}]
    }
    page = "Đợt 2 (30/3 - 30/4/1954) của ta. Tù binh rời đi ngày 16/5."
    assert knowledge.titles(deck) == [said]
    core = Core(dict(s1=verdict("same")), dict(s1=verdict("wrong", right, right)))
    found, text = knowledge.Found(text=page), "\n".join(knowledge.titles(deck))
    changes = await knowledge.checked(request(), core, found, text, NOW)
    assert knowledge.corrected(deck, changes)["slides"][0]["title"] == right


@pytest.mark.asyncio
async def test_the_check_reads_the_part_of_the_article_a_point_speaks_of():
    """The excerpt went by the request and had no attack in it; the article had them all."""
    first = "Đợt 1 từ ngày 13 tháng 3 đến ngày 17 tháng 3, ta tiêu diệt phân khu Bắc."
    filler = [f"Đoạn kể thứ {number} nói về chuyện khác hẳn." for number in range(300)]
    whole = "\n".join([*filler[:150], first, *filler[150:]])
    said = "Mục tiêu: Tiêu diệt cụm cứ điểm A1, C1."
    title = "Diễn biến: Đợt 1 (13/3 - 17/3)"
    deck = {"slides": [{"title": title, "bullets": [said]}]}
    found = knowledge.Found(text=PAGE, whole=[whole])
    fix = "Mục tiêu: Tiêu diệt cụm cứ điểm phân khu Bắc."
    core = Core(dict(s1=verdict("wrong", "ta tiêu diệt phân khu Bắc", fix)))
    under = knowledge.points_under(deck)
    changes = await knowledge.checked(request(), core, found, said, NOW, {}, under)
    (content, options) = core.asked[0]
    assert f"[{title}] {said}" in content and changes == [(said, fix)]
    evidence = options["evidence"][0].decode()
    assert first in evidence and len(evidence) < len(PAGE) + 9000


def test_no_whole_article_leaves_the_evidence_as_it_was():
    found = knowledge.Found(text=PAGE)
    assert knowledge.evidence_for(found, ["Phong trào bùng nổ năm 1885."]) == PAGE


def test_an_answer_is_read_with_its_question():
    """ "Năm 43" alone was taken for the year of another event."""
    asked = ["Hai Bà Trưng hy sinh năm nào?", "Ai chỉ huy quân Hán?"]
    answers = ["Năm 43 sau Công nguyên.", "Mã Viện."]
    goals = ["Nêu được nguyên nhân.", "Kể được diễn biến."]
    slides = [
        dict(title="Khởi động", bullets=asked),
        dict(title="Mục tiêu", bullets=goals),
        dict(title="Đáp án luyện tập", bullets=answers),
    ]
    under = knowledge.points_under({"slides": slides})
    assert [under[one] for one in answers] == asked and under[goals[0]] == "Mục tiêu"
    # Without a question of its own an answer is passed over.
    slides[0] = dict(title="Khởi động", bullets=asked[:1])
    under = knowledge.points_under({"slides": slides})
    assert [under[one] for one in answers] == ["", ""]


@pytest.mark.asyncio
async def test_an_answer_without_its_question_is_not_checked():
    found, core = knowledge.Found(text=PAGE), Core(dict(s1=verdict("same")))
    text = "Năm 43 sau Công nguyên đó.\nPhong trào bùng nổ năm 1885."
    under = {"Năm 43 sau Công nguyên đó.": ""}
    await knowledge.checked(request(), core, found, text, NOW, {}, under)
    assert "Năm 43" not in core.asked[0][0] and not found.unseen


@pytest.mark.asyncio
async def test_a_mark_of_the_question_stays_out_of_the_file():
    """ "[Mục tiêu bài học] Nắm bắt được…" reached a slide."""
    page = "Hang nằm tại xã Thượng Trạch, tỉnh Quảng Trị, Việt Nam."
    said = "Xã Thượng Trạch, tỉnh Quảng Bình, Việt Nam"
    fix = "Xã Thượng Trạch, tỉnh Quảng Trị, Việt Nam"
    core = Core(dict(s1=verdict("wrong", page, f"[Vị trí | Giá trị] {fix}")))
    found = knowledge.Found(text=page)
    marks = {said: "Vị trí | Giá trị"}
    changes = await knowledge.checked(request(), core, found, said, NOW, marks)
    assert changes == [(said, fix)]


def test_a_correction_may_come_from_the_sentence_beside_its_proof():
    """The quoted words had one year of the two; the next sentence had the other."""
    page = (
        "Mùa hè năm 1805 công cuộc xây dựng kinh thành bắt đầu. Việc này do vua Gia Long lo. "
        "Đến năm 1823 kinh thành hoàn thành cơ bản. Chợ mở năm 1899 ở nơi khác. Hết. Rồi. "
        "Rất lâu về sau. Năm 1950 có đường."
    )
    said = "Kinh thành được vua xây dựng từ năm 1803 đến năm 1832."
    proof = "Mùa hè năm 1805 công cuộc xây dựng kinh thành bắt đầu."
    item = dict(quote=said, evidence=proof, fix="")
    item["fix"] = "Kinh thành được vua xây dựng từ năm 1805 đến năm 1823."
    pages = knowledge.plain(page)
    assert knowledge.sound(item, said, pages, page)
    assert not knowledge.sound(item, said, pages)
    item["fix"] = "Kinh thành được vua xây dựng từ năm 1805 đến năm 1950."
    assert not knowledge.sound(item, said, pages, page)


def test_days_of_a_correction_stand_together_in_the_article():
    page = (
        "Chiến dịch diễn ra từ ngày 13 tháng 3 đến ngày 7 tháng 5. Hết đoạn. Một. Hai. Ba. "
        "Bốn. Đợt 1 từ ngày 13 tháng 3 đến ngày 17 tháng 3 năm 1954."
    )
    said = "Diễn biến: Đợt 1 (13/3 - 17/4/1954)"
    proof = "Chiến dịch diễn ra từ ngày 13 tháng 3 đến ngày 7 tháng 5."
    item = dict(quote=said, evidence=proof, fix="Diễn biến: Đợt 1 (13/3 - 17/3/1954)")
    assert knowledge.sound(item, said, knowledge.plain(page), page)
    item["fix"] = "Diễn biến: Đợt 1 (13/3 - 6/5/1954)"
    assert not knowledge.sound(item, said, knowledge.plain(page), page)


def test_an_answer_keeps_the_sources_and_the_open_points():
    """An answer about a deck went slide by slide and named no source (live 2026-12-29)."""
    page = "https://vi.wikipedia.org/wiki/Hu%E1%BA%BF"
    found = knowledge.Found(text="x", sources=[dict(title="Huế (cố đô)", url=page)])
    found.read = found.pieces = 1
    found.checked = True
    found.open, found.unseen = ["Kinh thành xây năm 1803."], ["Có 12 cửa ra vào."]
    found.says = {"Kinh thành xây năm 1803.": "Khởi công năm 1805."}
    told = "\n".join(["Đã tạo tệp a.pptx", *knowledge.notes(found), "2 slide"])
    shown = knowledge.with_notes("Đã tạo 8 slide.", told)
    head = f"Đã tạo 8 slide.\n\nNguồn đã tra khi viết: [Huế (cố đô)]({page}).\n\n"
    assert shown.startswith(head) and "trang ghi: “Khởi công năm 1805”" in shown
    assert "Có 12 cửa ra vào" in shown and "2 slide" not in shown
    # Nothing is said twice, and an answer that names one of them gets the other.
    assert knowledge.with_notes(shown, told) is None
    half = f"Nguồn: {page}. Bạn xem lại câu “Kinh thành xây năm 1803”."
    assert knowledge.with_notes(half, told).count("\n\n") == 1
    assert knowledge.with_notes("Đã tạo 8 slide.", "Đã tạo tệp a.pptx") is None


def test_the_days_of_a_stage_are_not_those_of_the_whole():
    """ "Đợt 1" got the last day of the campaign for its own (measured 2026-12-29)."""
    page = (
        "Chiến dịch diễn ra từ 13 tháng 3 đến 7 tháng 5 năm 1954. Đợt 1 mở màn ở phía bắc. "
        "Từ ngày 13 tháng 3 đến 17 tháng 3 của đợt một, quân ta diệt phân khu Bắc."
    )
    said, pages = "13/3 - 30/3/1954", knowledge.plain(page)
    whole = "Chiến dịch diễn ra từ 13 tháng 3 đến 7 tháng 5 năm 1954."
    item = dict(quote=said, evidence=whole, fix="13/3 - 7/5/1954")
    mark = "[Đợt 1 | Thời gian] 13/3 - 30/3/1954"
    assert not knowledge.sound(item, said, pages, page, mark)
    assert knowledge.sound(item, said, pages, page, "[Cả chiến dịch | Thời gian]")
    item["fix"] = "13/3 - 17/3/1954"
    assert knowledge.sound(item, said, pages, page, mark)


class Index(Encyclopedia):
    """The encyclopedia with a search of its own that knows one title."""

    async def fetch(self, url):
        """Answer a search with titles, an article by its right name only."""
        self.asked.append(url)
        if url.startswith(knowledge.FINDER):
            rows = ["Sông Hồng (Trung Quốc)", "Trận Bạch Đằng (938)"]
            text = " ".join(
                f'"title" : {json.dumps(row)} , "pageid" : 1' for row in rows
            )
            return SimpleNamespace(title="API", final_url=url, text=text)
        if "938" not in url or "Tr%E1%BA%ADn" not in url:
            raise RuntimeError("404")
        text = "Bách khoa toàn thư mở Wikipedia " + PAGE
        return SimpleNamespace(title="Trận Bạch Đằng (938)", final_url=url, text=text)


@pytest.mark.asyncio
@pytest.mark.parametrize("subject", ["", "chiến thắng Bạch Đằng năm 938"])
async def test_an_article_under_a_wrong_name_is_looked_up(subject):
    """A battle under a name of CORE's own left the deck to its memory (2026-12-29)."""
    call, tools = request("slide về chiến thắng Bạch Đằng năm 938"), Tools()
    tools.fetcher = Index()
    core = Core(
        needs(["938"], ["Chiến thắng Bạch Đằng năm 938"]) | dict(subject=subject)
    )
    found = await knowledge.gathered(tools, "o", call, core, NOW)
    assert [row["title"] for row in found.sources][0] == "Trận Bạch Đằng (938)"
    assert len(found.articles) == 1 and len(found.whole) == 1


@pytest.mark.asyncio
async def test_a_title_on_something_else_is_not_taken():
    tools = Tools()
    tools.fetcher = Index()
    assert await knowledge.title_for(tools, request(), "quy trình pha cà phê") == ""


@pytest.mark.asyncio
async def test_the_searches_wait_for_the_articles():
    """One fetcher reads one page at a time: side by side the searches lost their pages."""
    order, tools = [], Tools()

    class Slow(Encyclopedia):
        async def fetch(self, url):
            await asyncio.sleep(0.01)
            order.append("article")
            return await super().fetch(url)

    async def search(owner, call, run_id):
        order.append("search")
        return PAGE, {"sources": []}, []

    tools.fetcher, tools.tool_search = Slow(), search
    core = Core(needs(["Hương Khê"], ["Phong trào Cần Vương"]))
    await knowledge.gathered(tools, "o", request(), core, NOW)
    assert order == ["article", "search"]


def test_many_sources_are_a_few_links():
    """Eight bare addresses filled half the screen under a deck (live 2026-12-29)."""
    rows = [
        dict(title=f"Bài {n}; phần [{n}]", url=f"https://a.vn/{n}_(x)")
        for n in range(6)
    ]
    found = knowledge.Found(text="x", sources=rows, checked=True, read=1, pieces=1)
    told = "\n".join(knowledge.notes(found))
    shown = knowledge.with_notes("Xong.", told)
    assert "[Bài 0; phần 0](https://a.vn/0_(x)), [Bài 1; phần 1]" in shown
    assert shown.endswith("và 2 trang khác.") and "a.vn/4" not in shown
    assert knowledge.with_notes(shown, told) is None


def test_what_should_not_be_done_is_not_put_right():
    """ "Không ngủ mùng" under "Không nên làm" became "Ngủ mùng" (measured 2026-12-29)."""
    page = "Ngủ mùng, mặc quần áo dài tay để tránh muỗi đốt."
    item = dict(
        quote="Không ngủ mùng, mặc quần áo ngắn tay.",
        evidence="Ngủ mùng, mặc quần áo dài tay",
        fix="Ngủ mùng, mặc quần áo dài tay.",
    )
    said, pages = item["quote"], knowledge.plain(page)
    assert not knowledge.sound(item, said, pages, page, f"[Không nên làm] {said}")
    slide = dict(
        title="Nên và không nên",
        heads=["Nên làm", "Không nên làm"],
        left=["Ngủ mùng cả ban ngày.", "Dùng Paracetamol khi sốt 38,5 độ."],
        right=["Để nước đọng trong chai lọ, lốp xe."],
    )
    under = knowledge.points_under(dict(slides=[slide]))
    assert under == {
        "Ngủ mùng cả ban ngày.": "",
        "Để nước đọng trong chai lọ, lốp xe.": "",
    }


SECOND = "Đợt 2 từ ngày 30 tháng 3 đến ngày 30 tháng 4, ta đánh các đồi phía đông: A1, C1, D1."


async def anew(line, page=SECOND, last="same", title="Diễn biến: Đợt 2"):
    """The changes to a deck with one point that CORE calls wrong and cannot mend."""
    said = "Mục tiêu: Tiêu diệt cụm cứ điểm Bản Kéo ở phía bắc."
    deck = {"slides": [{"title": title, "bullets": [said]}]}
    found = knowledge.Found(text=f"{SECOND} Đợt 1 ta lấy Him Lam và Bản Kéo.")
    first = dict(s1=verdict("wrong", SECOND, said))
    core = Core(
        first, first, dict(s1=dict(page=page, line=line)), dict(s1=verdict(last))
    )
    under = knowledge.points_under(deck)
    changes = await knowledge.checked(request(), core, found, said, NOW, {}, under)
    assert len(changes) + len(found.open) == 1
    return changes, core


@pytest.mark.asyncio
async def test_a_point_that_stays_wrong_is_written_from_the_page():
    """Five points on the second attack told of the first, and the deck kept them all."""
    right = "Mục tiêu: Ta đánh các đồi phía đông A1, C1, D1."
    changes, core = await anew(right)
    assert [new for _, new in changes] == [right]
    assert "[Diễn biến: Đợt 2] Mục tiêu" in core.asked[2][0]
    assert f"[Diễn biến: Đợt 2] {right}" in core.asked[3][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        dict(line=""),
        dict(line="Mục tiêu: Ta đánh các đồi phía đông E1, H6."),
        dict(line="Mục tiêu: Ta đánh các đồi phía đông trong 56 ngày."),
        dict(line="Kết quả: Ta đánh các đồi phía đông A1, C1."),
        dict(line="Mục tiêu: Ta đánh các đồi phía đông.", page="Trang bịa ra câu này."),
        dict(line="Mục tiêu: Ta đánh các đồi phía đông.", last="wrong"),
        dict(line="Mục tiêu: Ta đánh các đồi phía đông.", title="Diễn biến: Đợt 3"),
    ],
)
async def test_a_new_line_the_page_does_not_hold_is_not_used(options):
    changes, _ = await anew(**options)
    assert not changes


@pytest.mark.asyncio
async def test_a_sentence_of_an_essay_is_not_written_anew():
    """A sentence leans on the ones beside it; only the points of a deck stand alone."""
    said = "Ta đánh Bản Kéo trong đợt 2 của chiến dịch."
    first = dict(s1=verdict("wrong", SECOND, said))
    found, core = knowledge.Found(text=SECOND), Core(first, first)
    assert not await knowledge.checked(request(), core, found, said, NOW)
    assert found.open == [said] and len(core.asked) == 2


@pytest.mark.asyncio
async def test_a_cell_of_a_table_is_not_written_anew():
    """ "0 chiếc" in the column of one army became the tanks the other one lost."""
    page = "Pháp có 10 xe tăng bị phá hủy hoặc bị thu giữ trong chiến dịch này."
    table = [["Loại", "Pháp", "Việt Nam"], ["Xe tăng", "10 chiếc", "0 chiếc"]]
    deck = {"slides": [{"title": "Tổn thất", "table": table}]}
    first = dict(s1=verdict("same"), s2=verdict("wrong", page, "0 chiếc"))
    found, core = knowledge.Found(text=page), Core(first, dict(s1=first["s2"]))
    cells, under = knowledge.cells(deck), knowledge.points_under(deck)
    assert not await knowledge.checked(request(), core, found, "", NOW, cells, under)
    assert found.open == ["0 chiếc"] and len(core.asked) == 2


@pytest.mark.asyncio
async def test_the_days_of_a_stage_in_a_title_are_written_from_the_page():
    said, right = (
        "Diễn biến: Đợt 2 (13/4 - 17/4)",
        "Diễn biến: Đợt 2 (30/3 - 30/4) của chiến dịch",
    )
    first = dict(s1=verdict("wrong", SECOND, said))
    found = knowledge.Found(text=f"{SECOND} Ngày 13/4 mưa, ngày 17/4 tạnh.")
    core = Core(
        first, first, dict(s1=dict(page=SECOND, line=right)), dict(s1=verdict("same"))
    )
    changes = await knowledge.checked(request(), core, found, said, NOW, {}, {})
    assert changes == [(said, right)]


def test_the_list_of_slides_is_no_source():
    """Four points of a deck ended in "[Outline]" (in the running app, 2026-12-30)."""
    said = {
        "bullets": ["Bướm non chờ cánh khô [Outline].", "Cây [dàn ý]", "Lá [ghi chú]"]
    }
    assert knowledge.corrected(said, {}) == {
        "bullets": ["Bướm non chờ cánh khô.", "Cây", "Lá [ghi chú]"]
    }


@pytest.mark.parametrize(
    "subject, text, kept",
    [
        ("Du lịch Hà Giang", "Tuyến vận tải bí mật trên biển, có sông và làng.", False),
        ("Du lịch Hà Giang", "Phố cổ Đồng Văn thuộc tỉnh Hà Giang.", True),
        # Without a proper name there is nothing sure to look for.
        ("Vòng đời của bướm", "Côn trùng cánh vảy.", True),
        ("", "Bất kỳ bài nào.", True),
    ],
)
def test_an_article_that_never_names_the_subject_is_no_source(subject, text, kept):
    """ "Đường Hồ Chí Minh trên biển" stood among the sources on Hà Giang (2026-12-30)."""
    assert knowledge.on_subject(SimpleNamespace(text=text, title=""), subject) is kept


def test_the_price_of_the_user_is_not_held_against_another_company():
    ask = "làm slide giới thiệu tour Đà Lạt 3 ngày 2 đêm giá 2,9 triệu"
    assert knowledge.own_price("2.900.000", ask)
    assert knowledge.own_price("Giá tour: 2,9 triệu đồng/khách", ask)
    assert not knowledge.own_price("5.886.000", ask)
    assert not knowledge.own_price("Đà Lạt cao 1.500 m", ask)


def test_a_title_in_capitals_names_nobody():
    """The cover line of a tour was told as written from memory (2026-12-30)."""
    title = "3 Ngày 2 Đêm - Giá Rẻ - Trải Nghiệm Đầy Đủ"
    assert knowledge.strangers(title, "tour Đà Lạt") == []
    assert knowledge.strangers("Người mẹ của Kim Lân", "một trang khác") == ["Kim Lân"]


def test_a_fraction_is_no_day():
    said = "Học sinh nêu tên phân số 1/2, 1/4, 3/5."
    assert knowledge.strangers(said, "bài phân số lớp 4") == []
    assert knowledge.strangers("Trận đánh ngày 1/4", "ngày 2/5") == ["1/4"]


@pytest.mark.asyncio
async def test_an_article_that_waits_for_its_turn_loses_no_time(monkeypatch):
    lock = asyncio.Lock()
    await lock.acquire()
    asyncio.get_running_loop().call_later(0.1, lock.release)

    async def fetch(address):
        """The fetcher is used by one turn at a time."""
        async with in_turn(lock, 5):
            return address

    monkeypatch.setattr(knowledge, "ARTICLE_SECONDS", 0.05)
    tools = SimpleNamespace(app=None, fetcher=SimpleNamespace(fetch=fetch))
    assert await knowledge.opened(tools, request(), "https://a.vn") == "https://a.vn"
