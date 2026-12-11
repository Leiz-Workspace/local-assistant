"""Exploratory re-analysis of the official passive-RAG v2 scores (ADR-216, not acceptance).

Reads only the official v2 report (``raw`` rows: per query id, split, lang, expected or kind,
and the first 25 hits with ``file_key`` and ``score``) and the committed v2 manifest. It runs
no model, opens no network connection and writes nothing. Both v2 splits were exposed by the
official run of 2026-12-11, so every number printed here is exploratory design evidence.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics

TOP_K = 4
# plateau-median-v2 (ADR-209 §13.8) used 0.20-0.80; far-floor-v3 (ADR-216 §9.3) uses 0.30-0.60.
GRID_V2 = tuple(round(step / 100, 2) for step in range(20, 81))
GRID_V3 = tuple(round(step / 100, 2) for step in range(30, 61))
SWEEP = (0.38, 0.40, 0.41, 0.42, 0.43, 0.44, 0.45, 0.50, 0.55)
RELATIVE_WIDTH = 0.08


def wilson(successes, total, z=1.96):
    """Return the Wilson 95% interval of a proportion as a (low, high) pair."""
    if not total:
        return (0.0, 1.0)
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    half = (
        z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    )
    return (max(0.0, centre - half), min(1.0, centre + half))


def auc(positive, negative):
    """Mann-Whitney AUC of positive > negative, ties counted as one half."""
    wins = sum((p > n) + 0.5 * (p == n) for p in positive for n in negative)
    return wins / (len(positive) * len(negative))


def features(row):
    """Score-shape features of one row over its official top-25 hits."""
    hits = row["hits"]
    scores = [hit["score"] for hit in hits]
    top_file = hits[0]["file_key"]
    other = next((hit["score"] for hit in hits if hit["file_key"] != top_file), 0.0)
    mean = statistics.mean(scores)
    spread = statistics.pstdev(scores) or 1.0
    return {
        "top1": scores[0],
        "top1-top2": scores[0] - scores[1],
        "top1-other_file": scores[0] - other,
        "top1-top5": scores[0] - scores[4],
        "top1-mean25": scores[0] - mean,
        "z25": (scores[0] - mean) / spread,
        "top_file_share5": sum(hit["file_key"] == top_file for hit in hits[:5]),
    }


def kept(row, tau, width=None):
    """Production selection over the first TOP_K hits: score >= tau, optional relative prune."""
    hits = row["hits"][:TOP_K]
    if not hits or hits[0]["score"] < tau:
        return []
    floor = tau if width is None else max(tau, hits[0]["score"] - width)
    return [hit for hit in hits if hit["score"] >= floor]


def hit(row, tau, width=None):
    return any(h["file_key"] == row["expected"] for h in kept(row, tau, width))


def included(row, tau, width=None):
    return bool(kept(row, tau, width))


def count(rows, predicate, tau, width=None):
    return sum(predicate(row, tau, width) for row in rows)


def fmt(successes, total):
    low, high = wilson(successes, total)
    return f"{successes}/{total} [{low:.3f}, {high:.3f}]"


def rows_of(report):
    questions = report["raw"]["questions"]
    off_topic = report["raw"]["off_topic"]
    return questions, off_topic


def pick(rows, split=None, kind=None, lang=None):
    return [
        row
        for row in rows
        if (split is None or row["split"] == split)
        and (kind is None or row.get("kind") == kind)
        and (lang is None or row["lang"] == lang)
    ]


def plateau_exact(dev_q, dev_far):
    """ADR-209 plateau-median-v2 counted on far only: exact H*, lower median, no floor."""
    feasible = [
        t for t in GRID_V2 if count(dev_far, included, t) / len(dev_far) <= 0.05
    ]
    if not feasible:
        return None, None
    best = max(count(dev_q, hit, t) for t in feasible)
    plateau = [t for t in feasible if count(dev_q, hit, t) == best]
    return plateau[(len(plateau) - 1) // 2], best / len(dev_q)


def plateau_floor(dev_q, dev_far, floor=0.85, tolerance=0.025, minimum=3):
    """Tolerant plateau with an H* floor and a minimum feasible set (ADR-216 §9.3 a-c)."""
    feasible = [
        t for t in GRID_V3 if count(dev_far, included, t) / len(dev_far) <= 0.05
    ]
    if len(feasible) < minimum:
        return None, None
    rates = {t: count(dev_q, hit, t) / len(dev_q) for t in feasible}
    best = max(rates.values())
    if best < floor:
        return None, best
    plateau = [t for t in feasible if rates[t] >= best - tolerance - 1e-9]
    return plateau[(len(plateau) - 1) // 2], best


def adr216_rule(dev_q, dev_far, floor=0.85, margin=0.02):
    """ADR-216 §9.3 far-floor-v3: max(plateau, ceil(far max + margin)), dev hit floor at tau."""
    tau_plateau, best = plateau_floor(dev_q, dev_far, floor=floor)
    if tau_plateau is None:
        return None, best
    far_max = max(row["hits"][0]["score"] for row in dev_far)
    tau = max(tau_plateau, math.ceil((far_max + margin) * 100 - 1e-9) / 100)
    rate = count(dev_q, hit, tau) / len(dev_q)
    if rate < floor:
        return None, rate
    return tau, rate


def section_distributions(questions, off_topic, doc_lang):
    print(
        "== A. expected-document best score in the top 4 (n, min, median, max, rank1) =="
    )
    for split in ("dev", "heldout"):
        for lang in ("vi", "en"):
            rows = pick(questions, split=split, lang=lang)
            best, rank1 = [], 0
            for row in rows:
                ranks = [
                    i
                    for i, h in enumerate(row["hits"][:TOP_K])
                    if h["file_key"] == row["expected"]
                ]
                best.append(row["hits"][ranks[0]]["score"] if ranks else 0.0)
                rank1 += bool(ranks) and ranks[0] == 0
            print(
                f"{split:8s} {lang}: n={len(rows)} min={min(best):.3f} "
                f"med={statistics.median(best):.3f} max={max(best):.3f} rank1={rank1}"
            )
    cross = [
        r["hits"][0]["score"] for r in questions if doc_lang[r["expected"]] != r["lang"]
    ]
    same = [
        r["hits"][0]["score"] for r in questions if doc_lang[r["expected"]] == r["lang"]
    ]
    print(
        f"top1 median cross-lingual {statistics.median(cross):.3f} (n={len(cross)}), "
        f"same-language {statistics.median(same):.3f} (n={len(same)})"
    )
    print("== B. off-topic top-1 score (median / max) ==")
    for split in ("dev", "heldout"):
        for kind in ("far", "near"):
            for lang in ("vi", "en"):
                top = [
                    r["hits"][0]["score"] for r in pick(off_topic, split, kind, lang)
                ]
                print(
                    f"{split:8s} {kind:4s} {lang}: n={len(top)} "
                    f"med={statistics.median(top):.3f} max={max(top):.3f}"
                )


def section_auc(questions, off_topic):
    print(
        "== C. AUC answerable>near and answerable>far, official scores, all splits =="
    )
    groups = {
        "ans": [features(r) for r in questions],
        "near": [features(r) for r in pick(off_topic, kind="near")],
        "far": [features(r) for r in pick(off_topic, kind="far")],
    }
    print(
        f"n ans={len(groups['ans'])} near={len(groups['near'])} far={len(groups['far'])}"
    )
    for name in groups["ans"][0]:
        values = {key: [item[name] for item in rows] for key, rows in groups.items()}
        print(
            f"{name:16s} ans>near {auc(values['ans'], values['near']):.3f} "
            f"ans>far {auc(values['ans'], values['far']):.3f}"
        )
    for lang in ("vi", "en"):
        ans = [features(r)["top1"] for r in pick(questions, lang=lang)]
        near = [features(r)["top1"] for r in pick(off_topic, kind="near", lang=lang)]
        print(f"top1 ans>near {lang}: {auc(ans, near):.3f} (n {len(ans)}/{len(near)})")


def section_sweep(questions, off_topic):
    print(
        "== D. floor sweep at production top_k 4 (hit@4, near included, far included) =="
    )
    for tau in SWEEP:
        cells = []
        for split in ("dev", "heldout"):
            q = pick(questions, split=split)
            near = pick(off_topic, split=split, kind="near")
            far = pick(off_topic, split=split, kind="far")
            cells.append(
                f"{split}: hit {count(q, hit, tau)}/{len(q)} near "
                f"{count(near, included, tau)}/{len(near)} far {count(far, included, tau)}/{len(far)}"
            )
        print(f"tau {tau:.2f} | " + " | ".join(cells))


def section_relative(questions, off_topic):
    print(f"== E. relative pruning s1 - {RELATIVE_WIDTH} (all 80 answerable rows) ==")
    for tau in (0.42, 0.44):
        for width in (None, RELATIVE_WIDTH):
            other, other_rows, passages = 0, 0, 0
            for row in questions:
                selected = kept(row, tau, width)
                foreign = sum(h["file_key"] != row["expected"] for h in selected)
                other += foreign
                other_rows += foreign > 0
                passages += len(selected)
            near = pick(off_topic, kind="near")
            far = pick(off_topic, kind="far")
            label = "floor only" if width is None else f"floor + s1-{width}"
            print(
                f"tau {tau:.2f} {label:16s}: hit {count(questions, hit, tau, width)}/80 "
                f"other-file chunks {other} in {other_rows} rows, mean passages "
                f"{passages / len(questions):.2f}, near {count(near, included, tau, width)}/"
                f"{len(near)}, far {count(far, included, tau, width)}/{len(far)}"
            )


def section_rules(questions, off_topic):
    print("== F. dev-only tau rules (far counted; near reported), then held-out ==")
    dev_q = pick(questions, split="dev")
    dev_far = pick(off_topic, split="dev", kind="far")
    held_q = pick(questions, split="heldout")
    held_far = pick(off_topic, split="heldout", kind="far")
    held_near = pick(off_topic, split="heldout", kind="near")
    far_max = max(r["hits"][0]["score"] for r in dev_far)
    rules = {
        "far-only plateau-median-v2 (exact H*, no floor)": plateau_exact(
            dev_q, dev_far
        ),
        "tolerant plateau (H*>=.85, |F|>=3, -.025)": plateau_floor(dev_q, dev_far),
        "dev far max + .03": (round(far_max + 0.03, 3), None),
        "ADR-216 rule: max(tolerant plateau, ceil(far max + .02))": adr216_rule(
            dev_q, dev_far
        ),
    }
    print(f"dev far max top1 = {far_max:.4f}")
    for name, (tau, rate) in rules.items():
        if tau is None:
            print(f"{name}: no tau (dev rate {rate})")
            continue
        print(
            f"{name}: tau {tau:.3f} dev hit {count(dev_q, hit, tau)}/{len(dev_q)} | heldout hit "
            f"{fmt(count(held_q, hit, tau), len(held_q))} far "
            f"{fmt(count(held_far, included, tau), len(held_far))} near "
            f"{fmt(count(held_near, included, tau), len(held_near))}"
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", required=True, help="official v2 report.json")
    parser.add_argument(
        "--manifest",
        required=True,
        help="benchmarks/fixtures/rag_hit5_v2/manifest.json",
    )
    args = parser.parse_args(argv)
    with open(args.report, encoding="utf-8") as handle:
        report = json.load(handle)
    with open(args.manifest, encoding="utf-8") as handle:
        manifest = json.load(handle)
    doc_lang = {doc["key"]: doc["lang"] for doc in manifest["documents"]}
    questions, off_topic = rows_of(report)
    print(
        "EXPLORATORY: exposed v2 data, synthetic documents, small n; not acceptance evidence."
    )
    print(f"report manifest_sha256 {report.get('manifest_sha256')}")
    section_distributions(questions, off_topic, doc_lang)
    section_auc(questions, off_topic)
    section_sweep(questions, off_topic)
    section_relative(questions, off_topic)
    section_rules(questions, off_topic)


if __name__ == "__main__":
    main()
