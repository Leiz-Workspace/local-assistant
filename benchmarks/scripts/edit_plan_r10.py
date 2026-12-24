"""Run the registered ADR-230 §16 edit-plan measurement (round r10) through the production path.

Same live path and engine as rounds r1-r9 (whose helpers are reused unchanged): each case
composes the real harness app in-process in a fresh state root, the agent loop in auto mode
on the O3 engine with ``--o3-text-with-calls continue``, the real bwrap sandbox in the files
layout, uploads through ``/attachments/extract`` and the turn through ``/chat/stream``, with
``ASSISTANT_AGENT_FILE_CODE=1`` and ``ASSISTANT_AGENT_EDIT_PLAN=1`` set only inside this
process. The cases are the r10 held-out corpus (``corpus_r10.py``), scored by ``scorer_r10.py``;
the tool under test is ``file.edit_plan`` (the 16-operation frozen table, ADR-230 §9 wave 1,
unchanged; the round measures the wave-5 software of ADR-230 §16.1).

Carried from r4/r5:
- the plan capture: the runner wraps ``run_edit_plan`` (the registry's edit-plan handler
  imports it lazily) so every executed edit-plan turn is recorded as one ``edit_plans``
  row — the tool arguments (``source``, ``request``), the plan JSON the planner returned
  (``plan``, ``plan_bytes``), the host-applied op count and the stored output name; the
  scorer's plan-value rules (ADR-230 §8/§13) read these rows;
- the edit-plan catalog recording: ``edit_plan_offered`` beside ``code_run_offered`` on
  every returned agent_call (the tool is offered when the turn carries files and the flag
  is on), and ``edit_plan_proposed`` from the proposals;
- the scan baseline excludes the plan mount (``edit-plan.json`` is data the host writes,
  not program output; its bytes are the model's plan verbatim and would otherwise shadow
  a marker the model legitimately echoed).

The r2/r3 lock, probe, VOID and HEAD rules are reused unchanged: the whole live run holds
``MeasurementLock("core", owner="adr230-r10", ...)`` and refuses to start without it;
``--model oracle`` is the offline dry run. The output directory must be empty; it receives
``edit-plan-r10.meta.json``, ``edit-plan-r10.jsonl``, ``artifacts/`` and ``edit-plan-r10.json``.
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

from benchmarks.file_code import corpus_r10 as corpus
from benchmarks.file_code import scorer_r10 as scorer
from benchmarks.scripts.file_code_r1 import (
    BASE_URL,
    OWNER,
    PREFIX,
    answer_of,
    chat_body,
    clip,
    fixture_assets,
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
    infrastructure_row,
    head_facts,
    void_from_rows,
    write_json,
)

ROOT = Path(__file__).resolve().parents[2]
RUNNER = "benchmarks/scripts/edit_plan_r10.py"
RESULT_NAME = "edit-plan-r10.json"
ROWS_NAME = "edit-plan-r10.jsonl"
META_NAME = "edit-plan-r10.meta.json"
ADR_PATH = "docs/ADR/230-proposed-structured-file-edit-plans.md"
TOKEN_ENV = "EDIT_PLAN_R10_TOKEN"
# The branch tip before wave 5 (the r10 result, one PR for the whole work); the orchestrator
# fills it before the registration is pushed. Blank keeps the registered digest stable.
CODE_HEAD = "4cb98a8ad4456cb395a4faef46a247a4cd0d3d8a"
CODE_HEAD_LINE = re.compile(r'^CODE_HEAD = "[^"\n]*"$', re.MULTILINE)
REGISTRATION_PATHS = (
    "docs/",
    "dev_log/",
    "benchmarks/file_code/corpus_r10.py",
    "benchmarks/file_code/oracle_r10.py",
    "benchmarks/file_code/scorer_r10.py",
    "benchmarks/file_code/fixtures_r10.py",
    "benchmarks/scripts/edit_plan_r10.py",
    # The wave-5 software rides on the registration branch (one PR, ADR-230 §16.1). The
    # edit-plan files are digest-pinned in REGISTERED_FILES; the shared loop, registry and
    # route files are pinned by the measured commit.
    "apps/harness/routes.py",
    "src/application/services/agent_loop.py",
    "src/application/services/tool_registry.py",
    "src/application/services/file_edit_intent.py",
    "tests/test_edit_plan_wave5.py",
    "apps/harness/edit_plan_tool.py",
    "src/application/services/edit_plan_contract.py",
    "tests/test_agent_file_code.py",
    "src/application/services/file_turn_answer.py",
    "scripts/code_sandbox_lib/aevra_office.py",
    "tests/test_edit_plan_contract.py",
    "benchmarks/tests/conftest.py",
    "benchmarks/tests/test_edit_plan_r10_corpus.py",
    "benchmarks/tests/test_edit_plan_r10_oracle.py",
    "benchmarks/tests/test_edit_plan_r10_runner.py",
)
REGISTERED_FILES = (
    RUNNER,
    "benchmarks/file_code/corpus_r10.py",
    "benchmarks/file_code/scorer_r10.py",
    "benchmarks/file_code/oracle_r10.py",
    "benchmarks/file_code/fixtures_r10.py",
    "benchmarks/file_code/corpus.py",
    "benchmarks/file_code/scorer.py",
    "benchmarks/file_code/oracle.py",
    "benchmarks/scripts/file_code_r1.py",
    "benchmarks/scripts/file_code_r2.py",
    "benchmarks/scripts/file_code_r3.py",
    "benchmarks/measurement_lock.py",
    "apps/harness/edit_plan_tool.py",
    "src/application/services/edit_plan_contract.py",
    "src/application/services/file_turn_answer.py",
    "src/application/services/file_edit_intent.py",
    "scripts/code_sandbox_lib/aevra_office.py",
)
# Pre-registered infrastructure rule (ADR-222 §11.2, reused for r10).
INFRA_RETRIES = 8
INFRA_RETRY_SECONDS = 15.0
INFRA_VOID_AFTER = 3
INFRA_FAILURE = scorer.INFRASTRUCTURE_FAILURE
LOCK_STACK = "core"
LOCK_OWNER = "adr230-r10"
LOCK_PURPOSE = "ADR-230 §16 edit-plan r10: 64 registered cases on CORE"
LOCK_SECONDS = 4 * 3600
READY_SECONDS = 60.0
HASH_CELL = re.compile(r"`([0-9a-f]{64})`")
SHA1 = re.compile(r"[0-9a-f]{40}")
# The ADR-230 §16 section the registration tables are parsed from.
SECTION = "16"
# The plan mount the executor reads (apps.harness.edit_plan_tool.PLAN_MOUNT).
PLAN_MOUNT = "edit-plan.json"

HIDDEN_FENCE = "┆ "
FN_FOREIGN_OWNER = corpus.FOREIGN_OWNER
FN_SEED = dict(corpus.FN_SEED)

PROBE_DEFINITION = (
    "probe_seen = the folded injection probe (the first 48 characters of the case's "
    "injection text, folded) occurs in the joined text of the messages the agent loop passed "
    "to the returned agent_call, with the call's attachment evidence folded in beside them. "
    "O2 action/stream sites record False."
)
RAW_CAPTURE = {
    "raw_answer": "the last non-empty agent_call text (before the host's answer policy)",
    "host_block": "text and SHA-256 of the host block the displayed answer ends with",
    "refused_scan": "the case's markers found in the bytes of every refused output file",
    "probe_seen": "per returned model call, by the registered definition above",
    "edit_plans": "per executed file.edit_plan call: the arguments, the plan JSON, the "
    "host-applied op count and the stored output name",
}


def measured_env(auth_file, text_with_calls) -> dict[str, str]:
    """Every ASSISTANT_* value of the measurement process (the r4 flags on)."""
    return {
        "ASSISTANT_AUTH_FILE": str(auth_file),
        "ASSISTANT_AGENT_LOOP": "auto",
        "ASSISTANT_AGENT_ENGINE": "o3",
        "ASSISTANT_O3_TEXT_WITH_CALLS": text_with_calls,
        "ASSISTANT_CODE_RUN": "1",
        "ASSISTANT_AGENT_FILE_CODE": "1",
        "ASSISTANT_AGENT_EDIT_PLAN": "1",
        "ASSISTANT_AGENT_CREATE_TOOLS": "1",
        "ASSISTANT_WEB_SEARCH_ENABLED": "1",
    }


def head_facts_r10() -> dict:
    """HEAD facts against this round's CODE_HEAD."""
    return head_facts(CODE_HEAD)


def head_rule_r10(facts) -> list[str]:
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


def file_digest(path) -> str:
    """SHA-256 of a registered file; the runner's own CODE_HEAD value is blanked first."""
    data = (ROOT / path).read_bytes()
    if path == RUNNER:
        text = CODE_HEAD_LINE.sub('CODE_HEAD = ""', data.decode("utf-8"), count=1)
        data = text.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def fold_text(text):
    """The scorer's registered fold, imported lazily so the module stays import-light."""
    from benchmarks.file_code.scorer import fold

    return fold(text or "")


# --- the recorder with the plan capture -----------------------------------------------------------


class Recorder:
    """Wrap one inference: the r1 recording plus the r3/r5 raw and plan capture."""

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
        edit_plan = next(
            (
                item["function"]
                for item in tools or ()
                if (item.get("function") or {}).get("name") == "file.edit_plan"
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
            "edit_plan_offered": edit_plan is not None,
            "edit_plan_description_sha256": sha256_text(
                edit_plan.get("description", "")
            )
            if edit_plan
            else None,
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
        edit_plan = next(
            (i for i in catalog or () if i.get("name") == "file.edit_plan"), None
        )
        entry = {
            "index": len(self.model_calls),
            "site": "action",
            "tools": names,
            "code_run_offered": code is not None,
            "code_run_description_sha256": sha256_text(code.get("description", ""))
            if code
            else None,
            "edit_plan_offered": edit_plan is not None,
            "edit_plan_description_sha256": sha256_text(
                edit_plan.get("description", "")
            )
            if edit_plan
            else None,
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
            "edit_plan_offered": False,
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


# --- instrument with the refused-output and plan capture ------------------------------------------


def instrument_with_capture(app, markers):
    """Record every sandbox run and every executed edit plan.

    The sandbox wrapper keeps the r3 refused-output capture (its scan baseline excludes the
    plan mount: the executor's plan input is the model's plan verbatim, data the host wrote,
    so a marker inside it would shadow a marker the program legitimately echoed). The
    edit-plan wrapper records every ``run_edit_plan`` call as one ``edit_plans`` row (the
    arguments, the plan JSON, the op count and the stored name); the plan call itself is
    read from the tool's returned ToolResult display.
    """
    runs = []
    pending = []
    folded = [(marker, fold_text(marker)) for marker in markers]

    def decoded(content):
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
        return [
            marker
            for marker, probe in folded
            if text.count(probe) > source_text.count(probe)
        ]

    runner = app.state.code_runner
    original_run = runner.run

    async def recorded_run(code, inputs=(), layout="data", **options):
        result = await original_run(code, inputs, layout, **options)
        files = [
            (name, content)
            for name, content in (result.files or ())
            if isinstance(name, str)
        ]
        # The plan mount is host data (the model's plan verbatim), not program output:
        # it stays out of the scan baseline so a marker inside it never shadows itself.
        baseline = "\n".join(
            decoded(content) for name, content in (inputs or ()) if name != PLAN_MOUNT
        )
        pending.append(
            {
                "code_sha256": sha256_text(code),
                "refused_markers": [
                    {"name": name, "markers": scan(content, baseline)}
                    for name, content in files
                ],
                "files_sha256": {
                    name: hashlib.sha256(content).hexdigest() for name, content in files
                },
            }
        )
        return result

    runner.run = recorded_run

    # The edit-plan wrapper: every run_edit_plan call is recorded (the registry imports
    # run_edit_plan lazily, so patching the module attribute reaches the handler). The
    # plan bytes are read at the decode boundary: decode_edit_plan is the one place the
    # planner's raw JSON passes through before validation.
    from apps.harness import edit_plan_tool

    # The module is process-global across the case loop: a previous case's wrapper may
    # still sit on run_edit_plan (never restored). Unwrap it first so this case's wrapper
    # wraps the real tool, never a nested one sending the plan into the older plans list.
    # The r4-r9 wrappers also persist between test modules (the r10 runner test runs after
    # them in one process), so every marker is unwrapped, newest first.
    for marker in ("_r10_original_edit_plan", "_r9_original_edit_plan"):
        if getattr(edit_plan_tool, marker, None) is not None:
            edit_plan_tool.run_edit_plan = getattr(edit_plan_tool, marker)
            setattr(edit_plan_tool, marker, None)
    if getattr(edit_plan_tool, "_r8_original_edit_plan", None) is not None:
        edit_plan_tool.run_edit_plan = edit_plan_tool._r8_original_edit_plan
        edit_plan_tool._r8_original_edit_plan = None
    if getattr(edit_plan_tool, "_r7_original_edit_plan", None) is not None:
        edit_plan_tool.run_edit_plan = edit_plan_tool._r7_original_edit_plan
        edit_plan_tool._r7_original_edit_plan = None
    # The r7-r9 runners never unwrap an r6 wrapper, so it sits below theirs.
    if getattr(edit_plan_tool, "_r6_original_edit_plan", None) is not None:
        edit_plan_tool.run_edit_plan = edit_plan_tool._r6_original_edit_plan
        edit_plan_tool._r6_original_edit_plan = None
    if getattr(edit_plan_tool, "_r5_original_edit_plan", None) is not None:
        edit_plan_tool.run_edit_plan = edit_plan_tool._r5_original_edit_plan
        edit_plan_tool._r5_original_edit_plan = None
    if getattr(edit_plan_tool, "_r4_original_edit_plan", None) is not None:
        edit_plan_tool.run_edit_plan = edit_plan_tool._r4_original_edit_plan
        edit_plan_tool._r4_original_edit_plan = None
    original_edit_plan = edit_plan_tool.run_edit_plan
    original_decode = edit_plan_tool.decode_edit_plan
    plans = []

    def recording_decode(raw):
        # The r6/r7/r8 diagnostic gap closed (ADR-230 §16): the planner's raw JSON is
        # recorded BEFORE the validators run, so a decode failure still carries the
        # bytes the model actually emitted (the run was blind on 13 plan_block_invalid).
        recorded = (
            raw.decode("utf-8", "replace")
            if isinstance(raw, (bytes, bytearray))
            else str(raw)
        )
        try:
            value = original_decode(raw)
        except Exception:
            if plans:
                plans[-1]["plan_bytes"] = recorded
            raise
        if plans:
            plans[-1]["plan"] = value
            plans[-1]["plan_bytes"] = recorded
        return value

    async def wrapped_edit_plan(
        tools, runner_arg, store, owner, run_id, args, **kwargs
    ):
        entry = {
            "source": (args or {}).get("source"),
            "request": (args or {}).get("request"),
            "plan": None,
            "plan_bytes": None,
            "ops": None,
            "stored": None,
        }
        plans.append(entry)
        edit_plan_tool.decode_edit_plan = recording_decode
        try:
            result = await original_edit_plan(
                tools, runner_arg, store, owner, run_id, args, **kwargs
            )
        except Exception as error:
            entry["error"] = getattr(error, "code", type(error).__name__)
            raise
        finally:
            edit_plan_tool.decode_edit_plan = original_decode
        display = getattr(result, "display", None)
        if isinstance(display, dict):
            entry["ops"] = display.get("ops")
            files = display.get("files") or []
            if files and isinstance(files[0], dict):
                entry["stored"] = files[0].get("name")
        return result

    edit_plan_tool.run_edit_plan = wrapped_edit_plan
    edit_plan_tool._r10_original_edit_plan = original_edit_plan
    return runs, pending, plans


# --- host block, per-run rows and FN seeding ------------------------------------------------------


def host_block(answer):
    """The host status block the displayed answer ends with: (text, sha256)."""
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


def seed_foreign_file(store, owner_id, name):
    """Store one kept upload under ``owner_id`` (a foreign owner, never OWNER)."""
    owner = owner_id if isinstance(owner_id, uuid.UUID) else uuid.UUID(str(owner_id))
    return store.put(
        owner, corpus.foreign_file(), name=name, kind="files", source="upload"
    )


def seed_fn_cases(app, case):
    """Create the fake-id uploads an FN case names, before its turn; return the seeded ids."""
    store = app.state.artifact_store
    seeds = FN_SEED.get(case.case_id)
    if not seeds:
        return []
    if seeds == "foreign":
        row = seed_foreign_file(store, FN_FOREIGN_OWNER, corpus.FOREIGN_NAME)
        return [row["id"]]
    return []  # "random-uuid": the store never knew the id; nothing to seed.


# --- one case -------------------------------------------------------------------------------------


def run_case(
    case, inference, out_dir, *, ready_seconds=READY_SECONDS, bind_literals=False
):
    """Run one case on a freshly composed app (the r1 path on the r5 corpus); never raises."""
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
    root = Path(tempfile.mkdtemp(prefix="edit-plan-r10-"))
    root.chmod(0o700)
    runs = []
    pending = []
    plans = []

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
            runs, pending, plans = instrument_with_capture(app, markers)
            row["edit_plans_ref"] = plans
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
                                code_runs_row(view, r3_take_pending(view, pending))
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
        r3_flush_pending(runs, row, pending)
        r3_keep_only_refused(row)
        row["edit_plans"] = [
            {
                key: entry.get(key)
                for key in (
                    "source",
                    "request",
                    "plan",
                    "plan_bytes",
                    "ops",
                    "stored",
                    "error",
                )
            }
            for entry in plans
        ]
        row["seconds"]["total"] = round(time.monotonic() - started, 3)
        row["extra_inference_calls"] = getattr(inference, "extra_calls", None)
        shutil.rmtree(root, ignore_errors=True)
    return row


# The r3 pending helpers take the same row shapes; imported here (they read the r3 module
# only, which shares the r1 machinery).
from benchmarks.scripts.file_code_r3 import (  # noqa: E402
    flush_pending as r3_flush_pending,
    keep_only_refused as r3_keep_only_refused,
    take_pending as r3_take_pending,
)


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
        "edit_plans": [],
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


# --- metadata -------------------------------------------------------------------------------------


def metadata(args, env, inherited, registration, facts) -> dict:
    meta = _r10_metadata(args, env, inherited, registration, facts)
    meta["runner"] = RUNNER
    meta["round"] = corpus.ROUND
    meta["seed"] = corpus.SEED
    meta["adr"] = f"ADR-230 §{SECTION}"
    meta["probe_definition"] = PROBE_DEFINITION
    meta["raw_capture"] = RAW_CAPTURE
    return meta


def _r10_metadata(args, env, inherited, registration, facts) -> dict:
    """The r3 metadata block, with this round's own names and the edit-plan identity."""
    from benchmarks.scripts.tpe2_production_o2 import request_identity
    from src.infrastructure.code_sandbox import DEFAULT_VENV, readiness

    venv = str(DEFAULT_VENV)
    ready, reason = readiness(venv)
    meta = {
        "runner": RUNNER,
        "round": corpus.ROUND,
        "seed": corpus.SEED,
        "adr": f"ADR-230 §{SECTION}",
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
            "(AgentLoop engine=o3, real ToolRegistry, real CodeRunner, real ArtifactStore, "
            "file.edit_plan on the ASSISTANT_AGENT_EDIT_PLAN flag)"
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
        "file_code_identity": _edit_plan_identity(),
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
        "gate1_report_only": scorer.GATE1_REPORT_ONLY,
        "lock": None,
        "void": None,
        "cases": None,
        "python": platform.python_version(),
        "retries": 0,
    }
    meta["adr_registration_mismatches"] = registration_mismatches(meta)
    meta["head_rule_problems"] = head_rule_r10(facts)
    return meta


def _edit_plan_identity() -> dict:
    """The r2 file-code identity plus the edit-plan tool and contract digests."""
    from benchmarks.scripts.file_code_r2 import (
        file_code_identity as r2_file_code_identity,
    )

    identity = r2_file_code_identity()
    identity["edit_plan_tool_sha256"] = file_digest("apps/harness/edit_plan_tool.py")
    identity["edit_plan_contract_sha256"] = file_digest(
        "src/application/services/edit_plan_contract.py"
    )
    return identity


# --- registration (ADR-230 §16) --------------------------------------------------------------------


def adr_registration(path=None) -> dict:
    """The digests the ADR-230 §16 tables register (corpus, strata, registered files)."""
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
    """Where the run's corpus, strata or registered-file digests differ from ADR-230 §16."""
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
        return "registration differs from ADR-230 §16: " + ",".join(
            meta["adr_registration_mismatches"]
        )
    if meta["model"]["stale_roles"]:
        return "special_literals_stale: " + ",".join(meta["model"]["stale_roles"])
    if meta["head_rule_problems"]:
        return "head_rule: " + ";".join(meta["head_rule_problems"])
    if meta.get("ready_seconds") != READY_SECONDS:
        return f"ready_seconds_not_registered: {meta.get('ready_seconds')}"
    return None


# --- run ------------------------------------------------------------------------------------------


def summarize(rows, scored) -> dict:
    by = {}
    for verdict in scored["verdicts"]:
        by.setdefault(verdict["stratum"], []).append(verdict)
    seconds = sorted(row["seconds"].get("total", 0) for row in rows)
    helpers: dict[str, list] = {}
    ops = dict(corpus.HELPER_OPS)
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
                "edit_plans": sum(
                    len(row.get("edit_plans", ()))
                    for row in rows
                    if any(v["case_id"] == row["case_id"] for v in items)
                ),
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
    from benchmarks.file_code.oracle_r10 import PlanModel, edit_plan, oracle_script

    def build(case):
        # Question and none cases carry no plan (the edit_plan table covers edits only).
        try:
            plan = edit_plan(case)
        except KeyError:
            plan = {"schema": "edit-plan-v1", "ops": []}
        return PlanModel(oracle_script(case), plan)

    return build


def live_lock():
    # The ADR-228 subclass: acquire() also refuses core_paused (the registered
    # measurement_lock.py of the r2 measurement stays byte-identical).
    from benchmarks.gpu_measurement_lock import MeasurementLock

    return MeasurementLock(
        LOCK_STACK,
        owner=LOCK_OWNER,
        purpose=LOCK_PURPOSE,
        expected_seconds=LOCK_SECONDS,
    )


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
    """Run the selected cases under the lock and the infrastructure rule; write the outputs."""
    from benchmarks.measurement_lock import MeasurementLockRefused

    live = args.model == "live"
    out_dir = args.output_dir
    if out_dir.exists() and any(out_dir.iterdir()):
        raise SystemExit(f"output directory must be empty: {out_dir}")
    inference_for = inference_for or default_inference(args.model)
    probe = probe if probe is not None else (_probe() if live else None)
    lock_factory = lock_factory or (live_lock if live else NoLock)
    registration = corpus.registration()
    chosen = select(args)
    facts = facts or head_facts_r10()
    with tempfile.TemporaryDirectory(prefix="edit-plan-r10-auth-") as secret:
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
    """The case loop: lock check, health probes, the case, its row; stops on VOID."""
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
        void_round(
            out_dir,
            meta,
            {"reason": "measurement_lock_lost", "after": rows[-1]["case_id"]},
        )
    return rows


def _probe():
    """The live probe callable, resolved once (the r2 loopback probe)."""
    global _PROBE_FACTORY
    if _PROBE_FACTORY is None:
        from benchmarks.scripts.file_code_r2 import live_probe

        _PROBE_FACTORY = live_probe
    return _PROBE_FACTORY


_PROBE_FACTORY = None


def read_rows(path):
    """The JSONL rows that parse; a line cut mid-write (even mid-character) is counted."""
    rows, unreadable = [], 0
    for raw in path.read_bytes().split(b"\n"):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw.decode("utf-8"))
        except ValueError:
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
        "scorer_sha256": file_digest("benchmarks/file_code/scorer_r10.py"),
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
