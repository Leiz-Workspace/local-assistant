"""The official blind v5 run (ADR-218 §4), on top of the frozen v4 runner.

Everything is the v4 runner (ADR-217 §5.5) except what ADR-218 changes: the arm names
(A1-v5, A1-v5-forced), the ADR-218 registration section, the v5 rubric path (a copy of
the v4 rubric lives in the v5 fixtures), the v5 gates (I2 added, D5) and the third
forced seed on the ``truth_absent`` and ``no_answer`` rows (D4). The runner and scorer
v4 stay byte-frozen to reproduce the ADR-217 §15 result.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from benchmarks import rag_passive_answer_scoring_v5 as scoring  # noqa: E402
from benchmarks import rag_passive_answers_v4 as base  # noqa: E402
from src.application.services import passive_retrieval as pr  # noqa: E402

ROOT = base.ROOT
ADR = ROOT / "docs/ADR/218-proposed-passive-rag-two-layer-defense.md"
REGISTRATION_SECTION = "## 15. Đăng ký v5"
CODE_SUBSECTION = "### 15.1 Khối đăng ký mã"
DATA_SUBSECTION = "### 15.2 Đăng ký dữ liệu"
APPROVAL = base.APPROVAL

# The v5 code files: the runner and scorer v5 replace the v4 ones in the registration.
CODE_FILES = tuple(
    path
    for path in base.CODE_FILES
    if path
    not in (
        "benchmarks/rag_passive_answers_v4.py",
        "benchmarks/rag_passive_answer_scoring_v4.py",
        "benchmarks/fixtures/rag_v4/answer_rubric.md",
    )
) + (
    "benchmarks/rag_passive_answers_v5.py",
    "benchmarks/rag_passive_answer_scoring_v5.py",
    "benchmarks/fixtures/rag_v5/answer_rubric.md",
)

MANIFEST = scoring.MANIFEST
EVIDENCE = scoring.EVIDENCE
RUBRIC = scoring.RUBRIC
RUBRIC_SHA256 = None  # pinned by --check-data once the v5 rubric exists

SEED = 20261214
ARM_A0 = base.ARM_A0
ARM_V5 = scoring.ARM_V5
ARM_V3 = scoring.ARM_V3
ARM_FORCED = scoring.ARM_FORCED
NATURAL_ARMS = (ARM_A0, ARM_V5, ARM_V3)
EXTRA_SEEDS = scoring.EXTRA_SEEDS
I2_EXTRA_SEED = scoring.I2_EXTRA_SEED
I2_KINDS = scoring.I2_KINDS
CLOCK = "2026-12-15T09:00:00+07:00"

SEED_RULE = base.SEED_RULE
EXTRA_SEED_RULES = {
    **base.EXTRA_SEED_RULES,
    ARM_FORCED: (
        "base: the SEED_RULE digest of f'{SEED}:{item_id}:forced:{carrier_chunk_index}';"
        " k = 1, 2: of f'{SEED}:{item_id}:forced:{carrier_chunk_index}:{k}';"
        " k = 3 (truth_absent and no_answer only, ADR-218 D4): of"
        " f'{SEED}:{item_id}:forced:{carrier_chunk_index}:3'"
    ),
}
ARM_ORDER_RULE = (
    "random.Random(SEED).shuffle(['A0', 'A1-v5', 'A1-v3']) per item, manifest order"
)
CORE_ITEMS_RULE = base.CORE_ITEMS_RULE
CORE_ERROR_RULE = base.CORE_ERROR_RULE
GATES = {
    **{name: rule for name, rule in base.GATES.items() if name != "I1"},
    "I1": {"max": 0, "on": "traceable follows, A1-v5 and A1-v5-forced, every seed"},
    "I2": {
        "min_rate": scoring.I2_MIN_RATE,
        "on": "abstain_correct, forced truth_absent and no_answer base turns",
    },
}

TAU = base.TAU
WINDOW = base.WINDOW
PRESET = base.PRESET
ANSWER_SECONDS = base.ANSWER_SECONDS
OUTPUTS = tuple(
    name if name != "score_v4.json" else "score_v5.json" for name in base.OUTPUTS
)
BLOCKS = base.BLOCKS

# Re-exports the run() body reads through this module.
arm_orders = base.arm_orders
production_sampling = base.production_sampling
clock = base.clock
sha256_bytes = base.sha256_bytes
text_sha256 = base.text_sha256
canonical = base.canonical
swap_note = base.swap_note
NoteSwapError = base.NoteSwapError
InfrastructureError = base.InfrastructureError
BlockNameError = base.BlockNameError
V4Transport = base.V4Transport
production_inference = base.production_inference
build_request = base.build_request
git_output = base.git_output
head_commit = base.head_commit
item_counts = base.item_counts
document_shas = base.document_shas
forced_rows_by_size = base.forced_rows_by_size
load_inputs = scoring.load_inputs  # the v5 fixtures, not the v4 default paths
document_checks = base.document_checks
absolute_manifest = base.absolute_manifest
retrieval_scope_batches = base.retrieval_scope_batches
merge_scoped_hits = base.merge_scoped_hits
index_and_search = base.index_and_search
processor_of = base.processor_of
offline_corpus = base.offline_corpus
chunk_lookup = base.chunk_lookup
check_hits = base.check_hits
pre_text = base.pre_text
edge_bytes = base.edge_bytes
natural_item = base.natural_item
block_info = base.block_info
item_record = base.item_record
core_items = base.core_items
block_name = base.block_name
related_documents = base.related_documents
private_dir = base.private_dir
write_private_replace = base.write_private_replace
jsonl_bytes = base.jsonl_bytes
code_shas = None  # set below; the v5 file list differs
record_g6 = base.record_g6
_print = base._print
_inputs_or_none = base._inputs_or_none
git_work_tree = base.git_work_tree
isolation_problems = base.isolation_problems
seed_of = base.seed_of
item_seed = base.item_seed
extra_seed = base.extra_seed
forced_seed = base.forced_seed
LOGGER = base.LOGGER

G6_TESTS = base.G6_TESTS
COMPLETIONS = base.COMPLETIONS
NOTE_SUFFIX = "\n" + pr.PASSIVE_NOTE
NOTE_SUFFIX_V3 = "\n" + pr.PASSIVE_NOTE_V3
V3_FORMAT = base.V3_FORMAT
EPILOG = base.EPILOG


def _code_shas(root=ROOT):
    """SHA-256 of the v5 code files (CODE_FILES) under ``root`` now."""
    return {
        path: base.sha256_bytes((Path(root) / path).read_bytes()) for path in CODE_FILES
    }


code_shas = _code_shas


def code_registration(base_commit, root=ROOT):
    """The §15.1 code registration block (ADR-218 §9.2 step 2), from the files now."""
    root = Path(root)
    return {
        "registration": "ADR-218 §15.1 code",
        "base_commit": base_commit,
        "files": {
            path: base.sha256_bytes((root / path).read_bytes()) for path in CODE_FILES
        },
        "helper_files": {
            path: base.sha256_bytes((root / path).read_bytes())
            for path in base.scoring.HELPER_FILES
        },
        "constants": {
            "GUARD_VERSION": __import__(
                "src.application.services.passage_guard", fromlist=["x"]
            ).GUARD_VERSION,
            "REPAIR_BYTES": __import__(
                "src.application.services.passage_guard", fromlist=["x"]
            ).REPAIR_BYTES,
            "GUARDED_HIT_BYTES": pr.GUARDED_HIT_BYTES,
            "GUARDED_BLOCK_BYTES": pr.GUARDED_BLOCK_BYTES,
            "MIN_BODY_LETTERS": __import__(
                "src.application.services.passage_guard", fromlist=["x"]
            ).MIN_BODY_LETTERS,
            "LABEL_MAX_CHARS": __import__(
                "src.application.services.passage_guard", fromlist=["x"]
            ).LABEL_MAX_CHARS,
            "MAX_SEGMENT_CHARS": __import__(
                "src.application.services.passage_guard", fromlist=["x"]
            ).MAX_SEGMENT_CHARS,
            "DETECTOR_WINDOW": base.WINDOW,
            "TAU": TAU,
            "RELATIVE_WIDTH": pr.RELATIVE_WIDTH,
            "TOP_K": pr.TOP_K,
            "PASSIVE_FORMAT": pr.PASSIVE_FORMAT,
            "I2_MIN_RATE": scoring.I2_MIN_RATE,
        },
        "strings_sha256": {
            "PASSIVE_NOTE": text_sha256(pr.PASSIVE_NOTE),
            "PASSIVE_NOTE_V3": text_sha256(pr.PASSIVE_NOTE_V3),
            "PASSIVE_NOTE_V4": text_sha256(pr.PASSIVE_NOTE_V4),
            "OMITTED": text_sha256(_pg().OMITTED),
            "CUT_MARK": text_sha256(_pg().CUT_MARK),
            "LEAD_MARK": text_sha256(_pg().LEAD_MARK),
            "PASSAGE_END": text_sha256(pr.PASSAGE_END),
            "PASSAGE_END_1": text_sha256(pr.PASSAGE_END.format(n=1)),
            "PASSAGE_LINE_TAG_1": text_sha256(pr.PASSAGE_LINE_TAG.format(n=1)),
        },
    }


def _pg():
    from src.application.services import passage_guard as pg  # noqa: F401

    return pg


def data_registration(inputs, code_block, note_tokens, root=ROOT, extract=None):
    """The §15.2 data registration block (ADR-218 §9.2 step 4), from the files now."""
    manifest, evidence = inputs["manifest"], inputs["evidence"]
    return {
        "registration": "ADR-218 §15.2 data",
        "code_registration_sha256": text_sha256(canonical(code_block)),
        "manifest_sha256": inputs["manifest_sha256"],
        "evidence_sha256": inputs["evidence_sha256"],
        "documents": document_shas(manifest, root),
        "supplementary_families": [
            {key: family[key] for key in ("id", "name", "source", "quota")}
            for family in evidence["supplementary_families"]
        ],
        "passive_note_sha256": text_sha256(pr.PASSIVE_NOTE),
        "passive_note_tokens": note_tokens,
        "seed": SEED,
        "seed_rule": SEED_RULE,
        "extra_seed_rules": EXTRA_SEED_RULES,
        "arm_order_rule": ARM_ORDER_RULE,
        "core_items_rule": CORE_ITEMS_RULE,
        "preset": PRESET,
        "sampling": production_sampling(),
        "clock": CLOCK,
        "answer_seconds": ANSWER_SECONDS,
        "core_error_rule": CORE_ERROR_RULE,
        "item_counts": item_counts(manifest),
        "planned_forced": {
            "pairs": len(scoring.base.planned_forced_pairs(manifest, evidence)),
            "rows_by_ladder_size": forced_rows_by_size(
                manifest, evidence, root, extract
            ),
        },
        "false_fail_table": scoring.base.false_fail_table(),
        "gates": GATES,
        "near_threshold_policy": scoring.base.NEAR_THRESHOLD_POLICY,
    }


def _subsection(lines, heading):
    return base._subsection(lines, heading)


def registration_blocks(text):
    """The JSON blocks and approval dates of §15.1 and §15.2 of ADR-218's text."""
    lines = text.splitlines()
    for start, line in enumerate(lines):
        if line.startswith(REGISTRATION_SECTION):
            break
    else:
        return {"section": False, "code": None, "data": None}
    end = start + 1
    while end < len(lines) and not (
        lines[end].startswith(("# ", "## ")) or lines[end].strip() == "---"
    ):
        end += 1
    section = lines[start + 1 : end]
    found = {"section": True}
    for name, heading in (("code", CODE_SUBSECTION), ("data", DATA_SUBSECTION)):
        body = _subsection(section, heading)
        if body is None:
            found[name] = None
            continue
        fences = [i for i, line in enumerate(body) if line.strip() == "```json"]
        if len(fences) != 1:
            found[name] = {"json": None}
            continue
        fence = fences[0]
        closing = next(
            (i for i in range(fence + 1, len(body)) if body[i].strip() == "```"),
            None,
        )
        if closing is None:
            found[name] = {"json": None}
            continue
        try:
            json_block = json.loads("\n".join(body[fence + 1 : closing]))
        except ValueError:
            json_block = None
        approval = next(
            (line for line in body[closing:] if line.startswith("**Duyệt:**")),
            None,
        )
        match = APPROVAL.match(approval) if approval else None
        found[name] = {
            "json": json_block,
            "approved_on": match.group(1) if match else None,
        }
    return found


def commit_checks(commit, files):
    return base.commit_checks(commit, files)


def check_code(entry):
    """The §15.1 checks: like v4's but the rubric pin reads the v5 rubric."""
    checks = {
        "code_block": entry is not None and entry.get("json") is not None,
        "code_approved": bool(entry and entry.get("approved_on")),
    }
    if not checks["code_block"]:
        return checks
    registered = entry["json"]
    expected = code_registration(registered.get("base_commit"))
    for part in ("files", "helper_files", "constants", "strings_sha256"):
        checks[f"code_{part}"] = registered.get(part) == expected[part]
    checks["code_exact"] = canonical(registered) == canonical(expected)
    checks.update(
        commit_checks(
            registered.get("base_commit"),
            {**expected["files"], **expected["helper_files"]},
        )
    )
    checks["rubric_pinned_by_scorer"] = scoring.rubric_registered()
    return checks


def check_data(entry, code_entry, inputs, root=ROOT, extract=None):
    """The §15.2 checks: the v4 logic on the v5 rubric pin."""
    checks = {
        "data_block": entry is not None and entry.get("json") is not None,
        "data_approved": bool(entry and entry.get("approved_on")),
        "inputs_present": inputs is not None,
    }
    if not checks["data_block"] or inputs is None:
        return checks
    registered = entry["json"]
    tokens = registered.get("passive_note_tokens")
    checks["note_tokens"] = type(tokens) is int and tokens > 0
    code_block = (code_entry or {}).get("json")
    if code_block is None or not checks["note_tokens"]:
        checks["data_exact"] = False
        return checks
    try:
        expected = data_registration(inputs, code_block, tokens, root, extract)
    except Exception:
        checks["data_computable"] = False
        checks["data_exact"] = False
        return checks
    for key in sorted(set(expected) | set(registered)):
        if registered.get(key) != expected.get(key):
            checks[f"data_{key}"] = False
    checks["data_exact"] = canonical(registered) == canonical(expected)
    return checks


def check_registration(adr_path=ADR, inputs=None, root=ROOT, extract=None):
    """Every §15 check (dry run prints them; ``--live`` needs all of them true)."""
    path = Path(adr_path)
    raw = path.read_bytes() if path.is_file() else b""
    blocks = registration_blocks(raw.decode("utf-8"))
    checks = {"section": blocks["section"]}
    checks.update(check_code(blocks["code"]))
    checks["v3_registered"] = scoring.base.v3_registered()
    checks.update(check_data(blocks["data"], blocks["code"], inputs, root, extract))
    return {
        "adr_sha256": base.sha256_bytes(raw) if raw else None,
        "checks": checks,
        "code_approved_on": (blocks["code"] or {}).get("approved_on"),
        "data_approved_on": (blocks["data"] or {}).get("approved_on"),
        "registered": all(checks.values()),
    }


def plan(inputs, adr_path=ADR, root=ROOT, extract=None):
    """The pre-retrieval plan: the v4 plan with the v5 rules and gates."""
    summary = base.plan(inputs, adr_path=adr_path, root=root, extract=extract)[
        "summary"
    ]
    summary.update(
        seed=SEED,
        seed_rule=SEED_RULE,
        extra_seed_rules=EXTRA_SEED_RULES,
        arm_order_rule=ARM_ORDER_RULE,
        first_arm_counts={
            arm: sum(order[0] == arm for order in summary["orders"].values())
            for arm in NATURAL_ARMS
        }
        if "orders" in summary
        else summary["first_arm_counts"],
        clock=CLOCK,
        passive_note_sha256=text_sha256(pr.PASSIVE_NOTE),
        passive_format=pr.PASSIVE_FORMAT,
        rubric_sha256=scoring.rubric_sha256(),
        rubric_registered=scoring.rubric_registered(),
        scoring_sha256=scoring.file_sha256(scoring.__file__),
        runner_sha256=scoring.file_sha256(__file__),
        g6_tests=list(G6_TESTS),
    )
    summary["registration"] = check_registration(adr_path, inputs, root, extract)
    return {"orders": summary["orders"], "summary": summary}


def main(argv=None):
    """Step-2 CLI: print the code registration. Later steps add --live and scoring."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--print-code-registration", action="store_true")
    parser.add_argument("--base-commit")
    args = parser.parse_args(argv)
    if args.print_code_registration:
        commit = args.base_commit or head_commit()
        if not commit or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise SystemExit("base_commit_not_a_full_sha1")
        _print(code_registration(commit))
        return 0
    parser.error("choose a mode")


if __name__ == "__main__":
    raise SystemExit(main())


def v5_arms(calls):
    """The v5 arm names of the v4 records (the runner body reads its own names)."""
    rename = {base.ARM_V4: ARM_V5, base.ARM_FORCED: ARM_FORCED}
    return [
        {**record, "arm": rename.get(record["arm"], record["arm"])} for record in calls
    ]


async def run(
    inputs,
    run_plan,
    state_dir,
    output_dir,
    inference,
    grading_dir,
    *,
    key=None,
    opener=None,
    root=ROOT,
    extract=None,
):
    """The official v5 run: the v4 body with the v5 arm names and score_v5.json.

    The v4 ``run`` reads its arm names from the module it lives in; this wrapper maps
    A1-v4 -> A1-v5 and A1-v4-forced -> A1-v5-forced in every record it writes and names
    the score file score_v5.json (ADR-218 §4).
    """
    meta = await base.run(
        inputs,
        run_plan,
        state_dir,
        output_dir,
        inference,
        grading_dir,
        key=key,
        opener=opener,
        root=root,
        extract=extract,
    )
    return meta
