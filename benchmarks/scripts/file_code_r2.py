"""Run the registered ADR-222 §11 file-code measurement (round r2) through the production path.

Same live path and engine as round r1 (``file_code_r1.py``, whose helpers are reused
unchanged): each case composes the real harness app in-process in a fresh state root, the
agent loop in auto mode on the O3 engine with ``--o3-text-with-calls continue``, code.run on
the real bwrap sandbox, uploads through ``/attachments/extract`` and the turn through
``/chat/stream``, with ``ASSISTANT_AGENT_FILE_CODE=1`` set only inside this process. The cases
are the r2 held-out corpus (``corpus_r2.py``), scored by ``scorer_r2.py``.

Added for r2 (ADR-222 §11.2-§11.3):
- the whole live run holds ``MeasurementLock("core", owner="adr222-r2", ...)`` and refuses to
  start without it; a lock lost mid-run (checked before each case and once after the last)
  stops the run and the round is VOID;
- before each case ``probe_core()`` and ``probe_app()`` run and every sample is recorded in
  the case row; an unhealthy probe is retried ``INFRA_RETRIES`` times ``INFRA_RETRY_SECONDS``
  apart; still unhealthy, the case fails with ``infrastructure_unavailable`` and the run goes
  on; ``INFRA_VOID_AFTER`` such cases in a row stop the run and the round is VOID;
- a live run refuses unless HEAD satisfies the HEAD rule (``CODE_HEAD``, ADR-222 §11.3);
- the metadata and result files are written atomically (temporary file, fsync, rename), each
  JSONL row is fsynced, the VOID record is written while the lock is still held, and
  ``--score-only`` scores a damaged partial run (unreadable lines are counted, never fatal).

``--model oracle`` is the offline dry run (scripted model, real sandbox, no lock, no probe,
nothing reaches CORE). The output directory must be empty; it receives
``file-code-r2.meta.json``, ``file-code-r2.jsonl``, ``artifacts/`` and ``file-code-r2.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from benchmarks.file_code import corpus_r2 as corpus
from benchmarks.file_code import scorer_r2 as scorer
from benchmarks.scripts.file_code_r1 import (
    BASE_URL,
    OWNER,
    PREFIX,
    Recorder,
    answer_of,
    chat_body,
    clip,
    file_code_identity as r1_file_code_identity,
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

ROOT = Path(__file__).resolve().parents[2]
RUNNER = "benchmarks/scripts/file_code_r2.py"
RESULT_NAME = "file-code-r2.json"
ROWS_NAME = "file-code-r2.jsonl"
META_NAME = "file-code-r2.meta.json"
ADR_PATH = "docs/ADR/222-proposed-agentic-file-work.md"
TOKEN_ENV = "FILE_CODE_R2_TOKEN"
# The production commit that contains PR #248 (the code under test); filled by the orchestrator
# before the registration is pushed (ADR-222 §11.3). A live run refuses while it is no SHA.
CODE_HEAD = "48fc60827307bca0766c68e00634140e943d6a4c"
CODE_HEAD_LINE = re.compile(r'^CODE_HEAD = "[^"\n]*"$', re.MULTILINE)
# Paths a commit after CODE_HEAD may change without changing the code under test.
REGISTRATION_PATHS = (
    "docs/",
    "dev_log/",
    "benchmarks/file_code/corpus_r2.py",
    "benchmarks/file_code/oracle_r2.py",
    "benchmarks/file_code/scorer_r2.py",
    "benchmarks/scripts/file_code_r2.py",
    "benchmarks/tests/test_file_code_r2_registration.py",
)
REGISTERED_FILES = (
    RUNNER,
    "benchmarks/file_code/corpus_r2.py",
    "benchmarks/file_code/scorer_r2.py",
    "benchmarks/file_code/oracle_r2.py",
    "benchmarks/file_code/corpus.py",
    "benchmarks/file_code/scorer.py",
    "benchmarks/scripts/file_code_r1.py",
    "benchmarks/measurement_lock.py",
)
# Pre-registered infrastructure rule (ADR-222 §11.2).
INFRA_RETRIES = 8
INFRA_RETRY_SECONDS = 15.0
INFRA_VOID_AFTER = 3
INFRA_FAILURE = scorer.INFRASTRUCTURE_FAILURE
LOCK_STACK = "core"
LOCK_OWNER = "adr222-r2"
LOCK_PURPOSE = "ADR-222 §11 file-code r2: 64 registered cases on CORE"
LOCK_SECONDS = 4 * 3600
# The registered sandbox start-up wait; a live run refuses any other value.
READY_SECONDS = 60.0
HASH_CELL = re.compile(r"`([0-9a-f]{64})`")
SHA1 = re.compile(r"[0-9a-f]{40}")


def file_digest(path) -> str:
    """SHA-256 of a registered file; the runner's own CODE_HEAD value is blanked first, so
    filling the SHA in after registration does not change the registered digest."""
    data = (ROOT / path).read_bytes()
    if path == RUNNER:
        text = CODE_HEAD_LINE.sub('CODE_HEAD = ""', data.decode("utf-8"), count=1)
        data = text.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def file_code_identity() -> dict:
    """The r1 identity plus the r2 host text and the sandbox helper library digest."""
    from src.application.services import tool_registry

    identity = r1_file_code_identity()
    api = getattr(tool_registry, "FILE_CODE_API", None)
    identity["file_code_api_sha256"] = sha256_text(api) if api else None
    library = ROOT / "scripts/code_sandbox_lib/aevra_office.py"
    identity["aevra_office_sha256"] = (
        hashlib.sha256(library.read_bytes()).hexdigest() if library.is_file() else None
    )
    return identity


# --- HEAD rule ----------------------------------------------------------------------------------


def git_run(*args):
    """(exit code, stdout) of one git command in the checkout; (None, "") when git fails."""
    try:
        done = subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False
        )
    except OSError:
        return None, ""
    return done.returncode, done.stdout.strip()


def head_facts(code_head=None) -> dict:
    """HEAD, tracked changes, whether CODE_HEAD is an ancestor and the paths changed since."""
    code_head = CODE_HEAD if code_head is None else code_head
    _, head = git_run("rev-parse", "HEAD")
    _, status = git_run("status", "--porcelain")
    facts = {
        "code_head": code_head,
        "head": head or "unavailable",
        "status_porcelain": status.splitlines(),
        "ancestor": None,
        "changed_paths": None,
    }
    if SHA1.fullmatch(code_head or ""):
        code, _ = git_run("merge-base", "--is-ancestor", code_head, "HEAD")
        facts["ancestor"] = code == 0
        # --no-renames: a file moved out of the code under test lists its old path too.
        code, changed = git_run(
            "diff", "--name-only", "--no-renames", code_head, "HEAD"
        )
        facts["changed_paths"] = changed.splitlines() if code == 0 else None
    return facts


def head_rule(facts) -> list[str]:
    """Why HEAD is not the registered code (empty: the rule holds). ADR-222 §11.3."""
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


# --- registration (ADR-222 §11.1) ----------------------------------------------------------------


def adr_registration(path=None) -> dict:
    """The digests the ADR-222 §11.1 tables register (corpus, strata, registered files)."""
    text = (path or ROOT / ADR_PATH).read_text(encoding="utf-8")
    section = text.split("\n### 11.1", 1)[-1].split("\n### 11.2", 1)[0]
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
    """Where the run's corpus, strata or registered-file digests differ from ADR-222 §11.1."""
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
        return "registration differs from ADR-222 §11.1: " + ",".join(
            meta["adr_registration_mismatches"]
        )
    if meta["model"]["stale_roles"]:
        return "special_literals_stale: " + ",".join(meta["model"]["stale_roles"])
    if meta["head_rule_problems"]:
        return "head_rule: " + ";".join(meta["head_rule_problems"])
    if meta.get("ready_seconds") != READY_SECONDS:
        return f"ready_seconds_not_registered: {meta.get('ready_seconds')}"
    return None


# --- infrastructure rule (ADR-222 §11.2) --------------------------------------------------------


def live_probe():
    """One health sample of CORE (llama /health) and of the app (/healthz), loopback only."""
    from benchmarks.measurement_lock import probe_app, probe_core

    return [probe_core(), probe_app()]


def check_health(probe, sleep):
    """Probe until healthy, at most 1 + INFRA_RETRIES times; returns (healthy, samples)."""
    attempts = []
    for attempt in range(INFRA_RETRIES + 1):
        samples = probe()
        attempts.append(
            {"attempt": attempt, "samples": [sample.as_record() for sample in samples]}
        )
        if samples and all(sample.ok for sample in samples):
            return True, attempts
        if attempt < INFRA_RETRIES:
            sleep(INFRA_RETRY_SECONDS)
    return False, attempts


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
        "seconds": {},
    }


def infrastructure_row(case, health) -> dict:
    """A case not run because CORE or the app stayed unhealthy: a failure, never excluded."""
    row = empty_row(case)
    row.update(status="runtime_failure", failure=INFRA_FAILURE, health=health)
    row["seconds"]["total"] = 0.0
    return row


class NoLock:
    """The offline stand-in for MeasurementLock (dry runs never touch the stack)."""

    record = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def held(self):
        return True


def live_lock():
    from benchmarks.measurement_lock import MeasurementLock

    return MeasurementLock(
        LOCK_STACK,
        owner=LOCK_OWNER,
        purpose=LOCK_PURPOSE,
        expected_seconds=LOCK_SECONDS,
    )


# --- one case -------------------------------------------------------------------------------------


def run_case(
    case, inference, out_dir, *, ready_seconds=READY_SECONDS, bind_literals=False
):
    """Run one case on a freshly composed app (the r1 path on the r2 corpus); never raises."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.api.core.model_config import bind_special_literals
    from apps.harness.main import compose
    from src.application.services.code_intent import work_name
    from src.application.services.special_literals import reset_binding_for_tests

    recorder = Recorder(inference)
    row = empty_row(case)
    row["model_calls"], row["proposed"] = recorder.model_calls, recorder.proposed
    started = time.monotonic()
    root = Path(tempfile.mkdtemp(prefix="file-code-r2-"))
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
            runs, _ = instrument(app)
            store = app.state.artifact_store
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
                done = any(payload == "[DONE]" for _, payload in frames)
                for event, payload in frames:
                    if event == "error":
                        fail("stream_error:" + str((payload or {}).get("code")))
                    if event == "notice" and isinstance(payload, dict):
                        row.setdefault("notices", []).append(
                            {
                                "kind": payload.get("kind"),
                                "code": payload.get("code"),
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
                                {
                                    "code": view.get("code"),
                                    "code_sha256": sha256_text(view.get("code") or ""),
                                    "status": view.get("status"),
                                    "exit_code": view.get("exit_code"),
                                    "elapsed_ms": view.get("elapsed_ms"),
                                    "stdout": clip(view.get("stdout")),
                                    "stderr": clip(view.get("stderr"), tail=True),
                                    "files": view.get("files") or [],
                                }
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
    except Exception as error:  # Finite classification; bodies are never logged.
        fail("exception:" + type(error).__name__)
    finally:
        for entry, run in zip(runs, row["code_runs"]):
            run["mounted"] = entry["mounted"]
            run["inputs_sha256"] = entry["inputs_sha256"]
            run["layout"] = entry["layout"]
        for entry in runs[len(row["code_runs"]) :]:
            row["code_runs"].append({**entry, "code": None, "files": []})
        row["seconds"]["total"] = round(time.monotonic() - started, 3)
        row["extra_inference_calls"] = getattr(inference, "extra_calls", None)
        shutil.rmtree(root, ignore_errors=True)
    return row


# --- run ------------------------------------------------------------------------------------------


def metadata(args, env, inherited, registration, facts) -> dict:
    from benchmarks.scripts.tpe2_production_o2 import request_identity
    from src.infrastructure.code_sandbox import DEFAULT_VENV, readiness

    venv = str(DEFAULT_VENV)
    ready, reason = readiness(venv)
    meta = {
        "runner": RUNNER,
        "round": corpus.ROUND,
        "seed": corpus.SEED,
        "adr": "ADR-222 §11",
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
    meta["head_rule_problems"] = head_rule(facts)
    return meta


def summarize(rows, scored) -> dict:
    by = {}
    for verdict in scored["verdicts"]:
        by.setdefault(verdict["stratum"], []).append(verdict)
    seconds = sorted(row["seconds"].get("total", 0) for row in rows)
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
    from benchmarks.file_code.oracle_r2 import ScriptedModel, oracle_script

    return lambda case: ScriptedModel(oracle_script(case))


def write_json(path, value):
    """Write JSON atomically: a temporary file in the same directory, fsync, rename."""
    data = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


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
    facts = facts or head_facts()
    with tempfile.TemporaryDirectory(prefix="file-code-r2-auth-") as secret:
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


def void_from_rows(rows):
    """The infrastructure VOID the runner decided, read back from the rows themselves."""
    streak = 0
    for row in rows:
        streak = streak + 1 if row.get("failure") == INFRA_FAILURE else 0
        if streak >= INFRA_VOID_AFTER:
            return {
                "reason": f"{INFRA_FAILURE}_{INFRA_VOID_AFTER}_consecutive",
                "after": row["case_id"],
                "read_from_rows": True,
            }
    return None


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
        "scorer_sha256": file_digest("benchmarks/file_code/scorer_r2.py"),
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
