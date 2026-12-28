"""Speech in a story keeps to the words of address of its plan (ADR-243)."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from apps.harness import writing_files
from src.application.services import story_speech, template_catalog, writing_templates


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
