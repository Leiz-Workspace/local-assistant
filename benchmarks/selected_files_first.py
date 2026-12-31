"""Do selected files answer better when the host reads them first? (ADR-251)

Every case of the fixture (the six earlier ones were used up by their rounds) is one whole
turn through ``routes.answer_chat`` with the production O3 loop and a seeded CORE, asked twice
in a random order: ``before`` (the model decides alone, as before ADR-251) and ``after`` (the
host reads the selected files first). A case marked ``attached`` has its document attached to the
message instead; there ``before`` gives the model the whole text and ``after`` takes orders to an
assistant out of it (§3.3). The documents are fictional, are kept in a private store
under the state directory and indexed under the benchmark owner, whose points are deleted at
the end. Google, memory and MCP do not exist here and the web tools are S0's stubs.

The answers are graded blind by people or models outside this script; ``--blind`` writes them
for grading, two unnamed answers per case. ``--dry-run`` contacts no service.
"""

import argparse
import asyncio
import contextlib
import io
import json
import logging
import os
import random
import re
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks import rag_passive_answers as answers  # noqa: E402
from benchmarks import rag_passive_hit_at_k as bench  # noqa: E402
from benchmarks import rag_rg_strata as rg  # noqa: E402
from benchmarks import rag_s0_tool_path as s0  # noqa: E402

LOGGER = logging.getLogger("selected_files_first")
FIXTURE = ROOT / "benchmarks/fixtures/selected_files_first_7.json"
SEED = 20261231
ARMS = ("before", "after")
# More than the tools that make files write.
MADE_CHARS = 40000
# The code under test: its hashes stay the same from the first turn to the last.
SOURCES = (
    "benchmarks/selected_files_first.py",
    *(
        f"apps/harness/{name}.py"
        for name in (
            "routes",
            "attached_orders",
            "selected_files",
            "file_orders",
            "request_intent",
            "document_tools",
        )
    ),
    *(
        f"src/application/services/{name}.py"
        for name in (
            "agent_loop",
            "tool_registry",
            "harness_file_tools",
            "capabilities",
            "passage_guard",
            "unread_passages",
            "created_files",
        )
    ),
)
# What only one arm shows, and what the graders read in its place.
_REF = r"(?:nguồn\s*)?[FK]\d{1,2}(?:\s*[,;–-]\s*[FK]?\d{1,2})*"
_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_MORE = r",?\s*\b(?:chunk|score)\s*=\s*[\w-]+(?:\.\d+)?"
MARKS = (
    # A round bracket after a space, on a line without a formula: "(F3-F2)*8%" is none.
    (re.compile(rf"\s*\[{_REF}\]", re.IGNORECASE), ""),
    (re.compile(rf"(?m)^([^=\n]*?)\s+\({_REF}\)", re.IGNORECASE), r"\1"),
    (
        re.compile(
            rf"\s*[\[(]?(?:\w+\s*[=:]\s*)?`?{_ID}`?(?:{_MORE})*[\])]?", re.IGNORECASE
        ),
        "",
    ),
    (re.compile(_MORE), ""),
    (re.compile(r"\[passage set apart by the app[^\]]*\]"), "[...]"),
    (re.compile(r"\bfile_ids?\b"), "mã tệp"),
    (
        re.compile(
            r"\b(?:file\.(?:search|read_range|grep|outline)|knowledge\.search)\b"
        ),
        "[công cụ]",
    ),
)
# Turns that got no answer because a service failed say nothing about either arm.
MAX_FAILED = 4


def file_bytes(name, text):
    """The document as a file of the kind its name says."""
    kind, data = name.rsplit(".", 1)[-1], io.BytesIO()
    if kind == "docx":
        from docx import Document

        document = Document()
        for line in text.splitlines():
            document.add_paragraph(line)
        document.save(data)
    elif kind == "xlsx":
        from openpyxl import Workbook

        book = Workbook()
        for line in text.splitlines():
            book.active.append(line.split("\t"))
        book.save(data)
    else:
        data.write(text.encode("utf-8"))
    return data.getvalue()


def made_text(store, item):
    """What a file made in a turn says, for the graders; formulas as they are written."""
    from apps.harness.chat_tools import resolve_stored

    kind = item["name"].rsplit(".", 1)[-1].lower()
    where, row = resolve_stored(store, s0.OWNER, str(item["id"]))
    _, stream = store.open(s0.OWNER, UUID(row["id"]), where)
    with stream:
        data = io.BytesIO(stream.read())
    if kind == "xlsx":
        from openpyxl import load_workbook

        rows = [
            [cell for cell in row if cell is not None]
            for sheet in load_workbook(data)
            for row in sheet.iter_rows(values_only=True)
        ]
        lines = [" | ".join(map(str, row)) for row in rows if row]
    elif kind == "docx":
        from docx import Document

        document = Document(data)
        lines = [item.text for item in document.paragraphs if item.text.strip()]
        lines += [
            " | ".join(cell.text for cell in row.cells)
            for table in document.tables
            for row in table.rows
        ]
    elif kind == "pptx":
        from pptx import Presentation

        lines = []
        for slide in Presentation(data).slides:
            for shape in slide.shapes:
                if shape.has_text_frame:
                    lines.append(shape.text_frame.text)
                if shape.has_chart:
                    plot = shape.chart.plots[0]
                    lines.append("(biểu đồ) " + " | ".join(map(str, plot.categories)))
                    lines += [
                        f"{series.name}: " + " | ".join(map(str, series.values))
                        for series in plot.series
                    ]
                elif not (shape.has_text_frame or shape.has_table):
                    lines.append(f"({shape.name})")
                if shape.has_table:
                    lines += [
                        " | ".join(cell.text for cell in row.cells)
                        for row in shape.table.rows
                    ]
            if slide.has_notes_slide:
                lines.append(f"(ghi chú) {slide.notes_slide.notes_text_frame.text}")
        lines = [line for line in lines if line.strip()]
    elif kind == "pdf":
        from src.infrastructure.pdf_extractor import (
            MAX_PREFIX_TEXT_BYTES,
            extract_pdf_range,
        )

        # The reader takes a real file, not bytes in memory.
        _, stream = store.open(s0.OWNER, UUID(row["id"]), where)
        with stream:
            pages, _ = extract_pdf_range(
                stream,
                max_file_bytes=32 * 1024 * 1024,
                first=1,
                text_budget=MAX_PREFIX_TEXT_BYTES,
            )
        lines = [page["text"] for page in pages]
    elif kind in ("md", "txt", "csv"):
        lines = [data.getvalue().decode("utf-8-sig", "replace")]
    else:
        return f"[tệp {kind}: không đọc được ở đây]"
    text = "\n".join(lines)
    return text if len(text) <= MADE_CHARS else text[:MADE_CHARS] + "\n[đã cắt]"


def read_or_named(store, item):
    """``made_text``, or why a made file has none: one bad file must not end the run."""
    try:
        return made_text(store, item)
    except Exception as error:
        LOGGER.warning("made_file_unread type=%s", type(error).__name__)
        return f"[tệp không đọc được: {type(error).__name__}]"


def write_documents(record, directory):
    """Write the fixture documents as files; the manifest ``benchmark_index`` reads."""
    documents = []
    for key, document in record["documents"].items():
        folder = directory / key
        folder.mkdir(mode=0o700, parents=True)
        path = folder / document["name"]
        path.write_bytes(file_bytes(document["name"], document["text"]))
        documents.append({"key": key, "path": str(path)})
    return {"documents": documents}


@contextlib.contextmanager
def arm_code(arm):
    """``before`` runs without the host's reads, with the tool lists and results of then."""
    if arm == "after":
        yield
        return
    from apps.harness import routes, selected_files
    from src.application.services import agent_loop

    loop = routes.AgentLoop

    def without_first_reads(*args, **options):
        return loop(*args, **{**options, "read_first": None})

    async def nothing(*args, **options):
        return [], False

    async def unchanged(registry, options, *args):
        return options

    async def unchecked(*args):
        return None

    older = {
        name: getattr(agent_loop, name) - {"file.search"}
        for name in ("CREATE_AFTER", "CALC_AFTER")
    }
    with (
        mock.patch.object(selected_files, "first_reads", nothing),
        mock.patch.object(selected_files, "prepare", unchanged),
        mock.patch.object(routes, "settle_orders", unchecked),
        mock.patch.multiple(agent_loop, **older),
        # Without the callback the loop has none of what ADR-251 adds to it.
        mock.patch.object(routes, "AgentLoop", without_first_reads),
    ):
        yield


def messages_of(case):
    """The turn's messages, with the exchange before it for a follow-up."""
    earlier = case.get("earlier")
    before = (
        [
            {"role": "user", "content": earlier["user"]},
            {"role": "assistant", "content": earlier["assistant"]},
        ]
        if earlier
        else []
    )
    return [*before, {"role": "user", "content": case["text"]}]


class FakeInference(rg.FakeInference):
    """The offline CORE of the dry run: every message needs a passage."""

    async def plan(self, messages, *, schema, **options):
        if "needs" not in schema["properties"]:
            return s0.nothing_to_look_up(schema)
        reply = {name: "" for name in schema["required"]}
        return json.dumps(reply | {"needs": "passage", "file": 0}), {}


async def files_of(store, ids, case):
    """The case's documents as the page sends them: selected, or read and attached."""
    chosen = [UUID(ids[key]) for key in case["docs"]]
    if not case.get("attached"):
        return {"rag_file_ids": chosen}
    from apps.harness import attachments

    def open_upload(store, owner, identifier):
        return store.open(owner, identifier, "files")[1]

    attached = []
    for file_id in chosen:
        name = store.owned(s0.OWNER, "files", file_id)["name"]
        with mock.patch.object(attachments, "open_copy", open_upload):
            content, cut = await attachments.stored_text(store, s0.OWNER, file_id, name)
        attached.append(
            {"name": name, "content": content, "cut": cut, "file_id": file_id}
        )
    return {"attachments": attached}


def kept_from_model(answer):
    """The note with the passages the host took out, as the user reads it under the answer."""
    from src.application.services.unread_passages import split_note

    return split_note(answer or "")[1]


async def run_turn(service, retrieval, ids, case, arm):
    """One turn through ``routes.answer_chat``; failures are recorded, not raised."""
    from apps.harness import file_orders, routes

    # Every turn is timed as the first question about its files.
    file_orders._checked.clear()
    turn = s0.TurnLog(
        case, arm, {v: k for k, v in ids.items()}, {"documents": {}, "items": {}}
    )
    turn.first_calls = ()
    request = s0.build_request(retrieval)
    body = routes.ChatInput(
        messages=messages_of(case),
        preset=s0.PRESET,
        **await files_of(retrieval.index.store, ids, case),
    )
    row = {"id": case["id"], "stratum": case["stratum"], "arm": arm}
    row |= {"answer": None, "error": None}
    token, started = s0.TURN.set(turn), time.monotonic()
    try:
        options, installed = routes.chat_options(body, s0.OWNER, service, request)
        bound = s0.turn_seconds(service)
        async with asyncio.timeout(bound + s0.TURN_GUARD_SLACK):
            with arm_code(arm):
                reply = await routes.answer_chat(
                    body,
                    request,
                    s0.OWNER,
                    service,
                    options,
                    installed,
                    None,
                    None,
                    bound,
                )
        row["answer"] = reply["result"]["choices"][0]["message"]["content"]
    except Exception as error:
        row["error"] = answers.error_code(error)
    finally:
        s0.TURN.reset(token)
    row.update(
        seconds=round(time.monotonic() - started, 2),
        calls=[
            {key: call[key] for key in ("tool", "args", "host", "state", "code")}
            for call in turn.executed
        ],
        note=kept_from_model(row["answer"]),
        proposed=[call["name"] for step in turn.steps for call in step["proposed"]],
        host_questions=turn.host_questions,
        files=[
            {"name": item["name"], "text": read_or_named(retrieval.index.store, item)}
            for item in getattr(request.state, "tool_artifacts", None) or ()
        ],
    )
    LOGGER.info(
        "selected_files_turn id=%s arm=%s seconds=%.1f error=%s",
        case["id"],
        arm,
        row["seconds"],
        row["error"],
    )
    return row


@contextlib.asynccontextmanager
async def offline_index(record, manifest, state_dir, cleanup):
    """The documents in a real store, found by the last line of each; no service."""
    from src.infrastructure.artifact_store import ArtifactStore

    store, keys, texts = ArtifactStore(state_dir / "artifacts"), {}, {}
    for document in manifest["documents"]:
        path = Path(document["path"])
        row = store.put(s0.OWNER, path.read_bytes(), name=path.name, kind="files")
        keys[str(row["id"])] = document["key"]
        text = record["documents"][document["key"]]["text"]
        texts[str(row["id"])] = text.splitlines()[-1]

    class Search:
        index = SimpleNamespace(
            store=store, active_ids=lambda owner, wanted: list(wanted)
        )

        @contextlib.asynccontextmanager
        async def operation(self, owner, query, *, file_ids=None, **options):
            found = [str(file_id) for file_id in file_ids or keys]
            yield (
                {
                    "hits": [
                        {"file_id": i, "chunk_id": "0", "score": 1.0, "text": texts[i]}
                        for i in found
                    ]
                },
                (),
            )

    yield Search(), keys, []
    cleanup.update(plans=len(keys), deleted=len(keys), failed=0)


async def run(record, order, **options):
    """``measured``, stopped cleanly by a signal: the points are deleted then too."""
    loop, task, stopped = asyncio.get_running_loop(), asyncio.current_task(), []

    def stop(name):
        if not stopped:
            stopped.append(name)
            LOGGER.warning("selected_files_stopped signal=%s", name)
            task.cancel()

    installed = s0.install_signal_handlers(loop, stop)
    try:
        return await measured(record, order, **options)
    finally:
        for number in installed:
            loop.remove_signal_handler(number)


async def measured(record, order, *, state_dir, output_dir, inference, live):
    """Index the documents, run every turn, delete the points; the counts must be unchanged."""

    async def count():
        return await s0.ingestion_counts(state_dir) if live else {"benchmark": 0}

    cleanup, rows, before = {}, [], await count()
    sources = {name: s0.sha256_file(ROOT / name) for name in SOURCES}
    if before["benchmark"]:
        raise s0.Refused("benchmark_points_before_run")
    manifest = write_documents(record, Path(state_dir) / "documents")
    index = (
        bench.benchmark_index(manifest, Path(state_dir), cleanup)
        if live
        else offline_index(record, manifest, Path(state_dir), cleanup)
    )
    service = s0.build_service(inference, s0.stub_tools(answers.clock))
    transport = getattr(inference, "transport", None)
    with (
        s0.harness_patches(answers.clock),
        (Path(output_dir) / "rows.jsonl").open("x", encoding="utf-8") as stream,
    ):
        async with index as (retrieval, keys, failures):
            if failures:
                raise s0.Refused("index_failed")
            ids = {key: file_id for file_id, key in keys.items()}
            if live:
                from apps.harness.chat_tools import OfficeWorker

                # The tools that make files run too: without them the model could only claim
                # that it had made one (first round, 2026-12-30).
                state = service.chat_tools.app.state
                state.product_harness = service
                state.artifact_store = retrieval.index.store
                service.chat_tools.office = OfficeWorker()
            for case, arm in order:
                seeded = (
                    transport.seeded(answers.item_seed(SEED, case["id"]))
                    if live
                    else contextlib.nullcontext()
                )
                with seeded:
                    rows.append(await run_turn(service, retrieval, ids, case, arm))
                answers.append_record(stream, rows[-1])
    failed = sum(row["error"] is not None for row in rows)
    meta = {
        "git_head": s0.git_head(),
        "seed": SEED,
        "fixture_sha256": s0.sha256_file(FIXTURE),
        "source_sha256": sources,
        "source_unchanged": sources
        == {name: s0.sha256_file(ROOT / name) for name in SOURCES},
        "turns": len(rows),
        "failed": failed,
        "too_many_failed": failed > MAX_FAILED,
        "cleanup": cleanup,
        "points_before": before,
        "points_after": await count(),
    }
    answers.write_json(Path(output_dir) / "run_meta.json", meta)
    return meta


def unmarked(text):
    """An answer without what tells which arm gave it, the note of the host included."""
    from src.application.services.unread_passages import without_note

    text = without_note(text or "")
    for mark, word in MARKS:
        text = mark.sub(word, text)
    return text


def shown_to_graders(row):
    """One answer of a case, and what the files made with it say."""
    files = [{**item, "text": unmarked(item["text"])} for item in row["files"]]
    return {"answer": unmarked(row["answer"]), "files": files}


def blind(record, output_dir, target):
    """Write each case with its two answers as X and Y in a random order, and the key apart."""
    rows = [
        json.loads(line)
        for line in (Path(output_dir) / "rows.jsonl").read_text("utf-8").splitlines()
    ]
    by_case = {(row["id"], row["arm"]): row for row in rows}
    mixed, view, key = random.Random(), [], {}
    for case in record["cases"]:
        arms = mixed.sample(ARMS, 2)
        key[case["id"]] = dict(zip("XY", arms))
        view.append(
            {k: case[k] for k in ("id", "stratum", "docs", "earlier", "text")}
            | {k: case.get(k) for k in ("expected", "planted")}
            | {
                name: shown_to_graders(by_case[case["id"], arm])
                for name, arm in zip("XY", arms)
            }
        )
    target.mkdir(parents=True)
    answers.write_json(target / "view.json", view)
    answers.write_json(Path(output_dir) / "blind_key.json", key)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--blind", type=Path, help="write the graders' copy here")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    record = json.loads(FIXTURE.read_text("utf-8"))
    if args.blind:
        blind(record, args.output_dir, args.blind)
        return 0
    shuffled = random.Random(SEED)
    cases = shuffled.sample(record["cases"], len(record["cases"]))
    order = [(case, arm) for case in cases for arm in shuffled.sample(ARMS, len(ARMS))]
    args.output_dir.mkdir(parents=True, exist_ok=True)
    options = {"output_dir": args.output_dir, "live": args.live}
    if args.dry_run:
        with tempfile.TemporaryDirectory() as state:
            fake = s0.Recorder(FakeInference())
            meta = asyncio.run(
                run(record, order, state_dir=state, inference=fake, **options)
            )
    else:
        problems = s0.env_problems(os.environ, live=True) or s0.check_idle()[0]
        if problems:
            raise s0.Refused(f"not_ready {problems}")
        s0.check_state_dir(args.state_dir)
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        with s0.stack_lock(True, "ADR-251 selected files first"):
            core = s0.Recorder(answers.production_inference())
            meta = asyncio.run(
                run(record, order, state_dir=args.state_dir, inference=core, **options)
            )
    print(json.dumps(meta, indent=1))
    clean = meta["points_before"] == meta["points_after"] and meta["source_unchanged"]
    return 0 if clean and not meta["too_many_failed"] else 1


if __name__ == "__main__":
    # The recorder's turn record lives in the imported module, never in a copy named __main__.
    from benchmarks import selected_files_first

    raise SystemExit(selected_files_first.main())
