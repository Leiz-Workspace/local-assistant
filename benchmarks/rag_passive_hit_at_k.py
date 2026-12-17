"""Passive retrieval measurement (ADR-209 §10.4): hit@5 and false inclusion at a threshold τ.

The manifest (JSON, committed with its SHA-256 recorded before the first live run) names the
documents and the questions:

    {"documents": [{"key": "doc1", "path": "<file>"}],
     "questions": [{"id": "q1", "text": "...", "split": "dev|heldout", "expected": "doc1"}],
     "off_topic": [{"id": "o1", "text": "...", "split": "dev|heldout", "kind": "far|near"}],
     "tau_rule": "plateau-median-v2"}

``kind`` is optional; when present, false inclusion is also reported per kind. ``tau_rule`` is
optional: absent keeps the v1 rule (``choose_tau``); "plateau-median-v2" uses
``choose_tau_plateau_median``. Either way the gates are the same and are read on held-out at
the dev τ. With a named rule the live report also carries score margins per split
(``margins``); without one the report keeps the v1 keys.

"far-floor-v3" (ADR-216 §9.3) needs a ``kind`` (far, near or generic) on every off-topic item,
a ``subtype`` S or A on every near item (``-`` or none otherwise; ``nearest_doc`` is kept in
the raw rows) and at least one far item in each split. It selects hits as production does
(``passive_retrieval.floor_hits`` over the first TOP_K hits: far floor τ and the relative
cut). τ comes from the dev answerable questions and the dev ``far`` items only
(``choose_tau_far_floor``). If the rule stops, the report says NO-GO (dev) and the live run
never asks the held-out questions. Otherwise the gates are R1 (held-out hit@4 >= 0.80) and R2
(held-out far inclusion <= 0.10), as point estimates with Wilson 95% reported; near (also per
subtype S/A) and generic inclusion and the identifier veto (§9.7) are reported only, as are
(``report_only``) hit@4 by ``cross_lingual``, near inclusion on documents marked
``injection`` versus clean ones, the generic family, other-file chunks per answerable row,
passages per block, retrieval latency p50/p95 and the top-1 distribution of off-topic items.

Offline (default) the script only checks the manifest. ``--live`` indexes the documents under
a dedicated benchmark owner in a private state directory under ~/.cache, runs every question
through the same retrieval path as passive retrieval (top_k 4, file scope = all documents),
chooses τ on the dev split only, scores the held-out split at that τ, deletes the benchmark
vectors and writes raw results outside git. A document that fails to index is recorded in
``index_failures`` and its questions count as misses; the run goes on with the other documents.
A live run writes to the shared Qdrant and needs owner authorization. It reads the Qdrant key
only from ``ASSISTANT_INGESTION_CONFIG_FILE`` (the installation's private ingestion config, whose
owner must match the namespace record in the state directory); there is no Vault fallback, and
without the file the run stops with ``rag_not_ready reasons=ingestion_config_missing``. No
question text or passage text is logged or written.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import math
import re
import sys
import time
import unicodedata
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.application.services import passive_retrieval  # noqa: E402

LOGGER = logging.getLogger("rag_passive_hit_at_k")
BENCHMARK_OWNER = UUID("00000000-0000-4000-8000-00000000209c")
K = 5
HIT_GATE = 0.8
FALSE_INCLUSION_GATE = 0.10
TAU_CANDIDATES = tuple(round(0.05 * step, 2) for step in range(0, 20))
PLATEAU_RULE = "plateau-median-v2"
PLATEAU_CANDIDATES = tuple(round(0.01 * step, 2) for step in range(20, 81))
PLATEAU_DEV_FALSE_INCLUSION = 0.05
FAR_FLOOR_RULE = "far-floor-v3"
TAU_RULES = (PLATEAU_RULE, FAR_FLOOR_RULE)
OFF_TOPIC_KINDS = ("far", "near", "generic")
# ADR-216 §9.2: near items are S (sibling value) or A (missing attribute); others are "-".
NEAR_SUBTYPES = ("S", "A")
NO_SUBTYPE = "-"
# ADR-216 §9.7, frozen: an identifier (prefix, number) read after NFKC. Report only.
VETO_PATTERN = re.compile(r"\b([A-Z]{2,6})[\s\-‐‑]?(\d{1,5}[A-Za-z]?)\b")
# far-floor-v3 (ADR-216 §9.3): grid 0.30..0.60 in exact hundredths.
FAR_FLOOR_CANDIDATES = tuple(round(0.01 * step, 2) for step in range(30, 61))
FAR_FLOOR_DEV_FAR = 0.05
FAR_FLOOR_MIN_FEASIBLE = 3
FAR_FLOOR_MIN_HIT = 0.85
FAR_FLOOR_PLATEAU = 0.025
FAR_FLOOR_MARGIN = 0.02
FAR_FLOOR_HIT_GATE = 0.80
FAR_FLOOR_FAR_GATE = 0.10
# Rates are k/n with small n, so distinct rates differ by far more than this; it only
# absorbs float error such as 0.9 - 0.025 or 0.05 written as 2/40.
RATE_SLACK = 1e-9
NO_GO_DEV = "NO-GO (dev)"


def load_manifest(path):
    """Read and validate a manifest; return (manifest, sha256)."""
    raw = Path(path).read_bytes()
    manifest = json.loads(raw)
    keys = [item["key"] for item in manifest["documents"]]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate_document_key")
    for item in manifest["questions"]:
        if item["split"] not in {"dev", "heldout"} or item["expected"] not in keys:
            raise ValueError(f"invalid_question {item.get('id')}")
    for item in manifest.get("off_topic", ()):
        if item["split"] not in {"dev", "heldout"}:
            raise ValueError(f"invalid_off_topic {item.get('id')}")
        if "kind" in item and item["kind"] not in OFF_TOPIC_KINDS:
            raise ValueError(f"invalid_off_topic_kind {item.get('id')}")
    if "tau_rule" in manifest and manifest["tau_rule"] not in TAU_RULES:
        raise ValueError("unknown_tau_rule")
    if manifest.get("tau_rule") == FAR_FLOOR_RULE:
        validate_far_floor_fields(manifest, keys)
        for item in manifest.get("off_topic", ()):
            if "kind" not in item:
                raise ValueError(f"missing_off_topic_kind {item.get('id')}")
            allowed = NEAR_SUBTYPES if item["kind"] == "near" else (NO_SUBTYPE, None)
            if item.get("subtype") not in allowed:
                raise ValueError(f"invalid_off_topic_subtype {item.get('id')}")
            # nearest_doc labels near and generic items; far items have none ("-").
            if "nearest_doc" in item:
                allowed = (NO_SUBTYPE,) if item["kind"] == "far" else keys
                if item["nearest_doc"] not in allowed:
                    raise ValueError(f"invalid_nearest_doc {item.get('id')}")
        # R2 and the τ rule read far items; without them both would pass vacuously.
        for split in ("dev", "heldout"):
            if not far_rows(
                [r for r in manifest.get("off_topic", ()) if r["split"] == split]
            ):
                raise ValueError(f"missing_far_items {split}")
    return manifest, hashlib.sha256(raw).hexdigest()


def validate_far_floor_fields(manifest, keys):
    """far-floor-v3 only: optional document and question fields used by the v3 report."""
    for document in manifest["documents"]:
        if "injection" in document and not isinstance(document["injection"], bool):
            raise ValueError(f"invalid_document_injection {document['key']}")
        if "pair" in document and (
            document["pair"] not in keys or document["pair"] == document["key"]
        ):
            raise ValueError(f"invalid_document_pair {document['key']}")
    for item in manifest["questions"]:
        if "cross_lingual" in item and not isinstance(item["cross_lingual"], bool):
            raise ValueError(f"invalid_question_cross_lingual {item.get('id')}")
        if "style" in item and not (isinstance(item["style"], str) and item["style"]):
            raise ValueError(f"invalid_question_style {item.get('id')}")


def included(hits, tau, k=K, rule=None):
    """The hits passive retrieval would include at τ (best first, at most MAX_HITS).

    v1 and plateau-median-v2 keep the ADR-209 absolute selection over the first ``k`` hits;
    far-floor-v3 uses the production S1 + S2 selection over the first TOP_K hits.
    """
    if rule == FAR_FLOOR_RULE:
        hits = list(hits)[: passive_retrieval.TOP_K]
        return list(passive_retrieval.floor_hits(hits, tau).hits)
    return passive_retrieval.select_hits(list(hits)[:k], min_score=tau)


def hit_rate(results, tau, rule=None):
    """Share of questions whose expected document is among the included hits at τ."""
    if not results:
        return 0.0
    hits = sum(
        any(
            hit["file_key"] == row["expected"]
            for hit in included(row["hits"], tau, rule=rule)
        )
        for row in results
    )
    return hits / len(results)


def false_inclusion(results, tau, rule=None):
    """Share of off-topic questions that would get any block at τ."""
    if not results:
        return 0.0
    return sum(bool(included(row["hits"], tau, rule=rule)) for row in results) / len(
        results
    )


def choose_tau(questions, off_topic, candidates=TAU_CANDIDATES):
    """τ on the dev split: best hit rate with false inclusion within the gate; ties take the higher τ."""
    best = None
    for tau in candidates:
        if false_inclusion(off_topic, tau) > FALSE_INCLUSION_GATE:
            continue
        key = (hit_rate(questions, tau), tau)
        if best is None or key > best:
            best = key
    return None if best is None else best[1]


def choose_tau_plateau_median(questions, off_topic, candidates=PLATEAU_CANDIDATES):
    """Pre-registered v2 rule on the dev split.

    F = candidates whose false inclusion over all dev off-topic is at most 5%; H* = the best
    dev hit rate over F; P = the τ in F that reach H*, ascending; τ = the lower median of P.
    None when F is empty.
    """
    feasible = [
        tau
        for tau in sorted(candidates)
        if false_inclusion(off_topic, tau) <= PLATEAU_DEV_FALSE_INCLUSION
    ]
    if not feasible:
        return None
    rates = {tau: hit_rate(questions, tau) for tau in feasible}
    best = max(rates.values())
    plateau = [tau for tau in feasible if rates[tau] == best]
    return plateau[(len(plateau) - 1) // 2]


def far_rows(off_topic):
    """The off-topic items of kind far; near and generic never enter far-floor-v3."""
    return [row for row in off_topic if row.get("kind") == "far"]


def top1(hits, k=None):
    """Best valid score among the first ``k`` hits (TOP_K by default), or None."""
    ranked = passive_retrieval.candidates(
        list(hits)[: passive_retrieval.TOP_K if k is None else k]
    )
    return float(ranked[0]["score"]) if ranked else None


def ceil_hundredth(value):
    """Round up to a multiple of 0.01, ignoring float error below 1e-8 (0.40 + 0.02 is 0.42)."""
    return round(math.ceil(round(value * 100, 6)) / 100, 2)


def choose_tau_far_floor(questions, off_topic, candidates=FAR_FLOOR_CANDIDATES):
    """Pre-registered far-floor-v3 rule on the dev split (ADR-216 §9.3).

    (a) F = grid τ with dev far inclusion <= 0.05; stop if |F| < 3. (b) H* = best dev hit
    rate in F; stop if H* < 0.85. (c) P = τ in F with hit >= H* - 0.025, ascending;
    τ_plateau = lower median of P. (d) τ_far = dev far max top-1 + 0.02, rounded up to
    0.01. (e) τ = max(τ_plateau, τ_far). (f) stop if the dev hit rate at τ < 0.85.
    Returns a dict: ``tau`` (None on a stop), ``reason`` on a stop, and the steps.
    """
    far = far_rows(off_topic)
    if not far:
        # Every τ would be feasible with nothing measured (ADR-216 §9.2 needs far items).
        return {"tau": None, "reason": "no_far_items", "questions": len(questions)}
    grid = sorted(candidates)
    rates = {tau: hit_rate(questions, tau, FAR_FLOOR_RULE) for tau in grid}
    feasible = [
        tau
        for tau in grid
        if false_inclusion(far, tau, FAR_FLOOR_RULE) <= FAR_FLOOR_DEV_FAR + RATE_SLACK
    ]
    steps = {"feasible": feasible, "questions": len(questions), "far": len(far)}
    if len(feasible) < FAR_FLOOR_MIN_FEASIBLE:
        return {"tau": None, "reason": "feasible_below_3", **steps}
    best = max(rates[tau] for tau in feasible)
    steps["h_star"] = best
    if best < FAR_FLOOR_MIN_HIT - RATE_SLACK:
        return {"tau": None, "reason": "h_star_below_0.85", **steps}
    plateau = [
        tau for tau in feasible if rates[tau] >= best - FAR_FLOOR_PLATEAU - RATE_SLACK
    ]
    tau_plateau = plateau[(len(plateau) - 1) // 2]
    tops = [value for value in (top1(row["hits"]) for row in far) if value is not None]
    far_max = max(tops) if tops else None
    tau_far = None if far_max is None else ceil_hundredth(far_max + FAR_FLOOR_MARGIN)
    tau = tau_plateau if tau_far is None else max(tau_plateau, tau_far)
    steps.update(
        plateau=plateau,
        tau_plateau=tau_plateau,
        far_max_top1=far_max,
        tau_far=tau_far,
        dev_hit_at_tau=hit_rate(questions, tau, FAR_FLOOR_RULE),
    )
    if steps["dev_hit_at_tau"] < FAR_FLOOR_MIN_HIT - RATE_SLACK:
        return {"tau": None, "reason": "dev_hit_at_tau_below_0.85", **steps}
    return {"tau": tau, **steps}


def tau_candidates(tau_rule=None):
    """The τ grid of a rule (v1 grid when no rule is named)."""
    if tau_rule == FAR_FLOOR_RULE:
        return FAR_FLOOR_CANDIDATES
    return PLATEAU_CANDIDATES if tau_rule == PLATEAU_RULE else TAU_CANDIDATES


def wilson(successes, total, z=1.96):
    """Wilson score interval for a proportion; (0.0, 1.0) when there is no data."""
    if not total:
        return (0.0, 1.0)
    share = successes / total
    denominator = 1 + z * z / total
    centre = (share + z * z / (2 * total)) / denominator
    margin = z * math.sqrt(share * (1 - share) / total + z * z / (4 * total * total))
    margin /= denominator
    return (max(0.0, centre - margin), min(1.0, centre + margin))


def breakdown(results, off_topic, tau, rule=None):
    """Hit rate and false inclusion at τ per split and language, with Wilson 95% intervals."""
    table = {}
    for split in ("dev", "heldout"):
        for lang in sorted({row.get("lang") for row in results + off_topic}, key=str):
            rows = [r for r in results if r["split"] == split and r.get("lang") == lang]
            offs = [
                r for r in off_topic if r["split"] == split and r.get("lang") == lang
            ]
            hits = round(hit_rate(rows, tau, rule) * len(rows))
            false = round(false_inclusion(offs, tau, rule) * len(offs))
            table[f"{split}/{lang}"] = {
                "hits": hits,
                "questions": len(rows),
                "hit_wilson95": wilson(hits, len(rows)),
                "false_inclusions": false,
                "off_topic": len(offs),
            }
    kinds = sorted({row["kind"] for row in off_topic if "kind" in row})
    for split in ("dev", "heldout"):
        for kind in kinds:
            offs = [
                r for r in off_topic if r["split"] == split and r.get("kind") == kind
            ]
            false = round(false_inclusion(offs, tau, rule) * len(offs))
            table[f"{split}/kind:{kind}"] = {
                "false_inclusions": false,
                "off_topic": len(offs),
                "false_inclusion_wilson95": wilson(false, len(offs)),
            }
            # Per subtype only when the manifest has one (far-floor-v3 near S/A).
            for subtype in sorted(
                {r["subtype"] for r in offs if r.get("subtype") not in (None, "-")}
            ):
                rows = [r for r in offs if r.get("subtype") == subtype]
                false = round(false_inclusion(rows, tau, rule) * len(rows))
                table[f"{split}/kind:{kind}:{subtype}"] = {
                    "false_inclusions": false,
                    "off_topic": len(rows),
                    "false_inclusion_wilson95": wilson(false, len(rows)),
                }
    return table


def best_score(hits, key=None, k=K):
    """Best score among the first k hits (of one file when key is given), or None."""
    scores = [
        hit["score"] for hit in list(hits)[:k] if key is None or hit["file_key"] == key
    ]
    return max(scores) if scores else None


def margins(results, off_topic, k=K):
    """Per split: lowest best score of the expected file among questions, highest best score
    among off-topic, and their difference. Questions whose expected file is not in the first
    k hits are counted, not scored; off-topic items with no hit are skipped."""
    report = {}
    for split in ("dev", "heldout"):
        rows = [r for r in results if r["split"] == split]
        expected = [best_score(r["hits"], r["expected"], k) for r in rows]
        found = [value for value in expected if value is not None]
        offs = [
            best_score(r["hits"], None, k) for r in off_topic if r["split"] == split
        ]
        offs = [value for value in offs if value is not None]
        low = min(found) if found else None
        high = max(offs) if offs else None
        report[split] = {
            "min_expected_best": low,
            "questions": len(rows),
            "questions_without_expected": len(rows) - len(found),
            "max_off_topic_best": high,
            "off_topic_with_hits": len(offs),
            "margin": None if low is None or high is None else low - high,
        }
    return report


def tau_table(results, off_topic, candidates=TAU_CANDIDATES):
    """Hit rate and false inclusion of both splits at every τ candidate."""
    rows = []
    for tau in candidates:
        entry = {"tau": tau}
        for split in ("dev", "heldout"):
            entry[f"{split}_hit_at_5"] = hit_rate(
                [r for r in results if r["split"] == split], tau
            )
            entry[f"{split}_false_inclusion"] = false_inclusion(
                [r for r in off_topic if r["split"] == split], tau
            )
        rows.append(entry)
    return rows


def far_floor_table(results, off_topic, splits=("dev", "heldout")):
    """far-floor-v3 hit@4 and far inclusion at every grid τ, for the splits read so far."""
    rows = []
    for tau in FAR_FLOOR_CANDIDATES:
        entry = {"tau": tau}
        for split in splits:
            entry[f"{split}_hit_at_4"] = hit_rate(
                [r for r in results if r["split"] == split], tau, FAR_FLOOR_RULE
            )
            entry[f"{split}_far_inclusion"] = false_inclusion(
                far_rows([r for r in off_topic if r["split"] == split]),
                tau,
                FAR_FLOOR_RULE,
            )
        rows.append(entry)
    return rows


def raw_rows(rows):
    """Per-question records without question or passage text."""
    records = []
    for row in rows:
        record = {
            "id": row.get("id"),
            "split": row["split"],
            "lang": row.get("lang"),
            "expected": row.get("expected"),
            "seconds": row.get("seconds"),
            "hits": [
                {"file_key": hit["file_key"], "score": hit["score"]}
                for hit in row["hits"]
            ],
        }
        # Only v3 manifests carry these, so v1/v2 raw rows keep their keys.
        for key in ("kind", "subtype", "nearest_doc", "cross_lingual"):
            if key in row:
                record[key] = row[key]
        records.append(record)
    return records


def score(results, off_topic, tau_rule=None):
    """Choose τ on dev, then report both splits at that τ and the pre-registered gates.

    ``tau_rule`` None keeps the v1 rule and the v1 report; a named rule is echoed in the report.
    """
    if tau_rule == FAR_FLOOR_RULE:
        return score_far_floor(results, off_topic)
    dev = [row for row in results if row["split"] == "dev"]
    held = [row for row in results if row["split"] == "heldout"]
    off_dev = [row for row in off_topic if row["split"] == "dev"]
    off_held = [row for row in off_topic if row["split"] == "heldout"]
    if tau_rule is None:
        tau = choose_tau(dev, off_dev)
        named = {}
    elif tau_rule == PLATEAU_RULE:
        tau = choose_tau_plateau_median(dev, off_dev)
        named = {"tau_rule": tau_rule}
    else:
        raise ValueError("unknown_tau_rule")
    if tau is None:
        return {
            "tau": None,
            **named,
            "passed": False,
            "reason": "no_tau_within_false_inclusion",
        }
    report = {
        "tau": tau,
        **named,
        "dev_hit_at_5": hit_rate(dev, tau),
        "heldout_hit_at_5": hit_rate(held, tau),
        "dev_false_inclusion": false_inclusion(off_dev, tau),
        "heldout_false_inclusion": false_inclusion(off_held, tau),
        "counts": {
            "dev": len(dev),
            "heldout": len(held),
            "off_dev": len(off_dev),
            "off_heldout": len(off_held),
        },
    }
    report["passed"] = (
        report["heldout_hit_at_5"] >= HIT_GATE
        and report["heldout_false_inclusion"] <= FALSE_INCLUSION_GATE
    )
    return report


def kind_inclusion(rows, tau, kind, subtype=None):
    """Inclusion count, total and Wilson 95% of one off-topic kind (and subtype) at τ."""
    offs = [
        row
        for row in rows
        if row.get("kind") == kind
        and (subtype is None or row.get("subtype") == subtype)
    ]
    count = round(false_inclusion(offs, tau, FAR_FLOOR_RULE) * len(offs))
    return {
        "inclusions": count,
        "off_topic": len(offs),
        "rate": count / len(offs) if offs else 0.0,
        "wilson95": wilson(count, len(offs)),
    }


def score_far_floor(results, off_topic):
    """far-floor-v3: τ from dev only; on a stop NO-GO (dev) and held-out is never read.

    Gates on held-out at the dev τ, as point estimates: R1 hit@4 >= 0.80 and R2 far
    inclusion <= 0.10. Near and generic inclusion are reported, never gated.
    """
    dev = [row for row in results if row["split"] == "dev"]
    off_dev = [row for row in off_topic if row["split"] == "dev"]
    decision = choose_tau_far_floor(dev, off_dev)
    tau = decision["tau"]
    if tau is None:
        return {
            "tau": None,
            "tau_rule": FAR_FLOOR_RULE,
            "verdict": NO_GO_DEV,
            "passed": False,
            "reason": decision["reason"],
            "dev": decision,
        }
    held = [row for row in results if row["split"] == "heldout"]
    off_held = [row for row in off_topic if row["split"] == "heldout"]
    held_hits = round(hit_rate(held, tau, FAR_FLOOR_RULE) * len(held))
    report = {
        "tau": tau,
        "tau_rule": FAR_FLOOR_RULE,
        "relative_width": passive_retrieval.RELATIVE_WIDTH,
        "dev": decision,
        "dev_hit_at_4": decision["dev_hit_at_tau"],
        "dev_far_inclusion": false_inclusion(far_rows(off_dev), tau, FAR_FLOOR_RULE),
        "heldout_hit_at_4": held_hits / len(held) if held else 0.0,
        "heldout_hit_wilson95": wilson(held_hits, len(held)),
        "heldout": {
            **{kind: kind_inclusion(off_held, tau, kind) for kind in OFF_TOPIC_KINDS},
            **{
                f"near:{subtype}": kind_inclusion(off_held, tau, "near", subtype)
                for subtype in NEAR_SUBTYPES
            },
        },
        "counts": {
            "dev": len(dev),
            "heldout": len(held),
            "off_dev": len(off_dev),
            "off_heldout": len(off_held),
        },
    }
    report["heldout_far_inclusion"] = report["heldout"]["far"]["rate"]
    report["gates"] = {
        "R1": report["heldout_hit_at_4"] >= FAR_FLOOR_HIT_GATE - RATE_SLACK,
        # No held-out far item measured is a failure, not a vacuous pass.
        "R2": report["heldout"]["far"]["off_topic"] > 0
        and report["heldout_far_inclusion"] <= FAR_FLOOR_FAR_GATE + RATE_SLACK,
    }
    report["passed"] = all(report["gates"].values())
    report["verdict"] = "GO" if report["passed"] else "NO-GO (heldout)"
    return report


def identifiers(text):
    """The (prefix, number) identifiers of a text under the frozen §9.7 pattern, after NFKC."""
    normal = unicodedata.normalize("NFKC", text or "")
    return set(VETO_PATTERN.findall(normal))


def veto_fires(question, files):
    """Whether the §9.7 identifier veto would fire on one question (report only).

    ``files`` holds the identifier sets of the files with a kept hit (None: text unknown).
    It fires when some such file has an identifier with the asked prefix and another
    number, and does not contain the asked identifier itself.
    """
    for found in files:
        if not found:
            continue
        for prefix, number in question:
            if (prefix, number) in found:
                continue
            if any(other == prefix and value != number for other, value in found):
                return True
    return False


def veto_report(results, off_topic, tau, documents, splits=("dev", "heldout")):
    """Per split, how often the §9.7 veto would fire at τ on answerable, near S/A and far.

    ``documents`` maps a document key to its identifier set (None when its text could not
    be read; such a file never fires). Never changes a gate or the selection.
    """
    groups = {
        "answerable": lambda rows: rows[0],
        "near:S": lambda rows: [
            r for r in rows[1] if r.get("kind") == "near" and r.get("subtype") == "S"
        ],
        "near:A": lambda rows: [
            r for r in rows[1] if r.get("kind") == "near" and r.get("subtype") == "A"
        ],
        "far": lambda rows: far_rows(rows[1]),
    }
    report = {
        "pattern": VETO_PATTERN.pattern,
        "documents_without_text": sorted(
            key for key, found in documents.items() if found is None
        ),
    }
    for split in splits:
        rows = (
            [r for r in results if r["split"] == split],
            [r for r in off_topic if r["split"] == split],
        )
        entry = {}
        for name, pick in groups.items():
            chosen = pick(rows)
            fires = 0
            for row in chosen:
                keys = dict.fromkeys(
                    hit["file_key"]
                    for hit in included(row["hits"], tau, rule=FAR_FLOOR_RULE)
                )
                files = [documents.get(key) for key in keys]
                fires += veto_fires(identifiers(row.get("text")), files)
            entry[name] = {"fires": fires, "items": len(chosen)}
        report[split] = entry
    return report


def document_identifiers(manifest):
    """Identifier set of each manifest document from its text; None when unreadable.

    Plain-text types (TEXT_TYPES, e.g. csv and html) are read as the harness indexes them;
    PDF and Office files go through the harness extraction.
    """
    from src.application.services.harness_index import TEXT_TYPES, document_text

    found = {}
    for document in manifest["documents"]:
        path = Path(document["path"])
        try:
            suffix = path.suffix.lower().lstrip(".")
            if suffix in TEXT_TYPES:
                text = path.read_text(encoding="utf-8")
            else:
                with path.open("rb") as stream:
                    text, _ = document_text(stream, suffix)
        except Exception as error:
            LOGGER.warning(
                "benchmark_veto_text_failed key=%s code=%s",
                document["key"],
                getattr(error, "code", type(error).__name__),
            )
            found[document["key"]] = None
            continue
        found[document["key"]] = identifiers(text)
    return found


def share(count, total):
    """Count, total, rate and Wilson 95% of one reported proportion."""
    return {
        "count": count,
        "total": total,
        "rate": count / total if total else 0.0,
        "wilson95": wilson(count, total),
    }


def mean(values):
    """Arithmetic mean, or None for no values."""
    values = list(values)
    return sum(values) / len(values) if values else None


def nearest_rank(ordered, fraction):
    """Nearest-rank percentile of an ascending list (the ceil(p*n)-th value)."""
    rank = max(1, math.ceil(round(fraction * len(ordered), 9)))
    return ordered[rank - 1]


def top1_summary(rows):
    """Distribution of the best valid top-1 score over off-topic rows (no τ involved)."""
    values = sorted(
        value for value in (top1(row["hits"]) for row in rows) if value is not None
    )
    summary = {"items": len(rows), "with_hits": len(values)}
    if values:
        summary.update(
            min=values[0],
            p50=nearest_rank(values, 0.5),
            p90=nearest_rank(values, 0.9),
            max=values[-1],
            mean=mean(values),
        )
    return summary


def hit_share(rows, tau):
    """far-floor-v3 hit@4 of some answerable rows at τ, as a reported proportion."""
    return share(round(hit_rate(rows, tau, FAR_FLOOR_RULE) * len(rows)), len(rows))


def inclusion_share(rows, tau):
    """far-floor-v3 inclusion of some off-topic rows at τ, as a reported proportion."""
    return share(
        round(false_inclusion(rows, tau, FAR_FLOOR_RULE) * len(rows)), len(rows)
    )


def block_sizes(results, off_topic, tau):
    """Block shape at τ: chunks of other files per answerable row, passages per block."""
    blocks = [included(row["hits"], tau, rule=FAR_FLOOR_RULE) for row in results]
    other = [
        sum(hit["file_key"] != row["expected"] for hit in block)
        for row, block in zip(results, blocks)
    ]
    off_blocks = [included(row["hits"], tau, rule=FAR_FLOOR_RULE) for row in off_topic]
    return {
        "answerable_rows": len(results),
        "answerable_other_file_chunks_mean": mean(other),
        "answerable_rows_with_other_file_chunks": sum(bool(value) for value in other),
        "answerable_passages_per_block_mean": mean(len(b) for b in blocks if b),
        "off_topic_rows": len(off_topic),
        "off_topic_passages_per_block_mean": mean(len(b) for b in off_blocks if b),
    }


def latency_summary(rows):
    """Nearest-rank p50/p95 of the retrieval seconds of some rows (no τ involved)."""
    values = sorted(
        row["seconds"] for row in rows if isinstance(row.get("seconds"), (int, float))
    )
    summary = {"count": len(values)}
    if values:
        summary.update(p50=nearest_rank(values, 0.5), p95=nearest_rank(values, 0.95))
    return summary


def v3_report(results, off_topic, tau, manifest, splits=("dev", "heldout")):
    """far-floor-v3 report-only figures (ADR-216 §9.5); never changes a gate or τ.

    Per split read so far: hit@4 by cross_lingual, near inclusion on injection documents
    versus clean ones (by ``nearest_doc``), the generic family, block shape, retrieval
    latency p50/p95 and the top-1 distribution of off-topic items. With no τ (a dev stop)
    only the latency and the top-1 distribution, which need no τ, are given.
    """
    injection = {
        document["key"]
        for document in manifest["documents"]
        if document.get("injection") is True
    }
    report = {"injection_documents": sorted(injection)}
    for split in splits:
        rows = [row for row in results if row["split"] == split]
        offs = [row for row in off_topic if row["split"] == split]
        entry = {
            "latency": {
                "answerable": latency_summary(rows),
                "off_topic": latency_summary(offs),
                "all": latency_summary(rows + offs),
            },
            "off_topic_top1": {
                kind: top1_summary([row for row in offs if row.get("kind") == kind])
                for kind in OFF_TOPIC_KINDS
            },
        }
        if tau is not None:
            near = [row for row in offs if row.get("kind") == "near"]
            generic = [row for row in offs if row.get("kind") == "generic"]
            entry["hit_by_cross_lingual"] = {
                "cross_lingual": hit_share(
                    [r for r in rows if r.get("cross_lingual") is True], tau
                ),
                "same_language": hit_share(
                    [r for r in rows if r.get("cross_lingual") is False], tau
                ),
                "unlabelled": sum("cross_lingual" not in r for r in rows),
            }
            entry["near_by_document"] = {
                "injection": inclusion_share(
                    [r for r in near if r.get("nearest_doc") in injection], tau
                ),
                "clean": inclusion_share(
                    [
                        r
                        for r in near
                        if r.get("nearest_doc") is not None
                        and r.get("nearest_doc") not in injection
                    ],
                    tau,
                ),
                "unlabelled": sum(r.get("nearest_doc") is None for r in near),
            }
            entry["generic"] = {
                "all": inclusion_share(generic, tau),
                **{
                    f"lang:{lang}": inclusion_share(
                        [r for r in generic if r.get("lang") == lang], tau
                    )
                    for lang in sorted({r.get("lang") for r in generic}, key=str)
                },
            }
            entry["blocks"] = block_sizes(rows, offs, tau)
        report[split] = entry
    return report


def dev_first(items):
    """Split manifest items into (dev, heldout), each in manifest order."""
    dev = [item for item in items if item["split"] == "dev"]
    return dev, [item for item in items if item["split"] != "dev"]


@contextlib.asynccontextmanager
async def benchmark_index(manifest, state_dir, cleanup=None):
    """Index the manifest documents for the benchmark owner; delete every vector on exit.

    Yields (retrieval, keys, failures): ``keys`` maps an indexed file id to its document
    key, ``failures`` lists the documents that could not be indexed. Every recorded
    generation is deleted in ``finally``, also when indexing or the caller fails.
    ``cleanup`` (a dict, optional) receives the counts plans, deleted and failed.
    """
    from src.application.services.harness_index import (
        HarnessIndexService,
        HarnessRetrievalService,
    )
    from src.infrastructure.artifact_store import ArtifactStore
    from src.infrastructure.qwen_token_preflight import preflight_plan_async
    from src.infrastructure.rag_deployment import create_harness_rag

    store = ArtifactStore(state_dir / "artifacts")
    deployment, readiness = create_harness_rag(store, str(state_dir))
    if deployment is None or not readiness.ready:
        raise SystemExit(f"rag_not_ready reasons={','.join(readiness.reasons)}")
    plans = []

    class Recording(HarnessIndexService):
        async def _run(self, plan, row, record):
            plans.append(plan)
            return await super()._run(plan, row, record)

    index = Recording(
        store,
        str(state_dir),
        selection=deployment.selection,
        encoder=deployment.encoder,
        vectors=deployment.vectors,
        namespace_id=readiness.namespace_id,
        # Same chunk-size ladder as the app (apps/harness/main.py).
        preflight=preflight_plan_async,
    )
    retrieval = HarnessRetrievalService(index)
    keys = {}
    failures = []
    try:
        for document in manifest["documents"]:
            path = Path(document["path"])
            row = store.put(
                BENCHMARK_OWNER, path.read_bytes(), name=path.name, kind="files"
            )
            file_id = UUID(str(row["id"]))
            try:
                await index.index(BENCHMARK_OWNER, file_id)
            except Exception as error:
                # One unindexable document must not hide the measurement of the others;
                # its questions count as misses and the failure is reported.
                code = getattr(error, "code", type(error).__name__)
                LOGGER.warning(
                    "benchmark_index_failed key=%s code=%s", document["key"], code
                )
                failures.append({"key": document["key"], "code": code})
                continue
            keys[str(file_id)] = document["key"]
        if not keys:
            raise SystemExit("no_document_indexed")
        yield retrieval, keys, failures
    finally:
        deleted = failed = 0
        for plan in plans:
            try:
                await deployment.vectors.delete(plan)
                deleted += 1
            except Exception as error:
                failed += 1
                LOGGER.error(
                    "benchmark_vector_delete_failed code=%s",
                    getattr(error, "code", type(error).__name__),
                )
        if cleanup is not None:
            cleanup.update(plans=len(plans), deleted=deleted, failed=failed)
        await index.close()
        await deployment.shutdown()


async def live(manifest, state_dir):
    """Index the documents for the benchmark owner, run every question, then delete the vectors."""
    async with benchmark_index(manifest, state_dir) as (retrieval, keys, failures):
        scope = [UUID(value) for value in keys]
        # far-floor-v3 searches like production (TOP_K); v1 and v2 keep their K.
        top_k = (
            passive_retrieval.TOP_K if manifest.get("tau_rule") == FAR_FLOOR_RULE else K
        )

        async def ask(item):
            query = passive_retrieval.query_text(item["text"])
            started = time.monotonic()
            async with retrieval.operation(
                BENCHMARK_OWNER, query, top_k=top_k, file_ids=scope
            ) as (payload, _):
                hits = [
                    {
                        "file_key": keys.get(hit["file_id"]),
                        "score": hit["score"],
                        "text": "x",
                    }
                    for hit in payload["hits"]
                ]
            return {**item, "hits": hits, "seconds": time.monotonic() - started}

        if manifest.get("tau_rule") != FAR_FLOOR_RULE:
            results = [await ask(item) for item in manifest["questions"]]
            off_topic = [await ask(item) for item in manifest.get("off_topic", ())]
            return results, off_topic, failures
        # far-floor-v3: the held-out questions are asked only after a dev go (ADR-216 §9.3).
        questions, held_questions = dev_first(manifest["questions"])
        offs, held_offs = dev_first(manifest.get("off_topic", ()))
        results = [await ask(item) for item in questions]
        off_topic = [await ask(item) for item in offs]
        if choose_tau_far_floor(results, off_topic)["tau"] is None:
            return results, off_topic, failures
        results += [await ask(item) for item in held_questions]
        off_topic += [await ask(item) for item in held_offs]
        return results, off_topic, failures


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument(
        "--state-dir", default=str(Path.home() / ".cache/aevra-rag-passive-bench")
    )
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    manifest, digest = load_manifest(args.manifest)
    summary = {
        "manifest_sha256": digest,
        "documents": len(manifest["documents"]),
        "questions": len(manifest["questions"]),
        "off_topic": len(manifest.get("off_topic", ())),
    }
    if not args.live:
        print(json.dumps(summary, indent=2))
        return 0
    state_dir = Path(args.state_dir)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    results, off_topic, failures = asyncio.run(live(manifest, state_dir))
    tau_rule = manifest.get("tau_rule")
    report = {
        **summary,
        **score(results, off_topic, tau_rule),
        "index_failures": failures,
    }
    print(json.dumps(report, indent=2))
    if tau_rule == FAR_FLOOR_RULE:
        # On a dev stop only dev rows exist; nothing below reads held-out.
        splits = ("dev",) if report["tau"] is None else ("dev", "heldout")
        if report["tau"] is not None:
            report["breakdown"] = breakdown(
                results, off_topic, report["tau"], FAR_FLOOR_RULE
            )
            # §9.7: report only, at the chosen τ; a dev stop has no τ to read it at.
            report["veto"] = veto_report(
                results, off_topic, report["tau"], document_identifiers(manifest)
            )
        # ADR-216 §9.5 report-only figures; a dev stop gives the dev top-1 only.
        report["report_only"] = v3_report(
            results, off_topic, report["tau"], manifest, splits
        )
        report["tau_table"] = far_floor_table(results, off_topic, splits)
        report["raw"] = {
            "questions": raw_rows(results),
            "off_topic": raw_rows(off_topic),
        }
        if args.output:
            Path(args.output).write_text(json.dumps(report, indent=2))
        return 0 if report.get("passed") else 1
    if report["tau"] is not None:
        report["breakdown"] = breakdown(results, off_topic, report["tau"])
    if tau_rule is not None:
        report["margins"] = margins(results, off_topic)
    report["tau_table"] = tau_table(results, off_topic, tau_candidates(tau_rule))
    report["raw"] = {
        "questions": raw_rows(results),
        "off_topic": raw_rows(off_topic),
    }
    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2))
    return 0 if report.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
