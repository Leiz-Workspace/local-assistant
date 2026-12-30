"""Speech in a story keeps to the words of address of its plan (ADR-243)."""

import asyncio
import json
import re
from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.harness import writing_files
from src.application.services import story_speech, template_catalog, writing_templates
from src.application.services.plan_script import without_east_asian


def writer(*answers):
    """A story writer whose CORE gives the prepared answers."""
    asked = []

    class Core:
        async def plan(self, messages, **options):
            asked.append(options)
            answer = answers[len(asked) - 1]
            if isinstance(answer, Exception):
                raise answer
            return json.dumps(answer), {}

    call = SimpleNamespace(
        name="docx",
        identifier="1",
        argument="viết truyện",
        owner_text="viết truyện",
        messages=(),
        evidence=(),
    )
    template = template_catalog.usable("writing")["truyen-ngan"]
    return writing_files.Writer(Core(), call, template, datetime(2026, 12, 29)), asked


@pytest.mark.parametrize(
    ("gender", "age", "word", "told"),
    [
        ("nam", 17, "ông", "cậu"),
        ("nam", 17, "anh", "anh"),
        ("nữ", 9, "chị", "cô bé"),
        ("nữ", 70, "cô", "bà"),
        ("không rõ", 5, "nó", "nó"),
        ("nam", 0, "ông", "ông"),
    ],
)
def test_the_telling_calls_people_by_their_age(gender, age, word, told):
    """A boy of the eleventh grade was "ông" through a whole story."""
    person = dict(gioi=gender, tuoi=age, thay_ten=word)
    assert story_speech.pronoun(person) == told


def test_the_one_who_tells_says_toi():
    """Told by Pao, the story called him "em Pao" in half of its scenes."""
    pao = dict(ten="Pao", goi="em Pao", la_ai="học trò", muon="chăn trâu")
    hanh = dict(ten="Hạnh", goi="cô Hạnh", la_ai="cô giáo", muon="dạy học")
    pao |= dict(gioi="nam", tuoi=12, thay_ten="em")
    hanh |= dict(gioi="nữ", tuoi=26, thay_ten="cô")
    plan = dict(
        nhan_vat_chinh=[pao, hanh],
        xung_ho=[],
        chi_tiet=[],
        nguoi_ke="xung_toi",
        ten_nguoi_ke="Pao",
    )
    first, second = writing_templates.cast(plan).split("\n")
    assert "chỉ xưng “tôi”" in first and "“em Pao” hoặc" not in first
    assert "“cô Hạnh” hoặc “cô”" in second


def sisters(teller):
    """Two sisters and their mother, named as the plan of the story had them."""
    rows = [("Thư", "chị Thư", 28), ("Hân", "chị Hân", 24), ("Hiền", "bà Hiền", 58)]
    people = [
        dict(ten=name, goi=goi, gioi="nữ", tuoi=age, thay_ten=goi.split()[0])
        | dict(la_ai="người nhà", muon="chăm mẹ")
        for name, goi, age in rows
    ]
    words = [
        ("chị Thư", "chị Hân", "chị", "em"),
        ("chị Hân", "chị Thư", "em", "chị"),
        ("chị Thư", "bà Hiền", "con", "mẹ"),
        ("bà Hiền", "chị Thư", "mẹ", "con"),
        ("chị Hân", "bà Hiền", "con", "mẹ"),
        ("bà Hiền", "chị Hân", "mẹ", "con"),
    ]
    keys = ("ai", "voi", "tu_xung", "goi_nguoi_kia")
    return story_speech.by_teller(
        people, [dict(zip(keys, row)) for row in words], teller
    )


def test_the_one_who_tells_names_the_others_as_she_speaks_to_them():
    """Live 2026-12-29: the elder sister told of "chị Hân", her younger one, on every page."""
    people, pairs = sisters("Thư")
    assert [person["goi"] for person in people] == ["chị Thư", "Hân", "bà Hiền"]
    assert people[1]["thay_ke"] == "em" and people[2]["loi_ke"] == "mẹ"
    assert ("Hân", "chị Thư") in {(pair["ai"], pair["voi"]) for pair in pairs}
    plan = dict(nhan_vat_chinh=people, xung_ho=pairs, chi_tiet=[])
    plan |= dict(nguoi_ke="xung_toi", ten_nguoi_ke="Thư")
    _, second, third, *_ = writing_templates.cast(plan).split("\n")
    assert "Lời kể chỉ gọi là “Hân” hoặc “em”" in second
    assert "Lời kể chỉ gọi là “mẹ”" in third
    note = writing_templates.telling_note(people)
    assert "Hân là “Hân” hoặc “em”, không phải “cô ấy”" in note
    assert "bà Hiền là “mẹ”" in note and "“tôi” là chị Thư từ đầu tới cuối" in note
    told = "Hân và chị Thư cùng về. Chị Thư mệt. Người ta gọi chị Thư."
    assert story_speech.told_names(told, people) == (
        "Hân và tôi cùng về. Tôi mệt. Người ta gọi chị Thư."
    )
    told = "Chị Hân cúi xuống. Tôi nhìn chị Hân, hai chị em không nói gì."
    assert story_speech.told_names(told, people) == (
        "Hân cúi xuống. Tôi nhìn Hân, hai chị em không nói gì."
    )


def test_the_one_who_tells_is_never_named_in_the_telling():
    """Measured 2026-12-29: "chiếc vòng mà Lan tìm thấy", told by Lan."""
    people = [dict(ten="Lan", goi="Lan", ke=True), dict(ten="Phong", goi="cậu Phong")]
    told = "Chiếc vòng mà Lan tìm thấy, mẹ của Lan giữ. Tôi tên Lan. Bà gọi Lan."
    assert story_speech.told_names(told, people) == (
        "Chiếc vòng mà tôi tìm thấy, mẹ của tôi giữ. Tôi tên Lan. Bà gọi Lan."
    )
    kept = "Lan man nghĩ ngợi. Chị Lan hàng xóm sang. Tôi, Lan, đứng im."
    assert story_speech.told_names(kept, people) == kept


def test_a_younger_sister_is_em_whatever_the_sheet_calls_her():
    words = dict(gioi="nữ", tuoi=24, la_ai="em gái", muon="chăm mẹ")
    han = dict(ten="Hân", goi="em Hân", thay_ten="em") | words
    thu = dict(ten="Thư", goi="chị Thư", thay_ten="chị") | words | dict(tuoi=28)
    pair = dict(ai="chị Thư", voi="em Hân", tu_xung="chị", goi_nguoi_kia="em")
    (_, named), _ = story_speech.by_teller([thu, han], [pair], "Thư")
    assert named["goi"] == "em Hân" and named["thay_ke"] == "em"


def lan_tells(request, age=35):
    """A girl, her grandmother and her uncle, with the words CORE had for them."""
    rows = [("Lan", "Lan", "nữ", 16), ("Sáu", "bà Sáu", "nữ", 70)]
    rows.append(("Phong", "cậu Phong", "nam", age))
    people = [
        dict(ten=name, goi=goi, gioi=gender, tuoi=years, thay_ten="em")
        for name, goi, gender, years in rows
    ]
    words = [("Lan", "bà Sáu", "con", "mẹ"), ("bà Sáu", "Lan", "mẹ", "con")]
    words += [
        ("Lan", "cậu Phong", "cháu", "chú"),
        ("cậu Phong", "Lan", "chú", "cháu"),
        ("bà Sáu", "cậu Phong", "mẹ", "con"),
    ]
    keys = ("ai", "voi", "tu_xung", "goi_nguoi_kia")
    pairs = [dict(zip(keys, row)) for row in words]
    people, pairs = story_speech.by_teller(people, pairs, "Lan", request)
    return (
        [person["goi"] for person in people],
        [tuple(pair[key] for key in keys) for pair in pairs],
    )


@pytest.mark.parametrize(
    "request_text",
    ["kể bằng lời của Lan về bà ngoại Sáu và cậu Phong", "ba ngoai Sau va cau Phong"],
)
def test_kin_words_of_the_user_beat_those_of_core_for_the_teller(request_text):
    names, pairs = lan_tells(request_text)
    assert names == ["Lan", "bà Sáu", "cậu Phong"]
    assert ("Lan", "bà Sáu", "cháu", "bà") in pairs
    assert ("bà Sáu", "Lan", "bà", "cháu") in pairs
    assert ("Lan", "cậu Phong", "cháu", "cậu") in pairs
    # How the two others speak to each other is no matter of the teller.
    assert ("bà Sáu", "cậu Phong", "mẹ", "con") in pairs


MOTHER_AND_SON = [
    dict(ai="bà Tư", voi="cậu Hải", tu_xung="bà", goi_nguoi_kia="cháu"),
    dict(ai="cậu Hải", voi="bà Tư", tu_xung="cháu", goi_nguoi_kia="bà"),
]


@pytest.mark.parametrize(
    "request_text, years, changed",
    [
        ("kể bằng lời của Minh về bà ngoại Tư và cậu Hải", 38, True),
        ("ke bang loi cua Minh ve ba ngoai Tu va cau Hai", 38, True),
        # A grandmother of the one side and an uncle of the other are no mother and son.
        ("kể bằng lời của Minh về bà nội Tư và cậu Hải", 38, False),
        ("kể bằng lời của Minh về bà Tư hàng xóm và cậu Hải", 38, False),
        ("kể bằng lời của Minh về bà ngoại Tư và anh Hải", 38, False),
        ("kể bằng lời của Minh về bà ngoại Tư và cậu Hải", 66, False),
    ],
)
def test_two_of_the_kin_of_a_teller_are_kin_to_each_other(request_text, years, changed):
    """In the running app (2026-12-30) an uncle called his own mother "bà"."""
    people = [
        dict(ten="Minh", goi="Minh", tuoi=15),
        dict(ten="Tư", goi="bà Tư", tuoi=72),
        dict(ten="Hải", goi="cậu Hải", tuoi=years),
    ]
    pairs = story_speech.kin_of_teller(people, MOTHER_AND_SON, "Minh", request_text)
    said = [(pair["tu_xung"], pair["goi_nguoi_kia"]) for pair in pairs]
    plain = [("bà", "cháu"), ("cháu", "bà")]
    assert said == ([("mẹ", "con"), ("con", "mẹ")] if changed else plain)


@pytest.mark.parametrize(
    "line, right",
    [
        ("– Chú Hải mang về, chú bảo bà cần.", "– Cậu Hải mang về, cậu bảo bà cần."),
        ("– Cháu nhớ lời chú Hải nhé.", "– Cháu nhớ lời cậu Hải nhé."),
        ("– Con Hải thích ăn bánh.", "– Con Hải thích ăn bánh."),
        ("– Anh Hải về rồi, chú ạ.", "– Anh Hải về rồi, chú ạ."),
        ("– Chú Hảinh hay bác Tám đấy?", "– Chú Hảinh hay bác Tám đấy?"),
        ("– Bác Tư bán bánh.", "– Bác Tư bán bánh."),
    ],
)
def test_an_uncle_has_one_title_in_speech(line, right):
    """Told about "cậu Hải", the boy said "chú Hải" to his grandmother (2026-12-30)."""
    people = [
        dict(ten="Minh", goi="Minh", ke=True),
        dict(ten="Tư", goi="bà Tư", thay_ke="bà"),
        dict(ten="Hải", goi="cậu Hải", thay_ke="cậu"),
    ]
    assert story_speech.said_names(line, people) == right


def test_a_title_anybody_may_use_changes_no_pair():
    names, pairs = lan_tells("kể bằng lời của Lan về mẹ là bà Sáu và chú Phong")
    assert ("Lan", "bà Sáu", "con", "mẹ") in pairs and names[2] == "chú Phong"
    # A boy of sixteen is "cậu" to anybody.
    _, pairs = lan_tells("truyện về Lan và cậu Phong", age=16)
    assert ("Lan", "chú Phong", "cháu", "chú") in pairs


def test_the_younger_one_who_tells_keeps_the_title_of_the_elder():
    people, _ = sisters("Hân")
    assert people[0]["goi"] == "chị Thư" and people[0]["thay_ke"] == "chị"
    assert story_speech.told_names("Chị Thư về.", people) == "Chị Thư về."


@pytest.mark.parametrize("teller", ["", None, "Lan"])
def test_a_teller_nobody_knows_changes_no_name(teller):
    people, _ = sisters(teller)
    assert [person["goi"] for person in people] == ["chị Thư", "chị Hân", "bà Hiền"]


TIN, NA, BAY = (
    ("Tín", "nam", 17, "anh trai"),
    ("Na", "nữ", 9, "em gái"),
    ("ông Bảy", "nam", 65, "hàng xóm"),
)


def test_two_people_get_words_that_fit_each_other():
    """Asked for each direction by itself, CORE had Na call her brother "chị"."""
    answer = {
        "cap_1": {"quan_he": "anh em", "Tín": "anh", "Na": "em"},
        "cap_2": {"quan_he": "hàng xóm", "Tín": "cháu", "ông Bảy": "tôi/ông"},
        "cap_3": {"quan_he": "hàng xóm", "Na": "cháu", "ông Bảy": "ông"},
    }
    pairs = story_speech.pairs_from([TIN, NA, BAY], answer)
    said = {(p["ai"], p["voi"]): (p["tu_xung"], p["goi_nguoi_kia"]) for p in pairs}
    assert len(said) == 6
    assert said["Tín", "Na"] == ("anh", "em") and said["Na", "Tín"] == ("em", "anh")
    assert said["ông Bảy", "Tín"] == ("tôi", "cháu")
    assert said["Tín", "ông Bảy"] == ("cháu", "ông")


def test_words_go_by_gender_and_age():
    """A man is nobody's "chị", a boy is no uncle of an old man, a mother-in-law no sister."""
    assert not {"chị", "bà", "tôi/cô"} & set(story_speech.words_for(TIN, NA))
    assert set(story_speech.words_for(TIN, BAY)) <= {
        "em", "cháu", "con", "tôi/bác", "tôi/bạn", "tôi/anh", "tôi/ông", "tôi/chú"
    }  # fmt: skip
    old = set(story_speech.words_for(BAY, TIN))
    assert "ông" in old and not {"anh", "cháu", "tôi/anh"} & old


def test_twins_with_the_same_word_are_told_apart():
    """Two sisters who are both "cô" to each other can not be followed."""
    twins = [("Thảo", "nữ", 20, "chị"), ("Thu", "nữ", 20, "em")]
    pairs = story_speech.pairs_from(
        twins, {"cap_1": {"quan_he": "", "Thảo": "cô", "Thu": "cô"}}
    )
    assert [(p["tu_xung"], p["goi_nguoi_kia"]) for p in pairs] == [
        ("chị", "em"),
        ("em", "chị"),
    ]


@pytest.mark.parametrize(
    ("goi", "ten", "called"),
    [
        ("cô", "Hạnh", "cô Hạnh"),
        ("con", "Pao", "Pao"),
        ("ông Bảy", "Bảy", "ông Bảy"),
        ("bà", "Bà Năm", "Bà Năm"),
    ],
)
def test_everybody_is_called_with_a_name(goi, ten, called):
    """A plan that calls people "con" and "cô" alone mixed the two up."""
    assert story_speech.called(dict(goi=goi, ten=ten)) == called


def test_a_story_goes_on_without_pairs():
    """One person has nobody to address, and a failed question costs only its answer."""
    held, asked = writer(ValueError("x"))
    assert asyncio.run(held.pairs([TIN])) == [] and not asked
    assert asyncio.run(held.pairs([TIN, NA])) == [] and len(asked) == 1


def test_the_words_of_the_user_name_a_person():
    """ "Ông Bảy" of the request stayed "chú Bảy" through a whole story."""
    person = dict(goi="chú Bảy", ten="Bảy")
    assert story_speech.called(person, "Tín theo ghe Ông Bảy hàng xóm") == "ông Bảy"
    assert story_speech.called(person, "một người tên Bảy") == "chú Bảy"


def test_twins_are_two_people():
    """One person called "Thảo và Thu" had nobody to quarrel with."""
    both = dict(goi="hai chị em", ten="Thảo và Thu", gioi="nữ", tuoi=20)
    people = story_speech.apart([both, dict(goi="bà Hiên", ten="Hiên")])
    assert [person["ten"] for person in people] == ["Thảo", "Thu", "Hiên"]
    assert people[1]["goi"] == "Thu" and people[1]["tuoi"] == 20


@pytest.mark.parametrize(
    ("elder", "word"), [("mẹ", "con"), ("bác", "cháu"), ("thầy", "em")]
)
def test_a_daughter_is_no_younger_sister(elder, word):
    """CORE had the two daughters say "em" to their mother."""
    thu, old = ("Thu", "nữ", 20, "con"), ("Hiên", "nữ", 55, "mẹ")
    pairs = story_speech.pairs_from(
        [thu, old], {"cap_1": {"quan_he": "", "Thu": "em", "Hiên": elder}}
    )
    assert pairs[0]["tu_xung"] == word and pairs[1]["goi_nguoi_kia"] == word


def test_whom_the_user_names_is_in_the_plan():
    """The neighbour of the request was in the plot of a story and in no list of people."""
    people = [dict(goi="Tín", ten="Tín"), dict(goi="em Na", ten="Na")]
    request = "anh trai Tín, em Na và ông Bảy hàng xóm; bà bán xôi"
    assert story_speech.left_out(people, request) == ["ông Bảy"]
    people.append(dict(goi="chú Bảy", ten="Bảy"))
    assert story_speech.left_out(people, request) == []


def test_a_grandmother_is_no_mother():
    """Khôi of 17 called his grandmother of 68 "mẹ" through a whole story."""
    khoi, old = ("Khôi", "nam", 17, "cháu"), ("Bà Ba", "nữ", 68, "bà nội")
    words = story_speech.words_for(old, khoi)
    assert "bà" in words and not {"mẹ", "má", "chị"} & set(words)
    assert "mẹ" in story_speech.words_for(
        ("Hiên", "nữ", 55, "mẹ"), ("Thu", "nữ", 20, "")
    )


@pytest.mark.parametrize(
    ("goi", "gender", "age", "called"),
    [
        ("cô Quân", "nam", 34, "anh Quân"),
        ("ông Quân", "nữ", 70, "bà Quân"),
        ("cô", "nam", 9, "Quân"),
        ("bác Quân", "nam", 50, "bác Quân"),
    ],
)
def test_a_title_goes_by_gender(goi, gender, age, called):
    """The doctor of a love story was "cô Quân" in its plan."""
    person = dict(goi=goi, ten="Quân", gioi=gender, tuoi=age)
    assert story_speech.called(person) == called


@pytest.mark.parametrize(
    ("relation", "who", "words"),
    [
        ("mẹ chồng và con dâu", "chủ nhà", ("con", "mẹ")),
        ("bà nội và cháu", "", ("cháu", "bà")),
        ("hàng xóm", "bà bán xôi", ("cháu", "bác")),
    ],
)
def test_kin_settles_the_words(relation, who, words):
    """The daughter-in-law called the mother of her husband "bà" through a whole story."""
    people = [("Hương", "nữ", 24, "con dâu"), ("Bà Út", "nữ", 68, who)]
    answer = {"cap_1": {"quan_he": relation, "Hương": "cháu", "Bà Út": "bác"}}
    pair = story_speech.pairs_from(people, answer)[0]
    assert (pair["tu_xung"], pair["goi_nguoi_kia"]) == words


def test_the_words_come_last_in_the_scene():
    """The sheet alone, far above, was forgotten."""
    pairs = [dict(ai="Hà", voi="Linh", tu_xung="tớ", goi_nguoi_kia="cậu")]
    note = writing_templates.speech_note(pairs)
    assert "Hà nói với Linh xưng “tớ”, gọi “cậu”" in note
    assert writing_templates.speech_note([]) == ""


PAIRS = [
    dict(ai="Bà cụ", voi="Lan", tu_xung="mẹ", goi_nguoi_kia="con"),
    dict(ai="Lan", voi="Bà cụ", tu_xung="con", goi_nguoi_kia="mẹ"),
]


@pytest.mark.parametrize("last", [False, True])
def test_every_line_names_its_speaker_before_its_words(last):
    """The label holds both words; the narrator's part has no place for speech."""
    parts = writing_templates.scene(220, 340, last, PAIRS)["properties"]
    # The end is told, not said.
    assert all("properties" not in parts[key]["items"] for key in set(parts) - {"doan"})
    stretch = parts["doan"]["items"]["properties"]
    assert list(stretch) == [story_speech.TOLD, story_speech.SAID]
    said = stretch[story_speech.SAID]["items"]["properties"]
    assert list(said) == [story_speech.VOICE, story_speech.WORDS]
    assert said[story_speech.VOICE]["enum"] == [
        "Bà cụ nói với Lan (mẹ – con)",
        "Lan nói với Bà cụ (con – mẹ)",
        story_speech.SOMEONE,
    ]
    telling = without_east_asian(stretch[story_speech.TOLD])["pattern"]
    assert re.search(telling, "Trời tối dần, gió nổi lên.")
    for line in ("– Con về đây.", "Bà gọi: - Lan ơi.", "Bà nói 你好."):
        assert not re.search(telling, line)


def test_only_the_words_reach_the_page():
    """Speech stands behind one dash, in lines of its own, without the label."""
    label = "Lan nói với Bà cụ (con – mẹ)"
    items = [
        dict(ke="Trời tối.", thoai=[dict(ai=label, loi="- Mẹ ơi, con về rồi.")]),
        dict(ke="Bà im lặng.", thoai=[]),
        "Đoạn không nhãn.",
    ]
    assert story_speech.unvoiced(items) == [
        "Trời tối.",
        "– Mẹ ơi, con về rồi.",
        "Bà im lặng.",
        "Đoạn không nhãn.",
    ]


def test_without_pairs_a_paragraph_is_text_alone():
    """A story with one person keeps the shape it had."""
    item = writing_templates.scene(220, 340, False)["properties"]["doan"]["items"]
    assert item["type"] == "string"


TEACHER = dict(ai="cô Hạnh", voi="Pao", tu_xung="cô", goi_nguoi_kia="con")


@pytest.mark.parametrize(
    ("words", "right"),
    [
        ("Em đi chăn trâu, cô ạ.", "Con đi chăn trâu, cô ạ."),
        ("Cô dạy em ở nhà, cháu đừng lo.", "Cô dạy con ở nhà, con đừng lo."),
        ("Em gái con ốm, các em ở nhà.", "Em gái con ốm, các em ở nhà."),
        ("Em Na đâu rồi con?", "Em Na đâu rồi con?"),
        ("Con trâu đói rồi, con về đi.", "Con trâu đói rồi, con về đi."),
        ("Cháu... cháu sợ lắm, cô.", "Con... con sợ lắm, cô."),
        ("Em nó đang khóc trong nhà.", "Em nó đang khóc trong nhà."),
        ("Dạ không em, em đang muộn.", "Dạ không con, con đang muộn."),
        (
            "Bố mẹ em ở Phú Quốc, hai mẹ em ở nhà.",
            "Bố mẹ con ở Phú Quốc, hai mẹ em ở nhà.",
        ),
    ],
)
def test_the_younger_of_two_has_one_word(words, right):
    """Pronouns follow the pair; a sister, a class and a buffalo are no pronouns."""
    assert story_speech.mended(words, TEACHER) == right


def test_an_animal_does_not_become_a_person():
    """ "con" before a noun counts things; before a verb it is the speaker."""
    pair = dict(ai="bà", voi="Khôi", tu_xung="bà", goi_nguoi_kia="cháu")
    said = "Con gà này béo. Con mang vào bếp, hai con để lại."
    right = "Con gà này béo. Cháu mang vào bếp, hai con để lại."
    assert story_speech.mended(said, pair) == right


def test_a_third_person_keeps_their_word():
    """A mother asks her son for his little brother."""
    pairs = [
        dict(ai="mẹ", voi="Tí", tu_xung="mẹ", goi_nguoi_kia="con"),
        dict(ai="Tí", voi="Tèo", tu_xung="anh", goi_nguoi_kia="em"),
    ]
    others = story_speech.third(pairs, pairs[0])
    said = "Em đâu rồi con?"
    assert others == {"em"} and story_speech.mended(said, pairs[0], others) == said
    # Two friends have no younger one.
    friends = dict(ai="Hà", voi="Linh", tu_xung="tớ", goi_nguoi_kia="cậu")
    assert story_speech.mended("Em về đây.", friends) == "Em về đây."


def test_the_narrator_keeps_one_word():
    """ "Mình" that starts a clause is "tôi"; speech and "một mình" are left."""
    lines = ["Mình dừng lại, mình nhìn cô đi một mình.", "– Mình về nhé."]
    assert story_speech.one_teller(lines) == [
        "Tôi dừng lại, tôi nhìn cô đi một mình.",
        "– Mình về nhé.",
    ]


def test_a_line_to_the_mother_under_a_sister_is_left():
    """The label is not always right; the word for the mother shows whom the line is for."""
    pairs = [
        dict(ai="Thảo", voi="Thu", tu_xung="chị", goi_nguoi_kia="em"),
        dict(ai="Thảo", voi="bà Hiên", tu_xung="con", goi_nguoi_kia="mẹ"),
    ]
    said = [dict(ai=story_speech.voices(pairs)[0], loi="Mẹ nhìn thấy con đây rồi.")]
    said.append(dict(said[0], loi="Con đứng yên đấy cho chị."))
    told = story_speech.unvoiced([dict(ke="Trời tối.", thoai=said)], pairs)
    assert told[1:] == ["– Mẹ nhìn thấy con đây rồi.", "– Em đứng yên đấy cho chị."]


def test_the_words_of_a_line_choose_its_pair():
    """A wrong listener on the label, and a customer who is nobody of the sheet."""
    pairs = [
        dict(ai="Thảo", voi="Thu", tu_xung="chị", goi_nguoi_kia="em"),
        dict(ai="Thảo", voi="bà Hiên", tu_xung="con", goi_nguoi_kia="mẹ"),
        dict(ai="Thu", voi="Thảo", tu_xung="em", goi_nguoi_kia="chị"),
        dict(ai="Thu", voi="bà Hiên", tu_xung="con", goi_nguoi_kia="mẹ"),
    ]
    names = story_speech.voices(pairs)

    def told(name, words):
        said = [dict(ai=names[name], loi=words)]
        return story_speech.unvoiced([dict(ke="", thoai=said)], pairs)[0]

    right = "– Chị cũng vậy, chị sẽ không để em làm khổ mẹ."
    assert told(1, right) == right
    assert told(3, "Mẹ yên tâm, em sẽ không để chị làm khổ mẹ.") == (
        "– Mẹ yên tâm, con sẽ không để chị làm khổ mẹ."
    )
    customer = "– Cháu chào cô chủ tiệm, cháu thấy bó hoa này lạ lắm."
    assert told(2, customer) == customer


@pytest.mark.parametrize(
    "elder,years,word,kept",
    [
        ("cô Hạnh", 26, "thím", "cô"),
        ("ông Bảy", 70, "chú", "ông"),
        ("bà Hiên", 55, "mẹ", "mẹ"),
        ("bà Tư", 34, "cô", "cô"),
        ("Hạnh", 26, "thím", "thím"),
    ],
)
def test_the_title_of_the_telling_is_the_word_of_address(elder, years, word, kept):
    people = [(elder, "nữ", years, ""), ("Pao", "nam", 12, "")]
    answer = {"cap_1": {"quan_he": "quen biết", elder: word, "Pao": "cháu"}}
    first, second = story_speech.pairs_from(people, answer)
    assert (first["tu_xung"], second["goi_nguoi_kia"]) == (kept, kept)


def test_what_someone_does_is_no_speech_and_a_third_person_stays():
    """A stage note in the place of speech, and "em ấy" said to the mother."""
    pairs = [dict(ai="Thảo", voi="bà Hiên", tu_xung="con", goi_nguoi_kia="mẹ")]
    said = [
        dict(ai=story_speech.voices(pairs)[0], loi=words)
        for words in ("(Chỉ đứng nhìn theo)", "Em ấy đang đứng ngoài cửa mẹ ạ.")
    ]
    told = story_speech.unvoiced([dict(ke="Trời tối.", thoai=said)], pairs)
    assert told[1:] == ["Chỉ đứng nhìn theo", "– Em ấy đang đứng ngoài cửa mẹ ạ."]


def test_a_child_has_no_title_of_a_grown_up():
    child = dict(goi="chị Na", ten="Na", gioi="nữ", tuoi=9)
    assert story_speech.called(child) == "Na"
    assert story_speech.called(child | dict(goi="cái Na")) == "cái Na"
    assert story_speech.called(child | dict(tuoi=20)) == "chị Na"


@pytest.mark.parametrize(
    "ages,genders,relation,said",
    [
        ((16, 16), ("nữ", "nữ"), "bạn thân cùng lớp", ("tớ", "cậu")),
        ((16, 16), ("nam", "nữ"), "bạn cùng lớp", ("tớ", "cậu")),
        ((34, 33), ("nam", "nữ"), "bạn học cũ", ("anh", "em")),
        ((20, 20), ("nữ", "nữ"), "chị em sinh đôi, bạn thân", ("chị", "em")),
        ((16, 30), ("nữ", "nữ"), "bạn của mẹ", ("em", "chị")),
    ],
)
def test_friends_of_an_age_are_no_kin(ages, genders, relation, said):
    """Two girls of the tenth grade were "chị" and "em" through a whole story."""
    people = [("Hà", genders[0], ages[0], ""), ("Linh", genders[1], ages[1], "")]
    first, second = ("anh" if genders[0] == "nam" else "chị"), "em"
    if ages[0] < ages[1]:
        first, second = "em", "chị"
    answer = {"cap_1": {"quan_he": relation, "Hà": first, "Linh": second}}
    pair = story_speech.pairs_from(people, answer)[0]
    assert (pair["tu_xung"], pair["goi_nguoi_kia"]) == said


def test_the_speaker_is_no_toi_beside_the_word_of_the_pair():
    """ "Đây là món quà mẹ tôi gửi tặng em", said by the one who is "anh"."""
    pairs = [dict(ai="Quân", voi="Vy", tu_xung="anh", goi_nguoi_kia="em")]
    name = story_speech.voices(pairs)[0]
    said = [
        dict(ai=name, loi=words)
        for words in (
            "Đây là quà mẹ tôi gửi em.",
            "Chúng tôi về trước nhé em.",
            "nội dung rỗng hoặc không có",
        )
    ]
    told = story_speech.unvoiced([dict(ke="Trời tối.", thoai=said)], pairs)
    assert told[1:] == ["– Đây là quà mẹ anh gửi em.", "– Chúng tôi về trước nhé em."]


def test_a_girl_of_the_tenth_grade_is_no_grown_up():
    girl = dict(goi="cô Hà", ten="Hà", gioi="nữ", tuoi=16)
    assert story_speech.called(girl) == "Hà"
    assert story_speech.called(girl | dict(tuoi=26)) == "cô Hà"
    assert story_speech.called(girl | dict(goi="chị Hà")) == "chị Hà"


def test_a_daughter_does_not_say_the_title_of_the_telling():
    """ "Bà ơi, bà giữ lấy cái này" was said to the mother, whom the narrator calls "bà Hiên"."""
    pairs = [
        dict(ai="Thu", voi="bà Hiên", tu_xung="con", goi_nguoi_kia="mẹ"),
        dict(ai="Thu", voi="ông Tư", tu_xung="cháu", goi_nguoi_kia="ông"),
    ]
    names = story_speech.voices(pairs)

    def told(number, words):
        said = [dict(ai=names[number], loi=words)]
        return story_speech.unvoiced([dict(ke="", thoai=said)], pairs)[0]

    assert told(0, "Bà ơi, bà giữ lấy cái này.") == "– Mẹ ơi, mẹ giữ lấy cái này."
    assert told(0, "Mẹ ơi, bà ngoại tới rồi.") == "– Mẹ ơi, bà ngoại tới rồi."
    assert told(1, "Ông ơi, bà Hiên tỉnh rồi.") == "– Ông ơi, bà Hiên tỉnh rồi."


def test_a_small_letter_makes_no_name_of_a_person():
    """ "Bà ở quê" is no "bà Ở": the capitals of Vietnamese are no range of Unicode."""
    assert story_speech.left_out([], "truyện về bà ở quê và ông Đức") == ["ông Đức"]


@pytest.mark.parametrize(
    "relation,who,father",
    [
        ("cha con, bác Lâm là bậc trên", "lái đò", True),
        ("gia đình", "lái đò, cha của Ngân", True),
        ("bạn của bố", "lái đò", False),
        ("hàng xóm", "cha của Tuấn", False),
    ],
)
def test_a_father_with_a_title_is_a_father(relation, who, father):
    """ "Người cha là bác Lâm" was "bác" to his own daughter."""
    people = [("bác Lâm", "nam", 58, who), ("Ngân", "nữ", 22, "vừa tốt nghiệp")]
    answer = {"cap_1": {"quan_he": relation, "bác Lâm": "bác", "Ngân": "cháu"}}
    pair = story_speech.pairs_from(people, answer)[0]
    said = (pair["tu_xung"], pair["goi_nguoi_kia"])
    assert said == (("bố", "con") if father else ("bác", "cháu"))


def test_the_words_of_the_telling_and_of_another_pair_stay_out_of_speech():
    people = [
        ("Hoa", "nữ", 27, ""),
        ("Đức", "nam", 29, ""),
        ("bà Tư", "nữ", 60, ""),
        ("Lan", "nữ", 20, ""),
    ]
    words = {
        ("Hoa", "Đức"): ("em", "anh"),
        ("Hoa", "bà Tư"): ("con", "mẹ"),
        ("Hoa", "Lan"): ("chị", "em"),
        ("Đức", "bà Tư"): ("con", "mẹ"),
        ("Đức", "Lan"): ("anh", "em"),
        ("bà Tư", "Lan"): ("bà", "cháu"),
    }
    answer = {
        f"cap_{number}": {"quan_he": "", one: said[0], two: said[1]}
        for number, ((one, two), said) in enumerate(words.items(), 1)
    }
    pairs = story_speech.pairs_from(people, answer)
    names = {
        (pair["ai"], pair["voi"]): name
        for pair, name in zip(pairs, story_speech.voices(pairs))
    }

    def told(who, line):
        said = [dict(ai=names[who], loi=line)]
        return story_speech.unvoiced([dict(ke="", thoai=said)], pairs)

    hoa, duc = ("Hoa", "Đức"), ("Đức", "Hoa")
    assert told(hoa, "Cô cũng đã đặt vé rồi.") == ["– Em cũng đã đặt vé rồi."]
    assert told(duc, "Mẹ anh cũng đang đợi cô thôi.") == [
        "– Mẹ anh cũng đang đợi em thôi."
    ]
    assert told(hoa, "Cô giáo của con gọi anh đấy.") == [
        "– Cô giáo của con gọi anh đấy."
    ]
    mother = ("Hoa", "bà Tư")
    assert told(mother, "Mẹ để chị lo cho.") == ["– Mẹ để con lo cho."]
    assert told(mother, "Mẹ ơi, con chờ chị Lan.") == ["– Mẹ ơi, con chờ chị Lan."]


def test_what_closes_an_answer_is_no_speech():
    pairs = [dict(ai="Quân", voi="Vy", tu_xung="anh", goi_nguoi_kia="em")]
    name = story_speech.voices(pairs)[0]
    said = [
        dict(ai=name, loi=w) for w in ("Để chờ em. }]}]}.", "},{ai}", "Em hứa không?.")
    ]
    told = story_speech.unvoiced([dict(ke="Trời tối.", thoai=said)], pairs)
    assert told[1:] == ["– Để chờ em.", "– Em hứa không?"]


def test_two_friends_do_not_speak_as_strangers():
    """ "Tôi không muốn cô đọc tiếp" between two girls of one class; a teacher stays one."""
    pairs = [
        dict(ai="Hà", voi="Linh", tu_xung="tớ", goi_nguoi_kia="cậu"),
        dict(ai="Linh", voi="Hà", tu_xung="tớ", goi_nguoi_kia="cậu"),
    ]
    name = story_speech.voices(pairs)[0]

    def told(line):
        said = [dict(ai=name, loi=line)]
        return story_speech.unvoiced([dict(ke="", thoai=said)], pairs)

    assert told("Tôi không muốn cô đọc tiếp.") == ["– Tớ không muốn cậu đọc tiếp."]
    assert told("Chị tôi bảo thế.") == ["– Chị tôi bảo thế."]
    assert told("Cô giáo gọi tớ rồi.") == ["– Cô giáo gọi tớ rồi."]


def test_a_line_has_one_mark_of_speech_and_a_capital():
    pairs = [dict(ai="Tín", voi="Na", tu_xung="anh", goi_nguoi_kia="em")]
    name = story_speech.voices(pairs)[0]
    said = [dict(ai=name, loi=w) for w in ("«Em ngồi yên.»", "em ngồi yên.")]
    told = story_speech.unvoiced([dict(ke="", thoai=said)], pairs)
    assert told == ["– Em ngồi yên."] * 2


# ---------------------------------------------------------------------------------------------
# Lines whose listener was taken for somebody else (measured 2026-12-29, eleven stories).


def pair_of(one, two, own_word, other):
    return dict(ai=one, voi=two, tu_xung=own_word, goi_nguoi_kia=other)


TWINS = [
    pair_of("Thảo", "Thu", "chị", "em"),
    pair_of("Thu", "Thảo", "em", "chị"),
    pair_of("Thảo", "bà Hiên", "con", "mẹ"),
    pair_of("bà Hiên", "Thảo", "mẹ", "con"),
    pair_of("Thu", "bà Hiên", "con", "mẹ"),
    pair_of("bà Hiên", "Thu", "mẹ", "con"),
]
ORPHANS = [
    pair_of("Tín", "Na", "anh", "em"),
    pair_of("Na", "Tín", "em", "anh"),
    pair_of("Na", "ông Bảy", "cháu", "ông"),
    pair_of("ông Bảy", "Na", "ông", "cháu"),
]


@pytest.mark.parametrize(
    "pairs, label, line, wanted",
    [
        (
            TWINS,
            0,
            "Em mà, con mới lau sạch bàn tay cho mẹ.",
            "Em mà, con mới lau sạch bàn tay cho mẹ.",
        ),
        (
            TWINS,
            1,
            "Cái chai nhựa cũ kỹ ấy con đã vứt rồi.",
            "Cái chai nhựa cũ kỹ ấy con đã vứt rồi.",
        ),
        (
            TWINS,
            2,
            "Chị sẽ không để em làm khổ mẹ đâu.",
            "Chị sẽ không để em làm khổ mẹ đâu.",
        ),
        (TWINS, 0, "Em ơi, mẹ gọi kìa.", "Em ơi, mẹ gọi kìa."),
        (
            ORPHANS,
            2,
            "Nhưng mà tối rồi, anh ấy chưa về, em muốn ngủ cùng ông.",
            "Nhưng mà tối rồi, anh ấy chưa về, cháu muốn ngủ cùng ông.",
        ),
        (
            ORPHANS,
            2,
            "Ông ơi, anh Tín đâu rồi? Em sợ lắm.",
            "Ông ơi, anh Tín đâu rồi? Cháu sợ lắm.",
        ),
        (
            TWINS,
            3,
            "Ngồi xuống, nói cho bà nghe nào.",
            "Ngồi xuống, nói cho mẹ nghe nào.",
        ),
        (TWINS, 3, "Bà nội con dặn thế.", "Bà nội con dặn thế."),
        (TWINS, 3, "Bà Tư sang chơi đấy.", "Bà Tư sang chơi đấy."),
        (
            ORPHANS,
            2,
            "Con nhớ, bố con cũng từng đi ghe.",
            "Cháu nhớ, bố cháu cũng từng đi ghe.",
        ),
        (TWINS, 3, "Mày dùng khăn này à?", "Con dùng khăn này à?"),
        (TWINS, 3, "Đừng cau mày nữa, con.", "Đừng cau mày nữa, con."),
    ],
)
def test_the_words_of_a_line_tell_who_listens(pairs, label, line, wanted):
    said = [dict(ai=story_speech.voices(pairs)[label], loi=line)]
    told = story_speech.unvoiced([dict(ke="Kể.", thoai=said)], pairs)
    assert told == ["Kể.", f"– {wanted}"]


def test_one_person_is_listed_once():
    vy, titled = (
        dict(ten="Vy", goi="cô", gioi="nữ", tuoi=32),
        dict(ten="cô Vy", goi="cô Vy", gioi="nữ", tuoi=32),
    )
    quan = dict(ten="Quân", goi="anh", gioi="nam", tuoi=34)
    assert story_speech.apart([quan, titled, vy]) == [quan, titled]
    young = vy | dict(tuoi=8)
    assert story_speech.apart([vy, young]) == [vy, young]


@pytest.mark.parametrize(
    "one, two, kind, wanted",
    [
        (("Đức", "nam", 29), ("Hoa", "nữ", 27), "LOVERS", ("anh", "em")),
        (("Mai", "nữ", 31), ("Sơn", "nam", 28), "LOVERS", ("em", "anh")),
        (("Bác Lâm", "nam", 58), ("Ngân", "nữ", 22), "PARENT", ("bố", "con")),
        (("Lan", "nữ", 24), ("Bà Năm", "nữ", 52), "PARENT", ("con", "mẹ")),
        (("Bác Lâm", "nam", 58), ("Ngân", "nữ", 22), "NEITHER", ("bác", "cháu")),
        # A parent who is no older than the child is a slip of the plan.
        (("A", "nam", 20), ("B", "nữ", 19), "PARENT", ("bác", "cháu")),
    ],
)
def test_a_plain_relation_settles_both_words(one, two, kind, wanted):
    """A husband and wife were "chú" and "chị" in one run of two."""
    people = [(*one, ""), (*two, "")]
    said = {"quan_he": "", "mot_nha": getattr(story_speech, kind)}
    answer = {"cap_1": said | {one[0]: "bác", two[0]: "cháu"}}
    pair = story_speech.pairs_from(people, answer)[0]
    assert (pair["tu_xung"], pair["goi_nguoi_kia"]) == wanted


def test_the_user_names_the_father_and_the_child():
    """CORE made "bác" and "cháu" of them all the same."""
    people = [("Bác Lâm", "nam", 58, ""), ("Ngân", "nữ", 22, "")]
    said = dict(quan_he="", mot_nha="khong") | {"Bác Lâm": "bác", "Ngân": "cháu"}

    def words(request, answer=said):
        pair = story_speech.pairs_from(people, {"cap_1": answer}, request)[0]
        return pair["tu_xung"], pair["goi_nguoi_kia"]

    named = "truyện về người cha là bác Lâm 58 tuổi lái đò và con gái Ngân 22 tuổi"
    assert words(named) == ("bố", "con")
    assert words("truyện về bác Lâm lái đò và cô khách tên Ngân") == ("bác", "cháu")
    assert words("mẹ mất sớm, Ngân sang ở với bác Lâm") == ("bác", "cháu")
    # A grandmother and her grandson were called parent and child.
    people = [("Bà Ngoan", "nữ", 68, ""), ("Khôi", "nam", 17, "")]
    own = {"quan_he": "", "mot_nha": "cha_me_con", "Bà Ngoan": "bà", "Khôi": "cháu"}
    assert words("bà Ngoan và Khôi", own) == ("bà", "cháu")


def test_the_mother_of_both_is_no_stranger_between_them():
    """ "Để bà đi, chị": two sisters spoke of their mother as the telling does."""

    def pair(one, two, own, theirs):
        return dict(ai=one, voi=two, tu_xung=own, goi_nguoi_kia=theirs)

    pairs = [
        pair("chị Thảo", "chị Thu", "chị", "em"),
        pair("chị Thu", "chị Thảo", "em", "chị"),
        pair("chị Thảo", "bà Hiên", "con", "mẹ"),
        pair("chị Thu", "bà Hiên", "con", "mẹ"),
    ]
    sisters = pairs[1]
    said = "Để bà đi, chị. Bà cần đứng lên."
    right = "Để mẹ đi, chị. Mẹ cần đứng lên."
    assert story_speech.one_parent(said, sisters, pairs) == right
    for other in ("Bà Hiên ngã rồi.", "Bà ngoại đợi chị.", "Ông bà dặn thế."):
        assert story_speech.one_parent(other, sisters, pairs) == other
    # A real grandmother in the story keeps her word.
    more = [*pairs, pair("bé Na", "bà Tư", "cháu", "bà")]
    assert story_speech.one_parent(said, sisters, more) == said
    # Said to somebody who is no child of hers.
    assert story_speech.one_parent(said, more[-1], pairs) == said


@pytest.mark.parametrize(
    ("said", "right"),
    [
        ("Anh sẽ gửi số tiền này cho cậu.", "Tớ sẽ gửi số tiền này cho cậu."),
        ("Tớ thấy điểm của anh cao hơn.", "Tớ thấy điểm của cậu cao hơn."),
        ("Anh Khang, anh yên tâm, tớ tự lo.", "Khang, cậu yên tâm, tớ tự lo."),
        # Nobody can tell whose "em" this is.
        ("Tớ thấy điểm của cậu thấp hơn em.", "Tớ thấy điểm của cậu thấp hơn em."),
        ("Em nhầm chứ gì?", "Em nhầm chứ gì?"),
        ("Tớ gặp anh ấy rồi.", "Tớ gặp anh ấy rồi."),
    ],
)
def test_friends_keep_their_own_words(said, right):
    """Three boys of one class said "anh" and "em" in half of their lines."""
    pairs = [
        dict(ai="Lộc", voi=name, tu_xung="tớ", goi_nguoi_kia="cậu")
        for name in ("cậu Phúc", "thằng Khang")
    ]
    assert story_speech.as_equals(said, pairs[0], pairs) == right
    kin = dict(pairs[0], tu_xung="em", goi_nguoi_kia="anh")
    assert story_speech.as_equals(said, kin, [kin]) == said
