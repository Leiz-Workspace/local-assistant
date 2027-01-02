"""ADR-262: the Markdown note behind a memory entry, from CORE's answer to the prompt and the file."""

import asyncio
import json
from uuid import uuid4

import pytest

from src.application.services import harness_memory
from src.application.services.harness_memory import HarnessMemoryStore, MemoryError
from src.application.services.memory_notes import (
    APPLY_CHARS,
    FIELDS,
    NOTE_SCHEMA,
    build_note_messages,
    note_language,
    parse_note,
    said_because,
    with_use,
    without_use,
    write_note,
)
from src.application.services.memory_policy import MAX_NOTE_CHARS, normalize_note_text
from src.application.services.memory_prompt import MEMORY_PROMPT_CHARS, render_memory

LINE = "Là tổ trưởng khu phố 5."
SAID = "Tôi là tổ trưởng khu phố 5 từ năm 2021, phụ trách 120 hộ, soạn giúp thông báo"


def answer(details="", why=""):
    row = dict(request="", why=why, reason="yes" if why else "no", details=details)
    return json.dumps(row)


def use(text):
    return json.dumps({"apply": text})


@pytest.fixture
def store(tmp_path):
    return HarnessMemoryStore(tmp_path)


def document(tmp_path, owner):
    path = tmp_path / "memory" / str(owner) / "memory.json"
    return path, json.loads(path.read_text())


# --- from the answer to the note ------------------------------------------------------------------


def test_a_note_has_the_labels_of_its_language():
    note = parse_note(answer("Làm từ năm 2021."), LINE, SAID)
    raw = use("Khi soạn thông báo, ghi là tổ trưởng khu phố 5.")
    assert with_use(LINE, note, raw) == (
        "Làm từ năm 2021.\n\n"
        "**Cách áp dụng:** Khi soạn thông báo, ghi là tổ trưởng khu phố 5."
    )
    line = "Prefers metric units."
    note = parse_note(
        answer("", "Why: they grew up with it."), line, "I grew up with it"
    )
    assert with_use(line, note, use("When giving a distance, use km.")) == (
        "**Why:** They grew up with it.\n\n"
        "**How to apply:** When giving a distance, use km."
    )
    names = ("Ăn chay.", "vi"), ("Plays chess.", "en"), ("Lives in Đà Nẵng.", "en")
    assert all(note_language(text) == language for text, language in names)


def test_a_reason_stands_once_and_only_when_the_user_gave_one():
    line, said = (
        "Không uống cà phê.",
        "Mình không uống cà phê vì bị trào ngược, tính giúp lãi",
    )
    raw = answer("Bị trào ngược.", "Vì mình bị trào ngược.")
    assert parse_note(raw, line, said) == "**Vì sao:** Bị trào ngược."
    guessed = json.loads(answer("", "Tính giúp lãi.")) | {"reason": "no"}
    assert parse_note(json.dumps(guessed), line, said) == ""
    # Another fact in the place of the reason is kept, once, among the details.
    told = said + ", mình hay mất ngủ, uống trà buổi sáng"
    for details, note in (
        ("Uống trà buổi sáng.", "Uống trà buổi sáng. Hay mất ngủ."),
        ("Hay mất ngủ.", "Hay mất ngủ."),
    ):
        raw = answer(details, "Hay mất ngủ.")
        assert parse_note(raw, line, told, caused=False) == note
    # So is a "reason" that is the line with more about it.
    line, said = "Có mẹ bị tiểu đường.", "Mẹ mình bị tiểu đường đã 8 năm"
    raw = answer("", "Mẹ bị tiểu đường đã 8 năm.")
    assert parse_note(raw, line, said) == "Mẹ bị tiểu đường đã 8 năm."


def test_a_reason_is_asked_about_once_more():
    line, said = "Không uống cà phê.", "Mình không uống cà phê, hay mất ngủ"

    def write(raw, *more, kind="about_user"):
        replies, asked = [raw, *more], []

        async def ask(messages, schema, tokens):
            if "apply" in schema["properties"]:
                return use("")
            asked.append(messages[0]["content"])
            return replies.pop(0)

        return asyncio.run(write_note(ask, kind, line, said)), asked

    raw = answer("", "Hay mất ngủ.")
    note, asked = write(raw, '{"answer": "fact"}')
    assert note == "**Vì sao:** Hay mất ngủ."
    assert '"clause": "Hay mất ngủ."' in asked[1]
    for reply in ('{"answer": "neither"}', "cut off"):
        assert write(raw, reply)[0] == "Hay mất ngủ."
    # What a preference asks for is the preference itself.
    for kind, note in (
        ("preference", "**Vì sao:** Hay mất ngủ."),
        ("fact", "Hay mất ngủ."),
    ):
        assert write(raw, '{"answer": "request"}', kind=kind)[0] == note
    for why, text, said_so in (
        ("Bị trào ngược.", "không uống cà phê vì mình bị trào ngược", True),
        ("Vì vợ sắp sinh.", "bỏ thuốc rồi vì vợ sắp sinh", True),
        ("Dau lung.", "minh tap yoga vi dau lung", True),
        ("Liver issues.", "no alcohol because of my liver issues", True),
        ("Hay mất nước.", "ở tầng 18, hay mất nước, vì sao vậy", False),
        ("Giữa mùa thi.", "bị viêm tai giữa mùa thi", False),
        ("Lời khác hẳn.", "không uống vì đau", False),
        ("", "vì", False),
    ):
        assert said_because(why, text) is said_so, text
    # Without a reason, or a readable answer, there is no second question.
    assert len(write(answer("Hay mất ngủ."))[1]) == len(write("cut off")[1]) == 1


@pytest.mark.parametrize(
    "details",
    [
        "Phụ trách 300 hộ.",  # a number the user did not give
        "Làm cùng anh Tuấn.",  # a name the user did not give
        "Là tổ trưởng khu phố 5.",  # the line once more
        "Thông tin này đã được lưu vào bộ nhớ.",  # about the memory itself
    ],
)
def test_a_sentence_the_user_did_not_say_is_left_out(details):
    raw = answer(f"{details} Phụ trách 120 hộ.")
    assert parse_note(raw, LINE, SAID) == "Phụ trách 120 hộ."


def test_what_the_user_asks_for_is_neither_a_detail_nor_a_reason():
    said = "Mình dị ứng đậu phộng, nhớ tránh đậu phộng nhé, gợi ý món ăn sáng nhanh"
    row = json.loads(answer("Gợi ý món ăn sáng.", "Tránh đậu phộng."))
    row["request"] = "gợi ý món ăn sáng nhanh, tránh đậu phộng"
    assert parse_note(json.dumps(row), "Bị dị ứng đậu phộng.", said) == ""


def test_how_to_use_a_line_is_asked_without_the_request():
    line = "Mẹ bị huyết áp cao, không ăn mặn."
    said = "Mẹ mình 66 tuổi, huyết áp cao, không ăn mặn. Gợi ý món tối dưới 30 phút"
    old = "Hay chóng mặt.\n\n**Cách áp dụng:** Khi gợi ý món, chọn món nhạt."
    replies = [answer("66 tuổi. Hay chóng mặt."), use("Khi nấu cho mẹ, nêm nhạt.")]
    asked = []

    async def ask(messages, schema, tokens):
        asked.append(messages[0]["content"])
        return replies.pop(0)

    note = asyncio.run(write_note(ask, "fact", line, said, old=old))
    assert note == (
        "66 tuổi. Hay chóng mặt.\n\n**Cách áp dụng:** Khi nấu cho mẹ, nêm nhạt."
    )
    # Live 2027-01-02: "under 30 minutes" became what the mother's food has to be.
    assert "30 phút" in asked[0] and "30 phút" not in asked[1]
    assert f"{line} 66 tuổi. Hay chóng mặt." in asked[1]
    # The use of the line as it was is not told as a detail of the new one.
    assert "chọn món nhạt" not in asked[0] and "Hay chóng mặt." in asked[0]
    assert without_use("**How to apply:** When cooking.") == without_use("") == ""


@pytest.mark.parametrize(
    "raw", ["cut off", use(""), use("Khi nấu, mời 12 người."), None]
)
def test_a_use_the_host_cannot_stand_behind_leaves_the_note(raw):
    assert with_use(LINE, "Phụ trách 120 hộ.", raw) == "Phụ trách 120 hộ."


def test_a_line_that_quotes_the_user_needs_no_note():
    async def ask(*_):
        raise AssertionError("CORE misreads words typed without accents")

    line = "Người dùng: “toi co 3 sao ruong”"
    assert asyncio.run(write_note(ask, "fact", line, "toi co 3 sao ruong")) == ""


def test_an_answer_that_holds_nothing_gives_no_note():
    secret = answer("Mật khẩu là hunter22xyz.")
    for raw in (None, "no json", "[]", '{"details": 1}', answer(), secret):
        assert parse_note(raw, LINE, SAID + " mật khẩu là hunter22xyz") == ""


def test_the_question_carries_the_users_words_as_data():
    (message,) = build_note_messages(LINE, SAID, "trước đó", "Ghi chú cũ")
    content = message["content"]
    data = json.loads(content[content.rindex("\n{") + 1 :])
    assert data == {
        "line": LINE,
        "earlier_note": "Ghi chú cũ",
        "message_before": "trước đó",
        "message": SAID,
    }
    assert "in Vietnamese" in content and "{" not in content[: content.rindex("\n{")]
    assert (
        "in English"
        in build_note_messages("Plays chess.", "I play chess")[0]["content"]
    )
    assert set(NOTE_SCHEMA["required"]) == {*FIELDS, "reason"}
    assert sum(FIELDS.values()) + APPLY_CHARS + 60 < MAX_NOTE_CHARS


def test_the_notes_of_two_lines_of_one_message_stay_apart():
    line, other = "Là kế toán ở Biên Hòa.", "Thích câu trả lời ngắn."
    said = "Mình là kế toán ở Biên Hòa, trả lời ngắn thôi vì mình đọc trên điện thoại"
    details = "Đi làm từ năm 2020. Đọc nhiều rất mỏi."
    raw = answer(details, "Đọc trên điện thoại.")

    def write(line, other, *more):
        replies = [raw, *more, use("Khi nói với họ, dùng dòng này.")]
        asked = []

        async def ask(messages, schema, tokens):
            asked.append((messages[0]["content"], schema))
            return replies.pop(0)

        told = said + ", mình đi làm từ năm 2020, đọc nhiều rất mỏi"
        note = asyncio.run(write_note(ask, "fact", line, told, others=(other,)))
        assert note.endswith("**Cách áp dụng:** Khi nói với họ, dùng dòng này.")
        return note.rpartition("**Cách áp dụng:**")[0].strip(), asked

    # Each sentence is brought to its line, and the reason to the other one.
    note, asked = write(line, other, *(f'{{"answer": "{n}"}}' for n in (1, 0, 2)))
    assert note == "Đi làm từ năm 2020."
    assert other in asked[0][0] and '"clause": "Đọc trên điện thoại."' in asked[3][0]
    # How to use the line comes from what belongs to it, without the rest of the message.
    assert said not in asked[4][0] and f"{line} Đi làm từ năm 2020." in asked[4][0]
    assert asked[1][1]["properties"]["answer"]["enum"] == ["0", "1", "2"]
    note, _ = write(other, line, *(f'{{"answer": "{n}"}}' for n in (2, 1, 1)))
    assert note == "Đọc nhiều rất mỏi.\n\n**Vì sao:** Đọc trên điện thoại."
    # The reason of neither, or no readable answer: told, but not why.
    for reply in ('{"answer": "0"}', "cut off"):
        note, _ = write(other, line, "{}", "{}", reply)
        assert note == "Đọc trên điện thoại."


# --- the store ------------------------------------------------------------------------------------


def test_note_text_keeps_its_lines_and_refuses_secrets():
    assert normalize_note_text("  a\r\n\n\n\n- b\t\n") == "a\n\n- b"
    assert normalize_note_text(" \n ") == ""
    for text, code in (
        ("a\x00b", "memory_input_invalid"),
        (None, "memory_input_invalid"),
        ("x" * (MAX_NOTE_CHARS + 1), "memory_note_too_long"),
        ("mật khẩu là hunter22xyz", "memory_secret_refused"),
    ):
        with pytest.raises(MemoryError) as raised:
            normalize_note_text(text)
        assert raised.value.code == code


def test_notes_lie_beside_the_entries_so_older_code_still_reads_the_file(
    store, tmp_path
):
    owner = uuid4()
    entry, _ = store.add(
        owner, LINE, "about_user", origin="owner_edit", body="**A**\n\nb"
    )
    assert entry["body"] == "**A**\n\nb"
    path, saved = document(tmp_path, owner)
    assert set(saved["entries"][0]) == harness_memory._ENTRY_KEYS
    assert saved["notes"] == {entry["id"]: "**A**\n\nb"}
    assert store.view(owner).entries[0]["body"] == "**A**\n\nb"
    # A file from before the notes, and one whose entry older code deleted.
    del saved["notes"]
    path.write_text(json.dumps(saved))
    assert store.view(owner).entries[0]["body"] == ""
    path.write_text(json.dumps(saved | {"notes": {"gone": "x"}}))
    store.add(owner, "Ăn chay.", "preference", origin="owner_edit")
    assert document(tmp_path, owner)[1]["notes"] == {}
    path.write_text(json.dumps(saved | {"notes": {"gone": 1}}))
    with pytest.raises(MemoryError, match="memory_corrupt"):
        store.view(owner)


def test_an_edit_of_the_note_makes_the_entry_the_owners(store):
    owner = uuid4()
    change = store.apply(
        owner, [{"op": "add", "kind": "fact", "text": LINE}], origin="auto"
    )
    (entry,) = store.view(owner).entries
    assert store.set_note(owner, entry["id"], 1, "Viết bởi Aevra") is True
    # A second writer, or one that comes after an edit, changes nothing.
    assert store.set_note(owner, entry["id"], 1, "Khác") is False
    edited, _ = store.update(owner, entry["id"], body="Của tôi", rev=1)
    assert (edited["body"], edited["origin"], edited["rev"]) == (
        "Của tôi",
        "owner_edit",
        2,
    )
    emptied, _ = store.update(owner, entry["id"], body="", rev=2)
    assert emptied["body"] == ""
    assert store.set_note(owner, entry["id"], 3, "Aevra lần nữa") is False
    assert store.set_note(owner, uuid4(), 1, "Không có mục") is False
    with pytest.raises(MemoryError, match="memory_entry_changed"):
        store.undo(owner, change["id"])


def test_a_new_text_drops_the_note_and_undo_brings_it_back(store):
    owner = uuid4()
    store.apply(owner, [{"op": "add", "kind": "fact", "text": LINE}], origin="auto")
    (entry,) = store.view(owner).entries
    store.set_note(owner, entry["id"], 1, "Từ năm 2021.")
    op = {"op": "update", "entry_id": entry["id"], "text": "Là tổ trưởng khu phố 6."}
    change = store.apply(owner, [op], origin="auto")
    assert store.view(owner).entries[0]["body"] == ""
    assert change["ops"][0]["before"]["body"] == "Từ năm 2021."
    store.undo(owner, change["id"])
    assert store.view(owner).entries[0]["body"] == "Từ năm 2021."
    gone = store.apply(
        owner, [{"op": "delete", "entry_id": entry["id"]}], origin="auto"
    )
    store.undo(owner, gone["id"])
    assert store.view(owner).entries[0]["body"] == "Từ năm 2021."


def test_undo_of_a_change_from_before_the_notes(store, tmp_path):
    owner = uuid4()
    store.apply(owner, [{"op": "add", "kind": "fact", "text": LINE}], origin="auto")
    (entry,) = store.view(owner).entries
    gone = store.apply(
        owner, [{"op": "delete", "entry_id": entry["id"]}], origin="auto"
    )
    path, saved = document(tmp_path, owner)
    for change in saved["changes"]:
        for op in change["ops"]:
            for side in ("before", "after"):
                if op[side]:
                    del op[side]["body"]
    path.write_text(json.dumps(saved))
    store.undo(owner, gone["id"])
    assert store.view(owner).entries[0]["body"] == ""


def test_the_notes_have_a_bound_and_the_journal_gives_way(store, tmp_path, monkeypatch):
    owner = uuid4()
    monkeypatch.setattr(harness_memory, "MAX_NOTES_BYTES", 30)
    entry, _ = store.add(owner, LINE, "fact", origin="owner_edit", body="x" * 30)
    with pytest.raises(MemoryError, match="memory_capacity"):
        store.add(owner, "Ăn chay.", "fact", origin="owner_edit", body="y")
    with pytest.raises(MemoryError, match="memory_capacity"):
        store.update(owner, entry["id"], body="x" * 31, rev=1)
    # Shorter is always allowed, and so is an entry without a note.
    entry, _ = store.update(owner, entry["id"], body="x" * 29, rev=1)
    store.add(owner, "Ăn chay.", "fact", origin="owner_edit")
    before = len(document(tmp_path, owner)[1]["changes"])
    size = len(document(tmp_path, owner)[0].read_bytes())
    monkeypatch.setattr(harness_memory, "MAX_FILE_BYTES", size + 100)
    store.update(owner, entry["id"], body="z" * 29, rev=entry["rev"])
    after = document(tmp_path, owner)[1]
    assert len(after["changes"]) < before and len(after["entries"]) == 2


# --- the prompt -----------------------------------------------------------------------------------


def test_notes_stand_below_their_lines_and_never_push_an_entry_out(store):
    owner = uuid4()
    store.add(
        owner, LINE, "about_user", origin="owner_edit", body="Từ 2021.\n\n**B:** c"
    )
    store.add(owner, "Ăn chay.", "preference", origin="owner_edit")
    view = store.view(owner)
    text = render_memory(view).text
    assert text == (
        "- (about_user) Là tổ trưởng khu phố 5.\n  Từ 2021.\n  **B:** c\n"
        "- (preference) Ăn chay."
    )
    # While all notes fit, the question changes nothing and the prefix cache stays warm.
    assert render_memory(view, query="ăn gì").text == text
    for number in range(8):
        name = f"Dự án số {number} tên {'abcdefgh'[number] * 5}."
        store.add(owner, name, "project", origin="owner_edit", body="n" * 1200)
    selection = render_memory(store.view(owner), query="dự án ccccc đến đâu rồi")
    assert len(selection.entries) == 10 and not selection.summary_used
    assert selection.chars <= MEMORY_PROMPT_CHARS
    rows = selection.text.split("- (project) ")[1:]
    assert [len(row) > 1200 for row in rows].count(True) == 3
    assert len(next(row for row in rows if "ccccc" in row)) > 1200
