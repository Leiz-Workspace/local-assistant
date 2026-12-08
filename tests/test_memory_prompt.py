"""ADR-207 §5.3: the bounded memory body (budget boundary, overflow ranking, stable order)."""

from src.application.services.harness_memory import MemoryView
from src.application.services.memory_prompt import (
    ABOUT_USER_CHARS,
    MEMORY_PROMPT_CHARS,
    SUMMARY_PROMPT_CHARS,
    render_memory,
)


def entry(index, text, kind="fact", created="2026-12-08T00:00:00Z", updated=None):
    return {
        "id": f"00000000-0000-4000-8000-{index:012d}",
        "scope_id": "global",
        "kind": kind,
        "text": text,
        "origin": "auto",
        "reviewed": False,
        "created_at": created,
        "updated_at": updated or created,
        "source": {"conversation_id": None, "turn_id": None},
        "rev": 1,
    }


def view(entries, summary="", use_memory=True):
    return MemoryView(
        revision=1,
        settings={"use_memory": use_memory, "auto_save": True},
        entries=tuple(entries),
        summary={"text": summary, "generated_at": None, "revision": 1},
        proposals=(),
        usage={"entries": len(entries), "bytes": 0},
    )


def test_off_or_empty_renders_nothing():
    assert render_memory(view([]), query="x").text == ""
    assert render_memory(view([], summary="Tóm tắt"), query="x").text == ""
    assert render_memory(view([entry(1, "Tên là Leiz")], use_memory=False)).text == ""
    assert render_memory(None).text == ""


def test_all_entries_fit_in_stable_order_without_summary():
    rows = [
        entry(3, "Ghi chú", "fact"),
        entry(2, "Thích jazz", "preference", "2026-12-08T00:00:02Z"),
        entry(1, "Tên là Leiz", "about_user", "2026-12-08T00:00:03Z"),
        entry(4, "Thích trà", "preference", "2026-12-08T00:00:01Z"),
    ]
    selection = render_memory(view(rows, summary="Tóm tắt cũ"), query="jazz")
    assert selection.text == (
        "- (about_user) Tên là Leiz\n"
        "- (preference) Thích trà\n"
        "- (preference) Thích jazz\n"
        "- (fact) Ghi chú"
    )
    assert selection.summary_used is False and len(selection.entries) == 4
    # The query does not change a block that fits, so the prefix cache stays warm.
    assert render_memory(view(rows), query="trà").text == selection.text
    assert selection.chars == len(selection.text)


def filler(count, size):
    return [
        entry(index, f"ghi chú {index:03d} " + "x" * (size - 12), "fact")
        for index in range(count)
    ]


def test_budget_boundary_exactly_fits_and_one_over_overflows():
    # Each line is len("- (fact) ") + size + 1 newline = size + 10 characters.
    size = MEMORY_PROMPT_CHARS // 10 - 10
    rows = filler(10, size)
    assert sum(len(f"- (fact) {row['text']}\n") for row in rows) == MEMORY_PROMPT_CHARS
    fits = render_memory(view(rows))
    assert len(fits.entries) == 10 and fits.summary_used is False
    rows[0]["text"] += "y"
    over = render_memory(view(rows, summary="Tóm tắt"))
    assert over.summary_used is True and len(over.entries) < 10
    assert over.chars <= MEMORY_PROMPT_CHARS


def test_overflow_puts_summary_and_about_user_first_then_ranks_by_query():
    rows = filler(60, 150)
    rows.append(entry(900, "Tên là Leiz", "about_user"))
    rows.append(entry(901, "Đang làm dự án Aevra bằng Python", "project"))
    rows.append(
        entry(902, "Thích nhạc jazz", "preference", updated="2026-12-09T00:00:00Z")
    )
    summary = "S" * (SUMMARY_PROMPT_CHARS + 500)
    selection = render_memory(view(rows, summary=summary), query="dự án Aevra thế nào?")
    text = selection.text
    assert text.startswith(
        "Summary:\n" + "S" * SUMMARY_PROMPT_CHARS + "\n\nRelevant entries:\n"
    )
    assert "S" * (SUMMARY_PROMPT_CHARS + 1) not in text
    assert "- (about_user) Tên là Leiz" in text
    assert "- (project) Đang làm dự án Aevra bằng Python" in text
    assert len(text) <= MEMORY_PROMPT_CHARS
    # Listed in stable order: about_user, preference, project, then facts.
    body = text.split("Relevant entries:\n", 1)[1].splitlines()
    kinds = [line.split(")")[0] for line in body]
    assert kinds == sorted(
        kinds,
        key=lambda value: [
            "- (about_user",
            "- (preference",
            "- (project",
            "- (fact",
        ].index(value),
    )


def test_overflow_without_summary_has_no_header_and_prefers_recent_on_ties():
    rows = filler(60, 150)
    rows[5]["updated_at"] = "2026-12-10T00:00:00Z"
    selection = render_memory(view(rows), query="")
    assert not selection.text.startswith("Summary:")
    assert rows[5]["id"] in selection.entries
    assert len(selection.text) <= MEMORY_PROMPT_CHARS


def test_about_user_has_priority_up_to_its_bound_on_overflow():
    facts = [
        entry(index, f"nhạc jazz số {index:03d} " + "j" * 150) for index in range(60)
    ]
    about = [
        entry(500 + index, f"về bạn {index:02d} " + "a" * 200, "about_user")
        for index in range(10)
    ]
    selection = render_memory(view(facts + about), query="nhạc jazz")
    lines = [line for line in selection.text.splitlines() if "(about_user)" in line]
    size = len(lines[0]) + 1
    # The query matches every fact, yet the first about_user entries up to the bound stay.
    assert len(lines) >= ABOUT_USER_CHARS // size
    assert [line.split()[4] for line in lines[: ABOUT_USER_CHARS // size]] == [
        f"{index:02d}" for index in range(ABOUT_USER_CHARS // size)
    ]
    assert len(selection.text) <= MEMORY_PROMPT_CHARS
