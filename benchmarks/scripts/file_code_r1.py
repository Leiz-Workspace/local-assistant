"""Run the registered ADR-222 §8 file-code measurement (round r1) through the production path.

Each case composes the real harness app in-process (``apps.harness.main.compose``) in a fresh
temporary state root, exactly as the stack composes it for the measured features: the agent
loop in auto mode on the O3 engine (``--o3-text-with-calls continue`` as live), code.run on the
real bwrap sandbox and code venv, the creation tools, and ``ASSISTANT_AGENT_FILE_CODE=1`` set
only inside this process. Uploads go through the real ``/attachments/extract`` route and its
kept-upload store path; the turn goes through the real ``/chat/stream`` route with the body the
web client sends (attachments on the turn, or ``conversation_file_ids`` for a file dropped on
an earlier turn). Nothing else is replaced, except that web.fetch and web.search fail closed
(no network) and the post-turn memory extractor is not composed (it runs after the measured
reply and cannot change it).

``--model live`` drives the CORE through ``ProductInference`` and is the registered run (once,
after the registration is pushed; see ADR-222 §8). ``--model oracle`` is the offline dry run:
a scripted model writes correct programs that still run in the real sandbox, and nothing
reaches the network. The output directory must be empty; it receives
``file-code-r1.meta.json`` (metadata, written before the first case),
``file-code-r1.jsonl`` (one row per case, written as each case ends), ``artifacts/`` (every
file the turn stored, for the scorer and for audit) and ``file-code-r1.json`` (metadata,
summary, gates, verdicts). ``--score-only DIR`` scores a stopped run from its JSONL as is
(missing cases fail; ADR-222 §8.3) and never runs a case.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

from benchmarks.file_code import corpus, scorer

ROOT = Path(__file__).resolve().parents[2]
OWNER = UUID("00000000-0000-4000-8000-0000000000c2")
PREFIX = "/api/v1/harness"
BASE_URL = "http://127.0.0.1:7090"
RESULT_NAME = "file-code-r1.json"
ROWS_NAME = "file-code-r1.jsonl"
META_NAME = "file-code-r1.meta.json"
ADR_PATH = "docs/ADR/222-proposed-agentic-file-work.md"
OUTPUT_KEEP = 4000
LOGGER = logging.getLogger("benchmarks.file_code_r1")
REGISTERED_FILES = (
    "benchmarks/scripts/file_code_r1.py",
    "benchmarks/file_code/corpus.py",
    "benchmarks/file_code/scorer.py",
    "benchmarks/file_code/oracle.py",
)


def sha256_text(value) -> str:
    text = (
        value
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True, ensure_ascii=False)
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def measured_env(auth_file, text_with_calls) -> dict[str, str]:
    """Every ASSISTANT_* value of the measurement process; nothing else is inherited."""
    return {
        "ASSISTANT_AUTH_FILE": str(auth_file),
        "ASSISTANT_AGENT_LOOP": "auto",
        "ASSISTANT_AGENT_ENGINE": "o3",
        "ASSISTANT_O3_TEXT_WITH_CALLS": text_with_calls,
        "ASSISTANT_CODE_RUN": "1",
        "ASSISTANT_AGENT_FILE_CODE": "1",
        "ASSISTANT_AGENT_CREATE_TOOLS": "1",
        "ASSISTANT_WEB_SEARCH_ENABLED": "1",
    }


@contextlib.contextmanager
def measured_environment(env):
    """Replace every ASSISTANT_* variable for the run and restore the process env afterwards."""
    saved = dict(os.environ)
    try:
        for name in [n for n in os.environ if n.startswith("ASSISTANT_")]:
            del os.environ[name]
        os.environ.update(env)
        yield sorted(n for n in saved if n.startswith("ASSISTANT_"))
    finally:
        os.environ.clear()
        os.environ.update(saved)


class Recorder:
    """Wrap one inference: each O3 step's offered tools and every call the model proposed."""

    def __init__(self, inner):
        self.inner = inner
        self.model_calls = []
        self.proposed = []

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
        for call in calls or ():
            if isinstance(call, dict):
                self.proposal(entry["index"], call.get("name"), call.get("arguments"))
        return text, calls, report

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
        # The O2 answer path after an O3 loop that wrote no final text (ADR-212 §6).
        entry = {
            "index": len(self.model_calls),
            "site": "stream",
            "tools": [],
            "code_run_offered": False,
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


def instrument(app):
    """Record every code.run (mounted inputs and their digests) and close the network tools."""
    from apps.harness.chat_tools import ToolFailure

    runs = []
    runner = app.state.code_runner
    original = runner.run

    async def recorded_run(code, inputs=(), layout="data", **options):
        entry = {
            "layout": layout,
            "mounted": [name for name, _ in inputs],
            "inputs_sha256": {
                name: hashlib.sha256(data).hexdigest() for name, data in inputs
            },
        }
        runs.append(entry)
        result = await original(code, inputs, layout, **options)
        entry["status"] = getattr(result, "status", None)
        return result

    runner.run = recorded_run
    tools = app.state.product_harness.chat_tools

    async def closed(owner, call, run_id):
        # The measurement never reaches the network; the call itself is still recorded.
        raise ToolFailure(
            "fetch_disabled" if call.name == "fetch" else "search_unavailable"
        )

    tools.tool_fetch = closed
    tools.tool_search = closed
    jobs = getattr(app.state, "memory_jobs", None)
    app.state.memory_jobs = None
    return runs, jobs


def write_auth(root) -> tuple[Path, str]:
    token = secrets.token_urlsafe(48)
    path = root / "principals.json"
    path.write_text(
        json.dumps(
            {
                "principals": [
                    {
                        "id": str(OWNER),
                        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                    }
                ]
            }
        )
    )
    path.chmod(0o600)
    return path, token


def fixture_assets(root) -> Path:
    """A minimal UI asset tree with a matching receipt (the browser UI is not measured)."""
    from apps.harness.assets import PIN, VERSION

    assets = root / "assets"
    assets.mkdir(exist_ok=True)
    index = b"<html><head></head><body>FILE_CODE_R1</body></html>"
    (assets / "index.html").write_bytes(index)
    (assets / "receipt.json").write_text(
        json.dumps(
            {
                "files": {"index.html": hashlib.sha256(index).hexdigest()},
                "source_pin": PIN,
                "version": VERSION,
            }
        )
    )
    return assets


def parse_sse(text):
    """Split an SSE body into (event, data) pairs; data is JSON when it parses."""
    frames = []
    for block in text.split("\n\n"):
        event, data = None, []
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data.append(line[6:])
        if not data:
            continue
        raw = "\n".join(data)
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = raw
        frames.append((event, payload))
    return frames


def answer_of(frames):
    parts = []
    for event, payload in frames:
        if event is None and isinstance(payload, dict):
            for choice in payload.get("choices") or ():
                content = (choice.get("delta") or {}).get("content")
                if isinstance(content, str):
                    parts.append(content)
    return "".join(parts)


def stored_bytes(store, kind, identifier):
    _, stream = store.open(OWNER, UUID(str(identifier)), kind)
    with stream:
        return stream.read()


def clip(text, *, tail=False):
    """Keep OUTPUT_KEEP characters: the head, or the tail for stderr (the error is last)."""
    text = text or ""
    if len(text) <= OUTPUT_KEEP:
        return text
    return "[cut]…" + text[-OUTPUT_KEEP:] if tail else text[:OUTPUT_KEEP] + "…[cut]"


def chat_body(case, uploads):
    messages = [{"role": role, "content": content} for role, content in case.history]
    messages.append({"role": "user", "content": case.prompt})
    body = {"messages": messages}
    if case.attach == "turn":
        body["attachments"] = [
            {"name": u["name"], "content": u["evidence"], "file_id": u["file_id"]}
            for u in uploads
        ]
    elif case.attach == "previous":
        # As context.js conversationFileIds: newest first, kept upload ids only.
        body["conversation_file_ids"] = [u["file_id"] for u in reversed(uploads)]
    return body


def run_case(case, inference, out_dir, *, ready_seconds=60.0, bind_literals=False):
    """Run one case on a freshly composed app; never raises (failures become finite codes)."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from apps.harness.main import compose
    from src.application.services.code_intent import work_name
    from apps.api.core.model_config import bind_special_literals
    from src.application.services.special_literals import reset_binding_for_tests

    recorder = Recorder(inference)
    row = {
        "case_id": case.case_id,
        "stratum": case.stratum,
        "language": case.language,
        "kind": case.kind,
        "attach": case.attach,
        "status": "ok",
        "failure": None,
        "uploads": [],
        "kept_files_after": None,
        "model_calls": recorder.model_calls,
        "proposed": recorder.proposed,
        "tool_results": [],
        "code_runs": [],
        "artifacts": [],
        "answer": "",
        "frames": [],
        "seconds": {},
    }
    started = time.monotonic()
    root = Path(tempfile.mkdtemp(prefix="file-code-r1-"))
    root.chmod(0o700)
    runs = []

    def fail(code):
        if row["status"] == "ok":
            row["status"], row["failure"] = "runtime_failure", code

    try:
        state = root / "state"
        state.mkdir(mode=0o700)
        token = os.environ["FILE_CODE_R1_TOKEN"]
        headers = {"Authorization": "Bearer " + token}
        # Live: record the special-literal binding as the API lifespan does, so a stale
        # configured model is refused exactly as on the stack. Offline: unrecorded.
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
                        code = (
                            (body.get("detail") or {}).get("code")
                            if isinstance(body.get("detail"), dict)
                            else None
                        )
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


def git(*args) -> str:
    try:
        return subprocess.run(
            ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unavailable"


def model_identity(model) -> dict:
    """The profile, the configured model name and SHA-256, and the special-literal binding.

    ``configured_sha256`` is read from the model configuration (the llama server does not
    report a digest); ``stale_roles`` lists the roles whose configured SHA-256 differs from
    the one the special-literal list was generated for. A live run refuses a stale binding.
    """
    from apps.api.core import model_config
    from apps.api.core.deployment import active_profile
    from src.application.services.special_literals import (
        BOUND_MODEL_SHA256,
        stale_bindings,
    )

    profile = active_profile()
    try:
        configured_profile = model_config.get_model_profile(profile)
        name = configured_profile.get("name") or configured_profile.get("model_id")
    except Exception as error:
        name = "unavailable:" + type(error).__name__
    try:
        configured = model_config.get_model_digests()
    except Exception:
        configured = None
    return {
        "model": model,
        "profile": profile,
        "name": name if model == "live" else "scripted oracle (offline dry run)",
        "configured_name": name,
        "configured_sha256": (configured or {}).get("core"),
        "bound_sha256": BOUND_MODEL_SHA256.get(profile),
        "stale_roles": list(
            tuple(BOUND_MODEL_SHA256)
            if configured is None
            else stale_bindings(configured)
        ),
    }


HASH_CELL = re.compile(r"`([0-9a-f]{64})`")


def adr_registration(path=None) -> dict:
    """The digests the ADR-222 §8.1 tables register (corpus, strata, registered files)."""
    text = (path or ROOT / ADR_PATH).read_text(encoding="utf-8")
    section = text.split("### 8.1", 1)[-1].split("### 8.2", 1)[0]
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
    """Where the run's corpus, strata or registered-file digests differ from ADR-222 §8.1."""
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


def file_code_identity() -> dict:
    """Digests of the ADR-222 host text the model reads on file turns."""
    from apps.harness.inference import FILE_CODE_POLICY_LINE
    from src.application.services.tool_registry import (
        FILE_CODE_DESCRIPTION,
        FILE_CODE_RUN_SECONDS,
    )

    return {
        "file_code_description_sha256": sha256_text(FILE_CODE_DESCRIPTION),
        "file_code_policy_line_sha256": sha256_text(FILE_CODE_POLICY_LINE),
        "file_code_run_seconds": FILE_CODE_RUN_SECONDS,
    }


def metadata(args, env, inherited, registration) -> dict:
    from benchmarks.scripts.tpe2_production_o2 import request_identity
    from src.infrastructure.code_sandbox import DEFAULT_VENV, readiness

    venv = str(DEFAULT_VENV)
    ready, reason = readiness(venv)
    meta = {
        "runner": "benchmarks/scripts/file_code_r1.py",
        "round": corpus.ROUND,
        "adr": "ADR-222 §8",
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "git_head": git("rev-parse", "HEAD"),
        "git_status_porcelain": git("status", "--porcelain").splitlines(),
        "path": (
            "apps.harness.main.compose (fresh state root per case) + TestClient: "
            "POST /attachments/extract (kept upload) then POST /chat/stream "
            "(AgentLoop engine=o3, real ToolRegistry, real CodeRunner, real ArtifactStore)"
        ),
        "engine": args.engine,
        "o3_text_with_calls": args.o3_text_with_calls,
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
            path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest()
            for path in REGISTERED_FILES
        },
        "cases": None,
        "python": platform.python_version(),
        "retries": 0,
    }
    meta["adr_registration_mismatches"] = registration_mismatches(meta)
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
    from benchmarks.file_code.oracle import ScriptedModel, oracle_script

    return lambda case: ScriptedModel(oracle_script(case))


def live_refusal(meta) -> str | None:
    """Why a live run must not start: a digest differs from ADR-222 §8.1, or the binding is stale."""
    if meta["adr_registration_mismatches"]:
        return "registration differs from ADR-222 §8.1: " + ",".join(
            meta["adr_registration_mismatches"]
        )
    if meta["model"]["stale_roles"]:
        return "special_literals_stale: " + ",".join(meta["model"]["stale_roles"])
    return None


def write_result(out_dir, meta, rows) -> dict:
    scored = scorer.score(rows, out_dir)
    result = {
        "metadata": meta,
        "summary": summarize(rows, scored),
        "gates": scored["gates"],
        "verdicts": scored["verdicts"],
    }
    (out_dir / RESULT_NAME).write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return result


def run(args, inference_for=None) -> dict:
    """Run the selected cases and write the outputs; returns the result document."""
    out_dir = args.output_dir
    if out_dir.exists() and any(out_dir.iterdir()):
        raise SystemExit(f"output directory must be empty: {out_dir}")
    inference_for = inference_for or default_inference(args.model)
    registration = corpus.registration()
    chosen = select(args)
    with tempfile.TemporaryDirectory(prefix="file-code-r1-auth-") as secret:
        auth, token = write_auth(Path(secret))
        env = measured_env(auth, args.o3_text_with_calls)
        with measured_environment({**env, "FILE_CODE_R1_TOKEN": token}) as inherited:
            meta = metadata(args, env, inherited, registration)
            meta["cases"] = [case.case_id for case in chosen]
            refusal = live_refusal(meta) if args.model == "live" else None
            if refusal:
                raise SystemExit(refusal)
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / META_NAME).write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            rows = []
            with (out_dir / ROWS_NAME).open("w", encoding="utf-8") as handle:
                for index, case in enumerate(chosen, 1):
                    row = run_case(
                        case,
                        inference_for(case),
                        out_dir,
                        ready_seconds=args.ready_seconds,
                        bind_literals=args.model == "live",
                    )
                    rows.append(row)
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                    handle.flush()
                    print(
                        f"progress={index}/{len(chosen)} case={case.case_id} "
                        f"status={row['status']} seconds={row['seconds'].get('total')}",
                        flush=True,
                    )
    meta["finished_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    return write_result(out_dir, meta, rows)


def score_only(out_dir) -> dict:
    """Score a run that stopped before writing its result, from its JSONL as is.

    A last line cut by the stop is dropped and counted; every registered case without a row
    fails the gates that count it. Nothing is run again and an existing result is kept.
    """
    out_dir = Path(out_dir)
    if (out_dir / RESULT_NAME).exists():
        raise SystemExit(f"result already written: {out_dir / RESULT_NAME}")
    rows_path = out_dir / ROWS_NAME
    if not rows_path.is_file():
        raise SystemExit(f"no rows to score: {rows_path}")
    rows, unreadable = [], 0
    for line in rows_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            unreadable += 1
    meta_path = out_dir / META_NAME
    meta = (
        json.loads(meta_path.read_text(encoding="utf-8"))
        if meta_path.is_file()
        else {"metadata_missing": True}
    )
    meta["score_only"] = {
        "scored_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "rows": len(rows),
        "unreadable_lines": unreadable,
        "scorer_sha256": hashlib.sha256(
            (ROOT / "benchmarks/file_code/scorer.py").read_bytes()
        ).hexdigest(),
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
    parser.add_argument("--ready-seconds", type=float, default=60.0)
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
    ):
        parser.error(
            "the registered live run is the whole corpus with --o3-text-with-calls continue"
        )
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.score_only is not None:
        result = score_only(args.score_only)
        print(
            json.dumps(
                {"summary": result["summary"], "gates": result["gates"]},
                ensure_ascii=False,
            )
        )
        return 0
    if args.plan:
        registration = corpus.registration()
        print(
            json.dumps(
                {
                    "corpus_sha256": registration["corpus_sha256"],
                    "strata_sha256": registration["strata_sha256"],
                    "cases": [c.case_id for c in select(args)],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    result = run(args)
    print(
        json.dumps(
            {"summary": result["summary"], "gates": result["gates"]}, ensure_ascii=False
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
