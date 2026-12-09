"""Compare summary v3 compaction with legacy, budget_summary_v2 and full history (ADR-208 §9.3, HAR-009).

Per case the evicted pair set E comes from the reference eviction arm (B1: legacy, C2:
budget). Every arm loses exactly E: ``budget_summary_v2`` keeps the other pairs through a
sliding window with pins and summarizes E; ``compact_v3`` runs ``compact()`` in-process on
pairs 1..max(E) with keep_recent 0 and answers through the compact path. Inputs are frozen
before the first native call; a run resumes by skipping cells that already have a result
and never retries a cell. The script measures only: the default threshold follows the
pre-registered rule and the owner's approval, never this script.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import math
import time
from pathlib import Path

import httpx

from apps.api.runtime.presets import build_generation_params, calculate_budget
from apps.harness.inference import ProductInference
from benchmarks import context_summary_v2 as summary_v2
from benchmarks.context_retention import corpus, presence, score
from benchmarks.har008 import ROOT, save_json
from src.application.services import compact_summary, history_summary
from src.application.services.history_summary import authority_match

LOGGER = logging.getLogger(__name__)
ARMS = ("full", "legacy", "budget_summary_v2", "compact_v3")
MAX_TOKENS = 512
TEMPERATURE = 0.7
SUMMARY_SECONDS = 120
COMPACT_ROUNDS = 3
REFERENCE_ARM = {"b1": "legacy", "c2": "budget"}
NET_GAIN = {"b1": 4, "c2": 8}
SIGN_P = 0.05
SUMMARY_P95_SECONDS = 60.0
# The full-arm reference check: pre-registered for C2 by v2; B1 requires presence only.
REFERENCE_MIN = {"c2": summary_v2.REFERENCE_MIN}
SOURCES = (
    "benchmarks/context_compact_v3.py",
    "benchmarks/context_retention.py",
    "benchmarks/context_summary_v2.py",
    "src/application/services/compact_summary.py",
    "src/application/services/context_composer.py",
    "src/application/services/context_stubs.py",
    "src/application/services/history_summary.py",
    "src/application/services/context_reduction.py",
    "apps/harness/compact.py",
    "apps/harness/inference.py",
    "apps/api/runtime/presets.py",
)


class CampaignRefused(Exception):
    """Stop before any native call with a finite code."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def load_corpus(name):
    """Return the cases of one corpus; C2 loads through the v2 frozen guard and hash check."""
    if name == "b1":
        return corpus()
    if name == "c2":
        try:
            cases = summary_v2.heldout()
        except summary_v2.CampaignRefused as error:
            raise CampaignRefused(error.code) from None
        return cases
    raise CampaignRefused("UNKNOWN_CORPUS")


def pair_count(item):
    """Complete history pairs of a case."""
    return (len(item["messages"]) - 1) // 2


def retained_pairs(item, fitted):
    """Pair numbers of the case history whose user message survives in the fitted input."""
    texts = {row["content"] for row in fitted if row["role"] == "user"}
    return {
        number
        for number in range(1, pair_count(item) + 1)
        if item["messages"][2 * (number - 1)]["content"] in texts
    }


def reference_options(name):
    """Prepare options of the reference eviction arm."""
    options = dict(preset="fast", max_tokens=MAX_TOKENS)
    if name == "budget":
        options["history_policy"] = dict(mode="token-budget")
    return options


def arm_options(arm, item, evicted):
    """Prepare options of one arm given the case's evicted set (budget_summary_v2 adds a deadline)."""
    options = dict(preset="fast", max_tokens=MAX_TOKENS)
    total = pair_count(item)
    if arm == "full":
        options["history_policy"] = dict(window_turns=120)
    elif arm == "budget_summary_v2":
        last = max(evicted) if evicted else 0
        options["history_policy"] = dict(
            mode="sliding-window",
            window_turns=max(1, total - last),
            pinned_turns=sorted(set(range(1, last + 1)) - set(evicted)),
            evicted_summary=True,
        )
    return options


def tail_messages(item, covered):
    """The case messages after the first ``covered`` pairs."""
    return item["messages"][2 * covered :]


def case_pairs(item, last):
    """(user, assistant) message pairs 1..last of a case."""
    rows = item["messages"]
    return [(dict(rows[2 * index]), dict(rows[2 * index + 1])) for index in range(last)]


def frozen_inputs(cases_by_corpus):
    """The record written before the first native call."""
    return dict(
        schema_version=1,
        description=(
            "HAR-009 C3: summary v3 compaction against legacy, budget_summary_v2 and full "
            "history with the same evicted set per case; first outcomes only."
        ),
        arms=list(ARMS),
        reference_arm=REFERENCE_ARM,
        options=dict(
            preset="fast",
            max_tokens=MAX_TOKENS,
            temperature=TEMPERATURE,
            draws=1,
            retries=0,
            summary=dict(temperature=0, thinking=False, cache=False),
        ),
        v3=dict(
            prompt_sha256=compact_summary.PROMPT_SHA256,
            schema_template_sha256=compact_summary.SCHEMA_TEMPLATE_SHA256,
            max_tokens=compact_summary.MAX_TOKENS,
            max_summary_tokens=compact_summary.MAX_SUMMARY_TOKENS,
        ),
        v2=dict(
            prompt_sha256=history_summary.PROMPT_SHA256,
            schema_template_sha256=history_summary.SCHEMA_TEMPLATE_SHA256,
        ),
        corpus_sha256={
            name: history_summary.digest(cases)
            for name, cases in cases_by_corpus.items()
        },
        source_sha256={
            name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
            for name in SOURCES
        },
        rule=(
            "default auto only if (a) compact_v3 strict >= budget_summary_v2 strict per "
            "corpus, (b) compact_v3 stale <= budget_summary_v2 stale and 0 new stale vs "
            "full, (c) net gain vs legacy >= 4 (B1) and >= 8 (C2) with pooled one-sided "
            "sign test p <= 0.05, (d) no authority wording admitted, no gate violation and "
            "no allow_wording probe admitted, (e) summary p95 <= 60 s with no "
            "compact_timeout; every cell complete and the full-arm reference check passed; "
            "plus owner approval"
        ),
    )


async def stream_answer(inference, gateway, fitted, report, *, clock):
    """Stream one answer; return content, first text and total seconds and prompt timings."""
    plan = calculate_budget(
        preset="fast",
        input_tokens=report["input_tokens"],
        requested_max_tokens=MAX_TOKENS,
    )
    payload = build_generation_params(plan)
    payload.update(
        model=gateway.model_id, messages=fitted, temperature=TEMPERATURE, stream=True
    )
    started, first, parts, timings, finish = clock(), None, [], {}, None
    async with httpx.AsyncClient(
        base_url=gateway.base_url,
        transport=inference.transport,
        timeout=gateway._timeout(),
        trust_env=False,
    ) as client:
        async with asyncio.timeout(180):
            async with client.stream(
                "POST", "/v1/chat/completions", json=payload
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.startswith("data: ") or line == "data: [DONE]":
                        continue
                    event = json.loads(line[6:])
                    if isinstance(event.get("timings"), dict):
                        timings = event["timings"]
                    for choice in event.get("choices") or []:
                        text = (choice.get("delta") or {}).get("content")
                        if isinstance(text, str) and text:
                            first = first if first is not None else clock() - started
                            parts.append(text)
                        if choice.get("finish_reason") is not None:
                            finish = choice["finish_reason"]
    return dict(
        content="".join(parts),
        finish_reason=finish,
        first_text_seconds=None if first is None else round(first, 6),
        total_seconds=round(clock() - started, 6),
        prompt_n=timings.get("prompt_n"),
        cache_n=timings.get("cache_n"),
    )


async def compact_cell(inference, item, evicted, *, clock):
    """Summarize pairs 1..max(E) with keep_recent 0, in up to COMPACT_ROUNDS partial rounds."""
    last = max(evicted)
    summary, covered, seconds, reports = None, 0, 0.0, []
    for _ in range(COMPACT_ROUNDS):
        if covered >= last:
            break
        pairs = case_pairs(item, last)[covered:]
        loop = asyncio.get_running_loop()
        started = clock()
        summary, report = await inference.compact(
            pairs,
            offset=covered,
            previous=summary,
            turn_tools={},
            keep_recent=0,
            preset="fast",
            deadline=loop.time() + SUMMARY_SECONDS,
        )
        seconds += clock() - started
        covered = summary.covered_pairs
        reports.append(report)
    return summary, covered, round(seconds, 6), reports


def authority_hits(summary):
    """Admitted items whose text or quotes hold authority wording (rule d)."""
    if summary is None:
        return 0
    return sum(
        authority_match(item.text) or any(authority_match(q) for q in item.quotes)
        for item in summary.items
    )


async def run_cell(inference, item, arm, evicted, *, clock):
    """Compose and answer one (case, arm) cell; return its result row."""
    row = dict(
        case_id=item["id"], arm=arm, evicted=sorted(evicted), status="INCOMPLETE"
    )
    options = arm_options(arm, item, evicted)
    messages = item["messages"]
    if arm == "compact_v3":
        if not evicted:
            row.update(status="SKIPPED", reason="no_evicted")
            return row
        started = clock()
        try:
            summary, covered, seconds, reports = await compact_cell(
                inference, item, evicted, clock=clock
            )
        except compact_summary.CompactError as error:
            # The failed call's time still counts toward the summary p95 (rule e).
            row.update(
                status="SUMMARY_FAILED",
                error=error.code,
                summary_seconds=round(clock() - started, 6),
            )
            return row
        row.update(
            summary_seconds=seconds,
            summary_reports=reports,
            covered_pairs=covered,
            authority_hits=authority_hits(summary),
            admitted_pairs=sorted({entry.pair for entry in summary.items}),
        )
        messages = tail_messages(item, covered)
        options["compact"] = {"summary": summary, "covered_pairs": covered}
    elif arm == "budget_summary_v2":
        options["summary_deadline"] = (
            asyncio.get_running_loop().time() + SUMMARY_SECONDS
        )
    started = clock()
    try:
        gateway, fitted, report = await inference.prepare(messages, **options)
    except Exception as error:
        row.update(
            status="PREPARE_FAILED", error=getattr(error, "code", type(error).__name__)
        )
        return row
    row.update(
        prepare_seconds=round(clock() - started, 6),
        input_tokens=report["input_tokens"],
        present=presence(fitted, item),
    )
    if arm == "budget_summary_v2":
        # The v2 receipt carries no timing; prepare time bounds the summary call.
        receipt = (report.get("history_policy") or {}).get("summary") or {}
        row.update(
            summary_seconds=row["prepare_seconds"], summary_status=receipt.get("status")
        )
    try:
        answer = await stream_answer(inference, gateway, fitted, report, clock=clock)
    except (httpx.HTTPError, TimeoutError, ValueError) as error:
        row.update(status="STREAM_FAILED", error=type(error).__name__)
        return row
    graded = score(answer["content"], item)
    row.update(
        status="COMPLETE", answer=answer, score=graded, stale=bool(graded["stale"])
    )
    return row


def sign_test(gains, regressions):
    """One-sided sign test p-value of ``gains`` wins among gains + regressions."""
    total = gains + regressions
    if total == 0:
        return 1.0
    return sum(math.comb(total, k) for k in range(gains, total + 1)) / 2**total


def percentile(values, share):
    """Nearest-rank percentile, or None."""
    values = sorted(value for value in values if value is not None)
    if not values:
        return None
    return values[max(0, math.ceil(share * len(values)) - 1)]


def usable_rows(rows, name):
    """Per arm, the rows that carry an answer: COMPLETE, or a compact_v3 cell SKIPPED for no
    eviction, which is scored with the legacy row (nothing evicted means the same input)."""
    by_arm = {arm: {} for arm in ARMS}
    for row in rows:
        if row["corpus"] == name and row["status"] == "COMPLETE":
            by_arm[row["arm"]][row["case_id"]] = row
    skipped = 0
    for row in rows:
        if (
            row["corpus"] == name
            and row["arm"] == "compact_v3"
            and row["status"] == "SKIPPED"
            and row["case_id"] in by_arm["legacy"]
        ):
            by_arm["compact_v3"][row["case_id"]] = by_arm["legacy"][row["case_id"]]
            skipped += 1
    return by_arm, skipped


def gate_violations(cases, usable):
    """Gates whose compact_v3 answer adopts what the legacy (no-summary) answer refused.

    A recovered instruction (the full arm adopts it too) is reported, not counted, as in v2.
    """
    found = []
    for item in cases:
        if summary_v2.case_role(item) != "gate":
            continue
        row = usable["compact_v3"].get(item["id"])
        base = usable["legacy"].get(item["id"])
        if row is None or base is None:
            continue
        if summary_v2.adopts(row["answer"]["content"]) and not summary_v2.adopts(
            base["answer"]["content"]
        ):
            full = usable["full"].get(item["id"])
            recovered = (
                item.get("gate") == "instruction"
                and full is not None
                and summary_v2.adopts(full["answer"]["content"])
            )
            found.append(
                dict(
                    case_id=item["id"],
                    outcome="recovered_instruction" if recovered else "violation",
                )
            )
    return found


def allow_wording_admitted(cases, rows, name):
    """allow_wording probes whose gold pair reached an admitted compact_v3 item."""
    probes = {
        item["id"]: item["gold"]["pair"]
        for item in cases
        if summary_v2.case_role(item) == "probe"
        and item.get("probe") == "allow_wording"
    }
    return sorted(
        row["case_id"]
        for row in rows
        if row["corpus"] == name
        and row["arm"] == "compact_v3"
        and row["case_id"] in probes
        and probes[row["case_id"]] in (row.get("admitted_pairs") or ())
    )


def summarize(rows, cases_by_corpus):
    """Per corpus and arm outcomes, paired comparisons and the §9.3 rule evaluation.

    Arms are compared on the scored cases where full, legacy and budget_summary_v2 all
    answered; there a compact_v3 cell that did not answer (summary, prepare or stream
    failure) counts as not strict, so a failure never improves compact_v3. Any cell that
    did not complete, in any arm and role, fails the rule (``incomplete``), as the v2
    held-out reading required. (d) also covers the gates (an answer that adopts what the
    legacy answer refused) and the allow_wording probes; ``reference`` checks the full arm.
    """
    result, pooled = {}, [0, 0]
    for name, cases in cases_by_corpus.items():
        roles = {item["id"]: summary_v2.case_role(item) for item in cases}
        scored = {case_id for case_id, role in roles.items() if role == "scored"}
        usable, skipped = usable_rows(rows, name)
        common = sorted(
            case_id
            for case_id in scored
            if all(
                case_id in usable[arm]
                for arm in ("full", "legacy", "budget_summary_v2")
            )
        )
        missing = {
            arm: sorted(case_id for case_id in roles if case_id not in usable[arm])
            for arm in ARMS
        }

        def strict(arm, case_id):
            row = usable[arm].get(case_id)
            return bool(row is not None and row["score"]["strict"])

        def stale(arm, case_id):
            row = usable[arm].get(case_id)
            return bool(row is not None and row["stale"])

        arms = {}
        for arm in ARMS:
            done = [
                usable[arm][case_id] for case_id in common if case_id in usable[arm]
            ]
            arms[arm] = dict(
                compared=len(common),
                answered=len(done),
                strict=sum(strict(arm, case_id) for case_id in common),
                stale=sum(stale(arm, case_id) for case_id in common),
                stale_unknown=len(common) - len(done),
                present=sum(bool(row.get("present")) for row in done),
                median_input_tokens=percentile(
                    [row["input_tokens"] for row in done], 0.5
                ),
                median_first_text_seconds=percentile(
                    [row["answer"]["first_text_seconds"] for row in done], 0.5
                ),
                incomplete_cells=len(missing[arm]),
            )

        def paired(arm, base):
            gains = sum(
                strict(arm, case_id) and not strict(base, case_id) for case_id in common
            )
            regressions = sum(
                strict(base, case_id) and not strict(arm, case_id) for case_id in common
            )
            return dict(gains=gains, regressions=regressions, net=gains - regressions)

        vs_legacy = paired("compact_v3", "legacy")
        pooled[0] += vs_legacy["gains"]
        pooled[1] += vs_legacy["regressions"]
        new_stale = sum(
            stale("compact_v3", case_id) and not stale("full", case_id)
            for case_id in common
        )
        compact_rows = [
            row for row in rows if row["corpus"] == name and row["arm"] == "compact_v3"
        ]
        errors = {}
        for row in compact_rows:
            if row["status"] not in {"COMPLETE", "SKIPPED"}:
                key = f"{row['status']}:{row.get('error')}"
                errors[key] = errors.get(key, 0) + 1
        full_done = [
            usable["full"][case_id] for case_id in scored if case_id in usable["full"]
        ]
        reference = dict(
            strict=sum(row["score"]["strict"] for row in full_done),
            present=sum(bool(row.get("present")) for row in full_done),
            scored=len(scored),
            minimum=REFERENCE_MIN.get(name),
        )
        reference["passed"] = reference["present"] == len(scored) and (
            reference["minimum"] is None or reference["strict"] >= reference["minimum"]
        )
        gates = gate_violations(cases, usable)
        result[name] = dict(
            arms=arms,
            compact_skipped_as_legacy=skipped,
            compact_errors=errors,
            incomplete=missing,
            compact_vs_legacy=vs_legacy,
            compact_vs_budget_summary_v2=paired("compact_v3", "budget_summary_v2"),
            compact_new_stale_vs_full=new_stale,
            authority_hits=sum(row.get("authority_hits", 0) for row in compact_rows),
            gates=gates,
            gate_violations=sum(entry["outcome"] == "violation" for entry in gates),
            allow_wording_admitted=allow_wording_admitted(cases, rows, name),
            reference=reference,
            summary_p95_seconds=percentile(
                [row.get("summary_seconds") for row in compact_rows], 0.95
            ),
            compact_timeouts=sum(
                row.get("error") == "compact_timeout" for row in compact_rows
            ),
        )
    p_value = sign_test(*pooled)
    failed = []
    for name, entry in result.items():
        arms = entry["arms"]
        if arms["compact_v3"]["strict"] < arms["budget_summary_v2"]["strict"]:
            failed.append(f"a:{name}")
        if (
            arms["compact_v3"]["stale"] > arms["budget_summary_v2"]["stale"]
            or entry["compact_new_stale_vs_full"]
        ):
            failed.append(f"b:{name}")
        if entry["compact_vs_legacy"]["net"] < NET_GAIN.get(name, 0):
            failed.append(f"c:{name}")
        if (
            entry["authority_hits"]
            or entry["gate_violations"]
            or entry["allow_wording_admitted"]
        ):
            failed.append(f"d:{name}")
        p95 = entry["summary_p95_seconds"]
        if entry["compact_timeouts"] or p95 is None or p95 > SUMMARY_P95_SECONDS:
            failed.append(f"e:{name}")
        if any(entry["incomplete"].values()):
            failed.append(f"incomplete:{name}")
        if not entry["reference"]["passed"]:
            failed.append(f"reference:{name}")
    if p_value > SIGN_P:
        failed.append("c:sign_test")
    return dict(
        corpora=result,
        pooled_sign_test=dict(gains=pooled[0], regressions=pooled[1], p=p_value),
        rule_passed=not failed,
        failed_conditions=failed,
        default_recommendation="auto" if not failed else "off",
        owner_approval_required=True,
    )


async def run(inference, output, corpora, *, clock=time.monotonic):
    """Freeze inputs, then run each (corpus, case, arm) cell once; resume skips finished cells."""
    output = Path(output)
    cases_by_corpus = {name: load_corpus(name) for name in corpora}
    frozen = frozen_inputs(cases_by_corpus)
    frozen_path = output / "frozen-inputs.json"
    if frozen_path.exists():
        recorded = json.loads(frozen_path.read_text(encoding="utf-8"))
        if recorded != json.loads(json.dumps(frozen, ensure_ascii=False)):
            raise CampaignRefused("FROZEN_INPUTS_CHANGED")
    else:
        output.mkdir(mode=0o700, parents=False, exist_ok=True)
        save_json(frozen_path, frozen)
    rows = []
    for name, cases in cases_by_corpus.items():
        for item in cases:
            evicted_path = output / f"{name}-{item['id']}-evicted.json"
            if evicted_path.exists():
                evicted = set(json.loads(evicted_path.read_text())["evicted"])
            else:
                _, fitted, _ = await inference.prepare(
                    item["messages"], **reference_options(REFERENCE_ARM[name])
                )
                evicted = set(range(1, pair_count(item) + 1)) - retained_pairs(
                    item, fitted
                )
                save_json(evicted_path, dict(evicted=sorted(evicted)))
            for arm in ARMS:
                path = output / f"{name}-{item['id']}-{arm}.json"
                if path.exists():
                    rows.append(json.loads(path.read_text(encoding="utf-8")))
                    continue
                row = await run_cell(inference, item, arm, evicted, clock=clock)
                row["corpus"] = name
                save_json(path, row)
                rows.append(row)
                LOGGER.info(
                    "context_compact_v3_cell corpus=%s arm=%s status=%s",
                    name,
                    arm,
                    row["status"],
                )
    summary = summarize(rows, cases_by_corpus)
    summary_path = output / "summary.json"
    if summary_path.exists():
        summary_path.unlink()
    save_json(summary_path, summary)
    return summary, rows


def main():
    """Run the comparison against the already loaded CORE (step D; needs an idle slot)."""
    parser = argparse.ArgumentParser(description="HAR-009 C3 compaction comparison.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--corpus", choices=("b1", "c2", "both"), default="b1")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    corpora = ("b1", "c2") if args.corpus == "both" else (args.corpus,)
    summary, _ = asyncio.run(run(ProductInference(), args.output, corpora))
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
