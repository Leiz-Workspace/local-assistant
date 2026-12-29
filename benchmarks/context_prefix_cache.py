"""Measure llama.cpp prompt-cache reuse per turn on the legacy and compact paths (ADR-208 §9.2).

A scripted, public, synthetic 14-turn conversation (Vietnamese and English) runs through
``ProductInference.stream(product=True)`` twice: once on the legacy path and once on the
compact path, which compacts manually before turn 8. Each turn carries what a live turn
carries: a fixed host clock (``now``), a synthetic owner memory selected per message as
``routes.personal_memory`` does, a synthetic AEVRA.md block, and (unless ``decision`` is
off) one decision request with the production catalog on the same slot before the answer.
Each turn records ``input_tokens``, ``prompt_n`` and ``cache_n`` (from the
``product_stream_timings`` audit record), a digest of the answer's system message and of
each per-query source (memory selection, answer notes, language rule), so step D can say
how often, and why, the system bytes changed.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx

from apps.harness.inference import ProductInference
from benchmarks.har008 import save_json
from benchmarks.scripts.tpe2_production_o2 import RecordedRegistry
from src.application.services.agent_loop import _tool_spec
from src.application.services.context_composer import answer_notes, writes_english
from src.application.services.harness_instructions import (
    InstructionsView,
    render_instructions,
)
from src.application.services.memory_prompt import render_memory

LOGGER = logging.getLogger(__name__)
PATHS = ("legacy", "compact")
COMPACT_BEFORE_TURN = 8
KEEP_RECENT = 2
MAX_TOKENS = 512
SUMMARY_SECONDS = 120
LOW_CACHE_SHARE = 0.5
# A fixed clock: the date line stays the same for the whole run, as within one live day.
NOW = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)
SOURCES = ("memory", "notes", "language")
SCRIPT = (
    "Mình đang lên kế hoạch chuyển kho Đà Nẵng sang kệ VK-634R. Ghi nhớ giúp mình nhé.",
    "The pilot starts on Monday with three pallets of spare parts.",
    "Không được giao hàng sau 18:00 ở cổng K-27, đó là quy định của khu công nghiệp.",
    "Please list two risks of moving pallets during the rainy season.",
    "Ngân sách tối đa cho đợt thử nghiệm là 40 triệu đồng.",
    "Suggest a short name for the pilot project.",
    "Nhóm vận hành gồm chị Lan và anh Minh, liên lạc qua kênh nội bộ.",
    "What did we decide about the delivery gate?",
    "Tóm tắt các ràng buộc chính của đợt thử nghiệm.",
    "Draft a two-line message to the warehouse team about Monday.",
    "Nếu trễ một ngày thì chi phí phát sinh khoảng bao nhiêu phần trăm?",
    "Which shelf model are we using?",
    "Nhắc mình lúc 8 giờ sáng thứ Hai kiểm tra kệ VK-634R nhé.",
    "Thanks, give me a one-line recap of the whole plan.",
)
# Synthetic public owner memory, over MEMORY_PROMPT_CHARS so selection varies per message.
MEMORY_TOPICS = (
    "kho Đà Nẵng",
    "kệ VK-634R",
    "cổng K-27",
    "pallet spare parts",
    "ngân sách thử nghiệm",
    "chị Lan",
    "anh Minh",
    "rainy season logistics",
    "kênh nội bộ",
    "warehouse team",
)
MEMORY_ENTRIES = tuple(
    dict(
        id=f"00000000-0000-4000-8000-{number:012d}",
        kind=("about_user", "preference", "project", "fact")[number % 4],
        text=(
            f"Ghi chú {number} về {MEMORY_TOPICS[number % len(MEMORY_TOPICS)]}: "
            + "chi tiết vận hành được ghi lại để tham khảo khi lập kế hoạch. " * 2
        ).strip(),
        created_at=f"2026-11-{1 + number % 28:02d}T08:00:00Z",
        updated_at=f"2026-11-{1 + number % 28:02d}T08:00:00Z",
    )
    for number in range(48)
)
INSTRUCTIONS_TEXT = (
    "Trả lời ngắn gọn, ưu tiên gạch đầu dòng.\n"
    "Khi nhắc tới kho, luôn ghi rõ mã kệ và cổng."
)


def memory_view():
    """The synthetic memory as the store's view: entries, no summary, memory on."""
    return SimpleNamespace(
        entries=[dict(entry) for entry in MEMORY_ENTRIES],
        summary=None,
        settings={"use_memory": True},
    )


def instructions_block():
    """The synthetic AEVRA.md rendered exactly as a live turn renders it."""
    raw = INSTRUCTIONS_TEXT.encode("utf-8")
    view = InstructionsView(
        text=INSTRUCTIONS_TEXT,
        bytes=len(raw),
        truncated=False,
        sha256=hashlib.sha256(raw).hexdigest(),
        updated_at=None,
        state="ok",
        path="AEVRA.md",
    )
    return render_instructions(view)


def digest(text):
    """A short stable digest of one per-query source."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TimingsCapture(logging.Handler):
    """Collect the integer fields of each ``product_stream_timings`` audit record."""

    def __init__(self):
        super().__init__(logging.INFO)
        self.records = []

    def emit(self, record):
        if record.getMessage().startswith("product_stream_timings"):
            prompt_n, cache_n, prompt_ms, predicted_n = record.args
            self.records.append(
                dict(
                    prompt_n=prompt_n,
                    cache_n=cache_n,
                    prompt_ms=prompt_ms,
                    predicted_n=predicted_n,
                )
            )


def parse_frames(chunks):
    """Return (context payload, answer text) from product SSE byte frames."""
    context, parts = None, []
    for chunk in chunks:
        for block in chunk.decode().split("\n\n"):
            if not block.strip():
                continue
            event, data = None, None
            for line in block.split("\n"):
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    data = line[6:]
            if data is None or data == "[DONE]":
                continue
            value = json.loads(data)
            if event == "context":
                context = value
                continue
            for choice in value.get("choices") or []:
                text = (choice.get("delta") or {}).get("content")
                if isinstance(text, str):
                    parts.append(text)
    return context, "".join(parts)


def system_digest(inference_calls):
    """Digest of the system message sent upstream on the last recorded request, or None."""
    for payload in reversed(inference_calls):
        messages = payload.get("messages") or []
        if messages and messages[0].get("role") == "system":
            return hashlib.sha256(messages[0]["content"].encode()).hexdigest()
    return None


def pairs_of(messages, count):
    """The first ``count`` (user, assistant) pairs of a message list."""
    return [(messages[2 * i], messages[2 * i + 1]) for i in range(count)]


async def decide(inference, messages, options):
    """One agent step with the production catalog; return its finite status."""
    registry = RecordedRegistry(injection=False, request_text=messages[-1]["content"])
    try:
        await inference.agent_call(
            messages,
            tools=[_tool_spec(item) for item in registry.catalog()],
            thinking=False,
            **options,
        )
    except Exception as error:  # Finite classification; the answer still runs.
        return getattr(error, "code", None) or type(error).__name__
    return "ok"


async def drive(
    inference,
    path,
    *,
    capture,
    sent,
    decisions=None,
    decision=True,
    clock=time.monotonic,
):
    """Run the script on one path; return one row per turn."""
    history, rows, compact, covered = [], [], None, 0
    view, instructions = memory_view(), instructions_block()
    for turn, text in enumerate(SCRIPT, start=1):
        row = dict(path=path, turn=turn, status="INCOMPLETE")
        if path == "compact" and turn == COMPACT_BEFORE_TURN:
            loop = asyncio.get_running_loop()
            started = clock()
            done = len(history) // 2
            summary, report = await inference.compact(
                pairs_of(history, done),
                offset=0,
                previous=None,
                turn_tools={},
                keep_recent=KEEP_RECENT,
                preset="fast",
                deadline=loop.time() + SUMMARY_SECONDS,
            )
            covered = summary.covered_pairs
            compact = {"summary": summary, "covered_pairs": covered}
            row.update(
                compacted=True,
                summary_seconds=round(clock() - started, 6),
                covered_pairs=covered,
                summary_report=report,
            )
        history.append(dict(role="user", content=text))
        memory = render_memory(view, query=text).text
        options = dict(preset="fast", now=NOW, instructions=instructions)
        if memory:
            options["memory"] = memory
        messages = history
        if compact is not None:
            options["compact"] = compact
            messages = history[2 * covered :]
        row["sources"] = dict(
            memory=digest(memory),
            notes=digest(answer_notes(text, memory=memory, instructions=instructions)),
            language="en" if writes_english(text) else "other",
        )
        if decision:
            before_decisions = len(decisions) if decisions is not None else 0
            row["decision_status"] = await decide(inference, messages, options)
            if decisions is not None and len(decisions) > before_decisions:
                row["decision_system_sha256"] = system_digest(decisions)
        before = len(capture.records)
        chunks = []
        started = clock()
        try:
            async for chunk in inference.stream(
                messages, max_tokens=MAX_TOKENS, product=True, **options
            ):
                chunks.append(chunk)
        except Exception as error:
            row.update(
                status="STREAM_FAILED",
                error=getattr(error, "code", type(error).__name__),
            )
            rows.append(row)
            history.append(dict(role="assistant", content=""))
            continue
        context, answer = parse_frames(chunks)
        timing = capture.records[before] if len(capture.records) > before else {}
        row.update(
            status="COMPLETE",
            total_seconds=round(clock() - started, 6),
            input_tokens=(context or {}).get("input_tokens"),
            prompt_n=timing.get("prompt_n"),
            cache_n=timing.get("cache_n"),
            system_sha256=system_digest(sent),
        )
        history.append(dict(role="assistant", content=answer))
        rows.append(row)
    return rows


def summarize(rows):
    """Per path: low-cache share, system byte changes and per-turn series."""
    result = {}
    for path in PATHS:
        done = [
            row for row in rows if row["path"] == path and row["status"] == "COMPLETE"
        ]
        measured = [
            row
            for row in done
            if isinstance(row.get("cache_n"), int)
            and row["cache_n"] >= 0
            and row.get("input_tokens")
        ]
        low = sum(
            row["cache_n"] < LOW_CACHE_SHARE * row["input_tokens"] for row in measured
        )
        changes, causes = 0, dict.fromkeys(SOURCES + ("other",), 0)
        for before, after in zip(done, done[1:]):
            if (
                before.get("system_sha256") is None
                or after.get("system_sha256") is None
                or before["system_sha256"] == after["system_sha256"]
            ):
                continue
            changes += 1
            moved = [
                source
                for source in SOURCES
                if (before.get("sources") or {}).get(source)
                != (after.get("sources") or {}).get(source)
            ]
            for source in moved or ["other"]:
                causes[source] += 1
        result[path] = dict(
            turns=len(done),
            measured=len(measured),
            low_cache_turns=low,
            low_cache_share=round(low / len(measured), 4) if measured else None,
            system_changes=changes,
            system_change_sources=causes,
            decision_failures=sum(
                row.get("decision_status") not in (None, "ok") for row in done
            ),
            series=[
                dict(
                    turn=row["turn"],
                    input_tokens=row.get("input_tokens"),
                    prompt_n=row.get("prompt_n"),
                    cache_n=row.get("cache_n"),
                )
                for row in done
            ],
        )
    return result


class Recording(httpx.AsyncBaseTransport):
    """An httpx transport wrapper that keeps the JSON body of each chat request.

    Streamed (answer) bodies go to ``sent``; non-streamed (decision) bodies to
    ``decisions`` when given.
    """

    def __init__(self, transport, sent, decisions=None):
        self.transport, self.sent, self.decisions = transport, sent, decisions

    async def handle_async_request(self, request):
        if request.url.path == "/v1/chat/completions":
            await request.aread()
            body = json.loads(request.content)
            if body.get("stream"):
                self.sent.append(body)
            elif self.decisions is not None:
                self.decisions.append(body)
        return await self.transport.handle_async_request(request)

    async def aclose(self):
        await self.transport.aclose()


async def run(
    inference, output, *, sent, decisions=None, decision=True, clock=time.monotonic
):
    """Run both paths once and retain per-turn rows plus the summary; refuses an existing output."""
    output = Path(output)
    output.mkdir(mode=0o700, parents=False, exist_ok=False)
    save_json(
        output / "frozen-inputs.json",
        dict(
            schema_version=2,
            script=list(SCRIPT),
            paths=list(PATHS),
            compact_before_turn=COMPACT_BEFORE_TURN,
            keep_recent=KEEP_RECENT,
            max_tokens=MAX_TOKENS,
            now=NOW.isoformat(),
            memory_entries=len(MEMORY_ENTRIES),
            memory_sha256=digest(json.dumps(MEMORY_ENTRIES, ensure_ascii=False)),
            instructions_sha256=digest(INSTRUCTIONS_TEXT),
            decision=decision,
        ),
    )
    capture = TimingsCapture()
    logger = logging.getLogger("apps.harness.inference")
    logger.addHandler(capture)
    previous = logger.level
    if logger.getEffectiveLevel() > logging.INFO:
        logger.setLevel(logging.INFO)
    rows = []
    try:
        for path in PATHS:
            path_rows = await drive(
                inference,
                path,
                capture=capture,
                sent=sent,
                decisions=decisions,
                decision=decision,
                clock=clock,
            )
            save_json(output / f"{path}.json", path_rows)
            rows.extend(path_rows)
            LOGGER.info(
                "context_prefix_cache_path path=%s complete=%d",
                path,
                sum(row["status"] == "COMPLETE" for row in path_rows),
            )
    finally:
        logger.removeHandler(capture)
        logger.setLevel(previous)
    summary = summarize(rows)
    save_json(output / "summary.json", summary)
    return summary, rows


def main():
    """Run against the already loaded CORE (step D; needs an idle slot)."""
    parser = argparse.ArgumentParser(description="ADR-208 prefix cache measurement.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--no-decision",
        action="store_true",
        help="answer-only arm: no decision request before each answer",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    sent, decisions = [], []
    transport = Recording(httpx.AsyncHTTPTransport(), sent, decisions)
    summary, _ = asyncio.run(
        run(
            ProductInference(transport=transport),
            args.output,
            sent=sent,
            decisions=decisions,
            decision=not args.no_decision,
        )
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
