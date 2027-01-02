"""ADR-262 §9: things in a row, the language of an entry, and a summary in the user's words."""

import json
from uuid import uuid4

import pytest

from src.application.services.memory_extractor import (
    MAX_PARTS,
    PART_CHARS,
    build_extract_messages,
    extract_entries,
    message_parts,
    told_parts,
)
from src.application.services.memory_summary import (
    MAX_SUMMARY_CHARS,
    MAX_TYPED_CHARS,
    build_summary_messages,
    with_typed_entries,
)
from tests.test_memory_jobs import eventually, setup  # noqa: F401

ALLERGY = "Nhỏ em tôi dị ứng: tôm, cua, mực."
CALLED = "Từ giờ gọi mình là Bống,"


@pytest.mark.parametrize(
    "text, parts",
    [
        (
            f"{ALLERGY} Tôi còn nợ ngân hàng 20 triệu, so sánh giá rất kỹ.",
            [ALLERGY, "Tôi còn nợ ngân hàng 20 triệu,", "so sánh giá rất kỹ."],
        ),
        ("Em gái tớ dị ứng tôm, cua. Gợi ý", ["Em gái tớ dị ứng tôm, cua.", "Gợi ý"]),
        (
            "Mình bị dị ứng:\n- sữa bò\n- trứng\nGợi ý bữa sáng",
            ["Mình bị dị ứng: - sữa bò - trứng", "Gợi ý bữa sáng"],
        ),
        (
            "Mình nhờ chút: mình bị viêm xoang, dọn phòng giúp",
            ["Mình nhờ chút:", "mình bị viêm xoang,", "dọn phòng giúp"],
        ),
        ("Ghi nhớ giúp mình: thích trà", ["Ghi nhớ giúp mình:", "thích trà"]),
        (
            "Tóm tắt giúp:\ndòng số 1\ndòng số 2",
            ["Tóm tắt giúp:", "dòng số 1", "dòng số 2"],
        ),
        ("Chào, tôi là nha sĩ", ["Chào, tôi là nha sĩ"]),
        ("Ngủ ngon. Mai tôi đi Huế", ["Ngủ ngon.", "Mai tôi đi Huế"]),
    ],
)
def test_things_in_a_row_stay_with_what_leads_to_them(text, parts):
    assert message_parts(text) == parts


def test_a_row_without_an_end_keeps_the_bounds_of_the_parts():
    text = "Mình có: " + ", ".join(f"món số {n}" for n in range(300))
    parts = message_parts(text)
    assert len(parts) <= MAX_PARTS and all(len(part) <= PART_CHARS for part in parts)


@pytest.mark.parametrize(
    "text, told",
    [
        ("Dịch sang tiếng Anh: tôi dị ứng tôm, cua, mực", []),
        ("tom tat: toi sinh ra o Nam Dinh, nay lam tho moc", []),
        ("Viết lại cho hay hơn: mình thích leo núi, chụp ảnh đêm", []),
        ("Dịch giúp: tôi ăn chay. Mình là thợ bạc.", ["Mình là thợ bạc."]),
        ("Dịch: “Tôi ở Huế. Tôi có 2 con”. Mình là thợ bạc.", ["Mình là thợ bạc."]),
        ("Dịch giúp:\nmẹ tôi ở Huế, đã 70 tuổi", []),
        ("Mình dị ứng tôm, dịch giúp câu đó", ["Mình dị ứng tôm,", "dịch giúp câu đó"]),
        ("Dịch vụ của tôi: sửa ống nước tại nhà", None),
        ("Tóm tắt về mình: thợ mộc, đã 40 tuổi rồi", None),
        ("Sửa xe: tôi chạy Vario đời 2019", None),
        ("Sửa lại nhà: mái nhà tôi bị dột", None),
        ("Sửa cầu thang: nhà tôi có bé hai tuổi", None),
    ],
)
def test_a_text_to_work_on_tells_nothing_about_the_user(text, told):
    parts = message_parts(text)
    raw = json.dumps({str(n): "about_user" for n in range(1, len(parts) + 1)})
    found, _ = told_parts(raw, parts)
    assert [x for x in found if not x.endswith(":")] == (
        told if told is not None else [x for x in parts if not x.endswith(":")]
    )


def test_an_entry_is_asked_for_in_the_language_of_its_part():
    def asked(latest, part):
        return build_extract_messages({}, "", latest, [[part]])[1]["content"]

    latest = f"{CALLED} trả lời câu này bằng tiếng Anh: thủ đô của Úc là gì?"
    assert asked(latest, CALLED).endswith("Write in Vietnamese.")
    for part in ("I'm a nurse in Huế,", "My son can't eat nuts.", "Allergic to nuts"):
        assert "Vietnamese" not in asked(part, part)


def reply(add):
    return json.dumps({"add": add, "update": [], "delete": []})


@pytest.mark.asyncio
async def test_an_english_line_for_a_vietnamese_part_gives_way_to_its_words():
    async def ask(messages, schema, tokens):
        return reply([{"kind": "about_user", "text": "Is called Bống."}])

    parsed = await extract_entries(ask, {}, "", CALLED, [[CALLED]])
    assert parsed["add"] == [
        {"kind": "about_user", "text": "Người dùng: “Từ giờ gọi mình là Bống”"}
    ]
    english = ["Call me Bống from now on,"]
    parsed = await extract_entries(ask, {}, "", english[0], [english])
    assert parsed["add"][0]["text"] == "Is called Bống."


@pytest.mark.asyncio
async def test_an_english_line_of_several_is_asked_for_again_alone():
    groups = [[ALLERGY], ["Tôi còn nợ ngân hàng 20 triệu,"]]
    right = "Em gái dị ứng tôm, cua, mực."
    asked = []

    async def ask(messages, schema, tokens):
        asked.append(schema)
        if len(asked) > 1:
            return reply([{"kind": "about_user", "text": right}])
        lines = (
            "Has a sister who is allergic to shrimp.",
            "Còn nợ ngân hàng 20 triệu.",
        )
        return reply(
            {
                str(n): {"state": "new", "kind": "about_user", "text": line}
                for n, line in enumerate(lines, 1)
            }
        )

    parsed = await extract_entries(ask, {}, "", ALLERGY, groups)
    assert [row["text"] for row in parsed["add"]] == [
        right,
        "Còn nợ ngân hàng 20 triệu.",
    ]
    assert len(asked) == 2


def rows(*texts):
    return [
        {
            "id": f"m{n}",
            "kind": "about_user",
            "text": text,
            "created_at": f"2027-{n:03}",
        }
        for n, text in enumerate(texts)
    ]


FARM = "Người dùng: “ruong bi sau benh mat gan nua vu”"


def test_the_summary_never_puts_words_without_accents_in_other_words():
    entries = rows(
        "Tên là Bống.", FARM, "The user: “I like green tea”", "Người dùng: “ở Huế”"
    )
    content = build_summary_messages(entries)[1]["content"]
    assert "sau benh" not in content
    assert all(text in content for text in ("Bống", "green tea", "ở Huế"))
    assert with_typed_entries("- Tên là Bống.", entries) == f"- Tên là Bống.\n- {FARM}"


def test_the_summary_keeps_its_bound_with_the_typed_lines():
    entries = rows(
        *(f"Người dùng: “thua ruong so {n} {'lua ' * 50}”" for n in range(20))
    )
    text = with_typed_entries("\n".join(f"- dòng {n}" for n in range(400)), entries)
    assert len(text) <= MAX_SUMMARY_CHARS and text.startswith("- dòng 0\n")
    typed = [line for line in text.splitlines() if "thua ruong" in line]
    assert typed and "so 19 " in typed[0] and sum(map(len, typed)) <= MAX_TYPED_CHARS


@pytest.mark.asyncio
async def test_a_summary_of_typed_lines_alone_asks_core_nothing(setup):  # noqa: F811
    jobs, service, store = setup([], summary_delay=0.01)
    owner = uuid4()
    for n in range(3):
        text = f"Người dùng: “toi co {n + 2} sao ruong”"
        store.add(owner, text, "about_user", origin="auto")
    await eventually(lambda: store.view(owner).summary["text"])
    assert store.view(owner).summary["text"].count("sao ruong") == 3
    assert service.inference.calls == []
