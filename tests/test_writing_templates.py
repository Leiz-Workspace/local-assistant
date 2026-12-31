"""Essays, lesson plans, stories, poems and scripts as Word files (ADR-238)."""

import asyncio
import json
import re
from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.harness import document_tools, writing_files
from apps.harness.inference import IncompleteCompletion
from src.application.services import template_catalog, verse
from src.application.services import writing_templates as writing
from src.application.services.document_templates import TemplateError
from src.application.services.office_plan_contract import validate_plan
from src.application.services.plan_script import (
    NO_QUOTES,
    ONE_LINE,
    without_east_asian,
)
from src.infrastructure.office_create_worker import create

LIBRARY = writing.library()
PROSE = "Buổi sáng ở làng bắt đầu bằng tiếng gà và mùi khói bếp bay ngang vườn cau. "


def sample(schema, key=""):
    """A value that follows a response schema."""
    if "enum" in schema:
        return schema["enum"][0]
    if schema.get("pattern") in (ONE_LINE, NO_QUOTES):
        return "Nội dung"
    if key == "giay":
        return "15"
    if "pattern" in schema:
        count = int(re.search(r"\{(\d+)\}\$$", schema["pattern"])[1]) + 1
        return " ".join(PROSE.replace(".", "").split()[:count])
    if schema["type"] == "string":
        return {"title": "Buổi sáng ở làng Vân", "who": "Lan"}.get(key, "Nội dung")
    if schema["type"] == "object":
        return {name: sample(part, name) for name, part in schema["properties"].items()}
    count = max(1, schema.get("minItems", 1))
    if schema["items"].get("pattern") in (ONE_LINE, NO_QUOTES):
        return [f"{PROSE * 2}Đoạn {index}." for index in range(count)]
    return [sample(schema["items"], key) for _ in range(count)]


def book(chapters=3):
    """The values of a story in chapters."""
    body = [PROSE * 3, "- Con về rồi đây!", "***", PROSE]
    return dict(
        title="Làng Vân",
        facts={},
        chapters=[dict(title=f"Khói bếp {n}", body=body) for n in range(chapters)],
    )


def test_a_thesis_has_its_fixed_pages_before_and_after_the_chapters():
    template = LIBRARY["luan-van"]
    body = [dict(heading="Khái niệm", paragraphs=[PROSE])]
    chapters = [dict(title="Cơ sở lý luận", body=body)]
    values = dict(title="Mạng xã hội", facts={}, chapters=chapters)
    layout = writing.compose(template, values, 2026)
    validate_plan("form", layout)
    (contents,) = [block for block in layout["blocks"] if block["type"] == "contents"]
    assert [entry["text"] for entry in contents["entries"]] == [
        "LỜI CAM ĐOAN",
        "LỜI CẢM ƠN",
        "Chương 1. Cơ sở lý luận",
        "1.1. Khái niệm",
        "TÀI LIỆU THAM KHẢO",
        "PHỤ LỤC",
    ]
    with pytest.raises(TemplateError):
        writing.check_template({**template, "back": [dict(heading="A")]}, "t")


@pytest.mark.parametrize("key", LIBRARY)
def test_every_template_makes_a_sound_word_file(key):
    """The schema can be answered, the answer read back and the page drawn and checked."""
    template = LIBRARY[key]
    if template["way"] == "chapters":
        values = book()
        if template["look"] != "truyen":
            for chapter in values["chapters"]:
                chapter["body"] = [dict(heading="Mục", paragraphs=[PROSE])] * 2
    else:
        answer = sample(writing.schema(template, {}))
        values, missing = writing.clean_answer(template, answer, "")
        assert len(missing) == len(template.get("facts", ()))
        assert template["name"] in writing.instructions(template, {})
    layout = writing.compose(template, values, 2026)
    content, _ = create("form", validate_plan("form", layout), [])
    assert content[:2] == b"PK"


def test_the_library_covers_what_was_asked_for():
    """Essays, lesson plans, novels and poems; lesson plans serve both editions."""
    groups = {item["group"] for item in LIBRARY.values()}
    assert {"Bài văn", "Giáo án", "Truyện và văn xuôi", "Thơ"} <= groups
    for item in LIBRARY.values():
        if item["group"] == "Giáo án":
            assert item["editions"] == ["ca_nhan", "hanh_chinh"]
        if item["group"] in ("Bài văn", "Truyện và văn xuôi", "Thơ"):
            assert item["editions"] == ["ca_nhan"]


@pytest.mark.parametrize(
    "request_text,size",
    [
        ("viết truyện ngắn 3 trang", {"pages": 3}),
        ("tiểu thuyết mười chương", {"chapters": 10}),
        ("đoạn văn 200 chữ cho lớp 9", {"words": 200, "grade": 9}),
        ("bài nghị luận 1.500 từ", {"words": 1500}),
        ("bài văn 300 - 400 chữ", {"words": 400}),
        ("bài thơ năm chữ gồm 4 khổ", {"stanzas": 4}),
        ("bài thơ lục bát 12 câu", {"lines": 12}),
        ("viết bài văn tả mẹ", {}),
    ],
)
def test_the_length_comes_from_the_request(request_text, size):
    """A form of verse ("năm chữ") is not a length."""
    assert writing.asked_size(request_text) == size


def test_a_school_essay_is_as_long_as_its_year_writes():
    """Class three writes a third of a page, class nine two pages."""
    essay = LIBRARY["ta-nguoi"]
    assert (
        writing.length(essay, {"grade": 3})[1]
        < 200
        < 500
        < writing.length(essay, {"grade": 9})[0]
    )
    assert writing.length(essay, {"grade": 3, "words": 400})[0] == 360


def test_too_much_for_one_file_is_said():
    """Fifty chapters are more than one turn writes."""
    novel = LIBRARY["tieu-thuyet"]
    assert writing.chapter_count(novel, {"chapters": 50}) == writing.MOST_CHAPTERS
    assert "50 chương" in writing.shortened(novel, {"chapters": 50})
    assert writing.shortened(novel, {"chapters": 5}) == ""
    assert "9000 chữ" in writing.shortened(LIBRARY["truyen-ngan"], {"words": 9000})


def test_names_the_user_never_gave_stay_off_the_page():
    """An invented school is dropped and shows as dots in a lesson plan."""
    template = LIBRARY["giao-an-trung-hoc"]
    answer = sample(writing.schema(template, {}))
    answer.update(truong="Trường THCS Nguyễn Du", mon="Toán", lop="7")
    values, missing = writing.clean_answer(template, answer, "giáo án Toán lớp 7")
    assert values["facts"] == {"mon": "Toán", "lop": "7"} and "Trường" in missing
    shown = str(writing.compose(template, values, 2026))
    assert "Nguyễn Du" not in shown and f"Trường: {writing.DOTS}" in shown


def test_the_key_of_a_test_is_drawn_from_its_questions():
    """Numbers run through both parts and the answers stand on their own page."""
    template = LIBRARY["de-kiem-tra"]
    values = dict(
        title="Kiểm tra",
        facts={},
        doc_hieu=[],
        trac_nghiem=[
            dict(question="2 + 2 = ?", options=["3", "4", "5", "6"], answer="B")
        ],
        tu_luan=[dict(question="Giải x + 1 = 3", answer="x = 2")],
    )
    layout = writing.compose(template, values, 2026)
    grids = [block for block in layout["blocks"] if block["type"] == "grid"]
    assert grids[0]["rows"] == [["Câu", "1"], ["Đáp án", "B"]]
    assert "Câu 2. " in str(layout) and "x = 2" in str(layout)


def test_the_contents_list_every_heading_with_its_page():
    """Each entry points at its own heading, in the order of the document."""
    layout = writing.compose(LIBRARY["tieu-thuyet"], book(3), 2026, [3, 7, 12])
    (contents,) = [block for block in layout["blocks"] if block["type"] == "contents"]
    assert [entry["page"] for entry in contents["entries"]] == [3, 7, 12]
    headings = [block for block in layout["blocks"] if block.get("level")]
    assert [entry["text"] for entry in contents["entries"]] == [
        block["runs"][0]["text"] for block in headings
    ]


@pytest.mark.parametrize("raw", [None, {}, {"title": ""}, {"title": "A", "verses": 3}])
def test_a_broken_answer_is_refused(raw):
    """The caller then plans the file the ordinary way."""
    with pytest.raises((TemplateError, KeyError)):
        writing.clean_answer(LIBRARY["tho-luc-bat"], raw, "")


# ---------------------------------------------------------------------------------------------
# Writing with a scripted CORE.

GOOD = [
    dict(
        cau_1="Mẹ ngồi bên hiên vắng",
        cau_2="Nhặt từng ngọn rau non",
        cau_3="Nắng chiều rơi trên tóc",
        cau_4="Thương mẹ nhiều hơn con",
    ),
]
BAD = [dict(GOOD[0], cau_4="Thương mẹ nhiều hơn xưa")]


class Core:
    """Answers each question of the host from a list and keeps what it was asked."""

    def __init__(self, *answers):
        """``answers`` are values, or exceptions to raise."""
        self.answers, self.asked = list(answers), []

    async def plan(self, messages, *, schema, temperature=0, **_):
        """The next answer, as the inference service returns it."""
        if "cap_1" in schema["properties"]:
            names = schema["properties"]["cap_1"]["required"][1:]
            words = dict(quan_he="vợ chồng") | dict(zip(names, ("em", "anh")))
            return json.dumps(dict(cap_1=words), ensure_ascii=False), {}
        self.asked.append(
            dict(messages=messages, schema=schema, temperature=temperature)
        )
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer, ensure_ascii=False), {}


class Office:
    """Draws the page in this process; the PDF only fails, as when LibreOffice is missing."""

    def __init__(self):
        """Keep the layouts drawn."""
        self.layouts = []

    async def create(self, kind, layout, images=()):
        """The real worker function."""
        self.layouts.append(layout)
        return create(kind, validate_plan(kind, layout), [])

    async def convert(self, *_):
        """No PDF."""
        raise writing_files.OfficeWorkerError("convert_failed")


def written(monkeypatch, request_text, *answers, way=None):
    """Run one request against the scripted CORE; return the result, CORE and the office."""
    core, office = Core(*answers), Office()
    monkeypatch.setattr(document_tools, "planner", lambda tools: core)
    call = SimpleNamespace(
        identifier="1",
        name="docx",
        argument=request_text,
        owner_text=request_text,
        messages=[dict(role="user", content="/docx " + request_text)],
        evidence=(),
        given=(),
        read=False,
        attachments=(),
    )
    tools = SimpleNamespace(
        clock=lambda: datetime(2026, 12, 28).astimezone(), app=None, office=office
    )
    way = way or writing_files.written_file
    return asyncio.run(way(tools, call)), core, office


def pick(key, words="new"):
    """CORE's answer to the choice."""
    return dict(words=words, template=key, question=False)


def test_a_poem_is_corrected_until_it_keeps_its_form(monkeypatch):
    """The broken rhyme is named to CORE and the second poem is kept."""
    built, core, _ = written(
        monkeypatch,
        "viết bài thơ năm chữ 1 khổ về mẹ",
        pick("tho-nam-chu"),
        dict(title="Mẹ", tac_gia="", verses=BAD),
        dict(title="Mẹ", tac_gia="", verses=GOOD),
    )
    assert "hơn con" in built[1]["page"] and len(core.asked) == 3
    assert "“xưa”" in core.asked[2]["messages"][-1]["content"]
    assert core.asked[1]["temperature"] > 0 and core.asked[0]["temperature"] == 0
    assert "4 câu thơ" in built[1]["review"][0]


def test_a_poem_that_stays_wrong_is_reported(monkeypatch):
    """After the last try the best poem is used and its fault told."""
    answer = dict(title="Mẹ", tac_gia="", verses=BAD)
    built, *_ = written(
        monkeypatch,
        "viết bài thơ năm chữ 1 khổ về mẹ",
        pick("tho-nam-chu"),
        *[answer] * writing_files.POEM_TRIES,
    )
    assert any("chưa đúng luật" in line for line in built[1]["review"])


SIX = ["Sân nhà nắng ghé hiên sau", "Con thuyền ngủ dưới bến sông"]
EIGHT = ["Mẹ ngồi nhặt lá trầu cau cuối chiều", "Gió đưa mùi lúa trên đồng về đây"]


def test_a_six_eight_poem_pairs_the_lines_that_rhyme(monkeypatch):
    """Lines come freely, the host joins them by rhyme, and CORE picks among sound pairs."""
    built, core, _ = written(
        monkeypatch,
        "viết bài thơ lục bát 4 câu về mẹ ra Word",
        pick("tho-luc-bat"),
        dict(title="Mẹ ra Word", ideas=["Mẹ nhặt trầu", "Con đi xa"], tac_gia=""),
        *[dict(cau_1=SIX, cau_2=EIGHT)] * writing_files.PAIR_TRIES,
        dict(so=1),
        dict(
            cau_1=["Gió đưa khói bếp liêu xiêu", "Trời xanh mây trắng ngang đầu"],
            cau_2=["Con đi muôn nẻo vẫn yêu mái nhà"],
        ),
        *[dict(cau_1=["Đò ngang chở nắng qua chiều"], cau_2=["Trăng lên"])] * 2,
        dict(so=1),
    )
    lines = built[1]["page"].split("\n")
    assert lines[0] == "MẸ" and SIX[0] in lines and EIGHT[0] in lines
    assert verse.faults("luc_bat", [line for line in lines[1:] if line]) == []
    choice = core.asked[5]["messages"][-1]["content"]
    assert f"{SIX[0]} / {EIGHT[0]}" in choice and f"{SIX[0]} / {EIGHT[1]}" not in choice
    assert "vần với “chiều”" in core.asked[6]["messages"][-1]["content"]


def test_a_story_is_planned_before_its_scenes():
    """Who tells it, the people and one event for each scene; only the last scene has an end."""
    template = LIBRARY["truyen-ngan"]
    count = writing.scene_count(template, {})
    plan = writing.story_plan(template, count)["properties"]
    assert plan[writing.PLOT]["minItems"] == plan[writing.PLOT]["maxItems"] == count
    assert set(plan[writing.TELLER]["enum"]) == set(writing.TELLERS)
    event = plan[writing.PLOT]["items"]["properties"]
    assert all(set(line) == {"type", "pattern"} for line in event.values())
    middle, last = (writing.scene(220, 340, end) for end in (False, True))
    assert list(middle["properties"]) == ["doan"]
    assert list(last["properties"]) == ["doan", writing.ENDING]
    # The story ends in the telling: 49 of 162 stopped at a line of speech (2026-12-30).
    end = last["properties"][writing.ENDING]["items"]["pattern"]
    assert re.search(end, "Cơn mưa đã tạnh.") and not re.search(end, "– Anh hứa sao?")
    pattern = without_east_asian(last)["properties"]["doan"]["items"]["pattern"]
    assert re.search(pattern, "Cơn mưa đêm nay.")
    assert not re.search(pattern, "- 'Ai?'") and not re.search(pattern, "mưa 雨")


def test_a_paragraph_that_met_the_cap_ends_with_a_sentence():
    """Nothing longer can be answered, and what was cut goes back to a full stop."""
    line = "".join(f"Mưa rơi trên mái tôn số {n} suốt đêm dài. " for n in range(40))
    assert not re.search(NO_QUOTES, line) and re.search(NO_QUOTES, line[:900])
    (kept,) = writing.story_lines([line[:900]])
    assert kept.endswith("dài.") and len(kept) > 800


def test_a_longer_story_has_more_scenes_not_longer_ones():
    """A slot does not grow with the length, the number of slots does."""
    template = LIBRARY["truyen-ma"]
    short, long = (writing.scene_count(template, {"words": n}) for n in (500, 2200))
    assert 2 <= short < long <= 8


def test_a_story_of_a_given_length_has_no_room_for_twice_as_much():
    """Five scenes of three stretches made 2261 words of "khoảng 1000 chữ" (2026-12-31)."""
    template, size = LIBRARY["truyen-ngan"], {"words": 1000}
    count, (low, high) = (
        writing.scene_count(template, size),
        writing.length(template, size),
    )
    pair = dict(ai="Ông", voi="Bé", tu_xung="ông", goi_nguoi_kia="cháu")
    told = writing.scene(
        low // count, high // count, False, [pair], writing.sized(size)
    )
    most = told["properties"]["doan"]["maxItems"]
    whole = count * most * writing.STRETCH_WORDS + writing.ENDING_WORDS
    assert low <= whole <= high * 1.2
    # A story whose stretches turned out longer has room for fewer of them.
    long = writing.scene(500, 700, False, [pair], True, 340)
    assert long["properties"]["doan"]["maxItems"] == 2
    free = writing.scene(low // count, high // count, False, [pair])
    assert free["properties"]["doan"]["maxItems"] > most and not writing.sized({})


def test_a_scene_told_again_in_other_words_is_left_out():
    """CORE went round one scene changing a word each time; short answers may come twice."""
    first = (
        "Ông Nam nhìn bà Sáu, đôi mắt bà mờ mịt, rồi ông chậm rãi dựng xe vào lề đường."
    )
    again = (
        "Ông Nam nhìn bà Sáu, đôi mắt bà mơ hồ, rồi ông chậm rãi dựng xe vào lề đường."
    )
    other = "Trời hửng, chợ Bình Điền lên đèn, mùi cá và mùi rau ướt quyện vào nhau."
    lines = [first, "- Vâng ạ.", again, "- Vâng ạ.", other]
    assert writing.story_lines(lines) == [first, "- Vâng ạ.", "- Vâng ạ.", other]


def test_an_answer_going_round_in_circles_is_drawn_again(monkeypatch):
    """A phrase written four times running is never a sentence; ordinary doubling is."""
    assert writing.looping("Sợ gì chứ gì chứ gì chứ gì chứ gì chứ gì.")
    assert not writing.looping("Đi đi, đi đi con, mưa rơi, mưa rơi.")
    loop = dict(title="Mẹ sợ" + " chứ gì" * 8, tac_gia="", verses=GOOD)
    built, core, _ = written(
        monkeypatch,
        "viết bài thơ năm chữ 1 khổ về mẹ",
        pick("tho-nam-chu"),
        loop,
        dict(title="Mẹ", tac_gia="", verses=GOOD),
    )
    assert "chứ gì" not in built[1]["page"] and len(core.asked) == 3


def test_gaps_in_brackets_become_dots_and_are_told(monkeypatch):
    """ "[Tên giám đốc]" is for the user to fill in; a formula in brackets stays."""
    values = dict(title="Tất niên", loi=["Kính mời ông [Tên giám đốc] lên sân khấu."])
    assert writing.blanks(values) == ["Tên giám đốc"]
    assert (
        writing.plain(values["loi"][0]) == f"Kính mời ông {writing.DOTS} lên sân khấu."
    )
    assert writing.plain("[Ar] 3d6 4s2; [0; 5]") == "[Ar] 3d6 4s2; [0; 5]"


@pytest.mark.parametrize(
    "said,title",
    [
        ("Mẹ ra Word", "Mẹ"),
        ("Đề kiểm tra Hóa (file Word)", "Đề kiểm tra Hóa"),
        ("Soạn thảo văn bản trong Word", "Soạn thảo văn bản trong Word"),
        ("Word", "Word"),
        ("Mùa thu", "Mùa thu"),
    ],
)
def test_the_title_leaves_out_the_file(said, title):
    """The request's words about the file are not the name of the work."""
    assert writing.clean_title(said) == title


def test_the_subject_the_user_typed_short_is_kept():
    """ "Hóa học" from CORE for the "Hóa" of the request."""
    template = LIBRARY["de-kiem-tra"]
    facts, _ = writing.clean_facts(
        template, dict(mon="Hóa học"), "đề kiểm tra Hóa lớp 10"
    )
    assert facts["mon"] == "Hóa"


def paper_outline(count):
    """An outline of a paper; the second section of each chapter waits for figures."""
    plan = outline(count)
    for chapter in plan["chapters"]:
        chapter["sections"] = [
            dict(name=name, found=place == 1)
            for place, name in enumerate(chapter["sections"])
        ]
    return plan


def outline(count):
    """An outline of a novel or a paper."""
    chapters = [
        dict(
            title=f"Chương {n}",
            plot=f"Việc {n}",
            sections=["Khái niệm", "2. Thực trạng"],
        )
        for n in range(1, count + 1)
    ]
    people = [
        dict(name="Lan", gioi="nữ", tuoi=30, who="Cô giáo"),
        dict(name="Hải", gioi="nam", tuoi=34, who="Thợ mộc"),
    ]
    return dict(title="Làng Vân", tac_gia="", people=people, chapters=chapters)


TOLD = [
    ("Lan mở cổng, gió sớm lùa qua hiên.", "Hải kéo xe đất về sân đình."),
    ("Lò nung tắt giữa đêm mưa lớn.", "Cả làng thức chuyền nhau từng bó củi."),
    ("Chuyến hàng đầu tiên rời bến sông.", "Lan viết tên làng lên chiếc bình cuối."),
]


def chapter(number):
    """A chapter told in the two scenes of its outline."""
    first, second = TOLD[number - 1]
    return dict(canh_1=[first, "- Dạ."], canh_2=[second, "- Dạ."])


def test_a_novel_is_written_chapter_by_chapter(monkeypatch):
    """Each chapter is told the outline and how the one before it ended."""
    built, core, office = written(
        monkeypatch,
        "viết tiểu thuyết 3 chương về làng nghề",
        pick("tieu-thuyet"),
        outline(3),
        *[chapter(n) for n in range(1, 4)],
    )
    assert "3 chương" in built[1]["review"][0]
    assert "Việc 3" in core.asked[2]["messages"][-1]["content"]
    assert "Hải kéo xe đất" in core.asked[3]["messages"][-1]["content"]
    assert "canh_1: Khái niệm" in core.asked[2]["messages"][-1]["content"]
    assert any(block["type"] == "contents" for block in office.layouts[0]["blocks"])


def test_a_paper_keeps_the_sections_of_its_outline(monkeypatch):
    """The sections are named once, in the outline, and only their text is asked for."""
    told = [dict(paragraphs=[f"{PROSE}{n}", PROSE + "x"]) for n in range(6)]
    built, core, _ = written(
        monkeypatch,
        "viết tiểu luận 3 chương về làng nghề",
        pick("tieu-luan"),
        paper_outline(3),
        *told,
    )
    page = built[1]["page"]
    assert "1.2. Thực trạng" in page and page.count(PROSE + "x") == 1
    first, second = [asked["messages"][-1]["content"] for asked in core.asked[2:4]]
    assert "chỉ viết mục “Khái niệm”" in first
    assert "CHƯA đưa số liệu" in second and "CHƯA đưa số liệu" not in first
    assert any("chưa có số liệu của người dùng" in n for n in built[1]["review"])


def test_a_story_told_twice_is_told_once():
    """Speech gets its own line, a repeated paragraph goes, and no break ends the story."""
    told = f"{PROSE}Tùng nói: – Mẹ ơi, con về rồi."
    kept = "– Anh thấy gì không? – Lan hỏi, giọng run."
    assert writing.story_lines(["– Em xin ạ. Anh gật ngay: – Được thôi."]) == [
        "– Em xin ạ. Anh gật ngay:",
        "– Được thôi.",
    ]
    assert writing.story_lines([kept]) == [kept]
    assert writing.story_lines([told, "***", told, "***"]) == [
        f"{PROSE}Tùng nói:",
        "– Mẹ ơi, con về rồi.",
    ]


def test_an_essay_cannot_quote_from_memory():
    """CORE made up lines of famous poems; text the user gave may be quoted."""
    template = LIBRARY["nghi-luan-van-hoc"]
    line = writing.schema(template, {})["properties"]["than_bai"]["items"]["pattern"]
    quote = "Nhà thơ viết: “Áo bào thay chiếu”"
    assert not re.search(line, quote) and re.search(line, PROSE)
    assert writing.NO_QUOTE_NOTE in writing.instructions(template, {})
    given = writing.schema(template, {}, True)["properties"]["than_bai"]["items"]
    assert re.search(given["pattern"], quote)


def test_an_exercise_prints_the_sentences_it_asks_about():
    """A worksheet said "các câu sau" and none followed."""
    template = LIBRARY["phieu-bai-tap"]
    raw = sample(writing.schema(template, {}))
    row = dict(
        question="Điền dấu vào các câu sau.",
        items=["a) Em ăn cơm", "Mẹ ơi"],
        answer="…",
    )
    raw["bai_tap"] = [row] * 4
    values, _ = writing.clean_answer(template, raw, "")
    assert values["bai_tap"][0]["items"] == ["Em ăn cơm", "Mẹ ơi"]
    layout = writing.compose(template, values, 2026)
    text = json.dumps(layout, ensure_ascii=False)
    assert "a) Em ăn cơm" in text and "b) Mẹ ơi" in text


EVENTS = [
    "Ông Nam dắt xe ra khỏi ngõ lúc trời còn tối.",
    "Người khách đầu tiên quên chiếc túi vải trên yên.",
    "Cả buổi trưa ông đi dọc bến tàu hỏi thăm chủ túi.",
    "Mưa ập xuống đúng lúc cây cầu cũ hiện ra trước mặt.",
    "Bà cụ bán nước nhận ra nét chữ của con trai mình.",
]
END = "Từ đó, sáng nào ông Nam cũng tưới cây trước khi nổ máy."


def story_plan():
    """The plan of a story of five scenes."""
    events = [dict(o_dau="Bến tàu", viec=text, thay_doi="Trời sáng") for text in EVENTS]
    return dict(
        title="Chiếc túi",
        tac_gia="",
        nhan_vat_chinh=[
            dict(
                ten="Nam",
                goi="ông Nam",
                gioi="nam",
                tuoi=60,
                thay_ten="ông",
                la_ai="Xe ôm",
                muon="Trả túi",
            )
        ],
        xung_ho=[dict(ai="ông Nam", voi="bà cụ", tu_xung="tôi", goi_nguoi_kia="bà")],
        chi_tiet=[dict(ten="túi thư", ta="vải bạt xanh, đeo bên vai trái")],
        nguoi_ke="ngoi_ba",
        dien_bien=events,
    )


def told_scene(number):
    """A scene of a hundred and twenty words that no other scene shares."""
    more = [" ".join(f"{word}{number}{n}" for n in range(30)) for word in "abcd"]
    return [EVENTS[number], *more]


def test_a_scene_sees_the_plan_and_only_the_last_lines(monkeypatch):
    """With the whole text before it CORE copied its own scenes (live 2026-12-28)."""
    scenes = [dict(doan=told_scene(n)) for n in range(5)]
    scenes[4][writing.ENDING] = [END]
    built, core, _ = written(
        monkeypatch,
        "viết truyện ngắn về người chạy xe ôm",
        pick("truyen-ngan"),
        story_plan(),
        *scenes,
    )
    page = built[1]["page"]
    assert all(text in page for text in EVENTS) and END in page
    third = core.asked[4]["messages"][-1]["content"]
    assert "không xưng “tôi”" in third and "Chỉ viết cảnh 3" in third
    assert "d129" in third and "a10" not in third
    assert not any("cái kết" in line for line in built[1]["review"])


def test_a_scene_told_again_is_drawn_once_more(monkeypatch):
    """A story whose end only repeats is said to have none."""
    scenes = [dict(doan=told_scene(n)) for n in range(5)]
    scenes[4][writing.ENDING] = [EVENTS[0]]
    built, core, _ = written(
        monkeypatch,
        "viết truyện ngắn về người chạy xe ôm",
        pick("truyen-ngan"),
        story_plan(),
        scenes[0],
        dict(doan=told_scene(0)),
        *scenes[1:],
        scenes[4],
        scenes[4],
    )
    heats = [item["temperature"] for item in core.asked]
    # The last scene, too, is drawn again for its end, twice at most.
    assert len(heats) == 10 and heats[4] > heats[3] and heats[9] == heats[8] > heats[7]
    assert any("cái kết" in line for line in built[1]["review"])


def test_a_last_scene_without_an_end_is_drawn_once_more(monkeypatch):
    """The end that was told before is dropped as said twice; the second try has one."""
    scenes = [dict(doan=told_scene(n)) for n in range(5)]
    lost = scenes[4] | {writing.ENDING: [EVENTS[0]]}
    built, core, _ = written(
        monkeypatch,
        "viết truyện ngắn về người chạy xe ôm",
        pick("truyen-ngan"),
        story_plan(),
        *scenes[:4],
        lost,
        scenes[4] | {writing.ENDING: [END]},
    )
    assert built[1]["page"].rstrip().endswith(END)
    assert not any("cái kết" in line for line in built[1]["review"])


def test_a_scene_with_a_word_of_another_language_is_drawn_once_more(monkeypatch):
    """ "Tiệm Bakery Bà Tư" (2026-12-30); a word of the outline is no such word."""
    scenes = [dict(doan=told_scene(n)) for n in range(5)]
    scenes[4][writing.ENDING] = [END]
    mixed = dict(doan=[*told_scene(1), "Bà đứng trong tiệm Bakery nhìn ra đường."])
    plan = story_plan()
    plan["chi_tiet"][0]["ta"] = "một chiếc vali xanh"
    scenes[2]["doan"].append("Anh đặt chiếc vali xuống hiên nhà.")
    built, core, _ = written(
        monkeypatch,
        "viết truyện ngắn về người chạy xe ôm",
        pick("truyen-ngan"),
        plan,
        scenes[0],
        mixed,
        *scenes[1:],
    )
    heats = [item["temperature"] for item in core.asked]
    assert len(heats) == 8 and heats[4] > heats[3]
    page = built[1]["page"]
    assert "Bakery" not in page and "chiếc vali" in page


def test_the_answer_of_a_choice_is_worked_out_first():
    """The letter was guessed before the sum; the working is asked for and not printed."""
    template = LIBRARY["de-kiem-tra"]
    part = next(item for item in template["parts"] if item.get("options"))
    asked = list(writing.part_schema(part)["items"]["properties"])
    assert asked.index(writing.WORKING) < asked.index("answer")
    row = dict(
        question="1/2 + 1/2 = ?", options=list("1234"), cach_tinh="2/2", answer="A"
    )
    (kept,) = writing.clean_part(part, [row])
    assert writing.WORKING not in kept and kept["answer"] == "A"


def test_numbers_cut_out_of_the_question_are_not_items():
    """CORE listed 24 and 36 under "Rút gọn 24/36"."""
    part = LIBRARY["phieu-bai-tap"]["parts"][1]
    row = dict(question="Rút gọn 24/36", items=["24", "36"], answer="2/3")
    assert "items" not in writing.clean_part(part, [row])[0]


def test_couplets_that_break_the_rule_are_left_out():
    """Equal halves, an oblique tone, then an even one."""
    good = dict(
        ve_tren="Cửa mở bốn phương tài lộc đến", ve_duoi="Nhà vui muôn nẻo phúc xuân về"
    )
    bad = {**good, "ve_tren": "Cửa mở bốn phương"}
    assert writing.sound_couplets([good, bad, good]) == [good]


def test_the_scenes_of_a_video_are_numbered_by_the_host():
    """The number column is never asked for and the seconds are digits."""
    parts = LIBRARY["kich-ban-video"]["parts"]
    part = next(item for item in parts if item["key"] == "phan_canh")
    asked = writing.part_schema(part)["items"]["properties"]
    assert "canh" not in asked and re.search(asked["giay"]["pattern"], "15")
    row = dict(hinh="Ly cà phê", loi="Chào bạn", am_thanh="Nhạc", giay="15")
    assert [r["canh"] for r in writing.clean_part(part, [row, row])] == ["1", "2"]


def test_the_chapters_written_before_a_failure_are_kept(monkeypatch):
    """The answer says how many of the chapters exist."""
    built, *_ = written(
        monkeypatch,
        "viết tiểu thuyết 3 chương về làng nghề",
        pick("tieu-thuyet"),
        outline(3),
        chapter(1),
        TimeoutError(),
    )
    assert any("1 trên 3 chương" in line for line in built[1]["review"])


def test_a_chapter_does_not_tell_the_one_before_again(monkeypatch):
    """The paragraphs of an earlier chapter are dropped where they come back."""
    built, _, _ = written(
        monkeypatch,
        "viết tiểu thuyết 2 chương về làng nghề",
        pick("tieu-thuyet"),
        outline(2),
        chapter(1),
        dict(canh_1=[TOLD[0][0], TOLD[1][0]], canh_2=[TOLD[0][1], TOLD[1][1]]),
    )
    page = built[1]["page"]
    assert all(page.count(text) == 1 for pair in TOLD[:2] for text in pair)


@pytest.mark.parametrize(
    "answers", [(pick("khac"),), (pick("truyen-ngan", "given"),), (ValueError("x"),)]
)
def test_other_documents_go_the_ordinary_way(monkeypatch, answers):
    """No template, a text that already exists, or no answer: nothing is built here."""
    built, *_ = written(monkeypatch, "tạo báo cáo doanh thu", *answers)
    assert built is None


def test_an_answer_that_ran_to_the_limit_is_drawn_again(monkeypatch):
    """The second draw is a freer one."""
    built, core, _ = written(
        monkeypatch,
        "viết bài thơ năm chữ 1 khổ về mẹ",
        pick("tho-nam-chu"),
        IncompleteCompletion("INCOMPLETE"),
        dict(title="Mẹ", tac_gia="", verses=GOOD),
    )
    assert "hơn con" in built[1]["page"] and len(core.asked) == 3


def test_couplets_are_asked_for_until_enough_keep_the_rule(monkeypatch):
    """What breaks the rule stays off the page."""
    first = ["phú", "phát", "đến", "tới", "thắng"]
    rows = [
        dict(
            ve_tren=f"Cửa mở bốn phương tài lộc {end}",
            ve_duoi="Nhà vui muôn nẻo phúc xuân về",
        )
        for end in first
    ]
    odd = dict(ve_tren="Hàng trăm giá cả", ve_duoi="Doors open wide")
    built, core, _ = written(
        monkeypatch,
        "viết câu đối Tết",
        pick("cau-doi"),
        dict(title="Câu đối Tết", cau_doi=[odd, *rows[:2]]),
        dict(title="Câu đối Tết", cau_doi=rows),
    )
    assert "Doors" not in built[1]["page"] and "lộc thắng" in built[1]["page"]
    assert len(core.asked) == 3


def test_a_failed_work_leaves_the_file_to_the_ordinary_plan(monkeypatch):
    """A bad answer never ends the request."""
    built, *_ = written(
        monkeypatch, "viết truyện ngắn", pick("truyen-ngan"), dict(title="")
    )
    assert built is None


def test_a_lesson_on_a_form_asks_which_is_meant(monkeypatch):
    """ "Giáo án bài Đơn xin nghỉ học" is a lesson plan; a plain form asks nothing."""
    asked = []

    async def written_file(tools, call, owner):
        asked.append(call.owner_text)
        return b"PK", dict(title="Bài", work={}, review=[])

    async def templated_file(tools, owner, call, template):
        return b"PK", template["id"]

    monkeypatch.setattr(writing_files, "written_file", written_file)
    monkeypatch.setattr(document_tools, "templated_file", templated_file)

    def run(text):
        call = SimpleNamespace(
            identifier="1",
            name="docx",
            argument=text,
            owner_text=text,
            messages=[dict(role="user", content=text)],
            evidence=(),
            attachments=(),
        )
        tools = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
        return asyncio.run(document_tools.planned_file(tools, "o", call, "docx"))

    assert (
        run("Tạo file Word đơn xin nghỉ học cho con")[1] == "don-nghi-hoc" and not asked
    )
    assert (
        run("Soạn giáo án bài viết đơn xin nghỉ học lớp 6 ra Word")[1]["title"] == "Bài"
    )
    assert len(asked) == 1


def test_the_answer_reads_what_the_file_holds():
    """The observation names the template, the counts and the words of the file."""
    row = dict(id="a", name="me.docx", media_type="x", size=1, sha256="0" * 64)
    plan = dict(
        title="Mẹ",
        work=dict(id="tho-luc-bat", name="Bài thơ lục bát", basis=[]),
        review=["Host đếm trong tệp: 28 chữ."],
        page="MẸ\nSân nhà nắng ghé hiên sau",
    )
    text, result, _ = document_tools.creation_text("docx", row, plan)
    assert "Bài thơ lục bát" in text and "28 chữ" in text and "hiên sau" in text
    assert result["template"] == "tho-luc-bat"


def test_the_choice_lists_every_template_once():
    """CORE can only answer with an id of the running edition."""
    question = writing_files.pick_question(template_catalog.usable("writing"), "thơ")
    for key in LIBRARY:
        assert question.count(f"- {key}: ") == 1
    assert verse.FORMS.keys() >= {
        item["form"] for item in LIBRARY.values() if "form" in item
    }


def test_the_host_describes_the_work(monkeypatch):
    """Live 2026-12-28 the answer called written parts of a lesson plan empty."""
    scenes = [dict(doan=told_scene(n)) for n in range(5)]
    scenes[4][writing.ENDING] = [END]
    request = "viết truyện ngắn về người chạy xe ôm"
    answers = story_plan(), *scenes
    built, *_ = written(monkeypatch, request, pick("truyen-ngan"), *answers)
    assert re.search(r"Độ dài: khoảng \d+ chữ", built[1]["told"]["text"])
    asked = {**pick("truyen-ngan"), "question": True}
    built, *_ = written(monkeypatch, request, asked, *answers)
    assert "told" not in built[1]


def test_a_story_keeps_one_name_and_one_address_for_each_person():
    """Measured 2026-12-28: one man was "thầy Tu", "ông Tu" and "anh Thằng Tu" on a page."""
    task = writing.scene_task(LIBRARY["truyen-ngan"], story_plan(), 0, "", 300)
    assert "chỉ gọi là “ông Nam” hoặc “ông”" in task
    assert "ông Nam nói với bà cụ: xưng “tôi”, gọi “bà”" in task


@pytest.mark.parametrize(
    "told, lines",
    [
        (
            "- Anh về đi nhé, chị sẽ đợi anh, đừng lo gì cả, chị sẽ đợi anh, đừng lo gì cả, "
            "chị sẽ đợi anh, đừng lo gì cả",
            ["- Anh về đi nhé, chị sẽ đợi anh, đừng lo gì cả."],
        ),
        ("Cảnh 3 kết thúc khi ông Nam đứng trước cửa.", ["Ông Nam đứng trước cửa."]),
        ("- Chúc cháu may mắn,", ["- Chúc cháu may mắn."]),
        (
            "Ông hỏi: - Ai đó? Bà cụ đáp: - Tôi đây.",
            ["Ông hỏi:", "- Ai đó? Bà cụ đáp:", "- Tôi đây."],
        ),
        ("Mưa rơi, gió thổi. Mưa rơi, ông Nam đi tiếp.", None),
        ("Hết", []),
    ],
)
def test_what_is_no_part_of_a_story_is_taken_out(told, lines):
    """A speech that went round until the limit, and the words of the plan (2026-12-28)."""
    assert writing.story_lines(writing.plain_list([told])) == (
        [told] if lines is None else lines
    )


def test_a_long_sentence_is_told_once():
    """The end of a story said a whole sentence of the scene before it again (2026-12-28)."""
    said = "Ông Nam không còn thấy lạnh nữa vì trong lòng đã ấm lại."
    new = "Xe lăn bánh xuống dốc, đèn pha quét qua hàng thông im lìm bên con đường đất."
    lines = writing.story_lines([f"Trời tối dần. {said}", f"{new} {said}"])
    assert lines == [f"Trời tối dần. {said}", new]


def test_a_scene_is_told_what_stays_the_same():
    """A gold ring was a silver one two scenes later (measured 2026-12-28)."""
    told = writing.cast(story_plan())
    assert "túi thư: vải bạt xanh, đeo bên vai trái. Chỉ nhắc khi" in told


@pytest.mark.parametrize(
    "before, after, whole",
    [("lóe b", "a dưới ánh sáng.", "lóe ba dưới"), ("vào bộ", "máy cũ.", "bộ máy cũ.")],
)
def test_a_paragraph_cut_at_the_limit_is_put_together(before, after, whole):
    """One item holds LINE_CAP characters; CORE went on in the next one inside a word."""
    first = "x" * (writing.LINE_CAP - len(before) - 1) + " " + before
    (line,) = writing.rejoined([first, after])
    assert whole in line
    assert len(writing.rejoined([first[1:], after])) == 2


def test_a_paragraph_nobody_goes_on_with_ends_at_a_sentence():
    """Measured 2026-12-28: a page showed "như sợ làm v" and then a lone "+"."""
    head = "Mẹ dừng tay. "
    cut = head + "x" * (writing.LINE_CAP - len(head) - 2) + " v"
    assert writing.rejoined([cut, "+", "Tối đến."]) == ["Mẹ dừng tay.", "Tối đến."]
    assert writing.rejoined(["Hết.", "#ket", "***"]) == ["Hết.", "***"]


def test_the_plan_of_a_story_names_nobody_as_an_example():
    """Both stories measured 2026-12-28 had a Tu, the name in the example of the task."""
    task = writing.story_plan_task(LIBRARY["truyen-ngan"], 5)
    assert "Tu”" not in task and "cô giáo là nữ" in task


def test_an_answer_in_speech_has_its_own_line():
    """Turns run together are parted; the same person goes on after the narrator's words."""
    assert writing.story_lines(["– Cháu đợi ngoài kia. – Vâng ạ. – Về đi."]) == [
        "– Cháu đợi ngoài kia.",
        "– Vâng ạ.",
        "– Về đi.",
    ]
    aside = "– Cháu xem này, – ông Tu bảo. – Có gì lạ không?"
    assert writing.story_lines([aside]) == [aside]
    asked = "– Đi đâu đấy? – Bà cụ hỏi. – Dạ, cháu về."
    assert writing.story_lines([asked])[0] == "– Đi đâu đấy? – Bà cụ hỏi."


def test_a_section_that_was_cut_off_is_written_shorter(monkeypatch):
    """Measured 2026-12-29: one long chapter ended a thesis after two of its five chapters."""
    told = [dict(paragraphs=[f"{PROSE}{n}"]) for n in range(6)]
    cut = writing_files.IncompleteCompletion("INCOMPLETE")
    built, core, _ = written(
        monkeypatch,
        "viết tiểu luận 3 chương về làng nghề",
        pick("tieu-luan"),
        paper_outline(3),
        told[0],
        cut,
        cut,
        *told[1:],
    )
    assert not any("trên 3 chương" in line for line in built[1]["review"])
    lists = [a["schema"]["properties"]["paragraphs"] for a in core.asked[2:]]
    assert [shape["minItems"] for shape in lists[:5]] == [2, 2, 2, 1, 2]


def test_a_letter_gets_its_date_and_tells_what_nobody_gave(monkeypatch):
    """An interview letter said only "thứ Hai tuần sau"; a speech told an event of its own."""
    asked = []

    async def own_details(tools, call, texts, about):
        """What the shared check would point at."""
        asked.append(texts)
        return ["ấn tượng tốt về kinh nghiệm"]

    monkeypatch.setattr(document_tools, "own_details", own_details)
    letter = dict(
        title="Thư mời phỏng vấn",
        noi_ngay="",
        nguoi_viet="",
        nguoi_nhan="",
        loi_mo=["Chị Bích kính mến!"],
        noi_dung=["Mời chị đến lúc 9 giờ sáng thứ Hai tuần sau."] * 3,
        loi_ket=["Trân trọng."],
    )
    built, *_ = written(
        monkeypatch,
        "viết thư mời phỏng vấn chị Bích lúc 9h sáng thứ Hai tuần sau",
        pick("thu"),
        *[letter] * 3,
    )
    # The request was made on Monday 28/12/2026.
    assert "thứ Hai, ngày 04/01/2027" in built[1]["page"]
    assert len(asked) == 1
    assert "ấn tượng tốt về kinh nghiệm" in built[1]["review"][-1]
    assert "ấn tượng tốt về kinh nghiệm" in built[1]["told"]["text"]


COURSE = "tạo file Word giáo trình 3 chương về quản lý kho, viết đầy đủ mọi chương"


def test_a_course_book_is_written_chapter_by_chapter(monkeypatch):
    """Twelve chapters in one plan ran into the output cap twice: no file (2026-12-30)."""
    told = [dict(paragraphs=[f"{PROSE}{n}"]) for n in range(6)]
    book_ = {**paper_outline(3), "tac_gia": ""}
    built, *_ = written(monkeypatch, COURSE, pick("tai-lieu-dai"), book_, *told)
    assert built[1]["work"]["id"] == "tai-lieu-dai"
    assert "3 chương" in built[1]["review"][0]
    long, core, _ = written(
        monkeypatch, COURSE, book_, *told, way=writing_files.long_file
    )
    assert long[1]["work"] == built[1]["work"] and len(core.asked) == 7


def test_a_long_file_that_fails_leaves_the_first_reason(monkeypatch):
    built, *_ = written(
        monkeypatch, COURSE, TimeoutError(), way=writing_files.long_file
    )
    assert built is None


@pytest.mark.parametrize(
    "kind, code, whole, calls",
    [
        ("docx", "plan_truncated", (b"word", {}), 1),
        ("docx", "plan_truncated", None, 1),
        ("docx", "plan_timeout", (b"word", {}), 0),
        ("md", "plan_truncated", (b"word", {}), 0),
    ],
)
def test_only_a_word_plan_cut_off_twice_is_written_in_chapters(
    monkeypatch, kind, code, whole, calls
):
    asked = []

    async def cut(*args, **options):
        raise document_tools.CreationFailure(code)

    async def long_file(tools, call, owner):
        asked.append(call)
        return whole

    async def nothing(*args, **options):
        return None

    monkeypatch.setattr(document_tools, "write_plan", cut)
    monkeypatch.setattr(writing_files, "written_file", nothing)
    monkeypatch.setattr(writing_files, "long_file", long_file)
    monkeypatch.setattr("apps.harness.picture_ask.settle", nothing)
    monkeypatch.setattr("apps.harness.knowledge.gathered", nothing)
    monkeypatch.setattr(document_tools, "planner", lambda tools: None)
    call = SimpleNamespace(
        identifier="1",
        argument="tóm tắt danh sách 640 mục",
        owner_text="tóm tắt danh sách 640 mục",
        messages=[dict(role="user", content="tóm tắt danh sách 640 mục")],
        evidence=(),
        given=(),
        read=False,
        attachments=(),
    )
    tools = SimpleNamespace(
        clock=lambda: datetime(2026, 12, 28).astimezone(),
        app=SimpleNamespace(state=SimpleNamespace()),
        office=Office(),
    )
    run = document_tools.planned_file(tools, None, call, kind)
    if calls and whole:
        assert asyncio.run(run) == whole
    else:
        with pytest.raises(document_tools.CreationFailure) as failure:
            asyncio.run(run)
        assert failure.value.code == code
    assert len(asked) == calls


def test_a_scene_told_too_long_leaves_less_for_the_next_ones():
    """Four equal shares of 1000 words gave 1693 (measured 2026-12-31)."""
    low, high = 900, 1150
    first = writing.scene_length(low, high, 0, 4)
    assert first == (225, 267)
    later = writing.scene_length(low, high, 450, 3)
    assert later[1] < first[1] and later[0] < first[0]
    # A scene is still told when the words are spent.
    assert writing.scene_length(low, high, 1200, 1) == (0, 80)
    pair = {"ai": "Cô", "voi": "Lên", "tu_xung": "cô", "goi_nguoi_kia": "em"}
    short = writing.scene(0, 80, False, [pair], exact=True)["properties"]["doan"]
    assert short["minItems"] == short["maxItems"] == 1


def test_a_file_made_from_a_scan_is_no_new_work():
    """Measured 2026-12-31: a summary of a scan came out as a report of a science experiment."""
    asked = writing_files.pick_question(LIBRARY, "Tóm tắt bản quét này thành báo cáo")
    assert "“bản quét này”" in asked
    assert "mọi báo cáo khác không phải mẫu này" in LIBRARY["bao-cao-thi-nghiem"]["use"]
    # An id that starts like another request drew "bài giới thiệu sách" to itself.
    assert not any(key.startswith("bai-gioi-thieu") for key in LIBRARY)
