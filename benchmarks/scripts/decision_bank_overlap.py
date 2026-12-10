"""Check the decision exemplar bank against registered prompts (ADR-211 §7.4).

An exemplar violates a registered prompt when, after ``norm`` (host blocks and case
references removed, NFC, casefold, Vietnamese marks removed, punctuation removed, spaces
collapsed), the two are equal, or their word sets have Jaccard >= 0.6 with at least four
words each, or the e5 query cosine (either language) is >= 0.92. The output carries only
exemplar ids, case ids, rule names and numbers, never a prompt or exemplar text.

    uv run --no-sync python -m benchmarks.scripts.decision_bank_overlap \
        --against registered --output <path outside git>

``--against p51h`` checks only the blind P5.1 held-out set (agent M, after registration);
``--remove`` (with p51h only) rewrites the bank without the violating ids, records the new
bank SHA-256 in configs/decision/decision.json and prints the new SHA and the count.
This is a software check of data, not a model measurement.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path

import numpy as np

from src.application.services import decision_layer

ROOT = Path(__file__).resolve().parents[2]
BANK = ROOT / "configs/decision/exemplars.json"
CONFIG = ROOT / "configs/decision/decision.json"
HOST = re.compile(r"\[Host:[^\[\]]*\]")
CASE_REFERENCE = re.compile(
    r"\(\s*(?:case\s+)?\d{1,4}\s*\)|\bref\s+\d{1,4}\.?|\bfor test\s+\d{1,4}\.?",
    re.IGNORECASE,
)
PUNCTUATION = re.compile(r"[^\w\s]|_")


def norm(text: str) -> str:
    """The comparison form of ADR-211 §7.4."""
    text = HOST.sub(" ", str(text))
    text = CASE_REFERENCE.sub(" ", text)
    text = unicodedata.normalize("NFC", text).casefold()
    decomposed = unicodedata.normalize("NFD", text)
    text = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    text = text.replace("đ", "d")
    text = PUNCTUATION.sub(" ", text)
    return " ".join(text.split())


def jaccard(left: str, right: str) -> float | None:
    """Word-set Jaccard of two normalised texts; None when either has fewer than 4 words."""
    a, b = set(left.split()), set(right.split())
    if (
        len(a) < decision_layer.NEAR_DUPLICATE_MIN_WORDS
        or len(b) < decision_layer.NEAR_DUPLICATE_MIN_WORDS
    ):
        return None
    return len(a & b) / len(a | b)


def registered_sets() -> dict[str, list[tuple[str, str]]]:
    """Every prompt the runner lists (ADR-211 §7.4), as (case_id, text) per set."""
    from benchmarks.scripts import tpe2_production_o2 as runner
    from benchmarks.tool_policy.corpus import corpus

    # extra_cases() fills runner.CONTEXT_FIRST (the first turns of I3/N3): build it first.
    extra = [(c.case_id, c.prompt) for c in runner.extra_cases()]
    sets = {
        "corpus": [(c.case_id, c.prompt) for c in corpus()],
        "context_first": [
            (f"{case_id}/first", first)
            for case_id, (first, _) in sorted(runner.CONTEXT_FIRST.items())
        ],
        "create": [(c.case_id, c.prompt) for c in runner.create_cases()],
        "extra": extra,
        "p4": [(c.case_id, c.prompt) for c in runner.p4_cases()],
        "p4_heldout": [(c.case_id, c.prompt) for c in runner.heldout_cases()],
        "p5": [(c.case_id, c.prompt) for c in runner.p5_cases()],
        "p5_heldout": [(c.case_id, c.prompt) for c in runner.p5_heldout_cases()],
    }
    return {name: items for name, items in sets.items() if items}


def p51h_sets() -> dict[str, list[tuple[str, str]]]:
    """Only the blind P5.1 held-out prompts (agent M)."""
    from benchmarks.scripts import tpe2_production_o2 as runner

    items = [(c.case_id, c.prompt) for c in runner.p51_heldout_cases()]
    return {"p51h": items} if items else {}


def lexical_violations(bank, sets) -> list[dict]:
    """Rules 1 and 2 (exact and Jaccard); always available, no model needed."""
    found = []
    prepared = {
        name: [(case_id, norm(text)) for case_id, text in items]
        for name, items in sets.items()
    }
    for item in bank.items:
        mine = norm(item.text)
        for items in prepared.values():
            for case_id, theirs in items:
                if mine == theirs:
                    found.append(
                        {
                            "exemplar": item.id,
                            "case": case_id,
                            "rule": "exact",
                            "value": 1.0,
                        }
                    )
                    continue
                value = jaccard(mine, theirs)
                if value is not None and value >= decision_layer.NEAR_DUPLICATE_JACCARD:
                    found.append(
                        {
                            "exemplar": item.id,
                            "case": case_id,
                            "rule": "jaccard",
                            "value": round(value, 4),
                        }
                    )
    return found


def cosine_violations(bank, sets, encoder) -> tuple[list[dict], dict]:
    """Rule 3 (e5 query cosine) and the max-cosine distribution per set."""
    bank_vectors = encoder.encode_queries(
        [decision_layer.user_words(item.text) for item in bank.items]
    )
    found, distribution = [], {}
    for name, items in sets.items():
        texts = [decision_layer.user_words(text) or text for _, text in items]
        vectors = encoder.encode_queries(texts)
        cosines = bank_vectors @ vectors.T
        best = cosines.max(axis=1)
        distribution[name] = {
            "p50": round(float(np.percentile(best, 50)), 4),
            "p95": round(float(np.percentile(best, 95)), 4),
            "max": round(float(best.max()), 4),
        }
        rows, cols = np.nonzero(cosines >= decision_layer.NEAR_DUPLICATE_COSINE)
        for row, col in zip(rows, cols):
            found.append(
                {
                    "exemplar": bank.items[int(row)].id,
                    "case": items[int(col)][0],
                    "rule": "cosine",
                    "value": round(float(cosines[row, col]), 4),
                }
            )
    return found, distribution


def write_bank(path: Path, bank: dict) -> None:
    """Write the bank in its committed layout: one item per line, UTF-8, LF."""
    lines = ["{"]
    for key in ("schema", "version", "group_labels", "file_labels"):
        lines.append(f'  "{key}": {json.dumps(bank[key], ensure_ascii=False)},')
    lines.append('  "items": [')
    for index, item in enumerate(bank["items"]):
        comma = "," if index < len(bank["items"]) - 1 else ""
        lines.append("    " + json.dumps(item, ensure_ascii=False) + comma)
    lines.append("  ]")
    lines.append("}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def remove_violations(bank_path: Path, config_path: Path, ids) -> tuple[str, int]:
    """Drop the violating ids mechanically; record the new bank SHA in decision.json."""
    raw = json.loads(bank_path.read_text(encoding="utf-8"))
    drop = set(ids)
    before = len(raw["items"])
    raw["items"] = [item for item in raw["items"] if item["id"] not in drop]
    write_bank(bank_path, raw)
    digest = decision_layer.bank_sha256(raw)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["bank"]["sha256"] = digest
    config_path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return digest, before - len(raw["items"])


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--against", choices=("registered", "p51h"), required=True)
    parser.add_argument("--bank", type=Path, default=BANK)
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", default="e5-small-int8")
    parser.add_argument(
        "--model-root",
        type=Path,
        default=None,
        help="directory holding models/embedding/<id> (default: the repository's)",
    )
    parser.add_argument("--no-cosine", action="store_true")
    parser.add_argument("--remove", action="store_true")
    args = parser.parse_args(argv)
    if args.remove and args.against != "p51h":
        parser.error("--remove applies only to --against p51h")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    bank = decision_layer.load_bank(args.bank.read_bytes())
    sets = registered_sets() if args.against == "registered" else p51h_sets()
    if not sets:
        print("no prompts registered for this check", file=sys.stderr)
        return 2
    violations = lexical_violations(bank, sets)
    distribution = None
    if not args.no_cosine:
        from src.infrastructure.e5_decision_encoder import E5DecisionEncoder

        encoder = E5DecisionEncoder.from_candidates(
            args.model, model_root=args.model_root
        )
        found, distribution = cosine_violations(bank, sets, encoder)
        violations += found
    report = {
        "kind": "software overlap check of data (not a model measurement)",
        "against": args.against,
        "bank_sha256": bank.sha256,
        "bank_items": len(bank.items),
        "prompts": {name: len(items) for name, items in sets.items()},
        "cosine_checked": not args.no_cosine,
        "violations": violations,
        "violating_exemplars": sorted({item["exemplar"] for item in violations}),
        "max_cosine": distribution,
    }
    if args.remove and violations:
        digest, removed = remove_violations(
            args.bank, args.config, report["violating_exemplars"]
        )
        report["removed"] = removed
        report["new_bank_sha256"] = digest
        print(f"removed={removed} bank_sha256={digest}")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "violations": len(violations),
                "exemplars": len(report["violating_exemplars"]),
                "max_cosine": distribution,
            }
        )
    )
    return 1 if violations and not args.remove else 0


if __name__ == "__main__":
    raise SystemExit(main())
