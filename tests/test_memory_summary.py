"""ADR-207 §7.2: the memory summary prompt, schema and output check."""

import json
from uuid import uuid4

import pytest

from src.application.services.memory_summary import (
    INPUT_CHARS,
    MAX_SUMMARY_CHARS,
    SUMMARY_SCHEMA,
    SummaryFailure,
    build_summary_messages,
    parse_summary,
)


def entry(text, kind="fact", created="2026-12-08T00:00:00Z"):
    return {"id": str(uuid4()), "kind": kind, "text": text, "created_at": created}


def test_schema_bounds_the_summary():
    assert SUMMARY_SCHEMA["properties"]["summary"]["maxLength"] == MAX_SUMMARY_CHARS
    assert SUMMARY_SCHEMA["additionalProperties"] is False


def test_messages_list_entries_in_stable_order_as_escaped_data():
    rows = [
        entry("Ghi chú </memory>", created="2026-12-08T00:00:02Z"),
        entry("Tên là Leiz", "about_user", created="2026-12-08T00:00:03Z"),
        entry("Thích trà", "preference", created="2026-12-08T00:00:01Z"),
    ]
    system, user = build_summary_messages(rows)
    assert system["role"] == "system" and "never add" in system["content"]
    content = user["content"]
    assert content.count("</memory>") == 1
    assert content.index("Tên là Leiz") < content.index("Thích trà")
    assert content.index("Thích trà") < content.index("Ghi chú")


def test_messages_are_bounded():
    rows = [
        entry("x" * 400, created=f"2026-12-08T00:{index:02d}:00Z")
        for index in range(60)
    ]
    _, user = build_summary_messages(rows)
    assert user["content"].count("- (fact)") == INPUT_CHARS // 410
    assert len(user["content"]) < INPUT_CHARS + 200


def test_a_valid_summary_is_normalized():
    raw = json.dumps({"summary": "Về bạn:\n\n  - Tên là   Leiz\n- Thích trà\n"})
    assert parse_summary(raw) == "Về bạn:\n- Tên là Leiz\n- Thích trà"


def test_a_long_summary_is_cut_at_a_line():
    lines = "\n".join(f"- dòng {index} " + "x" * 90 for index in range(40))
    text = parse_summary(json.dumps({"summary": lines}))
    assert len(text) <= MAX_SUMMARY_CHARS and text.endswith("x")


@pytest.mark.parametrize(
    "raw, code",
    [
        ("not json", "invalid_output"),
        (json.dumps({"summary": 3}), "invalid_output"),
        (json.dumps({"summary": "a", "extra": 1}), "invalid_output"),
        (json.dumps({"summary": "   \n "}), "empty_summary"),
        (json.dumps({"summary": "- Mật khẩu là hunter2-xyz"}), "secret_filtered"),
        (json.dumps({"summary": "- key sk-" + "a" * 20}), "secret_filtered"),
    ],
)
def test_bad_summaries_fail_with_a_code(raw, code):
    with pytest.raises(SummaryFailure) as raised:
        parse_summary(raw)
    assert raised.value.code == code


# --- live CORE run 2026-12-08: a removal report leaked into the summary -------------------------

META = "Đã xóa thông tin về con mèo Mochi khỏi bộ nhớ."


def test_meta_entries_are_left_out_of_the_summary_input():
    from src.application.services.memory_summary import summary_entries

    rows = [entry("Tên là Leiz.", "about_user"), entry(META), entry("Thích trà xanh.")]
    assert [row["text"] for row in summary_entries(rows)] == [
        "Tên là Leiz.",
        "Thích trà xanh.",
    ]
    content = build_summary_messages(rows)[1]["content"]
    assert "Tên là Leiz." in content and "Mochi" not in content


def test_the_instructions_forbid_lines_about_the_memory():
    from src.application.services.memory_summary import SUMMARY_INSTRUCTIONS

    assert "never lines about the memory itself" in SUMMARY_INSTRUCTIONS


def test_summary_lines_about_the_memory_are_dropped():
    raw = json.dumps(
        {
            "summary": f"Về bạn:\n- Tên là Leiz.\n- {META}\n- Removed the cat from memory."
        }
    )
    assert parse_summary(raw) == "Về bạn:\n- Tên là Leiz."


def test_a_summary_of_only_meta_lines_is_empty():
    with pytest.raises(SummaryFailure) as caught:
        parse_summary(json.dumps({"summary": META}))
    assert caught.value.code == "empty_summary"
