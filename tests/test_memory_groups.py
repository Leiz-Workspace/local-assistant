"""ADR-262 §6: the parts of a message by the thing they are about, and the note of each."""

import asyncio
import json

import pytest

from src.application.services.memory_extractor import (
    ExtractionFailure,
    build_extract_messages,
    build_extract_schema,
    extract_entries,
    in_typed_words,
    lasting_wishes,
    message_parts,
    parse_extract_output,
)
from src.application.services.memory_groups import (
    MAX_GROUPS,
    build_group_messages,
    build_group_schema,
    group_of,
    grouped,
    note_source,
    told_details,
    with_lost_parts,
    without_orders,
)

SAID = (
    "Mình đang ôn IELTS, thi ngày 14/3, mục tiêu 7.0. À mình còn nuôi một con chó tên Đốm, "
    "3 tuổi, sợ tiếng sấm. Tối nay nên học gì?"
)
PARTS = message_parts(SAID)
GROUPS = [PARTS[:3], PARTS[3:6]]


def kinds(*numbers):
    """The grouping answer in which part n goes with the number given for it."""
    rows = {str(n): dict(about="x", **{"with": w}) for n, w in enumerate(numbers, 1)}
    return json.dumps(rows)


def place(text, state="new", kind="fact"):
    return {"state": state, "kind": kind, "text": text}


def reply(*places):
    add = {str(n): row for n, row in enumerate(places, 1)}
    return json.dumps({"add": add, "update": [], "delete": []})


def test_parts_about_one_thing_go_together():
    told = PARTS[:6]
    assert grouped(kinds("new", "1", "1", "new", "4", "4"), told) == GROUPS
    # A part that goes with a detail goes with what the detail is about.
    assert grouped(kinds("new", "1", "2", "new", "4", "5"), told) == GROUPS
    data = json.loads(build_group_messages(SAID, told)[0]["content"].split("\n")[-1])
    assert data["parts"]["2"] == "thi ngày 14/3," and data["message"] == SAID
    schema = build_group_schema(told)["properties"]
    assert schema["1"]["properties"]["with"]["enum"] == ["new"]
    assert schema["3"]["properties"]["with"]["enum"] == ["new", "1", "2"]


@pytest.mark.parametrize("raw", [None, "x", "[]", "{}", '{"2": 1}', kinds("new", "9")])
def test_an_unreadable_grouping_loses_no_part(raw):
    assert grouped(raw, PARTS[:3]) == [[part] for part in PARTS[:3]]


def test_more_things_than_places_join_the_last_one():
    told = [f"điều {n}" for n in range(MAX_GROUPS + 3)]
    rows = grouped(None, told)
    assert len(rows) == MAX_GROUPS and sum(rows, []) == told


def test_an_order_to_remember_is_no_thing_told():
    told = ["Ghi nhớ giúp mình:", "tôi dị ứng tôm,"]
    assert without_orders(told) == told[1:]
    assert without_orders(["nho giup toi:", "toi lam ca dem"]) == ["toi lam ca dem"]
    for kept in (told[:1], ["Gia đình mình gồm:", "ba mẹ"], ["nhớ mẹ quá,", "x y"]):
        assert without_orders(kept) == kept


def test_every_thing_told_has_a_place_of_its_own():
    add = build_extract_schema([], GROUPS)["properties"]["add"]
    assert add["required"] == ["1", "2"] and add["additionalProperties"] is False
    # Details of one thing are one entry; one part may still tell several things.
    assert build_extract_schema([], GROUPS[:1])["properties"]["add"]["required"] == [
        "1"
    ]
    single = build_extract_schema([], [["Tôi tên Leiz và thích trà xanh"]])
    assert single["properties"]["add"]["maxItems"] == 3
    _, user = build_extract_messages({}, "", SAID, GROUPS)
    assert (
        "\n1. Mình đang ôn IELTS, thi ngày 14/3, mục tiêu 7.0.\n2. "
        in (user["content"])
    )
    system, user = build_extract_messages({}, "", SAID, [PARTS[:1]])
    assert "\n- Mình đang ôn IELTS," in user["content"]
    assert (
        "{told}" not in system["content"] and "saved_already" not in system["content"]
    )


def test_an_answer_with_places_holds_what_is_new():
    parsed = parse_extract_output(
        reply(place("Ôn IELTS."), place("Nuôi chó Đốm.", "saved_already")), []
    )
    assert parsed["add"] == [{"kind": "fact", "text": "Ôn IELTS."}]
    for bad in (place("Ôn IELTS.", "maybe"), "Ôn IELTS.", place("x")):
        with pytest.raises(ExtractionFailure):
            parse_extract_output(reply(bad), [])


def test_an_entry_in_the_wrong_place_is_asked_for_again():
    """ "Teaches chemistry." stood in the place of the allergy, which was lost."""
    answers = [reply(place("Ôn IELTS."), place("Mục tiêu IELTS 7.0."))]
    answers += [reply(place("Nuôi chó tên Đốm."))]
    asked = []

    async def ask(messages, schema, tokens):
        asked.append(messages[1]["content"])
        return answers.pop(0)

    parsed = asyncio.run(extract_entries(ask, {}, "", SAID, GROUPS))
    texts = [row["text"] for row in parsed["add"]]
    assert texts == ["Ôn IELTS.", "Nuôi chó tên Đốm."] and len(asked) == 2
    assert "1. À mình còn nuôi" in asked[1] and "1. Mình đang ôn" not in asked[1]


def test_words_typed_without_accents_make_one_entry_for_each_thing():
    groups = [["toi co 3 sao ruong,", "trong khoai tay"], ["toi bi dau khop goi"]]
    told = sum(groups, [])
    rows = [dict(kind="fact", text=x) for x in ("Có 3 sào ruộng.", "Đau khớp gối.")]
    parsed = {"add": rows, "update": [], "delete": []}
    typed = in_typed_words(parsed, ", ".join(told), told, [], {}, groups)
    assert [row["text"] for row in typed["add"]] == [
        "Người dùng: “toi co 3 sao ruong, trong khoai tay”",
        "Người dùng: “toi bi dau khop goi”",
    ]


def test_from_now_on_holds_for_the_wish_behind_it():
    parts = ["Từ giờ gọi mình là Bống nhé,", "trả lời ngắn thôi.", "Trời có mưa không?"]
    raw = json.dumps({"1": {"holds": "always"}, "2": {"holds": "this_answer"}})
    assert lasting_wishes(raw, parts[:2], parts) == parts[:2]
    apart = [parts[0], parts[2], parts[1]]
    assert lasting_wishes(raw, parts[:2], apart) == parts[:1]
    named = ["Gọi mình là Bống nhé,", parts[1]]
    assert lasting_wishes(raw, named, named) == named[:1]


def test_a_note_is_written_from_the_parts_of_its_own_line():
    lines = ["Đang ôn IELTS.", "Nuôi chó tên Đốm."]
    message, beside, parts = note_source(lines[0], lines[1:], SAID, GROUPS)
    assert "Đốm" not in message and "7.0" in message and "học gì" in message
    assert beside == () and parts == GROUPS[0]
    # What was told and has no line of its own stays in sight.
    assert note_source(lines[0], [], SAID, GROUPS)[0] == SAID
    # Two lines of one thing, and a line from elsewhere, are kept apart by questions.
    twice = ("Mục tiêu IELTS 7.0.",)
    assert note_source(lines[0], twice, SAID, GROUPS)[1] == twice
    assert note_source("Thích trà.", lines, SAID, GROUPS) == (SAID, tuple(lines), [])
    assert group_of("Thích trà.", GROUPS) is None and group_of("x", []) is None


def test_the_material_of_the_request_stands_in_no_note():
    """The canoe of the request was told of in the note on the wife."""
    said = "I'm building a canoe, half done. My wife is a vet. Give me a checklist"
    groups = [["My wife is a vet."]]
    details = "Building a canoe, half done. Wife works as a vet."
    line = "Has a wife who is a vet."
    assert told_details(details, line, said, groups) == "Wife works as a vet."
    assert told_details(details, line, said, []) == details
    groups = [["I'm building a canoe,", "half done."], *groups]
    assert told_details(details, line, said, groups) == details


def test_what_neither_line_nor_note_holds_is_quoted():
    line, label = (
        "Đang ôn IELTS.",
        "**Cách áp dụng:** Khi lập lịch học, tính theo kỳ thi.",
    )
    assert with_lost_parts(line, label, GROUPS[0]) == (
        f"Người dùng kể: “thi ngày 14/3, mục tiêu 7.0”.\n\n{label}"
    )
    note = f"Thi ngày 14/3, mục tiêu 7.0.\n\n{label}"
    assert with_lost_parts(line, note, GROUPS[0]) == note
    assert with_lost_parts(line, "", []) == ""
    # The joining word of the message means nothing in a quotation.
    told = ["I run in Hue,", "and my knee hurts after 15 km."]
    assert with_lost_parts("The user runs in Hue.", "", told) == (
        "In the user's words: “my knee hurts after 15 km”."
    )
    typed = "Người dùng: “toi co 3 sao ruong”"
    assert with_lost_parts(typed, "", ["toi co 3 sao ruong", "ban 8 nghin"]) == ""
