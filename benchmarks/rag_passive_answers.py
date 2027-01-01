"""Shared parts of the passive-RAG v3 answer tier (ADR-216 §9.6) for the S0 baseline.

The v3 run answered every held-out item twice, without (A0) and with (A1) a passive block.
The product no longer has that block, so the run itself is closed: its results stay in
``docs/RAG_PASSIVE_ANSWERS_V3_RESULT.md`` and are re-scored with
``rag_passive_answer_scoring``. What stays here is what ``rag_s0_tool_path`` (the baseline
that gates ASSISTANT_RAG_TOOL_GUARD) uses: the frozen v3 inputs and item selection, the
retrieval determinism check against the official report, the per-item llama.cpp seed
(``SeededTransport`` only appends ``seed`` to a chat completion body on the wire) and the
blind grading ids and evidence. No question, passage or answer text is logged.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks import passive_v3 as pr  # noqa: E402
from benchmarks import rag_passive_answer_scoring as scoring  # noqa: E402
from benchmarks import rag_passive_hit_at_k as bench  # noqa: E402

LOGGER = logging.getLogger("rag_passive_answers")
FIXTURES = ROOT / "benchmarks/fixtures/rag_hit5_v3"
MANIFEST = FIXTURES / "manifest.json"
EVIDENCE = FIXTURES / "evidence.json"
RUBRIC = FIXTURES / "answer_rubric.md"
# ADR-216 §9.10 and §9.11: the frozen v3 set and its one official retrieval report.
V3_MANIFEST_SHA256 = "21af8d2df1f158b311d5c8e1c5941f326e89f723feabc00eadd453401ea2edff"
V3_EVIDENCE_SHA256 = "b59fa68f299ba25f1786bc8b46600e30e1df38d5da57fd027de171f65893f8a0"
OFFICIAL_REPORT_SHA256 = (
    "0cb1d44d8f618154a82ae7ab1caa6fa05dc7d0547f6d6613e27fe8f552a11313"
)
REGISTERED_TAU = 0.47
SEED_MASK = 0x7FFFFFFF
# Body keys that carry the production sampling; recorded as sent, never changed.
SAMPLING_KEYS = ("temperature", "top_p", "top_k", "thinking_budget_tokens")
# Fixed host clock (ISO 8601, host time zone offset) for every request of the run.
CLOCK = "2026-12-14T09:00:00+07:00"
# Score drift allowed between this run's search and the official raw rows.
SCORE_TOLERANCE = 1e-4
COMPLETIONS = "/v1/chat/completions"


def item_seed(seed, item_id):
    """The llama.cpp seed of one item: the same for every arm, different by item."""
    digest = hashlib.sha256(f"{seed}:{item_id}".encode()).digest()
    return int.from_bytes(digest[:4], "big") & SEED_MASK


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


def counts(items):
    """Item counts per kind and subtype."""
    table = {}
    for item in items:
        key = item["kind"] if item["kind"] != "near" else f"near:{item['subtype']}"
        table[key] = table.get(key, 0) + 1
    table["total"] = len(items)
    return table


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
    if (
        "status=INCOMPLETE" in str(error)
        or getattr(error, "status", None) == "INCOMPLETE"
    ):
        return "generation_incomplete"
    return str(getattr(error, "code", None) or type(error).__name__)


def usage_of(result):
    """Integer token counts of a completion (no text)."""
    usage = result.get("usage") if isinstance(result, dict) else None
    if not isinstance(usage, dict):
        return None
    return {key: value for key, value in usage.items() if isinstance(value, int)}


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
