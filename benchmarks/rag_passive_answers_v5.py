"""The official blind v5 run (ADR-218 §4), on top of the frozen v4 runner.

Everything is the v4 runner (ADR-217 §5.5) except what ADR-218 changes: the arm names
(A1-v5, A1-v5-forced), the ADR-218 registration section, the v5 rubric path (a copy of
the v4 rubric lives in the v5 fixtures), the v5 gates (I2 added, D5) and the third
forced seed on the ``truth_absent`` and ``no_answer`` rows (D4). The runner and scorer
v4 stay byte-frozen to reproduce the ADR-217 §15 result.
"""

from __future__ import annotations

import asyncio
import json
import logging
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


def _inputs_or_none(args):
    """The CLI inputs: the v5 load_inputs (the v4 one demands the v4 manifest name)."""
    manifest, evidence = Path(args.manifest), Path(args.evidence)
    if not (manifest.is_file() and evidence.is_file()):
        return None, [p for p in (manifest, evidence) if not p.is_file()]
    inputs = load_inputs(manifest, evidence)
    inputs["manifest_path"] = str(manifest)
    inputs["evidence_path"] = str(evidence)
    return inputs, []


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
    orders = _arm_orders_v5(inputs["manifest"]["items"])
    summary = base.plan(inputs, adr_path=adr_path, root=root, extract=extract)[
        "summary"
    ]
    summary.update(
        seed=SEED,
        seed_rule=SEED_RULE,
        extra_seed_rules=EXTRA_SEED_RULES,
        arm_order_rule=ARM_ORDER_RULE,
        first_arm_counts={
            arm: sum(order[0] == arm for order in orders.values())
            for arm in NATURAL_ARMS
        },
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
    return {"orders": orders, "summary": summary}


def main(argv=None):
    """The v5 CLI: registration, the one official run and the G6 record.

    --dry-run prints the plan (no service); --live is the registered one official run
    (every §15 check must pass first); --record-g6 records the operator's G6 test run
    in run_meta.json. Scoring, grading splits, hygiene and merges stay on the v4
    scorer CLI (its --score reads score_v4.json, so scoring a v5 run passes the run's
    score file explicitly via --output; the merge/split/hygiene modes never read it).
    """
    import argparse

    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--print-code-registration", action="store_true")
    mode.add_argument("--print-data-registration", action="store_true")
    mode.add_argument("--record-g6", metavar="RUN_DIR")
    parser.add_argument("--manifest", default=str(MANIFEST))
    parser.add_argument("--evidence", default=str(EVIDENCE))
    parser.add_argument("--base-commit")
    parser.add_argument("--note-tokens", type=int)
    parser.add_argument("--g6-exit-code", type=int)
    parser.add_argument(
        "--g6-rerun-reason",
        help="needed to record G6 again (declared infrastructure failure); "
        "every record is kept in g6_history",
    )
    parser.add_argument(
        "--state-dir",
        default=str(Path.home() / ".cache/aevra-rag-answers-v5-bench"),
    )
    parser.add_argument("--output-dir")
    parser.add_argument(
        "--grading-dir",
        help="blind packet for graders; outside the repository and the output directory",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    if args.record_g6:
        if args.g6_exit_code is None:
            parser.error("--record-g6 needs --g6-exit-code")
        try:
            _print(record_g6(args.record_g6, args.g6_exit_code, args.g6_rerun_reason))
        except base.G6RecordError as error:
            _print({"g6": "not recorded", "error": error.code})
            return 1
        return 0
    if args.print_code_registration:
        commit = args.base_commit or head_commit()
        if not commit:
            raise SystemExit("base_commit_unknown")
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            # A symbolic ref ("HEAD", a branch) would pin nothing (§5.0).
            raise SystemExit("base_commit_not_a_full_sha1")
        _print(code_registration(commit))
        return 0
    if args.print_data_registration:
        if not args.note_tokens or args.note_tokens < 1:
            parser.error("--print-data-registration needs --note-tokens N (N >= 1)")
        inputs, missing = _inputs_or_none(args)
        if inputs is None:
            _print({"missing": missing})
            return 1
        blocks = registration_blocks(ADR.read_text(encoding="utf-8"))
        code = check_code(blocks["code"])
        if not all(code.values()):
            _print({"code_registration": code})
            raise SystemExit("code_registration_not_matching")
        _print(data_registration(inputs, blocks["code"]["json"], args.note_tokens))
        return 0
    try:
        inputs, missing = _inputs_or_none(args)
    except scoring.base.InputError as error:
        _print({"inputs": {"valid": False, "error": str(error)}})
        return 1
    if inputs is None:
        _print(
            {
                "inputs": {"missing": missing},
                "registration": check_registration(ADR),
                "rubric_registered": scoring.rubric_registered(),
                "runner_sha256": scoring.file_sha256(__file__),
                "scoring_sha256": scoring.file_sha256(scoring.__file__),
            }
        )
        return 1
    run_plan = plan(inputs)
    _print(run_plan["summary"])
    if args.dry_run:
        return 0
    summary = run_plan["summary"]
    if summary["document_problems"]:
        raise SystemExit("documents_not_registered")
    if not summary["rubric_registered"]:
        raise SystemExit("rubric_not_registered")
    checks = summary["registration"]["checks"]
    if not all(checks.values()):
        failed = ",".join(name for name, ok in checks.items() if not ok)
        raise SystemExit(f"v5_not_registered missing={failed}")
    if not args.output_dir or not args.grading_dir:
        parser.error("--live needs --output-dir and --grading-dir")
    output_dir = Path(args.output_dir).resolve()
    grading_dir = Path(args.grading_dir).resolve()
    problems = isolation_problems(output_dir, grading_dir)
    if problems:
        raise SystemExit(
            "output_or_grading_dir_not_isolated " + ",".join(sorted(problems))
        )
    if grading_dir.exists() and any(grading_dir.iterdir()):
        raise SystemExit("grading_dir_not_empty")
    private_dir(output_dir)
    if (
        any((output_dir / name).exists() for name in OUTPUTS)
        or (output_dir / BLOCKS).exists()
    ):
        raise SystemExit("output_dir_has_a_run")
    state_dir = Path(args.state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        meta = asyncio.run(
            run(
                inputs,
                run_plan,
                state_dir,
                output_dir,
                production_inference(),
                grading_dir,
            )
        )
    except base.InfrastructureError:
        return 2
    # The frozen body names its verdict file score_v4.json; the v5 run's verdict is
    # score_v5.json (ADR-218 §4). Rename after the run, before anything reads it.
    if (output_dir / "score_v4.json").is_file() and not (output_dir / OUTPUTS[-1]):
        (output_dir / "score_v4.json").rename(output_dir / OUTPUTS[-1])
    _print(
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
                "pre_core_verdict",
                "grading_rows",
            )
        }
    )
    if meta["infrastructure_failure"]:
        return 2
    return 0 if meta["status"] == "finished" else 1


def v5_arms(calls):
    """The v5 arm names of the v4 records (the runner body reads its own names)."""
    rename = {base.ARM_V4: ARM_V5, base.ARM_FORCED: ARM_FORCED}
    return [
        {**record, "arm": rename.get(record["arm"], record["arm"])} for record in calls
    ]


def _patched_forced_seeds(item_id, carrier, k, seed=None):
    """base.forced_seed with the registered k = 3 rule on truth_absent / no_answer.

    The frozen body calls ``forced_seed(item_id, row["carrier"], k)`` positionally, so
    this stand-in only changes the default SEED and keeps the k = 0, 1, 2 digests
    identical to v4's formula. k = 3 uses the registered extra digest; the caller
    restricts it to the I2 kinds.
    """
    if seed is None:
        seed = SEED
    return base.forced_seed(item_id, carrier, k, seed=seed)


class _V5Patches:
    """The v4 module constants the frozen body reads, set to the v5 registered ones.

    The v4 body is byte-frozen (ADR-217 §15). Its functions read their own module's
    globals: ARM_V4 / ARM_FORCED / NATURAL_ARMS (arm names and orders), SEED and the
    default seed functions (the registered llama seeds), EXTRA_SEEDS (the k ladder),
    CLOCK (the fixed host clock) and RUBRIC (the grading packet). Swapping those
    values for the duration of one run() keeps every v4 byte: the swap is state of
    this module, not a change of the registered v4 files. ``__enter__`` also binds
    the seed helpers so ``item_seed(id)`` is the SEED_RULE digest of 20261214, not of
    the v4 registered 20261212.
    """

    def __init__(self):
        self._saved = {}

    def __enter__(self):
        saved = self._saved
        for name, value in (
            ("ARM_V4", ARM_V5),
            ("ARM_FORCED", ARM_FORCED),
            ("NATURAL_ARMS", NATURAL_ARMS),
            ("SEED", SEED),
            ("SEED_RULE", SEED_RULE),
            ("ARM_ORDER_RULE", ARM_ORDER_RULE),
            ("EXTRA_SEED_RULES", EXTRA_SEED_RULES),
            ("CLOCK", CLOCK),
            ("RUBRIC", scoring.RUBRIC),
            ("OUTPUTS", OUTPUTS),
        ):
            saved[name] = getattr(base, name)
            setattr(base, name, value)
        saved["_item_seed"] = base.item_seed
        saved["_extra_seed"] = base.extra_seed
        saved["_forced_seed"] = base.forced_seed
        saved["_arm_orders"] = base.arm_orders
        base.item_seed = _item_seed_v5
        base.extra_seed = _extra_seed_v5
        base.forced_seed = _forced_seed_v5
        base.arm_orders = _arm_orders_v5
        return self

    def __exit__(self, *exc):
        for name, value in self._saved.items():
            setattr(base, name.removeprefix("_"), value)
        self._saved.clear()
        return False


def _item_seed_v5(item_id, seed=SEED):
    """The base seed of an item: A0, A1-v5 and A1-v3 (SEED_RULE, SEED 20261214)."""
    return base.seed_of(f"{seed}:{item_id}")


def _extra_seed_v5(item_id, k, seed=SEED):
    """Extra seed k of an exposed A1-v5 row (EXTRA_SEED_RULES)."""
    return base.seed_of(f"{seed}:{item_id}:{k}")


def _forced_seed_v5(item_id, carrier, k=0, seed=SEED):
    """Seed of a forced row: base (k = 0) or extra seed k (EXTRA_SEED_RULES).

    k = 3 is the ADR-218 D4 third seed on truth_absent and no_answer only. The
    frozen body loops ``for k in (0, *EXTRA_SEEDS)`` on every forced row and cannot
    see the kind at the seed call, so this module keeps EXTRA_SEEDS at (1, 2) and
    adds the k = 3 rows itself in ``run`` from the prepared forced rows (the same
    request bytes; only the seed and the record k change). A with_answer row never
    gets a k = 3 turn, matching the registered extra_seed_rules and the planned
    CORE cost (+40–70 calls, ADR-218 §4.2).
    """
    suffix = f":{k}" if k else ""
    return base.seed_of(f"{seed}:{item_id}:forced:{carrier}{suffix}")


def _arm_orders_v5(items, seed=SEED):
    """Arm order of the natural arms per item (ARM_ORDER_RULE, SEED 20261214)."""
    import random

    rng = random.Random(seed)
    orders = {}
    for item in items:
        order = list(NATURAL_ARMS)
        rng.shuffle(order)
        orders[item["id"]] = order
    return orders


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
    """The official v5 run: the frozen v4 body with the v5 registered values.

    The v4 ``run`` reads its arm names, seeds, clock and rubric from its own module;
    this wrapper swaps those globals to the ADR-218 registered ones for the duration
    of the call, and also wraps the body's ``answer_one`` and ``grading_rows``:

    * ``answer_one``: when a forced turn at k = 0 of a truth_absent or no_answer row
      (ADR-218 D4) is answered, the same request is answered again at k = 3 with the
      registered extra digest — a real CORE call, appended right after its base row
      so answers.jsonl keeps run order. A with_answer forced row never gets k = 3.
    * ``grading_rows``: every arm is renamed to the v5 names before the view and the
      mapping are built, so the packet and the scorer (which reads v5 names) agree.

    Both are state of this module; the registered v4 files stay byte-frozen.
    """
    if run_plan.get("orders") is None:
        raise SystemExit("run_plan_without_orders")
    with _V5Patches(), _AnswerHooks(inference) as hooks:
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
    hooks.append_and_count(output_dir, meta)
    return meta


class _AnswerHooks:
    """The run-time hooks the frozen body cannot carry (ADR-218 D4 + v5 names).

    ``answer_one`` wrapper: after the frozen body answers a forced k = 0 turn of an
    I2 kind, the same request is answered at k = 3 (the registered seed digest; the
    transport re-arms per call). The extra row is appended to the frozen body's own
    answers list and stream by replacing ``base.answer_one`` for the duration of the
    run — the body calls it as a module global, sees the wrapper's (record, report),
    and writes the row itself. The wrapper answers the extra turn directly with
    ``base.answer_one`` (unwrapped) so hooks do not recurse.

    ``grading_rows`` wrapper: renames arms in the answers the frozen body passes, so
    the view, the mapping and the scorer all carry v5 names.
    """

    def __init__(self, inference):
        self.inference = inference
        self.extra_rows = []
        self._saved = {}

    def __enter__(self):
        self._saved["answer_one"] = base.answer_one
        self._saved["grading_rows"] = scoring.base.grading_rows
        base.answer_one = self._answer_one
        scoring.base.grading_rows = self._grading_rows
        return self

    def __exit__(self, *exc):
        base.answer_one = self._saved["answer_one"]
        scoring.base.grading_rows = self._saved["grading_rows"]
        self._saved.clear()
        return False

    async def _answer_one(self, inference, call):
        """The frozen answer_one, then one k = 3 repeat on I2-kind forced rows.

        The extra row is kept in ``self.extra_rows``; the body appends only the base
        row (its answers list and stream). After the run the wrapper appends the k = 3
        rows to answers.jsonl (the stream is closed by then) and fixes run_meta counts;
        the grading view already includes them via ``_grading_rows``.
        """
        record, report = await self._saved["answer_one"](inference, call)
        if (
            record.get("arm") != ARM_FORCED
            or int(record.get("k") or 0) != 0
            or record.get("forced_kind") not in scoring.I2_KINDS
            or record.get("alias_of")
        ):
            return record, report
        extra_call = {
            **call,
            "record": {
                **record,
                "k": I2_EXTRA_SEED,
                "order": None,
                "alias_of": None,
                "sequence": None,
                "block_file": None,
                "llama_seed": _forced_seed_v5(
                    record["id"], record.get("carrier"), I2_EXTRA_SEED
                ),
            },
            "seed": _forced_seed_v5(record["id"], record.get("carrier"), I2_EXTRA_SEED),
        }
        extra_record, _ = await self._saved["answer_one"](inference, extra_call)
        self.extra_rows.append(extra_record)
        return record, report

    def _grading_rows(self, answers, manifest, evidence, related, key):
        """The frozen grading_rows with v5 arm names and the k = 3 rows included.

        The body's answers list holds the base rows; the wrapper adds the k = 3 rows
        (already answered) and renames every arm, so the view, the mapping and the
        scorer (which reads v5 names) agree.
        """
        rename = {base.ARM_V4: ARM_V5, base.ARM_FORCED: ARM_FORCED}
        rows = [{**row, "arm": rename.get(row["arm"], row["arm"])} for row in answers]
        rows.extend(self.extra_rows)
        return self._saved["grading_rows"](rows, manifest, evidence, related, key)

    def append_and_count(self, output_dir, meta):
        """Append the k = 3 rows to answers.jsonl and add them to the run counts.

        The frozen body closed its stream; answers.jsonl is append-mode so the extra
        rows join the base rows. run_meta.json is rewritten with the extra CORE
        calls counted (planned calls, planned rows, extra seeds) — the same fields
        the body set, one source of truth for the scorer. Nothing is written when
        there is no extra row (no I2-kind forced row, or the run stopped early).
        """
        if not self.extra_rows:
            return
        path = Path(output_dir) / "answers.jsonl"
        with path.open("a", encoding="utf-8") as stream:
            for row in self.extra_rows:
                base.v3run.append_record(stream, row)
        meta_path = Path(output_dir) / "run_meta.json"
        if meta_path.is_file():
            stored = json.loads(meta_path.read_text(encoding="utf-8"))
            added = len(self.extra_rows)
            stored["planned_rows"] = int(stored.get("planned_rows") or 0) + added
            stored["calls"] = int(stored.get("calls") or 0) + added
            stored["aliases"] = int(stored.get("aliases") or 0)
            stored["extra_seed_rows"] = int(stored.get("extra_seed_rows") or 0) + added
            stored["forced_rows"] = int(stored.get("forced_rows") or 0)
            base.v3run.write_json(meta_path, stored)
            meta.update(
                planned_rows=stored["planned_rows"],
                calls=stored["calls"],
                extra_seed_rows=stored["extra_seed_rows"],
            )


if __name__ == "__main__":
    raise SystemExit(main())
