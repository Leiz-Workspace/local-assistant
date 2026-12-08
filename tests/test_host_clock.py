"""Verify the host date lines (measured for decisions, quiet for answers) and the minute only for time questions (QW2, ADR-206)."""

import copy
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

import pytest

from apps.harness.inference import input_ceiling
from src.application.services import host_clock
from src.application.ports.inference import InferenceFailure
from src.application.services.context_composer import (
    POLICY,
    compose_context,
    with_time_line,
)
from src.application.services.host_clock import (
    HOST_TIMEZONE,
    asks_time,
    date_line,
    local_time,
    time_line,
)
from src.application.services.skill_contract import parse_manifest
from src.application.services.source_output_contract import (
    INSTRUCTIONS as SOURCE_INSTRUCTIONS,
    NAME as SOURCE_NAME,
)

LOGGER = logging.getLogger(__name__)
HOST = host_clock.host_timezone()
# Monday 2026-11-30, 14:05:42 in Ho Chi Minh City.
FROZEN = datetime(2026, 11, 30, 14, 5, 42, tzinfo=HOST)


async def count(messages):
    """Count characters so the clock lines have an exact, visible cost."""
    return sum(len(row["content"]) for row in messages)


def turns(question="Hôm nay ngày mấy?"):
    """Return one complete history pair and a current question."""
    return [
        {"role": "user", "content": "Earlier question"},
        {"role": "assistant", "content": "Earlier answer"},
        {"role": "user", "content": question},
    ]


TIME_QUESTION = "Mấy giờ rồi?"


@pytest.mark.parametrize(
    ("day", "weekday", "weekday_en"),
    [
        (30, "thứ Hai", "Monday"),
        (31, "thứ Ba", "Tuesday"),
        (32, "thứ Tư", "Wednesday"),
        (33, "thứ Năm", "Thursday"),
        (34, "thứ Sáu", "Friday"),
        (35, "thứ Bảy", "Saturday"),
        (36, "Chủ nhật", "Sunday"),
    ],
)
def test_date_line_names_every_weekday(day, weekday, weekday_en):
    """A frozen week from Monday 2026-11-30 maps to the Vietnamese and English day names.

    The decision line (default) is byte-identical to origin/production; the answer line is
    the quiet English fact (ADR-206 §2.5, W/en ablation 2026-12-08).
    """
    instant = FROZEN + timedelta(days=day - 30)
    expected = f"Hôm nay là {instant:%Y-%m-%d} ({weekday}), múi giờ Asia/Ho_Chi_Minh."
    assert date_line(instant) == expected
    assert date_line(instant, identity=False) == expected
    quiet = f"Date: {instant:%Y-%m-%d} ({weekday_en}), time zone Asia/Ho_Chi_Minh."
    assert date_line(instant, identity=True) == quiet


def test_lines_use_host_time_not_the_instant_offset():
    """A UTC instant is rendered in Ho Chi Minh time, including across local midnight."""
    before = datetime(2026, 11, 30, 16, 59, 59, tzinfo=timezone.utc)
    after = before + timedelta(seconds=1)
    assert date_line(before) == (
        "Hôm nay là 2026-11-30 (thứ Hai), múi giờ Asia/Ho_Chi_Minh."
    )
    assert date_line(before, identity=True) == (
        "Date: 2026-11-30 (Monday), time zone Asia/Ho_Chi_Minh."
    )
    assert time_line(before) == "Current time: 23:59 (Asia/Ho_Chi_Minh, UTC+07:00)."
    assert date_line(after) == (
        "Hôm nay là 2026-12-01 (thứ Ba), múi giờ Asia/Ho_Chi_Minh."
    )
    assert date_line(after, identity=True) == (
        "Date: 2026-12-01 (Tuesday), time zone Asia/Ho_Chi_Minh."
    )
    assert time_line(after) == "Current time: 00:00 (Asia/Ho_Chi_Minh, UTC+07:00)."
    new_year = datetime(2026, 12, 31, 17, 0, tzinfo=timezone.utc)
    assert date_line(new_year).startswith("Hôm nay là 2027-01-01 (thứ Sáu)")
    assert date_line(new_year, identity=True).startswith("Date: 2027-01-01 (Friday)")
    assert local_time(FROZEN.astimezone(timezone(timedelta(hours=-5)))) == FROZEN


@pytest.mark.parametrize(
    ("offset", "text"),
    [
        (timedelta(hours=7), "UTC+07:00"),
        (timedelta(0), "UTC"),
        (timedelta(hours=-3, minutes=-30), "UTC-03:30"),
        (timedelta(hours=5, minutes=45), "UTC+05:45"),
    ],
)
def test_offset_text_names_the_utc_offset(offset, text):
    """The time line names the offset, so the host minute is never read as another zone's."""
    moment = datetime(2026, 11, 30, 14, 5, tzinfo=timezone(offset))
    assert host_clock.offset_text(moment) == text


@pytest.mark.parametrize(
    "value",
    [
        datetime(2026, 11, 30, 14, 5),
        date(2026, 11, 30),
        "2026-11-30T14:05:00+07:00",
        1795993542,
        None,
    ],
)
def test_naive_or_non_datetime_clock_is_refused(value):
    """Only an aware instant is accepted; a naive time could silently be in the wrong zone."""
    for render in (local_time, date_line, time_line):
        with pytest.raises(ValueError, match="invalid_host_clock"):
            render(value)


def test_host_now_reads_an_aware_host_clock():
    """The live clock is aware, in the host zone, and within the current second range."""
    before = datetime.now(timezone.utc)
    now = host_clock.host_now()
    after = datetime.now(timezone.utc)
    assert now.utcoffset() == timedelta(hours=7)
    assert before <= now <= after


def test_missing_timezone_database_falls_back_to_fixed_utc_plus_7(monkeypatch, caplog):
    """Without tz data (the stack image has none) the zone is the exact fixed +07:00 offset."""
    caplog.set_level(logging.WARNING)

    def missing(key):
        """Simulate a host without a time zone database."""
        raise ZoneInfoNotFoundError(key)

    monkeypatch.setattr(host_clock, "ZoneInfo", missing)
    host_clock.host_timezone.cache_clear()
    try:
        zone = host_clock.host_timezone()
        assert zone is host_clock.FALLBACK_TIMEZONE
        assert zone.utcoffset(None) == timedelta(hours=7)
        assert host_clock.host_now().utcoffset() == timedelta(hours=7)
        instant = datetime(2026, 11, 30, 7, 5, tzinfo=timezone.utc)
        assert date_line(instant) == (
            "Hôm nay là 2026-11-30 (thứ Hai), múi giờ Asia/Ho_Chi_Minh."
        )
        assert date_line(instant, identity=True) == (
            "Date: 2026-11-30 (Monday), time zone Asia/Ho_Chi_Minh."
        )
        # The fixed fallback zone renders the same label and offset as the tz database.
        assert time_line(instant) == (
            "Current time: 14:05 (Asia/Ho_Chi_Minh, UTC+07:00)."
        )
        assert time_line(instant + timedelta(minutes=1)).startswith(
            "Current time: 14:06 "
        )
        assert "host_clock_timezone_database_missing" in caplog.text
    finally:
        host_clock.host_timezone.cache_clear()
    assert str(host_clock.host_timezone()) == HOST_TIMEZONE


@pytest.mark.asyncio
async def test_without_clock_the_composition_is_unchanged():
    """Callers that pass no clock (runs, benchmarks, goldens) keep the exact prior output."""
    fitted, report = await compose_context(turns(), count_tokens=count, preset="fast")
    assert fitted[0] == {"role": "system", "content": POLICY}
    assert fitted[1:] == turns()
    assert "Date:" not in str(fitted) and "Hôm nay là" not in str(fitted)
    assert "Current time" not in str(fitted)
    assert report["input_tokens"] == await count(fitted)


@pytest.mark.asyncio
async def test_normal_turn_gets_only_the_date_and_no_host_time_line():
    """A turn that does not ask the time carries the date in the system prompt and nothing else."""
    messages = turns()
    original = copy.deepcopy(messages)
    plain, plain_report = await compose_context(
        messages, count_tokens=count, preset="fast"
    )
    fitted, report = await compose_context(
        messages, count_tokens=count, preset="fast", now=FROZEN
    )
    assert messages == original
    # A decision-shaped request (identity false) keeps the measured Vietnamese line.
    date = "Hôm nay là 2026-11-30 (thứ Hai), múi giờ Asia/Ho_Chi_Minh."
    assert fitted[0] == {"role": "system", "content": POLICY + "\n" + date}
    assert fitted[1:] == original
    assert "[Host]" not in str(fitted) and "14:05" not in str(fitted)
    assert report["input_tokens"] == await count(fitted)
    assert report["input_tokens"] - plain_report["input_tokens"] == len("\n" + date)
    assert plain[0]["content"] == POLICY


@pytest.mark.asyncio
async def test_time_question_closes_the_current_turn_with_the_minute():
    """A "Mấy giờ rồi?" turn gets the counted minute line after its words, not in history."""
    messages = turns(TIME_QUESTION)
    original = copy.deepcopy(messages)
    plain, plain_report = await compose_context(
        messages, count_tokens=count, preset="fast"
    )
    fitted, report = await compose_context(
        messages, count_tokens=count, preset="fast", now=FROZEN
    )
    assert messages == original
    # A decision-shaped request (identity false) keeps the measured Vietnamese line.
    date = "Hôm nay là 2026-11-30 (thứ Hai), múi giờ Asia/Ho_Chi_Minh."
    time = "Current time: 14:05 (Asia/Ho_Chi_Minh, UTC+07:00)."
    assert fitted[0] == {"role": "system", "content": POLICY + "\n" + date}
    assert fitted[1:3] == original[:2]
    assert fitted[3] == {"role": "user", "content": TIME_QUESTION + "\n\n" + time}
    assert report["input_tokens"] == await count(fitted)
    assert report["input_tokens"] - plain_report["input_tokens"] == (
        len("\n" + date) + len("\n\n" + time)
    )
    assert plain[-1]["content"] == TIME_QUESTION


@pytest.mark.asyncio
async def test_explicit_clock_time_overrides_the_message_check():
    """A caller whose last message carries host text passes the decision it read itself."""
    forced, _ = await compose_context(
        turns(), count_tokens=count, preset="fast", now=FROZEN, clock_time=True
    )
    assert forced[-1]["content"].endswith("\n\n" + time_line(FROZEN))
    quiet, _ = await compose_context(
        turns(TIME_QUESTION),
        count_tokens=count,
        preset="fast",
        now=FROZEN,
        clock_time=False,
    )
    assert quiet[-1]["content"] == TIME_QUESTION
    # Without a clock nothing is added, whatever the flag says.
    unclocked, _ = await compose_context(
        turns(TIME_QUESTION), count_tokens=count, preset="fast", clock_time=True
    )
    assert unclocked[-1]["content"] == TIME_QUESTION


@pytest.mark.parametrize(
    "text",
    [
        "Mấy giờ rồi?",
        "mấy giờ rồi",
        "bây giờ là mấy giờ",
        "may gio roi",
        "mấy h rồi bạn",
        "Giờ hiện tại là bao nhiêu?",
        "thời gian hiện tại",
        "What time is it?",
        "what's the time",
        "What\u2019s the time now?",
        "Tell me the current time in Tokyo",
        "time now please",
        "Ở Tokyo bây giờ là mấy giờ?",
        "Hiện tại mấy giờ rồi?",
        "giờ này là mấy giờ",
        "What is the time right now?",
        "tell me the time",
        # Decomposed (NFD) Vietnamese is normalized before the check.
        "M\u00e2\u0301y gi\u01a1\u0300 r\u00f4\u0300i?",
    ],
)
def test_asks_time_detects_time_questions(text):
    assert asks_time(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "Hôm nay ngày mấy?",
        "hôm nay thứ mấy",
        "Bây giờ mình nên học gì?",
        "Viết cho mình một bài thơ về mùa thu",
        "Giải thích thuyết tương đối",
        "What is today's date?",
        "It is time to go",
        "Can you help me plan my week?",
        "may help you",
        # Durations, schedules and "time complexity" are not clock questions (P1 review).
        "what time complexity does quicksort have",
        "What time complexity does this loop have?",
        "current time complexity of my code",
        "What's the time complexity of binary search?",
        "I do not have time now to read it",
        "Mất bao nhiêu giờ để bay tới Tokyo?",
        "Học mấy giờ mỗi ngày là đủ?",
        "Phim dài bao nhiêu giờ?",
        "Tôi làm việc mấy h một ngày",
        "Cuộc họp lúc mấy giờ?",
        "what time does the store open",
        "What time zone is Hanoi in?",
        "",
        None,
        42,
    ],
)
def test_asks_time_ignores_other_messages(text):
    assert asks_time(text) is False


@pytest.mark.asyncio
async def test_system_prefix_is_stable_within_a_day_and_changes_at_midnight():
    """Day precision keeps the llama.cpp prompt-cache prefix identical until local midnight."""
    times = [
        datetime(2026, 11, 30, 0, 0, tzinfo=HOST),
        FROZEN,
        datetime(2026, 11, 30, 23, 59, 59, tzinfo=HOST),
    ]
    systems, currents, asked = set(), set(), set()
    for instant in times:
        fitted, _ = await compose_context(
            turns(), count_tokens=count, preset="fast", now=instant
        )
        systems.add(fitted[0]["content"])
        currents.add(fitted[-1]["content"])
        timed, _ = await compose_context(
            turns(TIME_QUESTION), count_tokens=count, preset="fast", now=instant
        )
        asked.add(timed[-1]["content"])
    # A normal turn is byte-identical all day; only a time question carries the minute.
    assert len(systems) == 1 and len(currents) == 1 and len(asked) == 3
    tomorrow, _ = await compose_context(
        turns(),
        count_tokens=count,
        preset="fast",
        now=datetime(2026, 12, 1, 0, 0, tzinfo=HOST),
    )
    assert tomorrow[0]["content"] not in systems
    assert tomorrow[0]["content"].endswith(
        "2026-12-01 (thứ Ba), múi giờ Asia/Ho_Chi_Minh."
    )


@pytest.mark.asyncio
async def test_date_sits_between_policy_and_contract_and_skill():
    """The host date is host policy, so it precedes the output contract and a reviewed skill."""
    skill = parse_manifest(Path("configs/skills/source-reader.v1.json").read_bytes())
    fitted, _ = await compose_context(
        [{"role": "user", "content": "Explain this source."}],
        count_tokens=count,
        preset="fast",
        skill=skill,
        output_contract=SOURCE_NAME,
        now=FROZEN,
    )
    system = fitted[0]["content"]
    assert system.startswith(POLICY + "\n" + date_line(FROZEN) + "\n")
    assert system.index(date_line(FROZEN)) < system.index(SOURCE_INSTRUCTIONS)
    assert system.endswith(skill.instructions)


@pytest.mark.asyncio
async def test_evidence_follows_the_time_line():
    """Attachments still close the current turn; the time line stays next to the user's words."""
    fitted, report = await compose_context(
        turns(TIME_QUESTION),
        count_tokens=count,
        preset="fast",
        evidence=[b"Attached file: a.txt\n\nalpha"],
        now=FROZEN,
    )
    content = fitted[-1]["content"]
    assert content.startswith(TIME_QUESTION + "\n\n" + time_line(FROZEN) + "\n")
    assert content.index(time_line(FROZEN)) < content.index("<attachment>")
    assert len(report["included_evidence"]) == 1


@pytest.mark.asyncio
async def test_non_user_last_turn_gets_no_time_line_and_stays_refused():
    """Only a current user turn carries the time line; a trailing assistant turn is still refused."""
    rows = turns()[:2]
    assert with_time_line(rows, FROZEN) is rows
    with pytest.raises(InferenceFailure) as failure:
        await compose_context(rows, count_tokens=count, preset="fast", now=FROZEN)
    assert failure.value.code == "invalid_context"
    assert with_time_line(turns(), FROZEN)[-1]["content"].endswith(time_line(FROZEN))


@pytest.mark.asyncio
async def test_invalid_clock_fails_closed_before_counting():
    """A naive clock is a host fault and never reaches the tokenizer or the model."""
    calls = []

    async def counting(messages):
        """Record every count call."""
        calls.append(messages)
        return await count(messages)

    with pytest.raises(ValueError, match="invalid_host_clock"):
        await compose_context(
            turns(),
            count_tokens=counting,
            preset="fast",
            now=datetime(2026, 11, 30, 14, 5),
        )
    assert calls == []


@pytest.mark.asyncio
async def test_clock_lines_are_charged_to_the_input_budget():
    """At the exact input ceiling the clock lines are what make strict refuse and the default trim."""
    ceiling = input_ceiling("fast", None, None)
    rows = turns(TIME_QUESTION)
    used = await count([{"role": "system", "content": POLICY}] + rows)
    rows[0]["content"] += "x" * (ceiling - used)
    fitted, report = await compose_context(
        rows, count_tokens=count, preset="fast", strategy="strict"
    )
    assert report["input_tokens"] == ceiling and report["trimmed_messages"] == 0
    with pytest.raises(ValueError, match="strict_context_would_trim"):
        await compose_context(
            rows, count_tokens=count, preset="fast", strategy="strict", now=FROZEN
        )
    fitted, report = await compose_context(
        rows, count_tokens=count, preset="fast", now=FROZEN
    )
    assert report["trimmed_messages"] == 2
    assert fitted[-1]["content"].endswith(time_line(FROZEN))
    assert report["input_tokens"] == await count(fitted) <= ceiling


@pytest.mark.asyncio
async def test_history_policy_path_carries_both_lines_and_recalls_on_user_words(
    monkeypatch,
):
    """The explicit-history path keeps the date and time and ranks recall on the user's text."""
    from src.application.services import context_composer
    from src.application.services.context_composer import CLIENT_SYSTEM_HEADER

    queries = []
    reduce = context_composer.reduce_history

    async def recording(working, **options):
        """Record the recall query, then reduce as usual."""
        queries.append(options["query"])
        return await reduce(working, **options)

    monkeypatch.setattr(context_composer, "reduce_history", recording)
    rows = [{"role": "system", "content": "System policy"}] + turns(TIME_QUESTION)
    fitted, report = await compose_context(
        rows,
        count_tokens=count,
        preset="fast",
        history_policy={"mode": "sliding-window", "window_turns": 1},
        now=FROZEN,
    )
    # The client system message is folded into the one host system message, after it.
    assert fitted[0]["content"] == (
        POLICY + "\n" + date_line(FROZEN) + CLIENT_SYSTEM_HEADER + "System policy"
    )
    assert [row["role"] for row in fitted].count("system") == 1
    assert fitted[-1]["content"] == TIME_QUESTION + "\n\n" + time_line(FROZEN)
    assert queries == [TIME_QUESTION]
    assert report["schema_version"] == 2
    assert report["input_tokens"] == await count(fitted)
    LOGGER.info("test_host_clock_history_path_verified")


@pytest.mark.asyncio
async def test_answer_language_rule_closes_the_policy_of_a_text_answer_only():
    """Evidence is often Vietnamese; an answer to an English message names English."""
    from src.application.services.context_composer import ANSWER_LANGUAGE_RULE

    rows = [{"role": "user", "content": "What are three tips for focus?"}]
    plain, _ = await compose_context(
        rows, count_tokens=count, preset="fast", now=FROZEN
    )
    vietnamese = [{"role": "user", "content": "Cho mình ba mẹo để tập trung."}]
    unchanged, _ = await compose_context(
        vietnamese, count_tokens=count, preset="fast", now=FROZEN, answer_language=True
    )
    assert unchanged[0]["content"] == POLICY + "\n" + date_line(FROZEN)
    answer, report = await compose_context(
        rows, count_tokens=count, preset="fast", now=FROZEN, answer_language=True
    )
    assert plain[0]["content"] == POLICY + "\n" + date_line(FROZEN)
    assert answer[0]["content"] == (
        POLICY + "\n" + date_line(FROZEN) + "\n" + ANSWER_LANGUAGE_RULE
    )
    assert answer[-1]["content"] == plain[-1]["content"]
    assert report["input_tokens"] == await count(answer)
    structured, _ = await compose_context(
        rows,
        count_tokens=count,
        preset="fast",
        output_contract="source-value-quote-v1",
        answer_language=True,
    )
    assert ANSWER_LANGUAGE_RULE not in structured[0]["content"]


@pytest.mark.asyncio
async def test_answer_requests_carry_the_language_rule_and_decision_requests_do_not():
    """complete and stream answer; plan decides and keeps the measured request shape."""
    import httpx

    from apps.harness.inference import ProductInference

    class Stop(Exception):
        """Raised by the spy so no request leaves the test."""

    seen = []
    inference = ProductInference(
        transport=httpx.MockTransport(lambda request: httpx.Response(404))
    )

    async def prepare(messages, **options):
        seen.append(options.get("answer_language", False))
        raise Stop

    inference.prepare = prepare
    rows = [{"role": "user", "content": "hi"}]
    with pytest.raises(Stop):
        await inference.complete(rows)
    with pytest.raises(Stop):
        await inference.plan(rows, schema={})
    with pytest.raises(Stop):
        async for _ in inference.stream(rows, product=True):
            pass
    assert seen == [True, False, True]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("What are three tips for staying focused?", True),
        ("List the expenses in the attached file.", True),
        ("How much is 15% of 200?", True),
        ("Cho mình ba mẹo để tập trung.", False),
        ("cho minh 3 meo de tap trung", False),
        ("can the to do it", False),
        ("What is mức lương trung bình?", False),
        ("/calc 15% of 200", False),
        ("Bonjour, comment allez-vous?", False),
        ("", False),
    ],
)
def test_writes_english_detects_english_messages_only(text, expected):
    from src.application.services.context_composer import writes_english

    assert writes_english(text) is expected


@pytest.mark.asyncio
async def test_decision_requests_get_the_measured_date_and_answers_the_quiet_one():
    """identity false keeps origin/production's Vietnamese line; identity true the English fact.

    Live W/en ablation 2026-12-08 (ADR-206 §2.5): the English line in decision requests
    scored 18/20, the Vietnamese line with the production action policies 20/20. The minute
    line for a time question is the same in both.
    """
    from src.application.services.assistant_prompt import ANSWER_POLICY, MEASURED_POLICY

    rows = turns(TIME_QUESTION)
    decision, _ = await compose_context(
        rows, count_tokens=count, preset="fast", now=FROZEN
    )
    answer, _ = await compose_context(
        rows, count_tokens=count, preset="fast", now=FROZEN, identity=True
    )
    vietnamese = "Hôm nay là 2026-11-30 (thứ Hai), múi giờ Asia/Ho_Chi_Minh."
    quiet = "Date: 2026-11-30 (Monday), time zone Asia/Ho_Chi_Minh."
    assert decision[0]["content"] == MEASURED_POLICY + "\n" + vietnamese
    assert answer[0]["content"] == ANSWER_POLICY + "\n" + quiet
    assert "Date:" not in decision[0]["content"]
    assert "Hôm nay là" not in answer[0]["content"]
    minute = TIME_QUESTION + "\n\n" + time_line(FROZEN)
    assert decision[-1]["content"] == answer[-1]["content"] == minute
