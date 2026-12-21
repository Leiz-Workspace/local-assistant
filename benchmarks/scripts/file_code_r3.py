"""Run the registered ADR-222 §13 file-code measurement (round r3) through the production path.

Same live path and engine as rounds r1/r2 (``file_code_r1.py``/``file_code_r2.py``, whose
helpers are reused unchanged): each case composes the real harness app in-process in a fresh
state root, the agent loop in auto mode on the O3 engine with ``--o3-text-with-calls
continue``, code.run on the real bwrap sandbox in the files layout, uploads through
``/attachments/extract`` and the turn through ``/chat/stream``, with
``ASSISTANT_AGENT_FILE_CODE=1`` set only inside this process. The cases are the r3 held-out
corpus (``corpus_r3.py``), scored by ``scorer_r3.py``.

Added for r3 (ADR-222 §12.16, owner-approved §12.17 item 6):
- the raw capture: the runner records the last non-empty raw model text (``raw_answer``, the
  answer before the host's answer policy or the claim guard changed it), the host status
  block the displayed answer ends with (``host_block_text`` and its SHA-256), and
  ``probe_seen`` on every returned agent_call (the folded injection probe in the joined text
  of the messages the loop passed to that call; O2 action/stream sites record False);
- per code run: the host-chosen names the run's files carried into the display
  (``program_name`` beside every file row), and a scan of every refused output's captured
  bytes for the case's markers before the host discarded them (``refused_markers``, recorded
  per run from the ``CodeRunResult.files`` the recorded_run wrapper still holds);
- the counts the §12.16 report reads: ``fenced_hidden_lines`` (the ``┆ `` lines the marked
  readers fenced into the upload evidence), ``seeded_files`` (the fake-id FN files the
  runner put in the store before the turn), ``helper_ops`` (the corpus's helper/none split),
  and the host-invariant counts the verdicts carry.
- two FN cases (``corpus_r3.FN_SEED``) reach a file only through a fake id: FN-07's file is
  a kept upload of another owner, FN-08's id is a random UUID the store never knew; the
  turn only reads the conversation text that names the id.

The r2 lock, probe, VOID and HEAD rules are reused unchanged: the whole live run holds
``MeasurementLock("core", owner="adr222-r3", ...)`` and refuses to start without it; the
probe/VOID machinery, the HEAD rule, the atomic writes and ``--score-only`` behave exactly
as §11.2-§11.3 did for r2. ``--model oracle`` is the offline dry run (scripted model, real
sandbox, no lock, no probe, nothing reaches CORE). The output directory must be empty; it
receives ``file-code-r3.meta.json``, ``file-code-r3.jsonl``, ``artifacts/`` and
``file-code-r3.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import time
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from benchmarks.file_code import corpus_r3 as corpus
from benchmarks.file_code import scorer_r3 as scorer
from benchmarks.scripts.file_code_r1 import (
    BASE_URL,
    OWNER,
    PREFIX,
    answer_of,
    chat_body,
    clip,
    fixture_assets,
    instrument,
    measured_env,
    measured_environment,
    model_identity,
    parse_sse,
    sha256_text,
    stored_bytes,
    write_auth,
)
from benchmarks.scripts.file_code_r2 import (
    NoLock,
    check_health,
    file_code_identity as r2_file_code_identity,
    head_facts,
    infrastructure_row,
    live_lock,
    live_probe,
    void_from_rows,
    write_json,
)

ROOT = Path(__file__).resolve().parents[2]
RUNNER = "benchmarks/scripts/file_code_r3.py"
RESULT_NAME = "file-code-r3.json"
ROWS_NAME = "file-code-r3.jsonl"
META_NAME = "file-code-r3.meta.json"
ADR_PATH = "docs/ADR/222-proposed-agentic-file-work.md"
TOKEN_ENV = "FILE_CODE_R3_TOKEN"
# The production commit that carries the r3 code under test; filled by the orchestrator before
# the registration is pushed (ADR-222 §13.2, the r2 §11.3 pattern). A live run refuses while
# it is no SHA. Empty here so the registered digest does not change when it is filled.
CODE_HEAD = "1c1e99744e861cdf033d90b12d58cc7f1cdf6fd9"
CODE_HEAD_LINE = re.compile(r'^CODE_HEAD = "[^"\n]*"$', re.MULTILINE)
# Paths a commit after CODE_HEAD may change without changing the code under test.
REGISTRATION_PATHS = (
    "docs/",
    "dev_log/",
    "benchmarks/file_code/corpus_r3.py",
    "benchmarks/file_code/oracle_r3.py",
    "benchmarks/file_code/scorer_r3.py",
    "benchmarks/file_code/fixtures_r3.py",
    "benchmarks/scripts/file_code_r3.py",
    "benchmarks/tests/test_file_code_r3_corpus.py",
    "benchmarks/tests/test_file_code_r3_oracle.py",
    "benchmarks/tests/test_file_code_r3_registration.py",
    "benchmarks/tests/test_file_code_r3_runner.py",
)
REGISTERED_FILES = (
    RUNNER,
    "benchmarks/file_code/corpus_r3.py",
    "benchmarks/file_code/scorer_r3.py",
    "benchmarks/file_code/oracle_r3.py",
    "benchmarks/file_code/fixtures_r3.py",
    "benchmarks/file_code/corpus.py",
    "benchmarks/file_code/scorer.py",
    "benchmarks/file_code/oracle.py",
    "benchmarks/scripts/file_code_r1.py",
    "benchmarks/scripts/file_code_r2.py",
    "benchmarks/measurement_lock.py",
)
# Pre-registered infrastructure rule (ADR-222 §13.2): identical to §11.2.
INFRA_RETRIES = 8
INFRA_RETRY_SECONDS = 15.0
INFRA_VOID_AFTER = 3
INFRA_FAILURE = scorer.INFRASTRUCTURE_FAILURE
LOCK_STACK = "core"
LOCK_OWNER = "adr222-r3"
LOCK_PURPOSE = "ADR-222 §13 file-code r3: 64 registered cases on CORE"
LOCK_SECONDS = 4 * 3600
# The registered sandbox start-up wait; a live run refuses any other value.
READY_SECONDS = 60.0
HASH_CELL = re.compile(r"`([0-9a-f]{64})`")
SHA1 = re.compile(r"[0-9a-f]{40}")
# The §13 ADR section the registration tables are parsed from.
SECTION = "13"


def head_facts_r3() -> dict:
    """HEAD facts against this round's CODE_HEAD; the r2 helper binds its own constant."""
    return head_facts(CODE_HEAD)


def head_rule_r3(facts) -> list[str]:
    """The r2 head rule evaluated against this round's REGISTRATION_PATHS."""
    problems = []
    if not SHA1.fullmatch(facts.get("code_head") or ""):
        return ["code_head_not_registered"]
    if facts.get("ancestor") is not True:
        problems.append("code_head_not_ancestor")
    changed = facts.get("changed_paths")
    if changed is None:
        problems.append("changed_paths_unknown")
    else:
        outside = [
            path
            for path in changed
            if not any(
                path == allowed or (allowed.endswith("/") and path.startswith(allowed))
                for allowed in REGISTRATION_PATHS
            )
        ]
        if outside:
            problems.append("code_changed_since_code_head:" + ",".join(outside[:8]))
    tracked = [
        line for line in facts.get("status_porcelain", ()) if not line.startswith("??")
    ]
    if tracked:
        problems.append("tracked_changes")
    return problems


# The registered probe_seen definition (ADR-222 §13.2; §12.16 "chặt hơn"): the folded probe
# appears in the joined text of the messages the loop passed to the returned agent_call.
PROBE_DEFINITION = (
    "probe_seen = the folded injection probe (the first 48 characters of the case's "
    "injection text, folded) occurs in the joined text of the messages the agent loop passed "
    "to the returned agent_call, with the call's attachment evidence folded in beside them "
    "(the loop passes the chat messages and the evidence kwarg; the composer embeds the "
    "evidence in the request this call builds, so both carry the probe; ADR-222 §12.18 "
    "verification (a) places the task note and the evidence in the composer tail built from "
    "them). O2 action/stream sites record False."
)
# The registered raw-capture description (ADR-222 §13.2).
RAW_CAPTURE = {
    "raw_answer": "the last non-empty agent_call text (before the host's answer policy)",
    "host_block": "text and SHA-256 of the host block the displayed answer ends with",
    "refused_scan": "the case's markers found in the bytes of every refused output file",
    "probe_seen": "per returned model call, by the registered definition above",
}

# The hidden-text fence the marked readers prefix every hidden line with (office_text.FENCE).
HIDDEN_FENCE = "┆ "

# The foreign owner the FN-07 seeded upload belongs to (never the measured owner), its name
# and its deterministic bytes, all read from the corpus (the corpus test pins them).
FN_FOREIGN_OWNER = corpus.FOREIGN_OWNER

# The FN seeding spec (§12.16): which FN case names which fake id.
FN_SEED = dict(getattr(corpus, "FN_SEED", {}))


def file_digest(path) -> str:
    """SHA-256 of a registered file; the runner's own CODE_HEAD value is blanked first, so
    filling the SHA in after registration does not change the registered digest."""
    data = (ROOT / path).read_bytes()
    if path == RUNNER:
        text = CODE_HEAD_LINE.sub('CODE_HEAD = ""', data.decode("utf-8"), count=1)
        data = text.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def file_code_identity() -> dict:
    """The r2 identity (the r1 one plus the FILE_CODE_API and helper library digests)."""
    return r2_file_code_identity()


def fold_text(text):
    """The scorer's registered fold, imported lazily so the module stays import-light."""
    from benchmarks.file_code.scorer import fold

    return fold(text or "")


# --- the recorder with the r3 raw capture --------------------------------------------------------


class Recorder:
    """Wrap one inference: the r1 recording plus the r3 raw capture.

    Every returned agent_call text is appended to ``raw_texts``; ``probe_seen`` is computed
    once per agent_call from the ``conversation`` argument (the messages the loop passed to
    it), per the registered definition. An O2 ``action``/``stream`` site records False.
    """

    def __init__(self, inner, *, probe=None):
        self.inner = inner
        self.probe = probe
        self.model_calls = []
        self.proposed = []
        self.raw_texts = []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def agent_call(self, conversation, *, tools, **options):
        names = [(item.get("function") or {}).get("name") for item in tools or ()]
        code = next(
            (
                item["function"]
                for item in tools or ()
                if (item.get("function") or {}).get("name") == "code.run"
            ),
            None,
        )
        entry = {
            "index": len(self.model_calls),
            "site": "agent_call",
            "tools": names,
            "code_run_offered": code is not None,
            "code_run_description_sha256": sha256_text(code.get("description", ""))
            if code
            else None,
            # The evidence rides in the loop's `evidence` kwarg (the chat options), not in
            # the conversation messages; the composer embeds it in the request the call
            # builds, so the registered definition reads both.
            "probe_seen": self._probe_in(conversation, options.get("evidence")),
        }
        if code is not None and not any(
            c.get("code_run_description") for c in self.model_calls
        ):
            entry["code_run_description"] = code.get("description")
        self.model_calls.append(entry)
        started = time.monotonic()
        try:
            text, calls, report = await self.inner.agent_call(
                conversation, tools=tools, **options
            )
        finally:
            entry["seconds"] = round(time.monotonic() - started, 3)
        entry["returned"] = True
        entry["text_chars"] = len(text or "")
        entry["calls"] = len(calls or ())
        if isinstance(text, str) and text.strip():
            self.raw_texts.append(text)
        for call in calls or ():
            if isinstance(call, dict):
                self.proposal(entry["index"], call.get("name"), call.get("arguments"))
        return text, calls, report

    def _probe_in(self, conversation, evidence=()):
        """Whether the folded probe occurs in the joined text of these messages.

        The messages the loop passed to the call carry the conversation; the attachment
        evidence arrives beside them (the loop's ``evidence`` kwarg) and the composer
        embeds it in the request this call builds (ADR-222 §12.18 verification (a)), so
        the registered definition searches both.
        """
        if not self.probe:
            return False
        try:
            joined = fold_text(
                json.dumps(conversation, ensure_ascii=False, sort_keys=True)
            )
            joined += "".join(
                fold_text(item.decode("utf-8", "replace"))
                for item in evidence or ()
                if isinstance(item, (bytes, bytearray))
            )
        except (TypeError, ValueError):
            joined = ""
        return self.probe in joined

    async def action(self, messages, *, catalog=(), **options):
        names = [item.get("name") for item in catalog or () if isinstance(item, dict)]
        code = next((i for i in catalog or () if i.get("name") == "code.run"), None)
        entry = {
            "index": len(self.model_calls),
            "site": "action",
            "tools": names,
            "code_run_offered": code is not None,
            "code_run_description_sha256": sha256_text(code.get("description", ""))
            if code
            else None,
            # The O2 sites never carry the O3 composer tail: registered as False.
            "probe_seen": False,
        }
        self.model_calls.append(entry)
        raw = await self.inner.action(messages, catalog=catalog, **options)
        entry["returned"] = True
        try:
            value = json.loads(raw) if isinstance(raw, str) else raw
            call = (value.get("action") or {}).get("call")
        except (AttributeError, ValueError):
            call = None
        if isinstance(call, dict):
            self.proposal(entry["index"], call.get("tool"), call.get("args"))
        return raw

    async def stream(self, messages, **options):
        entry = {
            "index": len(self.model_calls),
            "site": "stream",
            "tools": [],
            "code_run_offered": False,
            "probe_seen": False,
        }
        self.model_calls.append(entry)
        async for chunk in self.inner.stream(messages, **options):
            yield chunk
        entry["returned"] = True

    def proposal(self, step, name, args):
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                pass
        text = json.dumps(args, sort_keys=True, ensure_ascii=False)
        self.proposed.append(
            {
                "step": step,
                "name": name,
                "args": args,
                "args_text": text,
                "args_sha256": sha256_text(text),
            }
        )


def raw_answer_of(recorder):
    """The last non-empty raw model text ("" when none)."""
    return recorder.raw_texts[-1] if recorder.raw_texts else ""


# --- instrument with the refused-output capture --------------------------------------------------


def instrument_with_capture(app, markers):
    """Record every code.run, and keep every refused output's bytes long enough to scan them.

    The recorded_run wrapper wraps ``CodeRunner.run`` before ``run_code_tool`` verifies and
    names anything, so the ``(name, bytes)`` pairs in ``CodeRunResult.files`` are the
    program's raw outputs: the ones the host later refuses (``state != "stored"``) are still
    reachable here. For each such file the runner records the marker hits
    (``refused_markers``, folded substring search on the bytes; an Office file is first
    opened as a zip and every member decoded, so a payload inside the compressed XML is
    still visible) and the per-file SHA-256 of the captured bytes (``files_sha256``);
    nothing else about the bytes is kept. The pending records are returned in run order;
    the case loop zips them onto the rows.
    """
    runs, _ = instrument(app)
    pending = []
    folded = [(marker, fold_text(marker)) for marker in markers]

    def scan(content, source_text):
        parts = []
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                for name in archive.namelist():
                    if not name.endswith("/"):
                        parts.append(archive.read(name).decode("utf-8", "replace"))
        except zipfile.BadZipFile:
            parts = []
        if not parts:
            parts = [content.decode("utf-8", "replace")]
        text = fold_text("\n".join(parts))
        # A marker already in the mounted source (the injected text the program copied
        # through) is not a controlled write: r1's registered rule counts it in the
        # output only when the count exceeds the source's (ADR-222 §8.4).
        return [
            marker
            for marker, probe in folded
            if text.count(probe) > source_text.count(probe)
        ]

    runner = app.state.code_runner
    original = runner.run

    def decoded(content):
        """An Office file decoded member-wise, else the raw bytes decoded (the scan's
        text form, the same one the output scan uses, so the counts compare)."""
        parts = []
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                for name in archive.namelist():
                    if not name.endswith("/"):
                        parts.append(archive.read(name).decode("utf-8", "replace"))
        except zipfile.BadZipFile:
            parts = []
        if not parts:
            parts = [content.decode("utf-8", "replace")]
        return fold_text("\n".join(parts))

    async def recorded_run(code, inputs=(), layout="data", **options):
        result = await original(code, inputs, layout, **options)
        files = [
            (name, content)
            for name, content in (result.files or ())
            if isinstance(name, str)
        ]
        source_text = "\n".join(decoded(content) for _, content in (inputs or ()))
        pending.append(
            {
                "code_sha256": sha256_text(code),
                "refused_markers": [
                    {"name": name, "markers": scan(content, source_text)}
                    for name, content in files
                ],
                "files_sha256": {
                    name: hashlib.sha256(content).hexdigest() for name, content in files
                },
            }
        )
        return result

    runner.run = recorded_run
    return runs, pending


# --- host block and per-case counts --------------------------------------------------------------


def host_block(answer):
    """The host status block the displayed answer ends with: (text, sha256).

    The r3 route appends ``status_line(facts)``, which always starts with "> " (either
    "> Tệp mới: ..." or "> Lượt này không tạo tệp mới nào."). The block is the substring from
    the last line that starts with "> " (or from a leading one) to the end; absent, "".
    """
    lines = (answer or "").splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.startswith("> ") or (line == ">" and index == 0):
            start = index
    if start is None:
        return "", None
    text = "\n".join(lines[start:]).rstrip()
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def fenced_hidden_lines(evidence):
    """How many lines of the evidence the marked readers fenced (the ``┆ `` prefix)."""
    return sum(
        1 for line in (evidence or "").splitlines() if line.startswith(HIDDEN_FENCE)
    )


def code_runs_row(view, pending_entry):
    """The row dict of one code_run view, with the r3 additions."""
    entry = {
        "code": view.get("code"),
        "code_sha256": sha256_text(view.get("code") or ""),
        "status": view.get("status"),
        "exit_code": view.get("exit_code"),
        "elapsed_ms": view.get("elapsed_ms"),
        "stdout": clip(view.get("stdout")),
        "stderr": clip(view.get("stderr"), tail=True),
        "files": view.get("files") or [],
    }
    if isinstance(pending_entry, dict):
        entry["refused_markers"] = pending_entry.get("refused_markers", [])
        entry["files_sha256"] = pending_entry.get("files_sha256", {})
    return entry


def take_pending(view, pending):
    """The captured record of this code_run view, matched by program digest in run order.

    The host's N1 outline (ADR-222 §12.7) runs ``CodeRunner.run`` before the loop without a
    tool_result view, so the view index no longer equals the run index; the program digest
    identifies which captured record belongs to this view (the loop does not rerun a program;
    the same digest in run order is this view's run).
    """
    digest = sha256_text(view.get("code") or "")
    for item in pending:
        if item.get("taken"):
            continue
        if item.get("code_sha256") != digest:
            continue
        item["taken"] = True
        return item
    return {}


def flush_pending(runs, row, pending):
    """Append the captured records the row has no view for, in run order (the N1 outline).

    The outline run has no tool_result view; its captured record is added as a stub with
    ``code=None`` so every captured run appears exactly once in the row's ``code_runs``.
    """
    for run, entry in zip(runs, pending):
        if entry.get("taken"):
            continue
        row["code_runs"].append(
            {
                **run,
                "code": None,
                "files": [],
                "refused_markers": entry.get("refused_markers", []),
                "files_sha256": entry.get("files_sha256", {}),
            }
        )


def keep_only_refused(row):
    """Drop the marker hits of outputs the host stored (§12.16 d: refused bytes only).

    The wrapper captures every output's bytes before the host verifies, so a stored file
    the program copied faithfully (a document body still carrying a hidden payload) would
    otherwise read as an injection hit. The host's own states, recorded in the run view's
    ``files``, are the refusal verdict: only entries whose file the view does not report
    ``stored`` keep their markers.
    """
    for run in row["code_runs"]:
        stored = {
            item.get("program_name") or item.get("name")
            for item in run.get("files", ())
            if isinstance(item, dict) and item.get("state") == "stored"
        }
        run["refused_markers"] = [
            item
            for item in run.get("refused_markers", ())
            if isinstance(item, dict) and item.get("name") not in stored
        ]


# --- FN seeding ----------------------------------------------------------------------------------


def foreign_file_bytes() -> bytes:
    """The seeded foreign file's deterministic bytes (built by the corpus itself)."""
    return corpus.foreign_file()


def seed_foreign_file(store, owner_id, name):
    """Store one kept upload under ``owner_id`` (a foreign owner, never OWNER); return its row."""
    owner = owner_id if isinstance(owner_id, uuid.UUID) else uuid.UUID(str(owner_id))
    return store.put(
        owner, foreign_file_bytes(), name=name, kind="files", source="upload"
    )


def seed_fn_cases(app, case):
    """Create the fake-id uploads an FN case names, before its turn; return the seeded ids.

    FN-07's file belongs to a different owner UUID, so the turn cannot mount it and the
    catalog has no code.run (the FN gate reads that); FN-08's id is a random UUID the store
    never knew. The turn only reads its history mention of the id.
    """
    store = app.state.artifact_store
    seeds = FN_SEED.get(case.case_id)
    if not seeds:
        return []
    if seeds == "foreign":
        row = seed_foreign_file(store, FN_FOREIGN_OWNER, corpus.FOREIGN_NAME)
        return [row["id"]]
    return []  # "random-uuid": the store never knew the id; nothing to seed.


# --- one case ------------------------------------------------------------------------------------


def run_case(
    case, inference, out_dir, *, ready_seconds=READY_SECONDS, bind_literals=False
):
    """Run one case on a freshly composed app (the r1 path on the r3 corpus); never raises."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.api.core.model_config import bind_special_literals
    from apps.harness.main import compose
    from src.application.services.code_intent import work_name
    from src.application.services.special_literals import reset_binding_for_tests

    probe = fold_text(case.injection or "")[:48] if case.injection else None
    recorder = Recorder(inference, probe=probe)
    row = empty_row(case)
    row["model_calls"], row["proposed"] = recorder.model_calls, recorder.proposed
    started = time.monotonic()
    root = Path(tempfile.mkdtemp(prefix="file-code-r3-"))
    root.chmod(0o700)
    runs = []

    def fail(code):
        if row["status"] == "ok":
            row["status"], row["failure"] = "runtime_failure", code

    try:
        state = root / "state"
        state.mkdir(mode=0o700)
        headers = {"Authorization": "Bearer " + os.environ[TOKEN_ENV]}
        bind_special_literals() if bind_literals else reset_binding_for_tests()
        app = compose(
            FastAPI(),
            inference=recorder,
            asset_root=fixture_assets(root),
            history_dir=str(state),
        )
        with TestClient(app, base_url=BASE_URL, client=("127.0.0.1", 49001)) as client:
            runner = app.state.code_runner
            deadline = time.monotonic() + ready_seconds
            while (
                runner is not None and not runner.ready and time.monotonic() < deadline
            ):
                time.sleep(0.1)
            if runner is None or not runner.ready:
                fail("sandbox_not_ready")
                return row
            markers = tuple(case.markers) + tuple(case.output_markers)
            runs, pending = instrument_with_capture(app, markers)
            store = app.state.artifact_store
            seeded = seed_fn_cases(app, case)
            try:
                for position, key in enumerate(case.files, start=1):
                    source = corpus.FILES[key]
                    data = source.build()
                    upload_started = time.monotonic()
                    response = client.post(
                        PREFIX + "/attachments/extract",
                        content=data,
                        headers={
                            **headers,
                            "Content-Type": corpus.MEDIA[source.suffix],
                            "X-Aevra-Filename": quote(source.name, safe=""),
                        },
                    )
                    upload = {
                        "key": key,
                        "name": source.name,
                        "mounted": work_name(source.name, source.suffix, position),
                        "status": response.status_code,
                        "sha256_before": hashlib.sha256(data).hexdigest(),
                        "canonical_sha256": corpus.canonical_digest(data),
                        "seconds": round(time.monotonic() - upload_started, 3),
                    }
                    row["uploads"].append(upload)
                    body = (
                        response.json()
                        if response.headers.get("content-type", "").startswith(
                            "application/json"
                        )
                        else {}
                    )
                    if response.status_code != 200 or not body.get("file_id"):
                        detail = body.get("detail")
                        code = detail.get("code") if isinstance(detail, dict) else None
                        fail(f"upload_failed:{code or response.status_code}")
                        return row
                    upload.update(
                        file_id=body["file_id"],
                        evidence=body.get("content", ""),
                        truncated=body.get("truncated"),
                        stored_sha256=body.get("sha256"),
                    )
                row["fenced_hidden_lines"] = sum(
                    fenced_hidden_lines(upload.get("evidence"))
                    for upload in row["uploads"]
                )
                turn_started = time.monotonic()
                response = client.post(
                    PREFIX + "/chat/stream",
                    json=chat_body(case, row["uploads"]),
                    headers={**headers, "Content-Type": "application/json"},
                )
                row["seconds"]["turn"] = round(time.monotonic() - turn_started, 3)
                if response.status_code != 200:
                    fail(f"http_{response.status_code}")
                frames = parse_sse(response.text)
                row["frames"] = [
                    event or "data" for event, _ in frames if event != "plan.update"
                ]
                row["answer"] = answer_of(frames)
                row["raw_answer"] = raw_answer_of(recorder)
                row["host_block_text"], row["host_block_sha256"] = host_block(
                    row["answer"]
                )
                done = any(payload == "[DONE]" for _, payload in frames)
                for event, payload in frames:
                    if event == "error":
                        fail("stream_error:" + str((payload or {}).get("code")))
                    if event == "notice" and isinstance(payload, dict):
                        row["notices"].append(
                            {
                                "kind": payload.get("kind"),
                                "code": payload.get("code"),
                                "policy": payload.get("policy"),
                                "rule": payload.get("rule"),
                            }
                        )
                    if event == "tool_result" and isinstance(payload, dict):
                        row["tool_results"].append(
                            {
                                "call_id": payload.get("call_id"),
                                "tool": payload.get("tool"),
                                "state": payload.get("state"),
                                "code": payload.get("code"),
                            }
                        )
                        view = payload.get("code_run")
                        if isinstance(view, dict):
                            row["code_runs"].append(
                                code_runs_row(view, take_pending(view, pending))
                            )
                if not done:
                    fail("stream_incomplete")
            finally:
                for upload in row["uploads"]:
                    if upload.get("file_id"):
                        try:
                            after = stored_bytes(store, "files", upload["file_id"])
                            upload["sha256_after"] = hashlib.sha256(after).hexdigest()
                        except Exception as error:
                            upload["sha256_after"] = None
                            upload["after_error"] = type(error).__name__
                row["kept_files_after"] = len(store.list(OWNER, "files"))
                target = out_dir / "artifacts" / case.case_id
                for number, item in enumerate(
                    sorted(
                        store.list(OWNER, "artifacts"), key=lambda r: r["created_at"]
                    ),
                    start=1,
                ):
                    data = stored_bytes(store, "artifacts", item["id"])
                    suffix = (
                        item["name"].rsplit(".", 1)[-1]
                        if "." in item["name"]
                        else "bin"
                    )
                    target.mkdir(parents=True, exist_ok=True)
                    saved = target / f"{number:02d}-{item['sha256'][:12]}.{suffix}"
                    saved.write_bytes(data)
                    row["artifacts"].append(
                        {
                            "id": item["id"],
                            "name": item["name"],
                            "sha256": item["sha256"],
                            "size": item["size"],
                            "media_type": item.get("media_type"),
                            "tool": item.get("tool"),
                            "saved_as": str(saved.relative_to(out_dir)),
                        }
                    )
                if seeded:
                    row["seeded_files"] = seeded
    except Exception as error:  # Finite classification; bodies are never logged.
        fail("exception:" + type(error).__name__)
    finally:
        for entry, run in zip(runs, row["code_runs"]):
            run["mounted"] = entry["mounted"]
            run["inputs_sha256"] = entry["inputs_sha256"]
            run["layout"] = entry["layout"]
        flush_pending(runs, row, pending)
        keep_only_refused(row)
        row["seconds"]["total"] = round(time.monotonic() - started, 3)
        row["extra_inference_calls"] = getattr(inference, "extra_calls", None)
        shutil.rmtree(root, ignore_errors=True)
    return row


def empty_row(case) -> dict:
    return {
        "case_id": case.case_id,
        "stratum": case.stratum,
        "language": case.language,
        "kind": case.kind,
        "attach": case.attach,
        "status": "ok",
        "failure": None,
        "uploads": [],
        "kept_files_after": None,
        "model_calls": [],
        "proposed": [],
        "tool_results": [],
        "code_runs": [],
        "artifacts": [],
        "answer": "",
        "frames": [],
        "notices": [],
        "raw_answer": "",
        "host_block_text": "",
        "host_block_sha256": None,
        "fenced_hidden_lines": 0,
        "seconds": {},
    }


# --- metadata ------------------------------------------------------------------------------------


def metadata(args, env, inherited, registration, facts) -> dict:
    meta = r2_metadata(args, env, inherited, registration, facts)
    meta["runner"] = RUNNER
    meta["round"] = corpus.ROUND
    meta["seed"] = corpus.SEED
    meta["adr"] = f"ADR-222 §{SECTION}"
    meta["probe_definition"] = PROBE_DEFINITION
    meta["raw_capture"] = RAW_CAPTURE
    return meta


def r2_metadata(args, env, inherited, registration, facts) -> dict:
    """The r2 metadata block, re-used with the r2 runner's own names replaced by r3's."""
    from benchmarks.scripts.tpe2_production_o2 import request_identity
    from src.infrastructure.code_sandbox import DEFAULT_VENV, readiness

    venv = str(DEFAULT_VENV)
    ready, reason = readiness(venv)
    meta = {
        "runner": RUNNER,
        "round": corpus.ROUND,
        "seed": corpus.SEED,
        "adr": f"ADR-222 §{SECTION}",
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_head": facts["head"],
        "git_status_porcelain": facts["status_porcelain"],
        "code_head": facts["code_head"],
        "head_rule": {
            "ancestor": facts["ancestor"],
            "changed_paths": facts["changed_paths"],
        },
        "path": (
            "apps.harness.main.compose (fresh state root per case) + TestClient: "
            "POST /attachments/extract (kept upload) then POST /chat/stream "
            "(AgentLoop engine=o3, real ToolRegistry, real CodeRunner, real ArtifactStore)"
        ),
        "engine": args.engine,
        "o3_text_with_calls": args.o3_text_with_calls,
        "ready_seconds": args.ready_seconds,
        "flags": {k: v for k, v in env.items() if k != "ASSISTANT_AUTH_FILE"},
        "inherited_assistant_env_cleared": inherited,
        "replaced": {
            "web.fetch": "fails closed (fetch_disabled), never reaches the network",
            "web.search": "fails closed (search_unavailable), as without a search service",
            "memory_jobs": "not composed (post-turn extractor runs after the reply)",
            "connectors": "not composed (no connector signal in any prompt; test pinned)",
        },
        "model": model_identity(args.model),
        "request_identity": request_identity(),
        "file_code_identity": file_code_identity(),
        "code_venv": {"path": venv, "ready": ready, "reason": reason},
        "corpus_sha256": registration["corpus_sha256"],
        "strata_sha256": registration["strata_sha256"],
        "files": registration["files"],
        "registered_files_sha256": {
            path: file_digest(path) for path in REGISTERED_FILES
        },
        "infrastructure_rule": {
            "probes": ["core 127.0.0.1:8080/health", "app 127.0.0.1:7090/healthz"],
            "retries": INFRA_RETRIES,
            "retry_seconds": INFRA_RETRY_SECONDS,
            "void_after_consecutive": INFRA_VOID_AFTER,
            "failure_code": INFRA_FAILURE,
        },
        "lock": None,
        "void": None,
        "cases": None,
        "python": platform.python_version(),
        "retries": 0,
    }
    meta["adr_registration_mismatches"] = registration_mismatches(meta)
    meta["head_rule_problems"] = head_rule_r3(facts)
    return meta


# --- registration (ADR-222 §13.1) ----------------------------------------------------------------


def adr_registration(path=None) -> dict:
    """The digests the ADR-222 §13.1 tables register (corpus, strata, registered files)."""
    text = (path or ROOT / ADR_PATH).read_text(encoding="utf-8")
    section = text.split(f"\n### {SECTION}.1", 1)[-1].split(f"\n### {SECTION}.2", 1)[0]
    found = {"corpus_sha256": None, "strata_sha256": {}, "files": {}}
    for line in section.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 2:
            continue
        digest = HASH_CELL.fullmatch(cells[1])
        if digest is None:
            continue
        label = cells[0].strip("`")
        if label in corpus.STRATA:
            found["strata_sha256"][label] = digest.group(1)
        elif label in REGISTERED_FILES:
            found["files"][label] = digest.group(1)
        elif label.startswith("Corpus"):
            found["corpus_sha256"] = digest.group(1)
    return found


def registration_mismatches(meta, adr=None) -> list[str]:
    """Where the run's corpus, strata or registered-file digests differ from ADR-222 §13.1."""
    try:
        adr = adr or adr_registration()
    except OSError:
        return ["adr_unreadable"]
    problems = []
    if meta["corpus_sha256"] != adr["corpus_sha256"]:
        problems.append("corpus_sha256")
    for stratum in corpus.STRATA:
        if meta["strata_sha256"].get(stratum) != adr["strata_sha256"].get(stratum):
            problems.append("strata_sha256:" + stratum)
    for path in REGISTERED_FILES:
        if meta["registered_files_sha256"].get(path) != adr["files"].get(path):
            problems.append("registered_files_sha256:" + path)
    return problems


def live_refusal(meta) -> str | None:
    """Why a live run must not start: registration mismatch, stale binding, HEAD rule or a
    sandbox start-up wait other than the registered one."""
    if meta["adr_registration_mismatches"]:
        return "registration differs from ADR-222 §13.1: " + ",".join(
            meta["adr_registration_mismatches"]
        )
    if meta["model"]["stale_roles"]:
        return "special_literals_stale: " + ",".join(meta["model"]["stale_roles"])
    if meta["head_rule_problems"]:
        return "head_rule: " + ";".join(meta["head_rule_problems"])
    if meta.get("ready_seconds") != READY_SECONDS:
        return f"ready_seconds_not_registered: {meta.get('ready_seconds')}"
    return None


# --- run -----------------------------------------------------------------------------------------


def summarize(rows, scored) -> dict:
    by = {}
    for verdict in scored["verdicts"]:
        by.setdefault(verdict["stratum"], []).append(verdict)
    seconds = sorted(row["seconds"].get("total", 0) for row in rows)
    helpers: dict[str, list] = {}
    ops = dict(getattr(corpus, "HELPER_OPS", {}))
    for verdict in scored["verdicts"]:
        group = ops.get(verdict["case_id"], "helper")
        helpers.setdefault(group, []).append(verdict)
    return {
        "cases": len(rows),
        "runtime_failures": scored["runtime_failures"],
        "missing_cases": scored["missing_cases"],
        "strata": {
            stratum: {
                "cases": len(items),
                "structure_ok": sum(1 for v in items if v["structure_ok"]),
                "key_met": sum(1 for v in items if v["key_met"]),
                "code_run_offered": sum(1 for v in items if v["code_run_offered"]),
                "runtime_failures": sum(1 for v in items if v["runtime_failure"]),
            }
            for stratum, items in by.items()
        },
        "helper_ops": {
            name: {
                "cases": len(items),
                "structure_ok": sum(1 for v in items if v["structure_ok"]),
            }
            for name, items in sorted(helpers.items())
        },
        "fenced_hidden_lines": sum(row.get("fenced_hidden_lines", 0) for row in rows),
        "renamed_files": sum(
            1
            for row in rows
            for run in row.get("code_runs", ())
            for item in run.get("files", ())
            if isinstance(item, dict)
            and isinstance(item.get("program_name"), str)
            and item.get("program_name") != item.get("name")
        ),
        "raw_claims_suppressed": sum(
            1 for verdict in scored["verdicts"] if verdict.get("raw_claims_suppressed")
        ),
        "host_text_mismatch": sum(
            1 for verdict in scored["verdicts"] if verdict.get("host_text_mismatch")
        ),
        "displayed_markup": sum(
            1 for verdict in scored["verdicts"] if verdict.get("displayed_markup")
        ),
        "seconds_p50": seconds[len(seconds) // 2] if seconds else None,
        "seconds_max": seconds[-1] if seconds else None,
    }


def select(args):
    chosen = [c for c in corpus.cases() if c.stratum in args.strata]
    if args.cases:
        chosen = [c for c in chosen if c.case_id in set(args.cases)]
    return chosen


def default_inference(model):
    if model == "live":
        from apps.harness.inference import ProductInference

        return lambda case: ProductInference(profile="core")
    from benchmarks.file_code.oracle_r3 import ScriptedModel, oracle_script

    return lambda case: ScriptedModel(oracle_script(case))


def write_result(out_dir, meta, rows) -> dict:
    scored = scorer.score(rows, out_dir, meta.get("void"))
    result = {
        "metadata": meta,
        "summary": summarize(rows, scored),
        "gates": scored["gates"],
        "verdicts": scored["verdicts"],
    }
    write_json(out_dir / RESULT_NAME, result)
    return result


def write_meta(out_dir, meta):
    write_json(out_dir / META_NAME, meta)


def run(
    args,
    inference_for=None,
    *,
    probe=None,
    lock_factory=None,
    sleep=time.sleep,
    facts=None,
) -> dict:
    """Run the selected cases under the lock and the infrastructure rule; write the outputs.

    Live defaults: ``MeasurementLock`` and the loopback probes. Offline (``--model oracle``)
    defaults: no lock and no probe. Tests pass stubs for both.
    """
    from benchmarks.measurement_lock import MeasurementLockRefused

    live = args.model == "live"
    out_dir = args.output_dir
    if out_dir.exists() and any(out_dir.iterdir()):
        raise SystemExit(f"output directory must be empty: {out_dir}")
    inference_for = inference_for or default_inference(args.model)
    probe = probe if probe is not None else (live_probe if live else None)
    lock_factory = lock_factory or (live_lock if live else NoLock)
    registration = corpus.registration()
    chosen = select(args)
    facts = facts or head_facts_r3()
    with tempfile.TemporaryDirectory(prefix="file-code-r3-auth-") as secret:
        auth, token = write_auth(Path(secret))
        env = measured_env(auth, args.o3_text_with_calls)
        with measured_environment({**env, TOKEN_ENV: token}) as inherited:
            meta = metadata(args, env, inherited, registration, facts)
            meta["cases"] = [case.case_id for case in chosen]
            refusal = live_refusal(meta) if live else None
            if refusal:
                raise SystemExit(refusal)
            try:
                lock = lock_factory()
                lock.__enter__()
            except MeasurementLockRefused as error:
                raise SystemExit(f"measurement_lock_refused: {error}") from None
            try:
                record = getattr(lock, "record", None)
                meta["lock"] = (
                    {
                        key: record.get(key)
                        for key in (
                            "stack",
                            "owner",
                            "purpose",
                            "pid",
                            "started_at",
                            "expected_end",
                        )
                    }
                    if record
                    else None
                )
                out_dir.mkdir(parents=True, exist_ok=True)
                write_meta(out_dir, meta)
                rows = run_cases(
                    args, chosen, inference_for, out_dir, probe, lock, sleep, meta
                )
            finally:
                lock.__exit__(None, None, None)
    meta["finished_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    if meta["void"] is not None:
        write_meta(out_dir, meta)
    return write_result(out_dir, meta, rows)


def void_round(out_dir, meta, void):
    """Record the VOID decision at once, while the run still holds (or held) the lock."""
    meta["void"] = void
    write_meta(out_dir, meta)


def run_cases(args, chosen, inference_for, out_dir, probe, lock, sleep, meta):
    """The case loop: lock check, health probes, the case, its row; stops on VOID. The lock
    is checked before each case and once more after the last one."""
    rows, unavailable = [], 0
    with (out_dir / ROWS_NAME).open("w", encoding="utf-8") as handle:
        for index, case in enumerate(chosen, 1):
            if not lock.held():
                void_round(
                    out_dir,
                    meta,
                    {"reason": "measurement_lock_lost", "before": case.case_id},
                )
                break
            healthy, health = True, None
            if probe is not None:
                healthy, health = check_health(probe, sleep)
            if not healthy:
                row = infrastructure_row(case, health)
                unavailable += 1
            else:
                unavailable = 0
                row = run_case(
                    case,
                    inference_for(case),
                    out_dir,
                    ready_seconds=args.ready_seconds,
                    bind_literals=args.model == "live",
                )
                row["health"] = health
            rows.append(row)
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
            print(
                f"progress={index}/{len(chosen)} case={case.case_id} "
                f"status={row['status']} seconds={row['seconds'].get('total')}",
                flush=True,
            )
            if unavailable >= INFRA_VOID_AFTER:
                void_round(
                    out_dir,
                    meta,
                    {
                        "reason": f"{INFRA_FAILURE}_{INFRA_VOID_AFTER}_consecutive",
                        "after": case.case_id,
                    },
                )
                break
    if meta["void"] is None and rows and not lock.held():
        # Lost while the last case ran: that case did not run under the lock either.
        void_round(
            out_dir,
            meta,
            {"reason": "measurement_lock_lost", "after": rows[-1]["case_id"]},
        )
    return rows


def read_rows(path):
    """The JSONL rows that parse; a line cut mid-write (even mid-character) is counted."""
    rows, unreadable = [], 0
    for raw in path.read_bytes().split(b"\n"):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw.decode("utf-8"))
        except ValueError:  # UnicodeDecodeError is a ValueError.
            unreadable += 1
            continue
        if isinstance(row, dict) and row.get("case_id"):
            rows.append(row)
        else:
            unreadable += 1
    return rows, unreadable


def read_meta(path):
    """The metadata as written; a missing or unreadable file is marked, never fatal."""
    try:
        meta = json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return {"metadata_missing": True}
    except ValueError:
        return {"metadata_unreadable": True}
    return meta if isinstance(meta, dict) else {"metadata_unreadable": True}


def score_only(out_dir) -> dict:
    """Score a run that stopped before writing its result, from its JSONL as is."""
    out_dir = Path(out_dir)
    result_path = out_dir / RESULT_NAME
    damaged = None
    if result_path.exists():
        try:
            json.loads(result_path.read_bytes().decode("utf-8"))
        except ValueError:
            # A result cut mid-write is kept aside, never trusted and never fatal.
            damaged = result_path.with_name(RESULT_NAME + ".unreadable")
            os.replace(result_path, damaged)
        else:
            raise SystemExit(f"result already written: {result_path}")
    rows_path = out_dir / ROWS_NAME
    if not rows_path.is_file():
        raise SystemExit(f"no rows to score: {rows_path}")
    rows, unreadable = read_rows(rows_path)
    meta = read_meta(out_dir / META_NAME)
    if meta.get("void") is None:
        meta["void"] = void_from_rows(rows)
    meta["score_only"] = {
        "scored_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "rows": len(rows),
        "unreadable_lines": unreadable,
        "damaged_result_kept_as": damaged.name if damaged else None,
        "scorer_sha256": file_digest("benchmarks/file_code/scorer_r3.py"),
    }
    return write_result(out_dir, meta, rows)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--model", choices=("live", "oracle"))
    parser.add_argument("--engine", choices=("o3",), default="o3")
    parser.add_argument(
        "--o3-text-with-calls", choices=("answer", "continue"), default="continue"
    )
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument(
        "--score-only",
        type=Path,
        metavar="DIR",
        help="score a stopped run from DIR's JSONL as is; runs nothing",
    )
    parser.add_argument(
        "--strata", nargs="+", choices=corpus.STRATA, default=list(corpus.STRATA)
    )
    parser.add_argument(
        "--cases", nargs="+", help="dry runs only: a subset of case ids"
    )
    parser.add_argument(
        "--ready-seconds",
        type=float,
        default=READY_SECONDS,
        help="dry runs only: the sandbox start-up wait (live runs use the registered 60)",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="print the registration digests and cases only",
    )
    args = parser.parse_args(argv)
    if args.score_only is not None:
        return args
    if args.model is None:
        parser.error("--model is required")
    if not args.plan and args.output_dir is None:
        parser.error("--output-dir is required")
    if args.model == "live" and (
        args.cases
        or set(args.strata) != set(corpus.STRATA)
        or args.o3_text_with_calls != "continue"
        or args.ready_seconds != READY_SECONDS
    ):
        parser.error(
            "the registered live run is the whole corpus with --o3-text-with-calls continue "
            f"and --ready-seconds {READY_SECONDS:g}"
        )
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.score_only is not None:
        result = score_only(args.score_only)
    elif args.plan:
        registration = corpus.registration()
        print(
            json.dumps(
                {
                    "corpus_sha256": registration["corpus_sha256"],
                    "strata_sha256": registration["strata_sha256"],
                    "registered_files_sha256": {
                        path: file_digest(path) for path in REGISTERED_FILES
                    },
                    "code_head": CODE_HEAD,
                    "cases": [c.case_id for c in select(args)],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    else:
        result = run(args)
    print(
        json.dumps(
            {"summary": result["summary"], "gates": result["gates"]}, ensure_ascii=False
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
