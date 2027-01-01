"""Measure what the notes on a long file keep of facts that it tells once (ADR-256 §5).

The file is read in parts with the words and the checks of the app; then a summary is written
from the notes. Both are searched for the facts. Requests go to CORE one at a time.

    python -m benchmarks.whole_notes_kept --stop-file LOCK [FILE --fact "112%" --fact "0,9%"]

Without FILE the decisions listed below are joined to one text. ``--no-headings`` takes the marks
of its headings away, for a file that has none.
"""

import argparse
import asyncio
import io
import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from apps.harness import whole_text
from apps.harness.routes import ChatAttachment
from apps.harness.whole_files import NOTES_BYTES, LongFile, Progress, no_scans
from src.application.services.assistant_prompt import data_block
from src.application.services.file_claim_guard import fold
from src.application.services.whole_notes import (
    OVERVIEW,
    Reading,
    checked,
    halves,
    overview_text,
    part_request,
    parts_of,
)

ROOT = Path(__file__).resolve().parents[1]
QUESTION = "Tóm tắt cả tệp này: mỗi chương hoặc mục lớn có kết quả, quyết định gì?"
MOST_BYTES = 10**7
# Chosen before the first run: one decision or result of each text, by its number in docs/ADR.
# "|" stands between other ways to write the same.
DECISIONS = {
    "232": "102 mẫu",
    "234": "5 phút",
    "235": "Wan2.2",
    "243": "mức Fast",
    "246": "thắng 17|17 thắng|17 câu",
    "249": "4,3%",
    "253": "gửi lại",
    "254": "200 trang",
    "255": "4 lượt",
    "257": "120 phút",
}


def units_of(path):
    """(kind, units) of a file, as a turn takes them."""
    kind = path.suffix[1:].lower()
    with path.open("rb") as stream:
        if kind == "pdf":
            slot = asyncio.Semaphore(1)
            work = whole_text.pdf_units(slot, stream, None, float("inf"), MOST_BYTES)
            return kind, asyncio.run(work)[0]
        if kind == "docx":
            return kind, whole_text.office_units(stream, kind, None, MOST_BYTES)[0]
        return "text", whole_text.text_units(stream, MOST_BYTES)[0]


def joined(headings):
    """The decisions as the units of one text."""
    paths = [next((ROOT / "docs/ADR").glob(f"{number}-*.md")) for number in DECISIONS]
    text = "\n\n".join(path.read_text(encoding="utf-8") for path in paths)
    if not headings:
        text = re.sub(r"(?m)^#{1,6} (?:\d+(?:\.\d+)*\.? )?", "", text)
    return "text", whole_text.text_units(io.BytesIO(text.encode()), MOST_BYTES)[0]


class Core:
    """The model server; it is not asked while the stop file exists."""

    def __init__(self, url, stop_file):
        self.url, self.stop_file, self.tokens = url, stop_file, 0

    def ask(self, messages, most, schema=None):
        """(the text of one answer, whether it is whole)."""
        if self.stop_file is not None and self.stop_file.exists():
            sys.exit("LOCKED: another measurement holds CORE")
        body = {
            "messages": messages,
            "max_tokens": most,
            "temperature": 0,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if schema is not None:
            form = {"name": "notes", "strict": True, "schema": schema}
            body["response_format"] = {"type": "json_schema", "json_schema": form}
        request = urllib.request.Request(
            f"{self.url}/v1/chat/completions",
            json.dumps(body).encode(),
            {"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=240) as reply:
            answer = json.load(reply)
        self.tokens += answer["usage"]["completion_tokens"]
        choice = answer["choices"][0]
        return choice["message"]["content"], choice["finish_reason"] == "stop"


def read(core, name, parts, reading):
    """(the notes of all parts, how many notes the checks dropped, how many parts gave none)."""
    waiting, notes, dropped, failed = list(parts), [], 0, 0
    while waiting:
        part = waiting.pop(0)
        messages, schema, most = part_request(name, part, reading)
        raw, whole = core.ask(messages, most, schema)
        if not whole and (pieces := halves(part, reading)):
            waiting[:0] = pieces
            continue
        try:
            kept, less = checked(part, reading, json.loads(raw))
        except ValueError:
            failed += 1
            continue
        notes.append(kept)
        dropped += less
    return notes, dropped, failed


def told(text, facts):
    """The facts a text does not have, after how many it has."""
    text = fold(text)
    missing = [
        fact
        for fact in facts
        if not any(
            re.search(rf"(?<!\d){re.escape(fold(words))}", text)
            for words in fact.split("|")
        )
    ]
    return f"{len(facts) - len(missing)}/{len(facts)} missing={missing}"


def main():
    """Read one file, write its summary and print what both hold."""
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("file", nargs="?", type=Path)
    parser.add_argument("--fact", action="append", default=[])
    parser.add_argument("--no-headings", action="store_true")
    parser.add_argument("--url", default="http://127.0.0.1:8080")
    parser.add_argument("--stop-file", type=Path)
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    if options.file:
        name, facts = options.file.name, options.fact
        kind, units = units_of(options.file)
    else:
        name, facts = "quyet-dinh.md", list(DECISIONS.values())
        kind, units = joined(not options.no_headings)
    reading, core = Reading(OVERVIEW), Core(options.url, options.stop_file)
    parts, started = parts_of(units, reading), time.monotonic()
    notes, dropped, failed = read(core, name, parts, reading)
    seconds = time.monotonic() - started
    sent = ChatAttachment(name=name, content="x", cut=True)
    file = LongFile(
        SimpleNamespace(name=name, file_id=None), "0", no_scans(kind), [], sent
    )
    file.take(units, True)
    if kind == "pdf":
        file.saved.record.update(total=units[-1].number, surveyed=units[-1].number)
    row = Progress(file, parts, {}, used=dict(enumerate(notes)))
    intro, (word, names) = row.intro(OVERVIEW), row.places()
    shown = f"{intro}\n{overview_text(notes, word, NOTES_BYTES - len(intro.encode()), names)}"
    question = f"{data_block('attachment', f'{name}\n{shown}')}\n\n{QUESTION}"
    summary, _ = core.ask([{"role": "user", "content": question}], 3072)
    points = sum(len(part["notes"]) for part in notes)
    print(
        f"{name}: parts={len(parts)} sections={sum(len(p.sections) for p in parts)} "
        f"notes={points} dropped={dropped} failed={failed} tokens={core.tokens} "
        f"read_s={seconds:.0f} shown_bytes={len(shown.encode())}\n"
        f"  notes   {told(json.dumps(notes, ensure_ascii=False), facts)}\n"
        f"  shown   {told(shown, facts)}\n  summary {told(summary, facts)}",
        flush=True,
    )
    if options.output:
        kept = {"notes": notes, "shown": shown, "summary": summary}
        options.output.write_text(json.dumps(kept, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
