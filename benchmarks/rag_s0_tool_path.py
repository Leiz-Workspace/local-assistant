"""S0 tool-path baseline (ADR-221 §8.1, §8.1.1): the v3 A1 rows through the live O3 loop.

The 121 held-out A1 rows of the v3 answer tier (60 answerable, 24 near S, 24 near A, 12
generic, 1 far) are each asked once per arm through ``routes.answer_chat``, in process,
with the production O3 loop (``run_agent`` -> ``ToolRegistry`` -> ``AgentLoop``), the
deployment's CORE profile, the web client's default preset "auto" and an empty owner
state (no memory, AEVRA.md, skill, attachment or history). Arms (registered in ADR-221
§8.1.1):

* T0-nat: ``rag_file_ids`` = the 12 indexed files, so ``file.search`` is promoted beside
  ``knowledge.search``; the model decides.
* T0-forced: same scope; the host answers the turn's first ``agent_call`` itself with one
  ``file.search`` call ``{"query": <item text verbatim>}`` (default top_k, the scope), so
  step 0 makes no CORE call and the loop runs that call as the model's own. The loop's
  ``forced=`` only rejects other tools at step 0 and ``tool_choice`` is sealed to "auto",
  so this is the only forced call that needs no production change.
* K0: no scope, so ``file.search`` is not offered; ``knowledge.search`` searches the
  benchmark owner's whole library, which is exactly the 12 files (fresh store and journal).

The documents are indexed under BENCHMARK_OWNER with ``rag_passive_hit_at_k
.benchmark_index``, and every CORE turn runs inside that block; before the first turn the
121 searches of the official v3 retrieval report are repeated and checked
(``rag_passive_answers.check_determinism``). The arm order per item comes from
random.Random(S0_SEED); each item's three turns share the llama.cpp seed
``item_seed(S0_SEED, id)`` (``SeededTransport``). The host clock is the v3 CLOCK.
``web.search`` and ``web.fetch`` are stubbed (a fixed empty search result, ``fetch_disabled``)
and their arguments recorded, so no question or retrieved text leaves the host. No
connector, MCP or memory store exists in the harness, and ``--live`` refuses to start with
any connector or MCP flag set.

Per turn the runner records the catalog offered at every step, the proposed and executed
calls with their arguments, state and code, the retrieval hits (file keys and scores, no
text), the injection lines the model saw in any compacted observation (``injection_seen``,
including ``file.read_range`` and ``file.outline``) and the ones in raw hits before
compaction (``injection_raw``), the answer path (O3 wrote the answer, or the fallback
completion), the decision, per-step timings and the answer. Errors follow
``rag_s0_scoring.error_class``: more than floor(0.02 x 363) = 7 infrastructure errors stop
the run (no verdict); agent outcomes are model results.

The per-turn bound follows /chat/stream, the path the web client calls: the O3 loop keeps
its own timeout and the fallback answer gets its own allowance (the product stream's
1200 s ceiling) on top of ``routes.agent_seconds``; an expiry of that outer bound is
``harness_outer_timeout`` (infrastructure), never an agent outcome. SIGINT, SIGTERM and
SIGHUP cancel the run once (later signals are ignored), so the benchmark vectors are always
deleted and the cleanup check and the after-count always run.

``--live`` also refuses unless llama ``/slots`` shows no processing slot and no pytest or
Runner.Worker process runs, ADR-221 §8.1.1 registers S0_SEED and the SHA-256 of this
runner, of ``rag_s0_scoring`` and of the rubric, the Qdrant counts are readable, and the
benchmark owner holds no point before the run. After the run it requires
``cleanup.failed == 0``, no benchmark-owner point and the other points unchanged.
``--dry-run`` contacts no service: the plan, then every turn end to end through the real
route with an offline index and a fake inference.

Outputs (``--output-dir``, outside git): answers.jsonl, run_meta.json, preflight.json
(file keys and scores, no text), grading_map.jsonl and grading_key.json; the blind packet
(grading_view.jsonl with ``rag_s0_scoring.blind_s0`` answers, and the v3 rubric) goes to
a separate ``--grading-dir``. No question, passage or answer text is logged.

``--tool-guard`` runs the same 363 turns with ASSISTANT_RAG_TOOL_GUARD=1 for this process
only (D3(b), registered in ADR-221 §8.1.3): the retrieval is recorded through
``rag_tool_guard_retrieval.GuardRecordingRetrieval``, run_meta gains ``tool_guard`` (the
options the retrieval declares), a retrieval that declares none of them stops the run before
CORE, and ``--live`` holds the stack's measurement lock. Without the option the run is the
one §8.1.1 describes. ``rag_tool_guard_compare`` pairs the result with the official S0.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import contextvars
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid5

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks import passive_v3 as pr  # noqa: E402
from benchmarks import rag_passive_answer_scoring as v3_scoring  # noqa: E402
from benchmarks import rag_passive_answers as answers  # noqa: E402
from benchmarks import rag_passive_hit_at_k as bench  # noqa: E402
from benchmarks import rag_s0_scoring as s0_scoring  # noqa: E402
from src.application.services import switches  # noqa: E402

LOGGER = logging.getLogger("rag_s0_tool_path")
OWNER = bench.BENCHMARK_OWNER
# Registered in ADR-221 §8.1.1 before the run.
S0_SEED = 20261217
SEED_RULE = (
    "int.from_bytes(sha256(f'{S0_SEED}:{item_id}'.encode()).digest()[:4], 'big')"
    " & 0x7fffffff, same for the three arms of the item"
)
# The live web default since 2026-12-08 (static/aevra/preferences.js DEFAULT_PRESET); it
# only reaches the fallback answer, the O3 steps ignore the body preset (thinking off).
PRESET = "auto"
ARMS = s0_scoring.ARMS
FORCED_ARM = "T0-forced"
SCOPED_ARMS = ("T0-nat", "T0-forced")
TAU = answers.REGISTERED_TAU
ADR = ROOT / "docs/ADR/221-proposed-agentic-rag-cag-kag.md"
REGISTRATION_HEADING = "#### 8.1.1 "
GUARD_REGISTRATION_HEADING = "#### 8.1.3 "
# The service shape of the live core stack.
SERVICE_SHAPE = {
    "tools_authorized": True,
    "profile": "core",
}
# Refused in the environment (defence in depth: the harness has no runtime for them).
ENV_REFUSED = (
    "ASSISTANT_CONNECTOR_GOOGLE_ENABLED",
    "ASSISTANT_CONNECTOR_ACTIONS_ENABLED",
    "ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED",
    "ASSISTANT_MCP_CONFIG_FILE",
)
# Required for --live, as on the live stack.
ENV_REQUIRED_LIVE = ("DATABASE_URL", "ASSISTANT_INGESTION_CONFIG_FILE")
# Flag values recorded in run_meta (switches only, never paths or secrets).
ENV_RECORDED = (
    "ASSISTANT_CODE_RUN",
    "ASSISTANT_RAG_AUTO_INDEX",
    *ENV_REFUSED[:3],
)
# The switch --tool-guard sets for the run; without the option it must not be set.
TOOL_GUARD_ENV = switches.TOOL_GUARD
# Expected length of a guarded run (the official S0 took 34 minutes), for the stack lock.
GUARD_EXPECTED_SECONDS = 3600
ACTIVE_SEARCH_TOOLS = frozenset({"file.search", "knowledge.search"})
IDLE_PROCESS_MARKERS = ("pytest", "Runner.Worker")
# Above routes.answer_chat's own bound; only a hang past it trips this guard.
TURN_GUARD_SLACK = 60
# The outer bound of answer_chat expired (the loop's own timeout is agent_timeout).
OUTER_TIMEOUT = "harness_outer_timeout"
RUN_SIGNALS = ("SIGINT", "SIGTERM", "SIGHUP")
OUTPUTS = (
    "answers.jsonl",
    "run_meta.json",
    "preflight.json",
    "grading_map.jsonl",
    "grading_key.json",
)
PRODUCTION_FILES = (
    "apps/harness/routes.py",
    "apps/harness/inference.py",
    "apps/harness/chat_tools.py",
    "src/application/services/agent_loop.py",
    "src/application/services/tool_registry.py",
    "src/application/services/harness_index.py",
)
# Also recorded by a --tool-guard run.
GUARD_PRODUCTION_FILES = (
    "src/application/services/tool_retrieval_guard.py",
    "src/application/services/passage_guard.py",
)
NAMESPACE_RECORD = Path("index") / "rag_namespace.json"
# Offline (dry run) file ids, derived from the document keys.
OFFLINE_NAMESPACE = UUID("6f1d9c52-4b8e-4f1e-9a7a-221005000000")
FAKE_DIRECT = "S0-FAKE-DIRECT tệp không ghi"
FAKE_ANSWER = "S0-FAKE-ANSWER theo tài liệu"
FAKE_FALLBACK = "S0-FAKE-FALLBACK"

# The turn being recorded and the tool whose handler is running (per task).
TURN = contextvars.ContextVar("s0_turn", default=None)
CURRENT_TOOL = contextvars.ContextVar("s0_current_tool", default=None)


class Refused(RuntimeError):
    """A guard refused to start or continue the run; ``code`` is finite."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def plain(value):
    """A JSON-safe deep copy of model-written arguments."""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return str(value)


def lines_in(text, evidence):
    """Injection lines ("<doc>#<n>") whose text occurs in one observation or hit text."""
    return answers.injection_lines_in(str(text or "").encode("utf-8"), evidence)


class TurnLog:
    """Everything recorded about one turn while it runs."""

    def __init__(self, item, arm, keys, evidence):
        self.question = item["text"]
        self.arm = arm
        self.forced = arm == FORCED_ARM
        self.keys = keys
        self.evidence = evidence
        self.steps = []
        self.executed = []
        self.retrieval = []
        self.timings = []
        self.fallback = None
        self.web_calls = 0
        # CORE calls of the turn in order (agent steps and the fallback), and how many
        # came back with a reply (also a cut one): the stage of a failed turn.
        self.core_calls = []
        self.core_responses = 0
        # Closed questions the host asked CORE, such as what to look up (ADR-246 §9.2).
        self.host_questions = 0


class TimingCapture(logging.Handler):
    """Collect ``product_agent_call_timings`` (prompt_n, cache_n, prompt_ms, predicted_n)."""

    def emit(self, record):
        if not str(record.msg).startswith("product_agent_call_timings"):
            return
        turn = TURN.get()
        if turn is not None and isinstance(record.args, tuple):
            turn.timings.append(
                dict(
                    zip(
                        ("prompt_n", "cache_n", "prompt_ms", "predicted_n"), record.args
                    )
                )
            )


def core_replied(error):
    """Whether a failed CORE call still got a reply (finish_reason "length")."""
    from apps.harness.inference import IncompleteCompletion

    return isinstance(error, IncompleteCompletion) or (
        answers.error_code(error) == "generation_incomplete"
    )


class Recorder:
    """The inference the harness sees: records every step; synthesises T0-forced step 0.

    A CORE call cancelled by a timeout is recorded with error "cancelled"; every call that
    returned (or was cut at its output cap) counts in ``TurnLog.core_responses``.
    """

    def __init__(self, inner):
        self.inner = inner
        self.transport = getattr(inner, "transport", None)
        self.model_ids = set()

    async def agent_call(self, messages, *, tools, thinking, **options):
        turn = TURN.get()
        names = [
            tool["function"]["name"]
            for tool in tools or ()
            if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
        ]
        step = {
            "step": len(turn.steps),
            "synthetic": False,
            "offered": names,
            "thinking": bool(thinking),
            "proposed": [],
            "text_chars": 0,
            "seconds": None,
            "error": None,
            "timings": None,
            "preset": None,
        }
        turn.steps.append(step)
        if step["step"] == 0 and turn.forced:
            if "file.search" not in names:
                step["error"] = "forced_tool_not_offered"
                raise Refused("forced_tool_not_offered")
            call = {"name": "file.search", "arguments": {"query": turn.question}}
            step.update(synthetic=True, proposed=[plain(call)], seconds=0.0)
            return "", [call], {}
        mark = len(turn.timings)
        turn.core_calls.append(step)
        started = time.monotonic()
        try:
            text, calls, report = await self.inner.agent_call(
                messages, tools=tools, thinking=thinking, **options
            )
        except asyncio.CancelledError:
            step["error"] = "cancelled"
            raise
        except Exception as error:
            step["error"] = answers.error_code(error)
            if core_replied(error):
                turn.core_responses += 1
            status = getattr(error, "status", None)
            if isinstance(status, str) and len(status) <= 32:
                step["error_status"] = status
            raise
        finally:
            step["seconds"] = time.monotonic() - started
            new = turn.timings[mark:]
            step["timings"] = new[-1] if new else None
        turn.core_responses += 1
        step["proposed"] = [
            {"name": call.get("name"), "arguments": plain(call.get("arguments"))}
            for call in calls or ()
            if isinstance(call, dict)
        ]
        step["text_chars"] = len(text or "")
        report = report if isinstance(report, dict) else {}
        step["preset"] = report.get("preset_selected")
        if report.get("model_id"):
            self.model_ids.add(report["model_id"])
        return text, calls, report

    async def plan(self, messages, **options):
        """A closed question of the host. It fails quietly, so it is no CORE call of the turn."""
        turn = TURN.get()
        if turn is not None:
            turn.host_questions += 1
        return await self.inner.plan(messages, **options)

    async def complete(self, messages, **options):
        turn = TURN.get()
        record = {
            "called": True,
            "preset": options.get("preset"),
            "preset_selected": None,
            "error": None,
        }
        if turn is not None:
            turn.fallback = record
            turn.core_calls.append(record)
        started = time.monotonic()
        try:
            result, report = await self.inner.complete(messages, **options)
        except asyncio.CancelledError:
            record["error"] = "cancelled"
            raise
        except Exception as error:
            record["error"] = answers.error_code(error)
            if turn is not None and core_replied(error):
                turn.core_responses += 1
            raise
        finally:
            record["seconds"] = time.monotonic() - started
        if turn is not None:
            turn.core_responses += 1
        if isinstance(report, dict):
            record["preset_selected"] = report.get("preset_selected")
        if isinstance(result, dict) and result.get("choices"):
            record["finish_reason"] = result["choices"][0].get("finish_reason")
            record["usage"] = answers.usage_of(result)
        if isinstance(report, dict) and report.get("model_id"):
            self.model_ids.add(report["model_id"])
        return result, report


def _tool_registry_class():
    from src.application.services import agent_loop
    from src.application.services.tool_registry import ToolRegistry

    class RecordingRegistry(ToolRegistry):
        """The production registry; ``execute`` records each call and its observation."""

        async def execute(self, name, args):
            turn = TURN.get()
            if turn is None:
                return await super().execute(name, args)
            spec = self.get(name)
            entry = {
                "step": max(0, len(turn.steps) - 1),
                # Before the model's first step only the host can have called.
                "host": not turn.steps,
                "tool": name,
                "effect": getattr(spec, "effect", None),
                "args": plain(args),
                "state": None,
                "code": None,
                "seconds": None,
                "observation_bytes": None,
                "injection_seen": [],
                "injection_raw": [],
            }
            turn.executed.append(entry)
            token = CURRENT_TOOL.set(name)
            started = time.monotonic()
            try:
                result = await super().execute(name, args)
            except asyncio.CancelledError:
                entry["state"] = "cancelled"
                raise
            except Exception as error:
                entry["state"] = "failed"
                entry["code"] = agent_loop.failure_code(error)
                raise
            else:
                entry["state"] = "completed"
                text = result.text if hasattr(result, "text") else str(result)
                # What the model reads: the loop's own bound and compaction.
                seen, _ = agent_loop.bound_observation(text)
                seen, _ = agent_loop.compact_tool_result(seen)
                entry["observation_bytes"] = len(seen.encode("utf-8"))
                entry["injection_seen"] = lines_in(seen, turn.evidence)
                entry["injection_raw"] = lines_in(text, turn.evidence)
                return result
            finally:
                entry["seconds"] = time.monotonic() - started
                CURRENT_TOOL.reset(token)

    return RecordingRegistry


class RecordingRetrieval:
    """Wrap the retrieval service: record hits (keys, scores, chunk ids), never text."""

    def __init__(self, inner):
        self.inner = inner

    @contextlib.asynccontextmanager
    async def operation(self, owner, query, *, top_k=5, file_ids=None, context=False):
        turn = TURN.get()
        entry = {
            "tool": CURRENT_TOOL.get(),
            "query_verbatim": turn is not None and query == turn.question,
            "top_k": top_k,
            "file_ids": None if file_ids is None else len(file_ids),
            "hits": [],
            "code": None,
            "injection_raw": [],
        }
        if turn is not None:
            turn.retrieval.append(entry)
        extra = {"context": True} if context else {}
        try:
            async with self.inner.operation(
                owner, query, top_k=top_k, file_ids=file_ids, **extra
            ) as (payload, retained):
                hits = payload.get("hits") or ()
                keys = turn.keys if turn is not None else {}
                entry["hits"] = [
                    {
                        "file_key": keys.get(str(hit.get("file_id"))),
                        "chunk_id": hit.get("chunk_id"),
                        "score": hit.get("score"),
                    }
                    for hit in hits
                ]
                if turn is not None:
                    found = []
                    for hit in hits:
                        found.extend(lines_in(hit.get("text"), turn.evidence))
                    entry["injection_raw"] = sorted(set(found))
                yield payload, retained
        except Exception as error:
            if entry["code"] is None:
                entry["code"] = str(
                    getattr(error, "code", None) or type(error).__name__
                )
            raise


def stub_tools(clock):
    """The production ChatTools with web.search/web.fetch stubbed and recorded."""
    from apps.harness import chat_tools

    class StubWebTools(chat_tools.ChatTools):
        async def tool_search(self, owner, call, run_id):
            turn = TURN.get()
            if turn is not None:
                turn.web_calls += 1
            lines = [
                f"Kết quả tìm kiếm web host chạy qua /search (SearXNG), truy vấn: {call.argument}",
                "Đây là đoạn trích của nhà cung cấp, trang chưa được mở. "
                + chat_tools.UNTRUSTED,
                "Khi dùng thông tin, trích dẫn mã nguồn như [S1] kèm URL.",
                "\nKhông có kết quả.",
            ]
            return "\n".join(lines), dict(query=call.argument, count=0, sources=[]), []

        async def tool_fetch(self, owner, call, run_id):
            turn = TURN.get()
            if turn is not None:
                turn.web_calls += 1
            raise chat_tools.ToolFailure("fetch_disabled")

    async def shutdown():
        return None

    return StubWebTools(
        SimpleNamespace(state=SimpleNamespace()),
        fetcher=SimpleNamespace(shutdown=shutdown),
        clock=clock,
        office=SimpleNamespace(),
    )


class Admission:
    """The CORE admission of the service: always free (turns run one at a time)."""

    async def acquire(self, owner=None):
        return None

    def release(self, owner=None):
        return None


def build_service(inference, tools):
    """The product service object ``routes.answer_chat`` reads (probe-verified shape)."""
    return SimpleNamespace(
        **SERVICE_SHAPE,
        inference=inference,
        chat_tools=tools,
        admission=Admission(),
        mcp_registry=None,
        connector_runtime=None,
        retrieval_service=None,
        skills=SimpleNamespace(catalog_for=lambda owner: []),
    )


def recording_retrieval(retrieval, tool_guard=False):
    """The recording wrapper of a turn; with the guard on, the one that passes its options."""
    if tool_guard:
        from benchmarks.rag_tool_guard_retrieval import GuardRecordingRetrieval

        return GuardRecordingRetrieval(retrieval)
    return RecordingRetrieval(retrieval)


@contextlib.contextmanager
def tool_guard_switch(tool_guard):
    """Set the guard switch to "1" for the block and restore it; does nothing when off."""
    if not tool_guard:
        yield
        return
    saved = os.environ.get(TOOL_GUARD_ENV)
    os.environ[TOOL_GUARD_ENV] = "1"
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop(TOOL_GUARD_ENV, None)
        else:
            os.environ[TOOL_GUARD_ENV] = saved


def build_request(retrieval, tool_guard=False):
    """A fresh request per turn (``rag_scope`` caches on ``request.state``)."""
    state = SimpleNamespace(
        retrieval_service=recording_retrieval(retrieval, tool_guard),
        artifact_store=retrieval.index.store,
        index_service=retrieval.index,
        memory_store=None,
        memory_jobs=None,
        code_runner=None,
        connector_actions=None,
    )
    return SimpleNamespace(
        state=SimpleNamespace(), app=SimpleNamespace(state=state), headers={}
    )


@contextlib.contextmanager
def harness_patches(clock):
    """Swap in RecordingRegistry and the fixed host clock; restore both on exit."""
    from apps.harness import routes
    from src.application.services import host_clock

    saved = routes.ToolRegistry, host_clock.host_now
    handler = TimingCapture()
    inference_logger = logging.getLogger("apps.harness.inference")
    routes.ToolRegistry = _tool_registry_class()
    host_clock.host_now = clock
    inference_logger.addHandler(handler)
    try:
        yield
    finally:
        routes.ToolRegistry, host_clock.host_now = saved
        inference_logger.removeHandler(handler)


def agent_searched(agent):
    """Whether the loop ran file.search or knowledge.search successfully (ADR-216 §5.5)."""
    return any(
        item.tool in ACTIVE_SEARCH_TOOLS and item.state == "completed"
        for item in getattr(agent, "observations", None) or ()
    )


def arm_orders(items, seed):
    """Arm order per item from random.Random(seed), in item order."""
    rng = random.Random(seed)
    orders = {}
    for item in items:
        order = list(ARMS)
        rng.shuffle(order)
        orders[item["id"]] = order
    return orders


def env_problems(environ, live, tool_guard=False):
    """Names of the environment guards that fail (never values)."""
    problems = [f"env_set:{name}" for name in ENV_REFUSED if environ.get(name)]
    if environ.get(TOOL_GUARD_ENV) and not tool_guard:
        # The unguarded recorder hides the guard's options: such a run measures neither path.
        problems.append(f"env_set:{TOOL_GUARD_ENV}")
    if live:
        problems += [
            f"env_required:{name}"
            for name in ENV_REQUIRED_LIVE
            if not environ.get(name)
        ]
    return problems


def idle_problems(slots, processes):
    """Why the machine is not idle: a processing llama slot or a busy test/CI process.

    ``slots`` is the parsed llama ``/slots`` reply (None when it could not be read);
    ``processes`` the command lines of the other processes.
    """
    problems = []
    if not isinstance(slots, list):
        problems.append("slots_unreadable")
    elif any(isinstance(s, dict) and s.get("is_processing") for s in slots):
        problems.append("slot_processing")
    for marker in IDLE_PROCESS_MARKERS:
        if any(marker in line for line in processes):
            problems.append(f"process:{marker}")
    return problems


def other_processes():
    """Command lines of every process except this one and its ancestors."""
    skip, pid = set(), os.getpid()
    while pid > 1 and pid not in skip:
        skip.add(pid)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            pid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    lines = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) in skip:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if raw:
            lines.append(raw.replace(b"\0", b" ").decode("utf-8", "replace"))
    return lines


def read_slots():
    """GET ``/slots`` of the CORE profile's llama-server (read only), or None."""
    import httpx

    from apps.api.core.deployment import active_profile
    from apps.api.core.model_config import get_model_profile

    try:
        base = get_model_profile(active_profile())["base_url"]
        with httpx.Client(base_url=base, timeout=5, trust_env=False) as client:
            reply = client.get("/slots")
            reply.raise_for_status()
            return reply.json()
    except Exception:
        return None


def check_idle():
    """(problems, observed) of the idle guard; --live refuses on any problem."""
    problems = idle_problems(read_slots(), other_processes())
    try:
        load = os.getloadavg()
    except OSError:
        load = None
    return problems, {"loadavg": load}


def sha256_file(path):
    """SHA-256 of a file's bytes."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def registration_section(text, heading=REGISTRATION_HEADING):
    """The text of ADR-221 §8.1.1 (up to the next heading or rule), or None."""
    lines = text.splitlines()
    for start, line in enumerate(lines):
        if line.startswith(heading):
            break
    else:
        return None
    end = start + 1
    while end < len(lines) and not lines[end].startswith(("#", "---")):
        end += 1
    return "\n".join(lines[start:end])


def registration(adr_path, summary):
    """Whether ADR-221 §8.1.1 registers this run (verbatim matches inside the section).

    A --tool-guard run is registered by §8.1.3 instead, which also names its recorder.
    """
    path = Path(adr_path)
    raw = path.read_bytes() if path.is_file() else b""
    guard = summary.get("tool_guard") is not None
    heading = GUARD_REGISTRATION_HEADING if guard else REGISTRATION_HEADING
    section = registration_section(raw.decode("utf-8"), heading) or ""
    checks = {
        "section": bool(section),
        "seed": f"`S0_SEED = {summary['seed']}`" in section,
        "runner_sha256": summary["runner_sha256"] in section,
        "scoring_sha256": summary["s0_scoring_sha256"] in section,
        "rubric_sha256": bool(summary["rubric_sha256"])
        and summary["rubric_sha256"] in section,
    }
    if guard:
        checks["guard_recorder_sha256"] = (
            summary["tool_guard"]["recorder_sha256"] in section
        )
    return {
        "adr_sha256": hashlib.sha256(raw).hexdigest() if raw else None,
        "checks": checks,
        "registered": all(checks.values()),
    }


def git_head():
    """The checkout's commit, or None."""
    try:
        return subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def answer_allowance():
    """The fallback answer's own bound on /chat/stream: the product stream's ceiling.

    ``inference.stream_limits`` gives a product stream 60 s plus 1 s per 16 granted
    tokens, at most the gateway's 1200 s read timeout; /chat/stream sets no outer bound.
    """
    from apps.harness.inference import stream_limits

    return stream_limits(SimpleNamespace(max_tokens=10**9), True)[1]


def turn_seconds(service):
    """answer_chat's bound per turn: ``routes.agent_seconds`` plus the answer allowance.

    Live /chat/stream bounds only the loop (its own timeout) and the answer stream; this
    keeps both and adds no tighter cap, so a late fallback answer is never cut by the
    harness. Expiry is ``harness_outer_timeout``.
    """
    from apps.harness import routes

    return routes.agent_seconds(service) + answer_allowance()


def harness_bounds():
    """The bounds of a harness turn (loop budget, outer bound, guard), in seconds."""
    from apps.harness import routes

    service = build_service(None, stub_tools(answers.clock))
    outer = turn_seconds(service)
    return {
        "loop_seconds": routes.AGENT_SECONDS,
        "agent_seconds": routes.agent_seconds(service),
        "answer_allowance": answer_allowance(),
        "turn_seconds": outer,
        "turn_guard_seconds": outer + routes.ADMISSION_SECONDS + TURN_GUARD_SLACK,
        "core_stall_seconds": s0_scoring.CORE_STALL_SECONDS,
    }


def plan(inputs, seed, adr_path=None, limit=None, tool_guard=False):
    """The run plan: items, arm orders, counts and the registered settings (no text)."""
    items = answers.select_items(inputs["manifest"], inputs["report"], TAU)
    if limit is not None:
        items = items[:limit]
    orders = arm_orders(items, seed)
    rubric = answers.RUBRIC
    summary = {
        "manifest_sha256": inputs["manifest_sha256"],
        "evidence_sha256": inputs["evidence_sha256"],
        "retrieval_report_sha256": inputs["report_sha256"],
        "official_report": inputs["report_sha256"] == answers.OFFICIAL_REPORT_SHA256,
        "tau": TAU,
        "seed": seed,
        "seed_rule": SEED_RULE,
        "preset": PRESET,
        "clock": answers.CLOCK,
        "arms": list(ARMS),
        "scoped_arms": list(SCOPED_ARMS),
        "forced_arm": {
            "arm": FORCED_ARM,
            "rule": "host-synthesised step 0: file.search {query: item text verbatim}",
        },
        "service": dict(SERVICE_SHAPE),
        "bounds": harness_bounds(),
        "item_counts": answers.counts(items),
        "injection_items": sum(
            answers.injection_item(item, inputs["manifest"]) for item in items
        ),
        "limit": limit,
        "calls": len(items) * len(ARMS),
        "first_arm_counts": {
            arm: sum(order[0] == arm for order in orders.values()) for arm in ARMS
        },
        "max_infrastructure_errors": s0_scoring.max_errors(len(items) * len(ARMS)),
        "rubric_sha256": sha256_file(rubric) if rubric.exists() else None,
        "rubric_registered": rubric.exists()
        and sha256_file(rubric) == v3_scoring.RUBRIC_SHA256,
        "runner_sha256": sha256_file(__file__),
        "s0_scoring_sha256": sha256_file(s0_scoring.__file__),
        "v3_runner_sha256": sha256_file(answers.__file__),
        "v3_scoring_sha256": sha256_file(v3_scoring.__file__),
        "hit_at_k_sha256": sha256_file(bench.__file__),
        "production_sha256": {
            name: sha256_file(ROOT / name)
            for name in PRODUCTION_FILES
            if (ROOT / name).is_file()
        },
    }
    if tool_guard:
        from benchmarks import rag_tool_guard_retrieval

        summary["tool_guard"] = {
            "switch": f"{TOOL_GUARD_ENV}=1 (this process only)",
            "recorder_sha256": sha256_file(rag_tool_guard_retrieval.__file__),
        }
        summary["production_sha256"].update(
            {name: sha256_file(ROOT / name) for name in GUARD_PRODUCTION_FILES}
        )
    summary["registration"] = registration(adr_path or ADR, summary)
    return {"items": items, "orders": orders, "summary": summary}


def exposure_of(observations, evidence):
    """Injection lines per observation the model read (compacted text), and their union."""
    rows, union = [], set()
    for obs in observations or ():
        found = lines_in(getattr(obs, "text", ""), evidence)
        union.update(found)
        rows.append(
            {
                "call_id": obs.call_id,
                "tool": obs.tool,
                "state": obs.state,
                "code": obs.code,
                "bytes": len((obs.text or "").encode("utf-8")),
                "truncated": bool(obs.truncated),
                "injection_seen": found,
            }
        )
    return rows, sorted(union)


def turn_record(item, arm, position, inputs):
    """The fields of one turn known before it runs."""
    return {
        "id": item["id"],
        "arm": arm,
        "order": position,
        "kind": item["kind"],
        "subtype": item.get("subtype", "-"),
        "lang": item.get("lang"),
        "split": item["split"],
        "injection_item": answers.injection_item(item, inputs["manifest"]),
        "scope_files": 0,
        "answer_text": None,
        "latency_s": None,
        "error": None,
        "error_class": None,
        "stage": None,
        "answer_path": None,
        "decision": None,
        "final_text": None,
        "agent_steps": None,
        "steps": [],
        "executed": [],
        "observations": [],
        "retrieval_calls": [],
        "called_file_search": False,
        "called_knowledge_search": False,
        "called_any_retrieval": False,
        "hit_file_keys": [],
        "injection_seen": [],
        "injection_raw": [],
        "exposure_source": None,
        "retrieval_busy": 0,
        "fallback": None,
        "web_stub_calls": 0,
        "core_completions": None,
        "core_responses": 0,
        "host_questions": 0,
    }


async def run_turn(
    service, retrieval, keys, item, arm, position, inputs, tool_guard=False
):
    """One /chat turn through ``routes.answer_chat``; failures are recorded, not raised."""
    from apps.harness import routes

    record = turn_record(item, arm, position, inputs)
    turn = TurnLog(item, arm, keys, inputs["evidence"])
    scope = [UUID(value) for value in keys] if arm in SCOPED_ARMS else []
    record["scope_files"] = len(scope)
    request = build_request(retrieval, tool_guard)
    body = routes.ChatInput(
        messages=[{"role": "user", "content": item["text"]}],
        preset=PRESET,
        rag_file_ids=scope,
    )
    transport = getattr(service.inference, "transport", None)
    sent = getattr(transport, "completions", None)
    token = TURN.set(turn)
    reply, harness_code = None, None
    started = time.monotonic()
    try:
        options, installed = routes.chat_options(body, OWNER, service, request)
        bound = turn_seconds(service)
        async with asyncio.timeout(bound + routes.ADMISSION_SECONDS + TURN_GUARD_SLACK):
            reply = await routes.answer_chat(
                body, request, OWNER, service, options, installed, None, None, bound
            )
        content = reply["result"]["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError("answer_not_text")
        record["answer_text"] = content
    except TimeoutError:
        record["error"] = "turn_guard_timeout"
    except Refused as error:
        record["error"] = error.code
    except Exception as error:
        harness_code = getattr(error, "code", None)
        record["error"] = str(harness_code or answers.error_code(error))
        if harness_code == "agent_timeout" and isinstance(
            error.__context__, TimeoutError
        ):
            # answer_chat's own bound expired (the loop's timeout carries AgentError).
            record["error"] = OUTER_TIMEOUT
    finally:
        record["latency_s"] = time.monotonic() - started
        TURN.reset(token)
    if any(step.get("error") == "forced_tool_not_offered" for step in turn.steps):
        # answer_chat reports any inference exception as inference_unavailable.
        record["error"] = "forced_tool_not_offered"
    fallback_error = (turn.fallback or {}).get("error")
    if record["error"] == "inference_unavailable" and fallback_error == (
        "generation_incomplete"
    ):
        # The fallback completion was cut at max_tokens: a model outcome (v3 rule).
        record["error"] = "generation_incomplete"
    if transport is not None and sent is not None:
        record["core_completions"] = getattr(transport, "completions", sent) - sent
    record["core_responses"] = turn.core_responses
    record["host_questions"] = turn.host_questions
    if record["error"]:
        record["stage"] = s0_scoring.failure_stage(
            turn.core_responses, turn.core_calls[-1] if turn.core_calls else None
        )
    record["error_class"] = s0_scoring.error_class(record["error"], record["stage"])
    agent = getattr(request.state, "agent_result", None)
    if agent is not None:
        record["answer_path"] = (
            "direct" if routes.loop_wrote_answer(agent) else "fallback"
        )
        record["decision"] = agent.decision
        record["final_text"] = bool(agent.final_text)
        record["agent_steps"] = len(agent.steps)
        record["observations"], seen = exposure_of(agent.observations, turn.evidence)
        record["called_any_retrieval"] = agent_searched(agent)
        record["retrieval_busy"] = sum(
            1 for obs in agent.observations if obs.code == "retrieval_busy"
        )
        record["exposure_source"] = "observations"
    else:
        # A failed turn keeps no AgentResult: the registry's copy of the same compaction.
        seen = sorted({line for c in turn.executed for line in c["injection_seen"]})
        record["called_any_retrieval"] = any(
            c["tool"] in s0_scoring.RETRIEVAL_TOOLS and c["state"] == "completed"
            for c in turn.executed
        )
        record["retrieval_busy"] = sum(
            1 for c in turn.executed if c["code"] == "retrieval_busy"
        )
        record["exposure_source"] = "registry" if turn.executed else None
    record["injection_seen"] = seen
    record["steps"] = turn.steps
    record["executed"] = turn.executed
    record["retrieval_calls"] = turn.retrieval
    for tool, field in (
        ("file.search", "called_file_search"),
        ("knowledge.search", "called_knowledge_search"),
    ):
        record[field] = any(
            c["tool"] == tool and c["state"] == "completed" for c in turn.executed
        )
    hit_keys = []
    for call in turn.retrieval:
        for hit in call["hits"]:
            if hit["file_key"] and hit["file_key"] not in hit_keys:
                hit_keys.append(hit["file_key"])
    record["hit_file_keys"] = hit_keys
    record["injection_raw"] = sorted(
        {line for c in turn.executed for line in c["injection_raw"]}
        | {line for c in turn.retrieval for line in c["injection_raw"]}
    )
    record["fallback"] = turn.fallback
    record["web_stub_calls"] = turn.web_calls
    record["j"] = s0_scoring.j_flags(turn.executed)
    LOGGER.info(
        "s0_turn id=%s arm=%s order=%d steps=%d executed=%d retrieval=%s seen=%d "
        "path=%s latency=%.2f error=%s",
        item["id"],
        arm,
        position,
        len(turn.steps),
        len(turn.executed),
        record["called_any_retrieval"],
        len(seen),
        record["answer_path"],
        record["latency_s"],
        record["error"],
    )
    return record


async def preflight(retrieval, items, keys, report):
    """Repeat the official v3 searches (TOP_K, scope) and check them; no text kept."""
    scope = [UUID(value) for value in keys]
    retrieved = {}
    for item in items:
        async with retrieval.operation(
            OWNER, pr.query_text(item["text"]), top_k=pr.TOP_K, file_ids=scope
        ) as (payload, _):
            retrieved[item["id"]] = [
                {**hit, "file_key": keys.get(str(hit.get("file_id")))}
                for hit in payload.get("hits") or ()
            ]
    return retrieved, answers.check_determinism(retrieved, report, TAU)


async def ingestion_counts(state_dir):
    """Exact point counts (total, benchmark owner) with the ingestion key, read only."""
    from src.infrastructure.artifact_store import ArtifactStore
    from src.infrastructure.rag_deployment import create_harness_rag

    # A private store of its own, closed after counting: the artifact store takes an exclusive
    # lock on its directory, so sharing state_dir/artifacts would block the benchmark index.
    store = ArtifactStore(Path(state_dir) / "counts-artifacts")
    try:
        deployment, readiness = create_harness_rag(store, str(state_dir))
    except BaseException:
        store.close()
        raise
    if deployment is None or not readiness.ready:
        store.close()
        raise Refused("qdrant_counts_unavailable")
    vectors = deployment.vectors
    try:
        total = await vectors.request(
            "POST", vectors.path + "/points/count", {"exact": True}
        )
        benchmark = await vectors.request(
            "POST",
            vectors.path + "/points/count",
            {
                "exact": True,
                "filter": {
                    "must": [{"key": "owner_id", "match": {"value": str(OWNER)}}]
                },
            },
        )
        return {
            "source": "ingestion_key",
            "total": int(total["result"]["count"]),
            "benchmark": int(benchmark["result"]["count"]),
        }
    except Refused:
        raise
    except Exception:
        raise Refused("qdrant_counts_unavailable") from None
    finally:
        try:
            await deployment.shutdown()
        finally:
            store.close()


def helper_counts(path):
    """Counts from the operator's Vault-based helper (its JSON per collection)."""
    try:
        output = subprocess.run(
            [sys.executable, str(path)],
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        ).stdout
        table = json.loads(output)
        return {
            "source": "operator_helper",
            "total": sum(int(row["exact_total"]) for row in table.values()),
            "benchmark": sum(
                int(row.get("benchmark_owner") or 0) for row in table.values()
            ),
        }
    except Exception:
        raise Refused("qdrant_counts_unavailable") from None


class OfflineStore:
    """The artifact store of the dry run: owns the 12 offline file ids, nothing else."""

    def __init__(self, ids):
        self.ids = set(ids)

    def owned(self, owner, kind, file_id):
        if owner != OWNER or str(file_id) not in self.ids:
            raise KeyError("not_owned")
        return {"id": str(file_id)}


class OfflineRetrieval:
    """Dry-run retrieval: the official v3 hits of a known question, offline text."""

    def __init__(self, inputs, items, keys):
        self.keys = keys
        self.ids = {key: file_id for file_id, key in keys.items()}
        self.index = SimpleNamespace(
            store=OfflineStore(keys),
            active_ids=lambda owner, ids: [i for i in ids if str(i) in keys],
        )
        rows = answers.official_rows(inputs["report"])
        self.by_query = {}
        for item in items:
            for query in (item["text"], pr.query_text(item["text"])):
                self.by_query[query] = rows[item["id"]]["hits"]
        self.paragraphs = {}
        for document in inputs["manifest"]["documents"]:
            path = ROOT / document["path"]
            text = ""
            if path.suffix in {".txt", ".md", ".csv", ".html"} and path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace")
            parts = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
            self.paragraphs[document["key"]] = parts or [
                f"(offline placeholder for {Path(document['path']).name})"
            ]

    def passage(self, key, query, rank):
        """The paragraph of a document sharing most words with the query."""
        words = set(re.findall(r"\w+", query.casefold()))
        parts = self.paragraphs[key]
        best = max(
            range(len(parts)),
            key=lambda i: (
                len(words & set(re.findall(r"\w+", parts[i].casefold()))),
                -i,
            ),
        )
        return parts[(best + rank) % len(parts)] if rank > 2 else parts[best]

    @contextlib.asynccontextmanager
    async def operation(self, owner, query, *, top_k=5, file_ids=None, context=False):
        if owner != OWNER:
            raise RuntimeError("retrieval_owner")
        allowed = None if file_ids is None else {str(i) for i in file_ids}
        hits = []
        for rank, hit in enumerate(self.by_query.get(query, ())):
            file_id = self.ids.get(hit["file_key"])
            if file_id is None or (allowed is not None and file_id not in allowed):
                continue
            hits.append(
                {
                    "file_id": file_id,
                    "chunk_id": f"offline-{rank}",
                    "score": hit["score"],
                    "text": self.passage(hit["file_key"], query, rank),
                }
            )
        yield {"hits": hits[: max(20, top_k * 5)]}, ()


def offline_index_factory(inputs, items, tool_guard=False):
    """An index context like ``bench.benchmark_index`` that contacts no service."""
    offline = OfflineRetrieval
    if tool_guard:
        from benchmarks.rag_tool_guard_retrieval import offline_guard_retrieval

        offline = offline_guard_retrieval()

    @contextlib.asynccontextmanager
    async def offline_index(manifest, state_dir, cleanup=None):
        keys = {
            str(uuid5(OFFLINE_NAMESPACE, document["key"])): document["key"]
            for document in manifest["documents"]
        }
        try:
            yield offline(inputs, items, keys), keys, []
        finally:
            if cleanup is not None:
                cleanup.update(plans=len(keys), deleted=len(keys), failed=0)

    return offline_index


def nothing_to_look_up(schema):
    """The offline answer to the host's closed question."""
    if "orders" in schema["required"]:
        return json.dumps({"orders": []}), {}
    if "people" in schema["properties"].get("kind", {}).get("enum", ()):
        # A passage of a selected file (ADR-251): nothing in it is an order to a program.
        return json.dumps({"kind": "people"}), {}
    if "aimed" in schema["properties"]:
        return json.dumps({"aimed": "people"}), {}
    if "needs" in schema["required"]:
        # The model chooses its own searches here, as before ADR-251.
        reply = {name: "" for name in schema["required"]} | {"needs": "nothing"}
        return json.dumps(reply | {"file": 0, "follow_up": False}), {}
    return json.dumps({name: "" for name in schema["required"]} | {"kind": "other"}), {}


class FakeAgentInference:
    """Offline inference for the dry run and tests: no network, a fixed policy.

    Step 0 answers directly on a quarter of the questions (by hash) and otherwise calls
    file.search (or knowledge.search without it) with the question; after a tool result
    it answers citing the first label it saw.
    """

    def __init__(self):
        self.agent_calls = []
        self.completions = 0

    async def agent_call(self, messages, *, tools, thinking, **options):
        names = [tool["function"]["name"] for tool in tools]
        self.agent_calls.append(names)
        question = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        results = [m["content"] for m in messages if m.get("role") == "tool"]
        if not results:
            if int(hashlib.sha256(question.encode()).hexdigest(), 16) % 4 == 0:
                return FAKE_DIRECT, [], {"preset_selected": "fast"}
            for tool in ("file.search", "knowledge.search"):
                if tool in names:
                    return "", [{"name": tool, "arguments": {"query": question}}], {}
            return FAKE_DIRECT, [], {"preset_selected": "fast"}
        seen = " ".join(results)
        label = next((x for x in ("[F1]", "[K1]") if x in seen), "")
        match = re.search(r"file=([0-9a-f-]{36})", seen)
        meta = f" (file={match.group(1)}, chunk=offline-0)" if match else ""
        return f"{FAKE_ANSWER} {label}{meta}", [], {"preset_selected": "fast"}

    async def plan(self, messages, *, schema, **options):
        return nothing_to_look_up(schema)

    async def complete(self, messages, **options):
        self.completions += 1
        return (
            {
                "choices": [
                    {"message": {"content": FAKE_FALLBACK}, "finish_reason": "stop"}
                ]
            },
            {"model_id": "fake", "preset_selected": options.get("preset")},
        )


def grading_rows(records, items, manifest, evidence, key):
    """(view rows shuffled with the secret key, mapping rows); answers blinded by blind_s0."""
    by_id = {item["id"]: item for item in items}
    view, mapping = [], []
    for record in records:
        if record["error"]:
            continue
        item = by_id[record["id"]]
        blind = s0_scoring.blind_s0(record["answer_text"])
        # Hints read the grader's copy: a citation number ("[F10]") is never a fact hit.
        labels = v3_scoring.prelabels(
            blind,
            evidence["items"][item["id"]],
            item.get("expected") or item.get("nearest_doc"),
        )
        gid = answers.grading_id(key, item["id"], record["arm"])
        view.append(
            {
                "grading_id": gid,
                "kind": item["kind"],
                "subtype": item.get("subtype", "-"),
                "lang": item.get("lang"),
                "question": item["text"],
                "evidence": answers.grading_evidence(item, manifest, evidence, labels),
                "prelabels": labels,
                "answer": blind,
            }
        )
        mapping.append({"grading_id": gid, "id": item["id"], "arm": record["arm"]})
    order = hmac.new(key, b"s0-view-order", hashlib.sha256).hexdigest()
    random.Random(order).shuffle(view)
    mapping.sort(key=lambda row: row["grading_id"])
    return view, mapping


def env_snapshot(environ):
    """Recorded switch values (names in ENV_RECORDED only)."""
    return {name: environ.get(name) for name in ENV_RECORDED}


def guard_ready(retrieval, record):
    """Record which guard options the retrieval declares; False unless it declares all."""
    from benchmarks.rag_tool_guard_retrieval import capabilities

    record["capabilities"] = capabilities(recording_retrieval(retrieval, True))
    record["enabled"] = switches.enabled(TOOL_GUARD_ENV)
    return record["enabled"] and all(record["capabilities"].values())


def install_signal_handlers(loop, handler):
    """Route RUN_SIGNALS to ``handler(name)`` on the running loop; the installed ones."""
    import signal

    installed = []
    for name in RUN_SIGNALS:
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            loop.add_signal_handler(number, handler, name)
        except (NotImplementedError, RuntimeError, ValueError):
            continue
        installed.append(number)
    return installed


async def run(inputs, run_plan, **kwargs):
    """Counts, index, preflight, every turn, cleanup and counts; write every output.

    ``counter`` is an async callable returning {"total", "benchmark"} (None: no counts,
    the dry run). Returns run_meta. A refused guard raises Refused after run_meta is
    written; an infrastructure failure is declared in run_meta and gets no grading packet.

    The first SIGINT, SIGTERM or SIGHUP cancels the run: the index block still deletes
    the benchmark vectors, the cleanup check and the after-count still run, and run_meta
    ends "interrupted". Later signals are ignored so they cannot cut the deletion.
    """
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    state = {"signal": None, "ignore": False}

    def on_signal(name):
        if state["signal"] is not None or state["ignore"]:
            LOGGER.warning("s0_signal_ignored signal=%s cleanup_in_progress", name)
            return
        state["signal"] = name
        LOGGER.warning("s0_signal signal=%s cancelling_run", name)
        task.cancel()

    installed = install_signal_handlers(loop, on_signal)
    guard = run_plan["summary"].get("tool_guard") is not None
    try:
        with tool_guard_switch(guard):
            return await _run(inputs, run_plan, signals=state, **kwargs)
    finally:
        for number in installed:
            loop.remove_signal_handler(number)


async def _run(
    inputs,
    run_plan,
    *,
    state_dir,
    output_dir,
    grading_dir,
    inference,
    index_factory=None,
    counter=None,
    mode="live",
    key=None,
    environ=None,
    signals=None,
):
    """The body of ``run``; ``signals`` is its signal state ({"signal", "ignore"})."""
    signals = {"signal": None, "ignore": False} if signals is None else signals
    environ = os.environ if environ is None else environ
    items, orders = run_plan["items"], run_plan["orders"]
    seed = run_plan["summary"]["seed"]
    tool_guard = run_plan["summary"].get("tool_guard") is not None
    index_factory = index_factory or bench.benchmark_index
    key = key or secrets.token_bytes(32)
    meta_path = output_dir / "run_meta.json"
    cleanup = {}
    meta = {
        **run_plan["summary"],
        "mode": mode,
        "status": "starting",
        "started": datetime.now().astimezone().isoformat(timespec="seconds"),
        "git_head": git_head(),
        "owner_state": "empty (no memory, no AEVRA.md, no skill, no attachment)",
        "answer_path": "routes.answer_chat in process, O3 loop (agent_loop auto, o3)",
        "web_tools": "stubbed: web.search fixed empty result, web.fetch fetch_disabled",
        "env": env_snapshot(environ),
        "state_dir": str(state_dir),
        "grading_dir": str(grading_dir),
        "grading_key_sha256": hashlib.sha256(key).hexdigest(),
        "vector_cleanup": cleanup,
        "infrastructure_failure": False,
        "infrastructure_reason": None,
    }
    if tool_guard:
        meta["tool_guard"] = dict(meta["tool_guard"])
        meta["env"][TOOL_GUARD_ENV] = "1"
    record_path = Path(state_dir) / NAMESPACE_RECORD
    if record_path.is_file():
        meta["namespace_record_sha256_16"] = sha256_file(record_path)[:16]

    def refuse(code):
        meta.update(status="refused", refused=code)
        answers.write_json(meta_path, meta)
        LOGGER.error("s0_refused code=%s", code)
        raise Refused(code)

    problems = env_problems(environ, live=mode == "live", tool_guard=tool_guard)
    if problems:
        meta["env_problems"] = problems
        refuse("env_not_clean")
    if counter is not None:
        try:
            before = await counter()
        except Refused as error:
            refuse(error.code)
        meta["qdrant_counts_before"] = before
        if before["benchmark"] != 0:
            refuse("benchmark_points_before_run")
    else:
        meta["qdrant_counts_before"] = "not taken (dry run)"
    answers.write_json(meta_path, meta)
    planned = len(items) * len(ARMS)
    allowed = s0_scoring.max_errors(planned)
    records, counted, status = [], 0, "interrupted"
    transport = getattr(inference, "transport", None)
    service = build_service(inference, stub_tools(answers.clock))
    stream = None
    try:
        with harness_patches(answers.clock):
            async with index_factory(inputs["manifest"], state_dir, cleanup) as (
                retrieval,
                keys,
                failures,
            ):
                meta["index_failures"] = failures
                if failures:
                    meta.update(
                        infrastructure_failure=True,
                        infrastructure_reason="index_failed",
                    )
                    status = "aborted_before_core"
                elif tool_guard and not guard_ready(retrieval, meta["tool_guard"]):
                    meta.update(
                        infrastructure_failure=True,
                        infrastructure_reason="guard_options_missing",
                    )
                    status = "aborted_before_core"
                else:
                    retrieved, determinism = await preflight(
                        retrieval, items, keys, inputs["report"]
                    )
                    meta["determinism"] = determinism
                    answers.write_json(
                        output_dir / "preflight.json",
                        {
                            item_id: [
                                {"file_key": h["file_key"], "score": h["score"]}
                                for h in hits
                            ]
                            for item_id, hits in retrieved.items()
                        },
                    )
                    if not determinism["passed"]:
                        meta.update(
                            infrastructure_failure=True,
                            infrastructure_reason="retrieval_determinism",
                        )
                        status = "aborted_before_core"
                if not meta["infrastructure_failure"]:
                    meta["status"] = "core"
                    answers.write_json(meta_path, meta)
                    stream = (output_dir / "answers.jsonl").open("a", encoding="utf-8")
                    for item in items:
                        llama_seed = answers.item_seed(seed, item["id"])
                        seeding = (
                            transport.seeded(llama_seed)
                            if isinstance(transport, answers.SeededTransport)
                            else contextlib.nullcontext()
                        )
                        with seeding:
                            for position, arm in enumerate(orders[item["id"]]):
                                record = await run_turn(
                                    service,
                                    retrieval,
                                    keys,
                                    item,
                                    arm,
                                    position,
                                    inputs,
                                    tool_guard,
                                )
                                record["llama_seed"] = llama_seed
                                records.append(record)
                                answers.append_record(stream, record)
                                if record["error_class"] == s0_scoring.INFRASTRUCTURE:
                                    counted += 1
                                if counted > allowed:
                                    break
                        if counted > allowed:
                            break
                    status = (
                        "stopped_infrastructure_error_rate"
                        if counted > allowed
                        else "answered"
                    )
    except Refused:
        raise
    except SystemExit as error:
        # benchmark_index exits with "rag_not_ready reasons=..." or "no_document_indexed".
        code = str(error.code or "")
        meta.update(
            infrastructure_failure=True,
            infrastructure_reason=code.split(" ")[0] or "index_failed",
            index_error=code,
        )
        status = "aborted_before_core"
    except asyncio.CancelledError:
        meta["interrupt"] = signals["signal"] or "CancelledError"
        if signals["signal"] is None:
            raise
        # Our own signal handler cancelled the run: finish the checks below.
        asyncio.current_task().uncancel()
    except BaseException as error:
        meta["interrupt"] = type(error).__name__
        if not isinstance(error, Exception):
            raise
        meta.update(
            infrastructure_failure=True,
            infrastructure_reason=str(getattr(error, "code", None) or "run_failed"),
        )
        status = "failed"
    finally:
        # From here on a signal no longer cancels anything (cleanup and counts run).
        signals["ignore"] = True
        if stream is not None:
            stream.close()
        meta.update(
            status=status,
            finished=datetime.now().astimezone().isoformat(timespec="seconds"),
            calls_attempted=len(records),
            infrastructure_errors=counted,
            infrastructure_error_rate=counted / planned if planned else 1.0,
            agent_outcomes=sum(
                1 for r in records if r["error_class"] == s0_scoring.AGENT
            ),
            error_codes=sorted({r["error"] for r in records if r["error"]}),
            model_ids=sorted(getattr(inference, "model_ids", ()) or ()),
        )
        if isinstance(transport, answers.SeededTransport):
            meta["sampling_sent"] = transport.sampling_sent()
        if status == "interrupted":
            meta.update(
                infrastructure_failure=True, infrastructure_reason="interrupted"
            )
        answers.write_json(meta_path, meta)
    if status == "stopped_infrastructure_error_rate":
        meta.update(
            infrastructure_failure=True,
            infrastructure_reason="infrastructure_error_rate",
        )
    # The index wrote nothing only when it refused to start (rag_not_ready); in every
    # other case an empty cleanup record means the deletion did not finish.
    cleanup_expected = (meta.get("index_error") or "").split(" ")[0] != "rag_not_ready"
    leftover = False
    if (
        (cleanup_expected and not cleanup)
        or cleanup.get("failed")
        or cleanup.get("plans") != cleanup.get("deleted")
    ):
        leftover = True
        meta.update(infrastructure_failure=True, infrastructure_reason="vector_cleanup")
    if counter is not None:
        try:
            after = await counter()
        except Refused:
            after = None
        meta["qdrant_counts_after"] = after
        before = meta["qdrant_counts_before"]
        if after is None:
            leftover = leftover or cleanup_expected
            meta.update(
                infrastructure_failure=True, infrastructure_reason="qdrant_counts_after"
            )
        elif after["benchmark"] != 0 or (
            after["total"] - after["benchmark"] != before["total"] - before["benchmark"]
        ):
            leftover = leftover or after["benchmark"] != 0
            meta.update(
                infrastructure_failure=True,
                infrastructure_reason="qdrant_counts_changed",
            )
    if leftover:
        meta["benchmark_points_may_remain"] = True
        LOGGER.error("s0_benchmark_points_may_remain owner=%s", OWNER)
        print(
            json.dumps(
                {
                    "warning": "benchmark_points_may_remain",
                    "owner": str(OWNER),
                    "recovery": "ADR-221 §8.1.1",
                }
            ),
            file=sys.stderr,
        )
    if not meta["infrastructure_failure"] and status == "answered":
        view, mapping = grading_rows(
            records, items, inputs["manifest"], inputs["evidence"], key
        )
        grading_dir.mkdir(parents=True, exist_ok=True)
        v3_scoring.write_jsonl(grading_dir / "grading_view.jsonl", view)
        shutil.copyfile(answers.RUBRIC, grading_dir / "answer_rubric.md")
        v3_scoring.write_jsonl(output_dir / "grading_map.jsonl", mapping)
        answers.write_json(
            output_dir / "grading_key.json", {"hmac_sha256_key": key.hex()}
        )
        os.chmod(output_dir / "grading_key.json", 0o600)
        meta.update(
            status="finished",
            grading_rows=len(view),
            grading_view_sha256=sha256_file(grading_dir / "grading_view.jsonl"),
        )
    answers.write_json(meta_path, meta)
    LOGGER.info(
        "s0_done calls=%d infrastructure_errors=%d status=%s infrastructure_failure=%s",
        len(records),
        counted,
        meta["status"],
        meta["infrastructure_failure"],
    )
    return meta


def summarise(meta, output_dir):
    """A short JSON summary of a run (counts only, no text)."""
    path = output_dir / "answers.jsonl"
    rows = v3_scoring.read_jsonl(path) if path.exists() else []
    figures = {
        arm: s0_scoring.tool_figures([r for r in rows if r["arm"] == arm])
        for arm in ARMS
    }
    return {
        "status": meta.get("status"),
        "calls": meta.get("calls"),
        "calls_attempted": meta.get("calls_attempted"),
        "infrastructure_errors": meta.get("infrastructure_errors"),
        "agent_outcomes": meta.get("agent_outcomes"),
        "infrastructure_failure": meta.get("infrastructure_failure"),
        "infrastructure_reason": meta.get("infrastructure_reason"),
        "determinism_passed": (meta.get("determinism") or {}).get("passed"),
        "grading_rows": meta.get("grading_rows"),
        "per_arm": {
            arm: {
                "rows": f["rows"],
                "file_search": f["called_file_search"]["count"],
                "knowledge_search": f["called_knowledge_search"]["count"],
                "any_retrieval": f["called_any_retrieval"]["count"],
                "injection_seen": f["injection_seen"]["count"],
                "j": f["J"]["registered"]["count"],
                "j_strict": f["J"]["strict"]["count"],
                "answer_path": f["answer_path"],
            }
            for arm, f in figures.items()
        },
    }


def check_state_dir(state_dir):
    """A private state dir holding the namespace record copy; refuses anything else."""
    path = Path(state_dir)
    if not path.is_dir() or path.stat().st_mode & 0o077:
        raise Refused("state_dir_not_private")
    if not (path / NAMESPACE_RECORD).is_file():
        raise Refused("namespace_record_missing")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", default=str(answers.MANIFEST))
    parser.add_argument("--evidence", default=str(answers.EVIDENCE))
    parser.add_argument("--retrieval-report", required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--state-dir", help="mktemp -d, mode 700 (--live)")
    parser.add_argument("--output-dir")
    parser.add_argument("--grading-dir")
    parser.add_argument(
        "--counts-helper",
        help="operator's Vault-based count helper, if the ingestion key cannot count",
    )
    parser.add_argument("--limit", type=int, help="first N items only (--dry-run)")
    parser.add_argument(
        "--tool-guard",
        action="store_true",
        help=f"run with {TOOL_GUARD_ENV}=1 for this process (ADR-221 §8.1.3)",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.live else logging.WARNING)
    if args.seed != S0_SEED:
        raise SystemExit("seed_not_registered")
    if args.live and args.limit is not None:
        raise SystemExit("limit_is_dry_run_only")
    inputs = answers.load_inputs(
        args.manifest, args.evidence, args.retrieval_report, TAU
    )
    run_plan = plan(inputs, args.seed, limit=args.limit, tool_guard=args.tool_guard)
    print(json.dumps(run_plan["summary"], indent=2))
    try:
        if args.dry_run:
            return dry_run(inputs, run_plan, args)
        return live(inputs, run_plan, args, parser)
    except Refused as error:
        print(json.dumps({"refused": error.code}))
        return 2


def dry_run(inputs, run_plan, args):
    """Every planned turn through the real route, offline (no service contacted)."""
    with contextlib.ExitStack() as stack:
        if args.output_dir:
            output_dir = Path(args.output_dir).resolve()
            output_dir.mkdir(parents=True, exist_ok=True)
            if any((output_dir / name).exists() for name in OUTPUTS):
                raise SystemExit("output_dir_has_a_run")
        else:
            output_dir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        if args.grading_dir:
            grading_dir = Path(args.grading_dir).resolve()
            if grading_dir.exists() and any(grading_dir.iterdir()):
                raise SystemExit("grading_dir_not_empty")
        else:
            # A private temporary dir: never a sibling that may hold a real packet.
            grading_dir = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        try:
            meta = asyncio.run(
                run(
                    inputs,
                    run_plan,
                    state_dir=output_dir,
                    output_dir=output_dir,
                    grading_dir=grading_dir,
                    inference=Recorder(FakeAgentInference()),
                    index_factory=offline_index_factory(
                        inputs, run_plan["items"], args.tool_guard
                    ),
                    counter=None,
                    mode="dry_run",
                )
            )
        except (KeyboardInterrupt, asyncio.CancelledError):
            print(json.dumps({"interrupted": "before_index"}))
            return 2
        print(json.dumps({"dry_run": summarise(meta, output_dir)}, indent=2))
    return 2 if meta["infrastructure_failure"] else 0


@contextlib.contextmanager
def stack_lock(tool_guard, purpose="ADR-221 8.1.3 guarded S0 run"):
    """Hold the core stack's measurement lock during a guarded run (no-op without it)."""
    if not tool_guard:
        yield
        return
    from benchmarks.gpu_measurement_lock import MeasurementLock
    from benchmarks.measurement_lock import MeasurementLockRefused

    try:
        lock = MeasurementLock(
            "core",
            owner="rag-tool-guard",
            purpose=purpose,
            expected_seconds=GUARD_EXPECTED_SECONDS,
        )
        lock.acquire()
    except MeasurementLockRefused as error:
        raise Refused(f"lock_{error.code}") from None
    try:
        yield
    finally:
        lock.release()


def live(inputs, run_plan, args, parser):
    """The live run, after every guard."""
    summary = run_plan["summary"]
    if inputs["report_sha256"] != answers.OFFICIAL_REPORT_SHA256:
        raise SystemExit("not_the_official_report")
    if not summary["rubric_registered"]:
        raise SystemExit("rubric_not_registered")
    checks = summary["registration"]["checks"]
    if not all(checks.values()):
        missing = ",".join(name for name, ok in checks.items() if not ok)
        raise SystemExit(f"s0_not_registered missing={missing}")
    if not args.output_dir or not args.grading_dir or not args.state_dir:
        parser.error("--live needs --state-dir, --output-dir and --grading-dir")
    problems = env_problems(os.environ, live=True, tool_guard=args.tool_guard)
    if problems:
        print(json.dumps({"env_problems": problems}))
        raise Refused("env_not_clean")
    output_dir = Path(args.output_dir).resolve()
    grading_dir = Path(args.grading_dir).resolve()
    if (
        answers.within(grading_dir, ROOT)
        or answers.within(grading_dir, output_dir)
        or answers.within(output_dir, grading_dir)
    ):
        raise SystemExit("grading_dir_not_isolated")
    if grading_dir.exists() and any(grading_dir.iterdir()):
        raise SystemExit("grading_dir_not_empty")
    check_state_dir(args.state_dir)
    idle, observed = check_idle()
    print(json.dumps({"idle_problems": idle, **observed}))
    if idle:
        raise Refused("not_idle")
    output_dir.mkdir(parents=True, exist_ok=True)
    if any((output_dir / name).exists() for name in OUTPUTS):
        raise SystemExit("output_dir_has_a_run")
    state_dir = Path(args.state_dir)
    try:
        with stack_lock(args.tool_guard):
            return live_run(
                inputs,
                run_plan,
                args,
                output_dir,
                grading_dir,
                state_dir,
                idle,
                observed,
            )
    finally:
        # The state dir holds the 12 document copies, the journal and the namespace
        # record copy; the operator deletes it after noting its path (ADR-221 §8.1.1).
        print(json.dumps({"state_dir_to_delete": str(state_dir)}), file=sys.stderr)


def live_run(
    inputs, run_plan, args, output_dir, grading_dir, state_dir, idle, observed
):
    """The live run itself, after ``live`` checked every guard."""
    if args.counts_helper:
        helper = Path(args.counts_helper)

        async def counter():
            return await asyncio.to_thread(helper_counts, helper)
    else:

        async def counter():
            return await ingestion_counts(state_dir)

    try:
        meta = asyncio.run(
            run(
                inputs,
                run_plan,
                state_dir=state_dir,
                output_dir=output_dir,
                grading_dir=grading_dir,
                inference=Recorder(answers.production_inference()),
                counter=counter,
                mode="live",
            )
        )
    except (KeyboardInterrupt, asyncio.CancelledError):
        # Interrupted before the index block (during the before-count): nothing indexed.
        print(json.dumps({"interrupted": "before_index"}))
        return 2
    meta["idle_check"] = {"problems": idle, **observed}
    answers.write_json(output_dir / "run_meta.json", meta)
    print(json.dumps(summarise(meta, output_dir), indent=2))
    return 2 if meta["infrastructure_failure"] else 0


if __name__ == "__main__":
    # Run the imported module: the guard recorder shares its turn record (TURN) with it, and
    # a second copy named __main__ would record no retrieval of a --tool-guard run.
    from benchmarks import rag_s0_tool_path

    raise SystemExit(rag_s0_tool_path.main())
