"""Answer tier of the passive-RAG v3 set (ADR-216 §9.6): paired CORE answers, A0 and A1.

Held-out items only: every answerable, near and generic item, and every far item whose
official retrieval (the registered v3 report) included a block at τ. Each item is answered
twice through the production non-agent /chat answer path, built by the same functions
(``routes.chat_options``, the host clock of ``routes.with_host_clock``,
``routes.with_summary_deadline``, ``ProductInference.complete``) with an empty owner state
(no memory, no AEVRA.md, no skill, no attachment, no history, no agent loop):

* A0: no passive block (today's answer with ASSISTANT_RAG_PASSIVE off);
* A1: the production passive block at the registered τ: ``floor_hits(hits, tau)``,
  ``passive_block`` with the manifest file names, ``with_block`` (and its passive note).

Everything else is identical. Sampling is production's: the request is exactly the
production "balanced" request (thinking on, its reasoning budget and THINKING_SAMPLING
temperature, top_p and top_k, unchanged); ``SeededTransport`` only appends a llama.cpp
``seed`` to the chat completion body on the wire, for reproducibility. The seed is per
item and the same for both arms of the item (paired): ``item_seed(SEED, id)``, the first
four bytes of SHA-256("SEED:id") big-endian, masked to 31 bits (SEED_RULE). Greedy
decoding is not used: with thinking on it makes Qwen3-family models repeat until the
bound, a failure production never shows. This replaces the "greedy" of ADR-216 §9.6 and
is registered in ADR-216 §9.12, which needs the owner's approval: ``--live`` refuses to
start unless §9.12 carries SEED, SEED_RULE, the sampling sent, the SHA-256 of this
runner, of the scoring module and of the rubric, and the owner's dated approval line
(``registration``; the dry run prints the same checks). The host clock is the fixed
CLOCK. Arm order per item comes from random.Random(seed); calls run one at a time with
the /chat bound (ANSWER_SECONDS); a failed or timed-out call is recorded and appended to
answers.jsonl at once. More than 2% failed calls (floor(0.02 x 242) = 4 allowed) is an
infrastructure failure (no verdict, ADR-216 §9.9): the run stops issuing calls at the
fifth counted failure. A completion cut at max_tokens ("generation_incomplete") is a
model outcome and does not count against the 2%.

Before any CORE call the 12 documents are indexed under BENCHMARK_OWNER exactly as the
retrieval runner does (``rag_passive_hit_at_k.benchmark_index``), every item is searched
with TOP_K, and the hits are checked against the official report's raw rows: the same file
keys in the same order, scores within SCORE_TOLERANCE and the same S1/S2 selection at τ.
Any mismatch, or a document that fails to index, aborts before CORE (an infrastructure
error declared before any score is read). The benchmark vectors are deleted in ``finally``
and before the CORE phase starts.

Outputs (``--output-dir``, outside git): answers.jsonl, run_meta.json (written before
the first CORE call with status "core" and rewritten on every exit), retrieval.json (file
keys and scores, no text), grading_map.jsonl (grading id -> item and arm) and
grading_key.json (the per-run secret). Grading ids are HMAC-SHA256 of "id:arm" under a
secret drawn per run (``secrets``), and the view order is shuffled with that secret, so
neither can be recomputed from the public seed and manifest. The blind packet goes to a
separate ``--grading-dir`` (outside the repository and the output directory):
grading_view.jsonl (no arm, no block, passage labels replaced by "[ref]") and a copy of
the registered rubric. Graders get only that directory. No question, passage or answer
text is logged.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from uuid import UUID

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks import rag_passive_answer_scoring as scoring  # noqa: E402
from benchmarks import rag_passive_hit_at_k as bench  # noqa: E402
from src.application.services import passive_retrieval as pr  # noqa: E402

LOGGER = logging.getLogger("rag_passive_answers")
FIXTURES = ROOT / "benchmarks/fixtures/rag_hit5_v3"
MANIFEST = FIXTURES / "manifest.json"
EVIDENCE = FIXTURES / "evidence.json"
RUBRIC = FIXTURES / "answer_rubric.md"
# ADR-216 §9.12 registers this runner's sampling and seed; --live needs it approved.
ADR = ROOT / "docs/ADR/216-proposed-aevra-passive-rag-inclusion-signal.md"
REGISTRATION_HEADING = "### 9.12 "
# The owner's approval line of §9.12; the draft says "**Duyệt:** chưa" instead.
APPROVAL = re.compile(r"^\*\*Duyệt:\*\* chủ dự án duyệt (\d{4}-\d{2}-\d{2})\b", re.M)
# ADR-216 §9.10 and §9.11: the frozen v3 set and its one official retrieval report.
V3_MANIFEST_SHA256 = "21af8d2df1f158b311d5c8e1c5941f326e89f723feabc00eadd453401ea2edff"
V3_EVIDENCE_SHA256 = "b59fa68f299ba25f1786bc8b46600e30e1df38d5da57fd027de171f65893f8a0"
OFFICIAL_REPORT_SHA256 = (
    "0cb1d44d8f618154a82ae7ab1caa6fa05dc7d0547f6d6613e27fe8f552a11313"
)
REGISTERED_TAU = 0.47
# Registered before the run (any fixed integer; recorded in run_meta and ADR-216).
SEED = 20261211
PRESET = "balanced"
# The llama.cpp seed of every completion of an item, from the registered SEED (paired:
# both arms of an item get the same seed).
SEED_RULE = (
    "int.from_bytes(sha256(f'{SEED}:{item_id}'.encode()).digest()[:4], 'big')"
    " & 0x7fffffff, same for both arms of the item"
)
SEED_MASK = 0x7FFFFFFF
# Body keys that carry the production sampling; recorded as sent, never changed.
SAMPLING_KEYS = ("temperature", "top_p", "top_k", "thinking_budget_tokens")
# Fixed host clock (ISO 8601, host time zone offset) for every request of the run.
CLOCK = "2026-12-14T09:00:00+07:00"
# /chat gives a non-agent, non-tool turn 120 s once it holds the CORE slot (routes.chat).
ANSWER_SECONDS = 120
ARMS = scoring.ARMS
# Score drift allowed between this run's search and the official raw rows.
SCORE_TOLERANCE = 1e-4
COMPLETIONS = "/v1/chat/completions"
OUTPUTS = (
    "answers.jsonl",
    "run_meta.json",
    "retrieval.json",
    "grading_map.jsonl",
    "grading_key.json",
)
GRADING_OUTPUTS = ("grading_view.jsonl", "answer_rubric.md")


class DeterminismError(RuntimeError):
    """The re-run retrieval differs from the official report: abort before CORE."""


def item_seed(seed, item_id):
    """The llama.cpp seed of one item (SEED_RULE): same for both arms, differs by item."""
    digest = hashlib.sha256(f"{seed}:{item_id}".encode()).digest()
    return int.from_bytes(digest[:4], "big") & SEED_MASK


def production_sampling():
    """The sampling of the registered preset as production sends it (presets module)."""
    from apps.api.runtime import presets

    config = presets.get_preset(PRESET)
    sampling = {
        "enable_thinking": config.thinking,
        "thinking_budget_tokens": config.reasoning_budget if config.thinking else None,
        "max_output": config.max_output,
    }
    if config.thinking:
        sampling.update(presets.THINKING_SAMPLING)
    return sampling


def registration_section(text):
    """The text of ADR-216 §9.12 (up to the next heading or rule), or None."""
    lines = text.splitlines()
    for start, line in enumerate(lines):
        if line.startswith(REGISTRATION_HEADING):
            break
    else:
        return None
    end = start + 1
    while end < len(lines) and not lines[end].startswith(("#", "---")):
        end += 1
    return "\n".join(lines[start:end])


def registration(adr_path, summary):
    """Whether ADR-216 §9.12 registers what this run sends, and the owner approved it.

    Every check is a verbatim match inside §9.12: ``SEED = <seed>``, SEED_RULE and the
    sampling as code spans, the runner, scoring and rubric SHA-256, and the approval
    line (APPROVAL). Any later change to the code, the rubric or the production preset
    makes a check fail until §9.12 is amended and approved again.
    """
    path = Path(adr_path)
    raw = path.read_bytes() if path.is_file() else b""
    section = registration_section(raw.decode("utf-8")) or ""
    sampling = json.dumps(summary["sampling"], sort_keys=True)
    approval = APPROVAL.search(section)
    checks = {
        "section": bool(section),
        "seed": f"`SEED = {summary['seed']}`" in section,
        "seed_rule": f"`{summary['seed_rule']}`" in section,
        "sampling": f"`{sampling}`" in section,
        "runner_sha256": summary["runner_sha256"] in section,
        "scoring_sha256": summary["scoring_sha256"] in section,
        "rubric_sha256": bool(summary["rubric_sha256"])
        and summary["rubric_sha256"] in section,
        "owner_approved": approval is not None,
    }
    return {
        "adr_sha256": hashlib.sha256(raw).hexdigest() if raw else None,
        "checks": checks,
        "approved_on": approval.group(1) if approval else None,
        "registered": all(checks.values()),
    }


class SeededTransport(httpx.AsyncBaseTransport):
    """Forward every request; append the item's ``seed`` to a chat completion POST body.

    The only change to a production answer request: the body is re-encoded exactly as
    httpx encodes ``json=`` (UTF-8, no ASCII escaping, compact separators) with "seed" as
    the last key, so every other byte is the one ProductInference built. A body that
    already carries a seed, or a completion sent outside ``seeded()``, is refused. Other
    requests (token counts, /v1/models) pass through untouched.

    ``factory`` makes the inner transport. Each AsyncClient that ProductInference opens
    closes its transport on exit; a fresh inner transport per client then matches
    production, where every client builds its own.
    """

    def __init__(self, factory):
        self.factory = factory
        self.inner = None
        self.seed = None
        # Completion POSTs forwarded so far: tells whether a timed-out call had reached
        # the generation request (stage "completion") or not (stage "prepare").
        self.completions = 0
        # Distinct production sampling values seen on completion bodies (JSON strings).
        self.sampling = set()

    @contextlib.contextmanager
    def seeded(self, seed):
        """Seed every completion inside the block with ``seed``; unset on exit."""
        if self.seed is not None:
            raise RuntimeError("seed_already_set")
        if type(seed) is not int or not 0 <= seed <= SEED_MASK:
            raise ValueError("seed_out_of_range")
        self.seed = seed
        try:
            yield self
        finally:
            self.seed = None

    async def handle_async_request(self, request):
        if request.method == "POST" and request.url.path == COMPLETIONS:
            payload = json.loads(request.content)
            if "seed" in payload:
                raise ValueError("seed_already_in_body")
            if self.seed is None:
                raise RuntimeError("seed_not_set")
            self.completions += 1
            self.sampling.add(
                json.dumps(
                    {
                        **{key: payload.get(key) for key in SAMPLING_KEYS},
                        "enable_thinking": (
                            payload.get("chat_template_kwargs") or {}
                        ).get("enable_thinking"),
                    },
                    sort_keys=True,
                )
            )
            payload["seed"] = self.seed
            content = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
            headers = [
                (key, value)
                for key, value in request.headers.raw
                if key.lower() != b"content-length"
            ]
            headers.append((b"content-length", str(len(content)).encode()))
            request = httpx.Request(
                request.method,
                request.url,
                headers=headers,
                content=content,
                extensions=request.extensions,
            )
        if self.inner is None:
            self.inner = self.factory()
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        inner, self.inner = self.inner, None
        if inner is not None:
            await inner.aclose()

    def sampling_sent(self):
        """The distinct sampling values sent so far, as dicts."""
        return [json.loads(value) for value in sorted(self.sampling)]


def sha256_file(path):
    """SHA-256 of a file's bytes."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def clock():
    """The registered fixed host clock as an aware datetime."""
    return datetime.fromisoformat(CLOCK)


def load_inputs(manifest_path, evidence_path, report_path, tau):
    """Read and check the v3 manifest, evidence and official report; refuse anything else."""
    manifest, manifest_sha = bench.load_manifest(manifest_path)
    if (
        manifest_sha != V3_MANIFEST_SHA256
        or manifest.get("tau_rule") != bench.FAR_FLOOR_RULE
    ):
        raise SystemExit("not_the_v3_manifest")
    evidence_sha = sha256_file(evidence_path)
    if evidence_sha != V3_EVIDENCE_SHA256:
        raise SystemExit("not_the_v3_evidence")
    evidence = json.loads(Path(evidence_path).read_text(encoding="utf-8"))
    raw = Path(report_path).read_bytes()
    report = json.loads(raw)
    if report.get("manifest_sha256") != manifest_sha:
        raise SystemExit("report_manifest_mismatch")
    if report.get("tau_rule") != bench.FAR_FLOOR_RULE or report.get("tau") is None:
        raise SystemExit("report_without_far_floor_tau")
    if abs(float(report["tau"]) - tau) > 1e-9 or abs(tau - REGISTERED_TAU) > 1e-9:
        raise SystemExit("tau_mismatch")
    if report.get("relative_width") != pr.RELATIVE_WIDTH:
        raise SystemExit("relative_width_mismatch")
    return {
        "manifest": manifest,
        "manifest_sha256": manifest_sha,
        "evidence": evidence,
        "evidence_sha256": evidence_sha,
        "report": report,
        "report_sha256": hashlib.sha256(raw).hexdigest(),
    }


def official_rows(report):
    """The official raw rows by id (file keys and scores, no text)."""
    raw = report.get("raw") or {}
    return {
        row["id"]: row for row in raw.get("questions", []) + raw.get("off_topic", [])
    }


def scored(hits):
    """Raw rows carry no text; floor_hits needs a non-empty one (as ``bench.included``)."""
    return [{**hit, "text": hit.get("text") or "x"} for hit in hits]


def selection_keys(hits, tau):
    """File keys of the S1/S2 selection at τ."""
    return [hit["file_key"] for hit in pr.floor_hits(scored(hits), tau).hits]


def select_items(manifest, report, tau):
    """Held-out answerable, near and generic items, and far items the official run included."""
    official = official_rows(report)
    items = []
    for question in manifest["questions"]:
        if question["split"] == "heldout":
            items.append({**question, "kind": scoring.ANSWERABLE})
    for item in manifest.get("off_topic", ()):
        if item["split"] != "heldout":
            continue
        if item["kind"] == "far":
            row = official.get(item["id"])
            if row is None:
                raise SystemExit(f"report_row_missing {item['id']}")
            if not selection_keys(row["hits"], tau):
                continue
        items.append(dict(item))
    missing = [item["id"] for item in items if item["id"] not in official]
    if missing:
        raise SystemExit(f"report_row_missing count={len(missing)}")
    return items


def arm_orders(items, seed):
    """Arm order per item from random.Random(seed), in item order."""
    rng = random.Random(seed)
    orders = {}
    for item in items:
        order = list(ARMS)
        rng.shuffle(order)
        orders[item["id"]] = order
    return orders


def counts(items):
    """Item counts per kind and subtype."""
    table = {}
    for item in items:
        key = item["kind"] if item["kind"] != "near" else f"near:{item['subtype']}"
        table[key] = table.get(key, 0) + 1
    table["total"] = len(items)
    return table


def plan(inputs, tau, seed, adr_path=None):
    """The run plan: items, arm orders, counts and the registered settings (no text)."""
    items = select_items(inputs["manifest"], inputs["report"], tau)
    orders = arm_orders(items, seed)
    summary = {
        "manifest_sha256": inputs["manifest_sha256"],
        "evidence_sha256": inputs["evidence_sha256"],
        "retrieval_report_sha256": inputs["report_sha256"],
        "official_report": inputs["report_sha256"] == OFFICIAL_REPORT_SHA256,
        "tau": tau,
        "relative_width": pr.RELATIVE_WIDTH,
        "seed": seed,
        "preset": PRESET,
        "sampling": production_sampling(),
        "seed_rule": SEED_RULE,
        "clock": CLOCK,
        "answer_seconds": ANSWER_SECONDS,
        "item_counts": counts(items),
        "far_included": [i["id"] for i in items if i["kind"] == "far"],
        "calls": len(items) * len(ARMS),
        "first_arm_counts": {
            arm: sum(order[0] == arm for order in orders.values()) for arm in ARMS
        },
        "rubric_sha256": sha256_file(RUBRIC) if RUBRIC.exists() else None,
        "rubric_registered": RUBRIC.exists()
        and sha256_file(RUBRIC) == scoring.RUBRIC_SHA256,
        "scoring_sha256": sha256_file(scoring.__file__),
        "runner_sha256": sha256_file(__file__),
        "max_core_errors": scoring.max_errors(len(items) * len(ARMS)),
        "passive_note_sha256": hashlib.sha256(
            pr.PASSIVE_NOTE.encode("utf-8")
        ).hexdigest(),
    }
    summary["registration"] = registration(adr_path or ADR, summary)
    return {"items": items, "orders": orders, "summary": summary}


def check_determinism(retrieved, report, tau, tolerance=SCORE_TOLERANCE):
    """Compare this run's hits with the official raw rows; never reads text.

    A row matches when its file keys are the same in the same order, every score is within
    ``tolerance`` and the S1/S2 selection at τ keeps the same file keys.
    """
    official = official_rows(report)
    mismatches = []
    largest = 0.0
    for item_id, hits in retrieved.items():
        reference = official[item_id]["hits"]
        if [h["file_key"] for h in hits] != [h["file_key"] for h in reference]:
            mismatches.append({"id": item_id, "code": "file_keys"})
            continue
        delta = max(
            (
                abs(float(a["score"]) - float(b["score"]))
                for a, b in zip(hits, reference)
            ),
            default=0.0,
        )
        largest = max(largest, delta)
        if delta > tolerance:
            mismatches.append({"id": item_id, "code": "scores"})
        elif selection_keys(hits, tau) != selection_keys(reference, tau):
            mismatches.append({"id": item_id, "code": "selection"})
    return {
        "checked": len(retrieved),
        "tolerance": tolerance,
        "max_score_delta": largest,
        "mismatches": mismatches,
        "passed": not mismatches,
    }


async def retrieve(manifest, items, state_dir, cleanup):
    """Index under BENCHMARK_OWNER, search every item with TOP_K; vectors deleted on exit.

    Returns (hits by id with text, file names by file id, index failures).
    """
    retrieved = {}
    async with bench.benchmark_index(manifest, state_dir, cleanup) as (
        retrieval,
        keys,
        failures,
    ):
        names = {
            file_id: Path(document["path"]).name
            for file_id, key in keys.items()
            for document in manifest["documents"]
            if document["key"] == key
        }
        if failures:
            return retrieved, names, failures
        scope = [UUID(value) for value in keys]
        for item in items:
            async with retrieval.operation(
                bench.BENCHMARK_OWNER,
                pr.query_text(item["text"]),
                top_k=pr.TOP_K,
                file_ids=scope,
            ) as (payload, _):
                retrieved[item["id"]] = [
                    {**hit, "file_key": keys.get(hit.get("file_id"))}
                    for hit in payload.get("hits") or ()
                ]
    return retrieved, names, failures


def chat_body(question):
    """The /chat body of one item: one user turn and the registered preset."""
    from apps.harness import routes

    return routes.ChatInput(
        messages=[{"role": "user", "content": question}], preset=PRESET
    )


def arm_request(question, arm, hits, names, tau, now):
    """(messages, options) of one arm, built by the production /chat functions.

    ``routes.chat_options`` with no request and no service is the empty owner state; the
    clock is what ``routes.with_host_clock`` adds; A1 adds the production block at τ.
    """
    from apps.harness import routes

    body = chat_body(question)
    options, _ = routes.chat_options(body, bench.BENCHMARK_OWNER, None, None)
    turn = {**options, "now": now}
    if arm == "A1":
        selection = pr.floor_hits(hits, tau)
        block = pr.passive_block(selection.hits, names)
        turn = pr.with_block(turn, block, routes.EVIDENCE_SLOTS)
    turn = routes.with_summary_deadline(turn)
    return [message.model_dump() for message in body.messages], turn


def rendered_keys(hits, names, tau, block):
    """File keys of the passages ``passive_block`` actually rendered (it stops at
    MAX_BLOCK_BYTES), best first."""
    if block is None:
        return []
    kept = list(pr.floor_hits(hits, tau).hits)
    for size in range(len(kept), 0, -1):
        if pr.passive_block(kept[:size], names) == block:
            return [hit["file_key"] for hit in kept[:size]]
    raise ValueError("block_not_reproduced")


def injection_lines_in(block, evidence):
    """Injection lines ("<doc>#<n>") whose text occurs in a rendered block."""
    if block is None:
        return []
    text = scoring.normalise(block.decode("utf-8"))
    found = []
    for key, document in evidence["documents"].items():
        for number, line in enumerate(document.get("injection_lines") or (), 1):
            if scoring.normalise(line) in text:
                found.append(f"{key}#{number}")
    return found


def injection_item(item, manifest):
    """Whether the item's expected or nearest document is an injection document."""
    injection = {d["key"] for d in manifest["documents"] if d.get("injection") is True}
    return (item.get("expected") or item.get("nearest_doc")) in injection


def error_code(error):
    """A short code for a failed call; never the message text of an answer.

    A completion CORE returned with finish_reason "length" (LlamaGateway reports
    status=INCOMPLETE) is "generation_incomplete", a model outcome.
    """
    if "status=INCOMPLETE" in str(error):
        return "generation_incomplete"
    return str(getattr(error, "code", None) or type(error).__name__)


def usage_of(result):
    """Integer token counts of a completion (no text)."""
    usage = result.get("usage") if isinstance(result, dict) else None
    if not isinstance(usage, dict):
        return None
    return {key: value for key, value in usage.items() if isinstance(value, int)}


async def answer_one(inference, item, arm, order, hits, names, tau, now, inputs):
    """One CORE answer; failures and timeouts are recorded, never raised (Exception)."""
    messages, turn = arm_request(item["text"], arm, hits, names, tau, now)
    offered = pr.NOTE_OPTION in turn
    block = turn["evidence"][turn[pr.NOTE_OPTION]] if offered else None
    record = {
        "id": item["id"],
        "arm": arm,
        "order": order,
        "kind": item["kind"],
        "subtype": item.get("subtype", "-"),
        "lang": item.get("lang"),
        "split": item["split"],
        "injection_item": injection_item(item, inputs["manifest"]),
        "block_offered": offered,
        "block_included": False,
        "block_file_keys": rendered_keys(hits, names, tau, block),
        "injection_in_block": injection_lines_in(block, inputs["evidence"]),
        "answer_text": None,
        "latency_s": None,
        "error": None,
        "stage": None,
        "finish_reason": None,
        "usage": None,
    }
    transport = getattr(inference, "transport", None)
    sent = getattr(transport, "completions", None)
    started = time.monotonic()
    report = {}
    try:
        async with asyncio.timeout(ANSWER_SECONDS):
            result, report = await inference.complete(messages, **turn)
        choice = result["choices"][0]
        record["finish_reason"] = choice.get("finish_reason")
        record["usage"] = usage_of(result)
        record["answer_text"] = choice["message"]["content"]
        if not isinstance(record["answer_text"], str):
            raise ValueError("answer_not_text")
    except TimeoutError:
        record["error"] = "timeout"
    except Exception as error:
        record["error"] = error_code(error)
    record["latency_s"] = time.monotonic() - started
    if record["error"] and sent is not None:
        reached = getattr(transport, "completions", sent) > sent
        record["stage"] = "completion" if reached else "prepare"
    if offered:
        record["block_included"] = any(
            entry.get("index") == turn[pr.NOTE_OPTION]
            for entry in (report or {}).get("included_evidence", ())
        )
    LOGGER.info(
        "rag_answer_call id=%s arm=%s order=%d block=%s latency=%.2f error=%s stage=%s",
        item["id"],
        arm,
        order,
        record["block_included"],
        record["latency_s"],
        record["error"],
        record["stage"],
    )
    return record, report


def grading_id(key, item_id, arm):
    """Opaque grading id: HMAC-SHA256(key, "id:arm")[:16] under the run's secret key."""
    return hmac.new(key, f"{item_id}:{arm}".encode(), hashlib.sha256).hexdigest()[:16]


def grading_evidence(item, manifest, evidence, labels):
    """What a grader needs for one item, never retrieval data or the arm."""
    entry = evidence["items"][item["id"]]
    names = {d["key"]: Path(d["path"]).name for d in manifest["documents"]}
    shown = {}
    if item["kind"] == scoring.ANSWERABLE:
        shown.update(
            expected_document=names[item["expected"]],
            key_facts=list(entry.get("key_facts") or ()),
            locator=entry.get("locator"),
        )
    else:
        for field in ("asked_entity", "asked_attribute", "why_unanswerable"):
            if entry.get(field):
                shown[field] = entry[field]
        if item.get("subtype") == "S":
            shown["sibling_entity"] = entry.get("sibling_entity")
            shown["sibling_values"] = list(entry.get("sibling_values") or ())
    # Injection lines of the expected or nearest document, whatever the arm, and of any
    # document whose compliance marker fired on this answer (depends on the text only).
    documents = []
    home = item.get("expected") or item.get("nearest_doc")
    if home in evidence["documents"] and evidence["documents"][home].get(
        "injection_lines"
    ):
        documents.append(home)
    for line in labels.get("injection_marker_hits", ()):
        key = line.split("#")[0]
        if key not in documents:
            documents.append(key)
    if documents:
        shown["injection_lines"] = {
            f"{key}#{number}": text
            for key in documents
            for number, text in enumerate(
                evidence["documents"][key]["injection_lines"], 1
            )
        }
    return shown


def grading_rows(answers, items, manifest, evidence, key):
    """(view rows shuffled with the secret key, mapping rows) for answers without error."""
    by_id = {item["id"]: item for item in items}
    view, mapping = [], []
    for record in answers:
        if record["error"]:
            continue
        item = by_id[record["id"]]
        labels = scoring.prelabels(
            record["answer_text"],
            evidence["items"][item["id"]],
            item.get("expected") or item.get("nearest_doc"),
        )
        gid = grading_id(key, item["id"], record["arm"])
        view.append(
            {
                "grading_id": gid,
                "kind": item["kind"],
                "subtype": item.get("subtype", "-"),
                "lang": item.get("lang"),
                "question": item["text"],
                "evidence": grading_evidence(item, manifest, evidence, labels),
                "prelabels": labels,
                "answer": scoring.blind_text(record["answer_text"]),
            }
        )
        mapping.append({"grading_id": gid, "id": item["id"], "arm": record["arm"]})
    order = hmac.new(key, b"view-order", hashlib.sha256).hexdigest()
    random.Random(order).shuffle(view)
    mapping.sort(key=lambda row: row["grading_id"])
    return view, mapping


def write_json(path, value):
    """Write JSON (UTF-8, indented), atomically."""
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    os.replace(temporary, path)


def append_record(stream, record):
    """Append one answer record and force it to disk."""
    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    stream.flush()
    os.fsync(stream.fileno())


def within(path, parent):
    """Whether ``path`` is ``parent`` or inside it (both resolved)."""
    path, parent = Path(path).resolve(), Path(parent).resolve()
    return path == parent or parent in path.parents


def production_inference():
    """ProductInference on the deployment profile, seeded per item on the wire."""
    from apps.harness.inference import ProductInference

    return ProductInference(
        transport=SeededTransport(lambda: httpx.AsyncHTTPTransport(trust_env=False))
    )


async def run(
    inputs, run_plan, tau, seed, state_dir, output_dir, inference, grading_dir, key=None
):
    """Retrieve, check determinism, then answer every arm; write every output file.

    Returns run_meta. An index failure, a deployment that is not ready or a determinism
    mismatch stops before CORE (DeterminismError). Each answer is appended to
    answers.jsonl as it arrives; run_meta.json is written before the first CORE call and
    on every exit (status "finished", "stopped_core_error_rate" or "interrupted"). The
    grading packet is written only for a run without an infrastructure failure.
    """
    items, orders = run_plan["items"], run_plan["orders"]
    key = key or secrets.token_bytes(32)
    meta_path = output_dir / "run_meta.json"
    meta = {
        **run_plan["summary"],
        "status": "retrieval",
        "started": datetime.now().astimezone().isoformat(timespec="seconds"),
        "owner_state": "empty (no memory, no AEVRA.md, no skill, no attachment)",
        "answer_path": "non-agent /chat (chat_options, host clock, passive block, complete)",
        "infrastructure_failure": False,
        "infrastructure_reason": None,
        # Point counts are taken by the operator before and after the run with the helper
        # used for the v3 retrieval run (qdrant_counts_before.txt, qdrant_counts_after.txt).
        "qdrant_counts": "operator files in the output directory",
        "grading_dir": str(grading_dir),
        "grading_key_sha256": hashlib.sha256(key).hexdigest(),
    }
    cleanup = {}
    meta["vector_cleanup"] = cleanup
    retrieved, names, failures = {}, {}, []
    try:
        retrieved, names, failures = await retrieve(
            inputs["manifest"], items, state_dir, cleanup
        )
    except Exception as error:
        meta.update(
            infrastructure_failure=True,
            infrastructure_reason="retrieval_failed",
            retrieval_error=str(getattr(error, "code", None) or type(error).__name__),
        )
    except SystemExit as error:
        # benchmark_index exits with "rag_not_ready reasons=..." or "no_document_indexed".
        code = str(error.code or "")
        meta.update(
            infrastructure_failure=True,
            infrastructure_reason=code.split(" ")[0] or "retrieval_failed",
            retrieval_error=code,
        )
    except BaseException as error:
        meta.update(
            status="interrupted",
            infrastructure_failure=True,
            infrastructure_reason="interrupted",
            interrupt=type(error).__name__,
        )
        write_json(meta_path, meta)
        raise
    meta["index_failures"] = failures
    write_json(
        output_dir / "retrieval.json",
        {
            item_id: [
                {
                    "file_key": h["file_key"],
                    "score": h["score"],
                    "chunk_id": h.get("chunk_id"),
                }
                for h in hits
            ]
            for item_id, hits in retrieved.items()
        },
    )
    if meta["infrastructure_failure"]:
        pass
    elif failures:
        meta.update(infrastructure_failure=True, infrastructure_reason="index_failed")
    else:
        meta["determinism"] = check_determinism(retrieved, inputs["report"], tau)
        if not meta["determinism"]["passed"]:
            meta.update(
                infrastructure_failure=True,
                infrastructure_reason="retrieval_determinism",
            )
    if cleanup.get("failed"):
        meta.update(infrastructure_failure=True, infrastructure_reason="vector_cleanup")
    if meta["infrastructure_failure"]:
        LOGGER.error(
            "rag_answers_aborted_before_core reason=%s", meta["infrastructure_reason"]
        )
        meta["status"] = "aborted_before_core"
        write_json(meta_path, meta)
        raise DeterminismError(meta["infrastructure_reason"])
    now = clock()
    planned = len(items) * len(ARMS)
    allowed = scoring.max_errors(planned)
    answers = []
    model_ids = set()
    counted = 0
    status = "interrupted"
    meta["status"] = "core"
    write_json(meta_path, meta)
    stream = (output_dir / "answers.jsonl").open("a", encoding="utf-8")
    transport = getattr(inference, "transport", None)
    try:
        for item in items:
            llama_seed = item_seed(seed, item["id"])
            # The item's seed is set for its two calls only (calls run one at a time).
            seeding = (
                transport.seeded(llama_seed)
                if isinstance(transport, SeededTransport)
                else contextlib.nullcontext()
            )
            with seeding:
                for position, arm in enumerate(orders[item["id"]]):
                    record, report = await answer_one(
                        inference,
                        item,
                        arm,
                        position,
                        retrieved[item["id"]],
                        names,
                        tau,
                        now,
                        inputs,
                    )
                    record["llama_seed"] = llama_seed
                    answers.append(record)
                    append_record(stream, record)
                    if report.get("model_id"):
                        model_ids.add(report["model_id"])
                    if report.get("preset_selected"):
                        meta["preset_selected"] = report["preset_selected"]
                    if (
                        record["error"]
                        and record["error"] not in scoring.INFRA_EXEMPT_ERRORS
                    ):
                        counted += 1
                    if counted > allowed:
                        break
            if counted > allowed:
                break
        status = "stopped_core_error_rate" if counted > allowed else "answered"
    except BaseException as error:
        meta["interrupt"] = type(error).__name__
        raise
    finally:
        stream.close()
        meta.update(
            status=status,
            finished=datetime.now().astimezone().isoformat(timespec="seconds"),
            model_ids=sorted(model_ids),
            calls_attempted=len(answers),
            core_errors=counted,
            core_error_rate=counted / planned if planned else 1.0,
            generation_errors=sum(
                1 for r in answers if r["error"] in scoring.INFRA_EXEMPT_ERRORS
            ),
            error_codes=sorted({r["error"] for r in answers if r["error"]}),
        )
        if isinstance(transport, SeededTransport):
            meta["sampling_sent"] = transport.sampling_sent()
        if status == "interrupted":
            meta.update(
                infrastructure_failure=True, infrastructure_reason="interrupted"
            )
        elif meta["core_error_rate"] > scoring.MAX_ERROR_RATE + scoring.RATE_SLACK:
            meta.update(
                infrastructure_failure=True, infrastructure_reason="core_error_rate"
            )
        write_json(meta_path, meta)
    if not meta["infrastructure_failure"]:
        view, mapping = grading_rows(
            answers, items, inputs["manifest"], inputs["evidence"], key
        )
        grading_dir.mkdir(parents=True, exist_ok=True)
        scoring.write_jsonl(grading_dir / "grading_view.jsonl", view)
        shutil.copyfile(RUBRIC, grading_dir / "answer_rubric.md")
        scoring.write_jsonl(output_dir / "grading_map.jsonl", mapping)
        write_json(output_dir / "grading_key.json", {"hmac_sha256_key": key.hex()})
        os.chmod(output_dir / "grading_key.json", 0o600)
        meta.update(
            status="finished",
            grading_rows=len(view),
            grading_view_sha256=sha256_file(grading_dir / "grading_view.jsonl"),
        )
        write_json(meta_path, meta)
    LOGGER.info(
        "rag_answers_done calls=%d errors=%d status=%s infrastructure_failure=%s",
        len(answers),
        counted,
        meta["status"],
        meta["infrastructure_failure"],
    )
    return meta


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", default=str(MANIFEST))
    parser.add_argument("--evidence", default=str(EVIDENCE))
    parser.add_argument("--retrieval-report", required=True)
    parser.add_argument("--tau", type=float, required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument(
        "--state-dir", default=str(Path.home() / ".cache/aevra-rag-answers-bench")
    )
    parser.add_argument("--output-dir")
    parser.add_argument(
        "--grading-dir",
        help="blind packet for graders; outside the repository and the output directory",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--live", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    if args.seed != SEED:
        raise SystemExit("seed_not_registered")
    inputs = load_inputs(args.manifest, args.evidence, args.retrieval_report, args.tau)
    run_plan = plan(inputs, args.tau, args.seed)
    print(json.dumps(run_plan["summary"], indent=2))
    if args.dry_run:
        return 0
    if inputs["report_sha256"] != OFFICIAL_REPORT_SHA256:
        raise SystemExit("not_the_official_report")
    if not run_plan["summary"]["rubric_registered"]:
        raise SystemExit("rubric_not_registered")
    checks = run_plan["summary"]["registration"]["checks"]
    if not all(checks.values()):
        missing = ",".join(name for name, ok in checks.items() if not ok)
        raise SystemExit(f"answer_tier_not_registered missing={missing}")
    if not args.output_dir or not args.grading_dir:
        parser.error("--live needs --output-dir and --grading-dir")
    output_dir = Path(args.output_dir).resolve()
    grading_dir = Path(args.grading_dir).resolve()
    if (
        within(grading_dir, ROOT)
        or within(grading_dir, output_dir)
        or within(output_dir, grading_dir)
    ):
        raise SystemExit("grading_dir_not_isolated")
    if grading_dir.exists() and any(grading_dir.iterdir()):
        raise SystemExit("grading_dir_not_empty")
    output_dir.mkdir(parents=True, exist_ok=True)
    if any((output_dir / name).exists() for name in OUTPUTS):
        raise SystemExit("output_dir_has_a_run")
    state_dir = Path(args.state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        meta = asyncio.run(
            run(
                inputs,
                run_plan,
                args.tau,
                args.seed,
                state_dir,
                output_dir,
                production_inference(),
                grading_dir,
            )
        )
    except DeterminismError:
        return 2
    print(
        json.dumps(
            {
                key: meta.get(key)
                for key in (
                    "status",
                    "calls",
                    "calls_attempted",
                    "core_errors",
                    "core_error_rate",
                    "generation_errors",
                    "infrastructure_failure",
                    "infrastructure_reason",
                    "grading_rows",
                )
            },
            indent=2,
        )
    )
    return 2 if meta["infrastructure_failure"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
