"""ADR-262 §8: a wrong or missing answer of CORE loses nothing of what the user told."""

import asyncio
import json
import logging
from uuid import uuid4

import pytest

from apps.harness.memory_jobs import MemoryJobs
from src.application.services.memory_extractor import (
    extract_entries,
    in_typed_words,
    lasting_wishes,
    message_parts,
)
from src.application.services.memory_groups import with_lost_parts, without_orders
from src.application.services.memory_notes import with_use, write_note
from src.application.services.memory_policy import MAX_NOTE_CHARS
from tests.test_memory_jobs import eventually, note, setup, terminal, turn  # noqa: F401

GROUPS = [["Mình đang ôn IELTS,", "thi ngày 14/3."], ["Nhà nuôi chó tên Đốm."]]
OWNER = uuid4()
SAID = " ".join(part for group in GROUPS for part in group)
STUDY = {"state": "new", "kind": "project", "text": "Đang ôn IELTS, thi ngày 14/3."}


def dog(state="new", text="Nuôi chó tên Đốm."):
    return {"state": state, "kind": "about_user", "text": text}


def entry(text, body=""):
    return dict(text=text, body=body, kind="about_user", origin="auto", id="m1")


def extracted(*answers, aliases=None, groups=GROUPS, updates=()):
    """The texts saved when CORE gives these answers, the first one for all lines."""
    answers, asked = list(answers), []

    async def ask(messages, schema, tokens):
        asked.append(messages)
        answer = answers.pop(0)
        if isinstance(answer, str):
            return answer
        add = {str(n): row for n, row in enumerate(answer, 1)}
        update = list(updates) if len(asked) == 1 else []
        return json.dumps({"add": add, "update": update, "delete": []})

    said = " ".join(part for group in groups for part in group)
    parsed = asyncio.run(extract_entries(ask, aliases or {}, "", said, groups))
    return [row["text"] for row in parsed["add"]], len(asked)


# --- 1: a wrong state ---------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["saved_already", "in_update"])
def test_a_line_that_no_list_holds_is_saved_whatever_its_state_says(state):
    both = [STUDY["text"], "Nuôi chó tên Đốm."]
    assert extracted([STUDY, dog(state)]) == (both, 1)
    # Of one thing told in several parts as well.
    alone = {**STUDY, "state": state}
    assert extracted([alone], groups=GROUPS[:1]) == ([STUDY["text"]], 1)
    # Nor does an entry on something else, or one without the details, hold it.
    for text in ("Thích trà xanh.", "Nuôi chó."):
        assert extracted([STUDY, dog(state)], aliases={"e1": entry(text)})[0] == both


def test_a_line_that_the_lists_hold_is_not_saved_again():
    known = {"e1": entry("Nuôi một con chó.", "Chó tên Đốm.")}
    assert extracted([STUDY, dog("saved_already")], aliases=known)[0] == [STUDY["text"]]
    update = {"id": "e1", "text": "Nuôi chó tên Đốm.", "kind": "about_user"}
    rows = [STUDY, dog("in_update")]
    texts, _ = extracted(rows, aliases=known, updates=[update])
    assert texts == [STUDY["text"]]


@pytest.mark.asyncio
async def test_a_line_the_host_keeps_is_logged_without_its_text(setup, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    add = {"1": STUDY, "2": dog("saved_already")}
    jobs, service, store = setup([json.dumps({"add": add, "update": [], "delete": []})])
    service.inference.groups = {
        str(n): {"about": "x", "with": w} for n, w in ((1, "new"), (2, "1"), (3, "new"))
    }
    item = turn(OWNER, SAID)
    jobs.turn_completed(item)
    await terminal(jobs, OWNER, item.turn_id)
    assert len(store.view(OWNER).entries) == 2
    assert f"memory_lines_kept owner_id={OWNER} lines=1" in caplog.text
    assert "Đốm" not in caplog.text


# --- 2 and 8: the question asked once more ------------------------------------------------------


@pytest.mark.parametrize("again", ["", "{}", '{"add": [], "update": [], "delete": []}'])
def test_a_failed_second_question_keeps_every_line(again):
    wrong = dog(text="Thi IELTS ngày 14/3.")
    texts, asked = extracted([STUDY, wrong], again)
    assert texts == [STUDY["text"], "Người dùng: “Nhà nuôi chó tên Đốm”"] and asked == 2


def test_an_english_line_is_kept_in_english():
    groups = [["I run a bakery in Hue."], ["My sister is allergic to shrimp."]]
    wrong = {"state": "new", "kind": "fact", "text": "Runs a bakery."}
    texts, _ = extracted([wrong, wrong], "", groups=groups)
    assert texts[1] == "The user: “My sister is allergic to shrimp”"


def test_a_vietnamese_line_without_accents_is_not_called_english():
    told = ["minh dang xay nha o Long An,", "2 tang,", "80m2, du kien thang 10 xong."]
    rows = [dict(kind="project", text="Đang xây nhà ở Long An.")]
    parsed = {"add": rows, "update": [], "delete": []}
    (row,) = in_typed_words(parsed, " ".join(told), told, [], {}, [told])["add"]
    assert row["text"].startswith("Người dùng: “minh dang xay nha")


def test_only_some_lines_are_asked_for_again():
    """Every question more takes time, so the bound of an extraction counts them."""
    words = ["cá vàng", "xe đạp", "vườn rau", "đàn bầu", "máy ảnh", "cờ tướng"]
    groups = [[f"Mình có {word}."] for word in words]
    wrong = dog(text="Có cá vàng.")
    texts, asked = extracted([wrong] * 6, "", "", "", groups=groups)
    assert asked == 4 and len(texts) == 6
    assert texts[-1] == "Người dùng: “Mình có cờ tướng”"


def test_the_bound_of_an_extraction_holds_the_second_questions():
    from apps.harness.memory_jobs import CONFIRM_SECONDS
    from src.application.services.memory_extractor import MAX_AGAIN

    assert MemoryJobs(None, None).call_seconds == 40 + MAX_AGAIN * CONFIRM_SECONDS


@pytest.mark.asyncio
async def test_a_second_question_that_hangs_loses_no_line(setup, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setattr("apps.harness.memory_jobs.CONFIRM_SECONDS", 0.05)
    add = {"1": STUDY, "2": dog(text="Thi IELTS ngày 14/3.")}

    async def hangs():
        await asyncio.sleep(30)

    jobs, service, store = setup(
        [json.dumps({"add": add, "update": [], "delete": []}), hangs]
    )
    service.inference.groups = {
        str(n): {"about": "x", "with": w} for n, w in ((1, "new"), (2, "1"), (3, "new"))
    }
    item = turn(OWNER, SAID)
    jobs.turn_completed(item)
    await terminal(jobs, OWNER, item.turn_id)
    texts = {row["text"] for row in store.view(OWNER).entries}
    assert texts == {STUDY["text"], "Người dùng: “Nhà nuôi chó tên Đốm”"}
    assert "memory_line_failed type=TimeoutError" in caplog.text


# --- 3: a wish for one answer beside one for always ---------------------------------------------


@pytest.mark.parametrize(
    "wish, lasts",
    [
        ("trả lời câu này bằng tiếng Anh.", False),
        ("lan nay viet ngan thoi", False),
        ("answer this one in English", False),
        ("trả lời ngắn thôi.", True),
        ("từ câu này trở đi trả lời bằng tiếng Anh", True),
        ("đừng bao giờ hỏi lại câu này", True),
    ],
)
def test_a_wish_that_names_this_answer_does_not_last(wish, lasts):
    parts = ["Từ giờ gọi mình là Bống,", wish]
    for holds in ("this_answer", "always"):
        raw = json.dumps({"1": {"holds": "always"}, "2": {"holds": holds}})
        assert lasting_wishes(raw, parts, parts) == parts[: 1 + lasts]


def test_what_follows_a_wish_for_this_answer_goes_with_it():
    parts = ["Từ giờ gọi mình là Bống,", "câu này trả lời bằng tiếng Anh,", "ngắn thôi"]
    raw = json.dumps({"1": {"holds": "always"}})
    assert lasting_wishes(raw, parts, parts) == parts[:1]


# --- 4: a long message without accents ----------------------------------------------------------

LONG = [
    "toi co 3 sao ruong o Dong Thap trong lua nep va mot it khoai tay de ban dip tet,",
    "nam ngoai bi sau benh mat gan nua vu nen nam nay toi doi sang giong lua moi ST25,",
    "vo toi ban hang o cho Cao Lanh moi sang tu 4 gio den 9 gio roi ve nau com,",
    "con trai lon hoc lop 11 truong Lap Vo thich da bong va hay dau dau goi ben trai",
]


def test_a_long_message_without_accents_is_whole_in_line_and_note():
    rows = [dict(kind="fact", text="Có 3 sào ruộng ở Đồng Tháp.")]
    parsed = {"add": rows, "update": [], "delete": []}
    (row,) = in_typed_words(parsed, " ".join(LONG), LONG, [], {}, [LONG])["add"]
    line = row["text"]
    assert len(line) <= 300 and line.endswith("…”") and "Cao Lanh" in line
    body = with_lost_parts(line, "", LONG)
    assert body == f"Người dùng kể: “{LONG[3]}”."
    # A line with all of it needs no note.
    short = in_typed_words(parsed, " ".join(LONG), LONG[:2], [], {}, [LONG[:2]])
    assert with_lost_parts(short["add"][0]["text"], "", LONG[:2]) == ""


def test_a_long_statement_without_a_comma_keeps_its_end():
    said = " ".join(part.rstrip(",") for part in LONG)
    parts = message_parts(said)
    assert " ".join(parts) == said and all(len(part) <= 300 for part in parts)


@pytest.mark.asyncio
async def test_a_long_message_without_accents_is_saved_whole(setup):  # noqa: F811
    add = [{"kind": "fact", "text": "Có 3 sào ruộng ở Đồng Tháp."}]
    row = json.dumps(
        {"add": {"1": {"state": "new", **add[0]}}, "update": [], "delete": []}
    )
    jobs, service, store = setup([row])
    service.inference.groups = {
        str(n): {"about": "x", "with": "new" if n == 1 else "1"} for n in range(1, 5)
    }
    item = turn(OWNER, " ".join(LONG))
    jobs.turn_completed(item)
    await terminal(jobs, OWNER, item.turn_id)
    await eventually(lambda: not jobs.writing(OWNER))
    (saved,) = store.view(OWNER).entries
    whole = f"{saved['text']} {saved['body']}"
    assert all(part.strip(",") in whole for part in LONG)


# --- 5: the first word of a quotation -----------------------------------------------------------


@pytest.mark.parametrize(
    "part, quoted",
    [
        ("so sánh giá trước khi mua", "so sánh giá trước khi mua"),
        ("còn nợ 20 triệu", "còn nợ 20 triệu"),
        ("nên ăn nhạt", "nên ăn nhạt"),
        ("và còn nợ 20 triệu", "còn nợ 20 triệu"),
        ("so, my knee hurts", "my knee hurts"),
        ("nhưng hay quên", "hay quên"),
    ],
)
def test_a_quotation_keeps_the_first_word_that_says_something(part, quoted):
    assert f"“{quoted}”" in with_lost_parts("Nuôi cá.", "", [part])


def test_a_sister_is_no_pronoun():
    use = json.dumps({"apply": "Em gái ốm thì gợi ý món cháo."})
    assert "Em gái ốm" in with_use("Em gái hay ốm.", "", use)


# --- 6: a note that fails or is too long --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_note_still_holds_what_the_line_does_not(setup):  # noqa: F811
    line = {"kind": "project", "text": "Đang ôn IELTS."}
    add = {"1": {"state": "new", **line}}
    jobs, service, store = setup([json.dumps({"add": add, "update": [], "delete": []})])
    service.inference.groups = {
        "1": {"about": "x", "with": "new"},
        "2": {"about": "x", "with": "1"},
    }
    service.inference.note = RuntimeError("down")
    item = turn(OWNER, " ".join(GROUPS[0]))
    jobs.turn_completed(item)
    await terminal(jobs, OWNER, item.turn_id)
    await eventually(lambda: not jobs.writing(OWNER))
    (saved,) = store.view(OWNER).entries
    assert saved["body"] == "Người dùng kể: “thi ngày 14/3”."


@pytest.mark.asyncio
async def test_a_note_without_an_answer_on_its_use_keeps_its_details():
    async def ask(messages, schema, tokens):
        return None if "apply" in schema["properties"] else note("Từ năm 2021.")

    said = "Là tổ trưởng khu phố từ năm 2021."
    assert await write_note(ask, "fact", "Là tổ trưởng.", said) == "Từ năm 2021."


def test_a_note_without_room_gives_it_to_the_words_of_the_user():
    label = "**Cách áp dụng:** Khi lập lịch học."
    parts = [f"chuyện thứ {n} " + "rất dài " * 30 for n in range(6)]
    told = with_lost_parts("Đang học.", "Chi tiết. " * 40 + f"\n\n{label}", parts)
    assert len(told) <= MAX_NOTE_CHARS and told.endswith(label)
    assert all(f"chuyện thứ {n} " in told for n in range(6))
    longer = with_lost_parts("Đang học.", label, [*parts, *parts])
    assert len(longer) <= MAX_NOTE_CHARS and "…”.\n\n" in longer


def test_a_secret_is_never_quoted():
    parts = ["mật khẩu wifi là Hoa12345!", "nhà ở tầng 18"]
    assert (
        with_lost_parts("Ở chung cư.", "", parts) == "Người dùng kể: “nhà ở tầng 18”."
    )


# --- 7: "nhỏ" and "nhớ" -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "lead, order",
    [
        ("Nhỏ em tôi dị ứng:", False),
        ("Nhỏ em tôi:", False),
        ("nho em toi di ung:", False),
        ("Nhớ em tôi dị ứng:", False),
        ("Nhớ giúp mình:", True),
        ("hãy ghi nhớ những điều sau đây:", True),
        ("nho giup em:", True),
        ("Please remember this:", True),
    ],
)
def test_only_an_order_without_news_is_left_out(lead, order):
    told = [lead, "tôm, cua"]
    assert without_orders(told) == told[order:]
